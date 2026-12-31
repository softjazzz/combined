"""MEDQC-RUNNING-QC-FEEDBACK-01 定向后端回归测试（纯隔离合成数据，零真实模型调用）。

覆盖范围：
1. running_qc_workspace.py 手动复查按权威状态区分失败、部分完成、成功、含拦截及全部拒绝，
   保留 status / accepted_count / completed_count / rejected_count 及幂等重放语义；
   同一病例先超时 0/1 再成功 1/1，核验提示、070/071 台账、追踪与正式统计。
2. 看板、下钻与 Excel 日报统计口径：
   - completed_cases / should_qc_cases（14/16 = 87.50%）
   - confirmed_issue_cases / effective_evaluated_cases（6/15 = 40.00%）
   - 分母为零返回 None 且 Excel 显示“不可计算”
   - 试评（is_trial=True）与手动复查（trigger_mode="manual"）绝不混入正式统计
   - 区分连续检出质控日数（consecutive_days=4）与距首次发现天数（age_days=3），以 12/27 至 12/30 验证。
"""

from __future__ import annotations

from datetime import date, timedelta
from io import BytesIO
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.routers import running_qc_workspace as workspace_router
from app.services import running_qc_scheduled_pipeline as pipe
from tests.unit.test_running_qc_analytics_7day import INST, SRC
from tests.unit.test_running_qc_r3_architecture_consistency import (
    RULES_3,
    _bind_roster,
    _make_case_meta,
    _make_item,
    _setup_isolated_app,
)


