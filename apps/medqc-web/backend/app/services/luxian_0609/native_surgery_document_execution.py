"""LX0609 麻醉/术前文书族原生执行：强事实门控后逐规则裁剪判定。"""

from __future__ import annotations

from .evidence_material import timeline_documents as _documents
from .model_io import (
    model_usage as _usage,
    parse_is_compliant as _parse_is_compliant,
    render_rule_prompt as _prompt,
)
from .source_registry import allowed_source_keys as _typed_binding_source_keys
from ..material_review import material_review_active, source_coverage_proven
from ..llm_token_budget import budget_guarded_executor

from dataclasses import dataclass, replace
from datetime import datetime
import json
import re
from typing import Any, Mapping, Protocol, Sequence

from .anesthesia_visit_fact_extraction import (
    VisitDocument,
    extract_anesthesia_visit_facts,
    visit_document_scope_issue,
)
from .preop_discussion_rescue_verification import (
    RescueCandidateDocument,
    SurgeryRescueCandidate,
    has_rescue_candidate_signal,
    verify_surgeries_lifesaving_purpose,
)
from .surgery_document_result_mapping import _VISIT_FIELDS
from .decision_model import (
    DecisionDimensions,
    RuleDecision,
)
from .evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot, SourceCompleteness
from .evidence_snapshot_provider import (
    _explicit_emergency_rescue_state,
    classify_current_visit_surgery_order_rows,
)
from .fact_schema import Assertion, EventStatus
from .native_execution import _surgery_order_obligation, build_luxian_0609_native_result
from .native_preop_content_execution import evaluate_preop_content_rules
from .planner import PlannedRule
from .source_manifest import QueryStatus
from .source_evidence_reader import (
    authoritative_document_time_value,
    has_qualified_traditional_surgery_row,
    parse_strict_performed_time,
)
from .surgery_event_association import (
    SurgeryEvent,
    associate_preop_document_to_surgery_event,
    build_surgery_document_events,
    count_associated_performed_surgery_events,
    group_surgery_rows_by_start,
    summary_surgery_name_from_row,
    summary_planned_surgery_time_from_row,
)
from .surgery_applicability import (
    conflicting_surgery_keys,
    resolve_surgery_applicability,
    surgery_document_issue,
)
from .surgery_procedure_catalog import catalog_surgery_state


SURGERY_DOCUMENT_RULE_IDS = (
    "LX0609-04-01-01",
    "LX0609-11-02-01",
    "LX0609-11-02-02",
    "LX0609-04-04-01",
    "LX0609-04-04-02",
    "LX0609-04-04-03",
    "LX0609-04-01-02",
    "LX0609-04-01-04",
    "LX0609-04-01-05",
)
EXECUTOR_KEY = "surgery_document"
_TYPED_DECISION_RULE_IDS = frozenset(SURGERY_DOCUMENT_RULE_IDS)
_TYPED_EVALUATOR_VERSION = "surgery-document-ruledecision-known-defects-v3"
_TYPED_RULE_SOURCE_KEYS = {
    "LX0609-04-01-01": (
        "presurg_summary",
        "inpat_nondrug_order",
        "surgery_record",
    ),
    "LX0609-11-02-01": ("anesthesia_record", "consent_form"),
    "LX0609-11-02-02": ("anesthesia_record", "consent_form"),
    "LX0609-04-04-01": (
        "anesthesia_record",
        "surgery_record",
        "preane_surveil_record",
        "postane_surveil_record",
    ),
    "LX0609-04-04-02": (
        "anesthesia_record",
        "surgery_record",
        "consent_form",
        "preane_surveil_record",
        "postane_surveil_record",
    ),
    # 客户目录把038写成consent_form，但临床适用条件仍必须先有受控麻醉事实。
    "LX0609-04-04-03": ("anesthesia_record", "surgery_record", "consent_form"),
    "LX0609-04-01-02": (
        "surgery_record",
        "rescue_record",
        "presurg_discussion",
    ),
    "LX0609-04-01-04": ("presurg_summary", "surgery_record"),
    "LX0609-04-01-05": ("presurg_discussion", "surgery_record"),
}

# 技术错误原因码原样保留；其余（快照或绑定异常）归为 snapshot_mismatch。
_PASSTHROUGH_TECHNICAL_REASONS = frozenset({
    "source_query_error", "model_transport_error", "model_timeout", "model_invalid_output",
    "model_rate_limited", "model_upstream_error", "model_http_error",
    "model_configuration_error", "model_retry_stopped",
    "privacy_guard_blocked", "execution_program_error",
})
_ANESTHESIA_CONSENT_RULE_IDS = frozenset({"LX0609-11-02-01", "LX0609-11-02-02"})
_ANESTHESIA_VISIT_RULE_IDS = frozenset({"LX0609-04-04-01", "LX0609-04-04-02"})
_ANESTHESIA_RECORD_RULE_IDS = frozenset({"LX0609-04-04-03"})
_ANESTHESIA_RULE_IDS = (
    _ANESTHESIA_CONSENT_RULE_IDS
    | _ANESTHESIA_VISIT_RULE_IDS
    | _ANESTHESIA_RECORD_RULE_IDS
)

_ANESTHESIA_FACT_TYPES = frozenset(
    {
        "current_visit_anesthesia_performed",
        "current_visit_anesthesia_confirmed",
    }
)
_SURGERY_FACT_TYPES = frozenset({"current_visit_surgery_confirmed"})
_EMERGENCY_FACT_TYPES = frozenset(
    {
        "current_visit_emergency_rescue_surgery",
        "current_visit_lifesaving_emergency_surgery",
    }
)
_PRESENT_STATES = frozenset({"present", "performed", "confirmed", "available"})
_LOCAL_ANESTHESIA_VALUES = frozenset({"局麻", "局部麻醉", "表面麻醉", "浸润麻醉", "局部浸润麻醉", "局部浸润"})
_ANESTHESIA_METHOD_LABEL_PATTERN = re.compile(
    r"麻醉方式\s*[：:][ \t]*(?![^\r\n\s，,；;。：:]{1,32}[：:])([^\r\n\s，,；;。：:]{1,32})"
)
_PAREN_ANNOTATION_PATTERN = re.compile(r"[\(（][^\)）]*[\)）]")


def _is_local_anesthesia_method(method: str) -> bool:
    """Return True only when ``method`` denotes pure local anesthesia (not compound with general/IV/regional)."""
    cleaned = _clean(method)
    if not cleaned:
        return False
    if cleaned in _LOCAL_ANESTHESIA_VALUES:
        return True
    base = _PAREN_ANNOTATION_PATTERN.sub("", cleaned).strip()
    return base in _LOCAL_ANESTHESIA_VALUES


def _extract_labeled_anesthesia_methods(raw_text: Any) -> list[str]:
    """从文书正文提取显式“麻醉方式：”标签值，避免空标签跨行吞入后续栏目标题。"""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return []
    return [
        cleaned
        for raw_value in _ANESTHESIA_METHOD_LABEL_PATTERN.findall(raw_text)
        if (cleaned := _clean(raw_value))
        and not _STRUCTURED_ABSENT_VALUE_PATTERN.fullmatch(cleaned)
    ]


_ANESTHESIA_METHOD_PROSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("全身麻醉", re.compile(r"气管插管(?:静吸复合)?全(?:身)?麻(?:醉)?|全(?:身)?麻醉|静吸复合麻醉|全麻下")),
    ("椎管内麻醉", re.compile(r"腰硬联合麻醉|连续硬膜外麻醉|硬膜外麻醉|蛛网膜下腔阻滞|腰麻下|椎管内麻醉")),
    ("神经阻滞", re.compile(r"(?:超声引导下)?(?:臂丛|颈丛|股神经|坐骨神经|腰丛|肋间|椎旁)?神经阻滞(?:麻醉)?")),
    ("静脉麻醉", re.compile(r"(?:无痛)?(?:全身)?静脉麻醉|静脉复合麻醉|静脉全麻")),
    ("局部浸润麻醉", re.compile(r"局部浸润麻醉|表面麻醉|局部麻醉|局麻下")),
)
_ANESTHESIA_PROSE_NEGATION_RE = re.compile(r"(?:未行|未予|拒绝|取消|暂缓|既往|曾于外院|拟行|计划行)")


def _extract_substantive_prose_anesthesia_methods(row: Mapping[str, Any]) -> list[str]:
    """从实质完整的麻醉记录/手术经过正文中受控抽取明确麻醉方式（绝不从空壳/模板或否定/既往语境抽取）。"""
    from .positive_evidence_admission import is_template_or_non_clinical_text

    texts = [
        _clean(row.get(field))
        for field in ("record_content", "surgery_process")
        if _clean(row.get(field))
    ]
    if not texts:
        return []
    combined = "\n".join(texts)
    if is_template_or_non_clinical_text(combined):
        return []
    found: list[str] = []
    for canonical, pattern in _ANESTHESIA_METHOD_PROSE_PATTERNS:
        for match in pattern.finditer(combined):
            prefix = combined[max(0, match.start() - 12) : match.start()]
            if _ANESTHESIA_PROSE_NEGATION_RE.search(prefix):
                continue
            if canonical not in found:
                found.append(canonical)
            break
    return found


def _anesthesia_record_method_state(row: Mapping[str, Any]) -> tuple[str, str]:
    """解析单份麻醉记录单的麻醉方式状态，显式区分 missing / conflict / local / non_local。"""
    structured = [
        value
        for field in ("anesthesia_method", "method")
        if (value := _clean(row.get(field)))
        and not _STRUCTURED_ABSENT_VALUE_PATTERN.fullmatch(value)
    ]
    labeled = _extract_labeled_anesthesia_methods(row.get("record_content"))
    # H07-1：结构化与显式标签均缺失时，允许从实质完整正文受控抽取麻醉方式（绝不从空壳麻醉单抽取）
    prose = _extract_substantive_prose_anesthesia_methods(row) if not (structured or labeled) else []
    all_methods = tuple(dict.fromkeys((*structured, *labeled, *prose)))
    if not all_methods:
        return "missing", ""
    local_flags = {_is_local_anesthesia_method(m) for m in all_methods}
    if len(local_flags) > 1:
        return "conflict", ""
    state = "local" if next(iter(local_flags)) else "non_local"
    if structured:
        return state, structured[0]
    unique_candidates = tuple(dict.fromkeys((*labeled, *prose)))
    return (
        (state, unique_candidates[0])
        if len(unique_candidates) == 1
        else (state, sorted(unique_candidates)[0])
    )


def _postane_surveil_fallback_method_for_session(
    *,
    procedure_rows: Sequence[Mapping[str, Any]],
    anesthesia_rows: Sequence[Mapping[str, Any]],
    materials: Luxian0609EvidenceMaterialStore | None,
    total_sessions: int = 1,
) -> tuple[str, str]:
    """H07-1：结构化 anesthesia_method 缺失时，受控回退至同台 postane_surveil_record.anesthesia_method。

    仅补充麻醉方式元数据，绝不替代缺失或空壳的麻醉记录单；若存在多台歧义或方式冲突则 fail-closed。
    """
    if materials is None or (
        hasattr(materials, "has_source") and not materials.has_source("postane_surveil_record")
    ):
        return "missing", ""
    try:
        postane_rows = tuple(materials.rows("postane_surveil_record"))
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError):
        return "missing", ""
    if not postane_rows:
        return "missing", ""

    session_rows = (*procedure_rows, *anesthesia_rows)
    id_fields = ("surgery_id", "application_id", "anesthesia_id", "operation_id")
    session_ids = {
        (field, _clean(row.get(field)))
        for row in session_rows
        for field in id_fields
        if _clean(row.get(field))
    }
    session_dates = {
        begin.date()
        for row in session_rows
        if (begin := _anesthesia_surgery_begin_time(row)[0]) is not None
    }

    matched_postane: list[Mapping[str, Any]] = []
    for prow in postane_rows:
        if any(conflicting_surgery_keys(srow, prow) for srow in session_rows):
            continue
        p_ids = {
            (field, _clean(prow.get(field)))
            for field in id_fields
            if _clean(prow.get(field))
        }
        if session_ids and (session_ids & p_ids):
            matched_postane.append(prow)
            continue
        if total_sessions == 1 and len(postane_rows) == 1:
            p_time = _visit_datetime(
                prow.get("surgery_begin_time")
                or prow.get("anesthesia_end_time")
                or prow.get("record_time")
                or prow.get("record_datetime")
            )
            if not session_dates or p_time is None or 0 <= (p_time.date() - min(session_dates)).days <= 3:
                matched_postane.append(prow)

    if not matched_postane:
        return "missing", ""
    methods: set[str] = set()
    for prow in matched_postane:
        m = _clean(prow.get("anesthesia_method") or prow.get("method"))
        if m and not _STRUCTURED_ABSENT_VALUE_PATTERN.fullmatch(m):
            methods.add(m)
    if not methods:
        return "missing", ""
    local_flags = {_is_local_anesthesia_method(m) for m in methods}
    if len(local_flags) > 1:
        return "conflict", ""
    state = "local" if next(iter(local_flags)) else "non_local"
    return state, sorted(methods)[0]


def _anesthesia_record_method_has_conflict(row: Mapping[str, Any]) -> bool:
    """判断单份麻醉记录单内部是否存在局麻/非局麻麻醉方式冲突。"""
    return _anesthesia_record_method_state(row)[0] == "conflict"


def _surgery_record_method_state(row: Mapping[str, Any]) -> tuple[str, str]:
    """解析单份手术记录的麻醉方式状态，显式拦截结构化列与正文标签/术程起首的局麻/非局麻冲突。"""
    structured = _clean(row.get("anesthesia_method"))
    if structured and _STRUCTURED_ABSENT_VALUE_PATTERN.fullmatch(structured):
        structured = ""
    labeled = _extract_labeled_anesthesia_methods(row.get("record_content"))
    process_prefix, sep, _ = _clean(row.get("surgery_process")).partition("下")
    cleaned_prefix = process_prefix.removeprefix("在").strip()
    if (
        sep
        and cleaned_prefix
        and len(cleaned_prefix) <= 16
        and cleaned_prefix.endswith(("麻", "麻醉"))
        and not any(ch in cleaned_prefix for ch in "，,。；;：:")
    ):
        labeled.append(cleaned_prefix)
    if not structured:
        # 手术记录缺少结构化麻醉方式列时，不从正文推定局部麻醉豁免；若正文自身存在冲突则仍标为 conflict。
        if labeled and len({_is_local_anesthesia_method(m) for m in labeled}) > 1:
            return "conflict", ""
        return "missing", ""
    all_methods = (structured, *labeled)
    local_flags = {_is_local_anesthesia_method(m) for m in all_methods}
    if len(local_flags) > 1:
        return "conflict", ""
    state = "local" if next(iter(local_flags)) else "non_local"
    return state, structured

_CONSENT_SOURCES = ("anesthesia_consent", "anesthesia_consent_form", "consent_form")
_PREANE_SOURCES = ("preane_surveil_record", "preanesthesia_visit")
_POSTANE_SOURCES = ("postane_surveil_record", "postanesthesia_visit")
_MAX_ROWS_PER_SOURCE = 6
_MAX_ROW_CHARS = 1800
_MAX_CONTEXT_CHARS = 14000
_MIN_SUBSTANTIVE_CHARS = 16
_PLACEHOLDER_PATTERN = re.compile(
    r"^(?:无|暂无|空|空白|待填|未填|模板|空模板|\[\]|\{\}|-)+$",
    re.IGNORECASE,
)
_STRUCTURED_ABSENT_VALUE_PATTERN = re.compile(
    r"^(?:-|—|--|/|\\|无|暂无|空|空白|不详|未知|"
    r"待(?:填|填写|补充|完善|评估|签名|签字|记录|处理)?|"
    r"未(?:填|填写|补充|完成|评估|签名|签字|记录|进行|行)?|"
    r"尚未(?:完成|评估|签名|签字|记录|进行|填写)?)$",
    re.IGNORECASE,
)
_ANESTHESIA_CONSENT_PATTERN = re.compile(
    r"麻醉[\s\S]{0,40}(?:同意|告知|签名)|(?:同意|告知)[\s\S]{0,40}麻醉"
)
_PRESURG_PLACEHOLDER_VALUES = frozenset({"[]", "{}", "null", "none"})

_CONTROLLED_MESSAGES = {
    "compliant": ("麻醉或术前文书满足该项要求。", ""),
    "non_compliant": (
        "麻醉或术前文书未满足该项要求。",
        "请按该质控点补充或修正相关文书。",
    ),
    "not_applicable": ("当前就诊不符合该项适用条件。", ""),
    "data_gap": (
        "当前麻醉或术前文书资料不足，暂不能形成可靠结论。",
        "请补齐相关资料后重新质控。",
    ),
}


class SurgeryDocumentLLMClient(Protocol):
    async def generate(self, prompt: str) -> dict[str, Any]:
        ...


@dataclass(frozen=True)
class NativeSurgeryDocumentExecutionResult:
    results: tuple[dict[str, Any], ...]
    planned_rule_ids: tuple[str, ...]
    decisions: tuple[RuleDecision, ...] = ()
    customer_display_facts: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0


@dataclass(frozen=True)
class _SurgeryDocumentOutcome:
    rule_id: str
    status: str
    reason_code: str
    executor_type: str
    customer_display_facts: Mapping[str, Any] | None = None
    fact_refs: tuple[str, ...] = ()
    exact_fact_refs: bool = False
    affirmative_applicability: bool = False


def _typed_decision_from_outcome(
    *,
    outcome: _SurgeryDocumentOutcome,
    snapshot: Luxian0609EvidenceSnapshot,
) -> RuleDecision:
    source_keys = _typed_binding_source_keys(outcome.rule_id).intersection(
        _TYPED_RULE_SOURCE_KEYS[outcome.rule_id]
    )
    refs = outcome.fact_refs or tuple(
        observation.snapshot_ref.removeprefix("sha256:")
        for observation in snapshot.observations
        if observation.source_key in source_keys
    )
    if outcome.status in {"compliant", "non_compliant", "not_applicable"} and not refs:
        raise ValueError("typed surgery document decision requires evidence refs")

    if outcome.status == "compliant":
        dimensions = (*DecisionDimensions.SATISFIED, "requirement_satisfied")
    elif outcome.status == "non_compliant":
        dimensions = (
            *DecisionDimensions.DEFECT,
            "defect_proven"
            if outcome.reason_code == "preop_summary_blank"
            else "required_document_missing"
            if outcome.reason_code
            in {
                "preop_summary_missing",
                "anesthesia_consent_missing",
                "anesthesia_visit_missing",
                "anesthesia_record_missing",
                "preop_discussion_missing",
            }
            else "requirement_violated",
        )
    elif outcome.status == "not_applicable":
        dimensions = (
            *DecisionDimensions.NOT_APPLICABLE,
            "eligibility_not_met"
            if outcome.reason_code
            in {
                "anesthesia_visit_absent",
                "local_anesthesia_exception",
                "emergency_rescue_exception",
                "endoscopic_procedure_exception",
            }
            else "evaluation_window_not_mature"
            if outcome.reason_code == "evaluation_window_not_mature"
            else "performed_event_absent",
        )
    elif outcome.status == "data_gap":
        controlled_reason = (
            outcome.reason_code
            if (outcome.rule_id == "LX0609-04-04-02" and outcome.reason_code in {
                "semantic_extraction_unresolved", "candidate_scope_incomplete", "source_readiness_unproven",
            })
            # 029 仅医嘱触发、实施情况待确认（用户口径 2026-11-08），保留专用原因与文案。
            or (outcome.rule_id == "LX0609-04-01-01" and outcome.reason_code == "source_readiness_unproven")
            or (outcome.rule_id == "LX0609-04-01-02" and outcome.reason_code in {
                "semantic_extraction_unresolved", "candidate_scope_incomplete", "source_readiness_unproven",
                "positive_assertion_not_explicit",
            })
            or (outcome.rule_id == "LX0609-04-04-03" and outcome.reason_code == "semantic_extraction_unresolved")
            or outcome.reason_code
            in {
                "source_unavailable",
                "source_empty",
                "source_truncated",
                "required_field_missing",
                "authoritative_time_missing",
                "authoritative_time_conflict",
                "positive_assertion_not_explicit",
                "association_failed",
                "applicability_source_gap",
            }
            else None
        )
        dimensions = (
            *DecisionDimensions.MISSING,
            controlled_reason
            or (
                "source_unavailable"
                if "source" in outcome.reason_code
                else "applicability_source_gap"
            ),
        )
    elif outcome.status == "technical_error":
        dimensions = (
            *DecisionDimensions.ERROR,
            outcome.reason_code
            if outcome.reason_code in _PASSTHROUGH_TECHNICAL_REASONS
            else "snapshot_mismatch",
        )
    else:
        raise ValueError("unsupported surgery document final state")

    applicability, evidence_state, qc_direction, reason_code = dimensions
    return RuleDecision(
        rule_id=outcome.rule_id,
        snapshot_hash=snapshot.snapshot_hash,
        applicability=applicability,
        evidence_state=evidence_state,
        qc_direction=qc_direction,
        reason_code=reason_code,
        fact_refs=refs,
        evaluator_version=_TYPED_EVALUATOR_VERSION,
        affirmative_applicability=(
            (outcome.affirmative_applicability and bool(outcome.fact_refs))
            or (
                outcome.rule_id == "LX0609-04-04-03"
                and outcome.reason_code == "local_anesthesia_exception"
                and outcome.exact_fact_refs and bool(outcome.fact_refs)
            )
        ),
        confidence=None,
    )


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _timeline_facts(evidence_payload: Mapping[str, Any] | None) -> Sequence[Any] | None:
    if not isinstance(evidence_payload, Mapping):
        return None
    facts = evidence_payload.get("timeline_facts")
    return facts if isinstance(facts, list) else None


def _row_text(row: Mapping[str, Any]) -> str:
    return _clean(
        row.get("content")
        or row.get("record_content")
        or row.get("assembled_text")
        or row.get("raw_text")
        or row.get("content_preview")
        or row.get("text_preview")
    )


def _source_rows(
    documents: Mapping[str, Any], source_keys: Sequence[str]
) -> list[tuple[str, int, str]]:
    rows: list[tuple[str, int, str]] = []
    for source_key in source_keys:
        raw_rows = documents.get(source_key)
        if not isinstance(raw_rows, list):
            continue
        for index, raw_row in enumerate(raw_rows[:_MAX_ROWS_PER_SOURCE], start=1):
            if not isinstance(raw_row, Mapping):
                continue
            text = _row_text(raw_row)
            if text:
                rows.append((source_key, index, text[:_MAX_ROW_CHARS]))
    return rows


def _substantive_rows(
    documents: Mapping[str, Any], source_keys: Sequence[str]
) -> list[tuple[str, int, str]]:
    return [
        row
        for row in _source_rows(documents, source_keys)
        if len(row[2]) >= _MIN_SUBSTANTIVE_CHARS
        and not _PLACEHOLDER_PATTERN.fullmatch(row[2])
    ]


def _consent_rows(documents: Mapping[str, Any]) -> list[tuple[str, int, str]]:
    dedicated = _substantive_rows(
        documents, ("anesthesia_consent", "anesthesia_consent_form")
    )
    generic = [
        row
        for row in _substantive_rows(documents, ("consent_form",))
        if _ANESTHESIA_CONSENT_PATTERN.search(row[2])
    ]
    return [*dedicated, *generic]


