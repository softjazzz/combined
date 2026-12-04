"""0609 抽取器的结构化输出参数：只对声明能力的正式客户端关闭 thinking。"""
from __future__ import annotations

import json
import jsonschema
import pytest

from app.services.luxian_0609.structured_output import (
    structured_output_kwargs,
    supports_strict_json_schema,
    unwrap_complete_json_fence,
)
from app.services.luxian_0609.llm_prompt_privacy import wrap_luxian_0609_llm_client
from app.services.luxian_0609.course_quality.rule_077 import _EvidencePassage, _output_options


class _Capable:
    def supports_strict_json_schema(self):
        return True


class _DisableThinkingOnly:
    def supports_strict_json_schema(self):
        return False

    def supports_structured_disable_thinking(self):
        return True


class _StrictOnlyForceThinking:
    def supports_strict_json_schema(self):
        return True

    def supports_structured_disable_thinking(self):
        return False


class _Incapable:
    def supports_strict_json_schema(self):
        return False


class _Broken:
    def supports_strict_json_schema(self):
        raise RuntimeError("capability probe failed")


def test_capable_client_disables_thinking_without_json_object_constraint():
    # json_object 与关闭 thinking 叠加会让真实模型输出空事实对象，因此不附加。
    assert structured_output_kwargs(_Capable()) == {"enable_thinking": False}
    assert supports_strict_json_schema(_Capable()) is True


def test_decoupled_disable_thinking_and_strict_schema_capabilities():
    client = _DisableThinkingOnly()
    wrapped = wrap_luxian_0609_llm_client(client)
    assert structured_output_kwargs(wrapped) == {"enable_thinking": False}
    assert supports_strict_json_schema(wrapped) is False

    # rule_077 保留小预算思考，且只在 strict schema 可用时附加 response_format
    passages = {"p01": _EvidencePassage("ref-1", "合成鉴别诊断原文片段")}
    opts = _output_options(wrapped, passages)
    assert opts == {"enable_thinking": True, "thinking_budget": 256}
    assert "response_format" not in opts

    # 强制思考但支持 strict schema 的模型：只发 response_format，不发思考控制参数
    forced = wrap_luxian_0609_llm_client(_StrictOnlyForceThinking())
    assert structured_output_kwargs(forced) == {}
    assert supports_strict_json_schema(forced) is True
    forced_opts = _output_options(forced, passages)
    assert "enable_thinking" not in forced_opts
    assert forced_opts["response_format"]["type"] == "json_schema"


def test_other_clients_keep_default_kwargs():
    for client in (_Incapable(), _Broken(), object(), None):
        assert structured_output_kwargs(client) == {}
        assert supports_strict_json_schema(client) is False


