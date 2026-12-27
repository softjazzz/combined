"""LX0609 肿瘤病理族原生执行：受控来源门控后逐规则裁剪判定。"""

from __future__ import annotations

from .evidence_material import timeline_documents as _documents
from .model_io import (
    model_usage as _usage,
    parse_is_compliant as _parse_is_compliant,
    render_rule_prompt as _prompt,
    response_text as _response_text,
)
from ..material_review import (
    course_candidates_sufficient,
    material_review_active,
    pathology_sampling_candidates_read,
    sample_course_candidates_read,
    sample_without_pathology_trigger,
    single_document_content_defect_evaluable,
)
from .pathology_trigger_absence import (
    collect_pathology_affirmative_refs,
    resolve_sample_without_pathology_trigger,
)
from .medication_course import medication_course_rows
from .oncology_plan_facts import VERSION as ONCOLOGY_PLAN_VERSION
from .oncology_plan_facts import plan_sentences, plan_state, read_plan
from ..qc_execution_errors import safe_model_output_reason
from .positive_evidence_admission import document_validity_issue, document_content_integrity_issue

from .llm_prompt_privacy import (
    LUXIAN_0609_REDACTION_PLACEHOLDER,
    classify_luxian_0609_llm_call_failure,
    describe_luxian_0609_llm_parse_failure,
    is_luxian_0609_privacy_block,
    locate_luxian_0609_redacted_quote,
    luxian_0609_llm_call_failure_reason,
    redact_luxian_0609_patient_privacy,
)
from .structured_output import (
    structured_output_kwargs,
    supports_strict_json_schema,
    unwrap_complete_json_fence,
)
from ..llm_token_budget import (
    BudgetError,
    budget_guarded_executor,
    budget_rule_scope,
    client_probe,
    is_budget_error,
)

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import logging
import re
import sys
from time import perf_counter
from typing import Any, Mapping, Protocol, Sequence
import unicodedata

from .evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot
from .applicability_receipt import AFFIRMATIVE_SCOPE_STATES
from .basic_timeliness_facts import parse_authoritative_date, parse_authoritative_datetime
from .decision_model import (
    _MAX_FACT_REFS,
    DecisionDimensions,
    ALLOWED_REASON_CODES_BY_FINAL_STATE,
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from .native_execution import build_luxian_0609_native_result
from .malignancy_fact import (
    MalignancyFactResolver,
    MalignancySource,
    build_stage_malignancy_sources,
    resolve_malignancy_visit_stage,
)
from .chemotherapy_administration_facts import CourseDocument, extract_chemotherapy_administrations
from .pathology_documentation_extraction import (
    PathologyDocument,
    PathologyEvent,
    extract_pathology_documentation_facts,
)
from .source_evidence_reader import (
    authoritative_document_time_value,
    SourceEvidenceUnavailable,
    read_luxian_0609_native_source_rows,
)
from .pathology_report_completeness import (
    PATHOLOGY_COMPLETENESS_SOURCES,
    PATHOLOGY_REPORT_COMPLETENESS_RULE_ID,
    evaluate_pathology_report_completeness,
    pathology_report_blocked,
    verify_pathology_reports_substance,
)
from .evaluation_horizon import read_frozen_evaluation_horizon, after_frozen_horizon
from .extended_document.rule_076 import death_time_from_body



logger = logging.getLogger(__name__)

TUMOR_PATHOLOGY_RULE_IDS = (
    "LX0609-06-02-03",
    "LX0609-06-02-02",
    "LX0609-05-02-01",
    "LX0609-08-01-04",
)
EXECUTABLE_TUMOR_PATHOLOGY_RULE_IDS = (
    *TUMOR_PATHOLOGY_RULE_IDS,
    PATHOLOGY_REPORT_COMPLETENESS_RULE_ID,
)
EXECUTOR_KEY = "tumor_pathology"
_TYPED_DECISION_RULE_IDS = frozenset(EXECUTABLE_TUMOR_PATHOLOGY_RULE_IDS)
_TYPED_RULE_SOURCE_KEYS = {
    PATHOLOGY_REPORT_COMPLETENESS_RULE_ID: PATHOLOGY_COMPLETENESS_SOURCES,
    "LX0609-06-02-03": (
        "evaluation_context.horizon",
        "pathology_exam_master",
        "pathology_exam_report",
        "surgery_record",
        "daily_course_record",
        "senior_course_record",
    ),
    "LX0609-06-02-02": (
        "pathology_exam_master",
        "pathology_exam_report",
        "surgery_record",
        "daily_course_record",
        "senior_course_record",
    ),
    "LX0609-05-02-01": (
        "admission_record_diagnosis",
        "diagnosis",
        "discharge_record_diagnosis",
        "pathology_exam_report",
        "inpat_registration.discharge_horizon",
        "discharge_record",
        "inpat_drug_order",
        "daily_course_record",
        "senior_course_record",
    ),
    "LX0609-08-01-04": (
        "diagnosis",
        "discharge_record_diagnosis",
        "pathology_exam_report",
        "inpat_registration.discharge_horizon",
        "discharge_record",
        "death_record",
    ),
}
_TYPED_EVALUATOR_VERSION = "tumor-pathology-ruledecision-shadow-v2"

_PATHOLOGY_SOURCES = ("pathology_exam_master", "pathology_exam_report")
_PATHOLOGY_TARGET_SOURCES = ("surgery_record", "daily_course_record")
_PATHOLOGY_RESULT_TARGET_SOURCES = (*_PATHOLOGY_TARGET_SOURCES, "senior_course_record")
# U1 确认口径：06-02-02 病理取材正式纳入含实际取材经过的 senior_course_record（仍严禁用 pathology_exam_report 替代）。
_LX019_PATHOLOGY_TARGET_SOURCES = (*_PATHOLOGY_TARGET_SOURCES, "senior_course_record")
_CHEMO_TARGET_SOURCES = ("inpat_drug_order", "daily_course_record")
_DISCHARGE_TARGET_SOURCES = ("diagnosis", "discharge_record")
_MAX_ROWS_PER_SOURCE = 8
_MAX_ROW_CHARS = 1400
_MAX_CONTEXT_CHARS = 18000
# 027「明示可疑」判别器的取文口径（A 案，见
# `docs/plans/2026-09-12-0910-issue-backlog.md` §15.3）：出院记录的**叙事列**。
# 实测（`s027_probe_discharge_columns.py`，只读）：本样本库 `record_content` 30/30 为空，
# 正文实际落在 `treatment_course`（30/30）与 `discharge_order`（30/30）；只扫
# `record_content` 会得到假的「无证据」（M1 调查报告 §4.1）。
#
# 这里只取执行器**实际已加载**的列：`source_evidence_reader._NATIVE_SOURCE_FIELDS
# ["discharge_record"]` 的当前白名单（见下方 `_DISCHARGE_LOADED_COLUMNS`）。
# 该表在 `cdm.discharge_record` 上确实存在、但**不在加载白名单**内的列
# （`admission_condition`/`positive_assist_exam`/`discharge_condition`/
# `condition_transform`）不在此列表：本样本库它们 0/30 非空或未加载，引用它们
# 只会造成「扫描了但读不到」的假安全感。若后续需要扩大取文范围，必须同时改
# `source_evidence_reader` 的加载白名单（该文件不在任务 S 的白名单内）。
_DISCHARGE_LOADED_COLUMNS = (
    "document_title",
    "discharge_order",
    "discharge_medications",
    "treatment_course",
    "record_content",
)
# 口径来源：`docs/plans/2026-09-12-0910-qc-closure-prioritization.md` §八 D3 与
# `docs/plans/2026-09-12-0910-issue-backlog.md` §15.3 主协调裁定 A 案。
# 「考虑:Ca 伴瘤周转移可能」「考虑:转移可能」属**明示未决可疑**，不等于「确无恶性证据」，
# 故不得据此判 `not_applicable`（D3「确无 ≠ 未找到」，M1 报告 §4.3/5.2）。
_EXPLICIT_MALIGNANCY_SUSPICION_PATTERNS = (
    re.compile(r"考虑.{0,6}(?:Ca|癌|恶性|转移)"),
    re.compile(r"转移可能"),
    re.compile(r"恶性可能"),
    re.compile(r"Ca[?？]"),
)
_MALIGNANT_CODE_PATTERN = re.compile(r"^C[0-9]{2}(?:[.A-Z0-9-]*)$")
_PRESENT_FACT_STATES = frozenset({"present", "performed", "available", "positive"})
_PATHOLOGY_SAMPLING_ACTION_PATTERNS = (
    re.compile(
        r"(?:切除|取出|切取|留取|获取|取材|抽吸|灌洗|冲洗|刷检|活检).{0,48}"
        r"(?:标本|组织|病灶|肿物|阑尾|胆囊|灌洗液|冲洗液|胸水|腹水|积液|脱落细胞)?.{0,24}"
        r"(?:送病理(?:检查)?|送病检|送脱落细胞(?:学)?(?:检查)?|送细胞学(?:检查)?|送检)"
    ),
    re.compile(
        r"(?:标本|组织|病灶|肿物|阑尾|胆囊|灌洗液|冲洗液|胸水|腹水|积液|脱落细胞).{0,48}"
        r"(?:已送|送病理(?:检查)?|送病检|送脱落细胞(?:学)?(?:检查)?|送细胞学(?:检查)?|送检)"
    ),
    re.compile(
        r"(?:术中|手术中).{0,24}(?:取材|切取|留取)"
        r"(?:了|完成|并|后|，|,|送病理|送病检|送检|$)"
    ),
    re.compile(r"(?:已|已经)(?:送病理(?:检查)?|送病检|送脱落细胞(?:学)?(?:检查)?|送细胞学(?:检查)?|送检)"),
)
_PATHOLOGY_SAMPLING_NEGATIVE_PATTERN = re.compile(
    r"(?:"
    r"(?:不|未|无|未见|尚未|未予|未行|未记录|缺少|遗漏|拒绝|取消|放弃|暂缓).{0,18}"
    r"(?:取材|标本|送病理|送病检|送检)"
    r"|(?:拟|计划|建议|待|考虑|准备|预计|应|需|请|嘱).{0,18}"
    r"(?:取材|标本|送病理|送病检|送检)"
    r"|(?:取材|标本|送病理|送病检|送检).{0,18}"
    r"(?:不|未|无|未见|尚未|缺失|未记录|不详|拒绝|取消|放弃|暂缓|单|申请|医嘱|登记|流程|手续|计划)"
    r")"
)
_PATHOLOGY_SAMPLING_EMPTY_TEMPLATE_PATTERN = re.compile(
    r"(?:术中取材|标本送检情况|送检情况)\s*[:：]\s*$"
)
_PATHOLOGY_DIRECT_SEND_PATTERN = re.compile(
    r"(?:送病理(?:检查)?|送病检|送脱落细胞(?:学)?(?:检查)?|送细胞学(?:检查)?|送检)"
)
_PATHOLOGY_SAMPLING_SUBJECT_PATTERN = re.compile(
    r"(?:标本|组织|病灶|肿物|阑尾|胆囊|灌洗液|冲洗液|胸水|腹水|积液|脱落细胞|取材|切除|取出|灌洗|活检)"
)
_SURGICAL_RESECTION_PATHOLOGY_PATTERN = re.compile(
    r"(?:切除(?:术)?标本|根治(?:术)?标本|术后切除标本|切除组织|切除物|"
    r"带系膜阑尾|阑尾一段|急性(?:化脓性|坏疽性|单纯性|穿孔性)?阑尾炎|"
    r"术中(?:快速)?冰冻|冰冻切片|淋巴结清扫|"
    r"(?:肺叶|肺段|楔形|全肺|胃|结肠|直肠|肠|肝|胆囊|阑尾|甲状腺|乳腺|子宫|卵巢|肾|膀胱|前列腺|脾|胰|食管)(?:部分|次全|全|根治性?)?切除)"
)
_SURGERY_NAME_ABSENT_PATTERN = re.compile(
    r"^(?:无|未行手术|未手术|无手术|-|—|/|NA|N/A|none)$", re.IGNORECASE
)
_SURGERY_CANCELLED_STATUSES = frozenset({"取消", "撤销", "作废"})
_ENDOSCOPY_ONLY_PROCEDURE_PATTERN = re.compile(
    r"(?:胃镜|肠镜|结肠镜|支气管镜|纤支镜|内镜|喉镜|膀胱镜|阴道镜)(?:检查|活检|灌洗|刷检)?"
)
_EXPLICIT_SURGICAL_OPERATION_PATTERN = re.compile(
    r"(?:切除术|根治术|修补术|成形术|重建术|清扫术|腹腔镜|胸腔镜|开腹|开胸|手术)"
)
_SURGICAL_COURSE_TITLE_PATTERN = re.compile(
    r"(?:术后(?:首次|第?\d+[天日])?|术前术者查看|手术记录)"
)
_SURGICAL_COURSE_EVENT_PATTERN = re.compile(
    r"(?:(?:腹腔镜|胸腔镜|腔镜|开腹|开胸|全麻|硬膜外|腰麻)下?.{0,18}(?:切除术|根治术|修补术|手术)"
    r"|行.{1,16}(?:切除术|根治术)"
    r"|术后(?:第\d+[天日]|当天|当日|恢复|生命体征|切口|引流))"
)
_SURGICAL_COURSE_HISTORY_OR_NEGATION_PATTERN = re.compile(
    r"(?:既往|年前|月前|余年前|余月前|外院|未行|拒绝|取消|暂缓|拟于|拟行|计划行)"
)
_PATHOLOGY_SAMPLING_ADMIN_PATTERN = re.compile(
    r"(?:送检单|申请|医嘱|登记|流程|手续|计划|打印)"
)
_PATHOLOGY_FINAL_RESULT_PATTERN = re.compile(r"病理(?:诊断|结果)")
_PATHOLOGY_PENDING_RESULT_PATTERN = re.compile(
    r"(?:待补|待出|待定|待完善|待诊断|待报告|待回报|待复核|未出|审核中|尚未|另报|后续正式报告|暂缺|未完成|初步)"
)
_PATHOLOGY_REPORT_DATETIME_PATTERN = re.compile(
    r"^\d{4}-\d{1,2}-\d{1,2}[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?$"
)
_PATHOLOGY_RESULT_REFERENCE_PATTERN = re.compile(r"病理(?:报告|结果|诊断)")
_PATHOLOGY_RESULT_MISSING_PATTERN = re.compile(
    r"(?:未记录.{0,12}病理(?:报告|结果|诊断)|病理(?:报告|结果|诊断).{0,12}未记录)"
)
_PATHOLOGY_SAMPLING_MISSING_PATTERN = re.compile(
    r"(?:未记录.{0,12}(?:病理)?(?:取材|送检)|(?:病理)?(?:取材|送检).{0,12}未记录)"
)
# ATC 皮肤抗感染分类中的“化疗药物”不表示肿瘤化疗；非肿瘤类别
# 不能仅凭包含该词触发。独立化疗分类及明确抗肿瘤分类仍保留。
_CHEMOTHERAPY_CLASS_PATTERN = re.compile(r"抗肿瘤|(?:^|[\s/、,，;；>])化疗(?:药物|药)?(?:$|[\s/、,，;；>])")
_CHEMO_ORDER_VOID_STATUSES = frozenset({"取消", "撤销", "作废"})
_CHEMO_ORDER_PENDING_STATUSES = frozenset({"拟执行"})
_CHEMOTHERAPY_RELATIVE_DATE_PATTERN = re.compile(r"(?:今日|当日)")
_CHEMOTHERAPY_EXPLICIT_DATE_PATTERN = re.compile(
    r"(?P<year>\d{4})[-年/](?P<month>\d{1,2})[-月/](?P<day>\d{1,2})日?"
)
_CLINICAL_CLAUSE_SEPARATOR = re.compile(r"[\r\n。；;！？!?]+")
_DISCHARGE_PLAN_FUTURE_PATTERN = re.compile(r"(?:后续|出院后|继续|定期|计划|建议|门诊)")
_DISCHARGE_PLAN_TREATMENT_PATTERN = re.compile(
    r"(?:肿瘤治疗|化疗|放疗|靶向|免疫治疗|内分泌治疗|抗肿瘤|治疗计划)"
)
# 业务基线 027：后续肿瘤治疗或随访计划任一项即可。随访只认明确的随访/定期复查安排；
# 单项化验复查（如“门诊复查血常规”）和“如有不适随诊”类附条件叮嘱不算随访计划。
_DISCHARGE_PLAN_FOLLOW_UP_PATTERN = re.compile(r"(?:随访|定期复查|定期复诊)")
_DISCHARGE_PLAN_CONDITIONAL_PATTERN = re.compile(r"(?:不适|如有|若有|如出现|若出现|必要时)")
_DISCHARGE_PLAN_NEGATIVE_TREATMENT_PATTERN = re.compile(
    r"(?:暂不|不予|无需|未予|取消|停止|拒绝|不建议|不考虑|不行|不实施).{0,8}"
    r"(?:肿瘤治疗|化疗|放疗|靶向|免疫治疗|内分泌治疗|抗肿瘤)"
)
_DISCHARGE_PLAN_PENDING_TREATMENT_PATTERN = re.compile(
    r"(?:待病理|待病检|待结果|待明确)"
    r"|(?:必要时|酌情|视情况|视病情).{0,8}"
    r"(?:肿瘤治疗|化疗|放疗|靶向|免疫治疗|内分泌治疗|抗肿瘤)"
)
_DISCHARGE_PLAN_EXPLICITLY_MISSING_PATTERN = re.compile(
    r"(?:出院医嘱[:：]\s*)?(?:出院|离院)后(?:暂无|暂不|无|未(?:安排|制定|记录))"
    r"(?:后续)?(?:抗肿瘤治疗|肿瘤治疗)(?:计划|安排)?"
    r"(?:[及和或与、]|[，,]\s*(?:也)?(?:暂无|无|未(?:安排|制定|记录)))"
    r"(?:肿瘤)?随访(?:计划|安排)?"
)
_DEATH_RECORD_AFFIRMATIVE_PATTERN = re.compile(
    r"(?:^|[。；;，,\n])\s*(?:患者(?:已|确认)?死亡|经抢救无效(?:后|[，,])?死亡|(?:宣告|宣布)死亡)"
    r"(?=$|[。；;，,\n])"
)
_DISCHARGE_ALIVE_CONDITION_PATTERN = re.compile(
    r"(?:(?:存活|好转|治愈|未愈)(?:出院)?|转院|(?:非)?医嘱离院)[。.]?"
)

_MALIGNANT_FACT_TYPES = frozenset(
    {
        "current_visit_malignant_neoplasm_diagnosis",
        "current_visit_malignant_tumor",
    }
)
_CHEMO_FACT_TYPES = frozenset(
    {
        "current_visit_chemotherapy_order",
        "current_visit_chemotherapy_treatment",
    }
)

_CONTROLLED_MESSAGES = {
    "compliant": ("肿瘤病理相关记录满足该项要求。", ""),
    "non_compliant": (
        "肿瘤病理相关记录未满足该项要求。",
        "请按该质控点补充或修正相关记录。",
    ),
    "not_applicable": ("当前就诊未发现该项适用的肿瘤病理事实。", ""),
    "data_gap": (
        "当前肿瘤病理资料不足，暂不能形成可靠结论。",
        "请补齐相关资料后重新质控。",
    ),
    "technical_error": (
        "本项自动质控执行异常，未形成临床结论。",
        "请联系系统管理员核查模型执行能力后重新质控。",
    ),
}


class TumorPathologyLLMClient(Protocol):
    async def generate(
        self,
        prompt: str,
        *,
        max_completion_tokens: int | None = None,
        allow_length_retry: bool = True,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class SourceMaterial:
    state: str
    rows: tuple[Mapping[str, Any], ...] = ()
    permits_absence: bool = True


@dataclass(frozen=True)
class NativeTumorPathologyExecutionResult:
    results: tuple[dict[str, Any], ...]
    planned_rule_ids: tuple[str, ...]
    decisions: tuple[RuleDecision, ...] = ()
    customer_display_facts: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0


@dataclass(frozen=True)
class _TumorRuleOutcome:
    rule_id: str
    status: str
    reason_code: str
    executor_type: str
    fact_refs: tuple[str, ...] = ()
    positive_document_refs: tuple[str, ...] = ()
    affirmative_applicability: bool = False


def _typed_decision_from_outcome(
    *,
    outcome: _TumorRuleOutcome,
    snapshot: Luxian0609EvidenceSnapshot,
) -> RuleDecision:
    # 文书选择是执行器的职责。禁止以规则允许的所有来源 Observation 代替
    # 实际参与判定的文书，否则 Binding 会把适用性内部资料误投影给客户。
    refs = tuple(dict.fromkeys(outcome.fact_refs))
    if not refs and outcome.status == "not_applicable":
        # 完整空来源没有可投影文书；保留来源级审计事实以证明“无触发”不是
        # 执行器遗漏，同时公共投影不会把它伪造为客户文书证据。
        refs = tuple(
            observation.snapshot_ref.removeprefix("sha256:")
            for observation in snapshot.observations
            if observation.source_key in _TYPED_RULE_SOURCE_KEYS[outcome.rule_id]
        )

    if outcome.status == "compliant":
        dimensions = (*DecisionDimensions.SATISFIED, "requirement_satisfied")
    elif outcome.status == "non_compliant":
        dimensions = (*DecisionDimensions.DEFECT, "requirement_violated")
    elif outcome.status == "not_applicable":
        not_applicable_reason = (
            "eligibility_not_met"
            if outcome.rule_id == "LX0609-08-01-04" and outcome.reason_code == "eligibility_not_met"
            else "trigger_absent_complete"
        )
        dimensions = (*DecisionDimensions.NOT_APPLICABLE, not_applicable_reason)
    elif outcome.status == "data_gap":
        # 字段名中带 unavailable 不等于来源未接入。013 已读取到具体病理报告，
        # 只是同一报告缺最终诊断或有效报告时间，必须保留为字段缺口。
        source_gap = (
            outcome.reason_code
            != "pathology_final_result_or_report_time_unavailable"
            and "unavailable" in outcome.reason_code
        )
        dimensions = (
            ApplicabilityState.UNKNOWN if source_gap else ApplicabilityState.APPLICABLE,
            EvidenceState.DATA_GAP,
            QcDirection.UNKNOWN,
            "target_report_missing"
            if outcome.rule_id == PATHOLOGY_REPORT_COMPLETENESS_RULE_ID
            and outcome.reason_code == "target_report_missing"
            else "evaluation_window_not_mature"
            if outcome.rule_id == PATHOLOGY_REPORT_COMPLETENESS_RULE_ID
            and outcome.reason_code == "evaluation_window_not_mature"
            else "association_failed"
            if outcome.rule_id in {"LX0609-06-02-02", "LX0609-06-02-03"}
            and outcome.reason_code == "pathology_event_association_unresolved"
            else "evaluation_window_not_mature"
            if outcome.reason_code in {"pathology_report_outside_evaluation_window", "pathology_report_horizon_date_boundary"}
            else "source_readiness_unproven"
            if outcome.reason_code == "pathology_recording_deadline_unconfirmed"
            else outcome.reason_code if outcome.reason_code in {
                "authoritative_time_missing", "authoritative_time_conflict", "candidate_scope_incomplete",
                "association_failed", "source_truncated", "source_readiness_unproven", "source_empty",
                "semantic_extraction_unresolved", "applicability_source_gap", "evaluation_window_not_mature",
            }
            else "source_unavailable" if source_gap else "required_field_missing",
        )
    elif outcome.status == "evaluation_unknown":
        conflict_reason = (
            outcome.reason_code
            if outcome.reason_code in ALLOWED_REASON_CODES_BY_FINAL_STATE["evaluation_unknown"]
            else "applicability_conflict"
        )
        dimensions = (*DecisionDimensions.CONFLICT, conflict_reason)
    elif outcome.status == "technical_error":
        technical_reason = (
            outcome.reason_code
            if outcome.reason_code in ALLOWED_REASON_CODES_BY_FINAL_STATE["technical_error"] else
            "source_query_error"
            if outcome.reason_code
            in {"source_query_error", "malignancy_source_query_error"}
            else "model_invalid_output"
            if outcome.reason_code in {"tumor_llm_invalid_output", "malignancy_llm_invalid"}
            else "model_transport_error"
            if outcome.reason_code in {"tumor_llm_failure", "malignancy_llm_transport_error"}
            else "privacy_guard_blocked"
            if outcome.reason_code == "privacy_guard_blocked"
            else "executor_exception"
        )
        dimensions = (*DecisionDimensions.ERROR, technical_reason)
    else:
        raise ValueError("unsupported typed tumor final state")

    applicability, evidence_state, qc_direction, reason_code = dimensions
    return RuleDecision(
        rule_id=outcome.rule_id,
        snapshot_hash=snapshot.snapshot_hash,
        applicability=applicability,
        evidence_state=evidence_state,
        qc_direction=qc_direction,
        reason_code=reason_code,
        fact_refs=refs,
        positive_document_refs=outcome.positive_document_refs,
        affirmative_applicability=outcome.affirmative_applicability,
        evaluator_version=(
            ONCOLOGY_PLAN_VERSION
            if outcome.rule_id == "LX0609-08-01-04" and material_review_active()
            else _TYPED_EVALUATOR_VERSION
        ),
        confidence=None,
    )


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _discharge_narrative_text(material: SourceMaterial) -> str:
    """拼接已加载的 discharge_record 叙事列文本（不含坐标与患者身份列）。"""

    parts: list[str] = []
    for row in material.rows:
        if not isinstance(row, Mapping):
            continue
        for key in _DISCHARGE_LOADED_COLUMNS:
            if key in row:
                value = row.get(key)
                if value:
                    parts.append(str(value))
    return "\n".join(parts)


_NARRATIVE_MALIGNANCY_CONFLICT_SCHEMA = "lx0609_08_01_04_narrative_conflict_v1"
# 复用本模块既有安全上下文字符预算（_MAX_CONTEXT_CHARS = 18000）；
# 仅在完整脱敏正文可安全放入预算内时执行单次完整核验，超预算时 fail-closed 返回
# data_gap(source_truncated)，严禁静默截断正文后输出 not_applicable。
_NARRATIVE_MALIGNANCY_CONFLICT_SAFE_BUDGET_CHARS = _MAX_CONTEXT_CHARS
_NARRATIVE_MALIGNANCY_CONFLICT_MAX_TOKENS = 256


@dataclass(frozen=True)
class _NarrativeMalignancyConflictOutcome:
    state: str  # "no_conflict" | "conflict" | "uncertain" | "ungrounded" | "truncated" | "technical_error"
    reason_code: str
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    full_narrative_verified: bool = False


def _normalize_conflict_quote(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("－", "-")


def _conflict_quote_grounded(
    quote: Any,
    raw_text: str,
    *,
    sent_text: str | None = None,
) -> bool:
    """核验模型引文既逐字出自本次实际发送给模型的正文，又可唯一回映到当前病例原文。"""
    if not isinstance(quote, str):
        return False
    norm_quote = _normalize_conflict_quote(quote)
    if len(norm_quote) < 2:
        return False
    effective_sent = raw_text if sent_text is None else sent_text
    if norm_quote not in _normalize_conflict_quote(effective_sent):
        return False
    if norm_quote in _normalize_conflict_quote(raw_text):
        return True
    if LUXIAN_0609_REDACTION_PLACEHOLDER.search(quote):
        return locate_luxian_0609_redacted_quote(quote, raw_text) is not None
    return False


def _build_narrative_malignancy_conflict_prompt(
    diag_items: Sequence[str],
    redacted_narrative: str,
) -> str:
    return (
        "你是医院病历质控语义核对助手。当前病例结构化诊断被判为非恶性肿瘤，请仅依据下方《出院记录》正文，"
        "核查正文与非恶性结构化诊断是否存在医学语义冲突。\n"
        "请严格选择唯一 state：\n"
        "1. no_conflict：正文明确反映本次住院为非恶性疾病（含明确良性病变/良性肿瘤、感染、结石、骨折等，"
        "或仅有家族肿瘤史/与本次无关的既往肿瘤史），且不存在任何本次恶性肿瘤诊断、恶性肿瘤治疗安排、"
        "肿瘤性质待定、占位/肿物待排或恶性可疑线索。\n"
        "2. conflict_malignant_or_suspicious：正文记载本次住院存在明确恶性肿瘤诊断、恶性肿瘤后续放化疗/靶向/免疫计划、"
        "病理提示恶性，或存在肿瘤性质待定、疑似恶性、占位/肿物待排、尚未排除恶性等线索，与结构化非恶性诊断存在冲突。\n"
        "3. uncertain：正文诊断/病情信息残缺、表述矛盾模糊或无法可靠确认是否无恶性冲突。\n"
        "无论返回 no_conflict 还是 conflict_malignant_or_suspicious，evidence_quote 必须是从下方正文原样连续截取的支撑原文片段。\n\n"
        f"结构化诊断列表：{json.dumps(list(diag_items), ensure_ascii=False)}\n"
        f"出院记录正文：\n{redacted_narrative}\n\n"
        f'仅返回严格 JSON：{{"schema_version":"{_NARRATIVE_MALIGNANCY_CONFLICT_SCHEMA}",'
        '"state":"no_conflict|conflict_malignant_or_suspicious|uncertain","evidence_quote":"原文连续片段或空"}'
    )


def _validate_narrative_conflict_payload(
    *,
    payload: Any,
    raw_narrative: str,
    redacted_narrative: str,
    sent_narrative: str,
    full_narrative_sent: bool,
    llm_call_count: int = 1,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    api_time: float = 0.0,
) -> _NarrativeMalignancyConflictOutcome:
    if (
        not isinstance(payload, Mapping)
        or payload.get("schema_version") != _NARRATIVE_MALIGNANCY_CONFLICT_SCHEMA
    ):
        return _NarrativeMalignancyConflictOutcome(
            "technical_error",
            "malignancy_llm_invalid",
            llm_call_count,
            prompt_tokens,
            completion_tokens,
            total_tokens,
            api_time,
            full_narrative_verified=False,
        )
    state = payload.get("state")
    quote = payload.get("evidence_quote")
    if state not in {"no_conflict", "conflict_malignant_or_suspicious", "uncertain"}:
        return _NarrativeMalignancyConflictOutcome(
            "technical_error",
            "malignancy_llm_invalid",
            llm_call_count,
            prompt_tokens,
            completion_tokens,
            total_tokens,
            api_time,
            full_narrative_verified=False,
        )
    if state == "conflict_malignant_or_suspicious":
        return _NarrativeMalignancyConflictOutcome(
            "conflict",
            "association_failed",
            llm_call_count,
            prompt_tokens,
            completion_tokens,
            total_tokens,
            api_time,
            full_narrative_verified=False,
        )
    if state == "uncertain":
        return _NarrativeMalignancyConflictOutcome(
            "uncertain",
            "malignancy_semantics_uncertain",
            llm_call_count,
            prompt_tokens,
            completion_tokens,
            total_tokens,
            api_time,
            full_narrative_verified=False,
        )
    if not full_narrative_sent or not sent_narrative or sent_narrative != redacted_narrative:
        return _NarrativeMalignancyConflictOutcome(
            "truncated",
            "source_truncated",
            llm_call_count,
            prompt_tokens,
            completion_tokens,
            total_tokens,
            api_time,
            full_narrative_verified=False,
        )
    if not _conflict_quote_grounded(quote, raw_narrative, sent_text=sent_narrative):
        return _NarrativeMalignancyConflictOutcome(
            "ungrounded",
            "semantic_extraction_unresolved",
            llm_call_count,
            prompt_tokens,
            completion_tokens,
            total_tokens,
            api_time,
            full_narrative_verified=False,
        )
    return _NarrativeMalignancyConflictOutcome(
        "no_conflict",
        "malignant_diagnosis_absent",
        llm_call_count,
        prompt_tokens,
        completion_tokens,
        total_tokens,
        api_time,
        full_narrative_verified=True,
    )


async def _verify_discharge_narrative_malignancy_conflict(
    *,
    discharge_material: SourceMaterial,
    reviewed_sources: Sequence[MalignancySource],
    llm_client: Any,
) -> _NarrativeMalignancyConflictOutcome:
    """结构化诊断判为非恶性时，调用项目现有 LLM 完整核验出院记录正文是否存在恶性/待定冲突。

    仅使用模型进行医学语义判断与原文引文定位，不堆积医学正则或关键词；
    严禁静默截断正文：仅当完整脱敏正文可安全放入上下文预算时发送单次请求，
    超预算、模型异常、输出非法、语义不确定、原文引文无效或存在冲突时一律 fail-closed，绝不放行不适用。
    """
    raw_narrative = _discharge_narrative_text(discharge_material).strip()
    if not raw_narrative or llm_client is None or not callable(getattr(llm_client, "generate", None)):
        return _NarrativeMalignancyConflictOutcome(
            "no_conflict", "malignant_diagnosis_absent", full_narrative_verified=True
        )

    diag_items: list[str] = []
    for src in reviewed_sources:
        for row in src.rows:
            name = _clean(row.get("diagnosis_name") or row.get("diagnosis") or row.get("pathology_diagnosis"))
            code = _clean(row.get("diagnosis_code") or row.get("icd_code"))
            item = " ".join(part for part in (name, code) if part)
            if item and item not in diag_items:
                diag_items.append(item)

    redacted_narrative = redact_luxian_0609_patient_privacy(raw_narrative)
    if not redacted_narrative.strip():
        return _NarrativeMalignancyConflictOutcome(
            "uncertain", "required_field_missing", full_narrative_verified=False
        )
    prompt = _build_narrative_malignancy_conflict_prompt(diag_items, redacted_narrative)
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": _NARRATIVE_MALIGNANCY_CONFLICT_SCHEMA,
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["schema_version", "state", "evidence_quote"],
                "properties": {
                    "schema_version": {"type": "string", "enum": [_NARRATIVE_MALIGNANCY_CONFLICT_SCHEMA]},
                    "state": {
                        "type": "string",
                        "enum": ["no_conflict", "conflict_malignant_or_suspicious", "uncertain"],
                    },
                    "evidence_quote": {"type": "string", "maxLength": 300},
                },
            },
        },
    }
    options = structured_output_kwargs(llm_client)
    if supports_strict_json_schema(llm_client):
        options["response_format"] = response_format

    try:
        probe_verdict = client_probe(
            llm_client,
            prompt,
            max_completion_tokens=_NARRATIVE_MALIGNANCY_CONFLICT_MAX_TOKENS,
            **options,
        )
    except Exception as error:  # noqa: BLE001
        if is_luxian_0609_privacy_block(error):
            return _NarrativeMalignancyConflictOutcome(
                "technical_error",
                "privacy_guard_blocked",
                0,
                0,
                0,
                0,
                0.0,
                full_narrative_verified=False,
            )
        raise
    if probe_verdict is not None and probe_verdict.status != "ACCEPT":
        if probe_verdict.status == "OVER_BUDGET":
            return _NarrativeMalignancyConflictOutcome(
                "truncated", "source_truncated", full_narrative_verified=False
            )
        return _NarrativeMalignancyConflictOutcome(
            "technical_error", BudgetError(probe_verdict).code, full_narrative_verified=False
        )
    if len(prompt) > _NARRATIVE_MALIGNANCY_CONFLICT_SAFE_BUDGET_CHARS:
        return _NarrativeMalignancyConflictOutcome(
            "truncated", "source_truncated", full_narrative_verified=False
        )

    sent_narrative = redacted_narrative
    full_narrative_sent = bool(sent_narrative) and (sent_narrative == redacted_narrative) and (sent_narrative in prompt)
    started = perf_counter()
    budget_errors: list[Any] = []
    call_error: Exception | None = None
    response: Any = None
    with budget_rule_scope(budget_errors.append):
        try:
            response = await llm_client.generate(
                prompt,
                max_completion_tokens=_NARRATIVE_MALIGNANCY_CONFLICT_MAX_TOKENS,
                allow_length_retry=False,
                **options,
            )
        except Exception as error:  # noqa: BLE001
            if is_budget_error(error):
                raise
            if is_luxian_0609_privacy_block(error):
                return _NarrativeMalignancyConflictOutcome(
                    "technical_error",
                    "privacy_guard_blocked",
                    0,
                    0,
                    0,
                    0,
                    0.0,
                    full_narrative_verified=False,
                )
            call_error = error

    elapsed = perf_counter() - started
    if budget_errors:
        err = budget_errors[0]
        call_count = 1 if getattr(err, "request_started", False) else 0
        reason = str(getattr(err, "code", "") or "llm_context_budget_exhausted")
        return _NarrativeMalignancyConflictOutcome(
            "technical_error", reason, call_count, 0, 0, 0, elapsed, full_narrative_verified=False
        )
    if call_error is not None:
        reason = classify_luxian_0609_llm_call_failure(call_error)
        return _NarrativeMalignancyConflictOutcome(
            "technical_error", reason, 1, 0, 0, 0, elapsed, full_narrative_verified=False
        )

    pt, ct, tt, api_t = _usage(response)
    if api_t <= 0:
        api_t = elapsed
    raw_content = _response_text(response).strip()
    if not raw_content:
        return _NarrativeMalignancyConflictOutcome(
            "technical_error", "malignancy_llm_invalid", 1, pt, ct, tt, api_t, full_narrative_verified=False
        )
    try:
        payload = json.loads(unwrap_complete_json_fence(raw_content))
    except (TypeError, ValueError):
        return _NarrativeMalignancyConflictOutcome(
            "technical_error", "malignancy_llm_invalid", 1, pt, ct, tt, api_t, full_narrative_verified=False
        )
    return _validate_narrative_conflict_payload(
        payload=payload,
        raw_narrative=raw_narrative,
        redacted_narrative=redacted_narrative,
        sent_narrative=sent_narrative,
        full_narrative_sent=full_narrative_sent,
        llm_call_count=1,
        prompt_tokens=pt,
        completion_tokens=ct,
        total_tokens=tt,
        api_time=api_t,
    )


