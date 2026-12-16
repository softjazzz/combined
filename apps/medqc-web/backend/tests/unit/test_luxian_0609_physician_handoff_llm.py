"""LX0609-10-01-01 兜底 LLM 非常规病程分类、硬边界校验与交接班医师签名回退回归测试（全合成样本）。"""

from __future__ import annotations

import json
import pytest

from app.services import case_material_snapshot as material
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.decision_model import ApplicabilityState, EvidenceState, QcDirection
from app.services.luxian_0609.extended_document.physician_handoff import (
    evaluate_physician_handoff,
)
from app.services.luxian_0609.llm_prompt_privacy import PatientPrivacyViolation
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.material_review import material_review
from test_luxian_0609_physician_handoff import _daily, _handoff_session


class _StubLLMClient:
    """可控合成响应的测试模型客户端，记录调用次数与脱敏后提示词。"""

    def __init__(self, response=None, *, exc: Exception | None = None, openai_shape: bool = False):
        self._response = response
        self._exc = exc
        self._openai_shape = openai_shape
        self.prompts: list[str] = []
        self.calls: int = 0

    async def generate(self, prompt: str, **kwargs):
        self.calls += 1
        self.prompts.append(prompt)
        if self._exc is not None:
            raise self._exc
        payload = self._response(prompt) if callable(self._response) else self._response
        if isinstance(payload, dict) and self._openai_shape:
            return {
                "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
                "api_time": 0.25,
            }
        if isinstance(payload, dict):
            return {
                "content": json.dumps(payload, ensure_ascii=False),
                "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130},
            }
        return payload


async def _run_rule(rows_by_source, *, llm_client=None, unavailable_sources=frozenset()):
    snapshot, materials = _handoff_session(
        rows_by_source,
        unavailable_sources=unavailable_sources,
    )
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-10-01-01",),
        decision_rule_ids=("LX0609-10-01-01",),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        llm_client=llm_client,
    )
    return snapshot, materials, execution


@pytest.mark.asyncio
async def test_071_fast_path_zero_llm_calls_for_canonical_or_structured_sources() -> None:
    client = _StubLLMClient({"results": []})
    # 1. 全为标准标题“日常病程记录” -> 0 次调用
    _, _, res1 = await _run_rule(
        {
            "daily_course_record": (
                _daily("D1", "2026-08-20 08:00:00", "张甲"),
                _daily("D2", "2026-08-21 08:00:00", "张甲"),
            ),
        },
        llm_client=client,
        unavailable_sources={"physician_change_event", "inpat_nondrug_order"},
    )
    assert res1.llm_call_count == 0
    assert client.calls == 0
    assert res1.decisions[0].applicability is ApplicabilityState.NOT_APPLICABLE

    # 2. 存在显式 physician_change_event -> 即使病程含非标准标题也 0 次调用
    _, _, res2 = await _run_rule(
        {
            "physician_change_event": (
                {
                    "change_datetime": "2026-08-20 08:00:00",
                    "old_physician_name": "张甲",
                    "new_physician_name": "李乙",
                },
            ),
            "daily_course_record": (
                _daily("CV1", "2026-08-20 07:00:00", None, title="危急值处理记录"),
            ),
            "handoff_record": (
                {
                    "document_id": "HF1",
                    "shift_time": "2026-08-20 08:00:00",
                    "handoff_doctor": "张甲",
                    "record_time": "2026-08-20 07:45:00",
                },
            ),
            "handover_record": (
                {
                    "document_id": "HO1",
                    "shift_time": "2026-08-20 08:00:00",
                    "handover_doctor": "李乙",
                    "record_time": "2026-08-20 10:00:00",
                },
            ),
        },
        llm_client=client,
    )
    assert res2.llm_call_count == 0
    assert client.calls == 0
    assert res2.decisions[0].qc_direction is QcDirection.SATISFIED


