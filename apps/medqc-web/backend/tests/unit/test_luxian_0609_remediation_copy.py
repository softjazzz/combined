from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import get_current_user
from app.core.settings import clear_settings_snapshot
from app.database import connection
from app.database.models.v36_reports import SysUser
from app.routers import qc_sichuan
from app.services.case_identity import CaseRef
from app.services.custom_qc_workspace_service import customer_safe_projection_key
from app.services.luxian_0609 import remediation_copy_control, rule_decision_settings
from app.services.luxian_0609.remediation_copy_registry import (
    ALL_REMEDIATION_COPY_SPECS,
    REMEDIATION_COPY_REGISTRY,
    REMEDIATION_COPY_RULE_IDS,
    default_enabled_luxian_0609_rule_ids,
    validate_remediation_copy_registry_against_rule_master,
)
from app.services.luxian_0609.remediation_copy_service import (
    SCHEMA_VERSION,
    build_disabled_remediation_copy_payload,
    build_remediation_copy_payload,
)
from app.services.luxian_0609.remediation_draft import REMEDIATION_DRAFT_RULE_IDS
from app.services.qc_workspace.canonical_result_store import keyed_ref


def _assert_no_middle_dot(payload: Any) -> None:
    dumped = json.dumps(payload, ensure_ascii=False)
    assert "·" not in dumped, f"Found disallowed middle dot in payload: {dumped}"


def _synthetic_item(
    rule_id: str,
    *,
    status: str = "non_compliant",
    reason_code: str = "required_field_missing",
    facts: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
    data_gap_details: dict[str, Any] | None = None,
    findings: str = "合成质控结论",
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "status": status,
        "result_status": status,
        "display_status": status,
        "reason_code": reason_code,
        "findings": findings,
        "conclusion": findings,
        "customer_display_facts": facts or {},
        "evidence": evidence
        if evidence is not None
        else [
            {
                "source_ref": "src_" + "a" * 24,
                "source_type": "daily_course_record",
                "source_label": "日常病程记录",
                "record_time": "2026-08-10 10:00:00",
                "evidence_excerpt": "合成文书摘录",
            }
        ],
        **({"data_gap_details": data_gap_details} if data_gap_details is not None else {}),
    }


def _full_synthetic_frozen_material() -> dict[str, Any]:
    """零真实 PHI 的全合成冻结材料快照。"""
    return {
        "protocol": "case-material-v1",
        "schema": "cdm",
        "tables": {
            "inpat_registration": [
                {
                    "id": "reg-1",
                    "admission_datetime": "2026-08-01 08:00:00",
                    "discharge_datetime": "2026-08-10 14:00:00",
                    "death_datetime": "2026-08-09 22:15:00",
                }
            ],
            "admission_record": [
                {
                    "document_id": "adm-1",
                    "record_time": "2026-08-01 12:00:00",
                    "chief_complaint": "反复咳嗽伴咳痰",
                    "present_illness_history": "患者5天前无明显诱因出现咳嗽、咳白黏痰，无咯血。",
                    "physical_exam": "双肺呼吸音粗，右下肺可闻及少量湿啰音。",
                    "auxiliary_exam": "门诊胸片提示右下肺斑片影。",
                    "primary_diagnosis": "社区获得性肺炎",
                }
            ],
            "first_course_record": [
                {
                    "document_id": "fc-1",
                    "record_time": "2026-08-01 13:00:00",
                    "document_title": "首次病程记录",
                    "primary_diagnosis": "社区获得性肺炎",
                    "differential_diagnosis": "急性支气管炎",
                    "record_content": "患者因咳嗽咳痰5天入院，初步考虑社区获得性肺炎。",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "dc-1",
                    "record_time": "2026-08-03 09:00:00",
                    "document_title": "日常病程记录",
                    "record_content": "患者仍有咳嗽，拟行胸部CT明确肺部渗出范围，今日予化疗方案紫杉醇静脉滴注。",
                },
                {
                    "document_id": "dc-2",
                    "record_time": "2026-08-05 09:30:00",
                    "document_title": "日常病程记录",
                    "record_content": "患者仍有咳嗽，一般情况同前，继续当前对症支持治疗。",
                },
            ],
            "senior_course_record": [
                {
                    "document_id": "sc-1",
                    "record_time": "2026-08-10 09:00:00",
                    "document_title": "副主任医师查房记录",
                    "doctor_name": "合成上级医师",
                    "doctor_title": "副主任医师",
                    "record_content": "副主任医师查房评估病情稳定，各项指标好转，同意出院并门诊随访。",
                }
            ],
            "death_record": [
                {
                    "document_id": "death-1",
                    "record_time": "2026-08-10 09:30:00",
                    "submit_time": "2026-08-10 10:00:00",
                    "death_datetime": "2026-08-09 22:15:00",
                }
            ],
            "rescue_record": [
                {
                    "document_id": "rescue-1",
                    "rescue_end_time": "2026-08-09 22:15:00",
                    "rescue_process": "持续胸外按压及气管插管机械通气，抢救无效宣布临床死亡。",
                }
            ],
            "exam_master": [
                {
                    "exam_id": "exam-1",
                    "exam_item_name": "胸部CT平扫",
                    "exam_part": "胸部",
                    "order_time": "2026-08-03 10:00:00",
                    "exam_reason": "咳嗽咳痰5天，评估肺部感染范围",
                }
            ],
            "exam_item_report": [
                {
                    "report_id": "erpt-1",
                    "exam_item_name": "胸部CT平扫",
                    "exam_part": "胸部",
                    "report_datetime": "2026-08-04 11:20:00",
                    "exam_conclusion": "右肺下叶斑片状渗出影，考虑感染性病变。",
                    "is_positive": True,
                }
            ],
            "pathology_exam_master": [
                {
                    "pathology_exam_id": "pm-1",
                    "specimen_site": "右肺下叶支气管黏膜",
                    "specimen_name": "活检组织",
                    "sampling_status": "已送检",
                    "submission_time": "2026-08-04 15:00:00",
                }
            ],
            "pathology_exam_report": [
                {
                    "pathology_exam_id": "pr-1",
                    "specimen_site": "右肺下叶",
                    "report_datetime": "2026-08-06 16:00:00",
                    "pathology_diagnosis": "慢性炎伴局部肉芽组织增生",
                }
            ],
            "microbiology_report": [
                {
                    "report_id": "mic-1",
                    "specimen_name": "痰标本",
                    "report_datetime": "2026-08-05 14:30:00",
                    "culture_result": "检出肺炎克雷伯菌",
                    "susceptibility_result": "对美罗培南敏感，对头孢曲松耐药",
                }
            ],
            "inpat_prescription": [
                {
                    "prescription_id": "rx-1",
                    "order_type": "出院带药",
                    "order_status": "已确认",
                    "prescribed_datetime": "2026-08-10 11:00:00",
                }
            ],
            "inpat_prescription_item": [
                {
                    "prescription_item_id": "rxi-1",
                    "prescription_id": "rx-1",
                    "generic_name": "阿莫西林胶囊",
                    "drug_specification": "0.25g*24粒/盒",
                    "single_dose": "0.5",
                    "single_dose_unit": "g",
                    "drug_apply_method": "口服",
                    "drug_frequency": "每日3次",
                    "duration": "共7天",
                },
                {
                    "prescription_item_id": "rxi-2",
                    "prescription_id": "rx-1",
                    "generic_name": "氨溴索片",
                    "drug_specification": "30mg*20片/盒",
                    "single_dose": "30mg*20片/盒",
                    "single_dose_unit": "",
                    "drug_apply_method": "口服",
                    "drug_frequency": "",
                    "duration": "",
                },
            ],
            "consultation_record": [
                {
                    "document_id": "cons-1",
                    "consult_dept_name": "呼吸科",
                    "consultation_time": "2026-08-04 10:00:00",
                    "consultation_opinion": "1. 建议复查胸部CT；2. 建议完善痰培养及药敏；3. 建议雾化吸入化痰。",
                }
            ],
            "inpat_drug_order": [
                {
                    "order_id": "abx-1",
                    "order_name": "头孢曲松钠",
                    "dose": "2g",
                    "route": "静脉滴注",
                    "start_time": "2026-08-01 14:00:00",
                    "is_antimicrobial": True,
                },
                {
                    "order_id": "chemo-1",
                    "order_name": "紫杉醇注射液",
                    "dose": "210mg",
                    "route": "静脉滴注",
                    "start_time": "2026-08-03 10:00:00",
                    "is_chemotherapy": True,
                },
            ],
            "drug_execution_record": [
                {
                    "id": "cex-1",
                    "drug_name": "紫杉醇注射液",
                    "actual_dose": "210mg",
                    "execution_time": "2026-08-03 11:00:00",
                }
            ],
            "vital_signs": [
                {
                    "id": "vs-1",
                    "measure_time": "2026-08-04 08:00:00",
                    "temperature": "37.1℃",
                }
            ],
            "labtest_item_report": [
                {
                    "report_id": "lab-1",
                    "item_name": "白细胞计数(WBC)",
                    "result_value": "7.8×10^9/L",
                    "report_datetime": "2026-08-04 16:00:00",
                }
            ],
            "critical_value_report": [
                {
                    "report_id": "cv-1",
                    "item_name": "血清钾",
                    "critical_flag": "PH",
                    "result_value": "6.6",
                    "unit": "mmol/L",
                    "report_datetime": "2026-08-04 18:00:00",
                }
            ],
            "critical_value_disposition": [
                {
                    "id": "cvd-1",
                    "execution_time": "2026-08-04 18:20:00",
                    "disposition_content": "予葡萄糖酸钙静脉推注及胰岛素静滴降钾",
                    "recheck_result": "复查血钾 5.1 mmol/L",
                }
            ],
            "surgery_record": [
                {
                    "surgery_id": "surg-1",
                    "preop_diagnosis": "急性胆囊炎伴结石",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "surgery_begin_time": "2026-08-02 09:00:00",
                    "surgery_end_time": "2026-08-02 10:30:00",
                    "operator_name": "合成术者",
                    "surgery_process": "顺利游离胆囊三角，夹闭切断胆囊管及胆囊动脉，完整切除胆囊。",
                }
            ],
            "transfer_out_record": [
                {
                    "document_id": "tout-1",
                    "transfer_datetime": "2026-08-06 14:00:00",
                    "from_dept_name": "普通外科",
                    "to_dept_name": "重症医学科",
                    "transfer_reason": "术后呼吸功能支持",
                }
            ],
            "procedure_execution": [
                {
                    "id": "proc-1",
                    "procedure_name": "胸腔穿刺抽液术",
                    "execution_time": "2026-08-05 15:00:00",
                    "operator_name": "合成操作医师",
                }
            ],
            "inpat_nondrug_order": [
                {
                    "order_id": "nord-1",
                    "order_name": "胸部CT平扫",
                    "exam_part": "胸部",
                    "order_time": "2026-08-03 10:00:00",
                }
            ],
            "discharge_record": [
                {
                    "document_id": "dis-1",
                    "discharge_datetime": "2026-08-10 14:00:00",
                }
            ],
        },
    }


