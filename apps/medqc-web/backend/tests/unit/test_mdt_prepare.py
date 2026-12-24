"""准备阶段按真实认证依赖走合成授权表，临床读由内存素材代替。"""

import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.core import access_control
from app.routers import mdt_materials
from app.services.mdt_material import context as api
from app.services import clinical_sources, doctor_case_scope
from tests.unit.test_patient_panorama_api import panorama_env  # noqa: F401

PATH = "/api/v1/mdt-materials/prepare"
CASE = dict(institute_id="H-A", patient_id="P-own", visit_id="V-own")
TZ = timezone(timedelta(hours=8))


def doc(key, day, content, kind="daily_course_record"):
    return dict(
        document_id=key,
        document_type=kind,
        record_time=f"2026-04-0{day} 09:00:00",
        document_title="合成",
        content=content,
    )


@pytest.fixture
def prepared(monkeypatch, panorama_env):  # noqa: F811
    monkeypatch.setenv("MEDQC_MDT_PREPARE_ENABLED", "1")
    monkeypatch.setattr(api, "read_scope", lambda key: nullcontext())
    monkeypatch.setattr(clinical_sources, "fixed_cdm", lambda: False)
    monkeypatch.setattr(
        clinical_sources,
        "configuration",
        lambda: SimpleNamespace(
            default_source="legacy_pg", version=1, legacy_enabled=True, legacy_name="离线测试"
        ),
    )
    calls = []
    docs = [
        doc("d1", 1, "待排诊断：合成甲。"),
        doc("A", 2, "SYN-A-ANSWER", "consultation_record"),
        doc("d2", 3, "常规记录。"),
        doc("B", 4, "多学科会诊。SYN-B-ANSWER", "consultation_record"),
        doc("d4", 5, "SYN-DISCHARGE-DX", "discharge_record"),
    ]
    monkeypatch.setattr(
        api,
        "load_registration",
        lambda **kw: {
            **kw,
            "admission_datetime": "2026-04-01 08:00:00",
            "discharge_datetime": "2026-04-06 12:00:00",
            "admission_dept_name": "内科",
        },
    )

    def documents(*, require_case_keys, **kw):
        assert require_case_keys
        calls.append(kw)
        return {"documents": docs}

    monkeypatch.setattr(api, "load_current_documents", documents)
    monkeypatch.setattr(
        api,
        "_load_authorized_qc_result",
        lambda **kw: {
            "finished_at": "2026-04-07 00:00:00",
            "results": [{"status": "data_gap", "rule_name": "SYN-LATEST-QC"}],
        },
    )
    report = {
        "available_at": datetime(2026, 4, 3, 12, tzinfo=TZ),
        "record_id": "x",
        "exam_name": "心脏超声",
        "conclusion": "LVEF 38%",
    }

    def fake_sources(*, cutoff_time, **kw):
        exams = [report] if report["available_at"] < cutoff_time else []
        return SimpleNamespace(
            availability=dict(lab="missing", exam="available" if exams else "empty", drug_order="empty"),
            labs=[],
            exams=exams,
            orders=[],
            stopped_orders=[],
            binding_key="",
            missing_tables=(),
        )

    monkeypatch.setattr(api, "load_sources", fake_sources)
    app = FastAPI(
        dependencies=[Depends(access_control.enforce_default_auth), Depends(clinical_sources.bind_request)]
    )
    app.include_router(mdt_materials.router)
    client = TestClient(app)
    panorama_env["mdt_client"] = client

    def get(token="doctor-a", params=None, path=PATH):
        return client.get(
            path, headers={"Authorization": f"Bearer {token}"}, params=CASE if params is None else params
        )

    yield get, calls, report, panorama_env
    client.close()


def test_same_case_switches_scope_without_summary_or_future_sources(prepared):
    get, calls, report, env = prepared
    b = get()
    assert b.status_code == 200, b.text
    result = b.json()["data"]
    assert result["selected"]["anchor"]["anchor_record_id"] == "B"
    assert result["estimated_counts"]["exam_reports"] == 1
    assert "SYN-B-ANSWER" not in b.text and "SYN-LATEST-QC" not in b.text
    assert "SYN-DISCHARGE-DX" not in b.text
    a = get(params={**CASE, "mode": "replay", "anchor_type": "consultation", "anchor_record_id": "A"})
    assert a.status_code == 200
    assert all(marker not in a.text for marker in ("38%", "SYN-A-ANSWER", "SYN-B-ANSWER", "SYN-LATEST-QC"))
    assert a.json()["data"]["estimated_counts"]["exam_reports"] == 0
    assert get().json()["data"] == result
    report["conclusion"] = "结果修订"
    assert get().json()["data"]["source_content_hash"] != result["source_content_hash"]
    assert env["llm"].calls == 0 and calls == [CASE] * 4


@pytest.mark.parametrize(
    "token,changes",
    [
        ("doctor-a", {"institute_id": "H-B"}),
        ("doctor-a", {"patient_id": "P-colleague"}),
        ("doctor-a", {"visit_id": "V-colleague", "patient_id": "P-colleague"}),
        ("dept-dir", {"visit_id": "V-otherdept", "patient_id": "P-otherdept"}),
        ("dept-qc", {}),
        ("qc-mgr", {}),
        ("admin-u", {}),
        ("coder-only", {}),
    ],
)
def test_reject_before_material_read(prepared, token, changes):
    get, calls, *_ = prepared
    assert get(token, {**CASE, **changes}).status_code == 403
    assert not calls


