"""LX0609 危急值规则的受控确定性判定。"""

from __future__ import annotations

from app.services.material_review import reviewing_material

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
import re
from typing import Mapping, Sequence


from .critical_value_result_mapping import critical_event_status
from .extended_document.critical_value_disposition_extraction import (
    extract_explicit_first_disposition_compat as extract_explicit_first_disposition,
)


CRITICAL_VALUE_RULE_IDS = ("LX0609-06-04-01", "LX0609-06-04-02")
CRITICAL_VALUE_SOURCE_KEYS = (
    "labtest_master",
    "labtest_item_report",
    "crisis_value_record",
    "daily_course_record",
    "senior_course_record",
    "first_course_record",
    "rescue_record",
    "inpat_nondrug_order",
)
CRITICAL_VALUE_TIMELINESS_SOURCE_KEYS = (
    *CRITICAL_VALUE_SOURCE_KEYS,
    "evaluation_context.horizon",
)
_CRITICAL_MARKERS = ("PL", "PH")
# 院方只以 PH / PL 触发处置质控。其他明确的危急提示或未知状态保留待核，
# 不把空白、一般异常或高低箭头当作危急，也不据此判断检验结果正常。
_UNRESOLVED_MARKERS = frozenset({"UNK", "UNKNOWN", "HH", "LL", "危急高", "危急低", "危急", "危急值", "CRITICAL"})


@dataclass(frozen=True)
class CriticalValueItem:
    item_name: str
    flag_values: tuple[str, ...]
    marker_text: str
    display_flag: str
    report_time: datetime | None
    event_key: str | None = None
    report_time_error: str | None = None


@dataclass(frozen=True)
class CriticalValueDisposition:
    disposition_time: datetime | None
    event_key: str | None = None
    is_first_disposition: bool = False
    key_conflict: bool = False
    conflicting_event_keys: tuple[str, ...] = ()
    execution_state: str = "performed"
    first_disposition_state: str | None = None
    inferred_calendar_day: bool = False


@dataclass(frozen=True)
class CriticalValueInput:
    lab_item_error: str | None
    crisis_error: str | None
    lab_report_count: int
    lab_detail_count: int
    items: tuple[CriticalValueItem, ...]
    dispositions: tuple[CriticalValueDisposition, ...]
    evaluation_horizon_date: date | None = None
    evaluation_horizon_datetime: datetime | None = None
    evaluation_horizon_error: str | None = None
    has_crisis_record: bool = False
    # 专篇的正式书写时间，独立于治疗实施时间。
    written_times: Mapping[str, datetime] | None = None
    # #05 B：危急值处置相关来源（专表+病程）覆盖是否已证完整；未证时维持 candidate_scope_incomplete，
    # 已证且确无处置记录时由 06-04-02 主责判违规、06-04-01 关联免重扣。
    disposition_scope_complete: bool = False
    # A02：单事件 LLM 语义核验技术异常（event_key -> 受控 technical_error 原因码），
    # 与“核查完成且确无记录”严格分离，绝不误判医生违规（S02），并保持单事件异常隔离。
    event_technical_errors: Mapping[str, str] = field(default_factory=dict)
    # 存在待核候选文书但未提供模型客户端时的未核事件键（保持 data_gap，绝不误判 S02）。
    event_unverified_keys: frozenset[str] = frozenset()


@dataclass(frozen=True)
class CriticalValueOutcome:
    rule_id: str
    final_state: str
    reason_code: str
    display_facts: Mapping[str, object] | None = None
    # 仅在本次执行内传递，供证据绑定复用已裁决的事件，不将业务键写入展示字段。
    overdue_evidence: tuple[tuple[str | None, datetime, datetime], ...] = ()
    selected_actions: tuple[tuple[str | None, datetime], ...] = ()


def _critical_markers(item: CriticalValueItem) -> frozenset[str]:
    """将字段或正文中的危急值标记归一化；同一项目多标记保留为冲突。"""

    markers: set[str] = set()
    for value in item.flag_values:
        upper = value.upper()
        for marker in _CRITICAL_MARKERS:
            if marker == upper or marker in upper.split():
                markers.add(marker)
    marker_text = item.marker_text.upper()
    for marker in _CRITICAL_MARKERS:
        if f"（{marker}）" in marker_text or f"({marker})" in marker_text:
            markers.add(marker)
    return frozenset(markers)


def _critical_display_flag(item: CriticalValueItem) -> str | None:
    markers = _critical_markers(item)
    return next(iter(markers)) if len(markers) == 1 else None


def _is_critical_item(item: CriticalValueItem) -> bool:
    return bool(_critical_markers(item))


