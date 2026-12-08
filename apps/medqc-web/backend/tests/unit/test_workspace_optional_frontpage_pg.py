"""独立 CDM 合成验证：首页的供给及列权不决定普通病历的可读性。"""

import json
import os
from uuid import uuid4

import pytest
from tests.unit.test_latest_full_record_result import RULES, saved_jobs
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, literal, select, text
from sqlalchemy.engine import URL, make_url

from app.core.security import get_current_user
from app.database import clinical_connection as clinical
from app.routers import emr_render
from app.services import clinical_case_catalog as catalog


IDENTITY = {"institute_id": "SYN-I", "patient_id": "SYN-P", "visit_id": "SYN-V"}
CORE = "institute_id text, patient_id text, visit_id text"


@pytest.fixture(params=["no_row", "missing_table", "denied", "available"])
def cdm(request, monkeypatch):
    url = os.environ.get("PR8_DISPOSABLE_PG_URL")
    if not url:
        pytest.skip("需要专属合成 PG 运行器")
    target = make_url(url)
    assert (target.host, target.username, target.database) == ("127.0.0.1", "pr8_synthetic", "postgres")
    assert 55000 <= target.port <= 55999
    mode = request.param
    owner = create_engine(url)
    try:
        with owner.begin() as conn:
            conn.exec_driver_sql("DROP SCHEMA IF EXISTS cdm CASCADE")
            conn.exec_driver_sql("CREATE SCHEMA cdm")
            role = f"workspace_frontpage_{uuid4().hex}"
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA cdm TO {role}")
            for name, fields in {
                "inpat_registration": "admission_datetime timestamp, discharge_datetime timestamp",
                "admission_record": "admission_datetime timestamp, document_id text, record_content text, attending_physician_sign text",
                "discharge_record": "discharge_time timestamp, document_id text, record_content text",
                "diagnosis": "diagnosis_id text", "mr_surgery": "surgery_id text", "mr_cost": "total_cost text",
            }.items():
                conn.exec_driver_sql(f"CREATE TABLE cdm.{name} ({CORE}, {fields})")
                conn.exec_driver_sql(f"GRANT SELECT ON cdm.{name} TO {role}")
            conn.execute(text("INSERT INTO cdm.inpat_registration VALUES (:institute_id,:patient_id,:visit_id,'2026-11-11',NULL)"), IDENTITY)
            conn.execute(text("INSERT INTO cdm.admission_record VALUES (:institute_id,:patient_id,:visit_id,'2026-11-11','ADM','合成入院正文','合成医师')"), IDENTITY)
            conn.execute(text("INSERT INTO cdm.discharge_record VALUES (:institute_id,:patient_id,:visit_id,'2026-11-18','DIS','合成出院正文')"), IDENTITY)
            if mode != "missing_table":
                conn.exec_driver_sql(f"CREATE TABLE cdm.mr ({CORE}, discharge_datetime timestamp, document_id text, name text)")
                conn.exec_driver_sql("INSERT INTO cdm.mr VALUES ('SYN-I','ONLY-MR','ONLY-MR','2026-11-20','OTHER','仅有首页')")
                if mode != "no_row":
                    conn.execute(text("INSERT INTO cdm.mr VALUES (:institute_id,:patient_id,:visit_id,'2026-11-20','FRONT','合成首页')"), IDENTITY)
                conn.exec_driver_sql("INSERT INTO cdm.inpat_registration VALUES ('SYN-I','UNCERTAIN','UNCERTAIN','2026-11-11',NULL)")
                conn.exec_driver_sql("INSERT INTO cdm.mr VALUES ('SYN-I','UNCERTAIN','UNCERTAIN','2026-11-20','UNCONFIRMED','仅首页有出院日期')")
                if mode != "denied":
                    conn.exec_driver_sql(f"GRANT SELECT ON cdm.mr TO {role}")
        reader = create_engine(url, connect_args={"options": f"-c role={role} -c default_transaction_read_only=on"})
        monkeypatch.setattr(clinical, "get_engine", lambda: reader)
        monkeypatch.setattr(clinical, "configured", lambda: True)
        monkeypatch.setattr(clinical, "source_binding", lambda: "synthetic-only")
        monkeypatch.setenv("QC_DAILY_MATERIAL_ENABLED", "false")
        monkeypatch.setenv("QC_PRIMARY_FOUR_MATERIAL_ENABLED", "false")
        try:
            yield mode
        finally:
            reader.dispose()
    finally:
        catalog.catalog.cache_clear()
        owner.dispose()


def test_terminal_list_uses_clinical_identity_and_only_enriches_frontpage_presence(cdm):
    assert catalog.resolve_identity("SYN-V") == IDENTITY
    catalog_queries = []

    def track_catalog(_connection, _cursor, statement, *_):
        if "UNION ALL" in statement:
            catalog_queries.append(statement)

    engine = clinical.get_engine()
    event.listen(engine, "before_cursor_execute", track_catalog)
    try:
        response = catalog.workstation(hospital_status="discharged", qc_projection_loader=lambda _: {})
    finally:
        event.remove(engine, "before_cursor_execute", track_catalog)
    assert response["total"] == 1
    assert len(catalog_queries) == 2
    assert response["departments"] == [{"name": "未分科室", "total": 1, "warningCount": 0}]
    assert response["doctors"] == [{"name": "合成医师", "total": 1}]
    assert response["qc_summary"]["not_run_records"] == 1
    [record] = response["records"]
    assert (record["instituteId"], record["patientId"], record["id"]) == tuple(IDENTITY.values())
    assert json.loads(record["recordKey"]) == list(IDENTITY.values())
    assert record["dischargeDate"].startswith("2026-11-18")
    assert record["doctor"] == "合成医师"
    assert record.get("cdmFrontpageEmpty") is {"no_row": True, "available": False}.get(cdm)

    def load_summaries(refs):
        assert refs == [IDENTITY]
        return {tuple(IDENTITY.values()): {"status": "ready", "status_counts": {"non_compliant": 1}}}

    options = {"hospital_status": "discharged", "date_field": "discharge"}
    deferred = catalog.workstation(
        **options, qc_summary_mode="deferred",
        qc_projection_loader=lambda _: pytest.fail("列表不能等待质控摘要"),
    )
    assert deferred["records"][0]["recordKey"] == record["recordKey"]
    assert "qc_summary" not in deferred and "latest_qc_summary" not in deferred["records"][0]
    inline = catalog.workstation(**options, qc_projection_loader=load_summaries)
    summary = catalog.workstation(**options, qc_summary_mode="only", qc_projection_loader=load_summaries)
    assert summary == {
        "qc_summary": inline["qc_summary"],
        "records": [
            {key: inline["records"][0][key] for key in ("recordKey", "latest_qc_summary")}
        ],
    }


