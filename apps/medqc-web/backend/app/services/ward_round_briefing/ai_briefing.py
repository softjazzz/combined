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
import re
from dataclasses import dataclass
from datetime import datetime
from threading import BoundedSemaphore
from typing import Any, Callable, Literal, Mapping, Sequence

from starlette.concurrency import run_in_threadpool

from ..luxian_0609.structured_output import unwrap_complete_json_fence
from ..patient_panorama_cache import PatientPanoramaCache, build_panorama_cache_key
from .model import CORE_LAB_METRICS, BriefContext, Fact, canonical_lab_metric, stamp
from .ranker import filter_clinical_orders
from .render import render_fact_text, render_source
from .sources import Row, hospital_now

logger = logging.getLogger(__name__)

AI_BRIEFING_SCHEMA_VERSION = "wr-ai-briefing-v1"
AI_BRIEFING_PROMPT_VERSION = "wr-ai-briefing-prompt-v3"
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
    "clinical_problems": 5,
    "clinical_changes": 4,
    "plan_followup": 4,
    "unresolved_issues": 4,
    "round_focus": 3,
    "bedside_questions": 4,
}
_VALID_PLAN_STATUSES = frozenset({"已见落实线索", "部分进展", "未见落实记录", "仅见开立医嘱，待核实执行"})
_VALID_PROBLEM_STATUSES = frozenset({"危急", "加重", "新增", "持续", "改善", "待核实"})
_VALID_CHECK_TYPES = frozenset({"查体", "观察", "问诊", "核对"})
_VALID_CHANGE_TRENDS = frozenset({"改善", "加重", "持续", "新增"})
_EXECUTION_PROOF_CATEGORIES = frozenset({"critical", "note", "lab", "exam"})
_ORDER_ONLY_PLAN_STATUS = "仅见开立医嘱，待核实执行"


@dataclass(frozen=True)
class SourceCatalogEntry:
    """单条进入 AI 上下文的确定性材料索引，用于验真与原文溯源解析。"""

    source_id: str
    category: str  # history | critical | note | exam | lab | plan | order
    summary_text: str
    rendered_sources: tuple[Row, ...]
    snippet: str = ""
    metric: str = ""
    display_name: str = ""
    previous_num: float | None = None
    current_num: float | None = None
    previous_raw: str = ""
    current_raw: str = ""
    is_recovered_from_abnormal: bool = False


def _parse_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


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
        catalog[sid] = SourceCatalogEntry(sid, "history", text[:120], _render_fact_sources(item), text[:420])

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
            catalog[sid] = SourceCatalogEntry(sid, "critical", text[:120], _render_fact_sources(fact), text[:420])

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
            catalog[sid] = SourceCatalogEntry(sid, "note", text[:120], _render_fact_sources(fact), text[:450])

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
            catalog[sid] = SourceCatalogEntry(sid, "exam", text[:120], _render_fact_sources(fact), text[:450])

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
            not f.is_notable,
            f.metric not in CORE_LAB_METRICS,
            not f.has_change,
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
        if fact.reference_range:
            entry["reference_range"] = fact.reference_range
        if fact.is_recovered_from_abnormal:
            entry["status_change"] = "前值异常已恢复正常"
        if fact.lab_remark and fact.lab_remark != fact.value_raw:
            entry["remark"] = fact.lab_remark[:120]
        pack["lab_changes_and_abnormals"].append(entry)
        lab_snippet = render_fact_text(fact)
        if fact.is_comparable and fact.previous_value:
            lab_snippet += f"（前值 {fact.previous_value} {fact.unit}，变化 {fact.delta}）".strip()
        if fact.reference_range:
            lab_snippet += f" · 参考范围 {fact.reference_range}"
        catalog[sid] = SourceCatalogEntry(
            sid,
            "lab",
            render_fact_text(fact)[:120],
            _render_fact_sources(fact),
            lab_snippet[:360],
            metric=fact.metric or "",
            display_name=fact.display_name or "",
            previous_num=_parse_float(fact.previous_value) if (fact.is_comparable and fact.previous_value) else None,
            current_num=float(fact.value_num) if fact.value_num is not None else _parse_float(fact.value_raw),
            previous_raw=fact.previous_value.strip() if (fact.is_comparable and fact.previous_value) else "",
            current_raw=fact.value_raw.strip(),
            is_recovered_from_abnormal=bool(fact.is_recovered_from_abnormal),
        )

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
        catalog[sid] = SourceCatalogEntry(sid, "plan", text[:120], _render_fact_sources(task), text[:320])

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
        order_snippet = " · ".join(filter(None, (name, order.order_status, _relative_hours_label(order.event_time, end_dt))))
        catalog[sid] = SourceCatalogEntry(sid, "order", name[:120], _render_fact_sources(order), order_snippet[:240])

    return pack, catalog


