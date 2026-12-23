"""AI 医生工作台 V1.0 R2 最小整改永久回归测试（覆盖 P0-1/P0-2/P0-3/P1-1/P1-3）。

逐项回归 Codex R2 独立复审发现的全部后端问题：
- P0-1：旧版本草稿不能绕过服务端最新 draft_revision 校验通过审核或自检导出（必须 409）
- P0-2：新增 L2 质控（08-01-02/04/05）正式接入 /check 与 /review 出口，未确认 L2 任务（如 l2_course_elements）严禁导出
- P0-3：跨进程/多实例共享同一 SQLite 数据库的原子条件版本更新（CAS），绝不互相覆盖手稿，且服务重启后持久化保留
- P1-1：/generate 显式将 style_profile_key、writing_instructions、confirmed_supplements 透传至 compose_qwen 与 Prompt，且过脱敏门禁
- P1-3：正式 /check 与 /review 路径接入 L2 医学语义 LLM 执行器（08-01-04 与 08-01-05），模型超时/异常 fail-closed 阻断放行
"""
from __future__ import annotations

import asyncio

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from app.routers import discharge_records as api
from app.services import doctor_case_scope as policy
from app.services.discharge_record_gen import draft_qc, draft_store, qwen, style_store
from app.services.discharge_record_gen.draft import prepare
from app.services.discharge_record_gen.sources import Material

KEY = dict(institute_id="UNIT-A", patient_id="PAT-R2", visit_id="VIS-R2")


def _doc(kind: str, day: int, text: str, **extra):
    return {
        "doc_type": kind,
        "document_type": kind,
        "document_id": extra.pop("document_id", f"{kind}-{day}"),
        "record_time": extra.pop("record_time", f"2026-03-{day:02d} 10:00:00"),
        "document_title": extra.pop("document_title", "合成病历"),
        "content": text,
        **extra,
    }


def _make_case(*, oncology: bool = False) -> Material:
    docs = [
        _doc("admission_record", 1, "主诉：发热咳嗽3天。入院查体：神志清楚，双肺呼吸音粗。"),
        _doc("daily_course_record", 2, "入院后予抗感染及对症支持治疗，体温逐渐降至37.0℃。"),
        _doc("senior_course_record", 6, "病情好转，上级医师查房同意出院。出院后1周门诊复查。"),
    ]
    rx = {
        "availability_status": "available",
        "_draft_rows": (
            [
                dict(
                    KEY,
                    prescription_id="rx-1",
                    order_status="执行",
                    order_type="出院带药",
                    prescribed_time="2026-03-06 08:30",
                    reviewed_time="2026-03-06 09:00",
                )
            ],
            [dict(KEY, prescription_id="rx-1", prescription_item_id="item-1")],
        ),
        "prescriptions": [
            {
                "items": [
                    dict(
                        drug_name="阿莫西林胶囊",
                        single_dose="500",
                        single_dose_display="500 mg",
                        route="口服",
                        frequency="每日三次",
                    )
                ]
            }
        ],
    }
    diagnoses = [
        dict(diagnosis_type="入院诊断", diagnosis_name="社区获得性肺炎", diagnosis_no="1"),
        dict(
            diagnosis_type="出院主要诊断",
            diagnosis_name="右肺恶性肿瘤" if oncology else "社区获得性肺炎",
            diagnosis_code="C34.9" if oncology else "J18.9",
            diagnosis_no="1",
        ),
    ]
    return Material(
        KEY,
        dict(
            name="测试患者",
            admission_datetime="2026-03-01 09:00",
            discharge_datetime="2026-03-06 11:00",
            admission_dept_name="呼吸内科",
            discharge_dept_name="呼吸内科",
        ),
        {},
        diagnoses,
        docs,
        rx,
    )


def _field_values(payload: dict) -> dict[str, str]:
    return {f["key"]: f["text"] for f in payload["fields"]}


@pytest.fixture(autouse=True)
def _clean_store():
    draft_store.clear_sessions()
    yield
    draft_store.clear_sessions()


def _build_app(monkeypatch, case: Material, user: dict):
    scope = policy.DoctorCaseScope("UNIT-A", "呼吸内科", "张主管", (tuple(KEY.values()),))
    monkeypatch.setattr(policy, "resolve_doctor_case_scope", lambda uid: scope)
    monkeypatch.setattr(api, "load_material", lambda ref: case)

    async def authorize(request: Request):
        await policy.enforce_doctor_case_access(request, user)

    app = FastAPI(dependencies=[Depends(authorize)])
    app.dependency_overrides[api.get_current_user] = lambda: user
    app.include_router(api.router)
    return TestClient(app)


