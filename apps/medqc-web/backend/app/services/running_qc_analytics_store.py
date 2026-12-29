"""运行病历质控每日统计冻结快照存储层（病例级与问题级不可变快照）。

设计原则：
1. 每次每日正式批次或手动补充复查落账后，将当日冻结名单、病例当时科室/主管医生归属
   （含 department_verified / doctor_verified）、规则七态分布与问题状态写入不可变快照；
2. 历史统计只读取对应 qc_date 与正式批次的冻结快照，严禁被后续转科、改主管医生或
   最新病历内容反向覆盖；
3. 完全兼容 PostgreSQL (qc schema) 与隔离 SQLite；未落快照表的历史 run 可按
   running_qc_daily_runs.summary_json 与 running_qc_issue_tracks.history_json 确定性投影。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
from typing import Any, Callable, Mapping, Optional, Sequence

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
    delete,
    select,
)
from sqlalchemy.orm import Session

from .running_qc_tracking import schema_for_bind


RUNNING_QC_DAILY_CASE_SNAPSHOTS_TABLE = "running_qc_daily_case_snapshots"
RUNNING_QC_DAILY_ISSUE_SNAPSHOTS_TABLE = "running_qc_daily_issue_snapshots"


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


def compute_age_days(first_seen_date: str, qc_date: str) -> int:
    try:
        d1 = date.fromisoformat(str(first_seen_date)[:10])
        d2 = date.fromisoformat(str(qc_date)[:10])
        return max(0, (d2 - d1).days)
    except ValueError:
        return 0


def classify_aging_bucket(age_days: int) -> str:
    """按首次发现日期划分整改时长分桶：1天以内 / 2至3天 / 4至7天 / 超过7天。"""
    days = max(0, int(age_days))
    if days <= 1:
        return "within_1d"
    if days <= 3:
        return "days_2_3"
    if days <= 7:
        return "days_4_7"
    return "over_7d"


def build_running_qc_analytics_snapshot_tables(
    metadata: Optional[MetaData] = None, *, schema: Optional[str] = None
) -> tuple[MetaData, Table, Table]:
    md = metadata if metadata is not None else MetaData()
    case_snaps = Table(
        RUNNING_QC_DAILY_CASE_SNAPSHOTS_TABLE,
        md,
        Column("id", String(64), primary_key=True),
        Column("run_id", String(64), nullable=False),
        Column("source_id", String(64), nullable=False),
        Column("institute_id", String(128), nullable=False),
        Column("qc_date", String(10), nullable=False),
        Column("evaluation_cutoff", String(32), nullable=False),
        Column("data_cutoff_time", String(32), nullable=True),
        Column("batch_role", String(24), nullable=False, default="official"),
        Column("is_official_batch", Boolean, nullable=False, default=True),
        Column("supersedes_run_id", String(64), nullable=True),
        Column("patient_id", String(128), nullable=False),
        Column("visit_id", String(128), nullable=False),
        Column("patient_name", String(128), nullable=False, default=""),
        Column("inpat_no", String(128), nullable=False, default=""),
        Column("bed_no", String(64), nullable=True),
        Column("bed_reliable", Boolean, nullable=False, default=False),
        Column("roster_status", String(24), nullable=False, default="VERIFIED"),
        Column("verified_inpatient", Boolean, nullable=False, default=True),
        Column("is_trial", Boolean, nullable=False, default=False),
        Column("should_qc", Boolean, nullable=False, default=True),
        Column("qc_execution_status", String(24), nullable=False, default="completed"),
        Column("department", String(128), nullable=False, default=""),
        Column("department_verified", Boolean, nullable=False, default=True),
        Column("attending_doctor", String(128), nullable=False, default=""),
        Column("doctor_verified", Boolean, nullable=False, default=True),
        Column("admission_date", String(10), nullable=True),
        Column("los_days", Integer, nullable=True),
        Column("applicable_rule_count", Integer, nullable=False, default=0),
        Column("evaluated_rule_count", Integer, nullable=False, default=0),
        Column("compliant_rule_count", Integer, nullable=False, default=0),
        Column("confirmed_issue_rule_count", Integer, nullable=False, default=0),
        Column("not_applicable_rule_count", Integer, nullable=False, default=0),
        Column("data_gap_rule_count", Integer, nullable=False, default=0),
        Column("manual_review_rule_count", Integer, nullable=False, default=0),
        Column("not_due_rule_count", Integer, nullable=False, default=0),
        Column("technical_error_rule_count", Integer, nullable=False, default=0),
        Column("not_executed_rule_count", Integer, nullable=False, default=0),
        Column("confirmed_issue_count", Integer, nullable=False, default=0),
        Column("new_issue_count", Integer, nullable=False, default=0),
        Column("persisting_issue_count", Integer, nullable=False, default=0),
        Column("rectified_issue_count", Integer, nullable=False, default=0),
        Column("unverifiable_issue_count", Integer, nullable=False, default=0),
        Column("abnormal_reason", String(256), nullable=False, default=""),
        Column("rule_outcomes_json", Text, nullable=False, default="[]"),
        Column("created_at", DateTime, nullable=False),
        UniqueConstraint(
            "run_id",
            "institute_id",
            "patient_id",
            "visit_id",
            name="uq_running_qc_daily_case_snap",
        ),
        Index(
            "ix_running_qc_case_snaps_scope_date",
            "source_id",
            "institute_id",
            "qc_date",
            "is_trial",
        ),
        Index("ix_running_qc_case_snaps_run", "run_id"),
        schema=schema,
    )

    issue_snaps = Table(
        RUNNING_QC_DAILY_ISSUE_SNAPSHOTS_TABLE,
        md,
        Column("id", String(64), primary_key=True),
        Column("run_id", String(64), nullable=False),
        Column("track_id", String(64), nullable=False),
        Column("source_id", String(64), nullable=False),
        Column("institute_id", String(128), nullable=False),
        Column("qc_date", String(10), nullable=False),
        Column("evaluation_cutoff", String(32), nullable=False),
        Column("is_official_batch", Boolean, nullable=False, default=True),
        Column("patient_id", String(128), nullable=False),
        Column("visit_id", String(128), nullable=False),
        Column("patient_name", String(128), nullable=False, default=""),
        Column("inpat_no", String(128), nullable=False, default=""),
        Column("bed_no", String(64), nullable=True),
        Column("department", String(128), nullable=False, default=""),
        Column("department_verified", Boolean, nullable=False, default=True),
        Column("attending_doctor", String(128), nullable=False, default=""),
        Column("doctor_verified", Boolean, nullable=False, default=True),
        Column("roster_status", String(24), nullable=False, default="VERIFIED"),
        Column("is_trial", Boolean, nullable=False, default=False),
        Column("rule_id", String(64), nullable=False),
        Column("rule_name", String(256), nullable=False, default=""),
        Column("source_document", String(128), nullable=False, default=""),
        Column("issue_object_key", String(256), nullable=False, default="case_singleton"),
        Column("issue_state", String(24), nullable=False),
        Column("previous_state", String(24), nullable=False, default=""),
        Column("business_status_code", String(16), nullable=False, default="S02"),
        Column("eval_status", String(32), nullable=False, default="non_compliant"),
        Column("reason_code", String(128), nullable=False, default=""),
        Column("is_reviewable", Boolean, nullable=False, default=False),
        Column("unverifiable_cause", String(48), nullable=False, default=""),
        Column("first_seen_date", String(10), nullable=False),
        Column("first_seen_at", String(32), nullable=False, default=""),
        Column("rectified_at", String(32), nullable=True),
        Column("age_days", Integer, nullable=False, default=0),
        Column("consecutive_days", Integer, nullable=False, default=1),
        Column("historical_timeliness_defect", Boolean, nullable=False, default=False),
        Column("missing_doc_resolved", Boolean, nullable=False, default=False),
        Column("summary_text", Text, nullable=False, default=""),
        Column("evidence_excerpt", Text, nullable=False, default=""),
        Column("remediation_suggestion", Text, nullable=False, default=""),
        Column("created_at", DateTime, nullable=False),
        UniqueConstraint("run_id", "track_id", name="uq_running_qc_daily_issue_snap"),
        Index(
            "ix_running_qc_issue_snaps_scope_date",
            "source_id",
            "institute_id",
            "qc_date",
            "is_trial",
            "issue_state",
        ),
        Index("ix_running_qc_issue_snaps_run", "run_id"),
        schema=schema,
    )
    return md, case_snaps, issue_snaps


def create_running_qc_analytics_snapshot_tables(bind: Any) -> tuple[Table, Table]:
    schema = schema_for_bind(bind)
    md, case_snaps, issue_snaps = build_running_qc_analytics_snapshot_tables(schema=schema)
    md.create_all(bind=bind, checkfirst=True)
    return case_snaps, issue_snaps


def is_running_qc_analytics_snapshots_ready(session: Session) -> bool:
    conn = session.connection() if hasattr(session, "connection") else session.get_bind()
    if conn is None:
        return False
    schema = schema_for_bind(conn)
    insp = sa.inspect(conn)
    return bool(
        insp.has_table(RUNNING_QC_DAILY_CASE_SNAPSHOTS_TABLE, schema=schema)
        and insp.has_table(RUNNING_QC_DAILY_ISSUE_SNAPSHOTS_TABLE, schema=schema)
    )


def _snapshot_row_id(*parts: str) -> str:
    raw = "\x1f".join(str(p or "") for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


class RunningQCAnalyticsSnapshotStore:
    """每日冻结快照读写服务，保证历史统计可追溯且不随后续转科/变更漂移。"""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        schema: Optional[str] = None,
    ):
        self._sessions = session_factory
        self._explicit_schema = schema

    def _tables(self, session: Session) -> tuple[Table, Table]:
        schema = self._explicit_schema
        if schema is None:
            bind = session.connection() if hasattr(session, "connection") else session.get_bind()
            schema = schema_for_bind(bind)
        _, case_snaps, issue_snaps = build_running_qc_analytics_snapshot_tables(schema=schema)
        return case_snaps, issue_snaps

    def save_run_snapshots(
        self,
        *,
        run_id: str,
        source_id: str,
        institute_id: str,
        qc_date: str,
        evaluation_cutoff: str,
        data_cutoff_time: Optional[str] = None,
        batch_role: str = "official",
        is_official_batch: bool = True,
        supersedes_run_id: Optional[str] = None,
        case_snapshots: Sequence[Mapping[str, Any]],
        issue_snapshots: Sequence[Mapping[str, Any]],
        session: Optional[Session] = None,
    ) -> dict[str, int]:
        """按 run_id 幂等写入当日冻结病例快照与问题快照。"""
        owns_session = session is None
        active_session = session if session is not None else self._sessions()
        try:
            case_tbl, issue_tbl = self._tables(active_session)
            now = _utc_naive_now()

            active_session.execute(delete(case_tbl).where(case_tbl.c.run_id == run_id))
            active_session.execute(delete(issue_tbl).where(issue_tbl.c.run_id == run_id))

            case_rows: list[dict[str, Any]] = []
            seen_cases: set[tuple[str, str, str]] = set()
            for raw in case_snapshots:
                iid = _safe_str(raw.get("institute_id"), default=institute_id, max_len=128)
                pid = _safe_str(raw.get("patient_id"), max_len=128)
                vid = _safe_str(raw.get("visit_id"), max_len=128)
                if not (iid and pid and vid) or (iid, pid, vid) in seen_cases:
                    continue
                seen_cases.add((iid, pid, vid))

                dept = _safe_str(raw.get("department"), max_len=128)
                dept_verified = (
                    bool(raw["department_verified"])
                    if "department_verified" in raw
                    else (
                        bool(dept)
                        and _safe_str(raw.get("department_confidence"), default="high").lower()
                        not in {"unknown", "unverified", "low"}
                    )
                )
                doc = _safe_str(raw.get("attending_doctor"), max_len=128)
                doc_verified = (
                    bool(raw["doctor_verified"])
                    if "doctor_verified" in raw
                    else (
                        bool(doc)
                        and _safe_str(raw.get("doctor_confidence"), default="high").lower()
                        not in {"unknown", "unverified", "low"}
                    )
                )
                roster_status = _safe_str(raw.get("roster_status"), default="VERIFIED").upper()
                verified_inpatient = (
                    bool(raw["verified_inpatient"])
                    if "verified_inpatient" in raw
                    else roster_status == "VERIFIED"
                )
                is_trial = (
                    bool(raw["is_trial"]) if "is_trial" in raw else (not verified_inpatient)
                )
                bed_reliable = bool(raw.get("bed_reliable"))
                bed_no = _safe_str(raw.get("bed_no"), max_len=64) if bed_reliable else None
                rule_outcomes = list(raw.get("rule_outcomes") or [])
                case_rows.append(
                    {
                        "id": _snapshot_row_id("case", run_id, iid, pid, vid),
                        "run_id": run_id,
                        "source_id": _safe_str(raw.get("source_id"), default=source_id, max_len=64),
                        "institute_id": iid,
                        "qc_date": _safe_str(qc_date, max_len=10),
                        "evaluation_cutoff": _safe_str(
                            raw.get("evaluation_cutoff"), default=evaluation_cutoff, max_len=32
                        ),
                        "data_cutoff_time": _safe_str(
                            raw.get("data_cutoff_time"),
                            default=data_cutoff_time or "",
                            max_len=32,
                        )
                        or None,
                        "batch_role": _safe_str(batch_role, default="official", max_len=24),
                        "is_official_batch": bool(is_official_batch),
                        "supersedes_run_id": _safe_str(supersedes_run_id, max_len=64) or None,
                        "patient_id": pid,
                        "visit_id": vid,
                        "patient_name": _safe_str(raw.get("patient_name"), max_len=128),
                        "inpat_no": _safe_str(raw.get("inpat_no"), default=vid, max_len=128),
                        "bed_no": bed_no,
                        "bed_reliable": bed_reliable,
                        "roster_status": roster_status,
                        "verified_inpatient": verified_inpatient,
                        "is_trial": is_trial,
                        "should_qc": bool(raw.get("should_qc", roster_status not in {"OUT", "CONFLICT", "LEAVING"})),
                        "qc_execution_status": _safe_str(
                            raw.get("qc_execution_status") or raw.get("qc_status"),
                            default="completed",
                            max_len=24,
                        ),
                        "department": dept,
                        "department_verified": dept_verified,
                        "attending_doctor": doc,
                        "doctor_verified": doc_verified,
                        "admission_date": _safe_str(raw.get("admission_date"), max_len=10) or None,
                        "los_days": int(raw["los_days"]) if raw.get("los_days") is not None else None,
                        "applicable_rule_count": int(raw.get("applicable_rule_count") or 0),
                        "evaluated_rule_count": int(raw.get("evaluated_rule_count") or 0),
                        "compliant_rule_count": int(raw.get("compliant_rule_count") or 0),
                        "confirmed_issue_rule_count": int(raw.get("confirmed_issue_rule_count") or 0),
                        "not_applicable_rule_count": int(raw.get("not_applicable_rule_count") or 0),
                        "data_gap_rule_count": int(raw.get("data_gap_rule_count") or 0),
                        "manual_review_rule_count": int(raw.get("manual_review_rule_count") or 0),
                        "not_due_rule_count": int(raw.get("not_due_rule_count") or 0),
                        "technical_error_rule_count": int(raw.get("technical_error_rule_count") or 0),
                        "not_executed_rule_count": int(raw.get("not_executed_rule_count") or 0),
                        "confirmed_issue_count": int(
                            raw.get("confirmed_issue_count", raw.get("current_issue_count", 0)) or 0
                        ),
                        "new_issue_count": int(raw.get("new_issue_count") or 0),
                        "persisting_issue_count": int(raw.get("persisting_issue_count") or 0),
                        "rectified_issue_count": int(raw.get("rectified_issue_count") or 0),
                        "unverifiable_issue_count": int(raw.get("unverifiable_issue_count") or 0),
                        "abnormal_reason": _safe_str(raw.get("abnormal_reason"), max_len=256),
                        "rule_outcomes_json": _safe_json_dumps(rule_outcomes),
                        "created_at": now,
                    }
                )
            if case_rows:
                active_session.execute(case_tbl.insert(), case_rows)

            issue_rows: list[dict[str, Any]] = []
            seen_tracks: set[str] = set()
            for raw in issue_snapshots:
                iid = _safe_str(raw.get("institute_id"), default=institute_id, max_len=128)
                pid = _safe_str(raw.get("patient_id"), max_len=128)
                vid = _safe_str(raw.get("visit_id"), max_len=128)
                rule_id = _safe_str(raw.get("rule_id"), max_len=64).upper()
                obj_key = _safe_str(raw.get("issue_object_key"), default="case_singleton", max_len=256)
                track_id = _safe_str(raw.get("track_id"), max_len=64) or _snapshot_row_id(
                    "track", source_id, iid, pid, vid, rule_id, obj_key
                )
                if not (iid and pid and vid and rule_id) or track_id in seen_tracks:
                    continue
                seen_tracks.add(track_id)

                dept = _safe_str(raw.get("department"), max_len=128)
                dept_verified = (
                    bool(raw["department_verified"])
                    if "department_verified" in raw
                    else bool(dept)
                )
                doc = _safe_str(raw.get("attending_doctor"), max_len=128)
                doc_verified = (
                    bool(raw["doctor_verified"])
                    if "doctor_verified" in raw
                    else bool(doc)
                )
                issue_state = _safe_str(raw.get("issue_state"), default="new", max_len=24).lower()
                bcode = _safe_str(
                    raw.get("business_status_code"),
                    default="S01"
                    if issue_state == "rectified"
                    else ("S04" if issue_state == "unverifiable" else "S02"),
                    max_len=16,
                ).upper()
                first_seen = _safe_str(raw.get("first_seen_date"), default=qc_date, max_len=10)
                age_days = (
                    int(raw["age_days"])
                    if raw.get("age_days") is not None
                    else compute_age_days(first_seen, qc_date)
                )
                is_reviewable = (
                    bool(raw["is_reviewable"])
                    if "is_reviewable" in raw
                    else issue_state in {"persisting", "rectified"}
                )
                issue_rows.append(
                    {
                        "id": _snapshot_row_id("issue", run_id, track_id),
                        "run_id": run_id,
                        "track_id": track_id,
                        "source_id": _safe_str(raw.get("source_id"), default=source_id, max_len=64),
                        "institute_id": iid,
                        "qc_date": _safe_str(qc_date, max_len=10),
                        "evaluation_cutoff": _safe_str(
                            raw.get("evaluation_cutoff"), default=evaluation_cutoff, max_len=32
                        ),
                        "is_official_batch": bool(is_official_batch),
                        "patient_id": pid,
                        "visit_id": vid,
                        "patient_name": _safe_str(raw.get("patient_name"), max_len=128),
                        "inpat_no": _safe_str(raw.get("inpat_no"), default=vid, max_len=128),
                        "bed_no": _safe_str(raw.get("bed_no"), max_len=64) or None,
                        "department": dept,
                        "department_verified": dept_verified,
                        "attending_doctor": doc,
                        "doctor_verified": doc_verified,
                        "roster_status": _safe_str(raw.get("roster_status"), default="VERIFIED").upper(),
                        "is_trial": bool(raw.get("is_trial", False)),
                        "rule_id": rule_id,
                        "rule_name": _safe_str(raw.get("rule_name"), max_len=256),
                        "source_document": _safe_str(raw.get("source_document"), max_len=128),
                        "issue_object_key": obj_key,
                        "issue_state": issue_state,
                        "previous_state": _safe_str(raw.get("previous_state"), max_len=24),
                        "business_status_code": bcode,
                        "eval_status": _safe_str(
                            raw.get("eval_status"),
                            default="compliant" if issue_state == "rectified" else "non_compliant",
                            max_len=32,
                        ),
                        "reason_code": _safe_str(raw.get("reason_code"), max_len=128),
                        "is_reviewable": is_reviewable,
                        "unverifiable_cause": _safe_str(raw.get("unverifiable_cause"), max_len=48),
                        "first_seen_date": first_seen,
                        "first_seen_at": _safe_str(raw.get("first_seen_at"), default=evaluation_cutoff, max_len=32),
                        "rectified_at": _safe_str(raw.get("rectified_at"), max_len=32) or None,
                        "age_days": max(0, age_days),
                        "consecutive_days": max(1, int(raw.get("consecutive_days") or 1)),
                        "historical_timeliness_defect": bool(raw.get("historical_timeliness_defect", False)),
                        "missing_doc_resolved": bool(raw.get("missing_doc_resolved", False)),
                        "summary_text": _safe_str(raw.get("summary_text"), max_len=1000),
                        "evidence_excerpt": _safe_str(raw.get("evidence_excerpt"), max_len=1000),
                        "remediation_suggestion": _safe_str(raw.get("remediation_suggestion"), max_len=1000),
                        "created_at": now,
                    }
                )
            if issue_rows:
                active_session.execute(issue_tbl.insert(), issue_rows)

            if owns_session:
                active_session.commit()
            return {"case_count": len(case_rows), "issue_count": len(issue_rows)}
        except Exception:
            if owns_session:
                active_session.rollback()
            raise
        finally:
            if owns_session:
                active_session.close()

    def list_case_snapshots(
        self,
        *,
        run_ids: Sequence[str],
        source_id: Optional[str] = None,
        institute_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clean_runs = [str(r).strip() for r in run_ids if str(r).strip()]
        if not clean_runs:
            return []
        with self._sessions() as session:
            if not is_running_qc_analytics_snapshots_ready(session):
                return []
            case_tbl, _ = self._tables(session)
            conds = [case_tbl.c.run_id.in_(clean_runs)]
            if source_id:
                conds.append(case_tbl.c.source_id == source_id)
            if institute_id:
                conds.append(case_tbl.c.institute_id == institute_id)
            rows = (
                session.execute(select(case_tbl).where(and_(*conds)))
                .mappings()
                .all()
            )
            return [project_case_snapshot(dict(r)) for r in rows]

    def list_issue_snapshots(
        self,
        *,
        run_ids: Sequence[str],
        source_id: Optional[str] = None,
        institute_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clean_runs = [str(r).strip() for r in run_ids if str(r).strip()]
        if not clean_runs:
            return []
        with self._sessions() as session:
            if not is_running_qc_analytics_snapshots_ready(session):
                return []
            _, issue_tbl = self._tables(session)
            conds = [issue_tbl.c.run_id.in_(clean_runs)]
            if source_id:
                conds.append(issue_tbl.c.source_id == source_id)
            if institute_id:
                conds.append(issue_tbl.c.institute_id == institute_id)
            rows = (
                session.execute(select(issue_tbl).where(and_(*conds)))
                .mappings()
                .all()
            )
            return [project_issue_snapshot(dict(r)) for r in rows]


def project_case_snapshot(row: Mapping[str, Any]) -> dict[str, Any]:
    outcomes = _safe_json_loads(row.get("rule_outcomes_json"), [])
    return {
        "id": _safe_str(row.get("id")),
        "run_id": _safe_str(row.get("run_id")),
        "source_id": _safe_str(row.get("source_id")),
        "institute_id": _safe_str(row.get("institute_id")),
        "qc_date": _safe_str(row.get("qc_date")),
        "evaluation_cutoff": _safe_str(row.get("evaluation_cutoff")),
        "data_cutoff_time": _safe_str(row.get("data_cutoff_time")) or None,
        "batch_role": _safe_str(row.get("batch_role"), default="official"),
        "is_official_batch": bool(row.get("is_official_batch", True)),
        "supersedes_run_id": _safe_str(row.get("supersedes_run_id")) or None,
        "patient_id": _safe_str(row.get("patient_id")),
        "visit_id": _safe_str(row.get("visit_id")),
        "patient_name": _safe_str(row.get("patient_name")),
        "inpat_no": _safe_str(row.get("inpat_no")),
        "bed_no": _safe_str(row.get("bed_no")) or None,
        "bed_reliable": bool(row.get("bed_reliable", False)),
        "roster_status": _safe_str(row.get("roster_status"), default="VERIFIED"),
        "verified_inpatient": bool(row.get("verified_inpatient", True)),
        "is_trial": bool(row.get("is_trial", False)),
        "should_qc": bool(row.get("should_qc", True)),
        "qc_execution_status": _safe_str(row.get("qc_execution_status"), default="completed"),
        "department": _safe_str(row.get("department")),
        "department_verified": bool(row.get("department_verified", False)),
        "attending_doctor": _safe_str(row.get("attending_doctor")),
        "doctor_verified": bool(row.get("doctor_verified", False)),
        "admission_date": _safe_str(row.get("admission_date")) or None,
        "los_days": int(row["los_days"]) if row.get("los_days") is not None else None,
        "applicable_rule_count": int(row.get("applicable_rule_count") or 0),
        "evaluated_rule_count": int(row.get("evaluated_rule_count") or 0),
        "compliant_rule_count": int(row.get("compliant_rule_count") or 0),
        "confirmed_issue_rule_count": int(row.get("confirmed_issue_rule_count") or 0),
        "not_applicable_rule_count": int(row.get("not_applicable_rule_count") or 0),
        "data_gap_rule_count": int(row.get("data_gap_rule_count") or 0),
        "manual_review_rule_count": int(row.get("manual_review_rule_count") or 0),
        "not_due_rule_count": int(row.get("not_due_rule_count") or 0),
        "technical_error_rule_count": int(row.get("technical_error_rule_count") or 0),
        "not_executed_rule_count": int(row.get("not_executed_rule_count") or 0),
        "confirmed_issue_count": int(row.get("confirmed_issue_count") or 0),
        "new_issue_count": int(row.get("new_issue_count") or 0),
        "persisting_issue_count": int(row.get("persisting_issue_count") or 0),
        "rectified_issue_count": int(row.get("rectified_issue_count") or 0),
        "unverifiable_issue_count": int(row.get("unverifiable_issue_count") or 0),
        "abnormal_reason": _safe_str(row.get("abnormal_reason")),
        "rule_outcomes": outcomes if isinstance(outcomes, list) else [],
    }


def project_issue_snapshot(row: Mapping[str, Any]) -> dict[str, Any]:
    age_days = max(0, int(row.get("age_days") or 0))
    return {
        "id": _safe_str(row.get("id")),
        "run_id": _safe_str(row.get("run_id")),
        "track_id": _safe_str(row.get("track_id")),
        "source_id": _safe_str(row.get("source_id")),
        "institute_id": _safe_str(row.get("institute_id")),
        "qc_date": _safe_str(row.get("qc_date")),
        "evaluation_cutoff": _safe_str(row.get("evaluation_cutoff")),
        "is_official_batch": bool(row.get("is_official_batch", True)),
        "patient_id": _safe_str(row.get("patient_id")),
        "visit_id": _safe_str(row.get("visit_id")),
        "patient_name": _safe_str(row.get("patient_name")),
        "inpat_no": _safe_str(row.get("inpat_no")),
        "bed_no": _safe_str(row.get("bed_no")) or None,
        "department": _safe_str(row.get("department")),
        "department_verified": bool(row.get("department_verified", False)),
        "attending_doctor": _safe_str(row.get("attending_doctor")),
        "doctor_verified": bool(row.get("doctor_verified", False)),
        "roster_status": _safe_str(row.get("roster_status"), default="VERIFIED"),
        "is_trial": bool(row.get("is_trial", False)),
        "rule_id": _safe_str(row.get("rule_id")).upper(),
        "rule_name": _safe_str(row.get("rule_name")),
        "source_document": _safe_str(row.get("source_document")),
        "issue_object_key": _safe_str(row.get("issue_object_key")),
        "issue_state": _safe_str(row.get("issue_state")).lower(),
        "previous_state": _safe_str(row.get("previous_state")).lower(),
        "business_status_code": _safe_str(row.get("business_status_code")).upper(),
        "eval_status": _safe_str(row.get("eval_status")).lower(),
        "reason_code": _safe_str(row.get("reason_code")),
        "is_reviewable": bool(row.get("is_reviewable", False)),
        "unverifiable_cause": _safe_str(row.get("unverifiable_cause")),
        "first_seen_date": _safe_str(row.get("first_seen_date")),
        "first_seen_at": _safe_str(row.get("first_seen_at")),
        "rectified_at": _safe_str(row.get("rectified_at")) or None,
        "age_days": age_days,
        "aging_bucket": classify_aging_bucket(age_days),
        "consecutive_days": max(1, int(row.get("consecutive_days") or 1)),
        "historical_timeliness_defect": bool(row.get("historical_timeliness_defect", False)),
        "missing_doc_resolved": bool(row.get("missing_doc_resolved", False)),
        "summary_text": _safe_str(row.get("summary_text")),
        "evidence_excerpt": _safe_str(row.get("evidence_excerpt")),
        "remediation_suggestion": _safe_str(row.get("remediation_suggestion")),
    }