def _has_explicit_malignancy_suspicion(
    *,
    discharge_material: SourceMaterial,
    uncertain_rows: Sequence[tuple[str, Mapping[str, Any]]],
) -> bool:
    """判定输入是否**明示未决恶性可疑**（A 案判别器，纯确定性正则，不调用模型）。

    口径来源：`docs/plans/2026-09-12-0910-qc-closure-prioritization.md` §八 D3「不触发，
    判 not_applicable + trigger_absent_complete」只适用于「**确无**明确恶性证据」；
    `docs/plans/2026-09-12-0910-issue-backlog.md` §15.3 主协调裁定取 A 案：出院记录
    叙事列或不确定诊断名出现「考虑…Ca/癌/恶性/转移」「转移可能」「恶性可能」「Ca?」
    即属**明示未决可疑**（≠ 确无），维持 `data_gap`，不得对客户宣告「本项不适用」。

    输入只取执行器**已加载**的材料：同一 Evidence Session 的 `discharge_record` 行
    （不新增查询、不调用模型）与恶性分类回执中的不确定诊断行。
    """

    texts = [_discharge_narrative_text(discharge_material)]
    texts.extend(
        str(row.get("diagnosis_name") or row.get("diagnosis") or "")
        for _source_key, row in uncertain_rows
        if isinstance(row, Mapping)
    )
    haystack = "\n".join(text for text in texts if text)
    if not haystack:
        return False
    return any(
        pattern.search(haystack)
        for pattern in _EXPLICIT_MALIGNANCY_SUSPICION_PATTERNS
    )


def _timeline_facts(evidence_payload: Mapping[str, Any] | None) -> Sequence[Any]:
    if not isinstance(evidence_payload, Mapping):
        return ()
    facts = evidence_payload.get("timeline_facts")
    return tuple(facts) if isinstance(facts, list) else ()


def _bundle_rows(
    documents: Mapping[str, Any] | None, source_key: str
) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(documents, Mapping):
        return ()
    raw_rows = documents.get(source_key)
    if not isinstance(raw_rows, list):
        return ()
    return tuple(
        row for row in raw_rows[:_MAX_ROWS_PER_SOURCE] if isinstance(row, Mapping)
    )


def _load_source(
    *,
    documents: Mapping[str, Any] | None,
    source_key: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    source_schema: str | None,
    evidence_snapshot: Luxian0609EvidenceSnapshot | None = None,
    evidence_materials: Luxian0609EvidenceMaterialStore | None = None,
) -> SourceMaterial:
    bundle_rows = _bundle_rows(documents, source_key)
    if bundle_rows:
        return SourceMaterial("present", bundle_rows)
    if evidence_snapshot is not None:
        observation = next(
            (
                item
                for item in evidence_snapshot.observations
                if item.source_key == source_key
            ),
            None,
        )
        if observation is not None:
            if (
                evidence_materials is None
                or evidence_materials.snapshot_hash != evidence_snapshot.snapshot_hash
            ):
                return SourceMaterial("error")
            if observation.query_state.value in {"unavailable", "error"}:
                return SourceMaterial(observation.query_state.value)
            try:
                rows = evidence_materials.rows(source_key)
            except EvidenceMaterialTruncated:
                return SourceMaterial("truncated")
            except EvidenceMaterialUnavailable:
                return SourceMaterial("error")
            material = tuple(
                row
                for row in rows[:_MAX_ROWS_PER_SOURCE]
                if isinstance(row, Mapping)
            )
            return SourceMaterial("present" if material else "empty", material)
    if not all((institute_id, patient_id, visit_id)):
        return SourceMaterial("unavailable")
    try:
        rows = read_luxian_0609_native_source_rows(
            source_key=source_key,
            institute_id=institute_id,
            patient_id=patient_id,
            visit_id=visit_id,
            source_schema=source_schema,
        )
    except SourceEvidenceUnavailable:
        return SourceMaterial("unavailable")
    except Exception:
        return SourceMaterial("error")
    material = tuple(
        row for row in rows[:_MAX_ROWS_PER_SOURCE] if isinstance(row, Mapping)
    )
    return SourceMaterial("present" if material else "empty", material)


def _load_typed_source(
    *,
    source_key: str,
    evidence_snapshot: Luxian0609EvidenceSnapshot,
    evidence_materials: Luxian0609EvidenceMaterialStore,
) -> SourceMaterial:
    """typed 019 只读同一快照材料，不允许 payload 或族内查询回退。"""

    if evidence_materials.snapshot_hash != evidence_snapshot.snapshot_hash:
        return SourceMaterial("error")
    observation = next(
        (
            item
            for item in evidence_snapshot.observations
            if item.source_key == source_key
        ),
        None,
    )
    if observation is None:
        return SourceMaterial("error")
    if observation.query_state.value in {"unavailable", "error"}:
        return SourceMaterial(observation.query_state.value)
    try:
        rows = evidence_materials.rows(source_key)
    except EvidenceMaterialTruncated:
        return SourceMaterial("truncated")
    except EvidenceMaterialUnavailable:
        return SourceMaterial("error")
    # typed 判定必须消费本次 Evidence Session 的完整 bounded 材料；只在构造
    # 模型上下文时限行，不能让第9行以后的强触发事实被静默丢弃。
    material = tuple(row for row in rows if isinstance(row, Mapping))
    return SourceMaterial("present" if material else "empty", material, evidence_materials.permits_absence(source_key))


def _row_text(row: Mapping[str, Any]) -> str:
    approved_keys = (
        "document_title",
        "content",
        "record_content",
        "assembled_text",
        "diagnosis",
        "eye_findings",
        "microscope_findings",
        "specimen_name",
        "surgery_name",
        "diagnosis_code",
        "drug_code",
        "generic_name",
        "brand_name",
        "drug_type",
        "single_dose",
        "single_dose_unit",
        "drug_apply_method",
        "drug_frequency",
        "prescribed_datetime",
        "order_status",
        "discharge_order",
        "treatment_course",
    )
    return _clean(
        " ".join(_clean(row.get(key)) for key in approved_keys if _clean(row.get(key)))
    )


def _source_text(source_key: str, material: SourceMaterial) -> list[str]:
    return [
        f"[{source_key}-{index}] {text[:_MAX_ROW_CHARS]}"
        for index, row in enumerate(
            material.rows[:_MAX_ROWS_PER_SOURCE], start=1
        )
        if (text := _row_text(row))
    ]


def _has_fact(
    facts: Sequence[Any], fact_types: frozenset[str], source_keys: frozenset[str]
) -> bool:
    for raw_fact in facts:
        if not isinstance(raw_fact, Mapping):
            continue
        if raw_fact.get("current_visit_bound") is not True:
            continue
        fact_type = _clean(raw_fact.get("fact_type")).lower()
        state = _clean(raw_fact.get("state")).lower()
        source_key = _clean(raw_fact.get("source_key")).lower()
        if (
            fact_type in fact_types
            and state in _PRESENT_FACT_STATES
            and source_key in source_keys
        ):
            return True
    return False


def _has_malignant_code(material: SourceMaterial) -> bool:
    return any(
        _MALIGNANT_CODE_PATTERN.fullmatch(
            _clean(row.get("diagnosis_code") or row.get("content")).upper()
        )
        for row in material.rows
    )


def _has_any_diagnosis_code(material: SourceMaterial) -> bool:
    return any(_clean(row.get("diagnosis_code")) for row in material.rows)


def _malignancy_sources(
    source_for_rule: Any, *, visit_stage: str
) -> tuple[MalignancySource, ...]:
    admission = source_for_rule("admission_record_diagnosis")
    diagnosis = source_for_rule("diagnosis")
    discharge_diagnosis = source_for_rule("discharge_record_diagnosis")
    pathology = source_for_rule("pathology_exam_report")
    return build_stage_malignancy_sources(
        visit_stage=visit_stage,
        admission_state=admission.state,
        admission_rows=admission.rows,
        diagnosis_state=diagnosis.state,
        diagnosis_rows=diagnosis.rows,
        discharge_diagnosis_state=discharge_diagnosis.state,
        discharge_diagnosis_rows=discharge_diagnosis.rows,
        pathology_state=pathology.state,
        pathology_rows=pathology.rows,
    )


def _typed_chemotherapy_orders(material: SourceMaterial) -> tuple[Mapping[str, Any], ...]:
    """#11 B：委托院方正式化疗药品目录/方案分类器筛选适用医嘱，不靠宽泛“抗肿瘤”或药名关键词扩围。"""
    from .chemotherapy_administration_facts import classify_chemotherapy_order_eligibility

    return classify_chemotherapy_order_eligibility(material.rows).eligible_orders


def _discharge_stage(
    horizon: SourceMaterial, discharge_record: SourceMaterial
) -> str:
    return resolve_malignancy_visit_stage(
        horizon_state=horizon.state,
        horizon_rows=horizon.rows,
        discharge_record_state=discharge_record.state,
    )