@pytest.mark.parametrize("cdm", ["available"], indirect=True)
def test_workstation_explicit_summary_keeps_visible_case_after_catalog_reorders(cdm, monkeypatch):
    from app.core import access_control
    from app.routers import medical_records
    from app.services import clinical_sources
    from app.services.doctor_case_scope import DoctorCaseScope

    second = ("SYN-I", "SECOND", "SYN-V")
    foreign = ("SYN-X", "SYN-P", "SYN-V")
    first = tuple(IDENTITY.values())
    keys = [json.dumps(identity, separators=(",", ":")) for identity in (first, second, foreign)]
    owner = create_engine(os.environ["PR8_DISPOSABLE_PG_URL"])
    try:
        with owner.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE cdm.admission_record ADD COLUMN last_modified_datetime timestamp")
            for identity in (second, foreign):
                connection.execute(text("""
                    INSERT INTO cdm.admission_record
                    (institute_id, patient_id, visit_id, admission_datetime, attending_physician_sign)
                    VALUES (:institute, :patient, :visit, '2026-11-10', '合成医师')
                """), dict(zip(("institute", "patient", "visit"), identity)))
        monkeypatch.setattr(clinical_sources, "configuration", lambda: clinical_sources.SourceSettings())
        monkeypatch.setattr(clinical_sources, "snapshot", lambda *_: {"id": "independent_cdm"})
        monkeypatch.setattr(access_control, "resolve_current_user_from_token",
                            lambda _: {"id": "synthetic", "roles": ["doctor"]})
        from app.services import doctor_case_scope
        from app.services.medical_records import query_service

        scope = DoctorCaseScope("SYN-I", "内科", "合成医师", (first, second))
        monkeypatch.setattr(doctor_case_scope, "resolve_doctor_case_scope", lambda _: scope)

        def load_summaries(refs, **_kwargs):
            assert {tuple(ref.values()) for ref in refs} == {first, second}
            return {
                first: {"status": "ready", "total_rule_count": 1, "status_counts": {"data_gap": 1}},
                second: {"status": "ready", "total_rule_count": 2, "status_counts": {"data_gap": 2}},
                foreign: {"status": "ready", "total_rule_count": 9, "status_counts": {"data_gap": 9}},
            }

        monkeypatch.setattr(query_service, "_load_latest_luxian_0609_qc_summaries", load_summaries)
        app = FastAPI(dependencies=[Depends(access_control.enforce_default_auth)])
        app.include_router(medical_records.router)
        url = "/api/medical-records/workstation"
        headers = {"Authorization": "Bearer synthetic"}
        params = {"source_id": "independent_cdm", "doctor": "合成医师"}
        with TestClient(app) as client:
            visible = client.get(url, headers=headers, params={
                **params, "page_size": 1, "qc_summary_mode": "deferred",
            })
            assert visible.status_code == 200
            assert visible.json()["records"][0]["recordKey"] == keys[0]
            with owner.begin() as connection:
                connection.exec_driver_sql("""
                    UPDATE cdm.admission_record SET last_modified_datetime = '2026-11-21'
                    WHERE patient_id = 'SECOND'
                """)
            repeated_page = client.get(url, headers=headers, params={
                **params, "page_size": 1, "qc_summary_mode": "only",
            })
            assert repeated_page.status_code == 200
            assert repeated_page.json()["records"][0]["recordKey"] == keys[1]
            statements = []

            def track_catalog(_connection, _cursor, statement, *_):
                if "UNION ALL" in statement:
                    statements.append(statement)

            engine = clinical.get_engine()
            event.listen(engine, "before_cursor_execute", track_catalog)
            try:
                summary = client.post(url + "/qc-summary", headers=headers, params=params,
                                      json={"record_keys": [keys[0], keys[2]]})
            finally:
                event.remove(engine, "before_cursor_execute", track_catalog)
            assert summary.status_code == 200
            assert summary.json()["qc_summary"] == repeated_page.json()["qc_summary"]
            assert summary.json()["qc_summary"]["status_counts"] == {"data_gap": 3}
            assert [record["recordKey"] for record in summary.json()["records"]] == keys[:1]
            assert summary.json()["records"][0]["latest_qc_summary"]["status_counts"] == {"data_gap": 1}
            assert len(statements) == 1 and "ORDER BY" not in statements[0]
    finally:
        owner.dispose()


def test_current_documents_open_with_optional_frontpage(cdm):
    app = FastAPI()
    app.include_router(emr_render.router)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "synthetic",
        "roles": ["qc_manager"],
        "institute_id": IDENTITY["institute_id"],
    }
    with TestClient(app) as client:
        response = client.get("/api/v1/emr/SYN-V/documents", params={**IDENTITY, "source_view": "current", "view": "full"})
    assert response.status_code == 200
    docs = {doc["doc_type"]: doc for doc in response.json()["data"]["documents"]}
    assert "合成入院正文" in docs["admission_record"]["content"]
    assert "合成出院正文" in docs["discharge_record"]["content"]
    assert ("mr" in docs) is (cdm == "available")
    if cdm == "available":
        assert "合成首页" in docs["mr"]["content"]


@pytest.mark.parametrize("cdm", ["available"], indirect=True)
@pytest.mark.parametrize(("date_field", "hospital_status", "expected_total"), [
    ("visit", "all", 2),
    ("admission", "inpatient", 0),
    ("discharge", "discharged", 1),
])
def test_postgres_workstation_list_with_date_range(cdm, date_field, hospital_status, expected_total):
    result = catalog.workstation(
        date_field=date_field, hospital_status=hospital_status,
        start_date="2026-11-01", end_date="2026-11-30", page_size=15,
        qc_summary_mode="deferred",
    )
    assert result["total"] == len(result["records"]) == expected_total


@pytest.mark.parametrize("cdm", ["available"], indirect=True)
def test_postgres_catalog_calendar_with_bound_dates(cdm):
    with clinical.get_engine().connect() as connection:
        for raw, expected in (
            ("1900-02-29", None), ("2000-02-29", "2000-02-29"),
            ("2024-02-29", "2024-02-29"), ("2026-02-29", None),
            ("2024-02-29T18:00:00Z", "2024-03-01"),
        ):
            day, timestamp = connection.execute(select(
                catalog._ShanghaiISODate(literal(raw)),
                catalog._ShanghaiISOTimestamp(literal(raw)),
            )).one()
            assert day == expected
            assert (timestamp[:10] if timestamp is not None else None) == expected


