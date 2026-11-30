from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import re
from typing import Any

from .signatures import body_physician_signatures, signature_names


COMMON_META_FIELDS: tuple[str, ...] = (
    "document_id",
    "document_title",
    "document_status",
    "record_time",
    "record_datetime",
    "round_datetime",
    "submit_datetime",
    "submit_time",
    "last_modified_datetime",
    "last_modified_time",
    "update_time",
    "submitter",
    "submitter_id",
    "last_modifier",
    "last_modifier_id",
    "recorder",
    "recorder_id",
    "signer",
    "signer_id",
    "physician_sign",
    "physician_sign_datetime",
    "recorder_sign",
    "senior_physician_sign",
    "seniorphy_sign_datetime",
    "resident_physician_sign",
    "attending_physician_sign",
    "chief_physician_sign",
    "chief_physician_sign_datetime",
    "surgeon_sign",
    "anesthetist_sign",
    "patient_sign",
    "responsible_nurse_sign",
    "deptdirector_sign",
    "QC_physician_sign",
    "QC_nurse_sign",
    "coder_sign",
    "archive_sign",
    "print_sign",
    "main_surgery_sign",
    "death_autopsy_sign",
    "allergy_sign",
    "skintest_sign",
    "sign_datetime",
    "signature_datetime",
    "surgeon",
    "surgeon_physician_code",
    "first_assistant",
    "second_assistant",
    "anesthesiologist",
    "anesthesiologist_code",
    "host_name",
    "discuss_staff",
    "request_physician",
    "prescribed_doctor",
    "reviewer",
    "verifier",
)

_TEXT_CANDIDATES: tuple[str, ...] = (
    "record_content",
    "content",
    "note_text",
    "summary_text",
    "memo",
    "description",
    "original_text",
    "follow_up_visit_content",
)

_AUTHOR_FIELDS: tuple[tuple[str, str | None], ...] = (
    ("submitter", "submitter_id"),
    ("last_modifier", "last_modifier_id"),
    ("recorder", "recorder_id"),
)

_SIGNATURE_FIELDS: tuple[tuple[str, str], ...] = (
    ("signer", "signer"),
    ("physician_sign", "physician"),
    ("recorder_sign", "recorder"),
    ("senior_physician_sign", "senior_physician"),
    ("resident_physician_sign", "resident_physician"),
    ("attending_physician_sign", "attending_physician"),
    ("chief_physician_sign", "chief_physician"),
    ("surgeon_sign", "surgeon"),
    ("anesthetist_sign", "anesthetist"),
    ("patient_sign", "patient"),
    ("responsible_nurse_sign", "responsible_nurse"),
    ("deptdirector_sign", "department_director"),
    ("QC_physician_sign", "qc_physician"),
    ("QC_nurse_sign", "qc_nurse"),
    ("coder_sign", "coder"),
    ("archive_sign", "archiver"),
    ("print_sign", "printer"),
)

_PARTICIPANT_FIELDS: tuple[tuple[str, str, str | None], ...] = (
    ("surgeon", "surgeon", "surgeon_physician_code"),
    ("first_assistant", "first_assistant", None),
    ("second_assistant", "second_assistant", None),
    ("anesthesiologist", "anesthesiologist", "anesthesiologist_code"),
    ("host_name", "discussion_host", None),
    ("discuss_staff", "discussion_staff", None),
    ("request_physician", "request_physician", None),
    ("prescribed_doctor", "prescribed_doctor", None),
    ("reviewer", "reviewer", None),
    ("verifier", "verifier", None),
)


def _identity_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def extract_document_identity_metadata(
    row: dict[str, Any] | None,
) -> dict[str, list[dict[str, str]]]:
    """保留作者、明确签名和业务参与人，三类身份语义不得混用。"""

    payload = dict(row or {})
    authors: list[dict[str, str]] = []
    signatures: list[dict[str, str]] = []
    participants: list[dict[str, str]] = []

    for name_field, code_field in _AUTHOR_FIELDS:
        name = _identity_text(payload.get(name_field))
        if not name:
            continue
        item = {"role": name_field, "name": name}
        code = _identity_text(payload.get(code_field)) if code_field else ""
        if code:
            item["code"] = code
        authors.append(item)

    generic_signed_at = _identity_text(
        payload.get("sign_datetime") or payload.get("signature_datetime")
    )
    for source_field, role in _SIGNATURE_FIELDS:
        name = _identity_text(payload.get(source_field))
        names = signature_names(name) if source_field == "physician_sign" else ((name,) if name else ())
        effective_source_field = source_field
        if source_field == "physician_sign" and not names:
            names = body_physician_signatures(payload.get("record_content"))
            effective_source_field = "record_content"
        if not names:
            continue
        if source_field == "physician_sign":
            signed_at = _identity_text(payload.get("physician_sign_datetime"))
        elif source_field == "senior_physician_sign":
            signed_at = _identity_text(payload.get("seniorphy_sign_datetime"))
        elif source_field == "chief_physician_sign":
            signed_at = _identity_text(payload.get("chief_physician_sign_datetime")) or generic_signed_at
        else:
            signed_at = generic_signed_at
        for name in names:
            item = {"role": role, "name": name, "source_field": effective_source_field}
            if signed_at and effective_source_field != "record_content":
                item["signed_at"] = signed_at
            signatures.append(item)

    for name_field, role, code_field in _PARTICIPANT_FIELDS:
        name = _identity_text(payload.get(name_field))
        if not name:
            continue
        item = {"role": role, "name": name}
        code = _identity_text(payload.get(code_field)) if code_field else ""
        if code:
            item["code"] = code
        participants.append(item)

    return {
        "authors": authors,
        "signatures": signatures,
        "participants": participants,
    }

# 按原列搬运围手术文书展示字段，正文为空时依然保留独立字段来源。
PERIOPERATIVE_DISPLAY_FIELDS: dict[str, tuple[str, ...]] = {
    "surgery_safecheck_record": (
        "surgery_begin_datetime", "surgery_begin_time", "surgery_method", "surgeon",
        "anesthesia_method", "anesthesiologist", "surgery_nurse",
        "surgeon_statement", "anesthesiologist_statement", "surg_nurse_statement",
    ),
    "anesthesia_record": (
        "planned_surgery", "surgery_name", "surgery_code", "surgery_bodypost", "anesthesia_method",
        "trachea_intubate_type", "anesthesia_bodypost", "breath_type", "anesthesia_description",
        "anesthesia_complication_sign", "treatment_course", "puncture_process", "preanes_medication",
        "ASA_level", "asa_level", "surgery_begin_datetime", "surgery_end_datetime",
        "anesthesia_begin_datetime", "anesthesia_end_datetime", "leave_operateroom_datetime",
    ),
    "surgery_risk_assessment": (
        "application_id", "assessment_datetime", "surgeon_assess_date", "anesthesiologist_assess_date",
    ),
}