def _fact_value(fact: Mapping[str, Any], key: str) -> str:
    direct = _clean(fact.get(key))
    if direct:
        return direct
    normalized = fact.get("normalized_value")
    if isinstance(normalized, Mapping):
        return _clean(normalized.get(key))
    return ""


def _matching_facts(
    facts: Sequence[Any], *, fact_types: frozenset[str], source_keys: frozenset[str]
) -> list[Mapping[str, Any]]:
    matched: list[Mapping[str, Any]] = []
    for raw_fact in facts:
        if (
            not isinstance(raw_fact, Mapping)
            or raw_fact.get("current_visit_bound") is not True
        ):
            continue
        fact_type = _clean(raw_fact.get("fact_type")).lower()
        source_key = _clean(raw_fact.get("source_key")).lower()
        state = _clean(raw_fact.get("state") or raw_fact.get("event_status")).lower()
        if (
            fact_type in fact_types
            and source_key in source_keys
            and state in _PRESENT_STATES
        ):
            matched.append(raw_fact)
    return matched


def _anesthesia_state(facts: Sequence[Any]) -> str:
    matched = _matching_facts(
        facts,
        fact_types=_ANESTHESIA_FACT_TYPES,
        source_keys=frozenset({"anesthesia_record"}),
    )
    if not matched:
        return "absent"
    methods = {
        _fact_value(fact, "anesthesia_method") or _fact_value(fact, "method")
        for fact in matched
    }
    methods.discard("")
    if not methods:
        return "performed_unknown_method"
    if all(method in _LOCAL_ANESTHESIA_VALUES for method in methods):
        return "local"
    if any(method in _LOCAL_ANESTHESIA_VALUES for method in methods):
        return "unknown"
    return "nonlocal"


def _has_performed_surgery(facts: Sequence[Any]) -> bool:
    return bool(
        _matching_facts(
            facts,
            fact_types=_SURGERY_FACT_TYPES,
            source_keys=frozenset({"surgery_record"}),
        )
    )


def _has_emergency_exception(facts: Sequence[Any]) -> bool:
    return bool(
        _matching_facts(
            facts,
            fact_types=_EMERGENCY_FACT_TYPES,
            source_keys=frozenset({"surgery_record", "rescue_record"}),
        )
    )


def _typed_fact_state(
    snapshot: Luxian0609EvidenceSnapshot,
    *,
    fact_types: frozenset[str],
    source_key: str,
) -> tuple[str, str]:
    """只接受同一快照中的明确肯定/否定事实，并返回受控麻醉方式。"""

    states: set[str] = set()
    methods: set[str] = set()
    for fact in snapshot.facts:
        if fact.fact_type not in fact_types or fact.source_key != source_key:
            continue
        if fact.assertion is Assertion.NEGATED:
            states.add("absent")
            continue
        if (
            fact.assertion is Assertion.AFFIRMED
            and fact.event_status is EventStatus.PERFORMED
        ):
            states.add("present")
            normalized = fact.normalized_value
            if isinstance(normalized, Mapping):
                method = _clean(
                    normalized.get("anesthesia_method") or normalized.get("method")
                )
                if method:
                    methods.add(method)
    if len(states) != 1:
        return "unknown", ""
    method = next(iter(methods)) if len(methods) == 1 else ""
    return next(iter(states)), method


def _typed_source_gate(
    *,
    rule_id: str,
    source_key: str,
    snapshot: Luxian0609EvidenceSnapshot,
) -> _SurgeryDocumentOutcome | None:
    observation = next(
        (
            item
            for item in snapshot.observations
            if item.source_key == source_key
        ),
        None,
    )
    if observation is None:
        return _SurgeryDocumentOutcome(
            rule_id, "data_gap", "required_source_missing", "program"
        )
    if observation.query_state is QueryStatus.ERROR:
        return _SurgeryDocumentOutcome(
            rule_id, "technical_error", "source_query_error", "program"
        )
    if (
        rule_id in {"LX0609-04-01-01", "LX0609-04-04-03"}
        and material_review_active()
        and observation.completeness is SourceCompleteness.TRUNCATED
    ):
        return _SurgeryDocumentOutcome(rule_id, "data_gap", "source_truncated", "program")
    if (
        observation.query_state is QueryStatus.UNAVAILABLE
        or observation.completeness is SourceCompleteness.UNPROVEN
        or observation.completeness is SourceCompleteness.TRUNCATED
    ):
        return _SurgeryDocumentOutcome(
            rule_id, "data_gap", "required_source_unavailable", "program"
        )
    return None


def _typed_observation_state(
    snapshot: Luxian0609EvidenceSnapshot, source_key: str
) -> str:
    observation = next(
        (
            item
            for item in snapshot.observations
            if item.source_key == source_key
        ),
        None,
    )
    if observation is None:
        return "missing"
    return observation.query_state.value


def _typed_anesthesia_trigger(
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore | None,
) -> tuple[str, str, str]:
    """以同一快照材料确认麻醉事实，避免目标文书缺失时自证不适用。"""

    candidates: list[tuple[str, str, str]] = []
    for source_key in ("anesthesia_record",):
        state, method = _typed_fact_state(
            snapshot,
            fact_types=_ANESTHESIA_FACT_TYPES,
            source_key=source_key,
        )
        if state == "present":
            candidates.append((state, method, source_key))
    if materials is not None:
        try:
            formal_rows = tuple(materials.rows("surgery_record"))
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            formal_rows = ()
        surgery_methods: set[str] = set()
        for row in formal_rows:
            srg_state, srg_method = _surgery_record_method_state(row)
            if srg_state == "conflict":
                return "present", "", "surgery_record"
            if srg_method:
                surgery_methods.add(srg_method)
        if len(surgery_methods) == 1:
            candidates.append(("present", next(iter(surgery_methods)), "surgery_record"))
        elif len(surgery_methods) > 1:
            local_flags = {_is_local_anesthesia_method(m) for m in surgery_methods}
            if len(local_flags) > 1:
                return "unknown", "", "surgery_record"
            candidates.append(("present", next(iter(sorted(surgery_methods))), "surgery_record"))
        elif formal_rows and not surgery_methods and _typed_observation_state(snapshot, "anesthesia_record") == "empty":
            return "unknown", "", "surgery_record"
        # 麻醉记录本身存在即可证明实施过麻醉；其结构化方式字段可作为
        # 手术主表方式的同级受控来源，不能依赖下游文本猜测。
        try:
            anesthesia_record_rows = materials.rows("anesthesia_record")
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            anesthesia_record_rows = ()
        anesthesia_record_methods: set[str] = set()
        for row in anesthesia_record_rows:
            rec_state, rec_method = _anesthesia_record_method_state(row)
            if rec_state == "conflict":
                # 若麻醉单结构化方式与正文显式“麻醉方式：”（或正文多标签）在局麻/非局麻上互斥，
                # 保留已实施麻醉事实但清空可信方式，触发 anesthesia_method_unavailable（data_gap）。
                return "present", "", "anesthesia_record"
            if rec_method:
                anesthesia_record_methods.add(rec_method)
        if len(anesthesia_record_methods) == 1:
            candidates.append(
                (
                    "present",
                    next(iter(anesthesia_record_methods)),
                    "anesthesia_record",
                )
            )
        elif len(anesthesia_record_methods) > 1:
            if len({_is_local_anesthesia_method(m) for m in anesthesia_record_methods}) > 1:
                return "unknown", "", "anesthesia_record"
            candidates.append(
                (
                    "present",
                    next(iter(sorted(anesthesia_record_methods))),
                    "anesthesia_record",
                )
            )

        # 麻醉记录存在但方式字段没有可靠值时，先尝试受控回退至同台 postane_surveil_record.anesthesia_method；
        # 若仍缺失则只能证明“已实施”，不能把未知方式擅自视为非局部麻醉。
        if not candidates or all(not m for _, m, _ in candidates):
            fallback_state, fallback_method = _postane_surveil_fallback_method_for_session(
                procedure_rows=formal_rows,
                anesthesia_rows=anesthesia_record_rows,
                materials=materials,
                total_sessions=max(1, len(formal_rows), len(anesthesia_record_rows)),
            )
            if fallback_state == "conflict":
                return "present", "", "postane_surveil_record"
            if fallback_method:
                trigger_src = "anesthesia_record" if anesthesia_record_rows else "surgery_record"
                candidates.append(("present", fallback_method, trigger_src))
        if _typed_observation_state(snapshot, "anesthesia_record") == "available":
            candidates.append(("present", "", "anesthesia_record"))
    if not candidates:
        return "absent", "", ""
    methods = {method for _, method, _ in candidates if method}
    if len(methods) > 1:
        local_flags = {_is_local_anesthesia_method(m) for m in methods}
        if len(local_flags) > 1:
            return "unknown", "", ""
        method = next(m for _, m, _ in candidates if m)
    else:
        method = next(iter(methods)) if methods else ""
    source_key = candidates[0][2]
    return "present", method, source_key


def _qualified_traditional_surgery_present(
    materials: Luxian0609EvidenceMaterialStore | None,
) -> bool | None:
    """复用院内目录口径，目录未命中时才回退结构化等级。"""

    if materials is None:
        return None
    try:
        rows = materials.rows("surgery_record")
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return None
    return any(has_qualified_traditional_surgery_row(row) for row in rows)


_PERSON_SPLIT_PATTERN = re.compile(r"[\s、,，;；/|]+")
_PERSON_ROLE_PATTERN = re.compile(
    r"^(?:科主任|科副主任|术者|主刀|主持人|记录人|参加人员|讨论人员|医师|医生)\s*[:：]?\s*"
)
_PERSON_ROLE_SUFFIX_PATTERN = re.compile(
    r"[（(]\s*(?:术者|主刀|主持人|记录人|医师|医生|主任|副主任)\s*[)）]$"
)
_PERSON_TITLE_SUFFIX_PATTERN = re.compile(
    r"(?:[（(]\s*)?(?:副主任医师|主任医师|主治医师|住院医师|执业医师|"
    r"副主任医生|主任医生|主治医生|住院医生|医师|医生)(?:\s*[)）])?$"
)
_PERSON_ADMIN_TITLE_SUFFIX_PATTERN = re.compile(
    r"(?:[（(]\s*)?(?:科副主任|科主任|副主任|主任|副教授|教授|医师查房)(?:\s*[)）])?$"
)
_STAFF_TRAILING_META_BOUNDARY_PATTERN = re.compile(
    r"(?:讨论地点|讨论时间|讨论日期|主持地点|会议地点)\s*[：:].*$"
)
_NON_PERSON_VALUES = frozenset(
    {"有", "无", "是", "否", "已签名", "签名", "已参加", "参加", "未知", "暂无"}
)
_SENTENCE_PUNCTUATION_PATTERN = re.compile(r"[。？！?!“”《》]")
_DISCUSSION_NARRATIVE_BOUNDARY_PATTERN = re.compile(
    r"(?:病史汇报|入院时情况|讨论内容|辅助检查|目前诊断|术前诊断|拟行手术|主持人小结|参加人员发言)\s*[：:]"
)
_DISCUSSION_PARTICIPANT_LINE_PATTERN = re.compile(
    r"(?:^|[\r\n])\s*(?:参加讨论者|参加讨论人员|参加人员|讨论人员|与会人员|参与人员|参加医师|参会人员|主持人签名|主持人|术者签名)\s*[：:]\s*([^\r\n]{1,160})"
)
_DISCUSSION_TITLED_SPEAKER_PATTERN = re.compile(
    r"(?:^|[\s，,。；;：:])([\u4e00-\u9fff]{2,4})(?:副主任医师|主任医师|主治医师|住院医师|执业医师)\s*[：:]"
)
_MAX_PERSON_NAME_CHARS = 12


def _person_names(value: Any) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, Mapping):
        names: set[str] = set()
        for key in ("name", "doctor_name", "physician_name", "staff_name"):
            names.update(_person_names(value.get(key)))
        if names:
            return names
        for nested in value.values():
            names.update(_person_names(nested))
        return names
    if isinstance(value, (list, tuple, set)):
        names: set[str] = set()
        for nested in value:
            names.update(_person_names(nested))
        return names

    text = _clean(value)
    if not text:
        return set()
    if text[:1] in {"[", "{"}:
        try:
            return _person_names(json.loads(text))
        except (TypeError, ValueError, json.JSONDecodeError):
            pass

    names: set[str] = set()
    for raw_name in _PERSON_SPLIT_PATTERN.split(text):
        if _SENTENCE_PUNCTUATION_PATTERN.search(raw_name):
            continue
        name = _PERSON_ROLE_PATTERN.sub("", raw_name).strip(" :：()（）[]【】")
        name = _PERSON_ROLE_SUFFIX_PATTERN.sub("", name).strip()
        before_title = name.rstrip("。.")
        after_title = _PERSON_TITLE_SUFFIX_PATTERN.sub("", before_title).strip(
            " :：()（）[]【】"
        )
        if after_title == before_title:
            admin_stripped = _PERSON_ADMIN_TITLE_SUFFIX_PATTERN.sub(
                "", before_title
            ).strip(" :：()（）[]【】")
            if len(admin_stripped) >= 2:
                after_title = admin_stripped
        name = after_title
        if (
            name
            and len(name) <= _MAX_PERSON_NAME_CHARS
            and name not in _NON_PERSON_VALUES
            and ":" not in name
            and "：" not in name
        ):
            names.add(name)
    return names


def _discussion_participants_from_content(content: Any) -> set[str]:
    """Extract participant/host/signer names only from explicit labeled lines in discussion content."""
    if not isinstance(content, str) or not content.strip():
        return set()
    names: set[str] = set()
    for match in _DISCUSSION_PARTICIPANT_LINE_PATTERN.finditer(content):
        segment = match.group(1).strip()
        boundary = _DISCUSSION_NARRATIVE_BOUNDARY_PATTERN.search(segment)
        if boundary:
            segment = segment[: boundary.start()].strip()
        names.update(_person_names(segment))
    return names


def _structured_staff_field_names(value: Any) -> set[str]:
    """Parse structured staff fields while preventing full-narrative HIS dumps from exploding into prose tokens."""
    if not isinstance(value, str):
        return _person_names(value)
    raw = _STAFF_TRAILING_META_BOUNDARY_PATTERN.sub("", value.strip()).strip()
    if not raw:
        return set()
    is_prose_dump = len(raw) > 160 or "。" in raw or bool(
        _DISCUSSION_NARRATIVE_BOUNDARY_PATTERN.search(raw)
    )
    if not is_prose_dump:
        return _person_names(raw)

    names: set[str] = set()
    # 1. Extract leading attendee list before the first narrative heading or sentence period
    cut_positions = [len(raw)]
    boundary = _DISCUSSION_NARRATIVE_BOUNDARY_PATTERN.search(raw)
    if boundary:
        cut_positions.append(boundary.start())
    period_pos = raw.find("。")
    if period_pos != -1:
        cut_positions.append(period_pos)
    head = raw[: min(cut_positions)].strip()
    # Drop trailing "姓名+汇报:" fragment stuck to the end of the leading attendee list
    if "：" in head or ":" in head:
        head = re.sub(r"[\s、,，;；]+[^\s、,，;；]*[：:].*$", "", head).strip()
    if head:
        names.update(_person_names(head))
    # 2. Also extract any explicit labeled participant lines or titled physician speaker headers
    names.update(_discussion_participants_from_content(raw))
    for speaker in _DISCUSSION_TITLED_SPEAKER_PATTERN.finditer(raw):
        names.update(_person_names(speaker.group(1)))
    return names


def _surgery_and_discussion_people(
    materials: Luxian0609EvidenceMaterialStore | None,
) -> tuple[set[str], set[str]] | None:
    if materials is None:
        return None
    try:
        formal_rows = tuple(materials.rows("surgery_record"))
        discussion_rows = materials.rows("presurg_discussion")
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return None

    formal_names_by_row = tuple(
        _person_names(row.get("surgeon")) for row in formal_rows
    )
    if formal_names_by_row and any(formal_names_by_row):
        if any(not names for names in formal_names_by_row):
            return None
        surgeons = set().union(*formal_names_by_row)
    else:
        return None

    return surgeons, _discussion_participants(discussion_rows)


def _discussion_participants(rows: Sequence[Mapping[str, Any]]) -> set[str]:
    # 上传/提交人只证明数据操作，不能证明实际参加讨论。
    participants: set[str] = set()
    for row in rows:
        row_names: set[str] = set()
        for field in ("discuss_staff", "host_name", "physician_sign"):
            row_names.update(_structured_staff_field_names(row.get(field)))
        # 主持人小结中显式标注的“主持人签名：”同样属于受控签名栏。
        row_names.update(_discussion_participants_from_content(row.get("host_summary")))
        if not row_names:
            row_names.update(_discussion_participants_from_content(row.get("record_content")))
        participants.update(row_names)
    return participants


def _unique_material_document_id(
    materials: Luxian0609EvidenceMaterialStore | None,
    source_key: str,
) -> str:
    """只接受单行、显式 document_id 的触发依据，不能猜测定位目标。"""

    if materials is None:
        return ""
    try:
        rows = materials.rows(source_key)
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return ""
    if len(rows) != 1:
        return ""
    document_id = rows[0].get("document_id")
    return document_id.strip() if isinstance(document_id, str) else ""


def _with_trigger_document_id(
    facts: Mapping[str, Any],
    *,
    materials: Luxian0609EvidenceMaterialStore | None,
    source_keys: Sequence[str],
) -> dict[str, Any]:
    """把唯一可确认的触发文书 ID 留给内部聚合器，客户 DTO 会做安全投影。"""

    enriched = dict(facts)
    for source_key in source_keys:
        document_id = _unique_material_document_id(materials, source_key)
        if document_id:
            enriched["source_document_id"] = document_id
            enriched["source_document_type"] = source_key
            break
    return enriched


def _anesthesia_consent_rows(
    materials: Luxian0609EvidenceMaterialStore | None,
) -> tuple[Mapping[str, Any], ...] | None:
    """只保留可明确识别为麻醉知情同意书的结构化行。"""

    if not isinstance(materials, Luxian0609EvidenceMaterialStore):
        return None
    try:
        rows = tuple(materials.rows("consent_form"))
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
        return None
    matched = []
    for row in rows:
        identities = [_clean(row.get(key)) for key in ("consent_type", "document_title")]
        if any(_ANESTHESIA_CONSENT_PATTERN.search(value) for value in identities):
            matched.append(row)
            continue
        # 明确属于其他同意书时，正文提及麻醉文书不能覆盖其身份。
        if any(re.search(r"同意书|告知书", value) for value in identities):
            continue
        # 保留正文承载标题及医院页眉的旧模板；只认独立标题行或冒号标题，
        # “麻醉知情同意书尚未签署”等叙述句不能证明文书身份。
        body = str(row.get("record_content") or "").strip()
        if re.search(
            r"^[ \t]*[【（(]?[ \t]*麻醉(?:知情)?(?:告知)?(?:同意书|告知书)[】）)]?[ \t]*(?:[:：]|\r?$)",
            body, re.MULTILINE,
        ):
            matched.append(row)
    return tuple(matched)


def _minute_signature_state(value: Any) -> str:
    text = _clean(value)
    if not text:
        return "missing"
    if isinstance(value, datetime):
        return "present"
    # 同时验证分钟精度和日期时间有效性；保留中文日期分隔符。
    text = re.sub(r"\s+", " ", text.replace("年", "-").replace("月", "-").replace("日", " ")).strip()
    if not re.fullmatch(
        r"\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}"
        r"(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?",
        text,
    ):
        return "invalid"
    candidate = text.replace("/", "-").replace("Z", "+00:00")
    # Python 3.10 fromisoformat 不接受基本偏移形式；只归一时区，不补时间。
    candidate = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", candidate)
    try:
        datetime.fromisoformat(candidate)
    except ValueError:
        # Preserve the existing single-digit month/day/hour input forms.
        for format_ in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                datetime.strptime(candidate.replace("T", " "), format_)
                return "present"
            except ValueError:
                continue
        return "invalid"
    return "present"


def _consent_signature_value_present(value: Any) -> bool:
    text = _clean(value).strip("。.;；")
    return bool(text) and not (
        _STRUCTURED_ABSENT_VALUE_PATTERN.fullmatch(text)
        or re.fullmatch(r"[-—_/\\\s]+|null|none|n/?a|\[\]|\{\}|缺失", text, re.IGNORECASE)
        or re.match(r"^(?:未签|尚未签|未见签|拒绝签|拒签|无签)", text)
    )


