"""管理员质控首页「今日 / 近7天」周期统计接口与口径一致性测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.core.security import get_current_user
from app.routers import workstation as workstation_router
from app.services.workstation.worklist_service import WorkstationAggregationService


class _DummySession:
    def close(self) -> None:
        return None


def _build_service(records, summaries, events=()):
    svc = WorkstationAggregationService(session_factory=lambda: _DummySession())
    svc._load_luxian_home_records = lambda _session, **_kwargs: list(records)
    svc._load_luxian_0609_summaries = lambda refs: {
        (r["institute_id"], r["patient_id"], r["visit_id"]): summaries[
            (r["institute_id"], r["patient_id"], r["visit_id"])
        ]
        for r in refs
        if (r["institute_id"], r["patient_id"], r["visit_id"]) in summaries
    }
    svc.load_cached_luxian_0609_analytics_events = (
        lambda _session, **kwargs: (list(events), 0)
    )
    return svc


def test_period_stats_all_history_matches_home_projection_exactly() -> None:
    """关键验收：放宽时间窗覆盖全历史时，新模块与首页累计卡片的问题病历数、缺陷数、部分失败数严格一致。"""
    records = [
        {"institute_id": "H1", "patient_id": "p1", "visit_id": "v1", "department": "骨科", "attending_physician": "D1"},
        {"institute_id": "H1", "patient_id": "p2", "visit_id": "v2", "department": "骨科", "attending_physician": "D1"},
        {"institute_id": "H1", "patient_id": "p3", "visit_id": "v3", "department": "普外科", "attending_physician": "D2"},
        {"institute_id": "H1", "patient_id": "p4", "visit_id": "v4", "department": "普外科", "attending_physician": "D2"},
        {"institute_id": "H1", "patient_id": "p5", "visit_id": "v5", "department": "心内科", "attending_physician": "D3"},
        {"institute_id": "H1", "patient_id": "p6", "visit_id": "v6", "department": "心内科", "attending_physician": "D3"},
    ]
    summaries = {
        # 完整完成，含 3 条确定问题
        ("H1", "p1", "v1"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": "2026-12-06T02:00:00Z",
            "status_counts": {"non_compliant": 3, "compliant": 10},
        },
        # 部分失败，含 2 条确定问题（首页计入篇均缺陷分母与缺陷数）
        ("H1", "p2", "v2"): {
            "status": "ready",
            "execution_status": "partial_failed",
            "completed_at": "2026-12-07 01:30:00",  # naive UTC -> 上海 09:30
            "status_counts": {"non_compliant": 2, "compliant": 5},
        },
        # 完整完成，无确定问题（仅资料缺口 + 合规）
        ("H1", "p3", "v3"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": "2026-12-05T08:00:00+08:00",
            "status_counts": {"data_gap": 4, "compliant": 8},
        },
        # 技术异常：首页与周期统计均不计入已完成/问题病历
        ("H1", "p4", "v4"): {"status": "technical_error", "completed_at": "2026-12-07T02:00:00Z"},
        # 执行失败
        ("H1", "p5", "v5"): {"status": "failed", "execution_status": "failed", "completed_at": "2026-12-07T02:00:00Z"},
        # 未质控
        ("H1", "p6", "v6"): {"status": "not_run"},
    }
    svc = _build_service(records, summaries)

    home = svc.get_luxian_0609_home(priority_limit=0)["clinical_qc"]
    period_all = svc.get_luxian_0609_home_period_stats(
        period="last_7d",
        now=datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc),
        completed_from=datetime(2020, 1, 1, 0, 0),
        completed_to=datetime(2030, 1, 1, 0, 0),
    )

    assert period_all["kpis"]["qc_completed_total"] == home["kpis"]["qc_completed_total"] == 2
    assert period_all["kpis"]["qc_partial_failed_total"] == home["kpis"]["qc_partial_failed_total"] == 1
    assert period_all["kpis"]["qc_record_total"] == 3
    assert period_all["kpis"]["problem_record_total"] == home["kpis"]["high_risk_review_total"] == 2
    assert period_all["kpis"]["defect_total"] == home["canonical_status_counts"]["non_compliant"] == 5
    assert period_all["kpis"]["without_confirmed_problem_total"] == 1
    assert period_all["kpis"]["average_defect_count"] == round(5 / 3, 2)

    home_dept_map = {d["department"]: d for d in home["department_distribution"]}
    period_dept_map = {d["department"]: d for d in period_all["department_distribution"]}
    assert set(period_dept_map) == {"骨科", "普外科"}
    assert period_dept_map["骨科"]["defect_total"] == home_dept_map["骨科"]["defect_total"] == 5
    assert period_dept_map["骨科"]["problem_record_total"] == home_dept_map["骨科"]["high_risk_review_total"] == 2
    assert period_dept_map["骨科"]["average_defect_count"] == home_dept_map["骨科"]["average_defect_count"] == 2.5


def test_period_stats_half_open_shanghai_boundaries_naive_utc_and_future_slots() -> None:
    """验证 Asia/Shanghai 半开区间 [start, end)、naive UTC 归一化、今日未到时段标记与 7 天补齐。"""
    records = [
        {"institute_id": "H1", "patient_id": "p_prev", "visit_id": "v_prev", "department": "骨科"},
        {"institute_id": "H1", "patient_id": "p_start", "visit_id": "v_start", "department": "骨科"},
        {"institute_id": "H1", "patient_id": "p_end_excl", "visit_id": "v_end_excl", "department": "骨科"},
        {"institute_id": "H1", "patient_id": "p_old", "visit_id": "v_old", "department": "普外科"},
    ]
    # 基准时间：上海 2026-12-07 10:15:00（UTC 2026-12-07 02:15:00）
    now_utc = datetime(2026, 12, 7, 2, 15, 0, tzinfo=timezone.utc)
    summaries = {
        # naive UTC 15:59:59 == 上海 2026-12-06 23:59:59（昨日最后 1 秒：进 last_7d，不进 today）
        ("H1", "p_prev", "v_prev"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": "2026-12-06 15:59:59",
            "status_counts": {"non_compliant": 1},
        },
        # naive UTC 16:00:00 == 上海 2026-12-07 00:00:00（今日精确左边界：进 today 00-04 槽位）
        ("H1", "p_start", "v_start"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": "2026-12-06 16:00:00",
            "status_counts": {"non_compliant": 2},
        },
        # UTC 2026-12-07 16:00:00 == 上海 2026-12-08 00:00:00（精确右边界：半开区间排除）
        ("H1", "p_end_excl", "v_end_excl"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": "2026-12-07T16:00:00Z",
            "status_counts": {"non_compliant": 9},
        },
        # 2026-11-30 上海（8 天前：不在 last_7d [12-01, 12-08) 内）
        ("H1", "p_old", "v_old"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": "2026-11-30T23:59:59+08:00",
            "status_counts": {"non_compliant": 4},
        },
    }
    svc = _build_service(records, summaries)

    today_res = svc.get_luxian_0609_home_period_stats(period="today", now=now_utc)
    assert today_res["scope"]["date_from"] == "2026-12-07"
    assert today_res["scope"]["date_to"] == "2026-12-07"
    assert today_res["kpis"]["qc_record_total"] == 1
    assert today_res["kpis"]["defect_total"] == 2
    assert today_res["trend_granularity"] == "hour_4"
    assert len(today_res["trend"]) == 6
    assert [slot["is_future"] for slot in today_res["trend"]] == [False, False, False, True, True, True]
    assert today_res["trend"][0]["bucket"] == "00-04"
    assert today_res["trend"][0]["latest_record_total"] == 1
    assert today_res["trend"][0]["defect_total"] == 2

    week_res = svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc)
    assert week_res["scope"]["date_from"] == "2026-12-01"
    assert week_res["scope"]["date_to"] == "2026-12-07"
    assert week_res["kpis"]["qc_record_total"] == 2
    assert week_res["kpis"]["defect_total"] == 3
    assert len(week_res["trend"]) == 7
    assert [b["bucket"] for b in week_res["trend"]] == [
        "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06", "2026-12-07"
    ]
    assert [b["is_today"] for b in week_res["trend"]] == [False, False, False, False, False, False, True]
    assert sum(b["latest_record_total"] for b in week_res["trend"]) == week_res["kpis"]["qc_record_total"]
    assert sum(b["defect_total"] for b in week_res["trend"]) == week_res["kpis"]["defect_total"]


def test_period_stats_rerun_dedupe_and_trend_closure_with_department_filter() -> None:
    """同一病历 7 天内跨日重跑 2 次：卡片去重记 1 份，作业量记 2 份次，且趋势 7 日加和与卡片严格闭合。"""
    records = [
        {"institute_id": "H1", "patient_id": "p1", "visit_id": "v1", "department": "骨科"},
        {"institute_id": "H1", "patient_id": "p2", "visit_id": "v2", "department": "心内科"},
    ]
    summaries = {
        ("H1", "p1", "v1"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": "2026-12-07T03:00:00Z",  # 上海 2026-12-07 11:00
            "status_counts": {"non_compliant": 2, "compliant": 8},
        },
        ("H1", "p2", "v2"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": "2026-12-06T03:00:00Z",
            "status_counts": {"compliant": 10},
        },
    }
    events = [
        {"root_job_id": "job-old", "identity": ("H1", "p1", "v1"), "finished_at": "2026-12-05T03:00:00Z"},
        {"root_job_id": "job-new", "identity": ("H1", "p1", "v1"), "finished_at": "2026-12-07T03:00:00Z"},
        {"root_job_id": "job-other", "identity": ("H1", "p2", "v2"), "finished_at": "2026-12-06T03:00:00Z"},
    ]
    svc = _build_service(records, summaries, events=events)
    now_utc = datetime(2026, 12, 7, 6, 0, 0, tzinfo=timezone.utc)

    res = svc.get_luxian_0609_home_period_stats(period="last_7d", department="骨科", now=now_utc)
    assert res["scope"]["department"] == "骨科"
    assert res["kpis"]["qc_record_total"] == 1
    assert res["kpis"]["completed_event_total"] == 2
    assert res["kpis"]["problem_record_total"] == 1
    assert res["kpis"]["defect_total"] == 2
    assert res["kpis"]["without_confirmed_problem_total"] == 0

    by_day = {b["bucket"]: b for b in res["trend"]}
    assert by_day["2026-12-05"]["latest_record_total"] == 0
    assert by_day["2026-12-05"]["completed_event_total"] == 1
    assert by_day["2026-12-07"]["latest_record_total"] == 1
    assert by_day["2026-12-07"]["completed_event_total"] == 1
    assert sum(b["latest_record_total"] for b in res["trend"]) == res["kpis"]["qc_record_total"]
    assert sum(b["completed_event_total"] for b in res["trend"]) == res["kpis"]["completed_event_total"]


def test_period_stats_route_auth_institute_isolation_and_demo_trimming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证角色鉴权（医生 403）、分院隔离、排除合成院区、以及演示账号隐藏部分失败数。"""
    app = FastAPI()
    app.include_router(workstation_router.router)

    current_user_holder: dict = {}
    app.dependency_overrides[get_current_user] = lambda: current_user_holder["user"]

    records = [
        {"institute_id": "H1", "patient_id": "p1", "visit_id": "v1", "department": "骨科"},
        {"institute_id": "H1", "patient_id": "p1b", "visit_id": "v1b", "department": "骨科"},
        {"institute_id": "H2", "patient_id": "p2", "visit_id": "v2", "department": "普外科"},
        {"institute_id": "CUSTOMER_TEST", "patient_id": "p3", "visit_id": "v3", "department": "测试科"},
    ]
    summaries = {
        ("H1", "p1", "v1"): {
            "status": "ready",
            "execution_status": "partial_failed",
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "status_counts": {"non_compliant": 2},
        },
        ("H1", "p1b", "v1b"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "status_counts": {"compliant": 3},
        },
        ("H2", "p2", "v2"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "status_counts": {"non_compliant": 5},
        },
        ("CUSTOMER_TEST", "p3", "v3"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "status_counts": {"non_compliant": 9},
        },
    }
    svc = _build_service(records, summaries)
    monkeypatch.setattr(workstation_router, "default_workstation_aggregation_service", svc)

    client = TestClient(app)

    # 1. 非管理员角色必须 403
    for role in ("doctor", "dept_qc", "dept_director", "qc_staff"):
        current_user_holder["user"] = {"id": "u-nonadmin", "role": role, "roles": [role], "institute_id": "H1"}
        resp = client.get("/api/v1/workstation/qc-home/period-stats?period=last_7d")
        assert resp.status_code == 403

    # 2. 单院区演示账号（H1 含 1 份完成 + 1 份部分失败）：汇总与科室均对齐已完成数与总数，无法通过差值反推隐藏数
    current_user_holder["user"] = {
        "id": "u-h1-demo",
        "role": "admin",
        "roles": ["admin"],
        "institute_id": "H1",
        "is_demo_account": True,
    }
    resp_h1 = client.get("/api/v1/workstation/qc-home/period-stats?period=last_7d")
    assert resp_h1.status_code == 200
    body_h1 = resp_h1.json()["data"]
    assert body_h1["scope"]["hospital_scope"] == "institute"
    assert body_h1["kpis"]["qc_record_total"] == 2
    assert body_h1["kpis"]["qc_completed_total"] == 2
    assert body_h1["kpis"]["qc_partial_failed_total"] == 0
    assert body_h1["kpis"]["qc_record_total"] - body_h1["kpis"]["qc_completed_total"] == 0
    assert body_h1["kpis"]["defect_total"] == 2
    assert [d["department"] for d in body_h1["department_distribution"]] == ["骨科"]
    dept_h1 = body_h1["department_distribution"][0]
    assert dept_h1["record_total"] == 2
    assert dept_h1["completed_record_total"] == 2
    assert dept_h1["partial_failed_record_total"] == 0
    assert dept_h1["record_total"] - dept_h1["completed_record_total"] == 0

    # 3. 全局超级管理员看到 H1(2) + H2(1) = 3，自动排除合成院区 CUSTOMER_TEST，且保留真实 partial_failed=1
    current_user_holder["user"] = {
        "id": "u-super",
        "role": "super_admin",
        "roles": ["super_admin"],
        "is_demo_account": False,
    }
    resp_all = client.get("/api/v1/workstation/qc-home/period-stats?period=last_7d")
    assert resp_all.status_code == 200
    body_all = resp_all.json()["data"]
    assert body_all["scope"]["hospital_scope"] == "all"
    assert body_all["kpis"]["qc_record_total"] == 3
    assert body_all["kpis"]["qc_completed_total"] == 2
    assert body_all["kpis"]["qc_partial_failed_total"] == 1
    assert body_all["kpis"]["defect_total"] == 7
    assert {d["department"] for d in body_all["department_distribution"]} == {"骨科", "普外科"}