def effective_disposition_elapsed_seconds(
    disposition_time: datetime | None,
    report_time: datetime | None,
) -> float | None:
    """计算处置相对危急值报告的耗时秒数；同分钟分钟截断(:00)按 0.0 秒计，早于报告返回 None。

    病程/危急值记录的 record_time 常截断至分钟（second=0, microsecond=0，如 15:28:00），
    而检验报告时间精确到秒（如 15:28:16）。仅当两者处于同一分钟且处置时间为整分 :00 时，
    按 0 秒同步处置处理；任何跨分钟提前（如 13:59:00 vs 14:00:00）或带秒提前仍视为时间冲突。
    """

    if disposition_time is None or report_time is None:
        return None
    delta = (disposition_time - report_time).total_seconds()
    if delta >= 0:
        return delta
    if (
        disposition_time.second == 0
        and disposition_time.microsecond == 0
        and 0 < -delta < 60
        and disposition_time.replace(second=0, microsecond=0)
        == report_time.replace(second=0, microsecond=0)
    ):
        return 0.0
    return None


@dataclass(frozen=True)
class _CriticalValueEvent:
    items: tuple[CriticalValueItem, ...]
    event_key: str | None
    report_time: datetime | None


def _canonical_item_sort_key(item: CriticalValueItem) -> tuple[object, ...]:
    return (
        item.report_time is None,
        item.report_time or datetime.min,
        item.event_key or "",
        item.item_name,
        item.display_flag,
        item.marker_text,
        item.flag_values,
        item.report_time_error or "",
    )


def _canonical_disposition_sort_key(disp: CriticalValueDisposition) -> tuple[object, ...]:
    return (
        disp.disposition_time is None,
        disp.disposition_time or datetime.min,
        disp.event_key or "",
        disp.execution_state,
        disp.is_first_disposition,
        disp.first_disposition_state or "",
        disp.inferred_calendar_day,
        disp.key_conflict,
        disp.conflicting_event_keys,
    )


def _events(
    critical_items: tuple[CriticalValueItem, ...],
) -> tuple[tuple[_CriticalValueEvent, ...], bool]:
    """按检验报告/危急值事件归并项目；多事件不能靠时间猜测。"""

    keyed: dict[str, dict[datetime | None, list[CriticalValueItem]]] = {}
    unkeyed: list[CriticalValueItem] = []
    for item in sorted(critical_items, key=_canonical_item_sort_key):
        if item.event_key:
            keyed.setdefault(item.event_key, {}).setdefault(item.report_time, []).append(item)
        else:
            unkeyed.append(item)

    events: list[_CriticalValueEvent] = []
    conflicting_keys = set()
    for event_key in sorted(keyed):
        grouped_by_time = keyed[event_key]
        if len(grouped_by_time) > 1:
            conflicting_keys.add(event_key)
        for report_time in sorted(
            grouped_by_time, key=lambda dt: (dt is None, dt or datetime.min)
        ):
            grouped_items = sorted(grouped_by_time[report_time], key=_canonical_item_sort_key)
            events.append(
                _CriticalValueEvent(
                    items=tuple(grouped_items),
                    event_key=event_key,
                    report_time=report_time,
                )
            )
    sorted_unkeyed = sorted(unkeyed, key=_canonical_item_sort_key)
    if len(critical_items) == 1 and sorted_unkeyed:
        events.append(
            _CriticalValueEvent(
                items=(sorted_unkeyed[0],),
                event_key=None,
                report_time=sorted_unkeyed[0].report_time,
            )
        )
    else:
        events.extend(
            _CriticalValueEvent(
                items=(item,),
                event_key=None,
                report_time=item.report_time,
            )
            for item in sorted_unkeyed
        )

    events.sort(
        key=lambda event: (
            event.report_time is None,
            event.report_time or datetime.min,
            event.event_key or "",
            tuple(_canonical_item_sort_key(item) for item in event.items),
        )
    )

    # 同一业务键下报告时间冲突，或多事件缺业务键，均不能安全关联处置。
    association_unproven = bool(conflicting_keys) or any(
        event.event_key is None for event in events
    ) and len(events) > 1
    association_unproven = association_unproven or any(
        len({item.report_time for item in event.items}) > 1
        for event in events
    )
    return tuple(events), association_unproven


