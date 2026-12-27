"""LX0609-10-01-01 经治医师变更交接记录的确定性关联。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import ceil
from typing import Any, Collection, Mapping, Sequence

from ...material_review import material_review_active
from .continuity_document import continuity_document_issue
from .physician_handoff_llm import CANONICAL_ROUTINE_DAILY_TITLE
from ..positive_evidence_admission import document_validity_issue, usable_documents
from .shared import _clean, _parse_datetime, _row_time
from ..evaluation_horizon import after_frozen_horizon, frozen_window_is_mature
from app.services.document_assembly.signatures import course_physician_signatures


_PHYSICIAN_CHANGE_ORDER_PATTERN = re.compile(
    r"(?:经治|主管|管床)(?:医师|医生)(?:发生)?变更"
    r"|(?:变更|更换|调整)(?:经治|主管|管床)(?:医师|医生)"
    r"|(?:经治|主管|管床)(?:医师|医生)交接"
    r"|交接班医嘱|患者交接班"
)
# shift_time 与 change_time 允许合理临床窗口偏差（不再要求精确秒等）
_SHIFT_TIME_MATCH_TOLERANCE_SECONDS = 43200  # 12 小时
MISSING_CHANGE_BASIS_LABEL = "缺少经治医师变更依据"


@dataclass(frozen=True)
class PhysicianHandoffOutcome:
    final_state: str
    reason_code: str
    change_source_key: str
    display_facts: Mapping[str, Any] | None = None
    pending_change_rows: tuple[Mapping[str, Any], ...] = ()
    pending_binding_facts: Mapping[str, Any] | None = None
    detail_note: str = ""


def _document_refs(
    source_rows: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for source_type, rows in source_rows:
        for row in rows:
            document_id = _clean(row.get("document_id") or row.get("id"))
            ref_key = (source_type, document_id)
            if not document_id or ref_key in seen:
                continue
            seen.add(ref_key)
            refs.append(
                {
                    "source_type": source_type,
                    "source_document_id": document_id,
                }
            )
            if len(refs) >= 8:
                return refs
    return refs


def _shift_time(row: Mapping[str, Any]) -> datetime | None:
    """返回交接班所属变更事件的时间，不以书写时间代替。"""

    return _parse_datetime(row.get("shift_time"))


def _handoff_record_time(
    row: Mapping[str, Any], *, field: str
) -> datetime | None:
    """返回交班/接班业务完成时间，缺失时才回退文书书写时间。"""

    raw_value = row.get(field)
    if _clean(raw_value):
        # 显式业务时间解析失败时不能偷偷消费 record_time，避免时间字段错位。
        return _parse_datetime(raw_value)
    return _row_time(row)


def _evaluate_explicit_order_events(
    *,
    change_times: Sequence[datetime],
    handoff_rows: Sequence[Mapping[str, Any]],
    handover_rows: Sequence[Mapping[str, Any]],
) -> tuple[str, str, dict[str, Any]]:
    """无医师身份的医嘱回退只接受相同精确班次时间的一对一关联。"""

    ordered_change_times = tuple(sorted(change_times))
    all_refs = _document_refs(
        (
            ("handoff_record", handoff_rows),
            ("handover_record", handover_rows),
        )
    )
    change_rows = tuple(
        {
            "change_datetime": value.isoformat(sep=" "),
            "old_physician_name": "__shared_shift__",
            "new_physician_name": "__shared_shift__",
        }
        for value in ordered_change_times
    )
    normalized_handoffs = tuple(
        {**row, "handoff_doctor": "__shared_shift__"} for row in handoff_rows
    )
    normalized_handovers = tuple(
        {**row, "handover_doctor": "__shared_shift__"} for row in handover_rows
    )
    final_state, reason_code, facts = _evaluate_structured_change_events(
        change_rows=change_rows,
        handoff_rows=normalized_handoffs,
        handover_rows=normalized_handovers,
    )
    if final_state != "non_compliant":
        return final_state, reason_code, facts
    if not handoff_rows or not handover_rows:
        return final_state, reason_code, facts
    if facts.get("handoff_times") and facts.get("handover_times"):
        return final_state, reason_code, facts
    event_items = facts.get("events")
    if isinstance(event_items, Sequence) and not isinstance(event_items, (str, bytes)):
        matched_handoffs = sum(
            1 for item in event_items if isinstance(item, Mapping) and item.get("handoff_time")
        )
        matched_handovers = sum(
            1 for item in event_items if isinstance(item, Mapping) and item.get("handover_time")
        )
        if matched_handoffs == len(handoff_rows) and matched_handovers == len(handover_rows):
            return final_state, reason_code, facts
    return (
        "data_gap",
        "association_failed",
        {
            "failure_kind": "physician_handoff_association_failed",
            "change_event_count": len(ordered_change_times),
            "change_times": [
                value.isoformat(sep=" ") for value in ordered_change_times
            ],
            "handoff_record_count": len(handoff_rows),
            "handoff_times": [
                value.isoformat(sep=" ")
                for row in handoff_rows
                if (value := _handoff_record_time(row, field="handoff_time")) is not None
            ],
            "handover_record_count": len(handover_rows),
            "handover_times": [
                value.isoformat(sep=" ")
                for row in handover_rows
                if (value := _handoff_record_time(row, field="handover_time")) is not None
            ],
            "handover_threshold_hours": 24,
            "source_document_refs": all_refs,
        },
    )


_SIGNATURE_LABEL_PATTERN = re.compile(r"(?:医师|医生)签名\s*[:：]")


def _is_blank_course(row: Mapping[str, Any]) -> bool:
    body = _SIGNATURE_LABEL_PATTERN.sub("", _clean(row.get("record_content")))
    return not body.strip() and not course_physician_signatures(row)


def collect_ambiguous_daily_course_candidates(
    *,
    physician_change_rows: Sequence[Mapping[str, Any]],
    nondrug_order_rows: Sequence[Mapping[str, Any]],
    daily_course_rows: Sequence[Mapping[str, Any]],
    daily_course_error: str,
) -> tuple[tuple[int, Mapping[str, Any]], ...]:
    """已废除病程签名序列推断经治变更；保留空返回兼容旧调用签名。"""
    return ()


def routine_daily_course_rows(
    daily_course_rows: Sequence[Mapping[str, Any]],
    *,
    excluded_non_routine_indices: Collection[int] = (),
) -> tuple[Mapping[str, Any], ...]:
    """返回非空日常病程行（不再依赖标题黑名单与签名推断）。"""
    excluded = frozenset(excluded_non_routine_indices)
    return tuple(
        row
        for index, row in enumerate(daily_course_rows)
        if index not in excluded and not _is_blank_course(row)
    )


def sample_has_stable_daily_signatures(
    materials,
    *,
    excluded_non_routine_indices: Collection[int] = (),
) -> bool:
    """U1 红线：病程签名一致或不同均不能证明未发生/已发生经治医师变更，固定返回 False。"""
    return False


def _evaluate_derived_change_events(
    *,
    change_rows: Sequence[Mapping[str, Any]],
    handoff_rows: Sequence[Mapping[str, Any]],
    handover_rows: Sequence[Mapping[str, Any]],
) -> tuple[str, str, dict[str, Any]]:
    """按签名推导时间，为每次变更选择身份相符且时间最近的交接文书。"""

    normalized_handoffs: list[Mapping[str, Any]] = []
    normalized_handovers: list[Mapping[str, Any]] = []
    for rows, field in (
        (handoff_rows, "handoff_time"),
        (handover_rows, "handover_time"),
    ):
        if any(_handoff_record_time(row, field=field) is None for row in rows):
            return (
                "data_gap",
                "authoritative_time_missing",
                {
                    "failure_kind": "physician_handoff_record_time_missing",
                    "change_event_count": len(change_rows),
                    "handoff_record_count": len(handoff_rows),
                    "handover_record_count": len(handover_rows),
                    "handover_threshold_hours": 24,
                    "source_document_refs": _document_refs(
                        (("handoff_record", handoff_rows), ("handover_record", handover_rows))
                    ),
                },
            )

    ordered_changes = tuple(
        sorted(change_rows, key=lambda row: _parse_datetime(row.get("change_datetime")) or datetime.min)
    )
    for position, change_row in enumerate(ordered_changes):
        change_time = _parse_datetime(change_row.get("change_datetime"))
        assert change_time is not None
        previous_change_time = (
            _parse_datetime(ordered_changes[position - 1].get("change_datetime"))
            if position
            else None
        )
        next_change_time = (
            _parse_datetime(ordered_changes[position + 1].get("change_datetime"))
            if position + 1 < len(ordered_changes)
            else None
        )
        old_physicians = _identity_tokens(change_row, _OLD_PHYSICIAN_FIELDS)
        new_physicians = _identity_tokens(change_row, _NEW_PHYSICIAN_FIELDS)
        handoff_candidates = [
            row
            for row in handoff_rows
            if _handoff_identity_tokens(row, _HANDOFF_PHYSICIAN_FIELDS).intersection(old_physicians)
            and (record_time := _handoff_record_time(row, field="handoff_time")) is not None
            and (previous_change_time is None or record_time >= previous_change_time)
            and record_time <= change_time
        ]
        handover_candidates = [
            row
            for row in handover_rows
            if _handoff_identity_tokens(row, _HANDOVER_PHYSICIAN_FIELDS).intersection(new_physicians)
            and (record_time := _handoff_record_time(row, field="handover_time")) is not None
            and record_time >= change_time
            and (next_change_time is None or record_time < next_change_time)
        ]
        ambiguous_handoff_identity = any(
            not _handoff_identity_tokens(row, _HANDOFF_PHYSICIAN_FIELDS)
            and (record_time := _handoff_record_time(row, field="handoff_time")) is not None
            and (previous_change_time is None or record_time >= previous_change_time)
            and record_time <= change_time
            for row in handoff_rows
        )
        ambiguous_handover_identity = any(
            not _handoff_identity_tokens(row, _HANDOVER_PHYSICIAN_FIELDS)
            and (record_time := _handoff_record_time(row, field="handover_time")) is not None
            and record_time >= change_time
            and (next_change_time is None or record_time < next_change_time)
            for row in handover_rows
        )
        if (
            not handoff_candidates
            and ambiguous_handoff_identity
            or not handover_candidates
            and ambiguous_handover_identity
        ):
            return (
                "data_gap",
                "association_failed",
                {
                    "failure_kind": "physician_handoff_identity_missing",
                    "change_event_count": len(change_rows),
                    "change_times": [
                        _clean(row.get("change_datetime")) for row in ordered_changes
                    ],
                    "handoff_record_count": len(handoff_rows),
                    "handoff_times": [
                        value.isoformat(sep=" ")
                        for row in handoff_rows
                        if (value := _handoff_record_time(row, field="handoff_time"))
                        is not None
                    ],
                    "handover_record_count": len(handover_rows),
                    "handover_times": [
                        value.isoformat(sep=" ")
                        for row in handover_rows
                        if (value := _handoff_record_time(row, field="handover_time"))
                        is not None
                    ],
                    "handover_threshold_hours": 24,
                    "source_document_refs": _document_refs((
                        ("daily_course_record", change_rows),
                        ("handoff_record", handoff_rows),
                        ("handover_record", handover_rows),
                    )),
                },
            )
        if handoff_candidates:
            selected = max(
                handoff_candidates,
                key=lambda row: _handoff_record_time(row, field="handoff_time") or datetime.min,
            )
            normalized_handoffs.append({**selected, "shift_time": change_row["change_datetime"]})
        if handover_candidates:
            selected = min(
                handover_candidates,
                key=lambda row: _handoff_record_time(row, field="handover_time") or datetime.max,
            )
            normalized_handovers.append({**selected, "shift_time": change_row["change_datetime"]})

    state, reason, facts = _evaluate_structured_change_events(
        change_rows=change_rows,
        handoff_rows=tuple(normalized_handoffs),
        handover_rows=tuple(normalized_handovers),
    )
    facts["source_document_refs"] = _document_refs((
        ("daily_course_record", change_rows),
        ("handoff_record", normalized_handoffs),
        ("handover_record", normalized_handovers),
    ))
    return state, reason, facts


def _identity_tokens(
    row: Mapping[str, Any],
    fields: Sequence[str],
) -> frozenset[str]:
    return frozenset(
        value.casefold()
        for field in fields
        if (value := _clean(row.get(field)))
    )


def _handoff_identity_tokens(
    row: Mapping[str, Any],
    fields: Sequence[str],
) -> frozenset[str]:
    """交/接班医师身份优先读显式医师列，缺失时回退唯一无歧义的文书医师签名。"""
    explicit = _identity_tokens(row, fields)
    if explicit:
        return explicit
    signers = course_physician_signatures(row)
    if len(signers) == 1:
        return frozenset({signers[0].casefold()})
    return frozenset()


_OLD_PHYSICIAN_FIELDS = (
    "old_physician_id",
    "old_physician_name",
    "original_physician_id",
    "original_physician_name",
    "former_physician_id",
    "former_physician_name",
)
_NEW_PHYSICIAN_FIELDS = (
    "new_physician_id",
    "new_physician_name",
    "receiving_physician_id",
    "receiving_physician_name",
)
_HANDOFF_PHYSICIAN_FIELDS = (
    "handoff_doctor_id",
    "handoff_doctor",
    "handoff_physician_id",
    "handoff_physician_name",
)
_HANDOVER_PHYSICIAN_FIELDS = (
    "handover_doctor_id",
    "handover_doctor",
    "handover_physician_id",
    "handover_physician_name",
)


def _evaluate_structured_change_events(
    *,
    change_rows: Sequence[Mapping[str, Any]],
    handoff_rows: Sequence[Mapping[str, Any]],
    handover_rows: Sequence[Mapping[str, Any]],
) -> tuple[str, str, dict[str, Any]]:
    """按变更时间及原、新经治医师身份逐事件关联交接班文书。"""

    ordered_changes = tuple(
        sorted(
            (
                (_parse_datetime(row.get("change_datetime")), row)
                for row in change_rows
            ),
            key=lambda item: item[0] or datetime.min,
        )
    )
    change_times = tuple(item[0] for item in ordered_changes if item[0] is not None)
    all_refs = _document_refs(
        (
            ("handoff_record", handoff_rows),
            ("handover_record", handover_rows),
        )
    )
    handoff_data = tuple(
        (
            _shift_time(row),
            _handoff_record_time(row, field="handoff_time"),
            _handoff_identity_tokens(row, _HANDOFF_PHYSICIAN_FIELDS),
            row,
        )
        for row in handoff_rows
    )
    handover_data = tuple(
        (
            _shift_time(row),
            _handoff_record_time(row, field="handover_time"),
            _handoff_identity_tokens(row, _HANDOVER_PHYSICIAN_FIELDS),
            row,
        )
        for row in handover_rows
    )

    def association_failed() -> tuple[str, str, dict[str, Any]]:
        return (
            "data_gap",
            "association_failed",
            {
                "failure_kind": "physician_handoff_association_failed",
                "change_event_count": len(change_rows),
                "change_times": [value.isoformat(sep=" ") for value in change_times],
                "handoff_record_count": len(handoff_rows),
                "handoff_times": [
                    value.isoformat(sep=" ")
                    for _, value, _, _ in handoff_data
                    if value is not None
                ],
                "handover_record_count": len(handover_rows),
                "handover_times": [
                    value.isoformat(sep=" ")
                    for _, value, _, _ in handover_data
                    if value is not None
                ],
                "handover_threshold_hours": 24,
                "source_document_refs": all_refs,
            },
        )

    if len(change_times) != len(change_rows):
        return association_failed()
    missing_handoff_time_count = sum(
        record_time is None for _, record_time, _, _ in handoff_data
    )
    missing_handover_time_count = sum(
        record_time is None for _, record_time, _, _ in handover_data
    )
    if missing_handoff_time_count or missing_handover_time_count:
        return (
            "data_gap",
            "authoritative_time_missing",
            {
                "failure_kind": "physician_handoff_record_time_missing",
                "change_event_count": len(change_rows),
                "handoff_record_count": len(handoff_rows),
                "missing_handoff_time_count": missing_handoff_time_count,
                "handover_record_count": len(handover_rows),
                "missing_handover_time_count": missing_handover_time_count,
                "handover_threshold_hours": 24,
                "source_document_refs": all_refs,
            },
        )
    if any(shift_time is None for shift_time, _, _, _ in (*handoff_data, *handover_data)):
        # 文书本身有记录时间，但缺少所属交接班事件时间时，无法把它安全关联到
        # 某次经治医师变更。保留已有数量、时间和证据供客户核对，不能返回空事实，
        # 否则正式交付合同会拒绝整份质控结果。
        return association_failed()

    def _matches_shift_window(shift_dt: datetime | None, target_dt: datetime) -> bool:
        if shift_dt is None:
            return False
        return abs((shift_dt - target_dt).total_seconds()) <= _SHIFT_TIME_MATCH_TOLERANCE_SECONDS

    events: list[dict[str, Any]] = []
    selected_rows: list[tuple[str, Sequence[Mapping[str, Any]]]] = []
    all_completed = True
    all_change_times = {change_time for change_time, _ in ordered_changes if change_time is not None}
    used_handoff_indices: set[int] = set()
    used_handover_indices: set[int] = set()
    for position, (change_time, change_row) in enumerate(ordered_changes, start=1):
        assert change_time is not None
        old_physicians = _identity_tokens(change_row, _OLD_PHYSICIAN_FIELDS)
        new_physicians = _identity_tokens(change_row, _NEW_PHYSICIAN_FIELDS)
        if not old_physicians or not new_physicians:
            return association_failed()

        # 优先精确班次匹配；无精确匹配时放宽至合法窗口（<=12h）避免秒级差异导致关联失败，
        # 但严禁多次明确变更共用同一对交接班文书，且不得借用已精确归属另一变更时间的文书。
        exact_handoffs = tuple(
            (idx, item)
            for idx, item in enumerate(handoff_data)
            if idx not in used_handoff_indices and item[0] == change_time
        )
        if not exact_handoffs:
            exact_handoffs = tuple(
                (idx, item)
                for idx, item in enumerate(handoff_data)
                if idx not in used_handoff_indices
                and item[0] not in all_change_times
                and _matches_shift_window(item[0], change_time)
            )
        exact_handovers = tuple(
            (idx, item)
            for idx, item in enumerate(handover_data)
            if idx not in used_handover_indices and item[0] == change_time
        )
        if not exact_handovers:
            exact_handovers = tuple(
                (idx, item)
                for idx, item in enumerate(handover_data)
                if idx not in used_handover_indices
                and item[0] not in all_change_times
                and _matches_shift_window(item[0], change_time)
            )
        if any(
            record_time is None
            for _, (_, record_time, _, _) in (*exact_handoffs, *exact_handovers)
        ):
            return "data_gap", "authoritative_time_missing", {}
        if any(
            not doctor_tokens
            for _, (_, _, doctor_tokens, _) in (*exact_handoffs, *exact_handovers)
        ):
            return association_failed()
        handoff_candidates = tuple(
            (idx, item)
            for idx, item in exact_handoffs
            if item[2].intersection(old_physicians)
        )
        handover_candidates = tuple(
            (idx, item)
            for idx, item in exact_handovers
            if item[2].intersection(new_physicians)
        )
        if len(handoff_candidates) > 1 or len(handover_candidates) > 1:
            return association_failed()

        selected_handoff_pair = handoff_candidates[0] if handoff_candidates else None
        selected_handover_pair = handover_candidates[0] if handover_candidates else None
        if selected_handoff_pair is not None:
            used_handoff_indices.add(selected_handoff_pair[0])
        if selected_handover_pair is not None:
            used_handover_indices.add(selected_handover_pair[0])
        selected_handoff = selected_handoff_pair[1] if selected_handoff_pair else None
        selected_handover = selected_handover_pair[1] if selected_handover_pair else None
        handoff_record_time = selected_handoff[1] if selected_handoff else None
        handover_record_time = selected_handover[1] if selected_handover else None
        if handover_record_time is not None and handover_record_time < change_time:
            return (
                "data_gap",
                "authoritative_time_conflict",
                association_failed()[2],
            )
        interval_seconds = (
            ceil((handover_record_time - change_time).total_seconds())
            if handover_record_time is not None
            else None
        )
        if selected_handoff is None or (
            handoff_record_time is not None and handoff_record_time > change_time
        ):
            outcome = "handoff_missing"
        elif selected_handover is None:
            outcome = "handover_missing"
        elif interval_seconds is not None and interval_seconds > 86400:
            outcome = "handover_late"
        else:
            outcome = "completed_within_threshold"
        all_completed = all_completed and outcome == "completed_within_threshold"
        events.append(
            {
                "event_position": position,
                "change_time": change_time.isoformat(sep=" "),
                "handoff_time": (
                    handoff_record_time.isoformat(sep=" ")
                    if outcome != "handoff_missing" and handoff_record_time is not None
                    else None
                ),
                "handover_time": (
                    handover_record_time.isoformat(sep=" ")
                    if handover_record_time is not None
                    else None
                ),
                "handover_interval_seconds": interval_seconds,
                "outcome": outcome,
            }
        )
        for source_type, selected in (
            ("handoff_record", selected_handoff),
            ("handover_record", selected_handover),
        ):
            if selected is not None:
                selected_rows.append((source_type, (selected[3],)))

    state = "compliant" if all_completed else "non_compliant"
    reason = "requirement_satisfied" if all_completed else "requirement_violated"
    refs = _document_refs(tuple(selected_rows))
    if len(events) == 1:
        event = events[0]
        return (
            state,
            reason,
            {
                "verification_kind": "physician_handoff_timeliness_check",
                "change_time": event["change_time"],
                "handoff_times": (
                    [event["handoff_time"]] if event["handoff_time"] else []
                ),
                "handover_times": (
                    [event["handover_time"]] if event["handover_time"] else []
                ),
                "handover_threshold_hours": 24,
                "source_document_refs": refs,
            },
        )
    return (
        state,
        reason,
        {
            "verification_kind": "physician_handoff_multi_event_check",
            "change_event_count": len(events),
            "handover_threshold_hours": 24,
            "events": events,
            "source_document_refs": refs,
        },
    )




def _mature_handoff_outcome(
    state: str, reason: str, facts: Mapping[str, Any] | None,
    horizon: datetime | date | None, horizon_error: str,
) -> tuple[str, str, Mapping[str, Any] | None]:
    if state != "non_compliant" or not isinstance(facts, Mapping):
        return state, reason, facts
    events = facts.get("events") or ({
        "change_time": facts.get("change_time"),
        "handoff_time": next(iter(facts.get("handoff_times") or ()), None),
        "handover_time": next(iter(facts.get("handover_times") or ()), None),
    },)
    events = [dict(item) for item in events]
    pending = missing_horizon = conflicting_horizon = confirmed = False
    for item in events:
        change = _parse_datetime(item.get("change_time"))
        handoff = _parse_datetime(item.get("handoff_time"))
        handover = _parse_datetime(item.get("handover_time"))
        # 已证实未按要求交班或接班超时，不能被另一尚未成熟事件覆盖。
        if change is not None and (handoff is None or handoff > change or (handover is not None and handover > change + timedelta(hours=24))):
            confirmed = True
        if handover is None:
            if change is None or horizon_error or horizon is None:
                missing_horizon = True
                if item.get("outcome") == "handover_missing":
                    item["outcome"] = "handover_window_unresolved"
            elif after_frozen_horizon(change, horizon):
                conflicting_horizon = True
            elif frozen_window_is_mature(horizon, change + timedelta(hours=24)):
                confirmed = True
            else:
                pending = True
                if item.get("outcome") == "handover_missing":
                    item["outcome"] = "handover_window_not_mature"
    if confirmed:
        return state, reason, {**facts, "events": events} if "events" in facts else facts
    if conflicting_horizon:
        return "data_gap", "authoritative_time_conflict", None
    if missing_horizon:
        return "data_gap", horizon_error or "authoritative_time_missing", None
    return ("not_applicable", "evaluation_window_not_mature", facts) if pending else (state, reason, facts)


def _is_effective_physician_change_order(row: Mapping[str, Any]) -> bool:
    if document_validity_issue(row):
        return False
    # 不将类别字段中的“变更”覆盖正文的拟行/取消语义。
    text = " ".join(_clean(row.get(field)) for field in ("order_name", "record_content"))
    if not text.strip():
        text = _clean(row.get("order_type"))
    # 按局部情态先后区分否定原因与实际变更；后续否定/计划优先于先前肯定。
    pending_action = re.compile(r"拟|计划|准备|考虑|建议|待|暂缓|未|不|取消|撤销|作废")
    # “已”后允许动作修饰；发现/出现等复合词尾字不属于独立现行事实。
    completed_action = re.compile(r"已经?|(?<![发出体实呈表再显])现(?:行)?\s*$")
    history = re.compile(r"既往|此前|曾经|曾")
    current_scope = re.compile(r"本次|此次|今日|目前|现在|现")
    for clause in re.split(r"[，,。；;\n]", text):
        for match in _PHYSICIAN_CHANGE_ORDER_PATTERN.finditer(clause):
            prefix = clause[:match.start()]
            pending = tuple(pending_action.finditer(prefix))
            completed = tuple(completed_action.finditer(prefix))
            if pending and (not completed or pending[-1].start() > completed[-1].start()):
                continue
            histories = tuple(history.finditer(prefix))
            currents = tuple(current_scope.finditer(prefix))
            if histories and (not currents or currents[-1].start() < histories[-1].start()):
                continue
            return True
    return False


def _physician_change_time(row: Mapping[str, Any]) -> datetime | None:
    return _parse_datetime(
        row.get("change_datetime")
        or row.get("handoff_datetime")
        or row.get("prescribed_datetime")
        or row.get("order_time")
    )


def _missing_change_basis_facts() -> dict[str, Any]:
    return {
        "failure_kind": "physician_change_basis_missing",
        "reason_summary": MISSING_CHANGE_BASIS_LABEL,
        "detail": (
            "未发现经治医师变更或正式交接事实，且缺少权威经治医师变更日志，"
            f"{MISSING_CHANGE_BASIS_LABEL}，暂无法确认本次住院是否发生经治医师变更。"
        ),
    }


def _derive_formal_handoff_change_events(
    *,
    handoff_rows: Sequence[Mapping[str, Any]],
    handover_rows: Sequence[Mapping[str, Any]],
    handoff_error: str,
    handover_error: str,
    physician_change_error: str,
) -> tuple[str, tuple[Mapping[str, Any], ...], bool]:
    """H02 显性交接事实优先：无变更日志/医嘱/病程接管时，识别正式交班/接班文书作为显性交接事件。

    返回 ``(source_key, change_rows, uses_shared_shift_mode)``。
    """
    if handoff_error or handover_error or (not handoff_rows and not handover_rows):
        return "", (), False
    usable_out, out_issue = usable_documents(handoff_rows)
    usable_in, in_issue = usable_documents(handover_rows)
    if out_issue or in_issue or (not usable_out and not usable_in):
        return "", (), False

    source_key = "handoff_record" if usable_out else "handover_record"
    # 1. 正式交接班文书显式携带 shift_time：按去重 shift_time 构造正式交接事件（无论变更日志是否可用）。
    shift_times_all = [
        _shift_time(row) for row in (*usable_out, *usable_in)
    ]
    if any(value is not None for value in shift_times_all) and all(
        value is not None for value in shift_times_all
    ):
        unique_shifts = tuple(sorted({dt for dt in shift_times_all if dt is not None}))
        if len(unique_shifts) <= 4:
            change_rows: list[Mapping[str, Any]] = []
            for shift_dt in unique_shifts:
                change_rows.append(
                    {
                        "change_datetime": shift_dt.isoformat(sep=" "),
                        "old_physician_name": "__shared_shift__",
                        "new_physician_name": "__shared_shift__",
                    }
                )
            return source_key, tuple(change_rows), True

    # 2. 变更日志表健康为空（非 source_unavailable）且存在带实质正文或显式交/接班时间的正式单次交接文书：
    if physician_change_error:
        return "", (), False

    def _has_formal_detail(row: Mapping[str, Any], clock_field: str) -> bool:
        return bool(_clean(row.get(clock_field)) or _clean(row.get("record_content")))

    if len(usable_out) == 1 and len(usable_in) == 1:
        out_row, in_row = usable_out[0], usable_in[0]
        if _has_formal_detail(out_row, "handoff_time") and _has_formal_detail(in_row, "handover_time"):
            out_dt = _handoff_record_time(out_row, field="handoff_time")
            in_dt = _handoff_record_time(in_row, field="handover_time")
            if out_dt is not None and in_dt is not None and out_dt <= in_dt:
                return (
                    "handoff_record",
                    (
                        {
                            "change_datetime": out_dt.isoformat(sep=" "),
                            "old_physician_name": "__shared_shift__",
                            "new_physician_name": "__shared_shift__",
                            "_paired_formal_times": True,
                        },
                    ),
                    True,
                )
    if len(usable_out) == 1 and not usable_in and _has_formal_detail(usable_out[0], "handoff_time"):
        out_dt = _handoff_record_time(usable_out[0], field="handoff_time")
        if out_dt is not None:
            return (
                "handoff_record",
                (
                    {
                        "change_datetime": out_dt.isoformat(sep=" "),
                        "old_physician_name": "__shared_shift__",
                        "new_physician_name": "__shared_shift__",
                        "_paired_formal_times": True,
                    },
                ),
                True,
            )
    if len(usable_in) == 1 and not usable_out and _has_formal_detail(usable_in[0], "handover_time"):
        in_dt = _handoff_record_time(usable_in[0], field="handover_time")
        if in_dt is not None:
            return (
                "handover_record",
                (
                    {
                        "change_datetime": in_dt.isoformat(sep=" "),
                        "old_physician_name": "__shared_shift__",
                        "new_physician_name": "__shared_shift__",
                        "_paired_formal_times": True,
                    },
                ),
                True,
            )
    return "", (), False


def evaluate_physician_handoff(
    *,
    physician_change_rows: Sequence[Mapping[str, Any]],
    physician_change_error: str,
    nondrug_order_rows: Sequence[Mapping[str, Any]],
    nondrug_order_error: str,
    daily_course_rows: Sequence[Mapping[str, Any]],
    daily_course_error: str,
    handoff_rows: Sequence[Mapping[str, Any]],
    handoff_error: str,
    handover_rows: Sequence[Mapping[str, Any]],
    handover_error: str,
    evaluation_horizon_datetime: datetime | date | None = None,
    evaluation_horizon_error: str = "",
    daily_scope_complete: bool = True,
    excluded_non_routine_indices: Collection[int] = (),
    llm_takeover_events: Sequence[Mapping[str, Any]] = (),
    handoff_scope_complete: bool = False,
    physician_change_scope_complete: bool = False,
) -> PhysicianHandoffOutcome:
    """逐次核对经治医师变更前交班与变更后24小时内接班记录。

    严格遵守 H02 / U1 口径（显性交接事实优先评价方案）：
    1. 彻底废除凭病程签名一致或不同自动推断经治医师是否变更；
    2. 认可可信变更记录（physician_change_event）、明确经治变更医嘱、正式交接班文书、
       以及经 LLM 原文核验的日常病程/上级查房显性交接或接管事件；
    3. 既无明确变更事实又缺少权威变更日志无法确认未变更时，保留 S04（data_gap）并在
       detail_note / display_facts 中明确标注“缺少经治医师变更依据”（不计医生缺陷）；
    4. 自动模式下覆盖感知：已证实明确超时或交接来源覆盖已证完整时放行 non_compliant。
    """

    explicit_change_orders = tuple(
        row
        for row in nondrug_order_rows
        if _is_effective_physician_change_order(row)
    )
    change_source_key = "physician_change_event"
    effective_change_rows: Sequence[Mapping[str, Any]] = physician_change_rows
    formal_doc_shared_shift = False
    if not effective_change_rows and explicit_change_orders:
        change_source_key = "inpat_nondrug_order"
        effective_change_rows = explicit_change_orders
    if not effective_change_rows and llm_takeover_events:
        change_source_key = "daily_course_record"
        effective_change_rows = tuple(llm_takeover_events)
    if not effective_change_rows:
        formal_src, formal_rows, formal_doc_shared_shift = _derive_formal_handoff_change_events(
            handoff_rows=handoff_rows,
            handover_rows=handover_rows,
            handoff_error=handoff_error,
            handover_error=handover_error,
            physician_change_error=physician_change_error,
        )
        if formal_rows:
            change_source_key = formal_src
            effective_change_rows = formal_rows

    if not effective_change_rows:
        # 权威经治医师变更事件表已证实完整且无变更时，方可判定 not_applicable；
        # 否则（既无明确变更事实又缺少权威变更日志无法确认未变更），保留 S04 并明确标注“缺少经治医师变更依据”。
        if physician_change_error:
            return PhysicianHandoffOutcome(
                "data_gap",
                physician_change_error,
                "physician_change_event",
                _missing_change_basis_facts(),
                detail_note=MISSING_CHANGE_BASIS_LABEL,
            )
        if not material_review_active() and not nondrug_order_error:
            return PhysicianHandoffOutcome(
                "not_applicable",
                "trigger_absent_complete",
                "physician_change_event",
            )
        if physician_change_scope_complete and not nondrug_order_error:
            return PhysicianHandoffOutcome(
                "not_applicable",
                "trigger_absent_complete",
                "physician_change_event",
            )
        return PhysicianHandoffOutcome(
            "data_gap",
            nondrug_order_error or "applicability_source_gap",
            "physician_change_event",
            _missing_change_basis_facts(),
            detail_note=MISSING_CHANGE_BASIS_LABEL,
        )
    source_error = handoff_error or handover_error
    if source_error:
        return PhysicianHandoffOutcome("data_gap", source_error, change_source_key)

    handoff_rows, out_issue = usable_documents(handoff_rows)
    handover_rows, in_issue = usable_documents(handover_rows)
    if out_issue or in_issue or any(document_validity_issue(row) for row in effective_change_rows):
        return PhysicianHandoffOutcome("data_gap", out_issue or in_issue or "required_field_missing", change_source_key)
    if material_review_active():
        for documents, clock in ((handoff_rows, "handoff_time"), (handover_rows, "handover_time")):
            for row in documents:
                if issue := continuity_document_issue(row, event_clock=clock):
                    return PhysicianHandoffOutcome("data_gap", issue, change_source_key)
    change_times = tuple(
        parsed
        for row in effective_change_rows
        if (parsed := _physician_change_time(row)) is not None
    )
    handoff_times = tuple(
        parsed
        for row in handoff_rows
        if (parsed := _handoff_record_time(row, field="handoff_time")) is not None
    )
    handover_times = tuple(
        parsed
        for row in handover_rows
        if (parsed := _handoff_record_time(row, field="handover_time")) is not None
    )
    all_document_refs = _document_refs(
        (
            ("handoff_record", handoff_rows),
            ("handover_record", handover_rows),
        )
    )

    if len(change_times) != len(effective_change_rows):
        if change_times and change_source_key in {"physician_change_event", "inpat_nondrug_order"}:
            # 缺变更时间的事件保持未决；其余有可靠时间的事件仍按原逐事件合同（含成熟判定）核对。
            # 只有这些事件自身已形成确定缺陷时才交付不合规，缺失清单不列入未决事件；
            # 否则沿用下方整体资料不足（不把未决事件写成缺失、超时或已完成）。
            timed_rows = tuple(
                row for row in effective_change_rows
                if _physician_change_time(row) is not None
            )
            def related_records(rows, record_fields, change_fields):
                # 仅隔离班次时间和人员均可证明不属于可靠事件的文书。
                # 缺班次、缺身份或可能相关的坏时间文书仍参与核对，保持未决。
                timed_physicians = set().union(*(
                    _identity_tokens(row, change_fields) for row in timed_rows
                ))
                return tuple(
                    row for row in rows
                    if not (
                        change_source_key == "physician_change_event"
                        and _shift_time(row) is not None
                        and _shift_time(row) not in change_times
                        and timed_physicians
                        and _handoff_identity_tokens(row, record_fields)
                        and not _handoff_identity_tokens(row, record_fields).intersection(timed_physicians)
                    )
                )

            timed_outcome = evaluate_physician_handoff(
                physician_change_rows=timed_rows if change_source_key == "physician_change_event" else (),
                physician_change_error=physician_change_error,
                nondrug_order_rows=timed_rows if change_source_key == "inpat_nondrug_order" else (),
                nondrug_order_error=nondrug_order_error,
                daily_course_rows=daily_course_rows,
                daily_course_error=daily_course_error,
                daily_scope_complete=daily_scope_complete,
                excluded_non_routine_indices=excluded_non_routine_indices,
                handoff_rows=related_records(handoff_rows, _HANDOFF_PHYSICIAN_FIELDS, _OLD_PHYSICIAN_FIELDS),
                handoff_error=handoff_error,
                handover_rows=related_records(handover_rows, _HANDOVER_PHYSICIAN_FIELDS, _NEW_PHYSICIAN_FIELDS),
                handover_error=handover_error,
                evaluation_horizon_datetime=evaluation_horizon_datetime,
                evaluation_horizon_error=evaluation_horizon_error,
            )
            if (timed_outcome.final_state == "non_compliant"
                    and timed_outcome.change_source_key == change_source_key):
                return timed_outcome
        return PhysicianHandoffOutcome(
            "data_gap",
            "authoritative_time_missing",
            change_source_key,
            {
                "failure_kind": "physician_change_time_missing",
                "change_event_count": len(effective_change_rows),
                "timed_change_event_count": len(change_times),
                "missing_change_time_count": len(effective_change_rows) - len(change_times),
                "change_times": [value.isoformat(sep=" ") for value in change_times],
                "handoff_record_count": len(handoff_rows),
                "handoff_times": [value.isoformat(sep=" ") for value in handoff_times],
                "handover_record_count": len(handover_rows),
                "handover_times": [value.isoformat(sep=" ") for value in handover_times],
                "handover_threshold_hours": 24,
                "source_document_refs": all_document_refs,
            },
        )
    if len(change_times) > 1 and (
        len(set(change_times)) != len(change_times) or len(change_times) > 4
    ):
        return PhysicianHandoffOutcome(
            "data_gap",
            "association_failed",
            change_source_key,
            {
                "failure_kind": "physician_handoff_association_failed",
                "change_event_count": len(effective_change_rows),
                "change_times": [value.isoformat(sep=" ") for value in change_times],
                "handoff_record_count": len(handoff_rows),
                "handoff_times": [value.isoformat(sep=" ") for value in handoff_times],
                "handover_record_count": len(handover_rows),
                "handover_times": [value.isoformat(sep=" ") for value in handover_times],
                "handover_threshold_hours": 24,
                "source_document_refs": all_document_refs,
            },
        )
    def window_outcome(
        final_state: str, reason_code: str, facts: Mapping[str, Any] | None,
    ) -> PhysicianHandoffOutcome:
        final_state, reason_code, facts = _mature_handoff_outcome(
            final_state, reason_code, facts, evaluation_horizon_datetime, evaluation_horizon_error,
        )
        if material_review_active() and final_state == "non_compliant":
            # 覆盖感知：仅当交接班来源覆盖未证实完整且非明确超时记录（仅缺交接文书）时保留 candidate_scope_incomplete；
            # 若已证实来源覆盖完整，或已有实际接班记录且明确超 24h，直接放行 non_compliant。
            has_confirmed_late_handover = False
            if isinstance(facts, Mapping):
                ev_list = facts.get("events")
                if isinstance(ev_list, Sequence) and not isinstance(ev_list, (str, bytes)):
                    has_confirmed_late_handover = any(
                        isinstance(ev, Mapping) and ev.get("outcome") == "handover_late"
                        for ev in ev_list
                    )
                else:
                    ch_t = _parse_datetime(facts.get("change_time"))
                    ho_times = facts.get("handover_times") or ()
                    if ch_t is not None and ho_times:
                        ho_t = _parse_datetime(ho_times[0])
                        if ho_t is not None and (ho_t - ch_t).total_seconds() > 86400:
                            has_confirmed_late_handover = True
            if not handoff_scope_complete and not has_confirmed_late_handover:
                return PhysicianHandoffOutcome("data_gap", "candidate_scope_incomplete", change_source_key, facts)
        if reason_code == "evaluation_window_not_mature":
            if change_source_key != "physician_change_event" and physician_change_error:
                return PhysicianHandoffOutcome("data_gap", physician_change_error, change_source_key)
            if change_source_key == "physician_change_event" and any(
                _physician_change_time(row) not in change_times for row in explicit_change_orders
            ):
                # 不同时间或没有时间的明确医嘱可能是另一变更，无法证明整例均未到期。
                return PhysicianHandoffOutcome("data_gap", "association_failed", change_source_key)
            # 只有权威事件可独立证明适用窗口；备选医嘱及签名链保留原有覆盖要求。
            verified_rows = tuple(effective_change_rows) if change_source_key == "physician_change_event" else ()
            return PhysicianHandoffOutcome(
                final_state, reason_code, change_source_key,
                pending_change_rows=verified_rows, pending_binding_facts=facts,
            )
        return PhysicianHandoffOutcome(final_state, reason_code, change_source_key, facts)

    if change_source_key in {"handoff_record", "handover_record"} and formal_doc_shared_shift:
        paired_mode = any(row.get("_paired_formal_times") for row in effective_change_rows)
        if paired_mode:
            change_iso = change_times[0].isoformat(sep=" ")
            normalized_out = tuple({**row, "shift_time": change_iso} for row in handoff_rows)
            normalized_in = tuple({**row, "shift_time": change_iso} for row in handover_rows)
            return window_outcome(*_evaluate_explicit_order_events(
                change_times=change_times,
                handoff_rows=normalized_out,
                handover_rows=normalized_in,
            ))
        return window_outcome(*_evaluate_explicit_order_events(
            change_times=change_times,
            handoff_rows=handoff_rows,
            handover_rows=handover_rows,
        ))
    if change_source_key == "inpat_nondrug_order":
        return window_outcome(*_evaluate_explicit_order_events(
            change_times=change_times,
            handoff_rows=handoff_rows,
            handover_rows=handover_rows,
        ))
    if change_source_key == "daily_course_record":
        # J08：病程晚写时刻（doc.record_time）不得覆盖已存在的正式交接班 shift_time；
        # 若正式交班/接班记录对同一对交接医师给出了早于或等于该病程书写时刻的唯一明确 shift_time，
        # 优先采用正式班次时间锚定交接事件，避免规范交接因病程补记/晚写而被误扣。
        aligned_change_rows: list[Mapping[str, Any]] = []
        for change_row in effective_change_rows:
            row_time = _physician_change_time(change_row)
            old_tokens = _identity_tokens(change_row, _OLD_PHYSICIAN_FIELDS)
            new_tokens = _identity_tokens(change_row, _NEW_PHYSICIAN_FIELDS)
            aligned_row = dict(change_row)
            if row_time is not None:
                matched_shifts: set[datetime] = set()
                for hf_row in handoff_rows:
                    st = _shift_time(hf_row)
                    if st is None or st > row_time or (row_time - st).total_seconds() > 86400:
                        continue
                    hf_tokens = _handoff_identity_tokens(hf_row, _HANDOFF_PHYSICIAN_FIELDS)
                    if old_tokens and hf_tokens and not hf_tokens.intersection(old_tokens):
                        continue
                    matched_shifts.add(st)
                for ho_row in handover_rows:
                    st = _shift_time(ho_row)
                    if st is None or st > row_time or (row_time - st).total_seconds() > 86400:
                        continue
                    ho_tokens = _handoff_identity_tokens(ho_row, _HANDOVER_PHYSICIAN_FIELDS)
                    if new_tokens and ho_tokens and not ho_tokens.intersection(new_tokens):
                        continue
                    matched_shifts.add(st)
                if len(matched_shifts) == 1:
                    aligned_row["change_datetime"] = next(iter(matched_shifts)).isoformat(sep=" ")
            aligned_change_rows.append(aligned_row)
        aligned_effective = tuple(aligned_change_rows)
        aligned_change_times = tuple(
            parsed
            for row in aligned_effective
            if (parsed := _physician_change_time(row)) is not None
        )
        has_named_physicians = all(
            _identity_tokens(row, _OLD_PHYSICIAN_FIELDS) and _identity_tokens(row, _NEW_PHYSICIAN_FIELDS)
            for row in aligned_effective
        )
        if has_named_physicians:
            state, reason, facts = _evaluate_derived_change_events(
                change_rows=aligned_effective,
                handoff_rows=handoff_rows,
                handover_rows=handover_rows,
            )
        else:
            state, reason, facts = _evaluate_explicit_order_events(
                change_times=aligned_change_times,
                handoff_rows=handoff_rows,
                handover_rows=handover_rows,
            )
        return window_outcome(state, reason, facts)
    return window_outcome(*_evaluate_structured_change_events(
        change_rows=effective_change_rows,
        handoff_rows=handoff_rows,
        handover_rows=handover_rows,
    ))
