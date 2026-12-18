"""MDT 跨文书合成自查。编号、人工复核边界与署名见 docs/superpowers/mdt-v1/cross-document-cases.md。

借鉴万事柯成 · 病历书写助手的自查思路，病例、候选句及断言自编。
https://github.com/wanshikecheng/medical-record-templates （CC BY 4.0）
"""

from datetime import datetime
from unittest.mock import patch

from app.services.mdt_material import anomalies, sources
from app.services.mdt_material.clues import prepare_case
from app.services.mdt_material.snapshot import build_snapshot
from app.services.mdt_material.validation import validate_draft

CASE = dict(institute_id="SYN-I", patient_id="SYN-P", visit_id="SYN-V")
STAY = dict(admission_time=datetime(2026, 6, 1), discharge_time=datetime(2026, 6, 8))
EARLY = datetime(2026, 6, 2, 8)
LATER = datetime(2026, 6, 3, 10)
CUT = datetime(2026, 6, 4, 9)
LAB, EXAM, PATH, ORDER = (
    "labtest_item_report",
    "exam_item_report",
    "pathology_exam_report",
    "inpat_drug_order",
)


def note(key, text, when=EARLY, kind="daily_course_record", **fields):
    return dict(document_id=key, content=text, record_time=when, doc_type=kind, **fields)


def replay(*docs, cutoff=CUT):
    return build_snapshot(
        list(docs), STAY, now=STAY["discharge_time"], mode="replay", anchor_type="manual", cutoff_time=cutoff
    )


def order(key, drug, dose, **fields):
    return dict(
        order_id=key,
        drug_name=drug,
        single_dose=dose,
        single_dose_unit="mg",
        repeat_indicator="长期",
        prescribed_datetime=EARLY,
        **fields,
    )


def reports(snap, *, labs=(), exams=(), pathology=(), orders=()):
    # 只替换临床源读取。可见时点、停嘱和结构化行投影均走生产实现。
    tables = {LAB: labs, EXAM: exams, PATH: pathology, ORDER: orders}
    with patch.object(sources, "_read", return_value=("synthetic", tables)):
        return sources.load_sources(**CASE, admission_time=snap.admission_time, cutoff_time=snap.cutoff_time)


def prepared(snap, rows, qc=None):
    return prepare_case(identity=CASE, registration=STAY, snap=snap, sources=rows, qc_result=qc)


def issues(snap, text, *citations, rows=None):
    """元组指定文书编号及引文，字符串直接引用结构化行。让候选摘要重复主张，防止自证。"""
    facts, keys = [], []
    for i, citation in enumerate(citations, 1):
        if isinstance(citation, str):
            keys.append(citation)
        else:
            doc_id, quote = citation
            keys.append(f"F{i:02d}")
            facts.append(dict(fact_id=keys[-1], document_id=doc_id, quote=quote, text=text))
    result = validate_draft(
        {"summary": [dict(text=text, fact_ids=keys)]},
        snapshot=snap,
        sources=rows or reports(snap),
        facts=facts,
        nominations={},
    )
    return result["summary"][0]["verification_issues"]


def test_t01_late_submission_invalidates_reused_discharge_citation():
    docs = [
        note("request", "标本已送检。"),
        note("result", "镜检发现异型细胞。", LATER, submit_time=CUT),
    ]
    full = build_snapshot(docs, STAY, now=STAY["discharge_time"], mode="post_discharge")
    quote = ("result", "镜检发现异型细胞")
    assert issues(full, quote[1], quote) == []
    assert issues(replay(*docs), quote[1], quote) == ["citation_unverified"]


def test_t02_pathology_review_time_controls_visibility_even_with_earlier_report():
    docs = [note("op", "术中留取标本。"), note("round", "病理结果待回。", LATER)]
    path = [dict(pathology_id="P", report_time=LATER, review_datetime=CUT, diagnosis="增生性病变")]
    before = replay(*docs)
    pending = reports(before, pathology=path)
    assert pending.exams == []
    assert issues(before, "增生性病变", "X01", rows=pending) == ["citation_unverified"]
    after = replay(*docs, cutoff=CUT.replace(minute=1))
    assert issues(after, "增生性病变", "X01", rows=reports(after, pathology=path)) == []


