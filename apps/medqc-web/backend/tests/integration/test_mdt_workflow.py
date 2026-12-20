"""三种时点经真实 API、隔离 PG 和合成模型联验，耗时仅用于离线回归。"""

import asyncio
import json
from datetime import datetime
from time import perf_counter

import pytest
from sqlalchemy import text

from app.services.mdt_material import context, extraction, review_evidence, sources, worker
from tests.integration.test_mdt_export import (  # noqa: F401
    CASE,
    MIME,
    data,
    download,
    enable_export,
    environment,
    export_events,
    panorama_env,
    pg,
    prepared,
    pytestmark,
    sign,
    unpack,
)
from tests.integration.test_mdt_review import PATH, ROOT, SIGNERS, events
from tests.unit.test_mdt_prepare import doc


def _clinical_rows(monkeypatch, mode, cutoff):
    # 保留取材、可见时间和缺表降级逻辑，只替换底层读行。
    stamp = "2026-04-03 12:00:00"
    exam = dict(document_id="x", exam_name="心脏超声", conclusion="LVEF 38%", report_time=stamp)
    tables = {
        "exam_item_report": [
            exam,
            dict(exam, document_id="late", conclusion="SYN-LATE-EXAM", last_modified_datetime=cutoff),
        ],
        "pathology_exam_report": [],
        "labtest_item_report": [
            dict(document_id="l", item_name="合成指标", result="17", unit="U", report_time=stamp)
        ],
        "inpat_drug_order": [
            dict(order_id="o", generic_name="合成药乙", repeat_indicator="1", prescribed_datetime=stamp)
        ],
    }

    def read(identity, names, optional=()):
        assert identity == tuple(CASE.values())
        all_names = (*names, *optional)
        return "", {
            key: (None if mode == "replay" else tables.get(key, []))
            for key in all_names
        }

    monkeypatch.setattr(sources, "_read", read)
    monkeypatch.setattr(context, "load_sources", sources.load_sources)
    if mode == "live":
        registration = context.load_registration
        monkeypatch.setattr(
            context, "load_registration", lambda **kw: dict(registration(**kw), discharge_datetime=None)
        )

    load = context.load_current_documents

    def documents(**kw):
        records = [
            dict(row, content="多学科会诊。会诊意见：SYN-B-ANSWER") if row["document_id"] == "B" else row
            for row in load(**kw)["documents"]
        ]
        # 早期书写但截止时才提交，另有出院后新增文书。
        records.append(dict(doc("late", 2, "待排诊断：SYN-LATE-NOTE。"), submit_time=cutoff))
        records.append(doc("later", 7, "待排诊断：SYN-FUTURE。"))
        return {"documents": records}

    monkeypatch.setattr(context, "load_current_documents", documents)
    monkeypatch.setattr(review_evidence, "load_current_documents", documents)
    monkeypatch.setattr(review_evidence, "read_scope", context.read_scope)
    qc = dict(
        state="ready",
        completed_at=cutoff,
        is_complete=True,
        items=[dict(status="data_gap", rule_name="SYN-LATEST-QC")],
    )
    monkeypatch.setattr(context, "_load_authorized_qc_result", lambda **kw: qc)


def _generate(client, queue, model, body, *, warm):
    previous = len(model.prompts)
    submitted = client.post(ROOT, params=CASE, json=body)
    assert submitted.status_code == 202, submitted.text
    ref = submitted.json()["data"]
    job = ROOT + "/jobs/" + ref["job_id"]
    assert data(client.get(job, params=CASE))["status"] == "queued"
    assert len(model.prompts) == previous
    lease = queue.claim()
    assert lease.job_id == ref["job_id"]
    assert asyncio.run(worker.run_lease(queue, lease)), client.get(job, params=CASE).text
    assert data(client.get(job, params=CASE))["status"] == "succeeded"

    with queue.engine.connect() as conn:
        row = conn.execute(
            text("""
                SELECT m.model_info_json, m.stats_json, j.started_at - j.queued_at AS waiting,
                       j.finished_at - j.started_at AS running
                FROM qc.mdt_material m JOIN qc.qc_async_jobs j ON j.id = m.job_id
                WHERE m.material_id = :id
            """),
            {"id": ref["material_id"]},
        ).one()
    stages = row.model_info_json["stages"]
    doc_count = row.stats_json["intensive_docs"] + row.stats_json["light_docs"]
    batch_cap = extraction.MAX_BATCH_SEGMENTS
    extract_batches = 0 if warm else (doc_count + batch_cap - 1) // batch_cap
    expected = ["extract"] * extract_batches + ["draft"]
    assert [json.loads(p)["stage"] for p in model.prompts[previous:]] == expected
    expected_calls = {"draft": 1} if warm else {"extract": extract_batches, "draft": 1}
    assert {k: v["calls"] for k, v in stages.items()} == expected_calls
    assert all(v["prompt_tokens"] == 12 * v["calls"] and v["elapsed_ms"] >= 0 for v in stages.values())
    hits = row.stats_json["cache_hits"]
    assert hits == (row.stats_json["intensive_docs"] + row.stats_json["light_docs"] if warm else 0)
    print(
        "MDT synthetic",
        body["mode"],
        "warm" if warm else "cold",
        dict(
            queue_ms=round(row.waiting.total_seconds() * 1000),
            worker_ms=round(row.running.total_seconds() * 1000),
            cache_hits=hits,
            stages=stages,
        ),
    )
    url = ROOT + "/" + ref["material_id"]
    return url, data(client.get(url, params=CASE))


