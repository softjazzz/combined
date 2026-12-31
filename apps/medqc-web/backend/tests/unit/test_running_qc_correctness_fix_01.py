"""运行病历质控第一批 5 项业务正确性整改永久回归（基于 8 日 18 例合成数据，零真实模型调用）。

覆盖 Codex 双角色走查发现的 4 项后端反例（P0-01/02/03、P1-04）及权限/Excel 对账边界：
1. P0-01：整例失败（SIM016）、部分失败（SIM015）、资料不足（SIM011）分离表达且绝不进入 clean 正常筛选；
   部分失败病例保留已确认有效缺陷；医生受限视角同样不被误导且不泄露内部工程原因码。
2. P0-02：单规则下钻（LX0609-03-01-05、心血管内科→赵阳医生→LX0609-01-01-02、多缺陷同住院去重、零命中规则）
   卡片/排名/趋势/下钻明细/8-Sheet Excel 100% 一致，禁止旧回退逻辑拿全规则计数污染单规则。
3. P0-03：同一质控日默认查询、显式选同日、翻页、刷新与统计日报的当日已整改数量完全一致（2 项，剔除往日 SIM006）。
4. P1-04：历史日期（2026-12-26）追踪按所选冻结批次返回当时状态（SIM001 当日 0 问题），后续变化分区单列；
   历史快照缺失时明确提示，严禁以最新结果冒充。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Any

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.database import connection
from app.database.models.cdm import MedicalRecordFrontpage
from app.routers import running_qc_analytics as analytics_router
from app.routers import running_qc_workspace as workspace_router
from app.services import doctor_case_scope
from app.services import running_qc_scheduled_pipeline as pipe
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


def _build_8day_18case_fixture(
    monkeypatch,
    *,
    extra_partial_with_defect: bool = False,
    extra_multi_object_same_rule: bool = False,
):
    """构造与 Codex 8 日 18 例走查同口径的隔离内存测试环境。"""
    engine, factory = _build_env()
    monkeypatch.setattr(connection, "SessionLocal", factory)
    monkeypatch.setattr(doctor_case_scope, "SessionLocal", factory)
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
        }
    }
    app = _make_app(factory, tracking, store, actor_box)
    app.state.daily_qc_store = ScheduleStore(factory)

    tz = timezone(timedelta(hours=8))
    today = datetime(2026, 12, 30, tzinfo=tz).date()
    deps = ["心血管内科", "普通外科", "呼吸与危重症医学科"]
    doctors = ["张明", "陈晨", "王岚", "赵阳", "徐宁", "李云"]
    rules = [
        ("01-01-01", "24小时内完成入院记录", "入院记录", "入院记录提交时间超过入院后 24 小时，请核对提交时间及迟交原因。"),
        ("01-02-01", "8小时内完成首次病程记录", "首次病程记录", "首次病程记录提交超过入院后 8 小时，请复核时限。"),
        ("01-01-02", "入院记录主诉长度", "入院记录", "主诉超过20字，请保留主要症状和持续时间，将详细变化移至现病史。"),
        ("03-01-05", "会诊意见的具体处置", "请会诊执行记录", "处置栏仅记录“遵嘱执行”，请核对并补充具体措施或未采纳原因。"),
    ]
    rule_ids = ["LX0609-" + r[0] for r in rules]

    history: dict[str, list[dict[str, Any]]] = {}
    last_cut = ""
    for d in range(8):
        day = today - timedelta(days=7 - d)
        last_cut = day.isoformat() + "T00:00:00+08:00"
        metas: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        fails: list[dict[str, Any]] = []
        for i in range(1, 19):
            tri = {"institute_id": INST, "patient_id": f"SIM{i:03}", "visit_id": f"SIM-V{i:03}"}
            trial = i > 16
            start = (today - timedelta(days=9 + i % 6)).isoformat() + "T09:30:00+08:00"
            dep = deps[(i - 1) % 3]
            meta = {
                **tri,
                "source_id": SRC,
                "patient_name": f"模拟患者{i:02}",
                "inpat_no": f"SIM{i:03}",
                "bed_no": f"{i:02}",
                "bed_reliable": True,
                "age": 38 + i * 2,
                "sex": "男" if i % 2 else "女",
                "roster_status": "HIGH" if trial else "VERIFIED",
                "is_trial": trial,
                "verified_inpatient": not trial,
                "department": dep,
                "attending_doctor": doctors[(i - 1) % 6] + "医生",
                "doctor_verified": True,
                "department_verified": True,
                "department_confidence": "high",
                "admission_at": start,
                "admission_datetime": start,
                "admission_date": start[:10],
                "los_days": (day - datetime.fromisoformat(start).date()).days + 1,
            }
            metas.append(meta)
            if i == 16 and d in (4, 7):
                fails.append({**tri, "error": "合成场景：材料读取超时"})
                continue
            for k, (_rid, title, doc, reason) in enumerate(rules):
                if i == 15 and d == 7 and k == 3:
                    fails.append({**tri, "error": "合成场景：会诊材料暂不可用"})
                    continue
                state = "S01"
                if k == 3 and i % 3 == 0:
                    state = "S03"
                if (
                    (i == 1 and k == 3 and d >= 4)
                    or (i == 2 and k == 2 and d >= 7)
                    or (i == 3 and k == 1 and d < 7)
                    or (i == 4 and k == 2 and d in [0, 1, 4, 5, 7])
                    or (i == 5 and k == 0)
                    or (i == 6 and k == 2 and d < 5)
                    or (i == 7 and k == 2 and d >= 6)
                    or (i == 8 and k == 3 and d in [2, 3, 6])
                    or (i == 17 and k == 2)
                    or (i == 10 and k == 1 and d >= 7)
                    or (extra_partial_with_defect and i == 15 and d == 7 and k == 0)
                ):
                    state = "S02"
                if i == 11 and k == 3:
                    state = "S04"
                st, rc = {
                    "S01": ("compliant", "requirement_satisfied"),
                    "S02": ("non_compliant", "requirement_violated"),
                    "S03": ("not_applicable", "eligibility_not_met"),
                    "S04": ("data_gap", "source_empty"),
                }[state]
                msg = (
                    reason
                    if state == "S02"
                    else {
                        "S01": "合成记录已符合要求",
                        "S03": "本次住院未触发会诊",
                        "S04": "会诊记录来源待核实",
                    }[state]
                )
                items.append(
                    {
                        **tri,
                        "rule_id": rule_ids[k],
                        "rule_name": title,
                        "source_document": doc,
                        "business_status_code": state,
                        "reason_code": rc,
                        "status": st,
                        "final_status": st,
                        "customer_conclusion": msg,
                        "conclusion": msg,
                        "evidence_excerpt": "模拟依据 · " + doc + " · " + msg,
                    }
                )
                if extra_multi_object_same_rule and i == 1 and k == 3 and d == 7:
                    items.append(
                        {
                            **tri,
                            "rule_id": rule_ids[k],
                            "rule_name": title,
                            "source_document": doc,
                            "issue_object_key": "consult:second",
                            "business_status_code": "S02",
                            "reason_code": "requirement_violated",
                            "status": "non_compliant",
                            "final_status": "non_compliant",
                            "customer_conclusion": reason + "（第二次会诊）",
                            "conclusion": reason + "（第二次会诊）",
                            "evidence_excerpt": "模拟依据 · 第二次会诊",
                        }
                    )
        pipe.sync_running_batch_to_tracking_and_analytics(
            factory,
            run_key="sim-" + day.isoformat(),
            source_id=SRC,
            institute_id=INST,
            qc_date=day.isoformat(),
            evaluation_cutoff=last_cut,
            data_cutoff_time=last_cut,
            trigger_mode="scheduled",
            batch_job_id="sim-batch-" + day.isoformat(),
            evaluated_rule_ids=rule_ids,
            frozen_cases=metas,
            items=items,
            failed_records=fails,
            tracking_service=tracking,
            snapshot_store=store,
        )
        history[day.isoformat()] = metas

    def _reader(source_id, ref=None, evaluation_cutoff=None, **kw):
        t = evaluation_cutoff or last_cut
        rs = []
        for m in history.get(t[:10], []):
            rs.append(
                {
                    **m,
                    "native": [INST, m["patient_id"], m["visit_id"]],
                    "checked_at": t,
                    "status": m["roster_status"],
                    "admission_precision": "second",
                    "materials": [],
                    "coverage": {
                        "clinical": {
                            "last_seen": t,
                            "completeness": "partial",
                            "through": None,
                            "complete_sources": [],
                        }
                    },
                }
            )
        return {"contract": "clinical_roster_v1", "as_of": t, "source_id": SRC, "rows": rs}

    app.state.running_roster_reader = _reader
    return engine, factory, app, actor_box


def test_p0_01_execution_failure_and_material_gap_isolated_from_clean(monkeypatch):
    """P0-01：整例失败(SIM016)、部分失败(SIM015)、资料待核(SIM011)绝不误入正常 clean 筛选，部分失败保留已确认缺陷。"""
    engine, factory, app, actor_box = _build_8day_18case_fixture(monkeypatch, extra_partial_with_defect=True)
    try:
        with TestClient(app) as client:
            clean = client.get(
                "/api/v1/qc/running/records",
                params={"source_id": SRC, "page_size": 50, "issue_status": "clean"},
            )
            assert clean.status_code == 200
            clean_ids = {r["patient_id"] for r in clean.json()["data"]["items"]}
            assert not (clean_ids & {"SIM011", "SIM015", "SIM016"})

            incomplete = client.get(
                "/api/v1/qc/running/records",
                params={"source_id": SRC, "page_size": 50, "issue_status": "incomplete"},
            )
            assert incomplete.status_code == 200
            inc_ids = {r["patient_id"] for r in incomplete.json()["data"]["items"]}
            assert inc_ids == {"SIM015", "SIM016"}

            mat_gap = client.get(
                "/api/v1/qc/running/records",
                params={"source_id": SRC, "page_size": 50, "issue_status": "material_gap"},
            )
            assert mat_gap.status_code == 200
            assert {r["patient_id"] for r in mat_gap.json()["data"]["items"]} == {"SIM011"}

            # 部分失败病例 SIM015 仍保留已确认有效缺陷，出现在 has_issues 筛选中
            has_issues = client.get(
                "/api/v1/qc/running/records",
                params={"source_id": SRC, "page_size": 50, "issue_status": "has_issues"},
            )
            sim15 = next(r for r in has_issues.json()["data"]["items"] if r["patient_id"] == "SIM015")
            assert sim15["qc_status"] == "partial_failed"
            assert sim15["current_issue_count"] == 1
            assert sim15["is_clean_pass"] is False

            # 医生受限视角（通过真实 SysUser + MedicalRecordFrontpage 授权徐宁医生名下 SIM011 资料不足 + SIM005 存在缺陷）：
            # SIM011 同样不得误判为 clean，且不泄露工程异常计数
            with factory.begin() as sess:
                sess.add(
                    SysUser(
                        id="u-doc-xn",
                        username="syn_doc_xn",
                        display_name="徐宁医生",
                        institute_id=INST,
                        department="普通外科",
                        role="doctor",
                        roles_json='["doctor"]',
                        is_active=True,
                    )
                )
                sess.add(
                    MedicalRecordFrontpage(
                        institute_id=INST,
                        patient_id="SIM011",
                        visit_id="SIM-V011",
                        discharge_dept_name="普通外科",
                        attending_physician_sign="徐宁医生",
                    )
                )
                sess.add(
                    MedicalRecordFrontpage(
                        institute_id=INST,
                        patient_id="SIM005",
                        visit_id="SIM-V005",
                        discharge_dept_name="普通外科",
                        attending_physician_sign="徐宁医生",
                    )
                )
            actor_box["user"] = {
                "id": "u-doc-xn",
                "username": "syn_doc_xn",
                "display_name": "徐宁医生",
                "department": "普通外科",
                "institute_id": INST,
                "roles": ["doctor"],
            }
            doc_all = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "page_size": 50})
            assert doc_all.status_code == 200
            by_pid = {r["patient_id"]: r for r in doc_all.json()["data"]["items"]}
            assert "SIM011" in by_pid
            assert by_pid["SIM011"]["has_material_gap"] is True
            assert by_pid["SIM011"]["is_clean_pass"] is False
            assert by_pid["SIM011"]["abnormal_count"] == 0
            assert by_pid["SIM011"]["unverifiable_issue_count"] == 0

            doc_clean = client.get(
                "/api/v1/qc/running/records",
                params={"source_id": SRC, "page_size": 50, "issue_status": "clean"},
            )
            assert "SIM011" not in {r["patient_id"] for r in doc_clean.json()["data"]["items"]}
    finally:
        engine.dispose()


def test_p0_02_single_rule_drilldown_dashboard_trends_rankings_and_excel_consistent(monkeypatch):
    """P0-02：单规则筛选下卡片、排名、趋势、下钻明细与 Excel 完全一致，支持同住院多问题去重。"""
    engine, _factory, app, _ = _build_8day_18case_fixture(monkeypatch)
    try:
        with TestClient(app) as client:
            # 反例 1：全院正式统计筛选 LX0609-03-01-05 -> 应为 1 份问题病历、1 项问题
            d1 = client.get(
                "/api/v1/qc/running/analytics/dashboard",
                params={"source_id": SRC, "rule_id": "LX0609-03-01-05"},
            ).json()["data"]
            dd1 = client.get(
                "/api/v1/qc/running/analytics/drilldown",
                params={"source_id": SRC, "rule_id": "LX0609-03-01-05", "issue_state": "open"},
            ).json()["data"]
            assert d1["overview"]["confirmed_issue_cases"] == 1
            assert d1["overview"]["confirmed_issue_total"] == 1
            assert dd1["patient_count"] == 1 and dd1["total"] == 1
            assert sum(r["issue_cases"] for r in d1["departments"]) == 1
            assert sum(r["confirmed_issue_total"] for r in d1["departments"]) == 1
            assert sum(r["issue_cases"] for r in d1["doctors"]) == 1
            assert d1["trends"]["daily_series"][-1]["confirmed_issue_cases"] == 1

            # 同步验证 Excel 导出 Sheet 1 数值与卡片/下钻 100% 一致
            xls1 = client.get(
                "/api/v1/qc/running/analytics/export",
                params={"source_id": SRC, "rule_id": "LX0609-03-01-05"},
            )
            assert xls1.status_code == 200
            wb = load_workbook(BytesIO(xls1.content))
            ws1_map = {row[0]: row[1] for row in wb["全院汇总"].iter_rows(min_row=2, values_only=True) if row[0]}
            assert ws1_map["存在确定问题病历数"] == 1
            assert ws1_map["确定问题总数（锚点日存量）"] == 1

            # 反例 2：心血管内科 -> 赵阳医生 -> LX0609-01-01-02 -> 应为 1 份问题病历、1 项问题
            pars2 = {
                "source_id": SRC,
                "department": "心血管内科",
                "doctor": "赵阳医生",
                "rule_id": "LX0609-01-01-02",
            }
            d2 = client.get("/api/v1/qc/running/analytics/dashboard", params=pars2).json()["data"]
            dd2 = client.get(
                "/api/v1/qc/running/analytics/drilldown", params={**pars2, "issue_state": "open"}
            ).json()["data"]
            assert d2["overview"]["confirmed_issue_cases"] == 1
            assert d2["overview"]["confirmed_issue_total"] == 1
            assert d2["overview"]["confirmed_issue_case_rate"] == 0.5
            assert dd2["patient_count"] == 1 and dd2["total"] == 1
            assert sum(r["issue_cases"] for r in d2["doctors"]) == 1

            # 反例 3：零命中规则不得被其他规则污染（应为 0 份、0 项）
            d0 = client.get(
                "/api/v1/qc/running/analytics/dashboard",
                params={"source_id": SRC, "rule_id": "LX0609-99-99-99"},
            ).json()["data"]
            assert d0["overview"]["confirmed_issue_cases"] == 0
            assert d0["overview"]["confirmed_issue_total"] == 0
    finally:
        engine.dispose()

    # 多问题同住院去重验证：SIM001 同规则 2 项缺陷 -> 问题病历 1 份、问题总数 2 项
    engine2, _factory2, app2, _ = _build_8day_18case_fixture(monkeypatch, extra_multi_object_same_rule=True)
    try:
        with TestClient(app2) as client:
            dm = client.get(
                "/api/v1/qc/running/analytics/dashboard",
                params={"source_id": SRC, "rule_id": "LX0609-03-01-05"},
            ).json()["data"]
            ddm = client.get(
                "/api/v1/qc/running/analytics/drilldown",
                params={"source_id": SRC, "rule_id": "LX0609-03-01-05", "issue_state": "open"},
            ).json()["data"]
            assert dm["overview"]["confirmed_issue_cases"] == 1
            assert dm["overview"]["confirmed_issue_total"] == 2
            assert ddm["patient_count"] == 1 and ddm["total"] == 2
    finally:
        engine2.dispose()


def test_p0_03_same_day_rectified_count_consistent_across_default_explicit_paging_and_analytics(monkeypatch):
    """P0-03：2026-12-30 默认打开、显式选日、列表筛选、翻页及统计日报的当日已整改均为 2 项（排除往日 SIM006）。"""
    engine, _factory, app, _ = _build_8day_18case_fixture(monkeypatch)
    try:
        with TestClient(app) as client:
            ov_default = client.get("/api/v1/qc/running/overview", params={"source_id": SRC}).json()["data"]
            ov_explicit = client.get(
                "/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": "2026-12-30"}
            ).json()["data"]
            ana = client.get(
                "/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC, "qc_date": "2026-12-30"}
            ).json()["data"]

            assert ov_default["counts"]["rectified_issues"] == 2
            assert ov_explicit["counts"]["rectified_issues"] == 2
            assert ana["overview"]["today_rectified_issues"] == 2

            rec_default = client.get(
                "/api/v1/qc/running/records",
                params={"source_id": SRC, "issue_status": "rectified", "page_size": 50},
            ).json()["data"]["items"]
            rec_explicit = client.get(
                "/api/v1/qc/running/records",
                params={"source_id": SRC, "qc_date": "2026-12-30", "issue_status": "rectified", "page_size": 50},
            ).json()["data"]["items"]
            assert sorted(r["patient_id"] for r in rec_default) == ["SIM003", "SIM008"]
            assert sorted(r["patient_id"] for r in rec_explicit) == ["SIM003", "SIM008"]

            # 校验 SIM006 当日新整改=0，历史累计整改=1（严格区分两种口径）
            p_all = client.get(
                "/api/v1/qc/running/records", params={"source_id": SRC, "page_size": 50}
            ).json()["data"]["items"]
            sim006 = next(r for r in p_all if r["patient_id"] == "SIM006")
            assert sim006["rectified_issue_count"] == 0
            assert sim006["cumulative_rectified_issue_count"] == 1
    finally:
        engine.dispose()


def test_p1_04_historical_date_tracking_isolated_from_subsequent_changes_and_missing_snapshot(monkeypatch):
    """P1-04：SIM001 在 2026-12-26 当日冻结状态为 0 问题，12-27 后续发现分区单列；缺失快照日显式提示且不冒充。"""
    engine, _factory, app, _ = _build_8day_18case_fixture(monkeypatch)
    try:
        with TestClient(app) as client:
            res_26 = client.get(
                "/api/v1/qc/running/records/SIM-V001/tracking",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert res_26.status_code == 200
            d26 = res_26.json()["data"]
            assert d26["selected_qc_date"] == "2026-12-26"
            assert d26["latest_qc_date"] == "2026-12-30"
            assert d26["is_historical_view"] is True
            assert d26["snapshot_available"] is True
            assert d26["summary"] == {
                "current_open": 0,
                "new_count": 0,
                "persisting_count": 0,
                "rectified_count": 0,
                "unverifiable_count": 0,
            }
            assert d26["tracks"] == []
            assert len(d26["subsequent_tracks"]) == 1
            sub0 = d26["subsequent_tracks"][0]
            assert sub0["rule_id"] == "LX0609-03-01-05"
            assert sub0["first_seen_date"] == "2026-12-27"
            assert sub0["change_type"] == "newly_discovered_after"

            # 校验 2026-12-27 当日冻结快照准确显示当日新增（不是 12-30 持续态）
            res_27 = client.get(
                "/api/v1/qc/running/records/SIM-V001/tracking",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-27"},
            )
            assert res_27.status_code == 200
            d27 = res_27.json()["data"]
            assert d27["summary"]["current_open"] == 1
            assert d27["summary"]["new_count"] == 1
            assert len(d27["tracks"]) == 1 and d27["tracks"][0]["status"] == "new"

            # 历史快照缺失日（2026-12-20）显式提示不可回看，绝不以最新结果冒充
            res_miss = client.get(
                "/api/v1/qc/running/records/SIM-V001/tracking",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-20"},
            )
            assert res_miss.status_code == 200
            dmiss = res_miss.json()["data"]
            assert dmiss["snapshot_available"] is False
            assert "冻结快照" in (dmiss["snapshot_notice"] or "")
            assert dmiss["tracks"] == []
            assert dmiss["subsequent_tracks"] == []
            assert dmiss["summary"]["current_open"] == 0
    finally:
        engine.dispose()


def test_p0_03_r2_same_day_manual_recheck_preserves_frozen_counts_and_exposes_latest_status(monkeypatch):
    """P0-03 R2 回归（Codex manual_route.py 反例）：同日手动复查整改后，默认与显式同日冻结口径完全一致，最新复查状态独立展示。"""
    import time as _time

    engine, factory, app, _actor_box = _build_8day_18case_fixture(monkeypatch)
    try:
        # 构造模拟合规判定并执行正式 /jobs/manual 链路
        cutoff_after = "2026-12-30T23:50:00+08:00"
        original_reader = app.state.running_roster_reader

        def _recheck_reader(source_id, ref=None, evaluation_cutoff=None, **kw):
            snap = original_reader(source_id, ref, evaluation_cutoff=evaluation_cutoff, **kw)
            if evaluation_cutoff == cutoff_after:
                snap = {
                    **snap,
                    "as_of": cutoff_after,
                    "rows": [
                        {
                            **row,
                            "native": [INST, row["patient_id"], row["visit_id"]],
                            "checked_at": cutoff_after,
                            "status": row["roster_status"],
                            "admission_precision": "second",
                            "materials": [],
                            "coverage": {
                                "clinical": {
                                    "last_seen": cutoff_after,
                                    "completeness": "partial",
                                    "through": None,
                                    "complete_sources": [],
                                }
                            },
                        }
                        for row in snap["rows"]
                    ],
                }
            return snap

        app.state.running_roster_reader = _recheck_reader
        app.state.running_qc_llm_client = object()
        app.state.running_qc_analytics_snapshot_store = RunningQCAnalyticsSnapshotStore(factory)

        async def _fake_eval(*args, **kwargs):
            return [
                {
                    "institute_id": INST,
                    "patient_id": "SIM001",
                    "visit_id": "SIM-V001",
                    "rule_id": "LX0609-03-01-05",
                    "rule_name": "会诊意见的具体处置",
                    "source_document": "请会诊执行记录",
                    "status": "compliant",
                    "final_status": "compliant",
                    "business_status_code": "S01",
                    "reason_code": "requirement_satisfied",
                    "conclusion": "模拟手动复查合规",
                    "customer_conclusion": "模拟手动复查合规",
                }
            ]

        monkeypatch.setattr(workspace_router, "_evaluate_single_running_case", _fake_eval)

        with TestClient(app) as client:
            _time.sleep(1.2)
            resp_manual = client.post(
                "/api/v1/qc/running/jobs/manual",
                json={
                    "source_id": SRC,
                    "record_refs": [
                        {"institute_id": INST, "patient_id": "SIM001", "visit_id": "SIM-V001"}
                    ],
                    "rule_ids": ["LX0609-03-01-05"],
                    "evaluation_cutoff": cutoff_after,
                },
            )
            assert resp_manual.status_code == 200

            # 默认进入（不传 qc_date）与显式指定 2026-12-30 的概览冻结统计必须完全一致，且与统计分析一致
            ov_def = client.get("/api/v1/qc/running/overview", params={"source_id": SRC}).json()["data"]
            ov_exp = client.get(
                "/api/v1/qc/running/overview", params={"source_id": SRC, "qc_date": "2026-12-30"}
            ).json()["data"]
            ana = client.get("/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC}).json()["data"]

            assert ov_def["counts"]["rectified_issues"] == 2
            assert ov_exp["counts"]["rectified_issues"] == 2
            assert ov_def["counts"]["confirmed_issue_cases"] == 7
            assert ov_exp["counts"]["confirmed_issue_cases"] == 7
            assert ana["overview"]["today_rectified_issues"] == 2

            # 同日手动复查最新动态单独展示，且默认/显式口径完全一致
            assert ov_def["latest_recheck_summary"]["updated_cases"] == 1
            assert ov_def["latest_recheck_summary"]["resolved_to_zero_cases"] == 1
            assert ov_exp["latest_recheck_summary"]["updated_cases"] == 1
            assert ov_exp["latest_recheck_summary"]["resolved_to_zero_cases"] == 1

            # 列表行及分页均保持一致，SIM001 主计数冻结为 1/0，独立字段展示复查后已闭环 0/1
            rec_def = client.get(
                "/api/v1/qc/running/records", params={"source_id": SRC, "page": 1, "page_size": 50}
            ).json()["data"]["items"]
            rec_exp = client.get(
                "/api/v1/qc/running/records",
                params={"source_id": SRC, "qc_date": "2026-12-30", "page": 1, "page_size": 50},
            ).json()["data"]["items"]
            assert [r["patient_id"] for r in rec_def] == [r["patient_id"] for r in rec_exp]
            sim1_def = next(r for r in rec_def if r["patient_id"] == "SIM001")
            sim1_exp = next(r for r in rec_exp if r["patient_id"] == "SIM001")
            for row in (sim1_def, sim1_exp):
                assert row["current_issue_count"] == 1
                assert row["rectified_issue_count"] == 0
                assert row["latest_recheck_status"]["has_update"] is True
                assert row["latest_recheck_status"]["current_issue_count"] == 0
                assert row["latest_recheck_status"]["rectified_issue_count"] == 1
    finally:
        engine.dispose()


def test_p1_04_r2_historical_snapshot_result_and_no_fallback_synthesis(monkeypatch):
    """P1-04 & Standards R2 回归：历史快照直读当日批次（绝不混入12-30），缺失/失败明确不可回看，缺历史证据不重新推导。"""
    import sqlalchemy as sa
    from app.services.running_qc_analytics_store import (
        RUNNING_QC_DAILY_CASE_SNAPSHOTS_TABLE,
        RUNNING_QC_DAILY_ISSUE_SNAPSHOTS_TABLE,
    )
    from app.services.running_qc_tracking import RUNNING_QC_ISSUE_TRACKS_TABLE

    engine, factory, app, actor_box = _build_8day_18case_fixture(monkeypatch)
    try:
        with TestClient(app) as client:
            # 1. 2026-12-26 SIM001 快照：0 项问题，全部 4 条规则 S01，不混入 12-30 会诊缺陷，原文快照诚实标明不可回看
            s26 = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert s26.status_code == 200
            d26 = s26.json()["data"]
            assert d26["snapshot_available"] is True
            assert d26["snapshot_mode"] == "frozen_daily_snapshot"
            assert d26["qc_date"] == "2026-12-26"
            assert d26["job_id"] == "sim-batch-2026-12-26"
            assert d26["summary"]["current_issue_count"] == 0
            assert len(d26["items"]) == 4
            assert all(it["business_status_code"] == "S01" for it in d26["items"])
            assert d26["has_document_snapshot"] is False
            assert "不可回看" in (d26["document_snapshot_notice"] or "")

            # 2. 2026-12-27 SIM001 快照：准确呈现当日首次发现的会诊缺陷
            s27 = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-27"},
            )
            assert s27.status_code == 200
            d27 = s27.json()["data"]
            assert d27["snapshot_available"] is True
            assert d27["summary"]["current_issue_count"] == 1
            r0305 = next(it for it in d27["items"] if it["rule_id"] == "LX0609-03-01-05")
            assert r0305["business_status_code"] == "S02"

            # 3. 失败病例（SIM016 on 2026-12-27）与无快照日期（2026-12-20）均明确标注当日快照不可回看
            s_fail = client.get(
                "/api/v1/qc/running/records/SIM-V016/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM016", "qc_date": "2026-12-27"},
            ).json()["data"]
            assert s_fail["snapshot_available"] is False
            assert "不可回看" in (s_fail["snapshot_notice"] or "")
            assert s_fail["items"] == []

            s_miss = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-20"},
            ).json()["data"]
            assert s_miss["snapshot_available"] is False
            assert "不可回看" in (s_miss["snapshot_notice"] or "")

            # 4. 受限医生视角权限校验：张明医生可查看 SIM001 历史快照，越权查看 SIM002 拒绝 404
            with factory.begin() as ses:
                existing_zm = (
                    ses.query(SysUser)
                    .filter(SysUser.display_name == "张明医生")
                    .first()
                )
                if existing_zm is None:
                    existing_zm = SysUser(
                        id="u-doc-zm-r2",
                        username="doc_zm_r2",
                        display_name="张明医生",
                        role="doctor",
                        roles_json='["doctor"]',
                        department="心血管内科",
                        institute_id=INST,
                        is_active=True,
                    )
                    ses.add(existing_zm)
                zm_user_id = existing_zm.id
                zm_username = existing_zm.username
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
                "id": zm_user_id,
                "username": zm_username,
                "display_name": "张明医生",
                "department": "心血管内科",
                "institute_id": INST,
                "roles": ["doctor"],
            }
            doc_ok = client.get(
                "/api/v1/qc/running/records/SIM-V001/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-26"},
            )
            assert doc_ok.status_code == 200
            assert doc_ok.json()["data"]["summary"]["current_issue_count"] == 0
            doc_deny = client.get(
                "/api/v1/qc/running/records/SIM-V002/snapshot-result",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM002", "qc_date": "2026-12-26"},
            )
            assert doc_deny.status_code == 404

            # 5. Standards 静态风险回归：删除 2026-12-27 的 071 快照并清空 12-27 历史明细后，
            # tracking 严禁借用当前追踪行字段或默认状态重新推导，必须明确标明 snapshot_available=False
            actor_box["user"] = {
                "id": "u-qcmgr",
                "username": "syn_qcmgr",
                "institute_id": INST,
                "roles": ["qc_manager"],
            }
            with factory() as ses:
                ses.execute(
                    sa.text(f"DELETE FROM {RUNNING_QC_DAILY_CASE_SNAPSHOTS_TABLE} WHERE qc_date = '2026-12-27'")
                )
                ses.execute(
                    sa.text(f"DELETE FROM {RUNNING_QC_DAILY_ISSUE_SNAPSHOTS_TABLE} WHERE qc_date = '2026-12-27'")
                )
                ses.execute(
                    sa.text(
                        f"UPDATE {RUNNING_QC_ISSUE_TRACKS_TABLE} SET history_json = '[]' WHERE visit_id = 'SIM-V001'"
                    )
                )
                ses.commit()
            tr_missing_hist = client.get(
                "/api/v1/qc/running/records/SIM-V001/tracking",
                params={"source_id": SRC, "institute_id": INST, "patient_id": "SIM001", "qc_date": "2026-12-27"},
            )
            assert tr_missing_hist.status_code == 200
            d_mh = tr_missing_hist.json()["data"]
            assert d_mh["snapshot_available"] is False
            assert d_mh["tracks"] == []
            assert "禁止借用当前状态" in (d_mh["snapshot_notice"] or "")
    finally:
        engine.dispose()
