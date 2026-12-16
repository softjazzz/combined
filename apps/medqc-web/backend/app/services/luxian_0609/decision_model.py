"""LX0609 规则决策的结构化中间契约。

执行器只能提交适用性、证据状态和质控方向；客户最终状态由统一 reducer
生成，禁止根据结论文案、建议或证据正文反推状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import math
import re
from types import MappingProxyType
from typing import Any
from ..llm_context_contract import CONTEXT_FAILURE_REASON_CODES


# 规则是否已注册由目录、来源注册和 Binding 共同校验；值对象只约束稳定格式。
# 禁止在公共决策合同中把当前最大规则号 075 固化为扩展上限。
_RULE_ID_PATTERN = re.compile(r"^LX0609-\d{2}-\d{2}-\d{2}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_REASON_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_VERSION_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MAX_FACT_REFS = 128
_FORBIDDEN_COMPACT_VERSION_MARKERS = (
    "rawtext",
    "medicaltext",
    "recordcontent",
    "patientname",
    "visitid",
    "sourcedocumentid",
    "prompt",
    "response",
    "sql",
    "credential",
    "bearer",
    "apikey",
    "phone",
    "mobile",
    "address",
    "password",
    "email",
    "name",
    "idcard",
    "idnumber",
    "authorization",
    "privatekey",
    "secret",
    "token",
    "certificate",
)


class ApplicabilityState(str, Enum):
    """规则对当前就诊是否适用。"""

    APPLICABLE = "applicable"
    NOT_APPLICABLE = "not_applicable"
    UNKNOWN = "unknown"
    ERROR = "error"


class EvidenceState(str, Enum):
    """作出质控方向所需证据的完备状态。"""

    SUFFICIENT = "sufficient"
    DATA_GAP = "data_gap"
    CONFLICT = "conflict"
    TECHNICAL_ERROR = "technical_error"


class QcDirection(str, Enum):
    """证据充分时的质控方向，不是客户最终状态。"""

    SATISFIED = "satisfied"
    DEFECT = "defect"
    UNKNOWN = "unknown"


class DecisionDimensions:
    """程序和语义执行器共用的合法三元组。原因码、证据及适用范围仍由规则提供。"""

    SATISFIED = (ApplicabilityState.APPLICABLE, EvidenceState.SUFFICIENT, QcDirection.SATISFIED)
    DEFECT = (ApplicabilityState.APPLICABLE, EvidenceState.SUFFICIENT, QcDirection.DEFECT)
    NOT_APPLICABLE = (ApplicabilityState.NOT_APPLICABLE, EvidenceState.SUFFICIENT, QcDirection.UNKNOWN)
    MISSING = (ApplicabilityState.UNKNOWN, EvidenceState.DATA_GAP, QcDirection.UNKNOWN)
    APPLICABLE_MISSING = (ApplicabilityState.APPLICABLE, EvidenceState.DATA_GAP, QcDirection.UNKNOWN)
    ERROR = (ApplicabilityState.ERROR, EvidenceState.TECHNICAL_ERROR, QcDirection.UNKNOWN)
    APPLICABLE_ERROR = (ApplicabilityState.APPLICABLE, EvidenceState.TECHNICAL_ERROR, QcDirection.UNKNOWN)
    UNKNOWN_ERROR = (ApplicabilityState.UNKNOWN, EvidenceState.TECHNICAL_ERROR, QcDirection.UNKNOWN)
    CONFLICT = (ApplicabilityState.UNKNOWN, EvidenceState.CONFLICT, QcDirection.UNKNOWN)
    APPLICABLE_CONFLICT = (ApplicabilityState.APPLICABLE, EvidenceState.CONFLICT, QcDirection.UNKNOWN)
    UNDECIDED = (ApplicabilityState.APPLICABLE, EvidenceState.SUFFICIENT, QcDirection.UNKNOWN)


# 仅用于共享这五种输入的执行器。明确适用但证据不足等特殊情况由规则选择。
STANDARD_DIMENSIONS = MappingProxyType({
    "compliant": DecisionDimensions.SATISFIED,
    "non_compliant": DecisionDimensions.DEFECT,
    "not_applicable": DecisionDimensions.NOT_APPLICABLE,
    "data_gap": DecisionDimensions.MISSING,
    "technical_error": DecisionDimensions.ERROR,
})


# 合法维度与归约结果同源。只在绑定完成后由归约器发布最终状态。
FINAL_STATE_BY_DIMENSIONS = MappingProxyType({
    **{dimensions: status for status, dimensions in STANDARD_DIMENSIONS.items()},
    DecisionDimensions.APPLICABLE_MISSING: "data_gap",
    DecisionDimensions.APPLICABLE_ERROR: "technical_error",
    DecisionDimensions.UNKNOWN_ERROR: "technical_error",
    DecisionDimensions.CONFLICT: "evaluation_unknown",
    DecisionDimensions.APPLICABLE_CONFLICT: "evaluation_unknown",
    DecisionDimensions.UNDECIDED: "evaluation_unknown",
})


ALLOWED_REASON_CODES_BY_FINAL_STATE = MappingProxyType({
    "compliant": frozenset(
        {
            "requirement_satisfied",
            "requirement_within_threshold",
        }
    ),
    "non_compliant": frozenset(
        {
            "requirement_violated",
            "required_document_missing",
            "threshold_exceeded",
            "defect_proven",
        }
    ),
    "not_applicable": frozenset(
        {
            "trigger_absent_complete",
            "eligibility_not_met",
            "performed_event_absent",
            "evaluation_window_not_started",
            "evaluation_window_not_mature",
        }
    ),
    "data_gap": frozenset(
        {
            "source_unavailable",
            "source_empty",
            "source_truncated",
            "source_readiness_unproven",
            "required_field_missing",
            "target_report_missing",
            "authoritative_time_missing",
            "authoritative_report_time_missing",
            "authoritative_time_conflict",
            "evaluation_window_not_mature",
            "positive_assertion_not_explicit",
            "association_failed",
            "linkage_unresolved",
            "applicability_source_gap",
            "rescue_record_missing_after_trigger",
            "rescue_end_time_missing",
            "document_completion_time_missing",
            "candidate_scope_incomplete",
            "semantic_extraction_unresolved",
            # 050 诊断范围无法确认：院方口径（2026-10-10）按资料不足交付。
            "diagnosis_scope_uncertain",
        }
    ),
    "evaluation_unknown": frozenset(
        {
            "evidence_conflict",
            "semantic_low_confidence",
            "semantic_output_unknown",
            "candidate_scope_incomplete",
            "applicability_conflict",
        }
    ),
    "technical_error": frozenset(
        {
            *CONTEXT_FAILURE_REASON_CODES,
            "source_query_error",
            "model_transport_error",
            "model_timeout",
            "model_rate_limited",
            "model_upstream_error",
            "model_http_error",
            "model_configuration_error",
            # 安全投影将显式不可重试写入原因码，防止后续仅传 reason 时重新放开。
            "model_retry_stopped",
            "execution_failed",
            "model_parse_error",
            "model_output_truncated",
            "model_invalid_output",
            "executor_timeout",
            "executor_exception",
            "snapshot_mismatch",
            "decision_contract_violation",
            "applicability_evaluator_error",
            "family_result_invalid",
            "family_result_missing",
            "family_result_duplicate",
            "family_result_extra",
            "family_result_order_mismatch",
            "family_result_scope_mismatch",
            # 以下三类为确定性失败，补跑同样输入不会改变结果，不自动补跑。
            "customer_result_contract_violation",
            "privacy_guard_blocked",
            "execution_program_error",
        }
    ),
})
_ALL_ALLOWED_REASON_CODES = frozenset().union(
    *ALLOWED_REASON_CODES_BY_FINAL_STATE.values()
)


def _require_enum(value: Any, enum_type: type[Enum], field_name: str) -> None:
    if not isinstance(value, enum_type):
        raise TypeError(f"{field_name} must use its enum type")


def _has_forbidden_version_marker(value: str) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", value)
    return any(marker in compact for marker in _FORBIDDEN_COMPACT_VERSION_MARKERS)


class CriterionStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class CriterionResult:
    """单个规则子项的受控结果；不参与 reducer 的六态推导。"""

    criterion_id: str
    status: CriterionStatus
    reason_code: str
    fact_refs: tuple[str, ...] = ()
    actual_value: int | str | bool | None = None
    expected_value: int | str | bool | None = None
    operator: str = ""
    unit: str = ""
    rationale_code: str = ""
    dimensions: tuple[str, ...] = ()
    medical_analysis: str = ""

    def __post_init__(self) -> None:
        if not re.fullmatch(r"^[a-z][a-z0-9_]{1,63}$", self.criterion_id):
            raise ValueError("invalid criterion_id")
        _require_enum(self.status, CriterionStatus, "criterion status")
        if not isinstance(self.reason_code, str) or not _REASON_CODE_PATTERN.fullmatch(
            self.reason_code
        ):
            raise ValueError("invalid criterion reason_code")
        if (
            not isinstance(self.fact_refs, tuple)
            or len(self.fact_refs) > _MAX_FACT_REFS
            or len(self.fact_refs) != len(set(self.fact_refs))
            or any(
                not isinstance(ref, str) or not _SHA256_PATTERN.fullmatch(ref)
                for ref in self.fact_refs
            )
        ):
            raise ValueError("invalid criterion fact_refs")
        object.__setattr__(self, "fact_refs", tuple(sorted(self.fact_refs)))
        for value in (self.actual_value, self.expected_value):
            if value is not None and (
                not isinstance(value, (int, str, bool))
                or isinstance(value, str) and len(value) > 120
            ):
                raise ValueError("invalid criterion scalar value")
        for value, field_name in (
            (self.operator, "operator"),
            (self.unit, "unit"),
            (self.rationale_code, "rationale_code"),
        ):
            if value and not re.fullmatch(r"^[a-z][a-z0-9_]{0,63}$", value):
                raise ValueError(f"invalid criterion {field_name}")
        if (
            not isinstance(self.dimensions, tuple)
            or len(self.dimensions) != len(set(self.dimensions))
            or any(
                not isinstance(value, str)
                or not re.fullmatch(r"^[a-z][a-z0-9_]{0,63}$", value)
                for value in self.dimensions
            )
        ):
            raise ValueError("invalid criterion dimensions")
        if (
            not isinstance(self.medical_analysis, str)
            or len(self.medical_analysis) > 2000
            or "\x00" in self.medical_analysis
        ):
            raise ValueError("invalid criterion medical_analysis")

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "criterion_id": self.criterion_id,
            "status": self.status.value,
            "reason_code": self.reason_code,
            "fact_refs": list(self.fact_refs),
            "actual_value": self.actual_value,
            "expected_value": self.expected_value,
            "operator": self.operator,
            "unit": self.unit,
            "rationale_code": self.rationale_code,
            "dimensions": list(self.dimensions),
            "medical_analysis": self.medical_analysis,
        }


@dataclass(frozen=True)
class RuleDecision:
    """一个规则执行器提交给统一 reducer 的安全决策。"""

    rule_id: str
    snapshot_hash: str
    applicability: ApplicabilityState
    evidence_state: EvidenceState
    qc_direction: QcDirection
    reason_code: str
    fact_refs: tuple[str, ...]
    evaluator_version: str
    confidence: float | None = None
    criterion_results: tuple[CriterionResult, ...] = ()
    # 由判定 owner 明确声明：这些实际文书单独证明缺陷，不依赖未出现的材料。
    # 空元组沿用旧合同；不能由 Binding 根据文案、reason 或 refs 非空推测。
    positive_document_refs: tuple[str, ...] = ()
    # 由执行器声明：不适用基于已观察的互斥事实或时间窗，而非未发现事件。
    affirmative_applicability: bool = False
    # 仅当来源门控把原始判定改写为 source_readiness_unproven 时记录原安全枚举原因码。
    guard_origin_reason_code: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.rule_id, str) or not _RULE_ID_PATTERN.fullmatch(
            self.rule_id
        ):
            raise ValueError("invalid rule_id")
        if not isinstance(self.snapshot_hash, str) or not _SHA256_PATTERN.fullmatch(
            self.snapshot_hash
        ):
            raise ValueError("invalid snapshot_hash")
        _require_enum(self.applicability, ApplicabilityState, "applicability")
        _require_enum(self.evidence_state, EvidenceState, "evidence_state")
        _require_enum(self.qc_direction, QcDirection, "qc_direction")
        if self.dimensions not in FINAL_STATE_BY_DIMENSIONS:
            raise ValueError("invalid decision dimensions")
        if not isinstance(self.reason_code, str) or not _REASON_CODE_PATTERN.fullmatch(
            self.reason_code
        ):
            raise ValueError("invalid reason_code")
        if (
            not isinstance(self.fact_refs, tuple)
            or len(self.fact_refs) > _MAX_FACT_REFS
            or len(self.fact_refs) != len(set(self.fact_refs))
            or any(
                not isinstance(ref, str) or not _SHA256_PATTERN.fullmatch(ref)
                for ref in self.fact_refs
            )
        ):
            raise ValueError("invalid fact_refs")
        object.__setattr__(self, "fact_refs", tuple(sorted(self.fact_refs)))
        if (type(self.positive_document_refs) is not tuple
                or not set(self.positive_document_refs).issubset(self.fact_refs)
                or len(self.positive_document_refs) != len(set(self.positive_document_refs))):
            raise ValueError("invalid positive document proof")
        if type(self.affirmative_applicability) is not bool or (
            self.affirmative_applicability
            and (
                self.applicability is not ApplicabilityState.NOT_APPLICABLE
                or self.reason_code not in ALLOWED_REASON_CODES_BY_FINAL_STATE["not_applicable"]
                or not self.fact_refs
            )
        ):
            raise ValueError("invalid affirmative applicability proof")
        if not isinstance(
            self.evaluator_version, str
        ) or not _VERSION_PATTERN.fullmatch(
            self.evaluator_version
        ) or _has_forbidden_version_marker(self.evaluator_version):
            raise ValueError("invalid evaluator_version")
        if self.confidence is not None:
            if (
                isinstance(self.confidence, bool)
                or not isinstance(self.confidence, (int, float))
                or not math.isfinite(self.confidence)
                or not 0 <= self.confidence <= 1
            ):
                raise ValueError("invalid confidence")
            object.__setattr__(self, "confidence", float(self.confidence))
        if self.reason_code not in _ALL_ALLOWED_REASON_CODES:
            raise ValueError("invalid reason_code")
        if self.guard_origin_reason_code:
            if (
                not isinstance(self.guard_origin_reason_code, str)
                or self.guard_origin_reason_code not in _ALL_ALLOWED_REASON_CODES
                or self.guard_origin_reason_code == "source_readiness_unproven"
                or self.evidence_state is not EvidenceState.DATA_GAP
                or self.reason_code != "source_readiness_unproven"
            ):
                raise ValueError("invalid guard_origin_reason_code")
        elif self.guard_origin_reason_code != "":
            raise ValueError("invalid guard_origin_reason_code")
        if (
            not isinstance(self.criterion_results, tuple)
            or len({item.criterion_id for item in self.criterion_results})
            != len(self.criterion_results)
            or any(
                not isinstance(item, CriterionResult)
                or not set(item.fact_refs).issubset(self.fact_refs)
                for item in self.criterion_results
            )
        ):
            raise ValueError("invalid criterion_results")

    @property
    def dimensions(self) -> tuple[ApplicabilityState, EvidenceState, QcDirection]:
        return self.applicability, self.evidence_state, self.qc_direction

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "snapshot_hash": self.snapshot_hash,
            "applicability": self.applicability.value,
            "evidence_state": self.evidence_state.value,
            "qc_direction": self.qc_direction.value,
            "reason_code": self.reason_code,
            "fact_refs": list(self.fact_refs),
            "evaluator_version": self.evaluator_version,
            "confidence": self.confidence,
            "criterion_results": [
                item.to_safe_dict() for item in self.criterion_results
            ],
            **({"positive_document_refs": list(self.positive_document_refs)} if self.positive_document_refs else {}),
            **({"affirmative_applicability": True} if self.affirmative_applicability else {}),
        }

    def canonical_json(self) -> str:
        return json.dumps(
            self.to_safe_dict(),
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )

    def fingerprint(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()
