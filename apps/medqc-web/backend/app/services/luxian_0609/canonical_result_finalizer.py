"""LX0609 客户结果的状态一致性与资料缺口补全接口。"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import logging
from types import NotImplementedType
from typing import TYPE_CHECKING, Any, Callable

from ..luxian_0609_result_schema import CANONICAL_RESULT_STATUSES
from .customer_explanation_contract import customer_explanation_satisfied
from .customer_evidence_enrichment import (
    enrich_customer_evidence,
    project_legacy_source_level_evidence,
    project_selected_document_evidence,
)
from .customer_renderer import (
    LX0609_074_NO_EVIDENCE_LOCATION_NOTE,
    customer_finding_from_controlled_facts,
    render_luxian_0609_customer_result,
)

if TYPE_CHECKING:
    from .decision_reducer import ReducedRuleDecision


SafeTraceSink = Callable[[Mapping[str, Any]], None]
logger = logging.getLogger(__name__)


_DATA_GAP_EXPLANATIONS = {
    "required_field_missing": {
        "reason_label": "关键字段缺失",
        "missing_sources": [],
        "missing_fields": ["完成判定所需的关键字段"],
    },
    "source_unavailable": {
        "reason_label": "数据源未接入",
        "missing_sources": ["质控所需数据源"],
        "missing_fields": [],
    },
    "source_empty": {
        "reason_label": "未读取到相关资料",
        "missing_sources": ["质控所需资料"],
        "missing_fields": [],
    },
    "source_truncated": {
        "reason_label": "输入资料不完整",
        "missing_sources": ["超出读取范围的后续资料"],
        "missing_fields": [],
    },
    "source_readiness_unproven": {
        "reason_label": "数据同步状态未确认",
        "missing_sources": ["质控所需资料"],
        "missing_fields": [],
    },
    "association_failed": {
        "reason_label": "资料关联失败",
        "missing_sources": ["需要相互核对的事件与文书"],
        "missing_fields": [],
    },
    "linkage_unresolved": {
        "reason_label": "关联资料不足",
        "missing_sources": ["需要相互核对的事件与文书"],
        "missing_fields": [],
    },
    "authoritative_time_missing": {
        "reason_label": "权威时间缺失",
        "missing_sources": [],
        "missing_fields": ["用于计算质控时限的权威时间"],
    },
    "target_report_missing": {
        "reason_label": "目标报告缺失",
        "missing_sources": ["对应的正式检查检验报告"],
        "missing_fields": [],
    },
    "authoritative_report_time_missing": {
        "reason_label": "报告时间缺失",
        "missing_sources": [],
        "missing_fields": ["检查检验报告的权威报告时间"],
    },
    "authoritative_time_conflict": {
        "reason_label": "权威时间冲突",
        "missing_sources": [],
        "missing_fields": ["相互一致的报告时间与评价截止时间"],
    },
    "evaluation_window_not_mature": {
        "reason_label": "评价窗口尚未结束",
        "missing_sources": [],
        "missing_fields": [],
    },
    "applicability_source_gap": {
        "reason_label": "适用性资料缺失",
        "missing_sources": ["判断质控点是否适用的关键资料"],
        "missing_fields": [],
    },
}

_RULE_DATA_GAP_EXPLANATIONS = {
    ("LX0609-07-02-02", "semantic_extraction_unresolved"): {"reason_label": "输血记录成分暂无法确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-06-03-04", "semantic_extraction_unresolved"): {"reason_label": "培养报告阳性性质待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-04-05-02", "semantic_extraction_unresolved"): {"reason_label": "病程正文抽取待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-04-05-02", "candidate_scope_incomplete"): {"reason_label": "病程正文核对范围不足", "missing_sources": [], "missing_fields": []},
    ("LX0609-08-02-01", "semantic_extraction_unresolved"): {"reason_label": "病程正文抽取待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-08-02-01", "candidate_scope_incomplete"): {"reason_label": "病程正文核对范围不足", "missing_sources": [], "missing_fields": []},
    ("LX0609-07-01-03", "semantic_extraction_unresolved"): {"reason_label": '实施事实抽取待确认', "missing_sources": [], "missing_fields": []},
    ("LX0609-04-01-02", "semantic_extraction_unresolved"): {"reason_label": "手术实施目的资料不足或记录冲突", "missing_sources": [], "missing_fields": []},
    ("LX0609-04-01-02", "candidate_scope_incomplete"): {"reason_label": "手术实施目的核对范围不足", "missing_sources": [], "missing_fields": []},
    ("LX0609-04-01-02", "source_readiness_unproven"): {"reason_label": "手术相关文书正文不完整", "missing_sources": [], "missing_fields": []},
    ("LX0609-04-01-02", "positive_assertion_not_explicit"): {"reason_label": "手术实施目的资料不足", "missing_sources": [], "missing_fields": []},
    ("LX0609-04-01-03", "semantic_extraction_unresolved"): {"reason_label": "急诊手术判定待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-07-03-01", "semantic_extraction_unresolved"): {"reason_label": "输血效果评价抽取待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-07-03-01", "candidate_scope_incomplete"): {"reason_label": "输血后病程核对范围不足", "missing_sources": [], "missing_fields": []},
    ("LX0609-07-01-03", "positive_assertion_not_explicit"): {"reason_label": '输血实施事实待确认', "missing_sources": [], "missing_fields": []},
    ("LX0609-07-01-03", "source_readiness_unproven"): {"reason_label": '输血正文读取待确认', "missing_sources": [], "missing_fields": []},
    ("LX0609-04-01-01", "source_readiness_unproven"): {"reason_label": "手术实施情况待确认", "missing_sources": ["已实施手术的手术记录或病案首页手术信息"], "missing_fields": []},
    ("LX0609-07-01-03", "candidate_scope_incomplete"): {"reason_label": '实施事实核对范围不足', "missing_sources": [], "missing_fields": []},
    ("LX0609-03-01-04", "semantic_extraction_unresolved"): {"reason_label": "会诊建议执行核对待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-03-01-01", "semantic_extraction_unresolved"): {"reason_label": "会诊意见抽取待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-03-01-02", "semantic_extraction_unresolved"): {"reason_label": "会诊意见抽取待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-03-01-03", "semantic_extraction_unresolved"): {"reason_label": "会诊意见抽取待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-03-01-05", "semantic_extraction_unresolved"): {"reason_label": "会诊意见抽取待确认", "missing_sources": [], "missing_fields": []},
    ("LX0609-04-04-02", "semantic_extraction_unresolved"): {
        "reason_label": "内容抽取待确认",
        "missing_sources": [],
        "missing_fields": [],
    },
    ("LX0609-09-01-02", "semantic_extraction_unresolved"): {
        "reason_label": "抢救记录内容抽取待确认",
        "missing_sources": [],
        "missing_fields": [],
    },
    ("LX0609-04-02-07", "source_unavailable"): {
        "reason_label": "机构数据源未接入",
        "missing_sources": ["会诊申请时间"],
        "missing_fields": [],
    },
    ("LX0609-06-01-04", "document_completion_time_missing"): {
        "reason_label": "病程记录时间缺失",
        "missing_sources": [],
        "missing_fields": ["报告后相关病程的记录时间（仅有提交时间）"],
    },
    ("LX0609-06-01-04", "association_failed"): {
        "reason_label": "资料关联或时间冲突",
        "missing_sources": ["需要相互核对的报告与病程"],
        "missing_fields": ["相互一致的报告时间与病程记录时间"],
    },
    ("LX0609-06-01-05", "document_completion_time_missing"): {
        "reason_label": "病程记录时间缺失",
        "missing_sources": [],
        "missing_fields": ["报告后相关病程的记录时间（仅有提交时间）"],
    },
    ("LX0609-06-01-05", "association_failed"): {
        "reason_label": "资料关联或时间冲突",
        "missing_sources": ["需要相互核对的报告与病程"],
        "missing_fields": ["相互一致的报告时间与病程记录时间"],
    },
    ("LX0609-04-01-04", "required_field_missing"): {
        "reason_label": "自动抽取未通过原文核验",
        "missing_sources": [],
        "missing_fields": ["可与原文逐字核对的术前小结内容"],
    },
    ("LX0609-04-01-05", "required_field_missing"): {
        "reason_label": "自动抽取未通过原文核验",
        "missing_sources": [],
        "missing_fields": ["可与原文逐字核对的术前讨论记录内容"],
    },
    ("LX0609-02-01-05", "candidate_scope_incomplete"): {
        "reason_label": "自动核对范围超限",
        "missing_sources": [],
        "missing_fields": [],
    },
    ("LX0609-05-01-01", "required_field_missing"): {
        "reason_label": "预防性抗菌药物时长字段不完整",
        "missing_sources": [],
        "missing_fields": [
            "手术切口等级",
            "手术开始/结束时间",
            "抗菌药物医嘱停止时间",
            "超时后病程中的感染证据",
        ],
    },
    ("LX0609-04-02-05", "association_failed"): {
        "reason_label": "手术签名信息暂无法核对",
        "missing_sources": [],
        "missing_fields": ["主刀医师签名", "手术事件与手术记录的对应关系"],
    },
    ("LX0609-07-04-01", "transfusion_comparison_fields_unavailable"): {
        "reason_label": "术中输血比对资料不完整",
        "missing_sources": [],
        "missing_fields": [],
    },
}

_DEFAULT_DATA_GAP_EXPLANATION = {
    "reason_label": "现有资料不足",
    "missing_sources": ["完成本项质控所需资料"],
    "missing_fields": [],
}

_CUSTOMER_SOURCE_LABELS = {
    "inpat_registration": "本次住院登记",
    "admission_record": "入院记录",
    "first_course_record": "首次病程记录",
    "daily_course_record": "日常病程记录",
    "senior_course_record": "上级医师查房记录",
    "discharge_record": "出院记录",
    "death_record": "死亡记录",
    "death_discussion": "死亡病例讨论记录",
    "presurg_summary": "术前小结",
    "summary_record": "阶段小结",
    "labtest_item_report": "检验结果明细",
    "exam_master": "检查执行清单",
    "exam_item_report": "检查报告明细",
    "crisis_value_record": "危急值处置记录",
    "consultation_record": "会诊记录",
    "inpat_drug_order": "药品医嘱",
    "inpat_nondrug_order": "非药品医嘱",
    "inpat_nondrug_order.unstable_order": "非药医嘱（病危/病重医嘱）",
    "inpat_nondrug_order.severity_order": "非药医嘱（病危/病重医嘱）",
    "physician_change_event": "经治医师变更记录",
    "medical_order": "诊疗医嘱",
    "inpat_bill_item": "住院收费明细",
    "surgery_risk_assessment": "手术风险评估",
    "surgery_record": "手术记录",
    "anesthesia_record": "麻醉记录单",
    "postsurg_firstcourse_record": "术后首次病程记录",
    "exam_attention_report": "检查危急值报告",
    "lab_attention_report": "检验危急值报告",
}

_PRIVATE_CUSTOMER_FACT_KEYS = frozenset(
    {
        "source_document_id",
        "source_document_ids",
        "source_document_refs",
        "trigger_order_id",
        "trigger_source",
    }
)


def _contains_private_customer_fact_identifier(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(
            not isinstance(key, str)
            or key in _PRIVATE_CUSTOMER_FACT_KEYS
            or _contains_private_customer_fact_identifier(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_private_customer_fact_identifier(item) for item in value)
    return False


def validate_luxian_0609_executor_customer_display_facts(
    *, rule_id: str, raw: Any
) -> dict[str, Any] | None | NotImplementedType:
    """接收执行器已验证的客户事实，拒绝任何内部文书标识。"""

    contains_private_identifier = _contains_private_customer_fact_identifier

    if rule_id == "LX0609-03-01-05":
        from .consultation_disposition_record import safe_disposition_display_facts
        return safe_disposition_display_facts(raw)
    if rule_id == "LX0609-05-01-04":
        from .key_antimicrobial_catalog import safe_specimen_display_facts
        return safe_specimen_display_facts(raw)

    # 规则族的受控字段合同仍由其执行器侧投影器拥有；Finalizer 只提供
    # 一个统一接收边界，避免聚合层重新解释客户事实。
    from .basic_timeliness_customer_projection import (
        is_basic_timeliness_customer_rule,
        safe_basic_timeliness_customer_display_facts,
        validate_published_basic_timeliness_facts,
    )
    from .antimicrobial_result_mapping import (
        is_antimicrobial_customer_rule,
        safe_antimicrobial_customer_display_facts,
    )
    from .postoperative_result_mapping import (
        is_postoperative_customer_rule,
        safe_postoperative_customer_display_facts,
    )
    from .consultation_customer_projection import (
        is_consultation_customer_rule,
        safe_consultation_customer_display_facts,
    )
    from .exam_lab_result_mapping import (
        is_exam_lab_customer_rule,
        safe_exam_lab_customer_display_facts,
    )
    from .critical_value_result_mapping import (
        is_critical_value_customer_rule,
        safe_critical_value_customer_display_facts,
    )
    from .transfusion_result_mapping import (
        is_transfusion_customer_rule,
        safe_transfusion_customer_display_facts,
    )
    from .surgery_gate_result_mapping import (
        is_surgery_gate_customer_rule,
        safe_surgery_gate_customer_display_facts,
    )
    from .surgery_document_result_mapping import (
        is_surgery_document_customer_rule,
        safe_surgery_document_customer_display_facts,
    )
    from .surgery_mdt_result_mapping import (
        is_surgery_mdt_customer_rule,
        safe_surgery_mdt_customer_display_facts,
    )
    from .course_quality_result_mapping import (
        is_course_quality_customer_rule,
        safe_course_quality_customer_display_facts,
    )
    from .tumor_pathology_result_mapping import (
        is_tumor_pathology_customer_rule,
        safe_tumor_pathology_customer_display_facts,
    )
    from .difficult_case_result_mapping import (
        is_difficult_case_customer_rule,
        safe_difficult_case_customer_display_facts,
    )
    from .death_document_result_mapping import (
        is_death_document_customer_rule,
        safe_death_document_customer_display_facts,
    )
    from .discharge_result_mapping import (
        is_discharge_customer_rule,
        safe_discharge_customer_display_facts,
    )
    from .continuity_result_mapping import (
        is_continuity_customer_rule,
        safe_continuity_customer_display_facts,
    )
    from .surgery_presence_result_mapping import (
        is_surgery_presence_customer_rule,
        safe_surgery_presence_customer_display_facts,
    )

    if is_surgery_presence_customer_rule(rule_id):
        safe_facts = safe_surgery_presence_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_continuity_customer_rule(rule_id):
        safe_facts = safe_continuity_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_surgery_gate_customer_rule(rule_id):
        safe_facts = safe_surgery_gate_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_surgery_document_customer_rule(rule_id):
        safe_facts = safe_surgery_document_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_surgery_mdt_customer_rule(rule_id):
        safe_facts = safe_surgery_mdt_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_course_quality_customer_rule(rule_id):
        safe_facts = safe_course_quality_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_tumor_pathology_customer_rule(rule_id):
        safe_facts = safe_tumor_pathology_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_difficult_case_customer_rule(rule_id):
        safe_facts = safe_difficult_case_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_death_document_customer_rule(rule_id):
        safe_facts = safe_death_document_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_discharge_customer_rule(rule_id):
        safe_facts = safe_discharge_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_consultation_customer_rule(rule_id):
        from .consultation_customer_projection import validate_published_consultation_facts

        # 原生会诊执行器已经投影一次；已发布形态只校验，旧内部形态才投影。
        safe_facts = validate_published_consultation_facts(rule_id=rule_id, raw=raw)
        if safe_facts is None:
            safe_facts = safe_consultation_customer_display_facts(
                rule_id=rule_id,
                raw=raw,
            )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_exam_lab_customer_rule(rule_id):
        safe_facts = safe_exam_lab_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_critical_value_customer_rule(rule_id):
        safe_facts = safe_critical_value_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_antimicrobial_customer_rule(rule_id):
        safe_facts = safe_antimicrobial_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_postoperative_customer_rule(rule_id):
        safe_facts = safe_postoperative_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if is_transfusion_customer_rule(rule_id):
        safe_facts = safe_transfusion_customer_display_facts(
            rule_id=rule_id,
            raw=raw,
        )
        return (
            safe_facts
            if safe_facts is not None and not contains_private_identifier(safe_facts)
            else None
        )
    if not is_basic_timeliness_customer_rule(rule_id):
        return NotImplemented
    normalized_rule_id = str(rule_id or "").strip().upper()
    if (
        not isinstance(raw, Mapping)
        or (
            normalized_rule_id != "LX0609-09-01-02"
            and contains_private_identifier(raw)
        )
    ):
        return None
    # 基础时限原生执行器已在 add_customer_fact 完成事实投影；Finalizer只
    # 校验已发布形态，避免二次舍入或删改临界时长。新增抢救内容规则保留
    # 其独立原子事实投影合同。
    safe_facts = (
        validate_published_basic_timeliness_facts(rule_id=normalized_rule_id, raw=raw)
        if normalized_rule_id != "LX0609-09-01-02"
        else safe_basic_timeliness_customer_display_facts(rule_id=normalized_rule_id, raw=raw)
    )
    return (
        safe_facts
        if safe_facts is not None and not contains_private_identifier(safe_facts)
        else None
    )


def validate_luxian_0609_published_customer_display_facts(
    *, rule_id: str, raw: Any, status: str = "", reason_code: str = "",
) -> dict[str, Any] | None | NotImplementedType:
    """校验已发布的公开事实；已隔离规则不再进入执行器内部事实投影。"""

    normalized_rule_id = str(rule_id or "").strip().upper()
    if normalized_rule_id in {"LX0609-03-01-05", "LX0609-05-01-04"} and raw:
        validated = validate_luxian_0609_executor_customer_display_facts(
            rule_id=normalized_rule_id, raw=raw,
        )
        if validated is None:
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        expected_status = "non_compliant"
        if normalized_rule_id == "LX0609-05-01-04" and validated["specimen_before_first_order"]:
            expected_status = "compliant"
        if status and status != expected_status:
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    if raw is None or raw == {}:
        from .decision_model import ALLOWED_REASON_CODES_BY_FINAL_STATE

        # 展示明细是可选字段。非问题结果沿用执行器的状态、原因和说明，
        # 不因缺少明细阻断整批保存；非空事实及确定问题仍执行原合同。
        if normalized_rule_id.startswith("LX0609-") and status in {
            "compliant", "not_applicable", "data_gap",
        } and reason_code in ALLOWED_REASON_CODES_BY_FINAL_STATE[status]:
            return None
        if status == "not_executed" and reason_code == "policy_definition_pending":
            from .phase_scope import get_luxian_0609_phase_scope

            scope = get_luxian_0609_phase_scope(normalized_rule_id)
            if scope is not None and scope.catalog_registered:
                return None
    from .basic_timeliness_customer_projection import (
        basic_timeliness_allows_absent_published_facts,
        basic_timeliness_customer_fact_status_is_valid,
        is_basic_timeliness_customer_rule,
        validate_published_basic_timeliness_facts,
    )
    if is_basic_timeliness_customer_rule(normalized_rule_id):
        if raw is None or raw == {}:
            if basic_timeliness_allows_absent_published_facts(
                rule_id=normalized_rule_id, status=status, reason_code=reason_code,
            ):
                return None
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        validated = validate_published_basic_timeliness_facts(
            rule_id=normalized_rule_id, raw=raw,
        )
        if validated is None or (
            status and not basic_timeliness_customer_fact_status_is_valid(
                rule_id=normalized_rule_id, status=status, safe_facts=validated,
            )
        ):
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    if normalized_rule_id == "LX0609-06-02-01":
        from .tumor_pathology_result_mapping import (
            validate_published_pathology_report_completeness_facts,
        )

        validated = validate_published_pathology_report_completeness_facts(raw)
        if validated is None:
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    if normalized_rule_id == "LX0609-06-01-01":
        from .ct_order_course_consistency import validate_ct_display_facts

        validated = validate_ct_display_facts(raw)
        if validated is None:
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    from .course_quality_result_mapping import (
        is_course_quality_customer_rule,
        validate_published_course_quality_facts,
    )
    if is_course_quality_customer_rule(normalized_rule_id):
        valid, validated = validate_published_course_quality_facts(
            rule_id=normalized_rule_id, raw=raw, status=status, reason_code=reason_code,
        )
        if not valid:
            import logging
            from .decision_model import ALLOWED_REASON_CODES_BY_FINAL_STATE

            # 仅记录受控分类，不输出事实内容、病历身份或原文；保持原异常合同。
            known_reasons = frozenset().union(*ALLOWED_REASON_CODES_BY_FINAL_STATE.values())
            logging.getLogger(__name__).error(
                "LX0609_COURSE_CONTRACT rule=%s status=%s reason=%s facts=%s",
                normalized_rule_id,
                status if status in CANONICAL_RESULT_STATUSES else "invalid",
                reason_code if reason_code in known_reasons else "unrecognized",
                "missing" if raw is None else "empty" if raw == {} else "present",
            )
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    from .consultation_customer_projection import (
        is_consultation_customer_rule,
        validate_published_consultation_facts,
    )
    if is_consultation_customer_rule(normalized_rule_id):
        if (
            normalized_rule_id == "LX0609-03-01-04"
            and (raw is None or raw == {})
            and status == "not_applicable"
            and reason_code == "trigger_absent_complete"
        ):
            return None
        validated = validate_published_consultation_facts(rule_id=normalized_rule_id, raw=raw)
        if validated is None:
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    from .critical_value_result_mapping import (
        critical_value_customer_fact_status_is_valid,
        is_critical_value_customer_rule,
        validate_published_critical_value_facts,
    )
    if is_critical_value_customer_rule(normalized_rule_id):
        valid, validated = validate_published_critical_value_facts(rule_id=normalized_rule_id, raw=raw)
        if not valid or (
            validated is not None
            and (
                status or validated.get("failure_kind") in {
                    "critical_value_source_unavailable", "critical_value_report_time_missing",
                    "critical_value_report_time_conflict",
                } or "report_time_gaps" in validated
            )
            and not critical_value_customer_fact_status_is_valid(
                rule_id=normalized_rule_id, status=status, safe_facts=validated,
            )
        ):
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    from .continuity_result_mapping import (
        is_continuity_customer_rule,
        validate_published_continuity_facts,
    )
    if is_continuity_customer_rule(normalized_rule_id):
        valid, validated = validate_published_continuity_facts(
            rule_id=normalized_rule_id, raw=raw, status=status,
        )
        if not valid:
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    from .death_document_result_mapping import (
        is_death_document_customer_rule,
        validate_published_death_document_facts,
    )
    if is_death_document_customer_rule(normalized_rule_id):
        if raw is None or raw == {}:
            return None
        validated = validate_published_death_document_facts(rule_id=normalized_rule_id, raw=raw)
        if validated is None:
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    from .discharge_result_mapping import (
        is_discharge_customer_rule,
        validate_published_discharge_facts,
    )
    if is_discharge_customer_rule(normalized_rule_id):
        if raw is None or raw == {}:
            return None
        validated = validate_published_discharge_facts(rule_id=normalized_rule_id, raw=raw)
        if validated is None:
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        if (normalized_rule_id == "LX0609-08-01-03"
                and validated.get("authoritative_gap") in {"scope_conflict", "scope_unknown"}):
            from .discharge_result_mapping import discharge_customer_fact_status_is_valid

            if not discharge_customer_fact_status_is_valid(
                rule_id=normalized_rule_id, status=status, safe_facts=validated,
            ):
                raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    if normalized_rule_id == "LX0609-07-01-02" and raw:
        from .transfusion_result_mapping import transfusion_customer_fact_status_is_valid

        validated = validate_luxian_0609_executor_customer_display_facts(
            rule_id=normalized_rule_id, raw=raw,
        )
        if validated is None or not transfusion_customer_fact_status_is_valid(
            rule_id=normalized_rule_id, status=status, safe_facts=validated, reason_code=reason_code,
        ):
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    if (normalized_rule_id == "LX0609-07-01-03" and isinstance(raw, Mapping)
            and "unconfirmed_record_count" in raw):
        from .transfusion_result_mapping import transfusion_customer_fact_status_is_valid

        validated = validate_luxian_0609_executor_customer_display_facts(rule_id=normalized_rule_id, raw=raw)
        if (validated is None or status != "non_compliant"
                or "unconfirmed_record_count" not in validated
                or not transfusion_customer_fact_status_is_valid(
                    rule_id=normalized_rule_id, status=status, safe_facts=validated, reason_code=reason_code,
                )):
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    if (normalized_rule_id == "LX0609-07-02-02" and isinstance(raw, Mapping)
            and (raw.get("failure_kind") == "transfusion_component_unresolved"
                 or "unresolved_component_record_count" in raw)):
        # 新046形状只作受控状态/原因配对校验；不重判原始材料，不收紧旧历史形状。
        from .transfusion_result_mapping import transfusion_customer_fact_status_is_valid

        validated = validate_luxian_0609_executor_customer_display_facts(
            rule_id=normalized_rule_id, raw=raw,
        )
        if validated is None or not transfusion_customer_fact_status_is_valid(
            rule_id=normalized_rule_id, status=status, safe_facts=validated, reason_code=reason_code,
        ):
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    if normalized_rule_id in {"LX0609-06-03-05", "LX0609-06-03-06"}:
        from .routine_lab_presence import safe_routine_lab_facts
        if raw is None or raw == {}:
            if status in {"compliant", "non_compliant", "not_applicable"}:
                raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
            return None
        validated = safe_routine_lab_facts(normalized_rule_id, raw) if type(raw) is dict else None
        if validated is None:
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
        return validated
    if raw is None or not isinstance(raw, dict):
        return None
    validated = validate_luxian_0609_executor_customer_display_facts(
        rule_id=normalized_rule_id, raw=raw,
    )
    if validated is NotImplemented:
        return NotImplemented
    if validated is None:
        # 非空的已发布事实未通过其规则族合同，不能在读取时静默丢成空事实。
        raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
    if normalized_rule_id == "LX0609-03-02-01" and (
        validated.get("verification_kind") in {
            "uncertain_diagnosis_course_time_gap", "uncertain_diagnosis_discussion_body_gap",
        }
        or "candidate_course_time_gap_count" in validated
        or "discussion_body_gap_count" in validated
    ):
        from .difficult_case_result_mapping import difficult_case_customer_fact_status_is_valid

        if not difficult_case_customer_fact_status_is_valid(
            rule_id=normalized_rule_id, status=status, safe_facts=validated,
        ):
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
    if (
        validated.get("verification_kind") in {"preop_discussion_content_uncertain", "preop_summary_content_uncertain"}
        or (
            normalized_rule_id == "LX0609-04-01-04" and validated.get("verification_kind") == "preop_content_incomplete"
            and ("uncertain_fields" in validated or any("uncertain_fields" in doc for doc in validated.get("documents", [])))
        )
        or (normalized_rule_id == "LX0609-04-01-02" and status)
    ):
        from .surgery_document_result_mapping import surgery_document_customer_fact_status_is_valid

        if not surgery_document_customer_fact_status_is_valid(
            rule_id=normalized_rule_id, status=status, safe_facts=validated,
        ):
            raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
    from .antimicrobial_result_mapping import (
        antimicrobial_customer_fact_status_is_valid,
        is_antimicrobial_customer_rule,
    )
    if (
        status
        and is_antimicrobial_customer_rule(normalized_rule_id)
        and not antimicrobial_customer_fact_status_is_valid(
            rule_id=normalized_rule_id, status=status, safe_facts=validated,
        )
    ):
        raise ValueError("LX0609 客户结果解释合同不完整，拒绝交付确定问题")
    return validated


def finalizer_owns_executor_customer_display_facts(rule_id: str) -> bool:
    """返回由 Finalizer 负责 fail-closed 收敛的执行器事实合同。

    该函数只暴露合同归属，不解释规则的业务状态或事实；聚合器据此把单规则原始
    facts 交给统一 Finalizer，避免继续持有会诊族的失败语义。
    """

    from .consultation_customer_projection import is_consultation_customer_rule
    from .exam_lab_result_mapping import is_exam_lab_customer_rule
    from .transfusion_result_mapping import is_transfusion_customer_rule
    from .surgery_gate_result_mapping import is_surgery_gate_customer_rule
    from .surgery_document_result_mapping import is_surgery_document_customer_rule
    from .surgery_mdt_result_mapping import is_surgery_mdt_customer_rule
    from .course_quality_result_mapping import is_course_quality_customer_rule
    from .tumor_pathology_result_mapping import is_tumor_pathology_customer_rule
    from .difficult_case_result_mapping import is_difficult_case_customer_rule
    from .death_document_result_mapping import is_death_document_customer_rule
    from .discharge_result_mapping import is_discharge_customer_rule
    from .critical_value_result_mapping import is_critical_value_customer_rule
    from .continuity_result_mapping import is_continuity_customer_rule
    from .basic_timeliness_customer_projection import is_basic_timeliness_customer_rule
    from .antimicrobial_result_mapping import is_antimicrobial_customer_rule
    from .postoperative_result_mapping import is_postoperative_customer_rule
    from .surgery_presence_result_mapping import is_surgery_presence_customer_rule

    return (
        is_surgery_presence_customer_rule(rule_id)
        or is_surgery_gate_customer_rule(rule_id)
        or is_surgery_document_customer_rule(rule_id)
        or is_surgery_mdt_customer_rule(rule_id)
        or is_course_quality_customer_rule(rule_id)
        or is_tumor_pathology_customer_rule(rule_id)
        or is_difficult_case_customer_rule(rule_id)
        or is_death_document_customer_rule(rule_id)
        or is_discharge_customer_rule(rule_id)
        or is_consultation_customer_rule(rule_id)
        or is_exam_lab_customer_rule(rule_id)
        or is_critical_value_customer_rule(rule_id)
        or is_basic_timeliness_customer_rule(rule_id)
        or is_antimicrobial_customer_rule(rule_id)
        or is_postoperative_customer_rule(rule_id)
        or is_transfusion_customer_rule(rule_id)
        or is_continuity_customer_rule(rule_id)
    )


def finalizer_requires_public_fact_ref_evidence(rule_id: str) -> bool:
    """返回仅允许公共逐行 fact_refs 投影证据的已迁出合同。

    此处只声明证据所有权，聚合器据此停止旧来源级反查；不选择文书、也不拼装
    客户证据。其他已迁移规则族保持其已冻结的兼容证据合同。
    """

    from .critical_value_result_mapping import is_critical_value_customer_rule
    from .basic_timeliness_customer_projection import is_basic_timeliness_customer_rule
    from .antimicrobial_result_mapping import is_antimicrobial_customer_rule
    from .discharge_result_mapping import is_discharge_customer_rule
    from .postoperative_result_mapping import is_postoperative_customer_rule
    from .transfusion_result_mapping import is_transfusion_public_fact_ref_evidence_rule
    from .continuity_result_mapping import is_continuity_customer_rule
    from .surgery_mdt_result_mapping import is_surgery_mdt_customer_rule
    from .surgery_document_result_mapping import (
        is_surgery_document_public_fact_ref_evidence_rule,
    )

    return (
        is_discharge_customer_rule(rule_id)
        or is_critical_value_customer_rule(rule_id)
        or is_basic_timeliness_customer_rule(rule_id)
        or is_antimicrobial_customer_rule(rule_id)
        or is_postoperative_customer_rule(rule_id)
        or is_transfusion_public_fact_ref_evidence_rule(rule_id)
        or is_continuity_customer_rule(rule_id)
        or is_surgery_mdt_customer_rule(rule_id)
        or is_surgery_document_public_fact_ref_evidence_rule(rule_id)
    )


def finalizer_rejects_invalid_public_executor_customer_display_facts(
    rule_id: str,
) -> bool:
    """返回仍需保持公共 direct 聚合入口 ValueError 的已迁出合同。"""

    from .antimicrobial_result_mapping import is_antimicrobial_customer_rule
    from .basic_timeliness_customer_projection import is_basic_timeliness_customer_rule
    from .postoperative_result_mapping import is_postoperative_customer_rule
    from .continuity_result_mapping import is_continuity_customer_rule

    return (
        is_antimicrobial_customer_rule(rule_id)
        or is_basic_timeliness_customer_rule(rule_id)
        or is_postoperative_customer_rule(rule_id)
        or is_continuity_customer_rule(rule_id)
    )


def finalizer_validates_missing_executor_customer_display_facts(rule_id: str) -> bool:
    """仅保留需验证缺事实例外的执行器合同，不扩大到其他规则族。"""

    from .surgery_gate_result_mapping import requires_missing_facts_status_validation

    return requires_missing_facts_status_validation(rule_id)


def finalize_luxian_0609_executor_customer_display_facts(
    *,
    result: Mapping[str, Any],
    raw_facts: Any,
    contract_failure: bool = False,
    preserve_legacy_exception: bool = False,
    _validated_facts: dict[str, Any] | None | NotImplementedType = NotImplemented,
) -> tuple[dict[str, Any], bool]:
    """在单规则边界收敛执行器客户事实合同失败。

    ``handled`` 为 ``False`` 表示该规则不属于已迁出的执行器事实合同，调用方可
    继续使用原有兼容处理。对于已拥有合同的规则，事实无效必须只影响该规则并形成
    ``technical_error``；不得把技术失败误交付成临床结论或资料不足。
    """

    finalized = deepcopy(dict(result))
    if not finalizer_owns_executor_customer_display_facts(
        str(finalized.get("rule_id") or finalized.get("rule_code") or "")
    ):
        return finalized, False
    normalized_rule_id = str(
        finalized.get("rule_id") or finalized.get("rule_code") or ""
    ).strip().upper()
    safe_facts = (
        None if contract_failure else
        _validated_facts if _validated_facts is not NotImplemented else
        validate_luxian_0609_executor_customer_display_facts(
            rule_id=normalized_rule_id, raw=raw_facts,
        )
    )
    if safe_facts is NotImplemented:
        return finalized, False
    from .transfusion_result_mapping import (
        is_transfusion_customer_rule,
        is_transfusion_public_fact_ref_evidence_rule,
        transfusion_customer_fact_status_is_valid,
    )
    from .surgery_gate_result_mapping import (
        is_surgery_gate_customer_rule,
        legacy_surgery_gate_contract_error,
        surgery_gate_customer_fact_status_is_valid,
    )
    from .surgery_document_result_mapping import (
        is_surgery_document_customer_rule,
        surgery_document_customer_fact_status_is_valid,
    )
    from .surgery_mdt_result_mapping import (
        is_surgery_mdt_customer_rule,
        legacy_surgery_mdt_contract_error,
        surgery_mdt_customer_fact_status_is_valid,
    )
    from .course_quality_result_mapping import (
        course_quality_customer_fact_status_is_valid,
        is_course_quality_customer_rule,
    )
    from .difficult_case_result_mapping import (
        difficult_case_customer_fact_status_is_valid,
        is_difficult_case_customer_rule,
    )
    from .death_document_result_mapping import (
        death_document_customer_fact_status_is_valid,
        is_death_document_customer_rule,
    )
    from .discharge_result_mapping import (
        discharge_customer_fact_status_is_valid,
        is_discharge_customer_rule,
    )
    from .critical_value_result_mapping import (
        critical_value_customer_fact_status_is_valid,
        is_critical_value_customer_rule,
    )
    from .exam_lab_result_mapping import (
        exam_lab_customer_fact_status_is_valid,
        is_exam_lab_customer_rule,
    )
    from .tumor_pathology_result_mapping import (
        is_tumor_pathology_customer_rule,
        tumor_pathology_customer_fact_status_is_valid,
    )
    from .basic_timeliness_customer_projection import (
        basic_timeliness_customer_fact_status_is_valid,
        is_basic_timeliness_customer_rule,
    )
    from .antimicrobial_result_mapping import (
        antimicrobial_customer_fact_status_is_valid,
        is_antimicrobial_customer_rule,
    )
    from .postoperative_result_mapping import (
        is_postoperative_customer_rule,
        postoperative_customer_fact_status_is_valid,
    )
    rule_id = str(finalized.get("rule_id") or finalized.get("rule_code") or "")
    transfusion_status_valid = (
        is_transfusion_customer_rule(rule_id)
        and transfusion_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
            reason_code=str(finalized.get("reason_code") or ""),
        )
    )
    if (
        safe_facts is not None
        and is_transfusion_customer_rule(rule_id)
        and not transfusion_status_valid
    ):
        safe_facts = None
    surgery_gate_status_valid = (
        is_surgery_gate_customer_rule(rule_id)
        and surgery_gate_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            reason_code=str(finalized.get("reason_code") or "").strip(),
            raw_facts=raw_facts,
            safe_facts=safe_facts,
        )
    )
    if preserve_legacy_exception:
        legacy_error = legacy_surgery_gate_contract_error(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            reason_code=str(finalized.get("reason_code") or "").strip(),
            raw_facts=raw_facts,
            safe_facts=safe_facts,
        )
        if legacy_error:
            raise ValueError(legacy_error)
        if is_surgery_mdt_customer_rule(rule_id):
            legacy_mdt_error = legacy_surgery_mdt_contract_error(
                raw_facts=raw_facts,
                safe_facts=safe_facts,
            )
            if legacy_mdt_error:
                raise ValueError(legacy_mdt_error)
    if is_surgery_gate_customer_rule(rule_id) and not surgery_gate_status_valid:
        safe_facts = None
    surgery_document_status_valid = (
        is_surgery_document_customer_rule(rule_id)
        and surgery_document_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_surgery_document_customer_rule(rule_id) and not surgery_document_status_valid:
        safe_facts = None
    surgery_mdt_status_valid = (
        is_surgery_mdt_customer_rule(rule_id)
        and surgery_mdt_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_surgery_mdt_customer_rule(rule_id) and not surgery_mdt_status_valid:
        safe_facts = None
    from .continuity_result_mapping import continuity_customer_fact_status_is_valid

    if not continuity_customer_fact_status_is_valid(
        rule_id=rule_id, status=str(finalized.get("status") or "").strip().lower(),
        safe_facts=safe_facts,
    ):
        safe_facts = None
    course_quality_status_valid = (
        is_course_quality_customer_rule(rule_id)
        and course_quality_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            raw_facts=raw_facts,
            safe_facts=safe_facts,
        )
    )
    if is_course_quality_customer_rule(rule_id) and not course_quality_status_valid:
        safe_facts = None
    difficult_case_status_valid = (
        is_difficult_case_customer_rule(rule_id)
        and difficult_case_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_difficult_case_customer_rule(rule_id) and not difficult_case_status_valid:
        safe_facts = None
    death_document_status_valid = (
        is_death_document_customer_rule(rule_id)
        and death_document_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_death_document_customer_rule(rule_id) and not death_document_status_valid:
        safe_facts = None
    discharge_status_valid = (
        is_discharge_customer_rule(rule_id)
        and discharge_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_discharge_customer_rule(rule_id) and not discharge_status_valid:
        if normalized_rule_id == "LX0609-08-01-02" and safe_facts is not None:
            logger.warning("discharge_medication facts rejected category=status_mismatch")
        safe_facts = None
    critical_value_status_valid = (
        is_critical_value_customer_rule(rule_id)
        and critical_value_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_critical_value_customer_rule(rule_id) and not critical_value_status_valid:
        safe_facts = None
    exam_lab_status_valid = (
        is_exam_lab_customer_rule(rule_id)
        and exam_lab_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_exam_lab_customer_rule(rule_id) and not exam_lab_status_valid:
        safe_facts = None
    tumor_pathology_status_valid = (
        is_tumor_pathology_customer_rule(rule_id)
        and tumor_pathology_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_tumor_pathology_customer_rule(rule_id) and not tumor_pathology_status_valid:
        safe_facts = None
    basic_timeliness_status_valid = (
        is_basic_timeliness_customer_rule(rule_id)
        and basic_timeliness_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_basic_timeliness_customer_rule(rule_id) and not basic_timeliness_status_valid:
        safe_facts = None
    antimicrobial_status_valid = (
        is_antimicrobial_customer_rule(rule_id)
        and antimicrobial_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_antimicrobial_customer_rule(rule_id) and not antimicrobial_status_valid:
        safe_facts = None
    postoperative_status_valid = (
        is_postoperative_customer_rule(rule_id)
        and postoperative_customer_fact_status_is_valid(
            rule_id=rule_id,
            status=str(finalized.get("status") or "").strip().lower(),
            safe_facts=safe_facts,
        )
    )
    if is_postoperative_customer_rule(rule_id) and not postoperative_status_valid:
        safe_facts = None
    if raw_facts is None and (
        surgery_gate_status_valid
        or postoperative_status_valid
        or (
            rule_id in {"LX0609-07-01-02", "LX0609-07-02-01", "LX0609-07-02-02"}
            and (
                (
                    finalized.get("status") == "not_applicable"
                    and finalized.get("reason_code") == "transfusion_order_absent"
                )
                or (
                    finalized.get("status") == "data_gap"
                    and finalized.get("reason_code") in {
                        "transfusion_source_unavailable",
                        "transfusion_source_truncated",
                        "transfusion_projection_unavailable",
                        "transfusion_rule_projection_incomplete",
                    }
                )
            )
        )
        or (
            is_transfusion_public_fact_ref_evidence_rule(rule_id)
            and transfusion_status_valid
        )
    ):
        finalized.pop("customer_display_facts", None)
        return finalized, True
    if safe_facts is not None:
        finalized["customer_display_facts"] = safe_facts
        return finalized, True

    original_status = str(finalized.get("status") or "").strip().lower()
    original_reason_code = str(finalized.get("reason_code") or "").strip()
    # 合同失败不应保留由无效 facts 导出的临床结论、证据或资料缺口说明。
    for key in (
        "customer_display_facts",
        "customer_evidence",
        "criterion_results",
        "data_gap_details",
        "missing_sources",
        "missing_fields",
        "customer_message",
        "findings",
        "evidence",
        "suggestion",
        "evidence_items",
        # 不适用回执只证明原不适用结论；改判技术错误后不再适用，随结论一并撤下。
        "applicability_receipt",
    ):
        finalized.pop(key, None)
    finalized["status"] = "technical_error"
    finalized["result_status"] = "technical_error"
    finalized["is_compliant"] = None
    if original_status == "technical_error" and original_reason_code:
        finalized["reason_code"] = original_reason_code
    else:
        # 执行器展示事实未通过合同校验：既有合同按 model_invalid_output 交付，
        # 这里补一条诊断日志，避免与真正的模型输出格式错误混淆。
        logger.warning(
            "LX0609 展示事实未通过合同校验，改判技术错误: rule_id=%s status=%s reason_code=%s",
            str(rule_id or "").strip().upper(), original_status, original_reason_code,
        )
        finalized["reason_code"] = "model_invalid_output"
    return finalized, True


def _with_applicability_receipt(
    published: dict[str, Any],
    *,
    decision: "ReducedRuleDecision",
    evidence_snapshot: Any,
    evidence_materials: Any,
) -> dict[str, Any]:
    """在已裁决结果的出口附加不适用审计回执；只证明最终交付的不适用结论。

    事实合同失败等改判为技术错误的结果不带回执（避免回执与结论不一致）。
    缺少冻结快照时不得静默交付无依据的不适用：Canonical 交付由聚合器隔离为
    单条技术错误，legacy 兼容模式沿用既有 fail-closed。生产中归约裁决只在
    快照存在时产生。
    """

    if decision.final_state.value != "not_applicable" or published.get("status") != "not_applicable":
        return published
    from .applicability_receipt import build_applicability_receipt
    from .evidence_snapshot import Luxian0609EvidenceSnapshot

    if not isinstance(evidence_snapshot, Luxian0609EvidenceSnapshot):
        raise ValueError("applicability receipt requires evidence snapshot")
    published["applicability_receipt"] = build_applicability_receipt(
        decision=decision, snapshot=evidence_snapshot, materials=evidence_materials,
    )
    return published


def finalize_luxian_0609_reduced_customer_result(
    *,
    decision: "ReducedRuleDecision",
    raw_customer_display_facts: Mapping[str, Any] | None,
    evidence_snapshot: Any,
    evidence_materials: Any,
    trace_sink: SafeTraceSink | None = None,
) -> dict[str, Any]:
    """交付一条已裁决的客户结果，集中事实、文案和证据的唯一所有权。

    调用方只能提供 ``ReducedRuleDecision``、执行器原始事实和冻结证据会话；本
    函数负责事实合同、Renderer、公共证据投影及最终 Canonical 收敛。这样聚合器
    不再根据规则族选择事实合同或证据回退路径。
    """

    from .decision_reducer import ReducedRuleDecision
    from .basic_timeliness_customer_projection import is_basic_timeliness_customer_rule
    from .course_quality_result_mapping import is_course_quality_customer_rule
    from .consultation_customer_projection import is_consultation_customer_rule
    from .critical_value_result_mapping import is_critical_value_customer_rule
    from .continuity_result_mapping import is_continuity_customer_rule
    from .death_document_result_mapping import is_death_document_customer_rule
    from .discharge_result_mapping import is_discharge_customer_rule

    if not isinstance(decision, ReducedRuleDecision):
        raise TypeError("decision must be a ReducedRuleDecision")
    if raw_customer_display_facts is not None and not isinstance(
        raw_customer_display_facts, Mapping
    ):
        raise ValueError("invalid customer display facts")

    rule_id = decision.rule_id
    if (
        decision.evaluator_version in {"cdm-auto-scope-v1", "applicability-source-guard-v1"}
        and decision.reason_code == "source_readiness_unproven"
    ):
        # 自动取材范围不足的待核结果严禁透传执行器原始缺陷清单或完成计数；
        # 仅保留严格白名单化的非缺陷待核事实与最小可核实上下文。
        safe_gap_facts = _whitelisted_readiness_gap_facts(
            rule_id=rule_id, raw=raw_customer_display_facts,
        )
        rendered = render_luxian_0609_customer_result(
            decision=decision,
            safe_customer_display_facts=safe_gap_facts,
            trace_sink=trace_sink,
        )
        if safe_gap_facts is not None:
            rendered["customer_display_facts"] = safe_gap_facts
        _attach_safe_readiness_gap_context(
            rendered,
            decision=decision,
            safe_gap_facts=safe_gap_facts,
            evidence_snapshot=evidence_snapshot,
            evidence_materials=evidence_materials,
        )
        return finalize_luxian_0609_canonical_result(rendered)
    safe_facts = None
    finalizer_owns_facts = finalizer_owns_executor_customer_display_facts(rule_id)
    if raw_customer_display_facts is not None:
        validated_facts = validate_luxian_0609_executor_customer_display_facts(
            rule_id=rule_id,
            raw=raw_customer_display_facts,
        )
        if validated_facts is not NotImplemented:
            safe_facts = validated_facts
        if safe_facts is None and not finalizer_owns_facts:
            raise ValueError("invalid customer display facts")

    result = render_luxian_0609_customer_result(
        decision=decision,
        safe_customer_display_facts=safe_facts,
        trace_sink=trace_sink,
    )
    if safe_facts is not None:
        result["customer_display_facts"] = safe_facts
        precise_findings = customer_finding_from_controlled_facts(
            rule_id=rule_id,
            facts=safe_facts,
            status=result.get("status"),
        )
        if precise_findings:
            result["findings"] = precise_findings

    if (
        raw_customer_display_facts is not None
        or finalizer_validates_missing_executor_customer_display_facts(rule_id)
    ):
        result, handled = finalize_luxian_0609_executor_customer_display_facts(
            result=result,
            raw_facts=raw_customer_display_facts,
            preserve_legacy_exception=True,
            _validated_facts=(
                safe_facts
                if (is_basic_timeliness_customer_rule(rule_id)
                    or is_course_quality_customer_rule(rule_id)
                    or is_consultation_customer_rule(rule_id)
                    or is_critical_value_customer_rule(rule_id)
                    or is_continuity_customer_rule(rule_id)
                    or is_death_document_customer_rule(rule_id)
                    or is_discharge_customer_rule(rule_id)
                    or rule_id == "LX0609-06-02-01")
                and raw_customer_display_facts is not None
                else NotImplemented
            ),
        )
        if handled and "customer_display_facts" not in result:
            return _with_applicability_receipt(
        finalize_luxian_0609_canonical_result(result),
        decision=decision, evidence_snapshot=evidence_snapshot, evidence_materials=evidence_materials,
    )

    selected_document_evidence = project_selected_document_evidence(
        decision=decision,
        evidence_snapshot=evidence_snapshot,
        evidence_materials=evidence_materials,
    )
    if selected_document_evidence is not None:
        customer_evidence = selected_document_evidence
    elif finalizer_requires_public_fact_ref_evidence(rule_id):
        customer_evidence = []
    else:
        customer_evidence = project_legacy_source_level_evidence(
            decision=decision,
            evidence_snapshot=evidence_snapshot,
            evidence_materials=evidence_materials,
        )
    customer_evidence = enrich_customer_evidence(
        customer_evidence,
        evidence_materials=evidence_materials,
        approval_passages=(
            (raw_customer_display_facts or {}).get("_approval_passages", ())
            if rule_id == "LX0609-08-02-02" and selected_document_evidence is not None else ()
        ),
        strict_course_record_time=rule_id in {"LX0609-06-01-04", "LX0609-06-01-05"},
        preferred_source_fields=(
            {"surgery_record": "surgery_name"}
            if rule_id == "LX0609-04-02-03"
            else (
                {"presurg_discussion": "discuss_staff"}
                if rule_id == "LX0609-04-01-03" and safe_facts
                and safe_facts.get("mdt_assessment_basis") == "discuss_staff"
                else None
            )
        ),
    )
    if rule_id == "LX0609-06-01-01" and safe_facts:
        required_positions = {
            position for order in safe_facts["order_results"]
            for position in (*order["order_reference_positions"],
                             *(location["reference_position"] for location in order["course_locations"]))
        }
        located_positions = {
            position for evidence in customer_evidence
            for position in evidence.get("decision_reference_positions", ())
        }
        if not required_positions.issubset(located_positions):
            # 已知的单规则发布合同失败，复用既有清除临床结论的失败路径。
            # 不放行失去定位的事实，也不让该异常逃出整个病例的聚合。
            result, _ = finalize_luxian_0609_executor_customer_display_facts(
                result=result, raw_facts=None, contract_failure=True,
            )
            return _with_applicability_receipt(
        finalize_luxian_0609_canonical_result(result),
        decision=decision, evidence_snapshot=evidence_snapshot, evidence_materials=evidence_materials,
    )
    if customer_evidence:
        result["customer_evidence"] = customer_evidence
    if (
        rule_id == "LX0609-12-02-01"
        and not customer_evidence
        and str(result.get("status") or "").strip().lower() == "non_compliant"
    ):
        # 074 的空证据定位是已知且可解释的缺口：判定依据来自入院记录的结构化
        # 诊断声明，而客户可见的文书正文不含该行。这里只在客户结论后追加一句
        # 固定说明：不改原有结论句子、不改事实、不改证据、不改状态与原因码；
        # 文案常量唯一所有者在 customer_renderer，Finalizer 不另写字面量。
        base_conclusion = str(
            result.get("customer_conclusion") or result.get("findings") or ""
        ).strip()
        result["customer_conclusion"] = (
            f"{base_conclusion}{LX0609_074_NO_EVIDENCE_LOCATION_NOTE}"
        )
    if (
        decision.final_state.value == "data_gap"
        and (
            decision.reason_code == "source_readiness_unproven"
            or (
                decision.rule_id in {"LX0609-06-01-03", "LX0609-06-04-01"}
                and decision.reason_code in {"source_unavailable", "source_truncated", "source_query_error"}
            )
        )
    ):
        _attach_safe_readiness_gap_context(
            result,
            decision=decision,
            safe_gap_facts=safe_facts if isinstance(safe_facts, Mapping) else None,
            evidence_snapshot=evidence_snapshot,
            evidence_materials=evidence_materials,
        )
    return _with_applicability_receipt(
        finalize_luxian_0609_canonical_result(result),
        decision=decision, evidence_snapshot=evidence_snapshot, evidence_materials=evidence_materials,
    )


def _whitelisted_readiness_gap_facts(
    *, rule_id: str, raw: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """仅白名单提取非缺陷待核事实，绝不透传已降级缺陷或原始自由字段。"""

    if not isinstance(raw, Mapping):
        return None
    normalized = str(rule_id or "").strip().upper()
    kind = raw.get("failure_kind")
    if normalized == "LX0609-08-02-02" and kind in {
        "predischarge_approval_window_course_missing",
        "predischarge_approval_course_body_missing",
        "predischarge_approval_semantic_not_run",
        "predischarge_approval_coverage_unproven",
    }:
        from .discharge_result_mapping import safe_discharge_customer_display_facts

        return safe_discharge_customer_display_facts(rule_id=normalized, raw=raw)
    if (
        normalized == "LX0609-02-01-03"
        and kind == "course_interval_source_gap"
        and raw.get("gap_source") == "inpat_nondrug_order.unstable_order"
        and raw.get("gap_kind") == "coverage_unproven"
    ):
        from .course_quality_result_mapping import safe_course_quality_customer_display_facts

        return safe_course_quality_customer_display_facts(rule_id=normalized, raw=raw)
    if normalized == "LX0609-06-04-01" and kind == "critical_value_coverage_unproven":
        from .critical_value_result_mapping import safe_critical_value_customer_display_facts

        return safe_critical_value_customer_display_facts(rule_id=normalized, raw=raw)
    return None


def _short_window_display(iso_str: str | None, *, peer_iso: str | None = None) -> str:
    if not iso_str:
        return ""
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return iso_str
    if peer_iso:
        try:
            peer_dt = datetime.fromisoformat(peer_iso.replace("Z", "+00:00"))
            if dt.date() == peer_dt.date():
                return dt.strftime("%H:%M")
        except ValueError:
            pass
    return dt.strftime("%Y-%m-%d %H:%M")


def _extract_covered_until(scope: Mapping[str, Any] | None) -> str | None:
    if not isinstance(scope, Mapping):
        return None
    cred = scope.get("coverage_credential")
    if not isinstance(cred, Mapping):
        return None
    from ..frozen_coverage_contract import _parse_clinical_instant, DEFAULT_TIMEZONE
    from zoneinfo import ZoneInfo

    try:
        tz = ZoneInfo(str(cred.get("timezone") or DEFAULT_TIMEZONE))
    except Exception:
        return None
    eff_end = _parse_clinical_instant(cred.get("effective_end"), tz, is_end=True)
    wm = _parse_clinical_instant(cred.get("watermark"), tz, is_end=True)
    candidates = [item[0] for item in (eff_end, wm) if item is not None]
    return min(candidates).isoformat() if candidates else None


def _pilot_coverage_reason_message(
    *,
    rule_id: str,
    source_key: str,
    block_reason: str,
    required_window: Mapping[str, str] | None,
    covered_until: str | None,
    existing_findings: str,
) -> str:
    base_key = source_key.split(".")[0]
    label = _CUSTOMER_SOURCE_LABELS.get(source_key) or _CUSTOMER_SOURCE_LABELS.get(base_key) or source_key
    is_cv = rule_id == "LX0609-06-04-01"
    kind_prefix = "处置资料" if is_cv else "检查资料"
    tail = (
        "暂无法核对危急值是否在6小时内处置。"
        if is_cv
        else "当前无法完整确认CT/MRI检查报告是否齐全。"
    )
    req_end = required_window.get("end") if isinstance(required_window, Mapping) else None
    if block_reason in {
        "event_window_watermark_insufficient",
        "event_window_outside_effective_window",
        "watermark_insufficient",
        "outside_effective_window",
    }:
        cov_txt = _short_window_display(covered_until, peer_iso=req_end)
        req_txt = _short_window_display(req_end, peer_iso=covered_until)
        if cov_txt and req_txt:
            msg = f"{kind_prefix}（{label}）只覆盖至{cov_txt}，需核对至{req_txt}，{tail}"
        elif cov_txt:
            msg = f"{kind_prefix}（{label}）只覆盖至{cov_txt}，未完整覆盖所需核对时间窗，{tail}"
        else:
            msg = f"{kind_prefix}（{label}）未覆盖所需核对时间窗，{tail}"
    elif block_reason == "time_axis_unmapped":
        msg = f"{kind_prefix}（{label}）仅证明文书记录或提交时间，未确认与业务发生时间的映射关系，{tail}"
    elif block_reason in {"date_gap", "event_window_date_gap"}:
        msg = f"{kind_prefix}（{label}）在核对时间窗内存在同步缺口，{tail}"
    elif block_reason in {"truncated", "source_truncated"}:
        msg = f"{kind_prefix}（{label}）读取结果发生截断，{tail}"
    elif block_reason in {"query_error", "source_query_error"}:
        msg = f"{kind_prefix}（{label}）查询失败，{tail}"
    elif block_reason == "unissued":
        msg = f"{kind_prefix}（{label}）尚未签发覆盖凭据，{tail}"
    elif block_reason in {"table_missing", "columns_missing", "business_time_column_missing"}:
        msg = f"{kind_prefix}（{label}）缺表或缺必需字段，{tail}"
    elif block_reason in {"business_time_field_mismatch", "business_time_semantic_unproven", "unsupported_contract_version"}:
        msg = f"{kind_prefix}（{label}）覆盖凭据语义或版本未通过核验（{block_reason}），{tail}"
    elif block_reason in {"visit_window_unproven", "visit_window_invalid", "clinical_anchor_conflict"}:
        msg = f"{kind_prefix}（{label}）因临床住院时间锚点不足或冲突无法确认覆盖范围，{tail}"
    else:
        msg = f"{kind_prefix}（{label}）覆盖状态未确认（{block_reason}），{tail}"

    if not is_cv and existing_findings.startswith("已找到 ") and "份正式CT/MRI检查报告" in existing_findings:
        prefix = existing_findings.split("，", 1)[0]
        return f"{prefix}，但{msg}"
    return msg


def _attach_pilot_coverage_traceability(
    *,
    result: dict[str, Any],
    details: dict[str, Any],
    decision: "ReducedRuleDecision",
    safe_gap_facts: Mapping[str, Any] | None,
    evidence_snapshot: Any,
    evidence_materials: Any,
    automatic_source_scope: Any,
) -> None:
    """仅为 06-01-03 / 06-04-01 在 data_gap_details 与安全文案保留首个阻断来源、原因与证据引用。"""
    if decision.rule_id not in {"LX0609-06-01-03", "LX0609-06-04-01"}:
        return
    details["evidence_refs"] = list(decision.fact_refs)

    first_source: str | None = None
    block_reason: str | None = None
    required_window: dict[str, str] | None = None
    covered_until: str | None = None
    has_new_contract = False

    if isinstance(safe_gap_facts, Mapping) and safe_gap_facts.get("failure_kind") == "critical_value_coverage_unproven":
        first_source = str(safe_gap_facts.get("blocking_source") or "")
        block_reason = str(safe_gap_facts.get("blocking_reason") or "source_readiness_unproven")
        req_s = str(safe_gap_facts.get("required_window_start") or "")
        req_e = str(safe_gap_facts.get("required_window_end") or "")
        if req_s or req_e:
            required_window = {"start": req_s, "end": req_e}
        covered_until = safe_gap_facts.get("covered_until") if isinstance(safe_gap_facts.get("covered_until"), str) else None
        if not details.get("trigger_reason_code") and isinstance(safe_gap_facts.get("trigger_reason_code"), str):
            details["trigger_reason_code"] = str(safe_gap_facts["trigger_reason_code"])
        has_new_contract = True
    else:
        ordered_sources = (
            ("crisis_value_record", "daily_course_record", "senior_course_record", "labtest_master", "labtest_item_report")
            if decision.rule_id == "LX0609-06-04-01"
            else ("exam_master", "exam_item_report", "inpat_nondrug_order.exam_lab_order")
        )
        for src_key in ordered_sources:
            scope = evidence_materials.scope(src_key) if evidence_materials is not None and hasattr(evidence_materials, "scope") else None
            if scope is None:
                scope = automatic_source_scope(src_key)
            if isinstance(scope, Mapping) and scope.get("coverage_contract_version"):
                has_new_contract = True
            if scope is None:
                from .. import case_material_snapshot as case_material
                state = case_material.context()
                if isinstance(state, Mapping) and state.get("automatic_material") is not None:
                    first_source = src_key
                    block_reason = "scope_entry_missing"
                    has_new_contract = bool(state["automatic_material"].get("coverage_contract"))
                    break
                continue
            if (
                scope.get("can_judge_clinical_absence") is not True
                or scope.get("status") in {"empty_unconfirmed", "table_missing", "columns_missing", "not_supplied", "scope_missing"}
            ):
                first_source = src_key
                block_reason = str(scope.get("coverage_reason") or scope.get("read_outcome") or scope.get("status") or "coverage_unproven")
                covered_until = _extract_covered_until(scope)
                break
        if first_source is None and decision.rule_id == "LX0609-06-01-03" and evidence_materials is not None:
            from ..frozen_coverage_contract import describe_event_window_block
            from .extended_document.shared import _parse_datetime

            for src_key, req_axis, time_fields in (
                ("exam_master", "execution_time", ("exam_time", "exam_datetime")),
                ("exam_item_report", "report_time", ("report_time", "report_datetime")),
                ("inpat_nondrug_order.exam_lab_order", "order_time", ("prescribed_datetime", "order_time", "start_time")),
            ):
                scope = evidence_materials.scope(src_key) if hasattr(evidence_materials, "scope") else None
                if not isinstance(scope, Mapping) or not scope.get("coverage_contract_version"):
                    continue
                has_new_contract = True
                try:
                    rows = evidence_materials.rows(src_key)
                except Exception:
                    rows = ()
                parsed_times = [
                    dt
                    for row in rows
                    for field in time_fields
                    if (dt := _parse_datetime(row.get(field))) is not None
                ]
                if parsed_times:
                    info = describe_event_window_block(
                        scope,
                        window_start=min(parsed_times),
                        window_end=max(parsed_times),
                        required_time_axis=req_axis,
                    )
                    if not info["covered"]:
                        first_source = src_key
                        block_reason = str(info["reason"])
                        required_window = dict(info["required_window"])
                        covered_until = info.get("covered_until")
                        break
                elif req_axis not in (scope.get("covered_time_axes") or ()):
                    first_source = src_key
                    block_reason = "time_axis_unmapped"
                    covered_until = _extract_covered_until(scope)
                    break

    if first_source:
        details["first_blocking_source"] = first_source
    if block_reason:
        details["coverage_block_reason"] = block_reason
    if required_window:
        details["required_window"] = required_window
    if covered_until:
        details["covered_until"] = covered_until

    if has_new_contract and first_source and block_reason:
        msg = _pilot_coverage_reason_message(
            rule_id=decision.rule_id,
            source_key=first_source,
            block_reason=block_reason,
            required_window=required_window,
            covered_until=covered_until,
            existing_findings=str(result.get("findings") or ""),
        )
        result["findings"] = msg
        result["customer_message"] = msg
        details["customer_message"] = msg


def _attach_safe_readiness_gap_context(
    result: dict[str, Any],
    *,
    decision: "ReducedRuleDecision",
    safe_gap_facts: Mapping[str, Any] | None,
    evidence_snapshot: Any,
    evidence_materials: Any,
) -> None:
    """在既有 data_gap_details 中写入少量可核实、零原文的首次触发上下文。"""

    from .applicability_receipt import consumed_source_keys
    from .decision_binding import _allowed_source_keys
    from .evidence_snapshot import Luxian0609EvidenceSnapshot
    from ..automatic_material_scope import source_scope as automatic_source_scope

    details = dict(result.get("data_gap_details")) if isinstance(result.get("data_gap_details"), Mapping) else {}
    if decision.guard_origin_reason_code:
        details["trigger_reason_code"] = decision.guard_origin_reason_code

    doc_types: list[str] = []
    if isinstance(safe_gap_facts, Mapping):
        checked_dates = safe_gap_facts.get("checked_dates")
        if isinstance(checked_dates, list) and len(checked_dates) == 2 and all(isinstance(item, str) for item in checked_dates):
            details["evaluation_window"] = list(checked_dates)
        window_count = safe_gap_facts.get("window_course_count")
        if type(window_count) is int and window_count >= 0:
            details["window_available_count"] = window_count
        gap_source = safe_gap_facts.get("gap_source")
        if isinstance(gap_source, str) and gap_source in _CUSTOMER_SOURCE_LABELS:
            doc_types.append(_CUSTOMER_SOURCE_LABELS[gap_source])
        elif decision.rule_id == "LX0609-08-02-02":
            doc_types.extend(["日常病程记录", "上级医师查房记录"])

    if not doc_types and isinstance(evidence_snapshot, Luxian0609EvidenceSnapshot):
        try:
            if decision.evaluator_version in {"cdm-auto-scope-v1", "applicability-source-guard-v1"}:
                keys = consumed_source_keys(
                    decision=decision,
                    snapshot=evidence_snapshot,
                    materials=evidence_materials,
                ) or _allowed_source_keys(decision.rule_id)
            else:
                keys = _allowed_source_keys(decision.rule_id)
        except Exception:
            keys = frozenset()
        unproven_keys: list[str] = []
        fallback_keys: list[str] = []
        for source_key in sorted(keys):
            if source_key == "evaluation_context.horizon":
                continue
            scope = None
            if evidence_materials is not None and hasattr(evidence_materials, "scope"):
                scope = evidence_materials.scope(source_key)
            if scope is None:
                scope = automatic_source_scope(source_key)
            label = _CUSTOMER_SOURCE_LABELS.get(source_key) or _CUSTOMER_SOURCE_LABELS.get(source_key.split(".")[0])
            if not label:
                continue
            if scope is not None and (
                scope.get("can_judge_clinical_absence") is not True
                or scope.get("status") in {"empty_unconfirmed", "table_missing", "columns_missing", "not_supplied"}
            ):
                if label not in unproven_keys:
                    unproven_keys.append(label)
            elif label not in fallback_keys:
                fallback_keys.append(label)
        doc_types = unproven_keys or fallback_keys

    if doc_types:
        details["required_document_types"] = doc_types
    details["coverage_confirmed"] = False
    _attach_pilot_coverage_traceability(
        result=result,
        details=details,
        decision=decision,
        safe_gap_facts=safe_gap_facts,
        evidence_snapshot=evidence_snapshot,
        evidence_materials=evidence_materials,
        automatic_source_scope=automatic_source_scope,
    )
    result["data_gap_details"] = details


def _missing_sources_from_customer_facts(result: Mapping[str, Any]) -> list[str]:
    facts = result.get("customer_display_facts")
    if not isinstance(facts, Mapping):
        return []
    raw_values = facts.get("missing_sources")
    if not isinstance(raw_values, (list, tuple)):
        raw_values = [facts.get("missing_source")]
    labels: list[str] = []
    for value in raw_values:
        label = _CUSTOMER_SOURCE_LABELS.get(str(value or "").strip().lower())
        if label and label not in labels:
            labels.append(label)
    return labels


def _complete_data_gap_explanation(result: dict[str, Any]) -> None:
    rule_id = str(result.get("rule_id") or result.get("rule_code") or "").strip().upper()
    reason_code = str(result.get("reason_code") or "").strip().lower()
    defaults = _RULE_DATA_GAP_EXPLANATIONS.get(
        (rule_id, reason_code),
        _DATA_GAP_EXPLANATIONS.get(reason_code, _DEFAULT_DATA_GAP_EXPLANATION),
    )
    existing_details = result.get("data_gap_details")
    from .surgery_gate_result_mapping import surgery_timeliness_gap_display
    surgery_gap = surgery_timeliness_gap_display(result.get("customer_display_facts")) if rule_id == "LX0609-04-02-01" else None
    if surgery_gap is not None:
        defaults = {**defaults, "missing_fields": surgery_gap[0]}
    from .course_quality_result_mapping import course_007_gap_display
    course_gap = course_007_gap_display(result.get("customer_display_facts")) if rule_id == "LX0609-02-01-03" else None
    if course_gap is not None:
        course_gap_label = (
            "稳定组适用性待核实"
            if isinstance(result.get("customer_display_facts"), Mapping)
            and result["customer_display_facts"].get("gap_kind") == "coverage_unproven"
            else "查房间隔核对资料不足"
        )
        defaults = {**defaults, "missing_sources": course_gap[0], "missing_fields": course_gap[1], "reason_label": course_gap_label}
    from .tumor_pathology_result_mapping import pathology_report_gap_missing_fields
    pathology_report_gap_fields = (
        pathology_report_gap_missing_fields(result.get("customer_display_facts"))
        if rule_id in {"LX0609-06-02-03", "LX0609-06-02-02"}
        and reason_code == "required_field_missing"
        else None
    )
    if pathology_report_gap_fields is not None:
        defaults = {
            **defaults,
            "missing_sources": [],
            "missing_fields": pathology_report_gap_fields,
            "reason_label": "病理报告字段不完整",
        }
    from .continuity_result_mapping import (
        consultation_business_time_gap_display,
        physician_signature_gap_fields,
        transfer_event_association_gap_display,
    )
    signature_gap_fields = (
        physician_signature_gap_fields(result.get("customer_display_facts"))
        if rule_id == "LX0609-10-01-01" and reason_code == "required_field_missing"
        else None
    )
    if signature_gap_fields is not None:
        defaults = {**defaults, "missing_fields": signature_gap_fields}
    transfer_association_gap = (
        transfer_event_association_gap_display(result.get("customer_display_facts"))
        if rule_id in {"LX0609-10-02-01", "LX0609-10-02-02"}
        and reason_code == "association_failed"
        else None
    )
    if transfer_association_gap is not None:
        defaults = {
            **defaults,
            "reason_label": "转科事件与文书关联信息不足",
            "missing_sources": [],
            "missing_fields": transfer_association_gap[0],
        }
    consultation_time_gap = (
        consultation_business_time_gap_display(result.get("customer_display_facts"))
        if rule_id == "LX0609-04-02-07" and reason_code == "authoritative_time_missing"
        else None
    )
    if consultation_time_gap is not None:
        defaults = {
            **defaults,
            "reason_label": "会诊业务时间缺失",
            "missing_sources": [],
            "missing_fields": consultation_time_gap[0],
        }
    from .discharge_result_mapping import (
        discharge_approval_gap_display,
        discharge_course_body_gap_display,
        discharge_course_time_gap_display,
    )
    discharge_body_gap = discharge_course_body_gap_display(rule_id, result.get("customer_display_facts"))
    if discharge_body_gap is not None:
        defaults = {**defaults, "missing_sources": [], "missing_fields": discharge_body_gap[0]}
    discharge_time_gap = discharge_course_time_gap_display(rule_id, result.get("customer_display_facts"))
    if discharge_time_gap is not None:
        defaults = {**defaults, "missing_sources": [], "missing_fields": discharge_time_gap[0]}
    discharge_approval_gap = discharge_approval_gap_display(rule_id, result.get("customer_display_facts"))
    if discharge_approval_gap is not None:
        defaults = {
            **defaults,
            "missing_sources": discharge_approval_gap[0],
            "missing_fields": discharge_approval_gap[1],
            "reason_label": discharge_approval_gap[2],
        }
    completed_details = (
        dict(existing_details) if isinstance(existing_details, Mapping) else {}
    )

    def is_present(value: Any) -> bool:
        return value is not None and not (
            isinstance(value, str) and not value.strip()
        )

    def consistent_value(field: str, default: Any) -> Any:
        top_present = field in result and is_present(result.get(field))
        detail_present = field in completed_details and is_present(
            completed_details.get(field)
        )
        top_value = result.get(field)
        detail_value = completed_details.get(field)
        if top_present and detail_present and top_value != detail_value:
            raise ValueError(f"conflicting data gap explanation field: {field}")
        if top_present:
            return top_value
        if detail_present:
            return detail_value
        return default

    missing_sources = [
        item.strip()
        for item in consistent_value(
            "missing_sources",
            _missing_sources_from_customer_facts(result)
            or defaults["missing_sources"],
        )
        if isinstance(item, str) and item.strip()
    ]
    missing_fields = [
        item.strip()
        for item in consistent_value("missing_fields", defaults["missing_fields"])
        if isinstance(item, str) and item.strip()
    ]
    from .customer_renderer import data_gap_customer_message

    default_customer_message = data_gap_customer_message(
        rule_id=rule_id,
        reason_code=reason_code,
        missing_sources=missing_sources,
    )
    if surgery_gap is not None:
        default_customer_message = surgery_gap[1]
    if course_gap is not None:
        default_customer_message = course_gap[2]
    if pathology_report_gap_fields is not None:
        default_customer_message = customer_finding_from_controlled_facts(
            rule_id=rule_id, facts=result.get("customer_display_facts")
        )
    if signature_gap_fields is not None:
        default_customer_message = customer_finding_from_controlled_facts(
            rule_id=rule_id, facts=result.get("customer_display_facts")
        )
    if transfer_association_gap is not None:
        default_customer_message = transfer_association_gap[1]
    if consultation_time_gap is not None:
        default_customer_message = consultation_time_gap[1]
    if discharge_time_gap is not None:
        default_customer_message = discharge_time_gap[1]
    if discharge_body_gap is not None:
        default_customer_message = discharge_body_gap[1]
    if discharge_approval_gap is not None:
        default_customer_message = discharge_approval_gap[3]
    if (
        rule_id == "LX0609-04-01-02"
        and isinstance(result.get("customer_display_facts"), Mapping)
        and result["customer_display_facts"].get("failure_kind")
        in {"rescue_evidence_conflict", "rescue_evidence_insufficient"}
    ):
        controlled_039_gap = customer_finding_from_controlled_facts(
            rule_id=rule_id, facts=result.get("customer_display_facts")
        )
        if controlled_039_gap:
            default_customer_message = controlled_039_gap
        if result["customer_display_facts"].get("failure_kind") == "rescue_evidence_conflict":
            defaults = {**defaults, "reason_label": "手术实施目的记录冲突"}
        else:
            defaults = {**defaults, "reason_label": "手术实施目的资料不足"}
    customer_message = str(
        consistent_value("customer_message", default_customer_message)
    ).strip()
    result["missing_sources"] = missing_sources
    result["missing_fields"] = missing_fields
    result["customer_message"] = customer_message
    detail_reason_code = str(completed_details.get("reason_code") or "").strip().lower()
    if detail_reason_code and detail_reason_code != reason_code:
        raise ValueError("conflicting data gap explanation field: reason_code")
    completed_details.setdefault("reason_code", reason_code)
    completed_details.setdefault("reason_label", defaults["reason_label"])
    completed_details["missing_sources"] = missing_sources
    completed_details["missing_fields"] = missing_fields
    completed_details.setdefault("customer_message", customer_message)
    result["data_gap_details"] = completed_details


def _is_compliant_for_status(status: str) -> bool | None:
    if status == "compliant":
        return True
    if status == "non_compliant":
        return False
    return None


def finalize_luxian_0609_canonical_result(
    result: Mapping[str, Any],
) -> dict[str, Any]:
    """补齐状态兼容字段与资料缺口说明，不重新判定业务状态。"""

    if not isinstance(result, Mapping):
        raise TypeError("result must be a mapping")
    rule_id = str(result.get("rule_id") or result.get("rule_code") or "").strip().upper()
    if not rule_id:
        raise ValueError("canonical result requires rule_id")
    status = str(result.get("status") or "").strip().lower()
    if status not in CANONICAL_RESULT_STATUSES:
        raise ValueError("canonical result has invalid status")

    finalized = deepcopy(dict(result))
    finalized["rule_id"] = rule_id
    finalized["status"] = status
    finalized["result_status"] = status
    finalized["is_compliant"] = _is_compliant_for_status(status)

    if status == "data_gap":
        _complete_data_gap_explanation(finalized)
    return finalized


def finalize_luxian_0609_missing_decision_result(
    *,
    wrapper: Mapping[str, Any],
    reason_code: str = "decision_contract_violation",
) -> dict[str, Any]:
    """把正式 Canonical 主链缺少裁决或单条交付合同失败收敛为纯技术失败。

    该入口只处理交付合同失败，不读取旧执行结果、临床事实或证据；因此不会
    把编排缺陷伪装成资料不足，也不会把聚合器重新变成规则解释器。
    """

    from .decision_model import ALLOWED_REASON_CODES_BY_FINAL_STATE

    if reason_code not in ALLOWED_REASON_CODES_BY_FINAL_STATE["technical_error"]:
        raise ValueError("invalid technical failure reason code")

    from ..luxian_0609_result_schema import (
        CUSTOMER_SCHEMA_VERSION,
        RULE_SET_VERSION,
    )
    from ..luxian_0609_rule_catalog import LUXIAN_0609_RULE_SET_KEY

    rule_id = str(wrapper.get("rule_id") or wrapper.get("rule_code") or "").strip().upper()
    if not rule_id:
        raise ValueError("canonical wrapper requires rule_id")
    return finalize_luxian_0609_canonical_result({
        "rule_id": rule_id,
        "rule_code": rule_id,
        "qc_point_id": rule_id,
        "rule_name": str(wrapper.get("name") or wrapper.get("rule_name") or rule_id).strip(),
        "rule_version": str(wrapper.get("rule_version") or "").strip(),
        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": RULE_SET_VERSION,
        "schema_version": CUSTOMER_SCHEMA_VERSION,
        "status": "technical_error",
        "reason_code": reason_code,
        "findings": "质控执行结果不完整，本项未形成可交付的判定。",
        "evidence": "",
        "suggestion": "请重试本次质控；若仍失败，请检查规则执行与裁决绑定链路。",
        "confidence": 0.0,
        "evidence_items": [],
        "criterion_results": [],
        "metadata": {
            "execution_source": "lx0609_canonical_delivery_guard",
            "executor_type": "program",
            "reason_code": reason_code,
            "technical_error_internal": True,
        },
    })


# 单条客户结果在发布边界未满足解释/事实合同；属确定性程序问题，不自动补跑。
CUSTOMER_RESULT_CONTRACT_VIOLATION = "customer_result_contract_violation"
# 进入失败清单而非交付条目的状态，保存层不对其执行客户解释合同。
_UNDELIVERED_FAILURE_STATUSES = frozenset({"technical_error", "uncertain"})


def luxian_0609_customer_result_contract_holds(result: Mapping[str, Any]) -> bool:
    """在单规则边界执行保存层同一份客户解释合同，提前发现不可交付条目。"""

    rule_id = str(result.get("rule_id") or result.get("rule_code") or "").strip().upper()
    status = str(result.get("status") or "").strip().lower()
    if not rule_id.startswith("LX0609-") or status in _UNDELIVERED_FAILURE_STATUSES:
        return True
    try:
        safe_facts = validate_luxian_0609_published_customer_display_facts(
            rule_id=rule_id,
            raw=result.get("customer_display_facts"),
            status=status,
            reason_code=str(result.get("reason_code") or "").strip(),
        )
    except (TypeError, ValueError, KeyError):
        return False
    return customer_explanation_satisfied(
        rule_id=rule_id,
        status=status,
        safe_display_facts=safe_facts if isinstance(safe_facts, dict) else None,
        criterion_results=result.get("criterion_results"),
    )


def enforce_luxian_0609_customer_result_contract(
    result: dict[str, Any],
    *,
    wrapper: Mapping[str, Any],
) -> dict[str, Any]:
    """合同不满足时只把本条改判技术错误，同病例、同批其他结果照常交付。"""

    if luxian_0609_customer_result_contract_holds(result):
        return result
    logger.warning(
        "LX0609 单条客户结果未满足交付合同，改判技术错误: rule_id=%s status=%s",
        str(result.get("rule_id") or "").strip().upper(),
        str(result.get("status") or "").strip().lower(),
    )
    return finalize_luxian_0609_missing_decision_result(
        wrapper=wrapper,
        reason_code=CUSTOMER_RESULT_CONTRACT_VIOLATION,
    )
