"""CDM 自动取材的来源范围；查询成功不等于上游临床材料完整。"""

from app.services.material_review import material_review_active, reviewing_material

from dataclasses import replace

from . import case_material_snapshot as material

PROTOCOL = "cdm-auto-v1"
GAPS = frozenset({"table_missing", "columns_missing", "empty_unconfirmed", "not_supplied"})
EVENT_LEDGER_RULES = frozenset({"LX0609-06-01-03", "LX0609-06-04-01"})


def uses_observed_material(rule_id: str) -> bool:
    return rule_id in EVENT_LEDGER_RULES or reviewing_material(rule_id)


def validate_read_contract(report):
    """缺供给按来源保存；权限与连接安全不能降格成临床资料不足。"""
    try:
        if not report.get("read_only") or not report.get("account_read_only"):
            raise material.MaterialSnapshotError(
                "material_source_contract_incomplete", stage="source_validation"
            )
        statuses = {}
        for item in report["dependencies"]:
            status = item["status"]
            if status == "columns_missing" and {
                "institute_id",
                "patient_id",
                "visit_id",
            }.intersection(item.get("missing_columns", ())):
                raise material.MaterialSnapshotError(
                    "material_identity_or_source_mismatch", stage="source_validation"
                )
            if status not in {
                "structure_ready",
                "rows_present",
                "zero_rows",
                "table_missing",
                "columns_missing",
            }:
                raise material.MaterialSnapshotError(
                    "material_source_contract_incomplete", stage="source_validation"
                )
            statuses[item["table"]] = status
        return statuses
    except Exception as error:
        material.tag_capture_stage(error, "source_validation")
        raise


def source_scope(source_key):
    from . import primary_material_projection as primary
    selected_scope = primary.scope(source_key)
    if selected_scope is not None:
        return selected_scope
    state = material.context()
    automatic = (state or {}).get("automatic_material")
    if automatic is None:
        return None  # 原快照保持旧合同，不重新判定历史结果。
    if (
        source_key == "daily_course_record"
        and state.get("daily_material_manifest") is not None
    ):
        from .daily_material_projection import scope

        return {**scope(source_key), "status": "available"}
    sources = automatic["sources"]
    base_scope = sources.get(source_key, sources.get(source_key.split(".")[0]))
    if (
        isinstance(base_scope, dict)
        and source_key in {"discharge_record", "daily_course_record", "senior_course_record"}
    ):
        from .cdm_coverage_proof_068 import coverage_proof_068_scope_ref

        proof_ref = coverage_proof_068_scope_ref(automatic)
        if proof_ref is not None:
            return {**base_scope, "coverage_proof_068_ref": proof_ref}
    return base_scope


def describe_source(columns, rows, status="structure_ready"):
    if status not in {"table_missing", "columns_missing"}:
        status = "available" if rows else "empty_unconfirmed"
        # 只在真实正文列存在时标记，纯结构化表不能因没有 record_content 判空。
        body_fields = set(columns).intersection({"record_content", "surgery_process"})
        if (
            rows
            and body_fields
            and not any(
                str(row.get(key) or "").strip() for row in rows for key in body_fields
            )
        ):
            status = "body_empty"
    return {
        "protocol": PROTOCOL,
        "status": status,
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": len(rows),
        "publication": "receipt_unverified",
    }


def bound_scope(source_key, materials):
    """只读判定所用的冻结来源；兼容未把来源状态保存在材料仓的旧入口。"""
    value = materials.scope(source_key) if hasattr(materials, "scope") else None
    return value if value is not None else source_scope(source_key)


