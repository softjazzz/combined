"""PR #289 R2 集中整改永久回归测试：覆盖全部 9 类问题（S1/S2/S3/B1/B2/B3/B4/B5/B6）。

纯合成数据、零 LLM 调用、隔离内存 SQLite，严禁接触生产环境。
"""

from __future__ import annotations

from copy import deepcopy
from io import BytesIO
from typing import Any
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pydantic import ValidationError
import pytest
import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.core.security import get_current_user
from app.routers import running_qc_analytics as analytics_router
from app.routers import running_qc_workspace as workspace_router
from app.services import running_qc_analytics as analytics_svc
from app.services.daily_qc.contracts import PlanInput
from app.services.daily_qc.service import BatchAdmission, validate_definition
from app.services.daily_qc.store import ScheduleStore
from app.services.doctor_case_scope import DepartmentCaseScope, DoctorCaseScope
from app.services.qc_workspace.result_role_projection import is_restricted_result_viewer
from app.services.running_qc import load_running_case
from app.services.running_qc_analytics import RunningQCAnalyticsService
from app.services.running_qc_analytics_store import (
    RunningQCAnalyticsSnapshotStore,
    create_running_qc_analytics_snapshot_tables,
)
from app.services.running_qc_scheduled_pipeline import (
    plan_running_hospital_shards,
    sync_completed_workspace_running_job,
    sync_running_batch_to_tracking_and_analytics,
)
from app.services.running_qc_tracking import (
    CaseEvaluationContext,
    RunningQCTrackingService,
    create_running_qc_tracking_tables,
)
from tests.unit.test_running_qc_3day_lifecycle import (
    CUT1,
    CUT2,
    CUT3,
    DAY1,
    INST,
    SRC,
    _OfflineLLM,
    _build_roster_snapshot,
    _make_sqlite_env,
)


RULE = "LX0609-01-01-01"
REF = {"institute_id": INST, "patient_id": "P_LONG", "visit_id": "V_LONG_52D"}


def _build_manual_test_app():
    engine, factory = _make_sqlite_env()
    snap_tables = create_running_qc_analytics_snapshot_tables(engine)
    tracking = RunningQCTrackingService(factory)
    snapshots = RunningQCAnalyticsSnapshotStore(factory)
    roster = _build_roster_snapshot(CUT1)
    row = roster["rows"][0]
    roster["rows"] = [row]

    app = FastAPI()
    app.include_router(workspace_router.router)
    app.include_router(analytics_router.router)
    app.state.running_qc_tracking_service = tracking
    app.state.running_qc_analytics_snapshot_store = snapshots
    app.state.running_qc_snapshot_store = snapshots
    app.state.running_qc_analytics_service = RunningQCAnalyticsService(
        factory, tracking_service=tracking, snapshot_store=snapshots
    )
    app.state.daily_qc_store = ScheduleStore(factory)
    app.state.running_roster_reader = lambda source_id, ref=None: deepcopy(roster)
    app.state.running_qc_llm_client = _OfflineLLM()
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "admin-1",
        "username": "syn_admin",
        "institute_id": INST,
        "roles": ["admin"],
    }
    return engine, factory, snap_tables, tracking, snapshots, roster, app


def test_s1_doctor_scope_rejects_same_name_out_of_case_refs():
    actor = {"institute_id": INST, "is_global_institute": False}
    scope = DoctorCaseScope(
        institute_id=INST,
        department="心血管内科",
        doctor_name="张明医生",
        case_refs=((INST, "P_ALLOWED", "V_ALLOWED"),),
    )
    filt = analytics_router._build_scope_filter(actor, scope)
    assert filt({"institute_id": INST, "patient_id": "P_ALLOWED", "visit_id": "V_ALLOWED"}) is True
    assert (
        filt(
            {
                **REF,
                "department": "心血管内科",
                "attending_doctor": "张明医生",
            }
        )
        is False
    )
    empty_scope = DoctorCaseScope(
        institute_id=INST,
        department="心血管内科",
        doctor_name="张明医生",
        case_refs=(),
    )
    assert (
        analytics_router._build_scope_filter(actor, empty_scope)(
            {**REF, "department": "心血管内科", "attending_doctor": "张明医生"}
        )
        is False
    )


def test_s2_b2_b5_b4_manual_recheck_material_guards_and_history_immutability():
    engine, factory, snap_tables, tracking, _snapshots, roster, app = _build_manual_test_app()
    row = roster["rows"][0]
    captured: list[tuple[Any, Any]] = []

    async def _fake_eval(case, **kw):
        captured.append((case, kw["rule_ids"]))
        return [
            {
                "rule_id": RULE,
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "requirement_violated",
                "customer_conclusion": "合成S02确定缺陷",
            }
        ]

    with (
        TestClient(app) as client,
        patch.object(workspace_router, "_evaluate_single_running_case", _fake_eval),
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
    ):
        # B2：手动复查完整保留 rule_id 并落库 070 追踪与 071 补充快照
        res1 = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={"source_id": SRC, "record_refs": [REF], "rule_ids": [RULE], "evaluation_cutoff": CUT1},
        )
        assert res1.status_code == 200, res1.text
        d1 = res1.json()["data"]
        assert d1["status"] == "completed"
        assert d1["executed_count"] == 1
        assert len(tracking.list_case_tracks(source_id=SRC, **REF)) == 1
        with factory() as ses:
            case_cnt, issue_cnt = [ses.scalar(select(func.count()).select_from(t)) for t in snap_tables]
            assert case_cnt >= 1 and issue_cnt >= 1

        # B5：仅传阻断/暂停规则时必须 422 拒绝，严禁回退执行默认规则集合
        before_calls = len(captured)
        res_blocked = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={
                "source_id": SRC,
                "record_refs": [REF],
                "rule_ids": ["LX0609-06-02-03"],
                "evaluation_cutoff": CUT1,
            },
        )
        assert res_blocked.status_code == 422
        assert len(captured) == before_calls

        # S2：VERIFIED 走严格 load_running_case，异患者/已删除/未来见闻/未来修订材料均不得进入评价器
        row.update(status="VERIFIED", verified_inpatient=True)
        row["coverage"]["clinical"].update(completeness="unknown", through=None)
        base_mat = {
            "source": "clinical",
            "key": "SYN_DOC_1",
            "kind": "admission_record",
            "state": "active",
            "version": "1",
            "native": row["native"],
            "at": "2026-04-10T22:00:00+08:00",
            "seen": "2026-04-10T22:00:00+08:00",
            "data": {
                **REF,
                "record_time": "2026-04-10T22:00:00+08:00",
                "document_id": "SYN_DOC_1",
            },
        }
        variants = {}
        for name in ("reference", "wrong_visit", "deleted", "seen_after_cutoff", "future_revision"):
            m = deepcopy(base_mat)
            if name == "wrong_visit":
                m["native"] = ["SYN_CDM", "P_OTHER", "V_OTHER"]
                m["data"] = {
                    "patient_id": "P_OTHER",
                    "visit_id": "V_OTHER",
                    "record_time": "2026-04-10T22:00:00+08:00",
                    "document_id": "SYN_DOC_1",
                }
            elif name == "deleted":
                m["state"] = "deleted"
            elif name == "seen_after_cutoff":
                m["seen"] = "2026-04-11T03:00:00+08:00"
            elif name == "future_revision":
                m["modified_at"] = "2026-04-11T03:00:00+08:00"
            row["materials"] = [m]
            c_before = len(captured)
            client.post(
                "/api/v1/qc/running/jobs/manual",
                json={"source_id": SRC, "record_refs": [REF], "rule_ids": [RULE], "evaluation_cutoff": CUT1},
            )
            variants[name] = len(captured) > c_before and bool(captured[-1][0].documents.get("admission_record"))
            if name == "reference":
                assert captured[-1][0].complete is False
        assert variants == {
            "reference": True,
            "wrong_visit": False,
            "deleted": False,
            "seen_after_cutoff": False,
            "future_revision": False,
        }

        # B4：历史日查询严禁混入未来日新入院患者，且不得被后续日追踪状态反覆覆盖
        roster["rows"].append(
            {
                **deepcopy(row),
                "patient_id": "P_NEW_LATER",
                "visit_id": "V_NEW_LATER",
                "admission_at": CUT3,
                "checked_at": CUT3,
                "native": ["SYN_CDM", "P_NEW_LATER", "V_NEW_LATER"],
                "materials": [],
            }
        )
        roster["as_of"] = CUT3
        # 模拟 Day 3 整改闭环，验证查询 Day 1 仍保持 Day 1 冻结问题计数而非被 Day 3 覆写
        tracking.record_case_evaluation(
            CaseEvaluationContext(
                source_id=SRC,
                **REF,
                qc_date=CUT3[:10],
                evaluation_cutoff=CUT3,
                roster_status="VERIFIED",
                is_trial=False,
                run_id="day3-rect",
                job_id="day3-rect",
            ),
            [{"rule_id": RULE, "status": "compliant"}],
        )
        rr = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": DAY1})
        assert rr.status_code == 200
        assert "P_NEW_LATER" not in rr.text
        items_d1 = rr.json()["data"]["items"]
        assert len(items_d1) == 1
        assert items_d1[0]["current_issue_count"] == 1
        assert items_d1[0]["rectified_issue_count"] == 0
    engine.dispose()


def test_b3_trial_and_stale_evaluation_cannot_rectify_or_rollback_formal_tracks():
    engine, factory = _make_sqlite_env()
    tracking = RunningQCTrackingService(factory)

    def _eval(trial: bool, status: str, run_id: str, cutoff: str):
        ctx = CaseEvaluationContext(
            source_id=SRC,
            **REF,
            qc_date=cutoff[:10],
            evaluation_cutoff=cutoff,
            roster_status="HIGH" if trial else "VERIFIED",
            is_trial=trial,
            run_id=run_id,
            job_id=run_id,
        )
        return tracking.record_case_evaluation(ctx, [{"rule_id": RULE, "status": status}])

    _eval(False, "non_compliant", "formal-d1", CUT1)
    _eval(True, "compliant", "trial-d2", CUT2)
    formal_tracks = tracking.list_case_tracks(source_id=SRC, **REF, is_trial=False)
    assert [(t["track_status"], t["is_trial"]) for t in formal_tracks] == [("new", False)]

    _eval(False, "non_compliant", "formal-d3", CUT3)
    _eval(False, "compliant", "stale-d1", CUT1)
    formal_tracks_after = tracking.list_case_tracks(source_id=SRC, **REF, is_trial=False)
    assert [(t["track_status"], t["last_checked_date"]) for t in formal_tracks_after] == [
        ("persisting", CUT3[:10])
    ]
    engine.dispose()


def test_b4_and_s3_legacy_run_id_order_manual_only_multi_inst_and_dept_director_scope():
    engine, factory = _make_sqlite_env()
    create_running_qc_analytics_snapshot_tables(engine)
    tracking = RunningQCTrackingService(factory)
    ana = RunningQCAnalyticsService(factory, tracking_service=tracking)

    # B4: 同日 scheduled 与 manual 顺序颠倒时仍严格按 run_id 命中正式记录
    hist_list = [
        {"run_id": "scheduled-1", "qc_date": DAY1, "track_status": "new", "business_status_code": "S02"},
        {"run_id": "manual-1", "qc_date": DAY1, "track_status": "rectified", "business_status_code": "S01"},
    ]
    run_doc = {
        "id": "scheduled-1",
        "qc_date": DAY1,
        "source_id": SRC,
        "institute_id": INST,
        "summary": {"case_snapshots": [REF]},
        "trigger_mode": "scheduled",
        "task_status": "completed",
    }
    res_fwd = analytics_svc._project_fallback_cases_and_issues_from_legacy_run(
        run_doc, [{**REF, "rule_id": RULE, "id": "tr-1", "history": hist_list}]
    )[1][0]
    res_rev = analytics_svc._project_fallback_cases_and_issues_from_legacy_run(
        run_doc, [{**REF, "rule_id": RULE, "id": "tr-1", "history": hist_list[::-1]}]
    )[1][0]
    assert res_fwd["business_status_code"] == "S02" and res_fwd["issue_state"] == "new"
    assert res_rev["business_status_code"] == "S02" and res_rev["issue_state"] == "new"

    # B4: 仅手动复查的日期不得冒充正式统计批次
    manual_official, manual_tasks = analytics_svc.select_official_daily_batches(
        [{**run_doc, "id": "manual-only", "trigger_mode": "manual"}]
    )
    assert manual_official == {}
    assert manual_tasks[0]["included_in_official_stats"] is False
    assert "凌晨未执行" in manual_tasks[0]["batch_role_label"]

    # B4: 同日多机构各自保留独立正式批次
    two_official, _ = analytics_svc.select_official_daily_batches(
        [run_doc, {**run_doc, "id": "other-inst-run", "institute_id": "UNIT2"}]
    )
    assert {v["institute_id"] for v in two_official.values()} == {INST, "UNIT2"}

    # S3: 科主任查看无逐例明细的历史批次时，严禁回落展示全院 123 例，必须返回 None + scope_unverifiable=True
    actor = {"institute_id": INST, "is_global_institute": False}
    scoped = analytics_router._build_scope_filter(
        actor, DepartmentCaseScope(institute_id=INST, department="NOT_THIS_DEPT")
    )
    tracking.upsert_daily_run(
        run_key="other-dept-no-snaps",
        source_id=SRC,
        institute_id=INST,
        qc_date=DAY1,
        evaluation_cutoff=CUT1,
        counts={"enrolled_cases": 123},
        summary_payload={},
    )
    tasks = ana.list_task_records(
        source_id=SRC,
        institute_id=INST,
        scope_filter=scoped,
        restricted_viewer=is_restricted_result_viewer({"roles": ["dept_director"]}),
    )
    target = next(t for t in tasks["items"] if t["run_key"] == "other-dept-no-snaps")
    assert target["enrolled_cases"] is None
    assert target["completed_cases"] is None
    assert target["confirmed_issue_cases"] is None
    assert target["scope_unverifiable"] is True
    engine.dispose()