_PROMPT_HEADER = (
    f"[{AI_BRIEFING_SCHEMA_VERSION}]\n"
    "你是一名三甲医院住院部临床查房助手。请仅依据下方经过时间隔离的病历增量材料，"
    "按“以临床问题为中心（POMR）”的方式，为即将查房的医生生成简明、精准、可溯源核对的查房要点 JSON。\n\n"
    "必须严格遵守：\n"
    "1. 严禁编造材料中未出现的症状、体征、数值、诊断或治疗；材料不足的板块输出空数组 []。\n"
    "2. 每一条输出必须附带实际支撑它的 source_ids（只能使用输入 JSON 中已有的 source_id，可关联多条跨源证据）。\n"
    "3. 严禁把“开立医嘱”或“备血/检查申请”说成“已完成/已执行”，仅见医嘱时状态必须写“仅见开立医嘱，待核实执行”。\n"
    "4. 若较早会诊/病程转述与较新检验数值方向相反，必须并列说明两处时点与数值，不可互相覆盖。\n"
    "5. 优先按临床问题聚合（clinical_problems 最多 5 项，危急事件必须排第 1）：把同一问题的当前情况、较前变化与床旁核实聚在同一条里，避免在不同板块反复重复同一件事。\n"
    "6. clinical_problems 的 status 必须有客观病历依据（危急|加重|新增|持续|改善|待核实），无前后对比时严禁编造“改善/加重”；evidence_quote 摘取材料中 10~30 字核心原句片段用于原文高亮。\n"
    "7. 严谨推断边界：跨源关联时只陈述客观共存事实与待核查方向，不擅自推导未经证实的因果机制（如勿把镇静药物臆断为低PaCO2/通气过度的原因）；严禁夸大数值增幅（增幅未达 100%/2倍 时严禁写“翻倍”，应写客观前后值或准确增幅/显著升高）；表述数值与参考范围关系时必须严格核对大小（如实测值已大于参考下限时严禁写“未达正常下限以上”，可写“已恢复至正常下限附近/略高于下限”）。\n"
    "8. 追问安全边界：bedside_check 仅限病史询问、床旁查体核对、监护/呼吸机参数确认或待回结果追踪，严禁建议对高危患者执行诱发风险的操作测试（如严禁对洼田饮水4级等重度吞咽障碍患者建议再次饮水试吞）。\n"
    "9. 临床简明风格：单字段控制在 45 字以内，直接给临床结论与关键数值。仅输出合法 JSON，不要输出额外解释或 Markdown 围栏。\n\n"
    "输出 JSON 结构：\n"
    "{\n"
    '  "clinical_problems": [\n'
    '    {\n'
    '      "title": "简洁临床问题名（如：压力性损伤与皮肤完整性）",\n'
    '      "status": "危急|加重|新增|持续|改善|待核实",\n'
    '      "current_situation": "已知客观事实与关键数值",\n'
    '      "change_summary": "较前变化（无对比留空字符串）",\n'
    '      "bedside_check": "本次查房床旁需核实/查体/问诊的具体动作",\n'
    '      "check_type": "查体|观察|问诊|核对",\n'
    '      "evidence_quote": "来自材料原文的10-30字核心句段",\n'
    '      "source_ids": ["N1", "L1"]\n'
    '    }\n'
    '  ],\n'
    '  "clinical_changes": [{"summary": "核心病情/检验/检查变化", "trend": "改善|加重|持续|新增", "source_ids": ["L1"]}],\n'
    '  "plan_followup": [{"plan": "上次计划或会诊建议", "status": "已见落实线索|部分进展|未见落实记录|仅见开立医嘱，待核实执行", "detail": "客观依据", "source_ids": ["P1"]}],\n'
    '  "unresolved_issues": [{"issue": "尚未归入上方问题的待核对项（无则空数组）", "source_ids": ["N1"]}]\n'
    "}\n\n"
    "输入病历增量材料：\n"
)


def build_ai_briefing_prompt(pack: Mapping[str, Any]) -> str:
    return _PROMPT_HEADER + json.dumps(pack, ensure_ascii=False, separators=(",", ":"))


def _resolve_sources(source_ids: list[str], catalog: Mapping[str, SourceCatalogEntry]) -> list[Row]:
    resolved: list[Row] = []
    seen: set[tuple[str, str, str, str, str]] = set()
    for sid in source_ids:
        entry = catalog.get(sid)
        if not entry:
            continue
        for src in entry.rendered_sources:
            key = (
                entry.source_id,
                str(src.get("table", "")),
                str(src.get("document_id", "")),
                str(src.get("time", "")),
                str(src.get("role", "")),
            )
            if key in seen:
                continue
            seen.add(key)
            item = dict(src)
            item["source_id"] = entry.source_id
            if entry.snippet:
                item["snippet"] = entry.snippet
            resolved.append(item)
    return resolved