def select_critical_value_fact_refs(
    *,
    outcome: CriticalValueOutcome,
    item_refs: Sequence[tuple[str, CriticalValueItem]],
    disposition_refs: Sequence[tuple[str, CriticalValueDisposition]],
    master_refs: Sequence[str] = (),
) -> tuple[str, ...]:
    """仅选择本次危急值判定实际消费的逐行资料引用。

    该函数不重新判定状态，也不把评价终点投影为客户文书证据。危急项目与
    处置无法唯一关联时，只保留已确认的危急项目，绝不猜测处置记录。
    """

    def unique(values: Sequence[str]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(value for value in values if value))

    critical_pairs = tuple(
        sorted(
            (
                (reference, item)
                for reference, item in item_refs
                if reference and _is_critical_item(item)
            ),
            key=lambda pair: (*_canonical_item_sort_key(pair[1]), pair[0]),
        )
    )
    if (
        outcome.reason_code == "required_field_missing"
        and not critical_pairs
    ):
        # 已确认有检验主记录但没有明细时，只有主记录是可安全投影的证据。
        return unique(sorted(master_refs))
    if not critical_pairs:
        if outcome.reason_code == "trigger_absent_complete":
            # 无危急标记的明细是“不适用”否定结论实际消费的资料。
            return unique(
                tuple(
                    reference
                    for reference, _item in sorted(
                        item_refs, key=lambda pair: (*_canonical_item_sort_key(pair[1]), pair[0])
                    )
                )
            )
        return ()

    sorted_disposition_refs = tuple(
        sorted(
            disposition_refs,
            key=lambda pair: (*_canonical_disposition_sort_key(pair[1]), pair[0]),
        )
    )
    if outcome.final_state == "non_compliant" and outcome.overdue_evidence:
        # 同一规则还可能有及时、待核或抽取失败的事件。它们保留在管理员明细中，
        # 不应混进确定问题的文书依据，也不在此重新选取最早处置。
        reports = {(key, report) for key, report, _ in outcome.overdue_evidence}
        actions = {(key, first) for key, _, first in outcome.overdue_evidence}
        if len({(item.event_key, item.report_time) for _, item in critical_pairs}) == 1:
            actions.update((None, first) for _, _, first in outcome.overdue_evidence)
        return unique((
            *(ref for ref, item in critical_pairs if (item.event_key, item.report_time) in reports),
            *(ref for ref, disp in sorted_disposition_refs
              if disp.execution_state == "performed" and disp.is_first_disposition
              and not disp.key_conflict and (disp.event_key, disp.disposition_time) in actions),
        ))
    critical_refs = unique(tuple(reference for reference, _item in critical_pairs))
    if outcome.final_state == "data_gap" and outcome.reason_code in {
        "authoritative_time_missing", "authoritative_time_conflict",
    } and (outcome.display_facts or {}).get("event_results"):
        events, association_unproven = _events(tuple(item for _, item in critical_pairs))
        if not association_unproven:
            event_keys = {event.event_key for event in events if event.event_key is not None}
            return unique((*critical_refs, *(reference for reference, disposition in sorted_disposition_refs
                if disposition.execution_state == "performed" and (
                    disposition.event_key in event_keys
                    or (len(events) == 1 and disposition.event_key is None)
                ))))

    # 资料缺口、标志冲突或关联失败时，不从处置行反向猜测对应危急事件；
    # 但 06-04-01 仅见超 6 小时处置（未明确声明首次处置）时，须保留已匹配处置证据。
    has_late_disposition_cue = (
        outcome.rule_id == "LX0609-06-04-01"
        and outcome.final_state == "data_gap"
        and outcome.reason_code in {"linkage_unresolved", "source_empty"}
        and any(
            isinstance(item, Mapping)
            and item.get("outcome") in {"timely", "overdue", "late_disposition_unconfirmed"}
            for item in (outcome.display_facts or {}).get("event_results", ())
        )
    )
    if (
        outcome.final_state not in {"compliant", "non_compliant", "not_applicable"}
        and not has_late_disposition_cue
    ):
        return critical_refs
    if outcome.reason_code in {
        "association_failed",
        "authoritative_time_missing",
        "authoritative_time_conflict",
    }:
        return critical_refs

    # 只搬运判定器已经选过的事实，不能在绑定时再次计算时差或另选首次处置。
    selected = set(outcome.selected_actions)
    if len({(item.event_key, item.report_time) for _, item in critical_pairs}) == 1:
        selected.update((None, when) for _, when in outcome.selected_actions)
    return unique((
        *critical_refs,
        *(reference for reference, disposition in sorted_disposition_refs
          if disposition.execution_state == "performed" and not disposition.key_conflict
          and (disposition.event_key, disposition.disposition_time) in selected),
    ))


def _event_display(
    *,
    rule_id: str,
    event: _CriticalValueEvent,
    disposition_time: datetime | None,
    outcome: str,
    interval_hours: float | None = None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "critical_item_names": [item.item_name[:40] for item in event.items],
        "critical_flags": [
            flag
            for item in event.items
            for flag in (_critical_display_flag(item),)
            if flag is not None
        ],
        "outcome": outcome,
        "event_status": critical_event_status(rule_id=rule_id, outcome=outcome),
    }
    if event.report_time is not None:
        result["report_time"] = event.report_time.isoformat(sep=" ")
    if disposition_time is not None:
        result["disposition_time"] = disposition_time.isoformat(sep=" ")
    if interval_hours is not None:
        result["interval_hours"] = round(interval_hours, 2)
    return result