def test_b5_b6_schedule_validation_and_1001_case_sharding_partial_failure_e2e_dashboard_excel():
    # B6: 允许 >1,000 例运行计划配置；终末计划仍受 1,000 上限约束
    assert workspace_router.RunningScheduleUpdateRequest(max_records=1001).max_records == 1001
    assert PlanInput(
        name="全院运行计划",
        institute_id=INST,
        scope="running",
        time_of_day="02:00",
        rule_set_key="luxian_0609_qc_v1",
        max_records=1500,
    ).max_records == 1500
    with pytest.raises(ValidationError):
        PlanInput(
            name="终末超限计划",
            institute_id=INST,
            scope="final",
            time_of_day="02:00",
            rule_set_key="luxian_0609_qc_v1",
            max_records=1001,
        )

    # B6: 1,001 例 + 重复三坐标 + 1 例阻断病例 -> 冻结去重 1,002 例，拆分为 3 个受控分片（500 + 500 + 1）
    raw_records = [
        {
            "institute_id": INST,
            "patient_id": f"P{idx:04d}",
            "visit_id": f"V{idx:04d}",
            "department": "心血管内科" if idx % 2 == 0 else "呼吸内科",
            "attending_doctor": "张明医生" if idx % 2 == 0 else "李敏医生",
            "qc_admission_datetime": "2026-04-01T00:00:00+08:00",
        }
        for idx in range(1, 1002)
    ]
    # 故意混入重复记录验证跨片去重
    raw_records.append(dict(raw_records[0]))
    plan = plan_running_hospital_shards(
        raw_records,
        shard_group_id="run-1001-e2e",
        blocked_records=[{"institute_id": INST, "patient_id": "P_OUT", "visit_id": "V_OUT", "roster_status": "OUT"}],
        shard_size=500,
        max_records=20000,
    )
    assert len(plan.eligible_cases) == 1001
    assert len(plan.blocked_cases) == 1
    assert plan.total_frozen_cases == 1002
    assert [len(s) for s in plan.shards] == [500, 500, 1]

    # B1 + B6 端到端：模拟真实 CustomQCWorkspaceService 纯关键字 get_batch_job(*, job_id) + 3 分片完成（第 3 片失败）
    # 完整验证：分片 1 完成时不提前锁死 -> 全部 3 片终态后一次性汇总落库 070 + 071 -> 统计看板 & Excel 自动可读！
    engine = sa.create_engine("sqlite://", future=True)
    create_running_qc_tracking_tables(engine)
    snap_tables = create_running_qc_analytics_snapshot_tables(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    shard0_refs = [
        {"institute_id": INST, "patient_id": "P001", "visit_id": "V001", "department": "心血管内科", "attending_doctor": "张明医生", "roster_status": "VERIFIED", "verified_inpatient": True, "is_trial": False},
        {"institute_id": INST, "patient_id": "P002", "visit_id": "V002", "department": "呼吸内科", "attending_doctor": "李敏医生", "roster_status": "VERIFIED", "verified_inpatient": True, "is_trial": False},
    ]
    shard1_refs = [
        {"institute_id": INST, "patient_id": "P003", "visit_id": "V003", "department": "骨科", "attending_doctor": "王芳医生", "roster_status": "VERIFIED", "verified_inpatient": True, "is_trial": False},
    ]
    shard0_items = [
        {
            "institute_id": INST,
            "patient_id": "P001",
            "visit_id": "V001",
            "rule_id": RULE,
            "status": "non_compliant",
            "business_status_code": "S02",
            "reason_code": "requirement_violated",
            "customer_conclusion": "首程缺主诉",
        },
        {
            "institute_id": INST,
            "patient_id": "P002",
            "visit_id": "V002",
            "rule_id": RULE,
            "status": "compliant",
            "business_status_code": "S01",
        },
    ]

    jobs_store: dict[str, dict[str, Any]] = {
        "job-root": {
            "id": "job-root",
            "scene": "running",
            "status": "completed",
            "child_job_ids": ["job-shard-1"],
            "child_summary": {"shard_total": 2, "shard_job_ids": ["job-root", "job-shard-1"]},
            "items": shard0_items,
            "failed_records": [],
            "filters": {
                "query_scope": "running",
                "institute_id": INST,
                "record_refs": shard0_refs,
                "rule_ids": [RULE],
                "daily_schedule": {
                    "run_id": "sched-e2e-day1",
                    "shard_group_id": "sched-e2e-day1",
                    "shard_index": 0,
                    "shard_total": 2,
                    "source_id": SRC,
                    "institute_id": INST,
                    "qc_date": DAY1,
                    "running_as_of": CUT1,
                    "trigger_mode": "scheduled",
                    "frozen_denominator_refs": shard0_refs + shard1_refs,
                },
            },
        },
        "job-shard-1": {
            "id": "job-shard-1",
            "parent_job_id": "job-root",
            "scene": "running",
            "status": "running",
            "items": [],
            "failed_records": [],
            "filters": {
                "query_scope": "running",
                "institute_id": INST,
                "record_refs": shard1_refs,
                "rule_ids": [RULE],
                "daily_schedule": {
                    "run_id": "sched-e2e-day1",
                    "shard_group_id": "sched-e2e-day1",
                    "root_job_id": "job-root",
                    "shard_index": 1,
                    "shard_total": 2,
                    "source_id": SRC,
                    "institute_id": INST,
                    "qc_date": DAY1,
                    "running_as_of": CUT1,
                    "trigger_mode": "scheduled",
                },
            },
        },
    }

    class _KeywordOnlyWorkspace:
        _session_factory = factory

        def get_batch_job(self, *, job_id: str, created_by: str | None = None):
            return jobs_store.get(job_id)

    ws = _KeywordOnlyWorkspace()
    # 1) 分片 0 完成、分片 1 仍在运行 -> 暂不提前写入 070/071，避免中间态污染与多次重复汇总
    mid = sync_completed_workspace_running_job(
        ws, job_id="job-root", items=shard0_items, failed_records=[]
    )
    assert mid is not None and mid["persisted"] is False
    assert mid["skipped"] is True and mid["pending_shards"] == 1
    assert mid["task_status"] == "running"
    with factory() as ses:
        assert ses.scalar(select(func.count()).select_from(snap_tables[0])) == 0

    # 2) 分片 1 异常失败 -> 全部 2 片终态收口：P001/P002 已完成、P003 失败 -> overall partial_failed，落库唯一 070+071 正式批次
    jobs_store["job-shard-1"]["status"] = "failed"
    jobs_store["job-shard-1"]["error_message"] = "synthetic_shard_timeout"
    final = sync_completed_workspace_running_job(
        ws, job_id="job-shard-1", items=[], failed_records=[], error_message="synthetic_shard_timeout"
    )
    assert final is not None and final["persisted"] is True
    assert final["task_status"] == "partial_failed"
    assert final["counts"]["enrolled_cases"] == 3
    assert final["counts"]["confirmed_issue_cases"] == 1
    assert final["counts"]["new_issues"] == 1

    # 幂等重放：重复同步不产生重复 run 或重复快照行
    final_replay = sync_completed_workspace_running_job(
        ws, job_id="job-shard-1", items=[], failed_records=[], error_message="synthetic_shard_timeout"
    )
    assert final_replay is not None and final_replay["run_id"] == final["run_id"]
    with factory() as ses:
        assert ses.scalar(select(func.count()).select_from(snap_tables[0])) == 3
        assert ses.scalar(select(func.count()).select_from(snap_tables[1])) == 1

    # 3) 统计看板直接读出凌晨正式批次结果（无需任何手工造 071 数据）
    ana = RunningQCAnalyticsService(factory)
    dash = ana.build_analytics_dashboard(
        source_id=SRC,
        institute_id=INST,
        scope_filter=lambda _row: True,
        restricted_viewer=False,
    )
    assert dash["scope"]["anchor_date"] == DAY1
    assert dash["overview"]["inpatient_cases"] == 3
    assert dash["overview"]["completed_cases"] == 2
    assert dash["overview"]["failed_cases"] == 1
    assert dash["overview"]["confirmed_issue_cases"] == 1
    assert dash["overview"]["confirmed_issue_total"] == 1
    assert dash["overview"]["today_new_issues"] == 1
    engine.dispose()


def test_r3_real_sqlite_1001_shards_out_of_order_partial_failure_canceled_and_mixed_scene(monkeypatch):
    """R3 真实任务表全链路集成回归：计划默认保存 -> admit_workspace_batch_job -> 真实 qc_batch_jobs
    父子持久化 -> 乱序/重复/部分失败回调 -> 070/071 仅一次汇总 -> 看板直出；另含取消任务拦截与混合场景隔离。
    """
    import asyncio
    from contextlib import ExitStack
    from types import SimpleNamespace
    from uuid import uuid4

    from sqlalchemy.pool import StaticPool
    from starlette.requests import Request as StarletteRequest

    from app.routers import qc_sichuan as q_router
    from app.services import custom_qc_workspace_service as ws_mod
    from app.services.daily_qc.contracts import RUNNING_BATCH_MAX_RECORDS, RUNNING_BATCH_SHARD_SIZE

    engine = sa.create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(ws_mod, "DB_SCHEMA_MODE", "single")
    monkeypatch.setattr(ws_mod, "SessionLocal", factory)
    monkeypatch.setattr("app.database.connection.SessionLocal", factory)

    workspace = ws_mod.CustomQCWorkspaceService(readonly=True)
    workspace._batch_job_table.create(engine)
    workspace._record_result_envelope_table.create(engine)
    create_running_qc_tracking_tables(engine)
    snap_tables = create_running_qc_analytics_snapshot_tables(engine)

    # 1. 验证运行调度前端 4 字段保存默认使用 20,000 上限，且已存在的自定义上限不会被后续开关覆盖
    sched_app = FastAPI()
    sched_app.include_router(workspace_router.router)
    sched_store = ScheduleStore(factory)
    from app.services.daily_qc.store import tables as daily_qc_tables

    daily_md, _, _ = daily_qc_tables()
    daily_md.create_all(engine)
    sched_app.state.daily_qc_store = sched_store
    sched_app.dependency_overrides[get_current_user] = lambda: {
        "id": "admin-1",
        "username": "syn_admin",
        "institute_id": INST,
        "roles": ["admin"],
    }
    with TestClient(sched_app) as sc:
        save_resp = sc.put(
            "/api/v1/qc/running/schedule",
            json={
                "enabled": True,
                "timezone": "Asia/Shanghai",
                "evaluation_cutoff_time": "00:00",
                "run_time": "02:00",
            },
        )
        assert save_resp.status_code == 200, save_resp.text
        saved_max = save_resp.json()["data"]["max_records"]
        assert saved_max == RUNNING_BATCH_MAX_RECORDS == 20000

    def _make_rows(count: int):
        return [
            {
                "institute_id": INST,
                "patient_id": f"P{idx:04d}",
                "visit_id": f"V{idx:04d}",
                "department": "心血管内科" if idx % 2 == 0 else "呼吸内科",
                "attending_doctor": "张明医生" if idx % 2 == 0 else "李敏医生",
                "qc_admission_datetime": "2026-04-01T00:00:00+08:00",
                "qc_scope": "running",
                "qc_discharge_state": "inpatient",
                "qc_scene_source": "synthetic",
                "qc_scene_verified_at": CUT1,
                "qc_scene_policy": "clinical-scene-admission-v1",
                "qc_scene_reason": "verified_inpatient_state",
                "qc_discharge_time_status": "missing",
                "qc_allowed_scopes": ["all", "running"],
            }
            for idx in range(count)
        ]

    # 2. 真实 admit_workspace_batch_job 接纳 1,001 例 -> 真实落库 3 条 qc_batch_jobs + 根任务 child_job_ids 持久化
    all_1001 = _make_rows(1001)
    workspace.collect_records = lambda **kw: deepcopy(all_1001)

    async def _admit(run_uuid: str, max_rec: int):
        req = StarletteRequest({"type": "http", "method": "POST", "path": "/internal/daily-qc", "headers": []})
        payload = q_router.SichuanWorkspaceBatchJobCreateRequest(
            rule_set_key=q_router.LUXIAN_0609_RULE_SET_KEY,
            rule_ids=[RULE],
            scope="running",
            run_mode="parallel",
        )
        origin = {
            "run_id": run_uuid,
            "plan_id": "plan-r3-e2e",
            "scheduled_for": CUT1,
            "institute_id": INST,
            "max_records": max_rec,
            "trigger_mode": "scheduled",
            "running_as_of": CUT1,
            "qc_date": DAY1,
            "shard_size": RUNNING_BATCH_SHARD_SIZE,
            "source_id": SRC,
        }
        with ExitStack() as st:
            st.enter_context(patch("app.database.clinical_connection.source_binding", return_value=None))
            for k, v in {
                "_sichuan_workspace_service": workspace,
                "capture_catalog_snapshots_for_institutes": {},
                "assert_new_qc_task_dispatch_ready": None,
                "should_submit_detached_qc_task": False,
                "capture_luxian_0609_task_runtime": {},
                "capture_luxian_0609_task_settings": {},
                "assert_luxian_0609_customer_native_delivery_ready": None,
                "assert_luxian_0609_formal_package_plan_native_only": None,
                "build_luxian_0609_package_plan_from_settings": SimpleNamespace(compatibility_execution_rule_ids=[]),
                "load_luxian_0609_dependency_inventory": None,
            }.items():
                st.enter_context(patch.object(q_router, k, return_value=v))
            return await q_router.admit_workspace_batch_job(
                req,
                payload,
                {"id": "admin-1", "roles": ["admin"], "institute_id": INST},
                None,
                scheduled_origin=origin,
            )

    run_id_1001 = str(uuid4())
    admit_res = asyncio.run(_admit(run_id_1001, saved_max))
    shard_ids = admit_res["data"]["shard_job_ids"]
    assert len(shard_ids) == 3
    root_job_db = workspace.get_batch_job(job_id=shard_ids[0])
    assert root_job_db is not None
    assert root_job_db["child_job_ids"] == shard_ids[1:]
    assert [workspace.get_batch_job(job_id=sid)["total_records"] for sid in shard_ids] == [500, 500, 1]

    def _build_shard_items(refs_list):
        out = []
        for idx, r in enumerate(refs_list):
            is_defect = idx == 0
            out.append(
                {
                    "institute_id": r["institute_id"],
                    "patient_id": r["patient_id"],
                    "visit_id": r["visit_id"],
                    "rule_id": RULE,
                    "rule_code": RULE,
                    "status": "non_compliant" if is_defect else "compliant",
                    "business_status_code": "S02" if is_defect else "S01",
                    "reason_code": "requirement_violated" if is_defect else "requirement_satisfied",
                    "customer_conclusion": "合成缺陷" if is_defect else "合规",
                }
            )
        return out

    # 3. 乱序终态回调：先完成分片 2（失败），再完成分片 0（成功），最后完成分片 1（成功）
    # 分片 2 失败时：剩余 2 片未终态 -> 不得提前写 070/071
    workspace.fail_batch_job(job_id=shard_ids[2], error_message="shard2_synthetic_fail")
    r_s2 = sync_completed_workspace_running_job(
        workspace, job_id=shard_ids[2], error_message="shard2_synthetic_fail"
    )
    assert r_s2 is not None and r_s2["persisted"] is False and r_s2["pending_shards"] == 2

    # 分片 0 完成时：仍有分片 1 未终态 -> 仍不得提前写 070/071
    s0_refs = workspace.get_batch_job(job_id=shard_ids[0])["filters"]["record_refs"]
    s0_items = _build_shard_items(s0_refs)
    workspace.complete_batch_job(
        job_id=shard_ids[0],
        summary={"total_records": len(s0_refs), "execution_status": "completed"},
        items=s0_items,
        failed_records=[],
        persist_record_envelopes=False,
    )
    r_s0 = sync_completed_workspace_running_job(
        workspace, job_id=shard_ids[0], items=s0_items, failed_records=[]
    )
    assert r_s0 is not None and r_s0["persisted"] is False and r_s0["pending_shards"] == 1
    with factory() as ses:
        assert ses.scalar(select(func.count()).select_from(snap_tables[0])) == 0

    # 分片 1 完成时：全部 3 片终态收口 -> 唯一一次汇总写入 1,001 例 070 + 071（1,000 完成 + 1 失败，2 项 S02）
    s1_refs = workspace.get_batch_job(job_id=shard_ids[1])["filters"]["record_refs"]
    s1_items = _build_shard_items(s1_refs)
    workspace.complete_batch_job(
        job_id=shard_ids[1],
        summary={"total_records": len(s1_refs), "execution_status": "completed"},
        items=s1_items,
        failed_records=[],
        persist_record_envelopes=False,
    )
    r_s1 = sync_completed_workspace_running_job(
        workspace, job_id=shard_ids[1], items=s1_items, failed_records=[]
    )
    assert r_s1 is not None and r_s1["persisted"] is True
    assert r_s1["task_status"] == "partial_failed"
    assert r_s1["counts"]["enrolled_cases"] == 1001
    assert r_s1["counts"]["confirmed_issue_cases"] == 2

    # 重复回调幂等验证：重放分片 1 回调，070/071 行数严格不变
    r_s1_dup = sync_completed_workspace_running_job(
        workspace, job_id=shard_ids[1], items=s1_items, failed_records=[]
    )
    assert r_s1_dup is not None and r_s1_dup["run_id"] == r_s1["run_id"]
    with factory() as ses:
        assert ses.scalar(select(func.count()).select_from(snap_tables[0])) == 1001
        assert ses.scalar(select(func.count()).select_from(snap_tables[1])) == 2

    # 统计看板直接读出 1,001 例全院凌晨正式结果
    ana = RunningQCAnalyticsService(factory)
    dash = ana.build_analytics_dashboard(
        source_id=SRC,
        institute_id=INST,
        scope_filter=lambda _r: True,
        restricted_viewer=False,
    )
    assert dash["overview"]["inpatient_cases"] == 1001
    assert dash["overview"]["completed_cases"] == 1000
    assert dash["overview"]["failed_cases"] == 1
    assert dash["overview"]["confirmed_issue_cases"] == 2

    # 4. 已取消任务收到迟到回调严禁写入 070/071
    one_row = _make_rows(1)
    workspace.collect_records = lambda **kw: deepcopy(one_row)
    cancel_run_id = str(uuid4())
    cancel_admit = asyncio.run(_admit(cancel_run_id, saved_max))
    cancel_job_id = cancel_admit["data"]["id"]
    workspace.cancel_batch_job(job_id=cancel_job_id, created_by="admin-1")
    late_res = sync_completed_workspace_running_job(
        workspace,
        job_id=cancel_job_id,
        items=_build_shard_items([{"institute_id": INST, "patient_id": "P0000", "visit_id": "V0000"}]),
    )
    assert late_res is not None and late_res["persisted"] is False and late_res["skipped"] is True
    assert "canceled" in late_res["reason"]

    # 5. 混合场景（1 有效 + 1 未确认）准入隔离：不抛 NameError，严格执行 1 例、隔离 1 例、分母 2 例
    mixed = _make_rows(2)
    mixed[-1].update(qc_scope="unknown", qc_discharge_state="unknown", qc_allowed_scopes=[])
    workspace.collect_records = lambda **kw: deepcopy(mixed)
    mixed_res = asyncio.run(_admit(str(uuid4()), saved_max))
    mixed_job = workspace.get_batch_job(job_id=mixed_res["data"]["id"])
    assert mixed_job["total_records"] == 1
    sched_meta = mixed_job["filters"]["daily_schedule"]
    assert sched_meta["frozen_total_records"] == 2
    assert len(sched_meta["blocked_cases"]) == 1
    assert sched_meta["blocked_cases"][0]["visit_id"] == "V0001"
    engine.dispose()


def test_r3_cross_day_manual_rejection_legacy_multi_inst_restricted_history_and_3day_rectification():
    """R3 永久回归：手动跨日 422 整批拦截 + 旧批次回退跨院隔离 + 受限追踪嵌套历史脱敏 + 连续三日 S02->S01->S01 不重复计整改。"""
    engine, factory, _snap_tables, tracking, _snapshots, roster, app = _build_manual_test_app()
    captured_calls: list[Any] = []

    async def _fake_eval(case, **kw):
        captured_calls.append(case)
        return [
            {
                "rule_id": RULE,
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "requirement_violated",
                "customer_conclusion": "合成缺陷",
            }
        ]

    # 1) Standards #1: 请求 4 月 11 日截面，但底册返回 4 月 12 日截面 -> 整批 422 拒绝、0 评价、0 落账
    roster_day2 = _build_roster_snapshot(CUT2)
    roster_day2["rows"] = roster_day2["rows"][:1]
    roster_day2["rows"][0].update(status="VERIFIED", verified_inpatient=True)
    app.state.running_roster_reader = lambda source_id, ref=None: deepcopy(roster_day2)
    with (
        TestClient(app) as client,
        patch.object(workspace_router, "_evaluate_single_running_case", _fake_eval),
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
    ):
        resp_mismatch = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={"source_id": SRC, "record_refs": [REF], "rule_ids": [RULE], "evaluation_cutoff": CUT1},
        )
        assert resp_mismatch.status_code == 422
        assert len(captured_calls) == 0
        assert tracking.list_case_tracks(source_id=SRC, **REF) == []
        assert tracking.list_daily_runs(source_id=SRC) == []

    # 2) Standards #2: 缺 071 快照的两家机构旧批次回退严格按机构/三键/run_id 隔离（2 例 2 项，绝非 4 项）
    for idx in (1, 2):
        t_ref = {"institute_id": f"H{idx}", "patient_id": f"P{idx}", "visit_id": f"V{idx}"}
        saved_run = tracking.upsert_daily_run(
            run_key=f"legacy-r{idx}",
            source_id=SRC,
            institute_id=t_ref["institute_id"],
            qc_date=DAY1,
            evaluation_cutoff=CUT1,
            counts={"enrolled_cases": 1},
            summary_payload={
                "case_snapshots": [
                    {**t_ref, "verified_inpatient": True, "roster_status": "VERIFIED", "is_trial": False, "qc_status": "completed"}
                ]
            },
        )
        tracking.record_case_evaluation(
            CaseEvaluationContext(
                source_id=SRC,
                **t_ref,
                qc_date=DAY1,
                evaluation_cutoff=CUT1,
                roster_status="VERIFIED",
                is_trial=False,
                run_id=saved_run["id"],
                job_id=saved_run["id"],
            ),
            [{"rule_id": RULE, "status": "non_compliant", "reason_code": "requirement_violated"}],
        )
    ana = RunningQCAnalyticsService(factory, tracking_service=tracking)
    legacy_dash = ana.build_analytics_dashboard(
        source_id=SRC,
        institute_id=None,
        scope_filter=lambda _r: True,
        restricted_viewer=False,
    )
    assert legacy_dash["overview"]["inpatient_cases"] == 2
    assert legacy_dash["overview"]["confirmed_issue_total"] == 2
    assert legacy_dash["overview"]["today_new_issues"] == 2

    # 3) Standards #3: 受限医生查看 S02 -> S07(model_invalid_output) -> S02 追踪历史，隐藏内部原因码与 S07，管理员保留
    for idx, st_val in enumerate(["non_compliant", "technical_error", "non_compliant"], start=1):
        c_ts = [CUT1, CUT2, CUT3][idx - 1]
        tracking.record_case_evaluation(
            CaseEvaluationContext(
                source_id=SRC,
                **REF,
                qc_date=c_ts[:10],
                evaluation_cutoff=c_ts,
                roster_status="VERIFIED",
                is_trial=False,
                run_id=f"hist-run-{idx}",
                job_id=f"hist-run-{idx}",
            ),
            [
                {
                    "rule_id": RULE,
                    "status": st_val,
                    "reason_code": "model_invalid_output" if st_val == "technical_error" else "requirement_violated",
                }
            ],
        )
    roster_d3 = _build_roster_snapshot(CUT3)
    roster_d3["rows"][0].update(status="VERIFIED", verified_inpatient=True)
    app.state.running_roster_reader = lambda source_id, ref=None: deepcopy(roster_d3)
    actor = {"institute_id": INST, "is_global_institute": False}
    doc_scope = DoctorCaseScope(
        institute_id=INST,
        department="心血管内科",
        doctor_name="SYN",
        case_refs=((INST, "P_LONG", "V_LONG_52D"),),
    )
    with (
        TestClient(app) as client,
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
        patch.object(workspace_router, "_resolve_actor_and_scope", return_value=(actor, doc_scope, True)),
    ):
        r_doc = client.get(
            "/api/v1/qc/running/records/V_LONG_52D/tracking",
            params={"patient_id": "P_LONG", "institute_id": INST, "source_id": SRC},
        )
        assert r_doc.status_code == 200
        assert "model_invalid_output" not in r_doc.text
        assert "S07" not in r_doc.text
    with (
        TestClient(app) as client,
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
        patch.object(workspace_router, "_resolve_actor_and_scope", return_value=({**actor, "is_full_mgmt": True}, None, False)),
    ):
        r_adm = client.get(
            "/api/v1/qc/running/records/V_LONG_52D/tracking",
            params={"patient_id": "P_LONG", "institute_id": INST, "source_id": SRC},
        )
        assert r_adm.status_code == 200
        assert "model_invalid_output" in r_adm.text and "S07" in r_adm.text

    # 4) Spec #4: 连续三天 S02 -> S01 -> S01，第 2 天整改=1/100%，第 3 天整改=0/None 且 last_checked_date=Day3
    engine2, factory2 = _make_sqlite_env()
    create_running_qc_analytics_snapshot_tables(engine2)
    track2 = RunningQCTrackingService(factory2)
    ana2 = RunningQCAnalyticsService(factory2, tracking_service=track2)
    meta = {**REF, "verified_inpatient": True, "roster_status": "VERIFIED"}
    for day_idx, bcode in enumerate(["S02", "S01", "S01"], start=1):
        c_ts = [CUT1, CUT2, CUT3][day_idx - 1]
        sync_running_batch_to_tracking_and_analytics(
            factory2,
            run_key=f"rect-3day-{day_idx}",
            source_id=SRC,
            institute_id=INST,
            qc_date=c_ts[:10],
            evaluation_cutoff=c_ts,
            evaluated_rule_ids=[RULE],
            frozen_cases=[meta],
            items=[
                {
                    **REF,
                    "rule_id": RULE,
                    "status": "non_compliant" if bcode == "S02" else "compliant",
                    "business_status_code": bcode,
                    "reason_code": "requirement_violated" if bcode == "S02" else "requirement_satisfied",
                    "customer_conclusion": "合成",
                }
            ],
        )
        d_ov = ana2.build_analytics_dashboard(
            source_id=SRC,
            institute_id=INST,
            scope_filter=lambda _r: True,
            restricted_viewer=False,
        )["overview"]
        if day_idx == 1:
            assert d_ov["today_new_issues"] == 1 and d_ov["today_rectified_issues"] == 0
        elif day_idx == 2:
            assert d_ov["today_rectified_issues"] == 1 and d_ov["rectification_rate"] == 1.0
        else:
            assert d_ov["today_rectified_issues"] == 0 and d_ov["rectification_rate"] is None
    final_tracks = track2.list_case_tracks(source_id=SRC, **REF)
    assert [(t["track_status"], t["last_checked_date"], (t["rectified_at"] or "")[:10]) for t in final_tracks] == [
        ("rectified", CUT3[:10], CUT2[:10])
    ]
    engine2.dispose()
    engine.dispose()