def _citation_dedup_key(src: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    """将稳定事实标识 source_id（及角色）纳入引用区分键，避免同报告不同检验项共用同一摘录。"""
    fact_key = str(src.get("source_id", "")).strip() or str(src.get("label") or src.get("title") or "").strip()
    return (
        fact_key,
        str(src.get("table", "")),
        str(src.get("document_id", "")),
        str(src.get("time", "")),
        str(src.get("role", "")),
    )


def _attach_citations(verified: dict[str, list[Row]]) -> list[Row]:
    """为全部已验真条目生成统一的论文式 [1][2]... 证据引用目录，避免界面满屏重复出处标签。"""
    citations: list[Row] = []
    index_by_key: dict[tuple[str, str, str, str, str], int] = {}

    def register(src: Row) -> int:
        key = _citation_dedup_key(src)
        idx = index_by_key.get(key)
        if idx is None:
            idx = len(citations) + 1
            index_by_key[key] = idx
            citations.append(
                {
                    "index": idx,
                    "source_id": str(src.get("source_id", "")),
                    "document_id": str(src.get("document_id", "")),
                    "table": str(src.get("table", "")),
                    "title": str(src.get("title", "")),
                    "label": str(src.get("label") or src.get("title") or ""),
                    "time": str(src.get("time", "")),
                    "role": str(src.get("role", "current")),
                    "snippet": str(src.get("snippet", "")),
                }
            )
        elif not citations[idx - 1].get("snippet") and src.get("snippet"):
            citations[idx - 1]["snippet"] = str(src.get("snippet", ""))
        return idx

    for section in ("clinical_problems", "round_focus", "bedside_questions", "clinical_changes", "plan_followup", "unresolved_issues"):
        for item in verified.get(section, ()):
            idxs: list[int] = []
            for src in item.get("sources", ()):
                idx = register(src)
                if idx not in idxs:
                    idxs.append(idx)
            item["citation_indices"] = idxs
    return citations


def extract_lab_trends(ctx: BriefContext) -> list[Row]:
    """确定性提取窗口内具备前后可比数值的结构化检验变化表（零模型，100% 数值保真）。"""
    comparable = [
        fact
        for fact in ctx.facts
        if fact.kind == "检验"
        and not fact.superseded
        and not fact.background_only
        and fact.is_comparable
        and fact.previous_value
    ]
    comparable.sort(
        key=lambda f: (
            f.metric not in CORE_LAB_METRICS,
            not f.is_abnormal,
            not f.is_notable,
            -f.event_time.timestamp(),
            f.display_name,
        )
    )
    rows: list[Row] = []
    for fact in comparable[:8]:
        src = fact.sources[0] if fact.sources else None
        rows.append(
            {
                "name": _short_item_label(fact.display_name, max_len=16) or fact.display_name,
                "specimen": fact.specimen or "",
                "previous": fact.previous_value,
                "current": fact.value_raw,
                "delta": fact.delta,
                "unit": fact.unit,
                "flag": fact.flag,
                "reference": fact.reference_range,
                "time": stamp(fact.event_time),
                "document_id": src.document_id if src else "",
            }
        )
    return rows


_NUMERIC_PAIR_RE = re.compile(
    r"(?:(?<![:\d])(\d+(?:\.\d+)?)\s*(?:[A-Za-z%/μµ·]+\s*)?"
    r"(?:→|->|-->|升至|上升至|增至|升高至|降至|下降至|减至|变至|变为)\s*(\d+(?:\.\d+)?)(?![:\d]))"
    r"|(?:(?:由|从)\s*(\d+(?:\.\d+)?)\s*(?:[A-Za-z%/μµ·]+\s*)?(?:至|到)\s*(\d+(?:\.\d+)?)(?![:\d]))"
)
_CLAUSE_SPLIT_RE = re.compile(r"([，,。；;\n]+)")
_DOUBLING_TOKEN_RE = re.compile(r"(?:均|都|双双)?(?:较前)?翻倍")
_ASCII_METRIC_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9-]{1,10}(?![A-Za-z0-9])")
_IGNORED_UNIT_TOKENS = frozenset(
    {
        "MG", "ML", "UG", "NG", "PG", "KG", "MMOL", "UMOL", "IU", "UL", "FL", "DL",
        "MMHG", "KPA", "BPM", "MIN", "HR", "DAY", "IV", "PO", "QD", "BID", "TID", "PRN",
        "CT", "MRI", "US", "DR", "ICU", "VTE",
    }
)
_METRIC_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("CRP", ("超敏c反应蛋白", "全程c反应蛋白", "c反应蛋白", "hs-crp", "hscrp", "crp")),
    ("PCT", ("降钙素原", "pct")),
    ("WBC", ("白细胞计数", "白细胞", "wbc")),
    ("HGB", ("血红蛋白", "hgb", "hb")),
    ("PLT", ("血小板计数", "血小板", "plt")),
    ("ALT", ("丙氨酸氨基转移酶", "丙氨酸转氨酶", "谷丙转氨酶", "alt")),
    ("AST", ("天门冬氨酸氨基转移酶", "天冬氨酸氨基转移酶", "谷草转氨酶", "ast")),
    ("TBIL", ("总胆红素", "tbil")),
    ("DBIL", ("直接胆红素", "dbil")),
    ("ALB", ("血清白蛋白", "白蛋白", "alb")),
    ("CR", ("血肌酐", "肌酐", "scr", "crea", "cr")),
    ("BUN", ("尿素氮", "尿素", "bun", "urea")),
    ("K", ("血清钾", "血钾", "钾离子")),
    ("NA", ("血清钠", "血钠", "钠离子")),
    ("LAC", ("血乳酸", "乳酸", "lac")),
    ("DDIMER", ("d-二聚体", "d二聚体", "d-dimer")),
    ("BNP", ("nt-probnp", "probnp", "脑钠肽", "bnp")),
    ("TROP", ("肌钙蛋白", "ctni", "ctnt")),
    ("PCO2", ("二氧化碳分压", "paco2", "pco2")),
    ("PO2", ("氧分压", "pao2", "po2")),
    ("TRANSAMINASE", ("转氨酶", "肝酶")),
    ("BILIRUBIN", ("胆红素",)),
)
_METRIC_FAMILY_EXPANSION: dict[str, frozenset[str]] = {
    "TRANSAMINASE": frozenset({"ALT", "AST"}),
    "BILIRUBIN": frozenset({"TBIL", "DBIL"}),
}


