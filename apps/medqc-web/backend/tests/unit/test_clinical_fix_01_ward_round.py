"""MEDQC-CLINICAL-GEN-FIX-01 专项 A（查房要点）永久合成回归测试（A1–A6）。

全部采用离线合成病例数据，零真实患者 PII、零外部模型调用。
覆盖：
- A1：独立 CDM 物理分库路由与 engine 隔离（independent_cdm / legacy_pg / 1026 样本 / CUSTOMER_TEST / 跨患者 403 拦截 / 禁止误回退）；
- A2：窗前持续用药基线提取（去甲/间羟胺类重复续配临时医嘱与长期医嘱，严防误判首次启用/突然恶化）；
- A3：结构化手术事实与术后分期修复（区分手术发生时间与晚归档修改时间，严守回放 < cutoff 防泄露）；
- A4：术后窗前48h异常检验基线与 lab_trends 回退、跨查房持续血栓线索入模、已回报检查免误降级、在院主诊防丢失且严禁泄露出院诊断、labtest_master 已回报但明细缺失诚实告警；
- A5：医生可见正文清洗 P2/P3/O3 与 imaging_and_pathology 等内部编号，完整保留有效医学语句、[1][2] 引用角标与 SpO2/PaO2/P2>A2/L1 医学缩写。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from app.core import access_control
from app.database import clinical_connection as clinical
from app.routers import patient_panorama
from app.services import clinical_sources as cs
from app.services import doctor_case_scope as dcs
from app.services import ward_round_briefing as ward
from app.services.ward_round_briefing import sources as wr_sources
from app.services.ward_round_briefing.ai_briefing import (
    SourceCatalogEntry,
    build_ai_briefing_prompt,
    build_ai_source_pack,
    extract_lab_trends,
    verify_ai_briefing,
)
from app.services.ward_round_briefing.render import render_brief


def _make_request(
    path: str,
    *,
    method: str = "GET",
    query: str = "",
    headers: dict[str, str] | None = None,
    body: dict | None = None,
) -> Request:
    raw_headers = [(k.lower().encode("utf-8"), v.encode("utf-8")) for k, v in (headers or {}).items()]
    payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": payload_bytes, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query.encode("utf-8"),
        "headers": raw_headers,
    }
    return Request(scope, receive)


@pytest.fixture
def cdm_enabled_settings(tmp_path, monkeypatch):
    passfile = tmp_path / "cdm.pgpass"
    passfile.write_text("127.0.0.1:5432:medqc_sync_cdm:cdm_ro:secret\n", encoding="utf-8")
    monkeypatch.setenv("CDM_PGPASSFILE", str(passfile))
    settings = cs.SourceSettings(
        version=2,
        default_source="independent_cdm",
        legacy_enabled=True,
        cdm=cs.CDMProfile(
            enabled=True,
            host="127.0.0.1",
            port=5432,
            database="medqc_sync_cdm",
            username="cdm_ro",
        ),
    )
    return settings


# ============================================================================
# A1: 独立 CDM 物理分库路由选择、1026 样本保护、跨患者隔离与双库 engine 实测
# ============================================================================


def test_a1_prepare_request_routes_patient_panorama_across_independent_cdm_legacy_1026_and_customer_test(
    cdm_enabled_settings, monkeypatch
):
    monkeypatch.setattr(cs, "configuration", lambda: cdm_enabled_settings)
    monkeypatch.setattr(cs, "fixed_cdm", lambda: True)

    # 1) fixed_cdm + CDM enabled：普通病例 GET/POST 全端点走 independent_cdm
    for method, path, query, body in (
        ("GET", "/api/v1/patient-panorama/V-SYN-1/ward-round", "institute_id=ORG-1&patient_id=P-SYN-1", None),
        ("GET", "/api/v1/patient-panorama/V-SYN-1/skeleton", "institute_id=ORG-1&patient_id=P-SYN-1", None),
        (
            "POST",
            "/api/v1/patient-panorama/V-SYN-1/ward-round/ai-briefing",
            "",
            {"institute_id": "ORG-1", "patient_id": "P-SYN-1", "window": "round", "version": "a" * 64},
        ),
        (
            "POST",
            "/api/v1/patient-panorama/V-SYN-1/ward-round/focus",
            "",
            {"institute_id": "ORG-1", "patient_id": "P-SYN-1", "window": "round", "version": "a" * 64},
        ),
        (
            "POST",
            "/api/v1/patient-panorama/V-SYN-1/summary",
            "",
            {"institute_id": "ORG-1", "patient_id": "P-SYN-1"},
        ),
    ):
        req = _make_request(path, method=method, query=query, body=body)
        asyncio.run(cs.prepare_task_material_request(req))
        cs.prepare_request(req)
        assert req.state.clinical_source["id"] == "independent_cdm"

    # fixed_cdm 下普通病例显式请求 legacy_pg 必须 409 拒绝
    req_forged_legacy = _make_request(
        "/api/v1/patient-panorama/V-SYN-1/ward-round",
        query="institute_id=ORG-1&patient_id=P-SYN-1&source_id=legacy_pg",
    )
    with pytest.raises(HTTPException) as exc_legacy:
        cs.prepare_request(req_forged_legacy)
    assert exc_legacy.value.status_code == 409

    # 2) fixed_cdm + CDM disabled：与 workstation/frontpage-qc 同口径，未指定来源时仅限同库 legacy_pg，
    #    显式请求 independent_cdm 或 legacy_pg 均必须 409 fail-closed（绝不错误切换或放开显式旧库切源）
    disabled = cs.SourceSettings(default_source="independent_cdm", cdm=cs.CDMProfile(enabled=False))
    monkeypatch.setattr(cs, "configuration", lambda: disabled)
    req_disabled_default = _make_request(
        "/api/v1/patient-panorama/V-SYN-1/ward-round",
        query="institute_id=ORG-1&patient_id=P-SYN-1",
    )
    cs.prepare_request(req_disabled_default)
    assert req_disabled_default.state.clinical_source["id"] == "legacy_pg"

    req_disabled_explicit_cdm = _make_request(
        "/api/v1/patient-panorama/V-SYN-1/ward-round",
        query="institute_id=ORG-1&patient_id=P-SYN-1",
        headers={"x-clinical-source": "independent_cdm"},
    )
    with pytest.raises(HTTPException) as exc_dis:
        cs.prepare_request(req_disabled_explicit_cdm)
    assert exc_dis.value.status_code == 409

    req_disabled_explicit_legacy = _make_request(
        "/api/v1/patient-panorama/V-SYN-1/ward-round",
        query="institute_id=ORG-1&patient_id=P-SYN-1&source_id=legacy_pg",
    )
    with pytest.raises(HTTPException) as exc_dis_leg:
        cs.prepare_request(req_disabled_explicit_legacy)
    assert exc_dis_leg.value.status_code == 409

    # 3) 1026 客户样本验证副本（pdfp_* / pdfv_*）：GET 与 POST 均保护在 legacy_pg，不切入 independent_cdm
    monkeypatch.setattr(cs, "configuration", lambda: cdm_enabled_settings)
    monkeypatch.setattr(
        "app.services.validation_material_source.material_source_schema",
        lambda **kw: "validation_copy",
    )
    for method, path, query, body in (
        ("GET", "/api/v1/patient-panorama/pdfv_syn_1/ward-round", "institute_id=H-1026&patient_id=pdfp_syn_1", None),
        (
            "POST",
            "/api/v1/patient-panorama/pdfv_syn_1/ward-round/ai-briefing",
            "",
            {"institute_id": "H-1026", "patient_id": "pdfp_syn_1", "version": "b" * 64},
        ),
    ):
        req_1026 = _make_request(path, method=method, query=query, body=body)
        asyncio.run(cs.prepare_task_material_request(req_1026))
        cs.prepare_request(req_1026)
        assert req_1026.state.clinical_source["id"] == "legacy_pg"

    # 1026 样本缺少 institute_id 或 visit_id 冲突时必须 422 拦截
    req_1026_incomplete = _make_request(
        "/api/v1/patient-panorama/pdfv_syn_1/ward-round",
        query="patient_id=pdfp_syn_1",
    )
    with pytest.raises(HTTPException) as exc_inc:
        cs.prepare_request(req_1026_incomplete)
    assert exc_inc.value.status_code == 422

    req_vid_conflict = _make_request(
        "/api/v1/patient-panorama/V-SYN-1/ward-round/ai-briefing",
        method="POST",
        body={"institute_id": "ORG-1", "patient_id": "P-SYN-1", "visit_id": "V-OTHER"},
    )
    with pytest.raises(HTTPException) as exc_conf:
        asyncio.run(cs.prepare_task_material_request(req_vid_conflict))
    assert exc_conf.value.status_code == 422

    # 4) CUSTOMER_TEST：已登记走 legacy_pg，未登记必须 422 拦截
    monkeypatch.setattr(cs, "_registered_local_case", lambda ref: ref["visit_id"] == "V-REG")
    req_ct_ok = _make_request(
        "/api/v1/patient-panorama/V-REG/ward-round",
        query="institute_id=CUSTOMER_TEST&patient_id=P-CT",
    )
    cs.prepare_request(req_ct_ok)
    assert req_ct_ok.state.clinical_source["id"] == "legacy_pg"

    def _raise_unreg(_ref):
        raise cs.PipelineError("clinical_material_identity_not_registered", 422)

    monkeypatch.setattr(cs, "_registered_local_case", _raise_unreg)
    req_ct_bad = _make_request(
        "/api/v1/patient-panorama/V-UNREG/ward-round",
        query="institute_id=CUSTOMER_TEST&patient_id=P-CT",
    )
    with pytest.raises(HTTPException) as exc_ct:
        cs.prepare_request(req_ct_bad)
    assert exc_ct.value.status_code == 422

    # 5) 同库兼容模式（fixed_cdm=False）：同时兼容 legacy_pg 默认与 independent_cdm 默认
    monkeypatch.setattr(cs, "fixed_cdm", lambda: False)
    compat_legacy = cs.SourceSettings(default_source="legacy_pg", legacy_enabled=True, cdm=cdm_enabled_settings.cdm)
    monkeypatch.setattr(cs, "configuration", lambda: compat_legacy)
    req_compat_leg = _make_request(
        "/api/v1/patient-panorama/V-SYN-1/ward-round",
        query="institute_id=ORG-1&patient_id=P-SYN-1",
    )
    cs.prepare_request(req_compat_leg)
    assert req_compat_leg.state.clinical_source["id"] == "legacy_pg"

    req_compat_cdm_explicit = _make_request(
        "/api/v1/patient-panorama/V-SYN-1/ward-round",
        query="institute_id=ORG-1&patient_id=P-SYN-1&source_id=independent_cdm",
    )
    cs.prepare_request(req_compat_cdm_explicit)
    assert req_compat_cdm_explicit.state.clinical_source["id"] == "independent_cdm"

    monkeypatch.setattr(cs, "configuration", lambda: cdm_enabled_settings)
    req_compat_cdm_def = _make_request(
        "/api/v1/patient-panorama/V-SYN-1/ward-round",
        query="institute_id=ORG-1&patient_id=P-SYN-1",
    )
    cs.prepare_request(req_compat_cdm_def)
    assert req_compat_cdm_def.state.clinical_source["id"] == "independent_cdm"


def test_a1_isolated_split_db_engines_patient_panorama_ward_round_and_cross_patient_isolation(
    cdm_enabled_settings, monkeypatch
):
    """隔离双库引擎端到端实测：业务库不含临床表、独立 CDM 含两例跨科患者，验证 200 正常读取与跨患者 403 拦截。"""
    biz_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    cdm_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    try:
        # 业务库仅含权限表（刻意不建任何临床表，验证绝不误查业务库或返回 503）
        with biz_engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE users (id TEXT PRIMARY KEY, department TEXT, institute_id TEXT, is_active INTEGER)"
            )
            conn.exec_driver_sql(
                "INSERT INTO users VALUES ('u-dept-thoracic', '胸外科', 'ORG-SPLIT', 1)"
            )

        # 独立 CDM 物理库含两例不同科室患者
        with cdm_engine.begin() as conn:
            common = "institute_id TEXT, patient_id TEXT, visit_id TEXT"
            conn.exec_driver_sql(
                f"CREATE TABLE inpat_registration ({common}, name TEXT, admission_datetime TEXT, "
                "admission_dept_name TEXT, discharge_dept_name TEXT)"
            )
            conn.exec_driver_sql(
                "INSERT INTO inpat_registration VALUES "
                "('ORG-SPLIT', 'P-THOR-1', 'V-THOR-1', '合成甲', '2026-08-01 08:00:00', '胸外科', '胸外科')"
            )
            conn.exec_driver_sql(
                "INSERT INTO inpat_registration VALUES "
                "('ORG-SPLIT', 'P-CARD-2', 'V-CARD-2', '合成乙', '2026-08-01 09:00:00', '心内科', '心内科')"
            )
            conn.exec_driver_sql(
                f"CREATE TABLE senior_course_record ({common}, document_id TEXT, document_title TEXT, "
                "dept_name TEXT, record_datetime TEXT, submit_datetime TEXT, update_time TEXT, record_content TEXT)"
            )
            conn.exec_driver_sql(
                "INSERT INTO senior_course_record VALUES "
                "('ORG-SPLIT', 'P-THOR-1', 'V-THOR-1', 'sr-1', '主治医师查房记录', '胸外科', "
                "'2026-08-02 08:00:00', '2026-08-02 08:05:00', '2026-08-02 08:05:00', '术后恢复可，明日复查血常规。')"
            )
            conn.exec_driver_sql(
                f"CREATE TABLE labtest_item_report ({common}, document_id TEXT, test_id TEXT, item_name TEXT, "
                "item_code TEXT, result TEXT, unit TEXT, specimen TEXT, abnormal_indicator TEXT, "
                "report_time TEXT, update_time TEXT)"
            )
            conn.exec_driver_sql(
                "INSERT INTO labtest_item_report VALUES "
                "('ORG-SPLIT', 'P-THOR-1', 'V-THOR-1', 'lab-1', 'T1', '血红蛋白', 'HGB', '102', 'g/L', '全血', 'L', "
                "'2026-08-03 07:00:00', '2026-08-03 07:02:00')"
            )

        cdm_tables = {
            t: [c["name"] for c in inspect(cdm_engine).get_columns(t)]
            for t in inspect(cdm_engine).get_table_names()
        }
        monkeypatch.setattr(cs, "configuration", lambda: cdm_enabled_settings)
        monkeypatch.setattr(cs, "fixed_cdm", lambda: True)
        monkeypatch.setattr(clinical, "get_engine", lambda: cdm_engine if clinical.configured() else None)
        monkeypatch.setattr(patient_panorama, "engine", biz_engine)
        monkeypatch.setattr(wr_sources.assembly, "_default_source_schema", lambda: "main")
        monkeypatch.setattr(
            wr_sources.assembly,
            "_source_engine",
            lambda schema: cdm_engine if clinical.configured() else biz_engine,
        )
        monkeypatch.setattr(
            wr_sources.assembly,
            "_get_table_columns",
            lambda schema, table: cdm_tables.get(table, []) if clinical.configured() else [],
        )
        monkeypatch.setattr(
            "app.services.clinical_read.clinical_read_schema",
            lambda: None,
        )

        # 模拟真实科室只读范围解析：仅允许胸外科患者 V-THOR-1，拒绝心内科患者 V-CARD-2
        class _SplitDeptScope:
            def require_case(self, iid: str, pid: str, vid: str):
                # 验证 enforce_doctor_case_access 运行时已经绑定 independent_cdm 而非业务库
                assert clinical.configured() is True
                assert clinical.get_engine() is cdm_engine
                with cdm_engine.connect() as conn:
                    row = conn.exec_driver_sql(
                        "SELECT admission_dept_name FROM inpat_registration "
                        "WHERE institute_id=? AND patient_id=? AND visit_id=?",
                        (iid, pid, vid),
                    ).first()
                if not row or row[0] != "胸外科":
                    raise HTTPException(403, "仅可查看本科室病历")
                return {"institute_id": iid, "patient_id": pid, "visit_id": vid}

        monkeypatch.setattr(dcs, "resolve_department_case_scope", lambda _uid: _SplitDeptScope())
        monkeypatch.setattr(patient_panorama, "resolve_department_case_scope", lambda _uid: _SplitDeptScope())

        dept_user = {
            "id": "u-dept-thoracic",
            "roles": ["dept_qc"],
            "institute_id": "ORG-SPLIT",
            "department": "胸外科",
        }
        monkeypatch.setattr(access_control, "resolve_current_user_from_token", lambda _tok: dict(dept_user))

        app = FastAPI(
            dependencies=[Depends(access_control.enforce_default_auth), Depends(cs.bind_request)]
        )
        app.dependency_overrides[patient_panorama.get_current_user] = lambda: dict(dept_user)
        app.include_router(patient_panorama.router)
        client = TestClient(app)

        headers = {"Authorization": "Bearer test-token"}

        # 1) 本科室患者在独立 CDM 下返回 200（不再 503），且成功读取 CDM 检验与查房
        resp_ok = client.get(
            "/api/v1/patient-panorama/V-THOR-1/ward-round",
            params={"institute_id": "ORG-SPLIT", "patient_id": "P-THOR-1"},
            headers=headers,
        )
        assert resp_ok.status_code == 200, resp_ok.text
        data = resp_ok.json()["data"]
        assert any("血红蛋白 102 g/L" in f["text"] for f in data["facts"])

        # 2) 跨患者 / 跨科室访问必须严格 403 拦截
        resp_cross = client.get(
            "/api/v1/patient-panorama/V-CARD-2/ward-round",
            params={"institute_id": "ORG-SPLIT", "patient_id": "P-CARD-2"},
            headers=headers,
        )
        assert resp_cross.status_code == 403

        # 3) 独立 CDM engine 不可用时必须 fail-closed 503，绝不回退业务库
        monkeypatch.setattr(clinical, "get_engine", lambda: None)
        with clinical.selected(cs.snapshot(cdm_enabled_settings, "independent_cdm")):
            with pytest.raises(HTTPException) as exc_503:
                patient_panorama._clinical_read_engine()
            assert exc_503.value.status_code == 503
    finally:
        biz_engine.dispose()
        cdm_engine.dispose()


# ============================================================================
# A2: 持续治疗误判为本次新增恶化（合成等价 Case-A ERR-A-08 回归）
# ============================================================================


def test_a2_continuous_pre_window_drug_orders_attach_baseline_and_prompt_guards(monkeypatch):
    t_adm = datetime(2026, 7, 1, 10, 0, 0)
    t_prev_round = datetime(2026, 7, 10, 20, 41, 0)
    t_target_round = datetime(2026, 7, 11, 9, 43, 0)

    # 连续 10 天重复开立常规续配临时医嘱（不同集采/厂商前缀与规格包装），加一条本窗真正新开药与一条窗前已撤销医嘱
    pre_orders = []
    for day in range(1, 11):
        prefix = "(JC)(福安)" if day % 2 else "(集采)(远大)"
        pre_orders.append(
            dict(
                order_id=f"ne-{day}",
                order_name=f"{prefix}重酒石酸去甲肾上腺素注射液(1ml:2mg*10支)",
                repeat_indicator="长期",
                order_status="新开",
                prescribed_datetime=datetime(2026, 7, day, 19, 0, 0),
                submit_datetime=datetime(2026, 7, day, 19, 1, 0),
                update_time=datetime(2026, 7, day, 19, 2, 0),
            )
        )
    pre_orders.append(
        dict(
            order_id="canceled-prior",
            order_name="(JC)示例撤销药物(10mg)",
            order_status="已撤销",
            prescribed_datetime=datetime(2026, 7, 10, 12, 0, 0),
            submit_datetime=datetime(2026, 7, 10, 12, 1, 0),
            update_time=datetime(2026, 7, 10, 12, 2, 0),
        )
    )
    in_window_orders = [
        dict(
            order_id="ne-win",
            order_name="(JC)(福安)重酒石酸去甲肾上腺素注射液(1ml:2mg*10支)",
            order_status="新开",
            prescribed_datetime=datetime(2026, 7, 11, 9, 38, 0),
            submit_datetime=datetime(2026, 7, 11, 9, 38, 10),
            update_time=datetime(2026, 7, 11, 9, 38, 20),
        ),
        dict(
            order_id="new-enteral",
            order_name="(瑞代)肠内营养乳剂(500ml)",
            order_status="新开",
            prescribed_datetime=datetime(2026, 7, 11, 9, 30, 0),
            submit_datetime=datetime(2026, 7, 11, 9, 30, 10),
            update_time=datetime(2026, 7, 11, 9, 30, 20),
        ),
        dict(
            order_id="canceled-retry",
            order_name="(JC)示例撤销药物(10mg)",
            order_status="新开",
            prescribed_datetime=datetime(2026, 7, 11, 9, 10, 0),
            submit_datetime=datetime(2026, 7, 11, 9, 10, 10),
            update_time=datetime(2026, 7, 11, 9, 10, 20),
        ),
        # 未来医嘱（晚于截点），严禁进入上下文
        dict(
            order_id="future-statin",
            order_name="阿托伐他汀钙片(20mg)",
            order_status="新开",
            prescribed_datetime=datetime(2026, 7, 11, 10, 43, 0),
            submit_datetime=datetime(2026, 7, 11, 10, 43, 10),
            update_time=datetime(2026, 7, 11, 10, 43, 20),
        ),
    ]
    fake_rows = {
        "inpat_registration": [dict(admission_datetime=t_adm)],
        "senior_course_record": [
            dict(
                document_id="sr-prev",
                document_title="主治医师查房记录",
                dept_name="重症医学科",
                round_datetime=t_prev_round,
                submit_datetime=t_prev_round,
                update_time=t_prev_round,
                record_content="重症医学科查房，维持循环与抗感染。",
            ),
            dict(
                document_id="sr-target",
                document_title="主任医师查房记录",
                dept_name="重症医学科",
                round_datetime=t_target_round,
                submit_datetime=t_target_round,
                update_time=t_target_round,
                record_content="目标查房内容不得泄露。",
            ),
        ],
        "inpat_drug_order": pre_orders + in_window_orders,
    }
    monkeypatch.setattr(ward, "load_rows", lambda _case: (fake_rows, []))

    ctx = ward.build_brief_context(("ORG-A", "P-A", "V-A"), "round", t_target_round.isoformat(), now=t_target_round)
    ne_fact = next(f for f in ctx.facts if "去甲肾上腺素" in f.display_name)
    assert ne_fact.order_prior_count == 10
    assert ne_fact.order_prior_days == 10
    assert ne_fact.order_prior_first_time == datetime(2026, 7, 1, 19, 0, 0)
    assert ne_fact.order_is_continuation is True

    new_fact = next(f for f in ctx.facts if "肠内营养" in f.display_name)
    assert new_fact.order_prior_count == 0
    assert new_fact.order_is_continuation is False

    canceled_retry_fact = next(f for f in ctx.facts if "示例撤销药物" in f.display_name)
    assert canceled_retry_fact.order_prior_count == 0
    assert canceled_retry_fact.order_is_continuation is False

    pack, catalog = build_ai_source_pack(ctx)
    orders_pack = {item["name"]: item for item in pack["key_orders_not_yet_proven_executed"]}
    ne_pack = next(v for k, v in orders_pack.items() if "去甲肾上腺素" in k)
    assert ne_pack["prior_use_baseline"]["is_continuous_renewal"] is True
    assert ne_pack["prior_use_baseline"]["prior_order_count"] == 10
    assert ne_pack["prior_use_baseline"]["prior_active_days"] == 10
    assert "常规续配" not in ne_pack["prior_use_baseline"]["note"]
    assert "客观开立历史" in ne_pack["prior_use_baseline"]["note"]
    assert "阿托伐他汀" not in json.dumps(pack, ensure_ascii=False)

    prompt = build_ai_briefing_prompt(pack)
    assert "is_continuous_renewal" in prompt
    assert "严禁仅凭窗内重复开立医嘱即推断为“首次启用”" in prompt


# ============================================================================
# A3: 术前术后阶段错位修复（合成等价 Case-B 回归 + 严防未来手术泄露）
# ============================================================================


def test_a3_completed_surgery_overrides_earlier_preop_consult_and_blocks_future_surgery(monkeypatch):
    t_adm = datetime(2025, 8, 6, 8, 23, 0)
    t_preop = datetime(2025, 8, 14, 16, 26, 0)
    t_surg_begin = datetime(2025, 8, 15, 9, 45, 0)
    t_surg_rec = datetime(2025, 8, 15, 12, 18, 0)
    t_prev_round = datetime(2025, 8, 16, 8, 52, 0)
    t_target = datetime(2025, 8, 17, 10, 9, 0)

    fake_rows = {
        "inpat_registration": [dict(admission_datetime=t_adm)],
        "consultation_record": [
            dict(
                document_id="con-preop",
                document_title="麻醉科会诊",
                consultation_time=t_preop,
                submit_datetime=t_preop,
                update_time=t_preop,
                record_content="拟行胸腔镜下右肺上叶结节楔形切除术，ASA 3级，术前评估风险较大。",
            )
        ],
        "surgery_record": [
            dict(
                document_id="surg-0815",
                document_title="手术记录",
                surgery_name="胸腔镜下右肺上叶切除术+纵隔淋巴结清扫术",
                anesthesia_method="静吸复合全麻",
                surgery_begin_time=t_surg_begin,
                record_time=t_surg_rec,
                submit_datetime=t_surg_rec,
                create_time=t_surg_rec,
                # 模拟出院后 1 个月归档修改时间晚于回放截点
                last_modified_datetime=datetime(2025, 9, 18, 14, 0, 0),
                update_time=datetime(2025, 9, 18, 14, 5, 0),
                postoperative_diagnosis="出院后补充的大病理分期不可泄露",
            )
        ],
        "senior_course_record": [
            dict(
                document_id="sr-prev",
                document_title="上级医师查房记录",
                round_datetime=t_prev_round,
                submit_datetime=t_prev_round,
                last_modified_datetime=t_prev_round,
                update_time=datetime(2025, 8, 18, 9, 0, 0),  # 迟同步，仅提供时间锚点
                record_content="不应还原的迟同步正文",
            ),
            dict(
                document_id="sr-target",
                document_title="上级医师查房记录",
                round_datetime=t_target,
                submit_datetime=t_target,
                update_time=t_target,
                record_content="目标查房正文",
            ),
        ],
    }
    monkeypatch.setattr(ward, "load_rows", lambda _case: (fake_rows, []))

    ctx = ward.build_brief_context(("ORG-B", "P-B", "V-B"), "round", t_target.isoformat(), now=t_target)
    assert ctx.review.stage == "术后"
    assert len(ctx.recent_surgeries) == 1
    assert "右肺上叶切除术" in ctx.recent_surgeries[0].local_text
    # 晚修改字段绝不泄露
    assert "出院后补充的大病理分期不可泄露" not in ctx.recent_surgeries[0].local_text

    pack, catalog = build_ai_source_pack(ctx)
    assert pack["context"]["stage"] == "术后"
    assert pack["context"]["postop_day"] == 2
    assert any("右肺上叶切除术" in item["text"] for item in pack["recent_surgeries"])
    assert "出院后补充的大病理分期不可泄露" not in json.dumps(pack, ensure_ascii=False)

    # 反例防泄露：截点之后的未来手术绝不能让阶段误判为“术后”
    fake_rows["surgery_record"][0]["surgery_begin_time"] = datetime(2025, 8, 18, 9, 0, 0)
    fake_rows["surgery_record"][0]["record_time"] = datetime(2025, 8, 18, 11, 0, 0)
    fake_rows["surgery_record"][0]["submit_datetime"] = datetime(2025, 8, 18, 11, 5, 0)
    fake_rows["surgery_record"][0]["create_time"] = datetime(2025, 8, 18, 11, 5, 0)
    ctx_future = ward.build_brief_context(("ORG-B", "P-B", "V-B"), "round", t_target.isoformat(), now=t_target)
    assert ctx_future.recent_surgeries == ()
    assert ctx_future.review.stage == "术前"


# ============================================================================
# A4: 术后低钾/lab_trends、血栓继续线索、已回报 CT 免降级、在院主诊、主表已回报缺明细
# ============================================================================


def test_a4_1_and_a4_2_postop_hypokalemia_lab_trends_transfer_in_and_continuing_vte(monkeypatch):
    t_adm = datetime(2025, 8, 6, 8, 23, 0)
    t_prev_round = datetime(2025, 8, 16, 8, 52, 0)
    t_target = datetime(2025, 8, 17, 10, 9, 0)

    fake_rows = {
        "inpat_registration": [dict(admission_datetime=t_adm)],
        "senior_course_record": [
            dict(
                document_id="sr-prev",
                document_title="上级医师查房记录",
                round_datetime=t_prev_round,
                submit_datetime=t_prev_round,
                last_modified_datetime=t_prev_round,
                update_time=datetime(2025, 8, 18, 9, 0, 0),
                record_content="迟同步正文",
            ),
            dict(
                document_id="sr-target",
                document_title="上级医师查房记录",
                round_datetime=t_target,
                submit_datetime=t_target,
                update_time=t_target,
                record_content="目标查房",
            ),
        ],
        "transfer_in_record": [
            dict(
                document_id="tr-0816",
                document_title="转入记录",
                record_datetime=datetime(2025, 8, 16, 9, 51, 0),
                submit_datetime=datetime(2025, 8, 16, 9, 55, 0),
                update_time=datetime(2025, 8, 16, 9, 55, 0),
                record_content="",  # 仅结构化字段有内容
                transferout_department="重症医学科",
                transferin_department="胸外科",
                current_situation="神志清，双胸腔闭式引流管在位畅引流淡血性液140ml，心率64次/分，律齐。",
                transfer_treatment_plan="继续补钾及抗凝治疗，明日复查血常规。",
            )
        ],
        "exam_item_report": [
            dict(
                document_id="ex-vte",
                report_time=datetime(2025, 8, 15, 20, 1, 0),
                update_time=datetime(2025, 8, 15, 20, 5, 0),
                exam_conclusion="左侧小腿肌内静脉血栓",
            ),
            dict(
                document_id="ex-ct-0817",
                report_time=datetime(2025, 8, 17, 8, 51, 0),
                update_time=datetime(2025, 8, 17, 8, 55, 0),
                exam_conclusion="右肺上叶切除术后改变，双肺散在炎症，双侧胸腔少量积液。",
            ),
        ],
        "labtest_item_report": [
            # 08-15 术后血气低钾 -> 08-16 07:09 血气血钾仍偏低（落在窗口起点前 2 小时内）
            dict(
                document_id="abg-k-1",
                test_id="T-ABG-1",
                item_name="钾测定",
                item_code="K",
                result="2.80",
                unit="mmol/L",
                specimen="动脉血",
                abnormal_indicator="L",
                report_time=datetime(2025, 8, 15, 13, 8, 0),
                update_time=datetime(2025, 8, 15, 13, 10, 0),
            ),
            dict(
                document_id="abg-k-2",
                test_id="T-ABG-2",
                item_name="钾测定",
                item_code="K",
                result="3.40",
                unit="mmol/L",
                specimen="动脉血",
                abnormal_indicator="L",
                report_time=datetime(2025, 8, 16, 7, 9, 0),
                update_time=datetime(2025, 8, 16, 7, 11, 0),
            ),
            # 08-16 00:06 血清钾（不同标本，严禁与动脉血混算差值）
            dict(
                document_id="ser-k-1",
                test_id="T-SER-1",
                item_name="钾测定",
                item_code="K",
                result="3.72",
                unit="mmol/L",
                specimen="血清",
                abnormal_indicator="",
                report_time=datetime(2025, 8, 16, 0, 6, 0),
                update_time=datetime(2025, 8, 16, 0, 8, 0),
            ),
        ],
    }
    monkeypatch.setattr(ward, "load_rows", lambda _case: (fake_rows, []))

    ctx = ward.build_brief_context(("ORG-B", "P-B", "V-B"), "round", t_target.isoformat(), now=t_target)
    # 1) 窗前48h异常检验基线被捕获，lab_trends 不再为空，且动脉血与血清严格隔离
    assert any(f.metric == "K" and f.specimen == "动脉血" and f.value_raw == "3.40" and f.previous_value == "2.80" for f in ctx.recent_lab_baselines)
    trends = extract_lab_trends(ctx)
    assert len(trends) == 1
    assert trends[0]["specimen"] == "动脉血"
    assert trends[0]["previous"] == "2.80" and trends[0]["current"] == "3.40" and trends[0]["delta"] == "+0.6"

    # 2) 转入记录结构化内容进入 bedside 及 AI 上下文
    assert any("140ml" in b.local_text or "心率64次/分" in b.local_text for b in ctx.bedside)

    # 3) 跨查房持续线索（左侧小腿肌内静脉血栓）进入 AI source pack 且可点击溯源
    pack, catalog = build_ai_source_pack(ctx)
    assert any("左侧小腿肌内静脉血栓" in item["origin_text"] for item in pack.get("continuing_issues", []))
    k_sid = next(sid for sid, e in catalog.items() if e.category == "continuing" and "静脉血栓" in e.summary_text)
    assert catalog[k_sid].rendered_sources[0]["document_id"] == "ex-vte"
    assert any(
        item["item"] == "钾测定" and item.get("window_scope") and item.get("previous") == "2.80"
        for item in pack["lab_changes_and_abnormals"]
    )


def test_a4_3_reported_exam_matched_to_order_prevents_false_downgrade_and_preserves_unreported_guard(monkeypatch):
    t_adm = datetime(2025, 8, 6, 8, 23, 0)
    t_prev_round = datetime(2025, 8, 16, 8, 52, 0)
    t_target = datetime(2025, 8, 17, 10, 9, 0)

    fake_rows = {
        "inpat_registration": [dict(admission_datetime=t_adm)],
        "consultation_record": [
            dict(
                document_id="con-1",
                document_title="呼吸科会诊",
                consultation_time=datetime(2025, 8, 16, 10, 0, 0),
                submit_datetime=datetime(2025, 8, 16, 10, 5, 0),
                update_time=datetime(2025, 8, 16, 10, 5, 0),
                record_content="建议复查胸部CT。待可肠内营养后加用阿托伐他汀。建议完善骨扫描。",
            )
        ],
        "inpat_nondrug_order": [
            dict(
                order_id="ord-ct",
                order_name="胸部螺旋CT平扫(含膈上肋骨)",
                order_status="新开",
                prescribed_datetime=datetime(2025, 8, 17, 8, 11, 0),
                submit_datetime=datetime(2025, 8, 17, 8, 11, 10),
                update_time=datetime(2025, 8, 17, 8, 11, 20),
            ),
            dict(
                order_id="ord-bone",
                order_name="全身骨显像",
                order_status="新开",
                prescribed_datetime=datetime(2025, 8, 17, 8, 20, 0),
                submit_datetime=datetime(2025, 8, 17, 8, 20, 10),
                update_time=datetime(2025, 8, 17, 8, 20, 20),
            ),
        ],
        "inpat_drug_order": [
            dict(
                order_id="ord-en",
                order_name="肠内营养乳剂(500ml)",
                order_status="新开",
                prescribed_datetime=datetime(2025, 8, 17, 9, 0, 0),
                submit_datetime=datetime(2025, 8, 17, 9, 0, 10),
                update_time=datetime(2025, 8, 17, 9, 0, 20),
            ),
        ],
        "exam_item_report": [
            dict(
                order_id="ord-ct",
                document_id="ex-ct-0851",
                exam_item_name="胸部CT平扫",
                report_time=datetime(2025, 8, 17, 8, 51, 0),
                update_time=datetime(2025, 8, 17, 8, 52, 0),
                exam_conclusion="右肺上叶切除术后改变，双肺散在炎症，双侧胸腔少量积液。",
            )
        ],
        "senior_course_record": [
            dict(
                document_id="sr-prev",
                document_title="上级医师查房记录",
                round_datetime=t_prev_round,
                submit_datetime=t_prev_round,
                update_time=t_prev_round,
                record_content="复查胸部CT。",
            ),
            dict(
                document_id="sr-target",
                document_title="上级医师查房记录",
                round_datetime=t_target,
                submit_datetime=t_target,
                update_time=t_target,
                record_content="目标查房。",
            ),
        ],
    }
    monkeypatch.setattr(ward, "load_rows", lambda _case: (fake_rows, []))

    ctx = ward.build_brief_context(("ORG-B", "P-B", "V-B"), "round", t_target.isoformat(), now=t_target)
    pack, catalog = build_ai_source_pack(ctx)

    ct_order_pack = next(o for o in pack["key_orders_not_yet_proven_executed"] if "胸部螺旋CT" in o["name"])
    e_sid = ct_order_pack["matched_report_source_id"]
    assert e_sid.startswith("E")
    o_ct_sid = ct_order_pack["source_id"]
    o_bone_sid = next(o["source_id"] for o in pack["key_orders_not_yet_proven_executed"] if "骨显像" in o["name"])
    o_en_sid = next(o["source_id"] for o in pack["key_orders_not_yet_proven_executed"] if "肠内营养" in o["name"])
    p_sid = next(sid for sid in catalog if sid.startswith("P"))

    raw = {
        "plan_followup": [
            # 1) 已回报胸部 CT，即便模型漏引 E1 且误写“仅见开立医嘱”，程序自动挂接 E1 并升级为“已见落实线索”
            {"plan": "复查胸部CT", "status": "仅见开立医嘱，待核实执行", "detail": "已开立胸部CT医嘱", "source_ids": [p_sid, o_ct_sid]},
            # 2) 未回报的骨显像医嘱被模型夸大为“已见落实线索” -> 仍严格降级为“仅见开立医嘱，待核实执行”
            {"plan": "完善骨扫描", "status": "已见落实线索", "detail": "已开立医嘱", "source_ids": [p_sid, o_bone_sid]},
            # 3) 前置条件已开但目标他汀未开 -> 模型保守标为“部分进展”不得被覆写为“仅见开立医嘱”
            {"plan": "肠内营养后加用阿托伐他汀", "status": "部分进展", "detail": "已开肠内营养，他汀待开立", "source_ids": [p_sid, o_en_sid]},
        ]
    }
    verified, stats = verify_ai_briefing(raw, catalog)
    by_plan = {item["plan"]: item for item in verified["plan_followup"]}

    assert by_plan["复查胸部CT"]["status"] == "已见落实线索"
    assert e_sid in by_plan["复查胸部CT"]["source_ids"]
    assert by_plan["完善骨扫描"]["status"] == "仅见开立医嘱，待核实执行"
    assert by_plan["肠内营养后加用阿托伐他汀"]["status"] == "部分进展"
    assert stats["order_status_downgraded"] == 1


def test_a4_4_and_a4_5_inpatient_diagnosis_and_reported_lab_master_missing_details(monkeypatch):
    t_adm = datetime(2026, 9, 22, 23, 43, 0)
    t_prev_round = datetime(2026, 9, 25, 10, 30, 0)
    t_target = datetime(2026, 9, 27, 9, 37, 44)

    fake_rows = {
        "inpat_registration": [dict(admission_datetime=t_adm)],
        "admission_record_diagnosis": [
            dict(
                document_id="adx-1",
                diagnosis_id="D-1",
                diagnosis_type="入院诊断",
                diagnosis_name="1.急性上消化道出血",
                diagnosis_datetime=datetime(2026, 9, 22, 23, 50, 0),
                submit_datetime=datetime(2026, 9, 23, 0, 10, 0),
                update_time=datetime(2026, 9, 23, 0, 10, 0),
            ),
            dict(
                document_id="adx-2",
                diagnosis_id="D-2",
                diagnosis_type="入院诊断",
                diagnosis_name="2.胆囊结石伴急性胆囊炎",
                diagnosis_datetime=datetime(2026, 9, 23, 10, 0, 0),
                submit_datetime=datetime(2026, 9, 23, 10, 5, 0),
                update_time=datetime(2026, 9, 23, 10, 5, 0),
            ),
        ],
        "diagnosis": [
            # 出院诊断与晚修改诊断必须被严格屏蔽，严防未来信息泄露
            dict(
                document_id="ddx-future",
                diagnosis_id="D-99",
                diagnosis_type="出院主要诊断",
                diagnosis_name="不应泄露的未来出院诊断",
                diagnosis_datetime=datetime(2026, 9, 23, 10, 0, 0),
                update_time=datetime(2026, 9, 23, 10, 5, 0),
            ),
        ],
        "consultation_record": [
            dict(
                document_id="con-surg",
                document_title="普通外科会诊",
                consultation_time=datetime(2026, 9, 23, 16, 55, 0),
                submit_datetime=datetime(2026, 9, 23, 17, 0, 0),
                update_time=datetime(2026, 9, 23, 17, 0, 0),
                record_content="考虑胆囊结石伴急性胆囊炎，右上腹压痛，墨菲氏征(+)，建议保守治疗。",
            )
        ],
        "senior_course_record": [
            dict(
                document_id="sr-prev",
                document_title="主治医师查房记录",
                round_datetime=t_prev_round,
                submit_datetime=datetime(2026, 9, 26, 9, 14, 0),
                last_modified_datetime=datetime(2026, 9, 26, 9, 14, 0),
                update_time=datetime(2026, 9, 28, 8, 0, 0),  # 迟同步，正文排除
                record_content="迟同步正文",
            ),
            dict(
                document_id="sr-target",
                document_title="主任医师查房记录",
                round_datetime=t_target,
                submit_datetime=t_target,
                update_time=t_target,
                record_content="目标查房。",
            ),
        ],
        "inpat_nondrug_order": [
            dict(
                order_id="ord-dd",
                order_name="血浆D-二聚体测定",
                order_status="新开",
                prescribed_datetime=datetime(2026, 9, 26, 9, 24, 20),
                submit_datetime=datetime(2026, 9, 26, 9, 24, 30),
                update_time=datetime(2026, 9, 26, 9, 24, 30),
            ),
        ],
        "labtest_master": [
            # 08:52 已回报（早于 09:37 截点），但 labtest_item_report 缺失明细
            dict(
                test_id="T-DD-0927",
                order_id="ord-dd",
                labtest_subject="血浆D-二聚体/FDP",
                specimen="血浆",
                request_datetime=datetime(2026, 9, 26, 9, 24, 20),
                report_datetime=datetime(2026, 9, 27, 8, 52, 13),
                update_time=datetime(2026, 9, 27, 8, 53, 0),
            ),
            # 09:41 回报（晚于 09:37 截点），属于未来回报，必须严格排除
            dict(
                test_id="T-ALB-FUTURE",
                order_id="ord-alb",
                labtest_subject="白蛋白测定",
                specimen="血清",
                request_datetime=datetime(2026, 9, 26, 9, 24, 20),
                report_datetime=datetime(2026, 9, 27, 9, 41, 53),
                update_time=datetime(2026, 9, 27, 9, 42, 0),
            ),
        ],
        "labtest_item_report": [],
    }
    monkeypatch.setattr(ward, "load_rows", lambda _case: (fake_rows, []))

    ctx = ward.build_brief_context(("ORG-C", "P-C", "V-C"), "round", t_target.isoformat(), now=t_target)
    # 1) 在院主诊进入上下文，且出院诊断绝不泄露
    diag_texts = [d.local_text for d in ctx.active_diagnoses]
    assert any("胆囊结石伴急性胆囊炎" in t for t in diag_texts)
    assert not any("不应泄露的未来出院诊断" in t for t in diag_texts)

    # 2) 主表 08:52 已回报但明细缺失 -> 诚实告警；09:41 未来回报严禁泄露
    assert len(ctx.reported_labs_missing_details) == 1
    assert "09-27 08:52" in ctx.reported_labs_missing_details[0].local_text
    assert "明细数据缺失" in ctx.reported_labs_missing_details[0].local_text
    assert any("明细表缺失" in g for g in ctx.gaps)

    pack, catalog = build_ai_source_pack(ctx)
    serialized = json.dumps(pack, ensure_ascii=False)
    assert "胆囊结石伴急性胆囊炎" in serialized
    assert "不应泄露的未来出院诊断" not in serialized
    assert "T-ALB-FUTURE" not in serialized and "白蛋白测定" not in serialized
    assert len(pack["reported_labs_missing_details"]) == 1
    dd_order = next(o for o in pack["key_orders_not_yet_proven_executed"] if "D-二聚体" in o["name"])
    assert dd_order["matched_report_master_id"] == "M1"


# ============================================================================
# A5: 医生可见正文清理内部编号（P2/P3/O3、imaging_and_pathology），保留 [1][2] 与医学缩写
# ============================================================================


def test_a5_sanitizes_internal_ids_and_json_keys_while_preserving_citations_and_medical_terms():
    catalog = {
        "P1": SourceCatalogEntry(
            "P1",
            "plan",
            "建议完善下肢动脉彩超",
            ({"table": "consultation_record", "document_id": "c1", "title": "会诊", "time": "2026-09-25T14:32:00", "role": "current"},),
            "建议完善动态心电图和心脏彩超",
        ),
        "P2": SourceCatalogEntry(
            "P2",
            "plan",
            "继续监测血压",
            ({"table": "consultation_record", "document_id": "c1", "title": "会诊", "time": "2026-09-25T14:32:00", "role": "current"},),
            "继续监测血压",
        ),
        "P3": SourceCatalogEntry(
            "P3",
            "plan",
            "遵会诊意见完善动态心电图",
            ({"table": "consultation_record", "document_id": "c1", "title": "会诊", "time": "2026-09-25T14:32:00", "role": "current"},),
            "遵会诊意见完善24小时动态心电图",
        ),
        "O3": SourceCatalogEntry(
            "O3",
            "order",
            "苯磺酸氨氯地平片",
            ({"table": "inpat_drug_order", "document_id": "o3", "title": "药品医嘱", "time": "2026-09-26T16:11:00", "role": "current"},),
            "苯磺酸氨氯地平片 · 新开",
        ),
        "E1": SourceCatalogEntry(
            "E1",
            "exam",
            "术后胸部CT",
            ({"table": "exam_item_report", "document_id": "e1", "title": "检查", "time": "2026-09-26T18:00:00", "role": "current"},),
            "双肺散在炎症",
        ),
        "L1": SourceCatalogEntry(
            "L1",
            "lab",
            "血气分析",
            ({"table": "labtest_item_report", "document_id": "l1", "title": "检验", "time": "2026-09-26T19:00:00", "role": "current"},),
            "PaO2 151 mmHg",
        ),
    }
    raw = {
        "clinical_problems": [
            {
                "title": "氧合与循环评估（E1）",
                "status": "持续",
                "current_situation": "SpO2 99%，PaO2 151mmHg，PaCO2 34mmHg，心脏听诊P2>A2，L1椎体陈旧性骨折（见E1）。",
                "change_summary": "依据L1结果，氧合维持稳定。",
                "bedside_check": "复测血压与SpO2，核对O3用药反应。",
                "check_type": "查体",
                "source_ids": ["E1", "L1", "O3"],
            }
        ],
        "plan_followup": [
            {
                "plan": "完善下肢动脉彩超",
                "status": "未见落实记录",
                "detail": "imaging_and_pathology为空，无彩超结果",
                "source_ids": ["P1"],
            },
            {
                "plan": "完善动态心电图",
                "status": "未见落实记录",
                "detail": "P3记录遵会诊意见完善24小时动态心电图，未见结果回报。",
                "source_ids": ["P1", "P3"],
            },
            {
                "plan": "继续监测血压，必要时加用降压药",
                "status": "仅见开立医嘱，待核实执行",
                "detail": "P2要求监测，O3新开苯磺酸氨氯地平片，需核实是否已服用及血压反应。",
                "source_ids": ["P2", "O3"],
            },
        ],
    }

    verified, _ = verify_ai_briefing(raw, catalog)
    plans_by_name = {item["plan"]: item for item in verified["plan_followup"]}

    # 1) 内部 JSON 字段名与内部编号均被清洗，但完整保留有效医学语义与可点击 [1][2] 角标
    assert "imaging_and_pathology" not in plans_by_name["完善下肢动脉彩超"]["detail"]
    assert "无彩超结果" in plans_by_name["完善下肢动脉彩超"]["detail"]
    assert plans_by_name["完善下肢动脉彩超"]["citation_indices"]

    assert "P3" not in plans_by_name["完善动态心电图"]["detail"]
    assert "24小时动态心电图" in plans_by_name["完善动态心电图"]["detail"]
    assert len(plans_by_name["完善动态心电图"]["citation_indices"]) == 2

    bp_detail = plans_by_name["继续监测血压，必要时加用降压药"]["detail"]
    assert "P2" not in bp_detail and "O3" not in bp_detail
    assert "苯磺酸氨氯地平片" in bp_detail and "血压反应" in bp_detail
    assert len(plans_by_name["继续监测血压，必要时加用降压药"]["citation_indices"]) == 2

    # 2) 医学缩写（SpO2 / PaO2 / PaCO2 / P2>A2 / L1椎体）绝不被误伤
    prob = verified["clinical_problems"][0]
    assert "E1" not in prob["title"] and "E1" not in prob["current_situation"]
    assert "SpO2 99%" in prob["current_situation"]
    assert "PaO2 151mmHg" in prob["current_situation"]
    assert "PaCO2 34mmHg" in prob["current_situation"]
    assert "P2>A2" in prob["current_situation"]
    assert "L1椎体陈旧性骨折" in prob["current_situation"]
    assert "L1" not in prob["change_summary"]
    assert "O3" not in prob["bedside_check"]
    assert len(prob["citation_indices"]) == 3


# ============================================================================
# FIX-02 W01: 严格检查医嘱与报告关联（拒绝 order_id 冲突/跨模态/弱主题匹配，保护合法正对照）
# ============================================================================


def test_fix02_w01_order_exam_matching_rejects_conflict_cross_modality_weak_topic_and_keeps_valid_matches(
    monkeypatch,
):
    t_adm = datetime(2025, 8, 6, 8, 23, 0)
    t_prev = datetime(2025, 8, 16, 8, 52, 0)
    t_target = datetime(2025, 8, 17, 10, 9, 0)
    t_order = datetime(2025, 8, 17, 8, 11, 0)
    t_report = datetime(2025, 8, 17, 8, 51, 0)

    def _run(order_row: dict, exam_row: dict):
        fake_rows = {
            "inpat_registration": [dict(admission_datetime=t_adm)],
            "senior_course_record": [
                dict(
                    document_id="sr-0",
                    document_title="上级医师查房记录",
                    round_datetime=t_prev,
                    submit_datetime=t_prev,
                    update_time=t_prev,
                    record_content="复查胸部CT。",
                ),
                dict(
                    document_id="sr-1",
                    document_title="上级医师查房记录",
                    round_datetime=t_target,
                    submit_datetime=t_target,
                    update_time=t_target,
                    record_content="目标查房。",
                ),
            ],
            "inpat_nondrug_order": [order_row],
            "exam_item_report": [exam_row],
        }
        monkeypatch.setattr(ward, "load_rows", lambda _case: (fake_rows, []))
        ctx = ward.build_brief_context(("ORG-B", "P-B", "V-B"), "round", t_target.isoformat(), now=t_target)
        return build_ai_source_pack(ctx)

    ct_order = dict(
        order_id="ct-1",
        order_name="胸部螺旋CT平扫",
        order_status="新开",
        prescribed_datetime=t_order,
        submit_datetime=t_order,
        update_time=t_order,
    )

    # 1) 反例1（W01 原型）：同主题 CT 医嘱 vs DR 报告且 order_id 冲突 -> 严禁关联，且严禁自动升级计划状态
    pack_dr, catalog_dr = _run(
        ct_order,
        dict(
            order_id="xray-2",
            document_id="ex-dr-02",
            exam_item_name="胸部正位DR",
            exam_conclusion="双侧胸腔积液。",
            report_time=t_report,
            update_time=t_report,
        ),
    )
    order_dr = next(o for o in pack_dr["key_orders_not_yet_proven_executed"] if "CT" in o["name"])
    assert not order_dr.get("matched_report_source_id")
    assert "report_status" not in order_dr
    p_sid = next(sid for sid in catalog_dr if sid.startswith("P"))
    o_sid = order_dr["source_id"]
    verified_dr, stats_dr = verify_ai_briefing(
        {
            "plan_followup": [
                {
                    "plan": "复查胸部CT",
                    "status": "已见落实线索",
                    "detail": "已开立胸部CT医嘱",
                    "source_ids": [p_sid, o_sid],
                },
                {
                    "plan": "复查胸部CT（保守状态）",
                    "status": "仅见开立医嘱，待核实执行",
                    "detail": "仅见开立胸部CT医嘱",
                    "source_ids": [p_sid, o_sid],
                },
            ]
        },
        catalog_dr,
    )
    by_plan_dr = {item["plan"]: item for item in verified_dr["plan_followup"]}
    assert by_plan_dr["复查胸部CT"]["status"] == "仅见开立医嘱，待核实执行"
    assert by_plan_dr["复查胸部CT（保守状态）"]["status"] == "仅见开立医嘱，待核实执行"
    assert all(not sid.startswith("E") for sid in by_plan_dr["复查胸部CT"]["source_ids"])
    assert stats_dr["order_status_downgraded"] == 1

    # 2) 反例2：同模态胸部CT，但双方均有正式 order_id 且不一致 -> 严禁关联
    pack_conflict_id, _ = _run(
        ct_order,
        dict(
            order_id="ct-other-99",
            document_id="ex-ct-99",
            exam_item_name="胸部CT平扫",
            exam_conclusion="双肺散在炎症。",
            report_time=t_report,
            update_time=t_report,
        ),
    )
    order_conflict = next(o for o in pack_conflict_id["key_orders_not_yet_proven_executed"] if "CT" in o["name"])
    assert not order_conflict.get("matched_report_source_id")

    # 3) 反例3：报告无 order_id 且无结构化项目名/模态，仅结论共享泛主题“胸部影像” -> 弱线索严禁关联
    pack_weak, _ = _run(
        ct_order,
        dict(
            document_id="ex-weak-03",
            exam_conclusion="双侧胸腔积液。",
            report_time=t_report,
            update_time=t_report,
        ),
    )
    order_weak = next(o for o in pack_weak["key_orders_not_yet_proven_executed"] if "CT" in o["name"])
    assert not order_weak.get("matched_report_source_id")

    # 4) 反例4：报告无 order_id 但模态为 DR（与 CT 跨模态）-> 严禁关联
    pack_cross_mod, _ = _run(
        ct_order,
        dict(
            document_id="ex-dr-noid",
            exam_item_name="胸部正位DR",
            exam_conclusion="双侧胸腔积液。",
            report_time=t_report,
            update_time=t_report,
        ),
    )
    order_cross = next(o for o in pack_cross_mod["key_orders_not_yet_proven_executed"] if "CT" in o["name"])
    assert not order_cross.get("matched_report_source_id")

    # 5) 正对照1：双方正式 order_id 完全一致（即便报告缺少 exam_item_name）-> 正常建立正式报告关联
    pack_same_id, _ = _run(
        ct_order,
        dict(
            order_id="ct-1",
            document_id="ex-ct-01",
            exam_conclusion="双肺散在炎症，双侧胸腔少量积液。",
            report_time=t_report,
            update_time=t_report,
        ),
    )
    order_same_id = next(o for o in pack_same_id["key_orders_not_yet_proven_executed"] if "CT" in o["name"])
    assert order_same_id.get("matched_report_source_id") == "E1"

    # 6) SIMPLIFY-01 纠偏：报告无 order_id 时，即便名称/模态接近（如增强 CT vs 平扫 CT）也绝不自动关联，避免错配
    pack_unlinked_same_mod, _ = _run(
        ct_order,
        dict(
            document_id="ex-ct-same-mod",
            exam_item_name="胸部CT平扫",
            exam_conclusion="双肺散在炎症，双侧胸腔少量积液。",
            report_time=t_report,
            update_time=t_report,
        ),
    )
    order_unlinked = next(o for o in pack_unlinked_same_mod["key_orders_not_yet_proven_executed"] if "CT" in o["name"])
    assert not order_unlinked.get("matched_report_source_id")


# ============================================================================
# FIX-02 W02: 持续用药基线仅限药品医嘱，严禁将重复非药品检验/检查医嘱标为持续续配
# ============================================================================


def test_fix02_w02_continuous_renewal_restricted_to_drug_orders_only(monkeypatch):
    t_adm = datetime(2025, 8, 6, 8, 23, 0)
    t_prev = datetime(2025, 8, 16, 8, 52, 0)
    t_target = datetime(2025, 8, 17, 10, 9, 0)
    t_pre_ord = datetime(2025, 8, 16, 8, 11, 0)
    t_win_ord = datetime(2025, 8, 17, 8, 11, 0)

    fake_rows = {
        "inpat_registration": [dict(admission_datetime=t_adm)],
        "senior_course_record": [
            dict(
                document_id="sr-0",
                document_title="上级医师查房记录",
                round_datetime=t_prev,
                submit_datetime=t_prev,
                update_time=t_prev,
                record_content="复查白蛋白，继续人血白蛋白支持。",
            ),
            dict(
                document_id="sr-1",
                document_title="上级医师查房记录",
                round_datetime=t_target,
                submit_datetime=t_target,
                update_time=t_target,
                record_content="目标查房。",
            ),
        ],
        "inpat_nondrug_order": [
            dict(
                order_id="lab-alb-0",
                order_name="白蛋白测定(Alb)",
                order_status="新开",
                prescribed_datetime=t_pre_ord,
                submit_datetime=t_pre_ord,
                update_time=t_pre_ord,
            ),
            dict(
                order_id="lab-alb-1",
                order_name="白蛋白测定(Alb)",
                order_status="新开",
                prescribed_datetime=t_win_ord,
                submit_datetime=t_win_ord,
                update_time=t_win_ord,
            ),
        ],
        "inpat_drug_order": [
            dict(
                order_id="drug-alb-0",
                order_name="人血白蛋白注射液(10g)",
                repeat_indicator="长期",
                order_status="新开",
                prescribed_datetime=t_pre_ord,
                submit_datetime=t_pre_ord,
                update_time=t_pre_ord,
            ),
            dict(
                order_id="drug-alb-1",
                order_name="人血白蛋白注射液(10g)",
                order_status="新开",
                prescribed_datetime=t_win_ord,
                submit_datetime=t_win_ord,
                update_time=t_win_ord,
            ),
        ],
    }
    monkeypatch.setattr(ward, "load_rows", lambda _case: (fake_rows, []))

    ctx = ward.build_brief_context(("ORG-B", "P-B", "V-B"), "round", t_target.isoformat(), now=t_target)
    nondrug_fact = next(f for f in ctx.facts if f.kind == "非药品医嘱" and "白蛋白测定" in f.display_name)
    drug_fact = next(f for f in ctx.facts if f.kind == "药品医嘱" and "人血白蛋白" in f.display_name)

    # 1) 非药品检验医嘱：order_is_continuation 必须为 False，绝不生成持续用药续配基线
    assert nondrug_fact.order_is_continuation is False
    # 2) 药品医嘱正对照：order_is_continuation 必须为 True
    assert drug_fact.order_is_continuation is True

    pack, _ = build_ai_source_pack(ctx)
    nondrug_pack = next(
        o for o in pack["key_orders_not_yet_proven_executed"] if o["kind"] == "非药品医嘱" and "白蛋白测定" in o["name"]
    )
    drug_pack = next(
        o for o in pack["key_orders_not_yet_proven_executed"] if o["kind"] == "药品医嘱" and "人血白蛋白" in o["name"]
    )

    assert not nondrug_pack.get("prior_use_baseline", {}).get("is_continuous_renewal")
    assert "prior_use_baseline" not in nondrug_pack
    assert "常规续配" not in json.dumps(nondrug_pack, ensure_ascii=False)
    assert nondrug_pack["prior_order_history"]["prior_order_count"] == 1

    assert drug_pack["prior_use_baseline"]["is_continuous_renewal"] is True
    assert "常规续配" not in drug_pack["prior_use_baseline"]["note"]
    assert "客观开立历史" in drug_pack["prior_use_baseline"]["note"]
