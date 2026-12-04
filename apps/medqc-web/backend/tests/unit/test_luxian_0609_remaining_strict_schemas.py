"""Remaining LX0609 extractors: strict json_schema contracts, capability gating, and fence unwrapping."""

from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from app.services.luxian_0609 import (
    anesthesia_visit_fact_extraction as av,
    chemotherapy_administration_facts as chemo,
    course_body_fact_extraction as cb,
    exam_reason_check as er,
    intraoperative_transfusion_facts as itf,
    native_consultation_episode_execution as nce,
    native_mdt_execution as nmdt,
    posttransfusion_effect_extraction as pte,
    preop_discussion_rescue_verification as pdrv,
    prophylactic_antimicrobial_duration as pad,
    transfusion_course_presence as tcp,
    transfusion_order_trigger as tot,
)
from app.services.luxian_0609.exam_lab_fact_extraction import ExamLabTextProjection
from app.services.luxian_0609.extended_document import (
    antimicrobial_action_extraction as aae,
    antimicrobial_effect_extraction as aee,
    diagnosis_change_extraction as dce,
    diagnosis_scope_extraction as dse,
    discharge_diagnosis_equivalence as dde,
    invasive_procedure_record as ipr,
    transfusion_performance_extraction as tpe,
)
from app.services.luxian_0609.llm_prompt_privacy import (
    assert_no_known_identity_in_model_request,
    wrap_luxian_0609_llm_client,
)


def _assert_strict_json_schema_tree(schema: dict[str, Any], path: str = "$") -> None:
    """Every object node in a strict schema must set additionalProperties=False and require all properties."""
    if schema.get("type") == "object":
        assert schema.get("additionalProperties") is False, f"{path}: missing additionalProperties=False"
        props = schema.get("properties")
        req = schema.get("required")
        assert isinstance(props, dict), f"{path}: object missing properties"
        assert isinstance(req, list), f"{path}: object missing required"
        assert set(req) == set(props), f"{path}: required {req} != properties {list(props)}"
        for key, child in props.items():
            if isinstance(child, dict):
                _assert_strict_json_schema_tree(child, f"{path}.{key}")
    if "items" in schema and isinstance(schema["items"], dict):
        _assert_strict_json_schema_tree(schema["items"], f"{path}[]")
    for branch_key in ("anyOf", "oneOf", "allOf"):
        if branch_key in schema:
            for idx, branch in enumerate(schema[branch_key]):
                if isinstance(branch, dict):
                    _assert_strict_json_schema_tree(branch, f"{path}.{branch_key}[{idx}]")
    if "enum" in schema:
        assert len(schema["enum"]) > 0, f"{path}: empty enum is invalid"


class _StubClient:
    def __init__(self, content: str, *, strict: bool, disable_thinking: bool = True) -> None:
        self._content = content
        self._strict = strict
        self._disable_thinking = disable_thinking
        self.calls: list[dict[str, Any]] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict

    def supports_structured_disable_thinking(self) -> bool:
        return self._disable_thinking

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(dict(kwargs))
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": self._content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            "_api_time": 0.05,
        }


class _MinimalNonStrictClient:
    """Stub without supports_strict_json_schema at all."""

    def __init__(self, content: str) -> None:
        self._content = content
        self.calls: list[dict[str, Any]] = []

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(dict(kwargs))
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": self._content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            "_api_time": 0.05,
        }