_PREFIX_DELIMITERS = frozenset(" \t\r\n，,。；;：:（）()[]【】、")


def _match_exact_alias_metric(token: str) -> str | None:
    lowered = token.lower()
    for code, aliases in _METRIC_ALIASES:
        if lowered in aliases:
            return code
    return None


def _extract_metrics_from_text(segment: str) -> set[str]:
    lowered = segment.lower()
    found: set[str] = set()
    for code, aliases in _METRIC_ALIASES:
        for alias in aliases:
            if alias.isascii():
                if re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", lowered):
                    found.add(code)
                    break
            elif alias in lowered:
                found.add(code)
                break
    for raw_tok in _ASCII_METRIC_RE.findall(segment):
        tok = raw_tok.upper()
        if tok in _IGNORED_UNIT_TOKENS:
            continue
        if not any(tok == alias.upper() for _, aliases in _METRIC_ALIASES for alias in aliases if alias.isascii()):
            found.add(tok)
    return found


def _trailing_numeric_pair(segment: str) -> tuple[re.Match[str], str] | None:
    """仅当数值前后对（含可选单位）紧贴片段右边界时返回该匹配及其前文。"""
    tail = segment.rstrip()
    matches = list(_NUMERIC_PAIR_RE.finditer(tail))
    if not matches:
        return None
    last = matches[-1]
    after = tail[last.end() :].strip()
    if not after or all(ch.isascii() and (ch.isalpha() or ch in "%/·^-") or ch in "μµ" for ch in after):
        return last, tail[: last.start()]
    return None


def _trailing_claim_metric(
    local_prefix: str,
    structured_labs: Sequence[tuple[str, str, float, float, str, str]] = (),
    *,
    strip_from_chars: bool = False,
) -> str | None:
    """仅识别紧邻陈述/数值右边界的唯一明确指标，避免前缀中其他指标跨越中间文本被误绑。"""
    tail = local_prefix.rstrip()
    if strip_from_chars:
        tail = tail.rstrip("由从").rstrip()
    else:
        trailing_pair = _trailing_numeric_pair(tail)
        if trailing_pair is not None:
            tail = trailing_pair[1].rstrip().rstrip("由从").rstrip()
    if not tail:
        return None

    cut = max((tail.rfind(ch) for ch in _PREFIX_DELIMITERS), default=-1)
    token = tail[cut + 1 :].strip()
    if not token:
        return None

    # 1) 完整项目名（或去“测定”简称）精确相等时直达结构化权威 metric，严禁子串匹配
    for auth_metric, disp, *_ in structured_labs:
        short_disp = _short_item_label(disp, max_len=24)
        if token == disp or (short_disp and token == short_disp):
            return auth_metric

    # 2) 整词匹配已知临床别名，防止“糖化血红蛋白”命中“血红蛋白”、“CRP升高且尿量”命中“CRP”
    exact = _match_exact_alias_metric(token)
    if exact:
        return exact

    # 3) 紧贴右边界的 ASCII 指标缩写（如“且ALT”中紧邻“翻倍”的 ALT），委托权威 canonical_lab_metric
    ascii_matches = list(_ASCII_METRIC_RE.finditer(token))
    if ascii_matches and ascii_matches[-1].end() == len(token):
        tok = ascii_matches[-1].group(0)
        tok_upper = tok.upper()
        if tok_upper not in _IGNORED_UNIT_TOKENS:
            alias_hit = _match_exact_alias_metric(tok)
            if alias_hit:
                return alias_hit
            canon = canonical_lab_metric("", tok).strip().upper()
            return canon or tok_upper

    return None


