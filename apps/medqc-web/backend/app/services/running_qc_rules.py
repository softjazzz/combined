"""运行病历质控 55 条正式规则运行态适配权威清单。

严格遵循以下红线：
1. 完整保留既有 55 启用 / 28 暂停（及总表全部条目）口径，不改写 ``luxian_0609_rule_master``；
2. 明确隔离 E 组 6 条终末专属规则与全部暂停/非默认规则，确保永不进入常规运行质控及运行评分分母；
3. A(3)+B(4)+C(17)=24 条第一阶段重点规则完成运行态适配声明（``status="adapted"``）；
4. D(25) 条基于源码实现与数据契约客观划分为 ``adapted_with_contract``（16 条）与 ``blocked``（9 条），绝不强行凑数；
5. 不包含任何以正则/关键词替代医学语义判断的逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Iterable, Mapping

from .luxian_0609.rule_contracts import (
    Luxian0609RuleContract,
    load_luxian_0609_rule_contracts,
)
from .luxian_0609.source_registry import allowed_source_keys
from .luxian_0609_rule_master import (
    LUXIAN_0609_RULE_DEFINITION_VERSION,
    LUXIAN_0609_RULE_MASTER_VERSION,
    Luxian0609RuleMasterEntry,
    load_luxian_0609_rule_master,
)

RUNNING_QC_RULES_MATRIX_VERSION = "running-qc-rules-v1"

# 五组权威规则划分（合计 55 条正式默认启用规则）
RUNNING_GROUP_A_RULE_IDS: tuple[str, ...] = (
    "LX0609-01-01-02",
    "LX0609-01-02-02",
    "LX0609-12-01-01",
)

RUNNING_GROUP_B_RULE_IDS: tuple[str, ...] = (
    "LX0609-01-01-01",
    "LX0609-01-02-01",
    "LX0609-02-01-01",
    "LX0609-02-01-02",
)

RUNNING_GROUP_C_RULE_IDS: tuple[str, ...] = (
    "LX0609-02-01-03",
    "LX0609-02-01-04",
    "LX0609-02-01-05",
    "LX0609-12-01-02",
    "LX0609-03-01-01",
    "LX0609-03-01-04",
    "LX0609-03-01-05",
    "LX0609-04-01-01",
    "LX0609-04-01-03",
    "LX0609-04-01-04",
    "LX0609-04-01-05",
    "LX0609-04-02-01",
    "LX0609-04-04-03",
    "LX0609-04-05-01",
    "LX0609-04-05-02",
    "LX0609-04-05-03",
    "LX0609-10-04-01",
)

# D 组（25 条）：基于实际源码链路客观拆分为两类
RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS: tuple[str, ...] = (
    "LX0609-05-01-03",
    "LX0609-05-01-04",
    "LX0609-05-01-06",
    "LX0609-05-02-01",
    "LX0609-06-01-01",
    "LX0609-06-01-02",
    "LX0609-06-01-03",
    "LX0609-06-01-04",
    "LX0609-06-01-05",
    "LX0609-06-02-01",
    "LX0609-06-02-02",
    "LX0609-06-03-02",
    "LX0609-06-03-03",
    "LX0609-06-03-04",
    "LX0609-06-03-05",
    "LX0609-06-03-06",
)

RUNNING_BLOCKED_RULE_IDS: tuple[str, ...] = (
    "LX0609-06-02-03",
    "LX0609-06-04-01",
    "LX0609-06-04-02",
    "LX0609-09-01-01",
    "LX0609-09-01-02",
    "LX0609-10-01-01",
    "LX0609-10-02-01",
    "LX0609-10-02-02",
    "LX0609-10-03-01",
)

RUNNING_GROUP_D_RULE_IDS: tuple[str, ...] = (
    *RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS,
    *RUNNING_BLOCKED_RULE_IDS,
)

# E 组（6 条）：终末专属规则，严禁纳入常规运行质控及运行评分分母
RUNNING_TERMINAL_ONLY_RULE_IDS: tuple[str, ...] = (
    "LX0609-08-01-01",
    "LX0609-08-01-02",
    "LX0609-08-01-04",
    "LX0609-08-01-05",
    "LX0609-08-02-01",
    "LX0609-08-02-02",
)
RUNNING_GROUP_E_RULE_IDS: tuple[str, ...] = RUNNING_TERMINAL_ONLY_RULE_IDS

RUNNING_PHASE1_ADAPTED_RULE_IDS: tuple[str, ...] = (
    *RUNNING_GROUP_A_RULE_IDS,
    *RUNNING_GROUP_B_RULE_IDS,
    *RUNNING_GROUP_C_RULE_IDS,
)

RUNNING_EXECUTABLE_RULE_IDS: tuple[str, ...] = (
    *RUNNING_PHASE1_ADAPTED_RULE_IDS,
    *RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS,
)

RUNNING_ALL_FORMAL_55_RULE_IDS: tuple[str, ...] = (
    *RUNNING_GROUP_A_RULE_IDS,
    *RUNNING_GROUP_B_RULE_IDS,
    *RUNNING_GROUP_C_RULE_IDS,
    *RUNNING_GROUP_D_RULE_IDS,
    *RUNNING_GROUP_E_RULE_IDS,
)

_GROUP_LABELS: Mapping[str, str] = {
    "A": "A 已有文书内容试评",
    "B": "B 首批时限验证",
    "C": "C 按事件扩展",
    "D": "D 先补来源或关联证据",
    "E": "E 留在终末场景",
}

_STATUS_LABELS: Mapping[str, str] = {
    "adapted": "运行态已适配",
    "adapted_with_contract": "契约就绪可试评",
    "blocked": "存在阻断暂不启用",
    "terminal_only": "终末专属（运行态排除）",
}


@dataclass(frozen=True)
class _RuleAdaptationSpec:
    group: str
    status: str
    is_timeliness: bool
    timeliness_window_desc: str
    minimal_data_fields: tuple[str, ...]
    data_contract_requirements: tuple[str, ...] = ()
    blocker_reason: str = ""


_RULE_SPECS: Mapping[str, _RuleAdaptationSpec] = {
    # ==================== A 组（3 条）====================
    "LX0609-01-01-02": _RuleAdaptationSpec(
        group="A",
        status="adapted",
        is_timeliness=False,
        timeliness_window_desc="无硬性时限（存在有效入院记录与第一诊断即评价）",
        minimal_data_fields=(
            "admission_record.document_id",
            "admission_record.chief_complaint",
            "admission_record.document_status",
            "admission_record_diagnosis.diagnosis_name",
            "admission_record_diagnosis.diagnosis_main",
        ),
    ),
    "LX0609-01-02-02": _RuleAdaptationSpec(
        group="A",
        status="adapted",
        is_timeliness=False,
        timeliness_window_desc="无硬性时限（存在有效首次病程与初步诊断即评价）",
        minimal_data_fields=(
            "first_course_record.document_id",
            "first_course_record.differential_diagnosis",
            "first_course_record.first_diagnosis",
            "first_course_record_diagnosis.diagnosis_name",
        ),
    ),
    "LX0609-12-01-01": _RuleAdaptationSpec(
        group="A",
        status="adapted",
        is_timeliness=False,
        timeliness_window_desc="无硬性时限（存在有效入院记录与首次病程即评价）",
        minimal_data_fields=(
            "admission_record.document_id",
            "admission_record.history_of_present_illness",
            "first_course_record.document_id",
            "first_course_record.case_characteristic",
        ),
    ),
    # ==================== B 组（4 条）====================
    "LX0609-01-01-01": _RuleAdaptationSpec(
        group="B",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="入院后 24 小时内（按 running_as_of 精确秒级判定）",
        minimal_data_fields=(
            "inpat_registration.admission_datetime",
            "admission_record.document_id",
            "admission_record.record_time",
            "admission_record.submit_datetime",
            "admission_record.chief_complaint",
        ),
    ),
    "LX0609-01-02-01": _RuleAdaptationSpec(
        group="B",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="入院后 8 小时内（按 running_as_of 精确秒级判定）",
        minimal_data_fields=(
            "inpat_registration.admission_datetime",
            "first_course_record.document_id",
            "first_course_record.record_time",
            "first_course_record.submit_datetime",
            "first_course_record.case_characteristic",
        ),
    ),
    "LX0609-02-01-01": _RuleAdaptationSpec(
        group="B",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="入院后 48 小时内主治医师及以上首次查房（精确秒级）",
        minimal_data_fields=(
            "inpat_registration.admission_datetime",
            "senior_course_record.record_time",
            "senior_course_record.document_title",
            "senior_course_record.author_title",
            "daily_course_record.record_time",
        ),
    ),
    "LX0609-02-01-02": _RuleAdaptationSpec(
        group="B",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="入院后 72 小时内副高/主任医师首次查房（未到期统一 S06）",
        minimal_data_fields=(
            "inpat_registration.admission_datetime",
            "senior_course_record.record_time",
            "senior_course_record.document_title",
            "senior_course_record.author_title",
            "daily_course_record.record_time",
        ),
    ),
    # ==================== C 组（17 条）====================
    "LX0609-02-01-03": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="病情稳定（无有效病危/病重医嘱）每 3 天至少 1 次查房病程",
        minimal_data_fields=(
            "inpat_registration.admission_datetime",
            "inpat_nondrug_order.unstable_order",
            "daily_course_record.record_time",
            "daily_course_record.record_content",
            "senior_course_record.record_time",
        ),
    ),
    "LX0609-02-01-04": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="病重医嘱生效区间内每 2 天至少 1 次查房病程（按 horizon_datetime 截断）",
        minimal_data_fields=(
            "inpat_nondrug_order.severity_order",
            "daily_course_record.record_time",
            "daily_course_record.record_content",
            "senior_course_record.record_time",
        ),
    ),
    "LX0609-02-01-05": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="病危医嘱生效区间内每日查房病程，病情变化 24h 内记录",
        minimal_data_fields=(
            "inpat_nondrug_order.severity_order",
            "daily_course_record.record_time",
            "daily_course_record.record_content",
            "senior_course_record.record_time",
            "exam_item_report.report_time",
            "labtest_item_report.abnormal_indicator",
        ),
    ),
    "LX0609-12-01-02": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=False,
        timeliness_window_desc="无硬性时限（存在 2 份及以上独立有效病程记录即核查相似度）",
        minimal_data_fields=(
            "daily_course_record.document_id",
            "daily_course_record.record_time",
            "daily_course_record.record_content",
            "senior_course_record.document_id",
            "senior_course_record.record_content",
        ),
    ),
    "LX0609-03-01-01": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="已执行会诊医嘱需存在对应请会诊执行记录（按 horizon 判成熟）",
        minimal_data_fields=(
            "inpat_nondrug_order.order_id",
            "inpat_nondrug_order.order_status",
            "consultation_record.document_id",
            "consultation_record.record_time",
            "consultation_record.record_content",
        ),
    ),
    "LX0609-03-01-04": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="会诊具体诊疗建议落实或说明不采纳原因（按 horizon 排除未成熟窗）",
        minimal_data_fields=(
            "consultation_record.document_id",
            "consultation_record.record_content",
            "daily_course_record.record_content",
            "inpat_drug_order.generic_name",
            "inpat_nondrug_order.order_name",
        ),
    ),
    "LX0609-03-01-05": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=False,
        timeliness_window_desc="存在有效会诊意见及后续病程记录时逐项核查书面处置情况",
        minimal_data_fields=(
            "consultation_record.document_id",
            "consultation_record.record_content",
            "daily_course_record.record_content",
            "senior_course_record.record_content",
        ),
    ),
    "LX0609-04-01-01": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="有有效手术医嘱/已实施手术须有术前小结（未到手术时点不误报）",
        minimal_data_fields=(
            "inpat_nondrug_order.order_type",
            "inpat_nondrug_order.order_status",
            "surgery_record.surgery_begin_time",
            "presurg_summary.document_id",
            "presurg_summary.record_content",
        ),
    ),
    "LX0609-04-01-03": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=False,
        timeliness_window_desc="四级择期手术触发术前多学科讨论核查（急诊抢救例外）",
        minimal_data_fields=(
            "surgery_record.surgical_level",
            "surgery_record.surgery_name",
            "presurg_discussion.record_content",
            "presurg_summary.record_content",
            "consultation_record.record_content",
        ),
    ),
    "LX0609-04-01-04": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=False,
        timeliness_window_desc="已有术前小结文书即按术次核查内容完整性",
        minimal_data_fields=(
            "presurg_summary.document_id",
            "presurg_summary.record_content",
            "surgery_record.surgery_name",
        ),
    ),
    "LX0609-04-01-05": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=False,
        timeliness_window_desc="已有术前讨论记录即核查内容完整性",
        minimal_data_fields=(
            "presurg_discussion.document_id",
            "presurg_discussion.record_content",
            "presurg_discussion.discuss_staff",
        ),
    ),
    "LX0609-04-02-01": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="手术结束后 24 小时内完成手术记录（按 running_as_of 精确判定）",
        minimal_data_fields=(
            "surgery_record.surgery_end_time",
            "surgery_record.record_time",
            "surgery_record.submit_datetime",
            "anesthesia_record.surgery_end_datetime",
        ),
    ),
    "LX0609-04-04-03": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="非局麻已实施手术需有麻醉记录单（运行态按 horizon_datetime 保护刚结束手术归档窗）",
        minimal_data_fields=(
            "surgery_record.surgery_end_time",
            "surgery_record.anesthesia_method",
            "anesthesia_record.document_id",
            "anesthesia_record.record_content",
        ),
    ),
    "LX0609-04-05-01": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="术后第 1/2/3 天分段判定已届满天数病程及术前/术后 24h 术者查房",
        minimal_data_fields=(
            "surgery_record.surgery_begin_time",
            "surgery_record.surgery_end_time",
            "surgery_record.surgeon",
            "daily_course_record.record_time",
            "senior_course_record.record_time",
            "postsurg_firstcourse_record.record_time",
        ),
    ),
    "LX0609-04-05-02": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="手术结束后 72 小时内上级医师查房记录（按 running_as_of 精确判定）",
        minimal_data_fields=(
            "surgery_record.surgery_end_time",
            "senior_course_record.record_time",
            "senior_course_record.record_content",
            "daily_course_record.record_time",
        ),
    ),
    "LX0609-04-05-03": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="术后首次病程记录（运行态按 horizon_datetime 保护刚结束手术归档窗）",
        minimal_data_fields=(
            "surgery_record.surgery_end_time",
            "postsurg_firstcourse_record.document_id",
            "postsurg_firstcourse_record.record_time",
            "postsurg_firstcourse_record.record_content",
        ),
    ),
    "LX0609-10-04-01": _RuleAdaptationSpec(
        group="C",
        status="adapted",
        is_timeliness=True,
        timeliness_window_desc="住院超过 30 天须有阶段小结（有效交接班或转科记录可替代）",
        minimal_data_fields=(
            "inpat_registration.admission_datetime",
            "summary_record.record_time",
            "handoff_record.record_time",
            "handover_record.record_time",
            "transfer_in_record.record_time",
            "transfer_out_record.record_time",
        ),
    ),
    # ==================== D 组 - 可按契约试评（16 条）====================
    "LX0609-05-01-03": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="抗菌药物启用后 48-72 小时内效果评价（执行器已支持 horizon_datetime）",
        minimal_data_fields=(
            "inpat_drug_order.generic_name",
            "inpat_drug_order.planned_start_datetime",
            "inpat_drug_order.order_status",
            "daily_course_record.record_time",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需提供标准化抗菌药医嘱明细及起停/撤销时间（inpat_drug_order）",
            "需提供截至评价时刻完整的病程、上级查房及会诊来源覆盖证明",
        ),
    ),
    "LX0609-05-01-04": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="使用 2 种及以上重点抗菌药物前完善病原学送检（对比首次用药起点）",
        minimal_data_fields=(
            "inpat_drug_order.generic_name",
            "inpat_drug_order.planned_start_datetime",
            "labtest_master.sample_datetime",
            "labtest_item_report.item_name",
        ),
        data_contract_requirements=(
            "需提供重点抗菌药准确计划开始时间与病原学标本采样时间（sample_datetime）",
            "需提供 labtest_master / labtest_item_report 完整来源覆盖证明",
        ),
    ),
    "LX0609-05-01-06": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="特殊级抗菌药物启用前或启用后 24 小时内专家查房/会诊（已支持 horizon_datetime）",
        minimal_data_fields=(
            "inpat_drug_order.generic_name",
            "inpat_drug_order.planned_start_datetime",
            "senior_course_record.record_time",
            "consultation_record.record_time",
        ),
        data_contract_requirements=(
            "需提供特殊级抗菌药物医嘱分级/药品目录及准确启用时刻",
            "需提供 senior_course_record / consultation_record 截至评价时刻覆盖证明",
        ),
    ),
    "LX0609-05-02-01": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=False,
        timeliness_window_desc="已有化疗医嘱与对应化疗病程时逐药核验名称/剂量/途径/时间一致性",
        minimal_data_fields=(
            "diagnosis.diagnosis_name",
            "inpat_drug_order.generic_name",
            "inpat_drug_order.single_dose",
            "inpat_drug_order.drug_apply_method",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需提供院方确认化疗药品目录与有效化疗医嘱剂量/途径/时间字段",
            "需提供恶性肿瘤确诊诊断或病理报告以完成适用性门控",
        ),
    ),
    "LX0609-06-01-01": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="CT/MRI 医嘱与病程一致性（执行器已支持 evaluation_context.horizon）",
        minimal_data_fields=(
            "inpat_nondrug_order.exam_lab_order",
            "exam_master.exam_name",
            "exam_item_report.report_time",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需提供区分申请/实际检查/报告状态的 exam_master 与 exam_item_report 契约",
            "需提供 inpat_nondrug_order.exam_lab_order 派生源与病程覆盖证明",
        ),
    ),
    "LX0609-06-01-02": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="CT/MRI 检查前病程说明检查原因（入院 24h 内豁免依赖入院锚点）",
        minimal_data_fields=(
            "inpat_registration.admission_datetime",
            "inpat_nondrug_order.exam_lab_order",
            "exam_master.request_time",
            "daily_course_record.record_time",
        ),
        data_contract_requirements=(
            "需提供 CT/MRI 医嘱开立/执行时间及检查前全量病程覆盖证明",
        ),
    ),
    "LX0609-06-01-03": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=False,
        timeliness_window_desc="对已正式出具的 CT/MRI 报告单核查报告完整性",
        minimal_data_fields=(
            "exam_master.exam_id",
            "exam_item_report.report_status",
            "exam_item_report.exam_impression",
            "exam_item_report.exam_findings",
        ),
        data_contract_requirements=(
            "需提供 exam_master 与 exam_item_report 关联键及正式报告状态字段",
        ),
    ),
    "LX0609-06-01-04": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="CT/MRI 报告正式出具后 24 小时内病程记录（已支持 evaluation_context.horizon）",
        minimal_data_fields=(
            "exam_item_report.report_time",
            "exam_item_report.report_status",
            "daily_course_record.record_time",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需提供精确秒级正式报告出具时间（report_time）与报告发布状态",
            "需提供报告后 24 小时完整病程覆盖证明（不含未来报告）",
        ),
    ),
    "LX0609-06-01-05": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="CT/MRI 阳性报告出具后 24 小时内病程分析（已支持 evaluation_context.horizon）",
        minimal_data_fields=(
            "exam_item_report.report_time",
            "exam_item_report.exam_impression",
            "daily_course_record.record_time",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需提供正式报告结论/印象字段、准确报告时间及 24 小时病程覆盖证明",
        ),
    ),
    "LX0609-06-02-01": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=False,
        timeliness_window_desc="对在院期间已正式出具的病理报告核查报告单完整性",
        minimal_data_fields=(
            "pathology_exam_master.pathology_id",
            "pathology_exam_report.report_status",
            "pathology_exam_report.diagnosis",
            "pathology_exam_report.eye_findings",
            "pathology_exam_report.microscope_findings",
        ),
        data_contract_requirements=(
            "需提供病理主表与已正式签发报告表的在院可见时刻（seen <= cutoff）",
        ),
    ),
    "LX0609-06-02-02": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=False,
        timeliness_window_desc="已取材送检病理需在手术记录或病程记录中记载取材情况",
        minimal_data_fields=(
            "pathology_exam_master.specimen_name",
            "pathology_exam_master.specimen_invitro_time",
            "surgery_record.record_content",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需提供病理取材/送检主表（pathology_exam_master）及手术/病程覆盖证明",
        ),
    ),
    "LX0609-06-03-02": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="微生物培养报告单完整性（已支持 evaluation_context.horizon 区分未出报告）",
        minimal_data_fields=(
            "labtest_master.test_id",
            "labtest_master.labtest_result_status",
            "labtest_item_report.item_name",
            "inpat_nondrug_order.exam_lab_order",
        ),
        data_contract_requirements=(
            "需提供培养医嘱、标本主表与明细表的关联键及报告状态字段",
        ),
    ),
    "LX0609-06-03-03": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="细菌培养报告出具后 24 小时内病程记录（已支持 evaluation_context.horizon）",
        minimal_data_fields=(
            "labtest_master.report_datetime",
            "labtest_item_report.result",
            "daily_course_record.record_time",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需提供培养正式报告出具时刻与报告后 24 小时病程覆盖证明",
        ),
    ),
    "LX0609-06-03-04": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="细菌培养阳性菌报告出具后 24 小时内病程分析（已支持 evaluation_context.horizon）",
        minimal_data_fields=(
            "labtest_master.report_datetime",
            "labtest_item_report.result",
            "labtest_item_report.abnormal_indicator",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需提供培养阳性菌明细、药敏/报告时刻及 24 小时病程覆盖证明",
        ),
    ),
    "LX0609-06-03-05": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="住院超过 48 小时血常规检验结果（已支持 horizon_datetime 与门诊转抄核验）",
        minimal_data_fields=(
            "inpat_registration.admission_datetime",
            "labtest_item_report.routine_panel",
            "labtest_master.report_datetime",
            "admission_record.record_content",
        ),
        data_contract_requirements=(
            "需提供 labtest_item_report.routine_panel 覆盖证明及检验同步截止时刻",
        ),
    ),
    "LX0609-06-03-06": _RuleAdaptationSpec(
        group="D",
        status="adapted_with_contract",
        is_timeliness=True,
        timeliness_window_desc="住院超过 48 小时尿常规检验结果（已支持 horizon_datetime 与门诊转抄核验）",
        minimal_data_fields=(
            "inpat_registration.admission_datetime",
            "labtest_item_report.routine_panel",
            "labtest_master.report_datetime",
            "admission_record.record_content",
        ),
        data_contract_requirements=(
            "需提供 labtest_item_report.routine_panel 覆盖证明及检验同步截止时刻",
        ),
    ),
    # ==================== D 组 - 存在明确代码/数据阻断（9 条）====================
    "LX0609-06-02-03": _RuleAdaptationSpec(
        group="D",
        status="blocked",
        is_timeliness=True,
        timeliness_window_desc="病理结果回报后病程/手术记录记载（当前存在病理截止与在院可见性阻断）",
        minimal_data_fields=(
            "pathology_exam_report.report_datetime",
            "pathology_exam_report.diagnosis",
            "daily_course_record.record_time",
            "surgery_record.record_content",
        ),
        data_contract_requirements=(
            "需具备病理报告在院首次可见时刻与秒级回报后病程观察窗契约",
        ),
        blocker_reason=(
            "native_tumor_pathology_execution.py 仅按日期级/出院批次截止判断病理记录窗口，"
            "未支持精确秒级 horizon_datetime 与在院全量病理可见性证明，不能以出院批次推断在院缺失。"
        ),
    ),
    "LX0609-06-04-01": _RuleAdaptationSpec(
        group="D",
        status="blocked",
        is_timeliness=True,
        timeliness_window_desc="危急值报告后 6 小时内书写处置记录（需实时危急值事件流）",
        minimal_data_fields=(
            "crisis_value_record.disposition_time",
            "labtest_item_report.report_time",
            "labtest_item_report.abnormal_indicator",
        ),
        data_contract_requirements=(
            "需接入危急值正式发布/通知实时事件流与处置记录实时同步",
        ),
        blocker_reason=(
            "6 小时级危急值时限强依赖正式危急值通知事件流及分钟级处置同步，"
            "日批/准实时同步快照无法承担在院危急值超时判定。"
        ),
    ),
    "LX0609-06-04-02": _RuleAdaptationSpec(
        group="D",
        status="blocked",
        is_timeliness=True,
        timeliness_window_desc="检验检查危急值报告后须有危急值处置记录（缺 horizon 与实时流）",
        minimal_data_fields=(
            "crisis_value_record.document_id",
            "labtest_item_report.abnormal_indicator",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需接入危急值实时流及 evaluation_context.horizon 成熟窗门控",
        ),
        blocker_reason=(
            "规则源注册表未接入 evaluation_context.horizon，且缺少实时危急值事件流与处置覆盖证明，"
            "在院快照无法区分刚报危急值尚未处置与真实漏记。"
        ),
    ),
    "LX0609-09-01-01": _RuleAdaptationSpec(
        group="D",
        status="blocked",
        is_timeliness=True,
        timeliness_window_desc="抢救结束后 6 小时内完成抢救记录（缺 horizon 与结构化抢救结束时刻）",
        minimal_data_fields=(
            "inpat_nondrug_order.rescue_order",
            "rescue_record.record_time",
            "rescue_record.record_content",
        ),
        data_contract_requirements=(
            "需提供结构化抢救事件结束时刻、实时抢救医嘱执行流及 horizon 门控",
        ),
        blocker_reason=(
            "native_basic_timeliness.py 中 09-01-01 未接入 evaluation_context.horizon，"
            "且院端缺少独立结构化抢救结束时刻字段（仅依赖正文提取），运行态无法安全区分未满 6 小时与超时。"
        ),
    ),
    "LX0609-09-01-02": _RuleAdaptationSpec(
        group="D",
        status="blocked",
        is_timeliness=False,
        timeliness_window_desc="抢救记录内容完整性（缺独立抢救事件流与归档完结标记）",
        minimal_data_fields=(
            "inpat_nondrug_order.rescue_order",
            "rescue_record.document_id",
            "rescue_record.record_content",
        ),
        data_contract_requirements=(
            "需提供权威抢救事件触发流与抢救记录成稿/归档完结状态",
        ),
        blocker_reason=(
            "09-01-02 未接入 evaluation_context.horizon 且依赖与 09-01-01 相同的抢救触发源与成稿截止，"
            "运行态缺少抢救结束及文书封存边界，易在抢救进行或补记窗内误报内容不全。"
        ),
    ),
    "LX0609-10-01-01": _RuleAdaptationSpec(
        group="D",
        status="blocked",
        is_timeliness=True,
        timeliness_window_desc="经治医师变更前/后 24 小时内完成交接班记录（缺权威经治变更事件表）",
        minimal_data_fields=(
            "physician_change_event.change_datetime",
            "handoff_record.record_time",
            "handover_record.record_time",
        ),
        data_contract_requirements=(
            "需院端提供权威 physician_change_event 经治医师变更轨迹表",
        ),
        blocker_reason=(
            "院端尚未接入权威经治医师变更事件表（physician_change_event），"
            "严禁仅凭病程签名或医嘱开立人变化推断经治变更并在运行态报缺交接班记录。"
        ),
    ),
    "LX0609-10-02-01": _RuleAdaptationSpec(
        group="D",
        status="blocked",
        is_timeliness=True,
        timeliness_window_desc="转科 24 小时内完成转入、转出记录（需转科生效时刻与同事件去重）",
        minimal_data_fields=(
            "inpat_nondrug_order.order_type",
            "transfer_out_record.record_time",
            "transfer_in_record.record_time",
        ),
        data_contract_requirements=(
            "需提供权威转科实际生效时刻、转出/转入双向覆盖证明及与 10-02-02 同事件去重",
        ),
        blocker_reason=(
            "缺少独立转科生效时间表（仅凭转科医嘱难以区分未执行/延时转科），"
            "且与 10-02-02 在运行态的同次转科缺陷去重及分钟级 horizon 窗口尚未闭环。"
        ),
    ),
    "LX0609-10-02-02": _RuleAdaptationSpec(
        group="D",
        status="blocked",
        is_timeliness=True,
        timeliness_window_desc="有转科医嘱须有转入、转出记录（未接 horizon 且与 10-02-01 去重阻断）",
        minimal_data_fields=(
            "inpat_nondrug_order.order_type",
            "transfer_out_record.document_id",
            "transfer_in_record.document_id",
        ),
        data_contract_requirements=(
            "需接入 evaluation_context.horizon 与转科生效时刻，并与 10-02-01 同事件去重",
        ),
        blocker_reason=(
            "10-02-02 未接入 evaluation_context.horizon，运行态无法区分刚下转科医嘱/未满 24 小时"
            "与真实缺件，且与 10-02-01 存在同次转科重复扣分阻断。"
        ),
    ),
    "LX0609-10-03-01": _RuleAdaptationSpec(
        group="D",
        status="blocked",
        is_timeliness=True,
        timeliness_window_desc="有创操作医嘱须有对应有创操作记录（缺操作执行精确窗）",
        minimal_data_fields=(
            "inpat_nondrug_order.order_name",
            "inpat_nondrug_order.order_status",
            "daily_course_record.record_content",
        ),
        data_contract_requirements=(
            "需在 invasive_procedure_record.py 中消费 horizon_datetime 并提供操作实际执行时刻",
        ),
        blocker_reason=(
            "extended_document/invasive_procedure_record.py 当前未消费 evaluation_context.horizon / "
            "horizon_datetime，且缺少有创操作实际完成时刻，运行态无法区分已开立未实施与漏写操作记录。"
        ),
    ),
    # ==================== E 组（6 条 - 终末专属）====================
    "LX0609-08-01-01": _RuleAdaptationSpec(
        group="E",
        status="terminal_only",
        is_timeliness=True,
        timeliness_window_desc="出院后 24 小时内完成出院记录（终末专属，常规运行质控排除）",
        minimal_data_fields=("inpat_registration.discharge_datetime", "discharge_record.record_time"),
        blocker_reason="属于出院终末专属质控点，常规在院运行质控严禁纳入执行与评分分母。",
    ),
    "LX0609-08-01-02": _RuleAdaptationSpec(
        group="E",
        status="terminal_only",
        is_timeliness=False,
        timeliness_window_desc="出院带药核查（终末专属，常规运行质控排除）",
        minimal_data_fields=("discharge_record.discharge_medications", "inpat_prescription_item.generic_name"),
        blocker_reason="属于出院终末专属质控点，常规在院运行质控严禁纳入执行与评分分母。",
    ),
    "LX0609-08-01-04": _RuleAdaptationSpec(
        group="E",
        status="terminal_only",
        is_timeliness=False,
        timeliness_window_desc="恶性肿瘤出院后治疗计划（终末专属，常规运行质控排除）",
        minimal_data_fields=("discharge_record.discharge_order", "diagnosis.diagnosis_name"),
        blocker_reason="属于出院终末专属质控点，常规在院运行质控严禁纳入执行与评分分母。",
    ),
    "LX0609-08-01-05": _RuleAdaptationSpec(
        group="E",
        status="terminal_only",
        is_timeliness=False,
        timeliness_window_desc="出院记录诊疗经过完整性（终末专属，常规运行质控排除）",
        minimal_data_fields=("discharge_record.treatment_course",),
        blocker_reason="属于出院终末专属质控点，常规在院运行质控严禁纳入执行与评分分母。",
    ),
    "LX0609-08-02-01": _RuleAdaptationSpec(
        group="E",
        status="terminal_only",
        is_timeliness=True,
        timeliness_window_desc="出院前一天或当天病程记录（终末专属，常规运行质控排除）",
        minimal_data_fields=("inpat_registration.discharge_datetime", "daily_course_record.record_time"),
        blocker_reason="属于出院终末专属质控点，常规在院运行质控严禁纳入执行与评分分母。",
    ),
    "LX0609-08-02-02": _RuleAdaptationSpec(
        group="E",
        status="terminal_only",
        is_timeliness=True,
        timeliness_window_desc="出院前上级医师同意出院意见（终末专属，常规运行质控排除）",
        minimal_data_fields=("inpat_registration.discharge_datetime", "senior_course_record.record_content"),
        blocker_reason="属于出院终末专属质控点，常规在院运行质控严禁纳入执行与评分分母。",
    ),
}


@dataclass(frozen=True)
class RunningRuleAdaptationEntry:
    """单条正式规则在运行病历质控场景下的权威适配声明。"""

    rule_id: str
    group: str
    group_label: str
    source_document: str
    qc_point: str
    status: str
    status_label: str
    is_timeliness: bool
    timeliness_window_desc: str
    executor_key: str
    decision_authority: str
    uses_llm: bool
    required_source_keys: tuple[str, ...]
    minimal_data_fields: tuple[str, ...]
    data_contract_requirements: tuple[str, ...]
    blocker_reason: str
    rule_version: str
    prompt_version: str
    contract_version: str
    running_executable: bool
    in_running_score_denominator: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "group": self.group,
            "group_label": self.group_label,
            "source_document": self.source_document,
            "qc_point": self.qc_point,
            "title": f"{self.source_document}：{self.qc_point}",
            "status": self.status,
            "status_label": self.status_label,
            "is_timeliness": self.is_timeliness,
            "timeliness_window_desc": self.timeliness_window_desc,
            "executor_key": self.executor_key,
            "decision_authority": self.decision_authority,
            "uses_llm": self.uses_llm,
            "required_source_keys": list(self.required_source_keys),
            "minimal_data_fields": list(self.minimal_data_fields),
            "data_contract_requirements": list(self.data_contract_requirements),
            "blocker_reason": self.blocker_reason,
            "rule_version": self.rule_version,
            "prompt_version": self.prompt_version,
            "contract_version": self.contract_version,
            "running_executable": self.running_executable,
            "in_running_score_denominator": self.in_running_score_denominator,
        }


def _clean_rule_id(value: object) -> str:
    return str(value or "").strip().upper()


@lru_cache(maxsize=1)
def load_running_qc_rule_adaptations() -> tuple[RunningRuleAdaptationEntry, ...]:
    """加载并强校验 55 条正式启用规则的运行态适配清单。"""

    master_entries = load_luxian_0609_rule_master()
    default_active: dict[str, Luxian0609RuleMasterEntry] = {
        entry.rule_id: entry
        for entry in master_entries
        if entry.implementation_status == "active"
        and entry.phase_status == "phase_1_target"
        and entry.release_scope == "default"
    }
    expected_ids = set(RUNNING_ALL_FORMAL_55_RULE_IDS)
    if len(RUNNING_ALL_FORMAL_55_RULE_IDS) != 55 or len(expected_ids) != 55:
        raise ValueError("running QC matrix must declare exactly 55 unique formal rules")
    if expected_ids != set(default_active):
        raise ValueError("running QC 55-rule matrix drifted from LX0609 rule master")
    if set(_RULE_SPECS) != expected_ids:
        raise ValueError("running QC rule specs drifted from 55-rule set")

    contracts_by_id: dict[str, Luxian0609RuleContract] = {
        contract.rule_id: contract for contract in load_luxian_0609_rule_contracts()
    }

    entries: list[RunningRuleAdaptationEntry] = []
    for rule_id in RUNNING_ALL_FORMAL_55_RULE_IDS:
        master = default_active[rule_id]
        contract = contracts_by_id[rule_id]
        spec = _RULE_SPECS[rule_id]
        running_executable = spec.status in {"adapted", "adapted_with_contract"}
        entries.append(
            RunningRuleAdaptationEntry(
                rule_id=rule_id,
                group=spec.group,
                group_label=_GROUP_LABELS[spec.group],
                source_document=master.source_document,
                qc_point=master.qc_point,
                status=spec.status,
                status_label=_STATUS_LABELS[spec.status],
                is_timeliness=spec.is_timeliness,
                timeliness_window_desc=spec.timeliness_window_desc,
                executor_key=contract.executor_key,
                decision_authority=contract.decision_authority,
                uses_llm=contract.decision_authority != "program_only",
                required_source_keys=tuple(sorted(allowed_source_keys(rule_id))),
                minimal_data_fields=spec.minimal_data_fields,
                data_contract_requirements=spec.data_contract_requirements,
                blocker_reason=spec.blocker_reason,
                rule_version=contract.rule_version,
                prompt_version=contract.prompt_version,
                contract_version=contract.contract_version,
                running_executable=running_executable,
                in_running_score_denominator=running_executable,
            )
        )
    return tuple(entries)


@lru_cache(maxsize=1)
def _adaptations_by_rule_id() -> Mapping[str, RunningRuleAdaptationEntry]:
    return {entry.rule_id: entry for entry in load_running_qc_rule_adaptations()}


def get_running_qc_rule_adaptation(rule_id: str) -> RunningRuleAdaptationEntry | None:
    return _adaptations_by_rule_id().get(_clean_rule_id(rule_id))


def partition_running_rule_ids(
    rule_ids: Iterable[str] | None,
    *,
    include_contract_rules: bool = True,
    include_blocked: bool = False,
) -> dict[str, tuple[str, ...]]:
    """把输入规则集合按运行态准入边界拆分，确保 E 组与暂停规则永不混入。"""

    adaptations = _adaptations_by_rule_id()
    master_by_id = {entry.rule_id: entry for entry in load_luxian_0609_rule_master()}
    terminal_set = frozenset(RUNNING_TERMINAL_ONLY_RULE_IDS)
    blocked_set = frozenset(RUNNING_BLOCKED_RULE_IDS)
    contract_set = frozenset(RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS)

    if rule_ids is None:
        raw_ids: tuple[str, ...] = (
            RUNNING_EXECUTABLE_RULE_IDS
            if include_contract_rules
            else RUNNING_PHASE1_ADAPTED_RULE_IDS
        )
    else:
        raw_ids = tuple(
            dict.fromkeys(_clean_rule_id(item) for item in rule_ids if _clean_rule_id(item))
        )

    executable: list[str] = []
    excluded_terminal_only: list[str] = []
    excluded_paused: list[str] = []
    excluded_blocked: list[str] = []
    excluded_contract: list[str] = []
    unknown: list[str] = []

    for rule_id in raw_ids:
        if rule_id in terminal_set:
            excluded_terminal_only.append(rule_id)
            continue
        adaptation = adaptations.get(rule_id)
        if adaptation is None:
            master = master_by_id.get(rule_id)
            if master is not None:
                # 暂停规则或 acceptance_only 非默认规则，一律排除在常规运行质控外
                excluded_paused.append(rule_id)
            else:
                unknown.append(rule_id)
            continue
        if rule_id in blocked_set:
            if include_blocked:
                executable.append(rule_id)
            else:
                excluded_blocked.append(rule_id)
            continue
        if rule_id in contract_set and not include_contract_rules:
            excluded_contract.append(rule_id)
            continue
        executable.append(rule_id)

    return {
        "executable": tuple(executable),
        "excluded_terminal_only": tuple(excluded_terminal_only),
        "excluded_paused": tuple(excluded_paused),
        "excluded_blocked": tuple(excluded_blocked),
        "excluded_contract": tuple(excluded_contract),
        "unknown": tuple(unknown),
    }


def filter_running_executable_rule_ids(
    rule_ids: Iterable[str] | None = None,
    *,
    include_contract_rules: bool = True,
    include_blocked: bool = False,
) -> tuple[str, ...]:
    """过滤出运行质控可执行规则列表，严格剔除 E 组 6 条终末规则、全部暂停规则与阻断规则。"""

    return partition_running_rule_ids(
        rule_ids,
        include_contract_rules=include_contract_rules,
        include_blocked=include_blocked,
    )["executable"]


def build_running_rules_matrix() -> dict[str, Any]:
    """构建供 `/api/v1/qc/running/rules-matrix` 消费的完整 55 条规则运行适配矩阵。"""

    adaptations = load_running_qc_rule_adaptations()
    master_entries = load_luxian_0609_rule_master()
    paused_master_count = sum(
        1 for entry in master_entries if entry.phase_status != "phase_1_target"
    )
    acceptance_only_count = sum(
        1 for entry in master_entries if entry.release_scope == "acceptance_only"
    )
    group_counts = {
        group: sum(1 for item in adaptations if item.group == group)
        for group in ("A", "B", "C", "D", "E")
    }
    status_counts = {
        status: sum(1 for item in adaptations if item.status == status)
        for status in ("adapted", "adapted_with_contract", "blocked", "terminal_only")
    }
    return {
        "matrix_version": RUNNING_QC_RULES_MATRIX_VERSION,
        "rule_master_version": LUXIAN_0609_RULE_MASTER_VERSION,
        "rule_definition_version": LUXIAN_0609_RULE_DEFINITION_VERSION,
        "catalog_summary": {
            "formal_active_rules": len(adaptations),
            "paused_rules_in_master": paused_master_count,
            "acceptance_only_rules_in_master": acceptance_only_count,
            "master_total_rules": len(master_entries),
            "running_phase1_adapted_count": len(RUNNING_PHASE1_ADAPTED_RULE_IDS),
            "running_adapted_with_contract_count": len(
                RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS
            ),
            "running_blocked_count": len(RUNNING_BLOCKED_RULE_IDS),
            "running_terminal_only_count": len(RUNNING_TERMINAL_ONLY_RULE_IDS),
            "running_executable_total": len(RUNNING_EXECUTABLE_RULE_IDS),
        },
        "group_counts": group_counts,
        "status_counts": status_counts,
        "groups": [
            {
                "group": group,
                "label": _GROUP_LABELS[group],
                "count": group_counts[group],
            }
            for group in ("A", "B", "C", "D", "E")
        ],
        "terminal_only_rule_ids": list(RUNNING_TERMINAL_ONLY_RULE_IDS),
        "phase1_adapted_rule_ids": list(RUNNING_PHASE1_ADAPTED_RULE_IDS),
        "adapted_with_contract_rule_ids": list(RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS),
        "blocked_rule_ids": list(RUNNING_BLOCKED_RULE_IDS),
        "executable_rule_ids": list(RUNNING_EXECUTABLE_RULE_IDS),
        "rules": [entry.to_dict() for entry in adaptations],
    }


__all__ = [
    "RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS",
    "RUNNING_ALL_FORMAL_55_RULE_IDS",
    "RUNNING_BLOCKED_RULE_IDS",
    "RUNNING_EXECUTABLE_RULE_IDS",
    "RUNNING_GROUP_A_RULE_IDS",
    "RUNNING_GROUP_B_RULE_IDS",
    "RUNNING_GROUP_C_RULE_IDS",
    "RUNNING_GROUP_D_RULE_IDS",
    "RUNNING_GROUP_E_RULE_IDS",
    "RUNNING_PHASE1_ADAPTED_RULE_IDS",
    "RUNNING_QC_RULES_MATRIX_VERSION",
    "RUNNING_TERMINAL_ONLY_RULE_IDS",
    "RunningRuleAdaptationEntry",
    "build_running_rules_matrix",
    "filter_running_executable_rule_ids",
    "get_running_qc_rule_adaptation",
    "load_running_qc_rule_adaptations",
    "partition_running_rule_ids",
]