def _all_schema_cases() -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    rec = nce._Recommendation(
        recommendation_ref="c1#r1",
        action_type="medication",
        source_quote="建议予以对症治疗",
        normalized_action="对症治疗",
        opinion_ref="c1",
    )
    obs = nce._ObservedTime(datetime(2026, 6, 1, 10, 0), True)
    comp = (nce._CompletedRecommendation(episode_ref="c1", recommendation=rec, opinion_time=obs),)
    course_cand = (nce._CandidateDocument("course_1", "daily_course_record", obs, "已予对症治疗"),)
    full_cands = (
        nce._CandidateDocument("course_1", "daily_course_record", obs, "已予对症治疗"),
        nce._CandidateDocument("order_1", "inpat_drug_order", obs, "合成药物口服"),
    )
    allowed_course = {"c1#r1": frozenset({"course_1"})}
    allowed_full = {"c1#r1": frozenset({"course_1", "order_1"})}

    return [
        (
            "transfusion_order_trigger",
            tot._response_format([{"index": 0, "name": "去白细胞悬浮红细胞"}]),
            {
                "schema_version": tot.SCHEMA_VERSION,
                "orders": [{"index": 0, "classification": "transfusion", "cancelled": False, "quote": "去白细胞悬浮红细胞"}],
            },
        ),
        (
            "transfusion_course_presence",
            tcp._response_format([{"index": 0, "title": "输血记录", "content": "今日输注红细胞2U。"}]),
            {
                "schema_version": tcp.SCHEMA_VERSION,
                "records": [{"index": 0, "kind": "record", "quote": "今日输注红细胞2U"}],
            },
        ),
        (
            "transfusion_performance",
            tpe._response_format([{"document_ref": "d1"}]),
            {
                "schema_version": tpe.SCHEMA_VERSION,
                "documents": [{"document_ref": "d1", "state": "performed", "quote": "已输注红细胞", "start_time_quote": "14:20"}],
            },
        ),
        (
            "posttransfusion_effect",
            pte._response_format([{"index": 0, "content": "输血后复查血红蛋白较前升高"}]),
            {
                "schema_version": pte.SCHEMA_VERSION,
                "items": [{"index": 0, "state": "evaluated", "quote": "输血后复查血红蛋白较前升高"}],
            },
        ),
        (
            "intraoperative_transfusion_items",
            itf._response_format([itf.IntraoperativeDocument("doc-1", "surgery_record", "术中输注红细胞2U")]),
            {
                "schema_version": itf.SCHEMA_VERSION,
                "documents": [{
                    "document_ref": "d1",
                    "state": "present",
                    "items": [{"quote": "术中输注红细胞2U", "component": "红细胞", "dose": "2U", "event_time": None}],
                }],
            },
        ),
        (
            "invasive_order_mapping",
            ipr._mapping_response_format(["胸腔穿刺抽液"]),
            {
                "schema_version": ipr.MAPPING_SCHEMA_VERSION,
                "matches": [{"id": "O001", "catalog": "C01"}],
            },
        ),
        (
            "invasive_procedure_record",
            ipr._record_response_format([ipr.ProcedureTrigger(ipr.InvasiveProcedure("34.9100", "胸腔穿刺术"), date(2026, 6, 1))]),
            {
                "schema_version": ipr.RECORD_SCHEMA_VERSION,
                "items": [{"id": "P01", "state": "documented", "record": "R01", "quote": "今日行胸腔穿刺术"}],
            },
        ),
        (
            "anesthesia_visit_uniform",
            av._response_format([{"document_ref": "d1", "required_fields": ["general_condition", "brief_history"]}]),
            {
                "schema_version": av.SCHEMA_VERSION,
                "documents": [{
                    "document_ref": "d1",
                    "fields": {
                        "general_condition": {"state": "present", "quote": "一般情况可"},
                        "brief_history": {"state": "absent", "quote": None},
                    },
                }],
            },
        ),
        (
            "anesthesia_visit_mixed",
            av._response_format([
                {"document_ref": "d1", "required_fields": ["general_condition", "brief_history"]},
                {"document_ref": "d2", "required_fields": ["recovery_status", "extubation_status"]},
            ]),
            {
                "schema_version": av.SCHEMA_VERSION,
                "documents": [
                    {
                        "document_ref": "d1",
                        "fields": {
                            "general_condition": {"state": "present", "quote": "一般情况可"},
                            "brief_history": {"state": "absent", "quote": None},
                        },
                    },
                    {
                        "document_ref": "d2",
                        "fields": {
                            "recovery_status": {"state": "present", "quote": "苏醒良好"},
                            "extubation_status": {"state": "not_applicable", "quote": "椎管内麻醉未插管"},
                        },
                    },
                ],
            },
        ),
        (
            "chemotherapy_administration",
            chemo._response_format([chemo.CourseDocument("doc-1", "今日予合成药A 100mg静滴")], ["合成药A"]),
            {
                "schema_version": chemo.SCHEMA_VERSION,
                "documents": [{
                    "document_ref": "d1",
                    "coverage": "complete",
                    "facts": [{
                        "target": 0,
                        "action": "administered",
                        "quote": "今日予合成药A 100mg静滴",
                        "drug_quote": "合成药A",
                        "dose_quote": "100mg",
                        "route_quote": "静滴",
                        "date_quote": "今日",
                    }],
                }],
            },
        ),
        (
            "preop_lifesaving_purpose",
            pdrv._response_format([{"surgery_key": "S1", "documents": [{"alias": "d1"}]}]),
            {
                "schema_version": pdrv.SCHEMA_VERSION,
                "surgeries": [{
                    "surgery_key": "S1",
                    "verdict": "lifesaving_confirmed",
                    "summary": "急诊抢救生命手术",
                    "citations": [{"document_ref": "d1", "quote": "患者休克危及生命急行手术"}],
                    "missing_evidence": [],
                }],
            },
        ),
        (
            "mdt_emergency_confirm",
            nmdt._emergency_confirm_response_format(),
            {"state": "emergency", "quote": "急诊抢救手术"},
        ),
        (
            "mdt_participants",
            nmdt._mdt_participants_response_format(),
            {"state": "present", "confidence": 0.95},
        ),
        (
            "consultation_stage1_compact",
            nce._stage_one_response_format([
                {"ref": "c1", "event_identity_mode": "document", "event_group_ref": "eg1", "time": "2026-06-01", "text": "会诊"},
            ]),
            {
                "consultation_event_facts": [{
                    "ref": "c1",
                    "scope": "ordinary",
                    "application_state": "clear",
                    "opinion_state": "clear",
                    "confidence": "high",
                    "recommendations": [{
                        "source_quote": "建议予以对症治疗",
                        "normalized_action": "对症治疗",
                        "action_type": "medication",
                        "execution_scope": "in_stay",
                        "scope_quote": "",
                        "continues_current_treatment": False,
                        "has_conditional_measures": False,
                        "decline_state": "none",
                        "declined_measures": [],
                        "decline_quote": "",
                    }],
                }],
            },
        ),
        (
            "consultation_stage1_episode",
            nce._stage_one_response_format([
                {"ref": "c1", "event_group_ref": "", "time": "2026-06-01", "text": "会诊"},
            ]),
            {
                "episodes": [{
                    "episode_ref": "c1",
                    "member_refs": ["c1"],
                    "application_refs": ["c1"],
                    "opinion_refs": ["c1"],
                    "application_state": "clear",
                    "opinion_state": "clear",
                    "confidence": "high",
                    "recommendations": [{
                        "recommendation_ref": "c1#r1",
                        "opinion_ref": "c1",
                        "source_quote": "建议予以对症治疗",
                        "normalized_action": "对症治疗",
                        "action_type": "medication",
                        "execution_scope": "in_stay",
                        "scope_quote": "",
                        "continues_current_treatment": False,
                        "has_conditional_measures": False,
                        "decline_state": "none",
                        "declined_measures": [],
                        "decline_quote": "",
                    }],
                }],
                "non_target_refs": [],
                "unresolved_refs": [],
            },
        ),
        (
            "consultation_stage2_compact",
            nce._execution_response_format(completed=comp, candidates=course_cand, allowed_refs=allowed_course),
            {
                "executions": [{
                    "recommendation_ref": "c1#r1",
                    "execution_record_state": "specific_trace",
                    "trace_refs": ["c1"],
                    "confidence": "high",
                    "recommendation_coverage_state": "complete",
                    "coverage_confidence": "high",
                    "uncovered_source_quotes": [],
                }],
            },
        ),
        (
            "consultation_stage2_full",
            nce._execution_response_format(completed=comp, candidates=full_cands, allowed_refs=allowed_full),
            {
                "executions": [{
                    "recommendation_ref": "c1#r1",
                    "execution_record_state": "specific_trace",
                    "trace_refs": ["c1"],
                    "execution_state": "linked_specific",
                    "structured_action_refs": ["c2"],
                    "execution_quotes": ["已予对症治疗"],
                    "confidence": "high",
                    "recommendation_coverage_state": "complete",
                    "coverage_confidence": "high",
                    "uncovered_source_quotes": [],
                }],
            },
        ),
        (
            "antimicrobial_actions",
            aae._response_format([aae.AntimicrobialActionCandidate("r0-a0", "美罗培南", "今日给予美罗培南抗感染")]),
            {
                "schema_version": aae.SCHEMA_VERSION,
                "items": [{
                    "item_id": "r0-a0",
                    "antimicrobial": "美罗培南",
                    "state": "affirmed",
                    "action_quote": "给予美罗培南",
                }],
            },
        ),
        (
            "antimicrobial_effect_safety",
            aee._response_format([(0, 0)]),
            {
                "schema_version": aee.SCHEMA_VERSION,
                "assertions": [{
                    "row_index": 0,
                    "target_index": 0,
                    "effect_state": "present",
                    "safety_state": "absent",
                    "quote": "予美罗培南抗感染后体温恢复正常，疗效可",
                    "target_quote": "美罗培南",
                }],
            },
        ),
        (
            "postop_infection_evidence",
            pad._evidence_response_format([("D1", "术后切口见脓性分泌物")]),
            {
                "schema_version": pad.SCHEMA_VERSION,
                "documents": [{"id": "D1", "state": "present", "quote": "术后切口见脓性分泌物"}],
            },
        ),
        (
            "diagnosis_change_documentation",
            dce._response_format([dce.DiagnosisChangeDocumentInput("doc_01", "daily_course_record", "结合检查结果修正诊断")]),
            {
                "schema_version": dce.SCHEMA_VERSION,
                "items": [{
                    "local_doc_id": "doc_01",
                    "reason_state": "present",
                    "reason_quote": "结合检查结果修正诊断",
                    "basis_state": "missing",
                    "basis_quote": "",
                }],
            },
        ),
        (
            "diagnosis_scope_facts",
            dse._response_format(1),
            {
                "schema_version": dse.SCHEMA_VERSION,
                "documents": [{
                    "row_index": 0,
                    "coverage": "complete",
                    "assertions": [{
                        "scope": "diagnosis",
                        "diagnosis_state": "unresolved",
                        "polarity": "affirmed",
                        "temporal_scope": "current",
                        "association": "explicit",
                        "quote": "发热原因待查",
                        "problem_quote": "发热",
                        "uncertainty_quote": "原因待查",
                    }],
                }],
            },
        ),
        (
            "discharge_diagnosis_equivalence",
            dde._response_format(["高血压病"]),
            {
                "schema_version": dde.SCHEMA_VERSION,
                "items": [{"id": "A1", "match": "W1", "relation": "same"}],
            },
        ),
        (
            "course_body_facts",
            cb._response_format([{"document_ref": "c1"}]),
            {
                "schema_version": cb.SCHEMA_VERSION,
                "documents": [{
                    "document_ref": "c1",
                    "clinical_body": {"state": "present", "quote": "患者精神尚可，继续当前治疗。"},
                }],
            },
        ),
        (
            "exam_reason_check",
            er._response_format({1: er._Target(("c1",), ("胸部CT",), "2026-06-01 10:00:00", "")}),
            {
                "schema_version": er.SCHEMA_VERSION,
                "docs": [{
                    "event_position": 1,
                    "course_doc_ref": "c1",
                    "quote_type": "reason_stated",
                    "quote": "完善胸部CT了解肺部情况",
                }],
            },
        ),
    ]