def _expand_metric_targets(targets: set[str], available_specific: set[str] | None = None) -> set[str]:
    expanded: set[str] = set()
    for code in targets:
        members = _METRIC_FAMILY_EXPANSION.get(code)
        if members:
            narrowed = (members & available_specific) if available_specific else set()
            expanded.update(narrowed or members)
        else:
            expanded.add(code)
    return expanded


def _extract_attributed_pairs(text_block: str) -> list[tuple[set[str], float, float, str, str]]:
    """逐分句提取数值前后对，并仅归属给紧邻该数值对前的明确指标，防止跨指标串扰。"""
    results: list[tuple[set[str], float, float, str, str]] = []
    for clause in _CLAUSE_SPLIT_RE.split(text_block):
        if not clause or _CLAUSE_SPLIT_RE.fullmatch(clause):
            continue
        prev_end = 0
        for match in _NUMERIC_PAIR_RE.finditer(clause):
            prev_s = match.group(1) or match.group(3) or ""
            curr_s = match.group(2) or match.group(4) or ""
            try:
                prev_v, curr_v = float(prev_s), float(curr_s)
            except ValueError:
                prev_end = match.end()
                continue
            local_prefix = clause[prev_end : match.start()]
            metric = _trailing_claim_metric(local_prefix, strip_from_chars=True)
            if metric:
                pair_metrics = {metric}
            else:
                raw_subject = local_prefix.rstrip().rstrip("由从").strip()
                pair_metrics = {f"__RAW__:{raw_subject}"} if raw_subject else set()
            results.append((pair_metrics, prev_v, curr_v, prev_s, curr_s))
            prev_end = match.end()
    return results


def _objective_change_phrase(
    prev_v: float,
    curr_v: float,
    prev_s: str,
    curr_s: str,
    *,
    already_has_numbers: bool,
) -> str:
    if prev_v > 0 and curr_v > prev_v:
        if already_has_numbers:
            return "升高" if (curr_v / prev_v) >= 1.1 else "小幅升高"
        return f"由{prev_s}升至{curr_s}"
    if curr_v < prev_v:
        return "下降" if already_has_numbers else f"由{prev_s}降至{curr_s}"
    if curr_v == prev_v:
        return "持平" if already_has_numbers else f"持平（{prev_s}→{curr_s}）"
    return "变化" if already_has_numbers else f"由{prev_s}变至{curr_s}"


def _match_structured_for_single_metric(
    metric_codes: set[str],
    structured_labs: Sequence[tuple[str, str, float, float, str, str]],
) -> list[tuple[float, float, str, str]]:
    """严格按权威结构化 metric 匹配前后值，严禁从展示名子串扩大身份或借用其他检验。"""
    if not metric_codes:
        return []
    return [
        (pv, cv, ps, cs)
        for auth_metric, _disp, pv, cv, ps, cs in structured_labs
        if auth_metric in metric_codes
    ]


def _resolve_metric_pairs(
    raw_target: str,
    structured_labs: Sequence[tuple[str, str, float, float, str, str]],
    text_pairs: Sequence[tuple[set[str], float, float, str, str]],
    text_specific_metrics: set[str],
    *,
    allow_unlabeled_fallback: bool = True,
) -> list[tuple[float, float, str, str]]:
    """为单个已识别指标查找对应前后数值对：权威结构化检验优先，其次同指标文本前后值。"""
    expanded = _expand_metric_targets({raw_target}, text_specific_metrics)
    if structured_labs:
        s_hits = _match_structured_for_single_metric(expanded, structured_labs)
        if s_hits:
            return s_hits
    if text_pairs:
        labeled = [
            (pv, cv, ps, cs)
            for ms, pv, cv, ps, cs in text_pairs
            if _expand_metric_targets(ms) & expanded
        ]
        if labeled:
            return labeled
        if allow_unlabeled_fallback:
            unlabeled = [(pv, cv, ps, cs) for ms, pv, cv, ps, cs in text_pairs if not ms]
            if unlabeled and len(unlabeled) == len(text_pairs):
                return unlabeled
    return []


