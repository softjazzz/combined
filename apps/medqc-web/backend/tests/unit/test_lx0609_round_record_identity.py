"""合成查房材料。有效内容与文书身份在首次查房及病重、病危频次中保持一致。"""

import pytest

from app.services.material_review import material_review
from test_luxian_0609_native_basic_timeliness import _typed_basic_session, _reduce_typed_basic
from test_luxian_0609_stable_critical_timeliness import final, note, order


@pytest.fixture(autouse=True)
def new_review():
    with material_review():
        yield


@pytest.mark.parametrize("rule,role", [
    ("LX0609-02-01-01", "主治医师"),
    ("LX0609-02-01-02", "副主任医师"),
])
@pytest.mark.parametrize("kind,reason", [
    ("", "required_field_missing"),
    ("查房记录：{role}查房，病历内容待填写。", "required_field_missing"),
    ("请输入病历内容", "required_field_missing"),
    ("暂无相关病历资料", "required_field_missing"),
    ("同号冲突", "linkage_unresolved"),
])
def test_first_round_requires_an_identifiable_entry(rule, role, kind, reason):
    def evaluate(records):
        session = _typed_basic_session({
            "inpat_registration": [{"admission_datetime": "2026-07-11 08:00:00"}],
            "senior_course_record": records,
        }, selected_rule_ids=(rule,))
        _, reduced = _reduce_typed_basic(session, (rule,))
        return reduced[0]

    row = {
        "document_title": role + "查房记录", "document_id": "R1",
        "submit_datetime": "2026-07-11 09:00:00", "physician_sign_datetime": "2026-07-11 09:00:00",
        "record_content": role + "查房，咳嗽改善，继续治疗。",
    }
    if kind == "同号冲突":
        records = [row, dict(row, submit_datetime="2026-07-15 09:00:00")]
    else:
        records = [dict(row, record_content=kind.format(role=role))]
    result = evaluate(records)
    assert (result.final_state.value, result.reason_code) == ("data_gap", reason)
    assert evaluate([*records, dict(row, document_id="R2")]).final_state.value == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize("rule,severity", [
    ("LX0609-02-01-04", "serious"),
    ("LX0609-02-01-05", "critical"),
])
@pytest.mark.parametrize("kind,reason", [
    ("请输入病历内容", "required_field_missing"),
    ("暂无相关病历资料", "required_field_missing"),
    ("日常病程记录：请输入病历内容", "required_field_missing"),
    ("同号冲突", "linkage_unresolved"),
])
async def test_daily_frequency_excludes_conflicting_versions_and_empty_shells(rule, severity, kind, reason):
    notes = [note(f"2026-01-0{day} 09:00:00", f"D{day}") for day in range(2, 7)]
    orders = [dict(order("2026-01-02 08:00:00"), severity=severity)]
    bad = [dict(row, document_id="D3") if kind == "同号冲突"
           else dict(row, record_content=kind) for row in notes[1:3]]
    result = await final(rule, [notes[0], *bad, *notes[3:]], orders, discharge="2026-01-06 12:00:00")
    assert (result["status"], result["reason_code"]) == ("data_gap", reason)
    assert (await final(rule, notes, orders, discharge="2026-01-06 12:00:00"))["status"] == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["2026-01-02 18:00:00", "2026-01-04 20:00:00"])
async def test_short_serious_interval_boundaries_are_not_records(end):
    orders = [dict(order("2026-01-02 08:00:00"), severity="serious")]
    result = await final("LX0609-02-01-04", [], orders, discharge=end)
    assert result["status"] == "data_gap"


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["2026-01-02 10:00:01", "2026-01-03 08:00:00"])
async def test_serious_order_only_after_discharge_does_not_start_a_round_interval(start):
    future = dict(order(start), severity="serious")
    rule = "LX0609-02-01-04"
    end = "2026-01-02 10:00:00"
    item = await final(rule, [], [future], discharge=end)
    assert (item["status"], item["reason_code"]) == ("not_applicable", "evaluation_window_not_mature")
    # 更早的有效医嘱必须独立核对，不能被后续计划掩盖。
    earlier = dict(order("2026-01-02 08:00:00"), severity="serious")
    assert (await final(rule, [], [future, earlier], discharge=end))["status"] == "data_gap"
    timely = note("2026-01-02 09:00:00")
    assert (await final(rule, [timely], [earlier, future], discharge=end))["status"] == "compliant"
    after = note("2026-01-02 10:00:01")
    assert (await final(rule, [after], [earlier], discharge=end))["status"] == "data_gap"
