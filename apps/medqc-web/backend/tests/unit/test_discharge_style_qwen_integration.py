"""出院记录生成链路（qwen.py）科室写法注入、国家规范补齐与重点词压缩保护单测。"""
import asyncio
import json

import pytest

from app.services.discharge_record_gen import qwen
from app.services.discharge_record_gen.draft import prepare
from app.services.discharge_record_gen.sources import Material
from app.services.discharge_record_gen.style_store import ResolvedDischargeStyle


def test_flash_c_skill_includes_diagnosis_change_rationale():
    assert "入院诊断与出院诊断" in qwen.FLASH_C_SKILL
    assert "依据" in qwen.FLASH_C_SKILL


def test_build_flash_c_prompt_injects_department_style_and_keeps_legacy_default():
    legacy = qwen.build_flash_c_prompt({"病历材料": {}})
    assert qwen.FLASH_C_STYLE in legacy

    style = ResolvedDischargeStyle(
        source="department",
        profile_key="心血管内科",
        display_name="心血管内科",
        detail_level="detailed",
        sections={
            "entry": "心内入院风格",
            "course": "保留TIMI血流分级",
            "condition": "写双下肢水肿",
            "advice": "按编号列随访",
        },
        focus_keywords=("TIMI", "CD4+"),
    )
    prompt = qwen.build_flash_c_prompt({"病历材料": {}}, style=style)
    assert "以下为本科室写法偏好" in prompt
    assert "保留TIMI血流分级" in prompt
    assert "详尽" in prompt
    assert qwen.FLASH_C_STYLE not in prompt


def test_compact_long_records_preserves_focus_keywords_and_escapes_regex_meta():
    """真实超过 MAX_MATERIAL_CHARS(32,000) 触发压缩，验证最终 Prompt 同时保留原有转折句与转义后的专科重点词。"""
    docs = [
        {
            "doc_type": "admission_record",
            "document_id": "a1",
            "record_time": "2026-03-01 10:00:00",
            "document_title": "入院记录",
            "content": "主诉：发热三天。",
        },
        {
            "doc_type": "labtest_item_report",
            "document_id": "lab3",
            "record_time": "2026-03-03 10:00:00",
            "document_title": "免疫检验报告",
            "content": "免疫指标 CD4+(T细胞) 正常值",
        },
    ]
    for day in range(2, 31):
        for idx, (doc_type, title) in enumerate(
            (("daily_course_record", "日常病程记录"), ("senior_course_record", "上级医师查房记录"))
        ):
            body = "今日查房。" + "".join(
                f"第{day}日第{idx + 1}组第{i}时段记录常规生命体征与静息观察，患者一般情况平稳。"
                for i in range(1, 18)
            )
            if (day, idx) == (4, 0):
                body += "中期关注项 TNM(IIA) 复核。因皮疹停用原抗菌药物。"
            body += "继续观察。"
            docs.append(
                {
                    "doc_type": doc_type,
                    "document_id": f"d{day}_{idx}",
                    "record_time": f"2026-03-{day:02d} {11 + idx}:00:00",
                    "document_title": title,
                    "content": body,
                }
            )

    raw_total = sum(len(d["content"]) for d in docs)
    assert raw_total > qwen.MAX_MATERIAL_CHARS

    mat = Material(
        {"institute_id": "U1", "patient_id": "P1", "visit_id": "V1"},
        {
            "name": "模拟甲",
            "admission_datetime": "2026-03-01 09:00",
            "discharge_datetime": "2026-03-31 09:00",
            "discharge_dept_name": "肿瘤内科",
        },
        {},
        [],
        docs,
        {"availability_status": "available", "prescriptions": []},
    )
    draft = prepare(mat)

    payload_base = qwen.build_flash_c_payload(
        mat,
        draft,
        identities=("U1", "P1", "V1"),
        patient_names=("模拟甲",),
        staff_names=(),
        focus_keywords=(),
    )
    prompt_base = qwen.build_flash_c_prompt(payload_base)
    assert "因皮疹停用原抗菌药物。" in prompt_base
    assert "CD4+(T细胞)" not in prompt_base
    assert "TNM(IIA)" not in prompt_base

    payload_focus = qwen.build_flash_c_payload(
        mat,
        draft,
        identities=("U1", "P1", "V1"),
        patient_names=("模拟甲",),
        staff_names=(),
        focus_keywords=("CD4+(T细胞)", "TNM(IIA)", "CA19-9"),
    )
    prompt_focus = qwen.build_flash_c_prompt(payload_focus)
    assert "因皮疹停用原抗菌药物。" in prompt_focus
    assert "CD4+(T细胞)" in prompt_focus
    assert "TNM(IIA)" in prompt_focus