def test_department_director_and_input_contract(prepared, monkeypatch):
    get, calls, *_ = prepared
    assert (
        get("dept-dir", {**CASE, "patient_id": "P-colleague", "visit_id": "V-colleague"}).status_code == 200
    )
    calls.clear()
    assert get(params={"visit_id": "V-own"}).status_code == 422
    assert get(params={**CASE, "visit_id": ["V-own", "V-own"]}).status_code == 422
    assert get(params={**CASE, "job_id": "incompatible"}).status_code == 422
    assert get(params={**CASE, "source_id": "unknown"}).status_code == 422
    assert get(params={**CASE, "cutoff_time": "2026-04-01"}).status_code == 422
    monkeypatch.setenv("MEDQC_MDT_PREPARE_ENABLED", "0")
    assert get().status_code == 404
    assert not calls


def test_source_change_or_failure_never_falls_back(prepared, monkeypatch):
    get, *_ = prepared

    def failed(**kwargs):
        raise RuntimeError("SYN-PRIVATE")

    monkeypatch.setattr(api, "load_sources", failed)
    resp = get()
    assert resp.status_code == 503 and "SYN-PRIVATE" not in resp.text
    monkeypatch.setattr(api, "load_sources", lambda **kw: SimpleNamespace(binding_key="changed"))
    assert get().status_code == 409


def test_skeleton_advertises_only_enabled_clinicians(prepared, monkeypatch):
    client = prepared[-1]["client"]

    def advertised(token):
        response = client.get(
            "/api/v1/patient-panorama/V-own/skeleton",
            params={"institute_id": "H-A", "patient_id": "P-own"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"].get("can_prepare_mdt", False)

    assert advertised("doctor-a") and advertised("dept-dir")
    assert not advertised("admin-u") and not advertised("dept-qc")
    monkeypatch.setenv("MEDQC_MDT_PREPARE_ENABLED", "0")
    assert not advertised("doctor-a")


def test_dual_roles_cannot_expand_clinical_scope_or_reuse_revoked_access(prepared):
    get, calls, *_ = prepared
    with doctor_case_scope.SessionLocal() as session:
        actor = session.get(doctor_case_scope.SysUser, "doctor-a")
        actor.roles_json = json.dumps(["doctor", "admin", "dept_qc"])
        session.commit()
        assert get().status_code == 200
        assert get(params={**CASE, "patient_id": "P-colleague", "visit_id": "V-colleague"}).status_code == 403
        actor.role = "admin"
        actor.roles_json = json.dumps(["admin"])
        session.commit()
        assert get().status_code == 403
        assert calls == [CASE]


def test_qc_clues_need_prior_completion_and_visible_references(prepared, monkeypatch):
    get, *_ = prepared
    qc = dict(
        state="ready",
        completed_at="2026-04-04 00:00:00",
        is_complete=True,
        items=[
            dict(status="data_gap", rule_name="合成缺口"),
            dict(status="non_compliant", rule_name="会诊落实", evidence_items=[{"source_document_id": "d1"}]),
            dict(
                status="non_compliant", rule_name="会诊隐藏结论", evidence_items=[{"source_document_id": "B"}]
            ),
        ],
    )
    monkeypatch.setattr(api, "_load_authorized_qc_result", lambda **kw: qc)
    # 本地 09:00 截止。历史裸时间和显式时区按同一瞬间裁剪，不能借用病历的本地时区。
    for stamp in (
        "2026-04-04 00:00:00",
        "2026-04-04T00:00:00Z",
        "2026-04-04T08:00:00+08:00",
        datetime(2026, 4, 4, 0),
    ):
        qc["completed_at"] = stamp
        result = get()
        assert result.status_code == 200
        assert "合成缺口" in result.text and "会诊落实" in result.text and "隐藏结论" not in result.text
    for stamp in (
        "2026-04-04 01:00:00",
        "2026-04-04 08:00:00",
        "2026-04-04T08:00:00Z",
        "2026-04-04T09:00:00+08:00",
        datetime(2026, 4, 4, 8),
        "2026-04-03",
    ):
        qc["completed_at"] = stamp
        delayed = get()
        assert delayed.status_code == 200
        assert "合成缺口" not in delayed.text and "会诊落实" not in delayed.text
    qc["completed_at"] = "2026-04-03 17:00:00"
    midnight = get(
        params={**CASE, "mode": "replay", "anchor_type": "manual", "cutoff_time": "2026-04-04 00:30:00"}
    )
    assert midnight.status_code == 200 and "合成缺口" not in midnight.text


def test_lab_rank_preserves_all_groups_and_prioritizes_reported_abnormality(prepared, monkeypatch):
    get, *_ = prepared
    original = api.load_sources

    def labs(**kw):
        result = original(**kw)
        result.availability["lab"] = "available"
        result.labs = [
            dict(
                item_code=f"L{i}",
                item_name=f"指标{i}",
                value=str(i),
                unit="U",
                available_at=datetime(2026, 4, 1, i, tzinfo=TZ),
                abnormal_indicator="H" if i < 15 else "正常",
            )
            for i in range(20)
        ]
        result.labs.append({**result.labs[-1], "unit": "mg"})
        return result

    monkeypatch.setattr(api, "load_sources", labs)
    data = get().json()["data"]
    assert data["estimated_counts"]["lab_items"] == data["estimated_counts"]["lab_rows"] == 21
    assert "指标14" in str(data["clues"]) and "指标19" not in str(data["clues"])
    assert "H" in str(data["clues"])