# 业务事实独立保留，不用于回填记录、提交、显示时间或实际停止时间。
INDEPENDENT_DOCUMENT_FIELDS: dict[str, tuple[str, ...]] = {
    **{
        table: ("planned_start_datetime", "planned_end_datetime", "reviewed_datetime", "carried_datetime", "canceled_datetime")
        for table in ("inpat_drug_order", "inpat_nondrug_order")
    },
    # 围手术期源事实只作为独立元数据搬运；不拼进正文，不替代记录/提交/显示时间。
    **PERIOPERATIVE_DISPLAY_FIELDS,
    "anesthesia_record": (*PERIOPERATIVE_DISPLAY_FIELDS["anesthesia_record"], "anesthetist_sign", "anesthetist_sign_datetime"),
    "surgery_inventory_record": (
        "surgery_date", "surgery_room_enter_time", "surgery_room_leave_time",
    ),
    "death_record": ("death_datetime", "admission_condition", "treatment_course", "death_reason"),
    # 分节展示不等于完整原文/二级结构化；独立保存，禁止把签署时间提升为文书时钟。
    "discharge_record": ("record_content", "admission_condition", "treatment_course", "discharge_order", "chief_physician_sign_datetime", "v2_schema"),
}

_SPECIAL_SELECT_FIELDS: dict[str, tuple[str, ...]] = {
    "exam_item_report": (
        # 检查主记录与报告明细依赖 exam_id 合并；其余字段由既有报告
        # 聚合器生成检查所见、结论与元数据，不能在查询投影阶段丢失。
        "exam_id",
        "item_id",
        "impression",
        "recommendation",
        "abnormal_sign",
        "device_information",
        "image_id",
        "remark",
        "report_status",
        "report_time",
    ),
    "exam_item": (
        # 检查项目用于把检查主记录、项目定义和报告明细合并为一份可读报告。
        # item_name 是心电图、骨密度等非影像检查的主要展示名称来源。
        "exam_id",
        "item_id",
        "item_name",
        "item_code",
        "exam_zone",
        "report_time",
    ),
    "admission_record": ("admission_datetime", "admission_time"),
    "admission_record_diagnosis": (
        "diagnosis_id",
        "diagnosis_type",
        "diagnosis_no",
        "diagnosis_name",
        "diagnosis_code",
        "diagnosis_main",
        "diagnosis_time",
        "diagnosis_datetime",
        "diagnosis_uptime",
        "v2_schema",
    ),
    "first_course_record_diagnosis": (
        "diagnosis_id",
        "diagnosis_type",
        "diagnosis_no",
        "diagnosis_name",
        "diagnosis_code",
        "diagnosis_main",
        "diagnosis_time",
        "diagnosis_datetime",
        "diagnosis_uptime",
        "v2_schema",
    ),
    "mr_diagnosis": (
        "diagnosis_id",
        "diagnosis_type",
        "diagnosis_no",
        "diagnosis_name",
        "diagnosis_code",
        "diagnosis_main",
        "diagnosis_time",
        "diagnosis_datetime",
        "diagnosis_uptime",
        "v2_schema",
    ),
    "discharge_record_diagnosis": (
        "diagnosis_id",
        "diagnosis_type",
        "diagnosis_no",
        "diagnosis_name",
        "diagnosis_code",
        "diagnosis_main",
        "diagnosis_time",
        "diagnosis_datetime",
        "diagnosis_uptime",
        "v2_schema",
    ),
    "surgery_record": (
        "dept_name",
        "ward_name",
        "submitter",
        "surgeon_sign",
        "presurg_summary",
        "surgery_name",
        "surgery_code",
        "surgery_level",
        "surgical_level",
        "surgeon",
        "first_assistant",
        "second_assistant",
        "anesthesiologist",
        "anesthesia_method",
        "preoperative_diagnosis",
        "intraoperative_diagnosis",
        "postoperative_diagnosis",
        "surgery_process",
        "surgical_incisionheal_level",
        "surgery_begin_time",
        "surgery_end_time",
        "surgery_begin_datetime",
        "surgery_end_datetime",
        "blood_loss",
        "other_content",
        "v2_schema",
    ),
    # 申请号只用于稳定文书引用，不作为客户侧正文展示字段。
    "surgery_application": (
        "application_id",
        "order_id",
    ),
    "presurg_discussion": (
        "discuss_staff",
        "host_summary",
        "host_name",
        "discuss_place",
        "discuss_time",
        "v2_schema",
    ),
    "exam_master": (
        "exam_id",
        "order_id",
        "exam_no",
        "exam_name",
        "item_name",
        "item_code",
        "exam_type",
        "exam_reason",
        "body_part",
        "request_dept",
        "request_time",
        "request_datetime",
        "schedule_time",
        "received_time",
        "exam_time",
        "performed_dept",
        "report_datetime",
        "report_time",
        "device_information",
        "exam_result_status",
        "exam_result",
        "exam_impression",
        "exam_conclusion",
        "exam_findings",
        "diagnosis",
        "findings",
        "impression",
        "conclusion",
        "result",
    ),
    "labtest_master": (
        "test_id",
        "order_id",
        "test_no",
        "labtest_subject",
        "labtest_cause",
        "specimen",
        "request_dept",
        "request_physician",
        "request_datetime",
        "report_datetime",
        "report_time",
        "reporter",
        "verifier",
        "labtest_result_status",
    ),
    "labtest_item_report": (
        "test_id",
        "test_no",
        "item_id",
        "item_name",
        "item_code",
        "item_abbreviation",
        "result",
        "unit",
        "referencevalue_min",
        "referencevalue_max",
        "reference_range",
        "abnormal_indicator",
        "report_status",
        "report_datetime",
        "report_time",
        "item_no",
    ),
    "inpat_drug_order": (
        "order_id",
        "order_type",
        "order_class",
        "order_item_name",
        "order_item",
        "drug_name",
        "generic_name",
        "brand_name",
        "specification",
        "drug_specification",
        "dosage",
        "dose",
        "dose_unit",
        "frequency",
        "drug_frequency",
        "route",
        "drug_apply_method",
        "start_time",
        "planned_start_datetime",
        "planned_end_datetime",
        "stop_time",
        "status",
        "repeat_indicator",
        "prescribed_datetime",
        "prescribed_doctor",
        "single_dose",
        "single_dose_unit",
        "order_status",
    ),
    "inpat_nondrug_order": (
        "order_id",
        "order_type",
        "order_class",
        "order_item_name",
        "order_item",
        "item_name",
        "order_name",
        "dosage",
        "dose",
        "dose_unit",
        "frequency",
        "route",
        "start_time",
        "planned_start_datetime",
        "planned_end_datetime",
        "stop_time",
        "status",
        "repeat_indicator",
        "prescribed_datetime",
        "prescribed_doctor",
        "quantity",
        "quantity_unit",
        "order_status",
    ),
    "inpat_prescription": (
        "prescription_id",
        "order_type",
        "order_status",
        "is_deleted",
        "prescribed_datetime",
        "order_time",
        "prescribe_time",
        "prescribed_doctor",
        "doctor_name",
        "dept_name",
        "create_time",
    ),
    "inpat_prescription_item": (
        "prescription_id",
        "prescription_item_id",
        "item_id",
        "generic_name",
        "brand_name",
        "drug_specification",
        "specification",
        "spec",
        "single_dose",
        "single_dose_unit",
        "dose",
        "dosage",
        "dose_unit",
        "drug_apply_method",
        "route",
        "administration_route",
        "drug_frequency",
        "frequency",
        "dose_form",
        "is_deleted",
    ),
    "inpat_bill_item": (
        "bill_item_id",
        "order_id",
        "item_type",
        "medical_catalog_name",
        "medinsur_catalog_name",
        "item_specification",
        "quantity",
        "quantity_unit",
        "cost",
        "charge",
        "billing_datetime",
        "order_dept_name",
        "executive_dept_name",
        "record_content",
    ),
    "pathology_exam_master": (
        "pathology_exam_id",
        "pathology_id",
        "clinical_history",
        "surgery_name",
        "specimen_name",
        "request_dept",
        "request_physician",
        "request_datetime",
        "record_content",
    ),
    "pathology_exam_report": (
        "pathology_exam_id",
        "pathology_id",
        "specimen_name",
        "eye_findings",
        "microscope_findings",
        "diagnosis",
        "report_status",
        "report_datetime",
        "reporter",
        "review_datetime",
        "reviewer",
        "record_content",
    ),
    "blood_application": (
        "application_id",
        "inpat_no",
        "dept_name",
        "name",
        "sex",
        "age_year",
        "patient_bloodtype_abo",
        "patient_bloodtype_rhd",
        "transfuse_variety",
        "transfuse_volume",
        "transfuse_volume_unit",
        "request_datetime",
        "physician_name",
        "apply_no",
        "blood_type",
        "blood_component",
        "blood_product",
        "blood_amount",
        "blood_unit",
        "apply_datetime",
        "application_datetime",
        "apply_doctor",
        "apply_dept_name",
        "transfusion_reason",
        "reason_for_blood",
        "hemoglobin",
        "hematocrit",
        "rbc",
        "prothrombin_time",
        "partial_thromboplastin_time",
        "fibrinogen",
        "albumin",
        "teg",
        "platelet_antibody",
        "rbc_antibody",
        "diagnosis",
        "record_content",
    ),
    "docpat_commu_record": (
        "record_time",
        "record_datetime",
        "document_title",
        "communication_topic",
        "communication_content",
        "communicate_content",
        "record_content",
        "recorder",
        "signer",
    ),
    "postane_surveil_record": (
        "record_time",
        "record_datetime",
        "document_title",
        "surveil_content",
        "visit_content",
        "record_content",
        "anesthesia_method",
        "anesthesiologist",
    ),
}

