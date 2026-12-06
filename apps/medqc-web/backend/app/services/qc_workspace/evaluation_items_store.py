"""Normalized QC evaluation item table (`qc.qc_evaluation_items`) and SQL analytics queries.

Provides a normalized, indexed row-per-(job, case, rule) projection alongside
``qc.custom_qc_batch_jobs`` so rule defect rates, department breakdowns, status
filtering, and paginated item reads run directly via PostgreSQL B-Tree indexes
and JSONB without deserializing multi-megabyte JSON blobs into Python.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import sqlalchemy as sa
from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    JSON,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    and_,
    case,
    delete,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB

from ..sys_governance import normalize_department_name


EVALUATION_ITEMS_TABLE_NAME = "qc_evaluation_items"
_PG_SCHEMA = "qc"

_STATUS_NORMALIZATION = {
    "confirmed_defect": "non_compliant",
    "data_quality_gap": "data_gap",
    "technical_error_internal": "technical_error",
    "rejected_by_system": "technical_error",
    "evaluation_unknown": "uncertain",
    "failed": "technical_error",
}


def build_qc_evaluation_items_table(
    metadata: Optional[MetaData] = None, *, schema: Optional[str] = _PG_SCHEMA
) -> Table:
    """Define the normalized ``qc_evaluation_items`` SQLAlchemy Core table."""
    md = metadata if metadata is not None else MetaData()
    return Table(
        EVALUATION_ITEMS_TABLE_NAME,
        md,
        Column("id", String(64), primary_key=True),
        Column("job_id", String(64), nullable=False),
        Column("root_job_id", String(64), nullable=False),
        Column("institute_id", String(128), nullable=False, server_default=""),
        Column("patient_id", String(128), nullable=False, server_default=""),
        Column("visit_id", String(128), nullable=False, server_default=""),
        Column("record_id", String(128), nullable=False, server_default=""),
        Column("department", String(128), nullable=False, server_default=""),
        Column("scene", String(32), nullable=False, server_default="final"),
        Column("rule_set_key", String(128), nullable=False, server_default=""),
        Column("rule_set_version", String(64), nullable=False, server_default=""),
        Column("rule_id", String(128), nullable=False),
        Column("rule_name", String(256), nullable=False, server_default=""),
        Column("status", String(32), nullable=False),
        Column("reason_code", String(128), nullable=False, server_default=""),
        Column("defect_level", String(32), nullable=False, server_default=""),
        Column("score_deduct", Float, nullable=False, server_default="0"),
        Column("executor_type", String(32), nullable=False, server_default=""),
        Column("tokens_total", Integer, nullable=False, server_default="0"),
        Column("duration_seconds", Float, nullable=False, server_default="0"),
        Column("facts_json", JSON().with_variant(JSONB(), "postgresql"), nullable=True),
        Column("evaluated_at", DateTime(timezone=True), nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        UniqueConstraint(
            "job_id",
            "institute_id",
            "patient_id",
            "visit_id",
            "rule_id",
            name="uq_qc_eval_items_job_case_rule",
        ),
        Index("ix_qc_eval_items_root_status_rule", "root_job_id", "status", "rule_id"),
        Index(
            "ix_qc_eval_items_case_rule_eval",
            "institute_id",
            "patient_id",
            "visit_id",
            "rule_id",
            "evaluated_at",
        ),
        Index(
            "ix_qc_eval_items_inst_dept_rule_status",
            "institute_id",
            "department",
            "rule_id",
            "status",
            "evaluated_at",
        ),
        Index(
            "ix_qc_eval_items_ruleset_rule_status",
            "rule_set_key",
            "rule_id",
            "status",
            "evaluated_at",
        ),
        schema=schema,
    )


def table_for_dialect(dialect_name: str) -> Table:
    schema = _PG_SCHEMA if dialect_name == "postgresql" else None
    return build_qc_evaluation_items_table(schema=schema)


def create_qc_evaluation_items_table(bind: Any) -> Table:
    """Create ``qc_evaluation_items`` idempotently (used by Alembic 066 and unit tests)."""
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    tbl = table_for_dialect(dialect_name)
    tbl.metadata.create_all(bind=bind, checkfirst=True)
    return tbl


def _safe_str(value: Any, *, max_len: int = 0, default: str = "") -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        text = default
    if max_len > 0 and len(text) > max_len:
        return text[:max_len]
    return text


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _utc_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _normalize_status(item: Mapping[str, Any]) -> str:
    raw = _safe_str(
        item.get("status") or item.get("result_status") or item.get("display_status"),
        default="unknown",
    ).lower()
    return _STATUS_NORMALIZATION.get(raw, raw)[:32]


def _deterministic_item_id(
    job_id: str, institute_id: str, patient_id: str, visit_id: str, rule_id: str
) -> str:
    key = "\x1f".join((job_id, institute_id, patient_id, visit_id, rule_id))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:40]


def project_evaluation_item_rows(
    *,
    job_id: str,
    root_job_id: str,
    scene: str,
    rule_set_key: str,
    rule_set_version: str,
    fallback_rule_code: str,
    items: Sequence[Any],
    evaluated_at: datetime,
) -> List[Dict[str, Any]]:
    """Convert raw batch job items into deduplicated normalized row dicts."""
    ts = _utc_dt(evaluated_at)
    safe_job_id = _safe_str(job_id, max_len=64)
    safe_root_id = _safe_str(root_job_id or job_id, max_len=64)
    safe_scene = _safe_str(scene, max_len=32, default="final")
    safe_rsk = _safe_str(rule_set_key, max_len=128)
    safe_rsv = _safe_str(rule_set_version, max_len=64)
    fallback_rule = _safe_str(fallback_rule_code, max_len=128).upper()

    deduped: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        rule_id = _safe_str(
            raw.get("rule_id") or raw.get("rule_code") or fallback_rule,
            max_len=128,
        ).upper()
        if not rule_id:
            continue
        record_id = _safe_str(raw.get("record_id") or raw.get("visit_id"), max_len=128)
        institute_id = _safe_str(raw.get("institute_id"), max_len=128)
        patient_id = _safe_str(raw.get("patient_id"), max_len=128)
        visit_id = _safe_str(raw.get("visit_id") or record_id, max_len=128)
        meta = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
        perf = (
            raw.get("performance_profile")
            if isinstance(raw.get("performance_profile"), Mapping)
            else (
                meta.get("performance_profile")
                if isinstance(meta.get("performance_profile"), Mapping)
                else {}
            )
        )
        facts = raw.get("customer_display_facts")
        if not isinstance(facts, (dict, list)):
            facts = None

        row_dict = {
            "id": _deterministic_item_id(
                safe_job_id, institute_id, patient_id, visit_id, rule_id
            ),
            "job_id": safe_job_id,
            "root_job_id": safe_root_id,
            "institute_id": institute_id,
            "patient_id": patient_id,
            "visit_id": visit_id,
            "record_id": record_id,
            "department": _safe_str(normalize_department_name(raw.get("department")), max_len=128),
            "scene": safe_scene,
            "rule_set_key": safe_rsk,
            "rule_set_version": safe_rsv,
            "rule_id": rule_id,
            "rule_name": _safe_str(raw.get("rule_name"), max_len=256),
            "status": _normalize_status(raw),
            "reason_code": _safe_str(
                raw.get("reason_code") or meta.get("reason_code"), max_len=128
            ),
            "defect_level": _safe_str(raw.get("defect_level"), max_len=32),
            "score_deduct": _safe_float(
                raw.get("score_deduct")
                if raw.get("score_deduct") is not None
                else raw.get("deduct_score"),
                0.0,
            ),
            "executor_type": _safe_str(
                raw.get("executor_type")
                or meta.get("executor_type")
                or perf.get("executor_type"),
                max_len=32,
            ).lower(),
            "tokens_total": max(
                0,
                _safe_int(
                    perf.get("tokens_total")
                    if perf.get("tokens_total") is not None
                    else meta.get("tokens_used"),
                    0,
                ),
            ),
            "duration_seconds": max(
                0.0,
                _safe_float(
                    perf.get("duration_seconds")
                    if perf.get("duration_seconds") is not None
                    else meta.get("api_time"),
                    0.0,
                ),
            ),
            "facts_json": facts,
            "evaluated_at": ts,
            "created_at": ts,
        }
        deduped[(institute_id, patient_id, visit_id, rule_id)] = row_dict

    return list(deduped.values())


def is_evaluation_items_table_ready(session: Any) -> bool:
    """Return True if ``qc_evaluation_items`` exists on the active session bind."""
    if hasattr(session, "connection"):
        conn = session.connection()
    elif hasattr(session, "get_bind"):
        conn = session.get_bind()
    else:
        return False
    if conn is None:
        return False
    dialect_name = getattr(getattr(conn, "dialect", None), "name", "")
    schema = _PG_SCHEMA if dialect_name == "postgresql" else None
    return bool(sa.inspect(conn).has_table(EVALUATION_ITEMS_TABLE_NAME, schema=schema))


def sync_job_evaluation_items_if_ready(
    session: Any,
    *,
    job_id: str,
    root_job_id: str,
    scene: str,
    rule_set_key: str,
    rule_set_version: str,
    fallback_rule_code: str,
    items: Sequence[Any],
    evaluated_at: datetime,
) -> int:
    """Atomically replace normalized evaluation items for ``job_id`` if table exists."""
    if hasattr(session, "connection"):
        conn = session.connection()
    elif hasattr(session, "get_bind"):
        conn = session.get_bind()
    else:
        return 0
    if conn is None:
        return 0
    dialect_name = getattr(getattr(conn, "dialect", None), "name", "")
    schema = _PG_SCHEMA if dialect_name == "postgresql" else None
    if not sa.inspect(conn).has_table(EVALUATION_ITEMS_TABLE_NAME, schema=schema):
        return 0

    tbl = table_for_dialect(dialect_name)
    safe_job_id = _safe_str(job_id, max_len=64)
    session.execute(delete(tbl).where(tbl.c.job_id == safe_job_id))
    rows = project_evaluation_item_rows(
        job_id=safe_job_id,
        root_job_id=root_job_id,
        scene=scene,
        rule_set_key=rule_set_key,
        rule_set_version=rule_set_version,
        fallback_rule_code=fallback_rule_code,
        items=items,
        evaluated_at=evaluated_at,
    )
    if rows:
        session.execute(tbl.insert(), rows)
    return len(rows)


def query_job_rule_breakdown(
    session: Any, *, root_job_id: str, institute_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Aggregate per-rule status counts and tokens directly via SQL index scan."""
    dialect_name = getattr(getattr(session.get_bind(), "dialect", None), "name", "")
    tbl = table_for_dialect(dialect_name)
    conditions = [tbl.c.root_job_id == _safe_str(root_job_id, max_len=64)]
    if institute_id:
        conditions.append(tbl.c.institute_id == _safe_str(institute_id, max_len=128))
    stmt = (
        select(
            tbl.c.rule_id,
            func.max(tbl.c.rule_name).label("rule_name"),
            func.count().label("total_count"),
            func.sum(case((tbl.c.status == "compliant", 1), else_=0)).label("compliant"),
            func.sum(case((tbl.c.status == "non_compliant", 1), else_=0)).label("non_compliant"),
            func.sum(case((tbl.c.status == "not_applicable", 1), else_=0)).label("not_applicable"),
            func.sum(case((tbl.c.status == "data_gap", 1), else_=0)).label("data_gap"),
            func.sum(case((tbl.c.status == "technical_error", 1), else_=0)).label("technical_error"),
            func.sum(case((tbl.c.status == "not_executed", 1), else_=0)).label("not_executed"),
            func.sum(tbl.c.tokens_total).label("tokens_total"),
        )
        .where(and_(*conditions))
        .group_by(tbl.c.rule_id)
        .order_by(
            func.sum(case((tbl.c.status == "non_compliant", 1), else_=0)).desc(),
            tbl.c.rule_id.asc(),
        )
    )
    results: List[Dict[str, Any]] = []
    for r in session.execute(stmt).all():
        compliant = int(r.compliant or 0)
        non_compliant = int(r.non_compliant or 0)
        evaluated = compliant + non_compliant
        results.append(
            {
                "rule_id": r.rule_id,
                "rule_name": r.rule_name or "",
                "total_count": int(r.total_count or 0),
                "compliant": compliant,
                "non_compliant": non_compliant,
                "not_applicable": int(r.not_applicable or 0),
                "data_gap": int(r.data_gap or 0),
                "technical_error": int(r.technical_error or 0),
                "not_executed": int(r.not_executed or 0),
                "tokens_total": int(r.tokens_total or 0),
                "defect_rate": round(non_compliant / evaluated, 4) if evaluated > 0 else 0.0,
            }
        )
    return results