def _confirmed_death_rows(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[tuple[Mapping[str, Any], ...], bool]:
    confirmed: list[Mapping[str, Any]] = []
    dates: set[date] = set()
    moments: set[datetime] = set()
    for row in rows:
        values = (row.get("death_datetime"), row.get("death_time"))
        row_dates = {day for value in values if (day := parse_authoritative_date(value)) is not None}
        row_moments = {
            moment for value in values if (moment := parse_authoritative_datetime(value)) is not None
        }
        body_moment = parse_authoritative_datetime(death_time_from_body(row))
        if body_moment is not None:
            row_moments.add(body_moment)
        moments.update(row_moments)
        dates.update(row_dates)
        dates.update(moment.date() for moment in row_moments)
        body = str(row.get("record_content") or "")
        if row_dates or row_moments or _DEATH_RECORD_AFFIRMATIVE_PATTERN.search(body):
            confirmed.append(row)
    return tuple(confirmed), len(dates) > 1 or len(moments) > 1


def _complete_pathology_result_row(
    material: SourceMaterial,
) -> Mapping[str, Any] | None:
    """返回实际构成病理最终结果触发的报告行。"""

    for row in material.rows:
        if (
            _pathology_report_time_state(row) == "valid"
            and _pathology_final_diagnosis_state(row) == "confirmed"
        ):
            return row
    return None


_PATHOLOGY_FORMAL_FINAL_REVIEW_STATUSES = frozenset(
    {
        "审核",
        "已审核",
        "终审",
        "已终审",
        "已发布",
        "正式",
        "正式报告",
        "已签发",
        "final",
        "finalized",
        "approved",
        "released",
    }
)
_PATHOLOGY_NON_FINAL_REVIEW_MARKER = re.compile(
    r"预审|初审|草稿|暂存|待审核|待审|审核中|未审核|初步|未完成|待报告|待发布|撤回|撤销|作废|取消|"
    r"preliminary|draft|pending|reviewing|cancelled|canceled|void",
    re.I,
)
_CHEMOTHERAPY_BACKFILL_OR_CROSSDAY_RE = re.compile(
    r"补记|补录|追记|事后补写|修订|修改记录|昨日|前日|日前|次日|跨日|前天|昨天"
)
_DISCHARGE_DIAGNOSIS_SECTION_RE = re.compile(
    r"(?:出院诊断|主要诊断)\s*[：:]\s*([^\r\n]{2,400})"
)
_DISCHARGE_DIAG_SUSPICION_RE = re.compile(
    r"待排|待查|待定|性质待定|待明确|考虑|可能|疑似|疑诊|拟诊|未除外|不除外|[?？]"
)


def _review_datetime_confirmed_final(row: Mapping[str, Any]) -> bool:
    """H07-3：仅当同表 review_datetime 确属正式终审发布（排除预审/草稿/初步结果/作废）时允许替代缺失的 report_datetime。"""
    review_time = _clean(row.get("review_datetime"))
    if not review_time or not _PATHOLOGY_REPORT_DATETIME_PATTERN.fullmatch(review_time):
        return False
    if pathology_report_blocked(row):
        return False
    statuses = [
        _clean(row.get(field))
        for field in ("report_status", "document_status", "status")
        if _clean(row.get(field))
    ]
    if any(_PATHOLOGY_NON_FINAL_REVIEW_MARKER.search(s) for s in statuses):
        return False
    if not any(s.lower() in _PATHOLOGY_FORMAL_FINAL_REVIEW_STATUSES for s in statuses):
        return False
    return _pathology_final_diagnosis_state(row) == "confirmed"


def _effective_pathology_report_time_value(row: Mapping[str, Any]) -> str:
    """返回正式病理报告时间文本：优先 report_datetime 等正式报告字段，缺失时受控回退至已确认为正式终审发布的 review_datetime。"""
    primary = _clean(
        row.get("report_datetime")
        or row.get("report_time")
        or row.get("record_time")
        or row.get("display_time")
        or row.get("authored_at")
    )
    if primary:
        return primary
    if _review_datetime_confirmed_final(row):
        return _clean(row.get("review_datetime"))
    return ""


def _pathology_report_time_state(row: Mapping[str, Any]) -> str:
    report_time = _effective_pathology_report_time_value(row)
    if not report_time or not _PATHOLOGY_REPORT_DATETIME_PATTERN.fullmatch(report_time):
        return "missing"
    try:
        datetime.fromisoformat(report_time.replace("Z", "+00:00"))
    except ValueError:
        return "missing"
    return "valid"


def _pathology_diagnosis_core_terms(row: Mapping[str, Any]) -> tuple[str, ...]:
    diagnosis = _clean(row.get("diagnosis"))
    if not diagnosis:
        return ()
    return tuple(
        term
        for item in re.split(r"[，,；;。：:（）()\r\n]+", diagnosis)
        if len((term := _clean(item))) >= 3
        and not _PATHOLOGY_PENDING_RESULT_PATTERN.search(term)
    )


_PATHOLOGY_HISTORY_OR_DEFERRAL_CLAUSE_PATTERN = re.compile(
    r"(?:既往|外院|曾(?:诊断|行|于)|原有|此前|病史|详见(?:病理)?报告|见(?:病理)?报告单|详见病理单)"
)


def _find_course_citing_pathology_id_and_conclusion(
    *,
    report_row: Mapping[str, Any],
    targets: Mapping[str, SourceMaterial],
) -> tuple[str, Mapping[str, Any], datetime | None] | None:
    """H07-3：识别病程明确引用对应病理编号与具体病理结论的“已记录事实”证据。

    严格要求：
    1. 病理报告本身具备有效病理编号（pathology_id / pathology_exam_id，长度>=3）与具体最终病理诊断；
    2. 合法有效、未截断的病程/手术记录正文在同一临床句段内同时包含精确边界的病理编号与具体病理结论核心词
       （严禁编号前缀误匹配如 PX123 命中 PX1239，严禁跨句借用既往/外院诊断或“详见报告单”覆盖模型未记录结论）；
    3. 绝不把病理报告存在等同于病程已记录；返回 (source_key, row, course_moment) 供上层严格区分“已记录”与“按时记录”。
    """
    if _pathology_final_diagnosis_state(report_row) != "confirmed":
        return None
    ids = tuple(
        val
        for field in ("pathology_id", "pathology_exam_id")
        if len((val := _clean(report_row.get(field)))) >= 3 and re.search(r"\d", val)
    )
    core_terms = _pathology_diagnosis_core_terms(report_row)
    if not ids or not core_terms:
        return None
    id_patterns = tuple(
        re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(pid)}(?![A-Za-z0-9])")
        for pid in ids
    )
    for source_key, material in targets.items():
        for row in material.rows:
            body = _clean(" ".join(dict.fromkeys(
                part for part in (_row_text(row), _clean(row.get("surgery_process"))) if part
            )))
            if (
                not body
                or document_validity_issue(row)
                or document_content_integrity_issue(row, texts=(body,))
                or _PATHOLOGY_RESULT_MISSING_PATTERN.search(body)
            ):
                continue
            clauses = tuple(
                clause.strip()
                for clause in _CLINICAL_CLAUSE_SEPARATOR.split(body)
                if clause and clause.strip()
            )
            matched_clause = False
            for clause in clauses:
                if _PATHOLOGY_HISTORY_OR_DEFERRAL_CLAUSE_PATTERN.search(clause):
                    continue
                if _PATHOLOGY_PENDING_RESULT_PATTERN.search(clause):
                    continue
                if any(pat.search(clause) for pat in id_patterns) and any(
                    term in clause for term in core_terms
                ):
                    matched_clause = True
                    break
            if not matched_clause:
                continue
            moment = _pathology_link_time(authoritative_document_time_value(row))
            return source_key, row, moment
    return None


def _extract_discharge_record_fallback_diagnosis_rows(
    discharge_record: SourceMaterial,
) -> tuple[Mapping[str, Any], ...]:
    """H06（08-01-04）：结构化诊断表缺失/为空时，从完整有效出院记录提取明确出院诊断行供 malignancy_fact 解析。

    严格排除空壳/截断/作废文书；仅抽取显式出院诊断栏目，绝不将疑诊/待排语句误作确诊恶性。
    """
    if discharge_record.state != "present" or not discharge_record.rows:
        return ()
    extracted: list[dict[str, Any]] = []
    for row in discharge_record.rows:
        if not isinstance(row, Mapping):
            continue
        if document_validity_issue(row) or document_content_integrity_issue(
            row, texts=(_row_text(row),), uses_full_body=True
        ):
            return ()
        direct = _clean(row.get("discharge_diagnosis"))
        sections: list[str] = [direct] if direct else []
        for field in ("record_content", "treatment_course"):
            text = str(row.get(field) or "")
            for match in _DISCHARGE_DIAGNOSIS_SECTION_RE.finditer(text):
                sec = _clean(match.group(1))
                if sec and sec not in sections:
                    sections.append(sec)
        for sec in sections:
            # 截断到后续栏目（如“诊疗经过：”“出院医嘱：”）
            sec = re.split(r"(?:诊疗经过|入院情况|出院情况|出院医嘱|住院经过)\s*[：:]", sec)[0]
            for item in re.split(r"[；;。\r\n]+|\d+[、.．]\s*", sec):
                cleaned = _clean(item).strip("，,、 ")
                if len(cleaned) >= 2:
                    extracted.append(
                        {
                            "diagnosis_type": "出院诊断",
                            "diagnosis_name": cleaned[:240],
                            "diagnosis_code": "",
                        }
                    )
    return tuple(extracted)


def _pathology_final_diagnosis_state(row: Mapping[str, Any]) -> str:
    if pathology_report_blocked(row):
        return "pending"
    diagnosis = _clean(row.get("diagnosis"))
    body = _clean(row.get("record_content") or row.get("content"))
    result_text = diagnosis or body
    if result_text and _PATHOLOGY_PENDING_RESULT_PATTERN.search(result_text):
        return "pending"
    if diagnosis or (body and _PATHOLOGY_FINAL_RESULT_PATTERN.search(body)):
        return "confirmed"
    return "missing"


def _has_documented_pathology_sampling(*materials: SourceMaterial) -> bool:
    """仅接受已实施的取材/送检事实；计划、否定和空模板继续交由模型判断。"""

    return _documented_pathology_sampling_row(*materials) is not None


def _documented_pathology_sampling_row(
    *materials: SourceMaterial,
) -> Mapping[str, Any] | None:
    """返回实际证明已取材/送检的第一份文书行，判定口径与布尔检查一致。"""

    for material in materials:
        for row in material.rows:
            text = _clean(
                " ".join(
                    part
                    for part in (_row_text(row), _clean(row.get("surgery_process")))
                    if part
                )
            )
            segments = [
                _clean(segment)
                for segment in re.split(r"[。！？；;，,\r\n]+", text)
                if _clean(segment)
            ]
            for index, normalized in enumerate(segments):
                if not normalized:
                    continue
                if _PATHOLOGY_SAMPLING_EMPTY_TEMPLATE_PATTERN.search(normalized):
                    continue
                for pattern in _PATHOLOGY_SAMPLING_ACTION_PATTERNS:
                    for match in pattern.finditer(normalized):
                        local_window = normalized[
                            max(0, match.start() - 20) : min(
                                len(normalized), match.end() + 20
                            )
                        ]
                        if not _PATHOLOGY_SAMPLING_NEGATIVE_PATTERN.search(
                            local_window
                        ):
                            return row
                if not _PATHOLOGY_DIRECT_SEND_PATTERN.search(normalized):
                    continue
                recent_context = " ".join(segments[max(0, index - 2) : index])
                combined_context = f"{recent_context} {normalized}".strip()
                if (
                    _PATHOLOGY_SAMPLING_SUBJECT_PATTERN.search(recent_context)
                    and not _PATHOLOGY_SAMPLING_NEGATIVE_PATTERN.search(
                        combined_context
                    )
                    and not _PATHOLOGY_SAMPLING_ADMIN_PATTERN.search(
                        combined_context
                    )
                ):
                    return row
    return None


def _has_documented_pathology_result(
    pathology_report: SourceMaterial,
    *target_materials: SourceMaterial,
) -> bool:
    """只接受目标文书中明确的病理结果引用，并用最终诊断关键词交叉核对。"""

    return _documented_pathology_result_row(
        pathology_report, *target_materials
    ) is not None


