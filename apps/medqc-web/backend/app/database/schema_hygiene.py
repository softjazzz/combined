"""Split-schema search_path resolver and shadow-object hygiene inspector/planner.

Ensures ``connection.py`` and ``supabase_client.py`` always resolve identical
``search_path`` settings and detects/cleans shadow tables or views in ``public``
(or empty duplicate ghosts across ``cdm``/``qc``/``sys``) without ever touching
legitimate ``public``-only tables (such as ``*_record_bundle``, ``*_domain_bundle``,
``alembic_version``, or ``user_llm_configs``) or deleting non-empty data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
import re
from typing import Any, Dict, Mapping, Sequence, Tuple

from sqlalchemy import text

logger = logging.getLogger(__name__)

DEFAULT_SPLIT_SEARCH_PATH = "public,qc,sys,cdm,legacy"
SPLIT_AUTHORITATIVE_SCHEMAS: Tuple[str, ...] = ("qc", "sys", "cdm")
_BACKUP_SCHEMA_PATTERN = re.compile(r"^(?:legacy_refresh_|medqc_pre\d+_)", re.IGNORECASE)
_SAFE_IDENT_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def resolve_database_search_path(
    schema_mode: str,
    env_search_path: str | None = None,
    *,
    default_split: str = DEFAULT_SPLIT_SEARCH_PATH,
) -> str:
    """Resolve and normalize PostgreSQL ``search_path`` consistently across pools."""
    raw = os.getenv("DB_SEARCH_PATH", "") if env_search_path is None else env_search_path
    parts = [segment.strip() for segment in str(raw or "").split(",") if segment.strip()]
    if parts:
        return ",".join(parts)
    if str(schema_mode or "").strip().lower() == "split":
        return default_split
    return ""


@dataclass(frozen=True)
class ShadowObject:
    schema: str
    name: str
    kind: str  # "table" | "view"
    exact_rows: int
    writes: int
    authoritative_schemas: Tuple[str, ...]
    size_pretty: str = ""


@dataclass(frozen=True)
class CrossSchemaDuplicate:
    name: str
    schemas_with_rows: Mapping[str, int]


@dataclass(frozen=True)
class BackupSchemaInfo:
    schema: str
    table_rows: Mapping[str, int]

    @property
    def is_completely_empty(self) -> bool:
        return all(count == 0 for count in self.table_rows.values())


@dataclass(frozen=True)
class SplitSchemaShadowReport:
    public_shadow_tables: Tuple[ShadowObject, ...] = ()
    public_shadow_views: Tuple[ShadowObject, ...] = ()
    split_cross_duplicates: Tuple[CrossSchemaDuplicate, ...] = ()
    backup_schemas: Tuple[BackupSchemaInfo, ...] = ()

    @property
    def has_conflicts(self) -> bool:
        return bool(
            self.public_shadow_tables
            or self.public_shadow_views
            or self.split_cross_duplicates
        )


@dataclass(frozen=True)
class CleanupPlan:
    archive_schema: str
    drop_public_shadow_views: Tuple[str, ...] = ()
    drop_empty_public_shadow_tables: Tuple[str, ...] = ()
    archive_nonempty_public_shadow_tables: Tuple[str, ...] = ()
    skipped_written_public_shadow_tables: Tuple[str, ...] = ()
    drop_empty_cdm_duplicates_of_qc: Tuple[str, ...] = ()
    skipped_cross_duplicates: Tuple[str, ...] = ()
    drop_empty_backup_schemas: Tuple[str, ...] = ()
    kept_nonempty_backup_schemas: Tuple[str, ...] = ()


def validate_safe_sql_identifier(identifier: str) -> str:
    cleaned = str(identifier or "").strip()
    if not _SAFE_IDENT_PATTERN.fullmatch(cleaned):
        raise ValueError(f"Unsafe SQL identifier: {identifier!r}")
    return cleaned


def inspect_split_schema_hygiene(conn: Any) -> SplitSchemaShadowReport:
    """Inspect PostgreSQL metadata for shadow tables/views and cross-schema duplicates."""
    if getattr(conn.dialect, "name", "") != "postgresql":
        return SplitSchemaShadowReport()

    shadow_table_rows = conn.execute(
        text(
            """
            SELECT c.relname AS name,
                   pg_size_pretty(pg_total_relation_size(c.oid)) AS size_pretty,
                   COALESCE(st.n_tup_ins, 0) + COALESCE(st.n_tup_upd, 0) + COALESCE(st.n_tup_del, 0) AS writes,
                   (
                       SELECT string_agg(n2.nspname, ',' ORDER BY n2.nspname)
                       FROM pg_class c2
                       JOIN pg_namespace n2 ON n2.oid = c2.relnamespace
                       WHERE c2.relkind = 'r'
                         AND c2.relname = c.relname
                         AND n2.nspname IN ('qc', 'sys', 'cdm')
                   ) AS auth_schemas
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_stat_user_tables st ON st.relid = c.oid
            WHERE c.relkind = 'r'
              AND n.nspname = 'public'
              AND EXISTS (
                  SELECT 1
                  FROM pg_class c2
                  JOIN pg_namespace n2 ON n2.oid = c2.relnamespace
                  WHERE c2.relkind = 'r'
                    AND c2.relname = c.relname
                    AND n2.nspname IN ('qc', 'sys', 'cdm')
              )
            ORDER BY c.relname
            """
        )
    ).all()

    public_shadow_tables = []
    for row in shadow_table_rows:
        tbl_name = validate_safe_sql_identifier(row.name)
        exact_rows = int(conn.execute(text(f'SELECT COUNT(*) FROM public."{tbl_name}"')).scalar() or 0)
        public_shadow_tables.append(
            ShadowObject(
                schema="public",
                name=tbl_name,
                kind="table",
                exact_rows=exact_rows,
                writes=int(row.writes or 0),
                authoritative_schemas=tuple(str(row.auth_schemas or "").split(",")),
                size_pretty=str(row.size_pretty or ""),
            )
        )

    shadow_view_rows = conn.execute(
        text(
            """
            SELECT c.relname AS name,
                   (
                       SELECT string_agg(n2.nspname, ',' ORDER BY n2.nspname)
                       FROM pg_class c2
                       JOIN pg_namespace n2 ON n2.oid = c2.relnamespace
                       WHERE c2.relkind = 'v'
                         AND c2.relname = c.relname
                         AND n2.nspname IN ('qc', 'sys', 'cdm')
                   ) AS auth_schemas
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'v'
              AND n.nspname = 'public'
              AND EXISTS (
                  SELECT 1
                  FROM pg_class c2
                  JOIN pg_namespace n2 ON n2.oid = c2.relnamespace
                  WHERE c2.relkind = 'v'
                    AND c2.relname = c.relname
                    AND n2.nspname IN ('qc', 'sys', 'cdm')
              )
            ORDER BY c.relname
            """
        )
    ).all()

    public_shadow_views = [
        ShadowObject(
            schema="public",
            name=validate_safe_sql_identifier(row.name),
            kind="view",
            exact_rows=0,
            writes=0,
            authoritative_schemas=tuple(str(row.auth_schemas or "").split(",")),
        )
        for row in shadow_view_rows
    ]

    cross_dup_rows = conn.execute(
        text(
            """
            SELECT c.relname AS name,
                   string_agg(n.nspname, ',' ORDER BY n.nspname) AS schemas
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'r'
              AND n.nspname IN ('qc', 'sys', 'cdm')
            GROUP BY c.relname
            HAVING COUNT(*) > 1
            ORDER BY c.relname
            """
        )
    ).all()

    split_cross_duplicates = []
    for row in cross_dup_rows:
        tbl_name = validate_safe_sql_identifier(row.name)
        schemas = tuple(str(row.schemas or "").split(","))
        counts: Dict[str, int] = {}
        for sch in schemas:
            safe_sch = validate_safe_sql_identifier(sch)
            counts[safe_sch] = int(
                conn.execute(text(f'SELECT COUNT(*) FROM "{safe_sch}"."{tbl_name}"')).scalar() or 0
            )
        split_cross_duplicates.append(
            CrossSchemaDuplicate(name=tbl_name, schemas_with_rows=counts)
        )

    all_schemas = [
        str(r[0])
        for r in conn.execute(
            text(
                """
                SELECT nspname FROM pg_namespace
                WHERE nspname NOT IN ('pg_catalog', 'information_schema', 'public', 'qc', 'sys', 'cdm')
                  AND nspname NOT LIKE 'pg_%'
                ORDER BY nspname
                """
            )
        ).all()
    ]
    backup_schemas = []
    for sch in all_schemas:
        if not _BACKUP_SCHEMA_PATTERN.match(sch):
            continue
        safe_sch = validate_safe_sql_identifier(sch)
        tbls = [
            str(r[0])
            for r in conn.execute(
                text(
                    """
                    SELECT c.relname FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE c.relkind = 'r' AND n.nspname = :s
                    ORDER BY c.relname
                    """
                ),
                {"s": safe_sch},
            ).all()
        ]
        table_rows: Dict[str, int] = {}
        for t in tbls:
            safe_t = validate_safe_sql_identifier(t)
            table_rows[safe_t] = int(
                conn.execute(text(f'SELECT COUNT(*) FROM "{safe_sch}"."{safe_t}"')).scalar() or 0
            )
        backup_schemas.append(BackupSchemaInfo(schema=safe_sch, table_rows=table_rows))

    return SplitSchemaShadowReport(
        public_shadow_tables=tuple(public_shadow_tables),
        public_shadow_views=tuple(public_shadow_views),
        split_cross_duplicates=tuple(split_cross_duplicates),
        backup_schemas=tuple(backup_schemas),
    )


def plan_split_schema_cleanup(
    report: SplitSchemaShadowReport,
    *,
    archive_schema: str,
    include_empty_backup_schemas: bool = False,
) -> CleanupPlan:
    """Build a zero-data-loss cleanup plan from a shadow inspection report."""
    safe_archive = validate_safe_sql_identifier(archive_schema)

    drop_views = tuple(sorted(v.name for v in report.public_shadow_views))
    drop_empty_public = []
    archive_nonempty_public = []
    skipped_written_public = []
    for tbl in sorted(report.public_shadow_tables, key=lambda x: x.name):
        if tbl.writes > 0:
            skipped_written_public.append(tbl.name)
        elif tbl.exact_rows == 0:
            drop_empty_public.append(tbl.name)
        else:
            archive_nonempty_public.append(tbl.name)

    drop_empty_cdm = []
    skipped_cross = []
    for dup in sorted(report.split_cross_duplicates, key=lambda x: x.name):
        if set(dup.schemas_with_rows.keys()) == {"cdm", "qc"} and dup.schemas_with_rows.get("cdm") == 0:
            drop_empty_cdm.append(dup.name)
        else:
            skipped_cross.append(dup.name)

    drop_backups = []
    kept_backups = []
    for b in sorted(report.backup_schemas, key=lambda x: x.schema):
        if include_empty_backup_schemas and b.is_completely_empty:
            drop_backups.append(b.schema)
        else:
            kept_backups.append(b.schema)

    return CleanupPlan(
        archive_schema=safe_archive,
        drop_public_shadow_views=drop_views,
        drop_empty_public_shadow_tables=tuple(drop_empty_public),
        archive_nonempty_public_shadow_tables=tuple(archive_nonempty_public),
        skipped_written_public_shadow_tables=tuple(skipped_written_public),
        drop_empty_cdm_duplicates_of_qc=tuple(drop_empty_cdm),
        skipped_cross_duplicates=tuple(skipped_cross),
        drop_empty_backup_schemas=tuple(drop_backups),
        kept_nonempty_backup_schemas=tuple(kept_backups),
    )


def quick_count_split_schema_shadows(conn: Any) -> Dict[str, int]:
    """Fast metadata-only count of shadow objects (no table scans; safe for startup)."""
    if getattr(conn.dialect, "name", "") != "postgresql":
        return {"public_shadow_tables": 0, "public_shadow_views": 0, "split_cross_duplicates": 0}
    row = conn.execute(
        text(
            """
            SELECT
                (
                    SELECT COUNT(*) FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE c.relkind = 'r' AND n.nspname = 'public'
                      AND EXISTS (
                          SELECT 1 FROM pg_class c2
                          JOIN pg_namespace n2 ON n2.oid = c2.relnamespace
                          WHERE c2.relkind = 'r' AND c2.relname = c.relname
                            AND n2.nspname IN ('qc', 'sys', 'cdm')
                      )
                ) AS public_shadow_tables,
                (
                    SELECT COUNT(*) FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE c.relkind = 'v' AND n.nspname = 'public'
                      AND EXISTS (
                          SELECT 1 FROM pg_class c2
                          JOIN pg_namespace n2 ON n2.oid = c2.relnamespace
                          WHERE c2.relkind = 'v' AND c2.relname = c.relname
                            AND n2.nspname IN ('qc', 'sys', 'cdm')
                      )
                ) AS public_shadow_views,
                (
                    SELECT COUNT(*) FROM (
                        SELECT c.relname FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE c.relkind = 'r' AND n.nspname IN ('qc', 'sys', 'cdm')
                        GROUP BY c.relname HAVING COUNT(*) > 1
                    ) t
                ) AS split_cross_duplicates
            """
        )
    ).one()
    return {
        "public_shadow_tables": int(row.public_shadow_tables or 0),
        "public_shadow_views": int(row.public_shadow_views or 0),
        "split_cross_duplicates": int(row.split_cross_duplicates or 0),
    }


def warn_if_split_schema_shadow_conflicts(engine: Any) -> Dict[str, int]:
    """Non-blocking startup diagnostic warning when split-mode shadows exist in public/cdm."""
    zero = {"public_shadow_tables": 0, "public_shadow_views": 0, "split_cross_duplicates": 0}
    if engine is None or getattr(getattr(engine, "dialect", None), "name", "") != "postgresql":
        return zero
    try:
        with engine.connect() as conn:
            counts = quick_count_split_schema_shadows(conn)
    except Exception:
        return zero
    if any(counts.values()):
        logger.warning(
            "split-schema 存在跨 Schema 阴影重复对象: public_shadow_tables=%d, "
            "public_shadow_views=%d, split_cross_duplicates=%d; "
            "请运行 scripts/clean_split_schema_shadows.py --dry-run 巡检并治理。",
            counts["public_shadow_tables"],
            counts["public_shadow_views"],
            counts["split_cross_duplicates"],
        )
    return counts