def test_unwrap_complete_json_fence_strict_boundaries():
    assert unwrap_complete_json_fence('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert unwrap_complete_json_fence('  ```JSON\r\n{"a": 1}\r\n```  ') == '{"a": 1}'
    assert unwrap_complete_json_fence('```\n{"a": 1}\n```') == '{"a": 1}'
    # 前后夹杂解释文本或未闭合围栏，保持原样交给严格解析器拒收
    prose = '说明如下：\n```json\n{"a": 1}\n```'
    assert unwrap_complete_json_fence(prose) == prose
    trailing = '```json\n{"a": 1}\n```\n以上。'
    assert unwrap_complete_json_fence(trailing) == trailing
    unclosed = '```json\n{"a": 1}'
    assert unwrap_complete_json_fence(unclosed) == unclosed


@pytest.mark.asyncio
async def test_malignancy_pathology_and_discharge_med_fences_and_strict_schema():
    from app.services.luxian_0609.malignancy_fact import (
        MalignancyFactResolver,
        MalignancySource,
        SCHEMA_VERSION as MALIGNANCY_SCHEMA,
    )
    from app.services.luxian_0609.pathology_documentation_extraction import (
        PathologyDocument,
        PathologyEvent,
        SCHEMA_VERSION as PATHOLOGY_SCHEMA,
        extract_pathology_documentation_facts,
    )
    from app.services.luxian_0609.extended_document.discharge_medication_extraction import (
        SCHEMA_VERSION as DISCHARGE_MED_SCHEMA,
        extract_discharge_medications,
    )

    class _StubClient:
        def __init__(self, content: str, *, strict: bool) -> None:
            self._content = content
            self._strict = strict
            self.calls: list[dict] = []

        def supports_strict_json_schema(self) -> bool:
            return self._strict

        def supports_structured_disable_thinking(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs):
            self.calls.append(dict(kwargs))
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": self._content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
                "_api_time": 0.1,
            }

    # 1) malignancy_fact: 接受完整围栏 + strict 客户端附带合法 json_schema；拒绝夹带杂文
    mal_payload = {"schema_version": MALIGNANCY_SCHEMA, "results": [{"ref": "D01", "state": "explicit_nonmalignant"}]}
    mal_fenced = f"```json\n{json.dumps(mal_payload, ensure_ascii=False)}\n```"
    mal_strict = _StubClient(mal_fenced, strict=True)
    mal_sources = (MalignancySource("diagnosis", "present", ({"diagnosis_name": "合成良性诊断"},)),)
    mal_res = await MalignancyFactResolver(mal_strict).resolve(mal_sources)
    assert mal_res.state == "absent"
    assert len(mal_strict.calls) == 1
    mal_rf = mal_strict.calls[0]["response_format"]
    assert mal_rf["type"] == "json_schema"
    jsonschema.validate(mal_payload, mal_rf["json_schema"]["schema"])

    mal_nonstrict = _StubClient(mal_fenced, strict=False)
    assert (await MalignancyFactResolver(mal_nonstrict).resolve(mal_sources)).state == "absent"
    assert "response_format" not in mal_nonstrict.calls[0]

    mal_prose = _StubClient("分析如下：\n" + mal_fenced, strict=False)
    assert (await MalignancyFactResolver(mal_prose).resolve(mal_sources)).state == "technical_error"

    # 2) pathology_documentation_extraction: strict 客户端附带合法 json_schema，非 strict 不附带
    path_payload = {
        "schema_version": PATHOLOGY_SCHEMA,
        "events": [{"event": "e1", "state": "documented", "document": "d1", "quote": "病理示慢性炎症"}],
    }
    path_strict = _StubClient(f"```json\n{json.dumps(path_payload, ensure_ascii=False)}\n```", strict=True)
    path_res = await extract_pathology_documentation_facts(
        sampling=False,
        events=(PathologyEvent("e1", "胃窦组织", "慢性炎症", "2026-01-02 10:00"),),
        documents=(PathologyDocument("doc-1", "病程记录", "2026-01-03 09:00", "今日查看病理示慢性炎症。"),),
        llm_client=path_strict,
    )
    assert path_res.state == "ready"
    path_rf = path_strict.calls[0]["response_format"]
    assert path_rf["type"] == "json_schema"
    jsonschema.validate(path_payload, path_rf["json_schema"]["schema"])

    path_nonstrict = _StubClient(json.dumps(path_payload, ensure_ascii=False), strict=False)
    assert (await extract_pathology_documentation_facts(
        sampling=False,
        events=(PathologyEvent("e1", "胃窦组织", "慢性炎症", "2026-01-02 10:00"),),
        documents=(PathologyDocument("doc-1", "病程记录", "2026-01-03 09:00", "今日查看病理示慢性炎症。"),),
        llm_client=path_nonstrict,
    )).state == "ready"
    assert "response_format" not in path_nonstrict.calls[0]

    # 3) discharge_medication_extraction: 接受完整围栏 + strict 客户端附带合法 json_schema；拒绝夹带杂文
    med_text = "出院带药：阿司匹林肠溶片 100mg 口服 每日1次。"
    med_payload = {
        "schema_version": DISCHARGE_MED_SCHEMA,
        "state": "medications_present",
        "items": [
            {
                "drug_name": {"state": "present", "quote": "阿司匹林肠溶片"},
                "dose": {"judgement": "complete", "quote": "100mg", "evidence_quote": "阿司匹林肠溶片 100mg"},
                "route": {"state": "present", "quote": "口服"},
                "medication_time": {"state": "present", "quote": "每日1次"},
            }
        ],
    }
    med_fenced = f"```json\n{json.dumps(med_payload, ensure_ascii=False)}\n```"
    med_strict = _StubClient(med_fenced, strict=True)
    med_res = await extract_discharge_medications(med_text, med_strict)
    assert med_res.state == "ready"
    med_rf = med_strict.calls[0]["response_format"]
    assert med_rf["type"] == "json_schema"
    jsonschema.validate(med_payload, med_rf["json_schema"]["schema"])

    med_nonstrict = _StubClient(med_fenced, strict=False)
    assert (await extract_discharge_medications(med_text, med_nonstrict)).state == "ready"
    assert "response_format" not in med_nonstrict.calls[0]

    med_prose = _StubClient("说明：\n" + med_fenced, strict=False)
    assert (await extract_discharge_medications(med_text, med_prose)).state == "technical_error"


