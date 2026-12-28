"""AI 管床助手 V1.1 后端核心基座单元测试（WP1 · 0 LLM）。

覆盖范围：
1. Alembic 20261228_000069 迁移结构检查（3 表、约束、索引、完整 downgrade）与 ORM SQLite 建表。
2. 权限矩阵与安全护栏（dept_qc 写 403 / 读放行、qc_staff/coder/reviewer 403、演示账号放行、
   qc_staff+doctor 兼任强制 DoctorCaseScope 隔离、中间件 enforce_doctor_case_access、跨账号/跨源隔离）。
3. 突破 20 例全量 SQL GROUP BY 下推聚合（28 例实测 + >200 例截断提示 + 校验 SQL 侧含 GROUP BY）。
4. PR #283 R3 分源降级：仅会诊可用反例（绝不伪造 0）+ 全表可用真实 0 对照 + 全源超时 unavailable。
5. 双时间戳迟到同步检测（同步晚于临床 >2h 被窗口捕获且标 is_late_sync=True，仍按临床时间展示排序）。
6. 个人状态/水位线/草稿乐观锁冲突（409）/待办幂等防重、延至明日、禁止系统自动核销、口径一致统计。
7. 三类确定性工作清单（早查房 unavailable 阻断、SBAR 尊重医生手写 R 栏与排序、明日 6 类分组与 plain_text）。
8. FastAPI 路由端到端响应格式（success_response）与角色拦截验证。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from types import SimpleNamespace

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import get_current_user
from app.database.models.cdm import (
    AdmissionRecord,
    AnesthesiaRecord,
    ConsultationRecord,
    CrisisValueRecord,
    Diagnosis,
    ExamItemReport,
    InpatRegistration,
    LabtestItemReport,
    PathologyExamReport,
    SurgeryRecord,
)
from app.database.models.ward_assistant import (
    create_ward_assistant_tables,
)
from app.routers import ward_assistant as ward_router
from app.services import doctor_case_scope as scope_mod
from app.services.ward_assistant import access as access_mod
from app.services.ward_assistant import roster_aggregator as roster_mod
from app.services.ward_assistant import state_store as store_mod
from app.services.ward_assistant import worklist_service as worklist_mod
from app.services.ward_round_overview import build_overview_case_key

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION_PATH = (
    _BACKEND_ROOT / "alembic" / "versions" / "20261228_000069_ward_assistant_v11.py"
)


def _make_state_session():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    create_ward_assistant_tables(eng)
    SessionCls = sessionmaker(bind=eng, autocommit=False, autoflush=False)
    return eng, SessionCls


def _create_all_cdm_tables(eng):
    for model in (
        InpatRegistration,
        AdmissionRecord,
        Diagnosis,
        SurgeryRecord,
        AnesthesiaRecord,
        LabtestItemReport,
        ExamItemReport,
        PathologyExamReport,
        ConsultationRecord,
        CrisisValueRecord,
    ):
        model.__table__.create(eng)


def _dummy_request(
    *,
    path: str = "/api/v1/ward-assistant/roster",
    method: str = "POST",
    headers: dict | None = None,
    query_params: dict | None = None,
    case_scope=None,
):
    state = SimpleNamespace()
    if case_scope is not None:
        state.case_access_scope = case_scope
        state.doctor_case_scope = case_scope
    return SimpleNamespace(
        url=SimpleNamespace(path=path),
        method=method,
        headers=headers or {},
        query_params=query_params or {},
        path_params={},
        state=state,
    )


# ==================== 1. Alembic 000069 结构与 downgrade ====================


def test_alembic_000069_migration_structure_and_downgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _MIGRATION_PATH.is_file()
    spec = importlib.util.spec_from_file_location("mig_000069", _MIGRATION_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.revision == "20261228_000069"
    assert mod.down_revision == "20261215_000068"

    executed_sql: list[str] = []
    dropped: list[tuple[str, str | None]] = []

    class _FakeOp:
        @staticmethod
        def execute(sql_str: str) -> None:
            executed_sql.append(sql_str)

        @staticmethod
        def drop_table(table_name: str, schema: str | None = None) -> None:
            dropped.append((table_name, schema))

    monkeypatch.setattr(mod, "op", _FakeOp)
    mod.upgrade()
    joined = "\n".join(executed_sql)
    for token in (
        "CREATE TABLE qc.ward_patient_state",
        "uq_ward_patient_state_scope",
        "ix_ward_state_actor_source",
        "CREATE TABLE qc.ward_todo_item",
        "uq_ward_todo_active_ref",
        "ix_ward_todo_actor_due",
        "CREATE TABLE qc.ward_daily_note_draft",
        "uq_ward_daily_note_scope",
        "ix_ward_daily_note_actor_date",
        "('daily_course', 'senior_round')",
        "('review', 'pending_report', 'consult', 'pre_op', 'discharge', 'memo')",
    ):
        assert token in joined, f"missing expected DDL token: {token}"

    mod.downgrade()
    assert dropped == [
        ("ward_daily_note_draft", "qc"),
        ("ward_todo_item", "qc"),
        ("ward_patient_state", "qc"),
    ]


# ==================== 2. 权限矩阵、兼任隔离与跨账号隔离 ====================


def test_permission_matrix_roles_demo_dept_qc_and_combo(monkeypatch: pytest.MonkeyPatch) -> None:
    # 模拟真实机构范围
    monkeypatch.setattr(
        access_mod,
        "inspect_institute_scope",
        lambda u: SimpleNamespace(
            kind="global" if u.get("global") else "institute",
            institute_id=u.get("institute_id", "H1"),
        ),
    )

    # 1. 允许写入的角色（含功能演示账号）
    for role in ("doctor", "dept_director", "admin", "qc_manager", "super_admin", "sync_admin"):
        actor = access_mod.resolve_ward_assistant_actor(
            {"id": f"u-{role}", "roles": [role], "institute_id": "H1"},
            require_write=True,
        )
        assert actor["actor_id"] == f"u-{role}"
        assert actor["can_write"] is True

    demo_admin = {
        "id": "demo-admin-1",
        "email": "admin@medqc.com",
        "roles": ["admin"],
        "is_demo_account": True,
        "institute_id": "H1",
    }
    demo_actor = access_mod.resolve_ward_assistant_actor(demo_admin, require_write=True)
    assert demo_actor["is_demo_full_access"] is True
    assert demo_actor["can_write"] is True

    # 2. dept_qc：只读允许，写入必须 403
    dept_qc_user = {"id": "u-dept-qc", "roles": ["dept_qc"], "institute_id": "H1"}
    read_actor = access_mod.resolve_ward_assistant_actor(dept_qc_user, require_write=False)
    assert read_actor["can_write"] is False
    assert read_actor["is_dept_scoped"] is True
    with pytest.raises(HTTPException) as exc_dqc:
        access_mod.resolve_ward_assistant_actor(dept_qc_user, require_write=True)
    assert exc_dqc.value.status_code == 403

    # 3. 纯 qc_staff / coder / reviewer：读写均 403
    for blocked_role in ("qc_staff", "coder", "reviewer"):
        for req_write in (False, True):
            with pytest.raises(HTTPException) as exc_blk:
                access_mod.resolve_ward_assistant_actor(
                    {"id": f"u-{blocked_role}", "roles": [blocked_role], "institute_id": "H1"},
                    require_write=req_write,
                )
            assert exc_blk.value.status_code == 403

    # 4. qc_staff + doctor 兼任：必须走 resolve_saved_result_doctor_scope，严禁越权全院
    doc_scope = scope_mod.DoctorCaseScope("H1", "心内科", "张医生", (("H1", "P1", "V1"),))
    called_saved_doc: list[str] = []

    def _fake_saved_doc_scope(uid: str):
        called_saved_doc.append(uid)
        return doc_scope

    monkeypatch.setattr(access_mod, "resolve_saved_result_doctor_scope", _fake_saved_doc_scope)
    combo_user = {"id": "u-combo", "roles": ["qc_staff", "doctor"], "institute_id": "H1"}

    # 名下病例放行
    aid, iid, pid, vid = access_mod.authorize_ward_case(
        _dummy_request(),
        combo_user,
        institute_id="H1",
        patient_id="P1",
        visit_id="V1",
        require_write=True,
    )
    assert (aid, iid, pid, vid) == ("u-combo", "H1", "P1", "V1")
    assert called_saved_doc == ["u-combo"]

    # 非名下病例 403
    with pytest.raises(HTTPException) as exc_other:
        access_mod.authorize_ward_case(
            _dummy_request(),
            combo_user,
            institute_id="H1",
            patient_id="P2",
            visit_id="V2",
            require_write=True,
        )
    assert exc_other.value.status_code == 403

    # 拿不到 scope 时 fail-closed 403
    monkeypatch.setattr(access_mod, "resolve_saved_result_doctor_scope", lambda uid: None)
    with pytest.raises(HTTPException) as exc_fail_closed:
        access_mod.authorize_ward_case(
            _dummy_request(),
            combo_user,
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            require_write=True,
        )
    assert exc_fail_closed.value.status_code == 403


def test_middleware_doctor_case_scope_ward_assistant_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_scope = scope_mod.DoctorCaseScope("H1", "心内科", "张医生", (("H1", "P1", "V1"),))
    dept_scope = scope_mod.DepartmentCaseScope("H1", "心内科")
    monkeypatch.setattr(scope_mod, "resolve_doctor_case_scope", lambda uid: doc_scope)
    monkeypatch.setattr(scope_mod, "resolve_department_case_scope", lambda uid: dept_scope)
    monkeypatch.setattr(scope_mod, "resolve_saved_result_department_scope", lambda uid: dept_scope)
    monkeypatch.setattr(scope_mod, "resolve_saved_result_doctor_scope", lambda uid: doc_scope)

    # doctor 可读写
    req_doc = _dummy_request(path="/api/v1/ward-assistant/cases/state", method="PUT")
    asyncio.run(scope_mod.enforce_doctor_case_access(req_doc, {"id": "u-doc", "roles": ["doctor"]}))
    assert req_doc.state.case_access_scope is doc_scope

    # dept_director 可读写（挂载 DepartmentCaseScope）
    req_dir = _dummy_request(path="/api/v1/ward-assistant/todos", method="POST")
    asyncio.run(scope_mod.enforce_doctor_case_access(req_dir, {"id": "u-dir", "roles": ["dept_director"]}))
    assert req_dir.state.case_access_scope is dept_scope

    # dept_qc 可读 roster，写 todos/cases/state 被 403 拦截
    req_dqc_read = _dummy_request(path="/api/v1/ward-assistant/roster", method="POST")
    asyncio.run(scope_mod.enforce_doctor_case_access(req_dqc_read, {"id": "u-dqc", "roles": ["dept_qc"]}))
    assert req_dqc_read.state.case_access_scope is dept_scope

    for write_path, write_method in (
        ("/api/v1/ward-assistant/cases/state", "PUT"),
        ("/api/v1/ward-assistant/todos", "POST"),
        ("/api/v1/ward-assistant/todos/t1", "PATCH"),
        ("/api/v1/ward-assistant/todos/t1", "DELETE"),
        ("/api/v1/ward-assistant/watermark/mark-viewed", "POST"),
        ("/api/v1/ward-assistant/daily-note/generate", "POST"),
    ):
        req_w = _dummy_request(path=write_path, method=write_method)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(scope_mod.enforce_doctor_case_access(req_w, {"id": "u-dqc", "roles": ["dept_qc"]}))
        assert exc.value.status_code == 403

    # qc_staff + doctor 兼任走 saved_result_doctor_scope
    req_combo = _dummy_request(path="/api/v1/ward-assistant/roster", method="POST")
    asyncio.run(
        scope_mod.enforce_doctor_case_access(
            req_combo, {"id": "u-combo", "roles": ["qc_staff", "doctor"]}
        )
    )
    assert req_combo.state.case_access_scope is doc_scope


# ==================== 3. 突破 20 例全量 SQL GROUP BY 聚合 + 超 200 截断 ====================


def test_roster_breaks_20_limit_sql_group_by_and_200_cap_truncation() -> None:
    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    now = datetime(2026, 12, 27, 14, 0, 0)

    with cdm_eng.begin() as conn:
        # 插入 28 例在院患者 + 2 例已出院患者
        for i in range(1, 29):
            pid = f"P{i:03d}"
            vid = f"V{i:03d}"
            conn.execute(
                InpatRegistration.__table__.insert().values(
                    institute_id="H1",
                    patient_id=pid,
                    visit_id=vid,
                    name=f"患者{i}",
                    sex="男" if i % 2 else "女",
                    age=f"{40 + i}岁",
                    inpat_no=f"ZY{i:04d}",
                    admission_dept_name="心内科",
                    admission_datetime=now - timedelta(days=5),
                    discharge_datetime=None,
                )
            )
            # 仅前 20 例有床号，后 8 例缺 admission_record（bed_no 应为空串）
            if i <= 20:
                conn.execute(
                    AdmissionRecord.__table__.insert().values(
                        institute_id="H1",
                        patient_id=pid,
                        visit_id=vid,
                        document_id=f"ADM-{i}",
                        bed_no=f"{i}床",
                        dept_name="心内科",
                        attending_physician_sign="张医生",
                    )
                )
            # 第 1、25 例有新检验报告；第 26 例有危急值；第 27 例有会诊；第 28 例术后第 2 天
            if i in (1, 25):
                conn.execute(
                    LabtestItemReport.__table__.insert().values(
                        institute_id="H1",
                        patient_id=pid,
                        visit_id=vid,
                        document_id=f"L-{i}-1",
                        test_id=f"T-{i}",
                        item_name="血钾",
                        result="5.8",
                        report_time=now - timedelta(hours=3),
                        update_time=now - timedelta(hours=2),
                    )
                )
            if i == 26:
                conn.execute(
                    CrisisValueRecord.__table__.insert().values(
                        institute_id="H1",
                        patient_id=pid,
                        visit_id=vid,
                        document_id="CV-26",
                        record_content="血钾 6.7 mmol/L",
                        record_datetime=now - timedelta(hours=1),
                        update_time=now - timedelta(hours=1),
                    )
                )
            if i == 27:
                conn.execute(
                    ConsultationRecord.__table__.insert().values(
                        institute_id="H1",
                        patient_id=pid,
                        visit_id=vid,
                        document_id="CON-27",
                        record_content="建议调整利尿方案",
                        record_time=now - timedelta(hours=4),
                        update_time=now - timedelta(hours=4),
                    )
                )
            if i == 28:
                conn.execute(
                    SurgeryRecord.__table__.insert().values(
                        institute_id="H1",
                        patient_id=pid,
                        visit_id=vid,
                        document_id="SURG-28",
                        surgery_end_time=now - timedelta(days=2),
                    )
                )
        # 已出院 2 例不应出现在在院花名册
        for j in (91, 92):
            conn.execute(
                InpatRegistration.__table__.insert().values(
                    institute_id="H1",
                    patient_id=f"P{j}",
                    visit_id=f"V{j}",
                    name=f"已出院{j}",
                    admission_dept_name="心内科",
                    admission_datetime=now - timedelta(days=10),
                    discharge_datetime=now - timedelta(days=1),
                )
            )

    # 监听执行过的 SQL，断言 7 张表全部使用 SQL GROUP BY 下推聚合
    executed_sqls: list[str] = []

    def _capture_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        executed_sqls.append(statement)

    event.listen(cdm_eng, "before_cursor_execute", _capture_sql)
    try:
        with StateSession() as sess:
            roster = roster_mod.collect_ward_roster(
                engine=cdm_eng,
                actor={
                    "actor_id": "doc-1",
                    "institute_id": "H1",
                    "is_global_institute": False,
                    "scope_title": "科室在院患者",
                },
                case_scope=scope_mod.DepartmentCaseScope("H1", "心内科"),
                clinical_source_id="independent_cdm",
                window="24h",
                now=now,
                session=sess,
            )
    finally:
        event.remove(cdm_eng, "before_cursor_execute", _capture_sql)

    assert roster["total_authorized"] == 28
    assert roster["truncated"] is False
    assert roster["cap"] == 200
    assert len(roster["items"]) == 28
    assert roster["signal_status"] == "ok"
    by_pid = {item["patient_id"]: item for item in roster["items"]}
    # 验证超过第 20 例之后的患者仍被完整聚合！
    assert by_pid["P025"]["new_report_count"] == 1
    assert by_pid["P025"]["bed_no"] == ""
    assert by_pid["P026"]["new_critical_count"] == 1
    assert by_pid["P027"]["new_consultation_count"] == 1
    assert by_pid["P028"]["post_op_days"] == 2
    assert by_pid["P001"]["bed_no"] == "1床"
    assert "P91" not in by_pid
    # 危急值患者重要度最高，排在首位
    assert roster["items"][0]["patient_id"] == "P026"

    # 验证 7 张表均在 SQL 侧执行 GROUP BY institute_id, patient_id, visit_id
    for tbl in (
        "labtest_item_report",
        "exam_item_report",
        "pathology_exam_report",
        "consultation_record",
        "crisis_value_record",
        "surgery_record",
        "anesthesia_record",
    ):
        assert any(
            tbl in sql and "GROUP BY institute_id, patient_id, visit_id" in sql
            for sql in executed_sqls
        ), f"table {tbl} did not use SQL GROUP BY pushdown"

    # 验证超 200 例安全上限截断提示
    cap_eng = create_engine("sqlite:///:memory:")
    InpatRegistration.__table__.create(cap_eng)
    with cap_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert(),
            [
                {
                    "institute_id": "H1",
                    "patient_id": f"BIG-{i:04d}",
                    "visit_id": f"BV-{i:04d}",
                    "name": f"大病区患者{i}",
                    "admission_dept_name": "普外科",
                    "admission_datetime": now - timedelta(days=2),
                    "discharge_datetime": None,
                }
                for i in range(1, 216)
            ],
        )
    pts, total_auth, truncated, st = roster_mod.query_authorized_inpatients(
        engine=cap_eng,
        case_scope=None,
        institute_id="H1",
        max_cap=roster_mod.MAX_ROSTER_CAP,
    )
    assert st == "ok"
    assert total_auth == 215
    assert truncated is True
    assert len(pts) == 200


# ==================== 4. PR #283 R3 分源降级：仅会诊可用反例 vs 全表正常 0 ====================


def test_r3_only_consultation_available_never_fakes_zero_and_all_ok_zero() -> None:
    now = datetime(2026, 12, 27, 14, 0, 0)
    win_start = now - timedelta(hours=24)
    k = build_overview_case_key("H1", "P1", "V1")

    # 1. 反例：仅会诊表存在且有 1 条记录，其余 7 张表缺失
    eng_consult_only = create_engine("sqlite:///:memory:")
    ConsultationRecord.__table__.create(eng_consult_only)
    with eng_consult_only.begin() as conn:
        conn.execute(
            ConsultationRecord.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="CON-1",
                record_time=now - timedelta(hours=2),
                update_time=now - timedelta(hours=2),
            )
        )
    res_partial = roster_mod.collect_ward_roster_signals_sql(
        engine=eng_consult_only,
        cases=[("H1", "P1", "V1")],
        window_start=win_start,
        now=now,
    )
    assert res_partial.signal_status == "partial"
    assert res_partial.signals[k]["new_consultation_count"] == 1
    assert res_partial.signals[k]["new_report_count"] is None
    assert res_partial.signals[k]["new_critical_count"] is None
    assert res_partial.signals[k]["post_op_days"] is None
    assert res_partial.signals[k]["admission_days"] is None
    assert res_partial.metric_availability == {
        "admission": False,
        "post_op": False,
        "new_report": False,
        "new_consultation": True,
        "new_critical": False,
    }

    # 验证 collect_ward_roster 顶层 KPI 卡也不伪造 0
    _state_eng, StateSession = _make_state_session()
    with StateSession() as sess:
        roster_partial = roster_mod.collect_ward_roster(
            engine=eng_consult_only,
            actor={"actor_id": "doc-1", "institute_id": "H1", "is_global_institute": False},
            case_scope=scope_mod.DoctorCaseScope("H1", "心内科", "张医生", (("H1", "P1", "V1"),)),
            clinical_source_id="independent_cdm",
            window="24h",
            now=now,
            session=sess,
        )
    assert roster_partial["signal_status"] == "partial"
    assert roster_partial["summary"]["new_consultation_total"] == 1
    assert roster_partial["summary"]["new_report_total"] is None
    assert roster_partial["summary"]["new_critical_total"] is None
    assert roster_partial["summary"]["post_op_patients"] is None

    # 2. 对照：8 张表全部正常且无新动态 -> 诚实返回 0
    eng_all_ok = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(eng_all_ok)
    with eng_all_ok.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                admission_datetime=now - timedelta(days=4),
            )
        )
    res_ok = roster_mod.collect_ward_roster_signals_sql(
        engine=eng_all_ok,
        cases=[("H1", "P1", "V1")],
        window_start=win_start,
        now=now,
    )
    assert res_ok.signal_status == "ok"
    assert res_ok.signals[k]["admission_days"] == 5
    assert res_ok.signals[k]["new_report_count"] == 0
    assert res_ok.signals[k]["new_consultation_count"] == 0
    assert res_ok.signals[k]["new_critical_count"] == 0
    assert all(res_ok.metric_availability.values())


# ==================== 5. 双时间戳迟到同步检测 ====================


def test_dual_timestamp_late_sync_capture_and_clinical_time_display() -> None:
    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    now = datetime(2026, 12, 27, 14, 0, 0)
    win_start = now - timedelta(hours=24)  # 2026-12-26 14:00:00

    # 报告 A：临床报告时间在 2 天前（窗口外），但 update_time 在 2 小时前（窗口内）-> 迟到同步必须捕获！
    # 报告 B：临床报告时间在 4 小时前，update_time 在 3.5 小时前（差 30min <= 2h）-> 正常同步
    with cdm_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                admission_datetime=now - timedelta(days=6),
            )
        )
        conn.execute(
            LabtestItemReport.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="LAB-LATE",
                test_id="T-LATE",
                item_name="血培养",
                result="大肠埃希菌阳性",
                abnormal_indicator="H",
                report_time=datetime(2026, 12, 25, 10, 0, 0),
                update_time=datetime(2026, 12, 27, 12, 0, 0),
            )
        )
        conn.execute(
            LabtestItemReport.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="LAB-ONTIME",
                test_id="T-ONTIME",
                item_name="白细胞",
                result="11.2",
                unit="10^9/L",
                abnormal_indicator="H",
                report_time=datetime(2026, 12, 27, 10, 0, 0),
                update_time=datetime(2026, 12, 27, 10, 30, 0),
            )
        )

    # SQL 聚合层捕获两条报告并标出 1 条迟到同步
    sig = roster_mod.collect_ward_roster_signals_sql(
        engine=cdm_eng,
        cases=[("H1", "P1", "V1")],
        window_start=win_start,
        now=now,
    )
    k = build_overview_case_key("H1", "P1", "V1")
    assert sig.signals[k]["new_report_count"] == 2
    assert sig.signals[k]["late_sync_count"] == 1
    assert sig.signals[k]["is_late_sync"] is True

    # 单患者新动态详情：按临床时间倒序展示，且 LAB-LATE 标记 is_late_sync=True
    dyn = roster_mod.collect_case_dynamics(
        engine=cdm_eng,
        institute_id="H1",
        patient_id="P1",
        visit_id="V1",
        window_start=win_start,
        now=now,
    )
    assert dyn["counts"]["new_report"] == 2
    assert dyn["counts"]["late_sync"] == 1
    assert [item["document_id"] for item in dyn["items"]] == ["T-ONTIME", "T-LATE"]
    assert dyn["items"][0]["is_late_sync"] is False
    assert dyn["items"][1]["is_late_sync"] is True
    assert dyn["items"][1]["clinical_time"] == "2026-12-25T10:00:00"
    assert dyn["items"][1]["sync_time"] == "2026-12-27T12:00:00"


# ==================== 6. 状态/草稿乐观锁/待办幂等、延期、禁自动核销、跨账号隔离 ====================


def test_state_draft_optimistic_lock_todo_idempotency_defer_and_isolation() -> None:
    _eng, StateSession = _make_state_session()
    today = date(2026, 12, 27)

    with StateSession() as sess:
        # 1. 草稿乐观锁 & model_info 脱敏白名单
        d1 = store_mod.save_daily_note_draft(
            actor_id="doc-A",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            patient_id="P1",
            visit_id="V1",
            note_type="daily_course",
            note_date=today,
            expected_revision=0,
            selected_source_ids=["S1", "S2"],
            draft_title="日常病程记录",
            draft_text="第一版正文",
            model_info={"model": "qwen-max", "elapsed_ms": 820, "raw_prompt": "患者张三泄露"},
            session=sess,
        )
        assert d1["revision"] == 1
        assert d1["model_info"] == {"model": "qwen-max", "elapsed_ms": 820}

        # 跨账号/跨数据源完全隔离
        assert (
            store_mod.load_daily_note_draft(
                actor_id="doc-B",
                institute_id="H1",
                clinical_source_id="independent_cdm",
                patient_id="P1",
                visit_id="V1",
                note_type="daily_course",
                note_date=today,
                session=sess,
            )
            is None
        )
        assert (
            store_mod.load_daily_note_draft(
                actor_id="doc-A",
                institute_id="H1",
                clinical_source_id="legacy_pg",
                patient_id="P1",
                visit_id="V1",
                note_type="daily_course",
                note_date=today,
                session=sess,
            )
            is None
        )

        # 正常递增到 revision=2
        d2 = store_mod.save_daily_note_draft(
            actor_id="doc-A",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            patient_id="P1",
            visit_id="V1",
            note_type="daily_course",
            note_date=today,
            expected_revision=1,
            draft_text="第二版正文",
            session=sess,
        )
        assert d2["revision"] == 2

        # 过期 expected_revision=1 触发冲突异常
        with pytest.raises(store_mod.WardDraftConflictError) as exc_conf:
            store_mod.save_daily_note_draft(
                actor_id="doc-A",
                institute_id="H1",
                clinical_source_id="independent_cdm",
                patient_id="P1",
                visit_id="V1",
                note_type="daily_course",
                note_date=today,
                expected_revision=1,
                draft_text="覆盖尝试",
                session=sess,
            )
        assert exc_conf.value.current_revision == 2
        assert exc_conf.value.to_detail()["code"] == "ward_draft_revision_conflict"

        # 2. 待办幂等防重（source_ref_hash）
        res1 = store_mod.create_todos(
            actor_id="doc-A",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": "复查血钾及心电图",
                    "category": "review",
                    "source_type": "daily_note_plan",
                    "due_date": "2026-12-26",  # 逾期
                }
            ],
            today=today,
            session=sess,
        )
        assert res1["created_count"] == 1
        assert res1["skipped_count"] == 0
        todo_id = res1["created"][0]["todo_id"]

        # 重复提交同日期同内容（即使多了标点空格）应自动幂等防重；不同执行日期允许独立存在
        res2 = store_mod.create_todos(
            actor_id="doc-A",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": "复查血钾及心电图！",
                    "category": "review",
                    "source_type": "daily_note_plan",
                    "due_date": "2026-12-26",
                }
            ],
            today=today,
            session=sess,
        )
        assert res2["created_count"] == 0
        assert res2["skipped_count"] == 1

        # 3. 推进水位线绝不核销待办
        wm = store_mod.mark_viewed(
            actor_id="doc-A",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            scope="global",
            viewed_at=datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc),
            session=sess,
        )
        assert wm["last_viewed_at"] == "2026-12-27T18:00:00+08:00"
        assert (
            store_mod.get_global_watermark(
                actor_id="doc-A",
                institute_id="H1",
                clinical_source_id="independent_cdm",
                session=sess,
            )
            is not None
        )

        # 4. 禁止系统自动核销（manual_confirm=False 拒绝）
        with pytest.raises(PermissionError):
            store_mod.update_todo(
                actor_id="doc-A",
                institute_id="H1",
                clinical_source_id="independent_cdm",
                todo_id=todo_id,
                status="done",
                manual_confirm=False,
                today=today,
                session=sess,
            )

        # 5. 一键延至明日（due_date 变 2026-12-28，仍为 open）
        deferred = store_mod.update_todo(
            actor_id="doc-A",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            todo_id=todo_id,
            defer_to_tomorrow=True,
            today=today,
            session=sess,
        )
        assert deferred["due_date"] == "2026-12-28"
        assert deferred["bucket"] == "tomorrow"
        assert deferred["status"] == "open"
        assert deferred["completed_at"] is None

        # 6. 跨账号无法编辑/删除他人待办
        with pytest.raises(LookupError):
            store_mod.delete_todo(
                actor_id="doc-B",
                institute_id="H1",
                clinical_source_id="independent_cdm",
                todo_id=todo_id,
                session=sess,
            )

        # 7. 手动勾选完成写入 completed_at
        done_item = store_mod.update_todo(
            actor_id="doc-A",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            todo_id=todo_id,
            status="done",
            manual_confirm=True,
            today=today,
            session=sess,
        )
        assert done_item["status"] == "done"
        assert done_item["completed_at"] is not None

        # 8. 口径一致统计检查
        listed = store_mod.list_todos(
            actor_id="doc-A",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            today=today,
            session=sess,
        )
        c = listed["counts"]
        assert c["open_all"] == c["overdue"] + c["today"] + c["tomorrow"] + c["upcoming"]
        assert c["done"] == 1


# ==================== 7. 三类确定性工作清单 + unavailable 阻断 ====================


def test_three_worklists_and_unavailable_blocking() -> None:
    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    now = datetime(2026, 12, 27, 14, 0, 0)
    actor = {
        "actor_id": "doc-1",
        "institute_id": "H1",
        "is_global_institute": False,
        "scope_title": "我的在院患者",
    }

    with cdm_eng.begin() as conn:
        for pid, vid, name, bed in (("P1", "V1", "张三", "12床"), ("P2", "V2", "李四", "15床")):
            conn.execute(
                InpatRegistration.__table__.insert().values(
                    institute_id="H1",
                    patient_id=pid,
                    visit_id=vid,
                    name=name,
                    sex="男",
                    age="62岁",
                    admission_dept_name="心内科",
                    admission_datetime=now - timedelta(days=3),
                )
            )
            conn.execute(
                AdmissionRecord.__table__.insert().values(
                    institute_id="H1",
                    patient_id=pid,
                    visit_id=vid,
                    document_id=f"ADM-{pid}",
                    bed_no=bed,
                    dept_name="心内科",
                )
            )
            conn.execute(
                Diagnosis.__table__.insert().values(
                    institute_id="H1",
                    patient_id=pid,
                    visit_id=vid,
                    diagnosis_id=f"D-{pid}",
                    diagnosis_name="急性冠脉综合征" if pid == "P1" else "心房颤动",
                )
            )

    with StateSession() as sess:
        # P1 星标 + 备忘 + 手写 SBAR R 栏；P2 勾选进交班但不填 R 栏，排序更靠前
        store_mod.get_or_update_patient_state(
            actor_id="doc-1",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            patient_id="P1",
            visit_id="V1",
            is_starred=True,
            personal_memo="夜间注意心电监护",
            shift_handover_note="若夜间胸痛发作立即复查肌钙蛋白",
            shift_included=True,
            shift_sort_order=20,
            session=sess,
        )
        store_mod.batch_update_handover_order(
            actor_id="doc-1",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P2",
                    "visit_id": "V2",
                    "shift_included": True,
                    "shift_sort_order": 10,
                }
            ],
            clear_unlisted=False,
            session=sess,
        )
        store_mod.create_todos(
            actor_id="doc-1",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": "明日复查心肌酶",
                    "category": "review",
                    "source_type": "manual",
                    "due_date": "2026-12-28",
                },
                {
                    "institute_id": "H1",
                    "patient_id": "P2",
                    "visit_id": "V2",
                    "content": "跟进心超预约回执",
                    "category": "pending_report",
                    "source_type": "manual",
                    "due_date": "2026-12-28",
                },
            ],
            today=now.date(),
            session=sess,
        )

        # 1. 早查房正常生成 + plain_text
        morning = worklist_mod.build_morning_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        assert morning["blocked"] is False
        assert morning["total_count"] == 2
        assert "【早查房清单】" in morning["plain_text"]
        assert "夜间注意心电监护" in morning["plain_text"]

        # 2. 早查房在 signal_status == "unavailable" 时必须阻断假空白
        blocked = worklist_mod.build_morning_worklist(
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
            roster_override={
                "signal_status": "unavailable",
                "unavailable_sources": ["检验报告", "检查报告", "会诊记录", "危急值记录"],
                "metric_availability": {
                    "admission": False,
                    "post_op": False,
                    "new_report": False,
                    "new_consultation": False,
                    "new_critical": False,
                },
                "items": [],
            },
        )
        assert blocked["blocked"] is True
        assert blocked["items"] == []
        assert blocked["plain_text"] == ""
        assert "阻断" in blocked["block_reason"]

        # 3. SBAR 交班：按 shift_sort_order 排序，R 栏未填留空、已填原样保留
        sbar = worklist_mod.build_sbar_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        assert [i["patient_id"] for i in sbar["items"]] == ["P2", "P1"]
        assert sbar["items"][0]["recommendation"] == ""
        assert sbar["items"][1]["recommendation"] == "若夜间胸痛发作立即复查肌钙蛋白"
        assert "【值班交班清单（SBAR）】" in sbar["plain_text"]

        # 4. 明日工作清单：6 类事项分组
        tomorrow = worklist_mod.build_tomorrow_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        assert tomorrow["target_date"] == "2026-12-28"
        assert tomorrow["total_count"] == 2
        assert len(tomorrow["groups"]) == 6
        counts_by_cat = {g["category"]: g["count"] for g in tomorrow["groups"]}
        assert counts_by_cat["review"] == 1
        assert counts_by_cat["pending_report"] == 1
        assert "【明日工作清单】" in tomorrow["plain_text"]


# ==================== 8. FastAPI 路由契约与权限冒烟 ====================


def test_ward_assistant_router_http_contract_and_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    _state_eng, StateSession = _make_state_session()
    monkeypatch.setattr(store_mod, "SessionLocal", StateSession)
    monkeypatch.setattr(
        access_mod,
        "inspect_institute_scope",
        lambda u: SimpleNamespace(kind="institute", institute_id=u.get("institute_id", "H1")),
    )

    active_user: dict = {"id": "doc-http", "roles": ["admin"], "institute_id": "H1"}
    app = FastAPI()
    app.include_router(ward_router.router)
    app.dependency_overrides[get_current_user] = lambda: active_user
    client = TestClient(app)

    # 1. 创建待办 -> 统一 success_response
    resp = client.post(
        "/api/v1/ward-assistant/todos",
        json={
            "institute_id": "H1",
            "patient_id": "P1",
            "visit_id": "V1",
            "content": "核查出院带药",
            "category": "discharge",
            "source_type": "manual",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["created_count"] == 1
    tid = body["data"]["created"][0]["todo_id"]

    # 2. GET /todos 读回
    resp_list = client.get("/api/v1/ward-assistant/todos")
    assert resp_list.status_code == 200
    assert resp_list.json()["data"]["counts"]["open_all"] == 1

    # 3. 切换为 dept_qc 后写待办必须 403
    active_user.clear()
    active_user.update({"id": "dqc-http", "roles": ["dept_qc"], "institute_id": "H1"})
    resp_forbidden = client.patch(
        f"/api/v1/ward-assistant/todos/{tid}",
        json={"defer_to_tomorrow": True},
    )
    assert resp_forbidden.status_code == 403

    # 4. 切换为 qc_staff 后连 GET /todos 都必须 403
    active_user.clear()
    active_user.update({"id": "qcs-http", "roles": ["qc_staff"], "institute_id": "H1"})
    resp_qcs = client.get("/api/v1/ward-assistant/todos")
    assert resp_qcs.status_code == 403


# ==================== 9. 红队对抗回归测试（P0 #1/#2/#4, P1 #5/#8/#9, P2） ====================


def test_redteam_p0_1_dept_qc_doctor_write_narrowed_to_doctor_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_scope = scope_mod.DoctorCaseScope("H1", "心内科", "张医生", (("H1", "P_OWN", "V1"),))
    dept_scope = scope_mod.DepartmentCaseScope("H1", "心内科")
    monkeypatch.setattr(scope_mod, "resolve_strict_doctor_case_scope", lambda uid: doc_scope)
    monkeypatch.setattr(scope_mod, "resolve_saved_result_department_scope", lambda uid: dept_scope)
    monkeypatch.setattr(scope_mod, "resolve_department_case_scope", lambda uid: dept_scope)
    monkeypatch.setattr(access_mod, "resolve_strict_doctor_case_scope", lambda uid: doc_scope)
    monkeypatch.setattr(access_mod, "resolve_saved_result_department_scope", lambda uid: dept_scope)
    monkeypatch.setattr(access_mod, "resolve_department_case_scope", lambda uid: dept_scope)
    monkeypatch.setattr(
        access_mod,
        "inspect_institute_scope",
        lambda u: SimpleNamespace(kind="institute", institute_id="H1"),
    )

    for combo_roles in (["dept_qc", "doctor"], ["qc_staff", "dept_qc", "doctor"]):
        # 1. 中间件写请求必须收窄至 DoctorCaseScope（绝不挂 DepartmentCaseScope）
        req_w = _dummy_request(path="/api/v1/ward-assistant/cases/state", method="PUT")
        asyncio.run(
            scope_mod.enforce_doctor_case_access(
                req_w, {"id": "u-dqc-doc", "roles": combo_roles, "institute_id": "H1"}
            )
        )
        assert req_w.state.case_access_scope is doc_scope

        # 2. authorize_ward_case 即使上游误挂了 DepartmentCaseScope，写操作仍必须丢弃并收窄到 DoctorCaseScope
        polluted_req = _dummy_request(case_scope=dept_scope)
        user = {"id": "u-dqc-doc", "roles": combo_roles, "institute_id": "H1"}
        aid, iid, pid, vid = access_mod.authorize_ward_case(
            polluted_req,
            user,
            institute_id="H1",
            patient_id="P_OWN",
            visit_id="V1",
            require_write=True,
        )
        assert (aid, iid, pid, vid) == ("u-dqc-doc", "H1", "P_OWN", "V1")

        # 3. 写本科室他人名下病例必须 403
        with pytest.raises(HTTPException) as exc_other:
            access_mod.authorize_ward_case(
                polluted_req,
                user,
                institute_id="H1",
                patient_id="P_OTHER_DOCTOR",
                visit_id="V2",
                require_write=True,
            )
        assert exc_other.value.status_code == 403

    # 4. dept_director + doctor 仍保有本科室写范围
    dir_actor = access_mod.resolve_ward_assistant_actor(
        {"id": "u-dir", "roles": ["dept_director", "doctor"], "institute_id": "H1"},
        require_write=True,
    )
    assert dir_actor["is_dept_scoped"] is True


def test_redteam_p0_2_department_scope_fail_closed_when_dept_columns_unreadable() -> None:
    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        # 模拟 PG 列权限裁剪后仅剩三坐标、缺科室列，且无 admission_record
        conn.execute(
            text(
                "CREATE TABLE inpat_registration ("
                "institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, discharge_datetime TEXT)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO inpat_registration VALUES "
                "('H1', 'P_OBGYN', 'V1', '妇产患者', NULL),"
                "('H1', 'P_ONCO', 'V2', '肿瘤患者', NULL),"
                "('H1', 'P_CARDIO', 'V3', '心内患者', NULL)"
            )
        )
    pts, total, truncated, st = roster_mod.query_authorized_inpatients(
        engine=eng,
        case_scope=scope_mod.DepartmentCaseScope("H1", "心内科"),
        institute_id="H1",
    )
    assert st == "missing"
    assert pts == []
    assert total == 0
    assert truncated is False


def test_redteam_p0_4_inpat_registration_missing_or_error_blocks_morning_worklist() -> None:
    empty_eng = create_engine("sqlite:///:memory:")
    _state_eng, StateSession = _make_state_session()
    actor = {
        "actor_id": "doc-1",
        "institute_id": "H1",
        "is_global_institute": False,
        "scope_title": "在院患者速览",
    }

    with StateSession() as sess:
        roster = roster_mod.collect_ward_roster(
            engine=empty_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            session=sess,
        )
        assert roster["signal_status"] == "unavailable"
        assert "住院登记" in roster["unavailable_sources"]
        assert all(v is False for v in roster["metric_availability"].values())
        assert roster["summary"]["new_report_total"] is None
        assert roster["summary"]["new_consultation_total"] is None
        assert roster["summary"]["new_critical_total"] is None
        assert roster["summary"]["post_op_patients"] is None

        morning = worklist_mod.build_morning_worklist(
            engine=empty_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            session=sess,
        )
        assert morning["blocked"] is True
        assert morning["items"] == []
        assert morning["plain_text"] == ""


def test_redteam_p1_5_partial_report_per_patient_none_never_says_no_new_dynamics() -> None:
    cdm_eng = create_engine("sqlite:///:memory:")
    for model in (InpatRegistration, LabtestItemReport, ConsultationRecord, CrisisValueRecord):
        model.__table__.create(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    now = datetime(2026, 12, 27, 14, 0, 0)

    with cdm_eng.begin() as conn:
        for pid, vid, name in (("P1", "V1", "有检验患者"), ("P2", "V2", "无检验患者")):
            conn.execute(
                InpatRegistration.__table__.insert().values(
                    institute_id="H1",
                    patient_id=pid,
                    visit_id=vid,
                    name=name,
                    admission_dept_name="心内科",
                    admission_datetime=now - timedelta(days=3),
                )
            )
        conn.execute(
            LabtestItemReport.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="L1",
                test_id="T1",
                report_time=now - timedelta(hours=2),
                update_time=now - timedelta(hours=2),
            )
        )

    actor = {
        "actor_id": "doc-1",
        "institute_id": "H1",
        "is_global_institute": False,
        "scope_title": "在院患者速览",
    }
    with StateSession() as sess:
        roster = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            now=now,
            session=sess,
        )
        by_pid = {it["patient_id"]: it for it in roster["items"]}
        assert by_pid["P1"]["new_report_count"] == 1
        assert by_pid["P2"]["new_report_count"] is None
        assert roster["summary"]["new_report_partial"] is True

        morning = worklist_mod.build_morning_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        m_by_pid = {it["patient_id"]: it for it in morning["items"]}
        p2_dyn_line = m_by_pid["P2"]["lines"][1]
        assert "报告暂不可用" in p2_dyn_line
        assert "窗口内暂无新增动态" not in p2_dyn_line


def test_redteam_p1_8_sqlite_attached_qc_in_tx_and_savepoint_batch_todo() -> None:
    # 1. SQLite 已 ATTACH qc schema 时必须直接读写 qc.*，不得强制映射成 main.*
    eng_qc = create_engine("sqlite:///:memory:", poolclass=StaticPool)
    with eng_qc.begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS qc"))
    create_ward_assistant_tables(eng_qc)
    SessQC = sessionmaker(bind=eng_qc, autocommit=False, autoflush=False)
    with SessQC() as sess:
        out = store_mod.create_todos(
            actor_id="doc-qc",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": "ATTACH qc 场景待办",
                    "category": "memo",
                    "source_type": "manual",
                }
            ],
            session=sess,
        )
        assert out["created_count"] == 1

    # 2. 外部 session 已处于 in_transaction() 状态时，不报错也不丢映射
    _eng_main, SessMain = _make_state_session()
    with SessMain() as outer_sess:
        outer_sess.execute(text("SELECT 1"))
        assert outer_sess.in_transaction()
        created = store_mod.create_todos(
            actor_id="doc-tx",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": "外部已开启事务待办",
                    "category": "review",
                    "source_type": "manual",
                }
            ],
            session=outer_sess,
        )
        assert created["created_count"] == 1
        listed = store_mod.list_todos(
            actor_id="doc-tx",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            session=outer_sess,
        )
        assert listed["counts"]["open_all"] == 1

    # 3. 批量写入中第 2 条触发底层 IntegrityError 并发冲突时，SAVEPOINT 必须保留同批第 1 条成功数据
    _eng_sp, SessSP = _make_state_session()
    with SessSP() as sess:
        # 预先写入一条已有活跃待办（同 source_ref_hash）
        first = store_mod.create_todos(
            actor_id="doc-sp",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": "竞态冲突项",
                    "category": "review",
                    "source_type": "daily_note_plan",
                    "source_ref_hash": "hash-race-1",
                }
            ],
            session=sess,
        )
        assert first["created_count"] == 1
        sess.commit()

        # 模拟并发窗口：强制让预查命中前仍尝试插入冲突项，验证 begin_nested SAVEPOINT 仅回滚冲突项、保留 ITEM_A
        orig_execute = sess.execute
        bypass_once = {"done": False}

        def _racy_execute(stmt, *args, **kwargs):
            if (
                not bypass_once["done"]
                and "source_ref_hash" in str(stmt)
                and "SELECT" in str(stmt).upper()
            ):
                bypass_once["done"] = True
                return SimpleNamespace(scalar_one_or_none=lambda: None)
            return orig_execute(stmt, *args, **kwargs)

        sess.execute = _racy_execute  # type: ignore[method-assign]
        try:
            batch = store_mod.create_todos(
                actor_id="doc-sp",
                institute_id="H1",
                clinical_source_id="independent_cdm",
                items=[
                    {
                        "institute_id": "H1",
                        "patient_id": "P1",
                        "visit_id": "V1",
                        "content": "同批有效项 ITEM_A",
                        "category": "consult",
                        "source_type": "manual",
                    },
                    {
                        "institute_id": "H1",
                        "patient_id": "P1",
                        "visit_id": "V1",
                        "content": "竞态冲突项",
                        "category": "review",
                        "source_type": "daily_note_plan",
                        "source_ref_hash": "hash-race-1",
                    },
                ],
                session=sess,
            )
        finally:
            sess.execute = orig_execute  # type: ignore[method-assign]
        sess.commit()
        assert batch["created_count"] == 1
        assert batch["skipped_count"] == 1
        all_todos = store_mod.list_todos(
            actor_id="doc-sp",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            session=sess,
        )
        assert any(t["content"] == "同批有效项 ITEM_A" for t in all_todos["items"])


def test_redteam_p1_9_stale_update_time_preserves_recent_clinical_report_and_pg_tz_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    now = datetime(2026, 12, 27, 14, 0, 0)
    win_start = now - timedelta(hours=24)

    with cdm_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                admission_datetime=now - timedelta(days=5),
            )
        )
        # report_time 在窗口内（1 小时前），但 update_time 为 2 天前 -> 必须保留，绝不能因旧 update_time 丢弃！
        conn.execute(
            LabtestItemReport.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="LAB-STALE-UPD",
                test_id="T-STALE-UPD",
                item_name="肌钙蛋白",
                result="0.25",
                report_time=now - timedelta(hours=1),
                update_time=now - timedelta(days=2),
            )
        )

    sig = roster_mod.collect_ward_roster_signals_sql(
        engine=cdm_eng,
        cases=[("H1", "P1", "V1")],
        window_start=win_start,
        now=now,
    )
    k = build_overview_case_key("H1", "P1", "V1")
    assert sig.signals[k]["new_report_count"] == 1
    assert sig.signals[k]["is_late_sync"] is False

    dyn = roster_mod.collect_case_dynamics(
        engine=cdm_eng,
        institute_id="H1",
        patient_id="P1",
        visit_id="V1",
        window_start=win_start,
        now=now,
    )
    assert dyn["counts"]["new_report"] == 1
    assert len(dyn["items"]) == 1
    assert dyn["items"][0]["document_id"] == "T-STALE-UPD"

    # PG 方言下确认 timestamptz 列显式使用 AT TIME ZONE 'Asia/Shanghai' 且窗口谓词为 OR
    from contextlib import contextmanager

    seen_sql: list[str] = []

    class _FakePgConn:
        def execute(self, stmt, params=None):
            seen_sql.append(str(stmt))
            return []

        @contextmanager
        def begin_nested(self):
            yield

    class _FakePgEngine:
        dialect = SimpleNamespace(name="postgresql")

        @contextmanager
        def connect(self):
            yield _FakePgConn()

    monkeypatch.setattr(roster_mod, "clinical_read_schema", lambda: "cdm")
    monkeypatch.setattr(roster_mod, "clinical_table_sql", lambda t: f"cdm.{t}")
    monkeypatch.setattr(
        roster_mod,
        "filter_pg_readable_columns",
        lambda conn, schema, tbl, cols: (
            ["institute_id", "patient_id", "visit_id", "document_id", "update_time", "consultation_time"]
            if tbl == "consultation_record"
            else []
        ),
    )
    roster_mod._aggregate_windowed_table_sql(
        _FakePgEngine(),
        schema="cdm",
        table_name="consultation_record",
        cases=[("H1", "P1", "V1")],
        clinical_time_cols=("consultation_time", "record_time"),
        dedup_id_cols=("document_id",),
        window_start=win_start,
        now_dt=now,
    )
    group_sqls = [s for s in seen_sql if "GROUP BY institute_id, patient_id, visit_id" in s]
    assert len(group_sqls) == 1
    assert "AT TIME ZONE 'Asia/Shanghai'" in group_sqls[0]
    assert " OR " in group_sqls[0]


def test_redteam_p2_global_admin_watermark_case_unread_and_window_union(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    now = datetime(2026, 12, 27, 14, 0, 0)

    with cdm_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                name="张三",
                admission_dept_name="心内科",
                admission_datetime=now - timedelta(days=4),
            )
        )
        conn.execute(
            LabtestItemReport.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="L1",
                test_id="T1",
                report_time=datetime(2026, 12, 27, 10, 0, 0),
                update_time=datetime(2026, 12, 27, 10, 5, 0),
            )
        )

    actor = {
        "actor_id": "global-admin",
        "institute_id": "",
        "is_global_institute": True,
        "scope_title": "在院患者速览",
    }
    with StateSession() as sess:
        # 1. 无水位线时 window 仍保持合法联合类型 "since_last"，并设 window_fallback_applied=True
        r0 = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="since_last",
            now=now,
            session=sess,
        )
        assert r0["window"] == "since_last"
        assert r0["window_fallback_applied"] is True
        assert r0["items"][0]["has_unread"] is True

        # 2. 单病例 mark_viewed 推进至 12:00 (+08:00) 后（晚于最新数据 10:00），has_unread 必须变 False
        store_mod.mark_viewed(
            actor_id="global-admin",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            scope="case",
            patient_id="P1",
            visit_id="V1",
            viewed_at=datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone(timedelta(hours=8))),
            session=sess,
        )
        r1 = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="since_last",
            now=now,
            session=sess,
        )
        assert r1["items"][0]["has_unread"] is False

    # 3. 全局管理员标记全局已看后，POST /cases/dynamics(window="since_last") 必须命中 __ALL__ 水位线
    monkeypatch.setattr(store_mod, "SessionLocal", StateSession)
    monkeypatch.setattr(
        access_mod,
        "inspect_institute_scope",
        lambda u: SimpleNamespace(kind="global", institute_id=None),
    )
    captured_win_start: list[datetime | None] = []
    monkeypatch.setattr(
        ward_router,
        "collect_case_dynamics",
        lambda **kw: (captured_win_start.append(kw.get("window_start")), {"items": [], "signal_status": "ok"})[1],
    )
    app = FastAPI()
    app.include_router(ward_router.router)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "global-admin",
        "roles": ["super_admin"],
    }
    client = TestClient(app)
    r_wm = client.post(
        "/api/v1/ward-assistant/watermark/mark-viewed",
        json={"scope": "global", "clinical_source_id": "independent_cdm"},
    )
    assert r_wm.status_code == 200
    r_dyn = client.post(
        "/api/v1/ward-assistant/cases/dynamics",
        json={
            "institute_id": "H1",
            "patient_id": "P1",
            "visit_id": "V1",
            "window": "since_last",
            "clinical_source_id": "independent_cdm",
        },
    )
    assert r_dyn.status_code == 200
    assert captured_win_start and captured_win_start[0] is not None
    # 水位线刚被推进至当前时间，绝不是 24h 前的回退值
    assert abs((store_mod.hospital_now().replace(tzinfo=None) - captured_win_start[0]).total_seconds()) < 120


# ==================== 10. Codex R2 独立复审 6 项核心回归单测 ====================


def test_codex_r2_1_clinical_source_binding_two_db_isolation_and_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """#1 临床数据源绑定：双合成库同三键完全隔离、prepare_request+bind_request 真实绑定、冲突 422、禁用隐式回落。"""
    from app.database import clinical_connection as cc_mod
    from app.services import clinical_sources as cs_mod

    legacy_eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    cdm_eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_all_cdm_tables(legacy_eng)
    _create_all_cdm_tables(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    now = datetime(2026, 4, 4, 12, 0, 0)

    # 同一三坐标 (H1, P_SAME, V_SAME) 在两套库写入完全不同的临床数据
    with legacy_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P_SAME",
                visit_id="V_SAME",
                name="旧库患者",
                admission_dept_name="心内科",
                admission_datetime=now - timedelta(days=3),
            )
        )
        conn.execute(
            Diagnosis.__table__.insert().values(
                institute_id="H1",
                patient_id="P_SAME",
                visit_id="V_SAME",
                diagnosis_id="D-LEG",
                diagnosis_name="旧库肺炎",
                diagnosis_type="入院主要",
                diagnosis_no="1",
            )
        )
    with cdm_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P_SAME",
                visit_id="V_SAME",
                name="独立CDM患者",
                admission_dept_name="心内科",
                admission_datetime=now - timedelta(days=3),
            )
        )
        conn.execute(
            Diagnosis.__table__.insert().values(
                institute_id="H1",
                patient_id="P_SAME",
                visit_id="V_SAME",
                diagnosis_id="D-CDM",
                diagnosis_name="独立CDM心衰",
                diagnosis_type="入院主要",
                diagnosis_no="1",
            )
        )

    passfile = tmp_path / "synthetic_cdm.pgpass"
    passfile.write_text("127.0.0.1:5432:synthetic_cdm:reader:synthetic", encoding="utf-8")
    monkeypatch.setenv("CDM_PGPASSFILE", str(passfile))

    settings = cs_mod.SourceSettings(default_source="legacy_pg", legacy_enabled=True)
    settings.cdm.enabled = True
    settings.cdm.database = "synthetic_cdm"
    settings.cdm.username = "reader"

    monkeypatch.setattr(cs_mod, "fixed_cdm", lambda: False)
    monkeypatch.setattr(cs_mod, "configuration", lambda: settings)
    monkeypatch.setattr(cc_mod, "_engine", lambda url, pf: cdm_eng)
    monkeypatch.setattr(roster_mod, "app_engine", legacy_eng)
    monkeypatch.setattr(store_mod, "SessionLocal", StateSession)
    monkeypatch.setattr(
        access_mod,
        "inspect_institute_scope",
        lambda u: SimpleNamespace(kind="institute", institute_id="H1"),
    )

    # 验证完整 FastAPI prepare_request + bind_request 依赖链
    async def _prepare_dep(request: Request) -> None:
        cs_mod.prepare_request(request)

    app = FastAPI(dependencies=[Depends(_prepare_dep), Depends(cs_mod.bind_request)])
    app.include_router(ward_router.router)

    @app.post("/api/v1/ward-assistant/daily-note/generate")
    async def _probe_daily_note_binding(request: Request):
        return {
            "state_id": request.state.clinical_source["id"],
            "ward_id": access_mod.resolve_request_clinical_source_id(request),
            "ctx_id": cc_mod.current_selection()["id"],
            "is_cdm_engine": roster_mod._active_clinical_engine() is cdm_eng,
            "is_app_engine": roster_mod._active_clinical_engine() is legacy_eng,
        }

    app.dependency_overrides[get_current_user] = lambda: {
        "id": "admin-iso",
        "roles": ["admin"],
        "institute_id": "H1",
    }
    client = TestClient(app)

    # 1. 指定 independent_cdm：roster 真实读取 cdm_eng，绝不回落 legacy_eng
    r_cdm = client.post(
        "/api/v1/ward-assistant/roster?source_id=independent_cdm",
        headers={"x-clinical-source": "independent_cdm"},
        json={"window": "24h"},
    )
    assert r_cdm.status_code == 200
    d_cdm = r_cdm.json()["data"]
    assert d_cdm["clinical_source_id"] == "independent_cdm"
    assert len(d_cdm["items"]) == 1
    assert d_cdm["items"][0]["name"] == "独立CDM患者"
    assert d_cdm["items"][0]["main_diagnosis"] == "独立CDM心衰"

    # 2. daily-note/generate 路由经 prepare_request + bind_request 真实绑定到 independent_cdm
    r_dn = client.post(
        "/api/v1/ward-assistant/daily-note/generate?source_id=independent_cdm",
        headers={"x-clinical-source": "independent_cdm"},
    )
    assert r_dn.status_code == 200
    assert r_dn.json() == {
        "state_id": "independent_cdm",
        "ward_id": "independent_cdm",
        "ctx_id": "independent_cdm",
        "is_cdm_engine": True,
        "is_app_engine": False,
    }

    # 3. 指定 legacy_pg：读取 legacy_eng，与 independent_cdm 完全隔离
    r_leg = client.post(
        "/api/v1/ward-assistant/roster?source_id=legacy_pg",
        headers={"x-clinical-source": "legacy_pg"},
        json={"window": "24h"},
    )
    assert r_leg.status_code == 200
    d_leg = r_leg.json()["data"]
    assert d_leg["clinical_source_id"] == "legacy_pg"
    assert d_leg["items"][0]["name"] == "旧库患者"
    assert d_leg["items"][0]["main_diagnosis"] == "旧库肺炎"

    # 4. 冲突拒绝：header 与 query 冲突 -> 422
    r_hdr_q_conflict = client.post(
        "/api/v1/ward-assistant/roster?source_id=legacy_pg",
        headers={"x-clinical-source": "independent_cdm"},
        json={"window": "24h"},
    )
    assert r_hdr_q_conflict.status_code == 422
    assert r_hdr_q_conflict.json()["detail"] == "clinical_source_selection_conflict"

    # 5. 冲突拒绝：中间件绑定 legacy_pg 但 body 传 independent_cdm -> 422
    r_body_conflict = client.post(
        "/api/v1/ward-assistant/roster?source_id=legacy_pg",
        headers={"x-clinical-source": "legacy_pg"},
        json={"window": "24h", "clinical_source_id": "independent_cdm"},
    )
    assert r_body_conflict.status_code == 422
    assert r_body_conflict.json()["detail"] == "clinical_source_selection_conflict"

    # 6. body 传 "default" 不触发冲突，服从中间件绑定来源
    r_default = client.post(
        "/api/v1/ward-assistant/roster?source_id=independent_cdm",
        headers={"x-clinical-source": "independent_cdm"},
        json={"window": "24h", "clinical_source_id": "default"},
    )
    assert r_default.status_code == 200
    assert r_default.json()["data"]["clinical_source_id"] == "independent_cdm"

    # 7. 禁用隐式回落：当已选 independent_cdm 但独立库引擎不可用时返回 None（绝不回落 app_engine）
    monkeypatch.setattr(
        cc_mod,
        "get_engine",
        lambda: (_ for _ in ()).throw(cc_mod.ClinicalSourceConfigurationError()),
    )
    with cc_mod.selected(cs_mod.snapshot(settings, "independent_cdm")):
        assert roster_mod._active_clinical_engine() is None
        with StateSession() as sess:
            degraded = roster_mod.collect_ward_roster(
                actor={"actor_id": "admin-iso", "institute_id": "H1", "is_global_institute": False},
                case_scope=None,
                clinical_source_id="independent_cdm",
                window="24h",
                now=now,
                session=sess,
            )
            assert degraded["signal_status"] == "unavailable"
            assert degraded["items"] == []