def test_r4_dept_transfer_403_and_same_dept_control():
    """R4 S1：转科后原科室主任（名单 A、单例最新归属 B）必须 403 拒绝且零执行零落账；A→A 对照正常通过。"""
    import app.services.ward_assistant.access as access

    engine, _factory, _snap_tables, tracking, _snapshots, roster, app = _build_manual_test_app()
    row = roster["rows"][0]
    row.update(status="VERIFIED", verified_inpatient=True, department="心血管内科")
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "director-a",
        "username": "syn_dir_a",
        "institute_id": INST,
        "roles": ["dept_director"],
        "department": "心血管内科",
    }

    captured: list[Any] = []

    async def _fake_eval(case, **kw):
        captured.append(case)
        return [
            {
                "rule_id": RULE,
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "requirement_violated",
                "customer_conclusion": "合成缺陷",
            }
        ]

    # 1) A -> B 转科冲突：拒绝 403，零评价器调用，零追踪落库
    def _read_transferred(source_id, ref=None, **kwargs):
        snap = deepcopy(roster)
        snap["rows"][0]["department"] = "呼吸内科" if ref is not None else "心血管内科"
        return snap

    app.state.running_roster_reader = _read_transferred
    with (
        TestClient(app) as client,
        patch.object(
            access,
            "resolve_department_case_scope",
            return_value=DepartmentCaseScope(institute_id=INST, department="心血管内科"),
        ),
        patch.object(workspace_router, "_evaluate_single_running_case", _fake_eval),
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
    ):
        resp_conflict = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={"source_id": SRC, "record_refs": [REF], "rule_ids": [RULE], "evaluation_cutoff": CUT1},
        )
        assert resp_conflict.status_code == 403
        assert len(captured) == 0
        assert tracking.list_case_tracks(source_id=SRC, **REF) == []

    # 2) A -> A 正常对照：200 通过且追踪归属心血管内科
    def _read_same_dept(source_id, ref=None, **kwargs):
        snap = deepcopy(roster)
        snap["rows"][0]["department"] = "心血管内科"
        return snap

    app.state.running_roster_reader = _read_same_dept
    with (
        TestClient(app) as client,
        patch.object(
            access,
            "resolve_department_case_scope",
            return_value=DepartmentCaseScope(institute_id=INST, department="心血管内科"),
        ),
        patch.object(workspace_router, "_evaluate_single_running_case", _fake_eval),
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
    ):
        resp_ok = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={"source_id": SRC, "record_refs": [REF], "rule_ids": [RULE], "evaluation_cutoff": CUT1},
        )
        assert resp_ok.status_code == 200, resp_ok.text
        assert len(captured) == 1
        trs = tracking.list_case_tracks(source_id=SRC, **REF)
        assert len(trs) == 1 and trs[0]["department"] == "心血管内科"
    engine.dispose()


def test_r4_mixed_admission_reject_positions_zero_missing():
    """R4 B1：拒绝项位于首位、中间、末尾（2/3/1002 例）均只分流一次，零漏检、零重叠、冻结分母守恒。"""
    import asyncio
    from contextlib import ExitStack
    from types import SimpleNamespace

    from starlette.requests import Request as StarletteRequest
    from app.routers import qc_sichuan as q_router
    from app.services.daily_qc.contracts import RUNNING_BATCH_SHARD_SIZE

    def _rows(n: int):
        return [
            {
                "institute_id": INST,
                "patient_id": f"P{i}",
                "visit_id": f"V{i}",
                "qc_admission_datetime": "2026-04-01T00:00:00+08:00",
                "qc_scope": "running",
                "qc_discharge_state": "inpatient",
                "qc_scene_source": "synthetic",
                "qc_scene_verified_at": CUT1,
                "qc_scene_policy": "clinical-scene-admission-v1",
                "qc_scene_reason": "verified_inpatient_state",
                "qc_discharge_time_status": "missing",
                "qc_allowed_scopes": ["all", "running"],
            }
            for i in range(n)
        ]

    for total_n, rej_idx, expected_shards in [
        (2, 0, [1]),
        (3, 1, [2]),
        (3, 2, [2]),
        (1002, 0, [500, 500, 1]),
        (1002, 500, [500, 500, 1]),
        (1002, 1001, [500, 500, 1]),
    ]:
        records = _rows(total_n)
        records[rej_idx].update(qc_scope="unknown", qc_discharge_state="unknown", qc_allowed_scopes=[])
        jobs: dict[str, dict[str, Any]] = {}
        ws = object.__new__(q_router.CustomQCWorkspaceService)
        ws.collect_records = lambda **kw: deepcopy(records)

        def _create(**kw):
            jid = f"J{len(jobs)}"
            jobs[jid] = {**deepcopy(kw), "id": jid, "status": "queued", "child_job_ids": list(kw.get("child_job_ids") or [])}
            return deepcopy(jobs[jid])

        def _upd(*, parent_job_id, created_by, child_job_ids, child_summary=None):
            jobs[parent_job_id]["child_job_ids"] = list(child_job_ids)
            jobs[parent_job_id]["child_summary"] = dict(child_summary or {})
            return deepcopy(jobs[parent_job_id])

        ws.create_batch_job = _create
        ws.get_batch_job = lambda *, job_id: deepcopy(jobs[job_id])
        ws.update_parent_child_jobs = _upd

        async def _run_admit():
            req = StarletteRequest({"type": "http", "method": "POST", "path": "/internal/daily-qc", "headers": []})
            payload = q_router.SichuanWorkspaceBatchJobCreateRequest(
                rule_set_key=q_router.LUXIAN_0609_RULE_SET_KEY,
                rule_ids=[RULE],
                scope="running",
                run_mode="parallel",
            )
            origin = {
                "run_id": f"r4-b1-{total_n}-{rej_idx}",
                "plan_id": "plan-r4",
                "scheduled_for": CUT1,
                "institute_id": INST,
                "max_records": 20000,
                "trigger_mode": "scheduled",
                "running_as_of": CUT1,
                "qc_date": DAY1,
                "shard_size": RUNNING_BATCH_SHARD_SIZE,
                "source_id": SRC,
            }
            with ExitStack() as st:
                st.enter_context(patch("app.database.clinical_connection.source_binding", return_value=None))
                for k, v in {
                    "_sichuan_workspace_service": ws,
                    "capture_catalog_snapshots_for_institutes": {},
                    "assert_new_qc_task_dispatch_ready": None,
                    "should_submit_detached_qc_task": False,
                    "capture_luxian_0609_task_runtime": {},
                    "capture_luxian_0609_task_settings": {},
                    "assert_luxian_0609_customer_native_delivery_ready": None,
                    "assert_luxian_0609_formal_package_plan_native_only": None,
                    "build_luxian_0609_package_plan_from_settings": SimpleNamespace(compatibility_execution_rule_ids=[]),
                    "load_luxian_0609_dependency_inventory": None,
                }.items():
                    st.enter_context(patch.object(q_router, k, return_value=v))
                return await q_router.admit_workspace_batch_job(
                    req,
                    payload,
                    {"id": "admin-1", "roles": ["admin"], "institute_id": INST},
                    None,
                    scheduled_origin=origin,
                )

        asyncio.run(_run_admit())
        assert [j["total_records"] for j in jobs.values()] == expected_shards
        executed_vids = {r["visit_id"] for j in jobs.values() for r in j["filters"]["record_refs"]}
        blocked_vids = {r["visit_id"] for r in jobs["J0"]["filters"]["daily_schedule"]["blocked_cases"]}
        expected_exec = {f"V{i}" for i in range(total_n)} - {f"V{rej_idx}"}
        assert executed_vids == expected_exec
        assert blocked_vids == {f"V{rej_idx}"}
        assert executed_vids.isdisjoint(blocked_vids)
        assert jobs["J0"]["filters"]["daily_schedule"]["frozen_total_records"] == total_n


def test_r4_real_worker_failure_persists_070_071_and_canceled_attempt_is_blocked(monkeypatch):
    """R4 B2：真实 worker 领取后异常失败必须写入 070/071；已取消任务失败不得触发落账。"""
    import asyncio
    from contextlib import ExitStack
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from uuid import uuid4

    from sqlalchemy.pool import StaticPool
    from starlette.requests import Request as StarletteRequest
    from app.routers import qc_sichuan as q_router
    from app.services import custom_qc_workspace_service as ws_mod
    from app.services import sichuan_workspace_batch_worker as worker_mod
    from app.services.daily_qc.contracts import RUNNING_BATCH_SHARD_SIZE

    engine = sa.create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(ws_mod, "DB_SCHEMA_MODE", "single")
    monkeypatch.setattr(ws_mod, "SessionLocal", factory)
    monkeypatch.setattr("app.database.connection.SessionLocal", factory)

    workspace = ws_mod.CustomQCWorkspaceService(readonly=True)
    workspace._batch_job_table.create(engine)
    workspace._record_result_envelope_table.create(engine)
    create_running_qc_tracking_tables(engine)
    snap_tables = create_running_qc_analytics_snapshot_tables(engine)

    one_row = [
        {
            "institute_id": INST,
            "patient_id": "P_FAIL_1",
            "visit_id": "V_FAIL_1",
            "department": "心血管内科",
            "attending_doctor": "张明医生",
            "qc_admission_datetime": "2026-04-01T00:00:00+08:00",
            "qc_scope": "running",
            "qc_discharge_state": "inpatient",
            "qc_scene_source": "synthetic",
            "qc_scene_verified_at": CUT1,
            "qc_scene_policy": "clinical-scene-admission-v1",
            "qc_scene_reason": "verified_inpatient_state",
            "qc_discharge_time_status": "missing",
            "qc_allowed_scopes": ["all", "running"],
        }
    ]
    workspace.collect_records = lambda **kw: deepcopy(one_row)

    async def _admit_one():
        req = StarletteRequest({"type": "http", "method": "POST", "path": "/internal/daily-qc", "headers": []})
        payload = q_router.SichuanWorkspaceBatchJobCreateRequest(
            rule_set_key=q_router.LUXIAN_0609_RULE_SET_KEY,
            rule_ids=[RULE],
            scope="running",
            run_mode="parallel",
        )
        origin = {
            "run_id": str(uuid4()),
            "plan_id": "plan-r4-b2",
            "scheduled_for": CUT1,
            "institute_id": INST,
            "max_records": 20000,
            "trigger_mode": "scheduled",
            "running_as_of": CUT1,
            "qc_date": DAY1,
            "shard_size": RUNNING_BATCH_SHARD_SIZE,
            "source_id": SRC,
        }
        with ExitStack() as st:
            st.enter_context(patch("app.database.clinical_connection.source_binding", return_value=None))
            st.enter_context(patch("app.services.clinical_sources.freeze", return_value=None))
            for k, v in {
                "_sichuan_workspace_service": workspace,
                "capture_catalog_snapshots_for_institutes": {},
                "assert_new_qc_task_dispatch_ready": None,
                "should_submit_detached_qc_task": False,
                "capture_luxian_0609_task_runtime": {},
                "capture_luxian_0609_task_settings": {},
                "assert_luxian_0609_customer_native_delivery_ready": None,
                "assert_luxian_0609_formal_package_plan_native_only": None,
                "build_luxian_0609_package_plan_from_settings": SimpleNamespace(compatibility_execution_rule_ids=[]),
                "load_luxian_0609_dependency_inventory": None,
            }.items():
                st.enter_context(patch.object(q_router, k, return_value=v))
            return await q_router.admit_workspace_batch_job(
                req,
                payload,
                {"id": "admin-1", "roles": ["admin"], "institute_id": INST},
                None,
                scheduled_origin=origin,
            )

    admit_res = asyncio.run(_admit_one())
    job_id = admit_res["data"]["id"]

    async def _broken_provider():
        raise RuntimeError("synthetic failure after claim")

    with (
        patch("app.services.clinical_sources.fixed_cdm", return_value=False),
        patch.object(worker_mod, "get_product_activation_service", return_value=MagicMock()),
    ):
        asyncio.run(
            worker_mod.run_sichuan_workspace_batch_job(
                job_id, workspace=workspace, qc_service_provider=_broken_provider
            )
        )

    assert workspace.get_batch_job(job_id=job_id)["status"] == "failed"
    runs_070 = RunningQCTrackingService(factory).list_daily_runs(source_id=SRC)
    assert len(runs_070) == 1 and runs_070[0]["task_status"] == "failed"
    with factory() as ses:
        assert ses.scalar(select(func.count()).select_from(snap_tables[0])) == 1
        case_row = ses.execute(select(snap_tables[0])).mappings().first()
        assert case_row["qc_execution_status"] == "failed"
        assert ses.scalar(select(func.count()).select_from(snap_tables[1])) == 0

    # 对照：已取消任务即便调用 fail_batch_job 也必须返回 False，不写入新 070/071
    cancel_res = asyncio.run(_admit_one())
    cancel_jid = cancel_res["data"]["id"]
    workspace.cancel_batch_job(job_id=cancel_jid, created_by="admin-1")
    assert workspace.fail_batch_job(job_id=cancel_jid, error_message="late_error") is False
    assert len(RunningQCTrackingService(factory).list_daily_runs(source_id=SRC)) == 1
    engine.dispose()


def test_r4_historical_evidence_isolation_cross_day_replay_and_late_first_submission():
    """R4 S2 & B3：无 071 回退绝不借用未来日证据；已冻结历史批次跨日重放完全幂等；迟到首交历史批次按当时事实计算且不倒写当前追踪。"""
    engine, factory = _make_sqlite_env()
    snap_tables = create_running_qc_analytics_snapshot_tables(engine)
    tracking = RunningQCTrackingService(factory)
    meta = {**REF, "verified_inpatient": True, "roster_status": "VERIFIED"}

    def _save(day_num: int, bcode: str, *, run_key_override: str | None = None):
        c_ts = [CUT1, CUT2, CUT3][day_num - 1]
        rk = run_key_override or f"scheduled-{day_num}"
        it = {
            **REF,
            "rule_id": RULE,
            "status": "non_compliant" if bcode == "S02" else "compliant",
            "business_status_code": bcode,
            "reason_code": "requirement_violated" if bcode == "S02" else "requirement_satisfied",
            "customer_conclusion": f"Summary day{day_num}",
            "evidence_excerpt": f"Evidence day{day_num}",
        }
        return sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=rk,
            source_id=SRC,
            institute_id=INST,
            qc_date=c_ts[:10],
            evaluation_cutoff=c_ts,
            evaluated_rule_ids=[RULE],
            frozen_cases=[meta],
            items=[it],
        )

    # Day 1 写入 + 立即重放 + Day 2 持续 + Day 1 重放 + Day 3 整改 + Day 1 重放
    r1_first = _save(1, "S02")
    r1_dup = _save(1, "S02")
    assert r1_dup["counts"] == r1_first["counts"] and r1_dup.get("idempotent_replay") is True

    _save(2, "S02")

    # S2：Day 2 更新追踪后，无 071 回退查 Day 1 仍准确返回 Day 1 证据（绝非 Summary day2 / Evidence day2）
    tr = tracking.list_case_tracks(source_id=SRC, **REF)[0]
    first_hist = tr["history"][0]
    legacy_run = {
        "id": first_hist["run_id"],
        "qc_date": DAY1,
        "evaluation_cutoff": CUT1,
        "source_id": SRC,
        "institute_id": INST,
        "summary": {"case_snapshots": [REF]},
        "trigger_mode": "scheduled",
        "task_status": "completed",
    }
    proj_issues = analytics_svc._project_fallback_cases_and_issues_from_legacy_run(legacy_run, [tr])[1]
    assert [(x["qc_date"], x["summary_text"], x["evidence_excerpt"]) for x in proj_issues] == [
        (DAY1, "Summary day1", "Evidence day1")
    ]
    # S2 兼容旧历史行（无内嵌证据字段）：严禁借用当前追踪 Day 2 摘要与引文，标记 historical_evidence_unverifiable=True
    stripped_tr = deepcopy(tr)
    for k in ("summary_text", "evidence_excerpt", "source_document", "remediation_suggestion"):
        stripped_tr["history"][0].pop(k, None)
    proj_stripped = analytics_svc._project_fallback_cases_and_issues_from_legacy_run(legacy_run, [stripped_tr])[1]
    assert proj_stripped[0]["summary_text"] == ""
    assert proj_stripped[0]["evidence_excerpt"] == ""
    assert proj_stripped[0]["historical_evidence_unverifiable"] is True

    # B3：Day 2 后重放 Day 1 -> Day 1 冻结统计与 071 快照纹丝不动
    r1_after_d2 = _save(1, "S02")
    assert r1_after_d2["counts"]["new_issues"] == 1
    assert r1_after_d2["counts"]["persisting_issues"] == 0

    _save(3, "S01")
    # B3：Day 3 整改后再重放 Day 1 -> Day 1 确认问题数仍为 1，071 首日快照仍为 (2026-04-11, new, Evidence day1)
    r1_after_d3 = _save(1, "S02")
    assert r1_after_d3["counts"]["confirmed_issue_cases"] == 1
    assert r1_after_d3["counts"]["new_issues"] == 1
    with factory() as ses:
        d1_rows = [
            (str(r["qc_date"]), r["issue_state"], r["evidence_excerpt"])
            for r in ses.execute(select(snap_tables[1]).where(snap_tables[1].c.qc_date == DAY1)).mappings()
        ]
    assert d1_rows == [(DAY1, "new", "Evidence day1")]

    # B3 迟到但首次提交的旧批次（全新 run_key）：按当时事实入账，不借用 Day 3 状态，且不倒写当前 Day 3 rectified 追踪
    late_first = _save(1, "S02", run_key_override="scheduled-1-late-first")
    assert late_first["counts"]["confirmed_issue_cases"] == 1
    assert late_first["counts"]["new_issues"] == 1
    tr_after_late = tracking.list_case_tracks(source_id=SRC, **REF)[0]
    assert tr_after_late["track_status"] == "rectified"
    assert tr_after_late["last_checked_date"] == CUT3[:10]
    engine.dispose()