def _anesthesia_consent_completeness(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[str, list[str]]:
    """035 仅核对已确认麻醉同意书的患者/医师签名和分钟级时间。"""

    if len(rows) != 1:
        return "association_failed", []
    row = rows[0]
    missing: list[str] = []
    if not _consent_signature_value_present(row.get("patient_sign")):
        missing.append("patient_signature")
    if not _consent_signature_value_present(
        row.get("physician_sign") or row.get("surgeon_sign")
    ):
        missing.append("physician_signature")
    if _minute_signature_state(row.get("patient_sign_datetime")) != "present":
        missing.append("patient_signature_time")
    if _minute_signature_state(row.get("physician_sign_datetime")) != "present":
        missing.append("physician_signature_time")
    return ("incomplete" if missing else "complete"), missing


# 用户口径（2026-10-20，1019 C15）：急诊介入属于039急诊抢救例外。病程只认“急诊”
# 直接修饰介入/冠脉造影的写法，排除既往史；泛化的“急诊科”“急诊抢救后转入”不算。
_COURSE_EMERGENCY_INTERVENTION_PATTERN = re.compile(
    r"(?<![既往曾])急诊(?:行|下|予|予以)?"
    r"(?:冠脉造影|冠状动脉造影|PCI|经皮冠状动脉|冠脉介入|介入治疗|介入手术)"
)
_COURSE_HISTORY_PREFIX_PATTERN = re.compile(r"(?:既往|曾|年前|月前)[^。；;]{0,12}$")


def _course_records_emergency_intervention(
    materials: Luxian0609EvidenceMaterialStore | None,
) -> bool | None:
    rows = _anesthesia_visit_rows(materials, "daily_course_record") or ()
    if any(_row_emergency_intervention(row) for row in rows):
        return True
    if materials is not None and not getattr(materials, "permits_absence", lambda source: True)("daily_course_record"):
        return None
    return False


def _row_emergency_intervention(row: Mapping[str, Any]) -> bool:
    text = str(row.get("record_content") or "")
    return any(
        not _COURSE_HISTORY_PREFIX_PATTERN.search(text[max(0, match.start() - 16):match.start()])
        for match in _COURSE_EMERGENCY_INTERVENTION_PATTERN.finditer(text)
    )


def _039_linked_event(
    row: Mapping[str, Any], events: Sequence[SurgeryEvent], *, discussion: bool,
) -> int | None:
    """039只接受唯一、互不冲突的身份/时序归属，不能跨台汇总人员或急诊。"""
    identities = {
        event.event_index for event in events for component in event.component_rows
        for field in ("surgery_id", "application_id")
        if _clean(row.get(field)) and _clean(row.get(field)) == _clean(component.get(field))
    }
    if not identities and any(
        _clean(row.get(field)) and any(_clean(component.get(field)) for event in events for component in event.component_rows)
        for field in ("surgery_id", "application_id")
    ):
        return None
    raw_time = authoritative_document_time_value(row)
    recorded = _039_local_datetime(raw_time)
    if discussion:
        association = associate_preop_document_to_surgery_event(
            events=events, procedure_name=summary_surgery_name_from_row(row),
            record_time=recorded,
            planned_surgery_time=summary_planned_surgery_time_from_row(row),
        )
        timed = {association.event_index} if association.state == "matched" else set()
    else:
        # 抢救/急诊介入病程须属于唯一同日事件；同日多台时只能凭业务键。
        timed = {
            event.event_index for event in events
            if recorded is not None and (begin := _039_local_datetime(
                event.row.get("surgery_begin_time") or event.row.get("surgery_begin_datetime")
            )) is not None and begin.date() == recorded.date()
        }
    if identities:
        if len(identities) != 1 or (timed and not identities.issubset(timed)):
            return None
        # 术后补写不得由相同业务键变成术前讨论。
        if discussion and recorded is not None and not timed:
            return None
        return next(iter(identities))
    return next(iter(timed)) if len(timed) == 1 else None


@dataclass(frozen=True)
class _039EventCheck:
    """039 单台已实施手术的讨论核对结果（先查讨论，仅必要时再核抢救例外）。"""

    event: SurgeryEvent
    state: str  # compliant | needs_exemption | data_gap
    defect_kind: str = ""  # preop_discussion_missing | surgeon_not_in_preop_discussion
    reason_code: str = ""
    fact_refs: tuple[str, ...] = ()
    defect_facts: Mapping[str, Any] = ()  # type: ignore[assignment]


@dataclass(frozen=True)
class _039PreparedPlan:
    """039 讨论优先前置结果：可直接终结（0 次模型调用）或产出同台候选交由单次受控模型核实。"""

    immediate_outcome: _SurgeryDocumentOutcome | None = None
    event_checks: tuple[_039EventCheck, ...] = ()
    llm_candidates: tuple[SurgeryRescueCandidate, ...] = ()
    no_signal_event_indices: frozenset[int] = frozenset()
    performed_sources: tuple[str, ...] = ("surgery_record",)


def _039_doc_body(row: Mapping[str, Any]) -> str:
    """提取用于 039 实施目的核实的完整文书文本（含标题、诊断及手术/抢救经过字段）。"""
    parts: list[str] = []
    for key in (
        "document_title",
        "surgery_name",
        "operation_name",
        "procedure_name",
        "preop_diagnosis",
        "postop_diagnosis",
        "surgery_process",
        "operation_process",
        "rescue_process",
        "record_content",
        "content",
    ):
        val = str(row.get(key) or "").strip()
        if val and val not in parts:
            parts.append(val)
    return "\n".join(parts)


def _039_local_datetime(value: Any) -> datetime | None:
    """将带时区（含 +00/+08 两位偏移）或本地朴素时间统一换算为东八区朴素时间，便于同日/24h 排序。"""
    from datetime import timedelta, timezone

    dt = parse_strict_performed_time(value) or _visit_datetime(value)
    if dt is None and isinstance(value, str):
        text = value.strip()
        if re.search(r"[+-]\d{2}$", text):
            try:
                dt = datetime.fromisoformat(f"{text}:00")
            except ValueError:
                dt = None
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
    return dt


def _039_doc_scope_error(row: Mapping[str, Any]) -> str:
    if any(
        row.get(key) is True
        for key in ("truncated", "content_truncated", "record_content_truncated")
    ):
        return "source_truncated"
    if any(
        row.get(key) is False
        for key in ("content_complete", "record_content_complete")
    ):
        return "source_readiness_unproven"
    return ""


def _039_row_time_text(row: Mapping[str, Any]) -> str:
    for key in (
        "surgery_begin_time",
        "surgery_begin_datetime",
        "record_time",
        "record_datetime",
        "create_time",
        "submit_time",
    ):
        val = _clean(row.get(key))
        if val:
            return val
    return ""


def _039_collect_event_rescue_documents(
    *,
    event: SurgeryEvent,
    events: Sequence[SurgeryEvent],
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    surgery_doc_rows: Sequence[tuple[str, Mapping[str, Any]]],
    rescue_doc_rows: Sequence[tuple[str, Mapping[str, Any]]],
    course_doc_rows: Sequence[tuple[str, Mapping[str, Any]]],
    summary_doc_rows: Sequence[tuple[str, Mapping[str, Any]]],
    discharge_doc_rows: Sequence[tuple[str, Mapping[str, Any]]],
) -> tuple[tuple[RescueCandidateDocument, ...], str | None]:
    """严格按同台归属收集 039 例外核实候选文书；严禁把不同台次材料拼成一次抢救。"""
    multi_event = len(events) > 1
    event_begin = _039_local_datetime(
        event.row.get("surgery_begin_time") or event.row.get("surgery_begin_datetime")
    )
    event_name = _clean(
        event.row.get("surgery_name")
        or event.row.get("operation_name")
        or event.row.get("procedure_name")
    )
    component_ids = {id(row) for row in event.component_rows}

    docs: list[RescueCandidateDocument] = []
    seen_refs: set[str] = set()

    def _add(source_key: str, ref: str, row: Mapping[str, Any], default_title: str = "") -> None:
        if not ref or ref in seen_refs:
            return
        body = _039_doc_body(row)
        if not body:
            return
        seen_refs.add(ref)
        title = _clean(row.get("document_title") or row.get("surgery_name") or default_title)
        docs.append(
            RescueCandidateDocument(
                document_ref=ref,
                source_key=source_key,
                document_title=title,
                record_time=_039_row_time_text(row),
                body=body,
                scope_error=_039_doc_scope_error(row),
            )
        )

    # 1. 同台手术记录（仅本台 component_rows）
    for ref, row in surgery_doc_rows:
        if id(row) in component_ids or row in event.component_rows:
            _add("surgery_record", ref, row, default_title="手术记录")

    # 2. 同台抢救记录
    for ref, row in rescue_doc_rows:
        if multi_event:
            linked = _039_linked_event(row, events, discussion=False)
            if linked is None:
                return (), "association_failed"
            if linked != event.event_index:
                continue
        _add("rescue_record", ref, row, default_title="抢救记录")

    # 3. 同台相关病程记录（单台/多台统一优先手术当日、24 小时内，再按线索与时间排序）
    course_candidates: list[tuple[int, int, str, Mapping[str, Any]]] = []
    for ref, row in course_doc_rows:
        raw_time = authoritative_document_time_value(row)
        recorded = _039_local_datetime(raw_time)
        near_rank = 2
        if event_begin is not None and recorded is not None:
            delta_hours = abs((recorded - event_begin).total_seconds()) / 3600.0
            if recorded.date() == event_begin.date():
                near_rank = 0
            elif delta_hours <= 24.0:
                near_rank = 1
        body = _039_doc_body(row)
        signal_rank = (
            0
            if has_rescue_candidate_signal(
                (RescueCandidateDocument(ref, "daily_course_record", _clean(row.get("document_title")), "", body),)
            )
            else 1
        )
        if multi_event:
            linked = _039_linked_event(row, events, discussion=False)
            if linked != event.event_index:
                continue
            course_candidates.append((near_rank, signal_rank, ref, row))
        else:
            if near_rank <= 1 or signal_rank == 0:
                course_candidates.append((near_rank, signal_rank, ref, row))
    course_candidates.sort(key=lambda item: (item[0], item[1], _039_row_time_text(item[3])))
    if any(item[0] == 0 and item[1] == 0 for item in course_candidates[6:]):
        return (), "candidate_scope_incomplete"
    for _, _, ref, row in course_candidates[:6]:
        _add("daily_course_record", ref, row, default_title="日常病程记录")

    # 4. 同台术前小结（提供指征与计划；不得采纳明确晚于手术开始的术后文书；去重并限最多 2 份避免挤占出院/病程预算）
    summary_candidates: list[tuple[int, str, str, Mapping[str, Any]]] = []
    seen_summary_bodies: set[str] = set()
    for ref, row in summary_doc_rows:
        raw_time = authoritative_document_time_value(row)
        recorded = _039_local_datetime(raw_time)
        if multi_event:
            linked = _039_linked_event(row, events, discussion=True)
            if linked != event.event_index:
                continue
        else:
            if event_begin is not None and recorded is not None:
                linked = _039_linked_event(row, events, discussion=True)
                if linked is None:
                    continue
        body = _039_doc_body(row)
        norm_body = re.sub(r"\s+", "", body)
        if not norm_body or norm_body in seen_summary_bodies:
            continue
        seen_summary_bodies.add(norm_body)
        summary_candidates.append((-len(body), _039_row_time_text(row), ref, row))
    summary_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    for _, _, ref, row in summary_candidates[:2]:
        _add("presurg_summary", ref, row, default_title="术前小结")

    # 5. 出院记录（仅单台住院时佐证手术已实施及经过；多台住院出院记录整院共享，严禁并入单台白名单防跨台放行）
    if not multi_event:
        discharge_candidates: list[tuple[int, str, str, Mapping[str, Any]]] = []
        seen_discharge_bodies: set[str] = set()
        for ref, row in discharge_doc_rows:
            body = _039_doc_body(row)
            norm_body = re.sub(r"\s+", "", body)
            if not norm_body or norm_body in seen_discharge_bodies:
                continue
            seen_discharge_bodies.add(norm_body)
            discharge_candidates.append((-len(body), _039_row_time_text(row), ref, row))
        discharge_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        for _, _, ref, row in discharge_candidates[:2]:
            _add("discharge_record", ref, row, default_title="出院记录")

    return tuple(docs), None


def _039_read_optional_document_rows(
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    source_key: str,
) -> tuple[tuple[tuple[str, Mapping[str, Any]], ...], _SurgeryDocumentOutcome | None]:
    """读取快照中可选佐证来源；明确查询错误转 technical_error，不可用时不静默掩盖。"""
    rule_id = "LX0609-04-01-02"
    obs_state = _typed_observation_state(snapshot, source_key)
    if obs_state == "error":
        return (), _SurgeryDocumentOutcome(rule_id, "technical_error", "source_query_error", "program")
    if obs_state != "available":
        return (), None
    try:
        return tuple(materials.document_rows(source_key, snapshot=snapshot)), None
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return (), None


def _typed_039_prepare(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore | None = None,
) -> _039PreparedPlan:
    """LX0609-04-01-02 讨论优先前置判定：

    1. 定位本次住院已实施的具体手术。
    2. 先核对同台术前讨论与术者参加：讨论齐且术者参加直接判符合（0 次模型调用）；
       讨论表读取异常、人员字段缺失或归属不明，直接按资料完整性归 data_gap（0 次模型调用）。
    3. 仅在存在「同台讨论确实缺失」或「人员可核实且术者未参加」的台次时，才收集同台
       手术记录、抢救记录、相关病程、术前小结及出院记录；无任何急诊/危重线索时直接报缺陷
       （0 次模型调用），有线索时交由单次受控模型核实是否以紧急抢救生命为目的。
    """
    rule_id = "LX0609-04-01-02"
    performed_sources = ("surgery_record",)
    binding_source_keys = _typed_binding_source_keys(rule_id)
    if not set(performed_sources).issubset(binding_source_keys):
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "performed_surgery_source_unavailable", "program"
            )
        )

    source_state_by_key: dict[str, str] = {}
    for source_key in performed_sources:
        fact_state, _ = _typed_fact_state(
            snapshot,
            fact_types=_SURGERY_FACT_TYPES,
            source_key=source_key,
        )
        source_state_by_key[source_key] = fact_state

    if "present" not in source_state_by_key.values():
        if isinstance(snapshot, Luxian0609EvidenceSnapshot):
            applicability = resolve_surgery_applicability(
                snapshot=snapshot,
                materials=(
                    materials
                    if isinstance(materials, Luxian0609EvidenceMaterialStore)
                    else None
                ),
            )
            if applicability.state == "technical_error":
                return _039PreparedPlan(
                    immediate_outcome=_SurgeryDocumentOutcome(
                        rule_id, "technical_error", "source_query_error", "program"
                    )
                )
            if applicability.state == "not_applicable":
                return _039PreparedPlan(
                    immediate_outcome=_SurgeryDocumentOutcome(
                        rule_id, "not_applicable", "performed_surgery_absent", "program"
                    )
                )
            return _039PreparedPlan(
                immediate_outcome=_SurgeryDocumentOutcome(
                    rule_id, "data_gap", applicability.reason_code, "program"
                )
            )
        if set(source_state_by_key.values()) == {"absent"}:
            return _039PreparedPlan(
                immediate_outcome=_SurgeryDocumentOutcome(
                    rule_id, "not_applicable", "performed_surgery_absent", "program"
                )
            )
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "performed_surgery_fact_unavailable", "program"
            )
        )

    # 兼容轻量 FakeSnapshot / _RowsOnlyMaterials 纯同步单测桩（无真实 EvidenceSession 时）
    if not isinstance(snapshot, Luxian0609EvidenceSnapshot) or not isinstance(
        materials, Luxian0609EvidenceMaterialStore
    ):
        return _typed_039_prepare_stub_compat(
            snapshot=snapshot,
            materials=materials,
            performed_sources=performed_sources,
            source_state_by_key=source_state_by_key,
        )

    # 1. 构建已实施手术事件列表
    try:
        surgery_doc_rows = tuple(materials.document_rows("surgery_record", snapshot=snapshot))
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "required_source_unavailable", "program"
            )
        )
    if not surgery_doc_rows:
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "not_applicable", "performed_surgery_absent", "program"
            )
        )

    events, event_reason = build_surgery_document_events(materials)
    if events is None:
        if len(surgery_doc_rows) == 1:
            only_row = surgery_doc_rows[0][1]
            events = (
                SurgeryEvent(
                    event_index=1,
                    source_key="surgery_record",
                    row=only_row,
                    component_rows=(only_row,),
                ),
            )
        else:
            return _039PreparedPlan(
                immediate_outcome=_SurgeryDocumentOutcome(
                    rule_id, "data_gap", event_reason or "association_failed", "program"
                )
            )

    # 2. 先查同台术前讨论及术者参加（合格或讨论源异常时零模型调用、不读抢救/病程正文）
    blocker = _typed_source_gate(
        rule_id=rule_id,
        source_key="presurg_discussion",
        snapshot=snapshot,
    )
    if blocker is not None:
        return _039PreparedPlan(immediate_outcome=blocker)

    try:
        discussion_doc_rows = tuple(
            materials.document_rows("presurg_discussion", snapshot=snapshot)
        )
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "required_source_unavailable", "program"
            )
        )

    discussions_by_event: dict[int, list[tuple[str, Mapping[str, Any]]]] = {
        event.event_index: [] for event in events
    }
    if len(events) > 1:
        for ref, row in discussion_doc_rows:
            index = _039_linked_event(row, events, discussion=True)
            if index is None:
                return _039PreparedPlan(
                    immediate_outcome=_SurgeryDocumentOutcome(
                        rule_id, "data_gap", "association_failed", "program"
                    )
                )
            discussions_by_event[index].append((ref, row))
    else:
        only_event = events[0]
        only_begin = _039_local_datetime(
            only_event.row.get("surgery_begin_time")
            or only_event.row.get("surgery_begin_datetime")
        )
        for ref, row in discussion_doc_rows:
            raw_time = authoritative_document_time_value(row)
            recorded = _039_local_datetime(raw_time)
            # 术后补写的讨论记录不能算作术前讨论。
            if only_begin is not None and recorded is not None and recorded > only_begin:
                continue
            discussions_by_event[only_event.event_index].append((ref, row))

    surgery_refs_by_event: dict[int, tuple[str, ...]] = {}
    for event in events:
        comp_ids = {id(row) for row in event.component_rows}
        surgery_refs_by_event[event.event_index] = tuple(
            ref
            for ref, row in surgery_doc_rows
            if id(row) in comp_ids or row in event.component_rows
        )

    event_checks: list[_039EventCheck] = []
    for event in events:
        ev_refs = surgery_refs_by_event[event.event_index]
        disc_pairs = discussions_by_event[event.event_index]
        disc_refs = tuple(ref for ref, _ in disc_pairs)
        disc_rows = [row for _, row in disc_pairs]
        if not disc_rows:
            event_checks.append(
                _039EventCheck(
                    event=event,
                    state="needs_exemption",
                    defect_kind="preop_discussion_missing",
                    fact_refs=ev_refs,
                    defect_facts={
                        "failure_kind": "preop_discussion_missing",
                        "performed_surgery_confirmed": True,
                        "emergency_rescue_exception_absent": True,
                        "checked_sources": ["presurg_discussion"],
                    },
                )
            )
            continue

        names_by_row = [_person_names(row.get("surgeon")) for row in event.component_rows]
        participants = _discussion_participants(disc_rows)
        if not names_by_row or any(not names for names in names_by_row) or not participants:
            event_checks.append(
                _039EventCheck(
                    event=event,
                    state="data_gap",
                    reason_code="surgeon_participation_unresolved",
                    fact_refs=tuple(dict.fromkeys((*ev_refs, *disc_refs))),
                )
            )
            continue

        surgeons = set().union(*names_by_row)
        matched_surgeons = surgeons & participants
        if surgeons.issubset(participants):
            event_checks.append(
                _039EventCheck(
                    event=event,
                    state="compliant",
                    reason_code="surgeon_participation_confirmed",
                    fact_refs=tuple(dict.fromkeys((*ev_refs, *disc_refs))),
                    defect_facts={
                        "verification_kind": "preop_discussion_surgeon_participation_confirmed",
                        "surgeons": sorted(surgeons),
                        "discussion_participants": sorted(participants),
                        "matched_surgeons": sorted(matched_surgeons),
                        "performed_surgery_confirmed": True,
                        "emergency_rescue_exception_absent": True,
                        "discussion_state": "present",
                        "surgeon_participation_state": "confirmed",
                    },
                )
            )
        else:
            event_checks.append(
                _039EventCheck(
                    event=event,
                    state="needs_exemption",
                    defect_kind="surgeon_not_in_preop_discussion",
                    fact_refs=tuple(dict.fromkeys((*ev_refs, *disc_refs))),
                    defect_facts={
                        "failure_kind": "surgeon_not_in_preop_discussion",
                        "surgeons": sorted(surgeons),
                        "discussion_participants": sorted(participants),
                        "matched_surgeons": sorted(matched_surgeons),
                        "performed_surgery_confirmed": True,
                        "emergency_rescue_exception_absent": True,
                        "discussion_state": "present",
                        "surgeon_participation_state": "absent",
                    },
                )
            )

    needs_exemption = [chk for chk in event_checks if chk.state == "needs_exemption"]
    if not needs_exemption:
        # 结论不取决于抢救例外：全部合格或仅有讨论人员资料缺口，模型调用 0 次！
        gap_check = next((chk for chk in event_checks if chk.state == "data_gap"), None)
        if gap_check is not None:
            if _typed_observation_state(snapshot, "rescue_record") == "error":
                return _039PreparedPlan(
                    immediate_outcome=_SurgeryDocumentOutcome(
                        rule_id, "technical_error", "source_query_error", "program"
                    )
                )
            return _039PreparedPlan(
                immediate_outcome=_SurgeryDocumentOutcome(
                    rule_id,
                    "data_gap",
                    gap_check.reason_code or "surgeon_participation_unresolved",
                    "program",
                    fact_refs=gap_check.fact_refs,
                )
            )
        all_refs = tuple(
            dict.fromkeys(ref for chk in event_checks for ref in chk.fact_refs)
        )
        first_facts = dict(event_checks[0].defect_facts) if event_checks else None
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id,
                "compliant",
                "surgeon_participation_confirmed",
                "program",
                first_facts,
                fact_refs=all_refs,
            )
        )

    # 3. 只有结论取决于抢救例外时，才检查例外来源门控并收集同台文书
    if "rescue_record" not in binding_source_keys:
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "emergency_exception_source_unavailable", "program"
            )
        )
    rescue_blocker = _typed_source_gate(
        rule_id=rule_id,
        source_key="rescue_record",
        snapshot=snapshot,
    )
    if rescue_blocker is not None:
        return _039PreparedPlan(immediate_outcome=rescue_blocker)

    try:
        rescue_doc_rows = tuple(materials.document_rows("rescue_record", snapshot=snapshot))
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "required_source_unavailable", "program"
            )
        )

    course_doc_rows, err = _039_read_optional_document_rows(snapshot, materials, "daily_course_record")
    if err is not None:
        return _039PreparedPlan(immediate_outcome=err)
    summary_doc_rows, err = _039_read_optional_document_rows(snapshot, materials, "presurg_summary")
    if err is not None:
        return _039PreparedPlan(immediate_outcome=err)
    discharge_doc_rows, err = _039_read_optional_document_rows(snapshot, materials, "discharge_record")
    if err is not None:
        return _039PreparedPlan(immediate_outcome=err)

    llm_candidates: list[SurgeryRescueCandidate] = []
    no_signal_indices: set[int] = set()

    for chk in needs_exemption:
        docs, assoc_error = _039_collect_event_rescue_documents(
            event=chk.event,
            events=events,
            snapshot=snapshot,
            materials=materials,
            surgery_doc_rows=surgery_doc_rows,
            rescue_doc_rows=rescue_doc_rows,
            course_doc_rows=course_doc_rows,
            summary_doc_rows=summary_doc_rows,
            discharge_doc_rows=discharge_doc_rows,
        )
        if assoc_error is not None:
            return _039PreparedPlan(
                immediate_outcome=_SurgeryDocumentOutcome(
                    rule_id, "data_gap", assoc_error, "program", fact_refs=chk.fact_refs
                )
            )
        other_docs = tuple(doc for doc in docs if doc.source_key != "surgery_record")
        process_docs = tuple(
            RescueCandidateDocument("", "surgery_record", "", "", str(row.get(k) or ""))
            for row in chk.event.component_rows
            for k in ("surgery_process", "operation_process", "rescue_process")
            if str(row.get(k) or "").strip()
        )
        explicit_surgery_rescue = _explicit_emergency_rescue_state(chk.event.component_rows)
        if not has_rescue_candidate_signal(docs) or (
            explicit_surgery_rescue is False
            and not has_rescue_candidate_signal(other_docs)
            and not has_rescue_candidate_signal(process_docs)
        ):
            no_signal_indices.add(chk.event.event_index)
            continue
        surgery_name = _clean(
            chk.event.row.get("surgery_name")
            or chk.event.row.get("operation_name")
            or chk.event.row.get("procedure_name")
            or f"第{chk.event.event_index}台手术"
        )
        llm_candidates.append(
            SurgeryRescueCandidate(
                event_index=chk.event.event_index,
                surgery_key=f"S{chk.event.event_index}",
                surgery_name=surgery_name,
                surgery_begin_time=_039_row_time_text(chk.event.row),
                documents=docs,
            )
        )

    if not llm_candidates:
        # 没有任何台次存在急诊/危重/抢救线索：无需调用模型，直接报已证实的具体缺陷。
        first_defect = needs_exemption[0]
        defect_facts = _with_trigger_document_id(
            dict(first_defect.defect_facts),
            materials=materials,
            source_keys=performed_sources,
        )
        all_defect_refs = tuple(
            dict.fromkeys(
                ref
                for chk in needs_exemption
                if chk.defect_kind == first_defect.defect_kind
                for ref in chk.fact_refs
            )
        )
        all_events_defective = len(needs_exemption) == len(events)
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id,
                "non_compliant",
                first_defect.defect_kind,
                "program",
                defect_facts,
                fact_refs=() if all_events_defective else all_defect_refs,
                exact_fact_refs=not all_events_defective,
            )
        )

    return _039PreparedPlan(
        event_checks=tuple(event_checks),
        llm_candidates=tuple(llm_candidates),
        no_signal_event_indices=frozenset(no_signal_indices),
        performed_sources=performed_sources,
    )


