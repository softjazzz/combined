"""Normalized QC evaluation item table (`qc.qc_evaluation_items`) and SQL analytics queries.

Provides a normalized, indexed row-per-(job, case, rule) projection alongside
``qc.custom_qc_batch_jobs`` so rule defect rates, department breakdowns, status
filtering, and paginated item reads run directly via PostgreSQL B-Tree indexes
and JSONB without deserializing multi-megabyte JSON blobs into Python.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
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
    not_,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB

from ..sample_validation_rule_sets import (
    LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS,
    LUXIAN_0609_QC_RULE_SET_KEY as LUXIAN_0609_RULE_SET_KEY,
)
from ..sys_governance import normalize_department_name


EVALUATION_ITEMS_TABLE_NAME = "qc_evaluation_items"
_PG_SCHEMA = "qc"

_STATUS_NORMALIZATION = {
    "confirmed_defect": "non_compliant",
    "ai_suggested_non_compliant": "uncertain",
    "needs_manual_review": "uncertain",
    "ai_suggested_compliant": "uncertain",
    "data_quality_gap": "data_gap",
    "technical_error_internal": "technical_error",
    "rejected_by_system": "technical_error",
    "evaluation_unknown": "uncertain",
    "failed": "technical_error",
}

_DEDUP_STATUS_PRIORITY = {
    "non_compliant": 60,
    "uncertain": 50,
    "data_gap": 40,
    "compliant": 30,
    "not_applicable": 20,
    "not_executed": 10,
    "technical_error": 5,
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
    text = str(value).replace("\x00", "").strip() if value is not None else ""
    if not text:
        text = default
    if max_len > 0 and len(text) > max_len:
        return text[:max_len]
    return text


def _sanitize_json_payload(value: Any) -> Any:
    """Coerce arbitrary nested structures into PostgreSQL JSONB-safe JSON (no NUL bytes)."""
    if not isinstance(value, (dict, list)):
        return None
    try:
        serialized = json.dumps(value, ensure_ascii=False, default=str)
        if "\\u0000" in serialized or "\x00" in serialized:
            serialized = serialized.replace("\\u0000", "").replace("\x00", "")
        return json.loads(serialized)
    except Exception:
        return None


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
    failed_records: Optional[Sequence[Any]] = None,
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
    is_lx0609 = safe_rsk == LUXIAN_0609_RULE_SET_KEY
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        rule_id = _safe_str(
            raw.get("customer_rule_id")
            or raw.get("qc_point_id")
            or raw.get("rule_id")
            or raw.get("rule_code")
            or fallback_rule,
            max_len=128,
        ).upper()
        if not rule_id:
            continue
        if is_lx0609 and rule_id in LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS:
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
        facts = _sanitize_json_payload(raw.get("customer_display_facts"))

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
        dedup_key = (institute_id, patient_id, visit_id, rule_id)
        existing = deduped.get(dedup_key)
        if existing is None:
            deduped[dedup_key] = row_dict
        else:
            existing_pri = _DEDUP_STATUS_PRIORITY.get(str(existing.get("status") or ""), 0)
            incoming_pri = _DEDUP_STATUS_PRIORITY.get(str(row_dict.get("status") or ""), 0)
            # Preserve higher-severity conclusion when multiple doc-level items collapse into one (case, rule);
            # on equal severity, keep the later evaluation.
            if incoming_pri >= existing_pri:
                deduped[dedup_key] = row_dict

    dept_by_case: Dict[Tuple[str, str, str], str] = {
        (row["institute_id"], row["patient_id"], row["visit_id"]): row["department"]
        for row in deduped.values()
        if row.get("department")
    }
    for raw_failure in list(failed_records or ()):
        if not isinstance(raw_failure, Mapping):
            continue
        rule_id = _safe_str(
            raw_failure.get("customer_rule_id")
            or raw_failure.get("rule_id")
            or raw_failure.get("rule_code"),
            max_len=128,
        ).upper()
        if not rule_id or (is_lx0609 and rule_id in LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS):
            continue
        raw_ref = raw_failure.get("record_ref") if isinstance(raw_failure.get("record_ref"), Mapping) else {}
        institute_id = _safe_str(raw_failure.get("institute_id") or raw_ref.get("institute_id"), max_len=128)
        patient_id = _safe_str(raw_failure.get("patient_id") or raw_ref.get("patient_id"), max_len=128)
        visit_id = _safe_str(
            raw_failure.get("visit_id") or raw_ref.get("visit_id") or raw_failure.get("record_id"),
            max_len=128,
        )
        record_id = _safe_str(raw_failure.get("record_id") or visit_id, max_len=128)
        if not (institute_id and patient_id and visit_id):
            continue
        dedup_key = (institute_id, patient_id, visit_id, rule_id)
        if dedup_key in deduped:
            continue
        dept_val = _safe_str(
            normalize_department_name(
                raw_failure.get("department") or dept_by_case.get((institute_id, patient_id, visit_id), "")
            ),
            max_len=128,
        )
        deduped[dedup_key] = {
            "id": _deterministic_item_id(safe_job_id, institute_id, patient_id, visit_id, rule_id),
            "job_id": safe_job_id,
            "root_job_id": safe_root_id,
            "institute_id": institute_id,
            "patient_id": patient_id,
            "visit_id": visit_id,
            "record_id": record_id,
            "department": dept_val,
            "scene": safe_scene,
            "rule_set_key": safe_rsk,
            "rule_set_version": safe_rsv,
            "rule_id": rule_id,
            "rule_name": _safe_str(raw_failure.get("rule_name"), max_len=256),
            "status": "technical_error",
            "reason_code": _safe_str(raw_failure.get("reason_code"), max_len=128),
            "defect_level": "",
            "score_deduct": 0.0,
            "executor_type": "",
            "tokens_total": 0,
            "duration_seconds": 0.0,
            "facts_json": None,
            "evaluated_at": ts,
            "created_at": ts,
        }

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
    failed_records: Optional[Sequence[Any]] = None,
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
        failed_records=failed_records,
        evaluated_at=evaluated_at,
    )
    if rows:
        session.execute(tbl.insert(), rows)
    return len(rows)


def query_job_rule_breakdown(
    session: Any,
    *,
    root_job_id: Optional[str] = None,
    job_id: Optional[str] = None,
    allowed_job_ids: Optional[Sequence[str]] = None,
    institute_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Aggregate per-rule status counts and tokens directly via SQL index scan.

    - 传入 ``job_id`` 时仅查该次原轮尝试（如补跑子任务原轮详情），不混入根任务或其他轮次；
    - 传入 ``root_job_id`` 时查该根任务当前合法派生链（可由 ``allowed_job_ids`` 进一步限定已核验轮次），
      并按 (institute_id, patient_id, visit_id, rule_id) 去重，优先保留最新非 technical_error 结论。
    """
    dialect_name = getattr(getattr(session.get_bind(), "dialect", None), "name", "")
    tbl = table_for_dialect(dialect_name)
    conditions = []
    if job_id:
        conditions.append(tbl.c.job_id == _safe_str(job_id, max_len=64))
    elif root_job_id:
        conditions.append(tbl.c.root_job_id == _safe_str(root_job_id, max_len=64))
    else:
        return []
    if allowed_job_ids is not None:
        safe_allowed = [_safe_str(jid, max_len=64) for jid in allowed_job_ids if _safe_str(jid, max_len=64)]
        if not safe_allowed:
            return []
        conditions.append(tbl.c.job_id.in_(safe_allowed))
    if institute_id:
        conditions.append(tbl.c.institute_id == _safe_str(institute_id, max_len=128))
    tech_error_rank = case((tbl.c.status == "technical_error", 1), else_=0)
    ranked = (
        select(
            tbl.c.rule_id,
            tbl.c.rule_name,
            tbl.c.status,
            tbl.c.reason_code,
            tbl.c.facts_json,
            tbl.c.tokens_total,
            func.row_number()
            .over(
                partition_by=(
                    tbl.c.institute_id,
                    tbl.c.patient_id,
                    tbl.c.visit_id,
                    tbl.c.rule_id,
                ),
                order_by=(
                    tech_error_rank.asc(),
                    tbl.c.evaluated_at.desc(),
                    tbl.c.id.desc(),
                ),
            )
            .label("rn"),
        )
        .where(and_(*conditions))
        .subquery("ranked_job_eval_items")
    )
    from ..luxian_0609.customer_renderer import (
        SEVEN_STATE_ORDER,
        project_seven_state_status,
    )

    detail_stmt = select(
        ranked.c.rule_id,
        ranked.c.rule_name,
        ranked.c.status,
        ranked.c.reason_code,
        ranked.c.facts_json,
        ranked.c.tokens_total,
    ).where(ranked.c.rn == 1)

    buckets: Dict[str, Dict[str, Any]] = {}
    for row in session.execute(detail_stmt).all():
        rid = str(row.rule_id or "")
        bucket = buckets.get(rid)
        if bucket is None:
            bucket = {
                "rule_id": rid,
                "rule_name": row.rule_name or "",
                "total_count": 0,
                "compliant": 0,
                "non_compliant": 0,
                "uncertain": 0,
                "not_applicable": 0,
                "data_gap": 0,
                "technical_error": 0,
                "not_executed": 0,
                "tokens_total": 0,
                "seven_state_counts": {code: 0 for code in SEVEN_STATE_ORDER},
            }
            buckets[rid] = bucket
        elif (row.rule_name or "") > bucket["rule_name"]:
            bucket["rule_name"] = row.rule_name or ""
        bucket["total_count"] += 1
        st = str(row.status or "")
        if st in {
            "compliant",
            "non_compliant",
            "uncertain",
            "not_applicable",
            "data_gap",
            "technical_error",
            "not_executed",
        }:
            bucket[st] += 1
        bucket["tokens_total"] += int(row.tokens_total or 0)
        facts_obj = row.facts_json
        if isinstance(facts_obj, str):
            try:
                facts_obj = json.loads(facts_obj)
            except Exception:
                facts_obj = None
        seven = project_seven_state_status(
            {
                "rule_id": rid,
                "status": st,
                "reason_code": row.reason_code or "",
                "customer_display_facts": facts_obj if isinstance(facts_obj, dict) else None,
            }
        )
        code = seven.get("business_status_code")
        if code in bucket["seven_state_counts"]:
            bucket["seven_state_counts"][code] += 1

    results: List[Dict[str, Any]] = []
    for bucket in sorted(
        buckets.values(),
        key=lambda item: (-item["non_compliant"], item["rule_id"]),
    ):
        evaluated = bucket["compliant"] + bucket["non_compliant"]
        bucket["defect_rate"] = (
            round(bucket["non_compliant"] / evaluated, 4) if evaluated > 0 else 0.0
        )
        results.append(bucket)
    return results


