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
    # MDT-SIMPLIFY-02-R2：自由文本否定词改写退出正则红灯，转入专项待审（requires_individual_review=True，禁按节确认）。
    from app.services.mdt_material.validation import requires_individual_review

    for claim_txt, orig_txt in (("诉胸闷。", "未诉胸闷。"), ("未诉胸闷。", "诉胸闷。")):
        blk = check({"title": block(claim_txt, "F01")}, content=orig_txt)["title"]
        assert blk["review_status"] == "pending_review" and requires_individual_review(blk) is True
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
    assert status("甲 10 mg", "O01") == "verified"
    # 带附加时间或定性词的模型改写不报数值冲突，按 R4 进入 AI 归纳待确认而非冒充程序直出。
    assert status("08:00 甲 10 mg", "O01") == "wording_unverified"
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
    assert status("肌酐 142 μmol/L", "L01") == "verified"
    assert status("肌酐 142 μmol/L 偏高", "L01") == "wording_unverified"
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
    # R4：讨论题面 Q01 不能在临床断言章节充当临床证据，必须阻断。
    assert status("肌酐 131 μmol/L", "Q01", discussion_points=points) == "citation_unverified"
    assert status("肌酐 131 μmol/L", "L01", discussion_points=points) == "number_unverified"


def test_same_value_and_same_unit_from_another_time_do_not_prove_the_claim():
    from app.services.mdt_material.validation import requires_individual_review

    assert status("09:00，甲 10 mg", "O01", "O02") == "number_unverified"
    # MDT-SIMPLIFY-02-R2：结构化行（O01/O02、L01/L02）跨时/方向/停药矛盾仍严格红灯；
    # 自由文本中文主语借数/否定/极性改写退出正则红灯，进入 pending_review（否定/极性进专项待审）。
    assert status("甲 50 mg", "F01", content="甲 10 mg，乙 50 mg。") == "wording_unverified"
    assert status("肌酐 142 μmol/L，偏低", "L01", "L02") == "wording_unverified"
    assert status("已停用甲 10 mg", "O01") == "wording_unverified"
    assert status("诊断乙病", "F01", content="查房：合成甲病。") == "citation_unverified"
    for claim_txt, orig_txt in (("诉胸闷", "未诉胸闷等症状。"), ("检查甲阳性", "检查甲阴性。")):
        blk = check({"title": block(claim_txt, "F01")}, content=orig_txt)["title"]
        assert blk["review_status"] == "pending_review" and requires_individual_review(blk) is True


def test_same_quote_occurs_twice_verified_at_supplied_position_not_first_match():
    content = "未诉胸闷。诉胸闷。"
    fact = dict(fact_id="F01", document_id="D1", quote="诉胸闷。", start=5, end=9)
    assert status("诉胸闷。", "F01", content=content, facts=[fact]) == "verified"
    assert (
        status("诉胸闷。", "F01", content=content, facts=[dict(fact, start=1, end=5)])
        == "citation_unverified"
    )


def test_state_checks_bind_to_structured_rows_and_ignore_prior_doctor_flags():
    from app.services.mdt_material.validation import has_unverified_states

    sources = SimpleNamespace(
        labs=[dict(LAB, item_name="抗酸", value="−", unit="")],
        exams=[dict(EXAM, exam_name="血培养", conclusion="（＋）")],
        orders=SOURCES.orders,
    )
    ctx = dict(snapshot=SimpleNamespace(documents=[]), sources=sources, facts=[])
    good = block("08:00血培养阳性，抗酸阴性", "L01", "X01")
    bad = dict(block("抗酸阳性，血培养阴性", "L01", "X01"), verification_status="confirmed_by_doctor")
    assert not has_unverified_states([good], **ctx)
    single = block("血培养阳性", "X01")
    single_out = validate_draft({"title": single}, nominations={}, **ctx)["title"]
    assert single_out["review_status"] == "pending_review" and "citation_unverified" not in single_out["verification_issues"]
    assert has_unverified_states([good, bad], **ctx)
    assert has_unverified_states([block("09:00甲在用", "O01", "O02")], **ctx)
    assert not has_unverified_states([block("08:00甲在用", "O01", "O02")], **ctx)
    assert bad["verification_status"] == "confirmed_by_doctor"