@pytest.mark.asyncio
async def test_antimicrobial_order_reason_strict_schema_and_fences(monkeypatch, tmp_path):
    from datetime import datetime
    from app.services.luxian_0609.extended_document.antimicrobial_order_reason import (
        AntimicrobialUseEvent,
        SCHEMA_VERSION as REASON_SCHEMA,
        SPECIAL_SCHEMA_VERSION,
        WindowDocument,
        extract_antimicrobial_reasons,
        extract_special_antimicrobial_approvals,
    )

    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(tmp_path))

    class _StubClient:
        def __init__(self, content: str, *, strict: bool) -> None:
            self._content = content
            self._strict = strict
            self.calls: list[dict] = []

        def supports_strict_json_schema(self) -> bool:
            return self._strict

        def supports_structured_disable_thinking(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs):
            self.calls.append(dict(kwargs))
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": self._content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            }

    events = (
        AntimicrobialUseEvent(
            event_id="E1",
            antimicrobial="美罗培南",
            kind="start",
            time=datetime(2026, 1, 2, 9, 0),
            orders=(),
        ),
    )
    docs = (
        WindowDocument(
            doc_ref="D1",
            source_key="daily_course_record",
            row={},
            time=datetime(2026, 1, 2, 10, 0),
            text="考虑肺部感染，经验性使用美罗培南抗感染，感染科主任会诊同意使用美罗培南。",
        ),
    )
    per_event = {"E1": ("D1",)}

    reason_payload = {
        "schema_version": REASON_SCHEMA,
        "events": [
            {
                "event_id": "E1",
                "documented_use": "yes",
                "infection_judgment_quote": "考虑肺部感染",
                "selection_reason_quote": "经验性使用美罗培南抗感染",
                "prophylaxis_quote": "",
                "specimen_quote": "",
                "planned_duration_quote": "",
                "stop_reason_quote": "",
                "quote_doc_refs": {
                    "infection_judgment": "D1",
                    "selection_reason": "D1",
                    "prophylaxis": "",
                    "specimen": "",
                    "planned_duration": "",
                    "stop_reason": "",
                },
            }
        ],
    }
    strict_reason = _StubClient(f"```json\n{json.dumps(reason_payload, ensure_ascii=False)}\n```", strict=True)
    res_reason = await extract_antimicrobial_reasons(events, docs, per_event, strict_reason)
    assert res_reason.state == "ready"
    rf1 = strict_reason.calls[0]["response_format"]
    assert rf1["type"] == "json_schema"
    assert rf1["json_schema"]["name"] == "lx0609_antimicrobial_order_reason"
    jsonschema.validate(reason_payload, rf1["json_schema"]["schema"])

    special_payload = {
        "schema_version": SPECIAL_SCHEMA_VERSION,
        "events": [
            {
                "event_id": "E1",
                "documented_use": "yes",
                "approval_quote": "感染科主任会诊同意使用美罗培南",
                "emergency_indication_quote": "",
                "quote_doc_refs": {"approval": "D1", "emergency_indication": ""},
            }
        ],
    }
    strict_special = _StubClient(f"```json\n{json.dumps(special_payload, ensure_ascii=False)}\n```", strict=True)
    res_special = await extract_special_antimicrobial_approvals(events, docs, per_event, strict_special)
    assert res_special.state == "ready"
    rf2 = strict_special.calls[0]["response_format"]
    assert rf2["type"] == "json_schema"
    assert rf2["json_schema"]["name"] == "lx0609_special_antimicrobial_approval"
    jsonschema.validate(special_payload, rf2["json_schema"]["schema"])

    # 非 strict 客户端（例如仅支持关思考）：不附加 response_format，使用独立目录绕开冻结缓存
    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(tmp_path / "ns"))
    ns_client = _StubClient(json.dumps(reason_payload, ensure_ascii=False), strict=False)
    assert (await extract_antimicrobial_reasons(events, docs, per_event, ns_client)).state == "ready"
    assert "response_format" not in ns_client.calls[0]
    assert ns_client.calls[0]["enable_thinking"] is False


