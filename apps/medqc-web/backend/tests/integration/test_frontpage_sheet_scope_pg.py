"""隔离 PostgreSQL 验收：跨院同号时 frontpage-sheet 的本院放行、外院拒绝与三键一致性。

仅在显式提供本机 PostgreSQL DATABASE_URL（或 CI disposable-pg-rabbitmq 环境）时执行；
使用独立临时 schema 并在 teardown 中彻底清理，绝不访问现场库或模型。
"""

from __future__ import annotations

from datetime import datetime
import json
import os
import uuid

import pytest
import sqlalchemy as sa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, create_engine, event, text
from sqlalchemy.orm import Session

from app.core import access_control
from app.database.models.cdm import (
    Diagnosis,
    HospitalizationStatusProjection,
    InpatRegistration,
    MedicalRecordFrontpage as MR,
    MrCost,
    MrSurgery,
)
from app.database.models.v36_reports import SysUser
from app.routers import medical_records
from app.services import clinical_read, doctor_case_scope as policy, user_scope_owner
from app.services.medical_records import export_service


def _isolated_pg_url() -> str:
    database_url = str(os.environ.get("DATABASE_URL") or "").strip()
    if not database_url:
        pytest.skip("需要隔离 PostgreSQL DATABASE_URL 才能执行 frontpage-sheet PG 验收")
    parsed = sa.engine.make_url(database_url)
    if not parsed.drivername.startswith("postgresql"):
        pytest.skip("DATABASE_URL 不是 PostgreSQL，跳过 frontpage-sheet PG 验收")
    if parsed.host not in {"127.0.0.1", "localhost"}:
        pytest.fail("frontpage-sheet PG 验收仅允许连接本机隔离 PostgreSQL 实例")
    return database_url


