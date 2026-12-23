"""检验家族（LX0609-06-03-02 / 06-03-05 / 06-03-06）快路径 + LLM 语义 + 硬边界回归测试。"""

from __future__ import annotations

import json
import pytest

from app.services.luxian_0609.culture_order_linkage import (
    apply_culture_linkage_result,
    build_culture_linkage_plan,
    build_culture_linkage_prompt,
    culture_linkage_response_format,
)
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.handbook_exam_lab import (
    ORDER_SOURCE,
    build_handbook_ledger,
    evaluate_report_completeness,
)
from app.services.luxian_0609.native_exam_lab_execution import execute_luxian_0609_native_exam_lab_rules
from app.services.luxian_0609.routine_lab_presence import (
    ITEM_SOURCE,
    build_routine_transcription_plan,
    build_routine_transcription_prompt,
    evaluate_routine_lab_presence,
    routine_transcription_response_format,
)
from app.services.material_review import material_review
from test_luxian_0609_handbook_exam_lab import _session as _handbook_session

CULTURE_RULE = "LX0609-06-03-02"


class _StubJsonClient:
    def __init__(self, payload, *, raise_error: Exception | None = None):
        self.payload = payload
        self.raise_error = raise_error
        self.calls: list[dict] = []

    async def generate(self, prompt: str, **kwargs):
        self.calls.append({"prompt": prompt, "kwargs": kwargs})
        if self.raise_error is not None:
            raise self.raise_error
        content = self.payload if isinstance(self.payload, str) else json.dumps(self.payload, ensure_ascii=False)
        return {
            "content": content,
            "usage": {"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110},
        }


def _ms_template_rows(test_id: str, report_time: str) -> tuple[dict, ...]:
    return (
        {
            "test_id": test_id,
            "item_name": "*细菌培养及鉴定MS法1：",
            "report_time": report_time,
            "result": "无细菌生长",
        },
        {
            "test_id": test_id,
            "item_name": "*真菌培养及鉴定MS4：",
            "report_time": report_time,
            "result": "无真菌生长",
        },
    )


def _culture_ledger(rows: dict):
    with material_review():
        snapshot, materials = _handbook_session(rows=rows)
        ledger = build_handbook_ledger(
            rule_ids=(CULTURE_RULE,), snapshot=snapshot, materials=materials
        )
    return snapshot, materials, ledger


# ---------------------------------------------------------------------------
# 一、LX0609-06-03-02：结构化快路径（0 调用）+ 缺 order_id LLM 兜底 + 硬边界
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_060302_fast_path_with_explicit_order_id_uses_zero_llm_calls():
    """labtest_master 具备显式 order_id 时走快路径，0 次模型调用直接合规。"""
    rows = {
        ORDER_SOURCE: (
            {"order_id": "O1", "order_name": "痰一般细菌培养", "order_status": "已执行", "prescribed_datetime": "2026-08-01 09:58:00"},
        ),
        "labtest_master": (
            {"test_id": "T1", "order_id": "O1", "labtest_subject": "痰一般细菌培养", "request_datetime": "2026-08-01 09:58:00", "report_datetime": "2026-08-04 11:23:00"},
        ),
        "labtest_item_report": (
            {"test_id": "T1", "item_name": "*痰一般细菌培养及鉴定", "report_time": "2026-08-04 11:23:00", "result": "正常菌群"},
        ),
    }
    client = _StubJsonClient({"surcharge_order_ids": [], "matches": []})
    with material_review():
        snapshot, materials = _handbook_session(rows=rows)
        exec_res = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(CULTURE_RULE,),
            decision_rule_ids=(CULTURE_RULE,),
            wrapper_rules=[{"rule_id": CULTURE_RULE}],
            evidence_payload=None,
            llm_client=client,
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(CULTURE_RULE,),
            snapshot=snapshot,
            evidence_materials=materials,
        )
    assert reduced[0].final_state.value == "compliant"
    assert exec_res.llm_call_count == 0
    assert client.calls == []


