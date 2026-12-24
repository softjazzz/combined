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
from datetime import datetime, timedelta
from threading import BoundedSemaphore
from typing import Any, Callable, Literal, Mapping, Sequence

from starlette.concurrency import run_in_threadpool

from ..luxian_0609.structured_output import unwrap_complete_json_fence
from ..patient_panorama_cache import PatientPanoramaCache, build_panorama_cache_key
from .model import CORE_LAB_METRICS, BriefContext, Fact, stamp
from .ranker import filter_clinical_orders
from .render import render_fact_text, render_source
from .sources import Row, hospital_now, parse_time

logger = logging.getLogger(__name__)

AI_BRIEFING_SCHEMA_VERSION = "wr-ai-briefing-v1"
AI_BRIEFING_PROMPT_VERSION = "wr-ai-briefing-prompt-v4"
AI_BRIEFING_CACHE_VERSION = "post-v4"
AiBriefingMode = Literal["auto", "deep", "fast"]
_AI_FAST_TIMEOUT_SECONDS = 25.0
_AI_DEEP_TIMEOUT_SECONDS = 45.0
_AI_FAST_MAX_COMPLETION_TOKENS = 2000
_AI_DEEP_THINKING_BUDGET = 1800
_AI_DEEP_MAX_COMPLETION_TOKENS = 4500
_AI_DEEP_CATALOG_THRESHOLD = 25
_AI_DEEP_SPECIALTIES = frozenset({"重症"})
_AI_SLOTS = BoundedSemaphore(2)

_SECTIONS: tuple[str, ...] = (
    "clinical_problems",
    "clinical_changes",
    "plan_followup",
    "unresolved_issues",
    "round_focus",
    "bedside_questions",
)
_SECTION_SAFETY_LIMIT = 50
_VALID_PLAN_STATUSES = frozenset({"已见落实线索", "部分进展", "未见落实记录", "仅见开立医嘱，待核实执行"})
_VALID_PROBLEM_STATUSES = frozenset({"危急", "加重", "新增", "持续", "改善", "待核实"})
_VALID_CHECK_TYPES = frozenset({"查体", "观察", "问诊", "核对"})
_VALID_CHANGE_TRENDS = frozenset({"改善", "加重", "持续", "新增"})
_EXECUTION_PROOF_CATEGORIES = frozenset({"critical", "note", "lab", "exam", "surgery"})
_ORDER_ONLY_PLAN_STATUS = "仅见开立医嘱，待核实执行"
_EXAM_LEADING_TAG_RE = re.compile(r"^(?:[（(][^()（）]{1,12}[)）])+")
_EXAM_MODALITY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("NUCLEAR", re.compile(r"(?<![A-Z])(?:PET|SPECT|ECT)(?![A-Z])|骨显像|核素")),
    ("MRI", re.compile(r"(?<![A-Z])(?:MRI|MRA|MRV|MRCP|MR)(?![A-Z])|磁共振|核磁")),
    ("CTA", re.compile(r"(?<![A-Z])CT[AV](?![A-Z])")),
    ("CT", re.compile(r"(?<![A-Z])(?:HR)?CT(?![A-Z])")),
    ("DR", re.compile(r"(?<![A-Z])(?:DR|CR)(?![A-Z])|X线|X光|胸片|平片|摄片")),
    ("US", re.compile(r"超声|彩超|B超|心动图")),
    ("ECG", re.compile(r"(?<![A-Z])(?:ECG|HOLTER)(?![A-Z])|心电图")),
    ("ENDOSCOPY", re.compile(r"胃镜|肠镜|支气管镜|喉镜|膀胱镜|内镜")),
    ("PATHOLOGY", re.compile(r"病理|活检")),
)
_INTERNAL_JSON_KEY_LABELS: tuple[tuple[str, str], ...] = (
    ("key_orders_not_yet_proven_executed", "新开医嘱"),
    ("inpatient_diagnoses_and_background", "在院诊断与背景"),
    ("reported_labs_missing_details", "已回报检验主表"),
    ("clinical_notes_and_consults", "病程/会诊记录"),
    ("previous_round_background", "上次查房背景"),
    ("lab_changes_and_abnormals", "检验结果"),
    ("imaging_and_pathology", "检查/病理报告"),
    ("historical_clinical_clues", "既往病程线索"),
    ("prior_use_baseline", "既往持续用药基线"),
    ("prior_order_history", "既往同类开立记录"),
    ("continuing_issues", "跨查房持续问题"),
    ("recent_surgeries", "近期手术记录"),
    ("critical_events", "危急事件"),
    ("previous_plans", "前次计划"),
    ("source_ids", "来源记录"),
    ("source_id", "来源记录"),
)
_CATEGORY_NATURAL_LABELS: dict[str, str] = {
    "plan": "前次计划",
    "order": "医嘱",
    "exam": "检查报告",
    "lab": "检验结果",
    "note": "病程/会诊记录",
    "history": "前次查房记录",
    "critical": "危急记录",
    "diagnosis": "在院诊断",
    "surgery": "手术记录",
    "continuing": "既往记录",
    "lab_master_reported": "检验主表",
}
_ID_FOLLOW_VERBS = (
    r"(?:记录|提示|显示|要求|建议|新开|开立|证实|回报|载明|提及|指出|示|见|称|为|已|未|无|中|的|"
    r"用药|医嘱|报告|结果|计划|检查|检验)"
)
_ID_PRECEDE_REFS = r"(?:详见|见于|见|依据|根据|据|参考|引用|结合|来源|源自|参见|查|同|核对|核查|核实|追踪)"