def _pathology_link_time(value: Any) -> datetime | None:
    """仅解析事件/记录时间；提交时间不能补出临床记录的发生时间。"""
    try:
        parsed = datetime.fromisoformat(_clean(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    # CDM 同时存在无时区院内时间与带时区时间，统一为院内东八区时间。
    if parsed.tzinfo is not None:
        from datetime import timedelta, timezone

        parsed = parsed.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
    return parsed


def _documented_pathology_result_row(
    pathology_report: SourceMaterial,
    *target_materials: SourceMaterial,
) -> Mapping[str, Any] | None:
    """返回实际引用最终病理结果的目标文书行，判定口径与布尔检查一致。"""

    diagnosis_terms: list[str] = []
    for row in pathology_report.rows:
        diagnosis = _clean(row.get("diagnosis"))
        diagnosis_terms.extend(
            term
            for term in (
                _clean(item)
                for item in re.split(r"[，,；;。\r\n]+", diagnosis)
            )
            if len(term) >= 2
        )
    for material in target_materials:
        for row in material.rows:
            text = _clean(_row_text(row))
            if not _PATHOLOGY_RESULT_REFERENCE_PATTERN.search(text):
                continue
            if _PATHOLOGY_PENDING_RESULT_PATTERN.search(text):
                continue
            if any(term in text for term in diagnosis_terms):
                return row
            if not diagnosis_terms and _PATHOLOGY_FINAL_RESULT_PATTERN.search(text):
                return row
    return None


def _all_targets_explicitly_missing(
    pattern: re.Pattern[str], *target_materials: SourceMaterial
) -> bool:
    """只有每类现有目标文书都明确声明该事实未记录时才短路为缺陷。"""

    return bool(_explicitly_missing_target_rows(pattern, *target_materials))


def _explicitly_missing_target_rows(
    pattern: re.Pattern[str], *target_materials: SourceMaterial
) -> tuple[Mapping[str, Any], ...]:
    """仅在所有目标文书均明确缺失时，返回各自实际作出该结论的行。"""

    selected: list[Mapping[str, Any]] = []
    for material in target_materials:
        if material.state != "present":
            return ()
        row = next(
            (
                candidate
                for candidate in material.rows
                if pattern.search(_clean(_row_text(candidate)))
            ),
            None,
        )
        if row is None:
            return ()
        selected.append(row)
    return tuple(selected)


def _result(
    rule_id: str, status: str, reason_code: str, *, executor_type: str
) -> dict[str, Any]:
    item = build_luxian_0609_native_result(
        rule_id=rule_id,
        final_state=status,
        finding_kind="requirement_satisfied" if status == "compliant" else status,
        reason_code=reason_code,
    )
    findings, suggestion = _CONTROLLED_MESSAGES[status]
    item["findings"] = findings
    item["suggestion"] = suggestion
    metadata = dict(item.get("metadata") or {})
    metadata["executor_type"] = executor_type
    item["metadata"] = metadata
    return item


def _lx019_missing_sampling_display_facts(
    *,
    pathology_master: SourceMaterial,
    pathology_report: SourceMaterial,
    surgery_record: SourceMaterial,
    daily_course_record: SourceMaterial,
) -> Mapping[str, Any] | None:
    """019 只投影已核对的来源状态，不携带病理或病程原文。"""

    pathology_sources = [
        source_key
        for source_key, material in (
            ("pathology_exam_master", pathology_master),
            ("pathology_exam_report", pathology_report),
        )
        if material.state == "present"
    ]
    target_sources = [
        {"source": source_key, "state": material.state}
        for source_key, material in (
            ("surgery_record", surgery_record),
            ("daily_course_record", daily_course_record),
        )
        if material.state in {"present", "empty"}
    ]
    if not pathology_sources or len(target_sources) != 2:
        return None
    return {
        "failure_kind": "pathology_sampling_not_documented",
        "pathology_trigger_sources": pathology_sources,
        "checked_target_sources": target_sources,
    }


def _pathology_checked_sources(
    *,
    pathology_master: SourceMaterial,
    pathology_report: SourceMaterial,
    surgery_record: SourceMaterial,
    daily_course_record: SourceMaterial,
) -> tuple[list[str], list[dict[str, str]]]:
    trigger_sources = [
        source_key
        for source_key, material in (
            ("pathology_exam_master", pathology_master),
            ("pathology_exam_report", pathology_report),
        )
        if material.state == "present"
    ]
    target_materials = [
        ("surgery_record", surgery_record),
        ("daily_course_record", daily_course_record),
    ]
    target_sources = [
        {"source": source_key, "state": material.state}
        for source_key, material in target_materials
        if material.state in {"present", "empty"}
    ]
    return trigger_sources, target_sources


def _has_surgical_resection_pathology(
    pathology_master: SourceMaterial,
    pathology_report: SourceMaterial,
) -> bool:
    """判断本次病理资料是否明确包含手术切除/术中冰冻标本。"""

    for row in pathology_master.rows:
        surgery_name = _clean(row.get("surgery_name"))
        if surgery_name and not _SURGERY_NAME_ABSENT_PATTERN.fullmatch(surgery_name):
            return True
        text = " ".join(
            _clean(row.get(field))
            for field in ("specimen_name", "clinical_history", "record_content", "content")
            if _clean(row.get(field))
        )
        if text and _SURGICAL_RESECTION_PATHOLOGY_PATTERN.search(text):
            return True
    for row in pathology_report.rows:
        text = " ".join(
            _clean(row.get(field))
            for field in (
                "specimen_name",
                "diagnosis",
                "eye_findings",
                "microscope_findings",
                "record_content",
                "content",
            )
            if _clean(row.get(field))
        )
        if text and _SURGICAL_RESECTION_PATHOLOGY_PATTERN.search(text):
            return True
    return False


_LX019_DECLARED_SURGERY_EVENT_SOURCES = (
    "postsurg_firstcourse_record",
    "surgery_application",
    "anesthesia_record",
)


def _has_available_session_surgery_evidence(
    evidence_materials: Luxian0609EvidenceMaterialStore | None,
) -> bool:
    """只读取 06-02-02 在 source_registry 中显式声明的手术事件来源，判断本次就诊是否确有手术。

    绝不读取未声明来源，也绝不将这些辅助来源的文书引用写入 06-02-02 的 fact_refs。
    """

    if evidence_materials is None:
        return False
    if (
        "postsurg_firstcourse_record" in _LX019_DECLARED_SURGERY_EVENT_SOURCES
        and evidence_materials.has_source("postsurg_firstcourse_record")
    ):
        try:
            rows = evidence_materials.bounded_rows("postsurg_firstcourse_record")
        except EvidenceMaterialUnavailable:
            rows = ()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            text = _clean(
                row.get("record_content")
                or row.get("content")
                or row.get("assembled_text")
                or row.get("document_title")
            )
            if text:
                return True
    if (
        "surgery_application" in _LX019_DECLARED_SURGERY_EVENT_SOURCES
        and evidence_materials.has_source("surgery_application")
    ):
        try:
            rows = evidence_materials.bounded_rows("surgery_application")
        except EvidenceMaterialUnavailable:
            rows = ()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            status = _clean(row.get("order_status") or row.get("status"))
            if status in _SURGERY_CANCELLED_STATUSES:
                continue
            name = _clean(
                row.get("surgery_name")
                or row.get("operation_name")
                or row.get("record_content")
                or row.get("content")
            )
            if not name or _SURGERY_NAME_ABSENT_PATTERN.fullmatch(name):
                continue
            if _ENDOSCOPY_ONLY_PROCEDURE_PATTERN.search(name) and not _EXPLICIT_SURGICAL_OPERATION_PATTERN.search(name):
                continue
            return True
    if (
        "anesthesia_record" in _LX019_DECLARED_SURGERY_EVENT_SOURCES
        and evidence_materials.has_source("anesthesia_record")
    ):
        try:
            rows = evidence_materials.bounded_rows("anesthesia_record")
        except EvidenceMaterialUnavailable:
            rows = ()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            text = _clean(
                " ".join(
                    part
                    for part in (
                        _row_text(row),
                        _clean(row.get("anesthesia_method")),
                    )
                    if part
                )
            )
            if not text:
                continue
            if _ENDOSCOPY_ONLY_PROCEDURE_PATTERN.search(text) and not _EXPLICIT_SURGICAL_OPERATION_PATTERN.search(text):
                continue
            return True
    return False


def _has_daily_course_surgery_evidence(
    daily_course_record: SourceMaterial | None,
) -> bool:
    """判断日常病程记录中是否存在本次住院已实施/主刀手术事件（排除既往史与纯内镜检查）。"""

    if daily_course_record is None or not daily_course_record.rows:
        return False
    for row in daily_course_record.rows:
        if not isinstance(row, Mapping):
            continue
        title = _clean(row.get("document_title"))
        if title and _SURGICAL_COURSE_TITLE_PATTERN.search(title):
            return True
        body = _row_text(row)
        if not body:
            continue
        for clause in re.split(r"[\r\n。；;！？!?，,]+", body):
            normalized = _clean(clause)
            if not normalized:
                continue
            match = _SURGICAL_COURSE_EVENT_PATTERN.search(normalized)
            if match is None:
                continue
            prefix = normalized[: match.start()]
            if _SURGICAL_COURSE_HISTORY_OR_NEGATION_PATTERN.search(prefix):
                continue
            return True
    return False


def _has_surgical_procedure_evidence(
    *,
    pathology_master: SourceMaterial,
    pathology_report: SourceMaterial,
    daily_course_record: SourceMaterial | None = None,
    evidence_materials: Luxian0609EvidenceMaterialStore | None = None,
) -> bool:
    """综合病理切除特征、会话已有手术来源及日常病程手术证据，识别手术记录空表缺口。"""

    return (
        _has_surgical_resection_pathology(pathology_master, pathology_report)
        or _has_available_session_surgery_evidence(evidence_materials)
        or _has_daily_course_surgery_evidence(daily_course_record)
    )


def _pathology_display_report_time(
    row: Mapping[str, Any],
    master_rows: Sequence[Mapping[str, Any]] = (),
) -> str | None:
    """提取并规范化病理报告展示时间（YYYY-MM-DD HH:MM:SS），优先 report_datetime。"""

    for field in (
        "report_datetime",
        "report_time",
        "record_time",
        "display_time",
        "authored_at",
        "exam_datetime",
        "apply_datetime",
        "request_datetime",
    ):
        parsed = _pathology_link_time(row.get(field))
        if parsed is not None:
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
    if _review_datetime_confirmed_final(row):
        parsed = _pathology_link_time(row.get("review_datetime"))
        if parsed is not None:
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
    key_fields = ("pathology_exam_id", "pathology_id")
    for candidate in master_rows:
        if any(
            _clean(row.get(key)) and _clean(row.get(key)) == _clean(candidate.get(key))
            for key in key_fields
        ):
            for field in ("report_datetime", "exam_datetime", "apply_datetime", "request_datetime"):
                parsed = _pathology_link_time(candidate.get(field))
                if parsed is not None:
                    return parsed.strftime("%Y-%m-%d %H:%M:%S")
    return None


def _pathology_result_display_facts(
    *,
    status: str,
    pathology_master: SourceMaterial,
    pathology_report: SourceMaterial,
    surgery_record: SourceMaterial,
    daily_course_record: SourceMaterial,
    senior_course_record: SourceMaterial | None = None,
    target_report_times: Sequence[datetime] = (),
) -> Mapping[str, Any] | None:
    trigger_sources, target_sources = _pathology_checked_sources(
        pathology_master=pathology_master,
        pathology_report=pathology_report,
        surgery_record=surgery_record,
        daily_course_record=daily_course_record,
    )
    if senior_course_record is not None and senior_course_record.state in {"present", "empty"}:
        target_sources.append({"source": "senior_course_record", "state": senior_course_record.state})
    if not trigger_sources or not target_sources:
        return None
    if status != "compliant" and len(target_sources) != (3 if senior_course_record is not None else 2):
        return None
    focused_times = {
        moment.strftime("%Y-%m-%d %H:%M:%S")
        for moment in target_report_times
        if isinstance(moment, datetime)
    }
    report_times = {
        value
        for row in pathology_report.rows
        if (value := _pathology_display_report_time(row, pathology_master.rows)) is not None
    }
    facts: dict[str, Any] = {
        "verification_kind": "pathology_result_documentation_check",
        "pathology_trigger_sources": trigger_sources,
        "checked_target_sources": target_sources,
        "requirement_met": status == "compliant",
    }
    if len(focused_times) == 1:
        facts["report_time"] = next(iter(focused_times))
    elif len(report_times) == 1:
        facts["report_time"] = next(iter(report_times))
    return facts


def _pathology_report_gap_display_facts(
    pathology_report: SourceMaterial,
) -> Mapping[str, Any] | None:
    """投影逐报告字段完整性；不携带报告正文，也不跨报告合并字段。"""

    report_gaps = [
        {
            "final_diagnosis_state": _pathology_final_diagnosis_state(row),
            "report_time_state": _pathology_report_time_state(row),
        }
        for row in pathology_report.rows
        if not (
            _pathology_final_diagnosis_state(row) == "confirmed"
            and _pathology_report_time_state(row) == "valid"
        )
    ]
    if not report_gaps:
        return None
    return {
        "verification_kind": "pathology_report_field_gap",
        "report_gaps": report_gaps,
    }


def _pathology_sampling_display_facts(
    *,
    pathology_master: SourceMaterial,
    pathology_report: SourceMaterial,
    surgery_record: SourceMaterial,
    daily_course_record: SourceMaterial,
) -> Mapping[str, Any] | None:
    trigger_sources, target_sources = _pathology_checked_sources(
        pathology_master=pathology_master,
        pathology_report=pathology_report,
        surgery_record=surgery_record,
        daily_course_record=daily_course_record,
    )
    if not trigger_sources or len(target_sources) != 2:
        return None
    documented_sources = [
        source
        for source, material in (
            ("surgery_record", surgery_record),
            ("daily_course_record", daily_course_record),
        )
        if _has_documented_pathology_sampling(material)
    ]
    return {
        "verification_kind": "pathology_sampling_documentation_check",
        "pathology_trigger_sources": trigger_sources,
        "checked_target_sources": target_sources,
        "documented_sources": documented_sources,
        "requirement_met": bool(documented_sources),
    }


def _lx019_typed_display_facts(
    *,
    pathology_master: SourceMaterial,
    pathology_report: SourceMaterial,
    checked: Sequence[tuple[str, SourceMaterial]],
    documented_sources: Sequence[str] | None,
) -> Mapping[str, Any] | None:
    """019 投影实际核对的来源；documented_sources 为 None 表示未记录。"""

    triggers = [
        source for source, material in (
            ("pathology_exam_master", pathology_master),
            ("pathology_exam_report", pathology_report),
        )
        if material.state == "present"
    ]
    targets = [{"source": source, "state": material.state} for source, material in checked]
    if not triggers or any(item["state"] not in {"present", "empty"} for item in targets):
        return None
    if documented_sources is None:
        return {
            "failure_kind": "pathology_sampling_not_documented",
            "pathology_trigger_sources": triggers,
            "checked_target_sources": targets,
        }
    return {
        "verification_kind": "pathology_sampling_documentation_check",
        "pathology_trigger_sources": triggers,
        "checked_target_sources": targets,
        "documented_sources": list(documented_sources),
        "requirement_met": True,
    }


_TARGET_SOURCE_LABELS = {
    "surgery_record": "手术记录",
    "daily_course_record": "日常病程记录",
    "senior_course_record": "上级医师查房记录",
}


@dataclass(frozen=True)
class _PathologyDocumentationOutcome:
    status: str
    reason_code: str
    cited: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    checked: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    unmet_report_times: tuple[datetime, ...] = ()
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0


def _pathology_events(
    *, sampling: bool, master: SourceMaterial, report: SourceMaterial,
) -> tuple[tuple[PathologyEvent, datetime | None], ...] | None:
    """逐份病理报告构成一次检查；业务键冲突时不能确定事件，返回 None。"""

    key_fields = ("pathology_exam_id", "pathology_id")
    rows = report.rows if sampling else tuple(
        row for row in report.rows
        if _pathology_report_time_state(row) == "valid"
        and _pathology_final_diagnosis_state(row) == "confirmed"
    )
    events: list[tuple[PathologyEvent, datetime | None]] = []
    if any(pathology_report_blocked(row) for row in report.rows):
        return None
    used_masters: set[int] = set()
    for index, row in enumerate(rows, 1):
        linked = [
            candidate for candidate in master.rows
            if any(_clean(row.get(key)) and _clean(row.get(key)) == _clean(candidate.get(key)) for key in key_fields)
        ]
        if len(linked) > 1 or any(
            _clean(row.get(key)) and _clean(candidate.get(key))
            and _clean(row.get(key)) != _clean(candidate.get(key))
            for candidate in linked for key in key_fields
        ):
            return None
        # 旧入口保留历史解释。按本次材料核对时，不能仅凭两边各一行就借用申请的标本。
        if not material_review_active() and not linked and len(master.rows) == len(report.rows) == 1 and not any(
            _clean(row.get(key)) and _clean(master.rows[0].get(key)) for key in key_fields
        ):
            linked = [master.rows[0]]
        used_masters.update(id(candidate) for candidate in linked)
        specimens = {_clean(item.get("specimen_name")) for item in (row, *linked) if _clean(item.get("specimen_name"))}
        report_time = _pathology_link_time(_effective_pathology_report_time_value(row))
        events.append((
            PathologyEvent(
                event_id=f"P{index}", specimen="、".join(sorted(specimens)),
                diagnosis=_clean(row.get("diagnosis") or row.get("record_content") or row.get("content")),
                report_time=report_time.isoformat(sep=" ") if report_time else "",
            ),
            report_time,
        ))
    # 019：未关联到任何报告的病理申请也是一次取材，不能被其他事件的记录覆盖。
    if sampling and any(id(row) not in used_masters for row in master.rows):
        return None
    return tuple(events)


def _pathology_sampling_absence_confirmed(
    *,
    evidence_materials: Luxian0609EvidenceMaterialStore | None,
    surgery_record_empty: bool,
    surgical_procedure_evidenced: bool,
    checked_count: int,
) -> bool:
    """LX0609-06-02-02：核实合法取材候选文书（含上级医师查房记录）已完整取得且可读时，允许确认未记录缺陷。"""
    if evidence_materials is None or checked_count <= 0:
        return False
    if not surgery_record_empty:
        return pathology_sampling_candidates_read(
            evidence_materials, ("surgery_record", "daily_course_record", "senior_course_record")
        ) or pathology_sampling_candidates_read(evidence_materials, ("surgery_record",))
    if surgical_procedure_evidenced:
        return False
    return pathology_sampling_candidates_read(
        evidence_materials, ("surgery_record", "daily_course_record", "senior_course_record")
    ) or pathology_sampling_candidates_read(
        evidence_materials, ("surgery_record", "daily_course_record")
    )


def _pathology_result_course_absence_confirmed(
    *,
    evidence_materials: Luxian0609EvidenceMaterialStore | None,
    surgery_record_empty: bool,
    surgical_procedure_evidenced: bool,
    unmet_report_times: Sequence[datetime],
) -> bool:
    """候选病程覆盖证明已确认且未记录结果不可能藏在缺失手术记录中时，允许确认缺陷。"""
    if evidence_materials is None or not unmet_report_times:
        return False
    if not course_candidates_sufficient(
        evidence_materials,
        ("daily_course_record", "senior_course_record"),
        allow_empty_when_proven=True,
    ):
        return False
    if not surgery_record_empty:
        return course_candidates_sufficient(
            evidence_materials,
            ("surgery_record", "daily_course_record", "senior_course_record"),
            allow_empty_when_proven=True,
        )
    if not surgical_procedure_evidenced:
        return True
    # 确有手术但缺手术记录时：只有当未记录的病理报告时间严格晚于术后首次病程记录 24 小时以上
    # （可确定非术中冰冻报告，不可能写入手术记录），才允许据此认定病程漏记缺陷。
    from .. import case_material_snapshot as material

    state = material.current()
    postsurg_rows = (state or {}).get("tables", {}).get("postsurg_firstcourse_record") or ()
    if not postsurg_rows:
        return False
    postsurg_times: list[datetime] = []
    for row in postsurg_rows:
        if not isinstance(row, Mapping):
            return False
        moment = _pathology_link_time(row.get("record_time") or row.get("record_datetime"))
        if moment is None:
            return False
        postsurg_times.append(moment)
    latest_postsurg = max(postsurg_times)
    return any(report_time > latest_postsurg + timedelta(hours=24) for report_time in unmet_report_times)


async def _typed_pathology_documentation(
    *, rule_id: str, master: SourceMaterial, report: SourceMaterial,
    targets: Mapping[str, SourceMaterial], llm_client: Any,
    horizon: datetime | date | None = None, horizon_basis: str = "", horizon_error: str = "authoritative_time_missing",
    surgery_record_empty: bool = False,
    surgical_procedure_evidenced: bool = False,
    evidence_materials: Luxian0609EvidenceMaterialStore | None = None,
) -> _PathologyDocumentationOutcome:
    """模型逐次检查抽取取材/结果记录及原文引用，程序核验时间并判定。"""

    sampling = rule_id == "LX0609-06-02-02"
    events = _pathology_events(sampling=sampling, master=master, report=report)
    if not events:
        return _PathologyDocumentationOutcome("data_gap", "pathology_event_association_unresolved")
    # 06-02-03：出院后才正式出具的病理报告住院期间客观无病程记录义务，判 not_applicable（绝不连带排除 06-02-01/02）。
    inpatient_events = events
    post_discharge_only = False
    if not sampling and horizon is not None and horizon_basis == "discharge_date":
        kept_events = tuple(
            (event, rtime)
            for event, rtime in events
            if not (rtime is not None and after_frozen_horizon(rtime, horizon))
        )
        if not kept_events:
            return _PathologyDocumentationOutcome("not_applicable", "trigger_absent_complete")
        inpatient_events = kept_events
    events = inpatient_events
    earliest_report = min((moment for _, moment in events if moment is not None), default=None)
    documents: list[PathologyDocument] = []
    checked: list[tuple[str, Mapping[str, Any]]] = []
    times: dict[int, datetime | None] = {}
    untimed = False
    missing_alternative = any(item.state == "unavailable" for item in targets.values())
    for source, material in targets.items():
        for row in material.rows:
            body = _clean(" ".join(dict.fromkeys(
                part for part in (_row_text(row), _clean(row.get("surgery_process"))) if part
            )))
            if (document_validity_issue(row) or document_content_integrity_issue(row, texts=(body,))
                    or not body):
                missing_alternative = True
                continue
            document_time = row.get("record_time") or row.get("record_datetime")
            if not sampling:
                document_time = authoritative_document_time_value(row)
            moment = _pathology_link_time((row.get("surgery_begin_time") if sampling else None) or document_time)
            if not sampling:
                # 013 核对结果是否写入文书；记录时间优先，缺失时正式提交时间可证明文书存在。
                # 不使用修改时间，不借提交时间改写检查或手术事件的发生时间。
                if moment is None:
                    untimed = True
                    continue
                if earliest_report is None or moment < earliest_report:
                    continue
                if horizon is not None and after_frozen_horizon(moment, horizon):
                    continue
            times[id(row)] = moment
            checked.append((source, row))
            documents.append(PathologyDocument(
                (source, row), _TARGET_SOURCE_LABELS.get(source, source),
                moment.isoformat(sep=" ") if moment else "", body,
            ))
    if missing_alternative and not documents:
        return _PathologyDocumentationOutcome("data_gap", "tumor_target_projection_unavailable")
    # H07-3（06-02-03）：病程明确引用对应病理编号与具体病理结论的“已记录事实”证据；
    # 严格区分“已记录”与“按时记录”，绝不把病理报告存在等同于病程已记录。
    # 保留已有 LLM 抽取主链；当未提供模型客户端或模型未抽中时，由该确定性核验补强已记录事实。
    direct_cited_by_event: dict[str, tuple[str, Mapping[str, Any], datetime | None]] = {}
    if not sampling:
        confirmed_report_rows = tuple(
            row for row in report.rows
            if _pathology_report_time_state(row) == "valid"
            and _pathology_final_diagnosis_state(row) == "confirmed"
            and not (
                horizon is not None
                and horizon_basis == "discharge_date"
                and (rt := _pathology_link_time(_effective_pathology_report_time_value(row))) is not None
                and after_frozen_horizon(rt, horizon)
            )
        )
        if confirmed_report_rows and len(confirmed_report_rows) == len(events):
            for rrow, (ev, _rtime) in zip(confirmed_report_rows, events):
                hit = _find_course_citing_pathology_id_and_conclusion(
                    report_row=rrow, targets=targets,
                )
                if hit is not None:
                    direct_cited_by_event[ev.event_id] = hit
        if (
            llm_client is None
            and direct_cited_by_event
            and len(direct_cited_by_event) == len(events)
        ):
            direct_cited: list[tuple[str, Mapping[str, Any]]] = []
            all_direct_timely = True
            for ev, rtime in events:
                src_key, crow, cmoment = direct_cited_by_event[ev.event_id]
                if (
                    rtime is None
                    or cmoment is None
                    or cmoment < rtime
                    or (horizon is not None and after_frozen_horizon(cmoment, horizon))
                ):
                    all_direct_timely = False
                    break
                if all(crow is not other for _, other in direct_cited):
                    direct_cited.append((src_key, crow))
            if all_direct_timely and direct_cited:
                return _PathologyDocumentationOutcome(
                    "compliant",
                    "pathology_result_documented",
                    cited=tuple(direct_cited),
                    checked=tuple(checked),
                )
    extraction = await extract_pathology_documentation_facts(
        sampling=sampling, events=[event for event, _ in events], documents=documents, llm_client=llm_client,
    )
    usage = dict(
        llm_call_count=extraction.llm_call_count, prompt_tokens=extraction.prompt_tokens,
        completion_tokens=extraction.completion_tokens, total_tokens=extraction.total_tokens,
        api_time=extraction.api_time,
    )
    if extraction.state != "ready":
        status = "technical_error" if extraction.state == "technical_error" else "data_gap"
        reason = extraction.reason_code if status == "technical_error" else "tumor_target_projection_unavailable"
        return _PathologyDocumentationOutcome(status, reason, checked=tuple(checked), **usage)
    states: list[str] = []
    unresolved_reasons: list[str] = []
    cited: list[tuple[str, Mapping[str, Any]]] = []
    unmet_report_times: list[datetime] = []
    for event, report_time in events:
        fact = extraction.events[event.event_id]
        state = fact.state
        if state == "documented":
            source, row = fact.document_key
            moment = times.get(id(row))
            if not sampling and (report_time is None or moment is None or moment < report_time):
                # 引用的记录早于本次报告，不能证明记录了本次结果。
                state = "unknown"
            elif all(row is not other for _, other in cited):
                cited.append((source, row))
        elif not sampling and event.event_id in direct_cited_by_event:
            src_key, crow, cmoment = direct_cited_by_event[event.event_id]
            if (
                report_time is not None
                and cmoment is not None
                and cmoment >= report_time
                and not (horizon is not None and after_frozen_horizon(cmoment, horizon))
            ):
                state = "documented"
                if all(crow is not other for _, other in cited):
                    cited.append((src_key, crow))
            elif state == "not_documented":
                # 已确认病程明确引用病理编号与结论（已记录事实），但无法证实按时记录，绝不误判漏记违规
                state = "unknown"
        if not sampling and state == "not_documented":
            # 只有闭合的终末范围能保留原未记录判定；出院后才出具的报告已在入口归为 not_applicable，
            # 在院运行期超出冻结时点的报告继续保留未到期（evaluation_window_not_mature）。
            reason = (horizon_error if horizon is None else
                      "pathology_report_outside_evaluation_window" if report_time is not None and after_frozen_horizon(report_time, horizon) else
                      "pathology_report_horizon_date_boundary"
                      if not isinstance(horizon, datetime) and horizon_basis == "discharge_date" and report_time is not None and report_time.date() == horizon else
                      "pathology_recording_deadline_unconfirmed" if horizon_basis != "discharge_date" else "")
            if reason:
                state = "unknown"
                unresolved_reasons.append(reason)
        if state == "not_documented" and report_time is not None:
            unmet_report_times.append(report_time)
        states.append(state)
    if "not_documented" in states:
        if untimed:
            return _PathologyDocumentationOutcome(
                "data_gap", "pathology_event_association_unresolved", checked=tuple(checked), **usage,
            )
        if sampling and surgery_record_empty and (
            surgical_procedure_evidenced
            or _has_surgical_resection_pathology(master, report)
        ):
            # 手术切除/已实施手术病理的取材情况主要应记入手术记录；手术记录为空（0行）且病程未见取材时，
            # 降级为 data_gap（source_empty），避免把源库缺手术记录误判为临床未记录取材。
            return _PathologyDocumentationOutcome(
                "data_gap", "source_empty", checked=tuple(checked), **usage,
            )
        if missing_alternative or (
            material_review_active()
            and not (
                _pathology_sampling_absence_confirmed(
                    evidence_materials=evidence_materials,
                    surgery_record_empty=surgery_record_empty,
                    surgical_procedure_evidenced=surgical_procedure_evidenced,
                    checked_count=len(checked),
                )
                if sampling
                else _pathology_result_course_absence_confirmed(
                    evidence_materials=evidence_materials,
                    surgery_record_empty=surgery_record_empty,
                    surgical_procedure_evidenced=surgical_procedure_evidenced,
                    unmet_report_times=unmet_report_times,
                )
            )
        ):
            return _PathologyDocumentationOutcome(
                "data_gap", "tumor_target_projection_unavailable" if missing_alternative else "candidate_scope_incomplete",
                checked=tuple(checked), cited=tuple(cited), **usage,
            )
        return _PathologyDocumentationOutcome(
            "non_compliant",
            "pathology_sampling_not_documented" if sampling else "pathology_result_not_documented",
            checked=tuple(checked),
            unmet_report_times=tuple(unmet_report_times),
            **usage,
        )
    if "unknown" in states:
        return _PathologyDocumentationOutcome(
            "technical_error" if "source_query_error" in unresolved_reasons else "data_gap",
            ("source_query_error" if "source_query_error" in unresolved_reasons else sorted(unresolved_reasons)[0] if unresolved_reasons else "pathology_event_association_unresolved"),
            cited=tuple(cited), checked=tuple(checked), **usage,
        )
    return _PathologyDocumentationOutcome(
        "compliant",
        "pathology_sampling_recorded" if sampling else "pathology_result_documented",
        cited=tuple(cited), checked=tuple(checked), **usage,
    )


def _normalized_comparison_text(value: Any) -> str:
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", _clean(value).lower())


_CHEMO_ROUTE_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("静脉滴注", "静滴", "静脉点滴", "静点", "ivgtt", "ivdrip"),
    ("静脉推注", "静推", "静脉注射", "静注"),
    ("静脉泵入", "静泵", "持续静脉泵入", "微量泵入", "泵入"),
    ("口服", "po"),
    ("肌内注射", "肌肉注射", "肌注", "im"),
    ("皮下注射", "皮下", "sc", "ih"),
    ("鞘内注射", "鞘注"),
    ("腹腔灌注", "腹腔注射", "腹腔内注射"),
    ("膀胱灌注",),
    ("动脉灌注", "动脉注射", "动脉介入灌注"),
)


def _chemotherapy_route_group(normalized_route: str) -> int | None:
    if not normalized_route:
        return None
    for group_idx, synonyms in enumerate(_CHEMO_ROUTE_SYNONYM_GROUPS):
        if normalized_route in synonyms:
            return group_idx
    for group_idx, synonyms in enumerate(_CHEMO_ROUTE_SYNONYM_GROUPS):
        for term in synonyms:
            if len(term) >= 2 and term in normalized_route:
                return group_idx
    return None


def _chemotherapy_route_matches(expected_route: str, observed_text: str) -> bool:
    """比较化疗给药途径，承认同义临床写法（如“静滴”与“静脉滴注”），拒绝不同给药途径。"""
    expected_norm = _normalized_comparison_text(expected_route)
    observed_norm = _normalized_comparison_text(observed_text)
    if not expected_norm or not observed_norm:
        return False
    if expected_norm in observed_norm:
        return True
    expected_group = _chemotherapy_route_group(expected_norm)
    if expected_group is None:
        return False
    for synonym in _CHEMO_ROUTE_SYNONYM_GROUPS[expected_group]:
        if len(synonym) >= 2:
            if synonym in observed_norm:
                return True
        elif synonym == observed_norm:
            return True
    return False


def _date_value(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    text = _clean(value)
    if not text:
        return None
    try:
        normalized = text.replace("T", " ").replace("Z", "+00:00")
        return datetime.fromisoformat(normalized).date()
    except ValueError:
        return None


def _course_record_date(row: Mapping[str, Any]) -> date | None:
    # 临床记录时间优先（record_time / record_datetime）；若二者同在且日期冲突则拒收。
    dates = {
        value
        for key in ("record_time", "record_datetime")
        if (value := _date_value(row.get(key))) is not None
    }
    if len(dates) == 1:
        return next(iter(dates))
    return None


def _chemotherapy_submit_date_if_clean(row: Mapping[str, Any]) -> date | None:
    """H05（05-02-01）：仅当 record_time/record_datetime 均缺失、无补录/跨日/修订冲突时，返回受控 submit_datetime 日期。"""
    if any(_clean(row.get(k)) for k in ("record_time", "record_datetime")):
        return None
    if document_validity_issue(row):
        return None
    submit_dates = {
        value
        for key in ("submit_datetime", "submit_time")
        if (value := _date_value(row.get(key))) is not None
    }
    if len(submit_dates) != 1:
        return None
    submit_date = next(iter(submit_dates))
    # 存在跨日后续修订（last_modified_datetime 晚于提交日）视为修订冲突，拒绝用 submit_datetime 绑定“今日”
    last_mod = _date_value(row.get("last_modified_datetime"))
    if last_mod is not None and last_mod > submit_date:
        return None
    title_and_body = f"{_clean(row.get('document_title'))} {_course_record_text(row)}"
    if _CHEMOTHERAPY_BACKFILL_OR_CROSSDAY_RE.search(title_and_body):
        return None
    # 若该病程正文存在显式日期且全部不同于 submit_date，说明可能跨日/补录，拒绝使用 submit_datetime
    explicit_dates: set[date] = set()
    for match in _CHEMOTHERAPY_EXPLICIT_DATE_PATTERN.finditer(title_and_body):
        try:
            explicit_dates.add(
                datetime(
                    int(match.group("year")),
                    int(match.group("month")),
                    int(match.group("day")),
                ).date()
            )
        except ValueError:
            continue
    if explicit_dates and submit_date not in explicit_dates:
        return None
    return submit_date


def _chemotherapy_time_state(
    *,
    prescribed: Any,
    drug_name: str,
    course_rows: Sequence[Mapping[str, Any]],
    allow_submit_same_day: bool = False,
) -> str:
    """将病程中的今日/当日绑定到文书日期，再与医嘱日期核对。

    H05：当 record_time/record_datetime 缺失且 allow_submit_same_day=True 时，
    仅允许在无补录/跨日/修订冲突且 submit_date == prescribed_date 时确认 matched；
    submit_date != prescribed_date 严禁据此倒推 mismatched 缺陷，维持 unknown。
    """

    prescribed_date = _date_value(prescribed)
    if prescribed_date is None:
        return "unknown"
    normalized_drug = _normalized_comparison_text(drug_name)
    candidates = tuple(
        row
        for row in course_rows
        if not normalized_drug
        or normalized_drug in _normalized_comparison_text(_row_text(row))
    )
    if not candidates:
        return "unknown"

    observed_dates: list[date] = []
    submit_same_day_hit = False
    for row in candidates:
        row_text = _row_text(row)
        for match in _CHEMOTHERAPY_EXPLICIT_DATE_PATTERN.finditer(row_text):
            try:
                observed_dates.append(
                    datetime(
                        int(match.group("year")),
                        int(match.group("month")),
                        int(match.group("day")),
                    ).date()
                )
            except ValueError:
                continue
        if _CHEMOTHERAPY_RELATIVE_DATE_PATTERN.search(row_text):
            if record_date := _course_record_date(row):
                observed_dates.append(record_date)
            elif allow_submit_same_day:
                source_row = (
                    row.get("_source_material_row")
                    if isinstance(row.get("_source_material_row"), Mapping)
                    else row
                )
                submit_date = _chemotherapy_submit_date_if_clean(source_row)
                if submit_date is not None and submit_date == prescribed_date:
                    submit_same_day_hit = True

    if prescribed_date in observed_dates:
        return "matched"
    if observed_dates:
        return "mismatched"
    if submit_same_day_hit:
        return "matched"
    return "unknown"


def _course_record_text(row: Mapping[str, Any]) -> str:
    return _clean(
        row.get("record_content") or row.get("content") or row.get("assembled_text")
    )


def _project_course_clause(
    row: Mapping[str, Any], clause: str
) -> Mapping[str, Any]:
    projected = dict(row)
    # _row_text 优先取 content；覆盖后确保比较仅使用当前片段。
    projected["content"] = clause
    projected["record_content"] = clause
    projected["assembled_text"] = clause
    # 仅供同一请求内的 document_rows 回投原始材料行；不得进入 Prompt、事实或客户 DTO。
    projected["_source_material_row"] = row
    return projected


_CHEMO_MASS_UNIT_FACTORS = {
    "mg": Decimal(1), "毫克": Decimal(1), "g": Decimal(1000), "克": Decimal(1000),
    "μg": Decimal("0.001"), "ug": Decimal("0.001"), "mcg": Decimal("0.001"), "微克": Decimal("0.001"),
}


def _chemotherapy_dose_unit_unconfirmed(expected: str, observed: str) -> bool:
    """病程写的是同一质量的另一单位写法（毫克、g 等）：换算口径待确认，不能判不一致。"""

    parsed = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))(.+)?", re.sub(r"\s+", "", expected).lower())
    if parsed is None or (parsed.group(2) or "") not in _CHEMO_MASS_UNIT_FACTORS:
        return False
    expected_mass = Decimal(parsed.group(1)) * _CHEMO_MASS_UNIT_FACTORS[parsed.group(2)]
    units = "|".join(sorted((re.escape(unit) for unit in _CHEMO_MASS_UNIT_FACTORS), key=len, reverse=True))
    for match in re.finditer(
        r"(?<![\d.+-])(\d+(?:\.\d*)?|\.\d+)\s*(" + units + r")(?![a-z0-9])(?!\s*[/／⁄∕²³^·⋅∙])",
        observed, re.IGNORECASE,
    ):
        unit = match.group(2).lower()
        if unit != parsed.group(2) and Decimal(match.group(1)) * _CHEMO_MASS_UNIT_FACTORS[unit] == expected_mass:
            return True
    return False


