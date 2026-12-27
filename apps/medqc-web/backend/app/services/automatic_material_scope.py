"""CDM 自动取材的来源范围；查询成功不等于上游临床材料完整。"""

from collections.abc import Mapping
from dataclasses import dataclass, replace

from app.services.material_review import material_review_active, reviewing_material

from . import case_material_snapshot as material

PROTOCOL = "cdm-auto-v1"
GAPS = frozenset({"table_missing", "columns_missing", "empty_unconfirmed", "not_supplied"})
EVENT_LEDGER_RULES = frozenset({"LX0609-06-01-03", "LX0609-06-04-01"})

# 来源查询健康与覆盖充分性的严格正向白名单（复用现有正式来源状态契约，禁止以“未命中失败黑名单”推导健康）。
CONTRACT_READY_STATUSES = frozenset({"structure_ready", "rows_present", "zero_rows"})
HEALTHY_QUERY_STATUSES = frozenset({"available", "body_empty", "empty", "rows_present", "zero_rows"})
EMPTY_QUERY_STATUSES = frozenset({"empty", "zero_rows"})
VERIFIED_PUBLICATION_STATES = frozenset({"verified", "receipt_verified"})
VERIFIED_COVERAGE_STATES = frozenset({"complete", "registered_materials_complete"})
UNHEALTHY_PUBLICATION_STATES = frozenset({
    "failed",
    "error",
    "held",
    "conflict",
    "truncated",
    "version_review",
    "invalid",
    "timeout",
    "permission_denied",
    "unauthorized",
    "forbidden",
    "unconfirmed",
})
UNHEALTHY_MATERIAL_STATES = frozenset({"held", "version_review", "conflict", "invalid"})
UNHEALTHY_VERSION_STATES = frozenset({"mismatch", "conflict", "invalid", "unverified", "error"})


@dataclass(frozen=True)
class SourceScopeHealth:
    """四维度显式拆分来源健康与充分性，禁止将查询成功或单行回执混同为覆盖完整。"""

    query_success: bool
    query_trusted: bool
    coverage_sufficient: bool
    can_judge_absence_defect: bool
    status: str
    reason: str


