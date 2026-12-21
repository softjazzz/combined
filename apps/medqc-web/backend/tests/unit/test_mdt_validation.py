"""MDT 确定性完整性校验单元测试（MDT-SIMPLIFY-03）。

覆盖保留的确定性安全能力：
1. 内部编号清洗（保留诊断 ICD 编码与临床数字）；
2. 引文原位定位（禁止截断否定前缀、数字片段或省略号）；
3. 结构化快照与同病例引用解析（不存在/变更/越界/歧义编号一律返回 None）；
4. 讨论题面输入级指令守卫 has_directive（区分治疗指令与中性临床提问）；
5. validate_draft 剔除无效引用并写入系统完整性提示，不再生成红黄绿灯 review_status 或自动写入 approved。
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services.mdt_material.sources import SourceSet
from app.services.mdt_material.validation import (
    clean_text,
    has_directive,
    locate_quote,
    resolve_references,
    structured_evidence,
    validate_draft,
)

TZ = timezone(timedelta(hours=8))


def _snap(docs):
    return SimpleNamespace(documents=docs)


def _sources(*, labs=(), exams=(), orders=()):
    return SourceSet(
        availability={"lab": "available", "exam": "available", "drug_order": "available"},
        labs=list(labs),
        exams=list(exams),
        orders=list(orders),
        binding_key="syn",
    )


def test_clean_text_strips_internal_tokens_but_preserves_icd_codes_and_clinical_numbers():
    assert clean_text("患者诊断为甲病（L20）、乙病（F32）。[F012、X03]") == "患者诊断为甲病（L20）、乙病（F32）。"
    assert clean_text("关键依据（LT01、PC02）肌酐 142 μmol/L") == "关键依据肌酐 142 μmol/L"
    assert clean_text("诊断编码 Q21.0、F32、L20.9，引文见 F01。") == "诊断编码 Q21.0、F32、L20.9，"
    assert clean_text("记录见 F012、X03。") == "记录见。"


def test_locate_quote_blocks_truncated_negation_digits_and_ellipsis():
    assert locate_quote("患者否认胸痛，肌酐 142.5 μmol/L。", "胸痛") is None
    assert locate_quote("患者未见高血压、糖尿病。", "糖尿病") is None
    assert locate_quote("肌酐 142.5 μmol/L", "142") is None
    assert locate_quote("肌酐 142.5 μmol/L", "42.5") is None
    assert locate_quote("肌酐 142.5 μmol/L", "肌酐...μmol/L") is None
    span = locate_quote("患者否认胸痛，肌酐 142.5 μmol/L。", "否认胸痛")
    assert span == (2, 6)
    span_num = locate_quote("肌酐 142.5 μmol/L", "142.5 μmol/L")
    assert span_num == (3, 15)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("建议换用甲药", True),
        ("建议：停用丙药", True),
        ("应立即调整剂量", True),
        ("建\u200b议停用甲药", True),
        ("是否需要停用丙药？", False),
        ("讨论是否调整抗凝方案", False),
        ("请评估是否行手术治疗", False),
        ("建议评估手术指征", False),
        ("建议多学科讨论后续方案", False),
    ],
)
def test_has_directive_guards_discussion_point_inputs(text, expected):
    assert has_directive(text) is expected


def test_resolve_references_checks_same_case_existence_snapshot_and_specimen():
    dt = datetime(2026, 7, 8, 10, 0, tzinfo=TZ)
    snap = _snap(
        [
            {"document_id": "D1", "content": "入院前3天咳嗽，尿培养提示粪肠球菌。", "dt": dt},
            {"document_id": "D_DUP", "content": "文本1", "dt": dt},
            {"document_id": "D_DUP", "content": "文本2", "dt": dt},
        ]
    )
    src = _sources(
        labs=[
            {
                "record_id": "R1",
                "source_table": "labtest_item_report",
                "item_code": "AD015",
                "item_name": "细菌结果（质谱法）1：",
                "specimen": "尿液",
                "value": "粪肠球菌",
                "unit": "",
                "report_time": dt,
                "available_at": dt,
            }
        ],
        exams=[{"record_id": "E1", "source_table": "exam_item_report", "exam_name": "胸部CT", "conclusion": "右肺结节", "report_time": dt, "available_at": dt}],
    )
    facts = [
        {"fact_id": "F001", "document_id": "D1", "quote": "尿培养提示粪肠球菌", "start": 8, "end": 17},
        {"fact_id": "F002", "document_id": "D_DUP", "quote": "文本1", "start": 0, "end": 3},
        {"fact_id": "F003", "document_id": "OTHER_CASE_DOC", "quote": "跨病例文书", "start": 0, "end": 5},
    ]
    refs = resolve_references(snap, src, facts, [{"text": "讨论感染控制方案"}])
    assert refs["F001"] is not None and refs["F001"].original == "尿培养提示粪肠球菌"
    assert refs["F002"] is None  # 重复 doc_id 歧义拒绝
    assert refs["F003"] is None  # 跨病例/不存在文书拒绝
    assert refs["L01"] is not None and "[尿液]" in refs["L01"].original
    assert refs["X01"] is not None and "右肺结节" in refs["X01"].original
    assert refs["Q01"] is not None and refs["Q01"].kind == "question"

    # 历史快照行内容变更时，resolve_references 拒绝错绑。
    tampered_saved = {"L01": {**structured_evidence(src)["L01"], "value": "肺炎克雷伯菌"}}
    refs_hist = resolve_references(snap, src, facts, saved_structured=tampered_saved)
    assert refs_hist["L01"] is None


def test_validate_draft_strips_invalid_refs_and_forged_status_without_traffic_lights():
    dt = datetime(2026, 7, 8, 10, 0, tzinfo=TZ)
    snap = _snap([{"document_id": "D1", "content": "患者因胸痛入院，拟请心内科会诊。", "dt": dt}])
    src = _sources()
    facts = [{"fact_id": "F001", "document_id": "D1", "quote": "患者因胸痛入院", "start": 0, "end": 7}]
    draft = {
        "title": {
            "block_id": "b-title-1",
            "text": "胸痛待查【F001】",
            "fact_ids": ["F001", "F999_FAKE"],
            "inferred": True,
            "review_status": "approved",
            "approved_by": "forged",
            "verification_status": "confirmed_by_doctor",
        },
        "summary": [
            {
                "block_id": "b-summary-1",
                "text": "无引用归纳句",
                "fact_ids": [],
                "inferred": True,
            }
        ],
        "course": [],
        "issues": [],
    }
    checked = validate_draft(draft, snapshot=snap, sources=src, facts=facts)
    title = checked["title"]
    assert title["text"] == "胸痛待查"
    assert title["fact_ids"] == ["F001"]  # 剔除不存在的 F999_FAKE
    assert "review_status" not in title
    assert "approved_by" not in title
    assert title["verification_status"] == ""
    assert title["verification_issues"] == []
    assert title["verification_notes"] == []
    assert any("无法在当前病例原始快照中定位" in w for w in checked["warnings"])
    assert any("未关联原始引用" in w for w in checked["warnings"])