@pytest.mark.parametrize(
    ("original", "reversed_claim"),
    [
        ("已停用合成丙药", "目前继续口服合成丙药"),
        ("合成丙药已停用", "合成丙药目前仍在服药"),
        ("咽拭子（-）", "咽拭子（+）"),
        ("血培养阴性", "血培养＋"),
        ("不动杆菌培养阴性", "不动杆菌培养阳性"),
        ("未分型检查阳性", "未分型检查阴性"),
    ],
)
def test_generation_and_signature_reject_state_reversal(original, reversed_claim):
    """MDT-SIMPLIFY-02-R2：自由文本药物状态与阴阳性改写退出正则红灯，全部落入专项待审（requires_individual_review=True，
    禁止按节批量确认）；逐字原句仍为 data_consistent/verified。"""
    from app.services.mdt_material.validation import requires_individual_review

    out_rev = check({"title": block(reversed_claim, "F01")}, content=original)["title"]
    assert out_rev["review_status"] == "pending_review"
    assert out_rev["verification_status"] == "wording_unverified"
    assert requires_individual_review(out_rev) is True
    out_orig = check({"title": block(original, "F01")}, content=original)["title"]
    assert out_orig["review_status"] == "data_consistent"
    assert out_orig["verification_status"] == "verified"


def test_unattributed_polarity_cannot_auto_verify():
    from app.services.mdt_material.validation import has_unverified_states

    sources = SimpleNamespace(
        labs=[],
        exams=[dict(EXAM, exam_name="合成检查", conclusion="阴性")],
        orders=[],
    )
    ctx = dict(snapshot=SimpleNamespace(documents=[]), sources=sources, facts=[])
    bare = block("阴性", "X01")
    named = block("合成检查阴性", "X01")
    assert validate_draft({"title": bare}, nominations={}, **ctx)["title"]["verification_status"] == "citation_unverified"
    assert has_unverified_states([bare], **ctx)
    assert validate_draft({"title": named}, nominations={}, **ctx)["title"]["verification_status"] == "verified"
    assert not has_unverified_states([named], **ctx)


def test_direction_swap_fraction_score_and_electrolyte_ion_controls():
    # MDT-SIMPLIFY-02-R2：自由文本方向互换退出正则硬阻断，非逐字改写进入 wording_unverified 待审，逐字原文为 verified。
    orig_dir = "白细胞升高，血红蛋白降低"
    assert status("白细胞降低，血红蛋白升高", "F01", content=orig_dir) == "wording_unverified"
    assert status("白细胞升高，血红蛋白降低", "F01", content=orig_dir) == "verified"

    # 肌力分值不得被当成日期跳过核验；K+ 离子符号不得误判为阳性结果。
    assert status("肌力4/5", "F01", content="4月5日查体，肌力3/5") == "number_unverified"
    assert status("肌力固定于4/5", "F01", content="4月5日查体，肌力3/5") == "number_unverified"
    assert status("肌力3/5", "F01", content="4月5日查体，肌力3/5") == "verified"
    assert status("K+ 4.2 mmol/L", "F01", content="K+ 4.2 mmol/L") == "verified"