@pytest.mark.parametrize("slots", [12, 13])
def test_focus_keeps_existing_turn(slots):
    """P1-2 永久回归：30,509 / 33,045 字符真实调用链下，配置高频重点词「血压」绝不挤掉停药转折句。"""
    turn = "因皮疹停用原抗菌药物。"
    docs = [
        {
            "doc_type": "admission_record",
            "document_id": "a",
            "record_time": "2026-03-01 10:00:00",
            "document_title": "入院记录",
            "content": "主诉：胸闷两天。",
        }
    ]
    for day in range(2, 31):
        for idx, title in enumerate(["日常病程记录", "上级医师查房记录"]):
            text = "今日查房。" + "".join(
                f"第{day}日第{idx + 1}组第{i}时段记录患者血压及脉搏，静息测量后观察肢端循环情况，患者无明显不适。"
                for i in range(1, slots + 1)
            )
            if (day, idx) == (6, 0):
                text += turn
            text += "继续观察。"
            docs.append(
                {
                    "doc_type": ["daily_course_record", "senior_course_record"][idx],
                    "document_id": f"d{day}_{idx}",
                    "record_time": f"2026-03-{day:02d} {11 + idx}:00:00",
                    "document_title": title,
                    "content": text,
                }
            )

    mat = Material(
        {"institute_id": "U1", "patient_id": "P1", "visit_id": "V1"},
        {
            "name": "模拟甲",
            "admission_datetime": "2026-03-01 09:00",
            "discharge_datetime": "2026-03-31 09:00",
            "discharge_dept_name": "心血管内科",
        },
        {},
        [],
        docs,
        {"availability_status": "available", "prescriptions": []},
    )
    draft = prepare(mat)

    def _build(focus):
        payload = qwen.build_flash_c_payload(
            mat,
            draft,
            identities=("U1", "P1", "V1"),
            patient_names=("模拟甲",),
            staff_names=(),
            focus_keywords=focus,
        )
        return payload, qwen.build_flash_c_prompt(payload)

    payload_a, prompt_a = _build([])
    payload_b, prompt_b = _build(["血压"])
    assert turn in str(payload_a) and turn in prompt_a
    assert turn in str(payload_b) and turn in prompt_b
    # 预算允许时，配置「血压」后 D6 应额外保留专科关注句
    if slots == 13:
        assert "血压" in str(payload_b["病历材料"].get("D6"))
        assert len(str(payload_b["病历材料"].get("D6"))) > len(str(payload_a["病历材料"].get("D6")))


