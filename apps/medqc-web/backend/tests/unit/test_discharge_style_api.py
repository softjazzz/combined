"""出院记录科室写法配置与冷启动提炼 REST API 单测。"""
import json
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.core.security import get_current_user
from app.routers import discharge_records as api
from app.services.discharge_record_gen import qwen, style_extractor as ext, style_store as store


def _client_with_roles(roles, monkeypatch, mem_box, *, is_demo_account=False):
    monkeypatch.setattr(store, "get_config", lambda ns, key: mem_box.get((ns, key)))

    def _set(ns, key, payload, **_kw):
        mem_box[(ns, key)] = payload
        return True

    monkeypatch.setattr(store, "set_config", _set)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "u1",
        "roles": roles,
        "is_demo_account": is_demo_account,
    }
    return TestClient(app)


@pytest.mark.parametrize("roles", [["doctor"], ["qc_staff"], ["feedback_demo"], ["dept_qc"]])
def test_non_config_roles_blocked_with_403(roles, monkeypatch):
    client = _client_with_roles(roles, monkeypatch, {})
    assert client.get("/api/v1/discharge-records/style-profiles").status_code == 403
    assert (
        client.put(
            "/api/v1/discharge-records/style-profiles/default",
            json={"detail_level": "standard", "sections": {}, "focus_keywords": []},
        ).status_code
        == 403
    )
    assert (
        client.put(
            "/api/v1/discharge-records/style-profiles/心内科",
            json={
                "display_name": "心血管内科",
                "aliases": [],
                "enabled": True,
                "detail_level": "standard",
                "sections": {},
                "focus_keywords": [],
            },
        ).status_code
        == 403
    )
    assert client.delete("/api/v1/discharge-records/style-profiles/心内科").status_code == 403
    assert (
        client.post(
            "/api/v1/discharge-records/style-profiles/extract",
            json={"department_name": "心内科", "examples": ["样稿"]},
        ).status_code
        == 403
    )


def test_crud_optimistic_lock_validation_and_extract_flow(monkeypatch):
    box = {}
    client = _client_with_roles(["qc_manager"], monkeypatch, box)

    r0 = client.get("/api/v1/discharge-records/style-profiles")
    assert r0.status_code == 200
    assert r0.headers["cache-control"] == "no-store"
    assert r0.json()["data"]["revision"] == 0
    assert "builtin_default" in r0.json()["data"]

    r1 = client.put(
        "/api/v1/discharge-records/style-profiles/心血管内科",
        json={
            "display_name": "心血管内科",
            "aliases": ["心内科"],
            "enabled": True,
            "detail_level": "standard",
            "sections": {"course": "保留TIMI血流分级。"},
            "focus_keywords": ["TIMI"],
            "expected_revision": 0,
        },
    )
    assert r1.status_code == 200
    assert r1.headers["cache-control"] == "no-store"
    assert r1.json()["data"]["revision"] == 1
    assert "心血管内科" in r1.json()["data"]["departments"]

    # 乐观锁冲突返回 409 且不覆盖
    r_conflict = client.put(
        "/api/v1/discharge-records/style-profiles/心血管内科",
        json={
            "display_name": "心血管内科",
            "aliases": [],
            "enabled": True,
            "detail_level": "concise",
            "sections": {},
            "focus_keywords": [],
            "expected_revision": 0,
        },
    )
    assert r_conflict.status_code == 409
    assert box[(store.STYLE_CONFIG_NAMESPACE, store.STYLE_CONFIG_KEY)]["departments"]["心血管内科"]["detail_level"] == "standard"

    # 规范校验失败返回 422
    r_bad = client.put(
        "/api/v1/discharge-records/style-profiles/default",
        json={
            "detail_level": "standard",
            "sections": {"advice": "口服100mg qd"},
            "focus_keywords": [],
            "expected_revision": 1,
        },
    )
    assert r_bad.status_code == 422

    # 全院默认保存成功
    r_def = client.put(
        "/api/v1/discharge-records/style-profiles/default",
        json={
            "detail_level": "standard",
            "sections": {"entry": "全院统一入院精简起笔。"},
            "focus_keywords": ["肌酐"],
            "expected_revision": 1,
        },
    )
    assert r_def.status_code == 200
    assert r_def.json()["data"]["revision"] == 2

    # 冷启动提炼不落库
    async def _fake_extract(*, department_name, examples, model):
        return {
            "draft": {
                "detail_level": "concise",
                "sections": {"entry": "外科入院", "course": "外科经过", "condition": "切口愈合", "advice": "按编号列随访"},
                "focus_keywords": ["切口", "引流"],
            },
            "warnings": ["已剔除泛词"],
            "model": model,
            "example_count": len(examples),
        }

    monkeypatch.setattr(api, "extract_department_style", _fake_extract)
    r_ext = client.post(
        "/api/v1/discharge-records/style-profiles/extract",
        json={"department_name": "脊柱外科", "examples": ["出院记录样稿正文"]},
    )
    assert r_ext.status_code == 200
    assert r_ext.json()["data"]["draft"]["detail_level"] == "concise"
    assert r_ext.json()["data"]["warnings"] == ["已剔除泛词"]
    assert "脊柱外科" not in box[(store.STYLE_CONFIG_NAMESPACE, store.STYLE_CONFIG_KEY)]["departments"]

    # 删除成功，重复删除 404
    r_del = client.delete("/api/v1/discharge-records/style-profiles/心血管内科?expected_revision=2")
    assert r_del.status_code == 200
    assert "心血管内科" not in r_del.json()["data"]["departments"]
    assert client.delete("/api/v1/discharge-records/style-profiles/心血管内科").status_code == 404