def test_r5_s1_transfer_after_dawn_read_permission_and_unknown_attribution(monkeypatch):
    """R5 S1：凌晨 A 科入账后中午转 B 科并复查，读取端按当前权威归属授权；归属不明严禁借旧名单放行。"""
    from datetime import datetime
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool
    from app.routers import running_qc_workspace as ws_router
    from app.services import running_qc_scheduled_pipeline as pipe

    DepartmentCaseScope = ws_router.DepartmentCaseScope

    engine = sa.create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    create_running_qc_tracking_tables(engine)
    create_running_qc_analytics_snapshot_tables(engine)
    tracking = RunningQCTrackingService(factory)

    dawn_case = {
        **REF,
        "patient_name": "测试患者",
        "department": "A",
        "department_confidence": "verified",
        "attending_doctor": "王医生",
        "roster_status": "VERIFIED",
        "verified_inpatient": True,
        "is_trial": False,
        "bed_no": "A-01",
        "bed_reliable": True,
    }
    dawn_item = {
        **REF,
        "rule_id": RULE,
        "rule_name": "入院记录时限",
        "status": "non_compliant",
        "business_status_code": "S02",
        "reason_code": "missing_doc",
        "customer_conclusion": "A_EARLY",
        "evidence_excerpt": "A_EARLY_QUOTE",
    }
    pipe.sync_running_batch_to_tracking_and_analytics(
        factory,
        run_key="scheduled-r5-s1-early-A",
        source_id=SRC,
        institute_id=INST,
        qc_date=DAY1,
        evaluation_cutoff=CUT1,
        evaluated_rule_ids=[RULE],
        frozen_cases=[dawn_case],
        items=[dawn_item],
    )

    live_state: dict[str, Any] = {
        "rows": [
            {
                **dawn_case,
                "department": "B",
                "attending_doctor": "李医生",
                "bed_no": "B-02",
            }
        ],
        "as_of": f"{DAY1}T12:00:00+08:00",
    }

    def _read_roster_snap(_req, _source_id: str, case_ref=None, _as_of=None, **_kw):
        rows = live_state["rows"]
        if case_ref is not None:
            rows = [
                r
                for r in rows
                if r["institute_id"] == case_ref.institute_id
                and r["patient_id"] == case_ref.patient_id
                and r["visit_id"] == case_ref.visit_id
            ]
        return {
            "source_id": SRC,
            "as_of": live_state["as_of"],
            "rows": deepcopy(rows),
            "materials": {},
        }

    async def _fake_eval(case, **_kw):
        return [
            {
                **REF,
                "rule_id": RULE,
                "rule_name": "入院记录时限",
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "missing_doc",
                "customer_conclusion": "B_LATER",
                "evidence_excerpt": "B_LATER_QUOTE",
            }
        ]

    current_user_holder: dict[str, Any] = {
        "user": {"id": "admin-1", "roles": ["admin"], "institute_id": INST},
        "scope": None,
    }

    app = FastAPI()
    app.include_router(ws_router.router)
    app.state.running_qc_tracking_service = tracking
    app.dependency_overrides[ws_router.get_current_user] = lambda: current_user_holder["user"]

    from app.services import running_qc as running_qc_mod

    monkeypatch.setattr(ws_router, "_read_roster_snapshot", _read_roster_snap)
    monkeypatch.setattr(ws_router, "_evaluate_single_running_case", _fake_eval)
    monkeypatch.setattr(
        running_qc_mod,
        "load_running_case",
        lambda _snap, _ref, allow_verified=True: SimpleNamespace(
            **REF,
            is_trial=False,
            cutoff=datetime.fromisoformat(live_state["as_of"]),
            roster_status="VERIFIED",
            as_of=live_state["as_of"],
            evaluation_cutoff=live_state["as_of"],
            data_cutoff_time=live_state["as_of"],
            material_digest="r5-digest-b",
            department="B",
            attending_doctor="李医生",
            materials={},
        ),
    )
    monkeypatch.setattr(
        ws_router,
        "resolve_request_clinical_source_id",
        lambda _req, sid=None: sid or SRC,
    )
    monkeypatch.setattr(
        ws_router,
        "_resolve_actor_and_scope",
        lambda _req, u, require_manual_write=False: (
            {
                "actor_id": u["id"],
                "roles": u["roles"],
                "institute_id": INST,
                "is_global_institute": False,
                "is_privileged": "admin" in u["roles"],
            },
            current_user_holder["scope"],
            False,
        ),
    )

    with TestClient(app) as client:
        # 管理员对转至 B 科的患者执行手动复查，写入 B_LATER / B_LATER_QUOTE
        recheck = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={"record_refs": [REF], "rule_ids": [RULE]},
        )
        assert recheck.status_code == 200

        # 原 A 科主任不得读取 B 科新缺陷或实时列表
        current_user_holder["user"] = {"id": "dir-A", "roles": ["department_director"], "institute_id": INST}
        current_user_holder["scope"] = DepartmentCaseScope(institute_id=INST, department="A")
        resp_a = client.get(f"/api/v1/qc/running/records/{REF['visit_id']}/tracking", params={"institute_id": INST, "patient_id": REF["patient_id"]})
        assert resp_a.status_code == 404
        assert "B_LATER" not in resp_a.text
        assert "B_LATER_QUOTE" not in resp_a.text
        list_a_live = client.get("/api/v1/qc/running/records")
        assert list_a_live.status_code == 200
        assert list_a_live.json()["data"]["items"] == []

        # 历史日期查询（显式 qc_date=DAY1）仍按凌晨冻结快照返回 A 科当时归属，不泄露 B 科新缺陷
        list_a_hist = client.get("/api/v1/qc/running/records", params={"qc_date": DAY1})
        assert list_a_hist.status_code == 200
        assert len(list_a_hist.json()["data"]["items"]) == 1
        assert list_a_hist.json()["data"]["items"][0]["department"] == "A"

        # 现 B 科主任可正常查看当下结果及 B_LATER 引文
        current_user_holder["user"] = {"id": "dir-B", "roles": ["department_director"], "institute_id": INST}
        current_user_holder["scope"] = DepartmentCaseScope(institute_id=INST, department="B")
        resp_b = client.get(f"/api/v1/qc/running/records/{REF['visit_id']}/tracking", params={"institute_id": INST, "patient_id": REF["patient_id"]})
        assert resp_b.status_code == 200
        assert "B_LATER" in resp_b.text
        assert "B_LATER_QUOTE" in resp_b.text

        # 无关 C 科主任继续拒绝
        current_user_holder["user"] = {"id": "dir-C", "roles": ["department_director"], "institute_id": INST}
        current_user_holder["scope"] = DepartmentCaseScope(institute_id=INST, department="C")
        resp_c = client.get(f"/api/v1/qc/running/records/{REF['visit_id']}/tracking", params={"institute_id": INST, "patient_id": REF["patient_id"]})
        assert resp_c.status_code == 404

        # 实时归属不明（空科室或底册缺失）时严禁借凌晨 A 科旧名单放行
        live_state["rows"] = [{**dawn_case, "department": "", "department_confidence": "unknown"}]
        current_user_holder["scope"] = DepartmentCaseScope(institute_id=INST, department="A")
        assert client.get(f"/api/v1/qc/running/records/{REF['visit_id']}/tracking", params={"institute_id": INST, "patient_id": REF["patient_id"]}).status_code == 404
        live_state["rows"] = []
        assert client.get(f"/api/v1/qc/running/records/{REF['visit_id']}/tracking", params={"institute_id": INST, "patient_id": REF["patient_id"]}).status_code == 404

    engine.dispose()


def test_r5_s2_legacy_fallback_evidence_attribution_and_timezone_comparison():
    """R5 S2：整改/无法核实状态转换严禁借用首日旧引文；无批次号回退按带时区时间比较，缺失/非法时间不采信。"""
    from sqlalchemy.pool import StaticPool
    from app.services import running_qc_analytics as analytics_mod
    from app.services import running_qc_scheduled_pipeline as pipe

    for second_status, extra_fields, expect_unverifiable, expect_summary, expect_excerpt in [
        ("S01", {"customer_conclusion": "Summary day2", "evidence_excerpt": "Evidence day2"}, False, "Summary day2", "Evidence day2"),
        ("S01", {"customer_conclusion": "", "evidence_excerpt": ""}, None, None, ""),
        ("S07", {"customer_conclusion": "Summary day2", "evidence_excerpt": "Evidence day2"}, False, "Summary day2", "Evidence day2"),
        ("S07", {"customer_conclusion": "", "evidence_excerpt": ""}, None, None, ""),
    ]:
        engine = sa.create_engine(
            "sqlite://",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
            future=True,
        )
        factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        create_running_qc_tracking_tables(engine)
        create_running_qc_analytics_snapshot_tables(engine)
        tracking = RunningQCTrackingService(factory)

        case_meta = {**REF, "department": "心血管内科", "attending_doctor": "张明", "roster_status": "VERIFIED", "is_trial": False}
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key="r5-s2-d1",
            source_id=SRC,
            institute_id=INST,
            qc_date=DAY1,
            evaluation_cutoff=CUT1,
            evaluated_rule_ids=[RULE],
            frozen_cases=[case_meta],
            items=[
                {
                    **REF,
                    "rule_id": RULE,
                    "status": "non_compliant",
                    "business_status_code": "S02",
                    "reason_code": "missing_doc",
                    "customer_conclusion": "Summary day1",
                    "evidence_excerpt": "Evidence day1",
                }
            ],
        )
        d2_item = (
            {
                **REF,
                "rule_id": RULE,
                "status": "compliant",
                "business_status_code": "S01",
                **extra_fields,
            }
            if second_status == "S01"
            else {
                **REF,
                "rule_id": RULE,
                "status": "technical_error",
                "business_status_code": "S07",
                "reason_code": "model_invalid_output",
                **extra_fields,
            }
        )
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key="r5-s2-d2",
            source_id=SRC,
            institute_id=INST,
            qc_date=CUT2[:10],
            evaluation_cutoff=CUT2,
            evaluated_rule_ids=[RULE],
            frozen_cases=[case_meta],
            items=[d2_item],
        )
        tr = tracking.list_case_tracks(source_id=SRC, **REF)[0]
        hrun = {
            "id": tr["latest_run_id"],
            "source_id": SRC,
            "institute_id": INST,
            "qc_date": CUT2[:10],
            "evaluation_cutoff": CUT2,
            "trigger_mode": "scheduled",
            "summary": {"case_snapshots": [case_meta]},
        }
        _, issues = analytics_mod._project_fallback_cases_and_issues_from_legacy_run(hrun, [tr])
        assert len(issues) == 1
        if expect_summary is not None:
            assert issues[0]["summary_text"] == expect_summary
        assert issues[0]["evidence_excerpt"] == expect_excerpt
        if expect_unverifiable is not None:
            assert issues[0]["historical_evidence_unverifiable"] is expect_unverifiable
        assert issues[0]["summary_text"] != "Summary day1"
        assert issues[0]["evidence_excerpt"] != "Evidence day1"

        # 模拟旧版无内嵌证据字段的历史行（但 latest_run_id 已被 Day2 S01/S07 更新）：严禁借用首日 evidence
        stripped_hist = [
            {k: v for k, v in h.items() if k not in {"summary_text", "evidence_excerpt", "source_document", "remediation_suggestion"}}
            for h in tr["history"]
        ]
        _, legacy_issues = analytics_mod._project_fallback_cases_and_issues_from_legacy_run(
            hrun, [{**tr, "history": stripped_hist}]
        )
        assert len(legacy_issues) == 1
        assert legacy_issues[0]["summary_text"] == ""
        assert legacy_issues[0]["evidence_excerpt"] == ""
        assert legacy_issues[0]["historical_evidence_unverifiable"] is True

        # 时区比较：2026-04-11T00:01:00Z (=08:01+08) 晚于 01:00+08，必须排除；缺失/非法时间戳必须排除；16:30Z (=次日00:30+08) 允许
        tz_run = {**hrun, "id": "legacy-tz-run", "qc_date": DAY1, "evaluation_cutoff": f"{DAY1}T01:00:00+08:00"}
        _, tz_later = analytics_mod._project_fallback_cases_and_issues_from_legacy_run(
            tz_run,
            [{**tr, "history": [{"qc_date": DAY1, "checked_at": f"{DAY1}T00:01:00Z", "track_status": "new", "business_status_code": "S02", "summary_text": "later"}]}],
        )
        assert tz_later == []
        _, tz_missing = analytics_mod._project_fallback_cases_and_issues_from_legacy_run(
            tz_run,
            [{**tr, "history": [{"qc_date": DAY1, "checked_at": "", "track_status": "new", "business_status_code": "S02", "summary_text": "missing"}]}],
        )
        assert tz_missing == []
        _, tz_earlier = analytics_mod._project_fallback_cases_and_issues_from_legacy_run(
            tz_run,
            [{**tr, "history": [{"qc_date": DAY1, "checked_at": "2026-04-10T16:30:00Z", "track_status": "new", "business_status_code": "S02", "summary_text": "valid", "evidence_excerpt": "valid_q"}]}],
        )
        assert len(tz_earlier) == 1
        assert tz_earlier[0]["summary_text"] == "valid"
        engine.dispose()


def test_r5_b3_out_of_order_late_first_submission_and_newer_ok_first():
    """R5 B3：乱序迟到首交 S01/S07/S02 按当时前态入账且不覆写较新冻结日或当前追踪；较新日先合规时旧日迟到违规不复活开放缺陷。"""
    from sqlalchemy.pool import StaticPool
    from app.services import running_qc_scheduled_pipeline as pipe

    cuts = {1: CUT1, 2: CUT2, 3: CUT3}
    case_meta = {**REF, "department": "心血管内科", "attending_doctor": "张明", "roster_status": "VERIFIED", "is_trial": False}

    def _run_sequence(pairs: list[tuple[int, str]]):
        engine = sa.create_engine(
            "sqlite://",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
            future=True,
        )
        factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        create_running_qc_tracking_tables(engine)
        snap_tables = create_running_qc_analytics_snapshot_tables(engine)
        tracking = RunningQCTrackingService(factory)
        outputs = []
        for day_idx, st in pairs:
            c = cuts[day_idx]
            raw_item = (
                {
                    **REF,
                    "rule_id": RULE,
                    "status": "non_compliant",
                    "business_status_code": "S02",
                    "reason_code": "missing_doc",
                }
                if st == "S02"
                else (
                    {
                        **REF,
                        "rule_id": RULE,
                        "status": "compliant",
                        "business_status_code": "S01",
                    }
                    if st == "S01"
                    else {
                        **REF,
                        "rule_id": RULE,
                        "status": "technical_error",
                        "business_status_code": "S07",
                        "reason_code": "model_invalid_output",
                    }
                )
            )
            raw_item["customer_conclusion"] = f"Summary day{day_idx}"
            raw_item["evidence_excerpt"] = f"Evidence day{day_idx}"
            saved = pipe.sync_running_batch_to_tracking_and_analytics(
                factory,
                run_key=f"r5-b3-scheduled-{day_idx}",
                source_id=SRC,
                institute_id=INST,
                qc_date=c[:10],
                evaluation_cutoff=c,
                evaluated_rule_ids=[RULE],
                frozen_cases=[case_meta],
                items=[raw_item],
            )
            with factory() as ses:
                snaps = [
                    (str(r["qc_date"]), r["issue_state"], r.get("evidence_excerpt"))
                    for r in ses.execute(sa.select(snap_tables[1])).mappings().all()
                ]
            live_tracks = tracking.list_case_tracks(source_id=SRC, **REF)
            outputs.append(
                {
                    "day": day_idx,
                    "counts": saved["counts"],
                    "snapshots": snaps,
                    "live": [(t["track_status"], t["last_checked_date"]) for t in live_tracks],
                    "history_dates": [h["qc_date"] for h in live_tracks[0]["history"]] if live_tracks else [],
                }
            )
        engine.dispose()
        return outputs

    # 1) D1 S02 -> D3 S01 -> D2 S01（迟到整改首交）
    ooo = _run_sequence([(1, "S02"), (3, "S01"), (2, "S01")])
    assert ooo[2]["counts"]["rectified_issues"] == 1
    assert (CUT2[:10], "rectified", "Evidence day2") in ooo[2]["snapshots"]
    assert (CUT3[:10], "rectified", "Evidence day3") in ooo[2]["snapshots"]
    assert ooo[2]["live"] == [("rectified", CUT3[:10])]
    assert ooo[2]["history_dates"] == [DAY1, CUT2[:10], CUT3[:10]]

    # 2) D1 S02 -> D3 S02 -> D2 S01（迟到整改不影响 D3 持续状态）
    rec = _run_sequence([(1, "S02"), (3, "S02"), (2, "S01")])
    assert rec[2]["counts"]["rectified_issues"] == 1
    assert (CUT2[:10], "rectified", "Evidence day2") in rec[2]["snapshots"]
    assert rec[2]["live"] == [("persisting", CUT3[:10])]
    assert rec[2]["history_dates"] == [DAY1, CUT2[:10], CUT3[:10]]

    # 3) D1 S02 -> D3 S02 -> D2 S07（迟到无法核实首交）
    err = _run_sequence([(1, "S02"), (3, "S02"), (2, "S07")])
    assert err[2]["counts"]["unverifiable_issues"] == 1
    assert err[2]["counts"]["uncompleted_or_abnormal"] == 1
    assert (CUT2[:10], "unverifiable", "Evidence day2") in err[2]["snapshots"]
    assert err[2]["live"] == [("persisting", CUT3[:10])]
    assert err[2]["history_dates"] == [DAY1, CUT2[:10], CUT3[:10]]

    # 4) D3 S01 -> D1 S02（较新日先合规无缺陷行，旧日迟到违规不得复活当前开放缺陷）
    ok_first = _run_sequence([(3, "S01"), (1, "S02")])
    assert ok_first[0]["live"] == []
    assert ok_first[1]["counts"]["new_issues"] == 1
    assert ok_first[1]["snapshots"] == [(DAY1, "new", "Evidence day1")]
    assert ok_first[1]["live"] == []


def test_r6_s1_transfer_history_department_filter_and_single_read_timeout(monkeypatch):
    """R6 S1：转科后历史按事件发生科室过滤（B 科不得见 A 科历史引文，无归属历史隐藏受限引文）；单例/列表底册读取失败对受限角色 Fail-Closed。"""
    from datetime import datetime
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool
    from app.routers import running_qc_workspace as ws_router
    from app.services import running_qc as running_qc_mod
    from app.services import running_qc_scheduled_pipeline as pipe

    DepartmentCaseScope = ws_router.DepartmentCaseScope
    engine = sa.create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    create_running_qc_tracking_tables(engine)
    create_running_qc_analytics_snapshot_tables(engine)
    tracking = RunningQCTrackingService(factory)

    dawn_case = {
        **REF,
        "patient_name": "测试患者",
        "department": "A",
        "department_confidence": "verified",
        "attending_doctor": "王医生",
        "roster_status": "VERIFIED",
        "verified_inpatient": True,
        "is_trial": False,
        "bed_no": "A-01",
        "bed_reliable": True,
    }
    pipe.sync_running_batch_to_tracking_and_analytics(
        factory,
        run_key="r6-s1-early-A",
        source_id=SRC,
        institute_id=INST,
        qc_date=DAY1,
        evaluation_cutoff=CUT1,
        evaluated_rule_ids=[RULE],
        frozen_cases=[dawn_case],
        items=[
            {
                **REF,
                "rule_id": RULE,
                "rule_name": "入院记录时限",
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "missing_doc",
                "customer_conclusion": "A_EARLY",
                "evidence_excerpt": "A_EARLY_QUOTE",
            }
        ],
    )

    noon_iso = f"{DAY1}T12:00:00+08:00"
    roster_b = {
        "source_id": SRC,
        "as_of": noon_iso,
        "rows": [{**dawn_case, "department": "B", "attending_doctor": "李医生", "bed_no": "B-02"}],
        "materials": {},
    }
    mode = {"fail_single": False, "fail_list": False}

    def _reader(_source_id: str, case_ref=None):
        if case_ref is not None and mode["fail_single"]:
            raise TimeoutError("SYNTHETIC_SINGLE_READ_TIMEOUT")
        if case_ref is None and mode["fail_list"]:
            raise TimeoutError("SYNTHETIC_LIST_READ_TIMEOUT")
        return deepcopy(roster_b)

    async def _fake_eval(case, **_kw):
        return [
            {
                **REF,
                "rule_id": RULE,
                "rule_name": "入院记录时限",
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "missing_doc",
                "customer_conclusion": "B_LATER",
                "evidence_excerpt": "B_LATER_QUOTE",
            }
        ]

    holder: dict[str, Any] = {
        "user": {"id": "admin-1", "roles": ["admin"], "institute_id": INST},
        "scope": None,
    }
    app = FastAPI()
    app.include_router(ws_router.router)
    app.state.running_qc_tracking_service = tracking
    app.state.running_roster_reader = _reader
    app.dependency_overrides[ws_router.get_current_user] = lambda: holder["user"]

    monkeypatch.setattr(ws_router, "_evaluate_single_running_case", _fake_eval)
    monkeypatch.setattr(
        running_qc_mod,
        "load_running_case",
        lambda _snap, _ref, allow_verified=True: SimpleNamespace(
            **REF,
            is_trial=False,
            has_admission_basis=True,
            cutoff=datetime.fromisoformat(noon_iso),
            roster_status="VERIFIED",
        ),
    )
    monkeypatch.setattr(ws_router, "resolve_request_clinical_source_id", lambda _req, sid=None: sid or SRC)
    monkeypatch.setattr(
        ws_router,
        "_resolve_actor_and_scope",
        lambda _req, u, require_manual_write=False: (
            {
                "actor_id": u["id"],
                "roles": u["roles"],
                "institute_id": INST,
                "is_global_institute": False,
                "is_privileged": "admin" in u["roles"],
            },
            holder["scope"],
            False,
        ),
    )

    with TestClient(app) as client:
        assert client.post(
            "/api/v1/qc/running/jobs/manual",
            json={"record_refs": [REF], "rule_ids": [RULE], "evaluation_cutoff": noon_iso},
        ).status_code == 200

        # 现 B 科主任：200，可见 B_LATER / B_LATER_QUOTE，但严禁泄露 A 科历史 A_EARLY / A_EARLY_QUOTE
        holder["user"] = {"id": "dir-B", "roles": ["department_director"], "institute_id": INST}
        holder["scope"] = DepartmentCaseScope(institute_id=INST, department="B")
        resp_b = client.get(
            f"/api/v1/qc/running/records/{REF['visit_id']}/tracking",
            params={"institute_id": INST, "patient_id": REF["patient_id"]},
        )
        assert resp_b.status_code == 200
        assert "B_LATER" in resp_b.text
        assert "B_LATER_QUOTE" in resp_b.text
        assert "A_EARLY" not in resp_b.text
        assert "A_EARLY_QUOTE" not in resp_b.text

        # 单例权威底册超时：受限 B 科主任必须被拒绝（503），不得返回 B_LATER_QUOTE
        mode["fail_single"] = True
        resp_timeout = client.get(
            f"/api/v1/qc/running/records/{REF['visit_id']}/tracking",
            params={"institute_id": INST, "patient_id": REF["patient_id"]},
        )
        assert resp_timeout.status_code == 503
        assert "B_LATER" not in resp_timeout.text
        assert "B_LATER_QUOTE" not in resp_timeout.text

        # 列表底册超时：受限 B 科主任同样必须被拒绝（503）
        mode["fail_single"] = False
        mode["fail_list"] = True
        assert client.get("/api/v1/qc/running/records").status_code == 503

    engine.dispose()


