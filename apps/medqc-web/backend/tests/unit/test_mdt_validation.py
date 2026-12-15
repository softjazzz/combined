"""S6 只使用同次取材中的合成原文与指定证据行。"""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.mdt_material.validation import locate_quote, structured_evidence, validate_draft

CASES = {
    item["id"]: item
    for item in json.loads(
        (
            Path(__file__).resolve().parents[5] / "docs/superpowers/mdt-v1/fixtures/counterexamples.json"
        ).read_text("utf-8")
    )["cases"]
}


def test_location_maps_original_characters_and_rejects_joined_or_negation_clipped_quotes():
    original = "主诉：“胸 闷”\n好转。"
    start, end = locate_quote(original, '"胸闷"好转')
    assert original[start:end] == "“胸 闷”\n好转"
    assert locate_quote("未 诉胸闷。", "诉胸闷。") is None
    assert locate_quote("未见胸闷。", "胸闷。") is None
    assert locate_quote("诉胸闷。", "诉胸闷，") is None
    for key in ("joined-quote", "negation-flipped"):
        example = CASES[key]["input"]
        assert locate_quote(example["original"], example["quote"]) is None
    assert locate_quote("A" * 81, "A" * 81) is None
    assert locate_quote("15 mg", "5 mg") is None
    assert locate_quote("Dose 10 mg", "Dose 1") is None
    assert locate_quote("Dose 10 mg", "Dose 10") is None
    assert locate_quote("否认发热、咳嗽。", "咳嗽。") is None


AT = datetime(2026, 8, 3, 8, 0, tzinfo=timezone.utc)
LAB = dict(
    record_id="LAB-1",
    item_name="肌酐",
    item_code="CREA",
    report_time=AT,
    value="142",
    unit="μmol/L",
    reference_range="41-81",
    abnormal_indicator="H",
)
ORDER = dict(record_id="DRUG-1", drug_name="甲", prescribed_datetime=AT, dose="10", unit="mg")
EXAM = dict(record_id="EXAM-1", exam_name="心脏超声", report_time=AT, conclusion="LVEF 38%")
SOURCES = SimpleNamespace(
    labs=[LAB, {**LAB, "item_name": "乙", "item_code": "B", "value": "24", "abnormal_indicator": "L"}],
    exams=[EXAM],
    orders=[
        ORDER,
        {
            **ORDER,
            "record_id": "DRUG-2",
            "drug_name": "乙",
            "dose": "50",
            "prescribed_datetime": AT.replace(hour=9),
        },
    ],
)


def block(text, *refs):
    return {"block_id": "b-stable", "text": text, "fact_ids": list(refs), "verification_status": "verified"}


def check(draft, *, content="Dose 10 mg", quote=None, document_id="D1", facts=None, nominations=None, **kw):
    return validate_draft(
        draft,
        snapshot=SimpleNamespace(documents=[{"document_id": "D1", "content": content, "aliases": ["D2"]}]),
        sources=SOURCES,
        facts=facts
        if facts is not None
        else [dict(fact_id="F01", document_id=document_id, quote=quote or content, text="Dose 50 mg")],
        nominations=nominations or {},
        **kw,
    )


def status(text, *keys, **kw):
    return check({"title": block(text, *keys)}, **kw)["title"]["verification_status"]


def test_only_current_case_document_and_one_contiguous_original_source_may_support_the_claim():
    example = CASES["single-digit-and-self-proof"]
    assert [status(text, "F01") for text in example["input"]["claims"]] == example["expected"]["statuses"]
    assert status("Dose 10 mg", "F01", document_id="D2") == "verified"
    assert status("Dose 10 mg", "F01", document_id="another") == "citation_unverified"
    assert status("Dose 10 mg", "F01", "unknown") == "citation_unverified"
    assert (
        status("Dose 50 mg", "F01", content="Dose 10 mg。Dose 50 mg", quote="Dose 10 mg")
        == "number_unverified"
    )
    assert status("诉胸闷。", "F01", content="未诉胸闷。") == "citation_unverified"
    assert status("未诉胸闷。", "F01", content="诉胸闷。") == "citation_unverified"
    assert status("晨间查房时未诉胸闷。") == "citation_unverified"
    assert status("病历未见") == "verified"
    assert status("病历未见胸闷。") == "citation_unverified"


def test_differing_coordinates_or_id_collision_cannot_replace_a_reference():
    fact = dict(fact_id="F01", document_id="D1", quote="Dose 10 mg")
    assert status("Dose 10 mg", "F01", facts=[dict(fact, start=1, end=10)]) == "citation_unverified"
    assert status("Dose 10 mg", "F01", facts=[fact, fact]) == "citation_unverified"
    assert status("甲 10 mg", "O01", facts=[dict(fact, fact_id="O01")]) == "citation_unverified"