def test_manual_recheck_authoritative_status_messages_timeout_then_success(monkeypatch):
    """同一病例先超时 0/1（含幂等重放）再成功 1/1，并覆盖部分完成、含拦截与全部拒绝。"""
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        qc_date = "2026-12-30"
        cutoff = f"{qc_date}T00:00:00+08:00"
        m1 = _make_case_meta(pid="FB001", vid="FB-V001", name="反馈患者1", qc_date=qc_date)
        m2 = _make_case_meta(pid="FB002", vid="FB-V002", name="反馈患者2", qc_date=qc_date)
        m_out = {
            **_make_case_meta(pid="FB099", vid="FB-V099", name="已出院患者", qc_date=qc_date),
            "roster_status": "OUT",
            "verified_inpatient": False,
        }
        _bind_roster(app, {qc_date: [m1, m2, m_out]})

        # 建立当日正式凌晨批次：FB001 与 FB002 各存在 1 项 S02 问题
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"fb-official-{qc_date}",
            source_id=SRC,
            institute_id=INST,
            qc_date=qc_date,
            evaluation_cutoff=cutoff,
            data_cutoff_time=cutoff,
            trigger_mode="scheduled",
            batch_job_id="fb-official-batch-1230",
            evaluated_rule_ids=[RULES_3[2][0]],
            frozen_cases=[m1, m2],
            items=[
                _make_item(
                    inst=INST,
                    pid="FB001",
                    vid="FB-V001",
                    rule_id=RULES_3[2][0],
                    rule_name=RULES_3[2][1],
                    source_doc=RULES_3[2][2],
                    state="S02",
                    conclusion="会诊处置不具体",
                ),
                _make_item(
                    inst=INST,
                    pid="FB002",
                    vid="FB-V002",
                    rule_id=RULES_3[2][0],
                    rule_name=RULES_3[2][1],
                    source_doc=RULES_3[2][2],
                    state="S02",
                    conclusion="会诊意见未记录落实",
                ),
            ],
            failed_records=[],
            tracking_service=tracking,
            snapshot_store=store,
        )

        # ---- 1. 同一病例 FB001 先超时失败 0/1 ----
        async def _eval_timeout(*args, **kwargs):
            raise TimeoutError("synthetic timeout on FB-V001")

        monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_timeout)

        with TestClient(app) as client:
            r_fail = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "fb-req-timeout-001",
                    "record_refs": [{"institute_id": INST, "patient_id": "FB001", "visit_id": "FB-V001"}],
                    "rule_ids": [RULES_3[2][0]],
                    "evaluation_cutoff": cutoff,
                },
            )
            assert r_fail.status_code == 200
            fail_body = r_fail.json()
            fail_data = fail_body["data"]
            assert fail_data["status"] == "failed"
            assert fail_data["accepted_count"] == 1
            assert fail_data["completed_count"] == 0
            assert fail_data["rejected_count"] == 0
            assert fail_data["error_count"] == 1
            assert fail_data["idempotent_replay"] is False
            assert "执行失败" in fail_data["message"]
            assert "0/1" in fail_data["message"]
            assert "执行完成" not in fail_data["message"]
            assert "成功" not in fail_data["message"]
            assert fail_body["message"] == fail_data["message"]

            # 1a. 同 request_id 幂等重放失败结果：绝不改报“重放成功”或“执行完成”
            r_fail_replay = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "fb-req-timeout-001",
                    "record_refs": [{"institute_id": INST, "patient_id": "FB001", "visit_id": "FB-V001"}],
                    "rule_ids": [RULES_3[2][0]],
                    "evaluation_cutoff": cutoff,
                },
            )
            assert r_fail_replay.status_code == 200
            fail_replay_body = r_fail_replay.json()
            fail_replay_data = fail_replay_body["data"]
            assert fail_replay_data["idempotent_replay"] is True
            assert fail_replay_data["status"] == "failed"
            assert fail_replay_data["completed_count"] == 0
            assert fail_replay_data["accepted_count"] == 1
            assert "幂等重放" in fail_replay_data["message"]
            assert "执行失败" in fail_replay_data["message"]
            assert "执行完成" not in fail_replay_data["message"]
            assert "成功" not in fail_replay_data["message"]
            assert fail_replay_body["message"] == fail_replay_data["message"]

            # 1b. 失败后核验台账、追踪、工作台与正式统计均未被破坏
            manual_runs_after_fail = tracking.list_daily_runs(source_id=SRC, trigger_mode="manual")
            assert len(manual_runs_after_fail) == 1
            assert manual_runs_after_fail[0]["task_status"] == "failed"

            tr_after_fail = client.get(
                "/api/v1/qc/running/records/FB-V001/tracking",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "FB001", "qc_date": qc_date},
            ).json()["data"]
            assert tr_after_fail["summary"]["current_open"] == 1
            assert tr_after_fail["tracks"][0]["status"] == "new"

            ov_after_fail = client.get("/api/v1/qc/running/overview", params={"source_id": SRC}).json()["data"]
            assert ov_after_fail["official_batch"]["batch_job_id"] == "fb-official-batch-1230"
            assert ov_after_fail["counts"]["confirmed_issue_cases"] == 2
            assert ov_after_fail["latest_recheck_summary"]["failed_cases"] == 1
            assert ov_after_fail["latest_recheck_summary"]["completed_cases"] == 0

            recs_after_fail = {
                r["patient_id"]: r
                for r in client.get("/api/v1/qc/running/records", params={"source_id": SRC}).json()["data"]["items"]
            }
            assert recs_after_fail["FB001"]["current_issue_count"] == 1
            assert recs_after_fail["FB001"]["latest_valid_recheck"] is None
            assert recs_after_fail["FB001"]["latest_recheck_attempt"]["status"] == "failed"

            dash_after_fail = client.get(
                "/api/v1/qc/running/analytics/dashboard",
                params={"source_id": SRC, "qc_date": qc_date},
            ).json()["data"]
            assert dash_after_fail["overview"]["confirmed_issue_cases"] == 2
            assert dash_after_fail["overview"]["today_rectified_issues"] == 0

            # ---- 2. 同一病例 FB001 再次复查成功 1/1 ----
            async def _eval_ok(case, *args, **kwargs):
                ref = getattr(case, "ref", None)
                pid = getattr(ref, "patient_id", "FB001")
                vid = getattr(ref, "visit_id", "FB-V001")
                return [
                    _make_item(
                        inst=INST,
                        pid=pid,
                        vid=vid,
                        rule_id=RULES_3[2][0],
                        rule_name=RULES_3[2][1],
                        source_doc=RULES_3[2][2],
                        state="S01",
                        conclusion="已补充完整会诊处置记录",
                    )
                ]

            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_ok)

            r_ok = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "fb-req-success-002",
                    "record_refs": [{"institute_id": INST, "patient_id": "FB001", "visit_id": "FB-V001"}],
                    "rule_ids": [RULES_3[2][0]],
                    "evaluation_cutoff": cutoff,
                },
            )
            assert r_ok.status_code == 200
            ok_body = r_ok.json()
            ok_data = ok_body["data"]
            assert ok_data["status"] == "completed"
            assert ok_data["accepted_count"] == 1
            assert ok_data["completed_count"] == 1
            assert ok_data["rejected_count"] == 0
            assert ok_data["error_count"] == 0
            assert ok_data["idempotent_replay"] is False
            assert ok_data["message"] == "手动运行病历质控执行完成（1/1 例完成）"
            assert ok_body["message"] == ok_data["message"]

            # 2a. 成功后核验台账、追踪、工作台与正式统计隔离
            manual_runs_after_ok = tracking.list_daily_runs(source_id=SRC, trigger_mode="manual")
            assert len(manual_runs_after_ok) == 2
            assert {r["task_status"] for r in manual_runs_after_ok} == {"failed", "completed"}

            tr_after_ok = client.get(
                "/api/v1/qc/running/records/FB-V001/tracking",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "FB001", "qc_date": qc_date},
            ).json()["data"]
            assert tr_after_ok["summary"]["current_open"] == 0
            assert tr_after_ok["summary"]["rectified_count"] == 1

            recs_after_ok = {
                r["patient_id"]: r
                for r in client.get("/api/v1/qc/running/records", params={"source_id": SRC}).json()["data"]["items"]
            }
            assert recs_after_ok["FB001"]["current_issue_count"] == 1  # 当日正式批次冻结口径不变
            assert recs_after_ok["FB001"]["latest_valid_recheck"]["status"] == "completed"
            assert recs_after_ok["FB001"]["latest_valid_recheck"]["current_issue_count"] == 0
            assert recs_after_ok["FB001"]["latest_valid_recheck"]["rectified_issue_count"] == 1

            # 正式看板统计绝不混入手复结果
            dash_after_ok = client.get(
                "/api/v1/qc/running/analytics/dashboard",
                params={"source_id": SRC, "qc_date": qc_date},
            ).json()["data"]
            assert dash_after_ok["scope"]["official_run_id"] != ok_data["run_id"]
            assert dash_after_ok["overview"]["confirmed_issue_cases"] == 2
            assert dash_after_ok["overview"]["today_rectified_issues"] == 0

            # ---- 3. 部分完成（1 成功 + 1 超时 + 1 拦截）----
            async def _eval_partial(case, *args, **kwargs):
                ref = getattr(case, "ref", None)
                vid = getattr(ref, "visit_id", "")
                if vid == "FB-V002":
                    raise TimeoutError("synthetic timeout on FB-V002")
                return await _eval_ok(case, *args, **kwargs)

            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_partial)
            r_part = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "fb-req-partial-003",
                    "record_refs": [
                        {"institute_id": INST, "patient_id": "FB001", "visit_id": "FB-V001"},
                        {"institute_id": INST, "patient_id": "FB002", "visit_id": "FB-V002"},
                        {"institute_id": INST, "patient_id": "FB099", "visit_id": "FB-V099"},
                    ],
                    "rule_ids": [RULES_3[2][0]],
                    "evaluation_cutoff": cutoff,
                },
            )
            assert r_part.status_code == 200
            part_body = r_part.json()
            part_data = part_body["data"]
            assert part_data["status"] == "partial_failed"
            assert part_data["accepted_count"] == 2
            assert part_data["completed_count"] == 1
            assert part_data["rejected_count"] == 1
            assert part_data["error_count"] == 1
            assert "部分完成" in part_data["message"]
            assert "1/2" in part_data["message"]
            assert "1 例已拦截" in part_data["message"]
            assert "执行完成" not in part_data["message"]
            assert part_body["message"] == part_data["message"]

            # ---- 4. 可执行全部完成 + 含拦截 ----
            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_ok)
            r_ok_rej = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "fb-req-ok-rej-004",
                    "record_refs": [
                        {"institute_id": INST, "patient_id": "FB002", "visit_id": "FB-V002"},
                        {"institute_id": INST, "patient_id": "FB099", "visit_id": "FB-V099"},
                    ],
                    "rule_ids": [RULES_3[2][0]],
                    "evaluation_cutoff": cutoff,
                },
            )
            assert r_ok_rej.status_code == 200
            ok_rej_data = r_ok_rej.json()["data"]
            assert ok_rej_data["status"] == "completed"
            assert ok_rej_data["accepted_count"] == 1
            assert ok_rej_data["completed_count"] == 1
            assert ok_rej_data["rejected_count"] == 1
            assert "已完成可执行病历" in ok_rej_data["message"]
            assert "1 例已拦截" in ok_rej_data["message"]

            # ---- 5. 全部拒绝（仅选已出院病历 -> 422）----
            r_rej = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "request_id": "fb-req-all-rej-005",
                    "record_refs": [{"institute_id": INST, "patient_id": "FB099", "visit_id": "FB-V099"}],
                    "rule_ids": [RULES_3[2][0]],
                    "evaluation_cutoff": cutoff,
                },
            )
            assert r_rej.status_code == 422
            detail = r_rej.json()["detail"]
            assert detail["code"] == "running_qc_cases_blocked"
            assert "已拦截" in detail["message"]
    finally:
        engine.dispose()