def test_codex_r2_2_todo_access_revoked_after_patient_transfer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2 患者转管后原医生查待办不可见、改/删返回 403、明日清单不可见；仍授权的已出院患者待办不受在院列表误伤。"""
    cdm_eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_all_cdm_tables(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    today = store_mod.hospital_today()
    tomorrow_iso = (today + timedelta(days=1)).isoformat()
    now = datetime.combine(today, datetime.min.time()).replace(hour=10)

    with cdm_eng.begin() as conn:
        # P_KEEP 已出院但仍在医生授权范围内；P_TRANSFERRED 仍在院但随后转给其他医生
        conn.execute(
            InpatRegistration.__table__.insert(),
            [
                {
                    "institute_id": "H1",
                    "patient_id": "P_KEEP",
                    "visit_id": "V1",
                    "name": "留管患者",
                    "admission_dept_name": "心内科",
                    "admission_datetime": now - timedelta(days=5),
                    "discharge_datetime": now - timedelta(hours=2),
                },
                {
                    "institute_id": "H1",
                    "patient_id": "P_TRANSFERRED",
                    "visit_id": "V2",
                    "name": "转管患者",
                    "admission_dept_name": "心内科",
                    "admission_datetime": now - timedelta(days=3),
                    "discharge_datetime": None,
                },
            ],
        )

    current_refs: list[tuple[str, str, str]] = [
        ("H1", "P_KEEP", "V1"),
        ("H1", "P_TRANSFERRED", "V2"),
    ]
    monkeypatch.setattr(store_mod, "SessionLocal", StateSession)
    monkeypatch.setattr(roster_mod, "app_engine", cdm_eng)
    monkeypatch.setattr(
        access_mod,
        "inspect_institute_scope",
        lambda u: SimpleNamespace(kind="institute", institute_id="H1"),
    )
    monkeypatch.setattr(
        access_mod,
        "resolve_doctor_case_scope",
        lambda uid: scope_mod.DoctorCaseScope("H1", "心内科", "张医生", tuple(current_refs)),
    )

    app = FastAPI()
    app.include_router(ward_router.router)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "doc-origin",
        "roles": ["doctor"],
        "institute_id": "H1",
    }
    client = TestClient(app)

    # 1. 转管前，原医生为两位患者各建 1 条明日待办
    r_create = client.post(
        "/api/v1/ward-assistant/todos",
        json={
            "clinical_source_id": "legacy_pg",
            "items": [
                {
                    "institute_id": "H1",
                    "patient_id": "P_KEEP",
                    "visit_id": "V1",
                    "content": "随访留管患者心电图",
                    "category": "review",
                    "due_date": tomorrow_iso,
                },
                {
                    "institute_id": "H1",
                    "patient_id": "P_TRANSFERRED",
                    "visit_id": "V2",
                    "content": "转管患者复查血钾",
                    "category": "review",
                    "due_date": tomorrow_iso,
                },
            ],
        },
    )
    assert r_create.status_code == 200
    created_by_pid = {it["patient_id"]: it["todo_id"] for it in r_create.json()["data"]["created"]}
    transferred_tid = created_by_pid["P_TRANSFERRED"]

    # 转管前 2 条均可见
    r_before = client.get("/api/v1/ward-assistant/todos?source_id=legacy_pg")
    assert r_before.status_code == 200
    assert r_before.json()["data"]["counts"]["open_all"] == 2

    # 2. P_TRANSFERRED 转给其他医生 -> 从原医生 case_scope 移除（尽管 P_TRANSFERRED 仍在院）
    current_refs[:] = [("H1", "P_KEEP", "V1")]

    # 2a. GET /todos 不可见转管患者待办，counts 重算为 1；且已出院的留管患者待办仍可见（非仅按在院列表过滤）
    r_after = client.get("/api/v1/ward-assistant/todos?source_id=legacy_pg")
    assert r_after.status_code == 200
    after_data = r_after.json()["data"]
    assert [it["patient_id"] for it in after_data["items"]] == ["P_KEEP"]
    assert after_data["counts"]["open_all"] == 1
    assert after_data["counts"]["tomorrow"] == 1

    # 2b. PATCH /todos/{transferred_tid} 失权返回 403
    r_patch = client.patch(
        f"/api/v1/ward-assistant/todos/{transferred_tid}",
        json={"status": "done", "clinical_source_id": "legacy_pg"},
    )
    assert r_patch.status_code == 403

    # 2c. DELETE /todos/{transferred_tid} 失权返回 403
    r_del = client.delete(
        f"/api/v1/ward-assistant/todos/{transferred_tid}?source_id=legacy_pg"
    )
    assert r_del.status_code == 403

    # 2d. POST /worklists/tomorrow 不可见转管患者待办
    r_tmr = client.post(
        "/api/v1/ward-assistant/worklists/tomorrow",
        json={"target_date": tomorrow_iso, "clinical_source_id": "legacy_pg"},
    )
    assert r_tmr.status_code == 200
    tmr_data = r_tmr.json()["data"]
    assert tmr_data["total_count"] == 1
    tmr_pids = [it["patient_id"] for g in tmr_data["groups"] for it in g["items"]]
    assert tmr_pids == ["P_KEEP"]
    assert "转管患者复查血钾" not in tmr_data["plain_text"]


def test_codex_r2_7_main_diagnosis_contract_and_unconfirmed_guard() -> None:
    """#7 主诊断按类别/标记/序号合同选取，绝不按 MIN(diagnosis_name) 字母序误选失眠替代肺炎。"""
    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE diagnosis ("
            "institute_id TEXT, patient_id TEXT, visit_id TEXT, "
            "diagnosis_name TEXT, diagnosis_type TEXT, diagnosis_no TEXT, main_diag_flag TEXT)"
        )
        conn.exec_driver_sql(
            "INSERT INTO diagnosis VALUES "
            # P1: Codex 反例 — 肺炎(入院主要,1) vs 失眠(入院其他,2) -> 必选肺炎
            "('H','P1','V1','肺炎','入院主要','1',NULL),"
            "('H','P1','V1','失眠','入院其他','2',NULL),"
            # P2: 出院主要优先于入院主要
            "('H','P2','V1','胸痛待查','入院主要','1',NULL),"
            "('H','P2','V1','急性心肌梗死','出院主要','2',NULL),"
            # P3: 无类别时按 diagnosis_no 数值升序（1 优于 2，非字母序）
            "('H','P3','V1','诊断甲',NULL,'2',NULL),"
            "('H','P3','V1','诊断乙',NULL,'1',NULL),"
            # P4: 仅未映射的厂商原始 main_diag_flag='1'（无明确类别与序号）不直接猜测，返回待核实；
            #     若为明确语义文本 '主诊断' 则可确认
            "('H','P4','V1','伴随高血压',NULL,NULL,'0'),"
            "('H','P4','V1','脑梗死',NULL,NULL,'1'),"
            # P5: 无类别无序号无标记 -> 待核实，绝不字母序猜测
            "('H','P5','V1','失眠',NULL,NULL,NULL),"
            "('H','P5','V1','肺炎',NULL,NULL,NULL),"
            # P6: 两条并列入院主要且同序号 1 -> 冲突待核实
            "('H','P6','V1','疾病A','入院主要','1',NULL),"
            "('H','P6','V1','疾病B','入院主要','1',NULL)"
        )

    res = roster_mod._aggregate_main_diagnosis_sql(
        eng,
        schema=None,
        cases=[("H", f"P{i}", "V1") for i in range(1, 7)],
    )
    assert res[("H", "P1", "V1")] == ("肺炎", False)
    assert res[("H", "P2", "V1")] == ("急性心肌梗死", False)
    assert res[("H", "P3", "V1")] == ("诊断乙", False)
    assert res[("H", "P4", "V1")] == ("主诊断待核实", True)
    assert res[("H", "P5", "V1")] == ("主诊断待核实", True)
    assert res[("H", "P6", "V1")] == ("主诊断待核实", True)