def test_rule_018_output_options_strict_schema_and_failure_categories():
    from app.services.luxian_0609.course_quality.rule_018 import (
        _lx018_failure_category,
        _lx018_output_options,
        _lx018_response_format,
    )

    strict_opts = _lx018_output_options(_Capable())
    assert strict_opts["enable_thinking"] is False
    rf = strict_opts["response_format"]
    assert rf["type"] == "json_schema"
    assert rf["json_schema"]["name"] == "lx0609_rule_018_atomic_facts"

    sample = {
        "chief_signal_kind": "localized_symptom_or_sign",
        "chief_complaint_signals": ["反复胸痛"],
        "anatomic_relation": "supports",
        "laterality_relation": "not_applicable",
        "symptom_relation": "supports",
        "disease_course_relation": "not_applicable",
        "disease_direction_relation": "supports",
        "medical_analysis": "主诉胸痛指向冠脉相关疾病。",
    }
    jsonschema.validate(sample, rf["json_schema"]["schema"])
    assert rf == _lx018_response_format()

    # 仅支持关思考的客户端不附带 response_format
    disable_only_opts = _lx018_output_options(_DisableThinkingOnly())
    assert disable_only_opts == {"enable_thinking": False}
    assert _lx018_output_options(_Incapable()) == {}

    # 脱敏固定分类码校验（不含任何原文或自由文本）
    assert _lx018_failure_category({"content": "not json"}) == "invalid_json"
    bad_signals = {**sample, "chief_complaint_signals": ["不存在的同义改写"]}
    assert (
        _lx018_failure_category(
            {"content": json.dumps(bad_signals, ensure_ascii=False)},
            chief_complaint="反复胸痛3天",
        )
        == "signals_ungrounded_or_invalid"
    )
    bad_enum = {**sample, "chief_signal_kind": "other_kind"}
    assert (
        _lx018_failure_category(
            {"content": json.dumps(bad_enum, ensure_ascii=False)},
            chief_complaint="反复胸痛3天",
        )
        == "invalid_signal_kind"
    )