@pytest.mark.parametrize(
    ("original", "claim", "expected"),
    [
        ("08:00白细胞升高，09:00白细胞降低", "08:00白细胞降低", "wording_unverified"),
        ("08:00白细胞升高，09:00白细胞降低", "08:00白细胞升高", "verified"),
        ("4月5日白细胞升高，4月6日白细胞降低", "4月5日白细胞降低", "wording_unverified"),
        ("4月5日白细胞升高，4月6日白细胞降低", "4月5日白细胞升高", "verified"),
        ("4月5日，白细胞升高，4月6日，白细胞降低", "4月5日白细胞降低", "wording_unverified"),
        ("已停用甲药", "甲药仍在服", "citation_unverified"),
        ("甲药已停用", "甲药正在口服", "citation_unverified"),
        ("既往服用甲药", "目前服用甲药", "citation_unverified"),
        ("目前继续服用甲药", "目前继续服用甲药", "verified"),
    ],
)
def test_cross_time_direction_and_drug_state_reversals_blocked_in_draft_and_signoff(original, claim, expected):
    """MDT-SIMPLIFY-02-R2：自由文本跨时方向与药物状态改写退出正则红灯，非逐字改写进入 pending_review
    （其中自由文本药物状态全部落入专项待审 requires_individual_review=True）；逐字原文仍为 verified。"""
    from app.services.mdt_material.validation import requires_individual_review

    out = check({"title": block(claim, "F01")}, content=original)["title"]
    if expected == "verified":
        assert out["verification_status"] == "verified"
        assert out["review_status"] == "data_consistent"
    else:
        assert out["review_status"] == "pending_review"
        assert out["verification_status"] == "wording_unverified"
        if expected == "citation_unverified":
            assert requires_individual_review(out) is True
    if original == "目前继续服用甲药":
        para = check({"title": block("甲药仍在服", "F01")}, content=original)["title"]
        assert para["verification_status"] == "wording_unverified"
        assert requires_individual_review(para) is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("建议复查后立即停用丙药", True),
        ("建议评估后停用丙药", True),
        ("建议复查血钾后口服补钾", True),
        ("建议评估后抗凝治疗", True),
        ("建议复查结果回示后立即停用丁药", True),
        ("建议评估是否存在感染，立即停用甲药", True),
        ("建议明日停用丙药", True),
        ("是否应立即停用丙药？", False),
        ("能否立即停用丙药？", False),
        ("建议评估手术指征", False),
        ("建议评估是否停用丙药", False),
        ("建议讨论抗凝方案", False),
    ],
)
def test_directive_detection_rejects_post_eval_actions_and_keeps_neutral_questions(text, expected):
    from app.services.mdt_material.validation import has_directive

    assert has_directive(text) is expected


def test_cross_comma_time_binding_and_positive_evidence_gate():
    # F2：同句跨逗号继承日期，阻止“4月6日复查，血钾3mmol/L”借用4月5日数值。
    src = "4月5日血钾3mmol/L，4月6日血钾5mmol/L"
    assert status("4月6日复查，血钾3mmol/L", "F01", content=src) == "number_unverified"
    assert status("4月6日血钾5mmol/L", "F01", content=src) == "verified"
    assert status("4月5日血钾3mmol/L", "F01", content=src) == "verified"
    # 带额外改写词“复查，”的句子不报数值冲突，进入 AI 归纳待确认。
    assert status("4月6日复查，血钾5mmol/L", "F01", content=src) == "wording_unverified"

    # F6：无硬矛盾的自由改写/归纳表述不得自动 verified，须进入 wording_unverified 待核。
    assert status("病程记录：患者症状较前显著缓解", "F01", content="病程记录：患者症状较前无明显改善") == "wording_unverified"
    assert status("病程记录：患者症状较前明显好转", "F01", content="病程记录：患者症状较前无明显改善") == "wording_unverified"
    assert status("先撤掉当前降压药观察三天，Dose 10 mg", "F01", content="心率平稳，Dose 10 mg") == "wording_unverified"
    inferred_block = {**block("Dose 10 mg", "F01"), "inferred": True}
    assert check({"title": inferred_block})["title"]["verification_status"] == "wording_unverified"