def test_structured_references_bind_each_value_to_its_row_not_global_number_pool():
    case = CASES["other-row-or-unit"]
    assert [status(claim, "O01") for claim in case["input"]["claims"]] == case["expected"]["statuses"]
    assert list(structured_evidence(SOURCES)) == ["L01", "L02", "X01", "O01", "O02"]
    assert status("08:00 甲 10 mg", "O01") == "verified"
    assert status("09:00 甲 10 mg", "O01", "O02") == "number_unverified"
    assert status("2025-08-03 甲 10 mg", "O01") == "number_unverified"
    assert status("甲 50 mg", "O01", "O02") == "number_unverified"
    assert status("甲 10", "O01") == "number_unverified"
    assert status("甲 10 mg", "ORDER") == "citation_unverified"
    assert status("剂量 5 mg", "O01", "O02") == "number_unverified"
    assert status("LVEF 38%", "X01") == "verified"
    assert status("LVEF 48%", "X01") == "number_unverified"
    assert status("肌酐 24 μmol/L", "L01", "L02") == "number_unverified"
    assert status("肌酐 41 μmol/L", "L01") == "number_unverified"
    assert status("肌酐 142 mmol/L", "L01") == "number_unverified"
    assert status("肌酐 142 μmol/L，偏低", "L01") == "wording_unverified"
    assert status("肌酐 142 μmol/L 偏低", "L01", "L02") == "wording_unverified"
    assert status("肌酐偏低", "L01", "L02") == "wording_unverified"
    assert status("肌酐 142 μmol/L 偏高", "L01") == "verified"
    assert status("肌酐正常", "L01") == "wording_unverified"
    assert status("肌酐未见异常", "L01") == "wording_unverified"


def test_suspect_line_cannot_support_other_sections_and_cannot_hide_the_true_report():
    nominations = {"anomalies": [dict(alert_id="A01", suspect_ids=["D1"], suspect_values=["14.2"])]}
    text = "肌酐 14.2 μmol/L"
    draft = {
        "data_alerts": [dict(block(text, "F01"), alert="A01", is_error=True)],
        "diagnoses": [block(text, "F01")],
        "summary": [block("肌酐 142 μmol/L", "L01")],
    }
    out = check(draft, content=text, nominations=nominations)
    assert out["data_alerts"][0]["verification_status"] == "verified"
    assert out["diagnoses"][0]["verification_status"] == "citation_unverified"
    assert out["summary"][0]["verification_status"] == "verified"


def test_all_levels_revalidated_after_repair_and_never_mutate_the_input():
    sample = CASES["post-repair"]["input"]
    bad = block(sample["after"], "F01")
    result = check(
        {
            "title": bad,
            "diagnoses": [bad],
            "dept_focus": [{"items": [bad]}],
            "issues": [{"conflict": bad, "evidence": [bad]}],
            "treatment": [bad],
        }
    )
    for item in (
        result["title"],
        result["diagnoses"][0],
        result["dept_focus"][0]["items"][0],
        result["issues"][0]["conflict"],
        result["issues"][0]["evidence"][0],
        result["treatment"][0],
    ):
        assert item["verification_status"] == "number_unverified" and item["block_id"] == "b-stable"
        assert "60" in str(item["verification_notes"])
    assert bad["verification_status"] == "verified"


@pytest.mark.parametrize("directive", ["建议换用甲药", "建议行某手术", "应立即调整剂量", "建 议 停 用 甲药"])
def test_directives_have_priority_but_all_four_issues_survive(directive):
    claim = block(f"[F012、X03] {directive}，肌酐 102 μmol/L 偏低。", "missing")
    result = check({"title": claim})["title"]
    assert "F012" not in result["text"] and "X03" not in result["text"]
    assert result["verification_issues"] == [
        "directive_unverified",
        "citation_unverified",
        "number_unverified",
        "wording_unverified",
    ]
    assert result["verification_status"] == "directive_unverified"
    assert len(result["verification_notes"]) == 4


def test_doctor_question_cannot_supply_numbers_to_an_unrelated_block():
    points = [dict(text="肌酐 131 μmol/L，需进一步核对哪些问题？")]
    assert status("肌酐 131 μmol/L", "Q01", discussion_points=points) == "verified"
    assert status("肌酐 131 μmol/L", "L01", discussion_points=points) == "number_unverified"


def test_same_value_and_same_unit_from_another_time_do_not_prove_the_claim():
    assert status("09:00，甲 10 mg", "O01", "O02") == "number_unverified"
    assert status("甲 50 mg", "F01", content="甲 10 mg，乙 50 mg。") == "number_unverified"
    assert status("肌酐 142 μmol/L，偏低", "L01", "L02") == "wording_unverified"
    assert status("已停用甲 10 mg", "O01") == "wording_unverified"
    assert status("诊断乙病", "F01", content="查房：合成甲病。") == "citation_unverified"
    assert status("诉胸闷", "F01", content="未诉胸闷等症状。") == "citation_unverified"
    assert status("检查甲阳性", "F01", content="检查甲阴性。") == "citation_unverified"


def test_same_quote_occurs_twice_verified_at_supplied_position_not_first_match():
    content = "未诉胸闷。诉胸闷。"
    fact = dict(fact_id="F01", document_id="D1", quote="诉胸闷。", start=5, end=9)
    assert status("诉胸闷。", "F01", content=content, facts=[fact]) == "verified"
    assert (
        status("诉胸闷。", "F01", content=content, facts=[dict(fact, start=1, end=5)])
        == "citation_unverified"
    )