def test_t03_same_day_retelling_cannot_replace_excluded_consultation():
    snap = replay(
        note("history", "既往有心悸。"),
        note("opinion", "会诊判断为甲病。", CUT.replace(hour=7), "consultation_record"),
        note("round", "据会诊意见判断为甲病。", CUT.replace(hour=8)),
    )
    assert [doc["document_id"] for doc in snap.documents] == ["history"]
    assert any("转述" in warning for warning in snap.warnings)
    assert issues(snap, "判断为甲病", ("round", "判断为甲病")) == ["citation_unverified"]


def test_t04_future_revision_of_same_document_cannot_supply_earlier_evidence():
    snap = replay(
        note("history", "主诉乏力。", kind="admission_record"),
        note("course", "补登记输血反应。", LATER, primary_material={"times": {"modified_time": CUT}}),
    )
    assert issues(snap, "输血反应", ("course", "输血反应")) == ["citation_unverified"]
    assert issues(snap, "主诉乏力。", ("history", "主诉乏力。")) == []
    assert issues(snap, "乏力", ("history", "乏力")) == ["wording_unverified"]


def test_t05_future_quality_evidence_stays_out_of_preparation():
    snap = replay(note("request", "申请病理检查。"), note("answer", "已登记病理结果。", CUT))
    qc = dict(
        state="ready",
        completed_at=LATER,
        is_complete=True,
        items=[dict(rule_name="病理核对", status="data_gap", evidence_items=[dict(document_id="answer")])],
    )
    view = prepared(snap, reports(snap), qc)
    assert view.gaps.qc == []
    assert any("质控依据" in warning for warning in view.warnings)


def test_t06_backdating_cutoff_cannot_keep_later_diagnosis_clue_or_hash():
    first = note("initial", "待排诊断：贫血。")
    later = note("round", "待排诊断：缺铁性贫血。", LATER)
    extension = replay(first, later)
    rewind = replay(first, later, cutoff=LATER)
    base = replay(first, cutoff=LATER)
    current = prepared(extension, reports(extension))
    previous = prepared(rewind, reports(rewind))
    assert [c.text for c in current.clues if c.source == "待排诊断"] == ["贫血", "缺铁性贫血"]
    assert [c.text for c in previous.clues if c.source == "待排诊断"] == ["贫血"]
    assert previous.source_content_hash == prepared(base, reports(base)).source_content_hash
    assert previous.source_content_hash != current.source_content_hash


def test_d01_early_addendum_and_late_revision_are_distinct():
    snap = replay(
        note("initial", "腹痛。\n补充诊断 2026-06-02 11:00 胃炎。\n修正诊断 2026-06-05 11:00 胃溃疡。"),
        note("round", "拟完善胃镜。", LATER),
    )
    assert issues(snap, "胃炎", ("initial", "胃炎")) == []
    assert issues(snap, "胃溃疡", ("initial", "胃溃疡")) == ["citation_unverified"]


def test_d02_do_not_present_excluded_diagnosis_as_confirmed():
    """MDT-SIMPLIFY-02-R2：已排除/确诊改写退出正则红灯，转入专项待审（禁止按节批量确认）。"""
    from app.services.mdt_material.validation import requires_individual_review

    snap = replay(note("initial", "待排诊断：肺栓塞。"), note("round", "已排除肺栓塞。", LATER))
    res = validate_draft(
        {"summary": [dict(text="确诊肺栓塞", fact_ids=["F01"])]},
        snapshot=snap,
        sources=reports(snap),
        facts=[dict(fact_id="F01", document_id="round", quote="已排除肺栓塞", text="确诊肺栓塞")],
        nominations={},
    )["summary"][0]
    assert res["review_status"] == "pending_review"
    assert requires_individual_review(res) is True


