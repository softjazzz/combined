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
    return sources.get(source_key, sources.get(source_key.split(".")[0]))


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


def guard_decision(decision, source_keys, *, consumed_observations=(), materials=None):
    """新任务只检查绑定的读取结果与缺失指控，不查询同步完整性。"""
    from .luxian_0609.decision_model import ApplicabilityState, EvidenceState

    if (decision.applicability is ApplicabilityState.ERROR
            or decision.evidence_state is EvidenceState.TECHNICAL_ERROR):
        return decision

    observed = uses_observed_material(decision.rule_id)
    active = material_review_active()
    gap = decision.evidence_state in {EvidenceState.DATA_GAP, EvidenceState.CONFLICT}
    reason = None
    if any(item.query_state.value == "error" for item in consumed_observations):
        reason = "source_query_error"
    elif any(item.completeness.value == "truncated" for item in consumed_observations):
        reason = "source_truncated"
    elif gap and not observed and any(item.query_state.value == "unavailable" for item in consumed_observations):
        reason = "source_unavailable"

    if not active and not observed:
        reason = _legacy_source_reason(decision, source_keys, materials, reason)
    elif not reason and active:
        reason = _material_source_reason(decision, observed, gap, consumed_observations, materials, source_keys)

    if not reason or decision.reason_code == reason:
        return decision
    return downgrade_source_decision(
        decision, reason, version="cdm-auto-scope-v1",
        origin=decision.reason_code if reason == _UNPROVEN else "",
    )
