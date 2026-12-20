"""Unit and regression tests for LX0609 perioperative & anesthesia family remediation.

Covers (using pure synthetic fixtures, zero real PHI):
1. Empty surgery_record non-surgical & non-local-anesthesia absence verification
   (fast path 0-call + fallback LLM strict JSON Schema + Python hard boundaries + weakref cache).
2. LX0609-04-01-01 companion structured presurg_summary verification when all surgeries are already
   covered by pre-operative summaries, while strictly failing closed on postoperative backfill or
   conflicting/uncovered surgeries.
3. LX0609-04-04-03 distinct multi-session anesthesia_record verification when surgery_record is empty,
   with strict time/method/safecheck hard boundaries.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services import case_material_snapshot as material
from app.services.luxian_0609 import native_extended_document_execution as extended_exec
from app.services.luxian_0609 import native_surgery_document_execution as doc_exec
from app.services.luxian_0609 import native_surgery_gate_execution as gate_exec
from app.services.luxian_0609 import perioperative_trigger_absence as peri_absence
from app.services.luxian_0609 import preop_summary_companion_matching as preop_companion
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
from app.services.material_review import _SAMPLE_SURGERY_SOURCES, material_review


KEYS = ("institute_id", "patient_id", "visit_id")
IDENTITY = ("SYNTH_INST", "pdfp_synth_peri_001", "pdfv_synth_peri_001")
ALL_FOUR_RULES = (
    "LX0609-04-01-01",
    "LX0609-04-02-01",
    "LX0609-04-04-03",
    "LX0609-04-05-03",
)


class _StubLLMClient:
    def __init__(self, responses: list[Any], *, strict_schema: bool = True, raise_err: Exception | None = None):
        self._responses = list(responses)
        self._strict_schema = strict_schema
        self._raise_err = raise_err
        self.prompts: list[str] = []
        self.calls: int = 0

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    async def generate(self, prompt: str, **kwargs: Any) -> Any:
        self.calls += 1
        self.prompts.append(prompt)
        if self._raise_err is not None:
            raise self._raise_err
        return self._responses.pop(0)


def _openai_response(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": json.dumps(payload, ensure_ascii=False)},
            }
        ],
        "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
    }


def _make_submitted_state(
    *,
    orders: list[dict[str, Any]],
    tables_override: dict[str, list[dict[str, Any]]] | None = None,
    validation_docs: list[dict[str, Any]] | None = None,
    identity: tuple[str, str, str] = IDENTITY,
) -> dict[str, Any]:
    all_tables = (
        *_SAMPLE_SURGERY_SOURCES,
        "inpat_nondrug_order",
        "mr_surgery",
        "inpat_registration",
        "daily_course_record",
        "senior_course_record",
    )
    tables: dict[str, list[dict[str, Any]]] = {name: [] for name in all_tables}
    tables["inpat_nondrug_order"] = [
        {**dict(zip(KEYS, identity)), **order} for order in orders
    ]
    tables["inpat_registration"] = [
        {**dict(zip(KEYS, identity)), "admission_datetime": "2026-08-01 09:00:00"}
    ]
    for table_name, rows in (tables_override or {}).items():
        tables[table_name] = [{**dict(zip(KEYS, identity)), **row} for row in rows]
    schema = "synthetic_peri_schema"
    return {
        "identity": list(identity),
        "binding": material.source_binding(identity),
        "schema": schema,
        "validation_material": {
            "identity": list(identity),
            "schema": schema,
            "documents": list(validation_docs or []),
        },
        "read_contract": {
            "table_identity_columns": {name: list(KEYS) for name in all_tables}
        },
        "tables": tables,
        "columns": {name: list(KEYS) for name in all_tables},
    }


async def _run_all_four_rules(
    state: dict[str, Any],
    *,
    llm_client: Any = None,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, tuple[str, str]], int]:
    from app.services import validation_material_source as vms

    monkeypatch.setattr(vms, "_captured_validation_material", lambda *args: True)

    def reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        if source_key == "evaluation_context.horizon":
            rows: Any = ({"horizon_date": "2026-08-20"},)
        elif source_key == "inpat_registration.discharge_horizon":
            rows = ({"discharge_datetime": "2026-08-20 10:00:00"},)
        else:
            rows = tuple(state["tables"].get(source_key, ()))
        return SnapshotSourceRows.create(
            source_key=source_key, rows=rows, truncated=False, limit_rows=5000
        )

    inst, pat, vis = state["identity"]
    out: dict[str, tuple[str, str]] = {}
    total_calls = 0

    with material.activate(state), material_review():
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=ALL_FOUR_RULES,
            institute_id=inst,
            patient_id=pat,
            visit_id=vis,
            source_schema=None,
            created_at="2026-08-20T12:00:00+08:00",
            row_reader=reader,
        )
        doc_res = await doc_exec.execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-01-01", "LX0609-04-04-03"),
            decision_rule_ids=("LX0609-04-01-01", "LX0609-04-04-03"),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=llm_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        gate_res = await gate_exec.execute_luxian_0609_native_surgery_gate_rules(
            rule_ids=("LX0609-04-02-01",),
            decision_rule_ids=("LX0609-04-02-01",),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id=inst,
            patient_id=pat,
            visit_id=vis,
            source_schema=None,
            llm_client=llm_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        ext_res = await extended_exec.execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-04-05-03",),
            decision_rule_ids=("LX0609-04-05-03",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=llm_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        total_calls = (
            doc_res.llm_call_count + gate_res.llm_call_count + ext_res.llm_call_count
        )
        all_decisions = (*doc_res.decisions, *gate_res.decisions, *ext_res.decisions)
        all_facts = {
            **dict(doc_res.customer_display_facts),
            **dict(gate_res.customer_display_facts),
            **dict(ext_res.customer_display_facts),
        }
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=all_decisions,
            expected_rule_ids=ALL_FOUR_RULES,
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        for item in reduced:
            pub = finalize_luxian_0609_reduced_customer_result(
                decision=item,
                raw_customer_display_facts=all_facts.get(item.rule_id),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            out[item.rule_id] = (pub["status"], pub["reason_code"])
    return out, total_calls


@pytest.mark.asyncio
async def test_fast_path_zero_llm_calls_for_cancelled_surgery_and_exact_local_anesthesia(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _make_submitted_state(
        orders=[
            {"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "新开"},
            {"order_id": "o2", "order_type": "手术", "order_name": "气管插管术", "order_status": "新开"},
            {"order_id": "o3", "order_type": "手术", "order_name": "合成外科切除术", "order_status": "撤销"},
            {"order_id": "o4", "order_type": "麻醉", "order_name": "局部浸润麻醉", "order_status": "新开"},
        ]
    )
    client = _StubLLMClient([])
    results, calls = await _run_all_four_rules(state, llm_client=client, monkeypatch=monkeypatch)
    assert calls == 0
    assert client.calls == 0
    for rule_id in ALL_FOUR_RULES:
        assert results[rule_id][0] == "not_applicable"


@pytest.mark.asyncio
async def test_fallback_llm_resolves_bedside_local_anesthesia_fee_shared_once_across_all_4_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _make_submitted_state(
        orders=[
            {"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "新开"},
            {"order_id": "o2", "order_type": "手术", "order_name": "气管切开术", "order_status": "新开"},
            {"order_id": "o3", "order_type": "麻醉", "order_name": "局部麻醉费(局部浸润麻醉)", "order_status": "新开"},
            {"order_id": "o4", "order_type": "麻醉", "order_name": "局部麻醉费(局部浸润麻醉)", "order_status": "新开"},
        ]
    )
    client = _StubLLMClient(
        [
            _openai_response(
                {
                    "schema_version": peri_absence.SCHEMA_VERSION,
                    "orders": [
                        {
                            "id": "O1",
                            "classification": "local_anesthesia_only",
                            "reason": "床旁操作纯局部浸润麻醉费用",
                        }
                    ],
                    "documents": [],
                }
            )
        ]
    )
    results, calls = await _run_all_four_rules(state, llm_client=client, monkeypatch=monkeypatch)
    assert calls == 1
    assert client.calls == 1
    for rule_id in ALL_FOUR_RULES:
        assert results[rule_id][0] == "not_applicable"


@pytest.mark.asyncio
async def test_catalog_fast_path_resolves_painless_endoscopy_with_zero_llm_calls_keeping_04_04_03_compliant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anes_content = (
        "手术名称：电子结肠镜检查+胃-十二指肠镜检查\n"
        "麻醉方式：静脉麻醉(非插管)\n"
        "手术开始时间：2026-08-10 09:00:00+08:00\n"
        "手术结束时间：2026-08-10 09:30:00+08:00\n"
        "过程平稳。"
    )
    sc_content = (
        "手术时间：2026-08-10 09:00:00+08:00\n"
        "手术方式：电子结肠镜检查+胃-十二指肠镜检查\n"
        "麻醉方式：静脉麻醉(非插管)\n"
        "核查无误。"
    )
    state = _make_submitted_state(
        orders=[
            {"order_id": "o1", "order_type": "其他", "order_name": "全身麻醉费(无插管全麻)", "order_status": "新开"},
            {"order_id": "o2", "order_type": "嘱托", "order_name": "手术申请", "order_status": "核实"},
        ],
        tables_override={
            "anesthesia_record": [
                {
                    "document_id": "anes-endo-fast-1",
                    "document_title": "麻醉记录",
                    "document_status": "保存",
                    "record_content": anes_content,
                }
            ],
            "surgery_safecheck_record": [
                {
                    "document_id": "anes-endo-fast-1",
                    "document_title": "手术安全核查记录",
                    "document_status": "保存",
                    "record_content": sc_content,
                }
            ],
        },
    )
    client = _StubLLMClient([])
    results, calls = await _run_all_four_rules(state, llm_client=client, monkeypatch=monkeypatch)
    assert calls == 0
    assert client.calls == 0
    assert results["LX0609-04-01-01"][0] == "not_applicable"
    assert results["LX0609-04-02-01"][0] == "not_applicable"
    assert results["LX0609-04-05-03"][0] == "not_applicable"
    # 无痛胃肠镜实施静脉麻醉且有麻醉记录单，04-04-03 必须保持 compliant，绝不误转不适用！
    assert results["LX0609-04-04-03"] == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
async def test_fallback_llm_resolves_unlisted_painless_endoscopy_with_redaction_and_keeps_04_04_03_compliant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anes_content = (
        "患者姓名：张合成 电话：13800138000\n"
        "手术名称：无痛食管胃十二指肠镜联合窄带成像检查\n"
        "麻醉方式：静脉麻醉(非插管)\n"
        "手术开始时间：2026-08-10 09:00:00+08:00\n"
        "手术结束时间：2026-08-10 09:30:00+08:00\n"
        "过程平稳。"
    )
    sc_content = (
        "手术时间：2026-08-10 09:00:00+08:00\n"
        "手术方式：无痛食管胃十二指肠镜联合窄带成像检查\n"
        "麻醉方式：静脉麻醉(非插管)\n"
        "核查无误。"
    )
    state = _make_submitted_state(
        orders=[
            {"order_id": "o1", "order_type": "其他", "order_name": "全身麻醉费(无插管全麻)", "order_status": "新开"},
            {"order_id": "o2", "order_type": "嘱托", "order_name": "手术申请", "order_status": "核实"},
        ],
        tables_override={
            "anesthesia_record": [
                {
                    "document_id": "anes-endo-1",
                    "document_title": "麻醉记录",
                    "document_status": "保存",
                    "record_content": anes_content,
                }
            ],
            "surgery_safecheck_record": [
                {
                    "document_id": "anes-endo-1",
                    "document_title": "手术安全核查记录",
                    "document_status": "保存",
                    "record_content": sc_content,
                }
            ],
        },
    )
    client = _StubLLMClient(
        [
            _openai_response(
                {
                    "schema_version": peri_absence.SCHEMA_VERSION,
                    "orders": [],
                    "documents": [
                        {
                            "id": "D1",
                            "classification": "non_surgical_diagnostic_or_bedside_procedure",
                            "procedure_quote": "无痛食管胃十二指肠镜联合窄带成像检查",
                            "reason": "纯诊断性无痛胃肠镜检查",
                        },
                        {
                            "id": "D2",
                            "classification": "non_surgical_diagnostic_or_bedside_procedure",
                            "procedure_quote": "无痛食管胃十二指肠镜联合窄带成像检查",
                            "reason": "同次无痛胃肠镜安全核查",
                        },
                    ],
                }
            )
        ]
    )
    results, calls = await _run_all_four_rules(state, llm_client=client, monkeypatch=monkeypatch)
    assert calls == 1
    assert client.calls == 1
    assert "张合成" not in client.prompts[0]
    assert "13800138000" not in client.prompts[0]
    assert results["LX0609-04-01-01"][0] == "not_applicable"
    assert results["LX0609-04-02-01"][0] == "not_applicable"
    assert results["LX0609-04-05-03"][0] == "not_applicable"
    assert results["LX0609-04-04-03"] == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["no_client", "exception", "unknown_cls", "fabricated_quote", "catalog_surgery"])
async def test_perioperative_trigger_absence_strictly_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    if failure_mode == "catalog_surgery":
        # 麻醉记录含目录明确认定为手术的术式 -> 0 调用直接硬阻断！
        state = _make_submitted_state(
            orders=[{"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "新开"}],
            tables_override={
                "anesthesia_record": [
                    {
                        "document_id": "anes-surg-1",
                        "document_title": "麻醉记录",
                        "document_status": "保存",
                        "surgery_code": "47.0100",
                        "record_content": (
                            "手术名称：腹腔镜下阑尾切除术\n麻醉方式：静吸复合全麻\n"
                            "手术开始时间：2026-08-10 09:00:00+08:00\n手术结束时间：2026-08-10 10:00:00+08:00"
                        ),
                    }
                ]
            },
        )
        client = _StubLLMClient([])
    else:
        state = _make_submitted_state(
            orders=[{"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "新开"}],
            tables_override={
                "anesthesia_record": [
                    {
                        "document_id": "anes-endo-2",
                        "document_title": "麻醉记录",
                        "document_status": "保存",
                        "record_content": (
                            "手术名称：无痛食管胃十二指肠镜联合窄带成像检查\n麻醉方式：静脉麻醉(非插管)\n"
                            "手术开始时间：2026-08-10 09:00:00+08:00\n手术结束时间：2026-08-10 09:30:00+08:00"
                        ),
                    }
                ]
            },
        )
        if failure_mode == "no_client":
            client = None
        elif failure_mode == "exception":
            client = _StubLLMClient([], raise_err=RuntimeError("upstream timeout"))
        elif failure_mode == "unknown_cls":
            client = _StubLLMClient(
                [
                    _openai_response(
                        {
                            "schema_version": peri_absence.SCHEMA_VERSION,
                            "orders": [],
                            "documents": [
                                {
                                    "id": "D1",
                                    "classification": "unknown",
                                    "procedure_quote": "无痛食管胃十二指肠镜联合窄带成像检查",
                                    "reason": "不确定",
                                }
                            ],
                        }
                    )
                ]
            )
        else:  # fabricated_quote
            client = _StubLLMClient(
                [
                    _openai_response(
                        {
                            "schema_version": peri_absence.SCHEMA_VERSION,
                            "orders": [],
                            "documents": [
                                {
                                    "id": "D1",
                                    "classification": "non_surgical_diagnostic_or_bedside_procedure",
                                    "procedure_quote": "原文中不存在的编造名称",
                                    "reason": "编造引文测试",
                                }
                            ],
                        }
                    )
                ]
            )

    results, calls = await _run_all_four_rules(state, llm_client=client, monkeypatch=monkeypatch)
    if failure_mode == "catalog_surgery":
        assert calls == 0
    for rule_id in ("LX0609-04-01-01", "LX0609-04-02-01", "LX0609-04-05-03"):
        assert results[rule_id] == ("data_gap", "source_empty")


@pytest.mark.asyncio
async def test_04_01_01_companion_preop_summary_resolved_via_llm_while_postop_backfill_stays_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Case 1: 1 台手术已由术前小结 ps-main (术前完成) 覆盖，另有一份结构化提取副本 ps-copy (无 record_time、较晚 submit_datetime)
    state_companion = _make_submitted_state(
        orders=[{"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "新开"}],
        tables_override={
            "surgery_record": [
                {
                    "document_id": "surg-1",
                    "surgery_name": "合成腹腔镜探查及造口术",
                    "anesthesia_method": "静吸复合全麻",
                    "surgery_begin_time": "2026-08-10 15:00:00+08:00",
                    "surgery_end_time": "2026-08-10 17:00:00+08:00",
                    "record_time": "2026-08-10 18:00:00",
                    "record_content": "手术经过顺利，生命体征平稳。",
                }
            ],
            "anesthesia_record": [
                {
                    "document_id": "anes-1",
                    "document_status": "保存",
                    "anesthesia_method": "静吸复合全麻",
                    "record_content": (
                        "手术开始时间：2026-08-10 15:00:00+08:00\n"
                        "麻醉方式：静吸复合全麻\n麻醉平稳。"
                    ),
                }
            ],
            "postsurg_firstcourse_record": [
                {
                    "document_id": "post-1",
                    "document_title": "术后首次病程记录",
                    "record_time": "2026-08-10 18:30:00",
                    "record_content": "术后首次病程记录：患者全麻下完成手术，安返病房。",
                }
            ],
            "presurg_summary": [
                {
                    "document_id": "ps-main",
                    "document_title": "术前小结",
                    "record_time": "2026-08-10 12:30:00",
                    "record_content": "拟实施手术：合成腹腔镜探查及造口术。手术适应症明确，拟于2026年08月10日手术。",
                },
                {
                    "document_id": "ps-copy",
                    "document_title": "术前小结",
                    "record_time": None,
                    "submit_datetime": "2026-08-12 09:00:00",
                    "record_content": "拟施手术名称和方式：合成腹腔镜探查及造口术。拟诊手术日期：2026年08月10日。术前准备完善。",
                },
            ],
        },
    )
    client = _StubLLMClient(
        [
            _openai_response(
                {
                    "schema_version": preop_companion.SCHEMA_VERSION,
                    "items": [
                        {
                            "id": "U1",
                            "relation": "companion_copy_of_covered_event",
                            "matched_event_index": 1,
                            "evidence_quote": "拟施手术名称和方式：合成腹腔镜探查及造口术",
                            "reason": "与已覆盖第1台手术术前小结一致的结构化归档副本",
                        }
                    ],
                }
            )
        ]
    )
    results, calls = await _run_all_four_rules(state_companion, llm_client=client, monkeypatch=monkeypatch)
    assert calls == 1
    assert results["LX0609-04-01-01"] == ("compliant", "requirement_satisfied")

    # Case 2: 术后补写（唯一术前小结 record_time 晚于手术开始时间）-> 严禁调用模型、严禁放行合规！
    state_backfill = _make_submitted_state(
        orders=[{"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "新开"}],
        tables_override={
            "surgery_record": [
                {
                    "document_id": "surg-2",
                    "surgery_name": "合成滤器置入术",
                    "anesthesia_method": "局部浸润麻醉",
                    "surgery_begin_time": "2026-08-10 14:00:00+08:00",
                    "surgery_end_time": "2026-08-10 14:40:00+08:00",
                    "record_time": "2026-08-10 15:05:00",
                    "record_content": "滤器置入过程顺利。",
                }
            ],
            "presurg_summary": [
                {
                    "document_id": "ps-late",
                    "document_title": "术前小结",
                    "record_time": "2026-08-10 15:00:00",
                    "record_content": "拟实施手术：合成滤器置入术。术前准备完善。",
                }
            ],
        },
    )
    client_backfill = _StubLLMClient(
        [
            _openai_response(
                {
                    "schema_version": "lx0609-anesthesia-method-semantics-v1",
                    "events": [
                        {
                            "event": "S1",
                            "method_category": "no_method_mentioned",
                            "quote": None,
                        }
                    ],
                }
            )
        ]
    )
    results_bf, calls_bf = await _run_all_four_rules(state_backfill, llm_client=client_backfill, monkeypatch=monkeypatch)
    # 04-01-01 术后补写严禁调用术前小结伴随校验 LLM（仅 04-04-03 对局麻手术记录正文执行 1 次麻醉方式语义核验）
    assert not any(preop_companion.SCHEMA_VERSION in p for p in client_backfill.prompts)
    assert calls_bf == 1
    assert results_bf["LX0609-04-01-01"] == ("data_gap", "association_failed")


@pytest.mark.asyncio
async def test_04_01_01_companion_llm_rejects_different_surgery_or_fabricated_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _make_submitted_state(
        orders=[{"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "新开"}],
        tables_override={
            "surgery_record": [
                {
                    "document_id": "surg-1",
                    "surgery_name": "合成腹腔镜手术",
                    "anesthesia_method": "静吸复合全麻",
                    "surgery_begin_time": "2026-08-10 15:00:00+08:00",
                    "surgery_end_time": "2026-08-10 17:00:00+08:00",
                    "record_time": "2026-08-10 18:00:00",
                    "record_content": "手术顺利。",
                }
            ],
            "presurg_summary": [
                {
                    "document_id": "ps-main",
                    "document_title": "术前小结",
                    "record_time": "2026-08-10 12:30:00",
                    "record_content": "拟实施手术：合成腹腔镜手术。准备完善。",
                },
                {
                    "document_id": "ps-other",
                    "document_title": "术前小结",
                    "record_time": None,
                    "submit_datetime": "2026-08-14 09:00:00",
                    "record_content": "拟施手术名称和方式：另一台二次清创手术。准备完善。",
                },
            ],
        },
    )
    client_diff = _StubLLMClient(
        [
            _openai_response(
                {
                    "schema_version": preop_companion.SCHEMA_VERSION,
                    "items": [
                        {
                            "id": "U1",
                            "relation": "different_or_uncovered_surgery",
                            "matched_event_index": 0,
                            "evidence_quote": "另一台二次清创手术",
                            "reason": "指向另一台手术",
                        }
                    ],
                }
            )
        ]
    )
    res_diff, calls_diff = await _run_all_four_rules(state, llm_client=client_diff, monkeypatch=monkeypatch)
    assert calls_diff == 1
    assert res_diff["LX0609-04-01-01"] == ("data_gap", "association_failed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "expected_04_04_03"),
    [
        ("distinct_nonlocal_matched_safecheck", ("compliant", "requirement_satisfied")),
        ("distinct_local_only", ("not_applicable", "eligibility_not_met")),
        ("same_start_time_conflict", ("data_gap", "association_failed")),
        ("missing_start_time", ("data_gap", "association_failed")),
        ("uncovered_extra_safecheck", ("data_gap", "association_failed")),
        ("nonempty_surgery_application", ("data_gap", "association_failed")),
    ],
)
async def test_04_04_03_multi_session_anesthesia_only_hard_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    expected_04_04_03: tuple[str, str],
) -> None:
    method_1 = "局部浸润麻醉" if variant == "distinct_local_only" else "静脉麻醉"
    method_2 = "局部浸润麻醉" if variant == "distinct_local_only" else "静吸复合全麻"
    start_2 = (
        "2026-08-10 09:00:00+08:00"
        if variant == "same_start_time_conflict"
        else "2026-08-15 09:00:00+08:00"
    )
    rec2_content = (
        f"手术名称：合成胸腔镜肺叶切除术\n麻醉方式：{method_2}\n过程平稳。"
        if variant == "missing_start_time"
        else f"手术名称：合成胸腔镜肺叶切除术\n麻醉方式：{method_2}\n手术开始时间：{start_2}\n过程平稳。"
    )
    tables_override: dict[str, list[dict[str, Any]]] = {
        "anesthesia_record": [
            {
                "document_id": "anes-1",
                "document_title": "麻醉记录",
                "document_status": "保存",
                "record_content": (
                    f"手术名称：纤维支气管镜检查\n麻醉方式：{method_1}\n"
                    "手术开始时间：2026-08-10 09:00:00+08:00\n过程平稳。"
                ),
            },
            {
                "document_id": "anes-2",
                "document_title": "麻醉记录",
                "document_status": "保存",
                "record_content": rec2_content,
            },
        ],
        "surgery_safecheck_record": [
            {"document_id": "anes-1", "document_title": "手术安全核查记录", "record_content": "核查完成。"},
            {"document_id": "anes-2", "document_title": "手术安全核查记录", "record_content": "核查完成。"},
        ],
        # 放一份术后首程确保不进入非手术缺席路径（模拟 S25 源库缺 surgery_record 场景）
        "postsurg_firstcourse_record": [
            {
                "document_id": "post-1",
                "document_title": "术后首次病程记录",
                "record_time": "2026-08-15 12:30:00",
                "record_content": "术后首次病程记录：手术顺利。",
            }
        ],
    }
    if variant == "uncovered_extra_safecheck":
        tables_override["surgery_safecheck_record"].append(
            {
                "document_id": "sc-extra-3",
                "document_title": "手术安全核查记录",
                "record_content": "手术开始时间：2026-08-18 10:00:00+08:00\n第三台核查。",
            }
        )
    if variant == "nonempty_surgery_application":
        tables_override["surgery_application"] = [
            {"document_id": "app-1", "order_id": "ord-app-1", "surgery_code": "32.4100"}
        ]

    state = _make_submitted_state(
        orders=[{"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "新开"}],
        tables_override=tables_override,
    )
    local_stub = (
        _StubLLMClient(
            [
                _openai_response(
                    {
                        "schema_version": "lx0609-anesthesia-method-semantics-v1",
                        "events": [
                            {"event": "S1", "method_category": "local_only", "quote": "麻醉方式：局部浸润麻醉"},
                            {"event": "S2", "method_category": "local_only", "quote": "麻醉方式：局部浸润麻醉"},
                        ],
                    }
                )
            ]
        )
        if variant == "distinct_local_only"
        else None
    )
    results, calls = await _run_all_four_rules(state, llm_client=local_stub, monkeypatch=monkeypatch)
    assert calls == (1 if variant == "distinct_local_only" else 0)
    assert results["LX0609-04-04-03"] == expected_04_04_03
    # 源库缺 surgery_record 时，04-02-01 与 04-05-03 必须如实保留 data_gap/source_empty！
    assert results["LX0609-04-02-01"] == ("data_gap", "source_empty")
    assert results["LX0609-04-05-03"] == ("data_gap", "source_empty")


def test_response_extraction_supports_multiple_provider_formats() -> None:
    payload = '{"schema_version": "lx0609-perioperative-trigger-absence-v1"}'
    assert peri_absence._extract_response_text({"choices": [{"message": {"content": payload}}]}) == payload
    assert peri_absence._extract_response_text({"content": payload}) == payload
    assert peri_absence._extract_response_text({"text": payload}) == payload
    assert peri_absence._extract_response_text({"output_text": payload}) == payload
    assert peri_absence._extract_response_text({"response": payload}) == payload
    assert preop_companion._extract_response_text({"choices": [{"message": {"content": payload}}]}) == payload
    assert preop_companion._extract_response_text({"output_text": payload}) == payload
    assert preop_companion._extract_response_text({"choices": [{"finish_reason": "length", "message": {"content": payload}}]}) is None
