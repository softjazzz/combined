"""出院工作台 V1.0 后端核心 API、四类补充保护、局部改写、乐观锁草稿会话与同源导出单测。

覆盖硬约束与验收标准：
- AC-02（处方四态分流：可用 / 确无带药 / 缺失或查询失败）
- AC-03（无核心文书时绝不凭写作指令虚构病历，允许医生手工要点保存）
- AC-04（四类输入分级、追溯元数据不记原文日志、防模型越权扩写、意向不升级为已执行、系统记录禁伪造）
- AC-05（单章/划词改写 Diff、手工修改区覆盖检测、结构化栏 409 禁改写、脱敏三道门禁）
- 跨章节用药变更保护（诊疗经过新增停药/换药/调量/频次变更触发用药再确认，纯排版精简不触发）
- 乐观锁双窗口 409 冲突保护、>=10 步撤销栈、撤销回相同文字严格递增 draft_revision 且不复用旧 check_id
- 服务端锁定诊断改序/改写 409 阻断
- AC-07 & AC-08（未审核拦截 + 审核后 text/sections/docx/pdf 四出口 7 字段 100% 同源）
- 新增路由与 doctor_case_scope 白名单授权隔离
"""
from __future__ import annotations

import asyncio
from base64 import b64decode
from io import BytesIO
import json
import logging

from docx import Document
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
import pytest

from app.routers import discharge_records as api
from app.services import doctor_case_scope as policy
from app.services.discharge_record_gen import draft_store, qwen, revision, supplements
from app.services.discharge_record_gen.draft import NOTICE, TITLES, prepare
from app.services.discharge_record_gen.export import export_review
from app.services.discharge_record_gen.sources import Material
from app.services.discharge_record_gen.verification import preflight

KEY = dict(institute_id="UNIT-A", patient_id="PAT-1001", visit_id="VIS-2001")
OTHER_KEY = dict(institute_id="UNIT-A", patient_id="PAT-9999", visit_id="VIS-9999")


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


def _make_case(*, with_core_docs: bool = True, rx_mode: str = "available") -> Material:
    docs = []
    if with_core_docs:
        docs.extend([
            _doc("admission_record", 1, "主诉：发热咳嗽3天。入院查体：神志清楚，双肺呼吸音粗。"),
            _doc("daily_course_record", 2, "入院后予抗感染及对症支持治疗，体温逐渐降至37.0℃。"),
            _doc("surgery_record", 3, "手术名称：支气管镜检查术。术程顺利。"),
            _doc("senior_course_record", 6, "病情好转，上级医师查房同意出院。出院后1周门诊复查。"),
        ])
    # 添加检验记录用于验证 /prepare 与 /lab-trends 真实联调
    docs.extend([
        _doc(
            "labtest_item_report",
            1,
            "血红蛋白 105 g/L L",
            document_id="lab-hb-1",
            raw={
                "item_name": "*血红蛋白测定",
                "result": "105",
                "unit": "g/L",
                "reference_range": "115-150",
                "abnormal_indicator": "L",
                "specimen": "全血",
                "report_time": "2026-03-01 11:00:00",
            },
        ),
        _doc(
            "labtest_item_report",
            5,
            "血红蛋白 126 g/L N",
            document_id="lab-hb-2",
            raw={
                "item_name": "血红蛋白",
                "result": "126",
                "unit": "g/L",
                "reference_range": "115-150",
                "abnormal_indicator": "N",
                "specimen": "全血",
                "report_time": "2026-03-05 09:00:00",
            },
        ),
    ])

    if rx_mode == "available":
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
    elif rx_mode == "empty":
        rx = {"availability_status": "empty", "_draft_rows": ([], [])}
    else:
        rx = {"availability_status": "material_missing"}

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
        [
            dict(diagnosis_type="入院诊断", diagnosis_name="社区获得性肺炎", diagnosis_no="1"),
            dict(diagnosis_type="出院主要诊断", diagnosis_name="社区获得性肺炎", diagnosis_no="1"),
            dict(diagnosis_type="出院其他诊断", diagnosis_name="轻度贫血", diagnosis_no="2"),
        ],
        docs,
        rx,
    )


def _field_values(payload: dict) -> dict[str, str]:
    return {f["key"]: f["text"] for f in payload["fields"]}


@pytest.fixture(autouse=True)
def _clean_draft_store():
    draft_store.clear_sessions()
    yield
    draft_store.clear_sessions()


