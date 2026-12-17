"""出院记录族（08-01-01/02/04/05、08-02-02）精准修复与反例回归测试（纯合成数据，零 PHI）。"""

from __future__ import annotations

import json
import pytest

from app.services import case_material_snapshot
from app.services.luxian_0609 import malignancy_fact
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_snapshot_provider import build_luxian_0609_evidence_read_session
from app.services.luxian_0609.extended_document import (
    discharge_approval_extraction,
    discharge_course_content,
    discharge_course_stages,
    discharge_documentation,
)
from app.services.luxian_0609.extended_document.discharge_fallback_semantics import (
    verify_death_discharge_row_consistency,
    verify_discharge_order_no_medications,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.material_review import material_review
from tests.unit.test_luxian_0609_discharge_course_content import TEXT
from tests.unit.test_lx0609_affirmative_applicability_remediation import (
    _auto_material_state,
    _make_row_reader,
    _project_pipeline,
)


class _StaticLLMClient:
    def __init__(self, responses, *, raise_exc: Exception | None = None):
        self._responses = list(responses) if isinstance(responses, list) else [responses]
        self._raise_exc = raise_exc
        self.prompts: list[str] = []
        self.kwargs_list: list[dict] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs):
        self.prompts.append(prompt)
        self.kwargs_list.append(kwargs)
        if self._raise_exc is not None:
            raise self._raise_exc
        idx = min(len(self.prompts) - 1, len(self._responses) - 1)
        return self._responses[idx]


def _openai_json(payload: dict) -> dict:
    return {
        "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
    }


async def _eval_discharge_rules(rule_ids, rows, client=None, *, submitted_sample: bool = False):
    state = _auto_material_state(rows)
    if submitted_sample:
        state.pop("automatic_material", None)
        state["identity"] = ["I", "pdfp_synth", "pdfv_synth"]
        state["binding"] = "pdf-material-v1:test"
        state["schema"] = "cdm"
        state["columns"] = {k: ["document_id", "prescription_id"] for k in ("discharge_record", "inpat_prescription", "inpat_prescription_item")}
        state["read_contract"] = {
            "table_identity_columns": {k: ["institute_id", "patient_id", "visit_id"] for k in ("discharge_record", "inpat_prescription", "inpat_prescription_item")}
        }
        state["tables"] = {k: list(rows.get(k, ())) for k in ("discharge_record", "inpat_prescription", "inpat_prescription_item")}
    with material_review(), case_material_snapshot.activate(state):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=tuple(rule_ids),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema="cdm",
            created_at="2026-06-05T10:00:00+08:00",
            evaluation_as_of_date="2026-06-05",
            row_reader=_make_row_reader(rows),
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=tuple(rule_ids),
            decision_rule_ids=tuple(rule_ids),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=client,
        )
        finals = {}
        decisions = {d.rule_id: d for d in execution.decisions}
        for rule_id in rule_ids:
            reduced, canonical, envelope, _ = _project_pipeline(
                rule_id=rule_id,
                decisions=(decisions[rule_id],),
                display_facts=tuple(
                    item for item in execution.customer_display_facts if item[0] == rule_id
                ),
                session=session,
            )
            assert canonical["status"] == envelope["status"] == reduced.final_state.value
            finals[rule_id] = canonical
    return finals, decisions, execution


# ---------------------------------------------------------------------------
# 1) 08-01-01: 正文落款「记录时间」硬边界解析
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("footer", "expected_status", "expected_reason"),
    [
        ("记录时间：2026年06月03日 16:30", "compliant", "requirement_within_threshold"),
        ("记录时间：2026年06月04日 15:00", "non_compliant", "threshold_exceeded"),
        ("记录时间：", "data_gap", "authoritative_time_missing"),
        ("记录时间：2026年06月03日", "data_gap", "authoritative_time_missing"),
        (
            "记录时间：2026年06月03日 16:30\n记录时间：2026年06月04日 18:00",
            "data_gap",
            "authoritative_time_conflict",
        ),
    ],
)
async def test_08_01_01_body_footer_record_time_boundaries(footer, expected_status, expected_reason):
    row = {
        "document_id": "D1",
        "discharge_datetime": "2026-06-03 10:00:00",
        "record_time": None,
        "submit_datetime": "2026-06-03 12:00:00",
        "record_content": f"{TEXT}\n医师签名：合成医师\n{footer}",
    }
    finals, _, _ = await _eval_discharge_rules(("LX0609-08-01-01",), {"discharge_record": [row]})
    assert (finals["LX0609-08-01-01"]["status"], finals["LX0609-08-01-01"]["reason_code"]) == (
        expected_status,
        expected_reason,
    )