@pytest.mark.asyncio
async def test_060302_fallback_llm_links_order_and_excludes_surcharge_end_to_end():
    """缺 order_id 时由 LLM 识别加收费用医嘱并 1:1 匹配真实医嘱与正式报告，经硬边界放行后整例合规。"""
    rows = {
        ORDER_SOURCE: (
            {"order_id": "O1", "order_name": "腹水一般细菌培养", "order_status": "执行", "prescribed_datetime": "2026-09-10 15:15:00"},
            {"order_id": "O2", "order_name": "一般细菌培养及鉴定(质谱法加收)", "order_status": "核实", "prescribed_datetime": "2026-09-12 09:06:00"},
        ),
        "labtest_master": (
            {"test_id": "T1", "labtest_subject": "微生物实验室", "specimen": "腹水", "request_datetime": "2026-09-10 15:15:00", "report_datetime": "2026-09-13 09:30:00"},
        ),
        "labtest_item_report": (
            *_ms_template_rows("T1", "2026-09-13 09:30:00"),
            {"test_id": "T1", "item_name": "*腹水一般细菌培养及鉴定", "report_time": "2026-09-13 09:30:00", "result": "培养3日无细菌生长"},
        ),
    }
    client = _StubJsonClient({"surcharge_order_ids": ["O2"], "matches": [{"order_id": "O1", "report_id": "R1"}]})
    with material_review():
        snapshot, materials = _handbook_session(rows=rows)
        exec_res = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(CULTURE_RULE,),
            decision_rule_ids=(CULTURE_RULE,),
            wrapper_rules=[{"rule_id": CULTURE_RULE}],
            evidence_payload=None,
            llm_client=client,
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(CULTURE_RULE,),
            snapshot=snapshot,
            evidence_materials=materials,
        )
    assert reduced[0].final_state.value == "compliant"
    assert exec_res.llm_call_count == 1
    assert exec_res.total_tokens == 110


def test_060302_hard_boundary_rejects_duplicate_report_reuse_by_llm():
    """对抗测试：即使 LLM 试图把 1 份报告复用给 2 条医嘱，Python 1 对 1 硬边界必须全部拒收并保持 data_gap。"""
    rows = {
        ORDER_SOURCE: (
            {"order_id": "O1", "order_name": "痰一般细菌培养", "order_status": "新开", "prescribed_datetime": "2026-08-01 10:00:00"},
            {"order_id": "O2", "order_name": "痰一般细菌培养", "order_status": "新开", "prescribed_datetime": "2026-08-01 10:01:00"},
        ),
        "labtest_master": (
            {"test_id": "T1", "labtest_subject": "微生物实验室", "specimen": "痰", "request_datetime": "2026-08-01 10:00:00", "report_datetime": "2026-08-03 10:00:00"},
        ),
        "labtest_item_report": (
            {"test_id": "T1", "item_name": "*痰一般细菌培养及鉴定", "report_time": "2026-08-03 10:00:00", "result": "无致病菌"},
        ),
    }
    _, _, ledger = _culture_ledger(rows)
    plan = build_culture_linkage_plan(ledger)
    assert plan.needs_model is True
    assert "json_schema" in culture_linkage_response_format(plan)
    assert "痰一般细菌培养" in build_culture_linkage_prompt(plan)

    updated = apply_culture_linkage_result(
        ledger,
        plan,
        {
            "surcharge_order_ids": [],
            "matches": [
                {"order_id": "O1", "report_id": "R1"},
                {"order_id": "O2", "report_id": "R1"},
            ],
        },
    )
    with material_review():
        outcome = evaluate_report_completeness(CULTURE_RULE, updated, horizon_basis="discharge")
    assert outcome.status == "data_gap"


def test_060302_hard_boundary_rejects_surcharge_and_match_overlap():
    """对抗测试：同一医嘱同时出现在 surcharge_order_ids 与 matches 时冲突拒收。"""
    rows = {
        ORDER_SOURCE: (
            {"order_id": "O1", "order_name": "痰一般细菌培养", "order_status": "新开", "prescribed_datetime": "2026-08-01 10:00:00"},
        ),
        "labtest_master": (
            {"test_id": "T1", "labtest_subject": "微生物实验室", "specimen": "痰", "request_datetime": "2026-08-01 10:00:00", "report_datetime": "2026-08-03 10:00:00"},
        ),
        "labtest_item_report": (
            {"test_id": "T1", "item_name": "*痰一般细菌培养及鉴定", "report_time": "2026-08-03 10:00:00", "result": "无致病菌"},
        ),
    }
    _, _, ledger = _culture_ledger(rows)
    plan = build_culture_linkage_plan(ledger)
    updated = apply_culture_linkage_result(
        ledger,
        plan,
        {"surcharge_order_ids": ["O1"], "matches": [{"order_id": "O1", "report_id": "R1"}]},
    )
    with material_review():
        outcome = evaluate_report_completeness(CULTURE_RULE, updated, horizon_basis="discharge")
    assert outcome.status == "data_gap"