def test_p0_clinical_aliases_unit_case_same_doc_comma_and_date_time_fallback():
    """回归 P0：7 类真实假硬冲突场景全消除，同时对真错值/跨院/异项继续严拦。"""
    doc1 = (
        "于2026年05月31日 12:47入院，7+小时前患者上厕所突然摔倒。"
        "2026-05-31 大便常规+隐血:CLB 稀便,RBC 5-8/HP,隐血 阳性。"
        "血红蛋白为114g/l。血浆D-二聚体测定:D-Dimer 27.21μg/mL。"
        "2026-05-31 全血乳酸测定:Lac 1.40mmol/L。血糖（GLU）测定:GLU 10.60mmol/l。"
    )
    doc2 = "患者于01:56血氧饱和度下降至73%，立即予以吸痰，上调吸氧浓度为70%。"
    dt1 = datetime(2026, 5, 31, 14, 0, tzinfo=timezone.utc)
    dt2 = datetime(2026, 6, 1, 2, 10, tzinfo=timezone.utc)
    snap = SimpleNamespace(
        documents=[
            {"document_id": "D1", "content": doc1, "dt": dt1, "aliases": []},
            {"document_id": "D2", "content": doc2, "dt": dt2, "aliases": []},
        ]
    )
    facts = [
        {"fact_id": "F01", "document_id": "D1", "date": "2026-05-31", "quote": "于2026年05月31日 12:47入院"},
        {"fact_id": "F02", "document_id": "D1", "date": "2026-05-31", "quote": "7+小时前患者上厕所突然摔倒"},
        {"fact_id": "F03", "document_id": "D1", "date": "2026-05-31", "quote": "2026-05-31 大便常规+隐血:CLB 稀便,RBC 5-8/HP,隐血 阳性"},
        {"fact_id": "F04", "document_id": "D1", "date": "2026-05-31", "quote": "血红蛋白为114g/l"},
        {"fact_id": "F05", "document_id": "D1", "date": "2026-05-31", "quote": "血浆D-二聚体测定:D-Dimer 27.21μg/mL"},
        {"fact_id": "F06", "document_id": "D1", "date": "2026-05-31", "quote": "2026-05-31 全血乳酸测定:Lac 1.40mmol/L"},
        {"fact_id": "F07", "document_id": "D1", "date": "2026-05-31", "quote": "血糖（GLU）测定:GLU 10.60mmol/l"},
        {"fact_id": "F08", "document_id": "D2", "date": "2026-06-01", "quote": "患者于01:56血氧饱和度下降至73%"},
        {"fact_id": "F09", "document_id": "D2", "date": "2026-06-01", "quote": "立即予以吸痰，上调吸氧浓度为70%"},
    ]
    sources = SimpleNamespace(
        labs=[],
        exams=[],
        orders=[dict(record_id="O1", drug_name="达肝素钠注射液", prescribed_datetime=dt1, dose="3000", unit="IU")],
    )
    out = validate_draft(
        {
            "c1": block("于2026年05月31日 12:47入院，7+小时前患者上厕所突然摔倒。", "F01", "F02"),
            "c2": block("患者于01:56血氧饱和度下降至73%，立即予以吸痰，上调吸氧浓度为70%。", "F08", "F09"),
            "c3": block("2026-06-01 01:56血氧饱和度下降至73%", "F08"),
            "c4": block("达肝素钠注射液3000IU在用，同期存在大便隐血阳性、HGB 114g/L。", "O01", "F03", "F04"),
            "c5": block("D-二聚体27.21μg/mL显著升高", "F05"),
            "c6": block("2026-05-31 乳酸1.40mmol/L", "F06"),
            "c7": block("血糖10.60mmol/L", "F07"),
            "c8": block("建议核对2026-05-31乳酸1.40mmol/L的采样时间。", "F06"),
            "c9": block("病历同时存在达肝素在用记录、隐血阳性及血红蛋白114g/L。", "O01", "F03", "F04"),
            "c10": block("建议核对大便隐血阳性、血红蛋白114g/L与在用达肝素之间的风险。", "O01", "F03", "F04"),
            # 负例：数字篡改、异项隐血（尿 vs 大便）、跨日时间错误仍必须严拦 hard_conflict
            "bad_num": block("HGB 124g/L", "F04"),
            "bad_site": block("同期存在尿隐血阳性", "F03"),
            "bad_date": block("2026-06-02 01:56血氧饱和度下降至73%", "F08"),
        },
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={},
    )
    for ok_key in ("c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8", "c9", "c10"):
        assert out[ok_key]["review_status"] != "hard_conflict", (ok_key, out[ok_key])
        assert "number_unverified" not in out[ok_key]["verification_issues"], (ok_key, out[ok_key])
        assert "citation_unverified" not in out[ok_key]["verification_issues"], (ok_key, out[ok_key])
    assert out["c2"]["provenance"] == "excerpt" and out["c2"]["review_status"] == "data_consistent"
    from app.services.mdt_material.validation import requires_individual_review

    assert out["bad_num"]["review_status"] == "hard_conflict"
    # MDT-SIMPLIFY-02-R2：自由文本隐血标本前缀差异退出正则红灯，进入专项待审（requires_individual_review=True）。
    assert out["bad_site"]["review_status"] == "pending_review"
    assert requires_individual_review(out["bad_site"]) is True
    assert out["bad_date"]["review_status"] == "hard_conflict"


