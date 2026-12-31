"""运行病历质控独立在院数据源（clinical_roster_v1）准入与分片 Worker 适配服务。

职责边界：
- 仅消费独立在院库（``medqc_inpatient_cdm``）``ward.clinical_roster_v1`` 已封存并验真的午夜快照；
- 复用既有 ``running_qc.load_running_case``、``running_qc.evaluate_running_case``、
  ``plan_running_hospital_shards`` 与 ``sync_completed_workspace_running_job``，不另建平行质控链路；
- 严禁读取出院 CDM、实时业务表或 ``observation_only``，严禁把试评病历写入正式绩效队列；
- 单病例执行异常严格隔离，不影响同分片其余正常病例完成与落账。
"""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any, Callable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from ..core.settings import get_settings
from .case_identity import CaseRef, normalize_case_refs
from .llm_dispatch.provider_profiles import ProviderConfigurationError
from .luxian_0609.clinical_material_policy import is_valid_admission_record_content
from .luxian_0609.customer_renderer import ensure_seven_state_fields
from .qc_cancellation import QCJobCancelled, raise_if_cancelled
from .qc_execution_errors import safe_exception_failure
from .qc_workspace.case_ledger import reconcile_batch_accounting
from .running_qc import evaluate_running_case, load_running_case
from .running_qc_inpatient_adapter import (
    InpatientRosterAdapter,
    InpatientRosterAdapterError,
    get_active_inpatient_roster_adapter,
    get_effective_running_roster_reader,
)
from .running_qc_scheduled_pipeline import sync_completed_workspace_running_job

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo("Asia/Shanghai")

INPATIENT_SOURCE_MODE = "inpatient_roster_v1"
_EXECUTABLE_ROSTER_STATUSES = frozenset({"HIGH", "VERIFIED"})


def _safe_str(value: Any, *, default: str = "") -> str:
    text = str(value).replace("\x00", "").strip() if value is not None else ""
    return text or default


def is_inpatient_roster_job_filters(filters: Optional[Mapping[str, Any]]) -> bool:
    """判断批量任务是否绑定至独立在院数据源（``medqc_inpatient_cdm``）封存快照链。"""
    if not isinstance(filters, Mapping):
        return False
    if _safe_str(filters.get("inpatient_source_mode")) == INPATIENT_SOURCE_MODE:
        return True
    sched = filters.get("daily_schedule")
    if isinstance(sched, Mapping) and _safe_str(sched.get("inpatient_source_mode")) == INPATIENT_SOURCE_MODE:
        return True
    return False


def _row_has_valid_admission_doc(row: Mapping[str, Any]) -> bool:
    for container_key in ("materials", "content_only_materials"):
        items = row.get(container_key)
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if _safe_str(item.get("kind")) != "admission_record":
                continue
            if _safe_str(item.get("state"), default="active").lower() != "active":
                continue
            data = item.get("data")
            if isinstance(data, Mapping) and is_valid_admission_record_content(data):
                return True
    return False


