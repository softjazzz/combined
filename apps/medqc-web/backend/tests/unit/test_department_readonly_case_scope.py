"""科室质控员（dept_qc）与科室主任（dept_director）纯只读本科室范围测试。

使用内存合成 SQLite CDM + FastAPI TestClient，覆盖：
1. 持久账号作用域解析、多角色优先级（doctor+dept_qc -> 本科室；admin+dept_qc -> 管理角色）、
   缺院区/缺科室/停用/损坏角色 403 fail-closed 与账号库不可用 503 fail-closed。
2. 本科室全部病历（含在院/出院、同科不同医生）与质控首页、病历池、在院/终末列表、
   单病历详情/首页/文书/EMR/质控详情均按唯一归属科室精确过滤（含转科病例口径一致）。
3. 跨科室、跨院区、旧单号跨院撞号、他科筛选参数、POST qc-summary 夹带他科坐标均不泄漏。
4. 纯只读门禁：自助改科室、写操作、导出、样本池、规则、整改/申诉/消息、全院分析均返回 403。
5. data_scope 与账号管理对 dept_qc / dept_director 的支持。
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core import access_control, data_scope
from app.core.permissions import PermissionAction, ROLE_PERMISSIONS, ResourceType, UserRole
from app.database.models.cdm import (
    AdmissionRecord,
    Diagnosis,
    DischargeRecord,
    HospitalizationStatusProjection,
    InpatRegistration,
    MedicalRecordFrontpage as MR,
    MrCost,
    MrSurgery,
    QCResult,
)
from app.database.models.v36_reports import SysUser
from app.routers import (
    account_management,
    auth,
    emr_render,
    medical_records,
    medical_records_alias,
    qc_sample_pools,
    qc_sichuan,
    records,
    workstation,
)
from app.schemas.registration import RegistrationReview
from app.services import account_management_service, clinical_read, doctor_case_scope as policy
from app.services.medical_records import detail_service, export_service, query_service
from app.services.workstation.worklist_service import WorkstationAggregationService


@pytest.fixture
def dept_database(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.connect() as connection:
        connection.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
        connection.execute(text("ATTACH DATABASE ':memory:' AS qc"))
        connection.execute(
            text(
                "CREATE TABLE qc.sync_config_registry("
                "namespace TEXT, config_key TEXT, payload_json TEXT)"
            )
        )
        connection.commit()

    SysUser.__table__.create(engine)
    MR.__table__.create(engine)  # public 旧表替身，不得作为授权来源
    for model in (
        MR,
        AdmissionRecord,
        DischargeRecord,
        InpatRegistration,
        HospitalizationStatusProjection,
        Diagnosis,
        MrSurgery,
        MrCost,
    ):
        model.__table__.to_metadata(MetaData(), schema="cdm").create(engine)
    QCResult.__table__.create(engine)
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE custom_qc_batch_jobs ("
                "id TEXT PRIMARY KEY, parent_job_id TEXT, status TEXT, "
                "created_at TEXT, updated_at TEXT, finished_at TEXT, "
                "filters_json TEXT, record_ids_json TEXT, summary_json TEXT)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE visit_index ("
                "institute_id TEXT, patient_id TEXT, visit_id TEXT)"
            )
        )

    def factory():
        return Session(engine)

    from app.database import connection as owner
    from app.database import repository as db_repo

    monkeypatch.setattr(owner, "engine", engine)
    monkeypatch.setattr(owner, "SessionLocal", factory)
    monkeypatch.setattr(policy, "SessionLocal", factory)
    monkeypatch.setattr(records, "SessionLocal", factory, raising=False)
    monkeypatch.setattr(detail_service, "_session_factory", factory)
    monkeypatch.setattr(detail_service, "SessionLocal", factory, raising=False)
    monkeypatch.setattr(db_repo, "SessionLocal", factory, raising=False)
    db_repo.reset_repository()
    monkeypatch.setattr(query_service, "_session_factory", factory)
    monkeypatch.setattr(export_service, "_session_factory", factory)
    monkeypatch.setattr(clinical_read, "clinical_read_schema", lambda: "cdm")
    monkeypatch.setattr(query_service, "clinical_read_schema", lambda: "cdm")
    monkeypatch.setattr(
        query_service,
        "_load_latest_luxian_0609_qc_summaries",
        lambda refs, **_kwargs: {
            (r["institute_id"], r["patient_id"], r["visit_id"]): {
                "status": "ready",
                "status_counts": {"compliant": 2, "non_compliant": 1 if r["visit_id"] == "V-nk-1" else 0},
            }
            for r in refs
        },
    )

    class _QueueStub:
        def get_state_map(self, **kwargs):
            return {}

        def backfill_frontpage_generate(self, **kwargs):
            return None

    monkeypatch.setattr(query_service, "default_workflow_queue_state_service", _QueueStub())

    with factory() as session:
        users = (
            ("dept-qc-nk", "内科质控员", "H-A", "内科", ["dept_qc"]),
            ("dept-dir-nk", "内科主任", "H-A", "内科", ["dept_director"]),
            ("dept-qc-wk", "外科质控员", "H-A", "外科", ["dept_qc"]),
            ("doc-plus-qc", "兼任医生质控员", "H-A", "内科", ["doctor", "dept_qc"]),
            ("admin-plus-qc", "院区管理兼质控", "H-A", "内科", ["admin", "dept_qc"]),
            ("dept-qc-no-dept", "无科室质控员", "H-A", None, ["dept_qc"]),
            ("dept-qc-no-inst", "无机构质控员", None, "内科", ["dept_qc"]),
            ("dept-qc-inactive", "停用质控员", "H-A", "内科", ["dept_qc"]),
            ("doctor-a", "张医生", "H-A", "内科", ["doctor"]),
        )
        for uid, name, inst, dept, roles in users:
            session.add(
                SysUser(
                    id=uid,
                    username=uid,
                    display_name=name,
                    institute_id=inst,
                    department=dept,
                    role=roles[0],
                    roles_json=json.dumps(roles),
                    is_active=(uid != "dept-qc-inactive"),
                )
            )
        # public 旧表干扰数据
        session.add(
            MR(
                institute_id="H-A",
                patient_id="P-stale",
                visit_id="V-stale",
                name="旧表病历",
                discharge_dept_name="内科",
                attending_physician_sign="张医生",
            )
        )
        session.commit()

        # (institute, patient, visit, adm_dept, dis_dept, doctor, discharge_dt)
        cases = (
            # 内科已出院（张医生）
            ("H-A", "P-nk-1", "V-nk-1", "内科", "内科", "张医生", datetime(2026, 2, 5, 10, 0)),
            # 内科在院（李医生，无出院时间）
            ("H-A", "P-nk-2", "V-nk-2", "内科", None, "李医生", None),
            # 转科病历：外科入院 -> 内科出院（唯一归属科室为“内科”）
            ("H-A", "P-transfer", "V-transfer", "外科", "内科", "王医生", datetime(2026, 2, 6, 9, 0)),
            # 外科已出院
            ("H-A", "P-wk-1", "V-wk-1", "外科", "外科", "赵医生", datetime(2026, 2, 4, 11, 0)),
            # 另一院区 H-B 的同名“内科”与同号撞号病例
            ("H-B", "P-hb-1", "V-nk-1", "内科", "内科", "张医生", datetime(2026, 2, 5, 10, 0)),
            ("H-B", "P-hb-2", "V-hb-2", "内科", "内科", "孙医生", datetime(2026, 2, 5, 12, 0)),
        )
        with engine.begin() as connection:
            cdm_conn = connection.execution_options(schema_translate_map={None: "cdm"})
            for inst, pid, vid, adm_dept, dis_dept, doc, dis_dt in cases:
                cdm_conn.execute(
                    MR.__table__.insert().values(
                        institute_id=inst,
                        patient_id=pid,
                        visit_id=vid,
                        mr_no=f"MR-{pid}",
                        inpat_no=f"IN-{pid}",
                        name=f"合成患者-{pid}",
                        admission_dept_name=adm_dept,
                        discharge_dept_name=dis_dept,
                        attending_physician_sign=doc,
                        admission_datetime=datetime(2026, 2, 1, 8, 0),
                        discharge_datetime=dis_dt,
                    )
                )
    yield factory
    db_repo.reset_repository()
    engine.dispose()


@pytest.fixture
def client(dept_database, monkeypatch):
    def principal(token: str):
        with dept_database() as session:
            user = session.get(SysUser, token)
            if user is None:
                raise HTTPException(401, "invalid")
            roles = json.loads(user.roles_json) if user.roles_json else [user.role]
            return {
                "id": user.id,
                "user_id": user.id,
                "username": user.username,
                "display_name": user.display_name,
                "institute_id": user.institute_id,
                "department": user.department,
                "roles": roles,
                "is_active": user.is_active,
            }

    monkeypatch.setattr(access_control, "resolve_current_user_from_token", principal)
    monkeypatch.setattr(
        workstation,
        "default_workstation_aggregation_service",
        WorkstationAggregationService(session_factory=dept_database),
    )

    app = FastAPI(dependencies=[Depends(access_control.enforce_default_auth)])
    app.include_router(auth.router)
    app.include_router(medical_records.router)
    app.include_router(medical_records_alias.router)
    app.include_router(records.router)
    app.include_router(workstation.router)
    app.include_router(emr_render.router)
    app.include_router(qc_sample_pools.router)
    app.include_router(qc_sichuan.router)
    app.include_router(account_management.router)

    @app.post("/api/v1/qc/run-batch")
    def fake_run_qc():
        return {"ok": True}

    @app.put("/api/v1/qc/rules/department/rule-1")
    def fake_edit_rule():
        return {"ok": True}

    @app.post("/api/v1/modern-appeals")
    def fake_appeal():
        return {"ok": True}

    @app.get("/api/v1/notifications")
    def fake_notifications():
        return {"items": []}

    return TestClient(app)


def _headers(uid: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {uid}"}


def test_role_permissions_and_data_scope_contract() -> None:
    for role in (UserRole.DEPT_QC, UserRole.DEPT_DIRECTOR):
        perms = ROLE_PERMISSIONS[role]
        assert perms == {
            ResourceType.MEDICAL_RECORDS: [PermissionAction.READ],
            ResourceType.QC_RESULTS: [PermissionAction.READ],
        }
        scoped = data_scope.resolve_workstation_data_scope(
            {"roles": [role], "department": "内科"}, None
        )
        assert scoped == data_scope.WorkstationDataScope(
            hospital_scope="department", department="内科"
        )
        with pytest.raises(HTTPException) as exc:
            data_scope.resolve_workstation_data_scope(
                {"roles": [role], "department": "内科"}, "外科"
            )
        assert exc.value.status_code == 403


@pytest.mark.parametrize("uid", ["dept-qc-nk", "dept-dir-nk", "doc-plus-qc"])
def test_resolve_department_scope_and_priority(dept_database, uid: str) -> None:
    scope = policy.resolve_case_access_scope(uid)
    assert isinstance(scope, policy.DepartmentCaseScope)
    assert scope.institute_id == "H-A"
    assert scope.department == "内科"
    # 管理员兼任 dept_qc 时维持管理范围（None -> 走院区/全院 scope）
    assert policy.resolve_case_access_scope("admin-plus-qc") is None


@pytest.mark.parametrize(
    "uid",
    ["dept-qc-no-dept", "dept-qc-no-inst", "dept-qc-inactive"],
)
def test_missing_binding_or_inactive_fails_closed_403(dept_database, uid: str) -> None:
    with pytest.raises(HTTPException) as exc:
        policy.resolve_case_access_scope(uid)
    assert exc.value.status_code == 403


def test_corrupt_roles_json_and_db_unavailable_fail_closed(dept_database, monkeypatch) -> None:
    with dept_database() as session:
        user = session.get(SysUser, "dept-qc-nk")
        user.roles_json = "{corrupt"
        session.commit()
    with pytest.raises(HTTPException) as exc_403:
        policy.resolve_case_access_scope("dept-qc-nk")
    assert exc_403.value.status_code == 403

    monkeypatch.setattr(policy, "SessionLocal", None)
    with pytest.raises(HTTPException) as exc_503:
        policy.resolve_case_access_scope("dept-dir-nk")
    assert exc_503.value.status_code == 503


@pytest.mark.parametrize("uid", ["dept-qc-nk", "dept-dir-nk", "doc-plus-qc"])
def test_department_worklist_records_qc_home_and_transfer_ownership(
    client: TestClient, uid: str
) -> None:
    # 1) 病历池：返回本科室全部病历（含已出院、在院、转入内科出院），不含外科与 H-B 院区
    resp = client.get("/api/medical-records/workstation", headers=_headers(uid))
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["total"] == 3
    returned_pids = {row["patientId"] for row in payload["records"]}
    assert returned_pids == {"P-nk-1", "P-nk-2", "P-transfer"}
    assert {row["name"] for row in payload["departments"]} == {"全部科室", "内科"}

    # 本科室内允许按主管医师筛选
    by_doc = client.get(
        "/api/medical-records/workstation",
        params={"doctor": "李医生"},
        headers=_headers(uid),
    )
    assert by_doc.status_code == 200
    assert [row["patientId"] for row in by_doc.json()["records"]] == ["P-nk-2"]

    # 传入其他科室直接 403
    other_dept = client.get(
        "/api/medical-records/workstation",
        params={"dept": "外科"},
        headers=_headers(uid),
    )
    assert other_dept.status_code == 403

    # 2) /departments & /list & /stats 均限定本科室
    depts_resp = client.get("/api/medical-records/departments", headers=_headers(uid))
    assert depts_resp.status_code == 200
    assert depts_resp.json() == ["内科"]

    list_resp = client.get("/api/medical-records/list", headers=_headers(uid))
    assert list_resp.status_code == 200
    assert list_resp.json()["total"] == 3

    stats_resp = client.get("/api/medical-records/stats", headers=_headers(uid))
    assert stats_resp.status_code == 200
    assert stats_resp.json()["total_records"] == 3

    # 3) POST qc-summary 夹带外科与外院三坐标时，仅返回本科室摘要，不泄漏他科/外院
    from app.services.case_identity import CaseRef

    summary_resp = client.post(
        "/api/medical-records/workstation/qc-summary",
        headers=_headers(uid),
        json={
            "record_keys": [
                CaseRef("H-A", "P-nk-1", "V-nk-1").as_key(),
                CaseRef("H-A", "P-wk-1", "V-wk-1").as_key(),
                CaseRef("H-B", "P-hb-2", "V-hb-2").as_key(),
            ],
            "include_totals": False,
        },
    )
    assert summary_resp.status_code == 200, summary_resp.text
    summary_records = summary_resp.json()["records"]
    assert {row["recordKey"] for row in summary_records} == {
        CaseRef("H-A", "P-nk-1", "V-nk-1").as_key()
    }

    # 4) /api/v1/records 与 /api/v1/records/final 只返回本科室病历与终末质控结果
    rec_resp = client.get("/api/v1/records", headers=_headers(uid))
    assert rec_resp.status_code == 200, rec_resp.text
    rec_body = rec_resp.json()
    rec_total = rec_body.get("pagination", {}).get("total", rec_body.get("data", {}).get("total"))
    assert rec_total == 3

    final_resp = client.get("/api/v1/records/final", headers=_headers(uid))
    assert final_resp.status_code == 200, final_resp.text
    final_body = final_resp.json()["data"]
    final_items = final_body["items"] if isinstance(final_body, dict) else final_body
    assert {item["patient_id"] for item in final_items} == {
        "P-nk-1",
        "P-transfer",
    }
    assert client.get(
        "/api/v1/records/final", params={"department": "外科"}, headers=_headers(uid)
    ).status_code == 403

    # 5) 质控首页 /api/v1/workstation/qc-home：hospital_scope == department 且仅包含本科室
    home_resp = client.get("/api/v1/workstation/qc-home", headers=_headers(uid))
    assert home_resp.status_code == 200, home_resp.text
    home_data = home_resp.json()["data"]
    assert home_data["scope"]["hospital_scope"] == "department"
    assert home_data["department_options"] == ["内科"]
    assert home_data["clinical_qc"]["kpis"]["records_total"] == 3
    assert [row["department"] for row in home_data["clinical_qc"]["department_distribution"]] == ["内科"]
    assert "外科" not in home_resp.text and "H-B" not in home_resp.text
    assert client.get(
        "/api/v1/workstation/qc-home",
        params={"department": "外科"},
        headers=_headers(uid),
    ).status_code == 403


def test_transfer_case_belongs_only_to_discharge_department(client: TestClient) -> None:
    """转科病历（外科入院 -> 内科出院）按唯一归属科室仅对内科可见，外科不可见。"""

    # 外科质控员列表仅见 P-wk-1，不见 P-transfer
    wk_list = client.get("/api/medical-records/workstation", headers=_headers("dept-qc-wk"))
    assert wk_list.status_code == 200
    assert [row["patientId"] for row in wk_list.json()["records"]] == ["P-wk-1"]

    # 外科质控员直访 P-transfer 三坐标首页 -> 403；内科质控员 -> 200
    assert (
        client.get(
            "/api/medical-records/frontpage/H-A/P-transfer/V-transfer",
            headers=_headers("dept-qc-wk"),
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/medical-records/frontpage/H-A/P-transfer/V-transfer",
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 200
    )


def test_single_case_isolation_and_readonly_write_blocks(
    client: TestClient, monkeypatch
) -> None:
    # 本科室三坐标可读（含同科其他医生在院病历）
    assert (
        client.get(
            "/api/medical-records/frontpage/H-A/P-nk-2/V-nk-2",
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 200
    )
    # 跨科室 / 跨院区三坐标 403
    assert (
        client.get(
            "/api/medical-records/frontpage/H-A/P-wk-1/V-wk-1",
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/medical-records/frontpage/H-B/P-hb-2/V-hb-2",
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 403
    )
    # 本科室 EMR 文档接口可读，跨科室/跨院区 403
    monkeypatch.setattr(
        emr_render,
        "load_current_documents",
        lambda **identity: {
            "documents": [{"doc_type": "admission_record", "document_id": "DOC-1", **identity}],
            "documents_tree": [],
        },
    )
    monkeypatch.setattr(emr_render, "_project_customer_safe_source_refs", lambda data: data)
    assert (
        client.get(
            "/api/v1/emr/V-nk-2/documents",
            params={
                "source_view": "current",
                "institute_id": "H-A",
                "patient_id": "P-nk-2",
                "visit_id": "V-nk-2",
            },
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/api/v1/emr/V-wk-1/documents",
            params={
                "source_view": "current",
                "institute_id": "H-A",
                "patient_id": "P-wk-1",
                "visit_id": "V-wk-1",
            },
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/emr/V-nk-1/documents",
            params={
                "source_view": "current",
                "institute_id": "H-B",
                "patient_id": "P-hb-1",
                "visit_id": "V-nk-1",
            },
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 403
    )
    # 旧单号跨院撞号（V-nk-1 同时存在于 H-A 和 H-B）-> 403 fail-closed
    assert (
        client.get(
            "/api/v1/records/V-nk-1/qc-detail",
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 403
    )
    # 唯一单号本科室病例 -> 200（带核定身份）；外科病例 -> 403
    captured_identity: dict[str, str] = {}

    def _capture_bundle(record_id, *, authorized_identity):
        captured_identity.update(authorized_identity)
        return {"documents": [], "documents_tree": []}

    monkeypatch.setattr(records, "_load_bundle_payload_for_record", _capture_bundle)
    monkeypatch.setattr(
        records,
        "_load_luxian_0609_review_items_from_canonical",
        lambda *_, **_kw: {
            "review_items": [{"rule_id": "LX0609-01-02-02", "status": "compliant"}],
            "state": "ready",
        },
    )
    detail_resp = client.get(
        "/api/v1/records/V-nk-2/qc-detail",
        headers=_headers("dept-qc-nk"),
    )
    assert detail_resp.status_code == 200, detail_resp.text
    assert captured_identity == {
        "institute_id": "H-A",
        "patient_id": "P-nk-2",
        "visit_id": "V-nk-2",
    }
    assert (
        client.get(
            "/api/v1/records/V-wk-1/qc-detail",
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 403
    )

    # 纯只读：写操作、自助改科室、导出、全院分析、样本池、整改/申诉/消息、账号管理全部 403
    for method, path, body in (
        ("PUT", "/api/v1/auth/profile", {"department": "外科"}),
        ("POST", "/api/v1/qc/run-batch", {}),
        ("PUT", "/api/v1/qc/rules/department/rule-1", {}),
        ("POST", "/api/v1/records/export", {}),
        ("POST", "/api/v1/records", {}),
        ("DELETE", "/api/v1/records/V-nk-2", None),
        ("GET", "/api/v1/workstation/analytics/luxian-0609", None),
        ("GET", "/api/v1/workstation/qc-result-analysis/luxian-0609", None),
        ("GET", "/api/v1/qc/sample-pools", None),
        ("POST", "/api/v1/modern-appeals", {}),
        ("GET", "/api/v1/notifications", None),
        ("GET", "/api/v1/account-management", None),
    ):
        resp = client.request(method, path, headers=_headers("dept-qc-nk"), json=body)
        assert resp.status_code == 403, f"expected 403 for {method} {path}, got {resp.status_code}: {resp.text}"
        resp_dir = client.request(method, path, headers=_headers("dept-dir-nk"), json=body)
        assert resp_dir.status_code == 403, f"expected 403 for dept_director {method} {path}, got {resp_dir.status_code}"


def test_account_management_supports_dept_readonly_roles() -> None:
    assert {"dept_qc", "dept_director"}.issubset(account_management_service.ROLES)
    req = account_management.Create(
        username="nk_director_01",
        email="nk_director_01@example.com",
        display_name="内科主任测试",
        institute_id="H-A",
        department="内科",
        roles=["dept_director"],
        password="StrongPassword!123",
    )
    assert req.roles == ["dept_director"]
    for role in ("dept_qc", "dept_director"):
        review = RegistrationReview(
            expected_version=1,
            decision="approve",
            comment="核准本科室只读账号",
            institute_id="H-A",
            department="内科",
            roles=[role],
        )
        assert review.roles == [role]


@pytest.mark.parametrize("uid", ["dept-qc-nk", "dept-dir-nk"])
def test_latest_workspace_record_result_allows_own_department_and_blocks_foreign_and_writes(
    client: TestClient, monkeypatch, uid: str
) -> None:
    """运行/终末质控预览与完整结果抽屉使用的 latest-result 对本科室放行、跨科/跨院 403、写/导出 403。"""
    from app.services import saved_result_access

    captured_calls: list[dict] = []

    class _WorkspaceStub:
        def get_latest_luxian_0609_record_result(self, **kwargs):
            captured_calls.append(kwargs)
            return {
                "state": "ready",
                "job_id": "job-1",
                "record_ref": kwargs["visit_id"],
                "results": [{"rule_id": "LX0609-01-02-02", "status": "compliant"}],
            }

        def get_previous_valid_luxian_0609_record_result(self, **kwargs):
            captured_calls.append({"previous": True, **kwargs})
            return {"state": "ready", "job_id": "job-prev", "results": []}

    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: _WorkspaceStub())
    monkeypatch.setattr(saved_result_access, "result_view_needs_donghua_proof", lambda *_a: True)

    # 本科室病例可读取 latest-result，且保留 donghua/历史证据校验参数
    ok_resp = client.get(
        "/api/v1/qc/sichuan/workspace/records/V-nk-1/latest-result",
        params={"institute_id": "H-A", "patient_id": "P-nk-1"},
        headers=_headers(uid),
    )
    assert ok_resp.status_code == 200, ok_resp.text
    assert ok_resp.json()["data"]["state"] == "ready"
    assert captured_calls[-1] == {
        "institute_id": "H-A",
        "patient_id": "P-nk-1",
        "visit_id": "V-nk-1",
        "require_donghua_proof": True,
    }

    # 本科室病例可显式读取 previous_valid
    prev_resp = client.get(
        "/api/v1/qc/sichuan/workspace/records/V-nk-1/latest-result",
        params={
            "institute_id": "H-A",
            "patient_id": "P-nk-1",
            "result_view": "previous_valid",
            "anchor_job_id": "job-failed",
        },
        headers=_headers(uid),
    )
    assert prev_resp.status_code == 200, prev_resp.text

    # 跨科室 / 跨院区病例被 403 拒绝，不触发结果查询
    before_len = len(captured_calls)
    assert (
        client.get(
            "/api/v1/qc/sichuan/workspace/records/V-wk-1/latest-result",
            params={"institute_id": "H-A", "patient_id": "P-wk-1"},
            headers=_headers(uid),
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/qc/sichuan/workspace/records/V-hb-2/latest-result",
            params={"institute_id": "H-B", "patient_id": "P-hb-2"},
            headers=_headers(uid),
        ).status_code
        == 403
    )
    assert len(captured_calls) == before_len

    # 同前缀的整改草稿写入与结果导出保持 403
    assert (
        client.post(
            "/api/v1/qc/sichuan/workspace/records/V-nk-1/latest-result/remediation-draft",
            params={"institute_id": "H-A", "patient_id": "P-nk-1"},
            json={"rule_id": "LX0609-01-02-02"},
            headers=_headers(uid),
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/qc/sichuan/workspace/records/V-nk-1/latest-result/export",
            params={"institute_id": "H-A", "patient_id": "P-nk-1"},
            headers=_headers(uid),
        ).status_code
        == 403
    )


def test_independent_cdm_department_follows_latest_effective_record_and_denies_same_timestamp_conflict(
    monkeypatch,
) -> None:
    """独立 CDM 存在更正后的出院记录时按有效文书及最新时间判定科室，同时点冲突时拒绝放行。"""
    from app.database import clinical_connection
    from app.services import clinical_case_catalog as catalog_mod

    cdm_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        with cdm_engine.begin() as conn:
            conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
            conn.execute(
                text(
                    "CREATE TABLE cdm.inpat_registration ("
                    "institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, "
                    "dept_name TEXT, admission_datetime TEXT, discharge_datetime TEXT, "
                    "last_modified_datetime TEXT)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE cdm.admission_record ("
                    "institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, "
                    "dept_name TEXT, admission_datetime TEXT, attending_physician_sign TEXT, "
                    "last_modified_datetime TEXT)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE cdm.discharge_record ("
                    "institute_id TEXT, patient_id TEXT, visit_id TEXT, document_id TEXT, "
                    "dept_name TEXT, discharge_time TEXT, last_modified_datetime TEXT, "
                    "document_status TEXT)"
                )
            )
            # 1) 旧出院文书 DeptZ，次日更正为 DeptA -> 唯一归属 DeptA（而非字母序 MAX 的 DeptZ）
            conn.execute(
                text(
                    "INSERT INTO cdm.inpat_registration VALUES "
                    "('H-A', 'P-corr', 'V-corr', '更正患者', 'DeptOld', '2026-02-01 08:00:00', NULL, '2026-02-01 08:00:00')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO cdm.discharge_record VALUES "
                    "('H-A', 'P-corr', 'V-corr', 'D-1', 'DeptZ', '2026-02-05 10:00:00', '2026-02-05 11:00:00', 'valid'),"
                    "('H-A', 'P-corr', 'V-corr', 'D-2', 'DeptA', '2026-02-05 10:00:00', '2026-02-06 09:00:00', 'valid'),"
                    "('H-A', 'P-corr', 'V-corr', 'D-3', 'DeptRevoked', '2026-02-07 10:00:00', '2026-02-07 10:00:00', '作废')"
                )
            )
            # 2) 同一时点出现 DeptA 与 DeptB 两条有效出院文书 -> 无法裁定，必须 fail-closed（不回退 DeptOld）
            conn.execute(
                text(
                    "INSERT INTO cdm.inpat_registration VALUES "
                    "('H-A', 'P-tie', 'V-tie', '冲突患者', 'DeptOld', '2026-02-01 08:00:00', NULL, '2026-02-01 08:00:00')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO cdm.discharge_record VALUES "
                    "('H-A', 'P-tie', 'V-tie', 'T-1', 'DeptA', '2026-02-06 09:00:00', '2026-02-06 09:00:00', 'valid'),"
                    "('H-A', 'P-tie', 'V-tie', 'T-2', 'DeptB', '2026-02-06 09:00:00', '2026-02-06 09:00:00', 'valid')"
                )
            )

        catalog_mod.catalog.cache_clear()
        monkeypatch.setattr(clinical_connection, "configured", lambda: True)
        monkeypatch.setattr(clinical_connection, "get_engine", lambda: cdm_engine)

        scope_a = policy.DepartmentCaseScope(institute_id="H-A", department="DeptA")
        scope_z = policy.DepartmentCaseScope(institute_id="H-A", department="DeptZ")
        scope_b = policy.DepartmentCaseScope(institute_id="H-A", department="DeptB")
        scope_old = policy.DepartmentCaseScope(institute_id="H-A", department="DeptOld")

        # 更正病例：仅 DeptA 在列表与单病例授权中可见，DeptZ 与 DeptOld 均不可见/403
        ws_a = catalog_mod.workstation(case_scope=scope_a, qc_projection_loader=lambda _: {})
        assert [row["patientId"] for row in ws_a["records"]] == ["P-corr"]
        assert scope_a.require_case("H-A", "P-corr", "V-corr") == {
            "institute_id": "H-A",
            "patient_id": "P-corr",
            "visit_id": "V-corr",
        }
        for denied_scope in (scope_z, scope_old):
            ws_denied = catalog_mod.workstation(case_scope=denied_scope, qc_projection_loader=lambda _: {})
            assert ws_denied["records"] == []
            with pytest.raises(HTTPException) as exc:
                denied_scope.require_case("H-A", "P-corr", "V-corr")
            assert exc.value.status_code == 403

        # 同一时点冲突病例：DeptA / DeptB / DeptOld 全部不可见且单病例授权均 403
        for conflict_scope in (scope_a, scope_b, scope_old):
            ws_conf = catalog_mod.workstation(case_scope=conflict_scope, qc_projection_loader=lambda _: {})
            assert "P-tie" not in {row["patientId"] for row in ws_conf["records"]}
            with pytest.raises(HTTPException) as exc:
                conflict_scope.require_case("H-A", "P-tie", "V-tie")
            assert exc.value.status_code == 403
    finally:
        catalog_mod.catalog.cache_clear()
        cdm_engine.dispose()


def test_single_db_list_stats_detail_consistent_for_stale_frontpage_transfer_and_frontpageless_cases(
    dept_database, client: TestClient
) -> None:
    """单库模式下，首页仍记旧科但出院记录为新科的转科病例与无首页在院登记在 /list、/stats、/workstation 与详情口径完全一致。"""
    with dept_database() as session:
        cdm_conn = session.connection().execution_options(schema_translate_map={None: "cdm"})
        # 1) 首页仍写外科，出院文书写内科 -> 仅内科可见，外科在所有入口不可见
        cdm_conn.execute(
            MR.__table__.insert().values(
                institute_id="H-A",
                patient_id="P-stale-fp",
                visit_id="V-stale-fp",
                mr_no="MR-P-stale-fp",
                inpat_no="IN-P-stale-fp",
                name="旧首页转科患者",
                admission_dept_name="外科",
                discharge_dept_name="外科",
                attending_physician_sign="张医生",
                admission_datetime=datetime(2026, 2, 2, 8, 0),
                discharge_datetime=datetime(2026, 2, 7, 10, 0),
            )
        )
        cdm_conn.execute(
            DischargeRecord.__table__.insert().values(
                institute_id="H-A",
                patient_id="P-stale-fp",
                visit_id="V-stale-fp",
                document_id="DOC-stale-fp",
                dept_name="内科",
                discharge_time=datetime(2026, 2, 7, 10, 0),
                update_time=datetime(2026, 2, 7, 11, 0),
            )
        )
        # 2) 无首页在院登记（内科）
        session.execute(
            text(
                "INSERT INTO visit_index (institute_id, patient_id, visit_id) "
                "VALUES ('H-A', 'P-nofp', 'V-nofp')"
            )
        )
        cdm_conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H-A",
                patient_id="P-nofp",
                visit_id="V-nofp",
                mr_no="MR-P-nofp",
                inpat_no="IN-P-nofp",
                name="无首页在院患者",
                admission_dept_name="内科",
                admission_datetime=datetime(2026, 2, 8, 9, 0),
            )
        )
        cdm_conn.execute(
            HospitalizationStatusProjection.__table__.insert().values(
                institute_id="H-A",
                patient_id="P-nofp",
                visit_id="V-nofp",
                status="inpatient",
                source="test",
                verified_at=datetime(2026, 2, 8, 9, 0),
            )
        )
        session.commit()

    # 内科：原有 3 份 + P-stale-fp + P-nofp = 5 份，工作台 /list /stats 全部一致
    nk_ws = client.get("/api/medical-records/workstation", headers=_headers("dept-qc-nk"))
    nk_list = client.get("/api/medical-records/list", headers=_headers("dept-qc-nk"))
    nk_stats = client.get("/api/medical-records/stats", headers=_headers("dept-qc-nk"))
    assert nk_ws.status_code == 200 and nk_list.status_code == 200 and nk_stats.status_code == 200
    expected_nk = {"P-nk-1", "P-nk-2", "P-transfer", "P-stale-fp", "P-nofp"}
    assert {r["patientId"] for r in nk_ws.json()["records"]} == expected_nk
    assert {r["patient_id"] for r in nk_list.json()["items"]} == expected_nk
    assert nk_list.json()["total"] == 5
    assert nk_stats.json()["total_records"] == 5
    assert (
        client.get(
            "/api/medical-records/frontpage/H-A/P-stale-fp/V-stale-fp",
            headers=_headers("dept-qc-nk"),
        ).status_code
        == 200
    )

    # 外科：只有 P-wk-1（1 份），不含 P-stale-fp 和 P-nofp，且直访详情 403
    wk_ws = client.get("/api/medical-records/workstation", headers=_headers("dept-qc-wk"))
    wk_list = client.get("/api/medical-records/list", headers=_headers("dept-qc-wk"))
    wk_stats = client.get("/api/medical-records/stats", headers=_headers("dept-qc-wk"))
    assert [r["patientId"] for r in wk_ws.json()["records"]] == ["P-wk-1"]
    assert [r["patient_id"] for r in wk_list.json()["items"]] == ["P-wk-1"]
    assert wk_list.json()["total"] == 1
    assert wk_stats.json()["total_records"] == 1
    assert (
        client.get(
            "/api/medical-records/frontpage/H-A/P-stale-fp/V-stale-fp",
            headers=_headers("dept-qc-wk"),
        ).status_code
        == 403
    )


def test_legacy_record_id_collision_between_frontpage_and_registration_fails_closed(
    dept_database,
) -> None:
    """旧单号同时命中一份首页病例和另一份无首页登记时，不得把首页当唯一匹配放行。"""
    with dept_database() as session:
        session.execute(
            text(
                "INSERT INTO visit_index (institute_id, patient_id, visit_id) "
                "VALUES ('H-B', 'P-coll-reg', 'V-nk-2')"
            )
        )
        cdm_conn = session.connection().execution_options(schema_translate_map={None: "cdm"})
        cdm_conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H-B",
                patient_id="P-coll-reg",
                visit_id="V-nk-2",
                mr_no="MR-coll-reg",
                inpat_no="IN-coll-reg",
                name="同号无首页患者",
                admission_dept_name="内科",
                admission_datetime=datetime(2026, 2, 8, 9, 0),
            )
        )
        cdm_conn.execute(
            HospitalizationStatusProjection.__table__.insert().values(
                institute_id="H-B",
                patient_id="P-coll-reg",
                visit_id="V-nk-2",
                status="inpatient",
                source="test",
                verified_at=datetime(2026, 2, 8, 9, 0),
            )
        )
        session.commit()

    scope = policy.DepartmentCaseScope(institute_id="H-A", department="内科")
    with pytest.raises(HTTPException) as exc:
        policy.resolve_record_identity(scope, "V-nk-2", session_factory=dept_database)
    assert exc.value.status_code == 403