def test_analytics_16_formal_rates_zero_denom_trial_manual_isolation_and_duration_days(monkeypatch):
    """核对 16 正式/14 完整/1 部分/1 失败/6 问题 -> 14/16 与 6/15；零分母不可计算；试评与手复隔离；12/27-12/30 连续检出 4 日与距首次发现 3 天。"""
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    try:
        start_day = date(2026, 12, 27)
        rule_id, rule_name, source_doc, _ = RULES_3[2]
        rule_ok_id, rule_ok_name, rule_ok_doc, _ = RULES_3[0]

        roster_by_date: dict[str, list[dict[str, Any]]] = {}

        # 构造 2026-12-27 至 2026-12-30 连续 4 天正式定时批次（16 正式 + 2 试评）
        for offset in range(4):
            cur_day = (start_day + timedelta(days=offset)).isoformat()
            cutoff = f"{cur_day}T00:00:00+08:00"
            metas: list[dict[str, Any]] = []
            items: list[dict[str, Any]] = []
            fails: list[dict[str, Any]] = []

            for i in range(1, 19):
                is_trial = i > 16
                meta = _make_case_meta(
                    pid=f"SIM{i:03}",
                    vid=f"SIM-V{i:03}",
                    name=f"模拟患者{i:02}",
                    qc_date=cur_day,
                    trial=is_trial,
                )
                metas.append(meta)

                # 第 16 例正式病历在 12-30 整例失败
                if i == 16 and cur_day == "2026-12-30":
                    fails.append({"institute_id": INST, "patient_id": "SIM016", "visit_id": "SIM-V016", "error": "timeout"})
                    continue

                # 第 15 例正式病历在 12-30 部分完成（一条规则失败，另一条检出 S02）
                if i == 15 and cur_day == "2026-12-30":
                    fails.append({"institute_id": INST, "patient_id": "SIM015", "visit_id": "SIM-V015", "error": "partial_rule_timeout"})
                    items.append(
                        _make_item(
                            inst=INST,
                            pid="SIM015",
                            vid="SIM-V015",
                            rule_id=rule_id,
                            rule_name=rule_name,
                            source_doc=source_doc,
                            state="S02",
                            conclusion="部分完成病例存在确定缺陷",
                        )
                    )
                    continue

                # SIM001 在 12/27~12/30 连续 4 天检出同一 S02 问题 -> consecutive_days=4, age_days=3
                # SIM002~SIM005 与 SIM015 在 12/30 存在 S02 -> 正式问题病历共 6 份（SIM001..005 + SIM015）
                # SIM017（试评）也存在 S02 -> 绝不得混入正式统计
                has_defect = (
                    i == 1
                    or (cur_day == "2026-12-30" and i in {2, 3, 4, 5, 17})
                )
                items.append(
                    _make_item(
                        inst=INST,
                        pid=f"SIM{i:03}",
                        vid=f"SIM-V{i:03}",
                        rule_id=rule_ok_id,
                        rule_name=rule_ok_name,
                        source_doc=rule_ok_doc,
                        state="S01",
                        conclusion="合规",
                    )
                )
                items.append(
                    _make_item(
                        inst=INST,
                        pid=f"SIM{i:03}",
                        vid=f"SIM-V{i:03}",
                        rule_id=rule_id,
                        rule_name=rule_name,
                        source_doc=source_doc,
                        state="S02" if has_defect else "S01",
                        conclusion="会诊处置不具体" if has_defect else "合规",
                    )
                )

            roster_by_date[cur_day] = metas
            pipe.sync_running_batch_to_tracking_and_analytics(
                factory,
                run_key=f"fb-sched-{cur_day}",
                source_id=SRC,
                institute_id=INST,
                qc_date=cur_day,
                evaluation_cutoff=cutoff,
                data_cutoff_time=cutoff,
                trigger_mode="scheduled",
                batch_job_id=f"fb-batch-{cur_day}",
                evaluated_rule_ids=[rule_ok_id, rule_id],
                frozen_cases=metas,
                items=items,
                failed_records=fails,
                tracking_service=tracking,
                snapshot_store=store,
            )

        # 追加 2026-12-30 一次手动复查（将 SIM001 复查为合规）-> 绝不得混入正式统计
        _bind_roster(app, roster_by_date)
        manual_run = tracking.upsert_daily_run(
            run_key=f"manual:{SRC}:{INST}:2026-12-30:u:u-qcmgr:req:fb-manual-iso",
            source_id=SRC,
            institute_id=INST,
            qc_date="2026-12-30",
            evaluation_cutoff="2026-12-30T10:00:00+08:00",
            trigger_mode="manual",
            batch_job_id="manual-running-iso",
            task_status="completed",
            is_trial=False,
            counts={"enrolled_cases": 1, "confirmed_issue_cases": 0, "rectified_issues": 1},
            summary_payload={"batch_role": "supplemental"},
        )
        store.save_run_snapshots(
            run_id=manual_run["id"],
            source_id=SRC,
            institute_id=INST,
            qc_date="2026-12-30",
            evaluation_cutoff="2026-12-30T10:00:00+08:00",
            batch_role="supplemental",
            is_official_batch=False,
            case_snapshots=[
                {
                    "patient_id": "SIM001",
                    "visit_id": "SIM-V001",
                    "patient_name": "模拟患者01",
                    "department": "心血管内科",
                    "attending_doctor": "张明医生",
                    "qc_execution_status": "completed",
                    "confirmed_issue_count": 0,
                    "rectified_issue_count": 1,
                    "is_trial": False,
                }
            ],
            issue_snapshots=[],
        )

        # 追加零分母日（2026-12-26：1 例正式病历整例失败，effective_evaluated_cases=0，reviewable_issues=0）
        zero_day = "2026-12-26"
        zero_meta = _make_case_meta(pid="ZERO01", vid="ZERO-V01", name="零分母患者", qc_date=zero_day)
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key=f"fb-sched-{zero_day}",
            source_id=SRC,
            institute_id=INST,
            qc_date=zero_day,
            evaluation_cutoff=f"{zero_day}T00:00:00+08:00",
            data_cutoff_time=f"{zero_day}T00:00:00+08:00",
            trigger_mode="scheduled",
            batch_job_id=f"fb-batch-{zero_day}",
            evaluated_rule_ids=[rule_id],
            frozen_cases=[zero_meta],
            items=[],
            failed_records=[{"institute_id": INST, "patient_id": "ZERO01", "visit_id": "ZERO-V01", "error": "timeout"}],
            tracking_service=tracking,
            snapshot_store=store,
        )

        with TestClient(app) as client:
            # 1. 看板核对：16 正式 / 14 完整 / 1 部分 / 1 失败 / 6 问题 -> 14/16 与 6/15
            dash = client.get(
                "/api/v1/qc/running/analytics/dashboard",
                params={"source_id": SRC, "qc_date": "2026-12-30", "cohort_mode": "formal"},
            ).json()["data"]
            ov = dash["overview"]
            assert ov["should_qc_cases"] == 16
            assert ov["completed_cases"] == 14
            assert ov["partial_completed_cases"] == 1
            assert ov["failed_cases"] == 1
            assert ov["effective_evaluated_cases"] == 15
            assert ov["qc_coverage_rate"] == 0.875  # 14 / 16
            assert ov["confirmed_issue_cases"] == 6
            assert ov["confirmed_issue_case_rate"] == 0.4  # 6 / 15
            assert dash["trial_isolation"]["formal_case_count"] == 16
            assert dash["trial_isolation"]["trial_case_count"] == 2
            assert "duration_metrics" in dash["metric_definitions"]

            # 2. 下钻核对：正式问题患者 6 例（不含 SIM017 试评），SIM001 连续检出=4、距首次发现=3
            dd = client.get(
                "/api/v1/qc/running/analytics/drilldown",
                params={"source_id": SRC, "qc_date": "2026-12-30", "cohort_mode": "formal", "issue_state": "open"},
            ).json()["data"]
            assert dd["patient_count"] == 6
            assert all(it["patient_id"] != "SIM017" for it in dd["items"])
            sim1_item = next(it for it in dd["items"] if it["patient_id"] == "SIM001")
            assert sim1_item["first_seen_date"] == "2026-12-27"
            assert sim1_item["consecutive_days"] == 4
            assert sim1_item["age_days"] == 3

            # 3. Excel 日报核对（12-30 正式统计）
            xls = client.get(
                "/api/v1/qc/running/analytics/export",
                params={"source_id": SRC, "qc_date": "2026-12-30", "cohort_mode": "formal"},
            )
            assert xls.status_code == 200
            wb = load_workbook(BytesIO(xls.content))
            ws1_map = {r[0]: r[1] for r in wb["全院汇总"].iter_rows(min_row=2, values_only=True) if r[0]}
            assert ws1_map["应质控病历数"] == 16
            assert ws1_map["已完成病历数"] == 14
            assert ws1_map["部分完成病历数"] == 1
            assert ws1_map["失败病历数"] == 1
            assert ws1_map["已有效质控病历数"] == 15
            assert ws1_map["质控覆盖率"] == "87.50%"
            assert ws1_map["存在确定问题病历数"] == 6
            assert ws1_map["确定问题病历占比"] == "40.00%"

            ws6 = wb["持续未整改明细"]
            ws6_headers = [cell.value for cell in ws6[1]]
            assert "连续检出质控日数" in ws6_headers
            assert "距首次发现天数" in ws6_headers
            assert "持续天数" not in ws6_headers
            idx_pid = ws6_headers.index("住院号")
            idx_first = ws6_headers.index("首次发现日期")
            idx_cons = ws6_headers.index("连续检出质控日数")
            idx_age = ws6_headers.index("距首次发现天数")
            ws6_rows = list(ws6.iter_rows(min_row=2, values_only=True))
            sim1_row = next(r for r in ws6_rows if r[idx_pid] == "SIM001")
            assert sim1_row[idx_first] == "2026-12-27"
            assert sim1_row[idx_cons] == 4
            assert sim1_row[idx_age] == 3

            # 4. 分母为零核对（2026-12-26：effective_evaluated_cases=0、reviewable_issues=0 -> None / "不可计算"）
            dash_zero = client.get(
                "/api/v1/qc/running/analytics/dashboard",
                params={"source_id": SRC, "qc_date": zero_day, "cohort_mode": "formal"},
            ).json()["data"]
            assert dash_zero["overview"]["effective_evaluated_cases"] == 0
            assert dash_zero["overview"]["confirmed_issue_case_rate"] is None
            assert dash_zero["overview"]["rectification_rate"] is None

            xls_zero = client.get(
                "/api/v1/qc/running/analytics/export",
                params={"source_id": SRC, "qc_date": zero_day, "cohort_mode": "formal"},
            )
            assert xls_zero.status_code == 200
            wb_zero = load_workbook(BytesIO(xls_zero.content))
            ws1_zero = {r[0]: r[1] for r in wb_zero["全院汇总"].iter_rows(min_row=2, values_only=True) if r[0]}
            assert ws1_zero["确定问题病历占比"] == "不可计算"
            assert ws1_zero["可复核整改率"] == "不可计算"
    finally:
        engine.dispose()