@pytest.mark.asyncio
async def test_rule_018_typed_execution_passes_strict_schema_on_initial_and_retry(caplog):
    import logging
    from app.services.luxian_0609 import native_course_quality_execution as course
    from app.services.luxian_0609.decision_binding import (
        bind_and_reduce_luxian_0609_rule_decisions,
    )
    from app.services.luxian_0609.decision_reducer import CustomerFinalState
    from app.services.luxian_0609.evidence_snapshot_provider import (
        SnapshotSourceRows,
        build_luxian_0609_evidence_read_session,
    )

    def read(**kwargs):
        source_key = kwargs["source_key"]
        if source_key == "admission_record":
            rows = [
                {
                    "chief_complaint": "反复胸痛3天",
                    "history_of_present_illness": "合成现病史：3天前无明显诱因出现胸痛。",
                    "record_datetime": "2026-07-16 09:00:00",
                }
            ]
        elif source_key == "diagnosis":
            rows = [
                {
                    "diagnosis_type": "初步诊断",
                    "diagnosis_no": "1",
                    "diagnosis_name": "冠心病",
                }
            ]
        else:
            rows = []
        return SnapshotSourceRows.create(
            source_key=source_key, rows=rows, truncated=False, limit_rows=50
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-01-01-02",),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-07-16T12:00:00+08:00",
        row_reader=read,
    )
    valid_payload = {
        "chief_signal_kind": "localized_symptom_or_sign",
        "chief_complaint_signals": ["反复胸痛"],
        "anatomic_relation": "supports",
        "laterality_relation": "not_applicable",
        "symptom_relation": "supports",
        "disease_course_relation": "not_applicable",
        "disease_direction_relation": "supports",
        "medical_analysis": "主诉胸痛指向冠脉相关疾病。",
    }
    bad_payload = {**valid_payload, "chief_complaint_signals": ["同义改写未命中原文"]}

    class _TypedStubClient:
        def __init__(self, payloads: list[dict], *, strict: bool) -> None:
            self._payloads = list(payloads)
            self._strict = strict
            self.calls: list[dict] = []

        def supports_strict_json_schema(self) -> bool:
            return self._strict

        def supports_structured_disable_thinking(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs):
            self.calls.append(dict(kwargs))
            payload = self._payloads.pop(0)
            return {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(payload, ensure_ascii=False)},
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            }

    strict_client = _TypedStubClient([bad_payload, valid_payload], strict=True)
    with caplog.at_level(
        logging.WARNING,
        logger="app.services.luxian_0609.native_course_quality_execution",
    ):
        res_strict = await course.execute_luxian_0609_native_course_quality_rules(
            rule_ids=("LX0609-01-01-02",),
            decision_rule_ids=("LX0609-01-01-02",),
            wrapper_rules=[],
            evidence_payload=None,
            llm_client=strict_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_strict.decisions,
        expected_rule_ids=("LX0609-01-01-02",),
        snapshot=session.snapshot,
    )
    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert len(strict_client.calls) == 2
    for call_kwargs in strict_client.calls:
        assert call_kwargs["enable_thinking"] is False
        rf = call_kwargs["response_format"]
        assert rf["type"] == "json_schema"
        assert rf["json_schema"]["name"] == "lx0609_rule_018_atomic_facts"
    assert any("signals_ungrounded_or_invalid" in rec.message for rec in caplog.records)
    assert all("反复胸痛" not in rec.message for rec in caplog.records)

    # 非 strict 客户端（例如仅支持关思考）：typed 路径同样不附带 response_format
    nonstrict_client = _TypedStubClient([valid_payload], strict=False)
    res_ns = await course.execute_luxian_0609_native_course_quality_rules(
        rule_ids=("LX0609-01-01-02",),
        decision_rule_ids=("LX0609-01-01-02",),
        wrapper_rules=[],
        evidence_payload=None,
        llm_client=nonstrict_client,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced_ns = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_ns.decisions,
        expected_rule_ids=("LX0609-01-01-02",),
        snapshot=session.snapshot,
    )
    assert reduced_ns[0].final_state is CustomerFinalState.COMPLIANT
    assert len(nonstrict_client.calls) == 1
    assert nonstrict_client.calls[0]["enable_thinking"] is False
    assert "response_format" not in nonstrict_client.calls[0]


