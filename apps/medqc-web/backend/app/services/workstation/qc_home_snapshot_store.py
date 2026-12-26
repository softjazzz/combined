"""Two-tier watermark snapshot read model for QC home overview & period stats.

Provides:
- Persistent DB snapshot table ``qc.qc_home_snapshots`` (PostgreSQL) /
  ``qc_home_snapshots`` (SQLite) with strict watermark validation and
  graceful degradation when the migration has not yet been applied.
- Bounded in-process L1 LRU snapshot cache keyed by the full snapshot key
  and watermarks (business watermark + CDM/receipt watermark).
- Cached SQLAlchemy table-existence probe (eliminates repeated ``sa.inspect``
  system-catalog queries on every request).
- Lightweight CDM watermark reader covering both independent CDM (including
  ``OrdinaryBrowseScope`` sync delivery receipts/contracts) and single-DB
  split/single schema modes.
- Coalesced, non-blocking, exception-isolated background warmup worker for
  batch QC job completion and daily scheduled QC completion.
"""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import logging
from threading import Lock, RLock
from time import monotonic
from typing import Any, Callable, Dict, Mapping, Optional, Sequence
import uuid
import weakref

import sqlalchemy as sa
from sqlalchemy import (
    Column,
    DateTime,
    Index,
    MetaData,
    String,
    Table,
    Text,
    func,
    inspect as sa_inspect,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session


logger = logging.getLogger(__name__)

QC_HOME_SNAPSHOTS_TABLE_NAME = "qc_home_snapshots"
_PG_SCHEMA = "qc"
SNAPSHOT_SCHEMA_VERSION = "qc-home-snap-v1"
DEFAULT_HOME_PRIORITY_CAP = 200

_CACHE_LOCK = RLock()
_L1_SNAPSHOT_CACHE: "OrderedDict[tuple[Any, ...], Dict[str, Any]]" = OrderedDict()
_L1_SNAPSHOT_CACHE_MAX = 128

_TABLE_EXISTS_LOCK = RLock()
_TABLE_EXISTS_CACHE: Dict[tuple[int, Optional[str], str], bool] = {}
_TRACKED_ENGINE_IDS: set[int] = set()

_SNAPSHOT_TABLE_READY_LOCK = RLock()
# Maps db_scope -> (is_ready, checked_monotonic)
_SNAPSHOT_TABLE_READY_CACHE: Dict[str, tuple[bool, float]] = {}
_SNAPSHOT_TABLE_RETRY_SECONDS = 60.0

_WARMUP_LOCK = Lock()
_WARMUP_EXECUTOR: Optional[ThreadPoolExecutor] = None
_WARMUP_PENDING_KEYS: set[tuple[str, Optional[str]]] = set()
_WARMUP_INFLIGHT = 0


def build_qc_home_snapshots_table(
    metadata: Optional[MetaData] = None, *, schema: Optional[str] = _PG_SCHEMA
) -> Table:
    """Define the ``qc_home_snapshots`` SQLAlchemy Core table."""
    md = metadata if metadata is not None else MetaData()
    return Table(
        QC_HOME_SNAPSHOTS_TABLE_NAME,
        md,
        Column("snapshot_key", String(64), primary_key=True),
        Column("view_kind", String(32), nullable=False),
        Column("scope_key", String(256), nullable=False),
        Column("department", String(128), nullable=False, server_default=""),
        Column("period", String(64), nullable=False, server_default=""),
        Column("rule_set_key", String(64), nullable=False),
        Column("rule_set_version", String(64), nullable=False),
        Column("source_key", String(256), nullable=False),
        Column("business_watermark", String(256), nullable=False),
        Column("cdm_watermark", String(256), nullable=False),
        Column("payload_json", Text, nullable=False),
        Column("generated_at", DateTime(timezone=True), nullable=False),
        Column("updated_at", DateTime(timezone=True), nullable=False),
        Index(
            "ix_qc_home_snapshots_lookup",
            "view_kind",
            "scope_key",
            "department",
            "period",
        ),
        Index("ix_qc_home_snapshots_updated_at", "updated_at"),
        schema=schema,
    )


def table_for_dialect(dialect_name: str) -> Table:
    schema = _PG_SCHEMA if dialect_name == "postgresql" else None
    return build_qc_home_snapshots_table(schema=schema)


def create_qc_home_snapshots_table(bind: Any) -> Table:
    """Create ``qc_home_snapshots`` idempotently (used by Alembic 069 and tests)."""
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    tbl = table_for_dialect(dialect_name)
    tbl.metadata.create_all(bind=bind, checkfirst=True)
    return tbl


def _evict_engine_table_cache(engine_id: int) -> None:
    with _TABLE_EXISTS_LOCK:
        stale = [key for key in _TABLE_EXISTS_CACHE if key[0] == engine_id]
        for key in stale:
            _TABLE_EXISTS_CACHE.pop(key, None)
        _TRACKED_ENGINE_IDS.discard(engine_id)


def cached_engine_has_table(
    engine_or_conn: Any,
    table_name: str,
    *,
    schema: Optional[str] = None,
) -> bool:
    """Cache ``sa_inspect(engine).has_table(...)`` per Engine instance.

    Avoids repeating PostgreSQL ``information_schema`` / ``pg_class`` catalog
    probes on every HTTP request while automatically evicting when a SQLAlchemy
    Engine is garbage-collected (e.g. disposable unit-test SQLite engines).
    """
    if engine_or_conn is None:
        return False
    eng = getattr(engine_or_conn, "engine", engine_or_conn)
    engine_id = id(eng)
    cache_key = (engine_id, schema, table_name)
    with _TABLE_EXISTS_LOCK:
        cached = _TABLE_EXISTS_CACHE.get(cache_key)
        if cached is not None:
            return cached
        if engine_id not in _TRACKED_ENGINE_IDS:
            try:
                weakref.finalize(eng, _evict_engine_table_cache, engine_id)
                _TRACKED_ENGINE_IDS.add(engine_id)
            except TypeError:
                pass
    try:
        exists = bool(sa_inspect(engine_or_conn).has_table(table_name, schema=schema))
    except Exception:
        return False
    with _TABLE_EXISTS_LOCK:
        _TABLE_EXISTS_CACHE[cache_key] = exists
    return exists


def clear_qc_home_snapshot_caches(*, db_scope: Optional[str] = None) -> None:
    """Clear L1 memory snapshot cache, table-readiness cache, and inspection cache."""
    with _CACHE_LOCK:
        if db_scope is None:
            _L1_SNAPSHOT_CACHE.clear()
        else:
            stale = [k for k in _L1_SNAPSHOT_CACHE if k and k[0] == db_scope]
            for k in stale:
                _L1_SNAPSHOT_CACHE.pop(k, None)
    with _SNAPSHOT_TABLE_READY_LOCK:
        if db_scope is None:
            _SNAPSHOT_TABLE_READY_CACHE.clear()
        else:
            _SNAPSHOT_TABLE_READY_CACHE.pop(db_scope, None)
    if db_scope is None:
        with _TABLE_EXISTS_LOCK:
            _TABLE_EXISTS_CACHE.clear()


def _safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _canonical_hash(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def serialize_watermark(value: Any) -> str:
    """Serialize a structured watermark tuple into a compact deterministic digest."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:256]
    return _canonical_hash(value)


def serialize_source_key(clinical_connection_module: Any) -> str:
    """Serialize active clinical source selection into a stable key string."""
    configured = bool(clinical_connection_module.configured())
    active_sel = clinical_connection_module.current_selection()
    if active_sel is None:
        raw = [configured, None]
    else:
        raw = [
            configured,
            _safe_str(active_sel.get("id")),
            active_sel.get("version"),
            _safe_str(active_sel.get("binding")),
        ]
    rendered = json.dumps(raw, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(rendered) <= 256:
        return rendered
    return _canonical_hash(raw)


def serialize_scope_key(
    *,
    case_scope: Any = None,
    institute_id: Optional[str] = None,
) -> Optional[str]:
    """Produce a strict, collision-free scope key for snapshot isolation.

    Returns ``None`` for unrecognized custom scope objects so callers safely
    bypass caching rather than risking cross-scope leakage.
    """
    norm_inst = _safe_str(institute_id) or None
    if case_scope is None:
        return f"institute:{norm_inst}" if norm_inst else "all"

    from ..doctor_case_scope import is_department_case_scope
    from ..ordinary_case_owner import OrdinaryBrowseScope

    if isinstance(case_scope, OrdinaryBrowseScope):
        if norm_inst and norm_inst != case_scope.institute_id:
            return f"conflict:{norm_inst}:{case_scope.institute_id}"
        return f"ordinary:{case_scope.institute_id}:{case_scope.raw_institute}:{case_scope.epoch}"

    if hasattr(case_scope, "doctor_name"):
        scope_inst = _safe_str(getattr(case_scope, "institute_id", None))
        if norm_inst and scope_inst and norm_inst != scope_inst:
            return f"conflict:{norm_inst}:{scope_inst}"
        refs_hash = _canonical_hash(sorted(getattr(case_scope, "case_refs", ())))[:16]
        dept = _safe_str(getattr(case_scope, "department", None))
        doctor = _safe_str(getattr(case_scope, "doctor_name", None))
        return f"doctor:{scope_inst or norm_inst or ''}:{dept}:{doctor}:{refs_hash}"[:256]

    if is_department_case_scope(case_scope):
        scope_inst = _safe_str(getattr(case_scope, "institute_id", None))
        if norm_inst and scope_inst and norm_inst != scope_inst:
            return f"conflict:{norm_inst}:{scope_inst}"
        return f"department:{scope_inst or norm_inst or ''}:{case_scope.normalized_department()}"[:256]

    if (
        not hasattr(case_scope, "department")
        and hasattr(case_scope, "institute_id")
    ):
        scope_inst = _safe_str(getattr(case_scope, "institute_id", None)) or None
        if norm_inst and scope_inst and norm_inst != scope_inst:
            return f"conflict:{norm_inst}:{scope_inst}"
        eff_inst = scope_inst or norm_inst
        return f"institute:{eff_inst}" if eff_inst else "all"

    return None


def build_snapshot_key(
    *,
    view_kind: str,
    scope_key: str,
    department: Optional[str],
    period: str,
    rule_set_key: str,
    rule_set_version: str,
    source_key: str,
) -> str:
    """Build the primary key (64-char SHA-256 hex) for a logical snapshot slot."""
    return _canonical_hash(
        [
            SNAPSHOT_SCHEMA_VERSION,
            view_kind,
            scope_key,
            department or "",
            period or "",
            rule_set_key,
            rule_set_version,
            source_key,
        ]
    )


def _pg_table_digest(conn: Any, table: Table, cols: Sequence[Any]) -> Optional[tuple[str, ...]]:
    if not cols:
        return None
    row_sig = func.concat_ws(
        "|",
        *(func.coalesce(sa.cast(col, sa.String), "") for col in cols),
    )
    row_hash = func.hashtext(row_sig)
    agg = conn.execute(
        select(
            func.count().label("cnt"),
            func.coalesce(func.sum(sa.cast(row_hash, sa.BigInteger)), 0).label("sum_hash"),
            func.coalesce(func.bit_xor(row_hash), 0).label("xor_hash"),
        ).select_from(table)
    ).first()
    if agg is None:
        return None
    return tuple("" if v is None else str(v) for v in agg)


def _sqlite_table_digest(conn: Any, table: Table, cols: Sequence[Any]) -> Optional[tuple[str, ...]]:
    """Fast scalar aggregate digest for SQLite (1 row transfer, no Python row loop)."""
    if not cols:
        return None
    # Sample length + first/middle/last character codes on key identity/name/dept/physician
    # columns so inserts, deletes, same-length Chinese renames (e.g. 内科一 -> 内科二 or
    # 心内科 -> 心外科), and timestamp updates all reliably invalidate the digest in <5ms.
    weight_exprs = []
    max_exprs = []
    for idx, col in enumerate(cols):
        txt = func.coalesce(sa.cast(col, sa.String), "")
        prime = idx * 2 + 3
        weight_exprs.append(func.length(txt) * prime)
        if col.name in {
            "dept_name",
            "discharge_dept_name",
            "admission_dept_name",
            "name",
            "visit_id",
            "attending_physician_sign",
        }:
            mid_pos = (func.length(txt) + 1) / 2
            weight_exprs.append(func.coalesce(func.unicode(func.substr(txt, 1, 1)), 0) * (prime + 17))
            weight_exprs.append(func.coalesce(func.unicode(func.substr(txt, mid_pos, 1)), 0) * (prime + 31))
            weight_exprs.append(func.coalesce(func.unicode(func.substr(txt, -1, 1)), 0) * (prime + 53))
        if col.name in {"visit_id", "last_modified_datetime", "update_time", "discharge_time", "discharge_datetime"}:
            max_exprs.append(func.max(txt))
    row_score = weight_exprs[0]
    for expr in weight_exprs[1:]:
        row_score = row_score + expr
    agg = conn.execute(
        select(
            func.count().label("cnt"),
            func.coalesce(func.sum(row_score), 0).label("sum_score"),
            *max_exprs,
        ).select_from(table)
    ).first()
    if agg is None:
        return None
    return tuple("" if v is None else str(v) for v in agg)


def _table_digest(conn: Any, table: Table, cols: Sequence[Any], *, dialect_name: str) -> Optional[tuple[str, ...]]:
    if dialect_name == "postgresql":
        return _pg_table_digest(conn, table, cols)
    return _sqlite_table_digest(conn, table, cols)


_CDM_WATERMARK_COLS = (
    "institute_id",
    "patient_id",
    "visit_id",
    "name",
    "discharge_dept_name",
    "admission_dept_name",
    "dept_name",
    "attending_physician_sign",
    "last_modified_datetime",
    "last_modified_time",
    "update_time",
    "record_datetime",
    "record_time",
    "discharge_datetime",
    "discharge_time",
    "discharge_date",
    "admission_datetime",
    "admission_date",
    "record_status",
    "doc_status",
    "status",
    "is_deleted",
)
# P1-2: inpat_registration 在 reader_policy.json 中为列级授权（full=false），
# 不得探测未授权列（record_status/doc_status/status/is_deleted），否则 medqc_cdm_ro 会报 42501。
_INPAT_REGISTRATION_WATERMARK_COLS = (
    "institute_id",
    "patient_id",
    "visit_id",
    "name",
    "discharge_dept_name",
    "admission_dept_name",
    "dept_name",
    "attending_physician_sign",
    "update_time",
    "last_modified_datetime",
    "discharge_datetime",
    "admission_datetime",
)
_EXTRA_CDM_TS_CANDIDATES = (
    "update_time",
    "last_modified_datetime",
    "submit_datetime",
    "record_datetime",
    "record_time",
    "death_datetime",
    "consultation_datetime",
    "consultation_time",
    "transfution_datetime",
    "surgery_end_datetime",
    "surgery_begin_datetime",
    "surgery_end_time",
    "surgery_begin_time",
)
_SKIPPABLE_CDM_PGCODES = frozenset({"42501", "42P01"})
_EXTRA_TABLE_SKIP_DIGEST_COLS = frozenset(
    {"defect_snapshot", "entries_json", "payload_json", "envelope_json"}
)

_REFLECTED_CDM_TABLES_LOCK = RLock()
_REFLECTED_CDM_TABLES: Dict[tuple[int, Optional[str], str], Table] = {}
_TRACKED_REFLECT_ENGINE_IDS: set[int] = set()


def _evict_reflected_cdm_tables(engine_id: int) -> None:
    with _REFLECTED_CDM_TABLES_LOCK:
        stale = [k for k in _REFLECTED_CDM_TABLES if k[0] == engine_id]
        for k in stale:
            _REFLECTED_CDM_TABLES.pop(k, None)
        _TRACKED_REFLECT_ENGINE_IDS.discard(engine_id)


def _get_reflected_cdm_table(engine: Any, schema: Optional[str], table_name: str) -> Table:
    return get_cached_cdm_table(engine, table_name, schema=schema)


def get_cached_cdm_table(
    engine: Any, table_name: str, *, schema: Optional[str] = "cdm"
) -> Table:
    """Cache reflected SQLAlchemy Core ``Table`` per Engine with weakref auto-eviction.

    Each table is reflected into its own isolated ``MetaData()`` before publication
    so concurrent worker threads never mutate a shared ``MetaData`` container.
    """
    engine_id = id(engine)
    key = (engine_id, schema, table_name)
    with _REFLECTED_CDM_TABLES_LOCK:
        tbl = _REFLECTED_CDM_TABLES.get(key)
        if tbl is not None:
            return tbl
        if engine_id not in _TRACKED_REFLECT_ENGINE_IDS:
            try:
                weakref.finalize(engine, _evict_reflected_cdm_tables, engine_id)
                _TRACKED_REFLECT_ENGINE_IDS.add(engine_id)
            except TypeError:
                pass
    tbl = Table(table_name, MetaData(), schema=schema, autoload_with=engine)
    with _REFLECTED_CDM_TABLES_LOCK:
        existing = _REFLECTED_CDM_TABLES.get(key)
        if existing is not None:
            return existing
        _REFLECTED_CDM_TABLES[key] = tbl
    return tbl


def clear_reflected_cdm_tables(engine: Any = None) -> None:
    """Clear cached reflected CDM tables (all engines or a specific engine)."""
    with _REFLECTED_CDM_TABLES_LOCK:
        if engine is None:
            _REFLECTED_CDM_TABLES.clear()
            return
        engine_id = id(engine)
        stale = [k for k in _REFLECTED_CDM_TABLES if k[0] == engine_id]
        for k in stale:
            _REFLECTED_CDM_TABLES.pop(k, None)


def _read_ordinary_receipt_watermark(
    conn: Any,
    *,
    dialect_name: str,
    source_epoch: Optional[str] = None,
) -> Optional[tuple[Any, ...]]:
    """Read sync_delivery.receipt & sync_delivery.contract watermark on PG.

    Note: ``source_epoch`` is PostgreSQL ``uuid`` and ``generation``/``activation``
    are ``bigint`` in ``target_migrations/001_delivery_receipts.sql``, so every
    non-text column must be explicitly ``CAST(... AS TEXT)`` before ``COALESCE(..., '')``.
    When a valid UUID ``source_epoch`` is supplied, filter on the leading PK column
    ``(source_epoch, interface_name)`` to avoid scanning all 2M+ receipt rows.
    """
    if dialect_name != "postgresql":
        return None
    epoch_param: Optional[str] = None
    if source_epoch:
        try:
            epoch_param = str(uuid.UUID(str(source_epoch).strip()))
        except (ValueError, TypeError, AttributeError):
            epoch_param = None
    try:
        receipt_where = (
            "WHERE source_epoch = CAST(:epoch AS uuid) "
            "AND interface_name IN ('web.admission_record', 'web.discharge_record')"
            if epoch_param is not None
            else "WHERE interface_name IN ('web.admission_record', 'web.discharge_record')"
        )
        receipt_sql = f"""
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CAST(hashtext(concat_ws('|',
                        COALESCE(CAST(interface_name AS TEXT), ''),
                        COALESCE(CAST(target_key_hash AS TEXT), ''),
                        COALESCE(CAST(generation AS TEXT), ''),
                        COALESCE(CAST(source_epoch AS TEXT), ''),
                        COALESCE(CAST(activation AS TEXT), ''),
                        COALESCE(CAST(mapping_hash AS TEXT), '')
                    )) AS BIGINT)), 0),
                    COALESCE(BIT_XOR(hashtext(concat_ws('|',
                        COALESCE(CAST(interface_name AS TEXT), ''),
                        COALESCE(CAST(target_key_hash AS TEXT), ''),
                        COALESCE(CAST(generation AS TEXT), ''),
                        COALESCE(CAST(source_epoch AS TEXT), ''),
                        COALESCE(CAST(activation AS TEXT), ''),
                        COALESCE(CAST(mapping_hash AS TEXT), '')
                    ))), 0)
                FROM sync_delivery.receipt
                {receipt_where}
                """
        receipt_agg = (
            conn.execute(text(receipt_sql), {"epoch": epoch_param}).first()
            if epoch_param is not None
            else conn.execute(text(receipt_sql)).first()
        )
        contract_agg = conn.execute(
            text(
                """
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CAST(hashtext(concat_ws('|',
                        COALESCE(CAST(interface_name AS TEXT), ''),
                        COALESCE(CAST(source_epoch AS TEXT), ''),
                        COALESCE(CAST(activation AS TEXT), ''),
                        COALESCE(CAST(mapping_hash AS TEXT), '')
                    )) AS BIGINT)), 0),
                    COALESCE(BIT_XOR(hashtext(concat_ws('|',
                        COALESCE(CAST(interface_name AS TEXT), ''),
                        COALESCE(CAST(source_epoch AS TEXT), ''),
                        COALESCE(CAST(activation AS TEXT), ''),
                        COALESCE(CAST(mapping_hash AS TEXT), '')
                    ))), 0)
                FROM sync_delivery.contract
                WHERE interface_name IN ('web.admission_record', 'web.discharge_record')
                """
            )
        ).first()
        if receipt_agg is None or contract_agg is None:
            return None
        return (
            tuple("" if v is None else str(v) for v in receipt_agg),
            tuple("" if v is None else str(v) for v in contract_agg),
        )
    except Exception as exc:
        logger.debug("ordinary_receipt_watermark_failed err=%s", exc)
        return None


def _pgcode_from_exc(exc: BaseException) -> Optional[str]:
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "pgcode", None) or getattr(exc, "pgcode", None)
    return str(code).strip() if code else None


def _read_extra_cdm_tables_watermark(
    executor: Any,
    *,
    bind: Any,
    schema: Optional[str],
    extra_cdm_tables: Sequence[str],
) -> list[tuple[str, Any]]:
    """Read SAVEPOINT-isolated lightweight (COUNT(*), MAX(ts)) digests for extra CDM tables.

    Gracefully skips tables that return PG 42501 (permission denied on medqc_cdm_ro)
    or 42P01 (undefined table) without aborting the outer transaction.
    """
    if not extra_cdm_tables:
        return []
    eng = getattr(bind, "engine", bind)
    begin_nested = getattr(executor, "begin_nested", None)
    digests: list[tuple[str, Any]] = []
    for table_name in sorted(set(str(t).strip() for t in extra_cdm_tables if str(t).strip())):
        if not cached_engine_has_table(eng, table_name, schema=schema):
            digests.append((table_name, "missing"))
            continue
        try:
            # Reflect outside SAVEPOINT so SQLite StaticPool does not reuse and
            # rollback the shared DBAPI connection while a savepoint is active.
            tbl = _get_reflected_cdm_table(eng, schema, table_name)
            ts_col = next(
                (tbl.c[c] for c in _EXTRA_CDM_TS_CANDIDATES if c in tbl.c),
                None,
            )
            ctx = begin_nested() if callable(begin_nested) else nullcontext()
            with ctx:
                if ts_col is not None:
                    row = executor.execute(
                        select(
                            func.count(),
                            func.max(sa.cast(ts_col, sa.String)),
                        ).select_from(tbl)
                    ).first()
                    cnt = int(row[0] or 0) if row else 0
                    max_ts = "" if (not row or row[1] is None) else str(row[1])
                else:
                    row = executor.execute(select(func.count()).select_from(tbl)).first()
                    cnt = int(row[0] or 0) if row else 0
                    max_ts = ""
                digests.append((table_name, (cnt, max_ts)))
        except sa.exc.ProgrammingError as exc:
            pgcode = _pgcode_from_exc(exc)
            if pgcode in _SKIPPABLE_CDM_PGCODES:
                digests.append((table_name, f"skipped:{pgcode}"))
                continue
            raise
    return digests


def _read_single_db_cdm_watermark(
    session: Session,
    *,
    extra_cdm_tables: Sequence[str] = (),
) -> Optional[str]:
    """Compute a fast scalar CDM watermark in single-DB mode (respecting split schema)."""
    from ...database.models.cdm import (
        DischargeRecord,
        HospitalizationStatusProjection,
        InpatRegistration,
        MedicalRecordFrontpage,
    )
    from ..clinical_read import clinical_read_schema

    if not hasattr(session, "get_bind"):
        return None
    try:
        bind = session.get_bind()
        if bind is None:
            return None
        eng = getattr(bind, "engine", bind)
        dialect_name = getattr(getattr(eng, "dialect", None), "name", "")
        schema = clinical_read_schema()
        parts: list[Any] = ["single_db", schema or "default"]

        def _scan() -> Optional[str]:
            conn = session.connection()
            if schema:
                conn = conn.execution_options(schema_translate_map={None: schema})
            for model, col_names in (
                (
                    MedicalRecordFrontpage,
                    (
                        "institute_id",
                        "patient_id",
                        "visit_id",
                        "name",
                        "discharge_dept_name",
                        "admission_dept_name",
                        "attending_physician_sign",
                        "last_modified_datetime",
                        "update_time",
                    ),
                ),
                (
                    DischargeRecord,
                    (
                        "institute_id",
                        "patient_id",
                        "visit_id",
                        "dept_name",
                        "discharge_datetime",
                        "last_modified_datetime",
                        "update_time",
                    ),
                ),
                (
                    InpatRegistration,
                    (
                        "institute_id",
                        "patient_id",
                        "visit_id",
                        "name",
                        "discharge_dept_name",
                        "admission_dept_name",
                        "attending_physician_sign",
                        "last_modified_datetime",
                        "update_time",
                    ),
                ),
                (
                    HospitalizationStatusProjection,
                    (
                        "institute_id",
                        "patient_id",
                        "visit_id",
                        "current_status",
                        "updated_at",
                    ),
                ),
            ):
                tbl = model.__table__
                if not cached_engine_has_table(eng, tbl.name, schema=schema):
                    parts.append((tbl.name, None))
                    continue
                cols = [tbl.c[c] for c in col_names if c in tbl.c]
                digest = _table_digest(conn, tbl, cols, dialect_name=dialect_name)
                if digest is None:
                    return None
                parts.append((tbl.name, digest))
            if extra_cdm_tables:
                extra_schema = schema
                if extra_schema and dialect_name == "sqlite":
                    if extra_schema not in sa_inspect(eng).get_schema_names():
                        extra_schema = None
                parts.append(
                    (
                        "extra_cdm",
                        _read_extra_cdm_tables_watermark(
                            session,
                            bind=eng,
                            schema=extra_schema,
                            extra_cdm_tables=extra_cdm_tables,
                        ),
                    )
                )
            return serialize_watermark(parts)

        begin_nested = getattr(session, "begin_nested", None)
        if callable(begin_nested):
            with begin_nested():
                return _scan()
        return _scan()
    except Exception as exc:
        logger.warning("cdm_home_watermark_failed error_type=%s", type(exc).__name__)
        return None


def read_cdm_home_watermark(
    session: Session,
    *,
    case_scope: Any = None,
    extra_cdm_tables: Sequence[str] = (),
) -> Optional[str]:
    """Read a fast, strict CDM watermark covering records and (for OrdinaryBrowseScope) receipts."""
    from ...database import clinical_connection

    is_ordinary = False
    if case_scope is not None:
        from ..ordinary_case_owner import OrdinaryBrowseScope
        is_ordinary = isinstance(case_scope, OrdinaryBrowseScope)

    if clinical_connection.configured():
        clinical_engine = clinical_connection.get_engine()
        if clinical_engine is None:
            return None
        dialect_name = getattr(getattr(clinical_engine, "dialect", None), "name", "")
        has_catalog = (
            cached_engine_has_table(clinical_engine, "admission_record", schema="cdm")
            and cached_engine_has_table(clinical_engine, "discharge_record", schema="cdm")
        )
        if not has_catalog:
            if is_ordinary:
                return None
            with Session(clinical_engine) as cdm_session:
                return _read_single_db_cdm_watermark(
                    cdm_session, extra_cdm_tables=extra_cdm_tables
                )
        try:
            parts: list[Any] = ["independent_cdm"]
            with clinical_engine.connect() as conn:
                for name in ("admission_record", "discharge_record", "inpat_registration"):
                    if name == "inpat_registration" and not cached_engine_has_table(
                        clinical_engine, name, schema="cdm"
                    ):
                        parts.append((name, None))
                        continue
                    tbl = _get_reflected_cdm_table(clinical_engine, "cdm", name)
                    allowed_cols = (
                        _INPAT_REGISTRATION_WATERMARK_COLS
                        if name == "inpat_registration"
                        else _CDM_WATERMARK_COLS
                    )
                    cols = [tbl.c[c] for c in allowed_cols if c in tbl.c]
                    digest = _table_digest(conn, tbl, cols, dialect_name=dialect_name)
                    if digest is None:
                        return None
                    parts.append((name, digest))
                if extra_cdm_tables:
                    parts.append(
                        (
                            "extra_cdm",
                            _read_extra_cdm_tables_watermark(
                                conn,
                                bind=clinical_engine,
                                schema="cdm",
                                extra_cdm_tables=extra_cdm_tables,
                            ),
                        )
                    )
                if is_ordinary:
                    receipt_wm = _read_ordinary_receipt_watermark(
                        conn,
                        dialect_name=dialect_name,
                        source_epoch=getattr(case_scope, "epoch", None),
                    )
                    if receipt_wm is None:
                        # Fail-closed: if receipt watermark cannot be verified, skip caching.
                        return None
                    parts.append(("ordinary_receipts", case_scope.raw_institute, case_scope.epoch, receipt_wm))
            return serialize_watermark(parts)
        except Exception as exc:
            logger.warning("cdm_home_watermark_failed error_type=%s", type(exc).__name__)
            return None

    if is_ordinary:
        return None
    return _read_single_db_cdm_watermark(session, extra_cdm_tables=extra_cdm_tables)


def _is_snapshot_table_ready(session: Session, db_scope: str) -> bool:
    now_mono = monotonic()
    with _SNAPSHOT_TABLE_READY_LOCK:
        cached = _SNAPSHOT_TABLE_READY_CACHE.get(db_scope)
        if cached is not None:
            ready, checked_at = cached
            if ready or (now_mono - checked_at) < _SNAPSHOT_TABLE_RETRY_SECONDS:
                return ready

    bind = session.get_bind() if hasattr(session, "get_bind") else None
    if bind is None:
        return False
    eng = getattr(bind, "engine", bind)
    dialect_name = getattr(getattr(eng, "dialect", None), "name", "")
    schema = _PG_SCHEMA if dialect_name == "postgresql" else None
    ready = False
    try:
        # Probe directly (not cached_engine_has_table) so runtime migration recovery works after TTL.
        ready = bool(sa_inspect(eng).has_table(QC_HOME_SNAPSHOTS_TABLE_NAME, schema=schema))
    except Exception:
        ready = False
    with _SNAPSHOT_TABLE_READY_LOCK:
        _SNAPSHOT_TABLE_READY_CACHE[db_scope] = (ready, now_mono)
    return ready


def load_qc_home_snapshot(
    session: Session,
    *,
    db_scope: str,
    snapshot_key: str,
    business_watermark: str,
    cdm_watermark: str,
) -> Optional[Dict[str, Any]]:
    """Load a validated snapshot from L1 memory LRU or L2 persistent DB table.

    Never raises; gracefully degrades to ``None`` if the table is unmigrated
    or temporarily unavailable.
    """
    mem_key = (db_scope, snapshot_key, business_watermark, cdm_watermark)
    with _CACHE_LOCK:
        cached = _L1_SNAPSHOT_CACHE.get(mem_key)
        if cached is not None:
            _L1_SNAPSHOT_CACHE.move_to_end(mem_key)
            return deepcopy(cached)

    if not _is_snapshot_table_ready(session, db_scope):
        return None

    bind = session.get_bind() if hasattr(session, "get_bind") else None
    if bind is None:
        return None
    eng = getattr(bind, "engine", bind)
    dialect_name = getattr(getattr(eng, "dialect", None), "name", "")
    tbl = table_for_dialect(dialect_name)

    def _query_db() -> Optional[Dict[str, Any]]:
        row = session.execute(
            select(
                tbl.c.business_watermark,
                tbl.c.cdm_watermark,
                tbl.c.payload_json,
            ).where(tbl.c.snapshot_key == snapshot_key)
        ).mappings().first()
        if row is None:
            return None
        if (
            _safe_str(row.get("business_watermark")) != business_watermark
            or _safe_str(row.get("cdm_watermark")) != cdm_watermark
        ):
            return None
        raw_payload = row.get("payload_json")
        if not isinstance(raw_payload, str) or not raw_payload.strip():
            return None
        parsed = json.loads(raw_payload)
        return parsed if isinstance(parsed, dict) else None

    try:
        begin_nested = getattr(session, "begin_nested", None)
        if callable(begin_nested):
            with begin_nested():
                loaded = _query_db()
        else:
            loaded = _query_db()
    except Exception:
        with _SNAPSHOT_TABLE_READY_LOCK:
            _SNAPSHOT_TABLE_READY_CACHE[db_scope] = (False, monotonic())
        return None

    if loaded is None:
        return None

    with _CACHE_LOCK:
        _L1_SNAPSHOT_CACHE[mem_key] = deepcopy(loaded)
        _L1_SNAPSHOT_CACHE.move_to_end(mem_key)
        while len(_L1_SNAPSHOT_CACHE) > _L1_SNAPSHOT_CACHE_MAX:
            _L1_SNAPSHOT_CACHE.popitem(last=False)
    return loaded


def save_qc_home_snapshot(
    session: Optional[Session],
    *,
    db_scope: str,
    snapshot_key: str,
    view_kind: str,
    scope_key: str,
    department: Optional[str],
    period: str,
    rule_set_key: str,
    rule_set_version: str,
    source_key: str,
    business_watermark: str,
    cdm_watermark: str,
    payload: Dict[str, Any],
    bind: Any = None,
) -> bool:
    """Store snapshot in L1 memory LRU and (if migrated) upsert into L2 DB table.

    Writes to L2 on an isolated short transaction via ``engine.begin()`` so:
    1. Read-only caller sessions that never call ``commit()`` still persist L2 rows;
    2. Any missing-table, read-only-replica, or serialization error never affects
       the caller's request or transaction.
    """
    mem_key = (db_scope, snapshot_key, business_watermark, cdm_watermark)
    with _CACHE_LOCK:
        _L1_SNAPSHOT_CACHE[mem_key] = deepcopy(payload)
        _L1_SNAPSHOT_CACHE.move_to_end(mem_key)
        while len(_L1_SNAPSHOT_CACHE) > _L1_SNAPSHOT_CACHE_MAX:
            _L1_SNAPSHOT_CACHE.popitem(last=False)

    resolved_bind = bind
    if resolved_bind is None and session is not None and hasattr(session, "get_bind"):
        resolved_bind = session.get_bind()
    if resolved_bind is None:
        return False
    eng = getattr(resolved_bind, "engine", resolved_bind)
    if session is not None:
        if not _is_snapshot_table_ready(session, db_scope):
            return False
    else:
        with _SNAPSHOT_TABLE_READY_LOCK:
            cached_ready = _SNAPSHOT_TABLE_READY_CACHE.get(db_scope)
        if cached_ready is not None and not cached_ready[0]:
            return False
        dialect_probe = getattr(getattr(eng, "dialect", None), "name", "")
        schema_probe = _PG_SCHEMA if dialect_probe == "postgresql" else None
        try:
            ready = bool(sa_inspect(eng).has_table(QC_HOME_SNAPSHOTS_TABLE_NAME, schema=schema_probe))
        except Exception:
            ready = False
        with _SNAPSHOT_TABLE_READY_LOCK:
            _SNAPSHOT_TABLE_READY_CACHE[db_scope] = (ready, monotonic())
        if not ready:
            return False

    dialect_name = getattr(getattr(eng, "dialect", None), "name", "")
    tbl = table_for_dialect(dialect_name)
    now_utc = datetime.now(timezone.utc)
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    values = {
        "snapshot_key": snapshot_key,
        "view_kind": view_kind[:32],
        "scope_key": scope_key[:256],
        "department": (department or "")[:128],
        "period": (period or "")[:64],
        "rule_set_key": rule_set_key[:64],
        "rule_set_version": rule_set_version[:64],
        "source_key": source_key[:256],
        "business_watermark": business_watermark[:256],
        "cdm_watermark": cdm_watermark[:256],
        "payload_json": payload_json,
        "generated_at": now_utc,
        "updated_at": now_utc,
    }

    def _build_upsert_stmt() -> Any:
        if dialect_name == "postgresql":
            stmt = pg_insert(tbl).values(**values)
            return stmt.on_conflict_do_update(
                index_elements=["snapshot_key"],
                set_={
                    "business_watermark": stmt.excluded.business_watermark,
                    "cdm_watermark": stmt.excluded.cdm_watermark,
                    "payload_json": stmt.excluded.payload_json,
                    "generated_at": stmt.excluded.generated_at,
                    "updated_at": stmt.excluded.updated_at,
                },
            )
        if dialect_name == "sqlite":
            stmt = sqlite_insert(tbl).values(**values)
            return stmt.on_conflict_do_update(
                index_elements=["snapshot_key"],
                set_={
                    "business_watermark": stmt.excluded.business_watermark,
                    "cdm_watermark": stmt.excluded.cdm_watermark,
                    "payload_json": stmt.excluded.payload_json,
                    "generated_at": stmt.excluded.generated_at,
                    "updated_at": stmt.excluded.updated_at,
                },
            )
        return None

    try:
        stmt = _build_upsert_stmt()
        # For SQLite StaticPool when an open read-only session holds the sole connection,
        # commit on that session only if it has no pending ORM writes; otherwise use eng.begin().
        if (
            dialect_name == "sqlite"
            and session is not None
            and hasattr(session, "in_transaction")
            and session.in_transaction()
            and not getattr(session, "new", None)
            and not getattr(session, "dirty", None)
            and not getattr(session, "deleted", None)
        ):
            with session.begin_nested():
                session.execute(stmt)
            session.commit()
            return True
        with eng.begin() as conn:
            if stmt is not None:
                conn.execute(stmt)
            else:
                conn.execute(tbl.delete().where(tbl.c.snapshot_key == snapshot_key))
                conn.execute(tbl.insert().values(**values))
        return True
    except Exception:
        logger.debug(
            "qc_home_snapshot_persist_skipped key=%s view=%s",
            snapshot_key[:12],
            view_kind,
            exc_info=True,
        )
        return False


def build_workstation_qc_summary_snapshot_context(
    session: Session,
    *,
    hospital_status: str,
    department: Optional[str],
    case_scope: Any = None,
) -> Optional[Dict[str, Any]]:
    """Build L1+L2 snapshot lookup context for ``POST /workstation/qc-summary`` totals.

    Reuses ``qc_home_snapshots`` with ``view_kind='workstation_qc_summary'`` and
    stores ``hospital_status`` in the ``period`` dimension (zero schema changes).
    Returns ``None`` whenever watermarks or scope cannot be strictly verified.
    """
    if session is None or not hasattr(session, "get_bind"):
        return None
    scope_key = serialize_scope_key(case_scope=case_scope, institute_id=None)
    if not scope_key:
        return None
    try:
        from ...database import clinical_connection
        from .. import custom_qc_workspace_service as _workspace_module
        from ..luxian_0609_result_schema import RULE_SET_VERSION as LUXIAN_0609_RULE_SET_VERSION
        from ..luxian_0609_rule_catalog import LUXIAN_0609_RULE_SET_KEY

        db_scope = _workspace_module._session_cache_scope_key(session)
        if db_scope is None:
            return None
        _workspace_module.register_summary_cache_scope_eviction_callback(
            lambda evicted_scope: clear_qc_home_snapshot_caches(db_scope=evicted_scope)
        )
        ws = _workspace_module.CustomQCWorkspaceService(readonly=True)
        raw_business_wm = ws._read_luxian_summary_watermark(session)
        if raw_business_wm is None:
            return None
        cdm_watermark = read_cdm_home_watermark(session, case_scope=case_scope)
        if not cdm_watermark:
            return None
        source_key = serialize_source_key(clinical_connection)
        business_watermark = serialize_watermark(raw_business_wm)
        norm_status = _safe_str(hospital_status, "all").lower() or "all"
        norm_dept = _safe_str(department)
        snapshot_key = build_snapshot_key(
            view_kind="workstation_qc_summary",
            scope_key=scope_key,
            department=norm_dept,
            period=norm_status,
            rule_set_key=LUXIAN_0609_RULE_SET_KEY,
            rule_set_version=LUXIAN_0609_RULE_SET_VERSION,
            source_key=source_key,
        )
        return {
            "db_scope": db_scope,
            "snapshot_key": snapshot_key,
            "view_kind": "workstation_qc_summary",
            "scope_key": scope_key,
            "department": norm_dept,
            "period": norm_status,
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": LUXIAN_0609_RULE_SET_VERSION,
            "source_key": source_key,
            "business_watermark": business_watermark,
            "raw_business_watermark": raw_business_wm,
            "cdm_watermark": cdm_watermark,
        }
    except Exception:
        return None


def _sqlite_extra_table_digest(
    session: Session, tbl: Table, cols: Sequence[Any]
) -> Optional[tuple[int, str]]:
    """Fast scalar aggregate digest for SQLite auxiliary tables without updated_at."""
    if not cols:
        row = session.execute(select(func.count()).select_from(tbl)).first()
        return (int(row[0] or 0), "") if row is not None else None
    weight_exprs = []
    max_exprs = []
    for idx, col in enumerate(cols):
        txt = func.coalesce(sa.cast(col, sa.String), "")
        prime = idx * 2 + 3
        mid_pos = (func.length(txt) + 1) / 2
        weight_exprs.append(func.length(txt) * prime)
        weight_exprs.append(
            func.coalesce(func.unicode(func.substr(txt, 1, 1)), 0) * (prime + 17)
        )
        weight_exprs.append(
            func.coalesce(func.unicode(func.substr(txt, mid_pos, 1)), 0) * (prime + 31)
        )
        weight_exprs.append(
            func.coalesce(func.unicode(func.substr(txt, -1, 1)), 0) * (prime + 53)
        )
        if col.name in {
            "reviewed_at",
            "published_at",
            "retired_at",
            "created_at",
            "version_seq",
            "version",
            "id",
        }:
            max_exprs.append(func.max(txt))
    row_score = weight_exprs[0]
    for expr in weight_exprs[1:]:
        row_score = row_score + expr
    agg = session.execute(
        select(
            func.count().label("cnt"),
            func.coalesce(func.sum(row_score), 0).label("sum_score"),
            *max_exprs,
        ).select_from(tbl)
    ).first()
    if agg is None:
        return None
    cnt = int(agg[0] or 0)
    token = "|".join("" if v is None else str(v) for v in agg[1:])
    return cnt, token


def _pg_extra_table_stat_token(
    session: Session, table_name: str, schema: Optional[str]
) -> str:
    try:
        with session.begin_nested():
            row = session.execute(
                text(
                    "SELECT COALESCE(n_tup_ins, 0) + COALESCE(n_tup_upd, 0) + COALESCE(n_tup_del, 0) "
                    "FROM pg_stat_user_tables "
                    "WHERE relname = :tbl AND schemaname = COALESCE(:schema, current_schema())"
                ),
                {"tbl": table_name, "schema": schema},
            ).first()
        return str(int(row[0] or 0)) if row is not None else ""
    except Exception:
        return ""


def _read_extra_tables_watermark(
    session: Session,
    extra_tables: Sequence[str],
) -> Optional[tuple[tuple[str, int, str], ...]]:
    """Read lightweight change-sensitive watermarks for auxiliary report tables.

    - Dynamically resolves schema (``qc`` then default/public on PostgreSQL;
      default then ``qc`` on SQLite) to support both split-schema and single-schema PG.
    - Detects in-place UPDATEs even on tables without ``updated_at``
      (e.g. ``qc_record_reviews``, ``qc_rule_set_versions``, ``qc_scoring_items``,
      ``qc_scoring_groups``).
    - Fails closed (returns ``None``) on unexpected probe errors so callers bypass cache
      rather than pinning a constant error sentinel.
    """
    if not extra_tables:
        return ()
    bind = session.get_bind() if hasattr(session, "get_bind") else None
    if bind is None:
        return None
    eng = getattr(bind, "engine", bind)
    dialect_name = str(getattr(getattr(eng, "dialect", None), "name", "") or "").lower()
    schema_candidates: tuple[Optional[str], ...] = (
        (_PG_SCHEMA, None) if dialect_name == "postgresql" else (None, _PG_SCHEMA)
    )
    results: list[tuple[str, int, str]] = []
    for table_name in sorted(set(str(t).strip() for t in extra_tables if str(t).strip())):
        resolved_schema: Optional[str] = None
        found = False
        for candidate in schema_candidates:
            if cached_engine_has_table(eng, table_name, schema=candidate):
                resolved_schema = candidate
                found = True
                break
        if not found:
            results.append((table_name, 0, ""))
            continue
        qualified = (
            f'"{resolved_schema}"."{table_name}"'
            if resolved_schema
            else f'"{table_name}"'
        )
        try:
            tbl = _get_reflected_cdm_table(eng, resolved_schema, table_name)
            col_names = set(tbl.c.keys())
            if "updated_at" in col_names:
                with session.begin_nested():
                    extra_ver = (
                        ", MAX(version_seq)"
                        if "version_seq" in col_names
                        else (", MAX(version)" if "version" in col_names else "")
                    )
                    row = session.execute(
                        text(
                            f"SELECT COUNT(*), MAX(updated_at){extra_ver} FROM {qualified}"
                        )
                    ).first()
                if row is None:
                    return None
                cnt = int(row[0] or 0)
                token = str(row[1] or "")
                if extra_ver:
                    token = f"{token}|v:{'' if row[2] is None else row[2]}"
                if dialect_name == "postgresql":
                    stat_tok = _pg_extra_table_stat_token(
                        session, table_name, resolved_schema
                    )
                    if stat_tok:
                        token = f"{token}|pg:{stat_tok}"
                results.append((table_name, cnt, token))
                continue

            digest_cols = [
                tbl.c[c]
                for c in tbl.c.keys()
                if c not in _EXTRA_TABLE_SKIP_DIGEST_COLS
            ] or list(tbl.c)
            if dialect_name == "postgresql":
                with session.begin_nested():
                    pg_dig = _pg_table_digest(session, tbl, digest_cols)
                if pg_dig is None:
                    return None
                cnt = int(pg_dig[0] or 0)
                token = "|".join(pg_dig[1:])
                stat_tok = _pg_extra_table_stat_token(
                    session, table_name, resolved_schema
                )
                if stat_tok:
                    token = f"{token}|pg:{stat_tok}"
                results.append((table_name, cnt, token))
            else:
                with session.begin_nested():
                    sq_dig = _sqlite_extra_table_digest(session, tbl, digest_cols)
                if sq_dig is None:
                    return None
                cnt, token = sq_dig
                results.append((table_name, cnt, token))
        except Exception as exc:
            logger.warning(
                "extra_tables_watermark_failed table=%s error_type=%s",
                table_name,
                type(exc).__name__,
            )
            return None
    return tuple(results)


def read_or_compute_analytics_snapshot(
    *,
    view_kind: str,
    filter_params: Mapping[str, Any],
    compute_fn: Callable[[], Dict[str, Any]],
    department: Optional[str] = None,
    institute_id: Optional[str] = None,
    case_scope: Any = None,
    extra_tables: Sequence[str] = (),
    extra_cdm_tables: Sequence[str] = (),
) -> Dict[str, Any]:
    """Generic L1+L2 watermark snapshot wrapper for heavy analytics/report endpoints.

    Reuses ``qc.qc_home_snapshots`` with zero schema changes. Automatically
    falls back to ``compute_fn()`` whenever DB session or watermarks are
    unavailable (including unit tests without a real DB).
    """
    from ...database import clinical_connection
    from ...database.connection import SessionLocal
    from .. import custom_qc_workspace_service as _workspace_module
    from ..luxian_0609_result_schema import RULE_SET_VERSION as LUXIAN_0609_RULE_SET_VERSION
    from ..luxian_0609_rule_catalog import LUXIAN_0609_RULE_SET_KEY

    if SessionLocal is None:
        return compute_fn()

    scope_key = serialize_scope_key(case_scope=case_scope, institute_id=institute_id)
    if not scope_key:
        return compute_fn()

    norm_view_kind = _safe_str(view_kind)[:32]
    norm_dept = _safe_str(department)[:128]
    period_key = "f:" + _canonical_hash(dict(filter_params))[:48]
    ctx: Optional[Dict[str, Any]] = None
    session = None
    try:
        session = SessionLocal()
        db_scope = _workspace_module._session_cache_scope_key(session)
        if db_scope is not None:
            _workspace_module.register_summary_cache_scope_eviction_callback(
                lambda evicted_scope: clear_qc_home_snapshot_caches(db_scope=evicted_scope)
            )
            ws = _workspace_module.CustomQCWorkspaceService(readonly=True)
            raw_business_wm = ws._read_luxian_summary_watermark(session)
            cdm_watermark = read_cdm_home_watermark(
                session,
                case_scope=case_scope,
                extra_cdm_tables=extra_cdm_tables,
            )
            extra_wm = (
                _read_extra_tables_watermark(session, extra_tables)
                if raw_business_wm is not None and cdm_watermark
                else None
            )
            if raw_business_wm is not None and cdm_watermark and extra_wm is not None:
                business_watermark = serialize_watermark(
                    {"luxian": raw_business_wm, "extra": extra_wm}
                )
                source_key = serialize_source_key(clinical_connection)
                snapshot_key = build_snapshot_key(
                    view_kind=norm_view_kind,
                    scope_key=scope_key,
                    department=norm_dept,
                    period=period_key,
                    rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                    rule_set_version=LUXIAN_0609_RULE_SET_VERSION,
                    source_key=source_key,
                )
                ctx = {
                    "db_scope": db_scope,
                    "snapshot_key": snapshot_key,
                    "view_kind": norm_view_kind,
                    "scope_key": scope_key,
                    "department": norm_dept,
                    "period": period_key,
                    "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                    "rule_set_version": LUXIAN_0609_RULE_SET_VERSION,
                    "source_key": source_key,
                    "business_watermark": business_watermark,
                    "cdm_watermark": cdm_watermark,
                }
                cached = load_qc_home_snapshot(
                    session,
                    db_scope=db_scope,
                    snapshot_key=snapshot_key,
                    business_watermark=business_watermark,
                    cdm_watermark=cdm_watermark,
                )
                if isinstance(cached, dict):
                    return cached
    except Exception:
        ctx = None
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    computed = compute_fn()
    if ctx is not None and isinstance(computed, dict):
        save_session = None
        try:
            save_session = SessionLocal()
            save_qc_home_snapshot(
                save_session,
                db_scope=ctx["db_scope"],
                snapshot_key=ctx["snapshot_key"],
                view_kind=ctx["view_kind"],
                scope_key=ctx["scope_key"],
                department=ctx["department"],
                period=ctx["period"],
                rule_set_key=ctx["rule_set_key"],
                rule_set_version=ctx["rule_set_version"],
                source_key=ctx["source_key"],
                business_watermark=ctx["business_watermark"],
                cdm_watermark=ctx["cdm_watermark"],
                payload=computed,
            )
        except Exception:
            pass
        finally:
            if save_session is not None:
                try:
                    save_session.close()
                except Exception:
                    pass
    return computed


def run_qc_home_snapshot_warmup(
    *,
    reason: str = "",
    institute_id: Optional[str] = None,
    session_factory: Any = None,
) -> Dict[str, Any]:
    """Synchronously warm default QC home & last_7d period-stats snapshots.

    All exceptions are caught and recorded in the return dict so warmup can
    never fail a caller or alter formal batch job state.
    """
    from .worklist_service import WorkstationAggregationService
    from ..medical_records.query_service import SYNTHETIC_TEST_INSTITUTE_IDS

    result: Dict[str, Any] = {
        "reason": reason,
        "warmed": [],
        "errors": [],
    }
    try:
        if session_factory is None:
            from ...database import connection as db_connection

            session_factory = getattr(db_connection, "SessionLocal", None)
        if session_factory is None:
            return result
        service = WorkstationAggregationService(session_factory=session_factory)
    except Exception as exc:
        logger.warning("qc_home_warmup_init_failed reason=%s err=%s", reason, exc)
        result["errors"].append(str(exc))
        return result

    targets: list[Optional[str]] = [None]
    norm_inst = _safe_str(institute_id)
    if norm_inst and norm_inst not in SYNTHETIC_TEST_INSTITUTE_IDS:
        targets.append(norm_inst)

    for target_inst in targets:
        scope_label = target_inst or "all"
        try:
            service.get_luxian_0609_home(
                department=None,
                keyword=None,
                priority_limit=DEFAULT_HOME_PRIORITY_CAP,
                institute_id=target_inst,
            )
            result["warmed"].append(f"qc_home:{scope_label}")
        except Exception as exc:
            logger.warning(
                "qc_home_warmup_failed view=qc_home scope=%s reason=%s err=%s",
                scope_label,
                reason,
                exc,
            )
            result["errors"].append(f"qc_home:{scope_label}:{exc}")
        try:
            service.get_luxian_0609_home_period_stats(
                period="last_7d",
                department=None,
                institute_id=target_inst,
            )
            result["warmed"].append(f"period_stats_last_7d:{scope_label}")
        except Exception as exc:
            logger.warning(
                "qc_home_warmup_failed view=period_stats scope=%s reason=%s err=%s",
                scope_label,
                reason,
                exc,
            )
            result["errors"].append(f"period_stats_last_7d:{scope_label}:{exc}")
        # Warm default Running QC (inpatient) & Final QC (discharged) record-list top totals.
        for hospital_status in ("discharged", "inpatient"):
            try:
                from ..medical_records.detail_service import InstituteCaseScope
                from ..medical_records.query_service import get_workstation_data

                get_workstation_data(
                    hospital_status=hospital_status,
                    qc_summary_mode="only",
                    qc_summary_identities=(),
                    qc_summary_include_totals=True,
                    session_factory=session_factory,
                    case_scope=InstituteCaseScope(target_inst) if target_inst else None,
                )
                result["warmed"].append(f"workstation_qc_summary_{hospital_status}:{scope_label}")
            except Exception as exc:
                logger.warning(
                    "qc_home_warmup_failed view=workstation_qc_summary status=%s scope=%s reason=%s err=%s",
                    hospital_status,
                    scope_label,
                    reason,
                    exc,
                )
                result["errors"].append(f"workstation_qc_summary_{hospital_status}:{scope_label}:{exc}")
    return result


def schedule_qc_home_snapshot_warmup(
    *,
    reason: str = "",
    institute_id: Optional[str] = None,
    session_factory: Any = None,
    runner: Optional[Callable[..., Any]] = None,
) -> bool:
    """Schedule a coalesced, non-blocking background warmup of QC home snapshots.

    Never blocks the caller and never raises. Returns ``True`` if a task was
    submitted, or ``False`` if coalesced or skipped (e.g. DB not configured or
    SQLite single-connection test pool where cross-thread access is unsafe).
    """
    global _WARMUP_EXECUTOR, _WARMUP_INFLIGHT
    try:
        if runner is None:
            import os

            if os.getenv("MEDQC_QC_SCHEDULER_TEST_PROFILE"):
                return False
            if session_factory is None:
                from ...database import connection as db_connection

                if getattr(db_connection, "SessionLocal", None) is None:
                    return False
                eng = getattr(db_connection, "engine", None)
                if getattr(getattr(eng, "dialect", None), "name", "") == "sqlite":
                    # SQLite in-memory StaticPool shares one C sqlite3 connection; never spawn
                    # background warmup threads against SQLite to avoid cross-thread corruption.
                    return False
            else:
                bind = getattr(session_factory, "kw", {}).get("bind") if hasattr(session_factory, "kw") else None
                if getattr(getattr(bind, "dialect", None), "name", "") == "sqlite":
                    return False
        norm_inst = _safe_str(institute_id) or None
        dedup_key = (reason or "default", norm_inst)
        with _WARMUP_LOCK:
            if dedup_key in _WARMUP_PENDING_KEYS:
                return False
            if _WARMUP_EXECUTOR is None:
                _WARMUP_EXECUTOR = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="qc-home-warmup",
                )
            _WARMUP_PENDING_KEYS.add(dedup_key)
            _WARMUP_INFLIGHT += 1
            executor = _WARMUP_EXECUTOR

        def _task() -> None:
            global _WARMUP_INFLIGHT
            try:
                if runner is not None:
                    runner(
                        reason=reason,
                        institute_id=norm_inst,
                        session_factory=session_factory,
                    )
                else:
                    run_qc_home_snapshot_warmup(
                        reason=reason,
                        institute_id=norm_inst,
                        session_factory=session_factory,
                    )
            except Exception as exc:
                logger.warning(
                    "qc_home_warmup_background_error reason=%s institute=%s err=%s",
                    reason,
                    norm_inst,
                    exc,
                )
            finally:
                with _WARMUP_LOCK:
                    _WARMUP_PENDING_KEYS.discard(dedup_key)
                    _WARMUP_INFLIGHT = max(0, _WARMUP_INFLIGHT - 1)

        executor.submit(_task)
        return True
    except Exception:
        logger.warning(
            "qc_home_warmup_schedule_error reason=%s institute=%s",
            reason,
            institute_id,
            exc_info=True,
        )
        return False


def extract_single_institute_from_filters(filters: Mapping[str, Any]) -> Optional[str]:
    """Extract a single non-empty institute_id from batch job filters if unambiguous."""
    if not isinstance(filters, Mapping):
        return None
    direct = _safe_str(filters.get("institute_id"))
    if direct:
        return direct
    sched = filters.get("scheduled_origin")
    if isinstance(sched, Mapping):
        sched_inst = _safe_str(sched.get("institute_id"))
        if sched_inst:
            return sched_inst
    raw_refs = filters.get("record_refs")
    if isinstance(raw_refs, list) and raw_refs:
        insts = {
            _safe_str(ref.get("institute_id"))
            for ref in raw_refs
            if isinstance(ref, Mapping) and _safe_str(ref.get("institute_id"))
        }
        if len(insts) == 1:
            return next(iter(insts))
    return None
