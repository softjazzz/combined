"""只用合成投影核对，回放对照的独立临床读取由内存文书替代。"""

from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi.encoders import jsonable_encoder

from app.services.mdt_material import review_evidence as review
from app.services.mdt_material.context import CaseContext, selection_token
from app.services.mdt_material.length import limits
from app.services.mdt_material.rules import nominate
from app.services.mdt_material.snapshot import build_snapshot, parse_time
from app.services.mdt_material.sources import SourceSet
from app.services.mdt_material.validation import structured_evidence

CASE = dict(institute_id="H", patient_id="SYN", visit_id="V")
ANCHOR = {"anchor_type": "consultation", "anchor_record_id": "B"}
EARLY = parse_time("2026-08-03 11:00")
END = parse_time("2026-08-06 12:00")
OPINION = "申请目的：隐藏。会诊意见：仅意见。会诊执行：隐藏。"


def note(key, content, stamp=EARLY, kind="daily_course_record"):
    return dict(document_id=key, document_type=kind, record_time=stamp, content=content, title="合成")


@pytest.fixture
def case(monkeypatch):
    text = "前文。晨间 未诉胸闷。后文。08-03 肌酐 14.2 μmol/L。呕血。补充诊断：2026-08-06 12:00 隐藏"
    docs = [
        note("d", text),
        note("alias", text),
        note("A", "会诊意见：隐藏。", "2026-08-06 09:00", "consultation_record"),
        note("B", OPINION, "2026-08-06 14:00", "consultation_record"),
    ]
    snap = build_snapshot(
        docs,
        {"admission_time": "2026-08-01 09:00", "discharge_time": "2026-08-08 12:00"},
        now=parse_time("2026-08-09 12:00"),
        mode="replay",
        cutoff_time=END,
        **ANCHOR,
    )
    lab = dict(
        record_id="lab",
        item_code="",
        item_name="肌酐",
        value="142",
        unit="μmol/L",
        abnormal_indicator="H",
        reference_range="55-110",
        report_time=EARLY,
        available_at=EARLY,
    )
    exam = dict(
        record_id="exam", exam_name="心脏超声", conclusion="LVEF 38%", report_time=EARLY, available_at=EARLY
    )
    order = dict(
        record_id="order",
        drug_name="依诺肝素钠",
        dose="1",
        unit="mg",
        prescribed_datetime=EARLY,
        available_at=EARLY,
    )
    sources = SourceSet(
        {"drug_order": "available"}, [dict(lab, item_name="隐藏"), lab], [exam], [order], "source"
    )
    prepared = SimpleNamespace(
        source_content_hash="hash", source_token=selection_token("fake", "source", CASE)
    )
    ctx = CaseContext(prepared, snap, sources, nominate(snap, sources), None)
    fact = dict(fact_id="F001", document_id="alias", start=3, end=10, quote="晨间未诉胸闷")
    evidence = jsonable_encoder(
        dict(facts=[fact], structured=structured_evidence(sources), **ctx.nominations)
    )
    content = {section: [] for section in limits("standard")}
    content.update(
        title={"fact_ids": ["Q01"]},
        summary=[{"fact_ids": ["F001", "F002", "F003"]}],
        issues=[],
        data_alerts=[{"alert": "A01"}],
        rule_hints=[{"rule": "R03"}],
        labs=[{"fact_id": "L02"}],
        exams=[{"fact_id": "X01"}],
        orders=[{"fact_id": "O01"}],
    )
    row = dict(
        content_json=content,
        **CASE,
        **ANCHOR,
        mode="replay",
        cutoff_time=END,
        source_id="fake",
        source_binding="source",
        source_content_hash="hash",
        evidence_json=evidence,
        inputs_json=dict(
            **CASE,
            mode="replay",
            cutoff_time=END.isoformat(),
            anchor=ANCHOR,
            discussion_points=[{"text": "确认问题"}],
            source_token=prepared.source_token,
            source_content_hash="hash",
        ),
    )
    monkeypatch.setattr(review, "source_binding", lambda key: "source")
    monkeypatch.setattr(review, "read_scope", lambda key: nullcontext())

    def load(**kwargs):
        assert kwargs == dict(**CASE, require_case_keys=True)
        return {"documents": docs}

    monkeypatch.setattr(review, "load_current_documents", load)
    return row, ctx, docs