def _display_facts(
    *,
    rule_id: str,
    critical_items: tuple[CriticalValueItem, ...],
    dispositions: tuple[CriticalValueDisposition, ...],
    event_results: tuple[dict[str, object], ...],
    additional_facts: Mapping[str, object] | None = None,
) -> dict[str, object]:
    facts: dict[str, object] = {
        "verification_kind": (
            "critical_value_timeliness_check"
            if rule_id == "LX0609-06-04-01"
            else "critical_value_disposition_presence_check"
        ),
        "critical_item_names": [item.item_name[:40] for item in critical_items],
        "critical_flags": [
            flag
            for item in critical_items
            for flag in (_critical_display_flag(item),)
            if flag is not None
        ],
        "report_times": [
            item.report_time.isoformat(sep=" ")
            for item in critical_items
            if item.report_time is not None
        ],
        "disposition_times": [
            value.disposition_time.isoformat(sep=" ") for value in dispositions
            if value.disposition_time is not None and value.execution_state == "performed"
        ],
        "event_results": list(event_results),
    }
    if rule_id == "LX0609-06-04-01":
        facts["threshold_hours"] = 6
        facts["actual_interval_hours"] = [
            item["interval_hours"]
            for item in event_results
            if "record_time" not in item and isinstance(item.get("interval_hours"), (int, float))
        ]
    if additional_facts:
        facts.update(additional_facts)
    return facts


def _critical_value_maturity(
    *, event: _CriticalValueEvent, inputs: CriticalValueInput
) -> tuple[bool | None, str | None, dict[str, object]]:
    """返回某次未处置危急值的窗口成熟状态；日期终点不得推测当天时刻。"""

    if inputs.evaluation_horizon_error:
        return None, inputs.evaluation_horizon_error, {}
    if event.report_time is None:
        return None, "authoritative_time_missing", {}
    deadline = event.report_time + timedelta(hours=6)
    horizon_time = inputs.evaluation_horizon_datetime
    horizon_date = inputs.evaluation_horizon_date
    if horizon_time is not None:
        if horizon_time < event.report_time:
            return None, "authoritative_time_conflict", {}
        return (
            horizon_time >= deadline,
            None,
            {
                "evaluation_time": horizon_time.isoformat(sep=" "),
                "deadline_time": deadline.isoformat(sep=" "),
            },
        )
    if horizon_date is not None:
        if horizon_date < event.report_time.date():
            return None, "authoritative_time_conflict", {}
        # 仅有日期时，截止日当天无法确认是否已经越过具体截止时刻。
        return (
            horizon_date > deadline.date(),
            None,
            {
                "evaluation_date": horizon_date.isoformat(),
                "deadline_time": deadline.isoformat(sep=" "),
            },
        )
    return None, "authoritative_time_missing", {}



def _select_event_disposition_and_outcome(
    *,
    rule_id: str,
    event: _CriticalValueEvent,
    dispositions: Sequence[CriticalValueDisposition],
    scope_complete: bool = False,
) -> tuple[datetime | None, float | None, str]:
    """同一事件只在此处选取处置和判定时限，时间缺口不能升级为未实施。"""
    presence = rule_id == "LX0609-06-04-02"
    # 仅当处置时间引文本身含有日期或有结构化时间时才可跨日。按当前已关联的报告日逐项裁定，
    # 不把某条文书的日期判断扩散到同篇中的其他动作或其他报告。
    performed = [
        replace(d, disposition_time=None)
        if d.inferred_calendar_day and d.disposition_time and event.report_time
        and d.disposition_time.date() != event.report_time.date()
        else d
        for d in dispositions if d.execution_state == "performed"
    ]
    valid = [
        (d.disposition_time, elapsed, d)
        for d in performed
        if d.disposition_time is not None
        and (elapsed := effective_disposition_elapsed_seconds(d.disposition_time, event.report_time)) is not None
    ]
    if valid:
        earliest, elapsed, _ = min(valid, key=lambda v: v[0])
        if presence:
            return earliest, None, "handled"
        if elapsed <= 6 * 3600:
            return earliest, elapsed / 3600, "timely"

    states = {d.execution_state for d in dispositions}
    if "technical_error" in states:
        return None, None, "extraction_failed"
    undated = [d for d in performed if d.disposition_time is None]
    # 已定位的首次与明确为后续的处置职责不同。只有可能改变首次顺序的未定时动作才阻断。
    if undated and not (
        reviewing_material(rule_id)
        and any(d.is_first_disposition for _, _, d in valid)
        and all(d.first_disposition_state == "not_first" and not d.is_first_disposition for d in undated)
    ):
        return None, None, "authoritative_time_missing"
    if len(valid) + len(undated) < len(performed):
        return None, None, "authoritative_time_conflict"
    if not valid:
        if presence:
            return None, None, "record_unconfirmed" if not scope_complete else "unhandled"
        if states == {"unperformed"}:
            return None, None, "unperformed_only"
        return None, None, "unhandled"

    # 只能用明确声明的首次时间判超时。已看到更早处置、首次时间互相矛盾、
    # 同一时刻被明确标记为非首次时，仅保留已见的最早晚记录。
    declared = {stamp for stamp, _, d in valid if d.is_first_disposition}
    denied = any(stamp == earliest and d.first_disposition_state == "not_first" for stamp, _, d in valid)
    if declared == {earliest} and not denied:
        return earliest, elapsed / 3600, "overdue"
    return earliest, elapsed / 3600, "late_disposition_unconfirmed"


