"""运行病历质控跨日整改追踪与每日运行账本服务。

核心不变量：
1. 稳定问题关联键：(source_id, institute_id, patient_id, visit_id, scene="running",
   rule_set_key, rule_id, issue_object_key)；复用 scoring_service._extract_reliable_event_keys()
   区分同住院内多次手术、多次会诊、不同病程的独立缺陷，严禁仅按 (patient_id, rule_id) 合并。
2. 完整跨日状态机：
   - new: 今日首次新增确认问题 (non_compliant)
   - persisting: 历史持续存在 (non_compliant)，累计 consecutive_days、保留 first_seen_at，
     且同一缺陷跨日绝不重复累计扣分 (deduction_counted_once=True)
   - rectified: 前序 non_compliant 且本轮明确 compliant；对超时后补写的时限规则显式记录
     historical_timeliness_defect=True 与 missing_doc_resolved=True，不抹去历史超时事实
   - unverifiable: 前序未闭环但本轮为 data_gap / uncertain / technical_error / not_executed
     或资料暂不可用，严禁自动视为已整改
3. 明确已出院 (OUT) 立即停止新增运行质控；终末质控独立重评，不跨阶段累计扣分。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from typing import Any, Callable, Mapping, Optional, Sequence
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    and_,
    desc,
    select,
)
from sqlalchemy.orm import Session

from .luxian_0609.customer_renderer import project_seven_state_status
from .luxian_0609_rule_catalog import LUXIAN_0609_RULE_SET_KEY
from .scoring_service import _extract_reliable_event_keys


RUNNING_QC_DAILY_RUNS_TABLE = "running_qc_daily_runs"
RUNNING_QC_ISSUE_TRACKS_TABLE = "running_qc_issue_tracks"

_FALLBACK_TIMELINESS_RULE_IDS = frozenset(
    {
        "LX0609-01-01-01",
        "LX0609-01-02-01",
        "LX0609-02-01-01",
        "LX0609-02-01-02",
        "LX0609-02-01-03",
        "LX0609-02-01-04",
        "LX0609-02-02-01",
        "LX0609-03-01-04",
        "LX0609-04-01-01",
        "LX0609-04-02-01",
        "LX0609-04-04-01",
        "LX0609-04-04-02",
        "LX0609-04-04-03",
        "LX0609-04-05-01",
        "LX0609-04-05-03",
        "LX0609-05-01-01",
        "LX0609-05-02-01",
        "LX0609-06-01-04",
        "LX0609-06-02-01",
        "LX0609-06-03-01",
        "LX0609-06-04-01",
        "LX0609-07-01-01",
        "LX0609-09-01-01",
        "LX0609-10-01-01",
        "LX0609-10-02-01",
        "LX0609-10-03-01",
        "LX0609-11-01-01",
    }
)

_BLOCKED_ROSTER_STATUSES = frozenset({"OUT", "CONFLICT", "LEAVING"})
_OPEN_TRACK_STATUSES = frozenset({"new", "persisting", "unverifiable"})
_NON_COMPLIANT_STATUSES = frozenset({"non_compliant", "confirmed_defect"})
_COMPLIANT_STATUSES = frozenset({"compliant"})
_UNVERIFIABLE_STATUSES = frozenset(
    {
        "data_gap",
        "data_quality_gap",
        "uncertain",
        "needs_manual_review",
        "ai_suggested_non_compliant",
        "ai_suggested_compliant",
        "evaluation_unknown",
        "technical_error",
        "technical_error_internal",
        "rejected_by_system",
        "failed",
        "not_executed",
        "evaluation_window_not_mature",
    }
)
_LATE_MAKEUP_REASON_HINTS = (
    "late",
    "overdue_written",
    "overdue_completed",
    "makeup",
    "after_deadline",
    "delayed_completion",
    "timeliness_breach_doc_present",
)


def _utc_naive_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _safe_str(value: Any, *, max_len: int = 0, default: str = "") -> str:
    text = str(value).replace("\x00", "").strip() if value is not None else ""
    if not text:
        text = default
    if max_len > 0 and len(text) > max_len:
        return text[:max_len]
    return text


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except Exception:
        return default


def _safe_json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def schema_for_bind(bind: Any) -> Optional[str]:
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect != "postgresql":
        return None
    mode = os.getenv("DB_SCHEMA_MODE", "split").strip().lower()
    return "qc" if mode != "single" else None


def build_running_qc_tracking_tables(
    metadata: Optional[MetaData] = None, *, schema: Optional[str] = None
) -> tuple[MetaData, Table, Table]:
    md = metadata if metadata is not None else MetaData()
    daily_runs = Table(
        RUNNING_QC_DAILY_RUNS_TABLE,
        md,
        Column("id", String(64), primary_key=True),
        Column("run_key", String(128), nullable=False),
        Column("source_id", String(64), nullable=False),
        Column("institute_id", String(128), nullable=False),
        Column("qc_date", String(10), nullable=False),
        Column("evaluation_cutoff", String(32), nullable=False),
        Column("data_cutoff_time", String(32), nullable=True),
        Column("trigger_mode", String(16), nullable=False, default="scheduled"),
        Column("schedule_plan_id", String(64), nullable=True),
        Column("batch_job_id", String(64), nullable=True),
        Column("task_status", String(32), nullable=False, default="completed"),
        Column("is_trial", Boolean, nullable=False, default=False),
        Column("rule_set_key", String(100), nullable=False, default=LUXIAN_0609_RULE_SET_KEY),
        Column("rule_set_version", String(64), nullable=False, default=""),
        Column("enrolled_cases", Integer, nullable=False, default=0),
        Column("confirmed_issue_cases", Integer, nullable=False, default=0),
        Column("new_issues", Integer, nullable=False, default=0),
        Column("persisting_issues", Integer, nullable=False, default=0),
        Column("rectified_issues", Integer, nullable=False, default=0),
        Column("unverifiable_issues", Integer, nullable=False, default=0),
        Column("uncompleted_or_abnormal", Integer, nullable=False, default=0),
        Column("data_warnings_json", Text, nullable=False, default="[]"),
        Column("summary_json", Text, nullable=False, default="{}"),
        Column("created_by", String(64), nullable=True),
        Column("started_at", DateTime, nullable=False),
        Column("finished_at", DateTime, nullable=True),
        Column("created_at", DateTime, nullable=False),
        Column("updated_at", DateTime, nullable=False),
        UniqueConstraint("run_key", name="uq_running_qc_daily_runs_run_key"),
        Index(
            "ix_running_qc_daily_runs_scope_date",
            "source_id",
            "institute_id",
            "qc_date",
        ),
        Index("ix_running_qc_daily_runs_batch_job", "batch_job_id"),
        schema=schema,
    )

    issue_tracks = Table(
        RUNNING_QC_ISSUE_TRACKS_TABLE,
        md,
        Column("id", String(64), primary_key=True),
        Column("source_id", String(64), nullable=False),
        Column("institute_id", String(128), nullable=False),
        Column("patient_id", String(128), nullable=False),
        Column("visit_id", String(128), nullable=False),
        Column("scene", String(16), nullable=False, default="running"),
        Column("rule_set_key", String(100), nullable=False, default=LUXIAN_0609_RULE_SET_KEY),
        Column("rule_id", String(64), nullable=False),
        Column("rule_name", String(256), nullable=False, default=""),
        Column("issue_object_key", String(256), nullable=False),
        Column("track_status", String(24), nullable=False, default="new"),
        Column("last_eval_status", String(32), nullable=False, default="non_compliant"),
        Column("last_business_code", String(16), nullable=False, default="S02"),
        Column("last_reason_code", String(128), nullable=False, default=""),
        Column("is_trial", Boolean, nullable=False, default=False),
        Column("is_timeliness_rule", Boolean, nullable=False, default=False),
        Column("historical_timeliness_defect", Boolean, nullable=False, default=False),
        Column("missing_doc_resolved", Boolean, nullable=False, default=False),
        Column("deduction_counted_once", Boolean, nullable=False, default=True),
        Column("consecutive_days", Integer, nullable=False, default=1),
        Column("seen_dates_json", Text, nullable=False, default="[]"),
        Column("first_seen_date", String(10), nullable=False),
        Column("first_seen_at", String(32), nullable=False),
        Column("last_checked_date", String(10), nullable=False),
        Column("last_checked_at", String(32), nullable=False),
        Column("rectified_at", String(32), nullable=True),
        Column("latest_run_id", String(64), nullable=True),
        Column("latest_job_id", String(64), nullable=True),
        Column("latest_envelope_id", String(64), nullable=True),
        Column("department", String(128), nullable=False, default=""),
        Column("attending_doctor", String(128), nullable=False, default=""),
        Column("summary_text", Text, nullable=False, default=""),
        Column("evidence_json", Text, nullable=False, default="{}"),
        Column("history_json", Text, nullable=False, default="[]"),
        Column("created_at", DateTime, nullable=False),
        Column("updated_at", DateTime, nullable=False),
        UniqueConstraint(
            "source_id",
            "institute_id",
            "patient_id",
            "visit_id",
            "scene",
            "rule_set_key",
            "rule_id",
            "issue_object_key",
            name="uq_running_qc_issue_track_key",
        ),
        Index(
            "ix_running_qc_tracks_case",
            "source_id",
            "institute_id",
            "patient_id",
            "visit_id",
            "scene",
        ),
        Index(
            "ix_running_qc_tracks_date_status",
            "source_id",
            "institute_id",
            "last_checked_date",
            "track_status",
        ),
        schema=schema,
    )
    return md, daily_runs, issue_tracks


def create_running_qc_tracking_tables(bind: Any) -> tuple[Table, Table]:
    schema = schema_for_bind(bind)
    md, daily_runs, issue_tracks = build_running_qc_tracking_tables(schema=schema)
    md.create_all(bind=bind, checkfirst=True)
    return daily_runs, issue_tracks


def is_running_qc_tracking_ready(session: Session) -> bool:
    conn = session.connection() if hasattr(session, "connection") else session.get_bind()
    if conn is None:
        return False
    schema = schema_for_bind(conn)
    insp = sa.inspect(conn)
    return bool(
        insp.has_table(RUNNING_QC_DAILY_RUNS_TABLE, schema=schema)
        and insp.has_table(RUNNING_QC_ISSUE_TRACKS_TABLE, schema=schema)
    )


def build_track_identity_id(
    *,
    source_id: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    scene: str,
    rule_set_key: str,
    rule_id: str,
    issue_object_key: str,
) -> str:
    raw = "\x1f".join(
        (
            _safe_str(source_id),
            _safe_str(institute_id),
            _safe_str(patient_id),
            _safe_str(visit_id),
            _safe_str(scene, default="running"),
            _safe_str(rule_set_key),
            _safe_str(rule_id).upper(),
            _safe_str(issue_object_key),
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def build_daily_run_id(run_key: str) -> str:
    safe_key = normalize_run_key(run_key)
    return str(uuid5(NAMESPACE_URL, f"medqc:running-qc-run:{safe_key}"))


def _collect_item_sources(item: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    sources: list[Mapping[str, Any]] = [item]
    for container_key in ("customer_display_facts", "decision_facts", "metadata", "evidence"):
        nested = item.get(container_key)
        if isinstance(nested, Mapping):
            sources.append(nested)
    return sources


def extract_issue_object_keys(
    item: Mapping[str, Any], *, rule_id: str = ""
) -> tuple[str, ...]:
    """按实际业务事件/文书身份/缺陷对象提取稳定关联键，绝不仅按 (patient_id, rule_id) 合并多事件缺陷。"""
    resolved_rule_id = _safe_str(
        rule_id or item.get("rule_id") or item.get("rule_code")
    ).upper()
    sources = _collect_item_sources(item)

    explicit_list = item.get("issue_object_keys")
    if isinstance(explicit_list, (list, tuple)):
        cleaned = [
            _safe_str(v, max_len=256)
            for v in explicit_list
            if _safe_str(v)
        ]
        if cleaned:
            return tuple(dict.fromkeys(cleaned))

    explicit_single = _safe_str(item.get("issue_object_key"), max_len=256)
    if explicit_single:
        return (explicit_single,)

    reliable_keys = _extract_reliable_event_keys(sources, rule_id=resolved_rule_id)
    if reliable_keys:
        return tuple(_safe_str(k, max_len=256) for k in reliable_keys if _safe_str(k))

    fallback_fields = (
        ("surgery_id", "surgery"),
        ("operation_id", "surgery"),
        ("consultation_id", "consultation"),
        ("order_id", "order"),
        ("transfer_id", "transfer"),
        ("event_id", "event"),
        ("document_id", "doc"),
        ("doc_id", "doc"),
        ("record_doc_id", "doc"),
        ("target_document_key", "doc"),
        ("actual_defect_key", "defect"),
        ("defect_key", "defect"),
        ("event_time", "time"),
    )
    for field_name, prefix in fallback_fields:
        for src in sources:
            val = _safe_str(src.get(field_name), max_len=200)
            if val:
                return (f"{prefix}:{val}",)

    return ("case_singleton",)


def is_timeliness_rule_id(
    rule_id: str, item: Optional[Mapping[str, Any]] = None
) -> bool:
    normalized = _safe_str(rule_id).upper()
    if isinstance(item, Mapping):
        if item.get("is_timeliness_rule") is True:
            return True
        for key in ("customer_display_facts", "decision_facts", "metadata"):
            nested = item.get(key)
            if isinstance(nested, Mapping) and (
                nested.get("is_timeliness_rule") is True
                or nested.get("historical_timeliness_defect") is True
            ):
                return True
    try:
        from .running_qc_rules import get_running_qc_rule_adaptation

        adaptation = get_running_qc_rule_adaptation(normalized)
        if adaptation is not None:
            return bool(adaptation.is_timeliness)
    except Exception:
        pass
    return normalized in _FALLBACK_TIMELINESS_RULE_IDS


def _has_late_makeup_doc_signal(item: Mapping[str, Any], reason_code: str) -> bool:
    if item.get("missing_doc_resolved") is True or item.get("late_makeup_completed") is True:
        return True
    for key in ("customer_display_facts", "decision_facts", "metadata"):
        nested = item.get(key)
        if isinstance(nested, Mapping) and (
            nested.get("missing_doc_resolved") is True
            or nested.get("late_makeup_completed") is True
            or nested.get("doc_written_after_deadline") is True
        ):
            return True
    lower_reason = _safe_str(reason_code).lower()
    return any(hint in lower_reason for hint in _LATE_MAKEUP_REASON_HINTS)


_RUNNING_TRACK_SCENES: tuple[str, ...] = ("running", "running_trial")


def _track_scene_for_trial(is_trial: bool) -> str:
    return "running_trial" if bool(is_trial) else "running"


def _parse_comparable_instant(value: Any) -> Optional[datetime]:
    raw = _safe_str(value)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_SHANGHAI)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_stale_evaluation(existing: Mapping[str, Any], ctx: "CaseEvaluationContext") -> bool:
    """判断本轮评价时点是否严格早于已有追踪记录，防止旧批次/补跑覆盖更新的整改或复查状态。"""
    prev_dt = _parse_comparable_instant(existing.get("last_checked_at"))
    curr_dt = _parse_comparable_instant(ctx.evaluation_cutoff)
    if prev_dt is not None and curr_dt is not None:
        return curr_dt < prev_dt
    prev_at = _safe_str(existing.get("last_checked_at"))
    curr_at = _safe_str(ctx.evaluation_cutoff)
    if prev_at and curr_at and curr_at != prev_at:
        return curr_at < prev_at
    prev_date = _safe_str(existing.get("last_checked_date"))[:10]
    curr_date = _safe_str(ctx.qc_date)[:10]
    if prev_date and curr_date:
        return curr_date < prev_date
    return False


def normalize_run_key(run_key: str) -> str:
    cleaned = _safe_str(run_key)
    if len(cleaned) <= 128:
        return cleaned
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:24]
    return f"{cleaned[:103]}:{digest}"


_normalize_run_key = normalize_run_key


def _classify_eval_item(item: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """返回 (kind, raw_status, business_code, reason_code)。"""
    raw_status = _safe_str(
        item.get("status")
        or item.get("result_status")
        or item.get("display_status"),
        default="unknown",
    ).lower()
    reason_code = _safe_str(item.get("reason_code"), max_len=128)
    if not reason_code:
        meta = item.get("metadata")
        if isinstance(meta, Mapping):
            reason_code = _safe_str(meta.get("reason_code"), max_len=128)

    seven = project_seven_state_status(
        {
            "rule_id": _safe_str(item.get("rule_id") or item.get("rule_code")).upper(),
            "status": raw_status,
            "reason_code": reason_code,
            "customer_display_facts": (
                item.get("customer_display_facts")
                if isinstance(item.get("customer_display_facts"), Mapping)
                else None
            ),
        }
    )
    bcode = _safe_str(item.get("business_status_code") or seven.get("business_status_code"))

    # 七态冲突或 S04/S05/S06/S07（含未到评价时点）严禁误按旧五态销项或当不适用
    if bcode in {"S04", "S05", "S06", "S07"} and raw_status not in _UNVERIFIABLE_STATUSES:
        return "unverifiable", "uncertain", bcode, reason_code
    if raw_status in _NON_COMPLIANT_STATUSES or bcode == "S02":
        return "non_compliant", "non_compliant", bcode or "S02", reason_code
    if raw_status in _COMPLIANT_STATUSES or bcode == "S01":
        return "compliant", "compliant", bcode or "S01", reason_code
    if raw_status == "not_applicable" or bcode == "S03":
        return "not_applicable", "not_applicable", bcode or "S03", reason_code
    if raw_status in _UNVERIFIABLE_STATUSES or bcode in {"S04", "S05", "S06", "S07"}:
        normalized_raw = (
            "data_gap"
            if raw_status == "data_quality_gap"
            else "technical_error"
            if raw_status in {"technical_error_internal", "rejected_by_system", "failed"}
            else raw_status
        )
        return "unverifiable", normalized_raw, bcode or "S04", reason_code
    return "unverifiable", raw_status or "uncertain", bcode or "S05", reason_code


@dataclass(frozen=True)
class CaseEvaluationContext:
    source_id: str
    institute_id: str
    patient_id: str
    visit_id: str
    qc_date: str
    evaluation_cutoff: str
    rule_set_key: str = LUXIAN_0609_RULE_SET_KEY
    roster_status: str = "VERIFIED"
    is_trial: bool = False
    run_id: Optional[str] = None
    job_id: Optional[str] = None
    envelope_id: Optional[str] = None
    department: str = ""
    attending_doctor: str = ""
    confirm_scheduled_closures: bool = False


class RunningQCTrackingService:
    """跨日整改追踪读写服务，兼容 PG qc schema 与隔离 SQLite。"""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        schema: Optional[str] = None,
    ):
        self._sessions = session_factory
        self._explicit_schema = schema

    def _tables(self, session: Session) -> tuple[Table, Table]:
        if self._explicit_schema is not None:
            _, daily_runs, issue_tracks = build_running_qc_tracking_tables(
                schema=self._explicit_schema
            )
            return daily_runs, issue_tracks
        bind = session.connection() if hasattr(session, "connection") else session.get_bind()
        schema = schema_for_bind(bind)
        _, daily_runs, issue_tracks = build_running_qc_tracking_tables(schema=schema)
        return daily_runs, issue_tracks

    def record_case_evaluation(
        self,
        ctx: CaseEvaluationContext,
        items: Sequence[Mapping[str, Any]],
        *,
        evaluated_rule_ids: Optional[Sequence[str]] = None,
        session: Optional[Session] = None,
    ) -> dict[str, Any]:
        """将单病例本轮运行质控结果推进跨日整改追踪状态机。"""
        roster_status = _safe_str(ctx.roster_status, default="VERIFIED").upper()
        if roster_status in _BLOCKED_ROSTER_STATUSES:
            return {
                "skipped": True,
                "reason": (
                    "patient_discharged_stop_running_qc"
                    if roster_status == "OUT"
                    else f"roster_status_blocked:{roster_status}"
                ),
                "roster_status": roster_status,
                "counts": {
                    "current_open": 0,
                    "new_issues": 0,
                    "persisting_issues": 0,
                    "rectified_issues": 0,
                    "unverifiable_issues": 0,
                    "abnormal_count": 0,
                },
                "tracks": [],
            }

        owns_session = session is None
        active_session = session if session is not None else self._sessions()
        try:
            runs_tbl, tracks_tbl = self._tables(active_session)
            now = _utc_naive_now()
            track_scene = _track_scene_for_trial(bool(ctx.is_trial))

            existing_rows = (
                active_session.execute(
                    select(tracks_tbl)
                    .order_by(tracks_tbl.c.id)
                    .with_for_update()
                    .where(
                        and_(
                            tracks_tbl.c.source_id == ctx.source_id,
                            tracks_tbl.c.institute_id == ctx.institute_id,
                            tracks_tbl.c.patient_id == ctx.patient_id,
                            tracks_tbl.c.visit_id == ctx.visit_id,
                            tracks_tbl.c.scene == track_scene,
                            tracks_tbl.c.rule_set_key == ctx.rule_set_key,
                        )
                    )
                )
                .mappings()
                .all()
            )
            existing_by_id: dict[str, dict[str, Any]] = {
                str(r["id"]): dict(r) for r in existing_rows
            }
            existing_by_rule: dict[str, list[dict[str, Any]]] = {}
            for row in existing_by_id.values():
                existing_by_rule.setdefault(str(row["rule_id"]).upper(), []).append(row)

            # 同病例同队列（正式/试评各自隔离）若已存在更新时点的检查记录，拒绝旧时点覆盖或销项；
            # 同时核对 running_qc_daily_runs 中更晚截面的已冻结批次，覆盖“较新日期先合规(无缺陷行)后旧批次迟到违规”场景
            stale_rule_ids: set[str] = {
                str(row["rule_id"]).upper()
                for row in existing_by_id.values()
                if _is_stale_evaluation(row, ctx)
            }
            curr_cutoff_dt = _parse_comparable_instant(ctx.evaluation_cutoff)
            newer_run_rows = (
                active_session.execute(
                    select(
                        runs_tbl.c.evaluation_cutoff,
                        runs_tbl.c.qc_date,
                        runs_tbl.c.task_status,
                        runs_tbl.c.summary_json,
                    ).where(
                        and_(
                            runs_tbl.c.source_id == ctx.source_id,
                            runs_tbl.c.institute_id == ctx.institute_id,
                            runs_tbl.c.qc_date >= ctx.qc_date,
                        )
                    )
                )
                .mappings()
                .all()
            )
            for run_row in newer_run_rows:
                if _safe_str(run_row.get("task_status")).lower() not in {
                    "completed",
                    "partial_failed",
                }:
                    continue
                run_cut_dt = _parse_comparable_instant(run_row.get("evaluation_cutoff"))
                is_strictly_newer = (
                    (run_cut_dt is not None and curr_cutoff_dt is not None and run_cut_dt > curr_cutoff_dt)
                    or (
                        (run_cut_dt is None or curr_cutoff_dt is None)
                        and _safe_str(run_row.get("qc_date"))[:10] > _safe_str(ctx.qc_date)[:10]
                    )
                )
                if not is_strictly_newer:
                    continue
                run_summary = _safe_json_loads(run_row.get("summary_json"), {})
                for cs in (run_summary.get("case_snapshots") or []):
                    if not isinstance(cs, Mapping):
                        continue
                    if (
                        _safe_str(cs.get("institute_id")) != ctx.institute_id
                        or _safe_str(cs.get("patient_id")) != ctx.patient_id
                        or _safe_str(cs.get("visit_id")) != ctx.visit_id
                        or bool(cs.get("is_trial")) != bool(ctx.is_trial)
                    ):
                        continue
                    for outcome in (cs.get("rule_outcomes") or []):
                        if isinstance(outcome, Mapping):
                            out_rid = _safe_str(outcome.get("rule_id")).upper()
                            if out_rid:
                                stale_rule_ids.add(out_rid)

            touched_ids: set[str] = set()
            stale_batch_tracks: list[dict[str, Any]] = []
            stale_rule_eval_kinds: dict[str, set[str]] = {}
            stale_rule_explicit_object_scoped: set[str] = set()
            stale_rule_meta: dict[str, dict[str, Any]] = {}
            stale_touched_ids: set[str] = set()
            batch_evidence_overrides: dict[str, dict[str, Any]] = {}
            rule_eval_kinds: dict[str, set[str]] = {}
            rule_explicit_object_scoped: set[str] = set()
            rule_latest_meta: dict[str, dict[str, Any]] = {}
            abnormal_count = 0

            # 迟到批次前态统一恢复：同时读取 running_qc_issue_tracks 历史与 071 冻结问题快照中
            # 严格早于 ctx.evaluation_cutoff 的同来源/同机构/同住院/同正式或试评队列记录，
            # 覆盖“较新日期先合规(无实时追踪行) -> D1 迟到入账 071 -> D2 再迟到”的连续乱序场景
            prior_snap_events_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
            prior_snap_meta_by_rule: dict[str, dict[str, dict[str, Any]]] = {}
            if stale_rule_ids:
                try:
                    from .running_qc_analytics_store import (
                        RUNNING_QC_DAILY_ISSUE_SNAPSHOTS_TABLE,
                        build_running_qc_analytics_snapshot_tables,
                    )

                    bind = (
                        active_session.connection()
                        if hasattr(active_session, "connection")
                        else active_session.get_bind()
                    )
                    snap_schema = (
                        self._explicit_schema
                        if self._explicit_schema is not None
                        else schema_for_bind(bind)
                    )
                    if bind is not None and sa.inspect(bind).has_table(
                        RUNNING_QC_DAILY_ISSUE_SNAPSHOTS_TABLE, schema=snap_schema
                    ):
                        _, _, issue_snaps_tbl = build_running_qc_analytics_snapshot_tables(
                            schema=snap_schema
                        )
                        snap_rows = (
                            active_session.execute(
                                select(issue_snaps_tbl).where(
                                    and_(
                                        issue_snaps_tbl.c.source_id == ctx.source_id,
                                        issue_snaps_tbl.c.institute_id == ctx.institute_id,
                                        issue_snaps_tbl.c.patient_id == ctx.patient_id,
                                        issue_snaps_tbl.c.visit_id == ctx.visit_id,
                                        issue_snaps_tbl.c.is_trial == bool(ctx.is_trial),
                                    )
                                )
                            )
                            .mappings()
                            .all()
                        )
                        for sr in snap_rows:
                            sr_rid = _safe_str(sr.get("rule_id")).upper()
                            if sr_rid not in stale_rule_ids:
                                continue
                            sr_cut = _safe_str(sr.get("evaluation_cutoff"))
                            sr_date = _safe_str(sr.get("qc_date"))[:10]
                            sr_dt = _parse_comparable_instant(sr_cut)
                            is_before = (
                                (curr_cutoff_dt is not None and sr_dt is not None and sr_dt < curr_cutoff_dt)
                                or (
                                    (curr_cutoff_dt is None or sr_dt is None)
                                    and bool(sr_date)
                                    and sr_date < _safe_str(ctx.qc_date)[:10]
                                )
                            )
                            if not is_before:
                                continue
                            sr_obj = _safe_str(sr.get("issue_object_key"), default="case_singleton")
                            prior_snap_events_by_key.setdefault((sr_rid, sr_obj), []).append(
                                {
                                    "qc_date": sr_date,
                                    "checked_at": sr_cut or f"{sr_date}T00:00:00+08:00",
                                    "run_id": _safe_str(sr.get("run_id")),
                                    "track_status": _safe_str(sr.get("issue_state")).lower(),
                                    "eval_status": _safe_str(sr.get("eval_status")),
                                    "business_status_code": _safe_str(sr.get("business_status_code")),
                                    "reason_code": _safe_str(sr.get("reason_code")),
                                    "historical_timeliness_defect": bool(sr.get("historical_timeliness_defect")),
                                    "missing_doc_resolved": bool(sr.get("missing_doc_resolved")),
                                    "first_seen_date": _safe_str(sr.get("first_seen_date"))[:10],
                                    "first_seen_at": _safe_str(sr.get("first_seen_at")),
                                    "rule_name": _safe_str(sr.get("rule_name")),
                                    "department": _safe_str(sr.get("department")),
                                    "attending_doctor": _safe_str(sr.get("attending_doctor")),
                                }
                            )
                            prior_snap_meta_by_rule.setdefault(sr_rid, {})[sr_obj] = {
                                "rule_id": sr_rid,
                                "rule_name": _safe_str(sr.get("rule_name")),
                                "issue_object_key": sr_obj,
                                "historical_timeliness_defect": bool(sr.get("historical_timeliness_defect")),
                                "missing_doc_resolved": bool(sr.get("missing_doc_resolved")),
                                "first_seen_date": _safe_str(sr.get("first_seen_date"))[:10],
                                "first_seen_at": _safe_str(sr.get("first_seen_at")),
                                "department": _safe_str(sr.get("department")),
                                "attending_doctor": _safe_str(sr.get("attending_doctor")),
                            }
                except Exception:
                    logger.debug("恢复 071 冻结前态快照跳过", exc_info=True)

            def _prior_history_before_cutoff(
                row_dict: Optional[Mapping[str, Any]],
                *,
                rule_id: str = "",
                obj_key: str = "",
            ) -> list[dict[str, Any]]:
                entries: list[tuple[datetime, dict[str, Any]]] = []
                seen_event_keys: set[tuple[str, str, str]] = set()
                if isinstance(row_dict, Mapping):
                    for h in _safe_json_loads(row_dict.get("history_json"), []):
                        if not isinstance(h, Mapping):
                            continue
                        h_dt = _parse_comparable_instant(h.get("checked_at"))
                        if curr_cutoff_dt is not None and h_dt is not None:
                            if h_dt < curr_cutoff_dt:
                                ek = (_safe_str(h.get("qc_date"))[:10], _safe_str(h.get("run_id")), _safe_str(h.get("track_status")).lower())
                                seen_event_keys.add(ek)
                                entries.append((h_dt, dict(h)))
                        elif _safe_str(h.get("qc_date"))[:10] < _safe_str(ctx.qc_date)[:10]:
                            ek = (_safe_str(h.get("qc_date"))[:10], _safe_str(h.get("run_id")), _safe_str(h.get("track_status")).lower())
                            seen_event_keys.add(ek)
                            entries.append((datetime.min.replace(tzinfo=timezone.utc), dict(h)))
                if rule_id and obj_key:
                    for snap_ev in prior_snap_events_by_key.get((rule_id.upper(), obj_key), []):
                        ek = (_safe_str(snap_ev.get("qc_date"))[:10], _safe_str(snap_ev.get("run_id")), _safe_str(snap_ev.get("track_status")).lower())
                        if ek in seen_event_keys:
                            continue
                        seen_event_keys.add(ek)
                        s_dt = _parse_comparable_instant(snap_ev.get("checked_at")) or datetime.min.replace(tzinfo=timezone.utc)
                        entries.append((s_dt, dict(snap_ev)))
                entries.sort(key=lambda pair: (pair[0], _safe_str(pair[1].get("qc_date"))))
                return [pair[1] for pair in entries]

            def _append_chronological_history_only(
                row_dict: dict[str, Any], hist_entry: dict[str, Any]
            ) -> None:
                """仅按时间顺序补录迟到历史审计项，绝不修改当前追踪状态、最新日期或最新证据。"""
                merged_hist = _append_history_entry(
                    _safe_json_loads(row_dict.get("history_json"), []),
                    hist_entry,
                )
                active_session.execute(
                    tracks_tbl.update()
                    .where(tracks_tbl.c.id == row_dict["id"])
                    .values(history_json=_safe_json_dumps(merged_hist), updated_at=now)
                )
                row_dict["history_json"] = _safe_json_dumps(merged_hist)

            for raw_item in items:
                if not isinstance(raw_item, Mapping):
                    continue
                rule_id = _safe_str(
                    raw_item.get("rule_id")
                    or raw_item.get("rule_code")
                    or raw_item.get("customer_rule_id")
                ).upper()
                if not rule_id:
                    continue
                rule_name = _safe_str(
                    raw_item.get("rule_name") or raw_item.get("qc_point") or raw_item.get("title"),
                    max_len=256,
                )
                kind, eval_status, bcode, reason_code = _classify_eval_item(raw_item)
                object_keys = extract_issue_object_keys(raw_item, rule_id=rule_id)
                timeliness = is_timeliness_rule_id(rule_id, raw_item)
                late_makeup = _has_late_makeup_doc_signal(raw_item, reason_code)
                summary_text = _safe_str(
                    raw_item.get("customer_conclusion")
                    or raw_item.get("conclusion")
                    or raw_item.get("findings")
                    or raw_item.get("business_reason_summary")
                    or "",
                    max_len=1000,
                )
                evidence_excerpt = _safe_str(raw_item.get("evidence_excerpt"), max_len=400)
                source_document = _safe_str(raw_item.get("source_document"), max_len=128)
                remediation_suggestion = _safe_str(raw_item.get("remediation_suggestion"), max_len=500)
                evidence_payload = {
                    "reason_code": reason_code,
                    "business_status_code": bcode,
                    "evidence_excerpt": evidence_excerpt,
                    "source_document": source_document,
                    "remediation_suggestion": remediation_suggestion,
                    "evidence_run_id": ctx.run_id or "",
                }

                # 迟到历史批次（早于当前追踪或更晚冻结批次时点）：
                # 绝不倒写当前追踪，但严格基于 ctx.evaluation_cutoff 之前有效前态计算本次 S01 / S02 / S04-S07 的 batch_tracks
                if rule_id in stale_rule_ids:
                    stale_rule_eval_kinds.setdefault(rule_id, set()).add(kind)
                    if any(k != "case_singleton" for k in object_keys):
                        stale_rule_explicit_object_scoped.add(rule_id)
                    stale_rule_meta[rule_id] = {
                        "rule_name": rule_name,
                        "eval_status": eval_status,
                        "bcode": bcode,
                        "reason_code": reason_code,
                        "timeliness": timeliness,
                        "late_makeup": late_makeup,
                        "summary_text": summary_text,
                        "evidence_excerpt": evidence_excerpt,
                        "source_document": source_document,
                        "remediation_suggestion": remediation_suggestion,
                        "evidence_payload": evidence_payload,
                    }
                    if kind == "unverifiable":
                        abnormal_count += 1
                    for obj_key in object_keys:
                        tid_hist = build_track_identity_id(
                            source_id=ctx.source_id,
                            institute_id=ctx.institute_id,
                            patient_id=ctx.patient_id,
                            visit_id=ctx.visit_id,
                            scene=track_scene,
                            rule_set_key=ctx.rule_set_key,
                            rule_id=rule_id,
                            issue_object_key=obj_key,
                        )
                        prior_row = existing_by_id.get(tid_hist)
                        prior_snap_meta = (prior_snap_meta_by_rule.get(rule_id) or {}).get(obj_key)
                        prior_hist = _prior_history_before_cutoff(
                            prior_row, rule_id=rule_id, obj_key=obj_key
                        )
                        prior_state = (
                            _safe_str(prior_hist[-1].get("track_status")).lower()
                            if prior_hist
                            else ""
                        )
                        prior_open = prior_state in _OPEN_TRACK_STATUSES
                        prior_episode_start = None
                        if prior_open:
                            for ph in reversed(prior_hist):
                                if _safe_str(ph.get("track_status")).lower() in _OPEN_TRACK_STATUSES:
                                    prior_episode_start = ph
                                else:
                                    break
                        prior_first_date = (
                            _safe_str(prior_episode_start.get("qc_date"))[:10]
                            if isinstance(prior_episode_start, Mapping)
                            else ctx.qc_date
                        )
                        prior_first_at = (
                            _safe_str(prior_episode_start.get("checked_at"))
                            if isinstance(prior_episode_start, Mapping)
                            else ctx.evaluation_cutoff
                        )
                        base_meta = prior_row if prior_row is not None else (prior_snap_meta or {})

                        if kind == "non_compliant":
                            stale_touched_ids.add(tid_hist)
                            hist_status = "persisting" if prior_open else "new"
                            hist_time = bool(base_meta.get("historical_timeliness_defect")) or bool(timeliness)
                            if prior_row is not None:
                                _append_chronological_history_only(
                                    prior_row,
                                    {
                                        "qc_date": ctx.qc_date,
                                        "checked_at": ctx.evaluation_cutoff,
                                        "run_id": ctx.run_id,
                                        "job_id": ctx.job_id,
                                        "department": _safe_str(ctx.department, max_len=128),
                                        "eval_status": eval_status,
                                        "business_status_code": bcode,
                                        "reason_code": reason_code,
                                        "track_status": hist_status,
                                        "historical_timeliness_defect": hist_time,
                                        "missing_doc_resolved": bool(late_makeup),
                                        "summary_text": summary_text,
                                        "evidence_excerpt": evidence_excerpt,
                                        "source_document": source_document,
                                        "remediation_suggestion": remediation_suggestion,
                                    },
                                )
                            stale_batch_tracks.append(
                                project_issue_track(
                                    {
                                        "id": tid_hist,
                                        "source_id": ctx.source_id,
                                        "institute_id": ctx.institute_id,
                                        "patient_id": ctx.patient_id,
                                        "visit_id": ctx.visit_id,
                                        "scene": track_scene,
                                        "rule_set_key": ctx.rule_set_key,
                                        "rule_id": rule_id,
                                        "rule_name": rule_name or _safe_str(base_meta.get("rule_name")),
                                        "issue_object_key": obj_key,
                                        "track_status": hist_status,
                                        "last_eval_status": eval_status,
                                        "last_business_code": bcode,
                                        "last_reason_code": reason_code,
                                        "is_trial": bool(ctx.is_trial),
                                        "is_timeliness_rule": bool(timeliness),
                                        "historical_timeliness_defect": hist_time,
                                        "missing_doc_resolved": bool(late_makeup),
                                        "deduction_counted_once": True,
                                        "consecutive_days": (len(prior_hist) + 1) if prior_open else 1,
                                        "seen_dates_json": _safe_json_dumps([ctx.qc_date]),
                                        "first_seen_date": prior_first_date or ctx.qc_date,
                                        "first_seen_at": prior_first_at or ctx.evaluation_cutoff,
                                        "last_checked_date": ctx.qc_date,
                                        "last_checked_at": ctx.evaluation_cutoff,
                                        "rectified_at": None,
                                        "latest_run_id": ctx.run_id,
                                        "latest_job_id": ctx.job_id,
                                        "latest_envelope_id": ctx.envelope_id,
                                        "department": _safe_str(ctx.department, max_len=128),
                                        "attending_doctor": _safe_str(ctx.attending_doctor, max_len=128),
                                        "summary_text": summary_text,
                                        "evidence_json": _safe_json_dumps(evidence_payload),
                                        "history_json": "[]",
                                    }
                                )
                            )
                        elif kind == "compliant" and prior_open:
                            stale_touched_ids.add(tid_hist)
                            is_time = bool(base_meta.get("is_timeliness_rule")) or bool(timeliness)
                            hist_time = bool(base_meta.get("historical_timeliness_defect")) or is_time
                            doc_resolved = bool(base_meta.get("missing_doc_resolved")) or is_time or bool(late_makeup)
                            if prior_row is not None:
                                _append_chronological_history_only(
                                    prior_row,
                                    {
                                        "qc_date": ctx.qc_date,
                                        "checked_at": ctx.evaluation_cutoff,
                                        "run_id": ctx.run_id,
                                        "job_id": ctx.job_id,
                                        "department": _safe_str(ctx.department, max_len=128),
                                        "eval_status": eval_status,
                                        "business_status_code": bcode,
                                        "reason_code": reason_code,
                                        "track_status": "rectified",
                                        "historical_timeliness_defect": hist_time,
                                        "missing_doc_resolved": doc_resolved,
                                        "summary_text": summary_text,
                                        "evidence_excerpt": evidence_excerpt,
                                        "source_document": source_document,
                                        "remediation_suggestion": remediation_suggestion,
                                        "origin_defect_date": prior_first_date or _safe_str(base_meta.get("first_seen_date")),
                                    },
                                )
                            stale_batch_tracks.append(
                                project_issue_track(
                                    {
                                        "id": tid_hist,
                                        "source_id": ctx.source_id,
                                        "institute_id": ctx.institute_id,
                                        "patient_id": ctx.patient_id,
                                        "visit_id": ctx.visit_id,
                                        "scene": track_scene,
                                        "rule_set_key": ctx.rule_set_key,
                                        "rule_id": rule_id,
                                        "rule_name": rule_name or _safe_str(base_meta.get("rule_name")),
                                        "issue_object_key": obj_key,
                                        "track_status": "rectified",
                                        "last_eval_status": eval_status,
                                        "last_business_code": bcode,
                                        "last_reason_code": reason_code,
                                        "is_trial": bool(ctx.is_trial),
                                        "is_timeliness_rule": is_time,
                                        "historical_timeliness_defect": hist_time,
                                        "missing_doc_resolved": doc_resolved,
                                        "deduction_counted_once": True,
                                        "consecutive_days": len(prior_hist) or 1,
                                        "seen_dates_json": _safe_json_dumps([prior_first_date or ctx.qc_date]),
                                        "first_seen_date": prior_first_date or _safe_str(base_meta.get("first_seen_date")) or ctx.qc_date,
                                        "first_seen_at": prior_first_at or _safe_str(base_meta.get("first_seen_at")) or ctx.evaluation_cutoff,
                                        "last_checked_date": ctx.qc_date,
                                        "last_checked_at": ctx.evaluation_cutoff,
                                        "rectified_at": ctx.evaluation_cutoff,
                                        "latest_run_id": ctx.run_id,
                                        "latest_job_id": ctx.job_id,
                                        "latest_envelope_id": ctx.envelope_id,
                                        "department": _safe_str(ctx.department, max_len=128) or _safe_str(base_meta.get("department")),
                                        "attending_doctor": _safe_str(ctx.attending_doctor, max_len=128) or _safe_str(base_meta.get("attending_doctor")),
                                        "summary_text": summary_text,
                                        "evidence_json": _safe_json_dumps(evidence_payload),
                                        "history_json": "[]",
                                    }
                                )
                            )
                        elif kind in {"unverifiable", "not_applicable"} and prior_open:
                            stale_touched_ids.add(tid_hist)
                            if prior_row is not None:
                                _append_chronological_history_only(
                                    prior_row,
                                    {
                                        "qc_date": ctx.qc_date,
                                        "checked_at": ctx.evaluation_cutoff,
                                        "run_id": ctx.run_id,
                                        "job_id": ctx.job_id,
                                        "department": _safe_str(ctx.department, max_len=128),
                                        "eval_status": eval_status,
                                        "business_status_code": bcode,
                                        "reason_code": reason_code,
                                        "track_status": "unverifiable",
                                        "historical_timeliness_defect": bool(base_meta.get("historical_timeliness_defect")),
                                        "missing_doc_resolved": bool(base_meta.get("missing_doc_resolved")),
                                        "summary_text": summary_text,
                                        "evidence_excerpt": evidence_excerpt,
                                        "source_document": source_document,
                                        "remediation_suggestion": remediation_suggestion,
                                        "origin_defect_date": prior_first_date or _safe_str(base_meta.get("first_seen_date")),
                                    },
                                )
                            stale_batch_tracks.append(
                                project_issue_track(
                                    {
                                        "id": tid_hist,
                                        "source_id": ctx.source_id,
                                        "institute_id": ctx.institute_id,
                                        "patient_id": ctx.patient_id,
                                        "visit_id": ctx.visit_id,
                                        "scene": track_scene,
                                        "rule_set_key": ctx.rule_set_key,
                                        "rule_id": rule_id,
                                        "rule_name": rule_name or _safe_str(base_meta.get("rule_name")),
                                        "issue_object_key": obj_key,
                                        "track_status": "unverifiable",
                                        "last_eval_status": eval_status,
                                        "last_business_code": bcode,
                                        "last_reason_code": reason_code,
                                        "is_trial": bool(ctx.is_trial),
                                        "is_timeliness_rule": bool(base_meta.get("is_timeliness_rule")) or bool(timeliness),
                                        "historical_timeliness_defect": bool(base_meta.get("historical_timeliness_defect")),
                                        "missing_doc_resolved": bool(base_meta.get("missing_doc_resolved")),
                                        "deduction_counted_once": True,
                                        "consecutive_days": len(prior_hist) or 1,
                                        "seen_dates_json": _safe_json_dumps([prior_first_date or ctx.qc_date]),
                                        "first_seen_date": prior_first_date or _safe_str(base_meta.get("first_seen_date")) or ctx.qc_date,
                                        "first_seen_at": prior_first_at or _safe_str(base_meta.get("first_seen_at")) or ctx.evaluation_cutoff,
                                        "last_checked_date": ctx.qc_date,
                                        "last_checked_at": ctx.evaluation_cutoff,
                                        "rectified_at": None,
                                        "latest_run_id": ctx.run_id,
                                        "latest_job_id": ctx.job_id,
                                        "latest_envelope_id": ctx.envelope_id,
                                        "department": _safe_str(ctx.department, max_len=128) or _safe_str(base_meta.get("department")),
                                        "attending_doctor": _safe_str(ctx.attending_doctor, max_len=128) or _safe_str(base_meta.get("attending_doctor")),
                                        "summary_text": summary_text,
                                        "evidence_json": _safe_json_dumps(evidence_payload),
                                        "history_json": "[]",
                                    }
                                )
                            )
                    continue

                rule_eval_kinds.setdefault(rule_id, set()).add(kind)
                rule_latest_meta[rule_id] = {
                    "rule_name": rule_name,
                    "eval_status": eval_status,
                    "bcode": bcode,
                    "reason_code": reason_code,
                    "item": raw_item,
                    "summary_text": summary_text,
                    "evidence_excerpt": evidence_excerpt,
                    "source_document": source_document,
                    "remediation_suggestion": remediation_suggestion,
                    "evidence_payload": evidence_payload,
                }
                if kind == "unverifiable":
                    abnormal_count += 1
                if any(k != "case_singleton" for k in object_keys):
                    rule_explicit_object_scoped.add(rule_id)

                for obj_key in object_keys:
                    track_id = build_track_identity_id(
                        source_id=ctx.source_id,
                        institute_id=ctx.institute_id,
                        patient_id=ctx.patient_id,
                        visit_id=ctx.visit_id,
                        scene=track_scene,
                        rule_set_key=ctx.rule_set_key,
                        rule_id=rule_id,
                        issue_object_key=obj_key,
                    )
                    existing = existing_by_id.get(track_id)
                    if existing is not None and _is_stale_evaluation(existing, ctx):
                        continue

                    if kind == "non_compliant":
                        touched_ids.add(track_id)
                        if existing is None:
                            history = [
                                {
                                    "qc_date": ctx.qc_date,
                                    "checked_at": ctx.evaluation_cutoff,
                                    "run_id": ctx.run_id,
                                    "job_id": ctx.job_id,
                                    "eval_status": eval_status,
                                    "business_status_code": bcode,
                                    "reason_code": reason_code,
                                    "department": _safe_str(ctx.department, max_len=128),
                                    "track_status": "new",
                                    "historical_timeliness_defect": bool(timeliness),
                                    "missing_doc_resolved": bool(late_makeup),
                                    "summary_text": summary_text,
                                    "evidence_excerpt": evidence_excerpt,
                                    "source_document": source_document,
                                    "remediation_suggestion": remediation_suggestion,
                                }
                            ]
                            row_data = {
                                "id": track_id,
                                "source_id": ctx.source_id,
                                "institute_id": ctx.institute_id,
                                "patient_id": ctx.patient_id,
                                "visit_id": ctx.visit_id,
                                "scene": track_scene,
                                "rule_set_key": ctx.rule_set_key,
                                "rule_id": rule_id,
                                "rule_name": rule_name,
                                "issue_object_key": obj_key,
                                "track_status": "new",
                                "last_eval_status": eval_status,
                                "last_business_code": bcode,
                                "last_reason_code": reason_code,
                                "is_trial": bool(ctx.is_trial),
                                "is_timeliness_rule": bool(timeliness),
                                "historical_timeliness_defect": bool(timeliness),
                                "missing_doc_resolved": bool(late_makeup),
                                "deduction_counted_once": True,
                                "consecutive_days": 1,
                                "seen_dates_json": _safe_json_dumps([ctx.qc_date]),
                                "first_seen_date": ctx.qc_date,
                                "first_seen_at": ctx.evaluation_cutoff,
                                "last_checked_date": ctx.qc_date,
                                "last_checked_at": ctx.evaluation_cutoff,
                                "rectified_at": None,
                                "latest_run_id": ctx.run_id,
                                "latest_job_id": ctx.job_id,
                                "latest_envelope_id": ctx.envelope_id,
                                "department": _safe_str(ctx.department, max_len=128),
                                "attending_doctor": _safe_str(ctx.attending_doctor, max_len=128),
                                "summary_text": summary_text,
                                "evidence_json": _safe_json_dumps(evidence_payload),
                                "history_json": _safe_json_dumps(history),
                                "created_at": now,
                                "updated_at": now,
                            }
                            active_session.execute(tracks_tbl.insert().values(**row_data))
                            existing_by_id[track_id] = row_data
                            existing_by_rule.setdefault(rule_id, []).append(row_data)
                        else:
                            prev_status = _safe_str(existing.get("track_status"))
                            seen_dates = _safe_json_loads(existing.get("seen_dates_json"), [])
                            if ctx.qc_date not in seen_dates:
                                seen_dates.append(ctx.qc_date)
                                seen_dates = sorted(set(str(d) for d in seen_dates))
                            reopened_after_rectified = (
                                prev_status == "rectified"
                                and ctx.qc_date > _safe_str(existing.get("last_checked_date"))
                            )
                            if reopened_after_rectified:
                                new_status = "new"
                                consecutive_days = 1
                                seen_dates = [ctx.qc_date]
                                first_seen_date = ctx.qc_date
                                first_seen_at = ctx.evaluation_cutoff
                            elif (
                                prev_status == "new"
                                and ctx.qc_date == _safe_str(existing.get("first_seen_date"))
                                and len(seen_dates) == 1
                            ):
                                new_status = "new"
                                consecutive_days = 1
                                first_seen_date = _safe_str(existing.get("first_seen_date"))
                                first_seen_at = _safe_str(existing.get("first_seen_at"))
                            else:
                                new_status = "persisting"
                                consecutive_days = max(1, len(seen_dates))
                                first_seen_date = _safe_str(existing.get("first_seen_date"))
                                first_seen_at = _safe_str(existing.get("first_seen_at"))

                            is_time = bool(existing.get("is_timeliness_rule")) or timeliness
                            hist_time = bool(existing.get("historical_timeliness_defect")) or is_time
                            doc_resolved = (
                                bool(late_makeup)
                                if reopened_after_rectified
                                else (bool(existing.get("missing_doc_resolved")) or late_makeup)
                            )
                            history = _append_history_entry(
                                _safe_json_loads(existing.get("history_json"), []),
                                {
                                    "qc_date": ctx.qc_date,
                                    "checked_at": ctx.evaluation_cutoff,
                                    "run_id": ctx.run_id,
                                    "job_id": ctx.job_id,
                                    "department": _safe_str(ctx.department, max_len=128),
                                    "eval_status": eval_status,
                                    "business_status_code": bcode,
                                    "reason_code": reason_code,
                                    "track_status": new_status,
                                    "historical_timeliness_defect": hist_time,
                                    "missing_doc_resolved": doc_resolved,
                                    "summary_text": summary_text,
                                    "evidence_excerpt": evidence_excerpt,
                                    "source_document": source_document,
                                    "remediation_suggestion": remediation_suggestion,
                                },
                            )
                            updates = {
                                "rule_name": rule_name or _safe_str(existing.get("rule_name")),
                                "track_status": new_status,
                                "last_eval_status": eval_status,
                                "last_business_code": bcode,
                                "last_reason_code": reason_code,
                                "is_trial": bool(ctx.is_trial),
                                "is_timeliness_rule": is_time,
                                "historical_timeliness_defect": hist_time,
                                "missing_doc_resolved": doc_resolved,
                                "deduction_counted_once": True,
                                "consecutive_days": consecutive_days,
                                "seen_dates_json": _safe_json_dumps(seen_dates),
                                "first_seen_date": first_seen_date,
                                "first_seen_at": first_seen_at,
                                "last_checked_date": ctx.qc_date,
                                "last_checked_at": ctx.evaluation_cutoff,
                                "rectified_at": None,
                                "latest_run_id": ctx.run_id,
                                "latest_job_id": ctx.job_id,
                                "latest_envelope_id": ctx.envelope_id,
                                "department": _safe_str(ctx.department, max_len=128) or _safe_str(existing.get("department")),
                                "attending_doctor": _safe_str(ctx.attending_doctor, max_len=128) or _safe_str(existing.get("attending_doctor")),
                                "summary_text": (
                                    summary_text
                                    if (
                                        summary_text
                                        or evidence_excerpt
                                        or (
                                            _safe_str(ctx.department)
                                            and _safe_str(ctx.department) != _safe_str(existing.get("department"))
                                        )
                                    )
                                    else _safe_str(existing.get("summary_text"))
                                ),
                                "evidence_json": _safe_json_dumps(evidence_payload),
                                "history_json": _safe_json_dumps(history),
                                "updated_at": now,
                            }
                            active_session.execute(
                                tracks_tbl.update()
                                .where(tracks_tbl.c.id == track_id)
                                .values(**updates)
                            )
                            existing.update(updates)

                    elif kind == "compliant" and existing is not None:
                        touched_ids.add(track_id)
                        batch_evidence_overrides[track_id] = {
                            "summary_text": summary_text,
                            "evidence": evidence_payload,
                        }
                        self._transition_existing_to_rectified(
                            active_session,
                            tracks_tbl,
                            existing,
                            ctx=ctx,
                            eval_status=eval_status,
                            bcode=bcode,
                            reason_code=reason_code,
                            timeliness=timeliness,
                            late_makeup=late_makeup,
                            summary_text=summary_text,
                            evidence_excerpt=evidence_excerpt,
                            source_document=source_document,
                            remediation_suggestion=remediation_suggestion,
                            now=now,
                        )
                    elif kind in {"unverifiable", "not_applicable"} and existing is not None:
                        touched_ids.add(track_id)
                        batch_evidence_overrides[track_id] = {
                            "summary_text": summary_text,
                            "evidence": evidence_payload,
                        }
                        self._transition_existing_to_unverifiable(
                            active_session,
                            tracks_tbl,
                            existing,
                            ctx=ctx,
                            eval_status=eval_status,
                            bcode=bcode,
                            reason_code=reason_code,
                            summary_text=summary_text,
                            evidence_excerpt=evidence_excerpt,
                            source_document=source_document,
                            remediation_suggestion=remediation_suggestion,
                            now=now,
                        )

            # 对本轮已评估、但未逐对象返回旧 issue_object_key 的历史未闭环问题执行规则级收口：
            # - 若该规则本轮明确 compliant（且无任何 non_compliant/unverifiable 对象），标记 rectified；
            # - 若该规则本轮为 unverifiable/not_applicable，标记 unverifiable（绝不自动视为已整改）。
            evaluated_set = {
                _safe_str(rid).upper()
                for rid in (evaluated_rule_ids or rule_eval_kinds.keys())
                if _safe_str(rid)
            } - stale_rule_ids
            for rule_id in evaluated_set:
                kinds = rule_eval_kinds.get(rule_id, set())
                meta = rule_latest_meta.get(rule_id) or {}
                for existing in existing_by_rule.get(rule_id, []):
                    tid = str(existing["id"])
                    if tid in touched_ids or _is_stale_evaluation(existing, ctx):
                        continue
                    prev_st = _safe_str(existing.get("track_status"))
                    if prev_st == "rectified" and kinds == {"compliant"}:
                        self._advance_rectified_check_date(
                            active_session,
                            tracks_tbl,
                            existing,
                            ctx=ctx,
                            now=now,
                        )
                        if existing.get("_confirmed_manual_closure"):
                            batch_evidence_overrides[tid] = {
                                "summary_text": _safe_str(meta.get("summary_text")),
                                "evidence": dict(meta.get("evidence_payload") or {}),
                            }
                        continue
                    if prev_st not in _OPEN_TRACK_STATUSES:
                        continue
                    partial_obj_rectified = (
                        rule_id in rule_explicit_object_scoped
                        and _safe_str(existing.get("issue_object_key")) != "case_singleton"
                        and kinds == {"non_compliant"}
                    )
                    if kinds == {"compliant"} or partial_obj_rectified:
                        batch_evidence_overrides[tid] = {
                            "summary_text": _safe_str(meta.get("summary_text")),
                            "evidence": dict(meta.get("evidence_payload") or {}),
                        }
                        self._transition_existing_to_rectified(
                            active_session,
                            tracks_tbl,
                            existing,
                            ctx=ctx,
                            eval_status="compliant" if partial_obj_rectified else _safe_str(meta.get("eval_status"), default="compliant"),
                            bcode="S01" if partial_obj_rectified else _safe_str(meta.get("bcode"), default="S01"),
                            reason_code="requirement_satisfied" if partial_obj_rectified else _safe_str(meta.get("reason_code")),
                            timeliness=is_timeliness_rule_id(rule_id, meta.get("item")),
                            late_makeup=_has_late_makeup_doc_signal(
                                meta.get("item") or {}, _safe_str(meta.get("reason_code"))
                            ),
                            summary_text=_safe_str(meta.get("summary_text")),
                            evidence_excerpt=_safe_str(meta.get("evidence_excerpt")),
                            source_document=_safe_str(meta.get("source_document")),
                            remediation_suggestion=_safe_str(meta.get("remediation_suggestion")),
                            now=now,
                        )
                    elif "unverifiable" in kinds or "not_applicable" in kinds or not kinds:
                        batch_evidence_overrides[tid] = {
                            "summary_text": _safe_str(meta.get("summary_text")),
                            "evidence": dict(meta.get("evidence_payload") or {}),
                        }
                        self._transition_existing_to_unverifiable(
                            active_session,
                            tracks_tbl,
                            existing,
                            ctx=ctx,
                            eval_status=_safe_str(meta.get("eval_status"), default="data_gap"),
                            bcode=_safe_str(meta.get("bcode"), default="S04"),
                            reason_code=_safe_str(meta.get("reason_code"), default="data_unavailable"),
                            summary_text=_safe_str(meta.get("summary_text")),
                            evidence_excerpt=_safe_str(meta.get("evidence_excerpt")),
                            source_document=_safe_str(meta.get("source_document")),
                            remediation_suggestion=_safe_str(meta.get("remediation_suggestion")),
                            now=now,
                        )

            # 对迟到规则中未按显式对象键命中的既往未闭环多对象追踪执行统一逐对象规则级迟到投影（不倒写当前追踪）：
            # 与正常路径共用 partial_obj_rectified 裁决，同时覆盖来自 tracks 与 071 冻结前态快照的全部未闭环对象
            for rule_id in sorted(stale_rule_eval_kinds.keys()):
                s_kinds = stale_rule_eval_kinds.get(rule_id, set())
                s_meta = stale_rule_meta.get(rule_id) or {}
                candidate_objects: dict[str, tuple[Optional[dict[str, Any]], dict[str, Any]]] = {}
                for prior_row in existing_by_rule.get(rule_id, []):
                    obj_k = _safe_str(prior_row.get("issue_object_key"), default="case_singleton")
                    candidate_objects[obj_k] = (prior_row, prior_row)
                for obj_k, snap_m in (prior_snap_meta_by_rule.get(rule_id) or {}).items():
                    if obj_k not in candidate_objects:
                        candidate_objects[obj_k] = (None, snap_m)
                for obj_k, (prior_row, base_meta) in candidate_objects.items():
                    tid = (
                        str(prior_row["id"])
                        if prior_row is not None
                        else build_track_identity_id(
                            source_id=ctx.source_id,
                            institute_id=ctx.institute_id,
                            patient_id=ctx.patient_id,
                            visit_id=ctx.visit_id,
                            scene=track_scene,
                            rule_set_key=ctx.rule_set_key,
                            rule_id=rule_id,
                            issue_object_key=obj_k,
                        )
                    )
                    if tid in stale_touched_ids:
                        continue
                    prior_hist = _prior_history_before_cutoff(
                        prior_row, rule_id=rule_id, obj_key=obj_k
                    )
                    prior_state = (
                        _safe_str(prior_hist[-1].get("track_status")).lower()
                        if prior_hist
                        else ""
                    )
                    if prior_state not in _OPEN_TRACK_STATUSES:
                        continue
                    prior_ep_start = None
                    for ph in reversed(prior_hist):
                        if _safe_str(ph.get("track_status")).lower() in _OPEN_TRACK_STATUSES:
                            prior_ep_start = ph
                        else:
                            break
                    prior_first_date = (
                        _safe_str(prior_ep_start.get("qc_date"))[:10]
                        if isinstance(prior_ep_start, Mapping)
                        else _safe_str(base_meta.get("first_seen_date"))[:10]
                    )
                    prior_first_at = (
                        _safe_str(prior_ep_start.get("checked_at"))
                        if isinstance(prior_ep_start, Mapping)
                        else _safe_str(base_meta.get("first_seen_at"))
                    )
                    partial_obj_rectified = (
                        rule_id in stale_rule_explicit_object_scoped
                        and obj_k != "case_singleton"
                        and s_kinds == {"non_compliant"}
                    )
                    if s_kinds == {"compliant"} or partial_obj_rectified:
                        is_time = bool(base_meta.get("is_timeliness_rule")) or bool(s_meta.get("timeliness"))
                        hist_time = bool(base_meta.get("historical_timeliness_defect")) or is_time
                        doc_resolved = bool(base_meta.get("missing_doc_resolved")) or is_time or bool(s_meta.get("late_makeup"))
                        rect_eval_status = (
                            "compliant"
                            if partial_obj_rectified
                            else _safe_str(s_meta.get("eval_status"), default="compliant")
                        )
                        rect_bcode = (
                            "S01"
                            if partial_obj_rectified
                            else _safe_str(s_meta.get("bcode"), default="S01")
                        )
                        rect_reason = (
                            "requirement_satisfied"
                            if partial_obj_rectified
                            else _safe_str(s_meta.get("reason_code"))
                        )
                        if prior_row is not None:
                            _append_chronological_history_only(
                                prior_row,
                                {
                                    "qc_date": ctx.qc_date,
                                    "checked_at": ctx.evaluation_cutoff,
                                    "run_id": ctx.run_id,
                                    "job_id": ctx.job_id,
                                    "department": _safe_str(ctx.department, max_len=128),
                                    "eval_status": rect_eval_status,
                                    "business_status_code": rect_bcode,
                                    "reason_code": rect_reason,
                                    "track_status": "rectified",
                                    "historical_timeliness_defect": hist_time,
                                    "missing_doc_resolved": doc_resolved,
                                    "summary_text": _safe_str(s_meta.get("summary_text")),
                                    "evidence_excerpt": _safe_str(s_meta.get("evidence_excerpt")),
                                    "source_document": _safe_str(s_meta.get("source_document")),
                                    "remediation_suggestion": _safe_str(s_meta.get("remediation_suggestion")),
                                    "origin_defect_date": prior_first_date or _safe_str(base_meta.get("first_seen_date")),
                                },
                            )
                        stale_batch_tracks.append(
                            project_issue_track(
                                {
                                    "id": tid,
                                    "source_id": ctx.source_id,
                                    "institute_id": ctx.institute_id,
                                    "patient_id": ctx.patient_id,
                                    "visit_id": ctx.visit_id,
                                    "scene": track_scene,
                                    "rule_set_key": ctx.rule_set_key,
                                    "rule_id": rule_id,
                                    "rule_name": _safe_str(s_meta.get("rule_name")) or _safe_str(base_meta.get("rule_name")),
                                    "issue_object_key": obj_k,
                                    "track_status": "rectified",
                                    "last_eval_status": rect_eval_status,
                                    "last_business_code": rect_bcode,
                                    "last_reason_code": rect_reason,
                                    "is_trial": bool(ctx.is_trial),
                                    "is_timeliness_rule": is_time,
                                    "historical_timeliness_defect": hist_time,
                                    "missing_doc_resolved": doc_resolved,
                                    "deduction_counted_once": True,
                                    "consecutive_days": len(prior_hist) or 1,
                                    "seen_dates_json": _safe_json_dumps([prior_first_date or ctx.qc_date]),
                                    "first_seen_date": prior_first_date or _safe_str(base_meta.get("first_seen_date")) or ctx.qc_date,
                                    "first_seen_at": prior_first_at or _safe_str(base_meta.get("first_seen_at")) or ctx.evaluation_cutoff,
                                    "last_checked_date": ctx.qc_date,
                                    "last_checked_at": ctx.evaluation_cutoff,
                                    "rectified_at": ctx.evaluation_cutoff,
                                    "latest_run_id": ctx.run_id,
                                    "latest_job_id": ctx.job_id,
                                    "latest_envelope_id": ctx.envelope_id,
                                    "department": _safe_str(ctx.department, max_len=128) or _safe_str(base_meta.get("department")),
                                    "attending_doctor": _safe_str(ctx.attending_doctor, max_len=128) or _safe_str(base_meta.get("attending_doctor")),
                                    "summary_text": _safe_str(s_meta.get("summary_text")),
                                    "evidence_json": _safe_json_dumps(s_meta.get("evidence_payload") or {}),
                                    "history_json": "[]",
                                }
                            )
                        )
                    elif "unverifiable" in s_kinds or "not_applicable" in s_kinds:
                        if prior_row is not None:
                            _append_chronological_history_only(
                                prior_row,
                                {
                                    "qc_date": ctx.qc_date,
                                    "checked_at": ctx.evaluation_cutoff,
                                    "run_id": ctx.run_id,
                                    "job_id": ctx.job_id,
                                    "department": _safe_str(ctx.department, max_len=128),
                                    "eval_status": _safe_str(s_meta.get("eval_status"), default="data_gap"),
                                    "business_status_code": _safe_str(s_meta.get("bcode"), default="S04"),
                                    "reason_code": _safe_str(s_meta.get("reason_code")),
                                    "track_status": "unverifiable",
                                    "historical_timeliness_defect": bool(base_meta.get("historical_timeliness_defect")),
                                    "missing_doc_resolved": bool(base_meta.get("missing_doc_resolved")),
                                    "summary_text": _safe_str(s_meta.get("summary_text")),
                                    "evidence_excerpt": _safe_str(s_meta.get("evidence_excerpt")),
                                    "source_document": _safe_str(s_meta.get("source_document")),
                                    "remediation_suggestion": _safe_str(s_meta.get("remediation_suggestion")),
                                    "origin_defect_date": prior_first_date or _safe_str(base_meta.get("first_seen_date")),
                                },
                            )
                        stale_batch_tracks.append(
                            project_issue_track(
                                {
                                    "id": tid,
                                    "source_id": ctx.source_id,
                                    "institute_id": ctx.institute_id,
                                    "patient_id": ctx.patient_id,
                                    "visit_id": ctx.visit_id,
                                    "scene": track_scene,
                                    "rule_set_key": ctx.rule_set_key,
                                    "rule_id": rule_id,
                                    "rule_name": _safe_str(s_meta.get("rule_name")) or _safe_str(base_meta.get("rule_name")),
                                    "issue_object_key": obj_k,
                                    "track_status": "unverifiable",
                                    "last_eval_status": _safe_str(s_meta.get("eval_status"), default="data_gap"),
                                    "last_business_code": _safe_str(s_meta.get("bcode"), default="S04"),
                                    "last_reason_code": _safe_str(s_meta.get("reason_code")),
                                    "is_trial": bool(ctx.is_trial),
                                    "is_timeliness_rule": bool(base_meta.get("is_timeliness_rule")) or bool(s_meta.get("timeliness")),
                                    "historical_timeliness_defect": bool(base_meta.get("historical_timeliness_defect")),
                                    "missing_doc_resolved": bool(base_meta.get("missing_doc_resolved")),
                                    "deduction_counted_once": True,
                                    "consecutive_days": len(prior_hist) or 1,
                                    "seen_dates_json": _safe_json_dumps([prior_first_date or ctx.qc_date]),
                                    "first_seen_date": prior_first_date or _safe_str(base_meta.get("first_seen_date")) or ctx.qc_date,
                                    "first_seen_at": prior_first_at or _safe_str(base_meta.get("first_seen_at")) or ctx.evaluation_cutoff,
                                    "last_checked_date": ctx.qc_date,
                                    "last_checked_at": ctx.evaluation_cutoff,
                                    "rectified_at": None,
                                    "latest_run_id": ctx.run_id,
                                    "latest_job_id": ctx.job_id,
                                    "latest_envelope_id": ctx.envelope_id,
                                    "department": _safe_str(ctx.department, max_len=128) or _safe_str(base_meta.get("department")),
                                    "attending_doctor": _safe_str(ctx.attending_doctor, max_len=128) or _safe_str(base_meta.get("attending_doctor")),
                                    "summary_text": _safe_str(s_meta.get("summary_text")),
                                    "evidence_json": _safe_json_dumps(s_meta.get("evidence_payload") or {}),
                                    "history_json": "[]",
                                }
                            )
                        )

            if owns_session:
                active_session.commit()

            projected_tracks = [
                project_issue_track(row)
                for row in sorted(
                    existing_by_id.values(),
                    key=lambda r: (
                        {"new": 0, "persisting": 1, "unverifiable": 2, "rectified": 3}.get(
                            _safe_str(r.get("track_status")), 9
                        ),
                        _safe_str(r.get("rule_id")),
                        _safe_str(r.get("issue_object_key")),
                    ),
                )
            ]
            counts = summarize_tracks_counts(projected_tracks, abnormal_count=abnormal_count)
            # batch_tracks 严格反映本批次实际参评规则与对象的当次事实及当次证据：
            # - 未参与本批次评价的历史规则（例如转科后仅局部复查另一规则）绝不混入本次批次快照或被重标科室；
            # - 迟到规则使用 stale_batch_tracks（不借用未来日追踪）；
            # - 当次状态转为 rectified/unverifiable 的规则使用本次复查证据（不冒用首日旧缺陷引文）
            evaluated_in_batch = {
                _safe_str(r).upper() for r in (evaluated_set | set(rule_eval_kinds.keys())) if _safe_str(r)
            }
            non_stale_projected: list[dict[str, Any]] = []
            for t in projected_tracks:
                t_rid = _safe_str(t.get("rule_id")).upper()
                t_id = _safe_str(t.get("id"))
                if t_rid in stale_rule_ids:
                    continue
                if t_rid not in evaluated_in_batch:
                    continue
                if t_id not in touched_ids and t_id not in batch_evidence_overrides:
                    continue
                override = batch_evidence_overrides.get(t_id)
                if override is not None:
                    non_stale_projected.append(
                        {
                            **t,
                            "summary_text": override["summary_text"],
                            "issue_summary": override["summary_text"],
                            "evidence": override["evidence"],
                            "confirmed_manual_closure": bool(
                                existing_by_id[t_id].get("_confirmed_manual_closure")
                            ),
                        }
                    )
                else:
                    non_stale_projected.append(t)
            batch_tracks = [*non_stale_projected, *stale_batch_tracks]
            return {
                "skipped": False,
                "roster_status": roster_status,
                "counts": counts,
                "tracks": projected_tracks,
                "batch_tracks": batch_tracks,
                "stale_rule_ids": sorted(stale_rule_ids),
            }
        except Exception:
            if owns_session:
                active_session.rollback()
            raise
        finally:
            if owns_session:
                active_session.close()

    def _pending_manual_closure(
        self, session: Session, existing: Mapping[str, Any], ctx: CaseEvaluationContext
    ) -> Optional[list[dict[str, Any]]]:
        """按当前缺陷周期的 070 事件和批次来源核实：定时检出、手动整改、尚未经定时确认。"""
        history = _safe_json_loads(existing.get("history_json"), [])
        if not isinstance(history, list) or not history or not isinstance(history[-1], dict):
            return None
        closure = history[-1]
        if (
            closure.get("track_status") != "rectified"
            or closure.get("business_status_code") != "S01"
            or closure.get("checked_at") != existing.get("rectified_at")
            or not closure.get("run_id")
            or closure.get("scheduled_confirmation_date")
            or not closure.get("qc_date")
            or _safe_str(closure["qc_date"]) >= ctx.qc_date
        ):
            return None
        defect_runs = set()
        for event in reversed(history[:-1]):
            if not isinstance(event, Mapping) or event.get("track_status") == "rectified":
                break
            if event.get("business_status_code") == "S02" and event.get("run_id"):
                defect_runs.add(event["run_id"])
        if not defect_runs:
            return None
        runs, _ = self._tables(session)
        query = select(runs.c.id, runs.c.trigger_mode).where(
            runs.c.id.in_(defect_runs | {closure["run_id"]}),
            runs.c.source_id == ctx.source_id,
            runs.c.institute_id == ctx.institute_id,
            runs.c.rule_set_key == ctx.rule_set_key,
            runs.c.task_status.in_(("completed", "partial_failed")),
        )
        modes = dict(session.execute(query).all())
        if modes.get(closure["run_id"]) != "manual":
            return None
        if not any(modes.get(run_id) == "scheduled" for run_id in defect_runs):
            return None
        return history

    def _advance_rectified_check_date(
        self,
        session: Session,
        tracks_tbl: Table,
        existing: dict[str, Any],
        *,
        ctx: CaseEvaluationContext,
        now: datetime,
    ) -> None:
        """已闭环整改缺陷在后续业务日继续合规时：推进核验日期，严禁覆盖原始 rectified_at 或重复记为当日新增整改。"""
        if _safe_str(existing.get("track_status")) != "rectified":
            return
        if _is_stale_evaluation(existing, ctx):
            return
        if (
            _safe_str(existing.get("last_checked_date")) == ctx.qc_date
            and _safe_str(existing.get("last_checked_at")) == ctx.evaluation_cutoff
        ):
            return
        updates = {
            "last_checked_date": ctx.qc_date,
            "last_checked_at": ctx.evaluation_cutoff,
            "latest_run_id": ctx.run_id,
            "latest_job_id": ctx.job_id,
            "latest_envelope_id": ctx.envelope_id,
            "updated_at": now,
        }
        # 只在当前对象本轮明确合规时确认一次。保留手动整改时间和原始 run_id，
        # 用同一闭环事件上的确认日去重，不追加第二次状态转换或改写历史快照。
        if ctx.confirm_scheduled_closures:
            history = self._pending_manual_closure(session, existing, ctx)
            if history:
                history[-1]["scheduled_confirmation_date"] = ctx.qc_date
                updates["history_json"] = _safe_json_dumps(history)
                existing["_confirmed_manual_closure"] = True
        session.execute(
            tracks_tbl.update().where(tracks_tbl.c.id == existing["id"]).values(**updates)
        )
        existing.update(updates)

    def _transition_existing_to_rectified(
        self,
        session: Session,
        tracks_tbl: Table,
        existing: dict[str, Any],
        *,
        ctx: CaseEvaluationContext,
        eval_status: str,
        bcode: str,
        reason_code: str,
        timeliness: bool,
        late_makeup: bool,
        summary_text: str = "",
        evidence_excerpt: str = "",
        source_document: str = "",
        remediation_suggestion: str = "",
        now: datetime,
    ) -> None:
        prev_st = _safe_str(existing.get("track_status"))
        if prev_st == "rectified":
            self._advance_rectified_check_date(
                session, tracks_tbl, existing, ctx=ctx, now=now
            )
            return
        if prev_st not in _OPEN_TRACK_STATUSES:
            return
        is_time = bool(existing.get("is_timeliness_rule")) or timeliness
        hist_time = bool(existing.get("historical_timeliness_defect")) or is_time
        doc_resolved = bool(existing.get("missing_doc_resolved")) or is_time or late_makeup
        history = _append_history_entry(
            _safe_json_loads(existing.get("history_json"), []),
            {
                "qc_date": ctx.qc_date,
                "checked_at": ctx.evaluation_cutoff,
                "run_id": ctx.run_id,
                "job_id": ctx.job_id,
                "department": _safe_str(ctx.department, max_len=128),
                "eval_status": eval_status,
                "business_status_code": bcode,
                "reason_code": reason_code,
                **({"scheduled_confirmation_date": ctx.qc_date} if ctx.confirm_scheduled_closures else {}),
                "track_status": "rectified",
                "historical_timeliness_defect": hist_time,
                "missing_doc_resolved": doc_resolved,
                "summary_text": summary_text,
                "evidence_excerpt": evidence_excerpt,
                "source_document": source_document,
                "remediation_suggestion": remediation_suggestion,
                "origin_defect_date": _safe_str(existing.get("first_seen_date")),
            },
        )
        updates = {
            "track_status": "rectified",
            "last_eval_status": eval_status,
            "last_business_code": bcode,
            "last_reason_code": reason_code,
            "is_timeliness_rule": is_time,
            "historical_timeliness_defect": hist_time,
            "missing_doc_resolved": doc_resolved,
            "last_checked_date": ctx.qc_date,
            "last_checked_at": ctx.evaluation_cutoff,
            "rectified_at": ctx.evaluation_cutoff,
            "latest_run_id": ctx.run_id,
            "latest_job_id": ctx.job_id,
            "latest_envelope_id": ctx.envelope_id,
            "history_json": _safe_json_dumps(history),
            "updated_at": now,
        }
        session.execute(
            tracks_tbl.update().where(tracks_tbl.c.id == existing["id"]).values(**updates)
        )
        existing.update(updates)

    def _transition_existing_to_unverifiable(
        self,
        session: Session,
        tracks_tbl: Table,
        existing: dict[str, Any],
        *,
        ctx: CaseEvaluationContext,
        eval_status: str,
        bcode: str,
        reason_code: str,
        summary_text: str = "",
        evidence_excerpt: str = "",
        source_document: str = "",
        remediation_suggestion: str = "",
        now: datetime,
    ) -> None:
        if _safe_str(existing.get("track_status")) not in _OPEN_TRACK_STATUSES:
            return
        history = _append_history_entry(
            _safe_json_loads(existing.get("history_json"), []),
            {
                "qc_date": ctx.qc_date,
                "checked_at": ctx.evaluation_cutoff,
                "run_id": ctx.run_id,
                "job_id": ctx.job_id,
                "department": _safe_str(ctx.department, max_len=128),
                "eval_status": eval_status,
                "business_status_code": bcode,
                "reason_code": reason_code,
                "track_status": "unverifiable",
                "historical_timeliness_defect": bool(existing.get("historical_timeliness_defect")),
                "missing_doc_resolved": bool(existing.get("missing_doc_resolved")),
                "summary_text": summary_text,
                "evidence_excerpt": evidence_excerpt,
                "source_document": source_document,
                "remediation_suggestion": remediation_suggestion,
                "origin_defect_date": _safe_str(existing.get("first_seen_date")),
            },
        )
        updates = {
            "track_status": "unverifiable",
            "last_eval_status": eval_status,
            "last_business_code": bcode,
            "last_reason_code": reason_code,
            "last_checked_date": ctx.qc_date,
            "last_checked_at": ctx.evaluation_cutoff,
            "latest_run_id": ctx.run_id,
            "latest_job_id": ctx.job_id,
            "latest_envelope_id": ctx.envelope_id,
            "history_json": _safe_json_dumps(history),
            "updated_at": now,
        }
        session.execute(
            tracks_tbl.update().where(tracks_tbl.c.id == existing["id"]).values(**updates)
        )
        existing.update(updates)

    def upsert_daily_run(
        self,
        *,
        run_key: str,
        source_id: str,
        institute_id: str,
        qc_date: str,
        evaluation_cutoff: str,
        data_cutoff_time: Optional[str] = None,
        trigger_mode: str = "scheduled",
        schedule_plan_id: Optional[str] = None,
        batch_job_id: Optional[str] = None,
        task_status: str = "completed",
        is_trial: bool = False,
        rule_set_key: str = LUXIAN_0609_RULE_SET_KEY,
        rule_set_version: str = "",
        counts: Optional[Mapping[str, int]] = None,
        data_warnings: Optional[Sequence[str]] = None,
        summary_payload: Optional[Mapping[str, Any]] = None,
        created_by: Optional[str] = None,
        session: Optional[Session] = None,
        insert_only: bool = False,
    ) -> dict[str, Any]:
        """幂等写入或更新单日运行质控运行账本，保证同 run_key 绝不重复记账。

        当 ``insert_only=True`` 时跳过 ``SELECT -> UPDATE``，直接执行数据库 ``INSERT``，
        由数据库唯一约束（``uq_running_qc_daily_runs_run_key``）原子裁决并发竞争并抛出
        ``IntegrityError``，严禁并发请求覆盖既有 070/071 账本。
        """
        owns_session = session is None
        active_session = session if session is not None else self._sessions()
        try:
            runs_tbl, _ = self._tables(active_session)
            now = _utc_naive_now()
            safe_run_key = normalize_run_key(run_key)
            run_id = build_daily_run_id(safe_run_key)
            c = dict(counts or {})
            existing = (
                None
                if insert_only
                else (
                    active_session.execute(
                        select(runs_tbl).where(runs_tbl.c.run_key == safe_run_key)
                    )
                    .mappings()
                    .first()
                )
            )
            values = {
                "source_id": _safe_str(source_id, max_len=64),
                "institute_id": _safe_str(institute_id, max_len=128),
                "qc_date": _safe_str(qc_date, max_len=10),
                "evaluation_cutoff": _safe_str(evaluation_cutoff, max_len=32),
                "data_cutoff_time": _safe_str(data_cutoff_time, max_len=32) or None,
                "trigger_mode": _safe_str(trigger_mode, max_len=16, default="scheduled"),
                "schedule_plan_id": _safe_str(schedule_plan_id, max_len=64) or None,
                "batch_job_id": _safe_str(batch_job_id, max_len=64) or None,
                "task_status": _safe_str(task_status, max_len=32, default="completed"),
                "is_trial": bool(is_trial),
                "rule_set_key": _safe_str(rule_set_key, max_len=100, default=LUXIAN_0609_RULE_SET_KEY),
                "rule_set_version": _safe_str(rule_set_version, max_len=64),
                "enrolled_cases": int(c.get("enrolled_cases") or 0),
                "confirmed_issue_cases": int(c.get("confirmed_issue_cases") or 0),
                "new_issues": int(c.get("new_issues") or 0),
                "persisting_issues": int(c.get("persisting_issues") or 0),
                "rectified_issues": int(c.get("rectified_issues") or 0),
                "unverifiable_issues": int(c.get("unverifiable_issues") or 0),
                "uncompleted_or_abnormal": int(c.get("uncompleted_or_abnormal") or 0),
                "data_warnings_json": _safe_json_dumps(list(data_warnings or [])),
                "summary_json": _safe_json_dumps(dict(summary_payload or {})),
                "created_by": _safe_str(created_by, max_len=64) or None,
                "finished_at": now if task_status in {"completed", "partial_failed", "failed"} else None,
                "updated_at": now,
            }
            if existing is None:
                row = {
                    "id": run_id,
                    "run_key": safe_run_key,
                    "started_at": now,
                    "created_at": now,
                    **values,
                }
                active_session.execute(runs_tbl.insert().values(**row))
            else:
                active_session.execute(
                    runs_tbl.update()
                    .where(runs_tbl.c.id == existing["id"])
                    .values(**values)
                )
                row = {**dict(existing), **values}
            if owns_session:
                active_session.commit()
            return project_daily_run(row)
        except Exception:
            if owns_session:
                active_session.rollback()
            raise
        finally:
            if owns_session:
                active_session.close()

    def get_daily_run_by_run_key(
        self,
        run_key: str,
        *,
        session: Optional[Session] = None,
    ) -> Optional[dict[str, Any]]:
        """按唯一业务幂等键 run_key 精确读取运行账本记录。"""
        safe_run_key = _normalize_run_key(run_key)
        owns_session = session is None
        active_session = session if session is not None else self._sessions()
        try:
            if not is_running_qc_tracking_ready(active_session):
                return None
            runs_tbl, _ = self._tables(active_session)
            row = (
                active_session.execute(
                    select(runs_tbl).where(runs_tbl.c.run_key == safe_run_key)
                )
                .mappings()
                .first()
            )
            return project_daily_run(dict(row)) if row is not None else None
        finally:
            if owns_session:
                active_session.close()

    def list_daily_runs(
        self,
        *,
        source_id: Optional[str] = None,
        institute_id: Optional[str] = None,
        qc_date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        trigger_mode: Optional[str] = None,
        is_trial: Optional[bool] = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        with self._sessions() as session:
            if not is_running_qc_tracking_ready(session):
                return []
            runs_tbl, _ = self._tables(session)
            conds = []
            if source_id:
                conds.append(runs_tbl.c.source_id == source_id)
            if institute_id:
                conds.append(runs_tbl.c.institute_id == institute_id)
            if qc_date:
                conds.append(runs_tbl.c.qc_date == _safe_str(qc_date)[:10])
            if start_date:
                conds.append(runs_tbl.c.qc_date >= _safe_str(start_date)[:10])
            if end_date:
                conds.append(runs_tbl.c.qc_date <= _safe_str(end_date)[:10])
            if trigger_mode:
                conds.append(runs_tbl.c.trigger_mode == _safe_str(trigger_mode).lower())
            if is_trial is not None:
                conds.append(runs_tbl.c.is_trial == bool(is_trial))
            stmt = select(runs_tbl)
            if conds:
                stmt = stmt.where(and_(*conds))
            max_limit = 500 if (qc_date or start_date or end_date) else 200
            rows = (
                session.execute(
                    stmt.order_by(
                        desc(runs_tbl.c.qc_date),
                        desc(runs_tbl.c.updated_at),
                    ).limit(max(1, min(limit, max_limit)))
                )
                .mappings()
                .all()
            )
            return [project_daily_run(dict(r)) for r in rows]

    def list_case_tracks(
        self,
        *,
        source_id: Optional[str] = None,
        institute_id: str,
        patient_id: str,
        visit_id: str,
        is_trial: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        with self._sessions() as session:
            if not is_running_qc_tracking_ready(session):
                return []
            _, tracks_tbl = self._tables(session)
            scene_cond = (
                tracks_tbl.c.scene == _track_scene_for_trial(is_trial)
                if is_trial is not None
                else tracks_tbl.c.scene.in_(_RUNNING_TRACK_SCENES)
            )
            conds = [
                tracks_tbl.c.institute_id == institute_id,
                tracks_tbl.c.patient_id == patient_id,
                tracks_tbl.c.visit_id == visit_id,
                scene_cond,
            ]
            if source_id:
                conds.append(tracks_tbl.c.source_id == source_id)
            rows = (
                session.execute(
                    select(tracks_tbl)
                    .where(and_(*conds))
                    .order_by(tracks_tbl.c.rule_id, tracks_tbl.c.issue_object_key)
                )
                .mappings()
                .all()
            )
            return [project_issue_track(dict(r)) for r in rows]

    def list_tracks_for_scope(
        self,
        *,
        source_id: Optional[str] = None,
        institute_id: Optional[str] = None,
        department: Optional[str] = None,
        doctor: Optional[str] = None,
        visit_ids: Optional[Sequence[str]] = None,
        is_trial: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        with self._sessions() as session:
            if not is_running_qc_tracking_ready(session):
                return []
            _, tracks_tbl = self._tables(session)
            scene_cond = (
                tracks_tbl.c.scene == _track_scene_for_trial(is_trial)
                if is_trial is not None
                else tracks_tbl.c.scene.in_(_RUNNING_TRACK_SCENES)
            )
            conds = [scene_cond]
            if source_id:
                conds.append(tracks_tbl.c.source_id == source_id)
            if institute_id:
                conds.append(tracks_tbl.c.institute_id == institute_id)
            if department:
                conds.append(tracks_tbl.c.department == department)
            if doctor:
                conds.append(tracks_tbl.c.attending_doctor == doctor)
            if visit_ids is not None:
                clean_vids = [_safe_str(v) for v in visit_ids if _safe_str(v)]
                if not clean_vids:
                    return []
                conds.append(tracks_tbl.c.visit_id.in_(clean_vids))
            rows = (
                session.execute(select(tracks_tbl).where(and_(*conds)))
                .mappings()
                .all()
            )
            return [project_issue_track(dict(r)) for r in rows]


def _append_history_entry(
    history: list[dict[str, Any]], entry: dict[str, Any]
) -> list[dict[str, Any]]:
    result = [dict(h) for h in history if isinstance(h, Mapping)]
    replaced = False
    for idx, existing in enumerate(result):
        if (
            existing.get("qc_date") == entry.get("qc_date")
            and existing.get("run_id") == entry.get("run_id")
        ):
            result[idx] = entry
            replaced = True
            break
    if not replaced:
        result.append(entry)

    def _entry_sort_key(h: Mapping[str, Any]) -> tuple[float, str]:
        dt = _parse_comparable_instant(h.get("checked_at"))
        if dt is None and _safe_str(h.get("qc_date")):
            dt = _parse_comparable_instant(f"{_safe_str(h.get('qc_date'))[:10]}T00:00:00+08:00")
        ts = dt.timestamp() if dt is not None else float("-inf")
        return (ts, _safe_str(h.get("qc_date")))

    result.sort(key=_entry_sort_key)
    return result[-90:]


def summarize_tracks_counts(
    tracks: Sequence[Mapping[str, Any]], *, abnormal_count: int = 0
) -> dict[str, int]:
    new_count = sum(1 for t in tracks if t.get("track_status") == "new")
    persisting_count = sum(1 for t in tracks if t.get("track_status") == "persisting")
    rectified_count = sum(1 for t in tracks if t.get("track_status") == "rectified")
    unverifiable_count = sum(1 for t in tracks if t.get("track_status") == "unverifiable")
    return {
        "current_open": new_count + persisting_count,
        "new_count": new_count,
        "persisting_count": persisting_count,
        "rectified_count": rectified_count,
        "unverifiable_count": unverifiable_count,
        "new_issues": new_count,
        "persisting_issues": persisting_count,
        "rectified_issues": rectified_count,
        "unverifiable_issues": unverifiable_count,
        "abnormal_count": int(abnormal_count),
    }


def compute_non_cumulative_deduction_summary(
    tracks: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """统计跨日唯一缺陷扣分次数：同一 issue_object_key 跨日持续存在仅计一次扣分，绝不重复累计。"""
    unique_defect_ids = {
        str(t.get("id"))
        for t in tracks
        if t.get("track_status") in {"new", "persisting", "unverifiable", "rectified"}
        and (t.get("deduction_counted_once", True) is True)
    }
    active_open_ids = {
        str(t.get("id"))
        for t in tracks
        if t.get("track_status") in {"new", "persisting"}
    }
    return {
        "unique_defect_count": len(unique_defect_ids),
        "active_open_defect_count": len(active_open_ids),
        "deduction_events": len(unique_defect_ids),
        "non_cumulative_enforced": True,
    }


def project_issue_track(row: Mapping[str, Any]) -> dict[str, Any]:
    seen_dates = _safe_json_loads(row.get("seen_dates_json"), [])
    history = _safe_json_loads(row.get("history_json"), [])
    evidence = _safe_json_loads(row.get("evidence_json"), {})
    track_id = _safe_str(row.get("id"))
    track_status = _safe_str(row.get("track_status"))
    last_eval_status = _safe_str(row.get("last_eval_status"))
    last_reason_code = _safe_str(row.get("last_reason_code"))
    summary_text = _safe_str(row.get("summary_text"))
    source_document = _safe_str(
        evidence.get("source_document") if isinstance(evidence, Mapping) else ""
    )
    return {
        "id": track_id,
        "track_id": track_id,
        "source_id": _safe_str(row.get("source_id")),
        "institute_id": _safe_str(row.get("institute_id")),
        "patient_id": _safe_str(row.get("patient_id")),
        "visit_id": _safe_str(row.get("visit_id")),
        "scene": _safe_str(row.get("scene"), default="running"),
        "rule_set_key": _safe_str(row.get("rule_set_key")),
        "rule_id": _safe_str(row.get("rule_id")),
        "rule_name": _safe_str(row.get("rule_name")),
        "issue_object_key": _safe_str(row.get("issue_object_key")),
        "track_status": track_status,
        "status": track_status,
        "last_eval_status": last_eval_status,
        "latest_result_status": last_eval_status,
        "last_business_code": _safe_str(row.get("last_business_code")),
        "last_reason_code": last_reason_code,
        "unverifiable_reason": last_reason_code if track_status == "unverifiable" else None,
        "source_document": source_document or None,
        "is_trial": bool(row.get("is_trial")),
        "is_timeliness_rule": bool(row.get("is_timeliness_rule")),
        "historical_timeliness_defect": bool(row.get("historical_timeliness_defect")),
        "missing_doc_resolved": bool(row.get("missing_doc_resolved")),
        "deduction_counted_once": bool(row.get("deduction_counted_once", True)),
        "consecutive_days": int(row.get("consecutive_days") or 1),
        "seen_dates": seen_dates,
        "first_seen_date": _safe_str(row.get("first_seen_date")),
        "first_seen_at": _safe_str(row.get("first_seen_at")),
        "last_checked_date": _safe_str(row.get("last_checked_date")),
        "last_checked_at": _safe_str(row.get("last_checked_at")),
        "rectified_at": _safe_str(row.get("rectified_at")) or None,
        "latest_run_id": _safe_str(row.get("latest_run_id")) or None,
        "latest_job_id": _safe_str(row.get("latest_job_id")) or None,
        "latest_envelope_id": _safe_str(row.get("latest_envelope_id")) or None,
        "department": _safe_str(row.get("department")),
        "attending_doctor": _safe_str(row.get("attending_doctor")),
        "summary_text": summary_text,
        "issue_summary": summary_text,
        "evidence": evidence,
        "history": history,
    }


def project_daily_run(row: Mapping[str, Any]) -> dict[str, Any]:
    def _iso(val: Any) -> Optional[str]:
        if isinstance(val, datetime):
            dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
            return dt.isoformat()
        return _safe_str(val) or None

    return {
        "id": _safe_str(row.get("id")),
        "run_key": _safe_str(row.get("run_key")),
        "source_id": _safe_str(row.get("source_id")),
        "institute_id": _safe_str(row.get("institute_id")),
        "qc_date": _safe_str(row.get("qc_date")),
        "evaluation_cutoff": _safe_str(row.get("evaluation_cutoff")),
        "data_cutoff_time": _safe_str(row.get("data_cutoff_time")) or None,
        "trigger_mode": _safe_str(row.get("trigger_mode"), default="scheduled"),
        "schedule_plan_id": _safe_str(row.get("schedule_plan_id")) or None,
        "batch_job_id": _safe_str(row.get("batch_job_id")) or None,
        "task_status": _safe_str(row.get("task_status"), default="completed"),
        "is_trial": bool(row.get("is_trial")),
        "rule_set_key": _safe_str(row.get("rule_set_key")),
        "rule_set_version": _safe_str(row.get("rule_set_version")),
        "enrolled_cases": int(row.get("enrolled_cases") or 0),
        "confirmed_issue_cases": int(row.get("confirmed_issue_cases") or 0),
        "new_issues": int(row.get("new_issues") or 0),
        "persisting_issues": int(row.get("persisting_issues") or 0),
        "rectified_issues": int(row.get("rectified_issues") or 0),
        "unverifiable_issues": int(row.get("unverifiable_issues") or 0),
        "uncompleted_or_abnormal": int(row.get("uncompleted_or_abnormal") or 0),
        "data_warnings": _safe_json_loads(row.get("data_warnings_json"), []),
        "summary": _safe_json_loads(row.get("summary_json"), {}),
        "created_by": _safe_str(row.get("created_by")) or None,
        "started_at": _iso(row.get("started_at")),
        "finished_at": _iso(row.get("finished_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def default_tracking_service() -> RunningQCTrackingService:
    from ..database.connection import SessionLocal

    if SessionLocal is None:
        raise RuntimeError("running_qc_tracking_storage_unavailable")
    return RunningQCTrackingService(SessionLocal)