def _guard_doubling_claim(
    text: str,
    *reference_texts: str,
    source_entries: Sequence[SourceCatalogEntry] = (),
) -> str:
    """P1 数值一致性护栏：严格按权威 metric 与紧邻主语核验“翻倍”，归属不清时统一中性降级。"""
    if "翻倍" not in text:
        return text

    structured_labs: list[tuple[str, str, float, float, str, str]] = []
    for entry in source_entries:
        if entry.category != "lab" or entry.previous_num is None or entry.current_num is None:
            continue
        # 严格以权威结构化 metric 为唯一身份；仅当缺失时委托 canonical_lab_metric，绝不按展示名子串扩权
        auth_metric = entry.metric.strip() or canonical_lab_metric("", entry.display_name).strip()
        if not auth_metric:
            continue
        prev_s = entry.previous_raw or f"{entry.previous_num:g}"
        curr_s = entry.current_raw or f"{entry.current_num:g}"
        structured_labs.append((auth_metric.upper(), entry.display_name, entry.previous_num, entry.current_num, prev_s, curr_s))

    text_pairs: list[tuple[set[str], float, float, str, str]] = []
    for block in (text, *reference_texts):
        if block:
            text_pairs.extend(_extract_attributed_pairs(block))
    text_specific_metrics = {m for ms, *_ in text_pairs for m in ms if m not in _METRIC_FAMILY_EXPANSION}

    parts = _CLAUSE_SPLIT_RE.split(text)
    out_parts: list[str] = []
    for part in parts:
        if not part or "翻倍" not in part:
            out_parts.append(part)
            continue

        rebuilt: list[str] = []
        cursor = 0
        for match in _DOUBLING_TOKEN_RE.finditer(part):
            local_prefix = part[cursor : match.start()]
            token_text = match.group(0)
            has_plural_quantifier = any(q in token_text for q in ("均", "都", "双双"))
            trailing_metric = _trailing_claim_metric(local_prefix, structured_labs)
            prefix_metrics = _extract_metrics_from_text(local_prefix)

            # 场景 A：多指标合称（含“均/都/双双翻倍”或前缀出现多个不同指标如“CRP与ALT翻倍”），
            # 须末尾主语可识别且所有列举指标各自达到 >=2.0 倍才放行，否则统一中性降级，严禁注入单一指标数值。
            if has_plural_quantifier or len(prefix_metrics) > 1:
                all_verified_doubled = bool(trailing_metric) and len(prefix_metrics) >= 2
                if all_verified_doubled:
                    for raw_code in sorted(prefix_metrics):
                        per_pairs = _resolve_metric_pairs(
                            raw_code,
                            structured_labs,
                            text_pairs,
                            text_specific_metrics,
                            allow_unlabeled_fallback=False,
                        )
                        if not per_pairs or not all(pv > 0 and (cv / pv) >= 2.0 for pv, cv, _, _ in per_pairs):
                            all_verified_doubled = False
                            break
                rebuilt.append(local_prefix)
                rebuilt.append(token_text if all_verified_doubled else "变化（数值待核对）")
                cursor = match.end()
                continue

            # 场景 B：紧邻“翻倍”的唯一明确主语（如“CRP翻倍”“且ALT翻倍”“CRP 52.9→91.6 翻倍”）
            if trailing_metric:
                matched = _resolve_metric_pairs(
                    trailing_metric, structured_labs, text_pairs, text_specific_metrics
                )
            else:
                # 场景 C：无明确紧邻主语（如“尿量翻倍”“CRP升高且尿量翻倍”），仅允许紧贴“翻倍”前的内联数值对，
                # 严禁从句首其他指标或结构化来源借用数值。
                matched = []
                trailing_pair = _trailing_numeric_pair(local_prefix)
                if trailing_pair is not None:
                    pair_match = trailing_pair[0]
                    prev_s = pair_match.group(1) or pair_match.group(3) or ""
                    curr_s = pair_match.group(2) or pair_match.group(4) or ""
                    try:
                        matched = [(float(prev_s), float(curr_s), prev_s, curr_s)]
                    except ValueError:
                        matched = []

            rebuilt.append(local_prefix)
            if matched:
                unique_by_val: dict[tuple[float, float], tuple[float, float, str, str]] = {}
                for pv, cv, ps, cs in matched:
                    unique_by_val.setdefault((pv, cv), (pv, cv, ps, cs))
                unique_pairs = list(unique_by_val.values())
                if all(pv > 0 and (cv / pv) >= 2.0 for pv, cv, _, _ in unique_pairs):
                    rebuilt.append(token_text)
                elif len(unique_pairs) == 1:
                    pv, cv, ps, cs = unique_pairs[0]
                    has_nums = bool(ps and cs and ps in part and cs in part)
                    rebuilt.append(_objective_change_phrase(pv, cv, ps, cs, already_has_numbers=has_nums))
                else:
                    rebuilt.append("变化（数值待核对）")
            else:
                rebuilt.append("变化（数值待核对）")
            cursor = match.end()

        rebuilt.append(part[cursor:])
        out_parts.append("".join(rebuilt))

    return "".join(out_parts)