_SECTION_LABELS: dict[str, str] = {
    "chief_complaint": "主诉",
    "history_of_present_illness": "现病史",
    "past_history": "既往史",
    "personal_history": "个人史",
    "marital_delivery_history": "婚育史",
    "menstrual_history": "月经史",
    "family_history": "家族史",
    "checkup": "体格检查",
    "checkup_special": "专科检查",
    "assist_exam": "辅助检查",
    "case_characteristic": "病例特点",
    "diagnose_based_on": "诊断依据",
    "differential_diagnosis": "鉴别诊断",
    "treatment_plan": "诊疗计划",
    "admission_condition": "入院情况",
    "treatment_course": "诊疗经过",
    "death_datetime": "死亡时间",
    "death_reason": "死亡原因",
    "transfer_purpose": "转科目的",
    "transfer_treatment_plan": "转入诊疗计划",
    "current_situation": "目前情况",
    "note": "注意事项",
    "discharge_condition": "出院情况",
    "discharge_order": "出院医嘱",
    "positive_assist_exam": "重要辅助检查结果",
    "generic_name": "药品名称",
    "brand_name": "商品名",
    "drug_specification": "规格",
    "drug_frequency": "频次",
    "drug_apply_method": "给药途径",
    "single_dose": "单次剂量",
    "single_dose_unit": "剂量单位",
    "repeat_indicator": "长临标识",
    "prescribed_datetime": "下达时间",
    "prescribed_doctor": "下达医生",
    "order_status": "医嘱状态",
    "order_name": "医嘱名称",
    "quantity": "数量",
    "quantity_unit": "数量单位",
    "bill_item_id": "费用明细号",
    "item_type": "项目类别",
    "medical_catalog_name": "医疗目录名称",
    "medinsur_catalog_name": "医保目录名称",
    "item_specification": "项目规格",
    "cost": "应收金额",
    "charge": "实收金额",
    "billing_datetime": "费用发生时间",
    "order_dept_name": "开单科室",
    "executive_dept_name": "执行科室",
    "exam_id": "检查编号",
    "exam_type": "检查类型",
    "exam_reason": "检查原因",
    "request_time": "申请时间",
    "exam_time": "检查时间",
    "report_time": "报告时间",
    "exam_result_status": "报告状态",
    "test_id": "检验编号",
    "labtest_subject": "检验项目",
    "labtest_cause": "检验原因",
    "specimen": "标本",
    "labtest_result_status": "报告状态",
    "pathology_exam_id": "病理申请序号",
    "pathology_id": "病理号",
    "clinical_history": "临床病史",
    "specimen_name": "标本名称",
    "request_dept": "申请科室",
    "request_physician": "申请医师",
    "request_datetime": "申请时间",
    "eye_findings": "肉眼所见",
    "microscope_findings": "镜下所见",
    "diagnosis": "病理诊断",
    "report_status": "报告状态",
    "report_datetime": "报告时间",
    "reporter": "报告者",
    "review_datetime": "审核时间",
    "reviewer": "审核者",
    "application_id": "申请号",
    "inpat_no": "住院号",
    "dept_name": "科室",
    "name": "患者姓名",
    "sex": "性别",
    "age_year": "年龄",
    "patient_bloodtype_abo": "ABO血型",
    "patient_bloodtype_rhd": "Rh血型",
    "transfuse_variety": "输血品种",
    "transfuse_volume": "输血剂量",
    "transfuse_volume_unit": "剂量单位",
    "physician_name": "申请医师",
    "reason_for_blood": "输血申请理由",
    "hemoglobin": "血红蛋白",
    "hematocrit": "红细胞压积",
    "rbc": "红细胞计数",
    "prothrombin_time": "凝血酶原时间",
    "partial_thromboplastin_time": "部分凝血活酶时间",
    "fibrinogen": "纤维蛋白原",
    "albumin": "白蛋白",
    "teg": "血栓弹力图",
    "platelet_antibody": "血小板抗体",
    "rbc_antibody": "红细胞抗体",
    "request_surgery_datetime": "申请手术时间",
    "surgery_name": "手术名称",
    "surgery_code": "手术编码",
    "surgery_level": "手术等级",
    "anesthesia_method": "麻醉方式",
    "surgeon": "手术医师",
}

