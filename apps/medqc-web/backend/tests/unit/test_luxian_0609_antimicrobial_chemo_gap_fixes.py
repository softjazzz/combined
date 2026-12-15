"""LX0609 抗菌药物与化疗族（05-01-04 / 05-01-06 / 05-02-01）定向修复与反例回归。

全部使用纯合成样本与受控桩，不触碰真实数据库或真实模型。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from app.services.luxian_0609 import native_extended_document_execution as ned
from app.services.luxian_0609 import native_tumor_pathology_execution as tumor
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.executor_registry import (
    resolve_legacy_executor_material_source_keys,
)
from app.services.luxian_0609.extended_document import antimicrobial_family as amf
from app.services.luxian_0609.malignancy_fact import SCHEMA_VERSION as MALIGNANCY_SCHEMA_VERSION
from app.services.material_review import material_review


def _build_session(
    rule_ids: tuple[str, ...],
    rows: Mapping[str, tuple[dict[str, Any], ...]],
    *,
    executor_key: str,
    horizon_date: str = "2026-06-15",
    horizon_datetime: str = "2026-06-15 10:00:00",
    horizon_snapshot: Mapping[str, Any] | None = None,
):
    def read(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        return SnapshotSourceRows.create(
            source_key=key,
            rows=tuple(rows.get(key, ())),
            truncated=False,
            limit_rows=100,
        )

    snap = (
        dict(horizon_snapshot)
        if horizon_snapshot is not None
        else {
            "institute_id": "SYNTH_INST",
            "patient_id": "SYNTH_PAT",
            "visit_id": "SYNTH_VIS",
            "record_scene": "running",
            "evaluation_basis": "task_frozen_date",
            "resolution_status": "resolved",
            "evaluation_horizon": horizon_date,
        }
    )
    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id="SYNTH_INST",
        patient_id="SYNTH_PAT",
        visit_id="SYNTH_VIS",
        source_schema=None,
        created_at="2026-06-16T10:00:00+08:00",
        row_reader=read,
        evaluation_as_of_date=horizon_date,
        evaluation_horizon_policy="frozen_task_date",
        evaluation_horizon_snapshot=snap,
        additional_source_keys=resolve_legacy_executor_material_source_keys(
            (executor_key,), selected_rule_ids=rule_ids
        ),
    )


def _drug(order_id: str, name: str, start: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "document_id": order_id,
        "order_id": order_id,
        "generic_name": name,
        "order_name": name,
        "drug_apply_method": "静脉滴注",
        "planned_start_datetime": start,
        "prescribed_datetime": start,
        "order_status": "已执行",
    }
    row.update(extra)
    return row


class _StubApprovalClient:
    def __init__(
        self,
        quotes_by_drug: Mapping[str, str],
        *,
        envelope_style: str = "openai",
        finish_reason: str = "stop",
    ) -> None:
        self._quotes = dict(quotes_by_drug)
        self._envelope_style = envelope_style
        self._finish_reason = finish_reason
        self.calls = 0

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        payload = json.loads(prompt.rsplit("INPUT_JSON=", 1)[1])
        texts = {doc["doc_ref"]: doc["text"] for doc in payload["documents"]}
        events = []
        for ev in payload["events"]:
            quote = self._quotes.get(ev["drug"], "")
            ref = next((r for r in ev["doc_refs"] if quote and quote in texts.get(r, "")), "")
            events.append(
                {
                    "event_id": ev["event_id"],
                    "documented_use": "yes" if ref else "no",
                    "approval_quote": quote if ref else "",
                    "emergency_indication_quote": "",
                    "quote_doc_refs": {"approval": ref, "emergency_indication": ""},
                }
            )
        body = json.dumps(
            {
                "schema_version": "lx0609_special_antimicrobial_approval_v1",
                "events": events,
            },
            ensure_ascii=False,
        )
        usage = {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}
        if self._envelope_style == "openai":
            return {
                "choices": [{"finish_reason": self._finish_reason, "message": {"content": body}}],
                "usage": usage,
            }
        return {
            self._envelope_style: body,
            "finish_reason": self._finish_reason,
            "usage": usage,
        }


# =====================================================================
# 1. LX0609-05-01-04: report_datetime 物理上界 & 结构化微生物实验室识别
# =====================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("use_material_review", [False, True])
@pytest.mark.parametrize(
    "case_id,lab_master,lab_item,expected_status,expected_reason",
    [
        (
            "report_before_first_order_pathogen_item_proves_pre_specimen",
            (
                {
                    "test_id": "T-DNA-1",
                    "labtest_subject": "外送",
                    "specimen": "咽拭子",
                    "request_datetime": "2026-06-01 10:00:00",
                    "sample_datetime": None,
                    "report_datetime": "2026-06-02 09:00:00",
                },
            ),
            (
                {
                    "test_id": "T-DNA-1",
                    "item_name": "肺炎支原体(MP-DNA)定性",
                    "result": "阴性（-）",
                    "report_time": "2026-06-02 09:00:00",
                },
            ),
            "compliant",
            "requirement_satisfied",
        ),
        (
            "report_before_first_order_microbiology_lab_smear_proves_pre_specimen",
            (
                {
                    "test_id": "T-SMEAR-1",
                    "labtest_subject": "微生物实验室",
                    "specimen": "痰",
                    "request_datetime": "2026-06-01 13:00:00",
                    "sample_datetime": None,
                    "report_datetime": "2026-06-02 11:00:00",
                },
            ),
            (
                {
                    "test_id": "T-SMEAR-1",
                    "item_name": "一般细菌涂片检查",
                    "result": "革兰阳性球菌3+",
                    "report_time": "2026-06-02 11:00:00",
                },
            ),
            "compliant",
            "requirement_satisfied",
        ),
        (
            "report_after_first_order_without_sample_time_stays_data_gap",
            (
                {
                    "test_id": "T-LATE-REP",
                    "labtest_subject": "微生物实验室",
                    "specimen": "痰",
                    "request_datetime": "2026-06-03 08:50:00",
                    "sample_datetime": None,
                    "report_datetime": "2026-06-05 09:00:00",
                },
            ),
            (
                {
                    "test_id": "T-LATE-REP",
                    "item_name": "痰一般细菌培养",
                    "result": "正常菌群生长",
                    "report_time": "2026-06-05 09:00:00",
                },
            ),
            "data_gap",
            "authoritative_time_missing",
        ),
        (
            "clock_inversion_request_after_report_fails_closed",
            (
                {
                    "test_id": "T-INV",
                    "labtest_subject": "微生物实验室",
                    "specimen": "痰",
                    "request_datetime": "2026-06-02 12:00:00",
                    "sample_datetime": None,
                    "report_datetime": "2026-06-02 10:00:00",
                },
            ),
            (
                {
                    "test_id": "T-INV",
                    "item_name": "痰一般细菌培养",
                    "result": "阴性",
                    "report_time": "2026-06-02 10:00:00",
                },
            ),
            "data_gap",
            "authoritative_time_missing",
        ),
        (
            "voided_report_before_first_order_fails_closed",
            (
                {
                    "test_id": "T-VOID",
                    "labtest_subject": "微生物实验室",
                    "specimen": "痰",
                    "document_status": "作废",
                    "request_datetime": "2026-06-01 10:00:00",
                    "sample_datetime": None,
                    "report_datetime": "2026-06-02 09:00:00",
                },
            ),
            (
                {
                    "test_id": "T-VOID",
                    "item_name": "一般细菌涂片检查",
                    "result": "革兰阳性球菌",
                    "report_time": "2026-06-02 09:00:00",
                },
            ),
            "data_gap",
            "authoritative_time_missing",
        ),
    ],
)
async def test_05_01_04_report_upper_bound_and_microbiology_master(
    use_material_review: bool,
    case_id: str,
    lab_master: tuple[dict[str, Any], ...],
    lab_item: tuple[dict[str, Any], ...],
    expected_status: str,
    expected_reason: str,
) -> None:
    rule = "LX0609-05-01-04"
    rows = {
        "inpat_drug_order": (
            _drug("O-PIP", "注射用哌拉西林钠他唑巴坦钠", "2026-06-03 09:00:00"),
            _drug("O-MER", "注射用美罗培南", "2026-06-04 09:00:00"),
        ),
        "labtest_master": lab_master,
        "labtest_item_report": lab_item,
    }
    session = _build_session((rule,), rows, executor_key="extended_document")
    ctx = material_review() if use_material_review else pytest.MonkeyPatch().context()
    with ctx:
        execution = await ned.execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rule,),
            decision_rule_ids=(rule,),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(rule),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert final["status"] == expected_status, case_id
    assert final["reason_code"] == expected_reason, case_id
    if expected_status == "compliant":
        ev_types = {e["source_type"] for e in final["customer_evidence"]}
        assert {"inpat_drug_order", "labtest_master", "labtest_item_report"} <= ev_types


# =====================================================================
# 2. LX0609-05-01-06: daily_course_record 内 ICU 主任医师会诊 & 响应格式兼容
# =====================================================================


@pytest.mark.parametrize(
    "text,quote,expected",
    [
        (
            "2026-06-03 10:44 记录\n鉴于患者肺部感染控制不佳，故请ICU合成甲主任医师会诊，经会诊后指出，建议使用亚胺培南抗感染治疗。\n医生签名：合成乙",
            "经会诊后指出，建议使用亚胺培南抗感染治疗",
            True,
        ),
        (
            "故请重症医学科合成甲副主任医师会诊，经会诊后指出：同意使用美罗培南加强抗感染。",
            "同意使用美罗培南加强抗感染",
            True,
        ),
        (
            "故请ICU合成甲主治医师会诊，经会诊后指出，建议使用亚胺培南抗感染治疗。",
            "建议使用亚胺培南抗感染治疗",
            False,
        ),
        (
            "故请ICU合成甲主任药师会诊，经会诊后指出，建议使用亚胺培南抗感染治疗。",
            "建议使用亚胺培南抗感染治疗",
            False,
        ),
        (
            "鉴于临床药学会诊意见,故请ICU合成甲主任医师就抗生素使用权限会诊,经会诊后指出:使用目的为:治疗-外科-药敏。故同意使用美罗培南加强肺部抗感染治疗。",
            "故请ICU合成甲主任医师就抗生素使用权限会诊,经会诊后指出:使用目的为:治疗-外科-药敏。故同意使用美罗培南加强肺部抗感染治疗。",
            True,
        ),
        (
            "鉴于临床药学会诊意见建议美罗培南,故请ICU合成甲主任医师会诊,经会诊后指出:暂观察。",
            "临床药学会诊意见建议美罗培南,故请ICU合成甲主任医师会诊,经会诊后指出:暂观察。",
            False,
        ),
        (
            "故请ICU合成甲主任医师会诊，暂观察病情。\n临床药师：建议使用亚胺培南抗感染治疗。",
            "建议使用亚胺培南抗感染治疗",
            False,
        ),
    ],
)
def test_05_01_06_icu_senior_consult_helper_positive_and_negative(
    text: str, quote: str, expected: bool
) -> None:
    assert amf._special_approval_by_authorized_expert(text, quote) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("use_material_review", [False, True])
@pytest.mark.parametrize("envelope_style", ["openai", "content", "text", "output_text", "response"])
async def test_05_01_06_daily_course_icu_chief_consult_timely_compliant(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    use_material_review: bool,
    envelope_style: str,
) -> None:
    monkeypatch.setenv(
        "LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR",
        str(tmp_path / f"freeze_{envelope_style}_{use_material_review}"),
    )
    rule = "LX0609-05-01-06"
    quote = "经会诊后指出，结合患者病情，建议使用亚胺培南抗感染治疗。"
    rows = {
        "inpat_drug_order": (
            _drug("O-IMI", "注射用亚胺培南西司他丁钠", "2026-06-03 08:56:00"),
        ),
        "daily_course_record": (
            {
                "document_id": "D-CONSULT-NOTE",
                "document_title": "记录",
                "record_time": "2026-06-03 10:44:00",
                "record_content": (
                    "2026-06-03 10:44 记录\n"
                    f"肺部感染控制不佳，故请ICU合成甲主任医师会诊，{quote}\n"
                    "医生签名：合成乙"
                ),
            },
        ),
        "consultation_record": (),
        "senior_course_record": (),
    }
    session = _build_session((rule,), rows, executor_key="extended_document")
    client = _StubApprovalClient({"亚胺培南": quote}, envelope_style=envelope_style)
    ctx = material_review() if use_material_review else pytest.MonkeyPatch().context()
    with ctx:
        execution = await ned.execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rule,),
            decision_rule_ids=(rule,),
            llm_client=client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(rule),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert client.calls == 1
    assert final["status"] == "compliant"
    assert final["reason_code"] == "requirement_satisfied"
    assert {(e["source_type"], e["source_document_id"]) for e in final["customer_evidence"]} == {
        ("inpat_drug_order", "O-IMI"),
        ("daily_course_record", "D-CONSULT-NOTE"),
    }


@pytest.mark.asyncio
async def test_05_01_06_daily_course_non_approval_and_late_consult_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(tmp_path / "freeze_neg"))
    rule = "LX0609-05-01-06"
    # 1. ICU 主任医师会诊但仅讨论转床（未批准使用亚胺培南）-> 模型返回空引文 -> non_compliant
    rows_bed = {
        "inpat_drug_order": (_drug("O-IMI", "注射用亚胺培南西司他丁钠", "2026-06-03 08:56:00"),),
        "daily_course_record": (
            {
                "document_id": "D-BED",
                "document_title": "记录",
                "record_time": "2026-06-03 10:44:00",
                "record_content": "故请ICU合成甲主任医师会诊，经会诊后指出：目前我科无床位，建议继续原科室观察。",
            },
        ),
    }
    session_bed = _build_session((rule,), rows_bed, executor_key="extended_document")
    exec_bed = await ned.execute_luxian_0609_native_extended_document_rules(
        rule_ids=(rule,),
        decision_rule_ids=(rule,),
        llm_client=_StubApprovalClient({}),
        evidence_snapshot=session_bed.snapshot,
        evidence_materials=session_bed.materials,
    )
    red_bed = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_bed.decisions,
        expected_rule_ids=(rule,),
        snapshot=session_bed.snapshot,
        evidence_materials=session_bed.materials,
    )[0]
    assert red_bed.final_state.value == "non_compliant"

    # 2. ICU 主任医师会诊超过 24 小时 -> non_compliant (material_review 下为 data_gap)
    quote_late = "经会诊后指出，建议使用亚胺培南抗感染治疗。"
    rows_late = {
        "inpat_drug_order": (_drug("O-IMI", "注射用亚胺培南西司他丁钠", "2026-06-03 08:56:00"),),
        "daily_course_record": (
            {
                "document_id": "D-LATE",
                "document_title": "记录",
                "record_time": "2026-06-05 10:00:00",
                "record_content": f"故请ICU合成甲主任医师会诊，{quote_late}",
            },
        ),
    }
    session_late = _build_session((rule,), rows_late, executor_key="extended_document")
    exec_late = await ned.execute_luxian_0609_native_extended_document_rules(
        rule_ids=(rule,),
        decision_rule_ids=(rule,),
        llm_client=_StubApprovalClient({"亚胺培南": quote_late}),
        evidence_snapshot=session_late.snapshot,
        evidence_materials=session_late.materials,
    )
    red_late = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_late.decisions,
        expected_rule_ids=(rule,),
        snapshot=session_late.snapshot,
        evidence_materials=session_late.materials,
    )[0]
    assert red_late.final_state.value == "non_compliant"
    assert red_late.reason_code == "requirement_violated"


# =====================================================================
# 3. LX0609-05-02-01: material_review 空药嘱时按恶性诊断区分不适用与待核
# =====================================================================


class _StubMalignancyClient:
    def __init__(self, state_by_ref: Mapping[str, str] | None = None, *, default_state: str = "explicit_nonmalignant") -> None:
        self._states = dict(state_by_ref or {})
        self._default = default_state
        self.calls = 0

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        refs = list(dict.fromkeys(re.findall(r'"ref"\s*:\s*"([DP]\d+)"', prompt)))
        body = json.dumps(
            {
                "schema_version": MALIGNANCY_SCHEMA_VERSION,
                "results": [
                    {"ref": ref, "state": self._states.get(ref, self._default)}
                    for ref in refs
                ],
            },
            ensure_ascii=False,
        )
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": body}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16},
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,diag_rows,path_rows,discharge_rows,expected_status,expected_reason",
    [
        (
            "benign_appendicitis_empty_drug_order_not_applicable",
            (
                {
                    "document_id": "D-DIAG-1",
                    "diagnosis_type": "出院诊断",
                    "diagnosis_name": "急性化脓性阑尾炎",
                    "diagnosis_code": "K35.800",
                },
            ),
            (
                {
                    "document_id": "D-PATH-1",
                    "pathology_id": "P-1",
                    "diagnosis": "(阑尾)：急性化脓性阑尾炎。",
                    "report_status": "审核",
                },
            ),
            ({"document_id": "D-DIS-1", "discharge_time": "2026-06-15 10:00:00"},),
            "not_applicable",
            "trigger_absent_complete",
        ),
        (
            "malignant_colon_cancer_empty_drug_order_stays_source_empty",
            (
                {
                    "document_id": "D-DIAG-M",
                    "diagnosis_type": "出院诊断",
                    "diagnosis_name": "结肠恶性肿瘤",
                    "diagnosis_code": "C18.9",
                },
            ),
            (),
            ({"document_id": "D-DIS-1", "discharge_time": "2026-06-15 10:00:00"},),
            "data_gap",
            "source_empty",
        ),
        (
            "voided_benign_diagnosis_empty_drug_order_stays_source_empty",
            (
                {
                    "document_id": "D-DIAG-V",
                    "diagnosis_type": "出院诊断",
                    "diagnosis_name": "急性阑尾炎",
                    "diagnosis_code": "K35.800",
                    "document_status": "作废",
                },
            ),
            (),
            ({"document_id": "D-DIS-1", "discharge_time": "2026-06-15 10:00:00"},),
            "data_gap",
            "source_empty",
        ),
        (
            "unknown_discharge_stage_empty_drug_order_stays_source_empty",
            (
                {
                    "document_id": "D-DIAG-1",
                    "diagnosis_type": "出院诊断",
                    "diagnosis_name": "急性阑尾炎",
                    "diagnosis_code": "K35.800",
                },
            ),
            (),
            (),
            "data_gap",
            "source_empty",
        ),
    ],
)
async def test_05_02_01_empty_drug_orders_in_material_review_respects_malignancy(
    case_id: str,
    diag_rows: tuple[dict[str, Any], ...],
    path_rows: tuple[dict[str, Any], ...],
    discharge_rows: tuple[dict[str, Any], ...],
    expected_status: str,
    expected_reason: str,
) -> None:
    rule = "LX0609-05-02-01"
    rows = {
        "inpat_drug_order": (),
        "discharge_record_diagnosis": diag_rows,
        "pathology_exam_report": path_rows,
        "discharge_record": discharge_rows,
        "inpat_registration.discharge_horizon": (
            ({"discharge_time": "2026-06-15 10:00:00"},) if discharge_rows else ()
        ),
    }
    session = _build_session((rule,), rows, executor_key="tumor_pathology")
    with material_review():
        execution = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=(rule,),
            decision_rule_ids=(rule,),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id="SYNTH_INST",
            patient_id="SYNTH_PAT",
            visit_id="SYNTH_VIS",
            source_schema=None,
            llm_client=_StubMalignancyClient(),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(rule),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert final["status"] == expected_status, case_id
    assert final["reason_code"] == expected_reason, case_id
    if expected_status == "not_applicable":
        assert execution.decisions[0].affirmative_applicability is True
        assert execution.decisions[0].fact_refs


@pytest.mark.parametrize(
    ("case_id", "text", "quote", "expected"),
    [
        (
            "short_pharmacy_leadin_before_icu_chief",
            "查房记录：患者多耐药菌感染。鉴于临床药学会诊意见,故请ICU张主任医师就抗生素使用权限会诊,经会诊后指出:使用目的为:治疗-药敏,指征:重症肺部感染。故同意使用美罗培南加强抗感染治疗。",
            "鉴于临床药学会诊意见,故请ICU张主任医师就抗生素使用权限会诊,经会诊后指出:使用目的为:治疗-药敏,指征:重症肺部感染。故同意使用美罗培南加强抗感染治疗。",
            True,
        ),
        (
            "short_pharmacy_leadin_after_preceding_pharmacist_note",
            "临床药师查房记录：提示关注肾功能。\n鉴于临床药学会诊意见，故请ICU李副主任医师会诊，经评估后同意启用美罗培南抗感染治疗。",
            "鉴于临床药学会诊意见，故请ICU李副主任医师会诊，经评估后同意启用美罗培南抗感染治疗。",
            True,
        ),
        (
            "reject_mixed_colon_pharmacist_opinion_paragraph",
            "临床药学会诊意见：建议使用美罗培南。ICU张主任医师会诊：同意使用美罗培南抗感染治疗。",
            "临床药学会诊意见：建议使用美罗培南。ICU张主任医师会诊：同意使用美罗培南抗感染治疗。",
            False,
        ),
        (
            "reject_pharmacist_recommendation_in_leadin",
            "临床药师建议加用美罗培南抗感染，故请ICU张主任医师会诊，查房记录如上。",
            "临床药师建议加用美罗培南抗感染，故请ICU张主任医师会诊，查房记录如上。",
            False,
        ),
        (
            "reject_empty_tail_after_expert_header",
            "鉴于临床药学会诊意见，故请ICU张主任医师会诊。",
            "鉴于临床药学会诊意见，故请ICU张主任医师会诊。",
            False,
        ),
        (
            "reject_switch_to_pharmacist_after_expert",
            "鉴于临床药学会诊意见，故请ICU张主任医师会诊：查看患者病情。临床药师建议：加用美罗培南。",
            "鉴于临床药学会诊意见，故请ICU张主任医师会诊：查看患者病情。临床药师建议：加用美罗培南。",
            False,
        ),
    ],
)
def test_05_01_06_short_leadin_before_authorized_expert_boundaries(
    case_id: str,
    text: str,
    quote: str,
    expected: bool,
) -> None:
    assert amf._special_approval_by_authorized_expert(text, quote) is expected, case_id
