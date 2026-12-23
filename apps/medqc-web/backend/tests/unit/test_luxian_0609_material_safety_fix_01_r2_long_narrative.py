"""MEDQC-MATERIAL-SAFETY-FIX-01-R2 永久回归：LX0609-08-01-04 长正文完整性与截断边界。

覆盖 A 组（长度边界 A01–A10）、B 组（冲突位置 B01–B10）、C 组（模型与证据异常 C01–C10），
全部通过正式规则执行入口（execute -> bind/reduce -> finalize）验证，仅使用合成脱敏材料与脚本化替身。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import case_material_snapshot
from app.services.automatic_material_scope import describe_source
from app.services.llm_token_budget import BudgetError, BudgetVerdict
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
from app.services.luxian_0609.llm_prompt_privacy import (
    redact_luxian_0609_patient_privacy,
)
from app.services.material_review import material_review

from tests.unit.test_luxian_0609_material_safety_fix_01 import (
    CONFLICT_SCHEMA,
    CREATED_AT,
    _TumorScriptedLLM,
    _run_08_01_04_formal,
)


SAFE_BUDGET = tumor._NARRATIVE_MALIGNANCY_CONFLICT_SAFE_BUDGET_CHARS


class _AwareLongNarrativeLLM(_TumorScriptedLLM):
    """记录实收 prompt，并按实际收到的 prompt 内容判定冲突或无冲突（绝不偷看未发正文）。"""

    def __init__(
        self,
        *,
        malignancy_states: Mapping[str, str] | None = None,
        conflict_markers: Sequence[str] = (),
        no_conflict_quote: str = "",
        probe_verdict: BudgetVerdict | None = None,
        raise_on_conflict: Exception | None = None,
        conflict_response: Any = None,
    ):
        super().__init__(
            malignancy_states=malignancy_states,
            conflict_response=conflict_response,
            raise_on_conflict=raise_on_conflict,
        )
        self.conflict_markers = tuple(conflict_markers)
        self.no_conflict_quote = no_conflict_quote
        self.probe_verdict = probe_verdict
        self.conflict_prompts: list[str] = []

    def probe_context_budget(self, prompt: str, **kwargs: Any) -> BudgetVerdict | None:
        if CONFLICT_SCHEMA in prompt:
            return self.probe_verdict
        return None

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        if CONFLICT_SCHEMA in prompt:
            self.conflict_prompts.append(prompt)
            if self.conflict_response is None and self.raise_on_conflict is None:
                matched = next((m for m in self.conflict_markers if m in prompt), None)
                if matched is not None:
                    self.calls.append(prompt)
                    return {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "schema_version": CONFLICT_SCHEMA,
                                            "state": "conflict_malignant_or_suspicious",
                                            "evidence_quote": matched,
                                        },
                                        ensure_ascii=False,
                                    )
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230},
                        "_api_time": 0.01,
                    }
                self.calls.append(prompt)
                return {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "schema_version": CONFLICT_SCHEMA,
                                        "state": "no_conflict",
                                        "evidence_quote": self.no_conflict_quote,
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230},
                    "_api_time": 0.01,
                }
        return await super().generate(prompt, **kwargs)


def _exact_benign_narrative(target_len: int, *, tail_marker: str = "出院复查正常无恶性线索。") -> str:
    head = "急性胆囊炎伴胆囊结石行保守抗感染治疗好转出院。"
    assert target_len >= len(head) + len(tail_marker)
    pad_len = target_len - len(head) - len(tail_marker)
    unit = "一般情况稳定。"
    pad = (unit * (pad_len // len(unit) + 2))[:pad_len]
    text = head + pad + tail_marker
    assert len(text) == target_len
    return text


def _prompt_overhead(diag_name: str) -> int:
    return len(tumor._build_narrative_malignancy_conflict_prompt([diag_name], ""))


# ===========================================================================
# A组：长度边界（A01–A10）
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,target_len",
    [
        ("A01", 80),
        ("A02", 4499),
        ("A03", 4500),
        ("A04", 4501),
        ("A05", 6200),
        ("A06", 11500),
    ],
)
async def test_r2_group_a_01_to_06_within_budget_lengths_sent_completely(
    case_id: str, target_len: int
) -> None:
    tail = f"终末复核标记{case_id}好转出院。"
    narrative = _exact_benign_narrative(target_len, tail_marker=tail)
    redacted = redact_luxian_0609_patient_privacy(narrative)
    assert len(redacted) == target_len

    client = _AwareLongNarrativeLLM(
        malignancy_states={"急性胆囊炎伴胆囊结石": "explicit_nonmalignant"},
        no_conflict_quote=tail,
    )
    final, _, execution = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": f"DG-{case_id}", "diagnosis_name": "急性胆囊炎伴胆囊结石"},),
        discharge_rows=({"document_id": f"DIS-{case_id}", "treatment_course": narrative},),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 1
    assert redacted in client.conflict_prompts[0]
    assert tail in client.conflict_prompts[0]
    assert (final["status"], final["reason_code"]) == ("not_applicable", "trigger_absent_complete")
    assert execution.decisions[0].affirmative_applicability is True


@pytest.mark.asyncio
async def test_r2_group_a_07_over_safe_budget_fails_closed_source_truncated() -> None:
    diag = "急性胆囊炎伴胆囊结石"
    narrative = _exact_benign_narrative(SAFE_BUDGET + 2000)
    client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        no_conflict_quote="急性胆囊炎伴胆囊结石行保守抗感染治疗好转出院",
    )
    final, _, execution = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-A07", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-A07", "treatment_course": narrative},),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 0
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_truncated")
    assert execution.decisions[0].affirmative_applicability is False


@pytest.mark.asyncio
async def test_r2_group_a_08_and_a_09_exact_safe_budget_boundary_and_plus_one() -> None:
    diag = "急性胆囊炎伴胆囊结石"
    overhead = _prompt_overhead(diag)
    exact_narrative_len = SAFE_BUDGET - overhead

    # A08: 恰好位于安全预算边界（len(prompt) == SAFE_BUDGET）
    tail_ok = "预算边界完整送模无冲突。"
    narrative_exact = _exact_benign_narrative(exact_narrative_len, tail_marker=tail_ok)
    prompt_exact = tumor._build_narrative_malignancy_conflict_prompt([diag], narrative_exact)
    assert len(prompt_exact) == SAFE_BUDGET

    client_ok = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        no_conflict_quote=tail_ok,
    )
    final_ok, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-A08", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-A08", "treatment_course": narrative_exact},),
        llm_client=client_ok,
    )
    assert len(client_ok.conflict_prompts) == 1
    assert narrative_exact in client_ok.conflict_prompts[0]
    assert (final_ok["status"], final_ok["reason_code"]) == ("not_applicable", "trigger_absent_complete")

    # A09: 超过安全预算一个最小单位（len(prompt) == SAFE_BUDGET + 1）
    narrative_over1 = _exact_benign_narrative(exact_narrative_len + 1, tail_marker=tail_ok)
    prompt_over1 = tumor._build_narrative_malignancy_conflict_prompt([diag], narrative_over1)
    assert len(prompt_over1) == SAFE_BUDGET + 1

    client_over = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        no_conflict_quote=tail_ok,
    )
    final_over, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-A09", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-A09", "treatment_course": narrative_over1},),
        llm_client=client_over,
    )
    assert len(client_over.conflict_prompts) == 0
    assert (final_over["status"], final_over["reason_code"]) == ("data_gap", "source_truncated")


@pytest.mark.asyncio
async def test_r2_group_a_10_mixed_cjk_punctuation_newlines_special_chars() -> None:
    diag = "慢性胆囊炎"
    mixed_unit = "查体：BP 120/78mmHg，T 36.6℃；WBC 5.8×10^9/L（正常）\n\t—复查未见异常！[备注：#1]\r\n"
    tail = "末段混合标点核对：无肿瘤线索（100%好转）。"
    narrative = (mixed_unit * 120) + tail
    assert len(narrative) > 5000
    redacted = redact_luxian_0609_patient_privacy(narrative)

    client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        no_conflict_quote=tail,
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-A10", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-A10", "treatment_course": narrative},),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 1
    assert redacted in client.conflict_prompts[0]
    assert (final["status"], final["reason_code"]) == ("not_applicable", "trigger_absent_complete")


# ===========================================================================
# B组：冲突位置（B01–B10）
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,position",
    [
        ("B01", "start"),
        ("B02", "middle"),
        ("B03", "cross_4500"),
        ("B04", "after_4500"),
        ("B05", "final_paragraph"),
    ],
)
async def test_r2_group_b_01_to_05_conflict_at_any_position_seen_and_blocked(
    case_id: str, position: str
) -> None:
    diag = "急性胆囊炎伴胆囊结石"
    conflict = "另发现肺部占位待查，建议进一步病理检查明确性质。"
    unit = "一般情况稳定。"

    if position == "start":
        narrative = conflict + (unit * 800)
    elif position == "middle":
        narrative = (unit * 450) + conflict + (unit * 450)
    elif position == "cross_4500":
        prefix = (unit * 700)[:4490]
        narrative = prefix + conflict + (unit * 300)
        assert len(prefix) < 4500 < len(prefix) + len(conflict)
    elif position == "after_4500":
        prefix = (unit * 750)[:5200]
        narrative = prefix + conflict + (unit * 100)
    else:
        prefix = (unit * 1300)[:9100]
        narrative = prefix + "\n出院小结末段：" + conflict

    client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        conflict_markers=(conflict,),
    )
    final, _, execution = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": f"DG-{case_id}", "diagnosis_name": diag},),
        discharge_rows=({"document_id": f"DIS-{case_id}", "treatment_course": narrative},),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 1
    assert conflict in client.conflict_prompts[0]
    assert (final["status"], final["reason_code"]) == ("data_gap", "association_failed")
    assert execution.decisions[0].affirmative_applicability is False


@pytest.mark.asyncio
async def test_r2_group_b_06_conflict_in_last_valid_discharge_document() -> None:
    diag = "社区获得性肺炎"
    conflict = "复查胸部增强CT提示右肺门肿物伴纵隔淋巴结肿大，拟转肿瘤科行纤支镜活检。"
    row1 = {
        "document_id": "DIS-1",
        "treatment_course": "抗感染治疗过程顺利。" + ("一般情况稳定。" * 750),
    }
    row2 = {
        "document_id": "DIS-2",
        "treatment_course": "补充出院记录：" + conflict,
    }
    client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        conflict_markers=(conflict,),
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-B06", "diagnosis_name": diag},),
        discharge_rows=(row1, row2),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 1
    assert conflict in client.conflict_prompts[0]
    assert (final["status"], final["reason_code"]) == ("data_gap", "association_failed")


@pytest.mark.asyncio
async def test_r2_group_b_07_multi_column_concatenation_exceeds_safe_budget() -> None:
    diag = "慢性支气管炎"
    col_part = "一般情况稳定，继续规律吸入支气管扩张剂。" * 350  # ~7000 chars each
    assert len(col_part) < SAFE_BUDGET
    client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        no_conflict_quote="一般情况稳定",
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-B07", "diagnosis_name": diag},),
        discharge_rows=(
            {
                "document_id": "DIS-B07",
                "treatment_course": col_part,
                "discharge_order": col_part,
                "record_content": col_part + "末尾发现肝占位待排。",
            },
        ),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 0
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_truncated")


@pytest.mark.asyncio
async def test_r2_group_b_08_later_column_has_conflict_after_long_clean_earlier_column() -> None:
    diag = "慢性胃炎"
    conflict = "胃窦溃疡活检病理待回报，暂未排除胃部恶性病变，嘱两周后复诊取病理。"
    client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        conflict_markers=(conflict,),
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-B08", "diagnosis_name": diag},),
        discharge_rows=(
            {
                "document_id": "DIS-B08",
                "treatment_course": "护胃抑酸对症支持治疗。" + ("症状逐步缓解。" * 750),
                "record_content": conflict,
            },
        ),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 1
    assert conflict in client.conflict_prompts[0]
    assert (final["status"], final["reason_code"]) == ("data_gap", "association_failed")


@pytest.mark.asyncio
async def test_r2_group_b_09_codex_original_long_narrative_counterexample() -> None:
    diag = "急性胆囊炎伴胆囊结石"
    tail = "另发现肺部占位待查，建议进一步病理检查。"
    narrative = (
        "急性胆囊炎伴胆囊结石行保守抗感染治疗好转出院。"
        + ("一般情况稳定。" * 1000)
        + tail
    )
    client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        conflict_markers=("肺部占位待查",),
    )
    final, _, execution = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-BEN", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-BEN", "treatment_course": narrative},),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 1
    assert "肺部占位待查" in client.conflict_prompts[0]
    assert tail in client.conflict_prompts[0]
    assert (final["status"], final["reason_code"]) == ("data_gap", "association_failed")
    assert execution.decisions[0].affirmative_applicability is False


@pytest.mark.asyncio
async def test_r2_group_b_10_long_narrative_complete_and_truly_no_conflict_is_not_applicable() -> None:
    diag = "急性胆囊炎伴胆囊结石"
    tail = "复查腹部超声未见占位及异常肿块，病情痊愈出院。"
    narrative = _exact_benign_narrative(7600, tail_marker=tail)
    client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        no_conflict_quote=tail,
    )
    final, _, execution = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-B10", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-B10", "treatment_course": narrative},),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 1
    assert narrative in client.conflict_prompts[0]
    assert (final["status"], final["reason_code"]) == ("not_applicable", "trigger_absent_complete")
    assert execution.decisions[0].affirmative_applicability is True


# ===========================================================================
# C组：模型与证据异常（C01–C10）
# ===========================================================================


@pytest.mark.asyncio
async def test_r2_group_c_01_incomplete_send_with_no_conflict_always_blocked() -> None:
    # 1) 纯校验层：模型返回 no_conflict，但实际仅发送前缀（未完整发送）
    raw = _exact_benign_narrative(6000)
    redacted = redact_luxian_0609_patient_privacy(raw)
    outcome = tumor._validate_narrative_conflict_payload(
        payload={
            "schema_version": CONFLICT_SCHEMA,
            "state": "no_conflict",
            "evidence_quote": "急性胆囊炎伴胆囊结石行保守抗感染治疗好转出院",
        },
        raw_narrative=raw,
        redacted_narrative=redacted,
        sent_narrative=redacted[:4500],
        full_narrative_sent=False,
    )
    assert (outcome.state, outcome.reason_code) == ("truncated", "source_truncated")
    assert outcome.full_narrative_verified is False

    # 2) 正式全链路：discharge_record 来源本身 truncated=True 时绝不允许进入 no_conflict -> not_applicable
    rule_id = "LX0609-08-01-04"
    rows = {
        "inpat_registration": ({"patient_status": "出院", "discharge_datetime": "2026-07-03 10:00:00"},),
        "inpat_registration.discharge_horizon": ({"discharge_datetime": "2026-07-03 10:00:00"},),
        "diagnosis": ({"document_id": "DG-C01", "diagnosis_name": "急性胆囊炎"},),
        "discharge_record_diagnosis": (),
        "discharge_record": ({"document_id": "DIS-C01", "treatment_course": "急性胆囊炎抗感染好转。"},),
        "death_record": (),
        "pathology_exam_report": (),
    }
    source_keys = resolve_legacy_executor_material_source_keys(
        ("tumor_pathology",), selected_rule_ids=(rule_id,)
    )
    scopes = {
        key: describe_source({c for r in rows.get(key, ()) for c in r}, rows.get(key, ()))
        for key in set(source_keys).union(rows)
    }

    def reader(*, source_key: str, **_kwargs: Any) -> SnapshotSourceRows:
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows.get(source_key, ()),
            truncated=(source_key == "discharge_record"),
            limit_rows=50,
            material_scope=scopes.get(source_key),
        )

    client = _AwareLongNarrativeLLM(
        malignancy_states={"急性胆囊炎": "explicit_nonmalignant"},
        no_conflict_quote="急性胆囊炎抗感染好转",
    )
    with material_review(), case_material_snapshot.activate(
        {"automatic_material": {"protocol": "cdm-auto-v1", "sources": scopes}}
    ):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-VIS",
            source_schema=None,
            created_at=CREATED_AT,
            row_reader=reader,
            additional_source_keys=source_keys,
        )
        execution = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=(rule_id,),
            wrapper_rules=[{"rule_id": rule_id, "custom_prompt": "{medical_text}"}],
            evidence_payload=None,
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-VIS",
            source_schema=None,
            llm_client=client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=(rule_id,),
        )
        (reduced,) = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(rule_id),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert len(client.conflict_prompts) == 0
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_truncated")


@pytest.mark.asyncio
async def test_r2_group_c_02_to_c_04_and_c_06_c_07_conflict_uncertain_timeout_invalid_hallucinated() -> None:
    diag = "急性胃炎"
    narrative = _exact_benign_narrative(5200)

    # C02: conflict_malignant_or_suspicious
    c02_client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        conflict_response={
            "schema_version": CONFLICT_SCHEMA,
            "state": "conflict_malignant_or_suspicious",
            "evidence_quote": "胃窦占位待病理",
        },
    )
    f02, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C02", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C02", "treatment_course": narrative},),
        llm_client=c02_client,
    )
    assert (f02["status"], f02["reason_code"]) == ("data_gap", "association_failed")

    # C03: uncertain
    c03_client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        conflict_response={"schema_version": CONFLICT_SCHEMA, "state": "uncertain", "evidence_quote": ""},
    )
    f03, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C03", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C03", "treatment_course": narrative},),
        llm_client=c03_client,
    )
    assert (f03["status"], f03["reason_code"]) == ("data_gap", "required_field_missing")

    # C04: timeout
    c04_client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        raise_on_conflict=TimeoutError("conflict verify timeout"),
    )
    f04, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C04", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C04", "treatment_course": narrative},),
        llm_client=c04_client,
    )
    assert (f04["status"], f04["reason_code"]) == ("technical_error", "model_timeout")

    # C06: invalid JSON & empty response
    for bad in ("", "{invalid json", '{"schema_version":"wrong"}'):
        c06_client = _AwareLongNarrativeLLM(
            malignancy_states={diag: "explicit_nonmalignant"},
            conflict_response=bad,
        )
        f06, _, _ = await _run_08_01_04_formal(
            diagnosis_rows=({"document_id": "DG-C06", "diagnosis_name": diag},),
            discharge_rows=({"document_id": "DIS-C06", "treatment_course": narrative},),
            llm_client=c06_client,
        )
        assert (f06["status"], f06["reason_code"]) == ("technical_error", "model_invalid_output")

    # C07: nonexistent quote
    c07_client = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        conflict_response={
            "schema_version": CONFLICT_SCHEMA,
            "state": "no_conflict",
            "evidence_quote": "模型凭空编造的不存在病历片段",
        },
    )
    f07, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C07", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C07", "treatment_course": narrative},),
        llm_client=c07_client,
    )
    assert (f07["status"], f07["reason_code"]) == ("data_gap", "semantic_extraction_unresolved")


@pytest.mark.asyncio
async def test_r2_group_c_05_context_over_budget_probe_and_runtime_safe_handling() -> None:
    diag = "急性胆囊炎"
    narrative = _exact_benign_narrative(5200)

    # C05a: client_probe 发送前判定 OVER_BUDGET -> 0 次冲突调用，data_gap(source_truncated)
    probe_over = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        probe_verdict=BudgetVerdict("OVER_BUDGET", "context_capacity_exceeded", "local", "qwen"),
        no_conflict_quote="急性胆囊炎伴胆囊结石行保守抗感染治疗好转出院",
    )
    f_probe, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C05A", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C05A", "treatment_course": narrative},),
        llm_client=probe_over,
    )
    assert len(probe_over.conflict_prompts) == 0
    assert (f_probe["status"], f_probe["reason_code"]) == ("data_gap", "source_truncated")

    # C05b: 运行时下游抛出 BudgetError(OVER_BUDGET) -> technical_error(llm_context_over_budget)
    runtime_over = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        raise_on_conflict=BudgetError(
            BudgetVerdict("OVER_BUDGET", "context_capacity_exceeded", "local", "qwen")
        ),
    )
    f_run, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C05B", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C05B", "treatment_course": narrative},),
        llm_client=runtime_over,
    )
    assert (f_run["status"], f_run["reason_code"]) == ("technical_error", "llm_context_over_budget")


@pytest.mark.asyncio
async def test_r2_group_c_08_quote_in_raw_but_not_in_sent_input_rejected_and_redacted_quote_allowed() -> None:
    raw = "患者张伟，男，58岁，因急性胆囊炎住院抗感染治疗好转出院。末尾未发送段落：复查腹部超声正常。"
    redacted = redact_luxian_0609_patient_privacy(raw)
    assert "张伟" not in redacted
    assert "[患者姓名已脱敏]" in redacted

    # 1) 引文存在于原始全文末尾，但不在 sent_text 中 -> 拒绝
    assert (
        tumor._conflict_quote_grounded(
            "复查腹部超声正常",
            raw,
            sent_text=redacted[: redacted.index("末尾未发送段落")],
        )
        is False
    )

    # 2) 引文含未脱敏患者姓名（存在于 raw，但模型实际只收到脱敏后正文）-> 拒绝
    assert (
        tumor._conflict_quote_grounded(
            "患者张伟，男，58岁，因急性胆囊炎住院",
            raw,
            sent_text=redacted,
        )
        is False
    )

    # 3) 仅返回裸脱敏占位符 -> 拒绝
    assert tumor._conflict_quote_grounded("[患者姓名已脱敏]", raw, sent_text=redacted) is False

    # 4) 正式全链路：模型引文含系统脱敏占位符且逐字出自实际送模正文、唯一回映本例原文 -> 合法通过
    client = _AwareLongNarrativeLLM(
        malignancy_states={"急性胆囊炎": "explicit_nonmalignant"},
        conflict_response={
            "schema_version": CONFLICT_SCHEMA,
            "state": "no_conflict",
            "evidence_quote": "患者[患者姓名已脱敏]，男，58岁，因急性胆囊炎住院抗感染治疗好转出院",
        },
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C08", "diagnosis_name": "急性胆囊炎"},),
        discharge_rows=({"document_id": "DIS-C08", "treatment_course": raw},),
        llm_client=client,
    )
    assert len(client.conflict_prompts) == 1
    assert "张伟" not in client.conflict_prompts[0]
    assert (final["status"], final["reason_code"]) == ("not_applicable", "trigger_absent_complete")


@pytest.mark.asyncio
async def test_r2_group_c_09_privacy_redaction_length_change_controls_budget_accurately() -> None:
    diag = "急性胆囊炎"
    overhead = _prompt_overhead(diag)
    exact_narrative_len = SAFE_BUDGET - overhead

    # C09a: 脱敏前正文 <= 预算，但患者姓名脱敏展开（2字->9字，+7字符）后超出安全预算 -> 0 次冲突调用，source_truncated
    intro = "患者张伟，男，50岁，急性胆囊炎好转。"
    pad_len = exact_narrative_len - len(intro) - 4  # raw prompt is SAFE_BUDGET - 2
    narrative_expand = intro + ("一" * pad_len) + "完。"
    assert len(tumor._build_narrative_malignancy_conflict_prompt([diag], narrative_expand)) < SAFE_BUDGET
    redacted_expand = redact_luxian_0609_patient_privacy(narrative_expand)
    assert len(tumor._build_narrative_malignancy_conflict_prompt([diag], redacted_expand)) > SAFE_BUDGET

    client_exp = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        no_conflict_quote="急性胆囊炎好转",
    )
    f_exp, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C09A", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C09A", "treatment_course": narrative_expand},),
        llm_client=client_exp,
    )
    assert len(client_exp.conflict_prompts) == 0
    assert (f_exp["status"], f_exp["reason_code"]) == ("data_gap", "source_truncated")

    # C09b: 脱敏前正文略超预算，但超长住址字段脱敏缩短为“[地址已脱敏]”后完整落入安全预算 -> 完整送模且不含原住址
    long_addr = "现住址：" + ("四川省泸州市泸县某某街道某社区某小区某栋某单元某室" * 3) + "；"
    tail = "急性胆囊炎抗感染治愈出院。"
    pad_len_b = exact_narrative_len - len(long_addr) - len(tail) + 10
    narrative_shrink = long_addr + ("稳" * pad_len_b) + tail
    assert len(tumor._build_narrative_malignancy_conflict_prompt([diag], narrative_shrink)) > SAFE_BUDGET
    redacted_shrink = redact_luxian_0609_patient_privacy(narrative_shrink)
    assert len(tumor._build_narrative_malignancy_conflict_prompt([diag], redacted_shrink)) <= SAFE_BUDGET

    client_sh = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        no_conflict_quote=tail,
    )
    f_sh, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C09B", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C09B", "treatment_course": narrative_shrink},),
        llm_client=client_sh,
    )
    assert len(client_sh.conflict_prompts) == 1
    assert "四川省泸州市" not in client_sh.conflict_prompts[0]
    assert redacted_shrink in client_sh.conflict_prompts[0]
    assert (f_sh["status"], f_sh["reason_code"]) == ("not_applicable", "trigger_absent_complete")


@pytest.mark.asyncio
async def test_r2_group_c_10_model_call_budget_exhausted_never_becomes_not_applicable() -> None:
    diag = "急性胆囊炎"
    narrative = _exact_benign_narrative(5200)

    # C10a: probe 返回 BUDGET_EXHAUSTED -> 0 次冲突调用，technical_error(llm_context_budget_exhausted)
    probe_ex = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        probe_verdict=BudgetVerdict("BUDGET_EXHAUSTED", "recovery_budget_exhausted", "local", "qwen"),
    )
    f_p, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C10A", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C10A", "treatment_course": narrative},),
        llm_client=probe_ex,
    )
    assert len(probe_ex.conflict_prompts) == 0
    assert (f_p["status"], f_p["reason_code"]) == ("technical_error", "llm_context_budget_exhausted")

    # C10b: 运行时抛出 BudgetError(BUDGET_EXHAUSTED) -> technical_error(llm_context_budget_exhausted)
    run_ex = _AwareLongNarrativeLLM(
        malignancy_states={diag: "explicit_nonmalignant"},
        raise_on_conflict=BudgetError(
            BudgetVerdict("BUDGET_EXHAUSTED", "recovery_budget_exhausted", "local", "qwen")
        ),
    )
    f_r, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-C10B", "diagnosis_name": diag},),
        discharge_rows=({"document_id": "DIS-C10B", "treatment_course": narrative},),
        llm_client=run_ex,
    )
    assert (f_r["status"], f_r["reason_code"]) == ("technical_error", "llm_context_budget_exhausted")
