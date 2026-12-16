"""查房前要点第三层：唯一正式业务路径（零模型本地确定性排序，版本 B）。"""
from __future__ import annotations

from typing import Sequence

from .model import BriefContext, FocusEntry
from .ranker import LocalRanking, rank_local_focus
from .render import render_entry
from .sources import Row

_QUESTIONS = {
    "上次交代": "上次计划有哪些进展仍需确认？",
    "药品医嘱": "这条医嘱的执行情况和反应如何？",
    "非药品医嘱": "这条医嘱的执行情况如何？",
    "病程转述": "记录中的变化目前是否仍存在？",
    "护理记录": "床旁情况与这条护理记录相比有何变化？",
    "会诊": "会诊意见目前落实到哪一步？",
    "危急值": "是否已有对应处置和复核记录？",
}


def _question(entry: FocusEntry) -> str:
    if entry.entry_kind == "paired_evidence":
        return "最新检验结果与较早记录时点不同，请核对当前趋势。"
    if entry.entry_kind == "lab_panel":
        return "这组血常规异常是否已评估，是否需要复查或干预？"
    return _QUESTIONS.get(entry.primary.kind, "这项新结果是否已评估，后续需核实什么？")


def _format_focus_response(
    selected: Sequence[FocusEntry],
    ranking: LocalRanking,
    *,
    status: str,
) -> Row:
    return {
        "status": status,
        "selection": "local" if selected else None,
        "cache_hit": False,
        "questions": [
            {
                "question": _question(entry),
                "evidence": render_entry(entry),
            }
            for entry in selected
        ],
        "total_eligible": ranking.total_eligible,
        "remaining_count": ranking.remaining_count,
        "remaining_critical_count": ranking.remaining_critical_count,
    }


def focus_from_context(ctx: BriefContext, *, limit: int = 3) -> Row:
    """统一查房重点入口：直接消费结构化 BriefContext，以零模型本地确定性排序输出。"""
    preferred_topics = [t.name for t in ctx.review.topics if t.state == "current"]
    ranking = rank_local_focus(ctx.facts, ctx.tasks, preferred_topics=preferred_topics, limit=limit)
    if not ranking.selected:
        return _format_focus_response((), ranking, status="empty")
    return _format_focus_response(ranking.selected, ranking, status="ready")