# ---------------------------------------------------------------------------
# 1. 48-Rule Registry & Immutability Invariants
# ---------------------------------------------------------------------------


def test_52_rule_registry_matches_rule_master_and_exact_group_counts() -> None:
    validate_remediation_copy_registry_against_rule_master()
    assert len(ALL_REMEDIATION_COPY_SPECS) == 55
    assert len(REMEDIATION_COPY_RULE_IDS) == 55
    assert REMEDIATION_COPY_RULE_IDS == default_enabled_luxian_0609_rule_ids()

    counts = {g: sum(1 for s in ALL_REMEDIATION_COPY_SPECS if s.group == g) for g in ("A", "B", "C", "D")}
    assert counts == {"A": 6, "B": 12, "C": 6, "D": 31}

    paused_death_rules = {
        "LX0609-04-02-06",
        "LX0609-04-02-08",
        "LX0609-04-02-09",
        "LX0609-09-02-01",
    }
    assert REMEDIATION_COPY_RULE_IDS.isdisjoint(paused_death_rules)

    # 03-01-01/04 已恢复启用进入 55 条注册表（Group D 指引），03-01-03 仍暂停不在注册表内；原有草稿试点 ID 集合不变
    assert REMEDIATION_DRAFT_RULE_IDS == {"LX0609-03-01-01", "LX0609-03-01-03", "LX0609-03-01-04"}
    assert {"LX0609-03-01-01", "LX0609-03-01-04"} <= REMEDIATION_COPY_RULE_IDS
    assert "LX0609-03-01-03" not in REMEDIATION_COPY_RULE_IDS

    # 开关绝不能进入任务运行设置指纹
    assert "LUXIAN_0609_REMEDIATION_COPY_ENABLED" not in rule_decision_settings._LX0609_TASK_FLAG_NAMES

    # 前端医生端规则白名单必须与后端 48 条注册表严格 1:1 一致，防止医生端拦截新增规则指引
    from pathlib import Path as _Path
    import re as _re

    frontend_model = (
        _Path(__file__).resolve().parents[3]
        / "src"
        / "views"
        / "workstation-v4"
        / "components"
        / "qc"
        / "remediationCopyModel.ts"
    )
    if frontend_model.is_file():
        text = frontend_model.read_text(encoding="utf-8")
        group_blocks = _re.findall(
            r"export const GROUP_[ABCD]_RULE_IDS\s*=\s*\[(.*?)\]\s*as const",
            text,
            flags=_re.DOTALL,
        )
        frontend_ids = frozenset(
            rid
            for block in group_blocks
            for rid in _re.findall(r"'(LX0609-\d{2}-\d{2}-\d{2})'", block)
        )
        assert frontend_ids == REMEDIATION_COPY_RULE_IDS


def test_consultation_triad_stays_unsupported_by_new_copy_builder() -> None:
    for rule_id in ("LX0609-03-01-02", "LX0609-03-01-03", "LX0609-04-02-07"):
        payload = build_remediation_copy_payload(item=_synthetic_item(rule_id))
        assert payload["enabled"] is True
        assert payload["available"] is False
        assert payload["reason"] == "rule_not_supported"
        assert payload["can_copy"] is False
        assert payload["mode"] == "none"
    for rule_id in ("LX0609-03-01-01", "LX0609-03-01-04"):
        payload = build_remediation_copy_payload(item=_synthetic_item(rule_id))
        assert payload["enabled"] is True
        assert payload["available"] is True
        assert payload["rule_group"] == "D"
        assert payload["mode"] == "guidance_only"
        assert payload["can_copy"] is False


# ---------------------------------------------------------------------------
# 2. Status Priority Over Rule Allowlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rule_id", ["LX0609-01-01-02", "LX0609-03-01-05", "LX0609-04-01-01", "LX0609-01-01-01"])
def test_data_gap_status_always_blocks_copy_and_never_blames_doctor(rule_id: str) -> None:
    item = _synthetic_item(
        rule_id,
        status="data_gap",
        reason_code="source_readiness_unproven",
        facts={},
        findings="现有资料不足以确认同步完整性。",
    )
    payload = build_remediation_copy_payload(
        item=item,
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
    )
    assert payload["mode"] == "data_gap_verify"
    assert payload["can_copy"] is False
    assert payload["copy_button_label"] == ""
    assert payload["copy_template"] is None
    assert payload["data_gap_guidance"] is not None
    assert payload["data_gap_guidance"]["missing_items"]
    assert payload["data_gap_guidance"]["verify_locations"]
    assert "覆盖" in payload["data_gap_guidance"]["coverage_unproven_notice"]
    assert "医生未记录" not in json.dumps(payload, ensure_ascii=False)
    _assert_no_middle_dot(payload)


@pytest.mark.parametrize(
    "status",
    ["compliant", "not_applicable", "not_executed", "technical_error", "evaluation_unknown", "uncertain"],
)
def test_non_actionable_statuses_never_enable_copy(status: str) -> None:
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-08-01-02", status=status),
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
    )
    assert payload["mode"] == "none"
    assert payload["can_copy"] is False
    assert payload["copy_template"] is None
    assert payload["copy_button_label"] == ""
    if status == "technical_error":
        assert "技术异常" in payload["guidance"]
    _assert_no_middle_dot(payload)


# ---------------------------------------------------------------------------
# 3. Exhaustive 52-Rule Coverage & Evidence-Dependent Branching
# ---------------------------------------------------------------------------


def test_all_52_rules_produce_valid_dto_with_synthetic_frozen_material() -> None:
    frozen = _full_synthetic_frozen_material()
    for spec in ALL_REMEDIATION_COPY_SPECS:
        facts: dict[str, Any] = {}
        if spec.rule_id == "LX0609-06-04-01":
            facts = {
                "events": [
                    {
                        "critical_item_names": ["血清钾"],
                        "critical_flags": ["PH"],
                        "report_time": "2026-08-04 18:00:00",
                        "disposition_time": "2026-08-05 01:00:00",
                        "interval_hours": 7.0,
                        "outcome": "overdue",
                    }
                ]
            }
        elif spec.group == "D":
            facts = {
                "admission_time": "2026-08-01 08:00:00",
                "record_time": "2026-08-02 12:00:00",
                "actual_interval_hours": 28.0,
                "threshold_hours": 24,
                "missing_dates": ["2026-08-04"],
                "recorded_dates": ["2026-08-01", "2026-08-05"],
                "discharge_date": "2026-08-10",
                "checked_dates": ["2026-08-09", "2026-08-10"],
                "antimicrobials": ["美罗培南"],
                "panel": "blood",
                "stay_hours": 72.0,
                "missing_fields": ["rescue_measures"],
                "checks": [{"document_index": 1, "field": "treatment", "state": "missing"}],
                "events": [{"document_index": 2, "kind": "test", "matches": [{"document_index": 1, "state": "missing"}]}],
                "failure_kind": "surgery_document_missing",
                "target_document": "surgery_safecheck_record",
                "checked_sources": ["anesthesia_record"],
            }
        payload = build_remediation_copy_payload(
            item=_synthetic_item(spec.rule_id, status="non_compliant", facts=facts),
            frozen_material=frozen,
            material_source="frozen_job_snapshot",
            job_id="job-synth-1",
        )
        assert payload["schema_version"] == SCHEMA_VERSION
        assert payload["enabled"] is True
        assert payload["available"] is True
        assert payload["rule_id"] == spec.rule_id
        assert payload["rule_group"] == spec.group
        assert payload["mode"] == spec.mode
        assert payload["target_location"]
        assert payload["guidance"]
        _assert_no_middle_dot(payload)

        if spec.group == "D":
            assert payload["can_copy"] is False
            assert payload["copy_button_label"] == ""
            assert payload["copy_template"] is None
            assert payload["verified_facts"], f"Group D rule {spec.rule_id} should surface verification facts"
        else:
            assert payload["can_copy"] is True, f"Rule {spec.rule_id} should be copyable with complete synthetic material"
            assert payload["copy_button_label"] == spec.copy_button_label
            assert payload["copy_template"] is not None
            assert payload["clipboard_notice"]
            if spec.group == "C":
                assert payload["snippet_only_notice"]