@pytest.fixture
def ordinary_owner_app(cdm, monkeypatch, saved_jobs):
    """仅用一次性库与受限 CDM 角色，登录、机构解析、目录和正文走真实业务路径。"""
    from datetime import date
    from sqlalchemy.orm import sessionmaker
    from app.core import access_control, clinical_defaults
    from app.core.security import get_password_hash
    from app.database import connection
    from app.database.models.v36_reports import SysUser
    from app.routers import auth, medical_records
    from app.services import auth_store, clinical_sources
    from app.services.cdm_publication_evidence import target_hash
    from app.services import custom_qc_workspace_service as workspace

    service, save_result, business, jobs = saved_jobs
    SysUser.__table__.create(business)
    factory = sessionmaker(bind=business)
    key = ("机构号", "SYN-P", "SYN-V")
    other = ("SYN-FOREIGN", key[1], key[2])
    unknown = ("机构号", "SYN-UNKNOWN", key[2])
    monkeypatch.setenv("MEDQC_CLINICAL_SOURCE_MODE", "fixed_donghua_cdm")
    for name in ("MEDQC_HOSPITAL_NAME","MEDQC_SAVED_RESULT_CASE_INSTITUTE","MEDQC_SAVED_RESULT_SOURCE_EPOCH","MEDQC_SAVED_RESULT_SOURCE_BINDING"):
        monkeypatch.delenv(name, raising=False)
    hospital = clinical_defaults.get_clinical_defaults().hospital_name
    with factory.begin() as session:
        session.add(SysUser(id="synthetic-owner", username="synthetic-owner", email="owner@example.com",
                            password_hash=get_password_hash("synthetic-owner-password"), display_name="合成质控员",
                            institute_id=hospital, role="qc_manager", is_active=True))
        session.add(SysUser(id="synthetic-foreign", username="synthetic-foreign", email="foreign@example.com",
                            password_hash=get_password_hash("synthetic-foreign-password"), display_name="合成外院账号",
                            institute_id=other[0], role="qc_manager", is_active=True))
    monkeypatch.setattr(connection, "SessionLocal", factory)
    monkeypatch.setattr(auth_store, "SessionLocal", factory)
    owner = create_engine(os.environ["PR8_DISPOSABLE_PG_URL"])
    url = clinical.get_engine().url
    binding = clinical.build_source_binding(url.host, url.port, url.database, url.username)
    monkeypatch.setattr(clinical_defaults, "_LEGACY_RESULT_BINDING", binding)
    assert clinical_defaults.ordinary_donghua_owner() is not None, clinical_defaults.get_clinical_defaults()
    epoch = clinical_defaults.get_clinical_defaults().saved_result_epoch
    monkeypatch.setattr(clinical_sources, "configuration", lambda: clinical_sources.SourceSettings())
    source = {"id": "independent_cdm", "binding": binding, "version": 1, "name": "合成来源",
              "url": URL.create(url.drivername, username=url.username, host=url.host, port=url.port, database=url.database).render_as_string()}
    monkeypatch.setattr(clinical_sources, "snapshot", lambda *_args, **_kwargs: source)
    with clinical.get_engine().connect() as reader:
        role = reader.exec_driver_sql("select current_user").scalar_one()
    assert role.startswith("workspace_frontpage_") and role.isidentifier()
    with owner.begin() as db:
        db.exec_driver_sql("CREATE SCHEMA sync_delivery")
        db.exec_driver_sql("CREATE TABLE sync_delivery.receipt(interface_name text, target_key_hash text, source_epoch uuid, activation int, mapping_hash text, generation bigint)")
        db.exec_driver_sql("CREATE TABLE sync_delivery.contract(interface_name text, source_epoch uuid, activation int, mapping_hash text)")
        db.exec_driver_sql(f"GRANT USAGE ON SCHEMA sync_delivery TO {role}")
        db.exec_driver_sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA sync_delivery TO {role}")
        for table in ("admission_record", "discharge_record", "inpat_registration"):
            db.execute(text(f"UPDATE cdm.{table} SET institute_id=:inst"), {"inst": key[0]})
        for table, field in (("admission_record","admission_datetime"), ("discharge_record","discharge_time"),
                             ("inpat_registration","admission_datetime")):
            db.execute(text(f"UPDATE cdm.{table} SET {field}=:today"), {"today": date.today()})
        for inst, patient, visit in (other, unknown):
            db.execute(text("INSERT INTO cdm.admission_record(institute_id,patient_id,visit_id,admission_datetime,document_id,record_content) VALUES (:i,:p,:v,CURRENT_DATE,'ADM','不可展示')"),
                       {"i": inst, "p": patient, "v": visit})
        db.execute(text("INSERT INTO sync_delivery.contract VALUES ('web.admission_record',:epoch,1,'mapping')"), {"epoch": epoch})
        for identity in (key, other):
            db.execute(text("INSERT INTO sync_delivery.receipt VALUES ('web.admission_record',:digest,:epoch,1,'mapping',1)"),
                       {"epoch": epoch, "digest": target_hash(dict(zip(catalog.KEYS, identity)))})
    # 用真实合成任务和信封验证摘要投影，外院病例刻意与本院使用同一就诊号。
    for hour, identity in enumerate((key, other, unknown), start=1):
        row = save_result(f"synthetic-owner-{hour}", hour, RULES, identity=dict(zip(catalog.KEYS, identity)))
        filters = json.loads(row["filters_json"])
        filters[clinical_sources.TASK_KEY] = source
        with business.begin() as db:
            db.execute(jobs.update().where(jobs.c.id == row["id"]).values(filters_json=json.dumps(filters, ensure_ascii=False)))
    monkeypatch.setattr(workspace, "_batch_jobs_table", lambda **_: jobs)
    monkeypatch.setattr(workspace, "_record_result_envelopes_table", lambda: service._record_result_envelope_table)
    app = FastAPI(dependencies=[Depends(access_control.enforce_default_auth), Depends(clinical_sources.bind_request)])
    for router in (auth.router, medical_records.router, emr_render.router):
        app.include_router(router)
    try:
        yield app, key, other, unknown, owner, source
    finally:
        with owner.begin() as db:
            db.exec_driver_sql("DROP SCHEMA sync_delivery CASCADE")
        owner.dispose()


@pytest.mark.parametrize("cdm", ["missing_table"], indirect=True)
def test_ordinary_workstation_and_documents_prove_owner(ordinary_owner_app):
    from app.services.case_identity import CaseRef
    app, home, foreign, unknown, owner, source = ordinary_owner_app
    with TestClient(app) as client:
        login = client.post("/api/v1/auth/login", json={"account":"synthetic-owner", "password":"synthetic-owner-password"})
        assert login.status_code == 200, login.text
        client.headers["Authorization"] = "Bearer " + login.json()["data"]["access_token"]
        url = "/api/medical-records/workstation"
        keys = [CaseRef(*identity).as_key() for identity in (home, foreign, unknown)]
        def visible(field="visit", status="all"):
            page = client.get(url, params={"date_field":field,"hospital_status":status,"qc_summary_mode":"deferred"})
            assert page.status_code == 200, page.text
            return [r["recordKey"] for r in page.json()["records"]]
        assert visible() == visible("discharge","discharged") == keys[:1]
        assert visible("admission","inpatient") == []
        summary = client.post(url + "/qc-summary", json={"record_keys":keys, "include_totals": False})
        assert summary.status_code == 200, summary.text
        assert [r["recordKey"] for r in summary.json()["records"]] == keys[:1]
        projection = summary.json()["records"][0]["latest_qc_summary"]
        assert projection["status"] == "ready", projection
        def emr(identity, route, source_view="current"):
            params = dict(zip(catalog.KEYS, identity), source_view=source_view, doc_type="admission_record", doc_id="ADM")
            return client.get(f"/api/v1/emr/{identity[2]}/{route}", params=params)
        directory = emr(home, "documents")
        assert directory.status_code == 200, directory.text
        assert any(doc.get("doc_type") == "admission_record" for doc in directory.json()["data"]["documents"])
        body = emr(home, "render")
        assert body.status_code == 200, body.text
        assert "合成入院正文" in body.json()["data"]["content"]
        for identity in (foreign, unknown):
            assert emr(identity, "documents").status_code == emr(identity,"render").status_code == 403
        assert emr(home,"documents","saved").status_code == 403
        home_token = client.headers["Authorization"]
        foreign_login = client.post("/api/v1/auth/login", json={"account":"synthetic-foreign","password":"synthetic-foreign-password"})
        assert foreign_login.status_code == 200
        client.headers["Authorization"] = "Bearer " + foreign_login.json()["data"]["access_token"]
        assert visible() == [keys[1]]
        assert emr(foreign, "render").status_code == 200
        assert emr(home, "render").status_code == emr(unknown, "documents").status_code == 403
        client.headers["Authorization"] = home_token
        # 同一可核验住院移去出院事实后仍可浏览，但未知状态不进入运行列表。
        with owner.begin() as db:
            db.execute(text("DELETE FROM cdm.discharge_record WHERE institute_id=:i AND patient_id=:p AND visit_id=:v"),
                       dict(zip(("i", "p", "v"), home)))
        assert visible("admission", "unknown") == keys[:1]
        assert visible("admission", "inpatient") == []
        original_binding = source["binding"]
        source["binding"] = "other-source"
        assert visible() == [] and emr(home,"render").status_code == 403
        with owner.begin() as db:
            db.exec_driver_sql("UPDATE sync_delivery.contract SET activation=2")
        source["binding"] = original_binding
        assert visible() == [] and emr(home,"render").status_code == 403