def test_projected_quote_and_one_row_per_reference(case):
    row, ctx, _ = case
    items = review.resolve_evidence(row, ctx, ["F001", "L02", "X01", "O01", "Q01"])
    assert all(item["available"] for item in items)
    assert "隐藏" not in str(items)
    fact, lab, exam, order, question = items
    assert (
        fact["before"] == "前文。" and fact["quote"] == "晨间 未诉胸闷" and fact["after"].startswith("。后文")
    )
    assert all(value in lab["quote"] for value in ("肌酐", "142", "μmol/L", "H", "55-110"))
    assert "LVEF 38%" in exam["quote"] and "依诺肝素钠" in order["quote"]
    assert question["quote"] == "确认问题"


def test_only_exact_unambiguous_matches(case):
    row, ctx, _ = case
    evidence = row["evidence_json"]
    fact = evidence["facts"][0]
    evidence["facts"] += [
        dict(fact, fact_id="F002", start=4),
        dict(fact, fact_id="F003", document_id="B", quote="仅意见"),
    ]
    evidence["facts"].append(deepcopy(fact))
    ctx.sources.labs.reverse()
    ctx.sources.exams[0]["available_at"] = END
    evidence["structured"]["O01"]["dose"] = "2"
    keys = ["F001", "F002", "F003", "L02", "X01", "O01", "Q02", "B"]
    assert review.resolve_evidence(row, ctx, keys) == [
        dict(fact_id=key, available=False, quote="", time="", source="", before="", after="") for key in keys
    ]


def test_excluded_rule_timeline_stays_separate_and_evidence_must_match(case):
    row, ctx, _ = case
    row["content_json"]["rule_hints"] = []
    for records in (row["evidence_json"], ctx.nominations):
        item = next(r for r in records["rules"] if r["rule_id"] == "R03")
        records["rules_excluded"] = [dict(item, excluded_reason="合成排除理由")]
        records["rules"] = []
    (detail,) = review.rule_details(row)
    assert detail["excluded_reason"] == "合成排除理由"
    assert detail["timeline"] and "document_ids" not in detail
    assert all(set(entry) == {"drug", "last_seen", "status"} for entry in detail["timeline"])
    assert any(r["available"] for r in review.resolve_evidence(row, ctx, ["R03"]))
    ctx.nominations["rules_excluded"] = []
    assert not review.resolve_evidence(row, ctx, ["R03"])[0]["available"]


def test_rule_and_alert_without_model_quotes(case):
    row, ctx, _ = case
    row["evidence_json"]["facts"] = []
    alert = review.resolve_evidence(row, ctx, ["A01"])
    assert len(alert) == 2 and "142" in alert[0]["quote"] and "14.2" in alert[1]["quote"]
    rule = review.resolve_evidence(row, ctx, ["R03"])
    assert {e["quote"] for e in rule} == {"呕血", "依诺肝素钠 1 mg"}
    assert "隐藏" not in str([alert, rule])
    row["evidence_json"]["anomalies"][0]["document_ids"] = ["B"]
    assert not review.resolve_evidence(row, ctx, ["A01"])[0]["available"]


@pytest.mark.parametrize(
    "change",
    [
        {"patient_id": "X"},
        {"source_binding": "changed"},
        {"source_content_hash": "other"},
        {"anchor_record_id": "A"},
        {"mode": "live"},
        {"anchor_type": "manual"},
        {"cutoff_time": EARLY},
    ],
)
def test_scope_must_match_before_reading(case, change, monkeypatch):
    row, ctx, _ = case
    row.update(change)
    monkeypatch.setattr(review, "load_current_documents", lambda **kw: pytest.fail("不能读取"))
    assert not review.can_replay_comparison(row, ctx)
    assert not review.replay_comparison(row, ctx)
    assert not review.resolve_evidence(row, ctx, ["F001"])[0]["available"]


def test_comparison_uses_original_anchor_after_cutoff_moved_earlier(case):
    row, ctx, docs = case
    assert review.can_replay_comparison(row, ctx)
    result = review.replay_comparison(row, ctx)
    assert result["text"] == "仅意见。" and "14:00" in result["time"]
    assert "隐藏" not in str(result)
    docs[-1]["content"] = "申请目的：隐藏"
    docs[-1]["sections"] = [{"section_label": "会诊意见", "text": "独立意见"}]
    assert review.replay_comparison(row, ctx)["text"] == "独立意见"
    docs.append(deepcopy(docs[-1]))
    assert not review.replay_comparison(row, ctx)