@pytest.mark.asyncio
async def test_071_llm_excludes_non_routine_forms_and_derives_compliant_handoff() -> None:
    client = _StubLLMClient(
        {
            "results": [
                {
                    "doc_id": "D1",
                    "course_kind": "non_routine_event_record",
                    "evidence_quote": "危急值处理记录",
                },
                {
                    "doc_id": "D2",
                    "course_kind": "non_routine_event_record",
                    "evidence_quote": "输血前评估",
                },
            ]
        },
        openai_shape=True,
    )
    _, _, res = await _run_rule(
        {
            "daily_course_record": (
                _daily("R1", "2026-08-20 08:00:00", "张甲"),
                _daily("R2", "2026-08-21 08:00:00", "张甲"),
                {
                    "document_id": "CV1",
                    "document_title": "危急值处理记录",
                    "record_time": "2026-08-21 15:00:00",
                    "record_content": "接检验科危急值报告，已复查处置。医生签名：",
                },
                {
                    "document_id": "BT1",
                    "document_title": "输血前评估",
                    "record_time": "2026-08-21 18:00:00",
                    "record_content": "拟行输血治疗，完成输血前评估。医师签名：评估时间：2026-08-21 18:00",
                },
                _daily("R3", "2026-08-22 08:00:00", "李乙"),
                _daily("R4", "2026-08-23 08:00:00", "李乙"),
            ),
            "handoff_record": (
                {
                    "document_id": "HF1",
                    "record_time": "2026-08-22 07:30:00",
                    "record_content": "交班病情摘要。医师签名：张甲",
                },
            ),
            "handover_record": (
                {
                    "document_id": "HO1",
                    "record_time": "2026-08-22 10:00:00",
                    "physician_sign": "李乙",
                    "record_content": "接班病情摘要。",
                },
            ),
        },
        llm_client=client,
        unavailable_sources={"physician_change_event", "inpat_nondrug_order"},
    )
    assert res.llm_call_count == 1
    assert res.total_tokens == 165
    assert res.decisions[0].qc_direction is QcDirection.SATISFIED
    assert res.decisions[0].reason_code == "requirement_satisfied"


@pytest.mark.asyncio
async def test_071_only_non_routine_forms_reports_source_unavailable_not_missing_signature() -> None:
    client = _StubLLMClient(
        {
            "results": [
                {
                    "doc_id": "D1",
                    "course_kind": "non_routine_event_record",
                    "evidence_quote": "输血前评估",
                },
                {
                    "doc_id": "D2",
                    "course_kind": "non_routine_event_record",
                    "evidence_quote": "危急值处理记录",
                },
            ]
        },
        openai_shape=True,
    )
    _, _, res = await _run_rule(
        {
            "daily_course_record": (
                {
                    "document_id": "BT1",
                    "document_title": "输血前评估",
                    "record_time": "2026-08-20 08:00:00",
                    "record_content": "输血前评估表。医师签名：",
                },
                {
                    "document_id": "CV1",
                    "document_title": "危急值处理记录",
                    "record_time": "2026-08-21 08:00:00",
                    "record_content": "危急值处理记录。医生签名：",
                },
            ),
        },
        llm_client=client,
        unavailable_sources={"physician_change_event"},
    )
    assert res.llm_call_count == 1
    assert res.decisions[0].evidence_state is EvidenceState.DATA_GAP
    assert res.decisions[0].reason_code == "source_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        # 引文编造未命中原文 -> 拒收排除，保留为普通病程缺签名
        {"results": [{"doc_id": "D1", "course_kind": "non_routine_event_record", "evidence_quote": "不存在的编造引文"}]},
        # 引文过短（<3字） -> 拒收排除
        {"results": [{"doc_id": "D1", "course_kind": "non_routine_event_record", "evidence_quote": "记录"}]},
        # 重复 doc_id 冲突 -> 拒收排除
        {
            "results": [
                {"doc_id": "D1", "course_kind": "non_routine_event_record", "evidence_quote": "危急值"},
                {"doc_id": "D1", "course_kind": "routine_daily_course", "evidence_quote": ""},
            ]
        },
        # uncertain -> fail-closed 保留
        {"results": [{"doc_id": "D1", "course_kind": "uncertain", "evidence_quote": "危急值"}]},
        # 非法 JSON 字符串 -> fail-closed 保留
        "not-valid-json",
    ],
)
async def test_071_llm_hard_boundaries_fail_closed_on_invalid_or_ungrounded_output(payload) -> None:
    client = _StubLLMClient(payload)
    _, _, res = await _run_rule(
        {
            "daily_course_record": (
                _daily("R1", "2026-08-20 08:00:00", "张甲"),
                {
                    "document_id": "CV1",
                    "document_title": "记录",
                    "record_time": "2026-08-21 08:00:00",
                    "record_content": "今日查看患者并处理危急值。医生签名：",
                },
            ),
        },
        llm_client=client,
        unavailable_sources={"physician_change_event", "inpat_nondrug_order"},
    )
    assert res.llm_call_count == 1
    assert res.decisions[0].evidence_state is EvidenceState.DATA_GAP
    assert res.decisions[0].reason_code == "required_field_missing"