def _typed_039_prepare_stub_compat(
    *,
    snapshot: Any,
    materials: Any,
    performed_sources: tuple[str, ...],
    source_state_by_key: Mapping[str, str],
) -> _039PreparedPlan:
    """仅服务非 Luxian0609EvidenceSnapshot 的纯函数单测桩；保持讨论优先且绝不靠正则放行。"""
    rule_id = "LX0609-04-01-02"
    if "rescue_record" not in _typed_binding_source_keys(rule_id):
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "emergency_exception_source_unavailable", "program"
            )
        )
    blocker = _typed_source_gate(rule_id=rule_id, source_key="rescue_record", snapshot=snapshot)
    if blocker is not None:
        return _039PreparedPlan(immediate_outcome=blocker)
    emergency_state, _ = _typed_fact_state(
        snapshot,
        fact_types=_EMERGENCY_FACT_TYPES,
        source_key="rescue_record",
    )
    emergency_exception_unknown = emergency_state != "absent"
    blocker = _typed_source_gate(
        rule_id=rule_id,
        source_key="presurg_discussion",
        snapshot=snapshot,
    )
    if blocker is not None:
        return _039PreparedPlan(immediate_outcome=blocker)
    if _typed_observation_state(snapshot, "presurg_discussion") == "empty":
        if emergency_state == "present":
            return _039PreparedPlan(
                immediate_outcome=_SurgeryDocumentOutcome(
                    rule_id, "not_applicable", "emergency_rescue_exception", "program"
                )
            )
        if emergency_exception_unknown:
            return _039PreparedPlan(
                immediate_outcome=_SurgeryDocumentOutcome(
                    rule_id, "data_gap", "surgeon_participation_unresolved", "program"
                )
            )
        facts = _with_trigger_document_id(
            {
                "failure_kind": "preop_discussion_missing",
                "performed_surgery_confirmed": True,
                "emergency_rescue_exception_absent": True,
                "checked_sources": ["presurg_discussion"],
            },
            materials=materials,
            source_keys=tuple(
                sk for sk in performed_sources if source_state_by_key.get(sk) == "present"
            ),
        )
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "non_compliant", "preop_discussion_missing", "program", facts
            )
        )
    people = _surgery_and_discussion_people(materials)
    if people is None:
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "surgeon_participation_unresolved", "program"
            )
        )
    surgeons, discussion_participants = people
    if not surgeons or not discussion_participants:
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "surgeon_participation_unresolved", "program"
            )
        )
    matched_surgeons = surgeons & discussion_participants
    all_surgeons_matched = bool(surgeons) and surgeons.issubset(discussion_participants)
    if all_surgeons_matched:
        identity_facts = {
            "verification_kind": "preop_discussion_surgeon_participation_confirmed",
            "surgeons": sorted(surgeons),
            "discussion_participants": sorted(discussion_participants),
            "matched_surgeons": sorted(matched_surgeons),
            "performed_surgery_confirmed": True,
            "discussion_state": "present",
            "surgeon_participation_state": "confirmed",
            "emergency_rescue_exception_absent": True,
        }
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id,
                "compliant",
                "surgeon_participation_confirmed",
                "program",
                identity_facts if not emergency_exception_unknown else None,
            )
        )
    if emergency_state == "present":
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "not_applicable", "emergency_rescue_exception", "program"
            )
        )
    if emergency_exception_unknown:
        return _039PreparedPlan(
            immediate_outcome=_SurgeryDocumentOutcome(
                rule_id, "data_gap", "surgeon_participation_unresolved", "program"
            )
        )
    return _039PreparedPlan(
        immediate_outcome=_SurgeryDocumentOutcome(
            rule_id,
            "non_compliant",
            "surgeon_not_in_preop_discussion",
            "program",
            _with_trigger_document_id(
                {
                    "failure_kind": "surgeon_not_in_preop_discussion",
                    "surgeons": sorted(surgeons),
                    "discussion_participants": sorted(discussion_participants),
                    "matched_surgeons": sorted(matched_surgeons),
                    "performed_surgery_confirmed": True,
                    "emergency_rescue_exception_absent": True,
                    "discussion_state": "present",
                    "surgeon_participation_state": "absent",
                },
                materials=materials,
                source_keys=tuple(
                    sk for sk in performed_sources if source_state_by_key.get(sk) == "present"
                ),
            ),
        )
    )


async def _typed_039_controlled_outcome(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    llm_client: SurgeryDocumentLLMClient | None,
) -> tuple[_SurgeryDocumentOutcome, int, int, int, int, float]:
    """LX0609-04-01-02 受控异步执行：先查讨论，仅在结论取决于抢救例外时发起至多 1 次模型核实。"""
    rule_id = "LX0609-04-01-02"
    plan = _typed_039_prepare(snapshot=snapshot, materials=materials)
    if plan.immediate_outcome is not None:
        return plan.immediate_outcome, 0, 0, 0, 0, 0.0

    verification = await verify_surgeries_lifesaving_purpose(plan.llm_candidates, llm_client)
    metrics = (
        verification.llm_call_count,
        verification.prompt_tokens,
        verification.completion_tokens,
        verification.total_tokens,
        verification.api_time,
    )
    if verification.state == "technical_error":
        return (
            _SurgeryDocumentOutcome(
                rule_id,
                "technical_error",
                verification.reason_code or "model_invalid_output",
                "llm" if verification.llm_call_count else "program",
            ),
            *metrics,
        )
    if verification.state != "ready":
        return (
            _SurgeryDocumentOutcome(
                rule_id,
                "data_gap",
                verification.reason_code or "semantic_extraction_unresolved",
                "llm" if verification.llm_call_count else "program",
            ),
            *metrics,
        )

    # 逐台汇总：一台符合抢救例外绝不能遮盖另一台已经证实的缺陷。
    defects: list[tuple[_039EventCheck, tuple[str, ...], str]] = []
    gaps: list[tuple[_039EventCheck, str, Mapping[str, Any], tuple[str, ...]]] = []
    exempts: list[tuple[_039EventCheck, tuple[str, ...], str, tuple[str, ...]]] = []
    compliants: list[_039EventCheck] = []

    for chk in plan.event_checks:
        ev_idx = chk.event.event_index
        if chk.state == "compliant":
            compliants.append(chk)
            continue
        if chk.state == "data_gap":
            gaps.append((chk, chk.reason_code or "surgeon_participation_unresolved", {}, chk.fact_refs))
            continue
        if ev_idx in plan.no_signal_event_indices:
            defects.append((chk, chk.fact_refs, ""))
            continue

        verdict = verification.verdicts.get(ev_idx)
        if verdict is None:
            return (
                _SurgeryDocumentOutcome(
                    rule_id, "technical_error", "model_invalid_output", "llm"
                ),
                *metrics,
            )
        citation_refs = tuple(dict.fromkeys(c.document_ref for c in verdict.citations))
        quotes = tuple(dict.fromkeys(c.quote for c in verdict.citations))
        if verdict.verdict == "lifesaving_confirmed":
            combined_refs = tuple(dict.fromkeys((*chk.fact_refs, *citation_refs)))
            exempts.append((chk, combined_refs, verdict.summary, quotes))
        elif verdict.verdict == "not_lifesaving":
            combined_refs = tuple(dict.fromkeys((*chk.fact_refs, *citation_refs)))
            defects.append((chk, combined_refs, verdict.summary))
        elif verdict.verdict == "conflict":
            combined_refs = tuple(dict.fromkeys((*chk.fact_refs, *citation_refs)))
            gap_facts = {
                "failure_kind": "rescue_evidence_conflict",
                "conflict_sources": list(verdict.conflict_sources),
            }
            gaps.append((chk, "semantic_extraction_unresolved", gap_facts, combined_refs))
        else:
            # insufficient
            combined_refs = tuple(dict.fromkeys((*chk.fact_refs, *citation_refs)))
            gap_facts = {
                "failure_kind": "rescue_evidence_insufficient",
            }
            gaps.append((chk, "semantic_extraction_unresolved", gap_facts, combined_refs))

    executor_type = "llm" if verification.llm_call_count else "program"

    # 1) 任一台次已证实缺陷 → 报具体缺陷（一台豁免不能盖掉另一台缺陷）
    if defects:
        first_chk, defect_refs, _ = defects[0]
        facts = _with_trigger_document_id(
            dict(first_chk.defect_facts),
            materials=materials,
            source_keys=plan.performed_sources,
        )
        return (
            _SurgeryDocumentOutcome(
                rule_id,
                "non_compliant",
                first_chk.defect_kind,
                executor_type,
                facts,
                fact_refs=defect_refs,
                exact_fact_refs=True,
            ),
            *metrics,
        )

    # 2) 无缺陷但存在资料不足/冲突 → 直接归 data_gap（说明缺哪类证据或哪两份冲突，不生成人工核实任务）
    if gaps:
        first_chk, gap_reason, gap_facts, gap_refs = gaps[0]
        return (
            _SurgeryDocumentOutcome(
                rule_id,
                "data_gap",
                gap_reason,
                executor_type,
                gap_facts or None,
                fact_refs=gap_refs,
                exact_fact_refs=bool(gap_refs),
            ),
            *metrics,
        )

    # 3) 全部台次均经原文核实为紧急抢救生命手术 → 判不适用，展示具体依据及原文入口
    if exempts and not compliants:
        all_refs = tuple(dict.fromkeys(ref for _, refs, _, _ in exempts for ref in refs))
        exempt_facts = {
            "verification_kind": "emergency_lifesaving_surgery_verified",
            "performed_surgery_confirmed": True,
            "rescue_purpose_verified": True,
        }
        return (
            _SurgeryDocumentOutcome(
                rule_id,
                "not_applicable",
                "emergency_rescue_exception",
                executor_type,
                exempt_facts,
                fact_refs=all_refs,
                exact_fact_refs=True,
            ),
            *metrics,
        )

    # 4) 其余情况：合格台次与豁免台次共同通过，无缺陷无缺口；主证据仅保留合规台次以与既有合同一致
    all_refs = tuple(
        dict.fromkeys(ref for chk in compliants for ref in chk.fact_refs)
    )
    first_facts = dict(compliants[0].defect_facts) if compliants else None
    return (
        _SurgeryDocumentOutcome(
            rule_id,
            "compliant",
            "surgeon_participation_confirmed",
            executor_type,
            first_facts,
            fact_refs=all_refs,
            exact_fact_refs=bool(all_refs),
        ),
        *metrics,
    )


def _anesthesia_visit_rows(
    materials: Luxian0609EvidenceMaterialStore | None,
    source_key: str,
) -> tuple[Mapping[str, Any], ...] | None:
    if not isinstance(materials, Luxian0609EvidenceMaterialStore):
        return None
    try:
        return tuple(materials.rows(source_key))
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
        return None


def _row_has_any(
    row: Mapping[str, Any],
    *,
    structured_fields: Sequence[str] = (),
    text_markers: Sequence[str] = (),
    negative_text_patterns: Sequence[str] = (),
) -> bool:
    """仅接受结构化非空值或未被局部否定的文本字段事实。"""

    if any(
        (value := _clean(row.get(field)))
        and not _STRUCTURED_ABSENT_VALUE_PATTERN.fullmatch(value)
        for field in structured_fields
    ):
        return True
    text = _row_text(row)
    if not text:
        return False
    # 不能将一处“未完成/未告知”扩散到同一文书的所有字段；按最小分句
    # 核对每一个标记，并只拒绝该标记所在分句的明确缺失表述。
    # 只在已知访视字段标签前切分紧连文本，不能把“清醒”等值切给下一字段。
    # 未知标签仍由空白/标点分隔；单字段空标签校验不依赖前缀词表。
    label = (
        r"(?:术前|术后|既往)?(?:ASA(?:分级|评估)?|气道(?:评估)?|禁食禁饮|禁食|禁饮|"
        r"麻醉手术史|麻醉史|麻醉风险告知|麻醉风险|风险告知|围术期风险|"
        r"麻醉医师签名|医师签名|意识|神志|呼吸系统|呼吸|循环|并发症|恶心呕吐|咽痛|特殊情况|备注)"
        r"\s*[:：]"
    )
    segments = tuple(
        segment.strip()
        for clause in re.split(r"[。；;，,\n]+", text)
        for segment in re.split(r"\s+(?=[^\s:：]+[:：])|(?=" + label + r")", clause)
        if segment.strip()
    )
    return any(
        marker in segment
        # 空值只否定该标签自身；后续未知标签的冒号不能抹掉前面已填的值。
        and not (
            (empty_label := re.search(label + r"[\s_—/\-（）()]*$", segment))
            and marker in empty_label.group(0)
        )
        # 空表单标题不能证明字段已经填写；仍保留“无并发症”等有效阴性。
        and not re.fullmatch(
            r"(?:分级|评估|情况|状态|记录|告知|签名|禁食|禁饮|[\s:：_—/\-（）()])*",
            segment.replace(marker, "", 1),
        )
        and not any(re.search(pattern, segment) for pattern in negative_text_patterns)
        for marker in text_markers
        for segment in segments
    )


def _anesthesia_visit_completeness(
    materials: Luxian0609EvidenceMaterialStore | None,
) -> tuple[str, dict[str, list[str]]]:
    """按已确认的最小口径核对术前、术后麻醉访视必填项。"""

    rows_by_source: dict[str, tuple[Mapping[str, Any], ...]] = {}
    for source_key in ("preane_surveil_record", "postane_surveil_record"):
        rows = _anesthesia_visit_rows(materials, source_key)
        if rows is None:
            return "unavailable", {}
        if not rows:
            return "association_failed", {}
        # 仅当分段行明确共享同一文书/业务 ID 时才允许合并；不同手术事件
        # 没有可靠关联键必须保持资料待核实，不能跨事件拼接字段。
        identity_fields = ("application_id", "anesthesia_id", "surgery_id", "document_id")
        identities = {
            _clean(row.get(field))
            for row in rows
            for field in identity_fields
            if _clean(row.get(field))
        }
        row_identity_sets = [
            {
                _clean(row.get(field))
                for field in identity_fields
                if _clean(row.get(field))
            }
            for row in rows
        ]
        common_identities = set.intersection(*row_identity_sets) if row_identity_sets else set()
        if len(rows) > 1 and not identities:
            return "association_failed", {}
        if len(rows) > 1 and not common_identities:
            return "association_failed", {}
        merged: dict[str, Any] = {}
        for row in sorted(rows, key=lambda item: len(_row_text(item)), reverse=True):
            for key, value in row.items():
                existing = _clean(merged.get(key))
                if (
                    existing
                    and not _STRUCTURED_ABSENT_VALUE_PATTERN.fullmatch(existing)
                ) or not _clean(value):
                    continue
                merged[key] = value
        texts = [_row_text(row) for row in rows if _row_text(row)]
        if texts:
            merged["record_content"] = "；".join(dict.fromkeys(texts))
        rows_by_source[source_key] = (merged,)

    pre = rows_by_source["preane_surveil_record"][0]
    post = rows_by_source["postane_surveil_record"][0]
    # 文书ID在不同来源本应不同；只用同名业务键识别明确事件冲突。
    # 保留无业务键单事件资料的既有语义，不能用A事件术前补B事件术后。
    try:
        anesthesia_rows = tuple(materials.rows("anesthesia_record")) if materials else ()
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
        return "unavailable", {}
    for field in ("application_id", "anesthesia_id", "surgery_id"):
        identities = {
            value for row in (pre, post, *anesthesia_rows)
            if (value := _clean(row.get(field)))
        }
        if len(identities) > 1:
            return "association_failed", {}
    pre_checks = {
        "asa_level": _row_has_any(
            pre,
            structured_fields=("ASA_level", "asa_level"),
            text_markers=("ASA",),
            negative_text_patterns=(
                r"ASA(?:分级|评估)?(?:尚未|未)(?:完成|评估|分级|记录|填写)",
                r"(?:尚未|未|待)(?:完成|进行|行|填写|记录|评估|分级)?\s*ASA(?:分级|评估)?",
                r"(?:无|未见|未作|未行|未进行)\s*ASA(?:分级|评估)?",
                r"ASA(?:分级|评估)?\s*(?:无|未见|未作|未行|未进行)",
            ),
        ),
        "airway_assessment": _row_has_any(
            pre,
            text_markers=("气道",),
            negative_text_patterns=(
                r"气道(?:评估)?(?:尚未|未)(?:完成|评估|进行|记录|填写)",
                r"气道(?:评估)?(?:缺少|缺失|不全|不完整)",
                r"(?:尚未|未|待)(?:完成|进行|行|填写|记录|评估)?\s*气道(?:评估)?",
                r"(?:无|未见|未作|未行|未进行)\s*气道(?:评估)?",
                r"气道(?:评估)?\s*(?:无|未见|未作|未行|未进行)",
            ),
        ),
        "fasting_status": _row_has_any(pre, text_markers=("禁食", "禁饮")),
        "anesthesia_history": _row_has_any(
            pre,
            text_markers=("麻醉史", "麻醉手术史"),
            negative_text_patterns=(
                r"(?:麻醉史|麻醉手术史)(?:尚未|未)(?:询问|记录|评估)",
                r"(?:尚未|未|待)(?:完成|进行|行|询问|记录|评估)?\s*(?:麻醉史|麻醉手术史)",
            ),
        ),
        "risk_discussion": _row_has_any(
            pre,
            text_markers=("风险告知", "麻醉风险", "围术期风险"),
            negative_text_patterns=(
                r"(?:麻醉风险|围术期风险)(?:尚未|未)(?:告知|讨论|评估|记录)",
                r"风险告知(?:尚未|未)(?:完成|进行|记录)",
                r"(?:尚未|未|待)(?:完成|进行|行|告知|讨论|评估|记录)?\s*(?:麻醉风险|围术期风险|风险告知)",
                r"(?:无|未见|未作|未行|未进行)\s*(?:麻醉风险|围术期风险|风险告知)",
                r"(?:麻醉风险|围术期风险|风险告知)\s*(?:无|未见|未作|未行|未进行)",
            ),
        ),
        "anesthetist_signature": _row_has_any(
            pre,
            structured_fields=("anesthetist_sign",),
            text_markers=("医师签名",),
        ),
        "record_time": _minute_signature_state(authoritative_document_time_value(pre)) == "present",
    }
    post_checks = {
        "consciousness_status": _row_has_any(
            post, text_markers=("神志", "意识", "清醒")
        ),
        "respiratory_status": _row_has_any(post, text_markers=("呼吸",)),
        "circulatory_status": _row_has_any(post, text_markers=("循环",)),
        "complication_assessment": _row_has_any(
            post, text_markers=("并发症", "恶心呕吐", "咽痛", "特殊情况")
        ),
        "anesthetist_signature": _row_has_any(
            post,
            structured_fields=("anesthetist_sign",),
            text_markers=("医师签名",),
        ),
        "record_time": _minute_signature_state(authoritative_document_time_value(post)) == "present",
    }
    missing = {
        "preanesthesia_visit": [name for name, present in pre_checks.items() if not present],
        "postanesthesia_visit": [name for name, present in post_checks.items() if not present],
    }
    missing = {source: fields for source, fields in missing.items() if fields}
    return ("incomplete" if missing else "complete"), missing


# 结构化列可能承载模板内容而正文缺失；送检时以“标签：值”并入正文，避免误判未记载。
_VISIT_STRUCTURED_TEXT_FIELDS = {
    "preane_surveil_record": (
        ("condition_summary", "病情摘要"),
        ("planned_anesthesia_method", "拟施麻醉方式"),
        ("ASA_level", "ASA分级"),
    ),
    "postane_surveil_record": (
        ("surgery_name", "手术名称"),
        ("anesthesia_method", "麻醉方式"),
        ("resume_descirption", "恢复情况"),
    ),
}
# 院方口径：术前和术后24小时内须访视（替代基线的术后48小时）。
_POSTANESTHESIA_VISIT_WINDOW_SECONDS = 24 * 3600


def _visit_document_body(row: Mapping[str, Any], source: str) -> Any:
    body = row.get("record_content")
    if body is not None and not isinstance(body, str):
        return body
    structured = [
        f"{label}：{value}"
        for key, label in _VISIT_STRUCTURED_TEXT_FIELDS.get(source, ())
        if (value := _clean(row.get(key))) and not _STRUCTURED_ABSENT_VALUE_PATTERN.fullmatch(value)
    ]
    if body is None and not structured:
        return None
    return "\n".join([*structured, *([body] if body else [])])


def _visit_datetime(value: Any) -> datetime | None:
    from .extended_document.shared import _LX0609_HOSPITAL_TIMEZONE, _parse_datetime

    if isinstance(value, datetime):
        # 带时区的时刻统一换算为医院本地墙钟，与无时区的病历时间可比。
        return value.astimezone(_LX0609_HOSPITAL_TIMEZONE).replace(tzinfo=None) if value.tzinfo else value
    return _parse_datetime(value)


def _surgery_times(
    materials: Luxian0609EvidenceMaterialStore,
) -> tuple[tuple[datetime, datetime], ...] | None:
    """本次住院非局麻手术的 (开始, 结束) 时间；无法可靠取得时返回 None。

    仅使用正式手术记录的实际起止时间；任一份时间不足时保持待核。
    """

    def rows(source_key: str) -> tuple[Mapping[str, Any], ...]:
        try:
            return tuple(materials.rows(source_key))
        except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError):
            return ()

    def first_time(row: Mapping[str, Any], fields: Sequence[str]) -> datetime | None:
        return next((parsed for key in fields if (parsed := _visit_datetime(row.get(key))) is not None), None)

    candidates = (
        ("surgery_record", ("surgery_begin_time", "surgery_begin_datetime"), ("surgery_end_time", "surgery_end_datetime")),
    )
    for source_key, begin_fields, end_fields in candidates:
        surgeries = [
            row for row in rows(source_key)
            if _clean(row.get("anesthesia_method")) not in _LOCAL_ANESTHESIA_VALUES
        ]
        if not surgeries:
            continue
        times = [(first_time(row, begin_fields), first_time(row, end_fields)) for row in surgeries]
        if all(begin is not None and end is not None and begin <= end for begin, end in times):
            return tuple(times)  # type: ignore[arg-type]
    return None


def _surgery_end_times(materials: Luxian0609EvidenceMaterialStore) -> tuple[datetime, ...] | None:
    times = _surgery_times(materials)
    return tuple(end for _begin, end in times) if times else None


def _visit_window_states(
    materials: Luxian0609EvidenceMaterialStore, snapshot: Luxian0609EvidenceSnapshot,
) -> tuple[str, str]:
    """院方口径：每台非局麻手术开始前24小时内须有术前访视、结束后24小时内须有术后访视。"""

    times = _surgery_times(materials)
    if not times:
        return "unknown", "unknown"

    def visit_times(source_key: str) -> list[datetime]:
        return [
            visit_time
            for _ref, row in materials.document_rows(source_key, snapshot=snapshot)
            if (visit_time := _visit_datetime(authoritative_document_time_value(row))) is not None
        ]

    pre_visits, post_visits = visit_times("preane_surveil_record"), visit_times("postane_surveil_record")
    window = _POSTANESTHESIA_VISIT_WINDOW_SECONDS
    pre = all(any(0 <= (begin - visit).total_seconds() <= window for visit in pre_visits) for begin, _end in times)
    post = all(any(0 <= (visit - end).total_seconds() <= window for visit in post_visits) for _begin, end in times)
    return ("present" if pre else "absent"), ("present" if post else "absent")


