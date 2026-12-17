"""九节稿只用合成事实和模型替身，校验器及取材时点使用真实实现。"""

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.mdt_material import pipeline
from app.services.mdt_material.draft import DraftError
from app.services.mdt_material.review_blocks import acknowledge, recount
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


def test_empty_focus_distinguishes_missing_configuration_evidence_and_result(setup, monkeypatch):
    args, replies, calls = setup
    args["inputs"]["departments"] = ["肿瘤科", "心内科", "合成科"]
    monkeypatch.setitem(pipeline.DEPT_CHECKLIST, "合成科", [("剂量", ["Dose"])])
    replies["draft"]["dept_focus"] = [
        {"dept": "肿瘤科", "items": [{"check": "剂量", **block()}]},
        {"dept": "心内科", "items": [{"check": "心电图", "text": "病历未见"}]},
        {"dept": "合成科", "items": [{"check": "剂量", "text": "未见记录。"}]},
    ]
    out = run(setup)
    assert out["content_json"]["dept_focus"] == [
        {"dept": "肿瘤科", "items": [], "empty_reason": "专科核对清单未配置"},
        {"dept": "心内科", "items": [], "empty_reason": "未检出清单相关证据"},
        {"dept": "合成科", "items": [], "empty_reason": "清单相关证据待核对"},
    ]
    assert [call[0] for call in calls] == ["draft", "supplement"]
    assert calls[1][2]["missing"] == [{"dept": "合成科", "check": "剂量", "fact_ids": ["F001"]}]
    stats = out["stats_json"]
    assert stats["checklist_missing"] == ["合成科 · 剂量"]
    assert stats["checklist_not_found"] and all("心内科" in row for row in stats["checklist_not_found"])


@pytest.mark.parametrize(
    "selected,returned,check,result",
    [
        ("心内科", "心血管内科", "心电图", "心电图记录"),
        ("肾内科", "肾病内科", "肾功能", "肌酐记录"),
        ("药学部", "临床药学", "肝肾功能", "转氨酶记录"),
        ("重症医学科", "ICU", "意识", "意识记录"),
    ],
)
def test_checklist_alias_preserves_invited_name_and_verified_result(setup, selected, returned, check, result):
    args, replies, calls = setup
    args["inputs"]["departments"] = [selected]
    args["sources"].exams.append(
        dict(record_id="exam", exam_name="合成", available_at=datetime(2026, 8, 3), conclusion=result)
    )
    replies["draft"]["dept_focus"] = [
        {"dept": returned, "items": [{"check": check, "text": result, "fact_ids": ["X01"]}]}
    ]
    out = run(setup)
    (group,) = out["content_json"]["dept_focus"]
    assert group["dept"] == selected and "empty_reason" not in group
    (item,) = group["items"]
    assert item["text"] == result and item["verification_status"] == "verified"
    assert out["stats_json"]["checklist_covered"] == 1
    assert [call[0] for call in calls] == ["draft"]


def add_heart_fact(args, fact_id, quote):
    args["snapshot"].documents[0]["content"] += quote + "。"
    args["facts"].append({"fact_id": fact_id, "document_id": "local-record", "quote": quote})


@pytest.mark.parametrize("has_ecg", [False, True])
def test_unrelated_heart_rate_does_not_fill_ecg_in_draft_or_supplement(setup, has_ecg):
    args, replies, calls = setup
    args["inputs"]["departments"] = ["心内科"]
    add_heart_fact(args, "F002", "心率80次/分")
    if has_ecg:
        add_heart_fact(args, "F003", "心电图窦性心律")
    wrong = {"check": "心电图", "text": "心率80次/分", "fact_ids": ["F002"]}
    replies["draft"]["dept_focus"] = [{"dept": "心血管内科", "items": [wrong]}]
    replies["supplement"] = {"dept_focus": replies["draft"]["dept_focus"]}
    out = run(setup)
    content, stats = out["content_json"], out["stats_json"]
    (group,) = content["dept_focus"]
    assert group["items"] == [] and stats["checklist_covered"] == 0
    gap = "心内科 · 心电图（病历未见）"
    if has_ecg:
        assert [call[0] for call in calls] == ["draft", "supplement"]
        assert stats["checklist_missing"] == ["心内科 · 心电图"]
        assert group["empty_reason"] == "清单相关证据待核对"
        assert gap not in content["gaps"]["department_checklist"]
    else:
        assert [call[0] for call in calls] == ["draft"]
        assert stats["checklist_missing"] == []
        assert group["empty_reason"] == "未检出清单相关证据"
        assert gap in content["gaps"]["department_checklist"]


