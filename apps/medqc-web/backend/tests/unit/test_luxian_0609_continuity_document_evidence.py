"""交接、转科及阶段小结不能凭模板、空文书、提交时刻判定合规。"""
from datetime import timedelta

import pytest

from app.services.material_review import material_review
from app.services.luxian_0609.extended_document.physician_handoff import evaluate_physician_handoff
from test_luxian_0609_physician_handoff import _daily
from test_luxian_0609_stage_summary_timeliness import START, document, final_result
from test_luxian_0609_transfer_timeliness_closure import RULE, PRESENCE, order, record, run


@pytest.mark.parametrize(("change", "expected"), [
    ({}, "compliant"),
    ({"record_content": ""}, "data_gap"),
    ({"record_content": "请填写相关内容"}, "data_gap"),
    ({"record_time": None, "submit_datetime": "2026-08-22 10:00:00"}, "data_gap"),
    ({"record_time": None, "handover_time": "2026-08-22 10:00:00"}, "compliant"),
])
def test_handover_requires_real_record_and_business_time(change, expected):
    # MEDQC-611 U1 废除病程签名差异推断经治变更；改用显性接管变更事件测试接班文书与业务时间保护。
    with material_review():
        outcome = evaluate_physician_handoff(
            physician_change_rows=[],
            physician_change_error="source_unavailable",
            nondrug_order_rows=[], nondrug_order_error="source_unavailable",
            daily_course_rows=[_daily(str(i), f"2026-08-{20 + i} 08:00:00", name)
                               for i, name in enumerate(("张甲", "张甲", "李乙", "李乙"))],
            daily_course_error="", daily_scope_complete=False,
            llm_takeover_events=[{"change_datetime": "2026-08-22 08:00:00", "old_physician_name": "张甲", "new_physician_name": "李乙"}],
            handoff_rows=[{"document_id": "A", "handoff_doctor": "张甲", "record_time": "2026-08-22 07:30:00",
                           "record_content": "交班时病情平稳，继续观察。"}],
            handoff_error="", handover_error="",
            handover_rows=[{"document_id": "B", "handover_doctor": "李乙", "record_time": "2026-08-23 08:00:00",
                            "record_content": "已接班，复核诊疗计划。", **change}],
        )
    assert outcome.final_state == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "timely", "present"), [
    ({"record_content": ""}, "data_gap", "data_gap"),
    ({"record_content": "请填写相关内容"}, "data_gap", "data_gap"),
    ({"record_content": "", "transfer_treatment_plan": "转入后复查胸片，调整治疗。"}, "compliant", "compliant"),
    # 方案 B（MEDQC-611 确认口径）：转科文书完成时限（10-02-01）在 record_time 缺失且无修订覆写/撤回重提风险时，
    # 采信有效 submit_datetime 对称判定合规与超时。
    ({"record_time": None, "submit_datetime": "2026-06-01 10:00:00"}, "compliant", "compliant"),
    ({"record_datetime": "2026-06-03 09:00:00"}, "data_gap", "compliant"),
])
async def test_transfer_interval_and_document_presence_consume_distinct_evidence(change, timely, present):
    incoming = {**record(identifier="I1"), **change}
    with material_review():
        for rule, expected in ((RULE, timely), (PRESENCE, present)):
            saved, _, execution = await run([order()], [incoming], [record(identifier="O1")], rule=rule)
            assert saved["status"] == expected
            assert saved["reason_code"] == execution.decisions[0].reason_code


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "expected"), [
    ({}, "compliant"),
    ({"record_content": "请填写相关内容"}, "data_gap"),
    ({"record_time": None, "submit_datetime": START + timedelta(days=57)}, "data_gap"),
    ({"record_datetime": START + timedelta(days=58)}, "data_gap"),
])
async def test_two_stage_summary_periods_each_need_an_identifiable_record(change, expected):
    with material_review():
        result = await final_result({
            "inpat_registration": [{"admission_datetime": START}],
            "inpat_registration.discharge_horizon": [{"discharge_datetime": START + timedelta(days=65)}],
            "summary_record": [document(27), document(57, **change)],
        })
    assert result["status"] == expected