@pytest.mark.parametrize(
    ("prescribed", "request_dt", "report_dt"),
    [
        # #04 B（MEDQC-611 确认口径）：候选搜索范围放宽至 24 小时（86400s），超过 24 小时仍由 Python 硬边界拦截
        ("2026-08-01 08:00:00", "2026-08-02 09:00:00", "2026-08-03 10:00:00"),
        # 医嘱晚于报告发布时间
        ("2026-08-03 10:05:00", "2026-08-03 10:00:00", "2026-08-03 10:01:00"),
    ],
)
def test_060302_hard_boundary_rejects_out_of_window_or_post_report_order(prescribed, request_dt, report_dt):
    """对抗测试：即使 LLM 返回匹配，超 24 小时候选搜索范围或晚于报告发布的医嘱仍被 Python 硬边界拦截。"""
    rows = {
        ORDER_SOURCE: (
            {"order_id": "O1", "order_name": "痰一般细菌培养", "order_status": "新开", "prescribed_datetime": prescribed},
        ),
        "labtest_master": (
            {"test_id": "T1", "labtest_subject": "微生物实验室", "specimen": "痰", "request_datetime": request_dt, "report_datetime": report_dt},
        ),
        "labtest_item_report": (
            {"test_id": "T1", "item_name": "*痰一般细菌培养及鉴定", "report_time": report_dt, "result": "无致病菌"},
        ),
    }
    _, _, ledger = _culture_ledger(rows)
    plan = build_culture_linkage_plan(ledger)
    updated = apply_culture_linkage_result(
        ledger, plan, {"surcharge_order_ids": [], "matches": [{"order_id": "O1", "report_id": "R1"}]}
    )
    with material_review():
        outcome = evaluate_report_completeness(CULTURE_RULE, updated, horizon_basis="discharge")
    assert outcome.status == "data_gap"


@pytest.mark.parametrize(
    "master_extra,report_extra",
    [
        # 已有显式但不匹配的 order_id 绝不进入兜底计划
        ({"order_id": "O_OTHER", "request_datetime": "2026-08-01 10:00:00", "report_datetime": "2026-08-03 10:00:00"}, {"report_time": "2026-08-03 10:00:00", "result": "无致病菌"}),
        # 缺 request_datetime 绝不进入兜底计划
        ({"report_datetime": "2026-08-03 10:00:00"}, {"report_time": "2026-08-03 10:00:00", "result": "无致病菌"}),
        # 培养中待报报告绝不进入兜底计划
        ({"request_datetime": "2026-08-01 10:00:00"}, {"labtest_result_status": "培养中", "result": "培养中"}),
    ],
)
def test_060302_plan_excludes_explicit_order_id_missing_request_time_and_pending_report(master_extra, report_extra):
    rows = {
        ORDER_SOURCE: (
            {"order_id": "O1", "order_name": "痰一般细菌培养", "order_status": "新开", "prescribed_datetime": "2026-08-01 10:00:00"},
        ),
        "labtest_master": (
            {"test_id": "T1", "labtest_subject": "微生物实验室", "specimen": "痰", **master_extra},
        ),
        "labtest_item_report": (
            {"test_id": "T1", "item_name": "*痰一般细菌培养及鉴定", **report_extra},
        ),
    }
    _, _, ledger = _culture_ledger(rows)
    assert build_culture_linkage_plan(ledger).needs_model is False


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_client", [None, _StubJsonClient("not-json"), _StubJsonClient({}, raise_error=RuntimeError("boom"))])
async def test_060302_llm_unavailable_or_error_fails_closed(bad_client):
    """无模型、非法输出或调用异常时必须 fail-closed 保留 data_gap，绝不误判合规或崩毁。"""
    rows = {
        ORDER_SOURCE: (
            {"order_id": "O1", "order_name": "痰一般细菌培养", "order_status": "新开", "prescribed_datetime": "2026-08-01 10:00:00"},
        ),
        "labtest_master": (
            {"test_id": "T1", "labtest_subject": "微生物实验室", "specimen": "痰", "request_datetime": "2026-08-01 10:00:00", "report_datetime": "2026-08-03 10:00:00"},
        ),
        "labtest_item_report": (
            {"test_id": "T1", "item_name": "*痰一般细菌培养及鉴定", "report_time": "2026-08-03 10:00:00", "result": "无致病菌"},
        ),
    }
    with material_review():
        snapshot, materials = _handbook_session(rows=rows)
        exec_res = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(CULTURE_RULE,),
            decision_rule_ids=(CULTURE_RULE,),
            wrapper_rules=[{"rule_id": CULTURE_RULE}],
            evidence_payload=None,
            llm_client=bad_client,
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(CULTURE_RULE,),
            snapshot=snapshot,
            evidence_materials=materials,
        )
    assert reduced[0].final_state.value == "data_gap"


# ---------------------------------------------------------------------------
# 二、LX0609-06-03-05 / 06-03-06：门诊转抄 LLM 语义 + Python 硬边界
# ---------------------------------------------------------------------------