def test_rule_01_01_02_never_fabricates_duration_or_invents_symptoms() -> None:
    frozen_no_duration = {
        "tables": {
            "admission_record": [
                {
                    "document_id": "adm-nodur",
                    "chief_complaint": "咳嗽",
                    "present_illness_history": "患者近期咳嗽，无发热。",
                    "primary_diagnosis": "急性左心衰竭",
                }
            ]
        }
    }
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-01-01-02"),
        frozen_material=frozen_no_duration,
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is False
    assert payload["copy_template"] is None
    assert payload["copy_blocked_reason"] == "chief_complaint_requires_clinical_rewrite"
    assert any("绝不编造病程时长" in w for w in payload["warnings"])
    assert any("不会为凑合第一诊断" in w for w in payload["warnings"])


def test_rule_01_01_02_does_not_offer_verbatim_unchanged_chief_complaint_for_copy() -> None:
    """原主诉已含持续时间（如超长或与第一诊断不符）时，不得把原样不合格主诉作为待复制文字提供一键复制。"""
    frozen_overlong = {
        "tables": {
            "admission_record": [
                {
                    "document_id": "adm-overlong",
                    "chief_complaint": "反复咳嗽咳痰活动后呼吸困难5+年，加重伴发热1+小时。",
                    "present_illness_history": "患者5年前出现咳嗽咳痰，1小时前加重伴发热。",
                    "primary_diagnosis": "慢性阻塞性肺疾病急性加重",
                }
            ]
        }
    }
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-01-01-02"),
        frozen_material=frozen_overlong,
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is False
    assert payload["copy_template"] is None
    assert payload["copy_blocked_reason"] == "chief_complaint_requires_clinical_rewrite"
    assert any("原主诉已包含持续时间" in w for w in payload["warnings"])
    assert payload["verified_facts"]


def test_rule_01_01_02_binds_duration_to_chief_complaint_symptom_not_other_disease() -> None:
    """现病史含既往其他疾病时长与本次主诉时长时，必须绑定到主诉症状，绝不串用既往病时长。"""
    frozen_mixed = {
        "tables": {
            "admission_record": [
                {
                    "document_id": "adm-mixed",
                    "chief_complaint": "腹痛",
                    "present_illness_history": "既往高血压5+年，此次腹痛2天。",
                    "primary_diagnosis": "急性腹痛待查",
                }
            ]
        }
    }
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-01-01-02"),
        frozen_material=frozen_mixed,
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is True
    assert payload["copy_template"] is not None
    assert payload["copy_template"]["base_text"] == "腹痛2天。"


@pytest.mark.parametrize(
    ("cc", "hpi"),
    [
        ("腹痛", "既往高血压5+年，糖尿病3年，今因不适来院就诊。"),
        ("腹痛、发热", "腹痛3天，发热1天。"),
        ("腹痛", "腹痛2天，加重5小时。"),
    ],
)
def test_rule_01_01_02_blocks_copy_when_duration_attribution_is_ambiguous(cc: str, hpi: str) -> None:
    """多病症或分阶段病程导致时长归属不清时，只给核对指引，不提供一键复制。"""
    frozen_ambiguous = {
        "tables": {
            "admission_record": [
                {
                    "document_id": "adm-ambiguous",
                    "chief_complaint": cc,
                    "present_illness_history": hpi,
                    "primary_diagnosis": "急性腹痛待查",
                }
            ]
        }
    }
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-01-01-02"),
        frozen_material=frozen_ambiguous,
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is False
    assert payload["copy_template"] is None
    assert payload["copy_blocked_reason"] == "chief_complaint_requires_clinical_rewrite"


def test_rule_04_02_08_conflict_free_vs_conflicting_vs_record_time_only() -> None:
    from app.services.luxian_0609.remediation_copy_registry import _PAUSED_REMEDIATION_COPY_SPECS
    from app.services.luxian_0609.remediation_copy_service import _build_group_a

    # 0. Paused rule is excluded from active copy payload while preserving handler spec for resume
    paused_payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-04-02-08"),
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
    )
    assert paused_payload["available"] is False
    assert paused_payload["reason"] == "rule_not_supported"
    assert paused_payload["can_copy"] is False

    spec_040208 = next(s for s in _PAUSED_REMEDIATION_COPY_SPECS if s.rule_id == "LX0609-04-02-08")

    # 1. Preserved handler: Conflict-free authoritative death time
    ok_payload = _build_group_a(
        spec=spec_040208,
        item=_synthetic_item("LX0609-04-02-08"),
        facts={},
        evidence_links=[],
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
        job_id="",
    )
    assert ok_payload["can_copy"] is True
    assert "2026-08-09 22:15:00" in ok_payload["copy_template"]["base_text"]

    # 2. Preserved handler: Conflicting authoritative death times -> blocked, comparison shown
    conflict_material = {
        "tables": {
            "inpat_registration": [{"id": "r1", "death_datetime": "2026-08-09 22:15:00"}],
            "death_record": [{"document_id": "d1", "death_datetime": "2026-08-09 23:05:00"}],
        }
    }
    conflict_payload = _build_group_a(
        spec=spec_040208,
        item=_synthetic_item("LX0609-04-02-08"),
        facts={},
        evidence_links=[],
        frozen_material=conflict_material,
        material_source="frozen_job_snapshot",
        job_id="",
    )
    assert conflict_payload["can_copy"] is False
    assert conflict_payload["copy_blocked_reason"] == "conflicting_death_time"
    assert conflict_payload["copy_template"] is None
    assert len(conflict_payload["comparison_rows"]) == 1
    assert conflict_payload["comparison_rows"][0]["conflict"] is True

    # 3. Preserved handler: Record/submit/sign time ONLY -> NEVER substituted as death time
    non_auth_material = {
        "tables": {
            "death_record": [
                {
                    "document_id": "d2",
                    "record_time": "2026-08-10 08:00:00",
                    "submit_time": "2026-08-10 08:10:00",
                    "sign_time": "2026-08-10 08:15:00",
                }
            ]
        }
    }
    missing_payload = _build_group_a(
        spec=spec_040208,
        item=_synthetic_item("LX0609-04-02-08"),
        facts={},
        evidence_links=[],
        frozen_material=non_auth_material,
        material_source="frozen_job_snapshot",
        job_id="",
    )
    assert missing_payload["can_copy"] is False
    assert missing_payload["copy_blocked_reason"] == "authoritative_death_time_missing"


def test_rule_06_02_02_strictly_distinguishes_planned_vs_sampled_vs_submitted() -> None:
    planned_material = {
        "tables": {
            "daily_course_record": [
                {
                    "document_id": "dc-plan",
                    "record_time": "2026-08-04 09:00:00",
                    "specimen_site": "胃窦",
                    "specimen_name": "黏膜组织",
                    "record_content": "拟行胃镜下胃窦黏膜活检，拟取材送检病理。",
                }
            ]
        }
    }
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-06-02-02"),
        frozen_material=planned_material,
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is True
    assert "拟行病理取材" in payload["copy_template"]["base_text"]
    assert "已取材" not in payload["copy_template"]["base_text"]
    assert "已送检" not in payload["copy_template"]["base_text"]


def test_rule_06_02_03_multi_specimen_requires_explicit_selection() -> None:
    multi_path = {
        "tables": {
            "pathology_exam_report": [
                {
                    "pathology_exam_id": "pr-1",
                    "specimen_site": "胃窦活检",
                    "report_datetime": "2026-08-05 10:00:00",
                    "pathology_diagnosis": "慢性非萎缩性胃炎",
                },
                {
                    "pathology_exam_id": "pr-2",
                    "specimen_site": "升结肠息肉",
                    "report_datetime": "2026-08-06 10:00:00",
                    "pathology_diagnosis": "管状腺瘤",
                },
            ]
        }
    }
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-06-02-03"),
        frozen_material=multi_path,
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is True
    assert payload["selection_mode"] == "single"
    assert len(payload["candidates"]) == 2
    assert all(c["selected_by_default"] is False for c in payload["candidates"])
    assert payload["copy_template"]["kind"] == "candidate_join"


def test_rule_06_03_03_susceptibility_only_when_explicitly_listed() -> None:
    no_susc = {
        "tables": {
            "microbiology_report": [
                {
                    "report_id": "m1",
                    "specimen_name": "血培养",
                    "report_datetime": "2026-08-05 12:00:00",
                    "culture_result": "未见细菌生长",
                }
            ]
        }
    }
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-06-03-03"),
        frozen_material=no_susc,
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is True
    assert "药敏" not in payload["copy_template"]["base_text"]

    with_susc = _full_synthetic_frozen_material()
    payload2 = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-06-03-03"),
        frozen_material=with_susc,
        material_source="frozen_job_snapshot",
    )
    assert "药敏结果：对美罗培南敏感" in payload2["copy_template"]["base_text"]


def test_rule_08_01_02_drug_selection_no_neighbor_borrowing_and_package_spec_guard() -> None:
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-08-01-02"),
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is True
    assert payload["selection_mode"] == "multiple"
    assert len(payload["candidates"]) == 2
    assert all(c["selected_by_default"] is False for c in payload["candidates"])

    med1, med2 = payload["candidates"]
    assert med1["label"] == "阿莫西林胶囊"
    assert "0.5g" in med1["copy_fragment"]
    assert "每日3次" in med1["copy_fragment"]
    assert "共7天" in med1["copy_fragment"]

    # 第二味药：不得借用第一味药的“每日3次/共7天”，且包装规格“30mg*20片/盒”不得放入剂量
    assert med2["label"] == "氨溴索片"
    assert "每日3次" not in med2["copy_fragment"]
    assert "共7天" not in med2["copy_fragment"]
    assert "30mg*20片/盒" not in med2["copy_fragment"]
    assert "[剂量/单位请医师核对]" in med2["copy_fragment"]
    assert any("包装规格" in w for w in med2["warnings"])
    assert any(f["doubtful"] is True for f in payload["verified_facts"])