def _clean_scope_token(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _automatic_material_active() -> bool:
    state = material.context()
    return isinstance(state, Mapping) and state.get("automatic_material") is not None


def assess_source_scope_health(scope: Mapping[str, object] | None) -> SourceScopeHealth:
    """按严格正向白名单评估单个来源范围的查询成功、可信性、覆盖完整性及缺失判缺陷条件。

    - None、非映射、空字典、缺少 status、empty_unconfirmed、unrecognized 或任何未知状态值一律拒绝；
    - 截断/分页未完成、查询异常/超时/权限不足、版本异常、held/conflict 发布状态一律不视为可信；
    - 查询成功（含 0 行）不自动等于来源覆盖完整；单行 receipt_verified 不自动等于指定范围/时间窗完整；
    - 仅当 coverage 命中已验证完整集合且 can_judge_clinical_absence 为 True（且若存在 publication
      字段须命中已核验发布集合）时，才认定 coverage_sufficient=True。
    """
    if not isinstance(scope, Mapping) or not scope:
        return SourceScopeHealth(False, False, False, False, "", "scope_missing_or_empty")

    raw_status = scope.get("status")
    status = _clean_scope_token(raw_status)
    if not status or status not in HEALTHY_QUERY_STATUSES:
        return SourceScopeHealth(
            False,
            False,
            False,
            False,
            status,
            f"scope_status_unhealthy:{status or 'missing'}",
        )

    if (
        scope.get("truncated") is True
        or scope.get("pagination_incomplete") is True
        or scope.get("has_more") is True
    ):
        return SourceScopeHealth(False, False, False, False, status, "scope_truncated")

    if (
        scope.get("query_error")
        or scope.get("error")
        or scope.get("timeout") is True
        or scope.get("permission_denied") is True
    ):
        return SourceScopeHealth(False, False, False, False, status, "scope_query_failed")

    if scope.get("known_integrity_gap") is True or scope.get("excluded_or_held_present") is True:
        return SourceScopeHealth(True, False, False, False, status, "scope_integrity_gap")

    material_state = _clean_scope_token(scope.get("validation_material_state"))
    if material_state in UNHEALTHY_MATERIAL_STATES:
        return SourceScopeHealth(True, False, False, False, status, "scope_material_state_unhealthy")

    version_state = _clean_scope_token(
        scope.get("version_status") or scope.get("source_version_status")
    )
    if version_state in UNHEALTHY_VERSION_STATES:
        return SourceScopeHealth(
            True,
            False,
            False,
            False,
            status,
            f"scope_version_unhealthy:{version_state}",
        )

    raw_pub = scope.get("publication")
    has_pub_field = "publication" in scope and raw_pub is not None
    if isinstance(raw_pub, Mapping):
        pub = _clean_scope_token(raw_pub.get("status"))
    else:
        pub = _clean_scope_token(raw_pub)
    if has_pub_field and (not pub or pub in UNHEALTHY_PUBLICATION_STATES):
        return SourceScopeHealth(
            True,
            False,
            False,
            False,
            status,
            f"scope_publication_unhealthy:{pub or 'invalid'}",
        )

    cov_raw = scope.get("coverage")
    cov = _clean_scope_token(cov_raw)
    if cov in {"incomplete", "partial", "truncated", "failed", "error"}:
        return SourceScopeHealth(True, True, False, False, status, f"coverage_incomplete:{cov}")

    absence_allowed = scope.get("can_judge_clinical_absence") is True
    # 明确异常发布状态（failed/held/conflict/truncated/invalid 等）已在上文阻断；
    # 此处若存在 publication，允许正式已核验态或 describe_source 兼容默认态 receipt_unverified（仅当 coverage 与 can_judge_clinical_absence 均显式证明完整时），
    # 但单行 receipt_verified 在 coverage!=complete 或 can_judge_clinical_absence!=True 时仍严格为 False。
    pub_allowed = (
        pub in VERIFIED_PUBLICATION_STATES or pub == "receipt_unverified"
    ) if has_pub_field else True
    has_cov_str = isinstance(cov_raw, str) and bool(cov_raw.strip())
    cov_verified = (cov in VERIFIED_COVERAGE_STATES) if has_cov_str else (
        absence_allowed if (cov_raw is None or isinstance(cov_raw, Mapping)) else False
    )

    if absence_allowed and cov_verified and pub_allowed:
        can_judge_defect = status != "body_empty"
        return SourceScopeHealth(
            True,
            True,
            True,
            can_judge_defect,
            status,
            "coverage_verified",
        )

    reason = "empty_coverage_unproven" if status in EMPTY_QUERY_STATUSES else "coverage_unproven"
    return SourceScopeHealth(True, True, False, False, status, reason)


def source_scope_query_healthy(scope: Mapping[str, object] | None) -> bool:
    """严格白名单判断来源查询是否成功且结果可信（用于正向证据可用性，不等于覆盖完整）。"""
    health = assess_source_scope_health(scope)
    return health.query_success and health.query_trusted


def source_scope_query_readable_or_unconfirmed_empty(scope: Mapping[str, object] | None) -> bool:
    """严格白名单判断来源是否已完成合法查询（含 empty_unconfirmed 仅用于已有独立正向文书交叉核对）。

    绝不放行 None、{}、缺少 status、unrecognized、table_missing、columns_missing、not_supplied、
    unknown、error、query_error、timeout、permission_denied、truncated、held 或版本异常。
    """
    if not isinstance(scope, Mapping) or not scope:
        return False
    status = _clean_scope_token(scope.get("status"))
    if status == "empty_unconfirmed":
        synthesized = dict(scope)
        synthesized["status"] = "empty"
        return source_scope_query_healthy(synthesized)
    return source_scope_query_healthy(scope)


def source_scope_coverage_sufficient(scope: Mapping[str, object] | None) -> bool:
    """严格判断来源覆盖是否已证明完整（用于 0 行阴性/不适用边界）。"""
    health = assess_source_scope_health(scope)
    return health.query_success and health.query_trusted and health.coverage_sufficient


def source_scope_can_judge_absence_defect(scope: Mapping[str, object] | None) -> bool:
    """严格判断是否具备依据缺失材料判定临床缺陷的来源前提。"""
    health = assess_source_scope_health(scope)
    return health.can_judge_absence_defect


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
    normalized_status = _clean_scope_token(status)
    if normalized_status in CONTRACT_READY_STATUSES:
        resolved_status = "available" if rows else "empty_unconfirmed"
        # 只在真实正文列存在时标记，纯结构化表不能因没有 record_content 判空。
        body_fields = set(columns).intersection({"record_content", "surgery_process"})
        if (
            rows
            and body_fields
            and not any(
                str(row.get(key) or "").strip() for row in rows for key in body_fields
            )
        ):
            resolved_status = "body_empty"
    elif normalized_status in {"table_missing", "columns_missing"}:
        resolved_status = normalized_status
    else:
        # 禁止将未识别/失败状态经由黑名单未命中静默升级为 available 或 empty_unconfirmed。
        resolved_status = "unavailable"
    return {
        "protocol": PROTOCOL,
        "status": resolved_status,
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


def _scope_has_unhealthy_status(scope: Mapping[str, object]) -> bool:
    """区分明确异常/空对象范围与仅声明 can_judge_clinical_absence=False 的最小范围标记。"""
    if not isinstance(scope, Mapping) or not scope:
        return True
    if "status" not in scope:
        # 兼容仅声明 can_judge_clinical_absence=False 的最小范围对象：不破坏正向合规，但阻断缺失判缺陷。
        if set(scope) == {"can_judge_clinical_absence"}:
            return False
        return True
    return not source_scope_query_healthy(scope)


def _legacy_source_reason(decision, source_keys, materials, read_issue):
    """历史执行入口专用。保留旧来源缺口优先级及首程超时口径。"""
    from .luxian_0609.decision_model import EvidenceState, QcDirection

    scopes = {
        key: scope for key in source_keys if (scope := bound_scope(key, materials)) is not None
    }
    if not scopes:
        return None
    gap = any(_scope_has_unhealthy_status(scope) for scope in scopes.values())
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
    return _UNPROVEN if any(not source_scope_can_judge_absence_defect(v) for v in required) else None


_NON_TABLE_SCOPE_KEYS = frozenset({"evaluation_context.horizon"})
# B03：部分基础时限规则把可选出院记录作为终点参考纳入 fact_refs；
# 判定目标缺失（required_document_missing）时，无关空出院记录覆盖未知不得拦下已证实的目标文书缺失。
_OPTIONAL_HORIZON_ONLY_SOURCES_BY_RULE: dict[str, frozenset[str]] = {
    "LX0609-01-01-01": frozenset({"discharge_record"}),
    "LX0609-02-01-01": frozenset({"discharge_record"}),
    "LX0609-02-01-02": frozenset({"discharge_record"}),
}
_WINDOW_PENDING_REASONS = frozenset({"evaluation_window_not_mature", "evaluation_window_not_started"})
# B 类多事件规则：单条未到期记录无法排除未取全来源中更早的成熟事件，来源覆盖未知时保持 source_readiness_unproven。
_CLASS_B_IMMATURE_KEEP_UNPROVEN_RULES = frozenset({
    "LX0609-02-01-05",
    "LX0609-10-02-01",
})


def _table_scope_keys(source_keys) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            key for key in (source_keys or ())
            if isinstance(key, str) and key.strip() and key not in _NON_TABLE_SCOPE_KEYS
        )
    )


