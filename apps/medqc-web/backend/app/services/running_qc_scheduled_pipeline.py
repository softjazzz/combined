"""运行病历质控全院分片调度与 070/071 统一幂等落账服务。

职责：
1. 冻结全院在院分母（按三坐标去重），将超 1,000 例的全院规模按受控分片上限切分，
   保留安全上限同时彻底消除全院批跑超 1,000 例被整批拒绝的问题（B6）；
2. 单批或多子片根任务在完成、部分失败、全失败或重试后，统一幂等写入：
   - 070 账本与跨日追踪表（``running_qc_daily_runs`` + ``running_qc_issue_tracks``）；
   - 071 冻结统计快照表（``running_qc_daily_case_snapshots`` + ``running_qc_daily_issue_snapshots``）；
   确保凌晨定时质控结果自动进入次日工作台、跨日整改追踪、每日统计看板与 8-Sheet 报表（B1）；
3. 严格保持正式在院（is_trial=False）与隔离试评（is_trial=True）分通道，不混入终末统计。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any, Callable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from .daily_qc.contracts import (
    DEFAULT_RUNNING_RULE_SET_KEY,
    RUNNING_BATCH_MAX_RECORDS,
    RUNNING_BATCH_SHARD_SIZE,
)
from .luxian_0609.customer_renderer import (
    RULE_SET_VERSION as LUXIAN_0609_RULE_SET_VERSION,
    ensure_seven_state_fields,
)
from .luxian_0609_rule_master import load_luxian_0609_rule_master
from .running_qc_analytics_store import (
    RunningQCAnalyticsSnapshotStore,
    is_running_qc_analytics_snapshots_ready,
)
from .running_qc_tracking import (
    CaseEvaluationContext,
    RunningQCTrackingService,
    is_running_qc_tracking_ready,
)

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _safe_str(value: Any, *, default: str = "") -> str:
    text = str(value).replace("\x00", "").strip() if value is not None else ""
    return text or default


def _tri_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        _safe_str(row.get("institute_id")),
        _safe_str(row.get("patient_id")),
        _safe_str(row.get("visit_id") or row.get("record_id")),
    )


def _rule_master_lookup() -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    try:
        for r in load_luxian_0609_rule_master():
            out[r.rule_id.upper()] = {
                "rule_name": r.qc_point,
                "source_document": r.source_document,
            }
    except Exception:
        pass
    return out


@dataclass(frozen=True)
class RunningHospitalShardPlan:
    """全院在院分母冻结与受控分片计划。"""

    shard_group_id: str
    total_frozen_cases: int
    eligible_cases: tuple[dict[str, Any], ...]
    blocked_cases: tuple[dict[str, Any], ...]
    shards: tuple[tuple[dict[str, Any], ...], ...]
    shard_size: int


def resolve_running_case_cohort(
    record: Mapping[str, Any],
) -> tuple[str, bool, bool]:
    """运行病历身份与正式/试评队列统一裁决（供定时准入、冻结分母、070/071 落账共用）。

    返回 ``(roster_status, verified_inpatient, is_trial)``。
    原则：无可信正式在院资格证明时，绝不默认归为正式在院（宁可归入隔离试评）。
    """
    raw_status = _safe_str(record.get("roster_status") or record.get("status")).upper()
    if raw_status in {"OUT", "CONFLICT", "LEAVING", "NEW", "POSSIBLE", "OBSERVATION_ONLY"}:
        return raw_status, False, True

    explicit_is_trial = record.get("is_trial") if isinstance(record.get("is_trial"), bool) else None
    explicit_verified = (
        record.get("verified_inpatient")
        if isinstance(record.get("verified_inpatient"), bool)
        else None
    )
    scene_reason = _safe_str(record.get("qc_scene_reason")).lower()
    scene_source = _safe_str(record.get("qc_scene_source")).lower()

    if (
        explicit_is_trial is True
        or explicit_verified is False
        or record.get("trial_only") is True
        or record.get("official_eligible") is False
        or record.get("time_eligible") is False
        or raw_status == "HIGH"
        or scene_reason == "trial_only"
        or (scene_source == "clinical_roster_v1" and explicit_verified is not True and raw_status != "VERIFIED")
    ):
        return (raw_status or "HIGH"), False, True

    if (
        explicit_verified is True
        or raw_status == "VERIFIED"
        or (scene_reason == "verified_inpatient_state" and explicit_is_trial is not True)
    ):
        return "VERIFIED", True, False

    # 无任何可信正式资格标记时，严格禁止静默升级为正式在院
    return (raw_status or "HIGH"), False, True


def _is_observation_only_blocked(meta: Mapping[str, Any]) -> bool:
    if bool(meta.get("observation_only")):
        return True
    code = _safe_str(meta.get("code"))
    if code in {
        "missing_admission_basis",
        "future_admission_after_cutoff",
        "future_verification_after_cutoff",
    } or code.startswith("roster_status_not_executable:"):
        return True
    return _safe_str(meta.get("roster_status")).upper() == "OBSERVATION_ONLY"


def plan_running_hospital_shards(
    records: Sequence[Mapping[str, Any]],
    *,
    shard_group_id: str,
    blocked_records: Sequence[Mapping[str, Any]] = (),
    shard_size: int = RUNNING_BATCH_SHARD_SIZE,
    max_records: int = RUNNING_BATCH_MAX_RECORDS,
    evaluation_cutoff: Optional[str] = None,
) -> RunningHospitalShardPlan:
    """冻结整院分母（先隔离未通过准入的病例，再按三坐标跨片去重并受控分片），避免 >1,000 例整批被拒。"""
    effective_shard_size = max(1, min(int(shard_size or RUNNING_BATCH_SHARD_SIZE), 1000))
    effective_max = max(1, min(int(max_records or RUNNING_BATCH_MAX_RECORDS), RUNNING_BATCH_MAX_RECORDS))

    # 先识别 blocked_records：
    # - 仅当阻断项尚未携带完整三键时，才按 selection_index 从原始 records 解析三键与索引（避免上游已切分后二次按旧下标误删有效病例）；
    # - 已带完整三键的阻断项严格按三键去重隔离，绝不按列表下标二次剔除。
    blocked_indices: set[int] = set()
    blocked_tris: set[tuple[str, str, str]] = set()
    dedup_blocked: list[dict[str, Any]] = []
    for raw in blocked_records:
        if not isinstance(raw, Mapping):
            continue
        merged = dict(raw)
        has_explicit_tri = all(_tri_key(merged))
        raw_idx = merged.get("selection_index")
        if (
            not has_explicit_tri
            and isinstance(raw_idx, int)
            and 0 <= raw_idx < len(records)
        ):
            cand = records[raw_idx]
            if isinstance(cand, Mapping):
                blocked_indices.add(raw_idx)
                rej_clean = {k: v for k, v in merged.items() if k != "selection_index"}
                merged = {
                    **dict(cand),
                    **rej_clean,
                    "original_selection_index": raw_idx,
                    "roster_status": _safe_str(
                        cand.get("roster_status")
                        or merged.get("roster_status")
                        or merged.get("discharge_state")
                        or merged.get("scene"),
                        default="CONFLICT",
                    ).upper(),
                }
        tri = _tri_key(merged)
        if all(tri):
            if tri in blocked_tris:
                continue
            blocked_tris.add(tri)
            dedup_blocked.append(merged)
        elif isinstance(raw_idx, int) and raw_idx in blocked_indices:
            dedup_blocked.append(merged)

    from .luxian_0609.clinical_material_policy import has_running_admission_basis

    dedup_eligible: list[dict[str, Any]] = []
    seen_eligible: set[tuple[str, str, str]] = set()
    for idx, raw in enumerate(records):
        if idx in blocked_indices or not isinstance(raw, Mapping):
            continue
        tri = _tri_key(raw)
        if not all(tri) or tri in blocked_tris or tri in seen_eligible:
            continue
        ok_basis, basis_reason = has_running_admission_basis(
            raw, evaluation_cutoff=evaluation_cutoff
        )
        if not ok_basis:
            blocked_tris.add(tri)
            dedup_blocked.append(
                {
                    **dict(raw),
                    "code": basis_reason or "missing_admission_basis",
                    "roster_status": "OBSERVATION_ONLY",
                    "observation_only": True,
                }
            )
            continue
        seen_eligible.add(tri)
        dedup_eligible.append(dict(raw))

    non_observation_blocked = sum(
        1 for b in dedup_blocked if not _is_observation_only_blocked(b)
    )
    total_frozen = len(dedup_eligible) + non_observation_blocked
    if total_frozen > effective_max:
        raise ValueError(
            f"全院运行质控冻结病例数 {total_frozen} 超过安全上限 {effective_max}"
        )

    shards: list[tuple[dict[str, Any], ...]] = []
    for offset in range(0, len(dedup_eligible), effective_shard_size):
        chunk = tuple(dedup_eligible[offset : offset + effective_shard_size])
        if chunk:
            shards.append(chunk)

    return RunningHospitalShardPlan(
        shard_group_id=_safe_str(shard_group_id),
        total_frozen_cases=total_frozen,
        eligible_cases=tuple(dedup_eligible),
        blocked_cases=tuple(dedup_blocked),
        shards=tuple(shards),
        shard_size=effective_shard_size,
    )


def _normalize_eval_item(item: Mapping[str, Any]) -> dict[str, Any]:
    merged = {**dict(item), **ensure_seven_state_fields(item)}
    rid = _safe_str(
        merged.get("rule_id")
        or merged.get("rule_code")
        or merged.get("customer_rule_id")
    ).upper()
    if rid:
        merged["rule_id"] = rid
    return merged


def _build_case_and_issue_snapshots_for_eval(
    *,
    case_meta: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    tracks: Sequence[Mapping[str, Any]],
    qc_date: str,
    evaluation_cutoff: str,
    qc_execution_status: str,
    abnormal_reason: str,
    rule_master: Mapping[str, Mapping[str, str]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    tri = _tri_key(case_meta)
    iid, pid, vid = tri
    roster_status, verified_inpatient, is_trial = resolve_running_case_cohort(case_meta)
    dept = _safe_str(case_meta.get("department"))
    dept_verified = (
        bool(case_meta["department_verified"])
        if "department_verified" in case_meta
        else (
            bool(dept)
            and _safe_str(case_meta.get("department_confidence"), default="high").lower()
            not in {"unknown", "unverified", "low"}
        )
    )
    doc = _safe_str(case_meta.get("attending_doctor") or case_meta.get("doctor"))
    doc_verified = (
        bool(case_meta["doctor_verified"])
        if "doctor_verified" in case_meta
        else (
            bool(doc)
            and _safe_str(case_meta.get("doctor_confidence"), default="high").lower()
            not in {"unknown", "unverified", "low"}
        )
    )

    seven_counts = Counter(
        _safe_str(it.get("business_status_code")).upper() for it in items
    )
    # 定时批次计入当天实际整改，或当天首次经定时 S01 确认的既往手动整改。
    def _is_rectified_on_qc_date(track_row: Mapping[str, Any]) -> bool:
        if track_row.get("track_status") != "rectified":
            return False
        rect_at = _safe_str(track_row.get("rectified_at"))
        return bool(rect_at and (rect_at[:10] == qc_date[:10] or track_row.get("confirmed_manual_closure")))

    active_day_tracks = [
        t
        for t in tracks
        if t.get("track_status") in {"new", "persisting", "unverifiable"}
        or _is_rectified_on_qc_date(t)
    ]
    new_cnt = sum(1 for t in active_day_tracks if t.get("track_status") == "new")
    pers_cnt = sum(1 for t in active_day_tracks if t.get("track_status") == "persisting")
    rect_cnt = sum(1 for t in active_day_tracks if _is_rectified_on_qc_date(t))
    unver_cnt = sum(1 for t in active_day_tracks if t.get("track_status") == "unverifiable")
    open_cnt = new_cnt + pers_cnt
    rule_outcomes = [
        {
            "rule_id": _safe_str(it.get("rule_id")).upper(),
            "rule_name": _safe_str(
                it.get("rule_name")
                or it.get("qc_point")
                or (rule_master.get(_safe_str(it.get("rule_id")).upper()) or {}).get("rule_name")
                or it.get("rule_id")
            ),
            "source_document": _safe_str(
                it.get("source_document")
                or (rule_master.get(_safe_str(it.get("rule_id")).upper()) or {}).get("source_document")
            ),
            "status": _safe_str(it.get("status") or it.get("result_status")),
            "business_status_code": _safe_str(it.get("business_status_code")).upper(),
        }
        for it in items
        if _safe_str(it.get("rule_id"))
    ]

    case_snap = {
        "institute_id": iid,
        "patient_id": pid,
        "visit_id": vid,
        "patient_name": _safe_str(case_meta.get("patient_name")),
        "inpat_no": _safe_str(case_meta.get("inpat_no"), default=vid),
        "bed_no": case_meta.get("bed_no") if case_meta.get("bed_reliable") else None,
        "bed_reliable": bool(case_meta.get("bed_reliable", False)),
        "roster_status": roster_status,
        "verified_inpatient": verified_inpatient,
        "is_trial": is_trial,
        "should_qc": roster_status not in {"OUT", "CONFLICT", "LEAVING"},
        "qc_status": qc_execution_status,
        "qc_execution_status": qc_execution_status,
        "department": dept,
        "department_verified": dept_verified,
        "attending_doctor": doc,
        "doctor_verified": doc_verified,
        "admission_date": _safe_str(
            case_meta.get("admission_date") or case_meta.get("admission_datetime") or case_meta.get("admission_at")
        )[:10] or None,
        "los_days": case_meta.get("los_days"),
        "evaluation_cutoff": evaluation_cutoff,
        "applicable_rule_count": len(rule_outcomes),
        "evaluated_rule_count": len(rule_outcomes),
        "compliant_rule_count": int(seven_counts.get("S01", 0)),
        "confirmed_issue_rule_count": int(seven_counts.get("S02", 0)),
        "not_applicable_rule_count": int(seven_counts.get("S03", 0)),
        "data_gap_rule_count": int(seven_counts.get("S04", 0)),
        "manual_review_rule_count": int(seven_counts.get("S05", 0)),
        "not_due_rule_count": int(seven_counts.get("S06", 0)),
        "technical_error_rule_count": int(seven_counts.get("S07", 0)),
        "not_executed_rule_count": 0,
        "confirmed_issue_count": open_cnt,
        "current_issue_count": open_cnt,
        "new_issue_count": new_cnt,
        "persisting_issue_count": pers_cnt,
        "rectified_issue_count": rect_cnt,
        "unverifiable_issue_count": unver_cnt,
        "abnormal_count": int(seven_counts.get("S04", 0))
        + int(seven_counts.get("S05", 0))
        + int(seven_counts.get("S07", 0)),
        "abnormal_reason": _safe_str(abnormal_reason),
        "rule_outcomes": rule_outcomes,
        "rule_ids_with_issues": sorted(
            {
                _safe_str(t.get("rule_id")).upper()
                for t in tracks
                if t.get("track_status") in {"new", "persisting"}
            }
        ),
    }

    issue_snaps: list[dict[str, Any]] = []
    for tr in active_day_tracks:
        rid = _safe_str(tr.get("rule_id")).upper()
        rm = rule_master.get(rid) or {}
        state = _safe_str(tr.get("track_status"), default="new").lower()
        bcode = _safe_str(tr.get("last_business_code"), default="S02").upper()
        ev = tr.get("evidence") if isinstance(tr.get("evidence"), Mapping) else {}
        unver_cause = ""
        if state == "unverifiable":
            unver_cause = (
                "technical_error"
                if bcode == "S07"
                else "not_due"
                if bcode == "S06"
                else "manual_review"
                if bcode == "S05"
                else "data_gap"
            )
        issue_snaps.append(
            {
                "track_id": _safe_str(tr.get("id")),
                "institute_id": iid,
                "patient_id": pid,
                "visit_id": vid,
                "patient_name": case_snap["patient_name"],
                "inpat_no": case_snap["inpat_no"],
                "bed_no": case_snap["bed_no"],
                "department": dept,
                "department_verified": dept_verified,
                "attending_doctor": doc,
                "doctor_verified": doc_verified,
                "roster_status": roster_status,
                "is_trial": is_trial,
                "rule_id": rid,
                "rule_name": _safe_str(tr.get("rule_name")) or rm.get("rule_name") or rid,
                "source_document": _safe_str(ev.get("source_document")) or rm.get("source_document") or "",
                "issue_object_key": _safe_str(tr.get("issue_object_key"), default="case_singleton"),
                "issue_state": state,
                "business_status_code": bcode,
                "eval_status": _safe_str(tr.get("last_eval_status"), default="non_compliant"),
                "reason_code": _safe_str(tr.get("last_reason_code")),
                "is_reviewable": state in {"persisting", "rectified"},
                "unverifiable_cause": unver_cause,
                "first_seen_date": _safe_str(tr.get("first_seen_date"), default=qc_date)[:10],
                "first_seen_at": _safe_str(tr.get("first_seen_at"), default=evaluation_cutoff),
                "rectified_at": tr.get("rectified_at"),
                "consecutive_days": int(tr.get("consecutive_days") or 1),
                "historical_timeliness_defect": bool(tr.get("historical_timeliness_defect")),
                "missing_doc_resolved": bool(tr.get("missing_doc_resolved")),
                "summary_text": _safe_str(tr.get("summary_text")),
                "evidence_excerpt": _safe_str(ev.get("evidence_excerpt")),
                "remediation_suggestion": _safe_str(ev.get("remediation_suggestion")),
            }
        )
    return case_snap, issue_snaps


def sync_running_batch_to_tracking_and_analytics(
    session_factory: Callable[[], Session],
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
    rule_set_key: str = DEFAULT_RUNNING_RULE_SET_KEY,
    rule_set_version: str = LUXIAN_0609_RULE_SET_VERSION,
    evaluated_rule_ids: Optional[Sequence[str]] = None,
    frozen_cases: Sequence[Mapping[str, Any]],
    items: Sequence[Mapping[str, Any]],
    failed_records: Sequence[Mapping[str, Any]] = (),
    blocked_cases: Sequence[Mapping[str, Any]] = (),
    shard_summary: Optional[Mapping[str, Any]] = None,
    pending_shards: int = 0,
    created_by: Optional[str] = None,
    batch_role: Optional[str] = None,
    is_official_batch: Optional[bool] = None,
    tracking_service: Optional[RunningQCTrackingService] = None,
    snapshot_store: Optional[RunningQCAnalyticsSnapshotStore] = None,
) -> dict[str, Any]:
    """将单批或全院多分片运行质控结果统一幂等写入 070 追踪账本与 071 冻结统计快照。"""
    tracking = tracking_service or RunningQCTrackingService(session_factory)
    snapshots = snapshot_store or RunningQCAnalyticsSnapshotStore(session_factory)
    rule_master = _rule_master_lookup()
    eff_trigger = _safe_str(trigger_mode, default="scheduled").lower()
    eff_batch_role = _safe_str(
        batch_role, default=("official" if eff_trigger == "scheduled" else "supplemental")
    )
    eff_is_official = (
        bool(is_official_batch)
        if is_official_batch is not None
        else (eff_trigger == "scheduled" and eff_batch_role == "official" and pending_shards <= 0)
    )

    # 按三坐标跨片去重冻结分母
    case_meta_by_tri: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw in frozen_cases:
        if not isinstance(raw, Mapping):
            continue
        tri = _tri_key(raw)
        if all(tri) and tri not in case_meta_by_tri:
            case_meta_by_tri[tri] = dict(raw)

    blocked_by_tri: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw in blocked_cases:
        if not isinstance(raw, Mapping):
            continue
        tri = _tri_key(raw)
        if all(tri) and tri not in blocked_by_tri:
            blocked_by_tri[tri] = dict(raw)

    items_by_tri: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    seen_item_rule: dict[tuple[str, str, str], set[tuple[str, str]]] = {}
    for raw_item in items:
        if not isinstance(raw_item, Mapping):
            continue
        norm = _normalize_eval_item(raw_item)
        tri = (
            _safe_str(norm.get("institute_id"), default=institute_id),
            _safe_str(norm.get("patient_id")),
            _safe_str(norm.get("visit_id") or norm.get("record_id")),
        )
        if not all(tri):
            continue
        rid = _safe_str(norm.get("rule_id")).upper()
        obj_k = _safe_str(norm.get("issue_object_key") or "case_singleton")
        dedup_set = seen_item_rule.setdefault(tri, set())
        if rid and (rid, obj_k) in dedup_set:
            continue
        if rid:
            dedup_set.add((rid, obj_k))
        items_by_tri.setdefault(tri, []).append(norm)
        if tri not in case_meta_by_tri:
            case_meta_by_tri[tri] = {
                "institute_id": tri[0],
                "patient_id": tri[1],
                "visit_id": tri[2],
                "department": _safe_str(norm.get("department")),
                "attending_doctor": _safe_str(norm.get("attending_doctor")),
                "roster_status": "VERIFIED",
                "verified_inpatient": True,
                "is_trial": False,
            }

    failed_by_tri: dict[tuple[str, str, str], list[str]] = {}
    for raw_fail in failed_records:
        if not isinstance(raw_fail, Mapping):
            continue
        tri = (
            _safe_str(raw_fail.get("institute_id"), default=institute_id),
            _safe_str(raw_fail.get("patient_id")),
            _safe_str(raw_fail.get("visit_id") or raw_fail.get("record_id")),
        )
        if not all(tri):
            continue
        err_msg = _safe_str(
            raw_fail.get("error") or raw_fail.get("reason_code") or raw_fail.get("message"),
            default="execution_failed",
        )
        failed_by_tri.setdefault(tri, []).append(err_msg)
        if tri not in case_meta_by_tri:
            case_meta_by_tri[tri] = {
                "institute_id": tri[0],
                "patient_id": tri[1],
                "visit_id": tri[2],
                "department": _safe_str(raw_fail.get("department")),
                "attending_doctor": _safe_str(raw_fail.get("attending_doctor")),
                "roster_status": "VERIFIED",
                "verified_inpatient": True,
                "is_trial": False,
            }

    with session_factory() as session:
        if not is_running_qc_tracking_ready(session):
            return {"persisted": False, "reason": "tracking_tables_not_ready"}

        # 先计算稳定 run_id（幂等键）；若该 run_key 已冻结到达终态，直接幂等返回已冻结结果，
        # 严禁跨日重复回调覆写历史 070/071 快照或用后续业务日状态/证据污染历史批次
        import sqlalchemy as sa
        from .running_qc_tracking import _normalize_run_key, build_daily_run_id

        safe_run_key = _normalize_run_key(run_key)
        stable_run_id = build_daily_run_id(safe_run_key)

        runs_tbl, _ = tracking._tables(session)
        existing_run = (
            session.execute(
                sa.select(runs_tbl).where(runs_tbl.c.run_key == safe_run_key)
            )
            .mappings()
            .first()
        )
        if (
            existing_run is not None
            and pending_shards <= 0
            and _safe_str(existing_run.get("task_status")).lower()
            in {"completed", "partial_failed", "failed"}
        ):
            frozen_snap_counts = {"case_snapshots": 0, "issue_snapshots": 0}
            if is_running_qc_analytics_snapshots_ready(session):
                case_tbl, issue_tbl = snapshots._tables(session)
                frozen_snap_counts = {
                    "case_snapshots": int(
                        session.scalar(
                            sa.select(sa.func.count())
                            .select_from(case_tbl)
                            .where(case_tbl.c.run_id == existing_run["id"])
                        )
                        or 0
                    ),
                    "issue_snapshots": int(
                        session.scalar(
                            sa.select(sa.func.count())
                            .select_from(issue_tbl)
                            .where(issue_tbl.c.run_id == existing_run["id"])
                        )
                        or 0
                    ),
                }
            return {
                "persisted": True,
                "idempotent_replay": True,
                "run_id": _safe_str(existing_run.get("id")),
                "run_key": safe_run_key,
                "task_status": _safe_str(existing_run.get("task_status")),
                "counts": {
                    "enrolled_cases": int(existing_run.get("enrolled_cases") or 0),
                    "confirmed_issue_cases": int(existing_run.get("confirmed_issue_cases") or 0),
                    "new_issues": int(existing_run.get("new_issues") or 0),
                    "persisting_issues": int(existing_run.get("persisting_issues") or 0),
                    "rectified_issues": int(existing_run.get("rectified_issues") or 0),
                    "unverifiable_issues": int(existing_run.get("unverifiable_issues") or 0),
                    "uncompleted_or_abnormal": int(existing_run.get("uncompleted_or_abnormal") or 0),
                },
                "snapshot_counts": frozen_snap_counts,
            }

        all_case_snaps: list[dict[str, Any]] = []
        all_issue_snaps: list[dict[str, Any]] = []
        completed_cases = 0
        partial_cases = 0
        failed_cases = 0

        for tri, meta in case_meta_by_tri.items():
            iid, pid, vid = tri
            case_items = items_by_tri.get(tri, [])
            case_fails = failed_by_tri.get(tri, [])
            roster_status, verified_inpatient, is_trial = resolve_running_case_cohort(meta)

            if case_items and not case_fails:
                exec_status = "completed"
                completed_cases += 1
            elif case_items and case_fails:
                exec_status = "partial_failed"
                partial_cases += 1
            elif case_fails:
                exec_status = "failed"
                failed_cases += 1
            else:
                exec_status = "not_run"

            tracks_for_case: list[dict[str, Any]] = []
            if case_items:
                ctx = CaseEvaluationContext(
                    source_id=source_id,
                    institute_id=iid,
                    patient_id=pid,
                    visit_id=vid,
                    qc_date=qc_date,
                    evaluation_cutoff=evaluation_cutoff,
                    rule_set_key=rule_set_key,
                    roster_status=roster_status,
                    is_trial=is_trial,
                    run_id=stable_run_id,
                    confirm_scheduled_closures=(
                        eff_trigger == "scheduled" and eff_is_official and pending_shards <= 0 and not case_fails
                    ),
                    job_id=batch_job_id,
                    department=_safe_str(meta.get("department")),
                    attending_doctor=_safe_str(meta.get("attending_doctor") or meta.get("doctor")),
                )
                track_res = tracking.record_case_evaluation(
                    ctx,
                    case_items,
                    evaluated_rule_ids=evaluated_rule_ids,
                    session=session,
                )
                # 优先采用按本批次截面冻结的 batch_tracks，避免迟到首次提交的历史批次借用未来日追踪行
                tracks_for_case = list(
                    track_res.get("batch_tracks")
                    if track_res.get("batch_tracks") is not None
                    else (track_res.get("tracks") or [])
                )

            cs, iss_list = _build_case_and_issue_snapshots_for_eval(
                case_meta=meta,
                items=case_items,
                tracks=tracks_for_case,
                qc_date=qc_date,
                evaluation_cutoff=evaluation_cutoff,
                qc_execution_status=exec_status,
                abnormal_reason="; ".join(case_fails[:3]) if case_fails else "",
                rule_master=rule_master,
            )
            all_case_snaps.append(cs)
            all_issue_snaps.extend(iss_list)

        observation_only_cases: list[dict[str, Any]] = []
        non_observation_blocked_count = 0
        for tri, bmeta in blocked_by_tri.items():
            # 观察对象（缺入院依据、截止时刻后入院/核验、NEW 未可执行等）仅保留观察原因，
            # 严禁进入 070 enrolled_cases 及正式/试评 071 评价分母
            if _is_observation_only_blocked(bmeta):
                observation_only_cases.append(
                    {
                        "institute_id": tri[0],
                        "patient_id": tri[1],
                        "visit_id": tri[2],
                        "code": _safe_str(bmeta.get("code"), default="missing_admission_basis"),
                        "reason": _safe_str(bmeta.get("reason") or bmeta.get("code"), default="observation_only"),
                        "roster_status": _safe_str(bmeta.get("roster_status"), default="OBSERVATION_ONLY"),
                    }
                )
                continue
            non_observation_blocked_count += 1
            cs, _ = _build_case_and_issue_snapshots_for_eval(
                case_meta={**bmeta, "roster_status": _safe_str(bmeta.get("roster_status"), default="CONFLICT")},
                items=[],
                tracks=[],
                qc_date=qc_date,
                evaluation_cutoff=evaluation_cutoff,
                qc_execution_status="blocked",
                abnormal_reason=_safe_str(bmeta.get("reason") or bmeta.get("code"), default="roster_blocked"),
                rule_master=rule_master,
            )
            cs["should_qc"] = False
            all_case_snaps.append(cs)

        if pending_shards > 0:
            overall_status = "running"
        elif failed_cases == 0 and partial_cases == 0 and (completed_cases > 0 or not case_meta_by_tri):
            overall_status = "completed"
        elif completed_cases > 0 or partial_cases > 0:
            overall_status = "partial_failed"
        else:
            overall_status = "failed"

        run_counts = {
            "enrolled_cases": len(all_case_snaps),
            "confirmed_issue_cases": sum(
                1 for c in all_case_snaps if int(c.get("confirmed_issue_count") or 0) > 0
            ),
            "new_issues": sum(int(c.get("new_issue_count") or 0) for c in all_case_snaps),
            "persisting_issues": sum(int(c.get("persisting_issue_count") or 0) for c in all_case_snaps),
            "rectified_issues": sum(int(c.get("rectified_issue_count") or 0) for c in all_case_snaps),
            "unverifiable_issues": sum(int(c.get("unverifiable_issue_count") or 0) for c in all_case_snaps),
            "uncompleted_or_abnormal": failed_cases
            + partial_cases
            + sum(int(c.get("abnormal_count") or 0) for c in all_case_snaps),
        }
        warnings: list[str] = []
        if non_observation_blocked_count:
            warnings.append(f"冻结在院分母中有 {non_observation_blocked_count} 例未通过场景/在院准入核验，已隔离不计入执行。")
        if observation_only_cases:
            warnings.append(f"已将 {len(observation_only_cases)} 例无有效入院依据或未达截面准入病例置为仅观察，不计入执行与评价分母。")
        if failed_cases or partial_cases:
            warnings.append(f"本批次存在 {failed_cases} 例失败、{partial_cases} 例部分失败，已如实记录未隐藏。")
        if any(bool(c.get("is_trial")) for c in all_case_snaps):
            warnings.append("包含隔离试评队列（HIGH），统计与正式在院队列严格分开。")

        summary_payload: dict[str, Any] = {
            "batch_role": eff_batch_role,
            "case_snapshots": all_case_snaps,
            "completed_cases": completed_cases,
            "partial_failed_cases": partial_cases,
            "failed_cases": failed_cases,
            "blocked_cases_count": non_observation_blocked_count,
            "observation_only_cases_count": len(observation_only_cases),
            "observation_only_cases": observation_only_cases,
        }
        if shard_summary:
            summary_payload["shards"] = dict(shard_summary)

        try:
            saved_run = tracking.upsert_daily_run(
                run_key=safe_run_key,
                source_id=source_id,
                institute_id=institute_id,
                qc_date=qc_date,
                evaluation_cutoff=evaluation_cutoff,
                data_cutoff_time=data_cutoff_time or evaluation_cutoff,
                trigger_mode=eff_trigger,
                schedule_plan_id=schedule_plan_id,
                batch_job_id=batch_job_id,
                task_status=overall_status,
                is_trial=bool(all_case_snaps) and all(bool(c.get("is_trial")) for c in all_case_snaps),
                rule_set_key=rule_set_key,
                rule_set_version=rule_set_version,
                counts=run_counts,
                data_warnings=warnings,
                summary_payload=summary_payload,
                created_by=created_by,
                session=session,
            )

            snap_counts = {"case_snapshots": 0, "issue_snapshots": 0}
            if is_running_qc_analytics_snapshots_ready(session):
                snap_counts = snapshots.save_run_snapshots(
                    run_id=saved_run["id"],
                    source_id=source_id,
                    institute_id=institute_id,
                    qc_date=qc_date,
                    evaluation_cutoff=evaluation_cutoff,
                    data_cutoff_time=data_cutoff_time or evaluation_cutoff,
                    batch_role=eff_batch_role,
                    is_official_batch=eff_is_official,
                    case_snapshots=all_case_snaps,
                    issue_snapshots=all_issue_snaps,
                    session=session,
                )

            session.commit()
        except Exception:
            session.rollback()
            raise
        return {
            "persisted": True,
            "run_id": saved_run["id"],
            "run_key": safe_run_key,
            "task_status": overall_status,
            "counts": run_counts,
            "snapshot_counts": snap_counts,
        }


_CANCELED_JOB_STATUSES = frozenset({"canceled", "cancelled"})
_DELIVERABLE_JOB_STATUSES = frozenset({"completed", "failed", "partial_failed"})


def _fetch_batch_job(workspace: Any, job_id: str) -> Optional[Mapping[str, Any]]:
    """兼容 CustomQCWorkspaceService.get_batch_job(*, job_id) 纯关键字参数与测试替身。"""
    getter = getattr(workspace, "get_batch_job", None)
    if not callable(getter):
        return None
    try:
        res = getter(job_id=job_id)
    except TypeError:
        res = getter(job_id)
    return res if isinstance(res, Mapping) else None


def _fetch_child_batch_jobs(workspace: Any, parent_job_id: str) -> list[Mapping[str, Any]]:
    getter = getattr(workspace, "get_child_batch_jobs", None)
    if not callable(getter):
        return []
    try:
        rows = getter(parent_job_id=parent_job_id)
    except TypeError:
        try:
            rows = getter(parent_job_id)
        except Exception:
            return []
    except Exception:
        return []
    return [r for r in (rows or []) if isinstance(r, Mapping)]


def sync_completed_workspace_running_job(
    workspace: Any,
    *,
    job_id: str,
    summary: Optional[Mapping[str, Any]] = None,
    items: Sequence[Mapping[str, Any]] = (),
    failed_records: Sequence[Mapping[str, Any]] = (),
    error_message: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """供 batch worker 终态路径调用：自动识别运行质控单批或多分片根任务并幂等写入 070/071。

    严格交付守卫：
    - 已取消（canceled/cancelled）或持久化状态未到达可交付终态（queued/running）的任务，
      严禁因迟到回调写入 070/071 正式结果；
    - 多分片任务仅在全部分片均到达可交付终态（pending_shards == 0）后统一汇总写一次 070/071。
    """
    try:
        job = _fetch_batch_job(workspace, job_id)
    except Exception:
        logger.warning("运行质控终态同步读取批任务失败 job_id=%s", job_id, exc_info=True)
        return None
    if not isinstance(job, Mapping):
        return None

    persisted_status = _safe_str(job.get("status")).lower()
    if persisted_status in _CANCELED_JOB_STATUSES:
        return {
            "persisted": False,
            "skipped": True,
            "reason": f"job_canceled:{persisted_status}",
        }
    if persisted_status not in _DELIVERABLE_JOB_STATUSES:
        return {
            "persisted": False,
            "skipped": True,
            "reason": f"job_not_deliverable:{persisted_status or 'unknown'}",
        }

    filters = job.get("filters") if isinstance(job.get("filters"), Mapping) else {}
    scope = _safe_str(
        job.get("scope") or job.get("scene") or filters.get("scope") or filters.get("query_scope")
    ).lower()
    if scope != "running":
        return None

    session_factory = getattr(workspace, "_session_factory", None)
    if session_factory is None:
        from ..database import connection as db_conn

        session_factory = getattr(db_conn, "SessionLocal", None)
    if session_factory is None:
        return None

    daily_sched = filters.get("daily_schedule") if isinstance(filters.get("daily_schedule"), Mapping) else {}
    root_job_id = _safe_str(daily_sched.get("root_job_id") or job.get("parent_job_id") or job_id)
    root_job = job if root_job_id == job_id else (_fetch_batch_job(workspace, root_job_id) or job)
    root_status = _safe_str(root_job.get("status")).lower()
    if root_status in _CANCELED_JOB_STATUSES:
        return {
            "persisted": False,
            "skipped": True,
            "reason": f"root_job_canceled:{root_status}",
        }

    root_filters = root_job.get("filters") if isinstance(root_job.get("filters"), Mapping) else {}
    root_sched = (
        root_filters.get("daily_schedule")
        if isinstance(root_filters.get("daily_schedule"), Mapping)
        else daily_sched
    )
    root_child_summary = (
        root_job.get("child_summary")
        if isinstance(root_job.get("child_summary"), Mapping)
        else {}
    )

    source_id = _safe_str(
        root_sched.get("source_id")
        or daily_sched.get("source_id")
        or filters.get("clinical_source_id")
        or (
            (filters.get("clinical_source") or {}).get("id")
            if isinstance(filters.get("clinical_source"), Mapping)
            else ""
        ),
        default="independent_cdm",
    )
    inst_id = _safe_str(
        root_sched.get("institute_id")
        or daily_sched.get("institute_id")
        or filters.get("institute_id")
        or (
            (filters.get("record_refs") or [{}])[0].get("institute_id")
            if isinstance(filters.get("record_refs"), list) and filters.get("record_refs")
            else ""
        ),
        default="DEFAULT",
    )
    running_as_of = _safe_str(
        root_sched.get("running_as_of")
        or daily_sched.get("running_as_of")
        or filters.get("running_as_of")
        or datetime.now(_SHANGHAI).replace(microsecond=0).isoformat()
    )
    qc_date = _safe_str(root_sched.get("qc_date") or daily_sched.get("qc_date"), default=running_as_of[:10])[:10]
    trigger_mode = _safe_str(
        root_sched.get("trigger_mode") or daily_sched.get("trigger_mode"),
        default=("scheduled" if (root_sched or daily_sched) else "manual"),
    ).lower()
    root_run_id = _safe_str(
        root_sched.get("shard_group_id")
        or daily_sched.get("shard_group_id")
        or root_sched.get("run_id")
        or daily_sched.get("run_id")
        or root_job_id
    )
    plan_id = _safe_str(root_sched.get("plan_id") or daily_sched.get("plan_id")) or None

    # 聚合多分片兄弟任务（兼容 child_job_ids / child_summary / get_child_batch_jobs / shard_job_ids）
    all_frozen_cases: list[dict[str, Any]] = []
    all_items: list[dict[str, Any]] = []
    all_failed: list[dict[str, Any]] = []
    blocked_cases: list[dict[str, Any]] = [
        dict(b)
        for b in (root_sched.get("blocked_cases") or daily_sched.get("blocked_cases") or [])
        if isinstance(b, Mapping)
    ]

    for raw_ref in (
        root_sched.get("frozen_denominator_refs")
        or daily_sched.get("frozen_denominator_refs")
        or filters.get("record_refs")
        or []
    ):
        if isinstance(raw_ref, Mapping):
            all_frozen_cases.append(dict(raw_ref))

    shard_total = max(
        int(root_sched.get("shard_total") or 1),
        int(daily_sched.get("shard_total") or 1),
        int(root_child_summary.get("shard_total") or 1),
    )
    shard_index = int(daily_sched.get("shard_index") or 0)
    raw_shard_ids: list[str] = [root_job_id]
    child_rows_from_db = _fetch_child_batch_jobs(workspace, root_job_id) if shard_total > 1 else []
    child_docs_by_id = {_safe_str(r.get("id")): r for r in child_rows_from_db if _safe_str(r.get("id"))}
    for candidate in (
        list(root_job.get("child_job_ids") or [])
        + list(root_child_summary.get("shard_job_ids") or [])
        + list(child_docs_by_id.keys())
        + list(root_sched.get("shard_job_ids") or [])
        + list(daily_sched.get("shard_job_ids") or [])
        + [job_id]
    ):
        cid = _safe_str(candidate)
        if cid and cid not in raw_shard_ids:
            raw_shard_ids.append(cid)
    shard_job_ids = raw_shard_ids

    completed_shard_count = 0
    pending_shards = 0
    canceled_shards = 0

    for sid in shard_job_ids:
        if sid == job_id:
            shard_doc = job
            shard_status = persisted_status
            shard_items = [dict(it) for it in items if isinstance(it, Mapping)] or [
                dict(it) for it in (job.get("items") or []) if isinstance(it, Mapping)
            ]
            shard_fails = [dict(f) for f in failed_records if isinstance(f, Mapping)] or [
                dict(f) for f in (job.get("failed_records") or []) if isinstance(f, Mapping)
            ]
            shard_err = error_message or _safe_str(job.get("error_message")) or None
        else:
            shard_doc = _fetch_batch_job(workspace, sid) or child_docs_by_id.get(sid)
            if not isinstance(shard_doc, Mapping):
                pending_shards += 1
                continue
            shard_status = _safe_str(shard_doc.get("status"), default="queued").lower()
            shard_items = [
                dict(it) for it in (shard_doc.get("items") or []) if isinstance(it, Mapping)
            ]
            shard_fails = [
                dict(f) for f in (shard_doc.get("failed_records") or []) if isinstance(f, Mapping)
            ]
            shard_err = _safe_str(shard_doc.get("error_message")) or None

        if shard_status in _CANCELED_JOB_STATUSES:
            canceled_shards += 1
            continue

        shard_filters = (
            shard_doc.get("filters") if isinstance(shard_doc.get("filters"), Mapping) else {}
        )
        shard_refs = [
            dict(r) for r in (shard_filters.get("record_refs") or []) if isinstance(r, Mapping)
        ]
        all_frozen_cases.extend(shard_refs)
        all_items.extend(shard_items)
        all_failed.extend(shard_fails)
        if shard_err and not shard_items and not shard_fails:
            for ref_row in shard_refs:
                all_failed.append({**ref_row, "error": shard_err})

        if shard_status in _DELIVERABLE_JOB_STATUSES:
            completed_shard_count += 1
        else:
            pending_shards += 1

    if canceled_shards > 0:
        return {
            "persisted": False,
            "skipped": True,
            "reason": "shard_canceled",
            "canceled_shards": canceled_shards,
        }

    if shard_total > len(shard_job_ids):
        pending_shards += shard_total - len(shard_job_ids)

    shard_summary_payload = (
        {
            "shard_group_id": root_run_id,
            "shard_total": shard_total,
            "completed_shards": completed_shard_count,
            "pending_shards": pending_shards,
            "latest_completed_shard_index": shard_index,
            "shard_job_ids": shard_job_ids,
        }
        if shard_total > 1
        else None
    )

    # 多分片尚有子片未达终态时，等待最后一个子片完成后一次性汇总落账，避免中间态覆盖或多次重复汇总
    if pending_shards > 0:
        return {
            "persisted": False,
            "skipped": True,
            "reason": "shards_pending",
            "task_status": "running",
            "pending_shards": pending_shards,
            "shard_summary": shard_summary_payload,
        }

    rule_ids = [
        _safe_str(r).upper()
        for r in (filters.get("scoped_customer_rule_ids") or filters.get("rule_ids") or [])
        if _safe_str(r)
    ] or None

    run_key = (
        f"scheduled:{source_id}:{inst_id}:{qc_date}:{root_run_id}"
        if trigger_mode == "scheduled"
        else f"manual:{source_id}:{inst_id}:{qc_date}:{root_run_id}"
    )

    return sync_running_batch_to_tracking_and_analytics(
        session_factory,
        run_key=run_key,
        source_id=source_id,
        institute_id=inst_id,
        qc_date=qc_date,
        evaluation_cutoff=running_as_of,
        data_cutoff_time=running_as_of,
        trigger_mode=trigger_mode,
        schedule_plan_id=plan_id,
        batch_job_id=root_job_id,
        rule_set_key=_safe_str(filters.get("rule_set_key"), default=DEFAULT_RUNNING_RULE_SET_KEY),
        rule_set_version=_safe_str(filters.get("rule_set_version"), default=LUXIAN_0609_RULE_SET_VERSION),
        evaluated_rule_ids=rule_ids,
        frozen_cases=all_frozen_cases,
        items=all_items,
        failed_records=all_failed,
        blocked_cases=blocked_cases,
        pending_shards=0,
        shard_summary=shard_summary_payload,
        created_by=_safe_str(job.get("created_by")) or None,
    )


__all__ = [
    "RunningHospitalShardPlan",
    "plan_running_hospital_shards",
    "sync_completed_workspace_running_job",
    "sync_running_batch_to_tracking_and_analytics",
]