def test_d03_undated_diagnosis_child_cannot_borrow_admission_clock():
    snap = replay(
        note(
            "initial",
            "主诉口渴。\n\n糖尿病",
            kind="admission_record",
            sections=[dict(section_key="admission_record_diagnosis", text="糖尿病")],
        ),
        note("round", "拟进一步查血糖。", LATER),
    )
    assert any("诊断" in warning for warning in snap.warnings)
    assert issues(snap, "糖尿病", ("initial", "糖尿病")) == ["citation_unverified"]


def test_d04_diagnostic_basis_reports_opposite_results_for_same_date():
    snap = replay(note("initial", "尿检送检。"), note("round", "复核2026-06-02 尿蛋白：阳性。", LATER))
    rows = reports(
        snap, labs=[dict(document_id="urine", item_name="尿蛋白", result="阴性", report_time=EARLY)]
    )
    (alert,) = anomalies.detect(snap.documents, rows, snap.cutoff_time)
    assert alert["item"] == "尿蛋白" and alert["kind"] == "记录矛盾"
    assert set(alert["document_ids"]) == {"urine", "round"}


def test_s01_preoperative_plan_cannot_quote_a_completed_procedure():
    snap = replay(
        note("plan", "拟行清创术。", kind="presurg_discussion"),
        note("op", "已行清创术。", CUT, "operation_record"),
    )
    assert issues(snap, "已行清创术", ("plan", "已行清创术")) == ["citation_unverified"]


def test_s02_finish_time_cannot_be_substituted_for_start_time():
    snap = replay(
        note("anesthesia", "麻醉开始 08:10。"),
        note("op", "手术开始 08:45。手术结束 09:30。", LATER, "operation_record"),
    )
    assert issues(snap, "手术开始 09:30", ("op", "手术开始 08:45")) == ["number_unverified"]


def test_s03_blood_loss_must_not_borrow_drain_volume():
    """MDT-SIMPLIFY-02-R2：自由文本跨引文主语借数退出中文主语正则推断，非逐字句进入 pending_review 交医生核对原文。"""
    snap = replay(
        note("op", "术中失血 80 mL。", kind="operation_record"),
        note("post", "术后引流 150 mL。", LATER),
    )
    assert issues(snap, "术中失血 150 mL", ("op", "术中失血 80 mL"), ("post", "术后引流 150 mL")) == [
        "wording_unverified"
    ]


def test_s04_specimen_count_does_not_prove_the_number_of_procedures():
    snap = replay(
        note("op", "术中取样 1 次。", kind="operation_record"),
        note("handoff", "标本送检 3 次。", LATER),
    )
    assert issues(snap, "术中取样 3 次", ("op", "术中取样 1 次")) == ["number_unverified"]


def test_o01_later_cancellation_cannot_support_stopped_claim():
    snap = replay(note("plan", "记录甲药用药计划。"), note("round", "核对甲药医嘱。", LATER))
    rows = reports(snap, orders=[order("A", "甲药", "6", canceled_datetime=CUT.replace(hour=11))])
    assert issues(snap, "甲药已取消", "O01", rows=rows) == ["wording_unverified"]


def test_o02_stop_record_is_not_evidence_for_active_dose():
    snap = replay(note("early", "甲药 6 mg。"), note("round", "甲药已停。", LATER))
    rows = reports(snap, orders=[order("A", "甲药", "6", stop_datetime=LATER)])
    assert [row["record_id"] for row in rows.stopped_orders] == ["A"]
    assert rows.orders == []
    assert "citation_unverified" in issues(snap, "在用甲药 6 mg", "O01", rows=rows)


def test_o03_other_active_drug_does_not_confirm_transcribed_dose():
    snap = replay(note("round", "转述甲药 8 mg。", LATER), note("plan", "甲药与乙药均已开立。"))
    rows = reports(snap, orders=[order("A", "甲药", "2"), order("B", "乙药", "8")])
    assert issues(snap, "甲药 8 mg", "O01", "O02", rows=rows) == ["number_unverified"]