@pytest.mark.asyncio
async def test_08_01_01_structured_record_time_column_takes_precedence_over_footer():
    row = {
        "document_id": "D1",
        "discharge_datetime": "2026-06-03 10:00:00",
        "record_time": "2026-06-04 12:00:00",
        "record_content": f"{TEXT}\n记录时间：2026年06月03日 11:00",
    }
    finals, _, _ = await _eval_discharge_rules(("LX0609-08-01-01",), {"discharge_record": [row]})
    assert finals["LX0609-08-01-01"]["status"] == "non_compliant"
    assert finals["LX0609-08-01-01"]["customer_display_facts"]["record_time"] == "2026-06-04 12:00:00"


# ---------------------------------------------------------------------------
# 2) 死亡记录 + 出院表终末行：兜底 LLM 一致性核验与反例
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_wrapper",
    [
        lambda p: {"choices": [{"message": {"content": json.dumps(p, ensure_ascii=False)}}]},
        lambda p: {"content": json.dumps(p, ensure_ascii=False)},
        lambda p: {"text": json.dumps(p, ensure_ascii=False)},
        lambda p: {"output_text": json.dumps(p, ensure_ascii=False)},
        lambda p: {"response": json.dumps(p, ensure_ascii=False)},
    ],
)
async def test_death_discharge_consistency_accepts_all_response_shapes_and_redacts_privacy(response_wrapper):
    payload = {
        "results": [
            {
                "doc_id": "D1",
                "status": "death_consistent",
                "evidence_quote": "出院医嘱：终末尸体料理。",
            }
        ]
    }
    client = _StaticLLMClient(response_wrapper(payload))
    outcome = await verify_death_discharge_row_consistency(
        conflicting_discharge_rows=(
            {
                "document_id": "D1",
                "discharge_order": "终末尸体料理。",
                "treatment_course": "患者张三，电话13800138000，抢救无效临床死亡。",
            },
        ),
        death_rows=({"document_title": "死亡记录", "death_datetime": "2026-06-03 10:00:00"},),
        llm_client=client,
    )
    assert outcome.verified is True
    assert outcome.llm_call_count == 1
    assert "13800138000" not in client.prompts[0]


@pytest.mark.asyncio
async def test_death_discharge_consistency_resolves_all_discharge_rules_when_verified():
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
        "death_record": [
            {
                "document_id": "DEATH-1",
                "document_title": "死亡记录",
                "death_datetime": "2026-06-03 17:16:00",
                "record_content": "抢救无效，临床死亡。",
            }
        ],
        "discharge_record": [
            {
                "document_id": "DIS-STUB-1",
                "treatment_course": "入院后抢救无效。",
                "discharge_order": "尸体料理。随访方式:随访周期:随访日期:。",
            }
        ],
    }
    client = _StaticLLMClient(
        _openai_json(
            {
                "results": [
                    {
                        "doc_id": "D1",
                        "status": "death_consistent",
                        "evidence_quote": "尸体料理",
                    }
                ]
            }
        )
    )
    rule_ids = ("LX0609-08-01-01", "LX0609-08-01-02", "LX0609-08-01-05", "LX0609-08-02-02")
    finals, decisions, execution = await _eval_discharge_rules(rule_ids, rows, client)
    assert execution.llm_call_count == 1
    for rule_id in rule_ids:
        assert finals[rule_id]["status"] == "not_applicable"
        assert decisions[rule_id].affirmative_applicability is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["alive_conflict", "ungrounded_quote", "invalid_json", "timeout", "no_client", "reg_alive_conflict"],
)
async def test_death_discharge_consistency_fails_closed_on_counterexamples(case):
    rows = {
        "inpat_registration": [
            {
                "admission_datetime": "2026-06-01 08:00:00",
                **({"discharge_status": "好转"} if case == "reg_alive_conflict" else {}),
            }
        ],
        "death_record": [
            {
                "document_id": "DEATH-1",
                "document_title": "死亡记录",
                "death_datetime": "2026-06-03 17:16:00",
                "record_content": "抢救无效死亡。",
            }
        ],
        "discharge_record": [
            {
                "document_id": "DIS-1",
                "discharge_condition": "好转出院" if case == "alive_conflict" else None,
                "treatment_course": "病情平稳后出院。",
                "discharge_order": "门诊随访。",
            }
        ],
    }
    client = None
    if case == "alive_conflict":
        client = _StaticLLMClient(
            _openai_json({"results": [{"doc_id": "D1", "status": "alive_discharge_conflict", "evidence_quote": "好转出院"}]})
        )
    elif case == "ungrounded_quote":
        client = _StaticLLMClient(
            _openai_json({"results": [{"doc_id": "D1", "status": "death_consistent", "evidence_quote": "不存在的编造引文"}]})
        )
    elif case == "invalid_json":
        client = _StaticLLMClient({"content": "not valid json"})
    elif case == "timeout":
        client = _StaticLLMClient({}, raise_exc=TimeoutError())
    elif case == "reg_alive_conflict":
        client = _StaticLLMClient(
            _openai_json({"results": [{"doc_id": "D1", "status": "death_consistent", "evidence_quote": "门诊随访"}]})
        )

    finals, _, execution = await _eval_discharge_rules(("LX0609-08-01-01", "LX0609-08-01-02"), rows, client)
    assert finals["LX0609-08-01-01"]["status"] == "data_gap"
    assert finals["LX0609-08-01-01"]["reason_code"] == "association_failed"
    assert finals["LX0609-08-01-02"]["status"] == "data_gap"
    if case == "reg_alive_conflict":
        assert execution.llm_call_count == 0


