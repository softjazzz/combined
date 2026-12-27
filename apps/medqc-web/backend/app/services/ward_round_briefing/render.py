"""查房前要点单一展示投影层：仅在 API 边界把内部结构化 Fact/FocusEntry 渲染为前端兼容字典。"""
from __future__ import annotations

from typing import Any

from .model import (
    BriefContext,
    CheckItem,
    ContinuingItem,
    Fact,
    FocusEntry,
    ReviewBundle,
    SourceRef,
    TopicCard,
    stamp,
)

Row = dict[str, Any]


def render_source(src: SourceRef) -> Row:
    row: Row = {
        "document_id": src.document_id,
        "table": src.table,
        "title": src.title,
        "time": stamp(src.event_time),
        "role": src.role,
    }
    return row


def render_fact_text(fact: Fact) -> str:
    """按结构化字段渲染单条事实展示文本；历史/被替代前缀仅在此处生成。"""
    if fact.kind == "检验":
        core = f"{fact.display_name} {fact.value_raw} {fact.unit}".strip()
        if fact.lab_remark and fact.lab_remark != fact.value_raw:
            core += f" · 备注 {fact.lab_remark[:160]}"
        return ("此前结果 · " + core) if fact.superseded else core
    if fact.kind in ("药品医嘱", "非药品医嘱"):
        return " · ".join(filter(None, (fact.display_name, fact.order_status))) or fact.local_text
    return fact.local_text


def render_fact(fact: Fact) -> Row:
    row: Row = {
        "kind": fact.kind,
        "text": render_fact_text(fact),
        "sources": [render_source(src) for src in fact.sources],
    }
    if fact.kind == "检验":
        row["flag"] = fact.flag
        row["reference"] = fact.reference_range
        if fact.is_notable:
            row["notable"] = True
        if fact.superseded:
            row["superseded"] = True
        if fact.is_comparable and fact.previous_value:
            row["previous"] = fact.previous_value
            row["delta"] = fact.delta
            row["unit"] = fact.unit
    if fact.kind == "上次交代" and fact.plan_state:
        row["state"] = fact.plan_state
    if fact.background_only:
        row["background_only"] = True
    if fact.reference_only:
        row["reference_only"] = True
    return row


def render_entry(entry: FocusEntry) -> Row:
    """将 FocusEntry（单项、血常规面板、主副配对）投影为兼容 RoundFact 的展示字典。"""
    if entry.entry_kind == "single":
        return render_fact(entry.primary)

    if entry.entry_kind == "lab_panel":
        members = entry.members
        if len(members) == 1:
            return render_fact(members[0])
        parts: list[str] = []
        sources: list[Row] = []
        seen_src: set[tuple[str, str, str, str]] = set()
        multiple_times = len({stamp(m.event_time) for m in members}) > 1
        for member in members:
            current_src = member.sources[0]
            line = f"{member.display_name} {member.value_raw} {member.unit}".strip()
            if member.flag:
                line = f"{line} {member.flag}"
            if multiple_times:
                line = f"{stamp(member.event_time)[11:16]} {line}"
            if member.is_comparable and member.previous_value:
                line += f"（前值 {member.previous_value}）"
            parts.append(line.strip())
            for src in member.sources:
                key = (src.table, src.document_id, stamp(src.event_time), src.role)
                if key not in seen_src:
                    seen_src.add(key)
                    sources.append(render_source(src))
        return {
            "kind": "检验",
            "text": f"{entry.title} · " + "；".join(parts),
            "sources": sources,
        }

    # paired_evidence：主行为最新结构化检验（含可比前值），副行 context_note 标明较早转述，来源按 role 区分。
    primary_fact = entry.members[0]
    row = render_fact(primary_fact)
    if entry.context_note:
        row["context_note"] = entry.context_note
    seen_src = {
        (s["table"], s["document_id"], s["time"], s.get("role", ""))
        for s in row["sources"]
    }
    for extra in entry.members[1:]:
        for src in extra.sources:
            nar_src = SourceRef(
                table=src.table,
                document_id=src.document_id,
                title=src.title,
                event_time=src.event_time,
                visible_time=src.visible_time,
                role="narrative",
                span=src.span,
            )
            rendered = render_source(nar_src)
            key = (rendered["table"], rendered["document_id"], rendered["time"], rendered["role"])
            if key not in seen_src:
                seen_src.add(key)
                row["sources"].append(rendered)
    return row


