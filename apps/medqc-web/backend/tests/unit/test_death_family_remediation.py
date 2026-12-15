"""LX0609 死亡病历族（09-02-01 / 04-02-06 / 04-02-08 / 04-02-09）修复与回归测试。

覆盖：
1. 普通出院记录含死亡风险告知/APACHEⅡ死亡风险系数时的兜底 LLM 语义核验与原文 quote 硬边界；
2. 客户提交副本中 inpat_registration 为完整空表、但同次住院入院记录与出院记录完整一致时的结构化快路径；
3. 反例 fail-closed（显式死亡转归、真实院内死亡叙述、伪造引文、无模型、模型异常、空终末文书、缺死亡讨论、登记表截断/不可用、自动取材 live 模式）。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

import pytest

from app.services import case_material_snapshot as snapshot_context
from app.services.luxian_0609.affirmative_applicability_evidence import (
    inspect_ordinary_discharge_refs,
    ordinary_discharge_refs,
)
from app.services.luxian_0609.applicability_receipt import build_applicability_receipt
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot import SourceCompleteness
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document.death_fallback_semantics import (
    verify_ordinary_alive_discharge_semantics,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY,
    SnapshotSourceRows,
)
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.material_review import material_review

DEATH_RULES = (
    "LX0609-09-02-01",
    "LX0609-04-02-06",
    "LX0609-04-02-08",
    "LX0609-04-02-09",
)


class _StubLlmClient:
    def __init__(self, responses: Sequence[Any], *, strict_schema: bool = True) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []
        self.kwargs_list: list[dict[str, Any]] = []
        self._strict_schema = strict_schema

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    async def generate(self, prompt: str, **kwargs: Any) -> Any:
        self.prompts.append(prompt)
        self.kwargs_list.append(dict(kwargs))
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _submitted_material_state(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    live_auto: bool = False,
) -> dict[str, Any]:
    identity = ["INST-SYN", "pdfp_synthetic_001", "pdfv_synthetic_001"]
    schema = "pdfmat_012345abcdef"
    all_tables = {
        "inpat_registration": [],
        "admission_record": [],
        "discharge_record": [],
        "death_record": [],
        "death_discussion": [],
        **{k: list(v) for k, v in tables.items()},
    }
    cols = {
        "inpat_registration": ["institute_id", "patient_id", "visit_id", "sex", "age"],
        "admission_record": [
            "institute_id",
            "patient_id",
            "visit_id",
            "document_id",
            "document_title",
            "admission_datetime",
            "record_content",
        ],
        "discharge_record": [
            "institute_id",
            "patient_id",
            "visit_id",
            "document_id",
            "document_title",
            "discharge_time",
            "discharge_condition",
            "condition_transform",
            "discharge_order",
            "record_content",
        ],
        "death_record": [
            "institute_id",
            "patient_id",
            "visit_id",
            "document_id",
            "document_title",
            "death_datetime",
            "record_time",
            "record_content",
        ],
        "death_discussion": [
            "institute_id",
            "patient_id",
            "visit_id",
            "document_id",
            "document_title",
            "record_time",
            "record_content",
        ],
    }
    state: dict[str, Any] = {
        "schema": schema,
        "identity": identity,
        "binding": snapshot_context.source_binding(tuple(identity)),
        "columns": cols,
        "read_contract": {
            "table_identity_columns": {
                key: ["institute_id", "patient_id", "visit_id"] for key in cols
            }
        },
        "tables": all_tables,
        "validation_material": {
            "identity": identity,
            "schema": schema,
            "documents": [],
        },
    }
    if live_auto:
        state["automatic_material"] = {"protocol": "cdm-auto-v1", "sources": {}}
    return state


def _make_reader(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    truncated: Sequence[str] = (),
):
    truncated_set = set(truncated)

    def reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        rows = tuple(tables.get(source_key, ()))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=source_key in truncated_set,
            limit_rows=100,
        )

    return reader


async def _run_death_rules(
    *,
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    llm_client: Any = None,
    created_at: str = "2026-09-25T10:00:00+08:00",
    horizon_discharge_dt: str | None = "2026-09-17 09:00:00",
    truncated: Sequence[str] = (),
):
    from app.services.luxian_0609.evaluation_horizon import (
        build_record_evaluation_horizon_snapshot,
    )

    state = _submitted_material_state(tables)
    effective_rows = dict(state["tables"])
    horizon_snapshot = None
    if horizon_discharge_dt is not None:
        effective_rows[CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY] = [
            {"discharge_datetime": horizon_discharge_dt}
        ]
        horizon_snapshot = build_record_evaluation_horizon_snapshot(
            [
                {
                    "record_id": "REC-SYN",
                    "institute_id": "INST-SYN",
                    "patient_id": "pdfp_synthetic_001",
                    "visit_id": "pdfv_synthetic_001",
                    "scope": "final",
                    "admission_datetime": (
                        (tables.get("admission_record") or [{}])[0].get("admission_datetime")
                        or "2026-06-01 08:00:00"
                    ),
                    "discharge_datetime": horizon_discharge_dt,
                }
            ],
            task_frozen_date=created_at[:10],
        )[0]
    reader = _make_reader(effective_rows, truncated=truncated)
    with snapshot_context.activate(state), material_review():
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=DEATH_RULES,
            institute_id="INST-SYN",
            patient_id="pdfp_synthetic_001",
            visit_id="pdfv_synthetic_001",
            source_schema=state["schema"],
            created_at=created_at,
            evaluation_horizon_snapshot=horizon_snapshot,
            row_reader=reader,
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=DEATH_RULES,
            decision_rule_ids=DEATH_RULES,
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=llm_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=DEATH_RULES,
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        published = {}
        receipts = {}
        facts_map = dict(execution.customer_display_facts)
        for item in reduced:
            published[item.rule_id] = finalize_luxian_0609_reduced_customer_result(
                decision=item,
                raw_customer_display_facts=facts_map.get(item.rule_id),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            if item.final_state.value == "not_applicable":
                receipts[item.rule_id] = build_applicability_receipt(
                    decision=item,
                    snapshot=session.snapshot,
                    materials=session.materials,
                )
    return execution, reduced, published, receipts


# ---------------------------------------------------------------------------
# 1. Fallback LLM 语义核验单元测试（脱敏、多响应格式、quote 硬边界、fail-closed）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_factory",
    [
        lambda payload: {
            "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 25, "total_tokens": 145},
        },
        lambda payload: {"content": json.dumps(payload, ensure_ascii=False)},
        lambda payload: {"text": f"```json\n{json.dumps(payload, ensure_ascii=False)}\n```"},
        lambda payload: {"output_text": json.dumps(payload, ensure_ascii=False)},
        lambda payload: {"response": json.dumps(payload, ensure_ascii=False)},
    ],
    ids=["openai_choices", "content", "text_fenced", "output_text", "response"],
)
async def test_fallback_llm_verifies_alive_discharge_across_response_formats_and_redacts_phi(
    response_factory,
):
    quote = "家属要求自动出院，请示上级医师及签《自动出院书》后办理出院"
    row = {
        "document_title": "出院记录",
        "condition_transform": "好转",
        "discharge_condition": "神志浅昏迷，生命体征平稳。",
        "discharge_order": "建议院外继续治疗，随访方式：电话随访。",
        "record_content": (
            "姓名：张三 电话：13800138000 身份证号：510521198001011234。"
            "目前患者病情危重，随时有死亡可能，" + quote + "。"
        ),
    }
    client = _StubLlmClient(
        [response_factory({"status": "alive_discharge", "evidence_quote": quote})]
    )
    outcome = await verify_ordinary_alive_discharge_semantics(
        discharge_row=row, llm_client=client
    )
    assert outcome.verified is True
    assert outcome.status == "alive_discharge"
    assert outcome.evidence_quote == quote
    assert outcome.llm_call_count == 1
    assert len(client.prompts) == 1
    assert "张三" not in client.prompts[0]
    assert "13800138000" not in client.prompts[0]
    assert "510521198001011234" not in client.prompts[0]
    assert "response_format" in client.kwargs_list[0]
    assert client.kwargs_list[0]["response_format"]["json_schema"]["strict"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fallback_llm_rejects_explicit_death_outcome_without_calling_model():
    client = _StubLlmClient([])
    for bad in ({"condition_transform": "死亡"}, {"discharge_condition": "死亡出院"}):
        row = {
            "document_title": "出院记录",
            "discharge_condition": "好转",
            "discharge_order": "门诊随访",
            "record_content": "患者病情变化。",
            **bad,
        }
        outcome = await verify_ordinary_alive_discharge_semantics(
            discharge_row=row, llm_client=client
        )
        assert outcome.verified is False
        assert outcome.status == "death_or_terminal"
        assert outcome.llm_call_count == 0
    assert client.prompts == []


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected_status"),
    [
        ({"content": json.dumps({"status": "death_or_terminal", "evidence_quote": "经抢救无效死亡"})}, "death_or_terminal"),
        ({"content": json.dumps({"status": "unknown", "evidence_quote": ""})}, "unknown"),
        ({"content": json.dumps({"status": "alive_discharge", "evidence_quote": "原文中并不存在的伪造句子"})}, "unresolved"),
        ({"content": json.dumps({"status": "alive_discharge", "evidence_quote": "好"})}, "unresolved"),
        ({"content": "not-json-at-all"}, "unresolved"),
        ({"content": json.dumps({"status": "invalid_enum", "evidence_quote": "生命体征平稳"})}, "unresolved"),
        (RuntimeError("upstream timeout"), "unresolved"),
    ],
    ids=[
        "death_or_terminal",
        "unknown",
        "ungrounded_quote",
        "quote_too_short",
        "malformed_json",
        "invalid_enum",
        "llm_runtime_error",
    ],
)
async def test_fallback_llm_fail_closed_controls(response, expected_status):
    row = {
        "document_title": "出院记录",
        "condition_transform": "好转",
        "discharge_condition": "生命体征平稳",
        "discharge_order": "门诊随访",
        "record_content": "入院评估APACHEⅡ评分20分，死亡风险系数29.37%。经抢救无效死亡？",
    }
    client = _StubLlmClient([response])
    outcome = await verify_ordinary_alive_discharge_semantics(
        discharge_row=row, llm_client=client
    )
    assert outcome.verified is False
    assert outcome.status == expected_status
    assert outcome.llm_call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fallback_llm_none_client_and_budget_error_propagation():
    from app.services.llm_context_contract import CONTEXT_FAILURE_REASON_CODES

    class _FakeBudgetExceeded(RuntimeError):
        code = next(iter(CONTEXT_FAILURE_REASON_CODES))

    row = {
        "document_title": "出院记录",
        "discharge_condition": "生命体征平稳",
        "discharge_order": "门诊随访",
        "record_content": "APACHEⅡ评分20分，死亡风险系数35.17%。",
    }
    none_outcome = await verify_ordinary_alive_discharge_semantics(
        discharge_row=row, llm_client=None
    )
    assert none_outcome.verified is False
    assert none_outcome.llm_call_count == 0

    budget_client = _StubLlmClient([_FakeBudgetExceeded("budget exhausted")])
    with pytest.raises(_FakeBudgetExceeded):
        await verify_ordinary_alive_discharge_semantics(
            discharge_row=row, llm_client=budget_client
        )


# ---------------------------------------------------------------------------
# 2. inspect_ordinary_discharge_refs 结构化边界（空登记表、死亡转归、截断/live 反例）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("variant", "expected_refs", "expected_needs_llm"),
    [
        ("empty_reg_ok", ("d", "a"), False),
        ("empty_reg_death_mention", ("d", "a"), True),
        ("empty_reg_live_auto", (), False),
        ("empty_reg_truncated_obs", (), False),
        ("empty_reg_unavailable_obs", (), False),
        ("empty_reg_missing_dis_doc_id", (), False),
        ("duplicate_reg", (), False),
        ("explicit_death_transform", (), False),
    ],
)
def test_inspect_ordinary_discharge_refs_boundaries(
    variant, expected_refs, expected_needs_llm
):
    admission = {
        "document_id": "ADM-1",
        "admission_datetime": "2026-09-10 11:58:26",
        "record_content": "入院记录正文。",
    }
    discharge = {
        "document_id": "" if variant == "empty_reg_missing_dis_doc_id" else "DIS-1",
        "document_title": "出院记录",
        "condition_transform": "死亡" if variant == "explicit_death_transform" else "治愈",
        "discharge_time": "2026-09-17 09:09:06",
        "admission_date": "2026-09-10",
        "discharge_date": "2026-09-17",
        "discharge_condition": "患者一般情况好，生命体征平稳。",
        "discharge_order": "门诊随访3月，若有不适及时就诊。",
        "record_content": (
            "APACHEⅡ评分20分，死亡风险系数29.37%。经治疗后治愈出院，嘱门诊随访。"
            if variant == "empty_reg_death_mention"
            else "患者经规范治疗后症状消失，切口愈合良好，今日治愈出院，嘱门诊随访。"
        ),
    }
    regs = [("r1", {}), ("r2", {})] if variant == "duplicate_reg" else []
    state = _submitted_material_state(
        {
            "inpat_registration": [r for _, r in regs],
            "admission_record": [admission],
            "discharge_record": [discharge],
        },
        live_auto=(variant == "empty_reg_live_auto"),
    )
    reg_obs_state = (
        QueryStatus.UNAVAILABLE
        if variant == "empty_reg_unavailable_obs"
        else QueryStatus.EMPTY
    )
    reg_obs_comp = (
        SourceCompleteness.TRUNCATED
        if variant == "empty_reg_truncated_obs"
        else SourceCompleteness.COMPLETE
    )
    snapshot = SimpleNamespace(
        created_at="2026-09-25 10:00:00",
        observations=(
            SimpleNamespace(
                source_key="inpat_registration",
                query_state=reg_obs_state,
                completeness=reg_obs_comp,
            ),
        ),
    )
    docs = {
        "inpat_registration": regs,
        "admission_record": [("a", admission)],
        "discharge_record": [("d", discharge)],
    }
    store = SimpleNamespace(
        document_rows=lambda key, snapshot: docs[key],
        scope=lambda key: None,
    )
    with snapshot_context.activate(state), material_review():
        check = inspect_ordinary_discharge_refs(snapshot, store)
        compat = ordinary_discharge_refs(snapshot, store)
    assert check.refs == expected_refs
    assert check.needs_alive_semantics is expected_needs_llm
    assert compat == (() if expected_needs_llm else expected_refs)


# ---------------------------------------------------------------------------
# 3. 端到端四条死亡规则执行 + bind_and_reduce + receipt 回归
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_e2e_risk_warning_discharge_uses_single_fallback_llm_for_all_four_death_rules():
    quote = "目前患者病情危重，随时有死亡可能，家属要求自动出院"
    tables = {
        "inpat_registration": [{}],
        "admission_record": [
            {
                "document_id": "ADM-08",
                "document_title": "入院记录",
                "admission_datetime": "2026-06-28 17:44:38",
                "record_content": "入院记录正文。",
            }
        ],
        "discharge_record": [
            {
                "document_id": "DIS-08",
                "document_title": "出院记录",
                "condition_transform": "好转",
                "discharge_time": "2026-07-22 22:40:00",
                "admission_date": "2026-06-28",
                "discharge_date": "2026-07-22",
                "discharge_condition": "患者生命体征稳定，呈浅昏迷状态。",
                "discharge_order": "院外继续治疗。随访方式：电话随访。",
                "record_content": f"经积极治疗，{quote}，请示上级医师及签《自动出院书》后办理出院。",
            }
        ],
    }
    client = _StubLlmClient(
        [
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"status": "alive_discharge", "evidence_quote": quote},
                                ensure_ascii=False,
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230},
            }
        ]
    )
    execution, reduced, published, receipts = await _run_death_rules(
        tables=tables,
        llm_client=client,
        horizon_discharge_dt="2026-07-22 22:40:00",
    )
    assert execution.llm_call_count == 1
    assert execution.total_tokens == 230
    assert len(client.prompts) == 1
    for rule_id in DEATH_RULES:
        assert published[rule_id]["status"] == "not_applicable"
        assert published[rule_id]["reason_code"] == "trigger_absent_complete"
        assert receipts[rule_id]["affirmative_applicability"] is True

    # 反例：无 LLM 时必须 fail-closed 保留 data_gap
    exec_nollm, _, pub_nollm, _ = await _run_death_rules(
        tables=tables,
        llm_client=None,
        horizon_discharge_dt="2026-07-22 22:40:00",
    )
    assert exec_nollm.llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert pub_nollm[rule_id]["status"] == "data_gap"
        assert pub_nollm[rule_id]["reason_code"] == "source_readiness_unproven"

    # 反例：LLM 判定为真实院内死亡时必须 fail-closed 保留 data_gap
    death_client = _StubLlmClient(
        [
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"status": "death_or_terminal", "evidence_quote": "死亡"},
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            }
        ]
    )
    exec_death, _, pub_death, _ = await _run_death_rules(
        tables=tables,
        llm_client=death_client,
        horizon_discharge_dt="2026-07-22 22:40:00",
    )
    assert exec_death.llm_call_count == 1
    for rule_id in DEATH_RULES:
        assert pub_death[rule_id]["status"] == "data_gap"
        assert pub_death[rule_id]["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_e2e_empty_inpat_registration_ordinary_discharge_fast_path_zero_llm():
    tables = {
        "inpat_registration": [],
        "admission_record": [
            {
                "document_id": "ADM-23",
                "document_title": "入院记录",
                "admission_datetime": "2026-09-10 11:58:26",
                "record_content": "患者因右下腹疼痛入院。",
            }
        ],
        "discharge_record": [
            {
                "document_id": "DIS-23",
                "document_title": "出院记录",
                "condition_transform": "治愈",
                "discharge_time": "2026-09-17 09:09:06",
                "admission_date": "2026-09-10",
                "discharge_date": "2026-09-17",
                "discharge_condition": "患者一般情况好，生命体征平稳，切口愈合佳。",
                "discharge_order": "1、出院后全休1周；2、术后9天拆线；3、门诊随访3月。",
                "record_content": "患者住院行手术治疗后恢复顺利，病情治愈，今日办理出院，嘱门诊随访。",
            }
        ],
    }
    client = _StubLlmClient([])
    execution, reduced, published, receipts = await _run_death_rules(
        tables=tables,
        llm_client=client,
        horizon_discharge_dt="2026-09-17 09:09:06",
    )
    assert execution.llm_call_count == 0
    assert client.prompts == []
    for rule_id in DEATH_RULES:
        assert published[rule_id]["status"] == "not_applicable"
        assert published[rule_id]["reason_code"] == "trigger_absent_complete"
        assert receipts[rule_id]["affirmative_applicability"] is True
        depended = {
            c["source_key"] for c in receipts[rule_id]["source_checks"] if c["depended_on"]
        }
        assert depended == {"admission_record", "discharge_record"}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_e2e_genuine_data_gaps_preserved_for_missing_terminal_and_missing_discussion():
    # 1) 缺少出院记录与死亡记录（无终末文书）-> 四条规则必须如实保持 data_gap，0 LLM 调用
    client = _StubLlmClient([])
    exec_s24, _, pub_s24, _ = await _run_death_rules(
        tables={
            "inpat_registration": [{}],
            "admission_record": [
                {
                    "document_id": "ADM-24",
                    "document_title": "入院记录",
                    "admission_datetime": "2026-08-31 20:50:55",
                    "record_content": "患者因左腕外伤入院。",
                }
            ],
        },
        llm_client=client,
        horizon_discharge_dt=None,
    )
    assert exec_s24.llm_call_count == 0
    for rule_id in ("LX0609-09-02-01", "LX0609-04-02-06", "LX0609-04-02-08"):
        assert pub_s24[rule_id]["status"] == "data_gap"
        assert pub_s24[rule_id]["reason_code"] == "source_readiness_unproven"
    assert pub_s24["LX0609-04-02-09"]["status"] == "data_gap"
    assert pub_s24["LX0609-04-02-09"]["reason_code"] == "source_empty"

    # 2) 确认死亡病例但副本缺死亡病例讨论记录 -> 04-02-06/08/09 合规，09-02-01 如实保持 data_gap(source_empty)
    exec_death, _, pub_death, _ = await _run_death_rules(
        tables={
            "inpat_registration": [{}],
            "admission_record": [
                {
                    "document_id": "ADM-02",
                    "document_title": "入院记录",
                    "admission_datetime": "2026-07-02 09:28:59",
                    "record_content": "入院记录正文。",
                }
            ],
            "death_record": [
                {
                    "document_id": "DEATH-02",
                    "document_title": "死亡记录",
                    "death_datetime": "2026-07-29 14:34:00+08:00",
                    "record_time": "2026-07-29 17:03:49",
                    "record_content": "死亡时间：2026年07月29日 14:34，经抢救无效宣告临床死亡。",
                }
            ],
        },
        llm_client=client,
        horizon_discharge_dt="2026-07-29 14:34:00",
    )
    assert exec_death.llm_call_count == 0
    assert pub_death["LX0609-04-02-06"]["status"] == "compliant"
    assert pub_death["LX0609-04-02-08"]["status"] == "compliant"
    assert pub_death["LX0609-04-02-09"]["status"] == "compliant"
    assert pub_death["LX0609-09-02-01"]["status"] == "data_gap"
    assert pub_death["LX0609-09-02-01"]["reason_code"] == "source_empty"
    assert client.prompts == []

    # 3) 若存在死亡病例讨论记录，即使有普通出院记录且无死亡记录，也不得排除死亡规则（0 LLM 调用）
    exec_disc, _, pub_disc, _ = await _run_death_rules(
        tables={
            "inpat_registration": [{}],
            "admission_record": [
                {
                    "document_id": "ADM-DISC",
                    "document_title": "入院记录",
                    "admission_datetime": "2026-09-10 10:00:00",
                    "record_content": "入院记录正文。",
                }
            ],
            "discharge_record": [
                {
                    "document_id": "DIS-DISC",
                    "document_title": "出院记录",
                    "condition_transform": "好转",
                    "discharge_time": "2026-09-17 09:00:00",
                    "discharge_condition": "好转出院",
                    "discharge_order": "门诊随访",
                    "record_content": "住院期间随时有死亡可能，家属要求出院。",
                }
            ],
            "death_discussion": [
                {
                    "document_id": "DD-1",
                    "document_title": "死亡病例讨论记录",
                    "record_time": "2026-09-19 10:00:00",
                    "record_content": "死亡病例讨论内容。",
                }
            ],
        },
        llm_client=client,
        horizon_discharge_dt="2026-09-17 09:00:00",
    )
    assert exec_disc.llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert pub_disc[rule_id]["status"] == "data_gap"
        assert pub_disc[rule_id]["reason_code"] == "source_empty"
    assert client.prompts == []
