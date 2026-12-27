"""LX0609 native 决策的客户结果白名单渲染器。"""

from __future__ import annotations

from datetime import datetime
from math import ceil
import re
from types import NotImplementedType
from typing import Any, Callable, Literal, Mapping, Sequence

from ..luxian_0609_rule_catalog import (
    LUXIAN_0609_RULE_SET_KEY,
    get_luxian_0609_rule,
)
from ..luxian_0609_result_schema import (
    CUSTOMER_SCHEMA_VERSION,
    RULE_SET_VERSION,
)
from .decision_reducer import CustomerFinalState, ReducedRuleDecision, compliance_flag
from .customer_remediation import (
    build_customer_remediation_suggestion,
)
from .rule_contracts import load_luxian_0609_rule_contracts
from .source_gap_contract import customer_gap_message
from .surgery_text_fact_contract import LX0609_025_REQUIRED_FIELDS
from .surgery_gate_result_mapping import surgery_timeliness_gap_display
from .course_quality_result_mapping import course_gap_display
from .continuity_result_mapping import (
    consultation_business_time_gap_display,
    physician_signature_gap_fields,
    transfer_event_association_gap_display,
)
from .discharge_result_mapping import (
    discharge_approval_gap_display,
    discharge_course_body_gap_display,
    discharge_course_time_gap_display,
)
from .tumor_pathology_result_mapping import pathology_report_gap_missing_fields


CUSTOMER_RESULT_KEYS = frozenset(
    {
        "rule_id",
        "rule_code",
        "rule_name",
        "qc_point_id",
        "rule_set_key",
        "rule_set_version",
        "rule_version",
        "schema_version",
        "status",
        "result_status",
        "is_compliant",
        "findings",
        "evidence",
        "suggestion",
        "confidence",
        "reason_code",
        "evidence_items",
        "criterion_results",
        "business_status_code",
        "business_status",
        "business_status_label",
        "business_reason_summary",
        "business_dimension",
        "data_gap_subcode",
    }
)

SEVEN_STATE_FIELD_KEYS: tuple[str, ...] = (
    "business_status_code",
    "business_status",
    "business_status_label",
    "business_reason_summary",
    "business_dimension",
    "data_gap_subcode",
)

SEVEN_STATE_ORDER: tuple[str, ...] = ("S01", "S02", "S03", "S04", "S05", "S06", "S07")

SEVEN_STATE_META: dict[str, dict[str, str]] = {
    "S01": {"code": "S01", "status": "compliant", "label": "合规", "dimension": "clinical"},
    "S02": {"code": "S02", "status": "non_compliant", "label": "不合规", "dimension": "clinical"},
    "S03": {"code": "S03", "status": "not_applicable", "label": "不适用", "dimension": "clinical"},
    "S04": {"code": "S04", "status": "insufficient_data", "label": "数据不足", "dimension": "system_material"},
    "S05": {"code": "S05", "status": "manual_review", "label": "需人工复核", "dimension": "clinical"},
    "S06": {"code": "S06", "status": "evaluation_pending", "label": "暂未到评价时点", "dimension": "system_material"},
    "S07": {"code": "S07", "status": "technical_failure", "label": "技术异常", "dimension": "system_material"},
}

_TECHNICAL_ERROR_REASON_CODES = frozenset(
    {
        "model_invalid_output",
        "model_call_failed",
        "model_timeout",
        "model_rate_limited",
        "model_unavailable",
        "model_response_truncated",
        "schema_mismatch",
        "evidence_grounding_failed",
        "json_parse_error",
        "llm_client_unconfigured",
        "source_query_error",
        "decision_contract_violation",
        "customer_result_contract_violation",
        "canonical_result_envelope_invalid",
        "execution_exception",
        "internal_error",
    }
)

_MANUAL_REVIEW_REASON_CODES = frozenset(
    {
        "manual_review_required",
        "applicability_conflict",
        "evidence_conflict",
        "diagnosis_conflict",
        "malignancy_diagnosis_conflict",
        "semantic_conflict",
        "clinical_judgment_required",
    }
)

_PENDING_WINDOW_REASON_CODES = frozenset(
    {
        "evaluation_window_not_mature",
        "evaluation_window_not_started",
    }
)

_DATA_GAP_SUBCODE_LABELS: dict[str, str] = {
    "D01": "来源未接入",
    "D02": "来源查询失败或权限不足",
    "D03": "必要文书未取得",
    "D04": "必要字段缺失",
    "D05": "权威时间缺失",
    "D06": "事件关联无法确定",
    "D07": "数据版本或时间冲突",
    "D08": "材料覆盖范围未证明",
    "D09": "数据迟到或尚未发布",
    "D10": "数据质量异常",
}

_DATA_GAP_SUBCODE_BY_REASON: dict[str, str] = {
    "source_unavailable": "D01",
    "source_query_failed": "D02",
    "target_report_missing": "D03",
    "rescue_record_missing_after_trigger": "D03",
    "required_field_missing": "D04",
    "transfusion_comparison_fields_unavailable": "D04",
    "authoritative_time_missing": "D05",
    "authoritative_report_time_missing": "D05",
    "document_completion_time_missing": "D05",
    "rescue_end_time_missing": "D05",
    "positive_assertion_not_explicit": "D05",
    "association_failed": "D06",
    "linkage_unresolved": "D06",
    "authoritative_time_conflict": "D07",
    "source_empty": "D08",
    "source_truncated": "D08",
    "source_readiness_unproven": "D08",
    "applicability_source_gap": "D08",
    "candidate_scope_incomplete": "D08",
    "diagnosis_scope_uncertain": "D08",
    "report_not_final": "D09",
    "data_late_arrival": "D09",
}

_SPECIFIC_S04_REASON_BY_RULE_AND_CODE: dict[tuple[str, str], str] = {
    ("LX0609-06-01-01", "source_unavailable"): "缺少检查报告",
    ("LX0609-06-01-01", "source_empty"): "缺少检查报告",
    ("LX0609-06-01-01", "target_report_missing"): "缺少检查报告",
    ("LX0609-06-01-02", "source_unavailable"): "缺少检查医嘱或检查前病程依据",
    ("LX0609-06-01-03", "source_unavailable"): "缺少检查报告",
    ("LX0609-06-01-03", "source_empty"): "缺少检查报告",
    ("LX0609-06-01-03", "target_report_missing"): "缺少检查报告",
    ("LX0609-06-01-04", "source_unavailable"): "缺少检查报告",
    ("LX0609-06-01-04", "source_empty"): "缺少检查报告",
    ("LX0609-06-01-04", "target_report_missing"): "缺少检查报告",
    ("LX0609-06-01-04", "authoritative_report_time_missing"): "缺少检查报告权威时间",
    ("LX0609-06-01-04", "association_failed"): "检查医嘱与报告关联无法确定",
    ("LX0609-06-01-05", "source_unavailable"): "缺少检查报告",
    ("LX0609-06-01-05", "source_empty"): "缺少检查报告",
    ("LX0609-06-01-05", "target_report_missing"): "缺少检查报告",
    ("LX0609-06-03-02", "target_report_missing"): "缺少微生物培养报告",
    ("LX0609-06-03-03", "target_report_missing"): "缺少微生物培养报告",
    ("LX0609-06-03-04", "target_report_missing"): "缺少微生物培养报告",
    ("LX0609-06-02-01", "target_report_missing"): "缺少病理检查报告",
    ("LX0609-06-02-01", "source_empty"): "缺少病理检查报告",
    ("LX0609-02-01-02", "positive_assertion_not_explicit"): "缺少查房医师职称依据",
    ("LX0609-02-01-02", "required_field_missing"): "缺少查房医师职称依据",
    ("LX0609-02-01-02", "physician_title_missing"): "缺少查房医师职称依据",
    ("LX0609-02-01-02", "source_readiness_unproven"): "缺少查房医师职称依据",
    ("LX0609-02-01-02", "source_empty"): "缺少查房医师职称依据",
    ("LX0609-02-01-01", "positive_assertion_not_explicit"): "缺少主治医师查房时间或职称依据",
    ("LX0609-01-02-01", "document_completion_time_missing"): "缺少首次病程记录完成时间",
    ("LX0609-01-01-01", "document_completion_time_missing"): "缺少入院记录完成时间",
    ("LX0609-01-01-01", "authoritative_time_missing"): "缺少入院时间或入院记录时间",
    ("LX0609-08-01-01", "authoritative_time_missing"): "缺少出院时间或出院记录完成时间",
    ("LX0609-05-01-04", "authoritative_time_missing"): "缺少病原学标本采样时间",
}

_SPECIFIC_S04_REASON_BY_RULE: dict[str, str] = {
    "LX0609-10-01-01": "无法确认经治医师变更",
    "LX0609-02-01-02": "缺少查房医师职称依据",
    "LX0609-03-01-01": "未取得有效会诊意见",
    "LX0609-03-01-02": "未取得有效会诊申请资料",
    "LX0609-03-01-03": "未取得有效会诊意见",
    "LX0609-03-01-04": "未取得有效会诊意见",
    "LX0609-03-01-05": "未取得有效会诊意见",
    "LX0609-06-01-01": "缺少检查报告",
    "LX0609-06-01-03": "缺少检查报告",
    "LX0609-06-01-04": "缺少检查报告",
    "LX0609-06-01-05": "缺少检查报告",
    "LX0609-06-03-02": "缺少微生物培养报告",
    "LX0609-06-03-03": "缺少微生物培养报告",
    "LX0609-06-03-04": "缺少微生物培养报告",
    "LX0609-06-02-01": "缺少病理检查报告或覆盖证明",
    "LX0609-06-02-02": "缺少病理取材资料或覆盖证明",
    "LX0609-06-02-03": "缺少病理报告或病程覆盖证明",
    "LX0609-04-02-06": "缺少住院转归或死亡记录依据",
    "LX0609-04-02-08": "缺少死亡记录或死亡时间依据",
    "LX0609-04-02-09": "缺少死亡记录权威时间依据",
    "LX0609-09-02-01": "缺少住院转归或死亡讨论依据",
    "LX0609-04-01-01": "缺少手术资料覆盖范围证明",
    "LX0609-04-02-01": "缺少手术记录或手术时间依据",
    "LX0609-04-04-03": "缺少麻醉方式或麻醉记录单依据",
    "LX0609-04-05-03": "缺少手术或术后首次病程依据",
    "LX0609-06-04-01": "缺少危急值报告时间或处置来源证明",
    "LX0609-06-04-02": "缺少危急值处置来源覆盖证明",
    "LX0609-05-02-01": "缺少院方正式化疗药品目录或医嘱依据",
    "LX0609-08-01-02": "缺少出院带药处方或带药明细依据",
}

_SPECIFIC_S06_REASON_BY_RULE: dict[str, str] = {
    "LX0609-06-02-01": "病理报告尚未到期",
    "LX0609-06-02-03": "病理报告尚未到期",
    "LX0609-09-02-01": "死亡讨论7日时限尚未到期",
    "LX0609-05-01-03": "抗菌药物48～72小时评价窗未到期",
    "LX0609-06-01-04": "检查报告后24小时观察窗未到期",
    "LX0609-06-01-05": "检查报告后24小时观察窗未到期",
    "LX0609-06-03-03": "培养报告后24小时观察窗未到期",
    "LX0609-06-03-04": "培养报告后24小时观察窗未到期",
}

_SPECIFIC_S05_REASON_BY_RULE: dict[str, str] = {
    "LX0609-08-01-04": "恶性肿瘤诊断存在冲突",
    "LX0609-01-02-02": "鉴别诊断关联需临床确认",
    "LX0609-08-01-05": "出院诊疗经过关联需临床确认",
    "LX0609-04-01-02": "急诊抢救手术判定存在冲突",
}


def _collect_diagnostic_codes(item: Mapping[str, Any]) -> set[str]:
    codes: set[str] = set()
    meta = item.get("metadata")
    sources = [item]
    if isinstance(meta, Mapping):
        sources.append(meta)
        for diag_key in ("model_failure_diagnostics", "delivery_contract_diagnostics"):
            diag = meta.get(diag_key)
            if isinstance(diag, Mapping):
                sources.append(diag)
    for diag_key in ("model_failure_diagnostics", "delivery_contract_diagnostics"):
        diag = item.get(diag_key)
        if isinstance(diag, Mapping):
            sources.append(diag)
    for src in sources:
        for key in ("reason_code", "failure_kind", "error_code", "error_kind", "validation_code"):
            val = str(src.get(key) or "").strip().lower()
            if val:
                codes.add(val)
        val_codes = src.get("validation_codes")
        if isinstance(val_codes, (list, tuple, set)):
            for vc in val_codes:
                text = str(vc or "").strip().lower()
                if text:
                    codes.add(text)
    return codes


def _specific_s07_reason(reason_code: str, diag_codes: set[str]) -> str:
    all_codes = diag_codes | ({reason_code} if reason_code else set())
    if any("grounding" in code for code in all_codes):
        return "模型引用证据校验失败"
    if any(code in {"schema_mismatch", "model_invalid_output", "json_parse_error"} for code in all_codes):
        return "模型输出格式校验失败"
    if any("timeout" in code for code in all_codes):
        return "模型调用超时"
    if any("rate_limit" in code for code in all_codes):
        return "模型服务限流"
    if any(code in {"source_query_error", "source_query_failed"} for code in all_codes):
        return "数据来源查询异常"
    if any(code in {"customer_result_contract_violation", "decision_contract_violation"} for code in all_codes):
        return "结果交付合同校验失败"
    return "模型或系统执行异常"


def _specific_s04_reason(
    rule_id: str,
    reason_code: str,
    item: Mapping[str, Any],
    subcode: str,
) -> str:
    facts = item.get("customer_display_facts")
    if isinstance(facts, Mapping):
        fk = str(facts.get("failure_kind") or "").strip().lower()
        if "title" in fk or "physician_title" in fk:
            return "缺少查房医师职称依据"
        if "handoff" in fk or "physician_change" in fk:
            return "无法确认经治医师变更"
        if "consultation" in fk and "opinion" in fk:
            return "未取得有效会诊意见"
        if "chemotherapy_catalog" in fk or "catalog_unconfirmed" in fk:
            return "缺少院方正式化疗药品目录依据"
    exact = _SPECIFIC_S04_REASON_BY_RULE_AND_CODE.get((rule_id, reason_code))
    if exact:
        return exact
    by_rule = _SPECIFIC_S04_REASON_BY_RULE.get(rule_id)
    if by_rule:
        return by_rule
    missing_sources = item.get("missing_sources")
    if not isinstance(missing_sources, list):
        details = item.get("data_gap_details")
        missing_sources = details.get("missing_sources") if isinstance(details, Mapping) else None
    if isinstance(missing_sources, list):
        cleaned = [str(s).strip() for s in missing_sources if isinstance(s, str) and str(s).strip()]
        if cleaned:
            return f"缺少{'、'.join(cleaned[:2])}"
    missing_fields = item.get("missing_fields")
    if not isinstance(missing_fields, list):
        details = item.get("data_gap_details")
        missing_fields = details.get("missing_fields") if isinstance(details, Mapping) else None
    if isinstance(missing_fields, list):
        cleaned = [str(f).strip() for f in missing_fields if isinstance(f, str) and str(f).strip()]
        if cleaned:
            return f"缺少{'、'.join(cleaned[:2])}"
    details = item.get("data_gap_details")
    if isinstance(details, Mapping):
        label = str(details.get("reason_label") or "").strip()
        if label and label not in {"待核实", "资料待核实", "现有数据不足"}:
            return label
    return _DATA_GAP_SUBCODE_LABELS.get(subcode, "缺少必要受控资料")


_TECHNICAL_ERROR_RAW_STATUSES = frozenset(
    {
        "technical_error",
        "technical_failure",
        "failed",
        "error",
        "technical_error_internal",
        "rejected_by_system",
    }
)

_FORBIDDEN_GENERIC_SUMMARY_DETAILS = frozenset(
    {
        "待核实",
        "资料待核实",
        "现有数据不足",
        "合规",
        "不合规",
        "不适用",
    }
)


def _safe_str_field(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_valid_persisted_seven_state_summary(
    summary: str,
    *,
    label: str,
    code: str | None,
) -> bool:
    if not summary or "待核实" in summary:
        return False
    if code in {"S01", "S02", "S03"}:
        return summary == label
    if code == "S06" and summary == label:
        return True
    for sep in ("·", " · "):
        prefix = f"{label}{sep}"
        if summary.startswith(prefix):
            detail = summary[len(prefix):].strip()
            return bool(detail) and detail not in _FORBIDDEN_GENERIC_SUMMARY_DETAILS
    return False


def project_seven_state_status(item: Mapping[str, Any]) -> dict[str, Any]:
    """将任意 Canonical 或历史质控条目投影为统一七态（S01–S07）及具体原因说明。

    不修改底层 `status` / `result_status` / `display_status` / `is_compliant`，
    确保向后兼容 Canonical 存储与历史接口；严禁把技术异常投成不合规或人工复核。
    """
    if not isinstance(item, Mapping):
        meta = SEVEN_STATE_META["S04"]
        return {
            "business_status_code": meta["code"],
            "business_status": meta["status"],
            "business_status_label": meta["label"],
            "business_reason_summary": f"{meta['label']}·缺少必要受控资料",
            "business_dimension": meta["dimension"],
            "data_gap_subcode": "D08",
        }

    rule_id = (
        _safe_str_field(item.get("rule_id"))
        or _safe_str_field(item.get("rule_code"))
        or _safe_str_field(item.get("qc_point_id"))
    ).upper()
    raw_status = (
        _safe_str_field(item.get("status"))
        or _safe_str_field(item.get("result_status"))
    ).lower()
    if not raw_status:
        if item.get("is_confirmed_issue") is True or item.get("is_compliant") is False:
            raw_status = "non_compliant"
        elif item.get("is_compliant") is True:
            raw_status = "compliant"
    reason_code = _safe_str_field(item.get("reason_code")).lower()
    diag_codes = _collect_diagnostic_codes(item)
    facts = item.get("customer_display_facts")
    if not isinstance(facts, Mapping):
        facts = item.get("decision_facts")
    if not isinstance(facts, Mapping):
        facts = item.get("facts_json")
    failure_kind = (
        _safe_str_field(facts.get("failure_kind")).lower()
        if isinstance(facts, Mapping)
        else ""
    )
    verification_kind = (
        _safe_str_field(facts.get("verification_kind")).lower()
        if isinstance(facts, Mapping)
        else ""
    )

    # 1. 技术异常硬红线：绝不误判为医生违规(S02)或推给医生人工复核(S05)
    if (
        raw_status in _TECHNICAL_ERROR_RAW_STATUSES
        or reason_code in _TECHNICAL_ERROR_REASON_CODES
        or any(code in _TECHNICAL_ERROR_REASON_CODES for code in diag_codes)
    ):
        meta = SEVEN_STATE_META["S07"]
        detail = _specific_s07_reason(reason_code, diag_codes)
        return {
            "business_status_code": meta["code"],
            "business_status": meta["status"],
            "business_status_label": meta["label"],
            "business_reason_summary": f"{meta['label']}·{detail}",
            "business_dimension": meta["dimension"],
            "data_gap_subcode": None,
        }

    # 2. 确定合规 / 确定不合规 / 确定不适用
    if raw_status == "compliant":
        meta = SEVEN_STATE_META["S01"]
        return {
            "business_status_code": meta["code"],
            "business_status": meta["status"],
            "business_status_label": meta["label"],
            "business_reason_summary": meta["label"],
            "business_dimension": meta["dimension"],
            "data_gap_subcode": None,
        }

    if raw_status == "non_compliant":
        meta = SEVEN_STATE_META["S02"]
        return {
            "business_status_code": meta["code"],
            "business_status": meta["status"],
            "business_status_label": meta["label"],
            "business_reason_summary": meta["label"],
            "business_dimension": meta["dimension"],
            "data_gap_subcode": None,
        }

    # 3. 暂未到评价时点 (S06)：触发事件已确认发生但观察窗尚未届满
    # 无论底层规范状态为 not_applicable 还是 data_gap，未到期均须统一投影为 S06，不得误投 S03（不适用）导致覆盖分母少计。
    if reason_code in _PENDING_WINDOW_REASON_CODES or failure_kind in _PENDING_WINDOW_REASON_CODES:
        meta = SEVEN_STATE_META["S06"]
        detail = _SPECIFIC_S06_REASON_BY_RULE.get(rule_id, "观察时限尚未届满")
        return {
            "business_status_code": meta["code"],
            "business_status": meta["status"],
            "business_status_label": meta["label"],
            "business_reason_summary": f"{meta['label']}·{detail}",
            "business_dimension": meta["dimension"],
            "data_gap_subcode": None,
        }

    if raw_status == "not_applicable":
        meta = SEVEN_STATE_META["S03"]
        return {
            "business_status_code": meta["code"],
            "business_status": meta["status"],
            "business_status_label": meta["label"],
            "business_reason_summary": meta["label"],
            "business_dimension": meta["dimension"],
            "data_gap_subcode": None,
        }

    # 4. 需人工复核 (S05)：材料齐全且存在明确临床冲突或需专业判断
    is_malignancy_uncertain = (
        rule_id == "LX0609-08-01-04"
        and verification_kind == "malignant_diagnosis_applicability_uncertain"
    )
    is_malignancy_conflict = rule_id == "LX0609-08-01-04" and (
        reason_code in {"association_failed", "applicability_conflict", "evidence_conflict", "manual_review_required"}
        or "conflict" in failure_kind
        or is_malignancy_uncertain
    )
    is_explicit_manual_review = (
        reason_code in _MANUAL_REVIEW_REASON_CODES
        or failure_kind in {"rescue_evidence_conflict", "diagnosis_conflict", "malignancy_diagnosis_conflict"}
        or is_malignancy_conflict
        or raw_status in {"uncertain", "evaluation_unknown", "ai_suggested_non_compliant", "ai_suggested_compliant"}
    )
    if is_explicit_manual_review:
        meta = SEVEN_STATE_META["S05"]
        if is_malignancy_uncertain and reason_code not in {"association_failed", "applicability_conflict", "evidence_conflict"}:
            detail = "恶性肿瘤诊断待排需临床复核"
        else:
            detail = _SPECIFIC_S05_REASON_BY_RULE.get(
                rule_id,
                "临床证据存在冲突" if "conflict" in reason_code or "conflict" in failure_kind else "需临床专业确认",
            )
        return {
            "business_status_code": meta["code"],
            "business_status": meta["status"],
            "business_status_label": meta["label"],
            "business_reason_summary": f"{meta['label']}·{detail}",
            "business_dimension": meta["dimension"],
            "data_gap_subcode": None,
        }

    # 5. 未执行（暂停规则占位等）
    if raw_status == "not_executed":
        if reason_code == "policy_definition_pending":
            return {
                "business_status_code": None,
                "business_status": "not_executed",
                "business_status_label": "未执行",
                "business_reason_summary": "未执行·规则口径待明确暂停",
                "business_dimension": "system_material",
                "data_gap_subcode": None,
            }
        meta = SEVEN_STATE_META["S04"]
        return {
            "business_status_code": meta["code"],
            "business_status": meta["status"],
            "business_status_label": meta["label"],
            "business_reason_summary": "数据不足·该项本次未完成执行",
            "business_dimension": meta["dimension"],
            "data_gap_subcode": "D08",
        }

    # 6. 数据不足 (S04) —— 默认输出具体缺项原因，严禁笼统“待核实”
    meta = SEVEN_STATE_META["S04"]
    subcode = _DATA_GAP_SUBCODE_BY_REASON.get(reason_code, "D08")
    if rule_id == "LX0609-10-01-01" and reason_code in {"source_empty", "source_readiness_unproven"}:
        subcode = "D01" if reason_code == "source_empty" else "D08"
    elif rule_id == "LX0609-02-01-02" and reason_code in {"positive_assertion_not_explicit", "required_field_missing"}:
        subcode = "D04"
    elif rule_id in {"LX0609-03-01-01", "LX0609-03-01-03", "LX0609-03-01-04", "LX0609-03-01-05"} and reason_code in {"source_empty", "source_unavailable"}:
        subcode = "D03"
    detail = _specific_s04_reason(rule_id, reason_code, item, subcode)
    return {
        "business_status_code": meta["code"],
        "business_status": meta["status"],
        "business_status_label": meta["label"],
        "business_reason_summary": f"{meta['label']}·{detail}",
        "business_dimension": meta["dimension"],
        "data_gap_subcode": subcode,
    }


def ensure_seven_state_fields(item: Mapping[str, Any]) -> dict[str, Any]:
    """优先复用与当前权威投影完全一致的已持久化七状态字段；历史缺失、字段残缺或状态冲突时安全重建。"""

    authoritative = project_seven_state_status(item)
    if not isinstance(item, Mapping):
        return authoritative

    reason_code = _safe_str_field(item.get("reason_code")).lower()
    code_raw = item.get("business_status_code")
    status_raw = item.get("business_status")
    label_raw = item.get("business_status_label")
    summary_raw = item.get("business_reason_summary")
    dimension_raw = item.get("business_dimension")
    subcode_raw = item.get("data_gap_subcode")

    auth_code = authoritative.get("business_status_code")
    auth_status = str(authoritative.get("business_status") or "")
    auth_label = str(authoritative.get("business_status_label") or "")
    auth_dimension = str(authoritative.get("business_dimension") or "")
    auth_subcode = authoritative.get("data_gap_subcode")

    # 1. 暂停规则占位（not_executed + policy_definition_pending）
    if auth_code is None and auth_status == "not_executed":
        status_val = _safe_str_field(status_raw).lower()
        label = _safe_str_field(label_raw)
        summary = _safe_str_field(summary_raw)
        dimension = _safe_str_field(dimension_raw).lower()
        if (
            code_raw is None
            and subcode_raw is None
            and status_val == auth_status
            and label == auth_label
            and dimension == auth_dimension
            and _is_valid_persisted_seven_state_summary(summary, label=auth_label, code=None)
        ):
            return {
                "business_status_code": None,
                "business_status": status_val,
                "business_status_label": label,
                "business_reason_summary": summary,
                "business_dimension": dimension,
                "data_gap_subcode": None,
            }
        return authoritative

    # 2. 标准七态（S01–S07）：强校验原始状态/原因码权威投影与持久化字段完全一致，严禁跨态复用或误显合规
    code = _safe_str_field(code_raw).upper() if isinstance(code_raw, str) else ""
    status_val = _safe_str_field(status_raw).lower()
    label = _safe_str_field(label_raw)
    summary = _safe_str_field(summary_raw)
    dimension = _safe_str_field(dimension_raw).lower()

    if (
        code != auth_code
        or status_val != auth_status
        or label != auth_label
        or dimension != auth_dimension
        or not _is_valid_persisted_seven_state_summary(summary, label=auth_label, code=auth_code)
    ):
        return authoritative

    if auth_code == "S04":
        subcode = _safe_str_field(subcode_raw).upper() if isinstance(subcode_raw, str) else ""
        if subcode not in _DATA_GAP_SUBCODE_LABELS:
            return authoritative
        if reason_code and subcode != auth_subcode:
            return authoritative
        return {
            "business_status_code": code,
            "business_status": status_val,
            "business_status_label": label,
            "business_reason_summary": summary,
            "business_dimension": dimension,
            "data_gap_subcode": subcode,
        }

    if subcode_raw is not None:
        return authoritative

    return {
        "business_status_code": code,
        "business_status": status_val,
        "business_status_label": label,
        "business_reason_summary": summary,
        "business_dimension": dimension,
        "data_gap_subcode": None,
    }


def summarize_seven_state_counts(items: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """统一汇总七状态计数（S01–S07），供 API、统计报表与导出共用。"""

    counts: dict[str, int] = {code: 0 for code in SEVEN_STATE_ORDER}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        seven = ensure_seven_state_fields(item)
        code = seven.get("business_status_code")
        if code in counts:
            counts[code] += 1
    return counts

_SAFE_CODE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_CUSTOMER_MESSAGES = {
    CustomerFinalState.COMPLIANT: (
        "符合质控要求",
        "已根据受控证据完成判断。",
        "继续保持。",
    ),
    CustomerFinalState.NON_COMPLIANT: (
        "发现质控问题",
        "受控证据表明本次记录未满足质控要求。",
        "请按质控要求核对并完善相关记录。",
    ),
    CustomerFinalState.NOT_APPLICABLE: (
        "本次就诊不适用该质控点",
        "完整适用性证据未触发本质控点。",
        "无需处理。",
    ),
    CustomerFinalState.DATA_GAP: (
        "现有数据不足",
        "当前受控数据不足以形成确定结论。",
        "请补充或同步所需数据后重新评估。",
    ),
    CustomerFinalState.TECHNICAL_ERROR: (
        "质控执行未完成",
        "本次执行未形成临床结论。",
        "请在技术问题处理后重新评估。",
    ),
    CustomerFinalState.EVALUATION_UNKNOWN: (
        "暂无法形成确定结论",
        "现有受控证据存在冲突或语义不确定性。",
        "建议补充证据后复核。",
    ),
}
_DATA_GAP_MESSAGES = {
    "source_readiness_unproven": (
        "相关资料是否完整尚待确认",
        "目前无法确认本项判断所需资料是否已经全部读取。",
        "请确认相关资料完整后重新评估。",
    ),
    "linkage_unresolved": (
        "暂未找到可相互核对的对应记录",
        "现有资料中尚未找到能够明确对应的前后记录。",
        "请核对相关记录及时间是否完整后重新评估。",
    ),
    "applicability_source_gap": (
        "暂无法确认本质控点是否适用",
        "现有资料不足以确认本次诊疗是否属于本质控点的检查范围。",
        "请核对相关诊疗记录后重新评估。",
    ),
}

# Finalizer 使用本函数补全 data_gap 的客户可见文案；结构化缺口字段和冲突
# 校验仍由 Finalizer 持有。这里不读取材料，也不解释业务状态。
_FINALIZER_DATA_GAP_CUSTOMER_MESSAGES = {
    "required_field_missing": "已读取到相关资料，但缺少完成判定所需的关键字段，暂时无法完成本项质控。",
    "source_unavailable": "本项质控所需的数据源尚未接入或本次未读取到，暂时无法完成判定。",
    "source_empty": "本次未读取到完成本项质控所需的相关资料，暂时无法完成判定。",
    "source_truncated": "相关资料数量超过本次读取范围，当前资料不完整，暂时无法完成本项质控。",
    "source_readiness_unproven": "本项质控所需资料的同步状态尚未确认，暂时无法判断资料是否完整。",
    "association_failed": "已读取到相关资料，但暂时无法准确关联对应事件与文书，无法完成本项质控。",
    "linkage_unresolved": "现有资料不足以确认事件与文书的对应关系，暂时无法完成本项质控。",
    "authoritative_time_missing": "缺少用于计算质控时限的权威时间，暂时无法完成本项质控。",
    "target_report_missing": "已读取到目标检查检验医嘱，但未读取到对应的正式报告，暂时无法核对24小时要求。",
    "authoritative_report_time_missing": "已读取到目标检查检验事件，但缺少权威报告时间，暂时无法核对24小时要求。",
    "authoritative_time_conflict": "报告时间与本次住院的评价截止时间存在冲突，暂时无法完成本项质控。",
    "evaluation_window_not_mature": "截至本次评价日期尚未满规则要求的观察时限，本次暂不判定缺陷。",
    "applicability_source_gap": "缺少判断本质控点是否适用的关键资料，暂时无法继续判定。",
}
_ANTIMICROBIAL_GAP_MESSAGES = {
    ("LX0609-05-01-04", "authoritative_time_missing"): (
        "无法确认病原学标本采样时间",
        "已见病原学检验资料，尚未取得可与该检验对应的准确采样时间。申请时间不能代替采样时间。",
        "请核对病原学标本采样时间及对应的检验编号。",
    ),
    ("LX0609-05-01-04", "required_field_missing"): (
        "无法确认重点抗菌药物首次用药起点",
        "至少一条重点抗菌药物医嘱未能确定计划开始时间或可替代的开立时间。",
        "请核对重点抗菌药物医嘱的计划开始时间及开立时间。",
    ),
    ("LX0609-05-01-04", "authoritative_time_conflict"): (
        "病原学检验申请在用药前，采样在用药后",
        "申请与采样分处首次用药起点两侧，现有资料不足以判定用药前送检。",
        "请核对病原学检验的实际送检时间。",
    ),
    ("LX0609-05-01-04", "candidate_scope_incomplete"): (
        "仅见用药后的病原学采样",
        "现有记录无法排除用药前另有病原学采样。",
        "请核对首次用药前的病原学采样记录。",
    ),
    ("LX0609-05-01-06", "candidate_scope_incomplete"): (
        "特殊级抗菌药物专家意见候选超出本次核对范围",
        "待核对的用药事件或候选文书数量超过单次核对上限，不能据此认定未获专家支持。",
        "请核对相应用药的会诊、上级查房记录，缩小核对范围后重试。",
    ),
    ("LX0609-05-01-06", "positive_assertion_not_explicit"): (
        "暂无法确认特殊级抗菌药物是否按时获得专家支持",
        "已见用药24小时后的专家意见，无法据此排除该药启用前或启用后24小时内另有专家意见。",
        "请核对相应用药的会诊、上级查房记录及时间。",
    ),
}
_FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES = {
    **{key: copy[1] for key, copy in _ANTIMICROBIAL_GAP_MESSAGES.items()},
    ("LX0609-04-01-02", "positive_assertion_not_explicit"): "现有同台手术及相关文书材料不足以确认本次手术是否以紧急抢救生命为目的，暂时无法完成术前讨论核对。",
    ("LX0609-04-01-02", "semantic_extraction_unresolved"): "现有同台手术、抢救及病程等材料不足以确认本次手术是否以紧急抢救生命为目的，或存在实施记录冲突，暂时无法完成判定。",
    ("LX0609-04-01-02", "candidate_scope_incomplete"): "同台手术及相关病程材料超出本次受控核实范围，暂时无法确认是否以紧急抢救生命为目的。",
    ("LX0609-04-01-02", "source_readiness_unproven"): "同台手术或关联临床文书正文不完整，暂时无法确认本次手术是否以紧急抢救生命为目的。",
    ("LX0609-07-02-02", "semantic_extraction_unresolved"): "现有输血记录的实际成分尚无法可靠确认，暂时无法完成记录完整性核对。",
    ("LX0609-06-03-04", "semantic_extraction_unresolved"): "现有培养报告尚无法明确是否为阳性菌结果，暂时无法完成阳性结果分析核对。",
    ("LX0609-04-05-02", "semantic_extraction_unresolved"): "现有上级医师查房正文尚未形成可靠抽取结果，暂时无法确认病程内容是否完整。",
    ("LX0609-04-05-02", "candidate_scope_incomplete"): "现有上级医师查房正文超出本次受控抽取范围，暂时无法完成病程内容核对。",
    ("LX0609-08-01-02", "semantic_extraction_unresolved"): "已读取出院医嘱，但部分带药的剂量、途径或用药时间仍无法可靠确认，暂时无法判定带药信息是否完整，请复核原文。",
    ("LX0609-08-01-04", "semantic_extraction_unresolved"): "已读取出院记录，现有内容不足以确认出院后的肿瘤治疗或随访安排。",
    ("LX0609-08-02-01", "semantic_extraction_unresolved"): "现有出院前病程正文尚未形成可靠抽取结果，暂时无法确认病程内容是否完整。",
    ("LX0609-08-02-02", "positive_assertion_not_explicit"): "本次已读出院前病程中未确认上级医师明确同意出院的意见，请核对相关记录。",
    ("LX0609-08-02-02", "semantic_extraction_unresolved"): "出院前病程中疑似有上级医师同意出院的意见，但医师身份或原文未能可靠确认，暂时无法判定。",
    ("LX0609-08-02-01", "candidate_scope_incomplete"): "现有出院前病程正文超出本次受控抽取范围，暂时无法完成病程内容核对。",
    ("LX0609-07-01-03", "semantic_extraction_unresolved"): '现有输血记录正文尚未形成可靠的实施事实抽取结果，暂时无法核对输血前九项。',
    ("LX0609-04-01-03", "semantic_extraction_unresolved"): "手术文书中出现急诊或紧急抢救字样，但尚未能可靠确认本次手术是否属于急诊抢救手术，暂时无法判定是否须术前多学科讨论。",
    ("LX0609-07-03-01", "semantic_extraction_unresolved"): "现有输血后病程尚未形成可靠的效果评价抽取结果，暂时无法确认输血后24小时内是否评价了输血效果。",
    ("LX0609-07-03-01", "candidate_scope_incomplete"): "输血后病程超出本次受控抽取范围，暂时无法完成输血效果评价核对。",
    ("LX0609-07-01-03", "positive_assertion_not_explicit"): '现有输血记录未能可靠确认实际实施事件，暂时无法核对输血前九项。',
    ("LX0609-07-01-03", "source_readiness_unproven"): '已定位输血记录，但现有材料缺少可读取的正文，暂时无法确认是否实施输血。',
    ("LX0609-04-01-01", "source_readiness_unproven"): '已发现手术医嘱，但计划时间已过或无法确认，且未找到已实施手术的记录，暂时无法确认本次手术是否已实施，暂不判定术前小结缺失。',
    ("LX0609-07-01-03", "candidate_scope_incomplete"): '现有输血正文超出本次受控抽取范围，暂时无法完成实施事实核对。',
    ("LX0609-03-01-04", "semantic_extraction_unresolved"): "会诊建议或其中的措施尚未形成可靠的核对结果，暂时无法确认会诊建议是否均已执行。",
    ("LX0609-03-01-01", "semantic_extraction_unresolved"): "已执行会诊医嘱与请会诊执行记录的对应关系尚未形成可靠核对结果，暂时无法完成本项核对。",
    ("LX0609-03-01-01", "linkage_unresolved"): "存在已执行会诊医嘱，但其与请会诊执行记录的对应关系未能可靠确认，暂不判定缺失。",
    ("LX0609-03-01-01", "required_field_missing"): "存在会诊医嘱但缺少可靠的执行状态或执行时间，暂时无法确认是否已执行。",
    ("LX0609-03-01-01", "evaluation_window_not_mature"): "会诊医嘱执行后尚未到达记录完成时点，暂未到评价时点，本次暂不判定请会诊执行记录缺失。",
    ("LX0609-03-01-01", "source_readiness_unproven"): "会诊医嘱或请会诊执行记录数据源覆盖状态未确认，暂时无法可靠判定是否存在缺失。",
    ("LX0609-03-01-02", "semantic_extraction_unresolved"): "会诊意见原文是否明确、包含哪些建议尚未形成可靠的抽取结果，暂时无法完成本项核对。",
    ("LX0609-03-01-03", "semantic_extraction_unresolved"): "会诊意见原文是否明确、包含哪些建议尚未形成可靠的抽取结果，暂时无法完成本项核对。",
    ("LX0609-03-01-05", "semantic_extraction_unresolved"): "会诊意见原文是否明确、包含哪些建议尚未形成可靠的抽取结果，暂时无法完成本项核对。",
    ("LX0609-04-04-02", "semantic_extraction_unresolved"):
        "现有访视正文的必填内容尚未形成可靠抽取结果，暂时无法判定填写是否完整。",
    ("LX0609-09-01-02", "semantic_extraction_unresolved"):
        "现有抢救记录正文的六类内容尚未形成可验证的抽取结果，暂时无法确认是否完整。",
    (
        "LX0609-04-02-07",
        "source_unavailable",
    ): "当前机构会诊接口未提供会诊申请时间，无法核对会诊记录是否在申请发出后24小时内完成。",
    (
        "LX0609-02-01-05",
        "candidate_scope_incomplete",
    ): "本次病情变化候选超出单次自动核对的安全容量，暂未形成确定结论；现有资料无需补充，请重新执行本项质控，如仍出现请联系系统管理员。",
    (
        "LX0609-05-01-01",
        "required_field_missing",
    ): "已读取手术及用药资料，但尚缺切口等级、手术时间或抗菌药物医嘱停止时间中的至少一项，或超时后的感染证据暂无法确认；医嘱更新时间不能替代停止时间。",
    (
        "LX0609-04-02-05",
        "association_failed",
    ): "已读取手术主表和手术记录，但尚未取得可与每次手术对应的主刀医师签名，暂时无法完成签名资格核对。",
    (
        "LX0609-07-04-01",
        "transfusion_comparison_fields_unavailable",
    ): "已确认存在术中输血，但三份文书的比对资料不完整，暂时无法完成一致性核对。",
    (
        "LX0609-06-02-01",
        "evaluation_window_not_mature",
    ): "病理检查报告尚未到期，暂未到评价时点，本次暂不判定病理报告缺失。",
}
_DEFAULT_FINALIZER_DATA_GAP_CUSTOMER_MESSAGE = (
    "现有资料不足，暂时无法完成本项质控；请补充或同步相关资料后重新评估。"
)


def data_gap_customer_message(
    *, rule_id: str, reason_code: str, missing_sources: list[str]
) -> str:
    """返回 Finalizer data_gap 默认客户文案，不读取材料或改写判定。"""

    normalized_rule_id = str(rule_id or "").strip().upper()
    normalized_reason_code = str(reason_code or "").strip().lower()
    if (
        normalized_rule_id == "LX0609-07-04-01"
        and normalized_reason_code == "transfusion_comparison_fields_unavailable"
        and missing_sources
    ):
        return (
            f"已确认存在术中输血，但缺少{'、'.join(missing_sources)}，"
            "暂时无法完成手术记录、麻醉记录单和术后首次病程记录的一致性核对。"
        )
    return _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES.get(
        (normalized_rule_id, normalized_reason_code),
        _FINALIZER_DATA_GAP_CUSTOMER_MESSAGES.get(
            normalized_reason_code,
            _DEFAULT_FINALIZER_DATA_GAP_CUSTOMER_MESSAGE,
        ),
    )


# LX0609-03-01-04 的会诊意见只能从会诊执行记录正文语义提取，客户结果必须写明这一来源，
# 不能让读者误以为存在结构化会诊意见字段。
_CONSULTATION_023_BODY_EXTRACTION_NOTE = "会诊意见按会诊执行记录正文语义提取"

_RULE_MISSING_ITEM_LABELS = {
    "LX0609-06-03-05": ("同报告完整血常规结果、报告时刻或可核验门诊转抄",),
    "LX0609-06-03-06": ("同报告完整尿常规结果、报告时刻或可核验门诊转抄",),
    "LX0609-10-04-01": ("真实入院时刻、冻结评价终点及阶段小结/交接班/转科记录",),
    "LX0609-01-01-01": ("入院时间或入院记录时间",),
    "LX0609-01-02-01": ("入院时间、首次病程记录时间或有效正文",),
    "LX0609-09-01-01": ("抢救结束时间或抢救记录时间",),
    "LX0609-02-01-01": ("入院时间或主治医师首次查房时间",),
    "LX0609-02-01-02": ("入院时间、副主任医师及以上首次查房时间或查房医师职称",),
    "LX0609-02-01-03": ("病情稳定期间查房记录时间",),
    "LX0609-02-01-04": ("病重医嘱时间、核对截止日期或查房记录时间",),
    "LX0609-02-01-05": ("病危医嘱时间、核对截止日期或每日病程记录",),
    "LX0609-06-01-02": (
        "CT/MRI医嘱、对应检查主记录与报告，或检查前病程中的检查原因",
    ),
    "LX0609-12-01-01": ("入院记录现病史或首次病程记录病例特点",),
    "LX0609-12-01-02": ("至少两份可比较的病程记录、文书时间或有效正文",),
    "LX0609-01-01-02": ("主诉或入院第一诊断",),
    "LX0609-03-01-01": ("会诊意见、后续执行记录或两者的关联标识",),
    "LX0609-03-01-02": ("会诊申请中的具体临床问题、会诊理由或明确目的",),
    "LX0609-03-01-03": ("会诊记录中的明确诊疗意见",),
    "LX0609-03-01-04": (
        f"{_CONSULTATION_023_BODY_EXTRACTION_NOTE}、会诊记录前3天至当天的住院医嘱或二者关联",
    ),
    "LX0609-03-01-05": ("会诊执行记录正文中引用的会诊意见或本科室逐条处置记载",),
    "LX0609-04-02-01": ("手术结束时间、手术记录时间或单台手术关联信息",),
    "LX0609-04-01-01": ("术前小结与具体手术的单台关联信息",),
    "LX0609-04-02-02": ("已实施手术与手术记录的关联信息",),
    "LX0609-04-03-01": ("已实施手术与手术安全核查表的单台手术关联信息",),
    "LX0609-04-04-01": ("实施麻醉事实、麻醉术前访视记录或麻醉术后访视记录",),
    "LX0609-04-04-02": ("麻醉术前、术后访视记录的必填内容",),
    "LX0609-04-04-03": ("非局部麻醉事实或麻醉记录单",),
    "LX0609-04-01-03": ("手术编码、有效手术等级或多学科讨论参加信息",),
    "LX0609-11-03-01": ("输血事实与同次住院输血知情同意书的关联信息",),
    "LX0609-11-03-02": ("输血知情同意书告知内容、签名或签署时间",),
    "LX0609-07-01-01": ("输血前常规检查结果、报告时间或输血开始时间",),
    "LX0609-07-01-02": ("输血前评估的指征、检验指标、输血风险、既往输血情况或患者当前情况",),
    "LX0609-07-02-01": ("输血事实与对应输血病程记录",),
    "LX0609-07-02-02": ("输血病程的原因、起止时间、成分、剂量、过程观察或反应处理",),
    "LX0609-07-03-01": ("输血结束时间、输血后评价时间或评价内容",),
    "LX0609-07-04-01": ("手术记录、麻醉记录和术后首次病程中的输血成分与剂量",),
    "LX0609-03-02-01": ("入院时间、入院满7天后的诊断状态或疑难病例讨论记录",),
    "LX0609-09-02-01": ("死亡时间、死亡病历讨论记录时间",),
    "LX0609-06-04-01": ("PL/PH危急值标志、报告时间或处置记录时间",),
    "LX0609-06-04-02": ("PL/PH危急值标志、报告时间或危急值处置记录",),
    "LX0609-05-01-02": ("每条抗菌药物医嘱与使用/调整动作、理由及关联时间",),
    "LX0609-05-01-03": ("每条抗菌药物的计划开始/启用时间及48～72小时效果评价关联",),
    "LX0609-05-01-04": ("重点抗菌药物用药起点与病原学标本采样时间的对应关系",),
    "LX0609-05-01-05": ("经验用药事实、用药理由或无样可采原因",),
    "LX0609-05-01-06": ("特殊级抗菌药物计划开始/启用时间与专家支持记录的关联",),
    "LX0609-04-02-06": ("住院结局、死亡时间或死亡记录",),
    "LX0609-08-01-01": ("权威出院时间与出院记录完成时间",),
    "LX0609-08-01-02": ("出院带药的药名、剂量、途径或用药时间",),
    "LX0609-08-01-03": ("权威出院诊断或出院记录诊断及顺序",),
    "LX0609-04-05-01": ("手术时间、术后三日病程日期或术者身份",),
    "LX0609-04-05-02": ("手术时间、上级医师身份或术后三日查房时间",),
    "LX0609-04-05-03": ("已实施手术与术后首次病程的关联信息",),
    "LX0609-08-02-01": ("出院日期或出院前一天、当天病程记录",),
    "LX0609-08-02-02": ("出院日期、出院前病程、上级医师意见或自动出院书签署记录",),
    "LX0609-04-02-07": ("每次会诊申请与会诊记录的一对一关联及权威时间",),
    "LX0609-07-01-03": ("输血前九项检查结果、报告时间或输血开始时间",),
    "LX0609-10-01-01": ("经治医师变更时间、交班记录或接班记录时间",),
    "LX0609-10-02-01": ("转科医嘱时间、转入记录或转出记录时间",),
    "LX0609-10-02-02": ("转科医嘱、转入记录或转出记录",),
    "LX0609-12-02-01": ("诊断修正时间、修改理由或诊断依据",),
    "LX0609-10-03-01": ("非药医嘱、操作时间或病程/手术记录",),
    "LX0609-04-02-08": ("死亡记录中的具体死亡时间",),
    "LX0609-04-02-09": ("有效死亡记录、实际死亡时刻及文书记录/提交时间",),
    "LX0609-01-02-02": ("首次病程记录、第一诊断或鉴别诊断",),
    "LX0609-04-01-04": ("术前小结正文",),
    "LX0609-04-01-05": ("术前讨论结构字段与正文/可核验内容",),
}
# 08-01-05 结构化事件来源的客户可读名称（与 discharge_course_content.EVENT_SOURCES 一致）。
_DISCHARGE_EVENT_LABELS = {
    "surgery_record": "实际手术",
    "pathology_exam_report": "病理结果",
    "mr_bloodtrans": "输血",
    "bloodtrans_record": "输血",
    "rescue_record": "抢救",
    "transfer_out_record": "转科",
    "transfer_in_record": "转科",
    "crisis_value_record": "危急值",
}
_RULE_DATA_GAP_MESSAGES = {
    "LX0609-06-03-05": ("暂无法核对住院血常规结果", "入院/评价时钟、报告关联、完整项目结果或转抄证据不足。", "请核实同报告完整项目及实际结果，资料不足不等于医生漏查。"),
    "LX0609-06-03-06": ("暂无法核对住院尿常规结果", "入院/评价时钟、报告关联、完整项目结果或转抄证据不足。", "请核实同报告十项结果及实际报告时刻。"),
    "LX0609-10-04-01": (
        "暂无法核对阶段小结30天周期",
        "入院或评价时钟、阶段小结或可替代记录的时间、正文或来源完整性不足。",
        "请核实本次住院的阶段小结、交接班及转科资料，资料不足不等于医生漏写。",
    ),
    "LX0609-08-01-05": (
        "暂无法完成出院诊疗经过与主要住院事件的内容核对",
        "出院记录、关联诊断或住院过程材料尚不足以形成可靠的内容核对事实。",
        "请先确认相关材料完整，并复核无法确定的内容对应关系；不要据此补写未经确认的诊疗事项。",
    ),
    "LX0609-06-01-01": (
        "暂无法完整核对CT/MRI医嘱与病程的一致性",
        "本次材料不足以核对检查执行、医嘱关联或对应病程，不能据此判定医生漏记。",
        "请核对检查医嘱、报告与相应病程的对应关系。",
    ),
    "LX0609-06-01-03": (
        "暂无法确认 CT/MRI 检查报告是否齐全",
        "当前存在检查主记录、报告业务键、报告正文可读性或同步完整性缺口；这不等同于临床漏报告。",
        "请核对源系统 CT/MRI 报告、业务键及同步链路，资料完整后重新质控。",
    ),
    "LX0609-06-03-02": (
        "暂无法确认微生物培养检查报告是否齐全",
        "当前存在培养主记录、报告业务键、报告正文可读性或同步完整性缺口；这不等同于临床漏报告。",
        "请核对源系统培养报告、业务键及同步链路，资料完整后重新质控。",
    ),
    "LX0609-06-02-01": (
        "暂无法确认病理检查报告是否齐全",
        "本次材料不足以核对病理检查和报告的对应关系，不能据此认定漏报。",
        "请核对病理检查号、报告及对应检查记录。",
    ),
    "LX0609-09-01-02": (
        "暂无法确认抢救记录内容是否完整",
        "当前抢救记录正文范围、原子事实抽取或来源同步未形成可验证的完整结论。",
        "请核对原始抢救记录及同步范围，资料完整后重新质控；不得按当前结果倒推补写内容。",
    ),
    "LX0609-06-01-02": (
        "暂无法逐条关联 CT/MRI 医嘱、检查结果与检查前病程",
        "当前缺少可唯一关联的 CT/MRI 医嘱、检查主记录与报告，或检查前病程中的检查原因。",
        "请核对 CT/MRI 医嘱、检查主记录、报告及检查前病程是否完整，并补齐关联信息后重新评估。",
    ),
    "LX0609-12-01-01": (
        "暂无法比较入院记录现病史与首次病程记录病例特点",
        "当前缺少可结构化读取的入院记录现病史或首次病程记录病例特点。",
        "请确认两段结构化内容已完整同步后重新评估。",
    ),
    "LX0609-12-01-02": (
        "暂无法完成病程记录相似度比较",
        "当前缺少至少两份可比较的病程记录、有效文书时间或实质正文。",
        "请确认至少两份病程记录及其文书时间、实质正文已完整同步后重新评估。",
    ),
    "LX0609-03-01-04": (
        f"暂无法核对会诊建议是否已开立住院医嘱（{_CONSULTATION_023_BODY_EXTRACTION_NOTE}）",
        f"{_CONSULTATION_023_BODY_EXTRACTION_NOTE}；当前缺少可唯一关联的会诊意见、"
        "会诊记录前3天至当天的住院医嘱，或两者之间的关联信息。",
        "请确认会诊意见和住院医嘱已完整同步并可相互关联后重新评估。",
    ),
    "LX0609-03-01-05": (
        "暂无法逐条核对会诊意见的处置记录",
        "当前会诊执行记录正文中引用的会诊意见无法可靠识别，或本科室逐条处置记载无法与建议对应；这不等同于记录不具体。",
        "请确认会诊执行记录正文已完整同步后重新评估。",
    ),
    "LX0609-06-01-04": (
        "暂无法核对 CT/MRI 报告后 24 小时内是否记录病程",
        "当前缺少可关联的检查报告时间、报告类型或报告后病程记录。",
        "请确认 CT/MRI 报告及对应病程记录已完整同步后重新评估。",
    ),
    "LX0609-06-01-05": (
        "暂无法核对 CT/MRI 阳性结果是否及时分析",
        "当前缺少可确认的阳性结果、报告时间或报告后 24 小时内的分析记录。",
        "请确认检查结果和对应分析病程已完整同步后重新评估。",
    ),
    "LX0609-06-02-03": (
        "暂无法核对病理结果是否记入手术记录或病程",
        "现有材料不足以核对病理最终诊断、报告时间及对应记录。",
        "请核对病理报告及相关手术记录、病程记录。",
    ),
    "LX0609-06-03-03": (
        "暂无法核对细菌培养结果是否在 24 小时内记入病程",
        "当前缺少可关联的细菌培养报告、报告时间或报告后病程记录。",
        "请确认培养报告和对应病程记录已完整同步后重新评估。",
    ),
    "LX0609-06-03-04": (
        "暂无法核对阳性菌结果是否在 24 小时内完成分析",
        "当前缺少阳性菌结果、报告时间或对应的分析病程记录。",
        "请确认培养结果和分析病程已完整同步后重新评估。",
    ),
    "LX0609-06-02-02": (
        "暂无法核对病理取材记录",
        "现有材料不足以核对病理申请或报告来源与取材文书的对应关系。",
        "请核对病理资料及相关手术记录、日常病程记录。",
    ),
    "LX0609-03-01-01": (
        "暂无法核对会诊意见是否具有对应执行记录",
        "当前缺少可关联的会诊意见、后续病程执行记录，或两者的时间和关联标识。",
        "请确认会诊记录及后续执行病程已完整同步后重新评估。",
    ),
    "LX0609-03-01-02": (
        "暂无法核对会诊申请目的是否明确",
        "当前缺少可读取的会诊申请正文，或无法识别具体临床问题、会诊理由和明确目的。",
        "请确认会诊申请单正文已完整同步后重新评估。",
    ),
    "LX0609-03-01-03": (
        "暂无法核对会诊意见是否明确",
        "当前缺少可读取的会诊意见正文，或无法识别针对当前病情的明确诊疗意见。",
        "请确认会诊记录单正文已完整同步后重新评估。",
    ),
    "LX0609-04-02-03": (
        "暂无法核对目标恶性肿瘤手术的淋巴结处理记录",
        "当前缺少可确认恶性肿瘤性质的诊断资料、手术编码、胃癌手术根治性、结肠癌分期、病理报告或完整正式手术记录。",
        "请确认诊断、病理和本次正式手术记录已完整同步后重新评估。",
    ),
    "LX0609-05-02-01": (
        "暂无法核对化疗记录与医嘱是否一致",
        "当前缺少明确的化疗医嘱分类、药名、剂量、用法、时间，或对应化疗病程记录。",
        "请确认化疗医嘱结构化字段和治疗病程已完整同步后重新评估。",
    ),
    "LX0609-08-01-04": (
        "暂无法核对恶性肿瘤出院治疗计划",
        "当前缺少恶性肿瘤诊断依据或可核对的出院记录。",
        "请确认诊断和出院记录已完整同步后重新评估。",
    ),
    "LX0609-04-02-04": (
        "暂无法核对手术记录中的植入物信息",
        "当前手术记录缺少可核对的植入物名称、种类、规格型号、材质或数量字段，或正文内容不完整。",
        "请确认完整手术记录及植入物明细已同步后重新评估。",
    ),
    "LX0609-05-01-01": (
        "暂无法核对预防性抗菌药物使用时长",
        "当前缺少手术切口等级、手术时间或抗菌药物医嘱停止时间，或超时后的感染证据暂无法确认。",
        "请确认切口等级、手术时间及抗菌药物医嘱停止时间已完整同步后重新评估。",
    ),
    "LX0609-04-02-05": (
        "暂无法核对手术记录是否由术者签名",
        "当前缺少可相互核对的手术者和签名医师字段。",
        "请确认手术者及签名医师信息已完整同步后重新评估。",
    ),
    "LX0609-11-01-01": (
        "暂无法确认手术知情同意书是否存在",
        "已确认实施手术，但当前未读取到可核对的手术知情同意书。",
        "请确认手术知情同意书已归档并同步后重新评估。",
    ),
    "LX0609-11-02-01": (
        "暂无法确认麻醉知情同意书是否存在",
        "已确认实施麻醉，但当前未读取到可核对的麻醉知情同意书。",
        "请确认麻醉知情同意书已归档并同步后重新评估。",
    ),
    "LX0609-11-02-02": (
        "暂无法核对麻醉知情同意书填写是否完整",
        "当前缺少患者或医师签名，以及精确到分钟的签署时间。",
        "请确认麻醉知情同意书签名和签署时间已完整同步后重新评估。",
    ),
    "LX0609-04-01-02": (
        "暂无法完整核对术前讨论及术者参加情况",
        "当前缺少急诊抢救手术标志、术前讨论记录或术者参加信息中的至少一项。",
        "请确认手术属性、术前讨论和参加人员信息已完整同步后重新评估。",
    ),
    "LX0609-11-03-01": (
        "本次未读取到输血知情同意书",
        "已读取到输血相关记录，但没有可核对的输血知情同意书。",
        "请确认输血知情同意书已归档并同步后重新评估。",
    ),
    "LX0609-11-03-02": (
        "暂无法完整核对输血知情同意书",
        "当前缺少可核对的告知内容、患者或代理人签名、医师签名，或精确到分钟的签署时间。",
        "请确认输血知情同意书全部必填内容已同步后重新评估。",
    ),
    "LX0609-07-01-01": (
        "暂无法完整核对输血前常规检查",
        "当前缺少ABO血型、Rh血型、不规则抗体筛查、乙肝五项、丙肝、艾滋或梅毒的检查结果、报告时间，或输血开始时间。",
        "请补充缺失的输血前检查结果及权威时间后重新评估。",
    ),
    "LX0609-07-01-02": (
        "暂无法完整核对输血前评估",
        "当前缺少输血指征、检验指标、患者情况、拟输成分、预期效果或医师签名中的至少一项。",
        "请确认输血前评估字段已完整同步后重新评估。",
    ),
    "LX0609-07-02-01": (
        "暂无法确认输血病程记录是否对应本次输血",
        "当前缺少输血事件与输血病程记录之间的时间或关联信息。",
        "请确认输血事件和对应病程记录已完整同步后重新评估。",
    ),
    "LX0609-07-02-02": (
        "暂无法完整核对输血病程记录",
        "当前缺少输血原因、起止时间、成分、剂量、过程观察、不良反应处理或效果中的至少一项。",
        "请确认输血病程主要字段已完整同步后重新评估。",
    ),
    "LX0609-07-03-01": (
        "暂无法核对输血后24小时评价",
        "当前缺少输血结束时间、评价时间，或可确认疗效及不良反应的评价内容。",
        "请确认输血结束时间和输血后评价记录已完整同步后重新评估。",
    ),
    "LX0609-07-04-01": (
        "已确认存在术中输血，但暂无法完成三份文书的一致性核对",
        "当前尚缺手术记录、麻醉记录和术后首次病程中可相互比较的输血成分、剂量或时间信息。",
        "请确认三份文书的输血明细均已完整同步后重新评估。",
    ),
    "LX0609-09-02-01": (
        "暂无法确认是否需要核对死亡病历讨论",
        "当前缺少可确认患者死亡状态及死亡时间的权威资料。",
        "请确认死亡状态、死亡时间及死亡讨论记录已完整同步后重新评估。",
    ),
    "LX0609-04-02-06": (
        "暂无法确认本次就诊是否属于死亡病例",
        "当前缺少可确认患者死亡状态及死亡时间的权威资料。",
        "请确认住院结局和死亡相关资料已完整同步后重新评估。",
    ),
    "LX0609-04-02-09": (
        "暂无法核对死亡记录24小时完成时限",
        "有效死亡记录、死亡时刻或权威完成时间不完整，或来源存在冲突。",
        "请核实有效终末文书及权威时间；死亡记录缺失由存在性规则单独处理。",
    ),
    "LX0609-08-01-02": (
        "暂无法核对出院带药信息是否完整",
        "当前缺少药品名称、剂量、给药途径或用药时间中的至少一项。",
        "请确认出院带药明细已完整同步后重新评估。",
    ),
    "LX0609-04-02-07": (
        "暂无法核对会诊记录是否在 24 小时内完成",
        "当前缺少会诊申请时间或会诊记录完成时间。",
        "请确认会诊申请及会诊记录时间已完整同步后重新评估。",
    ),
    "LX0609-10-01-01": (
        "暂无法核对交接班记录",
        "当前未读取到经治医师变更事件或对应的交班、接班记录及完成时间。",
        "请确认医师变更和交接班资料已完整同步后重新评估。",
    ),
    "LX0609-10-02-01": (
        "暂无法核对转入、转出记录是否在 24 小时内完成",
        "当前读取到的转科医嘱或转入、转出记录不完整。",
        "请确认转科医嘱和转科记录已完整同步后重新评估。",
    ),
    "LX0609-10-02-02": (
        "暂无法核对转科医嘱是否具备转入、转出记录",
        "当前读取到的转科医嘱或转入、转出记录不完整。",
        "请确认转科医嘱和转科记录已完整同步后重新评估。",
    ),
    "LX0609-03-02-01": (
        "暂无法核对入院7天后诊断不明确病例的讨论记录",
        "当前缺少入院时间、满7天后的诊断状态或疑难病例讨论记录。",
        "请确认入院登记、病程和疑难病例讨论记录已完整同步后重新评估。",
    ),
    "LX0609-06-04-01": (
        "暂无法核对危急值是否在6小时内处置",
        "当前缺少PL/PH危急值标志、报告时间或对应处置记录时间。",
        "请确认危急值检验结果及处置记录已完整同步后重新评估。",
    ),
    "LX0609-06-04-02": (
        "暂无法确认危急值报告后是否有处置记录",
        "当前缺少PL/PH危急值标志、报告时间或可关联的危急值处置记录。",
        "请确认危急值检验结果及处置记录已完整同步后重新评估。",
    ),
    "LX0609-05-01-02": (
        "暂无法核对抗菌药物使用或调整理由",
        "当前缺少抗菌药物医嘱、使用调整动作或对应病程理由。",
        "请确认抗菌药物医嘱和相关病程已完整同步后重新评估。",
    ),
    "LX0609-05-01-03": (
        "暂无法核对48～72小时抗菌药物效果评价",
        "当前缺少计划开始/启用时间、效果评价记录或评价时间。",
        "请确认抗菌药物计划开始/启用时间和效果评价病程已完整同步后重新评估。",
    ),
    "LX0609-05-01-04": (
        "暂无法核对重点抗菌药物使用前病原学送检",
        "本次材料不足以核对病原学标本采样与重点抗菌药物使用的先后顺序。",
        "请核对本次用药起点及病原学标本采样记录。",
    ),
    "LX0609-05-01-05": (
        "暂无法核对经验用药理由",
        "当前缺少经验用药事实、用药理由或无样可采原因。",
        "请确认抗菌药物医嘱及对应病程说明已完整同步后重新评估。",
    ),
    "LX0609-05-01-06": (
        "暂无法核对特殊级抗菌药物的专家支持记录",
        "当前缺少特殊级抗菌药物医嘱，或缺少可关联的专家查房、会诊记录。",
        "请确认特殊级抗菌药物医嘱和专家支持记录已完整同步后重新评估。",
    ),
    "LX0609-08-01-01": (
        "暂无法核对出院记录完成时限",
        "当前缺少出院时间或出院记录完成时间，无法计算24小时时限。",
        "请确认住院登记及出院记录的权威时间已完整同步后重新评估。",
    ),
    "LX0609-08-01-03": (
        "暂无法核对出院诊断内容及顺序",
        "当前缺少权威出院诊断或出院记录中的诊断及顺序。",
        "请确认诊断表和出院记录诊断已完整同步后重新评估。",
    ),
    "LX0609-04-05-01": (
        "暂无法核对术后三日连续病程及术者查房",
        "当前缺少手术时间、术后三日病程日期、术者身份或单台手术关联信息。",
        "请确认手术及术后病程资料已完整同步后重新评估。",
    ),
    "LX0609-04-05-02": (
        "暂无法核对术后三日内上级医师查房",
        "当前缺少手术时间、上级医师身份、查房时间或单台手术关联信息。",
        "请确认手术及上级医师查房资料已完整同步后重新评估。",
    ),
    "LX0609-04-05-03": (
        "暂无法核对术后首次病程记录",
        "当前缺少已实施手术与术后首次病程之间的单台手术关联信息。",
        "请确认手术和术后首次病程资料已完整同步后重新评估。",
    ),
    "LX0609-08-02-01": (
        "暂无法核对出院前病程记录",
        "当前缺少出院日期或出院前一天、当天的病程记录。",
        "请确认出院时间和病程资料已完整同步后重新评估。",
    ),
    "LX0609-08-02-02": (
        "暂无法核对上级医师同意出院意见",
        "当前缺少出院日期、出院前病程、上级医师意见或自动出院书签署记录。",
        "请确认出院时间及出院前病程资料已完整同步后重新评估。",
    ),
    "LX0609-07-01-03": (
        "暂无法完整核对输血前九项检查",
        "当前缺少输血前九项结果、报告时间或输血开始时间。",
        "请补充缺失的输血前检查结果及权威时间后重新评估。",
    ),
    "LX0609-12-02-01": (
        "暂无法核对诊断修正或补充记录",
        "当前缺少诊断修正时间、对应修改理由或诊断依据。",
        "请确认诊断变更及对应病程记录已完整同步后重新评估。",
    ),
    "LX0609-10-03-01": (
        "暂无法核对有创操作记录",
        "当前缺少可读取的非药医嘱、操作时间或病程/手术记录，或无法可靠判断是否已有操作记录。",
        "请确认医嘱、病程与手术记录已完整同步后重新评估。",
    ),
}

_RULE_DATA_GAP_REASON_MESSAGES = {
    **_ANTIMICROBIAL_GAP_MESSAGES,
    ("LX0609-07-02-02", "semantic_extraction_unresolved"): (
        "输血记录成分暂无法确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-07-02-02", "semantic_extraction_unresolved")],
        "请复核现有输血记录或重试质控；不要据此补写或改写记录。",
    ),
    ("LX0609-06-03-04", "semantic_extraction_unresolved"): (
        "培养报告阳性性质待确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-06-03-04", "semantic_extraction_unresolved")],
        "请复核现有培养报告或重试质控；不要据此补写或改写病程。",
    ),
    ("LX0609-03-01-01", "semantic_extraction_unresolved"): (
        "会诊意见暂无法可靠抽取",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-03-01-01", "semantic_extraction_unresolved")],
        "请复核会诊意见原文或重试质控；不要据此补写或改写记录。",
    ),
    ("LX0609-03-01-02", "semantic_extraction_unresolved"): (
        "会诊意见暂无法可靠抽取",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-03-01-02", "semantic_extraction_unresolved")],
        "请复核会诊意见原文或重试质控；不要据此补写或改写记录。",
    ),
    ("LX0609-03-01-03", "semantic_extraction_unresolved"): (
        "会诊意见暂无法可靠抽取",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-03-01-03", "semantic_extraction_unresolved")],
        "请复核会诊意见原文或重试质控；不要据此补写或改写记录。",
    ),
    ("LX0609-03-01-05", "semantic_extraction_unresolved"): (
        "会诊意见暂无法可靠抽取",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-03-01-05", "semantic_extraction_unresolved")],
        "请复核会诊意见原文或重试质控；不要据此补写或改写记录。",
    ),
    ("LX0609-03-01-04", "semantic_extraction_unresolved"): (
        "会诊建议执行暂无法确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-03-01-04", "semantic_extraction_unresolved")],
        "请复核会诊建议与后续医嘱、病程，或重试质控；不要据此补写或改写记录。",
    ),
    ("LX0609-09-01-02", "semantic_extraction_unresolved"): (
        "抢救记录内容抽取待确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-09-01-02", "semantic_extraction_unresolved")],
        "请复核原始抢救记录或重试质控；不要据此倒推补写内容。",
    ),
    ("LX0609-04-05-02", "semantic_extraction_unresolved"): (
        "上级医师查房正文暂无法确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-04-05-02", "semantic_extraction_unresolved")],
        "请复核现有病程正文或重试质控。",
    ),
    ("LX0609-04-05-02", "candidate_scope_incomplete"): (
        "上级医师查房正文超出本次可核范围",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-04-05-02", "candidate_scope_incomplete")],
        "请复核现有材料或联系质控系统支持。",
    ),
    ("LX0609-08-01-02", "semantic_extraction_unresolved"): (
        "出院带药信息暂无法确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-08-01-02", "semantic_extraction_unresolved")],
        "请复核出院医嘱中各药的剂量、给药途径和用药时间，或重试质控。",
    ),
    ("LX0609-08-01-04", "semantic_extraction_unresolved"): (
        "出院后的肿瘤治疗或随访安排暂无法确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-08-01-04", "semantic_extraction_unresolved")],
        "请核对本次出院医嘱和随访安排。",
    ),
    ("LX0609-08-02-01", "semantic_extraction_unresolved"): (
        "出院前病程正文暂无法确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-08-02-01", "semantic_extraction_unresolved")],
        "请复核现有病程正文或重试质控。",
    ),
    ("LX0609-08-02-01", "candidate_scope_incomplete"): (
        "出院前病程正文超出本次可核范围",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-08-02-01", "candidate_scope_incomplete")],
        "请复核现有材料或联系质控系统支持。",
    ),
    ("LX0609-07-01-01", "source_unavailable"): ('输血前检验结果未取得或不可读', '本次质控未取得可读的输血前常规检验结果，暂无法核对项目是否齐全。', '请核对检验结果及同步情况后重新评估。'),
    ("LX0609-07-01-03", "source_unavailable"): ('输血前检验结果未取得或不可读', '本次质控未取得可读的输血前九项检验结果，暂无法核对项目是否齐全。', '请核对检验结果及同步情况后重新评估。'),
    ("LX0609-04-01-03", "semantic_extraction_unresolved"): (
        "急诊手术判定暂无法确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-04-01-03", "semantic_extraction_unresolved")],
        "请复核手术记录及术前小结中的手术性质，或重试质控；不要据此补写或改写记录。",
    ),
    ("LX0609-07-03-01", "semantic_extraction_unresolved"): (
        "输血效果评价暂无法确认",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-07-03-01", "semantic_extraction_unresolved")],
        "请复核输血后病程或重试质控；不要据此补写或改写记录。",
    ),
    ("LX0609-07-03-01", "candidate_scope_incomplete"): (
        "输血后病程超出本次可核范围",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-07-03-01", "candidate_scope_incomplete")],
        "请复核现有材料或联系质控系统支持；不要据此补写或改写记录。",
    ),
    ("LX0609-07-01-03", "semantic_extraction_unresolved"): ('输血实施事实暂无法确认', '现有输血记录正文尚未形成可靠的实施事实抽取结果，暂时无法核对输血前九项。', '请复核现有输血正文或重试质控；不要据此补写或改写记录。'),
    ("LX0609-04-01-02", "positive_assertion_not_explicit"): (
        "手术实施目的资料不足",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-04-01-02", "positive_assertion_not_explicit")],
        "当前资料不足以完成判定，待相关临床实施记录同步完整后重新质控；不要据此补写或改写记录。",
    ),
    ("LX0609-04-01-02", "semantic_extraction_unresolved"): (
        "手术实施目的资料不足",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-04-01-02", "semantic_extraction_unresolved")],
        "当前资料不足以完成判定，待缺失或冲突的临床实施记录核清并同步完整后重新质控；不要据此补写或改写记录。",
    ),
    ("LX0609-04-01-02", "candidate_scope_incomplete"): (
        "手术实施目的材料超出可核范围",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-04-01-02", "candidate_scope_incomplete")],
        "当前资料超出本次受控核实范围，暂不判定临床缺陷或豁免；不要据此补写或改写记录。",
    ),
    ("LX0609-04-01-02", "source_readiness_unproven"): (
        "手术相关文书正文不完整",
        _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-04-01-02", "source_readiness_unproven")],
        "当前资料不完整，待源文书正文同步完整后重新质控；不要据此补写或改写记录。",
    ),
    ("LX0609-07-01-03", "positive_assertion_not_explicit"): ('输血实施事实暂无法确认', '现有输血记录未能可靠确认实际实施事件，暂时无法核对输血前九项。', '请复核现有记录及实际输血事件；不要据此补写输血或检验记录。'),
    ("LX0609-07-01-03", "source_readiness_unproven"): ('输血记录正文暂不可读取', '已定位输血记录，但现有材料缺少可读取的正文，暂时无法确认是否实施输血。', '请核对源记录正文及同步映射后重新质控；不要据此补写或改写记录。'),
    ("LX0609-04-01-01", "source_readiness_unproven"): ('手术实施情况暂无法确认', _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[("LX0609-04-01-01", "source_readiness_unproven")], '请核对手术是否实际实施及手术记录同步情况后重新质控；不要据此补写或改写记录。'),
    ("LX0609-07-01-03", "candidate_scope_incomplete"): ('输血实施资料超出本次可核范围', '现有输血正文超出本次受控抽取范围，暂时无法完成实施事实核对。', '请复核现有材料或联系质控系统支持；不要据此补写或改写记录。'),
    ("LX0609-04-04-02", "semantic_extraction_unresolved"): (
        "麻醉访视内容暂无法确认",
        "现有访视正文的必填内容尚未形成可靠抽取结果，暂时无法判定填写是否完整。",
        "请复核现有访视正文或重试质控；不要据此补写或改写记录。",
    ),
    ("LX0609-04-02-07", "authoritative_time_missing"): (
        "会诊资料缺少有效申请或完成时间",
        "已读取会诊资料，但缺少有效的申请或完成时间，无法核对24小时时限。",
        "请核对本次会诊记录的源系统时间字段及同步映射后重新质控；不应据此补写或倒签记录。",
    ),
    ("LX0609-04-02-07", "source_unavailable"): (
        "当前机构会诊申请时间数据源未接入",
        "会诊记录已读取，但当前机构接口未提供会诊申请时间，无法计算申请发出至会诊记录完成的24小时间隔。",
        "请由机构数据接口补充会诊申请时间后重新质控；无需要求临床人员补写或倒签现有会诊记录。",
    ),
    ("LX0609-09-01-01", "rescue_record_missing_after_trigger"): (
        "已发现有效抢救医嘱，但未读取到对应抢救记录",
        "抢救事件已被有效医嘱触发，但当前抢救记录来源为空，暂无法核对抢救结束后6小时内是否完成记录。",
        "请先核对抢救记录是否已完整同步；仅在人工确认记录确实缺失后再按本质控点整改。",
    ),
    ("LX0609-09-01-01", "rescue_end_time_missing"): (
        "抢救记录缺少抢救结束时间或其值无法唯一核实，暂无法核对6小时时限",
        "已读取抢救记录，但无法计算抢救结束至记录完成的间隔。",
        "请核对本次抢救可唯一核实的权威结束时间后重新评估。",
    ),
    ("LX0609-01-01-01", "document_completion_time_missing"): (
        "入院记录只有提交时间，无法确认是否在入院后24小时内完成",
        "本次材料未提供入院记录的实际书写时间，不能按提交时间认定超时。",
        "请核对入院记录的实际书写时间。",
    ),
    ("LX0609-01-02-01", "document_completion_time_missing"): (
        "首次病程记录只有提交时间，无法确认是否在入院后8小时内完成",
        "本次材料未提供首次病程记录的实际书写时间，不能按提交时间认定超时。",
        "请核对首次病程记录的实际书写时间。",
    ),
    ("LX0609-09-01-01", "document_completion_time_missing"): (
        "抢救记录缺少权威完成时间，暂无法核对6小时时限",
        "已读取抢救记录和抢救结束时间，但无法计算抢救结束至记录完成的间隔。",
        "请核对并补充抢救记录的权威完成时间后重新评估。",
    ),
    ("LX0609-04-01-04", "association_failed"): (
        "已读取术前小结，但尚无法确定其对应的具体手术，暂无法完成核对",
        "当前问题是文书与手术事件的对应关系未确定，不代表术前小结正文缺失。",
        "请核对拟行术式、拟行时间与实际手术的对应关系后重新评估。",
    ),
    ("LX0609-04-01-01", "association_failed"): (
        "已确认本次存在已实施手术且已读取术前小结，但现有资料无法确认术前小结"
        "对应哪一台手术，暂无法逐台完成核对",
        "已读取本次手术及术前小结资料；当前问题是术前小结与具体手术的单台对应"
        "关系未能确定，不能据此认定术前小结缺失。",
        "请核对每台手术与术前小结的对应关系后重新评估。",
    ),
    ("LX0609-04-01-01", "authoritative_time_missing"): (
        "已确认本次存在已实施手术，但缺少手术实施时间，暂无法将术前小结与同一次手术准确关联",
        "已读取本次手术及术前小结资料；当前缺少可用于单台手术关联的实施时间，不能据此认定术前小结缺失。",
        "请核对本次手术实施时间后重新评估。",
    ),
    ("LX0609-03-02-01", "diagnosis_scope_uncertain"): (
        "病程出现局部待查表述，暂无法确认是否需要疑难病例讨论",
        "现有资料无法确认该表述是否表示本次住院整体诊断仍不明确，不能据此认定缺少疑难病例讨论。",
        "请人工核对入院满7天后的整体诊断状态。",
    ),
    ("LX0609-02-01-03", "applicability_source_gap"): (
        "本次材料无法确认病情稳定期间，暂不能按稳定患者标准核对查房间隔",
        "未见有效病危或病重医嘱，不能据此认定整个住院期间病情稳定。",
        "请核对本次住院的病情分级及对应时段。",
    ),
    ("LX0609-09-01-01", "applicability_source_gap"): (
        "暂无法确认本次住院是否发生抢救",
        "抢救记录来源查询完整但结果为空；缺少可独立证明是否发生抢救的权威事件资料，不能据此确认未发生抢救或判定本质控点不适用。",
        "请核对或补充本次住院的权威抢救事件资料后重新评估。",
    ),
    ("LX0609-02-01-05", "candidate_scope_incomplete"): (
        "病情变化候选超过单次安全核对范围，暂未形成确定结论",
        "已读取本次住院相关病程及检查检验资料；本次仅因自动核对候选范围超过安全容量而停止，不能据此判断病历资料缺失。",
        "无需补充病历资料，请重新执行本项质控，如仍出现请联系系统管理员。",
    ),
    ("LX0609-06-02-02", "source_empty"): (
        "本次材料不足，暂无法核对手术记录或日常病程中的病理取材情况",
        "本次未读取到完成核对所需的全部资料，不能据此认定取材记录缺失。",
        "请核对病理申请、报告及相关手术记录或日常病程记录。",
    ),
    ("LX0609-06-01-05", "positive_assertion_not_explicit"): (
        "检查报告未明确写明阳性，暂无法启动阳性结果分析核对",
        "当前报告虽有影像描述，但未明确标注“阳性”；按本规则口径，不能据此判断是否需要在24小时内完成分析。",
        "请确认检查报告的阳性标志或补充明确阳性结论后重新评估。",
    ),
    ("LX0609-10-01-01", "association_failed"): (
        "检测到经治医师变更事件，现有交接班资料无法与本次变更唯一对应",
        "已读取经治医师变更事件及交接班数据来源；当前问题是事件与文书无法逐次唯一关联，并非未读取到资料。",
        "请核对每次医师变更与交班、接班记录的业务关联标识及权威时间后重新评估。",
    ),
    ("LX0609-10-01-01", "authoritative_time_missing"): (
        "经治医师变更事件缺少权威时间，暂无法核对交接班时限",
        "已读取经治医师变更事件及交接班数据来源，但至少一次变更缺少可用于计算的权威时间。",
        "请补充或核对经治医师变更的权威时间后重新评估。",
    ),
    ("LX0609-12-02-01", "association_failed"): (
        "已读取诊断记录，但无法确定诊断修改顺序或逐次资料",
        "已读取诊断记录；当前问题是诊断类别/序号缺失、重复或同刻冲突，或多次修改无法与对应病程逐次唯一关联；也不能据此认定缺少修改理由或诊断依据。",
        "请核对诊断类别、序号、权威时间及每次修改对应的病程记录后重新评估。",
    ),
}

_EVALUATION_WINDOW_RULE_LABELS = {
    "LX0609-06-01-04": "CT/MRI 报告后病程记录",
    "LX0609-06-01-05": "CT/MRI 阳性结果分析",
    "LX0609-06-03-03": "细菌培养结果记录",
    "LX0609-06-03-04": "阳性菌结果分析",
}


def _response_time_states(facts: Mapping[str, Any] | None) -> set[str]:
    if not isinstance(facts, Mapping):
        return set()
    states = {facts.get("response_time_state")}
    results = facts.get("event_results")
    if isinstance(results, list):
        states.update(
            item.get("response_time_state") for item in results if isinstance(item, Mapping)
        )
    return {state for state in states if isinstance(state, str)}


def exam_lab_data_gap_customer_message(
    *, rule_id: str, reason_code: str, facts: Mapping[str, Any] | None = None
) -> tuple[str, str, str] | None:
    """返回检查检验事件级资料缺口文案；不读取正文，也不改变状态。"""

    rule_labels = {
        "LX0609-06-01-04": ("CT/MRI 报告记录", "CT/MRI", "CT/MRI"),
        "LX0609-06-01-05": ("CT/MRI 阳性结果", "CT/MRI", "CT/MRI"),
        "LX0609-06-03-03": ("细菌培养结果", "细菌培养", "培养"),
        "LX0609-06-03-04": ("阳性菌结果", "阳性菌培养", "培养"),
    }
    labels = rule_labels.get(str(rule_id or "").strip().upper())
    if labels is None:
        return None
    requirement_label, report_label, field_label = labels
    normalized_reason = str(reason_code or "").strip().lower()
    if normalized_reason == "target_report_missing":
        return (
            f"{requirement_label}：未读取到对应检查报告，或报告尚无法确认为正式结果",
            "请核对报告的发布状态及其与检查项目的对应关系。仅凭医嘱不能确认检查已完成。",
            f"请同步或核对对应的 {report_label} 正式报告及权威报告时间后重新评估。",
        )
    if normalized_reason in {"source_empty", "candidate_scope_incomplete"}:
        return (
            f"本次未见可确认{requirement_label}已按时记入病程的材料。",
            "仅凭未见相应记录或只看到较晚记录，无法确认存在超时。",
            f"请核对 {report_label} 正式报告及相应时段内的病程和查房记录。",
        )
    if normalized_reason == "authoritative_report_time_missing":
        return (
            f"{report_label} 报告缺少权威报告时间，暂无法核对24小时要求",
            "已读取到目标检查检验事件，但缺少可用于计算24小时窗口的权威报告时间。",
            f"请核对 {report_label} 报告时间及报告后病程记录时间，补齐后重新评估。",
        )
    if normalized_reason == "document_completion_time_missing":
        return (
            f"{report_label}报告后的相关病程没有记录时间，暂无法确认是否在24小时内记录",
            "已读取到正文含该检查结果的病程，但文书没有记录时间，仅有提交时间；"
            "提交时间不等同于临床记录时间，不能据此判定超过24小时，也不能判定已按时记录。",
            "请核对该病程的实际书写时间并补齐记录时间后重新评估；不要倒签或补造时间。",
        )
    if normalized_reason == "association_failed" and "record_time_conflict" in _response_time_states(facts):
        return (
            f"{report_label}报告后的相关病程记录时间与报告时间冲突，暂无法确认记录时间",
            "已读取到正文含该检查结果的病程，但其记录时间早于报告出具时间，提交时间不早于报告时间；"
            "该时间冲突不能用于判定已记录或未记录。",
            f"请核对该病程的实际书写时间与{report_label}报告时间后重新评估；不要倒签或补造时间。",
        )
    if normalized_reason == "association_failed":
        return (
            f"{requirement_label}与病程记录暂时无法唯一关联",
            "已读取到相关医嘱、报告或病程记录，但业务关联标识缺失、重复或时间相互冲突。",
            "请核对检查医嘱、报告和病程记录的业务关联标识及权威时间后重新评估。",
        )
    if normalized_reason == "source_truncated":
        return (
            f"{report_label}相关病程资料读取不完整，暂无法完成核对",
            "本次只读取到部分报告后病程资料，不能据此确认24小时内是否已记录或分析。",
            f"请完整同步{report_label}报告及报告后病程记录后重新评估。",
        )
    if normalized_reason == "required_field_missing":
        return (
            f"{requirement_label}缺少可核对的结果或分析字段",
            "已读取到相关记录，但报告结果、阳性标志或病程分析字段不完整。",
            f"请核对{field_label}结果、阳性标志和分析病程，补齐缺失字段后重新评估。",
        )
    return None


def _evaluation_window_gap_message(
    *, rule_id: str, reason_code: str
) -> tuple[str, str, str] | None:
    label = _EVALUATION_WINDOW_RULE_LABELS.get(rule_id)
    if label is None:
        return None
    if reason_code == "authoritative_time_missing":
        return (
            f"暂无法核对{label}是否满足 24 小时要求",
            "缺少本次住院的评价截止日期或有效出院时间，无法确认 24 小时评价窗口是否已经结束。",
            "请确认病例住院状态及有效出院时间后重新评估。",
        )
    if reason_code == "authoritative_time_conflict":
        return (
            f"暂无法核对{label}是否满足 24 小时要求",
            "报告时间与本次住院的评价截止时间存在先后冲突，当前时间轴不能用于可靠判定。",
            "请核对本次住院、报告及出院时间后重新评估。",
        )
    if reason_code == "evaluation_window_not_mature":
        return (
            f"{label}的 24 小时评价窗口尚未结束",
            "截至本次冻结的评价日期，报告出具后尚未满 24 小时，本次暂不判定为质控问题。",
            "待 24 小时评价窗口结束后再次质控。",
        )
    return None
_RULE_NON_COMPLIANT_MESSAGES = {
    "LX0609-06-03-05": ("住院超过48小时未见完整血常规结果", "已核对完整来源，未见同报告血常规结果或有效门诊转抄。", "请复核检验及住院记录并规范记录，保留真实检验时间。"),
    "LX0609-06-03-06": ("住院超过48小时未见完整尿常规结果", "已核对完整来源，未见同报告尿常规结果或有效门诊转抄。", "请复核检验及住院记录并规范记录，保留真实检验时间。"),
    "LX0609-10-04-01": (
        "住院存在超过30天未完成阶段小结或有效替代记录的周期",
        "已逐周期核对，后续迟到补记不消除已发生的周期缺口。",
        "请复核已缺失周期并按规范处理，保留真实文书完成时间。",
    ),
    "LX0609-04-02-09": (
        "死亡记录未在实际死亡后24小时内完成",
        "已比较本次有效死亡记录的最后权威完成时间与实际死亡时刻，间隔超过24小时。",
        "请核实迟记原因并按规范处理，保留真实死亡及文书完成时刻。",
    ),
    "LX0609-03-01-05": (
        "请会诊执行记录的处置记录不具体：存在建议仅作笼统遵嘱回应，或未记载对应处置情况。",
        "已逐条核对请会诊执行记录正文中引用的会诊建议及本科室反馈；会诊建议本身不作为处置反馈，后续病程与医嘱暂不参与本项判定。",
        "请依据实际情况在请会诊执行记录中逐条说明采取的具体处理、检查安排，或不采纳、暂缓的具体事项及原因；不要仅写遵照执行，不得补造已执行事实。",
    ),
    "LX0609-08-01-05": (
        "出院记录诊疗经过不全面或不详细",
        "已根据可核对材料确认内容缺项；各阶段是否完成及其余不确定内容见判定明细。",
        "请依据实际诊疗事实补充缺失或过于笼统的内容，说明主要措施、病情变化及治疗效果；不得补造未实施的诊疗。",
    ),
    "LX0609-06-01-01": (
        "CT/MRI医嘱与同一检查的病程描述存在明确矛盾",
        "已核对原始检查标识及病程记载，相关材料指向同一次检查。",
        "请核对原医嘱、报告及本次病程，按实际检查情况更正不一致内容，保留修改痕迹。",
    ),
    "LX0609-06-01-03": (
        "CT/MRI 检查报告完整性不符合要求",
        "已按本次住院检查业务键核对检查主记录与正式报告。",
        "请核对结果列出的检查事件及原始报告；仅在人工确认报告确实缺失后按院内流程处理。",
    ),
    "LX0609-06-03-02": (
        "微生物培养检查报告完整性不符合要求",
        "已按本次住院检验业务键核对培养主记录与正式报告。",
        "请核对结果列出的培养事件及原始报告；仅在人工确认报告确实缺失后按院内流程处理。",
    ),
    "LX0609-06-02-01": (
        "病理检查报告完整性不符合要求",
        "已按本次住院病理业务键核对病理事件与正式报告。",
        "请核对结果列出的病理事件及原始报告；仅在人工确认报告确实缺失后按院内流程处理。",
    ),
    "LX0609-09-01-02": (
        "抢救记录内容不完整",
        "已逐份核对抢救记录中的病情变化、时间、措施、结果及参加人员信息。",
        "请依据实际抢救过程补充结果列出的缺项，不得补造未发生的抢救事实。",
    ),
    "LX0609-06-01-05": (
        "CT/MRI阳性结果未在24小时内完成分析或处置记录",
        "已核对CT/MRI阳性报告及报告后24小时内的相关病程记录。",
        "请在检查报告出具后24小时内的病程中，记录阳性结果的临床意义、处置措施及后续计划。",
    ),
    "LX0609-06-03-04": (
        "阳性菌培养结果未在24小时内完成分析或处置记录",
        "已核对阳性菌培养报告及报告后24小时内的相关病程记录。",
        "请在培养报告出具后24小时内的病程中，记录阳性菌结果的临床意义、抗感染调整及后续计划。",
    ),
    "LX0609-12-01-01": (
        "入院记录现病史与首次病程记录病例特点完全相同",
        "已按受控结构化段落逐字规范化比较，两段内容完全相同。",
        "请结合首次病程记录要求，补充病例特点的归纳、分析和诊疗思路。",
    ),
    "LX0609-12-01-02": (
        "存在达到判定阈值的高相似病程记录",
        "已对病程记录做去模板化比较，结果列出的文书组合达到判定阈值。",
        "请逐组核对结果列出的高相似病程，删除机械复制内容，并补充当日病情变化、检查结果和诊疗调整。",
    ),
    "LX0609-03-01-01": (
        "会诊意见存在未闭环的执行记录",
        "已逐条核对已完成会诊意见与后续病程或查房记录，存在未找到对应执行记录的会诊建议。",
        "请针对结果列出的未闭环建议，在后续病程中补记具体执行措施、执行结果或未执行原因。",
    ),
    "LX0609-03-01-04": (
        f"会诊建议缺少执行证据或执行记录不具体（{_CONSULTATION_023_BODY_EXTRACTION_NOTE}）",
        f"{_CONSULTATION_023_BODY_EXTRACTION_NOTE}；逐条核对后，至少一条建议未找到执行证据，"
        "或仅有笼统执行表述，未明确具体执行措施。",
        "请针对结果列出的会诊建议，补充具体执行医嘱、执行措施、执行结果或未执行原因。",
    ),
    "LX0609-04-02-04": (
        "手术记录中的植入物信息不完整",
        "已核对手术记录中的永久性植入物及必填信息。",
        "请在手术记录中补全结果列出的植入物名称、种类、规格/型号、材质及数量等缺项。",
    ),
    "LX0609-04-01-01": (
        "已实施手术，但未找到对应的术前小结",
        "已核对已实施手术与术前小结资料，未找到对应文书。",
        "请为本次已实施手术补充术前小结，并记录术前诊断、手术指征、拟施手术及注意事项。",
    ),
    "LX0609-11-02-01": (
        "已实施麻醉，但未找到对应的麻醉知情同意书",
        "已核对麻醉实施事实与专用麻醉知情同意书资料，未找到对应文书。",
        "请补充并归档本次麻醉知情同意书，完成麻醉风险告知和相关签名。",
    ),
    "LX0609-04-04-01": (
        "已实施麻醉，但缺少麻醉术前或术后访视记录",
        "当前未同时检出麻醉术前访视和麻醉术后访视记录。",
        "请补齐缺失的麻醉访视记录。",
    ),
    "LX0609-04-04-03": (
        "已实施非局部麻醉，但未找到麻醉记录单",
        "已核对非局部麻醉事件与麻醉记录单资料，未找到对应文书。",
        "请补充本次麻醉记录单，并核对麻醉方式、用药、生命体征及术中事件记录。",
    ),
    "LX0609-04-01-03": (
        "已实施四级手术，但未找到术前多学科讨论记录",
        "已核对四级手术事件、手术等级来源及术前多学科讨论资料。",
        "请补充本次四级手术的术前多学科讨论记录，并记录参会科室、讨论意见及手术方案。",
    ),
    "LX0609-11-03-01": (
        "已确认本次实施输血，但未见输血知情同意书",
        "专用输血知情同意书来源已完成核对，未检出与本次输血对应的文书。",
        "请补充并归档本次输血知情同意书。",
    ),
    "LX0609-11-03-02": (
        "输血知情同意书填写或签署不完整",
        "已确认存在输血知情同意书，但告知内容、患者或代理人签名、医师签名或签署时间存在缺项。",
        "请按结果列出的缺失字段补充输血知情同意书。",
    ),
    "LX0609-07-01-01": (
        "输血前常规检查未全部在输血前完成",
        "已逐项核对ABO血型、Rh血型、不规则抗体筛查、乙肝五项、丙肝、艾滋和梅毒的结果及报告时间。",
        "请按结果列出的缺失或超时项目完善输血前检查。",
    ),
    "LX0609-07-01-02": (
        "本次输血前评估不完整或时间顺序存在冲突",
        "已核对输血申请理由、客观指标、申请时间及实际输血时间。",
        "请核对并补全输血申请资料，确保评估在实际输血前完成。",
    ),
    "LX0609-07-02-01": (
        "已确认本次实施输血，但未见输血病程记录",
        "已核对输血事件及同次住院病程资料，未检出对应输血病程记录。",
        "请补充本次输血病程记录。",
    ),
    "LX0609-07-02-02": (
        "输血病程记录主要内容不完整",
        "输血原因、起止时间、成分、剂量、过程观察、不良反应处理或效果存在缺项。",
        "请按结果列出的缺失字段补充输血病程记录。",
    ),
    "LX0609-07-03-01": (
        "本次输血后未见输血效果评价",
        "已核对输血病程及相关病程资料，未检出输血后效果或不良反应评价。",
        "请补充输血后的疗效和不良反应评价。",
    ),
    "LX0609-07-04-01": (
        "术中输血在三份文书中的记录不一致",
        "已对照手术记录、麻醉记录单和术后首次病程记录中的输血成分及剂量，发现差异。",
        "请核对实际输血情况并统一修正文书记录。",
    ),
    "LX0609-03-02-01": (
        "入院满 7 天后诊断或治疗方案尚未明确，未见疑难病例讨论记录",
        "已核对入院满 7 天后的病程和疑难病例讨论资料，诊断或治疗方案尚未明确且未检出讨论记录。",
        "请组织疑难病例讨论并记录诊断分析和后续诊疗计划。",
    ),
    "LX0609-06-04-01": (
        "危急值报告后 6 小时内未见处置记录",
        "检验结果带 PL/PH 危急值标志，报告后 6 小时内未检出对应处置记录。",
        "请及时处理危急值并记录处置时间、措施和结果。",
    ),
    "LX0609-06-04-02": (
        "危急值报告后未见处置记录",
        "检验结果带 PL/PH 危急值标志，未检出对应危急值处置记录。",
        "请补充危急值处置过程及结果。",
    ),
    "LX0609-05-01-01": (
        "Ⅰ、Ⅱ类切口手术预防用抗菌药物超过时限",
        "已核对手术切口等级、手术时间及围术期抗菌药物医嘱；超过时限后病程未记录感染证据。",
        "Ⅰ、Ⅱ类切口预防用药一般不超过24小时（Ⅰ类心脏手术不超过48小时），请及时停药；如确有感染，请在病程中记录感染证据并按治疗用药管理。",
    ),
    "LX0609-05-01-04": (
        "使用两种及以上重点抗菌药物前未见病原学送检",
        "已按院方重点抗菌药物清单核对医嘱，首次使用重点抗菌药物前未找到培养、药敏等病原学送检申请。",
        "请在联合使用重点抗菌药物前完成病原学送检，并在病程中记录送检情况。",
    ),
    "LX0609-05-01-06": (
        "已开立特殊级抗菌药物计划，但未找到专家支持记录",
        "已核对特殊级抗菌药物医嘱及专家查房、会诊资料。",
        "请补充使用特殊级抗菌药物前的专家查房或会诊意见，并记录用药依据。",
    ),
    "LX0609-04-05-01": (
        "术后连续三天病程或术者查房记录不完整",
        "已按每台手术核对术后次日起连续3天的病程及术者查房记录。",
        "请按每台手术分别补齐术后次日起连续3天的病程记录，并记录术者查房情况。",
    ),
    "LX0609-08-02-02": (
        "出院前一天或当天病程中未见上级医师出院意见或完整自动出院记录",
        "已核对出院前一天及出院当天的病程记录，未检出上级医师同意、准予出院意见；自动出院时也未检出请示上级医师并签署自动出院书的完整记录。",
        "请在病程中补充上级医师出院意见；自动出院时应记录请示、劝阻或风险告知及书面签署情况。",
    ),
    "LX0609-12-02-01": (
        "诊断修正或补充时，未完整记录修改理由和诊断依据",
        "已核对诊断修正或补充记录中的修改理由及诊断依据。",
        "请对每次诊断修正或补充记录修改理由及诊断依据。",
    ),
    "LX0609-10-03-01": (
        "有创操作医嘱未找到对应的有创操作记录",
        "已按院方有创操作目录核对操作当日起 3 天内的病程及手术记录。",
        "请在操作完成后即刻书写操作记录，写明操作名称、时间、步骤、结果、患者情况及注意事项。",
    ),
    "LX0609-04-02-08": (
        "死亡记录未填写具体死亡时间",
        "已核对死亡记录自身的死亡时间字段及明确死亡时间表述；记录完成时间未作为替代。",
        "请依据实际死亡事实，在死亡记录中补充具体死亡日期和时刻。",
    ),
    "LX0609-01-02-02": (
        "首次病程中的鉴别诊断未围绕第一诊断展开",
        "已对第一诊断与首次病程中已写出的鉴别诊断进行受控语义核对。",
        "请调整明显无关的鉴别诊断；如确需保留，应补充其与第一诊断或当前临床问题的关联依据。",
    ),
    "LX0609-04-01-04": (
        "术前小结内容不完整",
        "已核对术前小结中的简要病情、诊断、手术指征、拟施手术及麻醉方式等必填内容。",
        "请在同一份术前小结中补齐缺失项目，并记录术者术前查看患者情况。",
    ),
    "LX0609-04-01-05": (
        "术前讨论记录内容不完整",
        "已核对术前讨论记录中的准备情况、手术方案、风险防范、参会人员、讨论意见及签署信息。",
        "请在同一份术前讨论记录中补齐缺失项目、主持人小结和记录者签名。",
    ),
}
_RULE_NOT_APPLICABLE_MESSAGES = {
    ("LX0609-06-03-05", "trigger_absent_complete"): ("住院尚未超过48小时", "未触发血常规结果的住院时长门槛。", "无需按本质控点处理。"),
    ("LX0609-06-03-06", "trigger_absent_complete"): ("住院尚未超过48小时", "未触发尿常规结果的住院时长门槛。", "无需按本质控点处理。"),
    ("LX0609-10-04-01", "trigger_absent_complete"): (
        "本次住院尚未超过30天，不启动阶段小结周期要求",
        "按真实入院时刻与冻结评价终点核对，未超过30天。",
        "无需按本质控点处理。",
    ),
    ("LX0609-08-01-05", "eligibility_not_met"): (
        "尚无出院记录，不启动诊疗经过内容核对",
        "本项检查已形成出院记录的内容，不替代出院记录存在性及时效性检查。",
        "出院记录形成后可重新执行内容核对。",
    ),
    ("LX0609-04-01-04", "eligibility_not_met"): (
        "未发现可用于术前小结内容核对的实质正文",
        "术前小结存在性由 LX0609-04-01-01 单独核对，本项不重复作出缺失判断。",
        "如已补写术前小结，请重新执行内容完整性核对。",
    ),
    ("LX0609-04-01-05", "eligibility_not_met"): (
        "未发现可用于术前讨论内容核对的实质记录内容",
        "术前讨论记录存在性由 LX0609-04-01-02 单独核对，本项不重复作出缺失判断。",
        "如已补写术前讨论记录，请重新执行内容完整性核对。",
    ),
    ("LX0609-09-01-01", "trigger_absent_complete"): (
        "本次未发现有效抢救事件，不启动抢救记录6小时时限核对",
        "抢救记录及有效抢救医嘱来源均已完成核对，未发现本次住院发生抢救。",
        "无需按本质控点处理。",
    ),
    ("LX0609-02-01-01", "evaluation_window_not_mature"): (
        "本次住院不足48小时，不判定主治医师首次查房缺失",
        "已核对入院、出院时刻，出院时尚未达到48小时。",
        "无需按本质控点处理。",
    ),
    ("LX0609-02-01-02", "evaluation_window_not_mature"): (
        "入院尚未满72小时，暂不判定上级医师首次查房缺失",
        "截至本次冻结评价时点，入院后72小时观察窗口尚未结束。",
        "无需提前补写；请在观察窗口结束后按届时病历资料重新评估。",
    ),
    ("LX0609-02-01-03", "evaluation_window_not_mature"): (
        "病情稳定观察时段尚未满3天，暂不判定查房记录缺失",
        "截至本次冻结评价时点，病情稳定患者3天查房频次观察窗口尚未结束。",
        "无需提前补写；请在观察窗口结束后按届时病历资料重新评估。",
    ),
    ("LX0609-04-02-01", "performed_event_absent"): (
        "本次未实施手术，不启动手术记录24小时时限核对",
        "已核对手术主表和手术记录，未发现已实施手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-06-01-02", "eligibility_not_met"): (
        "本次 CT/MRI 检查均在入院 24 小时内开立，按院方口径不核对检查前病程记录",
        "入院 24 小时内首次病程常尚未书写，院方口径对此类检查豁免检查前病程核对。",
        "无需按本质控点处理。",
    ),
    ("LX0609-02-01-03", "eligibility_not_met"): (
        "本次存在病危或病重医嘱，不按病情稳定患者规则核对",
        "病情稳定患者 3 天查房频次规则仅适用于未下病危、病重医嘱的住院阶段。",
        "无需按本质控点处理。",
    ),
    ("LX0609-02-01-04", "trigger_absent_complete"): (
        "本次未发现符合规则定义的有效病重医嘱",
        "病重患者 2 天查房频次规则未被触发。",
        "无需按本质控点处理。",
    ),
    ("LX0609-02-01-05", "trigger_absent_complete"): (
        "本次未发现符合规则定义的有效病危医嘱",
        "已核对非药物医嘱，未触发病危患者每日查房记录要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-06-01-02", "trigger_absent_complete"): (
        "本次未发现已实施的CT或MRI检查",
        "检查医嘱仅代表诊疗计划；已核对检查主表和正式报告，未发现实际检查事件。",
        "无需按本质控点处理；检查实施后请按届时资料重新评估。",
    ),
    ("LX0609-06-01-04", "trigger_absent_complete"): (
        "本次未发现已实施的CT或MRI检查",
        "检查医嘱仅代表诊疗计划；已核对检查主表和正式报告，未触发报告出具后24小时病程记录要求。",
        "无需按本质控点处理；检查实施并出具报告后请按届时资料重新评估。",
    ),
    ("LX0609-06-01-05", "trigger_absent_complete"): (
        "本次未发现已实施并出具报告的CT或MRI检查",
        "检查医嘱仅代表诊疗计划；已核对检查主表、正式报告及阳性标志，未触发阳性结果分析要求。",
        "无需按本质控点处理；检查实施并出具报告后请按届时资料重新评估。",
    ),
    ("LX0609-06-02-03", "trigger_absent_complete"): (
        "本次未发现病理检查结果",
        "病理检查主表和报告资料已完成核对，未发现需要在手术记录或病程中追踪的病理结果。",
        "无需按本质控点处理。",
    ),
    ("LX0609-06-03-03", "trigger_absent_complete"): (
        "本次未发现细菌培养报告",
        "已核对检验报告及培养项目，未触发培养结果24小时病程记录要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-06-03-04", "trigger_absent_complete"): (
        "本次未发现阳性细菌培养结果",
        "已核对培养报告及阳性标志，未触发阳性菌结果分析要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-06-01-04", "evaluation_window_not_mature"): (
        "CT/MRI报告后的 24 小时评价窗口尚未结束",
        "截至本次冻结评价时点，检查报告出具后尚未满 24 小时，本次暂不判定记录缺失。",
        "无需提前补写；请在评价窗口结束后按届时病历资料重新评估。",
    ),
    ("LX0609-06-01-05", "evaluation_window_not_mature"): (
        "CT/MRI阳性结果的 24 小时评价窗口尚未结束",
        "截至本次冻结评价时点，阳性检查报告出具后尚未满 24 小时，本次暂不判定分析缺失。",
        "无需提前补写；请在评价窗口结束后按届时病历资料重新评估。",
    ),
    ("LX0609-06-03-03", "evaluation_window_not_mature"): (
        "细菌培养结果的 24 小时评价窗口尚未结束",
        "截至本次冻结评价时点，培养报告出具后尚未满 24 小时，本次暂不判定记录缺失。",
        "无需提前补写；请在评价窗口结束后按届时病历资料重新评估。",
    ),
    ("LX0609-06-03-04", "evaluation_window_not_mature"): (
        "阳性细菌培养结果的 24 小时评价窗口尚未结束",
        "截至本次冻结评价时点，阳性培养报告出具后尚未满 24 小时，本次暂不判定分析缺失。",
        "无需提前补写；请在评价窗口结束后按届时病历资料重新评估。",
    ),
    ("LX0609-06-02-01", "evaluation_window_not_mature"): (
        "病理检查报告尚未到期，暂不判定报告缺失",
        "截至本次冻结评价时点，病理检查报告尚未达到评价时限，本次暂不判定病理报告缺失。",
        "无需提前补写；请在病理报告出具或到期后按届时病历资料重新评估。",
    ),
    ("LX0609-06-02-02", "trigger_absent_complete"): (
        "本次未发现病理取材事件",
        "现有病理检查资料未发现需要记录取材情况的病理事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-03-01-01", "trigger_absent_complete"): (
        "本次未发现已完成的会诊意见，不启动会诊执行记录核对",
        "已核对会诊申请和会诊记录，未发现需要追踪执行情况的已完成会诊意见。",
        "无需按本质控点处理。",
    ),
    ("LX0609-03-01-02", "trigger_absent_complete"): (
        "本次未发现会诊申请单，不启动会诊申请目的核对",
        "已核对会诊资料，未发现需要检查目的是否明确的会诊申请。",
        "无需按本质控点处理。",
    ),
    ("LX0609-03-01-03", "trigger_absent_complete"): (
        "本次未发现会诊记录单，不启动会诊意见明确性核对",
        "已核对会诊资料，未发现需要检查意见是否明确的会诊记录。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-03", "eligibility_not_met"): (
        "本次恶性肿瘤手术不在需核对淋巴结清扫的病种—术式目录内",
        "院方目录仅要求核对肺癌、乳腺癌、胃癌根治性手术及 T2–4N0–2M0 结肠癌的指定术式。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-03", "trigger_absent_complete"): (
        "本次未触发恶性肿瘤手术规则",
        "现有诊断和手术资料未表明本次属于恶性肿瘤手术。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-04", "performed_event_absent"): (
        "本次未实施手术，不启动手术记录植入物信息核对",
        "已核对手术主表和手术记录，未发现已实施手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-05-02-01", "trigger_absent_complete"): (
        "本次未发现恶性肿瘤化学治疗事件",
        "现有医嘱和病程资料未触发化学治疗记录一致性核对。",
        "无需按本质控点处理。",
    ),
    ("LX0609-08-01-04", "trigger_absent_complete"): (
        "本次出院诊断未触发恶性肿瘤治疗计划规则",
        "现有出院诊断未表明本次属于需要核对后续肿瘤治疗计划的病例。",
        "无需按本质控点处理。",
    ),
    ("LX0609-08-01-04", "eligibility_not_met"): (
        "患者主动提前出院且尚未开展抗肿瘤治疗，不适用肿瘤出院治疗计划核对",
        "患者本人或家属主动要求提前出院，本次住院尚未开展实质性抗肿瘤治疗，且出院记录已写明院外继续诊治建议，按院方口径本条规则不适用。",
        "无需按本质控点判定缺陷。",
    ),
    ("LX0609-04-01-01", "eligibility_not_met"): (
        "本次实施的为内镜操作，按院方口径不要求术前小结",
        "纤维支气管镜下活检、内镜下息肉切除等自然腔道内镜操作不属于需书写术前小结的手术。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-01-01", "performed_event_absent"): (
        "本次未实施手术，不要求形成术前小结",
        "已核对手术主表、手术医嘱和手术记录，未发现已实施手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-02", "performed_event_absent"): (
        "本次未实施手术，不要求形成手术记录",
        "已核对手术主表、手术医嘱和手术记录，未发现已实施手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-02", "trigger_absent_complete"): (
        "本次未发现已实施手术，不要求形成手术记录",
        "完整手术来源未触发已实施手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-05", "performed_event_absent"): (
        "本次未实施手术，不启动手术记录签名核对",
        "已核对手术主表和手术记录，未发现已实施手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-03-01", "performed_event_absent"): (
        "本次未实施手术，不要求形成手术安全核查表",
        "已核对手术主表和手术记录，未发现已实施手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-03-01", "trigger_absent_complete"): (
        "未检索到本规则核查所需的正式手术记录，本项暂不适用",
        "本规则以正式手术记录为触发依据；未满足该资料条件不代表患者未接受手术或操作。",
        "如实际已实施手术，可先核对正式手术记录是否完整同步。",
    ),
    ("LX0609-11-01-01", "performed_event_absent"): (
        "本次未实施手术，不要求形成手术知情同意书",
        "已核对手术主表和手术记录，未发现已实施手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-11-02-01", "performed_event_absent"): (
        "本次未实施麻醉，不要求形成麻醉知情同意书",
        "已核对麻醉主表和麻醉记录，未发现已实施麻醉事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-11-02-02", "performed_event_absent"): (
        "本次未实施需签署同意书的麻醉，不启动麻醉知情同意书完整性核对",
        "已核对麻醉主表、麻醉方式和麻醉记录，未发现适用的麻醉事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-04-01", "performed_event_absent"): (
        "本次未实施需访视的麻醉，不要求形成麻醉术前或术后访视记录",
        "已核对麻醉主表、麻醉方式和麻醉记录，未发现需访视的麻醉事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-04-01", "eligibility_not_met"): (
        "本次为局部麻醉，不适用麻醉术前、术后访视记录核对",
        "已确认本次实施局部麻醉；本质控点仅适用于需麻醉访视的非局部麻醉。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-04-02", "eligibility_not_met"): (
        "已确认实施麻醉，本项麻醉访视填写规范核对不适用",
        "局部麻醉不适用本项核对；如非局部麻醉但麻醉访视记录缺失，则由 LX0609-04-04-01 先行核对，本项仅在两类访视记录均存在时核对填写规范。",
        "如适用非局部麻醉，请先补齐麻醉访视记录，再核对记录填写是否规范。",
    ),
    ("LX0609-04-01-01", "evaluation_window_not_mature"): (
        "手术尚未到计划时间，暂不判定术前小结缺失",
        "截至本次冻结评价时点，仅有未来手术计划，尚无已实施手术的记录。",
        "无需按缺项处理；请在手术前完成术前小结，手术实施后将重新评估。",
    ),
    ("LX0609-04-04-01", "evaluation_window_not_mature"): (
        "手术结束尚未满24小时，暂不判定麻醉术后访视缺失",
        "截至本次冻结评价时点，术后24小时访视时限尚未结束。",
        "无需提前补写；请在术后24小时内完成麻醉术后访视，时限结束后将重新评估。",
    ),
    ("LX0609-04-04-02", "evaluation_window_not_mature"): (
        "手术结束尚未满24小时，暂不判定麻醉术后访视缺失",
        "截至本次冻结评价时点，术后24小时访视时限尚未结束。",
        "无需提前补写；请在术后24小时内完成麻醉术后访视，时限结束后将重新评估。",
    ),
    ("LX0609-04-04-02", "performed_event_absent"): (
        "本次未实施需访视的麻醉，不启动麻醉访视填写规范核对",
        "已核对麻醉主表、麻醉方式和麻醉记录，未发现适用的麻醉事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-04-03", "performed_event_absent"): (
        "本次未实施需记录的麻醉，不要求形成麻醉记录单",
        "已核对麻醉主表、麻醉方式和麻醉记录，未发现需记录的麻醉事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-04-03", "eligibility_not_met"): (
        "本次为局部麻醉，不适用非局部麻醉记录单核对",
        "已确认本次实施局部麻醉；本质控点仅核对非局部麻醉对应的麻醉记录单。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-01-02", "performed_event_absent"): (
        "本次未实施手术，不要求形成术前讨论记录",
        "已核对手术主表和手术记录，未发现已实施手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-01-02", "eligibility_not_met"): (
        "本次为以紧急抢救生命为目的的急诊抢救手术，不适用术前讨论记录核对",
        "已结合同台临床文书核实本次手术系以紧急抢救生命为目的实施；按规则口径不要求形成术前讨论记录。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-01-03", "performed_event_absent"): (
        "本次未实施四级手术，不启动术前多学科讨论核对",
        "已核对手术主表、手术分级和手术记录，未发现已实施四级手术事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-01-03", "trigger_absent_complete"): (
        "本次未实施四级手术，不启动术前多学科讨论核对",
        "已核对手术事件及手术分级，未发现已实施四级手术。",
        "无需按本质控点处理。",
    ),
    ("LX0609-11-03-01", "trigger_absent_complete"): (
        "本次未实施输血，不要求形成输血知情同意书",
        "已核对输血申请、医嘱和输血记录，未发现输血事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-11-03-02", "trigger_absent_complete"): (
        "本次未实施输血，不启动输血知情同意书完整性核对",
        "已核对输血申请、医嘱和输血记录，未发现输血事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-11-03-02", "eligibility_not_met"): (
        "未找到输血知情同意书，本项不再重复核对填写完整性",
        "已确认本次实施输血；知情同意书缺失问题由 LX0609-11-03-01 判定，本质控点仅核对已存在同意书的填写与签名完整性。",
        "请先按 LX0609-11-03-01 补齐输血知情同意书，再核对必要内容、双方签名和分钟级签署时间。",
    ),
    ("LX0609-07-01-01", "trigger_absent_complete"): (
        "本次未实施输血，不启动输血前辅助检查核对",
        "已核对输血申请、医嘱和输血记录，未发现输血事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-07-01-02", "trigger_absent_complete"): (
        "未发现未取消的输血医嘱，本规则不适用",
        "已核对本次就诊医嘱，未发现未取消的输血医嘱。",
        "无需按本质控点处理。",
    ),
    ("LX0609-07-02-01", "trigger_absent_complete"): (
        "未发现未取消的输血医嘱，本规则不适用",
        "已核对本次就诊医嘱，未发现未取消的输血医嘱。",
        "无需按本质控点处理。",
    ),
    ("LX0609-07-02-02", "trigger_absent_complete"): (
        "未发现未取消的输血医嘱，本规则不适用",
        "已核对本次就诊医嘱，未发现未取消的输血医嘱。",
        "无需按本质控点处理。",
    ),
    ("LX0609-07-03-01", "trigger_absent_complete"): (
        "本次未实施输血，不要求形成输血后评价",
        "已核对输血申请、医嘱和输血记录，未发现输血事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-07-03-01", "evaluation_window_not_mature"): (
        "输血后24小时评价窗口尚未结束，暂不判定缺失",
        "截至本次冻结评价日期，尚不能证明已超过输血后24小时评价时限。",
        "待观察窗口结束后，按同一资料范围重新核对输血后评价。",
    ),
    ("LX0609-07-04-01", "trigger_absent_complete"): (
        "本次未发现术中输血，不启动三份文书输血内容一致性核对",
        "已核对输血记录、手术记录和麻醉记录，未发现术中输血事件。",
        "无需按本质控点处理。",
    ),
    ("LX0609-10-03-01", "trigger_absent_complete"): (
        "本次未发现有创操作，不启动有创操作记录核对",
        "已核对非药医嘱（终末病历同时核对病案首页手术操作），未发现院方有创操作目录内的操作。",
        "无需按本质控点处理。",
    ),
    ("LX0609-12-02-01", "trigger_absent_complete"): (
        "本次未发现修正或补充诊断事件",
        "现有诊断记录未触发修改或补充诊断依据核对。",
        "无需按本质控点处理。",
    ),
    ("LX0609-03-02-01", "trigger_absent_complete"): (
        "入院满7天后未发现诊断或治疗方案尚未明确的记录",
        "已核对入院时间及后续病程，未触发疑难病例讨论要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-09-02-01", "trigger_absent_complete"): (
        "本次住院结局不是死亡",
        "已核对住院结局和死亡资料，未触发死亡病历讨论时限要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-06-04-01", "trigger_absent_complete"): (
        "本次材料中未见带PL或PH标志的危急值",
        "已核对检验结果及异常标志，未触发6小时处置时限要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-06-04-02", "trigger_absent_complete"): (
        "本次未发现带PL或PH标志的危急值",
        "已核对检验结果及异常标志，未触发危急值处置记录要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-05-01-02", "trigger_absent_complete"): (
        "本次未发现需要核对理由的抗菌药物使用或调整动作",
        "已核对抗菌药物医嘱及相关病程，未触发使用或调整理由核对。",
        "无需按本质控点处理。",
    ),
    ("LX0609-05-01-03", "trigger_absent_complete"): (
        "本次未发现抗菌药物医嘱",
        "已核对住院药物医嘱，未触发48～72小时效果评价要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-05-01-03", "evaluation_window_not_started"): (
        "抗菌药物启用后尚未进入48～72小时效果评价窗口",
        "截至本次冻结评价时点，尚未满48小时，本次暂不适用。",
        "待进入并完成评价窗口后，按同一资料范围重新质控。",
    ),
    ("LX0609-05-01-03", "evaluation_window_not_mature"): (
        "抗菌药物48～72小时效果评价窗口尚未结束",
        "截至本次冻结评价时点，尚未满72小时，本次暂不判定为质控问题。",
        "待评价窗口结束后，按同一资料范围重新质控。",
    ),
    ("LX0609-05-01-01", "trigger_absent_complete"): (
        "本次手术围术期未使用全身抗菌药物，不启动预防用药时长核对",
        "已核对手术及药品医嘱，手术前后24小时内未见全身用抗菌药物医嘱。",
        "无需按本质控点处理。",
    ),
    ("LX0609-05-01-04", "trigger_absent_complete"): (
        "本次未使用两种及以上重点抗菌药物，不启动病原学送检核对",
        "已按院方重点抗菌药物清单核对药品医嘱，重点抗菌药物不足两种。",
        "无需按本质控点处理。",
    ),
    ("LX0609-05-01-05", "trigger_absent_complete"): (
        "本次未发现经验性抗菌药物使用",
        "已核对抗菌药物医嘱及病程，未触发经验用药理由核对。",
        "无需按本质控点处理。",
    ),
    ("LX0609-05-01-06", "trigger_absent_complete"): (
        "本次未使用特殊级抗菌药物",
        "已按院内抗菌药物分级目录核对医嘱，未触发专家查房或会诊要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-06", "trigger_absent_complete"): (
        "本次住院结局不是死亡",
        "已核对住院结局和死亡资料，未触发死亡记录要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-08-01-01", "trigger_absent_complete"): (
        "本次尚未形成出院时间",
        "现有住院登记未表明患者已出院，不启动出院记录24小时时限。",
        "无需按本质控点处理。",
    ),
    ("LX0609-08-01-02", "trigger_absent_complete"): (
        "本次未发现需要核对的出院带药",
        "已核对出院记录，未发现出院带药项目。",
        "无需按本质控点处理。",
    ),
    ("LX0609-08-01-03", "trigger_absent_complete"): (
        "本次尚未形成出院记录",
        "当前未触发出院诊断与权威诊断的一致性核对。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-05-01", "performed_event_absent"): (
        "本次未实施手术",
        "已核对手术主表和手术记录，未触发术后三日连续病程要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-05-02", "performed_event_absent"): (
        "本次未实施手术",
        "已核对手术主表和手术记录，未触发术后三日内上级医师查房要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-05-03", "performed_event_absent"): (
        "本次未实施手术",
        "已核对手术主表和手术记录，未触发术后首次病程要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-08-02-01", "trigger_absent_complete"): (
        "本次尚未出院",
        "当前未形成出院日期，不启动出院前病程核对。",
        "无需按本质控点处理。",
    ),
    ("LX0609-08-02-02", "trigger_absent_complete"): (
        "本次尚未出院",
        "当前未形成出院日期，不启动上级医师同意出院意见核对。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-07", "trigger_absent_complete"): (
        "本次未发现会诊申请或会诊记录",
        "已核对会诊资料，未触发会诊记录24小时时限要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-07-01-03", "trigger_absent_complete"): (
        "本次未实施输血",
        "已核对输血记录，未触发输血前九项检查要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-10-01-01", "trigger_absent_complete"): (
        "本次未发现经治医师变更事件",
        "已核对医师变更资料，未触发交接班记录要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-10-02-01", "trigger_absent_complete"): (
        "本次未发现转科医嘱",
        "已核对非药物医嘱，未触发转科记录24小时时限要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-10-02-02", "trigger_absent_complete"): (
        "本次未发现转科医嘱",
        "已核对非药物医嘱，未触发转入、转出记录存在性要求。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-08", "trigger_absent_complete"): (
        "本次不是死亡病例，不启动死亡记录时间完整性核对",
        "死亡相关来源已完成核对，未发现本次住院死亡事实。",
        "无需按本质控点处理。",
    ),
    ("LX0609-04-02-08", "eligibility_not_met"): (
        "本次死亡病例未形成可核对的死亡记录",
        "死亡记录存在性由 LX0609-04-02-06 单独核对，避免同一缺失事实重复报错。",
        "请先处理死亡记录缺失问题。",
    ),
    ("LX0609-04-02-09", "trigger_absent_complete"): (
        "本次终末文书为出院记录，不启动死亡记录时限核对",
        "有效标题已按出院记录分流，死亡记录与出院记录互斥。",
        "无需按本质控点处理。",
    ),
}
_RULE_UNCERTAIN_MESSAGES = {
    "LX0609-01-02-02": (
        "暂无法可靠判断鉴别诊断与第一诊断的关联性",
        "第一诊断和鉴别诊断均已取得，但受控语义判断未形成可靠结论。",
        "请人工核对各项鉴别诊断是否围绕第一诊断的临床问题展开。",
    ),
    "LX0609-03-01-01": (
        "暂无法确认会诊记录单是否具有对应的执行记录",
        "已读取到会诊资料，但当前关联信息不足以确定会诊记录与执行记录的对应关系。",
        "请核对会诊申请、会诊记录及执行记录的时间和关联标识。",
    ),
    "LX0609-03-01-04": (
        f"暂无法确认会诊建议是否具有具体执行证据（{_CONSULTATION_023_BODY_EXTRACTION_NOTE}）",
        f"{_CONSULTATION_023_BODY_EXTRACTION_NOTE}；当前资料或关联信息不足，"
        "无法逐条确认是否存在具体执行记录。",
        "请核对会诊建议与后续医嘱、病程执行记录，补充具体执行措施及结果。",
    ),
    "LX0609-04-01-03": (
        "暂无法确认是否需要进行四级手术术前多学科讨论",
        "当前缺少明确的手术级别或可核对的多学科讨论资料。",
        "请确认手术级别、术前讨论记录及参加科室信息。",
    ),
}

# 合规结果也必须回答“为什么合规”。这里仅使用规则目录身份和 reducer 已确认的
# 终态生成受控短句，不读取病历原文，也不在展示层重新判断规则。
_RULE_COMPLIANT_FINDINGS = {
    "LX0609-06-03-05": "已找到完整血常规结果或可核验门诊转抄。",
    "LX0609-06-03-06": "已找到完整尿常规结果或可核验门诊转抄。",
    "LX0609-10-04-01": "已逐周期核对阶段小结或真实交接/转科替代记录，未发现超过30天的缺口。",
    "LX0609-03-01-05": "已结合会诊记录及后续相关病程逐条核对会诊建议，本科室均已具体记录处置措施或注明暂缓、不采纳原因。",
    "LX0609-08-01-05": "已核对出院诊疗经过的具体措施、病情演变及疗效转归，未发现所核查重要事件遗漏。",
    "LX0609-01-01-01": "已确认入院记录在入院后 24 小时内完成。",
    "LX0609-01-02-01": "已确认首次病程记录在入院后 8 小时内完成。",
    "LX0609-04-02-01": "已确认手术记录在手术后 24 小时内完成。",
    "LX0609-09-01-01": "已确认抢救记录在抢救结束后 6 小时内完成。",
    "LX0609-02-01-01": "已确认主治医师首次查房记录在入院后 48 小时内完成。",
    "LX0609-02-01-02": "已确认上级医师首次查房记录在入院后 72 小时内完成。",
    "LX0609-02-01-03": "已核对病情稳定期间的查房记录，未发现超过 3 天的记录缺口。",
    "LX0609-02-01-04": "已核对病重期间的查房记录，未发现超过 2 天的记录缺口。",
    "LX0609-02-01-05": "已核对病危期间的查房记录，未发现应记录日期缺失。",
    "LX0609-04-02-08": "已确认死亡记录填写了具体死亡时间。",
    "LX0609-04-02-09": "已确认死亡记录在实际死亡后24小时内完成。",
    "LX0609-01-02-02": "已确认首次病程中的鉴别诊断围绕第一诊断展开。",
    "LX0609-04-01-04": "已确认术前小结的必填内容记录完整。",
    "LX0609-04-01-05": "已确认术前讨论记录的必填内容记录完整。",
    "LX0609-06-01-02": "已核对 CT/MRI 检查前病程，已记录检查原因。",
    "LX0609-06-01-04": "已确认 CT/MRI 报告结果在出具后 24 小时内记入病程。",
    "LX0609-06-01-05": "已确认 CT/MRI 阳性结果在出具后 24 小时内完成分析记录。",
    "LX0609-06-02-03": "已确认病理检查结果已在手术记录或病程中记录。",
    "LX0609-06-03-03": "已确认细菌培养结果在报告后 24 小时内记入病程。",
    "LX0609-06-03-04": "已确认细菌培养阳性结果在报告后 24 小时内完成分析记录。",
    "LX0609-12-01-01": "已核对入院记录现病史与首次病程记录病例特点，两段内容并非完全相同。",
    "LX0609-12-01-02": "已核对病程记录，未发现相似度达到或超过 70% 的重复记录。",
    "LX0609-10-03-01": "已核对有创操作，操作后均有对应操作记录。",
    "LX0609-01-01-02": "已确认主诉长度及诊断指向符合书写要求。",
    "LX0609-06-02-02": "已确认病理取材情况已有记录（有手术记录时核对手术记录，本次无手术时核对日常病程记录）。",
    "LX0609-03-01-01": "已确认会诊记录具备对应的会诊执行记录。",
    "LX0609-03-01-02": "已核对会诊申请单，会诊目的表述明确。",
    "LX0609-03-01-03": "已核对会诊记录单，会诊意见表述明确。",
    "LX0609-03-01-04": (
        f"{_CONSULTATION_023_BODY_EXTRACTION_NOTE}，已逐条核对执行痕迹，"
        "所有纳入建议均已找到具体执行证据。"
    ),
    "LX0609-04-02-03": "已核对目标恶性肿瘤手术记录，淋巴结处理情况或未处理原因已有记录。",
    "LX0609-04-02-04": "已核对手术记录，未发现植入物信息缺项。",
    "LX0609-05-02-01": "已核对化学治疗记录与医嘱，未发现用药信息不一致。",
    "LX0609-08-01-04": "已核对恶性肿瘤患者出院记录，已记录出院后肿瘤相关治疗或随访计划。",
    "LX0609-05-01-01": "已核对预防性抗菌药物使用时长，符合规定要求。",
    "LX0609-04-01-01": "已确认本次手术具备术前小结。",
    "LX0609-04-02-02": "已确认本次手术具备手术记录。",
    "LX0609-04-02-05": "已核对手术记录签名，签名医师与术者要求相符。",
    "LX0609-04-03-01": "已确认本次手术具备手术安全核查表。",
    "LX0609-11-01-01": "已确认本次手术具备手术知情同意书。",
    "LX0609-11-02-01": "已确认本次麻醉具备麻醉知情同意书。",
    "LX0609-11-02-02": "已核对麻醉知情同意书，签名及签署时间完整。",
    "LX0609-04-04-01": "已确认本次麻醉具备术前、术后访视记录。",
    "LX0609-04-04-02": "已核对麻醉访视记录，填写内容符合要求。",
    "LX0609-04-04-03": "已确认本次麻醉具备麻醉记录单。",
    "LX0609-04-01-02": "已确认本次手术具备术前讨论记录，且术者参加情况符合要求。",
    "LX0609-04-01-03": "已确认四级手术术前已完成多学科讨论。",
    "LX0609-11-03-01": "已确认本次输血具备输血知情同意书。",
    "LX0609-11-03-02": "已核对输血知情同意书，填写及签名完整。",
    "LX0609-07-01-01": "已核对输血前常规检查，所需项目完整。",
    "LX0609-07-01-02": "已确认本次输血具备输血前评估记录。",
    "LX0609-07-02-01": "已确认本次输血具备输血病程记录。",
    "LX0609-07-02-02": "已核对输血病程记录，内容完整且符合要求。",
    "LX0609-07-03-01": "已确认输血后已完成评价记录。",
    "LX0609-07-04-01": "已核对术中输血相关记录，未发现文书间内容不一致。",
    "LX0609-09-02-01": "已确认死亡后 7 天内完成死亡病历讨论记录。",
    "LX0609-04-02-06": "已确认死亡患者具备死亡记录。",
    "LX0609-08-01-01": "已确认出院记录在出院后 24 小时内完成。",
    "LX0609-08-01-02": "已核对出院带药信息，药名、剂量、途径及用药时间记录完整。",
    "LX0609-04-05-01": "已确认术后连续 3 天具备病程记录及术者查房记录。",
    "LX0609-04-05-02": "已确认术后 3 天内具备上级医师查房记录。",
    "LX0609-04-05-03": "已确认本次手术具备术后首次病程记录。",
    "LX0609-08-02-01": "已确认出院前一天或当天具备病程记录。",
    "LX0609-08-02-02": "已确认出院前病程记录了上级医师同意出院意见，或完整记录了自动出院的请示与书面签署过程。",
    "LX0609-04-02-07": "已确认会诊记录在会诊申请后 24 小时内完成。",
    "LX0609-10-01-01": "已核对经治医师变更记录，交接班文书及完成时间符合要求。",
    "LX0609-10-02-01": "已确认转科后 24 小时内完成转入、转出记录。",
    "LX0609-10-02-02": "已确认转科医嘱具备对应的转入、转出记录。",
    "LX0609-12-02-01": "已确认修正或补充诊断时记录了理由及诊断依据。",
}


def _017_high_similarity_compliant_finding(
    facts: Mapping[str, Any],
) -> str:
    """渲染017中超过候选阈值但已通过语义或模板壳核对的结果。"""

    kind = facts.get("failure_kind")
    if kind not in {"copy_semantic_review_passed", "copy_template_shell_only", "copy_duplicate_save_suspected"}:
        return ""
    source_types = facts.get("copy_document_sources")
    record_times = facts.get("copy_document_record_times")
    similarity = facts.get("copy_similarity")
    threshold = facts.get("copy_similarity_threshold")
    if (
        not isinstance(source_types, list)
        or len(source_types) != 2
        or any(
            value not in {"daily_course_record", "senior_course_record"}
            for value in source_types
        )
        or not isinstance(record_times, list)
        or len(record_times) != 2
        or not all(isinstance(value, str) and value for value in record_times)
        or isinstance(similarity, bool)
        or not isinstance(similarity, (int, float))
        or isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or float(similarity) < float(threshold)
    ):
        return ""
    source_labels = {
        "daily_course_record": "日常病程记录",
        "senior_course_record": "上级医师查房记录",
    }
    similarity_percent = f"{round(float(similarity) * 100, 2):g}%"
    threshold_percent = f"{round(float(threshold) * 100, 2):g}%"
    if kind == "copy_duplicate_save_suspected":
        return (
            f"疑点：{source_labels[source_types[0]]}（{record_times[0]}）与"
            f"{source_labels[source_types[1]]}（{record_times[1]}）同日相隔不足 30 分钟，"
            f"全文相似度 {similarity_percent}，疑似同一记录重复保存，未按复制病历判定；"
            "请核实是否存在重复文书。"
        )
    review_statement = (
        "经语义复核确认属于模板或必要重复，未认定为实质复制。"
        if kind == "copy_semantic_review_passed"
        else "经程序核对仅包含通用模板内容，未认定为实质复制。"
    )
    return (
        f"已核对{source_labels[source_types[0]]}（{record_times[0]}）与"
        f"{source_labels[source_types[1]]}（{record_times[1]}）；程序相似度 "
        f"{similarity_percent}，超过候选阈值 {threshold_percent}，"
        f"{review_statement}"
    )


def compliant_customer_finding(
    *,
    rule_id: str,
    criterion_results: Any = (),
    safe_customer_display_facts: Mapping[str, Any] | None = None,
) -> str:
    """只根据规则身份和已校验子结论生成合规短句，供 Envelope 单次生成复用。"""

    if rule_id == "LX0609-01-01-02":
        finding = _lx018_criterion_finding(criterion_results)
        if finding:
            return finding
    if rule_id == "LX0609-12-01-02" and isinstance(safe_customer_display_facts, Mapping):
        finding = _017_high_similarity_compliant_finding(safe_customer_display_facts)
        if finding:
            return finding
    if (
        rule_id == "LX0609-04-01-01"
        and isinstance(safe_customer_display_facts, Mapping)
        and safe_customer_display_facts.get("verification_kind")
        == "surgery_document_present"
        and safe_customer_display_facts.get("target_document") == "presurg_summary"
    ):
        if (
            safe_customer_display_facts.get("surgery_trigger_kind") == "surgery_order"
            and safe_customer_display_facts.get("surgery_order_confirmed") is True
        ):
            return "已发现手术医嘱，术前小结已完整记录。"
        if (
            safe_customer_display_facts.get("surgery_trigger_kind") == "performed_surgery"
            and safe_customer_display_facts.get("performed_surgery_confirmed") is True
        ):
            return "已确认本次实施手术具备术前小结。"
    return _RULE_COMPLIANT_FINDINGS.get(
        rule_id,
        "已完成本质控点核对，未发现违反质控要求的情况。",
    )


def _criterion_value(item: Any, field: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(field)
    value = getattr(item, field, None)
    return getattr(value, "value", value)


def _criterion_medical_analysis(item: Any) -> str:
    """返回已写入受控子结论的完整医学分析。

    页面会负责折叠长文案；结果投影层不能用省略号替换判定依据，否则
    客户端即使展开也无法恢复完整事实。
    """

    value = _criterion_value(item, "medical_analysis")
    if not isinstance(value, str):
        return ""
    text = re.sub(r"\s+", " ", value).strip()
    if not text:
        return ""
    text = re.sub(r"^(?:AI)?医学分析[：:]\s*", "", text)
    text = text.rstrip("。；; ")
    return text


def _lx018_criterion_finding(criterion_results: Any) -> str:
    """把018两个受控子判定压缩为列表中可直接阅读的一句话。"""

    criteria = {}
    for item in criterion_results if isinstance(criterion_results, (tuple, list)) else ():
        criterion_id = _criterion_value(item, "criterion_id")
        if isinstance(criterion_id, str) and criterion_id:
            criteria[criterion_id] = item
    length = criteria.get("chief_complaint_length")
    relation = criteria.get("diagnostic_direction")
    if length is None or relation is None:
        return ""

    length_status = _criterion_value(length, "status")
    length_actual = _criterion_value(length, "actual_value")
    length_text = (
        f"主诉共 {length_actual} 字，符合不超过 20 字要求"
        if length_status == "passed" and isinstance(length_actual, int)
        else f"主诉共 {length_actual} 字，超过 20 字上限"
        if length_status == "failed" and isinstance(length_actual, int)
        else "主诉字数暂无法核对"
    )

    relation_status = _criterion_value(relation, "status")
    relation_value = _criterion_value(relation, "actual_value")
    medical_analysis = _criterion_medical_analysis(relation)
    relation_text = (
        f"第一诊断可导出：{medical_analysis}"
        if relation_status == "passed" and medical_analysis
        else "主诉中的临床线索与入院第一诊断相符，可以导出第一诊断"
        if relation_status == "passed"
        else f"不能据此导出第一诊断：{medical_analysis}"
        if relation_status == "failed" and medical_analysis
        else "主诉与入院第一诊断的方向不一致，不能据此导出第一诊断"
        if relation_status == "failed" and relation_value == "mismatch"
        else "主诉提供的诊断线索不足，不能据此导出第一诊断"
        if relation_status == "failed"
        else "主诉能否支持入院第一诊断暂无法判断"
    )
    return f"{length_text}；{relation_text}。"


def _unknown_criterion_labels(decision: ReducedRuleDecision) -> tuple[str, ...]:
    if not decision.criterion_results:
        return ()
    contract = next(
        (
            item
            for item in load_luxian_0609_rule_contracts()
            if item.rule_id == decision.rule_id
        ),
        None,
    )
    if contract is None:
        return ()
    labels_by_id = {item.criterion_id: item.label for item in contract.criteria}
    return tuple(
        labels_by_id[item.criterion_id]
        for item in decision.criterion_results
        if getattr(item.status, "value", "") == "unknown"
        and item.criterion_id in labels_by_id
    )


def _missing_item_labels(decision: ReducedRuleDecision) -> tuple[str, ...]:
    return _unknown_criterion_labels(decision) or _RULE_MISSING_ITEM_LABELS.get(
        decision.rule_id,
        (),
    )


_TRANSFUSION_FIELD_LABELS = {
    "patient_information": "患者基本信息",
    "diagnosis": "诊断",
    "indication": "输血指征",
    "component": "拟输血成分",
    "risks": "输血风险",
    "alternatives": "替代方案",
    "patient_or_agent_signature": "患者或代理人签名",
    "physician_signature": "医师签名",
    "signed_time": "精确到分钟的签署时间",
    "laboratory_indicator": "输血前检验指标",
    "application_reason": "输血申请理由",
    "risk_history_or_status": "输血风险、既往输血情况或患者当前情况",
    "transfusion_history_or_reaction": "既往输血史或输血反应史",
    "patient_status": "患者当前情况",
    "planned_component": "拟输注血液成分",
    "expected_effect": "预期效果",
    "reason_or_indication": "输血原因或指征",
    "start_and_end_time": "输血开始及结束时间",
    "dose": "输注量",
    "process_observation": "输血过程观察",
    "reaction_and_handling": "输血反应及处理",
    "clinical_effect": "输注效果",
    "effect": "输血效果",
    "components": "血液成分",
    "doses": "输注量",
}
_TRANSFUSION_ITEM_LABELS = {
    "abo": "ABO血型",
    "rh": "Rh血型",
    "antibody_screen": "不规则抗体筛查",
    "hbsag": "乙肝表面抗原",
    "hbsab": "乙肝表面抗体",
    "hbeag": "乙肝e抗原",
    "hbeab": "乙肝e抗体",
    "hbcab": "乙肝核心抗体",
    "hcv": "丙肝抗体",
    "hiv": "艾滋病病毒抗体",
    "syphilis": "梅毒筛查",
    "alt": "谷丙转氨酶",
}
_TRANSFUSION_SOURCE_LABELS = {
    "bloodtrans_record": "输血记录",
    "daily_course_record": "病程记录",
    "surgery_record": "手术记录",
    "anesthesia_record": "麻醉记录",
    "postsurg_firstcourse_record": "术后首次病程记录",
}
_DISCHARGE_MEDICATION_FIELD_LABELS = {
    "drug_name": "药品名称",
    "dose": "用药剂量",
    "route": "给药途径",
    "duration": "用药时间",
}
_ANESTHESIA_VISIT_FIELD_LABELS = {
    "general_condition": "一般情况",
    "brief_history": "简要病史",
    "relevant_examinations": "相关检查",
    "planned_procedure_and_anesthesia": "拟行手术和麻醉方式",
    "anesthesia_indication": "适应证",
    "precautions": "注意事项",
    "preoperative_orders": "术前医嘱",
    "preop_visit_within_24h": "术前24小时内访视",
    "postop_visit_within_24h": "术后24小时内访视",
    "recovery_status": "恢复情况",
    "consciousness_status": "清醒情况",
    "extubation_status": "拔管情况",
    "postoperative_orders": "术后医嘱",
    "special_situations": "特殊情况",
    "anesthetist_signature": "麻醉医师签名",
    "record_time": "记录时间",
}


def _precise_duration_text(total_seconds: int | float) -> str:
    """按原始微秒展示，整数秒沿用旧文案，避免边界被舍成0秒。"""
    if type(total_seconds) is int or (type(total_seconds) is float and total_seconds.is_integer()):
        return _duration_text(int(total_seconds))
    hours, remainder = divmod(round(total_seconds * 1_000_000), 3_600_000_000)
    minutes, micros = divmod(remainder, 60_000_000)
    seconds = f"{micros / 1_000_000:.6f}".rstrip("0").rstrip(".")
    if hours:
        return f"{hours}小时{minutes}分{seconds}秒"
    if minutes:
        return f"{minutes}分{seconds}秒"
    return f"{seconds}秒"


def _duration_text(total_seconds: int) -> str:
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        if seconds:
            return f"{hours}小时{minutes}分{seconds}秒"
        return f"{hours}小时{minutes}分" if minutes else f"{hours}小时"
    if minutes:
        return f"{minutes}分{seconds}秒" if seconds else f"{minutes}分"
    return f"{seconds}秒"


def _format_exact_elapsed_duration(
    *,
    started_at: Any,
    finished_at: Any,
    threshold_hours: Any,
    preserve_microseconds: bool = False,
) -> str:
    """按权威时间展示精确间隔，避免边界超时被小时小数四舍五入掩盖。"""

    if not isinstance(started_at, str) or not isinstance(finished_at, str):
        return ""
    try:
        elapsed = (datetime.fromisoformat(finished_at) - datetime.fromisoformat(started_at)).total_seconds()
        elapsed_seconds = elapsed if preserve_microseconds else ceil(elapsed)
    except (TypeError, ValueError):
        return ""
    if elapsed_seconds < 0:
        return ""
    format_duration = _precise_duration_text if preserve_microseconds else _duration_text
    duration = format_duration(elapsed_seconds)
    if (
        isinstance(threshold_hours, (int, float))
        and not isinstance(threshold_hours, bool)
    ):
        threshold_seconds = round(float(threshold_hours) * 3600)
        if elapsed_seconds > threshold_seconds:
            overdue = format_duration(elapsed_seconds - threshold_seconds)
            duration = f"{duration}（超时{overdue}）"
    return duration


def _pending_discharge_medication_text(facts: Mapping[str, Any]) -> str:
    pending_parts = []
    for item in facts.get("pending_medications", ()):
        field = item["field"]
        field_label = _DISCHARGE_MEDICATION_FIELD_LABELS[field]
        if item["reason"] == "unverified":
            detail = f"{field_label}原文依据无法核实，待人工核对"
        elif field == "dose" and item.get("dose_clue"):
            detail = f"原文提及「{item['dose_clue']}」，但剂量归属不清，无法确定属于哪种药，待人工核对"
        else:
            detail = f"{field_label}归属不清，待人工核对"
        pending_parts.append(f"{item['drug_name']}（原文「{item['quote']}」）：{detail}。")
    names = facts.get("unassessed_drug_names")
    if names:
        pending_parts.append("出院医嘱提到" + "、".join(names) + "，用药详情待核对。")
    return "".join(pending_parts)


def _consultation_disposition_finding_and_evidence(
    facts: Mapping[str, Any],
) -> tuple[str, str] | None:
    """将 LX0609-03-01-05 的两类问题计数与逐篇依据组织为医生可读文案。"""
    if facts.get("failure_kind") != "consultation_disposition_unspecific":
        return None
    doc_issues = facts.get("document_issues")
    generic_cnt = facts.get("generic_feedback_document_count")
    missing_cnt = facts.get("missing_feedback_document_count")
    total_cnt = facts.get("unspecific_document_count")
    if (
        not isinstance(doc_issues, (list, tuple))
        or not doc_issues
        or type(generic_cnt) is not int
        or type(missing_cnt) is not int
        or type(total_cnt) is not int
    ):
        return None

    order_checked = bool(facts.get("order_checked")) or any(
        isinstance(item, Mapping) and item.get("order_checked") is True
        for item in doc_issues
    )
    scope_suffix = "，已同步核对住院医嘱" if order_checked else ""
    if generic_cnt > 0 and missing_cnt > 0:
        finding_head = (
            f"请会诊执行记录处置不具体（共 {total_cnt} 篇{scope_suffix}）："
            f"其中 {generic_cnt} 篇仅写笼统回应，"
            f"{missing_cnt} 篇未记载申请科室处置反馈。"
        )
    elif generic_cnt > 0:
        finding_head = (
            f"请会诊执行记录处置不具体（共 {total_cnt} 篇{scope_suffix}）："
            + (
                "书面仅作笼统回应，且住院有效医嘱中未见完整落实。"
                if order_checked
                else "仅作笼统回应，未逐条说明具体处置。"
            )
        )
    else:
        finding_head = (
            f"请会诊执行记录处置不具体（共 {total_cnt} 篇{scope_suffix}）："
            + (
                "均未记载申请科室处置反馈，且住院有效医嘱中未见完整落实。"
                if order_checked
                else "均未记载申请科室处置反馈。"
            )
        )

    item_lines: list[str] = []
    for item in doc_issues:
        if not isinstance(item, Mapping):
            continue
        idx = item.get("document_index")
        title = str(item.get("document_title") or "请会诊执行记录").strip()
        rec_time = str(item.get("record_time") or "").strip()
        kind = str(item.get("issue_kind") or "missing_feedback")
        kind_label = "仅写笼统回应" if kind == "generic_feedback" else "未记载处置反馈"
        suggestions = [str(s).strip() for s in (item.get("unspecific_suggestions") or ()) if str(s).strip()]
        fb_excerpt = str(item.get("feedback_excerpt") or "").strip()
        gap_reasons = [str(r).strip() for r in (item.get("gap_reasons") or ()) if str(r).strip()]
        matched_orders = [str(n).strip() for n in (item.get("matched_order_notes") or ()) if str(n).strip()]

        head = f"{idx}. {title}" + (f"（{rec_time}）" if rec_time else "") + f"[{kind_label}]"
        detail_parts = []
        if suggestions:
            label = "未完整落实建议" if order_checked else "未具体处置建议"
            detail_parts.append(f"{label}：「" + "；".join(suggestions) + "」")
        if fb_excerpt and kind == "generic_feedback":
            detail_parts.append(f"原文回应：「{fb_excerpt}」")
        if matched_orders:
            detail_parts.append("有效医嘱已见：" + "；".join(matched_orders))
        if gap_reasons:
            detail_parts.append("具体缺漏：" + "；".join(gap_reasons))
        if detail_parts:
            item_lines.append(head + "：" + "；".join(detail_parts))
        else:
            item_lines.append(head)

    finding_details = item_lines[:3]
    if len(item_lines) > 3:
        finding_details.append(f"其余 {total_cnt - 3} 篇同类问题请结合原文核对。")
    elif total_cnt > len(item_lines):
        finding_details.append(f"其余 {total_cnt - len(item_lines)} 篇同类问题请结合原文核对。")
    finding = finding_head + ("\n" + "\n".join(finding_details) if finding_details else "")

    evidence_header = (
        "逐篇核对依据（已结合请会诊执行记录与本次住院有效医嘱核对）："
        if order_checked
        else "逐篇核对依据（仅核对请会诊执行记录，不含后续病程与医嘱）："
    )
    lines = [evidence_header, *item_lines]
    if total_cnt > len(doc_issues):
        lines.append(f"其余 {total_cnt - len(doc_issues)} 篇同类问题请结合原文核对。")
    return finding, "\n".join(lines)


def _discharge_course_judgment_basis(facts: Mapping[str, Any]) -> str:
    """将 LX0609-08-01-05 的受控核对事实组织为分行条理化的判断依据。"""
    if facts.get("verification_kind") != "discharge_course_content":
        return ""
    labels = {"treatment": "具体诊疗措施", "evolution": "病情演变", "outcome": "疗效及转归"}
    checks = [c for c in facts.get("checks", ()) if isinstance(c, Mapping)]
    discharge_doc_ids = {c.get("document_index") for c in checks if c.get("document_index") is not None}
    multi_doc = len(discharge_doc_ids) > 1
    sources = {d["document_index"]: d["source"] for d in facts.get("documents", ()) if isinstance(d, Mapping)}
    # 优先呈现缺失/待复核项及其判断依据，再呈现同文书已核实的依据与遗漏事件。
    order = {"missing": 0, "uncertain": 1, "present": 2}
    ordered_checks = sorted(
        checks,
        key=lambda c: (
            order.get(str(c.get("state") or ""), 3),
            int(c.get("document_index") or 0),
            ("treatment", "evolution", "outcome").index(c["field"]) if c.get("field") in labels else 9,
        ),
    )
    lines: list[str] = []
    for c in ordered_checks:
        label = labels.get(str(c.get("field") or ""), "")
        if not label:
            continue
        prefix = f"第{c['document_index']}份" if multi_doc else ""
        state = str(c.get("state") or "")
        basis = str(c.get("basis") or "").strip().rstrip("。；;")
        excerpt = str(c.get("excerpt") or "").strip()
        if state == "missing":
            detail = basis or "出院记录未见明确描述"
            lines.append(f"- {prefix}{label}（缺失）：{detail}")
        elif state == "uncertain":
            detail = basis or "存在表述冲突，需人工复核"
            lines.append(f"- {prefix}{label}（待复核）：{detail}")
        elif state == "present":
            if basis and excerpt and excerpt not in basis:
                lines.append(f"- {prefix}{label}（已记录）：{basis}（原文：「{excerpt}」）")
            elif excerpt:
                lines.append(f"- {prefix}{label}（已记录）：「{excerpt}」")
            elif basis:
                lines.append(f"- {prefix}{label}（已记录）：{basis}")
            else:
                lines.append(f"- {prefix}{label}（已记录）")
    omitted_event_details: list[str] = []
    for e in facts.get("events", ()):
        if not isinstance(e, Mapping):
            continue
        if any(isinstance(m, Mapping) and m.get("state") == "missing" for m in e.get("matches", ())):
            ev_label = _DISCHARGE_EVENT_LABELS.get(sources.get(e.get("document_index")), "重要住院事件")
            ev_excerpt = str(e.get("excerpt") or "").strip()
            entry = f"{ev_label}（「{ev_excerpt}」）" if ev_excerpt else ev_label
            if entry not in omitted_event_details:
                omitted_event_details.append(entry)
    if omitted_event_details:
        lines.append("- 未提及重要事件：" + "、".join(omitted_event_details))
    return "\n".join(lines)


def critical_value_admin_pending_summary(facts: Mapping[str, Any] | None) -> str | None:
    """当危急值 06-04-01 同时存在已确认超时事件与待复核/缺口项时，为管理员视图生成补充说明（不写入医生 findings）。"""

    if not isinstance(facts, Mapping):
        return None
    event_results = facts.get("event_results")
    if not isinstance(event_results, list):
        return None
    verification_kind = str(facts.get("verification_kind") or "").strip()
    is_presence_check = verification_kind == "critical_value_disposition_presence_check"
    allow_legacy_unhandled = not verification_kind or is_presence_check
    has_confirmed = any(
        isinstance(item, Mapping)
        and (
            item.get("event_status") == "non_compliant"
            or item.get("outcome") == "overdue"
            or (
                allow_legacy_unhandled
                and item.get("event_status") is None
                and item.get("outcome") == "unhandled"
            )
            or (is_presence_check and item.get("outcome") == "unhandled")
        )
        for item in event_results
    )
    if not has_confirmed:
        return None

    def _item_names(item: Mapping[str, Any]) -> str:
        return "、".join(str(name) for name in item.get("critical_item_names", ()) if name) or "危急值项目"

    pending_parts: list[str] = []
    for item in event_results:
        if not isinstance(item, Mapping):
            continue
        outcome = str(item.get("outcome") or "")
        ev_status = item.get("event_status")
        if (
            ev_status in {"compliant", "not_applicable", "non_compliant"}
            or outcome in {"timely", "handled", "window_not_mature", "overdue"}
            or (is_presence_check and outcome == "unhandled")
        ):
            continue
        names = _item_names(item)
        rep = str(item.get("report_time") or "").strip()
        rep_note = f"（报告时间 {rep}）" if rep else ""
        if outcome == "late_disposition_unconfirmed":
            raw_h = item.get("interval_hours")
            try:
                h_str = f"{float(raw_h):g} 小时" if raw_h is not None else "超过 6 小时"
            except (TypeError, ValueError):
                h_str = "超过 6 小时"
            disp = str(item.get("disposition_time") or "").strip()
            disp_note = f"处置时间 {disp}，" if disp else ""
            pending_parts.append(
                f"{names}{rep_note}{disp_note}已见处置距报告 {h_str}，首次有效处置时间未确认，本次材料中未见 6 小时内的处置记录，请复核"
            )
        elif outcome == "unperformed_only":
            pending_parts.append(
                f"{names}{rep_note}：已见未实施或计划性记录，本次材料中未见实际有效处置记录，请核实"
            )
        elif outcome == "extraction_failed":
            pending_parts.append(f"{names}{rep_note}的处置记录解析失败，请核查")
        elif outcome in {"unhandled", "record_unconfirmed"}:
            pending_parts.append(
                f"{names}{rep_note}：本次材料中未见有效处置记录，请核实"
            )
        elif outcome in {"association_failed", "key_conflict"}:
            pending_parts.append(
                f"{names}{rep_note}存在处置记录归属或关键标识冲突，尚未唯一确认"
            )
        elif outcome == "authoritative_time_conflict":
            pending_parts.append(f"{names}{rep_note}的处置时间早于报告时间，暂无法核对")
        elif outcome == "authoritative_time_missing":
            pending_parts.append(f"{names}{rep_note}的处置时间缺失或无法解析，暂无法核对")
        elif ev_status == "data_gap":
            pending_parts.append(f"{names}{rep_note}：本次材料尚待核对处置记录，请核实")

    gaps = facts.get("report_time_gaps")
    if isinstance(gaps, list):
        for gap in gaps:
            if not isinstance(gap, Mapping):
                continue
            names = _item_names(gap)
            issue = str(gap.get("issue") or "")
            if issue == "critical_flag_conflict":
                pending_parts.append(f"{names}的危急值标志冲突")
            elif issue == "authoritative_time_conflict":
                pending_parts.append(f"{names}的报告时间字段冲突")
            else:
                pending_parts.append(f"{names}的报告时间缺失或无法解析")

    if not pending_parts:
        return None
    return "另有待复核项：" + "；".join(pending_parts) + "。"


_CRITICAL_VALUE_OVERDUE_SUGGESTION = (
    "请核实危急值首次有效处置超过 6 小时的原因，及时规范危急值报告后处置流程。"
)
_CRITICAL_VALUE_GAP_SUGGESTION_MARKERS = (
    "报告时间",
    "时间缺口",
    "标志冲突",
    "字段冲突",
    "缺失或无法解析",
    "未确认",
    "请复核",
    "待复核",
    "6 小时内的处置记录",
)


def _is_lx0609_060401_non_compliant_item(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    rule_id = str(
        item.get("rule_id") or item.get("rule_code") or item.get("qc_point_id") or ""
    ).strip().upper()
    if rule_id != "LX0609-06-04-01":
        return False
    status = str(
        item.get("status")
        or item.get("result_status")
        or item.get("canonical_status")
        or item.get("display_status")
        or ""
    ).strip().lower()
    return status == "non_compliant"


def _filter_confirmed_critical_value_facts(facts: Mapping[str, Any], *, outcome: str = "overdue") -> tuple[dict[str, Any], bool, bool]:
    copied = dict(facts)
    copied.pop("report_time_gaps", None)
    copied.pop("course_records", None)
    raw_events = copied.get("event_results")
    if not isinstance(raw_events, list):
        return copied, False, False
    confirmed_events = [
        dict(ev)
        for ev in raw_events
        if isinstance(ev, Mapping)
        and (
            ev.get("event_status") == "non_compliant"
            or (ev.get("event_status") is None and ev.get("outcome") == outcome)
        )
    ]
    copied["event_results"] = confirmed_events
    if confirmed_events:
        names: list[str] = []
        flags: list[str] = []
        report_times: list[str] = []
        disposition_times: list[str] = []
        intervals: list[Any] = []
        for ev in confirmed_events:
            ev_names = [str(n or "").strip() for n in (ev.get("critical_item_names") or ())]
            ev_flags = [str(f or "").strip() for f in (ev.get("critical_flags") or ())]
            for idx, item_name in enumerate(ev_names):
                if item_name and item_name not in names:
                    names.append(item_name)
                    if idx < len(ev_flags) and ev_flags[idx]:
                        flags.append(ev_flags[idx])
            rep = str(ev.get("report_time") or "").strip()
            if rep and rep not in report_times:
                report_times.append(rep)
            disp = str(ev.get("disposition_time") or "").strip()
            if disp and disp not in disposition_times:
                disposition_times.append(disp)
            if ev.get("interval_hours") is not None:
                intervals.append(ev.get("interval_hours"))
        copied["critical_value_items"] = names
        if "critical_item_names" in copied:
            copied["critical_item_names"] = names
        if "critical_flags" in copied and len(flags) == len(names):
            copied["critical_flags"] = flags
        copied["report_times"] = report_times
        copied["disposition_times"] = disposition_times
        copied["actual_interval_hours"] = intervals
    return copied, True, bool(confirmed_events)


def _append_admin_pending_summary(text: Any, pending_summary: str) -> Any:
    if not isinstance(text, str):
        return text
    stripped = text.strip()
    if not stripped:
        return pending_summary
    if pending_summary in stripped or "另有待复核项：" in stripped:
        return text
    if stripped[-1] in "。；;！？!":
        return f"{stripped}{pending_summary}"
    return f"{stripped}。{pending_summary}"


def project_critical_value_item_for_role(
    item: Any, *, role: Literal["doctor", "admin"]
) -> Any:
    """危急值 06-04-01 第四层单一权威结构化角色投影入口；先过滤结构化事件再重渲染文本。"""

    if role not in {"doctor", "admin"}:
        raise ValueError(f"unsupported role: {role!r}")
    if not _is_lx0609_060401_non_compliant_item(item):
        return dict(item) if isinstance(item, Mapping) else item

    projected = dict(item)
    if role == "admin":
        facts = (
            projected.get("customer_display_facts")
            if isinstance(projected.get("customer_display_facts"), Mapping)
            else projected.get("display_facts")
            if isinstance(projected.get("display_facts"), Mapping)
            else projected.get("decision_facts")
            if isinstance(projected.get("decision_facts"), Mapping)
            else None
        )
        pending_summary = critical_value_admin_pending_summary(facts)
        if not pending_summary:
            return projected
        projected["admin_pending_summary"] = pending_summary
        for text_key in ("findings", "conclusion", "customer_conclusion"):
            if text_key in projected or text_key in ("findings", "conclusion"):
                projected[text_key] = _append_admin_pending_summary(
                    projected.get(text_key, ""),
                    pending_summary,
                )
        return projected

    projected.pop("admin_pending_summary", None)
    has_event_facts = False
    has_confirmed = False
    for facts_key in ("customer_display_facts", "display_facts", "decision_facts"):
        raw_facts = projected.get(facts_key)
        if isinstance(raw_facts, Mapping):
            filtered, saw_events, saw_confirmed = _filter_confirmed_critical_value_facts(
                raw_facts
            )
            has_event_facts = has_event_facts or saw_events
            has_confirmed = has_confirmed or saw_confirmed
            projected[facts_key] = filtered

    if has_event_facts and has_confirmed:
        effective_facts = (
            projected.get("customer_display_facts")
            if isinstance(projected.get("customer_display_facts"), Mapping)
            else projected.get("display_facts")
            if isinstance(projected.get("display_facts"), Mapping)
            else projected.get("decision_facts")
            if isinstance(projected.get("decision_facts"), Mapping)
            else None
        )
        if isinstance(effective_facts, Mapping):
            recomputed_finding = customer_finding_from_controlled_facts(
                rule_id="LX0609-06-04-01",
                facts=effective_facts,
                status="non_compliant",
            )
            for text_key in (
                "findings",
                "conclusion",
                "customer_conclusion",
                "customer_findings_text",
            ):
                if text_key in projected or text_key in ("findings", "conclusion"):
                    projected[text_key] = recomputed_finding

    for sug_key in ("suggestion", "customer_suggestion", "customer_suggestion_text"):
        raw_sug = projected.get(sug_key)
        if isinstance(raw_sug, str) and any(
            marker in raw_sug for marker in _CRITICAL_VALUE_GAP_SUGGESTION_MARKERS
        ):
            projected[sug_key] = _CRITICAL_VALUE_OVERDUE_SUGGESTION
    return projected


def _confirmed_display_facts(rule_id: str, facts: Mapping[str, Any]) -> dict[str, Any] | None:
    """只筛选已记录的确定问题。没有混合信息的历史条目沿用原文。"""
    kind = facts.get("verification_kind")
    filtered = dict(facts)
    if rule_id == "LX0609-04-02-01" and "event_results" in facts:
        filtered["event_results"] = [item for item in facts["event_results"] if item["outcome"] == "overdue"]
    elif rule_id == "LX0609-08-01-05" and kind == "discharge_course_content":
        checks = [check for check in facts["checks"] if check["state"] == "missing"]
        events = []
        for event in facts["events"]:
            matches = [match for match in event["matches"] if match["state"] == "missing"]
            if matches:
                events.append({**event, "matches": matches})
        if not checks and not events:
            return None
        sources = {event["document_index"] for event in events}
        filtered.update(checks=checks, events=events, documents=[
            doc for doc in facts.get("documents", ())
            if doc["source"] == "discharge_record" or doc["document_index"] in sources
        ])
        filtered.pop("review", None)
    elif rule_id == "LX0609-08-01-02" and kind == "discharge_medication_completeness_check":
        if not any(facts.get(key) for key in ("missing_fields", "missing_drug_names", "medication_issues")):
            return None
        filtered.pop("pending_medications", None)
        filtered.pop("unassessed_drug_names", None)
    elif rule_id == "LX0609-05-02-01" and kind == "chemotherapy_order_course_comparison":
        fields = {name: state for name, state in facts["field_results"].items() if state == "mismatched"}
        if not fields:
            return None
        filtered["field_results"] = fields
        filtered.pop("unresolved_event_count", None)
        filtered.pop("unknown_time_event_count", None)
    elif rule_id == "LX0609-09-01-01" and facts.get("rescue_events"):
        filtered["rescue_events"] = [e for e in facts["rescue_events"] if e["event_state"] == "late"]
    elif rule_id == "LX0609-09-01-02" and facts.get("rescue_content_events"):
        filtered.update(unknown_fields=[], failure_kind="", rescue_content_events=[
            {**event, "unknown_fields": [], "field_facts": {
                name: atom for name, atom in event["field_facts"].items()
                if name in event["missing_fields"]
            }}
            for event in facts["rescue_content_events"] if event.get("missing_fields")
        ])
    elif rule_id == "LX0609-06-04-02" and facts.get("event_results"):
        filtered, _, confirmed = _filter_confirmed_critical_value_facts(facts, outcome="unhandled")
        if not confirmed:
            return None
    elif facts.get("event_results") and any("event_status" in event for event in facts["event_results"]):
        # 已保存的事件判定是唯一依据。保留原编号，供医嘱和文书坐标反查，不能按列表顺序重排。
        issues = [e for e in facts["event_results"] if e.get("event_status") == "non_compliant"]
        if len(issues) < len(facts["event_results"]):
            filtered.update(event_results=issues, event_count=len(issues))
        if "order_results" in facts:
            positions = {e["event_position"] for e in issues}
            filtered["order_results"] = [
                order for order in facts["order_results"]
                if order["event_position"] in positions and order["status"] == "non_compliant"
            ]
    return filtered if filtered != facts else None


def _trim_bound_order_evidence(row: dict, orders: list, issues: list) -> None:
    """按保存时的引用位置保留可独立归属的依据。未编号、跨事件共用的摘要只在管理端保留。"""
    selected: set[int] = set()
    excluded: set[int] = set()
    for order in orders:
        refs = selected if order in issues else excluded
        refs.update(order.get("order_reference_positions", ()))
        refs.update(location["reference_position"] for location in order.get("course_locations", ()))
    selected.difference_update(excluded)
    for key in ("evidence", "customer_evidence", "evidence_items", "evidence_refs"):
        if isinstance(row.get(key), list):
            row[key] = [
                record for record in row[key]
                if isinstance(record, Mapping)
                and (positions := record.get("decision_reference_positions"))
                and isinstance(positions, list)
                and all(type(pos) is int and pos in selected for pos in positions)
            ]


def _trim_mixed_event_excerpts(row: dict, events: list, issues: list) -> None:
    """仅裁剪已绑定依据。无法区分同刻的多条记录时不展示摘录，不另做临床关联。"""
    from collections import Counter

    def times(event):
        return {str(event[field]) for field in (
            "document_completion_time", "record_time", "order_time", "report_time", "response_record_time"
        ) if event.get(field)}

    occurrences = Counter(time for event in events for time in times(event))
    selected = {time for event in issues for time in times(event) if occurrences[time] == 1}
    for key in ("evidence", "customer_evidence", "evidence_items", "evidence_refs"):
        if not isinstance(row.get(key), list):
            continue
        records = [e for e in row[key] if isinstance(e, Mapping)]
        counts = Counter(str(e.get("record_time") or "") for e in records)
        row[key] = [e for e in records if str(e.get("record_time")) in selected
                    and counts[str(e["record_time"])] == 1]


def project_saved_item_for_role(item: Any, *, role: Literal["doctor", "admin"]) -> Any:
    """同一已保存问题可含未决证据；仅投影本角色所需的片段，不修改结论、计数或保存对象。"""
    row = project_critical_value_item_for_role(item, role=role)
    if role != "doctor" or not isinstance(row, dict):
        return row
    row.pop("data_gap_details", None)
    if row.get("data_gap_subcode") is not None:
        row.pop("data_gap_subcode", None)
    rule_id = row.get("rule_id") or row.get("rule_code") or row.get("qc_point_id")
    if rule_id == "LX0609-06-04-01":
        return row
    text = ""
    for key in ("customer_display_facts", "display_facts", "decision_facts"):
        facts = row.get(key)
        if not isinstance(facts, Mapping):
            continue
        try:
            filtered = _confirmed_display_facts(rule_id, facts)
            if filtered is None:
                continue
            row[key] = filtered
            if "order_results" in filtered:
                _trim_bound_order_evidence(row, facts["order_results"], filtered["order_results"])
            else:
                for events_key in ("rescue_events", "rescue_content_events", "event_results"):
                    events, issues = facts.get(events_key), filtered.get(events_key)
                    if isinstance(events, list) and isinstance(issues, list) and len(issues) < len(events):
                        _trim_mixed_event_excerpts(row, events, issues)
            # 抢救主文案已描述选定的超时或缺失，按原样交付。
            if rule_id not in ("LX0609-09-01-01", "LX0609-09-01-02"):
                handbook = handbook_customer_message(rule_id=rule_id, status="non_compliant", facts=filtered)
                text = text or (handbook[0] if handbook else customer_finding_from_controlled_facts(
                    rule_id=rule_id, facts=filtered, status="non_compliant"
                ))
        except (AttributeError, KeyError, TypeError, ValueError):
            # 老版本可能没有当前结构。仍保留已存的确定问题，不把未校验字段展示给医生。
            row.pop(key, None)
            text = text or "该项存在已确认的问题，请核对原始记录。"
    if text:
        for key in ("findings", "conclusion", "customer_conclusion", "customer_findings_text", "text"):
            if key in row:
                row[key] = text
    return row


def _format_critical_interval_hours(raw_val: Any) -> str:
    try:
        num = float(raw_val)
        return f"{num:g}"
    except (TypeError, ValueError):
        return str(raw_val)


def _field_labels(facts: Mapping[str, Any], key: str, mapping: Mapping[str, str]) -> str:
    values = facts.get(key)
    if not isinstance(values, list):
        return ""
    return "、".join(mapping[value] for value in values if value in mapping)


def _joined_values(facts: Mapping[str, Any], key: str) -> str:
    values = facts.get(key)
    return "、".join(str(value) for value in values) if isinstance(values, list) else ""


def _timeliness_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    basic_timeliness_labels = {
        "LX0609-01-01-01": ("入院记录", "入院后", "入院时间"),
        "LX0609-01-02-01": ("首次病程记录", "入院后", "入院时间"),
        "LX0609-09-01-01": ("抢救记录", "抢救结束后", "抢救结束时间"),
        "LX0609-02-01-01": ("主治医师及以上首次查房记录", "入院后", "入院时间"),
        "LX0609-02-01-02": ("上级医师首次查房记录", "入院后", "入院时间"),
    }

    if (
        rule_id in basic_timeliness_labels
        and kind == "timeliness_requirement_not_met"
        and facts.get("timeliness_state") == "late"
    ):
        anchor_time = facts.get("anchor_time")
        observed_time = facts.get("observed_time")
        threshold_hours = facts.get("threshold_hours")
        elapsed_hours = facts.get("elapsed_hours")
        overdue_hours = facts.get("overdue_hours")
        if (
            isinstance(anchor_time, str)
            and anchor_time
            and isinstance(observed_time, str)
            and observed_time
            and isinstance(threshold_hours, int)
            and isinstance(elapsed_hours, (int, float))
            and isinstance(overdue_hours, (int, float))
        ):
            document_label, relation_label, anchor_label = basic_timeliness_labels[
                rule_id
            ]
            observed_label = "提交时间" if facts.get("observed_time_basis") == "submit" else "记录时间"
            return (
                f"{document_label}于{relation_label} {elapsed_hours:g} 小时完成"
                f"（{anchor_label} {anchor_time}；{observed_label} {observed_time}），"
                f"超过 {threshold_hours} 小时要求 {overdue_hours:g} 小时。"
            )

    if (
        rule_id in basic_timeliness_labels
        and kind == "timeliness_requirement_not_met"
        and facts.get("timeliness_state") == "missing"
        and isinstance(facts.get("anchor_time"), str)
        and isinstance(facts.get("threshold_hours"), int)
        and not facts.get("document_content_state")
    ):
        document_label, relation_label, anchor_label = basic_timeliness_labels[rule_id]
        return (
            f"未找到{document_label}（{anchor_label} {facts['anchor_time']}；"
            f"要求{relation_label} {facts['threshold_hours']} 小时内完成）。"
        )

    if rule_id == "LX0609-02-01-04" and kind == "severity_course_gap_exceeded":
        gap_days = facts.get("gap_days")
        threshold_days = facts.get("threshold_days")
        if isinstance(gap_days, int) and isinstance(threshold_days, int):
            return (
                f"病重期间（{facts.get('anchor_date')} 起）{facts.get('gap_start_date')} 至 "
                f"{facts.get('gap_end_date')} 连续 {gap_days} 天无病程记录，"
                f"超过病重患者每 {threshold_days} 天至少记录一次的要求。"
            )

    if rule_id == "LX0609-01-01-01":
        if (
            kind == "timeliness_requirement_not_met"
            and facts.get("target_document") == "admission_record"
            and facts.get("timeliness_state") == "missing"
            and facts.get("threshold_hours") == 24
            and facts.get("document_content_state") == "blank_or_placeholder"
        ):
            return "已检到入院记录，但未发现可核验的有效文书内容。"
        conflict_seconds = facts.get("time_conflict_seconds")
        if (
            kind == "evidence_time_conflict"
            and facts.get("target_document") == "admission_record"
            and facts.get("timeliness_state") == "before"
            and type(conflict_seconds) is int
            and conflict_seconds > 0
        ):
            return (
                "入院记录时间早于权威入院时间"
                f"{_duration_text(conflict_seconds)}，时间顺序存在冲突，"
                "暂无法判断是否在入院后24小时内完成。"
            )
        return ""
    return ""


def _stable_course_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if kind == "course_interval_capacity_exceeded":
        horizon = facts["horizon_lower_bound_time"]
        horizon_label = (
            f"评价截止日期{horizon[:10]}当日零点（保守下界）"
            if facts["horizon_precision"] == "date"
            else f"评价截止时间{horizon}"
        )
        return (
            f"入院时间{facts['admission_time']}至{horizon_label}，"
            f"已确认{facts['known_record_count']}个查房时间点，另有{facts['missing_time_count']}份缺少时间。"
            f"按72小时上限，补足已知时间区间至少还需{facts['minimum_required_records']}份查房记录；"
            "即使将缺时间记录全部放在最有利的位置，仍至少存在一处超过72小时的查房间隔。"
            "具体超期间隔位置尚不能确定，请核对缺时间文书。"
        )
    start_source = facts.get("interval_start_source")
    end_source = facts.get("interval_end_source")
    start_time = facts.get("interval_start_time")
    threshold_hours = facts.get("threshold_hours")
    if (
        kind == "course_record_interval_over_72h"
        and end_source == "evaluation_context.horizon"
        and isinstance(start_time, str)
        and threshold_hours == 72
        and facts.get("interval_end_precision") == "date"
        and isinstance(facts.get("interval_end_date"), str)
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", facts["interval_end_date"])
    ):
        if start_source in {"inpat_registration", "admission_record"}:
            return (
                f"权威入院时间（{start_time}）至评价截止日期（{facts['interval_end_date']}）"
                "已确认超过72小时要求；期间未见有效查房。"
            )
        if start_source not in {"daily_course_record", "senior_course_record"}:
            return ""
        return (
            f"最后一次查房（{start_time}）至评价截止日期（{facts['interval_end_date']}）"
            "已确认超过72小时要求。"
        )
    if (
        kind == "course_record_interval_over_72h"
        and end_source == "evaluation_context.horizon"
        and start_source
        in {"daily_course_record", "senior_course_record", "inpat_registration", "admission_record"}
        and isinstance(start_time, str)
        and isinstance(facts.get("interval_end_time"), str)
        and threshold_hours == 72
        and type(facts.get("interval_seconds")) in {int, float}
        and type(facts.get("overdue_seconds")) in {int, float}
        and facts["interval_seconds"] > 72 * 3600
        and facts["overdue_seconds"] == facts["interval_seconds"] - 72 * 3600
    ):
        start_label = "权威入院时间" if start_source in {"inpat_registration", "admission_record"} else "最后一次查房"
        no_rounds = "；期间未见有效查房" if start_source in {"inpat_registration", "admission_record"} else ""
        return (
            f"{start_label}（{start_time}）至评价截止时间（{facts['interval_end_time']}）间隔"
            f"{_precise_duration_text(facts['interval_seconds'])}，超过72小时要求"
            f"{_precise_duration_text(facts['overdue_seconds'])}{no_rounds}。"
        )
    if (
        kind == "course_record_interval_over_72h"
        and start_source in {"inpat_registration", "admission_record"}
        and end_source in {"daily_course_record", "senior_course_record"}
        and isinstance(start_time, str)
        and isinstance(facts.get("interval_end_time"), str)
        and threshold_hours == 72
        and type(facts.get("interval_seconds")) in {int, float}
        and type(facts.get("overdue_seconds")) in {int, float}
        and facts["interval_seconds"] > 72 * 3600
        and facts["overdue_seconds"] == facts["interval_seconds"] - 72 * 3600
    ):
        return (
            f"权威入院时间（{start_time}）至首次查房（{facts['interval_end_time']}）间隔"
            f"{_precise_duration_text(facts['interval_seconds'])}，超过72小时要求"
            f"{_precise_duration_text(facts['overdue_seconds'])}。"
        )
    start_position = facts.get("interval_start_position")
    end_position = facts.get("interval_end_position")
    record_count = facts.get("record_count")
    interval_seconds = facts.get("interval_seconds")
    overdue_seconds = facts.get("overdue_seconds")
    if (
        kind != "course_record_interval_over_72h"
        or start_source not in {"daily_course_record", "senior_course_record"}
        or end_source not in {"daily_course_record", "senior_course_record"}
        or not all(
            type(value) is int
            for value in (
                start_position,
                end_position,
                record_count,
            )
        )
        or not isinstance(facts.get("interval_start_time"), str)
        or not isinstance(facts.get("interval_end_time"), str)
        or facts.get("threshold_hours") != 72
        or type(interval_seconds) not in {int, float}
        or type(overdue_seconds) not in {int, float}
        or interval_seconds <= 72 * 3600
        or overdue_seconds != interval_seconds - 72 * 3600
    ):
        return ""
    return (
        f"共识别{record_count}次有效查房记录；"
        f"第{start_position}次查房（{facts['interval_start_time']}）至"
        f"第{end_position}次查房（{facts['interval_end_time']}）间隔"
        f"{_precise_duration_text(interval_seconds)}，超过72小时要求"
        f"{_precise_duration_text(overdue_seconds)}。"
    )


def _critical_course_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    change_events = facts.get("change_events")
    event_rows = change_events if isinstance(change_events, list) else []
    if kind == "critical_change_course_timely":
        return (
            f"已核对 {len(event_rows)} 个明确病情变化事件；"
            "均在变化后 24 小时内找到对应病程记录。"
        )
    if kind == "critical_change_course_not_timely":
        unmet = facts.get("unmet_events")
        first = unmet[0] if isinstance(unmet, list) and unmet else {}
        if isinstance(first, Mapping):
            category_labels = {
                "subjective": "症状变化", "objective": "体征变化",
                "exam_lab": "检查检验变化", "complication": "并发症或合并症变化",
                "special_state": "特殊状态变化",
            }
            label = category_labels.get(str(first.get("change_category") or ""), "病情变化")
            return (
                f"{label}发生于 {first.get('event_time') or '时间待核对'}，"
                f"截至 24 小时阈值 {first.get('deadline_time') or '待核对'}"
                "未找到对应病程记录。"
            )
    if kind == "critical_change_time_unavailable":
        return "已识别可能的病情变化，但缺少可核验的变化发生时间，暂无法核对 24 小时内记录要求。"
    if kind == "critical_change_course_association_failed":
        return "已识别明确病情变化，但无法确认其与对应病程记录的关联关系，暂无法核对 24 小时内记录要求。"
    if kind == "critical_change_window_not_mature":
        return (
            f"病情变化发生于 {facts.get('event_time') or '时间待核对'}，"
            f"截至评价终点尚未满 24 小时（截止 {facts.get('deadline_time') or '待核对'}），"
            "本次暂不判定为质控问题。"
        )
    required_values = facts.get("required_dates")
    required_dates = (
        [str(value) for value in required_values]
        if isinstance(required_values, list)
        else []
    )
    covered_values = facts.get("covered_dates")
    covered_dates = (
        [str(value) for value in covered_values]
        if isinstance(covered_values, list)
        else []
    )
    date_scope = (
        required_dates[0]
        if len(required_dates) == 1
        else f"{required_dates[0]} 至 {required_dates[-1]}"
        if required_dates
        else "日期暂缺"
    )
    required_count = len(required_dates)
    covered_count = len(covered_dates)
    scope_note = "本阶段仅核对病危期间每日病程。"
    if kind == "critical_daily_record_coverage_satisfied":
        return (
            f"病危观察期 {date_scope}，共 {required_count} 天；"
            f"每日病程 {covered_count}/{required_count} 天，记录完整。{scope_note}"
        )
    if kind == "critical_daily_record_missing":
        missing_values = facts.get("missing_dates")
        missing_dates = (
            [str(value) for value in missing_values]
            if isinstance(missing_values, list)
            else []
        )
        missing_text = "、".join(missing_dates) or "未明确日期"
        return (
            f"病危观察期 {date_scope}，共 {required_count} 天；"
            f"每日病程已记录 {covered_count}/{required_count} 天，"
            f"缺少 {missing_text}。{scope_note}"
        )
    return ""


def _consultation_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id == "LX0609-03-01-01":
        if kind == "consultation_order_execution_record_check":
            count_keys = (
                "executed_order_count",
                "matched_order_count",
                "missing_order_count",
                "unresolved_order_count",
                "not_yet_due_order_count",
            )
            if any(
                type(facts.get(key)) is not int or not 0 <= facts[key] <= 100
                for key in count_keys
            ):
                return ""
            executed_cnt = facts["executed_order_count"]
            matched_cnt = facts["matched_order_count"]
            missing_cnt = facts["missing_order_count"]
            unresolved_cnt = facts["unresolved_order_count"]
            pending_cnt = facts["not_yet_due_order_count"]
            if executed_cnt == 0:
                if unresolved_cnt:
                    return f"发现{unresolved_cnt}条执行状态未确认的会诊医嘱，暂时无法完成请会诊执行记录存在性核对。"
                return "本次住院未见已执行的有效会诊医嘱，本项不适用。"
            parts = [f"共核对{executed_cnt}条已执行会诊医嘱：{matched_cnt}条已匹配对应请会诊执行记录"]
            if missing_cnt:
                parts.append(f"{missing_cnt}条未见对应请会诊执行记录")
            if unresolved_cnt:
                parts.append(f"{unresolved_cnt}条对应关系待核实")
            if pending_cnt:
                parts.append(f"{pending_cnt}条尚未到评价时点")
            return "，".join(parts) + "。"
        if kind == "consultation_execution_relation_check":
            count_keys = (
                "completed_opinion_episode_count",
                "recommendation_count",
                "specific_execution_count",
                "generic_execution_count",
                "missing_execution_count",
            )
            if any(
                type(facts.get(key)) is not int or not 0 <= facts[key] <= 100
                for key in count_keys
            ):
                return ""
            action_labels = {
                "medication": "用药类",
                "test": "检查类",
                "procedure": "操作处置类",
                "transfer": "转诊转科类",
                "monitoring": "监测类",
                "other": "其他",
            }
            recommendation_results = facts.get("recommendation_results")
            if not isinstance(recommendation_results, list):
                return ""
            missing_labels: list[str] = []
            for item in recommendation_results:
                if (
                    not isinstance(item, Mapping)
                    or set(item)
                    != {
                        "episode_index",
                        "recommendation_index",
                        "action_type",
                        "execution_state",
                    }
                    or type(item.get("episode_index")) is not int
                    or not 1 <= item["episode_index"] <= 100
                    or type(item.get("recommendation_index")) is not int
                    or not 1 <= item["recommendation_index"] <= 100
                    or item.get("action_type") not in action_labels
                    or item.get("execution_state")
                    not in {"specific", "generic", "missing", "unknown"}
                ):
                    return ""
                if item["execution_state"] == "missing":
                    missing_labels.append(
                        f"第{item['episode_index']}次会诊的"
                        f"{action_labels[item['action_type']]}建议"
                    )
            if len(recommendation_results) != facts["recommendation_count"]:
                return ""
            if len(missing_labels) != facts["missing_execution_count"]:
                return ""
            unknown_count = facts["recommendation_count"] - sum(
                facts[key]
                for key in (
                    "specific_execution_count",
                    "generic_execution_count",
                    "missing_execution_count",
                )
            )
            if unknown_count < 0:
                return ""
            if facts["recommendation_count"] == 0 and facts.get("relation_state") in {
                "source_incomplete", "association_unresolved"
            }:
                return (
                    f"已识别{facts['completed_opinion_episode_count']}次会诊，"
                    "但资料或对应关系不足，尚无法完成建议及执行情况核对。"
                )
            result_parts = [
                f"{facts['specific_execution_count']}条已找到明确执行记录"
            ]
            if facts["generic_execution_count"]:
                result_parts.append(
                    f"{facts['generic_execution_count']}条找到笼统执行痕迹"
                )
            result_parts.append(
                f"{facts['missing_execution_count']}条未找到对应执行记录"
            )
            if unknown_count:
                result_parts.append(f"另有{unknown_count}条暂无法判断")
            finding = (
                f"共核对{facts['completed_opinion_episode_count']}次已完成会诊的"
                f"{facts['recommendation_count']}条建议："
                f"{'，'.join(result_parts)}。"
            )
            if missing_labels:
                finding += f"未闭环：{'、'.join(missing_labels)}。"
            return finding
        state = str(facts.get("execution_record_state") or "")
        if state == "未发现执行记录":
            return "已找到会诊意见，但未发现对应的请会诊执行记录。"
        if state == "已发现明确执行记录":
            return "已找到会诊意见及对应的明确执行记录。"

    if rule_id in {"LX0609-03-01-02", "LX0609-03-01-03"}:
        semantic_kind = (
            "consultation_application_quality_check"
            if rule_id == "LX0609-03-01-02"
            else "consultation_opinion_quality_check"
        )
        semantic_state = str(facts.get("semantic_state") or "")
        episode_count = facts.get("episode_count")
        if (
            kind == semantic_kind
            and type(episode_count) is int
            and 1 <= episode_count <= 100
            and semantic_state in {"clear", "vague", "mixed"}
        ):
            episode_results = facts.get("episode_results")
            if isinstance(episode_results, list):
                issue_labels: list[str] = []
                clear_count = unknown_count = 0
                is_application = rule_id == "LX0609-03-01-02"
                issue_state_labels = (
                    {
                        "vague": "目的不明确",
                        "missing": "未说明具体会诊目的",
                    }
                    if is_application
                    else {
                        "vague": "意见不明确",
                        "missing": "未记录明确会诊意见",
                    }
                )
                expected_title = "会诊申请单" if is_application else "会诊记录单"
                for item in episode_results:
                    if not isinstance(item, Mapping):
                        return ""
                    state = str(item.get("semantic_state") or "")
                    if state == "clear":
                        clear_count += 1
                        continue
                    if state == "unknown":
                        unknown_count += 1
                        continue
                    label = issue_state_labels.get(state)
                    if label is None:
                        return ""
                    episode_index = item.get("episode_index")
                    record_time = str(item.get("record_time") or "")
                    if re.fullmatch(
                        r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2})?",
                        record_time,
                    ) is None:
                        record_time = ""
                    document_title = (
                        expected_title
                        if item.get("document_title") == expected_title
                        else ""
                    )
                    locator = f"第{episode_index}次"
                    if document_title:
                        locator = f"《{document_title}》（{locator}）"
                    if record_time:
                        locator = f"{record_time}{locator}"
                    issue_labels.append(f"{locator}{label}")
                if issue_labels:
                    target = "会诊申请" if is_application else "会诊意见"
                    finding = (
                        f"共核对{episode_count}次{target}；需完善{len(issue_labels)}次："
                        f"{'；'.join(issue_labels)}。"
                    )
                    remainder: list[str] = []
                    if clear_count:
                        remainder.append(
                            f"其余{clear_count}次{'申请目的明确' if is_application else '意见明确'}"
                        )
                    if unknown_count:
                        remainder.append(f"{unknown_count}次暂无法判断")
                    if remainder:
                        finding += f"{'，'.join(remainder)}。"
                    return finding
            if rule_id == "LX0609-03-01-02":
                if semantic_state == "clear":
                    return f"共核对{episode_count}次会诊申请，均已说明具体临床问题、会诊理由或明确目的。"
                if semantic_state == "vague":
                    return f"共核对{episode_count}次会诊申请，均未说明具体临床问题、会诊理由或明确目的。"
                return f"共核对{episode_count}次会诊申请，其中部分申请未说明具体临床问题、会诊理由或明确目的。"
            if semantic_state == "clear":
                return f"共核对{episode_count}次会诊意见，均已给出针对当前病情的明确诊疗意见。"
            if semantic_state == "vague":
                return f"共核对{episode_count}次会诊意见，均未给出针对当前病情的明确诊疗意见。"
            return f"共核对{episode_count}次会诊意见，其中部分意见未给出针对当前病情的明确诊疗意见。"
        assessment = str(facts.get("consultation_assessment") or "")
        target = "会诊申请目的" if rule_id == "LX0609-03-01-02" else "会诊意见"
        requirement = (
            "具体临床问题、会诊理由或明确目的"
            if rule_id == "LX0609-03-01-02"
            else "针对当前病情的明确诊疗意见"
        )
        if assessment == "明确":
            return f"已核对{target}，其中已说明{requirement}。"
        if assessment == "不符合要求":
            return f"已核对{target}，其中未说明{requirement}。"
    return ""


def _consultation_quality_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id == "LX0609-03-01-04" and kind == "consultation_execution_quality_check":
        recommendation_evidence = facts.get("recommendation_evidence")
        if not isinstance(recommendation_evidence, list):
            return ""
        excluded_recommendations = facts.get("excluded_recommendations", [])
        if not isinstance(excluded_recommendations, list):
            return ""
        labels_by_state: dict[str, list[str]] = {
            "specific": [],
            "generic": [],
            "missing": [],
            "partial": [],
            "unknown": [],
        }
        for item in recommendation_evidence:
            if (
                not isinstance(item, Mapping)
                or type(item.get("episode_index")) is not int
                or not 1 <= item["episode_index"] <= 100
                or type(item.get("recommendation_index")) is not int
                or not 1 <= item["recommendation_index"] <= 100
            ):
                return ""
            state = item.get("execution_state")
            if state not in labels_by_state:
                continue
            opinion_time = item.get("opinion_time")
            window_start = item.get("window_start_date")
            when_parts = []
            if isinstance(window_start, str) and window_start.strip():
                when_parts.append(f"医嘱核对自{window_start[:10]}起")
            if isinstance(opinion_time, str) and opinion_time.strip():
                when_parts.append(f"会诊记录{opinion_time[:16]}")
            when = f"（{'，'.join(when_parts)}）" if when_parts else ""
            label = (
                f"第{item['episode_index']}次会诊{when}的"
                f"第{item['recommendation_index']}条建议"
            )
            recommendation_text = item.get("recommendation_text")
            if isinstance(recommendation_text, str) and recommendation_text.strip():
                label += f"“{recommendation_text.strip()}”"
            declined_measures = item.get("declined_measures")
            if isinstance(declined_measures, list):
                declined = "、".join(
                    value.strip() for value in declined_measures
                    if isinstance(value, str) and value.strip()
                )
                if declined:
                    label += f"（会诊记录写明不执行“{declined}”，该项不核对）"
            missing_measures = item.get("missing_measures")
            if state == "specific" and isinstance(missing_measures, list) and missing_measures:
                measures = "、".join(
                    f"“{value.strip()}”" for value in missing_measures
                    if isinstance(value, str) and value.strip()
                )
                if not measures:
                    return ""
                labels_by_state["partial"].append(f"{label}中的{measures}")
                continue
            labels_by_state[state].append(label)
        if (
            not labels_by_state["missing"]
            and not labels_by_state["generic"]
            and not labels_by_state["partial"]
        ):
            return ""

        finding_parts = [
            f"{_CONSULTATION_023_BODY_EXTRACTION_NOTE}；"
            "执行证据按会诊前3天至会诊后24小时内开立的住院医嘱及相关执行证据核对"
            "（“继续/维持”原治疗的建议也认可更早开立的在院有效医嘱，且不把请会诊医嘱本身当作落实证据）；"
            f"共核对{len(recommendation_evidence)}条建议。"
        ]
        if labels_by_state["missing"]:
            finding_parts.append(
                f"未执行：{'；'.join(labels_by_state['missing'])}。"
                "会诊前3天至会诊后24小时内未见对应医嘱或其他可靠执行证据，且未说明不采纳原因。"
            )
        if labels_by_state["partial"]:
            finding_parts.append(
                f"部分措施未执行：{'；'.join(labels_by_state['partial'])}，"
                "会诊前3天至会诊后24小时内未见对应医嘱或其他可靠执行证据，且未说明不采纳原因。"
            )
        if labels_by_state["generic"]:
            finding_parts.append(
                f"执行医嘱不具体：{'；'.join(labels_by_state['generic'])}。"
                "会诊前3天至会诊后24小时内仅有笼统相关记录，不能确认具体落实。"
            )
        if labels_by_state["specific"]:
            finding_parts.append(
                f"其余{len(labels_by_state['specific'])}条建议已开立对应医嘱。"
            )
        unresolved_episodes = facts.get("unresolved_opinion_episode_count")
        if type(unresolved_episodes) is int and unresolved_episodes > 0:
            # 未进入核查的会诊只说明待核，不列为未执行。
            finding_parts.append(
                f"另有{unresolved_episodes}次会诊的意见时间缺失或不在本次住院期间，暂未核查其建议执行情况。"
            )
        if labels_by_state["unknown"]:
            finding_parts.append(
                f"待核实：{'；'.join(labels_by_state['unknown'])}，当前资料不能确认是否落实。"
            )
        exclusion_notes = {
            "execution_condition_not_defined": "未说明何时达到执行条件",
            "non_order_recommendation": "不通过开立医嘱落实",
            "home_medication": "属院外自带药",
            "condition_not_met": "条件式建议在核对期间未开医嘱，视为条件未成立",
            "declined_in_record": "会诊记录写明患者或家属拒绝、或暂缓执行",
        }
        excluded_labels: list[str] = []
        for item in excluded_recommendations:
            if (
                not isinstance(item, Mapping)
                or type(item.get("episode_index")) is not int
                or not isinstance(item.get("recommendation_text"), str)
                or item.get("exclusion_reason") not in exclusion_notes
            ):
                return ""
            excluded_labels.append(
                f"第{item['episode_index']}次会诊建议"
                f"“{item['recommendation_text'].strip()}”"
                f"（{exclusion_notes[item['exclusion_reason']]}）"
            )
        if excluded_labels:
            finding_parts.append(f"未纳入核对：{'；'.join(excluded_labels)}。")
        return "".join(finding_parts)
    return ""


def _difficult_case_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    resolution = facts.get("diagnosis_scope_resolution")
    if resolution == "unknown":
        return "诊断或治疗方案的当前明确性、极性或范围尚无法可靠确认，暂不能判断疑难病例讨论要求是否触发。"
    if resolution == "capacity_exceeded":
        return "完整病程材料超出本次诊断状态抽取预算，尚未完成疑难病例讨论适用性核对。"
    if resolution == "unavailable":
        return "病程正文缺失或不可读，暂不能核对诊断或治疗方案的当前状态。"
    if resolution == "invalid":
        return "诊断状态抽取未取得有效响应，暂不能完成核对。"

    if rule_id == "LX0609-03-02-01" and kind == "uncertain_diagnosis_scope_unverified":
        trigger_times = _joined_values(facts, "uncertain_record_times")
        return (
            f"入院时间为 {facts.get('admission_time')}；入院满 7 天后的病程于 {trigger_times} "
            "出现局部原因待查或性质待定表述。现有资料无法确认这是否表示本次住院整体诊断仍不明确，"
            "不能据此认定缺少疑难病例讨论，请人工核对整体诊断状态。"
        )

    if rule_id == "LX0609-03-02-01" and kind == "uncertain_diagnosis_discussion_body_gap":
        finding = (
            f"入院时间为 {facts.get('admission_time')}，入院满7天后已有诊断或治疗方案尚未明确的记录"
            f"（{_joined_values(facts, 'uncertain_record_times')}）；已读取疑难病例讨论资料{facts.get('discussion_count')}份，"
            f"其中{facts.get('discussion_body_gap_count')}份正文缺失或不可用，资料不足，无法核对讨论内容。"
        )
        if facts.get("candidate_course_time_gap_count"):
            finding += f"另有{facts.get('candidate_course_time_gap_count')}份候选病程时间不全，无法确认其七天适用条件。"
        return finding

    if rule_id == "LX0609-03-02-01" and kind == "uncertain_diagnosis_course_time_gap":
        return (
            f"入院时间为 {facts.get('admission_time')}；"
            f"{facts.get('candidate_course_time_gap_count')}份候选病程缺少可用的权威时间，"
            "暂无法确认是否位于入院满7天后，当前资料不足以完成疑难病例讨论要求核对。"
        )

    if rule_id == "LX0609-03-02-01" and kind == "uncertain_diagnosis_discussion_check":
        count = facts.get("discussion_count")
        trigger_times = _joined_values(facts, "uncertain_record_times")
        if trigger_times:
            finding = (
                f"入院时间为 {facts.get('admission_time')}，入院满 7 天后仍有诊断或治疗方案尚未明确的记录"
                f"（{trigger_times}）；疑难病例讨论记录 {count} 份。"
            )
            if facts.get("candidate_course_time_gap_count"):
                if count == 0:
                    finding += "已确认未见疑难病例讨论记录。"
                finding += (
                    f"另有{facts.get('candidate_course_time_gap_count')}份候选病程时间不全，"
                    "无法确认其七天适用条件；以上已确认结论保留。"
                )
            return finding
        return f"入院时间为 {facts.get('admission_time')}，未发现入院满 7 天后诊断或治疗方案尚未明确的触发记录，本质控点不适用。"
    return ""


def _surgery_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id == "LX0609-04-02-03" and kind == "colon_pathology_lymph_node_items_missing":
        labels = {"lymph_node_count": "淋巴结清扫个数", "pathologic_stage": "pTNM/ypTNM 分期"}
        missing = facts.get("missing_items")
        if isinstance(missing, list) and missing and all(item in labels for item in missing):
            return "结肠癌目标手术的病理报告未记录：" + "、".join(labels[item] for item in missing) + "。"
        return ""

    if rule_id == "LX0609-04-02-07" and kind == "consultation_business_time_missing":
        display = consultation_business_time_gap_display(facts)
        return display[1] if display is not None else ""

    if rule_id == "LX0609-04-01-02":
        if (
            kind == "emergency_lifesaving_surgery_verified"
            and facts.get("performed_surgery_confirmed") is True
            and facts.get("rescue_purpose_verified") is True
        ):
            return "已结合同台临床文书核实本次手术系以紧急抢救生命为目的实施，不适用术前讨论记录核对。"
        if kind == "rescue_evidence_conflict":
            sources = [
                str(s).strip()
                for s in (facts.get("conflict_sources") or ())
                if str(s).strip()
            ]
            source_desc = (
                "与".join(sources[:2])
                if len(sources) >= 2
                else (sources[0] if sources else "相关实施记录")
            )
            return f"同台{source_desc}对本次手术实施目的的记载存在冲突，资料不足以定性。"
        if kind == "rescue_evidence_insufficient":
            return "现有同台手术及相关临床文书缺少足以确认紧急抢救生命目的的实施经过记载，资料不足以定性。"
        if facts.get("emergency_rescue_exception_absent") is True:
            # 院方口径（2026-10-10）：文书未写急诊即视为非急诊手术。
            if kind == "preop_discussion_missing":
                return "已确认实施手术，文书未记载为紧急抢救手术，但未找到术前讨论记录。"
            if kind == "surgeon_not_in_preop_discussion":
                return "已确认实施手术并找到术前讨论记录，文书未记载为紧急抢救手术，但术者未在讨论参加人员中。"

    if rule_id == "LX0609-04-02-01" and kind == "surgery_record_missing":
        surgery_time = facts.get("surgery_time")
        label = "手术结束时间" if facts.get("surgery_time_kind") == "end" else "手术开始时间"
        detail = f"（{label} {surgery_time}）" if isinstance(surgery_time, str) and surgery_time else ""
        return f"已确认实施手术{detail}，评价时点已超过术后 24 小时，未找到对应的正式手术记录。"

    if rule_id == "LX0609-04-02-01" and kind in {"surgery_record_late", "surgery_record_within_threshold"}:
        end_time = facts.get("surgery_end_time")
        record_time = facts.get("record_time")
        elapsed_hours = facts.get("elapsed_hours")
        if isinstance(end_time, str) and isinstance(record_time, str) and isinstance(elapsed_hours, (int, float)):
            detail = f"（手术结束时间 {end_time}；手术记录时间 {record_time}）"
            if kind == "surgery_record_late":
                seconds = facts.get("elapsed_seconds")
                if elapsed_hours == 24 and type(seconds) in {int, float} and seconds > 86400:
                    return (
                        f"手术记录于手术结束后{_precise_duration_text(seconds)}完成{detail}，"
                        f"超过 24 小时要求{_precise_duration_text(seconds - 86400)}。"
                    )
                return (
                    f"手术记录于手术结束后 {elapsed_hours:g} 小时完成{detail}，"
                    f"超过 24 小时要求 {round(elapsed_hours - 24, 2):g} 小时。"
                )
            return f"手术记录于手术结束后 {elapsed_hours:g} 小时完成{detail}，在 24 小时内。"

    if rule_id == "LX0609-04-01-01":
        if facts.get("target_document") != "presurg_summary":
            return ""
        order_trigger = (
            facts.get("surgery_trigger_kind") == "surgery_order"
            and facts.get("surgery_order_confirmed") is True
        )
        performed_trigger = (
            facts.get("surgery_trigger_kind") == "performed_surgery"
            and facts.get("performed_surgery_confirmed") is True
        )
        if kind == "surgery_document_present":
            if order_trigger:
                return "已发现手术医嘱，术前小结已完整记录。"
            if performed_trigger:
                return "已确认本次实施手术具备术前小结。"
        if kind == "surgery_document_missing":
            if order_trigger:
                return "已发现手术医嘱，但未找到对应术前小结。"
            if performed_trigger:
                return "已确认本次实施手术，但未找到对应的术前小结。"
        if kind == "surgery_document_blank":
            if order_trigger:
                return "已发现手术医嘱，但对应术前小结正文为空。"
            if performed_trigger:
                return "已确认本次实施手术，但对应术前小结正文为空。"
        return ""

    if rule_id == "LX0609-04-02-05":
        events = facts.get("surgery_events")
        if (
            kind not in {"surgery_signature_fields_missing", "surgery_signer_not_qualified"}
            or not isinstance(events, list)
            or not events
        ):
            return ""
        rows = []
        labels = {"surgeon": "术者", "surgeon_sign": "手术医生签名"}
        for index, event in enumerate(events, start=1):
            if not isinstance(event, Mapping):
                return ""
            name = str(event.get("surgery_name") or "").strip() or f"第{index}台手术"
            missing = event.get("missing_fields")
            if isinstance(missing, list) and missing:
                missing_text = "、".join(labels.get(str(value), str(value)) for value in missing)
                rows.append(f"{name}缺少{missing_text}")
            else:
                surgeon = str(event.get("surgeon") or "").strip() or "未记录"
                signer = str(event.get("signer") or "").strip() or "未记录"
                rows.append(f"{name}术者为{surgeon}，签名医师为{signer}")
        prefix = "已确认实施手术，逐台核对结果："
        if kind == "surgery_signer_not_qualified":
            prefix = "已确认实施手术，逐台签名核对结果："
        return prefix + "；".join(rows) + "。"

    if rule_id == "LX0609-04-02-04":
        field_labels = {
            "implant_name": "名称",
            "implant_type": "植入物种类",
            "implant_specification": "规格/型号",
            "implant_material": "材质",
            "implant_quantity": "植入物数量",
        }
        if tuple(field_labels) != LX0609_025_REQUIRED_FIELDS:
            return ""
        source = str(facts.get("source_label") or "手术记录")
        identified = facts.get("identified_implants")
        implant_names = (
            "、".join(str(item) for item in identified)
            if isinstance(identified, list) and identified
            else ""
        )
        if kind == "implant_information_incomplete":
            event_details = facts.get("implant_event_details")
            if not isinstance(event_details, list) or not event_details:
                return ""
            rendered_events: list[str] = []
            for event in event_details:
                if not isinstance(event, Mapping):
                    return ""
                position = event.get("event_position")
                missing_fields = event.get("missing_fields")
                event_names = event.get("implant_names")
                if (
                    not isinstance(position, int)
                    or isinstance(position, bool)
                    or position <= 0
                    or not isinstance(missing_fields, list)
                    or any(field not in field_labels for field in missing_fields)
                    or not isinstance(event_names, list)
                ):
                    return ""
                missing = "、".join(field_labels[field] for field in missing_fields)
                names = "、".join(str(item) for item in event_names if str(item).strip())
                subject = f"第{position}台手术"
                if names:
                    subject += f"（{names}）"
                rendered_events.append(f"{subject}{source}缺少：{missing}")
            return "已确认实际使用永久性植入物；" + "；".join(rendered_events) + "。"
        if kind == "implant_information_complete":
            checked = _field_labels(facts, "checked_fields", field_labels)
            implant_fact = f"已识别永久性植入物：{implant_names}；" if implant_names else ""
            return f"{implant_fact}已核对{source}，{checked}均有记录。"

    if rule_id == "LX0609-04-01-03":
        if facts.get("performed_surgery_confirmed") is not True:
            return ""
        procedure = "".join(
            part
            for part in (
                str(facts.get("procedure_name") or ""),
                f"（{facts.get('procedure_code')}）" if facts.get("procedure_code") else "",
            )
        ) or "本次手术"
        source = {
            "hospital_performance": "院内绩效分配",
            "national_catalog": "国家临床版手术分级目录",
        }.get(str(facts.get("surgery_level_source") or ""), "受控手术分级目录")
        state = str(facts.get("mdt_discussion_state") or "")
        if facts.get("mdt_assessment_basis") == "discuss_staff":
            if state == "missing":
                if facts.get("mdt_participants_empty") is True:
                    return f"已确认实施四级手术 {procedure}，术前讨论未记录参与人员，未能体现多学科参与。"
                return f"已确认实施四级手术 {procedure}，术前讨论参与人员字段未体现多学科实际参与。"
            if state == "completed":
                return f"已确认实施四级手术 {procedure}，术前讨论参与人员字段明确体现至少两个不同科室实际参与。"
        if state == "exempt" and facts.get("mdt_exception") == "emergency_lifesaving_surgery":
            return f"已确认实施四级手术 {procedure}，属于紧急抢救生命的急诊手术，按规则免除术前多学科讨论。"
        if state == "missing":
            return f"已确认实施四级手术 {procedure}（等级来源：{source}），未找到术前多学科讨论记录。"
        if state == "completed":
            return f"已确认实施四级手术 {procedure}（等级来源：{source}），已完成术前多学科讨论。"

    if rule_id == "LX0609-04-02-06" and kind == "death_record_presence_check":
        return (
            (f"已确认患者死亡（死亡时间 {facts['death_time']}），" if facts.get("death_time") else "已确认患者死亡，")
            + f"死亡记录 {facts.get('death_record_count')} 份。"
        )

    if rule_id == "LX0609-04-02-07" and kind == "consultation_timeliness_check":
        events = facts.get("event_results")
        if isinstance(events, list) and events:
            event_findings: list[str] = []
            for event in events:
                if not isinstance(event, Mapping):
                    return ""
                sequence = event.get("sequence")
                request_time = event.get("request_time")
                completion_time = event.get("completion_time")
                outcome = event.get("outcome")
                prefix = f"第{sequence}次会诊：申请时间 {request_time}，完成时间 {completion_time}"
                if outcome == "time_conflict":
                    detail = "，完成时间早于申请时间，存在时间顺序冲突"
                elif outcome == "threshold_exceeded":
                    detail = "，超过24小时"
                else:
                    detail = "，在24小时内完成"
                event_findings.append(prefix + detail + "。")
            return " ".join(event_findings)
        return f"会诊申请时间：{_joined_values(facts, 'request_times')}；完成时间：{_joined_values(facts, 'record_times')}；实际间隔 {_joined_values(facts, 'actual_interval_hours')} 小时，规定时限 24 小时。"
    return ""


def _anesthesia_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id == "LX0609-04-04-03":
        if (
            kind == "anesthesia_record_missing"
            and facts.get("performed_anesthesia_confirmed") is True
        ):
            return "已确认本次实施非局部麻醉，但未找到麻醉记录单。"
        return ""

    if rule_id == "LX0609-04-04-02":
        if kind == "anesthesia_visits_complete":
            raw_checked = facts.get("checked_fields_by_visit")
            if not isinstance(raw_checked, Mapping):
                return ""
            pre = "、".join(
                _ANESTHESIA_VISIT_FIELD_LABELS[field]
                for field in raw_checked.get("preanesthesia_visit", [])
                if field in _ANESTHESIA_VISIT_FIELD_LABELS
            )
            post = "、".join(
                _ANESTHESIA_VISIT_FIELD_LABELS[field]
                for field in raw_checked.get("postanesthesia_visit", [])
                if field in _ANESTHESIA_VISIT_FIELD_LABELS
            )
            return f"麻醉术前访视已核对：{pre}；麻醉术后访视已核对：{post}。" if pre and post else ""
        if kind == "anesthesia_visit_incomplete":
            raw_missing = facts.get("missing_fields_by_visit")
            if not isinstance(raw_missing, Mapping):
                return ""
            visit_labels = {
                "preanesthesia_visit": "麻醉术前访视",
                "postanesthesia_visit": "麻醉术后访视",
            }
            details = []
            for visit, visit_label in visit_labels.items():
                fields = raw_missing.get(visit)
                if not isinstance(fields, list):
                    continue
                field_labels = "、".join(
                    _ANESTHESIA_VISIT_FIELD_LABELS[field]
                    for field in fields
                    if field in _ANESTHESIA_VISIT_FIELD_LABELS
                )
                if field_labels:
                    details.append(f"{visit_label}缺少{field_labels}")
            return f"{'；'.join(details)}。" if details else ""
    return ""


def _postoperative_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id == "LX0609-04-05-01" and kind == "postoperative_three_day_coverage_check":
        surgery_events = facts.get("surgery_events")
        if isinstance(surgery_events, list) and surgery_events and all(
            isinstance(item, Mapping) for item in surgery_events
        ):
            event_findings = [
                f"共核对 {len(surgery_events)} 台手术，均从手术次日开始计算连续 3 天（术后当天不计入）。"
            ]
            for index, event in enumerate(surgery_events, start=1):
                if event.get("window_state") == "evaluation_window_not_mature":
                    event_findings.append(
                        f"手术 {index}：{event.get('surgery_time')}，术后三日评价窗口尚未结束，本次暂不判定缺失。"
                    )
                    continue
                required_dates = event.get("required_postop_dates")
                covered_dates = event.get("covered_postop_dates")
                required = "、".join(required_dates) if isinstance(required_dates, list) else "未返回"
                covered = set(covered_dates) if isinstance(covered_dates, list) else set()
                missing_dates = (
                    [value for value in required_dates if value not in covered]
                    if isinstance(required_dates, list)
                    else []
                )
                covered_text = (
                    "、".join(value for value in required_dates if value in covered)
                    if isinstance(required_dates, list)
                    else ""
                )
                coverage = (
                    "实际均已覆盖"
                    if not missing_dates
                    else (
                        f"实际覆盖 {covered_text or '无'}，"
                        f"缺少 {'、'.join(missing_dates)} 的病程记录"
                    )
                )
                if event.get("course_time_unresolved") is True:
                    coverage = "存在日期缺失或不可用的病程，暂无法确认连续三日覆盖"
                surgeon_names = event.get("surgeon_names")
                surgeon = (
                    "、".join(surgeon_names)
                    if isinstance(surgeon_names, list) and surgeon_names
                    else ""
                )
                if not surgeon:
                    surgeon_round = "术者姓名缺失，暂无法核对术者查房记录"
                elif event.get("course_time_unresolved") is True and not (
                    event.get("surgeon_round_present") is True
                    and event.get("preop_surgeon_round_present") is not False
                ):
                    surgeon_round = f"病程或手术时间不可用，暂无法核对{surgeon}术者查房记录"
                else:
                    post_text = (
                        f"术后24小时内已查到{surgeon}术者查房记录"
                        if event.get("surgeon_round_present") is True
                        else f"术后24小时内未查到{surgeon}术者查房记录"
                    )
                    if "preop_surgeon_round_present" in event:
                        pre_text = (
                            "术前24小时内已查到术者查房记录"
                            if event.get("preop_surgeon_round_present") is True
                            else "术前24小时内未查到术者查房记录"
                        )
                        surgeon_round = f"{post_text}，{pre_text}"
                    else:
                        surgeon_round = post_text
                surgery_name = event.get("surgery_name")
                event_label = f"手术 {index}"
                if isinstance(surgery_name, str) and surgery_name:
                    event_label += f"（{surgery_name}）"
                event_findings.append(
                    f"{event_label}：{event.get('surgery_time')}，术者 {surgeon or '未提供'}；"
                    f"应记录日期 {required}，{coverage}；{surgeon_round}。"
                )
            return " ".join(event_findings)
        required = _joined_values(facts, "required_postop_dates")
        covered = _joined_values(facts, "covered_postop_dates") or "无"
        surgeon = "有" if facts.get("surgeon_round_present") is True else "无"
        preop = (
            ""
            if "preop_surgeon_round_present" not in facts
            else f"；术前24小时内{'有' if facts.get('preop_surgeon_round_present') is True else '无'}术者查房记录"
        )
        return (
            f"手术时间 {facts.get('surgery_time')}；术后应记录日期为 {required}，实际覆盖 {covered}；"
            f"术后24小时内{surgeon}术者查房记录{preop}。"
        )

    if rule_id == "LX0609-04-05-01" and kind == "postoperative_three_day_window_not_mature":
        surgery_times = _joined_values(facts, "surgery_times") or "未提供"
        deadline_dates = _joined_values(facts, "deadline_dates") or "未提供"
        evaluation = (
            f"当前评价时间 {facts.get('evaluation_time')}"
            if facts.get("evaluation_time")
            else f"当前评价日期 {facts.get('evaluation_date')}（无具体时刻）"
        )
        return (
            f"术后连续3天评价窗口尚未结束：手术结束时间 {surgery_times}，"
            f"各台手术最晚应覆盖至 {deadline_dates}；{evaluation}，"
            "本次暂不判定病程记录缺失。"
        )

    if rule_id == "LX0609-04-05-01" and kind == "postoperative_three_day_window_unavailable":
        issue = facts.get("issue")
        if issue == "authoritative_time_conflict":
            return "手术结束时间与评价时点顺序冲突，暂无法核对术后三日病程要求。"
        if issue == "source_unavailable":
            return "评价时点来源不可用，暂无法核对术后三日病程要求。"
        if issue == "source_truncated":
            return "评价时点资料读取不完整，暂无法核对术后三日病程要求。"
        return "缺少唯一评价时点，暂无法核对术后三日病程要求。"

    if rule_id == "LX0609-04-05-02" and kind == "postoperative_senior_round_check":
        rounds = _joined_values(facts, "senior_round_times")
        return f"手术时间 {facts.get('surgery_time')}；术后 72 小时内上级医师查房时间：{rounds or '未找到'}。"

    if rule_id == "LX0609-04-05-03" and kind == "postoperative_first_course_presence_check":
        surgery_count = facts.get("performed_surgery_count")
        record_count = facts.get("postoperative_first_course_count")
        if (
            isinstance(surgery_count, int)
            and isinstance(record_count, int)
            and record_count < surgery_count
        ):
            return (
                f"已确认实施手术 {surgery_count} 台，找到术后首次病程记录 {record_count} 份；"
                "尚不能逐台关联，暂无法确认每台手术均有对应记录。"
            )
        return f"已确认实施手术 {surgery_count} 台，找到术后首次病程记录 {record_count} 份。"
    return ""


def _medication_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id == "LX0609-05-01-01" and kind == "prophylaxis_duration_check":
        incision = "Ⅰ" if facts.get("incision_class") == "I" else "Ⅱ"
        surgery = f"{incision}类切口{'心脏' if facts.get('cardiac_surgery') else ''}手术"
        anchor = "手术结束" if facts.get("anchor") == "surgery_end" else "手术开始（源库无手术结束时间）"
        base = (
            f"{surgery}，自{anchor} {facts.get('anchor_time')} 至抗菌药物最后停用 "
            f"{facts.get('last_antibacterial_time')}，共 {facts.get('duration_hours')} 小时"
            f"（时限 {facts.get('threshold_hours')} 小时）"
        )
        evidence = facts.get("infection_evidence")
        if evidence == "not_required" and str(facts.get("last_antibacterial_time")) <= str(facts.get("anchor_time")):
            return (
                f"{surgery}，围术期抗菌药物仅在{anchor.split('（')[0]}前使用（最后一次 "
                f"{facts.get('last_antibacterial_time')}），未超过预防用药时限。"
            )
        if evidence == "not_required":
            return base + "，未超过预防用药时限。"
        if evidence == "recorded":
            return base + "，已超过预防用药时限，但病程记录了感染证据，按转为治疗用药处理。"
        return base + "，已超过预防用药时限，病程未记录感染证据，不能作为延长用药理由。"

    if rule_id == "LX0609-05-01-01" and kind in {
        "incision_class_unavailable", "order_stop_time_unavailable", "order_start_time_unavailable",
        "surgery_time_unavailable", "infection_evidence_unresolved",
    }:
        return {
            "incision_class_unavailable": "已读取手术及抗菌药物医嘱，但取不到手术切口等级，暂无法确定是否适用。",
            "order_stop_time_unavailable": "已读取围术期抗菌药物医嘱，但长期医嘱缺少停止时间，无法计算预防用药时长。",
            "order_start_time_unavailable": "已读取抗菌药物医嘱，但医嘱缺少开始时间，无法确定是否为围术期用药。",
            "surgery_time_unavailable": "已读取手术资料，但缺少手术开始和结束时间，无法计算预防用药时长。",
            "infection_evidence_unresolved": "预防用药已超过时限，但术后病程是否记录感染证据暂无法确认。",
        }[kind]

    if rule_id == "LX0609-05-02-01" and kind == "chemotherapy_order_course_comparison":
        field_labels = {
            "drug_name": "药物名称",
            "dose": "剂量",
            "route": "使用方法",
            "time": "用药时间",
        }
        field_results = facts.get("field_results")
        if isinstance(field_results, Mapping):
            mismatched = "、".join(
                field_labels[key]
                for key, value in field_results.items()
                if key in field_labels and value == "mismatched"
            )
            unknown = "、".join(
                field_labels[key]
                for key, value in field_results.items()
                if key in field_labels and value == "unknown"
            )
            if unknown:
                known_mismatch = f"{mismatched}记录不一致；" if mismatched else ""
                return (
                    f"已读取 {facts.get('order_count')} 条化疗医嘱及对应病程，"
                    f"{known_mismatch}{unknown}尚无法核对，未能完成全部项目的一致性核对。"
                )
            if status == "data_gap":
                # 字段初始matched不能证明事件已唯一关联；只投影既有终态。
                known_mismatch = f"{mismatched}记录不一致；" if mismatched else ""
                return (
                    f"已读取 {facts.get('order_count')} 条化疗医嘱及对应病程，"
                    f"{known_mismatch}当前资料不足，尚无法完成一致性核对。"
                )
            pending = sum(
                value for value in (facts.get("unresolved_event_count"), facts.get("unknown_time_event_count"))
                if type(value) is int and value > 0
            )
            if mismatched and pending:
                # 已确认的不一致单列；未决医嘱只说明尚无法核对，不列为不一致。
                return (
                    f"已核对 {facts.get('order_count')} 条化疗医嘱及对应病程，{mismatched}记录不一致；"
                    f"另有 {pending} 条化疗医嘱尚无法核对，未能完成全部项目的一致性核对。"
                )
            if mismatched:
                return f"已核对 {facts.get('order_count')} 条化疗医嘱及对应病程，{mismatched}记录不一致。"
            return f"已核对 {facts.get('order_count')} 条化疗医嘱及对应病程，药物名称、剂量、使用方法和用药时间一致。"

    if rule_id == "LX0609-05-01-02" and kind == "antimicrobial_reason_documentation_check":
        medicines = _joined_values(facts, "antimicrobials")
        unmatched = _joined_values(facts, "unmatched_antimicrobials")
        if facts.get("association_ambiguous") is True:
            return f"已核对抗菌药物 {medicines}；现有病程未明确关联到具体药物使用或调整事件，暂无法逐项核对理由。"
        if unmatched:
            return f"已核对抗菌药物 {medicines}；其中 {unmatched} 未找到明确的使用或调整动作及理由。"
        return (
            f"已核对抗菌药物 {medicines}，病程中已记录使用或调整理由。"
            if facts.get("reason_documented") is True
            else f"已核对抗菌药物 {medicines}，病程中未找到明确的使用或调整理由。"
        )

    if rule_id == "LX0609-05-01-03" and kind == "antimicrobial_effect_evaluation_check":
        separate_dimensions = "unmatched_safety_antimicrobials" in facts
        evaluation_label = "疗效和安全性评价" if separate_dimensions else "疗效评价"
        resolution = facts.get("evaluation_resolution")
        if resolution == "time_unresolved":
            return f"治疗起始、病程或评价截止时间缺失或冲突，暂不能核对48～72小时{evaluation_label}窗口。"
        if resolution == "unknown":
            return f"目标抗菌药的{evaluation_label}语义或归属尚无法确认，暂不能判断评价是否完成。"
        if resolution == "capacity_exceeded":
            return f"完整病程材料超出本次{evaluation_label}事实抽取预算，尚未完成核对。"
        if resolution == "unavailable":
            return f"病程正文缺失或不可读，暂不能核对抗菌药{evaluation_label}。"
        if resolution == "invalid":
            return f"{evaluation_label}事实抽取未取得有效响应，暂不能完成核对。"
        medicines = _joined_values(facts, "antimicrobials")
        intervals = _joined_values(facts, "evaluation_intervals")
        unmatched = _joined_values(facts, "unmatched_antimicrobials")
        window_state = facts.get("window_state")
        window_label = evaluation_label if separate_dimensions else "效果评价"
        if window_state == "evaluation_window_not_started":
            return f"已核对抗菌药物 {medicines}；尚未进入48～72小时{window_label}窗口。"
        if window_state == "evaluation_window_not_mature":
            return f"已核对抗菌药物 {medicines}；{window_label}窗口尚未结束。"
        if facts.get("association_ambiguous") is True:
            return f"已核对抗菌药物 {medicines}；现有{window_label}未明确关联到具体药物计划开始/启用事件，暂无法逐项核对 48～72 小时评价。"
        if separate_dimensions:
            unmatched_effect_names = _joined_values(facts, "unmatched_effect_antimicrobials")
            unmatched_safety_names = _joined_values(facts, "unmatched_safety_antimicrobials")
            if unmatched_effect_names:
                safety_note = (
                    f"（附带提醒：{unmatched_safety_names} 亦未见明确用药安全性评价记录，不作为本项否决条件。）"
                    if unmatched_safety_names
                    else ""
                )
                return (
                    f"已核对抗菌药物 {medicines} 计划开始/启用后48～72小时内的评价记录；"
                    f"{unmatched_effect_names} 缺少疗效评价。{safety_note}"
                )
            if unmatched and unmatched_safety_names:
                # 兼容历史已落盘的旧口径不合规结果
                return (
                    f"已核对抗菌药物 {medicines} 计划开始/启用后48～72小时内的评价记录；"
                    f"{unmatched_safety_names} 缺少安全性评价。"
                )
            if unmatched_safety_names:
                return (
                    f"已核对抗菌药物 {medicines}；疗效评价距计划开始/启用 "
                    f"{_joined_values(facts, 'effect_evaluation_intervals')} 小时，已符合 48～72 小时疗效评价要求。"
                    f"附带提醒：{unmatched_safety_names} 未见明确的用药安全性/不良反应评价记录，建议酌情补充。"
                )
            return (
                f"已核对抗菌药物 {medicines}；疗效评价距计划开始/启用 "
                f"{_joined_values(facts, 'effect_evaluation_intervals')} 小时，安全性评价距计划开始/启用 "
                f"{_joined_values(facts, 'safety_evaluation_intervals')} 小时，均已在48～72小时内完成。"
            )
        if unmatched:
            return f"已核对抗菌药物 {medicines}；其中 {unmatched} 未找到计划开始/启用后 48～72 小时内的效果评价记录。"
        if not intervals:
            return f"已核对抗菌药物 {medicines}，未找到计划开始/启用后 48～72 小时内的效果评价记录。"
        return f"已核对抗菌药物 {medicines}；效果评价距计划开始/启用 {intervals} 小时，要求在 48～72 小时内完成。"

    if rule_id == "LX0609-05-01-05" and kind == "empiric_antimicrobial_reason_check":
        medicines = _joined_values(facts, "antimicrobials")
        return (
            f"已确认经验使用 {medicines}，并记录经验用药理由或无样可采原因。"
            if facts.get("reason_or_no_specimen_documented") is True
            else f"已确认经验使用 {medicines}，但未记录经验用药理由或无样可采原因。"
        )

    if rule_id == "LX0609-05-01-06" and kind == "special_antimicrobial_expert_support_check":
        medicines = _joined_values(facts, "special_antimicrobials")
        unmatched = _joined_values(facts, "unmatched_special_antimicrobials")
        planned_start_time = facts.get("first_antimicrobial_time")
        support_time = facts.get("expert_support_time")
        if facts.get("association_ambiguous") is True:
            return f"已核对特殊级抗菌药物 {medicines}；现有专家支持记录未明确关联到具体药物计划开始/启用事件，暂无法逐项核对计划启用前或启用后24小时内的支持。"
        if unmatched and len(facts.get("special_antimicrobials") or ()) > 1:
            return f"已核对特殊级抗菌药物 {medicines}；其中 {unmatched} 未找到可关联的计划启用前或启用后24小时内的专家支持记录。"
        if not planned_start_time:
            return (
                f"已识别特殊级抗菌药物 {medicines} 计划，但缺少计划开始/启用时间，"
                "暂无法判断专家支持记录是否在用药前或24小时内完成。"
            )
        if facts.get("support_before_use") is True:
            if len(facts.get("special_antimicrobials") or ()) > 1:
                return f"已逐项确认特殊级抗菌药物 {medicines} 各自计划启用前或启用后24小时内有可关联的专家支持记录。"
            return (
                f"已确认特殊级抗菌药物 {medicines} 计划开始/启用时间为 "
                f"{planned_start_time}，并在该时间前或其后24小时内找到专家支持记录（{support_time}）。"
            )
        if facts.get("expert_support_present") is True and support_time and planned_start_time:
            return (
                f"已确认特殊级抗菌药物 {medicines} 的计划开始/启用时间为 "
                f"{planned_start_time}，但专家支持记录时间 {support_time} 晚于启用后24小时，"
                "不满足专家支持（含紧急使用24小时内补办）要求。"
            )
        if facts.get("expert_support_present") is True:
            return f"已开立特殊级抗菌药物 {medicines} 计划，但专家支持记录缺少可核对的权威时间。"
        return f"已开立特殊级抗菌药物 {medicines} 计划，未找到可关联到该药计划的专家查房或会诊支持记录。"
    return ""


def _exam_execution_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if kind == "exam_order_exam_association_failed":
        count_keys = (
            "order_count",
            "exam_master_count",
            "uniquely_linked_order_count",
            "unmatched_or_ambiguous_order_count",
        )
        if any(type(facts.get(key)) is not int or facts[key] < 0 for key in count_keys):
            return ""
        order_count = facts["order_count"]
        master_count = facts["exam_master_count"]
        uniquely_linked = facts["uniquely_linked_order_count"]
        unmatched = facts["unmatched_or_ambiguous_order_count"]
        if (
            uniquely_linked > order_count
            or unmatched != order_count - uniquely_linked
        ):
            return ""
        if unmatched:
            return (
                f"已核对{order_count}条CT/MRI医嘱与{master_count}条检查主记录，"
                f"其中{unmatched}条医嘱未找到唯一对应检查主记录，"
                "暂无法确认属于同一次诊疗事件。"
            )
        # 合并检查下主记录与医嘱不是一一对应，不能用两数相减推出未关联主记录数。
        return (
            f"已核对{order_count}条CT/MRI医嘱与{master_count}条检查主记录；"
            "医嘱均已唯一关联，但有检查主记录未找到唯一对应医嘱，"
            "暂无法确认属于同一次诊疗事件。"
        )
    if kind == "exam_order_reason_missing":
        return "已核对CT/MRI医嘱、检查主记录、报告及病程，检查前病程未记录检查原因。"
    if kind == "exam_course_without_order":
        return "病程已记录CT/MRI检查，但未找到对应检查医嘱。"
    if kind == "exam_order_course_missing":
        return "已找到CT/MRI医嘱及检查主记录，但未找到对应病程记录。"
    if kind == "exam_report_missing":
        return "已找到CT/MRI医嘱及检查主记录，但未找到对应检查报告。"
    if kind == "exam_order_course_report_consistent":
        return "已核对CT/MRI医嘱、病程、检查主记录及报告，三项记录一致且检查前已说明原因。"
    if kind == "exam_order_contract_data_gap":
        return "CT/MRI医嘱、检查主记录、报告或病程资料不完整，暂无法完成一致性核对。"
    if kind in {
        "exam_lab_requirement_not_documented",
        "exam_lab_requirement_checked",
        "exam_lab_event_review_incomplete",
    }:
        def reason_event_header(source: Mapping[str, Any]) -> str:
            exam_name = source.get("exam_name")
            order_time = source.get("order_time")
            exam_time = source.get("exam_time")
            report_time = source.get("report_time")
            if isinstance(order_time, str) and order_time.strip():
                time_label = f"开立时间 {order_time.strip()}"
            elif isinstance(exam_time, str) and exam_time.strip():
                time_label = f"检查时间 {exam_time.strip()}"
            elif isinstance(report_time, str) and report_time.strip():
                time_label = f"报告时间 {report_time.strip()}"
            else:
                time_label = ""
            name_label = exam_name.strip() if isinstance(exam_name, str) and exam_name.strip() else "CT/MRI检查"
            return f"{name_label}（{time_label}）" if time_label else name_label

        def reason_window_note(source: Mapping[str, Any]) -> str:
            ws = source.get("window_start_time")
            we = source.get("window_end_time")
            if isinstance(ws, str) and ws.strip() and isinstance(we, str) and we.strip():
                return f"（{ws.strip()} 至 {we.strip()}）"
            return ""

        event_results = facts.get("event_results")
        if isinstance(event_results, list) and len(event_results) > 1:
            details: list[str] = []
            missing_count = 0
            failed_count = 0
            for index, item in enumerate(event_results, start=1):
                if not isinstance(item, Mapping):
                    return ""
                header = reason_event_header(item)
                event_status = str(item.get("event_status") or "")
                response_time = item.get("response_record_time")
                response_count = item.get("response_record_count")
                window_note = reason_window_note(item)
                if event_status == "compliant":
                    timing = (
                        f"（相关病程 {response_time}）"
                        if isinstance(response_time, str) and response_time.strip()
                        else ""
                    )
                    conclusion = f"检查前病程已记录检查原因{timing}"
                elif event_status == "non_compliant":
                    missing_count += 1
                    if isinstance(response_count, int) and response_count > 0:
                        conclusion = (
                            f"已核对检查前窗口{window_note}内 {response_count} 份病程，未找到检查原因"
                        )
                    else:
                        conclusion = f"检查前窗口{window_note}内无病程记录，未记录检查原因"
                elif event_status == "not_applicable":
                    exempt = str(item.get("exempt_reason") or "")
                    if exempt == "admission_window":
                        conclusion = "入院24小时内开立，本项豁免"
                    elif exempt == "guidance_only":
                        conclusion = "CT引导操作，本项不适用"
                    else:
                        conclusion = "本次检查不适用"
                elif event_status in {"data_gap", "evaluation_unknown"}:
                    conclusion = "资料待核实，暂无法确认检查前是否记录检查原因"
                elif event_status == "technical_error":
                    failed_count += 1
                    failure_reason = str(item.get("verification_failure_reason") or "")
                    failure_detail = {
                        "model_transport_error": "模型调用超时或连接异常",
                        "model_invalid_output": "模型返回结果异常",
                        "budget_exceeded": "核对预算受限",
                        "model_unavailable": "语义核对服务不可用",
                    }.get(failure_reason, "语义核对异常")
                    conclusion = f"本次检查语义核对失败（{failure_detail}），暂未完成检查原因核对"
                else:
                    return ""
                details.append(f"{index}）{header}：{conclusion}")
            summary_parts: list[str] = []
            if missing_count:
                summary_parts.append(f"{missing_count}次未见检查前原因")
            if failed_count:
                summary_parts.append(f"{failed_count}次语义核对失败")
            summary_suffix = f"（其中{'、'.join(summary_parts)}）" if summary_parts else ""
            return f"共核对{len(details)}次CT/MRI检查{summary_suffix}：" + "；".join(details) + "。"

        header = reason_event_header(facts)
        window_note = reason_window_note(facts)
        response_count = facts.get("response_record_count")
        response_time = facts.get("response_record_time")
        if kind == "exam_lab_requirement_not_documented" or facts.get("requirement_met") is False:
            if isinstance(response_count, int) and response_count > 0:
                return (
                    f"{header}：已核对检查前48小时窗口{window_note}内 {response_count} 份病程，未找到检查原因。"
                )
            if isinstance(response_count, int) and response_count == 0:
                return f"{header}：检查前48小时窗口{window_note}内无病程记录，未找到检查原因。"
            return f"{header}：已核对检查前病程记录，未找到检查原因。"
        if kind == "exam_lab_requirement_checked" and facts.get("requirement_met") is True:
            # 单次检查合规时回退到受控脱敏短句（与 06-01-04/06-01-05 一致，不外露原始时间戳）。
            return ""
        if kind == "exam_lab_event_review_incomplete":
            return f"{header}：资料待核实，暂无法确认检查前是否记录检查原因。"
    return ""


def _exam_followup_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id in {"LX0609-06-01-04", "LX0609-06-01-05", "LX0609-06-03-03", "LX0609-06-03-04"}:
        subject = "CT/MRI" if rule_id in {"LX0609-06-01-04", "LX0609-06-01-05"} else "细菌培养"
        analysis_rule = rule_id in {"LX0609-06-01-05", "LX0609-06-03-04"}

        def report_result_note(source: Mapping[str, Any]) -> str:
            values = source.get("report_result_texts")
            if rule_id != "LX0609-06-01-05" or not isinstance(values, list):
                return ""
            texts = [str(value) for value in values if isinstance(value, str) and value]
            return f"；对应报告结果：{'；'.join(texts)}" if texts else ""

        event_results = facts.get("event_results")
        if isinstance(event_results, list) and len(event_results) > 1:
            requirement_label = "阳性结果分析或处置" if analysis_rule else "报告结果记录"
            late_label = "阳性结果已分析或处置" if analysis_rule else "报告结果已记录"
            details: list[str] = []
            for index, item in enumerate(event_results, start=1):
                if not isinstance(item, Mapping):
                    return ""
                report_time = str(item.get("report_time") or "时间待核实")
                event_status = str(item.get("event_status") or "")
                response_time = item.get("response_record_time")
                interval = item.get("interval_hours")
                response_count = item.get("response_record_count")
                time_state = item.get("response_time_state")
                if event_status == "compliant":
                    timing = (
                        f"，最早相关病程 {response_time}，间隔 {interval:g} 小时"
                        if isinstance(interval, (int, float)) and response_time
                        else ""
                    )
                    if time_state == "submit_only":
                        timing += "（相关病程仅有提交时间，未取得记录时间）"
                    conclusion = f"已完成{requirement_label}{timing}"
                elif event_status == "non_compliant":
                    # 用户口径（2026-10-12）：已有相关病程、只是晚于 24 小时时，写明“已记录但超时”，
                    # 不能说成未记录。
                    late = (
                        isinstance(response_count, int) and response_count > 0
                        and isinstance(interval, (int, float)) and interval > 24 and bool(response_time)
                    )
                    conclusion = (
                        f"{late_label}但超过 24 小时（最早相关病程 {response_time}，间隔 {interval:g} 小时）"
                        if late
                        else f"找到 {response_count} 份报告后相关病程，"
                        f"但未完成{requirement_label}"
                        if isinstance(response_count, int) and response_count > 0
                        else f"未找到报告后24小时内的{requirement_label}"
                    )
                elif event_status == "not_applicable":
                    # 012/015 的 not_applicable 有两个互斥出口（见
                    # native_exam_lab_execution._single_text_fact_outcome）：
                    # 报告判定为阴性（positive_state=negative），或报告阳性但
                    # 报告后 24 小时评价窗口尚未届满（positive_state=positive，
                    # 且 reason_code 只会是 evaluation_window_not_mature）。
                    # 二者事实完全不同，不能合并成一句话。
                    positive_state = str(item.get("positive_state") or "")
                    if not analysis_rule:
                        conclusion = "本次事件不适用"
                    elif positive_state == "positive":
                        conclusion = "报告后 24 小时评价窗口尚未届满，暂不判定"
                    elif positive_state == "negative":
                        # 引擎的阴性标签由受控抽取产生，只能表述为系统判定，
                        # 不得当作临床事实向客户断言。
                        conclusion = "按报告结果判定为未检出需分析的阳性结果，本项不适用"
                    else:
                        conclusion = "未确认本次检查为需分析的目标事件，本项不适用"
                elif event_status == "data_gap":
                    uncertain_label = (
                        "阳性结果是否已分析或处置"
                        if analysis_rule
                        else "报告结果是否已记录"
                    )
                    conclusion = (
                        "病程记录时间与报告时间冲突（记录时间早于报告，提交时间不早于报告），"
                        f"暂无法确认{uncertain_label}"
                        if time_state == "record_time_conflict"
                        else f"相关病程无记录时间，仅有提交时间，暂无法确认{uncertain_label}"
                        if time_state == "submit_only"
                        else f"资料待核实，暂无法确认{uncertain_label}"
                    )
                else:
                    return ""
                details.append(
                    f"{index}）报告时间 {report_time}：{conclusion}{report_result_note(item)}"
                )
            return f"共核对{len(details)}次{subject}检查：" + "；".join(details) + "。"
        report_time = facts.get("report_time")
        response_count = facts.get("response_record_count")
        response_time = facts.get("response_record_time")
        interval = facts.get("interval_hours")
        reviewed_scope = str(
            facts.get("reviewed_record_scope") or "首次病程记录及后续病程记录"
        )
        if kind == "exam_lab_requirement_not_documented":
            if (
                isinstance(response_count, int) and response_count > 0
                and isinstance(interval, (int, float)) and interval > 24 and response_time
            ):
                late_label = "阳性结果已分析或处置" if analysis_rule else "报告结果已记录"
                return (
                    f"{subject} 报告于 {report_time} 出具。已核对{reviewed_scope}，"
                    f"{late_label}但超过 24 小时：最早相关病程时间 {response_time}，间隔 {interval:g} 小时"
                    f"{report_result_note(facts)}。"
                )
            if isinstance(response_count, int) and response_count > 0:
                timing = (
                    f"，最早相关病程时间 {response_time}，间隔 {interval:g} 小时"
                    if isinstance(interval, (int, float)) and response_time
                    else ""
                )
                missing_content = (
                    "但病程未记录阳性结果的临床意义判断或相应处置"
                    if analysis_rule
                    else "但病程未记录报告结果"
                )
                return (
                    f"{subject} 报告于 {report_time} 出具。已核对{reviewed_scope}，"
                    f"找到 {response_count} 份报告后相关病程{timing}，{missing_content}"
                    f"{report_result_note(facts)}。"
                )
            requirement = "阳性结果分析记录" if analysis_rule else "报告结果记录"
            return (
                f"{subject} 报告于 {report_time} 出具。已核对{reviewed_scope}，"
                f"未找到报告后 24 小时内的{requirement}{report_result_note(facts)}。"
            )
    return ""


def _pathology_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if (
        rule_id in {"LX0609-06-02-03", "LX0609-06-02-02"}
        and kind == "pathology_report_field_gap"
    ):
        missing_fields = pathology_report_gap_missing_fields(facts)
        report_gaps = facts.get("report_gaps")
        if missing_fields and isinstance(report_gaps, list):
            return (
                f"已读取{len(report_gaps)}份病理报告，报告字段不完整："
                + "、".join(missing_fields)
                + "。"
            )
        return ""

    if rule_id == "LX0609-06-02-03" and kind == "pathology_result_documentation_check":
        requirement_met = facts.get("requirement_met")
        checked = facts.get("checked_target_sources")
        if type(requirement_met) is not bool or not isinstance(checked, list):
            return ""
        sources = [item.get("source") for item in checked if isinstance(item, Mapping)]
        if sources == ["surgery_record", "daily_course_record"]:
            scope = "手术记录和病程记录"
        elif sources == ["surgery_record", "daily_course_record", "senior_course_record"]:
            scope = "手术记录、日常病程记录和上级医师查房记录"
        elif requirement_met and sources:
            labels = {
                "surgery_record": "手术记录", "daily_course_record": "日常病程记录",
                "senior_course_record": "上级医师查房记录",
            }
            if any(not isinstance(key, str) or key not in labels for key in sources):
                return ""
            scope = "、".join(labels[key] for key in sources)
        else:
            return ""
        conclusion = "已找到病理结果记录" if requirement_met else "未找到病理结果记录"
        report_time = facts.get("report_time")
        if isinstance(report_time, str) and report_time.strip() and report_time.strip().lower() != "none":
            return f"病理报告于 {report_time.strip()} 出具；已核对{scope}，{conclusion}。"
        return f"已核对{scope}，{conclusion}。"

    if rule_id == "LX0609-06-02-02" and kind == "pathology_sampling_not_documented":
        checked_sources = facts.get("checked_target_sources")
        checked_names = (
            [item.get("source") for item in checked_sources]
            if isinstance(checked_sources, list)
            and all(isinstance(item, Mapping) for item in checked_sources)
            else []
        )
        if checked_names == ["surgery_record"]:
            checked_scope = "手术记录"
        elif checked_names == ["surgery_record", "daily_course_record"]:
            checked_scope = "手术记录和病程记录"
        elif checked_names == [
            "surgery_record",
            "daily_course_record",
            "senior_course_record",
        ]:
            checked_scope = "手术记录、日常病程记录和上级医师查房记录"
        else:
            return ""
        return f"已确认存在病理取材事件；已核对{checked_scope}，均未找到取材情况记录。"
    return ""


def _critical_value_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id in {"LX0609-06-04-01", "LX0609-06-04-02"}:
        records = facts.get("course_records")
        if records and status != "non_compliant" and not any(
            event.get("outcome") == "association_failed" for event in facts.get("event_results", ())
        ):
            linked = sum("report_time" in row for row in records)
            text = f"已见危急值处理记录 {len(records)} 份，其中 {linked} 份与报告对应。"
            if len(records) == 1 and records[0].get("record_time"):
                text += f"记录时间 {records[0]['record_time']}。"
            if not facts.get("event_results"):
                return text + "未能逐次对应危急值报告，保留已见记录。"
            events = facts["event_results"]
            confirmed = sum(ev.get("event_status") == "compliant" for ev in events)
            label = "在 6 小时内有记录" if rule_id == "LX0609-06-04-01" else "有对应记录"
            late = sum(ev.get("outcome") == "late_disposition_unconfirmed" and "record_time" in ev for ev in events)
            text += f"共核对 {len(events)} 次报告，其中 {confirmed} 次{label}。"
            if late:
                text += f"另有 {late} 次仅见超过 6 小时的书写记录，待核实。"
                if len(events) == 1:
                    event = events[0]
                    names = "、".join(event["critical_item_names"])
                    text += f"{names}报告时间 {event['report_time']}，已见记录距报告 {event['interval_hours']:g} 小时。"
            return text
        if kind == "critical_value_source_unavailable":
            source_label = {
                "labtest_item_report": "检验结果明细",
                "crisis_value_record": "危急值处置记录",
                "daily_course_record": "日常病程记录",
                "senior_course_record": "上级医师查房记录",
            }.get(str(facts.get("missing_source")), "核对资料")
            if str(facts.get("issue") or "") == "source_truncated":
                return f"当前{source_label}读取结果截断，暂无法核对危急值报告与对应处置记录。"
            return f"当前{source_label}未能完整读取，暂无法核对危急值报告与对应处置记录。"
        if kind == "critical_value_report_time_conflict":
            items = _joined_values(facts, "critical_item_names") or "已标记 PL/PH 的检验项目"
            scope = "报告后处置及6小时时限" if rule_id == "LX0609-06-04-01" else "报告后处置记录"
            return (
                f"已读取到危急值项目：{items}；但同一报告的报告时间字段存在冲突，"
                f"暂无法核对{scope}。"
            )
        if kind == "critical_value_report_time_missing":
            items = _joined_values(facts, "critical_item_names") or "已标记 PL/PH 的检验项目"
            scope = "报告后处置及6小时时限" if rule_id == "LX0609-06-04-01" else "报告后处置记录"
            return (
                f"已读取到危急值项目：{items}；但报告时间缺失或无法解析，"
                f"暂无法核对{scope}。"
            )
        if kind == "critical_value_result_detail_missing":
            return (
                f"已读取到检验报告 {facts.get('lab_report_count')} 条，但检验结果明细未同步，"
                "无法取得 PL/PH 危急值标志及报告时间。"
            )
        event_results = facts.get("event_results")
        if isinstance(event_results, list) and event_results and (
            all(
                isinstance(item, Mapping) and item.get("outcome") == "association_failed"
                for item in event_results
            )
            or (
                rule_id == "LX0609-06-04-01"
                # 独立确认的超时仍按下方逐项展示，其他报告的关联异常单独留在管理信息中。
                and not any(
                    isinstance(item, Mapping) and item.get("outcome") == "overdue"
                    and item.get("event_status") == "non_compliant"
                    for item in event_results
                )
                and any(
                    isinstance(item, Mapping)
                    and item.get("outcome") in {"association_failed", "key_conflict"}
                    for item in event_results
                )
            )
        ):
            if rule_id == "LX0609-06-04-01":
                conflict_events = [
                    item for item in event_results
                    if isinstance(item, Mapping)
                    and item.get("outcome") in {"association_failed", "key_conflict"}
                ]
                event_desc = "、".join(
                    (
                        f"{'、'.join(str(n) for n in item.get('critical_item_names', ()) if n) or '危急值项目'}"
                        + (f"（报告时间 {item.get('report_time')}）" if item.get("report_time") else "")
                    )
                    for item in conflict_events
                )
                return (
                    f"危急值项目：{event_desc}；已检出危急值处置记录，但关键标识（如报告号与检验号）可能存在冲突或归属未确认，"
                    "无法与各次危急值报告唯一对应，暂无法逐项核对 6 小时处置时限，请核对关联关系。"
                )
            return "处置记录存在，但无法与各次危急值报告唯一对应，暂无法核对。"
        if isinstance(event_results, list) and any(
            isinstance(item, Mapping) and item.get("outcome") in {
                "authoritative_time_missing", "authoritative_time_conflict",
            } for item in event_results
        ) and (
            (rule_id == "LX0609-06-04-02" and any(
                isinstance(item, Mapping) and item.get("outcome") == "unhandled" for item in event_results
            ))
            or (rule_id == "LX0609-06-04-01" and any(
                isinstance(item, Mapping) and item.get("outcome") == "overdue" for item in event_results
            ))
        ):
            # 已确认问题的报告与处置时间待核的报告分开写，待核项不列为确定问题。
            def _names(item):
                return "、".join(str(name) for name in item.get("critical_item_names", ()) if name) or "危急值项目"
            confirmed_outcome = "overdue" if rule_id == "LX0609-06-04-01" else "unhandled"
            failure_suffix = (
                "：处置已超过报告后6小时时限。"
                if rule_id == "LX0609-06-04-01"
                else "：报告后未找到对应处置记录。"
            )
            failures = "".join(
                _names(item) + failure_suffix
                for item in event_results if isinstance(item, Mapping) and item.get("outcome") == confirmed_outcome
            )
            pending_parts = [
                _names(item) + (
                    "的处置时间早于报告时间" if item.get("outcome") == "authoritative_time_conflict"
                    else "的处置时间缺失或无法解析"
                )
                for item in event_results
                if isinstance(item, Mapping)
                and item.get("outcome") in {"authoritative_time_missing", "authoritative_time_conflict"}
            ]
            gaps = facts.get("report_time_gaps")
            if isinstance(gaps, list):
                pending_parts.extend(
                    _names(item) + (
                        "的危急值标志冲突" if item.get("issue") == "critical_flag_conflict"
                        else "的报告时间字段冲突" if item.get("issue") == "authoritative_time_conflict"
                        else "的报告时间缺失或无法解析"
                    )
                    for item in gaps
                    if isinstance(item, Mapping)
                )
            return "已确认问题：" + failures + "另有" + "；".join(pending_parts) + "，暂无法核对这些项目的报告后处置。"
        if isinstance(event_results, list) and any(
            isinstance(item, Mapping) and item.get("outcome") in {
                "authoritative_time_missing", "authoritative_time_conflict",
            } for item in event_results
        ):
            return "已找到与危急值报告关联的处置记录，但处置时间缺失、无法解析或早于报告时间，暂无法核对报告后处置及6小时时限。"
        items = _joined_values(facts, "critical_item_names") or "已标记 PL/PH 的检验项目"
        reports = _joined_values(facts, "report_times")
        dispositions = _joined_values(facts, "disposition_times")
        gaps = facts.get("report_time_gaps")
        if isinstance(gaps, list) and gaps:
            events = facts.get("event_results", [])
            failures = [
                "、".join(item.get("critical_item_names", [])) + (
                    "：处置已超过报告后6小时时限。" if item.get("outcome") == "overdue"
                    else "：本次材料中未见对应处置记录。" if rule_id == "LX0609-06-04-01"
                    else "：报告后未找到对应处置记录。"
                )
                for item in events if item.get("outcome") in {"overdue", "unhandled"}
            ]
            pending = [
                "、".join(item.get("critical_item_names", [])) + (
                    "的危急值标志冲突" if item.get("issue") == "critical_flag_conflict"
                    else "的报告时间字段冲突" if item.get("issue") == "authoritative_time_conflict"
                    else "的报告时间缺失或无法解析"
                )
                for item in gaps
            ]
            return "已确认问题：" + "".join(failures) + "另有" + "；".join(pending) + "，暂无法核对这些项目的报告后处置。"
        if rule_id == "LX0609-06-04-01":
            events_list = [
                item for item in (event_results or ()) if isinstance(item, Mapping)
            ] if isinstance(event_results, list) else []

            def _joined_event_field(ev_list: Sequence[Mapping[str, Any]], key: str) -> str:
                seen_vals: list[str] = []
                for ev in ev_list:
                    val = ev.get(key)
                    if key == "critical_item_names":
                        for name in (val or ()):
                            s = str(name).strip()
                            if s and s not in seen_vals:
                                seen_vals.append(s)
                    else:
                        s = str(val or "").strip()
                        if s and s not in seen_vals:
                            seen_vals.append(s)
                return "、".join(seen_vals)

            overdue_events = [item for item in events_list if item.get("outcome") == "overdue"]
            if str(status or "").strip().lower() == "non_compliant" or overdue_events:
                target_events = overdue_events or [
                    item for item in events_list if item.get("outcome") in {"overdue", "unhandled"}
                ]
                if overdue_events:
                    ev_items = _joined_event_field(overdue_events, "critical_item_names") or items
                    ev_reports = _joined_event_field(overdue_events, "report_time") or reports
                    ev_disps = _joined_event_field(overdue_events, "disposition_time") or dispositions
                    ev_intervals = "、".join(
                        _format_critical_interval_hours(ev.get("interval_hours"))
                        for ev in overdue_events
                        if ev.get("interval_hours") is not None
                    )
                    if ev_disps and ev_intervals:
                        return f"危急值项目：{ev_items}；报告时间：{ev_reports}；处置时间：{ev_disps}；实际间隔 {ev_intervals} 小时，规定时限 6 小时。"
                if target_events:
                    ev_items = _joined_event_field(target_events, "critical_item_names") or items
                    ev_reports = _joined_event_field(target_events, "report_time") or reports
                    return f"危急值项目：{ev_items}；报告时间：{ev_reports}；本次材料中未见对应处置记录。"

            late_events = [
                item for item in events_list if item.get("outcome") == "late_disposition_unconfirmed"
            ]
            if late_events:
                ev_items = _joined_event_field(late_events, "critical_item_names") or items
                ev_reports = _joined_event_field(late_events, "report_time") or reports
                ev_disps = _joined_event_field(late_events, "disposition_time") or dispositions
                hour_strs = [
                    _format_critical_interval_hours(item.get("interval_hours"))
                    for item in late_events
                    if item.get("interval_hours") is not None
                ]
                elapsed_phrase = "、".join(f"{h} 小时" for h in hour_strs) if hour_strs else "超过 6 小时"
                return (
                    f"危急值项目：{ev_items}；报告时间：{ev_reports}；处置时间：{ev_disps}；"
                    f"已见处置距报告 {elapsed_phrase}，首次有效处置时间未确认；"
                    "本次材料中未见 6 小时内的处置记录，请复核。"
                )
            unperformed_events = [
                item for item in events_list if item.get("outcome") == "unperformed_only"
            ]
            if unperformed_events:
                ev_items = _joined_event_field(unperformed_events, "critical_item_names") or items
                ev_reports = _joined_event_field(unperformed_events, "report_time") or reports
                rep_part = f"报告时间：{ev_reports}；" if ev_reports else ""
                return (
                    f"危急值项目：{ev_items}；{rep_part}"
                    "已见未实施或计划性记录，本次材料中未见实际有效处置记录，请复核。"
                )
            intervals = _joined_values(facts, "actual_interval_hours")
            if dispositions and intervals:
                fmt_intervals = "、".join(_format_critical_interval_hours(v) for v in facts.get("actual_interval_hours", ()))
                return f"危急值项目：{items}；报告时间：{reports}；处置时间：{dispositions}；实际间隔 {fmt_intervals} 小时，规定时限 6 小时。"
            return f"危急值项目：{items}；报告时间：{reports}；本次材料中未见对应处置记录。"
        if dispositions:
            return f"危急值项目：{items}；报告后已找到危急值处置记录（{dispositions}）。"
        return f"危急值项目：{items}；报告时间：{reports}；未找到报告后的危急值处置记录。"
    return ""


def _transfusion_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id in {"LX0609-07-01-01", "LX0609-07-01-03"}:
        item_label = "输血前常规检查" if rule_id == "LX0609-07-01-01" else "输血前九项"
        if kind == "pretransfusion_items_complete":
            return (
                f"{item_label}均已完成，最晚检验时间为 "
                f"{facts.get('latest_test_time')}，早于输血时间 {facts.get('transfusion_time')}。"
            )
        key = {
            "pretransfusion_items_incomplete": "missing_items",
            "pretransfusion_tests_after_transfusion": "late_items",
            "pretransfusion_test_time_missing": "missing_time_items",
        }.get(kind)
        if rule_id == "LX0609-07-01-03" and kind == "pretransfusion_tests_outside_current_stay":
            key = "outside_current_stay_items"
        if key:
            items = _field_labels(facts, key, _TRANSFUSION_ITEM_LABELS)
            prefix = {
                "pretransfusion_items_incomplete": f"{item_label}缺少",
                "pretransfusion_tests_after_transfusion": "以下检验晚于输血时间",
                "pretransfusion_test_time_missing": "以下检验缺少可核对的报告时间",
                "pretransfusion_tests_outside_current_stay": "以下检验不属于本次住院可用的输血前九项",
            }[kind]
            finding = f"{prefix}：{items}。" if items else ""
            if rule_id == "LX0609-07-01-03" and facts.get("unconfirmed_record_count"):
                checked_count = len(facts["event_checks"])
                unknown_count = facts["unconfirmed_record_count"]
                return (
                    f"已核对可确认实施的 {checked_count} 笔输血；另 {unknown_count} 份输血记录的实施事实尚无法确认。"
                    "以下缺陷仅针对已确认实施的事件。" + finding
                )
            return finding

    if rule_id == "LX0609-07-01-02":
        if kind == "pretransfusion_assessment_complete":
            application_time = str(facts.get("application_time") or "")
            transfusion_time = str(facts.get("transfusion_time") or "")
            timing = (
                f"申请时间 {application_time}，实际输血时间 {transfusion_time}。"
                if application_time and transfusion_time
                else ""
            )
            return f"输血申请单已记录申请理由及输血前客观指标。{timing}"
        if kind in {
            "pretransfusion_assessment_missing",
            "pretransfusion_assessment_incomplete",
        }:
            missing = _field_labels(facts, "missing_fields", _TRANSFUSION_FIELD_LABELS)
            if kind == "pretransfusion_assessment_missing":
                return "已开立输血医嘱，但未找到可核对的输血前评估记录。"
            return f"输血前评估缺少：{missing}。" if missing else ""
        if kind == "pretransfusion_assessment_time_conflict":
            application_time = str(facts.get("application_time") or "")
            transfusion_time = str(facts.get("transfusion_time") or "")
            elapsed = facts.get("elapsed_minutes")
            return (
                f"输血申请时间 {application_time} 晚于实际输血时间 {transfusion_time}"
                f" {elapsed} 分钟，时间顺序存在冲突。"
            )
        if kind == "pretransfusion_assessment_time_unavailable":
            missing = _field_labels(
                facts,
                "missing_time_fields",
                {
                    "application_time": "输血申请时间",
                    "transfusion_time": "实际输血时间",
                },
            )
            return f"缺少{missing}，暂无法核对输血前评估时序。" if missing else ""

    if rule_id == "LX0609-07-02-01":
        if kind == "transfusion_course_record_present":
            return f"已找到可核对的输血病程记录（{facts.get('record_count', 0)} 份）。"
        if kind == "transfusion_course_record_missing":
            checked = _field_labels(facts, "checked_sources", _TRANSFUSION_SOURCE_LABELS)
            return f"已核对{checked}，未找到输血病程记录。" if checked else ""

    if rule_id == "LX0609-07-02-02":
        if kind == "transfusion_component_unresolved":
            return "现有记录的实际成分暂无法可靠确认，请复核或重试；不要据此补写记录。"
        if kind == "transfusion_course_record_complete":
            return "输血病程已记录指征、起止时间、血液成分、输注量、过程观察及反应处理。"
        if kind == "transfusion_course_record_incomplete":
            raw_missing = facts.get("missing_fields")
            record_count = facts.get("record_count")
            incomplete_record_count = facts.get("incomplete_record_count")
            raw_counts = facts.get("missing_field_record_counts")
            if (
                isinstance(raw_missing, list)
                and type(record_count) is int
                and record_count > 0
                and type(incomplete_record_count) is int
                and 0 < incomplete_record_count <= record_count
                and isinstance(raw_counts, Mapping)
            ):
                field_phrases = {
                    "reason_or_indication": "缺少输血原因或指征",
                    "start_and_end_time": "缺少输血开始及结束时间",
                    "component": "未明确记录实际输注血液成分",
                    "dose": "缺少输注量",
                    "process_observation": "缺少输血过程观察",
                    "reaction_and_handling": "缺少输血反应及处理",
                    "clinical_effect": "缺少输注效果",
                }
                details = [
                    f"{raw_counts[field]} 份{field_phrases[field]}"
                    for field in raw_missing
                    if field in field_phrases
                    and type(raw_counts.get(field)) is int
                    and raw_counts[field] > 0
                ]
                if details:
                    unresolved_count = facts.get("unresolved_component_record_count")
                    unresolved_note = (
                        f"另有{unresolved_count}份输血记录的成分尚待核验。"
                        if type(unresolved_count) is int and unresolved_count > 0 else ""
                    )
                    return (
                        f"共核对 {record_count} 份输血病程记录，其中 "
                        f"{incomplete_record_count} 份存在缺项："
                        f"{'；'.join(details)}。{unresolved_note}"
                    )
            if isinstance(raw_missing, list) and raw_missing == ["component"]:
                return "输血记录单未明确记录实际输注血液成分。"
            missing = _field_labels(facts, "missing_fields", _TRANSFUSION_FIELD_LABELS)
            return f"输血病程记录缺少：{missing}。" if missing else ""

    if rule_id == "LX0609-07-03-01":
        if kind == "posttransfusion_evaluation_complete":
            elapsed = facts.get("elapsed_hours")
            interval = f"，间隔 {elapsed:g} 小时" if isinstance(elapsed, (int, float)) else ""
            return (
                f"已在输血结束后 24 小时内完成效果评价{interval}"
                f"（结束时间 {facts.get('transfusion_end_time')}；评价时间 {facts.get('evaluation_time')}）。"
            )
        if kind == "posttransfusion_evaluation_missing":
            checked = _field_labels(facts, "checked_sources", _TRANSFUSION_SOURCE_LABELS)
            return f"已核对{checked}，未找到输血结束后 24 小时内的效果评价。" if checked else ""

    if rule_id == "LX0609-07-04-01":
        if kind == "intraoperative_transfusion_absent":
            return "手术记录和麻醉记录均未提示术中输血，本质控点不适用。"
        if kind == "transfusion_comparison_material_missing":
            missing = _field_labels(facts, "missing_sources", _TRANSFUSION_SOURCE_LABELS)
            return f"暂缺{missing}，无法完成术中输血三方一致性核对。" if missing else ""
        if kind == "transfusion_comparison_fields_missing":
            raw_missing = facts.get("missing_fields_by_source")
            if not isinstance(raw_missing, Mapping):
                return ""
            details = []
            for source, fields in raw_missing.items():
                if source not in _TRANSFUSION_SOURCE_LABELS or not isinstance(fields, list):
                    continue
                field_labels = "、".join(
                    _TRANSFUSION_FIELD_LABELS[field]
                    for field in fields
                    if field in _TRANSFUSION_FIELD_LABELS
                )
                if field_labels:
                    details.append(f"{_TRANSFUSION_SOURCE_LABELS[source]}缺少{field_labels}")
            return f"{'；'.join(details)}，无法完成三方一致性核对。" if details else ""
        fields_key = (
            "checked_fields" if kind == "transfusion_records_consistent" else "differing_fields"
        )
        fields = _field_labels(facts, fields_key, _TRANSFUSION_FIELD_LABELS)
        if kind == "transfusion_records_consistent" and fields:
            return f"手术记录、麻醉记录和术后首次病程记录中的{fields}一致。"
        if kind == "transfusion_records_inconsistent" and fields:
            return f"手术记录、麻醉记录和术后首次病程记录中的{fields}不一致。"
    return ""


def _discharge_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id == "LX0609-08-01-04" and kind == "malignant_diagnosis_applicability_uncertain":
        return f"已读取诊断，其中{facts.get('uncertain_diagnosis_count')}条的恶性性质尚不明确，暂不能确定本条出院治疗计划质控是否适用。请通过证据定位复核相关诊断。"

    if rule_id == "LX0609-08-01-04" and kind == "malignant_discharge_plan_early_discharge_not_applicable":
        return "已核对出院记录及相关诊疗资料：患者主动要求提前出院、本次住院尚未开展实质性抗肿瘤治疗，且出院记录已载明院外继续诊治建议，本条肿瘤出院治疗计划规则不适用。"

    if rule_id == "LX0609-08-01-04" and kind == "malignant_discharge_plan_check":
        if facts.get("requirement_met") is False:
            return "已确认出院诊断包含恶性肿瘤，但出院记录未写明出院后肿瘤相关治疗或随访安排。"

    if rule_id == "LX0609-08-01-01" and kind == "discharge_record_timeliness_check":
        conflict_times = facts.get("conflicting_discharge_times")
        if isinstance(conflict_times, list) and conflict_times:
            return (
                "发现多条权威出院时间："
                f"{'、'.join(str(value) for value in conflict_times)}；"
                "时间依据相互冲突，暂无法判断出院记录是否在出院后 24 小时内完成，"
                "请核对住院登记时间。"
            )
        interval = facts.get("actual_interval_hours")
        discharge_time = facts.get("discharge_time")
        record_time = facts.get("record_time")
        if discharge_time and not record_time:
            return (
                f"已取得权威出院时间 {discharge_time}，但未取得出院记录完成时间，"
                "暂无法判断是否在出院后 24 小时内完成。"
            )
        if record_time and not discharge_time:
            return (
                f"已取得出院记录完成时间 {record_time}，但未取得权威出院时间，"
                "暂无法判断是否在出院后 24 小时内完成。"
            )
        if not discharge_time and not record_time:
            return "未取得权威出院时间和出院记录完成时间，暂无法核对 24 小时完成时限。"
        if isinstance(interval, (int, float)) and interval < 0:
            lead_duration = _format_exact_elapsed_duration(
                started_at=facts.get("record_time"),
                finished_at=facts.get("discharge_time"),
                threshold_hours=None,
            )
            return (
                "出院记录于出院前 "
                f"{lead_duration or f'{abs(interval):g} 小时'}完成"
                f"（记录时间 {facts.get('record_time')}；出院时间 {facts.get('discharge_time')}），"
                "满足出院后 24 小时内完成的要求。"
            )
        exact_duration = _format_exact_elapsed_duration(
            started_at=facts.get("discharge_time"),
            finished_at=facts.get("record_time"),
            threshold_hours=facts.get("threshold_hours", 24),
        )
        return (
            f"出院时间 {facts.get('discharge_time')}，出院记录时间 {facts.get('record_time')}，"
            f"实际间隔 {exact_duration or f'{interval} 小时'}，规定时限 24 小时。"
        )

    if rule_id == "LX0609-08-01-02" and kind == "discharge_medication_extraction_pending":
        pending_text = _pending_discharge_medication_text(facts)
        if pending_text:
            return pending_text
        return {
            "unknown": "已读取出院医嘱，但带药信息的语义仍无法可靠确认，请复核原文中的药名、剂量、途径及用药时间。",
            "data_gap": "出院医嘱超出当前单次核对范围，尚未完成带药信息提取，请核对该份出院记录。",
            "technical_error": "出院带药信息提取未成功，本次无法完成核对，请重试；不能据此认定病历缺少带药信息。",
        }.get(facts.get("extraction_state"), "")

    if rule_id == "LX0609-08-01-02" and kind == "discharge_medication_prescription_identity_gap":
        if facts.get("gap_reason") == "too_many_items":
            return "正式出院处方药物超过本次有界核对上限，暂无法完成药物集合一致性核对。"
        return (
            "已读取出院记录中的具体带药，但正式出院处方存在缺少药物名称的明细，"
            "暂无法完成药物集合一致性核对。"
            if facts.get("gap_reason") == "identity_missing"
            else "已读取出院记录中的具体带药，但正式出院处方资料不可用，暂无法完成药物集合一致性核对。"
        )

    if rule_id == "LX0609-08-01-02" and kind == "discharge_medication_completeness_check":
        missing = _field_labels(facts, "missing_fields", _DISCHARGE_MEDICATION_FIELD_LABELS)
        missing_drug_names = facts.get("missing_drug_names") or []
        parts = []
        explained = set()
        if missing_drug_names:
            parts.append("出院记录漏写正式出院处方药物：" + "、".join(missing_drug_names) + "。")
            explained.add("drug_name")
        for issue in facts.get("medication_issues", ()):
            field = issue["field"]
            dose_quote = issue.get("dose_quote")
            if issue["reason"] == "unit_missing":
                reason = f"写了剂量「{dose_quote}」，未写单位" if dose_quote else "写了剂量数值，未写单位"
            elif issue["reason"] == "unit_suspect":
                reason = f"剂量「{dose_quote}」单位疑似写错，请核对" if dose_quote else "剂量单位疑似写错，请核对"
            else:
                reason = "未写单次剂量" if field == "dose" else "未写" + _DISCHARGE_MEDICATION_FIELD_LABELS[field]
            parts.append(f"{issue['drug_name']}（原文「{issue['quote']}」）：{reason}。")
            explained.add(field)
        pending_text = _pending_discharge_medication_text(facts)
        if pending_text:
            parts.append("另有待核对项：" + pending_text)
        if parts:
            remaining = [
                _DISCHARGE_MEDICATION_FIELD_LABELS[field]
                for field in (facts.get("missing_fields") or [])
                if field not in explained
            ]
            if remaining:
                parts.append("另缺少字段：" + "、".join(remaining) + "。")
            return "".join(parts)
        return (
            f"共核对 {facts.get('medication_count')} 项出院带药，药名、剂量、途径及用药时间均完整。"
            if not missing
            else f"出院带药缺少字段：{missing}。"
        )

    if rule_id == "LX0609-08-01-03" and kind == "discharge_diagnosis_data_gap":
        death_scope = facts.get("diagnosis_scope") == "death"
        authority_label = "权威死亡诊断" if death_scope else "权威出院诊断"
        written_label = "书写死亡诊断" if death_scope else "出院记录诊断"
        gaps = []
        for field, label in (("authoritative_gap", authority_label), ("written_gap", written_label)):
            gap = facts.get(field)
            if gap == "scope_conflict":
                gaps.append("死亡与存活状态或终末诊断类型存在冲突")
            elif gap == "scope_unknown":
                gaps.append("缺少可靠的死亡或出院诊断适用范围依据")
            elif gap == "diagnoses_missing":
                gaps.append(f"未取得{label}")
            elif gap == "name_missing":
                gaps.append(f"{label}存在缺少名称的记录")
            elif gap == "order_missing":
                gaps.append(f"{label}缺少可靠排列序号")
            elif gap == "order_invalid":
                gaps.append(f"{label}排列序号无效或重复")
            elif gap == "equivalence_unresolved":
                gaps.append(f"{label}中部分名称与{authority_label}是否为同一诊断尚无法可靠确认")
            elif gap == "version_conflict":
                gaps.append("出院记录存在多个版本且诊断不一致，无法确定最终版本")
        return "；".join(gaps) + "，暂时无法完成诊断内容及顺序核对。"

    if rule_id == "LX0609-08-01-03" and kind == "discharge_main_diagnosis_check":
        death_scope = facts.get("diagnosis_scope") == "death"
        authority_label = "权威死亡诊断" if death_scope else "权威出院诊断"
        written_label = "书写死亡诊断" if death_scope else "出院记录"
        if facts.get("main_consistent") is True:
            return (
                f"诊断内容一致；{authority_label}首位为“{facts.get('authoritative_main')}”，"
                f"{written_label}标记的主诊断为“{facts.get('written_main')}”，主要诊断选择一致。"
                "出院记录诊断未提供排列序号，其余诊断未核对顺序。"
            )
        return (
            f"诊断内容一致，但{authority_label}首位为“{facts.get('authoritative_main')}”，"
            f"{written_label}标记的主诊断为“{facts.get('written_main')}”，主要诊断选择不一致。"
        )

    if rule_id == "LX0609-08-01-03" and kind == "discharge_diagnosis_consistency_check":
        death_scope = facts.get("diagnosis_scope") == "death"
        authority_label = "权威死亡诊断" if death_scope else "权威出院诊断"
        written_label = "书写死亡诊断" if death_scope else "出院记录诊断"
        authority = _joined_values(facts, "authoritative_diagnoses")
        written = _joined_values(facts, "written_diagnoses")
        if facts.get("order_comparable") is False:
            return f"{authority_label}包含“{authority}”，{written_label}包含“{written}”，两者内容不一致；顺序尚无法核对，以上列示不代表诊断排列顺序。"
        state = "一致" if facts.get("diagnoses_consistent") is True else "不一致"
        pairs = facts.get("equivalent_pairs")
        pair_note = (
            "其中" + "、".join(f"“{pair[1]}”与“{pair[0]}”" for pair in pairs)
            + "表述不同但为同一诊断。"
            if isinstance(pairs, list) and pairs and all(isinstance(pair, list) and len(pair) == 2 for pair in pairs)
            else ""
        )
        return f"{authority_label}为“{authority}”，{written_label}为“{written}”，两者顺序及内容{state}。{pair_note}"
    return ""


def _predischarge_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    discharge_body_gap = discharge_course_body_gap_display(rule_id, facts)

    if discharge_body_gap is not None:
        return discharge_body_gap[1]

    discharge_time_gap = discharge_course_time_gap_display(rule_id, facts)

    if discharge_time_gap is not None:
        return discharge_time_gap[1]

    discharge_approval_gap = discharge_approval_gap_display(rule_id, facts)

    if discharge_approval_gap is not None:
        return discharge_approval_gap[3]

    if rule_id == "LX0609-08-02-01" and kind == "predischarge_course_presence_check":
        state = "已找到" if facts.get("course_present") is True else "未找到"
        return f"出院日期 {facts.get('discharge_date')}；已核对 {_joined_values(facts, 'checked_dates')}，{state}出院前病程记录。"

    if rule_id == "LX0609-08-02-02" and kind == "senior_discharge_approval_missing":
        count = facts.get("window_course_count")
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            return (
                f"出院日期 {facts.get('discharge_date')}；{_joined_values(facts, 'checked_dates')} 共有 {count} 份病程记录，"
                "均未记录上级医师同意出院的意见。"
            )
    return ""


def _death_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if kind == "death_discussion_timeliness_check":
        exact_duration = _format_exact_elapsed_duration(
            started_at=facts.get("death_time"),
            finished_at=facts.get("discussion_time"),
            threshold_hours=facts.get("threshold_hours"),
        )
        return (
            f"死亡时间 {facts.get('death_time')}，死亡病历讨论时间 {facts.get('discussion_time')}，"
            f"实际间隔 {exact_duration or str(facts.get('actual_interval_hours')) + '小时'}，"
            "规定时限 168 小时。"
        )
    if kind == "death_discussion_missing_after_deadline":
        return f"患者于 {facts.get('death_time')} 死亡，超过 7 天仍未找到死亡病历讨论记录。"
    if kind == "death_discussion_window_not_mature":
        remaining_seconds = facts.get("remaining_seconds")
        remaining_text = (
            f"，尚余 {int(remaining_seconds) // 3600} 小时"
            if isinstance(remaining_seconds, int) and remaining_seconds > 0
            else ""
        )
        evaluation_text = (
            f"当前评价时间 {facts.get('evaluation_time')}"
            if facts.get("evaluation_time")
            else f"当前评价日期 {facts.get('evaluation_date')}（无具体时刻）"
        )
        return (
            f"死亡时间 {facts.get('death_time')}，死亡后7天截止时间 "
            f"{facts.get('deadline_time')}；{evaluation_text}{remaining_text}，"
            "尚未到评价时点。"
        )
    if kind == "death_discussion_evaluation_horizon_unavailable":
        if facts.get("issue") == "authoritative_time_conflict":
            return (
                f"死亡事实已确认（死亡时间 {facts.get('death_time')}），"
                "但死亡时间与评价时点顺序冲突，暂无法核对死亡后7天时限。"
            )
        return (
            f"死亡事实已确认（死亡时间 {facts.get('death_time')}），"
            "但缺少唯一评价时点，暂无法核对死亡后7天时限。"
        )
    return ""


def _continuity_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if (
        rule_id in {"LX0609-10-02-01", "LX0609-10-02-02"}
        and kind == "transfer_event_association_gap"
    ):
        display = transfer_event_association_gap_display(facts)
        return display[1] if display is not None else ""

    if rule_id == "LX0609-10-03-01" and kind in {
        "invasive_procedure_record_missing", "invasive_procedure_record_complete",
    }:
        procedures = facts.get("procedures")
        if not isinstance(procedures, list) or not procedures:
            return ""
        if kind == "invasive_procedure_record_complete":
            return "已核对有创操作：" + "、".join(procedures) + "，操作后 3 天内均有对应操作记录。"
        missing = facts.get("missing_procedures")
        if not isinstance(missing, list) or not missing:
            return ""
        return (
            f"共核对 {len(procedures)} 项有创操作，以下操作在操作当日起 3 天内的病程或手术记录中"
            "未找到对应操作记录：" + "、".join(missing) + "。"
        )

    if rule_id == "LX0609-10-01-01" and kind == "physician_signature_timeline_incomplete":
        missing_parts = [
            f"{facts.get(key)}份缺少{label}"
            for key, label in (
                ("missing_title_count", "文书标题"),
                ("missing_time_count", "记录时间"),
                ("missing_signature_count", "医师签名"),
            )
            if facts.get(key)
        ]
        if facts.get("ambiguous_signature_count"):
            missing_parts.append(f"{facts.get('ambiguous_signature_count')}份已读取多人签名，但无法区分经治医师")
        return (
            f"已读取{facts.get('daily_course_record_count')}份病程记录，"
            f"其中已识别普通病程{facts.get('eligible_daily_course_count')}份；"
            f"{'、'.join(missing_parts)}，暂无法确认经治医师变更及交接班完成时限。"
        )

    if rule_id == "LX0609-10-01-01" and kind == "physician_handoff_timeliness_check":
        return f"经治医师变更时间 {facts.get('change_time')}；交班记录时间：{_joined_values(facts, 'handoff_times') or '未找到'}；接班记录时间：{_joined_values(facts, 'handover_times') or '未找到'}，接班时限 24 小时。"

    if rule_id == "LX0609-10-01-01" and kind == "physician_handoff_multi_event_check":
        events = facts.get("events")
        if not isinstance(events, list):
            return ""
        event_findings: list[str] = []
        for event in events:
            if not isinstance(event, Mapping):
                return ""
            position = event.get("event_position")
            change_time = event.get("change_time")
            handoff_time = event.get("handoff_time")
            handover_time = event.get("handover_time")
            outcome = event.get("outcome")
            prefix = f"第{position}次变更（{change_time}）"
            if outcome == "handoff_missing":
                detail = "缺少交班记录"
            elif outcome == "handover_missing":
                detail = f"交班记录 {handoff_time}，缺少接班记录"
            elif outcome == "handover_window_not_mature":
                detail = f"交班记录 {handoff_time}，接班评价窗口尚未到期"
            elif outcome == "handover_window_unresolved":
                detail = f"交班记录 {handoff_time}，接班评价终点尚未确认，待核验"
            elif outcome in {"completed_within_threshold", "handover_late"}:
                duration = _format_exact_elapsed_duration(
                    started_at=change_time,
                    finished_at=handover_time,
                    threshold_hours=24,
                )
                detail = (
                    f"交班记录 {handoff_time}，接班记录 {handover_time}，"
                    f"变更后{duration}完成"
                )
            else:
                return ""
            event_findings.append(f"{prefix}：{detail}")
        return f"共核对 {len(events)} 次经治医师变更：" + "；".join(event_findings) + "。"

    if rule_id == "LX0609-10-01-01" and kind == "physician_handoff_association_failed":
        return (
            f"检测到 {facts.get('change_event_count')} 次经治医师变更，"
            f"已找到交班记录 {facts.get('handoff_record_count')} 份、"
            f"接班记录 {facts.get('handover_record_count')} 份；"
            "现有资料无法将交班、接班记录逐次唯一对应到每次变更，"
            "暂不判定是否在 24 小时内完成。"
        )

    if rule_id == "LX0609-10-01-01" and kind == "physician_handoff_record_time_missing":
        missing_parts: list[str] = []
        if facts.get("missing_handoff_time_count"):
            missing_parts.append(
                f"{facts.get('missing_handoff_time_count')}份交班记录"
            )
        if facts.get("missing_handover_time_count"):
            missing_parts.append(
                f"{facts.get('missing_handover_time_count')}份接班记录"
            )
        return (
            f"检测到 {facts.get('change_event_count')} 次经治医师变更；"
            f"已找到交班记录 {facts.get('handoff_record_count')} 份、"
            f"接班记录 {facts.get('handover_record_count')} 份，"
            f"其中{'、'.join(missing_parts)}缺少权威记录时间，暂无法逐次核对24小时时限。"
        )

    if rule_id == "LX0609-10-01-01" and kind == "physician_change_time_missing":
        return (
            f"检测到 {facts.get('change_event_count')} 次经治医师变更，"
            f"其中 {facts.get('missing_change_time_count')} 次缺少权威变更时间；"
            f"已找到交班记录 {facts.get('handoff_record_count')} 份、"
            f"接班记录 {facts.get('handover_record_count')} 份，"
            "暂无法核对交接班完成时限。"
        )

    if rule_id == "LX0609-10-02-01" and kind == "transfer_record_timeliness_check":
        def timed_record_text(record_time: Any, interval_hours: Any) -> str:
            time_text = record_time or "未能关联到本次转科"
            interval_text = (
                f"间隔 {interval_hours} 小时"
                if isinstance(interval_hours, (int, float))
                else "间隔无法计算"
            )
            exact = _format_exact_elapsed_duration(
                started_at=facts.get("transfer_order_time"), finished_at=record_time,
                threshold_hours=24, preserve_microseconds=True,
            )
            # 小数小时可能将临界超时舍为24.0；展示既有权威时刻的精确间隔。
            if exact and "超时" in exact:
                interval_text = f"间隔 {exact}"
            return f"记录时间{time_text}，{interval_text}"

        return (
            f"转科医嘱时间 {facts.get('transfer_order_time')}；"
            "转入"
            f"{timed_record_text(facts.get('transfer_in_time'), facts.get('transfer_in_interval_hours'))}；"
            "转出"
            f"{timed_record_text(facts.get('transfer_out_time'), facts.get('transfer_out_interval_hours'))}；"
            "规定时限 24 小时。"
        )

    if rule_id == "LX0609-10-02-02" and kind == "transfer_record_presence_check":
        def association_text(associated: Any, value: Any) -> str:
            if associated is True:
                return f"已关联（{value}）"
            if associated is False:
                return "缺失"
            return "暂无法唯一关联"

        return (
            f"转科医嘱时间 {facts.get('transfer_order_time')}；"
            "转入记录"
            f"{association_text(facts.get('transfer_in_associated'), facts.get('transfer_in_time'))}；"
            "转出记录"
            f"{association_text(facts.get('transfer_out_associated'), facts.get('transfer_out_time'))}。"
        )

    if rule_id in {"LX0609-10-02-01", "LX0609-10-02-02"} and kind == "transfer_records_missing":
        return f"已确认转科医嘱 {facts.get('transfer_order_count')} 条，转入记录 {facts.get('transfer_in_count')} 份，转出记录 {facts.get('transfer_out_count')} 份；目标文书缺失。"
    return ""


def _tumor_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id == "LX0609-11-01-01":
        if facts.get("performed_surgery_confirmed") is not True:
            return ""
        consent_state = str(facts.get("consent_state") or "")
        if kind == "surgery_consent_document_missing" and consent_state == "missing":
            return "已确认实施手术，未检索到手术知情同意书。"
        if kind == "surgery_consent_body_missing" and consent_state == "blank":
            return "已确认实施手术，但手术知情同意书正文为空。"
        if kind == "surgery_consent_signature_missing" and consent_state == "signature_missing":
            role_labels = {"patient": "患者或代理人", "surgeon": "术者"}
            roles = facts.get("missing_signature_roles")
            if not isinstance(roles, list) or not roles:
                return ""
            labels_text = "、".join(
                role_labels[role] for role in roles if role in role_labels
            )
            if not labels_text:
                return ""
            return f"已确认实施手术，但手术知情同意书缺少{labels_text}签名。"
        return ""

    if rule_id == "LX0609-11-03-01":
        if kind == "transfusion_consent_present":
            return f"已确认本次输血具备输血知情同意书（{facts.get('consent_count', 0)} 份）。"
        if kind == "transfusion_consent_missing":
            return "已确认实施输血，但未找到对应的输血知情同意书。"

    if rule_id == "LX0609-11-03-02":
        if kind == "transfusion_consent_complete":
            return "输血知情同意书的必要内容、双方签名及分钟级签署时间均完整。"
        if kind == "transfusion_consent_incomplete":
            missing = _field_labels(facts, "missing_fields", _TRANSFUSION_FIELD_LABELS)
            return f"输血知情同意书缺少：{missing}。" if missing else ""
    return ""


def _documentation_finding(rule_id: str, facts: Mapping[str, Any], kind: str, status: str | None) -> str:
    if rule_id == "LX0609-12-02-01" and kind == "diagnosis_change_association_failed":
        diagnosis_record_count = facts.get("diagnosis_record_count")
        diagnosis_change_count = facts.get("diagnosis_change_count")
        association_issue = facts.get("association_issue")
        if (
            not isinstance(diagnosis_record_count, int)
            or isinstance(diagnosis_record_count, bool)
            or diagnosis_record_count <= 0
            or not isinstance(diagnosis_change_count, int)
            or isinstance(diagnosis_change_count, bool)
            or diagnosis_change_count < 0
        ):
            return ""
        if association_issue == "slot_missing":
            return (
                f"已读取 {diagnosis_record_count} 条诊断记录，"
                "但诊断类别或序号缺失，无法确定修改顺序。"
            )
        if association_issue == "same_time_conflict":
            return (
                f"已读取 {diagnosis_record_count} 条诊断记录，"
                "同一诊断类别和序号在同一时刻出现不同诊断，无法确定修改顺序。"
            )
        if association_issue == "multiple_changes_unresolved":
            return (
                f"已读取 {diagnosis_record_count} 条诊断记录，"
                f"识别到 {diagnosis_change_count} 次诊断修改；"
                "多次修改无法与对应病程逐次唯一关联。"
            )
        return ""

    if rule_id == "LX0609-12-02-01" and kind == "diagnosis_change_documentation_time_missing":
        diagnosis_change_count = facts.get("diagnosis_change_count")
        untimed_document_count = facts.get("untimed_document_count")
        if (
            not isinstance(diagnosis_change_count, int)
            or isinstance(diagnosis_change_count, bool)
            or diagnosis_change_count <= 0
            or not isinstance(untimed_document_count, int)
            or isinstance(untimed_document_count, bool)
            or untimed_document_count <= 0
            or facts.get("issue") != "candidate_document_time_missing"
        ):
            return ""
        return (
            f"已读取 {untimed_document_count} 份含修改理由和诊断依据的病程，"
            "但缺少权威记录时间，无法确认是否在诊断修改后完成。"
        )

    if rule_id == "LX0609-12-01-02":
        if kind in {"copy_semantic_review_passed", "copy_template_shell_only", "copy_duplicate_save_suspected"}:
            return _017_high_similarity_compliant_finding(facts)
        if kind != "copy_similarity_threshold_exceeded":
            return ""
        source_types = facts.get("copy_document_sources")
        record_times = facts.get("copy_document_record_times")
        similarity = facts.get("copy_similarity")
        threshold = facts.get("copy_similarity_threshold")
        if (
            not isinstance(source_types, list)
            or len(source_types) != 2
            or any(
                value not in {"daily_course_record", "senior_course_record"}
                for value in source_types
            )
            or not isinstance(record_times, list)
            or len(record_times) != 2
            or not all(isinstance(value, str) and value for value in record_times)
            or not isinstance(similarity, (int, float))
            or not isinstance(threshold, (int, float))
            or float(similarity) < float(threshold)
        ):
            return ""
        source_labels = {
            "daily_course_record": "日常病程记录",
            "senior_course_record": "上级医师查房记录",
        }
        similarity_percent = f"{round(float(similarity) * 100, 2):g}%"
        threshold_percent = f"{round(float(threshold) * 100, 2):g}%"
        finding = (
            f"{source_labels[source_types[0]]}（{record_times[0]}）与"
            f"{source_labels[source_types[1]]}（{record_times[1]}）全文相似度 "
            f"{similarity_percent}，达到判定阈值 {threshold_percent}。"
        )
        match_pairs = facts.get("copy_match_pairs")
        if isinstance(match_pairs, list) and len(match_pairs) > 1:
            finding += f"另有 {len(match_pairs) - 1} 组病程记录达到判定阈值。"
        return finding

    if rule_id == "LX0609-12-02-01" and kind == "diagnosis_change_documentation_check":
        state = "均已记录" if facts.get("reason_recorded") and facts.get("basis_recorded") else "未完整记录"
        return f"共识别 {facts.get('diagnosis_change_count')} 次诊断修正或补充，修改理由和诊断依据{state}。"
    return ""


# 本表同时限定可展示的规则及文案归属。未登记的规则沿用通用提示。
_FINDING_RENDERERS = {
    "LX0609-01-01-01": _timeliness_finding,
    "LX0609-01-02-01": _timeliness_finding,
    "LX0609-02-01-01": _timeliness_finding,
    "LX0609-02-01-02": _timeliness_finding,
    "LX0609-02-01-04": _timeliness_finding,
    "LX0609-09-01-01": _timeliness_finding,
    "LX0609-02-01-03": _stable_course_finding,
    "LX0609-02-01-05": _critical_course_finding,
    "LX0609-03-01-01": _consultation_finding,
    "LX0609-03-01-02": _consultation_finding,
    "LX0609-03-01-03": _consultation_finding,
    "LX0609-03-01-04": _consultation_quality_finding,
    "LX0609-03-02-01": _difficult_case_finding,
    "LX0609-04-01-01": _surgery_finding,
    "LX0609-04-01-02": _surgery_finding,
    "LX0609-04-01-03": _surgery_finding,
    "LX0609-04-02-01": _surgery_finding,
    "LX0609-04-02-03": _surgery_finding,
    "LX0609-04-02-04": _surgery_finding,
    "LX0609-04-02-05": _surgery_finding,
    "LX0609-04-02-06": _surgery_finding,
    "LX0609-04-02-07": _surgery_finding,
    "LX0609-04-04-02": _anesthesia_finding,
    "LX0609-04-04-03": _anesthesia_finding,
    "LX0609-04-05-01": _postoperative_finding,
    "LX0609-04-05-02": _postoperative_finding,
    "LX0609-04-05-03": _postoperative_finding,
    "LX0609-05-01-01": _medication_finding,
    "LX0609-05-01-02": _medication_finding,
    "LX0609-05-01-03": _medication_finding,
    "LX0609-05-01-04": _medication_finding,
    "LX0609-05-01-05": _medication_finding,
    "LX0609-05-01-06": _medication_finding,
    "LX0609-05-02-01": _medication_finding,
    "LX0609-05-03-01": _medication_finding,
    "LX0609-06-01-02": _exam_execution_finding,
    "LX0609-06-01-04": _exam_followup_finding,
    "LX0609-06-01-05": _exam_followup_finding,
    "LX0609-06-03-03": _exam_followup_finding,
    "LX0609-06-03-04": _exam_followup_finding,
    "LX0609-06-02-02": _pathology_finding,
    "LX0609-06-02-03": _pathology_finding,
    "LX0609-06-04-01": _critical_value_finding,
    "LX0609-06-04-02": _critical_value_finding,
    "LX0609-07-01-01": _transfusion_finding,
    "LX0609-07-01-02": _transfusion_finding,
    "LX0609-07-01-03": _transfusion_finding,
    "LX0609-07-02-01": _transfusion_finding,
    "LX0609-07-02-02": _transfusion_finding,
    "LX0609-07-03-01": _transfusion_finding,
    "LX0609-07-04-01": _transfusion_finding,
    "LX0609-08-01-01": _discharge_finding,
    "LX0609-08-01-02": _discharge_finding,
    "LX0609-08-01-03": _discharge_finding,
    "LX0609-08-01-04": _discharge_finding,
    "LX0609-08-02-01": _predischarge_finding,
    "LX0609-08-02-02": _predischarge_finding,
    "LX0609-09-02-01": _death_finding,
    "LX0609-10-01-01": _continuity_finding,
    "LX0609-10-02-01": _continuity_finding,
    "LX0609-10-02-02": _continuity_finding,
    "LX0609-10-03-01": _continuity_finding,
    "LX0609-11-01-01": _tumor_finding,
    "LX0609-11-03-01": _tumor_finding,
    "LX0609-11-03-02": _tumor_finding,
    "LX0609-12-01-02": _documentation_finding,
    "LX0609-12-02-01": _documentation_finding,
}


def customer_finding_from_controlled_facts(
    *, rule_id: str, facts: Mapping[str, Any] | None, status: str | None = None
) -> str:
    """将已白名单化的受控事实投影为客户可核对短句，不接受原始病历正文。"""

    conflict_key = "result_conflict_record_times"
    if rule_id == "LX0609-06-01-04" and isinstance(facts, Mapping) and (
        conflict_key in facts
        or any(isinstance(item, Mapping) and conflict_key in item for item in facts.get("event_results") or ())
    ):
        # 检查结果与病程一致性提示附在结论末尾；finalizer 会按本函数重算结论，故在此追加。
        stripped = {key: value for key, value in facts.items() if key != conflict_key}
        if isinstance(facts.get("event_results"), list):
            stripped["event_results"] = [
                {key: value for key, value in item.items() if key != conflict_key}
                if isinstance(item, Mapping) else item
                for item in facts["event_results"]
            ]
        base = customer_finding_from_controlled_facts(rule_id=rule_id, facts=stripped, status=status)
        note = exam_result_conflict_note(rule_id=rule_id, status=str(status or ""), facts=facts)
        return f"{base}{note}" if base else ""

    if (
        rule_id in {"LX0609-04-05-01", "LX0609-04-05-02", "LX0609-04-05-03"}
        and isinstance(facts, Mapping)
        and facts.get("surgery_time_basis") == "begin_time"
    ):
        finding = customer_finding_from_controlled_facts(
            rule_id=rule_id,
            facts={key: value for key, value in facts.items() if key != "surgery_time_basis"},
            status=status,
        )
        note = "源库未提供手术结束时间，术后时间按手术开始时间推算。"
        return f"{finding}{note}" if finding else note

    if rule_id == "LX0609-08-01-05" and isinstance(facts, Mapping):
        if facts.get("verification_kind") == "discharge_course_pending":
            if facts.get("state") == "not_applicable":
                return "尚无出院记录，本次未启动诊疗经过内容核对。"
            return "当前出院诊疗经过或对照材料不足，尚无法完成内容核对。"
        if facts.get("verification_kind") == "discharge_course_content":
            labels = {"treatment": "具体诊疗措施", "evolution": "病情演变", "outcome": "疗效及转归"}
            missing = [f"第{c['document_index']}份出院记录的{labels[c['field']]}"
                       for c in facts["checks"] if c["state"] == "missing"]
            sources = {d["document_index"]: d["source"] for d in facts.get("documents", ())}
            omitted_labels = list(dict.fromkeys(
                _DISCHARGE_EVENT_LABELS.get(sources.get(e["document_index"]), "重要住院事件")
                for e in facts["events"] if any(m["state"] == "missing" for m in e["matches"])))
            uncertain = any(c["state"] == "uncertain" for c in facts["checks"]) or any(
                m["state"] == "uncertain" for e in facts["events"] for m in e["matches"])
            parts = []
            if missing:
                parts.append("未明确记录：" + "、".join(missing))
            if omitted_labels:
                parts.append("出院记录未提及住院期间的" + "、".join(omitted_labels))
            if uncertain:
                parts.append("另有内容关联尚不能可靠确认，需人工复核")
            review = facts.get("review", {})
            if any(s == "failed" for s in review.get("stages", {}).values()):
                parts.append("部分抽取或概述核对未完成，已确认的问题保留，其余内容尚不能判定")
            if review.get("unresolved_events"):
                parts.append("另有事件的重要性依据尚不能确认，未作为确定缺项")
            return "；".join(parts) + "。" if parts else "已逐份核对具体诊疗措施、病情演变、疗效及转归，并完成重要事件对照。"

    render = _FINDING_RENDERERS.get(rule_id)
    if render is None or not isinstance(facts, Mapping):
        return ""
    kind = str(facts.get("verification_kind") or facts.get("failure_kind") or "")
    return render(rule_id, facts, kind, status)


SafeTraceSink = Callable[[Mapping[str, Any]], None]


def _safe_code(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if _SAFE_CODE.fullmatch(text) else ""


def _trusted_catalog_identity(rule_id: str) -> tuple[str, str, str]:
    rule = get_luxian_0609_rule(rule_id)
    if not isinstance(rule, dict):
        raise ValueError("decision rule is missing from trusted catalog")
    catalog_id = str(rule.get("rule_id") or rule.get("rule_code") or "").strip().upper()
    if catalog_id != rule_id:
        raise ValueError("trusted catalog rule mismatch")
    name = str(rule.get("name") or rule.get("rule_name") or "").strip()
    if not name or len(name) > 120:
        raise ValueError("trusted catalog rule name is invalid")
    version = _safe_code(rule.get("rule_version") or rule.get("version")) or "v1"
    contract = next(
        (item for item in load_luxian_0609_rule_contracts() if item.rule_id == rule_id),
        None,
    )
    if contract is None or not _safe_code(contract.executor_key):
        raise ValueError("trusted rule contract is missing executor identity")
    return name, version, contract.executor_key


def _emit_safe_trace(
    sink: SafeTraceSink | None,
    *,
    decision: ReducedRuleDecision,
    executor_key: str,
) -> None:
    if sink is None:
        return
    payload = {
        "event": "customer_result_rendered",
        "rule_id": decision.rule_id,
        "snapshot_hash": decision.snapshot_hash,
        "decision_fingerprint": decision.decision_fingerprint,
        "reason_code": decision.reason_code,
        "fact_refs": decision.fact_refs,
        "evaluator_version": decision.evaluator_version,
        "executor_key": _safe_code(executor_key),
        "final_state": decision.final_state.value,
    }
    try:
        sink(payload)
    except Exception:
        return


def not_applicable_customer_message(
    *, rule_id: str, reason_code: str, facts: Mapping[str, Any] | None = None,
) -> tuple[str, str, str]:
    """查询既有不适用文案；离线诊断无需因此加载目录背后的执行/资料组件。"""
    if (
        rule_id == "LX0609-06-01-05"
        and reason_code == "trigger_absent_complete"
        and isinstance(facts, Mapping)
        and facts.get("verification_kind") == "exam_lab_requirement_checked"
    ):
        # 同一不适用原因也用于已有报告但没有本规则需分析的阳性结果。
        # 只解释执行器已确认的事实，不重新判定阳性或业务状态。
        event_finding = customer_finding_from_controlled_facts(rule_id=rule_id, facts=facts)
        if event_finding:
            return event_finding, "已逐次核对CT/MRI报告及各次检查的适用情况。", "本项不适用，无需据此补写分析记录。"
        if facts.get("report_time") and facts.get("positive_state") in {"negative", "not_relevant"}:
            return (
                "已核对CT/MRI报告，未检出需分析的阳性结果，本项不适用。",
                "已核对CT/MRI报告；本次判定未发现属于本规则分析范围的阳性结果。",
                "本项不适用，无需据此补写分析记录。",
            )
    return _RULE_NOT_APPLICABLE_MESSAGES.get(
        (rule_id, reason_code), _CUSTOMER_MESSAGES[CustomerFinalState.NOT_APPLICABLE],
    )


# LX0609-12-02-01 空证据定位说明的唯一文案所有者。
#
# 该规则的触发信号可以来自入院记录中的结构化修正/补充诊断声明。当该声明成立、
# 且病程未记录修改理由与诊断依据时，判定成立；但可引用的坐标只能指向入院记录，
# 而客户可见的文书正文按 `bundles/emr_view.py` 的诊断类型白名单不含该行。此时
# 不提供逐条证据定位，也不补弱坐标（会给客户“看起来可核对、实际无法核对”的假象），
# 而是在客户结论里说明为什么不提供证据定位。
_HANDBOOK_REPORT_RULE_LABELS = {
    "LX0609-06-01-03": "CT/MRI检查",
    "LX0609-06-03-02": "微生物培养检查",
    "LX0609-06-02-01": "病理检查",
}
_RESCUE_CONTENT_FIELD_LABELS = {
    "condition_change": "病情变化情况",
    "rescue_time": "抢救时间",
    "rescue_measures": "抢救措施",
    "rescue_outcome": "抢救结果",
    "participant_names": "参加抢救的医务人员姓名",
    "participant_titles": "参加抢救人员的专业技术职称",
}


_PREOP_FIELD_LABELS = {
    "brief_condition": "简要病情", "preop_diagnosis": "术前诊断",
    "surgical_indication": "手术指征", "planned_procedure": "拟施手术名称和方式",
    "planned_anesthesia": "拟施麻醉方式", "precautions": "注意事项",
    "surgeon_preop_visit": "术者术前查看患者情况",
    "preop_preparation": "术前准备", "surgical_plan": "手术方案",
    "risk_and_prevention": "风险及防范", "participants_with_titles": "参加人员及职称",
    "specific_opinions": "具体讨论意见", "chair_summary": "主持人小结",
    "discussion_date": "讨论日期", "recorder_signature": "记录者签名",
}


def exam_result_conflict_note(
    *, rule_id: str, status: str, facts: Mapping[str, Any] | None,
) -> str:
    """06-01-04 检查结果与病程一致性提示（用户口径 2026-10-12）：只作核实提示，不改变判定。"""
    if rule_id != "LX0609-06-01-04" or status == "technical_error" or not isinstance(facts, Mapping):
        return ""

    def described(times: Any) -> str:
        if not isinstance(times, list) or not times:
            return ""
        return "、".join(str(item) for item in times)

    parts: list[str] = []
    event_results = facts.get("event_results")
    if isinstance(event_results, list) and event_results:
        for item in event_results:
            if not isinstance(item, Mapping):
                continue
            times = described(item.get("result_conflict_record_times"))
            if times:
                parts.append(
                    f"第{item.get('event_position')}次检查（报告时间 {item.get('report_time') or '待核实'}）"
                    f"记录时间 {times} 的病程"
                )
    else:
        times = described(facts.get("result_conflict_record_times"))
        if times:
            parts.append(f"记录时间 {times} 的病程")
    if not parts:
        return ""
    return "另：" + "；".join(parts) + "对检查结果的描述与报告内容不一致，请核实。"


def preop_laterality_conflict_note(
    *, rule_id: str, status: str, facts: Mapping[str, Any] | None,
) -> str:
    """078 侧别冲突只作核实提示，不改变判定。"""
    if rule_id != "LX0609-04-01-04" or status == "technical_error" or not isinstance(facts, Mapping):
        return ""
    conflicts = facts.get("laterality_conflicts")
    if not isinstance(conflicts, list) or not conflicts:
        return ""
    parts = [
        f"拟施手术为{item.get('planned_side')}侧、手术记录为{item.get('performed_side')}侧".replace("双侧侧", "双侧")
        for item in conflicts
        if isinstance(item, Mapping)
    ]
    return ("另：术前小结与手术记录的手术侧别不一致（" + "；".join(parts) + "），请核实。") if parts else ""


def preop_summary_customer_message(
    *, rule_id: str, status: str, facts: Mapping[str, Any] | None,
) -> tuple[str, str, str] | None:
    """只解释执行器确认缺项，不从单份文书缺项重新推导同台手术结论。"""
    if (
        rule_id in {"LX0609-04-01-04", "LX0609-04-01-05"}
        and status == "data_gap"
        and isinstance(facts, Mapping)
        and facts.get("verification_kind") == "preop_fact_extraction_invalid"
    ):
        document = "术前小结" if rule_id == "LX0609-04-01-04" else "术前讨论记录"
        field_labels = _PREOP_FIELD_LABELS
        invalid = facts.get("invalid_fields")
        names = "、".join(
            field_labels[field]
            for field in (invalid if isinstance(invalid, list) else [])
            if field in field_labels
        )
        scope_text = f"（{names}）" if names else ""
        return (
            f"{document}的自动抽取结果未通过原文核验{scope_text}，本项暂无法判定。",
            "抽取内容与原文不一致或格式不符，已整体舍弃，未据此判定合规或不合规，"
            "也未把不合格的引用作为证据。",
            f"请人工核对{document}原文，或重新质控。",
        )
    if (
        rule_id == "LX0609-04-01-05" and status == "data_gap"
        and isinstance(facts, Mapping)
        and facts.get("verification_kind") == "preop_discussion_content_uncertain"
    ):
        uncertain = facts.get("uncertain_fields")
        if not isinstance(uncertain, list) or not uncertain or any(
            not isinstance(field, str) or field not in _PREOP_FIELD_LABELS for field in uncertain
        ):
            return None
        names = "、".join(_PREOP_FIELD_LABELS[field] for field in uncertain)
        return (
            f"术前讨论记录的{names}内容无法确认，本项暂无法判定。",
            "执行器已核对术前讨论记录，以上内容仍待确认，未将待确认项目计入确认缺项。",
            f"请人工核对术前讨论记录的{names}原文，确认后重新质控。",
        )
    if rule_id == "LX0609-04-01-05" and status == "non_compliant":
        discussion_labels = {
            field: _PREOP_FIELD_LABELS[field]
            for field in (
                "preop_preparation", "surgical_indication", "surgical_plan", "risk_and_prevention",
                "participants_with_titles", "specific_opinions", "chair_summary",
                "discussion_date", "recorder_signature",
            )
        }
        missing = facts.get("missing_fields") if isinstance(facts, Mapping) else None
        if (
            not isinstance(facts, Mapping)
            or facts.get("verification_kind") != "preop_content_incomplete"
            or not isinstance(missing, list) or not missing
            or any(not isinstance(field, str) or field not in discussion_labels for field in missing)
        ):
            return (
                "术前讨论记录被判为内容不完整，但本次结果未提供可核验的具体缺项。",
                "现有结果不足以说明缺少哪项内容，请核对原文或重新质控。",
                "请先确认具体缺项，不要仅凭此概括结论补写病历。",
            )
        text = "、".join(label for field, label in discussion_labels.items() if field in missing)
        return (
            f"术前讨论记录内容不完整，确认缺少：{text}。",
            "缺项来自执行器对术前讨论记录的核对，请结合对应原文查看。",
            f"请核对对应术前讨论记录，依据实际情况补充：{text}。"
            "已记录的项目无需重复补写，不得补造未发生的诊疗事实。",
        )
    if rule_id != "LX0609-04-01-04" or status not in {"non_compliant", "data_gap"}:
        return None
    labels = {
        "brief_condition": "简要病情", "preop_diagnosis": "术前诊断",
        "surgical_indication": "手术指征", "planned_procedure": "拟施手术名称和方式",
        "planned_anesthesia": "拟施麻醉方式", "precautions": "注意事项",
        "surgeon_preop_visit": "术者术前查看患者情况",
    }
    pending = facts.get("pending_fields") if isinstance(facts, Mapping) else None
    pending_text = (
        "、".join(label for field, label in labels.items() if field in pending)
        if isinstance(pending, list) and pending
        and all(isinstance(field, str) and field in labels for field in pending)
        else ""
    )
    pending_note = (
        f"另有{pending_text}在无法确认归属的术前小结中有记录，是否属于本手术待确认，"
        "不计入确认缺项，也不据此判定完整。"
        if pending_text
        else ""
    )
    uncertain = facts.get("uncertain_fields") if isinstance(facts, Mapping) else None
    uncertain_text = (
        "、".join(label for field, label in labels.items() if field in uncertain)
        if isinstance(uncertain, list) and uncertain
        and all(isinstance(field, str) and field in labels for field in uncertain)
        else ""
    )
    uncertain_note = (
        f"另有{uncertain_text}的内容无法确认，不计入确认缺项。" if uncertain_text else ""
    )
    if status == "data_gap" and isinstance(facts, Mapping) and facts.get("verification_kind") == "preop_summary_content_uncertain" and uncertain_text:
        return (
            f"术前小结的{uncertain_text}内容无法确认，本项暂无法判定。" + pending_note,
            "相关内容尚无法确认，不计入确认缺项。" + pending_note,
            f"请人工核对术前小结的{uncertain_text}原文，确认后重新质控。"
            + ("另请核对待确认字段所在文书与本手术的关联。" if pending_text else ""),
        )
    if status == "data_gap":
        if not pending_text or facts.get("verification_kind") != "preop_surgery_association_ambiguous":
            return None
        return (
            f"术前小结与手术的对应关系无法确认，{pending_text}待确认。",
            pending_note,
            "请先核对术前小结与对应手术的关联，确认后再重新质控。",
        )
    missing = facts.get("missing_fields") if isinstance(facts, Mapping) else None
    if (
        not isinstance(facts, Mapping)
        or facts.get("verification_kind") != "preop_content_incomplete"
        or not isinstance(missing, list) or not missing
        or any(not isinstance(field, str) or field not in labels for field in missing)
    ):
        return (
            "术前小结被判为内容不完整，但本次结果未提供可核验的具体缺项。",
            "现有结果不足以说明缺少哪项内容，请核对原文或重新质控。",
            "请先确认具体缺项，不要仅凭此概括结论补写病历。",
        )
    text = "、".join(label for field, label in labels.items() if field in missing)
    return (
        f"术前小结内容不完整，确认缺少：{text}。"
        + (f"{pending_text}待确认。" if pending_text else "") + uncertain_note,
        "本次核查在对应术前小结及已确认同台手术的关联材料中未找到上述内容。"
        "缺项为本次核查范围内的汇总，不表示每份相关文书均缺少全部项目。"
        + pending_note + uncertain_note,
        f"请核对对应手术的术前小结及相关原文，依据实际情况补充：{text}。"
        "已记录的项目无需重复补写，不得补造未发生的诊疗事实。",
    )


def _format_exam_060103_item(item: Mapping[str, Any]) -> str:
    name = str(item.get("event_name") or "CT/MRI检查").strip()
    issue = str(item.get("issue_kind") or "")
    result_text = str(item.get("report_result") or "").strip()
    report_time = str(item.get("report_time") or "").strip()
    order_status = str(item.get("order_status") or "").strip()
    time_part = (" " if result_text.endswith("。") else "，") + f"报告时间 {report_time}" if report_time else ""
    if issue == "report_present":
        return f"{name}：已见正式报告" + (f"（检查结果：{result_text}{time_part}）" if result_text else f"（已审核发布{time_part}）")
    if issue == "report_missing":
        return f"{name} 未匹配到对应报告（已执行检查，本次材料中未见对应的{name}报告）"
    if issue == "execution_unconfirmed":
        if order_status:
            return f"{name} 医嘱未匹配到对应报告（医嘱状态为“{order_status}”，尚不能确认是否已完成检查，本次材料中未见对应的{name}报告）"
        return f"{name} 医嘱未匹配到对应报告（检查是否已执行尚待确认，本次材料中未见对应的{name}报告）"
    if issue == "report_content_unavailable":
        return f"{name}：已有报告记录但尚无有效正式报告正文"
    if issue == "association_unresolved":
        return f"{name}：存在关联歧义，需复核" + (f"（候选报告结果：{result_text}{time_part}）" if result_text else "")
    if issue == "no_performed_event":
        return f"{name}：已取消或未实施，无需报告"
    return f"{name}：状态待核"


def _format_non_target_060103_item(item: Mapping[str, Any]) -> str:
    name = str(item.get("exam_name") or "非CT/MRI检查").strip()
    status_label = "正式报告" if item.get("report_status") == "formal_report" else "报告待完善"
    result_text = str(item.get("report_result") or "").strip()
    report_time = str(item.get("report_time") or "").strip()
    time_part = (" " if result_text.endswith("。") else "，") + f"报告时间 {report_time}" if report_time else ""
    res_part = f"，结果：{result_text}" if result_text else ""
    return f"{name}（{status_label}{res_part}{time_part}，非CT/MRI检查，未与CT/MRI医嘱配对）"


def _ct_mri_report_completeness_customer_message(
    *,
    status: str,
    facts: Mapping[str, Any],
) -> tuple[str, str, str] | None:
    event_count = facts.get("event_count")
    if status == "technical_error":
        if type(event_count) is not int or event_count < 0:
            event_count = len(facts.get("event_results") or ())
    elif type(event_count) is not int or event_count < 0:
        return None
    event_results = [
        item for item in facts.get("event_results", ())
        if isinstance(item, Mapping)
    ]
    target_items = [
        item for item in event_results
        if item.get("issue_kind") != "source_scope_incomplete"
    ]
    present_items = [
        item for item in target_items
        if item.get("event_status") == "compliant"
        and item.get("issue_kind") == "report_present"
    ]
    missing_items = [
        item for item in target_items
        if item.get("issue_kind") in {"report_missing", "execution_unconfirmed", "report_content_unavailable"}
    ]
    ambig_items = [
        item for item in target_items
        if item.get("issue_kind") == "association_unresolved"
    ]
    active_items = [
        item for item in target_items
        if item.get("issue_kind") != "no_performed_event"
    ]
    non_target_items = [
        item for item in (facts.get("non_target_reports") or ())
        if isinstance(item, Mapping)
    ]
    scope_gap_kind = str(facts.get("scope_gap_kind") or "")
    review_scope_complete = facts.get("review_scope_complete") is True

    detail_lines: list[str] = [
        f"{idx}. {_format_exam_060103_item(item)}"
        for idx, item in enumerate(active_items, 1)
    ]
    for nt in non_target_items:
        detail_lines.append(f"另见非CT/MRI检查报告：{_format_non_target_060103_item(nt)}")

    if status == "compliant":
        checked = len(present_items) or event_count
        if checked == 1 and present_items:
            item0 = present_items[0]
            name = str(item0.get("event_name") or "CT/MRI检查").strip()
            res = str(item0.get("report_result") or "").strip()
            findings = f"已核对 1 次{name}，已找到可读取的对应正式报告" + (f"（检查结果：{res}）" if res else "") + "。"
        else:
            findings = f"已核对{checked}次CT/MRI检查，均找到可读取的对应报告。"
        evidence = (
            "逐项核对结果：\n" + "\n".join(detail_lines)
            if detail_lines
            else "系统已按本次住院的业务键逐次关联检查主记录与正式报告。"
        )
        return findings, evidence, ""

    if status == "not_applicable":
        if non_target_items:
            nt_desc = "；".join(_format_non_target_060103_item(nt) for nt in non_target_items)
            findings = f"本次材料中未见需要核对报告完整性的CT/MRI检查事件；另见非目标检查报告：{nt_desc}。"
        else:
            findings = "本次材料中未见需要核对报告完整性的CT/MRI检查事件。"
        evidence = "检查医嘱、检查主记录及检查报告本次均已读取，未见已实施的CT/MRI检查。"
        if detail_lines:
            evidence += "\n" + "\n".join(detail_lines)
        return findings, evidence, ""

    if status == "data_gap":
        if scope_gap_kind in {"report_source_truncated", "exam_master_truncated", "order_source_truncated"}:
            prefix = f"本次材料中已见 {len(present_items)} 份CT/MRI正式报告；" if present_items else ""
            findings = prefix + "因相关检查资料本次读取结果截断，当前无法完整确认CT/MRI检查报告是否齐全。"
        elif ambig_items:
            ambig_names = "、".join(str(it.get("event_name") or "CT/MRI检查") for it in ambig_items)
            if present_items:
                present_desc = "、".join(
                    f"{it.get('event_name') or 'CT/MRI检查'}"
                    + (f"（{it.get('report_result')}）" if it.get("report_result") else "")
                    for it in present_items
                )
                findings = f"共核对 {len(active_items)} 条CT/MRI相关记录：已见 {len(present_items)} 份对应正式报告（{present_desc}），但 {ambig_names} 存在关联歧义，需复核。"
            else:
                findings = f"共核对 {len(active_items)} 条CT/MRI相关记录：{ambig_names} 存在关联歧义（业务键或医嘱对应不唯一），需复核。"
            if missing_items:
                names = "、".join(str(it.get("event_name") or "CT/MRI") for it in missing_items)
                findings += f"另有未匹配正式报告的记录（{names}）。"
        elif len(active_items) >= 2 and present_items and missing_items:
            present_desc = "、".join(
                f"{it.get('event_name') or 'CT/MRI检查'}"
                + (f"（{it.get('report_result')}）" if it.get("report_result") else "")
                for it in present_items
            )
            unmatched_names = "、".join(str(it.get("event_name") or "CT/MRI检查") for it in missing_items)
            findings = f"共核对 {len(active_items)} 项CT/MRI检查：已见 {len(present_items)} 份正式报告（{present_desc}），{len(missing_items)} 项未匹配到对应正式报告（{unmatched_names}）。"
            if not review_scope_complete and scope_gap_kind in {"exam_master_missing", "exam_master_unconfirmed"}:
                findings += "另检查主记录（exam_master）缺失或未确认，整次住院是否还有其他CT/MRI检查无法确认。"
        elif present_items and not missing_items and not ambig_items:
            if len(present_items) == 1:
                item0 = present_items[0]
                ename = str(item0.get("event_name") or "CT/MRI").strip()
                eres = str(item0.get("report_result") or "").strip()
                findings = (
                    f"本次材料中已见 1 份{ename}正式报告"
                    + (f"（检查结果：{eres}）" if eres else "")
                    + "，但检查主记录（exam_master）缺失或未确认，整次住院是否还有其他CT/MRI检查无法确认。"
                )
            else:
                names_desc = "、".join(
                    f"{it.get('event_name') or 'CT/MRI检查'}"
                    + (f"（{it.get('report_result')}）" if it.get("report_result") else "")
                    for it in present_items
                )
                findings = f"本次材料中已见 {len(present_items)} 份CT/MRI正式报告（{names_desc}），但检查主记录（exam_master）缺失或未确认，整次住院是否还有其他CT/MRI检查无法确认。"
        elif missing_items:
            unmatched_desc = "；".join(_format_exam_060103_item(it) for it in missing_items)
            if non_target_items:
                nt_desc = "；".join(_format_non_target_060103_item(nt) for nt in non_target_items)
                findings = f"{unmatched_desc}；另见非目标检查报告：{nt_desc}。"
            else:
                findings = f"{unmatched_desc}。"
            if not review_scope_complete and scope_gap_kind in {"exam_master_missing", "exam_master_unconfirmed"}:
                findings += "（检查主记录缺失或未确认，整次住院检查范围尚不能完全确认。）"
        elif scope_gap_kind == "exam_master_missing":
            if non_target_items:
                nt_desc = "；".join(_format_non_target_060103_item(nt) for nt in non_target_items)
                findings = f"检查主记录（exam_master）缺失或不可用，本次材料中未见CT/MRI检查医嘱或正式报告，整次住院是否还有其他CT/MRI检查无法确认；另见非目标检查报告：{nt_desc}。"
            else:
                findings = "检查主记录（exam_master）缺失或不可用，本次材料中未见CT/MRI检查医嘱或正式报告，整次住院是否还有其他CT/MRI检查无法确认。"
        elif scope_gap_kind == "report_source_unavailable":
            findings = "检查报告来源不可用，当前无法核对CT/MRI检查报告是否齐全。"
        else:
            findings = "当前无法完整确认CT/MRI检查报告是否齐全。"

        if detail_lines:
            evidence = "逐项核对明细：\n" + "\n".join(detail_lines) + "\n说明：资料缺口不等同于临床漏报告；检查主记录缺失或未确认时不能确认整次住院所有报告齐全。"
        else:
            evidence = "已核对当前可读取的检查资料，但存在检查主记录缺失、报告来源不可用或读取范围缺口；这不等同于临床漏报告。"
        suggestion = "请核对源系统报告、检查主记录（exam_master）及业务键，资料完整后重新质控；不得据此补写未核实的报告。"
        return findings, evidence, suggestion

    if status == "technical_error":
        query_error_messages = {
            "exam_master_query_error": "检查执行清单（exam_master）本次读取失败，暂无法确认住院期间全部应查项目是否齐全。",
            "report_source_query_error": "检查报告来源（exam_item_report）本次读取失败，暂无法确认全部检查报告是否齐全。",
            "order_source_query_error": "检查医嘱来源本次读取失败，暂无法确认全部已开立检查是否齐全。",
        }
        error_desc = query_error_messages.get(
            scope_gap_kind,
            "CT/MRI 检查相关数据源本次读取失败，暂无法完成报告完整性核对。",
        )
        read_parts: list[str] = []
        if present_items:
            if len(present_items) == 1:
                item0 = present_items[0]
                ename = str(item0.get("event_name") or "CT/MRI").strip()
                eres = str(item0.get("report_result") or "").strip()
                read_parts.append(
                    f"本次材料中已见 1 份{ename}正式报告"
                    + (f"（检查结果：{eres}）" if eres else "")
                )
            else:
                names_desc = "、".join(
                    f"{it.get('event_name') or 'CT/MRI检查'}"
                    + (f"（{it.get('report_result')}）" if it.get("report_result") else "")
                    for it in present_items
                )
                read_parts.append(
                    f"本次材料中已见 {len(present_items)} 份CT/MRI正式报告（{names_desc}）"
                )
        if missing_items:
            read_parts.append(
                "；".join(_format_exam_060103_item(it) for it in missing_items)
            )
        if ambig_items:
            ambig_names = "、".join(str(it.get("event_name") or "CT/MRI检查") for it in ambig_items)
            read_parts.append(f"{ambig_names}存在关联歧义")
        if non_target_items:
            nt_desc = "；".join(_format_non_target_060103_item(nt) for nt in non_target_items)
            read_parts.append(f"另见非目标检查报告：{nt_desc}")

        if read_parts:
            findings = "；".join(read_parts) + "；同时" + error_desc
        else:
            findings = error_desc
        if detail_lines:
            evidence = (
                "已读取到的检查明细：\n"
                + "\n".join(detail_lines)
                + "\n说明：本次执行中部分检查数据源发生查询异常，已保留上述已读取到的报告或记录摘要，未对整次住院报告完整性作出临床结论。"
            )
        else:
            evidence = "本次执行中检查主记录、检查报告或检查医嘱查询发生异常，未形成临床结论。"
        suggestion = "请排查数据源查询故障后重新质控。"
        return findings, evidence, suggestion

    return None


def handbook_customer_message(
    *,
    rule_id: str,
    status: str,
    facts: Mapping[str, Any] | None,
) -> tuple[str, str, str] | None:
    """渲染2026手册新增规则；只使用已白名单化的裁决事实。"""

    if not isinstance(facts, Mapping):
        return None
    normalized_rule_id = str(rule_id or "").strip().upper()
    normalized_status = str(status or "").strip().lower()
    if normalized_rule_id == "LX0609-06-01-03":
        return _ct_mri_report_completeness_customer_message(
            status=normalized_status,
            facts=facts,
        )
    if normalized_rule_id == "LX0609-06-01-01":
        count = facts.get("event_count")
        if type(count) is not int or facts.get("verification_kind") != "ct_order_course_review":
            return None
        if normalized_status == "compliant":
            return (
                f"已逐次核对{count}个CT/MRI检查事件，已执行事件的医嘱与对应病程描述一致。",
                "检查执行由本次事件材料确认，病程对应关系来自正文语义提取；Python校验引用并形成判定。",
                "",
            )
        issue_kinds = {
            item.get("issue_kind") for item in facts.get("event_results", ())
            if isinstance(item, Mapping)
        }
        if normalized_status == "not_applicable" and "course_not_yet_due" in issue_kinds:
            return (
                "CT/MRI报告出具尚未满24小时，病程暂未记载，暂不评价。",
                "当前为在院运行中质控，已执行检查的报告出具未满24小时，留待后续质控核对。",
                "",
            )
        if normalized_status == "non_compliant" and "course_record_missing" in issue_kinds:
            missing = sum(
                1 for item in facts.get("event_results", ())
                if isinstance(item, Mapping) and item.get("issue_kind") == "course_record_missing"
            )
            return (
                f"有{missing}次已执行的CT/MRI检查在本次住院病程中未见记载",
                "已读取本次住院全部病程记录，检查已有正式报告，但病程中未找到对应该次检查的记载。",
                "请在病程中补充该次检查的检查原因、结果及临床意义，保留修改痕迹；不得倒签。",
            )
        if normalized_status == "not_applicable":
            return (
                "当前材料中未发现需要核对的已执行CT/MRI检查事件。",
                "已读取相关医嘱、检查及病程资料，计划或已取消检查不作为已执行检查。",
                "",
            )
        if normalized_status == "data_gap":
            return _RULE_DATA_GAP_MESSAGES[normalized_rule_id]
        if normalized_status == "non_compliant":
            return _RULE_NON_COMPLIANT_MESSAGES[normalized_rule_id]
    label = _HANDBOOK_REPORT_RULE_LABELS.get(normalized_rule_id)
    if label is not None:
        event_count = facts.get("event_count")
        if type(event_count) is not int or event_count < 0:
            return None
        if normalized_rule_id == "LX0609-06-02-01":
            # 病理事件中还包含取消和关联未决的申请，事件总数不能充当报告份数。
            if normalized_status == "data_gap":
                if str(facts.get("reason_code") or "").strip().lower() == "evaluation_window_not_mature":
                    return _RULE_NOT_APPLICABLE_MESSAGES[
                        ("LX0609-06-02-01", "evaluation_window_not_mature")
                    ]
                if event_count == 0:
                    return (
                        "本次未见可核对的病理检查或报告，暂无法判断报告是否齐全。",
                        "本次材料中没有可核对的病理检查事件，不能据此认定未做检查或漏报。",
                        "请核对本次住院的病理申请与报告。",
                    )
                return _RULE_DATA_GAP_MESSAGES[normalized_rule_id]
            if normalized_status == "compliant":
                count = facts.get("report_count")
                if type(count) is not int or not 0 < count <= event_count:
                    return None
                return (f"本次材料中已见{count}份可读取的病理报告。", "已按病理检查编号核对所见报告。", "")
        if normalized_status == "compliant":
            event_results = [
                item for item in facts.get("event_results", ())
                if isinstance(item, Mapping)
            ]
            present_count = sum(
                1 for item in event_results
                if item.get("event_status") == "compliant"
                and item.get("issue_kind") == "report_present"
            )
            pending_due_count = sum(
                1 for item in event_results
                if item.get("event_status") == "not_applicable"
                and item.get("issue_kind") == "report_not_yet_due"
            )
            if normalized_rule_id == "LX0609-06-03-02" and pending_due_count > 0:
                if present_count <= 0:
                    return None
                return (
                    f"已找到 {present_count} 份正式培养报告，另 {pending_due_count} 次培养仍在待报。",
                    "已按本次住院的检验业务键逐次核对培养事件；在院运行中尚未出具的培养报告留待后续或出院后复核。",
                    "",
                )
            display_count = present_count or event_count
            return (
                f"已核对{display_count}次{label}，均找到可读取的对应报告。",
                "系统已按本次住院的业务键逐次关联检查主记录与正式报告。",
                "",
            )
        report_issues = {
            item.get("issue_kind") for item in facts.get("event_results", ())
            if isinstance(item, Mapping)
        }
        if normalized_status == "non_compliant" and "report_missing" in report_issues:
            missing = sum(
                1 for item in facts.get("event_results", ())
                if isinstance(item, Mapping) and item.get("issue_kind") == "report_missing"
                and item.get("event_status") == "non_compliant"
            )
            return (
                f"患者已出院，有{missing}次已执行的{label}未找到对应报告",
                "已按本次住院检验业务键核对已执行事件与正式报告，报告来源读取完整但没有该次报告。",
                "请核对源系统是否已出具报告；确属漏报告的，按院内流程补发报告并归档。",
            )
        if normalized_status == "not_applicable" and "report_not_yet_due" in report_issues:
            return (
                f"{label}报告尚未出具，暂不评价。",
                "当前为在院运行中质控，培养通常需数日出结果，留待报告出具或出院后核对。",
                "",
            )
        if normalized_status == "not_applicable":
            return (
                f"本次住院未发现需要核对报告完整性的{label}事件。",
                "相关数据源已完成本次读取，未发现已实施的目标事件。",
                "",
            )
        if normalized_status == "data_gap":
            return (
                f"当前无法完整确认{label}报告是否齐全。",
                "已按业务键核对检查主记录与报告，但存在关联、正文可读性或同步完整性缺口；这不等同于临床漏报告。",
                "请先核对源系统报告、业务键及同步链路，资料完整后重新质控；不得据此补写未核实的报告。",
            )
        return None

    if normalized_rule_id != "LX0609-09-01-02":
        return None
    events = facts.get("rescue_content_events")
    if not isinstance(events, list):
        return None
    event_count = len(events)
    if normalized_status == "compliant":
        return (
            f"已逐份核对{event_count}份抢救记录，规定的六类内容均有可验证记录。",
            "核对范围包括病情变化、抢救时间、抢救措施、抢救结果以及参加人员姓名和专业技术职称。",
            "",
        )
    if normalized_status == "not_applicable":
        return (
            "本次住院未发现需要核对内容完整性的抢救记录或有效抢救触发。",
            "抢救记录和抢救医嘱来源已完成本次读取。",
            "",
        )
    if normalized_status == "non_compliant":
        missing = facts.get("missing_fields")
        if not isinstance(missing, list):
            return None
        labels = [
            _RESCUE_CONTENT_FIELD_LABELS[item]
            for item in missing
            if item in _RESCUE_CONTENT_FIELD_LABELS
        ]
        if not labels:
            return None
        missing_text = "、".join(labels)
        return (
            f"抢救记录内容不完整，缺少：{missing_text}。",
            f"已逐份核对{event_count}份抢救记录正文，以上项目在对应记录的完整正文中未找到。",
            f"修改对象：对应抢救记录\n需要补充：{missing_text}\n推荐写法：请依据实际抢救过程补充相关时间、措施、结果及参加人员信息。\n注意事项：不得补造未发生的抢救事实。",
        )
    if normalized_status == "data_gap":
        failure_kind = str(facts.get("failure_kind") or "").strip()
        if failure_kind in {
            "model_invalid_output",
            "model_transport_error",
            "model_unavailable",
            "privacy_guard_blocked",
        }:
            return (
                "抢救记录六类内容自动抽取未完成，暂无法确认是否完整。",
                "本次未能对抢救记录正文形成可验证的自动抽取结果；这属于分析待确认，不代表病历缺项。",
                "请重试本项质控或人工核对原始抢救记录；不得据此倒推补写内容。",
            )
        return (
            "当前资料不足以确认抢救记录六类内容是否完整。",
            "抢救记录正文范围、原子事实抽取或来源同步未形成可验证的完整结论；资料不足不代表记录缺项。",
            "请先核对原始抢救记录及同步范围，资料完整后重新质控；不得按当前结果倒推补写内容。",
        )
    return None


LX0609_074_NO_EVIDENCE_LOCATION_NOTE = (
    "本项依据入院记录中的结构化诊断声明作出判定；"
    "该声明当前不在客户可见的文书正文范围内，因此本项不提供逐条证据定位。"
)


_COURSE_GAP_RULE_IDS = frozenset({
    "LX0609-02-01-01", "LX0609-02-01-02", "LX0609-02-01-03", "LX0609-02-01-04", "LX0609-02-01-05",
})


def resolve_luxian_0609_family_data_gap_display(
    *,
    rule_id: str,
    reason_code: str,
    safe_facts: Mapping[str, Any] | None,
    has_pathology_records: bool = False,
) -> dict[str, Any]:
    """按规则族一次解析受控资料缺口展示信息，供渲染器与定稿器共享，避免重复调用各族映射。"""
    rid = str(rule_id or "").strip().upper()
    rc = str(reason_code or "").strip().lower()
    out: dict[str, Any] = {}
    if rid == "LX0609-09-02-01" and rc == "source_empty":
        out.update(
            material_trigger_gap=True, reason_label="未见可核对的死亡病例讨论记录",
            missing_sources=["死亡病例讨论记录"], missing_fields=[],
            customer_message="本次材料中未见死亡病例讨论记录，无法确认是否在死亡后 7 天内完成讨论。",
        )
    elif (
        rid in {"LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03"}
        and rc == "source_empty"
        and not has_pathology_records
    ):
        out.update(
            material_trigger_gap=True, reason_label="未见可核对的病理检查及报告",
            missing_sources=["病理检查记录", "病理报告"], missing_fields=[],
            customer_message="本次材料中未见可核对的病理检查记录及报告，无法确认是否有对应病理事件。",
        )
    elif rid in {"LX0609-06-04-01", "LX0609-06-04-02"} and safe_facts and safe_facts.get("course_records"):
        out.update(use_controlled_finding_message=True)
        if rc == "semantic_extraction_unresolved":
            out.update(reason_label="普通病程补充抽取格式异常，已保留独立核实的危急值处理记录")
    elif rid in {"LX0609-06-04-01", "LX0609-06-04-02"} and not safe_facts and rc in {
        "source_empty", "required_field_missing",
    }:
        # 已确认的危急值事件随附逐项事实。没有事件时不能把检验资料缺口写成缺少处置。
        empty = rc == "source_empty"
        out.update(
            material_trigger_gap=True,
            reason_label="未见检验结果明细" if empty else "检验项目危急值标志不明确",
            missing_sources=["检验结果明细"] if empty else [],
            missing_fields=[] if empty else ["检验项目危急值标志（PL/PH）"],
            customer_message=("本次材料中未见检验结果明细，无法确认危急值事件。" if empty else
                              "检验结果中的危急值标志缺失或冲突，无法确认危急值事件。"),
        )
    elif rid == "LX0609-04-02-01" and (g := surgery_timeliness_gap_display(safe_facts)) is not None:
        out.update(surgery_gap=g, missing_fields=g[0], customer_message=g[1])
    elif rid in _COURSE_GAP_RULE_IDS and (g := course_gap_display(rid, rc, safe_facts)) is not None:
        label = (
            "病程或查房记录时限待核实" if rc == "positive_assertion_not_explicit"
            else "稳定组适用性待核实" if isinstance(safe_facts, Mapping) and safe_facts.get("gap_kind") == "coverage_unproven"
            else "查房间隔核对资料不足"
        )
        out.update(course_gap=g, missing_sources=g[0], missing_fields=g[1], reason_label=label, customer_message=g[2])
    elif rid in {"LX0609-06-02-03", "LX0609-06-02-02"} and (f := pathology_report_gap_missing_fields(safe_facts)) is not None:
        out["pathology_report_gap_fields"] = f
        if rc == "required_field_missing":
            out.update(missing_sources=[], missing_fields=f, reason_label="病理报告字段不完整", use_controlled_finding_message=True)
    elif rid == "LX0609-10-01-01" and rc == "required_field_missing" and (f := physician_signature_gap_fields(safe_facts)) is not None:
        out.update(signature_gap_fields=f, missing_fields=f, use_controlled_finding_message=True)
    elif rid in {"LX0609-10-02-01", "LX0609-10-02-02"} and (g := transfer_event_association_gap_display(safe_facts)) is not None:
        out["transfer_association_gap"] = g
        if rc == "association_failed":
            out.update(reason_label="转科事件与文书关联信息不足", missing_sources=[], missing_fields=g[0], customer_message=g[1])
    elif rid == "LX0609-04-02-07" and rc == "authoritative_time_missing" and (g := consultation_business_time_gap_display(safe_facts)) is not None:
        out.update(consultation_time_gap=g, reason_label="会诊业务时间缺失", missing_sources=[], missing_fields=g[0], customer_message=g[1])
    elif rid in {"LX0609-08-02-01", "LX0609-08-02-02"}:
        if (g := discharge_course_body_gap_display(rid, safe_facts)) is not None:
            out.update(discharge_body_gap=g, missing_sources=[], missing_fields=g[0], customer_message=g[1])
        if (g := discharge_course_time_gap_display(rid, safe_facts)) is not None:
            out.update(discharge_time_gap=g, missing_sources=[], missing_fields=g[0])
            out.setdefault("customer_message", g[1])
        if (g := discharge_approval_gap_display(rid, safe_facts)) is not None:
            out.update(discharge_approval_gap=g, missing_sources=g[0], missing_fields=g[1], reason_label=g[2], customer_message=g[3])
    return out


def render_luxian_0609_customer_result(
    *,
    decision: ReducedRuleDecision,
    safe_customer_display_facts: Mapping[str, Any] | None = None,
    trace_sink: SafeTraceSink | None = None,
    for_publication: bool = False,
    _resolved_family_gap: Mapping[str, Any] | None | NotImplementedType = NotImplemented,
) -> dict[str, Any]:
    """从可信目录和 reducer 决策零构造 DTO，不接受任意展示字符串。"""

    if not isinstance(decision, ReducedRuleDecision):
        raise TypeError("decision must be ReducedRuleDecision")
    rule_name, rule_version, executor_key = _trusted_catalog_identity(decision.rule_id)
    status = decision.final_state.customer_status
    # 带状态的结论与只用于证据的短句可能不同，仅在本条渲染内复用同一输入。
    phrases: dict[str | None, str] = {}

    def fact_finding(for_status: str | None = None) -> str:
        if for_status not in phrases:
            phrases[for_status] = customer_finding_from_controlled_facts(
                rule_id=decision.rule_id, facts=safe_customer_display_facts, status=for_status,
            )
        return phrases[for_status]

    findings, evidence, suggestion = _CUSTOMER_MESSAGES[decision.final_state]
    if decision.final_state is CustomerFinalState.COMPLIANT:
        findings = compliant_customer_finding(
            rule_id=decision.rule_id,
            criterion_results=decision.criterion_results,
            safe_customer_display_facts=safe_customer_display_facts,
        )
        if (
            decision.rule_id == "LX0609-08-01-05"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("verification_kind") == "discharge_course_content"
        ):
            basis_text = _discharge_course_judgment_basis(safe_customer_display_facts)
            if basis_text:
                evidence = f"判断依据：\n{basis_text}"
    elif decision.final_state is CustomerFinalState.DATA_GAP:
        reason_specific_gap = _RULE_DATA_GAP_REASON_MESSAGES.get(
            (decision.rule_id, decision.reason_code)
        )
        exam_lab_gap = exam_lab_data_gap_customer_message(
            rule_id=decision.rule_id,
            reason_code=decision.reason_code,
            facts=safe_customer_display_facts,
        )
        evaluation_window_gap = _evaluation_window_gap_message(
            rule_id=decision.rule_id,
            reason_code=decision.reason_code,
        )
        controlled_gap = customer_gap_message(
            decision.reason_code,
            missing_items=_missing_item_labels(decision),
        )
        rule_gap = _RULE_DATA_GAP_MESSAGES.get(decision.rule_id)
        pathology_report_gap = (
            fact_finding()
            if decision.rule_id in {"LX0609-06-02-03", "LX0609-06-02-02"}
            else ""
        )
        family_gap = (
            resolve_luxian_0609_family_data_gap_display(
                rule_id=decision.rule_id,
                reason_code=decision.reason_code,
                safe_facts=safe_customer_display_facts,
            )
            if _resolved_family_gap is NotImplemented
            else (_resolved_family_gap or {})
        )
        pathology_report_gap_fields = (
            family_gap.get("pathology_report_gap_fields") if pathology_report_gap else None
        )
        transfer_association_gap = family_gap.get("transfer_association_gap")
        consultation_time_gap = family_gap.get("consultation_time_gap")
        surgery_gap = family_gap.get("surgery_gap")
        course_gap = family_gap.get("course_gap")
        discharge_time_gap = family_gap.get("discharge_time_gap")
        discharge_body_gap = family_gap.get("discharge_body_gap")
        discharge_approval_gap = family_gap.get("discharge_approval_gap")
        if family_gap.get("material_trigger_gap"):
            findings = family_gap["customer_message"]
            evidence = family_gap["reason_label"]
            suggestion = "请核对" + "、".join(family_gap["missing_sources"] or family_gap["missing_fields"]) + "。"
        elif consultation_time_gap is not None:
            missing_times = "、".join(consultation_time_gap[0])
            findings = consultation_time_gap[1]
            evidence = (
                f"已读取会诊资料；当前缺少{missing_times}，"
                "暂无法计算申请发出至会诊完成的24小时间隔。"
            )
            suggestion = (
                f"请核对源系统中的{missing_times}及同步映射后重新质控；"
                "不应据此补写或倒签记录。"
            )
        elif transfer_association_gap is not None:
            findings = transfer_association_gap[1]
            evidence = "已定位本次纳入核对的转科资料，当前缺口为逐次事件对应关系。"
            suggestion = "请核对每次转科医嘱与转入、转出记录的事件关联后重新评估。"
        elif pathology_report_gap:
            findings = pathology_report_gap
            evidence = (
                "已定位具体病理报告；本次缺口为"
                + "、".join(pathology_report_gap_fields or [])
                + "。"
            )
            suggestion = "请核对证据定位中的病理报告及上述字段，确认后重新评估。"
        elif discharge_body_gap is not None:
            findings = discharge_body_gap[1]
            evidence = "已定位窗口内病程记录，缺口是可核对的正文，不代表文书不存在。"
            suggestion = "请核对证据定位中的病程正文及同步情况后重新质控。"
        elif discharge_time_gap is not None:
            findings = discharge_time_gap[1]
            evidence = "相关文书已读取，记录时间不足以确认是否位于出院前一天或当天。"
            suggestion = "请核对证据定位中的记录时间及同步情况后重新质控。"
        elif discharge_approval_gap is not None:
            findings = discharge_approval_gap[3]
            evidence = "以上说明仅反映本次实际读取到的窗口病程状态，不代表临床未记录同意出院意见。"
            suggestion = "请核对出院前一天至当天的病程资料及同步覆盖情况后重新评估。"
        elif course_gap is not None:
            findings = course_gap[2]
            if decision.reason_code == "positive_assertion_not_explicit":
                evidence = "本次材料中的时间或记录缺口不能直接证明临床超时或漏写。"
                suggestion = "请核对对应时段的病程与查房记录。"
            elif (
                isinstance(safe_customer_display_facts, Mapping)
                and safe_customer_display_facts.get("gap_kind") == "coverage_unproven"
            ):
                evidence = "当前缺口为非药医嘱（病危/病重医嘱）覆盖尚未确认，暂无法判断本次是否适用病情稳定组。"
                suggestion = "请先核对本次住院非药医嘱及同步覆盖情况后再重新评估，不要据此补写病程记录。"
            else:
                evidence = "当前缺口来自本次质控资料读取，不代表没有查房记录。"
                suggestion = "请核对上述资料及同步情况后重新质控，不要据此补写已有查房记录。"
        elif surgery_gap is not None:
            findings = surgery_gap[1]
            evidence = "已定位手术记录；时间缺口来自结构化时间字段核对，文书正文摘要仅用于定位。"
            suggestion = "请核对源系统中的对应时间及同步情况，确认资料完整后重新评估。"
        elif (
            decision.rule_id == "LX0609-03-02-01"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("verification_kind") == "uncertain_diagnosis_discussion_body_gap"
        ):
            findings = fact_finding()
            evidence = "已读取疑难病例讨论资料行，但正文缺失或不可用，文书定位信息不能证明讨论内容完整。"
            suggestion = "请核对源系统的疑难病例讨论正文及同步情况，资料可用后重新评估；不应据此补写或倒签记录。"
            if safe_customer_display_facts.get("candidate_course_time_gap_count"):
                suggestion += "另请核对候选病程的权威记录时间及同步情况。"
        elif (
            decision.rule_id == "LX0609-03-02-01"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("verification_kind") == "uncertain_diagnosis_course_time_gap"
        ):
            findings = fact_finding()
            evidence = "已读取候选病程，但权威记录时间缺失或不可解析，不能据此确认入院七天适用条件。"
            suggestion = "请核对源系统的病程权威记录时间及同步情况后重新评估；不应据此补写或倒签记录。"
        elif (
            decision.rule_id == "LX0609-12-02-01"
            and decision.reason_code == "authoritative_time_missing"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("failure_kind")
            == "diagnosis_change_documentation_time_missing"
        ):
            findings = "已读取诊断修改理由和诊断依据，但无法核对完成时间"
            evidence = (
                "已读取含修改理由和诊断依据的病程，但缺少权威记录时间，"
                "无法确认是否在诊断修改后完成。"
            )
            suggestion = "请补充或核对该病程记录的权威记录时间后重新评估。"
        elif (
            decision.rule_id == "LX0609-04-01-02"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("failure_kind")
            in {"rescue_evidence_conflict", "rescue_evidence_insufficient"}
        ):
            findings = fact_finding()
            if safe_customer_display_facts.get("failure_kind") == "rescue_evidence_conflict":
                evidence = (
                    findings
                    or _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[
                        ("LX0609-04-01-02", "semantic_extraction_unresolved")
                    ]
                )
            else:
                evidence = (
                    findings
                    or _FINALIZER_RULE_DATA_GAP_CUSTOMER_MESSAGES[
                        ("LX0609-04-01-02", "positive_assertion_not_explicit")
                    ]
                )
            suggestion = (
                "当前资料不足以完成判定，待缺失或冲突的临床实施记录核清并同步完整后重新质控；"
                "不要据此补写或改写记录。"
            )
        elif reason_specific_gap is not None:
            findings, evidence, suggestion = reason_specific_gap
        elif (
            decision.rule_id == "LX0609-08-01-05"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("verification_kind") == "discharge_course_content"
        ):
            controlled_finding = fact_finding()
            if controlled_finding:
                findings = controlled_finding
            basis_text = _discharge_course_judgment_basis(safe_customer_display_facts)
            if basis_text:
                evidence = f"判断依据：\n{basis_text}"
        elif exam_lab_gap is not None:
            findings, evidence, suggestion = exam_lab_gap
        elif evaluation_window_gap is not None:
            findings, evidence, suggestion = evaluation_window_gap
        elif controlled_gap is not None:
            findings, evidence, suggestion = (
                controlled_gap.findings,
                controlled_gap.evidence,
                controlled_gap.suggestion,
            )
            if rule_gap is not None:
                rule_finding, evidence, suggestion = rule_gap
                findings = f"{findings}；{rule_finding}"
        elif decision.rule_id == "LX0609-06-04-01":
            controlled_finding = fact_finding(status)
            if decision.reason_code == "linkage_unresolved":
                findings = controlled_finding or "已检出超出 6 小时的危急值处置记录，首次有效处置时间未确认，本次材料中未见 6 小时内的处置记录，请复核。"
                evidence = "已核对危急值报告及本次材料中的处置记录；已检出超出 6 小时的处置记录，但未见明确首次有效处置声明，且本次材料中未见 6 小时内的处置记录，暂不判定为超时处置。"
                suggestion = "请复核危急值首次有效处置时间及 6 小时内处置记录；确认后重新评估。"
            elif decision.reason_code == "source_empty":
                findings = controlled_finding or "本次材料中未见对应处置记录。"
                evidence = "已核对带 PL/PH 标志的危急值报告与处置记录及病程相关记录，本次材料中未见对应处置记录，暂不直接判定为未处置。"
                suggestion = "请复核实际危急值处置情况及对应记录是否完整归档后重新评估；请勿据此直接判定超时未处置。"
            elif decision.reason_code == "association_failed":
                findings = controlled_finding or "已检出危急值处置记录，但无法与各次危急值报告唯一对应，暂无法逐项核对 6 小时处置时限。"
                evidence = "已读取多条危急值报告与处置记录，但缺乏唯一对应标识或明确项目指向，暂无法将处置记录唯一归属至具体危急值项目。"
                suggestion = "请核对并补充各次危急值报告与处置记录的对应关联信息后重新评估。"
            elif decision.reason_code == "source_truncated":
                findings = controlled_finding or "当前危急值处置相关材料读取结果截断，暂无法完整核对 6 小时处置时限。"
                evidence = "本次材料读取结果存在截断，未基于不完整结果作出临床结论。"
                suggestion = "请排查或缩小单次读取范围以获取完整记录后重新质控。"
            elif decision.reason_code == "source_unavailable":
                findings = controlled_finding or "当前危急值核对材料未能完整读取，暂无法核对危急值报告与对应处置记录。"
                evidence = "部分危急值核对材料不可用或关键报告字段存在缺失/冲突，暂无法完成 6 小时时限核对。"
                suggestion = "请核对相关检验报告或处置记录字段后重新质控。"
            elif decision.reason_code == "positive_assertion_not_explicit":
                findings = "已检出危急值相关记录，但本次材料中未见明确的已实施处置记录，暂无法确认 6 小时内处置情况，请复核。"
                evidence = "已核对危急值报告及关联处置/病程文本，现有表述未明确是否已完成有效处置，暂不直接判定超时或合规。"
                suggestion = "请复核实际危急值处置状态及处置时间后重新评估。"
            elif controlled_finding:
                findings = controlled_finding
                evidence = controlled_finding
                suggestion = "请核对相关危急值报告时间、处置记录时间及关联关系后重新评估。"
            elif rule_gap is not None:
                findings, evidence, suggestion = rule_gap
        elif rule_gap is not None:
            findings, evidence, suggestion = rule_gap
        else:
            findings, evidence, suggestion = _DATA_GAP_MESSAGES.get(
                decision.reason_code,
                (findings, evidence, suggestion),
            )
    elif decision.final_state is CustomerFinalState.NON_COMPLIANT:
        findings, evidence, suggestion = _RULE_NON_COMPLIANT_MESSAGES.get(
            decision.rule_id,
            (findings, evidence, suggestion),
        )
        if decision.rule_id == "LX0609-03-01-04":
            controlled_finding = fact_finding()
            if controlled_finding:
                findings = controlled_finding
                evidence = controlled_finding
        if (
            decision.rule_id == "LX0609-08-01-05"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("verification_kind") == "discharge_course_content"
        ):
            controlled_finding = fact_finding()
            if controlled_finding:
                findings = controlled_finding
            basis_text = _discharge_course_judgment_basis(safe_customer_display_facts)
            if basis_text:
                evidence = f"判断依据：\n{basis_text}"
        if (
            decision.rule_id == "LX0609-04-02-02"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("surgery_trigger_kind")
            == "surgery_order"
            and safe_customer_display_facts.get("surgery_order_confirmed") is True
        ):
            findings = "已开立手术医嘱，但未找到对应手术记录"
            evidence = "已核对本次住院的手术医嘱与手术记录资料，当前仅确认手术医嘱触发。"
        elif (
            decision.rule_id == "LX0609-04-02-02"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("surgery_trigger_kind")
            == "performed_surgery"
            and safe_customer_display_facts.get("performed_surgery_confirmed") is True
        ):
            findings = "已确认本次实施手术，但未找到对应手术记录"
            evidence = "已核对本次住院的已实施手术信息与手术记录资料，未检索到手术记录。"
        if (
            decision.rule_id == "LX0609-04-03-01"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("performed_surgery_confirmed") is True
        ):
            failure_kind = safe_customer_display_facts.get("failure_kind")
            if failure_kind == "surgery_document_missing":
                findings = "已有手术记录，但未找到对应的手术安全核查表"
                evidence = "已核对本次手术记录与手术安全核查表资料，未检索到对应的手术安全核查表。"
            elif failure_kind == "surgery_document_blank":
                findings = "已有手术记录，但手术安全核查表正文为空"
                evidence = "已核对手术安全核查表，正文未填写有效核查内容。"
        if (
            decision.rule_id == "LX0609-04-01-02"
            and isinstance(safe_customer_display_facts, Mapping)
            and safe_customer_display_facts.get("performed_surgery_confirmed") is True
        ):
            failure_kind = safe_customer_display_facts.get("failure_kind")
            if failure_kind == "preop_discussion_missing":
                findings = "已确认实施手术，未见同台术前讨论记录"
                evidence = "已确认实施手术，核实同台文书未见以紧急抢救生命为目的的依据，且未见同台术前讨论记录。"
            elif failure_kind == "surgeon_not_in_preop_discussion":
                findings = "已找到同台术前讨论记录，但术者未参加"
                evidence = "已确认实施手术并找到同台术前讨论记录，核实同台文书未见以紧急抢救生命为目的的依据，但术者未在讨论参加人员中。"
        if decision.rule_id == "LX0609-06-04-01":
            controlled_finding = fact_finding(status)
            if controlled_finding:
                findings = controlled_finding
                evidence = "已核对带 PL/PH 标志的危急值报告及明确首次有效处置时间，实际处置间隔超过 6 小时时限。"
                suggestion = "请核实危急值首次有效处置超过 6 小时的原因，及时规范危急值报告后处置流程。"
        if decision.rule_id == "LX0609-01-01-02":
            findings = _lx018_criterion_finding(decision.criterion_results) or findings
            evidence = "已分别核对主诉字数及主诉与入院第一诊断的诊断指向。"
            suggestion = "请精简主诉，并确保主诉提供的诊断线索能够支持入院第一诊断。"
    elif decision.final_state is CustomerFinalState.NOT_APPLICABLE:
        findings, evidence, suggestion = not_applicable_customer_message(
            rule_id=decision.rule_id, reason_code=decision.reason_code,
            facts=safe_customer_display_facts,
        )
    elif decision.final_state is CustomerFinalState.TECHNICAL_ERROR:
        if decision.rule_id == "LX0609-06-01-03" and decision.reason_code == "source_query_error":
            findings = "CT/MRI 检查相关数据源本次读取失败，暂无法完成报告完整性核对。"
            evidence = "本次执行中检查主记录、检查报告或检查医嘱查询发生异常，未形成临床结论。"
            suggestion = "请排查数据源查询故障后重新质控。"
        elif decision.rule_id == "LX0609-06-04-01" and decision.reason_code == "source_query_error":
            findings = "危急值处置相关数据源本次读取失败，暂无法完成 6 小时处置时限核对。"
            evidence = "本次执行中检验结果明细、危急值处置记录或病程记录查询发生异常，未形成临床结论。"
            suggestion = "请排查数据源查询故障后重新质控。"
    elif decision.final_state is CustomerFinalState.EVALUATION_UNKNOWN:
        findings, evidence, suggestion = _RULE_UNCERTAIN_MESSAGES.get(
            decision.rule_id,
            (findings, evidence, suggestion),
        )
        if decision.rule_id == "LX0609-01-01-02":
            findings = _lx018_criterion_finding(decision.criterion_results) or findings
            evidence = "主诉字数已核对，但诊断指向的自动判断未形成可靠结论。"
            suggestion = "请人工核对主诉提供的诊断线索是否能够支持入院第一诊断。"

    if (
        decision.final_state in {CustomerFinalState.COMPLIANT, CustomerFinalState.NON_COMPLIANT}
        and decision.rule_id == "LX0609-03-01-05"
        and isinstance(safe_customer_display_facts, Mapping)
    ):
        rendered = _consultation_disposition_finding_and_evidence(safe_customer_display_facts)
        if rendered is not None:
            findings, evidence = rendered

    handbook_message = preop_summary_customer_message(
        rule_id=decision.rule_id, status=decision.final_state.value,
        facts=safe_customer_display_facts,
    ) or handbook_customer_message(
        rule_id=decision.rule_id,
        status=decision.final_state.value,
        facts=safe_customer_display_facts,
    )
    if handbook_message is not None:
        findings, evidence, suggestion = handbook_message
    laterality_note = preop_laterality_conflict_note(
        rule_id=decision.rule_id, status=decision.final_state.value, facts=safe_customer_display_facts,
    )
    if laterality_note:
        findings = f"{findings}{laterality_note}"
    result_conflict_note = exam_result_conflict_note(
        rule_id=decision.rule_id, status=decision.final_state.value, facts=safe_customer_display_facts,
    )
    if result_conflict_note:
        findings = f"{findings}{result_conflict_note}"

    structured_suggestion = build_customer_remediation_suggestion(
        rule_id=decision.rule_id,
        status=decision.final_state.value,
        reason_code=decision.reason_code,
        facts=safe_customer_display_facts,
    )
    if structured_suggestion and handbook_message is None and not (
        decision.final_state is CustomerFinalState.DATA_GAP
        and (
            bool(pathology_report_gap)
            or course_gap is not None
            or consultation_time_gap is not None
            or (
                decision.rule_id == "LX0609-03-02-01"
                and safe_customer_display_facts
                and safe_customer_display_facts.get("verification_kind") in {
                    "uncertain_diagnosis_course_time_gap", "uncertain_diagnosis_discussion_body_gap",
                }
            )
            or transfer_association_gap is not None
            or exam_lab_gap is not None
            or (decision.rule_id, decision.reason_code) in _ANTIMICROBIAL_GAP_MESSAGES
            or (decision.rule_id, decision.reason_code) in {
                ("LX0609-04-02-07", "authoritative_time_missing"),
                ("LX0609-02-01-03", "source_unavailable"),
                ("LX0609-02-01-03", "authoritative_time_missing"),
                ("LX0609-02-01-03", "source_truncated"),
                ("LX0609-04-02-01", "authoritative_time_missing"),
                ("LX0609-04-02-01", "authoritative_time_conflict"),
                ("LX0609-04-02-01", "association_failed"),
                ("LX0609-02-01-03", "applicability_source_gap"),
                ("LX0609-09-01-01", "applicability_source_gap"),
                ("LX0609-09-01-01", "rescue_record_missing_after_trigger"),
                ("LX0609-09-01-01", "rescue_end_time_missing"),
                ("LX0609-01-01-01", "document_completion_time_missing"),
                ("LX0609-01-02-01", "document_completion_time_missing"),
                ("LX0609-09-01-01", "document_completion_time_missing"),
                ("LX0609-03-02-01", "diagnosis_scope_uncertain"),
                ("LX0609-03-01-01", "semantic_extraction_unresolved"),
                ("LX0609-03-01-02", "semantic_extraction_unresolved"),
                ("LX0609-03-01-03", "semantic_extraction_unresolved"),
                ("LX0609-03-01-04", "semantic_extraction_unresolved"),
                ("LX0609-03-01-05", "semantic_extraction_unresolved"),
                ("LX0609-06-03-04", "semantic_extraction_unresolved"),
                ("LX0609-07-02-02", "semantic_extraction_unresolved"),
                ("LX0609-04-04-02", "semantic_extraction_unresolved"),
                ("LX0609-04-05-02", "semantic_extraction_unresolved"),
                ("LX0609-04-05-02", "candidate_scope_incomplete"),
                ("LX0609-08-01-02", "semantic_extraction_unresolved"),
                ("LX0609-08-01-04", "semantic_extraction_unresolved"),
                ("LX0609-08-02-01", "semantic_extraction_unresolved"),
                ("LX0609-08-02-01", "candidate_scope_incomplete"),
                ("LX0609-07-01-03", "semantic_extraction_unresolved"),
                ("LX0609-07-03-01", "semantic_extraction_unresolved"),
                ("LX0609-04-01-03", "semantic_extraction_unresolved"),
                ("LX0609-07-03-01", "candidate_scope_incomplete"),
                ("LX0609-07-01-03", "positive_assertion_not_explicit"),
                ("LX0609-04-01-02", "positive_assertion_not_explicit"),
                ("LX0609-04-01-02", "semantic_extraction_unresolved"),
                ("LX0609-04-01-02", "candidate_scope_incomplete"),
                ("LX0609-04-01-02", "source_readiness_unproven"),
                ("LX0609-07-01-03", "source_readiness_unproven"),
                ("LX0609-04-01-01", "source_readiness_unproven"),
                ("LX0609-07-01-03", "candidate_scope_incomplete"),
                ("LX0609-06-04-01", "linkage_unresolved"),
                ("LX0609-06-04-01", "source_empty"),
                ("LX0609-06-04-01", "association_failed"),
                ("LX0609-06-04-01", "source_unavailable"),
                ("LX0609-06-04-01", "source_truncated"),
                ("LX0609-06-04-01", "authoritative_time_missing"),
                ("LX0609-06-04-01", "authoritative_time_conflict"),
                ("LX0609-06-04-01", "positive_assertion_not_explicit"),
            }
        )
    ):
        suggestion = structured_suggestion
    if (
        decision.rule_id == "LX0609-03-02-01"
        and decision.final_state in {CustomerFinalState.COMPLIANT, CustomerFinalState.NON_COMPLIANT}
        and safe_customer_display_facts
        and safe_customer_display_facts.get("candidate_course_time_gap_count")
    ):
        suggestion += " 对另列的候选病程时间缺口，请先核对源系统时间及同步情况；不得据此补写或倒签记录。"
    if (
        decision.rule_id in {"LX0609-06-04-01", "LX0609-06-04-02"}
        and decision.final_state is CustomerFinalState.NON_COMPLIANT
        and safe_customer_display_facts
        and safe_customer_display_facts.get("report_time_gaps")
    ):
        suggestion = "请核对并整改上述已确认的危急值处置问题；对另列的报告时间缺口项目，先核查源系统时间及同步情况，确认后重新评估，不得据此认定处置缺失。"
    if (
        decision.rule_id == "LX0609-04-01-03"
        and decision.final_state is CustomerFinalState.NON_COMPLIANT
        and safe_customer_display_facts
        and safe_customer_display_facts.get("mdt_assessment_basis") == "discuss_staff"
    ):
        suggestion = "请核对实际参会情况，在术前讨论参与人员字段中如实记录人员及所属科室；不得编造参会人员或倒签。"
    if for_publication and safe_customer_display_facts is not None:
        # 受控事实的展示优先级只在此处处理，定稿与保存不再覆写 findings。
        findings = fact_finding(status) or findings

    # 独立渲染接口沿用历史约定。正式发布的三值字段以保存合同为准。
    is_compliant = True if status == "not_applicable" and not for_publication else compliance_flag(status)

    result = {
        "rule_id": decision.rule_id,
        "rule_code": decision.rule_id,
        "rule_name": rule_name,
        "qc_point_id": decision.rule_id,
        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": RULE_SET_VERSION,
        "rule_version": rule_version,
        "schema_version": CUSTOMER_SCHEMA_VERSION,
        "status": status,
        "result_status": status,
        "is_compliant": is_compliant,
        "findings": findings,
        "evidence": evidence,
        "suggestion": suggestion,
        "confidence": decision.confidence,
        # 仅返回 reducer 已验证的受控枚举码；不返回快照、文书、坐标或模型原文。
        "reason_code": _safe_code(decision.reason_code),
        "evidence_items": [],
        "criterion_results": [],
    }
    seven_state = project_seven_state_status(
        {
            "rule_id": decision.rule_id,
            "status": status,
            "reason_code": result["reason_code"],
            "customer_display_facts": safe_customer_display_facts,
        }
    )
    result.update(seven_state)
    if (
        decision.final_state is CustomerFinalState.DATA_GAP
        and isinstance(safe_customer_display_facts, Mapping)
        and (decision.rule_id, safe_customer_display_facts.get("verification_kind")) in {
            ("LX0609-04-01-05", "preop_discussion_content_uncertain"),
            ("LX0609-04-01-04", "preop_summary_content_uncertain"),
        }
        and handbook_message is not None
    ):
        result.update(
            customer_message=findings, missing_sources=[], missing_fields=[],
            data_gap_details={
                "reason_code": result["reason_code"],
                "reason_label": "术前讨论记录内容待确认" if decision.rule_id == "LX0609-04-01-05" else "术前小结内容待确认",
                "customer_message": findings, "missing_sources": [], "missing_fields": [],
            },
        )
    if decision.criterion_results:
        contract = next(
            item
            for item in load_luxian_0609_rule_contracts()
            if item.rule_id == decision.rule_id
        )
        criteria_by_id = {
            item.criterion_id: item for item in contract.criteria
        }
        criterion_rows: list[dict[str, Any]] = []
        for criterion_result in decision.criterion_results:
            criterion = criteria_by_id.get(criterion_result.criterion_id)
            if criterion is None:
                raise ValueError("decision criterion is missing from rule contract")
            criterion_rows.append(
                {
                    **criterion_result.to_safe_dict(),
                    "kind": criterion.kind,
                    "source_fact": criterion.source_fact,
                    "left_fact": criterion.left_fact,
                    "right_fact": criterion.right_fact,
                }
            )
        result["criterion_results"] = criterion_rows
    _emit_safe_trace(
        trace_sink,
        decision=decision,
        executor_key=executor_key,
    )
    return result