def _build_app(monkeypatch, material_getter, user_box: dict):
    scope = policy.DoctorCaseScope("UNIT-A", "呼吸内科", "张主管", (tuple(KEY.values()),))
    monkeypatch.setattr(policy, "resolve_doctor_case_scope", lambda uid: scope)
    monkeypatch.setattr(
        policy,
        "resolve_department_case_scope",
        lambda uid: policy.DepartmentCaseScope("UNIT-A", "呼吸内科"),
    )
    monkeypatch.setattr(
        policy,
        "_resolve_single_case_department",
        lambda inst, pat, vis, **kw: "呼吸内科" if (inst, pat, vis) == tuple(KEY.values()) else None,
    )
    monkeypatch.setattr(api, "load_material", lambda ref: material_getter(ref))

    async def authorize(request: Request):
        await policy.enforce_doctor_case_access(request, user_box)

    app = FastAPI(dependencies=[Depends(authorize)])
    app.dependency_overrides[api.get_current_user] = lambda: user_box
    app.include_router(api.router)
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. AC-04：四类补充输入分级、无原文日志、防模型越权扩写、意向不升级、系统记录禁伪造
# ---------------------------------------------------------------------------
def test_supplements_classification_no_raw_log_and_anti_expansion(caplog):
    secret_phrase = "患者自备特殊院外药物XYZ-991并每日监测"
    with caplog.at_level(logging.INFO, logger=supplements.__name__):
        validated = supplements.classify_and_validate_supplements(
            [
                {"category": "doctor_confirmed_fact", "text": secret_phrase, "field_key": "advice"},
                {"category": "pending_intent", "text": "考虑停药阿司匹林", "field_key": "advice"},
                {"category": "writing_instruction", "text": "突出抗感染治疗经过", "field_key": "course"},
                {"category": "emr_derived", "text": "出院后1周门诊复查", "field_key": "advice"},
            ],
            actor_id="doc-1",
            tri_key=KEY,
            draft_revision=3,
        )

    assert len(validated) == 4
    for item in validated:
        assert item["supplement_id"].startswith("sup_")
        assert len(item["text_hash"]) == 64
        assert item["actor_id"] == "doc-1"
        assert item["tri_key"] == "UNIT-A|PAT-1001|VIS-2001"
        assert item["draft_revision"] == 3
        assert item["confirmed_at"]
    # 严禁向普通日志记录原文
    assert secret_phrase not in caplog.text
    assert "考虑停药阿司匹林" not in caplog.text

    # 仅免除医生明确确认的该条内容本身，不继承模型扩写的新增药名/剂量/检查/科室
    confirmed_only = [
        {
            "supplement_id": "sup_a",
            "category": "doctor_confirmed_fact",
            "text": "出院后继续保持清淡饮食，1周后复查血常规。",
        }
    ]
    exact_res = supplements.verify_supplements_against_output(
        "出院后继续保持清淡饮食，1周后复查血常规。",
        confirmed_only,
    )
    assert exact_res["passed"] is True
    assert exact_res["rejected_unconfirmed_expansions"] == []
    assert "sup_a" in exact_res["matched_supplement_ids"]

    expanded_res = supplements.verify_supplements_against_output(
        "出院后继续保持清淡饮食，1周后复查血常规，并加用氯吡格雷75mg每日一次，2周后至心内科复查胸部CT。",
        confirmed_only,
    )
    assert expanded_res["passed"] is False
    codes = {r["code"] for r in expanded_res["rejected_unconfirmed_expansions"]}
    assert "unconfirmed_model_expansion" in codes
    details = expanded_res["rejected_unconfirmed_expansions"][0]["details"]["extra_entities"]
    assert "氯吡格雷" in details.get("drugs", [])
    assert "75mg" in details.get("doses", [])
    assert "胸部ct" in details.get("exams", [])
    assert "心内科" in details.get("depts", [])

    # pending_intent “考虑停药”绝不可改写为“已停药”
    intent_res = supplements.verify_supplements_against_output(
        "出院后已停药阿司匹林。",
        [{"supplement_id": "sup_p", "category": "pending_intent", "text": "考虑停药阿司匹林"}],
    )
    assert intent_res["passed"] is False
    assert any(r["code"] == "pending_intent_promoted" for r in intent_res["rejected_unconfirmed_expansions"])

    # writing_instruction 禁止引入任何新临床事实
    inst_res = supplements.verify_supplements_against_output(
        "住院期间加用美罗培南1g静滴并复查胸部CT。",
        [{"supplement_id": "sup_w", "category": "writing_instruction", "text": "突出抗感染治疗"}],
        original_text="入院后予对症支持治疗，体温正常。",
    )
    assert inst_res["passed"] is False
    assert any(r["code"] == "writing_instruction_new_fact" for r in inst_res["rejected_unconfirmed_expansions"])

    # 医生补充永远不能生成“已执行/已开方/已签署”系统记录
    sys_res = supplements.verify_supplements_against_output(
        "已开具出院带药处方并已完成已签署电子签名。",
        [{"supplement_id": "sup_s", "category": "doctor_confirmed_fact", "text": "已开具出院带药处方并已完成已签署电子签名。"}],
    )
    assert sys_res["passed"] is False
    assert any(r["code"] == "system_record_claim" for r in sys_res["rejected_unconfirmed_expansions"])