# ---------------------------------------------------------------------------
# 3) 08-01-02: 无出院带药兜底语义核验与反例
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "quote", "expected_final", "expected_reason"),
    [
        ("no_discharge_medication", "切口隔日换药，门诊随访", "not_applicable", "trigger_absent_complete"),
        ("medication_mentioned", "院外继续服药", "data_gap", "semantic_extraction_unresolved"),
        ("no_discharge_medication", "编造的不存在引文", "data_gap", "source_readiness_unproven"),
        ("uncertain", "", "data_gap", "source_readiness_unproven"),
    ],
)
async def test_08_01_02_no_medication_fallback_with_submitted_sample(
    monkeypatch, status, quote, expected_final, expected_reason
):
    import app.services.luxian_0609.extended_document.discharge_family as df_mod

    monkeypatch.setattr(df_mod, "submitted_sample_has_sources", lambda *sources: True)
    rows = {
        "discharge_record": [
            {
                "document_id": "DIS-1",
                "record_content": TEXT,
                "discharge_order": "1.注意休息；2.切口隔日换药，门诊随访。",
            }
        ],
        "inpat_prescription": [],
        "inpat_prescription_item": [],
    }
    client = _StaticLLMClient(
        _openai_json({"results": [{"doc_id": "D1", "status": status, "evidence_quote": quote}]})
    )
    finals, decisions, execution = await _eval_discharge_rules(("LX0609-08-01-02",), rows, client)
    assert execution.llm_call_count == 1
    assert finals["LX0609-08-01-02"]["status"] == expected_final
    assert finals["LX0609-08-01-02"]["reason_code"] == expected_reason
    if expected_final == "not_applicable":
        assert decisions["LX0609-08-01-02"].affirmative_applicability is True


@pytest.mark.asyncio
async def test_08_01_02_no_medication_fallback_skipped_without_submitted_prescription_sources():
    rows = {
        "discharge_record": [
            {
                "document_id": "DIS-1",
                "record_content": TEXT,
                "discharge_order": "1.注意休息；2.门诊随访。",
            }
        ],
        "inpat_prescription": [],
        "inpat_prescription_item": [],
    }
    client = _StaticLLMClient(
        _openai_json(
            {"results": [{"doc_id": "D1", "status": "no_discharge_medication", "evidence_quote": "门诊随访"}]}
        )
    )
    finals, _, execution = await _eval_discharge_rules(("LX0609-08-01-02",), rows, client)
    assert execution.llm_call_count == 0
    assert finals["LX0609-08-01-02"]["status"] == "data_gap"


# ---------------------------------------------------------------------------
# 4) 08-01-05: 15分钟内改开转科医嘱去重（仅当转入记录明确证实后者执行）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("second_time", "transfer_in_rows", "expected_names"),
    [
        (
            "2026-01-02 23:34:40",
            [{"transfer_date": "2026-01-02 23:40:00", "transferin_department": "重症医学科(ICU)"}],
            ["转入ICU"],
        ),
        (
            "2026-01-03 03:00:00",
            [{"transfer_date": "2026-01-03 03:10:00", "transferin_department": "重症医学科(ICU)"}],
            ["转入呼吸与危重症医学科", "转入ICU"],
        ),
        (
            "2026-01-02 23:34:40",
            [],
            ["转入呼吸与危重症医学科", "转入ICU"],
        ),
        (
            "2026-01-02 23:34:40",
            [
                {"transfer_date": "2026-01-02 23:33:00", "transferin_department": "呼吸与危重症医学科"},
                {"transfer_date": "2026-01-02 23:40:00", "transferin_department": "重症医学科(ICU)"},
            ],
            ["转入呼吸与危重症医学科", "转入ICU"],
        ),
    ],
)
def test_08_01_05_rapid_superseded_transfer_order_filtering(second_time, transfer_in_rows, expected_names):
    rows = {
        "discharge_record": [{"document_id": "D1", "treatment_course": TEXT}],
        "inpat_nondrug_order": [
            {"order_id": "1", "order_name": "转入呼吸与危重症医学科", "order_status": "新开", "prescribed_datetime": "2026-01-02 23:32:38"},
            {"order_id": "2", "order_name": "转入ICU", "order_status": "新开", "prescribed_datetime": second_time},
        ],
        "transfer_in_record": transfer_in_rows,
    }
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-08-01-05",),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema="cdm",
        created_at="2026-01-05T10:00:00+08:00",
        row_reader=_make_row_reader(rows),
    )
    filtered = discharge_course_content._transfer_order_rows(session.materials, session.snapshot)
    assert [row["order_name"] for _, row in filtered] == expected_names