# ---------------------------------------------------------------------------
# P0-1：旧版本草稿严禁绕过服务端最新修订号通过自检或审核导出
# ---------------------------------------------------------------------------
def test_p0_1_stale_draft_revision_blocked_on_check_and_review(monkeypatch):
    case = _make_case()
    user = dict(id="doc-r2-1", roles=["doctor"], institute_id=KEY["institute_id"])
    client = _build_app(monkeypatch, case, user)

    gen = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    vals_v1 = _field_values(gen)
    ver = gen["version"]

    # 窗口 A 保存 rev=1 并完成自检取得 check_id_rev1
    s1 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 0, "material_version": ver, "values": vals_v1, "medication_decision": "verify"},
    )
    assert s1.status_code == 200
    assert s1.json()["data"]["draft_revision"] == 1

    chk1 = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals_v1, "medication_decision": "verify", "draft_revision": 1},
    )
    assert chk1.status_code == 200
    chk1_data = chk1.json()["data"]
    check_id_rev1 = chk1_data["check_id"]

    # 窗口 B 修改并保存为 rev=2
    vals_v2 = {**vals_v1, "condition": "窗口B最新病情记录，一般情况平稳。"}
    s2 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 1, "material_version": ver, "values": vals_v2, "medication_decision": "verify"},
    )
    assert s2.status_code == 200
    assert s2.json()["data"]["draft_revision"] == 2

    # 窗口 A 持旧 rev=1 与原始 check_id 直接提交 /review -> 必须 409 拒绝且无导出
    stale_review = client.post(
        "/api/v1/discharge-records/review",
        json={
            **KEY,
            "version": ver,
            "values": vals_v1,
            "medication_decision": "verify",
            "draft_revision": 1,
            "confirmed": True,
            "check_id": check_id_rev1,
            "acknowledged": list(chk1_data["tasks"]),
        },
    )
    assert stale_review.status_code == 409
    assert not stale_review.json().get("data", {}).get("output")
    assert stale_review.json()["detail"]["current_revision"] == 2

    # 窗口 A 持旧 rev=1 重新调用 /check -> 同样必须 409 拒绝
    stale_check = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals_v1, "medication_decision": "verify", "draft_revision": 1},
    )
    assert stale_check.status_code == 409

    # 窗口 A 不传 draft_revision（默认 0）尝试绕过 -> 同样必须 409 拒绝
    zero_rev_check = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals_v1, "medication_decision": "verify"},
    )
    assert zero_rev_check.status_code == 409


# ---------------------------------------------------------------------------
# P0-2：新增 L2 质控（08-01-05 l2_course_elements）正式接入 /check 与 /review 出口
# ---------------------------------------------------------------------------
def test_p0_2_l2_draft_qc_enforced_in_review_gate(monkeypatch):
    case = _make_case()
    user = dict(id="doc-r2-2", roles=["doctor"], institute_id=KEY["institute_id"])
    client = _build_app(monkeypatch, case, user)

    gen = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    vals = _field_values(gen)
    ver = gen["version"]

    # 将诊疗经过改为极简缺要素文本（原 Codex 复现反例）
    sparse_vals = {**vals, "course": "住院期间观察。", "condition": "一般情况可。"}
    s1 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 0, "material_version": ver, "values": sparse_vals, "medication_decision": "verify"},
    )
    assert s1.status_code == 200
    rev = s1.json()["data"]["draft_revision"]

    chk = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": sparse_vals, "medication_decision": "verify", "draft_revision": rev},
    )
    assert chk.status_code == 200
    chk_data = chk.json()["data"]
    # L2 检出的 l2_course_elements 必须已并入顶层 tasks
    assert "l2_course_elements" in chk_data["tasks"]

    # 医生仅确认原 L1 approval、未确认 l2_course_elements 时提交 /review -> 必须阻断，严禁返回 output
    partial_ack = [k for k in chk_data["tasks"] if k != "l2_course_elements"]
    blocked_rev = client.post(
        "/api/v1/discharge-records/review",
        json={
            **KEY,
            "version": ver,
            "values": sparse_vals,
            "medication_decision": "verify",
            "draft_revision": rev,
            "confirmed": True,
            "check_id": chk_data["check_id"],
            "acknowledged": partial_ack,
        },
    )
    assert blocked_rev.status_code == 200
    assert not blocked_rev.json()["data"].get("output")
    assert any("定向核对" in msg for msg in blocked_rev.json()["data"]["issues"])

    # 全部确认（含 l2_course_elements）后才允许审核输出
    full_rev = client.post(
        "/api/v1/discharge-records/review",
        json={
            **KEY,
            "version": ver,
            "values": sparse_vals,
            "medication_decision": "verify",
            "draft_revision": rev,
            "confirmed": True,
            "check_id": chk_data["check_id"],
            "acknowledged": list(chk_data["tasks"]),
        },
    )
    assert full_rev.status_code == 200
    assert full_rev.json()["data"].get("output")