def downgrade_source_decision(decision, reason, *, version, origin):
    """统一清除失效的结论字段，保留具体来源原因及原判追溯信息。"""
    from .luxian_0609.decision_model import ApplicabilityState, EvidenceState, QcDirection

    technical = reason == "source_query_error"
    return replace(
        decision,
        applicability=ApplicabilityState.ERROR if technical else ApplicabilityState.UNKNOWN,
        evidence_state=EvidenceState.TECHNICAL_ERROR if technical else EvidenceState.DATA_GAP,
        qc_direction=QcDirection.UNKNOWN,
        reason_code=reason,
        criterion_results=(),
        affirmative_applicability=False,
        positive_document_refs=(),
        guard_origin_reason_code=origin,
        confidence=None,
        evaluator_version=version,
    )


_UNPROVEN = "source_readiness_unproven"
_ABSENCE_REASONS = {"required_document_missing", "requirement_violated", "defect_proven"}


def _legacy_source_reason(decision, source_keys, materials, read_issue):
    """历史执行入口专用。保留旧来源缺口优先级及首程超时口径。"""
    from .luxian_0609.decision_model import EvidenceState, QcDirection

    scopes = {
        key: scope for key in source_keys if (scope := bound_scope(key, materials)) is not None
    }
    if not scopes:
        return None
    gap = any(scope.get("status") in GAPS for scope in scopes.values())
    if gap and not decision.positive_document_refs and (
        decision.evidence_state is not EvidenceState.DATA_GAP
        or decision.reason_code in {"source_empty", "required_field_missing"}
    ):
        return _UNPROVEN
    if read_issue or decision.evidence_state in {EvidenceState.DATA_GAP, EvidenceState.CONFLICT}:
        return read_issue
    defect = decision.qc_direction is QcDirection.DEFECT
    if defect and decision.positive_document_refs:
        return None
    if gap:
        return _UNPROVEN
    if not defect:
        return None
    if decision.reason_code in _ABSENCE_REASONS:
        required = scopes.values()
    elif decision.rule_id == "LX0609-01-02-01" and decision.reason_code == "threshold_exceeded":
        required = (v for k, v in scopes.items() if k.split(".")[0] == "first_course_record")
    else:
        return None
    return _UNPROVEN if any(v.get("can_judge_clinical_absence") is not True for v in required) else None


def _material_source_reason(decision, observed, gap, observations, materials, source_keys):
    from .luxian_0609.decision_model import QcDirection

    if decision.qc_direction is QcDirection.DEFECT:
        if decision.positive_document_refs:
            return None
        if decision.reason_code == "required_document_missing":
            return _UNPROVEN
        if not observed and not gap and decision.reason_code in _ABSENCE_REASONS:
            # 已逐事件核对提交的检查/检验和病程。不得把完整候选再次按整表缺失拦回。
            if decision.rule_id in {
                "LX0609-06-01-02", "LX0609-06-01-04", "LX0609-06-01-05",
                "LX0609-06-03-03", "LX0609-06-03-04",
            } and decision.reason_code == "requirement_violated" and decision.fact_refs:
                from .material_review import sample_course_candidates_read
                if sample_course_candidates_read(materials, (
                    "first_course_record", "daily_course_record", "senior_course_record", "rescue_record",
                )):
                    return None
            if (
                decision.rule_id == "LX0609-06-02-03"
                and decision.reason_code == "requirement_violated"
                and decision.fact_refs
            ):
                from .material_review import sample_course_candidates_read
                if sample_course_candidates_read(materials, ("daily_course_record", "senior_course_record")):
                    return None
            if (
                decision.rule_id == "LX0609-06-02-02"
                and decision.reason_code == "requirement_violated"
                and decision.fact_refs
            ):
                from .material_review import pathology_sampling_candidates_read
                try:
                    has_surgery = bool(
                        materials is not None
                        and materials.has_source("surgery_record")
                        and materials.rows("surgery_record")
                    )
                except Exception:
                    has_surgery = False
                required_keys = (
                    ("surgery_record",) if has_surgery else ("surgery_record", "daily_course_record")
                )
                if pathology_sampling_candidates_read(materials, required_keys):
                    return None
            return _UNPROVEN
    if observed or gap:
        return None
    if not observations:
        return _UNPROVEN if any(
            (bound_scope(key, materials) or {}).get("status") in GAPS for key in source_keys
        ) else None
    if any(
        item.query_state.value == "available" and item.record_count
        and (bound_scope(item.source_key, materials) or {}).get("status") not in GAPS
        for item in observations
    ):
        return None
    return "source_empty" if all(item.query_state.value == "empty" for item in observations) else "source_unavailable"