_DOC_TYPE_LABELS: dict[str, str] = {
    "admission_record": "入院记录",
    "admission_record_diagnosis": "入院记录诊断",
    "first_course_record": "首次病程记录",
    "first_course_record_diagnosis": "首次病程诊断",
    "mr_diagnosis": "病案首页诊断",
    "daily_course_record": "日常病程记录",
    "senior_course_record": "上级医师查房记录",
    "consultation_record": "会诊记录",
    "summary_record": "阶段小结",
    "handoff_record": "交班记录",
    "handover_record": "接班记录",
    "diffcase_discussion_record": "疑难病例讨论记录",
    "surgery_record": "手术记录",
    "postsurg_firstcourse_record": "术后首次病程记录",
    "rescue_record": "抢救记录",
    "transfer_in_record": "转入记录",
    "transfer_out_record": "转出记录",
    "bloodtrans_record": "输血记录",
    "nursing_record": "护理记录",
    "discharge_record": "出院记录",
    "discharge_record_diagnosis": "出院记录诊断",
    "exam_master": "检查结果",
    "exam_item_report": "检查结果",
    "pathology_exam_master": "病理检查申请单",
    "pathology_exam_report": "病理检查报告",
    "labtest_master": "检验申请单",
    "labtest_item_report": "检验报告",
    "inpat_drug_order": "长期医嘱",
    "inpat_nondrug_order": "临时医嘱",
    "inpat_bill_item": "住院费用/执行明细",
    "blood_application": "输血申请单",
    "surgery_application": "手术申请单",
    "docpat_commu_record": "医患沟通记录",
    "postane_surveil_record": "麻醉术后访视记录",
    "exam_attention_report": "检查关注摘要",
    "lab_attention_report": "检验关注摘要",
}

_RECORD_DIAGNOSIS_TYPES = {
    "admission_record_diagnosis",
    "discharge_record_diagnosis",
    "first_course_record_diagnosis",
    "mr_diagnosis",
}


@dataclass(frozen=True)
class AssemblyFieldSpec:
    key: str
    required: bool = False


@dataclass(frozen=True)
class AssembledSection:
    section_key: str
    section_label: str
    text: str
    source_field: str
    order_index: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DocumentSourceField:
    source_table: str
    source_field: str
    source_path: str | None
    used: bool
    raw_value_preview: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AssembledDocument:
    document_type: str
    document_id: str
    document_title: str
    record_time: str | None
    submit_time: str | None
    last_modified_time: str | None
    display_time: str | None
    assembled_text: str
    sections: list[AssembledSection]
    source_fields: list[DocumentSourceField]
    assembly_status: str
    data_quality_flags: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_type": self.document_type,
            "document_id": self.document_id,
            "document_title": self.document_title,
            "record_time": self.record_time,
            "submit_time": self.submit_time,
            "last_modified_time": self.last_modified_time,
            "display_time": self.display_time,
            "assembled_text": self.assembled_text,
            "sections": [section.to_dict() for section in self.sections],
            "source_fields": [field.to_dict() for field in self.source_fields],
            "assembly_status": self.assembly_status,
            "data_quality_flags": list(self.data_quality_flags),
        }


