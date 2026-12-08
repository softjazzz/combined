"""Issue #156: /api/v1/records/{id}/qc-detail 三键授权与本院 qc_manager 读取回归测试。"""

from __future__ import annotations

from datetime import datetime
import json

from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core import access_control
from app.database import connection as db_connection
from app.database.models.cdm import (
    AdmissionRecord,
    DischargeRecord,
    MedicalRecordFrontpage as MR,
)
from app.database.models.v36_reports import SysUser
from app.routers import records
from app.services import clinical_read, doctor_case_scope as policy


@pytest.fixture
def qc_detail_env(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.connect() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
        conn.execute(text("ATTACH DATABASE ':memory:' AS qc"))
        conn.execute(
            text(
                "CREATE TABLE qc.sync_config_registry("
                "namespace TEXT, config_key TEXT, payload_json TEXT)"
            )
        )
        conn.commit()
    SysUser.__table__.create(engine)
    for model in (MR, AdmissionRecord, DischargeRecord):
        model.__table__.to_metadata(MetaData(), schema="cdm").create(engine)

    def factory():
        return Session(engine)

    monkeypatch.setattr(db_connection, "SessionLocal", factory)
    monkeypatch.setattr(policy, "SessionLocal", factory)
    monkeypatch.setattr(clinical_read, "clinical_read_schema", lambda: "cdm")

    with factory() as session:
        for uid, name, inst, dept, role in (
            ("doctor-a", "合成甲", "H-A", "内科", "doctor"),
            ("dept-a", "合成科质控", "H-A", "内科", "dept_qc"),
            ("manager-a", "合成质控主任", "H-A", "医务科", "qc_manager"),
            ("manager-unbound", "合成未绑机构主任", None, "医务科", "qc_manager"),
            ("admin-global", "合成全局管理员", None, None, "admin"),
        ):
            session.add(
                SysUser(
                    id=uid,
                    username=uid,
                    display_name=name,
                    institute_id=inst,
                    department=dept,
                    role=role,
                    roles_json=json.dumps([role]),
                    is_active=True,
                )
            )
        session.commit()

    cases = (
        ("H-A", "P-own", "V-own", "内科", "合成甲"),
        ("H-B", "P-own", "V-own", "内科", "合成甲"),
        ("H-A", "P-own2", "V-own2", "内科", "合成甲"),
        ("H-A", "P-colleague", "V-colleague", "内科", "合成乙"),
        ("H-A", "P-otherdept", "V-otherdept", "外科", "合成甲"),
        ("", "P-noinst", "V-noinst", "内科", "合成甲"),
    )
    with engine.begin() as conn:
        conn = conn.execution_options(schema_translate_map={None: "cdm"})
        for inst, pat, vis, dept, attending in cases:
            conn.execute(
                MR.__table__.insert().values(
                    institute_id=inst,
                    patient_id=pat,
                    visit_id=vis,
                    mr_no="MR-" + pat,
                    name="合成病例-" + pat,
                    discharge_dept_name=dept,
                    admission_dept_name=dept,
                    attending_physician_sign=attending,
                    resident_physician_sign="其他",
                    admission_datetime=datetime(2026, 1, 1),
                    discharge_datetime=datetime(2026, 1, 3),
                )
            )

    def principal(token: str):
        with factory() as session:
            user = session.get(SysUser, token)
            return {
                "id": token,
                "roles": [user.role],
                "display_name": user.display_name,
                "department": user.department,
                "institute_id": user.institute_id,
                "is_active": True,
            }

    monkeypatch.setattr(access_control, "resolve_current_user_from_token", principal)

    bundle_calls: list[dict | None] = []
    canonical_calls: list[dict | None] = []

    def fake_bundle(_record_id: str, *, authorized_identity=None):
        bundle_calls.append(authorized_identity)
        inst = (authorized_identity or {}).get("institute_id") or ""
        return {
            "documents": [
                {
                    "id": f"doc-{inst}",
                    "document_type": "admission_record",
                    "content": f"合成正文-{inst}",
                }
            ]
        }

    def fake_canonical(
        _record_id: str,
        *,
        authorize_identity,
        authorized_identity=None,
    ):
        canonical_calls.append(authorized_identity)
        if authorized_identity:
            authorize_identity(
                (
                    authorized_identity["institute_id"],
                    authorized_identity["patient_id"],
                    authorized_identity["visit_id"],
                )
            )
        return {
            "review_items": [
                {
                    "id": "canonical:job-1:LX0609-01-01-01",
                    "rule_code": "LX0609-01-01-01",
                    "status": "compliant",
                }
            ],
            "review_job": {"id": "job-1"},
            "state": "ready",
        }

    monkeypatch.setattr(records, "_load_bundle_payload_for_record", fake_bundle)
    monkeypatch.setattr(
        records, "_load_luxian_0609_review_items_from_canonical", fake_canonical
    )

    app = FastAPI(dependencies=[Depends(access_control.enforce_default_auth)])
    app.include_router(records.router)
    client = TestClient(app, raise_server_exceptions=True)

    yield {
        "client": client,
        "bundle_calls": bundle_calls,
        "canonical_calls": canonical_calls,
    }
    engine.dispose()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("actor", ["doctor-a", "dept-a", "manager-a"])
def test_qc_detail_three_key_allows_same_hospital_under_cross_hospital_collision(
    qc_detail_env, actor
):
    client = qc_detail_env["client"]
    resp = client.get(
        "/api/v1/records/V-own/qc-detail",
        params={"institute_id": "H-A", "patient_id": "P-own"},
        headers=_headers(actor),
    )
    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["documents"]["admissionNote"] == "合成正文-H-A"
    assert body["review_result_state"] == "ready"
    expected_identity = {
        "institute_id": "H-A",
        "patient_id": "P-own",
        "visit_id": "V-own",
    }
    assert qc_detail_env["bundle_calls"][-1] == expected_identity
    assert qc_detail_env["canonical_calls"][-1] == expected_identity


@pytest.mark.parametrize("actor", ["doctor-a", "dept-a", "manager-a"])
@pytest.mark.parametrize(
    "params",
    [
        {"institute_id": "H-B", "patient_id": "P-own"},
        {"institute_id": "H-A", "patient_id": "P-wrong"},
        {"institute_id": "H-A", "patient_id": "P-own", "visit_id": "V-other"},
        {"institute_id": "H-A ", "patient_id": "P-own"},
        {"institute_id": "H-A", "patient_id": " P-own"},
        {"institute_id": " ", "patient_id": "P-own"},
        {},
        {"institute_id": "H-A"},
        {"patient_id": "P-own"},
    ],
)
def test_qc_detail_rejects_foreign_mismatch_padded_or_ambiguous_requests(
    qc_detail_env, actor, params
):
    client = qc_detail_env["client"]
    before_bundle = len(qc_detail_env["bundle_calls"])
    before_canonical = len(qc_detail_env["canonical_calls"])
    resp = client.get(
        "/api/v1/records/V-own/qc-detail",
        params=params,
        headers=_headers(actor),
    )
    assert resp.status_code == 403
    assert len(qc_detail_env["bundle_calls"]) == before_bundle
    assert len(qc_detail_env["canonical_calls"]) == before_canonical


@pytest.mark.parametrize("actor", ["doctor-a", "dept-a", "manager-a"])
def test_qc_detail_single_id_without_collision_allows_same_hospital_including_qc_manager(
    qc_detail_env, actor
):
    client = qc_detail_env["client"]
    resp = client.get("/api/v1/records/V-own2/qc-detail", headers=_headers(actor))
    assert resp.status_code == 200
    assert qc_detail_env["bundle_calls"][-1] == {
        "institute_id": "H-A",
        "patient_id": "P-own2",
        "visit_id": "V-own2",
    }


@pytest.mark.parametrize("actor", ["doctor-a", "dept-a", "manager-a"])
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"institute_id": "H-A", "patient_id": "P-noinst"},
    ],
)
def test_qc_detail_rejects_unknown_institute_case(qc_detail_env, actor, params):
    client = qc_detail_env["client"]
    resp = client.get(
        "/api/v1/records/V-noinst/qc-detail",
        params=params,
        headers=_headers(actor),
    )
    assert resp.status_code == 403