# ---------------------------------------------------------------------------
# P0-3：跨进程/多独立存储实例共享 SQLite 的原子条件版本保护（CAS）与重启持久化
# ---------------------------------------------------------------------------
def test_p0_3_cross_process_sqlite_cas_prevents_overwrite(tmp_path):
    db_file = tmp_path / "cross_process_drafts.sqlite3"
    store_a = draft_store.DraftSessionStore(db_path=db_file)
    store_b = draft_store.DraftSessionStore(db_path=db_file)

    tri = (KEY["institute_id"], KEY["patient_id"], KEY["visit_id"])

    # 初始保存第 1 版
    r1 = store_a.save_session(
        "doc-cas",
        tri,
        expected_revision=0,
        material_version="v-mat",
        values={"course": "初始版本"},
    )
    assert r1["draft_revision"] == 1

    # 窗口 B（独立实例）读取第 1 版
    b_loaded = store_b.load_session("doc-cas", tri)
    assert b_loaded["draft_revision"] == 1
    assert b_loaded["values"]["course"] == "初始版本"

    # 窗口 A 修改保存为第 2 版
    r2 = store_a.save_session(
        "doc-cas",
        tri,
        expected_revision=1,
        material_version="v-mat",
        values={"course": "窗口A最新修改"},
    )
    assert r2["draft_revision"] == 2

    # 窗口 B 持过期 expected_revision=1 尝试保存 -> 必须抛 DraftRevisionConflictError，绝不可覆盖窗口 A！
    with pytest.raises(draft_store.DraftRevisionConflictError) as exc_info:
        store_b.save_session(
            "doc-cas",
            tri,
            expected_revision=1,
            material_version="v-mat",
            values={"course": "窗口B旧版尝试覆写"},
        )
    detail = exc_info.value.to_detail()
    assert detail["current_revision"] == 2
    assert detail["server_values"]["course"] == "窗口A最新修改"

    # 模拟服务重启：构造第三个全新实例，确认数据库内容完整保留为窗口 A 的第 2 版
    store_restarted = draft_store.DraftSessionStore(db_path=db_file)
    final_state = store_restarted.load_session("doc-cas", tri)
    assert final_state["draft_revision"] == 2
    assert final_state["values"]["course"] == "窗口A最新修改"


# ---------------------------------------------------------------------------
# P1-1：/generate 真正透传 style_profile_key、writing_instructions、confirmed_supplements 至 compose_qwen
# ---------------------------------------------------------------------------
def test_p1_1_generate_passes_style_instructions_and_supplements_to_compose_qwen(monkeypatch):
    case = _make_case()
    user = dict(id="doc-r2-p1", roles=["doctor"], institute_id=KEY["institute_id"])
    client = _build_app(monkeypatch, case, user)

    gen_base = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    captured: list[dict] = []

    async def spy_compose_qwen(material, draft, model, **kwargs):
        captured.append({"model": model, **kwargs})
        return gen_base

    monkeypatch.setattr(api, "compose_qwen", spy_compose_qwen)
    resp = client.post(
        "/api/v1/discharge-records/generate",
        json={
            **KEY,
            "model": "qwen3.8-flash",
            "style_profile_key": "STYLE-TEST",
            "writing_instructions": ["精简诊疗经过", "突出抗感染治疗"],
            "confirmed_supplements": [
                {"category": "doctor_confirmed_fact", "text": "出院后两周呼吸科门诊复诊", "field_key": "advice"}
            ],
        },
    )
    assert resp.status_code == 200
    assert len(captured) == 1
    assert captured[0]["style_profile_key"] == "STYLE-TEST"
    assert captured[0]["writing_instructions"] == ["精简诊疗经过", "突出抗感染治疗"]
    assert len(captured[0]["confirmed_supplements"]) == 1
    assert captured[0]["confirmed_supplements"][0]["text"] == "出院后两周呼吸科门诊复诊"

    # 同时验证 build_flash_c_prompt 真实包含风格、写作指令与补充事实分类约束
    prompt = qwen.build_flash_c_prompt(
        {"病历材料": {"D1": {}}},
        style=style_store._builtin_resolved(),
        writing_instructions=["突出抗感染治疗"],
        confirmed_supplements=[
            {"category": "doctor_confirmed_fact", "text": "出院后两周门诊复诊", "field_key": "advice"},
            {"category": "pending_intent", "text": "考虑停用阿司匹林", "field_key": "course"},
        ],
    )
    assert "突出抗感染治疗" in prompt
    assert "出院后两周门诊复诊" in prompt
    assert "考虑停用阿司匹林" in prompt
    assert "严禁改写为已停药" in prompt


# ---------------------------------------------------------------------------
# P1-3：正式 /check 与 /review 路径接入 L2 医学语义 LLM 执行器（含失败 fail-closed）
# ---------------------------------------------------------------------------
def test_p1_3_l2_semantic_model_runner_wired_in_check_and_review(monkeypatch):
    case = _make_case(oncology=True)
    user = dict(id="doc-r2-p13", roles=["doctor"], institute_id=KEY["institute_id"])
    client = _build_app(monkeypatch, case, user)

    gen = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    vals = _field_values(gen)
    ver = gen["version"]
    vals["advice"] = "出院后2周肿瘤科门诊复诊，按计划行后续化疗并定期随访。"

    # 1. 注入 L2 语义模型执行器：08-01-05 语义检出缺少疗效转归 -> 进入 tasks 并阻断未确认导出
    called_rules: list[str] = []

    def fake_runner(*, rule_id, values, **kwargs):
        called_rules.append(rule_id)
        if rule_id == "LX0609-08-01-04":
            return {"state": "compliant", "reason": "已明确肿瘤后续化疗及2周复诊随访计划", "missing_elements": []}
        if rule_id == "LX0609-08-01-05":
            return {"state": "incomplete", "reason": "语义核验：诊疗经过缺少疗效转归描述", "missing_elements": ["疗效转归"]}
        return {"state": "compliant", "reason": "", "missing_elements": []}

    monkeypatch.setattr(api, "_resolve_l2_model_runner", lambda material, draft: fake_runner)
    chk = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals, "medication_decision": "verify"},
    )
    assert chk.status_code == 200
    chk_data = chk.json()["data"]
    assert "LX0609-08-01-04" in called_rules
    assert "LX0609-08-01-05" in called_rules
    assert chk_data["draft_qc"]["semantic_engine"] == "llm"
    assert "l2_course_elements" in chk_data["tasks"]

    # 2. L2 语义执行器超时/异常 -> fail-closed 标 execution_failed 且阻断静默放行，不计入 passed_rules
    def timeout_runner(*, rule_id, values, **kwargs):
        raise TimeoutError("llm timeout")

    monkeypatch.setattr(api, "_resolve_l2_model_runner", lambda material, draft: timeout_runner)
    chk_fail = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals, "medication_decision": "verify"},
    )
    assert chk_fail.status_code == 200
    fail_data = chk_fail.json()["data"]
    assert fail_data["draft_qc"]["stats"]["execution_failed"] >= 2
    assert any("执行失败" in msg for msg in fail_data["issues"])
    passed_ids = {p["rule_id"] for p in fail_data["draft_qc"]["passed_rules"]}
    assert "LX0609-08-01-04" not in passed_ids
    assert "LX0609-08-01-05" not in passed_ids