_MULTI_FIELD_RULES: dict[str, tuple[AssemblyFieldSpec, ...]] = {
    "admission_record": (
        AssemblyFieldSpec("chief_complaint", required=True),
        AssemblyFieldSpec("history_of_present_illness", required=True),
        AssemblyFieldSpec("past_history"),
        AssemblyFieldSpec("personal_history"),
        AssemblyFieldSpec("marital_delivery_history"),
        AssemblyFieldSpec("menstrual_history"),
        AssemblyFieldSpec("family_history"),
        AssemblyFieldSpec("checkup", required=True),
        AssemblyFieldSpec("checkup_special"),
        AssemblyFieldSpec("assist_exam", required=True),
    ),
    "first_course_record": (
        AssemblyFieldSpec("case_characteristic", required=True),
        AssemblyFieldSpec("diagnose_based_on", required=True),
        AssemblyFieldSpec("differential_diagnosis", required=True),
        AssemblyFieldSpec("treatment_plan", required=True),
    ),
    "discharge_record": (
        AssemblyFieldSpec("admission_condition", required=True),
        AssemblyFieldSpec("positive_assist_exam"),
        AssemblyFieldSpec("treatment_course", required=True),
        AssemblyFieldSpec("discharge_condition", required=True),
        AssemblyFieldSpec("discharge_order", required=True),
    ),
    "death_record": tuple(AssemblyFieldSpec(key) for key in INDEPENDENT_DOCUMENT_FIELDS["death_record"]),
    "transfer_in_record": (
        AssemblyFieldSpec("transfer_purpose", required=True),
        AssemblyFieldSpec("admission_condition"),
        AssemblyFieldSpec("chief_complaint"),
        AssemblyFieldSpec("treatment_course", required=True),
        AssemblyFieldSpec("transfer_treatment_plan", required=True),
        AssemblyFieldSpec("current_situation"),
        AssemblyFieldSpec("note"),
    ),
    "transfer_out_record": (
        AssemblyFieldSpec("transfer_purpose", required=True),
        AssemblyFieldSpec("admission_condition"),
        AssemblyFieldSpec("chief_complaint"),
        AssemblyFieldSpec("treatment_course", required=True),
        AssemblyFieldSpec("current_situation", required=True),
        AssemblyFieldSpec("note"),
    ),
    "inpat_drug_order": (
        AssemblyFieldSpec("repeat_indicator"),
        AssemblyFieldSpec("generic_name"),
        AssemblyFieldSpec("brand_name"),
        AssemblyFieldSpec("drug_specification"),
        AssemblyFieldSpec("single_dose"),
        AssemblyFieldSpec("single_dose_unit"),
        AssemblyFieldSpec("drug_frequency"),
        AssemblyFieldSpec("drug_apply_method"),
        AssemblyFieldSpec("prescribed_datetime"),
        AssemblyFieldSpec("prescribed_doctor"),
        AssemblyFieldSpec("order_status"),
    ),
    "inpat_nondrug_order": (
        AssemblyFieldSpec("repeat_indicator"),
        AssemblyFieldSpec("order_type"),
        AssemblyFieldSpec("order_name"),
        AssemblyFieldSpec("quantity"),
        AssemblyFieldSpec("quantity_unit"),
        AssemblyFieldSpec("frequency"),
        AssemblyFieldSpec("prescribed_datetime"),
        AssemblyFieldSpec("prescribed_doctor"),
        AssemblyFieldSpec("order_status"),
    ),
    "inpat_bill_item": (
        AssemblyFieldSpec("order_id"),
        AssemblyFieldSpec("item_type"),
        AssemblyFieldSpec("medical_catalog_name"),
        AssemblyFieldSpec("medinsur_catalog_name"),
        AssemblyFieldSpec("item_specification"),
        AssemblyFieldSpec("quantity"),
        AssemblyFieldSpec("quantity_unit"),
        AssemblyFieldSpec("cost"),
        AssemblyFieldSpec("charge"),
        AssemblyFieldSpec("billing_datetime"),
        AssemblyFieldSpec("order_dept_name"),
        AssemblyFieldSpec("executive_dept_name"),
    ),
    "exam_master": (
        AssemblyFieldSpec("exam_id"),
        AssemblyFieldSpec("exam_type"),
        AssemblyFieldSpec("exam_reason"),
        AssemblyFieldSpec("request_dept"),
        AssemblyFieldSpec("request_physician"),
        AssemblyFieldSpec("performed_dept"),
        AssemblyFieldSpec("request_time"),
        AssemblyFieldSpec("exam_time"),
        AssemblyFieldSpec("report_time"),
        AssemblyFieldSpec("exam_result_status"),
        AssemblyFieldSpec("record_content"),
    ),
    "labtest_master": (
        AssemblyFieldSpec("test_id"),
        AssemblyFieldSpec("labtest_subject"),
        AssemblyFieldSpec("labtest_cause"),
        AssemblyFieldSpec("specimen"),
        AssemblyFieldSpec("request_dept"),
        AssemblyFieldSpec("request_physician"),
        AssemblyFieldSpec("request_datetime"),
        AssemblyFieldSpec("report_datetime"),
        AssemblyFieldSpec("labtest_result_status"),
        AssemblyFieldSpec("record_content"),
    ),
    "pathology_exam_master": (
        AssemblyFieldSpec("pathology_exam_id"),
        AssemblyFieldSpec("pathology_id"),
        AssemblyFieldSpec("clinical_history"),
        AssemblyFieldSpec("surgery_name"),
        AssemblyFieldSpec("specimen_name"),
        AssemblyFieldSpec("request_dept"),
        AssemblyFieldSpec("request_physician"),
        AssemblyFieldSpec("request_datetime"),
        AssemblyFieldSpec("record_content"),
    ),
    "pathology_exam_report": (
        AssemblyFieldSpec("pathology_exam_id"),
        AssemblyFieldSpec("pathology_id"),
        AssemblyFieldSpec("specimen_name"),
        AssemblyFieldSpec("eye_findings"),
        AssemblyFieldSpec("microscope_findings"),
        AssemblyFieldSpec("diagnosis"),
        AssemblyFieldSpec("report_status"),
        AssemblyFieldSpec("report_datetime"),
        AssemblyFieldSpec("reporter"),
        AssemblyFieldSpec("review_datetime"),
        AssemblyFieldSpec("reviewer"),
        AssemblyFieldSpec("record_content"),
    ),
    "blood_application": (
        AssemblyFieldSpec("inpat_no"),
        AssemblyFieldSpec("dept_name"),
        AssemblyFieldSpec("name"),
        AssemblyFieldSpec("sex"),
        AssemblyFieldSpec("age_year"),
        AssemblyFieldSpec("patient_bloodtype_abo"),
        AssemblyFieldSpec("patient_bloodtype_rhd"),
        AssemblyFieldSpec("transfuse_variety"),
        AssemblyFieldSpec("transfuse_volume"),
        AssemblyFieldSpec("transfuse_volume_unit"),
        AssemblyFieldSpec("request_datetime"),
        AssemblyFieldSpec("physician_name"),
        AssemblyFieldSpec("apply_no"),
        AssemblyFieldSpec("blood_type"),
        AssemblyFieldSpec("blood_component"),
        AssemblyFieldSpec("blood_product"),
        AssemblyFieldSpec("blood_amount"),
        AssemblyFieldSpec("blood_unit"),
        AssemblyFieldSpec("apply_datetime"),
        AssemblyFieldSpec("application_datetime"),
        AssemblyFieldSpec("apply_doctor"),
        AssemblyFieldSpec("apply_dept_name"),
        AssemblyFieldSpec("transfusion_reason"),
        AssemblyFieldSpec("reason_for_blood"),
        AssemblyFieldSpec("hemoglobin"),
        AssemblyFieldSpec("hematocrit"),
        AssemblyFieldSpec("rbc"),
        AssemblyFieldSpec("prothrombin_time"),
        AssemblyFieldSpec("partial_thromboplastin_time"),
        AssemblyFieldSpec("fibrinogen"),
        AssemblyFieldSpec("albumin"),
        AssemblyFieldSpec("teg"),
        AssemblyFieldSpec("platelet_antibody"),
        AssemblyFieldSpec("rbc_antibody"),
        AssemblyFieldSpec("diagnosis"),
    ),
    "surgery_application": (
        AssemblyFieldSpec("request_datetime"),
        AssemblyFieldSpec("request_physician"),
        AssemblyFieldSpec("request_dept"),
        AssemblyFieldSpec("request_surgery_datetime"),
        AssemblyFieldSpec("surgery_name"),
        AssemblyFieldSpec("surgery_code"),
        AssemblyFieldSpec("surgery_level"),
        AssemblyFieldSpec("anesthesia_method"),
        AssemblyFieldSpec("surgeon"),
        AssemblyFieldSpec("record_content"),
    ),
    "docpat_commu_record": (
        AssemblyFieldSpec("record_time"),
        AssemblyFieldSpec("communication_topic"),
        AssemblyFieldSpec("communication_content"),
        AssemblyFieldSpec("communicate_content"),
        AssemblyFieldSpec("record_content"),
        AssemblyFieldSpec("recorder"),
        AssemblyFieldSpec("signer"),
    ),
    "postane_surveil_record": (
        AssemblyFieldSpec("record_time"),
        AssemblyFieldSpec("surveil_content"),
        AssemblyFieldSpec("visit_content"),
        AssemblyFieldSpec("record_content"),
        AssemblyFieldSpec("anesthesia_method"),
        AssemblyFieldSpec("anesthesiologist"),
    ),
}

_SURGERY_FIELD_ORDER: tuple[tuple[str, str], ...] = (
    ("record_time", "记录时间"),
    ("dept_name", "科室"),
    ("ward_name", "病房"),
    ("submitter", "记录者"),
    ("surgeon_sign", "手术医生签名"),
    ("presurg_summary", "术前小结"),
    ("surgery_name", "手术项目"),
    ("surgery_code", "手术编码"),
    ("surgery_level", "手术等级"),
    ("surgeon", "手术医师"),
    ("first_assistant", "手术I助"),
    ("second_assistant", "手术II助"),
    ("anesthesiologist", "麻醉医师"),
    ("anesthesia_method", "麻醉方式"),
    ("preoperative_diagnosis", "术前诊断"),
    ("intraoperative_diagnosis", "术中诊断"),
    ("postoperative_diagnosis", "术后诊断"),
    ("surgery_process", "手术经过"),
    ("surgery_begin_datetime", "手术开始时间（源字段）"),
    ("surgery_end_datetime", "手术结束时间（源字段）"),
    ("record_datetime", "记录时间"),
    ("submit_datetime", "提交时间"),
    ("last_modified_datetime", "修改时间"),
    ("surgical_incisionheal_level", "切口愈合等级"),
    ("surgery_begin_time", "手术开始时间"),
    ("surgery_end_time", "手术结束时间"),
    ("blood_loss", "失血量"),
    ("other_content", "其他内容"),
    ("record_content", "记录内容"),
)


def _normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _extract_from_json_like(value: Any) -> str:
    if isinstance(value, list):
        parts = [_extract_from_json_like(item) for item in value]
        return "\n".join(item for item in parts if item).strip()
    if isinstance(value, dict):
        for key in ("original_text", "text", "content", "record_content"):
            candidate = _normalize_text(value.get(key))
            if candidate:
                return candidate
        parts = [_extract_from_json_like(item) for item in value.values()]
        return "\n".join(item for item in parts if item).strip()
    return _normalize_text(value)


def _extract_field_text(row: dict[str, Any], field_name: str) -> str:
    if field_name not in row:
        return ""
    value = row.get(field_name)
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return _extract_from_json_like(value)
    text_value = _normalize_text(value)
    if not text_value:
        return ""
    if text_value[:1] in {"{", "["}:
        try:
            return _extract_from_json_like(json.loads(text_value))
        except Exception:
            return text_value
    return text_value


