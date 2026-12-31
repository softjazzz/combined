"""在院首程仅提供两类原始时间，不代替业务端作时限裁决。"""

from datetime import datetime
import pytest
import ward_service as w

NOW = datetime(2031, 2, 2, tzinfo=w.v.ZONE)
AT = "2031-02-01T12:00:00+08:00"
SUB = "2031-02-01T13:00:00+08:00"
NATIVE = ("SYN", "P", "V")


def convert(old=None, **changes):
    source = dict(
        record_content=None,
        case_characteristic="  特点  ",
        diagnose_based_on="依据",
        differential_diagnosis="鉴别",
        treatment_plan="计划",
        record_time=AT,
        last_modified_time=SUB,
        is_deleted="0",
    )
    source.update(changes)
    return w.convert(w.FIRST, NATIVE + ("FC",), NATIVE, source, old, NOW)


@pytest.mark.parametrize(
    "record,submit", [(None, None), (None, SUB), (AT, None), (AT, SUB)]
)
def test_first_clocks(record, submit):
    e, reason = convert(record_time=record, submit_time=submit)
    assert not reason and e["at"] == record
    p = e["projection"]
    assert p["record_datetime"] == record and p["submit_datetime"] == submit
    assert (
        p["record_content"]
        == "病例特点：  特点  \n诊断依据：依据\n鉴别诊断：鉴别\n诊疗计划：计划"
    )
    assert e["document_details"]["content_origin"] == "structured"


def test_original_and_empty():
    e, _ = convert(record_content="  原文\n")
    assert e["projection"]["record_content"] == "  原文\n"
    assert e["document_details"]["content_origin"] == "original"
    assert (
        convert(**dict.fromkeys(w.CHAPTERS, " "), v2_schema="不可用")[1]
        == "blank_document"
    )
    assert convert(is_deleted="1")[1] == "deletion_review"
    assert convert(treatment_plan=" ")[0]["projection"]["record_content"].endswith(
        "鉴别诊断：鉴别"
    )


def test_first_revision():
    old, _ = convert()
    old["projection"].update(old.pop("document_details"))
    assert convert(old, treatment_plan="改")[1] == "clock_not_advanced"
    assert convert(old, treatment_plan=None)[1] == "section_loss"
    e, reason = convert(
        old, treatment_plan="改", last_modified_time="2031-02-01T15:00:00+08:00"
    )
    assert (
        not reason
        and e["version"] == 2
        and e["projection"]["record_content"].endswith("诊疗计划：改")
    )
    assert (
        convert(old, last_modified_time="2031-02-02T00:00:01+08:00")[1]
        == "future_metadata"
    )