@pytest.mark.parametrize(
    "changed",
    [
        {"record_time": "2026-08-06 15:00"},
        {"material_selected": False},
        {"projection_incomplete": True},
        {"document_type": "daily_course_record"},
        {"content": "无法分离的正文"},
        {"content": "会诊意见：明确建议。另有未定界的病程段落。"},
        {"content": "会诊意见：仅意见。\n出院结果：隐藏。"},
        {"content": "会诊意见：仅意见。已遵会诊意见执行。"},
        {"content": "会诊意见：仅意见。", "sections": [{"section_label": "会诊意见", "text": "意"}]},
        {"content": "会诊意见：甲。会诊意见：乙。"},
        {"content": "会诊目的：请给出会诊意见：隐藏"},
        {"content": "会诊意见：\n会诊执行：隐藏"},
        {"patient_id": "other"},
    ],
)
def test_mixed_missing_or_changed_comparison_is_unavailable(case, changed):
    row, ctx, docs = case
    docs[-1].update(changed)
    assert not review.replay_comparison(row, ctx)


def test_unused_or_removed_references_cannot_be_enumerated(case):
    row, ctx, _ = case
    row["content_json"].update(summary=[], data_alerts=[], rule_hints=[])
    keys = ["F001", "A01", "R03", "L01"]
    assert not any(item["available"] for item in review.resolve_evidence(row, ctx, keys))


def test_changed_source_during_reload(case, monkeypatch):
    row, ctx, _ = case
    bindings = iter(["source", "different"])
    monkeypatch.setattr(review, "source_binding", lambda key: next(bindings))
    assert not review.replay_comparison(row, ctx)


def test_qualitative_disagreement_resolves_both_rows(case):
    row, ctx, _ = case
    ctx.sources.exams[:] = [
        dict(ctx.sources.exams[0], record_id=str(i), conclusion=value)
        for i, value in enumerate(("阳性", "阴性"))
    ]
    ctx.sources.labs.clear()
    ctx.nominations = nominate(ctx.snapshot, ctx.sources)
    row["evidence_json"] = jsonable_encoder(
        dict(structured=structured_evidence(ctx.sources), **ctx.nominations)
    )
    results = review.resolve_evidence(row, ctx, ["A01"])
    assert [item["quote"] for item in results] == ["心脏超声 阳性", "心脏超声 阴性"]


def test_stable_anonymous_source_key_separates_same_title_and_time_documents(case):
    row, ctx, _ = case
    shared_dt = ctx.snapshot.documents[0]["dt"]
    tpl_content = "前文模板段。患者晨间查房无胸闷气促，继续原方案观察。后文模板段。"
    ctx.snapshot.documents.extend(
        [
            {
                "document_id": "DOC-TPL-1",
                "title": "上级医师查房记录",
                "dt": shared_dt,
                "content": tpl_content,
                "aliases": (),
            },
            {
                "document_id": "DOC-TPL-2",
                "title": "上级医师查房记录",
                "dt": shared_dt,
                "content": tpl_content,
                "aliases": (),
            },
        ]
    )
    start_a = tpl_content.index("患者晨间查房无胸闷气促")
    end_a = start_a + len("患者晨间查房无胸闷气促")
    start_b = tpl_content.index("继续原方案观察")
    end_b = start_b + len("继续原方案观察")
    date_str = shared_dt.date().isoformat()
    row["evidence_json"]["facts"].extend(
        [
            dict(
                fact_id="F101",
                document_id="DOC-TPL-1",
                start=start_a,
                end=end_a,
                quote="患者晨间查房无胸闷气促",
                date=date_str,
            ),
            dict(
                fact_id="F102",
                document_id="DOC-TPL-1",
                start=start_b,
                end=end_b,
                quote="继续原方案观察",
                date=date_str,
            ),
            dict(
                fact_id="F103",
                document_id="DOC-TPL-2",
                start=start_a,
                end=end_a,
                quote="患者晨间查房无胸闷气促",
                date=date_str,
            ),
        ]
    )
    row["content_json"]["summary"][0]["fact_ids"].extend(["F101", "F102", "F103"])

    items = review.resolve_evidence(row, ctx, ["F101", "F102", "F103", "L02", "Q01"])
    f101, f102, f103, lab, question = items
    # 同一文书内不同事实共享稳定匿名 source_key，且不泄露原始 document_id
    assert f101["source_key"].startswith("doc:")
    assert f101["source_key"] == f102["source_key"]
    assert "DOC-TPL" not in f101["source_key"]
    # 同名、同时间、同模板正文的不同文书必须拥有不同 source_key
    assert f103["source_key"].startswith("doc:")
    assert f103["source_key"] != f101["source_key"]
    assert f101["source"] == f103["source"] == "上级医师查房记录"
    assert f101["time"] == f103["time"]
    # 结构化行与讨论点各自带独立匿名来源键
    assert lab["source_key"].startswith("row:")
    assert question["source_key"].startswith("q:")
    assert len({f101["source_key"], f103["source_key"], lab["source_key"], question["source_key"]}) == 4