# ---------------------------------------------------------------------------
# R2.1 P0-2：审核计算期间另一窗口并发保存 -> 最终批准点原子条件确认返回 409 且无 output
# ---------------------------------------------------------------------------
def test_r2_1_p0_2_concurrent_save_during_review_blocked_with_409(monkeypatch, tmp_path):
    db_file = tmp_path / "r21_review_race.sqlite3"
    isolated_store = draft_store.DraftSessionStore(db_path=db_file)
    monkeypatch.setattr(draft_store, "_DEFAULT_STORE", isolated_store)
    monkeypatch.setenv("MEDQC_DISCHARGE_PROVIDER", "offline")

    case = _make_case()
    user = dict(id="doc-r21-race", roles=["doctor"], institute_id=KEY["institute_id"])
    client = _build_app(monkeypatch, case, user)

    gen = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    vals = _field_values(gen)
    ver = gen["version"]

    # 窗口 A 保存 rev=1 并完成自检
    s1 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 0, "material_version": ver, "values": vals, "medication_decision": "verify"},
    )
    assert s1.status_code == 200
    assert s1.json()["data"]["draft_revision"] == 1

    chk = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals, "medication_decision": "verify", "draft_revision": 1},
    ).json()["data"]
    assert not chk["issues"]

    # 在 /review 执行 L2 质控计算期间，窗口 B 并发保存 rev=2
    orig_eval = api._evaluate_draft_qc

    def concurrent_window_b_save(*args, **kwargs):
        s2 = client.put(
            "/api/v1/discharge-records/draft-session",
            json={
                **KEY,
                "expected_revision": 1,
                "material_version": ver,
                "values": {**vals, "condition": "窗口B在审核计算期间并发保存的新版正文"},
                "medication_decision": "verify",
            },
        )
        assert s2.status_code == 200
        assert s2.json()["data"]["draft_revision"] == 2
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(api, "_evaluate_draft_qc", concurrent_window_b_save)
    review_resp = client.post(
        "/api/v1/discharge-records/review",
        json={
            **KEY,
            "version": ver,
            "values": vals,
            "medication_decision": "verify",
            "draft_revision": 1,
            "confirmed": True,
            "check_id": chk["check_id"],
            "acknowledged": list(chk["tasks"]),
        },
    )
    assert review_resp.status_code == 409
    assert not review_resp.json().get("data", {}).get("output")
    assert review_resp.json()["detail"]["current_revision"] == 2


# ---------------------------------------------------------------------------
# R2.1 P1-1：明确区分主动关闭 vs 客户端初始化失败 vs 缺脱敏身份，故障绝不静默降级
# ---------------------------------------------------------------------------
def test_r2_1_p1_1_l2_model_init_and_privacy_failure_block_review_without_fallback(monkeypatch):
    case = _make_case()
    user = dict(id="doc-r21-p11", roles=["doctor"], institute_id=KEY["institute_id"])
    client = _build_app(monkeypatch, case, user)

    gen = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    vals = _field_values(gen)
    ver = gen["version"]

    # 场景 1：显式关闭模型 -> 允许 deterministic_fallback 且无初始化阻断
    monkeypatch.setenv("MEDQC_DISCHARGE_PROVIDER", "offline")
    chk_off = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals, "medication_decision": "verify"},
    ).json()["data"]
    assert chk_off["draft_qc"]["semantic_engine"] == "deterministic_fallback"
    assert not chk_off["issues"]

    # 场景 2：已启用百炼，但 build_default_l2_model_runner 抛客户端初始化异常 -> 必须标 llm_failed 且阻断导出
    monkeypatch.setenv("MEDQC_DISCHARGE_PROVIDER", "alibaba")
    monkeypatch.setenv("MEDQC_DISCHARGE_DRAFT_QC_LLM", "1")
    monkeypatch.setattr(
        draft_qc,
        "build_default_l2_model_runner",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("simulated client init failure")),
    )
    chk_init_err = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals, "medication_decision": "verify"},
    ).json()["data"]
    assert chk_init_err["draft_qc"]["semantic_engine"] == "llm_failed"
    assert any("初始化异常" in msg for msg in chk_init_err["issues"])
    rev_blocked = client.post(
        "/api/v1/discharge-records/review",
        json={
            **KEY,
            "version": ver,
            "values": vals,
            "medication_decision": "verify",
            "confirmed": True,
            "check_id": chk_init_err["check_id"],
            "acknowledged": list(chk_init_err["tasks"]),
        },
    ).json()["data"]
    assert not rev_blocked.get("output")
    assert rev_blocked["issues"]

    # 场景 3：已启用百炼，但病例缺少必要患者身份脱敏上下文 -> 禁止调用模型，明确提示原因并阻断输出
    monkeypatch.undo()
    monkeypatch.setenv("MEDQC_DISCHARGE_PROVIDER", "alibaba")
    monkeypatch.setenv("MEDQC_DISCHARGE_DRAFT_QC_LLM", "1")
    no_name_case = _make_case()
    no_name_case.registration["name"] = ""
    client_no_name = _build_app(monkeypatch, no_name_case, user)
    gen_no_name = client_no_name.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    vals_no_name = _field_values(gen_no_name)
    chk_privacy = client_no_name.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": gen_no_name["version"], "values": vals_no_name, "medication_decision": "verify"},
    ).json()["data"]
    assert chk_privacy["draft_qc"]["semantic_engine"] == "llm_failed"
    assert any("脱敏" in msg for msg in chk_privacy["issues"])


