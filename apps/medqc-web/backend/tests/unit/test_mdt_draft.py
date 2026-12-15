"""九节稿只用合成事实和模型替身，校验器及取材时点使用真实实现。"""

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.mdt_material import pipeline
from app.services.mdt_material.draft import DraftError
from app.services.mdt_material.snapshot import build_snapshot
from app.services.mdt_material.sources import SourceSet

CASES = {
    case["id"]: case
    for case in json.loads(
        (
            Path(__file__).resolve().parents[5] / "docs/superpowers/mdt-v1/fixtures/counterexamples.json"
        ).read_text("utf-8")
    )["cases"]
}


def block(text="Dose 10 mg"):
    return {
        "text": text,
        "fact_ids": ["F001"],
        "block_id": "client-id",
        "verification_status": "confirmed_by_doctor",
    }


def draft():
    return {
        "title": block(),
        "summary": [block()],
        "course": [block()],
        "diagnoses": [block()],
        "issues": [{"point_index": 1, "conflict": block(), "evidence": [block()]}],
    }


@pytest.fixture
def setup(monkeypatch):
    docs = [
        {
            "document_id": "local-record",
            "document_type": "daily_course_record",
            "record_time": "2026-08-03 09:00:00",
            "content": "Dose 10 mg。查房时未诉胸闷。",
        }
    ]
    snapshot = build_snapshot(docs, {"admission_datetime": "2026-08-02 08:00:00"}, now=datetime(2026, 8, 4))
    facts = [
        {
            "fact_id": "F001",
            "document_id": "local-record",
            "quote": "Dose 10 mg",
            "text": "Dose 50 mg",
            "category": "治疗用药",
        }
    ]
    inputs = {
        "discussion_points": [{"text": "讨论病例要点", "origin": "doctor"}],
        "departments": [],
        "length": "standard",
        "scene": "internal",
        "patient_id": "secret-case-id",
    }
    sources = SourceSet({"lab": "missing", "exam": "empty", "drug_order": "empty"}, [], [], [], "syn")
    prepared = SimpleNamespace(
        warnings=[], gaps=SimpleNamespace(qc=["资料不足"], department_checklist=["未见结构化检验"])
    )
    args = dict(
        snapshot=snapshot,
        sources=sources,
        prepared=prepared,
        inputs=inputs,
        facts=facts,
        nominations={"rules": [], "anomalies": []},
        identity=object(),
        client=object(),
    )
    replies = {"draft": draft()}
    calls = []

    async def gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        assert identity == args["identity"] and client == args["client"]
        assert "secret-case-id" not in json.dumps(payload) and "local-record" not in json.dumps(payload)
        calls.append((stage, thinking, payload))
        return replies.get(stage, {})

    monkeypatch.setattr(pipeline, "call_json", gateway)
    return args, replies, calls


def run(setup):
    return asyncio.run(pipeline.generate_draft(**setup[0]))


@pytest.mark.parametrize("length", ["standard", "brief"])
def test_protected_sections_and_overflow_review(setup, length):
    args, replies, calls = setup
    args["inputs"]["length"] = length
    raw = replies["draft"]
    raw["diagnoses"] = [block(k) for k in CASES["diagnoses-13"]["input"]["diagnosis_ids"]]
    raw["issues"][0]["evidence"] = [block(k) for k in CASES["sixth-basis"]["input"]["basis_ids"]]
    raw["extra_hints"] = [block() for _ in range(5)]
    out = run(setup)
    content = out["content_json"]
    assert len(content["diagnoses"]) == 13 and len(content["extra_hints"]) == 3
    assert len(content["issues"][0]["evidence"]) == 6
    assert content["issues"][0]["evidence"][5]["verification_status"] != "verified"
    assert content["gaps"]["qc"] == ["资料不足"]
    assert calls[0][:2] == ("draft", True)
    assert all(not c[1] for c in calls[1:])
    assert "client-id" not in repr(content) and "confirmed_by_doctor" not in repr(content)
    assert len({b["block_id"] for b in content["diagnoses"]}) == 13
    assert "local-record" not in repr(content)
    json.dumps(out, allow_nan=False)


@pytest.mark.parametrize(
    "error",
    ["empty", "missing_course", "missing_question", "missing_answer", "duplicate_answer", "fake_rule"],
)
def test_incomplete_draft_fails_closed(setup, error):
    args, replies, _ = setup
    raw = replies["draft"]
    if error == "empty":
        replies["draft"] = CASES["empty-draft"]["input"]["draft"]
    if error == "missing_course":
        raw["course"] = []
    if error == "missing_question":
        raw["issues"] = []
    if error == "missing_answer":
        args["nominations"]["anomalies"] = [{"alert_id": "A01"}]
    if error == "duplicate_answer":
        raw["issues"] *= 2
    if error == "fake_rule":
        raw["rule_hints"] = [{**block(), "rule": "R01", "applicable": False, "reason": "合成"}]
    with pytest.raises(DraftError):
        run(setup)


def test_title_after_single_repair_is_verified_again(setup):
    _, replies, calls = setup
    replies["draft"]["title"] = block("Dose 5 mg")
    replies["repair"] = {
        "patches": [
            {"block_id": "b-title-1", "text": "Dose 60 mg"},
            {"block_id": "b-summary-1", "text": "额外改写"},
        ]
    }
    out = run(setup)
    title = out["content_json"]["title"]
    assert title["text"] == "Dose 60 mg" and title["verification_status"] == "number_unverified"
    assert out["content_json"]["summary"][0]["text"] == "Dose 10 mg"
    assert sum(c[0] == "repair" for c in calls) == 1
    assert out["stats_json"]["pending_count"] == 1 and "待核对" not in title["text"]