def test_p1_1_retrospective_and_relative_date_evidence_readable_while_blocking_tamper():
    """PR #214 R3 P1-1：回顾性/相对时间事实允许合法打开原始证据，同时阻断 record_date 或未来/无归属 date 篡改。"""
    from datetime import date, datetime
    from app.services.mdt_material.extraction import _resolve_fact_time_info
    from app.services.mdt_material.sources import SourceSet
    from app.services.mdt_material.validation import validate_draft

    adm = datetime(2026, 7, 15, 8, 0, 0)
    doc_dt = datetime(2026, 7, 17, 17, 0, 0)

    def _check_quote(quote: str, expected_date: str):
        time_info = _resolve_fact_time_info(date(2026, 7, 17), quote, 0, quote, "治疗用药", adm)
        assert time_info["date"] == expected_date
        snap = build_snapshot(
            [dict(document_id="D1", document_type="daily_course_record", record_time=doc_dt.strftime("%Y-%m-%d %H:%M:%S"), content=quote)],
            {"admission_time": "2026-07-15 08:00:00"},
            now=datetime(2026, 7, 31),
        )
        fact = dict(
            category="治疗用药",
            document_id="D1",
            fact_id="F001",
            quote=quote,
            text=quote,
            start=0,
            end=len(quote),
            **{k: v for k, v in time_info.items() if v or k == "date"},
        )
        sources = SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, labs=[], exams=[], orders=[], binding_key="syn")
        checked = validate_draft(
            {"treatment": [dict(block_id="b-tx-1", text=quote, inferred=False, fact_ids=["F001"])]},
            snapshot=snap,
            sources=sources,
            facts=[fact],
            nominations={"rules": [], "anomalies": []},
        )["treatment"]
        assert checked[0]["fact_ids"] == ["F001"]
        assert checked[0]["verification_issues"] == []
        assert "review_status" not in checked[0]
        token = selection_token("local", sources.binding_key, CASE)
        ctx = CaseContext(
            SimpleNamespace(source_token=token, source_content_hash="syn-hash"),
            snap,
            sources,
            dict(rules=[], anomalies=[]),
            None,
        )
        base = dict(**CASE, mode=snap.mode, cutoff_time=snap.cutoff_time.isoformat(), source_content_hash="syn-hash")
        content = {k: [] for k in limits("brief")}
        content.update(title={}, issues=[], treatment=checked, labs=[], exams=[], orders=[])
        row = dict(
            **base,
            source_id="local",
            source_binding=sources.binding_key,
            inputs_json=dict(**base, anchor=snap.anchor, source_token=token),
            content_json=content,
            evidence_json=dict(facts=[fact]),
        )
        return review.resolve_evidence(row, ctx, ["F001"])[0], row, ctx

    for q, ev in (
        ("入院前3天开始服药", "2026-07-12"),
        ("入院前数天开始服药", ""),
        ("入院当天开始服药", "2026-07-15"),
        ("今日继续观察", "2026-07-17"),
    ):
        item, _, _ = _check_quote(q, ev)
        assert item["available"] is True, (q, item)
        assert item["quote"] == q

    # 篡改守卫：record_date 不符、未来事件日、非法事件日、缺少 record_date 却修改事件日均必须拒绝
    _, row, ctx = _check_quote("入院前3天开始服药", "2026-07-12")
    base_fact = deepcopy(row["evidence_json"]["facts"][0])
    for tampered in (
        dict(base_fact, record_date="2026-07-16"),
        dict(base_fact, date="2026-07-20", record_date="2026-07-17"),
        dict(base_fact, date="not-a-date", record_date="2026-07-17"),
        dict(base_fact, date="2026-07-12", record_date=""),
    ):
        row["evidence_json"]["facts"] = [tampered]
        assert review.resolve_evidence(row, ctx, ["F001"])[0]["available"] is False, tampered