def test_qc_detail_preserves_doctor_dept_and_unbound_manager_boundaries(qc_detail_env):
    client = qc_detail_env["client"]
    # 医生不可借三键读取同科室同事病历
    assert (
        client.get(
            "/api/v1/records/V-colleague/qc-detail",
            params={"institute_id": "H-A", "patient_id": "P-colleague"},
            headers=_headers("doctor-a"),
        ).status_code
        == 403
    )
    # 科室质控员可读取本科室同事病历，但不可跨科读取外科病历
    assert (
        client.get(
            "/api/v1/records/V-colleague/qc-detail",
            params={"institute_id": "H-A", "patient_id": "P-colleague"},
            headers=_headers("dept-a"),
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/api/v1/records/V-otherdept/qc-detail",
            params={"institute_id": "H-A", "patient_id": "P-otherdept"},
            headers=_headers("dept-a"),
        ).status_code
        == 403
    )
    # 未绑定机构的 qc_manager 必须继续被拒绝
    assert (
        client.get(
            "/api/v1/records/V-own/qc-detail",
            params={"institute_id": "H-A", "patient_id": "P-own"},
            headers=_headers("manager-unbound"),
        ).status_code
        == 403
    )


def test_canonical_loader_uses_explicit_authorized_identity_under_collision(monkeypatch):
    from app.services import custom_qc_workspace_service as workspace

    monkeypatch.setattr(
        records,
        "_resolve_luxian_0609_identity",
        lambda *_args, **_kwargs: pytest.fail("显式三坐标路径不应退回单号消歧"),
    )

    seen_auth: list[tuple[str, str, str]] = []
    seen_lookup: list[tuple[str, str, str]] = []

    class _FakeWorkspace:
        def get_latest_luxian_0609_record_result(
            self, *, institute_id, patient_id, visit_id, rule_set_key
        ):
            seen_lookup.append((institute_id, patient_id, visit_id))
            return {
                "state": "ready",
                "job_id": "job-ha-1",
                "is_complete": True,
                "items": [
                    {
                        "rule_id": "LX0609-01-01-01",
                        "qc_point": "入院记录时限",
                        "status": "compliant",
                        "conclusion": "按时完成。",
                        "suggestion": "",
                        "evidence": [],
                    }
                ],
            }

    monkeypatch.setattr(workspace, "CustomQCWorkspaceService", _FakeWorkspace)

    result = records._load_luxian_0609_review_items_from_canonical(
        "V-own",
        authorize_identity=lambda identity: seen_auth.append(identity),
        authorized_identity={
            "institute_id": "H-A",
            "patient_id": "P-own",
            "visit_id": "V-own",
        },
    )
    assert result["state"] == "ready"
    assert len(result["review_items"]) == 1
    assert seen_auth == [("H-A", "P-own", "V-own")]
    assert seen_lookup == [("H-A", "P-own", "V-own")]

    # 未通过授权时必须在读取 Canonical 前抛 403
    def deny(_identity):
        raise HTTPException(403, "跨院拒绝")

    with pytest.raises(HTTPException) as caught:
        records._load_luxian_0609_review_items_from_canonical(
            "V-own",
            authorize_identity=deny,
            authorized_identity={
                "institute_id": "H-B",
                "patient_id": "P-own",
                "visit_id": "V-own",
            },
        )
    assert caught.value.status_code == 403
    assert len(seen_lookup) == 1


