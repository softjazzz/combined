"""三种格式共用的签署内容投影。合成的姓名、时间、数字和内部字段。"""

from dataclasses import replace
from datetime import datetime
from io import BytesIO

import fitz
import pytest
from docx import Document

from app.services.mdt_material.draft import sentence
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


@pytest.mark.parametrize("scene", ["internal", "remote"])
@pytest.mark.parametrize(
    "text",
    [
        "是否需要停用丙药？",
        "是否应停用丙药？",
        "讨论是否调整抗凝方案",
        "请评估是否行手术治疗",
        "建议评估手术指征",
        "建议多学科讨论后续方案",
        "建议进一步完善检查明确诊断",
        "会诊意见：建议停用丙药并复查血常规",
    ],
)
def test_signed_content_is_not_blocked_by_semantic_directive_regex_on_export(scene, text):
    """MDT-SIMPLIFY-03：签署后的正文与原始报告不再因自然语言语义正则阻断导出。"""
    m = replace(material(), scene=scene)
    m.content["discussion_points"] = [dict(text=text, origin="doctor")]
    view = build_export_view(m, ExportOptions("text", m.revision))
    assert text in render_export(view, "text").decode()


def test_missing_checklist_is_not_presented_as_missing_evidence():
    m = material()
    m.content["dept_focus"] = [
        dict(dept="肿瘤科", items=[], empty_reason="专科核对清单未配置"),
        dict(dept="其他科室", items=[]),
    ]
    view = build_export_view(m, ExportOptions("text", m.revision))
    text = render_export(view, "text").decode()
    assert "肿瘤科 · 专科核对清单未配置" in text and "其他科室 · 未列出专科要点" in text


@pytest.mark.parametrize("appendix", [False, True])
def test_projection_uses_signed_fields_and_preserves_numeric_cells(appendix):
    m = material()
    m.content["data_alerts"][0]["acknowledged"] = True
    view = build_export_view(m, ExportOptions("text", 10, appendix))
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


def test_draft_removes_only_explicit_references_and_keeps_clinical_codes():
    codes = "诊断编码 Q21.0、F32、X12、L20、O80、Q21，诊断编码（Q21），另见（F32.1）。"
    codes += "诊断为合成病（L20），拟诊合成病(F32)。"
    raw = f"【F001、X03】{codes}（证据：L01、O01）[Q01]引用编号：F012"
    assert sentence(raw, "dx-1")["text"] == codes


def test_removing_internal_coordinates_cannot_reassemble_external_identifiers_or_dates():
    signed = material()
    signed.content["summary"] = [dict(text="合【F012】成甲于4[rule_id=abc99]/5复核。")]
    view = build_export_view(signed, ExportOptions("text", 10))
    assert "[已脱敏]于入院第 5 天复核。" in view.sections[0].paragraphs


@pytest.mark.parametrize("fmt", ["text", "docx", "pdf"])
def test_signed_scores_codes_and_dates_round_trip_without_internal_coordinates(fmt):
    signed = material()
    signed.content["summary"] = [
        dict(text="于4/5复核，肌力 4/5，合成评分 3/10。[F012、X03]"),
        dict(text="诊断编码 Q21.0、F32、L20.9。rule_id=abc99【O01】"),
        dict(
            text="术后第1-2日复核。术后1-2日复查。甲药每次1片，疗程5-7日。住院第 3-5 日，左侧肌力相当于 3/5，肌力维持于 3/5，评分维持于 3/10。诊断为甲病（L20）、乙病（F32）。诊断为合成病（L20）（F001）。诊断为合成病（L20）（X01）。记录见 F012、X03。"
        ),
        dict(text="患者家住合成大道123号。患者住于合成县合成村三组。新发胸闷，病案 No. A-12345。住院流水号：XY123。"),
    ]
    view = build_export_view(signed, ExportOptions(fmt, 10))
    data = render_export(view, fmt)
    if fmt == "docx":
        text = "".join(p.text for p in Document(BytesIO(data)).paragraphs)
    elif fmt == "pdf":
        with fitz.open(stream=data, filetype="pdf") as pdf:
            text = "".join(page.get_text() for page in pdf)
    else:
        text = data.decode()
    text = "".join(text.split())
    assert "于入院第5天复核，肌力4/5，合成评分3/10。" in text
    assert "诊断编码Q21.0、F32、L20.9。" in text
    assert "术后第1-2日复核。术后1-2日复查。甲药每次1片，疗程5-7日。住院第3-5日，左侧肌力相当于3/5，肌力维持于3/5，评分维持于3/10。" in text
    assert "诊断为甲病（L20）、乙病（F32）。诊断为合成病（L20）。诊断为合成病（L20）。记录见。" in text
    assert not any(
        token in text
        for token in (
            "F012",
            "X03",
            "X01",
            "O01",
            "abc99",
            "于4/5",
            "合成大道",
            "合成村",
            "A-12345",
            "XY123",
        )
    )


