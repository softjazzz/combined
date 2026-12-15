"""查房前要点 AI 综合提炼层（面向院内私有化部署模型）：确定性事实打包 + 单次结构化提炼 + 程序硬边界验真。

职责边界：
- 确定性底板（facts/ranker/topics/focus）保持 100% 零模型，首屏秒开；
- 本模块仅消费已通过病例隔离、时间边界与标本隔离的 BriefContext，为每条材料分配稳定 source_id；
- 经 1 次大模型调用输出 5 块临床要点，并由程序强校验：
  1. 每条结论至少绑定 1 条有效 source_id，自动解析为可点击原文来源，剔除无出处编造项；
  2. 仅引用医嘱（O*）的计划落实项强制降级为“仅见开立医嘱，待核实执行”，严禁把开立医嘱当已执行；
  3. 窗口内危急事件（C*）若未被模型纳入 round_focus，由程序强制置顶补入；
  4. 模型未配置、超时、繁忙或返回非法 JSON 时优雅降级，绝不影响确定性底板展示。
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from threading import BoundedSemaphore
from typing import Any, Callable, Literal, Mapping

from starlette.concurrency import run_in_threadpool

from ..luxian_0609.structured_output import unwrap_complete_json_fence
from ..patient_panorama_cache import PatientPanoramaCache, build_panorama_cache_key
from .model import CORE_LAB_METRICS, BriefContext, Fact
from .ranker import filter_clinical_orders
from .render import render_fact_text, render_source
from .sources import Row

logger = logging.getLogger(__name__)

AI_BRIEFING_SCHEMA_VERSION = "wr-ai-briefing-v1"
AI_BRIEFING_PROMPT_VERSION = "wr-ai-briefing-prompt-v2"
AiBriefingMode = Literal["auto", "deep", "fast"]
_AI_FAST_TIMEOUT_SECONDS = 25.0
_AI_DEEP_TIMEOUT_SECONDS = 45.0
_AI_FAST_MAX_COMPLETION_TOKENS = 2000
_AI_DEEP_THINKING_BUDGET = 1800
_AI_DEEP_MAX_COMPLETION_TOKENS = 4500
_AI_DEEP_CATALOG_THRESHOLD = 25
_AI_DEEP_SPECIALTIES = frozenset({"重症"})
_AI_SLOTS = BoundedSemaphore(2)

_SECTION_CAPS: dict[str, int] = {
    "clinical_changes": 4,
    "plan_followup": 4,
    "unresolved_issues": 4,
    "round_focus": 3,
    "bedside_questions": 4,
}
_VALID_PLAN_STATUSES = frozenset({"已见落实线索", "部分进展", "未见落实记录", "仅见开立医嘱，待核实执行"})
_EXECUTION_PROOF_CATEGORIES = frozenset({"critical", "note", "lab", "exam"})
_ORDER_ONLY_PLAN_STATUS = "仅见开立医嘱，待核实执行"


@dataclass(frozen=True)
class SourceCatalogEntry:
    """单条进入 AI 上下文的确定性材料索引，用于验真与原文溯源解析。"""

    source_id: str
    category: str  # history | critical | note | exam | lab | plan | order
    summary_text: str
    rendered_sources: tuple[Row, ...]


def _relative_hours_label(event_time: datetime, end_time: datetime) -> str:
    hours = max(0.0, (end_time - event_time).total_seconds() / 3600.0)
    return f"{round(hours, 1)}小时前"


def _short_item_label(name: str, *, max_len: int = 12) -> str:
    clean = name.strip().lstrip("*＊").strip()
    for suffix in ("测定", "检查", "注射液", "氯化钠注射液"):
        if len(clean) > len(suffix) + 1 and clean.endswith(suffix):
            clean = clean[: -len(suffix)].strip()
    return clean[:max_len]


def _render_fact_sources(fact: Fact) -> tuple[Row, ...]:
    prefix = ""
    if fact.kind == "检验" and fact.display_name:
        short = _short_item_label(fact.display_name)
        if short:
            prefix = f"检验·{short}"
    elif fact.kind in ("药品医嘱", "非药品医嘱", "医嘱") and fact.display_name:
        short = _short_item_label(fact.display_name)
        if short:
            prefix = f"医嘱·{short}"
    rendered: list[Row] = []
    for src in fact.sources:
        row = render_source(src)
        if prefix:
            row["label"] = f"{prefix}(前值)" if row.get("role") == "previous" else prefix
        rendered.append(row)
    return tuple(rendered)


def select_ai_thinking_mode(
    ctx: BriefContext,
    pack: Mapping[str, Any],
    catalog: Mapping[str, SourceCatalogEntry],
    *,
    requested_mode: AiBriefingMode = "auto",
) -> tuple[bool, int | None, int, str, str]:
    """按病例复杂度自动分级决定是否启用深度思考。

    返回 (enable_thinking, thinking_budget, max_completion_tokens, resolved_mode, thinking_reason)。
    """
    if requested_mode == "deep":
        return True, _AI_DEEP_THINKING_BUDGET, _AI_DEEP_MAX_COMPLETION_TOKENS, "deep", "手动深度分析"
    if requested_mode == "fast":
        return False, None, _AI_FAST_MAX_COMPLETION_TOKENS, "fast", "手动快速模式"
    if ctx.review.specialty in _AI_DEEP_SPECIALTIES:
        return True, _AI_DEEP_THINKING_BUDGET, _AI_DEEP_MAX_COMPLETION_TOKENS, "deep", "重症专科"
    if pack.get("critical_events"):
        return True, _AI_DEEP_THINKING_BUDGET, _AI_DEEP_MAX_COMPLETION_TOKENS, "deep", "含危急事件"
    if len(catalog) >= _AI_DEEP_CATALOG_THRESHOLD:
        return True, _AI_DEEP_THINKING_BUDGET, _AI_DEEP_MAX_COMPLETION_TOKENS, "deep", "多源复杂材料"
    return False, None, _AI_FAST_MAX_COMPLETION_TOKENS, "fast", "常规快速模式"


def build_ai_source_pack(ctx: BriefContext) -> tuple[dict[str, Any], dict[str, SourceCatalogEntry]]:
    """从已验真的 BriefContext 构造带稳定 source_id 的全量增量上下文包。

    检验项严格优先纳入全部异常/变化的 CORE_LAB_METRICS（含肝酶/白蛋白/血常规/肾功/电解质/血气/炎症），
    避免多检验重症病例截断时丢失核心脏器异常。
    """
    end_dt = ctx.end
    catalog: dict[str, SourceCatalogEntry] = {}
    pack: dict[str, Any] = {
        "context": {
            "specialty": ctx.review.specialty,
            "stage": ctx.review.stage,
            "hospital_day": ctx.day,
            "window_hours": round(max(0.0, (ctx.end - ctx.start).total_seconds()) / 3600.0, 1),
            "anchor_note": ctx.anchor,
        },
        "previous_round_background": [],
        "critical_events": [],
        "clinical_notes_and_consults": [],
        "lab_changes_and_abnormals": [],
        "imaging_and_pathology": [],
        "previous_plans": [],
        "key_orders_not_yet_proven_executed": [],
    }

    # 1) 上次查房背景（已严格早于截点）
    for idx, item in enumerate(ctx.history[:6], 1):
        sid = f"H{idx}"
        text = item.local_text.strip()[:400]
        if not text:
            continue
        pack["previous_round_background"].append(
            {
                "source_id": sid,
                "kind": item.kind,
                "when": _relative_hours_label(item.event_time, end_dt),
                "text": text,
            }
        )
        catalog[sid] = SourceCatalogEntry(sid, "history", text[:120], _render_fact_sources(item))

    # 2) 危急事件（全部优先保留）
    c_idx = 0
    for fact in ctx.facts:
        if fact.is_critical and not fact.superseded and not fact.background_only:
            c_idx += 1
            if c_idx > 8:
                break
            sid = f"C{c_idx}"
            text = fact.local_text.strip()[:400] or render_fact_text(fact)[:400]
            pack["critical_events"].append(
                {
                    "source_id": sid,
                    "kind": fact.kind,
                    "when": _relative_hours_label(fact.event_time, end_dt),
                    "text": text,
                }
            )
            catalog[sid] = SourceCatalogEntry(sid, "critical", text[:120], _render_fact_sources(fact))

    # 3) 会诊、新增病程转述、护理记录与床旁摘录
    n_idx = 0
    seen_note_ids: set[str] = set()
    for fact in (*ctx.facts, *ctx.bedside):
        if fact.fact_id in seen_note_ids or fact.superseded or fact.background_only:
            continue
        if fact.kind in ("会诊", "病程转述", "护理记录") or fact in ctx.bedside:
            text = fact.local_text.strip()[:500]
            if not text:
                continue
            n_idx += 1
            if n_idx > 10:
                break
            seen_note_ids.add(fact.fact_id)
            sid = f"N{n_idx}"
            pack["clinical_notes_and_consults"].append(
                {
                    "source_id": sid,
                    "kind": fact.kind,
                    "when": _relative_hours_label(fact.event_time, end_dt),
                    "text": text,
                }
            )
            catalog[sid] = SourceCatalogEntry(sid, "note", text[:120], _render_fact_sources(fact))

    # 4) 检查与病理报告
    e_idx = 0
    for fact in ctx.facts:
        if fact.kind in ("检查", "病理") and not fact.superseded and not fact.background_only:
            text = fact.local_text.strip()[:450]
            if not text:
                continue
            e_idx += 1
            if e_idx > 8:
                break
            sid = f"E{e_idx}"
            pack["imaging_and_pathology"].append(
                {
                    "source_id": sid,
                    "kind": fact.kind,
                    "when": _relative_hours_label(fact.event_time, end_dt),
                    "text": text,
                }
            )
            catalog[sid] = SourceCatalogEntry(sid, "exam", text[:120], _render_fact_sources(fact))

    # 5) 异常/变化/恢复/值得关注的检验（核心脏器指标 CORE_LAB_METRICS 绝对优先，避免截断遗漏）
    labs = [
        fact
        for fact in ctx.facts
        if fact.kind == "检验"
        and not fact.superseded
        and not fact.background_only
        and (fact.is_abnormal or fact.is_notable or fact.is_recovered_from_abnormal)
    ]
    labs.sort(
        key=lambda f: (
            f.metric not in CORE_LAB_METRICS,
            not f.has_change,
            not f.is_notable,
            -f.event_time.timestamp(),
            f.display_name,
            f.fact_id,
        )
    )
    for idx, fact in enumerate(labs[:32], 1):
        sid = f"L{idx}"
        entry: dict[str, Any] = {
            "source_id": sid,
            "item": fact.display_name,
            "specimen": fact.specimen or "未注明",
            "result": fact.value_raw,
            "unit": fact.unit,
            "flag": fact.flag,
            "when": _relative_hours_label(fact.event_time, end_dt),
        }
        if fact.is_comparable and fact.previous_value:
            entry["previous"] = fact.previous_value
            entry["delta"] = fact.delta
        if fact.lab_remark and fact.lab_remark != fact.value_raw:
            entry["remark"] = fact.lab_remark[:120]
        pack["lab_changes_and_abnormals"].append(entry)
        catalog[sid] = SourceCatalogEntry(sid, "lab", render_fact_text(fact)[:120], _render_fact_sources(fact))

    # 6) 上次计划
    for idx, task in enumerate(ctx.tasks[:8], 1):
        sid = f"P{idx}"
        text = task.local_text.strip()[:240]
        if not text:
            continue
        pack["previous_plans"].append(
            {
                "source_id": sid,
                "modality": task.plan_modality or "definite",
                "state_hint": task.plan_state,
                "when": _relative_hours_label(task.event_time, end_dt),
                "text": text,
            }
        )
        catalog[sid] = SourceCatalogEntry(sid, "plan", text[:120], _render_fact_sources(task))

    # 7) 关键临床医嘱（已排除耗材并限备血 <= 1，明确标注“未证明已执行”）
    for idx, order in enumerate(filter_clinical_orders(ctx.facts)[:15], 1):
        sid = f"O{idx}"
        name = order.display_name.strip()[:120] or order.local_text.strip()[:120]
        if not name:
            continue
        pack["key_orders_not_yet_proven_executed"].append(
            {
                "source_id": sid,
                "kind": order.kind,
                "category": order.order_category,
                "status": order.order_status,
                "when": _relative_hours_label(order.event_time, end_dt),
                "name": name,
            }
        )
        catalog[sid] = SourceCatalogEntry(sid, "order", name[:120], _render_fact_sources(order))

    return pack, catalog


_PROMPT_HEADER = (
    f"[{AI_BRIEFING_SCHEMA_VERSION}]\n"
    "你是一名三甲医院住院部临床查房助手。请仅依据下方经过时间隔离的病历增量材料，"
    "为即将查房的管床/上级医生生成简明、精准、可溯源核对的“AI 查房前要点”JSON。\n\n"
    "必须严格遵守：\n"
    "1. 严禁编造材料中未出现的症状、体征、数值、诊断或治疗；材料不足的板块输出空数组 []。\n"
    "2. 每一条输出必须附带实际支撑它的 source_ids（只能使用输入 JSON 中已有的 source_id，可关联多条跨源证据）。\n"
    "3. 严禁把“开立医嘱”或“备血/检查申请”说成“已完成/已执行”，仅见医嘱时状态必须写“仅见开立医嘱，待核实执行”。\n"
    "4. 若较早会诊/病程转述与较新检验数值方向相反，必须并列说明两处时点与数值，不可互相覆盖。\n"
    "5. 优先抓临床主线与跨源关联（结合病程/会诊/检验/影像/医嘱综合判断，而非机械罗列零散指标）。\n"
    "6. round_focus 最多 3 条（危急事件必须居前）；bedside_questions 最多 4 条，必须是医生在床旁能直接提问或查体的具体问题，严禁空泛套话。\n"
    "7. 严谨推断边界：跨源关联时只陈述客观共存事实与待核查方向，不擅自推导未经证实的因果机制（如勿把镇静药物臆断为低PaCO2/通气过度的原因）。\n"
    "8. 追问安全边界：bedside_questions 仅限病史询问、床旁查体核对、监护/呼吸机参数确认或待回结果追踪，严禁建议对高危患者执行诱发风险的操作测试（如严禁对洼田饮水4级等重度吞咽障碍患者建议再次饮水试吞）。\n"
    "9. 临床简明风格：每条文字控制在 45 字以内，直接给出临床结论与关键数值。仅输出合法 JSON，不要输出额外解释或 Markdown 围栏。\n\n"
    "输出 JSON 结构：\n"
    "{\n"
    '  "clinical_changes": [{"summary": "核心病情/检验/检查变化（含客观数值与趋势）", "source_ids": ["L1"]}],\n'
    '  "plan_followup": [{"plan": "上次计划或会诊建议", "status": "已见落实线索|部分进展|未见落实记录|仅见开立医嘱，待核实执行", "detail": "客观依据", "source_ids": ["P1"]}],\n'
    '  "unresolved_issues": [{"issue": "当前未解决或跨源待核对问题", "source_ids": ["N1", "L1"]}],\n'
    '  "round_focus": [{"title": "核心查房重点（最多3条）", "reason": "临床意义与跨源关联", "source_ids": ["L1", "N1"]}],\n'
    '  "bedside_questions": [{"question": "具体床旁追问或查体核对问题（最多4条）", "target": "对应线索/核对目的", "source_ids": ["N1"]}]\n'
    "}\n\n"
    "输入病历增量材料：\n"
)


def build_ai_briefing_prompt(pack: Mapping[str, Any]) -> str:
    return _PROMPT_HEADER + json.dumps(pack, ensure_ascii=False, separators=(",", ":"))


def _resolve_sources(source_ids: list[str], catalog: Mapping[str, SourceCatalogEntry]) -> list[Row]:
    resolved: list[Row] = []
    seen: set[tuple[str, str, str, str]] = set()
    for sid in source_ids:
        entry = catalog.get(sid)
        if not entry:
            continue
        for src in entry.rendered_sources:
            key = (
                str(src.get("table", "")),
                str(src.get("document_id", "")),
                str(src.get("time", "")),
                str(src.get("role", "")),
            )
            if key in seen:
                continue
            seen.add(key)
            resolved.append(dict(src))
    return resolved


def _clean_text(value: Any, *, max_len: int = 160) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:max_len]


def verify_ai_briefing(
    raw_obj: Mapping[str, Any],
    catalog: Mapping[str, SourceCatalogEntry],
) -> tuple[dict[str, list[Row]], dict[str, int]]:
    """程序硬边界验真：强校验 source_id 溯源、纯医嘱状态降级与危急值强置顶。"""
    valid_ids = set(catalog.keys())
    stats = {
        "kept_items": 0,
        "dropped_invalid_source": 0,
        "order_status_downgraded": 0,
        "pinned_critical_count": 0,
    }
    verified: dict[str, list[Row]] = {section: [] for section in _SECTION_CAPS}

    for section, cap in _SECTION_CAPS.items():
        raw_items = raw_obj.get(section)
        if not isinstance(raw_items, list):
            continue
        kept: list[Row] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            raw_sids = item.get("source_ids")
            if not isinstance(raw_sids, list):
                stats["dropped_invalid_source"] += 1
                continue
            good_sids = list(dict.fromkeys(str(s).strip() for s in raw_sids if str(s).strip() in valid_ids))
            if not good_sids:
                stats["dropped_invalid_source"] += 1
                continue
            sources = _resolve_sources(good_sids, catalog)
            if not sources:
                stats["dropped_invalid_source"] += 1
                continue

            built: Row | None = None
            if section == "clinical_changes":
                summary = _clean_text(item.get("summary"))
                if summary:
                    built = {"summary": summary, "source_ids": good_sids, "sources": sources}
            elif section == "plan_followup":
                plan = _clean_text(item.get("plan"))
                detail = _clean_text(item.get("detail"))
                status = _clean_text(item.get("status"), max_len=24)
                if status not in _VALID_PLAN_STATUSES:
                    status = "未见落实记录"
                categories = {catalog[sid].category for sid in good_sids}
                # 硬边界：仅凭医嘱（或计划+医嘱）没有任何病程/检验/检查/危急佐证，绝不允许标成“已见落实线索”
                if "order" in categories and not (categories & _EXECUTION_PROOF_CATEGORIES):
                    if status != _ORDER_ONLY_PLAN_STATUS:
                        stats["order_status_downgraded"] += 1
                    status = _ORDER_ONLY_PLAN_STATUS
                if plan:
                    built = {
                        "plan": plan,
                        "status": status,
                        "detail": detail,
                        "source_ids": good_sids,
                        "sources": sources,
                    }
            elif section == "unresolved_issues":
                issue = _clean_text(item.get("issue"))
                if issue:
                    built = {"issue": issue, "source_ids": good_sids, "sources": sources}
            elif section == "round_focus":
                title = _clean_text(item.get("title"), max_len=80)
                reason = _clean_text(item.get("reason"))
                if title:
                    built = {
                        "title": title,
                        "reason": reason,
                        "source_ids": good_sids,
                        "sources": sources,
                        "pinned_critical": False,
                    }
            elif section == "bedside_questions":
                question = _clean_text(item.get("question"))
                target = _clean_text(item.get("target"), max_len=100)
                if question:
                    built = {
                        "question": question,
                        "target": target,
                        "source_ids": good_sids,
                        "sources": sources,
                    }

            if built is None:
                stats["dropped_invalid_source"] += 1
                continue
            kept.append(built)
            stats["kept_items"] += 1
            if len(kept) >= cap:
                break
        verified[section] = kept

    # 硬边界：窗口内危急事件若未被模型纳入 round_focus，由程序强制置顶补入
    critical_entries = [entry for entry in catalog.values() if entry.category == "critical"]
    if critical_entries:
        cited_in_focus = {sid for item in verified["round_focus"] for sid in item.get("source_ids", ())}
        pinned: list[Row] = []
        for entry in critical_entries:
            if entry.source_id in cited_in_focus:
                continue
            pinned.append(
                {
                    "title": f"危急事件待核实：{entry.summary_text[:40]}",
                    "reason": "窗口内存在危急值/抢救记录，程序强置顶核对处置与复核。",
                    "source_ids": [entry.source_id],
                    "sources": list(entry.rendered_sources),
                    "pinned_critical": True,
                }
            )
            stats["pinned_critical_count"] += 1
        if pinned:
            verified["round_focus"] = (pinned + verified["round_focus"])[: _SECTION_CAPS["round_focus"]]
            stats["kept_items"] += min(len(pinned), _SECTION_CAPS["round_focus"])

    return verified, stats


def _extract_response_text(result: Any) -> str:
    if not isinstance(result, Mapping):
        return ""
    for key in ("content", "text"):
        if isinstance(result.get(key), str) and result[key].strip():
            return result[key]
    choices = result.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], Mapping) else None
        if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
            return msg["content"]
    return ""


def _empty_sections() -> dict[str, list[Row]]:
    return {section: [] for section in _SECTION_CAPS}


def _supports_json_object_format(client: Any) -> bool:
    checker = getattr(client, "supports_strict_json_schema", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            return False
    return False


async def _invoke_and_verify_once(
    client: Any,
    prompt: str,
    catalog: Mapping[str, SourceCatalogEntry],
    *,
    enable_thinking: bool,
    thinking_budget: int | None,
    max_completion_tokens: int,
    timeout_seconds: float,
) -> tuple[dict[str, list[Row]], dict[str, int], str]:
    call_kwargs: dict[str, Any] = {
        "temperature": 0.1,
        "enable_thinking": enable_thinking,
        "max_completion_tokens": max_completion_tokens,
        "allow_length_retry": False,
    }
    if enable_thinking and thinking_budget is not None:
        call_kwargs["thinking_budget"] = thinking_budget
    if _supports_json_object_format(client):
        call_kwargs["response_format"] = {"type": "json_object"}
    raw_resp = await asyncio.wait_for(
        client.generate(prompt, **call_kwargs),
        timeout=timeout_seconds,
    )
    text = _extract_response_text(raw_resp)
    if not text:
        raise ValueError("empty AI briefing response")
    parsed = json.loads(unwrap_complete_json_fence(text))
    if not isinstance(parsed, Mapping):
        raise ValueError("AI briefing JSON root is not an object")
    verified, verify_stats = verify_ai_briefing(parsed, catalog)
    if not any(verified.values()):
        raise ValueError("AI briefing produced no verified items")
    model_name = (
        str(raw_resp.get("model") or getattr(client, "model", "") or "")
        if isinstance(raw_resp, Mapping)
        else str(getattr(client, "model", "") or "")
    )
    return verified, verify_stats, model_name


async def generate_ai_briefing(
    ctx: BriefContext,
    cache: PatientPanoramaCache,
    client_factory: Callable[[], Any] | None,
    *,
    force_refresh: bool = False,
    mode: AiBriefingMode = "auto",
) -> Row:
    """异步生成并验真 AI 查房前要点，按病例复杂度自动分级思考并按 (case, version, mode) 单飞缓存。"""
    pack, catalog = build_ai_source_pack(ctx)
    if not catalog:
        return {
            "status": "empty",
            "schema_version": AI_BRIEFING_SCHEMA_VERSION,
            "cache_hit": False,
            "model": "",
            "source_count": 0,
            "thinking_mode": "fast",
            "thinking_reason": "无增量材料",
            "fallback_from_deep": False,
            **_empty_sections(),
        }
    enable_thinking, thinking_budget, max_tokens, resolved_mode, thinking_reason = select_ai_thinking_mode(
        ctx,
        pack,
        catalog,
        requested_mode=mode,
    )
    if client_factory is None:
        return {
            "status": "unavailable",
            "schema_version": AI_BRIEFING_SCHEMA_VERSION,
            "cache_hit": False,
            "model": "",
            "source_count": len(catalog),
            "thinking_mode": resolved_mode,
            "thinking_reason": thinking_reason,
            "fallback_from_deep": False,
            **_empty_sections(),
        }

    cache_key = build_panorama_cache_key(
        schema_version=f"{AI_BRIEFING_SCHEMA_VERSION}|{AI_BRIEFING_PROMPT_VERSION}|{resolved_mode}",
        institute_id=ctx.case[0],
        patient_id=ctx.case[1],
        visit_id=ctx.case[2],
        content_hash=ctx.version,
    )
    prompt = build_ai_briefing_prompt(pack)

    async def _produce() -> Row:
        if not _AI_SLOTS.acquire(blocking=False):
            return {
                "status": "busy",
                "schema_version": AI_BRIEFING_SCHEMA_VERSION,
                "model": "",
                "source_count": len(catalog),
                "thinking_mode": resolved_mode,
                "thinking_reason": thinking_reason,
                "fallback_from_deep": False,
                **_empty_sections(),
            }
        try:
            client = await run_in_threadpool(client_factory)
            if client is None:
                return {
                    "status": "unavailable",
                    "schema_version": AI_BRIEFING_SCHEMA_VERSION,
                    "model": "",
                    "source_count": len(catalog),
                    "thinking_mode": resolved_mode,
                    "thinking_reason": thinking_reason,
                    "fallback_from_deep": False,
                    **_empty_sections(),
                }
            timeout_s = _AI_DEEP_TIMEOUT_SECONDS if enable_thinking else _AI_FAST_TIMEOUT_SECONDS
            try:
                verified, verify_stats, model_name = await _invoke_and_verify_once(
                    client,
                    prompt,
                    catalog,
                    enable_thinking=enable_thinking,
                    thinking_budget=thinking_budget,
                    max_completion_tokens=max_tokens,
                    timeout_seconds=timeout_s,
                )
                return {
                    "status": "ready",
                    "schema_version": AI_BRIEFING_SCHEMA_VERSION,
                    "model": model_name,
                    "source_count": len(catalog),
                    "thinking_mode": resolved_mode,
                    "thinking_reason": thinking_reason,
                    "fallback_from_deep": False,
                    "verify_stats": verify_stats,
                    **verified,
                }
            except Exception as exc:
                if not enable_thinking:
                    raise
                logger.warning(
                    "AI 深度思考提炼失败，自动回退快速模式重试: reason=%s error=%s",
                    thinking_reason,
                    type(exc).__name__,
                )
                verified, verify_stats, model_name = await _invoke_and_verify_once(
                    client,
                    prompt,
                    catalog,
                    enable_thinking=False,
                    thinking_budget=None,
                    max_completion_tokens=_AI_FAST_MAX_COMPLETION_TOKENS,
                    timeout_seconds=_AI_FAST_TIMEOUT_SECONDS,
                )
                return {
                    "status": "ready",
                    "schema_version": AI_BRIEFING_SCHEMA_VERSION,
                    "model": model_name,
                    "source_count": len(catalog),
                    "thinking_mode": "fast",
                    "thinking_reason": f"{thinking_reason}（已自动回退快速模式）",
                    "fallback_from_deep": True,
                    "verify_stats": verify_stats,
                    **verified,
                }
        except Exception as exc:
            logger.warning("AI 查房要点生成失败，降级保留确定性底板: error=%s", type(exc).__name__)
            return {
                "status": "failed",
                "schema_version": AI_BRIEFING_SCHEMA_VERSION,
                "model": "",
                "source_count": len(catalog),
                "thinking_mode": resolved_mode,
                "thinking_reason": thinking_reason,
                "fallback_from_deep": False,
                **_empty_sections(),
            }
        finally:
            _AI_SLOTS.release()

    payload, cache_hit = await cache.get_or_compute(
        cache_key,
        _produce,
        force_refresh=force_refresh,
        should_cache=lambda item: item.get("status") == "ready" and not item.get("fallback_from_deep"),
    )
    payload["cache_hit"] = cache_hit
    return payload