def test_preflight_supplement_exemption_still_enforces_hard_gates():
    case = _make_case(rx_mode="available")
    draft = prepare(case)
    vals = _field_values(draft.render())

    # 医生补充一条未在旧病历出现的普通随访医嘱：仅免除该条 advice_0 未核验提示
    extra_advice = "出院后居家每日监测体温变化。"
    base_req = api.Check(
        **KEY,
        version=draft.meta["version"],
        values={**vals, "advice": f"{vals['advice']}\n{extra_advice}"},
        medication_decision="verify",
    )
    without_sup = preflight(draft, base_req, "doc-1")
    assert any(k.startswith("advice_") for k in without_sup["tasks"])

    with_sup_req = api.Check(
        **KEY,
        version=draft.meta["version"],
        values={**vals, "advice": f"{vals['advice']}\n{extra_advice}"},
        medication_decision="verify",
        confirmed_supplements=[{"category": "doctor_confirmed_fact", "text": extra_advice, "field_key": "advice"}],
        draft_revision=2,
    )
    with_sup = preflight(draft, with_sup_req, "doc-1")
    assert not any(k.startswith("advice_") for k in with_sup["tasks"])
    assert with_sup["check_id"] != without_sup["check_id"]

    # 但若与有效处方硬冲突（如写明“无出院带药”或“拒绝带药”），医生补充绝不可跳过 verification.py 硬门禁
    conflict_req = api.Check(
        **KEY,
        version=draft.meta["version"],
        values={**vals, "advice": "无出院带药。"},
        medication_decision="verify",
        confirmed_supplements=[{"category": "doctor_confirmed_fact", "text": "无出院带药。", "field_key": "advice"}],
        draft_revision=2,
    )
    conflict_res = preflight(draft, conflict_req, "doc-1")
    assert any("无带药" in msg for msg in conflict_res["issues"])


# ---------------------------------------------------------------------------
# 2. 跨章节用药变更保护 & AC-05 局部改写 + 手工区保护 + 脱敏门禁
# ---------------------------------------------------------------------------
def test_affects_medication_confirmation_cross_section_rules():
    assert revision.affects_medication_confirmation("advice", "复查。", "复查。") is True
    assert revision.affects_medication_confirmation("medication", "无出院带药", "无出院带药") is True
    assert revision.affects_medication_confirmation(
        "course", "一般情况可。", "一般情况可。", prescription_changed=True
    ) is True
    assert revision.affects_medication_confirmation(
        "course", "一般情况可。", "一般情况可。", supplements_changed=True
    ) is True

    # 诊疗经过新增停药/换药/调量/拒药/处方药名/频次变动 -> 必须返回 True
    assert revision.affects_medication_confirmation(
        "course",
        "入院后予抗感染治疗，体温逐渐恢复正常。",
        "入院后予抗感染治疗，住院第4天停用阿司匹林，体温恢复正常。",
    ) is True
    assert revision.affects_medication_confirmation(
        "course",
        "入院后予降压治疗，血压平稳。",
        "入院后将氨氯地平由5mg每日一次调量为10mg每日一次，血压平稳。",
    ) is True
    assert revision.affects_medication_confirmation(
        "condition",
        "出院时一般情况良好。",
        "出院时患者拒绝领取带药。",
    ) is True
    assert revision.affects_medication_confirmation(
        "course",
        "入院后予对症支持治疗。",
        "入院后口服阿莫西林胶囊，症状缓解。",
        prescription_drugs=["阿莫西林胶囊"],
    ) is True

    # 纯标点、空白、排版或非用药文字精简 -> 返回 False
    assert revision.affects_medication_confirmation(
        "course",
        "入院后予对症支持治疗，体温逐渐恢复正常，一般情况尚可。",
        "入院后予对症支持治疗；体温逐渐恢复正常，一般情况尚可。",
    ) is False
    assert revision.affects_medication_confirmation(
        "course",
        "入院后体温逐渐恢复正常，咳嗽症状明显减轻，一般情况尚可。",
        "入院后体温正常，咳嗽明显减轻，一般情况可。",
    ) is False


