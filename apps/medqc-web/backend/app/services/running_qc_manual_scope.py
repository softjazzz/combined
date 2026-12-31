"""运行手动复查按病例继承定时任务的已评价范围，并独立投影规则级反馈。"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence


_SHANGHAI = timezone(timedelta(hours=8))
CaseKey = tuple[str, str, str]
ScopeIndex = dict[tuple[CaseKey, bool], list[tuple[datetime, tuple[str, ...]]]]
_STATUS_COUNTS = ("technical_error_rule_count", "data_gap_rule_count")
_RULE_COUNTS = ("evaluated_rule_count", "uncovered_rule_count", *_STATUS_COUNTS)


def _cutoff(value: object, day: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    local = parsed.astimezone(_SHANGHAI) if parsed.tzinfo else parsed.replace(tzinfo=_SHANGHAI)
    return local if local.date().isoformat() == day else None


def _snapshot_rule_ids(case: Mapping[str, Any]) -> tuple[str, ...]:
    outcomes = case.get("rule_outcomes")
    raw = (
        [item.get("rule_id") if isinstance(item, Mapping) else None for item in outcomes]
        if isinstance(outcomes, list) and outcomes else case.get("evaluated_rule_ids")
    )
    if not isinstance(raw, list) or not raw or not all(isinstance(r, str) and r.strip() for r in raw):
        return ()
    ids = tuple(dict.fromkeys(r.strip().upper() for r in raw))
    if case.get("evaluated_rule_count", len(ids)) != len(ids):
        return ()
    return ids


def index_scheduled_scopes(
    runs: Sequence[Mapping[str, Any]], source_id: str, requested: set[CaseKey],
) -> ScopeIndex:
    """仅取同一住院在有效定时任务中的逐例范围。混合任务的试评标记以病例为准。"""
    index: ScopeIndex = defaultdict(list)
    # 同一业务日按既有批次选择顺序优先使用最后完成的有效批次。
    for run in sorted(runs, key=lambda r: (
        str(r.get("qc_date")), str(r.get("finished_at") or r.get("updated_at") or r.get("started_at")),
        str(r.get("started_at")), str(r.get("id")),
    ), reverse=True):
        if (run.get("trigger_mode") != "scheduled" or run.get("source_id") != source_id
                or run.get("task_status") not in {"completed", "partial_failed"}):
            continue
        day = str(run.get("qc_date"))
        cutoff = _cutoff(run.get("evaluation_cutoff"), day)
        if cutoff is None:
            continue
        for case in (run.get("summary") or {}).get("case_snapshots") or ():
            if not isinstance(case, Mapping):
                continue
            key = (case.get("institute_id"), case.get("patient_id"), case.get("visit_id"))
            if key not in requested or key[0] != run.get("institute_id"):
                continue
            trial = case.get("is_trial")
            if (not isinstance(trial, bool) or (not trial and run.get("is_trial"))
                    or case.get("source_id", source_id) != source_id or case.get("qc_date", day) != day
                    or case.get("qc_execution_status", case.get("qc_status")) != "completed"
                    or case.get("should_qc") is False
                    or _cutoff(case.get("evaluation_cutoff", cutoff), day) != cutoff):
                continue
            ids = _snapshot_rule_ids(case)
            if ids:
                index[(key, trial)].append((cutoff, ids))
    return index


def rule_feedback(case: Mapping[str, Any], *, restricted: bool) -> dict[str, Any]:
    # 仅取既有规则标题。受限视角首查和重放均不返回异常规则或底层错误文本。
    labels = case.get("technical_error_labels")
    if not restricted and isinstance(case.get("rule_outcomes"), list):
        labels = [
            str(item.get("rule_name") or item["rule_id"])
            for item in case["rule_outcomes"]
            if isinstance(item, Mapping) and item.get("business_status_code") == "S07" and item.get("rule_id")
        ]
    return {
        "technical_error_labels": None if restricted else labels,
        "rule_scope_source": case.get("rule_scope_source"),
        "original_rule_count": case.get("original_rule_count"),
        **{k: None if restricted and k in _STATUS_COUNTS else case.get(k) for k in _RULE_COUNTS},
    }


def project_manual_feedback(payload: dict[str, Any], *, restricted: bool) -> dict[str, Any]:
    """首次、补齐与幂等重放共用。规则级计数仅针对确有回执的病例，旧批次缺证不补零。"""
    rows = []
    for case in payload.get("executed_cases") or []:
        row = {**case, **rule_feedback(case, restricted=restricted)}
        if restricted and isinstance(case.get("counts"), Mapping):
            row["counts"] = {**case["counts"], "unverifiable_issues": 0}
        rows.append(row)
    result = {**payload, "executed_cases": rows, "results": rows}
    for field in _RULE_COUNTS:
        known = rows and len(rows) == payload.get("completed_count") and all(r[field] is not None for r in rows)
        result[field] = sum(r[field] for r in rows) if known else None
    return result