def _resolve_verified_multi_attempt_lineage_filter(
    session: Any,
    tbl: Table,
    *,
    scope_conditions: Sequence[Any],
    window_conditions: Sequence[Any],
) -> Optional[Any]:
    """基于窗口命中的候选根，在同授权范围全时段识别子尝试并调用唯一历史核验入口。

    - 先用命中窗口（window_conditions）的记录定位候选 root_job_id；
    - 再在同一授权范围（scope_conditions，不含时间窗与科室筛选）检查该根是否存在任意
      子尝试明细（job_id != root_job_id），覆盖“根在窗外、子在窗内”与“仅子任务有明细”两类场景；
    - 新架构单次独立运行任务恒满足 job_id == root_job_id，直接走零历史遍历快路径；
    - 正常初始分块父任务（job_kind='parent'）及已完成任务在 resolve_effective_batch_job_lineages
      中返回 None（不限制子分块）；
    - 物理失败的历史多轮补跑根任务经唯一入口核验后仅允许合法派生链的 job_id；失信链失败闭合仅认 (root_job_id,)。
    """
    has_extra_window = len(window_conditions) > len(scope_conditions)
    if has_extra_window:
        window_roots_subq = (
            select(tbl.c.root_job_id)
            .distinct()
            .where(and_(*window_conditions))
        )
        candidate_clauses = [*scope_conditions, tbl.c.job_id != tbl.c.root_job_id, tbl.c.root_job_id.in_(window_roots_subq)]
    else:
        candidate_clauses = [*scope_conditions, tbl.c.job_id != tbl.c.root_job_id]
    multi_stmt = select(tbl.c.root_job_id).distinct().where(and_(*candidate_clauses))
    multi_roots = [
        str(rid).strip()
        for rid in session.scalars(multi_stmt).all()
        if str(rid or "").strip()
    ]
    if not multi_roots:
        return None

    conn = session.connection() if hasattr(session, "connection") else session.get_bind()
    dialect_name = getattr(getattr(conn, "dialect", None), "name", "")
    insp = sa.inspect(conn)
    has_jobs_table = (
        insp.has_table("custom_qc_batch_jobs", schema="qc")
        or insp.has_table("custom_qc_batch_jobs", schema="public")
        if dialect_name == "postgresql"
        else insp.has_table("custom_qc_batch_jobs")
    )
    if not has_jobs_table:
        return None

    from ..custom_qc_workspace_service import CustomQCWorkspaceService

    lineage_map = CustomQCWorkspaceService(readonly=True).resolve_effective_batch_job_lineages(
        session, multi_roots
    )
    exclusion_clauses = []
    for root_id in multi_roots:
        allowed = lineage_map.get(root_id)
        if allowed is None:
            continue
        allowed_list = [str(jid).strip() for jid in allowed if str(jid or "").strip()]
        if not allowed_list:
            exclusion_clauses.append(tbl.c.root_job_id == root_id)
        else:
            exclusion_clauses.append(
                and_(
                    tbl.c.root_job_id == root_id,
                    not_(tbl.c.job_id.in_(allowed_list)),
                )
            )
    if not exclusion_clauses:
        return None
    return not_(or_(*exclusion_clauses))