def _extract_v2_field_text(row: dict[str, Any], field_name: str) -> str:
    raw = row.get("v2_schema")
    if raw is None:
        return ""
    try:
        payload = raw if isinstance(raw, dict) else json.loads(str(raw))
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    value = payload.get(field_name)
    if value is None:
        return ""
    return _extract_from_json_like(value)


def _is_non_content_placeholder(text: str) -> bool:
    value = _normalize_text(text)
    return value in {"无", "暂无", "未记录", "未填写", "N/A", "-"}


def _merge_field_text(row: dict[str, Any], *field_names: str) -> str:
    for field_name in field_names:
        direct = _extract_field_text(row, field_name)
        if direct:
            return direct
        via_v2 = _extract_v2_field_text(row, field_name)
        if via_v2:
            return via_v2
    return ""


def _assemble_surgery_record_text(payload: dict[str, Any]) -> str:
    record_content = _merge_field_text(payload, "record_content")
    surgery_process = _merge_field_text(payload, "surgery_process")
    if not surgery_process:
        # 个别数据将术中过程写入 postsurg_firstcourse，不在 surgery_record；这里保持空串即可。
        surgery_process = ""

    # 身份、提交时间和模板标签不能单独证明存在临床内容。
    substantive_fields = (
        "record_content", "surgery_process", "presurg_summary", "surgery_name", "surgery_code",
        "preoperative_diagnosis", "intraoperative_diagnosis", "postoperative_diagnosis",
        "blood_loss", "other_content", "anesthesia_method",
    )
    if not any((value := _merge_field_text(payload, key)) and not _is_non_content_placeholder(value)
               for key in substantive_fields):
        return ""
    lines = [
        f"记录时间: {_merge_field_text(payload, 'record_time', 'record_datetime')}",
        f"提交时间: {_merge_field_text(payload, 'submit_datetime', 'submit_time')}",
        f"修改时间: {_merge_field_text(payload, 'last_modified_datetime', 'last_modified_time')}",
        f"科室: {_merge_field_text(payload, 'dept_name')}",
        f"病房: {_merge_field_text(payload, 'ward_name', 'ward_no')}",
        f"记录者: {_merge_field_text(payload, 'submitter', 'recorder_sign')}",
        f"手术医生签名: {_merge_field_text(payload, 'surgeon_sign')}",
        f"术前小结: {_merge_field_text(payload, 'presurg_summary')}",
        f"手术项目: {_merge_field_text(payload, 'surgery_name')}",
        f"手术编码: {_merge_field_text(payload, 'surgery_code')}",
        f"手术等级: {_merge_field_text(payload, 'surgery_level', 'surgical_level')}",
        f"手术医师: {_merge_field_text(payload, 'surgeon')}",
        f"手术I助: {_merge_field_text(payload, 'first_assistant')}",
        f"手术II助: {_merge_field_text(payload, 'second_assistant')}",
        f"麻醉医师: {_merge_field_text(payload, 'anesthesiologist')}",
        f"麻醉方式: {_merge_field_text(payload, 'anesthesia_method')}",
        f"术前诊断: {_merge_field_text(payload, 'preoperative_diagnosis')}",
        f"术中诊断: {_merge_field_text(payload, 'intraoperative_diagnosis')}",
        f"术后诊断: {_merge_field_text(payload, 'postoperative_diagnosis')}",
        f"手术经过: {surgery_process}",
        f"切口愈合等级: {_merge_field_text(payload, 'surgical_incisionheal_level')}",
        f"手术开始时间: {_merge_field_text(payload, 'surgery_begin_time')}",
        f"手术结束时间: {_merge_field_text(payload, 'surgery_end_time')}",
        f"手术开始时间（源字段）: {_merge_field_text(payload, 'surgery_begin_datetime')}",
        f"手术结束时间（源字段）: {_merge_field_text(payload, 'surgery_end_datetime')}",
        f"失血量: {_merge_field_text(payload, 'blood_loss')}",
        f"其他内容: {_merge_field_text(payload, 'other_content')}",
        f"记录内容: {record_content}",
    ]
    return "\n".join(lines).strip()


def _build_surgery_source_fields(payload: dict[str, Any]) -> list[DocumentSourceField]:
    fields: list[DocumentSourceField] = []
    for field_name, _label in _SURGERY_FIELD_ORDER:
        field_value = _merge_field_text(payload, field_name)
        fields.append(
            DocumentSourceField(
                source_table="surgery_record",
                source_field=field_name,
                source_path=None,
                used=True,
                raw_value_preview=field_value,
            )
        )
    return fields


def _assemble_record_diagnosis_text(payload: dict[str, Any]) -> str:
    diagnosis_type = _merge_field_text(payload, "diagnosis_type")
    diagnosis_name = _merge_field_text(payload, "diagnosis_name")
    diagnosis_code = _merge_field_text(payload, "diagnosis_code")
    if not (diagnosis_name or diagnosis_code):
        return ""

    diagnosis_main = _merge_field_text(payload, "diagnosis_main")
    diagnosis_time = _merge_field_text(payload, "diagnosis_time", "diagnosis_datetime", "record_time", "update_time")

    lines: list[str] = []
    if diagnosis_type:
        lines.append(f"诊断类型: {diagnosis_type}")
    if diagnosis_name:
        lines.append(f"诊断名称: {diagnosis_name}")
    if diagnosis_code:
        lines.append(f"诊断编码: {diagnosis_code}")
    if diagnosis_main:
        lines.append(f"是否主诊断: {diagnosis_main}")
    if diagnosis_time:
        lines.append(f"诊断时间: {diagnosis_time}")
    return "\n".join(lines).strip()


def _build_record_diagnosis_source_fields(document_type: str, payload: dict[str, Any]) -> list[DocumentSourceField]:
    fields: list[DocumentSourceField] = []
    for field_name in (
        "diagnosis_type",
        "diagnosis_no",
        "diagnosis_id",
        "diagnosis_name",
        "diagnosis_code",
        "diagnosis_main",
        "diagnosis_time",
        "diagnosis_datetime",
        "update_time",
    ):
        field_value = _merge_field_text(payload, field_name)
        fields.append(
            DocumentSourceField(
                source_table=document_type,
                source_field=field_name,
                source_path=None,
                used=bool(field_value),
                raw_value_preview=field_value[:120],
            )
        )
    return fields


def _assemble_presurg_discussion_text(payload: dict[str, Any]) -> str:
    record_content = _merge_field_text(payload, "record_content")
    if record_content:
        return record_content

    parts: list[str] = []
    for label, keys in (
        ("讨论时间", ("discuss_time", "record_time")),
        ("讨论地点", ("discuss_place", "host_name")),
        ("主持人", ("host_name",)),
        ("参与人员", ("discuss_staff",)),
        ("讨论摘要", ("host_summary",)),
    ):
        value = _merge_field_text(payload, *keys)
        if value:
            parts.append(f"{label}: {value}")
    return "\n".join(parts).strip()


def _extract_direct_text(row: dict[str, Any]) -> tuple[str, str]:
    for field_name in _TEXT_CANDIDATES:
        text_value = _merge_field_text(row, field_name)
        if text_value:
            return field_name, text_value
    return "", ""


