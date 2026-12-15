"""结构化事实、上次计划与院内首查时限，均不依赖模型。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal

from ..luxian_0609.basic_timeliness_facts import (
    CourseRoundRole, classify_course_round_role, is_generic_upper_physician_round,
)
from .sources import COURSES, LABELS, ORDERS, REPORTS, Event, Row, first, parse_time


def stamp(time: datetime) -> str:
    return time.isoformat(timespec="seconds")


def source(event: Event) -> Row:
    return dict(document_id=event.doc_id, table=event.table, title=event.title, time=stamp(event.time))


def deadlines(events: list[Event], admission: datetime | None, end: datetime, gaps: list[str]) -> list[str]:
    if not admission:
        return ["入院时间不明确，无法计算首次查房时限"]
    records = [e for e in events if e.is_round and e.time >= admission]
    result = []
    for hours, name in ((48, "主治及以上首次查房"), (72, "最高级别首次查房")):
        limit = admission + timedelta(hours=hours)
        if any(e.time <= limit and (
            classify_course_round_role(e.row, source_key=e.table) is CourseRoundRole.SENIOR
            or is_generic_upper_physician_round(e.row, source_key=e.table)
            or (hours == 48 and classify_course_round_role(
                e.row, source_key=e.table) is CourseRoundRole.ATTENDING_OR_ABOVE)
        ) for e in records):
            continue
        remaining = int((limit - end).total_seconds())
        state = "已到时限" if remaining <= 0 else f"剩余 {remaining // 3600} 小时 {remaining % 3600 // 60} 分"
        if not records or any(g.startswith(tuple(LABELS[t] for t in COURSES)) for g in gaps):
            state += " · 资料不足，请核实"
        else:
            state += " · 未匹配到时限内记录"
        result.append(f"{name} · {hours} 小时 · {limit:%m-%d %H:%M} 前 · {state}")
    return result


def _lab_fact(event: Event, history: dict, masters: dict) -> Row | None:
    row = event.row
    item = first(row, "item_name", "item_abbreviation", "item_code")
    value, unit = first(row, "result"), first(row, "unit")
    if not item or not value:
        return None
    master = masters.get(first(row, "test_id"), {})
    sample = first(row, "specimen") or first(master, "specimen")
    key = (first(row, "item_code"), item, sample, unit)
    flag = first(row, "abnormal_indicator")
    fact = dict(kind="检验", text=f"{item} {value} {unit}".strip(), flag=flag,
                reference=first(row, "reference_range"), sources=[source(event)])
    if not sample or not unit or not re.fullmatch(r"-?\d{1,16}(?:\.\d{1,10})?", value):
        history.pop(key, None)
        return fact
    current = Decimal(value)
    previous = history.get(key)
    if previous and previous[0].time < event.time and previous[1] is not None:
        before, number = previous
        fact.update(previous=str(number), delta=f"{current - number:+f}", unit=unit)
        fact["sources"].append(source(before))
    # 同时刻同名的多条结果不能成为后续唯一前值。
    history[key] = (event, None if previous and previous[0].time == event.time else current)
    return fact


def changes(events: list[Event], start: datetime, anchor: Event | None, masters: dict,
            gaps: list[str]) -> list[Row]:
    facts, history = [], {}
    for event in events:
        row, table = event.row, event.table
        fact = _lab_fact(event, history, masters) if table == REPORTS[0] else None
        if event is anchor or event.visible < start or (anchor and event.visible == start):
            continue
        if not fact:
            kind = LABELS[table]
            if table in ORDERS:
                name = first(row, "order_name", "order_item_name", "generic_name", "brand_name", "drug_name")
                status = first(row, "order_status", "status")
                text = " · ".join(filter(None, (name, status))) if name else ""
            elif table in REPORTS:
                name = first(row, "exam_item_name", "exam_name", "item_name", "specimen_name")
                conclusion = first(row, "exam_conclusion", "conclusion", "exam_impression",
                                   "impression", "diagnosis", "exam_result", "record_content")
                text = " · ".join(filter(None, (name, conclusion))) if conclusion else ""
            else:
                text = event.body
                if table in COURSES:
                    kind = "病程转述"
            if not text:
                gaps.append(f"{LABELS[table]}部分记录缺少可展示内容")
                if table != "crisis_value_record":
                    continue
                text = "已见危急值记录，请查阅原文"
            fact = dict(kind=kind, text=text[:240] + ("…" if len(text) > 240 else ""),
                        sources=[source(event)])
        facts.append(fact)
    # 同一批报告中优先展示源系统明确标记的异常，避免淹没在常规结果中。
    return sorted(reversed(facts), key=lambda f: (
        f["kind"] not in ("危急值", "抢救记录"),
        f.get("flag") not in ("高", "低", "H", "L", "↑", "↓", "异常"),
    ))


_PLAN = re.compile(r"复查|复测|复评|观察|随访|监测|完善|待.{1,16}回报|申请.{1,12}会诊|追踪|评估")
_NEGATIVE = re.compile(r"无需|不必|暂不|取消|未行|已完成|已复查|复查示|复查结果|复查提示")


def _lab_receipt(sentence: str, origin: Event, events: list[Event], masters: dict) -> tuple[str, list[Row]] | None:
    """先按申请号串联检验申请和报告。计划原句只作相关性提示，不据此确认执行。"""
    requests = []
    for key, master in masters.items():
        subject = first(master, "labtest_subject")
        time = parse_time(master.get("request_datetime"))
        if len(subject) >= 2 and subject in sentence and time and time > origin.time:
            requests.append((key, master))
    if not requests:
        return None
    if len(requests) != 1:
        return f"同名检验申请 {len(requests)} 条，关联待核实", []
    key, master = requests[0]
    order_id = first(master, "order_id")
    orders = [e for e in events if e.table == "inpat_nondrug_order" and order_id
              and e.doc_id == order_id and e.time >= origin.time]
    reports = [e for e in events if e.table == "labtest_item_report"
               and first(e.row, "test_id") == key and e.time >= parse_time(master["request_datetime"])]
    links = [source(e) for e in orders[:1] + reports[-1:]]
    if reports:
        return "同名申请已有报告，评估情况待核实", links
    return "已见同名申请，暂未匹配到报告", links


def plans(events: list[Event], last_round: Event | None, end: datetime, masters: dict) -> list[Row]:
    origins = [e for e in events if e is last_round or (
        e.table == "consultation_record" and e.time >= end - timedelta(hours=72)
    )]
    result = []
    for origin in reversed(origins):
        for sentence in dict.fromkeys(re.split(r"[。；;\n]", origin.body)):
            if not _PLAN.search(sentence) or _NEGATIVE.search(sentence):
                continue
            receipt = _lab_receipt(sentence, origin, events, masters)
            if receipt:
                state, evidence = receipt
                result.append(dict(kind="上次交代", text=sentence.strip()[:160], state=state,
                                   sources=[source(origin), *evidence]))
                continue
            # 同名只提供可能相关的线索，不以文字相似判定执行、处置或销项。
            matches = []
            for e in events:
                if e.time <= origin.time or e.table not in (*ORDERS, *REPORTS):
                    continue
                master = masters.get(first(e.row, "test_id"), {})
                name = first(e.row, "order_name", "exam_item_name", "exam_name", "item_name", "generic_name")
                subject = first(master, "labtest_subject")
                if any(len(label) >= 2 and label in sentence for label in (name, subject)):
                    matches.append(e)
            state, sources = "暂未匹配到后续记录", [source(origin)]
            if len(matches) == 1:
                match = matches[0]
                if match.table in REPORTS:
                    state = "已见同名报告，关联待核实"
                else:
                    status = first(match.row, "order_status", "status")
                    suffix = f"（{status}）" if status else ""
                    state = f"已见同名医嘱{suffix}，执行待核实"
                sources.append(source(match))
            elif matches:
                state = f"同名记录 {len(matches)} 条，关联待核实"
                sources.extend(source(m) for m in matches[-3:])
            result.append(dict(kind="上次交代", text=sentence.strip()[:160], state=state, sources=sources))
    return result


def lab_masters(rows: list[Row], end: datetime, replay: bool) -> dict[str, Row]:
    masters = {}
    for row in rows:
        key = first(row, "test_id")
        request = parse_time(row.get("request_datetime"))
        if not key or (request and (request > end or (replay and request == end))):
            continue
        if replay:
            times = [parse_time(row[k]) for k in ("update_time", "last_modified_datetime", "request_datetime")
                     if row.get(k)]
            if not row.get("update_time") or any(t is None or t >= end for t in times):
                continue
        masters[key] = {} if key in masters else row
    return masters