def query_department_defect_summary(
    session: Any,
    *,
    institute_id: Optional[str] = None,
    department: Optional[str] = None,
    rule_set_key: Optional[str] = None,
    since: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Aggregate department-level defect counts & rates via SQL GROUP BY."""
    dialect_name = getattr(getattr(session.get_bind(), "dialect", None), "name", "")
    tbl = table_for_dialect(dialect_name)
    conditions = []
    if institute_id:
        conditions.append(tbl.c.institute_id == _safe_str(institute_id, max_len=128))
    if department:
        conditions.append(tbl.c.department == _safe_str(normalize_department_name(department), max_len=128))
    if rule_set_key:
        conditions.append(tbl.c.rule_set_key == _safe_str(rule_set_key, max_len=128))
    if since is not None:
        conditions.append(tbl.c.evaluated_at >= _utc_dt(since))

    evaluated_expr = func.sum(
        case((tbl.c.status.in_(("compliant", "non_compliant")), 1), else_=0)
    )
    defect_expr = func.sum(case((tbl.c.status == "non_compliant", 1), else_=0))

    stmt = select(
        tbl.c.institute_id,
        tbl.c.department,
        func.count().label("total_items"),
        evaluated_expr.label("evaluated_items"),
        defect_expr.label("defect_items"),
        func.sum(case((tbl.c.status == "data_gap", 1), else_=0)).label("data_gap_items"),
    )
    if conditions:
        stmt = stmt.where(and_(*conditions))
    stmt = stmt.group_by(tbl.c.institute_id, tbl.c.department).order_by(
        defect_expr.desc(), tbl.c.institute_id.asc(), tbl.c.department.asc()
    )

    results: List[Dict[str, Any]] = []
    for r in session.execute(stmt).all():
        evaluated = int(r.evaluated_items or 0)
        defects = int(r.defect_items or 0)
        results.append(
            {
                "institute_id": r.institute_id or "",
                "department": r.department or "",
                "total_items": int(r.total_items or 0),
                "evaluated_items": evaluated,
                "defect_items": defects,
                "data_gap_items": int(r.data_gap_items or 0),
                "defect_rate": round(defects / evaluated, 4) if evaluated > 0 else 0.0,
            }
        )
    return results


def query_evaluation_items_page(
    session: Any,
    *,
    root_job_id: Optional[str] = None,
    institute_id: Optional[str] = None,
    department: Optional[str] = None,
    rule_id: Optional[str] = None,
    status: Optional[str] = None,
    reason_code: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
) -> Dict[str, Any]:
    """Filtered, paginated SQL query over normalized evaluation items."""
    dialect_name = getattr(getattr(session.get_bind(), "dialect", None), "name", "")
    tbl = table_for_dialect(dialect_name)
    conditions = []
    if root_job_id:
        conditions.append(tbl.c.root_job_id == _safe_str(root_job_id, max_len=64))
    if institute_id:
        conditions.append(tbl.c.institute_id == _safe_str(institute_id, max_len=128))
    if department:
        conditions.append(tbl.c.department == _safe_str(department, max_len=128))
    if rule_id:
        conditions.append(tbl.c.rule_id == _safe_str(rule_id, max_len=128).upper())
    if status:
        conditions.append(tbl.c.status == _safe_str(status, max_len=32).lower())
    if reason_code:
        conditions.append(tbl.c.reason_code == _safe_str(reason_code, max_len=128))

    safe_page = max(1, int(page))
    safe_size = max(1, min(500, int(page_size)))
    count_stmt = select(func.count()).select_from(tbl)
    data_stmt = select(tbl)
    if conditions:
        where_clause = and_(*conditions)
        count_stmt = count_stmt.where(where_clause)
        data_stmt = data_stmt.where(where_clause)

    total = int(session.execute(count_stmt).scalar() or 0)
    rows = (
        session.execute(
            data_stmt.order_by(tbl.c.evaluated_at.desc(), tbl.c.rule_id.asc(), tbl.c.id.asc())
            .offset((safe_page - 1) * safe_size)
            .limit(safe_size)
        )
        .mappings()
        .all()
    )
    return {
        "total": total,
        "page": safe_page,
        "page_size": safe_size,
        "items": [dict(r) for r in rows],
    }