def test_manual_recheck_multigroup_replay_preserves_failure_counts(monkeypatch):
    """R2 永久回归：多组手动复查在受限与非受限视角下，重放必须保持权威失败计数与状态，最后再做 errors 脱敏。"""
    scenarios = [
        # (restricted, both_fail, expected_status, expected_completed, expected_error_count, expected_err_details)
        (False, False, "partial_failed", 1, 1, 1),
        (True, False, "partial_failed", 1, 1, 0),
        (True, True, "failed", 0, 2, 0),
    ]
    for restricted, both_fail, exp_status, exp_completed, exp_error_count, exp_err_details in scenarios:
        actor = {
            "id": "u-r2-review",
            "username": "syn_r2_review",
            "is_demo_account": restricted,
            "roles": ["admin"],
            "role": "admin",
            "demo_capabilities": {"full_business_access": True},
        }
        engine, _factory, _tracking, _store, app, _box = _setup_isolated_app(monkeypatch, user=actor)
        try:
            assert workspace_router.is_restricted_result_viewer(actor) is restricted
            qc_date = "2026-12-30"
            cutoff = f"{qc_date}T00:00:00+08:00"
            cases = [
                {
                    **_make_case_meta(pid=f"P{idx}", vid=f"V{idx}", name=f"R2模拟患者{idx}", qc_date=qc_date),
                    "institute_id": inst_id,
                }
                for idx, inst_id in enumerate([INST, "SYN_HOSP_02"])
            ]
            _bind_roster(app, {qc_date: cases})

            calls: list[str] = []

            async def _eval_case(case, *args, **kwargs):
                ref = case.ref
                calls.append(ref.visit_id)
                if both_fail or ref.visit_id == "V1":
                    raise TimeoutError(f"synthetic timeout on {ref.visit_id}")
                return [
                    _make_item(
                        inst=ref.institute_id,
                        pid=ref.patient_id,
                        vid=ref.visit_id,
                        rule_id=RULES_3[2][0],
                        rule_name=RULES_3[2][1],
                        source_doc=RULES_3[2][2],
                        state="S01",
                        conclusion="synthetic ok",
                    )
                ]

            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_case)

            payload = {
                "source_id": SRC,
                "request_id": f"r2-multigroup-{restricted}-{both_fail}",
                "record_refs": [
                    {k: c[k] for k in ("institute_id", "patient_id", "visit_id")}
                    for c in cases
                ],
                "rule_ids": [RULES_3[2][0]],
                "evaluation_cutoff": cutoff,
            }

            with TestClient(app) as client:
                # 首次执行
                r1 = client.post("/api/v1/qc/running/jobs/manual", json=payload)
                assert r1.status_code == 200
                b1 = r1.json()
                d1 = b1["data"]
                assert d1["status"] == exp_status
                assert d1["completed_count"] == exp_completed
                assert d1["accepted_count"] == 2
                assert d1["error_count"] == exp_error_count
                assert d1["rejected_count"] == 0
                assert d1["idempotent_replay"] is False
                assert len(d1.get("errors") or []) == exp_err_details
                assert calls == ["V0", "V1"]
                assert b1["message"] == d1["message"]
                assert f"{exp_completed}/2" in d1["message"]
                assert "执行完成" not in d1["message"]
                if exp_status == "failed":
                    assert "执行失败" in d1["message"]
                    assert "成功" not in d1["message"]
                else:
                    assert "部分完成" in d1["message"]

                # 同 request_id 幂等重放：严禁丢失失败计数、严禁重复执行
                r2 = client.post("/api/v1/qc/running/jobs/manual", json=payload)
                assert r2.status_code == 200
                b2 = r2.json()
                d2 = b2["data"]
                assert d2["status"] == exp_status
                assert d2["completed_count"] == exp_completed
                assert d2["accepted_count"] == 2
                assert d2["error_count"] == exp_error_count
                assert d2["rejected_count"] == 0
                assert d2["idempotent_replay"] is True
                assert len(d2.get("errors") or []) == exp_err_details
                assert calls == ["V0", "V1"]
                assert b2["message"] == d2["message"]
                assert "幂等重放" in d2["message"]
                assert f"{exp_completed}/2" in d2["message"]
                assert "执行完成" not in d2["message"]
                if exp_status == "failed":
                    assert "执行失败" in d2["message"]
                    assert "成功" not in d2["message"]
                else:
                    assert "部分完成" in d2["message"]
        finally:
            engine.dispose()


