"""Comprehensive offline tests for QC home two-tier watermark snapshot read model,
graceful degradation, field-by-field parity, scope isolation, cold-path caching,
and exception-isolated background warmup.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Dict

import pytest
import sqlalchemy as sa
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import clinical_connection as clinical
from app.services import (
    clinical_case_catalog,
    custom_qc_workspace_service as workspace,
)
from app.services.doctor_case_scope import DepartmentCaseScope, DoctorCaseScope
from app.services.medical_records.detail_service import InstituteCaseScope
from app.services.ordinary_case_owner import OrdinaryBrowseScope
from app.services.workstation import (
    qc_home_snapshot_store as snap_store,
    worklist_service as wl_mod,
)
from app.services.workstation.worklist_service import (
    WorkstationAggregationService,
    _ASIA_SHANGHAI,
    clear_luxian_0609_analytics_caches,
    clear_luxian_0609_home_caches,
)


def _strip_generated_at(payload: Dict[str, Any]) -> Dict[str, Any]:
    copied = deepcopy(payload)
    if isinstance(copied.get("scope"), dict):
        copied["scope"].pop("generated_at", None)
    if isinstance(copied.get("clinical_qc"), dict) and isinstance(
        copied["clinical_qc"].get("scope"), dict
    ):
        copied["clinical_qc"]["scope"].pop("generated_at", None)
    return copied


def _make_envelope_json(
    *,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    rules: list[tuple[str, str]],
) -> str:
    items = []
    for rule_id, status in rules:
        items.append(
            workspace.CustomQCWorkspaceService._envelope_item_from_rule_result(
                {
                    "rule_id": rule_id,
                    "rule_code": rule_id,
                    "rule_name": f"规则-{rule_id}",
                    "status": status,
                    "result_status": status,
                    "is_compliant": True if status == "compliant" else False if status == "non_compliant" else None,
                    "severity": "major" if status == "non_compliant" else "none",
                    "customer_summary": (
                        "未发现该质控点对应的明确问题。"
                        if status == "compliant"
                        else "发现该质控点对应的明确问题。"
                        if status == "non_compliant"
                        else "当前受控数据不足以形成确定结论。"
                    ),
                    "customer_suggestion": "无需处理。" if status == "compliant" else "请核查并修正。",
                    "institute_id": institute_id,
                    "patient_id": patient_id,
                    "visit_id": visit_id,
                    "record_id": visit_id,
                }
            )
        )
    return json.dumps(
        {
            "schema_version": workspace._RECORD_RESULT_ENVELOPE_SCHEMA,
            "delivery_mode": workspace._CANONICAL_RESULT_DELIVERY_MODE,
            "record_identity": {
                "institute_id": institute_id,
                "patient_id": patient_id,
                "visit_id": visit_id,
            },
            "items": items,
        },
        ensure_ascii=False,
    )


def _create_dual_db_env(*, with_snapshot_table: bool = True):
    """Create isolated SQLite business DB + independent CDM DB with StaticPool."""
    biz_engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    metadata = sa.MetaData()
    jobs = sa.Table(
        "custom_qc_batch_jobs",
        metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("draft_id", sa.String(36), nullable=False),
        sa.Column("rule_code", sa.String(32), nullable=False),
        sa.Column("rule_name", sa.String(200), nullable=False),
        sa.Column("scene", sa.String(20), nullable=False),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("filters_json", sa.Text, nullable=False),
        sa.Column("record_ids_json", sa.Text, nullable=False),
        sa.Column("summary_json", sa.Text),
        sa.Column("items_json", sa.Text),
        sa.Column("failed_records_json", sa.Text),
        sa.Column("error_message", sa.Text),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("started_at", sa.DateTime),
        sa.Column("finished_at", sa.DateTime),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Column("total_records", sa.Integer, nullable=False, default=0),
        sa.Column("success_count", sa.Integer, nullable=False, default=0),
        sa.Column("failed_count", sa.Integer, nullable=False, default=0),
        sa.Column("issue_records", sa.Integer, nullable=False, default=0),
        sa.Column("compliant_records", sa.Integer, nullable=False, default=0),
        sa.Column("total_tokens", sa.Integer, nullable=False, default=0),
        sa.Column("total_processing_time", sa.Float, nullable=False, default=0.0),
        sa.Column("job_kind", sa.String(20), nullable=False, default="root"),
        sa.Column("parent_job_id", sa.String(36)),
        sa.Column("child_job_ids_json", sa.Text),
        sa.Column("child_summary_json", sa.Text),
        sa.Column("family_key", sa.String(64)),
        sa.Column("family_name", sa.String(64)),
    )
    envelopes = sa.Table(
        "luxian_0609_record_result_envelopes",
        metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("root_job_id", sa.String(36), nullable=False),
        sa.Column("job_id", sa.String(36)),
        sa.Column("created_by", sa.String(64)),
        sa.Column("institute_id", sa.String(64), nullable=False),
        sa.Column("patient_id", sa.String(64), nullable=False),
        sa.Column("visit_id", sa.String(64), nullable=False),
        sa.Column("record_id", sa.String(64)),
        sa.Column("rule_set_key", sa.String(64), nullable=False),
        sa.Column("rule_set_version", sa.String(64), nullable=False),
        sa.Column("result_count", sa.Integer, default=0),
        sa.Column("envelope_json", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )
    metadata.create_all(bind=biz_engine)
    if with_snapshot_table:
        snap_store.create_qc_home_snapshots_table(biz_engine)

    cdm_engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with cdm_engine.begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
        conn.execute(
            text(
                """
                CREATE TABLE cdm.admission_record (
                    institute_id TEXT,
                    patient_id TEXT,
                    visit_id TEXT,
                    name TEXT,
                    mr_no TEXT,
                    dept_name TEXT,
                    attending_physician_sign TEXT,
                    admission_datetime TEXT,
                    last_modified_datetime TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE cdm.discharge_record (
                    institute_id TEXT,
                    patient_id TEXT,
                    visit_id TEXT,
                    name TEXT,
                    dept_name TEXT,
                    discharge_time TEXT,
                    last_modified_datetime TEXT
                )
                """
            )
        )

    ws = object.__new__(workspace.CustomQCWorkspaceService)
    ws._batch_job_table = jobs
    ws._record_result_envelope_table = envelopes
    factory = sessionmaker(bind=biz_engine)

    service = WorkstationAggregationService(session_factory=factory)
    service._custom_qc_workspace_service = ws
    service._custom_qc_workspace_service_cls = workspace.CustomQCWorkspaceService
    return {
        "biz_engine": biz_engine,
        "cdm_engine": cdm_engine,
        "jobs": jobs,
        "envelopes": envelopes,
        "factory": factory,
        "ws": ws,
        "service": service,
    }


def _insert_cdm_case(
    cdm_engine,
    *,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    name: str,
    dept_name: str,
    doctor: str = "张医生",
    ts: str = "2026-12-20 09:00:00",
) -> None:
    with cdm_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO cdm.admission_record VALUES
                (:inst, :pat, :vis, :name, :mr, :dept, :doc, :ts, :ts)
                """
            ),
            {
                "inst": institute_id,
                "pat": patient_id,
                "vis": visit_id,
                "name": name,
                "mr": f"MR-{visit_id}",
                "dept": dept_name,
                "doc": doctor,
                "ts": ts,
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO cdm.discharge_record VALUES
                (:inst, :pat, :vis, :name, :dept, :ts, :ts)
                """
            ),
            {
                "inst": institute_id,
                "pat": patient_id,
                "vis": visit_id,
                "name": name,
                "dept": dept_name,
                "ts": ts,
            },
        )


def _insert_qc_job(
    biz_engine,
    jobs: sa.Table,
    envelopes: sa.Table,
    *,
    job_id: str,
    records: list[tuple[str, str, str, list[tuple[str, str]]]],
    ts: datetime,
) -> None:
    record_refs = [
        {"institute_id": inst, "patient_id": pat, "visit_id": vis}
        for inst, pat, vis, _ in records
    ]
    visit_ids = [vis for _, _, vis, _ in records]
    rule_ids = sorted({rid for _, _, _, rules in records for rid, _ in rules})
    filters_json = json.dumps(
        {
            "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": workspace.RULE_SET_VERSION,
            "selected_rule_ids": rule_ids,
            "record_refs": record_refs,
        },
        ensure_ascii=False,
    )
    with biz_engine.begin() as conn:
        conn.execute(
            jobs.insert().values(
                id=job_id,
                draft_id="draft-1",
                rule_code="LX0609",
                rule_name="LX0609",
                scene="final",
                scope="final",
                status="completed",
                filters_json=filters_json,
                record_ids_json=json.dumps(visit_ids),
                summary_json=None,
                items_json=None,
                failed_records_json=None,
                error_message=None,
                created_by="tester",
                created_at=ts,
                started_at=ts,
                finished_at=ts,
                updated_at=ts,
                total_records=len(records),
                success_count=len(records),
                failed_count=0,
                issue_records=sum(
                    1
                    for _, _, _, rules in records
                    if any(st == "non_compliant" for _, st in rules)
                ),
                compliant_records=sum(
                    1
                    for _, _, _, rules in records
                    if all(st != "non_compliant" for _, st in rules)
                ),
                total_tokens=0,
                total_processing_time=0.0,
                job_kind="root",
                parent_job_id=None,
            )
        )
        for idx, (inst, pat, vis, rules) in enumerate(records):
            conn.execute(
                envelopes.insert().values(
                    id=f"env-{job_id}-{idx}",
                    root_job_id=job_id,
                    job_id=job_id,
                    created_by="tester",
                    institute_id=inst,
                    patient_id=pat,
                    visit_id=vis,
                    rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
                    rule_set_version=workspace.RULE_SET_VERSION,
                    envelope_json=_make_envelope_json(
                        institute_id=inst,
                        patient_id=pat,
                        visit_id=vis,
                        rules=rules,
                    ),
                    created_at=ts,
                    updated_at=ts,
                )
            )


def _bind_independent_cdm(monkeypatch, cdm_engine):
    monkeypatch.setattr(clinical, "configured", lambda: True)
    monkeypatch.setattr(clinical, "get_engine", lambda: cdm_engine)
    monkeypatch.setattr(
        clinical,
        "current_selection",
        lambda: {"id": "independent_cdm", "version": 1, "binding": "test-cdm"},
    )
    from app.services import clinical_sources

    monkeypatch.setattr(clinical_sources, "job_matches", lambda _filters: True)


def _clear_all_caches():
    clear_luxian_0609_analytics_caches()
    clear_luxian_0609_home_caches()
    workspace.clear_luxian_0609_summary_caches()
    clinical_case_catalog.catalog.cache_clear()


# ---------------------------------------------------------------------------
# 1. Two-tier snapshot hit/invalidation, parity, priority_limit slicing,
#    restart survival, CDM mutation & new QC completion invalidation
# ---------------------------------------------------------------------------


def test_persistent_and_memory_snapshots_hit_survive_restart_and_invalidate_immediately(
    monkeypatch,
):
    _clear_all_caches()
    env = _create_dual_db_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env["cdm_engine"])
    try:
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            name="张三",
            dept_name="心内科",
            doctor="张医生",
        )
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P2",
            visit_id="V2",
            name="李四",
            dept_name="骨科",
            doctor="李医生",
        )
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P3",
            visit_id="V3",
            name="王五",
            dept_name="骨科",
            doctor="李医生",
        )
        # Synthetic institute must be excluded from global scope
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="CUSTOMER_TEST",
            patient_id="PT",
            visit_id="VT",
            name="合成患者",
            dept_name="测试科",
            doctor="测试医生",
        )

        now_utc = datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc)
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-1",
            ts=now_utc.replace(tzinfo=None),
            records=[
                (
                    "H1",
                    "P1",
                    "V1",
                    [
                        ("LX0609-01-01-01", "non_compliant"),
                        ("LX0609-06-01-04", "compliant"),
                    ],
                ),
                (
                    "H1",
                    "P2",
                    "V2",
                    [("LX0609-06-01-04", "data_gap")],
                ),
            ],
        )

        cdm_sql: list[str] = []
        biz_sql: list[str] = []

        @event.listens_for(env["cdm_engine"], "before_cursor_execute")
        def _cap_cdm(_c, _cur, stmt, _p, _ctx, _m):
            cdm_sql.append(stmt)

        @event.listens_for(env["biz_engine"], "before_cursor_execute")
        def _cap_biz(_c, _cur, stmt, _p, _ctx, _m):
            biz_sql.append(stmt)

        svc = env["service"]

        # 1) Cold build for qc-home
        cold_home = svc.get_luxian_0609_home(priority_limit=20)
        assert cold_home["clinical_qc"]["kpis"] == {
            "records_total": 3,
            "qc_pending_total": 1,
            "qc_completed_total": 2,
            "high_risk_review_total": 1,
        }
        # Snapshot row persisted in qc_home_snapshots
        with env["biz_engine"].connect() as conn:
            snap_count = conn.execute(
                text("SELECT COUNT(*) FROM qc_home_snapshots WHERE view_kind = 'qc_home'")
            ).scalar_one()
        assert snap_count == 1

        # 2) L1 Memory hit (even with narrower priority_limit=1) -> 0 catalog UNION scans, 0 envelope scans!
        cdm_sql.clear()
        biz_sql.clear()
        l1_home = svc.get_luxian_0609_home(priority_limit=20)
        assert _strip_generated_at(l1_home) == _strip_generated_at(cold_home)
        assert not any("UNION ALL" in s for s in cdm_sql)
        assert not any("envelope_json" in s for s in biz_sql)
        assert not any("filters_json" in s for s in biz_sql)

        l1_home_lim1 = svc.get_luxian_0609_home(priority_limit=1)
        assert len(l1_home_lim1["clinical_qc"]["priority_items"]) == 1
        assert l1_home_lim1["clinical_qc"]["priority_items"][0] == cold_home["clinical_qc"]["priority_items"][0]
        assert l1_home_lim1["clinical_qc"]["kpis"] == cold_home["clinical_qc"]["kpis"]

        # 3) Simulate process restart: wipe ALL in-process caches -> must hit L2 DB snapshot!
        clear_luxian_0609_home_caches()
        workspace.clear_luxian_0609_summary_caches()
        cdm_sql.clear()
        biz_sql.clear()
        l2_home = svc.get_luxian_0609_home(priority_limit=20)
        assert _strip_generated_at(l2_home) == _strip_generated_at(cold_home)
        assert not any("UNION ALL" in s for s in cdm_sql)
        assert not any("envelope_json" in s for s in biz_sql)
        assert any("qc_home_snapshots" in s for s in biz_sql)

        # 4) Period stats cold build -> L2 restart hit -> L1 hit, 100% field-by-field parity
        cold_period = svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc)
        assert cold_period["kpis"]["qc_record_total"] == 2
        assert cold_period["kpis"]["problem_record_total"] == 1
        assert cold_period["kpis"]["defect_total"] == 1
        assert cold_period["kpis"]["completed_event_total"] == 2

        clear_luxian_0609_home_caches()
        workspace.clear_luxian_0609_summary_caches()
        cdm_sql.clear()
        biz_sql.clear()
        l2_period = svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc)
        assert _strip_generated_at(l2_period) == _strip_generated_at(cold_period)
        assert not any("UNION ALL" in s for s in cdm_sql)
        assert not any("envelope_json" in s for s in biz_sql)
        assert any("qc_home_snapshots" in s for s in biz_sql)

        # 5) New QC completion invalidates snapshots immediately AND updates existing row in-place!
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-2",
            ts=(now_utc + timedelta(minutes=10)).replace(tzinfo=None),
            records=[
                ("H1", "P3", "V3", [("LX0609-01-01-01", "non_compliant")]),
            ],
        )
        updated_home = svc.get_luxian_0609_home(priority_limit=20)
        assert updated_home["clinical_qc"]["kpis"]["qc_completed_total"] == 3
        assert updated_home["clinical_qc"]["kpis"]["qc_pending_total"] == 0
        assert updated_home["clinical_qc"]["kpis"]["high_risk_review_total"] == 2

        updated_period = svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc)
        assert updated_period["kpis"]["qc_record_total"] == 3
        assert updated_period["kpis"]["problem_record_total"] == 2
        assert updated_period["kpis"]["completed_event_total"] == 3

        # Row count for qc_home must stay 1 (in-place upsert, no unbounded row growth)
        with env["biz_engine"].connect() as conn:
            snap_count_after = conn.execute(
                text("SELECT COUNT(*) FROM qc_home_snapshots WHERE view_kind = 'qc_home'")
            ).scalar_one()
        assert snap_count_after == 1

        # 6) CDM mutation (new record added) invalidates CDM watermark immediately!
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P4",
            visit_id="V4",
            name="赵六",
            dept_name="神经内科",
            doctor="赵医生",
        )
        after_cdm_home = svc.get_luxian_0609_home(priority_limit=20)
        assert after_cdm_home["clinical_qc"]["kpis"]["records_total"] == 4
        assert after_cdm_home["clinical_qc"]["kpis"]["qc_pending_total"] == 1
        assert "神经内科" in after_cdm_home["department_options"]
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


# ---------------------------------------------------------------------------
# 2. Strict scope isolation & keyword non-pollution & OrdinaryBrowseScope
# ---------------------------------------------------------------------------


def test_snapshot_strict_scope_isolation_and_keyword_non_pollution(monkeypatch):
    _clear_all_caches()
    env = _create_dual_db_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env["cdm_engine"])
    try:
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            name="张三",
            dept_name="心内科",
            doctor="张医生",
        )
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P2",
            visit_id="V2",
            name="李四",
            dept_name="骨科",
            doctor="李医生",
        )
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H2",
            patient_id="P3",
            visit_id="V3",
            name="王五",
            dept_name="普外科",
            doctor="王医生",
        )
        now_utc = datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc)
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-multi",
            ts=now_utc.replace(tzinfo=None),
            records=[
                ("H1", "P1", "V1", [("LX0609-01-01-01", "non_compliant")]),
                ("H1", "P2", "V2", [("LX0609-06-01-04", "compliant")]),
                ("H2", "P3", "V3", [("LX0609-01-01-01", "non_compliant")]),
            ],
        )

        svc = env["service"]

        # Warm global, H1, H2, Dept, Doctor scopes in sequence
        res_all = svc.get_luxian_0609_home()
        res_h1 = svc.get_luxian_0609_home(case_scope=InstituteCaseScope("H1"))
        res_h2 = svc.get_luxian_0609_home(case_scope=InstituteCaseScope("H2"))
        res_dept = svc.get_luxian_0609_home(
            case_scope=DepartmentCaseScope(institute_id="H1", department="心内科"),
            department="心内科",
        )
        res_doc = svc.get_luxian_0609_home(
            case_scope=DoctorCaseScope(
                institute_id="H1",
                department="心内科",
                doctor_name="张医生",
                case_refs=(("H1", "P1", "V1"),),
            )
        )

        assert res_all["clinical_qc"]["kpis"]["records_total"] == 3
        assert res_h1["clinical_qc"]["kpis"]["records_total"] == 2
        assert res_h2["clinical_qc"]["kpis"]["records_total"] == 1
        assert res_dept["clinical_qc"]["kpis"]["records_total"] == 1
        assert res_doc["clinical_qc"]["kpis"]["records_total"] == 1

        # Re-read every scope after process restart (L2 DB snapshot) -> zero cross-scope leakage!
        clear_luxian_0609_home_caches()
        assert svc.get_luxian_0609_home(case_scope=InstituteCaseScope("H1"))["clinical_qc"]["kpis"]["records_total"] == 2
        assert svc.get_luxian_0609_home(case_scope=InstituteCaseScope("H2"))["clinical_qc"]["kpis"]["records_total"] == 1
        assert (
            svc.get_luxian_0609_home(case_scope=InstituteCaseScope("H2"))["clinical_qc"]["priority_items"][0]["institute_id"]
            == "H2"
        )

        # Period stats strict isolation
        p_h1 = svc.get_luxian_0609_home_period_stats(
            period="last_7d", now=now_utc, institute_id="H1"
        )
        p_h2 = svc.get_luxian_0609_home_period_stats(
            period="last_7d", now=now_utc, institute_id="H2"
        )
        assert p_h1["kpis"]["qc_record_total"] == 2
        assert p_h2["kpis"]["qc_record_total"] == 1

        # Keyword search must NEVER hit or pollute unfiltered snapshot!
        kw_res = svc.get_luxian_0609_home(keyword="张三")
        assert kw_res["clinical_qc"]["kpis"]["records_total"] == 1
        # Unfiltered global snapshot must remain 3 (unpolluted!)
        after_kw_all = svc.get_luxian_0609_home()
        assert after_kw_all["clinical_qc"]["kpis"]["records_total"] == 3

        # OrdinaryBrowseScope on SQLite (no PG sync_delivery.receipt table):
        # read_cdm_home_watermark MUST fail-closed (return None) so it never serves stale cache!
        ordinary = OrdinaryBrowseScope(institute_id="本院", raw_institute="机构号", epoch="ep-1")
        with env["factory"]() as session:
            assert snap_store.read_cdm_home_watermark(session, case_scope=ordinary) is None
        assert (
            snap_store.serialize_scope_key(case_scope=ordinary)
            == "ordinary:本院:机构号:ep-1"
        )
        assert snap_store.serialize_scope_key(case_scope=ordinary) != snap_store.serialize_scope_key(
            case_scope=InstituteCaseScope("本院")
        )
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


# ---------------------------------------------------------------------------
# 3. Graceful degradation when qc_home_snapshots table is NOT migrated
# ---------------------------------------------------------------------------


def test_graceful_degradation_when_snapshot_table_not_migrated(monkeypatch):
    _clear_all_caches()
    # Deliberately omit qc_home_snapshots table!
    env = _create_dual_db_env(with_snapshot_table=False)
    _bind_independent_cdm(monkeypatch, env["cdm_engine"])
    try:
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            name="张三",
            dept_name="心内科",
        )
        now_utc = datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc)
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-1",
            ts=now_utc.replace(tzinfo=None),
            records=[("H1", "P1", "V1", [("LX0609-01-01-01", "non_compliant")])],
        )

        cdm_sql: list[str] = []

        @event.listens_for(env["cdm_engine"], "before_cursor_execute")
        def _cap_cdm(_c, _cur, stmt, _p, _ctx, _m):
            cdm_sql.append(stmt)

        svc = env["service"]
        # Both endpoints succeed with zero errors despite missing qc_home_snapshots table
        home1 = svc.get_luxian_0609_home()
        period1 = svc.get_luxian_0609_home_period_stats(period="today", now=now_utc)
        assert home1["clinical_qc"]["kpis"]["qc_completed_total"] == 1
        assert period1["kpis"]["qc_record_total"] == 1

        # L1 memory watermark snapshot STILL accelerates repeat reads with 0 CDM catalog scans
        cdm_sql.clear()
        home2 = svc.get_luxian_0609_home()
        period2 = svc.get_luxian_0609_home_period_stats(period="today", now=now_utc)
        assert _strip_generated_at(home2) == _strip_generated_at(home1)
        assert _strip_generated_at(period2) == _strip_generated_at(period1)
        assert not any("UNION ALL" in s for s in cdm_sql)
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


# ---------------------------------------------------------------------------
# 4. Cold-path optimizations: inspect cache + CDM records reuse across home & period-stats
# ---------------------------------------------------------------------------


def test_cold_path_shares_cdm_catalog_between_home_and_period_stats_and_caches_inspect(
    monkeypatch,
):
    _clear_all_caches()
    env = _create_dual_db_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env["cdm_engine"])
    try:
        for idx in range(5):
            _insert_cdm_case(
                env["cdm_engine"],
                institute_id="H1",
                patient_id=f"P{idx}",
                visit_id=f"V{idx}",
                name=f"患者{idx}",
                dept_name="心内科" if idx % 2 == 0 else "骨科",
            )
        now_utc = datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc)
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-1",
            ts=now_utc.replace(tzinfo=None),
            records=[("H1", "P0", "V0", [("LX0609-01-01-01", "non_compliant")])],
        )

        inspect_calls: list[str] = []
        orig_inspect = snap_store.sa_inspect

        def _tracked_inspect(target):
            inspect_calls.append(str(id(target)))
            return orig_inspect(target)

        monkeypatch.setattr(snap_store, "sa_inspect", _tracked_inspect)

        cdm_union_scans: list[str] = []

        @event.listens_for(env["cdm_engine"], "before_cursor_execute")
        def _cap_cdm(_c, _cur, stmt, _p, _ctx, _m):
            if "UNION ALL" in stmt and "sqlite_master" not in stmt:
                cdm_union_scans.append(stmt)

        svc = env["service"]
        # Cold call 1: /qc-home scans CDM catalog once
        svc.get_luxian_0609_home()
        # Cold call 2: /qc-home/period-stats on the SAME CDM watermark reuses _CDM_HOME_RECORDS_CACHE -> 0 additional CDM catalog scans!
        svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc)
        # Cold call 3: department filter switch ALSO reuses _CDM_HOME_RECORDS_CACHE -> 0 additional CDM catalog scans!
        dept_home = svc.get_luxian_0609_home(department="心内科")
        assert dept_home["clinical_qc"]["kpis"]["records_total"] == 3
        assert len(cdm_union_scans) == 1

        # Subsequent calls with changed business watermark STILL don't re-run sa_inspect on cdm_engine
        inspect_count_before = len(inspect_calls)
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-2",
            ts=(now_utc + timedelta(minutes=2)).replace(tzinfo=None),
            records=[("H1", "P1", "V1", [("LX0609-06-01-04", "compliant")])],
        )
        svc.get_luxian_0609_home()
        assert len(cdm_union_scans) == 1  # CDM unchanged -> still 0 extra CDM catalog scans!
        assert len(inspect_calls) == inspect_count_before
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


# ---------------------------------------------------------------------------
# 5. Background warmup hook & strict exception isolation on batch job completion
# ---------------------------------------------------------------------------


def test_batch_job_completion_triggers_warmup_with_strict_exception_isolation(
    monkeypatch,
):
    _clear_all_caches()
    env = _create_dual_db_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env["cdm_engine"])
    try:
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            name="张三",
            dept_name="心内科",
        )
        now_dt = datetime(2026, 12, 24, 6, 0, 0)
        filters = {
            "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": workspace.RULE_SET_VERSION,
            "selected_rule_ids": ["LX0609-06-01-04"],
            "record_refs": [{"institute_id": "H1", "patient_id": "P1", "visit_id": "V1"}],
        }
        with env["biz_engine"].begin() as conn:
            conn.execute(
                env["jobs"].insert().values(
                    id="job-warmup-1",
                    draft_id="draft-1",
                    rule_code="LX0609",
                    rule_name="LX0609",
                    scene="final",
                    scope="final",
                    status="running",
                    filters_json=json.dumps(filters, ensure_ascii=False),
                    record_ids_json=json.dumps(["V1"]),
                    summary_json=json.dumps({}),
                    items_json=None,
                    failed_records_json=None,
                    error_message=None,
                    created_by="tester",
                    created_at=now_dt,
                    started_at=now_dt,
                    finished_at=None,
                    updated_at=now_dt,
                    total_records=1,
                    success_count=0,
                    failed_count=0,
                    issue_records=0,
                    compliant_records=0,
                    total_tokens=0,
                    total_processing_time=0.0,
                    job_kind="root",
                    parent_job_id=None,
                )
            )

        monkeypatch.setattr(workspace, "_session", env["factory"])
        monkeypatch.setattr(workspace, "sync_job_evaluation_items_if_ready", lambda *_a, **_kw: None)
        monkeypatch.setattr(workspace, "capture_committed_results", lambda *_a, **_kw: None)
        monkeypatch.setattr(env["ws"], "_notify_saved_result", lambda *_a, **_kw: None)

        triggered: list[tuple[str, str | None]] = []

        def _failing_warmup_scheduler(*, reason="", institute_id=None, **_kwargs):
            triggered.append((reason, institute_id))
            raise RuntimeError("simulated warmup outage")

        monkeypatch.setattr(
            snap_store, "schedule_qc_home_snapshot_warmup", _failing_warmup_scheduler
        )

        # Even if warmup scheduling raises, complete_batch_job MUST succeed cleanly!
        env["ws"].complete_batch_job(
            job_id="job-warmup-1",
            summary={
                "total_records": 1,
                "success_count": 1,
                "failed_count": 0,
                "issue_records": 0,
                "compliant_records": 1,
                "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": workspace.RULE_SET_VERSION,
            },
            items=[
                {
                    "rule_id": "LX0609-06-01-04",
                    "rule_code": "LX0609-06-01-04",
                    "rule_name": "测试规则",
                    "status": "compliant",
                    "result_status": "compliant",
                    "is_compliant": True,
                    "severity": "none",
                    "customer_summary": "未发现该质控点对应的明确问题。",
                    "customer_suggestion": "无需处理。",
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "record_id": "V1",
                }
            ],
            failed_records=[],
        )

        assert triggered == [("batch_job_completed", "H1")]
        with env["biz_engine"].connect() as conn:
            status = conn.execute(
                text("SELECT status FROM custom_qc_batch_jobs WHERE id = 'job-warmup-1'")
            ).scalar_one()
        assert status == "completed"

        # Verify synchronous warmup populates qc_home_snapshots for default & institute scopes
        monkeypatch.setattr(
            workspace,
            "CustomQCWorkspaceService",
            lambda readonly=True: env["ws"],
        )
        warm_result = snap_store.run_qc_home_snapshot_warmup(
            reason="unit_test_verify",
            institute_id="H1",
            session_factory=env["factory"],
        )
        assert not warm_result["errors"]
        assert set(warm_result["warmed"]) == {
            "qc_home:all",
            "period_stats_last_7d:all",
            "workstation_qc_summary_discharged:all",
            "workstation_qc_summary_inpatient:all",
            "qc_home:H1",
            "period_stats_last_7d:H1",
            "workstation_qc_summary_discharged:H1",
            "workstation_qc_summary_inpatient:H1",
        }
        with env["biz_engine"].connect() as conn:
            total_snaps = conn.execute(
                text("SELECT COUNT(*) FROM qc_home_snapshots")
            ).scalar_one()
        assert total_snaps == 8
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


# ---------------------------------------------------------------------------
# 6. Regression: save_last_test_summary, fail_stale_running_batch_jobs,
#    and same-length Chinese department rename watermark invalidation
# ---------------------------------------------------------------------------


def test_save_last_test_summary_and_fail_stale_running_batch_jobs_no_name_error(
    monkeypatch,
):
    """R2 回归：确保试跑保存与失联任务回收均无 NameError 且正常触发父任务刷新。"""
    _clear_all_caches()
    env = _create_dual_db_env(with_snapshot_table=True)
    try:
        draft_md = sa.MetaData()
        drafts = sa.Table(
            "custom_qc_rule_drafts",
            draft_md,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("created_by", sa.String(64), nullable=False),
            sa.Column("last_test_summary", sa.Text),
            sa.Column("updated_at", sa.DateTime, nullable=False),
        )
        draft_md.create_all(bind=env["biz_engine"])
        env["ws"]._draft_table = drafts
        now_dt = datetime(2026, 12, 24, 6, 0, 0)
        expired_until = (now_dt - timedelta(minutes=10)).isoformat()

        with env["biz_engine"].begin() as conn:
            conn.execute(
                drafts.insert().values(
                    id="draft-r2",
                    created_by="tester",
                    last_test_summary=None,
                    updated_at=now_dt,
                )
            )
            conn.execute(
                env["jobs"].insert().values(
                    id="stale-leaf-1",
                    draft_id="draft-r2",
                    rule_code="LX0609",
                    rule_name="LX0609",
                    scene="final",
                    scope="final",
                    status="running",
                    filters_json=json.dumps(
                        {
                            "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
                            "rule_set_version": workspace.RULE_SET_VERSION,
                            workspace.LX0609_ATTEMPT_FILTER_KEY: "att-1",
                            workspace.LX0609_LEASE_FILTER_KEY: 1,
                        },
                        ensure_ascii=False,
                    ),
                    record_ids_json=json.dumps(["V1"]),
                    summary_json=json.dumps({"progress": {"step_key": "running"}}),
                    items_json=None,
                    failed_records_json=None,
                    error_message=None,
                    created_by="tester",
                    created_at=now_dt - timedelta(hours=1),
                    started_at=now_dt - timedelta(hours=1),
                    finished_at=None,
                    updated_at=now_dt - timedelta(minutes=20),
                    total_records=1,
                    success_count=0,
                    failed_count=0,
                    issue_records=0,
                    compliant_records=0,
                    total_tokens=0,
                    total_processing_time=0.0,
                    job_kind="leaf",
                    parent_job_id="parent-job-r2",
                )
            )

        monkeypatch.setattr(workspace, "_session", env["factory"])
        monkeypatch.setattr(workspace, "_now_utc", lambda: now_dt)

        # 1) save_last_test_summary must commit cleanly with no NameError
        env["ws"].save_last_test_summary(
            draft_id="draft-r2",
            created_by="tester",
            summary={"passed": True, "score": 100},
        )
        with env["biz_engine"].connect() as conn:
            saved_json = conn.execute(
                text("SELECT last_test_summary FROM custom_qc_rule_drafts WHERE id = 'draft-r2'")
            ).scalar_one()
        assert json.loads(saved_json) == {"passed": True, "score": 100}

        # 2) fail_stale_luxian_0609_running_jobs must mark stale job failed and refresh parent without NameError
        refreshed_parents: list[str] = []
        monkeypatch.setattr(
            env["ws"],
            "refresh_parent_batch_job",
            lambda *, parent_job_id=None: refreshed_parents.append(str(parent_job_id)),
        )
        failed_ids = env["ws"].fail_stale_luxian_0609_running_jobs(stale_before=now_dt)
        assert failed_ids == ("stale-leaf-1",)
        assert refreshed_parents == ["parent-job-r2"]
        with env["biz_engine"].connect() as conn:
            stale_status = conn.execute(
                text("SELECT status FROM custom_qc_batch_jobs WHERE id = 'stale-leaf-1'")
            ).scalar_one()
        assert stale_status == "failed"
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


def test_sqlite_cdm_watermark_detects_same_length_chinese_department_rename(
    monkeypatch,
):
    """R2 加固：等长中文科室改名（内科一 -> 内科二 / 心内科 -> 心外科）必须立刻使 SQLite 水位与快照失效。"""
    _clear_all_caches()
    env = _create_dual_db_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env["cdm_engine"])
    try:
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            name="张三",
            dept_name="内科一",
            doctor="张医生",
        )
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P2",
            visit_id="V2",
            name="李四",
            dept_name="心内科",
            doctor="李医生",
        )
        svc = env["service"]

        # Warm L1 + L2 snapshot
        before = svc.get_luxian_0609_home()
        assert before["department_options"] == ["内科一", "心内科"]

        # 1) Same-length suffix rename: 内科一 -> 内科二 (same first char, same length, different last char)
        with env["cdm_engine"].begin() as conn:
            conn.execute(text("UPDATE cdm.admission_record SET dept_name = '内科二' WHERE visit_id = 'V1'"))
            conn.execute(text("UPDATE cdm.discharge_record SET dept_name = '内科二' WHERE visit_id = 'V1'"))

        after_suffix = svc.get_luxian_0609_home()
        assert after_suffix["department_options"] == ["内科二", "心内科"]

        # 2) Same-length middle-char rename: 心内科 -> 心外科 (same first & last char, different middle char)
        with env["cdm_engine"].begin() as conn:
            conn.execute(text("UPDATE cdm.admission_record SET dept_name = '心外科' WHERE visit_id = 'V2'"))
            conn.execute(text("UPDATE cdm.discharge_record SET dept_name = '心外科' WHERE visit_id = 'V2'"))

        after_mid = svc.get_luxian_0609_home()
        assert after_mid["department_options"] == ["内科二", "心外科"]
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


def test_ordinary_receipt_watermark_casts_pg_uuid_and_bigint_and_scopes_epoch():
    """PG16 回归：sync_delivery.receipt/contract 中 source_epoch(uuid) 与 activation/generation(bigint)
    必须显式 CAST(... AS TEXT) 后再 COALESCE，且有效 UUID epoch 走 (source_epoch, interface_name) 索引过滤。"""
    executed: list[tuple[str, Any]] = []

    class _FakeResult:
        def __init__(self, row):
            self._row = row

        def first(self):
            return self._row

    class _FakeConn:
        def execute(self, stmt, params=None):
            sql = str(stmt)
            executed.append((sql, params))
            if "FROM sync_delivery.receipt" in sql:
                return _FakeResult((120, 999999, 12345))
            return _FakeResult((2, 888888, 6789))

    epoch = "7cecd40f-047d-4458-b964-8741d0ea7399"
    wm = snap_store._read_ordinary_receipt_watermark(
        _FakeConn(),
        dialect_name="postgresql",
        source_epoch=epoch,
    )
    assert wm == (("120", "999999", "12345"), ("2", "888888", "6789"))
    assert len(executed) == 2

    receipt_sql, receipt_params = executed[0]
    contract_sql, contract_params = executed[1]
    for sql in (receipt_sql, contract_sql):
        assert "COALESCE(source_epoch, '')" not in sql
        assert "COALESCE(activation, '')" not in sql
        assert "COALESCE(CAST(source_epoch AS TEXT), '')" in sql
        assert "COALESCE(CAST(activation AS TEXT), '')" in sql
    assert "COALESCE(CAST(generation AS TEXT), '')" in receipt_sql
    assert "source_epoch = CAST(:epoch AS uuid)" in receipt_sql
    assert receipt_params == {"epoch": epoch}
    assert contract_params is None

    # Non-UUID epoch safely falls back to interface-only filter without raising
    executed.clear()
    wm_fallback = snap_store._read_ordinary_receipt_watermark(
        _FakeConn(),
        dialect_name="postgresql",
        source_epoch="not-a-uuid",
    )
    assert wm_fallback == (("120", "999999", "12345"), ("2", "888888", "6789"))
    assert "CAST(:epoch AS uuid)" not in executed[0][0]
    assert executed[0][1] is None

    # Non-PG dialects stay fail-closed
    assert snap_store._read_ordinary_receipt_watermark(_FakeConn(), dialect_name="sqlite") is None


def test_read_or_compute_analytics_snapshot_two_tier_hit_and_invalidation(monkeypatch):
    _clear_all_caches()
    env = _create_dual_db_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env["cdm_engine"])
    from app.database import connection as db_conn

    monkeypatch.setattr(db_conn, "SessionLocal", env["factory"])
    try:
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            name="张三",
            dept_name="心内科",
            doctor="张医生",
        )
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-report-1",
            ts=datetime(2026, 12, 26, 1, 0, 0),
            records=[("H1", "P1", "V1", [("LX0609-01", "non_compliant")])],
        )

        calls = {"demo": 0, "admin": 0}

        def _compute_demo():
            calls["demo"] += 1
            return {"role": "demo", "seq": calls["demo"]}

        def _compute_admin():
            calls["admin"] += 1
            return {"role": "admin", "seq": calls["admin"]}

        # 1. Cold compute writes L1 + L2
        r1 = snap_store.read_or_compute_analytics_snapshot(
            view_kind="record_quality_summary",
            filter_params={"scene": "final", "is_demo": True},
            institute_id="H1",
            extra_tables=("qc_record_reviews",),
            compute_fn=_compute_demo,
        )
        assert r1 == {"role": "demo", "seq": 1}
        assert calls["demo"] == 1

        # 2. L1 hit avoids recomputation
        r2 = snap_store.read_or_compute_analytics_snapshot(
            view_kind="record_quality_summary",
            filter_params={"scene": "final", "is_demo": True},
            institute_id="H1",
            extra_tables=("qc_record_reviews",),
            compute_fn=_compute_demo,
        )
        assert r2 == {"role": "demo", "seq": 1}
        assert calls["demo"] == 1

        # 3. Demo vs super-admin isolated by filter_params.is_demo
        r_admin = snap_store.read_or_compute_analytics_snapshot(
            view_kind="record_quality_summary",
            filter_params={"scene": "final", "is_demo": False},
            institute_id="H1",
            extra_tables=("qc_record_reviews",),
            compute_fn=_compute_admin,
        )
        assert r_admin == {"role": "admin", "seq": 1}
        assert calls["admin"] == 1

        # 4. Simulate restart (clear L1) -> L2 DB hit still avoids recomputation
        snap_store.clear_qc_home_snapshot_caches()
        r3 = snap_store.read_or_compute_analytics_snapshot(
            view_kind="record_quality_summary",
            filter_params={"scene": "final", "is_demo": True},
            institute_id="H1",
            extra_tables=("qc_record_reviews",),
            compute_fn=_compute_demo,
        )
        assert r3 == {"role": "demo", "seq": 1}
        assert calls["demo"] == 1

        # 5. New completed QC job advances watermark -> immediate recompute
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-report-2",
            ts=datetime(2026, 12, 26, 2, 0, 0),
            records=[("H1", "P1", "V1", [("LX0609-01", "compliant")])],
        )
        r4 = snap_store.read_or_compute_analytics_snapshot(
            view_kind="record_quality_summary",
            filter_params={"scene": "final", "is_demo": True},
            institute_id="H1",
            extra_tables=("qc_record_reviews",),
            compute_fn=_compute_demo,
        )
        assert r4 == {"role": "demo", "seq": 2}
        assert calls["demo"] == 2
    finally:
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


def test_special_record_reports_router_enters_snapshot_by_default_and_bypasses_when_patched(
    monkeypatch,
):
    from datetime import date
    from fastapi import HTTPException
    from app.routers import special_record_reports as sr_router
    from app.services import special_record_report_source_service as sr_source
    from app.services.defect_rectification_service import RectificationError

    captured: list[dict] = []
    auth_calls: list[tuple[str, str]] = []

    def _fake_authorize(actor, inst_id, *, session_factory=None):
        auth_calls.append((actor, inst_id))
        if actor == "foreign-mgr" and inst_id == "H1":
            raise RectificationError("无权访问其他机构", 403)
        return str(inst_id).strip()

    def _fake_snapshot(**kwargs):
        captured.append(kwargs)
        return {"summary": {"record_total": 3}, "types": []}

    monkeypatch.setattr(sr_source, "authorize_for_snapshot", _fake_authorize)
    monkeypatch.setattr(
        snap_store, "read_or_compute_analytics_snapshot", _fake_snapshot
    )
    params = {
        "institute_id": "H1",
        "discharged_from": date(2026, 12, 1),
        "discharged_to": date(2026, 12, 26),
        "department": None,
        "record_type": None,
        "record_type_state": "positive",
        "grade": None,
        "rule_id": None,
    }
    demo_user = {
        "id": "demo-user-1",
        "role": "qc_manager",
        "is_demo_account": True,
        "institute_id": "H1",
    }

    # 1. Default unpatched bound method authorizes upfront and enters snapshot with extra_cdm_tables
    resp = sr_router.summary(params=params, user=demo_user)
    assert resp["success"] is True
    assert auth_calls == [("demo-user-1", "H1")]
    assert len(captured) == 1
    assert captured[0]["view_kind"] == "special_records_summary"
    assert "sync_config_registry" in captured[0]["extra_tables"]
    assert "qc_scoring_groups" in captured[0]["extra_tables"]
    assert "qc_rule_set_versions" in captured[0]["extra_tables"]
    assert set(captured[0]["extra_cdm_tables"]) == {
        "death_record",
        "daily_death_record",
        "mr_customize",
        "consultation_record",
        "bloodtrans_record",
        "surgery_record",
        "mr_surgery",
    }
    assert captured[0]["filter_params"]["is_demo"] is True

    # 2. P0-5: Unauthorized roles (doctor / qc_staff) and foreign-institute manager MUST get 403 BEFORE snapshot!
    for bad_user in (
        {"id": "doc-1", "role": "doctor", "roles": ["doctor"], "institute_id": "H1"},
        {"id": "staff-1", "role": "qc_staff", "roles": ["qc_staff"], "institute_id": "H1"},
        {"id": "foreign-mgr", "role": "qc_manager", "roles": ["qc_manager"], "institute_id": "H2"},
    ):
        with pytest.raises(HTTPException) as exc_403:
            sr_router.summary(params=params, user=bad_user)
        assert exc_403.value.status_code == 403
    # Snapshot must NEVER have been invoked for any unauthorized caller!
    assert len(captured) == 1

    # 3. Monkeypatching service.report MUST bypass snapshot
    direct_calls: list[dict] = []

    def _fake_report(actor, **kwargs):
        direct_calls.append({"actor": actor, **kwargs})
        return {"summary": {"record_total": 1}, "types": [], "_records": []}

    monkeypatch.setattr(sr_router.service, "report", _fake_report)
    resp2 = sr_router.summary(params=params, user=demo_user)
    assert resp2["success"] is True
    assert len(captured) == 1
    assert len(direct_calls) == 1


def test_special_record_reports_warm_snapshot_blocks_unauthorized_doctor_and_qc_staff_403(
    monkeypatch,
):
    """P0-5 端到端回归：真实热快照已写入 L1+L2 时，doctor/qc_staff/跨院账号访问 summary 必须返回 403，绝不可命中热快照。"""
    from datetime import date
    from fastapi import HTTPException
    from app.database import connection as db_conn
    from app.database.models.v36_reports import SysUser
    from app.routers import special_record_reports as sr_router
    from app.services import special_record_report_source_service as sr_source

    _clear_all_caches()
    env = _create_dual_db_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env["cdm_engine"])
    monkeypatch.setattr(db_conn, "SessionLocal", env["factory"])
    monkeypatch.setattr(sr_source, "SessionLocal", env["factory"])
    try:
        SysUser.__table__.create(env["biz_engine"])
        with env["factory"].begin() as session:
            session.add_all(
                [
                    SysUser(
                        id="mgr-h1",
                        username="mgr_h1",
                        display_name="H1质控主任",
                        role="qc_manager",
                        institute_id="H1",
                        is_active=True,
                    ),
                    SysUser(
                        id="mgr-h2",
                        username="mgr_h2",
                        display_name="H2质控主任",
                        role="qc_manager",
                        institute_id="H2",
                        is_active=True,
                    ),
                    SysUser(
                        id="doc-h1",
                        username="doc_h1",
                        display_name="H1医生",
                        role="doctor",
                        institute_id="H1",
                        is_active=True,
                    ),
                    SysUser(
                        id="staff-h1",
                        username="staff_h1",
                        display_name="H1质控员",
                        role="qc_staff",
                        institute_id="H1",
                        is_active=True,
                    ),
                ]
            )
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            name="张三",
            dept_name="心内科",
        )
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-sr-rbac",
            ts=datetime(2026, 12, 26, 3, 0, 0),
            records=[("H1", "P1", "V1", [("LX0609-01", "non_compliant")])],
        )

        params = {
            "institute_id": "H1",
            "discharged_from": date(2026, 12, 1),
            "discharged_to": date(2026, 12, 26),
            "department": None,
            "record_type": None,
            "record_type_state": "positive",
            "grade": None,
            "rule_id": None,
        }

        # Pre-warm L1 + L2 snapshot directly for special_records_summary (H1, is_demo=True & False)
        for is_demo_flag in (True, False):
            snap_store.read_or_compute_analytics_snapshot(
                view_kind="special_records_summary",
                department=None,
                institute_id="H1",
                case_scope=None,
                extra_tables=sr_router._SPECIAL_REPORT_EXTRA_WATERMARK_TABLES,
                extra_cdm_tables=sr_router._SPECIAL_REPORT_EXTRA_CDM_TABLES,
                filter_params={
                    "institute_id": "H1",
                    "discharged_from": "2026-12-01",
                    "discharged_to": "2026-12-26",
                    "department": "",
                    "record_type": "",
                    "record_type_state": "positive",
                    "grade": "",
                    "rule_id": "",
                    "is_demo": is_demo_flag,
                },
                compute_fn=lambda flag=is_demo_flag: {
                    "summary": {"record_total": 7, "from_warm_cache": True},
                    "is_demo_flag": flag,
                },
            )

        # Authorized H1 qc_manager hits the warm snapshot -> 200
        ok = sr_router.summary(
            params=params,
            user={"id": "mgr-h1", "roles": ["qc_manager"], "institute_id": "H1"},
        )
        assert ok["success"] is True
        assert ok["data"]["summary"]["from_warm_cache"] is True

        # Unauthorized doctor / qc_staff / H2 manager MUST be blocked with 403 even with warm L1+L2 snapshot!
        # Also test forged JWT role claiming qc_manager for a DB doctor -> persistent DB check blocks 403!
        for bad_user in (
            {"id": "doc-h1", "roles": ["doctor"], "institute_id": "H1"},
            {"id": "doc-h1", "roles": ["qc_manager"], "institute_id": "H1"},
            {"id": "staff-h1", "roles": ["qc_staff"], "institute_id": "H1"},
            {"id": "mgr-h2", "roles": ["qc_manager"], "institute_id": "H2"},
        ):
            with pytest.raises(HTTPException) as exc:
                sr_router.summary(params=params, user=bad_user)
            assert exc.value.status_code == 403
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


def test_extra_tables_watermark_detects_in_place_updates_and_fails_closed():
    """P0-7 & P2-2: 无 updated_at 表的原地 UPDATE 必须改变水位；探测异常必须 fail-closed 返回 None。"""
    env = _create_dual_db_env(with_snapshot_table=True)
    try:
        with env["biz_engine"].begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE no_updated_at_tbl (id INTEGER PRIMARY KEY, label TEXT, score REAL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO no_updated_at_tbl (id, label, score) VALUES (1, 'alpha', 2.0), (2, 'beta', 3.0)"
                )
            )
        with env["factory"]() as session:
            wm1 = snap_store._read_extra_tables_watermark(
                session, ("no_updated_at_tbl", "nonexistent_tbl")
            )
        assert wm1 is not None
        assert wm1[0][0] == "no_updated_at_tbl" and wm1[0][1] == 2 and wm1[0][2] != ""
        assert wm1[1] == ("nonexistent_tbl", 0, "")

        # In-place UPDATE of same-length value with no row count change MUST change watermark!
        with env["biz_engine"].begin() as conn:
            conn.execute(
                text("UPDATE no_updated_at_tbl SET label = 'gamma', score = 5.0 WHERE id = 1")
            )
        with env["factory"]() as session:
            wm2 = snap_store._read_extra_tables_watermark(
                session, ("no_updated_at_tbl", "nonexistent_tbl")
            )
        assert wm2 is not None
        assert wm2[0][1] == 2
        assert wm2[0][2] != wm1[0][2]

        # P2-2: Unexpected probe error MUST return None (fail-closed), NEVER a constant (-1, "err") sentinel!
        class _BrokenSession:
            def get_bind(self):
                return env["biz_engine"]

            def begin_nested(self):
                raise RuntimeError("simulated DB failure")

        wm_err = snap_store._read_extra_tables_watermark(
            _BrokenSession(), ("no_updated_at_tbl",)
        )
        assert wm_err is None
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


def test_cdm_watermark_skips_ungranted_inpat_cols_and_handles_extra_cdm_42501(
    monkeypatch, caplog
):
    """P1-2 & P0-7: inpat_registration 仅探测已授权列；extra_cdm_tables 遇 PG 42501 优雅跳过且不中断水位。"""
    import logging
    from types import SimpleNamespace

    _clear_all_caches()
    env = _create_dual_db_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env["cdm_engine"])
    try:
        with env["cdm_engine"].begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE cdm.inpat_registration (
                        institute_id TEXT,
                        patient_id TEXT,
                        visit_id TEXT,
                        name TEXT,
                        discharge_dept_name TEXT,
                        admission_dept_name TEXT,
                        update_time TEXT,
                        last_modified_datetime TEXT,
                        discharge_datetime TEXT,
                        admission_datetime TEXT,
                        record_status TEXT,
                        doc_status TEXT,
                        status TEXT,
                        is_deleted INTEGER
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE cdm.death_record (
                        institute_id TEXT,
                        patient_id TEXT,
                        visit_id TEXT,
                        death_datetime TEXT,
                        update_time TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE cdm.mr_surgery (
                        institute_id TEXT,
                        patient_id TEXT,
                        visit_id TEXT,
                        surgery_begin_datetime TEXT
                    )
                    """
                )
            )
            conn.execute(
                text(
                    "INSERT INTO cdm.death_record VALUES ('H1', 'P1', 'V1', '2026-12-20 10:00:00', '2026-12-20 10:05:00')"
                )
            )

        executed_sql: list[str] = []

        @event.listens_for(env["cdm_engine"], "before_cursor_execute")
        def _cap(_c, _cur, stmt, _p, _ctx, _m):
            executed_sql.append(stmt)

        with env["factory"]() as session:
            wm1 = snap_store.read_cdm_home_watermark(
                session,
                extra_cdm_tables=("death_record", "daily_death_record", "mr_surgery"),
            )
        assert wm1 is not None

        inpat_queries = [s for s in executed_sql if "inpat_registration" in s and "SELECT" in s.upper()]
        assert inpat_queries
        for sql in inpat_queries:
            for forbidden in ("record_status", "doc_status", "status", "is_deleted"):
                assert forbidden not in sql

        # Mutating death_record must invalidate extra_cdm_tables watermark!
        with env["cdm_engine"].begin() as conn:
            conn.execute(
                text(
                    "UPDATE cdm.death_record SET update_time = '2026-12-21 12:00:00' WHERE visit_id = 'V1'"
                )
            )
        with env["factory"]() as session:
            wm2 = snap_store.read_cdm_home_watermark(
                session,
                extra_cdm_tables=("death_record", "daily_death_record", "mr_surgery"),
            )
        assert wm2 is not None and wm2 != wm1

        # Simulate PG 42501 on cdm.mr_surgery inside _read_extra_cdm_tables_watermark
        orig_connect = env["cdm_engine"].connect

        class _Denied42501Conn:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *a):
                return self._inner.__exit__(*a)

            def begin_nested(self):
                return self._inner.begin_nested()

            def execute(self, stmt, *a, **kw):
                if "mr_surgery" in str(stmt):
                    raise sa.exc.ProgrammingError(
                        str(stmt), {}, SimpleNamespace(pgcode="42501")
                    )
                return self._inner.execute(stmt, *a, **kw)

        monkeypatch.setattr(
            env["cdm_engine"],
            "connect",
            lambda: _Denied42501Conn(orig_connect()),
        )
        with env["factory"]() as session:
            wm_skip = snap_store.read_cdm_home_watermark(
                session,
                extra_cdm_tables=("death_record", "mr_surgery"),
            )
        assert wm_skip is not None

        # Unexpected failure must log warning (not silently swallow) and return None
        monkeypatch.setattr(
            env["cdm_engine"],
            "connect",
            lambda: (_ for _ in ()).throw(RuntimeError("cdm network lost")),
        )
        with caplog.at_level(logging.WARNING, logger=snap_store.__name__):
            with env["factory"]() as session:
                assert snap_store.read_cdm_home_watermark(session) is None
        assert any("cdm_home_watermark_failed" in rec.message for rec in caplog.records)
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


