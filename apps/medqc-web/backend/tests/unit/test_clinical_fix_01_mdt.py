"""MEDQC-CLINICAL-GEN-FIX-01 专项 C（MDT 讨论材料）永久回归测试。

严格使用合成数据，覆盖 C1–C4 全部根因与正反对照：
- C1：非敏感结构化 DraftError 诊断、call_json 栅栏剥离与解析错误枚举、worker/jobs 失败诊断脱敏落盘；
- C2：模型输出合同兼容（data_alerts/rule_hints 杂项字符串与可选 reason、null 空数组、card_id 字符串简写），不放松核心证据与章节完备性；
- C3：长病历 S5 labs/facts/nominations 确定性压缩（原始附录 100% 保留）与 S4 多段输出上限防截断；
- C4：手术出院后归档修订可见性、临床事件日与修改日解耦防偏移、会诊科室解析/防截断/防查房误归、缺停嘱时间客观状态、诊断编号清洗与去重及术后阶段过滤。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import case_material_snapshot as material
from app.services.mdt_material import clues, draft, extraction, jobs, pipeline, privacy, rules, sources, worker
from app.services.mdt_material.draft import DraftError, assemble
from app.services.mdt_material.export import ExportOptions, ReviewedMaterial, build_export_view
from app.services.mdt_material.snapshot import build_snapshot
from app.services.mdt_material.sources import SourceSet
from app.services.mdt_material.structured_projection import (
    build_lab_trend_cards,
    build_prior_consult_cards,
    dx_semantic_key,
    extract_consultation_department,
    is_noise_or_differential_diagnosis,
)

TZ = timezone(timedelta(hours=8))
CASE = dict(institute_id="SYN-I01", patient_id="SYN-P01", visit_id="MDT-FIX01")
SCOPE = privacy.IdentityScope(("SYN-I01", "SYN-P01", "MDT-FIX01"), ("合成甲", "13800138000"), "bind-syn")


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=TZ)


def _block(text: str = "合成句块", refs: list[str] | None = None) -> dict:
    return {"text": text, "fact_ids": refs if refs is not None else ["F001"], "inferred": False}


def _base_setup():
    docs = [
        {
            "document_id": "DOC-1",
            "document_type": "daily_course_record",
            "record_time": "2026-08-03 09:00:00",
            "content": "患者因胸闷入院，既往高血压病史，查房平稳。",
        }
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-08-02 08:00:00"}, now=datetime(2026, 8, 4))
    facts = [
        {
            "fact_id": "F001",
            "document_id": "DOC-1",
            "date": "2026-08-03",
            "quote": "患者因胸闷入院",
            "category": "病史",
        }
    ]
    src = SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, [], [], [], "syn")
    prepared = SimpleNamespace(
        department="内科",
        warnings=[],
        gaps=SimpleNamespace(qc=[], department_checklist=[]),
    )
    inputs = {
        "discussion_points": [{"text": "讨论核心问题", "origin": "doctor"}],
        "departments": ["呼吸内科"],
        "length": "standard",
        "scene": "internal",
    }
    return snap, src, prepared, inputs, facts


# ==================== C1：非敏感结构化诊断与网关解析 ====================


def test_c1_draft_error_carries_non_sensitive_diagnostic_metadata():
    err = DraftError(
        "nomination_mismatch",
        stage="S5",
        field_path="rule_hints",
        missing_fields=["R05", "R06"],
        expected_count=3,
        actual_count=1,
    )
    assert str(err) == "nomination_mismatch"
    diag = err.diagnostic(
        attempt=1,
        finish_reason="stop",
        token_stats={"calls": 1, "prompt_tokens": 20400, "completion_tokens": 4100, "secret": "SYN-LEAK"},
    )
    assert diag == {
        "stage": "S5",
        "attempt": 1,
        "error_code": "nomination_mismatch",
        "field_path": "rule_hints",
        "missing_fields": ["R05", "R06"],
        "expected_count": 3,
        "actual_count": 1,
        "finish_reason": "stop",
        "token_stats": {"calls": 1, "prompt_tokens": 20400, "completion_tokens": 4100},
    }
    assert "SYN-LEAK" not in json.dumps(diag, ensure_ascii=False)


def test_c1_pipeline_records_draft_diagnostics_and_retry_hint(monkeypatch):
    snap, src, prepared, inputs, facts = _base_setup()
    seen_instructions: list[str] = []

    async def flaky_gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        seen_instructions.append(payload["instructions"])
        if stats is not None:
            st = stats.setdefault("stages", {}).setdefault("draft", {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0})
            st["calls"] += 1
            st["prompt_tokens"] += 1000
            st["completion_tokens"] += 300
            st["last_finish_reason"] = "stop"
        if len(seen_instructions) == 1:
            return {"title": _block(), "summary": [_block()], "course": [], "issues": [{"point_index": 1, "conflict": _block(), "evidence": [_block()]}]}
        return {
            "title": _block(),
            "summary": [_block()],
            "course": [_block()],
            "issues": [{"point_index": 1, "conflict": _block(), "evidence": [_block()]}],
        }

    monkeypatch.setattr(pipeline, "call_json", flaky_gateway)
    stats: dict = {}
    out = asyncio.run(
        pipeline.generate_draft(
            snapshot=snap,
            sources=src,
            prepared=prepared,
            inputs=inputs,
            facts=facts,
            nominations={"rules": [], "anomalies": []},
            identity=object(),
            client=object(),
            stats=stats,
        )
    )
    assert len(seen_instructions) == 2
    assert "course" in seen_instructions[1] and "missing_key_section" in seen_instructions[1]
    diags = out["model_info_json"]["draft_diagnostics"]
    assert len(diags) == 1
    assert diags[0]["stage"] == "S5"
    assert diags[0]["attempt"] == 1
    assert diags[0]["error_code"] == "missing_key_section"
    assert diags[0]["field_path"] == "course"
    assert diags[0]["finish_reason"] == "stop"


@pytest.mark.asyncio
async def test_c1_call_json_unwraps_markdown_fence_and_records_parse_error_without_leak():
    class _Client:
        model = "qwen3.8-flash"

        def __init__(self, content: str, finish: str = "stop"):
            self._content = content
            self._finish = finish

        async def generate(self, prompt, **options):
            return {
                "choices": [{"finish_reason": self._finish, "message": {"content": self._content}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 45},
            }

    stats_ok: dict = {}
    res = await privacy.call_json("draft", {"k": "v"}, SCOPE, client=_Client('```json\n{"ok": true}\n```'), stats=stats_ok)
    assert res == {"ok": True}
    assert stats_ok["stages"]["draft"]["last_finish_reason"] == "stop"

    stats_dup: dict = {}
    with pytest.raises(privacy.ModelFailure):
        await privacy.call_json("draft", {"k": "v"}, SCOPE, client=_Client('{"a": 1, "a": 2}'), stats=stats_dup)
    assert stats_dup["stages"]["draft"]["last_parse_error"] == "duplicate_json_key"
    assert "合成甲" not in json.dumps(stats_dup, ensure_ascii=False)


def test_c1_worker_safe_failure_diagnostic_whitelists_non_sensitive_fields():
    err = DraftError("invalid_section", field_path="data_alerts", actual_count=3)
    info = {
        "model": "qwen3.8-flash",
        "stages": {
            "draft": {
                "calls": 2,
                "prompt_tokens": 50000,
                "completion_tokens": 4200,
                "last_finish_reason": "stop",
                "raw_reply_forbidden": "患者姓名合成甲原文",
            }
        },
        "draft_diagnostics": [err.diagnostic(attempt=1, finish_reason="stop")],
        "secret_blob": "SYN-SECRET-CLINICAL-TEXT",
    }
    safe = worker._safe_failure_diagnostic("invalid_draft", info, err)
    assert safe is not None
    serialized = json.dumps(safe, ensure_ascii=False)
    assert safe["error_code"] == "invalid_draft"
    assert safe["draft_diagnostics"][0]["field_path"] == "data_alerts"
    assert safe["stages"]["draft"]["last_finish_reason"] == "stop"
    assert "SYN-SECRET-CLINICAL-TEXT" not in serialized
    assert "合成甲" not in serialized


# ==================== C2：输出合同适配与核心完备性守卫 ====================


def test_c2_tolerates_case_a_nomination_noise_and_optional_contract_variants():
    _, _, _, inputs, facts = _base_setup()
    kf_map = {
        "LT01": {"card_id": "LT01", "kind": "lab_trend", "text": "2026-08-03 WBC 12.5×10^9/L", "fact_ids": ["L01"]},
        "XT01": {"card_id": "XT01", "kind": "exam_report", "text": "2026-08-03 CT：结节", "fact_ids": ["X01"]},
    }
    raw = {
        "title": {"text": "合成病例核心概况", "fact_ids": "F001"},
        "summary": [_block("合成摘要")],
        "course": [_block("2026-08-03 入院评估")],
        "key_findings": ["LT01", "XT01"],  # card_id 字符串简写
        "extra_hints": None,  # 可选空数组为 null
        "prior_consults": None,
        "dept_focus": None,
        "issues": [
            {
                "point_index": "1",
                "conflict": _block("核心分歧"),
                "evidence": ["XT01"],  # card_id 字符串简写
                "ask_departments": "呼吸内科",  # 单字符串科室
            }
        ],
        # 复现 Case-A 实证形态：尾部混入裸字符串 + A02/R03 省略重复 reason 仅给 text + 使用 alert_id/rule_id 键名
        "data_alerts": [
            {"alert": "A01", "is_error": True, "text": "数值矛盾待核", "reason": "两处不一致", "fact_ids": ["F001"]},
            {"alert_id": "A02", "is_error": False, "text": "结合病程系真实病情变化", "fact_ids": ["F001"]},
            "尾部多余注释字符串",
        ],
        "rule_hints": [
            {"rule_id": "R03", "applicable": True, "text": "抗凝期间需监测血红蛋白变化", "fact_ids": ["F001"]},
            "尾部多余注释字符串",
        ],
    }
    nominations = {
        "anomalies": [{"alert_id": "A01"}, {"alert_id": "A02"}],
        "rules": [{"rule_id": "R03"}],
    }
    assembled = assemble(
        raw,
        inputs,
        nominations,
        {"呼吸内科": ["胸部影像"]},
        facts,
        key_finding_cards=kf_map,
    )
    assert assembled["title"]["fact_ids"] == ["F001"]
    assert len(assembled["key_findings"]) == 2
    assert assembled["issues"][0]["ask_departments"] == ["呼吸内科"]
    assert assembled["issues"][0]["evidence"][0]["fact_ids"] == ["X01"]
    assert [a["alert"] for a in assembled["data_alerts"]] == ["A01", "A02"]
    assert [r["rule"] for r in assembled["rule_hints"]] == ["R03"]


def test_c2_still_fails_closed_on_missing_core_sections_or_missing_nomination():
    _, _, _, inputs, facts = _base_setup()
    # 缺失必备提名应答仍严格抛出 DraftError（不伪造成稿）
    raw_missing_nom = {
        "title": _block(),
        "summary": [_block()],
        "course": [_block()],
        "issues": [{"point_index": 1, "conflict": _block(), "evidence": [_block()]}],
        "data_alerts": [],
    }
    with pytest.raises(DraftError) as exc_info:
        assemble(raw_missing_nom, inputs, {"anomalies": [{"alert_id": "A01"}], "rules": []}, {}, facts)
    assert exc_info.value.code == "nomination_mismatch"
    assert exc_info.value.field_path == "data_alerts"
    assert exc_info.value.missing_fields == ["A01"]

    # 缺失核心病程仍严格抛出 DraftError
    raw_no_course = {
        "title": _block(),
        "summary": [_block()],
        "course": [],
        "issues": [{"point_index": 1, "conflict": _block(), "evidence": [_block()]}],
    }
    with pytest.raises(DraftError) as exc_course:
        assemble(raw_no_course, inputs, {"anomalies": [], "rules": []}, {}, facts)
    assert exc_course.value.code == "missing_key_section"
    assert exc_course.value.field_path == "course"


# ==================== C3：长病历 Token 膨胀治理 ====================


def test_c3_long_record_s5_compaction_reduces_payload_while_preserving_full_appendix(monkeypatch):
    docs = [
        {
            "document_id": f"D{day}",
            "document_type": "daily_course_record",
            "record_time": f"2026-07-{day:02d} 09:00:00",
            "content": f"2026-07-{day:02d} 查房：持续抗感染治疗，诊断合成重症肺炎。",
        }
        for day in range(1, 16)
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-07-01 08:00:00"}, now=datetime(2026, 7, 20))
    # 构造 560 条结构化检验（覆盖 70 个项目 × 8 天）
    labs = []
    for day in range(1, 9):
        for metric_idx in range(70):
            is_abn = metric_idx < 25
            labs.append(
                {
                    "record_id": f"LR-{day}-{metric_idx}",
                    "source_table": "labtest_item_report",
                    "item_code": f"M{metric_idx:02d}",
                    "item_name": f"合成指标{metric_idx:02d}",
                    "specimen": "血清",
                    "value": str(100 + day if is_abn else 10),
                    "unit": "U/L",
                    "reference_range": "0-50",
                    "abnormal_indicator": "H" if is_abn else "",
                    "report_time": _dt(f"2026-07-{day:02d}T08:00:00"),
                    "available_at": _dt(f"2026-07-{day:02d}T08:00:00"),
                }
            )
    src = SourceSet({"lab": "available", "exam": "empty", "drug_order": "empty"}, labs, [], [], "syn")
    # 构造 320 条重复诊断/病史事实 + 独立事件
    facts = []
    fid_counter = 1
    for day in range(1, 16):
        for q in (
            "合成重症肺炎",
            "2型糖尿病",
            "高血压病3级",
            "既往高血压病史10年",
            "持续抗感染治疗",
            f"第{day}日查房无新发皮疹",
        ):
            cat = "诊断" if q in {"合成重症肺炎", "2型糖尿病", "高血压病3级"} else "病史" if "既往" in q else "治疗用药"
            facts.append(
                {
                    "fact_id": f"F{fid_counter:03d}",
                    "document_id": f"D{day}",
                    "date": f"2026-07-{day:02d}",
                    "quote": q,
                    "category": cat,
                }
            )
            fid_counter += 1
    # 扩充重复诊断达到阈值 (>250)
    for day in range(1, 16):
        for extra_i in range(16):
            facts.append(
                {
                    "fact_id": f"F{fid_counter:03d}",
                    "document_id": f"D{day}",
                    "date": f"2026-07-{day:02d}",
                    "quote": f"合并基础诊断{extra_i:02d}",
                    "category": "诊断",
                }
            )
            fid_counter += 1

    captured_payload: dict = {}

    async def capture_gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        captured_payload.update(payload)
        return {
            "title": _block("合成重症肺炎管理", ["F001"]),
            "summary": [_block("患者因合成重症肺炎住院治疗。", ["F001"])],
            "course": [_block("2026-07-01 持续抗感染治疗。", ["F005"])],
            "key_findings": [{"card_id": "LT01"}],
            "issues": [{"point_index": 1, "conflict": _block("抗感染疗程评估", ["F001"]), "evidence": [{"card_id": "LT01"}]}],
            "rule_hints": [{"rule": "R03", "applicable": False, "text": "未见明显活动性出血", "fact_ids": ["F001"]}],
        }

    monkeypatch.setattr(pipeline, "call_json", capture_gateway)
    prepared = SimpleNamespace(department="重症医学科", warnings=[], gaps=SimpleNamespace(qc=[], department_checklist=[]))
    inputs = {"discussion_points": [{"text": "讨论抗感染方案", "origin": "doctor"}], "departments": [], "length": "standard", "scene": "internal"}
    nominations = {
        "rules": [{"rule_id": "R03", "name": "抗凝与出血", "document_ids": [f"D{d}" for d in range(1, 16)], "text": "待核"}],
        "anomalies": [],
    }
    out = asyncio.run(
        pipeline.generate_draft(
            snapshot=snap,
            sources=src,
            prepared=prepared,
            inputs=inputs,
            facts=facts,
            nominations=nominations,
            identity=object(),
            client=object(),
        )
    )
    # 1. 送模 labs 和 facts 均大幅压缩
    assert len(captured_payload["labs"]) < len(labs) * 0.25
    assert len(captured_payload["facts"]) < len(facts) * 0.5
    # 2. nominations.document_refs 有界（<= 16），不再塞入数百条 F 编号
    assert len(captured_payload["nominations"]["rules"][0]["document_refs"]) <= 16
    # 3. 第五部分原始临床资料与证据库 100% 保留全量记录（不丢任何检验或事实）
    assert len(out["content_json"]["labs"]) == len(labs)
    assert len(out["evidence_json"]["facts"]) == len(facts)


@pytest.mark.asyncio
async def test_c3_s4_multi_segment_batch_uses_3600_token_floor():
    seen_max_tokens: list[int] = []

    class _ExtractClient:
        model = "qwen3.8-flash"

        async def generate(self, prompt, **options):
            seen_max_tokens.append(options["max_completion_tokens"])
            body = json.loads(prompt)
            segs = [
                {"segment_id": s["segment_id"], "facts": [{"category": "病情变化", "quote": s["content"][:8]}]}
                for s in body["segments"]
            ]
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"segments": segs}, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 50},
            }

    docs = [
        {"document_id": f"D{i}", "document_type": "daily_course_record", "record_time": f"2026-08-0{i} 09:00:00", "content": f"第{i}日查房平稳。" * 30}
        for i in range(2, 5)
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-08-01 08:00:00"}, now=datetime(2026, 8, 10))
    extraction.FACT_CACHE = extraction.MemoryCache(capacity=100, ttl=60)
    await extraction.extract_facts(snap, identity=SCOPE, client=_ExtractClient())
    assert seen_max_tokens and seen_max_tokens[0] >= 3600


# ==================== C4：确定性资料投影 5 项修复 ====================


def test_c4_1_post_discharge_archived_surgery_and_submit_time_postsurg_retained_without_leaking_late_edits():
    reg = {"admission_datetime": "2025-08-06 08:00:00", "discharge_datetime": "2025-08-20 10:00:00"}
    cutoff = _dt("2025-08-19T20:00:00")
    docs = [
        # 1. 截点前已提交的手术记录，1个月后因病案归档更新 last_modified_datetime -> 必须保留且过滤晚补诊断
        {
            "document_id": "SURG-1",
            "document_type": "surgery_record",
            "title": "手术记录",
            "record_time": "2025-08-15 12:18:35",
            "submit_datetime": "2025-08-15 12:18:35",
            "last_modified_datetime": "2025-09-18 19:14:55",
            "content": "行胸腔镜右肺上叶切除术，术中冰冻提示腺癌。\n补充诊断（2025-08-21 09:00:00）：未来补录禁止泄露",
        },
        # 2. 术后首次病程记录缺独立 record_time（视图按 submit_time 回填）-> 非锚点允许按提交时间纳入
        {
            "document_id": "POST-1",
            "document_type": "postsurg_firstcourse_record",
            "title": "术后首次病程记录",
            "record_time": "2025-08-15 13:17:29",
            "record_time_source": "source_submit_time",
            "submit_datetime": "2025-08-15 13:17:29",
            "last_modified_datetime": "2025-08-15 13:17:29",
            "content": "术后诊断：右肺上叶腺癌。",
        },
        # 3. 负对照：住院期间在截点后被修改的普通病程 -> 仍严格排除，绝不带入未来内容
        {
            "document_id": "LATE-NOTE",
            "document_type": "daily_course_record",
            "record_time": "2025-08-18 10:00:00",
            "submit_datetime": "2025-08-20 09:00:00",
            "last_modified_datetime": "2025-08-20 09:00:00",
            "content": "截点后提交病程，禁止泄露",
        },
        # 4. 负对照：回放锚点会诊记录若 record_time_source=source_submit_time -> 仍禁止作锚点
        {
            "document_id": "FAKE-ANCHOR",
            "document_type": "consultation_record",
            "record_time": "2025-08-16 10:00:00",
            "record_time_source": "source_submit_time",
            "submit_datetime": "2025-08-16 10:00:00",
            "content": "会诊意见：合成内容",
        },
    ]
    snap = build_snapshot(docs, reg, now=_dt("2025-09-25T10:00:00"), mode="replay", anchor_type="manual", cutoff_time=cutoff)
    doc_ids = [d["document_id"] for d in snap.documents]
    assert "SURG-1" in doc_ids
    assert "POST-1" in doc_ids
    assert "LATE-NOTE" not in doc_ids
    assert not snap.anchors
    surg_doc = next(d for d in snap.documents if d["document_id"] == "SURG-1")
    assert surg_doc["dt"].strftime("%Y-%m-%d") == "2025-08-15"
    assert "未来补录禁止泄露" not in surg_doc["content"]
    appendix = draft.raw_clinical_appendix(SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, [], [], [], "syn"), snap)
    assert len(appendix["surgeries"]) == 2


def test_c4_2_clinical_event_date_not_shifted_by_later_modification_while_cutoff_gate_stays_strict():
    reg = {"admission_datetime": "2025-08-06 08:00:00", "discharge_datetime": "2025-08-20 10:00:00"}
    docs = [
        {
            "document_id": "CONS-CARDIO",
            "document_type": "consultation_record",
            "record_time": "2025-08-08 15:46:48",
            "submit_datetime": "2025-08-08 15:46:48",
            "last_modified_datetime": "2025-08-13 08:56:51",
            "content": "请心血管内科张某副主任医师会诊查房:结合动态心电图，目前暂无需特殊处理。",
        }
    ]
    # 截点在修改之后（08-19）：文档可见，且临床事件日期保持真实 2025-08-08（不偏移到 08-13）
    snap_late = build_snapshot(docs, reg, now=_dt("2025-08-25T10:00:00"), mode="replay", anchor_type="manual", cutoff_time=_dt("2025-08-19T20:00:00"))
    assert len(snap_late.documents) == 1
    assert snap_late.documents[0]["dt"].strftime("%Y-%m-%d") == "2025-08-08"

    # 截点在修改之前（08-10）：仍严格按可用时间 08-13 排除，防止未来修改泄露
    snap_early = build_snapshot(docs, reg, now=_dt("2025-08-25T10:00:00"), mode="replay", anchor_type="manual", cutoff_time=_dt("2025-08-10T20:00:00"))
    assert snap_early.documents == []


def test_c4_3_consultation_dept_extraction_no_140_truncation_and_no_ward_round_misclassification():
    # 1. 长诊断列表后紧跟逗号“请<科室><医师><职称>会诊意见:”也能准确识别科室
    long_prefix = "现患者诊断:" + "；".join(f"{i}.合成诊断项目{i}" for i in range(1, 12)) + "。拟行手术),"
    long_tail = "建议完善评估，ASA 3级，心功能2-3级，术中警惕恶性心律失常与循环波动，加强围术期血流动力学监测与多科随访。"
    doc_an = {
        "document_id": "C-AN",
        "category": "consultation",
        "document_type": "consultation_record",
        "dt": _dt("2025-08-14T16:26:05"),
        "content": long_prefix + "请麻醉科李某副主任医师会诊意见:病史已悉，" + "查体记录描述详尽。" * 14 + long_tail,
    }
    doc_tcm = {
        "document_id": "C-TCM",
        "category": "consultation",
        "document_type": "consultation_record",
        "dt": _dt("2025-08-18T10:09:35"),
        "content": "患者诉纳差、腹胀不适,请中医科王某副主任医师会诊意见:诊断:腹胀;辨:肝郁脾虚;方:柴胡疏肝散加减。",
    }
    assert extract_consultation_department(doc_an) == "麻醉科"
    assert extract_consultation_department(doc_tcm) == "中医科"

    # 2. 会诊意见卡不再在 140 字处截断，完整保留末尾 ASA 3 级高风险结论
    facts = [
        {"fact_id": "F01", "document_id": "C-AN", "date": "2025-08-14", "category": "会诊意见", "quote": "ASA 3级，手术风险较大"},
        {"fact_id": "F02", "document_id": "ROUND-08", "date": "2025-08-08", "category": "会诊意见", "quote": "结合疼痛科会诊意见，今日拟行普通胃镜检查"},
    ]
    cards, _ = build_prior_consult_cards(facts, snapshot_docs=[doc_an, doc_tcm], scrub_fn=lambda s: s)
    assert len(cards) == 1
    assert "麻醉科会诊意见：" in cards[0]["text"]
    assert "ASA 3级" in cards[0]["text"] and "恶性心律失常" in cards[0]["text"]

    # 3. 查房记录中的拟行检查绝不误回填为正式会诊意见
    assembled = assemble(
        {
            "title": _block("合成标题", ["F01"]),
            "summary": [_block("合成摘要", ["F01"])],
            "course": [_block("2025-08-14 术前评估", ["F01"])],
            "prior_consults": [
                {"date": "2025-08-08", "advice": "结合疼痛科会诊意见，今日拟行普通胃镜检查", "fact_ids": ["F02"]},
            ],
            "issues": [{"point_index": 1, "conflict": _block("评估风险", ["F01"]), "evidence": [_block("依据", ["F01"])]}],
        },
        {"discussion_points": [{"text": "讨论风险"}], "departments": []},
        {"anomalies": [], "rules": []},
        {},
        facts,
        consult_doc_ids={"C-AN", "C-TCM"},
    )
    assert all("拟行普通胃镜" not in item["text"] for item in assembled["prior_consults"])
    assert any("ASA 3级" in item["text"] for item in assembled["prior_consults"])


def test_c4_4_missing_stop_datetime_prevents_asserting_active_drug_orders(monkeypatch):
    monkeypatch.setattr(material, "source_binding", lambda identity: "syn-bind")
    monkeypatch.setattr(sources.assembly, "default_source_schema", lambda: "cdm")
    rows = [
        {
            **CASE,
            "order_id": "O1",
            "prescribed_datetime": "2025-08-16 09:00:00",
            "generic_name": "合成抗菌药",
            "repeat_indicator": "长期",
            "order_status": "新开",
            "single_dose": "0.4",
            "single_dose_unit": "g",
        },
        {
            **CASE,
            "order_id": "O2",
            "prescribed_datetime": "2025-08-16 09:30:00",
            "generic_name": "依诺肝素钠注射液",
            "repeat_indicator": "长期",
            "order_status": "新开",
            "single_dose": "4000",
            "single_dose_unit": "IU",
        },
    ]
    capture = {
        "binding": "syn-bind",
        "identity": list(CASE.values()),
        "schema": "cdm",
        "tables": {
            "labtest_item_report": [],
            "exam_item_report": [],
            "pathology_exam_report": [],
            "inpat_drug_order": rows,
        },
        "columns": {
            "labtest_item_report": tuple(CASE),
            "exam_item_report": tuple(CASE),
            "pathology_exam_report": tuple(CASE),
            "inpat_drug_order": tuple(rows[0].keys()),
        },
    }
    with material.activate(capture):
        src = sources.load_sources(**CASE, cutoff_time=_dt("2025-08-19T20:00:00"))
    assert src.order_stop_info_available is False

    snap = build_snapshot(
        [{"document_id": "D1", "document_type": "daily_course_record", "record_time": "2025-08-17 10:00:00", "content": "患者存在轻度贫血。"}],
        {"admission_datetime": "2025-08-06 08:00:00"},
        now=_dt("2025-08-20T10:00:00"),
        cutoff_time=_dt("2025-08-19T20:00:00"),
    )
    noms = rules.nominate(snap, src)
    r03 = next(r for r in noms["rules"] if r["rule_id"] == "R03")
    assert r03["timeline"][0]["status"] == "prescribed_unconfirmed"

    prepared = clues.prepare_case(identity=CASE, registration={"admission_dept_name": "胸外科"}, snap=snap, sources=src, qc_result=None)
    order_cov = next(c for c in prepared.source_coverage if c.source_key == "drug_orders")
    assert "停嘱" in order_cov.basis

    # 导出标题也不直接断言“在用长期医嘱”
    view = build_export_view(
        ReviewedMaterial(
            content={
                "schema_version": "mdt-v3",
                "title": _block("合成病例"),
                "summary": [_block("摘要")],
                "course": [_block("经过")],
                "issues": [{"point_index": 1, "conflict": _block("问题"), "evidence": [_block("依据")], "ask_departments": []}],
                "discussion_points": [{"text": "讨论问题", "origin": "doctor"}],
                "departments": [],
                "orders": [{"prescribed_datetime": "2025-08-16 09:00:00", "drug_name": "合成抗菌药", "dose": "0.4", "unit": "g", "frequency": "qd", "route": "iv"}],
                "orders_stop_info_available": False,
                "gaps": {"qc": [], "department_checklist": []},
                "warnings": [],
            },
            version=1,
            revision=1,
            scene="internal",
            mode="replay",
            cutoff=_dt("2025-08-19T20:00:00"),
            admission_time=_dt("2025-08-06T08:00:00"),
            declaration="合成审核声明",
            exporter="合成医师",
            department="胸外科",
            exported_at=_dt("2025-08-19T21:00:00"),
        ),
        ExportOptions(format="json", revision=1),
    )
    raw_sec = next(s for s in view.sections if "原始临床资料" in s.heading)
    orders_tbl = next(t for t in raw_sec.tables if "长期医嘱" in t.caption)
    assert "缺停嘱" in orders_tbl.caption or "未同步停嘱" in orders_tbl.caption


def test_c4_5_diagnosis_cleanup_strips_numbers_dedupes_fullwidth_and_excludes_preop_assessments():
    assert dx_semantic_key("心律失常(频发房早、频发室早)") == dx_semantic_key("8.心律失常（频发房早、频发室早）")
    assert is_noise_or_differential_diagnosis("患者目前诊断右肺上叶结节明确，考虑肿瘤可能性大，有手术指征")

    facts = [
        {"fact_id": "F01", "document_id": "D1", "date": "2025-08-07", "category": "诊断", "quote": "1、腹痛待诊：消化性溃疡？"},
        {"fact_id": "F02", "document_id": "D2", "date": "2025-08-12", "category": "诊断", "quote": "8.心律失常（频发房早、频发室早）"},
        {"fact_id": "F03", "document_id": "D3", "date": "2025-08-14", "category": "诊断", "quote": "患者目前诊断右肺上叶结节明确，考虑肿瘤可能性大，有手术指征"},
        {"fact_id": "F04", "document_id": "D4", "date": "2025-08-15", "category": "诊断", "quote": "诊断:右肺上叶腺癌术后"},
        {"fact_id": "F05", "document_id": "D4", "date": "2025-08-15", "category": "诊断", "quote": "3.胸腔积液"},
    ]
    assembled = assemble(
        {
            "title": _block("右肺上叶腺癌术后管理", ["F04"]),
            "summary": [_block("术后恢复中", ["F04"])],
            "course": [_block("2025-08-15 行手术治疗", ["F04"])],
            "diagnoses": [
                {"text": "诊断:右肺上叶腺癌术后", "fact_ids": ["F04"]},
                {"text": "心律失常(频发房早、频发室早)", "fact_ids": ["F02"]},
            ],
            "issues": [{"point_index": 1, "conflict": _block("后续方案", ["F04"]), "evidence": [_block("依据", ["F04"])]}],
        },
        {"discussion_points": [{"text": "术后管理"}], "departments": []},
        {"anomalies": [], "rules": []},
        {},
        facts,
        post_op_date="2025-08-15",
    )
    dx_texts = [d["text"] for d in assembled["diagnoses"]]
    assert dx_texts == ["右肺上叶腺癌术后", "心律失常(频发房早、频发室早)", "胸腔积液"]
    # 无残留编号、无全半角重复、无术前阶段性判断句、术后阶段不回填术前未确诊旧条目
    assert all(not t.startswith(("1、", "3.", "8.", "诊断:")) for t in dx_texts)


def test_c4_6_submit_time_fallback_limited_to_surgical_narratives():
    """麻醉单、安全核查表、器械清点单缺 record_time 时不得经 submit_datetime 回退拉入，临床手术/术后首程保持纳入。"""
    docs = [
        {
            "document_id": "D-ADM",
            "document_type": "admission_record",
            "title": "入院记录",
            "category": "admission",
            "record_time": "2026-07-01T08:00:00+08:00",
            "record_time_source": "source_record_time",
            "submit_datetime": "2026-07-01T09:00:00+08:00",
            "content": "患者因胸痛入院。",
        },
        {
            "document_id": "D-SURG",
            "document_type": "surgery_record",
            "title": "手术记录",
            "category": "surgery",
            "record_time_source": "source_submit_time",
            "submit_datetime": "2026-07-01T18:30:00+08:00",
            "content": "行胸腔镜手术，过程顺利。",
        },
        {
            "document_id": "D-POST",
            "document_type": "postsurg_firstcourse_record",
            "title": "术后首次病程记录",
            "category": "course",
            "record_time_source": "source_submit_time",
            "submit_datetime": "2026-07-01T19:30:00+08:00",
            "content": "术后生命体征平稳，冰冻病理提示腺癌。",
        },
        {
            "document_id": "D-ANES",
            "document_type": "anesthesia_record",
            "title": "麻醉记录",
            "category": "other",
            "record_time_source": "source_submit_time",
            "submit_datetime": "2026-07-01T18:51:57+08:00",
            "content": "麻醉单行政表单内容。",
        },
        {
            "document_id": "D-SAFE",
            "document_type": "surgery_safecheck_record",
            "title": "手术安全核查表",
            "category": "other",
            "record_time_source": "source_submit_time",
            "submit_datetime": "2026-07-01T18:55:00+08:00",
            "content": "三方核查表单。",
        },
    ]
    reg = {"admission_datetime": "2026-07-01 08:00:00", "discharge_datetime": "2026-07-25 10:00:00"}
    snap = build_snapshot(
        docs,
        reg,
        mode="post_discharge",
        now=_dt("2026-07-26T00:00:00"),
    )
    included = {d["document_id"] for d in snap.documents}
    assert {"D-ADM", "D-SURG", "D-POST"} <= included
    assert "D-ANES" not in included
    assert "D-SAFE" not in included


# ==================== FIX-02 专项 C 永久回归（M01 / M02 / C1 / 长病历危急指标） ====================


def test_fix02_m01_order_stop_availability_scoped_to_pre_cutoff_long_term_orders(monkeypatch):
    """M01：停嘱可用性仅按截点前合法可见的同类长期医嘱判定，截点后或临时已停医嘱绝不改变历史长期医嘱状态。"""
    monkeypatch.setattr(material, "source_binding", lambda identity: "syn-bind")
    monkeypatch.setattr(sources.assembly, "default_source_schema", lambda: "cdm")
    cutoff = _dt("2025-08-19T20:00:00")
    o1_long = {
        **CASE,
        "order_id": "O1",
        "prescribed_datetime": "2025-08-16 09:00:00",
        "generic_name": "依诺肝素钠注射液",
        "repeat_indicator": "长期",
        "order_status": "新开",
        "single_dose": "4000",
        "single_dose_unit": "IU",
    }
    o2_future_temp_stopped = {
        **o1_long,
        "order_id": "O2",
        "prescribed_datetime": "2025-08-20 10:00:00",
        "generic_name": "其他药甲",
        "repeat_indicator": "临时",
        "order_status": "已停",
        "stop_datetime": "2025-08-20 11:00:00",
    }
    o3_pre_temp_stopped = {
        **o1_long,
        "order_id": "O3",
        "prescribed_datetime": "2025-08-17 09:00:00",
        "generic_name": "其他药乙",
        "repeat_indicator": "临时",
        "order_status": "已停",
        "stop_datetime": "2025-08-17 12:00:00",
    }
    o4_long_future_stop = {
        **o1_long,
        "order_id": "O4",
        "prescribed_datetime": "2025-08-16 10:00:00",
        "generic_name": "合成降压药",
        "repeat_indicator": "长期",
        "order_status": "已停",
        "stop_datetime": "2025-08-20 08:00:00",
    }
    o5_long_pre_stopped = {
        **o1_long,
        "order_id": "O5",
        "prescribed_datetime": "2025-08-15 09:00:00",
        "generic_name": "合成抗菌药",
        "repeat_indicator": "长期",
        "order_status": "已停",
        "stop_datetime": "2025-08-18 10:00:00",
    }

    def _eval(rows):
        tables = {
            "labtest_item_report": [],
            "exam_item_report": [],
            "pathology_exam_report": [],
            "inpat_drug_order": rows,
        }
        capture = {
            "binding": "syn-bind",
            "identity": list(CASE.values()),
            "schema": "cdm",
            "tables": tables,
            "columns": {k: tuple(rows[-1].keys() if v else CASE.keys()) for k, v in tables.items()},
        }
        with material.activate(capture):
            src = sources.load_sources(**CASE, cutoff_time=cutoff)
        snap = build_snapshot(
            [{"document_id": "D1", "document_type": "daily_course_record", "record_time": "2025-08-17 10:00:00", "content": "患者存在轻度贫血。"}],
            {"admission_datetime": "2025-08-06 08:00:00"},
            now=_dt("2025-08-21T12:00:00"),
            cutoff_time=cutoff,
        )
        r03 = next(r for r in rules.nominate(snap, src)["rules"] if r["rule_id"] == "R03")
        return src.order_stop_info_available, r03["timeline"][0]["status"]

    # 1. 基线、新增截点后临时已停、新增截点前临时已停、新增截点后停嘱的长期医嘱 -> 均保持不可确认
    assert _eval([o1_long]) == (False, "prescribed_unconfirmed")
    assert _eval([o1_long, o2_future_temp_stopped]) == (False, "prescribed_unconfirmed")
    assert _eval([o1_long, o3_pre_temp_stopped]) == (False, "prescribed_unconfirmed")
    assert _eval([o1_long, o4_long_future_stop]) == (False, "prescribed_unconfirmed")

    # 2. SIMPLIFY-01 纠偏：存在无关药物的截点前停嘱记录，绝不跨药物把无执行证明的“新开”医嘱 O1 提升为 active；
    #    仅当 O1 自身携带明确在用/执行证据（如 order_status="已执行" 或 carried_datetime < cutoff）时才判为 active。
    assert _eval([o1_long, o5_long_pre_stopped]) == (False, "prescribed_unconfirmed")
    o1_executed = dict(o1_long, order_status="已执行")
    assert _eval([o1_executed]) == (True, "active")


def test_fix02_m02_title_does_not_auto_attach_diagnosis_by_substring_and_keeps_valid_refs():
    """M02：疑似诊断绝不因字面子串重合自动补挂到确诊标题；模型本身提供的合法标题引用正常保留。"""
    _, _, _, inputs, facts = _base_setup()
    facts[0].update(category="诊断", quote="待排肺癌")
    raw_unsupported = {
        "title": {"text": "肺癌已确诊", "fact_ids": []},
        "diagnoses": [_block("待排肺癌", ["F001"])],
        "summary": [_block()],
        "course": [_block()],
        "issues": [{"point_index": 1, "conflict": _block(), "evidence": [_block()]}],
        "data_alerts": [],
        "rule_hints": [],
    }
    assembled_empty = assemble(raw_unsupported, inputs, {"anomalies": [], "rules": []}, {}, facts)
    assert assembled_empty["title"]["fact_ids"] == []

    # 正对照：模型显式给出合法原始引用或诊断卡编号时原样保留
    raw_supported = {
        **raw_unsupported,
        "title": {"text": "右肺占位待排肺癌评估", "fact_ids": ["F001"]},
    }
    assembled_ok = assemble(raw_supported, inputs, {"anomalies": [], "rules": []}, {}, facts)
    assert assembled_ok["title"]["fact_ids"] == ["F001"]

    dx_cards = {"DX01": {"card_id": "DX01", "kind": "diagnosis", "text": "待排肺癌", "fact_ids": ["F001"]}}
    raw_card = {
        **raw_unsupported,
        "title": {"text": "待排肺癌多学科讨论", "fact_ids": ["DX01"]},
    }
    assembled_card = assemble(raw_card, inputs, {"anomalies": [], "rules": []}, {}, facts, diagnosis_cards=dx_cards)
    assert assembled_card["title"]["fact_ids"] == ["F001"]


def test_fix02_c1_pre_admission_outside_treatment_prompt_and_time_boundaries(monkeypatch):
    """C1（NEW-C-01）：S4 强制保留院前/外院时空前缀且相对时间不回落住院日，S5 传递入院日锚点与 pre_admission 阶段标注。"""
    # 1. S4 抽取指令明确约束保留院前/外院/既往前缀
    seg = extraction._Segment("D1.1", 0, "8天前患者遂于院外就诊，经输血、抗感染等治疗后转入我院。", "intensive", "8天前患者遂于院外就诊，经输血、抗感染等治疗后转入我院。")
    s4_payload = extraction._payload([seg])
    assert "入院前" in s4_payload["instruction"] and "外院" in s4_payload["instruction"] and "时空限定前缀" in s4_payload["instruction"]

    # 2. 保留相对时间前缀后，时间解析绝不将“8天前院外输血”落为本次住院文书日期；明确“入院前3天”严格早于入院日
    adm_dt = datetime(2025, 8, 6, 8, 0, 0)
    doc_date = adm_dt.date()
    t_rel = extraction._resolve_fact_time_info(
        doc_date,
        "8天前患者遂于院外就诊，经输血、抗感染等治疗后转入我院。",
        0,
        "8天前院外就诊，经输血、抗感染等治疗",
        "治疗用药",
        adm_dt,
    )
    assert t_rel == {"date": "", "record_date": "2025-08-06", "relative_time": "8天前"}

    t_exact = extraction._resolve_fact_time_info(
        doc_date,
        "入院前3天于外院行输血治疗。",
        0,
        "入院前3天于外院行输血治疗",
        "治疗用药",
        adm_dt,
    )
    assert t_exact == {"date": "2025-08-03", "record_date": "2025-08-06", "relative_time": "入院前3天"}

    # 3. S5 携带 admission_date 锚点、pre_admission 阶段标注、relative_unconfirmed 标记与严格区分院前/住院处置提示词
    docs = [
        {
            "document_id": "DOC-FC",
            "document_type": "first_course_record",
            "record_time": "2025-08-06 11:00:00",
            "content": "8天前院外就诊，经输血、抗感染等治疗。入院前3天于外院行输血治疗。入院后予补液观察。",
        }
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2025-08-06 08:00:00"}, now=datetime(2025, 8, 10))
    facts = [
        {
            "fact_id": "F001",
            "document_id": "DOC-FC",
            "date": "",
            "record_date": "2025-08-06",
            "relative_time": "8天前",
            "quote": "8天前院外就诊，经输血、抗感染等治疗",
            "category": "病史",
        },
        {
            "fact_id": "F002",
            "document_id": "DOC-FC",
            "date": "2025-08-03",
            "record_date": "2025-08-06",
            "relative_time": "入院前3天",
            "quote": "入院前3天于外院行输血治疗",
            "category": "治疗用药",
        },
        {
            "fact_id": "F003",
            "document_id": "DOC-FC",
            "date": "2025-08-06",
            "quote": "入院后予补液观察",
            "category": "治疗用药",
        },
    ]
    captured_payload: dict = {}

    async def capture_gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        captured_payload.update(payload)
        return {
            "title": _block("贫血待查多学科评估", ["F003"]),
            "summary": [_block("患者入院前8天于外院曾行输血及抗感染治疗，本次入院后予补液观察。", ["F001", "F003"])],
            "course": [_block("2025-08-06 入院后予补液观察。", ["F003"])],
            "issues": [{"point_index": 1, "conflict": _block("贫血病因评估", ["F003"]), "evidence": [_block("依据", ["F003"])]}],
        }

    monkeypatch.setattr(pipeline, "call_json", capture_gateway)
    src = SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, [], [], [], "syn")
    prepared = SimpleNamespace(department="消化内科", warnings=[], gaps=SimpleNamespace(qc=[], department_checklist=[]))
    inputs = {"discussion_points": [{"text": "明确贫血病因", "origin": "doctor"}], "departments": [], "length": "standard", "scene": "internal"}
    asyncio.run(
        pipeline.generate_draft(
            snapshot=snap,
            sources=src,
            prepared=prepared,
            inputs=inputs,
            facts=facts,
            nominations={"rules": [], "anomalies": []},
            identity=object(),
            client=object(),
        )
    )
    assert captured_payload["admission_date"] == "2025-08-06"
    assert "入院前/外院诊疗史" in captured_payload["instructions"]
    assert "admission_date" in captured_payload["instructions"]
    by_id = {row["fact_id"]: row for row in captured_payload["facts"]}
    assert by_id["F001"]["date_status"] == "relative_unconfirmed"
    assert by_id["F001"]["relative_time"] == "8天前"
    assert "date" not in by_id["F001"]
    assert by_id["F002"]["phase"] == "pre_admission"
    assert "phase" not in by_id["F003"]


def test_fix02_long_icu_lab_trends_retain_critical_low_and_key_metrics():
    """长病历（24天 ICU）存在大量异常次要指标时，结构化检验趋势仍优先保留危急低值/关键指标与首末极值。"""
    rows = []
    fid = 1
    # 65 个次要常规异常动态指标（时间戳更新至第 24 天）
    for m in range(65):
        for day, val in ((1, "11.0"), (24, "14.5")):
            dt = _dt(f"2026-07-{day:02d}T08:00:00")
            rows.append(
                {
                    "fact_id": f"L{fid:04d}",
                    "record_id": f"R{fid}",
                    "item_code": f"MIN{m:02d}",
                    "item_name": f"次要指标{m:02d}",
                    "value": val,
                    "unit": "%",
                    "abnormal_indicator": "H",
                    "reference_range": "0-10",
                    "report_time": dt,
                    "available_at": dt,
                }
            )
            fid += 1

    # 危急低值血红蛋白（第 10 天低谷 52 g/L，第 1/10/18 天变化）
    for day, val, abn in ((1, "105", "L"), (10, "52", "LL"), (18, "84", "L")):
        dt = _dt(f"2026-07-{day:02d}T09:00:00")
        rows.append(
            {
                "fact_id": f"L{fid:04d}",
                "record_id": f"R{fid}",
                "item_code": "HGB",
                "item_name": "血红蛋白",
                "value": val,
                "unit": "g/L",
                "abnormal_indicator": abn,
                "reference_range": "115-150",
                "report_time": dt,
                "available_at": dt,
            }
        )
        fid += 1

    # 单点危急乳酸高值（HH）与单点阳性血培养（时间均早于第 24 天）
    for name, code, val, unit, abn, spec in (
        ("全血乳酸", "LAC", "9.8", "mmol/L", "HH", "动脉血"),
        ("需氧血培养", "BC", "检出肺炎克雷伯菌", "", "阳性", "全血"),
    ):
        dt = _dt("2026-07-12T10:00:00")
        rows.append(
            {
                "fact_id": f"L{fid:04d}",
                "record_id": f"R{fid}",
                "item_code": code,
                "item_name": name,
                "value": val,
                "unit": unit,
                "abnormal_indicator": abn,
                "specimen": spec,
                "report_time": dt,
                "available_at": dt,
            }
        )
        fid += 1

    cards = build_lab_trend_cards(rows, max_cards=60)
    assert len(cards) == 60
    metrics = [c["metric"] for c in cards]
    assert "血红蛋白" in metrics[:5]
    assert "全血乳酸" in metrics[:5]
    assert "需氧血培养" in metrics[:5]
    hb_card = next(c for c in cards if c["metric"] == "血红蛋白")
    assert "105g/L" in hb_card["text"] and "52g/L" in hb_card["text"] and "84g/L" in hb_card["text"]