def _match_legacy_bedside_questions(
    focus_items: Sequence[Row],
    questions: Sequence[Row],
) -> dict[int, Row]:
    """旧版 round_focus 与 bedside_questions 仅按明确且唯一的关联标识配对；目标与来源冲突时必须独立展示。"""
    matched_by_focus: dict[int, list[Row]] = {}
    focus_titles = [str(f.get("title") or "").strip() for f in focus_items]
    focus_sid_sets = [set(str(s) for s in (f.get("source_ids") or ())) for f in focus_items]

    for q in questions:
        q_sids = set(str(s) for s in (q.get("source_ids") or ()))
        if not q_sids:
            continue
        q_target = str(q.get("target") or "").strip()
        # 1) 若 target 明确指向某个/多个焦点标题，仅当唯一命中且来源归属该焦点才配对；
        #    若目标与来源冲突或目标存在同名歧义，一律独立展示，禁止回退到按来源配给其他焦点。
        target_name_hits = [
            idx
            for idx, title in enumerate(focus_titles)
            if q_target and title and q_target == title
        ]
        if target_name_hits:
            if len(target_name_hits) == 1 and q_sids <= focus_sid_sets[target_name_hits[0]]:
                matched_by_focus.setdefault(target_name_hits[0], []).append(q)
            continue

        # 2) 仅当 target 未明确指向任何焦点标题时，才允许按 source_ids 唯一归属配对
        overlap_hits = [idx for idx, f_sids in enumerate(focus_sid_sets) if q_sids & f_sids]
        if len(overlap_hits) == 1 and q_sids <= focus_sid_sets[overlap_hits[0]]:
            matched_by_focus.setdefault(overlap_hits[0], []).append(q)

    return {idx: qs[0] for idx, qs in matched_by_focus.items() if len(qs) == 1}


def _clean_text(value: Any, *, max_len: int = 160) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:max_len]