@pytest.mark.parametrize("retry_context", ["unchanged", "discharged", "without_id"])
def test_manual_recheck_partial_group_persistence_fault_and_retry(monkeypatch, retry_context):
    """R2 永久回归：多组落账中途异常后使用同 request_id 重试，不重复执行已落账组、保留失败计数，并保护正式批次与既有问题。"""
    for restricted in (False, True):
        actor = {
            "id": "u-r2-fault",
            "username": "syn_r2_fault",
            "is_demo_account": restricted,
            "roles": ["admin"],
            "role": "admin",
            "demo_capabilities": {"full_business_access": True},
        }
        engine, factory, tracking, store, app, _box = _setup_isolated_app(monkeypatch, user=actor)
        try:
            qc_date = "2026-12-30"
            cutoff = f"{qc_date}T00:00:00+08:00"
            cases = [
                {
                    **_make_case_meta(pid=f"P{idx}", vid=f"V{idx}", name=f"R2故障患者{idx}", qc_date=qc_date),
                    "institute_id": inst_id,
                }
                for idx, inst_id in enumerate([INST, "SYN_HOSP_02"])
            ]
            _bind_roster(app, {qc_date: cases})

            # 预置 INST 当日正式定时批次：P0/V0 存在 1 项确定缺陷，验证部分落账及重试均不破坏正式批次与既有问题
            pipe.sync_running_batch_to_tracking_and_analytics(
                factory,
                run_key=f"r2-official-{qc_date}-{restricted}",
                source_id=SRC,
                institute_id=INST,
                qc_date=qc_date,
                evaluation_cutoff=cutoff,
                data_cutoff_time=cutoff,
                trigger_mode="scheduled",
                batch_job_id=f"r2-official-batch-{restricted}",
                evaluated_rule_ids=[RULES_3[2][0]],
                frozen_cases=[cases[0]],
                items=[
                    _make_item(
                        inst=INST,
                        pid="P0",
                        vid="V0",
                        rule_id=RULES_3[2][0],
                        rule_name=RULES_3[2][1],
                        source_doc=RULES_3[2][2],
                        state="S02",
                        conclusion="既有会诊缺陷",
                    )
                ],
                failed_records=[],
                tracking_service=tracking,
                snapshot_store=store,
            )

            calls: list[str] = []

            async def _eval_case(case, *args, **kwargs):
                ref = case.ref
                calls.append(ref.visit_id)
                # 首次评估（V0）超时失败；后续评估（V1）成功
                if len(calls) == 1:
                    raise TimeoutError("synthetic timeout on V0")
                return [
                    _make_item(
                        inst=ref.institute_id,
                        pid=ref.patient_id,
                        vid=ref.visit_id,
                        rule_id=RULES_3[2][0],
                        rule_name=RULES_3[2][1],
                        source_doc=RULES_3[2][2],
                        state="S01",
                        conclusion="synthetic ok",
                    )
                ]

            monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _eval_case)

            orig_save = store.save_run_snapshots

            def _faulty_save(*args, **kwargs):
                if kwargs.get("institute_id") == "SYN_HOSP_02" and len(calls) == 2:
                    raise RuntimeError("synthetic rollback")
                return orig_save(*args, **kwargs)

            monkeypatch.setattr(store, "save_run_snapshots", _faulty_save)

            payload = {
                "source_id": SRC,
                "request_id": f"r2-partial-fault-{restricted}",
                "record_refs": [
                    {k: c[k] for k in ("institute_id", "patient_id", "visit_id")}
                    for c in cases
                ],
                "rule_ids": [RULES_3[2][0]],
                "evaluation_cutoff": cutoff,
            }

            if retry_context == "without_id":
                payload.pop("request_id")

            with TestClient(app) as client:
                # 第 1 次调用：组 1（V0 失败）落账成功，组 2（V1 成功）落账异常 -> 503 且如实提示部分分组已落账
                r1 = client.post("/api/v1/qc/running/jobs/manual", json=payload)
                assert r1.status_code == 503
                detail1 = str(r1.json().get("detail") or "")
                assert "部分分组已落账" in detail1
                assert "已落账 1 组" in detail1
                assert "已整体回滚" not in detail1
                if restricted:
                    assert "synthetic rollback" not in detail1
                assert calls == ["V0", "V1"]

                if retry_context == "without_id":
                    assert "安全重试" not in detail1 and "request_id" not in detail1
                    continue
                assert "当前分组" in detail1 and "其余分组落账失败" not in detail1
                assert "request_id" in detail1

                # 已落账病历出院后仍须核对权限和指纹，原失败不能被重新归类为拦截。
                if retry_context == "discharged":
                    cases[0].update(roster_status="OUT", verified_inpatient=False)

                    # 即使列表仍可见，单例归属失去证明时也不得复用旧结果或执行后续组。
                    reader = app.state.running_roster_reader

                    def _without_current_owner(source_id, ref=None, **kwargs):
                        snapshot = reader(source_id, ref, **kwargs)
                        if ref is not None and ref.visit_id == "V0":
                            snapshot["rows"] = []
                        return snapshot

                    with monkeypatch.context() as scope:
                        scope.setattr(app.state, "running_roster_reader", _without_current_owner)
                        denied = client.post("/api/v1/qc/running/jobs/manual", json=payload)
                        assert denied.status_code == 403
                        assert not denied.json().get("data")
                        assert calls == ["V0", "V1"]

                # 同 request_id 篡改载荷必须仍被 409 拒绝（已落账组指纹保护有效）
                r_conflict = client.post(
                    "/api/v1/qc/running/jobs/manual",
                    json={
                        **payload,
                        "record_refs": [payload["record_refs"][0]],
                    },
                )
                assert r_conflict.status_code == 409

                # 第 2 次调用（同 request_id 重试）：只补执行未落账的 V1，绝不重跑已落账的 V0，保留 1/2 partial_failed
                r2 = client.post("/api/v1/qc/running/jobs/manual", json=payload)
                assert r2.status_code == 200
                b2 = r2.json()
                d2 = b2["data"]
                assert calls == ["V0", "V1", "V1"]
                assert d2["status"] == "partial_failed"
                assert d2["completed_count"] == 1
                assert d2["accepted_count"] == 2
                assert d2["error_count"] == 1
                assert d2["rejected_count"] == 0
                assert d2["idempotent_replay"] is False
                assert len(d2.get("errors") or []) == (0 if restricted else 1)
                assert b2["message"] == d2["message"]
                assert "部分完成" in d2["message"]
                assert "1/2" in d2["message"]
                assert "执行完成" not in d2["message"]

                # 第 3 次调用（同 request_id 完整幂等重放）：零新执行，与第 2 次口径完全一致
                r3 = client.post("/api/v1/qc/running/jobs/manual", json=payload)
                assert r3.status_code == 200
                b3 = r3.json()
                d3 = b3["data"]
                assert calls == ["V0", "V1", "V1"]
                assert d3["status"] == "partial_failed"
                assert d3["completed_count"] == 1
                assert d3["accepted_count"] == 2
                assert d3["error_count"] == 1
                assert d3["rejected_count"] == 0
                assert d3["rejected_count"] == 0
                assert d3["idempotent_replay"] is True
                assert len(d3.get("errors") or []) == (0 if restricted else 1)
                assert b3["message"] == d3["message"]
                assert "幂等重放" in d3["message"]
                assert "部分完成" in d3["message"]
                assert "1/2" in d3["message"]

                # 核实正式批次与 P0/V0 既有缺陷未被破坏或覆盖
                tr = client.get(
                    "/api/v1/qc/running/records/V0/tracking",
                    params={"source_id": SRC, "institute_id": INST, "patient_id": "P0", "qc_date": qc_date},
                ).json()["data"]
                assert tr["summary"]["current_open"] == 1
                dash = client.get(
                    "/api/v1/qc/running/analytics/dashboard",
                    params={"source_id": SRC, "qc_date": qc_date},
                ).json()["data"]
                assert dash["overview"]["confirmed_issue_cases"] == 1
                assert dash["overview"]["today_rectified_issues"] == 0
        finally:
            engine.dispose()
