"""PR #235 患者身份一致性专项后端永久回归。"""
from __future__ import annotations

import pytest

import test_discharge_workstation_v1_api as t
from app.services.discharge_record_gen.sources import Material


def _make_identity_case(
    *,
    identity: dict[str, str],
    reg: dict,
    frontpage: dict | None = None,
) -> Material:
    base = t._make_case()
    return Material(
        identity=dict(identity),
        registration=dict(reg),
        frontpage=dict(frontpage or {}),
        diagnoses=list(base.diagnoses),
        documents=list(base.documents),
        prescriptions=dict(base.prescriptions),
        admission_anchor=base.admission_anchor,
        binding=f"bind:{identity['institute_id']}:{identity['patient_id']}:{identity['visit_id']}",
        admission_sources=list(base.admission_sources),
    )


def test_prepare_load_generate_return_authoritative_patient_identity(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDQC_DISCHARGE_DRAFT_STORE_PATH", str(tmp_path / "id_auth.sqlite3"))
    monkeypatch.setenv("MEDQC_DISCHARGE_PROVIDER", "offline")
    case = _make_identity_case(
        identity=t.KEY,
        reg=dict(
            name="王权威",
            sex="1",
            birthday="1974-02-15",
            admission_datetime="2026-03-01 09:00",
            discharge_datetime="2026-03-06 11:00",
            admission_dept_name="呼吸内科",
            discharge_dept_name="呼吸与危重症医学科",
            inpat_no="ZY20260001",
            mr_no="MR20260001",
        ),
    )
    client = t._build_app(
        monkeypatch,
        lambda ref: case,
        {"id": "doc-auth-1", "roles": ["doctor"], "institute_id": t.KEY["institute_id"]},
    )

    for endpoint in (
        "/api/v1/discharge-records/prepare",
        "/api/v1/discharge-records/draft-session/load",
        "/api/v1/discharge-records/generate",
    ):
        res = client.post(endpoint, json=t.KEY)
        assert res.status_code == 200, (endpoint, res.text)
        data = res.json()["data"]
        pi = data["patient_identity"]
        assert pi["institute_id"] == t.KEY["institute_id"]
        assert pi["patient_id"] == t.KEY["patient_id"]
        assert pi["visit_id"] == t.KEY["visit_id"]
        assert pi["name"] == "王权威"
        assert pi["sex"] == "男"
        assert pi["age"] == "52岁"
        assert pi["department"] == "呼吸与危重症医学科"
        assert pi["admission"].startswith("2026-03-01")
        assert pi["discharge"].startswith("2026-03-06")
        assert pi["stay_days"] == 5
        assert pi["mode"] == "replay"
        assert pi["hospitalization_status"] == "discharged"
        assert pi["inpat_no"] == "ZY20260001"
        assert pi["mr_no"] == "MR20260001"
        assert pi["source"] == "authorized_material"
        if endpoint.endswith("/draft-session/load"):
            assert data["prepared"]["patient_identity"] == pi


def test_patient_identity_partial_missing_fields_never_fabricate(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDQC_DISCHARGE_DRAFT_STORE_PATH", str(tmp_path / "id_partial.sqlite3"))
    monkeypatch.setenv("MEDQC_DISCHARGE_PROVIDER", "offline")
    case = _make_identity_case(
        identity=t.KEY,
        reg=dict(
            admission_datetime="2026-04-10 08:30",
        ),
    )
    client = t._build_app(
        monkeypatch,
        lambda ref: case,
        {"id": "doc-auth-2", "roles": ["doctor"], "institute_id": t.KEY["institute_id"]},
    )

    res = client.post("/api/v1/discharge-records/prepare", json=t.KEY)
    assert res.status_code == 200
    pi = res.json()["data"]["patient_identity"]
    assert pi["visit_id"] == t.KEY["visit_id"]
    assert pi["name"] == ""
    assert pi["sex"] == ""
    assert pi["age"] == ""
    assert pi["department"] == ""
    assert pi["discharge"] == ""
    assert pi["stay_days"] is None
    assert pi["mode"] == "inpatient"
    assert pi["hospitalization_status"] == "inpatient"


def test_same_patient_two_visits_and_cross_institute_isolation(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDQC_DISCHARGE_DRAFT_STORE_PATH", str(tmp_path / "id_visits.sqlite3"))
    monkeypatch.setenv("MEDQC_DISCHARGE_PROVIDER", "offline")
    visit1_key = {"institute_id": "INST-1", "patient_id": "PAT-A", "visit_id": "VIS-A1"}
    visit2_key = {"institute_id": "INST-1", "patient_id": "PAT-A", "visit_id": "VIS-A2"}
    other_inst_key = {"institute_id": "INST-2", "patient_id": "PAT-X", "visit_id": "VIS-X1"}

    cases = {
        ("INST-1", "PAT-A", "VIS-A1"): _make_identity_case(
            identity=visit1_key,
            reg=dict(
                name="患者甲",
                sex="2",
                age="45",
                admission_datetime="2026-01-10 08:00",
                discharge_datetime="2026-01-14 10:00",
                discharge_dept_name="消化内科",
            ),
        ),
        ("INST-1", "PAT-A", "VIS-A2"): _make_identity_case(
            identity=visit2_key,
            reg=dict(
                name="患者甲",
                sex="2",
                age="45",
                admission_datetime="2026-05-01 09:00",
                discharge_datetime="2026-05-09 11:00",
                discharge_dept_name="心血管内科",
            ),
        ),
        ("INST-2", "PAT-X", "VIS-X1"): _make_identity_case(
            identity=other_inst_key,
            reg=dict(
                name="跨院区患者",
                sex="1",
                age="60",
                admission_datetime="2026-02-01 09:00",
                discharge_datetime="2026-02-05 11:00",
                discharge_dept_name="骨科",
            ),
        ),
    }

    def loader(ref: dict[str, str]) -> Material:
        return cases[(ref["institute_id"], ref["patient_id"], ref["visit_id"])]

    # 以受限机构管理员验证跨院区拒绝，以及同患者两次住院严格隔离
    client = t._build_app(
        monkeypatch,
        loader,
        {"id": "admin-inst1", "roles": ["admin"], "institute_id": "INST-1"},
    )
    r1 = client.post("/api/v1/discharge-records/prepare", json=visit1_key)
    r2 = client.post("/api/v1/discharge-records/prepare", json=visit2_key)
    rx = client.post("/api/v1/discharge-records/prepare", json=other_inst_key)

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert rx.status_code == 403
    assert "跨院区患者" not in rx.text

    pi1 = r1.json()["data"]["patient_identity"]
    pi2 = r2.json()["data"]["patient_identity"]
    assert pi1["visit_id"] == "VIS-A1" and pi1["department"] == "消化内科" and pi1["stay_days"] == 4
    assert pi2["visit_id"] == "VIS-A2" and pi2["department"] == "心血管内科" and pi2["stay_days"] == 8