_RUNNING_ANESTHESIA_ARCHIVE_GRACE_SECONDS = 24 * 3600


def _running_anesthesia_archive_window_not_mature(
    materials: Luxian0609EvidenceMaterialStore | None,
    *,
    uncovered_rows: Sequence[Mapping[str, Any]] | None = None,
) -> bool:
    """仅在 running 场景且存在精确 horizon_datetime 时生效：刚结束手术未满归档窗不误报缺麻醉单。

    多台手术场景下仅检查缺失麻醉单的台次（``uncovered_rows``），避免已归档的早期手术导致新手术被误报。
    """

    if materials is None:
        return False
    try:
        horizon_rows = tuple(materials.rows("evaluation_context.horizon"))
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError):
        return False
    if len(horizon_rows) != 1:
        return False
    horizon_row = horizon_rows[0]
    if str(horizon_row.get("record_scene") or "").strip().lower() != "running":
        return False
    horizon = _visit_datetime(horizon_row.get("horizon_datetime"))
    if horizon is None:
        return False
    if uncovered_rows is not None:
        end_times: list[datetime] = []
        for row in uncovered_rows:
            end_dt = _visit_datetime(
                row.get("surgery_end_time") or row.get("surgery_end_datetime")
            )
            if end_dt is not None:
                end_times.append(end_dt)
    else:
        end_times = list(_surgery_end_times(materials))
    if not end_times:
        return False
    return all(
        0 <= (horizon - end).total_seconds() < _RUNNING_ANESTHESIA_ARCHIVE_GRACE_SECONDS
        or horizon < end
        for end in end_times
    )


def _postanesthesia_window_mature(materials: Luxian0609EvidenceMaterialStore) -> bool | None:
    """评价截止时间是否已过所有手术结束后24小时；无法判断时返回 None。"""

    end_times = _surgery_end_times(materials)
    if not end_times:
        return None
    try:
        horizon_rows = tuple(materials.rows("evaluation_context.horizon"))
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError):
        return None
    if len(horizon_rows) != 1:
        return None
    horizon = _visit_datetime(horizon_rows[0].get("horizon_datetime"))
    if horizon is None:
        horizon_date = _clean(horizon_rows[0].get("horizon_date"))
        try:
            # 仅有日期时按当日零点计，宁可暂不评价也不提前判缺陷。
            horizon = datetime.fromisoformat(horizon_date) if horizon_date else None
        except ValueError:
            horizon = None
    if horizon is None:
        return None
    return all((horizon - end).total_seconds() >= _POSTANESTHESIA_VISIT_WINDOW_SECONDS for end in end_times)


async def _typed_037_controlled_outcome(
    *, outcome: _SurgeryDocumentOutcome, snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore, llm_client: SurgeryDocumentLLMClient | None,
) -> tuple[_SurgeryDocumentOutcome, int, int, int, int, float]:
    if outcome.reason_code not in {"anesthesia_visits_complete", "anesthesia_visit_incomplete"}:
        return outcome, 0, 0, 0, 0, 0.0
    pre_window, post_window = _visit_window_states(materials, snapshot)
    if "unknown" in (pre_window, post_window):
        # 无法取得手术起止时间时不能核对术前/术后24小时内访视，不送模、不作确定结论。
        return _SurgeryDocumentOutcome(outcome.rule_id, "data_gap", "authoritative_time_missing", "program"), 0, 0, 0, 0, 0.0
    documents = []
    reliable: dict[str, dict[str, str]] = {}
    group_keys: dict[str, tuple[str, str]] = {}
    sources = (("preane_surveil_record", "preanesthesia_visit"), ("postane_surveil_record", "postanesthesia_visit"))
    for source, visit in sources:
        for ref, row in materials.document_rows(source, snapshot=snapshot):
            states = {"record_time": "present" if (_minute_signature_state(authoritative_document_time_value(row)) == "present") else "absent"}
            signature = _clean(row.get("anesthetist_sign"))
            if signature and not _STRUCTURED_ABSENT_VALUE_PATTERN.fullmatch(signature):
                states["anesthetist_signature"] = "present"
            if visit == "preanesthesia_visit":
                states["preop_visit_within_24h"] = pre_window
            else:
                states["postop_visit_within_24h"] = post_window
            reliable[ref] = states
            group_keys[ref] = (source, _clean(row.get("document_id")) or _clean(row.get("id")) or ref)
            scope = "source_truncated" if any(row.get(key) is True for key in ("truncated", "content_truncated", "record_content_truncated")) else (
                "source_readiness_unproven" if any(row.get(key) is False for key in ("content_complete", "record_content_complete")) else "")
            documents.append(VisitDocument(ref, source, _visit_document_body(row, source),
                tuple(name for name in _VISIT_FIELDS[visit] if name not in states), scope))
    scope_issue = visit_document_scope_issue(documents)
    if scope_issue:
        return _SurgeryDocumentOutcome(outcome.rule_id, "data_gap", scope_issue, "program"), 0, 0, 0, 0, 0.0
    # 仅明确同一实际文书的分段行可共同取证；业务事件ID不能合并正文。
    groups: dict[tuple[str, str], list[VisitDocument]] = {}
    for doc in documents:
        groups.setdefault(group_keys[doc.document_ref], []).append(doc)
    grouped = []
    for (source, _identity), parts in groups.items():
        ref = parts[0].document_ref
        states = {name: ("present" if any(reliable[part.document_ref].get(name) == "present" for part in parts) else "absent")
            for name in {name for part in parts for name in reliable[part.document_ref]}}
        reliable[ref] = states
        visit = next(visit for key, visit in sources if key == source)
        grouped.append(VisitDocument(ref, source, "\n".join(dict.fromkeys(part.body for part in parts)),
            tuple(name for name in _VISIT_FIELDS[visit] if name not in states)))
    documents = grouped
    extraction = await extract_anesthesia_visit_facts(documents, llm_client)
    metrics = (extraction.llm_call_count, extraction.prompt_tokens, extraction.completion_tokens, extraction.total_tokens, extraction.api_time)
    if extraction.state == "technical_error":
        return _SurgeryDocumentOutcome(outcome.rule_id, "technical_error", extraction.reason_code, "llm"), *metrics
    if extraction.state != "ready":
        return _SurgeryDocumentOutcome(outcome.rule_id, "data_gap", extraction.reason_code, "llm" if extraction.llm_call_count else "program"), *metrics
    states_by_ref = {doc.document_ref: {**reliable[doc.document_ref], **extraction.fields.get(doc.document_ref, {})} for doc in documents}
    has_unknown = any("unknown" in states.values() for states in states_by_ref.values())
    missing = {}
    for source, visit in sources:
        rows = [states_by_ref[doc.document_ref] for doc in documents if doc.source_type == source]
        # 不适用（如未插管时的拔管情况）视同已满足。
        # 每份独立访视须自洽；另一文书的unknown不抹掉已确认的absent，也不充当缺项。
        fields = [name for name in _VISIT_FIELDS[visit] if any(row.get(name) == "absent" for row in rows)]
        if fields:
            missing[visit] = fields
    if not missing and has_unknown:
        return _SurgeryDocumentOutcome(outcome.rule_id, "data_gap", "semantic_extraction_unresolved", "llm"), *metrics
    facts = ({"failure_kind": "anesthesia_visit_incomplete", "performed_anesthesia_confirmed": True, "missing_fields_by_visit": missing}
        if missing else {"verification_kind": "anesthesia_visits_complete", "performed_anesthesia_confirmed": True,
            "checked_sources": [source for source, _ in sources], "checked_fields_by_visit": {visit: list(_VISIT_FIELDS[visit]) for _, visit in sources}})
    return _SurgeryDocumentOutcome(outcome.rule_id, "non_compliant" if missing else "compliant",
        "anesthesia_visit_incomplete" if missing else "anesthesia_visits_complete", "llm" if extraction.llm_call_count else "program", facts), *metrics


def _source_row_count(
    materials: Luxian0609EvidenceMaterialStore | None,
    source_key: str,
) -> int | None:
    if not isinstance(materials, Luxian0609EvidenceMaterialStore):
        return None
    try:
        return len(tuple(materials.rows(source_key)))
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
        return None


def _anesthesia_record_association_state(
    materials: Luxian0609EvidenceMaterialStore | None,
) -> str:
    """多条麻醉记录仅在共享同一业务/文书 ID 时视为同一事件。"""

    if materials is None:
        return "unknown"
    try:
        rows = tuple(materials.rows("anesthesia_record"))
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
        return "unknown"
    if len(rows) <= 1:
        return "unique"
    identity_fields = ("application_id", "anesthesia_id", "surgery_id", "document_id")
    identity_sets = [
        {_clean(row.get(field)) for field in identity_fields if _clean(row.get(field))}
        for row in rows
    ]
    common = set.intersection(*identity_sets) if identity_sets else set()
    return "unique" if common else "ambiguous"


def _anesthesia_surgery_begin_time(row: Mapping[str, Any]) -> tuple[datetime | None, bool]:
    """仅采用结构化或明确标签的手术开始时间，提交时间不证明手术归属。"""
    values = {
        parsed for field in ("surgery_begin_time", "surgery_begin_datetime")
        if (parsed := _visit_datetime(row.get(field))) is not None
    }
    for match in re.finditer(
        r"手术开始时间\s*[:：]\s*(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?)",
        _clean(row.get("record_content")),
    ):
        if (parsed := _visit_datetime(match.group(1))) is not None:
            values.add(parsed)
    return (next(iter(values)), False) if len(values) == 1 else (None, bool(values))


def _anesthesia_row_time_bounds(
    row: Mapping[str, Any], *, include_anesthesia_fields: bool = False,
) -> tuple[datetime | None, datetime | None, bool]:
    """提取手术或麻醉记录的有效时间区间 [start, end] 及冲突标记（严禁自设固定 ±60 分钟容差）。"""
    surg_begin, begin_conflict = _anesthesia_surgery_begin_time(row)
    if begin_conflict:
        return None, None, True
    surg_ends = {
        _visit_datetime(value)
        for key in ("surgery_end_time", "surgery_end_datetime")
        if _clean(value := row.get(key))
    }
    if None in surg_ends or len(surg_ends) > 1:
        return None, None, True
    surg_end = next(iter(surg_ends), None)
    if surg_begin is not None and surg_end is not None and surg_end < surg_begin:
        return None, None, True

    if not include_anesthesia_fields:
        return surg_begin, surg_end, False

    anes_begins = {
        _visit_datetime(value)
        for key in ("anesthesia_begin_time", "anesthesia_begin_datetime")
        if _clean(value := row.get(key))
    }
    anes_ends = {
        _visit_datetime(value)
        for key in ("anesthesia_end_time", "anesthesia_end_datetime")
        if _clean(value := row.get(key))
    }
    if None in anes_begins or len(anes_begins) > 1 or None in anes_ends or len(anes_ends) > 1:
        return None, None, True
    anes_begin = next(iter(anes_begins), None)
    anes_end = next(iter(anes_ends), None)
    if anes_begin is not None and anes_end is not None and anes_end < anes_begin:
        return None, None, True
    # 同一麻醉记录单内：若同时明示手术结束时间与麻醉结束时间，手术结束不得跨日或晚于麻醉结束
    if surg_end is not None and anes_end is not None and surg_end > anes_end:
        return None, None, True

    starts = [t for t in (surg_begin, anes_begin) if t is not None]
    ends = [t for t in (surg_end, anes_end) if t is not None]
    start = min(starts) if starts else None
    end = max(ends) if ends else None
    if start is not None and end is not None and end < start:
        return None, None, True
    return start, end, False