# ---------------------------------------------------------------------------
# 5) Prompt 口径合同检查（08-01-04、08-01-05、08-02-02）
# ---------------------------------------------------------------------------


def test_prompt_clarifications_present():
    malignancy_prompt = malignancy_fact._prompt(
        (malignancy_fact._DiagnosisItem("D01", "diagnosis", "合成普通诊断", ""),)
    )
    assert "非肿瘤疾病的待排" in malignancy_prompt
    assert "explicit_nonmalignant" in malignancy_prompt

    stage_a = discharge_course_stages.prompt(
        "A",
        [{"document_index": 1, "source": "discharge_record", "text": TEXT}],
        [],
    )
    assert "不得把入院情况与出院好转" in stage_a

    stage_c = discharge_course_stages.prompt(
        "C",
        [
            {"document_index": 1, "source": "discharge_record", "text": TEXT},
            {"document_index": 2, "source": "inpat_nondrug_order", "text": "order_name：转入心血管内科"},
        ],
        [{"event_id": 1, "kind": "change", "label": "转科", "document_index": 2, "start": 0, "end": 16}],
    )
    assert "回普通病房" in stage_c

    doc = discharge_approval_extraction.DischargeApprovalInput("doc_01", "daily_course_record", "自动出院。")
    passage_prompt = discharge_approval_extraction._passage_prompt(
        (doc,),
        {"doc_01": (discharge_approval_extraction._Passage("doc_01:1", 0, 5, "自动出院。"),)},
    )
    assert "签《自动出院书》后办理出院" in passage_prompt


# ---------------------------------------------------------------------------
# 6) 08-01-04 肿瘤出院计划严格 JSON Schema enum 约束（防模型截断编号/分句导致技术错误）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oncology_plan_read_plan_constrains_quote_enum_and_preserves_strict_validation():
    from app.services.luxian_0609 import oncology_plan_facts

    long_order = (
        "1.胸外科门诊随访，建议术后补充治疗（具体方案据基因检测结果制定）；"
        "2.切口定期换药；3.术后1月复查胸部CT；4.不适随诊。"
    )
    doc = {
        "document_id": "D-ONC-1",
        "document_status": "Save",
        "discharge_order": long_order,
        "record_content": "出院诊断：右肺恶性肿瘤\n出院医嘱：" + long_order,
    }
    sentences = oncology_plan_facts.plan_sentences(doc)
    assert long_order in sentences

    captured: dict = {}

    class _StrictClient:
        def supports_strict_json_schema(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs):
            captured["prompt"] = prompt
            captured["kwargs"] = kwargs
            return {
                "choices": [{
                    "message": {
                        "content": json.dumps(
                            {
                                "schema_version": oncology_plan_facts.VERSION,
                                "state": "both",
                                "quote": long_order,
                            },
                            ensure_ascii=False,
                        )
                    }
                }]
            }

    resp = await oncology_plan_facts.read_plan(_StrictClient(), sentences)
    schema = captured["kwargs"]["response_format"]["json_schema"]["schema"]
    expected_ids = [f"s{idx:02d}" for idx in range(1, len(sentences) + 1)]
    assert schema["properties"]["sentence_id"]["enum"] == ["", *expected_ids]
    assert oncology_plan_facts.INDEXED_VERSION in captured["prompt"]
    assert oncology_plan_facts.plan_state(
        resp["choices"][0]["message"]["content"], sentences, document=doc
    ) == "both"

    # 反例：若模型仍返回去掉序号或截取分句的 quote，plan_state 必须保持 fail-closed 拒绝
    cropped_payload = json.dumps(
        {
            "schema_version": oncology_plan_facts.VERSION,
            "state": "both",
            "quote": "胸外科门诊随访，建议术后补充治疗（具体方案据基因检测结果制定）；",
        },
        ensure_ascii=False,
    )
    with pytest.raises(ValueError, match="invalid oncology plan evidence"):
        oncology_plan_facts.plan_state(cropped_payload, sentences, document=doc)


