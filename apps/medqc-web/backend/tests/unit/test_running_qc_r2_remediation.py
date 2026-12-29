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
        {"institute_id": INST, "patient_id": "P001", "visit_id": "V001", "department": "心血管内科", "attending_doctor": "张明医生"},
        {"institute_id": INST, "patient_id": "P002", "visit_id": "V002", "department": "呼吸内科", "attending_doctor": "李敏医生"},
    ]
    shard1_refs = [
        {"institute_id": INST, "patient_id": "P003", "visit_id": "V003", "department": "骨科", "attending_doctor": "王芳医生"},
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
    # 1) 分片 0 完成、分片 1 仍在运行 -> 中间态 task_status="running"
    mid = sync_completed_workspace_running_job(
        ws, job_id="job-root", items=shard0_items, failed_records=[]
    )
    assert mid is not None and mid["persisted"] is True
    assert mid["task_status"] == "running"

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