@pytest.mark.parametrize("cdm", ["missing_table"], indirect=True)
def test_ordinary_batch_creation_with_receipt_and_authenticated_account(ordinary_owner_app, monkeypatch):
    from sqlalchemy import inspect
    from app.routers import qc_sichuan
    from app.services.case_identity import CaseRef
    from app.services.custom_qc_workspace_service import CustomQCWorkspaceService
    from app.services.qc_workspace import record_repository as repo
    from tests.unit.test_qc_sichuan_batch_throughput import _ServiceStub, _WorkspaceStub, _luxian_native_settings

    app, home, foreign, unknown, owner, source = ordinary_owner_app
    # 普通浏览夹具仅含目录字段；这里补任务仓库实际读取的 ORM 列，仍使用原只读角色。
    with owner.begin() as db:
        for model in (repo.InpatRegistration, repo.AdmissionRecord, repo.DischargeRecord):
            table = model.__table__
            existing = {c["name"] for c in inspect(db).get_columns(table.name, schema="cdm")}
            for column in table.c:
                if column.name not in existing:
                    db.exec_driver_sql(f'ALTER TABLE cdm."{table.name}" ADD COLUMN "{column.name}" '
                                       + column.type.compile(dialect=db.dialect))
    workspace = _WorkspaceStub()
    workspace.collect_records_for_admission = object.__new__(CustomQCWorkspaceService).collect_records_for_admission
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)
    monkeypatch.setattr(qc_sichuan, "get_settings", _luxian_native_settings)
    monkeypatch.setattr(qc_sichuan, "submit_detached_task", lambda *args: None)
    # 隔离许可与执行替身，保留真实登录、创建角色、持久账号、回执、候选 SQL 和场景判断。
    app.include_router(qc_sichuan.router)
    app.dependency_overrides[qc_sichuan.require_product_activation] = get_current_user
    app.dependency_overrides[qc_sichuan.get_qc_service] = lambda: _ServiceStub()
    with TestClient(app) as client:
        login = client.post("/api/v1/auth/login", json={"account":"synthetic-owner", "password":"synthetic-owner-password"})
        client.headers["Authorization"] = "Bearer " + login.json()["data"]["access_token"]
        def submit(*identities):
            workspace.created_job = None
            return client.post("/api/v1/qc/sichuan/workspace/batch-jobs", json={
                "rule_set_key": qc_sichuan.LUXIAN_0609_RULE_SET_KEY, "scope": "final",
                "record_refs": [dict(zip(catalog.KEYS, key)) for key in identities]})
        for targets in ((home,), ()):
            result = submit(*targets)
            assert result.status_code == 200, result.text
            assert list(workspace.created_job["record_refs"]) == [CaseRef(*home)]
        for invalid in (foreign, unknown):
            assert submit(home, invalid).status_code == 403
            assert workspace.created_job is None
        bound = source["binding"]
        source["binding"] = "synthetic-other-source"
        assert submit(home).status_code == 403 and workspace.created_job is None
        source["binding"] = bound
        with owner.begin() as db:
            db.exec_driver_sql("UPDATE sync_delivery.contract SET activation=2")
        assert submit(home).status_code == 403 and workspace.created_job is None


