"""Zero-data-loss cleanup script for split-schema shadow tables and duplicate views.

Usage:
  python scripts/clean_split_schema_shadows.py --dry-run
  python scripts/clean_split_schema_shadows.py --apply --confirm-maintenance-window [--archive-schema legacy_shadow_public_20261206]
  python scripts/clean_split_schema_shadows.py --apply --confirm-maintenance-window --drop-empty-backup-schemas

Safety guarantees (hardened per Codex H4/M4 audit):
  - NEVER executes DDL against ``cdm`` (sync-owned read-only clinical schema).
  - Legitimate public-only tables (e.g. *_record_bundle, *_domain_bundle,
    alembic_version, user_llm_configs) are NEVER touched.
  - Requires explicit ``--confirm-maintenance-window`` for ``--apply``.
  - Every empty ``public`` shadow table is locked with
    ``LOCK TABLE ... IN ACCESS EXCLUSIVE MODE`` in deterministic order BEFORE
    re-verifying ``COUNT(*) = 0`` and executing a single multi-table ``DROP TABLE``
    (no ``CASCADE``).
  - Non-empty ``public`` shadow tables are inspected via ``pg_depend`` for external
    view/constraint references before ``ALTER TABLE ... SET SCHEMA``.
  - Empty backup schemas are dropped WITHOUT ``CASCADE`` after verifying zero rows
    and zero external dependents.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import text

from app.database.connection import DB_SCHEMA_MODE, engine
from app.database.schema_hygiene import (
    inspect_split_schema_hygiene,
    plan_split_schema_cleanup,
    validate_safe_sql_identifier,
)


def _find_external_dependents(conn, schema_name: str, table_name: str) -> list[str]:
    """Return external view/table/constraint names depending on ``schema_name.table_name``."""
    rows = conn.execute(
        text(
            """
            SELECT DISTINCT
                COALESCE(rn.nspname || '.' || rc.relname, d.classid::regclass::text || ':' || d.objid::text) AS dep_obj
            FROM pg_depend d
            JOIN pg_class tc ON tc.oid = d.refobjid
            JOIN pg_namespace tn ON tn.oid = tc.relnamespace
            LEFT JOIN pg_rewrite rw ON d.classid = 'pg_rewrite'::regclass AND rw.oid = d.objid
            LEFT JOIN pg_class rc ON rc.oid = COALESCE(rw.ev_class, d.objid)
            LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace
            WHERE tn.nspname = :schema
              AND tc.relname = :table
              AND d.deptype IN ('n', 'a')
              AND (rc.oid IS NULL OR rc.oid <> tc.oid)
              AND COALESCE(rn.nspname, '') <> :schema
            ORDER BY 1
            """
        ),
        {"schema": schema_name, "table": table_name},
    ).scalars().all()
    return [str(r) for r in rows]


def main() -> int:
    default_archive = "legacy_shadow_public_" + datetime.now(timezone.utc).strftime("%Y%m%d")
    parser = argparse.ArgumentParser(description="Safely eliminate split-schema shadow duplicates.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Inspect shadow objects and print plan only.")
    mode.add_argument("--apply", action="store_true", help="Execute the zero-data-loss cleanup plan.")
    parser.add_argument(
        "--confirm-maintenance-window",
        action="store_true",
        help="Required with --apply to confirm exclusive table locks during a maintenance window.",
    )
    parser.add_argument("--archive-schema", default=default_archive, help=f"Archive schema for non-empty public shadow tables (default: {default_archive}).")
    parser.add_argument("--drop-empty-backup-schemas", action="store_true", help="Also drop legacy_refresh_*/medqc_pre* schemas whose tables all have 0 rows (no CASCADE).")
    args = parser.parse_args()

    if args.apply and not args.confirm_maintenance_window:
        parser.error("--apply requires --confirm-maintenance-window")
    if engine is None:
        raise RuntimeError("DATABASE_URL is not configured")
    if DB_SCHEMA_MODE != "split":
        raise RuntimeError(f"Refusing to run split-schema shadow cleanup when DB_SCHEMA_MODE={DB_SCHEMA_MODE!r}")

    archive_schema = validate_safe_sql_identifier(args.archive_schema)

    with engine.connect() as conn:
        report = inspect_split_schema_hygiene(conn)
    plan = plan_split_schema_cleanup(
        report,
        archive_schema=archive_schema,
        include_empty_backup_schemas=args.drop_empty_backup_schemas,
    )

    print(f"[{'dry-run' if args.dry_run else 'plan'}] split-schema shadow audit:")
    print(f"  drop_public_shadow_views ({len(plan.drop_public_shadow_views)}): {list(plan.drop_public_shadow_views)}")
    print(f"  drop_empty_public_shadow_tables ({len(plan.drop_empty_public_shadow_tables)})")
    print(f"  archive_nonempty_public_shadow_tables ({len(plan.archive_nonempty_public_shadow_tables)}) -> {plan.archive_schema}")
    print(f"  skipped_written_public_shadow_tables ({len(plan.skipped_written_public_shadow_tables)}): {list(plan.skipped_written_public_shadow_tables)}")
    print(f"  skipped_cross_duplicates_readonly ({len(plan.skipped_cross_duplicates)}): {list(plan.skipped_cross_duplicates)}")
    print(f"  drop_empty_backup_schemas ({len(plan.drop_empty_backup_schemas)}): {list(plan.drop_empty_backup_schemas)}")
    print(f"  kept_nonempty_backup_schemas ({len(plan.kept_nonempty_backup_schemas)}): {list(plan.kept_nonempty_backup_schemas)}")

    if args.dry_run:
        return 0

    with engine.begin() as conn:
        # 1. Drop broken shadow views in public (authoritative view already exists in qc/sys/cdm)
        for view_name in plan.drop_public_shadow_views:
            safe_v = validate_safe_sql_identifier(view_name)
            conn.execute(text(f'DROP VIEW IF EXISTS public."{safe_v}"'))

        # 2. Lock 0-row public shadow tables in deterministic order with ACCESS EXCLUSIVE MODE,
        #    re-verify COUNT(*) = 0 UNDER THE LOCK, then execute one multi-table DROP TABLE (no CASCADE).
        if plan.drop_empty_public_shadow_tables:
            sorted_public = [validate_safe_sql_identifier(t) for t in sorted(plan.drop_empty_public_shadow_tables)]
            lock_targets = ", ".join(f'public."{t}"' for t in sorted_public)
            conn.execute(text(f"LOCK TABLE {lock_targets} IN ACCESS EXCLUSIVE MODE"))
            verified_public: list[str] = []
            for safe_t in sorted_public:
                cnt = int(conn.execute(text(f'SELECT COUNT(*) FROM public."{safe_t}"')).scalar() or 0)
                if cnt != 0:
                    raise RuntimeError(f"Refusing to drop non-empty table public.{safe_t} (rows={cnt})")
                verified_public.append(f'public."{safe_t}"')
            conn.execute(text("DROP TABLE " + ", ".join(verified_public)))

        # 3. Move non-empty shadow tables in public out of search_path into archive schema
        #    only if no external views/objects depend on them.
        skipped_due_to_deps: list[str] = []
        if plan.archive_nonempty_public_shadow_tables:
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{archive_schema}"'))
            for tbl_name in sorted(plan.archive_nonempty_public_shadow_tables):
                safe_t = validate_safe_sql_identifier(tbl_name)
                ext_deps = _find_external_dependents(conn, "public", safe_t)
                if ext_deps:
                    skipped_due_to_deps.append(f"{safe_t}({','.join(ext_deps[:3])})")
                    continue
                conn.execute(text(f'LOCK TABLE public."{safe_t}" IN ACCESS EXCLUSIVE MODE'))
                conn.execute(text(f'ALTER TABLE public."{safe_t}" SET SCHEMA "{archive_schema}"'))
        if skipped_due_to_deps:
            print(f"[warn] skipped archiving tables with external dependents: {skipped_due_to_deps}")

        # 4. Drop completely empty backup schemas WITHOUT CASCADE (explicit table drop + RESTRICT schema drop)
        for sch_name in plan.drop_empty_backup_schemas:
            safe_s = validate_safe_sql_identifier(sch_name)
            tbls = sorted(
                validate_safe_sql_identifier(str(r[0]))
                for r in conn.execute(
                    text(
                        """
                        SELECT c.relname FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE c.relkind = 'r' AND n.nspname = :s
                        """
                    ),
                    {"s": safe_s},
                ).all()
            )
            if tbls:
                lock_list = ", ".join(f'"{safe_s}"."{t}"' for t in tbls)
                conn.execute(text(f"LOCK TABLE {lock_list} IN ACCESS EXCLUSIVE MODE"))
                for safe_t in tbls:
                    cnt = int(conn.execute(text(f'SELECT COUNT(*) FROM "{safe_s}"."{safe_t}"')).scalar() or 0)
                    if cnt != 0:
                        raise RuntimeError(f"Refusing to drop non-empty backup schema {safe_s}.{safe_t} (rows={cnt})")
                conn.execute(text("DROP TABLE " + lock_list))
            conn.execute(text(f'DROP SCHEMA "{safe_s}" RESTRICT'))

    with engine.connect() as conn:
        after = inspect_split_schema_hygiene(conn)
    print(
        f"[applied] remaining_conflicts: public_shadow_tables={len(after.public_shadow_tables)} "
        f"public_shadow_views={len(after.public_shadow_views)} "
        f"split_cross_duplicates={len(after.split_cross_duplicates)}"
    )
    if after.has_conflicts and not (
        plan.skipped_written_public_shadow_tables
        or plan.skipped_cross_duplicates
        or skipped_due_to_deps
    ):
        raise RuntimeError("Unexpected remaining split-schema shadow conflicts after cleanup")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