@pytest.mark.asyncio
async def test_071_llm_exception_fails_closed_and_privacy_violation_blocks() -> None:
    # 普通调用异常 -> fail-closed 保留缺签名，不产生 technical_error
    err_client = _StubLLMClient(exc=RuntimeError("network timeout"))
    _, _, res_err = await _run_rule(
        {
            "daily_course_record": (
                _daily("R1", "2026-08-20 08:00:00", "张甲"),
                {
                    "document_id": "X1",
                    "document_title": "危急值处理记录",
                    "record_time": "2026-08-21 08:00:00",
                    "record_content": "危急值复查。医生签名：",
                },
            ),
        },
        llm_client=err_client,
        unavailable_sources={"physician_change_event", "inpat_nondrug_order"},
    )
    assert res_err.decisions[0].evidence_state is EvidenceState.DATA_GAP
    assert res_err.decisions[0].reason_code == "required_field_missing"

    # 隐私护栏阻断 -> technical_error / privacy_guard_blocked
    priv_client = _StubLLMClient(exc=PatientPrivacyViolation("synthetic privacy block"))
    _, _, res_priv = await _run_rule(
        {
            "daily_course_record": (
                {
                    "document_id": "X1",
                    "document_title": "危急值处理记录",
                    "record_time": "2026-08-21 08:00:00",
                    "record_content": "危急值复查。医生签名：",
                },
            ),
        },
        llm_client=priv_client,
        unavailable_sources={"physician_change_event", "inpat_nondrug_order"},
    )
    assert res_priv.decisions[0].evidence_state is EvidenceState.TECHNICAL_ERROR
    assert res_priv.decisions[0].reason_code == "privacy_guard_blocked"


@pytest.mark.asyncio
async def test_071_prompt_redacts_patient_privacy_before_llm_call() -> None:
    client = _StubLLMClient({"results": []})
    await _run_rule(
        {
            "daily_course_record": (
                {
                    "document_id": "X1",
                    "document_title": "记录",
                    "record_time": "2026-08-21 08:00:00",
                    "record_content": "姓名：合成测试人，联系电话：13800138000，身份证号：510521199001011234，病情平稳。",
                },
            ),
        },
        llm_client=client,
        unavailable_sources={"physician_change_event", "inpat_nondrug_order"},
    )
    assert len(client.prompts) == 1
    sent = client.prompts[0]
    assert "13800138000" not in sent
    assert "510521199001011234" not in sent
    assert "合成测试人" not in sent


def test_071_handoff_identity_falls_back_to_single_signature_but_rejects_ambiguous_multi_sign() -> None:
    # 缺失 handoff_doctor / handover_doctor 时，单医师签名可安全匹配
    ok = evaluate_physician_handoff(
        physician_change_rows=(
            {
                "change_datetime": "2026-08-20 08:00:00",
                "old_physician_name": "张甲",
                "new_physician_name": "李乙",
            },
        ),
        physician_change_error="",
        nondrug_order_rows=(),
        nondrug_order_error="",
        daily_course_rows=(),
        daily_course_error="",
        handoff_rows=(
            {
                "document_id": "HF1",
                "shift_time": "2026-08-20 08:00:00",
                "record_time": "2026-08-20 07:30:00",
                "record_content": "交班记录内容。医师签名：张甲",
            },
        ),
        handoff_error="",
        handover_rows=(
            {
                "document_id": "HO1",
                "shift_time": "2026-08-20 08:00:00",
                "record_time": "2026-08-20 11:00:00",
                "physician_sign": "李乙",
                "record_content": "接班记录内容。",
            },
        ),
        handover_error="",
    )
    assert ok.final_state == "compliant"
    assert ok.reason_code == "requirement_satisfied"

    # 多人签名不可推定角色 -> fail-closed association_failed
    ambig = evaluate_physician_handoff(
        physician_change_rows=(
            {
                "change_datetime": "2026-08-20 08:00:00",
                "old_physician_name": "张甲",
                "new_physician_name": "李乙",
            },
        ),
        physician_change_error="",
        nondrug_order_rows=(),
        nondrug_order_error="",
        daily_course_rows=(),
        daily_course_error="",
        handoff_rows=(
            {
                "document_id": "HF1",
                "shift_time": "2026-08-20 08:00:00",
                "record_time": "2026-08-20 07:30:00",
                "physician_sign": "张甲/王丙",
                "record_content": "交班记录内容。",
            },
        ),
        handoff_error="",
        handover_rows=(
            {
                "document_id": "HO1",
                "shift_time": "2026-08-20 08:00:00",
                "record_time": "2026-08-20 11:00:00",
                "physician_sign": "李乙",
                "record_content": "接班记录内容。",
            },
        ),
        handover_error="",
    )
    assert ambig.final_state == "data_gap"
    assert ambig.reason_code == "association_failed"