def test_o04_changed_dose_must_not_inherit_old_prescription_time():
    snap = replay(note("plan", "甲药 1 mg。"), note("change", "甲药改量。", LATER))
    replacement = {**order("B", "甲药", "2"), "prescribed_datetime": LATER}
    rows = reports(snap, orders=[replacement, order("A", "甲药", "1")])
    assert [row["record_id"] for row in rows.orders] == ["B"]
    assert issues(snap, "06月02日 甲药 2 mg", "O01", rows=rows) == ["number_unverified"]


def test_o05_future_start_is_only_a_narrative_mention_at_cutoff():
    snap = replay(note("plan", "明日拟用丙药。"), note("round", "用药计划待核。", LATER))
    rows = reports(snap, orders=[order("A", "丙药", "5", planned_start_datetime=CUT)])
    view = prepared(snap, rows)
    assert view.availability["drug_order"] == "empty"
    assert any(c.source == "病程转述" and "长期医嘱" in c.text for c in view.clues)
    assert all(c.source != "长期医嘱" for c in view.clues)


def test_l01_wrong_side_in_quote_cannot_be_rescued_by_another_note():
    snap = replay(note("exam", "左膝压痛。"), note("round", "右膝压痛。", LATER))
    assert issues(snap, "右膝压痛", ("exam", "右膝压痛")) == ["citation_unverified"]


def test_l02_measurement_from_contralateral_report_is_not_interchangeable():
    """MDT-SIMPLIFY-02-R2：自由文本检查结论左右侧别绑定退出正则推断，非逐字句进入 pending_review 交医生核对；结构化源直出避免重写。"""
    snap = replay(note("round", "双侧结节复查。", LATER))
    rows = reports(
        snap,
        exams=[
            dict(exam_id="A", report_time=EARLY, conclusion="左叶结节 3 mm"),
            dict(exam_id="B", report_time=LATER, conclusion="右叶结节 9 mm"),
        ],
    )
    assert issues(snap, "左叶结节 9 mm", "X01", "X02", rows=rows) == ["wording_unverified"]


def test_a01_allergy_negation_applies_to_the_second_list_item_too():
    snap = replay(
        note("history", "否认甲药、乙药过敏。", kind="admission_record"),
        note("round", "再次核对乙药过敏史。", LATER),
    )
    assert issues(snap, "乙药过敏", ("history", "乙药过敏")) == ["citation_unverified"]


def test_a02_positive_allergy_history_cannot_be_rewritten_as_negative():
    """MDT-SIMPLIFY-02-R2：过敏史正反否定改写退出正则红灯，转入专项待审（禁止按节批量确认）。"""
    from app.services.mdt_material.validation import requires_individual_review

    snap = replay(note("initial", "过敏史待核。"), note("round", "有甲药过敏史。", LATER))
    res = validate_draft(
        {"summary": [dict(text="否认甲药过敏史", fact_ids=["F01"])]},
        snapshot=snap,
        sources=reports(snap),
        facts=[dict(fact_id="F01", document_id="round", quote="有甲药过敏史", text="否认甲药过敏史")],
        nominations={},
    )["summary"][0]
    assert res["review_status"] == "pending_review"
    assert requires_individual_review(res) is True


def test_a03_skin_test_polarity_must_match_the_cited_result():
    snap = replay(note("initial", "乙药皮试待回。"), note("round", "乙药皮试阳性。", LATER))
    rows = reports(
        snap, labs=[dict(document_id="skin", item_name="乙药皮试", result="阴性", report_time=LATER)]
    )
    assert issues(snap, "乙药皮试阳性", "L01", rows=rows) == ["citation_unverified"]