def _routine_sources(record_content: str) -> dict:
    return {
        "inpat_registration": (
            ("reg:1", {"admission_datetime": "2026-08-01 10:00:00"}),
        ),
        "evaluation_context.horizon": (
            ("h:1", {"basis": "discharge_date", "horizon_datetime": "2026-08-06 10:00:00", "horizon_date": "2026-08-06"}),
        ),
        "labtest_master": (),
        "labtest_item_report": (),
        ITEM_SOURCE: (),
        "admission_record": (
            (
                "adm:1",
                {
                    "document_id": "ADM-1",
                    "document_status": "Save",
                    "record_time": "2026-08-01 12:00:00",
                    "record_content": record_content,
                },
            ),
        ),
    }


def test_blood_routine_outpatient_transcription_llm_payload_passes_hard_boundaries():
    """任意标准血常规缩写格式（如 NEUT%/LYMPH%/LYMPH#）经 LLM 抽取并通过原文/日期/数值硬边界后判合规。"""
    text = "2026-07-31 本院门诊血常规:NEUT% 76.2%,LYMPH% 14.3%,LYMPH# 1.12*10^9/L。"
    sources = _routine_sources(text)
    with material_review():
        plan = build_routine_transcription_plan(rule_id="LX0609-06-03-05", sources=sources)
        assert plan is not None and plan.needs_model is True
        assert "json_schema" in routine_transcription_response_format(plan)
        assert "血常规" in build_routine_transcription_prompt(plan)

        outcome = evaluate_routine_lab_presence(
            rule_id="LX0609-06-03-05",
            sources=sources,
            transcription_payload={
                "status": "found",
                "doc_id": "D1",
                "report_date": "2026-07-31",
                "evidence_quote": "血常规:NEUT% 76.2%,LYMPH% 14.3%,LYMPH# 1.12*10^9/L",
                "matched_item_count": 3,
            },
        )
    assert outcome.status == "compliant"
    assert outcome.facts["evidence_kind"] == "outpatient_transcription"
    assert outcome.facts["matched_item_count"] == 3


def test_urine_routine_no_mention_in_course_does_not_call_llm():
    """病程完全未提及尿常规时，plan 为 None，零模型调用。"""
    sources = _routine_sources("患者一般情况平稳，住院期间生命体征稳定。")
    with material_review():
        assert build_routine_transcription_plan(rule_id="LX0609-06-03-06", sources=sources) is None


@pytest.mark.parametrize(
    ("content", "bad_payload"),
    [
        # 1. 仅写“已查正常”，即使 LLM 幻觉 status=found，剥离日期后无具体数值被 Python 硬边界拦下
        (
            "2026-07-31 本院门诊血常规未见异常。",
            {"status": "found", "doc_id": "D1", "report_date": "2026-07-31", "evidence_quote": "2026-07-31 本院门诊血常规未见异常。", "matched_item_count": 1},
        ),
        # 2. 原文无日期，即使 LLM 编造 report_date，日期锚定硬边界拦下
        (
            "本院门诊血常规: NEUT% 76.2%, LYMPH% 14.3%。",
            {"status": "found", "doc_id": "D1", "report_date": "2026-07-31", "evidence_quote": "本院门诊血常规: NEUT% 76.2%", "matched_item_count": 1},
        ),
        # 3. 检验日期晚于入院日期，时间硬边界拦下
        (
            "2026-08-02 本院门诊血常规: NEUT% 76.2%。",
            {"status": "found", "doc_id": "D1", "report_date": "2026-08-02", "evidence_quote": "2026-08-02 本院门诊血常规: NEUT% 76.2%。", "matched_item_count": 1},
        ),
        # 4. LLM 幻觉编造原文中不存在的数值引文，原文逐字校验硬边界拦下
        (
            "2026-07-31 本院门诊血常规已查。",
            {"status": "found", "doc_id": "D1", "report_date": "2026-07-31", "evidence_quote": "WBC 5.2", "matched_item_count": 1},
        ),
        # 5. 非法 doc_id 被硬边界拦下
        (
            "2026-07-31 本院门诊血常规: NEUT% 76.2%。",
            {"status": "found", "doc_id": "D9", "report_date": "2026-07-31", "evidence_quote": "NEUT% 76.2%", "matched_item_count": 1},
        ),
        # 6. LLM 未返回或返回 unknown 时 fail-closed
        (
            "2026-07-31 本院门诊血常规: NEUT% 76.2%。",
            None,
        ),
    ],
)
def test_blood_routine_transcription_adversarial_llm_hard_boundaries(content: str, bad_payload):
    """对抗测试：即使 LLM 出现幻觉或调用失败，Python 硬边界仍全部拦回 data_gap。"""
    sources = _routine_sources(content)
    with material_review():
        outcome = evaluate_routine_lab_presence(
            rule_id="LX0609-06-03-05",
            sources=sources,
            transcription_payload=bad_payload,
        )
    assert outcome.status == "data_gap"