@pytest.mark.parametrize("refs", [["F002"], ["F002", "F003"], ["F003"]])
def test_focus_repair_cannot_use_another_checks_evidence(setup, refs):
    args, replies, calls = setup
    args["inputs"]["departments"] = ["心内科"]
    add_heart_fact(args, "F002", "心率80次/分")
    add_heart_fact(args, "F003", "心电图窦性心律")
    original = {"check": "心电图", "text": "心电图心率98次/分", "fact_ids": ["F003"]}
    replies["draft"]["dept_focus"] = [{"dept": "心血管内科", "items": [original]}]
    text = "心率80次/分" if "F002" in refs else "心电图窦性心律"
    replies["repair"] = {"patches": [{"block_id": "b-df-1-1", "text": text, "fact_ids": refs}]}
    out = run(setup)
    assert [call[0] for call in calls] == ["draft", "repair"]
    (item,) = out["content_json"]["dept_focus"][0]["items"]
    assert item["fact_ids"] == ["F003"]
    if "F002" in refs:
        assert item["text"] == original["text"]
        assert item["verification_issues"] and out["stats_json"]["pending_count"] == 1
    else:
        assert item["text"] == text and item["verification_status"] == "verified"


@pytest.mark.parametrize(
    ("val", "category", "expected_filled"),
    [
        ("PCT 0.3 ng/mL", "检验", False),
        ("HCT 45%", "检验", False),
        ("胸部疼痛", "症状体征", False),
        ("胸部疼痛", "检查", False),
        ("双肺呼吸音清", "症状体征", False),
        ("双肺呼吸音清", "检查", False),
        ("腹部CT未见异常", "检查", False),
        ("胸部CT未见异常", "症状体征", False),
        ("胸部CT未见异常", "检查", True),
    ],
)
def test_chest_imaging_checklist_rejects_pct_and_hct_substrings(setup, val, category, expected_filled):
    args, replies, _ = setup
    args["inputs"]["departments"] = ["呼吸内科"]
    args["snapshot"].documents[0]["content"] += val + "。"
    args["facts"].append({"fact_id": "F002", "document_id": "local-record", "quote": val, "category": category})
    replies["draft"]["dept_focus"] = [
        {"dept": "呼吸内科", "items": [{"check": "胸部影像", "text": val, "fact_ids": ["F002"]}]}
    ]
    out = run(setup)
    items = out["content_json"]["dept_focus"][0]["items"]
    if expected_filled:
        assert len(items) == 1 and items[0]["verification_status"] == "verified"
    else:
        assert items == [] and out["stats_json"]["checklist_covered"] == 0


@pytest.mark.parametrize(
    ("val", "expected_filled"),
    [
        ("颈部超声示淋巴结肿大", False),
        ("胸部CT提示纵隔淋巴结肿大", False),
        ("腹部CT提示腹腔淋巴结肿大", True),
    ],
)
def test_abdominal_imaging_checklist_rejects_other_anatomical_sites(setup, val, expected_filled):
    args, replies, _ = setup
    args["inputs"]["departments"] = ["普外科"]
    args["snapshot"].documents[0]["content"] += val + "。"
    args["facts"].append({"fact_id": "F002", "document_id": "local-record", "quote": val, "category": "检查"})
    replies["draft"]["dept_focus"] = [
        {"dept": "普外科", "items": [{"check": "腹部影像", "text": val, "fact_ids": ["F002"]}]}
    ]
    out = run(setup)
    items = out["content_json"]["dept_focus"][0]["items"]
    if expected_filled:
        assert len(items) == 1 and items[0]["verification_status"] == "verified"
    else:
        assert items == [] and out["stats_json"]["checklist_covered"] == 0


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
    assert recount(content, out["stats_json"]) == out["stats_json"]
    assert recount(acknowledge(content, "A01"), out["stats_json"]) == {
        **out["stats_json"],
        "unread_alerts": 0,
    }


