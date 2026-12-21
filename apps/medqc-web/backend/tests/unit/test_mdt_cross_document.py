"""MDT 跨文书时点、来源与引用完整性自查（MDT-SIMPLIFY-03）。

保留全部跨文书时点截断、补写时间、未来修订、未核实病理、会诊转述排除、未定日期诊断、
医嘱停嘱/撤销、缺失来源、引文边界与别名溯源测试；将旧红黄灯 verification_issues 断言
收敛为确定性快照/来源/引用完整性断言。
"""

from datetime import datetime
from unittest.mock import patch

from app.services.mdt_material import anomalies, sources
from app.services.mdt_material.clues import prepare_case
from app.services.mdt_material.snapshot import build_snapshot
from app.services.mdt_material.validation import locate_quote, resolve_references, validate_draft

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
    tables = {LAB: labs, EXAM: exams, PATH: pathology, ORDER: orders}
    with patch.object(sources, "_read", return_value=("synthetic", tables)):
        return sources.load_sources(**CASE, admission_time=snap.admission_time, cutoff_time=snap.cutoff_time)


def prepared(snap, rows, qc=None):
    return prepare_case(identity=CASE, registration=STAY, snap=snap, sources=rows, qc_result=qc)


def valid_refs(snap, text, *citations, rows=None):
    """返回经过确定性快照与同病例解析后真实有效的引用列表。"""
    facts, keys = [], []
    for i, citation in enumerate(citations, 1):
        if isinstance(citation, str):
            keys.append(citation)
        else:
            doc_id, quote = citation
            keys.append(f"F{i:02d}")
            facts.append(dict(fact_id=keys[-1], document_id=doc_id, quote=quote, text=text))
    result = validate_draft(
        {"summary": [dict(block_id="b-s-1", text=text, fact_ids=keys)]},
        snapshot=snap,
        sources=rows or reports(snap),
        facts=facts,
        nominations={},
    )
    return result["summary"][0]["fact_ids"], result.get("warnings") or []


def test_t01_late_submission_invalidates_reused_discharge_citation():
    docs = [
        note("request", "标本已送检。"),
        note("result", "镜检发现异型细胞。", LATER, submit_time=CUT),
    ]
    full = build_snapshot(docs, STAY, now=STAY["discharge_time"], mode="post_discharge")
    quote = ("result", "镜检发现异型细胞")
    refs_full, _ = valid_refs(full, quote[1], quote)
    refs_replay, warnings_replay = valid_refs(replay(*docs), quote[1], quote)
    assert refs_full == ["F01"]
    assert refs_replay == [] and warnings_replay


def test_t02_pathology_review_time_controls_visibility_even_with_earlier_report():
    docs = [note("op", "术中留取标本。"), note("round", "病理结果待回。", LATER)]
    path = [dict(pathology_id="P", report_time=LATER, review_datetime=CUT, diagnosis="增生性病变")]
    before = replay(*docs)
    pending = reports(before, pathology=path)
    assert pending.exams == []
    refs_before, _ = valid_refs(before, "增生性病变", "X01", rows=pending)
    assert refs_before == []
    after = replay(*docs, cutoff=CUT.replace(minute=1))
    refs_after, _ = valid_refs(after, "增生性病变", "X01", rows=reports(after, pathology=path))
    assert refs_after == ["X01"]


def test_t03_same_day_retelling_cannot_replace_excluded_consultation():
    snap = replay(
        note("history", "既往有心悸。"),
        note("opinion", "会诊判断为甲病。", CUT.replace(hour=7), "consultation_record"),
        note("round", "据会诊意见判断为甲病。", CUT.replace(hour=8)),
    )
    assert [doc["document_id"] for doc in snap.documents] == ["history"]
    assert any("转述" in warning for warning in snap.warnings)
    refs, _ = valid_refs(snap, "判断为甲病", ("round", "判断为甲病"))
    assert refs == []


def test_t04_future_revision_of_same_document_cannot_supply_earlier_evidence():
    snap = replay(
        note("history", "主诉乏力。", kind="admission_record"),
        note("course", "补登记输血反应。", LATER, primary_material={"times": {"modified_time": CUT}}),
    )
    refs_future, _ = valid_refs(snap, "输血反应", ("course", "输血反应"))
    refs_valid, _ = valid_refs(snap, "主诉乏力。", ("history", "主诉乏力。"))
    assert refs_future == []
    assert refs_valid == ["F01"]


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
    refs_early, _ = valid_refs(snap, "胃炎", ("initial", "胃炎"))
    refs_late, _ = valid_refs(snap, "胃溃疡", ("initial", "胃溃疡"))
    assert refs_early == ["F01"]
    assert refs_late == []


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
    refs, _ = valid_refs(snap, "糖尿病", ("initial", "糖尿病"))
    assert refs == []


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
    refs, _ = valid_refs(snap, "已行清创术", ("plan", "已行清创术"))
    assert refs == []


def test_o02_stop_record_is_not_evidence_for_active_dose():
    snap = replay(note("early", "甲药 6 mg。"), note("round", "甲药已停。", LATER))
    rows = reports(snap, orders=[order("A", "甲药", "6", stop_datetime=LATER)])
    assert [row["record_id"] for row in rows.stopped_orders] == ["A"]
    assert rows.orders == []
    refs, _ = valid_refs(snap, "在用甲药 6 mg", "O01", rows=rows)
    assert refs == []


def test_o04_changed_dose_keeps_latest_active_order():
    snap = replay(note("plan", "甲药 1 mg。"), note("change", "甲药改量。", LATER))
    replacement = {**order("B", "甲药", "2"), "prescribed_datetime": LATER}
    rows = reports(snap, orders=[replacement, order("A", "甲药", "1")])
    assert [row["record_id"] for row in rows.orders] == ["B"]
    assert rows.orders[0]["dose"] == "2"


def test_a01_allergy_negation_blocks_truncated_second_item_quote():
    assert locate_quote("否认青霉素、磺胺类药物过敏。", "磺胺类药物过敏") is None
    assert locate_quote("否认青霉素、磺胺类药物过敏。", "否认青霉素、磺胺类药物过敏") is not None


def test_m01_unavailable_pathology_source_does_not_become_a_report():
    snap = replay(note("round", "病理送检。", LATER))
    rows = reports(snap, pathology=None)
    assert "pathology_exam_report" in rows.missing_tables
    refs, _ = valid_refs(snap, "病理回报良性", "X01", rows=rows)
    assert refs == []


def test_m03_two_documents_cannot_be_joined_into_one_quote():
    snap = replay(note("d1", "头晕3天。"), note("d2", "无呕吐。", LATER))
    refs, _ = valid_refs(snap, "头晕3天无呕吐", ("d1", "头晕3天。无呕吐。"))
    assert refs == []


def test_m04_ambiguous_document_id_cannot_authorize_an_invented_source():
    snap = replay(note("dup", "文档甲"), note("dup", "文档乙", LATER))
    refs_map = resolve_references(
        snap,
        reports(snap),
        [dict(fact_id="F01", document_id="dup", quote="文档甲")],
    )
    assert refs_map["F01"] is None


def test_n01_identical_text_can_be_cited_through_a_preserved_alias():
    snap = replay(note("d1", "无明显胸痛。"), note("d2", "无明显胸痛。", LATER))
    assert len(snap.documents) == 1
    assert "d2" in snap.documents[0].get("aliases", ())
    refs, _ = valid_refs(snap, "无明显胸痛。", ("d2", "无明显胸痛。"))
    assert refs == ["F01"]