@pytest.mark.asyncio
async def test_oncology_plan_read_plan_skips_enum_when_sentences_exceed_bound():
    from app.services.luxian_0609 import oncology_plan_facts

    many_sentences = tuple(f"第{i}条合成病历描述。" for i in range(260))
    captured: dict = {}

    class _StrictClient:
        def supports_strict_json_schema(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs):
            captured["kwargs"] = kwargs
            return {"choices": [{"message": {"content": "{}"}}]}

    await oncology_plan_facts.read_plan(_StrictClient(), many_sentences)
    sentence_id_schema = captured["kwargs"]["response_format"]["json_schema"]["schema"]["properties"]["sentence_id"]
    assert sentence_id_schema == {"type": "string"}


# ---------------------------------------------------------------------------
# 7) 08-01-02 逐药 route 跨分号/跨药物借用硬边界（保留口服剂型院方口径）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_08_01_02_route_hard_boundary_rejects_cross_semicolon_and_drug_name_borrowing():
    from app.services.luxian_0609.extended_document.discharge_medication_extraction import (
        SCHEMA_VERSION,
        extract_discharge_medications,
    )

    # 反例1：非口服注射剂缺给药途径，模型违规跨分号借用第2药的“服用”
    text = "出院带药：注射用合成药甲 每次0.5g 一天2次；合成药乙片 每次1片 一天3次 餐前半小时服用。"
    borrowed_payload = {
        "schema_version": SCHEMA_VERSION,
        "state": "medications_present",
        "items": [
            {
                "drug_name": {"state": "present", "quote": "注射用合成药甲"},
                "dose": {"judgement": "complete", "quote": "每次0.5g", "evidence_quote": "注射用合成药甲 每次0.5g"},
                "route": {"state": "present", "quote": "服用"},
                "medication_time": {"state": "present", "quote": "一天2次"},
            },
            {
                "drug_name": {"state": "present", "quote": "合成药乙片"},
                "dose": {"judgement": "complete", "quote": "每次1片", "evidence_quote": "合成药乙片 每次1片"},
                "route": {"state": "present", "quote": "餐前半小时服用"},
                "medication_time": {"state": "present", "quote": "一天3次"},
            },
        ],
    }
    fixed_payload = {
        **borrowed_payload,
        "items": [
            {**borrowed_payload["items"][0], "route": {"state": "missing", "quote": None}},
            borrowed_payload["items"][1],
        ],
    }

    # 持续借用时必须降级为 unverified，绝不能放行 present
    stuck = await extract_discharge_medications(text, _StaticLLMClient(_openai_json(borrowed_payload)))
    assert stuck.state == "unknown"
    assert stuck.medications[0]["route"] is None
    assert stuck.field_assertions[0]["route"] == "uncertain"
    assert stuck.pending_reasons[0]["route"] == "unverified"
    assert stuck.field_assertions[1]["route"] == "present"

    # 补核修正为 missing 后恢复 ready 且第1药 route=missing
    recovered = await extract_discharge_medications(
        text, _StaticLLMClient([_openai_json(borrowed_payload), _openai_json(fixed_payload)])
    )
    assert recovered.state == "ready"
    assert recovered.medications[0]["route"] is None
    assert recovered.field_assertions[0]["route"] == "missing"
    assert recovered.medications[1]["route"] == "餐前半小时服用"

    # 反例2：从药名“合成口服液”内部截取“口服”作为显式给药途径，单药和多药均须拦截
    liquid_text = "出院带药：合成口服液 每天两次，每次一支。"
    liquid_borrowed = {
        "schema_version": SCHEMA_VERSION,
        "state": "medications_present",
        "items": [
            {
                "drug_name": {"state": "present", "quote": "合成口服液"},
                "dose": {"judgement": "complete", "quote": "每次一支", "evidence_quote": "合成口服液 每天两次，每次一支"},
                "route": {"state": "present", "quote": "口服"},
                "medication_time": {"state": "present", "quote": "每天两次"},
            }
        ],
    }
    liquid_res = await extract_discharge_medications(liquid_text, _StaticLLMClient(_openai_json(liquid_borrowed)))
    assert liquid_res.state == "unknown"
    assert liquid_res.medications[0]["route"] is None
    assert liquid_res.pending_reasons[0]["route"] == "unverified"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "dose_a_ev", "dose_b", "dose_b_ev", "route_a", "route_b"),
    [
        (
            "院外口服带药：合成药甲 每次1片 一天1次；合成药乙 每次2粒 一天2次。",
            "合成药甲 每次1片",
            "每次2粒",
            "合成药乙 每次2粒",
            "口服",
            "口服",
        ),
        (
            "出院带药：合成药甲和合成药乙均口服，每种每次1片，每日1次。",
            "合成药甲和合成药乙均口服，每种每次1片",
            "每次1片",
            "合成药甲和合成药乙均口服，每种每次1片",
            "口服",
            "口服",
        ),
        (
            "出院带药：合成药甲 每次1片 一天1次；合成药乙 每次2粒 一天2次；以上药物均口服。",
            "合成药甲 每次1片",
            "每次2粒",
            "合成药乙 每次2粒",
            "口服",
            "口服",
        ),
    ],
)
async def test_08_01_02_route_hard_boundary_allows_explicit_group_routes(
    text, dose_a_ev, dose_b, dose_b_ev, route_a, route_b
):
    from app.services.luxian_0609.extended_document.discharge_medication_extraction import (
        SCHEMA_VERSION,
        extract_discharge_medications,
    )

    payload = {
        "schema_version": SCHEMA_VERSION,
        "state": "medications_present",
        "items": [
            {
                "drug_name": {"state": "present", "quote": "合成药甲"},
                "dose": {"judgement": "complete", "quote": "每次1片", "evidence_quote": dose_a_ev},
                "route": {"state": "present", "quote": route_a},
                "medication_time": {"state": "present", "quote": "一天1次" if "一天1次" in text else "每日1次"},
            },
            {
                "drug_name": {"state": "present", "quote": "合成药乙"},
                "dose": {"judgement": "complete", "quote": dose_b, "evidence_quote": dose_b_ev},
                "route": {"state": "present", "quote": route_b},
                "medication_time": {"state": "present", "quote": "一天2次" if "一天2次" in text else "每日1次"},
            },
        ],
    }
    res = await extract_discharge_medications(text, _StaticLLMClient(_openai_json(payload)))
    assert res.state == "ready"
    assert res.field_assertions[0]["route"] == "present"
    assert res.field_assertions[1]["route"] == "present"