def _confirmed_independent_time_outcomes(
    *, rule_ids: tuple[str, ...], inputs: CriticalValueInput,
    critical_items: tuple[CriticalValueItem, ...],
) -> dict[str, CriticalValueOutcome]:
    """独立事件的已确认缺陷不能被另一事件自身的报告时间缺口或危急值标志冲突覆盖。

    仅在来源完整、每份报告身份可区分、全部处置均能归到已知报告时隔离；
    否则不强行拆分，沿用整体资料不足。冲突报告不任取标志，只列为待核。
    """

    if inputs.lab_item_error or inputs.crisis_error or not critical_items:
        return {}
    if any(item.event_key is None for item in critical_items):
        return {}
    gap_keys = {
        item.event_key for item in critical_items
        if item.report_time is None or item.report_time_error is not None
        or _critical_display_flag(item) is None
    }
    if not gap_keys:
        return {}
    all_keys = {item.event_key for item in critical_items}
    # 无键或未知键的处置可能属于正常事件，不能丢弃后声称正常事件无处置。
    if any(disposition.event_key not in all_keys for disposition in inputs.dispositions):
        return {}
    known_items = tuple(item for item in critical_items if item.event_key not in gap_keys)
    if not known_items or _events(known_items)[1]:
        return {}
    known_keys = {item.event_key for item in known_items}
    known_inputs = replace(
        inputs, items=known_items,
        dispositions=tuple(value for value in inputs.dispositions if value.event_key in known_keys),
    )
    known_outcomes = evaluate_critical_value_rules(rule_ids=rule_ids, inputs=known_inputs)
    gap_groups: dict[str, list[CriticalValueItem]] = {}
    for item in critical_items:
        if item.event_key in gap_keys:
            gap_groups.setdefault(item.event_key, []).append(item)
    gaps = []
    for group in gap_groups.values():
        flag_conflict = any(_critical_display_flag(item) is None for item in group)
        gaps.append({
            "critical_item_names": [item.item_name[:40] for item in group],
            # 标志冲突的报告不任取一个标志展示。
            "critical_flags": [] if flag_conflict else [_critical_display_flag(item) for item in group],
            "issue": (
                "critical_flag_conflict" if flag_conflict
                else "authoritative_time_conflict"
                if any(item.report_time_error == "authoritative_time_conflict" for item in group)
                else "authoritative_time_missing"
            ),
        })
    return {
        outcome.rule_id: replace(outcome, display_facts={**outcome.display_facts, "report_time_gaps": gaps})
        for outcome in known_outcomes
        if outcome.final_state == "non_compliant" and outcome.display_facts is not None
    }