def verify_ai_briefing(
    raw_obj: Mapping[str, Any],
    catalog: Mapping[str, SourceCatalogEntry],
) -> tuple[dict[str, list[Row]], dict[str, int]]:
    """程序硬边界验真：强校验 source_id 溯源、纯医嘱状态降级、危急值强置顶及 POMR 兼容投影。"""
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

            item_entries = [catalog[sid] for sid in good_sids]
            built: Row | None = None
            if section == "clinical_problems":
                title = _clean_text(item.get("title"), max_len=60)
                current = _clean_text(item.get("current_situation"), max_len=140)
                change_summary = _clean_text(item.get("change_summary"), max_len=100)
                bedside_check = _clean_text(item.get("bedside_check"), max_len=120)
                quote = _clean_text(item.get("evidence_quote"), max_len=80)
                status = _clean_text(item.get("status"), max_len=12)
                if status not in _VALID_PROBLEM_STATUSES:
                    status = "待核实"
                check_type = _clean_text(item.get("check_type"), max_len=8)
                if check_type not in _VALID_CHECK_TYPES:
                    check_type = "核对"
                if title and (current or bedside_check):
                    title = _guard_doubling_claim(title, current, change_summary, source_entries=item_entries)
                    current = _guard_doubling_claim(current, title, change_summary, source_entries=item_entries)
                    change_summary = _guard_doubling_claim(change_summary, title, current, source_entries=item_entries)
                    built = {
                        "title": title,
                        "status": status,
                        "current_situation": current,
                        "change_summary": change_summary,
                        "bedside_check": bedside_check,
                        "check_type": check_type,
                        "evidence_quote": quote,
                        "source_ids": good_sids,
                        "sources": sources,
                        "pinned_critical": False,
                    }
            elif section == "clinical_changes":
                summary = _clean_text(item.get("summary"))
                trend = _clean_text(item.get("trend"), max_len=8)
                if trend not in _VALID_CHANGE_TRENDS:
                    trend = ""
                # 硬边界：若引用的全部结构化检验均由异常恢复至正常范围，严禁误标为“加重”。
                if (
                    trend == "加重"
                    and item_entries
                    and all(e.category == "lab" and e.is_recovered_from_abnormal for e in item_entries)
                ):
                    trend = "改善"
                if summary:
                    summary = _guard_doubling_claim(summary, source_entries=item_entries)
                    built = {"summary": summary, "trend": trend, "source_ids": good_sids, "sources": sources}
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
                    title = _guard_doubling_claim(title, reason, source_entries=item_entries)
                    reason = _guard_doubling_claim(reason, title, source_entries=item_entries)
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

    # 双向兼容投影：新 POMR 输出自动填充 round_focus / bedside_questions，旧输出自动合成 clinical_problems
    if verified["clinical_problems"]:
        if not verified["round_focus"]:
            verified["round_focus"] = [
                {
                    "title": p["title"],
                    "reason": p["current_situation"] or p["change_summary"],
                    "source_ids": list(p["source_ids"]),
                    "sources": [dict(s) for s in p["sources"]],
                    "pinned_critical": bool(p.get("pinned_critical")),
                }
                for p in verified["clinical_problems"][: _SECTION_CAPS["round_focus"]]
            ]
        if not verified["bedside_questions"]:
            verified["bedside_questions"] = [
                {
                    "question": p["bedside_check"],
                    "target": p["title"],
                    "check_type": p.get("check_type", "核对"),
                    "source_ids": list(p["source_ids"]),
                    "sources": [dict(s) for s in p["sources"]],
                }
                for p in verified["clinical_problems"]
                if p.get("bedside_check")
            ][: _SECTION_CAPS["bedside_questions"]]
    elif verified["round_focus"]:
        matched_q = _match_legacy_bedside_questions(verified["round_focus"], verified["bedside_questions"])
        verified["clinical_problems"] = [
            {
                "title": f["title"],
                "status": "危急" if f.get("pinned_critical") else "待核实",
                "current_situation": f.get("reason", ""),
                "change_summary": "",
                "bedside_check": matched_q[idx]["question"] if idx in matched_q else "",
                "check_type": matched_q[idx].get("check_type", "核对") if idx in matched_q else "核对",
                "evidence_quote": "",
                "source_ids": list(f["source_ids"]),
                "sources": [dict(s) for s in f["sources"]],
                "pinned_critical": bool(f.get("pinned_critical")),
            }
            for idx, f in enumerate(verified["round_focus"])
        ]

    # 硬边界：窗口内危急事件若未被模型纳入 round_focus / clinical_problems，由程序强制置顶补入
    critical_entries = [entry for entry in catalog.values() if entry.category == "critical"]
    if critical_entries:
        cited_in_focus = {sid for item in verified["round_focus"] for sid in item.get("source_ids", ())}
        cited_in_problems = {sid for item in verified["clinical_problems"] for sid in item.get("source_ids", ())}
        pinned_focus: list[Row] = []
        pinned_problems: list[Row] = []
        for entry in critical_entries:
            resolved_crit = _resolve_sources([entry.source_id], catalog)
            if entry.source_id not in cited_in_focus:
                pinned_focus.append(
                    {
                        "title": f"危急事件待核实：{entry.summary_text[:40]}",
                        "reason": "窗口内存在危急值/抢救记录，程序强置顶核对处置与复核。",
                        "source_ids": [entry.source_id],
                        "sources": resolved_crit,
                        "pinned_critical": True,
                    }
                )
                stats["pinned_critical_count"] += 1
            if entry.source_id not in cited_in_problems:
                pinned_problems.append(
                    {
                        "title": f"危急事件待核实：{entry.summary_text[:36]}",
                        "status": "危急",
                        "current_situation": entry.summary_text,
                        "change_summary": "",
                        "bedside_check": "核对危急值复查结果及当前紧急处置落实情况。",
                        "check_type": "核对",
                        "evidence_quote": entry.summary_text[:30],
                        "source_ids": [entry.source_id],
                        "sources": [dict(s) for s in resolved_crit],
                        "pinned_critical": True,
                    }
                )
        if pinned_focus:
            verified["round_focus"] = (pinned_focus + verified["round_focus"])[: _SECTION_CAPS["round_focus"]]
            stats["kept_items"] += min(len(pinned_focus), _SECTION_CAPS["round_focus"])
        if pinned_problems:
            verified["clinical_problems"] = (pinned_problems + verified["clinical_problems"])[
                : _SECTION_CAPS["clinical_problems"]
            ]

    citations = _attach_citations(verified)
    verified["citations"] = citations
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
    return {**{section: [] for section in _SECTION_CAPS}, "citations": [], "lab_trends": []}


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
    if not any(verified.get(sec) for sec in _SECTION_CAPS):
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
    lab_trends = extract_lab_trends(ctx)
    if not catalog:
        return {
            "status": "empty",
            "schema_version": AI_BRIEFING_SCHEMA_VERSION,
            "cache_hit": False,
            "model": "",
            "source_count": 0,
            "requested_mode": mode,
            "thinking_mode": "fast",
            "thinking_reason": "无增量材料",
            "fallback_from_deep": False,
            "generated_at": stamp(hospital_now()),
            **_empty_sections(),
            "lab_trends": lab_trends,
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
            "requested_mode": mode,
            "thinking_mode": resolved_mode,
            "thinking_reason": thinking_reason,
            "fallback_from_deep": False,
            "generated_at": stamp(hospital_now()),
            **_empty_sections(),
            "lab_trends": lab_trends,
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
                    "requested_mode": mode,
                    "thinking_mode": resolved_mode,
                    "thinking_reason": thinking_reason,
                    "fallback_from_deep": False,
                    "generated_at": stamp(hospital_now()),
                    "verify_stats": verify_stats,
                    "lab_trends": lab_trends,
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
                    "requested_mode": mode,
                    "thinking_mode": "fast",
                    "thinking_reason": f"{thinking_reason}（已自动回退快速模式）",
                    "fallback_from_deep": True,
                    "generated_at": stamp(hospital_now()),
                    "verify_stats": verify_stats,
                    "lab_trends": lab_trends,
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
    payload = dict(payload)
    payload["cache_hit"] = cache_hit
    payload["requested_mode"] = mode
    return payload
