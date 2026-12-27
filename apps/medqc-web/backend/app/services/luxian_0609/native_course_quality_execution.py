"""LX0609 查房病程族原生执行：强事实门控、裁剪文书与确定性复制检测。"""

from __future__ import annotations

import asyncio
from .evidence_material import timeline_documents as _documents
from .model_io import (
    model_usage as _usage,
    parse_is_compliant as _parse_is_compliant,
    render_rule_prompt as _prompt,
)
from .llm_prompt_privacy import luxian_0609_llm_call_failure_reason
from ..llm_token_budget import budget_guarded_executor, budget_rule_scope

from dataclasses import dataclass, replace
import logging
import re
from typing import Any, Mapping, Protocol, Sequence

logger = logging.getLogger(__name__)

from ..material_review import material_review_active, single_document_deficiency_evaluable
from .cache_document_source_adapter import explicit_sections, matches_document_diagnoses
from .positive_evidence_admission import usable_documents
from .decision_model import (
    DecisionDimensions,
    ApplicabilityState,
    CriterionResult,
    CriterionStatus,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from .evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot
from .native_execution import build_luxian_0609_native_result
from .course_quality.rule_018 import (
    LX018_DIAGNOSIS_SOURCES as _LX018_DIAGNOSIS_SOURCES,
    _lx018_complaint_text,
    _lx018_failure_category,
    _lx018_length_criterion_result,
    _lx018_output_options,
    _lx018_atomic_semantic_result,
    _lx018_primary_diagnosis_available,
    _lx018_primary_diagnosis_resolution,
    _lx018_prompt,
    _lx018_retry_prompt,
    _lx018_unknown_semantic_result,
    _parse_lx018_diagnostic_rationale_code,  # noqa: F401 (legacy test helper)
)
from .course_quality.rule_007 import (
    RULE_007_RECORD_SOURCES as _RULE_007_RECORD_SOURCES,
    evaluate_rule_007_legacy,
    evaluate_rule_007_typed as _rule_007_decision,
    rule_007_customer_display_facts as _rule_007_customer_display_facts,
)
from .course_quality.rule_077 import evaluate_rule_077
from .course_quality.rules_008_009 import (
    RULE_008_009_TIMELINE_SOURCES as _TIMELINE_SOURCES,
    evaluate_rules_008_009_typed,
)
from .course_quality.rules_016_017 import (
    RULE_017_COPY_SOURCES as _COPY_SOURCES,
    _CopyRuleOutcome,
    _assess_copy,
    _assess_copy_with_special_form_llm,
    _copy_customer_display_facts,
    _normalized_for_similarity as _normalized_for_similarity,  # noqa: F401
    _RULE_016_EXACT_MATCH,
    _rule_016_comparison_material_state,
    _rule_016_copy_coverage,
    _rule_016_customer_display_facts,
    _rule_016_frozen_sections,
    _rule_017_decision,
)
from .course_quality.shared import (
    DATE_PATTERN as _DATE_PATTERN,
    MAX_ROWS_PER_SOURCE as _MAX_ROWS_PER_SOURCE,
    clean_text as _clean,
    substantive_rows as _substantive_rows,
)
from .source_evidence_reader import (
    authoritative_document_time_value,
    has_luxian_0609_current_visit_unstable_order,
    luxian_0609_native_source_row_limit,
    read_luxian_0609_native_source_rows,
)


COURSE_QUALITY_RULE_IDS = (
    "LX0609-02-01-03",
    "LX0609-02-01-04",
    "LX0609-02-01-05",
    "LX0609-12-01-01",
    "LX0609-12-01-02",
    "LX0609-01-01-02",
    "LX0609-01-02-02",
)
EXECUTOR_KEY = "course_quality"

_ROUND_SOURCES = (
    "daily_course_record",
    "senior_course_record",
    "rescue_record",
    "first_course_record",
)
_FACT_SOURCE_KEYS = frozenset({"inpat_nondrug_order"})
_SERIOUS_FACT_TYPES = frozenset(
    {
        "current_visit_serious_order",
        "current_visit_serious_condition",
        "current_visit_severe_order",
    }
)
_CRITICAL_FACT_TYPES = frozenset(
    {
        "current_visit_critical_order",
        "current_visit_critical_condition",
    }
)
_COMPLAINT_FACT_TYPES = frozenset({"current_visit_chief_complaint"})
_PRIMARY_DIAGNOSIS_FACT_TYPES = frozenset(
    {"current_visit_primary_diagnosis", "current_visit_first_diagnosis"}
)
_PRESENT_FACT_STATES = frozenset(
    {"present", "active", "ordered", "available", "affirmed"}
)
_ABSENT_FACT_STATES = frozenset(
    {"absent", "not_present", "negative", "inactive", "not_ordered"}
)
_MAX_ROW_CHARS = 1400
_MAX_CONTEXT_CHARS = 18000
_COMPLAINT_PATTERN = re.compile(r"主诉\s*[:：]\s*[^；;。]{2,}")
_DIAGNOSIS_PATTERN = re.compile(r"(?:第一诊断|主要诊断|初步诊断|入院诊断|首页第一诊断)\s*[:：]\s*[^；;。]{2,}")

_RULE_CONTEXT_SOURCES = {
    "LX0609-02-01-03": _RULE_007_RECORD_SOURCES,
    "LX0609-02-01-04": _TIMELINE_SOURCES,
    "LX0609-02-01-05": _TIMELINE_SOURCES,
    "LX0609-12-01-01": ("admission_record", "first_course_record"),
    "LX0609-01-01-02": ("admission_record", "diagnosis", "admission_record_diagnosis"),
}

_CONTROLLED_MESSAGES = {
    "compliant": ("查房病程相关记录满足该项要求。", ""),
    "non_compliant": (
        "查房病程相关记录未满足该项要求。",
        "请按该质控点补充或修正相关记录。",
    ),
    "not_applicable": ("当前就诊不满足该项查房病程规则的适用条件。", ""),
    "data_gap": (
        "当前查房病程资料不足，暂不能形成可靠结论。",
        "请补齐相关资料后重新质控。",
    ),
    "evaluation_unknown": (
        "当前查房病程证据尚不能形成稳定结论。",
        "请结合当日病情变化、客观检查和诊疗调整进行人工确认。",
    ),
    "technical_error": (
        "本次自动判定未完成，未形成临床质控结论。",
        "请稍后重新质控；若仍失败，请检查模型服务状态。",
    ),
}


class CourseQualityLLMClient(Protocol):
    async def generate(
        self,
        prompt: str,
        *,
        max_completion_tokens: int | None = None,
        allow_length_retry: bool = True,
    ) -> dict[str, Any]:
        ...


@dataclass(frozen=True)
class NativeCourseQualityExecutionResult:
    results: tuple[dict[str, Any], ...]
    planned_rule_ids: tuple[str, ...]
    decisions: tuple[RuleDecision, ...] = ()
    customer_display_facts: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0


def _timeline_facts(
    evidence_payload: Mapping[str, Any] | None,
) -> tuple[Any, ...]:
    if not isinstance(evidence_payload, Mapping):
        return ()
    raw_facts = evidence_payload.get("timeline_facts")
    if not isinstance(raw_facts, list):
        timeline = evidence_payload.get("programmatic_timeline")
        raw_facts = (
            timeline.get("timeline_facts") if isinstance(timeline, Mapping) else None
        )
    return tuple(raw_facts) if isinstance(raw_facts, list) else ()




def _fact_state(
    facts: Sequence[Any], fact_types: frozenset[str], source_keys: frozenset[str]
) -> str:
    observed_absent = False
    for raw_fact in facts:
        if not isinstance(raw_fact, Mapping):
            continue
        fact_type = _clean(raw_fact.get("fact_type")).lower()
        state = _clean(raw_fact.get("state")).lower()
        source_key = _clean(raw_fact.get("source_key")).lower()
        if (
            fact_type not in fact_types
            or source_key not in source_keys
            or raw_fact.get("current_visit_bound") is not True
        ):
            continue
        if state in _PRESENT_FACT_STATES:
            return "present"
        if state in _ABSENT_FACT_STATES:
            observed_absent = True
    return "absent" if observed_absent else "unknown"


def _timeline_ready(documents: Mapping[str, Any]) -> bool:
    time_markers: set[str] = set()
    for _, row, content in _substantive_rows(documents, _TIMELINE_SOURCES):
        # 客户源库部分病程只回传 submit_datetime。演示阶段与 002/006
        # 统一：优先记录时间，缺失时使用提交时间，不从正文猜测时间。
        record_time = _clean(authoritative_document_time_value(row))
        if record_time:
            time_markers.add(record_time)
        time_markers.update(_DATE_PATTERN.findall(content))
    return len(time_markers) >= 2


def _context(
    rule_id: str,
    documents: Mapping[str, Any],
    *,
    controlled_fact: str = "",
) -> str:
    parts = [f"[受控事实] {controlled_fact}"] if controlled_fact else []
    context_rows = list(
        _substantive_rows(documents, _RULE_CONTEXT_SOURCES[rule_id])
    )
    if rule_id == "LX0609-01-01-02":
        parts.insert(0, f"[主诉原文] {_lx018_complaint_text(documents)}")
        # trigger 读取完整 bounded diagnosis；模型上下文只投影唯一解析出的第一入院诊断。
        context_rows = [
            item for item in context_rows if item[0] not in _LX018_DIAGNOSIS_SOURCES
        ]
        diagnosis_state, diagnosis_text = _lx018_primary_diagnosis_resolution(documents)
        selected_diagnosis_rows: list[tuple[str, Mapping[str, Any], str]] = []
        if diagnosis_state == "available":
            selected_diagnosis_rows.append(
                ("admission_primary_diagnosis", {}, diagnosis_text)
            )
        admission_rows = [item for item in context_rows if item[0] == "admission_record"]
        # 正文为空时 row_text 会退到主诉；独立现病史字段仍是本次入院材料，
        # 必须保留，才能核实未标侧别的第一诊断所对应的实际病灶。
        enriched_admission_rows = []
        for source_key, row, content in admission_rows:
            complaint = _clean(row.get("chief_complaint"))
            history = _clean(row.get("history_of_present_illness"))
            if history and history not in content:
                # 主诉放在最前，避免长现病史裁剪后反而丢失主诉。
                prefix = f"主诉：{complaint}\n" if complaint else ""
                content = f"{prefix}现病史：{history}\n{content}"
            elif complaint and complaint not in content:
                content = f"主诉：{complaint}\n{content}"
            enriched_admission_rows.append((source_key, row, content))
        admission_rows = enriched_admission_rows
        diagnosis_rows = [
            item for item in context_rows if item[0] in _LX018_DIAGNOSIS_SOURCES
        ]
        context_rows = (
            admission_rows[:_MAX_ROWS_PER_SOURCE]
            + diagnosis_rows[:_MAX_ROWS_PER_SOURCE]
            + selected_diagnosis_rows
        )
    for source_key, row, content in context_rows:
        record_time = _clean(authoritative_document_time_value(row)) or "未提供"
        scope = (
            "（仅供核实病灶侧别、识别规范例外、理解术语）"
            if rule_id == "LX0609-01-01-02" and source_key == "admission_record"
            else ""
        )
        parts.append(f"[{source_key}]{scope} 记录时间={record_time}；内容={content[:_MAX_ROW_CHARS]}")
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
    extra_metadata: Mapping[str, Any] | None = None,
    criterion_results: tuple[CriterionResult, ...] = (),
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
    metadata.update(dict(extra_metadata or {}))
    item["metadata"] = metadata
    if criterion_results:
        item["criterion_results"] = [
            criterion.to_safe_dict() for criterion in criterion_results
        ]
    return item


@dataclass(frozen=True)
class _CourseSemanticOutcome:
    rule_id: str
    status: str
    reason_code: str
    executor_type: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    customer_display_facts: Mapping[str, Any] | None = None
    criterion_results: tuple[CriterionResult, ...] = ()
    positive_document_refs: tuple[str, ...] = ()


def _lx018_pre_model_outcome(
    documents: Mapping[str, Any],
) -> _CourseSemanticOutcome | None:
    """在调用模型前核对主诉和第一诊断是否具备，避免用缺失材料做语义判断。"""

    length_result = _lx018_length_criterion_result(documents)
    if length_result.status is CriterionStatus.UNKNOWN:
        return _CourseSemanticOutcome(
            rule_id="LX0609-01-01-02",
            status="data_gap",
            reason_code="required_field_missing",
            executor_type="program",
            criterion_results=(
                length_result,
                _lx018_unknown_semantic_result("required_field_missing"),
            ),
        )
    if not _lx018_primary_diagnosis_available(documents):
        return _CourseSemanticOutcome(
            rule_id="LX0609-01-01-02",
            status=(
                "non_compliant"
                if length_result.status is CriterionStatus.FAILED
                else "data_gap"
            ),
            reason_code=(
                length_result.reason_code
                if length_result.status is CriterionStatus.FAILED
                else "required_field_missing"
            ),
            executor_type="program",
            criterion_results=(
                length_result,
                _lx018_unknown_semantic_result("required_field_missing"),
            ),
        )
    return None


def _render_copy_outcome(outcome: _CopyRuleOutcome) -> dict[str, Any]:
    item = _result(
        "LX0609-12-01-02",
        outcome.status,
        outcome.reason_code,
        executor_type=outcome.executor_type,
        prompt_tokens=outcome.prompt_tokens,
        completion_tokens=outcome.completion_tokens,
        total_tokens=outcome.total_tokens,
        api_time=outcome.api_time,
        extra_metadata=outcome.safe_metadata,
    )
    if outcome.findings:
        item["findings"] = outcome.findings
    if outcome.evidence:
        item["evidence"] = outcome.evidence
    if outcome.suggestion:
        item["suggestion"] = outcome.suggestion
    if outcome.confidence is not None:
        item["confidence"] = outcome.confidence
    return item


def _copy_result(
    documents: Mapping[str, Any], *, source_complete: bool = False
) -> dict[str, Any]:
    """017 只比较独立病程/查房文书的全文相似度，不调用模型。"""

    return _render_copy_outcome(
        _assess_copy(documents, source_complete=source_complete)
    )




def _typed_course_semantic_documents(
    *,
    rule_id: str,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    allow_optional_diagnosis_child_fallback: bool = False,
) -> tuple[Mapping[str, Any], _CourseSemanticOutcome | None]:
    """只从同一 evidence session 取得 016/018 裁剪材料。"""

    required_sources = {
        "LX0609-12-01-01": ("admission_record", "first_course_record"),
        "LX0609-01-01-02": (
            "admission_record",
            "diagnosis",
            "admission_record_diagnosis",
        ),
    }[rule_id]
    observations = {
        item.source_key: item
        for item in snapshot.observations
        if item.source_key in required_sources
    }
    if set(observations) != set(required_sources):
        return {}, _CourseSemanticOutcome(
            rule_id=rule_id,
            status="technical_error",
            reason_code="snapshot_mismatch",
            executor_type="program",
        )
    ordered_observations = tuple(observations[key] for key in required_sources)
    if any(item.query_state.value == "error" for item in ordered_observations):
        return {}, _CourseSemanticOutcome(
            rule_id=rule_id,
            status="technical_error",
            reason_code="source_query_error",
            executor_type="program",
        )
    # 01-01-02：主诉超长可由有效入院记录独立证明；当通用诊断表或入院诊断子表仅不可用/截断（非查询 error）时，
    # 若入院记录本身有效且主诉已明确超长，不得因诊断表不可用或截断抹去独立成立的违规判定。
    if (
        rule_id == "LX0609-01-01-02"
        and observations["admission_record"].query_state.value == "available"
        and observations["admission_record"].completeness.value != "truncated"
        and (
            any(
                observations[k].query_state.value == "unavailable"
                or observations[k].completeness.value == "truncated"
                for k in ("diagnosis", "admission_record_diagnosis")
            )
        )
    ):
        try:
            raw_admissions = [dict(row) for row in materials.rows("admission_record")]
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            raw_admissions = []
        admissions, _issue = usable_documents(raw_admissions)
        if admissions:
            length_result = _lx018_length_criterion_result({"admission_record": list(admissions)})
            if length_result.status is CriterionStatus.FAILED:
                diag_gap_reason = (
                    "source_truncated"
                    if any(
                        observations[k].completeness.value == "truncated"
                        for k in ("diagnosis", "admission_record_diagnosis")
                    )
                    else "source_unavailable"
                )
                return {}, _CourseSemanticOutcome(
                    rule_id=rule_id,
                    status="non_compliant",
                    reason_code=length_result.reason_code,
                    executor_type="program",
                    criterion_results=(
                        length_result,
                        _lx018_unknown_semantic_result(diag_gap_reason),
                    ),
                )
    # 01-01-02：当入院记录与通用诊断表未报错/截断，且仅子表 admission_record_diagnosis 不可用时，
    # 允许继续检查通用 diagnosis 主表或受控 LLM 原文栏目定位，避免在进入已有回退前提前返回。
    skip_unavailable_child = (
        rule_id == "LX0609-01-01-02"
        and allow_optional_diagnosis_child_fallback
        and observations["admission_record"].query_state.value == "available"
        and observations["diagnosis"].query_state.value in {"available", "empty"}
        and observations["admission_record_diagnosis"].query_state.value == "unavailable"
    )
    if any(
        item.query_state.value == "unavailable"
        and not (skip_unavailable_child and item.source_key == "admission_record_diagnosis")
        for item in ordered_observations
    ):
        return {}, _CourseSemanticOutcome(
            rule_id=rule_id,
            status="data_gap",
            reason_code="source_unavailable",
            executor_type="program",
        )
    if any(item.completeness.value == "truncated" for item in ordered_observations):
        return {}, _CourseSemanticOutcome(
            rule_id=rule_id,
            status="data_gap",
            reason_code="source_truncated",
            executor_type="program",
        )
    try:
        documents = {}
        for source_key in required_sources:
            if skip_unavailable_child and source_key == "admission_record_diagnosis":
                documents[source_key] = []
            else:
                documents[source_key] = [dict(row) for row in materials.rows(source_key)]
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return {}, _CourseSemanticOutcome(
            rule_id=rule_id,
            status="technical_error",
            reason_code="snapshot_mismatch",
            executor_type="program",
        )
    if rule_id == "LX0609-01-01-02":
        # 只用有效入院文书判断主诉，作废或截断的文书不能充当诊断依据。
        admissions, issue = usable_documents(documents["admission_record"])
        if issue and not admissions:
            return {}, _CourseSemanticOutcome(
                rule_id=rule_id, status="data_gap", reason_code=issue, executor_type="program",
            )
        documents["admission_record"] = list(admissions)
    return documents, None


def _course_semantic_decision(
    *,
    outcome: _CourseSemanticOutcome,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
) -> RuleDecision:
    """将同一材料仓上产生的 016/018 outcome 直接提交统一 reducer。"""

    if (
        type(snapshot) is not Luxian0609EvidenceSnapshot
        or type(materials) is not Luxian0609EvidenceMaterialStore
        or materials.snapshot_hash != snapshot.snapshot_hash
    ):
        raise ValueError("typed course semantic evidence session mismatch")
    required_sources = {
        "LX0609-12-01-01": ("admission_record", "first_course_record"),
        "LX0609-01-01-02": (
            "admission_record",
            "diagnosis",
            "admission_record_diagnosis",
        ),
    }[outcome.rule_id]
    observations = tuple(
        item for item in snapshot.observations if item.source_key in required_sources
    )
    length_defect_independent = (
        outcome.rule_id == "LX0609-01-01-02"
        and outcome.status == "non_compliant"
        and any(
            item.criterion_id == "chief_complaint_length"
            and item.status is CriterionStatus.FAILED
            for item in outcome.criterion_results
        )
    )
    refs = tuple(
        item.snapshot_ref.removeprefix("sha256:")
        for item in observations
        if not (
            outcome.rule_id == "LX0609-01-01-02"
            and item.source_key == "admission_record_diagnosis"
            and item.query_state.value == "unavailable"
            and outcome.status in {"compliant", "non_compliant"}
        )
        and not (
            length_defect_independent
            and item.source_key in {"diagnosis", "admission_record_diagnosis"}
            and (
                item.query_state.value == "unavailable"
                or item.completeness.value == "truncated"
            )
        )
    )
    if outcome.status == "compliant":
        dimensions = (*DecisionDimensions.SATISFIED, "requirement_satisfied")
    elif outcome.status == "non_compliant":
        dimensions = (*DecisionDimensions.DEFECT, "requirement_violated")
    elif outcome.status == "evaluation_unknown":
        dimensions = (*DecisionDimensions.APPLICABLE_CONFLICT, "semantic_low_confidence")
    elif outcome.status == "technical_error":
        dimensions = (*DecisionDimensions.ERROR, outcome.reason_code)
    elif outcome.status == "not_applicable":
        dimensions = (*DecisionDimensions.NOT_APPLICABLE, outcome.reason_code)
    else:
        reason_code = (
            outcome.reason_code
            if outcome.reason_code
            in {
                "source_unavailable",
                "source_truncated",
                "source_readiness_unproven",
                "semantic_extraction_unresolved",
            }
            else "required_field_missing"
        )
        dimensions = (*DecisionDimensions.MISSING, reason_code)
    applicability, evidence_state, qc_direction, reason_code = dimensions
    positive_refs = outcome.positive_document_refs
    from ..automatic_material_scope import source_scope
    if outcome.rule_id == "LX0609-01-01-02" and outcome.reason_code in {
        "course_customer_prompt", "semantic_extraction_unresolved",
    }:
        parent_ref = _lx018_frozen_diagnosis_parent(snapshot, materials)
        if parent_ref:
            # 不消耗空备选源；真实通用诊断存在时仍绑定并保留其来源保护。
            refs = (parent_ref,) + tuple(
                item.snapshot_ref.removeprefix("sha256:") for item in observations
                if item.source_key == "diagnosis" and item.query_state.value != "empty"
            )
            if (
                outcome.status == "non_compliant"
                and any(item.actual_value in ("mismatch", "unsupported") for item in outcome.criterion_results)
            ):
                positive_refs = (parent_ref,)
        elif (
            outcome.status == "non_compliant"
            and any(item.actual_value in ("mismatch", "unsupported") for item in outcome.criterion_results)
        ):
            # 已有完整入院记录与有效主诊断（如来自 diagnosis 主表或正文定位）时，放行正向违规判定，
            # 绑定实际入院记录文书引用，不再被自动材料作用域无条件降级为 source_readiness_unproven。
            for document_ref, row in materials.document_rows("admission_record", snapshot=snapshot):
                if single_document_deficiency_evaluable(
                    row,
                    source_key="admission_record",
                    materials=materials,
                    body_fields=("chief_complaint", "complaint", "record_content", "history_of_present_illness"),
                    require_document_id=True,
                ):
                    positive_refs = (document_ref,)
                    break
    if (outcome.rule_id == "LX0609-01-01-02" and outcome.status == "non_compliant"
            and (material_review_active() or source_scope("admission_record") is not None)):
        # 主诉长度由现有原文独立证明，不依赖诊断来源是否供给。
        length = next((item for item in outcome.criterion_results
                       if item.criterion_id == "chief_complaint_length"), None)
        if length is not None and length.status is CriterionStatus.FAILED:
            for document_ref, row in materials.document_rows("admission_record", snapshot=snapshot):
                if not _clean(row.get("document_id")) or usable_documents((row,))[1]:
                    continue
                measured = _lx018_length_criterion_result({"admission_record": [dict(row)]})
                if measured.actual_value is None:
                    continue
                if measured.status is CriterionStatus.FAILED and measured.actual_value == length.actual_value:
                    positive_refs = (document_ref,)
                break  # 与主诉抽取相同，只使用第一条具有主诉的原文。
    refs = tuple(dict.fromkeys((*refs, *positive_refs)))
    return RuleDecision(
        rule_id=outcome.rule_id,
        snapshot_hash=snapshot.snapshot_hash,
        applicability=applicability,
        evidence_state=evidence_state,
        qc_direction=qc_direction,
        reason_code=reason_code,
        fact_refs=refs,
        positive_document_refs=positive_refs,
        evaluator_version="course-semantic-v1",
        confidence=None,
        criterion_results=tuple(
            replace(item, fact_refs=refs) for item in outcome.criterion_results
        ),
    )


def _lx018_frozen_diagnosis_parent(
    snapshot: Luxian0609EvidenceSnapshot, materials: Luxian0609EvidenceMaterialStore,
) -> str:
    """确认子表诊断、所用主诉均能定位至同一份自动冻结入院记录。"""
    child_source = "admission_record_diagnosis"
    allowed_statuses = {
        child_source: {"table_missing", "empty_unconfirmed", "empty"},
        "admission_record": {"available"},
        "diagnosis": {"available", "empty_unconfirmed", "empty"},
    }
    for source, statuses in allowed_statuses.items():
        scope = materials.scope(source)
        if scope is None and material_review_active():
            continue
        if (scope or {}).get("status") not in statuses:
            return ""
    parents = materials.document_rows("admission_record", snapshot=snapshot)
    if len(parents) != 1:
        return ""
    parent_ref, parent = parents[0]
    if not _clean(parent.get("document_id")):
        return ""
    try:
        child_rows = materials.rows(child_source)
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return ""
    if not matches_document_diagnoses(child_source, parent, child_rows):
        # 已落表的结构化诊断带有自己的主键，不能要求它等于从正文派生的行。
        # 仅接受本次副本中每一行均明确归属唯一入院文书的结构化诊断。
        from ..material_review import submitted_sample_has_sources
        from .positive_evidence_admission import usable_documents
        if not (
            child_rows and submitted_sample_has_sources("admission_record", child_source)
            and not usable_documents((parent, *child_rows))[1]
            and all(_clean(row.get("document_id")) == _clean(parent["document_id"]) for row in child_rows)
        ):
            return ""
    state, diagnosis = _lx018_primary_diagnosis_resolution({child_source: list(child_rows)})
    if state != "available" or (state, diagnosis) != _lx018_primary_diagnosis_resolution({
        child_source: list(child_rows), "diagnosis": list(materials.rows("diagnosis")),
    }):
        return ""
    complaint = _lx018_complaint_text({"admission_record": [parent]})
    structured_complaint = _clean(parent.get("chief_complaint") or parent.get("complaint"))
    sections = [
        _clean(value) for label, value in explicit_sections(parent.get("record_content")) if label == "主诉"
    ]
    complaint_grounded = bool(complaint) and (
        complaint == structured_complaint
        or (len(sections) == 1 and complaint == sections[0].rstrip("。；;").strip())
    )
    return parent_ref if complaint_grounded else ""


@budget_guarded_executor
async def execute_luxian_0609_native_course_quality_rules(
    *,
    rule_ids: Sequence[str],
    wrapper_rules: Sequence[Mapping[str, Any]],
    evidence_payload: Mapping[str, Any] | None,
    institute_id: str = "",
    patient_id: str = "",
    visit_id: str = "",
    source_schema: str | None = None,
    llm_client: CourseQualityLLMClient | None,
    evidence_snapshot: Luxian0609EvidenceSnapshot | None = None,
    evidence_materials: Luxian0609EvidenceMaterialStore | None = None,
    decision_rule_ids: Sequence[str] = (),
) -> NativeCourseQualityExecutionResult:
    """按客户目录顺序执行；每条适用语义规则最多调用模型一次。"""

    requested = tuple(
        dict.fromkeys(
            str(rule_id or "").strip().upper()
            for rule_id in rule_ids
            if str(rule_id or "").strip()
        )
    )
    selected = tuple(
        rule_id for rule_id in requested if rule_id in COURSE_QUALITY_RULE_IDS
    )
    if not selected:
        return NativeCourseQualityExecutionResult((), ())

    typed_requested = {
        str(rule_id or "").strip().upper() for rule_id in decision_rule_ids
    }
    if any(
        rule_id not in {
            "LX0609-02-01-03",
            "LX0609-02-01-04",
            "LX0609-02-01-05",
            "LX0609-12-01-01",
            "LX0609-12-01-02",
            "LX0609-01-01-02",
            "LX0609-01-02-02",
        }
        for rule_id in typed_requested
    ) or not typed_requested.issubset(set(selected)):
        raise ValueError("unsupported typed course rule scope")
    typed_selected = tuple(
        rule_id for rule_id in selected if rule_id in typed_requested
    )
    if typed_selected and (
        type(evidence_snapshot) is not Luxian0609EvidenceSnapshot
        or type(evidence_materials) is not Luxian0609EvidenceMaterialStore
        or evidence_materials.snapshot_hash != evidence_snapshot.snapshot_hash
    ):
        raise ValueError("typed course rules require one evidence session")

    documents = _documents(evidence_payload)
    projection_gap_rule_ids = {
        rule_id for rule_id in selected if rule_id not in typed_requested
    } if documents is None else set()
    documents = documents or {}
    facts = _timeline_facts(evidence_payload)
    serious_state = _fact_state(facts, _SERIOUS_FACT_TYPES, _FACT_SOURCE_KEYS)
    critical_state = _fact_state(facts, _CRITICAL_FACT_TYPES, _FACT_SOURCE_KEYS)
    wrappers_by_id = {
        str(wrapper.get("rule_id") or wrapper.get("rule_code") or "")
        .strip()
        .upper(): wrapper
        for wrapper in wrapper_rules
        if isinstance(wrapper, Mapping)
    }

    copy_documents = documents
    copy_source_failure = ""
    coordinates = (institute_id, patient_id, visit_id)
    if "LX0609-12-01-02" in selected and "LX0609-12-01-02" not in projection_gap_rule_ids:
        if not all(str(value or "").strip() for value in coordinates):
            copy_source_failure = "course_comparison_source_unavailable"
        else:
            try:
                complete_documents: dict[str, list[dict[str, Any]]] = {}
                for source_key in _COPY_SOURCES:
                    source_rows = (
                        [dict(row) for row in evidence_materials.rows(source_key)]
                        if evidence_materials is not None
                        else read_luxian_0609_native_source_rows(
                            source_key=source_key,
                            institute_id=institute_id,
                            patient_id=patient_id,
                            visit_id=visit_id,
                            source_schema=source_schema,
                        )
                    )
                    if len(source_rows) >= luxian_0609_native_source_row_limit(
                        source_key
                    ):
                        copy_source_failure = "course_comparison_source_truncated"
                        break
                    complete_documents[source_key] = source_rows
                if not copy_source_failure:
                    copy_documents = complete_documents
            except EvidenceMaterialTruncated:
                copy_source_failure = "course_comparison_source_truncated"
            except Exception:
                copy_source_failure = "course_comparison_source_unavailable"

    results: list[dict[str, Any]] = [
        _result(
            rule_id,
            "data_gap",
            "course_projection_unavailable",
            executor_type="program",
        )
        for rule_id in selected
        if rule_id in projection_gap_rule_ids
    ]
    decisions: list[RuleDecision] = []
    customer_display_facts: list[tuple[str, Mapping[str, Any]]] = []
    llm_call_count = prompt_tokens = completion_tokens = total_tokens = 0
    api_time = 0.0

    def emit_copy(outcome: _CopyRuleOutcome) -> None:
        if "LX0609-12-01-02" in typed_requested:
            assert evidence_snapshot is not None
            assert evidence_materials is not None
            decisions.append(
                _rule_017_decision(
                    outcome=outcome,
                    snapshot=evidence_snapshot,
                    materials=evidence_materials,
                )
            )
            display_facts = _copy_customer_display_facts(outcome)
            if display_facts is not None:
                customer_display_facts.append(("LX0609-12-01-02", display_facts))
        else:
            results.append(_render_copy_outcome(outcome))

    def emit_course_semantic(outcome: _CourseSemanticOutcome) -> None:
        assert evidence_snapshot is not None
        assert evidence_materials is not None
        decisions.append(
            _course_semantic_decision(
                outcome=outcome,
                snapshot=evidence_snapshot,
                materials=evidence_materials,
            )
        )
        if outcome.customer_display_facts is not None:
            customer_display_facts.append(
                (outcome.rule_id, outcome.customer_display_facts)
            )

    async def run_rule(rule_id):
        nonlocal llm_call_count, prompt_tokens, completion_tokens, total_tokens, api_time
        if rule_id in projection_gap_rule_ids:
            return
        if rule_id == "LX0609-02-01-03" and rule_id in typed_requested:
            assert evidence_snapshot is not None
            assert evidence_materials is not None
            course_decision = _rule_007_decision(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
            )
            decisions.append(course_decision)
            if (display_facts := _rule_007_customer_display_facts(
                materials=evidence_materials,
                decision=course_decision,
            )) is not None:
                customer_display_facts.append(("LX0609-02-01-03", display_facts))
            return
        if rule_id in {"LX0609-02-01-04", "LX0609-02-01-05"} and rule_id in typed_requested:
            assert evidence_snapshot is not None
            assert evidence_materials is not None
            severity_execution = await evaluate_rules_008_009_typed(
                rule_id=rule_id,
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                llm_client=llm_client,
                usage_parser=_usage,
            )
            decisions.append(severity_execution.decision)
            customer_display_facts.extend(severity_execution.customer_display_facts)
            llm_call_count += severity_execution.llm_call_count
            prompt_tokens += severity_execution.prompt_tokens
            completion_tokens += severity_execution.completion_tokens
            total_tokens += severity_execution.total_tokens
            api_time += severity_execution.api_time
            return
        if rule_id == "LX0609-01-02-02" and rule_id in typed_requested:
            assert evidence_snapshot is not None
            assert evidence_materials is not None
            differential_execution = await evaluate_rule_077(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                llm_client=llm_client,
            )
            decisions.append(differential_execution.decision)
            llm_call_count += differential_execution.llm_call_count
            prompt_tokens += differential_execution.prompt_tokens
            completion_tokens += differential_execution.completion_tokens
            total_tokens += differential_execution.total_tokens
            api_time += differential_execution.api_time
            return
        if rule_id in {"LX0609-12-01-01", "LX0609-01-01-02"} and rule_id in typed_requested:
            assert evidence_snapshot is not None
            assert evidence_materials is not None
            allow_diag_fallback = False
            if rule_id == "LX0609-01-01-02":
                diag_obs = next(
                    (o for o in evidence_snapshot.observations if o.source_key == "diagnosis"),
                    None,
                )
                adm_obs = next(
                    (o for o in evidence_snapshot.observations if o.source_key == "admission_record"),
                    None,
                )
                has_generic_diag = bool(
                    diag_obs is not None
                    and diag_obs.query_state.value == "available"
                    and (getattr(diag_obs, "record_count", 0) or 0) > 0
                )
                allow_diag_fallback = bool(
                    has_generic_diag
                    or (
                        llm_client is not None
                        and adm_obs is not None
                        and adm_obs.query_state.value == "available"
                    )
                )
            typed_documents, terminal_outcome = _typed_course_semantic_documents(
                rule_id=rule_id,
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                allow_optional_diagnosis_child_fallback=allow_diag_fallback,
            )
            if terminal_outcome is not None:
                emit_course_semantic(terminal_outcome)
                return
            copy_document_refs = ()
            if rule_id == "LX0609-12-01-01":
                fallback = _rule_016_frozen_sections(evidence_snapshot, evidence_materials)
                if fallback is not None:
                    typed_documents, copy_document_refs = fallback
                comparison_material_state = _rule_016_comparison_material_state(
                    typed_documents
                )
                if comparison_material_state == "absent":
                    emit_course_semantic(
                        _CourseSemanticOutcome(
                            rule_id=rule_id,
                            status="not_applicable",
                            reason_code="trigger_absent_complete",
                            executor_type="program",
                        )
                    )
                    return
                if comparison_material_state == "unavailable":
                    emit_course_semantic(
                        _CourseSemanticOutcome(
                            rule_id=rule_id,
                            status="data_gap",
                            reason_code="admission_or_first_course_unavailable",
                            executor_type="program",
                        )
                    )
                    return
            if rule_id == "LX0609-12-01-01":
                copy_coverage = _rule_016_copy_coverage(typed_documents)
                locator_technical_reason = ""
                locator_unresolved_reason = ""
                # P0-1 受控 LLM 原文栏目定位兜底：
                # 1. 优先复用已有结构化字段与单侧确定性栏目解析，仅对真正缺失的目标栏目调用 LLM；
                # 2. 强制核验文书完整性、唯一非空 document_id、跨患者/住院身份隔离及归属边界；
                # 3. 正式复制判定算法完全不变，且不把模型异常/错栏校验失败伪装成正常字段不存在。
                if copy_coverage is None and llm_client is not None and material_review_active():
                    from .course_quality.rules_016_017 import (
                        _RULE_016_ADMISSION_HEADINGS,
                        _RULE_016_UNRESOLVED_HEADING,
                        _admission_body_text,
                        _first_course_body_text,
                    )
                    from .llm_section_locator import locate_document_section_via_llm
                    from .positive_evidence_admission import (
                        document_content_integrity_issue,
                        is_template_or_non_clinical_text,
                    )

                    adm_pairs = evidence_materials.document_rows("admission_record", snapshot=evidence_snapshot)
                    fc_pairs = evidence_materials.document_rows("first_course_record", snapshot=evidence_snapshot)
                    adm_usable, adm_issue = usable_documents(row for _, row in adm_pairs)
                    fc_usable, fc_issue = usable_documents(row for _, row in fc_pairs)
                    if (
                        not adm_issue
                        and not fc_issue
                        and len(adm_usable) == 1
                        and len(fc_usable) == 1
                        and _clean(adm_usable[0].get("document_id"))
                        and _clean(fc_usable[0].get("document_id"))
                    ):
                        adm_ref, adm_row = next((ref, row) for ref, row in adm_pairs if row is adm_usable[0])
                        fc_ref, fc_row = next((ref, row) for ref, row in fc_pairs if row is fc_usable[0])
                        case_id_key = "|".join(
                            (
                                _clean(getattr(evidence_snapshot, "institute_id", "")),
                                _clean(getattr(evidence_snapshot, "patient_id", "")),
                                _clean(getattr(evidence_snapshot, "visit_id", "")),
                            )
                        )

                        def _has_only_nested_or_quoted_canonical_heading(
                            raw_text: Any,
                            *,
                            label: str,
                        ) -> bool:
                            if not isinstance(raw_text, str) or not raw_text.strip():
                                return False
                            from .cache_document_source_adapter import (
                                _Text,
                                _classify_heading_match,
                                _closed_parenthesis_spans,
                                _compiled_section_spec,
                                _heading_token_start,
                                _in_closed_span,
                                _inside_local_parenthesis,
                                _inside_unclosed_quote,
                            )

                            plain = raw_text
                            if re.search(r"</?(?:p|div|br|table|tr|li|span|style|script)\b", raw_text, re.I):
                                parser = _Text()
                                parser.feed(raw_text)
                                plain = "".join(parser.parts)
                            pattern, _ = _compiled_section_spec((label,))
                            hits = list(pattern.finditer(plain))
                            if not hits:
                                return False
                            closed_parens = _closed_parenthesis_spans(plain)
                            saw_nested_or_quoted = False
                            for m in hits:
                                tstart = _heading_token_start(m)
                                in_closed, _ = _in_closed_span(tstart, closed_parens)
                                cls = _classify_heading_match(
                                    plain, m, None, in_closed_paren=in_closed,
                                )
                                if cls == "valid":
                                    return False
                                if (
                                    cls == "outer_colon_nested"
                                    or in_closed
                                    or _inside_unclosed_quote(plain, tstart)
                                    or _inside_local_parenthesis(plain, tstart)
                                ):
                                    saw_nested_or_quoted = True
                                else:
                                    # 如“本病例特点：”等前附前缀的非常规标题，不属于嵌套引用，应放行给 LLM 定位。
                                    return False
                            return saw_nested_or_quoted

                        def _deterministic_single_side(
                            row: Mapping[str, Any],
                            *,
                            field: str,
                            label: str,
                            additional_headings: tuple[str, ...],
                            substantive_fn: Any,
                        ) -> tuple[str, bool]:
                            """返回 (extracted_text, skip_llm)。"""
                            val = _clean(row.get(field))
                            if val:
                                if (
                                    not document_content_integrity_issue(
                                        row, texts=(val,), uses_full_body=False, field_name=field
                                    )
                                    and substantive_fn({field: val})
                                    and not is_template_or_non_clinical_text(val)
                                ):
                                    return val, True
                                return "", True
                            if document_content_integrity_issue(
                                row, texts=(row.get("record_content"),), uses_full_body=True
                            ):
                                return "", True
                            sections = [
                                text
                                for heading, text in explicit_sections(
                                    row.get("record_content"),
                                    additional_headings=additional_headings,
                                )
                                if heading == label
                            ]
                            if len(sections) > 1:
                                # 确定性检测到重复顶层同名栏目，存在归属歧义，跳过 LLM。
                                return "", True
                            if len(sections) == 1:
                                cand = sections[0]
                                if not cand.strip() or is_template_or_non_clinical_text(cand):
                                    # 确定性检测到显式空栏目或模板占位，跳过 LLM。
                                    return "", True
                                if (
                                    not document_content_integrity_issue(row, texts=(cand,), uses_full_body=True)
                                    and substantive_fn({field: cand})
                                    and not _RULE_016_UNRESOLVED_HEADING.search(cand)
                                ):
                                    return cand, True
                                return "", False
                            if _has_only_nested_or_quoted_canonical_heading(
                                row.get("record_content"), label=label
                            ):
                                # 标准栏目标题仅出现在外层冒号嵌套/引号/括号摘录中，无顶层栏目，跳过 LLM。
                                return "", True
                            return "", False

                        adm_hpi, adm_skip_llm = _deterministic_single_side(
                            adm_row,
                            field="history_of_present_illness",
                            label="现病史",
                            additional_headings=_RULE_016_ADMISSION_HEADINGS,
                            substantive_fn=_admission_body_text,
                        )
                        fc_char, fc_skip_llm = _deterministic_single_side(
                            fc_row,
                            field="case_characteristic",
                            label="病例特点",
                            additional_headings=(),
                            substantive_fn=_first_course_body_text,
                        )

                        adm_body_ok = (
                            not adm_skip_llm
                            and isinstance(adm_row.get("record_content"), str)
                            and bool(adm_row["record_content"].strip())
                            and not document_content_integrity_issue(
                                adm_row, texts=(adm_row.get("record_content"),), uses_full_body=True
                            )
                        )
                        fc_body_ok = (
                            not fc_skip_llm
                            and isinstance(fc_row.get("record_content"), str)
                            and bool(fc_row["record_content"].strip())
                            and not document_content_integrity_issue(
                                fc_row, texts=(fc_row.get("record_content"),), uses_full_body=True
                            )
                        )

                        if not adm_hpi and adm_body_ok:
                            loc_adm = await locate_document_section_via_llm(
                                snapshot_hash=evidence_snapshot.snapshot_hash,
                                source_key="admission_record",
                                document_id=_clean(adm_row.get("document_id")),
                                record_content=adm_row["record_content"],
                                section_label="现病史",
                                llm_client=llm_client,
                                allowed_scope_tag="LX0609-12-01-01",
                                case_identity=case_id_key,
                            )
                            llm_call_count += loc_adm.llm_call_count
                            prompt_tokens += loc_adm.prompt_tokens
                            completion_tokens += loc_adm.completion_tokens
                            total_tokens += loc_adm.total_tokens
                            api_time += loc_adm.api_time
                            if loc_adm.status == "found":
                                adm_hpi = loc_adm.section_text
                            elif loc_adm.status == "technical_error":
                                locator_technical_reason = loc_adm.reason_code or "model_transport_error"
                            elif loc_adm.status in {"verification_failed", "ambiguous", "unknown"}:
                                locator_unresolved_reason = loc_adm.reason_code or "semantic_extraction_unresolved"

                        if not fc_char and fc_body_ok and not locator_technical_reason:
                            loc_fc = await locate_document_section_via_llm(
                                snapshot_hash=evidence_snapshot.snapshot_hash,
                                source_key="first_course_record",
                                document_id=_clean(fc_row.get("document_id")),
                                record_content=fc_row["record_content"],
                                section_label="病例特点",
                                llm_client=llm_client,
                                allowed_scope_tag="LX0609-12-01-01",
                                case_identity=case_id_key,
                            )
                            llm_call_count += loc_fc.llm_call_count
                            prompt_tokens += loc_fc.prompt_tokens
                            completion_tokens += loc_fc.completion_tokens
                            total_tokens += loc_fc.total_tokens
                            api_time += loc_fc.api_time
                            if loc_fc.status == "found":
                                fc_char = loc_fc.section_text
                            elif loc_fc.status == "technical_error":
                                locator_technical_reason = loc_fc.reason_code or "model_transport_error"
                            elif loc_fc.status in {"verification_failed", "ambiguous", "unknown"}:
                                locator_unresolved_reason = locator_unresolved_reason or loc_fc.reason_code or "semantic_extraction_unresolved"

                        if adm_hpi and fc_char:
                            typed_documents = {
                                "admission_record": [{**dict(adm_row), "history_of_present_illness": adm_hpi}],
                                "first_course_record": [{**dict(fc_row), "case_characteristic": fc_char}],
                            }
                            copy_document_refs = (adm_ref, fc_ref)
                            copy_coverage = _rule_016_copy_coverage(typed_documents)
                if copy_coverage is not None:
                    exact_copy = copy_coverage >= _RULE_016_EXACT_MATCH
                    emit_course_semantic(
                        _CourseSemanticOutcome(
                            rule_id=rule_id,
                            status=(
                                "non_compliant" if exact_copy else "compliant"
                            ),
                            reason_code=(
                                "copy_sections_completely_identical"
                                if exact_copy
                                else "copy_sections_not_completely_identical"
                            ),
                            executor_type="program",
                            customer_display_facts=_rule_016_customer_display_facts(
                                typed_documents,
                                copy_coverage=copy_coverage,
                            ),
                            positive_document_refs=copy_document_refs if exact_copy else (),
                        )
                    )
                    return
                if locator_technical_reason:
                    emit_course_semantic(
                        _CourseSemanticOutcome(
                            rule_id=rule_id,
                            status="technical_error",
                            reason_code=locator_technical_reason,
                            executor_type="llm",
                        )
                    )
                    return
                emit_course_semantic(
                    _CourseSemanticOutcome(
                        rule_id=rule_id,
                        status="data_gap",
                        reason_code=(
                            "semantic_extraction_unresolved"
                            if locator_unresolved_reason
                            else "copy_sections_unavailable"
                        ),
                        executor_type="program",
                    )
                )
                return
            if rule_id == "LX0609-01-01-02":
                # P0-1 受控 LLM 原文栏目定位兜底：仅在正式材料复核态、结构化与确定性栏目提取均缺失、
                # 且原文具备有效 document_id 与非嵌套非常规排版候选时触发。
                if (
                    llm_client is not None
                    and material_review_active()
                    and len(typed_documents.get("admission_record") or ()) == 1
                ):
                    adm_row = typed_documents["admission_record"][0]
                    adm_body = adm_row.get("record_content")
                    if _clean(adm_row.get("document_id")) and isinstance(adm_body, str) and adm_body.strip():
                        from .llm_section_locator import locate_document_section_via_llm
                        from .cache_document_source_adapter import (
                            _NUMBERED,
                            explicit_sections as _explicit_sections,
                        )

                        det_sections = _explicit_sections(adm_body)
                        det_labels = {lbl for lbl, _ in det_sections}
                        has_foreign_wrapper = bool(
                            re.search(
                                r"(?:外院病历摘录|外院记录|引述外院|既往参考)\s*[:：]",
                                adm_body,
                            )
                        )
                        has_struct_cc = bool(_clean(adm_row.get("chief_complaint") or adm_row.get("complaint")))
                        should_locate_cc = (
                            not has_struct_cc
                            and not _lx018_complaint_text(typed_documents)
                            and "主诉" not in det_labels
                            and not has_foreign_wrapper
                            and bool(re.search(r"主\s*诉", adm_body))
                            and not bool(re.search(r"[“\"「（(][^”\"」）)\r\n]{0,6}主\s*诉", adm_body))
                        )
                        case_id_key_018 = "|".join(
                            (
                                _clean(getattr(evidence_snapshot, "institute_id", "")),
                                _clean(getattr(evidence_snapshot, "patient_id", "")),
                                _clean(getattr(evidence_snapshot, "visit_id", "")),
                            )
                        )
                        if should_locate_cc:
                            loc_cc = await locate_document_section_via_llm(
                                snapshot_hash=evidence_snapshot.snapshot_hash,
                                source_key="admission_record",
                                document_id=_clean(adm_row.get("document_id")),
                                record_content=adm_body,
                                section_label="主诉",
                                llm_client=llm_client,
                                allowed_scope_tag="LX0609-01-01-02",
                                case_identity=case_id_key_018,
                            )
                            llm_call_count += loc_cc.llm_call_count
                            prompt_tokens += loc_cc.prompt_tokens
                            completion_tokens += loc_cc.completion_tokens
                            total_tokens += loc_cc.total_tokens
                            api_time += loc_cc.api_time
                            if loc_cc.status == "found" and loc_cc.section_text.strip():
                                cleaned_cc = _clean(loc_cc.section_text).rstrip("。；;").strip()
                                if cleaned_cc:
                                    typed_documents = {
                                        **typed_documents,
                                        "admission_record": [{**dict(adm_row), "chief_complaint": cleaned_cc}],
                                    }
                                    adm_row = typed_documents["admission_record"][0]

                        diag_state, _ = _lx018_primary_diagnosis_resolution(typed_documents)
                        should_locate_diag = (
                            diag_state == "missing"
                            and not ({"初步诊断", "入院诊断"} & det_labels)
                            and not has_foreign_wrapper
                            and bool(re.search(r"(?:初\s*步\s*诊\s*断|入\s*院\s*诊\s*断)", adm_body))
                        )
                        if should_locate_diag:
                            loc_diag = await locate_document_section_via_llm(
                                snapshot_hash=evidence_snapshot.snapshot_hash,
                                source_key="admission_record",
                                document_id=_clean(adm_row.get("document_id")),
                                record_content=adm_body,
                                section_label="初步诊断",
                                llm_client=llm_client,
                                allowed_scope_tag="LX0609-01-01-02",
                                case_identity=case_id_key_018,
                            )
                            llm_call_count += loc_diag.llm_call_count
                            prompt_tokens += loc_diag.prompt_tokens
                            completion_tokens += loc_diag.completion_tokens
                            total_tokens += loc_diag.total_tokens
                            api_time += loc_diag.api_time
                            if loc_diag.status == "found" and loc_diag.section_text.strip():
                                raw_diag = loc_diag.section_text.strip()
                                positions = list(_NUMBERED.finditer(raw_diag))
                                if positions and not raw_diag[: positions[0].start()].strip():
                                    parsed_items = [
                                        (
                                            m["number"],
                                            raw_diag[
                                                m.end() : positions[i + 1].start()
                                                if i + 1 < len(positions)
                                                else None
                                            ].strip(),
                                        )
                                        for i, m in enumerate(positions)
                                    ]
                                else:
                                    parsed_items = [
                                        (None, part.strip())
                                        for part in re.split(r"[\r\n；;]+", raw_diag)
                                        if part.strip()
                                    ]
                                derived_rows = [
                                    {
                                        "document_id": _clean(adm_row.get("document_id")),
                                        "diagnosis_type": "初步诊断",
                                        "diagnosis_name": name,
                                        "source_table": "admission_record",
                                        **({"diagnosis_no": num} if num is not None else {}),
                                        "source_field": "record_content",
                                        "source_section": "初步诊断",
                                    }
                                    for num, name in parsed_items
                                    if name
                                ]
                                if derived_rows:
                                    typed_documents = {
                                        **typed_documents,
                                        "admission_record_diagnosis": derived_rows,
                                    }
                terminal_outcome = _lx018_pre_model_outcome(typed_documents)
                if terminal_outcome is not None:
                    emit_course_semantic(terminal_outcome)
                    return
            context = _context(rule_id, typed_documents)
            wrapper = wrappers_by_id.get(rule_id)
            if (
                not context
                or (
                    rule_id != "LX0609-01-01-02"
                    and (
                        wrapper is None
                        or not _clean(wrapper.get("custom_prompt"))
                    )
                )
            ):
                emit_course_semantic(
                    _CourseSemanticOutcome(
                        rule_id=rule_id,
                        status="data_gap",
                        reason_code="course_prompt_input_unavailable",
                        executor_type="program",
                    )
                )
                return
            length_result = (
                _lx018_length_criterion_result(typed_documents)
                if rule_id == "LX0609-01-01-02"
                else None
            )
            if llm_client is None:
                unresolved_semantic = (
                    _lx018_unknown_semantic_result("model_transport_error")
                    if rule_id == "LX0609-01-01-02"
                    else None
                )
                emit_course_semantic(
                    _CourseSemanticOutcome(
                        rule_id=rule_id,
                        status=(
                            "non_compliant"
                            if length_result is not None
                            and length_result.status is CriterionStatus.FAILED
                            else "technical_error"
                            if rule_id == "LX0609-01-01-02"
                            else "data_gap"
                        ),
                        reason_code=(
                            "requirement_violated"
                            if length_result is not None
                            and length_result.status is CriterionStatus.FAILED
                            else "model_transport_error"
                            if rule_id == "LX0609-01-01-02"
                            else "course_llm_unavailable"
                        ),
                        executor_type="program",
                        criterion_results=(
                            (length_result, unresolved_semantic)
                            if length_result is not None
                            and unresolved_semantic is not None
                            else ()
                        ),
                    )
                )
                return
            llm_call_count += 1
            try:
                response = await llm_client.generate(
                    _lx018_prompt(context=context)
                    if rule_id == "LX0609-01-01-02"
                    else _prompt(wrapper, context=context),
                    **(
                        {
                            "max_completion_tokens": 600,
                            "allow_length_retry": False,
                            **_lx018_output_options(llm_client),
                        }
                        if rule_id == "LX0609-01-01-02"
                        else {}
                    ),
                )
            except Exception as error:
                unresolved_semantic = (
                    _lx018_unknown_semantic_result(luxian_0609_llm_call_failure_reason(error))
                    if rule_id == "LX0609-01-01-02"
                    else None
                )
                emit_course_semantic(
                    _CourseSemanticOutcome(
                        rule_id=rule_id,
                        status=(
                            "non_compliant"
                            if length_result is not None
                            and length_result.status is CriterionStatus.FAILED
                            else "technical_error"
                            if rule_id == "LX0609-01-01-02"
                            else "technical_error"
                        ),
                        reason_code=(
                            "requirement_violated"
                            if length_result is not None
                            and length_result.status is CriterionStatus.FAILED
                            else luxian_0609_llm_call_failure_reason(error)
                        ),
                        executor_type="llm",
                        criterion_results=(
                            (length_result, unresolved_semantic)
                            if length_result is not None
                            and unresolved_semantic is not None
                            else ()
                        ),
                    )
                )
                return
            prompt, completion, total, elapsed = _usage(response)
            prompt_tokens += prompt
            completion_tokens += completion
            total_tokens += total
            api_time += elapsed
            is_compliant = _parse_is_compliant(response)
            if rule_id == "LX0609-01-01-02":
                chief_complaint = _lx018_complaint_text(typed_documents)
                atomic_result = _lx018_atomic_semantic_result(
                    response, chief_complaint=chief_complaint,
                )
                if atomic_result is None:
                    # 018 原子事实协议解析失败时定向纠偏重试 1 次（强调主诉原文逐字截取与合法枚举），
                    # 仍失败则失败关闭为 model_invalid_output。
                    logger.warning(
                        "LX0609 01-01-02 原子事实首次校验未通过: category=%s",
                        _lx018_failure_category(
                            response, chief_complaint=chief_complaint
                        ),
                    )
                    llm_call_count += 1
                    try:
                        retry_response = await llm_client.generate(
                            _lx018_retry_prompt(
                                context=context,
                                previous_response=response,
                                chief_complaint=chief_complaint,
                            ),
                            max_completion_tokens=600,
                            allow_length_retry=False,
                            **_lx018_output_options(llm_client),
                        )
                    except Exception as retry_error:
                        unresolved_semantic = _lx018_unknown_semantic_result(
                            luxian_0609_llm_call_failure_reason(retry_error)
                        )
                        emit_course_semantic(
                            _CourseSemanticOutcome(
                                rule_id=rule_id,
                                status=(
                                    "non_compliant"
                                    if length_result is not None
                                    and length_result.status is CriterionStatus.FAILED
                                    else "technical_error"
                                ),
                                reason_code=(
                                    "requirement_violated"
                                    if length_result is not None
                                    and length_result.status is CriterionStatus.FAILED
                                    else luxian_0609_llm_call_failure_reason(retry_error)
                                ),
                                executor_type="llm",
                                prompt_tokens=prompt,
                                completion_tokens=completion,
                                total_tokens=total,
                                api_time=elapsed,
                                criterion_results=(
                                    (length_result, unresolved_semantic)
                                    if length_result is not None
                                    else ()
                                ),
                            )
                        )
                        return
                    r_prompt, r_completion, r_total, r_elapsed = _usage(retry_response)
                    prompt += r_prompt
                    completion += r_completion
                    total += r_total
                    elapsed += r_elapsed
                    prompt_tokens += r_prompt
                    completion_tokens += r_completion
                    total_tokens += r_total
                    api_time += r_elapsed
                    atomic_result = _lx018_atomic_semantic_result(
                        retry_response, chief_complaint=chief_complaint,
                    )
                if atomic_result is None:
                    logger.warning(
                        "LX0609 01-01-02 原子事实重试校验仍未通过: category=%s",
                        _lx018_failure_category(
                            retry_response, chief_complaint=chief_complaint
                        ),
                    )
                    unresolved_semantic = _lx018_unknown_semantic_result(
                        "model_invalid_output"
                    )
                    emit_course_semantic(
                        _CourseSemanticOutcome(
                            rule_id=rule_id,
                            status=(
                                "non_compliant"
                                if length_result is not None
                                and length_result.status is CriterionStatus.FAILED
                                else "technical_error"
                            ),
                            reason_code=(
                                "requirement_violated"
                                if length_result is not None
                                and length_result.status is CriterionStatus.FAILED
                                else "model_invalid_output"
                            ),
                            executor_type="llm",
                            prompt_tokens=prompt,
                            completion_tokens=completion,
                            total_tokens=total,
                            api_time=elapsed,
                            criterion_results=(
                                (length_result, unresolved_semantic)
                                if length_result is not None
                                else ()
                            ),
                        )
                    )
                    return
                semantic_result, _relation_state = atomic_result
                assert length_result is not None
                if length_result.status is CriterionStatus.FAILED:
                    # 已确定的长度缺陷不依赖语义子项完成；保留语义 unknown。
                    status = "non_compliant"
                elif semantic_result.status is CriterionStatus.UNKNOWN:
                    status = "data_gap"
                elif semantic_result.status is CriterionStatus.FAILED:
                    status = "non_compliant"
                elif (
                    length_result.status is CriterionStatus.PASSED
                    and semantic_result.status is CriterionStatus.PASSED
                ):
                    status = "compliant"
                else:
                    status = "data_gap"
                emit_course_semantic(
                    _CourseSemanticOutcome(
                        rule_id=rule_id,
                        status=status,
                        reason_code=(
                            "semantic_extraction_unresolved"
                            if status == "data_gap"
                            else "requirement_violated"
                            if length_result.status is CriterionStatus.FAILED
                            else "course_customer_prompt"
                        ),
                        executor_type="llm",
                        prompt_tokens=prompt,
                        completion_tokens=completion,
                        total_tokens=total,
                        api_time=elapsed,
                        criterion_results=(length_result, semantic_result),
                    )
                )
                return
            if is_compliant is None:
                emit_course_semantic(
                    _CourseSemanticOutcome(
                        rule_id=rule_id,
                        status="technical_error",
                        reason_code="model_invalid_output",
                        executor_type="llm",
                        prompt_tokens=prompt,
                        completion_tokens=completion,
                        total_tokens=total,
                        api_time=elapsed,
                    )
                )
                return
            emit_course_semantic(
                _CourseSemanticOutcome(
                    rule_id=rule_id,
                    status="compliant" if is_compliant else "non_compliant",
                    reason_code="course_customer_prompt",
                    executor_type="llm",
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    total_tokens=total,
                    api_time=elapsed,
                )
            )
            return
        if rule_id == "LX0609-12-01-02":
            if copy_source_failure:
                emit_copy(
                    _CopyRuleOutcome(
                        status="data_gap",
                        reason_code=copy_source_failure,
                        executor_type="program",
                        safe_metadata={},
                    )
                )
                return
            copy_outcome = await _assess_copy_with_special_form_llm(
                copy_documents,
                source_complete=copy_documents is not documents,
                llm_client=llm_client,
            )
            llm_call_count += copy_outcome.llm_call_count
            prompt_tokens += copy_outcome.prompt_tokens
            completion_tokens += copy_outcome.completion_tokens
            total_tokens += copy_outcome.total_tokens
            api_time += copy_outcome.api_time
            emit_copy(copy_outcome)
            return

        controlled_fact = ""
        if rule_id == "LX0609-02-01-03":
            outcome = evaluate_rule_007_legacy(
                serious_state=serious_state,
                critical_state=critical_state,
                institute_id=institute_id,
                patient_id=patient_id,
                visit_id=visit_id,
                source_schema=source_schema,
                unstable_order_reader=has_luxian_0609_current_visit_unstable_order,
                source_row_reader=read_luxian_0609_native_source_rows,
                source_row_limit=luxian_0609_native_source_row_limit,
                evidence_snapshot=evidence_snapshot,
                evidence_materials=evidence_materials,
            )
            results.append(
                _result(
                    rule_id,
                    outcome.status,
                    outcome.reason_code,
                    executor_type="program",
                )
            )
            return
        elif rule_id == "LX0609-02-01-04":
            if serious_state == "absent":
                results.append(
                    _result(
                        rule_id,
                        "not_applicable",
                        "serious_order_fact_absent",
                        executor_type="program",
                    )
                )
                return
            if serious_state != "present":
                results.append(
                    _result(
                        rule_id,
                        "data_gap",
                        "serious_order_fact_unavailable",
                        executor_type="program",
                    )
                )
                return
            if not _timeline_ready(documents):
                results.append(
                    _result(
                        rule_id,
                        "data_gap",
                        "course_timeline_unavailable",
                        executor_type="program",
                    )
                )
                return
            controlled_fact = "当前就诊存在病重医嘱"
        elif rule_id == "LX0609-02-01-05":
            if critical_state == "absent":
                results.append(
                    _result(
                        rule_id,
                        "not_applicable",
                        "critical_order_fact_absent",
                        executor_type="program",
                    )
                )
                return
            if critical_state != "present":
                results.append(
                    _result(
                        rule_id,
                        "data_gap",
                        "critical_order_fact_unavailable",
                        executor_type="program",
                    )
                )
                return
            if not _timeline_ready(documents):
                results.append(
                    _result(
                        rule_id,
                        "data_gap",
                        "course_timeline_unavailable",
                        executor_type="program",
                    )
                )
                return
            controlled_fact = "当前就诊存在病危医嘱"
        elif rule_id == "LX0609-12-01-01":
            comparison_material_state = _rule_016_comparison_material_state(documents)
            if comparison_material_state == "absent":
                results.append(
                    _result(
                        rule_id,
                        "not_applicable",
                        "trigger_absent_complete",
                        executor_type="program",
                    )
                )
                return
            if comparison_material_state == "unavailable":
                results.append(
                    _result(
                        rule_id,
                        "data_gap",
                        "admission_or_first_course_unavailable",
                        executor_type="program",
                    )
                )
                return
            copy_coverage = _rule_016_copy_coverage(documents)
            if copy_coverage is None:
                results.append(
                    _result(
                        rule_id,
                        "data_gap",
                        "copy_sections_unavailable",
                        executor_type="program",
                    )
                )
                return
            exact_copy = copy_coverage >= _RULE_016_EXACT_MATCH
            results.append(
                _result(
                    rule_id,
                    "non_compliant" if exact_copy else "compliant",
                    (
                        "copy_sections_completely_identical"
                        if exact_copy
                        else "copy_sections_not_completely_identical"
                    ),
                    executor_type="program",
                )
            )
            return
        elif rule_id == "LX0609-01-01-02":
            terminal_outcome = _lx018_pre_model_outcome(documents)
            if terminal_outcome is not None:
                results.append(
                    _result(
                        rule_id,
                        terminal_outcome.status,
                        terminal_outcome.reason_code,
                        executor_type=terminal_outcome.executor_type,
                        criterion_results=terminal_outcome.criterion_results,
                    )
                )
                return

        context = _context(rule_id, documents, controlled_fact=controlled_fact)
        wrapper = wrappers_by_id.get(rule_id)
        if (
            not context
            or (
                rule_id != "LX0609-01-01-02"
                and (
                    wrapper is None
                    or not _clean(wrapper.get("custom_prompt"))
                )
            )
        ):
            results.append(
                _result(
                    rule_id,
                    "data_gap",
                    "course_prompt_input_unavailable",
                    executor_type="program",
                )
            )
            return
        length_result = (
            _lx018_length_criterion_result(documents)
            if rule_id == "LX0609-01-01-02"
            else None
        )
        if llm_client is None:
            unresolved_semantic = (
                _lx018_unknown_semantic_result("model_transport_error")
                if rule_id == "LX0609-01-01-02"
                else None
            )
            results.append(
                _result(
                    rule_id,
                    (
                        "non_compliant"
                        if length_result is not None
                        and length_result.status is CriterionStatus.FAILED
                        else "technical_error"
                        if rule_id == "LX0609-01-01-02"
                        else "data_gap"
                    ),
                    (
                        "requirement_violated"
                        if length_result is not None
                        and length_result.status is CriterionStatus.FAILED
                        else "model_transport_error"
                        if rule_id == "LX0609-01-01-02"
                        else "course_llm_unavailable"
                    ),
                    executor_type="program",
                    criterion_results=(
                        (length_result, unresolved_semantic)
                        if length_result is not None
                        and unresolved_semantic is not None
                        else ()
                    ),
                )
            )
            return
        llm_call_count += 1
        try:
            response = await llm_client.generate(
                _lx018_prompt(context=context)
                if rule_id == "LX0609-01-01-02"
                else _prompt(wrapper, context=context),
                **(
                    {
                        "max_completion_tokens": 600,
                        "allow_length_retry": False,
                        **_lx018_output_options(llm_client),
                    }
                    if rule_id == "LX0609-01-01-02"
                    else {}
                ),
            )
        except Exception as error:
            unresolved_semantic = (
                _lx018_unknown_semantic_result(luxian_0609_llm_call_failure_reason(error))
                if rule_id == "LX0609-01-01-02"
                else None
            )
            results.append(
                _result(
                    rule_id,
                    (
                        "non_compliant"
                        if length_result is not None
                        and length_result.status is CriterionStatus.FAILED
                        else "technical_error"
                        if rule_id == "LX0609-01-01-02"
                        else "data_gap"
                    ),
                    (
                        "requirement_violated"
                        if length_result is not None
                        and length_result.status is CriterionStatus.FAILED
                        else luxian_0609_llm_call_failure_reason(error)
                        if rule_id == "LX0609-01-01-02"
                        else "course_llm_failure"
                    ),
                    executor_type="llm",
                    criterion_results=(
                        (length_result, unresolved_semantic)
                        if length_result is not None
                        and unresolved_semantic is not None
                        else ()
                    ),
                )
            )
            return
        prompt, completion, total, elapsed = _usage(response)
        prompt_tokens += prompt
        completion_tokens += completion
        total_tokens += total
        api_time += elapsed
        is_compliant = _parse_is_compliant(response)
        if rule_id != "LX0609-01-01-02" and is_compliant is None:
            results.append(
                _result(
                    rule_id,
                    "data_gap",
                    "course_llm_invalid_output",
                    executor_type="llm",
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    total_tokens=total,
                    api_time=elapsed,
                )
            )
            return
        if rule_id == "LX0609-01-01-02":
            chief_complaint = _lx018_complaint_text(documents)
            atomic_result = _lx018_atomic_semantic_result(
                response, chief_complaint=chief_complaint,
            )
            if atomic_result is None:
                logger.warning(
                    "LX0609 01-01-02 原子事实首次校验未通过: category=%s",
                    _lx018_failure_category(response, chief_complaint=chief_complaint),
                )
                llm_call_count += 1
                try:
                    retry_response = await llm_client.generate(
                        _lx018_retry_prompt(
                            context=context,
                            previous_response=response,
                            chief_complaint=chief_complaint,
                        ),
                        max_completion_tokens=600,
                        allow_length_retry=False,
                        **_lx018_output_options(llm_client),
                    )
                except Exception as retry_error:
                    unresolved_semantic = _lx018_unknown_semantic_result(
                        luxian_0609_llm_call_failure_reason(retry_error)
                    )
                    results.append(
                        _result(
                            rule_id,
                            (
                                "non_compliant"
                                if length_result is not None
                                and length_result.status is CriterionStatus.FAILED
                                else "technical_error"
                            ),
                            (
                                "requirement_violated"
                                if length_result is not None
                                and length_result.status is CriterionStatus.FAILED
                                else luxian_0609_llm_call_failure_reason(retry_error)
                            ),
                            executor_type="llm",
                            prompt_tokens=prompt,
                            completion_tokens=completion,
                            total_tokens=total,
                            api_time=elapsed,
                            criterion_results=(
                                (length_result, unresolved_semantic)
                                if length_result is not None
                                else ()
                            ),
                        )
                    )
                    return
                r_prompt, r_completion, r_total, r_elapsed = _usage(retry_response)
                prompt += r_prompt
                completion += r_completion
                total += r_total
                elapsed += r_elapsed
                prompt_tokens += r_prompt
                completion_tokens += r_completion
                total_tokens += r_total
                api_time += r_elapsed
                atomic_result = _lx018_atomic_semantic_result(
                    retry_response, chief_complaint=chief_complaint,
                )
            if atomic_result is None:
                logger.warning(
                    "LX0609 01-01-02 原子事实重试校验仍未通过: category=%s",
                    _lx018_failure_category(retry_response, chief_complaint=chief_complaint),
                )
                unresolved_semantic = _lx018_unknown_semantic_result(
                    "model_invalid_output"
                )
                results.append(
                    _result(
                        rule_id,
                        (
                            "non_compliant"
                            if length_result is not None
                            and length_result.status is CriterionStatus.FAILED
                            else "technical_error"
                        ),
                        (
                            "requirement_violated"
                            if length_result is not None
                            and length_result.status is CriterionStatus.FAILED
                            else "model_invalid_output"
                        ),
                        executor_type="llm",
                        prompt_tokens=prompt,
                        completion_tokens=completion,
                        total_tokens=total,
                        api_time=elapsed,
                        criterion_results=(
                            (length_result, unresolved_semantic)
                            if length_result is not None
                            else ()
                        ),
                    )
                )
                return
            semantic_result, _relation_state = atomic_result
            assert length_result is not None
            if semantic_result.status is CriterionStatus.UNKNOWN:
                status = "data_gap"
            elif semantic_result.status is CriterionStatus.FAILED:
                status = "non_compliant"
            elif length_result.status is CriterionStatus.FAILED:
                status = "non_compliant"
            elif (
                length_result.status is CriterionStatus.PASSED
                and semantic_result.status is CriterionStatus.PASSED
            ):
                status = "compliant"
            else:
                status = "data_gap"
            results.append(
                _result(
                    rule_id,
                    status,
                    (
                        "source_readiness_unproven"
                        if status == "data_gap"
                        else "course_customer_prompt"
                    ),
                    executor_type="llm",
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    total_tokens=total,
                    api_time=elapsed,
                    criterion_results=(length_result, semantic_result),
                )
            )
            return
        status = "compliant" if is_compliant else "non_compliant"
        extra_metadata: Mapping[str, Any] | None = None
        results.append(
            _result(
                rule_id,
                status,
                "course_customer_prompt",
                executor_type="llm",
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=total,
                api_time=elapsed,
                extra_metadata=extra_metadata,
            )
        )

    def emit_budget_failure(rule_id, error):
        # 仅承接受影响规则，不能丢弃已完成的兄弟规则；临床判断仍由本执行器负责。
        results[:] = [item for item in results if item['rule_id'] != rule_id]
        decisions[:] = [item for item in decisions if item.rule_id != rule_id]
        customer_display_facts[:] = [item for item in customer_display_facts if item[0] != rule_id]
        if rule_id in typed_requested:
            decisions.append(RuleDecision(
                rule_id=rule_id, snapshot_hash=evidence_snapshot.snapshot_hash,
                applicability=ApplicabilityState.ERROR, evidence_state=EvidenceState.TECHNICAL_ERROR,
                qc_direction=QcDirection.UNKNOWN, reason_code=error.code, fact_refs=(),
                evaluator_version='course-context-budget-v1'))
        else:
            results.append(_result(rule_id, 'technical_error', error.code, executor_type='program'))

    async def _run_scoped_rule(target_rule_id: str) -> None:
        with budget_rule_scope(
            lambda error, rid=target_rule_id: emit_budget_failure(rid, error)
        ):
            await run_rule(target_rule_id)

    from .llm_section_locator import section_locator_session

    with section_locator_session(enabled=True):
        if len(selected) <= 1:
            for rule_id in selected:
                await _run_scoped_rule(rule_id)
        else:
            tasks = [asyncio.create_task(_run_scoped_rule(rule_id)) for rule_id in selected]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

    order = {rule_id: index for index, rule_id in enumerate(selected)}
    results.sort(key=lambda item: order.get(item["rule_id"], len(order)))
    decisions.sort(key=lambda item: order.get(item.rule_id, len(order)))
    customer_display_facts.sort(key=lambda item: order.get(item[0], len(order)))

    return NativeCourseQualityExecutionResult(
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
