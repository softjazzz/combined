"""三种格式共用的签署内容投影。合成的姓名、时间、数字和内部字段。"""

from datetime import datetime

import pytest

from app.services.mdt_material.export import (
    ExportOptions,
    ReviewedMaterial,
    build_export_view,
    render_export,
)
from app.services.mdt_material.export_types import ExportBlocked


def material():
    admission = datetime(2026, 4, 1, 12)
    block = {
        "text": "合成甲于2026年4月2日复核。",
        "ai_original": "旧文",
        "fact_ids": ["X01"],
    }
    content = dict(
        title=block,
        departments=["内科"],
        summary=[block],
        course=[],
        key_findings=[],
        labs=[
            dict(
                item_name="合成甲项目",
                value="10-12",
                reference_range="01-02",
                row_id="旧文",
            )
        ],
        exams=[
            dict(
                report_time="2026-04-01T10:00:00+08:00",
                conclusion="医师：模拟乙，合成甲复查",
            )
        ],
        data_alerts=[dict(block, is_error=True)],
        diagnoses=[],
        orders=[dict(drug_name="合成制剂", dose="1/2", unit="片", frequency="qd")],
        treatment=[],
        prior_consults=[],
        discussion_points=[dict(block, origin="doctor")],
        issues=[
            dict(
                point_index=1,
                conflict=block,
                evidence=[block],
                ask_departments=["内科"],
            )
        ],
        dept_focus=[dict(dept="内科", items=[dict(block, check="检查")])],
        gaps=dict(qc=[], department_checklist=[]),
        warnings=[],
        extra_hints=[dict(text="模拟乙医师补充提示。")],
        rule_hints=[dict(block, applicable=False, rule_id="旧文")],
        replay_comparison="实际答案",
    )
    return ReviewedMaterial(
        content,
        3,
        10,
        "remote",
        "replay",
        admission,
        admission,
        "已由科主任审核。",
        "主管医师",
        "内科",
        datetime(2026, 12, 1, 10),
        ("合成甲",),
        ("模拟乙",),
    )


@pytest.mark.parametrize("appendix", [False, True])
def test_projection_uses_signed_fields_and_preserves_numeric_cells(appendix):
    view = build_export_view(material(), ExportOptions("text", 10, appendix))
    text = render_export(view, "text").decode()
    for forbidden in (
        "合成甲",
        "模拟乙",
        "2026-04",
        "2026年",
        "旧文",
        "X01",
        "实际答案",
    ):
        assert forbidden not in text
    assert "入院第 2 天复核" in text and "入院第 1 天 10:00" in text
    assert "疑为记录错误，已阅" in text
    assert ("补充提示" in text) is appendix
    assert ("用药风险，本例不适用" in text) is appendix
    assert "合成制剂\t1/2\t片\tqd" in text
    assert "项目\t10-12\t—\t01-02" in text


def test_revision_mismatch_cannot_project_another_version():
    with pytest.raises(ExportBlocked):
        build_export_view(material(), ExportOptions("docx", 9))