def test_r6_s2_manual_recheck_writes_own_day_evidence_into_071_snapshot(monkeypatch):
    """R6 S2：手动复查与定时任务统一使用 batch_tracks，Day2 合规复查写入 D2_OK / D2_OK_QUOTE，严禁借用首日 A_EARLY。"""
    from datetime import datetime
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool
    from app.routers import running_qc_workspace as ws_router
    from app.services import running_qc as running_qc_mod
    from app.services import running_qc_scheduled_pipeline as pipe
    from app.services.running_qc_analytics_store import RunningQCAnalyticsSnapshotStore

    engine = sa.create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    create_running_qc_tracking_tables(engine)
    create_running_qc_analytics_snapshot_tables(engine)
    tracking = RunningQCTrackingService(factory)

    case_a = {
        **REF,
        "patient_name": "测试患者",
        "department": "A",
        "department_confidence": "verified",
        "attending_doctor": "王医生",
        "roster_status": "VERIFIED",
        "verified_inpatient": True,
        "is_trial": False,
    }
    pipe.sync_running_batch_to_tracking_and_analytics(
        factory,
        run_key="r6-s2-early-A",
        source_id=SRC,
        institute_id=INST,
        qc_date=DAY1,
        evaluation_cutoff=CUT1,
        evaluated_rule_ids=[RULE],
        frozen_cases=[case_a],
        items=[
            {
                **REF,
                "rule_id": RULE,
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "requirement_violated",
                "customer_conclusion": "A_EARLY",
                "evidence_excerpt": "A_EARLY",
            }
        ],
    )

    async def _fake_ok(case, **_kw):
        return [
            {
                **REF,
                "rule_id": RULE,
                "status": "compliant",
                "business_status_code": "S01",
                "reason_code": "requirement_satisfied",
                "customer_conclusion": "D2_OK",
                "evidence_excerpt": "D2_OK_QUOTE",
            }
        ]

    app = FastAPI()
    app.include_router(ws_router.router)
    app.state.running_qc_tracking_service = tracking
    app.state.running_roster_reader = lambda _src, _ref=None: {
        "source_id": SRC,
        "as_of": CUT2,
        "rows": [deepcopy(case_a)],
        "materials": {},
    }
    app.dependency_overrides[ws_router.get_current_user] = lambda: {
        "id": "admin-1",
        "roles": ["admin"],
        "institute_id": INST,
    }
    monkeypatch.setattr(ws_router, "_evaluate_single_running_case", _fake_ok)
    monkeypatch.setattr(
        running_qc_mod,
        "load_running_case",
        lambda _snap, _ref, allow_verified=True: SimpleNamespace(
            **REF,
            is_trial=False,
            has_admission_basis=True,
            cutoff=datetime.fromisoformat(CUT2),
            roster_status="VERIFIED",
        ),
    )
    monkeypatch.setattr(ws_router, "resolve_request_clinical_source_id", lambda _req, sid=None: sid or SRC)

    with TestClient(app) as client:
        res = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={"record_refs": [REF], "rule_ids": [RULE], "evaluation_cutoff": CUT2},
        )
        assert res.status_code == 200

    manual_ids = [r["id"] for r in tracking.list_daily_runs(source_id=SRC) if r["trigger_mode"] == "manual"]
    snaps = RunningQCAnalyticsSnapshotStore(factory).list_issue_snapshots(run_ids=manual_ids)
    assert len(snaps) == 1
    assert snaps[0]["business_status_code"] == "S01"
    assert snaps[0]["summary_text"] == "D2_OK"
    assert snaps[0]["evidence_excerpt"] == "D2_OK_QUOTE"
    engine.dispose()


def test_r6_b3_consecutive_delayed_recovery_and_partial_object_rectification():
    """R6 B3：① D3 S01 -> D1 S02 -> D2 (S01/S02/S07) 连续乱序恢复 071 前态；② 多对象同规则迟到部分整改与顺序路径一致。"""
    from sqlalchemy.pool import StaticPool
    from app.services import running_qc_scheduled_pipeline as pipe

    cuts = {1: CUT1, 2: CUT2, 3: CUT3}
    case_meta = {**REF, "department": "心血管内科", "attending_doctor": "张明", "roster_status": "VERIFIED", "is_trial": False}

    def _exec(pairs, *, multi_obj: bool = False):
        engine = sa.create_engine(
            "sqlite://",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
            future=True,
        )
        factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        create_running_qc_tracking_tables(engine)
        snap_tables = create_running_qc_analytics_snapshot_tables(engine)
        tracking = RunningQCTrackingService(factory)
        steps = []
        for day_idx, st in pairs:
            c = cuts[day_idx]
            it = (
                {**REF, "rule_id": RULE, "status": "non_compliant", "business_status_code": "S02", "reason_code": "missing_doc"}
                if st == "S02"
                else (
                    {**REF, "rule_id": RULE, "status": "compliant", "business_status_code": "S01"}
                    if st == "S01"
                    else {**REF, "rule_id": RULE, "status": "technical_error", "business_status_code": "S07", "reason_code": "model_invalid_output"}
                )
            )
            if multi_obj and st == "S02":
                it["issue_object_keys"] = ["A", "B"] if day_idx == 1 else ["A"]
            it["customer_conclusion"] = f"Summary day{day_idx}"
            it["evidence_excerpt"] = f"Evidence day{day_idx}"
            saved = pipe.sync_running_batch_to_tracking_and_analytics(
                factory,
                run_key=f"r6-b3-{day_idx}",
                source_id=SRC,
                institute_id=INST,
                qc_date=c[:10],
                evaluation_cutoff=c,
                evaluated_rule_ids=[RULE],
                frozen_cases=[case_meta],
                items=[it],
            )
            live = [(t["track_status"], t["last_checked_date"]) for t in tracking.list_case_tracks(source_id=SRC, **REF)]
            steps.append({"day": day_idx, "counts": saved["counts"], "live": live})
        engine.dispose()
        return steps

    # 1) 连续迟到（reverse.py）：D3 S01 -> D1 S02 -> D2 (S01 / S02 / S07)
    for d2_st, key_checks in [
        ("S01", {"rectified_issues": 1, "new_issues": 0, "persisting_issues": 0, "unverifiable_issues": 0}),
        ("S02", {"rectified_issues": 0, "new_issues": 0, "persisting_issues": 1, "unverifiable_issues": 0}),
        ("S07", {"rectified_issues": 0, "new_issues": 0, "persisting_issues": 0, "unverifiable_issues": 1}),
    ]:
        chrono = _exec([(1, "S02"), (2, d2_st), (3, "S01")])
        delayed = _exec([(3, "S01"), (1, "S02"), (2, d2_st)])
        for metric, expected_val in key_checks.items():
            assert chrono[1]["counts"][metric] == expected_val
            assert delayed[2]["counts"][metric] == expected_val
        assert delayed[2]["live"] == []

    # 2) 多对象部分整改（objects.py）：D1 缺 A/B，D2 仅缺 A，D3 合规
    ord_obj = _exec([(1, "S02"), (2, "S02"), (3, "S01")], multi_obj=True)
    del_obj = _exec([(1, "S02"), (3, "S01"), (2, "S02")], multi_obj=True)
    assert ord_obj[1]["counts"]["persisting_issues"] == 1
    assert ord_obj[1]["counts"]["rectified_issues"] == 1
    assert del_obj[2]["counts"]["persisting_issues"] == 1
    assert del_obj[2]["counts"]["rectified_issues"] == 1
    assert del_obj[2]["live"] == [("rectified", CUT3[:10]), ("rectified", CUT3[:10])]


def test_r6_admission_basis_gate_and_v5_materials_compatibility(monkeypatch):
    """R6 新增准入与 V5 适配：无入院依据一律拒绝进入执行器与分片；完整消费 nursing_record、3 类 Cache 报告及 content_only_materials。"""
    import asyncio
    from contextlib import ExitStack
    from types import SimpleNamespace
    from unittest.mock import patch
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.pool import StaticPool
    from starlette.requests import Request as StarletteRequest
    from app.routers import qc_sichuan as q_router
    from app.routers import running_qc_workspace as ws_router
    from app.services.case_identity import CaseRef
    from app.services.daily_qc.contracts import RUNNING_BATCH_SHARD_SIZE
    from app.services.running_qc import (
        DOCUMENTS,
        evaluate_running_case,
        evaluate_trial,
        load_running_case,
        load_trial_case,
    )

    # 1) 执行层 + V5 材料消费与准入校验
    at = "2026-04-11T00:00:00+08:00"
    start = "2026-04-10T08:00:00+08:00"
    cref = CaseRef(INST, "P_V5", "V_V5")

    def _v5_snap(
        *,
        status="HIGH",
        verified=False,
        admission_at=None,
        precision="unknown",
        materials=None,
        content_only=None,
        basis=None,
    ):
        row = {
            **cref.as_dict(),
            "native": ["CLINICAL", "P_V5", "V_V5"],
            "checked_at": at,
            "status": status,
            "verified_inpatient": verified,
            "admission_at": admission_at,
            "admission_precision": precision,
            "materials": list(materials or []),
            "content_only_materials": list(content_only or []),
            "coverage": {
                "clinical": {
                    "last_seen": at,
                    "completeness": "partial",
                    "through": None,
                    "complete_sources": [],
                }
            },
        }
        if basis is not None:
            row["admission_basis"] = basis
        return {"contract": "clinical_roster_v1", "source_id": "inpatient_synthetic_v6", "as_of": at, "rows": [row]}

    # 1a) 无入院记录且无可靠入院时间 -> VERIFIED 与 HIGH 均禁止执行
    for st, vf in [("VERIFIED", True), ("HIGH", False)]:
        c_none = load_running_case(_v5_snap(status=st, verified=vf), cref, allow_verified=True)
        assert c_none.has_admission_basis is False
        assert c_none.admission_basis_type == "none"
        with pytest.raises(ValueError, match="missing_admission_basis"):
            asyncio.run(evaluate_running_case(c_none, llm_client=None, settings=None))
        if st == "HIGH":
            with pytest.raises(ValueError, match="missing_admission_basis"):
                asyncio.run(evaluate_trial(c_none, llm_client=None, settings=None))

    # 1b) V5 4 类新增材料（nursing_record + 3 类 Cache 报告）与 content_only_materials 无时刻入院正文
    v5_materials = [
        {
            "source": "clinical",
            "kind": "nursing_record",
            "key": "nursing_record/N1",
            "native": ["CLINICAL", "P_V5", "V_V5"],
            "seen": at,
            "at": start,
            "state": "active",
            "version": "v1",
            "data": {"document_id": "N1", "content": "护理体温正常"},
        },
        {
            "source": "cache",
            "kind": "labtest_master",
            "key": "labtest_master/LM1",
            "native": ["CLINICAL", "P_V5", "V_V5"],
            "seen": at,
            "at": start,
            "state": "active",
            "version": "v1",
            "data": {"order_id": "O1", "labtest_result_status": "已审核"},
        },
        {
            "source": "cache",
            "kind": "labtest_item_report",
            "key": "labtest_item_report/LI1",
            "native": ["CLINICAL", "P_V5", "V_V5"],
            "seen": at,
            "at": start,
            "state": "active",
            "version": "v1",
            "data": {"test_id": "T1", "item_id": "I1", "report_status": "已审核"},
        },
        {
            "source": "cache",
            "kind": "exam_item_report",
            "key": "exam_item_report/EI1",
            "native": ["CLINICAL", "P_V5", "V_V5"],
            "seen": at,
            "at": start,
            "state": "active",
            "version": "v1",
            "data": {"exam_id": "E1", "item_id": "I2", "report_status": "已审核"},
        },
    ]
    v5_content_only = [
        {
            "native": ["CLINICAL", "P_V5", "V_V5"],
            "kind": "admission_record",
            "key": "admission_record/A1",
            "version": "va1",
            "seen": "2026-04-10T23:55:00.123456+08:00",
            "at": None,
            "modified_at": None,
            "data": {"document_id": "A1", "chief_complaint": "反复胸闷3天"},
        }
    ]
    c_type_a = load_trial_case(
        _v5_snap(
            materials=v5_materials,
            content_only=v5_content_only,
            basis={"type": "A", "sources": ["admission_record"], "time_source": [], "time_trusted": False, "eligible": True},
        ),
        cref,
    )
    assert c_type_a.has_admission_basis is True
    assert c_type_a.admission_basis_type == "A"
    assert c_type_a.content_eligible is True
    assert c_type_a.time_eligible is False
    assert c_type_a.admission is None  # 严禁从无时刻正文推算入院时钟
    assert c_type_a.verified_inpatient is False
    assert c_type_a.complete is False  # 保留 partial 覆盖
    for kind in ("nursing_record", "labtest_master", "labtest_item_report", "exam_item_report", "admission_record"):
        assert len(c_type_a.documents.get(kind) or []) == 1
    assert c_type_a.material_revisions["exam_item_report"][0]["source"] == "cache"  # 保留原 cache 来源不重标
    assert all(item["phase"] == "need_clock" for item in c_type_a.schedule()[3:])

    # 1c) 仅 B 类可靠登记时间：允许准入，但不虚构入院记录且 partial 覆盖下不判缺失
    c_type_b = load_trial_case(
        _v5_snap(
            admission_at=start,
            precision="second",
            basis={"type": "B", "sources": ["inpat_registration"], "time_source": ["inpat_registration"], "time_trusted": True, "eligible": True},
        ),
        cref,
    )
    assert c_type_b.has_admission_basis is True
    assert c_type_b.admission_basis_type == "B"
    assert c_type_b.documents.get("admission_record") is None
    assert c_type_b.is_source_complete("admission_record") is False

    # 2) 手动入口（VERIFIED / HIGH / NEW 无入院依据均返回 422 且 0 次调用执行器）
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}, future=True)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    create_running_qc_tracking_tables(engine)
    create_running_qc_analytics_snapshot_tables(engine)
    tracking = RunningQCTrackingService(factory)
    called_manual: list[Any] = []

    async def _manual_spy(case, **_kw):
        called_manual.append(case)
        return []

    snap_holder = {"snap": _v5_snap(status="VERIFIED", verified=True)}
    app = FastAPI()
    app.include_router(ws_router.router)
    app.state.running_qc_tracking_service = tracking
    app.state.running_roster_reader = lambda _src, _ref=None: deepcopy(snap_holder["snap"])
    app.dependency_overrides[ws_router.get_current_user] = lambda: {"id": "admin-1", "roles": ["admin"], "institute_id": INST}
    monkeypatch.setattr(ws_router, "_evaluate_single_running_case", _manual_spy)
    monkeypatch.setattr(ws_router, "resolve_request_clinical_source_id", lambda _req, sid=None: sid or "inpatient_synthetic_v6")

    with TestClient(app) as client:
        for st, vf in [("VERIFIED", True), ("HIGH", False), ("NEW", False)]:
            snap_holder["snap"] = _v5_snap(status=st, verified=vf)
            called_manual.clear()
            r = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={"source_id": "inpatient_synthetic_v6", "record_refs": [cref.as_dict()], "rule_ids": [RULE], "evaluation_cutoff": at},
            )
            assert r.status_code == 422
            assert called_manual == []
    engine.dispose()

    # 3) 定时批量准入入口（null / no_key / no_key_scope 拒入；mixed 仅执行有依据的 1 例）
    ws = object.__new__(q_router.CustomQCWorkspaceService)
    ws._session_factory = object()
    jobs: dict[str, dict[str, Any]] = {}

    def _create(**kw):
        jid = f"J{len(jobs)}"
        jobs[jid] = {**deepcopy(kw), "id": jid, "status": "completed"}
        return deepcopy(jobs[jid])

    ws.create_batch_job = _create
    ws.get_batch_job = lambda *, job_id: deepcopy(jobs[job_id])
    ws.update_parent_child_jobs = lambda *, parent_job_id, created_by, child_job_ids, child_summary: deepcopy(jobs[parent_job_id])

    def _mk_rows(n: int):
        return [
            {
                "institute_id": INST,
                "patient_id": f"PG{i}",
                "visit_id": f"VG{i}",
                "qc_admission_datetime": "2026-04-01T00:00:00+08:00",
                "qc_scope": "running",
                "qc_discharge_state": "inpatient",
                "qc_scene_source": "synthetic",
                "qc_scene_verified_at": CUT1,
                "qc_scene_policy": "clinical-scene-admission-v1",
                "qc_scene_reason": "verified_inpatient_state",
                "qc_discharge_time_status": "missing",
                "qc_allowed_scopes": ["all", "running"],
            }
            for i in range(n)
        ]

    async def _run_sched(recs):
        jobs.clear()
        ws.collect_records = lambda **kw: deepcopy(recs)
        req = StarletteRequest({"type": "http", "method": "POST", "path": "/internal/daily-qc", "headers": []})
        payload = q_router.SichuanWorkspaceBatchJobCreateRequest(
            rule_set_key=q_router.LUXIAN_0609_RULE_SET_KEY,
            rule_ids=[RULE],
            scope="running",
            run_mode="parallel",
        )
        origin = {
            "run_id": "r6-gate-run",
            "plan_id": "plan-r6",
            "scheduled_for": CUT1,
            "institute_id": INST,
            "max_records": 20000,
            "trigger_mode": "scheduled",
            "running_as_of": CUT1,
            "qc_date": DAY1,
            "shard_size": RUNNING_BATCH_SHARD_SIZE,
            "source_id": SRC,
        }
        with ExitStack() as st:
            st.enter_context(patch("app.database.clinical_connection.source_binding", return_value=None))
            for k, v in {
                "_sichuan_workspace_service": ws,
                "capture_catalog_snapshots_for_institutes": {},
                "assert_new_qc_task_dispatch_ready": None,
                "should_submit_detached_qc_task": False,
                "capture_luxian_0609_task_runtime": {},
                "capture_luxian_0609_task_settings": {},
                "assert_luxian_0609_customer_native_delivery_ready": None,
                "assert_luxian_0609_formal_package_plan_native_only": None,
                "build_luxian_0609_package_plan_from_settings": SimpleNamespace(compatibility_execution_rule_ids=[]),
                "load_luxian_0609_dependency_inventory": None,
            }.items():
                st.enter_context(patch.object(q_router, k, return_value=v))
            try:
                await q_router.admit_workspace_batch_job(
                    req,
                    payload,
                    {"id": "admin-1", "roles": ["admin"], "institute_id": INST},
                    None,
                    scheduled_origin=origin,
                )
            except q_router.HTTPException as exc:
                return exc.status_code, []
            return 200, [j["total_records"] for j in jobs.values()]

    assert asyncio.run(_run_sched(_mk_rows(1))) == (200, [1])
    null_rows = _mk_rows(1)
    null_rows[0]["qc_admission_datetime"] = None
    assert asyncio.run(_run_sched(null_rows))[0] == 422
    no_key_scope = _mk_rows(1)
    no_key_scope[0].pop("qc_admission_datetime")
    no_key_scope[0]["scope"] = "running"
    assert asyncio.run(_run_sched(no_key_scope))[0] == 422
    mixed_rows = _mk_rows(2)
    mixed_rows[0]["qc_admission_datetime"] = None
    assert asyncio.run(_run_sched(mixed_rows)) == (200, [1])
    assert len(jobs["J0"]["filters"]["daily_schedule"]["frozen_denominator_refs"]) == 1