@dataclass(frozen=True)
class SourceCatalogEntry:
    """单条进入 AI 上下文的确定性材料索引，用于验真与原文溯源解析。"""

    source_id: str
    category: str  # history | critical | note | exam | lab | plan | order | surgery | diagnosis | continuing | lab_master_reported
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
    matched_report_id: str = ""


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


def _normalize_exam_core(display_name: str) -> str:
    clean = str(display_name or "").strip()
    if not clean:
        return ""
    clean = _EXAM_LEADING_TAG_RE.sub("", clean).strip()
    head = re.split(r"[（(]", clean, maxsplit=1)[0].strip()
    candidate = head if len(head) >= 2 else clean
    return re.sub(r"[\s（）()\-—*·•_]+", "", candidate).upper()


def _extract_exam_modality(display_name: str, kind: str = "") -> str:
    upper = str(display_name or "").strip().upper()
    if upper:
        for modality, pattern in _EXAM_MODALITY_RULES:
            if pattern.search(upper):
                return modality
    if kind == "病理":
        return "PATHOLOGY"
    return ""


def _extract_exam_site_prefix(core: str, modality: str) -> str:
    if not core or not modality:
        return ""
    for mod_name, pattern in _EXAM_MODALITY_RULES:
        if mod_name == modality:
            match = pattern.search(core)
            return core[: match.start()].strip() if match else ""
    return ""


def _match_order_to_exam(
    order: Fact,
    exam_facts: Sequence[tuple[str, Fact]],
) -> str:
    """仅按可靠业务键（order_id）或无冲突 order_id 下的结构化项目/明确模态一致匹配在窗已回报检查/病理报告。

    严禁按共享泛主题弱线索关联，严禁把 CT 医嘱配给 DR/X线/超声/MRI 等不同模态报告，
    且双方均存在正式 order_id 但不一致时严禁关联。
    """
    if order.kind != "非药品医嘱":
        return ""
    order_id = (order.order_id or "").strip()
    order_core = _normalize_exam_core(order.display_name)
    order_mod = _extract_exam_modality(order.display_name)
    order_site = _extract_exam_site_prefix(order_core, order_mod)
    best_sid = ""
    best_key: tuple[int, float] = (-1, float("-inf"))
    for sid, exam in exam_facts:
        if exam.event_time < order.event_time:
            continue
        delta_sec = (exam.event_time - order.event_time).total_seconds()
        if delta_sec > 36 * 3600:
            continue
        exam_id = (exam.order_id or "").strip()
        if order_id and exam_id:
            if order_id != exam_id:
                continue
            score = 3
        else:
            exam_core = _normalize_exam_core(exam.display_name)
            if not order_core or not exam_core:
                continue
            exam_mod = _extract_exam_modality(exam.display_name, exam.kind)
            if (order_mod or exam_mod) and order_mod != exam_mod:
                continue
            score = 0
            if len(order_core) >= 2 and order_core == exam_core:
                score = 2
            elif order_mod and order_mod == exam_mod:
                exam_site = _extract_exam_site_prefix(exam_core, exam_mod)
                if (
                    len(order_site) >= 2
                    and len(exam_site) >= 2
                    and (order_site == exam_site or order_site in exam_site or exam_site in order_site)
                ):
                    score = 2
            elif (
                not order_mod
                and not exam_mod
                and min(len(order_core), len(exam_core)) >= 3
                and (order_core in exam_core or exam_core in order_core)
            ):
                score = 2
        if score > 0:
            cand_key = (score, -delta_sec)
            if cand_key > best_key:
                best_key = cand_key
                best_sid = sid
    return best_sid


