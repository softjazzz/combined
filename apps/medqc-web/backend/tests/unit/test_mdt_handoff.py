"""历史快照与单稿交接的纯合成边界。"""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services.mdt_material.context import source_outdated
from app.services.mdt_material.handoff import grants
from app.services.mdt_material.snapshot import build_snapshot

SCOPE = SimpleNamespace(institute_id="H-A", department="内科")
GRANT = {
    "institute_id": "H-A",
    "department": "内科",
    "actor_id": "doctor-a",
    "material_id": "3ab06dce-34fb-4404-b1bc-2d5029bfe95f",
    "permission": "review",
}


def test_grant_needs_both_explicit_assignment_and_qualification(monkeypatch, tmp_path):
    path = tmp_path / "handoff.json"
    monkeypatch.setenv("MEDQC_MDT_MATERIAL_GRANTS", "@" + str(path))
    monkeypatch.delenv("MEDQC_MDT_ATTENDING_IDS", raising=False)
    path.write_text(json.dumps([GRANT]), encoding="utf-8")
    assert grants(SCOPE, "doctor-a") == {}
    monkeypatch.setenv("MEDQC_MDT_ATTENDING_IDS", '{"H-A":["doctor-a"]}')
    assert grants(SCOPE, "doctor-a") == {GRANT["material_id"]: "review"}
    assert grants(SCOPE, "doctor-b") == {}
    assert grants(SimpleNamespace(institute_id="H-B", department="内科"), "doctor-a") == {}
    assert grants(SimpleNamespace(institute_id="H-A", department="外科"), "doctor-a") == {}
    path.write_text("broken", encoding="utf-8")
    assert grants(SCOPE, "doctor-a") == {}


@pytest.mark.parametrize(
    "value",
    [
        "[]",
        "@relative.json",
        json.dumps([GRANT, GRANT]),
        json.dumps([GRANT, dict(GRANT, permission="view")]),
        json.dumps([GRANT, dict(GRANT, actor_id="*")]),
        json.dumps([GRANT, dict(GRANT, material_id="*")]),
        json.dumps([GRANT, dict(GRANT, extra="ignored")]),
        json.dumps([GRANT]).replace('"review"', '"view", "permission": "review"'),
    ],
)
def test_title_does_not_rescue_missing_or_invalid_grants(monkeypatch, value):
    monkeypatch.setenv("MEDQC_MDT_MATERIAL_GRANTS", value)
    monkeypatch.setenv("MEDQC_MDT_ATTENDING_IDS", '{"H-A":["doctor-a"]}')
    assert grants(SCOPE, "doctor-a") == {}


def test_live_history_needs_original_cutoff_and_stays_read_only_after_discharge():
    registration = dict(admission_time="2026-04-01 08:00", discharge_time="2026-04-06 12:00")
    params = dict(now=datetime(2026, 5, 1), mode="live")
    cutoff = datetime(2026, 4, 3, 12)
    docs = [
        dict(
            document_id=str(day),
            document_type="daily_course_record",
            record_time=datetime(2026, 4, day, 12),
            content=f"合成记录{day}",
        )
        for day in (2, 3, 4)
    ]
    with pytest.raises(ValueError):
        build_snapshot(docs, registration, **params, cutoff_time=cutoff)
    for invalid in (None, datetime(2026, 3, 31), datetime(2026, 4, 7)):
        with pytest.raises(ValueError):
            build_snapshot(docs, registration, **params, historical=True, cutoff_time=invalid)
    snap = build_snapshot(docs, registration, **params, historical=True, cutoff_time=cutoff)
    assert snap.mode == "live" and snap.anchor is None
    assert [doc["document_id"] for doc in snap.documents] == ["2"]
    ctx = SimpleNamespace(snapshot=snap, prepared=SimpleNamespace(source_content_hash="unchanged"))
    assert source_outdated(ctx, "unchanged")