def test_codex_r2_8_sbar_201_patient_supplement_filter_before_cap_and_full_todos() -> None:
    """#8 201 人场景：速览先筛选再截断；SBAR 独立补查第 201 位已选患者并透传截断字段；待办不截断 [:3]。"""
    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    now = datetime(2026, 4, 4, 12, 0, 0)

    with cdm_eng.begin() as conn:
        # 第 201 位患者（入院时间更早，按 admission_datetime DESC 排在第 201 位）
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P_201",
                visit_id="V_201",
                name="第201位重症患者",
                admission_dept_name="呼吸科",
                admission_datetime=datetime(2026, 4, 1, 9, 0, 0),
                discharge_datetime=None,
            )
        )
        conn.execute(
            Diagnosis.__table__.insert().values(
                institute_id="H1",
                patient_id="P_201",
                visit_id="V_201",
                diagnosis_id="D-201",
                diagnosis_name="肺炎",
                diagnosis_type="入院主要",
                diagnosis_no="1",
            )
        )
        conn.execute(
            InpatRegistration.__table__.insert(),
            [
                {
                    "institute_id": "H1",
                    "patient_id": f"Q{i:03d}",
                    "visit_id": "V1",
                    "name": f"常规患者{i}",
                    "admission_dept_name": "呼吸科",
                    "admission_datetime": datetime(2026, 4, 3, 9, 0, 0),
                    "discharge_datetime": None,
                }
                for i in range(200)
            ],
        )

    actor = {
        "actor_id": "doc-201",
        "institute_id": "H1",
        "is_global_institute": False,
        "scope_title": "在院患者速览",
    }
    with StateSession() as sess:
        store_mod.get_or_update_patient_state(
            actor_id="doc-201",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            patient_id="P_201",
            visit_id="V_201",
            is_starred=True,
            shift_included=True,
            shift_sort_order=1,
            session=sess,
        )
        store_mod.create_todos(
            actor_id="doc-201",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P_201",
                    "visit_id": "V_201",
                    "content": f"完整待办{i}",
                    "category": "review",
                    "due_date": "2026-04-04",
                }
                for i in range(1, 6)
            ],
            today=now.date(),
            session=sess,
        )

        # 1. 未筛选速览：201 授权，返回 200，truncated=True
        unfiltered = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            now=now,
            session=sess,
        )
        assert unfiltered["total_authorized"] == 201
        assert len(unfiltered["items"]) == 200
        assert unfiltered["truncated"] is True
        assert all(it["patient_id"] != "P_201" for it in unfiltered["items"])

        # 2. 筛选条件（星标 / 搜索）先筛选再截断 -> 100% 命中第 201 位患者
        starred_roster = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            filter_mode="starred",
            now=now,
            session=sess,
        )
        assert [it["patient_id"] for it in starred_roster["items"]] == ["P_201"]
        assert starred_roster["truncated"] is False

        searched_roster = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            q="第201位重症",
            now=now,
            session=sess,
        )
        assert [it["patient_id"] for it in searched_roster["items"]] == ["P_201"]

        # 3. SBAR 交班清单（即使传入被截断的 roster_override）仍补查并纳入第 201 位，且 5 条待办完整输出无 [:3] 截断
        sbar = worklist_mod.build_sbar_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            now=now,
            session=sess,
            roster_override=unfiltered,
        )
        assert sbar["truncated"] is True
        assert sbar["total_authorized"] == 201
        assert sbar["cap"] == 200
        assert sbar["total_count"] == 1
        assert sbar["items"][0]["patient_id"] == "P_201"
        assert sbar["items"][0]["main_diagnosis"] == "肺炎"
        assert len(sbar["items"][0]["open_todos"]) == 5
        for i in range(1, 6):
            assert f"完整待办{i}" in sbar["plain_text"]

        # 4. 早查房星标清单亦包含第 201 位患者且全部 5 条待办无截断
        morning = worklist_mod.build_morning_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            starred_only=True,
            now=now,
            session=sess,
        )
        assert [it["patient_id"] for it in morning["items"]] == ["P_201"]
        for i in range(1, 6):
            assert f"完整待办{i}" in morning["plain_text"]


