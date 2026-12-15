"""只统计截止时可见的资料。数量描述来源覆盖，不判定病情或检查是否完成。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterator

from .facts import stamp
from .sources import Event, ORDERS, REPORTS, Row, first


def material_window(events: list[Event], start: datetime, anchor: datetime | None,
                    end: datetime, long_window: bool) -> Iterator[tuple[str, Event]]:
    """在线展示与离线复核共用分界。已按病例、生命周期和可见时间过滤。"""
    lower = max(start, end - timedelta(hours=72)) if long_window else start
    for event in events:
        if event.visible > end or event.time > end:
            continue
        if event.time < lower or (anchor and event.time == anchor):
            yield "history", event
        elif event.table in ORDERS:
            yield "orders", event
        elif event.table in REPORTS:
            yield "reports", event
        else:
            yield "notes", event


def availability(materials: list[tuple[str, Event]], facts: list[Row], tasks: list[Row],
                 bedside: list[Row], review: Row) -> Row:
    # 已核实有可展示内容的记录才计数。报告按来源行计，一个检验单可能对应多个项目。
    counts = dict(reports=0, notes=0, orders=0, history=0, plans=len(tasks))
    excerpts = [t["evidence"] for t in review["topics"] if t["evidence"]]
    shown = {(s["table"], s["time"], s["document_id"]) for f in facts + bedside + excerpts
             for s in f["sources"][:1] if not f.get("background_only")}
    for group, event in materials:
        if group == "history":
            if event.table not in ORDERS and (event.body or first(
                event.row, "result", "exam_conclusion", "conclusion", "exam_result", "diagnosis", "checkup"
            )):
                counts["history"] += 1
        elif (event.table, stamp(event.time), event.doc_id) in shown:
            counts[group] += 1
    return counts