def _resolve_scoped_required_sources(
    decision,
    materials,
    rule_metadata: Mapping[str, object] | None = None,
) -> tuple[str, ...] | None:
    """读取规则显式声明的 scoped_required_sources（如 Z11 纯检验会诊建议），经白名单校验后返回。"""
    from .luxian_0609.source_registry import allowed_source_keys

    candidates = None
    if isinstance(rule_metadata, Mapping):
        candidates = rule_metadata.get("scoped_required_sources")
    if candidates is None:
        candidates = getattr(decision, "scoped_required_sources", None)
    if candidates is None and materials is not None:
        getter = getattr(materials, "scoped_required_sources", None)
        if callable(getter):
            candidates = getter(decision.rule_id)
        else:
            scoped_map = getattr(materials, "rule_scoped_required_sources", None)
            if isinstance(scoped_map, Mapping):
                candidates = scoped_map.get(decision.rule_id)
    if candidates is None:
        state = material.context()
        if isinstance(state, Mapping):
            scoped_map = state.get("scoped_required_sources")
            if isinstance(scoped_map, Mapping):
                candidates = scoped_map.get(decision.rule_id)
    if candidates is None:
        for item in getattr(decision, "criterion_results", ()) or ():
            if (
                getattr(item, "criterion_id", "") == "scoped_required_sources"
                or getattr(item, "rationale_code", "") == "scoped_required_sources"
            ) and getattr(item, "dimensions", ()):
                candidates = item.dimensions
                break
    if candidates is None and decision.rule_id == "LX0609-03-01-04":
        from .luxian_0609.native_consultation_episode_execution import (
            get_consultation_scoped_required_sources,
        )
        candidates = get_consultation_scoped_required_sources(
            getattr(decision, "snapshot_hash", ""),
            decision.rule_id,
        )
    if candidates is None or isinstance(candidates, (str, bytes)):
        return None
    try:
        items = tuple(
            dict.fromkeys(
                key.strip()
                for key in candidates
                if isinstance(key, str) and key.strip()
            )
        )
    except TypeError:
        return None
    if not items:
        return None
    allowed = allowed_source_keys(decision.rule_id)
    if any(key not in allowed or key in _NON_TABLE_SCOPE_KEYS for key in items):
        return None
    return items


