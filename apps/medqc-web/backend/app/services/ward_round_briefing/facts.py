"""结构化事实、上次计划与院内首查时限，均不依赖模型。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal

from ..luxian_0609.basic_timeliness_facts import (
    CourseRoundRole, classify_course_round_role, is_generic_upper_physician_round,
)
from .sources import COURSES, LABELS, ORDERS, REPORTS, Event, Row, first, parse_time, visible_order_status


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


_ABNORMAL = {"高", "低", "H", "L", "HH", "LL", "↑", "↓", "异常", "阳性", "+", "++", "+++"}
_POSITIVE = re.compile(r"(?<![未非无])阳性|(?<![未无不])(?:检出|查见|发现)|^\+{1,4}$")


def highlighted(fact: Row) -> bool:
    return fact.get("flag", "").upper() in _ABNORMAL or fact.get("notable", False)


def canonical_lab_id(row: Row, item: str) -> str:
    """按编码与规范名严格区分 HGB、MCH、MCHC、HbA1c 等相似项目，防止跨项串值。"""
    code = first(row, "item_code").upper()
    clean = item.lstrip("*").strip()
    if code == "MCHC" or re.search(r"平均(?:红细胞)?血红蛋白浓度", clean):
        return "MCHC"
    if code == "MCH" or re.search(r"平均(?:红细胞)?血红蛋白(?:含)?量", clean):
        return "MCH"
    if code in {"HBA1C", "GHB"} or "糖化血红蛋白" in clean:
        return "HBA1C"
    if code in {"HGB", "HB"} or re.fullmatch(r"(?:血)?血红蛋白(?:测定|浓度)?", clean):
        return "HGB"
    norm = re.sub(r"测定$", "", clean) if len(clean) >= 4 else clean
    if code:
        return f"{code}:{norm}" if norm and not re.fullmatch(r"[A-Za-z0-9_.\-]+", norm) else code
    return norm


def _lab_fact(event: Event, history: dict, masters: dict, latest: dict) -> Row | None:
    row = event.row
    item = first(row, "item_name", "item_abbreviation", "item_code")
    value, unit = first(row, "result"), first(row, "unit")
    note = first(row, "remark", "remarks", "comment")
    if not item or not (value or note):
        return None
    master = masters.get(first(row, "test_id"), {})
    sample = first(row, "specimen") or first(master, "specimen")
    key = (canonical_lab_id(row, item), sample, unit)
    flag = first(row, "abnormal_indicator")
    fact = dict(kind="检验", text=f"{item} {value} {unit}".strip(), flag=flag,
                reference=first(row, "reference_range"), sources=[source(event)])
    if note and note != value:
        fact["text"] += f" · 备注 {note[:160]}"
    if item in ("备注", "报告备注", "检验备注") or note or _POSITIVE.search(value):
        fact["notable"] = True
    # 备注、缺少标本或单位的结果不安全合并。并列同刻全部保留，不按文档号猜最新。
    if sample and unit and item not in ("备注", "报告备注", "检验备注"):
        batch = latest.setdefault(key, [])
        if batch and batch[0]["sources"][0]["time"] < stamp(event.time):
            for older in batch:
                older["superseded"] = True
                older["text"] = "此前结果 · " + older["text"]
            batch.clear()
        batch.append(fact)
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


_EMPTY_NOTE = re.compile(
    r"(?:(?:查房内容|病程记录|记录者|记录医[师生]|签名|上级医师|主治医师|住院医师|医[师生]|护士|"
    r"会诊意见|病情变化|同前|遵嘱执行|注意|继续|密切|观察|无内容|暂无|未填写|空白)[\s:：。；;，,、_—\-□]*)+"
)


def _note_text(text: str) -> str:
    # 保留“无腹痛”等有临床意义的阴性原句，单独的签名栏、空白模板不进候选。
    if not re.search(r"[A-Za-z0-9\u4e00-\u9fff]", text) or _EMPTY_NOTE.fullmatch(text.strip()):
        return ""
    if re.fullmatch(r"(?:(?:[主治副任住院经管上级]{0,4}(?:医师|医生|护士))?(?:签名|记录者)[：:]\s*[\u4e00-\u9fff]{0,4}\s*)+", text):
        return ""
    return text


def changes(events: list[Event], start: datetime, anchor: datetime | None, masters: dict,
            gaps: list[str], *, end: datetime | None = None, replay: bool = False) -> list[Row]:
    facts, history, latest = [], {}, {}
    late = 0
    for event in events:
        row, table = event.row, event.table
        fact = _lab_fact(event, history, masters, latest) if table == REPORTS[0] else None
        if event.time < start or (anchor and event.time == start):
            if event.time < start <= event.visible:
                late += 1
            continue
        if not fact:
            kind = LABELS[table]
            if table in ORDERS:
                name = first(row, "order_name", "order_item_name", "generic_name", "brand_name", "drug_name")
                status = visible_order_status(row, end, replay=replay)
                text = " · ".join(filter(None, (name, status))) if name else ""
            elif table in REPORTS:
                name = first(row, "exam_item_name", "exam_name", "item_name", "specimen_name")
                conclusion = first(row, "exam_conclusion", "conclusion", "exam_impression",
                                   "impression", "diagnosis", "exam_result", "summary_text", "record_content")
                note = first(row, "remark", "remarks", "comment")
                if note and note not in conclusion:
                    conclusion = " · ".join(filter(None, (note, conclusion)))
                text = " · ".join(filter(None, (name, conclusion))) if conclusion else ""
            else:
                text = _note_text(event.body) if table in (*COURSES, "consultation_record", "nursing_record") else event.body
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
    if late:
        gaps.append(f"{late} 条较早资料在窗口内提交或更新，未作为新增变化")
    # 同一批报告中优先展示紧急事件与明确异常，同刻按规范内容稳定打破并列。
    def _sort_key(fact: Row) -> tuple:
        when = fact["sources"][0]["time"] if fact.get("sources") else ""
        dt = parse_time(when) if when else None
        return (
            fact["kind"] not in ("危急值", "抢救记录"),
            bool(fact.get("superseded")),
            not highlighted(fact),
            -(dt.timestamp()) if dt else 0.0,
            fact["kind"],
            fact["text"],
            fact.get("flag", ""),
            fact.get("previous", ""),
        )

    return sorted(facts, key=_sort_key)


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