# =====================================================================
# R2.2 P0-1 / P0-2 / P0-3：草稿恢复完整上下文、材料变化门禁与覆盖保护
# =====================================================================

def test_r2_2_p0_1_draft_session_load_returns_prepared_context_without_llm(monkeypatch):
    case = _make_case()
    user = {"id": "doc-r22-p01", "roles": ["doctor"], "institute_id": KEY["institute_id"]}
    client = _build_app(monkeypatch, case, user)

    gen = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    ver = gen["version"]
    saved_vals = _field_values(gen)
    saved_vals["entry"] = saved_vals["entry"] + " [R22-ENTRY-MARK]"
    saved_vals["course"] = saved_vals["course"] + " [R22-COURSE-MARK]"
    saved_vals["condition"] = saved_vals["condition"] + " [R22-COND-MARK]"
    saved_vals["advice"] = saved_vals["advice"] + " [R22-ADVICE-MARK]"

    saved = client.put(
        "/api/v1/discharge-records/draft-session",
        json={
            **KEY,
            "expected_revision": 0,
            "material_version": ver,
            "values": saved_vals,
            "medication_decision": "verify",
            "confirmed_supplements": [
                {"category": "doctor_confirmed_fact", "field_key": "course", "text": "患者出院前复查体温正常"},
            ],
            "manual_ranges": {
                "course": [{"start": 0, "end": 12, "field_key": "course", "label": "手改区"}],
            },
        },
    ).json()["data"]
    assert saved["draft_revision"] == 1

    # 恢复动作严禁触发 compose_qwen 或 select_facts
    async def _forbid_llm(*a, **kw):
        raise AssertionError("恢复草稿禁止调用模型或生成管线")

    monkeypatch.setattr(api, "compose_qwen", _forbid_llm)
    monkeypatch.setattr(api, "select_facts", _forbid_llm)

    loaded = client.post("/api/v1/discharge-records/draft-session/load", json=KEY)
    assert loaded.status_code == 200
    data = loaded.json()["data"]
    assert data["exists"] is True
    assert data["draft_revision"] == 1
    assert data["material_changed"] is False
    assert data["current_material_version"] == ver
    assert data["values"] == saved_vals
    assert len(data["confirmed_supplements"]) == 1
    assert data["manual_ranges"]["course"][0]["label"] == "手改区"

    prepared = data["prepared"]
    assert prepared["method"] == "restored"
    assert prepared["can_review"] is True
    assert prepared["version"] == ver
    assert len(prepared["fields"]) == 7
    assert prepared["coverage"]["sources"]
    assert prepared["verification"]["prescription"] == "available"