def evaluate_critical_value_rules(
    *,
    rule_ids: tuple[str, ...],
    inputs: CriticalValueInput,
) -> tuple[CriticalValueOutcome, ...]:
    """对当前 Evidence Session 投影出的危急值资料按固定目录顺序判定。"""

    requested = tuple(str(rule_id or "").strip().upper() for rule_id in rule_ids)
    if any(rule_id not in CRITICAL_VALUE_RULE_IDS for rule_id in requested):
        raise ValueError("unsupported critical value rule")
    selected = tuple(
        rule_id for rule_id in CRITICAL_VALUE_RULE_IDS if rule_id in set(requested)
    )
    critical_items = tuple(
        sorted(
            (item for item in inputs.items if _is_critical_item(item)),
            key=_canonical_item_sort_key,
        )
    )
    sorted_dispositions = tuple(
        sorted(inputs.dispositions, key=_canonical_disposition_sort_key)
    )
    canonical_inputs = replace(inputs, items=critical_items, dispositions=sorted_dispositions)
    critical_marker_conflict = any(
        _critical_display_flag(item) is None for item in critical_items
    )
    events, event_association_unproven = _events(critical_items)
    report_times = tuple(event.report_time for event in events)
    outcomes: list[CriticalValueOutcome] = []
    confirmed_time_outcomes = _confirmed_independent_time_outcomes(
        rule_ids=selected, inputs=canonical_inputs, critical_items=critical_items,
    )

    # 两个质控点共用一次事件归属，分别判断处置时间和存在性。
    keyed_events = {
        event.event_key: event
        for event in events
        if event.event_key is not None
    }
    dispositions_by_event: dict[str | None, list[CriticalValueDisposition]] = {
        event.event_key: [] for event in events
    }
    unmatched_dispositions = False
    conflicting_event_keys: set[str] = set()
    for disposition in sorted_dispositions:
        if disposition.key_conflict:
            involved = {
                key for key in disposition.conflicting_event_keys if key in keyed_events
            }
            if disposition.event_key in keyed_events:
                involved.add(disposition.event_key)
            if involved:
                conflicting_event_keys.update(involved)
            else:
                unmatched_dispositions = True
            continue
        if len(events) == 1 and disposition.event_key is None:
            dispositions_by_event[events[0].event_key].append(disposition)
        elif disposition.event_key in keyed_events:
            dispositions_by_event[disposition.event_key].append(disposition)
        else:
            unmatched_dispositions = True

    for rule_id in selected:
        if rule_id in confirmed_time_outcomes:
            outcomes.append(confirmed_time_outcomes[rule_id])
            continue
        overdue_evidence: list[tuple[str | None, datetime, datetime]] = []
        selected_actions: list[tuple[str | None, datetime]] = []
        event_results: tuple[dict[str, object], ...] = ()
        display_facts: Mapping[str, object] | None = None
        additional_display_facts: Mapping[str, object] | None = None
        if inputs.lab_item_error:
            final_state, reason_code = "data_gap", inputs.lab_item_error
            display_facts = {
                "failure_kind": "critical_value_source_unavailable",
                "missing_source": "labtest_item_report",
                "issue": inputs.lab_item_error,
            }
        elif inputs.lab_report_count and not inputs.lab_detail_count:
            final_state, reason_code = "data_gap", "required_field_missing"
            display_facts = {
                "failure_kind": "critical_value_result_detail_missing",
                "lab_report_count": inputs.lab_report_count,
                "missing_source": "labtest_item_report",
            }
        elif not critical_items:
            if reviewing_material(rule_id) and (inputs.has_crisis_record or inputs.dispositions):
                final_state, reason_code = "data_gap", "association_failed"
            elif reviewing_material(rule_id) and any(
                not item.item_name or not item.flag_values
                or any(value.strip().upper() in _UNRESOLVED_MARKERS for value in item.flag_values)
                for item in inputs.items
            ):
                final_state, reason_code = "data_gap", "required_field_missing"
            else:
                final_state, reason_code = "not_applicable", "trigger_absent_complete"
        elif critical_marker_conflict:
            final_state, reason_code = "data_gap", "required_field_missing"
        elif inputs.crisis_error and not inputs.written_times and not (
            rule_id == "LX0609-06-04-01"
            and inputs.dispositions
            and not any(item.report_time_error == "authoritative_time_conflict" for item in critical_items)
            and not any(value is None for value in report_times)
            and not event_association_unproven
            and all(
                any(
                    (elapsed := effective_disposition_elapsed_seconds(disp.disposition_time, event.report_time)) is not None
                    and 0 <= elapsed <= 6 * 3600
                    for disp in inputs.dispositions
                    if (len(events) == 1 and disp.event_key is None) or disp.event_key == event.event_key
                )
                for event in events
            )
        ):
            final_state, reason_code = "data_gap", inputs.crisis_error
            display_facts = {
                "failure_kind": "critical_value_source_unavailable",
                "missing_source": "crisis_value_record",
                "issue": inputs.crisis_error,
            }
        elif any(item.report_time_error == "authoritative_time_conflict" for item in critical_items):
            final_state, reason_code = "data_gap", "authoritative_time_conflict"
            display_facts = {
                "failure_kind": "critical_value_report_time_conflict",
                "critical_item_names": [item.item_name[:40] for item in critical_items],
                "critical_flags": [_critical_display_flag(item) for item in critical_items],
                "conflicting_report_time_count": sum(
                    item.report_time_error == "authoritative_time_conflict" for item in critical_items
                ),
            }
        elif any(value is None for value in report_times):
            final_state, reason_code = "data_gap", "authoritative_time_missing"
            display_facts = {
                "failure_kind": "critical_value_report_time_missing",
                "critical_item_names": [item.item_name[:40] for item in critical_items],
                "critical_flags": [_critical_display_flag(item) for item in critical_items],
                "missing_report_time_count": sum(item.report_time is None for item in critical_items),
            }
        elif event_association_unproven and sorted_dispositions:
            final_state, reason_code = "data_gap", "association_failed"
            event_results = tuple(
                _event_display(
                    rule_id=rule_id,
                    event=event,
                    disposition_time=None,
                    outcome="association_failed",
                )
                for event in events
            )
        else:
            timing_issues: dict[str | None, str] = {}
            technical_errors: dict[str | None, str] = {}
            unverified_events: set[str | None] = set()
            results = []
            for event in events:
                written = inputs.written_times.get(event.event_key) if inputs.written_times and event.event_key else None
                elapsed = effective_disposition_elapsed_seconds(written, event.report_time)
                if unmatched_dispositions or event.event_key in conflicting_event_keys:
                    first, interval, outcome = None, None, "association_failed"
                else:
                    first, interval, outcome = _select_event_disposition_and_outcome(
                        rule_id=rule_id, event=event,
                        dispositions=dispositions_by_event[event.event_key],
                        scope_complete=inputs.disposition_scope_complete,
                    )
                if written and elapsed is not None and outcome != "association_failed":
                    # 两条规则核对的是书写。有专篇即可核对存在性；晚记录本身不证明首次处置超时。
                    presence = rule_id == "LX0609-06-04-02"
                    if presence or elapsed <= 6 * 3600 or outcome not in {"timely", "overdue"}:
                        written_outcome = "handled" if presence else (
                            "timely" if elapsed <= 6 * 3600 else "late_disposition_unconfirmed"
                        )
                        record = _event_display(
                            rule_id=rule_id, event=event, disposition_time=None,
                            outcome=written_outcome,
                            interval_hours=None if presence else elapsed / 3600,
                        )
                        record["record_time"] = written.isoformat(sep=" ")
                        results.append(record)
                        continue
                # A02：该事件 LLM 语义核验发生超时/解析/Schema/引文校验技术异常，
                # 且无独立有效处置/超时结论时，单事件标记为 extraction_failed（S07），绝不按未处置判违规。
                event_tech_reason = (
                    inputs.event_technical_errors.get(event.event_key)
                    if inputs.event_technical_errors and event.event_key
                    else None
                )
                if event_tech_reason and outcome not in {"handled", "timely", "overdue"}:
                    technical_errors[event.event_key] = event_tech_reason
                    results.append(_event_display(
                        rule_id=rule_id, event=event, disposition_time=None,
                        interval_hours=None, outcome="extraction_failed",
                    ))
                    continue
                if (
                    event.event_key
                    and event.event_key in inputs.event_unverified_keys
                    and outcome not in {"handled", "timely", "overdue"}
                ):
                    unverified_events.add(event.event_key)
                    unverified_outcome = (
                        "record_unconfirmed" if rule_id == "LX0609-06-04-02" else "unhandled"
                    )
                    results.append(_event_display(
                        rule_id=rule_id, event=event, disposition_time=None,
                        interval_hours=None, outcome=unverified_outcome,
                    ))
                    continue
                if outcome in {"extraction_failed", "authoritative_time_missing", "authoritative_time_conflict"}:
                    timing_issues[event.event_key] = outcome
                if first is not None:
                    selected_actions.append((event.event_key, first))
                if reviewing_material(rule_id) and outcome == "overdue" and first and event.report_time:
                    overdue_evidence.append((event.event_key, event.report_time, first))
                results.append(_event_display(
                    rule_id=rule_id, event=event, disposition_time=first,
                    interval_hours=interval, outcome=outcome,
                ))
            event_results = tuple(results)
            if overdue_evidence:
                # 键有冲突或技术异常的其他事件不会产生 overdue_evidence，本次仅投影独立成立的事件。
                final_state, reason_code = "non_compliant", "threshold_exceeded"
            elif (
                rule_id == "LX0609-06-04-02"
                and technical_errors
                and inputs.disposition_scope_complete
                and any(
                    item["outcome"] == "unhandled"
                    for item in event_results
                )
            ):
                # A02 单事件异常隔离：另一事件已独立确认无处置记录时，不得被本事件技术异常覆盖。
                final_state, reason_code = "non_compliant", "required_document_missing"
                event_results = tuple(
                    item for item in event_results if item["outcome"] != "extraction_failed"
                )
                additional_display_facts = {
                    "dedup_group_key": "critical_value:unhandled",
                    "is_deduction_counted": True,
                }
            elif technical_errors:
                final_state, reason_code = "technical_error", next(iter(technical_errors.values()))
            elif unmatched_dispositions or conflicting_event_keys:
                final_state, reason_code = "data_gap", "association_failed"
            elif timing_issues:
                final_state, reason_code = "data_gap", next(iter(timing_issues.values()))
                if rule_id == "LX0609-06-04-02" and any(
                    item["outcome"] == "unhandled" for item in event_results
                ):
                    final_state, reason_code = "non_compliant", "required_document_missing"
                # 06-04-01：每份报告均有可区分业务键、全部处置均可归属到已知报告、且某报告自身
                # 报告时间与明确首次处置时间完整并已确认超过6小时时限，另一报告的处置时间问题
                # 不能掩盖该已确认超时；时间待核报告在 event_results 中保持原状单列。
                if (
                    rule_id == "LX0609-06-04-01"
                    and not event_association_unproven
                    and not unmatched_dispositions
                    and all(event.event_key is not None for event in events)
                    and len({event.event_key for event in events}) == len(events)
                    and all(
                        disposition.event_key in keyed_events
                        for disposition in sorted_dispositions
                    )
                    and any(
                        event.report_time is not None
                        and item["outcome"] == "overdue"
                        for event, item in zip(events, event_results)
                    )
                ):
                    final_state, reason_code = "non_compliant", "threshold_exceeded"
            elif unverified_events:
                final_state, reason_code = "data_gap", "semantic_extraction_unresolved"
            elif rule_id == "LX0609-06-04-02":
                handled = bool(event_results) and all(
                    item["outcome"] == "handled" for item in event_results
                )
                if handled:
                    final_state, reason_code = "compliant", "requirement_satisfied"
                elif not inputs.disposition_scope_complete:
                    # 覆盖未证时明确报 candidate_scope_incomplete（不再错报为 source_empty）。
                    final_state, reason_code = "data_gap", "candidate_scope_incomplete"
                else:
                    # #05 B：覆盖已证且确认完全无处置记录，由 06-04-02 主责判违规。
                    final_state, reason_code = "non_compliant", "required_document_missing"
                    additional_display_facts = {
                        "dedup_group_key": "critical_value:unhandled",
                        "is_deduction_counted": True,
                    }
            else:
                handled = bool(event_results) and all(
                    item["outcome"] == "timely" for item in event_results
                )
                unhandled_indexes = tuple(
                    index
                    for index, item in enumerate(event_results)
                    if item["outcome"] in {"unhandled", "unperformed_only"}
                )
                has_unknown_assertion = any(
                    event_results[index]["outcome"] == "unhandled"
                    and any(
                        disp.execution_state == "unknown"
                        for disp in dispositions_by_event[events[index].event_key]
                    )
                    for index in unhandled_indexes
                )
                has_late_unconfirmed = any(
                    item["outcome"] == "late_disposition_unconfirmed"
                    for item in event_results
                )
                if handled:
                    final_state, reason_code = (
                        "compliant",
                        "requirement_within_threshold",
                    )
                elif any(item["outcome"] == "overdue" for item in event_results):
                    # 已有明确首次处置超时记录时，违反事实已成立，不依赖评价终点。
                    final_state, reason_code = "non_compliant", "threshold_exceeded"
                elif unhandled_indexes:
                    maturity_checks = tuple(
                        _critical_value_maturity(
                            event=events[index], inputs=canonical_inputs
                        )
                        for index in unhandled_indexes
                    )
                    issue = next(
                        (item[1] for item in maturity_checks if item[1]),
                        None,
                    )
                    if issue:
                        final_state, reason_code = "data_gap", issue
                        display_facts = {
                            "verification_kind": (
                                "critical_value_evaluation_horizon_unavailable"
                            ),
                            "issue": issue,
                        }
                    elif any(item[0] for item in maturity_checks):
                        if has_late_unconfirmed:
                            final_state, reason_code = "data_gap", "linkage_unresolved"
                        elif has_unknown_assertion:
                            final_state, reason_code = "data_gap", "positive_assertion_not_explicit"
                        elif inputs.disposition_scope_complete:
                            # #05 B：已成熟且覆盖已证确认完全无处置记录 -> 06-04-02 主责判违规，
                            # 06-04-01 关联展示且同一缺陷不重复扣分。
                            final_state, reason_code = "not_applicable", "eligibility_not_met"
                            additional_display_facts = {
                                "dedup_group_key": "critical_value:unhandled",
                                "linked_primary_rule_id": "LX0609-06-04-02",
                                "is_deduction_counted": False,
                                "linked_defect_note": "确认完全无处置记录，已由危急值处置记录规则（LX0609-06-04-02）主责判违规，不重复扣分",
                            }
                        else:
                            # 覆盖未证时准确报 candidate_scope_incomplete（不再错报为 source_empty）。
                            final_state, reason_code = "data_gap", "candidate_scope_incomplete"
                    elif has_late_unconfirmed:
                        final_state, reason_code = "data_gap", "linkage_unresolved"
                    else:
                        final_state, reason_code = (
                            "not_applicable",
                            "evaluation_window_not_mature",
                        )
                        event_results = tuple(
                            {
                                **item,
                                **(
                                    {
                                        "outcome": "window_not_mature",
                                        "event_status": critical_event_status(
                                            rule_id=rule_id,
                                            outcome="window_not_mature",
                                        ),
                                    }
                                    if index in unhandled_indexes
                                    else {}
                                ),
                            }
                            for index, item in enumerate(event_results)
                        )
                        maturity_details = tuple(
                            item[2] for item in maturity_checks
                        )
                        additional_display_facts = {
                            "evaluation_window_mature": False,
                            "deadline_times": [
                                str(item.get("deadline_time") or "")
                                for item in maturity_details
                            ],
                            **(
                                {"evaluation_time": str(maturity_details[0]["evaluation_time"])}
                                if len(maturity_details) == 1
                                and "evaluation_time" in maturity_details[0]
                                else {}
                            ),
                            **(
                                {"evaluation_date": str(maturity_details[0]["evaluation_date"])}
                                if len(maturity_details) == 1
                                and "evaluation_date" in maturity_details[0]
                                else {}
                            ),
                        }
                else:
                    final_state, reason_code = "data_gap", "linkage_unresolved"

        if critical_items and display_facts is None and not critical_marker_conflict:
            display_facts = _display_facts(
                rule_id=rule_id,
                critical_items=critical_items,
                dispositions=sorted_dispositions,
                event_results=event_results,
                additional_facts=additional_display_facts,
            )
        outcomes.append(
            CriticalValueOutcome(
                rule_id=rule_id,
                final_state=final_state,
                reason_code=reason_code,
                display_facts=display_facts,
                overdue_evidence=tuple(overdue_evidence),
                selected_actions=tuple(selected_actions),
            )
        )
    return tuple(outcomes)


__all__ = [
    "CRITICAL_VALUE_RULE_IDS",
    "CRITICAL_VALUE_SOURCE_KEYS",
    "CRITICAL_VALUE_TIMELINESS_SOURCE_KEYS",
    "CriticalValueInput",
    "CriticalValueItem",
    "CriticalValueDisposition",
    "extract_explicit_first_disposition",
    "CriticalValueOutcome",
    "effective_disposition_elapsed_seconds",
    "evaluate_critical_value_rules",
    "select_critical_value_fact_refs",
]