def build_ai_source_pack(ctx: BriefContext) -> tuple[dict[str, Any], dict[str, SourceCatalogEntry]]:
    """从已验真的 BriefContext 构造带稳定 source_id 的全量增量上下文包。

    检验项严格优先纳入全部异常/变化的 CORE_LAB_METRICS（含肝酶/白蛋白/血常规/肾功/电解质/血气/炎症），
    避免多检验重症病例截断时丢失核心脏器异常；同时透传窗前持续用药基线、已完成手术、在院诊断、
    跨查房持续线索及主表已回报但明细缺失的检验告警。
    """
    end_dt = ctx.end
    catalog: dict[str, SourceCatalogEntry] = {}
    context_meta: dict[str, Any] = {
        "specialty": ctx.review.specialty,
        "stage": ctx.review.stage,
        "hospital_day": ctx.day,
        "window_hours": round(max(0.0, (ctx.end - ctx.start).total_seconds()) / 3600.0, 1),
        "anchor_note": ctx.anchor,
    }
    if ctx.recent_surgeries:
        latest_surg = max(ctx.recent_surgeries, key=lambda s: s.event_time)
        postop_days = max(0, (ctx.end.date() - latest_surg.event_time.date()).days)
        context_meta["postop_day"] = postop_days
    pack: dict[str, Any] = {
        "context": context_meta,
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

    # 1.1) 已完成手术结构化事实（严格早于截点）
    if ctx.recent_surgeries:
        pack["recent_surgeries"] = []
        for idx, surg in enumerate(ctx.recent_surgeries[:3], 1):
            sid = f"S{idx}"
            text = surg.local_text.strip()[:240]
            if not text:
                continue
            postop_days = max(0, (end_dt.date() - surg.event_time.date()).days)
            pack["recent_surgeries"].append(
                {
                    "source_id": sid,
                    "kind": surg.kind,
                    "surgery_date": surg.event_time.strftime("%Y-%m-%d"),
                    "postop_day": postop_days,
                    "text": text,
                }
            )
            catalog[sid] = SourceCatalogEntry(sid, "surgery", text[:120], _render_fact_sources(surg), text[:320])

    # 1.2) 在院核心诊断与跨窗口专科背景（严格排除出院诊断及截点后记录）
    diag_entries: list[tuple[Fact, str]] = [(d, d.local_text.strip()[:240]) for d in ctx.active_diagnoses[:8]]
    seen_diag_docs = {
        (d.sources[0].table, d.sources[0].document_id, d.local_text[:40])
        for d, _ in diag_entries
        if d.sources
    }
    for chk in ctx.review.checks:
        if chk.reason != "历史线索" or not isinstance(chk.reference, Fact):
            continue
        ref = chk.reference
        sig = (ref.sources[0].table, ref.sources[0].document_id, ref.local_text[:40]) if ref.sources else ("", "", "")
        if sig in seen_diag_docs:
            continue
        seen_diag_docs.add(sig)
        diag_entries.append((ref, ref.local_text.strip()[:240]))
    if diag_entries:
        pack["inpatient_diagnoses_and_background"] = []
        for idx, (dfact, dtext) in enumerate(diag_entries[:8], 1):
            if not dtext:
                continue
            sid = f"D{idx}"
            pack["inpatient_diagnoses_and_background"].append(
                {
                    "source_id": sid,
                    "kind": dfact.kind,
                    "when": dfact.event_time.strftime("%m-%d %H:%M"),
                    "text": dtext,
                }
            )
            catalog[sid] = SourceCatalogEntry(sid, "diagnosis", dtext[:120], _render_fact_sources(dfact), dtext[:320])

    # 1.3) 跨查房持续临床线索（如已确诊静脉血栓、在位引流管、待随访病灶）
    if ctx.review.continuing:
        pack["continuing_issues"] = []
        for idx, citem in enumerate(ctx.review.continuing[:6], 1):
            sid = f"K{idx}"
            orig = citem.origin
            orig_text = render_fact_text(orig).strip()[:240]
            if not orig_text:
                continue
            entry_obj: dict[str, Any] = {
                "source_id": sid,
                "topic": citem.name,
                "origin_time": orig.event_time.strftime("%m-%d %H:%M"),
                "origin_text": orig_text,
            }
            rendered_srcs = list(_render_fact_sources(orig))
            snippet = f"{citem.name}：{orig_text}"
            if citem.progress is not None:
                prog_text = render_fact_text(citem.progress).strip()[:180]
                if prog_text:
                    entry_obj["latest_progress_time"] = citem.progress.event_time.strftime("%m-%d %H:%M")
                    entry_obj["latest_progress"] = prog_text
                    snippet += f"；后续进展：{prog_text}"
                    rendered_srcs.extend(_render_fact_sources(citem.progress))
            pack["continuing_issues"].append(entry_obj)
            catalog[sid] = SourceCatalogEntry(
                sid,
                "continuing",
                f"{citem.name}：{orig_text}"[:120],
                tuple(rendered_srcs),
                snippet[:400],
            )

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
    exam_facts_indexed: list[tuple[str, Fact]] = []
    for fact in ctx.facts:
        if fact.kind in ("检查", "病理") and not fact.superseded and not fact.background_only:
            text = fact.local_text.strip()[:450]
            if not text:
                continue
            e_idx += 1
            if e_idx > 8:
                break
            sid = f"E{e_idx}"
            exam_facts_indexed.append((sid, fact))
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
    selected_labs: list[tuple[Fact, bool]] = [(f, False) for f in labs[:32]]
    if len(selected_labs) < 32 and ctx.recent_lab_baselines:
        in_win_keys = {(f.metric, f.specimen, f.unit) for f, _ in selected_labs}
        for bfact in ctx.recent_lab_baselines:
            if len(selected_labs) >= 32:
                break
            key = (bfact.metric, bfact.specimen, bfact.unit)
            if key in in_win_keys:
                continue
            in_win_keys.add(key)
            selected_labs.append((bfact, True))

    for idx, (fact, is_pre_baseline) in enumerate(selected_labs, 1):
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
        if is_pre_baseline:
            entry["window_scope"] = "窗前48h近期异常/变化基线（本窗暂未复查）"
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

    # 5.1) 检验主表已回报但明细缺失的诚实告警
    reported_missing_by_order: dict[str, str] = {}
    if ctx.reported_labs_missing_details:
        pack["reported_labs_missing_details"] = []
        for idx, mfact in enumerate(ctx.reported_labs_missing_details[:4], 1):
            sid = f"M{idx}"
            if mfact.order_id:
                reported_missing_by_order[mfact.order_id] = sid
            pack["reported_labs_missing_details"].append(
                {
                    "source_id": sid,
                    "subject": mfact.display_name,
                    "specimen": mfact.specimen or "未注明",
                    "reported_at": mfact.event_time.strftime("%m-%d %H:%M"),
                    "text": mfact.local_text,
                }
            )
            catalog[sid] = SourceCatalogEntry(
                sid,
                "lab_master_reported",
                mfact.local_text[:120],
                _render_fact_sources(mfact),
                mfact.local_text[:320],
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

    # 7) 关键临床医嘱（已排除耗材并限备血 <= 1，补充窗前持续用药基线与已回报检查匹配）
    for idx, order in enumerate(filter_clinical_orders(ctx.facts)[:15], 1):
        sid = f"O{idx}"
        name = order.display_name.strip()[:120] or order.local_text.strip()[:120]
        if not name:
            continue
        matched_exam_sid = _match_order_to_exam(order, exam_facts_indexed)
        matched_missing_master_sid = reported_missing_by_order.get(order.order_id, "") if order.order_id else ""
        order_entry: dict[str, Any] = {
            "source_id": sid,
            "kind": order.kind,
            "category": order.order_category,
            "status": order.order_status,
            "when": _relative_hours_label(order.event_time, end_dt),
            "name": name,
        }
        snippet_parts = [name, order.order_status, _relative_hours_label(order.event_time, end_dt)]
        if order.order_prior_count > 0:
            first_str = order.order_prior_first_time.strftime("%m-%d %H:%M") if order.order_prior_first_time else ""
            last_str = order.order_prior_last_time.strftime("%m-%d %H:%M") if order.order_prior_last_time else ""
            if order.kind == "药品医嘱":
                is_cont = bool(order.order_is_continuation)
                order_entry["prior_use_baseline"] = {
                    "is_continuous_renewal": is_cont,
                    "first_order_time": first_str,
                    "last_prior_order_time": last_str,
                    "prior_order_count": order.order_prior_count,
                    "prior_active_days": order.order_prior_days,
                    "note": (
                        "窗口前已有持续同类药品医嘱，本条属常规续配/续开，非首次启用"
                        if is_cont
                        else "窗口前曾开立同类药品医嘱，仅反映开立历史，无法仅凭本条确认首次启用"
                    ),
                }
                if is_cont:
                    snippet_parts.append(
                        f"窗前已持续开立（首次 {first_str}，窗前 {order.order_prior_count} 次/{order.order_prior_days} 天）"
                    )
            else:
                order_entry["prior_order_history"] = {
                    "first_order_time": first_str,
                    "last_prior_order_time": last_str,
                    "prior_order_count": order.order_prior_count,
                    "prior_active_days": order.order_prior_days,
                    "note": "窗口前曾开立同类非药品医嘱（仅反映历史开立记录，不代表持续用药续配或已执行）",
                }
        if matched_exam_sid:
            order_entry["matched_report_source_id"] = matched_exam_sid
            order_entry["report_status"] = "已回报正式报告，请直接结合对应检查报告陈述结果，勿标为待追踪或仅见开立医嘱"
            snippet_parts.append("已有正式报告回报")
        elif matched_missing_master_sid:
            order_entry["matched_report_master_id"] = matched_missing_master_sid
            order_entry["report_status"] = "检验主表已回报但明细缺失，请提醒在LIS核查结果，勿误判为未出报告"
            snippet_parts.append("主表已回报但明细缺失")
        pack["key_orders_not_yet_proven_executed"].append(order_entry)
        order_snippet = " · ".join(filter(None, snippet_parts))
        catalog[sid] = SourceCatalogEntry(
            sid,
            "order",
            name[:120],
            _render_fact_sources(order),
            order_snippet[:280],
            matched_report_id=matched_exam_sid,
        )

    return pack, catalog


_PROMPT_HEADER = (
    f"[{AI_BRIEFING_SCHEMA_VERSION}]\n"
    "你是一名三甲医院住院部临床查房助手。请仅依据下方经过时间隔离的病历增量材料，"
    "按“以临床问题为中心（POMR）”的方式，为即将查房的医生生成简明、精准、可溯源核对的查房要点 JSON。\n\n"
    "必须严格遵守：\n"
    "1. 严禁编造材料中未出现的症状、体征、数值、诊断或治疗；材料不足的板块输出空数组 []。\n"
    "2. 每一条输出必须附带实际支撑它的 source_ids（只能使用输入 JSON 中已有的 source_id，可关联多条跨源证据）。\n"
    "3. 严禁把“开立医嘱”或“备血/检查申请”说成“已完成/已执行”，仅见医嘱时状态必须写“仅见开立医嘱，待核实执行”；但若医嘱已标注 matched_report_source_id（已有正式检查/病理报告回报），必须直接引用对应报告陈述已回报结果，严禁仍写为“待追踪结果”或“仅见开立医嘱”。\n"
    "4. 持续用药防误判：凡药品医嘱带有 prior_use_baseline 且 is_continuous_renewal=true 或存在窗前同类用药记录，均属持续治疗常规续配/续开，严禁推断为“首次启用”“治疗升级”或“血流动力学突然恶化”，更不得仅凭续配医嘱置顶为“危急”问题；无法确认首次启用时，仅客观陈述本窗在用/续开医嘱事实；非药品检验/检查医嘱的重复开立属常规复查，严禁误称为“持续用药续配”。\n"
    "5. 兼顾在院主诊与持续线索：结合 inpatient_diagnoses_and_background、recent_surgeries、continuing_issues 与窗前近期异常检验基线（window_scope）把握核心住院主诊、术后分期及重要合并症（如血栓、电解质紊乱）；若 reported_labs_missing_details 提示主表已回报但明细缺失，应诚实提示在 LIS 核查具体数值，严禁捏造检验结果或误报为未出报告。\n"
    "6. 若较早会诊/病程转述与较新检验数值方向相反，必须并列说明两处时点与数值，不可互相覆盖；plan_followup 仅围绕 previous_plans 核对落实情况，勿把与上次计划无关的常规临时医嘱混入 plan_followup。\n"
    "7. 优先按临床问题聚合（clinical_problems 最多 5 项，危急事件必须排第 1）：把同一问题的当前情况、较前变化与床旁核实聚在同一条里，避免在不同板块反复重复同一件事。\n"
    "8. clinical_problems 的 status 必须有客观病历依据（危急|加重|新增|持续|改善|待核实），无前后对比时严禁编造“改善/加重”；evidence_quote 摘取材料中 10~30 字核心原句片段用于原文高亮。\n"
    "9. 严谨推断边界：跨源关联时只陈述客观共存事实与待核查方向，不擅自推导未经证实的因果机制（如勿把镇静/镇痛药物臆断为低PaCO2/通气过度的原因）；严禁夸大数值增幅（增幅未达 100%/2倍 时严禁写“翻倍”，应写客观前后值或准确增幅/显著升高）；表述数值与参考范围关系时必须严格核对大小（如实测值已大于参考下限时严禁写“未达正常下限以上”，可写“已恢复至正常下限附近/略高于下限”）。\n"
    "10. 追问安全边界：bedside_check 仅限病史询问、床旁查体核对、监护/呼吸机参数确认或待回结果追踪，严禁建议对高危患者执行诱发风险的操作测试（如严禁对洼田饮水4级等重度吞咽障碍患者建议再次饮水试吞）。\n"
    "11. 临床简明风格与净输出：单字段控制在 45 字以内，直接给临床结论与关键数值。严禁在任何面向医生的正文字段中输出内部编号（如 P1/P2/O3/L1/E1/N1/H1/C1/D1/S1/K1）或输入 JSON 的英文字段名（如 imaging_and_pathology、previous_plans 等），来源引用一律仅放在 source_ids 数组中。仅输出合法 JSON，不要输出额外解释或 Markdown 围栏。\n\n"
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


def _format_decimal_delta(prev_num: Any, curr_num: Any, *, blocked: bool) -> str:
    if blocked or prev_num is None or curr_num is None:
        return ""
    try:
        diff = round(float(curr_num) - float(prev_num), 4)
    except (TypeError, ValueError):
        return ""
    text = f"{diff:+g}"
    return text


def extract_lab_trends(ctx: BriefContext) -> list[Row]:
    """确定性提取窗口内具备前后可比数值的结构化检验变化表（零模型，统一消费公共 clinical_lab_trends；本窗无检验时在同一公共计算结果中回退窗前48h异常/恢复基线）。"""
    has_unified = isinstance(ctx.lab_trends, Mapping) and "items" in ctx.lab_trends
    if has_unified:
        unified_items = ctx.lab_trends.get("items")
        if not isinstance(unified_items, list):
            return []

        def _build_unified_row(item: Mapping[str, Any], *, window_scope: str = "") -> Row | None:
            points = item.get("points")
            if not isinstance(points, list) or len(points) < 2:
                return None
            latest = points[-1]
            prev = points[-2]
            latest_time = str(latest.get("time") or "")
            warnings = list(item.get("warnings") or ())
            latest_comp = item.get("latest_comparison") if isinstance(item.get("latest_comparison"), Mapping) else None
            if latest_comp is not None:
                is_comparable = bool(latest_comp.get("is_comparable"))
                blocked_reason = str(latest_comp.get("blocked_reason") or "")
                delta = str(latest_comp.get("delta") or "") if is_comparable else ""
                numeric_change = str(latest_comp.get("numeric_change") or "")
                reference_shift = str(latest_comp.get("reference_shift") or "")
                clinical_direction = str(latest_comp.get("clinical_direction") or "")
            else:
                # 仅兼容未携带 latest_comparison 的极简外部结构，仍依据结构化布尔标志而非中文文案判断
                is_comparable = bool(item.get("is_comparable", False))
                blocked_reason = str(item.get("comparability_blocked_reason") or "")
                delta = _format_decimal_delta(prev.get("value_num"), latest.get("value_num"), blocked=not is_comparable)
                numeric_change = str(item.get("numeric_change") or "")
                reference_shift = str(item.get("reference_shift") or "")
                clinical_direction = str(item.get("clinical_direction") or "")
            canonical_name = str(item.get("canonical_name") or "")
            row_entry: Row = {
                "trend_key": str(item.get("trend_key") or ""),
                "name": _short_item_label(canonical_name, max_len=16) or canonical_name,
                "canonical_name": canonical_name,
                "specimen": str(item.get("specimen") or ""),
                "specimen_status": str(item.get("specimen_status") or ""),
                "previous": str(prev.get("value_raw") or ""),
                "current": str(latest.get("value_raw") or ""),
                "delta": delta,
                "unit": str(item.get("unit") or ""),
                "flag": str(latest.get("abnormal_indicator") or ""),
                "reference": str(latest.get("reference_range") or ""),
                "time": latest_time,
                "document_id": str(latest.get("document_id") or ""),
                "comparison_basis": "previous_to_latest",
                "is_comparable": is_comparable,
                "comparability_blocked_reason": blocked_reason,
                "numeric_change": numeric_change,
                "reference_shift": reference_shift,
                "clinical_direction": clinical_direction,
                "point_count": len(points),
                "course_numeric_change": str(item.get("numeric_change") or ""),
                "course_reference_shift": str(item.get("reference_shift") or ""),
                "course_clinical_direction": str(item.get("clinical_direction") or ""),
                "is_abnormal_series": bool(item.get("is_abnormal_series")),
                "warnings": warnings,
            }
            if window_scope:
                row_entry["window_scope"] = window_scope
            return row_entry

        rows: list[Row] = []
        for item in unified_items:
            if not isinstance(item, Mapping):
                continue
            points = item.get("points")
            if not isinstance(points, list) or len(points) < 2:
                continue
            latest_dt = parse_time(str(points[-1].get("time") or ""))
            if latest_dt is None or latest_dt < ctx.start:
                continue
            built = _build_unified_row(item)
            if built is not None:
                rows.append(built)
            if len(rows) >= 8:
                break
        if not rows and ctx.recent_lab_baselines:
            cutoff_lower = ctx.end - timedelta(hours=48)
            for item in unified_items:
                if not isinstance(item, Mapping):
                    continue
                points = item.get("points")
                if not isinstance(points, list) or len(points) < 2:
                    continue
                latest_dt = parse_time(str(points[-1].get("time") or ""))
                if latest_dt is None or latest_dt >= ctx.start or latest_dt < cutoff_lower:
                    continue
                if not item.get("is_abnormal_series"):
                    continue
                built = _build_unified_row(item, window_scope="窗前48h基线")
                if built is not None:
                    rows.append(built)
                if len(rows) >= 8:
                    break
        # 公共计算器已执行时绝不回退旧 facts 重建（防止被排除的作废/删除记录重新进入趋势）
        return rows

    # 兜底：仅用于直接构造最小 BriefContext（未运行公共计算器、lab_trends 为空字典）的单元测试兼容。
    comparable = [
        fact
        for fact in ctx.facts
        if fact.kind == "检验"
        and not fact.superseded
        and not fact.background_only
        and fact.is_comparable
        and fact.previous_value
    ]
    if not comparable and ctx.recent_lab_baselines:
        comparable = [
            fact
            for fact in ctx.recent_lab_baselines
            if fact.kind == "检验" and fact.is_comparable and fact.previous_value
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
    rows = []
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


def _sanitize_internal_refs(text: str, catalog: Mapping[str, SourceCatalogEntry]) -> str:
    """清理医生可见正文里误泄的内部提示词字段名与 catalog source_id（如 P2/P3/O3、imaging_and_pathology），
    完整保留原句医学事实与独立引用角标 [1][2]，绝不误伤 SpO2/PaO2/PaCO2/P2>A2/L1椎体 等医学缩写。"""
    if not text:
        return ""
    out = text
    for key, label in _INTERNAL_JSON_KEY_LABELS:
        if key in out:
            out = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9_])", label, out)

    valid_ids = [sid for sid in catalog.keys() if re.fullmatch(r"[A-Z][0-9]{1,3}", sid)]
    if not valid_ids:
        return out
    id_alt = "|".join(re.escape(sid) for sid in sorted(valid_ids, key=len, reverse=True))

    # 1) 去除括号内纯内部编号标注，如（O3）、(P1、P2)、[E1]、(见O3)
    out = re.sub(
        rf"[（(\[]\s*(?:{_ID_PRECEDE_REFS}\s*)?(?:{id_alt})(?:\s*[,，、/]\s*(?:{id_alt}))*\s*[）)\]]",
        "",
        out,
    )

    def _label_for(sid: str, next_char: str = "") -> str:
        entry = catalog.get(sid)
        cat = entry.category if entry else ""
        if cat == "order" and next_char in ("新", "开"):
            return "已"
        return _CATEGORY_NATURAL_LABELS.get(cat, "相关记录")

    # 2) 替换多编号并列引用，如 "P1、P2记录..." / "P2/P3" / "P2与O3"
    def _replace_conj(match: re.Match[str]) -> str:
        la = _label_for(match.group("a"))
        lb = _label_for(match.group("b"))
        conj = match.group("conj")
        return la if la == lb else f"{la}{conj}{lb}"

    out = re.sub(
        rf"(?<![A-Za-z0-9_\-])(?P<a>{id_alt})\s*(?P<conj>[和与及])\s*(?P<b>{id_alt})(?![A-Za-z0-9_])",
        _replace_conj,
        out,
    )

    def _replace_list(match: re.Match[str]) -> str:
        first_id = match.group("first")
        suffix = match.group("suffix") or ""
        return _label_for(first_id, suffix[:1]) + suffix

    out = re.sub(
        rf"(?<![A-Za-z0-9_\-])(?P<first>{id_alt})(?:\s*[,，、/]\s*(?:{id_alt}))+(?P<suffix>{_ID_FOLLOW_VERBS})?",
        _replace_list,
        out,
    )

    # 3) 替换主语/归因位置单个内部编号，如 "P3记录..." / "P2要求..." / "O3新开..."
    def _replace_subject(match: re.Match[str]) -> str:
        sid = match.group("sid")
        verb = match.group("verb")
        return _label_for(sid, verb[:1]) + verb

    out = re.sub(
        rf"(?<![A-Za-z0-9_\-])(?P<sid>{id_alt})(?![A-Za-z0-9_])\s*(?P<verb>{_ID_FOLLOW_VERBS})",
        _replace_subject,
        out,
    )

    # 4) 替换引导词后的单个内部编号，如 "见E1" / "依据P2" / "参考O3"
    def _replace_after_ref(match: re.Match[str]) -> str:
        lead = match.group("lead")
        sid = match.group("sid")
        return f"{lead}{_label_for(sid)}"

    out = re.sub(
        rf"(?P<lead>{_ID_PRECEDE_REFS})\s*(?P<sid>{id_alt})(?![A-Za-z0-9_])",
        _replace_after_ref,
        out,
    )

    return " ".join(out.split())


def _promote_critical_items(items: list[Row], critical_ids: set[str], pinned: list[Row]) -> list[Row]:
    """稳定前置已引用危急来源的模型卡片，再接未引用自动补卡，最后按原序保留全部普通条目。"""
    cited_critical: list[Row] = []
    other_items: list[Row] = []
    for item in items:
        if any(sid in critical_ids for sid in item.get("source_ids", ())):
            cited_critical.append(item)
        else:
            other_items.append(item)
    return cited_critical + pinned + other_items


def verify_ai_briefing(
    raw_obj: Mapping[str, Any],
    catalog: Mapping[str, SourceCatalogEntry],
) -> tuple[dict[str, list[Row]], dict[str, int]]:
    """程序硬边界验真：强校验 source_id 溯源、纯医嘱状态降级、危急值强置顶及 POMR 兼容投影。"""
    valid_ids = set(catalog.keys())
    stats = {
        "kept_items": 0,
        "dropped_invalid_source": 0,
        "dropped_safety_limit": 0,
        "order_status_downgraded": 0,
        "pinned_critical_count": 0,
    }
    verified: dict[str, list[Row]] = {section: [] for section in _SECTIONS}

    for section in _SECTIONS:
        raw_items = raw_obj.get(section)
        if not isinstance(raw_items, list):
            continue
        kept: list[Row] = []
        section_safety_dropped = 0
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
                title = _sanitize_internal_refs(_clean_text(item.get("title"), max_len=60), catalog)
                current = _sanitize_internal_refs(_clean_text(item.get("current_situation"), max_len=140), catalog)
                change_summary = _sanitize_internal_refs(_clean_text(item.get("change_summary"), max_len=100), catalog)
                bedside_check = _sanitize_internal_refs(_clean_text(item.get("bedside_check"), max_len=120), catalog)
                quote = _clean_text(item.get("evidence_quote"), max_len=80)
                status = _clean_text(item.get("status"), max_len=12)
                if status not in _VALID_PROBLEM_STATUSES:
                    status = "待核实"
                check_type = _clean_text(item.get("check_type"), max_len=8)
                if check_type not in _VALID_CHECK_TYPES:
                    check_type = "核对"
                if title and (current or bedside_check):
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
                summary = _sanitize_internal_refs(_clean_text(item.get("summary")), catalog)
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
                    built = {"summary": summary, "trend": trend, "source_ids": good_sids, "sources": sources}
            elif section == "plan_followup":
                plan = _sanitize_internal_refs(_clean_text(item.get("plan")), catalog)
                detail = _sanitize_internal_refs(_clean_text(item.get("detail")), catalog)
                raw_status = _clean_text(item.get("status"), max_len=24)
                status_valid = raw_status in _VALID_PLAN_STATUSES
                status = raw_status if status_valid else "未见落实记录"
                # 若引用的检查/检验医嘱已有在窗正式报告回报，自动挂接报告来源并避免误降级为“仅见开立医嘱”。
                matched_reports = [
                    catalog[sid].matched_report_id
                    for sid in good_sids
                    if catalog[sid].matched_report_id and catalog[sid].matched_report_id in valid_ids
                ]
                for rep_sid in matched_reports:
                    if rep_sid not in good_sids:
                        good_sids.append(rep_sid)
                if matched_reports:
                    sources = _resolve_sources(good_sids, catalog)
                    if status == _ORDER_ONLY_PLAN_STATUS:
                        status = "已见落实线索"
                categories = {catalog[sid].category for sid in good_sids}
                # 硬边界：仅凭医嘱（或计划+医嘱）没有任何病程/检验/检查/危急佐证，绝不允许标成“已见落实线索”；
                # 但若模型已保守标为“未见落实记录”或“部分进展”（如前置条件已开而目标药未开），不得错误覆盖为“仅见开立医嘱”。
                if "order" in categories and not (categories & _EXECUTION_PROOF_CATEGORIES):
                    if status == "已见落实线索" or not status_valid:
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
                issue = _sanitize_internal_refs(_clean_text(item.get("issue")), catalog)
                if issue:
                    built = {"issue": issue, "source_ids": good_sids, "sources": sources}
            elif section == "round_focus":
                title = _sanitize_internal_refs(_clean_text(item.get("title"), max_len=80), catalog)
                reason = _sanitize_internal_refs(_clean_text(item.get("reason")), catalog)
                if title:
                    built = {
                        "title": title,
                        "reason": reason,
                        "source_ids": good_sids,
                        "sources": sources,
                        "pinned_critical": False,
                    }
            elif section == "bedside_questions":
                question = _sanitize_internal_refs(_clean_text(item.get("question")), catalog)
                target = _sanitize_internal_refs(_clean_text(item.get("target"), max_len=100), catalog)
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
            if len(kept) >= _SECTION_SAFETY_LIMIT:
                stats["dropped_safety_limit"] += 1
                section_safety_dropped += 1
                continue
            kept.append(built)
            stats["kept_items"] += 1
        if section_safety_dropped:
            logger.warning(
                "AI 查房要点板块 %s 有效条目超出安全上限 %d，已截断 %d 条",
                section,
                _SECTION_SAFETY_LIMIT,
                section_safety_dropped,
            )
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
                for p in verified["clinical_problems"]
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
            ]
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

    # 硬边界：窗口内危急事件（category == "critical"）在 round_focus / clinical_problems 中稳定前置；
    # 已引用危急来源的模型卡片原样复用并前移，未引用的危急事件由程序自动补卡置顶，且均不挤掉合法普通条目。
    critical_entries = [entry for entry in catalog.values() if entry.category == "critical"]
    if critical_entries:
        critical_ids = {entry.source_id for entry in critical_entries}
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
            stats["kept_items"] += len(pinned_focus)
        verified["round_focus"] = _promote_critical_items(verified["round_focus"], critical_ids, pinned_focus)
        verified["clinical_problems"] = _promote_critical_items(
            verified["clinical_problems"], critical_ids, pinned_problems
        )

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
    return {**{section: [] for section in _SECTIONS}, "citations": [], "lab_trends": []}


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
    if not any(verified.get(sec) for sec in _SECTIONS):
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
        schema_version=f"{AI_BRIEFING_SCHEMA_VERSION}|{AI_BRIEFING_PROMPT_VERSION}|{AI_BRIEFING_CACHE_VERSION}|{resolved_mode}",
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
