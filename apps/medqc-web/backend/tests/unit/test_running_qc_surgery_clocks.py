"""运行质控手术时间反例。合成冻结材料经实际取材、裁决和展示校验。"""

from copy import deepcopy
from datetime import datetime

import pytest

from app.core.settings import get_settings
from app.services import running_qc as qc
from app.services.luxian_0609.extended_document.postoperative_family import (
    _postoperative_surgery_events,
)
from app.services.luxian_0609.postoperative_result_mapping import (
    postoperative_customer_fact_status_is_valid,
    safe_postoperative_customer_display_facts,
)
from app.services.luxian_0609.source_evidence_reader import parse_strict_performed_time
from app.services.running_qc_cache import InMemoryRunningQcCache
from tests.unit.test_running_qc_trial import Offline, REF, START, add, sample

DAILY, SENIOR, FIRST = RULES = (
    "LX0609-04-05-01",
    "LX0609-04-05-02",
    "LX0609-04-05-03",
)
BEGIN = "2026-04-10T13:00:00+08:00"
END = "2026-04-10T14:00:00+08:00"
RECENT = "2026-04-13T23:00:00+08:00"
CUTOFF = "2026-04-14T00:00:00+08:00"
SURGERY = "surgery_record"


def snapshot(end=END, *, complete=True, more=False, **aliases):
    snap = sample(complete=complete)
    row = snap["rows"][0]
    snap["as_of"] = row["checked_at"] = CUTOFF
    coverage = row["coverage"]["clinical"]
    coverage["last_seen"] = CUTOFF
    if complete:
        coverage.update(
            through=CUTOFF,
            complete_sources=sorted(
                qc.DOCUMENTS
                | {
                    SURGERY,
                    "anesthesia_record",
                    "postsurg_firstcourse_record",
                    "consent_form",
                    "surgery_inform_consent",
                    "surgery_safecheck_record",
                }
            ),
        )
    add(
        snap,
        "admission_record",
        document_id="a",
        admission_datetime=START,
        record_content="主诉：反复咳嗽。",
    )
    events = [(BEGIN, end)]
    if more:
        events.append(("2026-04-13T21:00:00+08:00", RECENT))
    for i, (begin, stop) in enumerate(events):
        mat = add(
            snap,
            SURGERY,
            document_id=f"s{i}",
            surgery_begin_time=begin,
            surgery_end_time=stop,
            record_datetime="2026-04-13T23:01:00+08:00",
            surgery_process="术中顺利。",
            record_content="全麻下行腹腔镜阑尾切除术，术中顺利。",
            **aliases,
        )
        mat.update(at=begin, key=f"{SURGERY}/s{i}", seen="2026-04-13T23:59:00+08:00")
    return snap


async def evaluate(snap, rules=RULES, cache=None):
    result = await qc.evaluate_running_case(
        qc.load_trial_case(snap, REF),
        rule_ids=rules,
        settings=get_settings(),
        llm_client=Offline(),
        cache=cache,
    )
    assert result["is_trial"] and not result["formal"]
    rows = {r["rule_id"]: r for r in result["results"]}
    assert set(rows) == set(rules)
    return rows


@pytest.mark.parametrize(
    "end", [END, END.replace("T", " "), END.replace("00+08", "00.123456+08")]
)
def test_running_reader_keeps_precision_and_snapshot(end):
    snap = snapshot(end)
    case = qc.load_trial_case(snap, REF)
    original = deepcopy(case.documents[SURGERY])
    for _ in range(2):
        (row,) = case.read_for_timeliness(
            source_key=SURGERY, source_schema=None, **REF.as_dict()
        ).rows
        assert parse_strict_performed_time(row["surgery_begin_time"]) == datetime(
            2026, 4, 10, 13
        )
        assert parse_strict_performed_time(
            row["surgery_end_time"]
        ) == datetime.fromisoformat(end).replace(tzinfo=None)
    assert case.documents[SURGERY] == original
    assert original[0]["surgery_end_time"] == end


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "end,aliases",
    [
        (None, {}),
        ("2026-04-10T12:00:00+08:00", {}),
        ("2026-04-10T14:00:00", {}),
        ("2026-04-10T14:00:00+09:00", {}),
        ("2026-04-10T14:00:00.1234567+08:00", {}),
        (END, {"surgery_end_datetime": RECENT}),
    ],
)
async def test_invalid_clocks_cannot_use_begin_record_or_submit(end, aliases):
    rows = await evaluate(snapshot(end, submit_datetime=RECENT, **aliases))
    for row in rows.values():
        assert row["business_status_code"] == "S04"
        assert row["reason_code"] == "authoritative_time_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("rules", [(FIRST,), (DAILY,), (SENIOR,), RULES])