def _procedure_names_conflict(procedure: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """当手术记录与麻醉记录均显式写明术式名称时，拦截明确侧别或部位矛盾。"""
    p_name = _clean(procedure.get("surgery_name") or procedure.get("operation_name"))
    r_name = _clean(record.get("surgery_name") or record.get("operation_name"))
    if not p_name or not r_name:
        return False
    p_norm = re.sub(r"[\s,，。；;：:()（）\-－_]+", "", p_name).lower()
    r_norm = re.sub(r"[\s,，。；;：:()（）\-－_]+", "", r_name).lower()
    if p_norm == r_norm or p_norm in r_norm or r_norm in p_norm:
        return False
    p_left, p_right = ("左" in p_norm and "双" not in p_norm), ("右" in p_norm and "双" not in p_norm)
    r_left, r_right = ("左" in r_norm and "双" not in r_norm), ("右" in r_norm and "双" not in r_norm)
    if (p_left and r_right) or (p_right and r_left):
        return True
    # 共享连续 2 字医学词干则认为可能一致；完全无交集则判术式冲突
    p_bigrams = {p_norm[i : i + 2] for i in range(len(p_norm) - 1)} if len(p_norm) >= 2 else {p_norm}
    r_bigrams = {r_norm[i : i + 2] for i in range(len(r_norm) - 1)} if len(r_norm) >= 2 else {r_norm}
    generic = {"手术", "切除", "修补", "成形", "镜下", "术中", "探查"}
    return not bool((p_bigrams & r_bigrams) - generic)


def _shared_surgery_event_id(procedure: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    return any(
        _clean(record.get(field)) and _clean(record.get(field)) == _clean(procedure.get(field))
        for field in ("surgery_id", "operation_id", "application_id", "anesthesia_id")
    )


def _anesthesia_intervals_reasonably_correspond(
    procedure: Mapping[str, Any],
    record: Mapping[str, Any],
    *,
    has_shared_id: bool = False,
) -> tuple[bool, bool]:
    """H07-1（04-04-03）：移除起止时间零秒差全等强约束，按区间重叠/包含与同日一致性判断对应关系。

    返回 (corresponds, has_conflict)：
    - 双方均有有效时间区间 [s_start, s_end] 与 [a_start, a_end]：区间重叠即合理对应（绝不设固定 ±60 分钟统一容差）；
    - 一方为区间、另一方为单点：单点落入对方区间即合理对应；
    - 双方均为单点：跨日一律冲突；同日精确相等或日期精度(00:00)直接对应；同日不同时刻仅在存在共享手术事件 ID
      或双方显式术式名一致时对应，绝不按条数或最近时间硬配。
    """
    s_start, s_end, s_conf = _anesthesia_row_time_bounds(procedure, include_anesthesia_fields=False)
    a_start, a_end, a_conf = _anesthesia_row_time_bounds(record, include_anesthesia_fields=True)
    if s_conf or a_conf:
        return False, True
    # 核验麻醉单自身明示的手术结束时间：不得早于手术开始时间，也不得与手术记录的手术结束日期跨日冲突
    rec_surg_end = next(
        (
            _visit_datetime(value)
            for key in ("surgery_end_time", "surgery_end_datetime")
            if _clean(value := record.get(key))
        ),
        None,
    )
    if rec_surg_end is not None:
        if s_start is not None and rec_surg_end < s_start:
            return False, True
        if s_end is not None and rec_surg_end.date() != s_end.date():
            return False, True
    if s_start is not None and a_end is not None and a_end < s_start:
        return False, True
    if s_start is None or a_start is None:
        return False, False
    # 若任一方有时间区间，按数学区间相交/点落区间判断（覆盖麻醉早于开台/晚于关腹及手麻记录数分钟录入差）
    if s_end is not None and a_end is not None:
        overlaps = max(s_start, a_start) <= min(s_end, a_end)
        return (True, False) if overlaps else (False, True)
    if s_end is not None:
        in_interval = s_start <= a_start <= s_end
        return (True, False) if in_interval else (False, True)
    if a_end is not None:
        in_interval = a_start <= s_start <= a_end
        return (True, False) if in_interval else (False, True)
    # 双方均仅有开始时刻、无结束时刻
    if s_start.date() != a_start.date():
        return False, True
    if s_start == a_start or s_start.time() == datetime.min.time() or a_start.time() == datetime.min.time():
        return True, False
    p_named = bool(_clean(procedure.get("surgery_name") or procedure.get("operation_name")))
    r_named = bool(_clean(record.get("surgery_name") or record.get("operation_name")))
    if has_shared_id or (p_named and r_named and not _procedure_names_conflict(procedure, record)):
        return True, False
    return False, True


def _anesthesia_conflicts_with_procedure(
    procedure: Mapping[str, Any], record: Mapping[str, Any]
) -> bool:
    """H07-1（04-04-03）：校验手术记录与麻醉记录的键、坐标、术式与时间区间一致性，移除零秒差全等硬约束。"""
    from .exam_order_linkage import scope_coordinates_conflict

    if scope_coordinates_conflict(procedure, record):
        return True
    if conflicting_surgery_keys(procedure, record):
        return True
    if _procedure_names_conflict(procedure, record):
        return True
    has_shared_id = _shared_surgery_event_id(procedure, record)
    corresponds, has_conflict = _anesthesia_intervals_reasonably_correspond(
        procedure, record, has_shared_id=has_shared_id,
    )
    if has_conflict:
        return True
    # 双方均缺起止时间时不判冲突（由上层决定是否允许唯一单台关联）
    if not corresponds:
        s_start, _, _ = _anesthesia_row_time_bounds(procedure, include_anesthesia_fields=False)
        a_start, _, _ = _anesthesia_row_time_bounds(record, include_anesthesia_fields=True)
        if s_start is not None and a_start is not None:
            return True
    return False


def _sample_confirms_local_anesthetic(
    procedure: Mapping[str, Any], record: Mapping[str, Any],
) -> bool:
    """单台局麻另附麻醉单时，要求同一手术时点、无冲突并有独立方式证据。"""
    from ..material_review import submitted_sample_has_sources

    if not submitted_sample_has_sources("surgery_record", "anesthesia_record"):
        return False
    if surgery_document_issue((record,), require_body=True) or _anesthesia_conflicts_with_procedure(procedure, record):
        return False
    begin, _ = _anesthesia_surgery_begin_time(procedure)
    if begin is None or begin != _anesthesia_surgery_begin_time(record)[0]:
        return False
    return _anesthesia_record_method_state(record)[0] == "local"


def _single_anesthesia_record_method(row: Mapping[str, Any]) -> str:
    """提取单份麻醉记录单的唯一明确麻醉方式；缺项或局麻/非局麻冲突返回空串。"""
    state, method = _anesthesia_record_method_state(row)
    return method if state in {"local", "non_local"} else ""


def _typed_038_anesthesia_only_multi_session_outcome(
    *,
    anesthetics: Sequence[Mapping[str, Any]],
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
) -> _SurgeryDocumentOutcome | None:
    """04-04-03 在 surgery_record 为空且存在多份独立麻醉记录单时的严格多台次核验。

    仅在同时满足全部确定性硬边界时放行：
    1. 每份麻醉记录均已通过文书身份、有效性、完整性与正文校验；
    2. 每份麻醉记录均具唯一无冲突手术开始时间，且各份开始时间互不相同（明确指向不同台次）；
    3. 每份麻醉记录均具明确无歧义的麻醉方式；
    4. 按材料核查时，副本中不存在未被上述麻醉记录覆盖的 ``surgery_application`` 或 ``surgery_safecheck_record``。
    """
    rule_id = "LX0609-04-04-03"
    begins: list[datetime] = []
    methods: list[str] = []
    doc_ids: set[str] = set()
    for row in anesthetics:
        begin, conflict = _anesthesia_surgery_begin_time(row)
        if conflict or begin is None:
            return None
        method = _single_anesthesia_record_method(row)
        if not method:
            return None
        begins.append(begin)
        methods.append(method)
        doc_id = _clean(row.get("document_id") or row.get("id"))
        if doc_id:
            doc_ids.add(doc_id)
    if len(set(begins)) != len(anesthetics):
        return None

    from .. import case_material_snapshot as material

    state = material.current()
    if state:
        tables = state.get("tables") or {}
        if tables.get("surgery_application"):
            return None
        begin_set = set(begins)
        for sc in tables.get("surgery_safecheck_record") or ():
            if not isinstance(sc, Mapping):
                return None
            sc_id = _clean(sc.get("document_id") or sc.get("id"))
            if sc_id and sc_id in doc_ids:
                continue
            sc_begin, sc_conflict = _anesthesia_surgery_begin_time(sc)
            if sc_conflict or sc_begin is None or sc_begin not in begin_set:
                return None

    local_flags = [_is_local_anesthesia_method(method) for method in methods]
    refs = _typed_document_refs(
        materials=materials,
        snapshot=snapshot,
        source_key="anesthesia_record",
    )
    if len(set(refs)) != len(anesthetics):
        return None
    if all(local_flags):
        return _SurgeryDocumentOutcome(
            rule_id,
            "not_applicable",
            "local_anesthesia_exception",
            "program",
            fact_refs=refs,
            exact_fact_refs=True,
        )
    return _SurgeryDocumentOutcome(
        rule_id,
        "compliant",
        "anesthesia_record_present",
        "program",
        {
            "verification_kind": "anesthesia_record_present",
            "performed_anesthesia_confirmed": True,
            "checked_sources": ["anesthesia_record"],
        },
        fact_refs=refs,
        exact_fact_refs=True,
    )


def _typed_038_session_outcome(
    materials: Luxian0609EvidenceMaterialStore | None,
) -> _SurgeryDocumentOutcome | None:
    """主控代定口径（2026-10-18，待客户复核），基线038：按台核对麻醉记录。"""
    if materials is None:
        return None
    try:
        rows = tuple(materials.rows("anesthesia_record"))
        master_rows = tuple(
            row for row in materials.rows("surgery_record")
        )
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
        return None
    # 无台次材料或原有单事件路径继续使用原受控麻醉事实；本分支解决逐台覆盖。
    if not master_rows or (len(master_rows) <= 1 and len(rows) <= 1):
        return None
    rule_id = "LX0609-04-04-03"
    groups = group_surgery_rows_by_start("surgery_record", master_rows)
    if groups is None:
        return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
    required: set[int] = set()
    for index, group in enumerate(groups):
        group_states: set[str] = set()
        for row in group:
            srg_state, _ = _surgery_record_method_state(row)
            if srg_state == "conflict":
                return _SurgeryDocumentOutcome(rule_id, "data_gap", "anesthesia_method_unavailable", "program")
            if srg_state in {"local", "non_local"}:
                group_states.add(srg_state)
        if not group_states:
            # H07-1：手术记录结构化麻醉方式缺失时，受控回退至同台 postane_surveil_record.anesthesia_method
            # 或手术经过实质正文抽取（绝不代填空壳麻醉记录单）
            fallback_state, _ = _postane_surveil_fallback_method_for_session(
                procedure_rows=group,
                anesthesia_rows=(),
                materials=materials,
                total_sessions=len(groups),
            )
            if fallback_state == "conflict":
                return _SurgeryDocumentOutcome(rule_id, "data_gap", "anesthesia_method_unavailable", "program")
            if fallback_state in {"local", "non_local"}:
                group_states.add(fallback_state)
            else:
                prose_methods = [
                    m for row in group for m in _extract_substantive_prose_anesthesia_methods(row)
                ]
                if prose_methods:
                    prose_flags = {_is_local_anesthesia_method(m) for m in prose_methods}
                    if len(prose_flags) > 1:
                        return _SurgeryDocumentOutcome(rule_id, "data_gap", "anesthesia_method_unavailable", "program")
                    group_states.add("local" if next(iter(prose_flags)) else "non_local")
        if len(group_states) != 1:
            return _SurgeryDocumentOutcome(rule_id, "data_gap", "anesthesia_method_unavailable", "program")
        if next(iter(group_states)) == "non_local":
            required.add(index)
    if not required:
        # 所有手术记录均声明局麻时，若任意麻醉记录单自身存在方式冲突或声明非局麻，
        # 严格拦截局部麻醉豁免并返回 data_gap，绝不误判为 not_applicable。
        for row in rows:
            rec_state, _ = _anesthesia_record_method_state(row)
            if rec_state in {"conflict", "non_local"}:
                return _SurgeryDocumentOutcome(rule_id, "data_gap", "anesthesia_method_unavailable", "program")
        return _SurgeryDocumentOutcome(rule_id, "not_applicable", "local_anesthesia_exception", "program")
    begins = [_anesthesia_surgery_begin_time(group[0])[0] for group in groups]
    if any(begin is None for begin in begins):
        return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
    covered: set[int] = set()
    for row in rows:
        begin, time_conflict = _anesthesia_surgery_begin_time(row)
        a_start, a_end, a_bounds_conflict = _anesthesia_row_time_bounds(row, include_anesthesia_fields=True)
        if time_conflict or a_bounds_conflict:
            return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
        # 麻醉单自身结构化与正文方式（或正文多标签）冲突时直接失败关闭。
        rec_state, _ = _anesthesia_record_method_state(row)
        if rec_state == "conflict":
            return _SurgeryDocumentOutcome(rule_id, "data_gap", "anesthesia_method_unavailable", "program")
        candidates: set[int] = set()
        for index, group in enumerate(groups):
            business_match = any(
                _shared_surgery_event_id(component, row)
                for component in group
            )
            event_begin = begins[index]
            exact_or_date_match = begin is not None and (
                begin == event_begin
                or (
                    event_begin.time() == datetime.min.time()
                    and begin.date() == event_begin.date()
                    and sum(value.date() == begin.date() for value in begins) == 1
                )
            )
            interval_corresponds = any(
                _anesthesia_intervals_reasonably_correspond(
                    component, row, has_shared_id=business_match
                )[0]
                and not _anesthesia_conflicts_with_procedure(component, row)
                for component in group
            )
            time_match = exact_or_date_match or interval_corresponds
            if business_match and (begin is not None or a_start is not None) and not time_match:
                return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
            if business_match or time_match:
                if material_review_active() and all(_anesthesia_conflicts_with_procedure(item, row) for item in group):
                    return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
                # 同一台次手术记录与麻醉单的局麻/非局麻声明相悖时失败关闭，绝不误判。
                if rec_state in {"local", "non_local"} and (rec_state == "local") != (index not in required):
                    return _SurgeryDocumentOutcome(rule_id, "data_gap", "anesthesia_method_unavailable", "program")
                candidates.add(index)
        if len(candidates) == 1:
            covered.update(candidates)
        elif len(groups) == len(rows) == 1 and begin is None and a_start is None:
            # 唯一台次、唯一记录保留既有存在性口径；多份记录仍需各自关联证据。
            covered.add(0)
        elif candidates or (begin is None and a_start is None):
            return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
    missing_indices = required - covered
    missing = bool(missing_indices)
    uncovered_surgery_rows = [
        component
        for idx in sorted(missing_indices)
        for component in groups[idx]
    ]
    if missing and _running_anesthesia_archive_window_not_mature(
        materials, uncovered_rows=uncovered_surgery_rows
    ):
        return _SurgeryDocumentOutcome(
            rule_id, "not_applicable", "evaluation_window_not_mature", "program"
        )
    if missing and material_review_active() and not source_coverage_proven(materials, "anesthesia_record"):
        return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
    kind = "anesthesia_record_missing" if missing else "anesthesia_record_present"
    return _SurgeryDocumentOutcome(
        rule_id, "non_compliant" if missing else "compliant", kind, "program",
        {"failure_kind" if missing else "verification_kind": kind,
         "performed_anesthesia_confirmed": True, "checked_sources": ["anesthesia_record"]},
    )


def _typed_terminal_outcome(
    *,
    rule_id: str,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore | None = None,
) -> _SurgeryDocumentOutcome:
    """typed 迁移首版只做受控事实/来源四态判定，绝不回读旧 payload。"""

    if rule_id == "LX0609-04-01-02":
        plan = _typed_039_prepare(snapshot=snapshot, materials=materials)
        if plan.immediate_outcome is not None:
            return plan.immediate_outcome
        # 同步入口无模型客户端时，不得仅凭关键词放行豁免；返回资料不足待受控模型核实。
        first_refs = tuple(
            dict.fromkeys(
                doc.document_ref
                for candidate in plan.llm_candidates
                for doc in candidate.documents
            )
        )
        return _SurgeryDocumentOutcome(
            rule_id,
            "data_gap",
            "semantic_extraction_unresolved",
            "program",
            fact_refs=first_refs,
            exact_fact_refs=bool(first_refs),
        )

    # 034/035只核对麻醉知情同意书，不依赖麻醉方式；保持它们既有的
    # anesthesia_record 门控。036-038还要依赖方式和手术主表，二者共同
    # 构成受控资料链，查询失败不能被另一个来源掩盖。
    required_source_keys = ["anesthesia_record"]
    if rule_id in {"LX0609-04-04-01", "LX0609-04-04-02", "LX0609-04-04-03"}:
        required_source_keys.append("surgery_record")
    for source_key in required_source_keys:
        blocker = _typed_source_gate(
            rule_id=rule_id,
            source_key=source_key,
            snapshot=snapshot,
        )
        if blocker is not None:
            return blocker
    if rule_id == "LX0609-04-04-03":
        if material_review_active() and materials is not None:
            procedures = tuple(materials.rows("surgery_record"))
            anesthetics = tuple(materials.rows("anesthesia_record"))
            if procedures:
                applicability = resolve_surgery_applicability(
                    snapshot=snapshot, materials=materials, observed_material=True,
                )
                if not applicability.is_performed_surgery:
                    return _SurgeryDocumentOutcome(rule_id, applicability.state, applicability.reason_code, "program")
                # 只有每台已实施手术都明确为单纯局麻时，才无需另取麻醉单。
                # 术式、台次和文书身份已由上面的适用性校验核对。
                paired_local = (
                    len(procedures) == len(anesthetics) == 1
                    and _sample_confirms_local_anesthetic(procedures[0], anesthetics[0])
                )
                if (not anesthetics or paired_local) and all(
                    _clean(row.get("anesthesia_method")) in _LOCAL_ANESTHESIA_VALUES
                    for row in procedures
                ):
                    # 删除 _ANESTHESIA_METHOD_LABEL_PATTERN / partition("下") 正则预拦截；
                    # 后续统一由 verify_anesthesia_method_semantics LLM 核验正文实际麻醉方式。
                    refs = _typed_document_refs(
                        materials=materials, snapshot=snapshot, source_key="surgery_record",
                    )
                    if paired_local:
                        refs += _typed_document_refs(
                            materials=materials, snapshot=snapshot, source_key="anesthesia_record",
                        )
                    if len(set(refs)) == len(procedures) + len(anesthetics):
                        return _SurgeryDocumentOutcome(
                            rule_id, "not_applicable", "local_anesthesia_exception", "program",
                            fact_refs=refs, exact_fact_refs=True,
                        )
            if not procedures and not anesthetics:
                from .perioperative_trigger_absence import (
                    assess_perioperative_trigger_candidates,
                    collect_perioperative_affirmative_refs,
                    is_verified_non_local_anesthesia_absent,
                )
                if is_verified_non_local_anesthesia_absent(snapshot, materials):
                    aff_refs = collect_perioperative_affirmative_refs(
                        snapshot, materials, rule_id=rule_id
                    )
                    if aff_refs:
                        return _SurgeryDocumentOutcome(
                            rule_id, "not_applicable", "performed_anesthesia_absent", "program",
                            fact_refs=aff_refs, exact_fact_refs=True, affirmative_applicability=True,
                        )
                    if not (
                        materials.permits_absence("surgery_record")
                        and materials.permits_absence("anesthesia_record")
                    ):
                        return _SurgeryDocumentOutcome(rule_id, "data_gap", "source_empty", "program")
                    return _SurgeryDocumentOutcome(rule_id, "not_applicable", "performed_anesthesia_absent", "program")
                if assess_perioperative_trigger_candidates(snapshot=snapshot).has_truncated_narrative:
                    return _SurgeryDocumentOutcome(rule_id, "data_gap", "source_truncated", "program")
            from .surgery_applicability import surgery_document_issue_detail

            issue, _detail_kind = surgery_document_issue_detail(anesthetics, require_body=True)
            if issue and not (
                _detail_kind == "source_empty"
                and procedures
                and source_coverage_proven(materials, "anesthesia_record")
            ):
                return _SurgeryDocumentOutcome(rule_id, "data_gap", issue, "program")
            if len(procedures) == len(anesthetics) == 1:
                procedure, record = procedures[0], anesthetics[0]
                if _anesthesia_conflicts_with_procedure(procedure, record):
                    return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
            if not procedures and len(anesthetics) >= 2:
                multi_outcome = _typed_038_anesthesia_only_multi_session_outcome(
                    anesthetics=anesthetics,
                    snapshot=snapshot,
                    materials=materials,
                )
                if multi_outcome is not None:
                    return multi_outcome
        if not material_review_active() and materials is not None:
            try:
                single_procedures = tuple(materials.rows("surgery_record"))
                single_anesthetics = tuple(materials.rows("anesthesia_record"))
            except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
                single_procedures, single_anesthetics = (), ()
            if (
                len(single_procedures) == 1
                and len(single_anesthetics) == 1
                and _anesthesia_conflicts_with_procedure(single_procedures[0], single_anesthetics[0])
            ):
                return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
        session_outcome = _typed_038_session_outcome(materials)
        if session_outcome is not None:
            return session_outcome
    anesthesia_state, anesthesia_method, anesthesia_trigger_source = (
        _typed_anesthesia_trigger(snapshot, materials)
    )
    if anesthesia_state == "absent":
        if material_review_active() and materials is not None:
            from .perioperative_trigger_absence import (
                collect_perioperative_affirmative_refs,
                is_verified_non_local_anesthesia_absent,
            )
            if is_verified_non_local_anesthesia_absent(snapshot, materials):
                aff_refs = collect_perioperative_affirmative_refs(
                    snapshot, materials, rule_id=rule_id
                )
                if aff_refs:
                    return _SurgeryDocumentOutcome(
                        rule_id, "not_applicable", "performed_anesthesia_absent", "program",
                        fact_refs=aff_refs, exact_fact_refs=True, affirmative_applicability=True,
                    )
                if not (
                    materials.permits_absence("surgery_record")
                    and materials.permits_absence("anesthesia_record")
                ):
                    return _SurgeryDocumentOutcome(rule_id, "data_gap", "source_empty", "program")
        return _SurgeryDocumentOutcome(
            rule_id, "not_applicable", "performed_anesthesia_absent", "program"
        )
    if anesthesia_state != "present":
        return _SurgeryDocumentOutcome(
            rule_id, "data_gap", "performed_anesthesia_fact_unavailable", "program"
        )
    if _anesthesia_record_association_state(materials) == "ambiguous":
        return _SurgeryDocumentOutcome(rule_id, "data_gap", "association_failed", "program")
    is_local = _is_local_anesthesia_method(anesthesia_method)
    if rule_id in {"LX0609-04-04-01", "LX0609-04-04-02", "LX0609-04-04-03"}:
        if is_local:
            return _SurgeryDocumentOutcome(
                rule_id, "not_applicable", "local_anesthesia_exception", "program"
            )
        if not anesthesia_method and not (
            rule_id == "LX0609-04-04-03" and anesthesia_trigger_source == "anesthesia_record"
        ):
            return _SurgeryDocumentOutcome(
                rule_id, "data_gap", "anesthesia_method_unavailable", "program",
            )

    if rule_id in _ANESTHESIA_CONSENT_RULE_IDS:
        blocker = _typed_source_gate(
            rule_id=rule_id,
            source_key="consent_form",
            snapshot=snapshot,
        )
        if blocker is not None:
            return blocker
        if _typed_observation_state(snapshot, "consent_form") == "empty":
            if rule_id == "LX0609-11-02-02":
                return _SurgeryDocumentOutcome(
                    rule_id, "not_applicable", "anesthesia_consent_absent", "program"
                )
            facts = _with_trigger_document_id(
                {
                    "failure_kind": "anesthesia_consent_missing",
                    "performed_anesthesia_confirmed": True,
                    "consent_state": "missing",
                    "checked_sources": ["consent_form"],
                },
                materials=materials,
                source_keys=(anesthesia_trigger_source,),
            )
            return _SurgeryDocumentOutcome(
                rule_id,
                "non_compliant",
                "anesthesia_consent_missing",
                "program",
                facts,
            )
        consent_rows = _anesthesia_consent_rows(materials)
        if consent_rows is None:
            return _SurgeryDocumentOutcome(
                rule_id, "data_gap", "required_field_missing", "program"
            )
        if not consent_rows:
            if rule_id == "LX0609-11-02-02":
                return _SurgeryDocumentOutcome(
                    rule_id, "not_applicable", "anesthesia_consent_absent", "program"
                )
            return _SurgeryDocumentOutcome(
                rule_id,
                "non_compliant",
                "anesthesia_consent_missing",
                "program",
                {
                    "failure_kind": "anesthesia_consent_missing",
                    "performed_anesthesia_confirmed": True,
                    "consent_state": "missing",
                    "checked_sources": ["consent_form"],
                },
            )
        if rule_id == "LX0609-11-02-01":
            return _SurgeryDocumentOutcome(
                rule_id,
                "compliant",
                "anesthesia_consent_present",
                "program",
                {
                    "verification_kind": "anesthesia_consent_present",
                    "performed_anesthesia_confirmed": True,
                    "checked_sources": ["consent_form"],
                },
            )
        completeness, missing_fields = _anesthesia_consent_completeness(consent_rows)
        if completeness == "association_failed":
            return _SurgeryDocumentOutcome(
                rule_id, "data_gap", "association_failed", "program"
            )
        if completeness == "complete":
            return _SurgeryDocumentOutcome(
                rule_id,
                "compliant",
                "anesthesia_consent_complete",
                "program",
                {
                    "verification_kind": "anesthesia_consent_complete",
                    "performed_anesthesia_confirmed": True,
                    "checked_fields": [
                        "patient_signature",
                        "physician_signature",
                        "patient_signature_time",
                        "physician_signature_time",
                    ],
                },
            )
        return _SurgeryDocumentOutcome(
            rule_id,
            "non_compliant",
            "anesthesia_consent_incomplete",
            "program",
            {
                "failure_kind": "anesthesia_consent_incomplete",
                "performed_anesthesia_confirmed": True,
                "missing_fields": missing_fields,
            },
        )

    if rule_id in _ANESTHESIA_VISIT_RULE_IDS:
        typed_visit_sources = (
            "preane_surveil_record",
            "postane_surveil_record",
        )
        for source_key in typed_visit_sources:
            blocker = _typed_source_gate(
                rule_id=rule_id,
                source_key=source_key,
                snapshot=snapshot,
            )
            if blocker is not None:
                return blocker
        missing_visit_sources = tuple(
            source_key
            for source_key in typed_visit_sources
            if _typed_observation_state(snapshot, source_key) == "empty"
        )
        if missing_visit_sources == ("postane_surveil_record",) and _postanesthesia_window_mature(materials) is False:
            # 只缺术后访视且手术结束尚未满24小时：访视时限未到，不提前判缺失。
            return _SurgeryDocumentOutcome(rule_id, "not_applicable", "evaluation_window_not_mature", "program")
        if missing_visit_sources:
            facts = _with_trigger_document_id(
                {
                    "failure_kind": "anesthesia_visit_missing",
                    "performed_anesthesia_confirmed": True,
                    "missing_visit_sources": list(missing_visit_sources),
                },
                materials=materials,
                source_keys=(anesthesia_trigger_source,),
            )
            if rule_id == "LX0609-04-04-02":
                # 037 同时核对术前、术后访视的完整性。来源查询已经完成、且
                # 已确认实施非局部麻醉时，任一访视缺失就是本规则的明确缺陷；
                # 036 的存在性检查不能把 037 的缺失改写成“不适用”。
                return _SurgeryDocumentOutcome(
                    rule_id,
                    "non_compliant",
                    "anesthesia_visit_missing",
                    "program",
                    facts,
                )
            return _SurgeryDocumentOutcome(
                rule_id,
                "non_compliant",
                "anesthesia_visit_missing",
                "program",
                facts,
            )
        if rule_id == "LX0609-04-04-01":
            return _SurgeryDocumentOutcome(
                rule_id,
                "compliant",
                "anesthesia_visits_present",
                "program",
                {
                    "verification_kind": "anesthesia_visits_present",
                    "performed_anesthesia_confirmed": True,
                    "checked_sources": list(typed_visit_sources),
                },
            )
        completeness, missing_fields = _anesthesia_visit_completeness(materials)
        if completeness == "unavailable":
            return _SurgeryDocumentOutcome(
                rule_id, "data_gap", "required_field_missing", "program"
            )
        if completeness == "association_failed":
            return _SurgeryDocumentOutcome(
                rule_id, "data_gap", "association_failed", "program"
            )
        if completeness == "incomplete":
            return _SurgeryDocumentOutcome(
                rule_id,
                "non_compliant",
                "anesthesia_visit_incomplete",
                "program",
                {
                    "failure_kind": "anesthesia_visit_incomplete",
                    "performed_anesthesia_confirmed": True,
                    "missing_fields_by_visit": missing_fields,
                },
            )
        return _SurgeryDocumentOutcome(
            rule_id,
            "compliant",
            "anesthesia_visits_complete",
            "program",
            {
                "verification_kind": "anesthesia_visits_complete",
                "performed_anesthesia_confirmed": True,
                "checked_sources": list(typed_visit_sources),
                "checked_fields_by_visit": {
                    "preanesthesia_visit": [
                        "asa_level",
                        "airway_assessment",
                        "fasting_status",
                        "anesthesia_history",
                        "risk_discussion",
                        "anesthetist_signature",
                        "record_time",
                    ],
                    "postanesthesia_visit": [
                        "consciousness_status",
                        "respiratory_status",
                        "circulatory_status",
                        "complication_assessment",
                        "anesthetist_signature",
                        "record_time",
                    ],
                },
            },
        )

    # 038只判麻醉记录单存在；具体字段规范不在该客户质控点范围。
    anesthesia_record_state = _typed_observation_state(snapshot, "anesthesia_record")
    if anesthesia_record_state == "available":
        return _SurgeryDocumentOutcome(
            rule_id,
            "compliant",
            "anesthesia_record_present",
            "program",
            {
                "verification_kind": "anesthesia_record_present",
                "performed_anesthesia_confirmed": True,
                "checked_sources": ["anesthesia_record"],
            },
        )
    if (
        anesthesia_record_state == "empty"
        and anesthesia_trigger_source == "surgery_record"
        and anesthesia_method
        and not is_local
    ):
        if _running_anesthesia_archive_window_not_mature(materials):
            return _SurgeryDocumentOutcome(
                rule_id,
                "not_applicable",
                "evaluation_window_not_mature",
                "program",
            )
        return _SurgeryDocumentOutcome(
            rule_id,
            "non_compliant",
            "anesthesia_record_missing",
            "program",
            {
                "failure_kind": "anesthesia_record_missing",
                "performed_anesthesia_confirmed": True,
                "checked_sources": ["anesthesia_record"],
            },
        )
    if anesthesia_record_state == "empty":
        return _SurgeryDocumentOutcome(
            rule_id, "not_applicable", "qualified_nonlocal_anesthesia_absent", "program"
        )
    return _SurgeryDocumentOutcome(
        rule_id, "data_gap", "anesthesia_record_fact_conflict", "program"
    )


def _clean_presurg_body(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    if not candidate or candidate.casefold() in _PRESURG_PLACEHOLDER_VALUES:
        return ""
    return candidate


async def _associate_presurg_summaries_to_surgeries_with_fallback(
    *,
    summary_rows: Sequence[Mapping[str, Any]],
    materials: Luxian0609EvidenceMaterialStore,
    llm_client: SurgeryDocumentLLMClient | None = None,
) -> tuple[tuple[int, int] | None, int, int, int, int, float]:
    """逐台关联非空术前小结；全部已实施手术已被术前小结覆盖时，对冗余伴随副本走快路径+兜底 LLM 核验。"""
    from .preop_summary_companion_matching import (
        verify_unmatched_preop_summaries_match_covered_events,
    )

    events, _reason = build_surgery_document_events(materials)
    if not events:
        return None, 0, 0, 0, 0, 0.0
    matched_by_event: dict[int, list[Mapping[str, Any]]] = {}
    unmatched_rows: list[Mapping[str, Any]] = []
    for row in summary_rows:
        if not _clean_presurg_body(row.get("record_content")):
            continue
        association = associate_preop_document_to_surgery_event(
            events=events,
            procedure_name=summary_surgery_name_from_row(row),
            record_time=_visit_datetime(authoritative_document_time_value(row)),
            planned_surgery_time=summary_planned_surgery_time_from_row(row),
        )
        if association.state == "matched" and association.event_index is not None:
            matched_by_event.setdefault(association.event_index, []).append(row)
        else:
            unmatched_rows.append(row)
    if not unmatched_rows:
        return ((len(events), len(matched_by_event)) if matched_by_event else None), 0, 0, 0, 0, 0.0
    if len(matched_by_event) < len(events):
        # 仍有台次未被术前小结覆盖（例如术后补写或无时间多台歧义），严禁放宽。
        return None, 0, 0, 0, 0, 0.0
    resolution = await verify_unmatched_preop_summaries_match_covered_events(
        events=events,
        matched_rows_by_event=matched_by_event,
        unmatched_rows=unmatched_rows,
        llm_client=llm_client,
    )
    if resolution.all_confirmed_companions:
        return (
            (len(events), len(matched_by_event)),
            resolution.llm_call_count,
            resolution.prompt_tokens,
            resolution.completion_tokens,
            resolution.total_tokens,
            resolution.api_time,
        )
    return (
        None,
        resolution.llm_call_count,
        resolution.prompt_tokens,
        resolution.completion_tokens,
        resolution.total_tokens,
        resolution.api_time,
    )


def _associate_presurg_summaries_to_surgeries(
    *,
    summary_rows: Sequence[Mapping[str, Any]],
    materials: Luxian0609EvidenceMaterialStore,
) -> tuple[int, int] | None:
    """主控代定口径（2026-10-18，待客户复核），基线029：逐台关联非空小结。"""
    events, _reason = build_surgery_document_events(materials)
    if not events:
        return None
    covered: set[int] = set()
    for row in summary_rows:
        if not _clean_presurg_body(row.get("record_content")):
            continue
        association = associate_preop_document_to_surgery_event(
            events=events, procedure_name=summary_surgery_name_from_row(row),
            record_time=_visit_datetime(authoritative_document_time_value(row)),
            planned_surgery_time=summary_planned_surgery_time_from_row(row),
        )
        if association.state != "matched" or association.event_index is None:
            return None
        covered.add(association.event_index)
    return (len(events), len(covered)) if covered else None


def _typed_029_order_trigger(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
) -> tuple[str, tuple[str, ...]]:
    """按 Planner 声明的医嘱 alternative 读取029触发事实。"""

    planned_rule = PlannedRule.for_rule_id("LX0609-04-01-01")
    order_requirement = next(
        requirement
        for requirement in planned_rule.trigger_requirements
        if requirement.fact_type == "current_visit_surgery_order_confirmed"
    )
    order_facts = tuple(
        fact
        for fact in snapshot.facts
        if fact.fact_type == order_requirement.fact_type
        and fact.source_key in order_requirement.allowed_source_keys
        and fact.trigger_scope.value == order_requirement.trigger_scope
        and fact.current_visit_relevance.value
        == order_requirement.current_visit_relevance
    )
    positive_facts = tuple(
        fact
        for fact in order_facts
        if fact.assertion is Assertion.AFFIRMED
        and fact.event_status.value in order_requirement.allowed_event_statuses
    )
    if positive_facts:
        # FactV2 只表达来源整体状态；逐条阳性医嘱由 provider 的同一严格谓词
        # 在冻结材料中选择，再交给公共证据投影还原真实医嘱 ID。
        try:
            observation = next(
                (
                    item
                    for item in snapshot.observations
                    if item.source_key == "inpat_nondrug_order"
                ),
                None,
            )
            if observation is None:
                return "data_gap", ()
            document_rows = materials.document_rows(
                "inpat_nondrug_order", snapshot=snapshot
            )
            assertion, selected_ids = classify_current_visit_surgery_order_rows(
                rows=tuple(row for _, row in document_rows),
                completeness=observation.completeness,
            )
            if assertion != "affirmed":
                return "data_gap", ()
            selected_id_set = set(selected_ids)
            selected_refs = tuple(
                document_ref
                for document_ref, row in document_rows
                if next(
                    (
                        str(row.get(field) or "").strip()
                        for field in ("order_id", "document_id", "id")
                        if str(row.get(field) or "").strip()
                    ),
                    "",
                )
                in selected_id_set
            )
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated, ValueError):
            selected_refs = ()
        # Fact ref proves Planner-contract applicability; material refs are the sole
        # customer-document coordinate input. The former intentionally has no ID.
        return "applicable", tuple(
            sorted({*(fact.fact_id for fact in positive_facts), *selected_refs})
        )

    observation = next(
        (
            item
            for item in snapshot.observations
            if item.source_key == "inpat_nondrug_order"
        ),
        None,
    )
    if observation is None:
        return "data_gap", ()
    if observation.query_state is QueryStatus.ERROR:
        return "technical_error", ()
    if (
        observation.query_state is QueryStatus.UNAVAILABLE
        or observation.completeness is not SourceCompleteness.COMPLETE
    ):
        return "data_gap", ()
    if any(fact.assertion is Assertion.UNCERTAIN for fact in order_facts):
        return "data_gap", ()
    if observation.query_state is QueryStatus.EMPTY or any(
        fact.assertion is Assertion.NEGATED for fact in order_facts
    ):
        return "not_applicable", ()
    return "data_gap", ()


def _typed_document_refs(
    *,
    materials: Luxian0609EvidenceMaterialStore,
    snapshot: Luxian0609EvidenceSnapshot,
    source_key: str,
) -> tuple[str, ...]:
    """复用公共材料投影返回本次已核验的文书坐标。"""

    try:
        return tuple(
            document_ref
            for document_ref, _ in materials.document_rows(
                source_key, snapshot=snapshot
            )
        )
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated, ValueError):
        return ()


def _typed_precise_source_refs(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    source_keys: Sequence[str],
) -> tuple[str, ...]:
    """只绑定本次结论实际使用的事实与逐行材料，不回退到全来源快照。"""

    selected_keys = frozenset(source_keys)
    refs = [
        fact.fact_id
        for fact in snapshot.facts
        if fact.source_key in selected_keys
    ]
    for source_key in source_keys:
        refs.extend(
            _typed_document_refs(
                materials=materials,
                snapshot=snapshot,
                source_key=source_key,
            )
        )
    return tuple(dict.fromkeys(refs))


def _typed_precise_terminal_refs(
    *,
    outcome: _SurgeryDocumentOutcome,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
) -> tuple[str, ...]:
    """按规则已使用的触发和目标资料选择证据，绝不由下游补全来源。"""

    if outcome.exact_fact_refs:
        return outcome.fact_refs
    rule_id = outcome.rule_id
    if rule_id == "LX0609-04-01-01":
        facts = outcome.customer_display_facts or {}
        source_keys: list[str] = []
        # 医嘱触发的阳性行已在 outcome.fact_refs 中，不能追加整表无关医嘱。
        if facts.get("surgery_trigger_kind") == "performed_surgery":
            source_keys.extend(
                source_key
                for source_key in ("surgery_record",)
                if _typed_fact_state(
                    snapshot,
                    fact_types=_SURGERY_FACT_TYPES,
                    source_key=source_key,
                )[0]
                == "present"
            )
        if _typed_observation_state(snapshot, "presurg_summary") != "empty":
            source_keys.append("presurg_summary")
        refs = tuple(
            dict.fromkeys(
                (
                    *outcome.fact_refs,
                    *_typed_precise_source_refs(
                        snapshot=snapshot,
                        materials=materials,
                        source_keys=source_keys,
                    ),
                )
            )
        )
        if refs or outcome.status != "not_applicable":
            return refs
        # 没有手术医嘱且未实施手术时，只有来源级的明确空结果可证明不适用；
        # 仍限定为本规则实际使用的三类触发来源。
        return tuple(
            observation.snapshot_ref.removeprefix("sha256:")
            for observation in snapshot.observations
            if observation.source_key
            in {"inpat_nondrug_order", "surgery_record"}
        )

    if rule_id in {"LX0609-11-02-01", "LX0609-11-02-02", "LX0609-04-04-01", "LX0609-04-04-02"}:
        _state, _method, trigger_source = _typed_anesthesia_trigger(snapshot, materials)
        source_keys = [trigger_source] if trigger_source else []
        if rule_id in {"LX0609-11-02-01", "LX0609-11-02-02"}:
            if _typed_observation_state(snapshot, "consent_form") != "empty":
                source_keys.append("consent_form")
        else:
            source_keys.extend(
                source_key
                for source_key in ("preane_surveil_record", "postane_surveil_record")
                if _typed_observation_state(snapshot, source_key) != "empty"
            )
        return _typed_precise_source_refs(
            snapshot=snapshot, materials=materials, source_keys=source_keys
        )

    if rule_id == "LX0609-04-04-03":
        source_keys = (
            ("anesthesia_record",)
            if outcome.reason_code == "anesthesia_record_present"
            else ("surgery_record",)
        )
        return _typed_precise_source_refs(
            snapshot=snapshot, materials=materials, source_keys=source_keys
        )

    if rule_id == "LX0609-04-01-02":
        if outcome.fact_refs:
            return outcome.fact_refs
        source_keys = [
            source_key
            for source_key in ("surgery_record",)
            if _typed_fact_state(
                snapshot,
                fact_types=_SURGERY_FACT_TYPES,
                source_key=source_key,
            )[0]
            == "present"
        ]
        for source_key in ("rescue_record", "presurg_discussion"):
            if _typed_observation_state(snapshot, source_key) != "empty":
                source_keys.append(source_key)
        return _typed_precise_source_refs(
            snapshot=snapshot, materials=materials, source_keys=source_keys
        )
    return outcome.fact_refs


def _typed_029_trigger_display_facts(*, performed_triggered: bool) -> dict[str, object]:
    """仅把实际触发来源投影为展示事实，禁止医嘱触发伪称已实施。"""

    if performed_triggered:
        return {
            "surgery_trigger_kind": "performed_surgery",
            "performed_surgery_confirmed": True,
        }
    return {
        "surgery_trigger_kind": "surgery_order",
        "surgery_order_confirmed": True,
    }


_SUPPLEMENT_NON_SURGERY_ENDOSCOPY_NAMES = frozenset({
    "纤维支气管镜下肺活检",
    "纤维支气管镜肺活检",
    "支气管镜下肺活检",
    "电子支气管镜下肺活检",
})


def _only_endoscopic_procedures(materials: Luxian0609EvidenceMaterialStore) -> bool:
    """使用官方手术/操作目录（及精确诊断性内镜活检补充名录）判定纯非手术内镜操作，删除脆弱正则预拦截。"""
    try:
        rows = materials.rows("surgery_record")
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated, KeyError, ValueError):
        return False
    if not rows:
        return False
    for row in rows:
        state = catalog_surgery_state(row)
        if state is False:
            continue
        if state is True:
            return False
        name = _clean(row.get("surgery_name") or row.get("operation_name") or row.get("procedure_name"))
        if name not in _SUPPLEMENT_NON_SURGERY_ENDOSCOPY_NAMES:
            return False
    return True


