"""第一期（增强版 A）查房驾驶舱与在院批量信号确定性单测（0 LLM）。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

from app.routers import patient_panorama as panorama_router
from app.services.ward_round_briefing.ai_briefing import _clean_text
from app.services.ward_round_briefing.cockpit import (
    build_clinical_timers,
    build_new_abnormal_alerts,
    build_plan_tracking,
)
from app.services.ward_round_briefing.model import Fact, SourceRef
from app.services.ward_round_briefing.sources import Event
from app.services.ward_round_overview import (
    build_overview_case_key,
    collect_inpatient_batch_signals,
)


def _src(table: str, doc_id: str, title: str, when: datetime, role: str = "current") -> SourceRef:
    return SourceRef(
        table=table,
        document_id=doc_id,
        title=title,
        event_time=when,
        visible_time=when,
        role=role,  # type: ignore[arg-type]
    )


def test_clinical_timers_authoritative_only_and_neutral_tones() -> None:
    admission = datetime(2026, 12, 20, 9, 0, 0)
    end = datetime(2026, 12, 27, 14, 0, 0)
    rows = {
        "surgery_record": [
            # 已撤销手术记录应忽略
            {
                "document_id": "SURG-CANCEL",
                "surgery_name": "误录手术",
                "document_status": "已撤销",
                "surgery_end_time": "2026-12-26 10:00:00",
            },
            # 合法有效手术记录 -> 术后第 3 天
            {
                "document_id": "SURG-1",
                "surgery_name": "腹腔镜结肠切除术",
                "document_status": "已审核",
                "surgery_end_time": "2026-12-24 15:30:00",
            },
        ],
        "inpat_drug_order": [
            # 已停用抗菌药不计入在用
            {
                "order_id": "ORD-STOP",
                "generic_name": "美罗培南",
                "order_status": "已停止",
                "planned_start_datetime": "2026-12-20 12:00:00",
                "stop_datetime": "2026-12-22 12:00:00",
            },
            # 在用重点抗菌药 -> 第 4 天
            {
                "order_id": "ORD-ACTIVE",
                "generic_name": "万古霉素",
                "order_status": "执行",
                "planned_start_datetime": "2026-12-24 18:00:00",
            },
        ],
    }
    events = [
        Event(
            table="senior_course_record",
            row={"document_id": "SR-1", "document_title": "主任医师查房记录"},
            time=datetime(2026, 12, 25, 9, 0, 0),
            visible=datetime(2026, 12, 25, 9, 0, 0),
            is_round=True,
        ),
        Event(
            table="consultation_record",
            row={"document_id": "CON-1", "document_title": "心内科会诊记录"},
            time=datetime(2026, 12, 26, 11, 0, 0),
            visible=datetime(2026, 12, 26, 11, 0, 0),
            is_round=False,
        ),
    ]

    timers = build_clinical_timers(admission=admission, end=end, rows=rows, events=events)
    by_key = {t["key"]: t for t in timers}

    assert by_key["admission_days"]["value_text"] == "住院第 8 天"
    assert by_key["post_op_days"]["value_text"] == "术后第 3 天"
    assert by_key["since_senior_round"]["value_text"] == "距上次上级查房 2 天"
    assert "万古霉素" in by_key["key_antimicrobial_days"]["value_text"]
    assert by_key["key_antimicrobial_days"]["days"] == 4
    assert by_key["since_consultation"]["value_text"] == "距上次会诊 1 天"
    # 严禁编造临床超期红标
    assert all(t["tone"] in {"neutral", "info"} for t in timers)


def test_clinical_timers_omit_when_no_reliable_timestamp() -> None:
    end = datetime(2026, 12, 27, 14, 0, 0)
    rows = {
        "surgery_record": [{"document_id": "SURG-NOTIME", "surgery_name": "待定手术"}],
        "inpat_drug_order": [],
    }
    timers = build_clinical_timers(admission=None, end=end, rows=rows, events=[])
    assert timers == ()


def test_plan_tracking_four_honest_states_and_today_tomorrow_split() -> None:
    end = datetime(2026, 12, 27, 14, 0, 0)
    t_origin = datetime(2026, 12, 26, 9, 0, 0)
    t_follow = datetime(2026, 12, 27, 8, 30, 0)

    # 1. 有报告匹配 -> evidence_matched
    f_matched = Fact(
        fact_id="plan-1",
        kind="上次交代",
        event_time=t_origin,
        sources=(
            _src("senior_course_record", "SR-1", "主任医师查房记录", t_origin),
            _src("labtest_item_report", "LAB-1", "血常规", t_follow, role="followup"),
        ),
        plan_action="复查",
        plan_target="血常规",
        plan_modality="definite",
        plan_date=date(2026, 12, 27),
        plan_state="同名申请已有报告，评估情况待核实",
        local_text="明日复查血常规",
    )
    # 2. 已开单待结果 -> ordered_pending_result
    f_ordered = Fact(
        fact_id="plan-2",
        kind="上次交代",
        event_time=t_origin,
        sources=(
            _src("senior_course_record", "SR-1", "主任医师查房记录", t_origin),
            _src("labtest_master", "", "检验申请", t_follow, role="followup"),
        ),
        plan_action="复查",
        plan_target="肝功",
        plan_modality="definite",
        plan_date=date(2026, 12, 27),
        plan_state="已见同名申请，暂未匹配到报告",
        local_text="明日复查肝肾功能",
    )
    # 3. 仅有无关新病程，无匹配医嘱/报告 -> 必须保持 unmatched_so_far（绝不自动核销）
    f_unmatched = Fact(
        fact_id="plan-3",
        kind="上次交代",
        event_time=t_origin,
        sources=(
            _src("senior_course_record", "SR-1", "主任医师查房记录", t_origin),
            _src("daily_course_record", "DC-UNREL", "日常病程记录", t_follow, role="followup"),
        ),
        plan_action="完善",
        plan_target="胸部CT",
        plan_modality="definite",
        plan_date=date(2026, 12, 27),
        plan_state="",
        local_text="完善胸部CT",
    )
    # 4. 明日计划 -> tomorrow_plan
    f_tomorrow = Fact(
        fact_id="plan-4",
        kind="上次交代",
        event_time=datetime(2026, 12, 27, 9, 0, 0),
        sources=(_src("daily_course_record", "DC-2", "日常病程记录", datetime(2026, 12, 27, 9, 0, 0)),),
        plan_action="复查",
        plan_target="电解质",
        plan_modality="definite",
        plan_date=date(2026, 12, 28),
        plan_state="",
        local_text="明日复查电解质",
    )

    tracking = build_plan_tracking(tasks=[f_unmatched, f_ordered, f_matched, f_tomorrow], end=end)
    assert [i["item_id"] for i in tracking["today_followup"]] == ["plan-1", "plan-2", "plan-3"]
    assert [i["status"] for i in tracking["today_followup"]] == [
        "evidence_matched",
        "ordered_pending_result",
        "unmatched_so_far",
    ]
    assert [i["item_id"] for i in tracking["tomorrow_plan"]] == ["plan-4"]
    assert tracking["data_updated_at"] == "2026-12-27T14:00:00"


def test_new_abnormal_alerts_prioritizes_critical_pathology_micro_consult_exam() -> None:
    start = datetime(2026, 12, 26, 9, 0, 0)
    end = datetime(2026, 12, 27, 14, 0, 0)
    facts = [
        Fact(
            fact_id="f-lab",
            kind="检验",
            event_time=datetime(2026, 12, 27, 10, 0, 0),
            sources=(_src("labtest_item_report", "L1", "肌酐", datetime(2026, 12, 27, 10, 0, 0)),),
            display_name="肌酐",
            value_raw="132",
            unit="μmol/L",
            flag="H",
            is_abnormal=True,
            is_comparable=True,
            previous_value="98",
        ),
        Fact(
            fact_id="f-crit",
            kind="危急值",
            event_time=datetime(2026, 12, 27, 8, 0, 0),
            sources=(_src("crisis_value_record", "CV1", "危急值记录", datetime(2026, 12, 27, 8, 0, 0)),),
            display_name="血钾 2.7 mmol/L",
            local_text="血钾 2.7 mmol/L（PL）",
        ),
        Fact(
            fact_id="f-micro",
            kind="检验",
            event_time=datetime(2026, 12, 27, 9, 0, 0),
            sources=(_src("labtest_item_report", "M1", "血培养", datetime(2026, 12, 27, 9, 0, 0)),),
            display_name="血培养及药敏",
            value_raw="大肠埃希菌阳性",
            is_abnormal=True,
        ),
    ]
    events = [
        Event(
            table="consultation_record",
            row={"document_id": "CON-2", "document_title": "呼吸内科会诊", "record_content": "建议调整抗感染方案。"},
            time=datetime(2026, 12, 27, 11, 0, 0),
            visible=datetime(2026, 12, 27, 11, 0, 0),
            is_round=False,
        )
    ]
    alerts = build_new_abnormal_alerts(facts=facts, events=events, start=start, end=end)
    assert [a["category"] for a in alerts] == [
        "critical_value",
        "micro_culture",
        "consultation_opinion",
        "abnormal_lab",
    ]
    assert alerts[0]["sources"] and alerts[0]["data_updated_at"] == "2026-12-27T14:00:00"


def test_clean_text_avoids_dangling_open_parenthesis() -> None:
    raw = "病程/检查提示：夜间静息状态下呼吸平稳，指脉氧饱和度SpO2 96%（未吸氧状态下测得，波动于95%-97%之间）。"
    cleaned = _clean_text(raw, max_len=38)
    assert "（" not in cleaned
    assert cleaned.endswith("…")
    assert "96%" in cleaned


def test_inpatient_batch_signals_isolation_and_graceful_skip() -> None:
    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE inpat_registration ("
                "institute_id TEXT, patient_id TEXT, visit_id TEXT, admission_datetime TEXT, admission_time TEXT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE surgery_record ("
                "institute_id TEXT, patient_id TEXT, visit_id TEXT, document_status TEXT, status TEXT, "
                "surgery_end_time TEXT, operation_end_time TEXT, surgery_start_time TEXT, operation_start_time TEXT, "
                "surgery_datetime TEXT, operation_datetime TEXT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE labtest_item_report ("
                "institute_id TEXT, patient_id TEXT, visit_id TEXT, test_id TEXT, document_id TEXT, "
                "report_status TEXT, document_status TEXT, exam_result_status TEXT, report_time TEXT, report_datetime TEXT)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO inpat_registration VALUES "
                "('H1', 'P1', 'V1', '2026-12-20 08:00:00', NULL),"
                "('H1', 'P2', 'V2', '2026-12-25 10:00:00', NULL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO surgery_record (institute_id, patient_id, visit_id, document_status, surgery_end_time) VALUES "
                "('H1', 'P1', 'V1', '已审核', '2026-12-24 16:00:00'),"
                "('H1', 'P1', 'V1', '已撤销', '2026-12-26 16:00:00')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO labtest_item_report (institute_id, patient_id, visit_id, test_id, document_id, report_status, report_time) VALUES "
                "('H1', 'P1', 'V1', 'T1', 'L1', '已发布', '2026-12-27 09:00:00'),"
                "('H1', 'P1', 'V1', 'T1', 'L2', '已发布', '2026-12-27 09:00:00'),"
                "('H1', 'P1', 'V1', 'T2', 'L3', '已发布', '2026-12-25 09:00:00'),"
                "('H1', 'P2', 'V2', 'T9', 'L9', '已发布', '2026-12-27 10:00:00')"
            )
        )
    # 缺失 exam_item_report / consultation_record / crisis_value_record 时应优雅降级，不报错
    now = datetime(2026, 12, 27, 14, 0, 0)
    signals = collect_inpatient_batch_signals(
        engine=eng,
        cases=[("H1", "P1", "V1")],
        now=now,
        lookback_hours=24,
    )
    key1 = build_overview_case_key("H1", "P1", "V1")
    key2 = build_overview_case_key("H1", "P2", "V2")
    assert key1 in signals
    assert key2 not in signals
    assert signals[key1]["admission_days"] == 8
    assert signals[key1]["post_op_days"] == 3
    # T1 两条同 test_id 去重计 1 份，T2 超过 24h 不计入
    assert signals[key1]["new_report_count"] == 1
    assert signals[key1]["new_consultation_count"] == 0
    assert signals[key1]["new_critical_count"] == 0


def test_inpatient_signals_scope_title_honesty_and_filtering(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeScope:
        def __init__(self, allowed: set[tuple[str, str, str]], *, dept: bool = False):
            self.allowed = allowed
            self.dept = dept

        def require_case(self, iid: str, pid: str, vid: str) -> None:
            if (iid, pid, vid) not in self.allowed:
                from fastapi import HTTPException

                raise HTTPException(status_code=403, detail="forbidden")

    cases = [
        panorama_router.InpatientSignalCase(institute_id="H1", patient_id="P1", visit_id="V1"),
        panorama_router.InpatientSignalCase(institute_id="H1", patient_id="P2", visit_id="V2"),
    ]

    # 1. 医生仅见自己归属范围 -> "我的在院患者" 且越权病例被剔除
    doc_scope = _FakeScope({("H1", "P1", "V1")}, dept=False)
    monkeypatch.setattr(panorama_router, "get_case_access_scope", lambda req: doc_scope)
    monkeypatch.setattr(panorama_router, "is_department_case_scope", lambda sc: getattr(sc, "dept", False))
    monkeypatch.setattr(
        panorama_router,
        "inspect_institute_scope",
        lambda user: SimpleNamespace(kind="global", institute_id=None),
    )
    req = SimpleNamespace(state=SimpleNamespace())
    authorized, title = panorama_router._resolve_authorized_inpatient_batch(
        req, {"id": "doc-1", "roles": ["doctor"]}, cases
    )
    assert title == "我的在院患者"
    assert authorized == [("H1", "P1", "V1")]

    # 2. 科室质控角色 -> "科室在院患者"
    dept_scope = _FakeScope({("H1", "P1", "V1"), ("H1", "P2", "V2")}, dept=True)
    monkeypatch.setattr(panorama_router, "get_case_access_scope", lambda req: dept_scope)
    authorized_d, title_d = panorama_router._resolve_authorized_inpatient_batch(
        req, {"id": "dq-1", "roles": ["dept_qc"]}, cases
    )
    assert title_d == "科室在院患者"
    assert len(authorized_d) == 2

    # 3. 管理员/演示角色无个人管床归属 -> 诚实展示 "在院患者速览"
    monkeypatch.setattr(panorama_router, "get_case_access_scope", lambda req: None)
    monkeypatch.setattr(panorama_router, "get_doctor_case_scope", lambda req: None)
    authorized_a, title_a = panorama_router._resolve_authorized_inpatient_batch(
        req, {"id": "admin-1", "roles": ["admin"]}, cases
    )
    assert title_a == "在院患者速览"
    assert len(authorized_a) == 2
