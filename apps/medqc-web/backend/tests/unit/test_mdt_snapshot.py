"""MDT 时点隔离，只用仓库内的合成反例。"""

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.services.mdt_material.snapshot import build_snapshot

FIXTURES = Path(__file__).resolve().parents[5] / "docs/superpowers/mdt-v1/fixtures"
CASES = {c["id"]: c for c in json.loads((FIXTURES / "counterexamples.json").read_text("utf-8"))["cases"]}
FLOW = json.loads((FIXTURES / "workflow.json").read_text("utf-8"))
NOW = datetime(2026, 8, 11, 10)
ADMISSION = {"admission_datetime": datetime(2026, 8, 1, 8)}
STAY = {**ADMISSION, "discharge_datetime": FLOW["case"]["discharged_at"]}
A = datetime(2026, 8, 4, 9)
B = datetime(2026, 8, 6, 14)


def note(doc_id, when, kind="daily_course_record", content=None, **fields):
    return dict(document_id=doc_id, record_time=when, document_type=kind, content=content or doc_id, **fields)


def ids(snapshot):
    return [d["document_id"] for d in snapshot.documents]


def test_current_view_keeps_late_revision_out_of_earlier_replay():
    from app.services.bundles import assembly, emr_view

    entry = assembly._inventory_entry(
        table_name="daily_course_record",
        row=dict(document_id="early", record_time=A, last_modified_datetime=B, record_content="修订后正文"),
    )
    normalized = emr_view._normalize_source_document(raw_doc=entry, index=0, execution_domain="synthetic")
    assert not build_snapshot(
        [normalized], STAY, now=NOW, mode="replay", anchor_type="manual", cutoff_time=B
    ).documents
    assert ids(build_snapshot([normalized], STAY, now=NOW)) == ["early"]


def test_view_index_cannot_substitute_for_source_identity():
    raw = note("", A, "consultation_record", "MDT", id="consultation_record::1")
    snap = build_snapshot([raw], STAY, now=NOW)
    assert not snap.anchors and not snap.documents and snap.warnings


def test_legacy_document_missing_patient_key_is_rejected_before_visit_only_query(monkeypatch):
    from app.services.bundles import assembly
    from app.services.case_material_snapshot import MaterialSnapshotError

    monkeypatch.setattr(assembly, "_source_engine", lambda schema: object())
    monkeypatch.setattr(assembly, "_get_table_columns", lambda schema, table: {"visit_id", "record_content"})
    with pytest.raises(MaterialSnapshotError, match="material_identity_or_source_mismatch"):
        assembly._select_records(
            schema="cdm",
            table="consultation_record",
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id="SYN-V",
            require_case_keys=True,
        )


@pytest.mark.parametrize("suffix, expected", [("晚补内容", ["early"]), ("无法对应", [])])
def test_diagnosis_merged_for_display_does_not_inherit_parent_clock(suffix, expected):
    kind = "admission_record_diagnosis"
    early = note(
        "early",
        A,
        "admission_record",
        f"原文\n\n{suffix}",
        sections=[dict(section_key=kind, source_field=kind, text="晚补内容")],
        data_quality_flags=["merged:" + kind],
    )
    snap = build_snapshot([early], STAY, now=NOW)
    assert ids(snap) == expected and snap.warnings
    assert "晚补内容" not in repr(snap)