def test_rule_03_01_05_per_opinion_status_controls_never_claim_executed_by_default() -> None:
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-03-01-05"),
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is True
    assert len(payload["confirm_fields"]) == 3
    for cf in payload["confirm_fields"]:
        assert cf["kind"] == "opinion_status"
        assert cf["default_value"] == ""
        assert cf["reason_required_when"] == "not_adopted"
        option_labels = [opt["label"] for opt in cf["options"]]
        assert option_labels == ["已执行", "已安排", "未采纳及原因"]
    assert payload["copy_template"]["kind"] == "opinion_list"


def test_rule_05_02_01_order_only_restricts_text_to_order_statement() -> None:
    order_only_material = {
        "tables": {
            "inpat_drug_order": [
                {
                    "order_id": "chemo-only",
                    "order_name": "卡培他滨片",
                    "dose": "1.5g",
                    "route": "口服",
                    "order_time": "2026-08-03 10:00:00",
                    "is_chemotherapy": True,
                }
            ]
        }
    }
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-05-02-01"),
        frozen_material=order_only_material,
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is True
    assert payload["copy_template"]["template"].startswith("医嘱为：")
    assert any("仅见" in w or "医嘱为" in w for w in payload["warnings"])


def test_rule_06_01_02_never_reverse_infers_reason_from_exam_conclusion() -> None:
    no_reason_material = {
        "tables": {
            "exam_master": [
                {
                    "exam_id": "ex-nr",
                    "exam_item_name": "头颅MRI平扫",
                    "order_time": "2026-08-03 10:00:00",
                }
            ],
            "exam_item_report": [
                {
                    "report_id": "er-nr",
                    "exam_item_name": "头颅MRI平扫",
                    "report_datetime": "2026-08-04 10:00:00",
                    "exam_conclusion": "左侧基底节区腔隙性脑梗死",
                }
            ],
        }
    }
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-06-01-02"),
        frozen_material=no_reason_material,
        material_source="frozen_job_snapshot",
    )
    assert payload["can_copy"] is True
    assert payload["confirm_fields"][0]["default_value"] == ""
    assert "腔隙性脑梗死" not in json.dumps(payload["confirm_fields"], ensure_ascii=False)
    assert any("倒推" in w for w in payload["warnings"])


def test_rule_08_02_02_window_opinion_copyable_vs_missing_opinion_blocked_vs_data_gap() -> None:
    # 1. Clear superior physician opinion in window -> copyable
    ok_payload = build_remediation_copy_payload(
        item=_synthetic_item(
            "LX0609-08-02-02",
            facts={"discharge_date": "2026-08-10", "checked_dates": ["2026-08-09", "2026-08-10"]},
        ),
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
    )
    assert ok_payload["can_copy"] is True
    assert "合成上级医师" in ok_payload["confirm_fields"][0]["default_value"]

    # 2. No verifiable superior physician opinion in window -> blocked, NEVER generates “上级医师同意出院”
    no_opinion_material = {
        "tables": {
            "discharge_record": [{"document_id": "dis-2", "discharge_datetime": "2026-08-10 14:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "dc-plain",
                    "record_time": "2026-08-10 08:30:00",
                    "document_title": "日常病程记录",
                    "record_content": "患者今日精神可，继续观察。",
                }
            ],
        }
    }
    blocked = build_remediation_copy_payload(
        item=_synthetic_item(
            "LX0609-08-02-02",
            facts={"discharge_date": "2026-08-10", "checked_dates": ["2026-08-09", "2026-08-10"]},
        ),
        frozen_material=no_opinion_material,
        material_source="frozen_job_snapshot",
    )
    assert blocked["can_copy"] is False
    assert blocked["copy_blocked_reason"] == "no_verifiable_senior_opinion_in_window"
    assert blocked["copy_template"] is None
    assert blocked["data_gap_guidance"] is not None

    # 3. data_gap (case 03 style) -> verify-only
    gap_payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-08-02-02", status="data_gap", reason_code="semantic_extraction_unresolved"),
        frozen_material=no_opinion_material,
        material_source="frozen_job_snapshot",
    )
    assert gap_payload["mode"] == "data_gap_verify"
    assert gap_payload["can_copy"] is False


def test_rule_10_02_02_and_10_03_01_order_only_vs_execution_proof() -> None:
    # 10-02-02 order only -> may ONLY cite order
    transfer_order_only = {
        "tables": {
            "inpat_nondrug_order": [
                {
                    "order_id": "tr-ord-1",
                    "order_name": "转入心内科",
                    "order_time": "2026-08-06 11:00:00",
                }
            ]
        }
    }
    tr_payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-10-02-02"),
        frozen_material=transfer_order_only,
        material_source="frozen_job_snapshot",
    )
    assert tr_payload["can_copy"] is True
    assert "仅见转科医嘱" in tr_payload["copy_template"]["base_text"]

    # 10-03-01 order only -> NEVER generates procedure process, can_copy=False
    proc_order_only = {
        "tables": {
            "inpat_nondrug_order": [
                {
                    "order_id": "pr-ord-1",
                    "order_name": "腰椎穿刺术",
                    "order_time": "2026-08-05 10:00:00",
                }
            ]
        }
    }
    pr_payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-10-03-01"),
        frozen_material=proc_order_only,
        material_source="frozen_job_snapshot",
    )
    assert pr_payload["can_copy"] is False
    assert pr_payload["copy_blocked_reason"] == "order_only_no_execution_proof"
    assert pr_payload["copy_template"] is None


def test_rule_12_01_02_new_material_vs_no_new_material_blocks_auto_rewrite() -> None:
    # With new exam/lab between dc-1 (08-03) and dc-2 (08-05) -> copyable new changes only
    with_new = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-12-01-02"),
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
    )
    assert with_new["can_copy"] is True
    assert len(with_new["comparison_rows"]) == 1
    assert with_new["candidates"]

    # Without any new material between two records -> blocked, NO auto-rewrite
    no_new_material = {
        "tables": {
            "daily_course_record": [
                {"document_id": "dc-a", "record_time": "2026-08-03 09:00:00", "record_content": "病情同前。"},
                {"document_id": "dc-b", "record_time": "2026-08-04 09:00:00", "record_content": "病情同前。"},
            ]
        }
    }
    blocked = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-12-01-02"),
        frozen_material=no_new_material,
        material_source="frozen_job_snapshot",
    )
    assert blocked["can_copy"] is False
    assert blocked["copy_blocked_reason"] == "no_new_evidence_backed_changes"
    assert blocked["copy_template"] is None
    assert any("严禁自动改写或降重" in w for w in blocked["warnings"])


def test_unauthorized_material_read_downgrades_to_guidance_without_leaking_raw_content() -> None:
    payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-08-01-02"),
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
        can_read_underlying_material=False,
    )
    assert payload["mode"] == "guidance_only"
    assert payload["can_copy"] is False
    assert payload["copy_blocked_reason"] == "material_read_unauthorized"
    assert payload["verified_facts"] == []
    assert payload["candidates"] == []
    assert "阿莫西林胶囊" not in json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 4. Feature Switch Store + Router Endpoints + Permissions + Historical Binding
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_switch_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("LUXIAN_0609_REMEDIATION_COPY_STATE_DIR", str(tmp_path / "switch"))
    monkeypatch.setenv("LUXIAN_0609_REMEDIATION_COPY_ENABLED", "true")
    clear_settings_snapshot()
    yield tmp_path / "switch"
    clear_settings_snapshot()


@pytest.fixture
def persistent_accounts(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    SysUser.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    with sessions.begin() as session:
        session.add_all(
            [
                SysUser(id="u-admin", username="admin", display_name="管理员", role="admin", institute_id=None, is_active=True),
                SysUser(id="u-qc_manager", username="qc_manager", display_name="质控经理", role="qc_manager", institute_id="H1", is_active=True),
                SysUser(id="u-dept_qc", username="dept_qc", display_name="科室质控", role="dept_qc", institute_id="H1", department="呼吸内科", is_active=True),
                SysUser(id="u-doctor", username="doctor", display_name="医生", role="doctor", institute_id="H1", department="呼吸内科", is_active=True),
                SysUser(id="u-reviewer", username="reviewer", display_name="复核员", role="reviewer", institute_id="H1", is_active=True),
                SysUser(id="u-demo", username="demo", display_name="演示账号", role="admin", institute_id="H1", is_active=True),
            ]
        )
    monkeypatch.setattr(connection, "SessionLocal", sessions)
    yield sessions
    engine.dispose()


def _make_client(monkeypatch, user_dict: dict[str, Any], workspace_obj: Any = None) -> TestClient:
    app = FastAPI()
    app.include_router(qc_sichuan.router)
    app.dependency_overrides[get_current_user] = lambda: user_dict
    if workspace_obj is not None:
        monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace_obj)
    return TestClient(app)


def test_switch_store_persistence_and_revision_conflict(isolated_switch_dir) -> None:
    ctrl, source = remediation_copy_control.load_remediation_copy_control()
    assert ctrl.enabled is True
    assert ctrl.revision == 0
    assert source == "environment"

    updated = remediation_copy_control.save_remediation_copy_control(
        enabled=False, actor="u-admin", expected_revision=0
    )
    assert updated.enabled is False
    assert updated.revision == 1
    assert remediation_copy_control.is_remediation_copy_enabled() is False

    with pytest.raises(remediation_copy_control.RemediationCopyControlConflict):
        remediation_copy_control.save_remediation_copy_control(
            enabled=True, actor="u-admin", expected_revision=0
        )


