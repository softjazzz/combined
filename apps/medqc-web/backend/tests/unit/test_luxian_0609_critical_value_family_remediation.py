"""危急值家族（LX0609-06-04-01 / 06-04-02）快路径 + LLM 语义 + 硬边界回归测试。"""

from __future__ import annotations

import json
import pytest

from test_qc_poc_material_to_verdict import ERR, GAP, HAS, LAB, OK, TIME, at, exercise

pytestmark = pytest.mark.asyncio


class _StubCvClient:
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
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 30, "total_tokens": 120},
        }


async def test_fast_path_explicit_report_id_and_no_critical_lab_use_zero_llm_calls():
    """无 PL/PH 危急值与无正文纯结构化显式绑定走 0 次模型调用；带正文记录须经 LLM 语义核验（A01）。"""
    client = _StubCvClient({"results": []})
    out_na = await exercise(
        (TIME, HAS),
        {"labtest_item_report": [{**LAB, "abnormal_indicator": "H"}]},
        client,
    )
    assert all(r["status"] == "not_applicable" for r in out_na.values())
    assert client.calls == []

    # 纯结构化显式主键记录（无 record_content 正文）：0 次模型调用
    out_struct = await exercise(
        (TIME, HAS),
        {
            "labtest_item_report": [LAB],
            "crisis_value_record": [
                {
                    "document_id": "CV1-STRUCT",
                    "test_id": LAB["test_id"],
                    "record_datetime": at(12),
                    "first_disposition_time": at(12),
                }
            ],
        },
        client,
    )
    assert all(r["status"] == OK for r in out_struct.values())
    assert client.calls == []

    # 带正文显式主键记录（A01）：不得仅凭 test_id 与记录时间跳过语义核验，须经 LLM 语义确认
    client_keyed = _StubCvClient(
        {
            "results": [
                {
                    "event_id": "E1",
                    "status": "matched",
                    "doc_id": "D1",
                    "evidence_quote": "血钾 2.8 mmol/L，已补钾处理",
                }
            ]
        }
    )
    out_keyed = await exercise(
        (TIME, HAS),
        {
            "labtest_item_report": [LAB],
            "crisis_value_record": [
                {
                    "document_id": "CV1",
                    "test_id": LAB["test_id"],
                    "record_datetime": at(12),
                    "first_disposition_time": at(12),
                    "record_content": "血钾 2.8 mmol/L，已补钾处理。",
                }
            ],
        },
        client_keyed,
    )
    assert all(r["status"] == OK for r in out_keyed.values())
    assert len(client_keyed.calls) == 1


async def test_supports_non_heading_cv_note_senior_round_rescue_and_newline_values():
    """覆盖：标题仅写'危急值记录'、正文换行折断 K+\\n2.6、上级查房与抢救记录均可通过 LLM 语义 + 硬边界。"""
    k_lab = {**LAB, "item_name": "钾离子", "result": "2.6", "report_time": at(10)}
    text_k = "2026-06-01 10:20    危急值记录\n于10:15接检验科危急值报告：钾测定（血气）:K+\n2.6mmol/L，予静脉补钾。"
    client = _StubCvClient(
        {
            "results": [
                {
                    "event_id": "E1",
                    "status": "matched",
                    "doc_id": "D1",
                    "evidence_quote": "钾测定（血气）:K+\n2.6mmol/L，予静脉补钾",
                }
            ]
        }
    )
    out = await exercise(
        (TIME, HAS),
        {
            "labtest_item_report": [k_lab],
            "daily_course_record": [
                {"document_id": "D1", "document_title": "危急值记录", "record_datetime": at(10.5 if False else 11), "record_content": text_k}
            ],
        },
        client,
    )
    assert all(r["status"] == OK for r in out.values())
    assert len(client.calls) == 1

    # 抢救记录/上级查房记录内记载危急值处置
    pco2_lab = {**LAB, "test_id": "T-GAS", "document_id": "L-GAS", "item_name": "二氧化碳分压", "result": "88", "abnormal_indicator": "PH", "report_time": at(10)}
    rescue_text = "患者呼吸衰竭加重，急查血气提示pCO2 88mmHg，立即予无创通气并复查血气。"
    client_rescue = _StubCvClient(
        {
            "results": [
                {
                    "event_id": "E1",
                    "status": "matched",
                    "doc_id": "D1",
                    "evidence_quote": "血气提示pCO2 88mmHg，立即予无创通气",
                }
            ]
        }
    )
    out_rescue = await exercise(
        (TIME, HAS),
        {
            "labtest_item_report": [pco2_lab],
            "rescue_record": [
                {"document_id": "R1", "document_title": "抢救记录", "record_datetime": at(11), "record_content": rescue_text}
            ],
        },
        client_rescue,
    )
    assert all(r["status"] == OK for r in out_rescue.values())