@pytest.fixture
def isolated_pg_frontpage_client(monkeypatch):
    database_url = _isolated_pg_url()
    run_id = uuid.uuid4().hex[:10]
    schema_name = f"d3_frontpage_pg_{run_id}"
    user_ids = {
        "doctor-a": f"d3-{run_id}-doctor-a",
        "dept-a": f"d3-{run_id}-dept-a",
        "qc-manager-a": f"d3-{run_id}-qc-manager-a",
        "qc-manager-unbound": f"d3-{run_id}-qc-manager-unbound",
    }

    admin_engine = create_engine(database_url, isolation_level="AUTOCOMMIT")
    created_sys_users_table = False
    with admin_engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))
        created_sys_users_table = not sa.inspect(conn).has_table("sys_users", schema="public")
        if created_sys_users_table:
            SysUser.__table__.to_metadata(MetaData(), schema="public").create(conn)

    engine = create_engine(database_url)

    @event.listens_for(engine, "connect")
    def _set_search_path(dbapi_connection, _connection_record):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema_name}", public')

    try:
        metadata = MetaData()
        for model in (
            MR,
            InpatRegistration,
            HospitalizationStatusProjection,
            Diagnosis,
            MrSurgery,
            MrCost,
        ):
            model.__table__.to_metadata(metadata, schema=schema_name)
        metadata.create_all(engine)

        with engine.begin() as conn:
            conn.execute(
                text(
                    f"""
                    CREATE TABLE "{schema_name}".sync_config_registry (
                        namespace VARCHAR(64),
                        config_key VARCHAR(128),
                        payload_json TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    f"""
                    CREATE TABLE "{schema_name}".mr_diagnosis (
                        institute_id VARCHAR(64),
                        patient_id VARCHAR(64),
                        visit_id VARCHAR(64),
                        diagnosis_id VARCHAR(64),
                        diagnosis_type VARCHAR(64),
                        diagnosis_no VARCHAR(64),
                        diagnosis_name VARCHAR(255),
                        diagnosis_code VARCHAR(64),
                        diagnosis_main VARCHAR(16),
                        admission_condition VARCHAR(64),
                        discharge_condition VARCHAR(64),
                        pathology_id VARCHAR(64),
                        is_deleted VARCHAR(8)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    f"""
                    CREATE TABLE "{schema_name}".discharge_record_diagnosis (
                        institute_id VARCHAR(64),
                        patient_id VARCHAR(64),
                        visit_id VARCHAR(64),
                        diagnosis_id VARCHAR(64),
                        diagnosis_type VARCHAR(64),
                        diagnosis_no VARCHAR(64),
                        diagnosis_name VARCHAR(255),
                        diagnosis_code VARCHAR(64),
                        diagnosis_main VARCHAR(16),
                        admission_condition VARCHAR(64),
                        discharge_condition VARCHAR(64),
                        pathology_id VARCHAR(64),
                        is_deleted VARCHAR(8)
                    )
                    """
                )
            )

        def factory():
            return Session(engine)

        from app.database import clinical_connection
        from app.database import connection as owner

        monkeypatch.setattr(owner, "SessionLocal", factory)
        monkeypatch.setattr(owner, "DB_SCHEMA_MODE", "single")
        monkeypatch.setattr(owner, "DB_SEARCH_PATH", "public")
        monkeypatch.setattr(user_scope_owner, "DB_SEARCH_PATH", "public")
        user_scope_owner.clear_user_owner_schema_cache()
        monkeypatch.setattr(policy, "SessionLocal", factory)
        monkeypatch.setattr(export_service, "_session_factory", factory)
        monkeypatch.setattr(clinical_read, "clinical_read_schema", lambda: None)
        monkeypatch.setattr(clinical_connection, "configured", lambda: False)
        monkeypatch.setenv("MEDQC_CLINICAL_SOURCE_MODE", "legacy_compat")

        with factory() as session:
            for alias, name, institute, department, role in (
                ("doctor-a", f"合成甲-{run_id}", "H-A", "内科", "doctor"),
                ("dept-a", f"合成质控员-{run_id}", "H-A", "内科", "dept_qc"),
                ("qc-manager-a", f"合成质控经理-{run_id}", "H-A", "内科", "qc_manager"),
                ("qc-manager-unbound", f"合成无院区经理-{run_id}", None, "内科", "qc_manager"),
            ):
                uid = user_ids[alias]
                session.add(
                    SysUser(
                        id=uid,
                        username=uid,
                        display_name=name,
                        institute_id=institute,
                        department=department,
                        role=role,
                        roles_json=json.dumps([role]),
                        is_active=True,
                    )
                )

            attending_name = f"合成甲-{run_id}"
            for institute, patient, visit, dept, attending, patient_name in (
                ("H-A", "P-own", "V-own", "内科", attending_name, "本院合成患者"),
                ("H-B", "P-own", "V-own", "内科", attending_name, "外院合成患者"),
                ("H-A", "P-otherdept", "V-otherdept", "外科", attending_name, "他科合成患者"),
                ("", "P-noinst", "V-noinst", "内科", attending_name, "无机构合成患者"),
            ):
                session.add(
                    MR(
                        institute_id=institute,
                        patient_id=patient,
                        visit_id=visit,
                        mr_no="MR-" + patient,
                        name=patient_name,
                        discharge_dept_name=dept,
                        admission_dept_name=dept,
                        attending_physician_sign=attending,
                        resident_physician_sign="其他",
                        admission_datetime=datetime(2026, 1, 1),
                        discharge_datetime=datetime(2026, 1, 3),
                    )
                )

            # 故意留空 diagnosis 表，强制走 export_service 中依赖 PG regexp_replace / ::int 的 mr_diagnosis SQL
            for institute, label in (("H-A", "本院"), ("H-B", "外院")):
                session.execute(
                    text(
                        """
                        INSERT INTO mr_diagnosis (
                            institute_id, patient_id, visit_id, diagnosis_id,
                            diagnosis_type, diagnosis_no, diagnosis_name, diagnosis_code,
                            diagnosis_main, admission_condition, discharge_condition,
                            pathology_id, is_deleted
                        ) VALUES
                        (:inst, 'P-own', 'V-own', '1', '出院诊断', '01||1', :main_diag, 'I10', '是', '1', '1', NULL, '0'),
                        (:inst, 'P-own', 'V-own', '2', '病理诊断', '02||2', :path_diag, 'M8000/3', '否', NULL, NULL, 'PATH-01', '0')
                        """
                    ),
                    {
                        "inst": institute,
                        "main_diag": f"{label}出院诊断",
                        "path_diag": f"{label}病理诊断",
                    },
                )
                session.add(
                    MrSurgery(
                        institute_id=institute,
                        patient_id="P-own",
                        visit_id="V-own",
                        surgery_id="S1",
                        surgery_name=f"{label}手术",
                    )
                )
                session.add(
                    MrCost(
                        institute_id=institute,
                        patient_id="P-own",
                        visit_id="V-own",
                    )
                )
            session.commit()

        def principal(token: str):
            uid = user_ids[token]
            with factory() as session:
                user = session.get(SysUser, uid)
                return {
                    "id": uid,
                    "roles": [user.role],
                    "display_name": user.display_name,
                    "department": user.department,
                    "institute_id": user.institute_id,
                    "is_active": True,
                }

        monkeypatch.setattr(access_control, "resolve_current_user_from_token", principal)
        app = FastAPI(dependencies=[Depends(access_control.enforce_default_auth)])
        app.include_router(medical_records.router)
        with TestClient(app, raise_server_exceptions=True) as test_client:
            yield test_client
    finally:
        user_scope_owner.clear_user_owner_schema_cache()
        engine.dispose()
        with admin_engine.connect() as conn:
            if created_sys_users_table:
                conn.execute(text("DROP TABLE IF EXISTS public.sys_users CASCADE"))
            else:
                conn.execute(
                    text("DELETE FROM public.sys_users WHERE id = ANY(:ids)"),
                    {"ids": list(user_ids.values())},
                )
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        admin_engine.dispose()


def test_frontpage_sheet_pg_same_hospital_200_foreign_403_and_mismatch_403(
    isolated_pg_frontpage_client,
):
    client = isolated_pg_frontpage_client

    for actor in ("doctor-a", "dept-a", "qc-manager-a"):
        headers = {"Authorization": f"Bearer {actor}"}

        # 1. 本院三键匹配 -> 真实 PG SQL 返回 HTTP 200，且严禁泄漏外院诊断/病理/手术
        ok = client.get(
            "/api/medical-records/frontpage-sheet/P-own/V-own?institute_id=H-A",
            headers=headers,
        )
        assert ok.status_code == 200, f"{actor} expected 200, got {ok.status_code}: {ok.text}"
        body = ok.json()
        assert body["basic"]["institute_id"] == "H-A"
        assert body["basic"]["patient_id"] == "P-own"
        assert body["basic"]["visit_id"] == "V-own"
        assert body["basic"]["name"] == "本院合成患者"
        assert body["diagnoses"][0]["diagnosis_name"] == "本院出院诊断"
        assert body["diagnoses"][0]["source_table"] == "mr_diagnosis"
        assert body["other_medical_info"]["pathology_text"] == "本院病理诊断"
        assert body["surgeries"][0]["surgery_name"] == "本院手术"
        assert "外院" not in ok.text

        # 2. 外院 institute_id=H-B -> HTTP 403
        foreign = client.get(
            "/api/medical-records/frontpage-sheet/P-own/V-own?institute_id=H-B",
            headers=headers,
        )
        assert foreign.status_code == 403, f"{actor} foreign hospital must return 403"
        assert "外院" not in foreign.text

        # 3. 三键参数与路径不一致 -> HTTP 403
        for bad_query in (
            "institute_id=H-A&patient_id=P-other",
            "institute_id=H-A&visit_id=V-other",
            "institute_id=H-A%20",
        ):
            mismatch = client.get(
                f"/api/medical-records/frontpage-sheet/P-own/V-own?{bad_query}",
                headers=headers,
            )
            assert mismatch.status_code == 403, f"{actor} mismatch {bad_query} must return 403"

    # 4. 缺少 institute_id 时跨院同号保留歧义 403；路径 patient_id 与本院不匹配或无机构归属病例仍 403
    for actor in ("doctor-a", "dept-a"):
        headers = {"Authorization": f"Bearer {actor}"}
        for url in (
            "/api/medical-records/frontpage-sheet/P-own/V-own",
            "/api/medical-records/frontpage-sheet/P-wrong/V-own?institute_id=H-A",
            "/api/medical-records/frontpage-sheet/P-noinst/V-noinst",
            "/api/medical-records/frontpage-sheet/P-noinst/V-noinst?institute_id=H-A",
        ):
            resp = client.get(url, headers=headers)
            assert resp.status_code == 403, f"{actor} on {url} must return 403"

    # 5. 科室隔离与无院区 qc_manager 仍 fail-closed
    assert (
        client.get(
            "/api/medical-records/frontpage-sheet/P-otherdept/V-otherdept?institute_id=H-A",
            headers={"Authorization": "Bearer dept-a"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/medical-records/frontpage-sheet/P-noinst/V-noinst",
            headers={"Authorization": "Bearer qc-manager-a"},
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/api/medical-records/frontpage-sheet/P-own/V-own?institute_id=H-A",
            headers={"Authorization": "Bearer qc-manager-unbound"},
        ).status_code
        == 403
    )