def test_switch_endpoints_permissions_and_off_short_circuit(
    monkeypatch, isolated_switch_dir, persistent_accounts
) -> None:
    class _ForbiddenWorkspace:
        def get_latest_luxian_0609_record_result(self, **_kwargs):
            pytest.fail("开关关闭时绝不允许读取保存结果")

    # 1. Manager can read (can_manage=True) and toggle OFF
    admin_client = _make_client(
        monkeypatch,
        {"id": "u-admin", "roles": ["admin"], "email": "admin@example.test"},
        _ForbiddenWorkspace(),
    )
    get_res = admin_client.get("/api/v1/qc/sichuan/workspace/remediation-copy/settings")
    assert get_res.status_code == 200
    assert get_res.json()["data"]["enabled"] is True
    assert get_res.json()["data"]["can_manage"] is True

    put_off = admin_client.put(
        "/api/v1/qc/sichuan/workspace/remediation-copy/settings",
        json={"enabled": False, "expected_revision": 0},
    )
    assert put_off.status_code == 200
    assert put_off.json()["data"]["enabled"] is False
    assert put_off.json()["data"]["revision"] == 1

    # Stale revision -> 409
    stale = admin_client.put(
        "/api/v1/qc/sichuan/workspace/remediation-copy/settings",
        json={"enabled": True, "expected_revision": 0},
    )
    assert stale.status_code == 409

    # 2. When OFF, POST /workspace/remediation-copy short-circuits with feature_disabled
    off_resp = admin_client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={
            "rule_id": "LX0609-08-01-02",
            "institute_id": "H1",
            "patient_id": "P1",
            "visit_id": "V1",
        },
    )
    assert off_resp.status_code == 200
    off_data = off_resp.json()["data"]
    assert off_data == build_disabled_remediation_copy_payload("LX0609-08-01-02")
    assert off_data["enabled"] is False
    assert off_data["available"] is False
    assert off_data["reason"] == "feature_disabled"
    assert off_data["can_copy"] is False

    # 3. dept_qc, doctor, and restricted demo account cannot toggle switch (403) and get can_manage=False
    for user in (
        {"id": "u-dept_qc", "roles": ["dept_qc"], "email": "dept@example.test"},
        {"id": "u-doctor", "roles": ["doctor"], "email": "doc@example.test"},
        {"id": "u-demo", "roles": ["admin"], "is_demo_account": True, "email": "demo@example.test"},
    ):
        client = _make_client(monkeypatch, user)
        r_get = client.get("/api/v1/qc/sichuan/workspace/remediation-copy/settings")
        assert r_get.status_code == 200
        assert r_get.json()["data"]["can_manage"] is False
        r_put = client.put(
            "/api/v1/qc/sichuan/workspace/remediation-copy/settings",
            json={"enabled": True},
        )
        assert r_put.status_code == 403


def test_endpoint_enforces_cross_institute_and_role_permissions_before_result_load(
    monkeypatch, isolated_switch_dir, persistent_accounts
) -> None:
    class _TrapWorkspace:
        def get_latest_luxian_0609_record_result(self, **_kwargs):
            pytest.fail("越权请求不得进入结果读取")

    # Cross-institute qc_manager (H1 asking for H2) -> 403 before workspace read
    mgr_client = _make_client(
        monkeypatch,
        {"id": "u-qc_manager", "roles": ["qc_manager"], "email": "mgr@example.test"},
        _TrapWorkspace(),
    )
    resp = mgr_client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={
            "rule_id": "LX0609-08-01-02",
            "institute_id": "H2",
            "patient_id": "P1",
            "visit_id": "V1",
        },
    )
    assert resp.status_code == 403

    # Unauthorized role (reviewer) -> 403
    rev_client = _make_client(
        monkeypatch,
        {"id": "u-reviewer", "roles": ["reviewer"], "email": "rev@example.test"},
        _TrapWorkspace(),
    )
    resp2 = rev_client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={
            "rule_id": "LX0609-08-01-02",
            "institute_id": "H1",
            "patient_id": "P1",
            "visit_id": "V1",
        },
    )
    assert resp2.status_code == 403


def test_endpoint_historical_job_material_binding_and_record_ref_no_coordinate_echo(
    monkeypatch, isolated_switch_dir, persistent_accounts
) -> None:
    projection_key = customer_safe_projection_key()
    case_ref = CaseRef(institute_id="H1", patient_id="SYNTH-P-99", visit_id="SYNTH-V-88")
    rec_ref = keyed_ref("rec", case_ref.as_key(), hmac_key=projection_key)

    from app.services.sample_validation_rule_sets import WORKSPACE_BATCH_DRAFT_IDS

    class _JobWorkspace:
        def get_batch_job(self, *, job_id: str, created_by=None):
            return {
                "id": job_id,
                "draft_id": next(iter(WORKSPACE_BATCH_DRAFT_IDS)),
                "created_by": "u-qc_manager",
                "job_type": "sichuan_batch_qc",
                "filters": {
                    "rule_set_key": "other_test_set",
                    "record_refs": [case_ref.as_dict()],
                },
                "items": [
                    {
                        **_synthetic_item("LX0609-08-01-02"),
                        "record_ref": rec_ref,
                    }
                ],
            }

        def list_record_result_case_refs(self, *, job_id: str):
            return [case_ref]

    loaded_calls: list[tuple[str, tuple[str, str, str]]] = []

    def _fake_load_frozen(*, job_id: str, identity: tuple[str, str, str], needs_donghua_proof: bool = False):
        loaded_calls.append((job_id, identity))
        if job_id == "job-with-frozen":
            return _full_synthetic_frozen_material(), "frozen_job_snapshot"
        return None, "saved_result_only"

    monkeypatch.setattr(qc_sichuan, "load_job_bound_frozen_material", _fake_load_frozen)

    mgr_client = _make_client(
        monkeypatch,
        {"id": "u-qc_manager", "roles": ["qc_manager"], "email": "mgr@example.test"},
        _JobWorkspace(),
    )

    # 1. Historical job WITH retained frozen snapshot -> uses frozen snapshot, never echoes raw patient_id/visit_id
    res1 = mgr_client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={"rule_id": "LX0609-08-01-02", "job_id": "job-with-frozen", "record_ref": rec_ref},
    )
    assert res1.status_code == 200, res1.text
    body1 = res1.json()["data"]
    assert body1["material_source"] == "frozen_job_snapshot"
    assert body1["can_copy"] is True
    assert loaded_calls[-1] == ("job-with-frozen", ("H1", "SYNTH-P-99", "SYNTH-V-88"))
    dumped1 = json.dumps(body1, ensure_ascii=False)
    assert "SYNTH-P-99" not in dumped1
    assert "SYNTH-V-88" not in dumped1

    # 2. Historical job WITHOUT frozen snapshot -> never falls back to live EMR; blocks copy cleanly
    res2 = mgr_client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={"rule_id": "LX0609-08-01-02", "job_id": "job-without-frozen", "record_ref": rec_ref},
    )
    assert res2.status_code == 200, res2.text
    body2 = res2.json()["data"]
    assert body2["material_source"] == "saved_result_only"
    assert body2["can_copy"] is False
    assert body2["copy_blocked_reason"] == "historical_material_snapshot_missing"


def test_existing_consultation_draft_endpoint_remains_unchanged_even_when_switch_off(
    monkeypatch, isolated_switch_dir, persistent_accounts
) -> None:
    # Turn NEW 42-rule switch OFF
    remediation_copy_control.save_remediation_copy_control(enabled=False, actor="u-admin")

    class _LatestDraftWorkspace:
        def get_latest_luxian_0609_record_result(self, **_kwargs):
            return {
                "state": "ready",
                "items": [_synthetic_item("LX0609-03-01-01")],
            }

    async def _fake_generate_draft(*, item, identity_values):
        assert identity_values
        return {"available": True, "rule_id": item["rule_id"], "draft": "拟按会诊意见完善相关检查。"}

    monkeypatch.setattr(qc_sichuan, "generate_remediation_draft", _fake_generate_draft)
    admin_client = _make_client(
        monkeypatch,
        {"id": "u-admin", "roles": ["admin"], "email": "admin@example.test"},
        _LatestDraftWorkspace(),
    )
    resp = admin_client.post(
        "/api/v1/qc/sichuan/workspace/records/V1/latest-result/remediation-draft",
        params={"institute_id": "H1", "patient_id": "P1"},
        json={"rule_id": "LX0609-03-01-01"},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["available"] is True
    assert resp.json()["data"]["rule_id"] == "LX0609-03-01-01"


def test_department_readonly_role_scope_and_previous_valid_view(
    monkeypatch, isolated_switch_dir, persistent_accounts
) -> None:
    from fastapi import HTTPException
    from app.services import doctor_case_scope

    class _FakeDeptScope:
        is_department_scope = True
        institute_id = "H1"
        department = "呼吸内科"

        def require_case(self, institute_id: str, patient_id: str, visit_id: str) -> None:
            if visit_id != "V-OWN-DEPT":
                raise HTTPException(status_code=403, detail="无权访问其他科室病历")

    monkeypatch.setattr(
        doctor_case_scope,
        "resolve_saved_result_department_scope",
        lambda _actor_id: _FakeDeptScope(),
    )

    class _PrevValidWorkspace:
        def get_previous_valid_luxian_0609_record_result(self, **_kwargs):
            return {
                "state": "ready",
                "job_id": "job-prev-1",
                "items": [_synthetic_item("LX0609-08-01-02")],
            }

    monkeypatch.setattr(
        qc_sichuan,
        "load_job_bound_frozen_material",
        lambda **kwargs: (_full_synthetic_frozen_material(), "frozen_job_snapshot"),
    )
    dept_client = _make_client(
        monkeypatch,
        {"id": "u-dept_qc", "roles": ["dept_qc"], "email": "dept@example.test"},
        _PrevValidWorkspace(),
    )

    # Outside department -> 403 before result read
    denied = dept_client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={
            "rule_id": "LX0609-08-01-02",
            "institute_id": "H1",
            "patient_id": "P1",
            "visit_id": "V-OTHER-DEPT",
            "result_view": "previous_valid",
        },
    )
    assert denied.status_code == 403

    # Inside department -> 200 with historical job-bound frozen material
    allowed = dept_client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={
            "rule_id": "LX0609-08-01-02",
            "institute_id": "H1",
            "patient_id": "P1",
            "visit_id": "V-OWN-DEPT",
            "result_view": "previous_valid",
        },
    )
    assert allowed.status_code == 200, allowed.text
    data = allowed.json()["data"]
    assert data["can_copy"] is True
    assert data["job_id"] == "job-prev-1"
    assert data["material_source"] == "frozen_job_snapshot"