@pytest.mark.parametrize("roles", [["qc_manager"], ["admin", "qc_manager"]])
def test_restricted_demo_accounts_with_admin_roles_blocked_with_403(roles, monkeypatch):
    client = _client_with_roles(roles, monkeypatch, {}, is_demo_account=True)
    assert client.get("/api/v1/discharge-records/style-profiles").status_code == 403
    assert (
        client.put(
            "/api/v1/discharge-records/style-profiles/default",
            json={"detail_level": "standard", "sections": {}, "focus_keywords": []},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/discharge-records/style-profiles/extract",
            json={"department_name": "心内科", "examples": ["样稿"]},
        ).status_code
        == 403
    )

    sync_client = _client_with_roles(["sync_admin"], monkeypatch, {}, is_demo_account=True)
    assert sync_client.get("/api/v1/discharge-records/style-profiles").status_code == 200


def test_department_profile_key_with_slash_works_for_upsert_and_delete(monkeypatch):
    box = {}
    client = _client_with_roles(["admin"], monkeypatch, box)
    r_put = client.put(
        "/api/v1/discharge-records/style-profiles/骨%2F烧伤科",
        json={
            "display_name": "骨/烧伤科",
            "aliases": ["骨科烧伤科"],
            "enabled": True,
            "detail_level": "concise",
            "sections": {"course": "简述手术与植皮愈合过程。"},
            "focus_keywords": ["切口", "皮瓣"],
            "expected_revision": 0,
        },
    )
    assert r_put.status_code == 200
    assert "骨/烧伤科" in r_put.json()["data"]["departments"]

    r_del = client.delete("/api/v1/discharge-records/style-profiles/骨%2F烧伤科?expected_revision=1")
    assert r_del.status_code == 200
    assert "骨/烧伤科" not in r_del.json()["data"]["departments"]


@pytest.mark.parametrize(
    "course",
    [
        "因胸痛入院，行右冠脉介入治疗，术后胸痛缓解。",
        "按时间顺序交代主要检查和处置。",
    ],
    ids=["verbatim", "style-only"],
)
def test_sample_stays_separate(monkeypatch, caplog, course):
    """P1-1 永久回归：样稿患者事实不得进入配置、日志、告警或下一份病历起草 Prompt。"""
    sent = "因胸痛入院，行右冠脉介入治疗，术后胸痛缓解。"
    box = {}
    client = _client_with_roles(["qc_manager"], monkeypatch, box)

    class Reply:
        async def generate(self, *_a, **_kw):
            draft = {
                "detail_level": "standard",
                "sections": {"entry": "", "course": course, "condition": "", "advice": ""},
                "focus_keywords": ["冠脉造影"],
            }
            return {
                "model": "qwen3.8-flash",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(draft, ensure_ascii=False)},
                    }
                ],
            }

    monkeypatch.setattr(ext, "_client", lambda _model: Reply())
    caplog.set_level(logging.DEBUG)

    r_ext = client.post(
        "/api/v1/discharge-records/style-profiles/extract",
        json={
            "department_name": "心血管内科",
            "examples": [f"出院记录\n诊疗经过：{sent}\n出院情况：一般情况好。"],
        },
    )
    assert r_ext.status_code == 200 and not box
    data = r_ext.json()["data"]
    draft = data["draft"]

    r_put = client.put(
        "/api/v1/discharge-records/style-profiles/心血管内科",
        json={
            **draft,
            "expected_revision": 0,
            "aliases": ["心内科"],
            "display_name": "心血管内科",
            "enabled": True,
        },
    )
    assert r_put.status_code == 200

    sty = store.resolve_department_style("心内科")
    prompt = qwen.build_flash_c_prompt({"病历材料": {"内容": "另一份合成病历"}}, style=sty)
    assert sty.source == "department" and "冠脉造影" in prompt
    assert sent not in str(box) and sent not in prompt
    assert sent not in "\n".join(data["warnings"])
    assert sent not in caplog.text
    if course == sent:
        assert data["warnings"]
        assert draft["sections"]["course"] == ""
    else:
        assert data["warnings"] == []
        assert course in prompt
