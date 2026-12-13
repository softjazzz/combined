"""把 LX0609 结构化规则决策归约为唯一客户六态。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .decision_model import (
    ALLOWED_REASON_CODES_BY_FINAL_STATE,
    FINAL_STATE_BY_DIMENSIONS,
    CriterionResult,
    RuleDecision,
)


_REDUCER_ATTESTATION = object()


class CustomerFinalState(str, Enum):
    COMPLIANT = "compliant"
    NON_COMPLIANT = "non_compliant"
    NOT_APPLICABLE = "not_applicable"
    DATA_GAP = "data_gap"
    TECHNICAL_ERROR = "technical_error"
    EVALUATION_UNKNOWN = "evaluation_unknown"

    @property
    def customer_status(self) -> str:
        """只有无法判定需要转换成对外状态名。"""
        return "uncertain" if self is CustomerFinalState.EVALUATION_UNKNOWN else self.value


def compliance_flag(status: str) -> bool | None:
    """保存结果的三值兼容字段。仅确定合规或违规具有布尔值。"""
    if status == "compliant":
        return True
    if status == "non_compliant":
        return False
    return None


@dataclass(frozen=True, init=False)
class ReducedRuleDecision:
    rule_id: str
    snapshot_hash: str
    final_state: CustomerFinalState
    reason_code: str
    fact_refs: tuple[str, ...]
    evaluator_version: str
    confidence: float | None
    criterion_results: tuple[CriterionResult, ...]
    decision_fingerprint: str
    affirmative_applicability: bool
    guard_origin_reason_code: str

    def __init__(
        self,
        *,
        rule_id: str,
        snapshot_hash: str,
        final_state: CustomerFinalState,
        reason_code: str,
        fact_refs: tuple[str, ...],
        evaluator_version: str,
        confidence: float | None,
        decision_fingerprint: str,
        criterion_results: tuple[CriterionResult, ...] = (),
        affirmative_applicability: bool = False,
        guard_origin_reason_code: str = "",
        _attestation: object | None = None,
    ) -> None:
        if _attestation is not _REDUCER_ATTESTATION:
            raise TypeError("ReducedRuleDecision is reducer-owned")
        if not isinstance(final_state, CustomerFinalState):
            raise TypeError("invalid reduced final_state")
        for name, value in (
            ("rule_id", rule_id),
            ("snapshot_hash", snapshot_hash),
            ("final_state", final_state),
            ("reason_code", reason_code),
            ("fact_refs", fact_refs),
            ("evaluator_version", evaluator_version),
            ("confidence", confidence),
            ("criterion_results", criterion_results),
            ("decision_fingerprint", decision_fingerprint),
            ("affirmative_applicability", affirmative_applicability),
            ("guard_origin_reason_code", guard_origin_reason_code),
        ):
            object.__setattr__(self, name, value)

    def to_safe_dict(self) -> dict[str, object]:
        return {
            "rule_id": self.rule_id,
            "snapshot_hash": self.snapshot_hash,
            "final_state": self.final_state.value,
            "reason_code": self.reason_code,
            "fact_refs": list(self.fact_refs),
            "evaluator_version": self.evaluator_version,
            "confidence": self.confidence,
            "criterion_results": [
                item.to_safe_dict() for item in self.criterion_results
            ],
            "decision_fingerprint": self.decision_fingerprint,
            **({"affirmative_applicability": True} if self.affirmative_applicability else {}),
        }


def reduce_luxian_0609_rule_decision(
    decision: RuleDecision,
) -> ReducedRuleDecision:
    """按固定优先级归约，任何文本字段均不参与状态判断。"""

    if not isinstance(decision, RuleDecision):
        raise TypeError("decision must be RuleDecision")

    final_state = CustomerFinalState(FINAL_STATE_BY_DIMENSIONS[decision.dimensions])

    if decision.reason_code not in ALLOWED_REASON_CODES_BY_FINAL_STATE[
        final_state.value
    ]:
        raise ValueError("reason_code does not match reduced final_state")

    return ReducedRuleDecision(
        rule_id=decision.rule_id,
        snapshot_hash=decision.snapshot_hash,
        final_state=final_state,
        reason_code=decision.reason_code,
        fact_refs=decision.fact_refs,
        evaluator_version=decision.evaluator_version,
        confidence=decision.confidence,
        criterion_results=decision.criterion_results,
        decision_fingerprint=decision.fingerprint(),
        affirmative_applicability=decision.affirmative_applicability,
        guard_origin_reason_code=decision.guard_origin_reason_code,
        _attestation=_REDUCER_ATTESTATION,
    )
