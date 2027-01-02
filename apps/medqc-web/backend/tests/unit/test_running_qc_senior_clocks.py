"""仅合成快照。验证运行质控按规则用途隔离记录时间和查房时间。"""

from copy import deepcopy

import pytest

from app.core.settings import get_settings
from app.services import running_qc as qc
from app.services.luxian_0609.basic_timeliness_facts import resolve_ward_round_time
from tests.unit.test_running_qc_trial import Offline, REF, START, add, sample


SENIOR = "senior_course_record"
READ = {**REF.as_dict(), "source_key": SENIOR, "source_schema": None}
EVENT = "2026-04-11T09:00:00+08:00"
RECORD = "2026-04-12T11:00:00+08:00"
SEEN = "2026-04-13T23:54:00+08:00"
CUTOFF = "2026-04-14T00:00:00+08:00"
RULES = tuple(f"LX0609-02-01-0{i}" for i in range(1, 6))


def snapshot(record=RECORD, event=None, **extra):
    snap = sample()
    snap["as_of"] = CUTOFF
    row = snap["rows"][0]
    row["checked_at"] = CUTOFF
    add(
        snap,
        "admission_record",
        document_id="a",
        admission_datetime=START,
        record_content="主诉：反复咳嗽三日。现病史：三日前出现咳嗽。",
    )
    mat = add(
        snap,
        SENIOR,
        document_id="s",
        record_datetime=record,
        ward_round_type="上级医师查房",
        record_content="查房后患者病情平稳，继续观察。",
    )
    mat["data"].update(extra)
    mat.update(at=event, key=SENIOR + "/s", seen=SEEN)
    if not event:
        row["content_only_materials"] = [row["materials"].pop()]
        row["excluded"] = [{"key": mat["key"], "reason": "missing_event_time"}]
    return snap


def frequency(case):
    return case.read_for_timeliness(**READ, course_frequency=True)


def test_record_without_event_keeps_content_and_cannot_prove_round_or_absence():
    case = qc.load_trial_case(snapshot(), REF)
    assert not case.read_for_timeliness(**READ).rows
    assert case.read(**READ).rows[0]["ward_round_type"] == "上级医师查房"
    assert "record_datetime" not in case.read(**READ).rows[0]
    result = frequency(case)
    assert result.rows[0]["record_datetime"] == RECORD
    assert not result.rows[0].get("round_time")
    assert not result.material_scope["can_judge_clinical_absence"]
    assert not case.read_for_timeliness(**READ).rows


@pytest.mark.parametrize(
    "event,record", [(EVENT, RECORD), (EVENT, None), (EVENT, EVENT)]
)
def test_independent_clocks(event, record):
    case = qc.load_trial_case(snapshot(record, event), REF)
    (event_row,) = case.read_for_timeliness(**READ).rows
    assert "record_datetime" not in event_row
    assert resolve_ward_round_time(event_row).event_time.isoformat() == event[:19]
    rows = frequency(case).rows
    assert len(rows) == int(bool(record))
    if record:
        assert "round_time" not in rows[0]
        assert resolve_ward_round_time(rows[0]).event_time.isoformat() == record[:19]
    assert case.documents[SENIOR][0]["record_datetime"] == record


@pytest.mark.parametrize(
    "record,extra",
    [
        (None, {"submit_datetime": RECORD, "last_modified_datetime": RECORD}),
        (None, {"record_time": RECORD}),
        (RECORD, {"record_time": EVENT}),
        ("2026-04-12T11:00:00.000001+08:00", {}),
        ("2026-04-12", {}),
        ("2026-04-10T07:59:59+08:00", {}),
        ("2026-04-13T23:55:00+08:00", {}),
    ],
)
def test_no_fallback_and_keep_body(record, extra):
    case = qc.load_trial_case(snapshot(record, **extra), REF)
    assert not frequency(case).rows
    assert case.read(**READ).rows[0]["record_content"]
    assert not case.read_for_timeliness(**READ).rows


@pytest.mark.parametrize("fault", ["cross", "future", "deleted", "alias", "duplicate"])
def test_reject_bad_binding(fault):
    snap = snapshot()
    row = snap["rows"][0]
    doc = row["content_only_materials"][0]
    if fault == "cross":
        doc["data"]["patient_id"] = "another"
    elif fault == "future":
        doc["data"]["record_datetime"] = "2026-04-14T00:00:01+08:00"
    elif fault == "deleted":
        doc["data"]["document_status"] = "已撤销"
    elif fault == "alias":
        doc["data"]["round_time"] = EVENT
    else:
        row["materials"].append(dict(deepcopy(doc), at=EVENT))
    with pytest.raises(ValueError):
        qc.load_trial_case(snap, REF)