def _query_health_failure_reason(observations, *, check_unavailable: bool, unavailable_before_truncated: bool = False):
    """统一读取健康状态判定：查询异常、不可用与截断只在一处定义。"""
    if any(item.query_state.value == "error" for item in observations):
        return "source_query_error"
    has_unavail = check_unavailable and any(item.query_state.value == "unavailable" for item in observations)
    if unavailable_before_truncated and has_unavail:
        return "source_unavailable"
    if any(item.completeness.value == "truncated" for item in observations):
        return "source_truncated"
    return "source_unavailable" if has_unavail else None


def _guard_not_applicable_decision(decision, *, snapshot, materials, source_keys, selected):
    """不适用判定的来源护栏：新任务按正向事实判断，零行保留为本次未见；旧入口兼容原协议。"""
    from .luxian_0609 import source_registry
    from .luxian_0609.applicability_receipt import AFFIRMATIVE_SCOPE_STATES
    from .luxian_0609.evidence_snapshot import SourceCompleteness
    from .luxian_0609.fact_schema import Assertion, CurrentVisitRelevance, EventStatus, TriggerScope
    from .luxian_0609.source_manifest import QueryStatus
    from .material_review import OBSERVED_TRIGGER_VERSION, TRIGGER_SOURCES, trigger_rows_identifiable

    reason = (
        "source_query_error" if any(item.query_state is QueryStatus.ERROR for item in selected)
        else "source_readiness_unproven" if not source_keys or len(selected) != len(source_keys)
        else _query_health_failure_reason(selected, check_unavailable=True, unavailable_before_truncated=True)
    )
    if reason is None and any(item.completeness is not SourceCompleteness.COMPLETE for item in selected):
        reason = "source_readiness_unproven"
    elif reason is None and decision.affirmative_applicability:
        refs = set(decision.fact_refs)
        affirmed = {
            fact.source_key for fact in snapshot.facts
            if fact.fact_id in refs and fact.assertion is Assertion.AFFIRMED
            and fact.trigger_scope is TriggerScope.CURRENT_VISIT
            and fact.current_visit_relevance is CurrentVisitRelevance.RELEVANT
            and fact.event_status not in {EventStatus.CANCELLED, EventStatus.PLANNED}
        }
        controlled = affirmed.intersection(source_registry.resolve_luxian_0609_controlled_fact_source_keys((decision.rule_id,)))
        if not (refs & set(snapshot.document_refs) or affirmed) or any(
            item.query_state is not QueryStatus.AVAILABLE or (
                item.source_key not in controlled and (
                    materials is None or not materials.has_source(item.source_key)
                    or ((scope := bound_scope(item.source_key, materials)) is not None
                        and scope.get("status") not in AFFIRMATIVE_SCOPE_STATES)
                )
            )
            for item in selected
        ):
            reason = "source_readiness_unproven"
    elif reason is None and material_review_active() and decision.rule_id in TRIGGER_SOURCES and decision.reason_code == "trigger_absent_complete":
        sources = TRIGGER_SOURCES[decision.rule_id]
        if trigger_rows_identifiable(decision.rule_id, materials, selected) and any(
            item.record_count and item.source_key in sources
            and ((scope := bound_scope(item.source_key, materials)) is None or scope.get("status") in AFFIRMATIVE_SCOPE_STATES)
            for item in selected
        ):
            return replace(decision, evaluator_version=OBSERVED_TRIGGER_VERSION)
        reason = "source_unavailable" if any(item.record_count and item.source_key in sources for item in selected) else "source_empty"
    elif reason is None and material_review_active():
        from .material_review import sample_has_only_non_surgery_orders, sample_without_pathology_trigger
        if decision.reason_code == "trigger_absent_complete":
            if decision.rule_id in {"LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03"}:
                from .luxian_0609.pathology_trigger_absence import is_verified_pathology_absence
                if sample_without_pathology_trigger() or is_verified_pathology_absence(
                    snapshot=snapshot, materials=materials,
                ):
                    return decision
            if decision.rule_id == "LX0609-10-01-01" and "daily_course_record" in source_keys:
                from .luxian_0609.extended_document.physician_handoff import sample_has_stable_daily_signatures
                if sample_has_stable_daily_signatures(materials):
                    return decision
        from .luxian_0609.perioperative_trigger_absence import (
            is_verified_non_local_anesthesia_absent,
            is_verified_non_surgical_visit,
        )
        if (
            decision.rule_id in {"LX0609-04-01-01", "LX0609-04-02-01", "LX0609-04-05-03"}
            and decision.reason_code in {"performed_event_absent", "trigger_absent_complete"}
            and is_verified_non_surgical_visit(snapshot, materials)
        ):
            return decision
        if (
            decision.rule_id == "LX0609-04-04-03"
            and decision.reason_code in {"performed_event_absent", "performed_anesthesia_absent", "trigger_absent_complete"}
            and is_verified_non_local_anesthesia_absent(snapshot, materials)
        ):
            return decision
        reason = "source_empty" if all(item.query_state is QueryStatus.EMPTY for item in selected) else "source_readiness_unproven"
    elif reason is None and decision.rule_id not in EVENT_LEDGER_RULES and any(
        (scope := bound_scope(key, materials)) is not None
        and (scope.get("can_judge_clinical_absence") is not True or scope.get("status") not in {*AFFIRMATIVE_SCOPE_STATES, "empty"})
        for key in source_keys
    ):
        reason = "source_readiness_unproven"
    if reason is None:
        return decision
    origin = decision.guard_origin_reason_code or (
        decision.reason_code if reason == _UNPROVEN and decision.reason_code != _UNPROVEN else ""
    )
    return downgrade_source_decision(decision, reason, version="applicability-source-guard-v1", origin=origin)