def collect_inpatient_roster_admission_records(
    reader: Any,
    *,
    source_id: str,
    institute_id: Optional[str],
    department: Optional[str],
    running_as_of: str,
    expected_batch_id: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    record_refs: Optional[Sequence[CaseRef]] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """从已封存的 ``ward.clinical_roster_v1`` 快照收集准入候选与拦截名单，绝不回查出院库。"""
    if isinstance(reader, InpatientRosterAdapter):
        snapshot = reader.read_frozen_snapshot(
            running_as_of,
            expected_batch_id=expected_batch_id,
            expected_sha256=expected_sha256,
        )
    else:
        snapshot = reader(
            source_id,
            None,
            evaluation_cutoff=running_as_of,
        )
    if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("rows"), Sequence):
        raise InpatientRosterAdapterError(
            "inpatient_roster_invalid_snapshot",
            "独立在院数据源未返回有效封存快照",
            status_code=503,
        )

    snap_source_id = _safe_str(snapshot.get("source_id"), default=source_id)
    snap_as_of = _safe_str(snapshot.get("as_of") or snapshot.get("cutoff"), default=running_as_of)
    snap_trial_only = bool(snapshot.get("trial_only") is True or snapshot.get("official_eligible") is False)
    wanted_tris = {tuple(ref) for ref in (record_refs or ())}

    candidates: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    norm_dept_filter = _safe_str(department)

    for raw_row in snapshot["rows"]:
        if not isinstance(raw_row, Mapping):
            continue
        iid = _safe_str(raw_row.get("institute_id"))
        pid = _safe_str(raw_row.get("patient_id"))
        vid = _safe_str(raw_row.get("visit_id"))
        if not (iid and pid and vid):
            continue
        if institute_id and iid != institute_id:
            continue
        if wanted_tris and (iid, pid, vid) not in wanted_tris:
            continue
        row_dept = _safe_str(raw_row.get("department") or raw_row.get("dept_name"))
        if norm_dept_filter and row_dept != norm_dept_filter:
            continue

        status = _safe_str(raw_row.get("status") or raw_row.get("roster_status"), default="HIGH").upper()
        row_non_official = bool(
            snap_trial_only
            or raw_row.get("official_eligible") is False
            or raw_row.get("verified_inpatient") is not True
            or status != "VERIFIED"
        )
        verified_inpatient = not row_non_official
        is_trial = row_non_official
        admission_at = _safe_str(raw_row.get("admission_at") or raw_row.get("admission_datetime")) or None
        admission_precision = _safe_str(raw_row.get("admission_precision"), default="unknown")
        has_valid_adm_doc = _row_has_valid_admission_doc(raw_row)
        basis = raw_row.get("admission_basis") if isinstance(raw_row.get("admission_basis"), Mapping) else None

        normalized: dict[str, Any] = {
            "institute_id": iid,
            "patient_id": pid,
            "visit_id": vid,
            "record_id": vid,
            "source_id": snap_source_id,
            "patient_name": _safe_str(raw_row.get("patient_name"), default=f"患者{pid[-4:]}" if pid else ""),
            "inpat_no": _safe_str(raw_row.get("inpat_no") or vid),
            "bed_no": _safe_str(raw_row.get("bed_no")) if raw_row.get("bed_reliable") is True else None,
            "bed_reliable": bool(raw_row.get("bed_reliable") is True),
            "department": row_dept,
            "department_confidence": _safe_str(raw_row.get("department_confidence"), default="unknown"),
            "attending_doctor": _safe_str(raw_row.get("attending_doctor") or raw_row.get("doctor_name")),
            "roster_status": status,
            "status": status,
            "verified_inpatient": verified_inpatient,
            "is_trial": is_trial,
            "trial_only": bool(snap_trial_only or is_trial),
            "official_eligible": False if row_non_official else bool(raw_row.get("official_eligible") is True),
            "admission_at": admission_at,
            "qc_admission_datetime": admission_at,
            "admission_datetime": admission_at,
            "admission_date": admission_at[:10] if admission_at and len(admission_at) >= 10 else None,
            "admission_precision": admission_precision,
            "has_valid_admission_record": has_valid_adm_doc,
            "time_eligible": bool(
                raw_row.get("time_eligible") is not False
                and admission_precision in {"second", "microsecond"}
                and admission_at
            ),
            "content_eligible": bool(raw_row.get("content_eligible") is not False),
            "checked_at": _safe_str(raw_row.get("checked_at"), default=snap_as_of),
            "qc_scene_verified_at": _safe_str(raw_row.get("checked_at"), default=snap_as_of),
            "qc_scope": "running",
            "qc_scene_source": "clinical_roster_v1",
            "qc_scene_reason": "trial_only" if is_trial else "verified_inpatient_state",
            "qc_discharge_datetime": None,
            "qc_discharge_time_status": "absent",
        }
        if basis is not None:
            normalized["admission_basis"] = dict(basis)

        if status not in _EXECUTABLE_ROSTER_STATUSES:
            blocked.append(
                {
                    **normalized,
                    "code": f"roster_status_not_executable:{status}",
                    "reason": (
                        "新入院待完善（NEW）仅作观察追踪，不进入运行质控执行与分母"
                        if status == "NEW"
                        else f"在院状态为 {status}，不符合运行质控可执行条件"
                    ),
                    "observation_only": status in {"NEW", "POSSIBLE"},
                }
            )
            continue

        candidates.append(normalized)

    meta = {
        "inpatient_source_mode": INPATIENT_SOURCE_MODE,
        "source_id": snap_source_id,
        "guard_revision": snapshot.get("guard_revision"),
        "inpatient_roster_batch_id": _safe_str(snapshot.get("batch_id")) or None,
        "inpatient_roster_sha256": _safe_str(snapshot.get("sha256")) or None,
        "inpatient_roster_observed_at": _safe_str(snapshot.get("observed_at")) or None,
        "inpatient_roster_cutoff": snap_as_of,
        "trial_only": snap_trial_only,
        "official_eligible": False if snap_trial_only else bool(snapshot.get("official_eligible") is True),
        "observation_only_count": int(snapshot.get("observation_only_count") or 0),
    }
    return candidates, blocked, meta