def _typed_029_order_only_gate(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    performed_triggered: bool,
    fact_refs: tuple[str, ...],
) -> _SurgeryDocumentOutcome | None:
    """仅凭手术医嘱触发、准备判缺术前小结时，先确认手术已到期或已实施。

    用户口径（2026-11-08）：只有未来手术计划且无已实施证据时按尚未到期处理；计划时间
    已过但实施情况未知时保留未决，不认定已实施也不放行。已实施手术沿用既有合同。
    与 030 共用同一医嘱义务门控，不从文本推定实施。
    """
    if performed_triggered:
        return None
    gate = _surgery_order_obligation(snapshot=snapshot, materials=materials)
    if gate is None:
        return None
    status, reason = gate
    if status == "data_gap" and reason not in {"candidate_scope_incomplete", "association_failed"}:
        # 评价终点或计划时间无法确定、未见实施证据：统一为“手术实施情况待确认”，
        # 不沿用描述已实施手术缺时间的原因，避免客户文案误称已实施。
        reason = "source_readiness_unproven"
    return _SurgeryDocumentOutcome("LX0609-04-01-01", status, reason, "program", None, fact_refs)


async def _typed_029_outcome(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    llm_client: SurgeryDocumentLLMClient | None = None,
) -> tuple[_SurgeryDocumentOutcome, int, int, int, int, float]:
    """029：确认手术事件覆盖后，核对每台手术的术前小结存在性。"""

    order_state, order_refs = _typed_029_order_trigger(
        snapshot=snapshot,
        materials=materials,
    )
    observed = material_review_active()
    performed_applicability = resolve_surgery_applicability(
        snapshot=snapshot,
        materials=materials,
        observed_material=observed,
    )
    # #08 B：仅存在明确取消且未实施的手术医嘱时，区分：
    # 1) 开具后立即撤销且未进入正式术前准备 -> not_applicable；
    # 2) 已进入正式术前准备并达到书写义务时点后取消 -> 仍需核查术前小结；
    # 3) 无法确定取消时间及准备阶段 -> data_gap（严禁自行发明“提前一天”硬期限）。
    # 若同住院存在其他已实施手术，evaluate_cancelled_surgery_04_01_01_state 返回 None，绝不连带排除。
    from .perioperative_trigger_absence import evaluate_cancelled_surgery_04_01_01_state

    cancelled_after_preop_prep = False
    cancelled_029 = (
        None
        if order_state == "technical_error"
        else evaluate_cancelled_surgery_04_01_01_state(snapshot, materials)
    )
    if cancelled_029 is not None:
        cancel_status, cancel_reason = cancelled_029
        if not order_refs and materials.has_source("inpat_nondrug_order"):
            try:
                order_refs = tuple(
                    ref
                    for ref, row in materials.document_rows("inpat_nondrug_order", snapshot=snapshot)
                    if _clean(row.get("order_type")) == "手术"
                )
            except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError, ValueError):
                pass
        if cancel_status == "not_applicable":
            return (
                _SurgeryDocumentOutcome(
                    "LX0609-04-01-01", "not_applicable", "performed_surgery_absent", "program",
                    fact_refs=order_refs,
                    exact_fact_refs=bool(order_refs),
                    affirmative_applicability=bool(order_refs),
                ),
                0, 0, 0, 0, 0.0,
            )
        if cancel_status == "data_gap":
            return (
                _SurgeryDocumentOutcome(
                    "LX0609-04-01-01", "data_gap", cancel_reason, "program",
                    fact_refs=order_refs,
                ),
                0, 0, 0, 0, 0.0,
            )
        # cancel_status == "applicable"：已进入正式术前准备并达到书写义务时点，继续核查 presurg_summary
        order_state = "applicable"
        cancelled_after_preop_prep = True

    # 术前小结的适用条件包括有效手术医嘱。只有医嘱时可确认已见小结，但不推断实施或缺陷。
    if (
        observed
        and not cancelled_after_preop_prep
        and not performed_applicability.is_performed_surgery
        and order_state != "technical_error"
        and (
            order_state != "applicable"
            or performed_applicability.reason_code not in {"source_empty", "source_unavailable"}
        )
    ):
        if performed_applicability.state == "not_applicable":
            from .perioperative_trigger_absence import (
                collect_perioperative_affirmative_refs,
                is_verified_non_surgical_visit,
            )
            if is_verified_non_surgical_visit(snapshot, materials):
                aff_refs = collect_perioperative_affirmative_refs(
                    snapshot, materials, rule_id="LX0609-04-01-01"
                )
                if aff_refs:
                    return (
                        _SurgeryDocumentOutcome(
                            "LX0609-04-01-01", "not_applicable", "performed_surgery_absent", "program",
                            fact_refs=aff_refs, exact_fact_refs=True, affirmative_applicability=True,
                        ),
                        0, 0, 0, 0, 0.0,
                    )
                if not materials.permits_absence("surgery_record"):
                    return (
                        _SurgeryDocumentOutcome(
                            "LX0609-04-01-01", "data_gap", "source_empty", "program", fact_refs=order_refs,
                        ),
                        0, 0, 0, 0, 0.0,
                    )
        gap_reason = performed_applicability.reason_code
        if performed_applicability.state == "data_gap" and gap_reason == "source_empty":
            from .perioperative_trigger_absence import assess_perioperative_trigger_candidates
            if assess_perioperative_trigger_candidates(snapshot=snapshot).has_truncated_narrative:
                gap_reason = "source_truncated"
        return (_SurgeryDocumentOutcome(
            "LX0609-04-01-01", performed_applicability.state,
            gap_reason, "program", fact_refs=order_refs,
        ), 0, 0, 0, 0, 0.0)
    if _only_endoscopic_procedures(materials) and (
        endoscopic_refs := _typed_document_refs(
            materials=materials, snapshot=snapshot, source_key="surgery_record"
        )
    ):
        # 纯内镜例外仍依赖整体覆盖：眼前的记录不能排除另一台正式手术或额外医嘱。
        # 同批记录派生的聚合事实只说明存在实施时间，不证明另一台手术。
        independent_surgery_refs = tuple(
            fact.fact_id
            for fact in snapshot.facts
            if fact.fact_id in performed_applicability.evidence_refs
            and (fact.source_document_id or fact.extractor_version != "snapshot-provider-surgery-record-v1")
        )
        order_source_refs = tuple(
            item.snapshot_ref.removeprefix("sha256:")
            for item in snapshot.observations
            if item.source_key == "inpat_nondrug_order"
        )
        if order_state == "technical_error":
            status, reason = "technical_error", "source_query_error"
        elif (
            order_state == "not_applicable"
            and not independent_surgery_refs
            and materials.permits_absence("surgery_record")
            and materials.permits_absence("inpat_nondrug_order")
        ):
            status, reason = "not_applicable", "endoscopic_procedure_exception"
        else:
            status, reason = "data_gap", "source_readiness_unproven"
        return (
            _SurgeryDocumentOutcome(
                "LX0609-04-01-01", status, reason, "program",
                fact_refs=(*endoscopic_refs, *independent_surgery_refs, *order_source_refs, *order_refs),
                exact_fact_refs=True,
            ),
            0, 0, 0, 0, 0.0,
        )

    # 029 是纯存在性规则：已证明仅一台手术时，只看术前小结正文是否为
    # 非空、非占位值。多台手术缺少稳定关联时不得让任一小结覆盖全部事件。
    # 模型、标题、时间和长度均不得参与正文存在性判定。
    performed_triggered = performed_applicability.state == "applicable"
    if order_state != "applicable" and not performed_triggered:
        if (
            order_state == "technical_error"
            or performed_applicability.state == "technical_error"
        ):
            outcome = _SurgeryDocumentOutcome(
                "LX0609-04-01-01", "technical_error", "source_query_error", "program"
            )
        elif (
            order_state == "not_applicable"
            and performed_applicability.state == "not_applicable"
        ):
            from .perioperative_trigger_absence import (
                collect_perioperative_affirmative_refs,
                is_verified_non_surgical_visit,
            )
            if observed and is_verified_non_surgical_visit(snapshot, materials):
                aff_refs = collect_perioperative_affirmative_refs(
                    snapshot, materials, rule_id="LX0609-04-01-01"
                )
                if aff_refs:
                    outcome = _SurgeryDocumentOutcome(
                        "LX0609-04-01-01", "not_applicable", "performed_surgery_absent", "program",
                        fact_refs=aff_refs, exact_fact_refs=True, affirmative_applicability=True,
                    )
                elif not materials.permits_absence("surgery_record"):
                    outcome = _SurgeryDocumentOutcome(
                        "LX0609-04-01-01", "data_gap", "source_empty", "program"
                    )
                else:
                    outcome = _SurgeryDocumentOutcome(
                        "LX0609-04-01-01", "not_applicable", "performed_surgery_absent", "program"
                    )
            else:
                outcome = _SurgeryDocumentOutcome(
                    "LX0609-04-01-01", "not_applicable", "performed_surgery_absent", "program"
                )
        else:
            outcome = _SurgeryDocumentOutcome(
                "LX0609-04-01-01", "data_gap", "applicability_source_gap", "program"
            )
        return (
            outcome,
            0, 0, 0, 0, 0.0,
        )
    trigger_display_facts = _typed_029_trigger_display_facts(
        performed_triggered=performed_triggered
    )
    target_gate = _typed_source_gate(
        rule_id="LX0609-04-01-01", source_key="presurg_summary", snapshot=snapshot
    )
    if target_gate is not None:
        return replace(target_gate, fact_refs=order_refs), 0, 0, 0, 0, 0.0
    if _typed_observation_state(snapshot, "presurg_summary") == "empty":
        summary_coverage_proven = source_coverage_proven(materials, "presurg_summary")
        if observed and not summary_coverage_proven and not (
            cancelled_after_preop_prep and materials.permits_absence("presurg_summary")
        ):
            return (_SurgeryDocumentOutcome(
                "LX0609-04-01-01", "data_gap", "source_empty", "program"
            ), 0, 0, 0, 0, 0.0)
        if not materials.permits_absence("presurg_summary"):
            return (_SurgeryDocumentOutcome("LX0609-04-01-01", "data_gap",
                    "preop_summary_source_unavailable", "program", None, order_refs), 0, 0, 0, 0, 0.0)
        if not cancelled_after_preop_prep:
            order_gate = _typed_029_order_only_gate(
                snapshot=snapshot, materials=materials,
                performed_triggered=performed_triggered, fact_refs=order_refs,
            )
            if order_gate is not None:
                return order_gate, 0, 0, 0, 0, 0.0
        return (
            _SurgeryDocumentOutcome(
                "LX0609-04-01-01",
                "non_compliant",
                "preop_summary_missing",
                "program",
                {
                    "failure_kind": "surgery_document_missing",
                    "target_document": "presurg_summary",
                    **trigger_display_facts,
                },
                order_refs,
            ),
            0, 0, 0, 0, 0.0,
        )
    try:
        summary_rows = materials.rows("presurg_summary")
    except EvidenceMaterialTruncated:
        return (
            _SurgeryDocumentOutcome(
                "LX0609-04-01-01",
                "data_gap",
                "preop_summary_source_truncated",
                "program",
                None,
                order_refs,
            ),
            0, 0, 0, 0, 0.0,
        )
    except EvidenceMaterialUnavailable:
        return (
            _SurgeryDocumentOutcome(
                "LX0609-04-01-01",
                "data_gap",
                "preop_summary_source_unavailable",
                "program",
                None,
                order_refs,
            ),
            0, 0, 0, 0, 0.0,
        )
    if observed and not performed_triggered:
        order_count = len(set(order_refs).intersection(snapshot.document_refs))
        if order_count != 1 or len(summary_rows) != 1:
            return (_SurgeryDocumentOutcome(
                "LX0609-04-01-01", "data_gap", "association_failed", "program", None, order_refs,
            ), 0, 0, 0, 0, 0.0)
    if observed and (issue := surgery_document_issue(summary_rows, require_body=True)):
        return (_SurgeryDocumentOutcome(
            "LX0609-04-01-01", "data_gap", issue, "program"
        ), 0, 0, 0, 0, 0.0)
    summary_refs = _typed_document_refs(
        materials=materials, snapshot=snapshot, source_key="presurg_summary"
    )
    # 旧已实施手术路径仍使用 snapshot 坐标，保持没有传入 material store 的
    # 既有绑定调用兼容；新增医嘱触发路径才输出已验证的逐文书坐标。
    selected_refs = (
        tuple(sorted({*order_refs, *summary_refs}))
        if order_state == "applicable"
        else ()
    )
    performed_event_count: int | None = 0
    count_reason = ""
    if performed_triggered:
        performed_event_count, count_reason = count_associated_performed_surgery_events(
            materials
        )
        if performed_event_count is None:
            return (
                _SurgeryDocumentOutcome(
                    "LX0609-04-01-01", "data_gap", count_reason, "program", None,
                    selected_refs,
                ),
                0, 0, 0, 0, 0.0,
            )
    if observed and performed_triggered and performed_event_count == 1:
        components = materials.rows("surgery_record")
        if any(all(conflicting_surgery_keys(item, row) for item in components) for row in summary_rows):
            return (_SurgeryDocumentOutcome(
                "LX0609-04-01-01", "data_gap", "association_failed", "program", None, selected_refs,
            ), 0, 0, 0, 0, 0.0)
    # 单台和多台均须校验术前小结归属，术后补写不能仅凭同次住院认定术前已有小结。
    assoc_calls = assoc_prompt = assoc_completion = assoc_total = 0
    assoc_api_time = 0.0
    if performed_triggered and performed_event_count and (observed or performed_event_count > 1):
        (
            associated_counts,
            assoc_calls,
            assoc_prompt,
            assoc_completion,
            assoc_total,
            assoc_api_time,
        ) = await _associate_presurg_summaries_to_surgeries_with_fallback(
            summary_rows=summary_rows,
            materials=materials,
            llm_client=llm_client,
        )
        if associated_counts is not None:
            performed_event_count, associated_summary_count = associated_counts
            if associated_summary_count < performed_event_count:
                if observed and not source_coverage_proven(materials, "presurg_summary"):
                    return (_SurgeryDocumentOutcome(
                        "LX0609-04-01-01", "data_gap", "association_failed", "program", None, selected_refs,
                    ), assoc_calls, assoc_prompt, assoc_completion, assoc_total, assoc_api_time)
                if not materials.permits_absence("presurg_summary"):
                    return (_SurgeryDocumentOutcome("LX0609-04-01-01", "data_gap",
                            "preop_summary_source_unavailable", "program", None, selected_refs),
                            assoc_calls, assoc_prompt, assoc_completion, assoc_total, assoc_api_time)
                return (
                    _SurgeryDocumentOutcome(
                        "LX0609-04-01-01",
                        "non_compliant",
                        "preop_summary_missing",
                        "program",
                        {
                            "failure_kind": "surgery_document_missing",
                            "target_document": "presurg_summary",
                            **trigger_display_facts,
                        },
                        selected_refs,
                    ),
                    assoc_calls, assoc_prompt, assoc_completion, assoc_total, assoc_api_time,
                )
        else:
            # 仅有行数或无法唯一归属的非空小结，不能证明逐台覆盖或逐台缺失。
            return (
                _SurgeryDocumentOutcome(
                    "LX0609-04-01-01",
                    "data_gap",
                    "association_failed",
                    "program",
                    None,
                    selected_refs,
                ),
                assoc_calls, assoc_prompt, assoc_completion, assoc_total, assoc_api_time,
            )
    if any(_clean_presurg_body(row.get("record_content")) for row in summary_rows):
        return (
            _SurgeryDocumentOutcome(
                "LX0609-04-01-01",
                "compliant",
                "preop_summary_present",
                "program",
                {
                    "verification_kind": "surgery_document_present",
                    "target_document": "presurg_summary",
                    **trigger_display_facts,
                },
                selected_refs,
            ),
            assoc_calls, assoc_prompt, assoc_completion, assoc_total, assoc_api_time,
        )
    order_gate = _typed_029_order_only_gate(
        snapshot=snapshot, materials=materials,
        performed_triggered=performed_triggered, fact_refs=selected_refs,
    )
    if order_gate is not None:
        return order_gate, 0, 0, 0, 0, 0.0
    return (
        _SurgeryDocumentOutcome(
            "LX0609-04-01-01",
            "data_gap",
            "required_field_missing",
            "program",
            None,
            selected_refs,
        ),
        0, 0, 0, 0, 0.0,
    )