def test_codex_r2_9_late_sync_unread_uses_visible_time_and_no_repeat_alert() -> None:
    """#9 迟到同步未读判定：08:00 报告、09:00 已看、11:00 同步、12:00 读取 -> is_late_sync=True 且 has_unread=True；再看后不重复提醒。"""
    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    _state_eng, StateSession = _make_state_session()

    with cdm_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                name="迟到同步测试",
                admission_dept_name="呼吸科",
                admission_datetime=datetime(2026, 4, 1, 9, 0, 0),
            )
        )
        conn.execute(
            LabtestItemReport.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="L-LATE-1",
                test_id="T-LATE-1",
                item_name="PCT",
                result="2.4",
                report_time=datetime(2026, 4, 4, 8, 0, 0),
                update_time=datetime(2026, 4, 4, 11, 0, 0),
            )
        )

    actor = {"actor_id": "doc-late", "institute_id": "H1", "is_global_institute": False}
    tz8 = timezone(timedelta(hours=8))

    with StateSession() as sess:
        # 09:00 医生已查看
        store_mod.mark_viewed(
            actor_id="doc-late",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            scope="case",
            patient_id="P1",
            visit_id="V1",
            viewed_at=datetime(2026, 4, 4, 9, 0, 0, tzinfo=tz8),
            session=sess,
        )
        # 12:00 再次读取：虽然临床时间 08:00 < 09:00，但同步可见时间 11:00 > 09:00 -> 必须 has_unread=True！
        r1 = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            now=datetime(2026, 4, 4, 12, 0, 0),
            session=sess,
        )
        p1 = r1["items"][0]
        assert p1["latest_data_time"] == "2026-04-04T08:00:00"
        assert p1["latest_visible_time"] == "2026-04-04T11:00:00"
        assert p1["is_late_sync"] is True
        assert p1["has_unread"] is True

        # 12:00 再次标记已看 -> 同一份 11:00 同步在 12:30 不再重复标未读
        store_mod.mark_viewed(
            actor_id="doc-late",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            scope="case",
            patient_id="P1",
            visit_id="V1",
            viewed_at=datetime(2026, 4, 4, 12, 0, 0, tzinfo=tz8),
            session=sess,
        )
        r2 = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            now=datetime(2026, 4, 4, 12, 30, 0),
            session=sess,
        )
        assert r2["items"][0]["has_unread"] is False

        # 13:00 报告修订重发（update_time 更新为 13:00）-> 13:10 再次标未读
        with cdm_eng.begin() as conn:
            conn.execute(
                text(
                    "UPDATE labtest_item_report SET update_time = '2026-04-04 13:00:00', report_status = '已修订' "
                    "WHERE document_id = 'L-LATE-1'"
                )
            )
        r3 = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            now=datetime(2026, 4, 4, 13, 10, 0),
            session=sess,
        )
        assert r3["items"][0]["latest_visible_time"] == "2026-04-04T13:00:00"
        assert r3["items"][0]["has_revised"] is True
        assert r3["items"][0]["has_unread"] is True