def test_subsecond_event_or_revision_never_enters_time_rules():
    for field in ("at", "modified_at"):
        snap = snapshot()
        snap["rows"][0]["content_only_materials"][0][field] = (
            "2026-04-11T09:00:00.000001+08:00"
        )
        case = qc.load_trial_case(snap, REF)
        assert case.read(**READ).rows[0]["record_content"]
        assert not case.read_for_timeliness(**READ).rows
        assert not frequency(case).rows


def test_record_revision_invalidates_frequency_cache_even_if_material_version_unchanged():
    early = qc.load_trial_case(snapshot(EVENT), REF)
    late = qc.load_trial_case(snapshot(RECORD), REF)
    for rule in RULES[2:]:
        assert (
            qc.build_rule_cache_key(early, rule).digest
            != qc.build_rule_cache_key(late, rule).digest
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [None, EVENT])
async def test_evaluator_separates_readers_in_same_run(monkeypatch, event):
    case = qc.load_trial_case(snapshot(event=event), REF)
    original = qc.prepare_luxian_0609_execution
    reads = {}

    async def trace(**kwargs):
        rows = kwargs["trial_row_reader"](**READ).rows
        for rule in kwargs["selected_customer_rule_ids"]:
            reads[rule] = [
                (r.get("round_time"), r.get("record_datetime")) for r in rows
            ]
        return await original(**kwargs)

    monkeypatch.setattr(qc, "prepare_luxian_0609_execution", trace)
    out = await qc.evaluate_running_case(
        case, rule_ids=RULES, llm_client=Offline(), settings=get_settings()
    )
    assert out["is_trial"]
    assert {r["rule_id"] for r in out["results"]} == set(RULES)
    for rule in RULES[:2]:
        assert reads[rule] == ([(EVENT, None)] if event else [])
    for rule in RULES[2:]:
        assert reads[rule] == [(None, RECORD)]
    states = {r["rule_id"]: r["business_status_code"] for r in out["results"]}
    assert states[RULES[0]] == ("S01" if event else "S04")
    assert all(states[rule] == "S04" for rule in RULES[1:])


def test_no_trusted_admission_blocks_frequency_evidence():
    snap = snapshot()
    snap["rows"][0]["time_eligible"] = False
    case = qc.load_trial_case(snap, REF)
    assert not frequency(case).rows
    assert case.read(**READ).rows[0]["record_content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order,rule,event,record,expected",
    [
        (None, RULES[2], None, RECORD, "S01"),
        (None, RULES[2], EVENT, None, "S04"),
        ("告病重", RULES[3], None, RECORD, "S01"),
        ("告病重", RULES[3], EVENT, RECORD, "S01"),
        ("告病重", RULES[3], EVENT, EVENT, "S02"),
        ("告病重", RULES[3], EVENT, None, "S04"),
        ("告病重", RULES[3], None, None, "S04"),
        ("告病危", RULES[4], EVENT, RECORD, "S02"),
        ("告病危", RULES[4], EVENT, None, "S04"),
    ],
)
async def test_course_frequency_uses_record_not_round(
    order, rule, event, record, expected
):
    snap = snapshot(record, event)
    snap["rows"][0]["coverage"]["clinical"].update(
        through=CUTOFF,
        last_seen=CUTOFF,
        completeness="complete",
        complete_sources=sorted(qc.DOCUMENTS | {"inpat_nondrug_order"}),
    )
    if order:
        add(
            snap,
            "inpat_nondrug_order",
            order_id="o",
            order_type="护理",
            order_name=order,
            order_status="执行中",
            prescribed_datetime=START,
            planned_start_datetime=START,
        )
    case = qc.load_trial_case(snap, REF)
    result = await qc.evaluate_running_case(
        case,
        rule_ids=RULES,
        llm_client=Offline(),
        settings=get_settings(),
    )
    states = {row["rule_id"]: row["business_status_code"] for row in result["results"]}
    assert states[rule] == expected
    assert states[RULES[1]] == "S04"
    if event is None:
        assert states[RULES[0]] == "S04"
