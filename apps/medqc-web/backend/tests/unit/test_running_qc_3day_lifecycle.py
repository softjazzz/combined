"""运行病历质控 3 个业务日全生命周期、场景隔离、凌晨调度、跨日追踪与 RBAC 定向回归测试。

严格离线、纯合成数据、隔离内存 SQLite，绝不触碰生产库、真实患者或真实模型。
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import get_current_user
from app.database.models.v36_reports import SysUser
from app.routers import daily_qc as daily_qc_router
from app.routers import qc_analytics as qc_analytics_router
from app.routers import running_qc_workspace as running_router
from app.services import custom_qc_workspace_service as workspace_module
from app.services.daily_qc.contracts import (
    DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME,
    DEFAULT_RUNNING_RUN_TIME,
    DEFAULT_RUNNING_TIMEZONE,
    PlanInput,
    default_running_schedule_definition,
    effective_date_window,
    evaluation_cutoff_datetime,
    job_identity,
    run_identity,
)
from app.services.daily_qc.store import ScheduleStore, tables as daily_qc_tables
from app.services.qc_workspace.evaluation_items_store import (
    create_qc_evaluation_items_table,
    sync_job_evaluation_items_if_ready,
)
from app.services.running_qc import DOCUMENTS
from app.services.running_qc_tracking import (
    CaseEvaluationContext,
    RunningQCTrackingService,
    compute_non_cumulative_deduction_summary,
    create_running_qc_tracking_tables,
    extract_issue_object_keys,
)
from app.services.workstation.worklist_service import WorkstationAggregationService


INST = "SYN_HOSP_01"
SRC = "independent_cdm"
DAY1 = "2026-04-11"
DAY2 = "2026-04-12"
DAY3 = "2026-04-13"
CUT1 = f"{DAY1}T00:00:00+08:00"
CUT2 = f"{DAY2}T00:00:00+08:00"
CUT3 = f"{DAY3}T00:00:00+08:00"


class _OfflineLLM:
    async def generate(self, *args, **kwargs):
        raise AssertionError("isolated unit test must never call real LLM")


def _make_sqlite_env():
    engine = sa.create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    sessions = sessionmaker(bind=engine)
    daily_md, _, _ = daily_qc_tables()
    daily_md.create_all(engine)
    create_running_qc_tracking_tables(engine)
    create_qc_evaluation_items_table(engine)
    SysUser.__table__.create(engine)
    with sessions() as session, session.begin():
        session.add_all(
            [
                SysUser(
                    id="admin-1",
                    username="syn_admin",
                    display_name="合成管理员",
                    institute_id=INST,
                    role="admin",
                    roles_json='["admin"]',
                    is_active=True,
                ),
                SysUser(
                    id="qc-mgr-1",
                    username="syn_qcmgr",
                    display_name="合成质控主管",
                    institute_id=INST,
                    role="qc_manager",
                    roles_json='["qc_manager"]',
                    is_active=True,
                ),
                SysUser(
                    id="dept-qc-1",
                    username="syn_deptqc",
                    display_name="合成科质控",
                    institute_id=INST,
                    department="心血管内科",
                    role="dept_qc",
                    roles_json='["dept_qc"]',
                    is_active=True,
                ),
                SysUser(
                    id="doc-1",
                    username="syn_doc1",
                    display_name="张明医生",
                    institute_id=INST,
                    department="心血管内科",
                    role="doctor",
                    roles_json='["doctor"]',
                    is_active=True,
                ),
                SysUser(
                    id="demo-1",
                    username="syn_demo",
                    display_name="合成演示",
                    institute_id=INST,
                    role="admin",
                    roles_json='["admin"]',
                    is_active=True,
                ),
            ]
        )
    return engine, sessions


def _build_roster_snapshot(as_of: str = CUT1):
    """构造含长住院(>40天)、新入院、可靠/不可靠床号、同患者两次住院、出院/冲突的纯合成在院底册。"""
    adm_long = "2026-02-18T09:00:00+08:00"  # 52 days before 2026-04-11
    adm_recent = "2026-04-10T08:00:00+08:00"
    adm_new = "2026-04-10T20:00:00+08:00"  # < 8h at 2026-04-11T00:00:00

    def _row(
        pid,
        vid,
        *,
        name,
        dept,
        doctor,
        status="HIGH",
        verified=False,
        adm_at=adm_recent,
        bed_no=None,
        bed_reliable=False,
        complete=True,
        materials=None,
    ):
        return {
            "institute_id": INST,
            "patient_id": pid,
            "visit_id": vid,
            "patient_name": name,
            "sex": "男",
            "age": 58,
            "inpat_no": vid,
            "department": dept,
            "department_confidence": "high",
            "attending_doctor": doctor,
            "bed_no": bed_no,
            "bed_reliable": bed_reliable,
            "status": status,
            "native": ["SYN_CDM", pid, vid],
            "verified_inpatient": verified,
            "checked_at": as_of,
            "admission_at": adm_at,
            "admission_precision": "second",
            "materials": list(materials or []),
            "coverage": {
                "clinical": {
                    "last_seen": as_of,
                    "completeness": "complete" if complete else "partial",
                    "through": as_of if complete else None,
                    "complete_sources": sorted(DOCUMENTS),
                }
            },
        }

    return {
        "contract": "clinical_roster_v1",
        "as_of": as_of,
        "rows": [
            _row(
                "P_LONG",
                "V_LONG_52D",
                name="陈长住",
                dept="心血管内科",
                doctor="张明医生",
                status="HIGH",
                verified=False,
                adm_at=adm_long,
                bed_no="12床",
                bed_reliable=True,
            ),
            _row(
                "P_UNREL_BED",
                "V_UNREL_BED",
                name="林未同步床",
                dept="呼吸内科",
                doctor="李华医生",
                status="HIGH",
                verified=False,
                adm_at=adm_recent,
                bed_no="999床-不可信",
                bed_reliable=False,
            ),
            _row(
                "P_NEW",
                "V_NEW_4H",
                name="周新入",
                dept="心血管内科",
                doctor="张明医生",
                status="NEW",
                verified=False,
                adm_at=adm_new,
                bed_no="03床",
                bed_reliable=True,
                complete=False,
            ),
            _row(
                "P_OUT",
                "V_OUT_01",
                name="王已出院",
                dept="心血管内科",
                doctor="张明医生",
                status="OUT",
                verified=False,
            ),
            _row(
                "P_CONF",
                "V_CONFLICT_01",
                name="赵冲突",
                dept="呼吸内科",
                doctor="李华医生",
                status="CONFLICT",
                verified=False,
            ),
            _row(
                "P_LEAVE",
                "V_LEAVING_01",
                name="孙疑似离院",
                dept="呼吸内科",
                doctor="李华医生",
                status="LEAVING",
                verified=False,
            ),
        ],
    }


def test_alembic_070_upgrade_and_downgrade_on_sqlite(monkeypatch):
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/20261229_000070_running_qc_tracking.py"
    )
    spec = importlib.util.spec_from_file_location("migration_070_running_qc", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "20261229_000070"
    assert module.down_revision == "20261228_000069"

    monkeypatch.setenv("DB_SCHEMA_MODE", "single")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE existing_final_qc (id INTEGER PRIMARY KEY, val TEXT)"))
        conn.execute(sa.text("INSERT INTO existing_final_qc VALUES (1, 'preserved')"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        tables = set(sa.inspect(conn).get_table_names())
        assert {"existing_final_qc", "running_qc_daily_runs", "running_qc_issue_tracks"} <= tables
        uqs = sa.inspect(conn).get_unique_constraints("running_qc_issue_tracks")
        assert any(
            uq["column_names"]
            == [
                "source_id",
                "institute_id",
                "patient_id",
                "visit_id",
                "scene",
                "rule_set_key",
                "rule_id",
                "issue_object_key",
            ]
            for uq in uqs
        )
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        after_down = set(sa.inspect(conn).get_table_names())
        assert after_down == {"existing_final_qc"}
        assert conn.execute(sa.text("SELECT val FROM existing_final_qc")).scalar_one() == "preserved"
    engine.dispose()


def test_running_schedule_defaults_no_admission_window_and_idempotency():
    default_def = default_running_schedule_definition(INST)
    assert default_def["enabled"] is False
    assert default_def["timezone"] == DEFAULT_RUNNING_TIMEZONE == "Asia/Shanghai"
    assert default_def["evaluation_cutoff_time"] == DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME == "00:00"
    assert default_def["time_of_day"] == DEFAULT_RUNNING_RUN_TIME == "02:00"
    assert default_def["scope"] == "running"
    assert default_def["trigger_mode"] == "scheduled"

    # 运行质控绝不施加默认入院日期窗口；终末质控保留窗口
    assert effective_date_window(date(2026, 4, 11), default_def) == (None, None)
    final_def = PlanInput(
        name="终末计划",
        time_of_day="02:00",
        institute_id=INST,
        scope="final",
        rule_set_key="luxian_0609_qc_v1",
    ).model_dump()
    assert effective_date_window(date(2026, 4, 11), final_def) == ("2026-04-10", "2026-04-10")

    cutoff_dt = evaluation_cutoff_datetime(date(2026, 4, 11), default_def)
    assert cutoff_dt.isoformat(timespec="seconds") == "2026-04-11T00:00:00+08:00"

    # UUID5 防重身份稳定
    pid = str(uuid4())
    r1 = run_identity(pid, "2026-04-11")
    r2 = run_identity(pid, "2026-04-11")
    assert r1 == r2
    assert job_identity(r1) == job_identity(r2)
    assert run_identity(pid, "2026-04-12") != r1


def test_three_day_tracking_lifecycle_multi_event_and_non_cumulative_deduction():
    engine, sessions = _make_sqlite_env()
    try:
        svc = RunningQCTrackingService(sessions)

        # ---- Day 1 ----
        # 1) 01-01-01 时限缺件（今日新增）
        # 2) 04-04-03 同住院两次手术独立缺陷（OP-001 与 OP-002 绝不合并）
        # 3) 02-01-01 尚未到期（S06 不建缺陷）
        # 4) 01-02-02 质量问题（Day 2 将遭遇 data_gap -> unverifiable）
        ctx_d1 = CaseEvaluationContext(
            source_id=SRC,
            institute_id=INST,
            patient_id="P_LIFE",
            visit_id="V_LIFE_01",
            qc_date=DAY1,
            evaluation_cutoff=CUT1,
            roster_status="HIGH",
            is_trial=True,
            run_id="run-d1",
            job_id="job-d1",
            department="心血管内科",
            attending_doctor="张明医生",
        )
        res_d1 = svc.record_case_evaluation(
            ctx_d1,
            [
                {
                    "rule_id": "LX0609-01-01-01",
                    "rule_name": "入院记录24小时完成",
                    "status": "non_compliant",
                    "reason_code": "missing_admission_record_overdue",
                },
                {
                    "rule_id": "LX0609-04-04-03",
                    "rule_name": "术后首次病程记录时限",
                    "status": "non_compliant",
                    "customer_display_facts": {"dedup_event_keys": ["surgery:OP-001", "surgery:OP-002"]},
                },
                {
                    "rule_id": "LX0609-02-01-01",
                    "rule_name": "48小时主治查房",
                    "status": "not_executed",
                    "business_status_code": "S06",
                    "reason_code": "evaluation_window_not_mature",
                },
                {
                    "rule_id": "LX0609-01-02-02",
                    "rule_name": "首程诊断一致",
                    "status": "non_compliant",
                    "document_id": "FC-01",
                },
            ],
        )
        assert res_d1["skipped"] is False
        assert res_d1["counts"]["new_issues"] == 4  # 01-01-01 + OP-001 + OP-002 + FC-01
        assert res_d1["counts"]["persisting_issues"] == 0

        # 同日重复执行应幂等，不把 new 错翻为 persisting 或膨胀天数
        res_d1_repeat = svc.record_case_evaluation(
            ctx_d1,
            [
                {
                    "rule_id": "LX0609-01-01-01",
                    "status": "non_compliant",
                    "reason_code": "missing_admission_record_overdue",
                }
            ],
        )
        t_adm = next(t for t in res_d1_repeat["tracks"] if t["rule_id"] == "LX0609-01-01-01")
        assert t_adm["track_status"] == "new"
        assert t_adm["consecutive_days"] == 1

        # ---- Day 2 ----
        # 1) 01-01-01 超时后补写完成 -> compliant -> rectified 且保留 historical_timeliness_defect=True & missing_doc_resolved=True
        # 2) 04-04-03: OP-001 已补写整改 (compliant)，OP-002 仍未补写 (non_compliant -> persisting, consecutive_days=2)
        # 3) 01-02-02: 今日资料缺口 data_gap -> unverifiable（严禁自动视为已整改！）
        # 4) 02-01-01: 今日到期且缺件 -> new
        ctx_d2 = CaseEvaluationContext(
            source_id=SRC,
            institute_id=INST,
            patient_id="P_LIFE",
            visit_id="V_LIFE_01",
            qc_date=DAY2,
            evaluation_cutoff=CUT2,
            roster_status="HIGH",
            is_trial=True,
            run_id="run-d2",
            job_id="job-d2",
            department="心血管内科",
            attending_doctor="张明医生",
        )
        res_d2 = svc.record_case_evaluation(
            ctx_d2,
            [
                {
                    "rule_id": "LX0609-01-01-01",
                    "status": "compliant",
                    "reason_code": "late_makeup_completed",
                    "missing_doc_resolved": True,
                },
                {
                    "rule_id": "LX0609-04-04-03",
                    "status": "compliant",
                    "issue_object_key": "surgery:OP-001",
                },
                {
                    "rule_id": "LX0609-04-04-03",
                    "status": "non_compliant",
                    "issue_object_key": "surgery:OP-002",
                },
                {
                    "rule_id": "LX0609-01-02-02",
                    "status": "data_gap",
                    "reason_code": "first_course_sync_lag",
                    "document_id": "FC-01",
                },
                {
                    "rule_id": "LX0609-02-01-01",
                    "status": "non_compliant",
                    "reason_code": "missing_48h_round",
                },
            ],
        )
        by_key_d2 = {(t["rule_id"], t["issue_object_key"]): t for t in res_d2["tracks"]}
        assert by_key_d2[("LX0609-01-01-01", "case_singleton")]["track_status"] == "rectified"
        assert by_key_d2[("LX0609-01-01-01", "case_singleton")]["historical_timeliness_defect"] is True
        assert by_key_d2[("LX0609-01-01-01", "case_singleton")]["missing_doc_resolved"] is True

        assert by_key_d2[("LX0609-04-04-03", "surgery:OP-001")]["track_status"] == "rectified"
        assert by_key_d2[("LX0609-04-04-03", "surgery:OP-002")]["track_status"] == "persisting"
        assert by_key_d2[("LX0609-04-04-03", "surgery:OP-002")]["consecutive_days"] == 2
        assert by_key_d2[("LX0609-04-04-03", "surgery:OP-002")]["first_seen_at"] == CUT1

        assert by_key_d2[("LX0609-01-02-02", "doc:FC-01")]["track_status"] == "unverifiable"
        assert by_key_d2[("LX0609-02-01-01", "case_singleton")]["track_status"] == "new"

        # ---- Day 3 ----
        # OP-002 第 3 天持续存在 -> consecutive_days == 3，但扣分仅计 1 次不跨日累计！
        # FC-01 资料恢复后明确 compliant -> rectified
        ctx_d3 = CaseEvaluationContext(
            source_id=SRC,
            institute_id=INST,
            patient_id="P_LIFE",
            visit_id="V_LIFE_01",
            qc_date=DAY3,
            evaluation_cutoff=CUT3,
            roster_status="HIGH",
            is_trial=True,
            run_id="run-d3",
            job_id="job-d3",
            department="心血管内科",
            attending_doctor="张明医生",
        )
        res_d3 = svc.record_case_evaluation(
            ctx_d3,
            [
                {
                    "rule_id": "LX0609-04-04-03",
                    "status": "non_compliant",
                    "issue_object_key": "surgery:OP-002",
                },
                {
                    "rule_id": "LX0609-01-02-02",
                    "status": "compliant",
                    "document_id": "FC-01",
                },
            ],
        )
        by_key_d3 = {(t["rule_id"], t["issue_object_key"]): t for t in res_d3["tracks"]}
        op2 = by_key_d3[("LX0609-04-04-03", "surgery:OP-002")]
        assert op2["track_status"] == "persisting"
        assert op2["consecutive_days"] == 3
        assert op2["deduction_counted_once"] is True
        assert by_key_d3[("LX0609-01-02-02", "doc:FC-01")]["track_status"] == "rectified"

        # 验证非累计扣分口径：OP-002 连续 3 天仅贡献 1 次扣分事件
        deduction = compute_non_cumulative_deduction_summary([op2])
        assert deduction["deduction_events"] == 1
        assert deduction["non_cumulative_enforced"] is True

        # 同患者第二次住院 V_LIFE_02 完全独立隔离，互不串扰
        ctx_second_visit = CaseEvaluationContext(
            source_id=SRC,
            institute_id=INST,
            patient_id="P_LIFE",
            visit_id="V_LIFE_02",
            qc_date=DAY3,
            evaluation_cutoff=CUT3,
            roster_status="VERIFIED",
            is_trial=False,
        )
        res_v2 = svc.record_case_evaluation(
            ctx_second_visit,
            [{"rule_id": "LX0609-01-01-01", "status": "non_compliant"}],
        )
        assert len(res_v2["tracks"]) == 1
        assert res_v2["tracks"][0]["track_status"] == "new"

        # 明确已出院 (OUT) 立即停止新增运行质控
        ctx_out = CaseEvaluationContext(
            source_id=SRC,
            institute_id=INST,
            patient_id="P_LIFE",
            visit_id="V_LIFE_01",
            qc_date="2026-04-14",
            evaluation_cutoff="2026-04-14T00:00:00+08:00",
            roster_status="OUT",
        )
        res_out = svc.record_case_evaluation(
            ctx_out,
            [{"rule_id": "LX0609-02-01-02", "status": "non_compliant"}],
        )
        assert res_out["skipped"] is True
        assert "discharged" in res_out["reason"]
    finally:
        engine.dispose()


def test_scene_isolation_running_vs_final_and_terminal_rule_exclusion(monkeypatch):
    engine, sessions = _make_sqlite_env()
    try:
        monkeypatch.setattr(workspace_module, "engine", engine)
        monkeypatch.setattr(workspace_module, "SessionLocal", sessions)
        monkeypatch.setattr(workspace_module, "DB_SCHEMA_MODE", "single")
        monkeypatch.setattr(
            workspace_module,
            "get_settings",
            lambda: SimpleNamespace(
                QC_TASK_DISPATCH_MODE="legacy",
                LLM_DISPATCH_MODE="direct",
                JWT_SECRET="test-secret-key-for-unit-tests-only-123456",
            ),
        )
        ws = workspace_module.CustomQCWorkspaceService(readonly=True)
        ws._batch_job_table.create(engine)
        ws._record_result_envelope_table.create(engine)

        # 1. create_batch_job(scope="running") 严格排除 E 组 6 条终末专属规则
        running_job = ws.create_batch_job(
            draft={"id": "sichuan", "name": "运行任务", "scene": "running"},
            created_by="admin-1",
            scope="running",
            filters={
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_set_version": workspace_module.RULE_SET_VERSION,
                "rule_ids": ["LX0609-01-01-02", "LX0609-08-01-05", "LX0609-08-02-02"],
                "customer_rule_ids": ["LX0609-01-01-02", "LX0609-08-01-05"],
                "record_refs": [{"institute_id": INST, "patient_id": "P1", "visit_id": "V1"}],
            },
            record_ids=["V1"],
            total_records=1,
            draft_ids=["LX0609-01-01-02", "LX0609-08-01-05"],
        )
        assert "LX0609-08-01-05" not in running_job["filters"]["rule_ids"]
        assert "LX0609-08-02-02" not in running_job["filters"]["rule_ids"]
        assert running_job["filters"]["rule_ids"] == ["LX0609-01-01-02"]
        assert len(running_job["filters"]["excluded_terminal_only_rule_ids"]) == 6

        # 2. 同住院 V1 同时写入一个终末完成结果（旧）和一个运行完成结果（新）
        final_job = ws.create_batch_job(
            draft={"id": "sichuan", "name": "终末任务", "scene": "final"},
            created_by="admin-1",
            scope="final",
            filters={
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_set_version": workspace_module.RULE_SET_VERSION,
                "rule_ids": ["LX0609-01-01-02", "LX0609-08-01-05"],
                "selected_rule_ids": ["LX0609-01-01-02", "LX0609-08-01-05"],
                "record_refs": [{"institute_id": INST, "patient_id": "P1", "visit_id": "V1"}],
                "record_scene_snapshot": [
                    {"institute_id": INST, "patient_id": "P1", "visit_id": "V1", "resolved_scene": "final"}
                ],
            },
            record_ids=["V1"],
            total_records=1,
            draft_ids=["LX0609-01-01-02", "LX0609-08-01-05"],
        )

        t_final = datetime(2026, 4, 11, 1, 0, 0)
        t_running = datetime(2026, 4, 12, 2, 0, 0)

        from app.services.qc_workspace.canonical_result_store import (
            CanonicalResultStore,
            customer_safe_projection_key,
            envelope_item_from_rule_result,
        )

        proj_key = customer_safe_projection_key()
        canon_store = CanonicalResultStore(ws._record_result_envelope_table)

        final_items = [
            {
                "rule_id": "LX0609-01-01-02",
                "rule_code": "LX0609-01-01-02",
                "rule_name": "主诉能导出第一诊断",
                "institute_id": INST,
                "patient_id": "P1",
                "visit_id": "V1",
                "status": "compliant",
                "result_status": "compliant",
                "display_status": "compliant",
                "is_compliant": True,
                "conclusion": "主诉与第一诊断一致。",
                "suggestion": "无需补充。",
                "reason_code": "requirement_satisfied",
            },
            {
                "rule_id": "LX0609-08-01-05",
                "rule_code": "LX0609-08-01-05",
                "rule_name": "出院记录诊疗经过完整性",
                "institute_id": INST,
                "patient_id": "P1",
                "visit_id": "V1",
                "status": "non_compliant",
                "result_status": "non_compliant",
                "display_status": "non_compliant",
                "is_compliant": False,
                "conclusion": "出院记录诊疗经过缺少关键处置描述。",
                "suggestion": "请补充完整诊疗经过。",
                "reason_code": "requirement_violated",
                "criterion_results": [
                    {
                        "criterion_id": "requirement_check",
                        "kind": "semantic_relation",
                        "status": "failed",
                        "reason_code": "requirement_violated",
                    }
                ],
            },
        ]
        running_items = [
            {
                "rule_id": "LX0609-01-01-02",
                "rule_code": "LX0609-01-01-02",
                "rule_name": "主诉能导出第一诊断",
                "institute_id": INST,
                "patient_id": "P1",
                "visit_id": "V1",
                "status": "non_compliant",
                "result_status": "non_compliant",
                "display_status": "non_compliant",
                "is_compliant": False,
                "conclusion": "运行期主诉未能导出第一诊断。",
                "suggestion": "请核对主诉与入院诊断。",
                "reason_code": "requirement_violated",
                "criterion_results": [
                    {
                        "criterion_id": "requirement_check",
                        "kind": "semantic_relation",
                        "status": "failed",
                        "reason_code": "requirement_violated",
                    }
                ],
            },
        ]
        with sessions() as session, session.begin():
            session.execute(
                ws._batch_job_table.update()
                .where(ws._batch_job_table.c.id == final_job["id"])
                .values(status="completed", finished_at=t_final)
            )
            session.execute(
                ws._batch_job_table.update()
                .where(ws._batch_job_table.c.id == running_job["id"])
                .values(status="completed", finished_at=t_running)
            )
            canon_store.replace_for_job(
                session,
                job_row={
                    "id": final_job["id"],
                    "created_by": "admin-1",
                    "filters_json": json.dumps(final_job["filters"], ensure_ascii=False),
                },
                items=final_items,
                now=t_final,
                projector=lambda raw: envelope_item_from_rule_result(raw, hmac_key=proj_key),
                projection_key=proj_key,
            )
            canon_store.replace_for_job(
                session,
                job_row={
                    "id": running_job["id"],
                    "created_by": "admin-1",
                    "filters_json": json.dumps(running_job["filters"], ensure_ascii=False),
                },
                items=running_items,
                now=t_running,
                projector=lambda raw: envelope_item_from_rule_result(raw, hmac_key=proj_key),
                projection_key=proj_key,
            )
            # 同步写入 qc_evaluation_items 以验证 /departments/defect-summary 场景隔离
            sync_job_evaluation_items_if_ready(
                session,
                job_id=final_job["id"],
                root_job_id=final_job["id"],
                scene="final",
                rule_set_key="luxian_0609_qc_v1",
                rule_set_version=workspace_module.RULE_SET_VERSION,
                fallback_rule_code="LX0609",
                items=[
                    {
                        "institute_id": INST,
                        "patient_id": "P1",
                        "visit_id": "V1",
                        "department": "心血管内科",
                        "rule_id": "LX0609-08-01-01",
                        "status": "non_compliant",
                    }
                ],
                evaluated_at=t_final,
            )
            sync_job_evaluation_items_if_ready(
                session,
                job_id=running_job["id"],
                root_job_id=running_job["id"],
                scene="running",
                rule_set_key="luxian_0609_qc_v1",
                rule_set_version=workspace_module.RULE_SET_VERSION,
                fallback_rule_code="LX0609",
                items=[
                    {
                        "institute_id": INST,
                        "patient_id": "P1",
                        "visit_id": "V1",
                        "department": "呼吸内科",
                        "rule_id": "LX0609-01-01-01",
                        "status": "non_compliant",
                    }
                ],
                evaluated_at=t_running,
            )

        # 摘要查询严格隔离 scene="final" vs scene="running"
        final_summaries = ws.build_luxian_0609_completed_record_result_summaries(
            record_refs=[{"institute_id": INST, "patient_id": "P1", "visit_id": "V1"}],
            session_factory=sessions,
            scene="final",
        )
        running_summaries = ws.build_luxian_0609_completed_record_result_summaries(
            record_refs=[{"institute_id": INST, "patient_id": "P1", "visit_id": "V1"}],
            session_factory=sessions,
            scene="running",
        )
        assert final_summaries[(INST, "P1", "V1")]["non_compliant_rule_ids"] == ["LX0609-08-01-05"]
        assert running_summaries[(INST, "P1", "V1")]["non_compliant_rule_ids"] == ["LX0609-01-01-02"]

        # 单病例查询严格隔离 scene="final" vs scene="running"
        final_single = ws.get_latest_luxian_0609_record_result(
            institute_id=INST, patient_id="P1", visit_id="V1", scene="final"
        )
        running_single = ws.get_latest_luxian_0609_record_result(
            institute_id=INST, patient_id="P1", visit_id="V1", scene="running"
        )
        assert final_single["job_id"] == final_job["id"]
        assert running_single["job_id"] == running_job["id"]
        assert running_single["state"] == "ready"
        assert "LX0609-08-01-05" not in running_single["missing_rule_ids"]
        assert "LX0609-08-01-01" not in running_single["missing_rule_ids"]

        # Workstation 终末分析严格排除运行任务
        wl = WorkstationAggregationService(session_factory=sessions)
        with sessions() as session:
            events, _ = wl._load_luxian_0609_analytics_events(
                session,
                completed_from=None,
                completed_to=None,
                job_id=None,
                institute_id=INST,
            )
        assert len(events) == 1
        assert events[0]["root_job_id"] == final_job["id"]

        # /api/v1/qc/analytics/departments/defect-summary 支持 scene=final (默认) vs scene=running
        app = FastAPI()
        app.include_router(qc_analytics_router.router)
        app.dependency_overrides[get_current_user] = lambda: {
            "id": "admin-1",
            "roles": ["admin"],
            "institute_id": INST,
        }
        monkeypatch.setattr(qc_analytics_router, "_session_factory", lambda: sessions)
        client = TestClient(app)
        resp_final = client.get("/api/v1/qc/analytics/departments/defect-summary")
        assert resp_final.status_code == 200
        assert resp_final.json()["data"]["scene"] == "final"
        assert [g["department"] for g in resp_final.json()["data"]["groups"]] == ["心血管内科"]

        resp_running = client.get("/api/v1/qc/analytics/departments/defect-summary?scene=running")
        assert resp_running.status_code == 200
        assert resp_running.json()["data"]["scene"] == "running"
        assert [g["department"] for g in resp_running.json()["data"]["groups"]] == ["呼吸内科"]
    finally:
        engine.dispose()


def test_running_qc_api_contract_rbac_manual_and_schedule(monkeypatch):
    engine, sessions = _make_sqlite_env()
    try:
        store = ScheduleStore(sessions)
        tracking = RunningQCTrackingService(sessions)
        roster = _build_roster_snapshot(CUT1)

        # 预写入 Day 1 一条已确认问题与一条 unverifiable 问题用于验证概览/筛选/医生视图过滤
        tracking.record_case_evaluation(
            CaseEvaluationContext(
                source_id=SRC,
                institute_id=INST,
                patient_id="P_LONG",
                visit_id="V_LONG_52D",
                qc_date=DAY1,
                evaluation_cutoff=CUT1,
                roster_status="HIGH",
                is_trial=True,
                run_id="seed-run-1",
                job_id="seed-job-1",
                department="心血管内科",
                attending_doctor="张明医生",
            ),
            [
                {"rule_id": "LX0609-01-01-01", "status": "non_compliant"},
                {"rule_id": "LX0609-01-02-01", "status": "non_compliant"},
            ],
        )
        # 第二天 01-02-01 遭遇资料缺口 -> unverifiable
        tracking.record_case_evaluation(
            CaseEvaluationContext(
                source_id=SRC,
                institute_id=INST,
                patient_id="P_LONG",
                visit_id="V_LONG_52D",
                qc_date=DAY2,
                evaluation_cutoff=CUT2,
                roster_status="HIGH",
                is_trial=True,
                run_id="seed-run-2",
                job_id="seed-job-2",
                department="心血管内科",
                attending_doctor="张明医生",
            ),
            [
                {"rule_id": "LX0609-01-01-01", "status": "non_compliant"},
                {"rule_id": "LX0609-01-02-01", "status": "data_gap", "reason_code": "sync_lag"},
            ],
        )
        tracking.upsert_daily_run(
            run_key=f"scheduled:{SRC}:{INST}:{DAY2}",
            source_id=SRC,
            institute_id=INST,
            qc_date=DAY2,
            evaluation_cutoff=CUT2,
            data_cutoff_time=CUT2,
            trigger_mode="scheduled",
            task_status="completed",
            is_trial=True,
            counts={
                "enrolled_cases": 3,
                "confirmed_issue_cases": 1,
                "new_issues": 0,
                "persisting_issues": 1,
                "rectified_issues": 0,
                "unverifiable_issues": 1,
                "uncompleted_or_abnormal": 1,
            },
            summary_payload={"case_snapshots": []},
        )

        app = FastAPI()
        app.include_router(running_router.router)
        app.include_router(daily_qc_router.router)
        app.state.running_qc_tracking_service = tracking
        app.state.daily_qc_store = store
        app.state.running_roster_reader = lambda source_id, ref=None: deepcopy(roster)
        app.state.running_qc_llm_client = _OfflineLLM()
        app.dependency_overrides[daily_qc_router.store_dependency] = lambda: store

        current_user_box = {
            "user": {
                "id": "admin-1",
                "username": "syn_admin",
                "display_name": "合成管理员",
                "institute_id": INST,
                "roles": ["admin"],
            }
        }
        app.dependency_overrides[get_current_user] = lambda: current_user_box["user"]
        monkeypatch.setattr(
            running_router, "resolve_request_clinical_source_id", lambda req, explicit=None: SRC
        )
        client = TestClient(app)

        # 1. Overview & Records (admin): 长住院 52 天患者默认可见，不可靠床号返回 null
        ov = client.get("/api/v1/qc/running/overview")
        assert ov.status_code == 200, ov.text
        ov_data = ov.json()["data"]
        assert ov_data["schedule"]["enabled"] is False
        assert ov_data["schedule"]["timezone"] == "Asia/Shanghai"
        assert ov_data["schedule"]["evaluation_cutoff_time"] == "00:00"
        assert ov_data["schedule"]["run_time"] == "02:00"
        assert ov_data["counts"]["persisting_issues"] == 1
        assert ov_data["counts"]["unverifiable_issues"] == 1

        recs = client.get("/api/v1/qc/running/records")
        assert recs.status_code == 200, recs.text
        items = {r["visit_id"]: r for r in recs.json()["data"]["items"]}
        assert "V_LONG_52D" in items
        assert items["V_LONG_52D"]["los_days"] >= 50
        assert items["V_LONG_52D"]["bed_no"] == "12床"
        assert items["V_LONG_52D"]["bed_reliable"] is True
        assert items["V_LONG_52D"]["is_trial"] is True
        assert items["V_UNREL_BED"]["bed_reliable"] is False
        assert items["V_UNREL_BED"]["bed_no"] is None

        # 2. Tracking endpoint (admin sees both persisting & unverifiable)
        tr = client.get(
            f"/api/v1/qc/running/records/V_LONG_52D/tracking?institute_id={INST}&patient_id=P_LONG"
        )
        assert tr.status_code == 200, tr.text
        tr_data = tr.json()["data"]
        assert tr_data["summary"]["persisting_count"] == 1
        assert tr_data["summary"]["unverifiable_count"] == 1

        # 3. Manual QC intercepts OUT / CONFLICT / LEAVING
        blocked_resp = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={
                "source_id": SRC,
                "record_refs": [
                    {"institute_id": INST, "patient_id": "P_OUT", "visit_id": "V_OUT_01"},
                    {"institute_id": INST, "patient_id": "P_CONF", "visit_id": "V_CONFLICT_01"},
                    {"institute_id": INST, "patient_id": "P_LEAVE", "visit_id": "V_LEAVING_01"},
                ],
            },
        )
        assert blocked_resp.status_code == 422
        assert len(blocked_resp.json()["detail"]["blocked_cases"]) == 3

        # Manual QC rejects E-group terminal-only rule
        e_group_resp = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={
                "source_id": SRC,
                "record_refs": [
                    {"institute_id": INST, "patient_id": "P_LONG", "visit_id": "V_LONG_52D"},
                ],
                "rule_ids": ["LX0609-08-01-01"],
            },
        )
        assert e_group_resp.status_code == 422

        # Manual QC on HIGH patient runs isolated trial & updates tracking
        manual_ok = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={
                "source_id": SRC,
                "record_refs": [
                    {"institute_id": INST, "patient_id": "P_LONG", "visit_id": "V_LONG_52D"},
                    {"institute_id": INST, "patient_id": "P_OUT", "visit_id": "V_OUT_01"},
                ],
            },
        )
        assert manual_ok.status_code == 200, manual_ok.text
        m_data = manual_ok.json()["data"]
        assert m_data["trigger_mode"] == "manual"
        assert m_data["executed_count"] == 1
        assert m_data["blocked_count"] == 1
        assert m_data["is_trial"] is True

        # 4. Schedule GET & PUT: admin succeeds, qc_manager read-only, demo forbidden
        sched_put = client.put(
            "/api/v1/qc/running/schedule",
            json={
                "enabled": False,
                "timezone": "Asia/Shanghai",
                "evaluation_cutoff_time": "00:00",
                "run_time": "02:30",
                "institute_id": INST,
            },
        )
        assert sched_put.status_code == 200, sched_put.text
        assert sched_put.json()["data"]["run_time"] == "02:30"
        assert sched_put.json()["data"]["enabled"] is False

        # Rules matrix endpoint (both rules-engine native fields & frontend RunningRulesMatrixResponse contract)
        rm = client.get("/api/v1/qc/running/rules-matrix")
        assert rm.status_code == 200, rm.text
        rm_data = rm.json()["data"]
        assert rm_data["summary"]["total_active_rules"] == 55
        assert rm_data["summary"]["terminal_only_count"] == 6
        assert len(rm_data["items"]) == 55
        assert rm_data["catalog_summary"]["formal_active_rules"] == 55

        # 5. qc_manager: read-only schedule view allowed, write forbidden (403)
        current_user_box["user"] = {
            "id": "qc-mgr-1",
            "username": "syn_qcmgr",
            "display_name": "合成质控主管",
            "institute_id": INST,
            "roles": ["qc_manager"],
        }
        assert client.get("/api/v1/qc/running/schedule").json()["data"]["can_edit"] is False
        assert client.get("/api/v1/qc/daily-schedules").status_code == 200
        assert (
            client.put(
                "/api/v1/qc/running/schedule",
                json={"enabled": True, "timezone": "Asia/Shanghai", "evaluation_cutoff_time": "00:00", "run_time": "02:00"},
            ).status_code
            == 403
        )

        # 6. demo account: forbidden from modifying schedule (403)
        current_user_box["user"] = {
            "id": "demo-1",
            "username": "syn_demo",
            "display_name": "合成演示",
            "institute_id": INST,
            "roles": ["admin"],
            "is_demo_account": True,
        }
        assert (
            client.put(
                "/api/v1/qc/running/schedule",
                json={"enabled": True, "timezone": "Asia/Shanghai", "evaluation_cutoff_time": "00:00", "run_time": "02:00"},
            ).status_code
            == 403
        )
        assert client.get("/api/v1/qc/running/overview").json()["data"]["counts"]["unverifiable_issues"] == 0

        # 7. dept_qc: only own department (心血管内科), forbidden on other dept & manual QC
        from app.services.doctor_case_scope import DepartmentCaseScope, DoctorCaseScope

        scope_box: dict[str, Any] = {
            "scope": DepartmentCaseScope(institute_id=INST, department="心血管内科")
        }
        monkeypatch.setattr(
            running_router,
            "resolve_ward_case_scope",
            lambda req, user, actor, require_write=False: scope_box["scope"],
        )
        current_user_box["user"] = {
            "id": "dept-qc-1",
            "username": "syn_deptqc",
            "display_name": "合成科质控",
            "institute_id": INST,
            "department": "心血管内科",
            "roles": ["dept_qc"],
        }
        dept_recs = client.get("/api/v1/qc/running/records").json()["data"]["items"]
        assert all(r["department"] == "心血管内科" for r in dept_recs)
        assert client.get("/api/v1/qc/running/records?department=呼吸内科").status_code == 403
        assert (
            client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "record_refs": [{"institute_id": INST, "patient_id": "P_LONG", "visit_id": "V_LONG_52D"}],
                },
            ).status_code
            == 403
        )

        # 8. doctor: strictly authorized case_refs only, only S02 confirmed issues (no unverifiable leaked)
        scope_box["scope"] = DoctorCaseScope(
            institute_id=INST,
            department="心血管内科",
            doctor_name="张明医生",
            case_refs=((INST, "P_LONG", "V_LONG_52D"),),
        )
        current_user_box["user"] = {
            "id": "doc-1",
            "username": "syn_doc1",
            "display_name": "张明医生",
            "institute_id": INST,
            "department": "心血管内科",
            "roles": ["doctor"],
        }
        doc_recs = client.get("/api/v1/qc/running/records").json()["data"]["items"]
        assert all(r["attending_doctor"] == "张明医生" for r in doc_recs)
        assert all(r["unverifiable_issue_count"] == 0 for r in doc_recs)
        doc_tr = client.get(
            f"/api/v1/qc/running/records/V_LONG_52D/tracking?institute_id={INST}&patient_id=P_LONG"
        ).json()["data"]
        assert doc_tr["summary"]["unverifiable_count"] == 0
        assert all(t["track_status"] != "unverifiable" for t in doc_tr["tracks"])
        # 医生无权查看其他医生患者
        assert (
            client.get(
                f"/api/v1/qc/running/records/V_UNREL_BED/tracking?institute_id={INST}&patient_id=P_UNREL_BED"
            ).status_code
            == 404
        )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_doctor_case_scope_middleware_allows_running_qc_and_blocks_schedule(monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request
    from app.services import doctor_case_scope as scope_mod

    doc_scope = scope_mod.DoctorCaseScope(
        institute_id=INST,
        department="心血管内科",
        doctor_name="张明医生",
        case_refs=((INST, "P_LONG", "V_LONG_52D"),),
    )
    dept_scope = scope_mod.DepartmentCaseScope(
        institute_id=INST,
        department="心血管内科",
    )
    monkeypatch.setattr(scope_mod, "resolve_doctor_case_scope", lambda _uid: doc_scope)
    monkeypatch.setattr(scope_mod, "resolve_department_case_scope", lambda _uid: dept_scope)

    def _req(method: str, path: str) -> Request:
        return Request({"type": "http", "method": method, "path": path, "headers": [], "query_string": b""})

    doctor_user = {"id": "doc-1", "roles": ["doctor"], "institute_id": INST}
    dept_qc_user = {"id": "dept-qc-1", "roles": ["dept_qc"], "institute_id": INST}
    dept_dir_user = {"id": "dept-dir-1", "roles": ["dept_director"], "institute_id": INST}

    # doctor 放行 overview/records/tracking/rules-matrix/manual，拒绝 schedule
    for method, path in (
        ("GET", "/api/v1/qc/running/overview"),
        ("GET", "/api/v1/qc/running/records"),
        ("GET", "/api/v1/qc/running/records/V_LONG_52D/tracking"),
        ("GET", "/api/v1/qc/running/rules-matrix"),
        ("POST", "/api/v1/qc/running/jobs/manual"),
    ):
        req = _req(method, path)
        await scope_mod.enforce_doctor_case_access(req, doctor_user)
        assert req.state.case_access_scope is doc_scope

    for method in ("GET", "PUT"):
        with pytest.raises(HTTPException) as exc:
            await scope_mod.enforce_doctor_case_access(_req(method, "/api/v1/qc/running/schedule"), doctor_user)
        assert exc.value.status_code == 403

    # dept_qc 放行只读，拒绝 POST manual 与 schedule
    for path in (
        "/api/v1/qc/running/overview",
        "/api/v1/qc/running/records",
        "/api/v1/qc/running/records/V_LONG_52D/tracking",
        "/api/v1/qc/running/rules-matrix",
    ):
        req = _req("GET", path)
        await scope_mod.enforce_doctor_case_access(req, dept_qc_user)
        assert req.state.case_access_scope is dept_scope

    with pytest.raises(HTTPException) as exc:
        await scope_mod.enforce_doctor_case_access(_req("POST", "/api/v1/qc/running/jobs/manual"), dept_qc_user)
    assert exc.value.status_code == 403

    # dept_director 放行本科室只读与手动复查，拒绝 schedule
    req_dir = _req("POST", "/api/v1/qc/running/jobs/manual")
    await scope_mod.enforce_doctor_case_access(req_dir, dept_dir_user)
    assert req_dir.state.case_access_scope is dept_scope
    with pytest.raises(HTTPException) as exc:
        await scope_mod.enforce_doctor_case_access(_req("PUT", "/api/v1/qc/running/schedule"), dept_dir_user)
    assert exc.value.status_code == 403
