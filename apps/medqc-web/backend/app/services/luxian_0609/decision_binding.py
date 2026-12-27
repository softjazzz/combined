"""把规则决策绑定到本次 EvidenceSnapshot，并统一归约客户六态。"""

from __future__ import annotations

import logging
import re

from .decision_model import (
    ApplicabilityState,
    CriterionStatus,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from .decision_reducer import (
    ReducedRuleDecision,
    reduce_luxian_0609_rule_decision,
)
from .evidence_material import (
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot
from .rule_contracts import Luxian0609RuleContract, load_luxian_0609_rule_contracts
from .source_registry import (
    allowed_source_keys as _allowed_source_keys,
    resolve_luxian_0609_rule_sources,
)


_BINDING_EVALUATOR_VERSION = "decision-binding-v1"
_RULE_ID_PATTERN = re.compile(r"^LX0609-\d{2}-\d{2}-\d{2}$")
logger = logging.getLogger(__name__)


def _technical_decision(
    *,
    rule_id: str,
    snapshot_hash: str,
    reason_code: str,
) -> RuleDecision:
    return RuleDecision(
        rule_id=rule_id,
        snapshot_hash=snapshot_hash,
        applicability=ApplicabilityState.ERROR,
        evidence_state=EvidenceState.TECHNICAL_ERROR,
        qc_direction=QcDirection.UNKNOWN,
        reason_code=reason_code,
        fact_refs=(),
        evaluator_version=_BINDING_EVALUATOR_VERSION,
        confidence=None,
    )


def _bound_source_refs(
    *,
    decision,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore | None,
    document_cache: dict[str, frozenset[str]] | None = None,
) -> dict[str, str]:
    """按已引用的事实、观察和文书定位来源；绑定与交付共用，备选来源不自动算作依赖。"""
    allowed = _allowed_source_keys(decision.rule_id)
    refs = frozenset(decision.fact_refs)
    bound = {
        fact.fact_id: fact.source_key
        for fact in snapshot.facts
        if fact.fact_id in refs and fact.source_key in allowed
    }
    bound.update({
        ref: obs.source_key
        for obs in snapshot.observations
        if (ref := obs.snapshot_ref.removeprefix("sha256:")) in refs and obs.source_key in allowed
    })
    documents = refs.intersection(snapshot.document_refs)
    if not documents:
        return bound
    # 来源摘要或裸快照中的文书编号不能代替对原始文书归属的验证。
    for ref in documents:
        bound.pop(ref, None)
    if not isinstance(materials, Luxian0609EvidenceMaterialStore):
        return bound
    indexed = materials.source_keys_for_document_refs(documents, snapshot=snapshot)
    cache = document_cache if document_cache is not None else {}
    for key in allowed if indexed is None else allowed.intersection(indexed):
        if not materials.has_source(key):
            continue
        if key not in cache:
            try:
                cache[key] = frozenset(ref for ref, _ in materials.document_rows(key, snapshot=snapshot))
            except (EvidenceMaterialUnavailable, TypeError, ValueError):
                cache[key] = frozenset()
        for ref in documents.intersection(cache[key]):
            bound[ref] = key
    return bound


def _requires_evidence_ref(decision: RuleDecision) -> bool:
    if (
        decision.rule_id in {
            "LX0609-03-01-01",
            "LX0609-03-01-02",
            "LX0609-03-01-03",
            "LX0609-03-01-04",
            "LX0609-03-01-05",
        }
        and
        decision.applicability is ApplicabilityState.NOT_APPLICABLE
        and decision.reason_code == "trigger_absent_complete"
    ):
        # 会诊族已经由正式 episode 执行器证明来源完整；“不存在会诊事件”本身
        # 没有可定位文书。这里只豁免已迁移规则族，避免改变其他规则的旧合同。
        return False
    return (
        decision.applicability is ApplicabilityState.NOT_APPLICABLE
        or (
            decision.applicability is ApplicabilityState.APPLICABLE
            and decision.evidence_state is EvidenceState.SUFFICIENT
            and decision.qc_direction
            in {QcDirection.SATISFIED, QcDirection.DEFECT}
        )
    )


def _criterion_results_match_decision(
    decision: RuleDecision, contract: Luxian0609RuleContract | None,
) -> bool:
    if contract is None:
        return False
    expected_ids = tuple(item.criterion_id for item in contract.criteria)
    actual_ids = tuple(item.criterion_id for item in decision.criterion_results)
    if not expected_ids:
        return not actual_ids
    # 规则族按批迁移到子判定合同：绑定层先验证已经输出的子判定，是否为
    # 可信目录中的有序前缀；是否覆盖全部子项由对应规则族验收负责。这样既
    # 不允许执行器伪造/乱序子项，也不会在迁移窗口把旧的有效结论整体打成
    # 技术异常。
    if not actual_ids:
        return True
    if actual_ids != expected_ids[: len(actual_ids)]:
        return False
    statuses = tuple(item.status for item in decision.criterion_results)
    if decision.applicability in {
        ApplicabilityState.ERROR,
        ApplicabilityState.NOT_APPLICABLE,
    }:
        return True
    if decision.evidence_state is EvidenceState.SUFFICIENT:
        if decision.qc_direction is QcDirection.SATISFIED:
            return all(status is CriterionStatus.PASSED for status in statuses)
        if decision.qc_direction is QcDirection.DEFECT:
            # “任一子项失败即不合规”的规则中，一个已证实失败的子项足以
            # 形成缺陷；其余子项仍可如实保留 unknown，不能反过来把已证实
            # 的问题降成数据不足。
            return CriterionStatus.FAILED in statuses
    if decision.evidence_state in {EvidenceState.DATA_GAP, EvidenceState.CONFLICT}:
        return (
            CriterionStatus.FAILED not in statuses
            and (
                CriterionStatus.UNKNOWN in statuses
                or len(actual_ids) < len(expected_ids)
            )
        )
    return False


def bind_and_reduce_luxian_0609_rule_decisions(
    *,
    decisions: tuple[RuleDecision, ...],
    expected_rule_ids: tuple[str, ...],
    snapshot: Luxian0609EvidenceSnapshot,
    evidence_materials: Luxian0609EvidenceMaterialStore | None = None,
    customer_display_facts: object = None,
) -> tuple[ReducedRuleDecision, ...]:
    """逐规则校验 snapshot/ref；伪绑定只污染该规则，不回退旧链。"""

    if type(decisions) is not tuple or any(
        type(item) is not RuleDecision for item in decisions
    ):
        raise TypeError("decisions must be an exact tuple of RuleDecision")
    if (
        type(expected_rule_ids) is not tuple
        or not expected_rule_ids
        or len(expected_rule_ids) != len(set(expected_rule_ids))
        or any(
            not isinstance(rule_id, str)
            or not _RULE_ID_PATTERN.fullmatch(rule_id)
            for rule_id in expected_rule_ids
        )
    ):
        raise ValueError("invalid expected decision scope")
    try:
        resolve_luxian_0609_rule_sources(expected_rule_ids)
    except ValueError as exc:
        raise ValueError("invalid expected decision scope") from exc
    if not isinstance(snapshot, Luxian0609EvidenceSnapshot):
        raise TypeError("snapshot must be Luxian0609EvidenceSnapshot")

    decisions_by_rule_id: dict[str, list[RuleDecision]] = {}
    for decision in decisions:
        decisions_by_rule_id.setdefault(decision.rule_id, []).append(decision)

    missing_rule_ids = tuple(
        rule_id for rule_id in expected_rule_ids if rule_id not in decisions_by_rule_id
    )
    duplicate_rule_ids = tuple(
        rule_id
        for rule_id in expected_rule_ids
        if len(decisions_by_rule_id.get(rule_id, ())) > 1
    )
    unexpected_rule_ids = tuple(
        sorted(set(decisions_by_rule_id).difference(expected_rule_ids))
    )
    if missing_rule_ids or duplicate_rule_ids or unexpected_rule_ids:
        logger.warning(
            "LX0609 decision scope mismatch: missing=%s duplicate=%s unexpected=%s",
            missing_rule_ids,
            duplicate_rule_ids,
            unexpected_rule_ids,
        )

    decisions = tuple(
        candidates[0]
        if len(candidates := decisions_by_rule_id.get(rule_id, ())) == 1
        else _technical_decision(
            rule_id=rule_id,
            snapshot_hash=snapshot.snapshot_hash,
            reason_code="decision_contract_violation",
        )
        for rule_id in expected_rule_ids
    )

    from ..automatic_material_scope import guard_bound_rule_decision
    from ..material_review import material_review_active

    from collections.abc import Mapping

    rule_metadata_by_id: dict[str, Mapping[str, object]] = {}
    if isinstance(customer_display_facts, Mapping):
        for rid, facts in customer_display_facts.items():
            if isinstance(rid, str) and isinstance(facts, Mapping):
                rule_metadata_by_id[rid] = facts
    elif customer_display_facts is not None:
        for entry in customer_display_facts:
            if (
                isinstance(entry, tuple)
                and len(entry) == 2
                and isinstance(entry[0], str)
                and isinstance(entry[1], Mapping)
            ):
                rule_metadata_by_id[entry[0]] = entry[1]

    # 同一批只建一次索引，并经唯一来源护栏核验一次，不跨模块重复判断。
    observations = {item.source_key: item for item in snapshot.observations}
    contracts = {item.rule_id: item for item in load_luxian_0609_rule_contracts()}
    reduced: list[ReducedRuleDecision] = []
    document_cache: dict[str, frozenset[str]] = {}
    for decision in decisions:
        bound_refs = _bound_source_refs(
            decision=decision, snapshot=snapshot, materials=evidence_materials,
            document_cache=document_cache,
        )
        snapshot_binding_valid = (
            decision.snapshot_hash == snapshot.snapshot_hash
            and set(decision.fact_refs).issubset(bound_refs)
            and (not _requires_evidence_ref(decision) or bool(decision.fact_refs))
            and set(decision.positive_document_refs).issubset(snapshot.document_refs)
        )
        if not snapshot_binding_valid:
            bound = _technical_decision(
                rule_id=decision.rule_id,
                snapshot_hash=snapshot.snapshot_hash,
                reason_code="snapshot_mismatch",
            )
        elif not _criterion_results_match_decision(decision, contracts.get(decision.rule_id)):
            bound = _technical_decision(
                rule_id=decision.rule_id,
                snapshot_hash=snapshot.snapshot_hash,
                reason_code="decision_contract_violation",
            )
        else:
            consumed_keys = frozenset(bound_refs.values())
            selected = tuple(observations[key] for key in consumed_keys if key in observations)
            fallback_keys = (
                _allowed_source_keys(decision.rule_id)
                if not consumed_keys and not material_review_active()
                else frozenset()
            )
            bound = guard_bound_rule_decision(
                decision,
                snapshot=snapshot,
                materials=evidence_materials,
                source_keys=consumed_keys,
                selected=selected,
                fallback_source_keys=fallback_keys,
                rule_metadata=rule_metadata_by_id.get(decision.rule_id),
            )
        try:
            reduced.append(reduce_luxian_0609_rule_decision(bound))
        except (TypeError, ValueError):
            reduced.append(
                reduce_luxian_0609_rule_decision(
                    _technical_decision(
                        rule_id=decision.rule_id,
                        snapshot_hash=snapshot.snapshot_hash,
                        reason_code="decision_contract_violation",
                    )
                )
            )
    return tuple(reduced)


__all__ = ["bind_and_reduce_luxian_0609_rule_decisions"]
