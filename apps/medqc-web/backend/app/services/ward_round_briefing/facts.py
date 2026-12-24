"""结构化事实与院内首查时限（统一产出不可变 Fact，绝不提前依赖展示文本）。"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from ..luxian_0609.basic_timeliness_facts import (
    CourseRoundRole,
    classify_course_round_role,
    is_generic_upper_physician_round,
)
from .model import (
    ABNORMAL_FLAGS,
    Fact,
    SourceRef,
    canonical_lab_metric,
    classify_order_category,
    lab_panel_key,
    make_stable_id,
    stamp,
    validate_source_times,
)
from .sources import (
    COURSES,
    LABELS,
    ORDERS,
    REPORTS,
    Event,
    Row,
    first,
    is_row_inactive,
    parse_time,
    visible_order_status,
)

_ABNORMAL = ABNORMAL_FLAGS
_POSITIVE = re.compile(r"(?<![未非无])阳性|(?<![未无不])(?:检出|查见|发现)|^\+{1,4}$")
_MICRO_CULTURE_RE = re.compile(r"培养|药敏|病原|微生物|抗酸|结核|真菌|涂片|NGS", re.I)
_MICRO_NEGATIVE_RE = re.compile(
    r"无细菌生长|未见细菌|未检出|无菌生长|阴性|未见明显|正常菌群|未生长|无真菌|未见真菌|未培养出|^[-−]+$"
)
_NUMERIC_ONLY_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_DELAYED_REPORT_LOOKBACK = timedelta(hours=24)
_RECENT_LAB_BASELINE_LOOKBACK = timedelta(hours=48)
_ORDER_LEADING_TAG_RE = re.compile(r"^(?:[（(][^()（）]{1,12}[)）])+")
_ORDER_CANCELED_RE = re.compile(r"取消|撤销|作废")


def normalize_order_key(row: Row, display_name: str = "") -> str:
    """结构化归一化医嘱名称（去除集采/厂家前缀括号及规格包装后缀），用于识别窗前同名持续续开医嘱。"""
    raw = display_name or first(row, "generic_name", "order_name", "order_item_name", "drug_name", "brand_name")
    clean = str(raw or "").strip()
    if not clean:
        return ""
    clean = _ORDER_LEADING_TAG_RE.sub("", clean).strip()
    head = re.split(r"[（(]", clean, maxsplit=1)[0].strip()
    candidate = head if len(head) >= 2 else clean
    return re.sub(r"[\s*·•\-—_]+", "", candidate).lower()


def _is_positive_micro_report(item: str, value: str, subject: str = "") -> bool:
    """识别直接回报致病菌名（无 H/L 标记且无“阳性”字样）的微生物培养/病原学阳性报告。"""
    if not value or _NUMERIC_ONLY_RE.fullmatch(value.strip()):
        return False
    if not (_MICRO_CULTURE_RE.search(item) or _MICRO_CULTURE_RE.search(subject)):
        return False
    return not _MICRO_NEGATIVE_RE.search(value.strip())


def source(event: Event, role: str = "current") -> SourceRef:
    return event.source_ref(role=role)  # type: ignore[arg-type]


def highlighted(fact: Fact) -> bool:
    return fact.is_highlighted


def deadlines(events: list[Event], admission: datetime | None, end: datetime, gaps: list[str]) -> list[str]:
    if not admission:
        return ["入院时间不明确，无法计算首次查房时限"]
    records = [e for e in events if e.is_round and e.time >= admission]
    result = []
    for hours, name in ((48, "主治及以上首次查房"), (72, "最高级别首次查房")):
        limit = admission + timedelta(hours=hours)
        if any(
            e.time <= limit
            and (
                classify_course_round_role(e.row, source_key=e.table) is CourseRoundRole.SENIOR
                or is_generic_upper_physician_round(e.row, source_key=e.table)
                or (
                    hours == 48
                    and classify_course_round_role(e.row, source_key=e.table) is CourseRoundRole.ATTENDING_OR_ABOVE
                )
            )
            for e in records
        ):
            continue
        remaining = int((limit - end).total_seconds())
        state = "已到时限" if remaining <= 0 else f"剩余 {remaining // 3600} 小时 {remaining % 3600 // 60} 分"
        if not records or any(g.startswith(tuple(LABELS[t] for t in COURSES)) for g in gaps):
            state += " · 资料不足，请核实"
        else:
            state += " · 未匹配到时限内记录"
        result.append(f"{name} · {hours} 小时 · {limit:%m-%d %H:%M} 前 · {state}")
    return result


def canonical_lab_id(row: Row, item: str, *, specimen: str = "") -> str:
    return canonical_lab_metric(first(row, "item_code"), item, specimen=specimen)


def _format_delta(delta: Decimal) -> str:
    normalized = delta.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if delta > 0:
        return f"+{text}"
    return text


def _lab_fact(
    event: Event,
    history: dict[tuple[str, str, str], tuple[Event, Decimal | None, bool]],
    masters: dict[str, Row],
    latest: dict[tuple[str, str, str], list[int]],
    facts_list: list[Fact],
    in_window: bool,
) -> Fact | None:
    row = event.row
    item = first(row, "item_name", "item_abbreviation", "item_code")
    value, unit = first(row, "result"), first(row, "unit")
    note = first(row, "remark", "remarks", "comment")
    if not item or not (value or note):
        return None
    test_id = first(row, "test_id")
    master = masters.get(test_id, {})
    sample = first(row, "specimen") or first(master, "specimen")
    subject = first(master, "labtest_subject")
    metric = canonical_lab_metric(first(row, "item_code"), item, specimen=sample)
    key = (metric, sample, unit)
    flag = first(row, "abnormal_indicator")
    is_abnormal = flag.upper() in ABNORMAL_FLAGS
    is_micro_pos = _is_positive_micro_report(item, value, subject)
    is_notable = (
        item in ("备注", "报告备注", "检验备注")
        or bool(note)
        or bool(_POSITIVE.search(value))
        or is_micro_pos
    )
    display_item = item
    if is_micro_pos and sample and sample not in item:
        display_item = f"{sample}·{item.rstrip(':：')}"
    batch_id = f"test:{test_id}" if test_id else f"time:{event.table}:{stamp(event.time)}"

    # 判断数值与同指标/同标本/同单位的前值可比性
    numeric_match = bool(sample and unit and re.fullmatch(r"-?\d{1,16}(?:\.\d{1,10})?", value))
    current_num = Decimal(value) if numeric_match else None
    is_comparable = False
    has_change = False
    prev_was_abnormal = False
    previous_value = ""
    delta_str = ""
    delta_num: Decimal | None = None
    same_time_conflict = False
    sources_list: list[SourceRef] = [event.source_ref("current")]

    previous = history.get(key)
    if current_num is not None:
        if previous and previous[0].time < event.time and previous[1] is not None:
            before, prev_num, prev_abn = previous
            is_comparable = True
            delta_num = current_num - prev_num
            has_change = delta_num != 0
            prev_was_abnormal = prev_abn
            previous_value = str(prev_num)
            delta_str = _format_delta(delta_num)
            sources_list.append(before.source_ref("previous"))
        if previous and previous[0].time == event.time:
            same_time_conflict = True
            history[key] = (event, None, is_abnormal or previous[2])
        else:
            history[key] = (event, current_num, is_abnormal)
    else:
        history.pop(key, None)

    fact = Fact(
        fact_id=make_stable_id("lab", metric, sample, unit, value, flag, stamp(event.time), event.doc_id),
        kind="检验",
        event_time=event.time,
        sources=tuple(sources_list),
        metric=metric,
        panel_key=lab_panel_key(metric),
        display_name=display_item,
        value_raw=value,
        value_num=current_num,
        unit=unit,
        specimen=sample,
        reference_range=first(row, "reference_range"),
        flag=flag,
        is_abnormal=is_abnormal,
        is_notable=is_notable,
        is_comparable=is_comparable,
        has_change=has_change,
        prev_was_abnormal=prev_was_abnormal,
        previous_value=previous_value,
        delta=delta_str,
        delta_num=delta_num,
        same_time_conflict=same_time_conflict,
        batch_id=batch_id,
        lab_remark=note if note != value else "",
    )

    if not in_window:
        return fact

    # 窗口内同码同标本同单位的较早记录标 superseded；同刻多值并列标 same_time_conflict 不猜最新。
    if sample and unit and item not in ("备注", "报告备注", "检验备注"):
        batch_indices = latest.setdefault(key, [])
        if batch_indices and facts_list[batch_indices[0]].event_time < event.time:
            for old_idx in batch_indices:
                facts_list[old_idx] = replace(facts_list[old_idx], superseded=True)
            batch_indices.clear()
        elif batch_indices and facts_list[batch_indices[0]].event_time == event.time:
            fact = replace(fact, same_time_conflict=True)
            for old_idx in batch_indices:
                facts_list[old_idx] = replace(facts_list[old_idx], same_time_conflict=True)
        batch_indices.append(len(facts_list))
    return fact


_EMPTY_NOTE = re.compile(
    r"(?:(?:查房内容|病程记录|记录者|记录医[师生]|签名|上级医师|主治医师|住院医师|医[师生]|护士|"
    r"会诊意见|病情变化|同前|遵嘱执行|注意|继续|密切|观察|无内容|暂无|未填写|空白)[\s:：。；;，,、_—\-□]*)+"
)


def _note_text(text: str) -> str:
    if not re.search(r"[A-Za-z0-9\u4e00-\u9fff]", text) or _EMPTY_NOTE.fullmatch(text.strip()):
        return ""
    if re.fullmatch(
        r"(?:(?:[主治副任住院经管上级]{0,4}(?:医师|医生|护士))?(?:签名|记录者)[：:]\s*[\u4e00-\u9fff]{0,4}\s*)+",
        text,
    ):
        return ""
    return text


def changes(
    events: list[Event],
    start: datetime,
    anchor: datetime | None,
    masters: dict[str, Row],
    gaps: list[str],
    *,
    end: datetime | None = None,
    replay: bool = False,
) -> list[Fact]:
    facts: list[Fact] = []
    history: dict[tuple[str, str, str], tuple[Event, Decimal | None, bool]] = {}
    latest: dict[tuple[str, str, str], list[int]] = {}
    prior_orders: dict[tuple[str, str], list[tuple[datetime, bool]]] = {}
    late = 0
    for event in events:
        row, table = event.row, event.table
        in_window = not (event.time < start or (anchor and event.time == start))
        recent_pre_window = (not in_window) and (start - _DELAYED_REPORT_LOOKBACK <= event.time <= start)
        if table in ORDERS and not in_window:
            pre_name = first(row, "order_name", "order_item_name", "generic_name", "brand_name", "drug_name")
            pre_status = visible_order_status(row, end, replay=replay)
            canceled_dt = parse_time(row.get("canceled_datetime") or row.get("cancel_datetime"))
            is_visible_canceled = bool(
                _ORDER_CANCELED_RE.search(pre_status)
                or (
                    canceled_dt is not None
                    and (end is None or (canceled_dt < end if replay else canceled_dt <= end))
                )
            )
            if pre_name and not is_visible_canceled:
                order_key = normalize_order_key(row, pre_name)
                if order_key:
                    is_active_long_term = False
                    has_exec_evidence = False
                    if table == "inpat_drug_order":
                        repeat_raw = first(row, "repeat_indicator", "order_type", "order_class", "long_term_flag")
                        stop_dt = parse_time(row.get("stop_datetime") or row.get("end_datetime"))
                        is_visible_stopped = bool(
                            stop_dt is not None
                            and (end is None or (stop_dt < end if replay else stop_dt <= end))
                            and stop_dt < start
                        )
                        is_active_long_term = ("长期" in repeat_raw or repeat_raw == "1") and not is_visible_stopped
                        carried_dt = parse_time(row.get("carried_datetime"))
                        carried_ok = bool(
                            carried_dt is not None
                            and event.time <= carried_dt
                            and (end is None or (carried_dt < end if replay else carried_dt <= end))
                        )
                        has_exec_evidence = carried_ok or (
                            carried_dt is None and pre_status in {"执行", "已执行", "在执行", "执行中"}
                        )
                    prior_orders.setdefault((table, order_key), []).append(
                        (event.time, is_active_long_term, pre_status, has_exec_evidence)
                    )
            if event.time < start <= event.visible:
                late += 1
            continue
        if table == REPORTS[0]:
            fact = _lab_fact(event, history, masters, latest, facts, in_window)
            if not in_window:
                # 微生物培养/病原学阳性报告属典型延迟回报，若在查房窗口起点前 24h 内刚回报且严守 end 截点，补入 facts 避免漏报。
                if fact is not None and recent_pre_window:
                    master = masters.get(first(row, "test_id"), {})
                    if _is_positive_micro_report(
                        first(row, "item_name", "item_abbreviation", "item_code"),
                        fact.value_raw,
                        first(master, "labtest_subject"),
                    ):
                        if end is None or validate_source_times(fact, end, replay=replay):
                            facts.append(fact)
                        continue
                if event.time < start <= event.visible:
                    late += 1
                continue
            if fact is not None:
                if end is None or validate_source_times(fact, end, replay=replay):
                    facts.append(fact)
            continue

        # 病理报告同属延迟回报关键结果，窗口起点前 24h 内回报亦纳入复核。
        if not in_window and not (table == "pathology_exam_report" and recent_pre_window):
            if event.time < start <= event.visible:
                late += 1
            continue

        kind = LABELS[table]
        display_name = ""
        order_category = None
        order_status = ""
        order_prior_count = 0
        order_prior_days = 0
        order_prior_first_time: datetime | None = None
        order_prior_last_time: datetime | None = None
        order_prior_statuses: tuple[str, ...] = ()
        order_prior_executed_count = 0
        order_is_continuation = False
        order_id_val = ""
        local_text = ""

        if table in ORDERS:
            display_name = first(row, "order_name", "order_item_name", "generic_name", "brand_name", "drug_name")
            order_status = visible_order_status(row, end, replay=replay)
            order_id_val = first(row, "order_id", "document_id")
            if not display_name:
                gaps.append(f"{LABELS[table]}部分记录缺少可展示内容")
                continue
            order_type = first(row, "order_type", "order_class", "item_class")
            order_category = classify_order_category(display_name, order_type=order_type)
            # 纯计费/床位/空调/诊查费及结构化材料/耗材非药品医嘱直接过滤，避免污染左侧原始事实明细。
            if table == "inpat_nondrug_order" and order_category == "consumable":
                continue
            order_key = normalize_order_key(row, display_name)
            prev_entries = prior_orders.get((table, order_key), ()) if order_key else ()
            if prev_entries:
                prev_times = [dt for dt, _, _, _ in prev_entries]
                order_prior_count = len(prev_times)
                order_prior_days = len({dt.date() for dt in prev_times})
                order_prior_first_time = min(prev_times)
                order_prior_last_time = max(prev_times)
                order_prior_statuses = tuple(dict.fromkeys(st for _, _, st, _ in prev_entries if st))
                order_prior_executed_count = sum(1 for _, _, _, ex in prev_entries if ex)
                # 仅当窗口前存在明确未停用的结构化长期医嘱时才标注持续续开；
                # 严禁仅凭时间间隔、同名或开立次数推断连续续配。
                if table == "inpat_drug_order":
                    order_is_continuation = any(flag for _, flag, _, _ in prev_entries)
            local_text = " · ".join(filter(None, (display_name, order_status)))
        elif table in REPORTS:
            display_name = first(row, "exam_item_name", "exam_name", "item_name", "specimen_name", "exam_type")
            order_id_val = first(row, "order_id")
            conclusion = first(
                row,
                "exam_conclusion",
                "conclusion",
                "exam_impression",
                "impression",
                "diagnosis",
                "exam_result",
                "summary_text",
                "record_content",
            )
            note = first(row, "remark", "remarks", "comment")
            if note and note not in conclusion:
                conclusion = " · ".join(filter(None, (note, conclusion)))
            if not conclusion:
                gaps.append(f"{LABELS[table]}部分记录缺少可展示内容")
                continue
            local_text = " · ".join(filter(None, (display_name, conclusion)))
        else:
            raw_text = (
                _note_text(event.body)
                if table in (*COURSES, "consultation_record", "nursing_record")
                else event.body
            )
            if table in COURSES:
                kind = "病程转述"
            if not raw_text:
                gaps.append(f"{LABELS[table]}部分记录缺少可展示内容")
                if table != "crisis_value_record":
                    continue
                raw_text = "已见危急值记录，请查阅原文"
            local_text = raw_text

        clipped = local_text[:240] + ("…" if len(local_text) > 240 else "")
        fact = Fact(
            fact_id=make_stable_id("fact", table, kind, stamp(event.time), display_name, clipped, event.doc_id),
            kind=kind,
            event_time=event.time,
            sources=(event.source_ref("current"),),
            display_name=display_name,
            order_category=order_category,
            order_status=order_status,
            order_prior_count=order_prior_count,
            order_prior_days=order_prior_days,
            order_prior_first_time=order_prior_first_time,
            order_prior_last_time=order_prior_last_time,
            order_prior_statuses=order_prior_statuses,
            order_prior_executed_count=order_prior_executed_count,
            order_is_continuation=order_is_continuation,
            order_id=order_id_val,
            local_text=clipped,
        )
        if end is None or validate_source_times(fact, end, replay=replay):
            facts.append(fact)

    if late:
        gaps.append(f"{late} 条较早资料在窗口内提交或更新，未作为新增变化")

    def _sort_key(fact: Fact) -> tuple:
        return (
            not fact.is_critical,
            fact.superseded,
            not fact.is_highlighted,
            -fact.event_time.timestamp(),
            fact.kind,
            fact.metric,
            fact.display_name,
            fact.local_text,
            fact.flag,
            fact.previous_value,
        )

    return sorted(facts, key=_sort_key)


def visible_lab_master_rows(rows: list[Row], end: datetime, replay: bool) -> list[Row]:
    """严格按截点过滤检验申请主表，只返回当时合法可见的具体行（回放严禁透出后续修订）。"""
    visible: list[Row] = []
    for row in rows:
        if is_row_inactive(row):
            continue
        key = first(row, "test_id", "report_no")
        if not key:
            continue
        request = parse_time(row.get("request_datetime"))
        if row.get("request_datetime") and request is None:
            continue
        if request and (request > end or (replay and request == end)):
            continue
        non_replay_vis_fields = ("submit_datetime", "submit_time", "review_datetime", "available_at")
        non_replay_times = [parse_time(row[k]) for k in non_replay_vis_fields if row.get(k)]
        if any(t is None or (t >= end if replay else t > end) for t in non_replay_times):
            continue
        if replay:
            replay_fields = ("update_time", "last_modified_datetime", "create_time", "request_datetime")
            replay_times = [parse_time(row[k]) for k in replay_fields if row.get(k)]
            has_replay_vis = any(
                row.get(k)
                for k in ("update_time", "last_modified_datetime", "available_at", "submit_datetime", "submit_time", "review_datetime")
            )
            if not has_replay_vis or any(t is None or t >= end for t in replay_times):
                continue
        visible.append(row)
    return visible


def lab_masters_from_rows(visible_rows: list[Row]) -> dict[str, Row]:
    """基于已过滤主表行确定性构建 test_id -> master 映射；同号多行存在不同标本时不按顺序猜测。"""
    grouped: dict[str, list[Row]] = {}
    for row in visible_rows:
        key = first(row, "test_id", "report_no")
        if key:
            grouped.setdefault(key, []).append(row)
    masters: dict[str, Row] = {}
    for key, items in grouped.items():
        if len(items) == 1:
            masters[key] = items[0]
        else:
            specimens = {first(r, "specimen", "specimen_name", "sample_type", "sample_name") for r in items}
            specimens.discard("")
            if len(specimens) > 1:
                masters[key] = {}
            else:
                masters[key] = sorted(
                    items,
                    key=lambda r: (
                        first(r, "update_time", "last_modified_datetime", "request_datetime"),
                        first(r, "labtest_subject", "specimen", "specimen_name"),
                    ),
                )[-1]
    return masters


def lab_masters(rows: list[Row], end: datetime, replay: bool) -> dict[str, Row]:
    return lab_masters_from_rows(visible_lab_master_rows(rows, end, replay))


def extract_recent_lab_baselines(
    events: list[Event],
    start: datetime,
    anchor: datetime | None,
    masters: dict[str, Row],
    in_window_facts: list[Fact],
    *,
    end: datetime,
    replay: bool = False,
) -> list[Fact]:
    """提取窗前 48 小时内尚未在当前窗口复查的异常/变化检验基线（避免短窗口刚切掉术后急查检验导致盲区）。"""
    in_window_keys = {
        (f.metric, f.specimen, f.unit)
        for f in in_window_facts
        if f.kind == "检验" and not f.superseded
    }
    cutoff_lower = end - _RECENT_LAB_BASELINE_LOOKBACK
    history: dict[tuple[str, str, str], tuple[Event, Decimal | None, bool]] = {}
    latest_dummy: dict[tuple[str, str, str], list[int]] = {}
    scratch: list[Fact] = []
    latest_pre: dict[tuple[str, str, str], Fact] = {}

    for event in events:
        if event.table != REPORTS[0]:
            continue
        in_window = not (event.time < start or (anchor and event.time == start))
        if in_window:
            continue
        fact = _lab_fact(event, history, masters, latest_dummy, scratch, in_window=False)
        if fact is None or event.time < cutoff_lower:
            continue
        key = (fact.metric, fact.specimen, fact.unit)
        if key in in_window_keys:
            continue
        if validate_source_times(fact, end, replay=replay):
            latest_pre[key] = fact

    baselines = [
        replace(f, background_only=True)
        for f in latest_pre.values()
        if f.is_abnormal or f.is_notable or f.is_recovered_from_abnormal
    ]
    baselines.sort(
        key=lambda f: (
            not f.is_abnormal,
            not f.is_notable,
            not f.has_change,
            -f.event_time.timestamp(),
            f.display_name,
        )
    )
    return baselines[:16]


def detect_reported_labs_missing_details(
    masters: dict[str, Row],
    events: list[Event],
    start: datetime,
    end: datetime,
    *,
    replay: bool = False,
) -> list[Fact]:
    """识别 labtest_master 明确于截点前回报但 labtest_item_report 缺失明细的检验批次（诚实告警，不捏造数值）。"""
    reported_test_ids = {
        first(e.row, "test_id")
        for e in events
        if e.table == REPORTS[0] and first(e.row, "test_id")
    }
    missing: list[Fact] = []
    lower = start - _DELAYED_REPORT_LOOKBACK
    for test_id, master in sorted(masters.items()):
        if not master or test_id in reported_test_ids:
            continue
        report_dt = parse_time(master.get("report_datetime"))
        if report_dt is None:
            continue
        if replay:
            if not (report_dt < end):
                continue
        elif not (report_dt <= end):
            continue
        req_dt = parse_time(master.get("request_datetime"))
        if report_dt < lower and not (req_dt and req_dt >= start):
            continue
        vis_candidates = [report_dt]
        for field in ("update_time", "last_modified_datetime", "request_datetime"):
            dt = parse_time(master.get(field))
            if dt is not None:
                vis_candidates.append(dt)
        visible_dt = max(vis_candidates)
        if replay and visible_dt >= end:
            continue
        if not replay and visible_dt > end:
            continue
        subject = first(master, "labtest_subject", "labtest_cause") or "检验批次"
        specimen = first(master, "specimen")
        order_id = first(master, "order_id")
        label = f"{subject}（{specimen}）" if specimen and specimen not in subject else subject
        text = f"{label}：检验主表显示已于 {report_dt:%m-%d %H:%M} 回报，但检验明细数据缺失，请在 LIS 核查具体数值"
        fact = Fact(
            fact_id=make_stable_id("lab-master-missing", test_id, stamp(report_dt)),
            kind="检验主表已回报",
            event_time=report_dt,
            sources=(
                SourceRef(
                    table="labtest_master",
                    document_id=test_id,
                    title="检验申请",
                    event_time=report_dt,
                    visible_time=visible_dt,
                    role="current",
                ),
            ),
            display_name=label,
            specimen=specimen,
            order_id=order_id,
            local_text=text,
        )
        if validate_source_times(fact, end, replay=replay):
            missing.append(fact)
    missing.sort(key=lambda f: f.event_time, reverse=True)
    return missing[:8]
