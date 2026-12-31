"""MEDQC-RUNNING-QC-CORRECTNESS-FIX-01-R3 端到端永久回归测试（T01–T24 + 三角色 10 项跨页一致性）。

严格离线、纯合成病例、零真实模型调用、严禁伪造最终统计结果或绕过 case_material_snapshot 真实读取。
覆盖：
- 第一组（T01–T06）：3 日多阶段完整生命周期（D1 凌晨3问题 -> D1上午手复解决2个 -> D1下午手复超时失败不覆盖上午
  -> D2凌晨剩1问题 -> D2定时重试失败不破坏有效结果 -> D3整改完成回看D1/D2历史冻结不变）。
- 第二组（T07–T13）：Codex R2 全部已确认反例（SIM001同日成功复查、SIM013失败复查、失败重试 later-failed、
  2026-12-26历史结果冻结回看、12-26传12-30错配job_id 422拒绝、真实 case_material_snapshot 保存与读取原文、
  普通医生受限视角零 S01 外泄且全 S01 时明确提示不推定全部合规）。
- 第三组（T14–T24）：多机构同日隔离、纯手动日不冒充正式日批、混合批量部分失败逐例落账、单规则复查不清除未复查问题、
  历史多次尝试严格用 get_batch_job_attempt 不被后续重试替换、根任务+非首片分片定位结果与原文（含同日错配分片422拒绝）、
  071+合法原文快照独立展示、事务故障注入回滚及 request_id 幂等重试（含跨用户隔离与409冲突）、
  跨患者/跨机构/跨来源/未授权历史访问拒绝、正式与 HIGH 试评隔离、>60 次新任务后仍可按历史日期精确定位合法批次。
- 第四组：质控主管（qc_manager）、科主任（dept_director）、临床医生（doctor）三角色 10 项跨页口径一致性验证。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest

from app.database import clinical_connection, connection
from app.database.models.cdm import MedicalRecordFrontpage
from app.routers import running_qc_analytics as analytics_router
from app.routers import running_qc_workspace as workspace_router
from app.services import case_material_snapshot as cms
from app.services import doctor_case_scope
from app.services import running_qc_scheduled_pipeline as pipe
from app.services import running_qc_snapshot_reader as snapshot_reader
from app.services.daily_qc.store import ScheduleStore
from tests.unit.test_running_qc_analytics_7day import (
    INST,
    SRC,
    RunningQCAnalyticsSnapshotStore,
    RunningQCTrackingService,
    SysUser,
    _build_env,
    _make_app,
)
from tests.unit.test_running_qc_correctness_fix_01 import _build_8day_18case_fixture


RULES_3 = [
    ("LX0609-01-01-01", "24小时内完成入院记录", "入院记录", "入院记录提交超过24小时"),
    ("LX0609-01-02-01", "8小时内完成首次病程记录", "首次病程记录", "首次病程提交超过8小时"),
    ("LX0609-03-01-05", "会诊意见的具体处置", "请会诊执行记录", "会诊意见未记录具体处置"),
]


def _make_item(
    *,
    inst: str,
    pid: str,
    vid: str,
    rule_id: str,
    rule_name: str,
    source_doc: str,
    state: str,
    conclusion: str,
    issue_object_key: str = "",
) -> dict[str, Any]:
    mapping = {
        "S01": ("compliant", "requirement_satisfied"),
        "S02": ("non_compliant", "requirement_violated"),
        "S03": ("not_applicable", "eligibility_not_met"),
        "S04": ("data_gap", "source_empty"),
        "S05": ("uncertain", "manual_review_required"),
        "S07": ("technical_error", "executor_exception"),
    }
    st, rc = mapping[state]
    item: dict[str, Any] = {
        "institute_id": inst,
        "patient_id": pid,
        "visit_id": vid,
        "rule_id": rule_id,
        "rule_name": rule_name,
        "source_document": source_doc,
        "business_status_code": state,
        "reason_code": rc,
        "status": st,
        "final_status": st,
        "customer_conclusion": conclusion,
        "conclusion": conclusion,
        "evidence_excerpt": f"合成证据 · {source_doc} · {conclusion}",
    }
    if issue_object_key:
        item["issue_object_key"] = issue_object_key
    return item


def _make_case_meta(
    *,
    inst: str = INST,
    src: str = SRC,
    pid: str,
    vid: str,
    name: str,
    dept: str = "心血管内科",
    doctor: str = "张明医生",
    bed_no: str = "01",
    admission_at: str = "2026-12-20T09:00:00+08:00",
    qc_date: str = "2026-12-28",
    trial: bool = False,
) -> dict[str, Any]:
    return {
        "institute_id": inst,
        "patient_id": pid,
        "visit_id": vid,
        "source_id": src,
        "patient_name": name,
        "inpat_no": pid,
        "bed_no": bed_no,
        "bed_reliable": True,
        "age": 54,
        "sex": "男",
        "roster_status": "HIGH" if trial else "VERIFIED",
        "is_trial": trial,
        "verified_inpatient": not trial,
        "department": dept,
        "attending_doctor": doctor,
        "doctor_verified": True,
        "department_verified": True,
        "department_confidence": "high",
        "admission_at": admission_at,
        "admission_datetime": admission_at,
        "admission_date": admission_at[:10],
        "los_days": max(1, (datetime.fromisoformat(qc_date).date() - datetime.fromisoformat(admission_at[:10]).date()).days + 1),
    }


def _setup_isolated_app(monkeypatch, *, user: dict[str, Any] | None = None):
    engine, factory = _build_env()
    monkeypatch.setattr(connection, "SessionLocal", factory)
    monkeypatch.setattr(doctor_case_scope, "SessionLocal", factory)
    monkeypatch.setattr(clinical_connection, "configured", lambda: False)
    monkeypatch.setattr(workspace_router, "resolve_request_clinical_source_id", lambda *a, **kw: SRC)
    monkeypatch.setattr(analytics_router, "resolve_request_clinical_source_id", lambda *a, **kw: SRC)
    monkeypatch.setattr(workspace_router, "_session_factory", lambda: factory)
    monkeypatch.setattr(analytics_router, "_session_factory", lambda: factory)

    tracking = RunningQCTrackingService(factory)
    store = RunningQCAnalyticsSnapshotStore(factory)
    actor_box: dict[str, Any] = {
        "user": user
        or {
            "id": "u-qcmgr",
            "username": "syn_qcmgr",
            "institute_id": INST,
            "roles": ["qc_manager"],
            "role": "qc_manager",
        }
    }
    app = _make_app(factory, tracking, store, actor_box)
    app.state.running_qc_analytics_snapshot_store = store
    app.state.daily_qc_store = ScheduleStore(factory)
    app.state.running_qc_llm_client = object()
    return engine, factory, tracking, store, app, actor_box


def _bind_roster(app, cases_by_date: dict[str, list[dict[str, Any]]], *, src: str = SRC):
    def _reader(source_id, ref=None, evaluation_cutoff=None, **kw):
        day = str(evaluation_cutoff or "")[:10]
        rows_src = cases_by_date.get(day)
        if rows_src is None and cases_by_date:
            rows_src = cases_by_date[sorted(cases_by_date.keys())[-1]]
        rs = []
        for m in rows_src or []:
            rs.append(
                {
                    **m,
                    "native": [m["institute_id"], m["patient_id"], m["visit_id"]],
                    "checked_at": evaluation_cutoff or f"{day}T00:00:00+08:00",
                    "status": m["roster_status"],
                    "admission_precision": "second",
                    "materials": [],
                    "coverage": {
                        "clinical": {
                            "last_seen": evaluation_cutoff or f"{day}T00:00:00+08:00",
                            "completeness": "partial",
                            "through": None,
                            "complete_sources": [],
                        }
                    },
                }
            )
        return {
            "contract": "clinical_roster_v1",
            "as_of": evaluation_cutoff or "",
            "source_id": source_id or src,
            "rows": rs,
        }

    app.state.running_roster_reader = _reader


# =============================================================================
# 第一组（T01–T06）：3 日多阶段完整生命周期与历史冻结不可变性
# =============================================================================


def test_t01_to_t06_three_day_multistage_lifecycle_and_historical_freeze(monkeypatch):
    """T01–T06：3 日多阶段（凌晨3问题 -> 上午手复解决2个 -> 下午手复超时失败不覆盖上午
    -> D2凌晨剩1问题 -> D2定时重试失败不破坏有效结果 -> D3整改完成回看D1/D2历史冻结不变）。
    """
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        d1, d2, d3 = "2026-12-28", "2026-12-29", "2026-12-30"
        rule_ids = [r[0] for r in RULES_3]
        m1 = _make_case_meta(pid="LIFE001", vid="LIFE-V001", name="生命周期患者", qc_date=d1)
        m2 = _make_case_meta(pid="LIFE001", vid="LIFE-V001", name="生命周期患者", qc_date=d2)
        m3 = _make_case_meta(pid="LIFE001", vid="LIFE-V001", name="生命周期患者", qc_date=d3)
        _bind_roster(app, {d1: [m1], d2: [m2], d3: [m3]})

        # --- T01: D1 凌晨正式批次 -> 3 个 S02 问题 ---
        d1_items = [
            _make_item(inst=INST, pid="LIFE001", vid="LIFE-V001", rule_id=r[0], rule_name=r[1], source_doc=r[2], state="S02", conclusion=r[3])
            for r in RULES_3
        ]
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"life-official-{d1}",
            source_id=SRC,
            institute_id=INST,
            qc_date=d1,
            evaluation_cutoff=f"{d1}T00:00:00+08:00",
            data_cutoff_time=f"{d1}T00:00:00+08:00",
            trigger_mode="scheduled",
            batch_job_id=f"life-batch-{d1}",
            evaluated_rule_ids=rule_ids,
            frozen_cases=[m1],
            items=d1_items,
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        with TestClient(app) as client:
            ov1 = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": d1}).json()["data"]
            rec1 = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": d1}).json()["data"]["items"][0]
            assert ov1["has_official_daily_batch"] is True
            assert ov1["counts"]["confirmed_issue_cases"] == 1
            assert ov1["counts"]["new_issues"] == 3
            assert rec1["current_issue_count"] == 3

            # --- T02: D1 上午手动复查解决其中 2 个规则 ---
            am_items = [
                _make_item(inst=INST, pid="LIFE001", vid="LIFE-V001", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S01", conclusion="已补齐入院记录"),
                _make_item(inst=INST, pid="LIFE001", vid="LIFE-V001", rule_id=RULES_3[1][0], rule_name=RULES_3[1][1], source_doc=RULES_3[1][2], state="S01", conclusion="已补齐首次病程"),
                _make_item(inst=INST, pid="LIFE001", vid="LIFE-V001", rule_id=RULES_3[2][0], rule_name=RULES_3[2][1], source_doc=RULES_3[2][2], state="S02", conclusion=RULES_3[2][3]),
            ]

            async def _eval_am(*args, **kwargs):
                return list(am_items)

            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_am)
            r_am = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "life-d1-am-001",
                    "record_refs": [{"institute_id": INST, "patient_id": "LIFE001", "visit_id": "LIFE-V001"}],
                    "rule_ids": rule_ids,
                    "evaluation_cutoff": f"{d1}T10:00:00+08:00",
                },
            )
            assert r_am.status_code == 200
            d_am = r_am.json()["data"]
            assert d_am["status"] == "completed" and d_am["completed_count"] == 1

            ov1_am = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": d1}).json()["data"]
            rec1_am = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": d1}).json()["data"]["items"][0]
            # D1 正式冻结汇总不被手复篡改；有效复查显示剩 1 个问题、整改 2 项
            assert ov1_am["counts"]["new_issues"] == 3
            assert ov1_am["latest_recheck_summary"]["completed_cases"] == 1
            assert ov1_am["latest_recheck_summary"]["failed_cases"] == 0
            assert rec1_am["current_issue_count"] == 3
            assert rec1_am["latest_valid_recheck"] is not None
            assert rec1_am["latest_valid_recheck"]["current_issue_count"] == 1
            assert rec1_am["latest_valid_recheck"]["rectified_issue_count"] == 2
            am_job_id = rec1_am["latest_valid_recheck"]["job_id"]

            # --- T03: D1 下午手动复查超时失败 -> 绝不覆盖 D1 上午有效复查 ---
            async def _eval_pm_timeout(*args, **kwargs):
                raise RuntimeError("synthetic afternoon timeout")

            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_pm_timeout)
            r_pm = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "life-d1-pm-timeout-002",
                    "record_refs": [{"institute_id": INST, "patient_id": "LIFE001", "visit_id": "LIFE-V001"}],
                    "rule_ids": rule_ids,
                    "evaluation_cutoff": f"{d1}T15:30:00+08:00",
                },
            )
            assert r_pm.status_code == 200
            assert r_pm.json()["data"]["status"] == "failed"
            assert r_pm.json()["data"]["completed_count"] == 0

            ov1_pm = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": d1}).json()["data"]
            rec1_pm = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": d1}).json()["data"]["items"][0]
            assert rec1_pm["latest_recheck_attempt"]["status"] == "failed"
            assert rec1_pm["latest_valid_recheck"] is not None
            assert rec1_pm["latest_valid_recheck"]["job_id"] == am_job_id
            assert rec1_pm["latest_valid_recheck"]["current_issue_count"] == 1
            assert ov1_pm["latest_recheck_summary"]["failed_cases"] == 1
            assert ov1_pm["latest_recheck_summary"]["completed_cases"] == 1
            assert ov1_pm["latest_recheck_summary"]["latest_attempt_status"] == "failed"

            # --- T04: D2 凌晨正式批次 -> 剩 1 个持续问题 ---
            d2_items = [
                _make_item(inst=INST, pid="LIFE001", vid="LIFE-V001", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S01", conclusion="合规"),
                _make_item(inst=INST, pid="LIFE001", vid="LIFE-V001", rule_id=RULES_3[1][0], rule_name=RULES_3[1][1], source_doc=RULES_3[1][2], state="S01", conclusion="合规"),
                _make_item(inst=INST, pid="LIFE001", vid="LIFE-V001", rule_id=RULES_3[2][0], rule_name=RULES_3[2][1], source_doc=RULES_3[2][2], state="S02", conclusion=RULES_3[2][3]),
            ]
            pipe.sync_running_batch_to_tracking_and_analytics(
                factory,
                run_key=f"life-official-{d2}",
                source_id=SRC,
                institute_id=INST,
                qc_date=d2,
                evaluation_cutoff=f"{d2}T00:00:00+08:00",
                data_cutoff_time=f"{d2}T00:00:00+08:00",
                trigger_mode="scheduled",
                batch_job_id=f"life-batch-{d2}",
                evaluated_rule_ids=rule_ids,
                frozen_cases=[m2],
                items=d2_items,
                failed_records=[],
                tracking_service=tracking,
                snapshot_store=store,
            )
            ov2 = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": d2}).json()["data"]
            assert ov2["counts"]["confirmed_issue_cases"] == 1
            assert ov2["counts"]["persisting_issues"] == 1

            # --- T05: D2 后续定时重试失败 -> 绝不破坏 D2 原有效正式批次与结果回看 ---
            tracking.upsert_daily_run(
                run_key=f"life-retry-failed-{d2}",
                source_id=SRC,
                institute_id=INST,
                qc_date=d2,
                evaluation_cutoff=f"{d2}T00:00:00+08:00",
                data_cutoff_time=f"{d2}T03:00:00+08:00",
                trigger_mode="scheduled",
                batch_job_id=f"life-retry-failed-job-{d2}",
                task_status="failed",
                is_trial=False,
                counts={},
                summary_payload={"batch_role": "retry", "error_message": "合成重试超时"},
            )
            ov2_retry = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": d2}).json()["data"]
            ss2_retry = client.get(
                "/api/v1/qc/running/records/LIFE-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "LIFE001", "qc_date": d2},
            ).json()["data"]
            assert ov2_retry["task_status"] == "completed"
            assert ov2_retry["official_batch"]["batch_job_id"] == f"life-batch-{d2}"
            assert ov2_retry["has_failed_scheduled_retry"] is True
            assert ov2_retry["latest_scheduled_attempt"]["batch_job_id"] == f"life-retry-failed-job-{d2}"
            assert ov2_retry["latest_scheduled_attempt"]["task_status"] == "failed"
            assert ov2_retry["latest_scheduled_attempt"]["overrode_official_batch"] is False
            assert ss2_retry["snapshot_available"] is True
            assert ss2_retry["job_id"] == f"life-batch-{d2}"

            # --- T06: D3 整改完成（0 问题），回看 D1/D2 历史冻结结果保持不变 ---
            d3_items = [
                _make_item(inst=INST, pid="LIFE001", vid="LIFE-V001", rule_id=r[0], rule_name=r[1], source_doc=r[2], state="S01", conclusion="全部已整改")
                for r in RULES_3
            ]
            pipe.sync_running_batch_to_tracking_and_analytics(
                factory,
                run_key=f"life-official-{d3}",
                source_id=SRC,
                institute_id=INST,
                qc_date=d3,
                evaluation_cutoff=f"{d3}T00:00:00+08:00",
                data_cutoff_time=f"{d3}T00:00:00+08:00",
                trigger_mode="scheduled",
                batch_job_id=f"life-batch-{d3}",
                evaluated_rule_ids=rule_ids,
                frozen_cases=[m3],
                items=d3_items,
                failed_records=[],
                tracking_service=tracking,
                snapshot_store=store,
            )
            ov3 = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": d3}).json()["data"]
            assert ov3["counts"]["confirmed_issue_cases"] == 0
            assert ov3["counts"]["rectified_issues"] == 1

            # 回看 D1 与 D2 历史冻结保持原样（D1 仍 3 问题，D2 仍 1 问题）
            ov1_hist = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": d1}).json()["data"]
            ss1_hist = client.get(
                "/api/v1/qc/running/records/LIFE-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "LIFE001", "qc_date": d1},
            ).json()["data"]
            ss2_hist = client.get(
                "/api/v1/qc/running/records/LIFE-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "LIFE001", "qc_date": d2},
            ).json()["data"]
            assert ov1_hist["counts"]["confirmed_issue_cases"] == 1
            assert ov1_hist["counts"]["new_issues"] == 3
            assert sum(1 for it in ss1_hist["items"] if it["business_status_code"] == "S02") == 3
            assert sum(1 for it in ss2_hist["items"] if it["business_status_code"] == "S02") == 1
    finally:
        engine.dispose()


# =============================================================================
# 第二组（T07–T13）：Codex R2 全部已确认反例
# =============================================================================


def test_t07_t08_t09_codex_same_day_recheck_failed_recheck_and_failed_scheduled_retry(monkeypatch):
    """T07–T09：SIM001 同日成功复查、SIM013 失败复查不标已复核、同日追加 failed 重试不覆盖原正式批次。"""
    engine, _factory, app, _actor = _build_8day_18case_fixture(monkeypatch)
    try:
        app.state.running_qc_llm_client = object()
        app.state.running_qc_analytics_snapshot_store = app.state.running_qc_snapshot_store
        tracking = app.state.running_qc_tracking_service
        rule_030105 = "LX0609-03-01-05"

        with TestClient(app) as client:
            # --- T07: SIM001 同日成功手动复查，冻结当日整改仍为 2、问题病历仍为 7，默认/显式/看板一致 ---
            async def _eval_sim001_ok(*args, **kwargs):
                return [
                    _make_item(
                        inst=INST,
                        pid="SIM001",
                        vid="SIM-V001",
                        rule_id=rule_030105,
                        rule_name="会诊意见的具体处置",
                        source_doc="请会诊执行记录",
                        state="S01",
                        conclusion="模拟复查合规",
                    )
                ]

            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_sim001_ok)
            r07 = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "t07-sim001-ok",
                    "record_refs": [{"institute_id": INST, "patient_id": "SIM001", "visit_id": "SIM-V001"}],
                    "rule_ids": [rule_030105],
                    "evaluation_cutoff": "2026-12-30T11:00:00+08:00",
                },
            )
            assert r07.status_code == 200
            assert r07.json()["data"]["completed_count"] == 1
            for q in ({}, {"qc_date": "2026-12-30"}):
                ov = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, **q}).json()["data"]
                assert ov["counts"]["rectified_issues"] == 2
                assert ov["counts"]["confirmed_issue_cases"] == 7
                assert ov["latest_recheck_summary"]["completed_cases"] == 1
            dash = client.get("/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC}).json()["data"]
            assert dash["overview"]["today_rectified_issues"] == 2

            # --- T08: SIM013 手动复查超时失败 -> 绝不标「已复核」，overview 区分 completed/failed ---
            async def _eval_sim013_fail(*args, **kwargs):
                raise RuntimeError("synthetic timeout")

            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_sim013_fail)
            r08 = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "t08-sim013-fail",
                    "record_refs": [{"institute_id": INST, "patient_id": "SIM013", "visit_id": "SIM-V013"}],
                    "rule_ids": [rule_030105],
                    "evaluation_cutoff": "2026-12-30T14:00:00+08:00",
                },
            )
            assert r08.status_code == 200
            assert r08.json()["data"]["status"] == "failed"
            assert r08.json()["data"]["completed_count"] == 0

            recs = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "page_size": 50}).json()["data"]["items"]
            sim013 = next(r for r in recs if r["patient_id"] == "SIM013")
            assert sim013["latest_valid_recheck"] is None
            assert sim013["latest_recheck_attempt"]["status"] == "failed"
            assert sim013["latest_recheck_status"]["has_update"] is False
            assert sim013["latest_recheck_status"]["status"] == "failed"
            assert sim013["latest_recheck_status"]["completed_count"] == 0
            assert "已复核" not in sim013["latest_recheck_status"]["status_label"]
            assert "已闭环" not in sim013["latest_recheck_status"]["status_label"]

            ov08 = client.get("/api/v1/qc/running/overview", params={"source_id": SRC}).json()["data"]
            assert ov08["latest_recheck_summary"]["failed_cases"] == 1
            assert ov08["latest_recheck_summary"]["completed_cases"] == 1
            assert ov08["latest_recheck_summary"]["updated_cases"] == 1

            # --- T09: 同日追加 failed 定时重试（later-failed）不破坏原 partial_failed 正式批次与回看 ---
            tracking.upsert_daily_run(
                run_key="sim-later-failed-2026-12-30",
                source_id=SRC,
                institute_id=INST,
                qc_date="2026-12-30",
                evaluation_cutoff="2026-12-30T00:00:00+08:00",
                data_cutoff_time="2026-12-30T03:30:00+08:00",
                trigger_mode="scheduled",
                batch_job_id="later-failed",
                task_status="failed",
                is_trial=False,
                counts={},
                summary_payload={"batch_role": "retry", "error_message": "合成定时重试失败"},
            )
            ov09 = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": "2026-12-30"}).json()["data"]
            ss09 = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-30"},
            ).json()["data"]
            assert ov09["task_status"] == "partial_failed"
            assert ov09["counts"]["confirmed_issue_cases"] == 7
            assert ov09["has_failed_scheduled_retry"] is True
            assert ov09["official_batch"]["batch_job_id"] == "sim-batch-2026-12-30"
            assert ov09["latest_scheduled_attempt"]["batch_job_id"] == "later-failed"
            assert ov09["latest_scheduled_attempt"]["task_status"] == "failed"
            assert ss09["snapshot_available"] is True
            assert ss09["job_id"] == "sim-batch-2026-12-30"
    finally:
        engine.dispose()


def test_t10_t11_t12_t13_codex_historical_snapshot_mismatch_real_material_and_doctor_projection(
    monkeypatch, tmp_path: Path
):
    """T10–T13：2026-12-26 历史回看、12-26 传 12-30 错配 job_id 422 拒绝、真实 case_material_snapshot
    持久化/读取历史原文（损坏抛 503 不吞异常）、普通医生仅见 S02 且全 S01 不推定全部合规。
    """
    engine, factory, app, actor_box = _build_8day_18case_fixture(monkeypatch)
    monkeypatch.setattr(clinical_connection, "configured", lambda: False)
    try:
        # 隔离临时快照目录，真实调用 case_material_snapshot.persist / load / load_reference
        monkeypatch.setattr(cms, "storage_root", lambda: tmp_path)
        monkeypatch.setattr(cms, "source_binding", lambda identity: "isolated-r3-test-binding")

        with TestClient(app) as client:
            # --- T10: 2026-12-26 历史冻结回看（SIM001 当日 4 条 S01、0 问题，不受 12-30 S02 影响） ---
            r10 = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert r10.status_code == 200
            d10 = r10.json()["data"]
            assert d10["qc_date"] == "2026-12-26"
            assert d10["job_id"] == "sim-batch-2026-12-26"
            assert d10["snapshot_available"] is True
            assert [it["business_status_code"] for it in d10["items"]] == ["S01", "S01", "S01", "S01"]
            assert d10["has_document_snapshot"] is False

            # --- T11: 2026-12-26 传入 2026-12-30 错配 job_id -> snapshot-result & snapshot-documents 均 422 拒绝 ---
            r11_res = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={
                    "source_id": SRC,
                    "institute_id": INST,
                    "patient_id": "SIM001",
                    "qc_date": "2026-12-26",
                    "job_id": "sim-batch-2026-12-30",
                },
            )
            assert r11_res.status_code == 422
            r11_doc = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-documents",
                params={
                    "source_id": SRC,
                    "institute_id": INST,
                    "patient_id": "SIM001",
                    "qc_date": "2026-12-26",
                    "job_id": "sim-batch-2026-12-30",
                },
            )
            assert r11_doc.status_code == 422

            # --- T12: 真实 case_material_snapshot.persist -> load_reference / load -> /snapshot-documents ---
            identity = (INST, "SIM001", "SIM-V001")
            jid_1226 = "sim-batch-2026-12-26"
            persisted = cms.persist(
                jid_1226,
                {
                    "identity": list(identity),
                    "binding": "isolated-r3-test-binding",
                    "protocol": cms.PROTOCOL,
                    "tables": {
                        "admission_record": [
                            {
                                "document_id": "doc-adm-1226",
                                "title": "2026-12-26 冻结入院记录",
                                "record_time": "2026-12-25T10:00:00+08:00",
                                "content": "【历史冻结原文】主诉：反复胸闷两周（2026-12-26 快照版）。",
                            }
                        ]
                    },
                },
            )
            assert persisted is not None
            assert cms.load_reference(jid_1226, identity) is not None
            assert cms.load(jid_1226, identity) is not None

            r12_res = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert r12_res.status_code == 200
            d12_res = r12_res.json()["data"]
            assert d12_res["has_document_snapshot"] is True
            assert d12_res["document_snapshot_captured_at"]

            r12_doc = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-documents",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert r12_doc.status_code == 200
            d12_doc = r12_doc.json()["data"]
            assert d12_doc["snapshot_available"] is True
            assert d12_doc["source_view"] == "historical_snapshot"
            assert d12_doc["read_only"] is True
            assert len(d12_doc["documents"]) == 1
            assert "历史冻结原文" in d12_doc["documents"][0]["content"]

            # T12 异常不吞验证：破坏磁盘引用文件 -> 返回 HTTP 503，严禁伪装成未保存快照
            ref_files = list((tmp_path / "tasks").glob("*.json"))
            assert ref_files
            orig_bytes = ref_files[0].read_bytes()
            ref_files[0].write_text("{corrupt-json", encoding="utf-8")
            try:
                r12_corrupt = client.get(
                    "/api/v1/qc/running/records/SIM-V001/snapshot-documents",
                    params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
                )
                assert r12_corrupt.status_code == 503
            finally:
                ref_files[0].write_bytes(orig_bytes)

            # --- T13: 普通医生受限视角（真实授权 SIM001）-> 12-29 仅见 S02；12-26 全 S01 返回空 + visibility_notice ---
            with factory.begin() as sess:
                sess.add(
                    MedicalRecordFrontpage(
                        institute_id=INST,
                        patient_id="SIM001",
                        visit_id="SIM-V001",
                        discharge_dept_name="心血管内科",
                        attending_physician_sign="张明医生",
                    )
                )
            actor_box["user"] = {
                "id": "u-doc-zm",
                "username": "syn_doc_zm",
                "display_name": "张明医生",
                "department": "心血管内科",
                "institute_id": INST,
                "role": "doctor",
                "roles": ["doctor"],
            }
            r13_1229 = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-29"},
            )
            assert r13_1229.status_code == 200
            d13_1229 = r13_1229.json()["data"]
            assert [it["business_status_code"] for it in d13_1229["items"]] == ["S02"]
            assert all(it["business_status_code"] == "S02" for it in d13_1229["items"])

            r13_1226 = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert r13_1226.status_code == 200
            d13_1226 = r13_1226.json()["data"]
            assert d13_1226["items"] == []
            assert d13_1226["visibility_notice"]
            assert "不代表全部合规" in d13_1226["visibility_notice"]

            # 普通医生读取自己名下历史原文快照须放行（doctor_case_scope 已放行 /snapshot-documents）
            r13_doc = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-documents",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert r13_doc.status_code == 200
            assert r13_doc.json()["data"]["source_view"] == "historical_snapshot"
    finally:
        engine.dispose()


# =============================================================================
# 第三组（T14–T24）：全边界架构一致性验证
# =============================================================================


def test_t14_multi_institute_same_day_isolation(monkeypatch):
    """T14：多机构同日正式批次各自独立保留，互不覆盖。"""
    engine, factory, tracking, store, app, actor_box = _setup_isolated_app(
        monkeypatch,
        user={"id": "u-admin", "username": "syn_admin", "institute_id": "", "roles": ["admin"], "role": "admin"},
    )
    try:
        qc_date = "2026-12-30"
        cutoff = f"{qc_date}T00:00:00+08:00"
        inst_a, inst_b = "SYN_HOSP_A", "SYN_HOSP_B"
        m_a = _make_case_meta(inst=inst_a, pid="PA01", vid="VA01", name="甲院患者", qc_date=qc_date)
        m_b = _make_case_meta(inst=inst_b, pid="PB01", vid="VB01", name="乙院患者", qc_date=qc_date)
        _bind_roster(app, {qc_date: [m_a, m_b]})

        for inst_id, meta, state in [(inst_a, m_a, "S02"), (inst_b, m_b, "S01")]:
            pipe.sync_running_batch_to_tracking_and_analytics(
                factory,
                run_key=f"multi-{inst_id}-{qc_date}",
                source_id=SRC,
                institute_id=inst_id,
                qc_date=qc_date,
                evaluation_cutoff=cutoff,
                data_cutoff_time=cutoff,
                trigger_mode="scheduled",
                batch_job_id=f"batch-{inst_id}-{qc_date}",
                evaluated_rule_ids=[RULES_3[0][0]],
                frozen_cases=[meta],
                items=[
                    _make_item(
                        inst=inst_id,
                        pid=meta["patient_id"],
                        vid=meta["visit_id"],
                        rule_id=RULES_3[0][0],
                        rule_name=RULES_3[0][1],
                        source_doc=RULES_3[0][2],
                        state=state,
                        conclusion="多机构合成测试",
                    )
                ],
                failed_records=[],
                tracking_service=tracking,
                snapshot_store=store,
            )

        with TestClient(app) as client:
            ov_all = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": qc_date}).json()["data"]
            batch_insts = {b["institute_id"]: b["batch_job_id"] for b in ov_all["official_batches"]}
            assert batch_insts == {inst_a: f"batch-{inst_a}-{qc_date}", inst_b: f"batch-{inst_b}-{qc_date}"}

            # 分别以甲院质控主管、乙院质控主管视角查询，各自严格隔离互不覆盖
            actor_box["user"] = {
                "id": "u-qcmgr-a",
                "username": "syn_qcmgr_a",
                "institute_id": inst_a,
                "role": "qc_manager",
                "roles": ["qc_manager"],
            }
            ov_a = client.get(
                "/api/v1/qc/running/overview",
                params={"source_id": SRC, "qc_date": qc_date},
            ).json()["data"]
            actor_box["user"] = {
                "id": "u-qcmgr-b",
                "username": "syn_qcmgr_b",
                "institute_id": inst_b,
                "role": "qc_manager",
                "roles": ["qc_manager"],
            }
            ov_b = client.get(
                "/api/v1/qc/running/overview",
                params={"source_id": SRC, "qc_date": qc_date},
            ).json()["data"]
            assert ov_a["official_batch"]["batch_job_id"] == f"batch-{inst_a}-{qc_date}"
            assert ov_a["counts"]["confirmed_issue_cases"] == 1
            assert ov_b["official_batch"]["batch_job_id"] == f"batch-{inst_b}-{qc_date}"
            assert ov_b["counts"]["confirmed_issue_cases"] == 0
    finally:
        engine.dispose()


def test_t15_manual_only_day_never_masquerades_as_official_daily_batch(monkeypatch):
    """T15：纯手动复查日（无凌晨定时任务）不得冒充正式日批。"""
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        d_official = "2026-12-29"
        d_manual_only = "2026-12-30"
        m1 = _make_case_meta(pid="MAN01", vid="MAN-V01", name="纯手动患者", qc_date=d_official)
        m2 = _make_case_meta(pid="MAN01", vid="MAN-V01", name="纯手动患者", qc_date=d_manual_only)
        _bind_roster(app, {d_official: [m1], d_manual_only: [m2]})

        # D1 有正式批次
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"official-{d_official}",
            source_id=SRC,
            institute_id=INST,
            qc_date=d_official,
            evaluation_cutoff=f"{d_official}T00:00:00+08:00",
            data_cutoff_time=f"{d_official}T00:00:00+08:00",
            trigger_mode="scheduled",
            batch_job_id=f"batch-official-{d_official}",
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m1],
            items=[_make_item(inst=INST, pid="MAN01", vid="MAN-V01", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="缺陷")],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )
        # D2 仅有一条手动复查，没有定时批次
        manual_run = tracking.upsert_daily_run(
            run_key=f"manual:{SRC}:{INST}:{d_manual_only}:only-1",
            source_id=SRC,
            institute_id=INST,
            qc_date=d_manual_only,
            evaluation_cutoff=f"{d_manual_only}T10:00:00+08:00",
            data_cutoff_time=f"{d_manual_only}T10:00:00+08:00",
            trigger_mode="manual",
            batch_job_id=f"manual-only-{d_manual_only}",
            task_status="completed",
            is_trial=False,
            summary_payload={"batch_role": "supplemental"},
        )
        store.save_run_snapshots(
            run_id=manual_run["id"],
            source_id=SRC,
            institute_id=INST,
            qc_date=d_manual_only,
            evaluation_cutoff=f"{d_manual_only}T10:00:00+08:00",
            batch_role="supplemental",
            is_official_batch=False,
            case_snapshots=[
                {
                    "patient_id": "MAN01",
                    "visit_id": "MAN-V01",
                    "patient_name": "纯手动患者",
                    "department": "心血管内科",
                    "attending_doctor": "张明医生",
                    "qc_execution_status": "completed",
                    "confirmed_issue_count": 0,
                    "rectified_issue_count": 1,
                }
            ],
            issue_snapshots=[],
        )

        with TestClient(app) as client:
            ov_default = client.get("/api/v1/qc/running/overview", params={"source_id": SRC}).json()["data"]
            assert ov_default["qc_date"] == d_official
            assert ov_default["has_official_daily_batch"] is True

            ov_manual_day = client.get(
                "/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": d_manual_only}
            ).json()["data"]
            assert ov_manual_day["has_official_daily_batch"] is False
            assert ov_manual_day["official_batch"] is None
    finally:
        engine.dispose()


def test_t16_t17_partial_failed_batch_per_case_and_single_rule_recheck_preserves_other_open_rules(monkeypatch):
    """T16 混合批量部分失败逐例落账；T17 单规则复查只更新本次规则，不清除未复查开放问题。"""
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        qc_date = "2026-12-30"
        cutoff = f"{qc_date}T00:00:00+08:00"
        m_a = _make_case_meta(pid="MIX_A", vid="MIX-VA", name="混批患者A", qc_date=qc_date)
        m_b = _make_case_meta(pid="MIX_B", vid="MIX-VB", name="混批患者B", qc_date=qc_date)
        _bind_roster(app, {qc_date: [m_a, m_b]})

        # 基准日：MIX_A 有 R1+R2 两个 S02 问题；MIX_B 有 R1 一个 S02 问题
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"mix-official-{qc_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            data_cutoff_time=cutoff,
            trigger_mode="scheduled",
            batch_job_id=f"mix-batch-{qc_date}",
            evaluated_rule_ids=[RULES_3[0][0], RULES_3[1][0]],
            frozen_cases=[m_a, m_b],
            items=[
                _make_item(inst=INST, pid="MIX_A", vid="MIX-VA", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="A缺R1"),
                _make_item(inst=INST, pid="MIX_A", vid="MIX-VA", rule_id=RULES_3[1][0], rule_name=RULES_3[1][1], source_doc=RULES_3[1][2], state="S02", conclusion="A缺R2"),
                _make_item(inst=INST, pid="MIX_B", vid="MIX-VB", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="B缺R1"),
                _make_item(inst=INST, pid="MIX_B", vid="MIX-VB", rule_id=RULES_3[1][0], rule_name=RULES_3[1][1], source_doc=RULES_3[1][2], state="S01", conclusion="B合R2"),
            ],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        # 单次手动复查仅传 rule_ids=[R1]，同时复查 MIX_A（成功解决 R1）与 MIX_B（执行超时失败）
        async def _eval_mixed(case, *args, **kwargs):
            ref = getattr(case, "ref", None)
            vid = (
                getattr(ref, "visit_id", None)
                or getattr(case, "visit_id", None)
                or (case.get("visit_id") if isinstance(case, dict) else "")
            )
            if vid == "MIX-VB":
                raise RuntimeError("synthetic partial batch timeout on MIX_B")
            return [
                _make_item(
                    inst=INST,
                    pid="MIX_A",
                    vid="MIX-VA",
                    rule_id=RULES_3[0][0],
                    rule_name=RULES_3[0][1],
                    source_doc=RULES_3[0][2],
                    state="S01",
                    conclusion="A的R1已整改",
                )
            ]

        monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_mixed)
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "t16-t17-mixed-single-rule",
                    "record_refs": [
                        {"institute_id": INST, "patient_id": "MIX_A", "visit_id": "MIX-VA"},
                        {"institute_id": INST, "patient_id": "MIX_B", "visit_id": "MIX-VB"},
                    ],
                    "rule_ids": [RULES_3[0][0]],
                    "evaluation_cutoff": f"{qc_date}T11:30:00+08:00",
                },
            )
            assert resp.status_code == 200
            body = resp.json()["data"]
            assert body["status"] == "partial_failed"
            assert body["completed_count"] == 1

            recs = {
                r["patient_id"]: r
                for r in client.get("/api/v1/qc/running/records", params={"source_id": SRC, "page_size": 50}).json()["data"]["items"]
            }
            # T16: MIX_A 成功更新，MIX_B 仅记录失败尝试不计完成
            assert recs["MIX_A"]["latest_valid_recheck"] is not None
            assert recs["MIX_A"]["latest_valid_recheck"]["status"] == "completed"
            assert recs["MIX_B"]["latest_valid_recheck"] is None
            assert recs["MIX_B"]["latest_recheck_attempt"]["status"] == "failed"

            # T17: MIX_A 仅复查 R1 -> R1 已整改，未复查的 R2 必须保持 open（当前有效复查仍剩 1 项未闭环）
            assert recs["MIX_A"]["latest_valid_recheck"]["current_issue_count"] == 1
            assert recs["MIX_A"]["latest_valid_recheck"]["rectified_issue_count"] == 1
            tr_a = client.get(
                "/api/v1/qc/running/records/MIX-VA/tracking",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "MIX_A"},
            ).json()["data"]
            by_rule = {t["rule_id"]: t["track_status"] for t in tr_a["tracks"]}
            assert by_rule[RULES_3[0][0]] == "rectified"
            assert by_rule[RULES_3[1][0]] in {"new", "persisting"}

            ov = client.get("/api/v1/qc/running/overview", params={"source_id": SRC}).json()["data"]
            assert ov["latest_recheck_summary"]["completed_cases"] == 1
            assert ov["latest_recheck_summary"]["failed_cases"] == 1
    finally:
        engine.dispose()


def test_t18_t19_t20_attempt_lookup_non_first_shard_and_071_with_real_material_snapshot(
    monkeypatch, tmp_path: Path
):
    """T18 历史尝试严格走 get_batch_job_attempt；T19 根任务+非首片分片定位结果与原文（且同日错配分片 422 拒绝）；
    T20 无批任务完整结果时 071 冻结事实 + 合法原文快照独立展示。
    """
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        monkeypatch.setattr(cms, "storage_root", lambda: tmp_path)
        monkeypatch.setattr(cms, "source_binding", lambda identity: "isolated-r3-shard-binding")

        d_shard = "2026-12-26"
        d_071 = "2026-12-27"
        m1 = _make_case_meta(pid="SH01", vid="SH-V01", name="首片患者", qc_date=d_shard)
        m2 = _make_case_meta(pid="SH02", vid="SH-V02", name="次片患者", qc_date=d_shard)
        m3 = _make_case_meta(pid="F071", vid="F071-V01", name="零七一患者", qc_date=d_071)
        _bind_roster(app, {d_shard: [m1, m2], d_071: [m3]})

        parent_id = "parent-job-1226"
        shard1_id = "shard-1-1226"
        shard2_id = "shard-2-1226"

        # 登记 D1 正式批次（根任务为 parent_id，包含两个子分片）
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"shard-official-{d_shard}",
            source_id=SRC,
            institute_id=INST,
            qc_date=d_shard,
            evaluation_cutoff=f"{d_shard}T00:00:00+08:00",
            data_cutoff_time=f"{d_shard}T00:00:00+08:00",
            trigger_mode="scheduled",
            batch_job_id=parent_id,
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m1, m2],
            items=[
                _make_item(inst=INST, pid="SH01", vid="SH-V01", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S01", conclusion="071首片"),
                _make_item(inst=INST, pid="SH02", vid="SH-V02", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="071次片"),
            ],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        # 登记 D2（T20）：仅 071 冻结事实，无 custom_qc_batch_jobs 记录，但存在真实 case_material_snapshot
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"f071-official-{d_071}",
            source_id=SRC,
            institute_id=INST,
            qc_date=d_071,
            evaluation_cutoff=f"{d_071}T00:00:00+08:00",
            data_cutoff_time=f"{d_071}T00:00:00+08:00",
            trigger_mode="scheduled",
            batch_job_id="batch-only-071-1227",
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m3],
            items=[
                _make_item(inst=INST, pid="F071", vid="F071-V01", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="071独立缺陷"),
            ],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        # 真实持久化原文快照：SH02 挂在根任务 parent_id（检验 material_job_lineage 血缘解析 T19）；F071 挂在 batch-only-071-1227（T20）
        cms.persist(
            parent_id,
            {
                "identity": [INST, "SH02", "SH-V02"],
                "binding": "isolated-r3-shard-binding",
                "protocol": cms.PROTOCOL,
                "body": "【T19 根任务绑定原文】次片患者 2026-12-26 冻结入院记录。",
            },
        )
        cms.persist(
            "batch-only-071-1227",
            {
                "identity": [INST, "F071", "F071-V01"],
                "binding": "isolated-r3-shard-binding",
                "protocol": cms.PROTOCOL,
                "body": "【T20 071独立原文】患者 2026-12-27 冻结原文快照。",
            },
        )

        # 构造只读批任务替身：验证绝不调用 get_batch_job（防重试替换 T18），严格走 get_batch_job_attempt
        src_snap = {"id": "legacy_pg", "binding": ""}
        parent_filters = {
            "record_refs": [
                {"institute_id": INST, "patient_id": "SH01", "visit_id": "SH-V01"},
                {"institute_id": INST, "patient_id": "SH02", "visit_id": "SH-V02"},
            ],
            "clinical_source": src_snap,
        }
        shard1_filters = {
            "parent_job_id": parent_id,
            "record_refs": [{"institute_id": INST, "patient_id": "SH01", "visit_id": "SH-V01"}],
            "clinical_source": src_snap,
        }
        shard2_filters = {
            "parent_job_id": parent_id,
            "record_refs": [{"institute_id": INST, "patient_id": "SH02", "visit_id": "SH-V02"}],
            "clinical_source": src_snap,
        }
        jobs_map: dict[str, dict[str, Any]] = {
            parent_id: {
                "id": parent_id,
                "job_kind": "parent",
                "parent_job_id": None,
                "created_by": "u-qcmgr",
                "child_job_ids": [shard1_id, shard2_id],
                "child_job_ids_json": json.dumps([shard1_id, shard2_id]),
                "filters": parent_filters,
                "filters_json": json.dumps(parent_filters, ensure_ascii=False),
            },
            shard1_id: {
                "id": shard1_id,
                "job_kind": "child",
                "parent_job_id": parent_id,
                "created_by": "u-qcmgr",
                "filters": shard1_filters,
                "filters_json": json.dumps(shard1_filters, ensure_ascii=False),
            },
            shard2_id: {
                "id": shard2_id,
                "job_kind": "child",
                "parent_job_id": parent_id,
                "created_by": "u-qcmgr",
                "filters": shard2_filters,
                "filters_json": json.dumps(shard2_filters, ensure_ascii=False),
            },
        }
        call_counters = {"get_batch_job": 0, "get_batch_job_attempt": 0}

        class _StrictAttemptWorkspace:
            def get_batch_job(self, *args, **kwargs):
                call_counters["get_batch_job"] += 1
                raise AssertionError("T18 VIOLATION: 严禁调用 get_batch_job 防止后续重试替换历史尝试")

            def get_batch_job_attempt(self, job_id: str, created_by=None):
                call_counters["get_batch_job_attempt"] += 1
                return jobs_map.get(job_id)

            def get_batch_job_luxian_0609_record_result(self, *, job, ref, projection_key=None):
                jid = job.get("id") if isinstance(job, dict) else ""
                if jid == shard2_id and ref.visit_id == "SH-V02":
                    return {
                        "state": "ready",
                        "reason_code": "ok",
                        "job_id": shard2_id,
                        "completed_at": f"{d_shard}T02:10:00+08:00",
                        "items": [
                            _make_item(
                                inst=INST,
                                pid="SH02",
                                vid="SH-V02",
                                rule_id=RULES_3[0][0],
                                rule_name=RULES_3[0][1],
                                source_doc=RULES_3[0][2],
                                state="S02",
                                conclusion="T18/T19 非首片历史原始尝试完整结果",
                            )
                        ],
                    }
                return None

        monkeypatch.setattr(snapshot_reader, "_default_workspace_service", lambda: _StrictAttemptWorkspace())

        with TestClient(app) as client:
            # T18 + T19：查次片患者 SH02，自动由 parent_id 定位到 shard-2 完整结果 + 解析 parent_id 原文快照
            r19_res = client.get(
                "/api/v1/qc/running/records/SH-V02/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SH02", "qc_date": d_shard},
            )
            assert r19_res.status_code == 200
            d19_res = r19_res.json()["data"]
            assert call_counters["get_batch_job"] == 0
            assert call_counters["get_batch_job_attempt"] > 0
            assert d19_res["snapshot_mode"] == "batch_job_saved"
            assert d19_res["job_id"] == shard2_id
            assert d19_res["root_job_id"] == parent_id
            assert d19_res["material_job_id"] == parent_id
            assert d19_res["has_document_snapshot"] is True
            assert "非首片历史原始尝试完整结果" in d19_res["items"][0]["conclusion"]

            r19_doc = client.get(
                "/api/v1/qc/running/records/SH-V02/snapshot-documents",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SH02", "qc_date": d_shard},
            )
            assert r19_doc.status_code == 200
            d19_doc = r19_doc.json()["data"]
            assert d19_doc["material_job_id"] == parent_id
            assert "T19 根任务绑定原文" in d19_doc["documents"][0]["content"]

            # 红队对抗场景（同日错配子分片）：查 SH01 却显式传入仅含 SH02 的 shard2_id -> 必须 HTTP 422 拒绝
            r19_wrong_shard = client.get(
                "/api/v1/qc/running/records/SH-V01/snapshot-result",
                params={
                    "source_id": SRC,
                    "institute_id": INST,
                    "patient_id": "SH01",
                    "qc_date": d_shard,
                    "job_id": shard2_id,
                },
            )
            assert r19_wrong_shard.status_code == 422

            # T20：071 冻结事实 + 合法原文快照独立展示
            r20_res = client.get(
                "/api/v1/qc/running/records/F071-V01/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "F071", "qc_date": d_071},
            )
            assert r20_res.status_code == 200
            d20_res = r20_res.json()["data"]
            assert d20_res["snapshot_mode"] == "frozen_daily_snapshot"
            assert d20_res["has_document_snapshot"] is True

            r20_doc = client.get(
                "/api/v1/qc/running/records/F071-V01/snapshot-documents",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "F071", "qc_date": d_071},
            )
            assert r20_doc.status_code == 200
            assert "T20 071独立原文" in r20_doc.json()["data"]["documents"][0]["content"]
    finally:
        engine.dispose()


def test_t21_manual_recheck_atomic_rollback_and_request_id_idempotency_isolation(monkeypatch):
    """T21：追踪/070/071 故障注入整事务回滚、request_id 幂等重放、跨用户隔离及同主体异负载 409 冲突。"""
    engine, factory, tracking, store, app, actor_box = _setup_isolated_app(monkeypatch)
    try:
        qc_date = "2026-12-30"
        cutoff = f"{qc_date}T00:00:00+08:00"
        m1 = _make_case_meta(pid="TX01", vid="TX-V01", name="事务患者1", doctor="张明医生", qc_date=qc_date)
        m2 = _make_case_meta(pid="TX02", vid="TX-V02", name="事务患者2", doctor="王岚医生", qc_date=qc_date)
        _bind_roster(app, {qc_date: [m1, m2]})

        with factory.begin() as sess:
            sess.add(
                SysUser(
                    id="u-doc-wl",
                    username="syn_doc_wl",
                    display_name="王岚医生",
                    institute_id=INST,
                    department="心血管内科",
                    role="doctor",
                    roles_json='["doctor"]',
                    is_active=True,
                )
            )
            sess.add_all(
                [
                    MedicalRecordFrontpage(
                        institute_id=INST,
                        patient_id="TX01",
                        visit_id="TX-V01",
                        discharge_dept_name="心血管内科",
                        attending_physician_sign="张明医生",
                    ),
                    MedicalRecordFrontpage(
                        institute_id=INST,
                        patient_id="TX02",
                        visit_id="TX-V02",
                        discharge_dept_name="心血管内科",
                        attending_physician_sign="王岚医生",
                    ),
                ]
            )

        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"tx-official-{qc_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            data_cutoff_time=cutoff,
            trigger_mode="scheduled",
            batch_job_id=f"tx-batch-{qc_date}",
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m1, m2],
            items=[
                _make_item(inst=INST, pid="TX01", vid="TX-V01", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="TX01缺陷"),
                _make_item(inst=INST, pid="TX02", vid="TX-V02", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="TX02缺陷"),
            ],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        async def _eval_ok(case, *args, **kwargs):
            pid = getattr(case, "patient_id", None) or (case.get("patient_id") if isinstance(case, dict) else "TX01")
            vid = getattr(case, "visit_id", None) or (case.get("visit_id") if isinstance(case, dict) else "TX-V01")
            return [
                _make_item(
                    inst=INST,
                    pid=pid,
                    vid=vid,
                    rule_id=RULES_3[0][0],
                    rule_name=RULES_3[0][1],
                    source_doc=RULES_3[0][2],
                    state="S01",
                    conclusion="复查合规",
                )
            ]

        monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_ok)

        body_tx1 = {
            "source_id": SRC,
            "record_refs": [{"institute_id": INST, "patient_id": "TX01", "visit_id": "TX-V01"}],
            "rule_ids": [RULES_3[0][0]],
            "evaluation_cutoff": f"{qc_date}T10:30:00+08:00",
        }

        with TestClient(app) as client:
            # 故障注入 A：070 upsert_daily_run 失败 -> 503 且追踪表未变更（TX01 仍开放）
            orig_upsert = tracking.upsert_daily_run
            monkeypatch.setattr(tracking, "upsert_daily_run", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("fault-070")))
            r_fault_a = client.post("/api/v1/qc/running/jobs/manual", json={**body_tx1, "request_id": "req-fault-a"})
            monkeypatch.setattr(tracking, "upsert_daily_run", orig_upsert)
            assert r_fault_a.status_code == 503
            tracks_after_a = tracking.list_case_tracks(source_id=SRC, institute_id=INST, patient_id="TX01", visit_id="TX-V01")
            assert tracks_after_a[0]["track_status"] in {"new", "persisting"}
            assert len([r for r in tracking.list_daily_runs(source_id=SRC, institute_id=INST) if r["trigger_mode"] == "manual"]) == 0

            # 故障注入 B：071 save_run_snapshots 失败 -> 503 且追踪 + 070 全部回滚
            orig_save_071 = store.save_run_snapshots
            monkeypatch.setattr(store, "save_run_snapshots", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("fault-071")))
            r_fault_b = client.post("/api/v1/qc/running/jobs/manual", json={**body_tx1, "request_id": "req-fault-b"})
            monkeypatch.setattr(store, "save_run_snapshots", orig_save_071)
            assert r_fault_b.status_code == 503
            tracks_after_b = tracking.list_case_tracks(source_id=SRC, institute_id=INST, patient_id="TX01", visit_id="TX-V01")
            assert tracks_after_b[0]["track_status"] in {"new", "persisting"}
            assert len([r for r in tracking.list_daily_runs(source_id=SRC, institute_id=INST) if r["trigger_mode"] == "manual"]) == 0

            # 医生 A（张明）提交 request_id="shared-req-001" -> 成功；同医生同负载重放 -> idempotent_replay=True
            actor_box["user"] = {
                "id": "u-doc-zm",
                "username": "syn_doc_zm",
                "display_name": "张明医生",
                "department": "心血管内科",
                "institute_id": INST,
                "role": "doctor",
                "roles": ["doctor"],
            }
            r_ok = client.post("/api/v1/qc/running/jobs/manual", json={**body_tx1, "request_id": "shared-req-001"})
            assert r_ok.status_code == 200
            d_ok = r_ok.json()["data"]
            assert d_ok["idempotent_replay"] is False

            r_rep = client.post("/api/v1/qc/running/jobs/manual", json={**body_tx1, "request_id": "shared-req-001"})
            assert r_rep.status_code == 200
            assert r_rep.json()["data"]["idempotent_replay"] is True
            assert r_rep.json()["data"]["run_key"] == d_ok["run_key"]

            # 同医生复用同一 request_id 但改换负载（不同 cutoff/rule）-> HTTP 409 冲突
            r_conflict = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={**body_tx1, "evaluation_cutoff": f"{qc_date}T12:00:00+08:00", "request_id": "shared-req-001"},
            )
            assert r_conflict.status_code == 409

            # 红队跨用户隔离：医生 B（王岚）使用相同 request_id="shared-req-001" 查自己患者 TX02 -> 绝不重放医生 A 的 TX01
            actor_box["user"] = {
                "id": "u-doc-wl",
                "username": "syn_doc_wl",
                "display_name": "王岚医生",
                "department": "心血管内科",
                "institute_id": INST,
                "role": "doctor",
                "roles": ["doctor"],
            }
            r_doc_b = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "shared-req-001",
                    "record_refs": [{"institute_id": INST, "patient_id": "TX02", "visit_id": "TX-V02"}],
                    "rule_ids": [RULES_3[0][0]],
                    "evaluation_cutoff": f"{qc_date}T10:30:00+08:00",
                },
            )
            assert r_doc_b.status_code == 200
            d_doc_b = r_doc_b.json()["data"]
            assert d_doc_b["idempotent_replay"] is False
            assert d_doc_b["run_key"] != d_ok["run_key"]
            assert "TX01" not in json.dumps(d_doc_b, ensure_ascii=False)
    finally:
        engine.dispose()


def test_t22_cross_patient_institute_source_and_unauthorized_historical_access_denied(monkeypatch):
    """T22：跨患者、跨科室、跨机构、跨来源与未授权历史访问全部拒绝。"""
    engine, factory, app, actor_box = _build_8day_18case_fixture(monkeypatch)
    monkeypatch.setattr(clinical_connection, "configured", lambda: False)
    try:
        with factory.begin() as sess:
            sess.add(
                MedicalRecordFrontpage(
                    institute_id=INST,
                    patient_id="SIM001",
                    visit_id="SIM-V001",
                    discharge_dept_name="心血管内科",
                    attending_physician_sign="张明医生",
                )
            )
        with TestClient(app) as client:
            # 1. 普通医生跨患者访问 SIM002 历史结果与历史原文 -> 403/404 拒绝
            actor_box["user"] = {
                "id": "u-doc-zm",
                "username": "syn_doc_zm",
                "display_name": "张明医生",
                "department": "心血管内科",
                "institute_id": INST,
                "role": "doctor",
                "roles": ["doctor"],
            }
            for ep in ("snapshot-result", "snapshot-documents", "tracking"):
                r = client.get(
                    f"/api/v1/qc/running/records/SIM-V002/{ep}",
                    params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM002", "qc_date": "2026-12-26"},
                )
                assert r.status_code in {403, 404}, f"Doctor cross-patient {ep} must be denied, got {r.status_code}"

            # 2. 科主任跨科室访问普通外科病例（SIM002 属普通外科）-> 403 拒绝
            actor_box["user"] = {
                "id": "u-director",
                "username": "syn_director",
                "display_name": "心内科主任",
                "department": "心血管内科",
                "institute_id": INST,
                "role": "dept_director",
                "roles": ["dept_director"],
            }
            r_dir_cross = client.get(
                "/api/v1/qc/running/records/SIM-V002/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM002", "qc_date": "2026-12-26"},
            )
            assert r_dir_cross.status_code in {403, 404}

            # 3. 跨机构访问（质控主管属 SYN_HOSP_01，企图传 OTHER_HOSP）-> 403 拒绝
            actor_box["user"] = {
                "id": "u-qcmgr",
                "username": "syn_qcmgr",
                "institute_id": INST,
                "role": "qc_manager",
                "roles": ["qc_manager"],
            }
            r_inst_cross = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": "OTHER_HOSP_99", "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert r_inst_cross.status_code in {403, 404}

            # 4. 跨来源（显式查询另一临床数据源 other_source_cdm -> 严禁泄露 independent_cdm 历史数据）
            monkeypatch.setattr(
                workspace_router,
                "resolve_request_clinical_source_id",
                lambda _req, explicit=None: explicit or SRC,
            )
            r_src_mismatch = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": "other_source_cdm", "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert r_src_mismatch.status_code in {403, 404, 422} or (
                r_src_mismatch.status_code == 200
                and r_src_mismatch.json()["data"]["snapshot_available"] is False
                and r_src_mismatch.json()["data"]["items"] == []
            )
    finally:
        engine.dispose()


def test_t23_official_and_high_trial_queue_strict_isolation(monkeypatch):
    """T23：正式（VERIFIED / is_trial=False）与 HIGH 试评（is_trial=True）批次与统计严格隔离。"""
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        qc_date = "2026-12-30"
        cutoff = f"{qc_date}T00:00:00+08:00"
        m_official = _make_case_meta(pid="OFF01", vid="OFF-V01", name="正式患者", qc_date=qc_date, trial=False)
        m_trial = _make_case_meta(pid="TRIAL01", vid="TRIAL-V01", name="试评患者", qc_date=qc_date, trial=True)
        _bind_roster(app, {qc_date: [m_official, m_trial]})

        # 正式批次（无问题）
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"iso-official-{qc_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            data_cutoff_time=cutoff,
            trigger_mode="scheduled",
            batch_job_id=f"batch-iso-official-{qc_date}",
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m_official],
            items=[_make_item(inst=INST, pid="OFF01", vid="OFF-V01", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S01", conclusion="正式合规")],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )
        # 试评批次（is_trial=True，带 1 个 S02 缺陷）
        trial_run = tracking.upsert_daily_run(
            run_key=f"iso-trial-{qc_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            data_cutoff_time=cutoff,
            trigger_mode="scheduled",
            batch_job_id=f"batch-iso-trial-{qc_date}",
            task_status="completed",
            is_trial=True,
            counts={"enrolled_cases": 1, "confirmed_issue_cases": 1},
            summary_payload={"batch_role": "official", "is_trial": True},
        )
        store.save_run_snapshots(
            run_id=trial_run["id"],
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            batch_role="official",
            is_official_batch=True,
            case_snapshots=[
                {
                    "patient_id": "TRIAL01",
                    "visit_id": "TRIAL-V01",
                    "patient_name": "试评患者",
                    "roster_status": "HIGH",
                    "verified_inpatient": False,
                    "is_trial": True,
                    "department": "心血管内科",
                    "attending_doctor": "张明医生",
                    "qc_execution_status": "completed",
                    "confirmed_issue_count": 1,
                }
            ],
            issue_snapshots=[],
        )

        with TestClient(app) as client:
            ov = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": qc_date}).json()["data"]
            dash = client.get("/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC, "qc_date": qc_date}).json()["data"]
            assert ov["official_batch"]["batch_job_id"] == f"batch-iso-official-{qc_date}"
            assert ov["counts"]["confirmed_issue_cases"] == 0
            assert dash["overview"]["confirmed_issue_cases"] == 0
            assert dash["overview"]["confirmed_issue_total"] == 0
    finally:
        engine.dispose()


def test_t24_explicit_historical_date_lookup_beyond_60_newer_runs(monkeypatch):
    """T24：追加 >60 次新任务后，按显式历史日期查询仍精确定位该日合法正式批次（不受 limit=60 截断）。"""
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        old_date = "2026-10-01"
        old_cut = f"{old_date}T00:00:00+08:00"
        m_old = _make_case_meta(pid="OLD001", vid="OLD-V001", name="远期历史患者", admission_at="2026-09-25T09:00:00+08:00", qc_date=old_date)
        _bind_roster(app, {old_date: [m_old]})

        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"hist-official-{old_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=old_date,
            evaluation_cutoff=old_cut,
            data_cutoff_time=old_cut,
            trigger_mode="scheduled",
            batch_job_id=f"batch-hist-{old_date}",
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m_old],
            items=[_make_item(inst=INST, pid="OLD001", vid="OLD-V001", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="远期历史缺陷")],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        # 追加 65 次更新的批次记录（远超默认 60 条窗口）
        base_new = datetime(2026, 10, 5, tzinfo=timezone(timedelta(hours=8))).date()
        for idx in range(65):
            nd = (base_new + timedelta(days=idx)).isoformat()
            ncut = f"{nd}T00:00:00+08:00"
            tracking.upsert_daily_run(
                run_key=f"newer-run-{idx:03d}-{nd}",
                source_id=SRC,
                institute_id=INST,
                qc_date=nd,
                evaluation_cutoff=ncut,
                data_cutoff_time=ncut,
                trigger_mode="scheduled",
                batch_job_id=f"batch-newer-{idx:03d}",
                task_status="completed",
                is_trial=False,
                counts={"enrolled_cases": 1, "confirmed_issue_cases": 0},
                summary_payload={"batch_role": "official"},
            )

        with TestClient(app) as client:
            ov = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": old_date}).json()["data"]
            recs = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": old_date}).json()["data"]
            ss = client.get(
                "/api/v1/qc/running/records/OLD-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "OLD001", "qc_date": old_date},
            ).json()["data"]
            tasks = client.get(
                "/api/v1/qc/running/tasks",
                params={"source_id": SRC, "start_date": old_date, "end_date": old_date},
            ).json()["data"]

            assert ov["has_official_daily_batch"] is True
            assert ov["official_batch"]["batch_job_id"] == f"batch-hist-{old_date}"
            assert ov["counts"]["confirmed_issue_cases"] == 1
            assert len(recs["items"]) == 1 and recs["items"][0]["patient_id"] == "OLD001"
            assert ss["snapshot_available"] is True and ss["job_id"] == f"batch-hist-{old_date}"
            assert any(t["batch_job_id"] == f"batch-hist-{old_date}" for t in tasks["items"])
    finally:
        engine.dispose()


# =============================================================================
# 第四组：三角色（质控主管 / 科主任 / 临床医生）10 项跨页面口径一致性验证
# =============================================================================


def test_three_role_ten_surface_cross_page_consistency(monkeypatch, tmp_path: Path):
    """在同组 8 日 18 例合成病例上，校验 qc_manager / dept_director / doctor 三角色
    在 10 项页面接口（概览/列表/结果/病历原文/追踪/任务记录/统计看板/下钻/Excel导出/手动复查反馈）口径 100% 一致。
    """
    engine, factory, app, actor_box = _build_8day_18case_fixture(monkeypatch)
    monkeypatch.setattr(clinical_connection, "configured", lambda: False)
    try:
        app.state.running_qc_llm_client = object()
        app.state.running_qc_analytics_snapshot_store = app.state.running_qc_snapshot_store
        monkeypatch.setattr(cms, "storage_root", lambda: tmp_path)
        monkeypatch.setattr(cms, "source_binding", lambda identity: "isolated-r3-3role-binding")

        # 为 SIM001 真实持久化 2026-12-30 冻结原文快照，供三角色验证第 4 项“病历原文”一致性
        cms.persist(
            "sim-batch-2026-12-30",
            {
                "identity": [INST, "SIM001", "SIM-V001"],
                "binding": "isolated-r3-3role-binding",
                "protocol": cms.PROTOCOL,
                "body": "【三角色一致性冻结原文】SIM001 2026-12-30 病历快照正文。",
            },
        )
        # 授权张明医生名下 3 份心内科病例（SIM001, SIM007, SIM013）
        with factory.begin() as sess:
            for pid, vid in [("SIM001", "SIM-V001"), ("SIM007", "SIM-V007"), ("SIM013", "SIM-V013")]:
                sess.add(
                    MedicalRecordFrontpage(
                        institute_id=INST,
                        patient_id=pid,
                        visit_id=vid,
                        discharge_dept_name="心血管内科",
                        attending_physician_sign="张明医生",
                    )
                )

        role_configs = [
            (
                "qc_manager",
                {
                    "id": "u-qcmgr",
                    "username": "syn_qcmgr",
                    "display_name": "质控主管",
                    "institute_id": INST,
                    "role": "qc_manager",
                    "roles": ["qc_manager"],
                },
            ),
            (
                "dept_director",
                {
                    "id": "u-director",
                    "username": "syn_director",
                    "display_name": "心内科主任",
                    "department": "心血管内科",
                    "institute_id": INST,
                    "role": "dept_director",
                    "roles": ["dept_director"],
                },
            ),
            (
                "doctor",
                {
                    "id": "u-doc-zm",
                    "username": "syn_doc_zm",
                    "display_name": "张明医生",
                    "department": "心血管内科",
                    "institute_id": INST,
                    "role": "doctor",
                    "roles": ["doctor"],
                },
            ),
        ]

        with TestClient(app) as client:
            for role_name, user_dict in role_configs:
                actor_box["user"] = user_dict
                qc_date = "2026-12-30"

                # 1. 概览（/overview）
                ov = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": qc_date}).json()["data"]
                # 2. 病例列表（/records）
                recs = client.get(
                    "/api/v1/qc/running/records",
                    params={"source_id": SRC, "qc_date": qc_date, "page_size": 50},
                ).json()["data"]["items"]
                official_recs = [r for r in recs if not r.get("is_trial")]
                issue_recs = [r for r in official_recs if int(r.get("current_issue_count") or 0) > 0]

                # 3. 结果（/snapshot-result）
                ss_res = client.get(
                    "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                    params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": qc_date},
                ).json()["data"]
                # 4. 冻结病历原文（/snapshot-documents）
                ss_doc = client.get(
                    "/api/v1/qc/running/records/SIM-V001/snapshot-documents",
                    params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": qc_date},
                ).json()["data"]
                # 5. 追踪（/tracking）
                tr = client.get(
                    "/api/v1/qc/running/records/SIM-V001/tracking",
                    params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": qc_date},
                ).json()["data"]
                # 6. 任务记录（/tasks）
                tasks = client.get("/api/v1/qc/running/tasks", params={"source_id": SRC}).json()["data"]
                # 7. 统计分析看板（/analytics/dashboard）
                dash = client.get(
                    "/api/v1/qc/running/analytics/dashboard",
                    params={"source_id": SRC, "qc_date": qc_date},
                ).json()["data"]
                # 8. 统计下钻明细（/analytics/drilldown）
                dd = client.get(
                    "/api/v1/qc/running/analytics/drilldown",
                    params={"source_id": SRC, "qc_date": qc_date, "issue_state": "open"},
                ).json()["data"]
                # 9. Excel 导出（/analytics/export）
                xls = client.get(
                    "/api/v1/qc/running/analytics/export",
                    params={"source_id": SRC, "qc_date": qc_date},
                )
                assert xls.status_code == 200
                wb = load_workbook(BytesIO(xls.content))
                summary_sheet = wb[wb.sheetnames[0]]
                sheet_kv = {row[0]: row[1] for row in summary_sheet.iter_rows(min_row=2, values_only=True) if row[0]}

                # 核心跨页口径核对：列表问题病历数 == 看板问题病历数 == 下钻去重患者数 == Excel 汇总问题病历数
                expected_issue_cases = dash["overview"]["confirmed_issue_cases"]
                expected_issue_total = dash["overview"]["confirmed_issue_total"]
                assert len(issue_recs) == expected_issue_cases, f"[{role_name}] records vs dashboard issue_cases mismatch"
                assert dd["patient_count"] == expected_issue_cases, f"[{role_name}] drilldown vs dashboard patient_count mismatch"
                assert dd["total"] == expected_issue_total, f"[{role_name}] drilldown vs dashboard issue_total mismatch"
                assert sheet_kv["存在确定问题病历数"] == expected_issue_cases, f"[{role_name}] Excel vs dashboard mismatch"
                assert sheet_kv["确定问题总数（锚点日存量）"] == expected_issue_total
                assert ov["counts"]["rectified_issues"] == dash["overview"]["today_rectified_issues"]
                assert ov["has_official_daily_batch"] is True
                assert any(t["batch_job_id"] == "sim-batch-2026-12-30" for t in tasks["items"])

                # 原文与结果角色投影核对
                assert ss_res["has_document_snapshot"] is True
                assert ss_doc["source_view"] == "historical_snapshot"
                assert "三角色一致性冻结原文" in ss_doc["documents"][0]["content"]
                assert tr["summary"]["current_open"] == 1
                if role_name == "doctor":
                    # 普通医生仅见本人授权病例、结果仅见 S02
                    assert {r["patient_id"] for r in official_recs} <= {"SIM001", "SIM007", "SIM013"}
                    assert [it["business_status_code"] for it in ss_res["items"]] == ["S02"]
                elif role_name == "dept_director":
                    # 科主任仅见心血管内科病例
                    assert all(r["department"] == "心血管内科" for r in official_recs)

            # 10. 手动复查反馈一致性（以质控主管执行一次 SIM001 复查，核对接口返回与三角色 overview/records 一致）
            actor_box["user"] = role_configs[0][1]

            async def _eval_feedback(*args, **kwargs):
                return [
                    _make_item(
                        inst=INST,
                        pid="SIM001",
                        vid="SIM-V001",
                        rule_id="LX0609-03-01-05",
                        rule_name="会诊意见的具体处置",
                        source_doc="请会诊执行记录",
                        state="S01",
                        conclusion="三角色一致性手复合规",
                    )
                ]

            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_feedback)
            r_fb = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "three-role-feedback-001",
                    "record_refs": [{"institute_id": INST, "patient_id": "SIM001", "visit_id": "SIM-V001"}],
                    "rule_ids": ["LX0609-03-01-05"],
                    "evaluation_cutoff": "2026-12-30T16:00:00+08:00",
                },
            )
            assert r_fb.status_code == 200
            fb_job_id = r_fb.json()["data"]["job_id"]
            for _role_name, user_dict in role_configs:
                actor_box["user"] = user_dict
                ov_after = client.get("/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": "2026-12-30"}).json()["data"]
                recs_after = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": "2026-12-30", "page_size": 50}).json()["data"]["items"]
                sim1_row = next(r for r in recs_after if r["patient_id"] == "SIM001")
                assert sim1_row["latest_valid_recheck"]["job_id"] == fb_job_id
                assert sim1_row["latest_valid_recheck"]["current_issue_count"] == 0
                assert ov_after["latest_recheck_summary"]["completed_cases"] == 1
    finally:
        engine.dispose()


def test_r4_p0_concurrent_manual_recheck_atomic_idempotency_and_long_request_id(monkeypatch, tmp_path: Path):
    """R4-P0：并发同 request_id 异负载绝不覆盖 070/071 并返回 409；长 request_id 响应与落库 run_id 一致。"""
    import concurrent.futures
    import threading
    import sqlalchemy as sa
    from sqlalchemy.orm import sessionmaker
    from app.services.running_qc_tracking import build_running_qc_tracking_tables
    from app.services.running_qc_analytics_store import build_running_qc_analytics_snapshot_tables

    db_file = tmp_path / "r4_concurrency.sqlite"
    engine = sa.create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    md_track, _, _ = build_running_qc_tracking_tables()
    md_track.create_all(engine)
    md_snap, _, _ = build_running_qc_analytics_snapshot_tables()
    md_snap.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(connection, "SessionLocal", factory)
    monkeypatch.setattr(doctor_case_scope, "SessionLocal", factory)
    monkeypatch.setattr(clinical_connection, "configured", lambda: False)
    monkeypatch.setattr(workspace_router, "resolve_request_clinical_source_id", lambda *a, **kw: SRC)
    monkeypatch.setattr(analytics_router, "resolve_request_clinical_source_id", lambda *a, **kw: SRC)
    monkeypatch.setattr(workspace_router, "_session_factory", lambda: factory)
    monkeypatch.setattr(analytics_router, "_session_factory", lambda: factory)

    tracking = RunningQCTrackingService(factory)
    store = RunningQCAnalyticsSnapshotStore(factory)
    actor_box: dict[str, Any] = {
        "user": {
            "id": "u-qcmgr",
            "username": "syn_qcmgr",
            "institute_id": INST,
            "roles": ["qc_manager"],
            "role": "qc_manager",
        }
    }
    app = _make_app(factory, tracking, store, actor_box)
    app.state.running_qc_analytics_snapshot_store = store
    app.state.daily_qc_store = ScheduleStore(factory)
    app.state.running_qc_llm_client = object()

    try:
        qc_date = "2026-12-30"
        cutoff = f"{qc_date}T00:00:00+08:00"
        m1 = _make_case_meta(pid="SIM001", vid="SIM-V001", name="并发患者1", qc_date=qc_date)
        m7 = _make_case_meta(pid="SIM007", vid="SIM-V007", name="并发患者7", qc_date=qc_date)
        m13 = _make_case_meta(pid="SIM013", vid="SIM-V013", name="长编号患者13", qc_date=qc_date)
        _bind_roster(app, {qc_date: [m1, m7, m13]})

        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"r4-p0-base-{qc_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            data_cutoff_time=cutoff,
            trigger_mode="scheduled",
            batch_job_id="sim-batch-2026-12-30",
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m1, m7, m13],
            items=[
                _make_item(inst=INST, pid="SIM001", vid="SIM-V001", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="缺陷1"),
                _make_item(inst=INST, pid="SIM007", vid="SIM-V007", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="缺陷7"),
                _make_item(inst=INST, pid="SIM013", vid="SIM-V013", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="缺陷13"),
            ],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        async def _eval_ok(case, *args, **kwargs):
            ref = getattr(case, "ref", None)
            pid = getattr(ref, "patient_id", "SIM001")
            vid = getattr(ref, "visit_id", "SIM-V001")
            return [
                _make_item(
                    inst=INST,
                    pid=pid,
                    vid=vid,
                    rule_id=RULES_3[0][0],
                    rule_name=RULES_3[0][1],
                    source_doc=RULES_3[0][2],
                    state="S01",
                    conclusion="合规",
                )
            ]

        monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_ok)

        seen, release = threading.Event(), threading.Event()
        original_get = tracking.get_daily_run_by_run_key

        def _barrier(*args, **kw):
            val = original_get(*args, **kw)
            if kw.get("session") is not None and val is None and not seen.is_set():
                seen.set()
                assert release.wait(timeout=15)
            return val

        monkeypatch.setattr(tracking, "get_daily_run_by_run_key", _barrier)

        with TestClient(app) as client:
            def _post(pid: str, vid: str, req_id: str):
                return client.post(
                    "/api/v1/qc/running/jobs/manual",
                    json={
                        "source_id": SRC,
                        "request_id": req_id,
                        "record_refs": [{"institute_id": INST, "patient_id": pid, "visit_id": vid}],
                        "rule_ids": [RULES_3[0][0]],
                        "evaluation_cutoff": cutoff,
                    },
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fut_b = pool.submit(_post, "SIM007", "SIM-V007", "race-01")
                try:
                    assert seen.wait(timeout=10)
                    r_a = _post("SIM001", "SIM-V001", "race-01")
                finally:
                    release.set()
                r_b = fut_b.result(timeout=15)

            assert r_a.status_code == 200
            run_a_id = r_a.json()["data"]["run_id"]
            assert r_b.status_code == 409

            # 校验 070 与 071 账本仍严格保留 SIM001，绝未被 SIM007 覆盖
            manual_runs = tracking.list_daily_runs(source_id=SRC, trigger_mode="manual")
            race_run = next(r for r in manual_runs if r["id"] == run_a_id)
            assert [c["patient_id"] for c in race_run["summary"]["case_snapshots"]] == ["SIM001"]
            assert [
                c["patient_id"]
                for c in store.list_case_snapshots(run_ids=[run_a_id], source_id=SRC, institute_id=INST)
            ] == ["SIM001"]

            # 同负载重放仍返回 200 idempotent_replay=True
            r_replay = _post("SIM001", "SIM-V001", "race-01")
            assert r_replay.status_code == 200
            assert r_replay.json()["data"]["idempotent_replay"] is True
            assert r_replay.json()["data"]["run_id"] == run_a_id

            # 长 request_id（128 字符）：响应 run_id 与 070/071 run_id 完全一致
            long_req_id = "a" * 128
            r_long = _post("SIM013", "SIM-V013", long_req_id)
            assert r_long.status_code == 200
            long_run_id = r_long.json()["data"]["run_id"]
            manual_runs_after = tracking.list_daily_runs(source_id=SRC, trigger_mode="manual")
            long_run = next((r for r in manual_runs_after if r["id"] == long_run_id), None)
            assert long_run is not None
            assert [c["patient_id"] for c in long_run["summary"]["case_snapshots"]] == ["SIM013"]
            assert [
                c["patient_id"]
                for c in store.list_case_snapshots(run_ids=[long_run_id], source_id=SRC, institute_id=INST)
            ] == ["SIM013"]
    finally:
        engine.dispose()


def test_r4_p1_historical_recheck_immutable_and_trial_failure_isolated(monkeypatch):
    """R4-P1 + 非阻断1：历史复查结论不随同日后续重跑或次日变化而漂移；试评失败不触发正式重试失败提示。"""
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        qc_date = "2026-12-30"
        cutoff = f"{qc_date}T00:00:00+08:00"
        m1 = _make_case_meta(pid="SIM001", vid="SIM-V001", name="复查冻结患者", qc_date=qc_date)
        _bind_roster(app, {qc_date: [m1]})

        base_item = _make_item(
            inst=INST,
            pid="SIM001",
            vid="SIM-V001",
            rule_id=RULES_3[0][0],
            rule_name=RULES_3[0][1],
            source_doc=RULES_3[0][2],
            state="S02",
            conclusion="原定时存在缺陷",
        )
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"r4-changes-first-{qc_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            data_cutoff_time=cutoff,
            trigger_mode="scheduled",
            batch_job_id="sim-batch-2026-12-30",
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m1],
            items=[base_item],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        async def _eval_still_non_compliant(*args, **kwargs):
            return [dict(base_item)]

        monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_still_non_compliant)

        with TestClient(app) as client:
            # 1. 手动复查仍判定未闭环 1 项
            r_man = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "record_refs": [{"institute_id": INST, "patient_id": "SIM001", "visit_id": "SIM-V001"}],
                    "rule_ids": [RULES_3[0][0]],
                    "evaluation_cutoff": cutoff,
                },
            )
            assert r_man.status_code == 200
            man_job_id = r_man.json()["data"]["job_id"]

            # 2. 同日后续定时重跑将该患者判为合规（frozen issues 变为 0）
            ok_item = _make_item(
                inst=INST,
                pid="SIM001",
                vid="SIM-V001",
                rule_id=RULES_3[0][0],
                rule_name=RULES_3[0][1],
                source_doc=RULES_3[0][2],
                state="S01",
                conclusion="后续重跑合规",
            )
            pipe.sync_running_batch_to_tracking_and_analytics(
                factory,
                run_key=f"r4-changes-second-{qc_date}",
                source_id=SRC,
                institute_id=INST,
                qc_date=qc_date,
                evaluation_cutoff=cutoff,
                data_cutoff_time=cutoff,
                trigger_mode="scheduled",
                batch_job_id="second",
                evaluated_rule_ids=[RULES_3[0][0]],
                frozen_cases=[m1],
                items=[ok_item],
                failed_records=[],
                tracking_service=tracking,
                snapshot_store=store,
            )

            # 3. 追加一条隔离试评定时失败（is_trial=True）
            tracking.upsert_daily_run(
                run_key="isolated-trial-fail",
                source_id=SRC,
                institute_id=INST,
                qc_date=qc_date,
                evaluation_cutoff=cutoff,
                trigger_mode="scheduled",
                batch_job_id="trial-only",
                task_status="failed",
                is_trial=True,
                counts={},
                summary_payload={},
            )

            ov_same_day = client.get(
                "/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": qc_date}
            ).json()["data"]
            assert ov_same_day["official_batch"]["batch_job_id"] == "second"
            assert ov_same_day["has_failed_scheduled_retry"] is False

            row_same_day = next(
                r
                for r in client.get(
                    "/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": qc_date, "page_size": 50}
                ).json()["data"]["items"]
                if r["patient_id"] == "SIM001"
            )
            assert row_same_day["current_issue_count"] == 0
            assert row_same_day["latest_valid_recheck"]["job_id"] == man_job_id
            assert row_same_day["latest_valid_recheck"]["current_issue_count"] == 1
            assert row_same_day["latest_valid_recheck"]["rectified_issue_count"] == 0
            assert row_same_day["current_tracking_status"]["current_issue_count"] == 0
            assert row_same_day["current_tracking_status"]["rectified_issue_count"] == 1

            # 4. 新增次日批次后历史回看 12-30，历史复查结论与当日查询 100% 一致
            tracking.upsert_daily_run(
                run_key="tomorrow-formal",
                source_id=SRC,
                institute_id=INST,
                qc_date="2026-12-31",
                evaluation_cutoff="2026-12-31T00:00:00+08:00",
                trigger_mode="scheduled",
                batch_job_id="nextday",
                task_status="completed",
                is_trial=False,
                counts={},
                summary_payload={},
            )
            row_hist = next(
                r
                for r in client.get(
                    "/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": qc_date, "page_size": 50}
                ).json()["data"]["items"]
                if r["patient_id"] == "SIM001"
            )
            assert row_hist["latest_valid_recheck"]["current_issue_count"] == 1
            assert row_hist["latest_valid_recheck"]["rectified_issue_count"] == 0
    finally:
        engine.dispose()


def test_r4_p1_official_batch_selection_immune_to_65_manual_runs(monkeypatch):
    """R4-P1：同日追加 65 次手动复查后，默认首页、显式日期、统计分析与任务记录仍一致选中正式日批。"""
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        qc_date = "2026-12-30"
        cutoff = f"{qc_date}T00:00:00+08:00"
        m1 = _make_case_meta(pid="WIN01", vid="WIN-V01", name="窗口患者1", qc_date=qc_date)
        m2 = _make_case_meta(pid="WIN02", vid="WIN-V02", name="窗口患者2", qc_date=qc_date)
        _bind_roster(app, {qc_date: [m1, m2]})

        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"win-official-{qc_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            data_cutoff_time=cutoff,
            trigger_mode="scheduled",
            batch_job_id="sim-batch-2026-12-30",
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m1, m2],
            items=[
                _make_item(inst=INST, pid="WIN01", vid="WIN-V01", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="窗口缺陷"),
                _make_item(inst=INST, pid="WIN02", vid="WIN-V02", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S01", conclusion="合规"),
            ],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        # 追加 65 次同日手动复查（超过旧 60 条窗口）
        for idx in range(65):
            tracking.upsert_daily_run(
                run_key=f"manual-flood-{idx}",
                source_id=SRC,
                institute_id=INST,
                qc_date=qc_date,
                evaluation_cutoff=cutoff,
                trigger_mode="manual",
                batch_job_id=f"later-{idx}",
                task_status="completed",
                is_trial=False,
                counts={},
                summary_payload={"batch_role": "supplemental"},
            )

        with TestClient(app) as client:
            ov_default = client.get("/api/v1/qc/running/overview", params={"source_id": SRC}).json()["data"]
            ov_explicit = client.get(
                "/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": qc_date}
            ).json()["data"]
            dash = client.get(
                "/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC}
            ).json()["data"]
            tasks = client.get("/api/v1/qc/running/tasks", params={"source_id": SRC}).json()["data"]

            assert ov_default["has_official_daily_batch"] is True
            assert ov_explicit["has_official_daily_batch"] is True
            assert ov_default["official_batch"]["batch_job_id"] == "sim-batch-2026-12-30"
            assert ov_explicit["official_batch"]["batch_job_id"] == "sim-batch-2026-12-30"
            assert ov_default["counts"]["confirmed_issue_cases"] == 1
            assert ov_explicit["counts"]["confirmed_issue_cases"] == 1
            assert dash["overview"]["confirmed_issue_cases"] == 1
            assert any(
                t["batch_job_id"] == "sim-batch-2026-12-30" and t["included_in_official_stats"] is True
                for t in tasks["items"]
            )
    finally:
        engine.dispose()


def test_r4_p1_scheduled_leaf_shards_failed_doc_and_degraded_notice(monkeypatch, tmp_path: Path):
    """R4-P1 + 非阻断2/3：真实全院定时 leaf 分片非首片可回看、错片与篡改分片拒绝、失败病例原文快照独立可用、损坏结果降级带明确提示。"""
    engine, factory, tracking, store, app, actor_box = _setup_isolated_app(monkeypatch)
    try:
        monkeypatch.setattr(cms, "storage_root", lambda: tmp_path)
        monkeypatch.setattr(cms, "source_binding", lambda identity: "isolated-r4-shard-binding")

        qc_date = "2026-12-30"
        cutoff = f"{qc_date}T00:00:00+08:00"
        m1 = _make_case_meta(pid="SIM001", vid="SIM-V001", name="首片患者1", doctor="张明医生", qc_date=qc_date)
        m2 = _make_case_meta(pid="SIM002", vid="SIM-V002", name="次片患者2", doctor="张明医生", qc_date=qc_date)
        m16 = _make_case_meta(pid="SIM016", vid="SIM-V016", name="失败患者16", doctor="张明医生", qc_date=qc_date)
        _bind_roster(app, {qc_date: [m1, m2, m16]})

        root_id = "sim-batch-2026-12-30"
        child_id = "sim-batch-2026-12-30-sub"

        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"r4-shard-official-{qc_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            data_cutoff_time=cutoff,
            trigger_mode="scheduled",
            batch_job_id=root_id,
            evaluated_rule_ids=[RULES_3[0][0]],
            frozen_cases=[m1, m2, m16],
            items=[
                _make_item(inst=INST, pid="SIM001", vid="SIM-V001", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="首片缺陷"),
                _make_item(inst=INST, pid="SIM002", vid="SIM-V002", rule_id=RULES_3[0][0], rule_name=RULES_3[0][1], source_doc=RULES_3[0][2], state="S02", conclusion="次片缺陷"),
            ],
            failed_records=[{"institute_id": INST, "patient_id": "SIM016", "visit_id": "SIM-V016", "error": "timeout"}],
            tracking_service=tracking,
            snapshot_store=store,
        )

        # 持久化原文快照（含首片、次片及执行失败的 SIM016）
        for pid, vid, body in (
            ("SIM001", "SIM-V001", "R4合成原文1"),
            ("SIM002", "SIM-V002", "R4合成原文2"),
            ("SIM016", "SIM-V016", "R4失败病例仍已保存的冻结原文16"),
        ):
            cms.persist(
                root_id,
                {
                    "identity": [INST, pid, vid],
                    "binding": "isolated-r4-shard-binding",
                    "protocol": cms.PROTOCOL,
                    "body": body,
                },
            )

        official_run = {
            "batch_job_id": root_id,
            "summary": {
                "shards": {
                    "shard_group_id": "group1",
                    "shard_total": 2,
                    "shard_job_ids": [root_id, child_id],
                }
            },
        }

        def _make_leaf_shard(idx: int, jid: str, pid: str, vid: str, parent: Optional[str] = None, created_by: str = "u-qcmgr"):
            return {
                "id": jid,
                "job_kind": "leaf",
                "scope": "running",
                "created_by": created_by,
                "parent_job_id": parent,
                "child_job_ids": [] if idx else [child_id],
                "filters": {
                    "record_refs": [{"institute_id": INST, "patient_id": pid, "visit_id": vid}],
                    "daily_schedule": {
                        "root_job_id": root_id,
                        "shard_index": idx,
                        "shard_total": 2,
                        "trigger_mode": "scheduled",
                        "source_id": SRC,
                        "qc_date": qc_date,
                    },
                    "clinical_source": {"id": "legacy_pg", "binding": ""},
                },
            }

        class _LeafShardWorkspace:
            def __init__(self, *, broken_canonical: bool = False, tamper_owner: bool = False):
                self._broken = broken_canonical
                self._tamper = tamper_owner

            def get_batch_job_attempt(self, job_id: str, **kwargs):
                jobs = {
                    root_id: _make_leaf_shard(0, root_id, "SIM001", "SIM-V001", None),
                    child_id: _make_leaf_shard(
                        1,
                        child_id,
                        "SIM002",
                        "SIM-V002",
                        root_id,
                        created_by="evil-other" if self._tamper else "u-qcmgr",
                    ),
                }
                return jobs.get(job_id)

            def get_batch_job_luxian_0609_record_result(self, *, job, ref, projection_key=None):
                if self._broken:
                    return {
                        "state": "technical_error",
                        "job_id": job["id"],
                        "reason_code": "canonical_result_envelope_invalid",
                        "items": [],
                    }
                return None

        ws = _LeafShardWorkspace()
        # 1. 首片与次片全部按真实分片血缘解析，错片继续 422 拒绝
        r1_none = snapshot_reader.resolve_historical_job_lineage(
            official_run=official_run, case_row={"latest_job_id": root_id}, identity=(INST, "SIM001", "SIM-V001"), requested_job_id=None, workspace=ws
        )
        assert (r1_none.target_shard_job_id, r1_none.material_job_id) == (root_id, root_id)

        with pytest.raises(snapshot_reader.SnapshotBatchMismatchError):
            snapshot_reader.resolve_historical_job_lineage(
                official_run=official_run, case_row={"latest_job_id": root_id}, identity=(INST, "SIM001", "SIM-V001"), requested_job_id=child_id, workspace=ws
            )

        for req_jid in (None, root_id, child_id):
            r2 = snapshot_reader.resolve_historical_job_lineage(
                official_run=official_run, case_row={"latest_job_id": root_id}, identity=(INST, "SIM002", "SIM-V002"), requested_job_id=req_jid, workspace=ws
            )
            assert (r2.target_shard_job_id, r2.material_job_id) == (child_id, root_id)

        # 篡改次片 created_by -> 严格拒绝
        with pytest.raises(snapshot_reader.SnapshotReadError):
            snapshot_reader.resolve_historical_job_lineage(
                official_run=official_run,
                case_row={"latest_job_id": root_id},
                identity=(INST, "SIM002", "SIM-V002"),
                requested_job_id=child_id,
                workspace=_LeafShardWorkspace(tamper_owner=True),
            )

        # 2. 失败病例 SIM016 独立核验原文快照（has_document_snapshot=True）且 /snapshot-documents 可读
        monkeypatch.setattr(workspace_router, "_workspace_service", lambda *a, **k: _LeafShardWorkspace(broken_canonical=True))
        with TestClient(app) as client:
            r16_res = client.get(
                "/api/v1/qc/running/records/SIM-V016/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM016", "qc_date": qc_date},
            )
            assert r16_res.status_code == 200
            d16 = r16_res.json()["data"]
            assert d16["snapshot_available"] is False
            assert d16["qc_execution_status"] == "failed"
            assert d16["has_document_snapshot"] is True
            assert d16["document_snapshot_notice"] is None

            r16_doc = client.get(
                "/api/v1/qc/running/records/SIM-V016/snapshot-documents",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM016", "qc_date": qc_date},
            )
            assert r16_doc.status_code == 200
            assert "R4失败病例仍已保存的冻结原文16" in r16_doc.json()["data"]["documents"][0]["content"]

            # 3. 完整结果损坏降级至 071 冻结日报事实时带明确提示（质控主管见原因码，受限医生脱敏）
            r1_mgr = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": qc_date},
            ).json()["data"]
            assert r1_mgr["snapshot_available"] is True
            assert r1_mgr["snapshot_mode"] == "frozen_daily_snapshot"
            assert r1_mgr["result_degraded"] is True
            assert r1_mgr["degraded_reason"] == "canonical_result_envelope_invalid"
            assert "已降级展示" in (r1_mgr["snapshot_notice"] or "")

            with factory.begin() as ses:
                ses.add(
                    MedicalRecordFrontpage(
                        institute_id=INST,
                        patient_id="SIM001",
                        visit_id="SIM-V001",
                        discharge_dept_name="心血管内科",
                        attending_physician_sign="张明医生",
                    )
                )
            actor_box["user"] = {
                "id": "u-doc-zm",
                "username": "syn_doc_zm",
                "email": "zhang@hospital.local",
                "role": "doctor",
                "roles": ["doctor"],
                "department": "心血管内科",
                "display_name": "张明医生",
                "institute_id": INST,
            }
            r1_doc_resp = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": qc_date},
            )
            assert r1_doc_resp.status_code == 200
            r1_doc_role = r1_doc_resp.json()["data"]
            assert r1_doc_role["result_degraded"] is True
            assert r1_doc_role["degraded_reason"] is None
            assert "canonical_result_envelope_invalid" not in (r1_doc_role["snapshot_notice"] or "")
            assert "已降级展示" in (r1_doc_role["snapshot_notice"] or "")
    finally:
        engine.dispose()
