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
    from app.services.clinical_demo_ward import service as demo_svc
    from app.services.mdt_material import runner as mdt_runner, worker as mdt_worker
    from app.services.mdt_material.jobs import Lease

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