def _resolve_title(document_type: str, row: dict[str, Any], assembled_text: str) -> tuple[str, list[str]]:
    flags: list[str] = []
    if document_type == "admission_record_diagnosis":
        diagnosis_type = _merge_field_text(row, "diagnosis_type") or "诊断"
        diagnosis_no = _merge_field_text(row, "diagnosis_no", "diagnosis_id")
        suffix = f"-{diagnosis_no}" if diagnosis_no else ""
        return f"入院记录诊断-{diagnosis_type}{suffix}", flags
    if document_type == "discharge_record_diagnosis":
        diagnosis_type = _merge_field_text(row, "diagnosis_type") or "诊断"
        diagnosis_no = _merge_field_text(row, "diagnosis_no", "diagnosis_id")
        suffix = f"-{diagnosis_no}" if diagnosis_no else ""
        return f"出院记录诊断-{diagnosis_type}{suffix}", flags
    if document_type == "first_course_record_diagnosis":
        diagnosis_type = _merge_field_text(row, "diagnosis_type") or "诊断"
        diagnosis_no = _merge_field_text(row, "diagnosis_no", "diagnosis_id")
        suffix = f"-{diagnosis_no}" if diagnosis_no else ""
        return f"首次病程诊断-{diagnosis_type}{suffix}", flags
    if document_type == "mr_diagnosis":
        diagnosis_type = _merge_field_text(row, "diagnosis_type") or "诊断"
        diagnosis_no = _merge_field_text(row, "diagnosis_no", "diagnosis_id")
        suffix = f"-{diagnosis_no}" if diagnosis_no else ""
        return f"病案首页诊断-{diagnosis_type}{suffix}", flags

    raw_title = _normalize_text(row.get("document_title"))
    if raw_title:
        return raw_title, flags
    if assembled_text:
        first_line = assembled_text.splitlines()[0].strip()
        match = re.match(r"^([^：:\n]{2,60}(?:记录|查房))(?:[:：，。,、\s]|$)", first_line)
        if not match:
            match = re.search(r"([^：:\n]{2,60}(?:记录|查房))", first_line)
        if match:
            flags.append("missing_source_title")
            return match.group(1).strip(), flags
    flags.append("missing_source_title")
    flags.append("fallback_title")
    return _DOC_TYPE_LABELS.get(document_type, document_type), flags


def _resolve_display_times(
    document_type: str,
    row: dict[str, Any],
) -> tuple[str | None, str | None, str | None, str | None]:
    record_time = _normalize_text(
        row.get("record_time") or row.get("record_datetime") or row.get("round_datetime")
    ) or None
    submit_time = _normalize_text(row.get("submit_datetime") or row.get("submit_time")) or None
    last_modified_time = _normalize_text(
        row.get("last_modified_datetime") or row.get("last_modified_time")
    ) or None
    order_display_time = ""
    if document_type in {"inpat_drug_order", "inpat_nondrug_order"}:
        # 医嘱没有通用 record_time 时，展示层仍应呈现来源提供的业务时间。
        # 开始时间优先；只有未提供时才回退到开立/下达时间，避免把两者混为同一事实字段。
        order_display_time = _normalize_text(
            row.get("start_time") or row.get("order_time") or row.get("prescribed_datetime")
        )
    elif document_type == "surgery_application":
        # 手术申请单没有通用记录时间时，申请时间是最接近该申请事件的展示时间。
        order_display_time = _normalize_text(row.get("request_datetime"))
    elif document_type == "blood_application":
        order_display_time = _normalize_text(
            row.get("request_datetime")
            or row.get("apply_datetime")
            or row.get("application_datetime")
        )
    elif document_type == "exam_master":
        order_display_time = _normalize_text(
            row.get("report_time")
            or row.get("exam_time")
            or row.get("request_time")
        )
    elif document_type == "labtest_master":
        order_display_time = _normalize_text(
            row.get("report_datetime") or row.get("request_datetime")
        )
    display_time = (
        record_time
        or order_display_time
        or submit_time
        or last_modified_time
        or _normalize_text(row.get("update_time"))
        or None
    )
    return record_time, submit_time, last_modified_time, display_time


def _resolve_document_id(document_type: str, payload: dict[str, Any]) -> str:
    document_id = _normalize_text(payload.get("document_id"))
    if document_type in _RECORD_DIAGNOSIS_TYPES:
        diagnosis_id = _merge_field_text(payload, "diagnosis_id", "diagnosis_no")
        if document_id and diagnosis_id:
            return f"{document_id}::diagnosis::{diagnosis_id}"
        return diagnosis_id or document_id
    if document_type in {"pathology_exam_master", "pathology_exam_report"}:
        # 病理表的稳定行主键是 pathology_exam_id，不是通用 document_id。
        # 两个领域包会复用同一病理行；缺少该回退时，展示层只能按包内序号生成
        # 临时键，因而无法折叠跨领域重复投影。
        return document_id or _normalize_text(payload.get("pathology_exam_id"))
    if document_type in {"surgery_application", "blood_application"}:
        return document_id or _merge_field_text(payload, "application_id", "order_id")
    if document_type in {"inpat_drug_order", "inpat_nondrug_order"}:
        return document_id or _normalize_text(payload.get("order_id"))
    if document_type == "exam_master":
        return document_id or _merge_field_text(payload, "exam_id", "order_id")
    if document_type == "labtest_master":
        return document_id or _merge_field_text(payload, "test_id", "order_id")
    return document_id


def build_document_select_columns(document_type: str, available_columns: set[str]) -> list[str]:
    selected: list[str] = []
    for column_name in COMMON_META_FIELDS:
        if column_name in available_columns and column_name not in selected:
            selected.append(column_name)
    if document_type in _MULTI_FIELD_RULES:
        for spec in _MULTI_FIELD_RULES[document_type]:
            if spec.key in available_columns and spec.key not in selected:
                selected.append(spec.key)
    for field_name in _TEXT_CANDIDATES:
        if field_name in available_columns and field_name not in selected:
            selected.append(field_name)
    if document_type in _MULTI_FIELD_RULES and "v2_schema" in available_columns and "v2_schema" not in selected:
        selected.append("v2_schema")
    for field_name in (
        *_SPECIAL_SELECT_FIELDS.get(document_type, ()),
        *INDEPENDENT_DOCUMENT_FIELDS.get(document_type, ()),
    ):
        if field_name in available_columns and field_name not in selected:
            selected.append(field_name)
    return selected