async def test_open_surgery_cannot_borrow_another_end(rules):
    result = await evaluate(snapshot(None, more=True), rules)
    assert all(row["business_status_code"] == "S04" for row in result.values())


@pytest.mark.asyncio
async def test_missing_end_does_not_trigger_from_linked_note():
    snap = snapshot(None)
    add(
        snap,
        "postsurg_firstcourse_record",
        document_id="f",
        record_datetime="2026-04-10T14:15:00+08:00",
        record_content="术后首次病程：手术顺利。",
    )
    rows = await evaluate(snap, (FIRST,))
    assert rows[FIRST]["business_status_code"] == "S04"
    snap["rows"][0]["materials"][1]["data"]["surgery_end_time"] = END
    assert (await evaluate(snap, (FIRST,)))[FIRST]["business_status_code"] == "S01"


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False])
async def test_young_window_keeps_s06_through_display_validation(complete):
    rows = await evaluate(snapshot(RECENT, complete=complete))
    row = rows[DAILY]
    assert row["business_status_code"] == "S06"
    assert row["reason_code"] == "evaluation_window_not_mature"
    facts = row["customer_display_facts"]
    assert facts["surgery_times"] == ["2026-04-13 23:00:00"]
    assert facts["evaluation_time"] == "2026-04-14 00:00:00"
    assert facts["record_scene"] == "running"
    assert all(r["business_status_code"] in ("S04", "S06") for r in rows.values())
    assert safe_postoperative_customer_display_facts(rule_id=DAILY, raw=facts) == facts
    assert not postoperative_customer_fact_status_is_valid(
        rule_id=DAILY,
        status="data_gap",
        safe_facts=facts,
        reason_code="source_unavailable",
    )
    terminal = dict(facts)
    terminal.pop("record_scene")
    assert not postoperative_customer_fact_status_is_valid(
        rule_id=DAILY,
        status="data_gap",
        safe_facts=terminal,
        reason_code=row["reason_code"],
    )


@pytest.mark.asyncio
async def test_mature_with_coverage_still_fails_and_cache_never_masks_correction():
    cache = InMemoryRunningQcCache()
    mature = await evaluate(snapshot(), cache=cache)
    assert all(row["business_status_code"] == "S02" for row in mature.values())
    open_rows = await evaluate(snapshot(None), cache=cache)
    assert all(row["business_status_code"] == "S04" for row in open_rows.values())
    incomplete = await evaluate(snapshot(complete=False), cache=cache)
    assert all(row["business_status_code"] == "S04" for row in incomplete.values())
    assert not any(
        row["reason_code"] == "authoritative_time_missing"
        for row in incomplete.values()
    )


def test_future_frozen_end_rejected():
    with pytest.raises(ValueError, match="invalid frozen material"):
        qc.load_trial_case(snapshot("2026-04-14T00:00:01+08:00"), REF)


def test_terminal_parser_and_estimation_policy_unchanged():
    assert parse_strict_performed_time(BEGIN) is None
    raw = snapshot(None)["rows"][0]["materials"][1]["data"]
    raw["surgery_begin_time"] = BEGIN.replace("T", " ")
    (event,) = _postoperative_surgery_events(surgery_record_rows=[raw])
    assert event.surgery_time_estimated
    assert (
        event.surgery_end_time == event.surgery_begin_time == datetime(2026, 4, 10, 13)
    )