def _chemotherapy_dose_matches(expected: str, observed: str) -> bool:
    """只比较完整数值和原单位，保留正负号、小数点及单位分母。"""

    compact_expected = re.sub(r"\s+", "", expected).lower()
    parsed = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))(.+)?", compact_expected)
    if parsed is None:
        return False
    try:
        expected_value = Decimal(parsed.group(1))
    except InvalidOperation:
        return False
    unit = parsed.group(2) or ""
    # 保留单位后的空白边界：mg d1/ivgtt 是剂量后的独立频次或途径。
    # 数值内ASCII千分位作为整体；d1后的逗号及中文句读不属于剂量数字。
    # d1,130mg中的日程数字不是千分位；其他字母前缀不阻断完整剂量。
    observed = re.sub(r"(?<![a-z])d\d+\s*[,，]", "；", observed, flags=re.IGNORECASE)
    dose_pattern = re.compile(
        r"(?<![\d.+-])"
        r"((?:[+-]\s*)?(?:\d{1,3}(?:,\d{3})+(?:\.\d*)?|\d+(?:\.\d*)?|\.\d+))\s*"
        + re.escape(unit)
        + r"(?![a-z0-9])"
        + r"(?!\s*[/／⁄∕²³^·⋅∙])",
        re.IGNORECASE,
    )
    return any(
        Decimal(re.sub(r"\s+", "", match.group(1)).replace(",", "").replace("，", "")) == expected_value
        for match in dose_pattern.finditer(observed)
    )


def _compact_dose(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


def _chemotherapy_fact_date_text(row: Mapping[str, Any], fact: Any) -> str:
    """该次给药的日期依据文本。

    优先用模型绑定的日期原文或片段本身；片段内无日期时退到片段所在的同一句，
    该句只有一个日期表述时才算归属（如“2026-04-26 使用奥沙利铂120mg 静滴。”），
    多个日期仍交由时间比较判为未知，不跨句借用日期。
    """

    if fact.date_quote:
        return fact.date_quote
    if _CHEMOTHERAPY_EXPLICIT_DATE_PATTERN.search(fact.quote) or _CHEMOTHERAPY_RELATIVE_DATE_PATTERN.search(fact.quote):
        return fact.quote
    body = _course_record_text(row)
    start = body.find(fact.quote)
    if start < 0 or body.find(fact.quote, start + 1) >= 0:
        return fact.quote
    end = start + len(fact.quote)
    separators = list(_CLINICAL_CLAUSE_SEPARATOR.finditer(body))
    sentence_start = max((m.end() for m in separators if m.end() <= start), default=0)
    sentence_end = min((m.start() for m in separators if m.start() >= end), default=len(body))
    sentence = body[sentence_start:sentence_end]
    date_mentions = len(_CHEMOTHERAPY_EXPLICIT_DATE_PATTERN.findall(sentence)) + len(
        _CHEMOTHERAPY_RELATIVE_DATE_PATTERN.findall(sentence)
    )
    return sentence if date_mentions == 1 else fact.quote


def _chemotherapy_fact_date(row: Mapping[str, Any], fact: Any) -> date | None:
    """该次给药片段内唯一可确定的临床日期；多个或无法绑定时返回 None。"""

    text = _chemotherapy_fact_date_text(row, fact)
    dates = set()
    for match in _CHEMOTHERAPY_EXPLICIT_DATE_PATTERN.finditer(text):
        try:
            dates.add(datetime(int(match.group("year")), int(match.group("month")), int(match.group("day"))).date())
        except ValueError:
            return None
    if _CHEMOTHERAPY_RELATIVE_DATE_PATTERN.search(text):
        record_date = _course_record_date(row)
        if record_date is None:
            return None
        dates.add(record_date)
    return next(iter(dates)) if len(dates) == 1 else None


def _chemotherapy_fact_time_state(
    prescribed: Any, row: Mapping[str, Any], fact: Any, *, allow_submit_same_day: bool = False,
) -> str:
    """只用该条给药事实片段内的日期（今日/当日优先绑定临床记录时间，H05 同日无冲突且药名/剂量/用法一致时可受控回退 submit_datetime）核对医嘱日期。"""

    return _chemotherapy_time_state(
        prescribed=prescribed,
        drug_name="",
        course_rows=(_project_course_clause(row, _chemotherapy_fact_date_text(row, fact)),),
        allow_submit_same_day=allow_submit_same_day,
    )


def _chemotherapy_order_target_dates(event: Mapping[str, Any]) -> tuple[str, ...]:
    """返回化疗医嘱的有效核对日期序列：优先实际执行日期（carried_datetime），兼容开立日期。"""
    targets: list[str] = []
    seen_dates: set[date] = set()
    for field in ("carried", "prescribed"):
        raw = _clean(event.get(field))
        parsed = _date_value(raw)
        if parsed is not None and parsed not in seen_dates:
            seen_dates.add(parsed)
            targets.append(raw)
    return tuple(targets)


def _chemotherapy_fact_time_state_for_event(
    event: Mapping[str, Any],
    row: Mapping[str, Any],
    fact: Any,
    *,
    allow_submit_same_day: bool = False,
) -> str:
    """核对给药事实日期：提前开立、次日按计划实际给药（carried_datetime）应与实际给药日匹配。"""
    targets = _chemotherapy_order_target_dates(event)
    if not targets:
        return "unknown"
    states = [
        _chemotherapy_fact_time_state(
            target, row, fact, allow_submit_same_day=allow_submit_same_day
        )
        for target in targets
    ]
    if "matched" in states:
        return "matched"
    if "mismatched" in states:
        return "mismatched"
    return "unknown"


def _chemotherapy_candidate_course_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    chemotherapy_orders: Sequence[Mapping[str, Any]],
    target_names: Sequence[str],
) -> tuple[Mapping[str, Any], ...]:
    """医嘱日期前后时间窗内的病程，及点名目标药的病程；其余病程不送模型。"""

    order_dates = [
        value
        for row in chemotherapy_orders
        for field in ("prescribed_datetime", "order_time", "planned_start_datetime", "carried_datetime")
        if (value := _date_value(_clean(row.get(field)))) is not None
    ]
    normalized_targets = [_normalized_comparison_text(name) for name in target_names]
    selected = []
    for row in rows:
        text = _course_record_text(row)
        if not text:
            continue
        record_date = _course_record_date(row) or _chemotherapy_submit_date_if_clean(row)
        in_window = record_date is not None and any(
            -1 <= (record_date - value).days <= 7 for value in order_dates
        )
        names_target = any(target and target in _normalized_comparison_text(text) for target in normalized_targets)
        if in_window or names_target:
            selected.append(row)
    return tuple(selected)


async def _typed_chemotherapy_comparison(
    *,
    orders: SourceMaterial,
    course_records: SourceMaterial,
    llm_client: Any = None,
    extractions: list[Any] | None = None,
    positive_rows: list[Mapping[str, Any]] | None = None,
) -> tuple[
    str,
    str,
    Mapping[str, Any] | None,
    tuple[Mapping[str, Any], ...],
    tuple[Mapping[str, Any], ...],
]:
    """以结构化医嘱为权威值，逐项核对病程中的药名、剂量、用法和时间。"""

    chemotherapy_orders = _typed_chemotherapy_orders(orders)
    if not chemotherapy_orders:
        return "data_gap", "chemotherapy_fact_unavailable", None, (), ()
    # 冻结口径（院方状态码表待提供）：取消/撤销/作废医嘱不证明用药，排除后无有效
    # 化疗医嘱即不适用；拟执行医嘱尚未证明实施，资料不足。未列出的状态沿用原行为。
    statuses = [_clean(row.get("order_status")) for row in chemotherapy_orders]
    chemotherapy_orders = tuple(
        row for row, status in zip(chemotherapy_orders, statuses)
        if status not in _CHEMO_ORDER_VOID_STATUSES
    )
    if not chemotherapy_orders:
        return "not_applicable", "chemotherapy_orders_cancelled", None, (), ()
    pending_orders = tuple(
        row for row in chemotherapy_orders
        if _clean(row.get("order_status")) in _CHEMO_ORDER_PENDING_STATUSES
    )
    if pending_orders:
        # 拟执行医嘱尚未证明实施，单独保留未决；其余医嘱照常逐条核对，已可靠确认的
        # 不一致不能被拟执行医嘱掩盖。只有其余医嘱确认不一致时才交付缺陷。
        active_orders = tuple(row for row in chemotherapy_orders if row not in pending_orders)
        if active_orders:
            pending_ids = {id(row) for row in pending_orders}
            status, reason, facts, _active, course_rows = await _typed_chemotherapy_comparison(
                orders=SourceMaterial(orders.state, tuple(row for row in orders.rows if id(row) not in pending_ids)),
                course_records=course_records, llm_client=llm_client, extractions=extractions,
                positive_rows=positive_rows,
            )
            if status not in {"compliant", "non_compliant", "not_applicable", "data_gap"}:
                # 其余医嘱核查的技术失败（模型传输、无效输出等）原样保留状态与原因，
                # 不能被拟执行医嘱改写为临床资料不足。
                return status, reason, facts, chemotherapy_orders, course_rows
            if status == "non_compliant" and isinstance(facts, Mapping):
                facts = {
                    **facts,
                    "order_count": len(chemotherapy_orders),
                    "unresolved_event_count": int(facts.get("unresolved_event_count") or 0) + len(pending_orders),
                    "field_results": {
                        key: "unknown" if value == "matched" else value
                        for key, value in dict(facts["field_results"]).items()
                    },
                }
                return status, reason, facts, chemotherapy_orders, course_rows
        return "data_gap", "chemotherapy_order_not_executed", None, chemotherapy_orders, ()
    if not any(_course_record_text(row) for row in course_records.rows):
        return "data_gap", "chemotherapy_course_record_unavailable", None, (), ()

    field_results = {
        "drug_name": "matched",
        "dose": "matched",
        "route": "matched",
        "time": "matched",
    }
    missing_order_fields: set[str] = set()
    missing_order_event_count = 0
    target_drug_names: list[str] = []
    all_events: list[dict[str, str]] = []
    expected_events: list[dict[str, str]] = []
    for row in chemotherapy_orders:
        event_missing_fields: set[str] = set()
        drug_name = _clean(
            row.get("generic_name") or row.get("drug_name") or row.get("brand_name")
        )
        if drug_name:
            target_drug_names.append(drug_name)
        dose_value = _clean(row.get("single_dose") or row.get("dose"))
        dose_unit = _clean(row.get("single_dose_unit") or row.get("dose_unit"))
        route = _clean(row.get("drug_apply_method") or row.get("administration_route"))
        prescribed = _clean(row.get("prescribed_datetime") or row.get("order_time"))
        carried = _clean(row.get("carried_datetime"))
        # 医嘱缺单位不足以核对剂量，复用既有资料不足合同，不推定不一致。
        if not dose_unit:
            event_missing_fields.add("dose")
        expected_values = {
            "drug_name": drug_name,
            "dose": f"{dose_value}{dose_unit}" if dose_value else "",
            "route": route,
        }
        for field, expected in expected_values.items():
            if not _normalized_comparison_text(expected):
                event_missing_fields.add(field)
        if not (_date_value(carried) or _date_value(prescribed)):
            event_missing_fields.add("time")
        event = {
            "drug_name": drug_name,
            "dose": expected_values["dose"],
            "route": route,
            "prescribed": prescribed,
            "carried": carried,
        }
        all_events.append(event)
        if event_missing_fields:
            missing_order_fields.update(event_missing_fields)
            missing_order_event_count += 1
            continue
        expected_events.append(event)

    unresolved_event_count = 0
    missing_course_event_count = 0
    unknown_time_event_count = 0
    # 来自时间已核实的给药事件，或完整病程中明确停用/未记录的事件的不一致，才是可独立
    # 交付的确定缺陷；时间未知事件的不一致不能单独成立。
    confirmed_mismatch_event_count = 0
    # 由可靠事件确认不一致的字段；未决事件造成的差异不能借此发布为确定缺陷。
    confirmed_fields: set[str] = set()
    selected_course_rows: list[Mapping[str, Any]] = []
    if expected_events:
        # 目标药物身份只给模型药名（不给剂量），由模型逐份病程抽取给药原子事实。
        target_names = list({
            _normalized_comparison_text(name): name for name in reversed(target_drug_names)
        }.values())[::-1]
        target_index = {_normalized_comparison_text(name): index for index, name in enumerate(target_names)}
        candidate_rows = _chemotherapy_candidate_course_rows(
            course_records.rows, chemotherapy_orders=chemotherapy_orders, target_names=target_names,
        )
        documents = [
            CourseDocument(f"c{index}", _course_record_text(row)) for index, row in enumerate(candidate_rows)
        ]
        extraction = await extract_chemotherapy_administrations(documents, target_names, llm_client)
        if extractions is not None:
            extractions.append(extraction)
        if extraction.state != "ready":
            # 沿用本执行器的模型错误原因码约定。
            reason = {"model_invalid_output": "tumor_llm_invalid_output",
                      "model_transport_error": "tumor_llm_failure"}.get(extraction.reason_code, extraction.reason_code)
            return extraction.state, reason, None, chemotherapy_orders, ()
        related_by_target: dict[int, list[tuple[Mapping[str, Any], Any]]] = {}
        for row, document in zip(candidate_rows, documents):
            for fact in extraction.facts.get(document.document_ref, ()):
                related_by_target.setdefault(fact.target_index, []).append((row, fact))
        # 有病程未能完整核查目标药提及时，“没抽到”不能证明病程未记录。
        coverage_incomplete = bool(extraction.uncovered_documents)
        incomplete_events = [event for event in all_events if event not in expected_events]
        claimed_facts: set[int] = set()
        for event in expected_events:
            normalized_drug = _normalized_comparison_text(event["drug_name"])
            related = related_by_target.get(target_index[normalized_drug], [])
            # 有病程未能完整核查时，已抽到的事实也可能不全，不能据此确认一致或缺失。
            if coverage_incomplete or any(fact.action == "unknown" for _, fact in related):
                unresolved_event_count += 1
                continue
            administered = [(row, fact) for row, fact in related if fact.action == "administered"]
            planned = [(row, fact) for row, fact in related if fact.action == "planned"]
            withheld = [(row, fact) for row, fact in related if fact.action == "withheld"]
            if not administered:
                if withheld:
                    # 病程明确未给/停用而医嘱为执行：记录与医嘱不一致。
                    field_results["drug_name"] = "mismatched"
                    confirmed_mismatch_event_count += 1
                    confirmed_fields.add("drug_name")
                    selected_course_rows.extend(row for row, _ in withheld)
                elif planned:
                    # 仅计划不能证明已实施，也不能断言未记录。
                    unresolved_event_count += 1
                elif not course_records.permits_absence:
                    unresolved_event_count += 1
                else:
                    missing_course_event_count += 1
                    field_results["drug_name"] = "mismatched"
                    confirmed_fields.add("drug_name")
                continue
            administered_rows = {id(row) for row, _ in administered}
            administered_doses = {_compact_dose(fact.dose_quote) for _, fact in administered}
            if any(
                id(row) in administered_rows and fact.dose_quote
                and _compact_dose(fact.dose_quote) not in administered_doses
                for row, fact in planned
            ):
                # 同篇既有实际给药又有不同剂量的计划改量：医嘱可能对应任一方案，归属不明。
                unresolved_event_count += 1
                continue
            timed = [
                (row, fact) for row, fact in administered
                if _chemotherapy_fact_time_state_for_event(event, row, fact) == "matched"
            ]
            if len(timed) == 1:
                row, fact = timed[0]
            elif len(timed) > 1 or len(administered) > 1:
                unresolved_event_count += 1
                continue
            else:
                row, fact = administered[0]
            if id(fact) in claimed_facts:
                unresolved_event_count += 1
                continue
            # 缺字段医嘱若同药或药名不明，只有该次给药的临床日期能将其排除为归属。
            fact_date = _chemotherapy_fact_date(row, fact)
            if any(
                (not _normalized_comparison_text(other["drug_name"])
                 or _normalized_comparison_text(other["drug_name"]) == normalized_drug)
                and not (
                    fact_date is not None
                    and (other_date := _date_value(other["prescribed"])) is not None
                    and fact_date != other_date
                )
                for other in incomplete_events
            ):
                unresolved_event_count += 1
                continue
            claimed_facts.add(id(fact))
            selected_course_rows.append(row)
            event_fields: dict[str, str] = {}
            # 片段已保证至多一个剂量；在整条片段上沿用既有剂量边界规则（d1、分母、千分位等）。
            if not fact.dose_quote or not _chemotherapy_dose_matches(event["dose"], fact.quote):
                event_fields["dose"] = (
                    "unknown" if fact.dose_quote
                    and _chemotherapy_dose_unit_unconfirmed(event["dose"], fact.quote) else "mismatched"
                )
                field_results["dose"] = (
                    "unknown" if event_fields["dose"] == "unknown"
                    and field_results["dose"] != "mismatched" else "mismatched"
                )
            if not _chemotherapy_route_matches(event["route"], fact.route_quote or fact.quote):
                event_fields["route"] = "mismatched"
                field_results["route"] = "mismatched"
            # H05：仅在医嘱用药事实（药名、剂量、用法）一致时，才允许“今日/当日”受控结合无冲突同日 submit_datetime 定位日期
            order_facts_consistent = "mismatched" not in event_fields.values() and "unknown" not in event_fields.values()
            time_state = _chemotherapy_fact_time_state_for_event(
                event,
                row,
                fact,
                allow_submit_same_day=order_facts_consistent,
            )
            # 只声明已唯一归属且原文明确记录的不一致；缺引用不能算正面证明。
            if positive_rows is not None and (
                time_state == "mismatched" or (time_state == "matched" and (
                    (bool(fact.dose_quote) and event_fields.get("dose") == "mismatched")
                    or (bool(fact.route_quote) and event_fields.get("route") == "mismatched")
                ))
            ):
                positive_rows.append(row)
            if time_state == "unknown":
                unknown_time_event_count += 1
            elif time_state == "mismatched" or "mismatched" in event_fields.values():
                # 本次给药时间已核实（或时间本身不一致）的事件，其不一致可独立成立。
                confirmed_mismatch_event_count += 1
                confirmed_fields.update(key for key, value in event_fields.items() if value == "mismatched")
                if time_state == "mismatched":
                    confirmed_fields.add("time")
            if time_state == "mismatched" or (
                time_state == "unknown" and field_results["time"] != "mismatched"
            ):
                field_results["time"] = time_state

    if missing_order_event_count or unresolved_event_count or missing_course_event_count:
        # 汇总未能核对的事件：未知不能冒充匹配，也不能覆盖已确认的不一致。
        field_results = {
            key: "unknown" if value == "matched" else value
            for key, value in field_results.items()
        }

    facts = {
        "verification_kind": "chemotherapy_order_course_comparison",
        "order_count": len(chemotherapy_orders),
        "field_results": field_results,
        "missing_order_fields": sorted(missing_order_fields),
        "missing_order_event_count": missing_order_event_count,
        "unresolved_event_count": unresolved_event_count,
        "missing_course_event_count": missing_course_event_count,
        "unknown_time_event_count": unknown_time_event_count,
        # 显式零表示已逐事件核查但没有可靠缺陷；缺少此计数的历史事实仍按旧合同读取。
        "confirmed_mismatch_event_count": confirmed_mismatch_event_count,
    }
    independent_mismatch_proven = bool(confirmed_mismatch_event_count or missing_course_event_count)
    if missing_order_event_count or (
        independent_mismatch_proven and (unresolved_event_count or unknown_time_event_count)
    ):
        # 缺字段分支也只保留可靠事件确认的不一致；未决差异不能进入确定缺陷文案。
        field_results = {
            key: "unknown" if value == "mismatched" and key not in confirmed_fields else value
            for key, value in field_results.items()
        }
        facts["field_results"] = field_results
    if missing_order_fields:
        # 完整独立事件已确认的不一致不能被另一事件的字段缺口掩盖。
        return (
            "non_compliant" if independent_mismatch_proven else "data_gap",
            "chemotherapy_record_mismatch" if independent_mismatch_proven else "chemotherapy_order_fields_missing",
            facts,
            chemotherapy_orders,
            tuple(selected_course_rows),
        )
    if unresolved_event_count and not independent_mismatch_proven:
        return (
            "data_gap",
            "chemotherapy_event_association_ambiguous",
            facts,
            chemotherapy_orders,
            tuple(selected_course_rows),
        )
    if field_results["dose"] == "unknown" and "mismatched" not in field_results.values():
        return (
            "data_gap",
            "chemotherapy_dose_unit_unconfirmed",
            facts,
            chemotherapy_orders,
            tuple(selected_course_rows),
        )
    if not independent_mismatch_proven and (unknown_time_event_count or (
        not missing_course_event_count
        and any(value == "unknown" for value in field_results.values())
    )):
        return (
            "data_gap",
            "chemotherapy_time_unavailable",
            facts,
            chemotherapy_orders,
            tuple(selected_course_rows),
        )
    if any(value == "mismatched" for value in field_results.values()):
        return (
            "non_compliant",
            "chemotherapy_record_mismatch",
            facts,
            chemotherapy_orders,
            tuple(selected_course_rows),
        )
    return (
        "compliant",
        "chemotherapy_record_matches_order",
        facts,
        chemotherapy_orders,
        tuple(selected_course_rows),
    )


def _is_future_discharge_treatment_clause(clause: str) -> bool:
    """历史语境中的继续/建议不证明未来计划，明确出院后语境可重新起算。"""

    if not _DISCHARGE_PLAN_FUTURE_PATTERN.search(clause):
        return False
    history_pattern = re.compile(
        r"既往|此前|曾经|曾予|曾行|入院后|住院期间|住院中|住院后|本次住院|已完成|已结束"
    )
    future_scope_pattern = re.compile(r"出院后|离院后|后续|下次")
    for treatment in _DISCHARGE_PLAN_TREATMENT_PATTERN.finditer(clause):
        prefix = clause[: treatment.start()]
        history_positions = [item.start() for item in history_pattern.finditer(prefix)]
        future_positions = [item.start() for item in future_scope_pattern.finditer(prefix)]
        if not history_positions or (
            future_positions and future_positions[-1] > history_positions[-1]
        ):
            return True
    return False


