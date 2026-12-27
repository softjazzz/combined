"""MEDQC-55-RULES-BUSINESS-FIX-01 WP1 永久回归测试（会诊及危急值误扣/漏判 + 用户口径 B4）。

严格 offline 合成数据，不调用真实模型、数据库或外部服务，覆盖审计项：
- Z07 (P0, 03-01-05): 会诊后续病程补核超时/异常/非法 JSON/Schema/引文失败 -> S07 隔离且零隐私泄露，不覆盖独立违规；
- A02 (P0, 06-04-01/06-04-02): 危急值模型超时/解析/Schema/引文失败 -> S07 隔离且单事件独立保留；
- A01 (P0, 06-04-01/06-04-02): 显式关联键 + 记录时间绝不跳过正文语义核验（仅接报/未处理/无关项均不得误判合规）；
- Z01 & Z02 (P1, 03-01-04/03-01-05): 部分落实逐项核销 + 时间前缀归一化键对齐（且不合并不同临床措施）；
- Z03 (P1, 03-01-04): 已停用/已撤回/已作废旧医嘱不得证明继续治疗；
- Z04 (P1, 03-01-04): 在院会诊未满评价窗报 evaluation_window_not_mature (S06) 且不输出误导性“未执行”文案；
- Z05 (P1, 03-01-04): 非药品医嘱覆盖未证不阻断已取得的病程书面完成证据；
- Z06 (P1, 03-01-05): 长病程首/中/尾段滑窗切分与超 24 篇分批补核；
- Z08 (P1, 03-01-05): 后续病程记明沟通与患方明确拒绝时，不要求会诊单重复提供沟通引文，同时保留引文真实性校验；
- Z11 (用户口径 B4, 03-01-04): 纯检验类建议声明 scoped_required_sources（免强求药品医嘱覆盖）且执行器不被药品覆盖未证阻断。
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import logging
from typing import Any

import pytest

from app.services import case_material_snapshot as automatic_material
from app.services.custom_qc_workspace_service import project_customer_safe_result_item
from app.services.luxian_0609 import (
    consultation_disposition_record as disposition_mod,
    consultation_order_scope as order_scope_mod,
    native_consultation_episode_execution as consult_exec,
)
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.material_review import material_review
from app.services.qc_workspace.canonical_result_store import envelope_item_from_rule_result
from app.services.scoring_service import score_result


def _verified_scope(status: str = "available", row_count: int = 1) -> dict[str, Any]:
    return {
        "protocol": "cdm-auto-v1",
        "status": status,
        "coverage": "complete",
        "can_judge_clinical_absence": True,
        "publication": "verified",
        "publication_metadata_status": "metadata_available",
        "row_count": row_count,
    }


def _unproven_scope(status: str = "available", row_count: int = 1) -> dict[str, Any]:
    return {
        "protocol": "cdm-auto-v1",
        "status": status,
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "publication": "receipt_unverified",
        "row_count": row_count,
    }


def _session(
    rule_ids: tuple[str, ...],
    rows_by_source: dict[str, tuple[dict[str, Any], ...]],
    *,
    scopes: dict[str, dict[str, Any]],
    as_of_date: str = "2026-08-20",
    discharge_datetime: str | None = None,
):
    date_only = as_of_date.split("T", 1)[0]
    created_at = f"{as_of_date}+08:00" if "T" in as_of_date else f"{date_only}T12:00:00+08:00"
    extra_rows = dict(rows_by_source)
    if discharge_datetime:
        extra_rows["inpat_registration.discharge_horizon"] = ({"discharge_datetime": discharge_datetime},)
        extra_rows["inpat_registration"] = (
            {"admission_datetime": "2026-10-01 08:00:00", "discharge_datetime": discharge_datetime},
        )
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id="SYN-I",
        patient_id="SYN-P",
        visit_id="SYN-V",
        source_schema="cdm",
        evaluation_as_of_date=date_only,
        created_at=created_at,
        row_reader=lambda **kwargs: SnapshotSourceRows.create(
            source_key=kwargs["source_key"],
            rows=extra_rows.get(kwargs["source_key"], ()),
            truncated=False,
            limit_rows=200,
            material_scope=scopes.get(kwargs["source_key"]),
        ),
    )
    return session.snapshot, session.materials


@contextmanager
def _cdm_auto_context(
    rows_by_source: dict[str, tuple[dict[str, Any], ...]],
    scopes: dict[str, dict[str, Any]],
):
    with material_review():
        with automatic_material.activate(
            {
                "tables": {k.split(".")[0]: list(v) for k, v in rows_by_source.items()},
                "automatic_material": {
                    "protocol": "cdm-auto-v1",
                    "publication": {"status": "metadata_available", "rows": {}},
                    "sources": scopes,
                },
            }
        ):
            yield

pytestmark = pytest.mark.asyncio

R04 = "LX0609-03-01-04"
R05 = "LX0609-03-01-05"
CV1 = "LX0609-06-04-01"
CV2 = "LX0609-06-04-02"

CONSULT_SOURCES = (
    "consultation_record",
    "inpat_drug_order",
    "inpat_nondrug_order",
    "daily_course_record",
    "senior_course_record",
    "labtest_master",
    "labtest_item_report",
    "exam_master",
    "exam_item_report",
    "discharge_record",
    "admission_record",
)
CV_SOURCES = (
    "labtest_item_report",
    "labtest_master",
    "crisis_value_record",
    "daily_course_record",
    "senior_course_record",
    "first_course_record",
    "rescue_record",
    "discharge_record",
)


def _llm_resp(payload: Any, *, finish_reason: str = "stop") -> dict[str, Any]:
    content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {
        "choices": [{"finish_reason": finish_reason, "message": {"content": content}}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
    }


def _opinion_payload(doc_ref: str, opinion_quotes: list[str], feedback_quotes: list[str]) -> dict[str, Any]:
    return {
        "schema_version": f"{disposition_mod.SCHEMA_VERSION}-opinions",
        "documents": [
            {
                "ref": doc_ref,
                "scope": "ordinary",
                "suggestion_state": "present",
                "opinion_quotes": opinion_quotes,
                "feedback_quotes": feedback_quotes,
            }
        ],
    }


def _action_item(action_quote: str, feedback_quote: str, feedback_kind: str) -> dict[str, Any]:
    return {
        "action_quote": action_quote,
        "feedback_quote": feedback_quote,
        "feedback_kind": feedback_kind,
        "referent_quote": "",
    }


class _SequentialStub:
    def __init__(self, *responses: Any) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        if not self._responses:
            raise AssertionError("unexpected extra LLM call")
        nxt = self._responses.pop(0)
        if callable(nxt):
            nxt = nxt(prompt)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


async def _run_consult_pipeline(
    *,
    rule_ids: tuple[str, ...],
    data: dict[str, list[dict[str, Any]]],
    llm_client: Any,
    unknown: tuple[str, ...] = (),
    as_of_date: str = "2026-10-15T10:00:00",
    discharge_datetime: str | None = None,
    visit_id: str = "WP1-VISIT",
) -> dict[str, Any]:
    rows = {k: tuple(data.get(k, ())) for k in CONSULT_SOURCES}
    scopes = {
        k: (_unproven_scope if k in unknown else _verified_scope)("available" if v else "empty", len(v))
        for k, v in rows.items()
    }
    snap, mat = _session(
        rule_ids, rows, scopes=scopes, as_of_date=as_of_date, discharge_datetime=discharge_datetime
    )
    with _cdm_auto_context(rows, scopes):
        outcome = await consult_exec.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=rule_ids,
            decision_rule_ids=rule_ids,
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id=visit_id,
            source_schema=None,
            evidence_materials=mat,
            evidence_snapshot=snap,
            llm_client=llm_client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=outcome.decisions,
            expected_rule_ids=rule_ids,
            snapshot=snap,
            evidence_materials=mat,
        )
        wrapper_rules = [{"rule_id": r, "rule_code": r, "name": r} for r in rule_ids]
        finals = aggregate_luxian_0609_results(
            wrapper_rules=wrapper_rules,
            execution_results=[],
            reduced_decisions=reduced,
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=outcome.customer_display_facts,
            audit_context={"evidence_snapshot": snap, "evidence_materials": mat},
        )
        stored = [envelope_item_from_rule_result(item, hmac_key="offline-only") for item in finals]
        visible = [project_customer_safe_result_item(item, hmac_key="offline-only") for item in stored]
        standard = {
            "base_score": 100,
            "items": [
                {"rule_id": R04, "group_name": "会诊", "deduction": 4},
                {"rule_id": R05, "group_name": "会诊", "deduction": 2},
            ],
        }
        scored = score_result(visible, standard, included_rule_ids=rule_ids)
    return {
        "snapshot": snap,
        "outcome": outcome,
        "reduced": {d.rule_id: d for d in reduced},
        "finals": {item["rule_id"]: item for item in finals},
        "visible": {item["rule_id"]: item for item in visible},
        "scored": scored,
    }


async def _run_cv_pipeline(
    *,
    data: dict[str, list[dict[str, Any]]],
    llm_client: Any,
    unknown: tuple[str, ...] = (),
    as_of_date: str = "2026-08-20",
) -> dict[str, Any]:
    rule_ids = (CV1, CV2)
    rows = {k: tuple(data.get(k, ())) for k in CV_SOURCES}
    scopes = {
        k: (_unproven_scope if k in unknown else _verified_scope)("available" if v else "empty", len(v))
        for k, v in rows.items()
    }
    snap, mat = _session(rule_ids, rows, scopes=scopes, as_of_date=as_of_date)
    with _cdm_auto_context(rows, scopes):
        outcome = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=rule_ids,
            decision_rule_ids=rule_ids,
            wrapper_rules=(),
            llm_client=llm_client,
            evidence_snapshot=snap,
            evidence_materials=mat,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=outcome.decisions,
            expected_rule_ids=rule_ids,
            snapshot=snap,
            evidence_materials=mat,
        )
        wrapper_rules = [{"rule_id": r, "rule_code": r, "name": r} for r in rule_ids]
        finals = aggregate_luxian_0609_results(
            wrapper_rules=wrapper_rules,
            execution_results=[],
            reduced_decisions=reduced,
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=outcome.customer_display_facts,
            audit_context={"evidence_snapshot": snap, "evidence_materials": mat},
        )
        stored = [envelope_item_from_rule_result(item, hmac_key="offline-only") for item in finals]
        visible = [project_customer_safe_result_item(item, hmac_key="offline-only") for item in stored]
        standard = {
            "base_score": 100,
            "items": [
                {"rule_id": CV1, "group_name": "危急值", "deduction": 1},
                {"rule_id": CV2, "group_name": "危急值", "deduction": 1},
            ],
        }
        scored = score_result(visible, standard, included_rule_ids=rule_ids)
    return {
        "outcome": outcome,
        "reduced": {d.rule_id: d for d in reduced},
        "finals": {item["rule_id"]: item for item in finals},
        "visible": {item["rule_id"]: item for item in visible},
        "scored": scored,
    }


# ---------------------------------------------------------------------------
# Z07 (P0, 03-01-05): 会诊后续病程补核技术异常隔离与零隐私保护
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure_resp", "expected_reason", "expected_stage"),
    [
        (TimeoutError("simulated followup timeout"), "model_timeout", "model_call"),
        (RuntimeError("simulated transport failure"), "execution_program_error", "model_call"),
        (_llm_resp("{"), "model_parse_error", "response_parse"),
        (_llm_resp({"schema_version": disposition_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION, "items": []}, finish_reason="length"), "model_output_truncated", "response_parse"),
        (_llm_resp({"schema_version": "bad-schema", "items": []}), "model_invalid_output", "schema_validation"),
        (
            _llm_resp(
                {
                    "schema_version": disposition_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
                    "items": [
                        {
                            "ref": "consultation_record-1",
                            "action_index": 1,
                            "resolution": "concrete_disposition_documented",
                            "consultation_comm_quote": "",
                            "followup_ref": "followup-daily_course_record-1",
                            "refusal_quote": "原文不存在的捏造处置引文",
                        }
                    ],
                }
            ),
            "model_invalid_output",
            "evidence_validation",
        ),
    ],
)
async def test_z07_followup_technical_failures_isolated_to_s07_without_accusing_doctor(
    caplog, failure_resp, expected_reason, expected_stage
):
    """Z07：超时/调用失败/JSON错误/截断/Schema异常/引文校验失败绝不得判医生违规，须隔离为 S07 且不泄露患者隐私。"""
    caplog.set_level(logging.WARNING)
    consult_doc = {
        "document_id": "C-Z07",
        "document_title": "请会诊执行记录",
        "record_time": "2026-10-04 10:00:00",
        "record_content": "患者姓名：张合成。会诊意见：建议复查血清电解质。科室处理：我科已执行。",
    }
    course_doc = {
        "document_id": "D-Z07",
        "document_title": "日常病程记录",
        "record_time": "2026-10-04 16:00:00",
        "record_content": "患者姓名：张合成，已抽血复查血清电解质并予补钾。",
    }
    client = _SequentialStub(
        _llm_resp(_opinion_payload("consultation_record-1", ["建议复查血清电解质"], ["我科已执行。"])),
        _llm_resp(
            {
                "schema_version": disposition_mod.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [_action_item("建议复查血清电解质", "我科已执行。", "generic")],
                        "therapies": [],
                        "other_actions": [],
                    }
                ],
            }
        ),
        failure_resp,
    )
    res = await _run_consult_pipeline(
        rule_ids=(R05,),
        data={"consultation_record": [consult_doc], "daily_course_record": [course_doc]},
        llm_client=client,
        visit_id=f"WP1-Z07-{expected_stage}",
    )
    vis = res["visible"][R05]
    assert vis["status"] == "technical_error"
    assert vis["business_status_code"] == "S07"
    assert vis["reason_code"] == expected_reason
    assert res["scored"]["score"] == 100.0
    assert res["scored"]["deductions"] == []
    # 严禁泄露患者姓名原文到结果或日志
    assert "张合成" not in json.dumps(vis, ensure_ascii=False)
    assert "张合成" not in caplog.text
    assert f"stage={expected_stage}" in caplog.text
    assert "rule_id=LX0609-03-01-05" in caplog.text


@pytest.mark.parametrize(
    "unknown_sources",
    [
        (),
        ("daily_course_record",),
        ("consultation_record", "daily_course_record", "senior_course_record", "discharge_record"),
        ("senior_course_record",),
    ],
)
async def test_z07_followup_timeout_across_all_four_coverage_modes(unknown_sources):
    """Z07：对应 followup_probe 四种覆盖对照，补核超时均稳定报 S07（0 扣分），补核成功均报 S01。"""
    data = {
        "consultation_record": [
            {
                "document_id": "C-COV",
                "document_title": "请会诊执行记录",
                "record_time": "2026-10-04 10:00:00",
                "record_content": "会诊意见：建议复查血清电解质。科室处理：我科已执行。",
            }
        ],
        "daily_course_record": [
            {
                "document_id": "D-COV",
                "document_title": "日常病程记录",
                "record_time": "2026-10-04 15:00:00",
                "record_content": "已按会诊意见抽血复查血清电解质，结果回报血钾 3.8 mmol/L。",
            }
        ],
    }
    op = _llm_resp(_opinion_payload("consultation_record-1", ["建议复查血清电解质"], ["我科已执行。"]))
    act = _llm_resp(
        {
            "schema_version": disposition_mod.SCHEMA_VERSION,
            "documents": [
                {
                    "ref": "consultation_record-1",
                    "medications": [],
                    "examinations": [_action_item("建议复查血清电解质", "我科已执行。", "generic")],
                    "therapies": [],
                    "other_actions": [],
                }
            ],
        }
    )
    ok_followup = _llm_resp(
        {
            "schema_version": disposition_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
            "items": [
                {
                    "ref": "consultation_record-1",
                    "action_index": 1,
                    "resolution": "concrete_disposition_documented",
                    "consultation_comm_quote": "",
                    "followup_ref": "followup-daily_course_record-1",
                    "refusal_quote": "已按会诊意见抽血复查血清电解质，结果回报血钾 3.8 mmol/L。",
                }
            ],
        }
    )
    res_ok = await _run_consult_pipeline(
        rule_ids=(R05,), data=data, llm_client=_SequentialStub(op, act, ok_followup),
        unknown=unknown_sources, visit_id=f"WP1-COV-OK-{len(unknown_sources)}",
    )
    assert res_ok["visible"][R05]["business_status_code"] == "S01"
    assert res_ok["scored"]["score"] == 100.0

    res_to = await _run_consult_pipeline(
        rule_ids=(R05,), data=data, llm_client=_SequentialStub(op, act, TimeoutError("timeout")),
        unknown=unknown_sources, visit_id=f"WP1-COV-TO-{len(unknown_sources)}",
    )
    assert res_to["visible"][R05]["business_status_code"] == "S07"
    assert res_to["visible"][R05]["reason_code"] == "model_timeout"
    assert res_to["scored"]["score"] == 100.0
    assert res_to["scored"]["deductions"] == []


async def test_z07_followup_timeout_preserves_independent_confirmed_violation():
    """Z07 隔离保护：会诊1无后续病程独立成立违规，会诊2补核超时 -> 保留会诊1违规，不把会诊2算进违规。"""
    docs = (
        {
            "ref": "consultation_record-1",
            "time": "2026-10-05 18:00:00",
            "document_title": "请会诊执行记录",
            "text": "会诊意见：建议完善心脏彩超。科室处理：我科已执行。",
        },
        {
            "ref": "consultation_record-2",
            "time": "2026-10-04 10:00:00",
            "document_title": "请会诊执行记录",
            "text": "会诊意见：建议复查血清电解质。科室处理：我科已执行。",
        },
    )
    # 唯一病程时间在 10-04 14:00（晚于会诊2、早于会诊1），故会诊1无需补核已独立成立违规，会诊2进入补核并超时
    followups = (
        {
            "ref": "followup-daily_course_record-1",
            "source": "daily_course_record",
            "time": "2026-10-04 14:00:00",
            "text": "已按会诊意见复查血清电解质。",
        },
    )
    client = _SequentialStub(
        _llm_resp(
            {
                "schema_version": f"{disposition_mod.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议完善心脏彩超"],
                        "feedback_quotes": ["我科已执行。"],
                    },
                    {
                        "ref": "consultation_record-2",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议复查血清电解质"],
                        "feedback_quotes": ["我科已执行。"],
                    },
                ],
            }
        ),
        _llm_resp(
            {
                "schema_version": disposition_mod.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [_action_item("建议完善心脏彩超", "我科已执行。", "generic")],
                        "therapies": [],
                        "other_actions": [],
                    },
                    {
                        "ref": "consultation_record-2",
                        "medications": [],
                        "examinations": [_action_item("建议复查血清电解质", "我科已执行。", "generic")],
                        "therapies": [],
                        "other_actions": [],
                    },
                ],
            }
        ),
        TimeoutError("followup timeout for consultation-2"),
    )
    outcome = await disposition_mod.check_disposition_record(
        documents=docs,
        followup_documents=followups,
        llm_client=client,
    )
    assert outcome.status == "non_compliant"
    assert outcome.fact_refs == ("consultation_record-1",)
    assert "consultation_record-2" not in outcome.fact_refs


# ---------------------------------------------------------------------------
# A02 (P0, 06-04-01 / 06-04-02): 危急值模型异常隔离为 S07 且单事件独立保留
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "resp", "expected_state"),
    [
        ("matched", _llm_resp({"results": [{"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。"}]}), "S01"),
        ("timeout", TimeoutError("cv timeout"), "S07"),
        ("invalid_json", _llm_resp("{"), "S07"),
        ("invalid_quote", _llm_resp({"results": [{"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "原文不存在的引文"}]}), "S07"),
        ("bad_schema", _llm_resp({"wrong_key": []}), "S07"),
    ],
)
async def test_a02_cv_llm_failures_isolated_to_s07_never_blame_doctor(mode, resp, expected_state):
    """A02：危急值模型超时/非法 JSON/Schema 异常/引文校验失败均报 S07（0 扣分），严禁判医生未记录或未处置（S02）。"""
    lab = {
        "document_id": "LAB1",
        "test_id": "T1",
        "item_name": "血钾",
        "result": "2.8",
        "unit": "mmol/L",
        "abnormal_indicator": "PL",
        "report_datetime": "2026-08-01 10:00:00",
    }
    res = await _run_cv_pipeline(
        data={
            "labtest_item_report": [lab],
            "labtest_master": [{"test_id": "T1", "report_datetime": "2026-08-01 10:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "N1",
                    "record_time": "2026-08-01 11:00:00",
                    "record_content": "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。",
                }
            ],
        },
        llm_client=_SequentialStub(resp),
    )
    assert res["visible"][CV1]["business_status_code"] == expected_state
    assert res["visible"][CV2]["business_status_code"] == expected_state
    assert res["scored"]["deductions"] == []


async def test_a02_cv_single_event_isolation_preserves_independent_confirmed_defect():
    """A02 单事件隔离：E1 已独立确诊超 6 小时处置，E2 模型超时 -> 06-04-01 保留 E1 违规，06-04-02 对 E2 报 S07 不诬陷未记录。"""
    lab1 = {
        "document_id": "LAB1",
        "test_id": "T1",
        "item_name": "血钾",
        "result": "2.8",
        "unit": "mmol/L",
        "abnormal_indicator": "PL",
        "report_datetime": "2026-08-01 10:00:00",
    }
    lab2 = {
        "document_id": "LAB2",
        "test_id": "T2",
        "item_name": "血钠",
        "result": "118",
        "unit": "mmol/L",
        "abnormal_indicator": "PL",
        "report_datetime": "2026-08-01 10:30:00",
    }
    res = await _run_cv_pipeline(
        data={
            "labtest_item_report": [lab1, lab2],
            "labtest_master": [
                {"test_id": "T1", "report_datetime": "2026-08-01 10:00:00"},
                {"test_id": "T2", "report_datetime": "2026-08-01 10:30:00"},
            ],
            # E1 纯结构化无正文且首次处置超 6h（独立确立超时）；E2 带正文需 LLM 语义核验并超时
            "crisis_value_record": [
                {
                    "document_id": "CV1",
                    "test_id": "T1",
                    "record_time": "2026-08-01 18:00:00",
                    "first_disposition_time": "2026-08-01 18:00:00",
                },
                {
                    "document_id": "CV2",
                    "test_id": "T2",
                    "record_time": "2026-08-01 11:00:00",
                    "record_content": "血钠危急值118 mmol/L，已予高渗盐水处理。",
                },
            ],
        },
        llm_client=_SequentialStub(TimeoutError("E2 llm timeout")),
    )
    assert res["visible"][CV1]["business_status_code"] == "S02"
    assert res["visible"][CV2]["business_status_code"] == "S07"


# ---------------------------------------------------------------------------
# A01 (P0, 06-04-01 / 06-04-02): 显式主键+书写时间绝不跳过正文医学语义核验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "content", "stamp", "extra", "llm_status", "quote", "expected_cv1", "expected_cv2"),
    [
        (
            "cv_keyed_positive",
            "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。",
            "2026-08-01 11:00:00",
            {},
            "matched",
            "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。",
            "S01",
            "S01",
        ),
        (
            "cv_keyed_unhandled",
            "血钾危急值2.8 mmol/L，仅收到检验科电话通知，尚未评估，尚未处置。",
            "2026-08-01 11:00:00",
            {},
            "not_found",
            "",
            "S04",
            "S02",
        ),
        (
            "cv_keyed_unhandled_with_time",
            "血钾危急值2.8 mmol/L，仅收到检验科电话通知，尚未评估，尚未处置。",
            "2026-08-01 11:00:00",
            {"disposition_time": "2026-08-01 11:00:00"},
            "not_found",
            "",
            "S04",
            "S02",
        ),
        (
            "cv_keyed_unrelated",
            "白细胞计数复查正常，继续监测血压。",
            "2026-08-01 11:00:00",
            {},
            "not_found",
            "",
            "S04",
            "S02",
        ),
        (
            "cv_different_item",
            "血钠危急值，已予补钠处理。",
            "2026-08-01 11:00:00",
            {},
            "not_found",
            "",
            "S04",
            "S02",
        ),
        (
            "cv_6h",
            "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。",
            "2026-08-01 16:00:00",
            {"first_disposition_time": "2026-08-01 16:00:00"},
            "matched",
            "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。",
            "S01",
            "S01",
        ),
        (
            "cv_6h_plus_1s",
            "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。",
            "2026-08-01 16:00:01",
            {"first_disposition_time": "2026-08-01 16:00:01"},
            "matched",
            "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。",
            "S02",
            "S01",
        ),
        (
            "cv_25h_keyed",
            "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。",
            "2026-08-02 11:00:00",
            {},
            "matched",
            "血钾危急值2.8 mmol/L，已予补钾处理并复查血钾。",
            "S04",
            "S01",
        ),
    ],
)
async def test_a01_keyed_prose_records_require_llm_semantic_verification(
    tag, content, stamp, extra, llm_status, quote, expected_cv1, expected_cv2
):
    """A01：显式关联编号 + 记录时间只能证明归属与书写时刻，带正文记录必须走 LLM 语义核验。"""
    lab = {
        "document_id": "LAB1",
        "test_id": "T1",
        "item_name": "血钾",
        "result": "2.8",
        "unit": "mmol/L",
        "abnormal_indicator": "PL",
        "report_datetime": "2026-08-01 10:00:00",
    }
    client = _SequentialStub(
        _llm_resp(
            {
                "results": [
                    {
                        "event_id": "E1",
                        "status": llm_status,
                        "doc_id": "D1" if llm_status == "matched" else "",
                        "evidence_quote": quote,
                    }
                ]
            }
        )
    )
    res = await _run_cv_pipeline(
        data={
            "labtest_item_report": [lab],
            "labtest_master": [{"test_id": "T1", "report_datetime": "2026-08-01 10:00:00"}],
            "crisis_value_record": [
                {
                    "document_id": "CV1",
                    "test_id": "T1",
                    "record_time": stamp,
                    "record_content": content,
                    **extra,
                }
            ],
        },
        llm_client=client,
    )
    assert len(client.prompts) == 1, f"{tag} 必须经过 LLM 语义核验"
    assert res["visible"][CV1]["business_status_code"] == expected_cv1
    assert res["visible"][CV2]["business_status_code"] == expected_cv2


# ---------------------------------------------------------------------------
# Z01 & Z02 (P1, 03-01-04 / 03-01-05): 部分核销与规范化措施去重键对齐
# ---------------------------------------------------------------------------


async def test_z01_two_recommendations_partial_resolution_clears_completed_item_and_dedups():
    """Z01：两项会诊建议中第1项已书面补齐、第2项未落实 -> 05 核销第1项仅保留第2项，04 不错述第1项条件未成立，同建议单扣。"""
    consult_doc = {
        "document_id": "C-Z01",
        "document_title": "请会诊执行记录",
        "record_time": "2026-10-04 10:00:00",
        "record_content": "会诊意见：1.建议复查血清电解质；2.建议完善心脏彩超。科室处理：我科已执行。",
    }
    course_doc = {
        "document_id": "D-Z01",
        "document_title": "日常病程记录",
        "record_time": "2026-10-04 15:00:00",
        "record_content": "已抽血复查血清电解质，结果示血钾 3.9 mmol/L。",
    }
    client = _SequentialStub(
        # 1) 04 stage1 抽取两条建议
        _llm_resp(
            {
                "episodes": [
                    {
                        "episode_ref": "consultation_record-1",
                        "member_refs": ["consultation_record-1"],
                        "application_state": "clear",
                        "opinion_state": "clear",
                        "application_refs": ["consultation_record-1"],
                        "opinion_refs": ["consultation_record-1"],
                        "confidence": "high",
                        "recommendations": [
                            {
                                "recommendation_ref": "consultation_record-1#r1",
                                "action_type": "test",
                                "source_quote": "建议复查血清电解质",
                                "normalized_action": "复查血清电解质",
                                "opinion_ref": "consultation_record-1",
                            },
                            {
                                "recommendation_ref": "consultation_record-1#r2",
                                "action_type": "test",
                                "source_quote": "建议完善心脏彩超",
                                "normalized_action": "完善心脏彩超",
                                "opinion_ref": "consultation_record-1",
                            },
                        ],
                    }
                ],
                "non_target_refs": [],
                "unresolved_refs": [],
            }
        ),
        # 2) 04 病程措施核验：第1项找到病程证据，第2项未落实
        _llm_resp(
            {
                "schema_version": "lx0609-consultation-measure-check-v5",
                "measures": [
                    {
                        "recommendation_ref": "consultation_record-1#r1",
                        "measure": "复查血清电解质",
                        "evidence_ref": "c1",
                        "quote": "已抽血复查血清电解质，结果示血钾 3.9 mmol/L。",
                        "executed_action": "复查血清电解质",
                        "action_relation": "matched",
                        "conditional": False,
                    },
                    {
                        "recommendation_ref": "consultation_record-1#r2",
                        "measure": "完善心脏彩超",
                        "evidence_ref": "",
                        "quote": "",
                        "executed_action": "",
                        "action_relation": "not_found",
                        "conditional": False,
                    },
                ],
                "generic": [],
            }
        ),
        # 3) 05 意见识别
        _llm_resp(
            _opinion_payload(
                "consultation_record-1",
                ["建议复查血清电解质", "建议完善心脏彩超"],
                ["我科已执行。"],
            )
        ),
        # 4) 05 处置评估（两项在会诊单均为 generic）
        _llm_resp(
            {
                "schema_version": disposition_mod.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [
                            _action_item("建议复查血清电解质", "我科已执行。", "generic"),
                            _action_item("建议完善心脏彩超", "我科已执行。", "generic"),
                        ],
                        "therapies": [],
                        "other_actions": [],
                    }
                ],
            }
        ),
        # 5) 05 后续病程补核：第1项已书面补齐，第2项未落实
        _llm_resp(
            {
                "schema_version": disposition_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
                "items": [
                    {
                        "ref": "consultation_record-1",
                        "action_index": 1,
                        "resolution": "concrete_disposition_documented",
                        "consultation_comm_quote": "",
                        "followup_ref": "followup-daily_course_record-1",
                        "refusal_quote": "已抽血复查血清电解质，结果示血钾 3.9 mmol/L。",
                    },
                    {
                        "ref": "consultation_record-1",
                        "action_index": 2,
                        "resolution": "unresolved",
                        "consultation_comm_quote": "",
                        "followup_ref": "",
                        "refusal_quote": "",
                    },
                ],
            }
        ),
    )
    res = await _run_consult_pipeline(
        rule_ids=(R04, R05),
        data={"consultation_record": [consult_doc], "daily_course_record": [course_doc]},
        llm_client=client,
        visit_id="WP1-Z01-PARTIAL",
    )
    assert res["visible"][R04]["business_status_code"] == "S02"
    assert res["visible"][R05]["business_status_code"] == "S02"
    r04_keys = res["visible"][R04]["customer_display_facts"]["dedup_event_keys"]
    r05_keys = res["visible"][R05]["customer_display_facts"]["dedup_event_keys"]
    assert r04_keys == r05_keys
    assert len(r05_keys) == 1
    assert "条件未成立" not in res["visible"][R04]["findings"]
    assert "血清电解质" not in res["visible"][R05]["findings"]
    assert "心脏彩超" in res["visible"][R05]["findings"]
    assert res["scored"]["score"] == 96.0
    assert [d["rule_id"] for d in res["scored"]["deductions"]] == [R04]


async def test_z02_timing_prefix_normalization_aligns_keys_without_merging_distinct_measures():
    """Z02：纯执行时间前缀（如“明晨/明日/立即”）归一化后键对齐，不同临床措施绝不合并。"""
    k_full = order_scope_mod.build_consultation_defect_dedup_key(
        event_token="ce_test01", measure_text="建议明晨复查血清电解质"
    )
    k_short = order_scope_mod.build_consultation_defect_dedup_key(
        event_token="ce_test01", measure_text="复查血清电解质"
    )
    k_today = order_scope_mod.build_consultation_defect_dedup_key(
        event_token="ce_test01", measure_text="今日复查血清电解质"
    )
    assert k_full == k_short == k_today and k_full.startswith("consult:ce_test01:m_")

    # 保护：不同临床检查/部位/项目绝不得合并
    assert order_scope_mod.build_consultation_defect_dedup_key(
        event_token="ce_test01", measure_text="完善动态心电图检查"
    ) != order_scope_mod.build_consultation_defect_dedup_key(
        event_token="ce_test01", measure_text="完善心电图检查"
    )
    assert order_scope_mod.build_consultation_defect_dedup_key(
        event_token="ce_test01", measure_text="左肾穿刺活检"
    ) != order_scope_mod.build_consultation_defect_dedup_key(
        event_token="ce_test01", measure_text="右肾穿刺活检"
    )
    assert order_scope_mod.build_consultation_defect_dedup_key(
        event_token="ce_test01", measure_text="复查空腹血糖"
    ) != order_scope_mod.build_consultation_defect_dedup_key(
        event_token="ce_test01", measure_text="复查餐后血糖"
    )


# ---------------------------------------------------------------------------
# Z03 (P1, 03-01-04): 已停用/已撤回旧医嘱不得证明继续治疗
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("order_status", "stop_datetime", "expected_state"),
    [
        ("执行", None, "S01"),
        ("已停止", "2026-10-03 18:00:00", "S02"),
        ("已撤回", None, "S02"),
        ("已作废", None, "S02"),
        # 保护：会诊之后才停用的长期医嘱，在会诊当时仍有效，可证继续治疗
        ("已停止", "2026-10-05 18:00:00", "S01"),
    ],
)
async def test_z03_stopped_or_revoked_order_cannot_prove_continuation(
    order_status, stop_datetime, expected_state
):
    """Z03：会诊前已停用、已撤回或已作废的旧医嘱不得证明继续原方案治疗。"""
    consult_doc = {
        "document_id": "C-Z03",
        "document_title": "请会诊执行记录",
        "record_time": "2026-10-04 10:00:00",
        "record_content": "会诊意见：建议继续美罗培南抗感染治疗。",
    }
    drug_order = {
        "order_id": "ORD-Z03",
        "order_name": "美罗培南",
        "drug_name": "美罗培南",
        "generic_name": "美罗培南",
        "repeat_indicator": "长期",
        "order_status": order_status,
        "order_time": "2026-10-01 08:00:00",
        "planned_start_datetime": "2026-10-01 08:00:00",
        "prescribed_datetime": "2026-10-01 08:00:00",
        "stop_datetime": stop_datetime,
    }
    responses: list[Any] = [
        _llm_resp(
            {
                "episodes": [
                    {
                        "episode_ref": "consultation_record-1",
                        "member_refs": ["consultation_record-1"],
                        "application_state": "clear",
                        "opinion_state": "clear",
                        "application_refs": ["consultation_record-1"],
                        "opinion_refs": ["consultation_record-1"],
                        "confidence": "high",
                        "recommendations": [
                            {
                                "recommendation_ref": "consultation_record-1#r1",
                                "action_type": "medication",
                                "source_quote": "建议继续美罗培南抗感染治疗",
                                "normalized_action": "继续美罗培南抗感染治疗",
                                "opinion_ref": "consultation_record-1",
                                "continues_current_treatment": True,
                            }
                        ],
                    }
                ],
                "non_target_refs": [],
                "unresolved_refs": [],
            }
        )
    ]
    if expected_state == "S01":
        responses.append(
            _llm_resp(
                {
                    "executions": [
                        {
                            "recommendation_ref": "consultation_record-1#r1",
                            "execution_record_state": "no_trace",
                            "trace_refs": [],
                            "execution_state": "linked_specific",
                            "structured_action_refs": ["inpat_drug_order-1"],
                            "execution_quotes": ["美罗培南"],
                            "confidence": "high",
                            "recommendation_coverage_state": "no_trace",
                            "coverage_confidence": "high",
                            "uncovered_source_quotes": [],
                        }
                    ]
                }
            )
        )
        responses.append(
            _llm_resp(
                {
                    "schema_version": "lx0609-consultation-measure-check-v5",
                    "measures": [
                        {
                            "recommendation_ref": "consultation_record-1#r1",
                            "measure": "继续美罗培南抗感染治疗",
                            "evidence_ref": "c1",
                            "quote": "美罗培南",
                            "executed_action": "美罗培南",
                            "action_relation": "matched",
                            "conditional": False,
                        }
                    ],
                    "generic": [],
                }
            )
        )
    res = await _run_consult_pipeline(
        rule_ids=(R04,),
        data={"consultation_record": [consult_doc], "inpat_drug_order": [drug_order]},
        llm_client=_SequentialStub(*responses),
        visit_id=f"WP1-Z03-{order_status}-{stop_datetime or 'none'}",
    )
    assert res["visible"][R04]["business_status_code"] == expected_state


# ---------------------------------------------------------------------------
# Z04 (P1, 03-01-04): 在院会诊未满评价窗报 S06，出院当日已成熟可判违规
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("as_of_date", "discharge_rows", "expected_state", "expected_reason"),
    [
        ("2026-10-04", [], "S06", "evaluation_window_not_mature"),
        ("2026-10-04T18:00:00", [], "S06", "evaluation_window_not_mature"),
        ("2026-10-06", [], "S02", "requirement_violated"),
        # 保护：同日已出院则评估窗已关闭成熟，不再挂 S06
        (
            "2026-10-04T20:00:00",
            [{"document_id": "DIS-1", "discharge_datetime": "2026-10-04 18:00:00", "record_content": "今日出院。"}],
            "S02",
            "requirement_violated",
        ),
    ],
)
async def test_z04_in_stay_immature_window_outputs_s06_without_false_violation(
    as_of_date, discharge_rows, expected_state, expected_reason
):
    """Z04：在院会诊未满 +24h 评价窗输出 S06（evaluation_window_not_mature）且不输出误导性“未执行”文案。"""
    consult_doc = {
        "document_id": "C-Z04",
        "document_title": "请会诊执行记录",
        "record_time": "2026-10-04 10:00:00",
        "record_content": "会诊意见：建议复查血清电解质。",
    }
    z04_responses: list[Any] = [
        _llm_resp(
            {
                "episodes": [
                    {
                        "episode_ref": "consultation_record-1",
                        "member_refs": ["consultation_record-1"],
                        "application_state": "clear",
                        "opinion_state": "clear",
                        "application_refs": ["consultation_record-1"],
                        "opinion_refs": ["consultation_record-1"],
                        "confidence": "high",
                        "recommendations": [
                            {
                                "recommendation_ref": "consultation_record-1#r1",
                                "action_type": "test",
                                "source_quote": "建议复查血清电解质",
                                "normalized_action": "复查血清电解质",
                                "opinion_ref": "consultation_record-1",
                            }
                        ],
                    }
                ],
                "non_target_refs": [],
                "unresolved_refs": [],
            }
        )
    ]
    if discharge_rows:
        z04_responses.append(
            _llm_resp(
                {
                    "schema_version": "lx0609-consultation-measure-check-v5",
                    "measures": [
                        {
                            "recommendation_ref": "consultation_record-1#r1",
                            "measure": "复查血清电解质",
                            "evidence_ref": "",
                            "quote": "",
                            "executed_action": "",
                            "action_relation": "not_found",
                            "conditional": False,
                        }
                    ],
                    "generic": [],
                }
            )
        )
    client = _SequentialStub(*z04_responses)
    res = await _run_consult_pipeline(
        rule_ids=(R04,),
        data={"consultation_record": [consult_doc], "discharge_record": discharge_rows},
        llm_client=client,
        as_of_date=as_of_date,
        discharge_datetime=discharge_rows[0]["discharge_datetime"] if discharge_rows else None,
        visit_id=f"WP1-Z04-{as_of_date}-{len(discharge_rows)}",
    )
    vis = res["visible"][R04]
    assert vis["business_status_code"] == expected_state
    assert vis["reason_code"] == expected_reason
    if expected_state == "S06":
        assert "未执行" not in vis["findings"]
        assert res["scored"]["score"] == 100.0


# ---------------------------------------------------------------------------
# Z05 (P1, 03-01-04): 非药品医嘱覆盖未证不阻断已取得的病程书面完成证据
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("has_written_course", "expected_state", "expected_reason"),
    [
        (True, "S01", "requirement_satisfied"),
        (False, "S04", "candidate_scope_incomplete"),
    ],
)
async def test_z05_unverified_nondrug_coverage_allows_written_course_completion_evidence(
    has_written_course, expected_state, expected_reason
):
    """Z05：inpat_nondrug_order 覆盖未证时，有病程书面完成证据仍应核对通过（S01）；无书面证据则保持 S04 保护。"""
    consult_doc = {
        "document_id": "C-Z05",
        "document_title": "请会诊执行记录",
        "record_time": "2026-10-04 10:00:00",
        "record_content": "会诊意见：建议完善床旁心电图检查。",
    }
    data: dict[str, list[dict[str, Any]]] = {"consultation_record": [consult_doc]}
    responses: list[Any] = [
        _llm_resp(
            {
                "episodes": [
                    {
                        "episode_ref": "consultation_record-1",
                        "member_refs": ["consultation_record-1"],
                        "application_state": "clear",
                        "opinion_state": "clear",
                        "application_refs": ["consultation_record-1"],
                        "opinion_refs": ["consultation_record-1"],
                        "confidence": "high",
                        "recommendations": [
                            {
                                "recommendation_ref": "consultation_record-1#r1",
                                "action_type": "test",
                                "source_quote": "建议完善床旁心电图检查",
                                "normalized_action": "完善床旁心电图检查",
                                "opinion_ref": "consultation_record-1",
                            }
                        ],
                    }
                ],
                "non_target_refs": [],
                "unresolved_refs": [],
            }
        )
    ]
    if has_written_course:
        data["daily_course_record"] = [
            {
                "document_id": "D-Z05",
                "document_title": "日常病程记录",
                "record_time": "2026-10-04 14:00:00",
                "record_content": "已按会诊意见完成床旁心电图检查，提示窦性心律。",
            }
        ]
        responses.append(
            _llm_resp(
                {
                    "schema_version": "lx0609-consultation-measure-check-v5",
                    "measures": [
                        {
                            "recommendation_ref": "consultation_record-1#r1",
                            "measure": "完善床旁心电图检查",
                            "evidence_ref": "c1",
                            "quote": "已按会诊意见完成床旁心电图检查，提示窦性心律。",
                            "executed_action": "完成床旁心电图检查",
                            "action_relation": "matched",
                            "conditional": False,
                        }
                    ],
                    "generic": [],
                }
            )
        )
    res = await _run_consult_pipeline(
        rule_ids=(R04,),
        data=data,
        llm_client=_SequentialStub(*responses),
        unknown=("inpat_nondrug_order",),
        visit_id=f"WP1-Z05-{has_written_course}",
    )
    assert res["visible"][R04]["business_status_code"] == expected_state
    assert res["visible"][R04]["reason_code"] == expected_reason


# ---------------------------------------------------------------------------
# Z06 (P1, 03-01-05): 长病程首/尾段滑窗切分 & 超 24 篇分批核验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("position", ["head", "tail"])
async def test_z06_long_followup_head_and_tail_both_verified(position):
    """Z06：超过 3500 字的长病程记录，具体处置在首段或尾段均可通过重叠滑窗核验通过（S01）。"""
    concrete = "已按会诊意见抽血复查血清电解质，结果回报血钾 3.7 mmol/L。"
    filler = "患者目前生命体征平稳，一般情况可，继续专科护理观察。" * 200
    body = (concrete + filler) if position == "head" else (filler + concrete)

    def _followup_handler(prompt: str) -> dict[str, Any]:
        payload = json.loads(prompt.rsplit("INPUT_JSON=", 1)[1])["followup_documents"]
        hit = next((item["ref"] for item in payload if concrete in item["text"]), "")
        return _llm_resp(
            {
                "schema_version": disposition_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
                "items": [
                    {
                        "ref": "consultation_record-1",
                        "action_index": 1,
                        "resolution": "concrete_disposition_documented" if hit else "unresolved",
                        "consultation_comm_quote": "",
                        "followup_ref": hit,
                        "refusal_quote": concrete if hit else "",
                    }
                ],
            }
        )

    client = _SequentialStub(
        _llm_resp(_opinion_payload("consultation_record-1", ["建议复查血清电解质"], ["我科已执行。"])),
        _llm_resp(
            {
                "schema_version": disposition_mod.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [_action_item("建议复查血清电解质", "我科已执行。", "generic")],
                        "therapies": [],
                        "other_actions": [],
                    }
                ],
            }
        ),
        _followup_handler,
    )
    res = await _run_consult_pipeline(
        rule_ids=(R05,),
        data={
            "consultation_record": [
                {
                    "document_id": "C-Z06",
                    "document_title": "请会诊执行记录",
                    "record_time": "2026-10-04 10:00:00",
                    "record_content": "会诊意见：建议复查血清电解质。科室处理：我科已执行。",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "D-Z06",
                    "document_title": "日常病程记录",
                    "record_time": "2026-10-04 15:00:00",
                    "record_content": body,
                }
            ],
        },
        llm_client=client,
        visit_id=f"WP1-Z06-{position}",
    )
    assert res["visible"][R05]["business_status_code"] == "S01"


async def test_z06_followup_25th_document_verified_across_batches():
    """Z06：超过 24 篇后续病程记录时，第 25 篇的具体处置通过第二批核验命中，不被硬截断丢弃。"""
    concrete = "已按会诊意见抽血复查血清电解质，结果回报血钾 4.0 mmol/L。"
    course_rows = [
        {
            "document_id": f"D-{i:02d}",
            "document_title": "日常病程记录",
            "record_time": f"2026-10-04 {11 + i // 60:02d}:{i % 60:02d}:00",
            "record_content": concrete if i == 25 else f"第{i}次常规查房，病情平稳。",
        }
        for i in range(1, 26)
    ]

    def _batch_handler(prompt: str) -> dict[str, Any]:
        payload = json.loads(prompt.rsplit("INPUT_JSON=", 1)[1])["followup_documents"]
        hit = next((item["ref"] for item in payload if concrete in item["text"]), "")
        return _llm_resp(
            {
                "schema_version": disposition_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
                "items": [
                    {
                        "ref": "consultation_record-1",
                        "action_index": 1,
                        "resolution": "concrete_disposition_documented" if hit else "unresolved",
                        "consultation_comm_quote": "",
                        "followup_ref": hit,
                        "refusal_quote": concrete if hit else "",
                    }
                ],
            }
        )

    client = _SequentialStub(
        _llm_resp(_opinion_payload("consultation_record-1", ["建议复查血清电解质"], ["我科已执行。"])),
        _llm_resp(
            {
                "schema_version": disposition_mod.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [_action_item("建议复查血清电解质", "我科已执行。", "generic")],
                        "therapies": [],
                        "other_actions": [],
                    }
                ],
            }
        ),
        _batch_handler,
        _batch_handler,
    )
    res = await _run_consult_pipeline(
        rule_ids=(R05,),
        data={
            "consultation_record": [
                {
                    "document_id": "C-Z06-25",
                    "document_title": "请会诊执行记录",
                    "record_time": "2026-10-04 10:00:00",
                    "record_content": "会诊意见：建议复查血清电解质。科室处理：我科已执行。",
                }
            ],
            "daily_course_record": course_rows,
        },
        llm_client=client,
        visit_id="WP1-Z06-POS25",
    )
    assert res["visible"][R05]["business_status_code"] == "S01"
    # 2 次基础调用 + 2 批后续病程补核（24 + 1）
    assert len(client.prompts) == 4


# ---------------------------------------------------------------------------
# Z08 (P1, 03-01-05): 后续病程记明沟通与患方明确拒绝时，不强求会诊单重复沟通引文
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("comm_quote", "refusal_quote", "expected_state"),
    [
        ("", "已向患者及家属交代支气管镜检查必要性及风险，患方明确表示拒绝该检查。", "S01"),
        # 保护：若提供了非空 consultation_comm_quote 但捏造原文 -> S07
        ("捏造的会诊单沟通引文", "已向患者及家属交代支气管镜检查必要性及风险，患方明确表示拒绝该检查。", "S07"),
        # 保护：refusal_quote 捏造原文 -> S07
        ("", "捏造的拒绝引文", "S07"),
    ],
)
async def test_z08_followup_patient_refusal_without_consultation_comm_quote_passes_and_grounds_quotes(
    comm_quote, refusal_quote, expected_state
):
    """Z08：后续病程已记沟通与患方明确拒绝时，允许 consultation_comm_quote 为空并判 S01；捏造引文仍严拦为 S07。"""
    client = _SequentialStub(
        _llm_resp(_opinion_payload("consultation_record-1", ["建议行支气管镜检查"], ["我科已执行。"])),
        _llm_resp(
            {
                "schema_version": disposition_mod.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [_action_item("建议行支气管镜检查", "我科已执行。", "generic")],
                        "therapies": [],
                        "other_actions": [],
                    }
                ],
            }
        ),
        _llm_resp(
            {
                "schema_version": disposition_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
                "items": [
                    {
                        "ref": "consultation_record-1",
                        "action_index": 1,
                        "resolution": "patient_refused",
                        "consultation_comm_quote": comm_quote,
                        "followup_ref": "followup-daily_course_record-1",
                        "refusal_quote": refusal_quote,
                    }
                ],
            }
        ),
    )
    res = await _run_consult_pipeline(
        rule_ids=(R05,),
        data={
            "consultation_record": [
                {
                    "document_id": "C-Z08",
                    "document_title": "请会诊执行记录",
                    "record_time": "2026-10-04 10:00:00",
                    "record_content": "会诊意见：建议行支气管镜检查。科室处理：我科已执行。",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "D-Z08",
                    "document_title": "日常病程记录",
                    "record_time": "2026-10-04 15:00:00",
                    "record_content": "已向患者及家属交代支气管镜检查必要性及风险，患方明确表示拒绝该检查。",
                }
            ],
        },
        llm_client=client,
        visit_id=f"WP1-Z08-{expected_state}-{bool(comm_quote)}",
    )
    assert res["visible"][R05]["business_status_code"] == expected_state


# ---------------------------------------------------------------------------
# Z11 (用户口径 B4, 03-01-04): 纯检验类建议免强求药品医嘱来源完整
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("recommendations", "expect_drug_required", "expected_executor_reason"),
    [
        (
            [
                {
                    "recommendation_ref": "consultation_record-1#r1",
                    "action_type": "test",
                    "source_quote": "建议复查血清电解质",
                    "normalized_action": "复查血清电解质",
                    "opinion_ref": "consultation_record-1",
                }
            ],
            False,
            "requirement_violated",
        ),
        (
            [
                {
                    "recommendation_ref": "consultation_record-1#r1",
                    "action_type": "medication",
                    "source_quote": "建议加用美罗培南抗感染",
                    "normalized_action": "加用美罗培南抗感染",
                    "opinion_ref": "consultation_record-1",
                }
            ],
            True,
            "candidate_scope_incomplete",
        ),
        (
            [
                {
                    "recommendation_ref": "consultation_record-1#r1",
                    "action_type": "test",
                    "source_quote": "建议复查血清电解质",
                    "normalized_action": "复查血清电解质",
                    "opinion_ref": "consultation_record-1",
                },
                {
                    "recommendation_ref": "consultation_record-1#r2",
                    "action_type": "medication",
                    "source_quote": "建议加用美罗培南抗感染",
                    "normalized_action": "加用美罗培南抗感染",
                    "opinion_ref": "consultation_record-1",
                },
            ],
            True,
            "requirement_violated",
        ),
    ],
)
async def test_z11_b4_pure_lab_test_declares_scoped_sources_without_drug_order(
    recommendations, expect_drug_required, expected_executor_reason
):
    """Z11 (B4)：纯检验建议在药品医嘱覆盖未证时不阻断核验，并声明不含 inpat_drug_order 的 scoped_required_sources；含药物或混合建议仍要求药品医嘱。"""
    consult_doc = {
        "document_id": "C-Z11",
        "document_title": "请会诊执行记录",
        "record_time": "2026-10-04 10:00:00",
        "record_content": "会诊意见：建议复查血清电解质；建议加用美罗培南抗感染。",
    }
    client = _SequentialStub(
        _llm_resp(
            {
                "episodes": [
                    {
                        "episode_ref": "consultation_record-1",
                        "member_refs": ["consultation_record-1"],
                        "application_state": "clear",
                        "opinion_state": "clear",
                        "application_refs": ["consultation_record-1"],
                        "opinion_refs": ["consultation_record-1"],
                        "confidence": "high",
                        "recommendations": recommendations,
                    }
                ],
                "non_target_refs": [],
                "unresolved_refs": [],
            }
        )
    )
    res = await _run_consult_pipeline(
        rule_ids=(R04,),
        data={"consultation_record": [consult_doc]},
        llm_client=client,
        unknown=("inpat_drug_order",),
        visit_id=f"WP1-Z11-{len(recommendations)}-{expect_drug_required}",
    )
    decision = next(d for d in res["outcome"].decisions if d.rule_id == R04)
    assert decision.reason_code == expected_executor_reason
    scoped_map = dict(res["outcome"].scoped_required_sources_by_rule)
    assert R04 in scoped_map
    scoped = scoped_map[R04]
    assert ("inpat_drug_order" in scoped) is expect_drug_required
    assert "inpat_nondrug_order" in scoped
    assert "daily_course_record" in scoped and "senior_course_record" in scoped
    if not expect_drug_required:
        assert "labtest_master" in scoped and "labtest_item_report" in scoped
    # 验证跨层查询接口可供 automatic_material_scope.py 读取
    from_registry = consult_exec.get_consultation_scoped_required_sources(
        res["snapshot"].snapshot_hash, R04
    )
    assert from_registry == scoped