def test_all_remaining_strict_schemas_are_valid_and_privacy_safe():
    cases = _all_schema_cases()
    seen_names: set[str] = set()
    for label, rf, sample in cases:
        assert rf["type"] == "json_schema", label
        js = rf["json_schema"]
        assert js["strict"] is True, label
        name = js["name"]
        assert isinstance(name, str) and name.startswith("lx0609_"), label
        if label != "anesthesia_visit_mixed":
            assert name not in seen_names, f"duplicate schema name: {name}"
            seen_names.add(name)
        _assert_strict_json_schema_tree(js["schema"], label)
        jsonschema.validate(sample, js["schema"])
        # Privacy projection must accept every strict response_format without error.
        assert_no_known_identity_in_model_request(
            {"prompt": "synthetic prompt", "response_format": rf},
            ("测试姓名甲", "510521199001011234"),
        )


def test_no_unhardened_structured_output_kwargs_callers_remain():
    root = Path(__file__).resolve().parents[2] / "app" / "services" / "luxian_0609"
    unhardened = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel == "structured_output.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "structured_output_kwargs" in text and (
            "supports_strict_json_schema" not in text or "response_format" not in text
        ):
            unhardened.append(rel)
    assert unhardened == []


@pytest.mark.asyncio
async def test_antimicrobial_action_fence_unwrapping_and_strict_gating():
    candidates = [aae.AntimicrobialActionCandidate("r0-a0", "美罗培南", "今日给予美罗培南抗感染治疗")]
    payload = {
        "schema_version": aae.SCHEMA_VERSION,
        "items": [{
            "item_id": "r0-a0",
            "antimicrobial": "美罗培南",
            "state": "affirmed",
            "action_quote": "给予美罗培南",
        }],
    }
    fenced = f"```json\n{json.dumps(payload, ensure_ascii=False)}\n```"

    strict_client = _StubClient(fenced, strict=True)
    res_strict = await aae.extract_antimicrobial_actions(candidates, strict_client)
    assert res_strict.state == "ready"
    assert len(strict_client.calls) == 1
    rf = strict_client.calls[0]["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["name"] == "lx0609_antimicrobial_actions"
    jsonschema.validate(payload, rf["json_schema"]["schema"])

    non_strict = _StubClient(fenced, strict=False)
    res_nonstrict = await aae.extract_antimicrobial_actions(candidates, non_strict)
    assert res_nonstrict.state == "ready"
    assert "response_format" not in non_strict.calls[0]

    minimal = _MinimalNonStrictClient(fenced)
    res_minimal = await aae.extract_antimicrobial_actions(candidates, minimal)
    assert res_minimal.state == "ready"
    assert minimal.calls[0] == {"max_completion_tokens": aae.MAX_COMPLETION_TOKENS, "allow_length_retry": False}

    # Prose + fence must remain rejected.
    prose_client = _StubClient("分析如下：\n" + fenced, strict=False)
    res_prose = await aae.extract_antimicrobial_actions(candidates, prose_client)
    assert res_prose.state == "technical_error"
    assert res_prose.reason_code == "model_invalid_output"


@pytest.mark.asyncio
async def test_transfusion_family_strict_gating():
    # 1) transfusion_order_trigger
    tot_payload = {
        "schema_version": tot.SCHEMA_VERSION,
        "orders": [{"index": 0, "classification": "transfusion", "cancelled": False, "quote": "悬浮红细胞"}],
    }
    tot_strict = _StubClient(json.dumps(tot_payload, ensure_ascii=False), strict=True)
    tot_nonstrict = _MinimalNonStrictClient(json.dumps(tot_payload, ensure_ascii=False))
    rows = [("inpat_nondrug_order", {"order_id": "O1", "order_name": "悬浮红细胞", "order_type": "治疗", "order_status": "执行"})]
    assert (await tot.classify_transfusion_orders(rows, tot_strict)).state == "present"
    assert tot_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_transfusion_order_trigger"
    assert (await tot.classify_transfusion_orders(rows, tot_nonstrict)).state == "present"
    assert "response_format" not in tot_nonstrict.calls[0]

    # 2) transfusion_course_presence
    tcp_payload = {
        "schema_version": tcp.SCHEMA_VERSION,
        "records": [{"index": 0, "kind": "record", "quote": "今日输注红细胞2U"}],
    }
    tcp_strict = _StubClient(json.dumps(tcp_payload, ensure_ascii=False), strict=True)
    tcp_nonstrict = _MinimalNonStrictClient(json.dumps(tcp_payload, ensure_ascii=False))
    course_rows = [{"document_id": "doc-1", "title": "输血记录", "content": "今日输注红细胞2U，过程顺利。"}]
    assert (await tcp.classify_transfusion_course_records(course_rows, tcp_strict)).state == "present"
    assert tcp_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_transfusion_course_presence"
    assert (await tcp.classify_transfusion_course_records(course_rows, tcp_nonstrict)).state == "present"
    assert "response_format" not in tcp_nonstrict.calls[0]

    # 3) transfusion_performance_extraction
    tpe_payload = {
        "schema_version": tpe.SCHEMA_VERSION,
        "documents": [{"document_ref": "d1", "state": "performed", "quote": "14:20输注红细胞2U", "start_time_quote": "14:20"}],
    }
    tpe_strict = _StubClient(json.dumps(tpe_payload, ensure_ascii=False), strict=True)
    tpe_nonstrict = _MinimalNonStrictClient(json.dumps(tpe_payload, ensure_ascii=False))
    perf_rows = [{"document_id": "d-1", "record_content": "14:20输注红细胞2U，无不良反应。", "record_time": "2026-06-01 16:00:00"}]
    assert (await tpe.extract_transfusion_performance(perf_rows, tpe_strict)).states == ("performed",)
    assert tpe_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_transfusion_performance"
    assert (await tpe.extract_transfusion_performance(perf_rows, tpe_nonstrict)).states == ("performed",)
    assert "response_format" not in tpe_nonstrict.calls[0]

    # 4) posttransfusion_effect_extraction
    pte_payload = {
        "schema_version": pte.SCHEMA_VERSION,
        "items": [{"index": 0, "state": "evaluated", "quote": "复查血红蛋白较前升高"}],
    }
    pte_strict = _StubClient(json.dumps(pte_payload, ensure_ascii=False), strict=True)
    pte_nonstrict = _MinimalNonStrictClient(json.dumps(pte_payload, ensure_ascii=False))
    cands = [pte.PosttransfusionEffectCandidate("transfusion_eval", "e1", "输血后复查血红蛋白较前升高。")]
    assert (await pte.confirm_posttransfusion_effects(cands, pte_strict)).state == "ready"
    assert pte_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_posttransfusion_effect"
    assert (await pte.confirm_posttransfusion_effects(cands, pte_nonstrict)).state == "ready"
    assert "response_format" not in pte_nonstrict.calls[0]

    # 5) intraoperative_transfusion_facts
    itf_payload = {
        "schema_version": itf.SCHEMA_VERSION,
        "documents": [{
            "document_ref": "d1",
            "state": "present",
            "items": [{"quote": "术中输注红细胞2U", "component": "红细胞", "dose": "2U", "event_time": None}],
        }],
    }
    itf_strict = _StubClient(json.dumps(itf_payload, ensure_ascii=False), strict=True)
    itf_nonstrict = _MinimalNonStrictClient(json.dumps(itf_payload, ensure_ascii=False))
    docs = [itf.IntraoperativeDocument("sr-1", "surgery_record", "术中输注红细胞2U，顺利。")]
    assert (await itf.extract_intraoperative_transfusion_items(docs, itf_strict, parse_time=lambda _s: None)).state == "ready"
    assert itf_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_intraoperative_transfusion_items"
    assert (await itf.extract_intraoperative_transfusion_items(docs, itf_nonstrict, parse_time=lambda _s: None)).state == "ready"
    assert "response_format" not in itf_nonstrict.calls[0]


@pytest.mark.asyncio
async def test_surgery_anesthesia_chemo_mdt_strict_gating():
    # 1) invasive_procedure_record (mapping + record)
    map_payload = {"schema_version": ipr.MAPPING_SCHEMA_VERSION, "matches": [{"id": "O001", "catalog": "C01"}]}
    map_strict = _StubClient(json.dumps(map_payload, ensure_ascii=False), strict=True)
    map_nonstrict = _MinimalNonStrictClient(json.dumps(map_payload, ensure_ascii=False))
    assert (await ipr.map_orders_to_invasive_catalog(["胸腔穿刺抽液"], map_strict)).state == "ready"
    assert map_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_invasive_order_mapping"
    assert (await ipr.map_orders_to_invasive_catalog(["胸腔穿刺抽液"], map_nonstrict)).state == "ready"
    assert "response_format" not in map_nonstrict.calls[0]

    rec_payload = {
        "schema_version": ipr.RECORD_SCHEMA_VERSION,
        "items": [{"id": "P01", "state": "documented", "record": "R01", "quote": "今日行胸腔穿刺抽液"}],
    }
    rec_strict = _StubClient(json.dumps(rec_payload, ensure_ascii=False), strict=True)
    rec_nonstrict = _MinimalNonStrictClient(json.dumps(rec_payload, ensure_ascii=False))
    triggers = [ipr.ProcedureTrigger(ipr.InvasiveProcedure("34.9100", "胸腔穿刺术"), date(2026, 6, 1))]
    rec_rows = [{"document_id": "r1", "record_time": "2026-06-01 10:00:00", "record_content": "今日行胸腔穿刺抽液顺利。"}]
    assert (await ipr.check_invasive_procedure_records(triggers, rec_rows, rec_strict)).state == "ready"
    assert rec_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_invasive_procedure_record"
    assert (await ipr.check_invasive_procedure_records(triggers, rec_rows, rec_nonstrict)).state == "ready"
    assert "response_format" not in rec_nonstrict.calls[0]

    # 2) anesthesia_visit_fact_extraction (mixed preop + postop)
    av_payload = {
        "schema_version": av.SCHEMA_VERSION,
        "documents": [
            {
                "document_ref": "d1",
                "fields": {"general_condition": {"state": "present", "quote": "一般情况可"}},
            },
            {
                "document_ref": "d2",
                "fields": {"extubation_status": {"state": "not_applicable", "quote": "椎管内麻醉未插管"}},
            },
        ],
    }
    av_strict = _StubClient(json.dumps(av_payload, ensure_ascii=False), strict=True)
    av_nonstrict = _MinimalNonStrictClient(json.dumps(av_payload, ensure_ascii=False))
    visit_docs = [
        av.VisitDocument("pre-1", "preanesthesia_visit", "一般情况可。", ("general_condition",)),
        av.VisitDocument("post-1", "postanesthesia_visit", "椎管内麻醉未插管。", ("extubation_status",)),
    ]
    assert (await av.extract_anesthesia_visit_facts(visit_docs, av_strict)).state == "ready"
    assert av_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_anesthesia_visit_facts"
    assert (await av.extract_anesthesia_visit_facts(visit_docs, av_nonstrict)).state == "ready"
    assert "response_format" not in av_nonstrict.calls[0]

    # 3) chemotherapy_administration_facts
    chemo_payload = {
        "schema_version": chemo.SCHEMA_VERSION,
        "documents": [{
            "document_ref": "d1",
            "coverage": "complete",
            "facts": [{
                "target": 0,
                "action": "administered",
                "quote": "今日予合成药A 100mg静滴",
                "drug_quote": "合成药A",
                "dose_quote": "100mg",
                "route_quote": "静滴",
                "date_quote": "今日",
            }],
        }],
    }
    chemo_strict = _StubClient(json.dumps(chemo_payload, ensure_ascii=False), strict=True)
    chemo_nonstrict = _MinimalNonStrictClient(json.dumps(chemo_payload, ensure_ascii=False))
    chemo_docs = [chemo.CourseDocument("c-1", "今日予合成药A 100mg静滴，无不适。")]
    assert (await chemo.extract_chemotherapy_administrations(chemo_docs, ["合成药A"], chemo_strict)).state == "ready"
    assert chemo_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_chemotherapy_administration"
    assert (await chemo.extract_chemotherapy_administrations(chemo_docs, ["合成药A"], chemo_nonstrict)).state == "ready"
    assert "response_format" not in chemo_nonstrict.calls[0]

    # 4) preop_discussion_rescue_verification
    pdrv_payload = {
        "schema_version": pdrv.SCHEMA_VERSION,
        "surgeries": [{
            "surgery_key": "S1",
            "verdict": "lifesaving_confirmed",
            "summary": "急诊抢救生命手术",
            "citations": [{"document_ref": "d1", "quote": "患者休克危及生命急行手术"}],
            "missing_evidence": [],
        }],
    }
    pdrv_strict = _StubClient(json.dumps(pdrv_payload, ensure_ascii=False), strict=True)
    pdrv_nonstrict = _MinimalNonStrictClient(json.dumps(pdrv_payload, ensure_ascii=False))
    pdrv_cands = [
        pdrv.SurgeryRescueCandidate(
            event_index=0,
            surgery_key="S1",
            surgery_name="急诊探查术",
            surgery_begin_time="2026-06-01 12:00:00",
            documents=(
                pdrv.RescueCandidateDocument(
                    document_ref="sr-1",
                    source_key="surgery_record",
                    document_title="手术记录",
                    record_time="2026-06-01 13:00:00",
                    body="患者休克危及生命急行手术探查。",
                ),
            ),
        )
    ]
    assert (await pdrv.verify_surgeries_lifesaving_purpose(pdrv_cands, pdrv_strict)).state == "ready"
    assert pdrv_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_preop_lifesaving_purpose"
    assert (await pdrv.verify_surgeries_lifesaving_purpose(pdrv_cands, pdrv_nonstrict)).state == "ready"
    assert "response_format" not in pdrv_nonstrict.calls[0]

    # 5) native_mdt_execution emergency confirmation
    mdt_payload = {"state": "emergency", "quote": "患者急诊抢救手术"}
    mdt_strict = _StubClient(json.dumps(mdt_payload, ensure_ascii=False), strict=True)
    mdt_nonstrict = _MinimalNonStrictClient(json.dumps(mdt_payload, ensure_ascii=False))
    state_s, _, _ = await nmdt._confirm_emergency_surgery(["患者急诊抢救手术。"], mdt_strict)
    assert state_s == "emergency"
    assert mdt_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_mdt_emergency_confirm"
    state_ns, _, _ = await nmdt._confirm_emergency_surgery(["患者急诊抢救手术。"], mdt_nonstrict)
    assert state_ns == "emergency"
    assert "response_format" not in mdt_nonstrict.calls[0]


@pytest.mark.asyncio
async def test_antimicrobial_diagnosis_course_body_exam_reason_strict_gating():
    # 1) antimicrobial_effect_extraction
    aee_payload = {
        "schema_version": aee.SCHEMA_VERSION,
        "assertions": [{
            "row_index": 0,
            "target_index": 0,
            "effect_state": "present",
            "safety_state": "absent",
            "quote": "予美罗培南抗感染后体温下降，疗效满意",
            "target_quote": "美罗培南",
        }],
    }
    aee_strict = _StubClient(json.dumps(aee_payload, ensure_ascii=False), strict=True)
    aee_nonstrict = _MinimalNonStrictClient(json.dumps(aee_payload, ensure_ascii=False))
    aee_docs = [{"record_content": "予美罗培南抗感染后体温下降，疗效满意。"}]
    assert (await aee._extract_antimicrobial_effects_uncached(
        aee_docs, ["美罗培南"], aee_strict, max_prompt_bytes=32000, max_completion_tokens=4096
    )).state == "ready"
    assert aee_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_antimicrobial_effect_safety"
    assert (await aee._extract_antimicrobial_effects_uncached(
        aee_docs, ["美罗培南"], aee_nonstrict, max_prompt_bytes=32000, max_completion_tokens=4096
    )).state == "ready"
    assert "response_format" not in aee_nonstrict.calls[0]

    # 2) prophylactic_antimicrobial_duration
    pad_payload = {
        "schema_version": pad.SCHEMA_VERSION,
        "documents": [{"id": "D1", "state": "present", "quote": "切口见脓性分泌物"}],
    }
    pad_strict = _StubClient(json.dumps(pad_payload, ensure_ascii=False), strict=True)
    pad_nonstrict = _MinimalNonStrictClient(json.dumps(pad_payload, ensure_ascii=False))
    pad_rows = [("c1", {"record_content": "术后第2天切口见脓性分泌物。"}, datetime(2026, 6, 2, 9, 0))]
    state_s, _, _ = await pad._infection_evidence(pad_rows, pad_strict)
    assert state_s == "recorded"
    assert pad_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_postop_infection_evidence"
    state_ns, _, _ = await pad._infection_evidence(pad_rows, pad_nonstrict)
    assert state_ns == "recorded"
    assert "response_format" not in pad_nonstrict.calls[0]

    # 3) diagnosis_change_extraction
    dce_payload = {
        "schema_version": dce.SCHEMA_VERSION,
        "items": [{
            "local_doc_id": "doc_01",
            "reason_state": "present",
            "reason_quote": "结合化验结果补充诊断",
            "basis_state": "missing",
            "basis_quote": "",
        }],
    }
    dce_strict = _StubClient(json.dumps(dce_payload, ensure_ascii=False), strict=True)
    dce_nonstrict = _MinimalNonStrictClient(json.dumps(dce_payload, ensure_ascii=False))
    dce_docs = [dce.DiagnosisChangeDocumentInput("doc_01", "daily_course_record", "结合化验结果补充诊断低钾血症。")]
    res_dce_s, _, _ = await dce._extract_once(dce_docs, dce_strict)
    assert res_dce_s.state == "ready"
    assert dce_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_diagnosis_change_documentation"
    res_dce_ns, _, _ = await dce._extract_once(dce_docs, dce_nonstrict)
    assert res_dce_ns.state == "ready"
    assert "response_format" not in dce_nonstrict.calls[0]

    # 4) diagnosis_scope_extraction
    dse_payload = {
        "schema_version": dse.SCHEMA_VERSION,
        "documents": [{
            "row_index": 0,
            "coverage": "complete",
            "assertions": [{
                "scope": "diagnosis",
                "diagnosis_state": "unresolved",
                "polarity": "affirmed",
                "temporal_scope": "current",
                "association": "explicit",
                "quote": "发热原因待查",
                "problem_quote": "发热",
                "uncertainty_quote": "原因待查",
            }],
        }],
    }
    dse_strict = _StubClient(json.dumps(dse_payload, ensure_ascii=False), strict=True)
    dse_nonstrict = _MinimalNonStrictClient(json.dumps(dse_payload, ensure_ascii=False))
    dse_docs = [{"record_content": "患者发热原因待查，完善相关检查。"}]
    assert (await dse.extract_diagnosis_scope(dse_docs, dse_strict, max_prompt_bytes=32000, max_completion_tokens=4096)).state == "ready"
    assert dse_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_diagnosis_scope_facts"
    assert (await dse.extract_diagnosis_scope(dse_docs, dse_nonstrict, max_prompt_bytes=32000, max_completion_tokens=4096)).state == "ready"
    assert "response_format" not in dse_nonstrict.calls[0]

    # 5) discharge_diagnosis_equivalence
    dde_payload = {
        "schema_version": dde.SCHEMA_VERSION,
        "items": [{"id": "A1", "match": "W1", "relation": "same"}],
    }
    dde_strict = _StubClient(json.dumps(dde_payload, ensure_ascii=False), strict=True)
    dde_nonstrict = _MinimalNonStrictClient(json.dumps(dde_payload, ensure_ascii=False))
    assert (await dde.extract_discharge_diagnosis_equivalence(["原发性高血压"], ["血压升高待排"], dde_strict)).state == "ready"
    assert dde_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_discharge_diagnosis_equivalence"
    assert (await dde.extract_discharge_diagnosis_equivalence(["原发性高血压"], ["血压升高待排"], dde_nonstrict)).state == "ready"
    assert "response_format" not in dde_nonstrict.calls[0]

    # 6) course_body_fact_extraction
    cb_payload = {
        "schema_version": cb.SCHEMA_VERSION,
        "documents": [{"document_ref": "c1", "clinical_body": {"state": "present", "quote": "患者精神可，无发热。"}}],
    }
    cb_strict = _StubClient(json.dumps(cb_payload, ensure_ascii=False), strict=True)
    cb_nonstrict = _MinimalNonStrictClient(json.dumps(cb_payload, ensure_ascii=False))
    cb_docs = [cb.CourseBodyDocument("doc-1", "daily_course_record", "患者精神可，无发热。")]
    assert (await cb.extract_course_body_facts(cb_docs, cb_strict)).state == "ready"
    assert cb_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_course_body_facts"
    assert (await cb.extract_course_body_facts(cb_docs, cb_nonstrict)).state == "ready"
    assert "response_format" not in cb_nonstrict.calls[0]

    # 7) exam_reason_check
    er_payload = {
        "schema_version": er.SCHEMA_VERSION,
        "docs": [{
            "event_position": 1,
            "course_doc_ref": "c1",
            "quote_type": "reason_stated",
            "quote": "完善胸部CT了解肺部情况",
        }],
    }
    er_strict = _StubClient(json.dumps(er_payload, ensure_ascii=False), strict=True)
    er_nonstrict = _MinimalNonStrictClient(json.dumps(er_payload, ensure_ascii=False))
    projection = ExamLabTextProjection(
        context="",
        document_refs=frozenset({"c1"}),
        course_times={"c1": datetime(2026, 6, 2, 8, 0)},
        course_candidates={"c1": ("今日拟完善胸部CT了解肺部情况。", datetime(2026, 6, 2, 8, 0))},
    )
    er_targets = {1: er._Target(("c1",), ("胸部CT平扫",), "2026-06-02 10:00:00", "")}
    er_res_s = await er._check_reason_batch(
        projection, wrap_luxian_0609_llm_client(er_strict), er_targets, er.CallBudget()
    )
    assert er_res_s.state == "ready"
    assert er_strict.calls[0]["response_format"]["json_schema"]["name"] == "lx0609_exam_reason_check"
    er_res_ns = await er._check_reason_batch(
        projection, wrap_luxian_0609_llm_client(er_nonstrict), er_targets, er.CallBudget()
    )
    assert er_res_ns.state == "ready"
    assert "response_format" not in er_nonstrict.calls[0]


def test_consultation_stage_two_generate_kwargs_gating():
    rec = nce._Recommendation(
        recommendation_ref="c1#r1",
        action_type="medication",
        source_quote="建议予以对症治疗",
        normalized_action="对症治疗",
        opinion_ref="c1",
    )
    obs = nce._ObservedTime(datetime(2026, 6, 1, 10, 0), True)
    comp = (nce._CompletedRecommendation(episode_ref="c1", recommendation=rec, opinion_time=obs),)
    course_cand = (nce._CandidateDocument("course_1", "daily_course_record", obs, "已予对症治疗"),)
    allowed = {"c1#r1": frozenset({"course_1"})}

    strict = _StubClient("{}", strict=True)
    nonstrict = _StubClient("{}", strict=False)
    strict_kwargs = nce._stage_two_generate_kwargs(
        strict, completed=comp, candidates=course_cand, allowed_refs=allowed
    )
    assert strict_kwargs["response_format"]["json_schema"]["name"] == "lx0609_consultation_execution_compact"
    assert "enable_thinking" not in strict_kwargs
    assert nce._stage_two_generate_kwargs(
        nonstrict, completed=comp, candidates=course_cand, allowed_refs=allowed
    ) == {}