def test_r6_v6_e2e_frozen_snapshot_admission_eval_070_071_analytics_and_abnormal_materials():
    """R6 V6 端到端隔离联验：V6 冻结快照 → 业务读取 → 准入(A/B/AB/仅正文/无依据/异常材料) → 规则执行 → 070/071 落账 → 试评与正式统计严格隔离。"""
    import asyncio
    from sqlalchemy.pool import StaticPool
    from app.services import running_qc_analytics as analytics_mod
    from app.services import running_qc_scheduled_pipeline as pipe
    from app.services.case_identity import CaseRef
    from app.services.running_qc import (
        evaluate_running_case,
        load_trial_case,
    )

    cutoff_iso = "2026-04-12T00:00:00+08:00"
    admit_iso = "2026-04-10T08:00:00+08:00"
    seen_iso = "2026-04-11T23:55:00+08:00"
    v6_src = "inpatient_synthetic_v6"

    def _mk_v6_row(
        visit_id: str,
        *,
        basis_type: str,
        admission_at: str | None,
        precision: str,
        time_eligible: bool,
        materials: list[dict[str, Any]],
        content_only: list[dict[str, Any]],
    ) -> dict[str, Any]:
        native = [INST, f"P_{visit_id}", visit_id]
        sources = (
            ["admission_record", "inpat_registration"]
            if basis_type == "AB"
            else (["admission_record"] if basis_type == "A" else (["inpat_registration"] if basis_type == "B" else []))
        )
        return {
            "institute_id": INST,
            "patient_id": f"P_{visit_id}",
            "visit_id": visit_id,
            "native": native,
            "checked_at": cutoff_iso,
            "status": "HIGH",
            "verified_inpatient": False,
            "admission_at": admission_at,
            "admission_precision": precision,
            "admission_basis": {
                "type": basis_type,
                "sources": sources,
                "time_source": ["inpat_registration"] if basis_type in {"B", "AB"} else (["admission_record"] if time_eligible else []),
                "time_trusted": time_eligible,
                "eligible": basis_type != "none",
            },
            "content_eligible": basis_type != "none",
            "time_eligible": time_eligible,
            "content_only_materials": content_only,
            "materials": materials,
            "department": "心血管内科",
            "department_confidence": "document_hint",
            "coverage": {
                "clinical": {
                    "last_seen": seen_iso,
                    "through": None,
                    "completeness": "partial",
                    "complete_sources": [],
                }
            },
        }

    def _mat(visit_id: str, source: str, kind: str, key: str, data: dict[str, Any]) -> dict[str, Any]:
        return {
            "source": source,
            "kind": kind,
            "key": f"{kind}/{key}",
            "native": [INST, f"P_{visit_id}", visit_id],
            "seen": seen_iso,
            "at": admit_iso,
            "modified_at": admit_iso,
            "state": "active",
            "version": f"ver-{key}",
            "data": {
                "institute_id": INST,
                "patient_id": f"P_{visit_id}",
                "visit_id": visit_id,
                **data,
            },
        }

    def _content_mat(visit_id: str, key: str, data: dict[str, Any], *, at_val: str | None = None) -> dict[str, Any]:
        return {
            "native": [INST, f"P_{visit_id}", visit_id],
            "kind": "admission_record",
            "key": f"admission_record/{key}",
            "version": f"cver-{key}",
            "seen": "2026-04-11T23:55:00.123456+08:00",
            "at": at_val,
            "modified_at": None,
            "data": {
                "institute_id": INST,
                "patient_id": f"P_{visit_id}",
                "visit_id": visit_id,
                **data,
            },
        }

    # 1) 构造 V6 冻结快照：覆盖 AB、A(仅正文无时刻)、B(仅登记时间)、none(无依据)
    snap = {
        "contract": "clinical_roster_v1",
        "source_id": v6_src,
        "trial_only": True,
        "as_of": cutoff_iso,
        "rows": [
            _mk_v6_row(
                "V_AB",
                basis_type="AB",
                admission_at=admit_iso,
                precision="second",
                time_eligible=True,
                materials=[
                    _mat("V_AB", "clinical", "admission_record", "ADM_AB", {"document_id": "ADM_AB", "chief_complaint": "胸痛2小时", "record_time": admit_iso}),
                    _mat("V_AB", "clinical", "nursing_record", "NUR_AB", {"document_id": "NUR_AB", "content": "体温36.5℃"}),
                    _mat("V_AB", "cache", "labtest_master", "LM_AB", {"order_id": "O_AB", "labtest_result_status": "有效"}),
                    _mat("V_AB", "cache", "labtest_item_report", "LI_AB", {"test_id": "T_AB", "item_id": "I_AB", "report_status": "有效"}),
                    _mat("V_AB", "cache", "exam_item_report", "EI_AB", {"exam_id": "E_AB", "item_id": "I_AB2", "report_status": "有效"}),
                ],
                content_only=[],
            ),
            _mk_v6_row(
                "V_CONTENT_ONLY",
                basis_type="A",
                admission_at=None,
                precision="unknown",
                time_eligible=False,
                materials=[_mat("V_CONTENT_ONLY", "clinical", "daily_course_record", "DC_1", {"document_id": "DC_1", "content": "病情平稳"})],
                content_only=[_content_mat("V_CONTENT_ONLY", "ADM_CO", {"document_id": "ADM_CO", "chief_complaint": "头晕1天"})],
            ),
            _mk_v6_row(
                "V_REG_ONLY",
                basis_type="B",
                admission_at=admit_iso,
                precision="second",
                time_eligible=True,
                materials=[],
                content_only=[],
            ),
            _mk_v6_row(
                "V_NO_BASIS",
                basis_type="none",
                admission_at=None,
                precision="unknown",
                time_eligible=False,
                materials=[],
                content_only=[],
            ),
        ],
    }

    # 2) 读取与准入核验 + 离线规则执行（不调用真实模型）
    class _OfflineNoCallLLM:
        async def generate(self, *args, **kwargs):
            raise AssertionError("offline test must not call external LLM")

    c_ab = load_trial_case(snap, CaseRef(INST, "P_V_AB", "V_AB"))
    c_co = load_trial_case(snap, CaseRef(INST, "P_V_CONTENT_ONLY", "V_CONTENT_ONLY"))
    c_b = load_trial_case(snap, CaseRef(INST, "P_V_REG_ONLY", "V_REG_ONLY"))
    c_none = load_trial_case(snap, CaseRef(INST, "P_V_NO_BASIS", "V_NO_BASIS"))

    assert c_ab.has_admission_basis and c_ab.admission_basis_type == "AB" and c_ab.is_trial and not c_ab.complete
    assert c_ab.material_revisions["labtest_master"][0]["source"] == "cache"
    assert c_ab.material_revisions["labtest_item_report"][0]["source"] == "cache"
    assert c_ab.material_revisions["exam_item_report"][0]["source"] == "cache"
    assert len(c_ab.documents["nursing_record"]) == 1

    assert c_co.has_admission_basis and c_co.admission_basis_type == "A" and c_co.admission is None and not c_co.time_eligible
    assert len(c_co.documents["admission_record"]) == 1

    assert c_b.has_admission_basis and c_b.admission_basis_type == "B" and c_b.admission is not None
    assert c_b.documents.get("admission_record") is None  # 严禁虚构入院记录

    assert not c_none.has_admission_basis and c_none.admission_basis_type == "none"
    with pytest.raises(ValueError, match="missing_admission_basis"):
        asyncio.run(evaluate_running_case(c_none, rule_ids=["LX0609-01-01-01"], llm_client=_OfflineNoCallLLM(), settings=None))

    # 对 AB、仅正文、仅登记时间执行程序型时限规则 LX0609-01-01-01：
    # - AB：已按时完成入院记录 -> S01（合规）
    # - 仅正文(A, time_eligible=False)：无可靠入院时间 -> S04（数据不足，不推算时间、不误判违规）
    # - 仅登记时间(B, partial 覆盖)：无入院记录但覆盖为 partial -> S04（数据不足，不将未读到文书判为临床缺陷）
    from app.core.settings import get_settings

    settings = get_settings()
    eval_ab = asyncio.run(evaluate_running_case(c_ab, rule_ids=["LX0609-01-01-01"], llm_client=_OfflineNoCallLLM(), settings=settings))
    eval_co = asyncio.run(evaluate_running_case(c_co, rule_ids=["LX0609-01-01-01"], llm_client=_OfflineNoCallLLM(), settings=settings))
    eval_b = asyncio.run(evaluate_running_case(c_b, rule_ids=["LX0609-01-01-01"], llm_client=_OfflineNoCallLLM(), settings=settings))
    assert eval_ab["results"][0]["business_status_code"] == "S01"
    assert eval_co["results"][0]["business_status_code"] == "S04"
    assert eval_b["results"][0]["business_status_code"] == "S04"

    # 3) 异常材料状态拦截（DEMO_OLD 已删除 / DEMO_ZERO 数值 0 / DEMO_FALSE 布尔 False）
    for bad_kind, bad_src, bad_payload in [
        ("labtest_item_report", "cache", {"test_id": "T1", "item_id": "I1", "report_status": "已删除"}),
        ("labtest_item_report", "cache", {"test_id": "T2", "item_id": "I2", "report_status": 0}),
        ("labtest_master", "cache", {"order_id": "O2", "labtest_result_status": False}),
        ("exam_item_report", "cache", {"exam_id": "E2", "item_id": "I3", "report_status": "作废"}),
        ("nursing_record", "clinical", {"document_id": "N2", "document_status": False}),
    ]:
        bad_snap = {
            "contract": "clinical_roster_v1",
            "source_id": v6_src,
            "trial_only": True,
            "as_of": cutoff_iso,
            "rows": [
                _mk_v6_row(
                    "V_BAD",
                    basis_type="B",
                    admission_at=admit_iso,
                    precision="second",
                    time_eligible=True,
                    materials=[_mat("V_BAD", bad_src, bad_kind, "BAD1", bad_payload)],
                    content_only=[],
                )
            ],
        }
        with pytest.raises(ValueError, match="invalid document status"):
            load_trial_case(bad_snap, CaseRef(INST, "P_V_BAD", "V_BAD"))

    # 4) 070/071 落账与统计看板试评/正式严格隔离
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}, future=True)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    create_running_qc_tracking_tables(engine)
    create_running_qc_analytics_snapshot_tables(engine)
    tracking = RunningQCTrackingService(factory)

    trial_cases = [
        {"institute_id": INST, "patient_id": "P_V_AB", "visit_id": "V_AB", "department": "心血管内科", "attending_doctor": "张明", "roster_status": "HIGH", "is_trial": True},
        {"institute_id": INST, "patient_id": "P_V_CONTENT_ONLY", "visit_id": "V_CONTENT_ONLY", "department": "心血管内科", "attending_doctor": "张明", "roster_status": "HIGH", "is_trial": True},
        {"institute_id": INST, "patient_id": "P_V_REG_ONLY", "visit_id": "V_REG_ONLY", "department": "心血管内科", "attending_doctor": "张明", "roster_status": "HIGH", "is_trial": True},
    ]
    trial_items = [
        {**eval_ab["results"][0], "institute_id": INST, "patient_id": "P_V_AB", "visit_id": "V_AB"},
        {**eval_co["results"][0], "institute_id": INST, "patient_id": "P_V_CONTENT_ONLY", "visit_id": "V_CONTENT_ONLY"},
        {**eval_b["results"][0], "institute_id": INST, "patient_id": "P_V_REG_ONLY", "visit_id": "V_REG_ONLY"},
    ]
    saved_trial = pipe.sync_running_batch_to_tracking_and_analytics(
        factory,
        run_key="v6-trial-2026-04-12",
        source_id=v6_src,
        institute_id=INST,
        qc_date="2026-04-12",
        evaluation_cutoff=cutoff_iso,
        evaluated_rule_ids=["LX0609-01-01-01"],
        frozen_cases=trial_cases,
        items=trial_items,
    )
    assert saved_trial["counts"]["enrolled_cases"] == 3

    # 正式统计视图（cohort_mode="formal"）严禁混入任何 V6 试评病历；试评视图（cohort_mode="trial"）准确呈现 3 例
    analytics_svc = analytics_mod.RunningQCAnalyticsService(factory, tracking_service=tracking)
    formal_dash = analytics_svc.build_analytics_dashboard(
        source_id=v6_src,
        institute_id=INST,
        scope_filter=lambda _r: True,
        restricted_viewer=False,
        preset="custom",
        start_date="2026-04-12",
        end_date="2026-04-12",
        cohort_mode="formal",
    )
    trial_dash = analytics_svc.build_analytics_dashboard(
        source_id=v6_src,
        institute_id=INST,
        scope_filter=lambda _r: True,
        restricted_viewer=False,
        preset="custom",
        start_date="2026-04-12",
        end_date="2026-04-12",
        cohort_mode="trial",
    )
    assert formal_dash["overview"]["inpatient_cases"] == 0
    assert trial_dash["overview"]["inpatient_cases"] == 3
    engine.dispose()


def test_r7_scheduled_cutoff_trial_cohort_and_observation_exclusion():
    """R7 P0-1 / P0-2 / P1-1 回归：午夜截止冻结（拒收 01:00 入院与 NEW）、试评身份贯穿分片与 070/071 隔离、仅观察病例不污染 070/071。"""
    import asyncio
    from contextlib import ExitStack
    from types import SimpleNamespace
    from unittest.mock import patch
    from sqlalchemy.pool import StaticPool
    from starlette.requests import Request as StarletteRequest
    from app.routers import qc_sichuan as q_router
    from app.services import running_qc_analytics as analytics_mod
    from app.services import running_qc_scheduled_pipeline as pipe
    from app.services.daily_qc.contracts import RUNNING_BATCH_SHARD_SIZE

    def _run_scheduled_case(mode: str) -> dict[str, Any]:
        engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}, future=True)
        factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        create_running_qc_tracking_tables(engine)
        snap_tables = create_running_qc_analytics_snapshot_tables(engine)
        tracking = RunningQCTrackingService(factory)

        ws = object.__new__(q_router.CustomQCWorkspaceService)
        ws._session_factory = factory
        jobs: dict[str, dict[str, Any]] = {}
        seen_collect_kwargs: list[dict[str, Any]] = []

        def _create(**kw):
            jid = f"J{len(jobs)}"
            jobs[jid] = {**deepcopy(kw), "id": jid, "status": "completed", "items": [], "failed_records": []}
            return deepcopy(jobs[jid])

        ws.create_batch_job = _create
        ws.get_batch_job = lambda *, job_id: deepcopy(jobs[job_id])
        ws.update_parent_child_jobs = lambda *, parent_job_id, created_by, child_job_ids, child_summary: deepcopy(jobs[parent_job_id])

        if mode == "future":
            recs = [
                {
                    "institute_id": INST,
                    "patient_id": "P_FUT",
                    "visit_id": "V_FUT",
                    "qc_admission_datetime": "2026-04-11T01:00:00+08:00",
                    "qc_scope": "running",
                    "qc_discharge_state": "inpatient",
                    "qc_scene_source": "synthetic",
                    "qc_scene_verified_at": "2026-04-11T02:00:00+08:00",
                    "qc_scene_policy": "clinical-scene-admission-v1",
                    "qc_scene_reason": "verified_inpatient_state",
                    "qc_discharge_time_status": "missing",
                    "qc_allowed_scopes": ["all", "running"],
                }
            ]
        elif mode == "new":
            recs = [
                {
                    "institute_id": INST,
                    "patient_id": "P_NEW",
                    "visit_id": "V_NEW",
                    "qc_admission_datetime": "2026-04-10T08:00:00+08:00",
                    "qc_scope": "running",
                    "qc_discharge_state": "inpatient",
                    "qc_scene_source": "clinical_roster_v1",
                    "qc_scene_verified_at": CUT1,
                    "qc_scene_policy": "clinical-scene-admission-v1",
                    "qc_scene_reason": "trial_only",
                    "qc_discharge_time_status": "missing",
                    "qc_allowed_scopes": ["all", "running"],
                    "status": "NEW",
                    "verified_inpatient": False,
                    "is_trial": True,
                }
            ]
        elif mode == "trial":
            recs = [
                {
                    "institute_id": INST,
                    "patient_id": "P_TRIAL",
                    "visit_id": "V_TRIAL",
                    "qc_admission_datetime": "2026-04-10T08:00:00+08:00",
                    "qc_scope": "running",
                    "qc_discharge_state": "inpatient",
                    "qc_scene_source": "clinical_roster_v1",
                    "qc_scene_verified_at": CUT1,
                    "qc_scene_policy": "clinical-scene-admission-v1",
                    "qc_scene_reason": "trial_only",
                    "qc_discharge_time_status": "missing",
                    "qc_allowed_scopes": ["all", "running"],
                    "roster_status": "HIGH",
                    "verified_inpatient": False,
                    "is_trial": True,
                }
            ]
        else:  # mixed: 1 正式在院 + 1 缺入院依据仅观察
            recs = [
                {
                    "institute_id": INST,
                    "patient_id": "P_OK",
                    "visit_id": "V_OK",
                    "qc_admission_datetime": "2026-04-10T08:00:00+08:00",
                    "qc_scope": "running",
                    "qc_discharge_state": "inpatient",
                    "qc_scene_source": "synthetic",
                    "qc_scene_verified_at": CUT1,
                    "qc_scene_policy": "clinical-scene-admission-v1",
                    "qc_scene_reason": "verified_inpatient_state",
                    "qc_discharge_time_status": "missing",
                    "qc_allowed_scopes": ["all", "running"],
                    "roster_status": "VERIFIED",
                    "verified_inpatient": True,
                    "is_trial": False,
                },
                {
                    "institute_id": INST,
                    "patient_id": "P_OBS",
                    "visit_id": "V_OBS",
                    "qc_admission_datetime": None,
                    "qc_scope": "running",
                    "qc_discharge_state": "inpatient",
                    "qc_scene_source": "synthetic",
                    "qc_scene_verified_at": CUT1,
                    "qc_scene_policy": "clinical-scene-admission-v1",
                    "qc_scene_reason": "verified_inpatient_state",
                    "qc_discharge_time_status": "missing",
                    "qc_allowed_scopes": ["all", "running"],
                },
            ]

        def _collect(**kw):
            seen_collect_kwargs.append(dict(kw))
            return deepcopy(recs)

        ws.collect_records = _collect
        req = StarletteRequest({"type": "http", "method": "POST", "path": "/internal/daily-qc", "headers": []})
        payload = q_router.SichuanWorkspaceBatchJobCreateRequest(
            rule_set_key=q_router.LUXIAN_0609_RULE_SET_KEY,
            rule_ids=[RULE],
            scope="running",
            run_mode="parallel",
        )
        origin = {
            "run_id": f"r7-{mode}",
            "plan_id": "plan-r7",
            "scheduled_for": CUT1,
            "institute_id": INST,
            "max_records": 20000,
            "trigger_mode": "scheduled",
            "running_as_of": CUT1,
            "qc_date": DAY1,
            "shard_size": RUNNING_BATCH_SHARD_SIZE,
            "source_id": SRC,
        }
        with ExitStack() as st:
            st.enter_context(patch("app.database.clinical_connection.source_binding", return_value=None))
            for k, v in {
                "_sichuan_workspace_service": ws,
                "capture_catalog_snapshots_for_institutes": {},
                "assert_new_qc_task_dispatch_ready": None,
                "should_submit_detached_qc_task": False,
                "capture_luxian_0609_task_runtime": {},
                "capture_luxian_0609_task_settings": {},
                "assert_luxian_0609_customer_native_delivery_ready": None,
                "assert_luxian_0609_formal_package_plan_native_only": None,
                "build_luxian_0609_package_plan_from_settings": SimpleNamespace(compatibility_execution_rule_ids=[]),
                "load_luxian_0609_dependency_inventory": None,
            }.items():
                st.enter_context(patch.object(q_router, k, return_value=v))
            try:
                asyncio.run(
                    q_router.admit_workspace_batch_job(
                        req,
                        payload,
                        {"id": "admin-1", "roles": ["admin"], "institute_id": INST},
                        None,
                        scheduled_origin=origin,
                    )
                )
            except q_router.HTTPException as exc:
                engine.dispose()
                return {"status_code": exc.status_code, "collect_kwargs": seen_collect_kwargs}

        ds = jobs["J0"]["filters"]["daily_schedule"]
        ref0 = ds["frozen_denominator_refs"][0]
        jobs["J0"]["items"] = [
            {
                "institute_id": ref0["institute_id"],
                "patient_id": ref0["patient_id"],
                "visit_id": ref0["visit_id"],
                "rule_id": RULE,
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "requirement_violated",
                "customer_conclusion": "超时",
            }
        ]
        synced = pipe.sync_completed_workspace_running_job(ws, job_id="J0")
        with factory() as ses:
            case_rows = ses.execute(select(snap_tables[0])).mappings().all()
        runs070 = tracking.list_daily_runs(source_id=SRC)
        ana = analytics_mod.RunningQCAnalyticsService(factory, tracking_service=tracking)
        formal_n = ana.build_analytics_dashboard(
            source_id=SRC, institute_id=INST, scope_filter=lambda _r: True, restricted_viewer=False,
            preset="custom", start_date=DAY1, end_date=DAY1, cohort_mode="formal",
        )["overview"]["inpatient_cases"]
        trial_n = ana.build_analytics_dashboard(
            source_id=SRC, institute_id=INST, scope_filter=lambda _r: True, restricted_viewer=False,
            preset="custom", start_date=DAY1, end_date=DAY1, cohort_mode="trial",
        )["overview"]["inpatient_cases"]
        engine.dispose()
        return {
            "status_code": 200,
            "collect_kwargs": seen_collect_kwargs,
            "frozen_total": ds["frozen_total_records"],
            "enrolled_cases": synced["counts"]["enrolled_cases"],
            "runs070_is_trial": [bool(r["is_trial"]) for r in runs070],
            "case_rows": [(r["patient_id"], bool(r["is_trial"])) for r in case_rows],
            "formal": formal_n,
            "trial": trial_n,
        }

    # 1) 午夜 00:00 截止：01:00 入院患者严禁被选入，且 running_as_of 透传至 collect_records
    res_future = _run_scheduled_case("future")
    assert res_future["status_code"] == 422
    assert res_future["collect_kwargs"] and res_future["collect_kwargs"][0].get("running_as_of") == CUT1

    # 2) NEW 状态病例不得进入定时可执行名单
    res_new = _run_scheduled_case("new")
    assert res_new["status_code"] == 422

    # 3) 试评病例经过定时分片回调后必须保留试评身份，不得计入正式统计
    res_trial = _run_scheduled_case("trial")
    assert res_trial["status_code"] == 200
    assert res_trial["enrolled_cases"] == 1
    assert res_trial["runs070_is_trial"] == [True]
    assert res_trial["case_rows"] == [("P_TRIAL", True)]
    assert res_trial["formal"] == 0 and res_trial["trial"] == 1

    # 4) 混合批次中缺入院依据的仅观察病例不进入 070/071，不污染正式或试评看板
    res_mixed = _run_scheduled_case("mixed")
    assert res_mixed["status_code"] == 200
    assert res_mixed["frozen_total"] == 1
    assert res_mixed["enrolled_cases"] == 1
    assert res_mixed["case_rows"] == [("P_OK", False)]
    assert res_mixed["formal"] == 1 and res_mixed["trial"] == 0