def test_r2_2_p0_2_material_version_change_detected_on_restore_and_blocks_check_review(monkeypatch):
    from copy import deepcopy

    case_v1 = _make_case()
    case_v2 = deepcopy(case_v1)
    case_v2.diagnoses.append(
        dict(diagnosis_type="出院诊断", diagnosis_name="2型糖尿病（新增权威诊断）", diagnosis_no="2")
    )
    case_v2.prescriptions["prescriptions"][0]["items"] = [
        dict(
            drug_name="左氧氟沙星片",
            single_dose="500",
            single_dose_display="500 mg",
            route="口服",
            frequency="每日一次",
        )
    ]

    active_case = {"current": case_v1}
    user = {"id": "doc-r22-p02", "roles": ["doctor"], "institute_id": KEY["institute_id"]}
    client = _build_app(monkeypatch, case_v1, user)
    monkeypatch.setattr(api, "load_material", lambda ref: active_case["current"])

    gen_v1 = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    ver_v1 = gen_v1["version"]
    vals_v1 = _field_values(gen_v1)
    vals_v1["course"] = vals_v1["course"] + " [R22-PRESERVE-MANUAL]"
    saved = client.put(
        "/api/v1/discharge-records/draft-session",
        json={
            **KEY,
            "expected_revision": 0,
            "material_version": ver_v1,
            "values": vals_v1,
            "medication_decision": "verify",
        },
    ).json()["data"]
    assert saved["draft_revision"] == 1

    # 底层材料更新至 V2
    active_case["current"] = case_v2
    loaded = client.post("/api/v1/discharge-records/draft-session/load", json=KEY)
    assert loaded.status_code == 200
    data = loaded.json()["data"]
    ver_v2 = data["current_material_version"]
    assert ver_v2 != ver_v1
    assert data["material_changed"] is True
    # 原手稿必须完整保留，不得被新材料静默覆盖
    assert data["values"]["course"].endswith("[R22-PRESERVE-MANUAL]")
    assert data["values"]["medication"] == vals_v1["medication"]
    diff_keys = {item["key"] for item in data["material_change_details"]["locked_field_diffs"]}
    assert "medication" in diff_keys or "discharge_dx" in diff_keys

    # 未核对重存前，即使直接持新 version=ver_v2 + 旧 rev=1 调用 /check，服务端必须 409 拒绝
    blocked_chk = client.post(
        "/api/v1/discharge-records/check",
        json={
            **KEY,
            "version": ver_v2,
            "values": vals_v1,
            "medication_decision": "verify",
            "draft_revision": 1,
        },
    )
    assert blocked_chk.status_code == 409
    assert blocked_chk.json()["detail"]["code"] == "material_version_mismatch"

    # 持旧 version=ver_v1 调用 /check 同样必须 409 拒绝
    blocked_old = client.post(
        "/api/v1/discharge-records/check",
        json={
            **KEY,
            "version": ver_v1,
            "values": vals_v1,
            "medication_decision": "verify",
            "draft_revision": 1,
        },
    )
    assert blocked_old.status_code == 409

    # 医生显式核对差异并同步锁定字段、按 ver_v2 保存为 rev=2 后，方可重新自检
    reconciled_vals = {**vals_v1}
    for field in data["prepared"]["fields"]:
        if field["locked"]:
            reconciled_vals[field["key"]] = field["text"]
    assert reconciled_vals["course"].endswith("[R22-PRESERVE-MANUAL]")

    s2 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={
            **KEY,
            "expected_revision": 1,
            "material_version": ver_v2,
            "values": reconciled_vals,
            "medication_decision": "pending",
        },
    )
    assert s2.status_code == 200
    assert s2.json()["data"]["draft_revision"] == 2

    chk_v2 = client.post(
        "/api/v1/discharge-records/check",
        json={
            **KEY,
            "version": ver_v2,
            "values": reconciled_vals,
            "medication_decision": "verify",
            "draft_revision": 2,
        },
    )
    assert chk_v2.status_code == 200


def test_r2_2_p0_3_generate_blocks_silent_overwrite_when_saved_draft_exists_without_llm(monkeypatch):
    case = _make_case()
    user = {"id": "doc-r22-p03", "roles": ["doctor"], "institute_id": KEY["institute_id"]}
    client = _build_app(monkeypatch, case, user)

    gen1 = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    vals1 = _field_values(gen1)
    vals1["course"] = vals1["course"] + " [R22-PROTECTED-MANUAL]"
    s1 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={
            **KEY,
            "expected_revision": 0,
            "material_version": gen1["version"],
            "values": vals1,
            "medication_decision": "verify",
        },
    ).json()["data"]
    assert s1["draft_revision"] == 1

    # 已有暂存草稿时，未携带 confirm_overwrite_existing=True 发起 /generate -> 必须在调用模型前直接 409 拦截
    llm_called = []

    async def _spy_select(*a, **kw):
        llm_called.append("select_facts")
        raise AssertionError("未确认覆盖前禁止进入 select_facts")

    # 显式确认覆盖（confirm_overwrite_existing=True）后允许生成，且不会自动覆盖服务端 SQLite 中的旧 rev=1
    orig_select = api.select_facts
    monkeypatch.setattr(api, "select_facts", _spy_select)
    blocked_gen = client.post("/api/v1/discharge-records/generate", json=KEY)
    assert blocked_gen.status_code == 409
    detail = blocked_gen.json()["detail"]
    assert detail["code"] == "saved_draft_exists"
    assert detail["current_revision"] == 1
    assert not llm_called

    # 验证已暂存草稿修订号与手工内容毫发无损
    after_blocked = client.post("/api/v1/discharge-records/draft-session/load", json=KEY).json()["data"]
    assert after_blocked["draft_revision"] == 1
    assert after_blocked["values"]["course"].endswith("[R22-PROTECTED-MANUAL]")

    # 缺少 expected_revision 即使携带 confirm_overwrite_existing=True 同样 409 拒绝
    monkeypatch.setattr(api, "select_facts", _spy_select)
    missing_rev_gen = client.post(
        "/api/v1/discharge-records/generate",
        json={**KEY, "confirm_overwrite_existing": True},
    )
    assert missing_rev_gen.status_code == 409
    assert missing_rev_gen.json()["detail"]["code"] == "draft_revision_conflict"
    assert not llm_called

    # 显式确认覆盖且携带当前预期版本号 expected_revision=1 后允许正常无竞争生成，且仍不自动覆盖 SQLite 中的旧 rev=1
    monkeypatch.setattr(api, "select_facts", orig_select)
    confirmed_gen = client.post(
        "/api/v1/discharge-records/generate",
        json={**KEY, "confirm_overwrite_existing": True, "expected_revision": 1},
    )
    assert confirmed_gen.status_code == 200
    assert confirmed_gen.json()["data"]["draft_revision"] == 1
    still_stored = client.post("/api/v1/discharge-records/draft-session/load", json=KEY).json()["data"]
    assert still_stored["draft_revision"] == 1
    assert still_stored["values"]["course"].endswith("[R22-PROTECTED-MANUAL]")


