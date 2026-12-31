"""首程完成时间联验。合成材料，禁止访问模型和业务数据库。"""

import pytest

from app.core.settings import get_settings
from app.services.running_qc import (
    DOCUMENTS,
    build_running_case_snapshot,
    evaluate_running_case,
    load_trial_case,
)
from tests.unit.test_running_qc_trial import Offline, REF, START, add, sample


RULE = "LX0609-01-02-01"
SOURCE = "first_course_record"
EARLY = "2026-04-10T10:00:00+08:00"
DUE = "2026-04-10T16:00:00+08:00"
LATE = "2026-04-10T16:00:01+08:00"
FREEZE = "2026-04-11T00:00:00+08:00"


def frozen_case(record, submit, **more):
    snap = sample()
    snap["as_of"] = FREEZE
    row = snap["rows"][0]
    row["checked_at"] = FREEZE
    add(
        snap,
        "admission_record",
        document_id="a",
        admission_datetime=START,
        record_content="主诉：反复咳嗽三日。现病史：三日前出现咳嗽。",
    )
    mat = add(
        snap,
        SOURCE,
        document_id="f",
        record_time=record,
        record_datetime=record,
        submit_time=submit,
        submit_datetime=submit,
        record_content="病例特点：发热伴咳嗽三天，初步诊断肺炎，拟完善检查。",
    )
    mat["data"].update(more)
    mat.update(at=record, key=SOURCE + "/f", seen=FREEZE)
    if record is None:
        row["content_only_materials"] = [row["materials"].pop()]
        row["excluded"] = [{"key": mat["key"], "reason": "missing_event_time"}]
    return load_trial_case(snap, REF)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record,submit,extra,expected",
    [
        (EARLY, None, {}, "S01"),
        (DUE, None, {}, "S01"),
        (LATE, None, {}, "S04"),
        (EARLY, LATE, {}, "S04"),
        (EARLY, DUE, {}, "S01"),
        (EARLY, EARLY, {"submit_datetime": LATE}, "S04"),
        (EARLY, EARLY, {"revision_count": 1}, "S04"),
        (None, DUE, {}, "S01"),
        (None, LATE, {}, "S04"),
        (None, DUE, {"revision_count": 1}, "S04"),
        (None, None, {"last_modified_time": EARLY}, "S04"),
    ],
)
async def test_first_course_completion_partial_coverage(
    record, submit, extra, expected
):
    case = frozen_case(record, submit, **extra)
    if not record:
        doc = case.documents[SOURCE][0]
        assert doc["_event_time_missing"] is True
        assert not doc.get("record_datetime") and not doc.get("record_time")
        assert not case.is_source_complete(SOURCE)
    outcome = await evaluate_running_case(
        case, rule_ids=[RULE], llm_client=Offline(), settings=get_settings()
    )
    assert outcome["is_trial"]
    assert outcome["results"][0]["business_status_code"] == expected


def test_first_course_future_submission_rejected():
    with pytest.raises(ValueError, match="invalid frozen material"):
        frozen_case(None, "2026-04-11T00:00:01+08:00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sources,code,reason",
    [
        ((SOURCE,), "S04", "source_unavailable"),
        (DOCUMENTS, "S02", "threshold_exceeded"),
    ],
)
async def test_late_submission_requires_available_sources(sources, code, reason):
    case = build_running_case_snapshot(
        ref=REF,
        cutoff=FREEZE,
        admission=START,
        documents={
            SOURCE: [
                {
                    "document_id": "first",
                    "record_datetime": EARLY,
                    "submit_datetime": LATE,
                    "record_content": "患者反复发热、咳嗽三天，拟进一步检查。",
                }
            ]
        },
        complete_sources=sources,
    )
    outcome = await evaluate_running_case(
        case, rule_ids=[RULE], llm_client=Offline(), settings=get_settings()
    )
    assert outcome["results"][0]["business_status_code"] == code
    assert outcome["results"][0]["reason_code"] == reason


def test_submission_does_not_become_a_clinical_event_or_proof_of_coverage():
    case = frozen_case(None, EARLY)
    params = dict(source_key=SOURCE, **REF.as_dict(), source_schema=None)
    assert not case.read_for_timeliness(**params).rows
    rows = case.read_for_timeliness(**params, allow_first_submission=True).rows
    assert len(rows) == 1
    assert rows[0]["submit_datetime"] == EARLY
    assert rows[0]["_event_time_missing"]
    assert not case.is_source_complete(SOURCE)