def _extract_case_meta_from_row(
    row: Mapping[str, Any],
    *,
    fallback_meta: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    fb = fallback_meta if isinstance(fallback_meta, Mapping) else {}
    return {
        "department": _safe_str(row.get("department") or fb.get("department")),
        "attending_doctor": _safe_str(row.get("attending_doctor") or fb.get("attending_doctor")),
        "patient_name": _safe_str(row.get("patient_name") or fb.get("patient_name")),
        "bed_no": _safe_str(row.get("bed_no")) if row.get("bed_reliable") is True else None,
        "bed_reliable": bool(row.get("bed_reliable") is True),
    }


async def execute_inpatient_roster_running_shard(
    *,
    job_id: str,
    current_job: Mapping[str, Any],
    workspace: Any,
    qc_service: Any,
    attempt_kwargs: Mapping[str, Any],
    rule_ids: Sequence[str],
    roster_reader: Any = None,
    cache: Any = None,
    llm_client: Any = None,
    evaluate_case_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """在既有批处理 Worker 内执行独立在院数据源运行质控分片并写入 070/071 账本。"""
    filters = current_job.get("filters") if isinstance(current_job.get("filters"), Mapping) else {}
    daily_sched = filters.get("daily_schedule") if isinstance(filters.get("daily_schedule"), Mapping) else {}
    running_as_of = _safe_str(
        daily_sched.get("running_as_of") or filters.get("running_as_of")
    )
    if not running_as_of:
        raise ValueError("inpatient_roster_running_as_of_missing")

    expected_batch_id = _safe_str(
        daily_sched.get("inpatient_roster_batch_id") or filters.get("inpatient_roster_batch_id")
    ) or None
    expected_sha256 = _safe_str(
        daily_sched.get("inpatient_roster_sha256") or filters.get("inpatient_roster_sha256")
    ) or None
    source_id = _safe_str(
        daily_sched.get("source_id") or filters.get("source_id"),
        default="clinical_inpatient_v1",
    )

    reader = roster_reader or getattr(workspace, "running_roster_reader", None) or get_effective_running_roster_reader()
    if reader is None:
        raise InpatientRosterAdapterError(
            "inpatient_roster_reader_unregistered",
            "独立在院数据源只读适配器未注册，拒绝回退出院库",
            status_code=503,
        )

    if isinstance(reader, InpatientRosterAdapter):
        snapshot = reader.read_frozen_snapshot(
            running_as_of,
            expected_batch_id=expected_batch_id,
            expected_sha256=expected_sha256,
        )
    else:
        snapshot = reader(
            source_id,
            None,
            evaluation_cutoff=running_as_of,
            expected_batch_id=expected_batch_id,
            expected_sha256=expected_sha256,
        )
    if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("rows"), Sequence):
        raise InpatientRosterAdapterError(
            "inpatient_roster_invalid_snapshot",
            "独立在院数据源未返回有效封存快照",
            status_code=503,
        )

    persisted_record_refs = filters.get("record_refs")
    if not isinstance(persisted_record_refs, list) or not persisted_record_refs:
        raise ValueError("inpatient_roster_shard_missing_record_refs")
    accepted_refs = normalize_case_refs(persisted_record_refs)
    rows_by_tri: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for raw_row in snapshot["rows"]:
        if not isinstance(raw_row, Mapping):
            continue
        tri = (
            _safe_str(raw_row.get("institute_id")),
            _safe_str(raw_row.get("patient_id")),
            _safe_str(raw_row.get("visit_id")),
        )
        if all(tri):
            rows_by_tri[tri] = raw_row

    missing_refs = [ref for ref in accepted_refs if tuple(ref) not in rows_by_tri]
    if missing_refs:
        raise ValueError(
            f"task_scope_invalid: 封存快照缺少 {len(missing_refs)} 例已接纳病历，拒绝执行部分病历"
        )

    frozen_meta_by_tri: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for raw_ref in daily_sched.get("frozen_denominator_refs") or []:
        if not isinstance(raw_ref, Mapping):
            continue
        tri = (
            _safe_str(raw_ref.get("institute_id")),
            _safe_str(raw_ref.get("patient_id")),
            _safe_str(raw_ref.get("visit_id")),
        )
        if all(tri):
            frozen_meta_by_tri[tri] = raw_ref

    effective_llm_client = llm_client or getattr(qc_service, "adjudicator_client", None)
    settings = get_settings()
    model_name = _safe_str(getattr(settings, "LLM_MODEL", None), default="default")
    eval_runner = evaluate_case_fn or evaluate_running_case
    allow_verified = not bool(
        snapshot.get("trial_only") is True or snapshot.get("official_eligible") is False
    )

    total_records = len(accepted_refs)
    total_rules = max(1, len(rule_ids))
    workspace.update_batch_job_progress(
        job_id=job_id,
        **attempt_kwargs,
        step_key="prepare",
        rule_index=0,
        rule_count=total_rules,
        processed_records=0,
        total_records=total_records,
        summary_patch={
            "rule_count": total_rules,
            "total_records": total_records,
            "inpatient_source_mode": INPATIENT_SOURCE_MODE,
            "inpatient_roster_batch_id": _safe_str(snapshot.get("batch_id")) or expected_batch_id,
            "inpatient_roster_sha256": _safe_str(snapshot.get("sha256")) or expected_sha256,
        },
    )

    all_items: list[dict[str, Any]] = []
    all_failed_records: list[dict[str, Any]] = []
    completed_cases = 0
    total_llm_calls = 0
    total_tokens = 0
    total_cache_hits = 0
    total_cache_misses = 0

    for idx, ref in enumerate(accepted_refs, start=1):
        raise_if_cancelled()
        tri = tuple(ref)
        raw_row = rows_by_tri[tri]
        case_meta = _extract_case_meta_from_row(raw_row, fallback_meta=frozen_meta_by_tri.get(tri))
        phase = "material_capture"
        try:
            case = load_running_case(snapshot, ref, allow_verified=allow_verified)
            phase = "evaluate_running_case"
            eval_out = await eval_runner(
                case,
                rule_ids=rule_ids,
                llm_client=effective_llm_client,
                settings=settings,
                cache=cache,
                model_name=model_name,
            )
            raw_results = (
                eval_out.get("results", [])
                if isinstance(eval_out, Mapping)
                else list(eval_out or [])
            )
            if not raw_results:
                raise ValueError("running_qc_empty_evaluation_result")
            case_items = []
            for item in raw_results:
                if not isinstance(item, Mapping):
                    raise ValueError("running_qc_invalid_evaluation_result")
                enriched = {
                    **dict(item),
                    **ensure_seven_state_fields(item),
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "record_id": ref.visit_id,
                    "department": case_meta["department"],
                    "attending_doctor": case_meta["attending_doctor"],
                    "roster_status": case.status,
                    "verified_inpatient": case.verified_inpatient,
                    "is_trial": case.is_trial,
                    "source_id": case.source_id,
                }
                case_items.append(enriched)
            if isinstance(eval_out, Mapping):
                usage = eval_out.get("usage") if isinstance(eval_out.get("usage"), Mapping) else {}
                cache_sum = (
                    eval_out.get("cache_summary")
                    if isinstance(eval_out.get("cache_summary"), Mapping)
                    else {}
                )
                total_llm_calls += int(usage.get("llm_call_count") or 0)
                total_tokens += int(usage.get("total_tokens") or 0)
                total_cache_hits += int(cache_sum.get("hits") or 0)
                total_cache_misses += int(cache_sum.get("misses") or 0)
            all_items.extend(case_items)
            completed_cases += 1
        except (QCJobCancelled, ProviderConfigurationError):
            raise
        except Exception as exc:
            failure = safe_exception_failure(exc)
            logger.warning(
                "运行质控独立在院分片单病例执行异常 job_id=%s index=%d reason=%s",
                job_id, idx, failure["reason_code"],
            )
            failed_case = {
                **ref.as_dict(),
                "record_id": ref.visit_id,
                "department": case_meta["department"],
                "attending_doctor": case_meta["attending_doctor"],
                "error_phase": phase,
                **failure,
            }
            # 取材失败按病例登记。整例执行中断时，该例未交付的规则逐项登记。
            if phase == "material_capture":
                all_failed_records.append(failed_case)
            else:
                all_failed_records.extend({**failed_case, "rule_id": rid} for rid in rule_ids)

        if idx == total_records or idx % 50 == 0:
            workspace.update_batch_job_progress(
                job_id=job_id,
                **attempt_kwargs,
                step_key="evaluate",
                rule_index=total_rules,
                rule_count=total_rules,
                processed_records=idx,
                total_records=total_records,
                summary_patch={
                    "processed_records": idx,
                    "total_records": total_records,
                    "completed_cases": completed_cases,
                    "failed_cases": idx - completed_cases,
                },
            )

    raise_if_cancelled()
    accounting = reconcile_batch_accounting(
        batch_items=all_items,
        batch_failures=all_failed_records,
        expected_rules=rule_ids,
        execution_rule_count=len(rule_ids),
        customer_rule_count=len(rule_ids),
    )
    failed_count = total_records - completed_cases
    execution_status = (
        "completed"
        if failed_count == 0
        else ("partial_failed" if completed_cases > 0 else "failed")
    )
    summary = {
        **accounting.as_summary_counts(),
        "total_records": total_records,
        "processed_records": total_records,
        "rule_count": total_rules,
        "success_count": completed_cases,
        "failed_count": failed_count,
        "execution_status": execution_status,
        "inpatient_source_mode": INPATIENT_SOURCE_MODE,
        "source_id": _safe_str(snapshot.get("source_id"), default=source_id),
        "inpatient_roster_batch_id": _safe_str(snapshot.get("batch_id")) or expected_batch_id,
        "inpatient_roster_sha256": _safe_str(snapshot.get("sha256")) or expected_sha256,
        "inpatient_roster_observed_at": _safe_str(snapshot.get("observed_at")) or None,
        "trial_only": not allow_verified,
        "usage": {
            "llm_call_count": total_llm_calls,
            "total_tokens": total_tokens,
        },
        "cache_summary": {
            "enabled": cache is not None,
            "hits": total_cache_hits,
            "misses": total_cache_misses,
        },
        "finished_at": datetime.now(_SHANGHAI).replace(microsecond=0).isoformat(),
    }

    # 已执行分片即使全部失败，也须经同一交付校验落账并保留失败明细。
    error_msg = None
    if failed_count:
        error_msg = (
            f"inpatient_running_shard_all_failed:{failed_count}"
            if not completed_cases
            else f"inpatient_running_shard_partial_failed:{failed_count}/{total_records}"
        )
    saved = workspace.complete_batch_job(
        job_id=job_id,
        **attempt_kwargs,
        summary=summary,
        items=all_items,
        failed_records=all_failed_records,
        error_message=error_msg,
    )
    if saved is False:
        raise QCJobCancelled("运行质控任务已取消或执行权已变更")

    sync_res = sync_completed_workspace_running_job(
        workspace,
        job_id=job_id,
        summary=summary,
        items=all_items,
        failed_records=all_failed_records,
        error_message=error_msg,
    )
    return {
        "job_id": job_id,
        "execution_status": execution_status,
        "completed_cases": completed_cases,
        "failed_cases": failed_count,
        "item_count": len(all_items),
        "sync_result": sync_res,
    }


__all__ = [
    "INPATIENT_SOURCE_MODE",
    "collect_inpatient_roster_admission_records",
    "execute_inpatient_roster_running_shard",
    "is_inpatient_roster_job_filters",
]
