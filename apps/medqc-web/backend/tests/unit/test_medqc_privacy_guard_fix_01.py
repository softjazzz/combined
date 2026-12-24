"""MEDQC-PRIVACY-GUARD-FIX-01 永久回归测试。

覆盖五项核心要求：
1. 现场最小脱敏反例复现：原始断言保持严格阻断（不关闭/不弱化护栏），包装层发送前可靠脱敏并复验通过。
2. 发送前身份脱敏增强：空格/等号/JSON 分隔标识、患方/家属签字、known_intro 扩展动词、known_demographic 行内格式；
   同时保留未标注裸残余与姓名子串的 fail-closed 拦截，且不误伤临床医师姓名。
3. 脱敏诊断信息：异常对象、safe_privacy_diagnostic_info 及日志仅包含安全枚举字段，严禁出现患者身份原值。
4. 规则族级隐私异常隔离（tumor_pathology / surgery_gate / surgery_document / extended_document / exam_lab / engine）：
   单次请求触发隐私拦截仅阻断受影响规则并返回受控技术异常 privacy_guard_blocked（非 executor_exception），
   不扩散导致同族或同批其他规则崩溃。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from app.services import case_material_snapshot
from app.services.luxian_0609.engine import (
    FamilyExecutionContext,
    FamilyExecutionFailure,
    FamilyExecutionSuccess,
    Luxian0609ExecutionEngine,
)
from app.services.luxian_0609.execution_contract import FamilyExecutionEnvelope
from app.services.luxian_0609.executor_registry import (
    ExecutorRegistration,
    Luxian0609ExecutorRegistry,
)
from app.services.luxian_0609.native_execution import build_luxian_0609_native_result
from app.services.luxian_0609.rule_contracts import load_luxian_0609_rule_contracts
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document.death_fallback_semantics import (
    verify_ordinary_alive_discharge_semantics,
)
from app.services.luxian_0609.llm_prompt_privacy import (
    PatientPrivacyViolation,
    assert_no_known_identity_in_model_request,
    redact_luxian_0609_patient_privacy,
    safe_privacy_diagnostic_info,
    wrap_luxian_0609_llm_client,
)
from app.services.material_review import material_review
from app.services.luxian_0609.malignancy_fact import SCHEMA_VERSION as MALIGNANCY_SCHEMA_VERSION
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.native_surgery_document_execution import (
    execute_luxian_0609_native_surgery_document_rules,
)
from app.services.luxian_0609.native_surgery_gate_execution import (
    execute_luxian_0609_native_surgery_gate_rules,
)
from app.services.luxian_0609.native_tumor_pathology_execution import (
    execute_luxian_0609_native_tumor_pathology_rules,
)
from app.services.luxian_0609.pathology_trigger_absence import (
    resolve_sample_without_pathology_trigger,
)
from app.services.luxian_0609.perioperative_trigger_absence import (
    resolve_perioperative_trigger_absence,
)
from app.services.llm_token_budget import BudgetVerdict


class _CaptureDelegate:
    """捕获实际出境请求并支持模拟上下文预算探测。"""

    def __init__(self, reply: str = "{}") -> None:
        self.prompts: list[str] = []
        self.probe_prompts: list[str] = []
        self.reply = reply

    def probe_context_budget(self, prompt: str, **kwargs: Any) -> BudgetVerdict:
        self.probe_prompts.append(prompt)
        return BudgetVerdict(
            status="ACCEPT",
            reason="ok",
            model="synthetic-test",
            provider="synthetic",
        )

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        return {
            "content": self.reply,
            "choices": [{"message": {"content": self.reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }


def _build_session(
    *,
    selected_rule_ids: tuple[str, ...],
    rows_by_source: dict[str, list[dict[str, Any]]],
    patient_id: str = "SYNTH-PAT-0001",
    visit_id: str = "SYNTH-VISIT-0001",
    created_at: str = "2026-12-20T12:00:00+08:00",
    full_universe: bool = False,
):
    snapshot_rule_ids = (
        tuple(item.rule_id for item in load_luxian_0609_rule_contracts())
        if full_universe
        else selected_rule_ids
    )

    def reader(**kw: Any) -> SnapshotSourceRows:
        source_key = kw["source_key"]
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows_by_source.get(source_key, ()),
            truncated=False,
            limit_rows=50,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=snapshot_rule_ids,
        institute_id="SYNTH-INST",
        patient_id=patient_id,
        visit_id=visit_id,
        source_schema=None,
        created_at=created_at,
        row_reader=reader,
    )


def _automatic_material_state(rows: dict[str, list[dict[str, Any]]], *, binding: str = "synth-auto") -> dict[str, Any]:
    required_tables = (
        "surgery_record",
        "anesthesia_record",
        "surgery_safecheck_record",
        "surgery_application",
        "surgery_risk_assessment",
        "inpat_nondrug_order",
        "discharge_record",
        "daily_course_record",
        "senior_course_record",
        "first_course_record",
        "pathology_exam_master",
        "pathology_exam_report",
    )
    return {
        "binding": binding,
        "automatic_material": {
            "sources": {
                table: {"status": "available"}
                for table in (*required_tables, *rows.keys())
            }
        },
        "tables": rows,
    }


# ---------------------------------------------------------------------------
# 1. 现场最小脱敏反例复现 + 请求前可靠脱敏 + 护栏不可弱化校验
# ---------------------------------------------------------------------------


def test_field_repro_raw_assertion_still_fail_closed_while_wrapper_redacts():
    """原始断言对裸残余必须继续抛 PatientPrivacyViolation；包装层发送前可靠脱敏并复验通过。"""
    raw_prompt = "本次就诊标识 SYNTH-VISIT-0001。"
    identities = ["SYNTH-VISIT-0001"]

    # 护栏核心校验绝不弱化：未经脱敏的原始文本仍严格拦截。
    with pytest.raises(PatientPrivacyViolation) as exc_info:
        assert_no_known_identity_in_model_request(raw_prompt, identities)
    diag = safe_privacy_diagnostic_info(exc_info.value)
    assert diag["error_kind"] == "PatientPrivacyViolation"
    assert diag["identity_kind"] == "ascii_identifier"
    assert "SYNTH-VISIT-0001" not in str(exc_info.value)
    assert "SYNTH-VISIT-0001" not in str(diag)

    # 包装层在发送前可靠脱敏并重新校验，安全出境且不含原值。
    delegate = _CaptureDelegate(reply='{"ok": true}')
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=identities)
    asyncio.run(wrapped.generate(raw_prompt))
    assert len(delegate.prompts) == 1
    assert "SYNTH-VISIT-0001" not in delegate.prompts[0]
    assert "[就诊标识已脱敏]" in delegate.prompts[0]


@pytest.mark.parametrize(
    ("raw_text", "identities", "expected_placeholder"),
    [
        ("本次就诊标识 SYNTH-VISIT-0001。", ["SYNTH-VISIT-0001"], "[就诊标识已脱敏]"),
        ("住院号 ZY20260001，入院诊断：高血压。", ["ZY20260001"], "[就诊标识已脱敏]"),
        ("病案号=MR20268899，病程平稳。", ["MR20268899"], "[就诊标识已脱敏]"),
        ('{"visit_id": "SYNTH-VISIT-0001", "note": "常规复查"}', ["SYNTH-VISIT-0001"], "[就诊标识已脱敏]"),
        ("患方签字：牟甲乙；记录医师：陈医生。", ["牟甲乙"], "[患者姓名已脱敏]"),
        ("家属签名：王小丙；主治医师：林医生。", ["王小丙"], "[联系人姓名已脱敏]"),
        ("患者牟甲乙于2026年12月入院，现病情平稳。", ["牟甲乙"], "[患者姓名已脱敏]"),
        ("患者牟甲乙诉腹痛3天，无发热。", ["牟甲乙"], "[患者姓名已脱敏]"),
        ("患者牟甲乙（男）入院后完善检查。", ["牟甲乙"], "[患者姓名已脱敏]"),
        ("牟甲乙（男，65岁）因咳嗽入院。", ["牟甲乙"], "[患者姓名已脱敏]"),
        ("牟甲乙 男 65岁，既往体健。", ["牟甲乙"], "[患者姓名已脱敏]"),
    ],
)
def test_pre_request_redaction_handles_reliable_identity_patterns_and_passes_recheck(
    raw_text: str,
    identities: list[str],
    expected_placeholder: str,
):
    redacted = redact_luxian_0609_patient_privacy(raw_text, identity_values=identities)
    assert expected_placeholder in redacted
    for ident in identities:
        assert ident not in redacted
    # 临床医师姓名不得被误伤
    if "陈医生" in raw_text:
        assert "陈医生" in redacted
    if "林医生" in raw_text:
        assert "林医生" in redacted
    # 重新校验必须通过
    assert_no_known_identity_in_model_request(redacted, identities)
    # 二次脱敏幂等
    assert redact_luxian_0609_patient_privacy(redacted, identity_values=identities) == redacted


@pytest.mark.parametrize(
    ("raw_text", "identities"),
    [
        ("拟为牟甲乙实施治疗，请知悉。", ["牟甲乙"]),
        ("患者牟甲乙丰，拟行检查。", ["牟甲乙"]),
        ("档案备注【SYNTH-VISIT-0001】无标签残留。", ["SYNTH-VISIT-0001"]),
    ],
)
def test_unreliable_identity_residue_remains_blocked_never_reaches_delegate(
    raw_text: str,
    identities: list[str],
    caplog: pytest.LogCaptureFixture,
):
    """无法可靠识别的身份残余严禁外发；必须阻断并仅记录脱敏诊断信息（不含原值）。"""
    delegate = _CaptureDelegate()
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=identities)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PatientPrivacyViolation) as exc_info:
            asyncio.run(wrapped.generate(raw_text))

    # 绝对不得请求外部模型
    assert delegate.prompts == []
    assert delegate.probe_prompts == []

    # 异常与日志中仅含安全结构化诊断，不含任何患者身份原值
    diag = safe_privacy_diagnostic_info(exc_info.value)
    assert diag["error_kind"] == "PatientPrivacyViolation"
    assert diag["identity_kind"] in {"cjk_name", "ascii_identifier", "other_identifier"}
    assert diag["match_layer"] in {"raw", "decoded", "normalized"}
    assert diag["request_field"] in {"prompt", "request"}
    for ident in identities:
        assert ident not in str(exc_info.value)
        assert ident not in str(diag)
        assert ident not in caplog.text


# ---------------------------------------------------------------------------
# 2. 规则族级隐私异常隔离：单次拦截仅影响依赖规则，保留其余规则正常结果
# ---------------------------------------------------------------------------


def test_pathology_absence_and_tumor_family_isolate_privacy_block():
    """tumor_pathology 族：病理缺席预检遇不可脱敏残余时，仅 06-02-01/02/03 判 privacy_guard_blocked，
    同族 05-02-01（不依赖病理缺席预检）正常完成，且绝不扩散为 executor_exception。"""
    unredactable_name = "牟甲乙"
    selected = (
        "LX0609-06-02-01",
        "LX0609-06-02-02",
        "LX0609-06-02-03",
        "LX0609-05-02-01",
    )
    rows = {
        "inpat_registration": [
            {
                "patient_id": "SYNTH-PAT-01",
                "visit_id": "SYNTH-VIS-01",
                "name": unredactable_name,
                "admission_datetime": "2026-12-10 08:00:00",
                "discharge_datetime": "2026-12-15 10:00:00",
            }
        ],
        "discharge_record": [
            {
                "document_id": "DIS-01",
                "record_time": "2026-12-15 09:30:00",
                # 包含“病理”线索使病理缺席预检必走 LLM，并含未标注裸姓名残余故意触发隐私拦截
                "treatment_course": f"档案记述【{unredactable_name}】入院后予内科保守治疗，讨论拟送病理评估后取消。",
                "record_content": f"档案记述【{unredactable_name}】入院后予内科保守治疗，讨论拟送病理评估后取消。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-PATH-01",
                "order_name": "常规病理会诊申请待确认",
                "order_type": "检查",
                "order_status": "已取消",
                "prescribed_datetime": "2026-12-11 09:00:00",
            }
        ],
        "diagnosis": [
            {
                "diagnosis_id": "D-01",
                "diagnosis_type": "出院诊断",
                "diagnosis_name": "社区获得性肺炎",
                "diagnosis_code": "J18.900",
            }
        ],
        "admission_record_diagnosis": [
            {
                "diagnosis_id": "AD-01",
                "diagnosis_name": "社区获得性肺炎",
                "diagnosis_code": "J18.900",
            }
        ],
        "discharge_record_diagnosis": [
            {
                "diagnosis_id": "DD-01",
                "diagnosis_name": "社区获得性肺炎",
                "diagnosis_code": "J18.900",
            }
        ],
    }
    session = _build_session(selected_rule_ids=selected, rows_by_source=rows)
    delegate = _CaptureDelegate(
        reply=json.dumps(
            {
                "schema_version": MALIGNANCY_SCHEMA_VERSION,
                "results": [{"ref": "D01", "state": "explicit_nonmalignant"}],
            }
        )
    )
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=[unredactable_name])

    with material_review(), case_material_snapshot.activate(_automatic_material_state(rows, binding="path-01")):
        absence = asyncio.run(
            resolve_sample_without_pathology_trigger(
                snapshot=session.snapshot,
                materials=session.materials,
                llm_client=wrapped,
            )
        )
        assert absence.confirmed_absent is False
        assert absence.privacy_blocked is True
        assert delegate.prompts == []

        result = asyncio.run(
            execute_luxian_0609_native_tumor_pathology_rules(
                rule_ids=selected,
                decision_rule_ids=selected,
                wrapper_rules=[],
                evidence_payload=None,
                institute_id="SYNTH-INST",
                patient_id="SYNTH-PAT-01",
                visit_id="SYNTH-VIS-01",
                source_schema=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                llm_client=wrapped,
            )
        )

    by_rule = {item.rule_id: item for item in result.decisions}
    assert set(by_rule) == set(selected)
    # 依赖病理缺席核验的三条规则受控降级为 privacy_guard_blocked（非 executor_exception）
    for rid in ("LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03"):
        assert by_rule[rid].evidence_state.value == "technical_error"
        assert by_rule[rid].reason_code == "privacy_guard_blocked"
    # 同族非病理缺席规则（05-02-01）未受影响，保持正常判定（可正常发送不含身份残余的诊断文本）
    assert by_rule["LX0609-05-02-01"].applicability.value == "not_applicable"
    assert by_rule["LX0609-05-02-01"].reason_code != "executor_exception"
    assert all(unredactable_name not in prompt for prompt in delegate.prompts)


def test_surgery_gate_and_surgery_document_isolate_periop_privacy_block():
    """surgery_gate / surgery_document：围术期缺席预检隐私拦截仅影响 04-02-01 / 04-01-01 / 04-04-03，
    同族其他规则（如 11-01-01 / 11-02-01）继续正常执行并保留结果。"""
    unredactable_name = "牟甲乙"
    rows = {
        "inpat_registration": [
            {
                "patient_id": "SYNTH-PAT-02",
                "visit_id": "SYNTH-VIS-02",
                "name": unredactable_name,
                "admission_datetime": "2026-12-10 08:00:00",
                "discharge_datetime": "2026-12-15 10:00:00",
            }
        ],
        "discharge_record": [
            {
                "document_id": "DIS-02",
                "record_time": "2026-12-15 09:30:00",
                "treatment_course": f"档案记述【{unredactable_name}】住院期间保守治疗，未行手术。",
                "record_content": f"档案记述【{unredactable_name}】住院期间保守治疗，未行手术。",
            }
        ],
    }

    # 1) surgery_gate: 04-02-01 受影响，11-01-01 不受影响
    gate_rules = ("LX0609-04-02-01", "LX0609-11-01-01")
    gate_session = _build_session(selected_rule_ids=gate_rules, rows_by_source=rows)
    delegate_gate = _CaptureDelegate()
    wrapped_gate = wrap_luxian_0609_llm_client(delegate_gate, identity_values=[unredactable_name])

    with material_review(), case_material_snapshot.activate(_automatic_material_state(rows, binding="gate-02")):
        absence = asyncio.run(
            resolve_perioperative_trigger_absence(
                snapshot=gate_session.snapshot,
                materials=gate_session.materials,
                llm_client=wrapped_gate,
            )
        )
        assert absence.non_surgical_visit is False
        assert absence.privacy_blocked is True

        gate_result = asyncio.run(
            execute_luxian_0609_native_surgery_gate_rules(
                rule_ids=gate_rules,
                decision_rule_ids=gate_rules,
                wrapper_rules=[],
                evidence_payload=None,
                institute_id="SYNTH-INST",
                patient_id="SYNTH-PAT-02",
                visit_id="SYNTH-VIS-02",
                source_schema=None,
                evidence_snapshot=gate_session.snapshot,
                evidence_materials=gate_session.materials,
                llm_client=wrapped_gate,
            )
        )

    gate_by_rule = {item.rule_id: item for item in gate_result.decisions}
    assert gate_by_rule["LX0609-04-02-01"].evidence_state.value == "technical_error"
    assert gate_by_rule["LX0609-04-02-01"].reason_code == "privacy_guard_blocked"
    assert gate_by_rule["LX0609-11-01-01"].applicability.value == "not_applicable"
    assert delegate_gate.prompts == []

    # 2) surgery_document: 04-01-01 / 04-04-03 受影响，11-02-01 不受影响
    doc_rules = ("LX0609-04-01-01", "LX0609-04-04-03", "LX0609-11-02-01")
    doc_session = _build_session(selected_rule_ids=doc_rules, rows_by_source=rows)
    delegate_doc = _CaptureDelegate()
    wrapped_doc = wrap_luxian_0609_llm_client(delegate_doc, identity_values=[unredactable_name])

    with material_review(), case_material_snapshot.activate(_automatic_material_state(rows, binding="doc-02")):
        doc_result = asyncio.run(
            execute_luxian_0609_native_surgery_document_rules(
                rule_ids=doc_rules,
                decision_rule_ids=doc_rules,
                wrapper_rules=[],
                evidence_payload=None,
                evidence_snapshot=doc_session.snapshot,
                evidence_materials=doc_session.materials,
                llm_client=wrapped_doc,
            )
        )

    doc_by_rule = {item.rule_id: item for item in doc_result.decisions}
    assert doc_by_rule["LX0609-04-01-01"].evidence_state.value == "technical_error"
    assert doc_by_rule["LX0609-04-01-01"].reason_code == "privacy_guard_blocked"
    assert doc_by_rule["LX0609-04-04-03"].evidence_state.value == "technical_error"
    assert doc_by_rule["LX0609-04-04-03"].reason_code == "privacy_guard_blocked"
    assert doc_by_rule["LX0609-11-02-01"].evidence_state.value != "technical_error"
    assert delegate_doc.prompts == []


def test_extended_document_isolates_periop_and_death_privacy_blocks():
    """extended_document 族：04-05-03 围术期预检及死亡转归语义核验遇隐私拦截时，
    仅对应规则返回 privacy_guard_blocked，不取消/拖垮同族其余并发规则。"""
    unredactable_name = "牟甲乙"
    selected = (
        "LX0609-04-05-03",
        "LX0609-04-02-06",
        "LX0609-08-01-01",
    )
    rows = {
        "inpat_registration": [
            {
                "patient_id": "SYNTH-PAT-03",
                "visit_id": "SYNTH-VIS-03",
                "name": unredactable_name,
                "admission_datetime": "2026-12-10 08:00:00",
                "discharge_datetime": "2026-12-15 10:00:00",
            }
        ],
        "admission_record": [
            {
                "document_id": "ADM-03",
                "admission_datetime": "2026-12-10 08:00:00",
                "record_time": "2026-12-10 10:00:00",
                "record_content": "入院记录正常，无身份残余。",
            }
        ],
        "discharge_record": [
            {
                "document_id": "DIS-03",
                "admission_datetime": "2026-12-10 08:00:00",
                "discharge_datetime": "2026-12-15 10:00:00",
                "record_time": "2026-12-15 09:30:00",
                # 无结构化 condition_transform 且正文无“好转/治愈”确定性字样，触发 death_fallback_semantics；且含不可脱敏裸残余
                "treatment_course": f"档案记述【{unredactable_name}】住院期间予对症处理，今日办理出院，嘱定期复查。",
                "record_content": f"档案记述【{unredactable_name}】住院期间予对症处理，今日办理出院，嘱定期复查。",
            }
        ],
    }
    session = _build_session(selected_rule_ids=selected, rows_by_source=rows)
    delegate = _CaptureDelegate(
        reply=json.dumps(
            {
                "schema_version": MALIGNANCY_SCHEMA_VERSION,
                "results": [{"ref": "D01", "state": "explicit_nonmalignant"}],
            }
        )
    )
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=[unredactable_name])

    # 独立验证 death_fallback_semantics 返回受控 privacy_guard_blocked 而非抛异常
    death_outcome = asyncio.run(
        verify_ordinary_alive_discharge_semantics(
            discharge_row=rows["discharge_record"][0],
            llm_client=wrapped,
        )
    )
    assert death_outcome.verified is False
    assert death_outcome.status == "privacy_guard_blocked"
    assert delegate.prompts == []

    # 同族并发执行：04-05-03 与 04-02-06 各自受控返回 privacy_guard_blocked，08-01-01 正常产出
    with material_review(), case_material_snapshot.activate(_automatic_material_state(rows, binding="ext-03")):
        ext_result = asyncio.run(
            execute_luxian_0609_native_extended_document_rules(
                rule_ids=selected,
                decision_rule_ids=selected,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                llm_client=wrapped,
            )
        )

    ext_by_rule = {item.rule_id: item for item in ext_result.decisions}
    assert set(ext_by_rule) == set(selected)
    assert ext_by_rule["LX0609-04-05-03"].evidence_state.value == "technical_error"
    assert ext_by_rule["LX0609-04-05-03"].reason_code == "privacy_guard_blocked"
    assert ext_by_rule["LX0609-04-02-06"].evidence_state.value == "technical_error"
    assert ext_by_rule["LX0609-04-02-06"].reason_code == "privacy_guard_blocked"
    assert ext_by_rule["LX0609-08-01-01"].qc_direction.value == "satisfied"
    assert delegate.prompts == []


def test_extended_document_concurrent_rule_exception_isolated(monkeypatch):
    """extended_document 并发任务中单条规则抛出 PatientPrivacyViolation 时，不取消其余并发规则。"""
    import app.services.luxian_0609.native_extended_document_execution as ext_mod

    selected = ("LX0609-08-01-01", "LX0609-08-01-02")
    rows = {
        "inpat_registration": [
            {
                "patient_id": "SYNTH-PAT-04",
                "visit_id": "SYNTH-VIS-04",
                "admission_datetime": "2026-12-10 08:00:00",
                "discharge_datetime": "2026-12-15 10:00:00",
            }
        ],
        "discharge_record": [
            {
                "document_id": "DIS-04",
                "record_time": "2026-12-15 09:30:00",
                "discharge_condition": "好转",
                "record_content": "入院后治疗好转出院，嘱定期复查。",
            }
        ],
    }
    session = _build_session(selected_rule_ids=selected, rows_by_source=rows)

    real_exec = ext_mod.execute_discharge_family

    async def _flaky_discharge_family(*, rule_ids, **kwargs):
        if "LX0609-08-01-02" in rule_ids:
            raise PatientPrivacyViolation(
                "Patient identity remains in model request",
                identity_kind="cjk_name",
                match_layer="raw",
                request_field="prompt",
            )
        return await real_exec(rule_ids=rule_ids, **kwargs)

    monkeypatch.setattr(ext_mod, "execute_discharge_family", _flaky_discharge_family)

    ext_result = asyncio.run(
        execute_luxian_0609_native_extended_document_rules(
            rule_ids=selected,
            decision_rule_ids=selected,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=None,
        )
    )

    ext_by_rule = {item.rule_id: item for item in ext_result.decisions}
    assert ext_by_rule["LX0609-08-01-02"].evidence_state.value == "technical_error"
    assert ext_by_rule["LX0609-08-01-02"].reason_code == "privacy_guard_blocked"
    assert ext_by_rule["LX0609-08-01-01"].qc_direction.value == "satisfied"


def test_exam_lab_routine_lab_maps_privacy_block_to_privacy_guard_blocked(monkeypatch):
    """exam_lab 常规化验 06-03-05 遇隐私拦截时返回 privacy_guard_blocked 而非 executor_exception。"""
    import app.services.luxian_0609.native_exam_lab_execution as exam_mod

    selected = ("LX0609-06-03-05",)
    rows = {
        "inpat_registration": [
            {
                "patient_id": "SYNTH-PAT-05",
                "visit_id": "SYNTH-VIS-05",
                "admission_datetime": "2026-12-10 08:00:00+08:00",
                "discharge_datetime": "2026-12-15 10:00:00+08:00",
                "discharge_date": "2026-12-15",
            }
        ],
        "inpat_registration.discharge_horizon": [
            {
                "admission_datetime": "2026-12-10 08:00:00+08:00",
                "discharge_datetime": "2026-12-15 10:00:00+08:00",
                "discharge_date": "2026-12-15",
            }
        ],
        "admission_record": [
            {
                "document_id": "ADM-05",
                "record_time": "2026-12-10 10:00:00+08:00",
                "auxiliary_examination": "入院前门诊查血常规提示白细胞略高，详见外院化验单。",
                "record_content": "辅助检查：入院前门诊查血常规提示白细胞略高，详见外院化验单。",
            }
        ],
    }
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=selected,
        institute_id="SYNTH-INST",
        patient_id="SYNTH-PAT-05",
        visit_id="SYNTH-VIS-05",
        source_schema=None,
        created_at="2026-12-20T12:00:00+08:00",
        evaluation_horizon_policy="authoritative_discharge",
        row_reader=lambda **kw: SnapshotSourceRows.create(
            source_key=kw["source_key"],
            rows=rows.get(kw["source_key"], ()),
            truncated=False,
            limit_rows=50,
        ),
    )

    async def _raise_privacy(*args, **kwargs):
        raise PatientPrivacyViolation(
            "Patient identity remains in model request",
            identity_kind="identifier",
            match_layer="raw",
            request_field="prompt",
        )

    monkeypatch.setattr(exam_mod, "_call_fallback_structured_json", _raise_privacy)

    result = asyncio.run(
        execute_luxian_0609_native_exam_lab_rules(
            rule_ids=selected,
            decision_rule_ids=selected,
            wrapper_rules=[],
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=_CaptureDelegate(),
        )
    )

    by_rule = {item.rule_id: item for item in result.decisions}
    assert by_rule["LX0609-06-03-05"].evidence_state.value == "technical_error"
    assert by_rule["LX0609-06-03-05"].reason_code == "privacy_guard_blocked"


def test_engine_defense_in_depth_classifies_uncaught_privacy_violation():
    """engine.py 兜底：若任意未隔离执行器抛出 PatientPrivacyViolation，收敛为 privacy_guard_blocked
    （非 executor_exception）且不影响并发的其余规则族。"""
    selected = ("LX0609-01-01-01", "LX0609-08-01-01")
    session = _build_session(selected_rule_ids=selected, rows_by_source={})
    contracts = tuple(
        item for item in load_luxian_0609_rule_contracts() if item.rule_id in set(selected)
    )

    class _BoomExecutor:
        async def evaluate(self, context: FamilyExecutionContext) -> Any:
            raise PatientPrivacyViolation(
                "Patient identity remains in model request",
                identity_kind="identifier",
                match_layer="raw",
                request_field="prompt",
            )

    class _HealthyExecutor:
        async def evaluate(self, context: FamilyExecutionContext) -> Any:
            return FamilyExecutionEnvelope(
                planned_rule_ids=context.selected_rule_ids,
                results=(
                    build_luxian_0609_native_result(
                        rule_id="LX0609-08-01-01",
                        final_state="compliant",
                        finding_kind="compliant",
                        reason_code="requirement_satisfied",
                    ),
                ),
            )

    registry = Luxian0609ExecutorRegistry()
    registry.register(
        ExecutorRegistration(
            executor_key="basic_timeliness",
            executor=_BoomExecutor(),
        )
    )
    registry.register(
        ExecutorRegistration(
            executor_key="extended_document",
            executor=_HealthyExecutor(),
        )
    )

    engine = Luxian0609ExecutionEngine(registry=registry)
    report = asyncio.run(
        engine.execute(
            executor_batches=(
                ("basic_timeliness", ("LX0609-01-01-01",)),
                ("extended_document", ("LX0609-08-01-01",)),
            ),
            snapshot=session.snapshot,
            contracts=contracts,
            default_deadline_seconds=10.0,
            max_concurrency=2,
        )
    )
    outcomes_by_key = {item.executor_key: item for item in report.outcomes}
    boom_outcome = outcomes_by_key["basic_timeliness"]
    healthy_outcome = outcomes_by_key["extended_document"]
    assert isinstance(boom_outcome, FamilyExecutionFailure)
    assert boom_outcome.reason_code == "privacy_guard_blocked"
    assert boom_outcome.envelope.results[0]["rule_id"] == "LX0609-01-01-01"
    assert boom_outcome.envelope.results[0]["metadata"]["reason_code"] == "privacy_guard_blocked"
    assert isinstance(healthy_outcome, FamilyExecutionSuccess)
    assert healthy_outcome.envelope.results[0]["rule_id"] == "LX0609-08-01-01"
    assert healthy_outcome.envelope.results[0]["status"] == "compliant"