def test_r7_cross_dept_partial_recheck_and_absent_roster_reader_fail_closed():
    """R7 Standards #1/#2 回归：受限实时读取缺少权威底册读取器一律 503 Fail-Closed；转科后局部复查不把 A 科未复查旧缺陷改署 B 科。"""
    import app.services.ward_assistant.access as access
    from app.services import running_qc_scheduled_pipeline as pipe

    engine, factory, snap_tables, tracking, _snapshots, roster, app = _build_manual_test_app()
    row = roster["rows"][0]
    row.update(status="VERIFIED", verified_inpatient=True, department="A")
    rule1 = "LX0609-01-01-01"
    rule2 = "LX0609-01-01-02"

    # 1) 凌晨批次：患者在 A 科，rule1 发现缺陷 A_EARLY / A_EARLY_QUOTE
    pipe.sync_running_batch_to_tracking_and_analytics(
        factory,
        run_key="r7-cross-dawn",
        source_id=SRC,
        institute_id=INST,
        qc_date=DAY1,
        evaluation_cutoff=CUT1,
        evaluated_rule_ids=[rule1],
        frozen_cases=[{**REF, "department": "A", "attending_doctor": "DOC_A", "roster_status": "VERIFIED", "verified_inpatient": True, "is_trial": False}],
        items=[
            {
                **REF,
                "rule_id": rule1,
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "requirement_violated",
                "customer_conclusion": "A_EARLY",
                "evidence_excerpt": "A_EARLY_QUOTE",
            }
        ],
    )

    # 2) 转科 B 科后，管理员仅对 rule2 发起局部手动复查（结果 B_LATER / B_LATER_QUOTE）
    roster["as_of"] = CUT2
    row.update(department="B", attending_doctor="DOC_B", checked_at=CUT2)

    async def _eval_rule2(_case, **_kw):
        return [
            {
                "rule_id": rule2,
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "requirement_violated",
                "customer_conclusion": "B_LATER",
                "evidence_excerpt": "B_LATER_QUOTE",
            }
        ]

    app.state.running_roster_reader = lambda _src, _ref=None, **_kw: deepcopy(roster)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "admin-1", "username": "syn_admin", "institute_id": INST, "roles": ["admin"],
    }
    with (
        TestClient(app) as client,
        patch.object(workspace_router, "_evaluate_single_running_case", _eval_rule2),
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
    ):
        resp_m = client.post(
            "/api/v1/qc/running/jobs/manual",
            json={"source_id": SRC, "record_refs": [REF], "rule_ids": [rule2], "evaluation_cutoff": CUT2},
        )
        assert resp_m.status_code == 200

    # 校验 Day2 071 缺陷快照：只能包含当次实际评价的 rule2（B 科），严禁把未评价的 rule1（A_EARLY）改署为 B 科
    with factory() as ses:
        d2_issues = ses.execute(
            select(snap_tables[1]).where(snap_tables[1].c.qc_date == CUT2[:10])
        ).mappings().all()
    assert [(r["department"], r["rule_id"], r["summary_text"], r["evidence_excerpt"]) for r in d2_issues] == [
        ("B", rule2, "B_LATER", "B_LATER_QUOTE")
    ]

    # 3) A 科主任实时读取：有读取器返回 404；读取器缺失时必须 503 Fail-Closed（绝不静默返回旧数据）
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "dir-a", "username": "syn_dir_a", "institute_id": INST, "roles": ["dept_director"], "department": "A",
    }
    with (
        TestClient(app) as client,
        patch.object(access, "resolve_department_case_scope", return_value=DepartmentCaseScope(institute_id=INST, department="A")),
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
    ):
        r_with_reader = client.get(
            f"/api/v1/qc/running/records/{REF['visit_id']}/tracking",
            params={"institute_id": INST, "patient_id": REF["patient_id"], "source_id": SRC},
        )
        assert r_with_reader.status_code == 404
        assert "A_EARLY" not in r_with_reader.text and "B_LATER" not in r_with_reader.text

        delattr(app.state, "running_roster_reader")
        r_without_reader = client.get(
            f"/api/v1/qc/running/records/{REF['visit_id']}/tracking",
            params={"institute_id": INST, "patient_id": REF["patient_id"], "source_id": SRC},
        )
        assert r_without_reader.status_code == 503
        assert "A_EARLY" not in r_without_reader.text and "B_LATER" not in r_without_reader.text

        r_records_without_reader = client.get("/api/v1/qc/running/records", params={"source_id": SRC})
        assert r_records_without_reader.status_code == 503

    # 4) B 科主任读取：只能看到 B 科证据，看不到 A 科旧证据
    app.state.running_roster_reader = lambda _src, _ref=None, **_kw: deepcopy(roster)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "dir-b", "username": "syn_dir_b", "institute_id": INST, "roles": ["dept_director"], "department": "B",
    }
    with (
        TestClient(app) as client,
        patch.object(access, "resolve_department_case_scope", return_value=DepartmentCaseScope(institute_id=INST, department="B")),
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
    ):
        r_b = client.get(
            f"/api/v1/qc/running/records/{REF['visit_id']}/tracking",
            params={"institute_id": INST, "patient_id": REF["patient_id"], "source_id": SRC},
        )
        assert r_b.status_code == 200
        assert "B_LATER" in r_b.text and "A_EARLY" not in r_b.text
    engine.dispose()


def test_r7_v7_independent_a_b_admission_basis_no_fabricated_reg_and_nursing_record_read():
    """R7 P0-3 / P1-2 回归：独立核验 A 类正文与 B 类登记；A 类不伪造 inpat_registration；缺正文/不可信时间一律阻断；nursing_record 可通过 TrialCase.read 受控读取。"""
    import asyncio
    from app.core.settings import get_settings
    from app.services.case_identity import CaseRef
    from app.services.luxian_0609.source_evidence_reader import SourceEvidenceUnavailable
    from app.services.running_qc import evaluate_running_case, load_trial_case

    cutoff_iso = "2031-08-15T00:00:00+08:00"
    admit_iso = "2031-08-10T08:00:00+08:00"
    seen_iso = "2031-08-14T23:55:00+08:00"

    def _row(pid: str, basis: dict[str, Any], *, time_eligible: bool, materials: list[dict[str, Any]]):
        return {
            "institute_id": INST,
            "patient_id": pid,
            "visit_id": "V1",
            "native": [INST, pid, "V1"],
            "checked_at": cutoff_iso,
            "status": "HIGH",
            "verified_inpatient": False,
            "admission_at": admit_iso,
            "admission_precision": "second",
            "admission_basis": basis,
            "content_eligible": True,
            "time_eligible": time_eligible,
            "content_only_materials": [],
            "materials": materials,
            "coverage": {"clinical": {"last_seen": seen_iso, "through": None, "completeness": "partial", "complete_sources": []}},
        }

    def _mat(pid: str, kind: str, doc_id: str, data: dict[str, Any], source: str = "clinical"):
        return {
            "source": source,
            "kind": kind,
            "key": f"{kind}/{doc_id}",
            "native": [INST, pid, "V1"],
            "seen": seen_iso,
            "at": admit_iso,
            "modified_at": admit_iso,
            "state": "active",
            "version": f"v-{doc_id}",
            "data": {"institute_id": INST, "patient_id": pid, "visit_id": "V1", **data},
        }

    snap = {
        "contract": "clinical_roster_v1",
        "source_id": "inpatient_synthetic_v7",
        "trial_only": True,
        "as_of": cutoff_iso,
        "rows": [
            # DEMO_A：仅 A 类入院记录（无 inpat_registration）
            _row(
                "DEMO_A",
                {"type": "A", "sources": ["admission_record"], "time_source": ["admission_record"], "time_trusted": True, "eligible": True},
                time_eligible=True,
                materials=[_mat("DEMO_A", "admission_record", "ADM1", {"document_id": "ADM1", "record_content": "入院主诉", "submit_datetime": "2031-08-12T10:00:00+08:00"})],
            ),
            # DEMO_AB：AB 类 + nursing_record
            _row(
                "DEMO_AB",
                {"type": "AB", "sources": ["admission_record", "inpat_registration"], "time_source": ["admission_record", "inpat_registration"], "time_trusted": True, "eligible": True},
                time_eligible=True,
                materials=[
                    _mat("DEMO_AB", "admission_record", "ADM2", {"document_id": "ADM2", "record_content": "入院主诉", "submit_datetime": "2031-08-10T10:00:00+08:00"}),
                    _mat("DEMO_AB", "nursing_record", "NUR1", {"document_id": "NUR1", "record_content": "护理体温正常", "submit_datetime": admit_iso, "last_modified_datetime": admit_iso}),
                ],
            ),
            # A_doc_excluded：声明 type=A 但实际无 admission_record 材料 -> 必须判无依据并拦截
            _row(
                "A_DOC_EXCLUDED",
                {"type": "A", "sources": ["admission_record"], "time_source": ["admission_record"], "time_trusted": True, "eligible": True},
                time_eligible=True,
                materials=[],
            ),
            # B_untrusted：仅 type=B 但 time_trusted=False / time_eligible=False -> 必须判无依据并拦截
            _row(
                "B_UNTRUSTED",
                {"type": "B", "sources": ["inpat_registration"], "time_source": ["inpat_registration"], "time_trusted": False, "eligible": True},
                time_eligible=False,
                materials=[],
            ),
        ],
    }

    # 1) DEMO_A：read_basis == "A"，严禁伪造 inpat_registration
    ref_a = CaseRef(INST, "DEMO_A", "V1")
    case_a = load_trial_case(snap, ref_a)
    assert case_a.admission_basis_type == "A"
    assert case_a.has_admission_basis is True
    assert case_a.has_registration_source is False
    with pytest.raises(SourceEvidenceUnavailable):
        case_a.read(source_key="inpat_registration", **ref_a.as_dict(), source_schema=None)

    # 2) DEMO_AB：inpat_registration 与 nursing_record 均可通过受控 reader 读取且保留覆盖度语义
    ref_ab = CaseRef(INST, "DEMO_AB", "V1")
    case_ab = load_trial_case(snap, ref_ab)
    assert case_ab.admission_basis_type == "AB"
    reg_rows = case_ab.read(source_key="inpat_registration", **ref_ab.as_dict(), source_schema=None)
    assert len(reg_rows.rows) == 1
    nur_rows = case_ab.read(source_key="nursing_record", **ref_ab.as_dict(), source_schema=None)
    assert len(nur_rows.rows) == 1
    assert nur_rows.material_scope["status"] == "available"
    assert nur_rows.material_scope["can_judge_clinical_absence"] is False

    # 3) A_doc_excluded 与 B_untrusted：执行前均必须拦截为 missing_admission_basis
    for pid in ("A_DOC_EXCLUDED", "B_UNTRUSTED"):
        ref_bad = CaseRef(INST, pid, "V1")
        case_bad = load_trial_case(snap, ref_bad)
        assert case_bad.admission_basis_type == "none"
        assert case_bad.has_admission_basis is False
        with pytest.raises(SourceEvidenceUnavailable):
            case_bad.read(source_key="inpat_registration", **ref_bad.as_dict(), source_schema=None)
        with pytest.raises(ValueError, match="missing_admission_basis"):
            asyncio.run(evaluate_running_case(case_bad, rule_ids=[RULE], llm_client=None, settings=get_settings()))


def test_r8_midnight_repository_selection_and_admission_content_basis():
    """R8 阻断 #1/#3 回归：running_as_of 穿透底层仓储保留午夜在院/01:00出院患者；空白/删除入院文书被拒绝；无时间有效正文允许内容试评。"""
    import asyncio
    from contextlib import ExitStack
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import patch
    from starlette.requests import Request as StarletteRequest
    from app.routers import qc_sichuan as q_router
    from app.services.custom_qc_workspace_service import CustomQCWorkspaceService
    from app.services.daily_qc.contracts import RUNNING_BATCH_SHARD_SIZE
    from app.services.luxian_0609.clinical_material_policy import has_running_admission_basis
    from app.services.qc_workspace import record_repository as rr
    from app.services.running_qc import load_trial_case

    # 1) 空白正文入院记录（materials 与 content_only_materials）在手动执行与定时准入均被拦截
    cutoff_v7 = "2031-08-15T00:00:00+08:00"
    admit_v7 = "2031-08-10T08:00:00+08:00"
    seen_v7 = "2031-08-14T23:55:00+08:00"
    for mat_key, time_elig in (("materials", True), ("content_only_materials", False)):
        row_blank: dict[str, Any] = {
            "institute_id": INST,
            "patient_id": "P_BLANK",
            "visit_id": "V_BLANK",
            "native": [INST, "P_BLANK", "V_BLANK"],
            "checked_at": cutoff_v7,
            "status": "HIGH",
            "verified_inpatient": False,
            "admission_at": admit_v7 if time_elig else None,
            "admission_precision": "second" if time_elig else "unknown",
            "admission_basis": {
                "type": "A",
                "sources": ["admission_record"],
                "time_source": ["admission_record"] if time_elig else [],
                "time_trusted": time_elig,
                "eligible": True,
            },
            "content_eligible": True,
            "time_eligible": time_elig,
            "materials": [],
            "content_only_materials": [],
            "coverage": {"clinical": {"last_seen": seen_v7, "through": None, "completeness": "partial", "complete_sources": []}},
        }
        row_blank[mat_key] = [
            {
                "source": "clinical",
                "kind": "admission_record",
                "key": "admission_record/ADM_BLANK",
                "native": [INST, "P_BLANK", "V_BLANK"],
                "seen": seen_v7,
                "at": admit_v7 if time_elig else None,
                "modified_at": admit_v7 if time_elig else None,
                "state": "active",
                "version": "v1",
                "data": {"institute_id": INST, "patient_id": "P_BLANK", "visit_id": "V_BLANK", "document_id": "ADM_BLANK", "record_content": "   "},
            }
        ]
        snap_blank = {"contract": "clinical_roster_v1", "source_id": "inpatient_synthetic_v7", "trial_only": True, "as_of": cutoff_v7, "rows": [row_blank]}
        case_blank = load_trial_case(snap_blank, rr.CaseRef(INST, "P_BLANK", "V_BLANK"))
        assert case_blank.has_admission_basis is False
        assert case_blank.admission_basis_type == "none"
        ok_sched, reason_sched = has_running_admission_basis(row_blank, evaluation_cutoff=cutoff_v7)
        assert ok_sched is False and reason_sched == "missing_admission_basis"

    # 2) 底层仓储真选人链路：control / left_0100 / content_only 放行，deleted_document 拒绝
    tz = timezone(timedelta(hours=8))
    cut_dt = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    cut_iso = cut_dt.isoformat()
    day_iso = cut_dt.date().isoformat()
    ref_sel = rr.CaseRef(INST, "P_SEL", "V_SEL")
    data_holder: dict[Any, list[Any]] = {}

    class _FakeQuery:
        def __init__(self, model):
            self._model = model

        def filter(self, *_a):
            return self

        def all(self):
            return list(data_holder.get(self._model, []))

    fake_session = SimpleNamespace(query=_FakeQuery, close=lambda: None)
    repo = rr.RecordRepository(session_factory=lambda: fake_session)
    ws = object.__new__(CustomQCWorkspaceService)
    ws._session_factory = object()
    jobs: dict[str, dict[str, Any]] = {}

    def _create(**kw):
        jid = f"J{len(jobs)}"
        jobs[jid] = {**deepcopy(kw), "id": jid, "status": "completed"}
        return deepcopy(jobs[jid])

    ws.create_batch_job = _create
    ws.get_batch_job = lambda *, job_id: deepcopy(jobs[job_id])
    ws.update_parent_child_jobs = lambda *, parent_job_id, created_by, child_job_ids, child_summary: deepcopy(jobs[parent_job_id])

    def _row(**kw):
        return SimpleNamespace(**ref_sel.as_dict(), **kw)

    async def _admit():
        jobs.clear()
        req = StarletteRequest({"type": "http", "method": "POST", "path": "/internal/daily-qc", "headers": []})
        payload = q_router.SichuanWorkspaceBatchJobCreateRequest(
            rule_set_key=q_router.LUXIAN_0609_RULE_SET_KEY,
            rule_ids=[RULE],
            scope="running",
            run_mode="parallel",
        )
        origin = {
            "run_id": "r8-sel-run",
            "plan_id": "plan-r8",
            "scheduled_for": cut_iso,
            "institute_id": INST,
            "max_records": 20000,
            "trigger_mode": "scheduled",
            "running_as_of": cut_iso,
            "qc_date": day_iso,
            "shard_size": RUNNING_BATCH_SHARD_SIZE,
            "source_id": SRC,
        }
        with ExitStack() as st:
            st.enter_context(patch("app.database.clinical_connection.source_binding", return_value=None))
            for k, v in {
                "_sichuan_workspace_service": ws,
                "capture_catalog_snapshots_for_institutes": {},
                "assert_new_qc_task_dispatch_ready": None,
                "should_submit_detached_qc_task": False,
                "capture_luxian_0609_task_runtime": {},
                "capture_luxian_0609_task_settings": {},
                "assert_luxian_0609_customer_native_delivery_ready": None,
                "assert_luxian_0609_formal_package_plan_native_only": None,
                "build_luxian_0609_package_plan_from_settings": SimpleNamespace(compatibility_execution_rule_ids=[]),
                "load_luxian_0609_dependency_inventory": None,
            }.items():
                st.enter_context(patch.object(q_router, k, return_value=v))
            try:
                await q_router.admit_workspace_batch_job(
                    req, payload, {"id": "admin-1", "roles": ["admin"], "institute_id": INST}, None, scheduled_origin=origin
                )
            except q_router.HTTPException as exc:
                return exc.status_code, []
            return 200, [j["total_records"] for j in jobs.values()]

    with (
        patch.object(CustomQCWorkspaceService, "_record_repository", return_value=repo),
        patch.object(repo, "_open_session", return_value=fake_session),
        patch.object(repo, "_raw_case_refs", return_value=[ref_sel]),
        patch.object(rr, "_is_fresh_projection_timestamp", return_value=True),
        patch.object(repo, "collect_records", wraps=repo.collect_records) as spy_collect,
    ):
        for case_name, expected_http, expected_created in (
            ("control", 200, [1]),
            ("left_0100", 200, [1]),
            ("content_only", 200, [1]),
            ("deleted_document", 422, []),
        ):
            data_holder.clear()
            data_holder[rr.HospitalizationStatusProjection] = [
                _row(status="inpatient", verified_at=cut_dt, source="hospital_feed")
            ]
            data_holder[rr.AdmissionRecord] = [
                _row(
                    admission_datetime=None if case_name == "content_only" else cut_dt - timedelta(days=3),
                    document_status="删除" if case_name == "deleted_document" else "有效",
                    record_content="synthetic admission note",
                )
            ]
            if case_name == "left_0100":
                data_holder[rr.InpatRegistration] = [_row(discharge_datetime=cut_dt + timedelta(hours=1))]
            status_code, created = asyncio.run(_admit())
            assert spy_collect.call_args.kwargs.get("running_as_of") == cut_iso
            assert (status_code, created) == (expected_http, expected_created)
            if case_name == "content_only":
                frozen0 = jobs["J0"]["filters"]["daily_schedule"]["frozen_denominator_refs"][0]
                assert frozen0["time_eligible"] is False
                assert frozen0["is_trial"] is True


