"""MDT 风险和异常提名及三轮一致性评估，仅使用合成片段。"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services.mdt_material.rules import nominate

END = datetime(2026, 4, 25, 12, tzinfo=timezone(timedelta(hours=8)))
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)


def doc(ago, text, kind="daily_course_record"):
    return dict(dt=END - ago, content=text, document_type=kind, document_id=f"D{ago.total_seconds():g}")


def order(drug, ago=None):
    row = dict(drug_name=drug, record_id="O-" + drug, available_at=END - 22 * DAY)
    if ago:
        row["stopped_at"] = END - ago
    return row


def run(docs=(), labs=(), orders=(), stopped=(), availability="available", warnings=(), exams=()):
    snap = SimpleNamespace(documents=list(docs), cutoff_time=END, warnings=warnings)
    data = SimpleNamespace(
        labs=list(labs),
        orders=list(orders),
        exams=list(exams),
        stopped_orders=list(stopped),
        availability={"drug_order": availability},
    )
    result = nominate(snap, data)
    json.dumps(result, allow_nan=False)
    return result


def stable_rules(**inputs):
    """同一合成例连续运行三轮，比较完整提名、顺序、时序、证据与排除理由。"""
    first, second, third = [run(**inputs) for _ in range(3)]
    assert first == second == third
    return first


def rule_cases(rid, drug, issue, reported_drug, reported_issue):
    """每条规则分别对照在用、仅见用药史，以及否定、历史和单侧证据。"""
    active = order(drug)
    row = doc(DAY, issue)
    mention = doc(2 * DAY, f"曾用{reported_drug}")
    current = doc(DAY, reported_issue)
    return [
        pytest.param(rid, dict(docs=[row], orders=[active]), "active", id=f"{rid}-P1-active"),
        pytest.param(
            rid, dict(docs=[mention, current], availability="missing"), "unknown", id=f"{rid}-P2-unknown"
        ),
        pytest.param(
            rid, dict(docs=[doc(DAY, "否认" + issue)], orders=[active]), None, id=f"{rid}-N1-denied"
        ),
        pytest.param(
            rid,
            dict(docs=[doc(DAY, "既往" + reported_issue)], orders=[order(reported_drug)]),
            None,
            id=f"{rid}-N2-history",
        ),
        pytest.param(rid, dict(docs=[mention]), None, id=f"{rid}-N3-drug-only"),
        pytest.param(
            rid, dict(docs=[doc(DAY, f"既往无{drug}用药史。{issue}")]), None, id=f"{rid}-N4-no-exposure"
        ),
    ]


@pytest.mark.parametrize(
    "rid,inputs,status",
    [
        *rule_cases("R01", "信迪利单抗", "新发肺炎", "纳武利尤单抗", "呼吸困难"),
        *rule_cases("R02", "帕博利珠单抗", "转氨酶升高", "替雷利珠单抗", "心肌炎"),
        *rule_cases("R03", "依诺肝素钠", "呕血", "利伐沙班", "黑便"),
        *rule_cases("R04", "阿司匹林", "拟行气管切开", "替格瑞洛", "已行深静脉置管"),
        *rule_cases("R05", "甲泼尼龙", "真菌", "地塞米松", "肺孢子感染"),
        *rule_cases("R06", "万古霉素", "急性肾损伤", "阿米卡星", "肾功能不全"),
        *rule_cases("R07", "地西泮", "肝性脑病", "咪达唑仑", "肝硬化失代偿"),
    ],
)
def test_rule_evaluation(rid, inputs, status):
    result = stable_rules(**inputs)
    assert not result["rules_excluded"]
    if status is None:
        assert not result["rules"]
        return
    (hit,) = result["rules"]
    assert hit["rule_id"] == rid
    expected_ids = {row["document_id"] for row in inputs["docs"]}
    expected_ids.update(row["record_id"] for row in inputs.get("orders", []))
    assert set(hit["document_ids"]) == expected_ids
    assert len(hit["matched_drugs"]) == 1
    (timeline,) = hit["timeline"]
    assert timeline["status"] == status


@pytest.mark.parametrize(
    "rid,drug,issue,window",
    [
        ("R04", "氯吡格雷", "手术", 14 * DAY),
        ("R06", "美罗培南", "肌酐升高", 3 * DAY),
    ],
)
def test_cutoff_boundaries_require_positive_stop_evidence(rid, drug, issue, window):
    notes = [doc(2 * DAY, issue)]
    boundary = stable_rules(docs=notes, stopped=[order(drug, window)])
    (hit,) = boundary["rules"]
    assert hit["rule_id"] == rid and hit["timeline"][0]["status"] == "stopped"
    assert not boundary["rules_excluded"]
    old = order(drug, window + SECOND)
    excluded = stable_rules(docs=notes, stopped=[old])
    (entry,) = excluded["rules_excluded"]
    assert not excluded["rules"] and entry["rule_id"] == rid and entry["excluded_reason"]
    assert run(notes, stopped=[old], warnings=["文书缺失"])["rules"]
    assert run(notes + [doc(DAY, drug)], stopped=[old])["rules"]
    assert run(notes + [doc(20 * DAY, drug)], availability="empty")["rules"]
    assert run(notes + [doc(20 * DAY, drug)], orders=[order(drug)], stopped=[old])["rules"]


@pytest.mark.parametrize(
    "issue,window,status",
    [
        ("拟行深静脉置管", 7 * DAY, "planned"),
        ("已行气管切开", 3 * DAY, "done_recent"),
    ],
)
def test_operation_windows_are_inclusive(issue, window, status):
    old = order("阿司匹林", 15 * DAY)
    assert run([doc(window, issue)], stopped=[old])["rules"][0]["procedure_status"] == status
    assert run([doc(window + SECOND, issue)], stopped=[old])["rules_excluded"]


def test_only_current_negative_free_mentions_and_no_order_leak():
    assert not run([doc(DAY, "既往出血。"), doc(SECOND, "华法林")])["rules"]
    assert not run([doc(DAY, "出血"), doc(timedelta(), "华法林")])["rules"]
    (hit,) = run(
        orders=[order("华法林")],
        exams=[dict(record_id="E", conclusion="出血", available_at=END - DAY, report_time=END - DAY)],
    )["rules"]
    assert hit["rule_id"] == "R03"


def lab(days, value, unit="μmol/L", name="肌酐", code="CREA"):
    return dict(
        report_time=END - days * DAY,
        available_at=END - days * DAY,
        record_id=f"L{days}",
        item_name=name,
        item_code=code,
        value=str(value),
        unit=unit,
    )


def test_numeric_outlier_structured_priority_and_intervention_context():
    docs = [doc(3 * DAY, "肌酐125"), doc(2 * DAY, "肌酐20。行透析。"), doc(DAY, "肌酐130")]
    rows = [lab(3, 120), lab(2, 28), lab(1, 120)]
    (alert,) = run(docs, rows[::-1])["anomalies"]
    assert alert["values"] == ["120", "28", "120"]
    assert alert["suspect_values"] == ["28"] and alert["suspect_ids"] == ["L2"]
    assert alert["context"][0]["text"] == "透析"
    assert run(docs)["anomalies"][0]["suspect_values"] == ["20"]
    assert not run(docs, [lab(3, 99), lab(2, 98), lab(1, 100)])["anomalies"]


def test_exact_time_threshold_and_no_oscillation():
    assert run(labs=[lab(29, 100), lab(15, 300), lab(1, 100)])["anomalies"]
    assert not run(labs=[lab(29.001, 100), lab(15, 300), lab(1, 100)])["anomalies"]
    assert not run(labs=[lab(i, v) for i, v in enumerate([100, 300, 100, 300], 1)])["anomalies"]
    assert not run(labs=[lab(3, 100), lab(2, 300), lab(1, 100, code="different")])["anomalies"]


@pytest.mark.parametrize(
    "value,unit",
    [("30", "mg/dL"), ("<30", "μmol/L"), ("30-40", "μmol/L"), ("30", "%"), ("30", "/HP"), ("30", "")],
)
def test_numeric_series_do_not_mix_units_or_intervals(value, unit):
    assert not run(labs=[lab(3, 120), lab(2, value, unit), lab(1, 120)])["anomalies"]


@pytest.mark.parametrize("item", ["PCT", "降钙素原", "白细胞", "血小板压积"])
def test_excludes_non_target_items(item):
    assert not run(labs=[lab(i, v, name=item, code="OTHER") for i, v in enumerate([100, 300, 100], 1)])[
        "anomalies"
    ]


def test_notes_deduplicate_repeated_dates_and_require_comparable_units():
    docs = [
        doc(5 * DAY, "04-20 肌酐110 μmol/L"),
        doc(4 * DAY, "04-21 肌酐10 μmol/L"),
        doc(3 * DAY, "复述04-21 肌酐10 μmol/L"),
        doc(2 * DAY, "04-23 肌酐110 μmol/L"),
    ]
    (alert,) = run(docs)["anomalies"]
    assert alert["values"] == ["110", "10", "110"]
    assert not run(docs[:3] + [doc(2 * DAY, "04-23 肌酐110 mg/dL")])["anomalies"]


def test_qualitative_conflict_requires_same_report_and_distinct_sources():
    a = doc(5 * DAY, "2026-04-20 抗酸染色：未查见")
    b = doc(3 * DAY, "转述2026年4月20日 抗酸染色：查见")
    (hit,) = run([b, a])["anomalies"]
    assert hit["kind"] == "记录矛盾" and len(hit["suspect_ids"]) == 2
    assert not run([a, doc(DAY, "2025-04-20 抗酸染色：查见")])["anomalies"]
    assert not run([doc(DAY, a["content"] + "；" + b["content"])])["anomalies"]


def test_numeric_cross_source_requires_date_and_single_same_unit_report():
    report = lab(2, 142)
    transfer = doc(DAY, "04-23 肌酐14.2 μmol/L")
    (alert,) = run([transfer], [report])["anomalies"]
    assert alert["suspect_ids"] == [transfer["document_id"]]
    assert alert["suspect_values"] == ["14.2"]
    assert not run([transfer], [report, lab(1.75, 143)])["anomalies"]
    assert not run([transfer], [lab(2, 14.2)])["anomalies"]
    assert not run([transfer], [lab(2, 14, "mg/dL")])["anomalies"]
    assert not run([doc(DAY, "肌酐14.2 μmol/L")], [report])["anomalies"]


def test_replay_projection_excludes_anchor_and_future_note_from_nomination():
    from app.services.mdt_material.snapshot import build_snapshot
    from app.services.mdt_material.sources import SourceSet

    records = [
        dict(
            document_type="daily_course_record",
            record_time=END - 2 * DAY,
            document_id="d1",
            content="PD-L1检测阳性，肺炎。",
        ),
        dict(document_type="consultation_record", record_time=END - DAY, document_id="c1", content="呕血。"),
        dict(
            document_type="daily_course_record",
            record_time=END - DAY + SECOND,
            document_id="d2",
            content="出血。",
        ),
    ]
    snap = build_snapshot(records, {"admission_datetime": END - 5 * DAY, "discharge_datetime": END}, now=END)
    sources = SourceSet(
        dict(drug_order="available", lab="empty", exam="empty"), [], [], [order("华法林")], "synthetic"
    )
    assert not nominate(snap, sources)["rules"]


def test_remote_weak_change_token_is_not_a_state_explanation():
    baseline = [doc(3 * DAY, "神清"), doc(2 * DAY, "神清")]
    note = doc(DAY, "深昏迷。" + "合成病程。" * 15 + "局部水肿好转。")
    assert run(baseline + [note])["anomalies"]
    assert not run(baseline + [doc(DAY, "否认深昏迷")])["anomalies"]
    assert not run(baseline + [doc(DAY, "神清，昏迷评分15分")])["anomalies"]


@pytest.mark.parametrize(
    "first,second,item",
    [
        ("神志清楚", "深昏迷", "意识状态"),
        ("双侧瞳孔等大", "双侧瞳孔不等大", "瞳孔"),
        ("对光反射灵敏", "对光反射消失", "对光反射"),
        ("自主呼吸", "气管插管机械通气", "呼吸支持"),
    ],
)
def test_state_jumps_require_stable_baseline_and_no_explained_change(first, second, item):
    baseline = [doc(6 * DAY, first), doc(5 * DAY, first)]
    current = doc(4 * DAY, second)
    (hit,) = run(baseline + [current])["anomalies"]
    assert hit["item"] == item and hit["kind"] == "记录矛盾"
    assert run(baseline + [doc(DAY, second)])["anomalies"][0]["kind"] == "状态跳变待核对"
    assert not run(baseline + [doc(2 * DAY, second), doc(DAY, second)])["anomalies"]
    assert not run(baseline + [doc(4.5 * DAY, "突发，抢救中"), current])["anomalies"]
    assert not run(baseline + [doc(DAY, "入院时" + second)])["anomalies"]
    assert not run(baseline + [doc(DAY, "麻醉后" + second)])["anomalies"]
    assert not run(baseline + [doc(DAY, second, "admission_record")])["anomalies"]
    assert run(labs=[lab(1, 100), lab(0.95, 20), lab(0.9, 100)])["anomalies"]
