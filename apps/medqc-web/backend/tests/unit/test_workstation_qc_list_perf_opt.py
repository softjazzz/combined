"""Offline unit tests for Running/Final QC record-list performance optimizations:
1. Per-Engine CDM table reflection caching in ``clinical_case_catalog.catalog()``
   with ``weakref.finalize`` cleanup and ``catalog.cache_clear()`` support.
2. L1+L2 watermark snapshot acceleration for ``POST /workstation/qc-summary``
   (both independent CDM and single-DB modes):
   - Zero CDM/envelope scan on ``record_keys=[]`` snapshot hits;
   - Page-only lookup (<=15 rows) on ``record_keys=[...]`` snapshot hits;
   - Restart survival via L2 ``qc_home_snapshots`` DB row;
   - Graceful degradation when ``qc_home_snapshots`` table is unmigrated;
   - 100% field-by-field parity between cold compute and snapshot hits;
   - Immediate invalidation on new QC completion & CDM mutation;
   - Strict isolation across ``all``, ``InstituteCaseScope``, ``DepartmentCaseScope``,
     ``DoctorCaseScope``, ``OrdinaryBrowseScope``, ``keyword``/``doctor``/date-range
     filters, and ``qc_projection_loader`` stubs.
3. Warmup coverage for default ``discharged`` & ``inpatient`` workstation summaries.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlalchemy as sa
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import clinical_connection as clinical
from app.database.models.cdm import (
    HospitalizationStatusProjection,
    MedicalRecordFrontpage as MR,
)
from app.services import (
    clinical_case_catalog,
    clinical_read,
    clinical_sources,
    custom_qc_workspace_service as workspace,
)
from app.services.case_identity import CaseRef
from app.services.doctor_case_scope import DepartmentCaseScope, DoctorCaseScope
from app.services.medical_records import query_service
from app.services.medical_records.detail_service import InstituteCaseScope
from app.services.ordinary_case_owner import OrdinaryBrowseScope
from app.services.workstation import qc_home_snapshot_store as snap_store
from app.services.workstation.worklist_service import (
    clear_luxian_0609_analytics_caches,
    clear_luxian_0609_home_caches,
)


_ORIG_WORKSPACE_SERVICE_CLS = workspace.CustomQCWorkspaceService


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
            _ORIG_WORKSPACE_SERVICE_CLS._envelope_item_from_rule_result(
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


def _create_dual_env(*, with_snapshot_table: bool = True):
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
                CREATE TABLE cdm.mr (
                    institute_id TEXT,
                    patient_id TEXT,
                    visit_id TEXT,
                    name TEXT,
                    mr_no TEXT,
                    discharge_dept_name TEXT,
                    attending_physician_sign TEXT,
                    admission_datetime TEXT,
                    discharge_datetime TEXT
                )
                """
            )
        )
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
    return {
        "biz_engine": biz_engine,
        "cdm_engine": cdm_engine,
        "jobs": jobs,
        "envelopes": envelopes,
        "factory": factory,
        "ws": ws,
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
    discharged: bool = True,
    ts: str = "2026-12-20 09:00:00",
) -> None:
    with cdm_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cdm.admission_record VALUES (:inst, :pat, :vis, :name, :mr, :dept, :doc, :ts, :ts)"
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
        if discharged:
            conn.execute(
                text(
                    "INSERT INTO cdm.discharge_record VALUES (:inst, :pat, :vis, :name, :dept, :ts, :ts)"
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
    refs = [{"institute_id": i, "patient_id": p, "visit_id": v} for i, p, v, _ in records]
    vids = [v for _, _, v, _ in records]
    rids = sorted({rid for _, _, _, rules in records for rid, _ in rules})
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
                filters_json=json.dumps(
                    {
                        "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
                        "rule_set_version": workspace.RULE_SET_VERSION,
                        "selected_rule_ids": rids,
                        "record_refs": refs,
                    },
                    ensure_ascii=False,
                ),
                record_ids_json=json.dumps(vids),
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
                issue_records=sum(1 for _, _, _, r in records if any(st == "non_compliant" for _, st in r)),
                compliant_records=sum(1 for _, _, _, r in records if all(st != "non_compliant" for _, st in r)),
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
                    record_id=vis,
                    rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
                    rule_set_version=workspace.RULE_SET_VERSION,
                    result_count=len(rules),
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


def _clear_all_caches():
    clear_luxian_0609_analytics_caches()
    clear_luxian_0609_home_caches()
    workspace.clear_luxian_0609_summary_caches()
    clinical_case_catalog.catalog.cache_clear()


def _bind_independent_cdm(monkeypatch, env):
    monkeypatch.setattr(clinical, "configured", lambda: True)
    monkeypatch.setattr(clinical, "get_engine", lambda: env["cdm_engine"])
    monkeypatch.setattr(
        clinical,
        "current_selection",
        lambda: {"id": "independent_cdm", "version": 1, "binding": "test-cdm"},
    )
    monkeypatch.setattr(clinical_sources, "job_matches", lambda _filters: True)
    monkeypatch.setattr(
        workspace,
        "CustomQCWorkspaceService",
        lambda readonly=True: env["ws"],
    )


# ---------------------------------------------------------------------------
# 1. Per-Engine CDM table reflection cache in clinical_case_catalog.catalog()
# ---------------------------------------------------------------------------


def test_catalog_caches_reflected_tables_per_engine_across_variants_and_watermarks(
    monkeypatch,
):
    _clear_all_caches()
    env = _create_dual_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env)
    try:
        reflected_tables: list[str] = []
        orig_table = snap_store.Table

        def _tracked_table(name, *args, **kwargs):
            if kwargs.get("autoload_with") is not None:
                reflected_tables.append(str(name))
            return orig_table(name, *args, **kwargs)

        monkeypatch.setattr(snap_store, "Table", _tracked_table)

        # Call catalog(include_frontpage=False), then catalog(include_frontpage=True),
        # then read_cdm_home_watermark -> admission_record & discharge_record reflected ONLY ONCE!
        clinical_case_catalog.catalog(env["cdm_engine"], include_frontpage=False)
        clinical_case_catalog.catalog(env["cdm_engine"], include_frontpage=True)
        with env["factory"]() as session:
            assert snap_store.read_cdm_home_watermark(session) is not None

        assert reflected_tables.count("admission_record") == 1
        assert reflected_tables.count("discharge_record") == 1
        assert reflected_tables.count("mr") == 1

        # Clearing catalog caches also clears reflected tables so fresh reflection occurs if requested
        clinical_case_catalog.catalog.cache_clear()
        clinical_case_catalog.catalog(env["cdm_engine"], include_frontpage=False)
        assert reflected_tables.count("admission_record") == 2
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


# ---------------------------------------------------------------------------
# 2. Independent CDM qc_summary L1+L2 watermark snapshots, parity & isolation
# ---------------------------------------------------------------------------


def test_independent_cdm_qc_summary_snapshot_hit_restart_invalidation_and_isolation(
    monkeypatch,
):
    _clear_all_caches()
    env = _create_dual_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env)
    try:
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            name="张三",
            dept_name="心内科",
            doctor="张医生",
            discharged=True,
        )
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P2",
            visit_id="V2",
            name="李四",
            dept_name="骨科",
            doctor="李医生",
            discharged=True,
        )
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H2",
            patient_id="P3",
            visit_id="V3",
            name="王五",
            dept_name="普外科",
            doctor="王医生",
            discharged=True,
        )
        ts = datetime(2026, 12, 24, 8, 0, 0)
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-list-1",
            ts=ts,
            records=[
                ("H1", "P1", "V1", [("LX0609-01-01-01", "non_compliant")]),
                ("H2", "P3", "V3", [("LX0609-06-01-04", "compliant")]),
            ],
        )

        cdm_union_scans: list[str] = []
        biz_envelope_scans: list[str] = []

        @event.listens_for(env["cdm_engine"], "before_cursor_execute")
        def _cap_cdm(_c, _cur, stmt, _p, _ctx, _m):
            if "UNION ALL" in stmt and "sqlite_master" not in stmt:
                cdm_union_scans.append(stmt)

        @event.listens_for(env["biz_engine"], "before_cursor_execute")
        def _cap_biz(_c, _cur, stmt, _p, _ctx, _m):
            if "envelope_json" in stmt:
                biz_envelope_scans.append(stmt)

        # 1) Cold Stage-2 totals request (record_keys=[]) populates L1 & L2 snapshot
        cold_totals = query_service.get_workstation_data(
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert cold_totals == {
            "qc_summary": {
                "total_records": 3,
                "ready_records": 2,
                "not_run_records": 1,
                "technical_error_records": 0,
                "status_counts": {"compliant": 1, "non_compliant": 1},
                "running_state": "unknown",
            },
            "records": [],
        }

        with env["biz_engine"].connect() as conn:
            snap_rows = conn.execute(
                text(
                    "SELECT COUNT(*) FROM qc_home_snapshots WHERE view_kind = 'workstation_qc_summary'"
                )
            ).scalar_one()
        assert snap_rows == 1

        # 2) L1 hot hit on record_keys=[] -> ZERO CDM catalog scans and ZERO envelope scans!
        cdm_union_scans.clear()
        biz_envelope_scans.clear()
        l1_totals = query_service.get_workstation_data(
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert l1_totals == cold_totals
        assert cdm_union_scans == []
        assert biz_envelope_scans == []

        # 3) Simulate process restart -> L2 DB hit with ZERO CDM catalog scans and ZERO envelope scans!
        clear_luxian_0609_home_caches()
        workspace.clear_luxian_0609_summary_caches()
        cdm_union_scans.clear()
        biz_envelope_scans.clear()
        l2_totals = query_service.get_workstation_data(
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert l2_totals == cold_totals
        assert cdm_union_scans == []
        assert biz_envelope_scans == []

        # 4) Legacy combined call (include_totals=True + explicit 1-row record_keys):
        #    uses cached qc_summary + loads ONLY the 1 requested row!
        ref_v1 = CaseRef("H1", "P1", "V1")
        combined = query_service.get_workstation_data(
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(ref_v1,),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert combined["qc_summary"] == cold_totals["qc_summary"]
        assert len(combined["records"]) == 1
        assert combined["records"][0]["recordKey"] == ref_v1.as_key()
        assert combined["records"][0]["latest_qc_summary"]["status_counts"] == {"non_compliant": 1}

        # 5) Strict scope isolation: H1 vs H2 vs DepartmentCaseScope vs DoctorCaseScope
        h1_totals = query_service.get_workstation_data(
            hospital_status="discharged",
            case_scope=InstituteCaseScope("H1"),
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        h2_totals = query_service.get_workstation_data(
            hospital_status="discharged",
            case_scope=InstituteCaseScope("H2"),
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        dept_totals = query_service.get_workstation_data(
            dept="心内科",
            hospital_status="discharged",
            case_scope=DepartmentCaseScope(institute_id="H1", department="心内科"),
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        doc_totals = query_service.get_workstation_data(
            hospital_status="discharged",
            case_scope=DoctorCaseScope(
                institute_id="H1",
                department="心内科",
                doctor_name="张医生",
                case_refs=(("H1", "P1", "V1"),),
            ),
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert h1_totals["qc_summary"]["total_records"] == 2
        assert h1_totals["qc_summary"]["ready_records"] == 1
        assert h2_totals["qc_summary"]["total_records"] == 1
        assert h2_totals["qc_summary"]["ready_records"] == 1
        assert dept_totals["qc_summary"]["total_records"] == 1
        assert doc_totals["qc_summary"]["total_records"] == 1

        # 6) Dynamic filters (keyword/doctor/qc_projection_loader) bypass snapshot and never pollute it
        kw_totals = query_service.get_workstation_data(
            keyword="张三",
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert kw_totals["qc_summary"]["total_records"] == 1
        stub_totals = query_service.get_workstation_data(
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            qc_projection_loader=lambda refs: {
                (r["institute_id"], r["patient_id"], r["visit_id"]): {"status": "technical_error"}
                for r in refs
            },
            session_factory=env["factory"],
        )
        assert stub_totals["qc_summary"]["technical_error_records"] == 3
        # Unfiltered global snapshot stays completely unpolluted
        still_all = query_service.get_workstation_data(
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert still_all == cold_totals

        # 7) New QC completion immediately invalidates snapshot!
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-list-2",
            ts=ts + timedelta(minutes=5),
            records=[("H1", "P2", "V2", [("LX0609-01-01-01", "non_compliant")])],
        )
        after_qc = query_service.get_workstation_data(
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert after_qc["qc_summary"]["ready_records"] == 3
        assert after_qc["qc_summary"]["not_run_records"] == 0
        assert after_qc["qc_summary"]["status_counts"]["non_compliant"] == 2

        # 8) OrdinaryBrowseScope fail-closed on non-PG (never serves stale cache)
        ordinary = OrdinaryBrowseScope(institute_id="本院", raw_institute="机构号", epoch="ep-1")
        with env["factory"]() as session:
            assert (
                snap_store.build_workstation_qc_summary_snapshot_context(
                    session,
                    hospital_status="discharged",
                    department=None,
                    case_scope=ordinary,
                )
                is None
            )
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


# ---------------------------------------------------------------------------
# 3. Single-DB mode qc_summary L1+L2 snapshot & graceful degradation
# ---------------------------------------------------------------------------


def test_single_db_qc_summary_snapshot_and_graceful_degradation(monkeypatch):
    _clear_all_caches()
    # Deliberately omit qc_home_snapshots table to also verify graceful L2->L1 degradation!
    env = _create_dual_env(with_snapshot_table=False)
    MR.__table__.create(env["biz_engine"])
    HospitalizationStatusProjection.__table__.create(env["biz_engine"])
    try:
        monkeypatch.setattr(clinical, "configured", lambda: False)
        monkeypatch.setattr(clinical_read, "clinical_read_schema", lambda: None)
        monkeypatch.setattr(clinical_sources, "job_matches", lambda _filters: True)
        monkeypatch.setattr(
            workspace,
            "CustomQCWorkspaceService",
            lambda readonly=True: env["ws"],
        )
        monkeypatch.setattr(
            query_service, "_workstation_discharge_summary_subquery", lambda _s: None
        )
        monkeypatch.setattr(
            query_service, "_load_indexed_registration_records", lambda *_a, **_kw: []
        )
        monkeypatch.setattr(
            query_service, "load_frontpage_settings", lambda: ({}, None)
        )
        monkeypatch.setattr(
            query_service, "should_include_demo_records", lambda _s, _c: False
        )

        with env["factory"]() as session:
            session.add_all(
                [
                    MR(
                        institute_id="H1",
                        patient_id="P1",
                        visit_id="V1",
                        name="甲",
                        discharge_dept_name="心内科",
                        admission_datetime=datetime(2026, 12, 1),
                        discharge_datetime=datetime(2026, 12, 5),
                    ),
                    MR(
                        institute_id="H1",
                        patient_id="P2",
                        visit_id="V2",
                        name="乙",
                        discharge_dept_name="骨科",
                        admission_datetime=datetime(2026, 12, 2),
                        discharge_datetime=None,
                    ),
                ]
            )
            session.commit()

        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-single-1",
            ts=datetime(2026, 12, 24, 9, 0, 0),
            records=[("H1", "P1", "V1", [("LX0609-01-01-01", "non_compliant")])],
        )

        # Even without qc_home_snapshots table, succeeds cleanly & caches in L1
        res1 = query_service.get_workstation_data(
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert res1["qc_summary"]["total_records"] == 1
        assert res1["qc_summary"]["ready_records"] == 1
        assert res1["qc_summary"]["status_counts"] == {"non_compliant": 1}

        envelope_queries: list[str] = []

        @event.listens_for(env["biz_engine"], "before_cursor_execute")
        def _cap(_c, _cur, stmt, _p, _ctx, _m):
            if "envelope_json" in stmt:
                envelope_queries.append(stmt)

        # Second call hits L1 memory snapshot -> 0 envelope_json queries!
        res2 = query_service.get_workstation_data(
            hospital_status="discharged",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert res2 == res1
        assert envelope_queries == []

        # Inpatient hospital_status is isolated in its own snapshot slot
        inpat = query_service.get_workstation_data(
            hospital_status="inpatient",
            qc_summary_mode="only",
            qc_summary_identities=(),
            qc_summary_include_totals=True,
            session_factory=env["factory"],
        )
        assert inpat["qc_summary"]["total_records"] == 1
        assert inpat["qc_summary"]["not_run_records"] == 1
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


# ---------------------------------------------------------------------------
# 4. Warmup warms default discharged & inpatient workstation_qc_summary
# ---------------------------------------------------------------------------


def test_warmup_populates_workstation_qc_summary_snapshots(monkeypatch):
    _clear_all_caches()
    env = _create_dual_env(with_snapshot_table=True)
    _bind_independent_cdm(monkeypatch, env)
    try:
        _insert_cdm_case(
            env["cdm_engine"],
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            name="张三",
            dept_name="心内科",
            discharged=True,
        )
        _insert_qc_job(
            env["biz_engine"],
            env["jobs"],
            env["envelopes"],
            job_id="job-warm-list",
            ts=datetime(2026, 12, 24, 10, 0, 0),
            records=[("H1", "P1", "V1", [("LX0609-06-01-04", "compliant")])],
        )

        res = snap_store.run_qc_home_snapshot_warmup(
            reason="unit_test_list_warmup",
            institute_id="H1",
            session_factory=env["factory"],
        )
        assert not res["errors"]
        assert {
            "workstation_qc_summary_discharged:all",
            "workstation_qc_summary_inpatient:all",
            "workstation_qc_summary_discharged:H1",
            "workstation_qc_summary_inpatient:H1",
        }.issubset(set(res["warmed"]))

        with env["biz_engine"].connect() as conn:
            ws_snap_count = conn.execute(
                text(
                    "SELECT COUNT(*) FROM qc_home_snapshots WHERE view_kind = 'workstation_qc_summary'"
                )
            ).scalar_one()
        assert ws_snap_count == 4
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()


# ---------------------------------------------------------------------------
# 5. Identity predicate pushdown in catalog_for_identities()
# ---------------------------------------------------------------------------


def test_catalog_for_identities_pushes_down_predicate_with_full_parity():
    _clear_all_caches()
    env = _create_dual_env(with_snapshot_table=True)
    cdm_engine = env["cdm_engine"]
    try:
        for i in range(6):
            _insert_cdm_case(
                cdm_engine,
                institute_id="H1" if i % 2 == 0 else "H2",
                patient_id=f"P{i}",
                visit_id=f"V{i}",
                name=f"患者{i}",
                dept_name="心内科" if i < 3 else "骨科",
                discharged=(i % 3 != 0),
            )
        target_ids = (CaseRef("H1", "P2", "V2"), CaseRef("H2", "P5", "V5"))
        pushed = clinical_case_catalog.catalog_for_identities(
            cdm_engine, target_ids, include_frontpage=False
        )
        full = clinical_case_catalog.catalog(cdm_engine, include_frontpage=False)

        compiled_sql = str(
            sa.select(pushed).compile(dialect=cdm_engine.dialect)
        )
        # Predicate must be pushed into both source tables before UNION ALL
        assert "FROM cdm.discharge_record" in compiled_sql
        assert "FROM cdm.admission_record" in compiled_sql
        union_pos = compiled_sql.index("UNION ALL")
        assert "WHERE" in compiled_sql[:union_pos]
        assert "WHERE" in compiled_sql[union_pos:]

        with cdm_engine.connect() as conn:
            pushed_rows = conn.execute(
                sa.select(pushed).order_by(pushed.c.institute_id, pushed.c.patient_id, pushed.c.visit_id)
            ).mappings().all()
            full_rows = conn.execute(
                sa.select(full)
                .where(sa.tuple_(full.c.institute_id, full.c.patient_id, full.c.visit_id).in_(target_ids))
                .order_by(full.c.institute_id, full.c.patient_id, full.c.visit_id)
            ).mappings().all()
        assert [dict(r) for r in pushed_rows] == [dict(r) for r in full_rows]
        assert len(pushed_rows) == 2

        # Empty identity list safely returns 0 rows without scanning full catalog
        empty_pushed = clinical_case_catalog.catalog_for_identities(
            cdm_engine, (), include_frontpage=False
        )
        with cdm_engine.connect() as conn:
            assert conn.execute(sa.select(empty_pushed)).mappings().all() == []
    finally:
        _clear_all_caches()
        env["biz_engine"].dispose()
        env["cdm_engine"].dispose()
