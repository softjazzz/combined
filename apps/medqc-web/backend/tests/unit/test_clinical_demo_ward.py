"""临床演示病区及住院全周期体验（MEDQC-CLINICAL-DEMO-WARD-01）端到端隔离回归套件。

覆盖核心红线：
1. 权限门禁与默认关闭（普通医生/质控员 403；授权演示账号默认 official）。
2. 零未来数据泄露（跨管床速览、新动态、查房要点、今日病程、工作清单、诊疗全景、MDT、出院起草、EMR 原文）。
3. 推进下一天（+1天）后住院天数、术后天数、新报告/病理/CT、新入院病例及待办到期态联动变化。
4. 生产质控/评分/统计/医院报表零渗透（一律 403 拒绝演示源；new_task_source 阻断）。
5. 历史病历演示数据源失败闭合（未配置/损坏一律 503，绝不回退生产数据）+ 符合 clinical_demo_pack_v1 合同的便携 SQLite 数据包端到端联合验证。
6. 跨账号、跨数据源、跨病区、跨患者严格隔离与安全重置（仅清当前账号当前演示病区，正式数据及其他账号零污染）。
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.demo_policy import build_demo_capabilities, can_use_clinical_demo_ward
from app.core.security import get_current_user
from app.database import clinical_connection
from app.database.models.clinical_demo_ward import create_clinical_demo_ward_tables
from app.database.models.ward_assistant import create_ward_assistant_tables
from app.routers import (
    clinical_demo_ward as demo_ward_router,
    discharge_records as discharge_router,
    emr_render as emr_router,
    mdt_materials as mdt_router,
    patient_panorama as panorama_router,
    ward_assistant as ward_router,
    ward_assistant_daily_note as daily_note_router,
)
from app.services import clinical_sources
from app.services.clinical_demo_ward import (
    DEMO_HISTORICAL_SOURCE_ID,
    DEMO_STANDARD_SOURCE_ID,
    build_demo_state_source_id,
    demo_context,
    resolve_demo_request_context,
)
from app.services.clinical_demo_ward import session_store as demo_session_store
from app.services.clinical_demo_ward.pack_contract import CONTRACT_VERSION
from app.services.clinical_demo_ward.standard_dataset import (
    STD_INSTITUTE_ID,
    WARD_MEDICINE_ID,
    WARD_SURGERY_ID,
)
from app.services.clinical_demo_ward.time_slicer import clear_sliced_engine_cache
from app.services.discharge_record_gen import draft_store as discharge_draft_store
from app.services.ward_assistant import state_store as ward_state_store

DEMO_ADMIN = {
    "id": "demo-admin-01",
    "email": "admin@medqc.com",
    "role": "admin",
    "roles": ["admin"],
    "is_demo_account": True,
    "institute_id": "HOSP_OFFICIAL_01",
    "display_name": "功能演示账号",
}
DEMO_ADMIN_B = {
    "id": "demo-admin-02",
    "email": "qc@medqc.com",
    "role": "qc_manager",
    "roles": ["qc_manager"],
    "is_demo_account": True,
    "institute_id": "HOSP_OFFICIAL_01",
    "display_name": "第二演示账号",
}
ORDINARY_DOCTOR = {
    "id": "doc-ordinary-01",
    "email": "doctor@hospital.cn",
    "role": "doctor",
    "roles": ["doctor"],
    "is_demo_account": False,
    "institute_id": "HOSP_OFFICIAL_01",
    "display_name": "普通临床医生",
}
ORDINARY_DEPT_QC = {
    "id": "dqc-ordinary-01",
    "email": "deptqc@hospital.cn",
    "role": "dept_qc",
    "roles": ["dept_qc"],
    "is_demo_account": False,
    "institute_id": "HOSP_OFFICIAL_01",
}


def _make_test_app(monkeypatch, active_user_box: dict[str, Any]):
    """构建带完整 clinical_sources.prepare_request + bind_request 依赖链的轻量 FastAPI 测试应用。"""
    clear_sliced_engine_cache()
    mem_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"qc": None}},
    )
    create_ward_assistant_tables(mem_engine)
    create_clinical_demo_ward_tables(mem_engine)
    TestSessionLocal = sessionmaker(bind=mem_engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(ward_state_store, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(demo_session_store, "SessionLocal", TestSessionLocal)

    isolated_discharge_store = discharge_draft_store.DraftSessionStore(db_path=":memory:")
    monkeypatch.setattr(discharge_draft_store, "_DEFAULT_STORE", isolated_discharge_store)
    isolated_todo_history = ward_state_store._DemoTodoHistoryStore(db_path=":memory:")
    monkeypatch.setattr(ward_state_store, "_DEMO_TODO_HISTORY", isolated_todo_history)

    from app.services import auth_store

    _known_users = {
        u["id"]: dict(u, is_active=True)
        for u in (DEMO_ADMIN, DEMO_ADMIN_B, ORDINARY_DOCTOR, ORDINARY_DEPT_QC)
    }
    monkeypatch.setattr(
        auth_store,
        "resolve_user_by_subject",
        lambda subj: dict(_known_users[str(subj).strip()]) if str(subj or "").strip() in _known_users else None,
    )

    async def _auth_and_prepare(request: Request):
        user = active_user_box["user"]
        request.state.current_user = user
        await clinical_sources.prepare_task_material_request(request)
        clinical_sources.prepare_request(request)

    app = FastAPI(
        dependencies=[
            Depends(_auth_and_prepare),
            Depends(clinical_sources.bind_request),
        ]
    )
    from app.routers import medical_records_query as mr_query_router

    app.include_router(demo_ward_router.router)
    app.include_router(ward_router.router)
    app.include_router(daily_note_router.router)
    app.include_router(panorama_router.router)
    app.include_router(discharge_router.router)
    app.include_router(mdt_router.router)
    app.include_router(emr_router.router)
    app.include_router(mr_query_router.router, prefix="/api/medical-records")

    # 额外挂载一个模拟质控路由，验证 prepare_request 物理阻断演示数据源进入正式质控/报表接口
    @app.post("/api/v1/qc/sichuan/workspace/batch-jobs")
    async def _dummy_qc_batch():
        return {"ok": True}

    @app.get("/api/v1/quality-reports/summary")
    async def _dummy_quality_report():
        return {"ok": True}

    app.dependency_overrides[get_current_user] = lambda: active_user_box["user"]
    from app.services.product_activation import require_product_activation

    app.dependency_overrides[require_product_activation] = lambda: None
    return TestClient(app), mem_engine, isolated_discharge_store


def _demo_headers(
    source_id: str = DEMO_STANDARD_SOURCE_ID,
    ward_id: str = WARD_SURGERY_ID,
    clock: str = "2026-04-04T09:30:00",
) -> dict[str, str]:
    return {
        "X-Clinical-Source": source_id,
        "X-Demo-Ward-Id": ward_id,
        "X-Demo-Clock": clock,
    }


def _create_historical_demo_pack(tmp_path: Path) -> Path:
    """按 docs/contracts/clinical-demo-pack-v1.md 生成真实便携历史演示数据包。"""
    pack_dir = tmp_path / "hist_demo_pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "contract_version": CONTRACT_VERSION,
        "pack_id": "hist-pack-test-v1",
        "pack_name": "脱敏历史病历演示包（联调测试）",
        "source_mode": "historical",
        "deidentified": True,
        "generated_at": "2026-04-10T08:00:00+08:00",
        "wards": [
            {
                "ward_id": "hist_ward_gi",
                "ward_name": "消化外科 · 历史脱敏演示病区",
                "department": "消化外科",
                "description": "脱敏历史全周期病例（联调数据包）",
                "default_demo_clock": "2026-05-03T09:00:00",
                "min_demo_clock": "2026-05-01T08:00:00",
                "max_demo_clock": "2026-05-06T18:00:00",
                "timeline_milestones": [
                    {
                        "demo_clock": "2026-05-03T09:00:00",
                        "day_label": "住院第3天",
                        "summary": "历史脱敏病例在院查房",
                    },
                    {
                        "demo_clock": "2026-05-04T09:00:00",
                        "day_label": "住院第4天",
                        "summary": "次日新增病理与复查报告",
                    },
                ],
                "cases": [
                    {
                        "institute_id": "DEMO_HIST_HOSP",
                        "patient_id": "DEMO_HP001",
                        "visit_id": "DEMO_HV001",
                        "bed_no": "21床",
                        "department": "消化外科",
                        "scenario_tag": "historical_deidentified_case",
                        "anchor_admission_time": "2026-05-01T09:00:00",
                        "anchor_discharge_time": "2026-05-06T10:00:00",
                    }
                ],
            }
        ],
    }
    (pack_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    db_path = pack_dir / "demo_cdm.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE inpat_registration (
                institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, patient_name TEXT,
                sex TEXT, age TEXT, bed_no TEXT, admission_dept_name TEXT, discharge_dept_name TEXT,
                admission_datetime TEXT, discharge_datetime TEXT, patient_status TEXT, update_time TEXT
            );
            CREATE TABLE diagnosis (
                institute_id TEXT, patient_id TEXT, visit_id TEXT, diagnosis_id TEXT,
                diagnosis_no TEXT, diagnosis_type TEXT, diagnosis_main TEXT, diagnosis_name TEXT,
                diagnosis_time TEXT
            );
            CREATE TABLE labtest_item_report (
                institute_id TEXT, patient_id TEXT, visit_id TEXT, document_id TEXT,
                test_id TEXT, item_code TEXT, item_name TEXT, result TEXT, unit TEXT,
                abnormal_indicator TEXT, report_time TEXT, report_datetime TEXT, report_status TEXT
            );
            CREATE TABLE discharge_record (
                institute_id TEXT, patient_id TEXT, visit_id TEXT, document_id TEXT,
                document_title TEXT, discharge_datetime TEXT, record_datetime TEXT,
                submit_datetime TEXT, document_status TEXT, record_content TEXT
            );
            """
        )
        conn.execute(
            """
            INSERT INTO inpat_registration VALUES (
                'DEMO_HIST_HOSP','DEMO_HP001','DEMO_HV001','历史患者甲','历史患者甲',
                '男','61','21床','消化外科','消化外科',
                '2026-05-01T09:00:00','2026-05-06T10:00:00','出院','2026-05-06T10:00:00'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO diagnosis VALUES (
                'DEMO_HIST_HOSP','DEMO_HP001','DEMO_HV001','hdx-1','1','入院诊断','1',
                '胃窦部溃疡伴出血','2026-05-01T09:30:00'
            )
            """
        )
        # Day 3 可见检验
        conn.execute(
            """
            INSERT INTO labtest_item_report VALUES (
                'DEMO_HIST_HOSP','DEMO_HP001','DEMO_HV001','hlab-d3','ht-3','HGB','血红蛋白',
                '92','g/L','L','2026-05-03T07:30:00','2026-05-03T07:30:00','已审核'
            )
            """
        )
        # Day 4 未来检验（Day 3 不可见，推进到 Day 4 可见）
        conn.execute(
            """
            INSERT INTO labtest_item_report VALUES (
                'DEMO_HIST_HOSP','DEMO_HP001','DEMO_HV001','hlab-d4','ht-4','HGB','血红蛋白',
                '108','g/L','L','2026-05-04T08:00:00','2026-05-04T08:00:00','已审核'
            )
            """
        )
        # Day 6 未来出院记录（Day 3/4 不可见）
        conn.execute(
            """
            INSERT INTO discharge_record VALUES (
                'DEMO_HIST_HOSP','DEMO_HP001','DEMO_HV001','hdis-d6','出院记录',
                '2026-05-06T10:00:00','2026-05-06T09:30:00','2026-05-06T09:45:00',
                '已提交','未来出院记录正文绝不可在5月3日提前泄露。'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()
    return pack_dir


def test_demo_ward_permission_gating_and_default_off(monkeypatch):
    """权限门禁：仅授权演示/超管账号开放，普通医生/科室质控员全部 403，且默认关闭为 official。"""
    assert can_use_clinical_demo_ward(DEMO_ADMIN) is True
    assert build_demo_capabilities(DEMO_ADMIN)["can_use_clinical_demo_ward"] is True
    assert can_use_clinical_demo_ward(ORDINARY_DOCTOR) is False
    assert can_use_clinical_demo_ward(ORDINARY_DEPT_QC) is False

    user_box = {"user": DEMO_ADMIN}
    client, _, _ = _make_test_app(monkeypatch, user_box)

    # 1. 授权账号默认关闭（official）
    st = client.get("/api/v1/clinical-demo-ward/status")
    assert st.status_code == 200
    body = st.json()["data"]
    assert body["allowed"] is True
    assert body["banner_text"] == "演示数据·仅供体验"
    assert body["active_session"]["demo_mode"] == "official"
    assert len(body["standard_wards"]) == 2

    # 2. 切换普通医生账号：status 返回 allowed=False，写接口与直接伪造演示 Header 一律 403
    user_box["user"] = ORDINARY_DOCTOR
    st_doc = client.get("/api/v1/clinical-demo-ward/status")
    assert st_doc.status_code == 200
    assert st_doc.json()["data"]["allowed"] is False

    assert client.put(
        "/api/v1/clinical-demo-ward/session",
        json={"demo_mode": "standard", "ward_id": WARD_SURGERY_ID},
    ).status_code == 403
    assert client.post("/api/v1/clinical-demo-ward/advance-day", json={"days": 1}).status_code == 403
    assert client.post("/api/v1/clinical-demo-ward/reset", json={}).status_code == 403
    assert (
        client.post(
            "/api/v1/ward-assistant/roster",
            json={"window": "24h"},
            headers=_demo_headers(),
        ).status_code
        == 403
    )

    # 3. 科室质控员同样 403
    user_box["user"] = ORDINARY_DEPT_QC
    assert (
        client.post(
            "/api/v1/ward-assistant/roster",
            json={"window": "24h"},
            headers=_demo_headers(),
        ).status_code
        == 403
    )


def test_demo_ward_zero_future_leakage_and_day_advance_lifecycle(monkeypatch):
    """全周期时间切片与推进：Day 4 严禁泄露任何 Day 5/6/7 资料；推进 +1 天后计时、新报告、新入院与待办正确演变。"""
    user_box = {"user": DEMO_ADMIN}
    client, _, _ = _make_test_app(monkeypatch, user_box)

    # 开启标准演示模式（默认 Day 4 = 2026-04-04T09:30:00）
    put_res = client.put(
        "/api/v1/clinical-demo-ward/session",
        json={"demo_mode": "standard", "ward_id": WARD_SURGERY_ID},
    )
    assert put_res.status_code == 200
    day4_clock = put_res.json()["data"]["active_session"]["demo_clock"]
    assert day4_clock == "2026-04-04T09:30:00"
    h_d4 = _demo_headers(DEMO_STANDARD_SOURCE_ID, WARD_SURGERY_ID, day4_clock)

    # 1. Day 4 管床花名册：4 例在院，未来入院 06床（Day 5）完全不可见，05床尚未手术（post_op_days=None）
    roster_d4 = client.post("/api/v1/ward-assistant/roster", json={"window": "24h"}, headers=h_d4)
    assert roster_d4.status_code == 200
    patients_d4 = {p["visit_id"]: p for p in roster_d4.json()["data"]["items"]}
    assert set(patients_d4.keys()) == {"DEMO_V001", "DEMO_V002", "DEMO_V003", "DEMO_V005"}
    assert "DEMO_V006" not in patients_d4  # 未来入院患者严禁可见
    assert patients_d4["DEMO_V001"]["admission_days"] == 4
    assert patients_d4["DEMO_V001"]["post_op_days"] == 2
    assert patients_d4["DEMO_V002"]["new_critical_count"] == 1
    assert patients_d4["DEMO_V002"]["new_consultation_count"] == 1
    assert patients_d4["DEMO_V005"]["post_op_days"] is None  # Day 5 才手术

    # 2. Day 4 诊疗全景、今日病程取材、出院准备、MDT 准备、EMR 原文：严禁泄露任何 Day 5/6/7 内容
    pano_d4 = client.get(
        f"/api/v1/patient-panorama/DEMO_V001/skeleton?institute_id={STD_INSTITUTE_ID}&patient_id=DEMO_P001",
        headers=h_d4,
    )
    assert pano_d4.status_code == 200
    pano_text_d4 = json.dumps(pano_d4.json(), ensure_ascii=False)
    assert "今日予以拔除腹腔引流管" not in pano_text_d4
    assert "痊愈出院" not in pano_text_d4
    assert "熊去氧胆酸" not in pano_text_d4

    dn_prep_d4 = client.post(
        "/api/v1/ward-assistant/daily-note/prepare",
        json={
            "institute_id": STD_INSTITUTE_ID,
            "patient_id": "DEMO_P001",
            "visit_id": "DEMO_V001",
            "note_type": "senior_round",
            "note_date": "2026-04-04",
        },
        headers=h_d4,
    )
    assert dn_prep_d4.status_code == 200
    dn_data_d4 = dn_prep_d4.json()["data"]
    assert dn_data_d4["senior_round_availability"]["found"] is True  # Day 4 主任查房真实可用
    dn_text_d4 = json.dumps(dn_data_d4, ensure_ascii=False)
    assert "今日予以拔除腹腔引流管" not in dn_text_d4
    assert "熊去氧胆酸" not in dn_text_d4

    dis_prep_d4 = client.post(
        "/api/v1/discharge-records/prepare",
        json={
            "institute_id": STD_INSTITUTE_ID,
            "patient_id": "DEMO_P001",
            "visit_id": "DEMO_V001",
        },
        headers=h_d4,
    )
    assert dis_prep_d4.status_code == 200
    dis_text_d4 = json.dumps(dis_prep_d4.json(), ensure_ascii=False)
    assert "痊愈出院" not in dis_text_d4
    assert "熊去氧胆酸" not in dis_text_d4

    mdt_prep_d4 = client.get(
        f"/api/v1/mdt-materials/prepare?institute_id={STD_INSTITUTE_ID}&patient_id=DEMO_P002&visit_id=DEMO_V002",
        headers=h_d4,
    )
    assert mdt_prep_d4.status_code == 200
    mdt_text_d4 = json.dumps(mdt_prep_d4.json(), ensure_ascii=False)
    assert "中分化腺癌" not in mdt_text_d4  # Day 5 病理回报严禁在 Day 4 泄露

    emr_d4 = client.get(
        f"/api/v1/emr/DEMO_V001/documents?institute_id={STD_INSTITUTE_ID}&patient_id=DEMO_P001&visit_id=DEMO_V001",
        headers=h_d4,
    )
    assert emr_d4.status_code == 200
    emr_docs_d4 = emr_d4.json()["data"]["documents"]
    assert all(d.get("doc_type") != "discharge_record" for d in emr_docs_d4)

    # 2b. 患者选择器/在院切换栏 (GET /api/medical-records/workstation) 严格按演示时钟返回切片病例
    ws_d4 = client.get(
        "/api/medical-records/workstation?hospital_status=all&page=1&page_size=20",
        headers=h_d4,
    )
    assert ws_d4.status_code == 200
    ws_d4_by_vid = {r["visit_id"]: r for r in ws_d4.json()["records"]}
    assert "DEMO_V001" in ws_d4_by_vid
    assert ws_d4_by_vid["DEMO_V001"]["hospitalization_status"] == "inpatient"
    assert "DEMO_V006" not in ws_d4_by_vid
    emr_text_d4 = json.dumps(emr_docs_d4, ensure_ascii=False)
    assert "痊愈出院" not in emr_text_d4
    assert "今日予以拔除腹腔引流管" not in emr_text_d4

    # 3. 在 Day 4 给 01床 创建一条「今日待办(04-04)」和一条「明日待办(04-05)」
    todo_create = client.post(
        "/api/v1/ward-assistant/todos",
        json={
            "items": [
                {
                    "institute_id": STD_INSTITUTE_ID,
                    "patient_id": "DEMO_P001",
                    "visit_id": "DEMO_V001",
                    "content": "Day4当日评估腹腔引流液性状",
                    "category": "review",
                    "due_date": "2026-04-04",
                },
                {
                    "institute_id": STD_INSTITUTE_ID,
                    "patient_id": "DEMO_P001",
                    "visit_id": "DEMO_V001",
                    "content": "Day5明日复查血常规并评估拔管",
                    "category": "review",
                    "due_date": "2026-04-05",
                },
            ]
        },
        headers=h_d4,
    )
    assert todo_create.status_code == 200

    # 4. 点击「进入下一天」推进至 Day 5（2026-04-05T09:30:00）
    adv = client.post("/api/v1/clinical-demo-ward/advance-day", json={"days": 1})
    assert adv.status_code == 200
    day5_clock = adv.json()["data"]["active_session"]["demo_clock"]
    assert day5_clock == "2026-04-05T09:30:00"
    h_d5 = _demo_headers(DEMO_STANDARD_SOURCE_ID, WARD_SURGERY_ID, day5_clock)

    roster_d5 = client.post("/api/v1/ward-assistant/roster", json={"window": "24h"}, headers=h_d5)
    assert roster_d5.status_code == 200
    patients_d5 = {p["visit_id"]: p for p in roster_d5.json()["data"]["items"]}
    # 新入院 06床 顾承志自动出现！
    assert set(patients_d5.keys()) == {"DEMO_V001", "DEMO_V002", "DEMO_V003", "DEMO_V005", "DEMO_V006"}
    assert patients_d5["DEMO_V001"]["admission_days"] == 5
    assert patients_d5["DEMO_V001"]["post_op_days"] == 3
    assert patients_d5["DEMO_V005"]["post_op_days"] == 0  # Day 5 手术转术后当日
    assert patients_d5["DEMO_V006"]["admission_days"] == 1
    # 02床 Day 5 病理回报与 03床 Day 5 CT/淀粉酶回报均已进入近 24h 新报告！
    assert (patients_d5["DEMO_V002"]["new_report_count"] or 0) >= 1
    assert (patients_d5["DEMO_V003"]["new_report_count"] or 0) >= 2

    # 02床 MDT 准备在 Day 5 可见病理回报
    mdt_prep_d5 = client.get(
        f"/api/v1/mdt-materials/prepare?institute_id={STD_INSTITUTE_ID}&patient_id=DEMO_P002&visit_id=DEMO_V002",
        headers=h_d5,
    )
    assert mdt_prep_d5.status_code == 200
    assert "中分化腺癌" in json.dumps(mdt_prep_d5.json(), ensure_ascii=False)

    # 待办在 Day 5 自动演变：04-04 变为超期，04-05 变为今日待办
    todos_d5 = client.get("/api/v1/ward-assistant/todos?bucket=all", headers=h_d5)
    assert todos_d5.status_code == 200
    counts_d5 = todos_d5.json()["data"]["counts"]
    assert counts_d5["overdue"] == 1
    assert counts_d5["today"] == 1

    # 5. 推进至 Day 7（2026-04-07T11:00:00）：01床正式出院，不再出现在院花名册且出院记录可见
    h_d7 = _demo_headers(DEMO_STANDARD_SOURCE_ID, WARD_SURGERY_ID, "2026-04-07T11:00:00")
    roster_d7 = client.post("/api/v1/ward-assistant/roster", json={"window": "24h"}, headers=h_d7)
    assert roster_d7.status_code == 200
    assert "DEMO_V001" not in {p["visit_id"] for p in roster_d7.json()["data"]["items"]}
    emr_d7 = client.get(
        f"/api/v1/emr/DEMO_V001/documents?institute_id={STD_INSTITUTE_ID}&patient_id=DEMO_P001&visit_id=DEMO_V001",
        headers=h_d7,
    )
    assert emr_d7.status_code == 200
    assert "出院记录" in json.dumps(emr_d7.json(), ensure_ascii=False)


def test_demo_source_strictly_blocked_from_production_qc_and_reports(monkeypatch):
    """隔离红线：禁止演示数据源进入任何质控任务、评分、统计或医院报表接口。"""
    user_box = {"user": DEMO_ADMIN}
    client, _, _ = _make_test_app(monkeypatch, user_box)
    headers = _demo_headers()

    for method, url in (
        ("POST", "/api/v1/qc/sichuan/workspace/batch-jobs"),
        ("GET", "/api/v1/quality-reports/summary"),
        ("POST", "/api/medical-records/workstation/qc-summary"),
    ):
        resp = client.request(method, url, headers=headers, json={})
        assert resp.status_code == 403, f"expected 403 on {url}, got {resp.status_code}"
        assert "demo_source_forbidden_for_qc_or_reports" in json.dumps(resp.json(), ensure_ascii=False)

    # new_task_source 在演示上下文中必须抛出明确异常，绝不创建质控任务
    demo_ctx, demo_selection = resolve_demo_request_context(
        current_user=DEMO_ADMIN,
        requested_source_id=DEMO_STANDARD_SOURCE_ID,
        requested_ward_id=WARD_SURGERY_ID,
    )
    with demo_context(demo_ctx), clinical_connection.selected(demo_selection):
        with pytest.raises(ValueError, match="demo_source_cannot_create_qc_task"):
            clinical_sources.new_task_source({"record_refs": []})


def test_historical_demo_source_fail_closed_and_joint_pack_e2e(monkeypatch, tmp_path):
    """历史病历演示模式：未配置/失效严格 503 不回退生产；接入合规数据包后端到端可切片可推进。"""
    monkeypatch.delenv("DEMO_HISTORICAL_PACK_PATH", raising=False)
    monkeypatch.delenv("DEMO_HISTORICAL_CDM_DATABASE_URL", raising=False)
    monkeypatch.delenv("DEMO_HISTORICAL_MANIFEST_PATH", raising=False)

    user_box = {"user": DEMO_ADMIN}
    client, _, _ = _make_test_app(monkeypatch, user_box)

    # 1. 未配置历史数据包 -> status 诚实标记 unavailable，切换与临床读取一律 503 且不回退生产数据
    st = client.get("/api/v1/clinical-demo-ward/status").json()["data"]
    assert st["historical_source"]["available"] is False

    bad_put = client.put(
        "/api/v1/clinical-demo-ward/session",
        json={"demo_mode": "historical"},
    )
    assert bad_put.status_code == 503
    assert bad_put.json()["detail"]["fallback_blocked"] is True

    bad_roster = client.post(
        "/api/v1/ward-assistant/roster",
        json={"window": "24h"},
        headers={"X-Clinical-Source": DEMO_HISTORICAL_SOURCE_ID},
    )
    assert bad_roster.status_code == 503
    assert bad_roster.json()["detail"]["fallback_blocked"] is True

    # 2. 接入符合 clinical_demo_pack_v1 合同的真实历史脱敏 SQLite 数据包 -> 端到端联合验证通过！
    pack_dir = _create_historical_demo_pack(tmp_path)
    monkeypatch.setenv("DEMO_HISTORICAL_PACK_PATH", str(pack_dir))

    st_ok = client.get("/api/v1/clinical-demo-ward/status").json()["data"]
    assert st_ok["historical_source"]["available"] is True
    assert st_ok["historical_source"]["wards"][0]["ward_id"] == "hist_ward_gi"

    ok_put = client.put(
        "/api/v1/clinical-demo-ward/session",
        json={"demo_mode": "historical", "ward_id": "hist_ward_gi"},
    )
    assert ok_put.status_code == 200
    hist_d3 = ok_put.json()["data"]["active_session"]["demo_clock"]
    assert hist_d3 == "2026-05-03T09:00:00"

    h_hist_d3 = _demo_headers(DEMO_HISTORICAL_SOURCE_ID, "hist_ward_gi", hist_d3)
    roster_d3 = client.post("/api/v1/ward-assistant/roster", json={"window": "24h"}, headers=h_hist_d3)
    assert roster_d3.status_code == 200
    pts = roster_d3.json()["data"]["items"]
    assert len(pts) == 1
    assert pts[0]["visit_id"] == "DEMO_HV001"
    assert pts[0]["admission_days"] == 3  # 5月1日入院 -> 5月3日在院第3天，未来5月6日出院已遮蔽！

    # Day 3 严禁泄露 5月4日血红蛋白 108 或 5月6日出院记录
    dyn_d3 = client.post(
        "/api/v1/ward-assistant/cases/dynamics",
        json={
            "institute_id": "DEMO_HIST_HOSP",
            "patient_id": "DEMO_HP001",
            "visit_id": "DEMO_HV001",
            "window": "48h",
        },
        headers=h_hist_d3,
    )
    assert dyn_d3.status_code == 200
    dyn_d3_text = json.dumps(dyn_d3.json(), ensure_ascii=False)
    assert "92" in dyn_d3_text
    assert "108" not in dyn_d3_text
    assert "未来出院记录" not in dyn_d3_text

    # 推进至 Day 4（2026-05-04T09:00:00）：血红蛋白 108 出现，但 5月6日出院记录仍不可见
    adv = client.post("/api/v1/clinical-demo-ward/advance-day", json={"days": 1})
    assert adv.status_code == 200
    h_hist_d4 = _demo_headers(DEMO_HISTORICAL_SOURCE_ID, "hist_ward_gi", "2026-05-04T09:00:00")
    dyn_d4 = client.post(
        "/api/v1/ward-assistant/cases/dynamics",
        json={
            "institute_id": "DEMO_HIST_HOSP",
            "patient_id": "DEMO_HP001",
            "visit_id": "DEMO_HV001",
            "window": "24h",
        },
        headers=h_hist_d4,
    )
    assert dyn_d4.status_code == 200
    dyn_d4_text = json.dumps(dyn_d4.json(), ensure_ascii=False)
    assert "108" in dyn_d4_text
    assert "未来出院记录" not in dyn_d4_text


def test_cross_source_cross_account_cross_ward_isolation_and_safe_reset(monkeypatch):
    """跨源/跨账号/跨病区严格隔离 + 重置演示场景绝不影响正式数据或其他账号/病区。"""
    user_box = {"user": DEMO_ADMIN}
    client, _, _ = _make_test_app(monkeypatch, user_box)

    # 1. 先在正式源写入一条正式待办、一条正式星标与一条正式出院草稿
    ward_state_store.get_or_update_patient_state(
        actor_id=DEMO_ADMIN["id"],
        institute_id="HOSP_OFFICIAL_01",
        clinical_source_id="independent_cdm",
        patient_id="OFF_P1",
        visit_id="OFF_V1",
        is_starred=True,
        personal_memo="正式业务重要备忘",
    )
    ward_state_store.create_todos(
        actor_id=DEMO_ADMIN["id"],
        institute_id="HOSP_OFFICIAL_01",
        clinical_source_id="independent_cdm",
        items=[
            {
                "institute_id": "HOSP_OFFICIAL_01",
                "patient_id": "OFF_P1",
                "visit_id": "OFF_V1",
                "content": "正式业务待办不可被演示重置删除",
                "category": "review",
                "due_date": "2026-04-04",
            }
        ],
    )
    discharge_draft_store.save_session(
        DEMO_ADMIN["id"],
        ("HOSP_OFFICIAL_01", "OFF_P1", "OFF_V1"),
        expected_revision=0,
        material_version="v-official",
        values={"course": "正式出院记录手稿"},
    )

    # 2. Actor A 在标准演示病区1（外科）与病区2（呼吸科）分别写入演示态与出院草稿
    client.put(
        "/api/v1/clinical-demo-ward/session",
        json={"demo_mode": "standard", "ward_id": WARD_SURGERY_ID, "demo_clock": "2026-04-05T09:30:00"},
    )
    h_w1 = _demo_headers(DEMO_STANDARD_SOURCE_ID, WARD_SURGERY_ID, "2026-04-05T09:30:00")
    h_w2 = _demo_headers(DEMO_STANDARD_SOURCE_ID, WARD_MEDICINE_ID, "2026-04-04T09:30:00")

    # 跨病区越权保护：在病区1尝试操作病区2病例 -> 403
    assert (
        client.put(
            "/api/v1/ward-assistant/cases/state",
            json={
                "institute_id": STD_INSTITUTE_ID,
                "patient_id": "DEMO_P101",
                "visit_id": "DEMO_V101",
                "is_starred": True,
            },
            headers=h_w1,
        ).status_code
        == 403
    )

    assert (
        client.put(
            "/api/v1/ward-assistant/cases/state",
            json={
                "institute_id": STD_INSTITUTE_ID,
                "patient_id": "DEMO_P001",
                "visit_id": "DEMO_V001",
                "is_starred": True,
                "personal_memo": "外科演示备忘",
            },
            headers=h_w1,
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/ward-assistant/todos",
            json={
                "institute_id": STD_INSTITUTE_ID,
                "patient_id": "DEMO_P001",
                "visit_id": "DEMO_V001",
                "content": "外科演示待办",
                "category": "memo",
                "due_date": "2026-04-05",
            },
            headers=h_w1,
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/api/v1/discharge-records/draft-session",
            json={
                "institute_id": STD_INSTITUTE_ID,
                "patient_id": "DEMO_P001",
                "visit_id": "DEMO_V001",
                "expected_revision": 0,
                "material_version": "v-demo-w1",
                "values": {"course": "演示出院草稿"},
            },
            headers=h_w1,
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/ward-assistant/todos",
            json={
                "institute_id": STD_INSTITUTE_ID,
                "patient_id": "DEMO_P101",
                "visit_id": "DEMO_V101",
                "content": "呼吸科演示待办",
                "category": "memo",
                "due_date": "2026-04-04",
            },
            headers=h_w2,
        ).status_code
        == 200
    )

    # 3. Actor B 在病区1 写入独立演示待办（不得被 Actor A 看见或重置）
    user_box["user"] = DEMO_ADMIN_B
    assert (
        client.post(
            "/api/v1/ward-assistant/todos",
            json={
                "institute_id": STD_INSTITUTE_ID,
                "patient_id": "DEMO_P001",
                "visit_id": "DEMO_V001",
                "content": "账号B外科演示待办",
                "category": "memo",
                "due_date": "2026-04-05",
            },
            headers=h_w1,
        ).status_code
        == 200
    )
    b_todos = client.get("/api/v1/ward-assistant/todos?bucket=all", headers=h_w1).json()["data"]["items"]
    assert [t["content"] for t in b_todos] == ["账号B外科演示待办"]

    # 4. Actor A 重置外科演示病区
    user_box["user"] = DEMO_ADMIN
    reset_res = client.post(
        "/api/v1/clinical-demo-ward/reset",
        json={"demo_mode": "standard", "ward_id": WARD_SURGERY_ID},
    )
    assert reset_res.status_code == 200
    reset_data = reset_res.json()["data"]
    assert reset_data["active_session"]["demo_clock"] == "2026-04-04T09:30:00"
    assert reset_data["reset_deleted"]["patient_states"] >= 1
    assert reset_data["reset_deleted"]["todos"] == 1
    assert reset_data["reset_deleted"]["discharge_drafts"] == 1

    # 验证 Actor A 外科演示态已清空
    assert client.get("/api/v1/ward-assistant/todos?bucket=all", headers=h_w1).json()["data"]["items"] == []
    # 验证 Actor A 呼吸科演示待办完好无损
    w2_todos = client.get("/api/v1/ward-assistant/todos?bucket=all", headers=h_w2).json()["data"]["items"]
    assert [t["content"] for t in w2_todos] == ["呼吸科演示待办"]
    # 验证 Actor B 外科演示待办完好无损
    user_box["user"] = DEMO_ADMIN_B
    b_todos_after = client.get("/api/v1/ward-assistant/todos?bucket=all", headers=h_w1).json()["data"]["items"]
    assert [t["content"] for t in b_todos_after] == ["账号B外科演示待办"]
    # 验证 Actor A 正式业务数据（待办、星标、出院草稿）100% 完好无损！
    official_todos = ward_state_store.list_todos(
        actor_id=DEMO_ADMIN["id"],
        institute_id="HOSP_OFFICIAL_01",
        clinical_source_id="independent_cdm",
    )
    assert [t["content"] for t in official_todos["items"]] == ["正式业务待办不可被演示重置删除"]
    official_states = ward_state_store.load_patient_states_map(
        actor_id=DEMO_ADMIN["id"],
        institute_id="HOSP_OFFICIAL_01",
        clinical_source_id="independent_cdm",
    )
    assert official_states[("HOSP_OFFICIAL_01", "OFF_P1", "OFF_V1")]["personal_memo"] == "正式业务重要备忘"
    official_dis = discharge_draft_store.load_session(
        DEMO_ADMIN["id"], ("HOSP_OFFICIAL_01", "OFF_P1", "OFF_V1")
    )
    assert official_dis["exists"] is True
    assert official_dis["values"]["course"] == "正式出院记录手稿"


def test_r2_clock_rollback_slicer_precision_manifest_guard_and_security_boundaries(
    monkeypatch, tmp_path: Path
):
    """R2 专项回归：时钟回拨状态隔离、晚提交/修订与纯日期/+08切片、秒级缓存、强清单声明与红队安全边界。"""
    from sqlalchemy import text
    from app.services.clinical_demo_ward import service as demo_svc
    from app.services.clinical_demo_ward.time_slicer import slice_cdm_tables_at_clock

    user_box = {"user": DEMO_ADMIN}
    client, _, isolated_dis = _make_test_app(monkeypatch, user_box)
    case = {
        "institute_id": STD_INSTITUTE_ID,
        "patient_id": "DEMO_P001",
        "visit_id": "DEMO_V001",
    }

    # 1. mark_viewed 必须写入演示业务时钟（严禁泄露真实墙上时钟），推进 Day 5 后新报告保持未读
    h_d4 = _demo_headers(clock="2026-04-04T09:30:00")
    mv = client.post(
        "/api/v1/ward-assistant/watermark/mark-viewed",
        json={"scope": "global"},
        headers=h_d4,
    )
    assert mv.status_code == 200
    assert mv.json()["data"]["last_viewed_at"].startswith("2026-04-04T09:30:00")

    h_d5 = _demo_headers(clock="2026-04-05T09:30:00")
    r_d5 = client.post(
        "/api/v1/ward-assistant/roster",
        json={"window": "since_last"},
        headers=h_d5,
    )
    assert r_d5.status_code == 200
    assert (r_d5.json()["data"]["summary"]["new_report_total"] or 0) > 0

    # 2. Day 4 保存基线草稿/待办 -> Day 6 保存新草稿/待办 -> 回拨 Day 4 隐藏 Day 6 内容且保留 Day 4 有效历史
    assert (
        client.post(
            "/api/v1/ward-assistant/todos",
            json={**case, "content": "DAY4_TASK", "category": "memo", "due_date": "2026-04-04"},
            headers=h_d4,
        ).status_code
        == 200
    )
    h_d6 = _demo_headers(clock="2026-04-06T09:30:00")
    assert (
        client.put(
            "/api/v1/discharge-records/draft-session",
            json={
                **case,
                "expected_revision": 0,
                "material_version": "v-day6",
                "values": {"course": "DAY6_RESULT"},
            },
            headers=h_d6,
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/ward-assistant/todos",
            json={**case, "content": "DAY6_TASK", "category": "memo", "due_date": "2026-04-06"},
            headers=h_d6,
        ).status_code
        == 200
    )
    # 顺时在 Day 6 均可见 Day 4 与 Day 6 待办
    d6_todos = [
        t["content"]
        for t in client.get("/api/v1/ward-assistant/todos?bucket=all", headers=h_d6).json()["data"]["items"]
    ]
    assert "DAY4_TASK" in d6_todos and "DAY6_TASK" in d6_todos

    # 回拨至 Day 4：Day 6 待办与出院草稿均不可见，Day 4 有效历史仍保留
    d4_todos = [
        t["content"]
        for t in client.get("/api/v1/ward-assistant/todos?bucket=all", headers=h_d4).json()["data"]["items"]
    ]
    assert "DAY4_TASK" in d4_todos and "DAY6_TASK" not in d4_todos
    d4_draft = client.post("/api/v1/discharge-records/draft-session/load", json=case, headers=h_d4).json()["data"]
    assert d4_draft["exists"] is False
    assert "DAY6_RESULT" not in json.dumps(d4_draft, ensure_ascii=False)

    # 3. 严格时点切片：12:00 晚提交/修订医嘱、12:00 晚记录病程、纯日期、PG +08、同分钟秒级缓存
    ctx, sel = demo_svc.resolve_demo_request_context(
        current_user=DEMO_ADMIN,
        requested_source_id=DEMO_STANDARD_SOURCE_ID,
        requested_ward_id=WARD_SURGERY_ID,
        requested_clock="2026-04-04T09:30:00",
    )
    earlier, later = "2026-04-04T08:30:00", "2026-04-04T12:00:00"
    strict_tables = {
        "inpat_registration": [
            {**case, "admission_datetime": "2026-04-01 10:00:00+08", "discharge_datetime": "2026-04-07"}
        ],
        "diagnosis": [
            {**case, "diagnosis_name": "Day7未来诊断", "diagnosis_time": "2026-04-07"},
            {**case, "diagnosis_name": "Day7未来+08诊断", "diagnosis_time": "2026-04-07 09:00:00+08"},
            {**case, "diagnosis_name": "Day1合法诊断", "diagnosis_time": "2026-04-01 10:30:00+08"},
        ],
        "inpat_drug_order": [
            {**case, "prescribed_datetime": earlier, "submit_datetime": later, "order_id": "late_submit"},
            {**case, "prescribed_datetime": earlier, "last_modified_datetime": later, "order_id": "late_revision", "order_status": "已执行"},
        ],
        "daily_course_record": [
            {**case, "round_datetime": earlier, "record_datetime": later, "record_content": "late_note"},
            {**case, "record_datetime": "2026-04-03 10:00:00+08", "record_content": "valid_tz_note"},
        ],
    }
    sliced = slice_cdm_tables_at_clock(strict_tables, demo_now=ctx.demo_now)
    assert len(sliced["inpat_registration"]) == 1
    assert sliced["inpat_registration"][0]["discharge_datetime"] is None
    assert sliced["inpat_registration"][0]["patient_status"] == "在院"
    assert [d["diagnosis_name"] for d in sliced["diagnosis"]] == ["Day1合法诊断"]
    assert sliced["inpat_drug_order"] == []
    assert [r["record_content"] for r in sliced["daily_course_record"]] == ["valid_tz_note"]

    # 同分钟回退（09:30:45 -> 09:30:00）须与冷缓存一致
    sec_tables = {
        "inpat_registration": [{**case, "admission_datetime": "2026-04-01T10:00:00"}],
        "daily_course_record": [{**case, "record_datetime": "2026-04-04T09:30:30", "record_content": "half_minute"}],
    }
    monkeypatch.setattr(demo_svc, "get_standard_ward_tables", lambda _: sec_tables)
    clear_sliced_engine_cache()

    def _count_at(sec: str) -> int:
        eng = demo_svc.get_demo_clinical_engine(dict(sel, demo_clock=f"2026-04-04T09:30:{sec}"))
        with eng.connect() as conn:
            return int(conn.execute(text("SELECT COUNT(*) FROM daily_course_record")).scalar() or 0)

    assert [_count_at("45"), _count_at("00")] == [1, 0]
    clear_sliced_engine_cache()
    assert _count_at("00") == 0

    # 4. 历史数据包缺失 deidentified 或 contract_version 必须拒绝（HTTP 503 + demo_historical_source_unavailable）
    pack_dir = _create_historical_demo_pack(tmp_path)
    monkeypatch.setenv("DEMO_HISTORICAL_PACK_PATH", str(pack_dir))
    manifest_path = pack_dir / "manifest.json"
    full_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    for missing_key in ("deidentified", "contract_version"):
        manifest_path.write_text(
            json.dumps({k: v for k, v in full_doc.items() if k != missing_key}),
            encoding="utf-8",
        )
        resp = client.put(
            "/api/v1/clinical-demo-ward/session",
            json={"demo_mode": "historical", "ward_id": "hist_ward_gi", "demo_clock": "2026-05-03T09:00:00"},
        )
        assert resp.status_code == 503
        assert resp.json()["detail"]["code"] == "demo_historical_source_unavailable"
        assert resp.json()["detail"]["fallback_blocked"] is True
    # 恢复合法清单可正常启用（正对照）
    manifest_path.write_text(json.dumps(full_doc), encoding="utf-8")
    ok_resp = client.put(
        "/api/v1/clinical-demo-ward/session",
        json={"demo_mode": "historical", "ward_id": "hist_ward_gi", "demo_clock": "2026-05-03T09:00:00"},
    )
    assert ok_resp.status_code == 200

    # 5. 红队安全边界：emr_render 跨病区/生产病例 403、/style-profiles 403、draft_store 下划线隔离
    r_emr_cross = client.get(
        f"/api/v1/emr/DEMO_V101/documents?institute_id={STD_INSTITUTE_ID}&patient_id=DEMO_P101&visit_id=DEMO_V101",
        headers=h_d4,
    )
    assert r_emr_cross.status_code == 403
    r_emr_prod = client.get(
        "/api/v1/emr/V_PROD/documents?institute_id=HOSP_OFFICIAL_01&patient_id=P_PROD&visit_id=V_PROD",
        headers=h_d4,
    )
    assert r_emr_prod.status_code == 403
    r_style = client.put(
        "/api/v1/discharge-records/style-profiles/default",
        json={"detail_level": "concise"},
        headers=h_d4,
    )
    assert r_style.status_code == 403

    # draft_store clear_scoped 严禁因 SQLite LIKE 下划线通配误删其他病区
    from app.services.clinical_demo_ward.clock import DemoWardContext, demo_context

    fake_ctx_a = DemoWardContext(
        mode="standard",
        source_id=DEMO_STANDARD_SOURCE_ID,
        state_source_id="demo:standard:demo_ward_a",
        ward_id="demo_ward_a",
        demo_now=ctx.demo_now,
        binding="b-a",
    )
    fake_ctx_x = DemoWardContext(
        mode="standard",
        source_id=DEMO_STANDARD_SOURCE_ID,
        state_source_id="demo:standard:demoXwardXa",
        ward_id="demoxwardxa",
        demo_now=ctx.demo_now,
        binding="b-x",
    )
    with demo_context(fake_ctx_a):
        isolated_dis.save_session("actor-like", case, expected_revision=0, material_version="v1", values={"course": "A"})
    with demo_context(fake_ctx_x):
        isolated_dis.save_session("actor-like", case, expected_revision=0, material_version="v1", values={"course": "X"})
    removed = isolated_dis.clear_scoped("actor-like", source_scope="demo:standard:demo_ward_a")
    assert removed == 1
    with demo_context(fake_ctx_x):
        assert isolated_dis.load_session("actor-like", case)["exists"] is True


def test_r2_mdt_demo_worker_embedded_and_standalone_consumption(monkeypatch):
    """R2 专项回归：验证演示病区 MDT 后台消费（内嵌与独立路径共享 worker.run_lease）固化时钟/病区/包版本，并拒绝篡改绑定。"""
    import asyncio
    from types import SimpleNamespace
    from app.services import auth_store
    from app.services.clinical_demo_ward import service as demo_svc
    from app.services.mdt_material import runner as mdt_runner, worker as mdt_worker
    from app.services.mdt_material.jobs import Lease

    monkeypatch.setattr(
        auth_store,
        "resolve_user_by_subject",
        lambda subj: dict(DEMO_ADMIN, is_active=True) if str(subj or "").strip() == DEMO_ADMIN["id"] else None,
    )

    ctx, sel = demo_svc.resolve_demo_request_context(
        current_user=DEMO_ADMIN,
        requested_source_id=DEMO_STANDARD_SOURCE_ID,
        requested_ward_id=WARD_SURGERY_ID,
        requested_clock="2026-04-04T09:30:00",
    )
    case = {
        "institute_id": STD_INSTITUTE_ID,
        "patient_id": "DEMO_P002",
        "visit_id": "DEMO_V002",
    }
    monkeypatch.setattr(mdt_worker, "generation_enabled", lambda: True)
    monkeypatch.setattr(mdt_worker.clinical_sources, "configuration", lambda: None)
    monkeypatch.setattr(mdt_worker.clinical_sources, "_registered_local_case", lambda _case: False)
    monkeypatch.setattr(mdt_worker, "get_product_activation_service", lambda: SimpleNamespace(enforce=lambda: None))

    # 1. 验证独立选择入口 _selection 正确恢复演示病区上下文
    lease_ok = Lease(
        job_id="job-demo-1",
        material_id="mat-demo-1",
        actor_id=DEMO_ADMIN["id"],
        source_id=ctx.state_source_id,
        binding=ctx.binding,
        token="tok-1",
        request={
            **case,
            "mode": "live",
            "scene": "internal",
            "length": "standard",
            "cutoff_time": "2026-04-04T09:30:00+08:00",
            "source_content_hash": "demo-hash-001",
            "source_token": "demo-token-001",
            "discussion_points": [{"text": "明确肝门占位定性与减黄方案", "origin": "doctor"}],
            "departments": ["肝胆胰外科", "肿瘤科"],
            "confirmed": True,
            "_demo_context": {
                "mode": ctx.mode,
                "source_id": ctx.source_id,
                "ward_id": ctx.ward_id,
                "demo_clock": "2026-04-04T09:30:00",
                "pack_fingerprint": ctx.pack_fingerprint,
            },
        },
    )
    selected = mdt_worker._selection(lease_ok, case)
    assert selected["id"] == DEMO_STANDARD_SOURCE_ID
    assert selected["binding"] == ctx.binding
    assert selected["demo_clock"] == "2026-04-04T09:30:00"

    # 2. 验证篡改 binding 或包指纹时强制抛出 409 mdt_source_changed（绝不切正式源）
    lease_bad_binding = Lease(**{**lease_ok.__dict__, "binding": "demo-ward-v1:tampered"})
    with pytest.raises(Exception) as exc_info:
        mdt_worker._selection(lease_bad_binding, case)
    assert getattr(exc_info.value, "status_code", None) == 409

    # 3. 模拟模型端到端执行 run_lease（与内嵌 runner._run_lease_in_thread 复用同一入口）
    seen_demo_clocks: list[str] = []
    completed_payload: dict[str, Any] = {}
    failed_codes: list[str] = []

    class _FakeQueue:
        lease_seconds = 60

        def progress(self, *_args, **_kwargs):
            return True

        def heartbeat(self, *_args, **_kwargs):
            return True

        def complete(self, _lease, **kwargs):
            completed_payload.update(kwargs)
            return True

        def fail(self, _lease, code):
            failed_codes.append(code)
            return True

    def _fake_revalidate(body, *, user, roles, source_id, for_model=True):
        from app.services.clinical_demo_ward.clock import get_demo_context

        active = get_demo_context()
        assert active is not None
        seen_demo_clocks.append(active.demo_now.isoformat(timespec="seconds"))
        return SimpleNamespace(
            snapshot=SimpleNamespace(documents=[]),
            sources=SimpleNamespace(binding_key=ctx.binding),
            prepared=SimpleNamespace(mode="inpatient_live"),
            nominations={},
            privacy=SimpleNamespace(),
            staff_names=set(),
            registration={},
        )

    async def _fake_extract(*_args, **_kwargs):
        return SimpleNamespace(facts=[], segments=[], downgraded=0, cache_hits=0)

    async def _fake_generate_draft(*_args, **_kwargs):
        return {
            "content_json": {"sections": [], "warnings": []},
            "evidence_json": {},
            "stats_json": {},
            "model_info_json": {"model": "fake-mdt-model"},
        }

    monkeypatch.setattr(mdt_worker.context, "revalidate", _fake_revalidate)
    monkeypatch.setattr(mdt_worker.context, "model_client", lambda: SimpleNamespace(model="fake-mdt-model", http_max_concurrency=2))
    monkeypatch.setattr(mdt_worker, "extract_facts", _fake_extract)
    monkeypatch.setattr(mdt_worker, "generate_draft", _fake_generate_draft)
    monkeypatch.setattr(mdt_worker, "model_key", lambda _c: "fake-mdt-model")

    # 独立消费路径 run_lease
    ok_standalone = asyncio.run(mdt_worker.run_lease(_FakeQueue(), lease_ok))
    assert ok_standalone is True
    assert failed_codes == []
    assert seen_demo_clocks == ["2026-04-04T09:30:00"]
    assert completed_payload["model_info"]["model"] == "fake-mdt-model"

    # 内嵌消费路径 runner._run_lease_in_thread
    ok_embedded = mdt_runner._run_lease_in_thread(_FakeQueue(), lease_ok)
    assert ok_embedded is True
    assert seen_demo_clocks == ["2026-04-04T09:30:00", "2026-04-04T09:30:00"]


def test_r3_mdt_review_export_clock_rollback_and_reauthorize(monkeypatch, tmp_path):
    """R3 专项回归：
    1. MDT 持久化 _demo_context 后审阅/打开/导出全链路通过，保留去重一致性校验并拒绝篡改；
    2. 演示时钟回拨后待办还原时点版本、出院/病程草稿 409 冲突零未来泄漏且绝不覆盖未来版本（含文件 SQLite）；
    3. 后台任务重授权在账号不存在/停用/权限撤销/无角色时严格拒绝，禁止默认补授 admin，保留合法账号正向能力。
    """
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.schemas.mdt_material import GenerateRequest
    from app.services import auth_store
    from app.services.clinical_demo_ward import service as demo_svc
    from app.services.clinical_demo_ward.clock import DemoWardContext
    from app.services.mdt_material import access as mdt_access, review as mdt_review, worker as mdt_worker
    from app.services.mdt_material.jobs import Lease
    from app.services.mdt_material.repository import request_key

    # ---- 1. MDT _demo_context 审阅/去重/篡改保护 ----
    ctx, sel = demo_svc.resolve_demo_request_context(
        current_user=DEMO_ADMIN,
        requested_source_id=DEMO_STANDARD_SOURCE_ID,
        requested_ward_id=WARD_SURGERY_ID,
        requested_clock="2026-04-04T09:30:00",
    )
    case = {"institute_id": STD_INSTITUTE_ID, "patient_id": "DEMO_P001", "visit_id": "DEMO_V001"}
    base_data = GenerateRequest.model_validate(
        {
            **case,
            "mode": "live",
            "scene": "internal",
            "length": "standard",
            "cutoff_time": "2026-04-04T09:30:00+08:00",
            "source_content_hash": "demo-hash-r3",
            "source_token": "demo-token-r3",
            "discussion_points": [{"text": "明确术后腹痛评估与进一步方案", "origin": "doctor"}],
            "departments": ["普外科"],
            "confirmed": True,
        }
    ).model_dump(mode="json")
    demo_data = {
        **base_data,
        "_demo_context": {
            "mode": ctx.mode,
            "source_id": ctx.source_id,
            "ward_id": ctx.ward_id,
            "demo_clock": ctx.demo_now.isoformat(timespec="seconds"),
            "pack_fingerprint": ctx.pack_fingerprint,
        },
    }
    valid_row = {
        "inputs_json": demo_data,
        "source_id": ctx.state_source_id,
        "source_binding": ctx.binding,
        "created_by": DEMO_ADMIN["id"],
        "dedup_key": request_key(DEMO_ADMIN["id"], ctx.state_source_id, ctx.binding, demo_data),
        "source_content_hash": demo_data["source_content_hash"],
    }
    parsed = mdt_review.validated_inputs(case, valid_row)
    assert parsed.patient_id == "DEMO_P001"
    with demo_context(ctx), clinical_connection.selected(sel):
        assert mdt_review.validated_inputs(case, valid_row).visit_id == "DEMO_V001"
        # 端到端覆盖：真实准备 -> 带 _demo_context 持久化行 -> ReviewService 打开/审阅/导出全链路
        from app.services.case_material_snapshot import fingerprint as _fp
        from app.services.mdt_material import context as mdt_ctx, export as mdt_export, export_service as mdt_export_svc

        monkeypatch.setattr(mdt_access, "generation_enabled", lambda: True)
        monkeypatch.setattr(mdt_access, "review_enabled", lambda: True)
        monkeypatch.setattr(mdt_access, "export_enabled", lambda: True)
        real_ctx = mdt_ctx.read_case(
            case=case,
            user=DEMO_ADMIN,
            roles={"admin"},
            source_id=ctx.state_source_id,
            mode="live",
            cutoff_time="2026-04-04T09:30:00+08:00",
        )
        real_demo_inputs = GenerateRequest.model_validate(
            {
                **case,
                "mode": "live",
                "scene": "internal",
                "length": "standard",
                "cutoff_time": real_ctx.snapshot.cutoff_time.isoformat(),
                "source_content_hash": real_ctx.prepared.source_content_hash,
                "source_token": real_ctx.prepared.source_token,
                "discussion_points": [{"text": "明确术后腹痛评估与进一步方案", "origin": "doctor"}],
                "departments": ["普外科"],
                "confirmed": True,
            }
        ).model_dump(mode="json")
        real_demo_inputs["_demo_context"] = {
            "mode": ctx.mode,
            "source_id": ctx.source_id,
            "ward_id": ctx.ward_id,
            "demo_clock": ctx.demo_now.isoformat(timespec="seconds"),
            "pack_fingerprint": ctx.pack_fingerprint,
        }
        real_dedup = request_key(DEMO_ADMIN["id"], ctx.state_source_id, ctx.binding, real_demo_inputs)
        demo_content = {
            "schema_version": "mdt-v3",
            "title": {"block_id": "ttl-1", "text": "普外科一病区 MDT 讨论材料", "fact_ids": []},
            "summary": [{"block_id": "sum-1", "text": "患者术后第3天复查评估。", "fact_ids": []}],
            "course": [{"block_id": "crs-1", "text": "住院期间按计划治疗，病情平稳。", "fact_ids": []}],
            "issues": [
                {
                    "point_index": 1,
                    "conflict": {"block_id": "iss-c-1", "text": "明确后续抗感染与复查策略。", "fact_ids": []},
                    "evidence": [{"block_id": "iss-e-1", "text": "术后第3天复查指标平稳。", "fact_ids": []}],
                    "ask_departments": ["普外科"],
                }
            ],
            "discussion_points": [{"id": "dp-1", "text": "明确术后腹痛评估与进一步方案", "origin": "doctor"}],
            "departments": ["普外科"],
            "warnings": [],
            "alerts": [],
            "rule_hints": [],
            "mdt_opinion": [],
            "labs": [],
            "exams": [],
            "orders": [],
        }
        demo_row = {
            "material_id": "mat-demo-r3-1",
            "version": 1,
            "revision": 1,
            "status": "draft",
            "created_by": DEMO_ADMIN["id"],
            "source_id": ctx.state_source_id,
            "source_binding": ctx.binding,
            **case,
            "mode": "live",
            "cutoff_time": real_ctx.snapshot.cutoff_time.isoformat(),
            "inputs_json": real_demo_inputs,
            "dedup_key": real_dedup,
            "source_content_hash": real_ctx.prepared.source_content_hash,
            "reviewed_at": None,
            "reviewed_by": None,
            "content_json": demo_content,
            "evidence_json": {},
            "stats_json": {},
            "model_info_json": {"model": "fake-mdt"},
            "signature": None,
        }
        review_svc = mdt_review.ReviewService(
            SimpleNamespace(engine=None),
            user=DEMO_ADMIN,
            roles={"admin"},
            identity=case,
            scope=mdt_access.DemoMdtCaseScope(actor=DEMO_ADMIN, institute_id=None, department="功能演示"),
            actor_id=DEMO_ADMIN["id"],
            source_id=ctx.state_source_id,
            binding=ctx.binding,
        )
        loaded_ctx = review_svc.load_context(demo_row)
        view_payload = review_svc._view(demo_row, loaded_ctx, None)
        assert view_payload["permissions"]["can_edit"] is True
        assert view_payload["permissions"]["can_review"] is True
        assert "_demo_context" not in view_payload

        # 模拟整篇签署后的导出视图与文本渲染链路（带 _demo_context 的 inputs_json）
        signed_row = {
            **demo_row,
            "revision": 2,
            "status": "reviewed",
            "reviewed_at": ctx.demo_now.isoformat(timespec="seconds"),
            "reviewed_by": DEMO_ADMIN["id"],
            "signature": {
                "revision": 2,
                "content_hash": _fp(demo_content),
                "input_hash": real_dedup,
                "scene": "internal",
                "signer_role": "功能演示审核",
                "admission_hash": _fp(loaded_ctx.snapshot.admission_time.isoformat()),
            },
        }
        monkeypatch.setattr(mdt_export_svc, "_accounts", lambda *_a, **_kw: {})
        assert mdt_export_svc.can_export(signed_row) is True
        prepared_export = mdt_export_svc._prepare(review_svc, signed_row)
        export_opts = mdt_export.ExportOptions(format="text", revision=2, with_ai_appendix=False)
        export_view = mdt_export.build_export_view(prepared_export, export_opts)
        exported_bytes = mdt_export.render_export(export_view, "text")
        assert isinstance(exported_bytes, bytes) and len(exported_bytes) > 0
        assert "普外科一病区 MDT 讨论材料" in exported_bytes.decode("utf-8")

    # 篡改 _demo_context（如携带非法额外键、或非演示源伪造 _demo_context、或破坏去重键）必须 409 拒绝
    tampered_extra = {**demo_data, "_demo_context": {**demo_data["_demo_context"], "injected": True}}
    tampered_row = {
        **valid_row,
        "inputs_json": tampered_extra,
        "dedup_key": request_key(DEMO_ADMIN["id"], ctx.state_source_id, ctx.binding, tampered_extra),
    }
    with pytest.raises(HTTPException) as exc_extra:
        mdt_review.validated_inputs(case, tampered_row)
    assert exc_extra.value.status_code == 409

    official_forged_row = {
        **valid_row,
        "source_id": "independent_cdm",
        "dedup_key": request_key(DEMO_ADMIN["id"], "independent_cdm", ctx.binding, demo_data),
    }
    with pytest.raises(HTTPException) as exc_official:
        mdt_review.validated_inputs(case, official_forged_row)
    assert exc_official.value.status_code == 409

    bad_dedup_row = {**valid_row, "dedup_key": "tampered-dedup-key"}
    with pytest.raises(HTTPException) as exc_dedup:
        mdt_review.validated_inputs(case, bad_dedup_row)
    assert exc_dedup.value.status_code == 409

    # ---- 2. 演示时钟回拨：待办修改/完成状态 & 出院草稿 409 冲突零未来泄漏（内存 + 文件 SQLite） ----
    client, _, _ = _make_test_app(monkeypatch, {"user": DEMO_ADMIN})

    def _goto(day: int) -> dict[str, str]:
        dt = f"2026-04-0{day}T09:30:00"
        client.put(
            "/api/v1/clinical-demo-ward/session",
            json={"demo_mode": "standard", "ward_id": WARD_SURGERY_ID, "demo_clock": dt},
        ).raise_for_status()
        return _demo_headers(clock=dt)

    h4 = _goto(4)
    created_todo = client.post(
        "/api/v1/ward-assistant/todos",
        headers=h4,
        json={**case, "content": "D4 original", "category": "memo", "due_date": "2026-04-04"},
    )
    assert created_todo.status_code == 200
    todo_id = created_todo.json()["data"]["created"][0]["todo_id"]

    h6 = _goto(6)
    patched = client.patch(
        f"/api/v1/ward-assistant/todos/{todo_id}",
        headers=h6,
        json={"content": "D6 updated", "status": "done"},
    )
    assert patched.status_code == 200
    saved_d6 = client.put(
        "/api/v1/discharge-records/draft-session",
        headers=h6,
        json={**case, "expected_revision": 0, "material_version": "v-day6", "values": {"course": "D6 synthetic"}},
    )
    assert saved_d6.status_code == 200

    # 回拨至 Day 4：待办应恢复 Day 4 原始内容且非 done，严禁出现 D6 updated；尝试修改/删除应返回 409 且不覆盖 Day 6
    h4 = _goto(4)
    d4_todos = client.get("/api/v1/ward-assistant/todos?bucket=all", headers=h4)
    assert d4_todos.status_code == 200
    d4_text = json.dumps(d4_todos.json(), ensure_ascii=False)
    assert "D4 original" in d4_text
    assert "D6 updated" not in d4_text
    d4_item = next(x for x in d4_todos.json()["data"]["items"] if x["todo_id"] == todo_id)
    assert d4_item["status"] == "open"
    assert d4_item["completed_at"] is None

    conflict_patch = client.patch(
        f"/api/v1/ward-assistant/todos/{todo_id}",
        headers=h4,
        json={"content": "D4 overwrite attempt"},
    )
    assert conflict_patch.status_code == 409
    assert "D6 updated" not in conflict_patch.text

    conflict_del = client.delete(f"/api/v1/ward-assistant/todos/{todo_id}", headers=h4)
    assert conflict_del.status_code == 409
    assert "D6 updated" not in conflict_del.text

    # 出院草稿 Day 4 加载空白且尝试保存返回 409，严禁回传 D6 synthetic 或 v-day6
    d4_load = client.post("/api/v1/discharge-records/draft-session/load", headers=h4, json=case)
    assert d4_load.status_code == 200
    assert d4_load.json()["data"]["exists"] is False
    assert d4_load.json()["data"]["draft_revision"] == 0

    d4_save_conflict = client.put(
        "/api/v1/discharge-records/draft-session",
        headers=h4,
        json={**case, "expected_revision": 0, "material_version": "v-day4", "values": {"course": "D4 synthetic"}},
    )
    assert d4_save_conflict.status_code == 409
    assert "D6 synthetic" not in d4_save_conflict.text
    assert "v-day6" not in d4_save_conflict.text

    # 切回 Day 6：原待办与出院草稿均完好无损（未被 Day 4 覆盖或删除）
    h6 = _goto(6)
    d6_todos = client.get("/api/v1/ward-assistant/todos?bucket=all", headers=h6)
    assert "D6 updated" in json.dumps(d6_todos.json(), ensure_ascii=False)
    d6_load = client.post("/api/v1/discharge-records/draft-session/load", headers=h6, json=case)
    assert d6_load.json()["data"]["values"]["course"] == "D6 synthetic"

    # 文件 SQLite DraftSessionStore 实测精确清理 + 回拨 409 零未来泄漏
    file_store = discharge_draft_store.DraftSessionStore(db_path=tmp_path / "r3_draft.sqlite")
    def _mk_ctx(ward_key: str, day: int):
        return demo_context(
            DemoWardContext(
                mode="standard",
                source_id=DEMO_STANDARD_SOURCE_ID,
                state_source_id=f"demo:standard:{ward_key}",
                ward_id=ward_key,
                demo_now=datetime(2026, 4, day, 9, 30),
                binding="demo",
            )
        )
    for wkey in ("demo_ward_a", "demoxwardxa"):
        with _mk_ctx(wkey, 6):
            file_store.save_session("fixture", case, expected_revision=0, material_version="v6", values={"course": "D6 synthetic"})
    assert file_store.clear_scoped("fixture", source_scope="demo:standard:demo_ward_a") == 1
    with _mk_ctx("demoxwardxa", 4):
        assert file_store.load_session("fixture", case)["exists"] is False
        with pytest.raises(discharge_draft_store.DraftRevisionConflictError) as sqlite_conflict:
            file_store.save_session("fixture", case, expected_revision=0, material_version="v4", values={"course": "D4 synthetic"})
        assert "D6 synthetic" not in str(vars(sqlite_conflict.value))
        assert "v6" not in str(vars(sqlite_conflict.value))
    with _mk_ctx("demoxwardxa", 6):
        assert file_store.load_session("fixture", case)["values"]["course"] == "D6 synthetic"

    # 病程草稿回拨冲突同样零未来内容泄漏
    with demo_context(ctx):
        pass
    ctx_d6, _ = demo_svc.resolve_demo_request_context(
        current_user=DEMO_ADMIN,
        requested_source_id=DEMO_STANDARD_SOURCE_ID,
        requested_ward_id=WARD_SURGERY_ID,
        requested_clock="2026-04-06T09:30:00",
    )
    with demo_context(ctx_d6):
        ward_state_store.save_daily_note_draft(
            actor_id=DEMO_ADMIN["id"],
            institute_id=STD_INSTITUTE_ID,
            clinical_source_id=ctx_d6.state_source_id,
            patient_id="DEMO_P001",
            visit_id="DEMO_V001",
            note_date="2026-04-04",
            draft_text="D6 future daily note secret",
        )
    with demo_context(ctx):
        assert ward_state_store.load_daily_note_draft(
            actor_id=DEMO_ADMIN["id"],
            institute_id=STD_INSTITUTE_ID,
            clinical_source_id=ctx.state_source_id,
            patient_id="DEMO_P001",
            visit_id="DEMO_V001",
            note_date="2026-04-04",
        ) is None
        with pytest.raises(ward_state_store.WardDraftConflictError) as note_conflict:
            ward_state_store.save_daily_note_draft(
                actor_id=DEMO_ADMIN["id"],
                institute_id=STD_INSTITUTE_ID,
                clinical_source_id=ctx.state_source_id,
                patient_id="DEMO_P001",
                visit_id="DEMO_V001",
                note_date="2026-04-04",
                expected_revision=0,
                draft_text="D4 attempt",
            )
        assert note_conflict.value.server_draft is None
        assert "D6 future daily note secret" not in json.dumps(note_conflict.value.to_detail(), ensure_ascii=False)

    # ---- 3. 后台任务重授权严格拒绝：账号不存在 / 停用 / 权限撤销 / 无角色均 403，禁止默认补 admin ----
    monkeypatch.setattr(mdt_worker, "generation_enabled", lambda: True)
    monkeypatch.setattr(mdt_worker, "get_product_activation_service", lambda: SimpleNamespace(enforce=lambda: None))
    lease = Lease(
        job_id="job-auth-r3",
        material_id="mat-auth-r3",
        actor_id=DEMO_ADMIN["id"],
        source_id=ctx.state_source_id,
        binding=ctx.binding,
        token="tok-r3",
        request=demo_data,
    )

    with demo_context(ctx), clinical_connection.selected(sel):
        # (a) 账号不存在（resolve_user_by_subject 返回 None）-> 403
        monkeypatch.setattr(auth_store, "resolve_user_by_subject", lambda _s: None)
        with pytest.raises(HTTPException) as exc_missing:
            mdt_access.reauthorize(DEMO_ADMIN["id"], case)
        assert exc_missing.value.status_code == 403
        with pytest.raises(HTTPException) as exc_worker_missing:
            mdt_worker._authorize(lease, case)
        assert exc_worker_missing.value.status_code == 403

        # (b) 账号停用（is_active=False）-> 403
        monkeypatch.setattr(auth_store, "resolve_user_by_subject", lambda _s: {**DEMO_ADMIN, "is_active": False})
        with pytest.raises(HTTPException) as exc_inactive:
            mdt_worker._authorize(lease, case)
        assert exc_inactive.value.status_code == 403

        # (c) 演示权限撤销（普通医生）-> 403
        monkeypatch.setattr(auth_store, "resolve_user_by_subject", lambda _s: {**ORDINARY_DOCTOR, "is_active": True})
        with pytest.raises(HTTPException) as exc_revoked:
            mdt_worker._authorize(lease, case)
        assert exc_revoked.value.status_code == 403

        # (d) 无角色主体即使有演示标记也严禁补授 admin -> 403
        roleless_demo = {
            "id": DEMO_ADMIN["id"],
            "email": DEMO_ADMIN["email"],
            "role": "",
            "roles": [],
            "is_active": True,
            "is_demo_account": True,
            "demo_capabilities": {"clinical_demo_ward": True},
        }
        monkeypatch.setattr(auth_store, "resolve_user_by_subject", lambda _s: dict(roleless_demo))
        with pytest.raises(HTTPException) as exc_roleless:
            mdt_worker._authorize(lease, case)
        assert exc_roleless.value.status_code == 403

        # (e) 合法激活演示账号正向放行并保留真实角色
        monkeypatch.setattr(auth_store, "resolve_user_by_subject", lambda _s: {**DEMO_ADMIN, "is_active": True})
        authorized = mdt_worker._authorize(lease, case)
        assert authorized["id"] == DEMO_ADMIN["id"]
        assert authorized["roles"] == ["admin"]