def test_enforce_default_auth_allows_clinical_roles_read_and_denies_switch_write(
    monkeypatch, isolated_switch_dir
) -> None:
    """Finding #1 regression: production enforce_default_auth middleware for dept_qc/dept_director/qc_staff+dept_qc/doctor."""
    from fastapi import Depends, HTTPException
    from app.core import access_control
    from app.core.security import create_access_token
    from app.services import clinical_sources, doctor_case_scope
    from app.services.doctor_case_scope import DepartmentCaseScope, DoctorCaseScope

    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    SysUser.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    with sessions.begin() as session:
        session.add_all(
            [
                SysUser(id="u-dqc", username="dqc", display_name="科室质控", role="dept_qc", institute_id="H1", department="呼吸内科", is_active=True),
                SysUser(id="u-ddir", username="ddir", display_name="科室主任", role="dept_director", institute_id="H1", department="呼吸内科", is_active=True),
                SysUser(id="u-dual", username="dual", display_name="兼任质控", role="qc_staff", roles_json=json.dumps(["qc_staff", "dept_qc"]), institute_id="H1", department="呼吸内科", is_active=True),
                SysUser(id="u-doc", username="doc", display_name="经治医生", role="doctor", institute_id="H1", department="呼吸内科", is_active=True),
            ]
        )
    monkeypatch.setattr(connection, "SessionLocal", sessions)
    monkeypatch.setattr(clinical_sources, "prepare_request", lambda _req: None)
    async def _noop_prepare_task(_req):
        return None
    monkeypatch.setattr(clinical_sources, "prepare_task_material_request", _noop_prepare_task)

    def _fake_dept_scope(actor_id: str):
        class _ScopedDept(DepartmentCaseScope):
            def require_case(self, institute_id, patient_id, visit_id):
                if visit_id != "V-IN-SCOPE":
                    raise HTTPException(403, "仅可查看本科室病历")
                return {"institute_id": institute_id, "patient_id": patient_id, "visit_id": visit_id}
        return _ScopedDept(institute_id="H1", department="呼吸内科")

    def _fake_doc_scope(actor_id: str):
        return DoctorCaseScope(
            institute_id="H1",
            department="呼吸内科",
            doctor_name="经治医生",
            case_refs=frozenset({("H1", "P1", "V-IN-SCOPE")}),
        )

    monkeypatch.setattr(doctor_case_scope, "resolve_department_case_scope", _fake_dept_scope)
    monkeypatch.setattr(doctor_case_scope, "resolve_saved_result_department_scope", _fake_dept_scope)
    monkeypatch.setattr(doctor_case_scope, "resolve_doctor_case_scope", _fake_doc_scope)

    class _LatestWorkspace:
        def get_latest_luxian_0609_record_result(self, **_kwargs):
            return {"state": "ready", "job_id": "job-auth-1", "items": [_synthetic_item("LX0609-08-01-02")]}

    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: _LatestWorkspace())
    monkeypatch.setattr(
        qc_sichuan,
        "load_job_bound_frozen_material",
        lambda **_kwargs: (_full_synthetic_frozen_material(), "frozen_job_snapshot"),
    )

    app = FastAPI(dependencies=[Depends(access_control.enforce_default_auth)])
    app.include_router(qc_sichuan.router)
    client = TestClient(app)

    user_map = {
        "u-dqc": {"id": "u-dqc", "roles": ["dept_qc"], "email": "dqc@example.test"},
        "u-ddir": {"id": "u-ddir", "roles": ["dept_director"], "email": "ddir@example.test"},
        "u-dual": {"id": "u-dual", "roles": ["qc_staff", "dept_qc"], "email": "dual@example.test"},
        "u-doc": {"id": "u-doc", "roles": ["doctor"], "email": "doc@example.test"},
    }
    monkeypatch.setattr(
        access_control,
        "resolve_current_user_from_token",
        lambda token: user_map[token],
    )

    try:
        for uid in ("u-dqc", "u-ddir", "u-dual", "u-doc"):
            headers = {"Authorization": f"Bearer {uid}"}
            # 1. Read switch status -> 200, can_manage=False
            r_get = client.get("/api/v1/qc/sichuan/workspace/remediation-copy/settings", headers=headers)
            assert r_get.status_code == 200, f"{uid} GET settings failed: {r_get.text}"
            assert r_get.json()["data"]["can_manage"] is False
            # 2. Write switch status -> 403
            r_put = client.put(
                "/api/v1/qc/sichuan/workspace/remediation-copy/settings",
                headers=headers,
                json={"enabled": False},
            )
            assert r_put.status_code == 403, f"{uid} PUT settings should be 403"
            # 3. Out-of-scope remediation-copy -> 403
            r_deny = client.post(
                "/api/v1/qc/sichuan/workspace/remediation-copy",
                headers=headers,
                json={"rule_id": "LX0609-08-01-02", "institute_id": "H1", "patient_id": "P1", "visit_id": "V-OUT-OF-SCOPE"},
            )
            assert r_deny.status_code == 403, f"{uid} out-of-scope POST should be 403"
            # 4. In-scope remediation-copy -> 200
            r_ok = client.post(
                "/api/v1/qc/sichuan/workspace/remediation-copy",
                headers=headers,
                json={"rule_id": "LX0609-08-01-02", "institute_id": "H1", "patient_id": "P1", "visit_id": "V-IN-SCOPE"},
            )
            assert r_ok.status_code == 200, f"{uid} in-scope POST failed: {r_ok.text}"
            assert r_ok.json()["data"]["can_copy"] is True
    finally:
        engine.dispose()


def test_stale_management_role_claim_cannot_bypass_persistent_dept_scope(
    monkeypatch, isolated_switch_dir, persistent_accounts
) -> None:
    """Finding #2 regression: persistent dept_qc with stale admin claim in current_user cannot skip DepartmentCaseScope."""
    from fastapi import HTTPException
    from app.services import doctor_case_scope

    class _TrapWorkspace:
        def get_latest_luxian_0609_record_result(self, **_kwargs):
            pytest.fail("越权请求不得绕过持久科室范围读取结果")

    class _StrictDeptScope:
        is_department_scope = True
        institute_id = "H1"
        department = "呼吸内科"

        def require_case(self, institute_id, patient_id, visit_id):
            raise HTTPException(403, "仅可查看本科室病历")

    monkeypatch.setattr(
        doctor_case_scope,
        "resolve_saved_result_department_scope",
        lambda _actor_id: _StrictDeptScope(),
    )

    # Persistent DB user u-dept_qc ONLY has dept_qc, even though request user dict carries stale 'admin'
    client = _make_client(
        monkeypatch,
        {"id": "u-dept_qc", "roles": ["admin", "dept_qc"], "email": "dept@example.test"},
        _TrapWorkspace(),
    )
    resp = client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={"rule_id": "LX0609-04-02-08", "institute_id": "H1", "patient_id": "P1", "visit_id": "V-OTHER-DEPT"},
    )
    assert resp.status_code == 403


