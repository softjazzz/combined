"""离线计时仅覆盖合成模型和隔离 PG。用 pytest -s 查看逐次数据，不据此判定线上 SLA。"""

import asyncio
import json
from collections import Counter
from functools import partial
from time import perf_counter

import pytest
from sqlalchemy import text

from app.services import async_job_store
from app.services.mdt_material import context, worker
from tests.integration.test_mdt_generation import (  # noqa: F401
    CASE,
    PATH,
    ROOT,
    environment,
    panorama_env,
    pg,
    prepared,
    pytestmark,
)
from tests.unit.test_mdt_prepare import doc


def _documents(count):
    # 各文书内容不同，避免取材时按正文去重。会诊锚点本身不计入可见字数。
    rows = []
    for index in range(count):
        content = f"待排诊断：合成甲。记录{index}。" + "常规记录，情况平稳。" * 500
        rows.append(doc(f"perf-{index}", 2, content[:5000]))
    return [*rows, doc("B", 4, "多学科会诊。", "consultation_record")]


def _qc_progress(job_id):
    # 仅测公共任务表的质控写入，不调用质控执行器、外部模型或临床源。
    async_job_store.create_job(
        job_id=job_id,
        job_type="quality_check",
        business_type="quality_check",
        source_module="qc",
        requested_by="synthetic",
        requested_by_name="合成",
        payload={},
    )
    async_job_store.update_job(job_id, status="running")
    start = perf_counter()
    for percent in (20, 40, 60, 80):
        async_job_store.update_job(job_id, progress_pct=percent)
    elapsed = round((perf_counter() - start) * 1000, 2)
    async_job_store.update_job(job_id, status="succeeded", progress_pct=100)
    assert async_job_store.get_job(job_id)["status"] == "succeeded"
    return elapsed


@pytest.mark.parametrize("count", [1, 10], ids=["5000", "50000"])
def test_offline_generation_cost(environment, monkeypatch, count):  # noqa: F811
    client, body, model, _, queue = environment
    monkeypatch.setattr(async_job_store, "engine", queue.engine)
    monkeypatch.setenv("MEDQC_MDT_EXTRACT_CONCURRENCY", "4")
    monkeypatch.setenv("MEDQC_MDT_MODEL_SLOTS", "4")
    docs = _documents(count)
    monkeypatch.setattr(context, "load_current_documents", lambda **kw: {"documents": docs})
    progress, generate = queue.progress, model.generate
    marks = {}
    prompts = []
    qc_times = {}

    def record(lease, **kw):
        marks.setdefault(kw["stage"], perf_counter())
        return progress(lease, **kw)

    async def respond(prompt, **options):
        prompts.append(prompt)
        request = json.loads(prompt)
        if request["stage"] == "extract":
            # 现有替身回显整段。只回显首句，符合引文长度限制，原始请求另存用于核对。
            for segment in request["segments"]:
                segment["content"] = segment["content"].split("。", 1)[0] + "。"
            prompt = json.dumps(request)
            if qc_times and "during_mdt" not in qc_times:
                # 在持有唯一 MDT 名额时确认质控任务仍能推进。
                qc_times["during_mdt"] = await asyncio.to_thread(_qc_progress, "qc-during-mdt")
        reply = await generate(prompt, **options)
        reply["usage"] = {"prompt_tokens": 12, "completion_tokens": 7}
        return reply

    monkeypatch.setattr(queue, "progress", record)
    monkeypatch.setattr(model, "generate", respond)

    def run(label, case=CASE):
        marks.clear()
        prompts.clear()
        start = perf_counter()
        prepared_response = client.get(PATH, params=case)
        assert prepared_response.status_code == 200, prepared_response.text
        data = prepared_response.json()["data"]
        request = {
            **body,
            **case,
            **data["selected"],
            "source_token": data["source_token"],
            "source_content_hash": data["source_content_hash"],
        }
        submit = perf_counter()
        response = client.post(ROOT, params=case, json=request)
        assert response.status_code == 202, response.text
        lease = queue.claim()
        assert lease and lease.job_id == response.json()["data"]["job_id"]
        assert asyncio.run(worker.run_lease(queue, lease)), client.get(
            ROOT + "/jobs/" + lease.job_id, params=case
        ).text
        end = perf_counter()
        with queue.engine.connect() as conn:
            row = conn.execute(
                text("""
                SELECT content_json, evidence_json, stats_json, model_info_json,
                       EXTRACT(EPOCH FROM (started_at - queued_at)) * 1000 AS queue_ms
                FROM qc.mdt_material JOIN qc.qc_async_jobs ON job_id=id WHERE job_id=:job
            """),
                {"job": lease.job_id},
            ).one()
        assert list(marks) == [f"S{i}" for i in range(1, 8)]
        stops = [*list(marks.values())[1:], end]
        stages = {k: round((stop - marks[k]) * 1000, 2) for k, stop in zip(marks, stops)}
        evidence = row.evidence_json
        assert sum(s["end"] - s["start"] for s in evidence["segments"]) == count * 5000
        calls = Counter(json.loads(p)["stage"] for p in prompts)
        usage = row.model_info_json["stages"]
        assert {s: v["calls"] for s, v in usage.items()} == calls
        assert calls["draft"] == 1
        tokens = [sum(v[key] for v in usage.values()) for key in ("prompt_tokens", "completion_tokens")]
        assert tokens == [12 * len(prompts), 7 * len(prompts)]
        stats = row.stats_json
        print(
            "MDT_OFFLINE",
            json.dumps(
                dict(
                    chars=count * 5000,
                    run=label,
                    prepare_ms=round((submit - start) * 1000, 2),
                    submit_to_finish_ms=round((end - submit) * 1000, 2),
                    queue_ms=float(row.queue_ms),
                    stage_ms=stages,
                    calls=calls,
                    simulated_tokens_in_out=tokens,
                    request_chars=sum(map(len, prompts)),
                    cache_hits=stats["cache_hits"],
                    downgraded=stats["downgraded"],
                    qc_four_writes_ms=qc_times,
                )
            ),
        )
        return row

    cold = run("cold")
    warm = run("warm")
    assert cold.stats_json["cache_hits"] == 0 and warm.stats_json["cache_hits"] == count
    assert cold.model_info_json["stages"]["extract"]["calls"] == count
    assert "extract" not in warm.model_info_json["stages"]
    assert cold.content_json == warm.content_json and cold.evidence_json == warm.evidence_json

    if count == 10:
        # 仅缩小抽取预算，略读文书不能沿用精读缓存，剩余文书应正常命中。
        with monkeypatch.context() as patch:
            patch.setattr(worker, "Budget", partial(worker.Budget, max_tokens=160000))
            limited = run("budget_160k")
        light = sum(s["tier"] == "light" for s in limited.evidence_json["segments"])
        assert 0 < light < count and light == limited.stats_json["downgraded"]
        assert limited.stats_json["cache_hits"] == count - light
        assert any("预算限制" in w for w in limited.content_json["warnings"])

        qc_times["alone"] = _qc_progress("qc-alone")
        monkeypatch.setenv("MEDQC_MDT_MODEL_SLOTS", "1")
        client.headers["Authorization"] = "Bearer dept-dir"
        other = run("other_case_one_slot", dict(CASE, patient_id="P-colleague", visit_id="V-colleague"))
        assert other.stats_json["cache_hits"] == 0
        assert other.model_info_json["stages"]["extract"]["calls"] == count
        assert "during_mdt" in qc_times