def test_codex_r2_10_tomorrow_worklist_candidates_and_empty_registration_guard() -> None:
    """#10后半 明日清单临床候选事项独立汇总 + 现场空登记表保护（inpat_registration 0行而 admission_record 有数据）。"""
    from app.database.models.cdm import (
        DailyCourseRecord,
        InpatNondrugOrder,
        LabtestMaster,
    )

    # Part A: 明日清单临床事实候选事项与医生已确认待办严格分离
    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    for extra_model in (DailyCourseRecord, InpatNondrugOrder, LabtestMaster):
        extra_model.__table__.create(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    now = datetime(2026, 4, 4, 16, 0, 0)

    with cdm_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                name="候选测试患者",
                admission_dept_name="普外科",
                admission_datetime=datetime(2026, 4, 1, 9, 0, 0),
            )
        )
        conn.execute(
            AdmissionRecord.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="ADM-1",
                bed_no="8床",
                dept_name="普外科",
            )
        )
        conn.execute(
            DailyCourseRecord.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="DC-1",
                document_title="日常病程记录",
                record_datetime=datetime(2026, 4, 4, 9, 0, 0),
                record_content="患者今日体温正常。诊疗计划：明日复查血常规及CRP。",
            )
        )
        conn.execute(
            InpatNondrugOrder.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                order_id="ORD-SURG-1",
                order_type="手术",
                order_name="腹腔镜胆囊切除术",
                order_status="已审核",
                prescribed_datetime=datetime(2026, 4, 4, 10, 0, 0),
                planned_start_datetime=datetime(2026, 4, 5, 9, 0, 0),
            )
        )
        conn.execute(
            LabtestMaster.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                test_id="LAB-PEND-1",
                labtest_subject="血培养",
                request_datetime=datetime(2026, 4, 4, 11, 0, 0),
                report_datetime=None,
                labtest_result_status="检验中",
            )
        )
        conn.execute(
            ConsultationRecord.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="CON-OPEN-1",
                document_title="麻醉科术前会诊",
                request_time="2026-04-04 13:00:00",
                consultation_time=None,
            )
        )

    actor = {"actor_id": "doc-tmr", "institute_id": "H1", "is_global_institute": False}
    with StateSession() as sess:
        store_mod.create_todos(
            actor_id="doc-tmr",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": "医生已确认：明日复查血钾",
                    "category": "review",
                    "due_date": "2026-04-05",
                }
            ],
            today=now.date(),
            session=sess,
        )
        tmr = worklist_mod.build_tomorrow_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        assert tmr["total_count"] == 1
        assert tmr["candidate_count"] >= 4
        cands = tmr["candidates"]
        assert all(c["is_candidate"] is True for c in cands)
        source_types = {c["source_type"] for c in cands}
        assert {"course_plan", "scheduled_order", "pending_lab_order", "open_consultation"}.issubset(
            source_types
        )
        assert all(bool(c["evidence_label"]) for c in cands)
        # 医生已确认待办与候选事项严格分离
        confirmed_contents = [it["content"] for g in tmr["groups"] for it in g["items"]]
        assert confirmed_contents == ["医生已确认：明日复查血钾"]
        assert "【临床候选事项（待医生确认，未计入已确认待办）】" in tmr["plain_text"]
        assert "腹腔镜胆囊切除术" in tmr["plain_text"]
        assert "血培养" in tmr["plain_text"]
        assert "麻醉科术前会诊" in tmr["plain_text"]

    # Part B: 现场空登记表保护（inpat_registration 可读 0 行 + admission_record 有数据）
    empty_reg_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(empty_reg_eng)
    with empty_reg_eng.begin() as conn:
        # inpat_registration 保持 0 行，仅 admission_record 有 2 例（无出院时间）
        conn.execute(
            AdmissionRecord.__table__.insert(),
            [
                {
                    "institute_id": "H1",
                    "patient_id": "ADM_P1",
                    "visit_id": "V1",
                    "document_id": "ADM-D1",
                    "name": "仅入院记录患者1",
                    "dept_name": "普外科",
                    "admission_datetime": datetime(2026, 4, 2, 10, 0, 0),
                },
                {
                    "institute_id": "H1",
                    "patient_id": "ADM_P2",
                    "visit_id": "V2",
                    "document_id": "ADM-D2",
                    "name": "仅入院记录患者2",
                    "dept_name": "普外科",
                    "admission_datetime": datetime(2026, 4, 3, 10, 0, 0),
                },
            ],
        )

    with StateSession() as sess:
        roster_empty = roster_mod.collect_ward_roster(
            engine=empty_reg_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            window="24h",
            now=now,
            session=sess,
        )
        # 绝不凭无出院时间从 admission_record 推断在院，也绝不当作已确认 0 名在院患者
        assert roster_empty["items"] == []
        assert roster_empty["roster_coverage_status"] == "registration_empty_with_admissions"
        assert "inpat_registration" in roster_empty["roster_coverage_notice"]
        assert roster_empty["signal_status"] == "unavailable"
        assert roster_empty["summary"]["new_report_total"] is None
        assert roster_empty["summary"]["roster_coverage_status"] == "registration_empty_with_admissions"

        morning_empty = worklist_mod.build_morning_worklist(
            engine=empty_reg_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        assert morning_empty["blocked"] is True
        assert morning_empty["roster_coverage_status"] == "registration_empty_with_admissions"
        assert "inpat_registration" in morning_empty["block_reason"]


def test_codex_r3_2_tomorrow_candidates_date_anchor_dedup_and_confirmed_exclusion() -> None:
    """Codex R3 #2 回归：昨日“明日计划”按文书事实日期归属今日不顺延明日；单条去重无标题/正文重复；当天排期不混入明日；确认后刷新/复制/打印均去重。"""
    from app.database.models.cdm import DailyCourseRecord, InpatNondrugOrder

    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    for extra_model in (DailyCourseRecord, InpatNondrugOrder):
        extra_model.__table__.create(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    now = datetime(2026, 4, 4, 12, 0, 0)

    with cdm_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                name="排期去重患者",
                admission_dept_name="心内科",
                admission_datetime=datetime(2026, 4, 1, 9, 0, 0),
            )
        )
        # 1. 4月3日病程“诊疗计划：明日复查血钾。” -> 应归属 4月4日，不可排入 4月5日
        conn.execute(
            DailyCourseRecord.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="DC-YEST",
                document_title="日常病程记录",
                record_datetime=datetime(2026, 4, 3, 15, 0, 0),
                record_content="诊疗计划：明日复查血钾。",
            )
        )
        # 2. 缺失文书日期锚点的病程 -> 不得自动排到明日
        conn.execute(
            DailyCourseRecord.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                document_id="DC-NOTIME",
                document_title="日常病程记录",
                record_datetime=None,
                record_content="诊疗计划：明日复查心电图。",
            )
        )
        # 3. 当天（4月4日）排期医嘱 -> 不可混入 4月5日明日清单
        conn.execute(
            InpatNondrugOrder.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                order_id="ORD-TODAY",
                order_type="检查",
                order_name="当天床旁超声",
                order_status="已审核",
                prescribed_datetime=datetime(2026, 4, 4, 8, 0, 0),
                planned_start_datetime=datetime(2026, 4, 4, 15, 0, 0),
            )
        )
        # 4. 4月5日明确排期医嘱 -> 应纳入 4月5日
        conn.execute(
            InpatNondrugOrder.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                order_id="ORD-TMR",
                order_type="检查",
                order_name="明日冠状动脉CTA",
                order_status="已审核",
                prescribed_datetime=datetime(2026, 4, 4, 9, 0, 0),
                planned_start_datetime=datetime(2026, 4, 5, 10, 0, 0),
            )
        )

    actor = {"actor_id": "doc-r3-2", "institute_id": "H1", "is_global_institute": False}
    with StateSession() as sess:
        tmr1 = worklist_mod.build_tomorrow_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        contents1 = [c["content"] for c in tmr1["candidates"]]
        assert not any("血钾" in c for c in contents1)
        assert not any("心电图" in c for c in contents1)
        assert not any("当天床旁超声" in c for c in contents1)
        assert contents1 == ["排期医嘱：明日冠状动脉CTA"]

        # 将 4月3日病程改为 4月4日写入 -> 4月5日清单仅出现 1 条（不重复“明日复查血钾”和“诊疗计划：明日复查血钾”）
        with cdm_eng.begin() as conn:
            conn.execute(
                text("UPDATE daily_course_record SET record_datetime = '2026-04-04 09:00:00' WHERE document_id = 'DC-YEST'")
            )
        tmr2 = worklist_mod.build_tomorrow_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        potassium_cands = [c for c in tmr2["candidates"] if "血钾" in c["content"]]
        assert len(potassium_cands) == 1
        assert potassium_cands[0]["content"] == "明日复查血钾"
        assert potassium_cands[0]["suggested_due_date"] == "2026-04-05"

        # 医生确认加入待办后，再次刷新明日清单：已确认区有 1 条，候选区及 plain_text 候选段均不再重复出现
        cand = potassium_cands[0]
        store_mod.create_todos(
            actor_id="doc-r3-2",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": cand["institute_id"],
                    "patient_id": cand["patient_id"],
                    "visit_id": cand["visit_id"],
                    "content": cand["content"],
                    "category": cand["category"],
                    "source_type": "plan_tracking",
                    "due_date": cand["suggested_due_date"],
                    "source_ref_hash": cand["source_ref_hash"],
                }
            ],
            today=now.date(),
            session=sess,
        )
        tmr3 = worklist_mod.build_tomorrow_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        assert tmr3["total_count"] == 1
        assert not any("血钾" in c["content"] for c in tmr3["candidates"])
        cand_section = tmr3["plain_text"].split("【临床候选事项", 1)[1]
        assert "血钾" not in cand_section