def test_revise_section_locked_fields_manual_ranges_and_privacy_gates(monkeypatch):
    case = _make_case(rx_mode="available")
    draft = prepare(case)
    vals = _field_values(draft.render())

    # 1. 结构化三栏严禁 AI 改写
    for locked_key in ("admission_dx", "discharge_dx", "medication"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                revision.revise_section(
                    case,
                    draft,
                    field_key=locked_key,
                    values=vals,
                    instruction="润色一下",
                )
            )
        assert exc.value.status_code == 409

    # 2. 划词改写 + 手工编辑区覆盖检测 + 诊疗经过停药触发用药再确认
    course_text = "入院后予抗感染治疗，住院第3天行支气管镜检查术，术后恢复平稳，体温恢复正常。"
    manual_start = course_text.index("术后恢复平稳")
    manual_end = manual_start + len("术后恢复平稳")
    res = asyncio.run(
        revision.revise_section(
            case,
            draft,
            field_key="course",
            values={**vals, "course": course_text},
            instruction="补充停药情况并精简",
            selection_start=manual_start,
            selection_end=len(course_text),
            manual_ranges=[{"start": manual_start, "end": manual_end, "label": "医生手工修改"}],
            rewriter=lambda **kw: "术后停用阿司匹林，恢复平稳，体温正常。",
            actor_id="doc-1",
            draft_revision=2,
        )
    )
    assert res["blocked"] is False
    assert res["touched_manual_ranges"]
    assert res["requires_manual_overwrite_confirm"] is True
    assert res["affects_medication_confirmation"] is True
    assert any(op["op"] in {"delete", "insert"} for op in res["diff_ops"])
    # 停用阿司匹林属于未经医生确认的新增用药扩写，被 verify_supplements_against_output 拦截送核对
    assert res["rejected_unconfirmed_expansions"]

    # 3. 脱敏 LLM 通道：医生新输入 instruction 与 confirmed_supplements 均经过三道隐私门禁
    seen_prompts = []

    class FakeClient:
        async def generate(self, prompt, **opts):
            seen_prompts.append(prompt)
            assert "测试患者" not in prompt
            assert "13900139000" not in prompt
            assert "成都市第一人民医院" not in prompt
            return {
                "model": "qwen3.8-flash",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"revised_text": "入院后予抗感染治疗，住院第3天行支气管镜检查术，体温正常。"},
                                ensure_ascii=False,
                            )
                        },
                    }
                ],
            }

    monkeypatch.setattr(revision, "_client", lambda m: FakeClient())
    llm_res = asyncio.run(
        revision.revise_section(
            case,
            draft,
            field_key="course",
            values={**vals, "course": course_text},
            instruction="测试患者电话13900139000，曾在成都市第一人民医院就诊，请精简描述",
            confirmed_supplements=[
                {"category": "doctor_confirmed_fact", "text": "测试患者体温平稳，联系电话13900139000"}
            ],
            model="qwen3.8-flash",
            actor_id="doc-1",
            draft_revision=2,
        )
    )
    assert len(seen_prompts) == 1
    assert llm_res["blocked"] is False
    assert llm_res["l1_issues"] == []

    # 若模型输出泄漏 PII/具名医院 -> 409 拦截
    class LeakyClient:
        async def generate(self, prompt, **opts):
            return {
                "model": "qwen3.8-flash",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"revised_text": "患者测试患者转自成都市第一人民医院。"},
                                ensure_ascii=False,
                            )
                        },
                    }
                ],
            }

    monkeypatch.setattr(revision, "_client", lambda m: LeakyClient())
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            revision.revise_section(
                case,
                draft,
                field_key="course",
                values={**vals, "course": course_text},
                instruction="精简",
                model="qwen3.8-flash",
                actor_id="doc-1",
            )
        )
    assert exc.value.status_code == 409