def test_compress_preserves_numbers_and_rechecks(setup):
    _, replies, calls = setup
    original = "本次病程回顾" * 12 + "Dose 10 mg"
    replies["draft"]["title"] = block(original)
    replies["compress"] = {"patches": [{"block_id": "b-title-1", "text": "Dose 5 mg"}]}
    out = run(setup)
    assert out["content_json"]["title"]["text"] == original
    assert sum(c[0] == "compress" for c in calls) == 1


def test_only_server_structured_data_and_source_labels_survive(setup):
    args, replies, _ = setup
    args["sources"].exams.append(
        {
            "record_id": "local-record",
            "exam_name": "合成检查",
            "available_at": datetime(2026, 8, 3),
            "conclusion": "检查原文",
        }
    )
    replies["draft"].update(
        exams=[{"conclusion": "模型改写"}], key_findings=[{**block(), "source": "检查报告"}]
    )
    out = run(setup)
    assert out["content_json"]["exams"][0]["conclusion"] == "检查原文"
    assert out["content_json"]["key_findings"][0]["source"] == "病程转述"
    assert "local-record" not in repr(out["content_json"])
    json.dumps(out, allow_nan=False)


def test_checklist_missing_once_then_measured_again(setup, monkeypatch):
    args, replies, calls = setup
    args["inputs"]["departments"] = ["合成科"]
    monkeypatch.setitem(pipeline.DEPT_CHECKLIST, "合成科", [("剂量", ["Dose"]), ("缺失", ["未匹配"])])
    replies["supplement"] = {"dept_focus": [{"dept": "合成科", "items": [{**block(), "check": "剂量"}]}]}
    out = run(setup)
    assert sum(c[0] == "supplement" for c in calls) == 1
    assert out["content_json"]["dept_focus"][0]["items"][0]["text"] == "Dose 10 mg"
    assert "缺失" in str(out["content_json"]["gaps"]["department_checklist"])
    assert out["stats_json"]["checklist_covered"] == 1


def test_structured_checklist_and_missing_placeholder_are_resolved(setup, monkeypatch):
    args, replies, calls = setup
    args["sources"].exams.append(
        {
            "record_id": "local-record",
            "exam_name": "超声",
            "available_at": datetime(2026, 8, 3),
            "conclusion": "合成报告原文",
        }
    )
    args["inputs"]["departments"] = ["合成科"]
    monkeypatch.setitem(pipeline.DEPT_CHECKLIST, "合成科", [("影像检查", ["超声"])])
    replies["draft"]["dept_focus"] = [
        {"dept": "合成科", "items": [{"check": "影像检查", "text": "病历未见"}]}
    ]
    replies["supplement"] = {
        "dept_focus": [
            {"dept": "合成科", "items": [{"check": "影像检查", "text": "合成报告原文", "fact_ids": ["X01"]}]}
        ]
    }
    out = run(setup)
    assert calls[1][0] == "supplement" and calls[1][2]["facts"][0]["fact_id"] == "X01"
    assert out["content_json"]["dept_focus"][0]["items"][0]["text"] == "合成报告原文"
    assert "影像检查" not in str(out["content_json"]["gaps"])


def test_repair_cannot_hide_diagnosis_or_nomination_decision(setup):
    args, replies, calls = setup
    args["nominations"] = {
        "rules": [{"rule_id": "R01", "document_ids": ["local-record"]}],
        "anomalies": [{"alert_id": "A01", "suspect_ids": ["local-record"]}],
    }
    replies["draft"].update(
        diagnoses=[{"status": "待排", "name": "合成诊断甲", "basis": "Dose 5 mg", "fact_ids": ["F001"]}],
        data_alerts=[{**block(), "alert": "A01", "is_error": True, "reason": "仅为疑似"}],
        rule_hints=[{**block(), "rule": "R01", "applicable": False, "reason": "依据不足"}],
    )
    replies["repair"] = {
        "patches": [
            {"block_id": "b-dx-1", "text": "病历未见", "fact_ids": []},
            {"block_id": "b-rule-1", "text": "病历未见", "fact_ids": []},
        ]
    }
    out = run(setup)
    content = out["content_json"]
    assert "合成诊断甲" in content["diagnoses"][0]["text"]
    assert content["rule_hints"][0]["verification_status"] != "verified"
    assert content["data_alerts"][0]["is_error"] and out["stats_json"]["unread_alerts"] == 1


def test_supplement_and_repair_use_real_privacy_boundary(setup, monkeypatch):
    from app.services.mdt_material.privacy import IdentityScope, call_json

    args, replies, _ = setup

    class Client:
        async def generate(self, prompt, **kwargs):
            assert "secret-case-id" not in prompt and "合成甲" not in prompt
            request = json.loads(prompt)
            assert kwargs["enable_thinking"] == (request["stage"] == "draft")
            return {"choices": [{"message": {"content": json.dumps(replies.get(request["stage"], {}))}}]}

    args["identity"] = IdentityScope(("SYN-I01", "secret-case-id", "SYN-V01"), ("合成甲",))
    args["client"] = Client()
    args["inputs"]["discussion_points"][0]["text"] = "姓名：合成甲，病程如何？"
    args["inputs"]["departments"] = ["合成科"]
    monkeypatch.setitem(pipeline.DEPT_CHECKLIST, "合成科", [("剂量", ["Dose"])])
    replies["draft"]["title"] = block("Dose 5 mg")
    monkeypatch.setattr(pipeline, "call_json", call_json)
    result = run(setup)
    assert set(result["model_info_json"]["stages"]) == {"draft", "supplement", "repair"}