def test_codex_r3_3_secondary_only_and_raw_main_diag_flag_conflict() -> None:
    """Codex R3 #3 回归：仅次诊断不判主诊断；厂商原始 main_diag_flag 与序号冲突时不猜测。"""
    # 1. 明确主要 + 其他 -> 肺炎
    assert roster_mod._select_main_diagnosis(
        [
            {"diagnosis_type": "入院主要", "diagnosis_no": "1", "diagnosis_name": "肺炎"},
            {"diagnosis_type": "入院其他", "diagnosis_no": "2", "diagnosis_name": "失眠"},
        ]
    ) == ("肺炎", False)

    # 2. 仅有次诊断序号 1 -> 不确认为主诊断
    assert roster_mod._select_main_diagnosis(
        [{"diagnosis_type": "次诊断", "diagnosis_no": "1", "diagnosis_name": "失眠"}]
    ) == ("主诊断待核实", True)

    # 3. 序号 1 与厂商原始 main_diag_flag='1' 冲突 -> 不猜测
    assert roster_mod._select_main_diagnosis(
        [
            {"diagnosis_type": "入院", "diagnosis_no": "1", "diagnosis_name": "肺炎"},
            {"diagnosis_type": "入院", "diagnosis_no": "2", "diagnosis_name": "失眠", "main_diag_flag": "1"},
        ]
    ) == ("主诊断待核实", True)

    # 4. 明确主诊断语义文本（非原始代码）仍可确认
    assert roster_mod._select_main_diagnosis(
        [
            {"diagnosis_type": "入院", "diagnosis_name": "肺炎", "main_diag_flag": "主诊断"},
            {"diagnosis_type": "次诊断", "diagnosis_name": "失眠"},
        ]
    ) == ("肺炎", False)


