"""LX0609 危急值规则的受控确定性判定。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
import re
from typing import Mapping, Sequence


CRITICAL_VALUE_RULE_IDS = ("LX0609-06-04-01", "LX0609-06-04-02")
CRITICAL_VALUE_SOURCE_KEYS = (
    "labtest_master",
    "labtest_item_report",
    "crisis_value_record",
    "daily_course_record",
    "senior_course_record",
)
CRITICAL_VALUE_TIMELINESS_SOURCE_KEYS = (
    *CRITICAL_VALUE_SOURCE_KEYS,
    "evaluation_context.horizon",
)
_CRITICAL_MARKERS = ("PL", "PH")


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


@dataclass(frozen=True)
class CriticalValueOutcome:
    rule_id: str
    final_state: str
    reason_code: str
    display_facts: Mapping[str, object] | None = None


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


def _events(
    critical_items: tuple[CriticalValueItem, ...],
) -> tuple[tuple[_CriticalValueEvent, ...], bool]:
    """按检验报告/危急值事件归并项目；多事件不能靠时间猜测。"""

    keyed: dict[str, dict[datetime | None, list[CriticalValueItem]]] = {}
    unkeyed: list[CriticalValueItem] = []
    for item in critical_items:
        if item.event_key:
            keyed.setdefault(item.event_key, {}).setdefault(item.report_time, []).append(item)
        else:
            unkeyed.append(item)

    events: list[_CriticalValueEvent] = []
    conflicting_keys = set()
    for event_key, grouped_by_time in keyed.items():
        if len(grouped_by_time) > 1:
            conflicting_keys.add(event_key)
        for report_time, grouped_items in grouped_by_time.items():
            events.append(
                _CriticalValueEvent(
                    items=tuple(grouped_items),
                    event_key=event_key,
                    report_time=report_time,
                )
            )
    if len(critical_items) == 1 and unkeyed:
        events.append(
            _CriticalValueEvent(
                items=(unkeyed[0],),
                event_key=None,
                report_time=unkeyed[0].report_time,
            )
        )
    else:
        events.extend(
            _CriticalValueEvent(
                items=(item,),
                event_key=None,
                report_time=item.report_time,
            )
            for item in unkeyed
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
        (reference, item)
        for reference, item in item_refs
        if reference and _is_critical_item(item)
    )
    if (
        outcome.reason_code == "required_field_missing"
        and not critical_pairs
    ):
        # 已确认有检验主记录但没有明细时，只有主记录是可安全投影的证据。
        return unique(master_refs)
    if not critical_pairs:
        if outcome.reason_code == "trigger_absent_complete":
            # 无危急标记的明细是“不适用”否定结论实际消费的资料。
            return unique(tuple(reference for reference, _item in item_refs))
        return ()

    critical_refs = unique(tuple(reference for reference, _item in critical_pairs))
    if outcome.final_state == "data_gap" and outcome.reason_code in {
        "authoritative_time_missing", "authoritative_time_conflict",
    } and (outcome.display_facts or {}).get("event_results"):
        events, association_unproven = _events(tuple(item for _, item in critical_pairs))
        if not association_unproven:
            event_keys = {event.event_key for event in events if event.event_key is not None}
            return unique((*critical_refs, *(reference for reference, disposition in disposition_refs
                if disposition.event_key in event_keys
                or (len(events) == 1 and disposition.event_key is None))))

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

    events, association_unproven = _events(
        tuple(item for _reference, item in critical_pairs)
    )
    if association_unproven:
        return critical_refs

    keyed_events = {
        event.event_key: event for event in events if event.event_key is not None
    }
    matched_dispositions_by_event: dict[int, list[tuple[datetime, float, bool, str]]] = {
        index: [] for index, _event in enumerate(events)
    }
    event_indexes = {id(event): index for index, event in enumerate(events)}
    unmatched_disposition = False
    for reference, disposition in disposition_refs:
        event: _CriticalValueEvent | None = None
        if len(events) == 1 and disposition.event_key is None:
            event = events[0]
        elif disposition.event_key in keyed_events:
            event = keyed_events[disposition.event_key]
        else:
            unmatched_disposition = True
            continue
        if (
            elapsed := effective_disposition_elapsed_seconds(
                disposition.disposition_time, event.report_time
            )
        ) is not None and disposition.disposition_time is not None:
            matched_dispositions_by_event[event_indexes[id(event)]].append(
                (disposition.disposition_time, elapsed, disposition.is_first_disposition, reference)
            )

    if unmatched_disposition:
        return critical_refs
    # 执行器判定只消费每个事件报告后的最早有效处置（或明确声明的首次处置）；
    # 同刻多条无法进一步区分时，保留该最早时间的集合，绝不把后续处置扩展为本次证据。
    selected_disposition_refs: list[str] = []
    for candidates in matched_dispositions_by_event.values():
        if not candidates:
            continue
        timely_candidates = [item for item in candidates if 0 <= item[1] <= 6 * 3600]
        if timely_candidates:
            pool = timely_candidates
        else:
            explicit_first = [item for item in candidates if item[2]]
            pool = explicit_first if explicit_first else candidates
        earliest_time = min(value[0] for value in pool)
        selected_disposition_refs.extend(
            reference for value, _elapsed, _first, reference in pool if value == earliest_time
        )
    return unique((*critical_refs, *selected_disposition_refs))


def _event_display(
    *,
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
            if value.disposition_time is not None
        ],
        "event_results": list(event_results),
    }
    if rule_id == "LX0609-06-04-01":
        facts["threshold_hours"] = 6
        facts["actual_interval_hours"] = [
            item["interval_hours"]
            for item in event_results
            if isinstance(item.get("interval_hours"), (int, float))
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



_FIRST_DISPOSITION_EXPLICIT_TIME_PATTERN = re.compile(
    r"首次(?:危急值)?(?:有效)?(?:处置|处理)(?:时间)?\s*[:：]?\s*"
    r"(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*(?:[T ]\s*)?\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?(?:\s*(?:Z|[+-]\d{2}:?\d{2}))?)"
)
_FIRST_DISPOSITION_CLOCK_TIME_PATTERN = re.compile(
    r"首次(?:危急值)?(?:有效)?(?:处置|处理)(?:时间)?\s*[:：]?\s*(\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?)"
)
_FIRST_DISPOSITION_PHRASE_PATTERN = re.compile(
    r"首次(?:危急值)?(?:有效)?(?:处置|处理)"
)
_FIRST_DISPOSITION_TIME_MENTION_PATTERN = re.compile(
    r"首次(?:危急值)?(?:有效)?(?:处置|处理)时间"
)
_FIRST_DISPOSITION_DISQUALIFIER_PATTERN = re.compile(
    r"不详|未知|不明|未明确|未记录|未记载|未见|缺失|待核|待确认|待查|"
    r"无法确认|难以确认|尚未|暂未|仍未|并未|未实施|未行|未予|未执行|"
    r"未处置|未处理|未进行|未完成|取消|撤销|作废|拟|计划|准备|(?<!等)待(?!于)|将|并非|不是"
)
_FIRST_DISPOSITION_AFFIRMATIVE_PATTERN = re.compile(
    r"(?:本次|此|系|属)(?:为|系)?首次(?:危急值)?(?:有效)?(?:处置|处理)"
    r"|(?:已完成|已实施|已执行|已行|已予|已作|已进行|完成|实施).{0,12}首次(?:危急值)?(?:有效)?(?:处置|处理)"
    r"|首次(?:危急值)?(?:有效)?(?:处置|处理).{0,12}(?:已完成|已实施|已执行|已行|已予|已作|已处置|已处理|已进行|已落实)"
)
_FIRST_DISPOSITION_SENTENCE_SPLIT_PATTERN = re.compile(r"[。；;！？!?\r\n]+")
_FIRST_DISPOSITION_CLAUSE_SPLIT_PATTERN = re.compile(r"[。；;！？!?\r\n，,]+")


def _parse_critical_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            from zoneinfo import ZoneInfo

            return value.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        return value
    text = str(value or "").strip()
    if not text:
        return None
    normalized = (
        text.replace("年", "-")
        .replace("月", "-")
        .replace("日", " ")
        .replace("：", ":")
        .replace("/", "-")
    )
    normalized = re.sub(r"\s+", " ", normalized).strip()
    # 兼容 YYYY-M-D 补零
    date_match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](.+))?$", normalized)
    if date_match:
        year, month, day, rest = date_match.groups()
        prefix = f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
        if not rest:
            return None
        rest = re.sub(r"\s*:\s*", ":", rest.strip())
        normalized = f"{prefix} {rest}"
    if not re.search(r"\d{1,2}:\d{2}", normalized):
        return None
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        from zoneinfo import ZoneInfo

        parsed = parsed.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    return parsed


def extract_explicit_first_disposition(
    row: Mapping[str, object],
    row_time: datetime | None,
) -> tuple[datetime | None, bool, bool]:
    """解析处置行中明确声明的首次有效处置时间与首次标志。

    返回 ``(disposition_time, is_first_disposition, has_structured_first_time)``：
    - 结构化 ``first_disposition_time`` 非空时优先采信（解析失败返回 ``None`` 以暴露时间缺口）；
    - 结构化 ``is_first_disposition=True`` 采信行权威时间并标记为首次处置；
    - 文书标题/正文明确出现肯定语义的「首次处置时间」「首次危急值处置」等表述时，
      若附带明确时间则优先解析该时间，否则采信行权威时间并标记为首次处置。
    """

    raw_flag = row.get("is_first_disposition")
    explicit_false = (raw_flag is False) or (
        isinstance(raw_flag, str) and raw_flag.strip().lower() in {"false", "0", "no", "否"}
    )
    explicit_true = (raw_flag is True) or (
        isinstance(raw_flag, str) and raw_flag.strip().lower() in {"true", "1", "yes", "是"}
    )
    raw_first_time = row.get("first_disposition_time")
    if raw_first_time is not None and str(raw_first_time).strip():
        parsed_first = _parse_critical_datetime(raw_first_time)
        return parsed_first, not explicit_false, True
    if explicit_false:
        return row_time, False, False

    def _extract_from_text(text: str, *, is_title: bool) -> tuple[datetime | None, bool, bool] | None:
        for sentence in _FIRST_DISPOSITION_SENTENCE_SPLIT_PATTERN.split(text):
            sentence_text = sentence.strip()
            if not sentence_text or _FIRST_DISPOSITION_PHRASE_PATTERN.search(sentence_text) is None:
                continue
            clauses = [
                clause.strip()
                for clause in _FIRST_DISPOSITION_CLAUSE_SPLIT_PATTERN.split(sentence_text)
                if clause.strip()
            ]
            for index, clause_text in enumerate(clauses):
                phrase_match = _FIRST_DISPOSITION_PHRASE_PATTERN.search(clause_text)
                if phrase_match is None:
                    continue
                if _FIRST_DISPOSITION_DISQUALIFIER_PATTERN.search(clause_text):
                    continue
                following = "，".join(clauses[index + 1 :])
                # 若同句后续分句直接对该“首次处置”给出否定/未实施/不详（且当前分句未见明确时间与肯定完成词），拒绝误判
                if (
                    following
                    and not _FIRST_DISPOSITION_EXPLICIT_TIME_PATTERN.search(clause_text)
                    and not _FIRST_DISPOSITION_CLOCK_TIME_PATTERN.search(clause_text)
                    and not _FIRST_DISPOSITION_AFFIRMATIVE_PATTERN.search(clause_text)
                    and re.match(
                        r"^(?:但|且|仍|目前)?(?:不详|未知|不明|未明确|尚未|暂未|仍未|并未|未实施|未行|未予|未执行|未处置|未处理|未进行|未完成|取消|撤销|作废|并非|不是|拟|计划|准备|待|将)",
                        following,
                    )
                ):
                    continue
                explicit_dt = _FIRST_DISPOSITION_EXPLICIT_TIME_PATTERN.search(clause_text)
                if explicit_dt is not None:
                    parsed_dt = _parse_critical_datetime(explicit_dt.group(1))
                    if parsed_dt is not None:
                        return parsed_dt, True, False
                clock_match = _FIRST_DISPOSITION_CLOCK_TIME_PATTERN.search(clause_text)
                if clock_match is not None and row_time is not None:
                    clock_parts = [
                        int(part.strip()) for part in re.split(r"[:：]", clock_match.group(1))
                    ]
                    hour, minute = clock_parts[0], clock_parts[1]
                    second = clock_parts[2] if len(clock_parts) > 2 else 0
                    if 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59:
                        candidate = datetime(
                            row_time.year,
                            row_time.month,
                            row_time.day,
                            hour,
                            minute,
                            second,
                        )
                        if candidate <= row_time:
                            return candidate, True, False
                # 只提及“首次处置时间”但未提供有效时间时，绝不回退采用 row_time
                if _FIRST_DISPOSITION_TIME_MENTION_PATTERN.search(clause_text):
                    continue
                if is_title or _FIRST_DISPOSITION_AFFIRMATIVE_PATTERN.search(clause_text):
                    return row_time, True, False
        return None

    title = str(row.get("document_title") or "").strip()
    if title:
        title_hit = _extract_from_text(title, is_title=True)
        if title_hit is not None:
            return title_hit
    content = str(row.get("record_content") or "").strip()
    if content:
        content_hit = _extract_from_text(content, is_title=False)
        if content_hit is not None:
            return content_hit

    return row_time, explicit_true, False


def _select_event_disposition_and_outcome(
    *,
    rule_id: str,
    event: _CriticalValueEvent,
    dispositions: Sequence[CriticalValueDisposition],
) -> tuple[datetime | None, float | None, str]:
    valid: list[tuple[datetime, float, bool]] = []
    for disp in dispositions:
        if disp.disposition_time is None:
            continue
        elapsed = effective_disposition_elapsed_seconds(
            disp.disposition_time, event.report_time
        )
        if elapsed is not None:
            valid.append((disp.disposition_time, elapsed, disp.is_first_disposition))
    if not valid:
        return None, None, "unhandled"
    if rule_id == "LX0609-06-04-02":
        first = min(item[0] for item in valid)
        return first, None, "handled"
    timely_candidates = [item for item in valid if 0 <= item[1] <= 6 * 3600]
    if timely_candidates:
        chosen = min(timely_candidates, key=lambda item: item[0])
        return chosen[0], chosen[1] / 3600, "timely"
    explicit_first_candidates = [item for item in valid if item[2]]
    if explicit_first_candidates:
        chosen = min(explicit_first_candidates, key=lambda item: item[0])
        return chosen[0], chosen[1] / 3600, "overdue"
    chosen = min(valid, key=lambda item: item[0])
    return chosen[0], chosen[1] / 3600, "late_disposition_unconfirmed"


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
    critical_items = tuple(item for item in inputs.items if _is_critical_item(item))
    critical_marker_conflict = any(
        _critical_display_flag(item) is None for item in critical_items
    )
    events, event_association_unproven = _events(critical_items)
    report_times = tuple(event.report_time for event in events)
    outcomes: list[CriticalValueOutcome] = []
    confirmed_time_outcomes = _confirmed_independent_time_outcomes(
        rule_ids=selected, inputs=inputs, critical_items=critical_items,
    )

    for rule_id in selected:
        if rule_id in confirmed_time_outcomes:
            outcomes.append(confirmed_time_outcomes[rule_id])
            continue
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
            final_state, reason_code = "not_applicable", "trigger_absent_complete"
        elif critical_marker_conflict:
            final_state, reason_code = "data_gap", "required_field_missing"
        elif inputs.crisis_error and not (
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
        elif event_association_unproven and inputs.dispositions:
            final_state, reason_code = "data_gap", "association_failed"
            event_results = tuple(
                _event_display(
                    event=event,
                    disposition_time=None,
                    outcome="association_failed",
                )
                for event in events
            )
        else:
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
            for disposition in inputs.dispositions:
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

            # 先确认同一事件的处置存在性，再核对时间；坏时间不能变成无记录。
            timing_issues: dict[str | None, str] = {}
            for event in events:
                if event.event_key in conflicting_event_keys:
                    continue
                values = dispositions_by_event[event.event_key]
                valid = [
                    (disp.disposition_time, elapsed)
                    for disp in values
                    if (elapsed := effective_disposition_elapsed_seconds(disp.disposition_time, event.report_time)) is not None
                ]
                sufficient = bool(valid) if rule_id == "LX0609-06-04-02" else any(
                    0 <= elapsed <= 6 * 3600
                    for _value, elapsed in valid
                )
                if sufficient:
                    continue
                if any(disp.disposition_time is None for disp in values):
                    timing_issues[event.event_key] = "authoritative_time_missing"
                elif any(
                    disp.disposition_time is not None
                    and event.report_time is not None
                    and effective_disposition_elapsed_seconds(disp.disposition_time, event.report_time) is None
                    for disp in values
                ):
                    timing_issues[event.event_key] = "authoritative_time_conflict"

            if unmatched_dispositions or conflicting_event_keys:
                final_state, reason_code = "data_gap", "association_failed"
                if unmatched_dispositions:
                    event_results = tuple(
                        _event_display(
                            event=event,
                            disposition_time=None,
                            outcome="association_failed",
                        )
                        for event in events
                    )
                else:
                    conflict_results = []
                    for event in events:
                        if event.event_key in conflicting_event_keys:
                            conflict_results.append(
                                _event_display(
                                    event=event,
                                    disposition_time=None,
                                    outcome="association_failed",
                                )
                            )
                        elif event.event_key in timing_issues:
                            conflict_results.append(
                                _event_display(
                                    event=event,
                                    disposition_time=None,
                                    outcome=timing_issues[event.event_key],
                                )
                            )
                        else:
                            first, interval, event_outcome = _select_event_disposition_and_outcome(
                                rule_id=rule_id,
                                event=event,
                                dispositions=dispositions_by_event[event.event_key],
                            )
                            conflict_results.append(
                                _event_display(
                                    event=event,
                                    disposition_time=first,
                                    interval_hours=interval if rule_id == "LX0609-06-04-01" else None,
                                    outcome=event_outcome,
                                )
                            )
                    event_results = tuple(conflict_results)
            elif timing_issues:
                final_state, reason_code = "data_gap", next(iter(timing_issues.values()))
                results = []
                for event in events:
                    issue = timing_issues.get(event.event_key)
                    if issue:
                        results.append(_event_display(
                            event=event,
                            disposition_time=None,
                            interval_hours=None,
                            outcome=issue,
                        ))
                    else:
                        first, interval, event_outcome = _select_event_disposition_and_outcome(
                            rule_id=rule_id,
                            event=event,
                            dispositions=dispositions_by_event[event.event_key],
                        )
                        results.append(_event_display(
                            event=event,
                            disposition_time=first,
                            interval_hours=interval if rule_id == "LX0609-06-04-01" else None,
                            outcome=event_outcome,
                        ))
                event_results = tuple(results)
                # 06-04-02 只核处置存在性：报告时间可靠、来源完整、归属已核清的前提下，某报告
                # 完全没有指向它的处置记录即确定未处置，不能被另一报告的处置时间问题掩盖；
                # 时间待核的报告保持原状，不列为未处置。
                if rule_id == "LX0609-06-04-02" and any(
                    item["outcome"] == "unhandled" for item in event_results
                ):
                    final_state, reason_code = "non_compliant", "required_document_missing"
                # 06-04-01：每份报告均有可区分业务键、全部处置均可归属到已知报告、且某报告自身
                # 报告时间与明确首次处置时间完整并已确认超过6小时时限，另一报告的处置时间问题
                # 不能掩盖该已确认超时；时间待核报告在 event_results 中保持原状单列。
                elif (
                    rule_id == "LX0609-06-04-01"
                    and not event_association_unproven
                    and not unmatched_dispositions
                    and all(event.event_key is not None for event in events)
                    and len({event.event_key for event in events}) == len(events)
                    and all(
                        disposition.event_key in keyed_events
                        for disposition in inputs.dispositions
                    )
                    and any(
                        event.report_time is not None
                        and item["outcome"] == "overdue"
                        for event, item in zip(events, event_results)
                    )
                ):
                    final_state, reason_code = "non_compliant", "threshold_exceeded"
            elif rule_id == "LX0609-06-04-02":
                results = []
                for event in events:
                    first, _interval, event_outcome = _select_event_disposition_and_outcome(
                        rule_id=rule_id,
                        event=event,
                        dispositions=dispositions_by_event[event.event_key],
                    )
                    results.append(_event_display(
                        event=event,
                        disposition_time=first,
                        outcome=event_outcome,
                    ))
                event_results = tuple(results)
                handled = bool(event_results) and all(
                    item["outcome"] == "handled" for item in event_results
                )
                final_state = "compliant" if handled else "non_compliant"
                reason_code = (
                    "requirement_satisfied" if handled else "required_document_missing"
                )
            else:
                results = []
                for event in events:
                    first, interval, event_outcome = _select_event_disposition_and_outcome(
                        rule_id=rule_id,
                        event=event,
                        dispositions=dispositions_by_event[event.event_key],
                    )
                    results.append(_event_display(
                        event=event,
                        disposition_time=first,
                        interval_hours=interval,
                        outcome=event_outcome,
                    ))
                event_results = tuple(results)
                handled = bool(event_results) and all(
                    item["outcome"] == "timely" for item in event_results
                )
                unhandled_indexes = tuple(
                    index
                    for index, item in enumerate(event_results)
                    if item["outcome"] == "unhandled"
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
                            event=events[index], inputs=inputs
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
                        final_state = "data_gap"
                        reason_code = (
                            "linkage_unresolved"
                            if has_late_unconfirmed
                            else "source_empty"
                        )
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
                                    {"outcome": "window_not_mature"}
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
                dispositions=inputs.dispositions,
                event_results=event_results,
                additional_facts=additional_display_facts,
            )
        outcomes.append(
            CriticalValueOutcome(
                rule_id=rule_id,
                final_state=final_state,
                reason_code=reason_code,
                display_facts=display_facts,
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