def test_period_stats_route_blocks_multi_institute_when_service_lacks_scope_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单院区管理员请求时，若底层服务不支持分院参数且存在他院记录，必须 fail-closed 返回 403。"""
    app = FastAPI()
    app.include_router(workstation_router.router)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "u-inst",
        "role": "admin",
        "roles": ["admin"],
        "institute_id": "H1",
    }
    legacy_stub = SimpleNamespace(
        get_luxian_0609_home_period_stats=lambda *, period="last_7d", department=None: {
            "scope": {"period": period},
            "kpis": {},
            "trend_granularity": "day",
            "trend": [],
            "department_distribution": [],
        }
    )
    monkeypatch.setattr(workstation_router, "default_workstation_aggregation_service", legacy_stub)
    monkeypatch.setattr(workstation_router, "_has_other_institute_records", lambda _inst: True)

    client = TestClient(app)
    resp = client.get("/api/v1/workstation/qc-home/period-stats?period=today")
    assert resp.status_code == 403


def test_subsecond_end_of_day_aligned_between_home_period_and_full_analytics() -> None:
    """23:59:59.500 完成的记录在首页与完整分析页均计入，次日 00:00:00.000 均排除。"""
    from app.services.sample_validation_rule_sets import (
        get_luxian_0609_customer_delivery_rule_ids,
    )
    from app.services.workstation.worklist_service import (
        _ASIA_SHANGHAI,
        _bound_to_utc,
        _upper_bound_to_utc,
    )

    sample_rule_id = sorted(get_luxian_0609_customer_delivery_rule_ids())[0]
    records = [
        {"institute_id": "H1", "patient_id": "p-ms", "visit_id": "v-ms", "department": "心内科"},
        {"institute_id": "H1", "patient_id": "p-next", "visit_id": "v-next", "department": "心内科"},
    ]
    # 2026-11-24 23:59:59.500+08:00 == 2026-11-24 15:59:59.500Z
    # 2026-11-25 00:00:00.000+08:00 == 2026-11-24 16:00:00.000Z
    ts_last_half_sec_utc = datetime(2026, 11, 24, 15, 59, 59, 500000, tzinfo=timezone.utc)
    ts_next_day_zero_utc = datetime(2026, 11, 24, 16, 0, 0, 0, tzinfo=timezone.utc)

    summaries = {
        ("H1", "p-ms", "v-ms"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": ts_last_half_sec_utc.isoformat(),
            "status_counts": {"non_compliant": 1},
        },
        ("H1", "p-next", "v-next"): {
            "status": "ready",
            "execution_status": "completed",
            "completed_at": ts_next_day_zero_utc.isoformat(),
            "status_counts": {"non_compliant": 2},
        },
    }
    raw_events = [
        {
            "root_job_id": "job-ms",
            "identity": ("H1", "p-ms", "v-ms"),
            "department": "心内科",
            "finished_at": ts_last_half_sec_utc.isoformat(),
            "items": [{"rule_id": sample_rule_id, "status": "non_compliant"}],
        },
        {
            "root_job_id": "job-next",
            "identity": ("H1", "p-next", "v-next"),
            "department": "心内科",
            "finished_at": ts_next_day_zero_utc.isoformat(),
            "items": [{"rule_id": sample_rule_id, "status": "non_compliant"}],
        },
    ]

    svc = _build_service(records, summaries, events=raw_events)

    # 覆盖 _load_luxian_0609_analytics_events 使用与生产完全一致的 _bound_to_utc / _upper_bound_to_utc 边界判定
    def _filtered_events(
        _session,
        *,
        completed_from=None,
        completed_to=None,
        **kwargs,
    ):
        from_utc = _bound_to_utc(completed_from) if completed_from is not None else None
        to_utc = _upper_bound_to_utc(completed_to) if completed_to is not None else None
        matched = []
        for ev in raw_events:
            ev_dt = datetime.fromisoformat(ev["finished_at"])
            if from_utc is not None and ev_dt < from_utc:
                continue
            if to_utc is not None and ev_dt > to_utc:
                continue
            matched.append(ev)
        return matched, 0

    svc._load_luxian_0609_analytics_events = _filtered_events  # type: ignore[method-assign]

    # 1. 首页今日周期统计：纳入 23:59:59.500，排除次日 00:00:00
    period_res = svc.get_luxian_0609_home_period_stats(
        period="today",
        now=datetime(2026, 11, 24, 23, 59, 59, 600000, tzinfo=_ASIA_SHANGHAI),
    )
    assert period_res["kpis"]["qc_record_total"] == 1
    assert period_res["kpis"]["completed_event_total"] == 1
    assert period_res["kpis"]["defect_total"] == 1

    # 2. 完整分析页（无论是显式 .999999+08:00、带时区整秒 23:59:59+08:00 还是日期控件发出的 naive 23:59:59）：
    #    均纳入 23:59:59.500 且排除次日 00:00:00
    for completed_to in (
        datetime(2026, 11, 24, 23, 59, 59, 999999, tzinfo=_ASIA_SHANGHAI),
        datetime(2026, 11, 24, 23, 59, 59, 0, tzinfo=_ASIA_SHANGHAI),
        datetime(2026, 11, 24, 23, 59, 59),
    ):
        analytics_res = svc.get_luxian_0609_analytics(
            completed_from=datetime(2026, 11, 24, 0, 0, 0, tzinfo=_ASIA_SHANGHAI),
            completed_to=completed_to,
        )
        assert analytics_res["kpis"]["completed_event_total"] == 1
        assert analytics_res["kpis"]["distinct_record_total"] == 1
        assert analytics_res["kpis"]["records_with_non_compliant"] == 1


def test_ordinary_browse_scope_bypasses_events_watermark_cache_on_new_receipt(monkeypatch) -> None:
    """P2 回归：先预热事件缓存再新增第 2 份病例回执（业务库水位不变），首页周期统计应立即计入新增病例与重跑份次。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.services.ordinary_case_owner import OrdinaryBrowseScope
    from app.services.workstation import worklist_service as wl_mod
    from app.services.workstation.worklist_service import (
        WorkstationAggregationService,
        _ASIA_SHANGHAI,
        clear_luxian_0609_analytics_caches,
    )

    clear_luxian_0609_analytics_caches()
    engine = create_engine("sqlite:///:memory:")
    factory = sessionmaker(bind=engine)

    class _ConstantWatermarkWorkspace:
        def _read_luxian_summary_watermark(self, _session):
            return ("constant-watermark", 1)

    svc = WorkstationAggregationService(session_factory=factory)
    svc._custom_qc_workspace_service = _ConstantWatermarkWorkspace()

    scope = OrdinaryBrowseScope(
        institute_id="本院",
        raw_institute="机构号",
        epoch="epoch-1",
    )

    # 验证事件缓存键对 OrdinaryBrowseScope 返回 None，避免受业务库静态水位阻塞。
    with factory() as session:
        assert (
            svc._build_luxian_analytics_events_cache_key(
                session,
                completed_from_utc=None,
                completed_to_utc=None,
                job_id=None,
                institute_id="本院",
                case_scope=scope,
            )
            is None
        )

    # 保持 _is_original_analytics_event_loader 为 True 以真实走过 load_cached_luxian_0609_analytics_events 缓存层。
    visible_identities = {("机构号", "P1", "V1")}
    now_utc = datetime(2026, 11, 24, 6, 0, 0, tzinfo=timezone.utc)
    all_events = [
        {
            "root_job_id": "job-1",
            "identity": ("机构号", "P1", "V1"),
            "department": "心内科",
            "finished_at": now_utc.isoformat(),
            "items": [{"rule_id": "LX0609-01-01-01", "status": "compliant"}],
        },
        {
            "root_job_id": "job-2a",
            "identity": ("机构号", "P2", "V2"),
            "department": "心内科",
            "finished_at": now_utc.isoformat(),
            "items": [{"rule_id": "LX0609-01-01-01", "status": "compliant"}],
        },
        {
            "root_job_id": "job-2b",
            "identity": ("机构号", "P2", "V2"),
            "department": "心内科",
            "finished_at": (now_utc + timedelta(minutes=5)).isoformat(),
            "items": [{"rule_id": "LX0609-01-01-01", "status": "non_compliant"}],
        },
    ]

    def _fake_load_events(self, _session, **kwargs):
        return [ev for ev in all_events if ev["identity"] in visible_identities], 0

    monkeypatch.setattr(
        WorkstationAggregationService,
        "_load_luxian_0609_analytics_events",
        _fake_load_events,
    )
    from app.services import ordinary_case_owner

    monkeypatch.setattr(
        ordinary_case_owner,
        "verified_ordinary_identities",
        lambda _scope, identities: {item for item in identities if item in visible_identities},
    )
    monkeypatch.setattr(
        svc,
        "_load_luxian_home_records",
        lambda _session, **_kwargs: [
            {"institute_id": inst, "patient_id": pat, "visit_id": vis, "department": "心内科"}
            for inst, pat, vis in sorted(visible_identities)
        ],
    )
    monkeypatch.setattr(
        svc,
        "_load_luxian_0609_summaries",
        lambda refs: {
            (r["institute_id"], r["patient_id"], r["visit_id"]): {
                "status": "ready",
                "execution_status": "completed",
                "completed_at": now_utc.isoformat(),
                "status_counts": {"non_compliant": 1 if r["patient_id"] == "P2" else 0},
            }
            for r in refs
        },
    )

    now_sh = datetime(2026, 11, 24, 18, 0, 0, tzinfo=_ASIA_SHANGHAI)
    first = svc.get_luxian_0609_home_period_stats(
        period="today",
        now=now_sh,
        case_scope=scope,
        institute_id="本院",
    )
    assert first["kpis"]["qc_record_total"] == 1
    assert first["kpis"]["qc_completed_total"] == 1
    assert first["kpis"]["completed_event_total"] == 1

    # 业务库水位保持不变，仅补入第 2 份含重跑病例的投递回执。
    visible_identities.add(("机构号", "P2", "V2"))
    second = svc.get_luxian_0609_home_period_stats(
        period="today",
        now=now_sh,
        case_scope=scope,
        institute_id="本院",
    )
    assert second["kpis"]["qc_record_total"] == 2
    assert second["kpis"]["qc_completed_total"] == 2
    assert second["kpis"]["completed_event_total"] == 3
    clear_luxian_0609_analytics_caches()
    engine.dispose()
