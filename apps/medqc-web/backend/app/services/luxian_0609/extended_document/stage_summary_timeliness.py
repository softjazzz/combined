"""客户09299：冻结住院范围内阶段小结及交接/转科替代的30天循环。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import re
from typing import Any, Mapping, Sequence

from ...material_review import material_review_active, submitted_sample_has_sources
from .continuity_document import continuity_document_issue
from ..affirmative_applicability_evidence import affirmative_row_validity_issue
from ..basic_timeliness_facts import (
    AdmissionAnchorState,
    extract_admission_anchor,
    parse_authoritative_datetime,
)
from ..positive_evidence_admission import document_content_integrity_issue, document_validity_issue
from ..source_evidence_reader import authoritative_document_time_value

RULE_ID = "LX0609-10-04-01"
_PERIOD = timedelta(days=30)
_TITLES = {
    "summary_record": frozenset({"阶段小结"}),
    "handoff_record": frozenset({"交班记录", "交接班记录"}),
    "handover_record": frozenset({"接班记录", "交接班记录"}),
    "transfer_in_record": frozenset({"转入记录", "转科记录"}),
    "transfer_out_record": frozenset({"转出记录", "转科记录"}),
}


@dataclass(frozen=True)
class StageSummaryOutcome:
    final_state: str
    reason_code: str
    display_facts: Mapping[str, Any] | None = None
    document_refs: tuple[Mapping[str, str], ...] = ()
    consumed_rows: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    anchor_source: str = ""


def _gap(reason: str) -> StageSummaryOutcome:
    return StageSummaryOutcome("data_gap", reason)


def _unmatched_deadlines(start: datetime, end: datetime, events: Sequence[datetime]) -> tuple[datetime, ...] | None:
    """迟到文书只重启下一周期，不能删除已经超期的周期。"""
    anchor = start
    missed: list[datetime] = []
    for event in (*events, end):
        while event - anchor > _PERIOD:
            anchor += _PERIOD
            missed.append(anchor)
            if len(missed) > 100:
                return None
        anchor = event
    return tuple(missed)


def evaluate_stage_summary_timeliness(
    *, registration_rows: Sequence[Mapping[str, Any]], admission_rows: Sequence[Mapping[str, Any]],
    document_rows: Mapping[str, Sequence[Mapping[str, Any]]], horizon_rows: Sequence[Mapping[str, Any]],
    source_error: str = "", document_error: str = "",
    sources_proven: bool = False,
) -> StageSummaryOutcome:
    """先由实际住院区间确定是否需要核对阶段小结，再按周期核对可见文书。"""
    if source_error:
        return _gap(source_error)
    anchor = extract_admission_anchor(registration_rows=registration_rows,
        admission_rows=admission_rows, discharge_rows=(), allow_date_fallback=False)
    if anchor.state is AdmissionAnchorState.CONFLICT:
        return _gap("authoritative_time_conflict")
    if anchor.state is not AdmissionAnchorState.EXACT:
        return _gap("authoritative_time_missing")
    start = anchor.anchor_time
    if material_review_active():
        # 按来源优先级选择锚点，但不能用作废登记或互相矛盾的入院时间证明短住院。
        for source, rows in (("inpat_registration", registration_rows), ("admission_record", admission_rows)):
            for row in rows:
                values = [row[key] for key in ("admission_datetime", "admission_time")
                          if row.get(key) is not None and str(row[key]).strip()]
                if not values:
                    continue
                issue = affirmative_row_validity_issue(row, source_key=source)
                if issue == "truncated":
                    return _gap("source_truncated")
                if issue:
                    return _gap("required_field_missing")
                for value in values:
                    time = parse_authoritative_datetime(value)
                    if time is None:
                        return _gap("authoritative_time_missing")
                    if time != start:
                        return _gap("authoritative_time_conflict")
    if len(horizon_rows) != 1:
        return _gap("authoritative_time_missing" if not horizon_rows else "authoritative_time_conflict")
    horizon = horizon_rows[0]
    if horizon.get("basis") not in {"discharge_date", "evaluation_as_of"}:
        return _gap("authoritative_time_missing")
    raw_time = horizon.get("horizon_datetime")
    exact_end = parse_authoritative_datetime(raw_time)
    if raw_time is not None and str(raw_time).strip() and exact_end is None:
        return _gap("authoritative_time_missing")
    raw_date = horizon.get("horizon_date")
    try:
        end_date = date.fromisoformat(str(raw_date)) if raw_date else None
    except ValueError:
        return _gap("authoritative_time_missing")
    if exact_end is not None:
        if end_date is not None and exact_end.date() != end_date:
            return _gap("authoritative_time_conflict")
        end_date = exact_end.date()
        lower = upper = exact_end
    elif end_date is not None:
        # 冻结运行日期不具有具体时刻，仅当整日区间内结论一致才交付。
        lower = datetime.combine(end_date, datetime.min.time())
        upper = lower + timedelta(days=1) - timedelta(microseconds=1)
    else:
        return _gap("authoritative_time_missing")
    if upper < start:
        return _gap("authoritative_time_conflict")
    if lower < start:
        lower = start

    events: list[tuple[datetime, str, str]] = []
    consumed: dict[tuple[datetime, str, str], Mapping[str, Any]] = {}
    # 即便按最晚可能终点仍不满一个周期，不需要小结、交接班或转科表。
    short_stay = material_review_active() and upper - start <= _PERIOD
    # 已见独立替代记录可以证明周期达标。读取失败不能反推本周期缺小结。
    if document_error and not short_stay and not (
        material_review_active() and document_error == "source_unavailable"
    ):
        return _gap(document_error)
    for source, titles in (() if short_stay else _TITLES.items()):
        # 已知未来材料不参与正文、版本冲突或替代判断；未知时刻仍须校验。
        visible = tuple(
            (row, clock) for row in document_rows.get(source, ())
            if row.get("validation_material_state") not in {"held", "version_review"}
            if (clock := parse_authoritative_datetime(authoritative_document_time_value(row))) is None
            or clock <= upper
        )
        rows = tuple(row for row, _ in visible)
        for row, clock in visible:
            title = re.sub(r"\s+", "", str(row.get("document_title") or ""))
            body = str(row.get("record_content") or "").strip()
            if not title and body:
                return _gap("required_field_missing")
            if title not in titles:
                continue
            if not body:
                return _gap("required_field_missing")
            if document_content_integrity_issue(row):
                return _gap("source_truncated")
            if document_validity_issue(row):
                return _gap("required_field_missing")
            if material_review_active() and (issue := continuity_document_issue(row)):
                return _gap(issue)
            if clock is None:
                return _gap("authoritative_time_missing")
            if clock < start:
                return _gap("authoritative_time_conflict")
            document_id = str(row.get("document_id") or "").strip()
            if not document_id:
                return _gap("required_field_missing")
            if any(str(other.get("document_id") or "").strip() == document_id and dict(other) != dict(row)
                   for other in rows):
                return _gap("authoritative_time_conflict")
            events.append((clock, source, document_id))
            consumed[(clock, source, document_id)] = row
    events = sorted(set(events))
    if len(events) > 100:
        return _gap("candidate_scope_incomplete")
    # 先算两个可能截止点各自没有对应文书的周期，不在区间计算里判定违规。
    low = _unmatched_deadlines(start, lower, [clock for clock, _, _ in events if clock <= lower])
    high = _unmatched_deadlines(start, upper, [clock for clock, _, _ in events])
    if low is None or high is None:
        return _gap("candidate_scope_incomplete")
    if low and document_error:
        return _gap(document_error)
    # 只核对已证完整覆盖（登记副本或 CDM 合法覆盖证明）下的超期/缺失阶段小结。
    # 漏读替代来源、覆盖未证、过滤了未定版本或存在非目标标题时，不能用本次未见证明缺写。
    observed_delay = False
    if low:
        if material_review_active() and events and low == high and submitted_sample_has_sources(*_TITLES):
            from ... import case_material_snapshot as material

            frozen = material.current()["tables"]
            observed_delay = (
                all(len(frozen[k]) == len(document_rows.get(k, ())) for k in _TITLES)
                and sum(len(frozen[k]) for k in _TITLES) == len(events)
                and all(
                    next((source for clock, source, _ in events if clock > deadline), None) == "summary_record"
                    for deadline in low
                )
            )
        elif material_review_active() and sources_proven and low == high:
            observed_delay = bool(events) and all(
                next((source for clock, source, _ in events if clock > deadline), None) == "summary_record"
                for deadline in low
            )
        proven_missing = material_review_active() and sources_proven and low == high
        status = "data_gap" if material_review_active() and not (observed_delay or proven_missing) else "non_compliant"
    elif high or lower - start <= _PERIOD < upper - start:
        return _gap("authoritative_time_missing")
    else:
        status = "not_applicable" if upper - start <= _PERIOD else "compliant"
    missed = low or high
    facts = {
        "verification_kind": "stage_summary_interval_check",
        "admission_time": start.isoformat(sep=" "),
        "evaluation_time": exact_end.isoformat(sep=" ") if exact_end is not None else None,
        "evaluation_date": end_date.isoformat(), "threshold_days": 30,
        "summary_times": [clock.isoformat(sep=" ") for clock, source, _ in events if source == "summary_record"],
        "substitute_times": [clock.isoformat(sep=" ") for clock, source, _ in events if source != "summary_record"],
        "overdue_deadlines": [clock.isoformat(sep=" ") for clock in missed],
    }
    return StageSummaryOutcome(status, {
        "data_gap": "candidate_scope_incomplete",
        "compliant": "requirement_satisfied",
        "non_compliant": "threshold_exceeded" if observed_delay else "required_document_missing",
        "not_applicable": "trigger_absent_complete",
    }[status], None if status == "data_gap" else facts,
        tuple({"source_type": source, "source_document_id": document_id}
                           for _, source, document_id in events),
        tuple((event[1], consumed[event]) for event in events),
        anchor_source=anchor.source_key or "")
