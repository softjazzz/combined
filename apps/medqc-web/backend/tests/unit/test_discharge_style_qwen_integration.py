"""出院记录生成链路（qwen.py）科室写法注入、国家规范补齐与重点词压缩保护单测。"""
import asyncio
import json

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
    filler = "常规查房记录，患者一般情况平稳。" * 950
    entries = [
        {"day": 1, "doc_type": "admission_record", "category": "入院记录", "text": "主诉发热"},
        {"day": 3, "doc_type": "labtest_item_report", "category": "检验报告", "text": "免疫指标 CD4+(T细胞) 正常值"},
        {
            "day": 4,
            "doc_type": "daily_course_record",
            "category": "日常病程",
            "text": f"首句。{filler}中期关注项 TNM(IIA) 复核。尾句。",
        },
        {"day": 10, "doc_type": "senior_course_record", "category": "上级查房", "text": "同意出院"},
    ]
    compacted = qwen._compact_long_records(
        entries,
        last_day=10,
        focus_keywords=("CD4+(T细胞)", "TNM(IIA)", "CA19-9"),
    )
    texts = "\n".join(item["text"] for item in compacted)
    assert "CD4+(T细胞)" in texts
    assert "TNM(IIA)" in texts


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