def _material_source_reason(
    decision,
    observed,
    gap,
    observations,
    materials,
    source_keys,
    *,
    rule_metadata: Mapping[str, object] | None = None,
):
    from .luxian_0609.decision_model import QcDirection
    from .material_review import (
        course_candidates_sufficient,
        pathology_sampling_candidates_read,
        sample_course_candidates_read,
        single_document_content_defect_evaluable,
        source_coverage_proven,
        window_course_records_minimally_sufficient,
    )

    if decision.qc_direction is QcDirection.DEFECT:
        if decision.positive_document_refs:
            return None
        if (
            decision.reason_code in _ABSENCE_REASONS
            and decision.fact_refs
            and single_document_content_defect_evaluable(decision.rule_id, materials)
        ):
            return None
        target_keys = _table_scope_keys(source_keys)
        if decision.reason_code == "required_document_missing":
            if (
                decision.rule_id == "LX0609-03-01-01"
                and decision.fact_refs
                and source_coverage_proven(materials, "consultation_record")
            ):
                return None
            if decision.rule_id == "LX0609-04-01-03" and decision.fact_refs:
                return None if source_coverage_proven(materials, "presurg_discussion") else _UNPROVEN
            if decision.rule_id == "LX0609-04-01-01" and decision.fact_refs:
                return None if source_coverage_proven(materials, "presurg_summary") else _UNPROVEN
            if decision.rule_id == "LX0609-04-02-01" and decision.fact_refs:
                return None if source_coverage_proven(materials, "surgery_record") else _UNPROVEN
            if decision.rule_id == "LX0609-04-04-03" and decision.fact_refs:
                return None if source_coverage_proven(materials, "anesthesia_record") else _UNPROVEN
            if decision.rule_id == "LX0609-08-01-01" and decision.fact_refs:
                return None if source_coverage_proven(materials, "discharge_record") else _UNPROVEN
            ignored_optional = _OPTIONAL_HORIZON_ONLY_SOURCES_BY_RULE.get(decision.rule_id, frozenset())
            filtered_targets = tuple(key for key in target_keys if key not in ignored_optional) or target_keys
            # 仅要求缺失的目标表具备真实覆盖证明（已有行的锚点表如 inpat_registration 不必证明空表缺失）。
            empty_targets = tuple(
                item.source_key
                for item in (observations or ())
                if item.source_key in filtered_targets and item.query_state.value == "empty"
            )
            checked_keys = empty_targets or filtered_targets
            if checked_keys and source_coverage_proven(materials, *checked_keys):
                return None
            return _UNPROVEN
        if not observed and not gap and decision.reason_code in _ABSENCE_REASONS:
            if decision.rule_id == "LX0609-04-01-03" and decision.fact_refs:
                # P03：MDT 缺失必须绑定术前讨论来源覆盖证明，绝不得仅凭手术来源证明扣分。
                if source_coverage_proven(materials, "presurg_discussion"):
                    return None
                return _UNPROVEN
            if decision.rule_id == "LX0609-05-01-04" and decision.fact_refs:
                # A05：重点药用前送检缺件须检验主表与明细覆盖均已证完整。
                if source_coverage_proven(materials, "labtest_master", "labtest_item_report"):
                    return None
                return _UNPROVEN
            # 已逐事件核对提交样本、已验证 CDM 覆盖或窗内最小充分病程时，不得再次按整表缺失拦回。
            if decision.rule_id in {
                "LX0609-06-01-02", "LX0609-06-01-04", "LX0609-06-01-05",
                "LX0609-06-03-03", "LX0609-06-03-04",
            } and decision.reason_code == "requirement_violated" and decision.fact_refs:
                course_keys = (
                    "first_course_record", "daily_course_record", "senior_course_record", "rescue_record",
                )
                if (
                    sample_course_candidates_read(materials, course_keys)
                    or course_candidates_sufficient(materials, course_keys, allow_submit_time_fallback=True, allow_empty_when_proven=True)
                    or source_coverage_proven(materials, *course_keys)
                    or window_course_records_minimally_sufficient(
                        materials, course_keys, allow_submit_time_fallback=True,
                    )
                ):
                    return None
            if (
                decision.rule_id == "LX0609-06-02-03"
                and decision.reason_code == "requirement_violated"
                and decision.fact_refs
            ):
                course_keys = ("daily_course_record", "senior_course_record")
                if (
                    sample_course_candidates_read(materials, course_keys)
                    or course_candidates_sufficient(materials, course_keys, allow_submit_time_fallback=True, allow_empty_when_proven=True)
                    or source_coverage_proven(materials, *course_keys)
                    or window_course_records_minimally_sufficient(
                        materials, course_keys, allow_submit_time_fallback=True,
                    )
                ):
                    return None
            if (
                decision.rule_id == "LX0609-05-01-03"
                and decision.reason_code == "requirement_violated"
                and decision.fact_refs
            ):
                course_keys = ("daily_course_record", "senior_course_record")
                if (
                    sample_course_candidates_read(materials, course_keys)
                    or course_candidates_sufficient(materials, course_keys, allow_submit_time_fallback=True, allow_empty_when_proven=True)
                    or source_coverage_proven(materials, *course_keys)
                    or window_course_records_minimally_sufficient(
                        materials, course_keys, allow_submit_time_fallback=True,
                    )
                ):
                    return None
            if (
                decision.rule_id == "LX0609-06-02-02"
                and decision.reason_code == "requirement_violated"
                and decision.fact_refs
            ):
                try:
                    has_surgery = bool(
                        materials is not None
                        and materials.has_source("surgery_record")
                        and materials.rows("surgery_record")
                    )
                except Exception:
                    has_surgery = False
                if has_surgery:
                    required_keys: tuple[str, ...] = ("surgery_record",)
                elif materials is not None and materials.has_source("senior_course_record"):
                    required_keys = ("surgery_record", "daily_course_record", "senior_course_record")
                else:
                    required_keys = ("surgery_record", "daily_course_record")
                if pathology_sampling_candidates_read(materials, required_keys):
                    return None
            if (
                decision.rule_id == "LX0609-03-01-01"
                and decision.reason_code in {"required_document_missing", "requirement_violated"}
                and decision.fact_refs
            ):
                # 03-01-01 在已有绑定会诊医嘱事实时，只要请会诊执行记录来源覆盖已证明即可判不合规。
                if source_coverage_proven(materials, "consultation_record"):
                    return None
                return _UNPROVEN
            if (
                decision.rule_id == "LX0609-03-01-04"
                and decision.reason_code == "requirement_violated"
                and decision.fact_refs
            ):
                # Z11 / B4：若结果证据或元数据声明了 scoped_required_sources（如纯检验建议不强求药品表），
                # 仅校验该受控集合对应的来源覆盖；未声明时继续核全四源。
                scoped_required = _resolve_scoped_required_sources(
                    decision, materials, rule_metadata,
                )
                required_030104 = scoped_required or (
                    "inpat_drug_order",
                    "inpat_nondrug_order",
                    "daily_course_record",
                    "senior_course_record",
                )
                if source_coverage_proven(materials, *required_030104):
                    return None
                return _UNPROVEN
            if (
                decision.rule_id == "LX0609-03-01-05"
                and decision.reason_code == "requirement_violated"
                and decision.fact_refs
            ):
                # 03-01-05 在无单篇正面缺陷证据时，仅当会诊记录及后续日常/上级查房三类应查来源
                # 均具备完整覆盖证明（且已核查仍无具体书面处置）才允许判不合规，否则 fail-closed。
                if source_coverage_proven(
                    materials,
                    "consultation_record",
                    "daily_course_record",
                    "senior_course_record",
                ):
                    return None
                return _UNPROVEN
            if decision.fact_refs and target_keys and source_coverage_proven(materials, *target_keys):
                return None
            return _UNPROVEN
    if observed or gap:
        return None
    if not observations:
        if any(
            (scope := bound_scope(key, materials)) is not None and _scope_has_unhealthy_status(scope)
            for key in source_keys
        ):
            return _UNPROVEN
        return None
    if any(
        item.query_state.value == "available" and item.record_count
        and (
            (scope := bound_scope(item.source_key, materials)) is None
            or not _scope_has_unhealthy_status(scope)
        )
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

    from .luxian_0609.exam_trigger_absence import (
        CT_MRI_RULE_IDS,
        is_verified_ctmri_absence,
    )

    if (
        decision.rule_id in CT_MRI_RULE_IDS
        and decision.reason_code in {"performed_event_absent", "trigger_absent_complete", "exam_fact_absent"}
        and is_verified_ctmri_absence(snapshot=snapshot, materials=materials)
        and source_keys
        and len(selected) == len(source_keys)
        and not any(item.query_state is QueryStatus.ERROR for item in selected)
        and not any(item.completeness is SourceCompleteness.TRUNCATED for item in selected)
        and not any(
            item.source_key != "exam_master"
            and (
                item.query_state is QueryStatus.UNAVAILABLE
                or item.completeness is not SourceCompleteness.COMPLETE
            )
            for item in selected
        )
        and bool(set(decision.fact_refs) & set(snapshot.document_refs))
    ):
        return decision

    if (
        decision.rule_id in {"LX0609-06-03-02", "LX0609-06-03-03", "LX0609-06-03-04"}
        and decision.reason_code == "trigger_absent_complete"
        and source_keys
        and len(selected) == len(source_keys)
        and not any(item.query_state is QueryStatus.ERROR for item in selected)
        and not any(item.completeness is SourceCompleteness.TRUNCATED for item in selected)
        and not any(
            item.query_state is QueryStatus.UNAVAILABLE
            or item.completeness is not SourceCompleteness.COMPLETE
            for item in selected
        )
        and bool(set(decision.fact_refs) & set(snapshot.document_refs))
    ):
        from .luxian_0609.culture_trigger_absence import is_verified_culture_absence
        if is_verified_culture_absence(snapshot=snapshot, materials=materials):
            return decision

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
                    or (
                        (scope := bound_scope(item.source_key, materials)) is not None
                        and (
                            not source_scope_query_healthy(scope)
                            or scope.get("status") not in AFFIRMATIVE_SCOPE_STATES
                        )
                    )
                )
            )
            for item in selected
        ):
            reason = "source_readiness_unproven"
    elif reason is None and material_review_active() and decision.reason_code in _WINDOW_PENDING_REASONS:
        # L08 / B07 / H11：在院未到期不得被来源护栏改写成 source_readiness_unproven。
        # 若所有依赖来源均满足不适用回执契约则保持原决策；若含未证明覆盖的空目标源且原因码为
        # evaluation_window_not_mature，则以 DATA_GAP 保留 evaluation_window_not_mature（映射到 S06）。
        scopes_receipt_ok = not any(
            (scope := bound_scope(key, materials)) is not None
            and (
                not source_scope_coverage_sufficient(scope)
                or scope.get("status") not in {*AFFIRMATIVE_SCOPE_STATES, "empty"}
            )
            for key in source_keys
        )
        if scopes_receipt_ok:
            return decision
        if (
            decision.reason_code == "evaluation_window_not_mature"
            and decision.rule_id not in _CLASS_B_IMMATURE_KEEP_UNPROVEN_RULES
        ):
            return downgrade_source_decision(
                decision,
                "evaluation_window_not_mature",
                version="applicability-source-guard-v1",
                origin="",
            )
        reason = "source_readiness_unproven"
    elif reason is None and material_review_active() and decision.rule_id in TRIGGER_SOURCES and decision.reason_code == "trigger_absent_complete":
        sources = TRIGGER_SOURCES[decision.rule_id]
        if trigger_rows_identifiable(decision.rule_id, materials, selected) and any(
            item.record_count and item.source_key in sources
            and (
                (scope := bound_scope(item.source_key, materials)) is None
                or (
                    source_scope_query_healthy(scope)
                    and scope.get("status") in AFFIRMATIVE_SCOPE_STATES
                )
            )
            for item in selected
        ):
            return replace(decision, evaluator_version=OBSERVED_TRIGGER_VERSION)
        reason = "source_unavailable" if any(item.record_count and item.source_key in sources for item in selected) else "source_empty"
    elif reason is None and material_review_active():
        from .material_review import (
            sample_has_only_non_surgery_orders,
            sample_without_pathology_trigger,
            source_coverage_proven,
        )
        if decision.reason_code == "trigger_absent_complete":
            if decision.rule_id == "LX0609-03-01-01":
                if source_coverage_proven(materials, "inpat_nondrug_order"):
                    from .luxian_0609.consultation_disposition_record import (
                        classify_consultation_order_execution_state,
                    )
                    from .luxian_0609.evidence_material import (
                        EvidenceMaterialTruncated,
                        EvidenceMaterialUnavailable,
                    )
                    try:
                        nondrug_rows = materials.rows("inpat_nondrug_order") if materials is not None else ()
                    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
                        nondrug_rows = None
                    if nondrug_rows is not None and not any(
                        classify_consultation_order_execution_state(row) in {"executed", "unresolved"}
                        for row in nondrug_rows
                    ):
                        return decision
            if decision.rule_id in {"LX0609-03-01-04", "LX0609-03-01-05"}:
                if (
                    bool(set(decision.fact_refs) & set(snapshot.document_refs))
                    and source_coverage_proven(materials, "consultation_record")
                ):
                    return decision
                if source_coverage_proven(materials, "consultation_record", "inpat_nondrug_order"):
                    from .luxian_0609.consultation_disposition_record import has_active_consultation_order_rows
                    from .luxian_0609.evidence_material import EvidenceMaterialTruncated, EvidenceMaterialUnavailable
                    try:
                        nondrug_rows = materials.rows("inpat_nondrug_order") if materials is not None else ()
                    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
                        nondrug_rows = None
                    if nondrug_rows is not None and not has_active_consultation_order_rows(nondrug_rows):
                        return decision
            if decision.rule_id in {"LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03"}:
                from .luxian_0609.pathology_trigger_absence import is_verified_pathology_absence
                if sample_without_pathology_trigger() or is_verified_pathology_absence(
                    snapshot=snapshot, materials=materials,
                ):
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
        if (
            decision.rule_id in {"LX0609-03-01-04", "LX0609-03-01-05"}
            and decision.reason_code == "trigger_absent_complete"
        ):
            try:
                from .luxian_0609.consultation_disposition_record import (
                    is_verified_consultation_absence,
                )
            except ImportError:
                is_verified_consultation_absence = None
            if is_verified_consultation_absence is not None and is_verified_consultation_absence(
                snapshot=snapshot, materials=materials,
            ):
                return decision
        reason = "source_empty" if all(item.query_state is QueryStatus.EMPTY for item in selected) else "source_readiness_unproven"
    elif reason is None and decision.rule_id not in EVENT_LEDGER_RULES and any(
        (scope := bound_scope(key, materials)) is not None
        and (
            not source_scope_coverage_sufficient(scope)
            or scope.get("status") not in {*AFFIRMATIVE_SCOPE_STATES, "empty"}
        )
        for key in source_keys
    ):
        reason = "source_readiness_unproven"
    if (
        reason is not None
        and decision.reason_code == "evaluation_window_not_mature"
        and reason == _UNPROVEN
        and decision.rule_id not in _CLASS_B_IMMATURE_KEEP_UNPROVEN_RULES
    ):
        # 即使 affirmative_applicability=True 下绑定了空目标源，也不得把“在院未到期”改写成覆盖未知。
        if not any(item.query_state is QueryStatus.ERROR for item in selected) and not any(
            item.completeness is SourceCompleteness.TRUNCATED for item in selected
        ) and not any(item.query_state is QueryStatus.UNAVAILABLE for item in selected):
            return downgrade_source_decision(
                decision,
                "evaluation_window_not_mature",
                version="applicability-source-guard-v1",
                origin="",
            )
    if reason is None:
        return decision
    origin = decision.guard_origin_reason_code or (
        decision.reason_code if reason == _UNPROVEN and decision.reason_code != _UNPROVEN else ""
    )
    return downgrade_source_decision(decision, reason, version="applicability-source-guard-v1", origin=origin)


