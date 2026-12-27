"""第一期（增强版 A）查房驾驶舱与在院批量信号确定性单测（0 LLM）。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from sqlalchemy import create_engine, text

from app.routers import patient_panorama as panorama_router
from app.services import doctor_case_scope as scope_mod
from app.services import ward_round_overview as overview_mod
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
    collect_inpatient_batch_signals_with_status,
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

    # 括号内逗号触发标点回退时也绝不能留下悬挂左括号
    raw_comma = "体温持续升高且波动明显（昨日38.2℃，今日39℃）需要继续密切观察并复查血常规"
    cleaned_comma = _clean_text(raw_comma, max_len=27)
    assert cleaned_comma.count("（") == cleaned_comma.count("）")
    assert cleaned_comma.endswith("…")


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
                "surgery_end_time TEXT, surgery_end_datetime TEXT, operation_end_time TEXT, "
                "surgery_begin_time TEXT, surgery_begin_datetime TEXT, surgery_start_time TEXT, "
                "operation_start_time TEXT, surgery_datetime TEXT, operation_datetime TEXT)"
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
                "('H1', 'P2', 'V1', '2026-12-25 10:00:00', NULL)"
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
                "('H1', 'P2', 'V1', 'T9', 'L9', '已发布', '2026-12-27 10:00:00')"
            )
        )
    # 缺失 exam_item_report / consultation_record / crisis_value_record 时应优雅降级，不报错；
    # 同 visit_id='V1' 的其他患者 P2 严格隔离
    now = datetime(2026, 12, 27, 14, 0, 0)
    signals = collect_inpatient_batch_signals(
        engine=eng,
        cases=[("H1", "P1", "V1")],
        now=now,
        lookback_hours=24,
    )
    key1 = build_overview_case_key("H1", "P1", "V1")
    key2 = build_overview_case_key("H1", "P2", "V1")
    assert key1 == '["H1","P1","V1"]'
    assert key1 in signals
    assert key2 not in signals
    assert signals[key1]["admission_days"] == 8
    assert signals[key1]["post_op_days"] == 3
    # T1 两条同 test_id 去重计 1 份，T2 超过 24h 不计入；缺表的会诊与危急值必须返回 None，不得伪造 0
    assert signals[key1]["new_report_count"] == 1
    assert signals[key1]["new_consultation_count"] is None
    assert signals[key1]["new_critical_count"] is None


def test_inpatient_batch_signals_postgresql_dialect_and_real_cdm_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 P0-1 & P1-3：PostgreSQL 方言下正确传 Connection 给 filter_pg_readable_columns、正确调 clinical_table_sql、匹配真实 cdm.py 列名。"""
    executed_sqls: list[str] = []
    seen_filter_calls: list[tuple[bool, str | None, str]] = []

    real_cdm_rows = {
        "inpat_registration": [
            {"institute_id": "H1", "patient_id": "P1", "visit_id": "1", "admission_datetime": datetime(2026, 12, 20, 8, 0)},
        ],
        "surgery_record": [
            {"institute_id": "H1", "patient_id": "P1", "visit_id": "1", "document_status": "已审核", "surgery_begin_time": datetime(2026, 12, 24, 10, 0)},
        ],
        "anesthesia_record": [
            {"institute_id": "H1", "patient_id": "P1", "visit_id": "1", "document_status": "已审核", "anesthesia_end_datetime": datetime(2026, 12, 25, 16, 0)},
        ],
        "crisis_value_record": [
            {"institute_id": "H1", "patient_id": "P1", "visit_id": "1", "document_status": "已发布", "record_datetime": datetime(2026, 12, 27, 9, 0)},
        ],
    }

    class _FakeRow:
        def __init__(self, data: dict):
            self._mapping = data

    class _FakeConn:
        is_fake_conn = True

        def execute(self, stmt, params=None):
            sql = str(stmt)
            executed_sqls.append(sql)
            for tbl, rows in real_cdm_rows.items():
                if f"cdm.{tbl}" in sql:
                    return [_FakeRow(r) for r in rows]
            return []

    class _FakePgEngine:
        dialect = SimpleNamespace(name="postgresql")

        @contextmanager
        def connect(self):
            yield _FakeConn()

    def _fake_filter(conn, schema, table_name, columns):
        assert getattr(conn, "is_fake_conn", False), "必须传入 Connection 而非 Engine"
        seen_filter_calls.append((True, schema, table_name))
        if table_name not in real_cdm_rows:
            return []
        avail = set(real_cdm_rows[table_name][0].keys())
        return [c for c in columns if c in avail]

    monkeypatch.setattr(overview_mod, "clinical_read_schema", lambda: "cdm")
    monkeypatch.setattr(overview_mod, "filter_pg_readable_columns", _fake_filter)
    monkeypatch.setattr(overview_mod, "clinical_table_sql", lambda table_name: f"cdm.{table_name}")

    signals = collect_inpatient_batch_signals(
        engine=_FakePgEngine(),
        cases=[("H1", "P1", "1")],
        now=datetime(2026, 12, 27, 14, 0, tzinfo=timezone(timedelta(hours=8))),
        lookback_hours=24,
    )
    k = build_overview_case_key("H1", "P1", "1")
    assert signals[k]["admission_days"] == 8
    # anesthesia_record 的 12-25 晚于 surgery_record 的 12-24 -> 术后第 2 天
    assert signals[k]["post_op_days"] == 2
    # crisis_value_record.record_datetime 命中 -> 近24h危急值 1
    assert signals[k]["new_critical_count"] == 1
    assert len(seen_filter_calls) >= 4
    # 校验三坐标精确限定，非裸 visit_id IN
    assert all("institute_id = :i_0 AND patient_id = :p_0 AND visit_id = :v_0" in sql for sql in executed_sqls)