def test_structured_lab_star_prefix_tumor_markers_paren_ref_and_cutoff_title():
    """回归：LIS 前导*、肿瘤/凝血别名、项目名内嵌数字、括号参考范围与标题截至日期均不误报硬冲突，篡改仍严拦。"""
    from datetime import timedelta

    dt_adm = datetime(2025, 7, 5, 8, 52, tzinfo=timezone(timedelta(hours=8)))
    dt_lab = datetime(2025, 7, 6, 10, 0, tzinfo=timezone(timedelta(hours=8)))
    snap = SimpleNamespace(
        documents=[
            dict(document_id="D1", content="患者，73岁，男性，因咳嗽咯血入院。", dt=dt_adm),
        ]
    )
    facts = [
        {"fact_id": "F01", "document_id": "D1", "date": "2025-07-05", "quote": "患者，73岁，男性，因咳嗽咯血入院"},
    ]
    sources = SimpleNamespace(
        labs=[
            dict(record_id="L1", item_name="*癌胚抗原测定", value="40.106", unit="ng/ml", reference_range="0.00-5.00", abnormal_indicator="H", report_time=dt_lab),
            dict(record_id="L2", item_name="*细胞角蛋白19片段", value="3.74", unit="ng/ml", reference_range="0.00-3.30", abnormal_indicator="H", report_time=dt_lab),
            dict(record_id="L3", item_name="*糖类抗原CA15-3", value="30.8", unit="U/ml", reference_range="0-25", abnormal_indicator="H", report_time=dt_lab),
            dict(record_id="L4", item_name="*人附睾蛋白4", value="166.9", unit="pmol/L", reference_range="0-140", abnormal_indicator="H", report_time=dt_lab),
            dict(record_id="L5", item_name="*凝血酶原时间测定", value="13.7", unit="S", reference_range="9.4-12.5", abnormal_indicator="H", report_time=dt_lab),
            dict(record_id="L6", item_name="*血红蛋白", value="109", unit="g/L", reference_range="115-150", abnormal_indicator="L", report_time=dt_lab),
        ],
        exams=[],
        orders=[],
    )
    out = validate_draft(
        {
            "title_ok": block("右肺下叶腺癌（cT4N0M1b）MDT讨论材料（73岁男性，截至2025-07-08）", "F01"),
            "cea_ok": block("癌胚抗原（CEA）40.106ng/ml（0.00-5.00）升高", "L01"),
            "cyfra_ok": block("细胞角蛋白19片段（CYFRA21-1）3.74ng/ml（0.00-3.30）升高", "L02"),
            "ca153_ok": block("糖类抗原CA15-3 30.8U/mL（0-25）升高", "L03"),
            "he4_ok": block("人附睾蛋白4（HE4）166.9pmol/L（0-140）升高", "L04"),
            "pt_ok": block("凝血酶原时间（PT）13.7s（9.4-12.5）升高", "L05"),
            "hgb_ok": block("血红蛋白（HGB）109g/L（115-150）偏低", "L06"),
            # 负例：篡改括号参考范围或早于事实日的截至日期，仍必须严拦 hard_conflict
            "bad_ref": block("癌胚抗原（CEA）40.106ng/ml（0.00-99.00）升高", "L01"),
            "bad_cutoff": block("MDT讨论材料（73岁男性，截至2025-07-01）", "F01"),
        },
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={},
    )
    for k in ("title_ok", "cea_ok", "cyfra_ok", "ca153_ok", "he4_ok", "pt_ok", "hgb_ok"):
        assert out[k]["review_status"] != "hard_conflict", (k, out[k])
        assert "number_unverified" not in out[k]["verification_issues"], (k, out[k])
    assert out["bad_ref"]["review_status"] == "hard_conflict"
    assert out["bad_cutoff"]["review_status"] == "hard_conflict"