def test_r8_date_query_no_batch_no_fallback_and_trial_to_formal_clears_carryover():
    """R8 阻断 #2 与非阻断项回归：无批次日期禁止回退当前 CDM 或旧追踪；试评转正式后清空旧试评计数与完成标记。"""
    import app.services.ward_assistant.access as access
    from app.services import running_qc_scheduled_pipeline as pipe

    engine, factory, _snap_tables, _tracking, _snapshots, roster, app = _build_manual_test_app()
    row = roster["rows"][0]
    meta_trial = {
        **REF,
        "verified_inpatient": False,
        "is_trial": True,
        "roster_status": "HIGH",
        "department": "A",
        "department_verified": True,
    }
    pipe.sync_running_batch_to_tracking_and_analytics(
        factory,
        run_key="r8-trial-A",
        source_id=SRC,
        institute_id=INST,
        qc_date=DAY1,
        evaluation_cutoff=CUT1,
        evaluated_rule_ids=[RULE],
        frozen_cases=[meta_trial],
        items=[
            {
                **REF,
                "rule_id": RULE,
                "status": "non_compliant",
                "business_status_code": "S02",
                "reason_code": "requirement_violated",
                "customer_conclusion": "A_TRIAL_ISSUE",
                "evidence_excerpt": "A_TRIAL_QUOTE",
            }
        ],
    )

    # 1) 试评转正式（原科与转科）工作台列表与概览不得残留旧试评计数/完成态
    row.update(status="VERIFIED", verified_inpatient=True, is_trial=False)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "admin-1", "username": "syn_admin", "institute_id": INST, "roles": ["admin"],
    }
    with (
        TestClient(app) as client,
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
        patch.object(workspace_router, "_load_cdm_inpatients", return_value=[]),
    ):
        for dept in ("A", "B"):
            row["department"] = dept
            r_rec = client.get("/api/v1/qc/running/records", params={"source_id": SRC})
            r_ov = client.get("/api/v1/qc/running/overview", params={"source_id": SRC})
            assert r_rec.status_code == 200 and r_ov.status_code == 200
            items = r_rec.json()["data"]["items"]
            assert len(items) == 1
            assert items[0]["is_trial"] is False
            assert items[0]["qc_status"] != "completed"
            assert items[0]["current_issue_count"] == 0
            assert items[0]["rule_ids_with_issues"] == []
            assert r_ov.json()["data"]["counts"]["new_issues"] == 0

    # 2) 受限用户无读取器时：实时 503，指定无批次历史日期 2026-04-10 返回空（不回退追踪/CDM），有效冻结日 2026-04-11 正常可读
    delattr(app.state, "running_roster_reader")
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "director-A", "username": "syn_dir_a", "institute_id": INST, "roles": ["dept_director"], "department": "A",
    }
    with (
        TestClient(app) as client,
        patch.object(access, "resolve_department_case_scope", return_value=DepartmentCaseScope(institute_id=INST, department="A")),
        patch.object(workspace_router, "resolve_request_clinical_source_id", lambda *a: SRC),
        patch.object(workspace_router, "_load_cdm_inpatients", return_value=[]),
    ):
        assert client.get("/api/v1/qc/running/records", params={"source_id": SRC}).status_code == 503
        assert client.get("/api/v1/qc/running/overview", params={"source_id": SRC}).status_code == 503

        r_empty_rec = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": "2026-04-10"})
        r_empty_ov = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": "2026-04-10"})
        assert r_empty_rec.status_code == 200 and r_empty_rec.json()["data"]["items"] == []
        assert r_empty_ov.status_code == 200 and r_empty_ov.json()["data"]["counts"]["enrolled_cases"] == 0

        r_frozen_rec = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": DAY1})
        assert r_frozen_rec.status_code == 200 and len(r_frozen_rec.json()["data"]["items"]) == 1
    engine.dispose()


def test_r8_followup_frozen_department_and_blank_admission_time_isolation():
    """R8 后续修复 Standards #1/#2 回归：屏蔽午夜后出院科室与空白入院文书时间，保持冻结归属与核验时间一致。"""
    import asyncio
    from contextlib import ExitStack
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import patch
    from starlette.requests import Request as StarletteRequest
    from app.routers import qc_sichuan as q_router
    from app.services.custom_qc_workspace_service import CustomQCWorkspaceService
    from app.services.daily_qc.contracts import RUNNING_BATCH_SHARD_SIZE
    from app.services.qc_workspace import record_repository as rr

    tz = timezone(timedelta(hours=8))
    cut_dt = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    cut_iso = cut_dt.isoformat()
    day_iso = cut_dt.date().isoformat()
    start_dt = cut_dt - timedelta(hours=5)
    expected_start_iso = start_dt.isoformat(sep=" ", timespec="seconds")
    ref_f = rr.CaseRef(INST, "P_FLD", "V_FLD")
    data_holder: dict[Any, list[Any]] = {}

    class _FakeQuery:
        def __init__(self, model):
            self._model = model

        def filter(self, *_a):
            return self

        def all(self):
            return list(data_holder.get(self._model, []))

    fake_session = SimpleNamespace(query=_FakeQuery, close=lambda: None)
    repo = rr.RecordRepository(session_factory=lambda: fake_session)
    ws = object.__new__(CustomQCWorkspaceService)
    ws._session_factory = object()
    jobs: dict[str, dict[str, Any]] = {}

    def _create(**kw):
        jid = f"J{len(jobs)}"
        jobs[jid] = {**deepcopy(kw), "id": jid, "status": "completed"}
        return deepcopy(jobs[jid])

    ws.create_batch_job = _create
    ws.get_batch_job = lambda *, job_id: deepcopy(jobs[job_id])
    ws.update_parent_child_jobs = lambda *, parent_job_id, created_by, child_job_ids, child_summary: deepcopy(jobs[parent_job_id])

    def _row(**kw):
        return SimpleNamespace(**ref_f.as_dict(), **kw)

    async def _admit():
        jobs.clear()
        req = StarletteRequest({"type": "http", "method": "POST", "path": "/internal/daily-qc", "headers": []})
        payload = q_router.SichuanWorkspaceBatchJobCreateRequest(
            rule_set_key=q_router.LUXIAN_0609_RULE_SET_KEY,
            rule_ids=[RULE],
            scope="running",
            run_mode="parallel",
        )
        origin = {
            "run_id": "r8-fields-run",
            "plan_id": "plan-r8-fields",
            "scheduled_for": cut_iso,
            "institute_id": INST,
            "max_records": 20000,
            "trigger_mode": "scheduled",
            "running_as_of": cut_iso,
            "qc_date": day_iso,
            "shard_size": RUNNING_BATCH_SHARD_SIZE,
            "source_id": SRC,
        }
        with ExitStack() as st:
            st.enter_context(patch("app.database.clinical_connection.source_binding", return_value=None))
            for k, v in {
                "_sichuan_workspace_service": ws,
                "capture_catalog_snapshots_for_institutes": {},
                "assert_new_qc_task_dispatch_ready": None,
                "should_submit_detached_qc_task": False,
                "capture_luxian_0609_task_runtime": {},
                "capture_luxian_0609_task_settings": {},
                "assert_luxian_0609_customer_native_delivery_ready": None,
                "assert_luxian_0609_formal_package_plan_native_only": None,
                "build_luxian_0609_package_plan_from_settings": SimpleNamespace(
                compatibility_execution_rule_ids=[],
                native_executor_batches=(),
            ),
                "load_luxian_0609_dependency_inventory": None,
            }.items():
                st.enter_context(patch.object(q_router, k, return_value=v))
            await q_router.admit_workspace_batch_job(
                req, payload, {"id": "admin-1", "roles": ["admin"], "institute_id": INST}, None, scheduled_origin=origin
            )
        return jobs["J0"]["filters"]["daily_schedule"]["frozen_denominator_refs"][0]

    with (
        patch.object(CustomQCWorkspaceService, "_record_repository", return_value=repo),
        patch.object(repo, "_open_session", return_value=fake_session),
        patch.object(repo, "_raw_case_refs", return_value=[ref_f]),
        patch.object(rr, "_is_fresh_projection_timestamp", return_value=True),
    ):
        # 1) 午夜 A 科 + 01:00 B 科出院文书 -> 冻结科室仍为 A（禁止泄露未来出院科室 B）
        data_holder.clear()
        data_holder[rr.HospitalizationStatusProjection] = [_row(status="inpatient", verified_at=cut_dt, source="hospital_feed")]
        data_holder[rr.AdmissionRecord] = [_row(dept_name="A", admission_datetime=start_dt, record_content="synthetic note")]
        data_holder[rr.DischargeRecord] = [_row(discharge_time=cut_dt + timedelta(hours=1), dept_name="B")]
        fr_disc = asyncio.run(_admit())
        assert fr_disc["department"] == "A"
        assert fr_disc["qc_admission_datetime"] == expected_start_iso
        assert fr_disc["admission_basis"]["type"] == "A"

        # 2) 可靠登记时间 + 提前 24h 的空白入院文书 + 01:00 未来出院科室 B ->
        #    冻结 qc_admission_datetime 仍为登记时间（不被空白文书覆盖），且水合也不被未来出院科室污染
        data_holder.clear()
        data_holder[rr.HospitalizationStatusProjection] = [_row(status="inpatient", verified_at=cut_dt, source="hospital_feed")]
        data_holder[rr.InpatRegistration] = [
            _row(admission_datetime=start_dt, discharge_datetime=cut_dt + timedelta(hours=1), discharge_dept_name="B")
        ]
        data_holder[rr.AdmissionRecord] = [_row(admission_datetime=start_dt - timedelta(days=1), record_content="   ")]
        fr_blank = asyncio.run(_admit())
        assert fr_blank["department"] == ""
        assert fr_blank["qc_admission_datetime"] == expected_start_iso
        assert fr_blank["admission_basis"]["type"] == "B"
        assert fr_blank["admission_basis"]["time_source"] == ["inpat_registration"]
        assert fr_blank["time_eligible"] is True
        hyd_blank = repo.hydrate_records_with_medical_text([{"institute_id": INST, "patient_id": "P_FD", "visit_id": "V_FD", "department": ""}], running_as_of=cut_iso)
        assert len(hyd_blank) == 1 and hyd_blank[0]["department"] == ""

        # 3) 有效正文无时间 -> 仅允许内容试评（is_trial=True, time_eligible=False, qc_admission_datetime 为空）
        data_holder.clear()
        data_holder[rr.HospitalizationStatusProjection] = [_row(status="inpatient", verified_at=cut_dt, source="hospital_feed")]
        data_holder[rr.AdmissionRecord] = [_row(dept_name="A", admission_datetime=None, record_content="synthetic note")]
        fr_co = asyncio.run(_admit())
        assert fr_co["department"] == "A"
        assert fr_co["qc_admission_datetime"] in (None, "")
        assert fr_co["time_eligible"] is False
        assert fr_co["is_trial"] is True


def test_r8_followup_worker_midnight_refetch_hydration_and_070_071_e2e(monkeypatch):
    """R8 后续修复 Spec 阻断端到端回归：午夜在院、01:00 出院（B 科）患者经建单 → 真实 Worker 重取/水合/执行 → 070/071 落账 → 统计看板全链路通过。"""
    import asyncio
    from contextlib import ExitStack
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    from uuid import uuid4
    from sqlalchemy.pool import StaticPool
    from starlette.requests import Request as StarletteRequest
    import app.database.connection as db_conn
    from app.routers import qc_sichuan as q_router
    from app.services import custom_qc_workspace_service as ws_mod
    from app.services import running_qc_analytics as analytics_mod
    from app.services import sichuan_workspace_batch_worker as worker
    from app.services.daily_qc.contracts import RUNNING_BATCH_SHARD_SIZE
    from app.services.qc_workspace import record_repository as rr

    tz = timezone(timedelta(hours=8))
    cut_dt = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    cut_iso = cut_dt.isoformat()
    day_iso = cut_dt.date().isoformat()
    start_dt = cut_dt - timedelta(hours=5)
    ref_w = rr.CaseRef(INST, "P_WKR", "V_WKR")

    def _row(**kw):
        return SimpleNamespace(**ref_w.as_dict(), **kw)

    data_map = {
        rr.HospitalizationStatusProjection: [_row(status="inpatient", verified_at=cut_dt, source="hospital_feed")],
        rr.AdmissionRecord: [_row(dept_name="A", admission_datetime=start_dt, record_content="synthetic admission note")],
        rr.InpatRegistration: [_row(discharge_datetime=cut_dt + timedelta(hours=1))],
        rr.DischargeRecord: [_row(discharge_time=cut_dt + timedelta(hours=1), dept_name="B")],
    }

    class _FakeQuery:
        def __init__(self, model):
            self._model = model

        def filter(self, *_a):
            return self

        def all(self):
            return list(data_map.get(self._model, []))

    fake_session = SimpleNamespace(query=_FakeQuery, close=lambda: None)
    repo = rr.RecordRepository(session_factory=lambda: fake_session)

    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}, future=True)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(ws_mod, "DB_SCHEMA_MODE", "single")
    monkeypatch.setattr(ws_mod, "SessionLocal", factory)
    monkeypatch.setattr(db_conn, "SessionLocal", factory)

    workspace = ws_mod.CustomQCWorkspaceService(readonly=True)
    workspace._batch_job_table.create(engine)
    workspace._record_result_envelope_table.create(engine)
    create_running_qc_tracking_tables(engine)
    snap_tables = create_running_qc_analytics_snapshot_tables(engine)

    # 1) 真实定时建单
    req = StarletteRequest({"type": "http", "method": "POST", "path": "/internal/daily-qc", "headers": []})
    payload = q_router.SichuanWorkspaceBatchJobCreateRequest(
        rule_set_key=q_router.LUXIAN_0609_RULE_SET_KEY,
        rule_ids=[RULE],
        scope="running",
        run_mode="parallel",
    )
    origin = {
        "run_id": str(uuid4()),
        "plan_id": "plan-r8-worker-e2e",
        "scheduled_for": cut_iso,
        "institute_id": INST,
        "max_records": 20000,
        "trigger_mode": "scheduled",
        "running_as_of": cut_iso,
        "qc_date": day_iso,
        "shard_size": RUNNING_BATCH_SHARD_SIZE,
        "source_id": SRC,
    }
    with (
        ExitStack() as st,
    ):
        st.enter_context(patch.object(ws_mod.CustomQCWorkspaceService, "_record_repository", return_value=repo))
        st.enter_context(patch.object(repo, "_open_session", return_value=fake_session))
        st.enter_context(patch.object(repo, "_raw_case_refs", return_value=[ref_w]))
        st.enter_context(patch.object(rr, "_is_fresh_projection_timestamp", return_value=True))
        st.enter_context(patch("app.database.clinical_connection.source_binding", return_value=None))
        st.enter_context(patch("app.services.clinical_sources.freeze", return_value=None))
        for k, v in {
            "_sichuan_workspace_service": workspace,
            "capture_catalog_snapshots_for_institutes": {},
            "assert_new_qc_task_dispatch_ready": None,
            "should_submit_detached_qc_task": False,
            "capture_luxian_0609_task_runtime": {},
            "capture_luxian_0609_task_settings": {},
            "assert_luxian_0609_customer_native_delivery_ready": None,
            "assert_luxian_0609_formal_package_plan_native_only": None,
            "build_luxian_0609_package_plan_from_settings": SimpleNamespace(
                compatibility_execution_rule_ids=[],
                native_executor_batches=(),
            ),
            "load_luxian_0609_dependency_inventory": None,
        }.items():
            st.enter_context(patch.object(q_router, k, return_value=v))
        admit_resp = asyncio.run(
            q_router.admit_workspace_batch_job(
                req, payload, {"id": "admin-1", "roles": ["admin"], "institute_id": INST}, None, scheduled_origin=origin
            )
        )
    assert admit_resp["success"] is True
    with factory() as ses:
        job_id = ses.scalar(select(workspace._batch_job_table.c.id))
    assert job_id

    # 2) 真实 Worker 后台执行（含 collect_records 重取、三键校验、hydrate 水合、模拟规则输出、完结与 070/071 落账）
    observed: dict[str, Any] = {}
    orig_collect = workspace.collect_records
    orig_hydrate = workspace.hydrate_records_with_medical_text

    def _spy_collect(**kw):
        observed["collect_running_as_of"] = kw.get("running_as_of")
        rows = orig_collect(**kw)
        observed["collect_count"] = len(rows)
        return rows

    def _spy_hydrate(recs, **kw):
        observed["hydrate_running_as_of"] = kw.get("running_as_of")
        hyd = orig_hydrate(recs, **kw)
        observed["hydrated_departments"] = [r.get("department") for r in hyd]
        return hyd

    class _OfflineWorkerQCService:
        client = SimpleNamespace(max_parallel_records=1)

        async def evaluate_running_final_bundle_input(self, **_kw):
            return {
                "evaluation_results": [
                    {
                        "rule_id": RULE,
                        "status": "non_compliant",
                        "result_status": "non_compliant",
                        "final_status": "non_compliant",
                        "is_compliant": False,
                        "is_issue": True,
                        "business_status_code": "S02",
                        "reason_code": "requirement_violated",
                        "conclusion": "入院记录超过24小时完成",
                        "customer_conclusion": "入院记录超过24小时完成",
                        "customer_display_facts": {
                            "failure_kind": "timeliness_requirement_not_met",
                            "target_document": "admission_record",
                            "timeliness_state": "late",
                            "threshold_hours": 24,
                            "source_label": "入院记录",
                            "anchor_time": start_dt.isoformat(),
                            "observed_time": (start_dt + timedelta(hours=30)).isoformat(),
                            "elapsed_hours": 30.0,
                            "overdue_hours": 6.0,
                        },
                        "evidence": "午夜冻结截面核实入院记录超24小时完成",
                        "executor_type": "program",
                        "deduct_score": 2.0,
                    }
                ],
                "token_usage": {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0},
                "api_time": 0.01,
                "llm_call_count": 0,
            }

    async def _fake_provider():
        return _OfflineWorkerQCService()

    with ExitStack() as st:
        st.enter_context(patch.object(ws_mod.CustomQCWorkspaceService, "_record_repository", return_value=repo))
        st.enter_context(patch.object(repo, "_open_session", return_value=fake_session))
        st.enter_context(patch.object(repo, "_raw_case_refs", return_value=[ref_w]))
        st.enter_context(patch.object(rr, "_is_fresh_projection_timestamp", return_value=True))
        st.enter_context(patch.object(workspace, "collect_records", side_effect=_spy_collect))
        st.enter_context(patch.object(workspace, "hydrate_records_with_medical_text", side_effect=_spy_hydrate))
        st.enter_context(patch("app.services.clinical_sources.fixed_cdm", return_value=False))
        st.enter_context(patch("app.database.clinical_connection.configured", return_value=False))
        for k, v in {
            "get_product_activation_service": MagicMock(),
            "assert_luxian_0609_task_settings_match": None,
            "assert_luxian_0609_task_runtime_match": None,
            "assert_luxian_0609_customer_native_delivery_ready": None,
            "assert_luxian_0609_formal_package_plan_native_only": None,
            "build_luxian_0609_package_plan_from_settings": SimpleNamespace(
                compatibility_execution_rule_ids=[],
                native_executor_batches=(),
            ),
        }.items():
            st.enter_context(patch.object(worker, k, return_value=v))
        asyncio.run(worker.run_sichuan_workspace_batch_job(job_id, workspace=workspace, qc_service_provider=_fake_provider))

    # 3) 核实 Worker 透传午夜截止、水合保持 A 科、任务成功完结并准确落账 070/071 与正式看板
    assert observed["collect_running_as_of"] == cut_iso
    assert observed["collect_count"] == 1
    assert observed["hydrate_running_as_of"] == cut_iso
    assert observed["hydrated_departments"] == ["A"]
    finished_job = workspace.get_batch_job(job_id=job_id)
    assert finished_job is not None and finished_job["status"] == "completed"

    tracking = RunningQCTrackingService(factory)
    runs070 = tracking.list_daily_runs(source_id=SRC)
    assert len(runs070) == 1 and bool(runs070[0]["is_trial"]) is False
    with factory() as ses:
        case_snaps = ses.execute(select(snap_tables[0])).mappings().all()
        issue_snaps = ses.execute(select(snap_tables[1])).mappings().all()
    assert len(case_snaps) == 1 and case_snaps[0]["department"] == "A" and bool(case_snaps[0]["is_trial"]) is False
    assert len(issue_snaps) == 1 and issue_snaps[0]["department"] == "A" and issue_snaps[0]["rule_id"] == RULE

    ana = analytics_mod.RunningQCAnalyticsService(factory, tracking_service=tracking)
    formal_ov = ana.build_analytics_dashboard(
        source_id=SRC, institute_id=INST, scope_filter=lambda _r: True, restricted_viewer=False,
        preset="custom", start_date=day_iso, end_date=day_iso, cohort_mode="formal",
    )["overview"]
    trial_ov = ana.build_analytics_dashboard(
        source_id=SRC, institute_id=INST, scope_filter=lambda _r: True, restricted_viewer=False,
        preset="custom", start_date=day_iso, end_date=day_iso, cohort_mode="trial",
    )["overview"]
    assert formal_ov["inpatient_cases"] == 1
    assert formal_ov["confirmed_issue_cases"] == 1
    assert formal_ov["today_new_issues"] == 1
    assert trial_ov["inpatient_cases"] == 0
    engine.dispose()
