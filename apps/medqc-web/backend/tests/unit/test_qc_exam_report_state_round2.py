"""病理和影像报告状态必须先于报告时间参与事件判断，只使用离线合成材料。"""

import pytest

from app.services.material_review import material_review
from test_luxian_0609_pathology_event_association import _rows, _run, SAMPLING, RESULT
from test_luxian_0609_pathology_report_completeness import RULE_ID as REPORT
from test_luxian_0609_native_exam_lab_execution import _Client, _fact_response
from test_qc_poc_material_to_verdict import exercise, imaging_rows, ORDER, at


pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("rule", [REPORT, SAMPLING, RESULT])
@pytest.mark.parametrize("state", ["已审核", "已发布", "暂存", "未发布", "审核中", "已撤回"])
async def test_pathology_report_workflow_applies_to_all_three_decisions(rule, state):
    rows = _rows()
    rows["pathology_exam_report"][0]["report_status"] = state
    with material_review():
        result = await _run(rows, rule)
    released = state in ("已审核", "已发布")
    assert result["status"] == ("compliant" if released else "data_gap")
    assert result["_llm_call_count"] == int(released and rule != REPORT)


@pytest.mark.parametrize("change", [
    {"document_title": "胸部CT（已撤回）"}, {"document_status": "暂存"}, {"document_status": "已审核"},
])
@pytest.mark.parametrize("linked", [False, True])
async def test_exam_reason_uses_only_independently_valid_time_anchors(change, linked):
    rule = "LX0609-06-01-02"
    rows = imaging_rows()
    rows["exam_item_report"][0].update(change)
    rows[ORDER][0].update(prescribed_datetime=at(8))
    if not linked:
        rows.pop("exam_master")
    rows["daily_course_record"][0].update(record_time=at(7), record_content="因咳嗽拟行胸部CT检查，排查肺炎。")
    model = _Client([_fact_response((rule,))] * 4)
    result = (await exercise((rule,), rows, model))[rule]
    if linked or change.get("document_status") == "已审核":
        assert result["status"] == "compliant"
    else:
        assert result["status"] == "data_gap"