@pytest.mark.parametrize("compress", [True, False])
def test_patch_protection_uses_sections_even_when_ids_change(setup, compress):
    content = run(setup)["content_json"]
    protected = ["diagnoses", "data_alerts", "rule_hints"]
    for section in protected:
        content[section] = [{"block_id": section, "text": "保留结论，原始依据", "fact_ids": ["F001"]}]
    content["summary"] = [{"block_id": "b-dx-1", "text": "原始摘要，依据"}]
    selected = [*protected, "b-dx-1"]
    response = {"patches": [{"block_id": key, "text": "改写", "fact_ids": []} for key in selected]}
    pipeline._patches(content, response, selected, compress=compress)
    for section in protected:
        assert content[section][0]["text"] == "保留结论，原始依据"
        assert content[section][0]["fact_ids"] == ["F001"]
    assert content["summary"][0]["text"] == "改写"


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


def test_p1_embedded_date_consult_aggregation_dx_dedupe_and_rule_punctuation():
    """回归 P1-1：嵌入检验日期、会诊聚合防拆篇/防漏/修日期/去医师名、诊断去重与拼接标点。"""
    from datetime import date as dt_date
    from app.services.mdt_material.draft import assemble
    from app.services.mdt_material.extraction import _resolve_fact_date

    # 1. 嵌入检验日期优先于文书提交日期，同句前文日期可传递至同句拆分检验段
    content = "2026-05-31 全血乳酸测定:Lac 11.70mmol/L,血气分析(ICU专用):pH 7.20。"
    q1 = "2026-05-31 全血乳酸测定:Lac 11.70mmol/L"
    q2 = "血气分析(ICU专用):pH 7.20"
    assert _resolve_fact_date(dt_date(2026, 6, 1), content, 0, q1, "检验", dt_date(2026, 5, 31)) == "2026-05-31"
    assert (
        _resolve_fact_date(dt_date(2026, 6, 1), content, content.index(q2), q2, "检验", dt_date(2026, 5, 31))
        == "2026-05-31"
    )
    # 未来日期不得覆盖文书日期
    assert (
        _resolve_fact_date(dt_date(2026, 6, 1), "2026-06-05 复查", 0, "2026-06-05 复查", "检验", dt_date(2026, 5, 31))
        == "2026-06-01"
    )

    # 2. 诊断去重 + 会诊按 document_id 聚合防漏 + 修正日期漂移 + 剥离医师姓名 + 拼接标点去“。，”
    facts = [
        {"fact_id": "F001", "document_id": "D1", "date": "2026-05-31", "category": "诊断", "quote": "右侧肱骨外科颈骨折"},
        {"fact_id": "F002", "document_id": "D2", "date": "2026-06-01", "category": "诊断", "quote": "右侧肱骨外科颈骨折"},
        {"fact_id": "F003", "document_id": "C_ORTHO", "date": "2026-05-31", "category": "会诊意见", "quote": "骨科会诊：暂保守治疗"},
        {"fact_id": "F004", "document_id": "C_ORTHO", "date": "2026-05-31", "category": "会诊意见", "quote": "予以悬吊固定"},
        {"fact_id": "F005", "document_id": "C_TCM", "date": "2026-06-01", "category": "会诊意见", "quote": "中医会诊：王某副主任医师指示予以中药汤剂"},
        {"fact_id": "F006", "document_id": "C_NEURO", "date": "2026-06-02", "category": "会诊意见", "quote": "神经内科会诊：加用多巴丝肼片"},
    ]
    raw = {
        "title": {"text": "高龄多发骨折病例", "fact_ids": ["F001"]},
        "summary": [{"text": "病情概要", "fact_ids": ["F001"]}],
        "course": [{"date": "2026-05-31", "event": "入院。", "result": "生命体征平稳", "fact_ids": ["F001"]}],
        "diagnoses": [
            {"text": "右侧肱骨外科颈骨折", "fact_ids": ["F001"]},
            {"text": "1.右侧肱骨外科颈骨折", "fact_ids": ["F002"]},
        ],
        "prior_consults": [
            {"date": "2026-05-31", "dept": "骨科", "advice": "暂保守治疗", "fact_ids": ["F003"]},
            {"date": "2026-05-31", "dept": "骨科", "advice": "予以悬吊固定", "fact_ids": ["F004"]},
            {"date": "2026-06-02", "dept": "中医科", "advice": "王某副主任医师指示予以中药汤剂", "fact_ids": ["F005"]},
        ],
        "issues": [
            {
                "point_index": 1,
                "conflict": {"text": "肺部病灶待查", "fact_ids": ["F001"]},
                "evidence": [{"text": "证据1", "fact_ids": ["F001"]}],
            }
        ],
        "rule_hints": [
            {
                "rule": "R01",
                "applicable": True,
                "text": "需核对出血风险与抗凝获益。",
                "reason": "规则涉及抗凝与出血。",
                "fact_ids": ["F001"],
            }
        ],
        "data_alerts": [],
    }
    assembled = assemble(
        raw,
        {"discussion_points": [{"text": "讨论问题"}], "departments": []},
        {"anomalies": [], "rules": [{"rule_id": "R01"}]},
        {},
        facts,
    )
    assert len(assembled["diagnoses"]) == 1
    assert assembled["diagnoses"][0]["fact_ids"] == ["F001", "F002"]
    assert "。，" not in assembled["rule_hints"][0]["text"]
    assert "。，" not in assembled["course"][0]["text"]
    # 骨科两段已聚为 1 条、中医日期纠正为 2026-06-01 且剥离“王某”、遗漏的 06-02 神经内科会诊已补齐
    assert len(assembled["prior_consults"]) == 3
    pcs = [c["text"] for c in assembled["prior_consults"]]
    assert pcs[0].startswith("2026-05-31") and "骨科" in pcs[0]
    assert pcs[1].startswith("2026-06-01") and "王某" not in pcs[1] and "副主任医师" in pcs[1]
    assert pcs[2].startswith("2026-06-02") and "神经内科" in pcs[2]

    # 3. 精确 staff_names 透传脱敏（支持复姓 4 字、少数民族及无职称写法）
    raw2 = {
        **raw,
        "summary": [{"text": "经欧阳明珠副主任医师及阿依古丽查房评估后病情平稳。", "fact_ids": ["F001"]}],
        "prior_consults": [
            {"date": "2026-06-01", "dept": "中医科", "advice": "请阿依古丽会诊，欧阳明珠指示予中药调理", "fact_ids": ["F005"]},
        ],
    }
    assembled2 = assemble(
        raw2,
        {"discussion_points": [{"text": "讨论问题"}], "departments": []},
        {"anomalies": [], "rules": [{"rule_id": "R01"}]},
        {},
        facts,
        staff_names=("欧阳明珠", "阿依古丽"),
    )
    assert "欧阳明珠" not in assembled2["summary"][0]["text"] and "副主任医师" in assembled2["summary"][0]["text"]
    assert "阿依古丽" not in assembled2["summary"][0]["text"]
    assert "欧阳明珠" not in assembled2["prior_consults"][0]["text"] and "阿依古丽" not in assembled2["prior_consults"][0]["text"]