def test_r2_2_concurrent_regenerate_expected_revision_both_timings_and_normal(monkeypatch):
    """覆盖并发重新生成两种时序与无竞争正常生成：
    1) 时序一（确认弹窗打开期间 B 保存）：A 携旧 expected_revision（含初次 0 与已有 2）调用 /generate -> 调用模型前即返回 409，双方手稿保留；
    2) 时序二（/generate 执行期间 B 另存）：/generate 返回确认基准 rev，后续 PUT /draft-session 以确认时 expected_revision 写入 -> SQLite CAS 返回 409，B 标记不丢失；
    3) 无竞争正常生成：初次 expected_revision=0 与已有草稿 expected_revision=current_rev 均正常 200。
    """
    case = _make_case()
    user = {"id": "doc-r22-conc", "roles": ["doctor"], "institute_id": KEY["institute_id"]}
    client = _build_app(monkeypatch, case, user)

    # 无竞争初次生成（expected_revision=0）
    g0 = client.post("/api/v1/discharge-records/generate", json={**KEY, "expected_revision": 0})
    assert g0.status_code == 200
    ver = g0.json()["data"]["version"]
    vals0 = _field_values(g0.json()["data"])

    # 保存 rev=1，再由会话 B 保存 rev=2（含 OTHEREDIT）
    s1 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 0, "material_version": ver, "values": {**vals0, "entry": vals0["entry"] + "abc"}},
    ).json()["data"]
    assert s1["draft_revision"] == 1

    # 时序一（初次无稿 0 过期）：A 基于 expected_revision=0 确认重新生成，但服务端已是 rev=1 -> 调用模型前 409
    llm_called: list[str] = []
    orig_select = api.select_facts

    async def _forbid_select(*a, **kw):
        llm_called.append("select_facts")
        raise AssertionError("版本冲突时不得进入生成逻辑")

    monkeypatch.setattr(api, "select_facts", _forbid_select)
    stale_zero = client.post(
        "/api/v1/discharge-records/generate",
        json={**KEY, "confirm_overwrite_existing": True, "expected_revision": 0},
    )
    assert stale_zero.status_code == 409
    assert stale_zero.json()["detail"]["current_revision"] == 1
    assert "abc" in stale_zero.json()["detail"]["server_values"]["entry"]
    assert not llm_called

    # 窗口 A 看到 rev=1 打开确认窗，期间会话 B 保存 rev=2（OTHEREDIT）
    s2 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 1, "material_version": ver, "values": {**vals0, "entry": vals0["entry"] + "abcOTHEREDIT"}},
    ).json()["data"]
    assert s2["draft_revision"] == 2

    # 时序一（确认期间 B 另存 rev=2）：A 持 expected_revision=1 确认重新生成 -> 调用模型前 409，不调用模型，OTHEREDIT 完整保留
    stale_rev1 = client.post(
        "/api/v1/discharge-records/generate",
        json={**KEY, "confirm_overwrite_existing": True, "expected_revision": 1},
    )
    assert stale_rev1.status_code == 409
    detail1 = stale_rev1.json()["detail"]
    assert detail1["code"] == "draft_revision_conflict"
    assert detail1["expected_revision"] == 1
    assert detail1["current_revision"] == 2
    assert "OTHEREDIT" in detail1["server_values"]["entry"]
    assert not llm_called

    # 时序二（/generate 执行期间 B 另存 rev=3）：A 持 expected_revision=2 通过前置检查，生成期间 B 保存 rev=3（MID_GEN_B）
    injected_mid = []

    async def _mid_gen_select(material, draft):
        if not injected_mid:
            injected_mid.append(1)
            r_mid = client.put(
                "/api/v1/discharge-records/draft-session",
                json={
                    **KEY,
                    "expected_revision": 2,
                    "material_version": ver,
                    "values": {**vals0, "entry": vals0["entry"] + "abcOTHEREDIT_MID_GEN_B"},
                },
            )
            assert r_mid.status_code == 200
            assert r_mid.json()["data"]["draft_revision"] == 3
        return await orig_select(material, draft)

    monkeypatch.setattr(api, "select_facts", _mid_gen_select)
    g_mid = client.post(
        "/api/v1/discharge-records/generate",
        json={**KEY, "confirm_overwrite_existing": True, "expected_revision": 2},
    )
    assert g_mid.status_code == 200
    # 响应必须坚守前置确认基准 rev=2，绝不可悄悄推进为 3
    assert g_mid.json()["data"]["draft_revision"] == 2

    # 窗口 A 后续以确认基准 expected_revision=2 落库保存 -> SQLite CAS 必须返回 409，B 的 MID_GEN_B 标记不被覆盖
    new_vals = _field_values(g_mid.json()["data"])
    save_after_mid = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 2, "material_version": ver, "values": new_vals},
    )
    assert save_after_mid.status_code == 409
    assert save_after_mid.json()["detail"]["current_revision"] == 3
    latest = client.post("/api/v1/discharge-records/draft-session/load", json=KEY).json()["data"]
    assert latest["draft_revision"] == 3
    assert "MID_GEN_B" in latest["values"]["entry"]

    # 无竞争正常重新生成：按最新 expected_revision=3 确认并落库 -> 200 且 rev=4
    monkeypatch.setattr(api, "select_facts", orig_select)
    g_ok = client.post(
        "/api/v1/discharge-records/generate",
        json={**KEY, "confirm_overwrite_existing": True, "expected_revision": 3},
    )
    assert g_ok.status_code == 200
    assert g_ok.json()["data"]["draft_revision"] == 3
    s_ok = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 3, "material_version": ver, "values": _field_values(g_ok.json()["data"])},
    )
    assert s_ok.status_code == 200
    assert s_ok.json()["data"]["draft_revision"] == 4