def test_stage2_validator_tightening_eliminates_false_reds_while_blocking_real_conflicts():
    """MDT-SIMPLIFY-02：消除四类常见程序误报红灯，同时严格保留全部六类明确硬冲突拦截。"""
    from datetime import timedelta

    tz = timezone(timedelta(hours=8))
    dt1 = datetime(2026, 8, 2, 9, 0, tzinfo=tz)
    dt2 = datetime(2026, 8, 4, 9, 0, tzinfo=tz)
    docs = [
        {
            "document_id": "D1",
            "dt": dt1,
            "content": (
                "2.高血压？ ：患者既往无高血压病史，入院BP151/79mmHg。"
                "NIHSS评分：2分，心率63次/分，高血压病史5+年。"
                "2026-08-02 大便常规提示：CLB 稀便,FUNG 5-8/HP。"
                "吸氧下SPO2 84%，氧饱和度维持97%。"
                "根据《胆囊良性疾病外科治疗的专家共识（2021）》，首选手术治疗。"
                "遵嘱加用莫西沙星抗感染等对症处理。"
                "可给予莫西沙星0.4g qd抗感染治疗一周后复查胸部CT。"
                "建议目前暂停明日择期手术,控制血压平稳。"
                "哌拉西林他唑巴坦加强抗感染。"
                "病理征未引出，克氏征、布氏征阴性。"
                "患者BNP较前明显下降，治疗有效。"
            ),
            "aliases": [],
        },
        {
            "document_id": "D2",
            "dt": dt2,
            "content": (
                "患者复查BNP较前下降。"
                "停用心电监护及抗生素。"
                "停用心电监护及氧气。"
                "心率88次/分。"
            ),
            "aliases": [],
        },
    ]
    facts = [
        {"fact_id": "F01", "document_id": "D1", "date": "2026-08-02", "quote": "2.高血压？ ：患者既往无高血压病史，入院BP151/79mmHg"},
        {"fact_id": "F02", "document_id": "D1", "date": "2026-08-02", "quote": "NIHSS评分：2分，心率63次/分，高血压病史5+年"},
        {"fact_id": "F03", "document_id": "D1", "date": "2026-08-02", "quote": "2026-08-02 大便常规提示：CLB 稀便,FUNG 5-8/HP"},
        {"fact_id": "F04", "document_id": "D1", "date": "2026-08-02", "quote": "吸氧下SPO2 84%，氧饱和度维持97%"},
        {"fact_id": "F05", "document_id": "D1", "date": "2026-08-02", "quote": "根据《胆囊良性疾病外科治疗的专家共识（2021）》，首选手术治疗"},
        {"fact_id": "F06", "document_id": "D1", "date": "2026-08-02", "quote": "遵嘱加用莫西沙星抗感染等对症处理"},
        {"fact_id": "F07", "document_id": "D1", "date": "2026-08-02", "quote": "可给予莫西沙星0.4g qd抗感染治疗一周后复查胸部CT"},
        {"fact_id": "F08", "document_id": "D1", "date": "2026-08-02", "quote": "建议目前暂停明日择期手术,控制血压平稳"},
        {"fact_id": "F09", "document_id": "D1", "date": "2026-08-02", "quote": "哌拉西林他唑巴坦加强抗感染"},
        {"fact_id": "F10", "document_id": "D1", "date": "2026-08-02", "quote": "病理征未引出，克氏征、布氏征阴性"},
        {"fact_id": "F11", "document_id": "D1", "date": "2026-08-02", "quote": "患者BNP较前明显下降，治疗有效"},
        {"fact_id": "F12", "document_id": "D2", "date": "2026-08-04", "quote": "患者复查BNP较前下降"},
        {"fact_id": "F13", "document_id": "D2", "date": "2026-08-04", "quote": "停用心电监护及抗生素"},
        {"fact_id": "F14", "document_id": "D2", "date": "2026-08-04", "quote": "停用心电监护及氧气"},
        {"fact_id": "F15", "document_id": "D2", "date": "2026-08-04", "quote": "心率88次/分"},
    ]
    sources = SimpleNamespace(
        labs=[
            dict(record_id="L1", item_name="*隐血", value="+-", unit="Cell/ul", reference_range="阴性（-）", abnormal_indicator="", report_time=dt1),
            dict(record_id="L2", item_name="隐血", value="阴性", unit="", reference_range="阴性（-）", abnormal_indicator="", report_time=dt1),
        ],
        exams=[
            dict(record_id="X1", exam_name="胸部CT", conclusion="右肺上叶小结节未见明显变化，左肺下叶病灶吸收。", report_time=dt1),
            dict(record_id="X2", exam_name="右心声学造影", conclusion="右心声学造影阳性 I级（1-9个微泡/帧） 考虑卵圆孔未闭。", report_time=dt1),
        ],
        orders=[],
    )
    snap = SimpleNamespace(documents=docs)

    draft = {
        # 正对照：全部不得误报 hard_conflict
        "verbatim_htn": block("2.高血压？ ：患者既往无高血压病史，入院BP151/79mmHg", "F01"),
        "question_htn": block("入院BP151/79mmHg但既往无高血压病史，高血压诊断是否成立尚需核对。", "F01"),
        "post_neg_ct": block("胸部CT示左肺下叶病灶吸收，结节变化不著。", "X01"),
        "colon_nihss": block("NIHSS评分2分，高血压5+年，心率63–88次/分。", "F02", "F15"),
        "fung_alias": block("2026-08-02 大便常规见真菌5-8/HP。", "F03"),
        "spo2_case": block("吸氧下SpO2仅84%，氧饱和度维持约97%。", "F04"),
        "guideline_yr": block("据《胆囊良性疾病外科治疗专家共识(2021)》首选手术。", "F05"),
        "past_comply": block("遵呼吸科会诊建议加用莫西沙星抗感染。", "F06"),
        "followup_ct": block("呼吸科会诊建议抗感染一周后复查胸部CT。", "F07"),
        "consult_pause": block("麻醉科会诊建议暂停择期手术并需呼吸内科再次评估。", "F08"),
        "multi_date": block("2026-08-02 与 2026-08-04 病程记为BNP较前下降。", "F11", "F12"),
        "stop_subset": block("术后第二天病历记录停用心电监护及抗生素，停药依据待核对。", "F13"),
        "stop_oxy": block("并停用心电监护及吸氧。", "F14"),
        "drug_period": block("哌拉西林他唑巴坦持续使用期间，肾功能指标在用药期间发生变化。", "F09"),
        "conjoined_neg": block("克氏征及布氏征阴性。", "F10"),
        "exam_pos_tail": block("右心声学造影阳性提示可能存在的反常栓塞途径。", "X02"),
        "dual_occult": block("2026-08-02尿隐血为弱阳性、粪隐血阴性。", "L01", "L02"),
        # 负对照：全部六类真实硬冲突仍必须严格拦为 hard_conflict / evidence_stale
        "bad_ref": block("NIHSS评分2分。", "F999"),
        "bad_num": block("NIHSS评分8分。", "F02"),
        "bad_yr": block("据《胆囊良性疾病外科治疗专家共识(2024)》首选手术。", "F05"),
        "bad_date": block("2026-08-02 与 2026-08-09 病程记为BNP较前下降。", "F11", "F12"),
        "bad_neg": block("患者既往有高血压病史。", "F01"),
        "bad_state": block("停用镇静后转为昏睡。", "F10"),
        "bad_polarity": block("右心声学造影阴性。", "X02"),
        "bad_directive": block("麻醉科会诊建议立即行择期手术并停用降压药。", "F08"),
    }
    out = validate_draft(draft, snapshot=snap, sources=sources, facts=facts, nominations={})

    from app.services.mdt_material.validation import requires_individual_review

    assert out["verbatim_htn"]["review_status"] == "data_consistent"
    for ok_key in (
        "question_htn",
        "post_neg_ct",
        "colon_nihss",
        "fung_alias",
        "spo2_case",
        "guideline_yr",
        "multi_date",
        "stop_subset",
        "stop_oxy",
        "drug_period",
        "conjoined_neg",
        "exam_pos_tail",
        "dual_occult",
    ):
        assert out[ok_key]["review_status"] != "hard_conflict", (ok_key, out[ok_key])

    # MDT-SIMPLIFY-02-R2：非逐字改写的会诊治疗指令（past_comply / followup_ct / consult_pause）在严守“不靠正则区分忠实改写与篡改对象”
    # 原则下保持 directive_unverified 红灯；历史会诊原文由结构化 prior_consults 卡片直出或逐字引用。
    for non_verbatim_dir in ("past_comply", "followup_ct", "consult_pause"):
        assert out[non_verbatim_dir]["review_status"] == "hard_conflict", (non_verbatim_dir, out[non_verbatim_dir])
        assert "directive_unverified" in out[non_verbatim_dir]["verification_issues"]

    assert out["bad_ref"]["review_status"] == "evidence_stale"
    # A 类确定性硬冲突继续严格红灯
    for bad_key in ("bad_num", "bad_yr", "bad_date", "bad_polarity", "bad_directive"):
        assert out[bad_key]["review_status"] == "hard_conflict", (bad_key, out[bad_key])
    # C 类自由文本否定与停药改写（bad_neg / bad_state）退出正则红灯，进入专项待审（禁止按节批量确认）
    for spec_key in ("bad_neg", "bad_state"):
        assert out[spec_key]["review_status"] == "pending_review", (spec_key, out[spec_key])
        assert requires_individual_review(out[spec_key]) is True, (spec_key, out[spec_key])