def test_department_focus_does_not_push_out_stop():
    """P1-2 R3 永久回归：36,216 字符长病程配置「血压」不得触发更高级别压缩，第 6 天 418 字查房与停药句须完整保留。"""
    turn = "因皮疹停用原抗菌药物。"
    course = (
        "今日上级医师查房，患者夜间间断胸闷，较前略有好转，晨起活动后仍感气促，休息后可缓解，诉昨日输液后皮肤瘙痒，查体见前胸及背部散在红色皮疹，未见明显水疱。"
        "今日复查示炎症指标较入院时下降，肝肾功能与昨日相比未见明显变化，电解质未见明显异常，双肺呼吸音较前清晰，肺底仍可闻及少量湿性啰音。"
        "呼吸内科会诊后回顾入院以来咳嗽、咳痰及体温变化，结合前后两次胸部影像资料，认为目前肺部炎症较前吸收，仍需结合近期痰培养结果观察。"
        "皮肤科会诊查体见躯干部散在红斑及丘疹，按压可褪色，口腔及眼部黏膜未见明显损害，追问病史患者既往未出现类似皮疹，发病前无特殊食物接触史。"
        "再次与家属核对近期用药经过，家属提示患者在首次输液后即感轻微瘙痒，当时未向医护人员反映，昨日症状逐渐加重并出现皮疹，已将上述情况记录在案。"
        "上级医师结合用药经过及专科会诊意见，向患者及家属说明本次皮疹与用药可能存在的关联，患者及家属表示理解并同意变更方案。"
    ) + turn + "继续观察皮疹变化。"
    docs = [
        {
            "doc_type": "admission_record",
            "document_id": "a",
            "record_time": "2026-03-01 10:00:00",
            "document_title": "入院记录",
            "content": "主诉：胸闷两天。",
        }
    ]
    for day in range(2, 31):
        for idx, title in enumerate(["日常病程记录", "上级医师查房记录"]):
            slots = 17 if day % 3 == 0 else 13
            text = "今日查房。" + "".join(
                f"第{day}日第{idx + 1}组第{i}时段记录患者血压及脉搏，静息测量后观察肢端循环情况，患者无明显不适。"
                for i in range(1, slots + 1)
            )
            text += "继续观察。"
            if (day, idx) == (6, 1):
                text = course
            docs.append(
                {
                    "doc_type": ["daily_course_record", "senior_course_record"][idx],
                    "document_id": f"d{day}_{idx}",
                    "record_time": f"2026-03-{day:02d} {11 + idx}:00:00",
                    "document_title": title,
                    "content": text,
                }
            )

    assert sum(len(d["content"]) for d in docs) == 36216
    assert len(course) == 418

    mat = Material(
        {"institute_id": "U1", "patient_id": "P1", "visit_id": "V1"},
        {
            "name": "模拟甲",
            "admission_datetime": "2026-03-01 09:00",
            "discharge_datetime": "2026-03-31 09:00",
            "discharge_dept_name": "心血管内科",
        },
        {},
        [],
        docs,
        {"availability_status": "available", "prescriptions": []},
    )
    draft = prepare(mat)

    payload_base = qwen.build_flash_c_payload(
        mat,
        draft,
        identities=("U1", "P1", "V1"),
        patient_names=("模拟甲",),
        staff_names=(),
        focus_keywords=(),
    )
    prompt_base = qwen.build_flash_c_prompt(payload_base)

    payload_focus = qwen.build_flash_c_payload(
        mat,
        draft,
        identities=("U1", "P1", "V1"),
        patient_names=("模拟甲",),
        staff_names=(),
        focus_keywords=("血压",),
    )
    prompt_focus = qwen.build_flash_c_prompt(payload_focus)

    assert turn in prompt_base
    assert turn in prompt_focus
    # 第 6 天原有 418 字上级查房记录不得因配置重点词被截断
    senior_cat = qwen.DOC_CATEGORIES["senior_course_record"]
    d6_senior_base = next(t for t in payload_base["病历材料"]["D6"][senior_cat] if turn in t)
    d6_senior_focus = next(t for t in payload_focus["病历材料"]["D6"][senior_cat] if turn in t)
    assert len(d6_senior_base) == 418
    assert d6_senior_focus == d6_senior_base
    # 剩余预算应确实带来科室重点词增量，同时严守 32,000 材料上限
    focus_mat_chars = sum(
        len(t)
        for day_docs in payload_focus["病历材料"].values()
        for items in day_docs.values()
        for t in items
    )
    base_mat_chars = sum(
        len(t)
        for day_docs in payload_base["病历材料"].values()
        for items in day_docs.values()
        for t in items
    )
    assert base_mat_chars < focus_mat_chars <= qwen.MAX_MATERIAL_CHARS


def test_compose_qwen_resolves_department_and_returns_applied_style(monkeypatch):
    style = ResolvedDischargeStyle(
        source="department",
        profile_key="心血管内科",
        display_name="心血管内科",
        detail_level="standard",
        sections={
            "entry": "心内入院风格",
            "course": "心内经过风格",
            "condition": "心内出院风格",
            "advice": "心内医嘱风格",
        },
        focus_keywords=("肌钙蛋白",),
    )
    resolved_depts = []

    def _fake_resolve(dept):
        resolved_depts.append(dept)
        return style

    monkeypatch.setattr(qwen, "resolve_department_style", _fake_resolve)
    captured = {}

    class FakeClient:
        async def generate(self, prompt, **kwargs):
            captured["prompt"] = prompt
            return {
                "model": "qwen3.8-flash",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "entry": "因胸闷入院。",
                                    "course": "住院第2天完善心电图检查。",
                                    "condition": "胸闷较前缓解。",
                                    "advice": "",
                                },
                                ensure_ascii=False,
                            )
                        },
                    }
                ],
            }

    monkeypatch.setattr(qwen, "_client", lambda _m: FakeClient())
    mat = Material(
        {"institute_id": "U1", "patient_id": "P1", "visit_id": "V1"},
        {
            "name": "模拟甲",
            "admission_datetime": "2026-02-01 09:00",
            "discharge_datetime": "2026-02-04 09:00",
            "discharge_dept_name": "心血管内科",
        },
        {},
        [{"diagnosis_type": "入院诊断", "diagnosis_name": "冠心病", "diagnosis_no": "1"}],
        [
            {
                "doc_type": "admission_record",
                "document_id": "d1",
                "record_time": "2026-02-01 10:00:00",
                "document_title": "入院记录",
                "content": "主诉：胸闷2天。",
            }
        ],
        {"availability_status": "available", "prescriptions": []},
    )
    res = asyncio.run(qwen.compose_qwen(mat, prepare(mat), "qwen3.8-flash"))
    assert resolved_depts == ["心血管内科"]
    assert "心内经过风格" in captured["prompt"]
    assert res["applied_style"] == {
        "source": "department",
        "profile_key": "心血管内科",
        "display_name": "心血管内科",
        "detail_level": "standard",
    }