def guard_decision(decision, source_keys, *, consumed_observations=(), materials=None, rule_metadata=None):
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
        reason = _material_source_reason(
            decision,
            observed,
            gap,
            consumed_observations,
            materials,
            source_keys,
            rule_metadata=rule_metadata,
        )
    if not reason or decision.reason_code == reason:
        return decision
    return downgrade_source_decision(decision, reason, version="cdm-auto-scope-v1", origin=decision.reason_code if reason == _UNPROVEN else "")


def guard_bound_rule_decision(
    decision,
    *,
    snapshot,
    materials,
    source_keys,
    selected,
    fallback_source_keys=(),
    rule_metadata=None,
):
    """唯一来源护栏入口：所有已绑定裁决只经过此处一次来源核验，不跨模块重复判断。"""
    from .luxian_0609 import applicability_receipt
    from .luxian_0609.decision_model import ApplicabilityState

    if decision.applicability is ApplicabilityState.NOT_APPLICABLE:
        return applicability_receipt.guard_not_applicable_sources(
            decision, snapshot=snapshot, materials=materials, source_keys=source_keys, selected=selected,
        )
    return guard_decision(
        decision,
        source_keys or fallback_source_keys,
        materials=materials,
        consumed_observations=selected,
        rule_metadata=rule_metadata,
    )