def test_clinical_sources_extracts_tri_key_for_all_workstation_discharge_routes():
    """确保全部 8 个出院工作台路由（含 POST prepare/lab-trends/revise/draft-session/load 与 PUT draft-session）
    在 prepare_task_material_request 中均能提取病例三键，防止 1026 样本病历误报 clinical_source_disabled。
    """
    import json
    from types import SimpleNamespace
    from app.services.clinical_sources import prepare_task_material_request

    routes = [
        ("POST", "/api/v1/discharge-records/prepare"),
        ("POST", "/api/v1/discharge-records/generate"),
        ("POST", "/api/v1/discharge-records/revise"),
        ("POST", "/api/v1/discharge-records/check"),
        ("POST", "/api/v1/discharge-records/review"),
        ("POST", "/api/v1/discharge-records/draft-session/load"),
        ("POST", "/api/v1/discharge-records/lab-trends"),
        ("PUT", "/api/v1/discharge-records/draft-session"),
    ]
    sample_id = {"institute_id": "泸县人民医院", "patient_id": "pdfp_demo", "visit_id": "pdfv_demo"}
    for method, path in routes:
        state = SimpleNamespace()
        async def _json():
            return dict(sample_id)
        fake_req = SimpleNamespace(
            method=method,
            url=SimpleNamespace(path=path),
            state=state,
            json=_json,
        )
        asyncio.run(prepare_task_material_request(fake_req))
        assert getattr(state, "remediation_result_identity", None) == sample_id, f"Missing identity for {method} {path}"


def test_clinical_sources_exempts_discharge_style_profile_config_routes(monkeypatch):
    """出院记录科室风格配置仅读写业务库 sync_config_registry，在固定东华 CDM 且未启用独立 CDM 时
    不得误报 409 clinical_source_disabled；但普通非样本病例起草仍须严格受独立 CDM 开关约束。
    """
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.services import clinical_sources as cs

    monkeypatch.setenv("MEDQC_CLINICAL_SOURCE_MODE", "fixed_donghua_cdm")
    monkeypatch.setattr(
        cs,
        "configuration",
        lambda: cs.SourceSettings(
            default_source="independent_cdm",
            legacy_enabled=False,
            cdm=cs.CDMProfile(enabled=False),
        ),
    )

    for method, path in [
        ("GET", "/api/v1/discharge-records/style-profiles"),
        ("PUT", "/api/v1/discharge-records/style-profiles/default"),
        ("POST", "/api/v1/discharge-records/style-profiles/extract"),
        ("PUT", "/api/v1/discharge-records/style-profiles/呼吸内科"),
        ("DELETE", "/api/v1/discharge-records/style-profiles/呼吸内科"),
    ]:
        state = SimpleNamespace()
        req = SimpleNamespace(
            method=method,
            url=SimpleNamespace(path=path),
            headers={},
            query_params={},
            path_params={},
            state=state,
        )
        cs.prepare_request(req)
        assert state.clinical_source["id"] == "legacy_pg"

    # 非法/冲突临床来源参数仍须 422 拦截
    conflict_req = SimpleNamespace(
        method="GET",
        url=SimpleNamespace(path="/api/v1/discharge-records/style-profiles"),
        headers={"x-clinical-source": "independent_cdm"},
        query_params={"source_id": "legacy_pg"},
        path_params={},
        state=SimpleNamespace(),
    )
    with pytest.raises(HTTPException) as conflict_err:
        cs.prepare_request(conflict_req)
    assert conflict_err.value.status_code == 422
    assert conflict_err.value.detail == "clinical_source_selection_conflict"

    # 普通非样本病例的临床起草路由在独立 CDM 未启用时仍须严格返回 409 clinical_source_disabled
    ordinary_state = SimpleNamespace(
        remediation_result_identity={"institute_id": "HOSP-REAL", "patient_id": "P100606", "visit_id": "V100606"}
    )
    ordinary_req = SimpleNamespace(
        method="POST",
        url=SimpleNamespace(path="/api/v1/discharge-records/generate"),
        headers={},
        query_params={},
        path_params={},
        state=ordinary_state,
    )
    with pytest.raises(HTTPException) as disabled_err:
        cs.prepare_request(ordinary_req)
    assert disabled_err.value.status_code == 409
    assert disabled_err.value.detail == "clinical_source_disabled"


