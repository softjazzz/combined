"""Codex Round-2 复审反例回归单测（全合成无 PHI）：
1. P1 · 危急值 06-04-01/02：
   - 1a: 分句级否定/条件计划（未予补钾、若再次下降再予补钾）vs 既往未处理+后续已执行（当时尚未处理；10:20 已静脉补钾）；
   - 1b: 数值绑定最近检验项目标签（血钾 2.8 + 血糖 2.5 mmol/L 绝不得串配第二份血钾 2.5 报告）。
2. P1 · 特殊级抗菌药 05-01-06：
   - 连续文书内授权专家段落之后切换为临床药师/药学会诊/非授权发言人时，所有分支均严格拒绝借用专家署名，
     同时保留 C04（请临床药学会诊后同意加用）及 #02/#04/#05/#09 真实授权场景。
3. P2 · 转科记录 10-02-02/01：
   - transfer_date 显式晚于医嘱日期（如 27日 10:00 医嘱 vs transfer_date=28日）时，
     无论 record_time 在医嘱前（09:30）或医嘱后（10:01）均不得满足本次医嘱。
4. Acceptance Matrix 对齐：
   - LX0609-06-02-02、LX0609-06-02-03、LX0609-01-01-02 的 max_llm_calls_per_rule 与语义契约均为 2。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.luxian_0609 import native_extended_document_execution as ned
from app.services.luxian_0609.extended_document import antimicrobial_family as amf
from app.services.luxian_0609.extended_document import critical_value_family as cvf
from tests.unit.test_luxian_0609_p0_extended_doc_fixes import _run_rules
from tests.unit.test_luxian_0609_s3_extended_doc_fixes import (
    _TargetedSpecialApprovalClient,
)


# =====================================================================
# 1a. P1 · 危急值兜底 LLM 语义匹配与 Python 硬边界（零手写中文正则）
# =====================================================================


class _CvMatchingStubClient:
    def __init__(self, results_payload: list[dict[str, str]]) -> None:
        self._payload = results_payload
        self.calls: list[str] = []

    async def generate(self, prompt: str, **kwargs):
        self.calls.append(prompt)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({"results": self._payload}, ensure_ascii=False)
                    }
                }
            ],
            "usage": {"prompt_tokens": 30, "completion_tokens": 15, "total_tokens": 45},
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        "血钾危急值 2.8，未予补钾",
        "血钾危急值 2.8，若再次下降再予补钾",
        "血钾危急值 2.8，暂未予补钾，不予处理",
        "收到血钾危急值，尚未处理，等待医师",
        "当时尚未处理；10:20 已静脉补钾",
        "接血钾危急值2.50mmol/L，暂未复查，已予补钾处理。",
        "若复查仍低再予补钾，目前已予口服氯化钾补钾。",
    ],
)
async def test_codex_r2_1a_affirmative_critical_value_handling_clause_semantics(
    body: str,
) -> None:
    # 无显式主键且无 LLM 客户端时，普通病程绝不靠手写中文正则自动绑定危急值事件。
    lab_row = {
        "document_id": "li-k1",
        "test_id": "t-k1",
        "item_name": "钾离子",
        "result": "2.8",
        "abnormal_indicator": "PL",
        "report_time": "2026-06-01 08:00:00",
    }
    lab_item = cvf._critical_value_item_from_row(lab_row)
    course_rows = [
        ("daily_course_record", "d", {"record_content": body, "record_time": "2026-06-01 10:00:00"})
    ]
    records, written_times, actions, *_, usage = await cvf._resolve_course_and_crisis_records(
        course_rows=course_rows,
        lab_rows=[lab_row],
        lab_items=[lab_item],
        llm_client=None,
    )
    assert records == {}
    assert written_times == {}
    assert actions == ()
    assert usage[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "title,content,llm_status,quote,expected_status",
    [
        ("危急值处理记录", "血钾危急值 2.8，未予补钾", "not_found", "", "non_compliant"),
        ("日常病程记录", "血钾危急值 2.8，未予补钾", "not_found", "", "non_compliant"),
        ("危急值处理记录", "血钾危急值 2.8，若再次下降再予补钾", "not_found", "", "non_compliant"),
        ("日常病程记录", "血钾危急值 2.8，若再次下降，再予补钾", "not_found", "", "non_compliant"),
        ("危急值处理记录", "收到血钾危急值，尚未处理，等待医师", "not_found", "", "non_compliant"),
        (
            "危急值处理记录",
            "血钾危急值 2.8，当时尚未处理；10:20 已静脉补钾",
            "matched",
            "10:20 已静脉补钾",
            "compliant",
        ),
        (
            "日常病程记录",
            "血钾危急值 2.8mmol/L，当时尚未处理；10:20 已静脉补钾",
            "matched",
            "10:20 已静脉补钾",
            "compliant",
        ),
        # 幻觉引文未逐字命中原文时，Python 硬边界必须 fail-closed 拦截并隔离为 technical_error（A02）。
        (
            "日常病程记录",
            "血钾危急值 2.8，未予补钾",
            "matched",
            "已静脉补钾 1.5g",
            "technical_error",
        ),
    ],
)
async def test_codex_r2_1a_crisis_rules_end_to_end_negated_conditional_and_executed(
    title: str, content: str, llm_status: str, quote: str, expected_status: str
) -> None:
    rows = {
        "labtest_master": ({"test_id": "t-k1", "labtest_subject": "电解质"},),
        "labtest_item_report": (
            {
                "document_id": "li-k1",
                "test_id": "t-k1",
                "item_name": "钾离子",
                "result": "2.8",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 08:00:00",
            },
        ),
        "crisis_value_record": (),
        "daily_course_record": (
            {
                "document_id": "dc-1",
                "document_title": title,
                "record_time": "2026-06-01 08:20:00",
                "record_content": content,
            },
        ),
        "evaluation_context.horizon": (
            {"horizon_date": "2026-06-03", "horizon_datetime": "2026-06-03 10:00:00", "basis": "discharge_date"},
        ),
    }
    client = _CvMatchingStubClient(
        [
            {
                "event_id": "E1",
                "status": llm_status,
                "doc_id": "D1" if llm_status == "matched" else "",
                "evidence_quote": quote,
            }
        ]
    )
    _, finals = await _run_rules(("LX0609-06-04-01", "LX0609-06-04-02"), rows, llm_client=client)
    timing = finals["LX0609-06-04-01"]
    if expected_status == "technical_error":
        assert (timing["status"], timing["reason_code"]) == ("technical_error", "model_invalid_output")
        assert (finals["LX0609-06-04-02"]["status"], finals["LX0609-06-04-02"]["reason_code"]) == (
            "technical_error",
            "model_invalid_output",
        )
    else:
        assert (timing["status"], timing["reason_code"]) == (
            ("compliant", "requirement_within_threshold")
            if expected_status == "compliant"
            else ("not_applicable", "eligibility_not_met")
        )
        assert finals["LX0609-06-04-02"]["status"] == expected_status


# =====================================================================
# 1b. P1 · 危急值匹配硬边界（逐字引文、时间因果窗、多报告隔离）
# =====================================================================


@pytest.mark.parametrize(
    "body,doc_time,payload_entry,expected_count,expected_status",
    [
        # 逐字命中原文 + 24h 因果窗内 -> 放行 matched
        (
            "血钾 2.8，已静脉补钾，血糖 2.5 mmol/L",
            "2026-06-01 08:30:00",
            {"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钾 2.8，已静脉补钾"},
            1,
            "matched",
        ),
        # 幻觉引文未出现在原文中 -> 硬边界拦截并隔离为 technical_error（A02）
        (
            "血钾 2.8，已静脉补钾，血糖 2.5 mmol/L",
            "2026-06-01 08:30:00",
            {"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钾 2.5 已补钾"},
            1,
            "technical_error",
        ),
        # 引文过短（<4 字符） -> 硬边界拦截并隔离为 technical_error（A02）
        (
            "血钾 2.8，已静脉补钾",
            "2026-06-01 08:30:00",
            {"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "已补钾"},
            1,
            "technical_error",
        ),
        # 文书早于报告时间 -> 不进入 24h 候选窗
        (
            "血钾 2.8，已静脉补钾",
            "2026-06-01 07:59:00",
            {"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钾 2.8，已静脉补钾"},
            0,
            None,
        ),
        # 文书超过报告后 24h -> 不进入候选窗
        (
            "血钾 2.8，已静脉补钾",
            "2026-06-02 08:01:00",
            {"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钾 2.8，已静脉补钾"},
            0,
            None,
        ),
        # 模型返回 ambiguous -> 保留歧义阻断信号
        (
            "危急值已处理",
            "2026-06-01 08:30:00",
            {"event_id": "E1", "status": "ambiguous", "doc_id": "", "evidence_quote": ""},
            1,
            "ambiguous",
        ),
    ],
)
def test_codex_r2_1b_value_match_is_bound_to_nearest_lab_item_label(
    body: str,
    doc_time: str,
    payload_entry: dict[str, str],
    expected_count: int,
    expected_status: str | None,
) -> None:
    from datetime import datetime
    from app.services.luxian_0609.extended_document.critical_value_llm_matching import (
        build_critical_value_matching_chunks,
        validate_critical_value_chunk_payload,
    )

    lab_row = {
        "document_id": "li-k1",
        "test_id": "t-k1",
        "item_name": "钾离子",
        "result": "2.8",
        "abnormal_indicator": "PL",
        "report_time": "2026-06-01 08:00:00",
    }
    lab_item = cvf._critical_value_item_from_row(lab_row)
    chunks = build_critical_value_matching_chunks(
        unmatched_events=[("test_id:t-k1", datetime(2026, 6, 1, 8, 0, 0), [(lab_row, lab_item)])],
        candidate_docs=[
            (
                "daily_course_record",
                "ref-d1",
                datetime.fromisoformat(doc_time),
                "日常病程记录",
                body,
                None,
            )
        ],
    )
    if not chunks:
        assert expected_count == 0
        return
    decisions = validate_critical_value_chunk_payload(chunks[0], {"results": [payload_entry]})
    assert len(decisions) == expected_count
    if expected_status is not None:
        assert decisions[0].status == expected_status
        if expected_status == "technical_error":
            assert decisions[0].validation_code == "evidence_grounding_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["日常病程记录", "危急值处理记录"])
async def test_codex_r2_1b_two_potassium_reports_glucose_2_5_never_credits_second_potassium(
    title: str,
) -> None:
    """Codex Round-2 精确反例：2 份血钾报告（2.8 与 2.5），病程仅处理血钾 2.8 且提及血糖 2.5 mmol/L。"""
    rows = {
        "labtest_master": (
            {"test_id": "t-k1", "labtest_subject": "电解质"},
            {"test_id": "t-k2", "labtest_subject": "电解质"},
        ),
        "labtest_item_report": (
            {
                "document_id": "li-k1",
                "test_id": "t-k1",
                "item_name": "钾离子",
                "result": "2.8",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 08:00:00",
            },
            {
                "document_id": "li-k2",
                "test_id": "t-k2",
                "item_name": "钾离子",
                "result": "2.5",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 10:00:00",
            },
        ),
        "crisis_value_record": (),
        "daily_course_record": (
            {
                "document_id": "dc-1",
                "document_title": title,
                "record_time": "2026-06-01 10:30:00",
                "record_content": "血钾 2.8 mmol/L，已静脉补钾，动态复查；同日测血糖 2.5 mmol/L。",
            },
        ),
        "evaluation_context.horizon": (
            {"horizon_date": "2026-06-03", "horizon_datetime": "2026-06-03 10:00:00", "basis": "discharge_date"},
        ),
    }
    client = _CvMatchingStubClient(
        [
            {
                "event_id": "E1",
                "status": "matched",
                "doc_id": "D1",
                "evidence_quote": "血钾 2.8 mmol/L，已静脉补钾",
            },
            {
                "event_id": "E2",
                "status": "not_found",
                "doc_id": "",
                "evidence_quote": "",
            },
        ]
    )
    _, finals = await _run_rules(("LX0609-06-04-01", "LX0609-06-04-02"), rows, llm_client=client)
    timing = finals["LX0609-06-04-01"]
    assert (timing["status"], timing["reason_code"]) == ("not_applicable", "eligibility_not_met")
    assert [event["outcome"] for event in timing["customer_display_facts"]["event_results"]] == [
        "timely",
        "unhandled",
    ]
    assert finals["LX0609-06-04-02"]["status"] == "non_compliant"
    outcomes_by_time = {
        ev["report_time"]: ev["outcome"]
        for ev in finals["LX0609-06-04-02"]["customer_display_facts"]["event_results"]
    }
    assert outcomes_by_time == {
        "2026-06-01 08:00:00": "handled",
        "2026-06-01 10:00:00": "unhandled",
    }


# =====================================================================
# 2. P1 · 特殊级抗菌药 05-01-06 连续文书发言人切换守卫
# =====================================================================


@pytest.mark.parametrize(
    "text,quote,expected",
    [
        # Codex Round-2 精确反例：感染科专家段后切换为临床药师/临床药学会诊/非授权发言人
        (
            "感染科副主任医师意见：病情待查。\n临床药师会诊意见：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        (
            "感染科副主任医师意见：病情待查。\n临床药师会诊意见：同意使用美罗培南。",
            "临床药师会诊意见：同意使用美罗培南。",
            False,
        ),
        (
            "感染科副主任医师意见：病情待查。\n临床药师：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        (
            "感染科副主任医师意见：病情待查。\n临床药学会诊：同意使用。",
            "同意使用",
            False,
        ),
        (
            "感染科副主任医师意见：病情待查。临床药师会诊意见：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        (
            "感染科副主任医师意见：病情待查。\n药师会诊意见：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        (
            "感染科副主任医师意见：病情待查。\n药学部：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        (
            "感染科副主任医师意见：病情待查。\n经治医师：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        (
            "感染科副主任医师意见：病情待查。\n呼吸科副主任医师：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        (
            "感染科副主任医师意见：病情待查。呼吸科副主任医师意见：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        (
            "专家会诊：病情待查。\n临床药师：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        # 扩展上下文（>80字）内切换非授权发言人同样必须拒绝
        (
            "故请ICU合成甲主任医师行抗生素使用权限会诊，患者反复发热，炎症指标偏高，目前抗感染方案待评估，暂继续观察生命体征及痰培养药敏回报情况。\n"
            "临床药师会诊意见：同意使用美罗培南。",
            "同意使用美罗培南",
            False,
        ),
        # 申请单+副高意见但引文自身夹带后续临床药师切换
        (
            "本病人建议使用【注射用美罗培南】,使用目的为:治疗-内科-经验。合成甲副主任医师会诊意见:病情待查。临床药师:同意使用美罗培南。",
            "合成甲副主任医师会诊意见:病情待查。临床药师:同意使用美罗培南。",
            False,
        ),
        # 关键正向保护：C04（授权专家句内提及“请临床药学会诊后”）必须保持 True
        (
            "感染科张某副主任医师会诊意见：抗感染效果不佳，请临床药学会诊后同意加用万古霉素联合抗感染。",
            "请临床药学会诊后同意加用万古霉素联合抗感染",
            True,
        ),
        # 关键正向保护：#02/#04/#05/#09 真实结构必须保持 True
        (
            "鉴于临床药学会诊意见,故请ICU合成甲主任医师行抗生素使用权限会诊,"
            "经会诊后指出:2025-12-14 痰培养肺炎克雷伯菌多耐。故同意使用美罗培南加强抗感染治疗。",
            "同意使用美罗培南加强抗感染治疗",
            True,
        ),
        (
            "感染性疾病科合成乙,2026-04-07,09:59:00病史敬悉同意使用，美罗培南加强抗感染。",
            "同意使用，美罗培南加强抗感染",
            True,
        ),
        (
            "请会诊执行记录\n临床药学会诊后建议给予美罗培南抗感染，故邀请重症医学科合成丙医生协助诊治：患者重症肺部感染，同意使用美罗培南加强抗感染。",
            "同意使用美罗培南加强抗感染",
            True,
        ),
        (
            "本病人建议使用【注射用美罗培南】,使用目的为:治疗-内科-经验。合成丁副主任医师会诊意见:同意升级抗生素为美罗培南。",
            "合成丁副主任医师会诊意见:同意升级抗生素为美罗培南。",
            True,
        ),
    ],
)
def test_codex_r2_2_special_approval_blocks_non_authorized_speaker_switch(
    text: str, quote: str, expected: bool
) -> None:
    assert amf._special_approval_by_authorized_expert(text, quote) is expected


@pytest.mark.asyncio
async def test_codex_r2_2_special_antimicrobial_end_to_end_rejects_pharmacist_paragraph_after_id_expert() -> None:
    rows = {
        "inpat_drug_order": (
            {
                "document_id": "ord-m",
                "order_id": "O-M",
                "generic_name": "注射用美罗培南",
                "drug_apply_method": "静脉滴注",
                "order_status": "已执行",
                "planned_start_datetime": "2026-07-05 12:00:00+08:00",
            },
        ),
        "consultation_record": (
            {
                "document_id": "cons-mixed",
                "document_title": "请会诊执行记录",
                "record_time": "2026-07-05 10:00:00",
                "record_content": (
                    "感染科副主任医师意见：病情待查。\n"
                    "临床药师会诊意见：同意使用美罗培南。"
                ),
            },
        ),
        "evaluation_context.horizon": ({"horizon_date": "2026-07-10", "basis": "discharge_date"},),
    }
    client = _TargetedSpecialApprovalClient({"美罗培南": "同意使用美罗培南"})
    _, finals = await _run_rules(("LX0609-05-01-06",), rows, llm_client=client)
    assert finals["LX0609-05-01-06"]["status"] == "non_compliant"
    assert finals["LX0609-05-01-06"]["reason_code"] == "required_document_missing"


# =====================================================================
# 3. P2 · 转科记录 10-02-02/01：transfer_date 晚于医嘱日期不得满足本次医嘱
# =====================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_id", ["LX0609-10-02-02", "LX0609-10-02-01"])
@pytest.mark.parametrize(
    "record_time,transfer_date",
    [
        ("2026-06-27 09:30:00", "2026-06-28"),  # 医嘱前、书写日早于声明转科日
        ("2026-06-27 10:01:00", "2026-06-28"),  # 医嘱后、书写日早于声明转科日（Codex Round-2 精确反例）
        ("2026-06-29 08:00:00", "2026-06-29"),  # 超出医嘱 24h 日期边界的后续事件转科日
        (None, "2026-06-28"),  # 缺书写时间但显式标注次日 transfer_date，不得误判为 time_unknown
    ],
)
async def test_codex_r2_3_single_transfer_future_transfer_date_never_satisfies_order(
    rule_id: str, record_time: str | None, transfer_date: str
) -> None:
    out_row: dict[str, object] = {"document_id": "U-NEXT", "transfer_date": transfer_date}
    if record_time is not None:
        out_row["record_time"] = record_time
    rows = {
        "inpat_registration": (
            {"admission_datetime": "2026-06-20 08:00:00", "discharge_datetime": "2026-07-05 10:00:00"},
        ),
        "inpat_nondrug_order": (
            {
                "order_id": "O1",
                "order_name": "转入内四科",
                "order_status": "核实",
                "prescribed_datetime": "2026-06-27 10:00:00",
            },
        ),
        "transfer_in_record": ({"document_id": "I1", "record_time": "2026-06-27 10:28:16"},),
        "transfer_out_record": (out_row,),
        "evaluation_context.horizon": (
            {
                "horizon_date": "2026-07-05",
                "horizon_datetime": "2026-07-05 10:00:00",
                "basis": "discharge_date",
                "task_frozen_date": "2026-07-10",
            },
        ),
    }
    _, finals = await _run_rules((rule_id,), rows)
    assert finals[rule_id]["status"] == "non_compliant"
    assert finals[rule_id]["reason_code"] == "required_document_missing"
    if rule_id == "LX0609-10-02-02":
        assert finals[rule_id]["customer_display_facts"]["transfer_out_associated"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("record_time", ["2026-06-27 09:30:00", "2026-06-27 10:01:00"])
async def test_codex_r2_3_multi_transfer_future_transfer_date_never_satisfies_today_order(
    record_time: str,
) -> None:
    rows = {
        "inpat_nondrug_order": (
            {"order_id": "O1", "order_name": "转入ICU", "order_status": "核实", "prescribed_datetime": "2026-06-23 16:32:26"},
            {"order_id": "O2", "order_name": "转入内四科", "order_status": "核实", "prescribed_datetime": "2026-06-27 10:00:00"},
        ),
        "transfer_in_record": (
            {"document_id": "I1", "record_time": "2026-06-23 17:03:00"},
            {"document_id": "I2", "record_time": "2026-06-27 10:28:16"},
        ),
        "transfer_out_record": (
            {"document_id": "U1", "record_time": "2026-06-23 16:33:00"},
            {"document_id": "U2-NEXT", "record_time": record_time, "transfer_date": "2026-06-28"},
        ),
    }
    _, finals = await _run_rules(("LX0609-10-02-02",), rows)
    assert finals["LX0609-10-02-02"]["status"] == "non_compliant"
    assert finals["LX0609-10-02-02"]["reason_code"] == "required_document_missing"


@pytest.mark.asyncio
async def test_codex_r2_3_unrelated_future_transfer_date_record_does_not_conflict_with_current_record() -> None:
    rows = {
        "inpat_nondrug_order": (
            {"order_id": "O1", "order_name": "转入内四科", "order_status": "核实", "prescribed_datetime": "2026-06-27 10:00:00"},
        ),
        "transfer_in_record": ({"document_id": "I1", "record_time": "2026-06-27 10:28:16"},),
        "transfer_out_record": (
            {"document_id": "U1-CUR", "record_time": "2026-06-27 10:05:00", "transfer_date": "2026-06-27"},
            {"document_id": "U2-FUTURE", "record_time": "2026-06-27 10:10:00", "transfer_date": "2026-06-28"},
        ),
    }
    _, finals = await _run_rules(("LX0609-10-02-02",), rows)
    assert finals["LX0609-10-02-02"]["status"] == "compliant"
    assert finals["LX0609-10-02-02"]["reason_code"] == "requirement_satisfied"


# =====================================================================
# 4. Acceptance Matrix max_llm_calls_per_rule 对齐校验
# =====================================================================


def test_codex_r2_4_acceptance_matrix_aligns_retry_rules_to_max_2_llm_calls() -> None:
    matrix_path = (
        Path(__file__).resolve().parents[2]
        / "app"
        / "data"
        / "luxian_0609_acceptance_matrix.json"
    )
    payload = json.loads(matrix_path.read_text(encoding="utf-8"))
    by_id = {rule["rule_id"]: rule for rule in payload["rules"]}
    for rule_id in ("LX0609-06-02-02", "LX0609-06-02-03", "LX0609-01-01-02"):
        rule = by_id[rule_id]
        assert rule["max_llm_calls_per_rule"] == 2
        assert rule["semantic_contract"]["max_llm_calls_per_rule"] == 2
