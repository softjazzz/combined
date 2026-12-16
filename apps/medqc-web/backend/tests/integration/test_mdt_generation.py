"""仅在经校验的新建本机合成库上走通授权、建议、排队、取材、模型替身和存稿。"""

import asyncio
import json

import pytest
from sqlalchemy import text

from app.routers import mdt_materials
from app.services.mdt_material import context, extraction, suggestions, worker
from app.services.mdt_material.fact_cache import MemoryCache
from app.services.mdt_material.jobs import JobQueue
from app.services.mdt_material.repository import MaterialRepository
from tests.integration.test_mdt_jobs import pg, pytestmark  # noqa: F401
from tests.unit.test_mdt_prepare import CASE, PATH, prepared, panorama_env  # noqa: F401

ROOT = PATH.removesuffix("/prepare")


class SyntheticClient:
    model = "synthetic-mdt"

    def __init__(self):
        self.prompts = []

    async def generate(self, prompt, **options):
        request = json.loads(prompt)
        stage = request["stage"]
        self.prompts.append(prompt)
        assert options["enable_thinking"] == (stage == "draft")
        if stage == "suggestions":
            payload = {
                "additions": [{"text": "还需核对哪些资料？", "fact_ids": ["C1"], "reason": "资料线索"}],
                "refinements": [],
                "departments": [],
            }
        elif stage == "extract":
            payload = {
                "segments": [
                    {"segment_id": s["segment_id"], "facts": [{"quote": s["content"]}]}
                    for s in request["segments"]
                ]
            }
        elif stage == "draft":
            block = {"text": "待排诊断：合成甲。", "fact_ids": ["F001"]}
            payload = {
                "title": block,
                "summary": [block],
                "diagnoses": [block],
                "course": [block],
                "issues": [{"point_index": 1, "conflict": block, "evidence": [block], "ask_departments": []}],
            }
        elif stage in {"compress", "repair"}:
            payload = {"patches": []}
        else:
            raise AssertionError(stage)
        return {"choices": [{"message": {"content": json.dumps(payload)}}], "usage": {"prompt_tokens": 12}}


@pytest.fixture
def environment(prepared, pg, monkeypatch):  # noqa: F811
    get, calls, report, env = prepared
    # 审核用例复用同一病例。隔离用例之间的进程缓存，保留同一用例内的命中行为。
    monkeypatch.setattr(extraction, "FACT_CACHE", MemoryCache(capacity=32, ttl=600))
    monkeypatch.setattr(suggestions, "SUGGESTION_CACHE", MemoryCache(capacity=32, ttl=600))
    monkeypatch.delenv("MEDQC_MDT_REVIEW_ENABLED", raising=False)
    monkeypatch.setenv("MEDQC_MDT_GENERATION_ENABLED", "1")
    monkeypatch.setenv("MEDQC_MDT_ROLLOUT", '{"H-A":["内科"]}')
    monkeypatch.setenv("MEDQC_CLINICAL_SOURCE_MODE", "legacy_compat")
    client = env["mdt_client"]
    client.headers["Authorization"] = "Bearer doctor-a"
    original = context.load_registration
    monkeypatch.setattr(context, "load_registration", lambda **kw: dict(original(**kw), name="测试姓名"))
    # 统一合成资料形状，包含所有本次确定性展示所需字段。
    report.update(report_time=report["available_at"], source_table="exam_item_report")
    synthetic = SyntheticClient()
    monkeypatch.setattr(context, "model_client", lambda: synthetic)
    repo = MaterialRepository(pg)
    monkeypatch.setattr(mdt_materials, "repository", lambda: repo)
    response = get()
    assert response.status_code == 200, response.text
    initial = response.json()["data"]
    body = {
        **CASE,
        **initial["selected"],
        "source_token": initial["source_token"],
        "source_content_hash": initial["source_content_hash"],
        "confirmed": True,
        "discussion_points": [{"text": "患者姓名：测试姓名。还需核实什么？", "origin": "doctor"}],
        "departments": [],
        "scene": "internal",
        "length": "standard",
    }
    return client, body, synthetic, report, JobQueue(repo)


def test_protected_contract_and_no_external_work_until_confirmed(environment, monkeypatch):
    client, body, model, report, queue = environment

    def post(change, case=CASE):
        return client.post(ROOT, params=case, json={**body, **change})

    for invalid in (
        {"discussion_points": []},
        {"confirmed": False},
        {"confirmed": "yes"},
        {"discussion_points": [{"text": " ", "origin": "doctor"}]},
        {"discussion_points": body["discussion_points"] * 6},
        {"patient_id": "other"},
        {"anchor": None},
    ):
        assert post(invalid).status_code == 422
    assert post({"source_token": "wrong"}).status_code == 409
    unsafe = post({"discussion_points": [{"text": "测试姓名的资料需要核实什么？", "origin": "doctor"}]})
    assert unsafe.status_code == 422 and "测试姓名" not in unsafe.text
    assert post({"source_content_hash": "changed"}).json()["detail"] == "mdt_source_outdated"
    assert post({}, {**CASE, "job_id": "old"}).status_code == 422
    for url in [ROOT, ROOT + "/jobs/J", ROOT + "/M"]:
        assert client.get(url, params={**CASE, "institute_id": "other"}).status_code == 403
    monkeypatch.delenv("MEDQC_MDT_GENERATION_ENABLED")
    assert post({}).status_code == 404
    for suffix in ("", "/jobs/J", "/M", "/jobs/bad.id", "/" + "a" * 129):
        assert client.get(ROOT + suffix, params=CASE).status_code == 404
    assert not model.prompts