def test_qc_detail_independent_cdm_global_admin_does_not_leak_same_visit_legacy_case(
    qc_detail_env, monkeypatch,
):
    """P1 回归：全局管理员在独立 CDM 下按完整三键打开无结果病例 A，绝不能回退读到同就诊号旧来源病例 B。"""
    from app.database import clinical_connection

    client = qc_detail_env["client"]
    leak_marker = "SYNTHETIC_CASE_B_LEAK_MARKER"

    class _FakeTable:
        def __init__(self, name: str):
            self._name = name

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, *_args, **_kwargs):
            return self

        def in_(self, *_args, **_kwargs):
            return self

        def order(self, *_args, **_kwargs):
            return self

        def limit(self, *_args, **_kwargs):
            return self

        def execute(self):
            class _Resp:
                def __init__(self, data):
                    self.data = data

            if self._name == "qc_defects":
                return _Resp([{"id": "d-b", "record_id": "V-shared", "description": leak_marker}])
            return _Resp([{"id": "V-shared", "record_id": "V-shared", "content": leak_marker}])

    class _FakeSupabase:
        def table(self, name: str):
            return _FakeTable(name)

    monkeypatch.setattr(clinical_connection, "configured", lambda: True)
    monkeypatch.setattr(records, "get_supabase", lambda: _FakeSupabase())
    monkeypatch.setitem(
        records.medical_records_db,
        "V-shared",
        {"id": "V-shared", "content": leak_marker, "patient_name": leak_marker},
    )
    monkeypatch.setattr(
        records,
        "_load_review_items_from_latest_batch",
        lambda _rid: {
            "review_items": [{"id": "b-1", "rule_name": leak_marker, "description": leak_marker}],
            "review_job": {"id": "legacy-job-b"},
        },
    )
    monkeypatch.setattr(
        records,
        "_load_luxian_0609_review_items_from_canonical",
        lambda *_args, **_kwargs: {"review_items": [], "review_job": None, "state": "not_found"},
    )
    monkeypatch.setattr(
        records,
        "_load_bundle_payload_for_record",
        lambda _rid, *, authorized_identity=None: {},
    )

    resp = client.get(
        "/api/v1/records/V-shared/qc-detail",
        params={"institute_id": "H-A", "patient_id": "P-A-only", "visit_id": "V-shared"},
        headers={"Authorization": "Bearer admin-global"},
    )
    assert resp.status_code == 200, resp.text
    assert leak_marker not in resp.text
    data = resp.json()["data"]
    assert data["defects"] == []
    assert data["review_items"] == []
    assert data["review_job"] is None
    assert data["review_result_state"] == "not_found"