def _render_fact_or_entry(item: Fact | FocusEntry | None) -> Row | None:
    if item is None:
        return None
    if isinstance(item, FocusEntry):
        return render_entry(item)
    return render_fact(item)


def render_topic(topic: TopicCard) -> Row:
    return {
        "name": topic.name,
        "state": topic.state,
        "evidence": _render_fact_or_entry(topic.evidence),
        "history": render_fact(topic.history) if topic.history else None,
        "plan": render_fact(topic.plan) if topic.plan else None,
        "order": render_fact(topic.order) if topic.order else None,
    }


def render_check(check: CheckItem) -> Row:
    row: Row = {
        "name": check.name,
        "question": check.question,
        "reason": check.reason,
    }
    if check.reference is not None:
        row["reference"] = _render_fact_or_entry(check.reference)
    return row


def render_continuing(item: ContinuingItem) -> Row:
    return {
        "name": item.name,
        "origin": render_fact(item.origin),
        "progress": render_fact(item.progress) if item.progress else None,
    }


def render_review(review: ReviewBundle) -> Row:
    return {
        "specialty": review.specialty,
        "stage": review.stage,
        "basis": review.basis,
        "topics": [render_topic(t) for t in review.topics],
        "checks": [render_check(c) for c in review.checks],
        "continuing": [render_continuing(c) for c in review.continuing],
        "availability": dict(review.availability),
    }


def render_brief(ctx: BriefContext) -> Row:
    """GET /ward-round 单一展示投影：不包含内部对象与身份材料。"""
    data: Row = {
        "mode": ctx.mode,
        "start": stamp(ctx.start),
        "end": stamp(ctx.end),
        "anchor": ctx.anchor,
        "version": ctx.version,
        "day": ctx.day,
        "round_times": list(ctx.round_times),
        "facts": [render_fact(f) for f in ctx.facts],
        "tasks": [render_fact(f) for f in ctx.tasks],
        "bedside": [render_fact(f) for f in ctx.bedside],
        "history": [render_fact(f) for f in ctx.history],
        "review": render_review(ctx.review),
        "reminders": list(ctx.reminders),
        "gaps": list(ctx.gaps),
    }
    if ctx.replay_conflicts:
        data["replay_conflicts"] = [dict(c) for c in ctx.replay_conflicts]
    if ctx.cockpit is not None:
        data["clinical_timers"] = [dict(t) for t in ctx.cockpit.clinical_timers]
        data["plan_tracking"] = {
            "today_followup": [dict(i) for i in ctx.cockpit.plan_tracking.get("today_followup", ())],
            "tomorrow_plan": [dict(i) for i in ctx.cockpit.plan_tracking.get("tomorrow_plan", ())],
            "data_updated_at": ctx.cockpit.plan_tracking.get("data_updated_at", stamp(ctx.end)),
        }
        data["new_abnormal_alerts"] = [dict(a) for a in ctx.cockpit.new_abnormal_alerts]
        data["data_updated_at"] = ctx.cockpit.data_updated_at
    else:
        data["clinical_timers"] = []
        data["plan_tracking"] = {
            "today_followup": [],
            "tomorrow_plan": [],
            "data_updated_at": stamp(ctx.end),
        }
        data["new_abnormal_alerts"] = []
        data["data_updated_at"] = stamp(ctx.end)
    return data
