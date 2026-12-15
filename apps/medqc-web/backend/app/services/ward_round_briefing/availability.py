"""只统计截止时可见的资料（直接消费结构化 Fact/TopicCard）。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterator, Sequence

from .model import Fact, FocusEntry, TopicCard, all_sources, stamp
from .sources import ORDERS, REPORTS, Event, first


def material_window(
    events: list[Event],
    start: datetime,
    anchor: datetime | None,
    end: datetime,
    long_window: bool,
) -> Iterator[tuple[str, Event]]:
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


def availability(
    materials: list[tuple[str, Event]],
    facts: Sequence[Fact],
    tasks: Sequence[Fact],
    bedside: Sequence[Fact],
    topics: Sequence[TopicCard],
) -> dict[str, int]:
    counts = dict(reports=0, notes=0, orders=0, history=0, plans=len(tasks))
    shown: set[tuple[str, str, str]] = set()
    for f in (*facts, *bedside):
        if not f.background_only:
            s = f.sources[0]
            shown.add((s.table, stamp(s.event_time), s.document_id))
    for topic in topics:
        ev = topic.evidence
        if ev is None:
            continue
        if isinstance(ev, FocusEntry):
            for s in all_sources(ev):
                shown.add((s.table, stamp(s.event_time), s.document_id))
        elif not ev.background_only:
            s = ev.sources[0]
            shown.add((s.table, stamp(s.event_time), s.document_id))

    for group, event in materials:
        if group == "history":
            if event.table not in ORDERS and (
                event.body
                or first(event.row, "result", "exam_conclusion", "conclusion", "exam_result", "diagnosis", "checkup")
            ):
                counts["history"] += 1
        elif (event.table, stamp(event.time), event.doc_id) in shown:
            counts[group] += 1
    return counts