@pytest.mark.parametrize("cdm", ["missing_table"], indirect=True)
def test_ordinary_owner_pool_overview_and_qc_detail_full_chain(
    ordinary_owner_app, saved_jobs, monkeypatch,
):
    """隔离 PG 全链验收：本院账号 -> 病历池 -> 首页累计与周期统计 -> 联审详情（含撤回执、外院与历史来源不符反例）。"""
    from datetime import datetime, timezone
    from app.core import clinical_defaults
    from app.database import connection
    from app.routers import records as records_router, workstation as workstation_router
    from app.services import case_material_snapshot, clinical_sources
    from app.services import custom_qc_workspace_service as workspace_mod
    from app.services.case_identity import CaseRef
    from app.services.cdm_publication_evidence import target_hash
    from app.services.workstation.worklist_service import WorkstationAggregationService

    app, home, foreign, unknown, owner, source = ordinary_owner_app
    service, _save_result, business, jobs = saved_jobs
    epoch = clinical_defaults.get_clinical_defaults().saved_result_epoch
    home_digest = target_hash(dict(zip(catalog.KEYS, home)))

    # 预置第 4 份带重跑（2 次已完成任务）的占位机构病例（先不给回执，确保后续补回执时业务库水位完全不变）。
    home_later = (home[0], "SYN-P-LATER", "SYN-V-LATER")
    home_later_digest = target_hash(dict(zip(catalog.KEYS, home_later)))
    with owner.begin() as db:
        db.execute(
            text(
                "INSERT INTO cdm.admission_record(institute_id,patient_id,visit_id,admission_datetime,document_id,record_content) "
                "VALUES (:i,:p,:v,CURRENT_DATE,'ADM-LATER','合成补回执病例正文')"
            ),
            {"i": home_later[0], "p": home_later[1], "v": home_later[2]},
        )
    for idx, hour in enumerate((4, 5), start=1):
        later_row = _save_result(
            f"synthetic-owner-later-{idx}",
            hour,
            RULES,
            identity=dict(zip(catalog.KEYS, home_later)),
        )
        later_filters = json.loads(later_row["filters_json"])
        later_filters[clinical_sources.TASK_KEY] = source
        with business.begin() as db:
            db.execute(
                jobs.update()
                .where(jobs.c.id == later_row["id"])
                .values(filters_json=json.dumps(later_filters, ensure_ascii=False))
            )

    # 将全部合成已完成任务时间戳设为当前 UTC，确保首页周期统计（近 7 天）能够命中；
    # 重跑用例的两轮任务错开 5 分钟，避免同秒时间戳歧义。
    from datetime import timedelta

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    with business.begin() as db:
        db.execute(jobs.update().values(finished_at=now_utc, created_at=now_utc))
        db.execute(
            jobs.update()
            .where(jobs.c.id == "synthetic-owner-later-1")
            .values(
                finished_at=now_utc - timedelta(minutes=5),
                created_at=now_utc - timedelta(minutes=5),
            )
        )

    # 准备真实冻结材料快照供 saved_result_access.require_donghua_frozen_result 核验。
    snapshot_binding = {"value": source["binding"]}

    def _load_frozen(job_id: str, identity: tuple):
        if job_id != "synthetic-owner-1" or tuple(identity) != home:
            return None
        return {
            "schema": "cdm",
            "binding": snapshot_binding["value"],
            "identity": list(home),
            "automatic_material": {
                "publication": {
                    "status": "metadata_available",
                    "rows": {
                        "admission_record": [
                            {
                                "status": "receipt_verified",
                                "target_key_hash": home_digest,
                                "receipt": {
                                    "target_key_hash": home_digest,
                                    "source_epoch": epoch,
                                },
                                "operation": {
                                    "source_epoch": epoch,
                                    "interface_name": "web.admission_record",
                                },
                            }
                        ],
                        "discharge_record": [],
                    },
                }
            },
        }

    monkeypatch.setattr(case_material_snapshot, "load", _load_frozen)

    monkeypatch.setattr(
        clinical_sources,
        "configuration",
        lambda: clinical_sources.SourceSettings(cdm=clinical_sources.CDMProfile(enabled=True)),
    )
    agg_service = WorkstationAggregationService(session_factory=connection.SessionLocal)
    agg_service._custom_qc_workspace_service = service
    monkeypatch.setattr(workstation_router, "default_workstation_aggregation_service", agg_service)
    monkeypatch.setattr(workspace_mod, "CustomQCWorkspaceService", lambda *a, **kw: service)
    monkeypatch.setattr(records_router, "SessionLocal", records_router._INITIAL_SESSION_LOCAL)

    app.include_router(workstation_router.router)
    app.include_router(records_router.router)

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"account": "synthetic-owner", "password": "synthetic-owner-password"},
        )
        assert login.status_code == 200, login.text
        home_token = "Bearer " + login.json()["data"]["access_token"]
        client.headers["Authorization"] = home_token

        home_key = CaseRef(*home).as_key()
        foreign_key = CaseRef(*foreign).as_key()

        # 1) 有本院回执与匹配历史来源证明：病历池、首页累计、首页周期统计、联审详情全链通过。
        pool_resp = client.get(
            "/api/medical-records/workstation",
            params={"date_field": "visit", "hospital_status": "all", "qc_summary_mode": "deferred"},
        )
        assert pool_resp.status_code == 200, pool_resp.text
        assert [r["recordKey"] for r in pool_resp.json()["records"]] == [home_key]

        overview_resp = client.get("/api/v1/workstation/qc-home")
        assert overview_resp.status_code == 200, overview_resp.text
        overview_data = overview_resp.json()["data"]["clinical_qc"]
        assert overview_data["kpis"]["records_total"] == 1
        assert overview_data["kpis"]["qc_completed_total"] == 1
        assert overview_data["canonical_status_counts"] == {"compliant": len(RULES)}
        # 显式验证首页响应过滤层不会误杀有回执的占位机构 priority_items，同时仍拦截外院与无回执项。
        from app.services.ordinary_case_owner import ordinary_scope_for_actor
        with clinical.selected(source):
            home_scope = ordinary_scope_for_actor({"id": "synthetic-owner"}, clinical_defaults.get_clinical_defaults().hospital_name)
            assert home_scope is not None
            filtered_home = workstation_router._filter_home_payload(
                {
                    "clinical_qc": {
                        "priority_items": [
                            dict(zip(catalog.KEYS, home)),
                            dict(zip(catalog.KEYS, foreign)),
                            dict(zip(catalog.KEYS, unknown)),
                        ]
                    }
                },
                home_scope.institute_id,
                case_scope=home_scope,
            )
            assert filtered_home["clinical_qc"]["priority_items"] == [dict(zip(catalog.KEYS, home))]

        period_resp = client.get("/api/v1/workstation/qc-home/period-stats", params={"period": "last_7d"})
        assert period_resp.status_code == 200, period_resp.text
        period_kpis = period_resp.json()["data"]["kpis"]
        assert period_kpis["qc_record_total"] == 1
        assert period_kpis["qc_completed_total"] == 1
        assert period_kpis["completed_event_total"] == 1

        # 完整分析与首页累计/周期统计口径一致（同账号、同病例）。
        analytics_resp = client.get("/api/v1/workstation/analytics/luxian-0609")
        assert analytics_resp.status_code == 200, analytics_resp.text
        analytics_kpis = analytics_resp.json()["data"]["kpis"]
        assert analytics_kpis["distinct_record_total"] == 1
        assert analytics_kpis["completed_event_total"] == 1

        # 1.5) P2 回归：先预热首页周期统计与完整分析缓存后，仅补入第 2 份带重跑病例的投递回执
        # （业务库水位完全不变），两处统计均应立即升至 2 份病例 / 3 份次，撤回后立即回落至 1 / 1。
        with owner.begin() as db:
            db.execute(
                text("INSERT INTO sync_delivery.receipt VALUES ('web.admission_record',:digest,:epoch,1,'mapping',1)"),
                {"epoch": epoch, "digest": home_later_digest},
            )
        after_grant_period = client.get(
            "/api/v1/workstation/qc-home/period-stats", params={"period": "last_7d"}
        )
        assert after_grant_period.status_code == 200, after_grant_period.text
        grant_period_kpis = after_grant_period.json()["data"]["kpis"]
        assert grant_period_kpis["qc_record_total"] == 2
        assert grant_period_kpis["qc_completed_total"] == 2
        assert grant_period_kpis["completed_event_total"] == 3

        after_grant_analytics = client.get("/api/v1/workstation/analytics/luxian-0609")
        assert after_grant_analytics.status_code == 200, after_grant_analytics.text
        grant_analytics_kpis = after_grant_analytics.json()["data"]["kpis"]
        assert grant_analytics_kpis["distinct_record_total"] == 2
        assert grant_analytics_kpis["completed_event_total"] == 3

        with owner.begin() as db:
            db.execute(
                text("DELETE FROM sync_delivery.receipt WHERE target_key_hash = :digest"),
                {"digest": home_later_digest},
            )
        after_drop_period = client.get(
            "/api/v1/workstation/qc-home/period-stats", params={"period": "last_7d"}
        ).json()["data"]["kpis"]
        assert after_drop_period["qc_completed_total"] == 1
        assert after_drop_period["completed_event_total"] == 1

        def qc_detail(identity: tuple[str, str, str]):
            return client.get(
                f"/api/v1/records/{identity[2]}/qc-detail",
                params=dict(zip(catalog.KEYS, identity)),
            )

        detail_ok = qc_detail(home)
        assert detail_ok.status_code == 200, detail_ok.text
        detail_data = detail_ok.json()["data"]
        assert detail_data["review_result_state"] == "ready"
        assert len(detail_data["review_items"]) == len(RULES)

        # 2) 外院和归属不明病例在联审详情中被严格拒绝。
        assert qc_detail(foreign).status_code == 403
        assert qc_detail(unknown).status_code == 403

        # 3) 当前回执有效，但历史结果来源不符（冻结快照 binding 漂移 / 非 independent_cdm 来源）时联审拒绝。
        snapshot_binding["value"] = "synthetic-drifted-binding"
        assert qc_detail(home).status_code == 403
        snapshot_binding["value"] = source["binding"]
        assert qc_detail(home).status_code == 200

        with business.begin() as db:
            row = db.execute(select(jobs.c.filters_json).where(jobs.c.id == "synthetic-owner-1")).one()
            orig_filters = row[0]
            bad_filters = json.loads(orig_filters)
            bad_filters[clinical_sources.TASK_KEY] = clinical_sources.legacy_snapshot()
            db.execute(
                jobs.update()
                .where(jobs.c.id == "synthetic-owner-1")
                .values(filters_json=json.dumps(bad_filters, ensure_ascii=False))
            )
        assert qc_detail(home).status_code == 403
        with business.begin() as db:
            db.execute(
                jobs.update()
                .where(jobs.c.id == "synthetic-owner-1")
                .values(filters_json=orig_filters)
            )
        assert qc_detail(home).status_code == 200

        # 4) 外院账号仅统计自身病历，不能看到或联审本院「机构号」病历。
        foreign_login = client.post(
            "/api/v1/auth/login",
            json={"account": "synthetic-foreign", "password": "synthetic-foreign-password"},
        )
        assert foreign_login.status_code == 200, foreign_login.text
        client.headers["Authorization"] = "Bearer " + foreign_login.json()["data"]["access_token"]
        f_pool = client.get(
            "/api/medical-records/workstation",
            params={"date_field": "visit", "hospital_status": "all", "qc_summary_mode": "deferred"},
        )
        assert [r["recordKey"] for r in f_pool.json()["records"]] == [foreign_key]
        f_overview = client.get("/api/v1/workstation/qc-home").json()["data"]["clinical_qc"]
        assert f_overview["kpis"]["records_total"] == 1
        assert f_overview["kpis"]["qc_completed_total"] == 1
        f_period = client.get("/api/v1/workstation/qc-home/period-stats", params={"period": "last_7d"}).json()["data"]
        assert f_period["kpis"]["qc_record_total"] == 1
        assert f_period["kpis"]["completed_event_total"] == 1
        f_analytics = client.get("/api/v1/workstation/analytics/luxian-0609").json()["data"]
        assert f_analytics["kpis"]["distinct_record_total"] == 1
        assert f_analytics["kpis"]["completed_event_total"] == 1
        assert qc_detail(home).status_code == 403

        # 4.5) 仅有出院记录且具备 web.discharge_record 回执的本院占位键病例仍可通过联审详情，
        # 同就诊号外院仅出院病例严格拒绝。
        client.headers["Authorization"] = home_token
        discharge_only = (home[0], "SYN-P-DC-ONLY", "SYN-V-DC-ONLY")
        discharge_foreign = ("SYN-OTHER-INST", "SYN-P-DC-FOREIGN", "SYN-V-DC-ONLY")
        discharge_digest = target_hash(dict(zip(catalog.KEYS, discharge_only)))
        with owner.begin() as db:
            db.execute(
                text(
                    "INSERT INTO cdm.discharge_record(institute_id,patient_id,visit_id,discharge_time,document_id,record_content) "
                    "VALUES (:i1,:p1,:v1,CURRENT_DATE,'DIS-ONLY','合成仅出院正文'), "
                    "(:i2,:p2,:v2,CURRENT_DATE,'DIS-FOREIGN','合成外院仅出院正文')"
                ),
                {
                    "i1": discharge_only[0], "p1": discharge_only[1], "v1": discharge_only[2],
                    "i2": discharge_foreign[0], "p2": discharge_foreign[1], "v2": discharge_foreign[2],
                },
            )
            db.execute(
                text("INSERT INTO sync_delivery.contract VALUES ('web.discharge_record',:epoch,1,'mapping')"),
                {"epoch": epoch},
            )
            db.execute(
                text("INSERT INTO sync_delivery.receipt VALUES ('web.discharge_record',:digest,:epoch,1,'mapping',1)"),
                {"epoch": epoch, "digest": discharge_digest},
            )
        dc_only_resp = qc_detail(discharge_only)
        assert dc_only_resp.status_code == 200, dc_only_resp.text
        dc_only_data = dc_only_resp.json()["data"]
        assert dc_only_data["review_items"] == []
        assert dc_only_data["review_result_state"] == "not_found"
        assert qc_detail(discharge_foreign).status_code == 403

        # 4.6) P1 真实 PG 回归：全局管理账号在独立 CDM 下按完整三键打开无结果病例 A，
        # 即使业务库存在同就诊号旧来源病例 B 的已完成批任务，也不能串读 B 的任何内容。
        from app.core.security import get_password_hash
        from app.database.models.v36_reports import SysUser

        leak_marker = "SYNTHETIC_LEGACY_CASE_B_MARKER"
        with connection.SessionLocal.begin() as s:
            s.add(
                SysUser(
                    id="synthetic-global",
                    username="synthetic-global",
                    email="global@example.com",
                    password_hash=get_password_hash("synthetic-global-password"),
                    display_name="合成全局管理员",
                    institute_id=None,
                    role="sync_admin",
                    is_active=True,
                )
            )
        legacy_row = _save_result(
            "synthetic-legacy-collision",
            9,
            RULES,
            identity={"institute_id": "LEGACY-H", "patient_id": "LEGACY-P-B", "visit_id": discharge_only[2]},
        )
        legacy_filters = json.loads(legacy_row["filters_json"])
        legacy_filters[clinical_sources.TASK_KEY] = clinical_sources.legacy_snapshot()
        with business.begin() as db:
            db.execute(
                jobs.update()
                .where(jobs.c.id == legacy_row["id"])
                .values(
                    draft_id="workspace_batch_v1",
                    filters_json=json.dumps(legacy_filters, ensure_ascii=False),
                    items_json=json.dumps(
                        [
                            {
                                "record_id": discharge_only[2],
                                "visit_id": discharge_only[2],
                                "rule_code": "LEGACY-R1",
                                "rule_name": leak_marker,
                                "findings": leak_marker,
                                "status": "non_compliant",
                            }
                        ],
                        ensure_ascii=False,
                    ),
                )
            )
        global_login = client.post(
            "/api/v1/auth/login",
            json={"account": "synthetic-global", "password": "synthetic-global-password"},
        )
        assert global_login.status_code == 200, global_login.text
        client.headers["Authorization"] = "Bearer " + global_login.json()["data"]["access_token"]
        global_resp = qc_detail(discharge_only)
        assert global_resp.status_code == 200, global_resp.text
        assert leak_marker not in global_resp.text
        global_data = global_resp.json()["data"]
        assert global_data["review_items"] == []
        assert global_data["review_job"] is None
        assert global_data["review_result_state"] == "not_found"
        client.headers["Authorization"] = home_token

        # 5) 撤掉本院回执后，病历池、首页累计、首页周期统计、完整分析、联审详情全部排除/拒绝。
        with owner.begin() as db:
            db.execute(
                text("DELETE FROM sync_delivery.receipt WHERE target_key_hash IN (:d1, :d2)"),
                {"d1": home_digest, "d2": discharge_digest},
            )
        assert client.get(
            "/api/medical-records/workstation",
            params={"date_field": "visit", "hospital_status": "all", "qc_summary_mode": "deferred"},
        ).json()["records"] == []
        revoked_overview = client.get("/api/v1/workstation/qc-home").json()["data"]["clinical_qc"]
        assert revoked_overview["kpis"]["records_total"] == 0
        assert revoked_overview["kpis"]["qc_completed_total"] == 0
        assert revoked_overview["priority_items"] == []
        revoked_period = client.get("/api/v1/workstation/qc-home/period-stats", params={"period": "last_7d"}).json()["data"]
        assert revoked_period["kpis"]["qc_record_total"] == 0
        assert revoked_period["kpis"]["completed_event_total"] == 0
        revoked_analytics = client.get("/api/v1/workstation/analytics/luxian-0609").json()["data"]
        assert revoked_analytics["kpis"]["distinct_record_total"] == 0
        assert revoked_analytics["kpis"]["completed_event_total"] == 0
        assert qc_detail(home).status_code == 403
        assert qc_detail(discharge_only).status_code == 403