def test_qc_detail_independent_cdm_accepts_frontpage_only_and_discharge_only_home_cases(
    qc_detail_env, monkeypatch,
):
    """P2 回归：独立 CDM 下仅有病案首页或仅有出院记录的本院病例均可通过三键核验，同号外院病例仍 403。"""
    from app.database import clinical_connection

    client = qc_detail_env["client"]
    cdm_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with cdm_engine.connect() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
        conn.commit()
    MR.__table__.to_metadata(MetaData(), schema="cdm").create(cdm_engine)
    AdmissionRecord.__table__.to_metadata(MetaData(), schema="cdm").create(cdm_engine)
    DischargeRecord.__table__.to_metadata(MetaData(), schema="cdm").create(cdm_engine)

    with cdm_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cdm.mr(institute_id, patient_id, visit_id, name) "
                "VALUES ('H-A', 'P-fp-home', 'V-fp', '合成首页本院'), "
                "('H-B', 'P-fp-foreign', 'V-fp', '合成首页外院')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO cdm.discharge_record(institute_id, patient_id, visit_id) "
                "VALUES ('H-A', 'P-dc-home', 'V-dc'), "
                "('H-B', 'P-dc-foreign', 'V-dc')"
            )
        )

    monkeypatch.setattr(records, "SessionLocal", records._INITIAL_SESSION_LOCAL)
    monkeypatch.setattr(clinical_connection, "configured", lambda: True)
    monkeypatch.setattr(clinical_connection, "get_engine", lambda: cdm_engine)

    # 1) 仅有病案首页的本院病例可读，同就诊号外院病例拒绝。
    fp_ok = client.get(
        "/api/v1/records/V-fp/qc-detail",
        params={"institute_id": "H-A", "patient_id": "P-fp-home", "visit_id": "V-fp"},
        headers={"Authorization": "Bearer manager-a"},
    )
    assert fp_ok.status_code == 200, fp_ok.text
    fp_foreign = client.get(
        "/api/v1/records/V-fp/qc-detail",
        params={"institute_id": "H-B", "patient_id": "P-fp-foreign", "visit_id": "V-fp"},
        headers={"Authorization": "Bearer manager-a"},
    )
    assert fp_foreign.status_code == 403

    # 2) 仅有出院记录（且即使 cdm.mr 表不存在）的本院病例可读，同就诊号外院病例拒绝。
    with cdm_engine.begin() as conn:
        conn.execute(text("DROP TABLE cdm.mr"))
    dc_ok = client.get(
        "/api/v1/records/V-dc/qc-detail",
        params={"institute_id": "H-A", "patient_id": "P-dc-home", "visit_id": "V-dc"},
        headers={"Authorization": "Bearer manager-a"},
    )
    assert dc_ok.status_code == 200, dc_ok.text
    dc_foreign = client.get(
        "/api/v1/records/V-dc/qc-detail",
        params={"institute_id": "H-B", "patient_id": "P-dc-foreign", "visit_id": "V-dc"},
        headers={"Authorization": "Bearer manager-a"},
    )
    assert dc_foreign.status_code == 403