def test_middleware_allows_inpatient_signals_and_isolates_qc_staff_doctor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 P0-2 & P0-4：doctor/dept_qc/dept_director 通过中间件放行；qc_staff+doctor 严禁绕过个人病历范围。"""
    doc_scope = scope_mod.DoctorCaseScope("H1", "心内科", "张医生", (("H1", "P1", "V1"),))
    dept_scope = scope_mod.DepartmentCaseScope("H1", "心内科")
    monkeypatch.setattr(scope_mod, "resolve_doctor_case_scope", lambda uid: doc_scope)
    monkeypatch.setattr(scope_mod, "resolve_department_case_scope", lambda uid: dept_scope)
    monkeypatch.setattr(scope_mod, "resolve_saved_result_department_scope", lambda uid: dept_scope)
    monkeypatch.setattr(scope_mod, "resolve_saved_result_doctor_scope", lambda uid: doc_scope)

    def _make_req():
        return SimpleNamespace(
            url=SimpleNamespace(path="/api/v1/patient-panorama/inpatient-signals"),
            method="POST",
            query_params={},
            path_params={},
            state=SimpleNamespace(),
        )

    # 1. doctor / dept_qc / dept_director 均不得被中间件 403 拦截
    for role, expected_scope in (("doctor", doc_scope), ("dept_qc", dept_scope), ("dept_director", dept_scope)):
        req = _make_req()
        asyncio.run(scope_mod.enforce_doctor_case_access(req, {"id": f"u-{role}", "roles": [role]}))
        assert req.state.case_access_scope is expected_scope

    # 2. qc_staff + doctor 兼任必须挂载 DoctorCaseScope，绝不为 None
    req_combo = _make_req()
    asyncio.run(
        scope_mod.enforce_doctor_case_access(req_combo, {"id": "u-combo", "roles": ["qc_staff", "doctor"]})
    )
    assert req_combo.state.case_access_scope is doc_scope

    # 3. 路由侧 fail-closed：非 full_mgmt 若拿不到 scope 必须 403，不得放行
    monkeypatch.setattr(panorama_router, "get_case_access_scope", lambda req: None)
    monkeypatch.setattr(panorama_router, "get_doctor_case_scope", lambda req: None)
    monkeypatch.setattr(panorama_router, "resolve_saved_result_doctor_scope", lambda uid: None)
    monkeypatch.setattr(
        panorama_router,
        "inspect_institute_scope",
        lambda user: SimpleNamespace(kind="institute", institute_id="H1"),
    )
    with pytest.raises(HTTPException) as exc_info:
        panorama_router._resolve_authorized_inpatient_batch(
            SimpleNamespace(state=SimpleNamespace()),
            {"id": "u-combo", "roles": ["qc_staff", "doctor"]},
            [panorama_router.InpatientSignalCase(institute_id="H1", patient_id="P9", visit_id="V9")],
        )
    assert exc_info.value.status_code == 403


def test_plan_tracking_blocks_canceled_order_preplan_report_and_deferred_consult() -> None:
    """回归 P1-2：取消/停用医嘱、计划前旧报告、建议暂缓会诊均不得误标已开单或已闭环。"""
    end = datetime(2026, 12, 27, 14, 0, 0)
    t_plan = datetime(2026, 12, 26, 9, 0, 0)
    t_before = datetime(2026, 12, 25, 10, 0, 0)
    t_after = datetime(2026, 12, 27, 8, 0, 0)

    tasks = [
        Fact(
            fact_id="c-1",
            kind="上次交代",
            event_time=t_plan,
            sources=(
                _src("senior_course_record", "SR-1", "上级查房", t_plan),
                _src("inpat_nondrug_order", "ORD-C", "胸部CT", t_after, role="followup"),
            ),
            plan_action="复查",
            plan_target="胸部CT",
            plan_date=date(2026, 12, 27),
            plan_state="同名医嘱有取消记录，需核实后续安排",
            local_text="明日复查胸部CT",
        ),
        Fact(
            fact_id="c-2",
            kind="上次交代",
            event_time=t_plan,
            sources=(
                _src("senior_course_record", "SR-1", "上级查房", t_plan),
                _src("inpat_nondrug_order", "ORD-S", "胸部CT", t_after, role="followup"),
            ),
            plan_action="复查",
            plan_target="胸部CT",
            plan_date=date(2026, 12, 27),
            plan_state="已见同名医嘱（已停止），执行待核实",
            local_text="明日复查胸部CT",
        ),
        Fact(
            fact_id="c-3",
            kind="上次交代",
            event_time=t_plan,
            sources=(
                _src("senior_course_record", "SR-1", "上级查房", t_plan),
                _src("labtest_item_report", "LAB-OLD", "血培养", t_before, role="followup"),
            ),
            plan_action="复查",
            plan_target="血培养",
            plan_date=date(2026, 12, 27),
            plan_state="查房前24小时内已有相关培养/病理报告，请核对结果",
            local_text="明日复查血培养",
        ),
        Fact(
            fact_id="c-4",
            kind="上次交代",
            event_time=t_plan,
            sources=(
                _src("senior_course_record", "SR-1", "上级查房", t_plan),
                _src("consultation_record", "CON-DEF", "呼吸科会诊", t_after, role="followup"),
            ),
            plan_action="复查",
            plan_target="胸部CT",
            plan_date=date(2026, 12, 27),
            plan_state="后续会诊对同一事项有建议，关联待核实",
            local_text="明日复查胸部CT",
        ),
    ]
    tracking = build_plan_tracking(tasks=tasks, end=end)
    assert all(item["status"] == "unmatched_so_far" for item in tracking["today_followup"])


def test_new_abnormal_alerts_preserves_same_doc_multi_labs_and_filters_negative() -> None:
    """回归 P1-1 & P2：同一报告单内多条危急值/异常检验全部保留，阴性血培养与正常检查不误报，空 doc_id 会诊不重复。"""
    start = datetime(2026, 12, 26, 9, 0, 0)
    end = datetime(2026, 12, 27, 14, 0, 0)
    t_lab = datetime(2026, 12, 27, 8, 30, 0)
    t_con = datetime(2026, 12, 27, 10, 0, 0)
    facts = [
        Fact(
            fact_id="lab-k",
            kind="检验",
            event_time=t_lab,
            sources=(_src("labtest_item_report", "RPT-001", "急诊生化", t_lab),),
            display_name="血钾",
            value_raw="6.8",
            unit="mmol/L",
            flag="HH",
            is_abnormal=True,
        ),
        Fact(
            fact_id="lab-glu",
            kind="检验",
            event_time=t_lab,
            sources=(_src("labtest_item_report", "RPT-001", "急诊生化", t_lab),),
            display_name="血糖",
            value_raw="1.8",
            unit="mmol/L",
            flag="LL",
            is_abnormal=True,
        ),
        Fact(
            fact_id="lab-cr",
            kind="检验",
            event_time=t_lab,
            sources=(_src("labtest_item_report", "RPT-001", "急诊生化", t_lab),),
            display_name="肌酐",
            value_raw="450",
            unit="μmol/L",
            flag="H",
            is_abnormal=True,
        ),
        Fact(
            fact_id="lab-hb",
            kind="检验",
            event_time=t_lab,
            sources=(_src("labtest_item_report", "RPT-001", "急诊生化", t_lab),),
            display_name="血红蛋白",
            value_raw="58",
            unit="g/L",
            flag="L",
            is_abnormal=True,
        ),
        # 阴性血培养应过滤
        Fact(
            fact_id="lab-neg-micro",
            kind="检验",
            event_time=t_lab,
            sources=(_src("labtest_item_report", "RPT-002", "血培养", t_lab),),
            display_name="血培养",
            value_raw="培养5日无细菌生长",
            is_abnormal=False,
            is_notable=False,
        ),
        # 正常检查应过滤
        Fact(
            fact_id="exam-normal",
            kind="检查",
            event_time=t_lab,
            sources=(_src("exam_item_report", "EX-001", "心电图", t_lab),),
            display_name="心电图",
            local_text="窦性心律，未见明显异常",
            is_abnormal=False,
            is_notable=False,
        ),
        # 空 doc_id 会诊
        Fact(
            fact_id="con-fact-1",
            kind="会诊",
            event_time=t_con,
            sources=(_src("consultation_record", "", "心内科会诊", t_con),),
            display_name="心内科会诊",
            local_text="建议继续观察",
        ),
    ]
    events = [
        Event(
            table="consultation_record",
            row={"document_id": "", "document_title": "心内科会诊", "record_content": "建议继续观察"},
            time=t_con,
            visible=t_con,
            is_round=False,
        )
    ]
    alerts = build_new_abnormal_alerts(facts=facts, events=events, start=start, end=end)
    titles = [a["title"] for a in alerts]
    assert "血钾" in titles and "血糖" in titles
    assert "肌酐" in titles and "血红蛋白" in titles
    assert "血培养" not in titles
    assert "心电图" not in titles
    assert titles.count("心内科会诊") == 1


def test_clinical_timers_stopped_future_planned_end_stat_order_and_replay_safety() -> None:
    """回归 P1-4 & P2：已停用带未来 planned_end、一次性临时医嘱不误报在用天数；aware end 与 replay 安全。"""
    admission = datetime(2026, 12, 20, 9, 0, 0)
    end_aware = datetime(2026, 12, 27, 14, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    rows = {
        "surgery_record": [
            {"document_id": "S1", "surgery_name": "首次手术", "surgery_begin_time": "2026-12-22 10:00:00"},
        ],
        "anesthesia_record": [
            {"document_id": "A2", "anesthesia_end_datetime": "2026-12-25 14:00:00"},
        ],
        "inpat_drug_order": [
            # 已停止但计划结束日在未来 -> 严禁报在用
            {
                "order_id": "ORD-1",
                "generic_name": "美罗培南",
                "order_status": "已停止",
                "planned_start_datetime": "2026-12-20 12:00:00",
                "planned_end_datetime": "2026-12-30 12:00:00",
            },
            # 7天前一次性临时医嘱 -> 严禁报连续在用第8天
            {
                "order_id": "ORD-2",
                "generic_name": "万古霉素",
                "repeat_indicator": "临时",
                "order_status": "已执行",
                "planned_start_datetime": "2026-12-20 12:00:00",
            },
        ],
    }
    events = [
        Event(
            table="daily_course_record",
            row={"document_id": "DC-1", "document_title": "主治医师查房记录"},
            time=datetime(2026, 12, 27, 9, 0, 0),
            visible=datetime(2026, 12, 27, 9, 0, 0),
            is_round=True,
        ),
    ]
    timers = build_clinical_timers(admission=admission, end=end_aware, rows=rows, events=events, replay=True)
    by_key = {t["key"]: t for t in timers}
    assert "key_antimicrobial_days" not in by_key
    # 跨表取最新手术（12-25 麻醉记录晚于 12-22 手术记录）-> 术后第 2 天
    assert by_key["post_op_days"]["days"] == 2
    # 回放模式文案用“当日”而非“今日”
    assert by_key["since_senior_round"]["value_text"] == "当日已有上级查房"


def test_r2_adversarial_regressions_positive_exam_esbl_stopped_orders_sqlite_cdm_and_tri_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """二轮对抗复验回归：局部正常+阳性CT与ESBL阴性培养绝不漏报；停止/多条撤单不误报已开单；真实cdm表SQLite正常；tri_key纵深防御生效；回放倒签医嘱不穿越。"""
    start = datetime(2026, 12, 26, 9, 0, 0)
    end = datetime(2026, 12, 27, 14, 0, 0)
    t_now = datetime(2026, 12, 27, 10, 0, 0)

    # 1. P0-1: 局部“未见明显异常”+阳性实变CT & ESBL阴性大肠埃希菌血培养必须保留！
    facts = [
        Fact(
            fact_id="ex-pos",
            kind="检查",
            event_time=t_now,
            sources=(_src("exam_item_report", "EX-POS", "胸部CT平扫", t_now),),
            display_name="胸部CT平扫",
            local_text="心影大小形态未见明显异常，右肺下叶可见高密度实变影伴右侧胸腔积液",
            is_abnormal=False,
        ),
        Fact(
            fact_id="micro-esbl",
            kind="检验",
            event_time=t_now,
            sources=(_src("labtest_item_report", "M-ESBL", "血培养及鉴定", t_now),),
            display_name="血培养及鉴定",
            value_raw="大肠埃希菌（ESBL阴性）",
            local_text="大肠埃希菌（ESBL阴性）",
            is_abnormal=False,
        ),
    ]
    alerts = build_new_abnormal_alerts(facts=facts, events=[], start=start, end=end)
    alert_titles = [a["title"] for a in alerts]
    assert "胸部CT平扫" in alert_titles
    assert "血培养及鉴定" in alert_titles

    # 2. P1-2: order_status="停止" 及多条均已取消/停止的同名医嘱绝不判为 ordered_pending_result
    t_plan = datetime(2026, 12, 26, 9, 0, 0)
    t_ord = datetime(2026, 12, 27, 8, 0, 0)
    multi_events = [
        Event(
            table="inpat_nondrug_order",
            row={"order_id": "O1", "order_status": "已取消"},
            time=t_ord,
            visible=t_ord,
            is_round=False,
        ),
        Event(
            table="inpat_nondrug_order",
            row={"order_id": "O2", "order_status": "停止"},
            time=t_ord,
            visible=t_ord,
            is_round=False,
        ),
    ]
    tasks = [
        Fact(
            fact_id="stop-plain",
            kind="上次交代",
            event_time=t_plan,
            sources=(
                _src("senior_course_record", "SR-1", "上级查房", t_plan),
                _src("inpat_nondrug_order", "O2", "胸部CT", t_ord, role="followup"),
            ),
            plan_action="复查",
            plan_target="胸部CT",
            plan_date=date(2026, 12, 27),
            plan_state="已见同名医嘱（停止），执行待核实",
            local_text="明日复查胸部CT",
        ),
        Fact(
            fact_id="multi-canceled",
            kind="上次交代",
            event_time=t_plan,
            sources=(
                _src("senior_course_record", "SR-1", "上级查房", t_plan),
                _src("inpat_nondrug_order", "O1", "胸部CT", t_ord, role="followup"),
                _src("inpat_nondrug_order", "O2", "胸部CT", t_ord, role="followup"),
            ),
            plan_action="复查",
            plan_target="胸部CT",
            plan_date=date(2026, 12, 27),
            plan_state="同名记录 2 条，关联待核实",
            local_text="明日复查胸部CT",
        ),
    ]
    tracking = build_plan_tracking(tasks=tasks, end=end, events=multi_events)
    assert all(item["status"] == "unmatched_so_far" for item in tracking["today_followup"])

    # 3. P1-4: 真实 cdm.py SQLAlchemy 建模的 SQLite 内存库应按真实列交集查通全部信号
    from app.database.models.cdm import (
        CrisisValueRecord,
        InpatRegistration,
        LabtestItemReport,
        SurgeryRecord,
    )

    cdm_eng = create_engine("sqlite:///:memory:")
    for model in (InpatRegistration, SurgeryRecord, LabtestItemReport, CrisisValueRecord):
        model.__table__.create(cdm_eng)
    with cdm_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                admission_datetime=datetime(2026, 12, 20, 8, 0),
            )
        )
        conn.execute(
            SurgeryRecord.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="SURG-1",
                surgery_begin_time=datetime(2026, 12, 24, 10, 0),
            )
        )
        conn.execute(
            LabtestItemReport.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="LAB-1",
                test_id="T-1",
                report_time=datetime(2026, 12, 27, 9, 0),
            )
        )
        conn.execute(
            CrisisValueRecord.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="CV-1",
                record_datetime=datetime(2026, 12, 27, 11, 0),
            )
        )
    cdm_sig = collect_inpatient_batch_signals(
        engine=cdm_eng,
        cases=[("H1", "P1", "V1")],
        now=end,
        lookback_hours=24,
    )
    k = build_overview_case_key("H1", "P1", "V1")
    assert cdm_sig[k]["admission_days"] == 8
    assert cdm_sig[k]["post_op_days"] == 3
    assert cdm_sig[k]["new_report_count"] == 1
    assert cdm_sig[k]["new_critical_count"] == 1

    # 4. P1-3: _resolve_authorized_tri_key 对 qc_staff+doctor 兼任在无 scope 时 fail-closed 403
    monkeypatch.setattr(panorama_router, "get_case_access_scope", lambda req: None)
    monkeypatch.setattr(panorama_router, "get_doctor_case_scope", lambda req: None)
    monkeypatch.setattr(panorama_router, "resolve_saved_result_doctor_scope", lambda uid: None)
    monkeypatch.setattr(
        panorama_router,
        "inspect_institute_scope",
        lambda user: SimpleNamespace(kind="institute", institute_id="H1"),
    )
    with pytest.raises(HTTPException) as exc_tri:
        panorama_router._resolve_authorized_tri_key(
            SimpleNamespace(state=SimpleNamespace()),
            {"id": "u-combo", "roles": ["qc_staff", "doctor"], "institute_id": "H1"},
            visit_id="V2",
            patient_id="P2",
            institute_id="H1",
        )
    assert exc_tri.value.status_code == 403

    # 5. P2-2: replay 模式下 prescribed_datetime >= end 的倒签医嘱绝不穿越计入
    timers = build_clinical_timers(
        admission=datetime(2026, 12, 20, 8, 0),
        end=end,
        rows={
            "inpat_drug_order": [
                {
                    "order_id": "ORD-FUTURE-RX",
                    "generic_name": "美罗培南",
                    "order_status": "执行",
                    "prescribed_datetime": "2026-12-27 16:00:00",
                    "planned_start_datetime": "2026-12-26 10:00:00",
                }
            ]
        },
        events=[],
        replay=True,
    )
    assert all(t["key"] != "key_antimicrobial_days" for t in timers)


def test_inpatient_batch_signals_db_timeout_and_partial_failure_never_fake_zero() -> None:
    """回归 Codex 复审阻塞项 1：数据库超时或部分表异常时必须显式返回 unavailable/partial 与 None，绝不伪造 0 异常。"""

    # 1. 全表查询超时 -> signal_status == 'unavailable'，所有计数为 None（严禁返回 0）
    class _TimeoutEngine:
        dialect = SimpleNamespace(name="postgresql")

        def connect(self):
            raise RuntimeError("statement timeout")

    res_all_fail = collect_inpatient_batch_signals_with_status(
        engine=_TimeoutEngine(),
        cases=[("H1", "P1", "V1")],
        now=datetime(2026, 12, 27, 14, 0, 0),
        lookback_hours=24,
    )
    k = build_overview_case_key("H1", "P1", "V1")
    assert res_all_fail.signal_status == "unavailable"
    assert len(res_all_fail.failed_sources) == 8
    assert res_all_fail.signals[k]["new_report_count"] is None
    assert res_all_fail.signals[k]["new_consultation_count"] is None
    assert res_all_fail.signals[k]["new_critical_count"] is None
    assert res_all_fail.signals[k]["admission_days"] is None
    assert res_all_fail.signals[k]["post_op_days"] is None

    # 2. 部分来源失败（危急值表超时，检验报告正常）-> signal_status == 'partial'，危急值必须为 None
    class _PartialRow:
        def __init__(self, data: dict):
            self._mapping = data

    class _PartialConn:
        def execute(self, stmt, params=None):
            sql = str(stmt)
            if "crisis_value_record" in sql:
                raise RuntimeError("crisis query timeout")
            if "labtest_item_report" in sql:
                return [
                    _PartialRow(
                        {
                            "institute_id": "H1",
                            "patient_id": "P1",
                            "visit_id": "V1",
                            "test_id": "T1",
                            "document_id": "L1",
                            "report_status": "已发布",
                            "report_time": datetime(2026, 12, 27, 10, 0, 0),
                        }
                    )
                ]
            return []

    class _PartialEngine:
        dialect = SimpleNamespace(name="sqlite")

        @contextmanager
        def connect(self):
            yield _PartialConn()

    # 用 monkeypatch 替代 inspect 复杂性：直接通过真实 SQLite 建表 + 拦截 crisis 查询更可靠
    from app.database.models.cdm import InpatRegistration, LabtestItemReport

    eng = create_engine("sqlite:///:memory:")
    for model in (InpatRegistration, LabtestItemReport):
        model.__table__.create(eng)
    with eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                admission_datetime=datetime(2026, 12, 20, 8, 0),
            )
        )
        conn.execute(
            LabtestItemReport.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="LAB-1",
                test_id="T1",
                report_time=datetime(2026, 12, 27, 10, 0),
            )
        )

    orig_query = overview_mod._query_batch_rows

    def _query_with_crisis_timeout(engine_arg, *, schema, table_name, candidate_columns, cases, **kwargs):
        if table_name == "crisis_value_record":
            return [], "error"
        return orig_query(
            engine_arg,
            schema=schema,
            table_name=table_name,
            candidate_columns=candidate_columns,
            cases=cases,
            **kwargs,
        )

    overview_mod._query_batch_rows = _query_with_crisis_timeout  # type: ignore[assignment]
    try:
        res_partial = collect_inpatient_batch_signals_with_status(
            engine=eng,
            cases=[("H1", "P1", "V1")],
            now=datetime(2026, 12, 27, 14, 0, 0),
            lookback_hours=24,
        )
    finally:
        overview_mod._query_batch_rows = orig_query  # type: ignore[assignment]

    assert res_partial.signal_status == "partial"
    assert "危急值记录" in res_partial.unavailable_sources
    assert res_partial.signals[k]["admission_days"] == 8
    assert res_partial.signals[k]["new_report_count"] == 1
    assert res_partial.signals[k]["new_critical_count"] is None
    assert res_partial.metric_availability["new_critical"] is False
    assert res_partial.metric_availability["new_consultation"] is False
    assert res_partial.metric_availability["post_op"] is False


def test_inpatient_signals_only_consultation_ok_vs_all_tables_genuine_zero() -> None:
    """回归 Codex R3 反例与正常 0 值对照：
    1. 仅会诊表正常、其余 7 张表缺失时，会诊正常计数，危急值/报告/术后/入院均为不可用（None / False）；
    2. 8 张真实 CDM 表全部正常且确实无近期记录时，返回 signal_status='ok' 与真实 0 值。
    """
    from app.database.models.cdm import (
        AnesthesiaRecord,
        ConsultationRecord,
        CrisisValueRecord,
        ExamItemReport,
        InpatRegistration,
        LabtestItemReport,
        PathologyExamReport,
        SurgeryRecord,
    )

    now = datetime(2026, 12, 27, 14, 0, 0)
    k = build_overview_case_key("H1", "P1", "V1")

    # 1. 反例：仅会诊表存在且有 1 条近 24h 会诊，其余 7 表全部缺失
    eng_consult_only = create_engine("sqlite:///:memory:")
    ConsultationRecord.__table__.create(eng_consult_only)
    with eng_consult_only.begin() as conn:
        conn.execute(
            ConsultationRecord.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="CON-ONLY-1",
                record_time=datetime(2026, 12, 27, 10, 0, 0),
            )
        )
    res_only_consult = collect_inpatient_batch_signals_with_status(
        engine=eng_consult_only,
        cases=[("H1", "P1", "V1")],
        now=now,
        lookback_hours=24,
    )
    assert res_only_consult.signal_status == "partial"
    assert res_only_consult.signals[k]["new_consultation_count"] == 1
    assert res_only_consult.signals[k]["new_report_count"] is None
    assert res_only_consult.signals[k]["new_critical_count"] is None
    assert res_only_consult.signals[k]["post_op_days"] is None
    assert res_only_consult.signals[k]["admission_days"] is None
    assert res_only_consult.metric_availability == {
        "admission": False,
        "post_op": False,
        "new_report": False,
        "new_consultation": True,
        "new_critical": False,
    }

    # 2. 对照：全部 8 张真实 CDM 表均正常，且确实没有任何近期报告/会诊/危急值/手术 -> 诚实返回 0
    eng_all_ok = create_engine("sqlite:///:memory:")
    for model in (
        InpatRegistration,
        SurgeryRecord,
        AnesthesiaRecord,
        LabtestItemReport,
        ExamItemReport,
        PathologyExamReport,
        ConsultationRecord,
        CrisisValueRecord,
    ):
        model.__table__.create(eng_all_ok)
    with eng_all_ok.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                admission_datetime=datetime(2026, 12, 20, 8, 0, 0),
            )
        )
    res_zero = collect_inpatient_batch_signals_with_status(
        engine=eng_all_ok,
        cases=[("H1", "P1", "V1")],
        now=now,
        lookback_hours=24,
    )
    assert res_zero.signal_status == "ok"
    assert res_zero.unavailable_sources == ()
    assert res_zero.signals[k]["admission_days"] == 8
    assert res_zero.signals[k]["post_op_days"] is None
    assert res_zero.signals[k]["new_report_count"] == 0
    assert res_zero.signals[k]["new_consultation_count"] == 0
    assert res_zero.signals[k]["new_critical_count"] == 0
    assert res_zero.metric_availability == {
        "admission": True,
        "post_op": True,
        "new_report": True,
        "new_consultation": True,
        "new_critical": True,
    }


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