def _is_future_discharge_follow_up_clause(clause: str) -> bool:
    """随访须有未来安排，否定和既往事实不能单独证明出院后计划。"""
    if (_DISCHARGE_PLAN_CONDITIONAL_PATTERN.search(clause)
            or not _DISCHARGE_PLAN_FUTURE_PATTERN.search(clause)):
        return False
    # 转折开始新谓词域；并列的“及/和”继续继承同一否定。
    scope_boundary = re.compile(r"[，,]|但是|但|然而|不过|而")
    negative_prefix = re.compile(
        r"(?:未|没有|暂无|无|不|取消|拒绝)"
        # 允许专科、疾病、频率等宾语修饰，不逐项枚举；不跨独立动作。
        r"(?:(?!已|现已|现行|仍|住院|请示|签署).)*$"
    )
    negative_suffix = re.compile(r"^\s*(?:计划|安排)?(?:尚未|未|没有|暂无|取消)")
    history = re.compile(r"既往|此前|曾经|曾|入院后|住院期间|住院中|住院后|本次住院|已完成|已结束")
    future_scope = re.compile(r"出院后|离院后|后续|下次")
    for follow_up in _DISCHARGE_PLAN_FOLLOW_UP_PATTERN.finditer(clause):
        boundaries = tuple(scope_boundary.finditer(clause))
        start = max((item.end() for item in boundaries if item.end() <= follow_up.start()), default=0)
        end = min((item.start() for item in boundaries if item.start() >= follow_up.end()), default=len(clause))
        if (negative_prefix.search(clause[start:follow_up.start()])
                or negative_suffix.search(clause[follow_up.end():end])):
            continue
        prefix = clause[:follow_up.start()]
        histories = [item.start() for item in history.finditer(prefix)]
        futures = [item.start() for item in future_scope.finditer(prefix)]
        if not histories or (futures and futures[-1] > histories[-1]):
            return True
    return False


def _legacy_discharge_plan_outcome(
    material: SourceMaterial,
) -> tuple[str, str, Mapping[str, Any], tuple[Mapping[str, Any], ...]]:
    clauses: list[str] = []
    explicit_missing_rows: list[Mapping[str, Any]] = []
    for row in material.rows:
        for clause in _CLINICAL_CLAUSE_SEPARATOR.split(_row_text(row)):
            item = _clean(clause)
            if _DISCHARGE_PLAN_EXPLICITLY_MISSING_PATTERN.fullmatch(item):
                explicit_missing_rows.append(row)
            elif item:
                clauses.append(item)
    future_plan = bool(explicit_missing_rows) or any(
        _DISCHARGE_PLAN_FUTURE_PATTERN.search(item) for item in clauses
    )
    treatment_plan_clauses = tuple(
        item
        for item in clauses
        if _is_future_discharge_treatment_clause(item)
        and not _DISCHARGE_PLAN_NEGATIVE_TREATMENT_PATTERN.search(item)
        and not _DISCHARGE_PLAN_PENDING_TREATMENT_PATTERN.search(item)
    )
    treatment_plan = bool(treatment_plan_clauses)
    follow_up_plan = any(
        _is_future_discharge_follow_up_clause(item)
        for item in clauses
    )
    return _discharge_plan_outcome(treatment_plan, follow_up_plan, future_plan, tuple(explicit_missing_rows))


def _discharge_plan_outcome(treatment_plan: bool, follow_up_plan: bool, future_plan: bool,
                            explicit_missing_rows: tuple[Mapping[str, Any], ...]):
    compliant = treatment_plan or follow_up_plan
    return (
        "compliant" if compliant else "non_compliant",
        "malignant_discharge_plan_recorded"
        if compliant
        else "malignant_discharge_plan_missing",
        {
            "verification_kind": "malignant_discharge_plan_check",
            "malignant_diagnosis_present": True,
            "plan_items": {
                "future_plan": future_plan,
                "tumor_treatment": treatment_plan,
                "follow_up": follow_up_plan,
            },
            "requirement_met": compliant,
        },
        () if compliant else tuple(explicit_missing_rows),
    )


