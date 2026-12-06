from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import create_access_token, get_password_hash
from app.database import connection as db_conn
from app.database.models.qc import SysUser as QcSysUser
from app.database.models.v36_reports import SysUser as ReportSysUser
from app.services import auth_store
from app.services.qc_workspace.evaluation_items_store import (
    create_qc_evaluation_items_table,
    sync_job_evaluation_items_if_ready,
)
from app.services.sys_governance import (
    apply_sys_governance_schema,
    rollup_and_prune_llm_call_events,
)


def _setup_analytics_db(monkeypatch):
    engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    ReportSysUser.__table__.create(engine)
    create_qc_evaluation_items_table(engine)

    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE custom_qc_batch_jobs (
                id VARCHAR(64) PRIMARY KEY,
                parent_job_id VARCHAR(64),
                created_by VARCHAR(64),
                status VARCHAR(32),
                rule_code VARCHAR(64),
                scene VARCHAR(32)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE sys_departments (
                id VARCHAR(36) PRIMARY KEY,
                code VARCHAR(20) NOT NULL UNIQUE,
                name VARCHAR(100) NOT NULL,
                category VARCHAR(50),
                is_active BOOLEAN NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP,
                updated_at TIMESTAMP
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE sys_roles (
                id VARCHAR(36) PRIMARY KEY,
                role_code VARCHAR(50) NOT NULL UNIQUE,
                role_name VARCHAR(100) NOT NULL,
                description TEXT,
                is_builtin BOOLEAN NOT NULL DEFAULT 1,
                is_active BOOLEAN NOT NULL DEFAULT 1,
                created_at TIMESTAMP,
                updated_at TIMESTAMP
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE llm_call_events (
                event_id VARCHAR(64) PRIMARY KEY,
                provider_code VARCHAR(64),
                model VARCHAR(128),
                business_scene VARCHAR(64),
                status VARCHAR(32),
                input_tokens BIGINT,
                output_tokens BIGINT,
                total_tokens BIGINT,
                cached_input_tokens BIGINT,
                latency_ms BIGINT,
                created_at TIMESTAMP NOT NULL
            )
            """
        )
        apply_sys_governance_schema(conn)

        now = datetime.now(timezone.utc)
        now_naive = now.replace(tzinfo=None)
        pw = get_password_hash("StrongPass123!")
        conn.execute(
            ReportSysUser.__table__.insert(),
            [
                {
                    "id": "u-global",
                    "username": "gadmin",
                    "email": "gadmin@example.test",
                    "password_hash": pw,
                    "display_name": "全局管理员",
                    "institute_id": None,
                    "department": "信息科",
                    "role": "super_admin",
                    "roles_json": json.dumps(["super_admin"]),
                    "is_active": True,
                    "created_at": now_naive,
                    "updated_at": now_naive,
                },
                {
                    "id": "u-qcm-h1",
                    "username": "qcmh1",
                    "email": "qcmh1@example.test",
                    "password_hash": pw,
                    "display_name": "H1质控主任",
                    "institute_id": "HOSP1",
                    "department": "质控科",
                    "role": "qc_manager",
                    "roles_json": json.dumps(["qc_manager"]),
                    "is_active": True,
                    "created_at": now_naive,
                    "updated_at": now_naive,
                },
                {
                    "id": "u-dir-icu",
                    "username": "diricu",
                    "email": "diricu@example.test",
                    "password_hash": pw,
                    "display_name": "ICU科主任",
                    "institute_id": "HOSP1",
                    "department": "重症医学科（ICU）",
                    "role": "dept_director",
                    "roles_json": json.dumps(["dept_director"]),
                    "is_active": True,
                    "created_at": now_naive,
                    "updated_at": now_naive,
                },
                {
                    "id": "u-doc-other",
                    "username": "docother",
                    "email": "docother@example.test",
                    "password_hash": pw,
                    "display_name": "无关医生",
                    "institute_id": "HOSP2",
                    "department": "心内科",
                    "role": "doctor",
                    "roles_json": json.dumps(["doctor"]),
                    "is_active": True,
                    "created_at": now_naive,
                    "updated_at": now_naive,
                },
            ],
        )
        conn.execute(
            sa.text(
                "INSERT INTO custom_qc_batch_jobs (id, parent_job_id, created_by, status, rule_code, scene) "
                "VALUES ('job-h1', NULL, 'u-qcm-h1', 'completed', 'CUSTOMER-RULE-LIBRARY', 'final')"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO sys_departments (id, code, name, category, is_active, sort_order) VALUES "
                "('d1', 'DEPT_ICU', '重症医学科(ICU)', 'clinical', 1, 1), "
                "('d2', 'DEPT_CARD', '心血管内科', 'clinical', 1, 2)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO sys_roles (id, role_code, role_name, description, is_builtin, is_active) VALUES "
                "('r1', 'admin', '系统管理员', 'admin', 1, 1), "
                "('r2', 'doctor', '临床医生', 'doctor', 1, 1)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO llm_call_events "
                "(event_id, provider_code, model, business_scene, status, input_tokens, output_tokens, total_tokens, cached_input_tokens, latency_ms, created_at) "
                "VALUES ('ev1', 'dashscope', 'qwen3.8-flash', 'qc', 'success', 500, 100, 600, 50, 420, :ts)"
            ),
            {"ts": (now - timedelta(days=1)).replace(tzinfo=None)},
        )
        rollup_and_prune_llm_call_events(conn, retention_days=90, prune=False, now=now)

    sessions = sessionmaker(bind=engine)
    with sessions.begin() as s:
        sync_job_evaluation_items_if_ready(
            s,
            job_id="job-h1",
            root_job_id="job-h1",
            scene="final",
            rule_set_key="luxian_0609_qc_v1",
            rule_set_version="v1",
            fallback_rule_code="CUSTOMER-RULE-LIBRARY",
            items=[
                {
                    "rule_id": "LX0609-08-01-05",
                    "rule_name": "出院记录诊疗经过完整性",
                    "institute_id": "HOSP1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "department": "重症医学科（ICU）",
                    "status": "non_compliant",
                    "reason_code": "requirement_violated",
                    "performance_profile": {"tokens_total": 1000, "duration_seconds": 1.2},
                },
                {
                    "rule_id": "LX0609-06-01-03",
                    "rule_name": "CT报告单完整性",
                    "institute_id": "HOSP1",
                    "patient_id": "P2",
                    "visit_id": "V2",
                    "department": "心血管内科",
                    "status": "compliant",
                    "reason_code": "requirement_satisfied",
                },
                {
                    "rule_id": "LX0609-08-01-05",
                    "rule_name": "出院记录诊疗经过完整性",
                    "institute_id": "HOSP2",
                    "patient_id": "P3",
                    "visit_id": "V3",
                    "department": "心血管内科",
                    "status": "non_compliant",
                    "reason_code": "requirement_violated",
                },
            ],
            evaluated_at=datetime.now(timezone.utc),
        )

    monkeypatch.setattr(db_conn, "SessionLocal", sessions)
    monkeypatch.setattr(auth_store, "SessionLocal", sessions)
    return engine


def _auth_headers(email: str, uid: str) -> dict[str, str]:
    token = create_access_token({"sub": email, "uid": uid, "tv": 1, "type": "access"})
    return {"Authorization": f"Bearer {token}"}


def test_p2_analytics_endpoints_and_rbac_isolation(client, monkeypatch) -> None:
    engine = _setup_analytics_db(monkeypatch)
    try:
        h_global = _auth_headers("gadmin@example.test", "u-global")
        h_qcm = _auth_headers("qcmh1@example.test", "u-qcm-h1")
        h_dir = _auth_headers("diricu@example.test", "u-dir-icu")
        h_doc = _auth_headers("docother@example.test", "u-doc-other")

        # 1. Job rule breakdown: owner scoped to HOSP1 (2 items), global admin sees all 3, unrelated doctor -> 403
        r_ok = client.get("/api/v1/qc/analytics/jobs/job-h1/rule-breakdown", headers=h_qcm)
        assert r_ok.status_code == 200
        body = r_ok.json()["data"]
        assert body["total_items"] == 2
        assert body["total_defects"] == 1

        r_global_job = client.get("/api/v1/qc/analytics/jobs/job-h1/rule-breakdown", headers=h_global)
        assert r_global_job.status_code == 200
        assert r_global_job.json()["data"]["total_items"] == 3
        assert r_global_job.json()["data"]["total_defects"] == 2

        r_deny = client.get("/api/v1/qc/analytics/jobs/job-h1/rule-breakdown", headers=h_doc)
        assert r_deny.status_code == 403

        # 2. Job items pagination with full-width department auto-normalized
        r_page = client.get(
            "/api/v1/qc/analytics/jobs/job-h1/items",
            params={"department": "重症医学科（ICU）", "status": "non_compliant"},
            headers=h_qcm,
        )
        assert r_page.status_code == 200
        page_data = r_page.json()["data"]
        assert page_data["total"] == 1
        assert page_data["items"][0]["department"] == "重症医学科(ICU)"

        # 3. Department defect summary RBAC & cross-institute/department isolation
        r_global_dept = client.get(
            "/api/v1/qc/analytics/departments/defect-summary",
            params={"rule_set_key": "luxian_0609_qc_v1"},
            headers=h_global,
        )
        assert r_global_dept.status_code == 200
        assert r_global_dept.json()["data"]["total_groups"] == 3

        # HOSP1 qc_manager cannot query HOSP2
        r_cross_inst = client.get(
            "/api/v1/qc/analytics/departments/defect-summary",
            params={"institute_id": "HOSP2"},
            headers=h_qcm,
        )
        assert r_cross_inst.status_code == 403

        # HOSP1 qc_manager default view is strictly pinned to HOSP1 (2 groups, not 3)
        r_h1_dept = client.get(
            "/api/v1/qc/analytics/departments/defect-summary",
            headers=h_qcm,
        )
        assert r_h1_dept.status_code == 200
        assert r_h1_dept.json()["data"]["total_groups"] == 2

        # Department-only roles and doctors remain strictly blocked by default-deny RBAC middleware
        assert client.get("/api/v1/qc/analytics/departments/defect-summary", headers=h_dir).status_code == 403
        assert client.get("/api/v1/qc/analytics/departments/defect-summary", headers=h_doc).status_code == 403

        # 4. LLM daily stats: qc_manager allowed, doctor -> 403
        r_llm = client.get("/api/v1/qc/analytics/llm-daily-stats", params={"days": 30}, headers=h_qcm)
        assert r_llm.status_code == 200
        llm_data = r_llm.json()["data"]
        assert llm_data["summary"]["total_calls"] == 1
        assert llm_data["summary"]["total_tokens"] == 600
        assert client.get("/api/v1/qc/analytics/llm-daily-stats", headers=h_doc).status_code == 403

        # 5. Canonical dictionaries: hospital QC/admin allowed, doctor -> 403
        r_depts = client.get("/api/v1/qc/analytics/dictionaries/departments", headers=h_qcm)
        assert r_depts.status_code == 200
        assert r_depts.json()["data"]["total"] == 2
        assert client.get("/api/v1/qc/analytics/dictionaries/departments", headers=h_doc).status_code == 403

        r_roles = client.get("/api/v1/qc/analytics/dictionaries/roles", headers=h_qcm)
        assert r_roles.status_code == 200
        assert r_roles.json()["data"]["total"] == 2
        assert client.get("/api/v1/qc/analytics/dictionaries/roles", headers=h_doc).status_code == 403
    finally:
        engine.dispose()


def test_dual_sys_user_orm_core_columns_parity_contract() -> None:
    """Guardrail ensuring core auth columns stay aligned between Base and ReportBase SysUser."""
    core_columns = {
        "id",
        "username",
        "email",
        "phone",
        "password_hash",
        "display_name",
        "department",
        "role",
        "roles_json",
        "is_active",
        "last_login_at",
        "created_at",
        "updated_at",
    }
    qc_cols = set(QcSysUser.__table__.columns.keys())
    report_cols = set(ReportSysUser.__table__.columns.keys())
    assert core_columns <= qc_cols
    assert core_columns <= report_cols
    assert "institute_id" in report_cols