# ---------------------------------------------------------------------------
# 8) 08-01-02 无出院带药双重硬边界：药嘱同步截断 + 出院前窗查房交叉核验
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_08_01_02_no_med_fallback_blocks_when_order_sync_truncated(monkeypatch):
    import app.services.luxian_0609.extended_document.discharge_family as df_mod

    monkeypatch.setattr(df_mod, "submitted_sample_has_sources", lambda *sources: True)
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-09-08 15:00:00", "discharge_datetime": "2026-09-21 08:40:00"}],
        "discharge_record": [
            {
                "document_id": "DIS-TRUNC",
                "discharge_datetime": "2026-09-21 08:40:00",
                "record_content": TEXT,
                "discharge_order": "1.低盐低脂饮食，多饮水；2.术后1月返院取管，门诊随诊。",
            }
        ],
        "inpat_prescription": [],
        "inpat_prescription_item": [],
        # 药嘱与非药医嘱均在 09-09 截断（早于出院 12 天），而 09-19/09-21 仍有正常查房记录
        "inpat_drug_order": [
            {"order_id": "DO-1", "generic_name": "合成抗菌药", "prescribed_datetime": "2026-09-09 16:40:00"}
        ],
        "inpat_nondrug_order": [
            {"order_id": "NO-1", "order_name": "一级护理", "prescribed_datetime": "2026-09-09 16:38:00"}
        ],
        "senior_course_record": [
            {
                "document_id": "SR-1",
                "record_time": "2026-09-19 09:50:00",
                "document_title": "主治医师查房记录",
                "record_content": "患者一般情况可，继续抗感染对症观察处理。",
            }
        ],
    }
    client = _StaticLLMClient(
        _openai_json({"results": [{"doc_id": "D1", "status": "no_discharge_medication", "evidence_quote": "术后1月返院取管"}]})
    )
    finals, _, execution = await _eval_discharge_rules(("LX0609-08-01-02",), rows, client)
    assert execution.llm_call_count == 0
    assert finals["LX0609-08-01-02"]["status"] == "data_gap"
    assert finals["LX0609-08-01-02"]["reason_code"] == "source_readiness_unproven"