def test_codex_r3_isolation_department_transfer_roster_and_todos_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R3 隔离核验 #2：患者转科后当前科室与陈旧病案首页不一致时，速览 todo_counts 与 /todos 遵循同一科室授权口径。"""
    from app.database.models.cdm import MedicalRecordFrontpage

    cdm_eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_all_cdm_tables(cdm_eng)
    MedicalRecordFrontpage.__table__.create(cdm_eng)
    _state_eng, StateSession = _make_state_session()
    now = datetime(2026, 4, 4, 10, 0, 0)

    with cdm_eng.begin() as conn:
        # 患者原在心内科（mr 陈旧记录仍为心内科），已转科至普外科（inpat_registration 当前科室为普外科）
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P_XFER",
                visit_id="V1",
                name="转科患者",
                admission_dept_name="心内科",
                discharge_dept_name="普外科",
                admission_datetime=now - timedelta(days=3),
                discharge_datetime=None,
            )
        )
        conn.execute(
            MedicalRecordFrontpage.__table__.insert().values(
                institute_id="H1",
                patient_id="P_XFER",
                visit_id="V1",
                admission_dept_name="心内科",
                discharge_dept_name="心内科",
            )
        )

    # 模拟旧科室主任（心内科）与新科室主任（普外科）
    old_scope = scope_mod.DepartmentCaseScope("H1", "心内科")
    new_scope = scope_mod.DepartmentCaseScope("H1", "普外科")
    actor_old = {"actor_id": "dir-cardio", "institute_id": "H1", "is_global_institute": False}
    actor_new = {"actor_id": "dir-surg", "institute_id": "H1", "is_global_institute": False}

    with StateSession() as sess:
        for actor_id in ("dir-cardio", "dir-surg"):
            store_mod.create_todos(
                actor_id=actor_id,
                institute_id="H1",
                clinical_source_id="independent_cdm",
                items=[
                    {
                        "institute_id": "H1",
                        "patient_id": "P_XFER",
                        "visit_id": "V1",
                        "content": "转科后待办核验",
                        "category": "review",
                        "due_date": "2026-04-04",
                    }
                ],
                today=now.date(),
                session=sess,
            )

        # 1. 同引擎（测试路径）：速览与 /todos（经同一 build_case_authorizer）口径 100% 一致
        old_roster = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor_old,
            case_scope=old_scope,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        old_todos = store_mod.list_todos(
            actor_id="dir-cardio",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            today=now.date(),
            case_authorizer=access_mod.build_case_authorizer(
                case_scope=old_scope, actor=actor_old, engine=cdm_eng
            ),
            session=sess,
        )
        assert old_roster["summary"]["todo_counts"]["open_all"] == 0
        assert old_todos["counts"]["open_all"] == 0
        assert old_roster["items"] == []

        new_roster = roster_mod.collect_ward_roster(
            engine=cdm_eng,
            actor=actor_new,
            case_scope=new_scope,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        new_todos = store_mod.list_todos(
            actor_id="dir-surg",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            today=now.date(),
            case_authorizer=access_mod.build_case_authorizer(
                case_scope=new_scope, actor=actor_new, engine=cdm_eng
            ),
            session=sess,
        )
        assert new_roster["summary"]["todo_counts"]["open_all"] == 1
        assert new_todos["counts"]["open_all"] == 1
        assert [it["patient_id"] for it in new_roster["items"]] == ["P_XFER"]

        # 2. 生产路径（engine=None）：collect_ward_roster 必须调用 case_scope.require_case，与 GET /todos 共用同一口径
        require_calls: list[tuple[str, str, str]] = []
        monkeypatch.setattr(roster_mod, "_active_clinical_engine", lambda _e=None: cdm_eng)
        monkeypatch.setattr(
            scope_mod,
            "_resolve_single_case_department",
            lambda iid, pid, vid, session_factory=None: (require_calls.append((iid, pid, vid)), "普外科")[1],
        )
        prod_old_roster = roster_mod.collect_ward_roster(
            engine=None,
            actor=actor_old,
            case_scope=old_scope,
            clinical_source_id="independent_cdm",
            now=now,
            session=sess,
        )
        assert prod_old_roster["summary"]["todo_counts"]["open_all"] == 0
        assert ("H1", "P_XFER", "V1") in require_calls


def test_codex_r4_2_and_3_explicit_dates_and_cross_day_todo_dedup() -> None:
    """Codex R4 #2 & #3 永久回归：
    - #2 清洗列表序号不误删日期开头数字，准确识别 4月5日/2026-04-05/于4月5日/明日/2天后，并保留正常序号清洗；
    - #3 连续两天相同复查计划分别独立存在（前一日 done/open 均不阻断次日候选与入待办），同日同来源仍保持幂等。
    """
    from app.database.models.cdm import DailyCourseRecord

    cdm_eng = create_engine("sqlite:///:memory:")
    _create_all_cdm_tables(cdm_eng)
    DailyCourseRecord.__table__.create(cdm_eng)
    _state_eng, StateSession = _make_state_session()

    with cdm_eng.begin() as conn:
        conn.execute(
            InpatRegistration.__table__.insert().values(
                institute_id="H1",
                patient_id="P1",
                visit_id="V1",
                name="跨日复查患者",
                admission_dept_name="心内科",
                admission_datetime=datetime(2026, 4, 1, 9, 0, 0),
            )
        )

    actor = {"actor_id": "doc-r4", "institute_id": "H1", "is_global_institute": False}

    def _run_day(doc_id: str, doc_dt: datetime, content: str, query_now: datetime, sess) -> dict:
        with cdm_eng.begin() as conn:
            conn.execute(text("DELETE FROM daily_course_record"))
            conn.execute(
                DailyCourseRecord.__table__.insert().values(
                    institute_id="H1",
                    patient_id="P1",
                    visit_id="V1",
                    document_id=doc_id,
                    document_title="日常病程记录",
                    record_datetime=doc_dt,
                    record_content=content,
                )
            )
        return worklist_mod.build_tomorrow_worklist(
            engine=cdm_eng,
            actor=actor,
            case_scope=None,
            clinical_source_id="independent_cdm",
            now=query_now,
            session=sess,
        )

    with StateSession() as sess:
        # #2 覆盖 5 种目标日期写法 + 正常列表序号清洗（"1. 4月5日..." / "（2）2026-04-05..."）+ 缺日期不猜测
        for raw_plan, doc_day, expected_text in (
            ("诊疗计划：4月5日复查血钾。", 4, "4月5日复查血钾"),
            ("诊疗计划：2026-04-05复查血钾。", 4, "2026-04-05复查血钾"),
            ("诊疗计划：于4月5日复查血钾。", 4, "于4月5日复查血钾"),
            ("诊疗计划：明日复查血钾。", 4, "明日复查血钾"),
            ("诊疗计划：2天后复查血钾。", 3, "2天后复查血钾"),
            ("诊疗计划：1. 4月5日复查血钾。", 4, "4月5日复查血钾"),
            ("诊疗计划：（2）2026-04-05复查血钾。", 4, "2026-04-05复查血钾"),
        ):
            res = _run_day(
                f"DOC-{doc_day}-{expected_text}",
                datetime(2026, 4, doc_day, 9, 0, 0),
                raw_plan,
                datetime(2026, 4, 4, 12, 0, 0),
                sess,
            )
            assert [(c["content"], c["suggested_due_date"]) for c in res["candidates"]] == [
                (expected_text, "2026-04-05")
            ], f"failed for {raw_plan}"

        # 无日期锚点/模糊计划不得猜测排入明日
        res_no_date = _run_day(
            "DOC-NODATE",
            datetime(2026, 4, 4, 9, 0, 0),
            "诊疗计划：择期复查血钾。",
            datetime(2026, 4, 4, 12, 0, 0),
            sess,
        )
        assert res_no_date["candidates"] == []

        # #3 连续两天相同复查计划独立生成与确认：
        # Day 3（4月3日）生成 4月4日候选 -> 确认入待办并标记 done
        day3 = _run_day(
            "D3",
            datetime(2026, 4, 3, 9, 0, 0),
            "诊疗计划：明日复查血钾。",
            datetime(2026, 4, 3, 12, 0, 0),
            sess,
        )
        assert len(day3["candidates"]) == 1
        c_d3 = day3["candidates"][0]
        assert c_d3["suggested_due_date"] == "2026-04-04"

        created_d3 = store_mod.create_todos(
            actor_id="doc-r4",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": c_d3["content"],
                    "category": c_d3["category"],
                    "source_type": "plan_tracking",
                    "due_date": "2026-04-04",
                    "source_ref_hash": c_d3["candidate_id"],
                }
            ],
            today=date(2026, 4, 3),
            session=sess,
        )
        assert created_d3["created_count"] == 1
        store_mod.update_todo(
            actor_id="doc-r4",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            todo_id=created_d3["created"][0]["todo_id"],
            status="done",
            manual_confirm=True,
            session=sess,
        )

        # Day 4（4月4日）同样写“明日复查血钾” -> 前一天 4月4日已完成待办绝不能阻断 4月5日新候选
        day4_before = _run_day(
            "D4",
            datetime(2026, 4, 4, 9, 0, 0),
            "诊疗计划：明日复查血钾。",
            datetime(2026, 4, 4, 12, 0, 0),
            sess,
        )
        assert [(c["content"], c["suggested_due_date"]) for c in day4_before["candidates"]] == [
            ("明日复查血钾", "2026-04-05")
        ]
        c_d4 = day4_before["candidates"][0]
        assert c_d4["candidate_id"] != c_d3["candidate_id"]

        # 确认 4月5日候选入待办 -> 再次刷新同日保持幂等（confirmed=1, candidates=[] 且 plain_text 无待确认段）
        created_d4 = store_mod.create_todos(
            actor_id="doc-r4",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": c_d4["content"],
                    "category": c_d4["category"],
                    "source_type": "plan_tracking",
                    "due_date": "2026-04-05",
                    "source_ref_hash": c_d4["candidate_id"],
                }
            ],
            today=date(2026, 4, 4),
            session=sess,
        )
        assert created_d4["created_count"] == 1
        # 同来源同日期重复确认保持幂等
        dup_d4 = store_mod.create_todos(
            actor_id="doc-r4",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": c_d4["content"],
                    "category": c_d4["category"],
                    "source_type": "plan_tracking",
                    "due_date": "2026-04-05",
                    "source_ref_hash": c_d4["candidate_id"],
                }
            ],
            today=date(2026, 4, 4),
            session=sess,
        )
        assert dup_d4["created_count"] == 0
        assert dup_d4["skipped_count"] == 1

        day4_after = _run_day(
            "D4",
            datetime(2026, 4, 4, 9, 0, 0),
            "诊疗计划：明日复查血钾。",
            datetime(2026, 4, 4, 12, 0, 0),
            sess,
        )
        assert day4_after["total_count"] == 1
        assert day4_after["candidates"] == []
        assert "临床候选事项" not in day4_after["plain_text"]

        # 额外校验：不传 source_ref_hash 的 daily_note_plan 连续两天（open 状态）也可独立创建，同日仍幂等
        plan_day4 = store_mod.create_todos(
            actor_id="doc-r4",
            institute_id="H1",
            clinical_source_id="independent_cdm",
            items=[
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": "复查血常规",
                    "category": "review",
                    "source_type": "daily_note_plan",
                    "due_date": "2026-04-04",
                },
                {
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "content": "复查血常规",
                    "category": "review",
                    "source_type": "daily_note_plan",
                    "due_date": "2026-04-05",
                },
            ],
            today=date(2026, 4, 3),
            session=sess,
        )
        assert plan_day4["created_count"] == 2
        assert plan_day4["skipped_count"] == 0



