"""MEDQC-747-P0-FIX-01-R2-SUPPLEMENT-01 永久回归测试：
LX0609-12-01-01 正式执行路径、双读取入口、只读 Spy 真实消费与场景 A–I 端到端反事实验证。

严格纪律：
- 全程走真实正式执行链路：
  build_luxian_0609_evidence_read_session
  → execute_luxian_0609_native_course_quality_rules
  → bind_and_reduce_luxian_0609_rule_decisions
  → aggregate_luxian_0609_results (CANONICAL_RESULT_DELIVERY_MODE)
  → luxian_0609_customer_result_contract_holds
- 只读 Spy 仅记录真实函数调用顺序与实际输入摘要，绝不替换正式比较函数 `_rule_016_copy_coverage` 的判定结果；
- 零真实患者数据、零生产库连接、零真实外部模型调用。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services.luxian_0609 import native_course_quality_execution as ncqe
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_material import Luxian0609EvidenceMaterialStore
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.llm_section_locator import (
    clear_section_locator_cache,
    section_locator_session,
)
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
from app.services.luxian_0609.canonical_result_finalizer import (
    luxian_0609_customer_result_contract_holds,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.luxian_0609_result_schema import _executor_type as schema_executor_type
from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
from app.services.material_review import material_review

RULE_12_01_01 = "LX0609-12-01-01"
SYN_HPI_BASE = (
    "患者3天前受凉后出现咳嗽咳黄痰伴发热，最高体温38.6℃，无胸痛咯血，今门诊拟社区获得性肺炎收入院。"
)
SYN_FC_DIFF = (
    "1.老年男性，急性起病，病程3天。2.主要表现为咳嗽咳痰伴发热。3.查体右下肺可闻及湿啰音，胸部CT示右下肺斑片影。"
)


class _SpyFakeLLM:
    """确定性可控模型替身：按调用顺序返回预设 JSON 或抛出指定传输异常。"""

    def __init__(self, responses: Sequence[Any], *, model_name: str = "r2-supp-stub-model") -> None:
        self._responses = list(responses)
        self.model = model_name
        self.calls: list[dict[str, Any]] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        idx = len(self.calls)
        self.calls.append({"index": idx, "prompt_len": len(prompt), "model": self.model})
        if idx >= len(self._responses):
            raise AssertionError(f"Unexpected extra LLM call #{idx + 1}")
        item = self._responses[idx]
        if isinstance(item, Exception):
            raise item
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 48, "total_tokens": 168},
        }


def _cdm_auto_scope(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": "available" if rows else "empty_unconfirmed",
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": len(rows),
        "publication": {"status": "metadata_unavailable", "rows": {}},
    }


def _build_session(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    institute_id: str = "SYN-INST",
    patient_id: str = "SYN-PAT-SUPP",
    visit_id: str = "SYN-VIS-SUPP",
):
    def _row_reader(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        rows = tuple(dict(r) for r in tables.get(key, ()))
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=_cdm_auto_scope(rows),
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=(RULE_12_01_01,),
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=visit_id,
        source_schema="cdm",
        created_at="2026-12-20 12:00:00",
        evaluation_as_of_date="2026-12-20",
        evaluation_horizon_policy="authoritative_discharge",
        row_reader=_row_reader,
    )


async def _run_e2e_12_01_01_with_spy(
    monkeypatch: pytest.MonkeyPatch,
    *,
    adm_row: Mapping[str, Any],
    fc_row: Mapping[str, Any],
    llm_client: Any,
    institute_id: str = "SYN-INST",
    patient_id: str = "SYN-PAT-SUPP",
    visit_id: str = "SYN-VIS-SUPP",
    session_cache_enabled: bool = False,
) -> dict[str, Any]:
    """端到端运行正式 12-01-01 链路，并用只读 Spy 记录真实读取入口与比较调用。"""
    session = _build_session(
        {"admission_record": [adm_row], "first_course_record": [fc_row]},
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=visit_id,
    )

    trace_events: list[dict[str, Any]] = []
    copy_calls: list[dict[str, Any]] = []

    orig_rows = Luxian0609EvidenceMaterialStore.rows
    orig_doc_rows = Luxian0609EvidenceMaterialStore.document_rows
    orig_copy_coverage = ncqe._rule_016_copy_coverage

    def _spy_rows(self, source_key: str):
        out = orig_rows(self, source_key)
        trace_events.append(
            {
                "entrypoint": "materials.rows",
                "source_key": source_key,
                "row_count": len(out),
                "has_struct_hpi": any(bool((r.get("history_of_present_illness") or "").strip()) for r in out),
                "has_struct_cc": any(bool((r.get("case_characteristic") or "").strip()) for r in out),
            }
        )
        return out

    def _spy_doc_rows(self, source_key: str, *, snapshot: Any = None):
        out = orig_doc_rows(self, source_key, snapshot=snapshot)
        trace_events.append(
            {
                "entrypoint": "materials.document_rows",
                "source_key": source_key,
                "row_count": len(out),
            }
        )
        return out

    def _spy_copy_coverage(documents: Mapping[str, Any]) -> float | None:
        adm_list = list(documents.get("admission_record") or ())
        fc_list = list(documents.get("first_course_record") or ())
        adm_hpis = [str(r.get("history_of_present_illness") or "") for r in adm_list]
        fc_ccs = [str(r.get("case_characteristic") or "") for r in fc_list]
        result = orig_copy_coverage(documents)
        copy_calls.append(
            {
                "adm_hpis": adm_hpis,
                "fc_ccs": fc_ccs,
                "coverage": result,
            }
        )
        trace_events.append(
            {
                "entrypoint": "_rule_016_copy_coverage",
                "adm_nonempty": any(bool(x.strip()) for x in adm_hpis),
                "fc_nonempty": any(bool(x.strip()) for x in fc_ccs),
                "coverage": result,
            }
        )
        return result

    with monkeypatch.context() as mp:
        mp.setattr(Luxian0609EvidenceMaterialStore, "rows", _spy_rows)
        mp.setattr(Luxian0609EvidenceMaterialStore, "document_rows", _spy_doc_rows)
        mp.setattr(ncqe, "_rule_016_copy_coverage", _spy_copy_coverage)

        wrapper = get_luxian_0609_rule(RULE_12_01_01)
        with material_review(), section_locator_session(enabled=session_cache_enabled):
            execution = await ncqe.execute_luxian_0609_native_course_quality_rules(
                rule_ids=(RULE_12_01_01,),
                decision_rule_ids=(RULE_12_01_01,),
                wrapper_rules=[wrapper],
                evidence_payload={},
                llm_client=llm_client,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            reduced = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=execution.decisions,
                expected_rule_ids=(RULE_12_01_01,),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            canonicals = aggregate_luxian_0609_results(
                wrapper_rules=[wrapper],
                execution_results=list(execution.results),
                reduced_decisions=reduced,
                delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
                customer_display_facts=execution.customer_display_facts,
                audit_context={
                    "visit_id": visit_id,
                    "model_name": getattr(llm_client, "model", "stub"),
                    "evidence_snapshot": session.snapshot,
                    "evidence_materials": session.materials,
                },
            )

    canonical = canonicals[0]
    assert luxian_0609_customer_result_contract_holds(canonical)
    return {
        "snapshot_hash": session.snapshot.snapshot_hash,
        "execution": execution,
        "raw_decision": execution.decisions[0],
        "reduced_decision": reduced[0],
        "canonical": canonical,
        "trace_events": trace_events,
        "copy_calls": copy_calls,
    }


@pytest.mark.unit
def test_supplement_check1_cross_document_metadata_comes_from_catalog_and_dependency() -> None:
    """补充核查一：证实 cross_document 来自规则目录 executor_type 或 dependency_type，不能单独证明执行路径。"""
    wrapper = get_luxian_0609_rule(RULE_12_01_01)
    assert wrapper["executor_type"] == "cross_document"
    assert "跨文书" in str(wrapper["dependency_type"])
    # 即使执行元数据完全为空，仅凭 wrapper_rule 也会返回 cross_document
    assert schema_executor_type(wrapper_rule=wrapper, result={}, metadata={}) == "cross_document"
    # 即使移除 wrapper_rule.executor_type，仅凭 dependency_type="跨文书文本相似度" 仍会生成 cross_document
    stripped = {**wrapper, "executor_type": ""}
    assert schema_executor_type(wrapper_rule=stripped, result={}, metadata={}) == "cross_document"
    # 仅当 metadata 显式写入 executor_type 时才覆盖目录默认值
    assert schema_executor_type(wrapper_rule=wrapper, result={}, metadata={"executor_type": "program"}) == "program"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_supplement_scenario_a_identical_single_line_sections_consumed_to_non_compliant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景A：单行非标准排版+结构化双空+两段完全相同 -> LLM定位结果实际进入 _rule_016_copy_coverage -> non_compliant。"""
    clear_section_locator_cache()
    adm_row = {
        "document_id": "ADM-SA-1",
        "document_status": "Save",
        "history_of_present_illness": None,
        "record_content": f"主  诉：:咳嗽发热3天   现病经过：:{SYN_HPI_BASE}   既往史：:否认高血压。",
    }
    fc_row = {
        "document_id": "FC-SA-1",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": f"新建S章节:本病例特点：:{SYN_HPI_BASE}   初步诊断：:1.社区获得性肺炎   诊疗计划：:抗感染。",
    }
    llm = _SpyFakeLLM(
        [
            {
                "status": "found",
                "heading_text": "现病经过：:",
                "section_text": SYN_HPI_BASE,
                "next_heading_text": "既往史：:",
            },
            {
                "status": "found",
                "heading_text": "本病例特点：:",
                "section_text": SYN_HPI_BASE,
                "next_heading_text": "初步诊断：:",
            },
        ]
    )
    out = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_row, fc_row=fc_row, llm_client=llm)

    assert len(llm.calls) == 2
    # 只读 Spy 证明：第二次进入正式 _rule_016_copy_coverage 时消费了两段 LLM 原文且返回 1.0
    assert len(out["copy_calls"]) == 2
    assert out["copy_calls"][0]["coverage"] is None
    assert out["copy_calls"][1]["adm_hpis"] == [SYN_HPI_BASE]
    assert out["copy_calls"][1]["fc_ccs"] == [SYN_HPI_BASE]
    assert out["copy_calls"][1]["coverage"] == pytest.approx(1.0)
    # 最终客户结果满足 non_compliant 合同且可追溯至两份原始文书证据
    assert out["canonical"]["status"] == "non_compliant"
    assert out["canonical"]["reason_code"] == "requirement_violated"
    ev_sources = {ev.get("source_type") for ev in (out["canonical"].get("customer_evidence") or ())}
    assert {"admission_record", "first_course_record"}.issubset(ev_sources)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_supplement_scenario_b_distinct_single_line_sections_consumed_to_compliant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景B：单行非标准排版+结构化双空+两段明显不同 -> 实际进入正式比较 -> compliant，不误降为 data_gap。"""
    clear_section_locator_cache()
    adm_row = {
        "document_id": "ADM-SB-1",
        "document_status": "Save",
        "history_of_present_illness": None,
        "record_content": f"主  诉：:咳嗽发热3天   现病经过：:{SYN_HPI_BASE}   既往史：:否认高血压。",
    }
    fc_row = {
        "document_id": "FC-SB-1",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": f"新建S章节:本病例特点：:{SYN_FC_DIFF}   初步诊断：:1.社区获得性肺炎   诊疗计划：:抗感染。",
    }
    llm = _SpyFakeLLM(
        [
            {
                "status": "found",
                "heading_text": "现病经过：:",
                "section_text": SYN_HPI_BASE,
                "next_heading_text": "既往史：:",
            },
            {
                "status": "found",
                "heading_text": "本病例特点：:",
                "section_text": SYN_FC_DIFF,
                "next_heading_text": "初步诊断：:",
            },
        ]
    )
    out = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_row, fc_row=fc_row, llm_client=llm)

    assert len(llm.calls) == 2
    assert out["copy_calls"][-1]["adm_hpis"] == [SYN_HPI_BASE]
    assert out["copy_calls"][-1]["fc_ccs"] == [SYN_FC_DIFF]
    assert 0.0 <= float(out["copy_calls"][-1]["coverage"]) < 1.0
    assert out["canonical"]["status"] == "compliant"
    assert out["canonical"]["reason_code"] == "requirement_satisfied"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_supplement_scenario_c_causal_counterfactual_flip_on_section_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景C：仅改动病例特点正文并生成新冻结快照，正式结果随目标栏目因果翻转（排除固定输出/旧缓存/旁路）。"""
    clear_section_locator_cache()
    adm_row = {
        "document_id": "ADM-SC-1",
        "document_status": "Save",
        "history_of_present_illness": None,
        "record_content": f"主  诉：:咳嗽发热3天   现病经过：:{SYN_HPI_BASE}   既往史：:否认高血压。",
    }
    fc_same = {
        "document_id": "FC-SC-1",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": f"新建S章节:本病例特点：:{SYN_HPI_BASE}   初步诊断：:1.社区获得性肺炎",
    }
    fc_diff = {
        "document_id": "FC-SC-1",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": f"新建S章节:本病例特点：:{SYN_FC_DIFF}   初步诊断：:1.社区获得性肺炎",
    }

    llm_1 = _SpyFakeLLM(
        [
            {"status": "found", "heading_text": "现病经过：:", "section_text": SYN_HPI_BASE, "next_heading_text": "既往史：:"},
            {"status": "found", "heading_text": "本病例特点：:", "section_text": SYN_HPI_BASE, "next_heading_text": "初步诊断：:"},
        ]
    )
    llm_2 = _SpyFakeLLM(
        [
            {"status": "found", "heading_text": "现病经过：:", "section_text": SYN_HPI_BASE, "next_heading_text": "既往史：:"},
            {"status": "found", "heading_text": "本病例特点：:", "section_text": SYN_FC_DIFF, "next_heading_text": "初步诊断：:"},
        ]
    )
    out_same = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_row, fc_row=fc_same, llm_client=llm_1)
    out_diff = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_row, fc_row=fc_diff, llm_client=llm_2)

    assert out_same["snapshot_hash"] != out_diff["snapshot_hash"]
    assert out_same["canonical"]["status"] == "non_compliant"
    assert out_diff["canonical"]["status"] == "compliant"
    assert out_same["copy_calls"][-1]["coverage"] == pytest.approx(1.0)
    assert float(out_diff["copy_calls"][-1]["coverage"]) < 1.0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_supplement_scenario_d_single_side_structured_reuse_both_directions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景D（正向与反向）：单侧已有可靠结构化字段时复用该侧，仅对真正缺失侧调用 1 次 LLM。"""
    clear_section_locator_cache()
    # D1 正向：入院现病史有结构化值，首程病例特点为空
    adm_struct = {
        "document_id": "ADM-SD1",
        "document_status": "Save",
        "history_of_present_illness": SYN_HPI_BASE,
        "record_content": f"现病史：{SYN_HPI_BASE}",
    }
    fc_missing = {
        "document_id": "FC-SD1",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": f"新建S章节:本病例特点：:{SYN_HPI_BASE}   初步诊断：:1.社区获得性肺炎",
    }
    llm_d1 = _SpyFakeLLM(
        [{"status": "found", "heading_text": "本病例特点：:", "section_text": SYN_HPI_BASE, "next_heading_text": "初步诊断：:"}]
    )
    out_d1 = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_struct, fc_row=fc_missing, llm_client=llm_d1)
    assert len(llm_d1.calls) == 1
    assert out_d1["copy_calls"][-1]["adm_hpis"] == [SYN_HPI_BASE]
    assert out_d1["copy_calls"][-1]["fc_ccs"] == [SYN_HPI_BASE]
    assert out_d1["canonical"]["status"] == "non_compliant"

    # D2 反向：首程病例特点有结构化值，入院现病史为空
    adm_missing = {
        "document_id": "ADM-SD2",
        "document_status": "Save",
        "history_of_present_illness": None,
        "record_content": f"主  诉：:咳嗽3天   现病经过：:{SYN_HPI_BASE}   既往史：:否认高血压。",
    }
    fc_struct = {
        "document_id": "FC-SD2",
        "document_status": "Save",
        "case_characteristic": SYN_FC_DIFF,
        "record_content": f"病例特点：{SYN_FC_DIFF}",
    }
    llm_d2 = _SpyFakeLLM(
        [{"status": "found", "heading_text": "现病经过：:", "section_text": SYN_HPI_BASE, "next_heading_text": "既往史：:"}]
    )
    out_d2 = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_missing, fc_row=fc_struct, llm_client=llm_d2)
    assert len(llm_d2.calls) == 1
    assert out_d2["copy_calls"][-1]["adm_hpis"] == [SYN_HPI_BASE]
    assert out_d2["copy_calls"][-1]["fc_ccs"] == [SYN_FC_DIFF]
    assert out_d2["canonical"]["status"] == "compliant"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("wrong_side", ["adm_past_history", "fc_diag_basis"])
async def test_supplement_scenario_e_wrong_section_never_enters_copy_comparison(
    monkeypatch: pytest.MonkeyPatch, wrong_side: str
) -> None:
    """场景E：同原文错栏（既往史冒充现病史 / 诊断依据冒充病例特点）绝不得进入有效复制比较。"""
    clear_section_locator_cache()
    if wrong_side == "adm_past_history":
        adm_row = {
            "document_id": "ADM-SE1",
            "document_status": "Save",
            "history_of_present_illness": None,
            "record_content": "主诉：咳嗽3天。既往史：否认高血压糖尿病及冠心病史。个人史：无烟酒嗜好。",
        }
        fc_row = {
            "document_id": "FC-SE1",
            "document_status": "Save",
            "case_characteristic": "否认高血压糖尿病及冠心病史。",
            "record_content": "病例特点：否认高血压糖尿病及冠心病史。",
        }
        llm = _SpyFakeLLM(
            [
                {
                    "status": "found",
                    "heading_text": "既往史：",
                    "section_text": "否认高血压糖尿病及冠心病史。",
                    "next_heading_text": "个人史：",
                }
            ]
        )
    else:
        adm_row = {
            "document_id": "ADM-SE2",
            "document_status": "Save",
            "history_of_present_illness": "老年男性，咳嗽咳黄痰伴发热，肺部CT示右下肺斑片影。",
            "record_content": "现病史：老年男性，咳嗽咳黄痰伴发热，肺部CT示右下肺斑片影。",
        }
        fc_row = {
            "document_id": "FC-SE2",
            "document_status": "Save",
            "case_characteristic": None,
            "record_content": "初步诊断：社区获得性肺炎。诊断依据：老年男性，咳嗽咳黄痰伴发热，肺部CT示右下肺斑片影。诊疗计划：抗感染。",
        }
        llm = _SpyFakeLLM(
            [
                {
                    "status": "found",
                    "heading_text": "诊断依据：",
                    "section_text": "老年男性，咳嗽咳黄痰伴发热，肺部CT示右下肺斑片影。",
                    "next_heading_text": "诊疗计划：",
                }
            ]
        )

    out = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_row, fc_row=fc_row, llm_client=llm)
    # _rule_016_copy_coverage 仅在定位前调用过 1 次（返回 None），错栏文本绝未进入二次比较
    assert len(out["copy_calls"]) == 1 and out["copy_calls"][0]["coverage"] is None
    assert out["canonical"]["status"] == "data_gap"
    assert out["canonical"]["reason_code"] == "semantic_extraction_unresolved"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fc_response", "expected_status", "expected_reason"),
    [
        ({"status": "missing", "heading_text": "", "section_text": "", "next_heading_text": ""}, "data_gap", "required_field_missing"),
        ({"status": "ambiguous", "heading_text": "", "section_text": "", "next_heading_text": ""}, "data_gap", "semantic_extraction_unresolved"),
        ({"status": "unknown", "heading_text": "", "section_text": "", "next_heading_text": ""}, "data_gap", "semantic_extraction_unresolved"),
        ({"status": "found", "heading_text": "本病例特点：:", "section_text": "改写后的虚构内容", "next_heading_text": ""}, "data_gap", "semantic_extraction_unresolved"),
        (TimeoutError("upstream timeout"), "technical_error", "model_transport_error"),
    ],
)
async def test_supplement_scenario_f_single_side_failure_never_fabricates_verdict(
    monkeypatch: pytest.MonkeyPatch,
    fc_response: Any,
    expected_status: str,
    expected_reason: str,
) -> None:
    """场景F：一侧成功、另一侧 missing/ambiguous/unknown/核验失败/模型超时 -> 绝不补齐或误判合规/不合规。"""
    clear_section_locator_cache()
    adm_row = {
        "document_id": "ADM-SF1",
        "document_status": "Save",
        "history_of_present_illness": SYN_HPI_BASE,
        "record_content": f"现病史：{SYN_HPI_BASE}",
    }
    fc_row = {
        "document_id": "FC-SF1",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": f"新建S章节:本病例特点：:{SYN_FC_DIFF}   初步诊断：:1.社区获得性肺炎",
    }
    llm = _SpyFakeLLM([fc_response])
    out = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_row, fc_row=fc_row, llm_client=llm)
    assert len(out["copy_calls"]) == 1 and out["copy_calls"][0]["coverage"] is None
    assert out["canonical"]["status"] == expected_status
    assert out["canonical"]["reason_code"] == expected_reason


@pytest.mark.unit
@pytest.mark.asyncio
async def test_supplement_scenario_g_dual_entrypoints_no_early_return_and_no_overwrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景G：明确核验 materials.rows() 与 materials.document_rows() 顺序、前者不提前终止、后者定位结果不被前者覆盖。"""
    clear_section_locator_cache()
    adm_row = {
        "document_id": "ADM-SG1",
        "document_status": "Save",
        "history_of_present_illness": None,
        "record_content": f"主  诉：:咳嗽发热3天   现病经过：:{SYN_HPI_BASE}   既往史：:否认高血压。",
    }
    fc_row = {
        "document_id": "FC-SG1",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": f"新建S章节:本病例特点：:{SYN_HPI_BASE}   初步诊断：:1.社区获得性肺炎",
    }
    llm = _SpyFakeLLM(
        [
            {"status": "found", "heading_text": "现病经过：:", "section_text": SYN_HPI_BASE, "next_heading_text": "既往史：:"},
            {"status": "found", "heading_text": "本病例特点：:", "section_text": SYN_HPI_BASE, "next_heading_text": "初步诊断：:"},
        ]
    )
    out = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_row, fc_row=fc_row, llm_client=llm)

    events = out["trace_events"]
    entrypoints = [e["entrypoint"] for e in events]
    # 1. materials.rows 先读取（且结构化字段为空），未提前终止
    first_rows_indices = [i for i, e in enumerate(events) if e["entrypoint"] == "materials.rows"]
    assert first_rows_indices and events[first_rows_indices[0]]["has_struct_hpi"] is False
    # 2. 随后进入 materials.document_rows（先 _rule_016_frozen_sections，后 R2 受控 LLM 定位兜底）
    doc_rows_indices = [i for i, e in enumerate(events) if e["entrypoint"] == "materials.document_rows"]
    assert len(doc_rows_indices) >= 2 and doc_rows_indices[0] > first_rows_indices[0]
    # 3. 最终消费进入 _rule_016_copy_coverage(adm_nonempty=True, fc_nonempty=True) 之前，绝没有再读 materials.rows 覆盖结果
    last_copy_idx = max(i for i, ep in enumerate(entrypoints) if ep == "_rule_016_copy_coverage")
    assert events[last_copy_idx]["adm_nonempty"] is True and events[last_copy_idx]["fc_nonempty"] is True
    assert all(
        events[i]["entrypoint"] != "materials.rows"
        for i in range(doc_rows_indices[-1], last_copy_idx)
    )
    assert out["canonical"]["status"] == "non_compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_supplement_scenario_h_cache_isolation_across_e2e_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景H：同病例不同快照、不同病例同正文、禁用缓存复测（use_execution_cache=False）严格不串缓存。"""
    clear_section_locator_cache()
    adm = {
        "document_id": "ADM-SH1",
        "document_status": "Save",
        "history_of_present_illness": SYN_HPI_BASE,
        "record_content": f"现病史：{SYN_HPI_BASE}",
    }
    fc = {
        "document_id": "FC-SH1",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": f"新建S章节:本病例特点：:{SYN_FC_DIFF}   初步诊断：:1.社区获得性肺炎",
    }
    fc_resp = {"status": "found", "heading_text": "本病例特点：:", "section_text": SYN_FC_DIFF, "next_heading_text": "初步诊断：:"}

    # 1) 禁用缓存模式连续跑两次同一病例 -> 必须两次真实调用模型（绝不命中缓存）
    llm_nocache = _SpyFakeLLM([fc_resp, fc_resp])
    r1 = await _run_e2e_12_01_01_with_spy(
        monkeypatch, adm_row=adm, fc_row=fc, llm_client=llm_nocache,
        patient_id="P-H1", visit_id="V-H1", session_cache_enabled=False,
    )
    r2 = await _run_e2e_12_01_01_with_spy(
        monkeypatch, adm_row=adm, fc_row=fc, llm_client=llm_nocache,
        patient_id="P-H1", visit_id="V-H1", session_cache_enabled=False,
    )
    assert len(llm_nocache.calls) == 2
    assert r1["canonical"]["status"] == "compliant" and r2["canonical"]["status"] == "compliant"

    # 2) 不同病例相同正文即使开启会话缓存也因各自独立会话与 case_identity 严格隔离
    llm_diff_case = _SpyFakeLLM([fc_resp, fc_resp])
    rc1 = await _run_e2e_12_01_01_with_spy(
        monkeypatch, adm_row=adm, fc_row=fc, llm_client=llm_diff_case,
        patient_id="P-H-A", visit_id="V-H-A", session_cache_enabled=True,
    )
    rc2 = await _run_e2e_12_01_01_with_spy(
        monkeypatch, adm_row=adm, fc_row=fc, llm_client=llm_diff_case,
        patient_id="P-H-B", visit_id="V-H-B", session_cache_enabled=True,
    )
    assert len(llm_diff_case.calls) == 2
    assert rc1["canonical"]["status"] == "compliant" and rc2["canonical"]["status"] == "compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_supplement_scenario_i_three_layer_result_mapping_no_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景I：核实执行器原始 RuleDecision、中间 ReducedRuleDecision、最终用户可见 Canonical 三层一致，有效比较绝不被后置降级为 required_field_missing。"""
    clear_section_locator_cache()
    adm_row = {
        "document_id": "ADM-SI1",
        "document_status": "Save",
        "history_of_present_illness": None,
        "record_content": f"主  诉：:咳嗽发热3天   现病经过：:{SYN_HPI_BASE}   既往史：:否认高血压。",
    }
    for fc_text, exp_dir, exp_state, exp_reason in (
        (SYN_HPI_BASE, "defect", "non_compliant", "requirement_violated"),
        (SYN_FC_DIFF, "satisfied", "compliant", "requirement_satisfied"),
    ):
        fc_row = {
            "document_id": "FC-SI1",
            "document_status": "Save",
            "case_characteristic": None,
            "record_content": f"新建S章节:本病例特点：:{fc_text}   初步诊断：:1.社区获得性肺炎",
        }
        llm = _SpyFakeLLM(
            [
                {"status": "found", "heading_text": "现病经过：:", "section_text": SYN_HPI_BASE, "next_heading_text": "既往史：:"},
                {"status": "found", "heading_text": "本病例特点：:", "section_text": fc_text, "next_heading_text": "初步诊断：:"},
            ]
        )
        out = await _run_e2e_12_01_01_with_spy(monkeypatch, adm_row=adm_row, fc_row=fc_row, llm_client=llm)
        # Layer 1: Raw RuleDecision
        assert out["raw_decision"].qc_direction.value == exp_dir
        assert out["raw_decision"].reason_code == exp_reason
        assert len(out["raw_decision"].fact_refs) >= 2
        # Layer 2: ReducedRuleDecision
        assert out["reduced_decision"].final_state.value == exp_state
        assert out["reduced_decision"].reason_code == exp_reason
        # Layer 3: Customer canonical result (contract verified, zero downgrade to required_field_missing)
        assert out["canonical"]["status"] == exp_state
        assert out["canonical"]["reason_code"] == exp_reason
        assert out["canonical"]["reason_code"] != "required_field_missing"
        assert isinstance(out["canonical"].get("customer_display_facts"), dict)
        assert "copy_similarity" in out["canonical"]["customer_display_facts"]