def test_job_view_rejects_cross_patient_record_ref_mismatch_and_previous_valid_409(
    monkeypatch, isolated_switch_dir, persistent_accounts
) -> None:
    """Findings #3 & #6 regressions: reject mismatched record_ref vs 3-coords; map previous_valid conflicts to 409."""
    from app.services.custom_qc_workspace_service import (
        PreviousRecordResultAnchorChanged,
        PreviousRecordResultConflict,
    )
    from app.services.sample_validation_rule_sets import WORKSPACE_BATCH_DRAFT_IDS

    projection_key = customer_safe_projection_key()
    case_a = CaseRef(institute_id="H1", patient_id="PAT-A", visit_id="VIS-1")
    case_b = CaseRef(institute_id="H1", patient_id="PAT-B", visit_id="VIS-2")
    ref_a = keyed_ref("rec", case_a.as_key(), hmac_key=projection_key)
    ref_b = keyed_ref("rec", case_b.as_key(), hmac_key=projection_key)

    class _MultiPatientWorkspace:
        def __init__(self, prev_exc=None):
            self._prev_exc = prev_exc

        def get_batch_job(self, *, job_id: str, created_by=None):
            return {
                "id": job_id,
                "draft_id": next(iter(WORKSPACE_BATCH_DRAFT_IDS)),
                "created_by": "u-qc_manager",
                "filters": {"rule_set_key": "other_test_set", "record_refs": [case_a.as_dict(), case_b.as_dict()]},
                "items": [
                    {**_synthetic_item("LX0609-08-01-02"), "record_ref": ref_a},
                    {**_synthetic_item("LX0609-08-01-02"), "record_ref": ref_b},
                ],
            }

        def list_record_result_case_refs(self, *, job_id: str):
            return [case_a, case_b]

        def get_previous_valid_luxian_0609_record_result(self, **_kwargs):
            raise self._prev_exc

    mgr_client = _make_client(
        monkeypatch,
        {"id": "u-qc_manager", "roles": ["qc_manager"], "email": "mgr@example.test"},
        _MultiPatientWorkspace(),
    )

    # Finding #3: Patient A's 3-coords + Patient B's record_ref -> 400 mismatch
    mismatch = mgr_client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={
            "rule_id": "LX0609-08-01-02",
            "institute_id": "H1",
            "patient_id": "PAT-A",
            "visit_id": "VIS-1",
            "job_id": "job-multi-1",
            "record_ref": ref_b,
            "result_view": "job",
        },
    )
    assert mismatch.status_code == 400

    # Finding #6: PreviousRecordResultAnchorChanged & PreviousRecordResultConflict -> HTTP 409
    for exc in (PreviousRecordResultAnchorChanged(), PreviousRecordResultConflict("record_result_scope_conflict")):
        conflict_client = _make_client(
            monkeypatch,
            {"id": "u-qc_manager", "roles": ["qc_manager"], "email": "mgr@example.test"},
            _MultiPatientWorkspace(prev_exc=exc),
        )
        res = conflict_client.post(
            "/api/v1/qc/sichuan/workspace/remediation-copy",
            json={
                "rule_id": "LX0609-04-02-08",
                "institute_id": "H1",
                "patient_id": "PAT-A",
                "visit_id": "VIS-1",
                "result_view": "previous_valid",
                "anchor_job_id": "job-old",
            },
        )
        assert res.status_code == 409


def test_cancelled_or_non_discharge_prescriptions_and_conclusionless_exam_master_excluded() -> None:
    """Findings #4 & #5 regressions: never leak cancelled/inpatient Rx items; never emit exam_master order row as formal report."""
    # Finding #4: all headers cancelled or non-discharge -> 0 candidates, can_copy=False
    cancelled_rx_material = {
        "tables": {
            "inpat_prescription": [
                {"prescription_id": "rx-cancel", "order_type": "出院带药", "order_status": "作废"},
                {"prescription_id": "rx-inpat", "order_type": "长期医嘱", "order_status": "已确认"},
            ],
            "inpat_prescription_item": [
                {"prescription_item_id": "i1", "prescription_id": "rx-cancel", "generic_name": "已作废药品", "single_dose": "10", "single_dose_unit": "mg"},
                {"prescription_item_id": "i2", "prescription_id": "rx-inpat", "generic_name": "住院长期药品", "single_dose": "20", "single_dose_unit": "mg"},
            ],
        }
    }
    rx_payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-08-01-02"),
        frozen_material=cancelled_rx_material,
        material_source="frozen_job_snapshot",
    )
    assert rx_payload["can_copy"] is False
    assert rx_payload["candidates"] == []
    assert "已作废药品" not in json.dumps(rx_payload, ensure_ascii=False)
    assert "住院长期药品" not in json.dumps(rx_payload, ensure_ascii=False)

    # Finding #5: _full_synthetic_frozen_material() has 1 exam_master (no conclusion) + 1 exam_item_report -> MUST emit only 1 formal report
    img_payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-06-01-04"),
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
    )
    assert img_payload["can_copy"] is True
    assert len(img_payload["candidates"]) == 1
    assert img_payload["selection_mode"] == "none"
    assert img_payload["copy_template"]["kind"] == "static"


def test_real_frozen_flat_optional_discharge_prescriptions_and_event_results_timeline() -> None:
    """Live 27-case audit regressions:
    1) optional_views.discharge_prescriptions flat {prescriptions, items} shape (excluding cancelled/inpatient headers);
    2) customer_display_facts.event_results key on 06-04-01 & 06-04-02.
    """
    flat_rx_material = {
        "optional_views": {
            "discharge_prescriptions": {
                "prescriptions": [
                    {"prescription_id": "rx-ok", "order_type": "出院带药", "order_status": "执行", "is_deleted": "0"},
                    {"prescription_id": "rx-cancel", "order_type": "出院带药", "order_status": "作废", "is_deleted": "0"},
                    {"prescription_id": "rx-inpat", "order_type": "长期医嘱", "order_status": "执行", "is_deleted": "0"},
                ],
                "items": [
                    {
                        "prescription_id": "rx-ok",
                        "prescription_item_id": "item-1",
                        "generic_name": "阿司匹林肠溶片",
                        "drug_specification": "100mg*30片/盒",
                        "single_dose": "100",
                        "single_dose_unit": "mg",
                        "drug_apply_method": "口服",
                        "drug_frequency": "qd",
                        "is_deleted": "0",
                    },
                    {
                        "prescription_id": "rx-cancel",
                        "prescription_item_id": "item-2",
                        "generic_name": "已作废测试药",
                        "single_dose": "50",
                        "single_dose_unit": "mg",
                        "is_deleted": "0",
                    },
                    {
                        "prescription_id": "rx-inpat",
                        "prescription_item_id": "item-3",
                        "generic_name": "住院长期测试药",
                        "single_dose": "20",
                        "single_dose_unit": "mg",
                        "is_deleted": "0",
                    },
                ],
            }
        }
    }
    rx_payload = build_remediation_copy_payload(
        item=_synthetic_item("LX0609-08-01-02"),
        frozen_material=flat_rx_material,
        material_source="frozen_job_snapshot",
    )
    assert rx_payload["can_copy"] is True
    assert len(rx_payload["candidates"]) == 1
    assert "阿司匹林肠溶片" in rx_payload["candidates"][0]["copy_fragment"]
    dumped_rx = json.dumps(rx_payload, ensure_ascii=False)
    assert "已作废测试药" not in dumped_rx
    assert "住院长期测试药" not in dumped_rx

    cv_item = {
        **_synthetic_item("LX0609-06-04-01"),
        "customer_display_facts": {
            "event_results": [
                {
                    "critical_item_names": ["血钾"],
                    "critical_flags": ["PH"],
                    "report_time": "2026-01-02 09:00:00",
                    "disposition_time": "2026-01-02 17:30:00",
                    "interval_hours": 8.5,
                    "outcome": "overdue",
                }
            ]
        },
    }
    cv_payload = build_remediation_copy_payload(
        item=cv_item,
        frozen_material={"tables": {}},
        material_source="frozen_job_snapshot",
    )
    assert cv_payload["can_copy"] is True
    assert cv_payload["mode"] == "copy_verified_facts"
    assert "血钾（PH）" in cv_payload["copy_template"]["base_text"]
    assert "8.5 小时" in cv_payload["copy_template"]["base_text"]


def test_clinical_sources_prepare_request_allows_remediation_copy_when_cdm_disabled(monkeypatch) -> None:
    """Live middleware regression: remediation-copy settings & read-only payload endpoints must not fail with 409 clinical_source_disabled."""
    from types import SimpleNamespace
    from app.services import clinical_sources

    monkeypatch.setattr(clinical_sources, "fixed_cdm", lambda: True)
    monkeypatch.setattr(
        clinical_sources,
        "configuration",
        lambda: clinical_sources.SourceSettings(
            default_source="independent_cdm",
            legacy_enabled=False,
            cdm=clinical_sources.CDMProfile(enabled=False),
        ),
    )

    for method, path in (
        ("GET", "/api/v1/qc/sichuan/workspace/remediation-copy/settings"),
        ("PUT", "/api/v1/qc/sichuan/workspace/remediation-copy/settings"),
        ("POST", "/api/v1/qc/sichuan/workspace/remediation-copy"),
    ):
        req = SimpleNamespace(
            method=method,
            url=SimpleNamespace(path=path),
            headers={},
            query_params={},
            path_params={},
            state=SimpleNamespace(),
        )
        clinical_sources.prepare_request(req)
        assert getattr(req.state, "clinical_source", None) is not None


