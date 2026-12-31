"""运行病历质控每日正式批次选择共享策略（A1 唯一权威封装）。

直接复用 ``running_qc_analytics.select_official_daily_batches()``，统一供工作台、追踪、
历史快照与统计分析消费，消除各入口各自取首个定时任务导致的口径分裂：
- 按 ``(source_id, institute_id, qc_date)`` 确定唯一正式批次；
- 严禁后续 ``failed`` 定时重试覆盖已有 ``completed`` / ``partial_failed`` 正式批次（T09）；
- 将 ``latest_scheduled_attempt``（含失败重试状态/时间/job_id）与正式批次分离输出；
- 保留同日多机构各自独立正式批次（T14）；
- 仅有手动复查、无凌晨定时任务的日期不伪装成正式日批（T15）；
- 严格隔离正式（is_trial=False）与试评（is_trial=True）批次（T23）。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from .running_qc_analytics import select_official_daily_batches


def _safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _run_sort_key(run: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        _safe_str(run.get("finished_at") or run.get("updated_at") or run.get("started_at")),
        _safe_str(run.get("started_at")),
        _safe_str(run.get("id")),
    )


def _is_scheduled_run(run: Mapping[str, Any]) -> bool:
    trig = _safe_str(run.get("trigger_mode")).lower()
    summary = run.get("summary") if isinstance(run.get("summary"), Mapping) else {}
    role = _safe_str(summary.get("batch_role")).lower()
    return trig == "scheduled" or role in {"official", "retry"}


def _is_manual_run(run: Mapping[str, Any]) -> bool:
    trig = _safe_str(run.get("trigger_mode")).lower()
    summary = run.get("summary") if isinstance(run.get("summary"), Mapping) else {}
    role = _safe_str(summary.get("batch_role")).lower()
    return trig == "manual" or role == "supplemental"


def project_official_batch_summary(run: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """将正式日批记录投影为前端与接口统一的稳定摘要结构。"""
    if not isinstance(run, Mapping):
        return None
    batch_job_id = _safe_str(run.get("batch_job_id")) or None
    return {
        "run_id": _safe_str(run.get("id")),
        "job_id": batch_job_id,
        "batch_job_id": batch_job_id,
        "qc_date": _safe_str(run.get("qc_date"))[:10],
        "task_status": _safe_str(run.get("task_status"), default="completed"),
        "trigger_mode": _safe_str(run.get("trigger_mode"), default="scheduled"),
        "evaluation_cutoff": _safe_str(run.get("evaluation_cutoff")),
        "finished_at": _safe_str(run.get("finished_at") or run.get("updated_at")) or None,
        "institute_id": _safe_str(run.get("institute_id")),
        "is_trial": bool(run.get("is_trial")),
    }


def project_scheduled_attempt_summary(
    attempt: Optional[Mapping[str, Any]],
    *,
    official_run: Optional[Mapping[str, Any]],
) -> Optional[dict[str, Any]]:
    """将最近一次定时尝试投影为独立状态，绝不覆盖正式批次口径。"""
    if not isinstance(attempt, Mapping):
        return None
    attempt_id = _safe_str(attempt.get("id"))
    official_id = _safe_str(official_run.get("id")) if isinstance(official_run, Mapping) else ""
    batch_job_id = _safe_str(attempt.get("batch_job_id")) or None
    warnings = attempt.get("data_warnings") if isinstance(attempt.get("data_warnings"), list) else []
    summary = attempt.get("summary") if isinstance(attempt.get("summary"), Mapping) else {}
    err_summary = (
        _safe_str(summary.get("error_message") or summary.get("error"))
        or (str(warnings[0]).strip() if warnings else "")
        or None
    )
    return {
        "run_id": attempt_id,
        "job_id": batch_job_id,
        "batch_job_id": batch_job_id,
        "qc_date": _safe_str(attempt.get("qc_date"))[:10],
        "task_status": _safe_str(attempt.get("task_status"), default="unknown"),
        "attempted_at": _safe_str(
            attempt.get("finished_at") or attempt.get("updated_at") or attempt.get("started_at")
        )
        or None,
        "is_official_batch": bool(official_id and attempt_id == official_id),
        "overrode_official_batch": False,
        "error_summary": err_summary,
        "institute_id": _safe_str(attempt.get("institute_id")),
    }


@dataclass(frozen=True)
class DailyBatchSelection:
    """单次查询解析得到的目标质控日正式批次、重试尝试与同日手动复查集合。"""

    qc_date: Optional[str]
    has_official_daily_batch: bool
    official_runs_by_institute: dict[str, dict[str, Any]]
    primary_official_run: Optional[dict[str, Any]]
    latest_scheduled_attempts_by_institute: dict[str, dict[str, Any]]
    latest_scheduled_attempt: Optional[dict[str, Any]]
    has_failed_scheduled_retry: bool
    manual_runs_by_institute: dict[str, list[dict[str, Any]]]
    all_manual_runs_for_date: list[dict[str, Any]]
    available_dates: list[str]
    available_official_dates: list[str]
    annotated_tasks: list[dict[str, Any]]


def resolve_daily_batch_selection(
    runs: Sequence[Mapping[str, Any]],
    *,
    source_id: Optional[str] = None,
    institute_id: Optional[str] = None,
    qc_date: Optional[str] = None,
) -> DailyBatchSelection:
    """统一按 (source_id, institute_id, qc_date) 解析当日正式批次与最近尝试。"""
    norm_source = _safe_str(source_id)
    norm_inst = _safe_str(institute_id)
    requested_date = _safe_str(qc_date)[:10] if qc_date else None

    scoped_runs: list[dict[str, Any]] = []
    for raw in runs:
        if not isinstance(raw, Mapping):
            continue
        r_src = _safe_str(raw.get("source_id"))
        r_inst = _safe_str(raw.get("institute_id"))
        r_date = _safe_str(raw.get("qc_date"))[:10]
        if not r_date:
            continue
        if norm_source and r_src and r_src != norm_source:
            continue
        if norm_inst and r_inst != norm_inst:
            continue
        scoped_runs.append(dict(raw))

    # 直接复用 running_qc_analytics.select_official_daily_batches() 作为唯一权威裁决器
    official_by_scope, annotated_tasks = select_official_daily_batches(scoped_runs)

    # 统一按 (institute_id, qc_date) 索引正式批次，不假设 official_by_scope 的键恒为 qc_date
    official_by_inst_date: dict[tuple[str, str], dict[str, Any]] = {}
    for run in official_by_scope.values():
        r_inst = _safe_str(run.get("institute_id"))
        r_date = _safe_str(run.get("qc_date"))[:10]
        if r_date:
            official_by_inst_date[(r_inst, r_date)] = run

    scheduled_by_inst_date: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    manual_by_inst_date: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    all_dates_set: set[str] = set()
    official_dates_set: set[str] = set()

    for run in scoped_runs:
        r_inst = _safe_str(run.get("institute_id"))
        r_date = _safe_str(run.get("qc_date"))[:10]
        all_dates_set.add(r_date)
        if _is_scheduled_run(run):
            scheduled_by_inst_date[(r_inst, r_date)].append(run)
        elif _is_manual_run(run):
            manual_by_inst_date[(r_inst, r_date)].append(run)

    for _inst, r_date in official_by_inst_date.keys():
        official_dates_set.add(r_date)

    available_official_dates = sorted(official_dates_set, reverse=True)
    # 可选日期优先展示有正式日批的日期，若存在仅有手动复查的历史日期也保留可见性但默认不优先选中
    available_dates = sorted(all_dates_set, reverse=True)

    # 默认（qc_date=None）优先锚定最新一个存在凌晨正式批次的业务日，绝不让纯手动日冒充正式日批（T15）
    if requested_date:
        target_date: Optional[str] = requested_date
    elif available_official_dates:
        target_date = available_official_dates[0]
    elif available_dates:
        target_date = available_dates[0]
    else:
        target_date = None

    official_runs_by_inst: dict[str, dict[str, Any]] = {}
    latest_sched_by_inst: dict[str, dict[str, Any]] = {}
    manual_runs_by_inst: dict[str, list[dict[str, Any]]] = {}
    all_manual_for_date: list[dict[str, Any]] = []

    if target_date:
        for (r_inst, r_date), run in official_by_inst_date.items():
            if r_date == target_date:
                official_runs_by_inst[r_inst] = run

        for (r_inst, r_date), sched_list in scheduled_by_inst_date.items():
            if r_date == target_date and sched_list:
                official = official_runs_by_inst.get(r_inst)
                # 仅在同正式/试评口径内比较最近定时尝试，禁止试评失败污染正式批次重试提示
                if official is not None:
                    same_cohort_sched = [
                        r
                        for r in sched_list
                        if bool(r.get("is_trial")) == bool(official.get("is_trial"))
                    ]
                    candidate_sched = same_cohort_sched or sched_list
                else:
                    candidate_sched = sched_list
                sorted_sched = sorted(candidate_sched, key=_run_sort_key, reverse=True)
                latest_sched_by_inst[r_inst] = sorted_sched[0]

        for (r_inst, r_date), man_list in manual_by_inst_date.items():
            if r_date == target_date and man_list:
                sorted_man = sorted(man_list, key=_run_sort_key, reverse=True)
                manual_runs_by_inst[r_inst] = sorted_man
                all_manual_for_date.extend(sorted_man)
        all_manual_for_date.sort(key=_run_sort_key, reverse=True)

    # 主正式批次（单机构时即唯一正式批次；多机构时按最新时间选主元用于顶部展示，同时保留各机构独立映射）
    primary_official: Optional[dict[str, Any]] = None
    if official_runs_by_inst:
        primary_official = sorted(
            official_runs_by_inst.values(),
            key=_run_sort_key,
            reverse=True,
        )[0]

    # 判断是否存在“后续定时重试失败但保留原有效正式批次”（T09）
    has_failed_retry = False
    failed_retry_candidates: list[tuple[dict[str, Any], Optional[dict[str, Any]]]] = []
    for r_inst, attempt in latest_sched_by_inst.items():
        official = official_runs_by_inst.get(r_inst)
        attempt_status = _safe_str(attempt.get("task_status")).lower()
        official_status = _safe_str((official or {}).get("task_status")).lower()
        if (
            official is not None
            and bool(attempt.get("is_trial")) == bool(official.get("is_trial"))
            and _safe_str(attempt.get("id")) != _safe_str(official.get("id"))
            and official_status in {"completed", "partial_failed"}
            and attempt_status == "failed"
            and _run_sort_key(attempt) >= _run_sort_key(official)
        ):
            has_failed_retry = True
            failed_retry_candidates.append((attempt, official))

    latest_attempt_summary: Optional[dict[str, Any]] = None
    if failed_retry_candidates:
        failed_retry_candidates.sort(key=lambda pair: _run_sort_key(pair[0]), reverse=True)
        top_attempt, top_official = failed_retry_candidates[0]
        latest_attempt_summary = project_scheduled_attempt_summary(
            top_attempt, official_run=top_official
        )
    elif latest_sched_by_inst:
        top_attempt = sorted(latest_sched_by_inst.values(), key=_run_sort_key, reverse=True)[0]
        top_official = official_runs_by_inst.get(_safe_str(top_attempt.get("institute_id")))
        latest_attempt_summary = project_scheduled_attempt_summary(
            top_attempt, official_run=top_official
        )

    return DailyBatchSelection(
        qc_date=target_date,
        has_official_daily_batch=bool(official_runs_by_inst),
        official_runs_by_institute=official_runs_by_inst,
        primary_official_run=primary_official,
        latest_scheduled_attempts_by_institute=latest_sched_by_inst,
        latest_scheduled_attempt=latest_attempt_summary,
        has_failed_scheduled_retry=has_failed_retry,
        manual_runs_by_institute=manual_runs_by_inst,
        all_manual_runs_for_date=all_manual_for_date,
        available_dates=available_dates,
        available_official_dates=available_official_dates,
        annotated_tasks=annotated_tasks,
    )


__all__ = [
    "DailyBatchSelection",
    "project_official_batch_summary",
    "project_scheduled_attempt_summary",
    "resolve_daily_batch_selection",
]