def test_discussion_directives_are_rejected_before_model_or_queue(environment):
    client, body, model, _, queue = environment
    for origin in ("ai", "doctor", "consultation"):
        point = {"origin": origin, "text": "建 议换用合成甲药"}
        if origin == "ai":
            point["ai_original"] = "还需核实哪些信息？"
        for url in (ROOT + "/suggestions", ROOT):
            response = client.post(url, params=CASE, json={**body, "discussion_points": [point]})
            assert response.status_code == 422 and response.json()["detail"] == "mdt_directive"
            assert "合成甲药" not in response.text
    assert not model.prompts and queue.claim() is None


def test_full_path_and_scope_isolation(environment, pg):  # noqa: F811
    client, body, model, report, queue = environment
    for _ in range(2):
        resp = client.post(
            ROOT + "/suggestions", params=CASE, json={**body, "discussion_points": [], "confirmed": False}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["additions"][0]["sources"]
    # E2：包含动态检查报告/病程摘录线索的建议请求一律绕过进程内缓存，两次请求对应两次模型调用。
    assert len(model.prompts) == 2
    submit = client.post(ROOT, params=CASE, json=body)
    assert submit.status_code == 202, submit.text
    ref = submit.json()["data"]
    assert client.post(ROOT, params=CASE, json=body).json()["data"] == ref
    job = ROOT + "/jobs/" + ref["job_id"]
    draft = ROOT + "/" + ref["material_id"]
    assert client.get(job, params=CASE).json()["data"]["status"] == "queued"
    lease = queue.claim()
    assert lease.job_id == ref["job_id"]
    assert client.get(job, params=CASE).json()["data"]["status"] == "running"
    assert asyncio.run(worker.run_lease(queue, lease)), client.get(job, params=CASE).text
    assert client.get(job, params=CASE).json()["data"]["status"] == "succeeded"
    assert client.get(ROOT, params=CASE).json()["data"]["materials"][0]["status"] == "draft"
    response = client.get(draft, params=CASE)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert not data["source_outdated"] and data["status"] == "draft"
    assert not {"inputs_json", "evidence_json", "model_info_json"} & data.keys()
    assert "38%" in str(data["content_json"]["exams"])
    for url in (job, draft):
        assert client.get(url, params=CASE, headers={"Authorization": "Bearer dept-dir"}).status_code == 404
    report["conclusion"] = "报告已修订"
    assert client.get(draft, params=CASE).json()["data"]["source_outdated"]
    assert {"extract", "draft"} <= {json.loads(p)["stage"] for p in model.prompts}
    assert all(
        value not in prompt
        for value in (*CASE.values(), "测试姓名", "SYN-B-ANSWER", "SYN-DISCHARGE-DX")
        for prompt in model.prompts
    )
    with pg.connect() as conn:
        row = conn.execute(
            text("SELECT model_info_json,evidence_json FROM qc.mdt_material WHERE material_id=:id"),
            {"id": ref["material_id"]},
        ).one()
        assert row.evidence_json["segments"] and row.model_info_json["stages"]["draft"]["calls"] == 1


@pytest.mark.parametrize("cause", ["source_changed", "access_revoked", "privacy_blocked"])
def test_consumer_rechecks_before_sending(environment, monkeypatch, cause):
    client, body, model, report, queue = environment
    ref = client.post(ROOT, params=CASE, json=body).json()["data"]
    lease = queue.claim()
    if cause == "source_changed":
        report["conclusion"] = "新修订"
    elif cause == "access_revoked":
        monkeypatch.setattr(worker.doctor_case_scope, "resolve_case_access_scope", lambda *a, **kw: None)
    else:
        original = context.load_registration
        monkeypatch.setattr(context, "load_registration", lambda **kw: dict(original(**kw), name=None))
    assert not asyncio.run(worker.run_lease(queue, lease))
    assert model.prompts == []
    with queue.engine.connect() as conn:
        row = conn.execute(
            text("SELECT status,error_code,content_json FROM qc.mdt_material WHERE material_id=:id"),
            {"id": ref["material_id"]},
        ).one()
        assert row.status == "failed" and row.error_code == cause and not row.content_json