@pytest.mark.parametrize("cdm", ["missing_table"], indirect=True)
def test_record_reviews_current_ordinary_cdm_owner_pg(ordinary_owner_app, saved_jobs, monkeypatch):
    """隔离 PG 验证 GET /api/v1/record-reviews/current 逐病例归属与逐轮冻结来源核验及写/历史入口不变。"""
    from datetime import date, datetime
    from app.core import clinical_defaults
    from app.core.security import get_password_hash
    from app.database import connection
    from app.database.models.v36_reports import SysUser
    from app.routers import record_reviews
    from app.services import (
        case_material_snapshot,
        clinical_sources,
        custom_qc_workspace_service as workspace_mod,
    )
    from app.services.cdm_publication_evidence import target_hash
    from app.services.luxian_0609_rule_catalog import LUXIAN_0609_RULE_SET_KEY
    from app.services.medical_records.query_service import MedicalRecordFrontpage
    from app.services.qc_workspace import canonical_result_store
    from app.services.record_review_workflow_service import QCRecordReview, RecordReviewWorkflowService

    app, home, foreign, unknown, owner, source = ordinary_owner_app
    service, save_result, business, jobs = saved_jobs
    envelopes = service._record_result_envelope_table
    hospital = clinical_defaults.get_clinical_defaults().hospital_name
    epoch = clinical_defaults.get_clinical_defaults().saved_result_epoch

    QCRecordReview.__table__.create(business)
    MedicalRecordFrontpage.__table__.create(business)

    pdf_home = (hospital, "pdfp_syn_rr_01", "pdfv_syn_rr_01")
    pdf_placeholder = (home[0], "pdfp_syn_rr_02", "pdfv_syn_rr_02")
    home_no_dept = (home[0], "SYN-P-NODEPT", "SYN-V-NODEPT")

    with connection.SessionLocal.begin() as s:
        s.add(
            SysUser(
                id="synthetic-home-doctor",
                username="synthetic-home-doctor",
                email="doctor@example.com",
                password_hash=get_password_hash("synthetic-doctor-password"),
                display_name="合成医生",
                institute_id=hospital,
                role="doctor",
                is_active=True,
            )
        )
        s.add(
            SysUser(
                id="synthetic-global-rr",
                username="synthetic-global-rr",
                email="global-rr@example.com",
                password_hash=get_password_hash("synthetic-global-password"),
                display_name="合成全局管理员",
                institute_id=None,
                role="sync_admin",
                is_active=True,
            )
        )

    # 补齐 CDM 科室列并写入可信科室，以及一条有有效回执但缺可信科室的对照病例。
    with owner.begin() as db:
        db.exec_driver_sql("ALTER TABLE cdm.admission_record ADD COLUMN IF NOT EXISTS dept_name text")
        db.exec_driver_sql("ALTER TABLE cdm.discharge_record ADD COLUMN IF NOT EXISTS dept_name text")
        db.execute(
            text("UPDATE cdm.admission_record SET dept_name = '合成内科'"),
        )
        db.execute(
            text("UPDATE cdm.discharge_record SET dept_name = '合成内科'"),
        )
        db.execute(
            text(
                "INSERT INTO cdm.admission_record(institute_id,patient_id,visit_id,admission_datetime,document_id,record_content,dept_name) "
                "VALUES (:i,:p,:v,:dt,'ADM-ND','合成无科室正文',NULL)"
            ),
            {"i": home_no_dept[0], "p": home_no_dept[1], "v": home_no_dept[2], "dt": date.today()},
        )
        db.execute(
            text(
                "INSERT INTO sync_delivery.receipt VALUES ('web.admission_record',:digest,:epoch,1,'mapping',1)"
            ),
            {"epoch": epoch, "digest": target_hash(dict(zip(catalog.KEYS, home_no_dept)))},
        )
    catalog.catalog.cache_clear()

    # 配置与现网一致的独立 CDM 启用状态、Canonical 投影密钥、冻结材料快照与审核服务。
    home_digest = target_hash(dict(zip(catalog.KEYS, home)))
    home_nodept_digest = target_hash(dict(zip(catalog.KEYS, home_no_dept)))
    other_url = URL.create(
        "postgresql+psycopg2",
        username="other_cdm_ro",
        host="127.0.0.1",
        port=55999,
        database="other_cdm_db",
    )
    other_cdm_binding = clinical.build_source_binding(
        other_url.host, other_url.port, other_url.database, other_url.username
    )
    other_cdm_source = {
        "id": "independent_cdm",
        "binding": other_cdm_binding,
        "version": 1,
        "name": "合成另一CDM来源",
        "url": other_url.render_as_string(),
    }
    frozen_bindings = {
        "synthetic-owner-1": source["binding"],
        "synthetic-older-verified-job": source["binding"],
        "synthetic-older-other-binding-job": other_cdm_binding,
        "synthetic-rr-home-nodept": source["binding"],
    }

    def _load_frozen(job_id: str, identity: tuple):
        ident = tuple(identity)
        binding_val = frozen_bindings.get(job_id)
        if not binding_val:
            return None
        if job_id in {
            "synthetic-owner-1",
            "synthetic-older-verified-job",
            "synthetic-older-other-binding-job",
        } and ident == home:
            digest = home_digest
        elif job_id == "synthetic-rr-home-nodept" and ident == home_no_dept:
            digest = home_nodept_digest
        else:
            return None
        return {
            "schema": "cdm",
            "binding": binding_val,
            "identity": list(ident),
            "automatic_material": {
                "publication": {
                    "status": "metadata_available",
                    "rows": {
                        "admission_record": [
                            {
                                "status": "receipt_verified",
                                "target_key_hash": digest,
                                "receipt": {
                                    "target_key_hash": digest,
                                    "source_epoch": epoch,
                                },
                                "operation": {
                                    "source_epoch": epoch,
                                    "interface_name": "web.admission_record",
                                },
                            }
                        ],
                        "discharge_record": [],
                    },
                }
            },
        }

    monkeypatch.setattr(case_material_snapshot, "load", _load_frozen)
    monkeypatch.setattr(
        clinical_sources,
        "configuration",
        lambda: clinical_sources.SourceSettings(cdm=clinical_sources.CDMProfile(enabled=True)),
    )
    monkeypatch.setattr(workspace_mod, "CustomQCWorkspaceService", lambda *a, **kw: service)
    monkeypatch.setattr(canonical_result_store, "customer_safe_projection_key", lambda: "test-latest-full-result")
    monkeypatch.setattr(record_reviews, "service", RecordReviewWorkflowService(sessions=connection.SessionLocal))
    app.include_router(record_reviews.router)

    def bind_job_and_source(
        job_id: str,
        identity: tuple[str, str, str],
        *,
        is_legacy: bool = False,
        source_override: dict | None = None,
    ) -> dict[str, str]:
        with business.begin() as db:
            raw_filters = db.execute(select(jobs.c.filters_json).where(jobs.c.id == job_id)).scalar_one()
            filters = json.loads(raw_filters)
            filters["query_scope"] = "final"
            filters[clinical_sources.TASK_KEY] = (
                source_override
                if source_override is not None
                else (clinical_sources.legacy_snapshot() if is_legacy else source)
            )
            db.execute(
                jobs.update()
                .where(jobs.c.id == job_id)
                .values(scene="final", scope="final", filters_json=json.dumps(filters, ensure_ascii=False))
            )
            env_id = db.execute(select(envelopes.c.id).where(envelopes.c.root_job_id == job_id)).scalar_one()
        return {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "scene": "final",
            "root_job_id": job_id,
            "envelope_id": env_id,
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": "2026-06-09",
        }

    # 先准备三条旧任务（旧 legacy 来源、任务与快照彼此一致但属另一 CDM 绑定、以及本院可核验东华 CDM 任务）。
    save_result("synthetic-older-legacy-job", 0, RULES, identity=dict(zip(catalog.KEYS, home)))
    src_older_legacy = bind_job_and_source("synthetic-older-legacy-job", home, is_legacy=True)
    save_result("synthetic-older-other-binding-job", 0, RULES, identity=dict(zip(catalog.KEYS, home)))
    src_older_other_binding = bind_job_and_source(
        "synthetic-older-other-binding-job", home, source_override=other_cdm_source
    )
    save_result("synthetic-older-verified-job", 0, RULES, identity=dict(zip(catalog.KEYS, home)))
    src_older_verified = bind_job_and_source("synthetic-older-verified-job", home, is_legacy=False)

    src_home = bind_job_and_source("synthetic-owner-1", home)
    src_foreign = bind_job_and_source("synthetic-owner-2", foreign)
    src_unknown = bind_job_and_source("synthetic-owner-3", unknown)

    for job_id, hour, identity, is_legacy in (
        ("synthetic-rr-pdf-home", 10, pdf_home, True),
        ("synthetic-rr-pdf-placeholder", 11, pdf_placeholder, True),
        ("synthetic-rr-home-nodept", 12, home_no_dept, False),
    ):
        save_result(job_id, hour, RULES, identity=dict(zip(catalog.KEYS, identity)))
    src_pdf_home = bind_job_and_source("synthetic-rr-pdf-home", pdf_home, is_legacy=True)
    src_pdf_placeholder = bind_job_and_source("synthetic-rr-pdf-placeholder", pdf_placeholder, is_legacy=True)
    src_home_nodept = bind_job_and_source("synthetic-rr-home-nodept", home_no_dept, is_legacy=False)

    # 先仅写入三条不可核验旧审核（无任务、旧 legacy、以及任务与快照彼此一致但属于另一 CDM 绑定），均不得进入 history 或触发 pending_recheck。
    unverified_missing_review_id = str(uuid4())
    unverified_legacy_review_id = str(uuid4())
    unverified_other_binding_review_id = str(uuid4())
    with connection.SessionLocal.begin() as s:
        s.add(
            QCRecordReview(
                id=unverified_missing_review_id,
                request_id=str(uuid4()),
                institute_id=home[0],
                patient_id=home[1],
                visit_id=home[2],
                scene="final",
                job_id="synthetic-unverified-missing-job",
                envelope_id=str(uuid4()),
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version="2026-06-09",
                review_context="workspace",
                task_id=None,
                task_record_id=None,
                run_number=None,
                stage="initial",
                decision="doubtful",
                reason="合成无任务归属旧审核",
                reviewer_id="synthetic-global-rr",
                created_at=datetime(2026, 10, 25, 0, 10, 0),
                defect_snapshot={"case_department": "合成内科"},
            )
        )
        s.add(
            QCRecordReview(
                id=unverified_legacy_review_id,
                request_id=str(uuid4()),
                institute_id=home[0],
                patient_id=home[1],
                visit_id=home[2],
                scene="final",
                job_id=src_older_legacy["root_job_id"],
                envelope_id=src_older_legacy["envelope_id"],
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version="2026-06-09",
                review_context="workspace",
                task_id=None,
                task_record_id=None,
                run_number=None,
                stage="initial",
                decision="doubtful",
                reason="合成旧来源不可核验审核",
                reviewer_id="synthetic-global-rr",
                created_at=datetime(2026, 10, 25, 0, 20, 0),
                defect_snapshot={"case_department": "合成内科"},
            )
        )
        s.add(
            QCRecordReview(
                id=unverified_other_binding_review_id,
                request_id=str(uuid4()),
                institute_id=home[0],
                patient_id=home[1],
                visit_id=home[2],
                scene="final",
                job_id=src_older_other_binding["root_job_id"],
                envelope_id=src_older_other_binding["envelope_id"],
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version="2026-06-09",
                review_context="workspace",
                task_id=None,
                task_record_id=None,
                run_number=None,
                stage="initial",
                decision="doubtful",
                reason="合成另一绑定旧审核",
                reviewer_id="synthetic-global-rr",
                created_at=datetime(2026, 10, 25, 0, 25, 0),
                defect_snapshot={"case_department": "合成内科"},
            )
        )

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"account": "synthetic-owner", "password": "synthetic-owner-password"},
        )
        assert login.status_code == 200, login.text
        home_token = "Bearer " + login.json()["data"]["access_token"]
        client.headers["Authorization"] = home_token

        # 1a) 当前轮次可核验、旧审核均不可核验：只读详情仍返回 200，但不可核验旧审核不进入 history 也不触发 pending_recheck。
        ok_clean = client.get("/api/v1/record-reviews/current", params=src_home)
        assert ok_clean.status_code == 200, ok_clean.text
        ok_clean_body = ok_clean.json()
        assert ok_clean_body["institute_id"] == "机构号"
        assert ok_clean_body["patient_id"] == home[1]
        assert ok_clean_body["visit_id"] == home[2]
        assert ok_clean_body["case_department"] == "合成内科"
        assert ok_clean_body["envelope_id"] == src_home["envelope_id"]
        assert ok_clean_body["state"] == "pending_review"
        assert ok_clean_body["stage"] == "initial"
        assert ok_clean_body["history"] == []
        assert ok_clean_body["can_submit"] is False

        # 1b) 补入一条所属轮次冻结材料可核验的旧审核：仅该条进入 history 并触发 pending_recheck，不可核验旧审核仍被剔除。
        verified_old_review_id = str(uuid4())
        with connection.SessionLocal.begin() as s:
            s.add(
                QCRecordReview(
                    id=verified_old_review_id,
                    request_id=str(uuid4()),
                    institute_id=home[0],
                    patient_id=home[1],
                    visit_id=home[2],
                    scene="final",
                    job_id=src_older_verified["root_job_id"],
                    envelope_id=src_older_verified["envelope_id"],
                    rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                    rule_set_version="2026-06-09",
                    review_context="workspace",
                    task_id=None,
                    task_record_id=None,
                    run_number=None,
                    stage="initial",
                    decision="doubtful",
                    reason="合成已核验上轮审核",
                    reviewer_id="synthetic-global-rr",
                    created_at=datetime(2026, 10, 25, 0, 30, 0),
                    defect_snapshot={"case_department": "合成内科"},
                )
            )
        ok_verified = client.get("/api/v1/record-reviews/current", params=src_home)
        assert ok_verified.status_code == 200, ok_verified.text
        ok_verified_body = ok_verified.json()
        assert ok_verified_body["state"] == "pending_recheck"
        assert ok_verified_body["stage"] == "recheck"
        assert ok_verified_body["can_submit"] is False
        assert [row["id"] for row in ok_verified_body["history"]] == [verified_old_review_id]

        # 1c) 当前选中轮次冻结材料来源漂移/缺失，或选中任务与快照虽彼此一致但属于另一 CDM 绑定时，均拒绝 403。
        other_selected = client.get(
            "/api/v1/record-reviews/current", params=src_older_other_binding
        )
        assert other_selected.status_code == 403, other_selected.text
        frozen_bindings["synthetic-owner-1"] = "drifted-frozen-binding"
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 403
        frozen_bindings["synthetic-owner-1"] = ""
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 403
        frozen_bindings["synthetic-owner-1"] = source["binding"]
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 200

        # 1d) 全局角色沿用原合同：不走普通 CDM 冻结来源过滤，完整读取历史并保留 can_submit=True。
        global_login = client.post(
            "/api/v1/auth/login",
            json={"account": "synthetic-global-rr", "password": "synthetic-global-password"},
        )
        assert global_login.status_code == 200, global_login.text
        client.headers["Authorization"] = "Bearer " + global_login.json()["data"]["access_token"]
        global_ok = client.get("/api/v1/record-reviews/current", params=src_home)
        assert global_ok.status_code == 200, global_ok.text
        global_body = global_ok.json()
        assert len(global_body["history"]) == 4
        assert global_body["can_submit"] is True
        client.headers["Authorization"] = home_token

        # 2) 缺失回执（同“机构号”同就诊号不同患者）：拒绝 403，证明不是机构别名。
        missing = client.get("/api/v1/record-reviews/current", params=src_unknown)
        assert missing.status_code == 403, missing.text

        # 3) 外院同就诊号（即便外院自身有回执和信封）：本院账号访问仍返回 403。
        foreign_resp = client.get("/api/v1/record-reviews/current", params=src_foreign)
        assert foreign_resp.status_code == 403, foreign_resp.text

        # 4) PDF 缺可信科室返回 409，占位机构键 PDF 返回 403，有回执和冻结证明但无科室 CDM 返回 409。
        pdf_resp = client.get("/api/v1/record-reviews/current", params=src_pdf_home)
        assert pdf_resp.status_code == 409, pdf_resp.text
        assert "缺少可信病例科室" in pdf_resp.text
        pdf_ph_resp = client.get("/api/v1/record-reviews/current", params=src_pdf_placeholder)
        assert pdf_ph_resp.status_code == 403, pdf_ph_resp.text
        nodept_resp = client.get("/api/v1/record-reviews/current", params=src_home_nodept)
        assert nodept_resp.status_code == 409, nodept_resp.text

        # 5) 保留信封校验与角色校验：信封不匹配 409，本院医生角色 403。
        bad_env = client.get(
            "/api/v1/record-reviews/current",
            params={**src_home, "envelope_id": str(uuid4())},
        )
        assert bad_env.status_code == 409, bad_env.text

        doc_login = client.post(
            "/api/v1/auth/login",
            json={"account": "synthetic-home-doctor", "password": "synthetic-doctor-password"},
        )
        assert doc_login.status_code == 200
        client.headers["Authorization"] = "Bearer " + doc_login.json()["data"]["access_token"]
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 403

        # 外院质控主管访问本院有效回执“机构号”病例仍返回 403。
        foreign_login = client.post(
            "/api/v1/auth/login",
            json={"account": "synthetic-foreign", "password": "synthetic-foreign-password"},
        )
        assert foreign_login.status_code == 200
        client.headers["Authorization"] = "Bearer " + foreign_login.json()["data"]["access_token"]
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 403

        # 6) 审核写入 POST 与历史读取 GET /{review_id} 权限保持原样（403），且无新增写入。
        client.headers["Authorization"] = home_token
        post_resp = client.post(
            "/api/v1/record-reviews",
            json={
                "source": src_home,
                "expected_state": "pending_recheck",
                "decision": "approved",
                "reason": "合成尝试提交",
                "request_id": str(uuid4()),
            },
        )
        assert post_resp.status_code == 403, post_resp.text
        hist_resp = client.get(f"/api/v1/record-reviews/{verified_old_review_id}")
        assert hist_resp.status_code == 403, hist_resp.text
        with connection.SessionLocal() as s:
            assert len(s.scalars(select(QCRecordReview)).all()) == 4

        # 7) 撤销回执（generation=0 或删除回执）或来源绑定漂移后，GET /current 立即退回 403。
        with owner.begin() as db:
            db.execute(
                text("UPDATE sync_delivery.receipt SET generation = 0 WHERE target_key_hash = :d"),
                {"d": home_digest},
            )
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 403
        with owner.begin() as db:
            db.execute(
                text("UPDATE sync_delivery.receipt SET generation = 1 WHERE target_key_hash = :d"),
                {"d": home_digest},
            )
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 200

        original_binding = source["binding"]
        source["binding"] = "other-source-binding"
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 403
        source["binding"] = original_binding
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 200

        with owner.begin() as db:
            db.execute(
                text("DELETE FROM sync_delivery.receipt WHERE target_key_hash = :d"),
                {"d": home_digest},
            )
        assert client.get("/api/v1/record-reviews/current", params=src_home).status_code == 403
