"""手动粘贴优秀病历冷启动提炼服务单测。"""
import asyncio
import json
import logging

from fastapi import HTTPException
import pytest

from app.services.discharge_record_gen import style_extractor as ext


def test_extract_keeps_discharge_headings_cleans_bad_output_and_logs_no_raw_text(monkeypatch, caplog):
    captured = {}

    class FakeClient:
        async def generate(self, prompt, **kwargs):
            captured["prompt"] = prompt
            captured["response_format"] = kwargs.get("response_format")
            body = {
                "detail_level": "concise",
                "sections": {
                    "entry": "简明概括主诉与专科体征。",
                    "course": "按术前准备、术式、术后恢复及病理组织。",
                    "condition": "出院情况仅写好转即可",
                    "advice": "口服100mg qd，按编号列拆线与复查。",
                },
                "focus_keywords": ["切口", "引流", "患者", "病理"],
            }
            return {
                "model": "qwen3.8-flash",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(body, ensure_ascii=False)},
                    }
                ],
            }

    monkeypatch.setattr(ext, "_client", lambda _m: FakeClient())
    caplog.set_level(logging.DEBUG)
    sample = (
        "出院记录\n入院情况：因腰痛入院。\n"
        "诊疗经过：行脊柱微创手术，术后恢复好。\n"
        "出院小结：切口干燥，拆线顺利。"
    )
    res = asyncio.run(
        ext.extract_department_style(department_name="脊柱外科", examples=[sample])
    )

    assert "出院记录" in captured["prompt"]
    assert "出院小结" in captured["prompt"]
    assert "行脊柱微创手术" in captured["prompt"]
    assert captured["response_format"] == ext.EXTRACT_STYLE_RESPONSE_FORMAT
    assert res["draft"]["detail_level"] == "concise"
    assert res["draft"]["sections"]["entry"] == "简明概括主诉与专科体征。"
    assert res["draft"]["sections"]["course"] == "按术前准备、术式、术后恢复及病理组织。"
    assert res["draft"]["sections"]["condition"] == ""
    assert res["draft"]["sections"]["advice"] == ""
    assert res["draft"]["focus_keywords"] == ["切口", "引流", "病理"]
    assert res["example_count"] == 1
    assert res["model"] == "qwen3.8-flash"
    assert len(res["warnings"]) >= 3
    assert "行脊柱微创手术" not in caplog.text


def test_extract_validates_example_count_length_and_handles_model_error(monkeypatch):
    with pytest.raises(HTTPException) as e1:
        asyncio.run(ext.extract_department_style(department_name="心内科", examples=[]))
    assert e1.value.status_code == 422

    with pytest.raises(HTTPException) as e2:
        asyncio.run(ext.extract_department_style(department_name="心内科", examples=["a", "b", "c", "d"]))
    assert e2.value.status_code == 422

    with pytest.raises(HTTPException) as e3:
        asyncio.run(ext.extract_department_style(department_name="心内科", examples=["字" * 8001]))
    assert e3.value.status_code == 422

    with pytest.raises(HTTPException) as e4:
        asyncio.run(
            ext.extract_department_style(
                department_name="心内科",
                examples=["字" * 7000, "字" * 7000, "字" * 7000],
            )
        )
    assert e4.value.status_code == 422

    class BadClient:
        async def generate(self, *_a, **_kw):
            return {"model": "qwen3.8-flash", "choices": [{"finish_reason": "stop", "message": {"content": "not-json"}}]}

    monkeypatch.setattr(ext, "_client", lambda _m: BadClient())
    with pytest.raises(HTTPException) as e5:
        asyncio.run(ext.extract_department_style(department_name="心内科", examples=["有效样稿内容"]))
    assert e5.value.status_code == 502
