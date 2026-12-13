"""CDM 自动取材的来源范围；查询成功不等于上游临床材料完整。"""

from app.services.material_review_poc import material_review_active, reviewing_material

from dataclasses import replace

from . import case_material_snapshot as material

PROTOCOL = "cdm-auto-v1"
GAPS = frozenset({"table_missing", "columns_missing", "empty_unconfirmed", "not_supplied"})
EVIDENCE_FIRST_PILOT_RULES = frozenset({"LX0609-06-01-03", "LX0609-06-04-01"})


def uses_observed_material(rule_id: str) -> bool:
    return rule_id in EVIDENCE_FIRST_PILOT_RULES or reviewing_material(rule_id)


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
    value = materials.scope(source_key) if materials is not None else None
    return value if value is not None else source_scope(source_key)


def guard_decision(decision, source_keys, *, consumed_observations=(), materials=None):
    """只处理实际引用的读取失败及缺证。规则的具体待核原因优先于通用来源提示。"""
    from .luxian_0609.decision_model import ApplicabilityState, EvidenceState, QcDirection

    if (decision.applicability is ApplicabilityState.ERROR
            or decision.evidence_state is EvidenceState.TECHNICAL_ERROR):
        return decision

    observed = uses_observed_material(decision.rule_id)
    scopes = {
        key: scope for key in source_keys
        if (scope := bound_scope(key, materials)) is not None
    }
    active = material_review_active()
    if not scopes and not observed and not active:
        return decision

    reason = None
    source_gap = any(scope.get("status") in GAPS for scope in scopes.values())
    if (source_gap and not observed and not active
            and not decision.positive_document_refs and (
                decision.evidence_state is not EvidenceState.DATA_GAP
                or decision.reason_code in {"source_empty", "required_field_missing"}
            )):
        # 仅旧执行入口保留原来的触发原因映射；新任务优先按实际读取状态归类。
        reason = "source_readiness_unproven"
    elif any(item.query_state.value == "error" for item in consumed_observations):
        reason = "source_query_error"
    elif any(item.completeness.value == "truncated" for item in consumed_observations):
        reason = "source_truncated"
    elif (active and decision.qc_direction is QcDirection.DEFECT
          and decision.reason_code == "required_document_missing" and not decision.positive_document_refs):
        # 无论是否携带来源标签，“本次未见”都不能直接作为缺失指控。
        reason = "source_readiness_unproven"
    elif observed:
        # 已按逐事件事实判定，不能再凭未见备用材料或来源范围覆写。
        return decision
    elif decision.evidence_state in {EvidenceState.DATA_GAP, EvidenceState.CONFLICT}:
        if any(item.query_state.value == "unavailable" for item in consumed_observations):
            reason = "source_unavailable"
        else:
            return decision
    elif decision.qc_direction is QcDirection.DEFECT and decision.positive_document_refs:
        # 仅绑定过本次实际文书的独立缺陷可不依赖缺失推断。
        return decision
    elif active:
        # 新任务只依赖实际取材和规则声明的正向证据。不能因缺少来源标签默认全量。
        if (decision.qc_direction is QcDirection.DEFECT
                and decision.reason_code in {"requirement_violated", "defect_proven"}):
            reason = "source_readiness_unproven"
        elif consumed_observations and not any(
            item.query_state.value == "available" and item.record_count
            and scopes.get(item.source_key, {}).get("status") not in GAPS
            for item in consumed_observations
        ):
            reason = ("source_empty" if all(item.query_state.value == "empty" for item in consumed_observations)
                      else "source_unavailable")
        elif source_gap and not consumed_observations:
            reason = "source_readiness_unproven"
    elif source_gap:
        reason = "source_readiness_unproven"
    elif decision.qc_direction is QcDirection.DEFECT:
        # 旧规则的“未见”与独立内容缺陷仍共用原因码，缺乏独立依据时不可直接指控。
        needs_absence = decision.reason_code in {
            "required_document_missing", "requirement_violated", "defect_proven",
        }
        first_course = (
            decision.rule_id == "LX0609-01-02-01" and decision.reason_code == "threshold_exceeded"
        )
        if any(
            (needs_absence or (first_course and key.split(".")[0] == "first_course_record"))
            and scope.get("can_judge_clinical_absence") is not True
            for key, scope in scopes.items()
        ):
            reason = "source_readiness_unproven"
    if not reason or decision.reason_code == reason:
        return decision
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
        guard_origin_reason_code=decision.reason_code if reason == "source_readiness_unproven" else "",
        confidence=None,
        evaluator_version="cdm-auto-scope-v1",
    )
