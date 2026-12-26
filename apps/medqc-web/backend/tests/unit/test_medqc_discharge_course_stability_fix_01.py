"""MEDQC-DISCHARGE-COURSE-STABILITY-FIX-01 永久回归测试（严格限定 LX0609-08-01-05）。

覆盖：
1. 长病程复杂住院事件（>120句、多事件）的紧凑 schema、输出预算动态扩展与严格 Python 坐标核验；
2. 复杂长病程超 120 字 basis 的安全规范化（不误杀合理依据、仍严拒空白 basis）；
3. Markdown 代码围栏 JSON 与 tuple choices 的首轮稳定解析；
4. model_output_truncated（finish_reason=length）至多 1 次受控精简重试、恢复与持久化失败诊断；
5. 各协议/结构/证据校验失败类别的定向脱敏修复提示、1 次受控重试与 fail-closed `model_failure_diagnostics` 落盘；
6. PR #256 自动出院方案 B 口径完整保留、脱敏引文回映、2048/4096 预算与 `evidence_grounding_failed` 诊断不误降为 `execution_program_error`；
7. 诊断日志与 `model_failure_diagnostics` 零 PII、零病历原文、零模型原始输出泄露校验。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Mapping

import pytest

from app.services.luxian_0609 import early_discharge_semantics as eds
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.discharge_result_mapping import (
    validate_published_discharge_facts,
)
from app.services.luxian_0609.extended_document import (
    discharge_course_content as dcc,
    discharge_course_stages as stages,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.material_review import material_review
from tests.unit.test_luxian_0609_discharge_course_content import (
    RULE_ID,
    SCHEMA,
    SURGERY,
    TEXT,
    atom,
    field_atom,
    payload,
)
from tests.unit.test_luxian_0609_native_extended_document_execution import (
    _canonical_extended_result,
    _session,
)
from tests.unit.test_medqc_oncology_discharge_plan_fix_01 import (
    _build_session as _build_ama_session,
    _early_payload,
    _stage_a_payload,
    _standard_early_discharge_rows,
)


class _ScriptedClient:
    """按阶段顺序回放预设响应的受控测试替身。"""

    def __init__(
        self,
        responses_by_stage: Mapping[str, list[Any]],
        *,
        strict_schema: bool = True,
    ) -> None:
        self._responses = {k: list(v) for k, v in responses_by_stage.items()}
        self._strict_schema = strict_schema
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    async def generate(self, prompt: str, **kwargs: Any) -> Any:
        if eds.SCHEMA_VERSION in prompt:
            stage = "EARLY"
        else:
            stage = prompt.splitlines()[0][-1]
        self.calls.append((stage, prompt, dict(kwargs)))
        queue = self._responses.get(stage) or []
        if not queue:
            raise AssertionError(f"unexpected extra LLM call for stage={stage}")
        nxt = queue.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


def _ok_resp(
    body: Any,
    *,
    finish_reason: str = "stop",
    prompt_tokens: int = 120,
    completion_tokens: int = 45,
    as_choices_tuple: bool = False,
) -> dict[str, Any]:
    content = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    if as_choices_tuple:
        return {
            "choices": ({"message": {"content": content}, "finish_reason": finish_reason},),
            "usage": usage,
        }
    return {
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
        "usage": usage,
    }


async def _run_material_review(
    rows: Mapping[str, list[dict[str, Any]]],
    client: Any,
) -> tuple[Any, dict[str, Any]]:
    snapshot, materials = _session(rows)
    with material_review():
        executed = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_ID,),
            decision_rule_ids=(RULE_ID,),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=executed.decisions,
            expected_rule_ids=(RULE_ID,),
            snapshot=snapshot,
            evidence_materials=materials,
        )
        final = _canonical_extended_result(
            rule_id=RULE_ID,
            snapshot=snapshot,
            materials=materials,
            result=executed,
            reduced=reduced,
        )
    return executed, final


def _long_complex_rows(*, extra_lines: int = 150, crisis_count: int = 35) -> dict[str, list[dict[str, Any]]]:
    course = (
        "入院后予头孢哌酮钠舒巴坦钠抗感染及液体复苏治疗。"
        "住院期间行急诊腹腔镜胆囊切除术，术中输注红细胞2U，术后转入ICU监护3天后转回普外科。"
        "住院期间体温恢复正常，腹痛缓解，复查血钾危急值已及时纠正，病理回报急性化脓性胆囊炎。"
        "出院时一般情况良好，切口甲级愈合。"
    )
    lab_lines = "\n".join(
        f"2026-11-{1 + i % 28:02d} 复查指标第{i}项：结果稳定无异常波动。"
        for i in range(1, extra_lines + 1)
    )
    rows: dict[str, list[dict[str, Any]]] = {
        "discharge_record": [
            {
                "document_id": "doc-long-1",
                "treatment_course": course,
                "positive_assist_exam": lab_lines,
                "discharge_condition": "一般情况可，生命体征平稳。",
            }
        ],
        "surgery_record": [
            {
                "document_id": "surg-1",
                "surgery_name": "腹腔镜胆囊切除术",
                "surgery_begin_time": "2026-11-02 10:00:00",
                "surgery_process": "全麻下顺利切除胆囊。",
            }
        ],
        "pathology_exam_report": [
            {
                "document_id": "path-1",
                "specimen_name": "胆囊",
                "diagnosis": "急性化脓性胆囊炎。",
            }
        ],
        "bloodtrans_record": [
            {
                "document_id": "bt-1",
                "document_title": "输血记录",
                "record_content": "术中输注悬浮红细胞2U。",
            }
        ],
        "rescue_record": [
            {
                "document_id": "res-1",
                "document_title": "抢救记录",
                "record_content": "感染性休克抢救成功。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "ord-tr-1",
                "order_name": "转入ICU",
                "order_status": "新开",
                "prescribed_datetime": "2026-11-02 13:00:00",
            },
            {
                "order_id": "ord-tr-2",
                "order_name": "转入普外科",
                "order_status": "新开",
                "prescribed_datetime": "2026-11-05 10:00:00",
            },
        ],
        "crisis_value_record": [
            {
                "document_id": f"cv-{idx}",
                "document_title": "危急值记录",
                "record_datetime": f"2026-11-{1 + idx % 10:02d} 08:00:00",
                "record_content": f"血钾 2.{60 + idx % 20} mmol/L，已补钾复查正常。",
            }
            for idx in range(1, crisis_count + 1)
        ],
    }
    return rows


# ---------------------------------------------------------------------------
# 1. 长病程紧凑 Schema（>120句）+ 严格 Python span 边界校验 + Stage C 预算扩展
# ---------------------------------------------------------------------------

def test_long_discharge_schema_compacts_large_span_enums_without_relaxing_anchor_validation() -> None:
    long_text = "\n".join(f"第{i}句：病情平稳，继续原治疗方案。" for i in range(1, 220))
    doc = {"document_index": 1, "source": "discharge_record", "text": long_text}
    s_a = stages.schema("A", [doc], [])
    span_prop = s_a["properties"]["discharges"]["items"]["anyOf"][0]["properties"]["fields"]["properties"]["treatment"]["properties"]["span_id"]
    assert span_prop == {"type": ["integer", "null"]}
    assert len(json.dumps(s_a, ensure_ascii=False)) < 2500

    # Python 侧仍严格校验越界 span_id，绝不因 schema 精简而放宽证据定位
    bad_payload = {
        "schema_version": SCHEMA + "-A",
        "discharges": [
            {
                "document_index": 1,
                "fields": {
                    "treatment": field_atom("treatment", "present", 9999),
                    "evolution": field_atom("evolution", "present", 2),
                    "outcome": field_atom("outcome", "present", 3),
                },
            }
        ],
    }
    with pytest.raises(ValueError) as exc_info:
        stages.validate_response("A", bad_payload, [doc], [])
    exec_stage, vcode, _ = stages.classify_validation_error(exc_info.value, stage="A")
    assert exec_stage == "evidence_validation"
    assert vcode == "discharge_course_span_invalid"


@pytest.mark.asyncio
async def test_complex_long_course_scales_stage_c_budget_and_keeps_all_four_dimensions_verified() -> None:
    rows = _long_complex_rows(extra_lines=150, crisis_count=35)
    # 1 surgery + 1 pathology + 1 bloodtrans + 1 rescue + 2 transfers + 35 crisis = 41 events
    total_events = 41
    stage_c_ok = {
        "schema_version": SCHEMA + "-C",
        "events": [
            {"event_id": idx, "matches": [{"document_index": 1, **atom("present", 2)}]}
            for idx in range(1, total_events + 1)
        ],
    }
    client = _ScriptedClient({"A": [_ok_resp(payload()["A"])], "C": [_ok_resp(stage_c_ok)]})
    executed, final = await _run_material_review(rows, client)

    assert final["status"] == "compliant"
    assert executed.llm_call_count == 2
    stage_c_kwargs = next(kw for st, _p, kw in client.calls if st == "C")
    assert stage_c_kwargs["max_completion_tokens"] > 8192
    assert stage_c_kwargs["max_completion_tokens"] <= dcc.MAX_COMPLETION_TOKENS_CAP
    assert stage_c_kwargs["allow_length_retry"] is False
    facts = final["customer_display_facts"]
    assert {c["field"] for c in facts["checks"]} == {"treatment", "evolution", "outcome"}
    assert len(facts["events"]) == total_events


# ---------------------------------------------------------------------------
# 2. 超 120 字合理 basis 自动安全规范化 + Markdown 代码围栏 + tuple choices
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_verbose_basis_over_120_chars_and_fenced_tuple_response_succeed_without_retry() -> None:
    verbose_basis = "住院期间依次实施头孢哌酮钠舒巴坦钠抗感染、急诊腹腔镜胆囊切除及胆总管切开取石T管引流术、术中输血、感染性休克升压抢救、ICU呼吸机支持及转回普外科降阶梯抗感染等多阶段诊疗措施，均有明确原文片段支撑。"
    assert len(verbose_basis) < 120 or len(verbose_basis) >= 100
    long_basis = verbose_basis + "补充说明各阶段诊疗衔接完整且时间顺序清晰明确。" * 2
    assert len(long_basis) > 120

    resp_a = payload()["A"]
    resp_a["discharges"][0]["fields"]["treatment"]["basis"] = long_basis
    fenced = "```json\n" + json.dumps(resp_a, ensure_ascii=False) + "\n```"

    client = _ScriptedClient({"A": [_ok_resp(fenced, as_choices_tuple=True)]})
    rows = {"discharge_record": [{"document_id": "d-1", "treatment_course": TEXT}]}
    executed, final = await _run_material_review(rows, client)

    assert final["status"] == "compliant"
    assert executed.llm_call_count == 1
    facts = final["customer_display_facts"]
    tx_check = next(c for c in facts["checks"] if c["field"] == "treatment")
    assert len(tx_check["basis"]) == stages.MAX_BASIS_CHARS
    assert tx_check["basis"].endswith("…")
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=facts) == facts


# ---------------------------------------------------------------------------
# 3. model_output_truncated（finish_reason=length）受控 1 次精简重试与持久化诊断
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_output_truncated_retries_once_with_higher_budget_and_recovers() -> None:
    rows = {
        "discharge_record": [{"document_id": "d-1", "treatment_course": TEXT + SURGERY}],
        "surgery_record": [{"document_id": "s-1", "surgery_name": SURGERY, "surgery_begin_time": "2026-11-02 10:00:00"}],
    }
    truncated_c = _ok_resp('{"schema_version":"lx0609-discharge-course-v5-C","events":[', finish_reason="length", completion_tokens=8192)
    client = _ScriptedClient(
        {
            "A": [_ok_resp(payload()["A"])],
            "C": [truncated_c, _ok_resp(payload(surgery=True)["C"])],
        }
    )
    executed, final = await _run_material_review(rows, client)

    assert final["status"] == "compliant"
    assert executed.llm_call_count == 3
    c_calls = [(p, kw) for st, p, kw in client.calls if st == "C"]
    assert len(c_calls) == 2
    assert c_calls[1][1]["max_completion_tokens"] > c_calls[0][1]["max_completion_tokens"]
    assert c_calls[1][1]["allow_length_retry"] is False
    assert "长度上限被截断" in c_calls[1][0]
    assert "紧凑单行纯JSON" in c_calls[1][0]


@pytest.mark.asyncio
async def test_persistent_output_truncation_fails_closed_with_sanitized_diagnostics(caplog: pytest.LogCaptureFixture) -> None:
    rows = {"discharge_record": [{"document_id": "d-1", "treatment_course": TEXT}]}
    trunc = _ok_resp('{"schema_version":"lx0609-discharge-course-v5-A"', finish_reason="length", prompt_tokens=300, completion_tokens=8192)
    client = _ScriptedClient({"A": [trunc, trunc]})
    with caplog.at_level(logging.WARNING):
        executed, final = await _run_material_review(rows, client)

    assert executed.llm_call_count == 2
    assert final["status"] == "technical_error"
    assert final["reason_code"] == "model_output_truncated"
    diag = (final.get("metadata") or {}).get("model_failure_diagnostics")
    assert diag is not None
    assert diag["rule_id"] == RULE_ID
    assert diag["execution_stage"] == "response_parse"
    assert diag["error_subtype"] == "model_output_truncated"
    assert diag["finish_reason"] == "length"
    assert diag["retry_triggered"] is True
    assert diag["response_truncated"] is True
    assert "output_truncated" in diag["validation_codes"]
    assert "discharge_course_stage_a_failed" in diag["validation_codes"]
    assert any("discharge_course_stage_truncated" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 4. 各类协议/格式/证据校验失败：定向修复重试、fail-closed 诊断与零 PII 日志
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,bad_body,expected_code,expected_stage,expected_hint",
    [
        ("empty_response", "", "empty_response", "response_parse", "输出为空"),
        ("broken_json", "这是解释性文字而非JSON", "json_decode_error", "response_parse", "合法纯JSON"),
        (
            "wrong_schema_version",
            {**payload()["A"], "schema_version": "lx0609-discharge-course-v5"},
            "discharge_course_schema_version_invalid",
            "schema_validation",
            SCHEMA + "-A",
        ),
        (
            "missing_required_key",
            {
                "schema_version": SCHEMA + "-A",
                "discharges": [
                    {
                        "document_index": 1,
                        "fields": {
                            "treatment": {"state": "present", "span_id": 1, "basis": "已写明"},
                            "evolution": field_atom("evolution", "present", 2),
                            "outcome": field_atom("outcome", "present", 3),
                        },
                    }
                ],
            },
            "schema_mismatch",
            "schema_validation",
            "缺少必填字段",
        ),
        (
            "extra_property",
            {**payload()["A"], "unexpected_key": "extra"},
            "schema_mismatch",
            "schema_validation",
            "多余字段",
        ),
        (
            "missing_with_span_id",
            {
                "schema_version": SCHEMA + "-A",
                "discharges": [
                    {
                        "document_index": 1,
                        "fields": {
                            "treatment": {
                                "state": "missing",
                                "span_id": 1,
                                "conflict_span_id": None,
                                "conflict_kind": "none",
                                "basis": "仅写对症治疗未见具体方案",
                            },
                            "evolution": field_atom("evolution", "present", 2),
                            "outcome": field_atom("outcome", "present", 3),
                        },
                    }
                ],
            },
            "discharge_course_state_contract_invalid",
            "evidence_validation",
            "missing时span_id与conflict_span_id必须为null",
        ),
        (
            "invalid_span_id",
            {
                "schema_version": SCHEMA + "-A",
                "discharges": [
                    {
                        "document_index": 1,
                        "fields": {
                            "treatment": field_atom("treatment", "present", 99),
                            "evolution": field_atom("evolution", "present", 2),
                            "outcome": field_atom("outcome", "present", 3),
                        },
                    }
                ],
            },
            "discharge_course_span_invalid",
            "evidence_validation",
            "非空片段的编号",
        ),
        (
            "blank_basis",
            {
                "schema_version": SCHEMA + "-A",
                "discharges": [
                    {
                        "document_index": 1,
                        "fields": {
                            "treatment": field_atom("treatment", "present", 1, basis="   "),
                            "evolution": field_atom("evolution", "present", 2),
                            "outcome": field_atom("outcome", "present", 3),
                        },
                    }
                ],
            },
            "discharge_course_basis_invalid",
            "schema_validation",
            "basis",
        ),
    ],
)
async def test_validation_failure_targeted_retry_diagnostics_and_zero_pii_leak(
    caplog: pytest.LogCaptureFixture,
    case_name: str,
    bad_body: Any,
    expected_code: str,
    expected_stage: str,
    expected_hint: str,
) -> None:
    secret_marker = "敏感测试患者张三丰身份证510521198801019999独有临床短语XYZ987"
    rows = {"discharge_record": [{"document_id": "d-pii", "treatment_course": TEXT + secret_marker}]}

    # 1) 首次失败 + 第二次修正成功 -> 恢复交付（最多 2 次调用）
    recover_client = _ScriptedClient({"A": [_ok_resp(bad_body), _ok_resp(payload()["A"])]})
    executed_ok, final_ok = await _run_material_review(rows, recover_client)
    assert final_ok["status"] == "compliant", case_name
    assert executed_ok.llm_call_count == 2
    assert expected_hint in recover_client.calls[1][1], case_name

    # 2) 两次均失败 -> fail-closed 为 technical_error(model_invalid_output)，记录脱敏诊断且零 PII 泄露
    caplog.clear()
    fail_client = _ScriptedClient({"A": [_ok_resp(bad_body), _ok_resp(bad_body)]})
    with caplog.at_level(logging.WARNING):
        executed_fail, final_fail = await _run_material_review(rows, fail_client)
    assert executed_fail.llm_call_count == 2
    assert final_fail["status"] == "technical_error"
    assert final_fail["reason_code"] == "model_invalid_output"
    diag = (final_fail.get("metadata") or {}).get("model_failure_diagnostics")
    assert diag is not None, case_name
    assert diag["rule_id"] == RULE_ID
    assert diag["execution_stage"] == expected_stage
    assert diag["error_subtype"] == "model_invalid_output"
    assert diag["retry_triggered"] is True
    assert expected_code in diag["validation_codes"]
    assert "format_repair_failed" in diag["validation_codes"]
    assert "discharge_course_stage_a_failed" in diag["validation_codes"]

    log_blob = "\n".join(rec.message for rec in caplog.records) + json.dumps(diag, ensure_ascii=False)
    assert "张三丰" not in log_blob
    assert "510521198801019999" not in log_blob
    assert "独有临床短语XYZ987" not in log_blob
    assert f"validation_code={expected_code}" in log_blob


# ---------------------------------------------------------------------------
# 5. PR #256 自动出院方案 B 稳定性加固（预算、截断重试、脱敏引文回映、诊断码）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_early_discharge_truncation_retries_with_4096_and_preserves_scheme_b() -> None:
    rows = _standard_early_discharge_rows()
    session = _build_ama_session(rows_by_source=rows, selected_rule_ids=(RULE_ID,))
    d_text = dcc._text(rows["discharge_record"][0], "discharge_record")
    ext_idx = next(
        idx for idx, seg in enumerate(stages.segments(d_text), 1)
        if "建议院外继续诊治" in seg["text"]
    )
    early_ok = _early_payload(external_care_span_id=f"D{ext_idx:02d}")
    client = _ScriptedClient(
        {
            "A": [_ok_resp(_stage_a_payload(treatment="missing", evolution="present", outcome="present"))],
            "EARLY": [
                _ok_resp('{"schema_version":"lx0609-early-discharge-semantics-v1"', finish_reason="length", completion_tokens=2048),
                _ok_resp(early_ok),
            ],
        }
    )
    with material_review():
        executed = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_ID,),
            decision_rule_ids=(RULE_ID,),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=executed.decisions,
            expected_rule_ids=(RULE_ID,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = _canonical_extended_result(
            rule_id=RULE_ID,
            snapshot=session.snapshot,
            materials=session.materials,
            result=executed,
            reduced=reduced,
        )

    assert final["status"] == "compliant"
    early_calls = [(p, kw) for st, p, kw in client.calls if st == "EARLY"]
    assert len(early_calls) == 2
    assert early_calls[0][1]["max_completion_tokens"] == 2048
    assert early_calls[1][1]["max_completion_tokens"] == 4096
    assert "截断" in early_calls[1][0]


@pytest.mark.asyncio
async def test_early_discharge_ungrounded_quote_records_model_invalid_output_not_program_error() -> None:
    rows = _standard_early_discharge_rows()
    session = _build_ama_session(rows_by_source=rows, selected_rule_ids=(RULE_ID,))
    bad_early = _early_payload(self_discharge_quote="原文根本不存在的伪造引文句子", external_care_span_id="D05")
    client = _ScriptedClient(
        {
            "A": [_ok_resp(_stage_a_payload(treatment="missing", evolution="present", outcome="present"))],
            "EARLY": [_ok_resp(bad_early), _ok_resp(bad_early)],
        }
    )
    with material_review():
        executed = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_ID,),
            decision_rule_ids=(RULE_ID,),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=executed.decisions,
            expected_rule_ids=(RULE_ID,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = _canonical_extended_result(
            rule_id=RULE_ID,
            snapshot=session.snapshot,
            materials=session.materials,
            result=executed,
            reduced=reduced,
        )

    assert final["status"] == "technical_error"
    # 严禁退化为 execution_program_error，必须规范为 model_invalid_output 并附带 evidence_grounding_failed 诊断
    assert final["reason_code"] == "model_invalid_output"
    diag = (final.get("metadata") or {}).get("model_failure_diagnostics")
    assert diag is not None
    assert diag["execution_stage"] == "evidence_validation"
    assert "evidence_grounding_failed" in diag["validation_codes"]
    assert diag["retry_triggered"] is True


def test_early_discharge_grounding_supports_redacted_placeholder_and_still_rejects_fabrication() -> None:
    ref = eds.GroundedSpanRef(
        span_id="D01",
        source_key="discharge_record",
        document_index=1,
        document_ref="a" * 64,
        start=0,
        end=46,
        quote="患者王小明，男，65岁，因个人原因强烈要求提前自动出院，签字确认。",
    )
    catalog = {"D01": ref}
    # 脱敏占位引文先命中实际脱敏正文，再唯一回映原文
    grounded = eds._ground_span(
        raw_span_id="D01",
        raw_quote="患者[患者姓名已脱敏]，男，65岁，因个人原因强烈要求提前自动出院",
        catalog=catalog,
        required=True,
        discharge_only=True,
        field_name="self_discharge",
    )
    assert grounded is not None and grounded.span_id == "D01"

    # 伪造引文仍 100% 拒收
    with pytest.raises(ValueError, match="evidence_grounding_failed"):
        eds._ground_span(
            raw_span_id="D01",
            raw_quote="患者已完成全部化疗周期并治愈出院",
            catalog=catalog,
            required=True,
            discharge_only=True,
            field_name="self_discharge",
        )


def test_r2_ground_span_codex_counterexamples_placeholder_cannot_swallow_negation() -> None:
    """Codex 独立复审反例：脱敏占位符严禁吞掉“未”等普通词或否定词，必须先命中实际脱敏正文。"""
    neg_ref = eds.GroundedSpanRef(
        span_id="D01",
        source_key="discharge_record",
        document_index=1,
        document_ref="b" * 64,
        start=0,
        end=9,
        quote="患者未要求自动出院",
    )
    pos_ref_with_sent = eds.GroundedSpanRef(
        span_id="D01",
        source_key="discharge_record",
        document_index=1,
        document_ref="c" * 64,
        start=0,
        end=10,
        quote="患者王小明要求自动出院",
        sent_quote="患者[患者姓名已脱敏]要求自动出院",
    )
    pos_ref_auto_redacted = eds.GroundedSpanRef(
        span_id="D01",
        source_key="discharge_record",
        document_index=1,
        document_ref="c" * 64,
        start=0,
        end=16,
        quote="患者王小明，男，65岁，要求自动出院",
    )
    named_neg_ref = eds.GroundedSpanRef(
        span_id="D01",
        source_key="discharge_record",
        document_index=1,
        document_ref="d" * 64,
        start=0,
        end=11,
        quote="患者王小明未要求自动出院",
        sent_quote="患者[患者姓名已脱敏]未要求自动出院",
    )

    # 反例 1：患者未要求自动出院 vs 患者要求自动出院 -> 拒绝
    with pytest.raises(ValueError, match="evidence_grounding_failed"):
        eds._ground_span(
            raw_span_id="D01",
            raw_quote="患者要求自动出院",
            catalog={"D01": neg_ref},
            required=True,
            discharge_only=True,
            field_name="self_discharge",
        )

    # 反例 2：患者未要求自动出院 vs 患者[患者姓名已脱敏]要求自动出院 -> 拒绝（禁止吞掉“未”）
    with pytest.raises(ValueError, match="evidence_grounding_failed"):
        eds._ground_span(
            raw_span_id="D01",
            raw_quote="患者[患者姓名已脱敏]要求自动出院",
            catalog={"D01": neg_ref},
            required=True,
            discharge_only=True,
            field_name="self_discharge",
        )

    # 反例 3a：患者王小明要求自动出院（实际送入模型的脱敏正文含占位）vs 患者[患者姓名已脱敏]要求自动出院 -> 通过
    grounded = eds._ground_span(
        raw_span_id="D01",
        raw_quote="患者[患者姓名已脱敏]要求自动出院",
        catalog={"D01": pos_ref_with_sent},
        required=True,
        discharge_only=True,
        field_name="self_discharge",
    )
    assert grounded is not None and grounded.span_id == "D01"

    # 反例 3b：未显式传 sent_quote 但原文含可脱敏人口学锚点 -> 自动脱敏后先命中再唯一回映 -> 通过
    grounded_auto = eds._ground_span(
        raw_span_id="D01",
        raw_quote="患者[患者姓名已脱敏]，男，65岁，要求自动出院",
        catalog={"D01": pos_ref_auto_redacted},
        required=True,
        discharge_only=True,
        field_name="self_discharge",
    )
    assert grounded_auto is not None and grounded_auto.span_id == "D01"

    # 增强反例 4：原文同时含真实姓名和否定词“未”，模型吞掉“未” -> 拒绝
    with pytest.raises(ValueError, match="evidence_grounding_failed"):
        eds._ground_span(
            raw_span_id="D01",
            raw_quote="患者[患者姓名已脱敏]要求自动出院",
            catalog={"D01": named_neg_ref},
            required=True,
            discharge_only=True,
            field_name="self_discharge",
        )

    # 增强反例 5：错误脱敏占位类型（手机号替代姓名） -> 拒绝
    with pytest.raises(ValueError, match="evidence_grounding_failed"):
        eds._ground_span(
            raw_span_id="D01",
            raw_quote="患者[手机号已脱敏]要求自动出院",
            catalog={"D01": pos_ref_with_sent},
            required=True,
            discharge_only=True,
            field_name="self_discharge",
        )


@pytest.mark.asyncio
async def test_r2_early_discharge_end_to_end_redacted_negation_swallow_blocked_and_real_name_passes() -> None:
    """正式执行链验证：占位吞否定词阻断为 technical_error，实际脱敏后的真实姓名引文（含跨句脱敏）正常通过。"""
    from app.services.luxian_0609.llm_prompt_privacy import wrap_luxian_0609_llm_client

    # 场景 A：原文“患者未要求自动出院”，模型伪造占位吞掉“未” -> 绝不错误豁免，必须拒收为 technical_error
    rows_neg = _standard_early_discharge_rows()
    rows_neg["discharge_record"] = ({
        **rows_neg["discharge_record"][0],
        "treatment_course": (
            "入院后完善胸部CT及血常规检查。患者未要求自动出院，但住院诊疗经过中未记录具体抗感染治疗。"
            "拟安排后续检查。"
        ),
        "discharge_order": "建议院外继续诊治。",
    },)
    session_neg = _build_ama_session(rows_by_source=rows_neg, selected_rule_ids=(RULE_ID,))
    d_text_neg = dcc._text(rows_neg["discharge_record"][0], "discharge_record")
    sd_idx_neg = next(
        idx for idx, seg in enumerate(stages.segments(d_text_neg), 1)
        if "患者未要求自动出院" in seg["text"]
    )
    ext_idx_neg = next(
        idx for idx, seg in enumerate(stages.segments(d_text_neg), 1)
        if "建议院外继续诊治" in seg["text"]
    )
    bad_placeholder_payload = _early_payload(
        self_discharge_span_id=f"D{sd_idx_neg:02d}",
        self_discharge_quote="患者[患者姓名已脱敏]要求自动出院",
        diagnostic_workup_span_id="D01",
        diagnostic_workup_quote="入院后完善胸部CT及血常规检查",
        external_care_span_id=f"D{ext_idx_neg:02d}",
    )
    client_neg = wrap_luxian_0609_llm_client(
        _ScriptedClient(
            {
                "A": [_ok_resp(_stage_a_payload(treatment="missing", evolution="present", outcome="present"))],
                "EARLY": [_ok_resp(bad_placeholder_payload), _ok_resp(bad_placeholder_payload)],
            }
        ),
        identity_values=("牟甲乙",),
    )
    with material_review():
        executed_neg = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_ID,),
            decision_rule_ids=(RULE_ID,),
            evidence_snapshot=session_neg.snapshot,
            evidence_materials=session_neg.materials,
            llm_client=client_neg,
        )
        reduced_neg = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=executed_neg.decisions,
            expected_rule_ids=(RULE_ID,),
            snapshot=session_neg.snapshot,
            evidence_materials=session_neg.materials,
        )
        final_neg = _canonical_extended_result(
            rule_id=RULE_ID,
            snapshot=session_neg.snapshot,
            materials=session_neg.materials,
            result=executed_neg,
            reduced=reduced_neg,
        )
    assert final_neg["status"] == "technical_error"
    assert final_neg["reason_code"] == "model_invalid_output"
    assert "evidence_grounding_failed" in (
        (final_neg.get("metadata") or {}).get("model_failure_diagnostics") or {}
    ).get("validation_codes", ())

    # 场景 B：跨句脱敏（D01 含患者姓名：王小明，D02 含“患者王小明要求自动出院”）-> 模型返回脱敏引文正常通过
    rows_pos = _standard_early_discharge_rows()
    rows_pos["discharge_record"] = ({
        **rows_pos["discharge_record"][0],
        "treatment_course": (
            "患者姓名：王小明，入院后完善胸部CT及血常规检查，暂未开展药物或手术治疗。"
            "患者王小明要求自动出院，签字确认。"
        ),
        "discharge_order": "建议院外继续诊治。",
    },)
    session_pos = _build_ama_session(rows_by_source=rows_pos, selected_rule_ids=(RULE_ID,))
    d_text_pos = dcc._text(rows_pos["discharge_record"][0], "discharge_record")
    sd_idx_pos = next(
        idx for idx, seg in enumerate(stages.segments(d_text_pos), 1)
        if "患者王小明要求自动出院" in seg["text"]
    )
    ext_idx_pos = next(
        idx for idx, seg in enumerate(stages.segments(d_text_pos), 1)
        if "建议院外继续诊治" in seg["text"]
    )
    good_placeholder_payload = _early_payload(
        self_discharge_span_id=f"D{sd_idx_pos:02d}",
        self_discharge_quote="患者[患者姓名已脱敏]要求自动出院",
        diagnostic_workup_span_id="D01",
        diagnostic_workup_quote="入院后完善胸部CT及血常规检查",
        external_care_span_id=f"D{ext_idx_pos:02d}",
    )
    client_pos = wrap_luxian_0609_llm_client(
        _ScriptedClient(
            {
                "A": [_ok_resp(_stage_a_payload(treatment="missing", evolution="present", outcome="present"))],
                "EARLY": [_ok_resp(good_placeholder_payload)],
            }
        ),
        identity_values=("王小明",),
    )
    with material_review():
        executed_pos = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_ID,),
            decision_rule_ids=(RULE_ID,),
            evidence_snapshot=session_pos.snapshot,
            evidence_materials=session_pos.materials,
            llm_client=client_pos,
        )
        reduced_pos = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=executed_pos.decisions,
            expected_rule_ids=(RULE_ID,),
            snapshot=session_pos.snapshot,
            evidence_materials=session_pos.materials,
        )
        final_pos = _canonical_extended_result(
            rule_id=RULE_ID,
            snapshot=session_pos.snapshot,
            materials=session_pos.materials,
            result=executed_pos,
            reduced=reduced_pos,
        )
    assert final_pos["status"] == "compliant"
    assert final_pos["reason_code"] == "requirement_satisfied"


@pytest.mark.asyncio
async def test_long_ama_discharge_with_200_lines_under_48k_budget_is_not_falsely_truncated() -> None:
    extra_exam = "\n".join(f"检查{i}：阴性。" for i in range(1, 201))
    rows = _standard_early_discharge_rows()
    rows["discharge_record"] = ({**rows["discharge_record"][0], "positive_assist_exam": extra_exam},)
    session = _build_ama_session(rows_by_source=rows, selected_rule_ids=(RULE_ID,))
    # 根据实际分段精确定位 external_care_span_id（保持严格逐字引文约束）
    d_text = dcc._text(rows["discharge_record"][0], "discharge_record")
    ext_idx = next(
        idx for idx, seg in enumerate(stages.segments(d_text), 1)
        if "建议院外继续诊治" in seg["text"]
    )
    client = _ScriptedClient(
        {
            "A": [_ok_resp(_stage_a_payload(treatment="missing", evolution="present", outcome="present"))],
            "EARLY": [_ok_resp(_early_payload(external_care_span_id=f"D{ext_idx:02d}"))],
        }
    )
    with material_review():
        executed = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_ID,),
            decision_rule_ids=(RULE_ID,),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=executed.decisions,
            expected_rule_ids=(RULE_ID,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = _canonical_extended_result(
            rule_id=RULE_ID,
            snapshot=session.snapshot,
            materials=session.materials,
            result=executed,
            reduced=reduced,
        )

    assert final["status"] == "compliant"
    assert final["reason_code"] == "requirement_satisfied"