def test_dedupe_diagnoses_drops_degenerate_fragments_and_compound_duplicates():
    from app.services.mdt_material.draft import _dedupe_diagnoses, _is_degenerate_fragment

    assert _is_degenerate_fragment("以") is True
    assert _is_degenerate_fragment("遂以") is True
    assert _is_degenerate_fragment("2025-07-06尿常规亚硝酸盐为") is True
    assert _is_degenerate_fragment("社区获得性肺炎") is False

    items = [
        {"block_id": "b-dx-1", "text": "社区获得性肺炎 非重症", "inferred": False, "fact_ids": ["F01"]},
        {"block_id": "b-dx-2", "text": "胸腔积液", "inferred": False, "fact_ids": ["F02"]},
        {"block_id": "b-dx-3", "text": "慢性浅表性胃炎；胃底息肉；十二指肠球炎", "inferred": False, "fact_ids": ["F03"]},
    ]
    facts = [
        {"fact_id": "F04", "category": "诊断", "quote": "以"},
        {"fact_id": "F05", "category": "诊断", "quote": "2.社区获得性肺炎 非重症;3.胸腔积液"},
        {"fact_id": "F06", "category": "诊断", "quote": "4.慢性浅表性胃炎;5.胃底息肉;6.十二指肠球炎"},
        {"fact_id": "F07", "category": "诊断", "quote": "高尿酸血症"},
        {"fact_id": "F08", "category": "诊断", "quote": "遂以"},
    ]
    out = _dedupe_diagnoses(items, facts)
    texts = [x["text"] for x in out]
    assert "以" not in texts and "遂以" not in texts
    assert len(out) == 4
    assert texts[-1] == "高尿酸血症"

    # Codex P1-2 反例：已有“高血压病”，原始复合诊断“高血压病；糖尿病”绝不能整条被吞，必须保留未覆盖的“糖尿病”及原引用
    out_compound = _dedupe_diagnoses(
        [{"block_id": "b-dx-1", "text": "高血压病", "inferred": False, "fact_ids": ["F01"]}],
        [{"fact_id": "F02", "category": "诊断", "quote": "高血压病；糖尿病"}],
    )
    assert [x["text"] for x in out_compound] == ["高血压病", "糖尿病"]
    assert out_compound[1]["fact_ids"] == ["F02"]