def test_qc_detail_independent_cdm_reuses_single_pool_connection_under_contention(
    qc_detail_env, monkeypatch, tmp_path,
):
    """P2 回归：独立 CDM 连接池仅剩 1 条空闲连接时，三键核验复用当前连接，合法本院病例仍返回 200。"""
    from sqlalchemy import event
    from sqlalchemy.pool import QueuePool
    from app.database import clinical_connection

    client = qc_detail_env["client"]
    main_db = tmp_path / "main.db"
    cdm_db = tmp_path / "cdm.db"

    cdm_engine = create_engine(
        f"sqlite:///{main_db.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=QueuePool,
        pool_size=5,
        max_overflow=0,
        pool_timeout=0.5,
    )

    @event.listens_for(cdm_engine, "connect")
    def _attach_cdm(dbapi_conn, _conn_record):
        cur = dbapi_conn.cursor()
        try:
            cur.execute(f"ATTACH DATABASE '{cdm_db.as_posix()}' AS cdm")
        finally:
            cur.close()

    held_conns = []
    try:
        MR.__table__.to_metadata(MetaData(), schema="cdm").create(cdm_engine)
        AdmissionRecord.__table__.to_metadata(MetaData(), schema="cdm").create(cdm_engine)
        DischargeRecord.__table__.to_metadata(MetaData(), schema="cdm").create(cdm_engine)
        with cdm_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO cdm.discharge_record(institute_id, patient_id, visit_id) "
                    "VALUES ('H-A', 'P-pool-home', 'V-pool'), "
                    "('H-B', 'P-pool-foreign', 'V-pool')"
                )
            )

        monkeypatch.setattr(records, "SessionLocal", records._INITIAL_SESSION_LOCAL)
        monkeypatch.setattr(clinical_connection, "configured", lambda: True)
        monkeypatch.setattr(clinical_connection, "get_engine", lambda: cdm_engine)

        # 占满 5 条连接中的 4 条，仅留最后 1 条空闲连接给 _verify_case_identity_in_cdm。
        held_conns = [cdm_engine.connect() for _ in range(4)]

        ok = client.get(
            "/api/v1/records/V-pool/qc-detail",
            params={"institute_id": "H-A", "patient_id": "P-pool-home", "visit_id": "V-pool"},
            headers={"Authorization": "Bearer manager-a"},
        )
        assert ok.status_code == 200, ok.text

        foreign = client.get(
            "/api/v1/records/V-pool/qc-detail",
            params={"institute_id": "H-B", "patient_id": "P-pool-foreign", "visit_id": "V-pool"},
            headers={"Authorization": "Bearer manager-a"},
        )
        assert foreign.status_code == 403
    finally:
        for conn in held_conns:
            conn.close()
        cdm_engine.dispose()