def guard_decision(decision, source_keys, *, consumed_observations=(), materials=None):
    """新任务只检查绑定的读取结果与缺失指控，不查询同步完整性。"""
    from .luxian_0609.decision_model import ApplicabilityState, EvidenceState

    if decision.applicability is ApplicabilityState.ERROR or decision.evidence_state is EvidenceState.TECHNICAL_ERROR:
        return decision
    observed, active = uses_observed_material(decision.rule_id), material_review_active()
    gap = decision.evidence_state in {EvidenceState.DATA_GAP, EvidenceState.CONFLICT}
    reason = _query_health_failure_reason(consumed_observations, check_unavailable=bool(gap and not observed))
    if not active and not observed:
        reason = _legacy_source_reason(decision, source_keys, materials, reason)
    elif not reason and active:
        reason = _material_source_reason(decision, observed, gap, consumed_observations, materials, source_keys)
    if not reason or decision.reason_code == reason:
        return decision
    return downgrade_source_decision(decision, reason, version="cdm-auto-scope-v1", origin=decision.reason_code if reason == _UNPROVEN else "")


def guard_bound_rule_decision(decision, *, snapshot, materials, source_keys, selected, fallback_source_keys=()):
    """唯一来源护栏入口：所有已绑定裁决只经过此处一次来源核验，不跨模块重复判断。"""
    from .luxian_0609 import applicability_receipt
    from .luxian_0609.decision_model import ApplicabilityState

    if decision.applicability is ApplicabilityState.NOT_APPLICABLE:
        return applicability_receipt.guard_not_applicable_sources(
            decision, snapshot=snapshot, materials=materials, source_keys=source_keys, selected=selected,
        )
    return guard_decision(decision, source_keys or fallback_source_keys, materials=materials, consumed_observations=selected)