@budget_guarded_executor
async def execute_luxian_0609_native_tumor_pathology_rules(
    *,
    rule_ids: Sequence[str],
    wrapper_rules: Sequence[Mapping[str, Any]],
    evidence_payload: Mapping[str, Any] | None,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    source_schema: str | None,
    llm_client: TumorPathologyLLMClient | None,
    evidence_snapshot: Luxian0609EvidenceSnapshot | None = None,
    evidence_materials: Luxian0609EvidenceMaterialStore | None = None,
    decision_rule_ids: Sequence[str] = (),
    malignancy_resolver: MalignancyFactResolver | None = None,
) -> NativeTumorPathologyExecutionResult:
    """按客户目录顺序逐条隔离执行；单一规则异常绝不连带污染同族其他规则。"""

    requested = tuple(dict.fromkeys(
        str(rule_id or "").strip().upper()
        for rule_id in rule_ids
        if str(rule_id or "").strip()
    ))
    selected = tuple(
        rule_id for rule_id in requested
        if rule_id in EXECUTABLE_TUMOR_PATHOLOGY_RULE_IDS
    )
    typed_requested = {
        str(rule_id or "").strip().upper() for rule_id in decision_rule_ids
    }
    if (
        not typed_requested.issubset(_TYPED_DECISION_RULE_IDS)
        or not typed_requested.issubset(set(selected))
    ):
        raise ValueError("unsupported typed tumor pathology rule scope")
    if typed_requested and (
        type(evidence_snapshot) is not Luxian0609EvidenceSnapshot
        or type(evidence_materials) is not Luxian0609EvidenceMaterialStore
        or evidence_materials.snapshot_hash != evidence_snapshot.snapshot_hash
    ):
        raise ValueError("typed tumor pathology rules require one evidence session")
    if not selected:
        return NativeTumorPathologyExecutionResult((), ())

    from ..llm_token_budget import is_budget_error

    shared_malignancy = malignancy_resolver or MalignancyFactResolver(llm_client)
    shared_cache: dict[str, SourceMaterial] = {}
    shared_typed_cache: dict[str, SourceMaterial] = {}

    sample_no_pathology = False
    sample_pathology_truncated = False
    sample_pathology_privacy_blocked = False
    llm_call_count = prompt_tokens = completion_tokens = total_tokens = 0
    api_time = 0.0
    pathology_absence_rules = [
        r for r in ("LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03") if r in selected
    ]
    for _rid in pathology_absence_rules:
        absence_resolution = await resolve_sample_without_pathology_trigger(
            snapshot=evidence_snapshot,
            materials=evidence_materials,
            llm_client=llm_client,
        )
        sample_no_pathology = absence_resolution.confirmed_absent
        sample_pathology_truncated = (
            sample_pathology_truncated or absence_resolution.has_truncated_narrative
        )
        sample_pathology_privacy_blocked = (
            sample_pathology_privacy_blocked or absence_resolution.privacy_blocked
        )
        llm_call_count += absence_resolution.llm_call_count
        prompt_tokens += absence_resolution.prompt_tokens
        completion_tokens += absence_resolution.completion_tokens
        total_tokens += absence_resolution.total_tokens
        api_time += absence_resolution.api_time
        if absence_resolution.privacy_blocked:
            break
        if (
            not absence_resolution.from_cache
            and not absence_resolution.cache_stored
            and absence_resolution.llm_call_count > 0
        ):
            break

    all_results: list[dict[str, Any]] = []
    all_decisions: list[RuleDecision] = []
    all_display_facts: list[tuple[str, Mapping[str, Any]]] = []
    for single_rule_id in selected:
        single_typed = (single_rule_id,) if single_rule_id in typed_requested else ()
        try:
            sub = await _execute_single_tumor_pathology_rule(
                rule_id=single_rule_id,
                wrapper_rules=wrapper_rules,
                evidence_payload=evidence_payload,
                institute_id=institute_id,
                patient_id=patient_id,
                visit_id=visit_id,
                source_schema=source_schema,
                llm_client=llm_client,
                evidence_snapshot=evidence_snapshot,
                evidence_materials=evidence_materials,
                decision_rule_ids=single_typed,
                shared_malignancy=shared_malignancy,
                cache=shared_cache,
                typed_cache=shared_typed_cache,
                sample_no_pathology=sample_no_pathology,
                sample_pathology_truncated=sample_pathology_truncated,
                sample_pathology_privacy_blocked=sample_pathology_privacy_blocked,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            if is_budget_error(error):
                raise
            if is_luxian_0609_privacy_block(error):
                reason_code = "privacy_guard_blocked"
                logger.warning(
                    "LX0609 肿瘤病理单规则隐私拦截: rule_id=%s",
                    single_rule_id,
                )
            else:
                reason_code = "executor_exception"
                logger.exception(
                    "LX0609 肿瘤病理单规则执行异常（已隔离）: rule_id=%s",
                    single_rule_id,
                )
            outcome = _TumorRuleOutcome(
                rule_id=single_rule_id,
                status="technical_error",
                reason_code=reason_code,
                executor_type="program",
            )
            if single_rule_id in typed_requested:
                assert evidence_snapshot is not None
                all_decisions.append(
                    _typed_decision_from_outcome(
                        outcome=outcome,
                        snapshot=evidence_snapshot,
                    )
                )
            else:
                all_results.append(
                    _result(
                        outcome.rule_id,
                        outcome.status,
                        outcome.reason_code,
                        executor_type=outcome.executor_type,
                    )
                )
            continue
        all_results.extend(sub.results)
        all_decisions.extend(sub.decisions)
        all_display_facts.extend(sub.customer_display_facts)
        llm_call_count += sub.llm_call_count
        prompt_tokens += sub.prompt_tokens
        completion_tokens += sub.completion_tokens
        total_tokens += sub.total_tokens
        api_time += sub.api_time

    return NativeTumorPathologyExecutionResult(
        results=tuple(all_results),
        planned_rule_ids=selected,
        decisions=tuple(all_decisions),
        customer_display_facts=tuple(all_display_facts),
        llm_call_count=llm_call_count,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        api_time=api_time,
    )


async def _execute_single_tumor_pathology_rule(
    *,
    rule_id: str,
    wrapper_rules: Sequence[Mapping[str, Any]],
    evidence_payload: Mapping[str, Any] | None,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    source_schema: str | None,
    llm_client: TumorPathologyLLMClient | None,
    evidence_snapshot: Luxian0609EvidenceSnapshot | None,
    evidence_materials: Luxian0609EvidenceMaterialStore | None,
    decision_rule_ids: Sequence[str],
    shared_malignancy: MalignancyFactResolver,
    cache: dict[str, SourceMaterial],
    typed_cache: dict[str, SourceMaterial],
    sample_no_pathology: bool,
    sample_pathology_truncated: bool,
    sample_pathology_privacy_blocked: bool,
) -> NativeTumorPathologyExecutionResult:
    selected = (rule_id,)
    typed_requested = set(decision_rule_ids)

    documents = _documents(evidence_payload)
    facts = _timeline_facts(evidence_payload)

    def source(source_key: str) -> SourceMaterial:
        if source_key not in cache:
            cache[source_key] = _load_source(
                documents=documents,
                source_key=source_key,
                institute_id=institute_id,
                patient_id=patient_id,
                visit_id=visit_id,
                source_schema=source_schema,
                evidence_snapshot=evidence_snapshot,
                evidence_materials=evidence_materials,
            )
        return cache[source_key]

    def typed_source(source_key: str) -> SourceMaterial:
        if source_key not in typed_cache:
            assert evidence_snapshot is not None
            assert evidence_materials is not None
            typed_cache[source_key] = _load_typed_source(
                source_key=source_key,
                evidence_snapshot=evidence_snapshot,
                evidence_materials=evidence_materials,
            )
        return typed_cache[source_key]

    def typed_document_refs(
        *selected: tuple[str, Sequence[Mapping[str, Any]]],
    ) -> tuple[str, ...]:
        """将执行器实际采用的材料行转换为同一会话已验证的文书引用。"""

        if evidence_snapshot is None or evidence_materials is None:
            return ()
        refs: list[str] = []
        for source_key, selected_rows in selected:
            target_rows = {
                id(
                    row.get("_source_material_row")
                    if isinstance(row.get("_source_material_row"), Mapping)
                    else row
                )
                for row in selected_rows
            }
            if not target_rows:
                continue
            try:
                document_rows = evidence_materials.document_rows(
                    source_key,
                    snapshot=evidence_snapshot,
                )
            except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, ValueError):
                continue
            refs.extend(
                document_ref
                for document_ref, row in document_rows
                if id(row) in target_rows
            )
        return tuple(dict.fromkeys(refs))

    def typed_context_document_refs(
        source_keys: Sequence[str],
        materials: Mapping[str, SourceMaterial],
    ) -> tuple[str, ...]:
        """语义执行失败时保留真实送模上下文，不以来源级快照引用替代。"""

        return typed_document_refs(
            *( (source_key, materials[source_key].rows) for source_key in source_keys )
        )

    wrappers_by_id = {
        str(wrapper.get("rule_id") or wrapper.get("rule_code") or "")
        .strip()
        .upper(): wrapper
        for wrapper in wrapper_rules
        if isinstance(wrapper, Mapping)
    }
    results: list[dict[str, Any]] = []
    decisions: list[RuleDecision] = []
    customer_display_facts: list[tuple[str, Mapping[str, Any]]] = []

    def emit_outcome(
        rule_id: str,
        status: str,
        reason_code: str,
        *,
        executor_type: str,
        display_facts: Mapping[str, Any] | None = None,
        fact_refs: Sequence[str] = (),
        positive_document_refs: Sequence[str] = (),
        affirmative_applicability: bool = False,
    ) -> None:
        if status == "technical_error":
            # 诊断日志：只记规则、原因码、是否类型化与出错代码行，不含病历或模型内容。
            logger.warning(
                "LX0609 肿瘤病理族技术错误: rule_id=%s reason_code=%s typed=%s call_line=%s",
                rule_id, reason_code, rule_id in typed_requested, sys._getframe(1).f_lineno,
            )
        outcome = _TumorRuleOutcome(
            rule_id=rule_id,
            status=status,
            reason_code=reason_code,
            executor_type=executor_type,
            fact_refs=tuple(dict.fromkeys(fact_refs)),
            positive_document_refs=tuple(dict.fromkeys(positive_document_refs)),
            affirmative_applicability=affirmative_applicability,
        )
        if rule_id in typed_requested:
            assert evidence_snapshot is not None
            decisions.append(
                _typed_decision_from_outcome(
                    outcome=outcome,
                    snapshot=evidence_snapshot,
                )
            )
            if display_facts is not None:
                customer_display_facts.append((rule_id, display_facts))
        else:
            results.append(
                _result(
                    outcome.rule_id,
                    outcome.status,
                    outcome.reason_code,
                    executor_type=outcome.executor_type,
                )
            )
    llm_call_count = prompt_tokens = completion_tokens = total_tokens = 0
    api_time = 0.0

    for rule_id in selected:
        typed_rule = rule_id in typed_requested
        source_for_rule = typed_source if typed_rule else source
        facts_for_rule = () if typed_rule else facts
        context_sources: tuple[str, ...]
        if rule_id == PATHOLOGY_REPORT_COMPLETENESS_RULE_ID:
            # 新完整性规则只使用同一会话材料；不依赖恶性诊断、旧 payload
            # 或限8行的旧入口，也不能把申请记录视为已执行检查。
            session_available = (
                evidence_snapshot is not None
                and evidence_materials is not None
                and evidence_materials.snapshot_hash == evidence_snapshot.snapshot_hash
            )
            materials = {
                key: typed_source(key) if session_available else SourceMaterial("unavailable")
                for key in PATHOLOGY_COMPLETENESS_SOURCES
            }
            completeness = {
                item.source_key: item.completeness.value
                for item in evidence_snapshot.observations
                if item.source_key in PATHOLOGY_COMPLETENESS_SOURCES
            } if session_available else {}
            try:
                substance_result = await verify_pathology_reports_substance(
                    report_rows=materials["pathology_exam_report"].rows,
                    llm_client=llm_client,
                    evidence_materials=evidence_materials if session_available else None,
                    snapshot_hash=evidence_snapshot.snapshot_hash if session_available else "",
                )
            except Exception as error:  # noqa: BLE001
                if is_luxian_0609_privacy_block(error):
                    emit_outcome(
                        rule_id,
                        "technical_error",
                        "privacy_guard_blocked",
                        executor_type="llm",
                    )
                    continue
                raise
            llm_call_count += substance_result.llm_call_count
            prompt_tokens += substance_result.prompt_tokens
            completion_tokens += substance_result.completion_tokens
            total_tokens += substance_result.total_tokens
            api_time += substance_result.api_time
            eval_time_for_06_02_01 = None
            if evidence_snapshot is not None:
                eval_time_for_06_02_01 = _pathology_link_time(evidence_snapshot.created_at)
            outcome = evaluate_pathology_report_completeness(
                master_rows=materials["pathology_exam_master"].rows,
                report_rows=materials["pathology_exam_report"].rows,
                source_states={key: material.state for key, material in materials.items()},
                source_completeness=completeness,
                observed_only=material_review_active() and not sample_no_pathology,
                report_verdicts=substance_result.verdicts,
                document_refs=lambda key, rows: typed_document_refs((key, rows)),
                evaluation_time=eval_time_for_06_02_01,
            )
            status_060201 = outcome.status
            reason_060201 = outcome.reason_code
            refs_060201 = outcome.fact_refs
            aff_060201 = False
            if (
                status_060201 == "data_gap"
                and reason_060201 == "source_empty"
                and sample_pathology_privacy_blocked
            ):
                status_060201 = "technical_error"
                reason_060201 = "privacy_guard_blocked"
            elif (
                status_060201 == "data_gap"
                and reason_060201 == "source_empty"
                and sample_pathology_truncated
            ):
                reason_060201 = "source_truncated"
            if (
                status_060201 == "not_applicable"
                and sample_no_pathology
                and not refs_060201
            ):
                aff_refs = collect_pathology_affirmative_refs(
                    evidence_snapshot, evidence_materials
                )
                if aff_refs:
                    refs_060201 = aff_refs
                    aff_060201 = True
                elif (
                    material_review_active()
                    and evidence_materials is not None
                    and not all(
                        evidence_materials.permits_absence(k)
                        for k in PATHOLOGY_COMPLETENESS_SOURCES
                    )
                ):
                    status_060201 = "data_gap"
                    reason_060201 = "source_empty"
            emit_outcome(
                rule_id,
                status_060201,
                reason_060201,
                executor_type="llm"
                if (substance_result.llm_call_count or substance_result.from_cache)
                else "program",
                display_facts=outcome.display_facts if status_060201 == outcome.status else None,
                fact_refs=refs_060201,
                affirmative_applicability=aff_060201,
            )
            continue
        if rule_id in {"LX0609-06-02-03", "LX0609-06-02-02"}:
            master = source_for_rule("pathology_exam_master")
            report = source_for_rule("pathology_exam_report")
            if rule_id in typed_requested and any(
                material.state == "error" for material in (master, report)
            ):
                emit_outcome(
                    rule_id,
                    "technical_error",
                    "source_query_error",
                    executor_type="program",
                )
                continue
            if rule_id in typed_requested and any(
                material.state in {"unavailable", "truncated"}
                for material in (master, report)
            ):
                emit_outcome(
                    rule_id,
                    "data_gap",
                    "pathology_source_unavailable",
                    executor_type="program",
                )
                continue
            pathology_present = master.state == "present" or report.state == "present"
            if not pathology_present:
                if typed_rule and material_review_active() and not sample_no_pathology and master.state == report.state == "empty":
                    if sample_pathology_privacy_blocked:
                        emit_outcome(
                            rule_id,
                            "technical_error",
                            "privacy_guard_blocked",
                            executor_type="program",
                        )
                        continue
                    emit_outcome(
                        rule_id,
                        "data_gap",
                        "source_truncated" if sample_pathology_truncated else "source_empty",
                        executor_type="program",
                    )
                    continue
                source_failed = any(
                    material.state in {"unavailable", "error", "truncated"}
                    for material in (master, report)
                )
                if not source_failed and sample_no_pathology and typed_rule:
                    aff_refs = collect_pathology_affirmative_refs(
                        evidence_snapshot, evidence_materials
                    )
                    if aff_refs:
                        emit_outcome(
                            rule_id,
                            "not_applicable",
                            "pathology_fact_absent",
                            executor_type="program",
                            fact_refs=aff_refs,
                            affirmative_applicability=True,
                        )
                        continue
                    if (
                        material_review_active()
                        and evidence_materials is not None
                        and not all(
                            evidence_materials.permits_absence(k)
                            for k in ("pathology_exam_master", "pathology_exam_report")
                        )
                    ):
                        emit_outcome(
                            rule_id,
                            "data_gap",
                            "source_empty",
                            executor_type="program",
                        )
                        continue
                emit_outcome(
                    rule_id,
                    "data_gap" if source_failed else "not_applicable",
                    "pathology_source_unavailable"
                    if source_failed
                    else "pathology_fact_absent",
                    executor_type="program",
                )
                continue
            requires_complete_pathology_result = rule_id == "LX0609-06-02-03" or (
                rule_id == "LX0609-06-02-02" and typed_rule
            )
            complete_pathology_report_row = (
                _complete_pathology_result_row(report)
                if requires_complete_pathology_result
                else None
            )
            if (
                requires_complete_pathology_result
                and complete_pathology_report_row is None
            ):
                emit_outcome(
                    rule_id,
                    "data_gap",
                    "pathology_final_result_or_report_time_unavailable",
                    executor_type="program",
                    display_facts=_pathology_report_gap_display_facts(report),
                    fact_refs=(
                        typed_document_refs(("pathology_exam_report", report.rows))
                        if typed_rule
                        else ()
                    ),
                )
                continue
            target_context_sources = (
                _PATHOLOGY_RESULT_TARGET_SOURCES
                if typed_rule and rule_id == "LX0609-06-02-03"
                else _LX019_PATHOLOGY_TARGET_SOURCES
                if rule_id == "LX0609-06-02-02"
                else _PATHOLOGY_TARGET_SOURCES
            )
            context_sources = (*_PATHOLOGY_SOURCES, *target_context_sources)
        else:
            diagnosis = source_for_rule("diagnosis")
            if typed_rule and rule_id == "LX0609-05-02-01":
                chemotherapy_orders = source_for_rule("inpat_drug_order")
                # 一般病程可由查房记录承载。保留原行身份，不能将查房文书改名为日常病程。
                daily = source_for_rule("daily_course_record")
                senior = source_for_rule("senior_course_record")
                course_rows = medication_course_rows(daily.rows, senior.rows)
                course_state = next(
                    (state for state in ("error", "truncated", "unavailable") if state in (daily.state, senior.state)),
                    "empty",
                )
                course_records = SourceMaterial(
                    "present" if course_rows else course_state,
                    course_rows,
                    not material_review_active()
                    and all(item.state in {"present", "empty"} and item.permits_absence for item in (daily, senior))
                    and len(course_rows) == len(daily.rows) + len(senior.rows),
                )
                if chemotherapy_orders.state == "error":
                    emit_outcome(
                        rule_id,
                        "technical_error",
                        "source_query_error",
                        executor_type="program",
                    )
                    continue
                if (
                    (chemotherapy_orders.state == "empty" and not material_review_active())
                    or (
                        chemotherapy_orders.state == "present"
                        and not _typed_chemotherapy_orders(chemotherapy_orders)
                    )
                ):
                    # #11 B（用户确认口径）：按院方正式化疗药品目录及化疗方案核对，
                    # 普通非抗肿瘤药物（即使 drug_type 为空/其他/未知）不阻断 NA；
                    # 宽泛抗肿瘤药缺乏院方正式目录依据时明确标 applicability_source_gap（适用性证据不足）。
                    from .chemotherapy_administration_facts import classify_chemotherapy_order_eligibility

                    if material_review_active():
                        rows = chemotherapy_orders.rows
                        refs = typed_document_refs(("inpat_drug_order", rows))
                        if not rows:
                            emit_outcome(
                                rule_id, "data_gap", "source_empty",
                                executor_type="program", fact_refs=refs,
                            )
                            continue
                        catalog_res = classify_chemotherapy_order_eligibility(rows)
                        if catalog_res.state == "applicability_evidence_insufficient":
                            emit_outcome(
                                rule_id, "data_gap", "applicability_source_gap",
                                executor_type="program",
                                fact_refs=typed_document_refs(("inpat_drug_order", catalog_res.unconfirmed_catalog_orders)),
                            )
                            continue
                        invalid = len(refs) != len(rows) or any(
                            not _clean(row.get("generic_name") or row.get("brand_name") or row.get("drug_name") or row.get("order_name"))
                            or document_validity_issue(row)
                            for row in rows
                        )
                        if len(refs) > _MAX_FACT_REFS:
                            source_refs = tuple(
                                obs.snapshot_ref.removeprefix("sha256:")
                                for obs in evidence_snapshot.observations
                                if obs.source_key == "inpat_drug_order"
                                and obs.record_count == len(rows)
                            )
                            invalid = invalid or len(source_refs) != 1
                            refs = (*source_refs, min(refs)) if not invalid else source_refs
                        if invalid:
                            emit_outcome(rule_id, "data_gap", "required_field_missing",
                                         executor_type="program", fact_refs=refs)
                            continue
                        emit_outcome(rule_id, "not_applicable", "chemotherapy_event_absent",
                                     executor_type="program", fact_refs=refs, affirmative_applicability=True)
                        continue
                    catalog_res = classify_chemotherapy_order_eligibility(chemotherapy_orders.rows)
                    if catalog_res.state == "applicability_evidence_insufficient":
                        emit_outcome(
                            rule_id, "data_gap", "applicability_source_gap",
                            executor_type="program",
                        )
                        continue
                    emit_outcome(
                        rule_id,
                        "not_applicable",
                        "chemotherapy_event_absent",
                        executor_type="program",
                    )
                    continue
                discharge_record = source_for_rule("discharge_record")
                stage = _discharge_stage(
                    source_for_rule("inpat_registration.discharge_horizon"),
                    discharge_record,
                )
                if stage == "technical_error":
                    emit_outcome(
                        rule_id,
                        "technical_error",
                        "source_query_error",
                        executor_type="program",
                    )
                    continue
                if stage == "unknown":
                    emit_outcome(
                        rule_id,
                        "data_gap",
                        "source_empty"
                        if chemotherapy_orders.state == "empty" and material_review_active()
                        else "discharge_stage_unavailable",
                        executor_type="program",
                    )
                    continue
                malignancy = await shared_malignancy.resolve(
                    _malignancy_sources(source_for_rule, visit_stage=stage)
                )
                usage = shared_malignancy.claim_usage(malignancy)
                llm_call_count += usage.llm_call_count
                prompt_tokens += usage.prompt_tokens
                completion_tokens += usage.completion_tokens
                total_tokens += usage.total_tokens
                api_time += usage.api_time
                # H06（08-01-04）：当结构化诊断表均为空且未能确诊恶性时，允许从完整有效出院记录正文
                # 提取显式出院诊断回退交由 malignancy_fact 核验（绝不把疑诊待排判为确诊恶性，保留 S05 复核）。
                if (
                    malignancy.state == "unknown"
                    and not source_for_rule("diagnosis").rows
                    and not source_for_rule("discharge_record_diagnosis").rows
                    and discharge_record.state == "present"
                    and discharge_record.rows
                    and not _has_explicit_malignancy_suspicion(
                        discharge_material=discharge_record,
                        uncertain_rows=(),
                    )
                ):
                    fallback_diag_rows = _extract_discharge_record_fallback_diagnosis_rows(
                        discharge_record
                    )
                    if fallback_diag_rows and not any(
                        _DISCHARGE_DIAG_SUSPICION_RE.search(_clean(r.get("diagnosis_name")))
                        for r in fallback_diag_rows
                    ):
                        fallback_sources = (
                            MalignancySource(
                                "discharge_record_diagnosis",
                                "present",
                                fallback_diag_rows,
                                required_for_absence=False,
                            ),
                        )
                        fallback_malignancy = await shared_malignancy.resolve(fallback_sources)
                        fb_usage = shared_malignancy.claim_usage(fallback_malignancy)
                        llm_call_count += fb_usage.llm_call_count
                        prompt_tokens += fb_usage.prompt_tokens
                        completion_tokens += fb_usage.completion_tokens
                        total_tokens += fb_usage.total_tokens
                        api_time += fb_usage.api_time
                        if fallback_malignancy.state in {"confirmed", "technical_error"}:
                            malignancy = fallback_malignancy
                if chemotherapy_orders.state == "empty" and material_review_active():
                    if malignancy.state == "technical_error":
                        emit_outcome(
                            rule_id,
                            "technical_error",
                            malignancy.reason_code,
                            executor_type="program",
                        )
                        continue
                    if malignancy.state == "absent":
                        reviewed = _malignancy_sources(source_for_rule, visit_stage=stage)
                        refs = typed_document_refs(*((s.source_key, s.rows) for s in reviewed))
                        if (
                            reviewed
                            and reviewed[0].rows
                            and len(refs) == sum(len(s.rows) for s in reviewed)
                            and not any(
                                document_validity_issue(row)
                                for s in reviewed
                                for row in s.rows
                            )
                        ):
                            emit_outcome(
                                rule_id,
                                "not_applicable",
                                "malignant_diagnosis_absent",
                                executor_type="program",
                                fact_refs=refs,
                                affirmative_applicability=True,
                            )
                            continue
                    emit_outcome(
                        rule_id,
                        "data_gap",
                        "source_empty",
                        executor_type="program",
                    )
                    continue
                if chemotherapy_orders.state in {"unavailable", "truncated"}:
                    status = (
                        "not_applicable"
                        if malignancy.state == "absent"
                        else "data_gap"
                    )
                    emit_outcome(
                        rule_id,
                        status,
                        "chemotherapy_event_absent"
                        if status == "not_applicable"
                        else "chemotherapy_source_unavailable",
                        executor_type="program",
                    )
                    continue
                if malignancy.state == "technical_error":
                    emit_outcome(
                        rule_id,
                        "technical_error",
                        malignancy.reason_code,
                        executor_type="program",
                    )
                    continue
                if malignancy.state != "confirmed":
                    emit_outcome(
                        rule_id,
                        "data_gap",
                        "malignancy_evidence_conflict"
                        if malignancy.state == "absent"
                        else malignancy.reason_code,
                        executor_type="program",
                    )
                    continue
                if course_records.state == "error":
                    emit_outcome(
                        rule_id,
                        "technical_error",
                        "source_query_error",
                        executor_type="program",
                    )
                    continue
                if course_records.state in {"unavailable", "truncated"}:
                    emit_outcome(
                        rule_id,
                        "data_gap",
                        "tumor_target_projection_unavailable",
                        executor_type="program",
                    )
                    continue
                (
                    status,
                    reason_code,
                    display_facts,
                    selected_order_rows,
                    selected_course_rows,
                ) = await _typed_chemotherapy_comparison(
                    orders=chemotherapy_orders,
                    course_records=course_records,
                    llm_client=llm_client,
                    extractions=(chemo_extractions := []),
                    positive_rows=(positive_course_rows := []),
                )
                for extraction in chemo_extractions:
                    llm_call_count += extraction.llm_call_count
                    prompt_tokens += extraction.prompt_tokens
                    completion_tokens += extraction.completion_tokens
                    total_tokens += extraction.total_tokens
                    api_time += extraction.api_time
                emit_outcome(
                    rule_id,
                    status,
                    reason_code,
                    executor_type="llm" if chemo_extractions else "program",
                    positive_document_refs=typed_document_refs(
                        ("inpat_drug_order", selected_order_rows),
                        ("daily_course_record", positive_course_rows),
                        ("senior_course_record", positive_course_rows),
                    ) if status == "non_compliant" and positive_course_rows else (),
                    display_facts=display_facts,
                    fact_refs=typed_document_refs(
                        ("inpat_drug_order", selected_order_rows),
                        ("daily_course_record", selected_course_rows),
                        ("senior_course_record", selected_course_rows),
                    ),
                )
                continue
            if typed_rule and rule_id == "LX0609-08-01-04":
                # 客户已确认的 027 仅核对恶性肿瘤患者的《出院记录》。
                # 死亡记录是互斥终末场景，必须在出院阶段和肿瘤适用性判断前排除；
                # 不能因缺少出院记录或出院诊断把死亡病例交付为资料不足。
                death_record = source_for_rule("death_record")
                discharge_horizon = source_for_rule("inpat_registration.discharge_horizon")
                discharge_record = source_for_rule("discharge_record")
                if any(material.state == "error" for material in (death_record, discharge_horizon, discharge_record)):
                    emit_outcome(
                        rule_id,
                        "technical_error",
                        "source_query_error",
                        executor_type="program",
                    )
                    continue
                if death_record.state in {"unavailable", "truncated"}:
                    emit_outcome(
                        rule_id,
                        "data_gap",
                        "source_unavailable",
                        executor_type="program",
                    )
                    continue
                if death_record.rows:
                    confirmed_death_rows, death_time_conflict = _confirmed_death_rows(death_record.rows)
                    confirmed_death_refs = typed_document_refs(
                        ("death_record", confirmed_death_rows)
                    )
                    if any(document_validity_issue(row) for row in death_record.rows):
                        gap_reason = "source_readiness_unproven"
                    elif death_time_conflict or any(row.get("time_conflict") is True for row in discharge_horizon.rows):
                        gap_reason = "authoritative_time_conflict"
                    elif "truncated" in {discharge_horizon.state, discharge_record.state}:
                        gap_reason = "source_truncated"
                    elif not confirmed_death_refs:
                        gap_reason = "source_readiness_unproven"
                    elif any(
                        _DISCHARGE_ALIVE_CONDITION_PATTERN.fullmatch(_clean(row.get("discharge_condition")))
                        for row in discharge_record.rows
                    ):
                        gap_reason = "association_failed"
                    else:
                        gap_reason = None
                    if gap_reason is not None:
                        emit_outcome(rule_id, "data_gap", gap_reason, executor_type="program")
                        continue
                    emit_outcome(
                        rule_id,
                        "not_applicable",
                        "trigger_absent_complete",
                        executor_type="program",
                        fact_refs=confirmed_death_refs,
                        affirmative_applicability=True,
                    )
                    continue
                stage = _discharge_stage(discharge_horizon, discharge_record)
                if stage == "inpatient":
                    emit_outcome(
                        rule_id,
                        "not_applicable",
                        "visit_not_discharged",
                        executor_type="program",
                    )
                    continue
                if stage == "unknown":
                    emit_outcome(
                        rule_id,
                        "data_gap",
                        "discharge_stage_unavailable",
                        executor_type="program",
                    )
                    continue
                malignancy = await shared_malignancy.resolve(
                    _malignancy_sources(source_for_rule, visit_stage=stage)
                )
                usage = shared_malignancy.claim_usage(malignancy)
                llm_call_count += usage.llm_call_count
                prompt_tokens += usage.prompt_tokens
                completion_tokens += usage.completion_tokens
                total_tokens += usage.total_tokens
                api_time += usage.api_time
                # H06（08-01-04）：当结构化诊断表均为空且未能确诊恶性时，允许从完整有效出院记录正文
                # 提取显式出院诊断回退交由 malignancy_fact 核验（绝不把疑诊待排判为确诊恶性，保留 S05 复核）。
                if (
                    malignancy.state == "unknown"
                    and not source_for_rule("diagnosis").rows
                    and not source_for_rule("discharge_record_diagnosis").rows
                    and discharge_record.state == "present"
                    and discharge_record.rows
                    and not _has_explicit_malignancy_suspicion(
                        discharge_material=discharge_record,
                        uncertain_rows=(),
                    )
                ):
                    fallback_diag_rows = _extract_discharge_record_fallback_diagnosis_rows(
                        discharge_record
                    )
                    if fallback_diag_rows and not any(
                        _DISCHARGE_DIAG_SUSPICION_RE.search(_clean(r.get("diagnosis_name")))
                        for r in fallback_diag_rows
                    ):
                        fallback_sources = (
                            MalignancySource(
                                "discharge_record_diagnosis",
                                "present",
                                fallback_diag_rows,
                                required_for_absence=False,
                            ),
                        )
                        fallback_malignancy = await shared_malignancy.resolve(fallback_sources)
                        fb_usage = shared_malignancy.claim_usage(fallback_malignancy)
                        llm_call_count += fb_usage.llm_call_count
                        prompt_tokens += fb_usage.prompt_tokens
                        completion_tokens += fb_usage.completion_tokens
                        total_tokens += fb_usage.total_tokens
                        api_time += fb_usage.api_time
                        if fallback_malignancy.state in {"confirmed", "technical_error"}:
                            malignancy = fallback_malignancy
                if malignancy.state == "technical_error":
                    emit_outcome(
                        rule_id,
                        "technical_error",
                        malignancy.reason_code,
                        executor_type="program",
                    )
                    continue
                if malignancy.state == "absent":
                    # 使用本次实际送审的诊断，未选择的诊断子表不能推翻已读诊断。
                    refs = ()
                    if material_review_active():
                        if _has_explicit_malignancy_suspicion(
                            discharge_material=discharge_record,
                            uncertain_rows=(),
                        ):
                            # #12 B + #238：结构化非恶性但出院正文存在明确恶性疑诊/待排冲突（如 C08），
                            # 保持旧状态 data_gap + association_failed（保护 #238 合同），
                            # 客户展示层（customer_renderer）自动投影至 S05 需人工复核。
                            emit_outcome(
                                rule_id, "data_gap", "association_failed",
                                executor_type="program",
                                fact_refs=typed_document_refs(("discharge_record", discharge_record.rows)),
                            )
                            continue
                        if discharge_record.state == "truncated":
                            emit_outcome(rule_id, "data_gap", "source_truncated", executor_type="program")
                            continue
                        if discharge_record.rows and any(
                            document_validity_issue(row)
                            or document_content_integrity_issue(row, texts=(), uses_full_body=True)
                            for row in discharge_record.rows
                        ):
                            emit_outcome(rule_id, "data_gap", "association_failed", executor_type="program")
                            continue
                        reviewed = _malignancy_sources(source_for_rule, visit_stage=stage)
                        refs = typed_document_refs(*((s.source_key, s.rows) for s in reviewed))
                        if (not reviewed or not reviewed[0].rows
                                or len(refs) != sum(len(s.rows) for s in reviewed)
                                or any(document_validity_issue(row) for s in reviewed for row in s.rows)):
                            emit_outcome(rule_id, "data_gap", "association_failed", executor_type="program")
                            continue
                        if (
                            discharge_record.state == "present"
                            and discharge_record.rows
                            and _discharge_narrative_text(discharge_record).strip()
                            and llm_client is not None
                        ):
                            conflict_check = await _verify_discharge_narrative_malignancy_conflict(
                                discharge_material=discharge_record,
                                reviewed_sources=reviewed,
                                llm_client=llm_client,
                            )
                            llm_call_count += conflict_check.llm_call_count
                            prompt_tokens += conflict_check.prompt_tokens
                            completion_tokens += conflict_check.completion_tokens
                            total_tokens += conflict_check.total_tokens
                            api_time += conflict_check.api_time
                            conflict_executor = "llm" if conflict_check.llm_call_count else "program"
                            if conflict_check.state == "technical_error":
                                emit_outcome(
                                    rule_id,
                                    "technical_error",
                                    conflict_check.reason_code,
                                    executor_type=conflict_executor,
                                )
                                continue
                            if (
                                conflict_check.state != "no_conflict"
                                or not conflict_check.full_narrative_verified
                            ):
                                # #12 B + #238：长正文全量冲突保护命中真实临床冲突保持 data_gap + association_failed
                                # （客户渲染层自动投影为 S05 需人工复核）；截断/超限保持 source_truncated。
                                is_clinical_conflict = (
                                    conflict_check.state == "conflict"
                                    or conflict_check.reason_code == "association_failed"
                                )
                                emit_outcome(
                                    rule_id,
                                    "data_gap",
                                    "association_failed"
                                    if is_clinical_conflict
                                    else (
                                        conflict_check.reason_code
                                        if conflict_check.state != "no_conflict"
                                        else "source_truncated"
                                    ),
                                    executor_type=conflict_executor,
                                    fact_refs=typed_document_refs(("discharge_record", discharge_record.rows))
                                    if is_clinical_conflict
                                    else (),
                                )
                                continue
                    elif _has_explicit_malignancy_suspicion(
                        discharge_material=discharge_record,
                        uncertain_rows=(),
                    ):
                        emit_outcome(
                            rule_id, "data_gap", "association_failed",
                            executor_type="program",
                            fact_refs=typed_document_refs(("discharge_record", discharge_record.rows)),
                        )
                        continue
                    emit_outcome(
                        rule_id,
                        "not_applicable",
                        "malignant_diagnosis_absent",
                        executor_type="program",
                        fact_refs=refs,
                        affirmative_applicability=bool(refs),
                    )
                    continue
                if malignancy.state != "confirmed":
                    # 正式 material_review_active() 模式下，严禁依据正则未命中将模型语义不确定
                    # （malignancy_semantics_uncertain）直接转为 not_applicable；
                    # 仅保留非 material_review 历史兼容路径以维持旧单测口径。
                    if (
                        not material_review_active()
                        and malignancy.reason_code == "malignancy_semantics_uncertain"
                        and not _has_explicit_malignancy_suspicion(
                            discharge_material=source_for_rule("discharge_record"),
                            uncertain_rows=malignancy.uncertain_rows,
                        )
                    ):
                        emit_outcome(
                            rule_id,
                            "not_applicable",
                            "trigger_absent_complete",
                            executor_type="program",
                        )
                        continue
                    # 共享解析器为隔离跨规则修改而深拷贝诊断。仅可按同来源整行唯一匹配
                    # 回到本次冻结对象，不能只凭 document_id 将其他诊断绑到未决项。
                    uncertain_sources = []
                    for source_key, frozen_row in malignancy.uncertain_rows:
                        matched = tuple(row for row in source_for_rule(source_key).rows if row == frozen_row)
                        if len(matched) == 1:
                            uncertain_sources.append((source_key, matched))
                    # #12 B + #238：疑诊待排/病理未明保持旧状态 data_gap + malignant_diagnosis_applicability_uncertain
                    # （兼容 #238 R1 全部 C04-C06/C12/C19/C22 保护，不退化为 not_applicable）。
                    emit_outcome(
                        rule_id,
                        "data_gap",
                        malignancy.reason_code,
                        executor_type="program",
                        display_facts=(
                            {
                                "verification_kind": "malignant_diagnosis_applicability_uncertain",
                                "malignancy_state": "unknown",
                                "uncertain_diagnosis_count": len(malignancy.uncertain_rows),
                            }
                            if malignancy.uncertain_rows
                            else None
                        ),
                        fact_refs=typed_document_refs(*uncertain_sources),
                    )
                    continue
                context_sources = _DISCHARGE_TARGET_SOURCES
            elif typed_rule:
                raise ValueError("unsupported typed tumor rule")

            malignant_present = typed_rule or _has_fact(
                facts_for_rule,
                _MALIGNANT_FACT_TYPES,
                frozenset({"diagnosis", "pathology_exam_report"}),
            ) or _has_malignant_code(diagnosis)
            if not malignant_present:
                if typed_rule and diagnosis.state == "empty":
                    status = "not_applicable"
                else:
                    status = "not_applicable"
                    if diagnosis.state in {
                        "empty",
                        "unavailable",
                        "error",
                    } or not _has_any_diagnosis_code(diagnosis):
                        status = "data_gap"
                emit_outcome(
                    rule_id,
                    status,
                    "malignant_diagnosis_unavailable"
                    if status == "data_gap"
                    else "malignant_diagnosis_absent",
                    executor_type="program",
                )
                continue
            if rule_id == "LX0609-05-02-01":
                chemo_present = _has_fact(
                    facts_for_rule,
                    _CHEMO_FACT_TYPES,
                    frozenset({"inpat_drug_order"}),
                )
                if not chemo_present:
                    emit_outcome(
                        rule_id,
                        "data_gap",
                        "chemotherapy_fact_unavailable",
                        executor_type="program",
                    )
                    continue
                context_sources = _CHEMO_TARGET_SOURCES
            else:
                context_sources = _DISCHARGE_TARGET_SOURCES

        materials = {
            source_key: source_for_rule(source_key)
            for source_key in context_sources
        }
        required_sources = (
            _PATHOLOGY_RESULT_TARGET_SOURCES
            if typed_rule and rule_id == "LX0609-06-02-03"
            else _LX019_PATHOLOGY_TARGET_SOURCES
            if rule_id == "LX0609-06-02-02" and typed_rule
            else _PATHOLOGY_TARGET_SOURCES
            if rule_id in {"LX0609-06-02-03", "LX0609-06-02-02"}
            else ("inpat_drug_order", "daily_course_record")
            if rule_id == "LX0609-05-02-01"
            else ("discharge_record",)
        )
        if rule_id in typed_requested and any(
            materials[source_key].state == "error"
            for source_key in required_sources
        ):
            emit_outcome(
                rule_id,
                "technical_error",
                "source_query_error",
                executor_type="program",
            )
            continue
        # 013 的病理结果只需在一种允许的文书中被明确记录；019 有手术记录时以手术记录（及存在的上级医师查房记录）为主，
        # 未使用的 daily_course_record 或未接入的 senior_course_record 不可用时不得提前阻断核对。
        missing_alternative = (
            typed_rule
            and (
                (rule_id == "LX0609-06-02-03" and any(materials[key].state == "unavailable" for key in required_sources))
                or (
                    rule_id == "LX0609-06-02-02"
                    and materials["surgery_record"].state != "unavailable"
                    and (
                        (
                            materials["surgery_record"].state == "present"
                            and any(
                                materials[key].state == "unavailable"
                                for key in ("daily_course_record", "senior_course_record")
                                if key in materials
                            )
                        )
                        or (
                            materials["surgery_record"].state == "empty"
                            and materials.get("senior_course_record") is not None
                            and materials["senior_course_record"].state == "unavailable"
                            and materials["daily_course_record"].state != "unavailable"
                        )
                    )
                )
            )
        )
        if missing_alternative:
            required_sources = tuple(key for key in required_sources if materials[key].state != "unavailable")
        if rule_id in typed_requested and (not required_sources or any(
            materials[source_key].state in {"unavailable", "truncated"}
            for source_key in required_sources
        )):
            emit_outcome(
                rule_id,
                "data_gap",
                "tumor_target_projection_unavailable",
                executor_type="program",
            )
            continue
        target_states = tuple(
            materials[source_key].state for source_key in required_sources
        )
        if rule_id == "LX0609-06-02-03" and not typed_rule and all(
            state == "empty" for state in target_states
        ):
            emit_outcome(
                rule_id,
                "non_compliant",
                "pathology_result_not_documented",
                executor_type="program",
                display_facts=_pathology_result_display_facts(
                    status="non_compliant",
                    pathology_master=master,
                    pathology_report=report,
                    surgery_record=materials["surgery_record"],
                    daily_course_record=materials["daily_course_record"],
                    senior_course_record=materials.get("senior_course_record"),
                ),
                fact_refs=(
                        typed_document_refs(
                            (
                                "pathology_exam_report",
                                (complete_pathology_report_row,),
                            )
                        )
                    if typed_rule
                    else ()
                ),
            )
            continue
        if rule_id == "LX0609-06-02-02" and all(
            state == "empty" for state in target_states
        ):
            if (typed_rule and material_review_active()) or _has_surgical_procedure_evidence(
                pathology_master=master,
                pathology_report=report,
                daily_course_record=materials["daily_course_record"],
                evidence_materials=evidence_materials,
            ):
                emit_outcome(
                    rule_id,
                    "data_gap",
                    "source_empty",
                    executor_type="program",
                    fact_refs=(
                        typed_document_refs(
                            ("pathology_exam_master", master.rows),
                            ("pathology_exam_report", report.rows),
                        )
                        if typed_rule
                        else ()
                    ),
                )
                continue
            missing_sampling_facts = _lx019_missing_sampling_display_facts(
                pathology_master=master,
                pathology_report=report,
                surgery_record=materials["surgery_record"],
                daily_course_record=materials["daily_course_record"],
            )
            emit_outcome(
                rule_id,
                "non_compliant" if missing_sampling_facts else "data_gap",
                "pathology_sampling_not_documented"
                if missing_sampling_facts
                else "tumor_target_projection_unavailable",
                executor_type="program",
                display_facts=missing_sampling_facts,
                fact_refs=(
                    typed_document_refs(
                        ("pathology_exam_master", master.rows),
                        ("pathology_exam_report", report.rows),
                    )
                    if typed_rule
                    else ()
                ),
            )
            continue
        if rule_id in {"LX0609-06-02-03", "LX0609-06-02-02"}:
            target_material_available = (
                all(state in {"present", "empty"} for state in target_states)
                and ("present" in target_states or (typed_rule and rule_id == "LX0609-06-02-03"))
            )
        else:
            target_material_available = all(
                state == "present" for state in target_states
            )
        if not target_material_available:
            emit_outcome(
                rule_id,
                "data_gap",
                "tumor_target_projection_unavailable",
                executor_type="program",
            )
            continue
        if typed_rule and rule_id in {"LX0609-06-02-02", "LX0609-06-02-03"}:
            target_materials = {key: materials[key] for key in target_context_sources}
            sampling_rule = rule_id == "LX0609-06-02-02"
            # U1 口径：019 有手术记录时核对手术记录及实际存在的上级医师查房记录（不因日常病程洗白手术记录漏写）；
            # 无手术记录（内镜/穿刺等活检）时核对手术记录(empty)、日常病程及实际存在的上级医师查房记录
            # （严禁用 pathology_exam_report 替代医生取材记录）。
            if sampling_rule:
                base_sampling_checked: list[tuple[str, SourceMaterial]] = (
                    [("surgery_record", target_materials["surgery_record"])]
                    if target_materials["surgery_record"].state == "present"
                    else [
                        ("surgery_record", target_materials["surgery_record"]),
                        ("daily_course_record", target_materials["daily_course_record"]),
                    ]
                )
                senior_mat = target_materials.get("senior_course_record")
                if senior_mat is not None and senior_mat.state == "present":
                    base_sampling_checked.append(("senior_course_record", senior_mat))
                sampling_checked = tuple(base_sampling_checked)
            else:
                sampling_checked = ()
            horizon_kwargs = {}
            if not sampling_rule:
                moment, basis, error = read_frozen_evaluation_horizon(
                    snapshot=evidence_snapshot, materials=evidence_materials,
                )
                horizon_kwargs = {"horizon": moment, "horizon_basis": basis, "horizon_error": error}
            documentation = await _typed_pathology_documentation(
                rule_id=rule_id, master=master, report=report,
                targets=(
                    {source: material for source, material in sampling_checked if material.state == "present"}
                    if sampling_rule else target_materials
                ),
                llm_client=llm_client,
                surgery_record_empty=target_materials["surgery_record"].state == "empty",
                surgical_procedure_evidenced=(
                    target_materials["surgery_record"].state == "empty"
                    and _has_surgical_procedure_evidence(
                        pathology_master=master,
                        pathology_report=report,
                        daily_course_record=target_materials["daily_course_record"],
                        evidence_materials=evidence_materials,
                    )
                ),
                evidence_materials=evidence_materials,
                **horizon_kwargs,
            )
            llm_call_count += documentation.llm_call_count
            prompt_tokens += documentation.prompt_tokens
            completion_tokens += documentation.completion_tokens
            total_tokens += documentation.total_tokens
            api_time += documentation.api_time
            trigger_rows = (
                *((("pathology_exam_master", master.rows),) if sampling_rule else ()),
                ("pathology_exam_report", report.rows),
            )
            executor_type = "llm" if documentation.llm_call_count else "program"
            if documentation.status == "not_applicable":
                emit_outcome(
                    rule_id,
                    "not_applicable",
                    documentation.reason_code,
                    executor_type=executor_type,
                    fact_refs=typed_document_refs(*trigger_rows),
                    affirmative_applicability=True,
                )
                continue
            if documentation.status in {"technical_error", "data_gap"}:
                emit_outcome(
                    rule_id, documentation.status, documentation.reason_code,
                    executor_type=executor_type,
                    fact_refs=typed_context_document_refs(context_sources, materials),
                )
                continue
            if documentation.status == "compliant":
                display_facts = (
                    _lx019_typed_display_facts(
                        pathology_master=master, pathology_report=report, checked=sampling_checked,
                        documented_sources=list(dict.fromkeys(source for source, _ in documentation.cited)),
                    )
                    if sampling_rule
                    else _pathology_result_display_facts(
                        status="compliant", pathology_master=master, pathology_report=report,
                        surgery_record=target_materials["surgery_record"],
                        daily_course_record=target_materials["daily_course_record"],
                        senior_course_record=target_materials["senior_course_record"],
                    )
                )
                selected_rows = documentation.cited
            else:
                display_facts = (
                    _lx019_typed_display_facts(
                        pathology_master=master, pathology_report=report, checked=sampling_checked,
                        documented_sources=None,
                    )
                    if sampling_rule
                    else _pathology_result_display_facts(
                        status="non_compliant", pathology_master=master, pathology_report=report,
                        surgery_record=target_materials["surgery_record"],
                        daily_course_record=target_materials["daily_course_record"],
                        senior_course_record=target_materials["senior_course_record"],
                        target_report_times=documentation.unmet_report_times,
                    )
                )
                selected_rows = documentation.checked
            emit_outcome(
                rule_id, documentation.status, documentation.reason_code,
                executor_type=executor_type, display_facts=display_facts,
                fact_refs=typed_document_refs(
                    *trigger_rows, *((source, (row,)) for source, row in selected_rows),
                ),
            )
            continue
        if rule_id == "LX0609-08-01-04" and typed_rule:
            discharge = materials["discharge_record"]
            if any(document_validity_issue(row) or document_content_integrity_issue(
                row, texts=(_row_text(row),)
            ) or not (_course_record_text(row) or _clean(row.get("discharge_order"))
                      or _clean(row.get("treatment_course"))) for row in discharge.rows):
                emit_outcome(rule_id, "data_gap", "tumor_target_projection_unavailable", executor_type="program")
                continue
            refs = typed_document_refs(("discharge_record", discharge.rows))
            if material_review_active():
                if len(discharge.rows) != 1 or len(refs) != 1:
                    emit_outcome(rule_id, "data_gap", "association_failed", executor_type="program", fact_refs=refs)
                    continue
                sentences = plan_sentences(discharge.rows[0])
                if not sentences:
                    emit_outcome(rule_id, "data_gap", "required_field_missing", executor_type="program", fact_refs=refs)
                    continue
                from ..qc_workspace.execution_failure import (
                    build_model_failure_diagnostics,
                    extract_finish_reason_from_response,
                    extract_http_status_from_error,
                    record_model_failure_diagnostics,
                )

                snapshot_hash_for_diag = (
                    evidence_snapshot.snapshot_hash if evidence_snapshot is not None else ""
                )
                if not callable(getattr(llm_client, "generate", None)):
                    record_model_failure_diagnostics(
                        snapshot_hash_for_diag,
                        rule_id,
                        build_model_failure_diagnostics(
                            rule_id=rule_id,
                            execution_stage="model_call",
                            error_subtype="model_client_unavailable",
                            model_called=False,
                        ),
                    )
                    emit_outcome(rule_id, "technical_error", "tumor_llm_failure", executor_type="llm", fact_refs=refs)
                    continue
                # 真实 LLM 客户端（含不启用 strict json_schema 的模型如 qwen3.6-35b-a3b）允许至多 1 次定向格式修复重试；
                # 先穿透隐私包装器（.delegate）检查底层客户端，避免无结构化能力接口的轻量单测替身被包装层误判。
                base_client = llm_client
                for _ in range(4):
                    inner = getattr(base_client, "delegate", None)
                    if inner is None or inner is base_client:
                        break
                    base_client = inner
                can_repair_retry = (
                    callable(getattr(base_client, "supports_strict_json_schema", None))
                    or callable(getattr(base_client, "supports_structured_disable_thinking", None))
                )
                plan = ""
                last_response: Any = None
                last_parse_error: Exception | None = None
                call_failed_reason = ""
                call_failed_error: Exception | None = None
                rule_prompt_tokens = 0
                rule_completion_tokens = 0
                for attempt in range(2):
                    llm_call_count += 1
                    repair_hint = (
                        '上次输出未通过格式校验，请仅输出且只包含 schema_version、state、sentence_id 三个键的纯 JSON'
                        '（严禁添加其他键），sentence_id 只能填目录中的单个纯编号如 "s01"（unknown 填 ""）。'
                        if attempt == 1 else ""
                    )
                    try:
                        response = await read_plan(llm_client, sentences, format_repair_hint=repair_hint)
                    except Exception as error:
                        call_failed_error = error
                        call_failed_reason = luxian_0609_llm_call_failure_reason(error, "tumor_llm_failure")
                        break
                    last_response = response
                    try:
                        prompt, completion, total, elapsed = _usage(response)
                        prompt_tokens += prompt
                        completion_tokens += completion
                        total_tokens += total
                        api_time += elapsed
                        rule_prompt_tokens += prompt
                        rule_completion_tokens += completion
                        if safe_model_output_reason(response) == "model_output_truncated":
                            raise ValueError("truncated oncology plan")
                        plan = plan_state(_response_text(response), sentences, document=discharge.rows[0])
                        last_parse_error = None
                        break
                    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError) as parse_err:
                        last_parse_error = parse_err
                        if attempt == 0 and can_repair_retry:
                            continue
                        break
                if call_failed_reason:
                    record_model_failure_diagnostics(
                        snapshot_hash_for_diag,
                        rule_id,
                        build_model_failure_diagnostics(
                            rule_id=rule_id,
                            execution_stage="model_call",
                            error_subtype=call_failed_reason,
                            model_called=True,
                            prompt_tokens=rule_prompt_tokens,
                            completion_tokens=rule_completion_tokens,
                            http_status=extract_http_status_from_error(call_failed_error),
                        ),
                    )
                    emit_outcome(rule_id, "technical_error", call_failed_reason,
                                 executor_type="llm", fact_refs=refs)
                    continue
                if last_parse_error is not None:
                    failure_reason = safe_model_output_reason(last_response)
                    finish_reason = extract_finish_reason_from_response(last_response)
                    err_msg = str(last_parse_error)
                    val_code = (
                        "output_truncated"
                        if failure_reason == "model_output_truncated"
                        else "evidence_invalid"
                        if "evidence" in err_msg
                        else "version_invalid"
                        if "version" in err_msg
                        else "schema_invalid"
                    )
                    record_model_failure_diagnostics(
                        snapshot_hash_for_diag,
                        rule_id,
                        build_model_failure_diagnostics(
                            rule_id=rule_id,
                            execution_stage=(
                                "evidence_validation" if val_code == "evidence_invalid" else "schema_validation"
                            ),
                            error_subtype=failure_reason,
                            model_called=True,
                            finish_reason=finish_reason,
                            prompt_tokens=rule_prompt_tokens,
                            completion_tokens=rule_completion_tokens,
                            validation_codes=(val_code,),
                        ),
                    )
                    logger.warning(
                        "LX0609 oncology_plan_parse_failed rule_id=%s sentences=%d detail=%s",
                        rule_id,
                        len(sentences),
                        describe_luxian_0609_llm_parse_failure(last_parse_error, last_response),
                    )
                    emit_outcome(rule_id, "technical_error", failure_reason,
                                 executor_type="llm", fact_refs=refs)
                    continue
                if plan == "unknown":
                    emit_outcome(rule_id, "data_gap", "semantic_extraction_unresolved", executor_type="llm", fact_refs=refs)
                    continue
                missing = plan in {"explicit_no_plan", "not_documented"}
                if missing:
                    # 方案 B（LX0609-08-01-04 确认口径）：未见正式肿瘤出院治疗/随访计划时，
                    # 若存在自动出院/拒绝继续诊疗线索，经共享受控医学语义核验确认全部三项条件且
                    # 无相反证据及材料缺口，判定 S03 not_applicable（绝不判 compliant）。
                    from .early_discharge_semantics import (
                        build_discharge_docs_for_early_semantics,
                        evaluate_08_01_04_early_discharge_decision,
                        has_early_discharge_or_refusal_signal,
                        resolve_shared_early_discharge_semantics,
                    )

                    assert evidence_snapshot is not None
                    assert evidence_materials is not None
                    discharge_doc_pairs = evidence_materials.document_rows(
                        "discharge_record", snapshot=evidence_snapshot
                    )
                    early_docs = build_discharge_docs_for_early_semantics(
                        discharge_rows=discharge_doc_pairs
                    )
                    if has_early_discharge_or_refusal_signal([d["text"] for d in early_docs]):
                        early_assessment = await resolve_shared_early_discharge_semantics(
                            snapshot=evidence_snapshot,
                            materials=evidence_materials,
                            discharge_docs=early_docs,
                            llm_client=llm_client,
                        )
                        llm_call_count += early_assessment.llm_call_count
                        prompt_tokens += early_assessment.prompt_tokens
                        completion_tokens += early_assessment.completion_tokens
                        total_tokens += early_assessment.total_tokens
                        api_time += early_assessment.api_time
                        early_action, early_reason = evaluate_08_01_04_early_discharge_decision(
                            early_assessment
                        )
                        if early_action == "not_applicable":
                            emit_outcome(
                                rule_id,
                                "not_applicable",
                                early_reason,
                                executor_type="llm",
                                display_facts={
                                    "verification_kind": "malignant_discharge_plan_early_discharge_not_applicable",
                                    "malignant_diagnosis_present": True,
                                    "early_discharge_confirmed": True,
                                    "antitumor_treatment_performed": False,
                                    "external_continued_care_advised": True,
                                },
                                fact_refs=refs,
                                affirmative_applicability=True,
                            )
                            continue
                        if early_action == "data_gap":
                            emit_outcome(
                                rule_id,
                                "data_gap",
                                early_reason,
                                executor_type="llm",
                                fact_refs=refs,
                            )
                            continue
                        if early_action == "technical_error":
                            emit_outcome(
                                rule_id,
                                "technical_error",
                                early_reason,
                                executor_type="llm",
                                fact_refs=refs,
                            )
                            continue
                outcome = _discharge_plan_outcome(
                    plan in {"treatment", "both"}, plan in {"follow_up", "both"},
                    not missing, discharge.rows if missing else (),
                )
            else:
                outcome = _legacy_discharge_plan_outcome(discharge)
            status, reason_code, display_facts, explicit_missing_rows = outcome
            assert evidence_materials is not None
            scope = evidence_materials.scope("discharge_record")
            single_doc_evaluable = (
                status == "non_compliant"
                and material_review_active()
                and single_document_content_defect_evaluable(
                    rule_id,
                    evidence_materials,
                    source_key="discharge_record",
                    rows=discharge.rows,
                )
            )
            emit_outcome(
                rule_id,
                status,
                reason_code,
                executor_type="llm" if material_review_active() else "program",
                display_facts=display_facts,
                fact_refs=refs,
                positive_document_refs=(
                    typed_document_refs(("discharge_record", explicit_missing_rows))
                    if (
                        single_doc_evaluable
                        or scope is None
                        or scope.get("status") in AFFIRMATIVE_SCOPE_STATES
                    )
                    else ()
                ),
            )
            continue
        sampling_surgery = materials.get("surgery_record")
        if (
            rule_id == "LX0609-06-02-02"
            and rule_id not in typed_requested
            and sampling_surgery is not None
            and not any("surgery_process" in row for row in sampling_surgery.rows)
        ):
            live_surgery = _load_source(
                documents=None,
                source_key="surgery_record",
                institute_id=institute_id,
                patient_id=patient_id,
                visit_id=visit_id,
                source_schema=source_schema,
                evidence_snapshot=evidence_snapshot,
                evidence_materials=evidence_materials,
            )
            if live_surgery.state == "present":
                sampling_surgery = live_surgery
        sampling_materials = (
            (
                sampling_surgery or materials["surgery_record"],
                materials["daily_course_record"],
            )
            if rule_id == "LX0609-06-02-02"
            else ()
        )
        sampling_row = (
            _documented_pathology_sampling_row(*sampling_materials)
            if sampling_materials
            else None
        )
        if rule_id == "LX0609-06-02-02" and sampling_row is not None:
            sampling_source = next(
                source_key
                for source_key, material in zip(
                    _LX019_PATHOLOGY_TARGET_SOURCES, sampling_materials
                )
                if any(sampling_row is row for row in material.rows)
            )
            emit_outcome(
                rule_id,
                "compliant",
                "pathology_sampling_recorded",
                executor_type="program",
                display_facts=_pathology_sampling_display_facts(
                    pathology_master=master,
                    pathology_report=report,
                    surgery_record=sampling_surgery or materials["surgery_record"],
                    daily_course_record=materials["daily_course_record"],
                ),
                fact_refs=(
                    typed_document_refs(
                        ("pathology_exam_master", master.rows),
                        ("pathology_exam_report", report.rows),
                        (sampling_source, (sampling_row,)),
                    )
                    if typed_rule
                    else ()
                ),
            )
            continue
        if rule_id == "LX0609-06-02-03":
            documented_row = _documented_pathology_result_row(
                report,
                materials["surgery_record"],
                materials["daily_course_record"],
            )
            documented = documented_row is not None
            explicitly_missing_rows = _explicitly_missing_target_rows(
                _PATHOLOGY_RESULT_MISSING_PATTERN,
                materials["surgery_record"],
                materials["daily_course_record"],
            )
            explicitly_missing = bool(explicitly_missing_rows)
            if documented or explicitly_missing:
                status = "compliant" if documented else "non_compliant"
                if documented_row is not None:
                    target_source_rows = (
                        (
                            "surgery_record"
                            if any(
                                documented_row is row
                                for row in materials["surgery_record"].rows
                            )
                            else "daily_course_record",
                            (documented_row,),
                        ),
                    )
                else:
                    target_source_rows = tuple(
                        (
                            source_key,
                            tuple(
                                row
                                for row in explicitly_missing_rows
                                if any(
                                    row is candidate for candidate in material.rows
                                )
                            ),
                        )
                        for source_key, material in (
                            ("surgery_record", materials["surgery_record"]),
                            ("daily_course_record", materials["daily_course_record"]),
                        )
                    )
                emit_outcome(
                    rule_id,
                    status,
                    "pathology_result_documented"
                    if documented
                    else "pathology_result_not_documented",
                    executor_type="program",
                    display_facts=_pathology_result_display_facts(
                        status=status,
                        pathology_master=master,
                        pathology_report=report,
                        surgery_record=materials["surgery_record"],
                        daily_course_record=materials["daily_course_record"],
                    ),
                    fact_refs=(
                        typed_document_refs(
                            (
                                "pathology_exam_report",
                                (complete_pathology_report_row,),
                            ),
                            *target_source_rows,
                        )
                        if typed_rule
                        else ()
                    ),
                )
                continue
        missing_sampling_rows = (
            _explicitly_missing_target_rows(
                _PATHOLOGY_SAMPLING_MISSING_PATTERN,
                materials["surgery_record"],
                materials["daily_course_record"],
            )
            if rule_id == "LX0609-06-02-02"
            else ()
        )
        if rule_id == "LX0609-06-02-02" and missing_sampling_rows:
            missing_sampling_facts = _lx019_missing_sampling_display_facts(
                pathology_master=master,
                pathology_report=report,
                surgery_record=materials["surgery_record"],
                daily_course_record=materials["daily_course_record"],
            )
            emit_outcome(
                rule_id,
                "non_compliant" if missing_sampling_facts else "data_gap",
                "pathology_sampling_not_documented"
                if missing_sampling_facts
                else "tumor_target_projection_unavailable",
                executor_type="program",
                display_facts=missing_sampling_facts,
                fact_refs=(
                    typed_document_refs(
                        ("pathology_exam_master", master.rows),
                        ("pathology_exam_report", report.rows),
                        *(
                            (source_key, (row,))
                            for source_key, row in zip(
                                _LX019_PATHOLOGY_TARGET_SOURCES,
                                missing_sampling_rows,
                            )
                        ),
                    )
                    if typed_rule
                    else ()
                ),
            )
            continue
        context = "\n".join(
            line
            for source_key in context_sources
            for line in _source_text(source_key, materials[source_key])
        )[:_MAX_CONTEXT_CHARS]
        wrapper = wrappers_by_id.get(rule_id)
        if wrapper is None or not _clean(wrapper.get("custom_prompt")) or not context:
            emit_outcome(
                rule_id,
                "data_gap",
                "tumor_prompt_input_unavailable",
                executor_type="program",
            )
            continue
        if llm_client is None:
            emit_outcome(
                rule_id,
                "technical_error",
                "tumor_llm_failure",
                # 未发起请求不等于程序规则完成判定：此处失败的是受控语义执行器
                # 的可用性，审计类型必须与传输/输出失败保持一致。
                executor_type="llm",
                fact_refs=(
                    typed_context_document_refs(context_sources, materials)
                    if typed_rule
                    else ()
                ),
            )
            continue
        llm_call_count += 1
        try:
            response = await llm_client.generate(_prompt(wrapper, context=context))
        except Exception as error:
            emit_outcome(
                rule_id,
                "technical_error",
                luxian_0609_llm_call_failure_reason(error, "tumor_llm_failure"),
                executor_type="llm",
                fact_refs=(
                    typed_context_document_refs(context_sources, materials)
                    if typed_rule
                    else ()
                ),
            )
            continue
        if not isinstance(response, Mapping):
            emit_outcome(
                rule_id,
                "technical_error",
                "tumor_llm_invalid_output",
                executor_type="llm",
                fact_refs=(
                    typed_context_document_refs(context_sources, materials)
                    if typed_rule
                    else ()
                ),
            )
            continue
        prompt, completion, total, elapsed = _usage(response)
        prompt_tokens += prompt
        completion_tokens += completion
        total_tokens += total
        api_time += elapsed
        is_compliant = _parse_is_compliant(response)
        if is_compliant is None:
            emit_outcome(
                rule_id,
                "technical_error",
                "tumor_llm_invalid_output",
                executor_type="llm",
                fact_refs=(
                    typed_context_document_refs(context_sources, materials)
                    if typed_rule
                    else ()
                ),
            )
            continue
        status = "compliant" if is_compliant else "non_compliant"
        display_facts = None
        if rule_id == "LX0609-06-02-03":
            display_facts = _pathology_result_display_facts(
                status=status,
                pathology_master=master,
                pathology_report=report,
                surgery_record=materials["surgery_record"],
                daily_course_record=materials["daily_course_record"],
            )
        elif rule_id == "LX0609-06-02-02" and status == "non_compliant":
            display_facts = _lx019_missing_sampling_display_facts(
                pathology_master=master,
                pathology_report=report,
                surgery_record=materials["surgery_record"],
                daily_course_record=materials["daily_course_record"],
            )
        emit_outcome(
            rule_id,
            status,
            "tumor_customer_prompt",
            executor_type="llm",
            display_facts=display_facts,
            fact_refs=(
                typed_context_document_refs(context_sources, materials)
                if typed_rule
                else ()
            ),
        )

    return NativeTumorPathologyExecutionResult(
        results=tuple(results),
        planned_rule_ids=selected,
        decisions=tuple(decisions),
        customer_display_facts=tuple(customer_display_facts),
        llm_call_count=llm_call_count,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        api_time=api_time,
    )