def test_special_record_load_sources_survives_pg_42501_on_excluded_tables():
    """P0-4: _load_sources_from_bind 在 medqc_cdm_ro 遇到 42501（mr_surgery/mr_customize/daily_death_record）
    时必须通过 SAVEPOINT 优雅降级为 None，不得抛出 503，且已授权表正常返回。"""
    from types import SimpleNamespace
    from app.services import special_record_report_source_service as sr_source

    engine = sa.create_engine("sqlite://")
    md = sa.MetaData()
    for tname, extra_col in (
        ("death_record", sa.Column("death_datetime", sa.String)),
        ("daily_death_record", sa.Column("death_datetime", sa.String)),
        ("mr_customize", sa.Column("criticalcare_record_sign", sa.String)),
        ("mr_surgery", sa.Column("surgery_begin_datetime", sa.String)),
    ):
        sa.Table(
            tname,
            md,
            *(sa.Column(k, sa.String) for k in sr_source.COORDINATES),
            extra_col,
        )
    md.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO death_record VALUES ('H1', 'P1', 'V1', '2026-12-20T10:00:00')"
            )
        )

    denied_tables = {"daily_death_record", "mr_customize", "mr_surgery"}
    savepoint_count = 0

    class _RestrictedExecutor:
        def __init__(self, inner):
            self._inner = inner

        def begin_nested(self):
            nonlocal savepoint_count
            savepoint_count += 1
            return self._inner.begin_nested()

        def execute(self, stmt, *a, **kw):
            sql = str(stmt)
            if any(t in sql for t in denied_tables):
                raise sa.exc.ProgrammingError(
                    sql, {}, SimpleNamespace(pgcode="42501")
                )
            return self._inner.execute(stmt, *a, **kw)

    try:
        with engine.connect() as conn:
            wrapped = _RestrictedExecutor(conn)
            loaded = sr_source._load_sources_from_bind(
                wrapped, conn, {("H1", "P1", "V1")}, schema=None
            )
        assert savepoint_count >= 4
        case_sources = loaded[("H1", "P1", "V1")]
        assert len(case_sources["death_record"]) == 1
        assert case_sources["daily_death_record"] is None
        assert case_sources["mr_customize"] is None
        assert case_sources["mr_surgery"] is None
    finally:
        engine.dispose()