# ---------------------------------------------------------------------------
# 3. AC-03：无核心文书保护（拒绝虚构 + 允许医生手工暂存草稿）
# ---------------------------------------------------------------------------
def test_ac03_no_core_docs_blocks_fabrication_but_allows_manual_draft_save(monkeypatch):
    empty_core_case = _make_case(with_core_docs=False, rx_mode="empty")
    user = dict(id="doc-1", roles=["doctor"], institute_id=KEY["institute_id"])
    client = _build_app(monkeypatch, lambda ref: empty_core_case, user)

    # 1. /generate 携带写作指令且核心文书为空 -> 409 拒绝凭写作指令虚构
    r_gen = client.post(
        "/api/v1/discharge-records/generate",
        json={**KEY, "writing_instructions": ["突出抗感染治疗"]},
    )
    assert r_gen.status_code == 409

    # 2. 不带写作指令可拿到草稿框架（正文全空）
    r_base = client.post("/api/v1/discharge-records/generate", json=KEY)
    assert r_base.status_code == 200
    base_data = r_base.json()["data"]
    vals = _field_values(base_data)
    assert vals["course"] == ""

    # 3. /revise 在核心文书为空且正文为空时仅凭写作指令 -> blocked=True 且不虚构内容
    r_rev = client.post(
        "/api/v1/discharge-records/revise",
        json={
            **KEY,
            "version": base_data["version"],
            "field_key": "course",
            "values": vals,
            "instruction": "突出抗感染治疗",
        },
    )
    assert r_rev.status_code == 200
    rev_data = r_rev.json()["data"]
    assert rev_data["blocked"] is True
    assert rev_data["candidate_text"] == ""
    assert "核心文书" in rev_data["blocked_reason"]

    # 4. 允许医生手工录入要点并暂存到本人草稿会话
    manual_vals = {**vals, "course": "医生手工要点：住院期间予头孢抗感染后体温下降。"}
    r_save = client.put(
        "/api/v1/discharge-records/draft-session",
        json={
            **KEY,
            "expected_revision": 0,
            "material_version": base_data["version"],
            "values": manual_vals,
        },
    )
    assert r_save.status_code == 200
    assert r_save.json()["data"]["draft_revision"] == 1
    assert r_save.json()["data"]["values"]["course"].startswith("医生手工要点")