@pytest.mark.parametrize(
    "mode,label,cutoff",
    [
        ("live", "在院实时", "2026-04-03T16:00:00+08:00"),
        ("replay", "回放", "2026-04-04T09:00:00+08:00"),
        ("post_discharge", "出院后复盘", "2026-04-06T12:00:00+08:00"),
    ],
)
def test_mdt_workflow(environment, monkeypatch, mode, label, cutoff):  # noqa: F811
    client, base, model, _, queue = environment
    monkeypatch.setenv("MEDQC_MDT_REVIEW_ENABLED", "1")
    monkeypatch.setenv("MEDQC_MDT_ATTENDING_IDS", SIGNERS)
    monkeypatch.delenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW", raising=False)
    _clinical_rows(monkeypatch, mode, cutoff)
    future_markers = {"SYN-LATE-NOTE", "SYN-FUTURE", "SYN-LATEST-QC"}
    if mode != "replay":
        future_markers.add("SYN-LATE-EXAM")
    if mode != "post_discharge":
        future_markers.update({"SYN-B-ANSWER", "SYN-DISCHARGE-DX"})

    def markers(*texts):
        # 匹配句中标记，不能拿整条提示词与单个标记直接做集合比较。
        return {key for key in future_markers if any(key in value for value in texts)}

    started = perf_counter()
    query = {**CASE, "mode": mode}
    if mode == "live":
        query["cutoff_time"] = cutoff
    initial = data(client.get(PATH, params=query))
    anchor = {"anchor_type": "consultation", "anchor_record_id": "B"} if mode == "replay" else None
    assert initial["selected"] == dict(mode=mode, anchor=anchor, cutoff_time=cutoff)
    assert not model.prompts and not markers(str(initial))
    structured = mode != "replay"
    assert set(initial["availability"].values()) == ({"available"} if structured else {"missing"})
    assert initial["estimated_counts"]["exam_reports"] == int(structured)
    assert initial["estimated_counts"]["lab_rows"] == int(structured)
    body = {
        **base,
        **initial["selected"],
        "source_token": initial["source_token"],
        "source_content_hash": initial["source_content_hash"],
    }
    url, draft = _generate(client, queue, model, body, warm=False)
    cold_prompts = len(model.prompts)
    assert draft["status"] == "draft" and draft["permissions"]["can_review"]
    assert draft["mode"] == mode and draft["anchor"] == anchor
    assert datetime.fromisoformat(draft["cutoff_time"]) == datetime.fromisoformat(cutoff)
    content = draft["content_json"]
    assert all(len(content[k]) == int(structured) for k in ("labs", "exams", "orders"))
    extract_prompts = [p for p in model.prompts if json.loads(p)["stage"] == "extract"]
    draft_prompts = [p for p in model.prompts if json.loads(p)["stage"] == "draft"]
    assert any("SYN-DISCHARGE-DX" in p for p in extract_prompts) == (mode == "post_discharge")
    assert any("LVEF 38%" in p for p in draft_prompts) == structured

    refs = {**CASE, "fact_ids": "F001,L01,X01,O01"}
    evidence = data(client.get(url + "/evidence", params=refs))
    assert not markers(str(evidence))
    quotes = {v["fact_id"]: v["quote"] for v in evidence["items"] if v["available"]}
    assert "合成甲" in quotes["F001"]
    if structured:
        assert "合成指标" in quotes["L01"] and "38%" in quotes["X01"] and "合成药乙" in quotes["O01"]
    else:
        assert set(quotes) == {"F001"}
        assert "缺少结构化来源" in str(content["gaps"])
        comparison = data(client.get(url + "/replay-comparison", params=CASE))
        assert comparison["text"] == "SYN-B-ANSWER"

    signed = sign(client, url, draft)
    assert signed["status"] == "reviewed" and signed["content_json"] == content
    export_texts = set()
    for kind in MIME:
        body_text, metadata = unpack(download(client, url, signed, format=kind), kind)
        export_texts.update(markers(body_text, metadata))
        assert label in body_text and "合成甲" in body_text and "还需核实什么" in body_text
        for token in ("合成指标", "LVEF38%", "合成药乙"):
            assert (token in body_text) == structured
        assert ("缺少结构化来源" in body_text) == (not structured)
    assert export_events(queue.engine, signed) == [("export", "doctor-a", kind, False) for kind in MIME]
    log = events(queue.engine, url)
    assert all((action, "doctor-a") in log for action in ("generate", "evidence", "review"))
    print("MDT synthetic", mode, "cold_workflow_ms", round((perf_counter() - started) * 1000))

    # 同一确认请求重新生成，只允许复用抽取结果，不能复用已签署版本或跳过成稿；审阅签署导出期间不得额外调用模型。
    assert len(model.prompts) == cold_prompts
    warm_url, warm = _generate(client, queue, model, body, warm=True)
    assert warm_url != url and warm["status"] == "draft" and warm["content_json"] == content
    model_inputs = markers(*model.prompts)
    draft_texts = markers(str(draft), str(signed), str(warm))
    assert future_markers.isdisjoint(model_inputs | draft_texts | export_texts)