def _submitted_sample_state(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from sqlalchemy.engine import make_url
    from app.database import connection as business
    from app.services.clinical_source_contract import KEYS

    identity = ("SYNTHETIC-I", "pdfp_SYNTHETIC", "pdfv_SYNTHETIC")
    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path))
    monkeypatch.setattr(
        business,
        "engine",
        SimpleNamespace(url=make_url("postgresql://synthetic@invalid.test/synthetic")),
    )
    schema = "pdfmat_012345abcdef"
    keys = ("daily_course_record", "handoff_record", "handover_record", "inpat_nondrug_order")
    return {
        "identity": list(identity),
        "binding": material.source_binding(identity),
        "schema": schema,
        "validation_material": {"identity": list(identity), "schema": schema, "documents": []},
        "read_contract": {"table_identity_columns": {k: list(KEYS) for k in keys}},
        "tables": {k: [] for k in keys},
        "columns": {k: list(KEYS) for k in keys},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["non_routine_excluded", "routine_kept_unsigned", "held_daily_blocks"])
async def test_071_material_review_preserves_stable_not_applicable_after_llm_exclusion(
    monkeypatch, tmp_path, kind
) -> None:
    submitted_material = _submitted_sample_state(monkeypatch, tmp_path)
    rows = [
        {
            "document_id": "d1",
            "record_time": "2026-06-01 10:00:00",
            "physician_sign": "张甲",
            "document_title": "日常病程记录",
            "record_content": "患者病情平稳，继续原方案治疗。",
        },
        {
            "document_id": "d2",
            "record_time": "2026-06-02 10:00:00",
            "physician_sign": "张甲",
            "document_title": "日常病程记录",
            "record_content": "复查指标稳定，继续观察。",
        },
        {
            "document_id": "d3",
            "record_time": "2026-06-02 15:00:00",
            "document_title": "危急值处理记录",
            "record_content": "接检验科危急值报告，已予复查处置。医生签名：",
        },
    ]
    submitted_material["tables"]["daily_course_record"] = rows
    if kind == "held_daily_blocks":
        submitted_material["validation_material"]["documents"].append(
            {"target_table": "daily_course_record", "state": "held"}
        )
    client = _StubLLMClient(
        {
            "results": [
                {
                    "doc_id": "D1",
                    "course_kind": (
                        "routine_daily_course"
                        if kind == "routine_kept_unsigned"
                        else "non_routine_event_record"
                    ),
                    "evidence_quote": "" if kind == "routine_kept_unsigned" else "危急值处理记录",
                }
            ]
        },
        openai_shape=True,
    )
    with material.activate(submitted_material), material_review():
        snapshot, materials, exec_res = await _run_rule(
            {"daily_course_record": tuple(rows)},
            llm_client=client,
            unavailable_sources={"physician_change_event", "inpat_nondrug_order"},
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-10-01-01",),
            snapshot=snapshot,
            evidence_materials=materials,
        )[0]
    if kind == "non_routine_excluded":
        assert reduced.final_state.value == "not_applicable"
        assert reduced.reason_code == "trigger_absent_complete"
    elif kind == "held_daily_blocks":
        assert reduced.final_state.value == "data_gap"
        assert reduced.reason_code == "source_readiness_unproven"
    else:
        assert reduced.final_state.value == "data_gap"
        assert reduced.reason_code == "required_field_missing"
