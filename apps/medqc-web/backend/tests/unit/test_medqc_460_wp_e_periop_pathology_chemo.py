"""WP-E 永久回归：H07-1 围术期与麻醉、H07-3 病理列名/终审时间/术中送检/病程引用、H05 化疗相对日期、H01/H06 肿瘤出院计划。"""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import case_material_snapshot
from app.services.automatic_material_scope import describe_source, guard_decision
from app.services.luxian_0609.chemotherapy_administration_facts import (
    SCHEMA_VERSION as CHEMO_SCHEMA_VERSION,
)
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.malignancy_fact import SCHEMA_VERSION as MALIGNANCY_SCHEMA
from app.services.luxian_0609.native_surgery_document_execution import (
    execute_luxian_0609_native_surgery_document_rules,
)
from app.services.luxian_0609.native_tumor_pathology_execution import (
    execute_luxian_0609_native_tumor_pathology_rules,
)
from app.services.luxian_0609.oncology_plan_facts import INDEXED_VERSION as ONCOLOGY_PLAN_INDEXED_VERSION
from app.services.luxian_0609.pathology_report_completeness import (
    evaluate_pathology_report_completeness,
)
from app.services.luxian_0609.pathology_trigger_absence import (
    assess_sample_pathology_trigger_candidates,
)
from app.services.luxian_0609.perioperative_trigger_absence import (
    assess_perioperative_trigger_candidates,
)
from app.services.material_review import material_review