def assemble_document(document_type: str, row: dict[str, Any] | None) -> AssembledDocument:
    payload = dict(row or {})
    source_fields: list[DocumentSourceField] = []
    sections: list[AssembledSection] = []
    flags: list[str] = []

    if document_type in _RECORD_DIAGNOSIS_TYPES:
        assembled_text = _assemble_record_diagnosis_text(payload)
        source_fields.extend(_build_record_diagnosis_source_fields(document_type, payload))
        if assembled_text:
            section_label = _DOC_TYPE_LABELS.get(document_type, "诊断")
            sections.append(
                AssembledSection(
                    section_key=document_type,
                    section_label=section_label,
                    text=assembled_text,
                    source_field=document_type,
                    order_index=0,
                )
            )
    elif document_type == "surgery_record":
        assembled_text = _assemble_surgery_record_text(payload)
        if assembled_text:
            source_fields.extend(_build_surgery_source_fields(payload))
        if _is_non_content_placeholder(_merge_field_text(payload, "record_content")):
            flags.append("record_content_placeholder")
    elif document_type == "presurg_discussion":
        assembled_text = _assemble_presurg_discussion_text(payload)
        # Keep actual source fields independently locatable. A synthesized template
        # is not a source field and must not replace an explicitly referenced field.
        for field_name, label in (
            ("record_content", "正文"),
            ("content", "正文"),
            ("host_name", "主持人"),
            ("host_summary", "主持人小结"),
            ("discuss_staff", "参加讨论者"),
            ("discuss_time", "讨论时间"),
            ("record_time", "记录时间"),
            ("discuss_place", "讨论地点"),
        ):
            raw_value = payload.get(field_name)
            value = raw_value.strip() if isinstance(raw_value, str) else ""
            if not value:
                continue
            source_fields.append(DocumentSourceField(
                source_table=document_type, source_field=field_name,
                source_path=None, used=True, raw_value_preview=value[:120],
            ))
            sections.append(AssembledSection(
                section_key=field_name, section_label=label, text=value,
                source_field=field_name, order_index=len(sections),
            ))
        # Legacy JSON/v2 content still belongs in the document display. Keep its
        # assembled template only when direct string sections cannot show it; the
        # evidence reader never treats this synthetic display section as a field.
        if assembled_text and any(
            (merged := _merge_field_text(payload, field_name))
            and not any(merged in section.text for section in sections)
            for field_name in (
                "record_content", "host_summary", "discuss_staff", "host_name",
                "discuss_place", "discuss_time", "record_time",
            )
        ):
            sections.append(AssembledSection(
                section_key="presurg_discussion_template", section_label="正文",
                text=assembled_text, source_field="presurg_discussion_template",
                order_index=len(sections),
            ))
    elif document_type in _MULTI_FIELD_RULES and not (
        document_type == "death_record" and _merge_field_text(payload, "record_content")
    ):
        texts: list[str] = []
        for index, spec in enumerate(_MULTI_FIELD_RULES[document_type]):
            text_value = _merge_field_text(payload, spec.key)
            source_fields.append(
                DocumentSourceField(
                    source_table=document_type,
                    source_field=spec.key,
                    source_path=None,
                    used=bool(text_value),
                    raw_value_preview=text_value[:120],
                )
            )
            if not text_value:
                if spec.required:
                    flags.append(f"missing_required_field:{spec.key}")
                continue
            sections.append(
                AssembledSection(
                    section_key=spec.key,
                    section_label=_SECTION_LABELS.get(spec.key, spec.key),
                    text=text_value,
                    source_field=spec.key,
                    order_index=index,
                )
            )
            texts.append(text_value)
        assembled_text = "\n".join(texts).strip()
        if document_type in {"inpat_drug_order", "inpat_nondrug_order"}:
            # 医嘱表的展示列不一定属于正文拼接字段，但必须随领域包保留，
            # 供病历查看和质控结果使用同一份结构化医嘱事实。
            source_field_names = {field.source_field for field in source_fields}
            for field_name in (
                *_SPECIAL_SELECT_FIELDS.get(document_type, ()),
                *INDEPENDENT_DOCUMENT_FIELDS.get(document_type, ()),
            ):
                if field_name in source_field_names:
                    continue
                raw_value = _normalize_text(payload.get(field_name))
                if not raw_value:
                    continue
                source_fields.append(
                    DocumentSourceField(
                        source_table=document_type,
                        source_field=field_name,
                        source_path=None,
                        used=False,
                        raw_value_preview=raw_value[:120],
                    )
                )
                source_field_names.add(field_name)
        if not assembled_text:
            source_field, assembled_text = _extract_direct_text(payload)
            if source_field:
                source_fields.append(
                    DocumentSourceField(
                        source_table=document_type,
                        source_field=source_field,
                        source_path=None,
                        used=bool(assembled_text),
                        raw_value_preview=assembled_text[:120],
                    )
                )
                sections.append(
                    AssembledSection(
                        section_key=source_field,
                        section_label=_SECTION_LABELS.get(source_field, "正文"),
                        text=assembled_text,
                        source_field=source_field,
                        order_index=len(sections),
                    )
                )
    else:
        source_field, assembled_text = _extract_direct_text(payload)
        if source_field:
            source_fields.append(
                DocumentSourceField(
                    source_table=document_type,
                    source_field=source_field,
                    source_path=None,
                    used=bool(assembled_text),
                    raw_value_preview=assembled_text[:120],
                )
            )
            sections.append(
                AssembledSection(
                    section_key=source_field,
                    section_label=_SECTION_LABELS.get(source_field, "正文"),
                    text=assembled_text,
                    source_field=source_field,
                    order_index=0,
                )
            )
        elif payload:
            flags.append("missing_primary_text")

    if document_type == "admission_record":
        # 入院时间独立于记录时间；正文回退完成后再附加，避免只有时间时丢失全文。
        admission_time = _merge_field_text(payload, "admission_datetime")
        admission_source_field = "admission_datetime"
        if not admission_time:
            admission_time = _merge_field_text(payload, "admission_time")
            admission_source_field = "admission_time"
        if admission_time:
            sections.insert(0, AssembledSection(
                section_key="admission_datetime", section_label="入院时间",
                text=admission_time, source_field=admission_source_field, order_index=-1,
            ))
            source_fields.append(DocumentSourceField(
                source_table=document_type, source_field=admission_source_field,
                source_path=None, used=True, raw_value_preview=admission_time,
            ))
            assembled_text = "\n".join(filter(None, (admission_time, assembled_text)))

    title, title_flags = _resolve_title(document_type, payload, assembled_text)
    flags.extend(title_flags)

    record_time, submit_time, last_modified_time, display_time = _resolve_display_times(document_type, payload)
    if not display_time:
        flags.append("missing_display_time")

    if not assembled_text:
        status = "empty_document"
        flags.append("empty_document")
    elif any(flag.startswith("missing_required_field:") for flag in flags):
        status = "partial"
    elif any(flag in {"missing_source_title", "missing_display_time", "missing_primary_text"} for flag in flags):
        status = "partial"
    else:
        status = "assembled"

    return AssembledDocument(
        document_type=document_type,
        document_id=_resolve_document_id(document_type, payload),
        document_title=title,
        record_time=record_time,
        submit_time=submit_time,
        last_modified_time=last_modified_time,
        display_time=display_time,
        assembled_text=assembled_text,
        sections=sections,
        source_fields=source_fields,
        assembly_status=status,
        data_quality_flags=list(dict.fromkeys(flag for flag in flags if flag)),
    )


def assemble_visit_documents(documents_by_type: dict[str, list[dict[str, Any]]]) -> list[AssembledDocument]:
    assembled: list[AssembledDocument] = []
    for document_type, rows in documents_by_type.items():
        for row in rows or []:
            assembled.append(assemble_document(document_type, row))
    assembled.sort(
        key=lambda item: (
            str(item.display_time or ""),
            str(item.document_id or ""),
            str(item.document_type or ""),
        )
    )
    return assembled
