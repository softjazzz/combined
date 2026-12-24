"""死亡病历族兜底语义核验模块（普通存活出院记录语义确认）。

遵循「结构化快路径（0 调用）+ 兜底 LLM 语义 + Python 守硬边界」：
1. 仅当出院记录通过全部确定性校验，但正文中提及“死亡/病故/去世”字样导致快路径无法排除风险告知或评分描述时，
   才触发单次受控模型调用；
2. 全部输入经 redact_luxian_0609_patient_privacy 脱敏；
3. 严格 JSON Schema + 多格式响应兼容（choices[0]["message"]["content"] / content / text / output_text / response）；
4. Python 守硬边界（显式死亡转归先拦截、原文逐字 quote 命中、不可用/异常/不确定一律 fail-closed）。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import re
from time import perf_counter
from typing import Any, Iterator, Mapping
import unicodedata

from ..llm_prompt_privacy import redact_luxian_0609_patient_privacy
from ..structured_output import (
    structured_output_kwargs,
    supports_strict_json_schema,
    unwrap_complete_json_fence,
)
from .shared import _clean


MAX_TEXT_CHARS = 8000
CHUNK_OVERLAP_CHARS = 300
MAX_CHUNKS = 8
MAX_COMPLETION_TOKENS = 512
MIN_QUOTE_NORM_LEN = 2

_EXPLICIT_DEATH_OUTCOMES = frozenset(
    {"死亡", "死亡出院", "已故", "去世", "病故", "death", "deceased"}
)
_ALIVE_CONFIRMED_STATUSES = frozenset(
    {
        "alive_discharge",
        "improved_discharge",
        "cured_discharge",
        "self_discharge_alive",
        "transfer_alive",
        "death_risk_only_alive",
        "history_or_family_death_only",
    }
)
_NON_ALIVE_STATUSES = frozenset(
    {
        "actual_death",
        "death_or_terminal",
        "conflicting_outcome",
        "unknown",
    }
)
_ALL_MODEL_STATUSES = _ALIVE_CONFIRMED_STATUSES | _NON_ALIVE_STATUSES
_HARD_DEATH_QUOTE_RE = re.compile(
    r"(?:经?抢救无效[^。！？；;\n]{0,8}(?:死亡|临床死亡|病故)|"
    r"宣告(?:临床)?死亡|宣布(?:临床)?死亡|临床死亡|尸体料理|死亡出院|"
    r"濒死|濒临死亡|临终|放弃抢救)"
)
_NUMERIC_CODE_ONLY_QUOTE_RE = re.compile(
    r"^(?:(?:出院情况|病情转归|出院方式|转归|出院状态)\s*[:：]\s*)?\d+$"
)
_ORDER_ONLY_MARKERS = (
    "出院医嘱",
    "出院带药",
    "出院用药",
    "门诊随访",
    "随访",
    "定期复查",
    "复查",
    "不适随诊",
    "注意休息",
    "清淡饮食",
    "康复训练",
    "建议",
)
# 仅认可明确的临床存活结局状态表述（严禁单字“可”匹配“可门诊随访”，也不把裸“要求/拟/计划出院”当已存活结局）。
_CLINICAL_OUTCOME_SIGNAL_RE = re.compile(
    r"(?:好转|治愈|痊愈|缓解|平稳|稳定|良好|存活|神清|神志清|神志清楚|意识清|意识清楚|"
    r"生命体征平稳|生命体征稳定|生命体征尚平稳|生命体征尚可|生命体征正常|呼吸平稳|"
    r"一般情况可|一般情况尚可|一般情况良好|一般情况平稳|精神可|饮食可|睡眠可|二便可|"
    r"无明显不适|症状消失|症状减轻|体温正常|病情稳定|病情平稳|病情尚平稳|病情尚稳定|"
    r"(?<!要求)(?<!申请)(?<!拟)(?<!计划)(?<!准备)(?:办理出院|准予出院|已出院|已离院|已转院|自行离院|签字离院|自动离院|步行出院|康复出院))"
)
_NON_COMPLETED_REQUEST_OR_PLAN_RE = re.compile(
    r"(?:(?:患方|家属|患者|病人)?(?:要求|申请|提出|希望)(?:自动出院|签字出院|非医嘱离院|转院|转上级医院|转外院|出院)"
    r"|(?:拟|计划|准备|预计|打算)(?:明日|今日|近期|择期)?(?:办理)?(?:出院|离院|转院)(?:手续)?"
    r"|(?:已|予以)?(?:告知|交代|交待)[^。！？；;\n]{0,12}死亡风险)"
)
_OUTCOME_BASIS_VALUES = frozenset(
    {
        "completed_alive_discharge",
        "order_or_followup_only",
        "request_or_plan_only",
        "risk_disclosure_only",
        "unknown_or_conflict",
    }
)
_DEATH_METRICS_SINK: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "lx0609_death_fallback_metrics_sink", default=None
)


@dataclass(frozen=True)
class DeathFallbackSemanticOutcome:
    verified: bool
    status: str  # 9 分类 + 兼容 "alive_discharge" / "death_or_terminal" / "unresolved"
    evidence_quote: str = ""
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    retry_triggered: bool = False
    evidence_verified: bool = False


@contextmanager
def collect_death_fallback_metrics() -> Iterator[list[dict[str, Any]]]:
    """在回归评测中收集脱敏死亡语义核验指标（零原文、零患者身份）。"""
    sink: list[dict[str, Any]] = []
    token = _DEATH_METRICS_SINK.set(sink)
    try:
        yield sink
    finally:
        _DEATH_METRICS_SINK.reset(token)


def _record_death_metric(outcome: DeathFallbackSemanticOutcome) -> None:
    sink = _DEATH_METRICS_SINK.get()
    if sink is None:
        return
    sink.append(
        {
            "verified": outcome.verified,
            "status": outcome.status,
            "llm_call_count": outcome.llm_call_count,
            "prompt_tokens": outcome.prompt_tokens,
            "completion_tokens": outcome.completion_tokens,
            "total_tokens": outcome.total_tokens,
            "api_time": round(outcome.api_time, 4),
            "retry_triggered": outcome.retry_triggered,
            "evidence_verified": outcome.evidence_verified,
        }
    )


def _normalize_for_match(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("－", "-")


def _extract_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, Mapping):
        for key in ("content", "text", "output_text", "response"):
            val = response.get(key)
            if isinstance(val, str):
                return val
        choices = response.get("choices")
        if isinstance(choices, (list, tuple)) and choices and isinstance(choices[0], Mapping):
            message = choices[0].get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                return message["content"]
    return ""


def _extract_usage(response: Any, elapsed: float) -> tuple[int, int, int, float]:
    usage = response.get("usage") if isinstance(response, Mapping) else None
    if not isinstance(usage, Mapping):
        usage = {}
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    api_time = (
        float(response.get("_api_time") or response.get("api_time") or elapsed)
        if isinstance(response, Mapping)
        else elapsed
    )
    return prompt, completion, total, api_time


def _quote_grounded(quote: Any, raw_text: str) -> bool:
    if not isinstance(quote, str):
        return False
    norm_quote = _normalize_for_match(quote)
    if len(norm_quote) < MIN_QUOTE_NORM_LEN:
        return False
    return norm_quote in _normalize_for_match(raw_text)


def _quote_is_order_or_followup_only(quote: str) -> bool:
    """严禁仅凭出院带药、随访、复查或康复建议判定患者存活。"""
    cleaned = _clean(quote)
    if not cleaned:
        return True
    has_order_marker = any(marker in cleaned for marker in _ORDER_ONLY_MARKERS)
    if has_order_marker and not _CLINICAL_OUTCOME_SIGNAL_RE.search(cleaned):
        return True
    return False


def _quote_is_request_plan_or_risk_only(quote: str) -> bool:
    """严禁仅凭出院/转院请求、将来计划或死亡风险告知判定已实际存活离院。"""
    cleaned = _clean(quote)
    if not cleaned:
        return True
    if _NON_COMPLETED_REQUEST_OR_PLAN_RE.search(cleaned):
        # 先剥离所有请求/计划/风险告知子句，避免“拟明日办理出院手续”中的“办理出院”绕过拦截。
        remaining = _NON_COMPLETED_REQUEST_OR_PLAN_RE.sub("", cleaned)
        if not _CLINICAL_OUTCOME_SIGNAL_RE.search(remaining):
            return True
    return False


def _discharge_summary_text(row: Mapping[str, Any]) -> str:
    fields = (
        ("document_title", "文书标题"),
        ("condition_transform", "病情转归"),
        ("discharge_condition", "出院情况"),
        ("discharge_sympton_condition", "出院症状体征"),
        ("discharge_order", "出院医嘱"),
        ("record_content", "出院记录正文"),
    )
    parts: list[str] = []
    record_content_norm = _normalize_for_match(_clean(row.get("record_content")))
    for key, label in fields:
        value = _clean(row.get(key))
        if value:
            parts.append(f"{label}：{value}")
    treatment = _clean(row.get("treatment_course"))
    if treatment and _normalize_for_match(treatment) not in record_content_norm:
        parts.append(f"诊疗经过：{treatment}")
    return "\n".join(parts)


async def _call_json_llm(
    llm_client: Any,
    prompt: str,
    response_format: Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, int, int, int, int, float, bool]:
    """返回 (parsed_json, calls, pt, ct, tt, api_t, format_retryable)。"""
    if llm_client is None or not callable(getattr(llm_client, "generate", None)):
        return None, 0, 0, 0, 0, 0.0, False
    started = perf_counter()
    try:
        options = structured_output_kwargs(llm_client)
        if supports_strict_json_schema(llm_client):
            options["response_format"] = response_format
        response = await llm_client.generate(
            prompt,
            max_completion_tokens=MAX_COMPLETION_TOKENS,
            allow_length_retry=False,
            **options,
        )
    except Exception as error:  # noqa: BLE001
        from ...llm_token_budget import is_budget_error
        from ..llm_prompt_privacy import is_luxian_0609_privacy_block

        if is_luxian_0609_privacy_block(error):
            return {"__privacy_guard_blocked__": True}, 0, 0, 0, 0, 0.0, False
        if is_budget_error(error):
            raise
        return None, 1, 0, 0, 0, perf_counter() - started, False
    elapsed = perf_counter() - started
    pt, ct, tt, api_t = _extract_usage(response, elapsed)
    raw = _extract_text(response).strip()
    if not raw:
        return None, 1, pt, ct, tt, api_t, True
    try:
        parsed = json.loads(unwrap_complete_json_fence(raw))
    except (TypeError, ValueError):
        return None, 1, pt, ct, tt, api_t, True
    if not isinstance(parsed, Mapping):
        return None, 1, pt, ct, tt, api_t, True
    return parsed, 1, pt, ct, tt, api_t, False


def _split_redacted_text_into_chunks(
    text: str,
    *,
    max_chars: int = MAX_TEXT_CHARS,
    overlap_chars: int = CHUNK_OVERLAP_CHARS,
    max_chunks: int = MAX_CHUNKS,
) -> tuple[str, ...] | None:
    """将脱敏全文受控切分为 100% 字符覆盖的重叠分段；超过最大段数时返回 None（fail-closed）。"""
    total = len(text)
    if total <= max_chars:
        return (text,)
    safe_overlap = max(0, min(overlap_chars, max_chars // 4))
    chunks: list[str] = []
    start = 0
    while start < total:
        raw_end = min(start + max_chars, total)
        end = raw_end
        if raw_end < total:
            # 优先在窗口末端 600 字符内的自然句/段界切分，避免截断关键转归句。
            search_floor = max(start + safe_overlap + 1, raw_end - 600)
            best_boundary = -1
            for sep in ("\n", "。", "；", ";", "！", "？"):
                idx = text.rfind(sep, search_floor, raw_end)
                if idx > best_boundary:
                    best_boundary = idx
            if best_boundary >= search_floor:
                end = best_boundary + 1
        chunks.append(text[start:end])
        if len(chunks) > max_chunks:
            return None
        if end >= total:
            break
        start = max(start + 1, end - safe_overlap)
    return tuple(chunks)


def _build_alive_discharge_prompt(
    chunk_text: str,
    *,
    chunk_index: int = 1,
    total_chunks: int = 1,
) -> str:
    segment_note = ""
    if total_chunks > 1:
        segment_note = (
            f"【分段提示】当前为完整《出院记录》受控全量分段中的第 {chunk_index}/{total_chunks} 段（含重叠区，不截断正文）：\n"
            "- 若本段尚未记载本次住院的最终出院转归（例如仅包含病史或中间诊疗经过），请返回 unknown；\n"
            "- 若本段出现实际死亡、濒死放弃抢救或前后矛盾转归，必须如实返回 actual_death / conflicting_outcome；\n"
            "- 仅在本段明确记载患者本次住院已实际存活离院时，才返回 1–6 类状态与本段原文连续片段。\n"
        )
    return (
        "你是医院病历质控语义核对助手。下方是一份《出院记录》的脱敏内容，系统未检出死亡记录。\n"
        f"{segment_note}"
        "请通读全文，严格区分患者本次住院的实际出院转归，从以下 9 类状态中选择最准确的一项：\n"
        "【明确非死亡存活出院类（必须有对应本次住院的明确正向存活出院事实，严禁仅凭出院带药/随访医嘱、裸“今日出院”、病案首页或猜测数字码表推定）】\n"
        "1. improved_discharge：明确好转出院（病情好转/症状缓解/生命体征平稳准予出院等）。\n"
        "2. cured_discharge：明确治愈/临床治愈/痊愈出院。\n"
        "3. self_discharge_alive：自动出院/签字出院/非医嘱离院，且文书明确记载离院时患者存活（如神志清、生命体征尚可/平稳、自行离院或继续院外治疗）；"
        "若属濒死、放弃抢救临终离院或无法确认离院时是否存活，一律不得选此项而须选 unknown。\n"
        "4. transfer_alive：转院（医嘱转院/转上级医院/转外院继续治疗），且文书明确记载转出时患者存活（病情稳定/好转/神志清/生命体征平稳等）。\n"
        "5. death_risk_only_alive：文中虽提及“死亡风险高/随时有死亡可能/APACHEⅡ死亡风险系数”等风险评估或告知，"
        "但本次住院实际明确存活出院（好转/治愈/存活自动出院/存活转院）。\n"
        "6. history_or_family_death_only：文中虽提及既往死亡事件描述或家属死亡史（如父亲病故、既往心搏骤停/心肺复苏史）或空模板标签（如空白“死亡时间：”），"
        "但患者本人本次住院明确存活出院。\n"
        "【非存活/不可排除死亡类（严禁判为存活出院）】\n"
        "7. actual_death：本次住院实际发生死亡（如抢救无效死亡、宣告临床死亡、尸体料理、死亡出院等）。\n"
        "8. conflicting_outcome：文书内结构化字段与正文或不同段落对生死/转归存在相互矛盾的记载。\n"
        "9. unknown：无法确认本次住院实际存活出院结局，包括但不限于：\n"
        "   - 否定或未改善表述且缺少明确存活离院状态（如“尚未明显好转”“症状未缓解、生命体征不平稳”“濒死状态”）；\n"
        "   - 仅写出院带药、门诊随访、定期复查、出院医嘱或“建议康复训练”而未说明实际存活出院状态；\n"
        "   - 仅提出出院或转院请求（如“患方要求自动出院”“家属要求转院”），未明确记载已实际存活完成离院/转院；\n"
        "   - 仅提出将来计划、拟出院或条件/假设/待定表述（如“拟办理出院手续”“计划明日出院”“若病情好转可出院”）；\n"
        "   - 仅告知死亡风险（如“已告知死亡风险”），无实际存活离院结局证据；\n"
        "   - 放弃治疗或病情恶化且结局不明；\n"
        "   - 仅写“今日出院”“办理出院”等空泛表述、单纯数字码（如“1”“2”）或“转归未知/不详”。\n"
        "要求：\n"
        "- outcome_basis 必须准确标明引文的性质：仅当引文直接证明本次住院已实际完成存活出院/存活转院的临床状态时填 \"completed_alive_discharge\"；"
        "若仅含医嘱/带药/随访/复查填 \"order_or_followup_only\"；若仅含请求或计划填 \"request_or_plan_only\"；"
        "若仅含死亡风险告知填 \"risk_disclosure_only\"；其余填 \"unknown_or_conflict\"。\n"
        "- 若返回上述 1–6 类存活出院状态，evidence_quote 必须是从下方文书内容中原样连续截取的、直接证明本次已实际存活出院的临床情况/转归原文片段"
        "（不得仅截取“出院医嘱/出院带药/门诊随访/要求出院/拟出院/告知死亡风险”或数字码）；否则 evidence_quote 填相关原文片段或空字符串。\n\n"
        f"文书内容：\n{chunk_text}\n\n"
        '请只返回严格 JSON：{"status": "improved_discharge|cured_discharge|self_discharge_alive|transfer_alive|death_risk_only_alive|history_or_family_death_only|actual_death|conflicting_outcome|unknown", "outcome_basis": "completed_alive_discharge|order_or_followup_only|request_or_plan_only|risk_disclosure_only|unknown_or_conflict", "evidence_quote": "原文连续片段或空"}'
    )


async def verify_ordinary_alive_discharge_semantics(
    *,
    discharge_row: Mapping[str, Any],
    llm_client: Any,
) -> DeathFallbackSemanticOutcome:
    """兜底语义核验：判断出院记录是否明确证实本次住院的常规存活出院结局。

    硬边界：
    - 若结构化字段已明确为死亡转归，直接拒绝（0 调用）；
    - 超长出院记录采用受控全量重叠分段（100% 字符覆盖，禁止静默截断；超最大段数 fail-closed）；
    - 全部分段均须核验完毕：任一段出现真实死亡/矛盾/解析异常/编造引文立即 fail-closed（verified=False）；
    - 仅当无任何死亡/矛盾且至少一段返回存活出院、outcome_basis 合法且 evidence_quote 原样连续命中该段与原文时返回 verified=True；
    - 真实死亡、濒死自动出院、仅出院带药/门诊随访、拟明日出院、矛盾结局、数字码表及模型异常均严格 fail-closed（verified=False）。
    """
    if not isinstance(discharge_row, Mapping):
        return DeathFallbackSemanticOutcome(False, "unresolved")

    for field in ("condition_transform", "discharge_condition"):
        if _clean(discharge_row.get(field)).casefold() in _EXPLICIT_DEATH_OUTCOMES:
            return DeathFallbackSemanticOutcome(False, "death_or_terminal")

    raw_text = _discharge_summary_text(discharge_row)
    if not raw_text:
        return DeathFallbackSemanticOutcome(False, "unresolved")

    if llm_client is None or not callable(getattr(llm_client, "generate", None)):
        return DeathFallbackSemanticOutcome(False, "unresolved")

    redacted_text = redact_luxian_0609_patient_privacy(raw_text)
    chunks = _split_redacted_text_into_chunks(redacted_text)
    if chunks is None:
        outcome = DeathFallbackSemanticOutcome(
            False,
            "unresolved",
            evidence_verified=False,
        )
        _record_death_metric(outcome)
        return outcome

    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_ordinary_alive_discharge_check_v3",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["status", "outcome_basis", "evidence_quote"],
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": sorted(_ALL_MODEL_STATUSES),
                    },
                    "outcome_basis": {
                        "type": "string",
                        "enum": sorted(_OUTCOME_BASIS_VALUES),
                    },
                    "evidence_quote": {"type": "string"},
                },
            },
        },
    }

    total_calls = 0
    total_pt = 0
    total_ct = 0
    total_tt = 0
    total_api_t = 0.0
    retry_triggered = False
    verified_alive: tuple[str, str] | None = None
    saw_rejected_alive = False
    total_chunks = len(chunks)

    for idx, chunk_text in enumerate(chunks, start=1):
        prompt = _build_alive_discharge_prompt(
            chunk_text,
            chunk_index=idx,
            total_chunks=total_chunks,
        )
        parsed, calls, pt, ct, tt, api_t, _ = await _call_json_llm(
            llm_client, prompt, response_format
        )
        total_calls += calls
        total_pt += pt
        total_ct += ct
        total_tt += tt
        total_api_t += api_t

        if isinstance(parsed, Mapping) and parsed.get("__privacy_guard_blocked__"):
            outcome = DeathFallbackSemanticOutcome(
                False,
                "privacy_guard_blocked",
                llm_call_count=total_calls,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                total_tokens=total_tt,
                api_time=total_api_t,
                retry_triggered=retry_triggered,
                evidence_verified=False,
            )
            _record_death_metric(outcome)
            return outcome

        if parsed is None:
            outcome = DeathFallbackSemanticOutcome(
                False,
                "unresolved",
                llm_call_count=total_calls,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                total_tokens=total_tt,
                api_time=total_api_t,
                retry_triggered=retry_triggered,
                evidence_verified=False,
            )
            _record_death_metric(outcome)
            return outcome

        status = parsed.get("status")
        quote = parsed.get("evidence_quote")
        if status not in _ALL_MODEL_STATUSES:
            outcome = DeathFallbackSemanticOutcome(
                False,
                "unresolved",
                llm_call_count=total_calls,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                total_tokens=total_tt,
                api_time=total_api_t,
                retry_triggered=retry_triggered,
                evidence_verified=False,
            )
            _record_death_metric(outcome)
            return outcome

        if status in {"actual_death", "death_or_terminal", "conflicting_outcome"}:
            outcome = DeathFallbackSemanticOutcome(
                False,
                str(status),
                evidence_quote=str(quote).strip() if isinstance(quote, str) else "",
                llm_call_count=total_calls,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                total_tokens=total_tt,
                api_time=total_api_t,
                retry_triggered=retry_triggered,
                evidence_verified=False,
            )
            _record_death_metric(outcome)
            return outcome

        if status == "unknown":
            continue

        # 存活候选分支：严格执行 Python 硬边界核验。
        quote_str = str(quote) if isinstance(quote, str) else ""
        if (
            not _quote_grounded(quote, raw_text)
            or not _quote_grounded(quote, chunk_text)
            or _HARD_DEATH_QUOTE_RE.search(quote_str) is not None
            or _NUMERIC_CODE_ONLY_QUOTE_RE.fullmatch(_clean(quote_str)) is not None
        ):
            outcome = DeathFallbackSemanticOutcome(
                False,
                "unresolved",
                llm_call_count=total_calls,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                total_tokens=total_tt,
                api_time=total_api_t,
                retry_triggered=retry_triggered,
                evidence_verified=False,
            )
            _record_death_metric(outcome)
            return outcome

        outcome_basis = parsed.get("outcome_basis")
        if (
            (outcome_basis is not None and outcome_basis != "completed_alive_discharge")
            or _quote_is_order_or_followup_only(quote_str)
            or _quote_is_request_plan_or_risk_only(quote_str)
        ):
            saw_rejected_alive = True
            if total_chunks == 1:
                outcome = DeathFallbackSemanticOutcome(
                    False,
                    "unresolved",
                    llm_call_count=total_calls,
                    prompt_tokens=total_pt,
                    completion_tokens=total_ct,
                    total_tokens=total_tt,
                    api_time=total_api_t,
                    retry_triggered=retry_triggered,
                    evidence_verified=False,
                )
                _record_death_metric(outcome)
                return outcome
            continue

        if verified_alive is None:
            verified_alive = (str(status), quote_str.strip())

    if verified_alive is not None:
        outcome = DeathFallbackSemanticOutcome(
            True,
            verified_alive[0],
            evidence_quote=verified_alive[1],
            llm_call_count=total_calls,
            prompt_tokens=total_pt,
            completion_tokens=total_ct,
            total_tokens=total_tt,
            api_time=total_api_t,
            retry_triggered=retry_triggered,
            evidence_verified=True,
        )
        _record_death_metric(outcome)
        return outcome

    outcome = DeathFallbackSemanticOutcome(
        False,
        "unresolved" if saw_rejected_alive else "unknown",
        llm_call_count=total_calls,
        prompt_tokens=total_pt,
        completion_tokens=total_ct,
        total_tokens=total_tt,
        api_time=total_api_t,
        retry_triggered=retry_triggered,
        evidence_verified=False,
    )
    _record_death_metric(outcome)
    return outcome


__all__ = [
    "DeathFallbackSemanticOutcome",
    "collect_death_fallback_metrics",
    "verify_ordinary_alive_discharge_semantics",
]
