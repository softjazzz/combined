"""00717/00718：住院超过48小时血尿常规结果及可核验门诊转抄。

快路径（短住院、结构化住院血/尿常规完整组合、无转抄候选文书）零模型调用；
仅当住院明细表未见完整结果且有效病程提及血/尿常规时，由 LLM 抽取门诊转抄语义，
Python 仅守硬边界：文书有效/未作废/非待审、文书时刻在评价窗口内、
检验日期真实出现在原文且不晚于入院日、引文逐字命中原文、且去日期后含具体结果值。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import re
from typing import Any, Mapping, Sequence
import unicodedata

from app.services.material_review import material_review_active
from .basic_timeliness_facts import (
    AdmissionAnchorState,
    extract_admission_anchor,
    parse_authoritative_datetime,
)
from .exam_report_identity import FINAL_REPORT_STATES, is_formal_audited_report_status
from .llm_prompt_privacy import redact_luxian_0609_patient_privacy
from .positive_evidence_admission import usable_documents
from .source_evidence_reader import (
    ROUTINE_LAB_ITEM_SOURCE_KEY,
    authoritative_document_time_value,
)

ROUTINE_RULES = {"LX0609-06-03-05": "blood", "LX0609-06-03-06": "urine"}
ITEM_SOURCE = ROUTINE_LAB_ITEM_SOURCE_KEY
COURSE_SOURCES = (
    "admission_record",
    "first_course_record",
    "daily_course_record",
    "senior_course_record",
)
SOURCE_KEYS = (
    "labtest_master",
    "labtest_item_report",
    ITEM_SOURCE,
    "inpat_registration",
    *COURSE_SOURCES,
    "evaluation_context.horizon",
)
# 已在 source_registry.py 中为 LX0609-06-03-05/06 显式声明，确保单规则与批量执行一致；
# 读取时仍按可选来源容错，避免合成单测省略非药医嘱表时破坏既有空源判定。
OPTIONAL_ORDER_SOURCES = (
    "inpat_nondrug_order",
    "inpat_nondrug_order.exam_lab_order",
)
BLOOD_ITEMS = dict(
    zip(
        (f"AA{x:03}" for x in range(1, 25)),
        (
            "白细胞计数",
            "中性粒细胞百分数",
            "淋巴细胞百分数",
            "单核细胞百分数",
            "嗜酸性粒细胞百分数",
            "嗜碱性粒细胞百分数",
            "中性粒细胞绝对数",
            "淋巴细胞绝对数",
            "单核细胞绝对数",
            "嗜酸性粒细胞绝对数",
            "嗜碱性粒细胞绝对数",
            "红细胞计数",
            "血红蛋白",
            "红细胞比容",
            "平均红细胞体积",
            "平均红细胞血红蛋白量",
            "平均红细胞血红蛋白浓度",
            "红细胞体积分布宽度SD",
            "红细胞体积分布宽度CV",
            "血小板计数",
            "平均血小板体积",
            "血小板比容",
            "血小板体积分布宽度",
            "大型血小板比率",
        ),
    )
)
URINE_ITEMS = dict(
    zip(
        (f"AA{x:03}" for x in range(81, 91)),
        (
            "白细胞",
            "酮体定性",
            "亚硝酸盐",
            "尿胆原定性",
            "尿胆红素定性",
            "尿葡萄糖",
            "尿比重",
            "隐血",
            "尿蛋白定性",
            "酸碱度",
        ),
    )
)
_PENDING = re.compile(
    r"待|未(?:完成|审核|发布)|初步|取消|撤销|作废|pending|preliminary|cancel", re.I
)
_CANCELLED_ORDER = re.compile(r"撤销|取消|作废|cancel", re.I)
_LAB_ORDER_CLASS = re.compile(r"检验|\blab(?:oratory)?\b", re.I)
_LAB_ORDER_NAME = re.compile(
    r"血常规|尿常规|尿液分析|尿沉渣|大便常规|粪常规|"
    r"(?:细菌|真菌|血|痰|尿|分泌物|大便|腹水|胸水|灌洗液|结核菌)?培养|药敏|"
    r"血气分析|肝功|肾功|生化|电解质|凝血|降钙素原|C反应蛋白|CRP",
    re.I,
)
_NUMBER = re.compile(r"^[<>≤≥]?\s*[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?%?$")
_QUALITATIVE = frozenset(
    {
        "阴性",
        "阳性",
        "弱阳性",
        "阴性(-)",
        "阴性（-）",
        "阳性(+)",
        "阳性（+）",
        "-",
        "±",
        "+-",
        "+",
        "++",
        "+++",
        "++++",
    }
)
_DATE = re.compile(r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日)?(?!\d)")
_QUOTE_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_QUOTE_URINE_QUALITATIVE = re.compile(r"阴性|阳性|弱阳性|\bnormal\b|[+±]|(?<![\dA-Za-z])-(?![\dA-Za-z])", re.I)
# 解除字面“血常规/尿常规”子串硬拦截与 8 篇/1200 字静默截断：
# 扩展等价临床检验表述与主要指标信号用于广召回，超限时显式标记 truncated 防静默漏判。
_BLOOD_SIGNAL = re.compile(
    r"血常规|血细胞(?:分析|计数)|全血细胞|三大常规|血象|"
    r"(?<![A-Za-z])(?:WBC|RBC|HGB|Hb|PLT|NEUT|LYMPH)(?![A-Za-z])|"
    r"白细胞(?:计数)?|红细胞(?:计数)?|血红蛋白|血小板(?:计数)?",
    re.I,
)
_URINE_SIGNAL = re.compile(
    r"尿常规|尿液(?:分析|检查|常规)|尿沉渣|尿干化学|三大常规|"
    r"尿蛋白|尿糖|尿葡萄糖|尿比重|尿隐血|尿白细胞|尿酮体|尿胆原|尿胆红素|尿亚硝酸盐|"
    r"(?<![A-Za-z])(?:PRO|GLU|BLD|LEU|KET|NIT|SG)(?![A-Za-z])",
    re.I,
)
_MAX_EXCERPT_CHARS = 4000
_MAX_CANDIDATE_DOCS = 24


@dataclass(frozen=True)
class RoutineLabOutcome:
    status: str
    reason: str
    facts: Mapping[str, Any] | None = None
    refs: tuple[str, ...] = ()
    anchor_source: str = ""
    anchor_time: datetime | None = None
    needs_transcription_model: bool = False


@dataclass(frozen=True)
class RoutineTranscriptionCandidate:
    slot_id: str
    ref: str
    source_key: str
    doc_clock: datetime
    raw_body: str
    redacted_excerpt: str


@dataclass(frozen=True)
class RoutineTranscriptionPlan:
    rule_id: str
    panel: str
    admission_date: date
    candidates: tuple[RoutineTranscriptionCandidate, ...] = ()
    copy_issue: str = ""
    has_invalid_candidate: bool = False
    truncated: bool = False

    @property
    def needs_model(self) -> bool:
        return bool(self.candidates)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _normalize_for_match(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("－", "-")


def _item_name(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", _text(value))).lstrip("*")


def _is_active_lab_order(row: Mapping[str, Any]) -> bool:
    """识别有效检验类非药医嘱，排除已撤销/取消及纯影像/治疗/护理医嘱。"""
    if row.get("validation_material_state") in {"held", "version_review"}:
        return False
    if _CANCELLED_ORDER.search(_text(row.get("order_status"))):
        return False
    for field in ("order_type", "order_class"):
        if _LAB_ORDER_CLASS.search(unicodedata.normalize("NFKC", _text(row.get(field)))):
            return True
    return bool(_LAB_ORDER_NAME.search(unicodedata.normalize("NFKC", _text(row.get("order_name")))))


def _has_active_lab_orders(
    sources: Mapping[str, Sequence[tuple[str, Mapping[str, Any]]]],
) -> bool:
    for source_key in OPTIONAL_ORDER_SOURCES:
        for _, row in sources.get(source_key, ()):
            if isinstance(row, Mapping) and _is_active_lab_order(row):
                return True
    return False


def _gap(reason: str, *, needs_transcription_model: bool = False) -> RoutineLabOutcome:
    return RoutineLabOutcome(
        "data_gap", reason, needs_transcription_model=needs_transcription_model
    )


def _has_result(panel: str, value: Any) -> bool:
    text = unicodedata.normalize("NFKC", _text(value)).replace("－", "-")
    # 本院尿常规将尿胆原结果记作 Normal、弱阳性记作 +-；二者是结果值，
    # 不等同于病程中笼统描述“尿常规正常”，也不放宽血常规数值要求。
    return bool(
        _NUMBER.fullmatch(text)
        or (panel == "urine" and (text in _QUALITATIVE or text.lower() == "normal"))
    )


def _pending(row: Mapping[str, Any], *, transcription: bool = False) -> bool:
    if row.get("validation_material_state") in {"held", "version_review"}:
        return True
    for key in ("labtest_result_status", "report_status"):
        state = _text(row.get(key)).lower()
        if (
            state
            and state not in FINAL_REPORT_STATES
            and not is_formal_audited_report_status(row, key=key, state=state)
        ):
            return True
    state = _text(row.get("document_status")).lower()
    # 病程的 Save 表示已存文书，不能据此认定检验报告已正式发布。
    if transcription and state == "save":
        return False
    return bool(
        state
        and (
            bool(_PENDING.search(state))
            or state
            not in {
                *FINAL_REPORT_STATES,
                "有效",
                "正常",
                "已签名",
                "已提交",
                "正式",
                "active",
                "signed",
            }
        )
    )


def _extract_relevant_excerpt(body: str, panel: str) -> tuple[str, bool]:
    """提取包含目标常规或其等价检验信号的脱敏上下文片段；超限时显式返回 truncated=True，绝不静默截断。"""
    signal = _BLOOD_SIGNAL if panel == "blood" else _URINE_SIGNAL
    paragraphs = [p.strip() for p in re.split(r"[\r\n]+", body) if p.strip()]
    selected = [p for p in paragraphs if signal.search(p)]
    joined = "\n".join(selected) if selected else body
    redacted = redact_luxian_0609_patient_privacy(joined)
    if len(redacted) <= _MAX_EXCERPT_CHARS:
        return redacted, False
    match = signal.search(redacted)
    if match is None:
        return redacted[:_MAX_EXCERPT_CHARS], True
    start = max(0, match.start() - 400)
    return redacted[start : start + _MAX_EXCERPT_CHARS], True


def _doc_contains_calendar_date(body: str, expected: date) -> bool:
    normalized = unicodedata.normalize("NFKC", body)
    for match in _DATE.finditer(normalized):
        try:
            if date(*map(int, match.groups())) == expected:
                return True
        except ValueError:
            continue
    return False


def _quote_has_concrete_value(panel: str, quote: str) -> bool:
    """硬边界：剥离日历日期后，引文中必须包含实际数值（血常规）或数值/定性结果（尿常规）。"""
    normalized = unicodedata.normalize("NFKC", quote).replace("－", "-")
    without_dates = _DATE.sub(" ", normalized)
    if _QUOTE_NUMBER.search(without_dates):
        return True
    if panel == "urine" and _QUOTE_URINE_QUALITATIVE.search(without_dates):
        return True
    return False


def _collect_transcription_plan(
    *,
    rule_id: str,
    panel: str,
    sources: Mapping[str, Sequence[tuple[str, Mapping[str, Any]]]],
    start: datetime,
    lower: datetime,
) -> RoutineTranscriptionPlan:
    signal = _BLOOD_SIGNAL if panel == "blood" else _URINE_SIGNAL
    candidates: list[RoutineTranscriptionCandidate] = []
    copy_issue = ""
    has_invalid_candidate = False
    truncated = False

    for source in COURSE_SOURCES:
        source_rows = sources.get(source, ())
        for ref, row in source_rows:
            body = _text(row.get("record_content"))
            if not body or not signal.search(body):
                continue
            if row.get("validation_material_state") in {"held", "version_review"}:
                has_invalid_candidate = True
                continue
            if material_review_active():
                _, issue = usable_documents((row,))
                if issue:
                    if not copy_issue or issue == "source_truncated":
                        copy_issue = issue
                    continue
            doc_clock = parse_authoritative_datetime(authoritative_document_time_value(row))
            document_id = _text(row.get("document_id"))
            if (
                doc_clock is None
                or not start <= doc_clock <= lower
                or not document_id
                or _pending(row, transcription=material_review_active())
            ):
                has_invalid_candidate = True
                continue
            if any(
                _text(other.get("document_id")) == document_id and dict(other) != dict(row)
                for _, other in source_rows
            ):
                has_invalid_candidate = True
                continue
            if len(candidates) >= _MAX_CANDIDATE_DOCS:
                truncated = True
                continue
            excerpt, excerpt_truncated = _extract_relevant_excerpt(body, panel)
            if excerpt_truncated:
                truncated = True
            candidates.append(
                RoutineTranscriptionCandidate(
                    slot_id=f"D{len(candidates) + 1}",
                    ref=ref,
                    source_key=source,
                    doc_clock=doc_clock,
                    raw_body=body,
                    redacted_excerpt=excerpt,
                )
            )

    return RoutineTranscriptionPlan(
        rule_id=rule_id,
        panel=panel,
        admission_date=start.date(),
        candidates=tuple(candidates),
        copy_issue=copy_issue,
        has_invalid_candidate=has_invalid_candidate,
        truncated=truncated,
    )


def build_routine_transcription_plan(
    *,
    rule_id: str,
    sources: Mapping[str, Sequence[tuple[str, Mapping[str, Any]]]],
) -> RoutineTranscriptionPlan | None:
    """为执行器构造门诊转抄 LLM 候选计划；若时间锚点不可用或无有效候选文书则返回 None。"""
    panel = ROUTINE_RULES[rule_id]
    anchor = extract_admission_anchor(
        registration_rows=[r for _, r in sources.get("inpat_registration", ())],
        admission_rows=[r for _, r in sources.get("admission_record", ())],
        discharge_rows=(),
        allow_date_fallback=False,
    )
    if anchor.state is not AdmissionAnchorState.EXACT:
        return None
    horizons = sources.get("evaluation_context.horizon", ())
    if len(horizons) != 1:
        return None
    horizon = horizons[0][1]
    if horizon.get("basis") not in {"discharge_date", "evaluation_as_of"}:
        return None
    raw_end = horizon.get("horizon_datetime")
    end = parse_authoritative_datetime(raw_end)
    if _text(raw_end) and end is None:
        return None
    try:
        end_date = (
            date.fromisoformat(str(horizon.get("horizon_date")))
            if horizon.get("horizon_date")
            else None
        )
    except ValueError:
        return None
    if end is not None:
        if end_date and end.date() != end_date:
            return None
        lower = end
    elif end_date is not None:
        lower = datetime.combine(end_date, datetime.min.time())
    else:
        return None
    plan = _collect_transcription_plan(
        rule_id=rule_id,
        panel=panel,
        sources=sources,
        start=anchor.anchor_time,
        lower=lower,
    )
    return plan if plan.needs_model else None


def build_routine_transcription_prompt(plan: RoutineTranscriptionPlan) -> str:
    """构造血/尿常规门诊转抄语义抽取提示词。"""
    label = "血常规" if plan.panel == "blood" else "尿常规"
    value_req = (
        "至少一项血常规具体数值结果（如白细胞/WBC、中性粒细胞百分数/NEUT%、淋巴细胞/LYMPH%、红细胞/RBC、血红蛋白/Hb/HGB、血小板/PLT 等具体数值）"
        if plan.panel == "blood"
        else "至少一项尿常规具体数值或定性结果（如尿蛋白/PRO、尿糖/GLU、尿比重/SG、隐血/BLD、白细胞/LEU、酮体/KET、酸碱度/PH 等具体数值或阴性/阳性/+-/Normal）"
    )
    docs_payload = json.dumps(
        [
            {
                "doc_id": item.slot_id,
                "source": item.source_key,
                "doc_time": item.doc_clock.isoformat(sep=" "),
                "text": item.redacted_excerpt,
            }
            for item in plan.candidates
        ],
        ensure_ascii=False,
        indent=2,
    )
    return (
        f"你是医院病历质控语义核对助手。请核对以下病历文书，判断是否明确转抄了**本次入院前（门诊或急诊）已完成**的「{label}」（含等价医学名称如血细胞分析/血象/三大常规/尿液分析/尿沉渣/尿干化学等）具体检验结果。\n"
        f"本次入院日期：{plan.admission_date.isoformat()}\n\n"
        "判定标准（必须全部满足才可返回 status=\"found\"）：\n"
        f"1. 必须是本次入院前在门诊或急诊已完成的「{label}」检验结果（检验日期不晚于入院日期 {plan.admission_date.isoformat()}，且原文明确写出具体年-月-日）。\n"
        f"2. 必须包含{value_req}。\n"
        "3. 严格排除以下情况（应返回 status=\"not_found\"）：\n"
        "   - 仅笼统写“正常”“未见异常”“已查”而无具体项目结果值；\n"
        "   - 计划/建议/拟查/复查计划/未查/否认；\n"
        "   - 入院后、住院期间、本次住院、今日/今晨复查的新结果（即使紧跟在“门诊已查正常”后面，也不能借用住院后结果）；\n"
        "   - 属于其他检验组合或体液的结果（例如核对尿常规时，绝不能借用血常规白细胞或胸水白细胞）。\n"
        "4. 若文中提及门诊该检验但信息残缺、时间或归属确实无法判断，返回 status=\"unknown\"。\n"
        "5. 若返回 status=\"found\"：doc_id 必须为对应文书 ID；report_date 为 YYYY-MM-DD；"
        "evidence_quote 必须是从该文书 text 中原样连续截取的片段（包含检验名与具体结果值）；"
        "matched_item_count 为该条门诊转抄中明确给出具体结果的目标项目个数（整数）。\n\n"
        f"候选文书：\n{docs_payload}\n\n"
        '请只返回严格 JSON：{"status": "found|not_found|unknown", "doc_id": "D1或空", "report_date": "YYYY-MM-DD或空", "evidence_quote": "连续原文摘录或空", "matched_item_count": 0}'
    )


def routine_transcription_response_format(plan: RoutineTranscriptionPlan) -> dict[str, Any]:
    doc_ids = ["", *(item.slot_id for item in plan.candidates)]
    max_items = len(BLOOD_ITEMS if plan.panel == "blood" else URINE_ITEMS)
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_routine_lab_transcription",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["status", "doc_id", "report_date", "evidence_quote", "matched_item_count"],
                "properties": {
                    "status": {"type": "string", "enum": ["found", "not_found", "unknown"]},
                    "doc_id": {"type": "string", "enum": doc_ids},
                    "report_date": {"type": "string", "maxLength": 20},
                    "evidence_quote": {"type": "string", "maxLength": 400},
                    "matched_item_count": {"type": "integer", "minimum": 0, "maximum": max_items},
                },
            },
        },
    }


def _validate_transcription_payload(
    *,
    plan: RoutineTranscriptionPlan,
    payload: Mapping[str, Any] | None,
    required_count: int,
) -> tuple[str, RoutineTranscriptionCandidate | None, date | None, int]:
    """Python 硬边界校验 LLM 门诊转抄输出。

    返回 (state, candidate, report_date, matched_count)，其中 state ∈ {"found", "not_found", "unresolved"}。
    """
    if not isinstance(payload, Mapping):
        return "unresolved", None, None, 0
    status = payload.get("status")
    if status == "not_found":
        return "not_found", None, None, 0
    if status != "found":
        return "unresolved", None, None, 0

    doc_id = payload.get("doc_id")
    raw_date = payload.get("report_date")
    quote = payload.get("evidence_quote")
    matched_count = payload.get("matched_item_count")
    if (
        not isinstance(doc_id, str)
        or not isinstance(raw_date, str)
        or not isinstance(quote, str)
        or type(matched_count) is not int
        or not 1 <= matched_count <= required_count
    ):
        return "unresolved", None, None, 0

    candidate = next((c for c in plan.candidates if c.slot_id == doc_id), None)
    if candidate is None:
        return "unresolved", None, None, 0

    try:
        parsed_date = date.fromisoformat(raw_date.strip())
    except ValueError:
        return "unresolved", None, None, 0
    if parsed_date > plan.admission_date:
        return "unresolved", None, None, 0
    if not _doc_contains_calendar_date(candidate.raw_body, parsed_date):
        return "unresolved", None, None, 0

    norm_quote = _normalize_for_match(quote)
    if not norm_quote or norm_quote not in _normalize_for_match(candidate.raw_body):
        return "unresolved", None, None, 0
    if not _quote_has_concrete_value(plan.panel, quote):
        return "unresolved", None, None, 0

    return "found", candidate, parsed_date, matched_count


def evaluate_routine_lab_presence(
    *,
    rule_id: str,
    sources: Mapping[str, Sequence[tuple[str, Mapping[str, Any]]]],
    source_error: str = "",
    transcription_payload: Mapping[str, Any] | None = None,
    lab_coverage_complete: bool | None = None,
) -> RoutineLabOutcome:
    """快路径按真实 test_id 与结构化项目码 0 调用裁决；缺住院报告时消费经硬边界核验的门诊转抄语义结果。"""
    if source_error:
        return _gap(source_error)
    panel = ROUTINE_RULES[rule_id]
    required = BLOOD_ITEMS if panel == "blood" else URINE_ITEMS
    anchor = extract_admission_anchor(
        registration_rows=[r for _, r in sources.get("inpat_registration", ())],
        admission_rows=[r for _, r in sources.get("admission_record", ())],
        discharge_rows=(),
        allow_date_fallback=False,
    )
    if anchor.state is not AdmissionAnchorState.EXACT:
        return _gap(
            "authoritative_time_conflict"
            if anchor.state is AdmissionAnchorState.CONFLICT
            else "authoritative_time_missing"
        )
    start = anchor.anchor_time
    horizons = sources.get("evaluation_context.horizon", ())
    if len(horizons) != 1:
        return _gap(
            "authoritative_time_missing"
            if not horizons
            else "authoritative_time_conflict"
        )
    horizon = horizons[0][1]
    if horizon.get("basis") not in {"discharge_date", "evaluation_as_of"}:
        return _gap("authoritative_time_missing")
    raw_end = horizon.get("horizon_datetime")
    end = parse_authoritative_datetime(raw_end)
    if _text(raw_end) and end is None:
        return _gap("authoritative_time_missing")
    try:
        end_date = (
            date.fromisoformat(str(horizon.get("horizon_date")))
            if horizon.get("horizon_date")
            else None
        )
    except ValueError:
        return _gap("authoritative_time_missing")
    if end is not None:
        if end_date and end.date() != end_date:
            return _gap("authoritative_time_conflict")
        end_date = end.date()
        lower = upper = end
    elif end_date is not None:
        lower = datetime.combine(end_date, datetime.min.time())
        upper = lower + timedelta(days=1) - timedelta(microseconds=1)
    else:
        return _gap("authoritative_time_missing")
    if upper < start:
        return _gap("authoritative_time_conflict")
    facts = {
        "verification_kind": "routine_lab_presence_check",
        "panel": panel,
        "minimum_stay_hours": 48,
        "admission_time": start.isoformat(sep=" "),
        "evaluation_time": end.isoformat(sep=" ") if end else None,
        "evaluation_date": end_date.isoformat(),
        "evidence_kind": "none",
        "report_time": None,
        "report_date": None,
        "matched_item_count": 0,
        "required_item_count": len(required),
    }
    if upper - start <= timedelta(hours=48):
        anchor_refs = tuple(
            dict.fromkeys(
                ref
                for ref, _ in sources.get(anchor.source_key or "", ())
                if ref
            )
        )
        return RoutineLabOutcome(
            "not_applicable",
            "trigger_absent_complete",
            facts,
            refs=anchor_refs,
            anchor_source=anchor.source_key or "",
            anchor_time=start,
        )
    if lower - start <= timedelta(hours=48):
        return _gap("authoritative_time_missing")

    masters: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    items: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    unresolved = False
    for ref, row in sources.get("labtest_master", ()):
        key = _text(row.get("test_id"))
        if key:
            masters.setdefault(key, []).append((ref, row))
        else:
            unresolved = True
    for ref, row in sources.get(ITEM_SOURCE, ()):
        key = _text(row.get("test_id"))
        if key:
            items.setdefault(key, []).append((ref, row))
        else:
            unresolved = True
    candidates = []
    for key, main_rows in masters.items():
        report_rows = items.get(key, [])
        if not report_rows:
            unresolved = True
            continue
        matched = {
            _text(row.get("item_code")) for _, row in report_rows
        } & required.keys()
        if not matched:
            continue
        if len(main_rows) != 1:
            unresolved = True
            continue
        main_ref, main = main_rows[0]
        if _pending(main):
            unresolved = True
            continue
        moment = parse_authoritative_datetime(main.get("report_datetime"))
        if moment is None:
            unresolved = True
            continue
        if moment > upper:
            continue
        if moment < start or moment > lower or matched != required.keys():
            unresolved = True
            continue
        by_code = {
            code: [
                (ref, row)
                for ref, row in report_rows
                if _text(row.get("item_code")) == code
            ]
            for code in required
        }
        good = True
        for code, entries in by_code.items():
            values = set()
            for _, row in entries:
                clock = parse_authoritative_datetime(
                    row.get("report_time") or row.get("report_datetime")
                )
                if (
                    _item_name(row.get("item_name") or row.get("lab_item_name"))
                    != required[code]
                    or not _has_result(panel, row.get("result"))
                    or _pending(row)
                    or clock != moment
                ):
                    good = False
                    break
                values.add(_text(row.get("result")))
            if len(values) != 1:
                good = False
        if not good:
            unresolved = True
            continue
        refs = tuple(dict.fromkeys((main_ref, *(ref for ref, _ in report_rows))))
        if len(refs) > 128:
            unresolved = True
            continue
        candidates.append((moment, key, refs))
    if candidates:
        moment, _, refs = min(candidates, key=lambda item: (item[0], item[1]))
        return RoutineLabOutcome(
            "compliant",
            "requirement_satisfied",
            {
                **facts,
                "evidence_kind": "inpatient_report",
                "report_time": moment.isoformat(sep=" "),
                "report_date": moment.date().isoformat(),
                "matched_item_count": len(required),
            },
            refs,
        )
    if any(key not in masters for key in items):
        unresolved = True

    plan = _collect_transcription_plan(
        rule_id=rule_id,
        panel=panel,
        sources=sources,
        start=start,
        lower=lower,
    )
    if plan.needs_model:
        state, matched_doc, report_date, count = _validate_transcription_payload(
            plan=plan,
            payload=transcription_payload,
            required_count=len(required),
        )
        if state == "found" and matched_doc is not None and report_date is not None:
            return RoutineLabOutcome(
                "compliant",
                "requirement_satisfied",
                {
                    **facts,
                    "evidence_kind": "outpatient_transcription",
                    "report_date": report_date.isoformat(),
                    "matched_item_count": count,
                },
                (matched_doc.ref,),
            )
        if state == "unresolved":
            return _gap(
                plan.copy_issue or "required_field_missing",
                needs_transcription_model=transcription_payload is None,
            )

    if plan.copy_issue:
        return _gap(plan.copy_issue)
    if plan.truncated:
        return _gap("source_truncated")
    if plan.has_invalid_candidate:
        unresolved = True
    if unresolved:
        return _gap("required_field_missing")
    has_any_lab_rows = bool(
        sources.get("labtest_master")
        or sources.get(ITEM_SOURCE)
        or sources.get("labtest_item_report")
    )
    # 检验主表与明细均为空但本次住院存在有效检验医嘱（血常规/尿液分析/培养等）时，
    # 说明检验报告数据源未同步，降级资料缺口而非误判临床未查。
    if not has_any_lab_rows and _has_active_lab_orders(sources):
        return _gap("source_empty")
    if material_review_active():
        # 覆盖感知：保留空检验表保护（未证明覆盖且全院检验表为空时仍保 source_empty）；
        # 若已取得本次住院真实检验数据（或覆盖明确完整），且住院 > 48h 确无目标血/尿常规及有效门诊转抄，
        # 解除原无条件降级，正常判 non_compliant。
        if not has_any_lab_rows and lab_coverage_complete is not True:
            return _gap("source_empty")
        if lab_coverage_complete is False:
            return _gap("source_readiness_unproven")
    return RoutineLabOutcome("non_compliant", "required_document_missing", facts)


def safe_routine_lab_facts(rule_id: str, raw: Any) -> dict[str, Any] | None:
    """公开层只校验字段/类型，不重新判断完整组合或48小时。"""
    keys = {
        "verification_kind",
        "panel",
        "minimum_stay_hours",
        "admission_time",
        "evaluation_time",
        "evaluation_date",
        "evidence_kind",
        "report_time",
        "report_date",
        "matched_item_count",
        "required_item_count",
    }
    if (
        not isinstance(raw, Mapping)
        or set(raw) != keys
        or raw.get("verification_kind") != "routine_lab_presence_check"
        or raw.get("panel") != ROUTINE_RULES[rule_id]
        or type(raw.get("minimum_stay_hours")) is not int
        or raw["minimum_stay_hours"] != 48
        or raw.get("evidence_kind")
        not in {"none", "inpatient_report", "outpatient_transcription"}
    ):
        return None
    for key in ("admission_time", "evaluation_time", "report_time"):
        value = raw[key]
        if value is None and key != "admission_time":
            continue
        if type(value) is not str or parse_authoritative_datetime(value) is None:
            return None
    for key in ("evaluation_date", "report_date"):
        value = raw[key]
        if value is None and key == "report_date":
            continue
        try:
            if type(value) is not str or date.fromisoformat(value).isoformat() != value:
                return None
        except ValueError:
            return None
    if any(
        type(raw[key]) is not int or not 0 <= raw[key] <= 100
        for key in ("matched_item_count", "required_item_count")
    ):
        return None
    return dict(raw)


def routine_lab_decision(rule_id, outcome, snapshot, *, materials=None):
    """把本规则已裁决状态写入标准Decision，保留准确来源错误原因。"""
    from .decision_model import STANDARD_DIMENSIONS, RuleDecision

    applicability, evidence, direction = STANDARD_DIMENSIONS[outcome.status]
    affirmative = False
    refs = outcome.refs
    if (
        outcome.status == "not_applicable"
        and outcome.reason == "trigger_absent_complete"
        and outcome.anchor_source in {"inpat_registration", "admission_record"}
        and outcome.anchor_time is not None
        and materials is not None
    ):
        from .affirmative_applicability_evidence import (
            resolve_affirmative_short_stay_refs,
        )

        short_stay_refs = resolve_affirmative_short_stay_refs(
            snapshot=snapshot,
            materials=materials,
            anchor_source=outcome.anchor_source,
            anchor_time=outcome.anchor_time,
            threshold=timedelta(hours=48),
            inclusive=True,
            selected_anchor_refs=outcome.refs,
        )
        if short_stay_refs is not None:
            refs = short_stay_refs
            affirmative = True
        else:
            refs = ()
    elif outcome.status == "not_applicable":
        refs = ()
    refs = refs or tuple(
        observation.snapshot_ref.removeprefix("sha256:")
        for observation in snapshot.observations
        if observation.source_key in SOURCE_KEYS
    )
    return RuleDecision(
        rule_id=rule_id,
        snapshot_hash=snapshot.snapshot_hash,
        applicability=applicability,
        evidence_state=evidence,
        qc_direction=direction,
        reason_code=outcome.reason,
        fact_refs=refs,
        evaluator_version="routine-lab-presence-v1",
        confidence=None,
        affirmative_applicability=affirmative,
    )