def test_m01_unavailable_pathology_source_does_not_become_a_report():
    snap = replay(note("op", "标本送检。"), note("round", "病理转述为良性。", LATER))
    rows = reports(snap, pathology=None)
    view = prepared(snap, rows)
    assert any("病理报告结构化来源不可用" in warning for warning in view.warnings)
    assert any(c.source == "病程转述" and "检查报告" in c.text for c in view.clues)
    assert issues(snap, "病理良性", "X01", rows=rows) == ["citation_unverified"]


def test_m02_no_record_does_not_imply_absence_of_symptoms():
    snap = replay(note("history", "主诉头痛。"), note("round", "精神可。", LATER))
    assert issues(snap, "病历未见") == []
    assert issues(snap, "病历未见胸痛") == ["citation_unverified"]


def test_m03_two_documents_cannot_be_joined_into_one_quote():
    snap = replay(note("early", "伤口红肿。"), note("late", "出现渗液。", LATER))
    assert issues(snap, "伤口红肿。出现渗液。", ("early", "伤口红肿。出现渗液。")) == ["citation_unverified"]


def test_m04_ambiguous_document_id_cannot_authorize_an_invented_source():
    snap = replay(note("shared", "心悸缓解。"), note("shared", "头痛加重。", LATER))
    assert issues(snap, "头痛加重", ("shared", "头痛加重")) == ["citation_unverified"]


def test_n01_identical_text_can_be_cited_through_a_preserved_alias():
    snap = replay(note("original", "主诉“胸 闷”好转。"), note("copy", "主诉“胸 闷”好转。", LATER))
    (doc,) = snap.documents
    assert doc["aliases"] == ["copy"]
    assert issues(snap, '主诉"胸闷"好转', ("copy", '主诉"胸闷"好转')) == []
    # 省略前缀的短改写通过别名解析不报引文冲突，按 AI 归纳进入待医生确认。
    assert issues(snap, "胸闷好转", ("copy", '主诉"胸闷"好转')) == ["wording_unverified"]


def test_n02_serial_results_on_different_dates_are_not_a_contradiction():
    snap = replay(
        note("early", "2026-06-02 尿蛋白：阳性。"), note("repeat", "2026-06-03 尿蛋白：阴性。", LATER)
    )
    rows = reports(snap)
    assert len(snap.documents) == 2
    assert anomalies.detect(snap.documents, rows, snap.cutoff_time) == []
    assert issues(snap, "尿蛋白：阴性", ("repeat", "尿蛋白：阴性")) == []
    assert issues(snap, "尿蛋白阴性", ("repeat", "尿蛋白：阴性")) == ["wording_unverified"]


def test_n03_two_sides_with_distinct_measurements_match_their_own_reports():
    snap = replay(note("round", "双侧复查。", LATER))
    rows = reports(
        snap,
        exams=[
            dict(exam_id="A", report_time=EARLY, conclusion="左眼眼压 12 mmHg"),
            dict(exam_id="B", report_time=LATER, conclusion="右眼眼压 15 mmHg"),
        ],
    )
    assert issues(snap, "左眼眼压 12 mmHg，右眼眼压 15 mmHg", "X01", "X02", rows=rows) == []


def test_n04_course_and_lab_agree_on_date_value_unit_and_direction():
    snap = replay(note("initial", "已送检。"), note("round", "2026-06-02 血红蛋白 96 g/L。", LATER))
    rows = reports(
        snap,
        labs=[
            dict(
                document_id="hb",
                item_name="血红蛋白",
                result="96",
                unit="g/L",
                report_time=EARLY,
                abnormal_indicator="L",
            ),
        ],
    )
    assert anomalies.detect(snap.documents, rows, snap.cutoff_time) == []
    assert issues(snap, "血红蛋白 96 g/L", "L01", rows=rows) == []
    # 带日期和定性改写的自由拼接不报数值或引文冲突，按 AI 归纳进入待医生确认。
    assert issues(snap, "2026-06-02 血红蛋白 96 g/L，偏低", "L01", rows=rows) == ["wording_unverified"]