def test_terminal_batch_job_cache_reuses_hydrated_job_without_bypassing_case_authz(
    monkeypatch, isolated_switch_dir, persistent_accounts
) -> None:
    """Performance cache must reuse terminal batch job hydration & indexing while always enforcing per-case authz."""
    qc_sichuan.clear_remediation_copy_job_cache()
    from app.services.sample_validation_rule_sets import WORKSPACE_BATCH_DRAFT_IDS

    get_calls = 0

    class _CountingTerminalWorkspace:
        def get_batch_job(self, *, job_id: str, created_by=None):
            nonlocal get_calls
            get_calls += 1
            return {
                "id": job_id,
                "status": "completed",
                "draft_id": next(iter(WORKSPACE_BATCH_DRAFT_IDS)),
                "created_by": "u-qc_manager",
                "job_type": "sichuan_batch_qc",
                "filters": {
                    "rule_set_key": "other_test_set",
                    "record_refs": [
                        {"institute_id": "H1", "patient_id": "P1", "visit_id": "V1"},
                    ],
                },
                "items": [
                    {**_synthetic_item("LX0609-08-01-02"), "institute_id": "H1", "patient_id": "P1", "visit_id": "V1"},
                    {**_synthetic_item("LX0609-06-01-04"), "institute_id": "H1", "patient_id": "P1", "visit_id": "V1"},
                ],
            }

        def list_record_result_case_refs(self, *, job_id: str):
            return [CaseRef(institute_id="H1", patient_id="P1", visit_id="V1")]

    ws = _CountingTerminalWorkspace()
    monkeypatch.setattr(
        qc_sichuan,
        "load_job_bound_frozen_material",
        lambda **_kwargs: (_full_synthetic_frozen_material(), "frozen_job_snapshot"),
    )
    client = _make_client(
        monkeypatch,
        {"id": "u-qc_manager", "roles": ["qc_manager"], "email": "mgr@example.test"},
        ws,
    )

    r1 = client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={
            "rule_id": "LX0609-08-01-02",
            "institute_id": "H1",
            "patient_id": "P1",
            "visit_id": "V1",
            "job_id": "job-term-cache-1",
            "result_view": "job",
        },
    )
    assert r1.status_code == 200 and r1.json()["data"]["can_copy"] is True
    assert get_calls == 1

    # Second rule in the SAME terminal job reuses cached hydrated job bundle (get_calls stays 1!)
    r2 = client.post(
        "/api/v1/qc/sichuan/workspace/remediation-copy",
        json={
            "rule_id": "LX0609-06-01-04",
            "institute_id": "H1",
            "patient_id": "P1",
            "visit_id": "V1",
            "job_id": "job-term-cache-1",
            "result_view": "job",
        },
    )
    assert r2.status_code == 200 and r2.json()["data"]["can_copy"] is True
    assert get_calls == 1

    # Running (non-terminal) job must NOT be cached
    running_calls = 0

    class _CountingRunningWorkspace(_CountingTerminalWorkspace):
        def get_batch_job(self, *, job_id: str, created_by=None):
            nonlocal running_calls
            running_calls += 1
            data = super().get_batch_job(job_id=job_id, created_by=created_by)
            data["status"] = "running"
            return data

    client_run = _make_client(
        monkeypatch,
        {"id": "u-qc_manager", "roles": ["qc_manager"], "email": "mgr@example.test"},
        _CountingRunningWorkspace(),
    )
    for rid in ("LX0609-08-01-02", "LX0609-06-01-04"):
        resp = client_run.post(
            "/api/v1/qc/sichuan/workspace/remediation-copy",
            json={
                "rule_id": rid,
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "job_id": "job-running-1",
                "result_view": "job",
            },
        )
        assert resp.status_code == 200
    assert running_calls == 2
    qc_sichuan.clear_remediation_copy_job_cache()


def test_consultation_03_01_05_extracts_only_consulting_physician_actionable_advice() -> None:
    """03-01-05 must ignore preamble diagnoses/CT/exam/follow-up/遵嘱执行 and scope to flagged evidence docs."""
    from app.services.luxian_0609.remediation_copy_materials import extract_consultation_opinions

    # Synthetic Case 1: numbered diagnosis list + CT recap + consulting doctor exam & diagnosis + concrete TCM advice + follow-up + 遵嘱执行
    tcm_text = (
        "目前考虑诊断:1.测试诊断甲;2.测试诊断乙;3.测试诊断丙;4.测试诊断丁。"
        "目前患者禁食,2026-07-15 上腹部CT平扫:腹腔肠壁肿厚,建议随诊复查。"
        "故请中医科会诊评估是否可予以中药灌肠;某医师指示:患者呈浅昏迷,保留胃管,"
        "上腹部CT提示腹腔肠壁肿厚,结合病史及辅查,我科诊断:肠结,腑气不通,"
        "我科可予以中药灌肠通便、益气扶正,方选:大承气汤加减配合治疗,如有不适,我科随访;以上会诊意见遵嘱执行。医生签名:"
    )
    # Synthetic Case 2: surgical consultation with exam + rectal exam + CT + differential diagnosis + concrete treatment + conditional transfer + 遵嘱执行
    surg_text = (
        "患者腹痛,已完善腹部CT平扫,故请普通外科会诊协助诊治,普通外科某医师会诊后指示:"
        "患者查体:腹软,全腹压痛。肛查:未触及肿物。腹部CT示结肠内容物多。"
        "我科考虑:不完全肠梗阻、尿潴留?。可暂予止痛、导尿对症治疗,"
        "若CT结果回示明确空腔脏器穿孔,可转我科治疗。遵嘱执行。"
    )
    # Unflagged compliant consultation that should be ignored when evidence points only to the flagged doc
    other_text = "神经内科某医师会诊意见：1.完善头颅MRI。我科处理：已开立头颅MRI检查。"

    ops_tcm = extract_consultation_opinions(
        {"tables": {"consultation_record": [{"document_id": "doc-tcm", "record_content": tcm_text}]}}
    )
    assert [o["text"] for o in ops_tcm] == ["予以中药灌肠通便、益气扶正,方选:大承气汤加减配合治疗"]

    ops_surg = extract_consultation_opinions(
        {"tables": {"consultation_record": [{"document_id": "doc-surg", "record_content": surg_text}]}}
    )
    assert [o["text"] for o in ops_surg] == ["可暂予止痛、导尿对症治疗"]

    # Document scoping via evidence_links record_time: ignore unrelated consultation rows
    scoped = extract_consultation_opinions(
        {
            "tables": {
                "consultation_record": [
                    {"document_id": "doc-tcm", "record_time": "2026-07-19 13:56:00", "record_content": tcm_text},
                    {"document_id": "doc-other", "record_time": "2026-07-18 10:00:00", "record_content": other_text},
                ]
            }
        },
        evidence=[{"record_time": "2026-07-19 13:56:00", "source_label": "请会诊执行记录"}],
    )
    assert [o["text"] for o in scoped] == ["予以中药灌肠通便、益气扶正,方选:大承气汤加减配合治疗"]


def test_consultation_03_01_05_filters_embedded_imaging_reports_and_matches_source_document_id() -> None:
    """03-01-05 抽取必须屏蔽嵌套影像的“诊断意见:”与检查数值，并按 source_document_id 精准隔离同分钟其他文书。"""
    from app.services.luxian_0609.remediation_copy_service import build_remediation_copy_payload

    resp_text = (
        "患者高龄，拟近期行手术，请呼吸内科会诊查房：患者病史敬悉。"
        "2026-08-28胸部螺旋CT平扫:诊断意见:慢支炎、肺气肿、左肺下叶肺大泡；心影增大。"
        "血常规 *白细胞计数:7.71*10TSS029/L*血红蛋白:125g/L。"
        "考虑:1.慢性阻塞性肺疾病?；建议完善肺功能及支气管舒张试验明确有无慢阻肺；嘱戒烟，羧甲司坦10ml tid祛痰止咳对症。遵执。"
    )
    anesthesia_same_minute = (
        "患者拟近期行手术，请麻醉科会诊查房：围术期注意监测血压，维持血流动力学稳定。遵执。"
    )
    neuro_same_minute = (
        "请神经内科会诊查房：我科考虑：陈旧性腔梗。若患者无禁忌，可予阿司匹林肠溶片100mg Qd抗血小板聚集。以上已遵嘱执行，家属表示商量后再决定。"
    )
    frozen = {
        "tables": {
            "consultation_record": [
                {"document_id": "doc-resp", "record_time": "2026-08-29 15:08:00", "record_content": resp_text},
                {"document_id": "doc-anes", "record_time": "2026-08-29 15:12:00", "record_content": anesthesia_same_minute},
                {"document_id": "doc-neuro", "record_time": "2026-08-29 15:12:00", "record_content": neuro_same_minute},
            ]
        }
    }
    item = {
        "rule_id": "LX0609-03-01-05",
        "status": "non_compliant",
        "reason_code": "requirement_violated",
        "customer_evidence": [
            {"source_type": "consultation_record", "source_document_id": "doc-resp", "record_time": "2026-08-29 15:08:00"},
            {"source_type": "consultation_record", "source_document_id": "doc-neuro", "record_time": "2026-08-29 15:12:00"},
        ],
    }
    payload = build_remediation_copy_payload(
        item=item,
        frozen_material=frozen,
        material_source="frozen_job_snapshot",
        job_id="job-test-030105",
    )
    values = [fact["value"] for fact in payload["verified_facts"]]
    joined = " | ".join(values)
    assert "肺功能" in joined and "羧甲司坦" in joined and "阿司匹林" in joined
    assert "慢支炎" not in joined and "心影增大" not in joined and "白细胞计数" not in joined
    assert "围术期注意监测血压" not in joined
    assert "以上已遵嘱执行" not in joined and "商量后再决定" not in joined


def test_promoted_anesthesia_rule_renders_group_d_guidance_and_keeps_acceptance_only_rules_unsupported() -> None:
    payload = build_remediation_copy_payload(
        item=_synthetic_item(
            "LX0609-04-04-03",
            status="non_compliant",
            facts={
                "failure_kind": "anesthesia_record_missing",
                "performed_anesthesia_confirmed": True,
                "checked_sources": ["anesthesia_record"],
            },
        ),
        frozen_material=_full_synthetic_frozen_material(),
        material_source="frozen_job_snapshot",
        job_id="job-surgery-d",
    )
    assert payload["available"] is True
    assert payload["rule_group"] == "D"
    assert payload["mode"] == "guidance_only"
    assert payload["can_copy"] is False
    assert payload["copy_template"] is None
    joined_facts = " | ".join(fact["value"] for fact in payload["verified_facts"])
    assert "缺少对应麻醉记录单" in joined_facts
    assert "麻醉记录单" in joined_facts
    _assert_no_middle_dot(payload)

    for acceptance_rule_id in ("LX0609-04-01-02", "LX0609-04-03-01"):
        blocked = build_remediation_copy_payload(
            item=_synthetic_item(acceptance_rule_id, status="non_compliant"),
            frozen_material=_full_synthetic_frozen_material(),
            material_source="frozen_job_snapshot",
            job_id="job-surgery-d",
        )
        assert blocked["available"] is False
        assert blocked["reason"] == "rule_not_supported"
        assert blocked["can_copy"] is False