class _StubLLMClient:
    def __init__(self, responses: Sequence[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls.append(prompt)
        if not self._responses:
            raise AssertionError("unexpected llm call")
        payload = self._responses.pop(0)
        content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            "_api_time": 0.01,
        }


def _build_session(
    rule_ids: Sequence[str],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    visit_id: str = "V-WPE",
    created_at: str = "2026-06-11T09:00:00+08:00",
    with_scopes: bool = False,
):
    scopes: dict[str, dict[str, Any]] = {}

    def reader(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        table_key = key.split(".")[0]
        rows = tuple(rows_by_source.get(key, rows_by_source.get(table_key, ())))
        scope = describe_source((), rows) if with_scopes else None
        if scope is not None:
            scopes[key] = scope
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=scope,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=tuple(rule_ids),
        institute_id="I1",
        patient_id="P1",
        visit_id=visit_id,
        source_schema=None,
        created_at=created_at,
        row_reader=reader,
        evaluation_horizon_snapshot={
            "institute_id": "I1",
            "patient_id": "P1",
            "visit_id": visit_id,
            "record_scene": "final",
            "evaluation_basis": "discharge_datetime",
            "resolution_status": "resolved",
            "evaluation_horizon": "2026-06-10",
            "admission_datetime": "2026-06-01 08:00:00",
            "discharge_datetime": "2026-06-10 12:00:00",
            "discharge_time_precision": "datetime",
        },
    )
    return session, scopes


# =====================================================================
# 1. H07-1: 04-04-03 非零秒差区间关联、anesthesia_method 受控回退 & 触发缺席
# =====================================================================


@pytest.mark.asyncio
async def test_h07_1_04_04_03_overlapping_intervals_without_zero_second_equality() -> None:
    rows = {
        "surgery_record": (
            {
                "document_id": "S1",
                "surgery_name": "腹腔镜下胆囊切除术",
                "surgeon": "张医师",
                "anesthesia_method": "全身麻醉",
                "surgery_begin_time": "2026-06-02 09:00:00+08:00",
                "surgery_end_time": "2026-06-02 10:30:00+08:00",
                "record_content": "腹腔镜下胆囊切除术手术记录，过程顺利。",
            },
        ),
        "anesthesia_record": (
            {
                "document_id": "A1",
                "surgery_name": "腹腔镜下胆囊切除术",
                "anesthesia_method": "全身麻醉",
                "anesthesia_begin_time": "2026-06-02 08:45:00+08:00",
                "surgery_begin_time": "2026-06-02 09:04:00+08:00",
                "surgery_end_time": "2026-06-02 10:27:00+08:00",
                "anesthesia_end_time": "2026-06-02 10:45:00+08:00",
                "record_content": "气管插管静吸复合全身麻醉记录单，术中生命体征平稳，苏醒良好。",
            },
        ),
    }
    sess, _ = _build_session(("LX0609-04-04-03",), rows, visit_id="V-ANES-OVERLAP")
    with material_review():
        out = await execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-04-03",),
            decision_rule_ids=("LX0609-04-04-03",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=out.decisions,
        expected_rule_ids=("LX0609-04-04-03",),
        snapshot=sess.snapshot,
        evidence_materials=sess.materials,
    )[0]
    assert reduced.final_state.value == "compliant"


@pytest.mark.asyncio
async def test_h07_1_04_04_03_disjoint_intervals_and_empty_shell_rejected() -> None:
    # 互不相交区间 → association_failed
    disjoint_rows = {
        "surgery_record": (
            {
                "document_id": "S1",
                "surgery_name": "阑尾切除术",
                "surgeon": "张医师",
                "anesthesia_method": "全身麻醉",
                "surgery_begin_time": "2026-06-02 08:00:00+08:00",
                "surgery_end_time": "2026-06-02 09:00:00+08:00",
                "record_content": "阑尾切除术过程顺利。",
            },
        ),
        "anesthesia_record": (
            {
                "document_id": "A1",
                "surgery_name": "阑尾切除术",
                "anesthesia_method": "全身麻醉",
                "surgery_begin_time": "2026-06-02 13:00:00+08:00",
                "surgery_end_time": "2026-06-02 14:00:00+08:00",
                "record_content": "全身麻醉记录单，过程顺利。",
            },
        ),
    }
    sess_disjoint, _ = _build_session(("LX0609-04-04-03",), disjoint_rows, visit_id="V-ANES-DISJOINT")
    with material_review():
        out_disjoint = await execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-04-03",),
            decision_rule_ids=("LX0609-04-04-03",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=sess_disjoint.snapshot,
            evidence_materials=sess_disjoint.materials,
        )
    assert out_disjoint.decisions[0].evidence_state.value == "data_gap"
    assert out_disjoint.decisions[0].reason_code == "association_failed"

    # 红线：空壳麻醉记录单绝不能由手术记录或术后访视代填！
    shell_rows = {
        "surgery_record": disjoint_rows["surgery_record"],
        "postane_surveil_record": (
            {"document_id": "PA1", "anesthesia_method": "全身麻醉", "record_time": "2026-06-02 18:00:00"},
        ),
        "anesthesia_record": (
            {
                "document_id": "A-EMPTY",
                "surgery_begin_time": "2026-06-02 08:00:00+08:00",
                "surgery_end_time": "2026-06-02 09:00:00+08:00",
                "record_content": "",
            },
        ),
    }
    sess_shell, _ = _build_session(("LX0609-04-04-03",), shell_rows, visit_id="V-ANES-SHELL")
    with material_review():
        out_shell = await execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-04-03",),
            decision_rule_ids=("LX0609-04-04-03",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=sess_shell.snapshot,
            evidence_materials=sess_shell.materials,
        )
    assert out_shell.decisions[0].evidence_state.value == "data_gap"


@pytest.mark.asyncio
async def test_h07_1_04_04_03_method_fallback_to_postane_or_substantive_prose() -> None:
    rows = {
        "surgery_record": (
            {
                "document_id": "S1",
                "surgery_id": "SG1",
                "surgery_name": "腹腔镜胆囊切除术",
                "surgeon": "李医师",
                "anesthesia_method": "",
                "surgery_begin_time": "2026-06-02 09:00:00+08:00",
                "surgery_end_time": "2026-06-02 10:20:00+08:00",
                "record_content": "腹腔镜胆囊切除术过程顺利，术中出血约10ml。",
            },
        ),
        "anesthesia_record": (
            {
                "document_id": "A1",
                "surgery_id": "SG1",
                "anesthesia_method": "",
                "surgery_begin_time": "2026-06-02 09:03:00+08:00",
                "surgery_end_time": "2026-06-02 10:18:00+08:00",
                "record_content": "患者入室后行气管插管静吸复合全麻，术中生命体征平稳，术毕拔管安返病房。",
            },
        ),
        "postane_surveil_record": (
            {
                "document_id": "PA1",
                "surgery_id": "SG1",
                "anesthesia_method": "全身麻醉",
                "record_time": "2026-06-02 18:00:00",
                "record_content": "术后访视：神志清，呼吸循环稳定。",
            },
        ),
    }
    sess, _ = _build_session(("LX0609-04-04-03",), rows, visit_id="V-ANES-FALLBACK")
    with material_review():
        out = await execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-04-03",),
            decision_rule_ids=("LX0609-04-04-03",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
    assert out.decisions[0].qc_direction.value == "satisfied"


def test_h07_1_perioperative_absence_empty_risk_table_and_mr_surgery_downgrade() -> None:
    base_auto_state = {
        "protocol": "cdm-auto-v1",
        "identity": ["I1", "P1", "V-PERIOP"],
        "binding": "cdm-auto-v1:test",
        "automatic_material": {
            "protocol": "cdm-auto-v1",
            "sources": {
                "surgery_record": {"status": "empty_unconfirmed", "coverage": "unknown"},
                "anesthesia_record": {"status": "empty_unconfirmed", "coverage": "unknown"},
                "surgery_safecheck_record": {"status": "empty_unconfirmed", "coverage": "unknown"},
                "surgery_application": {"status": "empty_unconfirmed", "coverage": "unknown"},
                # 空表/缺表 surgery_risk_assessment 不再触发强健康必检硬阻断
                "surgery_risk_assessment": {"status": "table_missing", "coverage": "unknown"},
                "inpat_nondrug_order": {"status": "available", "coverage": "unknown"},
                "discharge_record": {"status": "available", "coverage": "unknown"},
                "daily_course_record": {"status": "available", "coverage": "unknown"},
                "senior_course_record": {"status": "empty_unconfirmed", "coverage": "unknown"},
                "first_course_record": {"status": "available", "coverage": "unknown"},
            },
        },
        "tables": {
            "surgery_record": [],
            "anesthesia_record": [],
            "surgery_safecheck_record": [],
            "surgery_application": [],
            "surgery_risk_assessment": [],
            "mr_surgery": [
                {
                    "surgery_name": "经外周静脉穿刺中心静脉置管术",
                    "anesthesia_method": "局部麻醉",
                }
            ],
            "inpat_nondrug_order": [
                {"order_name": "心电监护", "order_type": "护理", "order_status": "已执行"}
            ],
            "discharge_record": [
                {
                    "document_id": "D1",
                    "document_status": "Save",
                    "treatment_course": "患者住院期间仅行内科保守抗感染治疗及床旁置管，未行外科手术。",
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [],
            "first_course_record": [],
        },
    }
    with case_material_snapshot.activate(base_auto_state), material_review():
        cand = assess_perioperative_trigger_candidates()
    assert cand.hard_blocked is False
    assert cand.has_conflict_trigger is True
    assert any(d.source_table == "mr_surgery" for d in cand.candidate_docs)
    assert cand.anesthesia_absent_possible is True

    # 若 mr_surgery 为非局麻操作 → 严格隔离 04-04-03（anesthesia_absent_possible=False）
    non_local_state = json.loads(json.dumps(base_auto_state))
    non_local_state["tables"]["mr_surgery"] = [
        {"surgery_name": "无痛胃镜检查", "anesthesia_method": "静脉麻醉"}
    ]
    with case_material_snapshot.activate(non_local_state), material_review():
        cand_nl = assess_perioperative_trigger_candidates()
    assert cand_nl.hard_blocked is False
    assert cand_nl.anesthesia_absent_possible is False

    # 若 mr_surgery 为官方目录确认的外科手术 → 仍硬阻断
    surgical_state = json.loads(json.dumps(base_auto_state))
    surgical_state["tables"]["mr_surgery"] = [{"surgery_name": "阑尾切除术"}]
    with case_material_snapshot.activate(surgical_state), material_review():
        cand_surg = assess_perioperative_trigger_candidates()
    assert cand_surg.hard_blocked is True

    # C19 保护：缺手术记录但存在未由目录确认非手术的麻醉记录 → 仍硬阻断
    c19_state = json.loads(json.dumps(base_auto_state))
    c19_state["tables"]["mr_surgery"] = []
    c19_state["tables"]["anesthesia_record"] = [
        {"document_id": "A1", "record_content": "全身麻醉记录：患者入室行气管插管全麻手术，过程平稳。"}
    ]
    with case_material_snapshot.activate(c19_state), material_review():
        cand_c19 = assess_perioperative_trigger_candidates()
    assert cand_c19.hard_blocked is True


# =====================================================================
# 2. H07-3: 病理列名修复、review_datetime 受控替代、病程引用与 surgery_process 核实
# =====================================================================


@pytest.mark.parametrize(
    "cdm_col",
    ("specimen_received_time", "specimen_invitro_time", "specimen_fixation_time", "request_datetime"),
)
def test_h07_3_pathology_report_completeness_reads_real_cdm_anchor_columns(cdm_col: str) -> None:
    master_rows = (
        {
            "pathology_id": "P-2026-01",
            cdm_col: "2026-06-08 10:00:00",
            "formal_turnaround_days": 5,
            "record_content": "本次住院已完成病理检查。",
        },
    )
    out = evaluate_pathology_report_completeness(
        master_rows=master_rows,
        report_rows=(),
        source_states={"pathology_exam_master": "present", "pathology_exam_report": "empty"},
        source_completeness={"pathology_exam_master": "complete", "pathology_exam_report": "complete"},
        document_refs=lambda _src, _rows: ("a" * 64,),
        evaluation_time=datetime(2026, 6, 10, 12, 0, 0),
    )
    assert out.status == "data_gap"
    assert out.reason_code == "evaluation_window_not_mature"


@pytest.mark.asyncio
async def test_h07_3_06_02_03_review_datetime_final_and_course_id_citation() -> None:
    # report_datetime 缺失，但同表 review_datetime 确属正式终审发布，且病程明确引用对应病理号与具体结论
    rows = {
        "pathology_exam_master": (
            {"document_id": "PM1", "pathology_id": "BL2026-8899", "specimen_name": "胃窦活检组织"},
        ),
        "pathology_exam_report": (
            {
                "document_id": "PR1",
                "pathology_id": "BL2026-8899",
                "report_status": "已审核",
                "review_datetime": "2026-06-05 14:00:00",
                "reviewer": "王主任",
                "diagnosis": "胃窦低分化腺癌。",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC1",
                "record_datetime": "2026-06-06 09:00:00",
                "record_content": "查房记录：病理号 BL2026-8899 回报示胃窦低分化腺癌，拟行多学科讨论。",
            },
        ),
        "surgery_record": (),
        "senior_course_record": (),
    }
    sess, _ = _build_session(("LX0609-06-02-03",), rows, visit_id="V-PATH-REV-OK")
    with material_review():
        out = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-06-02-03",),
            decision_rule_ids=("LX0609-06-02-03",),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id="I1",
            patient_id="P1",
            visit_id="V-PATH-REV-OK",
            source_schema=None,
            llm_client=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
    assert out.decisions[0].qc_direction.value == "satisfied"

    # 反例：review_datetime 属于“预审/草稿/初步报告”不得替代正式 report_datetime
    draft_rows = {
        **rows,
        "pathology_exam_report": (
            {
                "document_id": "PR-PRE",
                "pathology_id": "BL2026-8899",
                "report_status": "预审",
                "review_datetime": "2026-06-05 14:00:00",
                "diagnosis": "胃窦低分化腺癌。",
            },
        ),
    }
    sess_pre, _ = _build_session(("LX0609-06-02-03",), draft_rows, visit_id="V-PATH-PRE")
    with material_review():
        out_pre = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-06-02-03",),
            decision_rule_ids=("LX0609-06-02-03",),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id="I1",
            patient_id="P1",
            visit_id="V-PATH-PRE",
            source_schema=None,
            llm_client=None,
            evidence_snapshot=sess_pre.snapshot,
            evidence_materials=sess_pre.materials,
        )
    assert out_pre.decisions[0].evidence_state.value == "data_gap"


def test_h07_3_pathology_trigger_absence_scans_surgery_process() -> None:
    auto_state = {
        "protocol": "cdm-auto-v1",
        "identity": ["I1", "P1", "V-PATH-PROC"],
        "binding": "cdm-auto-v1:test",
        "automatic_material": {
            "protocol": "cdm-auto-v1",
            "sources": {
                "pathology_exam_master": {"status": "empty_unconfirmed", "coverage": "unknown"},
                "pathology_exam_report": {"status": "empty_unconfirmed", "coverage": "unknown"},
                "inpat_nondrug_order": {"status": "available", "coverage": "unknown"},
                "discharge_record": {"status": "available", "coverage": "unknown"},
            },
        },
        "tables": {
            "pathology_exam_master": [],
            "pathology_exam_report": [],
            "inpat_nondrug_order": [
                {"order_name": "常规心电监护", "order_type": "护理", "order_status": "已执行"}
            ],
            "surgery_record": [
                {
                    "document_id": "SR1",
                    "document_title": "手术记录",
                    "record_content": "",
                    "surgery_process": "术中完整切除胆囊，切除标本送病理检查明确性质。",
                }
            ],
            "discharge_record": [
                {
                    "document_id": "DR1",
                    "document_status": "Save",
                    "treatment_course": "患者入院后行手术治疗，术后恢复可，准予出院。",
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [],
            "first_course_record": [],
        },
    }
    with case_material_snapshot.activate(auto_state), material_review():
        cand = assess_sample_pathology_trigger_candidates()
    assert any(s.source_table == "surgery_record" and "送病理检查" in s.excerpt for s in cand.candidate_snippets)
    assert any(n.source_table == "surgery_record" and "送病理检查" in n.excerpt for n in cand.narrative_snippets)


# =====================================================================
# 3. H05: 05-02-01 化疗正文“今日”受控结合同日 submit_datetime
# =====================================================================


@pytest.mark.asyncio
async def test_h05_05_02_01_relative_today_with_clean_same_day_submit_datetime() -> None:
    base_rows = {
        "diagnosis": (
            {"document_id": "DG1", "diagnosis_type": "出院诊断", "diagnosis_name": "结肠恶性肿瘤", "diagnosis_code": "C18.9"},
        ),
        "discharge_record": (
            {"document_id": "DR1", "record_content": "出院诊断：结肠恶性肿瘤。"},
        ),
        "inpat_registration.discharge_horizon": (
            {"discharge_datetime": "2026-06-10 12:00:00"},
        ),
        "inpat_drug_order": (
            {
                "document_id": "ORD1",
                "order_id": "O-OXA-1",
                "generic_name": "奥沙利铂",
                "drug_type": "抗肿瘤化疗药",
                "single_dose": "130",
                "single_dose_unit": "mg",
                "drug_apply_method": "静滴",
                "prescribed_datetime": "2026-06-03 09:00:00",
                "order_status": "已执行",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC1",
                "document_title": "日常病程记录",
                "submit_datetime": "2026-06-03 17:00:00",
                "record_content": "患者今日予奥沙利铂130mg静滴化疗，过程顺利无不良反应。",
            },
        ),
        "senior_course_record": (),
        "admission_record_diagnosis": (),
        "discharge_record_diagnosis": (),
        "pathology_exam_report": (),
    }
    chemo_payload = {
        "schema_version": CHEMO_SCHEMA_VERSION,
        "documents": [
            {
                "document_ref": "d1",
                "coverage": "complete",
                "facts": [
                    {
                        "target": 0,
                        "action": "administered",
                        "quote": "患者今日予奥沙利铂130mg静滴化疗",
                        "drug_quote": "奥沙利铂",
                        "dose_quote": "130mg",
                        "route_quote": "静滴",
                        "date_quote": "今日",
                    }
                ],
            }
        ],
    }
    sess, _ = _build_session(("LX0609-05-02-01",), base_rows, visit_id="V-CHEMO-OK")
    stub = _StubLLMClient([chemo_payload])
    out = await execute_luxian_0609_native_tumor_pathology_rules(
        rule_ids=("LX0609-05-02-01",),
        decision_rule_ids=("LX0609-05-02-01",),
        wrapper_rules=(),
        evidence_payload=None,
        institute_id="I1",
        patient_id="P1",
        visit_id="V-CHEMO-OK",
        source_schema=None,
        llm_client=stub,
        evidence_snapshot=sess.snapshot,
        evidence_materials=sess.materials,
    )
    assert out.decisions[0].qc_direction.value == "satisfied"

    # 反例：存在补录/跨日修订冲突时，绝不允许用 submit_datetime 绑定“今日”
    backfill_rows = {
        **base_rows,
        "daily_course_record": (
            {
                "document_id": "DC-BF",
                "document_title": "日常病程记录（补记）",
                "submit_datetime": "2026-06-03 17:00:00",
                "last_modified_datetime": "2026-06-05 10:00:00",
                "record_content": "患者今日予奥沙利铂130mg静滴化疗，过程顺利无不良反应。",
            },
        ),
    }
    sess_bf, _ = _build_session(("LX0609-05-02-01",), backfill_rows, visit_id="V-CHEMO-BF")
    stub_bf = _StubLLMClient([chemo_payload])
    out_bf = await execute_luxian_0609_native_tumor_pathology_rules(
        rule_ids=("LX0609-05-02-01",),
        decision_rule_ids=("LX0609-05-02-01",),
        wrapper_rules=(),
        evidence_payload=None,
        institute_id="I1",
        patient_id="P1",
        visit_id="V-CHEMO-BF",
        source_schema=None,
        llm_client=stub_bf,
        evidence_snapshot=sess_bf.snapshot,
        evidence_materials=sess_bf.materials,
    )
    assert out_bf.decisions[0].evidence_state.value == "data_gap"


# =====================================================================
# 4. H01 & H06: 08-01-04 确诊恶性（含出院记录正文回退）缺计划判违规 + 疑诊待排保留 S05
# =====================================================================


@pytest.mark.asyncio
async def test_h01_h06_08_01_04_discharge_diagnosis_fallback_and_single_doc_non_compliant() -> None:
    rows = {
        "diagnosis": (),
        "discharge_record_diagnosis": (),
        "pathology_exam_report": (),
        "death_record": (),
        "inpat_registration.discharge_horizon": ({"discharge_datetime": "2026-06-10 12:00:00"},),
        "discharge_record": (
            {
                "document_id": "DIS-M1",
                "document_title": "出院记录",
                "document_status": "Save",
                "treatment_course": "患者因右肺恶性肿瘤（腺癌）住院行对症支持治疗，病情平稳。",
                "discharge_order": "注意休息，避免劳累，清淡饮食。",
                "record_content": (
                    "出院诊断：右肺恶性肿瘤（腺癌）。"
                    "诊疗经过：患者入院后完善检查，明确右肺腺癌，予对症支持治疗后好转出院。"
                    "出院医嘱：注意休息，避免劳累，清淡饮食。"
                ),
            },
        ),
    }
    sess, scopes = _build_session(
        ("LX0609-08-01-04",), rows, visit_id="V-ONCO-FB", with_scopes=True
    )
    stub = _StubLLMClient(
        [
            {
                "schema_version": MALIGNANCY_SCHEMA,
                "results": [{"ref": "D01", "state": "explicit_malignant"}],
            },
            {
                "schema_version": ONCOLOGY_PLAN_INDEXED_VERSION,
                "state": "not_documented",
                "sentence_id": "s01",
            },
        ]
    )
    ctx = {"automatic_material": {"protocol": "cdm-auto-v1", "sources": scopes}}
    with case_material_snapshot.activate(ctx), material_review():
        out = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-08-01-04",),
            decision_rule_ids=("LX0609-08-01-04",),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id="I1",
            patient_id="P1",
            visit_id="V-ONCO-FB",
            source_schema=None,
            llm_client=stub,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        guarded = guard_decision(
            out.decisions[0],
            ("discharge_record", "diagnosis"),
            materials=sess.materials,
        )
    assert guarded.qc_direction.value == "defect"
    assert guarded.reason_code == "requirement_violated"


@pytest.mark.asyncio
async def test_h06_08_01_04_suspected_malignancy_never_non_compliant() -> None:
    rows = {
        "diagnosis": (),
        "discharge_record_diagnosis": (),
        "pathology_exam_report": (),
        "death_record": (),
        "inpat_registration.discharge_horizon": ({"discharge_datetime": "2026-06-10 12:00:00"},),
        "discharge_record": (
            {
                "document_id": "DIS-SUSP",
                "document_title": "出院记录",
                "document_status": "Save",
                "treatment_course": "肺部占位性质待定，考虑Ca?，待进一步病理明确。",
                "discharge_order": "注意休息。",
                "record_content": (
                    "出院诊断：肺部占位待排（考虑Ca?）。"
                    "诊疗经过：住院期间予对症处理，未明确恶性。"
                    "出院医嘱：注意休息。"
                ),
            },
        ),
    }
    sess, scopes = _build_session(
        ("LX0609-08-01-04",), rows, visit_id="V-ONCO-SUSP", with_scopes=True
    )
    ctx = {"automatic_material": {"protocol": "cdm-auto-v1", "sources": scopes}}
    with case_material_snapshot.activate(ctx), material_review():
        out = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-08-01-04",),
            decision_rule_ids=("LX0609-08-01-04",),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id="I1",
            patient_id="P1",
            visit_id="V-ONCO-SUSP",
            source_schema=None,
            llm_client=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
    # 疑诊待排绝不判违规，保留 data_gap（供展示层 S05 人工复核）
    assert out.decisions[0].evidence_state.value == "data_gap"
    assert out.decisions[0].qc_direction.value != "defect"