async def test_single_document_handling_two_concurrent_critical_values_both_compliant():
    """同一篇处理记录同时明确处置两次相邻危急值（如 pH/pCO2 与血钾），两者均应合规而非误判冲突。"""
    ev1 = {**LAB, "test_id": "T1", "document_id": "L1", "item_name": "pH", "result": "7.18", "abnormal_indicator": "PL", "report_time": "2026-06-01 07:36:15"}
    ev2 = {**LAB, "test_id": "T2", "document_id": "L2", "item_name": "钾离子", "result": "2.4", "abnormal_indicator": "PL", "report_time": "2026-06-01 07:43:22"}
    combined_note = "2026-06-01 07:46 危急值处理记录：床旁血气pH 7.18，同时回报血钾2.4mmol/L，予纠酸并静脉补钾。"
    client = _StubCvClient(
        {
            "results": [
                {"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "床旁血气pH 7.18，予纠酸"[:10]},
                {"event_id": "E2", "status": "matched", "doc_id": "D1", "evidence_quote": "回报血钾2.4mmol/L，予纠酸并静脉补钾"},
            ]
        }
    )
    # 修正 E1 引文为原文连续子串
    client.payload["results"][0]["evidence_quote"] = "床旁血气pH 7.18"
    out = await exercise(
        (TIME, HAS),
        {
            "labtest_item_report": [ev1, ev2],
            "daily_course_record": [
                {"document_id": "D1", "document_title": "危急值处理记录", "record_datetime": "2026-06-01 07:46:00", "record_content": combined_note}
            ],
        },
        client,
    )
    assert all(r["status"] == OK for r in out.values())
    assert len(out[TIME]["customer_display_facts"]["event_results"]) == 2
    assert all(e["event_status"] == OK for e in out[TIME]["customer_display_facts"]["event_results"])


async def test_hard_boundary_rejects_hallucinated_quote_and_pre_report_doc():
    """对抗测试：LLM 编造原文不存在引文报技术异常（A02/S07），早于报告时间的文书不进候选窗保留 data_gap。"""
    k_lab = {**LAB, "result": "2.8", "report_time": at(10)}
    # 1. 幻觉引文 -> 技术异常（S07），严禁误判医生违规
    client_halluc = _StubCvClient(
        {"results": [{"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钾2.8已补钾"}]}
    )
    out_halluc = await exercise(
        (TIME, HAS),
        {
            "labtest_item_report": [k_lab],
            "daily_course_record": [
                {"document_id": "D1", "record_datetime": at(11), "record_content": "患者一般情况平稳，继续观察。"}
            ],
        },
        client_halluc,
    )
    assert all(r["status"] == ERR for r in out_halluc.values())

    # 2. 早于报告时间的文书甚至不会进入候选窗（0 调用）
    client_early = _StubCvClient(
        {"results": [{"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钾2.8已补钾"}]}
    )
    out_early = await exercise(
        (TIME, HAS),
        {
            "labtest_item_report": [k_lab],
            "daily_course_record": [
                {"document_id": "D1", "record_datetime": at(9), "record_content": "血钾2.8已补钾。"}
            ],
        },
        client_early,
    )
    assert all(r["status"] == GAP for r in out_early.values())
    assert client_early.calls == []


async def test_hard_boundary_late_8h_course_record_does_not_false_accuse_doctor():
    """仅见报告后 8 小时的病程记录：06-04-02 合规，06-04-01 保持管理员 data_gap，绝不误判医生超时违规。"""
    k_lab = {**LAB, "result": "2.8", "report_time": at(10)}
    text = "危急值记录：血钾2.8mmol/L，已补钾复查。"
    client = _StubCvClient(
        {"results": [{"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钾2.8mmol/L，已补钾"}]}
    )
    out = await exercise(
        (TIME, HAS),
        {
            "labtest_item_report": [k_lab],
            "daily_course_record": [
                {"document_id": "D1", "record_datetime": at(18), "record_content": text}
            ],
        },
        client,
    )
    assert out[TIME]["status"] == GAP
    assert out[HAS]["status"] == OK


@pytest.mark.parametrize(
    ("bad_client", "expected_status"),
    [
        (None, GAP),
        (_StubCvClient("not-json"), ERR),
        (_StubCvClient({}, raise_error=RuntimeError("boom")), ERR),
    ],
)
async def test_llm_unavailable_or_error_fails_closed_without_crash(bad_client, expected_status):
    """无模型保底 data_gap，非法输出或调用异常报独立技术异常（A02/S07），绝不崩毁或误判医生。"""
    k_lab = {**LAB, "result": "2.8", "report_time": at(10)}
    out = await exercise(
        (TIME, HAS),
        {
            "labtest_item_report": [k_lab],
            "daily_course_record": [
                {"document_id": "D1", "record_datetime": at(11), "record_content": "血钾2.8mmol/L，已补钾。"}
            ],
        },
        bad_client,
    )
    assert all(r["status"] == expected_status for r in out.values())