@pytest.mark.asyncio
async def test_08_01_02_no_med_fallback_passes_predischarge_courses_and_blocks_contradiction(monkeypatch):
    import app.services.luxian_0609.extended_document.discharge_family as df_mod

    monkeypatch.setattr(df_mod, "submitted_sample_has_sources", lambda *sources: True)
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-09-08 15:00:00", "discharge_datetime": "2026-09-21 08:40:00"}],
        "discharge_record": [
            {
                "document_id": "DIS-CONTRA",
                "discharge_datetime": "2026-09-21 08:40:00",
                "record_content": TEXT,
                "discharge_order": "1.低盐低脂饮食，多饮水；2.术后1月返院取管，门诊随诊。",
            }
        ],
        "inpat_prescription": [],
        "inpat_prescription_item": [],
        # 医嘱同步覆盖至出院日，但出院当日查房明示“今日可出院继续口服抗炎治疗”
        "inpat_drug_order": [
            {"order_id": "DO-1", "generic_name": "合成抗菌药", "prescribed_datetime": "2026-09-16 08:30:00"}
        ],
        "inpat_nondrug_order": [
            {"order_id": "NO-1", "order_name": "今日出院", "prescribed_datetime": "2026-09-21 08:30:00"}
        ],
        "senior_course_record": [
            {
                "document_id": "SR-DIS",
                "record_time": "2026-09-21 09:20:00",
                "document_title": "主任医师查房记录",
                "record_content": "昨日复查电解质已纠正，病情好转，今日可出院继续口服抗炎治疗。",
            }
        ],
    }
    client = _StaticLLMClient(
        _openai_json({"results": [{"doc_id": "D1", "status": "medication_mentioned", "evidence_quote": "今日可出院继续口服抗炎治疗"}]})
    )
    finals, _, execution = await _eval_discharge_rules(("LX0609-08-01-02",), rows, client)
    assert execution.llm_call_count == 1
    assert "今日可出院继续口服抗炎治疗" in client.prompts[0]
    assert finals["LX0609-08-01-02"]["status"] == "data_gap"
    assert finals["LX0609-08-01-02"]["reason_code"] == "semantic_extraction_unresolved"


@pytest.mark.asyncio
async def test_08_01_02_no_med_fallback_keeps_not_applicable_when_nondrug_orders_synced_to_discharge(monkeypatch):
    import app.services.luxian_0609.extended_document.discharge_family as df_mod

    monkeypatch.setattr(df_mod, "submitted_sample_has_sources", lambda *sources: True)
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-08-19 08:55:00", "discharge_datetime": "2026-09-14 09:38:00"}],
        "discharge_record": [
            {
                "document_id": "DIS-CLEAN",
                "discharge_datetime": "2026-09-14 09:38:00",
                "record_content": TEXT,
                "discharge_order": "1.胸外科门诊随访；2.伤口定期换药拆线；3.术后1月复查胸部CT。",
            }
        ],
        "inpat_prescription": [],
        "inpat_prescription_item": [],
        # 正向对照：末次药嘱早于出院 5 天（病情平稳停药），但非药医嘱完整同步至出院当日且查房无出院带药
        "inpat_drug_order": [
            {"order_id": "DO-1", "generic_name": "合成护胃药", "prescribed_datetime": "2026-09-09 08:30:00"}
        ],
        "inpat_nondrug_order": [
            {"order_id": "NO-1", "order_name": "今日出院", "prescribed_datetime": "2026-09-14 09:30:00"}
        ],
        "senior_course_record": [
            {
                "document_id": "SR-CLEAN",
                "record_time": "2026-09-14 08:35:00",
                "document_title": "主任医师查房记录",
                "record_content": "术后恢复良好，顺利拔除胸管，可安排出院，门诊随访复查胸部CT。",
            }
        ],
    }
    client = _StaticLLMClient(
        _openai_json({"results": [{"doc_id": "D1", "status": "no_discharge_medication", "evidence_quote": "伤口定期换药拆线"}]})
    )
    finals, decisions, execution = await _eval_discharge_rules(("LX0609-08-01-02",), rows, client)
    assert execution.llm_call_count == 1
    assert finals["LX0609-08-01-02"]["status"] == "not_applicable"
    assert finals["LX0609-08-01-02"]["reason_code"] == "trigger_absent_complete"
    assert decisions["LX0609-08-01-02"].affirmative_applicability is True


