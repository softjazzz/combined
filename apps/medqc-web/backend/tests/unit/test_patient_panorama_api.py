"""患者诊疗全景时间轴 API 权限矩阵、医生/科室作用域与端到端缓存联调单元测试。"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core import access_control
from app.database.models.cdm import (
    AdmissionRecord,
    InpatRegistration,
    MedicalRecordFrontpage as MR,
)
from app.database.models.v36_reports import SysUser
from app.routers import patient_panorama
from app.services import clinical_read, doctor_case_scope as policy
from app.services.patient_panorama_cache import PatientPanoramaCache


def _synthetic_docs() -> list[dict[str, Any]]:
    return [
        {
            "document_id": "doc-1",
            "document_type": "admission_record",
            "document_title": "入院记录",
            "record_time": "2026-04-01 08:30:00",
            "content": "患者合成甲号，住院号 IP-7788，因胸闷气促2天入院。初步诊断：急性心力衰竭。",
        },
        {
            "document_id": "doc-2",
            "document_type": "discharge_record",
            "document_title": "出院记录",
            "record_time": "2026-04-04 10:00:00",
            "content": "出院诊断：急性心力衰竭。经利尿扩管治疗后症状缓解，好转出院。",
        },
    ]


class _FakePanoramaLLM:
    def __init__(self) -> None:
        self.calls = 0

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        return {
            "content": json.dumps(
                {
                    "one_line_summary": "急性心力衰竭经利尿扩管治疗 4 天后症状缓解出院。",
                    "diagnosis_evolution": [
                        {
                            "stage_label": "入院拟诊",
                            "diagnosis": "急性心力衰竭",
                            "status": "suspected",
                            "reasoning": "胸闷气促2天入院",
                            "date": "2026-04-01",
                            "source_doc_ids": ["doc-1"],
                        },
                        {
                            "stage_label": "出院确诊",
                            "diagnosis": "急性心力衰竭",
                            "status": "confirmed",
                            "reasoning": "利尿扩管治疗后缓解",
                            "date": "2026-04-04",
                            "source_doc_ids": ["doc-2"],
                        },
                    ],
                    "day_highlights": [
                        {
                            "day_key": "day-1",
                            "headline": "因胸闷气促入院评估",
                            "key_changes": ["初步诊断急性心衰"],
                            "source_doc_ids": ["doc-1"],
                        }
                    ],
                    "role_views": {
                        "handover": {
                            "title": "交接班 1 分钟速览",
                            "current_status": "症状缓解，已出院。",
                            "watch_points": [{"text": "监测液体出入量", "source_doc_ids": ["doc-2"]}],
                            "pending_actions": [{"text": "心内科门诊随访", "source_doc_ids": ["doc-2"]}],
                        },
                        "mdt": {
                            "title": "MDT 会诊汇报稿",
                            "case_brief": "急性心衰住院4天好转。",
                            "key_dilemmas": [],
                            "discussion_points": [],
                        },
                        "chief_round": {
                            "title": "主任查房摘要",
                            "course_trajectory": "入院后迅速利尿扩管，第4天好转出院。",
                            "treatment_response": "治疗反应良好。",
                            "risk_alerts": [{"text": "警惕心衰再发", "source_doc_ids": ["doc-2"]}],
                        },
                    },
                },
                ensure_ascii=False,
            )
        }


@pytest.fixture
def panorama_env(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.connect() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
        conn.commit()
    SysUser.__table__.create(engine)
    for model in (MR, AdmissionRecord, InpatRegistration):
        model.__table__.to_metadata(MetaData(), schema="cdm").create(engine)

    def factory():
        return Session(engine)

    from app.database import connection as owner
    monkeypatch.setattr(owner, "SessionLocal", factory)
    monkeypatch.setattr(owner, "engine", engine)
    monkeypatch.setattr(policy, "SessionLocal", factory)
    monkeypatch.setattr(patient_panorama, "engine", engine)
    monkeypatch.setattr(clinical_read, "clinical_read_schema", lambda: "cdm")

    users = [
        ("admin-u", "合成管理员", "H-A", "内科", "admin", ["admin"]),
        ("qc-mgr", "合成质控主任", "H-A", "医务科", "qc_manager", ["qc_manager"]),
        ("dept-qc", "合成科室质控", "H-A", "内科", "dept_qc", ["dept_qc"]),
        ("dept-dir", "合成科主任", "H-A", "内科", "dept_director", ["dept_director"]),
        ("doctor-a", "合成主治甲", "H-A", "内科", "doctor", ["doctor"]),
        ("dual-qc-dept", "合成兼任员", "H-A", "内科", "dept_qc", ["qc_staff", "dept_qc"]),
        ("qc-staff-only", "合成独立质控员", "H-A", "医务科", "qc_staff", ["qc_staff"]),
        ("coder-only", "合成编码员", "H-A", "病案科", "coder", ["coder"]),
        ("reviewer-only", "合成复核员", "H-A", "医务科", "reviewer", ["reviewer"]),
    ]
    with factory() as session:
        for uid, name, inst, dept, role, roles_list in users:
            session.add(
                SysUser(
                    id=uid,
                    username=uid,
                    display_name=name,
                    institute_id=inst,
                    department=dept,
                    role=role,
                    roles_json=json.dumps(roles_list),
                    is_active=True,
                )
            )
        session.commit()

    cases = (
        ("H-A", "P-own", "V-own", "内科", "合成主治甲"),
        ("H-A", "P-colleague", "V-colleague", "内科", "合成主治乙"),
        ("H-A", "P-otherdept", "V-otherdept", "外科", "合成主治甲"),
    )
    with engine.begin() as conn:
        conn = conn.execution_options(schema_translate_map={None: "cdm"})
        for inst, pid, vid, dept, attending in cases:
            conn.execute(
                MR.__table__.insert().values(
                    institute_id=inst,
                    patient_id=pid,
                    visit_id=vid,
                    mr_no="MR-" + pid,
                    name="合成患者-" + pid,
                    discharge_dept_name=dept,
                    admission_dept_name=dept,
                    attending_physician_sign=attending,
                    admission_datetime=datetime(2026, 4, 1, 8, 0),
                    discharge_datetime=datetime(2026, 4, 4, 10, 0),
                )
            )

    def resolve_principal(token: str):
        with factory() as session:
            user = session.get(SysUser, token)
            if not user:
                return None
            return {
                "id": user.id,
                "roles": json.loads(user.roles_json),
                "display_name": user.display_name,
                "department": user.department,
                "institute_id": user.institute_id,
                "is_active": True,
            }

    monkeypatch.setattr(access_control, "resolve_current_user_from_token", resolve_principal)

    load_calls: list[tuple[str, str, str]] = []

    def fake_load_docs(*, institute_id: str, patient_id: str, visit_id: str):
        load_calls.append((institute_id, patient_id, visit_id))
        return _synthetic_docs(), {
            "name": "合成甲号",
            "mr_no": "IP-7788",
            "admission_datetime": "2026-04-01 08:00:00",
            "discharge_datetime": "2026-04-04 10:00:00",
            "discharge_dept_name": "内科",
        }

    fake_llm = _FakePanoramaLLM()
    test_cache = PatientPanoramaCache(cache_dir=tmp_path / "api-cache")
    monkeypatch.setattr(patient_panorama, "_load_case_documents_and_registration", fake_load_docs)
    monkeypatch.setattr(patient_panorama, "_load_authorized_qc_result", lambda **_kw: None)
    monkeypatch.setattr(patient_panorama, "_try_build_llm_client", lambda: fake_llm)
    monkeypatch.setattr(patient_panorama, "get_patient_panorama_cache", lambda: test_cache)

    app = FastAPI(dependencies=[Depends(access_control.enforce_default_auth)])
    app.include_router(patient_panorama.router)
    client = TestClient(app, raise_server_exceptions=True)

    yield {
        "client": client,
        "load_calls": load_calls,
        "llm": fake_llm,
        "cache": test_cache,
    }
    engine.dispose()


@pytest.mark.parametrize("token", ["admin-u", "qc-mgr", "dept-qc", "dept-dir", "doctor-a", "dual-qc-dept"])
def test_allowed_roles_can_read_authorized_skeleton(panorama_env, token):
    client = panorama_env["client"]
    resp = client.get(
        "/api/v1/patient-panorama/V-own/skeleton",
        params={"institute_id": "H-A", "patient_id": "P-own"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["summary_status"] == "pending"
    assert body["header"]["document_count"] == 2
    assert body["can_force_refresh"] is (token in {"admin-u", "qc-mgr"})


@pytest.mark.parametrize("token", ["qc-staff-only", "coder-only", "reviewer-only"])
def test_non_emr_roles_rejected_403_before_loading_documents(panorama_env, token):
    client = panorama_env["client"]
    load_calls = panorama_env["load_calls"]

    r1 = client.get(
        "/api/v1/patient-panorama/V-own/skeleton",
        params={"institute_id": "H-A", "patient_id": "P-own"},
        headers={"Authorization": f"Bearer {token}"},
    )
    r2 = client.post(
        "/api/v1/patient-panorama/V-own/summary",
        json={"institute_id": "H-A", "patient_id": "P-own", "force_refresh": False},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r1.status_code == 403
    assert r2.status_code == 403
    assert load_calls == []


def test_doctor_and_dept_out_of_scope_rejected_403_before_reading_docs(panorama_env):
    client = panorama_env["client"]
    load_calls = panorama_env["load_calls"]

    # doctor-a 不能读同科室他人病历 V-colleague 或外科病历 V-otherdept
    for vid, pid in (("V-colleague", "P-colleague"), ("V-otherdept", "P-otherdept")):
        r_skel = client.get(
            f"/api/v1/patient-panorama/{vid}/skeleton",
            params={"institute_id": "H-A", "patient_id": pid},
            headers={"Authorization": "Bearer doctor-a"},
        )
        r_sum = client.post(
            f"/api/v1/patient-panorama/{vid}/summary",
            json={"institute_id": "H-A", "patient_id": pid, "force_refresh": False},
            headers={"Authorization": "Bearer doctor-a"},
        )
        assert r_skel.status_code == 403
        assert r_sum.status_code == 403

    # dept-qc / dual-qc-dept 不能读外科病历 V-otherdept
    for token in ("dept-qc", "dual-qc-dept"):
        r_skel = client.get(
            "/api/v1/patient-panorama/V-otherdept/skeleton",
            params={"institute_id": "H-A", "patient_id": "P-otherdept"},
            headers={"Authorization": f"Bearer {token}"},
        )
        r_sum = client.post(
            "/api/v1/patient-panorama/V-otherdept/summary",
            json={"institute_id": "H-A", "patient_id": "P-otherdept", "force_refresh": False},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_skel.status_code == 403
        assert r_sum.status_code == 403

    assert load_calls == []


def test_ward_round_authorization_and_version(panorama_env, monkeypatch):
    from datetime import datetime
    from app.services.ward_round_briefing.model import BriefContext, ReviewBundle

    client = panorama_env["client"]
    path = "/api/v1/patient-panorama/V-own/ward-round"
    headers = {"Authorization": "Bearer doctor-a"}
    params = {"institute_id": "H-A", "patient_id": "P-own"}
    calls = []

    def synthetic(case, window, replay_at):
        calls.append(case)
        now = datetime(2026, 4, 3, 8, 0, 0)
        return BriefContext(
            case=case,
            mode="live",
            window=window,
            replay_at=replay_at,
            start=datetime(2026, 4, 2, 8, 0, 0),
            end=now,
            anchor="近 24 小时",
            version="a" * 64,
            day=3,
            round_times=(),
            facts=(),
            tasks=(),
            bedside=(),
            history=(),
            review=ReviewBundle("综合", "在院随访", "通用核对", (), (), (), {}),
            reminders=(),
            gaps=(),
        )

    monkeypatch.setattr(patient_panorama, "build_brief_context", synthetic)
    other = path.replace("V-own", "V-colleague")
    denied = {**params, "patient_id": "P-colleague"}
    assert client.get(other, params=denied, headers=headers).status_code == 403
    assert client.post(other + "/focus", json={**denied, "version": "a" * 64}, headers=headers).status_code == 403
    assert client.post(other + "/ai-briefing", json={**denied, "version": "a" * 64}, headers=headers).status_code == 403
    assert not calls
    get_res = client.get(path, params=params, headers=headers)
    assert get_res.status_code == 200
    assert "identity_rows" not in get_res.json()["data"]
    assert calls == [("H-A", "P-own", "V-own")]
    assert client.post(path + "/focus", json={**params, "version": "b" * 64}, headers=headers).status_code == 409
    assert client.post(path + "/ai-briefing", json={**params, "version": "b" * 64}, headers=headers).status_code == 409
    result = client.post(path + "/focus", json={**params, "version": "a" * 64}, headers=headers)
    assert result.json()["data"]["status"] == "empty"
    ai_empty = client.post(path + "/ai-briefing", json={**params, "version": "a" * 64}, headers=headers)
    assert ai_empty.status_code == 200
    assert ai_empty.json()["data"]["status"] == "empty"
    assert panorama_env["llm"].calls == 0


def test_force_refresh_restricted_to_management_roles(panorama_env):
    client = panorama_env["client"]
    llm = panorama_env["llm"]

    for token in ("doctor-a", "dept-qc", "dept-dir"):
        resp = client.post(
            "/api/v1/patient-panorama/V-own/summary",
            json={"institute_id": "H-A", "patient_id": "P-own", "force_refresh": True},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403
    assert llm.calls == 0

    for token in ("admin-u", "qc-mgr"):
        resp = client.post(
            "/api/v1/patient-panorama/V-own/summary",
            json={"institute_id": "H-A", "patient_id": "P-own", "force_refresh": True},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["summary_status"] == "ready"
    assert llm.calls == 2


def test_end_to_end_skeleton_pending_then_summary_then_skeleton_cached(panorama_env):
    client = panorama_env["client"]
    llm = panorama_env["llm"]
    headers = {"Authorization": "Bearer doctor-a"}

    # 1. 首次骨架：pending，0 LLM
    r1 = client.get(
        "/api/v1/patient-panorama/V-own/skeleton",
        params={"institute_id": "H-A", "patient_id": "P-own"},
        headers=headers,
    )
    assert r1.status_code == 200
    d1 = r1.json()["data"]
    assert d1["summary_status"] == "pending"
    assert d1["ai_summary"] is None
    assert llm.calls == 0

    # 2. 触发摘要生成：ready，1 次 LLM
    r2 = client.post(
        "/api/v1/patient-panorama/V-own/summary",
        json={"institute_id": "H-A", "patient_id": "P-own", "force_refresh": False},
        headers=headers,
    )
    assert r2.status_code == 200
    d2 = r2.json()["data"]
    assert d2["summary_status"] == "ready"
    assert d2["cache_hit"] is False
    assert d2["ai_summary"]["one_line_summary"]
    assert llm.calls == 1

    # 3. 再次读取骨架：cached，直接内嵌 ai_summary，不额外调 LLM
    r3 = client.get(
        "/api/v1/patient-panorama/V-own/skeleton",
        params={"institute_id": "H-A", "patient_id": "P-own"},
        headers=headers,
    )
    assert r3.status_code == 200
    d3 = r3.json()["data"]
    assert d3["summary_status"] == "cached"
    assert d3["ai_summary"]["one_line_summary"] == d2["ai_summary"]["one_line_summary"]
    assert llm.calls == 1