def test_ambiguous_fraction_blocks_only_non_internal_scenes():
    signed = material()
    signed.content["course"] = [dict(text="合成项 4/5。")]
    for scene in ("remote", "external"):
        with pytest.raises(ExportBlocked):
            build_export_view(replace(signed, scene=scene), ExportOptions("text", 10))
    view = build_export_view(replace(signed, scene="internal"), ExportOptions("text", 10))
    assert "合成项 4/5。" in render_export(view, "text").decode()


@pytest.mark.parametrize("scene", ["remote", "external"])
@pytest.mark.parametrize("fmt", ["text", "docx", "pdf"])
def test_phase55_export_roundtrip_durations_comma_codes_residence_and_slashed_ids(scene, fmt):
    signed = replace(material(), scene=scene)
    signed.content["summary"] = [
        dict(text="住地：合成西苑一期。新发胸闷，病案号：A/123456。"),
        dict(text="症状已持续达5-7日。每隔1-2日复查。术后1-2日复查。"),
        dict(text="诊断为甲病（L20），乙病（F32）。引文见 X03。"),
    ]
    view = build_export_view(signed, ExportOptions(fmt, 10))
    data = render_export(view, fmt)
    if fmt == "docx":
        text = "".join(p.text for p in Document(BytesIO(data)).paragraphs)
    elif fmt == "pdf":
        with fitz.open(stream=data, filetype="pdf") as pdf:
            text = "".join(page.get_text() for page in pdf)
    else:
        text = data.decode()
    compact = "".join(text.split())
    assert "合成西苑一期" not in compact and "/123456" not in compact and "X03" not in compact
    assert "症状已持续达5-7日。每隔1-2日复查。术后1-2日复查。" in compact
    assert "诊断为甲病（L20），乙病（F32）。" in compact


@pytest.mark.parametrize("scene", ["internal", "remote", "external"])
@pytest.mark.parametrize("fmt", ["text", "docx", "pdf"])
def test_signed_v3_export_includes_specimen_and_mdt_opinion(scene, fmt):
    """MDT-SIMPLIFY-03：新版六部分导出正确包含标本列与医生填写的第六部分 MDT 讨论意见，且不因正则误拦原始报告结论。"""
    signed = replace(material(), scene=scene)
    signed.content["schema_version"] = "mdt-v3"
    signed.content["patient_info"] = {
        "department": "内科",
        "sex": "女",
        "age": "70岁",
        "admission_time": "2026-04-01T12:00:00+08:00",
        "hospital_days": 3,
    }
    signed.content["labs"] = [
        dict(
            item_name="细菌结果（质谱法）1：",
            specimen="尿液",
            value="粪肠球菌",
            unit="",
            reference_range="—",
            abnormal_indicator="阳性",
        )
    ]
    signed.content["exams"][0]["conclusion"] = "建议结合临床复查胸部 CT"
    signed.content["mdt_opinion"] = dict(
        block_id="b-opinion-1",
        text="经多学科讨论，优先控制泌尿系感染并择期复查影像。",
        fact_ids=[],
        inferred=False,
    )
    view = build_export_view(signed, ExportOptions(fmt, 10))
    data = render_export(view, fmt)
    assert isinstance(data, bytes) and len(data) > 0
    if fmt == "text":
        txt = data.decode()
        assert "一、患者基本情况" in txt
        assert "六、MDT 讨论意见" in txt
        assert "尿液" in txt
        assert "经多学科讨论，优先控制泌尿系感染并择期复查影像。" in txt