def test_exam_secondary_and_rule_009_strict_json_schemas_and_prompt_boundaries():
    from app.services.luxian_0609.course_quality.rules_008_009 import (
        _rule_009_response_format,
        _rule_009_semantic_prompt,
    )
    from app.services.luxian_0609.exam_finding_analysis import (
        SCHEMA_VERSION as ANALYSIS_SCHEMA,
        _analysis_output_kwargs,
        _prompt as analysis_prompt,
        _response_format as analysis_rf,
    )
    from app.services.luxian_0609.exam_finding_relevance import (
        SCHEMA_VERSION as RELEVANCE_SCHEMA,
        _response_format as relevance_rf,
    )
    from app.services.luxian_0609.exam_result_record_check import (
        SCHEMA_VERSION as RECORD_SCHEMA,
        _output_options as record_output_options,
        _response_format as record_rf,
    )
    from app.services.luxian_0609.extended_document.antimicrobial_order_reason import (
        AntimicrobialUseEvent,
        WindowDocument,
        _special_prompt,
    )
    from datetime import datetime

    # 1) exam_finding_relevance strict schema
    rel = relevance_rf([1, 2])
    assert rel["type"] == "json_schema"
    assert rel["json_schema"]["name"] == "lx0609_exam_finding_relevance"
    jsonschema.validate(
        {
            "schema_version": RELEVANCE_SCHEMA,
            "events": [
                {"event_position": 1, "relevance": "related_abnormal"},
                {"event_position": 2, "relevance": "incidental_only"},
            ],
        },
        rel["json_schema"]["schema"],
    )

    # 2) exam_result_record_check strict schema + non-strict isolation
    rec = record_rf({1: ("D07-01", "D07-02")})
    assert rec["type"] == "json_schema"
    assert rec["json_schema"]["name"] == "lx0609_exam_result_record"
    jsonschema.validate(
        {
            "schema_version": RECORD_SCHEMA,
            "docs": [
                {
                    "event_position": 1,
                    "course_doc_ref": "D07-01",
                    "quote_type": "result_recorded",
                    "quote": "胸部CT提示右下肺渗出",
                    "report_span": "右下肺渗出",
                },
                {
                    "event_position": 1,
                    "course_doc_ref": "D07-02",
                    "quote_type": "none",
                    "quote": "",
                    "report_span": "",
                },
            ],
        },
        rec["json_schema"]["schema"],
    )
    assert "response_format" in record_output_options(_Capable(), {1: ("D07-01",)})
    assert "response_format" not in record_output_options(_DisableThinkingOnly(), {1: ("D07-01",)})
    assert record_output_options(_DisableThinkingOnly(), {1: ("D07-01",)}) == {"enable_thinking": False}

    # 3) exam_finding_analysis strict schema (preserves thinking budget)
    ana = analysis_rf({1: ("D07-01",)})
    assert ana["type"] == "json_schema"
    assert ana["json_schema"]["name"] == "lx0609_exam_finding_analysis"
    jsonschema.validate(
        {
            "schema_version": ANALYSIS_SCHEMA,
            "docs": [
                {
                    "event_position": 1,
                    "course_doc_ref": "D07-01",
                    "quote_type": "finding_linked",
                    "course_fragment_ids": ["D07-01:C1"],
                    "report_fragment_id": "E1:R1",
                    "basis_fragment_ids": ["D07-01:C2"],
                    "basis_relation": "same_finding",
                }
            ],
        },
        ana["json_schema"]["schema"],
    )
    assert _analysis_output_kwargs(_Capable()) == {"enable_thinking": True, "thinking_budget": 1000}
    from app.services.luxian_0609.exam_lab_fact_extraction import ExamLabTextProjection
    ana_prompt = analysis_prompt(
        ExamLabTextProjection(
            context="",
            document_refs=(),
            course_times={},
            course_candidates={"D07-01": ("合成病程记录正文", None, "daily_course_record")},
        ),
        {1: ("合成多异常报告：异常甲；异常乙。", ("D07-01",))},
    )
    assert "若同一份报告包含多项异常，须通览全部report_fragments" in ana_prompt
    assert "不得跨疾病或跨异常借用" in ana_prompt

    # 4) rule_009 strict schema (including empty course_refs) + prompt boundaries
    r009_rf = _rule_009_response_format(("E01", "E02"), ("C01", "C02"))
    assert r009_rf["type"] == "json_schema"
    assert r009_rf["json_schema"]["name"] == "lx0609_rule_009_change_events"
    jsonschema.validate(
        {
            "events": [
                {
                    "event_ref": "E01",
                    "change_category": "exam_lab",
                    "is_explicit_change": True,
                    "corresponding_course_ref": "C01",
                },
                {
                    "event_ref": "E02",
                    "change_category": "exam_lab",
                    "is_explicit_change": False,
                    "corresponding_course_ref": "",
                },
            ]
        },
        r009_rf["json_schema"]["schema"],
    )
    r009_empty = _rule_009_response_format(("E01",), ())
    assert r009_empty["json_schema"]["schema"]["properties"]["events"]["items"]["properties"]["corresponding_course_ref"]["enum"] == [""]
    r009_prompt = _rule_009_semantic_prompt(
        context="[external_event_ref=E01] 合成检验",
        event_refs=("E01",),
        course_refs=("C01",),
        event_course_refs={"E01": ("C01",)},
    )
    assert "持续异常但较前次处于相近水平" in r009_prompt
    assert "优先选择事件后最早记录该变化" in r009_prompt

    # 5) 05-01-06 prompt forbids quoting consultation invitation headers alone
    sp_prompt = _special_prompt(
        (AntimicrobialUseEvent("E1", "美罗培南", "start", datetime(2026, 1, 2, 9, 0), ()),),
        (WindowDocument("D1", "consultation_record", {}, datetime(2026, 1, 2, 10, 0), "合成会诊记录"),),
        {"E1": ("D1",)},
    )
    assert "仅写邀请某科/医师会诊的导语或标题" in sp_prompt