def test_issues_normalizes_string_index_and_merges_split_single_point():
    from app.services.mdt_material.draft import DraftError, _issues

    inputs1 = {"discussion_points": [{"text": "评估术后感染控制与辅助化疗时机"}], "departments": ["呼吸内科", "感染科"]}
    # 1. 字符串编号 "Q01" / "1" 正常归一为 int 1
    out_q = _issues(
        {"issues": [{"point_index": "Q01", "conflict": block("核心争议"), "evidence": [block("证据A")], "ask_departments": ["呼吸内科"]}]},
        inputs1,
    )
    assert len(out_q) == 1 and out_q[0]["point_index"] == 1

    # 2. 单议题被模型拆成 2 条 issues（point_index=1,2）且各自带有效证据时安全归并，完整保留证据与科室
    out_merged = _issues(
        {
            "issues": [
                {"point_index": 1, "conflict": block("术后感染控制争议"), "evidence": [block("证据1")], "ask_departments": ["感染科"]},
                {"point_index": 2, "conflict": block("辅助化疗时机争议"), "evidence": [block("证据2")], "ask_departments": ["呼吸内科"]},
            ]
        },
        inputs1,
    )
    assert len(out_merged) == 1
    assert out_merged[0]["point_index"] == 1
    assert "术后感染控制争议" in out_merged[0]["conflict"]["text"]
    assert "辅助化疗时机争议" in out_merged[0]["conflict"]["text"]
    assert len(out_merged[0]["evidence"]) == 2
    assert out_merged[0]["ask_departments"] == ["呼吸内科", "感染科"]

    # 3. Codex P1-1 反例：任一拆分子项 conflict 缺少 fact_ids 时严禁归并共享其他子项引用，必须失败关闭
    with pytest.raises(DraftError, match="discussion_mismatch"):
        _issues(
            {
                "issues": [
                    {"point_index": 1, "conflict": {"text": "高血压病", "fact_ids": ["F01"]}, "evidence": [block("证据1")]},
                    {"point_index": 2, "conflict": {"text": "另一项无依据", "fact_ids": []}, "evidence": [block("证据2")]},
                ]
            },
            inputs1,
        )

    # 4. 空 issues 或多议题缺失编号仍严格抛出 discussion_mismatch
    with pytest.raises(DraftError, match="discussion_mismatch"):
        _issues({"issues": []}, inputs1)
    inputs2 = {"discussion_points": [{"text": "议题1"}, {"text": "议题2"}], "departments": []}
    with pytest.raises(DraftError, match="discussion_mismatch"):
        _issues({"issues": [{"point_index": 1, "conflict": block(), "evidence": [block()]}]}, inputs2)
