"""LX0609 转科双规则（10-02-01/02）与长尾修复（01-02-02、02-01-05）单元测试与反例回归。

全部使用纯合成数据与桩客户端，不包含任何真实患者信息。
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from typing import Any

import pytest

from app.services import material_review as mr_mod
from app.services.luxian_0609.continuity_result_mapping import (
    safe_continuity_customer_display_facts,
    validate_published_continuity_facts,
)
from app.services.luxian_0609.course_quality.rule_077 import (
    _first_diagnosis_evidence,
    evaluate_rule_077,
)
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.extended_document.transfer_documentation import (
    evaluate_transfer_documentation,
)
from app.services.luxian_0609.extended_document.transfer_llm_association import (
    build_transfer_association_input,
    validate_transfer_association_payload,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from test_luxian_0609_native_course_quality_execution import (
    _UnexpectedLLMClient,
    _row as _course_row,
    _run_typed_009,
    _severity_session,
)
from test_luxian_0609_native_extended_document_execution import _session as _ext_session


class _OpenAIStubClient:
    def __init__(self, payload: dict[str, Any] | None = None, *, error: Exception | None = None):
        self.payload = payload
        self.error = error
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(self.payload, ensure_ascii=False),
                    }
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        }


# ---------------------------------------------------------------------------
# 1. 转科快路径：显式括号科室别名（0 LLM 调用）与冲突反例
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("in_dept", ("重症医学科(ICU)", "重症医学科（ICU）"))
@pytest.mark.parametrize("rule_id", ("LX0609-10-02-01", "LX0609-10-02-02"))
def test_transfer_fast_path_accepts_parenthetical_department_alias_zero_llm(
    in_dept: str,
    rule_id: str,
) -> None:
    outcome = evaluate_transfer_documentation(
        rule_id=rule_id,
        nondrug_order_error="",
        transfer_in_error="",
        transfer_out_error="",
        nondrug_order_rows=(
            {
                "document_id": "ORD-ICU-1",
                "order_name": "转入ICU",
                "order_status": "新开",
                "prescribed_datetime": "2026-07-07 11:55:43",
            },
        ),
        transfer_in_rows=(
            {
                "document_id": "TIN-ICU-1",
                "record_time": "2026-07-07 12:30:00",
                "transferin_department": in_dept,
                "record_content": "合成转入重症医学科（ICU）记录正文。",
            },
        ),
        transfer_out_rows=(
            {
                "document_id": "TOUT-ICU-1",
                "record_time": "2026-07-07 11:50:24",
                "record_content": "合成转出至重症医学科（ICU）记录正文。",
            },
        ),
        evaluation_horizon_datetime=datetime(2026, 7, 10, 10, 0, 0),
    )

    assert outcome.final_state == "compliant"
    assert outcome.reason_code in {"requirement_within_threshold", "requirement_satisfied"}


def test_transfer_fast_path_still_rejects_genuinely_conflicting_departments() -> None:
    outcome = evaluate_transfer_documentation(
        rule_id="LX0609-10-02-02",
        nondrug_order_error="",
        transfer_in_error="",
        transfer_out_error="",
        nondrug_order_rows=(
            {
                "document_id": "ORD-ICU-2",
                "order_name": "转入ICU",
                "order_status": "新开",
                "prescribed_datetime": "2026-07-07 11:55:43",
            },
        ),
        transfer_in_rows=(
            {
                "document_id": "TIN-NEURO",
                "record_time": "2026-07-07 12:30:00",
                "transferin_department": "神经外科",
                "record_content": "合成转入神经外科记录。",
            },
        ),
        transfer_out_rows=(
            {
                "document_id": "TOUT-2",
                "record_time": "2026-07-07 11:50:24",
                "record_content": "合成转出记录。",
            },
        ),
    )

    assert (outcome.final_state, outcome.reason_code) == ("data_gap", "association_failed")


# ---------------------------------------------------------------------------
# 2. 转科兜底 LLM 语义关联与 Python 硬边界
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transfer_llm_resolves_superseded_order_and_shares_single_call_with_redaction() -> None:
    orders = (
        {
            "document_id": "ORD-1",
            "order_name": "转入呼吸与危重症医学科",
            "order_status": "新开",
            "prescribed_datetime": "2026-01-02 23:32:38",
        },
        {
            "document_id": "ORD-2",
            "order_name": "转入ICU",
            "order_status": "新开",
            "prescribed_datetime": "2026-01-02 23:34:40",
        },
    )
    transfer_in = (
        {
            "document_id": "TIN-1",
            "document_title": "转入记录",
            "record_time": "2026-01-02 23:40:00",
            "transferin_department": "重症医学科(ICU)",
            "record_content": "姓名：张三，联系电话：13800138000，于2025年11月23日入住肿瘤科，现因机械通气治疗于2026年01月02日 23:40转入重症医学科（ICU）。",
        },
    )
    transfer_out = (
        {
            "document_id": "TOUT-1",
            "document_title": "转出记录",
            "record_time": "2026-01-02 23:26:45",
            "record_content": "于2025年11月23日入住肿瘤科，现转入重症医学科（ICU）。",
        },
    )
    snapshot, materials = _ext_session(
        {
            "inpat_nondrug_order": orders,
            "transfer_in_record": transfer_in,
            "transfer_out_record": transfer_out,
            "evaluation_context.horizon": (
                {
                    "basis": "discharge_date",
                    "horizon_date": "2026-01-05",
                    "horizon_datetime": "2026-01-05 10:00:00",
                    "task_frozen_date": "2026-01-10",
                },
            ),
        }
    )
    client = _OpenAIStubClient(
        {
            "orders": [
                {
                    "order_slot": "O1",
                    "disposition": "superseded_order",
                    "superseded_by_order_slot": "O2",
                    "superseded_evidence_quote": "入住肿瘤科，现转入重症医学科（ICU）",
                    "transfer_in_slot": "",
                    "transfer_in_quote": "",
                    "transfer_out_slot": "",
                    "transfer_out_quote": "",
                },
                {
                    "order_slot": "O2",
                    "disposition": "effective_event",
                    "superseded_by_order_slot": "",
                    "superseded_evidence_quote": "",
                    "transfer_in_slot": "I1",
                    "transfer_in_quote": "转入重症医学科（ICU）",
                    "transfer_out_slot": "U1",
                    "transfer_out_quote": "现转入重症医学科（ICU）",
                },
            ]
        }
    )

    rules = ("LX0609-10-02-01", "LX0609-10-02-02")
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=rules,
        decision_rule_ids=rules,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=rules,
        snapshot=snapshot,
        evidence_materials=materials,
    )

    assert execution.llm_call_count == 1
    assert len(client.prompts) == 1
    assert "张三" not in client.prompts[0]
    assert "13800138000" not in client.prompts[0]
    assert [(r.rule_id, r.final_state.value) for r in reduced] == [
        ("LX0609-10-02-01", "compliant"),
        ("LX0609-10-02-02", "compliant"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("review_mode", "expected_state", "expected_reason"),
    [
        (False, "non_compliant", "required_document_missing"),
        (True, "data_gap", "candidate_scope_incomplete"),
    ],
)
async def test_transfer_llm_separates_multi_event_same_day_alias_and_preserves_missing_event(
    review_mode: bool,
    expected_state: str,
    expected_reason: str,
) -> None:
    orders = (
        {
            "document_id": "ORD-SURG",
            "order_name": "转入外二科",
            "order_status": "新开",
            "prescribed_datetime": "2026-07-01 11:53:36",
        },
        {
            "document_id": "ORD-ICU",
            "order_name": "转入ICU",
            "order_status": "新开",
            "prescribed_datetime": "2026-07-01 18:51:41",
        },
    )
    transfer_in = (
        {
            "document_id": "TIN-SURG",
            "document_title": "转入记录",
            "record_time": "2026-07-01 12:39:00",
            "record_content": "于2026年07月01日 11:53由老年科转入普通外科。",
        },
    )
    transfer_out = (
        {
            "document_id": "TOUT-SURG",
            "document_title": "转出记录",
            "record_time": "2026-07-01 11:58:00",
            "record_content": "请外二科急会诊后由老年科转入普通外科。",
        },
    )
    snapshot, materials = _ext_session(
        {
            "inpat_nondrug_order": orders,
            "transfer_in_record": transfer_in,
            "transfer_out_record": transfer_out,
            "evaluation_context.horizon": (
                {
                    "basis": "discharge_date",
                    "horizon_date": "2026-07-05",
                    "horizon_datetime": "2026-07-05 10:00:00",
                    "task_frozen_date": "2026-07-10",
                },
            ),
        }
    )
    client = _OpenAIStubClient(
        {
            "orders": [
                {
                    "order_slot": "O1",
                    "disposition": "effective_event",
                    "superseded_by_order_slot": "",
                    "superseded_evidence_quote": "",
                    "transfer_in_slot": "I1",
                    "transfer_in_quote": "由老年科转入普通外科",
                    "transfer_out_slot": "U1",
                    "transfer_out_quote": "请外二科急会诊后由老年科转入普通外科",
                },
                {
                    "order_slot": "O2",
                    "disposition": "effective_event",
                    "superseded_by_order_slot": "",
                    "superseded_evidence_quote": "",
                    "transfer_in_slot": "",
                    "transfer_in_quote": "",
                    "transfer_out_slot": "",
                    "transfer_out_quote": "",
                },
            ]
        }
    )

    rules = ("LX0609-10-02-01", "LX0609-10-02-02")
    if review_mode:
        with mr_mod.material_review():
            execution = await execute_luxian_0609_native_extended_document_rules(
                rule_ids=rules,
                decision_rule_ids=rules,
                evidence_snapshot=snapshot,
                evidence_materials=materials,
                llm_client=client,
            )
    else:
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=rules,
            decision_rule_ids=rules,
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=client,
        )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=rules,
        snapshot=snapshot,
        evidence_materials=materials,
    )
    facts_by_rule = dict(execution.customer_display_facts)

    assert execution.llm_call_count == 1
    for item in reduced:
        assert (item.final_state.value, item.reason_code) == (expected_state, expected_reason)
        raw_facts = facts_by_rule[item.rule_id]
        safe = safe_continuity_customer_display_facts(rule_id=item.rule_id, raw=raw_facts)
        assert safe is not None
        ok, _ = validate_published_continuity_facts(
            rule_id=item.rule_id, raw=safe, status=expected_state
        )
        assert ok is True
        assert safe["event_checks"][0]["status"] == "compliant"
        assert safe["event_checks"][1]["status"] == expected_state


@pytest.mark.parametrize(
    "bad_case",
    [
        "superseded_gap_over_30m",
        "intervening_doc_between_orders",
        "ungrounded_quote",
        "duplicate_doc_reuse",
        "causal_in_before_order",
    ],
)
def test_transfer_llm_validator_rejects_boundary_violations(bad_case: str) -> None:
    t0 = datetime(2026, 1, 2, 10, 0, 0)
    t1 = t0 + timedelta(minutes=45 if bad_case == "superseded_gap_over_30m" else 5)
    o1 = {"document_id": "O1", "order_name": "转入呼吸科", "prescribed_datetime": t0.isoformat(sep=" ")}
    o2 = {"document_id": "O2", "order_name": "转入ICU", "prescribed_datetime": t1.isoformat(sep=" ")}
    in_time = (
        t0 + timedelta(minutes=2)
        if bad_case == "intervening_doc_between_orders"
        else t0 - timedelta(minutes=5)
        if bad_case == "causal_in_before_order"
        else t1 + timedelta(minutes=10)
    )
    tin = {
        "document_id": "I1",
        "record_time": in_time.isoformat(sep=" "),
        "record_content": "患者由肿瘤科转入重症医学科（ICU）。",
    }
    tout = {
        "document_id": "U1",
        "record_time": (t0 - timedelta(minutes=3)).isoformat(sep=" "),
        "record_content": "患者由肿瘤科转出至重症医学科（ICU）。",
    }
    data = build_transfer_association_input(
        ordered_orders=((t0, "呼吸科", o1), (t1, "ICU", o2)),
        transfer_in_rows=(tin,),
        transfer_out_rows=(tout,),
    )
    assert data is not None

    if bad_case == "duplicate_doc_reuse":
        payload = {
            "orders": [
                {
                    "order_slot": "O1",
                    "disposition": "effective_event",
                    "superseded_by_order_slot": "",
                    "superseded_evidence_quote": "",
                    "transfer_in_slot": "I1",
                    "transfer_in_quote": "转入重症医学科（ICU）",
                    "transfer_out_slot": "U1",
                    "transfer_out_quote": "转出至重症医学科（ICU）",
                },
                {
                    "order_slot": "O2",
                    "disposition": "effective_event",
                    "superseded_by_order_slot": "",
                    "superseded_evidence_quote": "",
                    "transfer_in_slot": "I1",
                    "transfer_in_quote": "转入重症医学科（ICU）",
                    "transfer_out_slot": "",
                    "transfer_out_quote": "",
                },
            ]
        }
    else:
        quote = "模型编造的原文片段" if bad_case == "ungrounded_quote" else "转入重症医学科（ICU）"
        payload = {
            "orders": [
                {
                    "order_slot": "O1",
                    "disposition": "superseded_order",
                    "superseded_by_order_slot": "O2",
                    "superseded_evidence_quote": quote,
                    "transfer_in_slot": "",
                    "transfer_in_quote": "",
                    "transfer_out_slot": "",
                    "transfer_out_quote": "",
                },
                {
                    "order_slot": "O2",
                    "disposition": "effective_event",
                    "superseded_by_order_slot": "",
                    "superseded_evidence_quote": "",
                    "transfer_in_slot": "I1",
                    "transfer_in_quote": quote,
                    "transfer_out_slot": "U1",
                    "transfer_out_quote": "转出至重症医学科（ICU）",
                },
            ]
        }

    assert validate_transfer_association_payload(data, payload) is None


@pytest.mark.asyncio
async def test_transfer_llm_exception_fails_closed_to_association_failed() -> None:
    orders = (
        {
            "document_id": "O1",
            "order_name": "转入呼吸科",
            "order_status": "新开",
            "prescribed_datetime": "2026-01-02 23:32:38",
        },
        {
            "document_id": "O2",
            "order_name": "转入ICU",
            "order_status": "新开",
            "prescribed_datetime": "2026-01-02 23:34:40",
        },
    )
    snapshot, materials = _ext_session(
        {
            "inpat_nondrug_order": orders,
            "transfer_in_record": ({"document_id": "I1", "record_time": "2026-01-02 23:40:00", "record_content": "转入ICU"},),
            "transfer_out_record": ({"document_id": "U1", "record_time": "2026-01-02 23:26:45", "record_content": "转出ICU"},),
        }
    )
    client = _OpenAIStubClient(error=RuntimeError("upstream timeout"))

    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-10-02-02",),
        decision_rule_ids=("LX0609-10-02-02",),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-10-02-02",),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    assert (reduced[0].final_state.value, reduced[0].reason_code) == ("data_gap", "association_failed")


# ---------------------------------------------------------------------------
# 3. LX0609-01-02-02：残留 orphan document_id 与主文书第一诊断一致放行，冲突/缺失仍 fail-closed
# ---------------------------------------------------------------------------


def test_rule_077_accepts_consistent_orphan_document_id_and_rejects_conflicts() -> None:
    fc_pairs = (
        (
            "fc-ref-1",
            {
                "document_id": "FC-CURRENT",
                "record_content": "初步诊断：1、慢性阻塞性肺病伴有急性下呼吸道感染，2、呼吸衰竭。",
            },
        ),
    )
    consistent_diag = (
        (
            "d-bound",
            {
                "document_id": "FC-CURRENT",
                "diagnosis_type": "初步诊断",
                "diagnosis_main": "否",
                "diagnosis_name": "1、慢性阻塞性肺病伴有急性下呼吸道感染,2、呼吸衰竭",
            },
        ),
        (
            "d-orphan-main",
            {
                "document_id": "FC-LEGACY",
                "diagnosis_type": "初步诊断",
                "diagnosis_main": "是",
                "diagnosis_name": "慢性阻塞性肺病伴有急性下呼吸道感染",
            },
        ),
        (
            "d-orphan-other",
            {
                "document_id": "FC-LEGACY",
                "diagnosis_type": "初步诊断",
                "diagnosis_main": "否",
                "diagnosis_name": "高血压",
            },
        ),
    )
    ev = _first_diagnosis_evidence(fc_pairs, consistent_diag)
    assert ev.state == "available"
    assert ev.first.rstrip(" ,，;；、。.") == "慢性阻塞性肺病伴有急性下呼吸道感染"
    assert ev.refs == ("fc-ref-1", "d-bound")

    # 反例 1：orphan document_id 第一诊断冲突 -> 必须 fail-closed
    conflicting_orphan = (
        consistent_diag[0],
        {
            "document_id": "FC-LEGACY",
            "diagnosis_type": "初步诊断",
            "diagnosis_main": "是",
            "diagnosis_name": "急性心肌梗死",
        },
    )
    ev_conflict = _first_diagnosis_evidence(fc_pairs, (consistent_diag[0], ("d-bad", conflicting_orphan[1])))
    assert ev_conflict.state == "unknown"
    assert ev_conflict.reason_code == "diagnosis_binding_conflict"

    # 反例 2：存在空 document_id 行 -> 必须 fail-closed
    ev_empty_id = _first_diagnosis_evidence(
        fc_pairs,
        (
            consistent_diag[0],
            (
                "d-empty",
                {
                    "document_id": "",
                    "diagnosis_type": "初步诊断",
                    "diagnosis_main": "是",
                    "diagnosis_name": "慢性阻塞性肺病伴有急性下呼吸道感染",
                },
            ),
        ),
    )
    assert ev_empty_id.state == "unknown"
    assert ev_empty_id.reason_code == "diagnosis_binding_conflict"

    # 反例 3：没有任何 bound_rows，只有 orphan 行 -> 必须 fail-closed
    ev_no_bound = _first_diagnosis_evidence(fc_pairs, consistent_diag[1:])
    assert ev_no_bound.state == "unknown"
    assert ev_no_bound.reason_code == "diagnosis_binding_unavailable"


@pytest.mark.asyncio
async def test_rule_077_end_to_end_compliant_with_consistent_orphan_rows() -> None:
    from test_lx0609_site_data_gap_fixes import _build_session, _scope_entry

    snapshot, materials = _build_session(
        source_keys=("first_course_record", "first_course_record_diagnosis"),
        rows_by_source={
            "first_course_record": (
                {
                    "document_id": "FC-CURRENT",
                    "document_title": "首次病程记录",
                    "record_time": "2026-07-02 10:00:00",
                    "case_characteristic": "反复咳嗽、喘息、气促2年，加重1周。",
                    "differential_diagnosis": "1. 肺结核：无潮热盗汗，暂不考虑。2. 肺栓塞：需完善D-二聚体排查。",
                    "record_content": "初步诊断：1、慢性阻塞性肺病伴有急性下呼吸道感染。",
                },
            ),
            "first_course_record_diagnosis": (
                {
                    "document_id": "FC-CURRENT",
                    "diagnosis_type": "初步诊断",
                    "diagnosis_main": "否",
                    "diagnosis_name": "1、慢性阻塞性肺病伴有急性下呼吸道感染,2、呼吸衰竭",
                },
                {
                    "document_id": "FC-LEGACY",
                    "diagnosis_type": "初步诊断",
                    "diagnosis_main": "是",
                    "diagnosis_name": "慢性阻塞性肺病伴有急性下呼吸道感染",
                },
            ),
        },
        scopes_by_source={
            "first_course_record": _scope_entry(status="available", can_judge_clinical_absence=True, row_count=1),
            "first_course_record_diagnosis": _scope_entry(status="available", can_judge_clinical_absence=True, row_count=2),
        },
    )
    client = _OpenAIStubClient(
        {
            "relation_state": "related",
            "rationale_code": "same_clinical_problem",
            "medical_analysis": "鉴别诊断肺结核与肺栓塞均围绕患者呼吸困难及肺部感染表现展开。",
            "evidence_id": "",
        }
    )
    execution = await evaluate_rule_077(
        snapshot=snapshot,
        materials=materials,
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=(execution.decision,),
        expected_rule_ids=("LX0609-01-02-02",),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    assert (reduced[0].final_state.value, reduced[0].reason_code) == (
        "compliant",
        "requirement_satisfied",
    )


# ---------------------------------------------------------------------------
# 4. LX0609-02-01-05：长住院多日正常病程且无外部检查检验事件时零调用合规；单条超限仍 fail-closed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rule_009_long_stay_zero_external_events_is_compliant_without_llm() -> None:
    days = [datetime(2026, 1, 1) + timedelta(days=i) for i in range(30)]
    daily_rows = [
        _course_row(f"第{i + 1}日危重查房：" + "患者神志清，生命体征监测平稳。" * 80, day.replace(hour=9).isoformat())
        for i, day in enumerate(days)
    ]
    session = _severity_session(
        rows=[{"severity": "critical", "prescribed_datetime": "2026-01-01 00:00:00"}],
        daily_rows=daily_rows,
        evaluation_as_of_date="2026-01-30",
    )
    client = _UnexpectedLLMClient()

    result, reduced = await _run_typed_009(session, client)

    assert (reduced[0].final_state.value, reduced[0].reason_code) == (
        "compliant",
        "requirement_satisfied",
    )
    assert result.llm_call_count == 0
    assert client.prompts == []