def test_workflow_replay_switch_is_repeatable_and_metadata_has_no_answers():
    docs = [
        note("A", A, "consultation_record", "SYN-A-ANSWER", department="肾内科"),
        note("B", B, "consultation_record", "SYN-B-ANSWER", department="多学科会诊"),
        note("old", "2026-08-03T22:00:00Z", content="此前记录", raw="SYN-LATEST-QC"),
        note("new", "2026-08-05T09:00:00", content="LVEF 38%，131 μmol/L"),
        note("dis", "2026-08-10T09:00:00", "discharge_record", "SYN-DISCHARGE-DX"),
    ]
    case = CASES["replay-b-then-a"]["expected"]
    post = build_snapshot(docs, STAY, now=NOW, mode="post_discharge")
    assert ids(post) == ["old", "A", "new", "B", "dis"]
    assert post.cutoff_time == post.discharge_time
    b = build_snapshot(docs, STAY, now=NOW)
    a = build_snapshot(docs, STAY, now=NOW, mode="replay", anchor_type="consultation", anchor_record_id="A")
    assert ids(a) == ["old"]
    assert ids(b) == ["old", "A", "new"]
    assert b == build_snapshot(docs[::-1], STAY, now=NOW)
    assert b.default_mode == "replay" and b.default_anchor_record_id == "B"
    response = FLOW["prepare_b"]["response"]["body"]
    assert b.anchor == response["selected"]["anchor"]
    assert [dict(row, record_time=row["record_time"].isoformat()) for row in b.anchors] == response["anchors"]
    assert a.documents[0]["dt"] == datetime(2026, 8, 4, 6, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert all(marker not in repr(a) for marker in case["forbidden_at_a"])
    assert all(marker not in repr(b) for marker in case["forbidden_at_b"])


def test_anchor_precedence_and_optional_discussions():
    docs = [
        note("p", A, "presurg_discussion"),
        note("d", B, "diffcase_discussion_record"),
        note("u", None, "consultation_record", display_time=A, request_time=A),
    ]
    no_consult = build_snapshot(docs, STAY, now=NOW)
    assert no_consult.default_mode == "post_discharge" and no_consult.anchor is None
    assert [a["anchor_type"] for a in no_consult.anchors] == ["presurg_discussion", "diffcase_discussion"]
    discussion = build_snapshot(
        docs, STAY, now=NOW, mode="replay", anchor_type="diffcase_discussion", anchor_record_id="d"
    )
    assert ids(discussion) == ["p"]
    docs += [note("x", A, "consultation_record"), note("y", B, "consultation_record")]
    assert build_snapshot(docs, STAY, now=NOW).default_anchor_record_id == "y"
    docs += [
        note("m", A, "consultation_record", "联合会诊"),
        note("n", "2026-08-05 10:00", "consultation_record", "MDT"),
    ]
    assert build_snapshot(docs, STAY, now=NOW).default_anchor_record_id == "n"


def test_earlier_cutoff_does_not_move_session_window_and_excludes_same_day_retelling():
    case = CASES["replay-window"]
    data = case["input"]
    docs = [note(r["id"], r["available_at"], r["kind"]) for r in data["records"]]
    retelling = CASES["same-day-retelling"]["input"]["note"]
    docs += [
        note("retold", retelling["available_at"], content=retelling["text"]),
        note("at", data["cutoff_time"]),
        note("later-submit", A, submit_time=data["cutoff_time"]),
        note("visible-later", A, available_at=B),
        note("no-clock", "2026-08-04"),
        note("outside", "2026-08-01T07:59:59"),
    ]
    snapshot = build_snapshot(
        docs,
        STAY,
        now=NOW,
        mode="replay",
        anchor_type="consultation",
        anchor_record_id="B",
        cutoff_time=datetime.fromisoformat(data["cutoff_time"]),
    )
    assert ids(snapshot) == case["expected"]["visible_ids"]
    assert "SYN-B-ANSWER" not in repr(snapshot)
    assert "时间" in str(snapshot.warnings) and "转述" in str(snapshot.warnings)


def test_manual_and_live_modes_treat_prior_consultation_differently():
    docs = [note("prior", "2026-08-05T14:00:00", "consultation_record"), note("exact", B)]
    manual = build_snapshot(docs, STAY, now=NOW, mode="replay", anchor_type="manual", cutoff_time=B)
    assert manual.anchor == {"anchor_type": "manual", "anchor_record_id": None}
    assert ids(manual) == []
    live = build_snapshot(docs, ADMISSION, now=NOW, cutoff_time=B)
    assert live.default_mode == "live" and live.anchor is None
    assert ids(live) == ["prior"]
    assert build_snapshot([], ADMISSION, now=NOW).cutoff_time.replace(tzinfo=None) == NOW


@pytest.mark.parametrize(
    "reg, options",
    [
        ({}, {}),
        ({"admission_date": "2026-08-01"}, {}),
        ({**STAY, "discharge_datetime": "invalid"}, {}),
        ({**STAY, "discharge_datetime": "2026-07-01 09:00"}, {}),
        ({**STAY, "discharge_datetime": "2026-08-12 10:00"}, {}),
        (ADMISSION, {"mode": "replay"}),
        (ADMISSION, {"mode": "post_discharge"}),
        (ADMISSION, {"cutoff_time": datetime(2026, 8, 11, 11)}),
        (ADMISSION, {"anchor_type": "manual", "cutoff_time": A}),
        (STAY, {"mode": "live"}),
        (STAY, {"mode": "invalid"}),
        (STAY, {"mode": "post_discharge", "cutoff_time": A}),
        (STAY, {"mode": "post_discharge", "anchor_record_id": "A"}),
        (STAY, {"mode": "replay", "anchor_type": "manual"}),
        (STAY, {"mode": "replay", "anchor_type": "manual", "cutoff_time": A, "anchor_record_id": "A"}),
        (STAY, {"mode": "replay", "anchor_type": "manual", "cutoff_time": datetime(2026, 8, 1, 7)}),
        (STAY, {"mode": "replay", "anchor_type": "manual", "cutoff_time": NOW}),
        (STAY, {"mode": "replay", "anchor_type": "consultation", "anchor_record_id": "OTHER"}),
        (STAY, {"mode": "replay", "anchor_type": "presurg_discussion", "anchor_record_id": "A"}),
        (STAY, {"mode": "replay", "anchor_type": "consultation", "anchor_record_id": "A", "cutoff_time": B}),
    ],
)
def test_invalid_boundaries_and_forged_anchors_fail_closed(reg, options):
    with pytest.raises(ValueError, match=r"[\u4e00-\u9fff]") as error:
        build_snapshot([note("A", A, "consultation_record")], reg, now=NOW, **options)
    assert "OTHER" not in str(error.value)


def test_diagnosis_addenda_need_independent_proof_of_time():
    segments = [dict(seg, content=seg["id"]) for seg in CASES["late-diagnosis"]["input"]["segments"]]
    docs = [
        note("adm", "2026-08-02 10:00", "admission_record", "主诉：甲", segments=segments),
        note(
            "first",
            "2026-08-02 11:00",
            "first_course_record",
            "初步诊断：乙\n补充诊断（2026-08-03 10:00）：早补\n修正诊断：无时点\n出院诊断：晚补",
        ),
    ]
    snapshot = build_snapshot(docs, ADMISSION, now=NOW, cutoff_time=A)
    body = str(snapshot.documents)
    assert all(marker in body for marker in ["甲", "乙", "initial", "早补"])
    assert all(marker not in body for marker in ["late", "unknown", "无时点", "晚补"])
    assert "补写" in str(snapshot.warnings)


def test_dedup_after_projection_keeps_full_text_aliases_and_tiers():
    prefix = "共同模板" * 300
    docs = [
        note("a", "2026-08-02 08:00", content=prefix + "PCT 0.02%"),
        note("b", "2026-08-02 08:00", content=prefix + "PCT 0.02%\n补充诊断：晚补"),
        note("c", "2026-08-02 08:00", content=prefix + "PCT 0.02 ng/mL"),
        note("d", "2026-08-02 09:00", "senior_course_record"),
        note("e", "2026-08-03 14:00"),
        note("f", A, "labtest_item_report"),
        note("g", A, "exam_item_report"),
        note("h", A, "inpat_drug_order"),
        note("i", A, "mr"),
    ]
    snap = build_snapshot(docs, ADMISSION, now=NOW, cutoff_time=B)
    assert ids(snap) == ["a", "c", "d", "e"]
    assert snap.documents[0]["aliases"] == ["b"]
    assert "血小板压积 0.02%" in snap.documents[0]["content"]
    assert "血小板压积" not in snap.documents[1]["content"]
    assert [doc["tier"] for doc in snap.documents] == ["light", "light", "intensive", "intensive"]
    assert all(
        set(d) == {"document_id", "document_type", "title", "category", "dt", "content", "tier", "aliases"}
        for d in snap.documents
    )


def test_bundle_display_fallback_and_terminal_or_unselected_versions_are_not_evidence():
    docs = [
        note("fake", A, "consultation_record", record_time_source="source_submit_time"),
        note("dx", A, "diagnosis"),
        note("frontpage", A, "mr_diagnosis"),
        note("other", A, group_key="frontpage"),
        note("superseded", A, material_selected=False),
        note("disabled", A, material_rule_usable=False),
        note("future", A, last_modified_datetime=B),
        note("updated", A, primary_material={"times": {"modified_time": B}}),
        note("legacy", A, daily_material={"modified_time": B}),
        note("conflict", A, primary_material_scope={"uncertain_fields": ["body"]}),
        note("preview", A, content=" ", text_preview="不完整的正文"),
        {"id": "ok", "doc_type": "daily_course_record", "record_datetime": A, "name": "隐私", "text": "甲"},
    ]
    snapshot = build_snapshot(docs, STAY, now=NOW, mode="replay", anchor_type="manual", cutoff_time=B)
    assert snapshot.anchors == []
    assert ids(snapshot) == ["ok"]
    assert "隐私" not in repr(snapshot)
    assert "时间" in str(snapshot.warnings)


def test_sections_override_assembled_text_when_their_independent_clocks_matter():
    sections = [
        {"section_label": "主诉", "text": "甲"},
        {"section_label": "补充诊断", "text": "乙", "record_time": A},
        {"section_label": "修正诊断", "text": "晚补", "record_time": B},
        {"section_label": "出院诊断", "text": "不明", "available_at": None},
    ]
    doc = note("1", "2026-08-02 10:00", "admission_record", "甲乙晚补不明", sections=sections)
    visible = build_snapshot([doc], ADMISSION, now=NOW, cutoff_time=B)
    assert visible.documents[0]["content"] == "主诉：甲\n补充诊断：乙"
    assert "补写" in str(visible.warnings)


def test_same_day_replay_preserves_unrelated_entries_and_blocks_retold_discussion():
    documents = [
        note("safe", "2026-08-06 07:00", content="晨间查房时未诉胸闷。"),
        note("retold", "2026-08-06 09:00", content="术前讨论意见如下，内部结论。"),
        note("p", B, "presurg_discussion"),
    ]
    projected = build_snapshot(
        documents, STAY, now=NOW, mode="replay", anchor_type="presurg_discussion", anchor_record_id="p"
    )
    assert ids(projected) == ["safe"]
    assert "内部结论" not in repr(projected)


def test_same_day_replay_admits_only_standalone_consult_intent_without_answer_signals():
    at = "2026-08-06 09:00"
    safe = "新发合成症状。拟请会诊。"
    docs = [
        note("anchor", B, "consultation_record"),
        note("intent", at, content=safe),
        note("only", at, content="拟请会诊。"),
        note("mixed", at, content="会诊意见为合成意见。拟请会诊。"),
        note("after", at, content="拟请会诊。意见为合成意见。"),
        note("before", at, content="专家建议合成意见。拟请会诊。"),
        note("unknown", at, content="由上级作出内部判断。拟请会诊。"),
        note("spaced", at, content="会 诊后转科。拟请会诊。"),
        note("embedded", at, content="转述拟请会诊意见为合成意见。"),
        note("title", at, content=safe, title="术前讨论意见"),
        note("session", at, "consultation_record", safe),
    ]
    projected = build_snapshot(docs, STAY, now=NOW)
    assert ids(projected) == ["intent", "only"] and projected.documents[0]["content"] == safe
    assert not projected.documents[0]["aliases"]
    assert "合成意见" not in repr(projected) and "转述" in str(projected.warnings)