# ---------------------------------------------------------------------------
# 9) 08-01-04 肿瘤计划提示词防模板页脚假合规 + 终末出院诊断优先排除既往入院待诊
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oncology_plan_prompt_excludes_template_footer_and_past_mdt():
    from app.services.luxian_0609 import oncology_plan_facts

    doc = {
        "document_id": "D-ONC-FOOTER",
        "document_status": "Save",
        "discharge_order": "建议外院继续治疗。随访方式:电话;随访周期:其他;随访时间:2026年01月06日。",
        "record_content": (
            "入院情况：半年前经院内多学科讨论建议新辅助免疫联合化疗并已完成4周期。\n"
            "出院诊断：食管恶性肿瘤。\n"
            "出院医嘱：建议外院继续治疗。随访方式:电话;随访周期:其他;随访时间:2026年01月06日。"
        ),
    }
    sentences = oncology_plan_facts.plan_sentences(doc)
    client = _StaticLLMClient(
        _openai_json(
            {
                "schema_version": oncology_plan_facts.VERSION,
                "state": "not_documented",
                "quote": "建议外院继续治疗。",
            }
        )
    )
    resp = await oncology_plan_facts.read_plan(client, sentences)
    prompt = client.prompts[0]
    assert "随访方式" in prompt and "通用页脚" in prompt
    assert "建议外院继续治疗" in prompt
    assert "既往多学科讨论" in prompt
    assert oncology_plan_facts.plan_state(
        resp["choices"][0]["message"]["content"], sentences, document=doc
    ) == "not_documented"

    # 全角/半角标点或正文带“出院医嘱：”前缀的同句引用也应识别为出院医嘱引用
    fullwidth_doc = {
        "document_id": "D-ONC-FW",
        "document_status": "Save",
        "discharge_order": "建议外院继续治疗。随访方式:电话;随访周期:其他;随访时间:2026年01月06日。",
        "record_content": (
            "出院诊断：食管恶性肿瘤。\n"
            "出院医嘱：:建议外院继续治疗。随访方式：电话；随访周期：其他；随访时间：2026年01月06日。"
        ),
    }
    fw_sentences = oncology_plan_facts.plan_sentences(fullwidth_doc)
    fw_payload = json.dumps(
        {
            "schema_version": oncology_plan_facts.VERSION,
            "state": "not_documented",
            "quote": "随访方式：电话；随访周期：其他；随访时间：2026年01月06日。",
        },
        ensure_ascii=False,
    )
    assert oncology_plan_facts.plan_state(fw_payload, fw_sentences, document=fullwidth_doc) == "not_documented"
    # 反例：引用非出院医嘱的无关句子仍必须退回 unknown
    unrelated_payload = json.dumps(
        {
            "schema_version": oncology_plan_facts.VERSION,
            "state": "not_documented",
            "quote": "出院诊断：食管恶性肿瘤。",
        },
        ensure_ascii=False,
    )
    assert oncology_plan_facts.plan_state(unrelated_payload, fw_sentences, document=fullwidth_doc) == "unknown"


def test_malignancy_discharged_stage_prefers_final_discharge_diagnosis_over_admission_workup():
    rows = (
        {
            "document_id": "D-1",
            "diagnosis_type": "入院诊断",
            "diagnosis_name": "1.脑出血；2.左肺结节待诊；3.右侧颞骨骨瘤？",
        },
        {
            "document_id": "D-1",
            "diagnosis_type": "出院诊断",
            "diagnosis_name": "1.脑出血；2.肺结节病；3.右侧颞骨良性肿瘤",
        },
    )
    sources = malignancy_fact.build_stage_malignancy_sources(
        visit_stage="discharged",
        admission_state="empty",
        admission_rows=(),
        diagnosis_state="empty",
        diagnosis_rows=(),
        discharge_diagnosis_state="available",
        discharge_diagnosis_rows=rows,
        pathology_state="empty",
        pathology_rows=(),
    )
    assert len(sources) == 1
    assert sources[0].source_key == "discharge_record_diagnosis"
    assert len(sources[0].rows) == 1
    assert sources[0].rows[0]["diagnosis_type"] == "出院诊断"

    # 反例1：出院诊断本身仍含未定性占位/肿瘤待排时，必须保留出院诊断进入不确定判定
    uncertain_rows = (
        {"document_id": "D-2", "diagnosis_type": "入院诊断", "diagnosis_name": "咯血待诊：肿瘤？"},
        {"document_id": "D-2", "diagnosis_type": "出院诊断", "diagnosis_name": "肺占位性病变；咯血待诊：肿瘤？"},
    )
    uncertain_sources = malignancy_fact.build_stage_malignancy_sources(
        visit_stage="discharged",
        admission_state="empty",
        admission_rows=(),
        diagnosis_state="empty",
        diagnosis_rows=(),
        discharge_diagnosis_state="available",
        discharge_diagnosis_rows=uncertain_rows,
        pathology_state="empty",
        pathology_rows=(),
    )
    assert len(uncertain_sources[0].rows) == 1
    assert "肺占位性病变" in uncertain_sources[0].rows[0]["diagnosis_name"]

    # 反例2：未标明 diagnosis_type 时完整保留全部诊断行，不得丢行
    untyped_rows = (
        {"document_id": "D-3", "diagnosis_name": "脑出血"},
        {"document_id": "D-3", "diagnosis_name": "肺占位性病变"},
    )
    untyped_sources = malignancy_fact.build_stage_malignancy_sources(
        visit_stage="discharged",
        admission_state="empty",
        admission_rows=(),
        diagnosis_state="empty",
        diagnosis_rows=(),
        discharge_diagnosis_state="available",
        discharge_diagnosis_rows=untyped_rows,
        pathology_state="empty",
        pathology_rows=(),
    )
    assert len(untyped_sources[0].rows) == 2