# ---------------------------------------------------------------------------
# 4. 双窗口乐观锁 409、>=10 步撤销栈、撤销回相同文字不复用旧 check_id
# ---------------------------------------------------------------------------
def test_draft_session_optimistic_lock_undo_and_check_id_invalidation(monkeypatch):
    case = _make_case(rx_mode="available")
    user = dict(id="doc-1", roles=["doctor"], institute_id=KEY["institute_id"])
    client = _build_app(monkeypatch, lambda ref: case, user)

    gen = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    vals_v1 = _field_values(gen)
    ver = gen["version"]

    # 窗口 A 保存 rev 0 -> 1
    s1 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 0, "material_version": ver, "values": vals_v1, "medication_decision": "verify"},
    )
    assert s1.status_code == 200
    assert s1.json()["data"]["draft_revision"] == 1

    # 窗口 B 持过期 expected_revision=0 尝试覆盖 -> 409 冲突且不静默覆盖
    vals_stale = {**vals_v1, "condition": "窗口B尝试覆盖"}
    s_conflict = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 0, "material_version": ver, "values": vals_stale},
    )
    assert s_conflict.status_code == 409
    detail = s_conflict.json()["detail"]
    assert detail["current_revision"] == 1
    assert "condition" in detail["changed_fields"]
    loaded_after_conflict = client.post("/api/v1/discharge-records/draft-session/load", json=KEY).json()["data"]
    assert loaded_after_conflict["values"]["condition"] == vals_v1["condition"]

    # 在 rev=1 执行 /check 获取 check_id_1
    chk1 = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals_v1, "medication_decision": "verify", "draft_revision": 1},
    ).json()["data"]
    assert not chk1["issues"]
    check_id_rev1 = chk1["check_id"]

    # 编辑保存 rev 1 -> 2
    vals_v2 = {**vals_v1, "condition": "病情进一步好转，生命体征平稳。"}
    s2 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 1, "material_version": ver, "values": vals_v2, "medication_decision": "verify"},
    ).json()["data"]
    assert s2["draft_revision"] == 2

    # 撤销操作 rev 2 -> 3（正文完全恢复为 vals_v1，但 draft_revision 严格递增为 3！）
    s3 = client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 2, "material_version": ver, "values": vals_v2, "action": "undo"},
    ).json()["data"]
    assert s3["draft_revision"] == 3
    assert s3["values"] == vals_v1

    # 即使正文完全相同，撤销后处于 rev=3，使用旧 check_id_rev1 审核必被 409 拒绝！
    r_old_check = client.post(
        "/api/v1/discharge-records/review",
        json={
            **KEY,
            "version": ver,
            "values": vals_v1,
            "medication_decision": "verify",
            "draft_revision": 3,
            "confirmed": True,
            "check_id": check_id_rev1,
            "acknowledged": list(chk1["tasks"]),
        },
    )
    assert r_old_check.status_code == 409

    # 重新在 rev=3 运行 /check，check_id 与 rev=1 不同，核对后审核通过
    chk3 = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": ver, "values": vals_v1, "medication_decision": "verify", "draft_revision": 3},
    ).json()["data"]
    assert chk3["check_id"] != check_id_rev1

    # 验证连续保存 12 次后撤销历史栈保留最近 10 步
    cur_rev = 3
    for step in range(12):
        res_step = client.put(
            "/api/v1/discharge-records/draft-session",
            json={
                **KEY,
                "expected_revision": cur_rev,
                "material_version": ver,
                "values": {**vals_v1, "condition": f"迭代状态-{step}"},
            },
        ).json()["data"]
        cur_rev = res_step["draft_revision"]
    assert res_step["history_count"] == draft_store.MAX_HISTORY == 10