def query_department_defect_summary(
    session: Any,
    *,
    institute_id: Optional[str] = None,
    department: Optional[str] = None,
    rule_set_key: Optional[str] = None,
    scene: Optional[str] = "final",
    since: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """按整例最新合法根任务聚合科室缺陷与技术失败统计，杜绝跨独立运行拼盘与失信补跑链混入。"""
    dialect_name = getattr(getattr(session.get_bind(), "dialect", None), "name", "")
    tbl = table_for_dialect(dialect_name)
    scope_conditions: List[Any] = []
    if institute_id:
        scope_conditions.append(tbl.c.institute_id == _safe_str(institute_id, max_len=128))
    if rule_set_key:
        scope_conditions.append(tbl.c.rule_set_key == _safe_str(rule_set_key, max_len=128))
    if scene:
        scope_conditions.append(tbl.c.scene == _safe_str(scene, max_len=32))

    base_conditions: List[Any] = list(scope_conditions)
    if since is not None:
        base_conditions.append(tbl.c.evaluated_at >= _utc_dt(since))

    lineage_guard = _resolve_verified_multi_attempt_lineage_filter(
        session,
        tbl,
        scope_conditions=scope_conditions,
        window_conditions=base_conditions,
    )
    if lineage_guard is not None:
        base_conditions.append(lineage_guard)

    # 第一步：按 (institute_id, patient_id, visit_id, scene, rule_set_key) 锁定整例最新一次独立运行的 root_job_id，
    # 防止同一病历后一次独立任务部分失败时从前一次完整任务借入旧规则结果形成跨运行拼盘。
    case_roots_stmt = select(
        tbl.c.institute_id.label("institute_id"),
        tbl.c.patient_id.label("patient_id"),
        tbl.c.visit_id.label("visit_id"),
        tbl.c.scene.label("scene"),
        tbl.c.rule_set_key.label("rule_set_key"),
        tbl.c.root_job_id.label("root_job_id"),
        func.max(tbl.c.evaluated_at).label("max_evaluated_at"),
        func.max(tbl.c.id).label("max_item_id"),
    ).group_by(
        tbl.c.institute_id,
        tbl.c.patient_id,
        tbl.c.visit_id,
        tbl.c.scene,
        tbl.c.rule_set_key,
        tbl.c.root_job_id,
    )
    if base_conditions:
        case_roots_stmt = case_roots_stmt.where(and_(*base_conditions))
    case_roots = case_roots_stmt.subquery("case_roots")

    latest_case_root_ranked = select(
        case_roots.c.institute_id,
        case_roots.c.patient_id,
        case_roots.c.visit_id,
        case_roots.c.scene,
        case_roots.c.rule_set_key,
        case_roots.c.root_job_id,
        func.row_number()
        .over(
            partition_by=(
                case_roots.c.institute_id,
                case_roots.c.patient_id,
                case_roots.c.visit_id,
                case_roots.c.scene,
                case_roots.c.rule_set_key,
            ),
            order_by=(
                case_roots.c.max_evaluated_at.desc(),
                case_roots.c.max_item_id.desc(),
                case_roots.c.root_job_id.desc(),
            ),
        )
        .label("root_rn"),
    ).subquery("latest_case_root_ranked")

    latest_case_root = (
        select(
            latest_case_root_ranked.c.institute_id,
            latest_case_root_ranked.c.patient_id,
            latest_case_root_ranked.c.visit_id,
            latest_case_root_ranked.c.scene,
            latest_case_root_ranked.c.rule_set_key,
            latest_case_root_ranked.c.root_job_id,
        )
        .where(latest_case_root_ranked.c.root_rn == 1)
        .subquery("latest_case_root")
    )

    # 第二步：仅在最新合法 root_job_id 内部按 (case, rule_id) 去重（兼容历史已恢复多轮链与初始分块）。
    tech_error_rank = case((tbl.c.status == "technical_error", 1), else_=0)
    ranked_stmt = (
        select(
            tbl.c.institute_id,
            tbl.c.department,
            tbl.c.rule_id,
            tbl.c.status,
            tbl.c.reason_code,
            tbl.c.facts_json,
            func.row_number()
            .over(
                partition_by=(
                    tbl.c.institute_id,
                    tbl.c.patient_id,
                    tbl.c.visit_id,
                    tbl.c.rule_id,
                ),
                order_by=(
                    tech_error_rank.asc(),
                    tbl.c.evaluated_at.desc(),
                    tbl.c.id.desc(),
                ),
            )
            .label("rn"),
        )
        .select_from(
            tbl.join(
                latest_case_root,
                and_(
                    tbl.c.institute_id == latest_case_root.c.institute_id,
                    tbl.c.patient_id == latest_case_root.c.patient_id,
                    tbl.c.visit_id == latest_case_root.c.visit_id,
                    tbl.c.scene == latest_case_root.c.scene,
                    tbl.c.rule_set_key == latest_case_root.c.rule_set_key,
                    tbl.c.root_job_id == latest_case_root.c.root_job_id,
                ),
            )
        )
    )
    if base_conditions:
        ranked_stmt = ranked_stmt.where(and_(*base_conditions))
    ranked = ranked_stmt.subquery("ranked_eval_items")

    outer_conditions = [ranked.c.rn == 1]
    if department:
        outer_conditions.append(
            ranked.c.department == _safe_str(normalize_department_name(department), max_len=128)
        )

    from ..luxian_0609.customer_renderer import (
        SEVEN_STATE_ORDER,
        project_seven_state_status,
    )

    detail_stmt = select(
        ranked.c.institute_id,
        ranked.c.department,
        ranked.c.rule_id,
        ranked.c.status,
        ranked.c.reason_code,
        ranked.c.facts_json,
    ).where(and_(*outer_conditions))

    groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in session.execute(detail_stmt).all():
        inst = row.institute_id or ""
        dept = row.department or ""
        key = (inst, dept)
        bucket = groups.get(key)
        if bucket is None:
            bucket = {
                "institute_id": inst,
                "department": dept,
                "total_items": 0,
                "evaluated_items": 0,
                "defect_items": 0,
                "data_gap_items": 0,
                "technical_error_items": 0,
                "seven_state_counts": {code: 0 for code in SEVEN_STATE_ORDER},
            }
            groups[key] = bucket
        st = str(row.status or "")
        bucket["total_items"] += 1
        if st in ("compliant", "non_compliant"):
            bucket["evaluated_items"] += 1
        if st == "non_compliant":
            bucket["defect_items"] += 1
        if st == "data_gap":
            bucket["data_gap_items"] += 1
        if st == "technical_error":
            bucket["technical_error_items"] += 1
        facts_obj = row.facts_json
        if isinstance(facts_obj, str):
            try:
                facts_obj = json.loads(facts_obj)
            except Exception:
                facts_obj = None
        seven = project_seven_state_status(
            {
                "rule_id": row.rule_id or "",
                "status": st,
                "reason_code": row.reason_code or "",
                "customer_display_facts": facts_obj if isinstance(facts_obj, dict) else None,
            }
        )
        code = seven.get("business_status_code")
        if code in bucket["seven_state_counts"]:
            bucket["seven_state_counts"][code] += 1

    results: List[Dict[str, Any]] = []
    for bucket in sorted(
        groups.values(),
        key=lambda item: (-item["defect_items"], item["institute_id"], item["department"]),
    ):
        evaluated = bucket["evaluated_items"]
        defects = bucket["defect_items"]
        bucket["defect_rate"] = round(defects / evaluated, 4) if evaluated > 0 else 0.0
        results.append(bucket)
    return results


def query_evaluation_items_page(
    session: Any,
    *,
    root_job_id: Optional[str] = None,
    job_id: Optional[str] = None,
    allowed_job_ids: Optional[Sequence[str]] = None,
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
    safe_page = max(1, int(page))
    safe_size = max(1, min(500, int(page_size)))
    safe_allowed: Optional[List[str]] = None
    if allowed_job_ids is not None:
        safe_allowed = [_safe_str(jid, max_len=64) for jid in allowed_job_ids if _safe_str(jid, max_len=64)]
        if not safe_allowed:
            return {"total": 0, "page": safe_page, "page_size": safe_size, "items": []}

    conditions = []
    if job_id:
        conditions.append(tbl.c.job_id == _safe_str(job_id, max_len=64))
    elif root_job_id:
        conditions.append(tbl.c.root_job_id == _safe_str(root_job_id, max_len=64))
    if safe_allowed is not None:
        conditions.append(tbl.c.job_id.in_(safe_allowed))
    if institute_id:
        conditions.append(tbl.c.institute_id == _safe_str(institute_id, max_len=128))
    if department:
        conditions.append(tbl.c.department == _safe_str(normalize_department_name(department), max_len=128))
    if rule_id:
        conditions.append(tbl.c.rule_id == _safe_str(rule_id, max_len=128).upper())
    if status:
        conditions.append(tbl.c.status == _safe_str(status, max_len=32).lower())
    if reason_code:
        conditions.append(tbl.c.reason_code == _safe_str(reason_code, max_len=128))

    if root_job_id and not job_id:
        base_conditions = [tbl.c.root_job_id == _safe_str(root_job_id, max_len=64)]
        if safe_allowed is not None:
            base_conditions.append(tbl.c.job_id.in_(safe_allowed))
        if institute_id:
            base_conditions.append(tbl.c.institute_id == _safe_str(institute_id, max_len=128))
        if rule_id:
            base_conditions.append(tbl.c.rule_id == _safe_str(rule_id, max_len=128).upper())
        tech_error_rank = case((tbl.c.status == "technical_error", 1), else_=0)
        ranked = (
            select(
                tbl,
                func.row_number()
                .over(
                    partition_by=(
                        tbl.c.institute_id,
                        tbl.c.patient_id,
                        tbl.c.visit_id,
                        tbl.c.rule_id,
                    ),
                    order_by=(
                        tech_error_rank.asc(),
                        tbl.c.evaluated_at.desc(),
                        tbl.c.id.desc(),
                    ),
                )
                .label("rn"),
            )
            .where(and_(*base_conditions))
            .subquery("ranked_eval_page_items")
        )
        outer_conditions = [ranked.c.rn == 1]
        if department:
            outer_conditions.append(
                ranked.c.department == _safe_str(normalize_department_name(department), max_len=128)
            )
        if status:
            outer_conditions.append(ranked.c.status == _safe_str(status, max_len=32).lower())
        if reason_code:
            outer_conditions.append(ranked.c.reason_code == _safe_str(reason_code, max_len=128))
        where_clause = and_(*outer_conditions)
        total = int(
            session.execute(
                select(func.count()).select_from(ranked).where(where_clause)
            ).scalar()
            or 0
        )
        data_cols = [col for col in ranked.c if col.name != "rn"]
        rows = (
            session.execute(
                select(*data_cols)
                .where(where_clause)
                .order_by(ranked.c.evaluated_at.desc(), ranked.c.rule_id.asc(), ranked.c.id.asc())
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