def test_query_service_skips_snapshot_read_when_visible_demos_truthy(monkeypatch):
    """P1-5: 单库开启 visible_demos 时，workstation_qc_summary 必须跳过快照读取，与写入条件严格对称。"""
    from app.database.models.cdm import (
        HospitalizationStatusProjection,
        InpatRegistration,
        MedicalRecordFrontpage,
    )
    from app.services import frontpage_settings as fp_settings
    from app.services.medical_records import query_service as qs

    _clear_all_caches()
    engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    MedicalRecordFrontpage.__table__.create(engine)
    InpatRegistration.__table__.create(engine)
    HospitalizationStatusProjection.__table__.create(engine)
    factory = sessionmaker(bind=engine)

    monkeypatch.setattr(clinical, "configured", lambda: False)
    monkeypatch.setattr(qs, "_load_latest_luxian_0609_qc_summaries", lambda *a, **kw: {})
    # Enable demo records even when real records exist (visible_demos truthy!)
    monkeypatch.setattr(fp_settings, "_is_production_env", lambda: False)
    demo_enabled_settings = fp_settings.FrontpageExtractionSettings(
        include_demo_records=True,
        auto_hide_demo_when_real_data=False,
    )
    monkeypatch.setattr(
        fp_settings,
        "load_frontpage_settings",
        lambda: (demo_enabled_settings, "test"),
    )
    # get_workstation_data captures default arg load_frontpage_settings at def-time,
    # so patch the underlying storage loader used inside load_frontpage_settings.
    monkeypatch.setattr(
        fp_settings,
        "_read_settings_payload",
        lambda: {
            "include_demo_records": True,
            "auto_hide_demo_when_real_data": False,
        },
        raising=False,
    )
    # Also ensure load_frontpage_settings itself returns demo_enabled_settings via env/path
    import tempfile, os
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        json.dump(
            {
                "include_demo_records": True,
                "auto_hide_demo_when_real_data": False,
            },
            tf,
        )
        settings_path = tf.name
    monkeypatch.setenv("MEDQC_FRONTPAGE_SETTINGS_PATH", settings_path)

    snap_reads: list[dict] = []
    monkeypatch.setattr(
        snap_store,
        "build_workstation_qc_summary_snapshot_context",
        lambda *a, **kw: (snap_reads.append(kw) or {"db_scope": "x", "snapshot_key": "k", "business_watermark": "b", "cdm_watermark": "c"}),
    )
    monkeypatch.setattr(
        snap_store,
        "load_qc_home_snapshot",
        lambda *a, **kw: {"cached_stale": True},
    )

    try:
        res = qs.get_workstation_data(
            hospital_status="all",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=factory,
        )
        assert snap_reads == []
        assert "cached_stale" not in (res.get("qc_summary") or {})
    finally:
        try:
            os.remove(settings_path)
        except OSError:
            pass
        engine.dispose()