# ---------------------------------------------------------------------------
# 5. 锁定诊断改序阻断、AC-02 处方分流、AC-07 & AC-08 四出口七字段同源、新增路由授权
# ---------------------------------------------------------------------------
def test_locked_diagnosis_override_ac02_ac07_ac08_and_routes_auth(monkeypatch):
    case = _make_case(rx_mode="available")
    user = dict(id="doc-1", roles=["doctor"], institute_id=KEY["institute_id"])
    client = _build_app(monkeypatch, lambda ref: case, user)

    # 1. /prepare 联调 coverage + lab_trends + available_styles + fields
    r_prep = client.post("/api/v1/discharge-records/prepare", json=KEY)
    assert r_prep.status_code == 200
    assert r_prep.headers["cache-control"] == "no-store"
    prep = r_prep.json()["data"]
    assert prep["can_review"] is True
    assert prep["coverage"]["refresh_mode"] == "cdm_reread"
    assert prep["coverage"]["his_live_sync"]["enabled"] is False
    assert len(prep["coverage"]["sources"]) == 7
    assert prep["lab_trends"]["total_count"] >= 1
    assert prep["available_styles"]["active"]["profile_key"]

    # 2. /lab-trends 支持 only_abnormal 过滤
    r_labs = client.post("/api/v1/discharge-records/lab-trends", json={**KEY, "only_abnormal": True})
    assert r_labs.status_code == 200
    assert r_labs.json()["data"]["abnormal_count"] >= 1

    # 3. 锁定诊断企图改序 -> /generate 直接 409 阻断
    r_reorder = client.post(
        "/api/v1/discharge-records/generate",
        json={**KEY, "draft_diagnosis_overrides": {"discharge_dx": "轻度贫血\n社区获得性肺炎"}},
    )
    assert r_reorder.status_code == 409

    # 4. 正常生成并包含 coverage / lab_trends / draft_qc / draft_revision
    gen = client.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    assert "coverage" in gen and "lab_trends" in gen and "draft_qc" in gen
    assert gen["draft_revision"] == 0
    vals = _field_values(gen)

    # 5. /check 返回 draft_qc 与 affects_medication_confirmation（诊疗经过加停药 -> True）
    chk_med = client.post(
        "/api/v1/discharge-records/check",
        json={
            **KEY,
            "version": gen["version"],
            "values": {**vals, "course": vals["course"] + "\n住院第4天停用阿司匹林。"},
            "previous_values": vals,
            "changed_field_key": "course",
            "medication_decision": "verify",
        },
    ).json()["data"]
    assert chk_med["affects_medication_confirmation"] is True
    assert "must_fix" in chk_med["draft_qc"]

    # 6. AC-07 & AC-08：未完成核对不返 output；审核通过后四出口（text / sections / docx / pdf）7 字段 100% 同源
    chk_ok = client.post(
        "/api/v1/discharge-records/check",
        json={**KEY, "version": gen["version"], "values": vals, "medication_decision": "verify"},
    ).json()["data"]
    assert chk_ok["issues"] == []

    r_unack = client.post(
        "/api/v1/discharge-records/review",
        json={
            **KEY,
            "version": gen["version"],
            "values": vals,
            "medication_decision": "verify",
            "confirmed": True,
            "check_id": chk_ok["check_id"],
            "acknowledged": [],
        },
    ).json()["data"]
    assert r_unack["issues"] and "output" not in r_unack

    r_reviewed = client.post(
        "/api/v1/discharge-records/review",
        json={
            **KEY,
            "version": gen["version"],
            "values": vals,
            "medication_decision": "verify",
            "confirmed": True,
            "check_id": chk_ok["check_id"],
            "acknowledged": list(chk_ok["tasks"]),
        },
    ).json()["data"]
    assert r_reviewed["issues"] == []
    out = r_reviewed["output"]
    assert set(out["sections"].keys()) == set(TITLES.keys())
    assert out["completed_at"]
    docx_text = "\n".join(p.text for p in Document(BytesIO(b64decode(out["docx"]))).paragraphs)
    assert NOTICE in out["text"] and NOTICE in docx_text
    assert b64decode(out["pdf"]).startswith(b"%PDF")
    for k, title in TITLES.items():
        assert out["sections"][k] == vals[k]
        assert f"【{title}】" in out["text"]
        assert vals[k] in out["text"]
        assert vals[k] in docx_text

    # 7. AC-02：处方查询失败（unavailable）时，即使填了无带药理由也不能放行审核
    broken_rx_case = _make_case(rx_mode="missing")
    client_broken = _build_app(monkeypatch, lambda ref: broken_rx_case, user)
    gen_broken = client_broken.post("/api/v1/discharge-records/generate", json=KEY).json()["data"]
    assert gen_broken["verification"]["prescription"] == "unavailable"
    chk_broken = client_broken.post(
        "/api/v1/discharge-records/check",
        json={
            **KEY,
            "version": gen_broken["version"],
            "values": {**_field_values(gen_broken), "medication": "无出院带药"},
            "medication_decision": "none",
            "none_reason": "已核对无带药",
        },
    ).json()["data"]
    assert any("处方" in msg for msg in chk_broken["issues"])

    # 8. 跨病例 403 与非本人主管医生（admin / dept_qc）写入口 403
    assert client.post("/api/v1/discharge-records/prepare", json=OTHER_KEY).status_code == 403
    assert client.post("/api/v1/discharge-records/lab-trends", json=OTHER_KEY).status_code == 403
    assert client.post("/api/v1/discharge-records/draft-session/load", json=OTHER_KEY).status_code == 403
    assert client.put(
        "/api/v1/discharge-records/draft-session",
        json={**OTHER_KEY, "expected_revision": 0, "values": vals},
    ).status_code == 403

    user["roles"] = ["dept_qc"]
    assert client.post("/api/v1/discharge-records/prepare", json=KEY).status_code == 200
    assert client.post("/api/v1/discharge-records/prepare", json=KEY).json()["data"]["can_review"] is False
    assert client.post("/api/v1/discharge-records/draft-session/load", json=KEY).status_code == 403
    assert client.put(
        "/api/v1/discharge-records/draft-session",
        json={**KEY, "expected_revision": 0, "values": vals},
    ).status_code == 403
    assert client.post(
        "/api/v1/discharge-records/revise",
        json={
            **KEY,
            "version": gen["version"],
            "field_key": "course",
            "values": vals,
            "instruction": "精简",
        },
    ).status_code == 403


def test_export_review_sections_match_seven_fields():
    case = _make_case(rx_mode="available")
    draft = prepare(case)
    vals = _field_values(draft.render())
    out = export_review(draft.meta, vals)
    assert set(out["sections"]) == set(TITLES)
    for k in TITLES:
        assert out["sections"][k] == vals[k]
    assert out["completed_at"] in out["text"]