def _context(
    documents: Mapping[str, Any], source_groups: Sequence[Sequence[str]]
) -> str:
    parts: list[str] = []
    seen: set[tuple[str, int]] = set()
    for group in source_groups:
        rows = (
            _consent_rows(documents)
            if tuple(group) == _CONSENT_SOURCES
            else _substantive_rows(documents, group)
        )
        for source_key, index, text in rows:
            key = (source_key, index)
            if key in seen:
                continue
            seen.add(key)
            parts.append(f"[{source_key}-{index}] {text}")
    return "\n".join(parts)[:_MAX_CONTEXT_CHARS]


def _result(
    rule_id: str,
    status: str,
    reason_code: str,
    *,
    executor_type: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    api_time: float = 0.0,
) -> dict[str, Any]:
    item = build_luxian_0609_native_result(
        rule_id=rule_id,
        final_state=status,
        finding_kind="requirement_satisfied" if status == "compliant" else status,
        reason_code=reason_code,
    )
    findings, suggestion = _CONTROLLED_MESSAGES[status]
    item["findings"] = findings
    item["suggestion"] = suggestion
    metadata = dict(item.get("metadata") or {})
    metadata.update(
        {
            "executor_type": executor_type,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "api_time": api_time,
        }
    )
    item["metadata"] = metadata
    return item


def _terminal_result(
    rule_id: str,
    *,
    facts: Sequence[Any],
    documents: Mapping[str, Any],
) -> dict[str, Any] | None:
    if rule_id in _ANESTHESIA_RULE_IDS:
        anesthesia_state = _anesthesia_state(facts)
        anesthesia_rows = _substantive_rows(documents, ("anesthesia_record",))
        if anesthesia_state == "absent":
            # 文书沉默、拟请、空模板或仅麻醉方式都不能证明“未实施麻醉”。
            return _result(
                rule_id,
                "data_gap",
                "anesthesia_performed_fact_unavailable",
                executor_type="program",
            )
        if anesthesia_state == "unknown" or not anesthesia_rows:
            return _result(
                rule_id,
                "data_gap",
                "anesthesia_performed_fact_unavailable",
                executor_type="program",
            )
        if rule_id in (_ANESTHESIA_VISIT_RULE_IDS | _ANESTHESIA_RECORD_RULE_IDS):
            if anesthesia_state == "local":
                return _result(
                    rule_id,
                    "not_applicable",
                    "local_anesthesia_exception",
                    executor_type="program",
                )
            if anesthesia_state != "nonlocal":
                return _result(
                    rule_id,
                    "data_gap",
                    "anesthesia_method_unavailable",
                    executor_type="program",
                )
        if rule_id in _ANESTHESIA_CONSENT_RULE_IDS and not _consent_rows(documents):
            return _result(
                rule_id,
                "not_applicable" if rule_id == "LX0609-11-02-02" else "data_gap",
                (
                    "anesthesia_consent_absent"
                    if rule_id == "LX0609-11-02-02"
                    else "anesthesia_consent_source_unproven"
                ),
                executor_type="program",
            )
        if rule_id in _ANESTHESIA_VISIT_RULE_IDS and (
            not _substantive_rows(documents, _PREANE_SOURCES)
            or not _substantive_rows(documents, _POSTANE_SOURCES)
        ):
            return _result(
                rule_id,
                "non_compliant" if rule_id == "LX0609-04-04-02" else "data_gap",
                (
                    "anesthesia_visit_missing"
                    if rule_id == "LX0609-04-04-02"
                    else "anesthesia_visit_source_unproven"
                ),
                executor_type="program",
            )
        return None

    if not _has_performed_surgery(facts):
        return _result(
            rule_id,
            "data_gap",
            "performed_surgery_fact_unavailable",
            executor_type="program",
        )
    if _has_emergency_exception(facts):
        return _result(
            rule_id,
            "not_applicable",
            "emergency_rescue_exception",
            executor_type="program",
        )
    if not _substantive_rows(documents, ("presurg_discussion",)):
        return _result(
            rule_id,
            "data_gap",
            "preop_discussion_source_unproven",
            executor_type="program",
        )
    return None


def _context_groups(rule_id: str) -> tuple[tuple[str, ...], ...]:
    if rule_id in _ANESTHESIA_CONSENT_RULE_IDS:
        return (("anesthesia_record",), _CONSENT_SOURCES)
    if rule_id in _ANESTHESIA_VISIT_RULE_IDS:
        return (("anesthesia_record",), _PREANE_SOURCES, _POSTANE_SOURCES)
    if rule_id in _ANESTHESIA_RECORD_RULE_IDS:
        return (("anesthesia_record",),)
    return (("surgery_record",), ("presurg_discussion",))


def _row_anesthesia_prose(row: Mapping[str, Any]) -> str:
    parts = [
        part
        for part in (_clean(row.get("record_content")), _clean(row.get("surgery_process")))
        if part
    ]
    return " ".join(dict.fromkeys(parts))


async def _typed_038_verify_local_anesthesia_semantics(
    *,
    outcome: _SurgeryDocumentOutcome,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    llm_client: SurgeryDocumentLLMClient | None,
) -> tuple[_SurgeryDocumentOutcome, int, int, int, int, float]:
    """04-04-03 局麻豁免（含多台手术中局麻台次）前置语义核验。

    触发条件严格以正式业务规则（拟给予局麻豁免或存在结构化声明为局麻的台次）为准，
    禁止通过医学关键词正则跳过模型核验；材料截断、读取异常、正文异常或模型失败一律 fail-closed。
    """
    from .anesthesia_method_semantics import (
        AnesthesiaCandidateDocument,
        verify_anesthesia_method_semantics,
    )
    from .positive_evidence_admission import document_content_integrity_issue

    is_whole_local_exemption = (
        outcome.status == "not_applicable"
        and outcome.reason_code == "local_anesthesia_exception"
    )
    if not is_whole_local_exemption and outcome.status not in {"compliant", "non_compliant"}:
        return outcome, 0, 0, 0, 0, 0.0

    try:
        procedures = tuple(materials.rows("surgery_record"))
    except EvidenceMaterialTruncated:
        return _SurgeryDocumentOutcome("LX0609-04-04-03", "data_gap", "source_truncated", "program"), 0, 0, 0, 0, 0.0
    except EvidenceMaterialUnavailable:
        return _SurgeryDocumentOutcome("LX0609-04-04-03", "data_gap", "source_unavailable", "program"), 0, 0, 0, 0, 0.0

    try:
        anesthetics = tuple(materials.rows("anesthesia_record"))
    except EvidenceMaterialTruncated:
        return _SurgeryDocumentOutcome("LX0609-04-04-03", "data_gap", "source_truncated", "program"), 0, 0, 0, 0, 0.0
    except EvidenceMaterialUnavailable:
        return _SurgeryDocumentOutcome("LX0609-04-04-03", "data_gap", "source_unavailable", "program"), 0, 0, 0, 0, 0.0

    # 多台手术 compliant/non_compliant 仅当存在结构化声明为局麻的台次时才需要核验。
    if not is_whole_local_exemption and len(procedures) < 2:
        return outcome, 0, 0, 0, 0, 0.0

    candidates: list[AnesthesiaCandidateDocument] = []
    for row in procedures:
        if _surgery_record_method_state(row)[0] != "local":
            continue
        body = _row_anesthesia_prose(row)
        if document_content_integrity_issue(row, texts=(body,)):
            return _SurgeryDocumentOutcome("LX0609-04-04-03", "data_gap", "source_truncated", "program"), 0, 0, 0, 0, 0.0
        if not body:
            continue
        candidates.append(
            AnesthesiaCandidateDocument(
                row_key=id(row),
                source_label="手术记录",
                surgery_name=_clean(row.get("surgery_name") or row.get("operation_name")),
                surgery_time=_clean(
                    row.get("surgery_begin_time") or row.get("record_time") or row.get("record_datetime")
                ),
                body=body,
            )
        )
    if is_whole_local_exemption:
        for row in anesthetics:
            if _anesthesia_record_method_state(row)[0] != "local":
                continue
            body = _clean(row.get("record_content"))
            if document_content_integrity_issue(row, texts=(body,)):
                return _SurgeryDocumentOutcome("LX0609-04-04-03", "data_gap", "source_truncated", "program"), 0, 0, 0, 0, 0.0
            if not body:
                continue
            candidates.append(
                AnesthesiaCandidateDocument(
                    row_key=id(row),
                    source_label="麻醉记录",
                    surgery_name=_clean(row.get("surgery_name") or row.get("operation_name")),
                    surgery_time=_clean(
                        row.get("surgery_begin_datetime")
                        or row.get("surgery_begin_time")
                        or row.get("record_time")
                    ),
                    body=body,
                )
            )
    if not candidates:
        return outcome, 0, 0, 0, 0, 0.0

    if llm_client is None or not callable(getattr(llm_client, "generate", None)):
        return (
            _SurgeryDocumentOutcome(
                "LX0609-04-04-03",
                "data_gap",
                "semantic_extraction_unresolved",
                "program",
            ),
            0, 0, 0, 0, 0.0,
        )

    sem = await verify_anesthesia_method_semantics(
        documents=candidates,
        llm_client=llm_client,
        materials=materials,
        snapshot_hash=snapshot.snapshot_hash,
    )
    usage = (
        sem.llm_call_count,
        sem.prompt_tokens,
        sem.completion_tokens,
        sem.total_tokens,
        sem.api_time,
    )
    if sem.state != "ready":
        return (
            _SurgeryDocumentOutcome(
                "LX0609-04-04-03",
                "data_gap",
                "semantic_extraction_unresolved",
                "llm",
            ),
            *usage,
        )
    categories = [verdict.category for verdict in sem.verdicts.values()]
    if any(cat == "non_local" for cat in categories):
        return (
            _SurgeryDocumentOutcome(
                "LX0609-04-04-03",
                "data_gap",
                "association_failed",
                "llm",
            ),
            *usage,
        )
    if any(cat == "ambiguous_or_conflict" for cat in categories):
        return (
            _SurgeryDocumentOutcome(
                "LX0609-04-04-03",
                "data_gap",
                "anesthesia_method_unavailable",
                "llm",
            ),
            *usage,
        )
    return outcome, *usage


@budget_guarded_executor
async def execute_luxian_0609_native_surgery_document_rules(
    *,
    rule_ids: Sequence[str],
    wrapper_rules: Sequence[Mapping[str, Any]],
    evidence_payload: Mapping[str, Any] | None,
    llm_client: SurgeryDocumentLLMClient | None,
    evidence_materials: Luxian0609EvidenceMaterialStore | None = None,
    evidence_snapshot: Luxian0609EvidenceSnapshot | None = None,
    decision_rule_ids: Sequence[str] = (),
) -> NativeSurgeryDocumentExecutionResult:
    """按客户目录顺序执行；强事实不足时零模型并保守降级。"""

    requested = tuple(
        dict.fromkeys(
            str(rule_id or "").strip().upper()
            for rule_id in rule_ids
            if str(rule_id or "").strip()
        )
    )
    typed_requested = frozenset(
        str(rule_id or "").strip().upper() for rule_id in decision_rule_ids
    )
    # 029 没有 typed evidence session 时必须留给旧兼容链，避免同一规则重复执行。
    selected = tuple(
        rule_id
        for rule_id in requested
        if rule_id in SURGERY_DOCUMENT_RULE_IDS
        and (rule_id != "LX0609-04-01-01" or rule_id in typed_requested)
    )
    if (
        not typed_requested.issubset(_TYPED_DECISION_RULE_IDS)
        or not typed_requested.issubset(set(selected))
    ):
        raise ValueError("unsupported typed surgery document rule scope")
    if typed_requested and (
        type(evidence_snapshot) is not Luxian0609EvidenceSnapshot
        or type(evidence_materials) is not Luxian0609EvidenceMaterialStore
        or evidence_materials.snapshot_hash != evidence_snapshot.snapshot_hash
    ):
        raise ValueError("typed surgery document rules require one evidence session")
    if not selected:
        return NativeSurgeryDocumentExecutionResult((), ())

    legacy_selected = tuple(
        rule_id for rule_id in selected if rule_id not in typed_requested
    )
    documents = _documents(evidence_payload) if legacy_selected else None
    facts = _timeline_facts(evidence_payload) if legacy_selected else None

    wrappers_by_id = {
        str(wrapper.get("rule_id") or wrapper.get("rule_code") or "")
        .strip()
        .upper(): wrapper
        for wrapper in wrapper_rules
        if isinstance(wrapper, Mapping)
    }
    results: list[dict[str, Any]] = []
    decisions: list[RuleDecision] = []
    customer_display_facts: list[tuple[str, Mapping[str, Any]]] = []
    llm_call_count = prompt_tokens = completion_tokens = total_tokens = 0
    api_time = 0.0

    preop_content_rule_ids = tuple(
        rule_id
        for rule_id in selected
        if rule_id in {"LX0609-04-01-04", "LX0609-04-01-05"}
        and rule_id in typed_requested
    )
    preop_content_by_rule_id: dict[str, RuleDecision] = {}
    preop_content_facts_by_rule_id: dict[str, Mapping[str, Any]] = {}
    if preop_content_rule_ids:
        assert evidence_snapshot is not None and evidence_materials is not None
        preop_content = await evaluate_preop_content_rules(
            rule_ids=preop_content_rule_ids,
            snapshot=evidence_snapshot,
            materials=evidence_materials,
            llm_client=llm_client,
        )
        preop_content_by_rule_id = {
            decision.rule_id: decision for decision in preop_content.decisions
        }
        preop_content_facts_by_rule_id = dict(preop_content.customer_display_facts)
        llm_call_count += preop_content.llm_call_count
        prompt_tokens += preop_content.prompt_tokens
        completion_tokens += preop_content.completion_tokens
        total_tokens += preop_content.total_tokens
        api_time += preop_content.api_time

    periop_privacy_blocked = False
    periop_checked_no_surgery = False
    if (
        material_review_active()
        and evidence_snapshot is not None
        and evidence_materials is not None
        and {"LX0609-04-01-01", "LX0609-04-04-03"}.intersection(typed_requested)
    ):
        from .perioperative_trigger_absence import resolve_perioperative_trigger_absence
        try:
            has_surgery_rows = bool(evidence_materials.rows("surgery_record"))
        except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
            has_surgery_rows = True
        if not has_surgery_rows:
            periop_checked_no_surgery = True
            periop_rules = [
                rid for rid in ("LX0609-04-01-01", "LX0609-04-04-03") if rid in typed_requested
            ]
            for _rid in periop_rules:
                absence = await resolve_perioperative_trigger_absence(
                    snapshot=evidence_snapshot,
                    materials=evidence_materials,
                    llm_client=llm_client,
                )
                periop_privacy_blocked = periop_privacy_blocked or absence.privacy_blocked
                llm_call_count += absence.llm_call_count
                prompt_tokens += absence.prompt_tokens
                completion_tokens += absence.completion_tokens
                total_tokens += absence.total_tokens
                api_time += absence.api_time
                if absence.privacy_blocked:
                    break
                if not absence.from_cache and not absence.cache_stored and absence.llm_call_count > 0:
                    break

    for rule_id in selected:
        if rule_id in typed_requested:
            if rule_id in preop_content_by_rule_id:
                decisions.append(preop_content_by_rule_id[rule_id])
                safe_facts = preop_content_facts_by_rule_id.get(rule_id)
                if safe_facts is not None:
                    customer_display_facts.append((rule_id, safe_facts))
                continue
            assert evidence_snapshot is not None
            if (
                rule_id in {"LX0609-04-01-01", "LX0609-04-04-03"}
                and periop_privacy_blocked
                and periop_checked_no_surgery
            ):
                decisions.append(
                    _typed_decision_from_outcome(
                        outcome=_SurgeryDocumentOutcome(
                            rule_id=rule_id,
                            status="technical_error",
                            reason_code="privacy_guard_blocked",
                            executor_type="program",
                        ),
                        snapshot=evidence_snapshot,
                    )
                )
                continue
            try:
                if rule_id == "LX0609-04-01-01":
                    assert evidence_materials is not None
                    (
                        outcome,
                        calls,
                        prompt,
                        completion,
                        total,
                        elapsed,
                    ) = await _typed_029_outcome(
                        snapshot=evidence_snapshot,
                        materials=evidence_materials,
                        llm_client=llm_client,
                    )
                    llm_call_count += calls
                    prompt_tokens += prompt
                    completion_tokens += completion
                    total_tokens += total
                    api_time += elapsed
                    if outcome.customer_display_facts is not None:
                        customer_display_facts.append(
                            (rule_id, outcome.customer_display_facts)
                        )
                elif rule_id == "LX0609-04-01-02":
                    assert evidence_materials is not None
                    (
                        outcome,
                        calls,
                        prompt,
                        completion,
                        total,
                        elapsed,
                    ) = await _typed_039_controlled_outcome(
                        snapshot=evidence_snapshot,
                        materials=evidence_materials,
                        llm_client=llm_client,
                    )
                    llm_call_count += calls
                    prompt_tokens += prompt
                    completion_tokens += completion
                    total_tokens += total
                    api_time += elapsed
                    if outcome.customer_display_facts is not None:
                        customer_display_facts.append(
                            (rule_id, outcome.customer_display_facts)
                        )
                else:
                    outcome = _typed_terminal_outcome(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        materials=evidence_materials,
                    )
                    if rule_id == "LX0609-04-04-02":
                        assert evidence_materials is not None
                        outcome, calls, prompt, completion, total, elapsed = await _typed_037_controlled_outcome(
                            outcome=outcome, snapshot=evidence_snapshot, materials=evidence_materials, llm_client=llm_client,
                        )
                        llm_call_count += calls
                        prompt_tokens += prompt
                        completion_tokens += completion
                        total_tokens += total
                        api_time += elapsed
                    elif rule_id == "LX0609-04-04-03":
                        assert evidence_materials is not None
                        outcome, calls, prompt, completion, total, elapsed = await _typed_038_verify_local_anesthesia_semantics(
                            outcome=outcome,
                            snapshot=evidence_snapshot,
                            materials=evidence_materials,
                            llm_client=llm_client,
                        )
                        llm_call_count += calls
                        prompt_tokens += prompt
                        completion_tokens += completion
                        total_tokens += total
                        api_time += elapsed
                    if (
                        outcome.customer_display_facts is not None
                    ):
                        customer_display_facts.append(
                            (rule_id, outcome.customer_display_facts)
                        )
            except Exception as error:  # noqa: BLE001
                from .llm_prompt_privacy import is_luxian_0609_privacy_block

                if is_luxian_0609_privacy_block(error):
                    decisions.append(
                        _typed_decision_from_outcome(
                            outcome=_SurgeryDocumentOutcome(
                                rule_id=rule_id,
                                status="technical_error",
                                reason_code="privacy_guard_blocked",
                                executor_type="llm",
                            ),
                            snapshot=evidence_snapshot,
                        )
                    )
                    continue
                raise
            assert evidence_materials is not None
            outcome = replace(
                outcome,
                fact_refs=_typed_precise_terminal_refs(
                    outcome=outcome,
                    snapshot=evidence_snapshot,
                    materials=evidence_materials,
                ),
            )
            decisions.append(
                _typed_decision_from_outcome(
                    outcome=outcome,
                    snapshot=evidence_snapshot,
                )
            )
            continue
        if documents is None or facts is None:
            results.append(
                _result(
                    rule_id,
                    "data_gap",
                    "surgery_document_projection_unavailable",
                    executor_type="program",
                )
            )
            continue
        terminal = _terminal_result(rule_id, facts=facts, documents=documents)
        if terminal is not None:
            results.append(terminal)
            continue
        context = _context(documents, _context_groups(rule_id))
        wrapper = wrappers_by_id.get(rule_id)
        if wrapper is None or not _clean(wrapper.get("custom_prompt")) or not context:
            results.append(
                _result(
                    rule_id,
                    "data_gap",
                    "surgery_document_prompt_input_unavailable",
                    executor_type="program",
                )
            )
            continue
        if llm_client is None:
            results.append(
                _result(
                    rule_id,
                    "data_gap",
                    "surgery_document_llm_unavailable",
                    executor_type="program",
                )
            )
            continue

        llm_call_count += 1
        try:
            response = await llm_client.generate(_prompt(wrapper, context=context))
        except Exception:
            results.append(
                _result(
                    rule_id,
                    "data_gap",
                    "surgery_document_llm_failure",
                    executor_type="llm",
                )
            )
            continue
        prompt, completion, total, elapsed = _usage(response)
        prompt_tokens += prompt
        completion_tokens += completion
        total_tokens += total
        api_time += elapsed
        is_compliant = _parse_is_compliant(response)
        if is_compliant is None:
            results.append(
                _result(
                    rule_id,
                    "data_gap",
                    "surgery_document_llm_invalid_output",
                    executor_type="llm",
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    total_tokens=total,
                    api_time=elapsed,
                )
            )
            continue
        status = "compliant" if is_compliant else "non_compliant"
        results.append(
            _result(
                rule_id,
                status,
                "surgery_document_customer_prompt",
                executor_type="llm",
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=total,
                api_time=elapsed,
            )
        )

    return NativeSurgeryDocumentExecutionResult(
        results=tuple(results),
        planned_rule_ids=selected,
        decisions=tuple(decisions),
        customer_display_facts=tuple(customer_display_facts),
        llm_call_count=llm_call_count,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        api_time=api_time,
    )
