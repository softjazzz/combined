"""MEDQC-CTMRI-FIX-01 永久回归测试集（覆盖模式 A 现场无外键形态、模式 B 未来有 report.order_id 形态及方案 B 七项保护）。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from typing import Any

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_ctx
from app.services import material_review
from app.services import scoring_service
from app.services.luxian_0609 import ct_order_course_consistency as ct_consistency
from app.services.luxian_0609 import exam_finding_analysis as finding_analysis
from app.services.luxian_0609 import exam_lab_fact_extraction as fact_ext
from app.services.luxian_0609 import exam_result_record_check as result_check
from app.services.luxian_0609 import exam_trigger_absence as trigger_absence
from app.services.luxian_0609.canonical_result_finalizer import (
    luxian_0609_customer_result_contract_holds,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    SourceEvidenceQueryError,
    SourceEvidenceUnavailable,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.exam_order_linkage import resolve_exam_master_order_ids
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)

ALL_FIVE_RULES = (
    "LX0609-06-01-01",
    "LX0609-06-01-02",
    "LX0609-06-01-03",
    "LX0609-06-01-04",
    "LX0609-06-01-05",
)
ORDER_SOURCE = "inpat_nondrug_order.exam_lab_order"


class _DispatchLlmClient:
    """严格离线可控模拟客户端：按提示词协议分发对应 JSON 应答并统计调用次数。"""

    provider_code = "mock"
    model = "mock-ctmri-fix-01"

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"prompt": prompt, "kwargs": kwargs})
        content = self._handler(prompt, len(self.calls))
        if isinstance(content, Exception):
            raise content
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        return {
            "content": content,
            "usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
            "elapsed_seconds": 0.05,
        }


def _scope(*, status: str, row_count: int, coverage: str = "unknown") -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": coverage,
        "can_judge_clinical_absence": coverage == "complete",
        "row_count": row_count,
        "publication": "receipt_unverified" if coverage == "unknown" else "verified",
    }


async def _run_five_rules(
    *,
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    llm_client: Any,
    rule_ids: Sequence[str] = ALL_FIVE_RULES,
    unavailable_sources: frozenset[str] = frozenset({"exam_master"}),
    error_sources: frozenset[str] = frozenset(),
    truncated_sources: frozenset[str] = frozenset(),
    coverage: str = "unknown",
    visit_id: str = "VIS-CTMRI-01",
    evaluation_as_of_date: str = "2026-06-10",
    discharge_date: str | None = None,
) -> tuple[dict[str, dict[str, Any]], Any]:
    trigger_absence.clear_exam_trigger_absence_cache()
    all_keys = {
        ORDER_SOURCE,
        "exam_master",
        "exam_item_report",
        "inpat_registration",
        "admission_record",
        "first_course_record",
        "daily_course_record",
        "senior_course_record",
        "discharge_record",
        "rescue_record",
        "transfer_in_record",
        *rows_by_source.keys(),
    }
    scopes: dict[str, dict[str, Any]] = {}
    for key in all_keys:
        if key in unavailable_sources or key in error_sources:
            scopes[key] = _scope(status="table_missing", row_count=0, coverage=coverage)
        else:
            rows = rows_by_source.get(key, ())
            scopes[key] = _scope(
                status="available" if rows else ("empty" if coverage == "complete" else "empty_unconfirmed"),
                row_count=len(rows),
                coverage=coverage,
            )

    def _read_rows(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        if key in error_sources:
            raise SourceEvidenceQueryError(f"{key} error")
        if key in unavailable_sources:
            raise SourceEvidenceUnavailable(f"{key} unavailable")
        rows = tuple(dict(r) for r in rows_by_source.get(key, ()))
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=key in truncated_sources,
            limit_rows=200,
            material_scope=scopes.get(key),
        )

    with material_review.material_review(), snapshot_ctx.activate(
        {"automatic_material": {"protocol": auto_scope.PROTOCOL, "sources": scopes}}
    ):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=tuple(rule_ids),
            institute_id="INST-CT",
            patient_id="PAT-CT",
            visit_id=visit_id,
            source_schema="cdm",
            created_at=f"{evaluation_as_of_date}T12:00:00+08:00",
            evaluation_as_of_date=evaluation_as_of_date,
            evaluation_horizon_policy="authoritative_discharge" if discharge_date else "frozen_task_date",
            row_reader=_read_rows,
        )
        wrapper_rules = [{"rule_id": r, "rule_code": r, "name": r} for r in rule_ids]
        execution = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=tuple(rule_ids),
            decision_rule_ids=tuple(rule_ids),
            wrapper_rules=wrapper_rules,
            evidence_payload={},
            llm_client=llm_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=tuple(rule_ids),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        canonical_list = aggregate_luxian_0609_results(
            wrapper_rules=wrapper_rules,
            execution_results=list(execution.results),
            reduced_decisions=reduced,
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=execution.customer_display_facts,
            audit_context={
                "visit_id": visit_id,
                "model_name": getattr(llm_client, "model", ""),
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
        )
    by_rule = {item["rule_id"]: item for item in canonical_list}
    for item in canonical_list:
        assert luxian_0609_customer_result_contract_holds(item), item
    return by_rule, execution


def _protocol_kind(prompt: str) -> str:
    if trigger_absence.SCHEMA_VERSION in prompt:
        return "scheme_b"
    if ct_consistency.SCHEMA_VERSION in prompt:
        return "ct_01"
    if result_check.SCHEMA_VERSION in prompt:
        return "result_04"
    if finding_analysis.SCHEMA_VERSION in prompt:
        return "analysis_05"
    if fact_ext.SCHEMA_VERSION in prompt or fact_ext.MULTI_EVENT_SCHEMA_VERSION in prompt:
        return "main_fact"
    return "unknown"


# ---------------------------------------------------------------------------
# 1. 模式 A（现场无 exam_master、无 report.order_id）核心全链路测试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mode_a_single_ct_order_and_unlinked_report_all_five_rules() -> None:
    """模式 A 单检查：06-01-01 进模型合规、06-01-02 24h豁免不降级、06-01-03 报 association_failed、06-01-04 正常合规。"""
    rows = {
        "inpat_registration": ({"admission_datetime": "2026-06-01 08:00:00"},),
        ORDER_SOURCE: (
            {
                "order_id": "ORD-1",
                "order_name": "胸部CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-01 10:00:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-1",
                "exam_id": "EX-1",
                "exam_name": "胸部CT平扫",
                "modality": "CT",
                "report_time": "2026-06-01 15:00:00",
                "exam_findings": "右肺下叶见8mm实性结节影。",
                "exam_impression": "右肺下叶小结节，建议随访。",
            },
        ),
        "first_course_record": (
            {
                "document_id": "FC-1",
                "record_time": "2026-06-01 12:00:00",
                "record_content": "患者反复咳嗽1月，入院完善肺部CT检查排查病变。",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC-1",
                "record_time": "2026-06-01 18:00:00",
                "record_content": "今日肺部CT回报：右肺下叶见8mm实性结节影，考虑炎性结节可能，暂抗感染并定期复查。",
            },
        ),
        "senior_course_record": (
            {
                "document_id": "SC-1",
                "record_time": "2026-06-02 09:00:00",
                "record_content": "主任医师查房：继续目前方案观察。",
            },
        ),
    }

    def _handler(prompt: str, _idx: int) -> dict[str, Any]:
        kind = _protocol_kind(prompt)
        if kind == "ct_01":
            return {
                "schema_version": ct_consistency.SCHEMA_VERSION,
                "events": [
                    {
                        "event_position": 1,
                        "order_position": 1,
                        "record_state": "consistent_description",
                        "clause_ids": ["C2"],
                    }
                ],
                "unmatched_current_clause_ids": [],
            }
        if kind == "result_04":
            return {
                "schema_version": result_check.SCHEMA_VERSION,
                "docs": [
                    {
                        "event_position": 1,
                        "course_doc_ref": "D06-01",
                        "quote_type": "result_recorded",
                        "quote": "今日肺部CT回报：右肺下叶见8mm实性结节影，考虑炎性结节可能，暂抗感染并定期复查。",
                        "report_span": "右肺下叶见8mm实性结节影",
                    },
                    {
                        "event_position": 1,
                        "course_doc_ref": "D07-01",
                        "quote_type": "none",
                        "quote": "",
                        "report_span": "",
                    },
                ],
            }
        if kind == "analysis_05":
            return {
                "schema_version": finding_analysis.SCHEMA_VERSION,
                "events": [
                    {
                        "event_position": 1,
                        "finding_relevance": "clinically_relevant_abnormal",
                        "evidence_span": "右肺下叶见8mm实性结节影",
                    }
                ],
            }
        if kind == "main_fact":
            return {
                "schema_version": fact_ext.SCHEMA_VERSION,
                "facts": [
                    {
                        "rule_id": "LX0609-06-01-04",
                        "applicability": "applicable",
                        "semantic_state": "present",
                        "positive_state": "not_relevant",
                        "course_doc_positions": [1],
                    },
                    {
                        "rule_id": "LX0609-06-01-05",
                        "applicability": "applicable",
                        "semantic_state": "present",
                        "positive_state": "positive",
                        "course_doc_positions": [1],
                    },
                ],
            }
        raise AssertionError(f"Unexpected prompt kind={kind}")

    client = _DispatchLlmClient(_handler)
    by_rule, execution = await _run_five_rules(rows_by_source=rows, llm_client=client)

    assert by_rule["LX0609-06-01-01"]["status"] == "compliant"
    assert by_rule["LX0609-06-01-02"]["status"] == "not_applicable"
    assert by_rule["LX0609-06-01-02"]["reason_code"] == "eligibility_not_met"
    assert by_rule["LX0609-06-01-02"]["customer_display_facts"]["exempt_reason"] == "admission_window"
    assert by_rule["LX0609-06-01-03"]["status"] == "data_gap"
    assert by_rule["LX0609-06-01-03"]["reason_code"] == "association_failed"
    assert by_rule["LX0609-06-01-04"]["status"] == "compliant"
    assert by_rule["LX0609-06-01-04"]["customer_display_facts"]["event_key"] == "exam:EX-1"
    assert by_rule["LX0609-06-01-05"]["status"] == "compliant"
    assert execution.llm_call_count >= 3


@pytest.mark.asyncio
async def test_mode_a_060101_contradiction_and_unexecuted_order_protection() -> None:
    """模式 A：06-01-01 检出左右侧别/部位矛盾，且未执行医嘱病程未记载时不误判违规。"""
    rows_conflict = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-L",
                "order_name": "左膝关节MRI平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "exam_item_report": (),
        "daily_course_record": (
            {
                "document_id": "DC-L",
                "record_time": "2026-06-02 15:00:00",
                "record_content": "今日已完成右膝关节MRI检查，提示半月板损伤。",
            },
        ),
    }

    def _conflict_handler(prompt: str, _idx: int) -> dict[str, Any]:
        assert _protocol_kind(prompt) == "ct_01"
        return {
            "schema_version": ct_consistency.SCHEMA_VERSION,
            "events": [
                {
                    "event_position": 1,
                    "order_position": 1,
                    "record_state": "contradictory_description",
                    "clause_ids": ["C1"],
                }
            ],
            "unmatched_current_clause_ids": [],
        }

    res_conflict, _ = await _run_five_rules(
        rows_by_source=rows_conflict,
        llm_client=_DispatchLlmClient(_conflict_handler),
        rule_ids=("LX0609-06-01-01",),
    )
    assert res_conflict["LX0609-06-01-01"]["status"] == "non_compliant"

    # 未执行医嘱（0报告）且病程未提及 -> 保持 data_gap(linkage_unresolved)，严禁误判违规或归口04
    def _absent_handler(prompt: str, _idx: int) -> dict[str, Any]:
        assert _protocol_kind(prompt) == "ct_01"
        return {
            "schema_version": ct_consistency.SCHEMA_VERSION,
            "events": [
                {
                    "event_position": 1,
                    "order_position": 1,
                    "record_state": "absent",
                    "clause_ids": [],
                }
            ],
            "unmatched_current_clause_ids": [],
        }

    rows_unexec = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-U1",
                "order_name": "头颅CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "exam_item_report": (),
        "daily_course_record": (
            {
                "document_id": "DC-U",
                "record_time": "2026-06-02 15:00:00",
                "record_content": "患者一般情况可，生命体征平稳，继续对症支持治疗。",
            },
        ),
    }
    res_unexec, _ = await _run_five_rules(
        rows_by_source=rows_unexec,
        llm_client=_DispatchLlmClient(_absent_handler),
        rule_ids=("LX0609-06-01-01", "LX0609-06-01-03", "LX0609-06-01-04"),
    )
    assert res_unexec["LX0609-06-01-01"]["status"] == "data_gap"
    assert res_unexec["LX0609-06-01-01"]["reason_code"] == "linkage_unresolved"
    assert res_unexec["LX0609-06-01-03"]["status"] == "data_gap"
    assert res_unexec["LX0609-06-01-04"]["status"] == "data_gap"


@pytest.mark.asyncio
async def test_mode_a_060102_prescribed_anchor_and_missing_prescribed_time_guard() -> None:
    """06-01-02 严格锚定 prescribed_datetime：超 24h 进模型核对，缺 prescribed_datetime 严禁回退 report_time。"""
    rows_after_24h = {
        "inpat_registration": ({"admission_datetime": "2026-06-01 08:00:00"},),
        ORDER_SOURCE: (
            {
                "order_id": "ORD-A1",
                "order_name": "上腹部CT增强",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-04 10:00:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-A1",
                "exam_id": "EX-A1",
                "exam_name": "上腹部CT增强",
                "modality": "CT",
                "report_time": "2026-06-04 16:00:00",
                "exam_impression": "肝右叶占位待查。",
            },
        ),
        "first_course_record": (
            {
                "document_id": "FC-A1",
                "record_time": "2026-06-01 11:00:00",
                "record_content": "右上腹隐痛待查，后续视病情拟行上腹部CT增强明确肝占位性质。",
            },
        ),
    }

    def _ok_02_handler(prompt: str, _idx: int) -> dict[str, Any]:
        assert _protocol_kind(prompt) == "main_fact"
        return {
            "schema_version": fact_ext.SCHEMA_VERSION,
            "facts": [
                {
                    "rule_id": "LX0609-06-01-02",
                    "applicability": "applicable",
                    "semantic_state": "present",
                    "positive_state": "not_relevant",
                    "course_doc_positions": [1],
                }
            ],
        }

    res_ok, _ = await _run_five_rules(
        rows_by_source=rows_after_24h,
        llm_client=_DispatchLlmClient(_ok_02_handler),
        rule_ids=("LX0609-06-01-02",),
    )
    assert res_ok["LX0609-06-01-02"]["status"] == "compliant"
    assert res_ok["LX0609-06-01-02"]["customer_display_facts"]["order_time"] == "2026-06-04 10:00:00"

    # 缺 prescribed_datetime（仅有 carried_datetime 与 report_time）-> 必须报 required_field_missing
    rows_missing_pt = {
        **rows_after_24h,
        ORDER_SOURCE: (
            {
                "order_id": "ORD-NO-PT",
                "order_name": "上腹部CT增强",
                "order_status": "执行",
                "carried_datetime": "2026-06-04 12:00:00",
            },
        ),
    }
    res_miss, _ = await _run_five_rules(
        rows_by_source=rows_missing_pt,
        llm_client=_DispatchLlmClient(_ok_02_handler),
        rule_ids=("LX0609-06-01-02",),
    )
    assert res_miss["LX0609-06-01-02"]["status"] == "data_gap"
    assert res_miss["LX0609-06-01-02"]["reason_code"] == "required_field_missing"


@pytest.mark.asyncio
async def test_mode_a_060104_060105_incomplete_scope_and_submit_only_never_flip_to_non_compliant() -> None:
    """关键红线：coverage=unknown 或仅有 submit_time 时，06-01-04/05 保留 candidate_scope_incomplete，绝不批量转违规。"""
    rows = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-S1",
                "order_name": "头颅MRI平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-S1",
                "exam_id": "EX-S1",
                "exam_name": "头颅MRI平扫",
                "modality": "MRI",
                "report_time": "2026-06-02 14:00:00",
                "exam_findings": "左侧基底节区急性腔隙性脑梗死。",
                "exam_impression": "左侧基底节区新发脑梗死。",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC-S1",
                "submit_datetime": "2026-06-02 18:00:00",
                "record_content": "患者诉头晕较前缓解，今日继续活血改善循环治疗。",
            },
        ),
    }

    def _none_handler(prompt: str, _idx: int) -> dict[str, Any]:
        kind = _protocol_kind(prompt)
        if kind == "result_04":
            return {
                "schema_version": result_check.SCHEMA_VERSION,
                "docs": [
                    {
                        "event_position": 1,
                        "course_doc_ref": "D06-01",
                        "quote_type": "none",
                        "quote": "",
                        "report_span": "",
                    }
                ],
            }
        if kind == "analysis_05":
            return {
                "schema_version": finding_analysis.SCHEMA_VERSION,
                "events": [
                    {
                        "event_position": 1,
                        "finding_relevance": "clinically_relevant_abnormal",
                        "evidence_span": "左侧基底节区急性腔隙性脑梗死",
                    }
                ],
            }
        if kind == "main_fact":
            return {
                "schema_version": fact_ext.SCHEMA_VERSION,
                "facts": [
                    {
                        "rule_id": "LX0609-06-01-04",
                        "applicability": "applicable",
                        "semantic_state": "absent",
                        "positive_state": "not_relevant",
                        "course_doc_positions": [],
                    },
                    {
                        "rule_id": "LX0609-06-01-05",
                        "applicability": "applicable",
                        "semantic_state": "absent",
                        "positive_state": "positive",
                        "course_doc_positions": [],
                    },
                ],
            }
        raise AssertionError(f"Unexpected prompt kind={kind}")

    by_rule, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=_DispatchLlmClient(_none_handler),
        rule_ids=("LX0609-06-01-04", "LX0609-06-01-05"),
        coverage="unknown",
    )
    assert by_rule["LX0609-06-01-04"]["status"] == "data_gap"
    assert by_rule["LX0609-06-01-04"]["reason_code"] != "association_failed"
    assert by_rule["LX0609-06-01-05"]["status"] == "data_gap"


@pytest.mark.asyncio
async def test_060104_060105_same_event_dedup_and_linked_primary_defect_not_downgraded() -> None:
    """完整病程覆盖下结果未记录：04 判 non_compliant，05 判 not_applicable(linked_primary_defect) 不被降级；评分同事件防重激活且不合并01/异事件。"""
    rows = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-D1",
                "order_name": "头颅CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-D1",
                "exam_id": "EX-D1",
                "exam_name": "头颅CT平扫",
                "modality": "CT",
                "report_time": "2026-06-02 14:00:00",
                "exam_findings": "右侧额叶低密度灶。",
                "exam_impression": "右侧额叶脑梗死可能。",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC-D1",
                "record_time": "2026-06-03 18:00:00",
                "record_content": "患者生命体征平稳，一般情况可，继续原治疗方案。",
            },
        ),
    }

    def _absent_handler(prompt: str, _idx: int) -> dict[str, Any]:
        kind = _protocol_kind(prompt)
        if kind == "result_04":
            return {
                "schema_version": result_check.SCHEMA_VERSION,
                "docs": [
                    {
                        "event_position": 1,
                        "course_doc_ref": "D06-01",
                        "quote_type": "none",
                        "quote": "",
                        "report_span": "",
                    }
                ],
            }
        if kind == "analysis_05":
            return {
                "schema_version": finding_analysis.SCHEMA_VERSION,
                "events": [
                    {
                        "event_position": 1,
                        "finding_relevance": "clinically_relevant_abnormal",
                        "evidence_span": "右侧额叶低密度灶",
                    }
                ],
            }
        if kind == "main_fact":
            return {
                "schema_version": fact_ext.SCHEMA_VERSION,
                "facts": [
                    {
                        "rule_id": "LX0609-06-01-04",
                        "applicability": "applicable",
                        "semantic_state": "absent",
                        "positive_state": "not_relevant",
                        "course_doc_positions": [],
                    },
                    {
                        "rule_id": "LX0609-06-01-05",
                        "applicability": "applicable",
                        "semantic_state": "absent",
                        "positive_state": "positive",
                        "course_doc_positions": [],
                    },
                ],
            }
        raise AssertionError(f"Unexpected prompt kind={kind}")

    by_rule, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=_DispatchLlmClient(_absent_handler),
        rule_ids=("LX0609-06-01-04", "LX0609-06-01-05"),
        coverage="complete",
    )
    assert by_rule["LX0609-06-01-04"]["status"] == "non_compliant"
    assert by_rule["LX0609-06-01-04"]["customer_display_facts"]["event_key"] == "exam:EX-D1"
    assert by_rule["LX0609-06-01-05"]["status"] == "not_applicable"
    assert by_rule["LX0609-06-01-05"]["customer_display_facts"]["linked_primary_rule_id"] == "LX0609-06-01-04"
    assert by_rule["LX0609-06-01-05"]["customer_display_facts"]["is_deduction_counted"] is False
    assert by_rule["LX0609-06-01-05"]["customer_display_facts"]["event_key"] == "exam:EX-D1"

    # 验证 scoring_service 同事件防重：同 exam_id 仅 05 被 04 免重复扣分；异 exam_id 或 01 vs 04 不合并
    same_event_items = [
        {"rule_id": "LX0609-06-01-04", "is_confirmed_issue": True, "status": "non_compliant", "deduct_score": 2, "customer_display_facts": {"event_key": "exam:EX-D1"}},
        {"rule_id": "LX0609-06-01-05", "is_confirmed_issue": True, "status": "non_compliant", "deduct_score": 2, "customer_display_facts": {"event_key": "exam:EX-D1"}},
        {"rule_id": "LX0609-06-01-01", "is_confirmed_issue": True, "status": "non_compliant", "deduct_score": 2, "customer_display_facts": {"event_key": "exam:EX-D1"}},
    ]
    suppressed = scoring_service.resolve_cross_rule_deduplication(same_event_items)
    assert set(suppressed) == {"LX0609-06-01-05"}
    assert suppressed["LX0609-06-01-05"]["linked_primary_rule_id"] == "LX0609-06-01-04"

    diff_event_items = [
        {"rule_id": "LX0609-06-01-04", "is_confirmed_issue": True, "status": "non_compliant", "deduct_score": 2, "customer_display_facts": {"event_key": "exam:EX-D1"}},
        {"rule_id": "LX0609-06-01-05", "is_confirmed_issue": True, "status": "non_compliant", "deduct_score": 2, "customer_display_facts": {"event_key": "exam:EX-D2"}},
    ]
    assert scoring_service.resolve_cross_rule_deduplication(diff_event_items) == {}


@pytest.mark.asyncio
async def test_post_discharge_report_survives_guard_as_not_applicable() -> None:
    """出院后才出具的报告：06-01-04/05 应保留 not_applicable(post_discharge_report)，不再被护栏降级。"""
    rows = {
        "inpat_registration": (
            {"admission_datetime": "2026-06-01 08:00:00", "discharge_datetime": "2026-06-03 10:00:00"},
        ),
        "inpat_registration.discharge_horizon": (
            {"discharge_datetime": "2026-06-03 10:00:00"},
        ),
        ORDER_SOURCE: (
            {
                "order_id": "ORD-PD1",
                "order_name": "胸部CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 10:00:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-PD1",
                "exam_id": "EX-PD1",
                "order_id": "ORD-PD1",
                "exam_name": "胸部CT平扫",
                "modality": "CT",
                "report_time": "2026-06-04 14:00:00",
                "exam_impression": "双肺未见明显异常。",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC-PD1",
                "record_time": "2026-06-02 15:00:00",
                "record_content": "已行胸部CT平扫，报告待回。",
            },
        ),
    }
    by_rule, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=_DispatchLlmClient(lambda _p, _i: {}),
        rule_ids=("LX0609-06-01-04",),
        discharge_date="2026-06-03",
    )
    assert by_rule["LX0609-06-01-04"]["status"] == "not_applicable"
    assert by_rule["LX0609-06-01-04"]["reason_code"] == "eligibility_not_met"


# ---------------------------------------------------------------------------
# 2. 模式 B（未来补齐 report.order_id，含单值与 O1+O2 复合医嘱号，无 exam_master）
# ---------------------------------------------------------------------------


def test_exam_order_linkage_supports_report_order_id_without_exam_id() -> None:
    """exam_order_linkage 支持缺 exam_id 但带合法同次就诊单值/复合 order_id 的报告行，且拒绝跨住院号。"""
    assert resolve_exam_master_order_ids(
        {"order_id": "V1||1+V1||2"}, known_order_ids=("V1||1", "V1||2")
    ) == ("V1||1", "V1||2")
    assert resolve_exam_master_order_ids(
        {"order_id": "V1||1"}, known_order_ids=("V1||1", "V1||2")
    ) == ("V1||1",)
    # 跨住院号混拼必须拒绝
    assert resolve_exam_master_order_ids(
        {"order_id": "V1||1+V2||2"}, known_order_ids=("V1||1", "V2||2")
    ) == ()


@pytest.mark.asyncio
async def test_mode_b_composite_report_order_id_passes_060103_and_rejects_partial_cover() -> None:
    """模式 B：复合 order_id 覆盖全部有效医嘱（含撤销医嘱豁免）-> 06-01-03 合规；漏覆盖一条有效医嘱 -> 仍待核。"""
    rows_full = {
        ORDER_SOURCE: (
            {
                "order_id": "V9||1",
                "order_name": "胸部CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
            {
                "order_id": "V9||2",
                "order_name": "上腹部CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
            {
                "order_id": "V9||3",
                "order_name": "头颅CT平扫",
                "order_status": "撤销",
                "canceled_datetime": "2026-06-02 09:10:00",
                "prescribed_datetime": "2026-06-02 09:05:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-B1",
                "exam_id": "EX-B1",
                "order_id": "V9||1+V9||2",
                "exam_name": "胸部+上腹部CT平扫",
                "modality": "CT",
                "report_time": "2026-06-02 15:00:00",
                "exam_impression": "双肺及上腹部未见明显异常。",
            },
        ),
    }
    res_full, _ = await _run_five_rules(
        rows_by_source=rows_full,
        llm_client=_DispatchLlmClient(lambda _p, _i: {}),
        rule_ids=("LX0609-06-01-03",),
    )
    assert res_full["LX0609-06-01-03"]["status"] == "compliant"

    # 若新增一条未关联有效医嘱 V9||4 -> 严禁放行合规
    rows_partial = {
        **rows_full,
        ORDER_SOURCE: (
            *rows_full[ORDER_SOURCE],
            {
                "order_id": "V9||4",
                "order_name": "盆腔CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 10:00:00",
            },
        ),
    }
    res_partial, _ = await _run_five_rules(
        rows_by_source=rows_partial,
        llm_client=_DispatchLlmClient(lambda _p, _i: {}),
        rule_ids=("LX0609-06-01-03",),
    )
    assert res_partial["LX0609-06-01-03"]["status"] == "data_gap"
    assert res_partial["LX0609-06-01-03"]["reason_code"] == "association_failed"


# ---------------------------------------------------------------------------
# 3. 方案 B 无检查正向 LLM 排除及全部 7 项保护反例
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheme_b_positive_exclusion_shared_one_call_across_five_rules() -> None:
    """方案 B 正向排除：0 医嘱 0 报告 + 完整住院诊疗经过正向证实未行 CT/MRI -> 5 条规则全判不适用，且仅调用 1 次 LLM。"""
    quote = "入院后完善血常规、肝肾功能、心电图及腹部彩超检查，未行CT及MRI检查，予抗感染护胃治疗好转出院。"
    rows = {
        ORDER_SOURCE: (
            {"order_id": "US-1", "order_name": "腹部彩色多普勒超声", "order_status": "执行"},
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-US",
                "exam_id": "EX-US",
                "modality": "US",
                "exam_name": "腹部彩色多普勒超声",
                "report_time": "2026-06-02 11:00:00",
                "exam_impression": "肝胆胰脾未见明显异常。",
            },
        ),
        "admission_record": (
            {
                "document_id": "ADM-1",
                "record_content": "既往外院3个月前行胸部CT示陈旧性病变。本次因急性胃肠炎入院。",
            },
        ),
        "discharge_record": (
            {
                "document_id": "DIS-1",
                "treatment_course": quote,
            },
        ),
    }

    def _scheme_b_ok(prompt: str, _idx: int) -> dict[str, Any]:
        assert _protocol_kind(prompt) == "scheme_b"
        return {
            "schema_version": trigger_absence.SCHEMA_VERSION,
            "visit_ctmri_status": "confirmed_no_ctmri_performed",
            "positive_evidence_doc_id": "N1",
            "positive_evidence_quote": quote,
            "ctmri_mentions": [
                {
                    "doc_id": "N2",
                    "quote": "既往外院3个月前行胸部CT示陈旧性病变",
                    "classification": "prior_or_external",
                }
            ],
        }

    client = _DispatchLlmClient(_scheme_b_ok)
    by_rule, execution = await _run_five_rules(
        rows_by_source=rows,
        llm_client=client,
        visit_id="VIS-SCHEME-B-OK",
    )
    for rid in ALL_FIVE_RULES:
        assert by_rule[rid]["status"] == "not_applicable", (rid, by_rule[rid])
        assert by_rule[rid]["reason_code"] == "trigger_absent_complete"
        assert by_rule[rid]["applicability_receipt"]["affirmative_applicability"] is True
    # 5 条规则同冻结快照共享缓存，仅 1 次真实 LLM 调用
    assert len(client.calls) == 1
    assert execution.llm_call_count == 1


@pytest.mark.asyncio
async def test_scheme_b_veto_on_late_data_text_clue_and_admission_only_silence() -> None:
    """方案 B 关键安全反例：
    1) 表空但病历正文出现本次 CT 线索（模拟迟到数据/遗漏同步风险，不硬编码病例号）-> 必须否决并保留待核；
    2) 仅有入院记录/首次病程（无住院中后期病程或出院记录）-> 确定性拒判不适用（0 次模型调用）。
    """
    # 反例 A：迟到数据 / 隐藏正文 CT 线索
    rows_late_clue = {
        ORDER_SOURCE: (),
        "exam_item_report": (),
        "discharge_record": (
            {
                "document_id": "DIS-LATE",
                "treatment_course": "入院后完善头颅CT提示左侧基底节区腔隙性梗死，予阿司匹林抗血小板治疗。",
            },
        ),
    }

    def _veto_handler(prompt: str, _idx: int) -> dict[str, Any]:
        assert _protocol_kind(prompt) == "scheme_b"
        return {
            "schema_version": trigger_absence.SCHEMA_VERSION,
            "visit_ctmri_status": "ctmri_performed_or_ordered_current_visit",
            "positive_evidence_doc_id": "",
            "positive_evidence_quote": "",
            "ctmri_mentions": [
                {
                    "doc_id": "N1",
                    "quote": "入院后完善头颅CT提示左侧基底节区腔隙性梗死",
                    "classification": "current_visit_performed",
                }
            ],
        }

    client_veto = _DispatchLlmClient(_veto_handler)
    res_veto, _ = await _run_five_rules(
        rows_by_source=rows_late_clue,
        llm_client=client_veto,
        visit_id="VIS-LATE-CLUE",
    )
    for rid in ALL_FIVE_RULES:
        assert res_veto[rid]["status"] == "data_gap", (rid, res_veto[rid])
    assert len(client_veto.calls) == 1

    # 反例 B：仅有入院记录与首次病程（缺出院/日常/上级查房）-> 0 次模型调用，全部保留 data_gap
    rows_adm_only = {
        ORDER_SOURCE: (),
        "exam_item_report": (),
        "admission_record": ({"document_id": "ADM-ONLY", "record_content": "因发热3天入院。"},),
        "first_course_record": ({"document_id": "FC-ONLY", "record_content": "入院8小时首次病程：暂予退热观察。"},),
    }
    client_zero = _DispatchLlmClient(lambda _p, _i: (_ for _ in ()).throw(AssertionError("不应调用模型")))
    res_adm, _ = await _run_five_rules(
        rows_by_source=rows_adm_only,
        llm_client=client_zero,
        visit_id="VIS-ADM-ONLY",
    )
    for rid in ALL_FIVE_RULES:
        assert res_adm[rid]["status"] == "data_gap", (rid, res_adm[rid])
    assert len(client_zero.calls) == 0


@pytest.mark.asyncio
async def test_scheme_b_cancelled_order_does_not_auto_prove_and_ungrounded_quote_fails_closed() -> None:
    """方案 B：1) 撤销单条医嘱不自动证明无其他 CT；2) 编造引文/模型故障/来源截断一律 fail-closed 且不缓存失败。"""
    rows_cancelled = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-C1",
                "order_name": "胸部CT平扫",
                "order_status": "撤销",
                "canceled_datetime": "2026-06-02 09:05:00",
            },
        ),
        "exam_item_report": (),
        "discharge_record": (
            {
                "document_id": "DIS-C1",
                "treatment_course": "原拟行胸部CT后因患者好转取消，住院期间仅行血常规及抗感染治疗后出院。",
            },
        ),
    }

    # 编造引文 -> Python 逐字核验拒绝，fail-closed，且不缓存失败
    client_fake_quote = _DispatchLlmClient(
        lambda _p, _i: {
            "schema_version": trigger_absence.SCHEMA_VERSION,
            "visit_ctmri_status": "confirmed_no_ctmri_performed",
            "positive_evidence_doc_id": "N1",
            "positive_evidence_quote": "这是一段正文里根本不存在的编造引文内容",
            "ctmri_mentions": [],
        }
    )
    res_fake, _ = await _run_five_rules(
        rows_by_source=rows_cancelled,
        llm_client=client_fake_quote,
        rule_ids=("LX0609-06-01-03", "LX0609-06-01-04"),
        visit_id="VIS-FAKE-QUOTE",
    )
    assert res_fake["LX0609-06-01-03"]["status"] == "data_gap"
    assert res_fake["LX0609-06-01-04"]["status"] == "data_gap"
    # 失败结果不得缓存：两条规则各自未命中错误缓存
    assert len(client_fake_quote.calls) == 2

    # 正确引文 + cancelled_ctmri_orders 上下文入模 -> 确认无检查放行
    client_real_quote = _DispatchLlmClient(
        lambda prompt, _i: (
            assert_cancelled_in_prompt(prompt),
            {
                "schema_version": trigger_absence.SCHEMA_VERSION,
                "visit_ctmri_status": "confirmed_no_ctmri_performed",
                "positive_evidence_doc_id": "N1",
                "positive_evidence_quote": "原拟行胸部CT后因患者好转取消，住院期间仅行血常规及抗感染治疗后出院。",
                "ctmri_mentions": [
                    {
                        "doc_id": "N1",
                        "quote": "原拟行胸部CT后因患者好转取消",
                        "classification": "cancelled_or_refused",
                    }
                ],
            },
        )[1]
    )
    res_ok, _ = await _run_five_rules(
        rows_by_source=rows_cancelled,
        llm_client=client_real_quote,
        rule_ids=("LX0609-06-01-03", "LX0609-06-01-04"),
        visit_id="VIS-CANCELLED-OK",
    )
    assert res_ok["LX0609-06-01-03"]["status"] == "not_applicable"
    assert res_ok["LX0609-06-01-04"]["status"] == "not_applicable"
    assert len(client_real_quote.calls) == 1

    # 来源截断（discharge_record 截断）-> 严格 fail-closed，0 次模型调用
    res_trunc, _ = await _run_five_rules(
        rows_by_source=rows_cancelled,
        llm_client=_DispatchLlmClient(lambda _p, _i: (_ for _ in ()).throw(AssertionError("截断不应调用模型"))),
        rule_ids=("LX0609-06-01-03", "LX0609-06-01-04"),
        truncated_sources=frozenset({"discharge_record"}),
        visit_id="VIS-TRUNC",
    )
    assert res_trunc["LX0609-06-01-03"]["status"] == "data_gap"
    assert res_trunc["LX0609-06-01-04"]["status"] == "data_gap"


def assert_cancelled_in_prompt(prompt: str) -> None:
    assert "cancelled_ctmri_orders" in prompt and "胸部CT平扫" in prompt


@pytest.mark.asyncio
async def test_scheme_b_long_narrative_100pct_controlled_chunking_catches_tail_ct_clue() -> None:
    """长正文超过单批阈值时受控分段 100% 覆盖，绝不静默截断尾部真实 CT 线索。"""
    head_quote = "入院后予心电监护及营养支持治疗，常规生化复查平稳。"
    tail_clue = "出院前一日复查胸部CT提示右下肺炎症吸收好转。"
    long_text = head_quote + ("每日查房患者一般情况可，无明显胸闷气促。" * 1050) + tail_clue
    assert len(long_text) > 19000

    rows = {
        ORDER_SOURCE: (),
        "exam_item_report": (),
        "discharge_record": ({"document_id": "DIS-LONG", "treatment_course": long_text},),
    }

    def _chunk_handler(prompt: str, call_idx: int) -> dict[str, Any]:
        assert _protocol_kind(prompt) == "scheme_b"
        if tail_clue in prompt:
            return {
                "schema_version": trigger_absence.SCHEMA_VERSION,
                "visit_ctmri_status": "ctmri_performed_or_ordered_current_visit",
                "positive_evidence_doc_id": "",
                "positive_evidence_quote": "",
                "ctmri_mentions": [
                    {
                        "doc_id": "N1",
                        "quote": tail_clue,
                        "classification": "current_visit_performed",
                    }
                ],
            }
        return {
            "schema_version": trigger_absence.SCHEMA_VERSION,
            "visit_ctmri_status": "confirmed_no_ctmri_performed",
            "positive_evidence_doc_id": "N1",
            "positive_evidence_quote": head_quote,
            "ctmri_mentions": [],
        }

    client = _DispatchLlmClient(_chunk_handler)
    res, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=client,
        rule_ids=("LX0609-06-01-03", "LX0609-06-01-04"),
        visit_id="VIS-LONG-TAIL",
    )
    assert len(client.calls) >= 2
    assert res["LX0609-06-01-03"]["status"] == "data_gap"
    assert res["LX0609-06-01-04"]["status"] == "data_gap"


@pytest.mark.asyncio
async def test_mode_a_multi_report_distinct_sites_060104_passes_without_false_association_failed() -> None:
    """模式 A 多份不同部位报告：06-01-04 分别核对两份报告，不因 CDM course_scope_complete=False 错杀为 association_failed。"""
    rows = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-M1",
                "order_name": "胸部CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
            {
                "order_id": "ORD-M2",
                "order_name": "头颅MRI平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:05:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-M1",
                "exam_id": "EX-M1",
                "exam_name": "胸部CT平扫",
                "modality": "CT",
                "report_time": "2026-06-02 14:00:00",
                "exam_findings": "双肺下叶见斑片状磨玻璃影。",
                "exam_impression": "双肺下叶炎症。",
            },
            {
                "document_id": "RPT-M2",
                "exam_id": "EX-M2",
                "exam_name": "头颅MRI平扫",
                "modality": "MRI",
                "report_time": "2026-06-02 15:00:00",
                "exam_findings": "脑白质见散在点状高信号。",
                "exam_impression": "脑白质轻度脱髓鞘改变。",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC-M1",
                "record_time": "2026-06-02 18:00:00",
                "record_content": "今日胸部CT回报：双肺下叶见斑片状磨玻璃影，考虑肺炎；头颅MRI回报：脑白质轻度脱髓鞘改变。",
            },
        ),
    }

    def _multi_handler(prompt: str, _idx: int) -> dict[str, Any]:
        kind = _protocol_kind(prompt)
        if kind == "result_04":
            return {
                "schema_version": result_check.SCHEMA_VERSION,
                "docs": [
                    {
                        "event_position": 1,
                        "course_doc_ref": "D06-01",
                        "quote_type": "result_recorded",
                        "quote": "今日胸部CT回报：双肺下叶见斑片状磨玻璃影，考虑肺炎",
                        "report_span": "双肺下叶见斑片状磨玻璃影",
                    },
                    {
                        "event_position": 2,
                        "course_doc_ref": "D06-01",
                        "quote_type": "result_recorded",
                        "quote": "头颅MRI回报：脑白质轻度脱髓鞘改变。",
                        "report_span": "脑白质轻度脱髓鞘改变",
                    },
                ],
            }
        if kind == "main_fact":
            return {
                "schema_version": fact_ext.MULTI_EVENT_SCHEMA_VERSION,
                "facts": [
                    {
                        "rule_id": "LX0609-06-01-04",
                        "event_position": 1,
                        "applicability": "applicable",
                        "semantic_state": "present",
                        "positive_state": "not_relevant",
                        "course_doc_positions": [1],
                    },
                    {
                        "rule_id": "LX0609-06-01-04",
                        "event_position": 2,
                        "applicability": "applicable",
                        "semantic_state": "present",
                        "positive_state": "not_relevant",
                        "course_doc_positions": [1],
                    },
                ],
            }
        raise AssertionError(f"Unexpected prompt kind={kind}")

    by_rule, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=_DispatchLlmClient(_multi_handler),
        rule_ids=("LX0609-06-01-04",),
        coverage="unknown",
    )
    assert by_rule["LX0609-06-01-04"]["status"] == "compliant"


@pytest.mark.asyncio
async def test_scheme_b_fail_closed_when_exam_master_error_or_llm_unavailable() -> None:
    """方案 B 强制保护：exam_master 查询报错或模型不可用时一律 fail-closed，绝不放行不适用。"""
    rows = {
        ORDER_SOURCE: (),
        "exam_item_report": (),
        "discharge_record": (
            {
                "document_id": "DIS-ERR",
                "treatment_course": "住院期间行血常规及抗感染治疗，未行CT/MRI检查，好转出院。",
            },
        ),
    }

    # 1) exam_master 查询错误 -> 0 次模型调用，06-01-03 必须 technical_error，其余不放行 not_applicable
    res_err, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=_DispatchLlmClient(lambda _p, _i: (_ for _ in ()).throw(AssertionError("error 时不应调用方案 B"))),
        rule_ids=("LX0609-06-01-03", "LX0609-06-01-04"),
        unavailable_sources=frozenset(),
        error_sources=frozenset({"exam_master"}),
        visit_id="VIS-MASTER-ERR",
    )
    assert res_err["LX0609-06-01-03"]["status"] == "technical_error"
    assert res_err["LX0609-06-01-04"]["status"] == "technical_error"

    # 2) llm_client=None -> fail-closed 保留 data_gap
    res_no_llm, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=None,
        rule_ids=("LX0609-06-01-03", "LX0609-06-01-04"),
        visit_id="VIS-NO-LLM",
    )
    assert res_no_llm["LX0609-06-01-03"]["status"] == "data_gap"
    assert res_no_llm["LX0609-06-01-04"]["status"] == "data_gap"


@pytest.mark.asyncio
async def test_mode_a_060101_medical_phrasing_equivalence_compliant() -> None:
    """模式 A：医嘱“头颅CT平扫”与病程“颅脑CT平扫”属正常医学语义等价表述，06-01-01 应判合规。"""
    rows = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-EQ1",
                "order_name": "头颅CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-EQ1",
                "exam_id": "EX-EQ1",
                "exam_name": "头颅CT平扫",
                "modality": "CT",
                "report_time": "2026-06-02 12:00:00",
                "exam_impression": "颅脑CT平扫未见急性出血。",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC-EQ1",
                "record_time": "2026-06-02 15:00:00",
                "record_content": "今日已完成颅脑CT平扫，未见急性颅内出血，继续观察。",
            },
        ),
    }

    def _eq_handler(prompt: str, _idx: int) -> dict[str, Any]:
        assert _protocol_kind(prompt) == "ct_01"
        assert "unlinked_reference_reports" in prompt
        return {
            "schema_version": ct_consistency.SCHEMA_VERSION,
            "events": [
                {
                    "event_position": 1,
                    "order_position": 1,
                    "record_state": "consistent_description",
                    "clause_ids": ["C1"],
                }
            ],
            "unmatched_current_clause_ids": [],
        }

    res, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=_DispatchLlmClient(_eq_handler),
        rule_ids=("LX0609-06-01-01",),
        visit_id="VIS-EQ1",
    )
    assert res["LX0609-06-01-01"]["status"] == "compliant"


@pytest.mark.asyncio
async def test_mode_a_060101_postponed_due_to_clinical_risk_never_flagged_non_compliant() -> None:
    """模式 A：医嘱已开但病程写明因病情风险暂不行检查 -> 提示词明示判 absent，程序保留 linkage_unresolved 不误判违规。"""
    rows = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-POSTPONE",
                "order_name": "胸部螺旋CT平扫",
                "order_status": "新开",
                "prescribed_datetime": "2026-08-02 09:04:17",
            },
        ),
        "exam_item_report": (),
        "senior_course_record": (
            {
                "document_id": "SC-P1",
                "record_time": "2026-08-02 10:07:55",
                "record_content": "今日拟外出完善胸部CT评估肺部情况，但患者气道峰压高、外出检查风险高，故暂不行胸部CT。",
            },
        ),
    }

    def _postpone_handler(prompt: str, _idx: int) -> dict[str, Any]:
        assert _protocol_kind(prompt) == "ct_01"
        assert "暂不行" in prompt and "严禁判为 contradictory_description" in prompt
        return {
            "schema_version": ct_consistency.SCHEMA_VERSION,
            "events": [
                {
                    "event_position": 1,
                    "order_position": 1,
                    "record_state": "absent",
                    "clause_ids": [],
                }
            ],
            "unmatched_current_clause_ids": [],
        }

    res, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=_DispatchLlmClient(_postpone_handler),
        rule_ids=("LX0609-06-01-01",),
        visit_id="VIS-POSTPONE",
    )
    assert res["LX0609-06-01-01"]["status"] == "data_gap"
    assert res["LX0609-06-01-01"]["reason_code"] == "linkage_unresolved"


# ---------------------------------------------------------------------------
# 4. MEDQC-CTMRI-FIX-01-R2：医嘱撤销与报告作废确定性状态保护专项永久回归
# ---------------------------------------------------------------------------


def _r2_scheme_b_base_rows() -> tuple[str, dict[str, tuple[dict[str, Any], ...]]]:
    quote = "入院后完善血常规、肝肾功能、心电图及腹部彩超检查，未行CT及MRI检查，予抗感染护胃治疗好转出院。"
    rows: dict[str, tuple[dict[str, Any], ...]] = {
        ORDER_SOURCE: (
            {"order_id": "US-1", "order_name": "腹部彩色多普勒超声", "order_status": "执行"},
        ),
        "exam_item_report": (
            {
                "document_id": "RPT-US",
                "exam_id": "EX-US",
                "modality": "US",
                "exam_name": "腹部彩色多普勒超声",
                "report_time": "2026-06-02 11:00:00",
                "exam_impression": "肝胆胰脾未见明显异常。",
            },
        ),
        "admission_record": (
            {
                "document_id": "ADM-1",
                "record_content": "既往外院3个月前行胸部CT示陈旧性病变。本次因急性胃肠炎入院。",
            },
        ),
        "discharge_record": (
            {
                "document_id": "DIS-1",
                "treatment_course": quote,
            },
        ),
    }
    return quote, rows


def _r2_scheme_b_positive_handler(quote: str):
    def _handler(prompt: str, _idx: int) -> dict[str, Any]:
        kind = _protocol_kind(prompt)
        if kind == "scheme_b":
            return {
                "schema_version": trigger_absence.SCHEMA_VERSION,
                "visit_ctmri_status": "confirmed_no_ctmri_performed",
                "positive_evidence_doc_id": "N1",
                "positive_evidence_quote": quote,
                "ctmri_mentions": [
                    {
                        "doc_id": "N2",
                        "quote": "既往外院3个月前行胸部CT示陈旧性病变",
                        "classification": "prior_or_external",
                    }
                ],
            }
        if kind == "rel_05":
            return {
                "schema_version": finding_analysis.RELEVANCE_SCHEMA_VERSION,
                "events": [{"event_position": 1, "relevance": "positive"}],
            }
        return {
            "schema_version": fact_ext.SCHEMA_VERSION,
            "items": [
                {
                    "rule_id": "LX0609-06-01-05",
                    "event_position": 1,
                    "applicability": "applicable",
                    "semantic_state": "absent",
                    "positive_state": "positive",
                    "course_doc_positions": [],
                }
            ],
        }

    return _handler


@pytest.mark.parametrize(
    ("row", "expected_class", "expected_cancelled"),
    [
        ({"order_status": "已撤销"}, "cancelled", True),
        ({"order_status": "撤销"}, "cancelled", True),
        ({"order_status": "已取消"}, "cancelled", True),
        ({"order_status": "取消"}, "cancelled", True),
        ({"order_status": "已作废"}, "cancelled", True),
        ({"order_status": "作废"}, "cancelled", True),
        ({"order_status": "已删除"}, "cancelled", True),
        ({"order_status": "删除"}, "cancelled", True),
        ({"order_status": "cancelled"}, "cancelled", True),
        ({"order_status": "新开", "canceled_datetime": "2026-06-02 10:15:00"}, "cancelled", True),
        ({"order_status": "未撤销"}, "not_cancelled", False),
        ({"order_status": "未取消"}, "not_cancelled", False),
        ({"order_status": "未作废"}, "not_cancelled", False),
        ({"order_status": "未删除"}, "not_cancelled", False),
        ({"order_status": "未撤回"}, "not_cancelled", False),
        ({"order_status": "not_cancelled"}, "not_cancelled", False),
        ({"order_status": "已执行"}, "active", False),
        ({"order_status": "执行"}, "active", False),
        ({"order_status": "执行中"}, "active", False),
        ({"order_status": "执行完成"}, "active", False),
        ({"order_status": "已完成"}, "active", False),
        ({"order_status": "新开"}, "active", False),
        ({"order_status": "未执行"}, "unexecuted", False),
        ({"order_status": "待执行"}, "unexecuted", False),
        ({"order_status": "尚未执行"}, "unexecuted", False),
        ({"order_status": "计划"}, "unexecuted", False),
        ({}, "empty", False),
        ({"order_status": ""}, "empty", False),
        ({"order_status": "人工复核中"}, "unknown", False),
        ({"order_status": "部分撤销"}, "unknown", False),
        ({"order_status": "已撤销", "exec_status": "已执行"}, "conflict", False),
        ({"order_status": "已撤销", "status": "未撤销"}, "conflict", False),
        ({"order_status": "已执行", "canceled_datetime": "2026-06-02 10:15:00"}, "conflict", False),
        ({"order_status": "执行完成", "canceled_datetime": "2026-06-02 10:15:00"}, "conflict", False),
        ({"order_status": "未撤销", "canceled_datetime": "2026-06-02 10:15:00"}, "conflict", False),
    ],
)
def test_r2_order_status_deterministic_classification_matrix(
    row: Mapping[str, Any],
    expected_class: str,
    expected_cancelled: bool,
) -> None:
    """R2 医嘱状态确定性分类矩阵：仅明确无冲突的已撤销/已取消/已作废/已删除才允许排除。"""
    assert trigger_absence.classify_exam_order_status(row) == expected_class
    assert trigger_absence._is_cancelled_order(row) is expected_cancelled


@pytest.mark.parametrize(
    ("row", "expected_class", "expected_void"),
    [
        ({"report_status": "已作废"}, "void", True),
        ({"report_status": "作废"}, "void", True),
        ({"report_status": "已撤销"}, "void", True),
        ({"report_status": "撤销"}, "void", True),
        ({"report_status": "已取消"}, "void", True),
        ({"report_status": "取消"}, "void", True),
        ({"report_status": "已删除"}, "void", True),
        ({"report_status": "删除"}, "void", True),
        ({"report_status": "voided"}, "void", True),
        ({"report_status": "未作废"}, "not_void", False),
        ({"report_status": "未撤销"}, "not_void", False),
        ({"report_status": "未取消"}, "not_void", False),
        ({"report_status": "未删除"}, "not_void", False),
        ({"report_status": "not_void"}, "not_void", False),
        ({"report_status": "已发布"}, "formal_active", False),
        ({"report_status": "已审核"}, "formal_active", False),
        ({"report_status": "审核"}, "formal_active", False),
        ({"report_status": "正常"}, "formal_active", False),
        ({"document_status": "Save"}, "formal_active", False),
        ({"report_status": "草稿"}, "pending_or_draft", False),
        ({"report_status": "暂存"}, "pending_or_draft", False),
        ({"report_status": "已撤回"}, "pending_or_draft", False),
        ({"report_status": "未发布"}, "pending_or_draft", False),
        ({"report_status": "待审核"}, "pending_or_draft", False),
        ({"report_status": "未执行"}, "pending_or_draft", False),
        ({"report_status": "待执行"}, "pending_or_draft", False),
        ({"report_status": "执行中"}, "pending_or_draft", False),
        ({}, "empty", False),
        ({"report_status": ""}, "empty", False),
        ({"report_status": "院外同步中"}, "unknown", False),
        ({"report_status": "部分作废"}, "unknown", False),
        ({"report_status": "已作废", "document_status": "已发布"}, "conflict", False),
        ({"report_status": "已作废", "document_status": "未作废"}, "conflict", False),
        # R3：绝不凭标题文本中的作废/撤销字样排除有效报告或触发反向识别
        ({"report_status": "", "document_title": "胸部CT报告（非作废）"}, "empty", False),
        ({"report_status": "", "document_title": "胸部CT报告（未被撤销）"}, "empty", False),
        ({"report_status": "", "document_title": "胸部CT报告（已作废）"}, "empty", False),
        ({"report_status": "已发布", "document_title": "胸部CT平扫（已作废）"}, "formal_active", False),
    ],
)
def test_r2_report_status_deterministic_classification_matrix(
    row: Mapping[str, Any],
    expected_class: str,
    expected_void: bool,
) -> None:
    """R2 报告状态确定性分类矩阵：仅明确无冲突的已作废/已撤销/已取消/已删除才允许排除。"""
    assert trigger_absence.classify_exam_report_status(row) == expected_class
    assert trigger_absence._is_void_exam_row(row) is expected_void


@pytest.mark.asyncio
@pytest.mark.parametrize("exam_master_unavailable", [True, False])
@pytest.mark.parametrize(
    ("case_id", "extra_orders", "extra_reports"),
    [
        (
            "CE-R2-01-order-not-cancelled",
            (
                {
                    "order_id": "CT-2",
                    "order_name": "胸部CT平扫",
                    "order_status": "未撤销",
                    "prescribed_datetime": "2026-06-02 10:00:00",
                },
            ),
            (),
        ),
        (
            "CE-R2-02-order-unexecuted",
            (
                {
                    "order_id": "CT-2",
                    "order_name": "胸部CT平扫",
                    "order_status": "未执行",
                    "prescribed_datetime": "2026-06-02 10:00:00",
                },
            ),
            (),
        ),
        (
            "CE-R2-03-report-not-void",
            (),
            (
                {
                    "document_id": "R2",
                    "exam_id": "E2",
                    "modality": "CT",
                    "exam_name": "胸部CT平扫",
                    "report_status": "未作废",
                    "report_time": "2026-06-02 10:00:00",
                    "exam_impression": "双肺纹理增多。",
                },
            ),
        ),
        (
            "CE-R2-04-report-not-cancelled",
            (),
            (
                {
                    "document_id": "R2",
                    "exam_id": "E2",
                    "modality": "CT",
                    "exam_name": "胸部CT平扫",
                    "report_status": "未撤销",
                    "report_time": "2026-06-02 10:00:00",
                    "exam_impression": "双肺纹理增多。",
                },
            ),
        ),
    ],
)
async def test_r2_codex_four_counterexamples_all_five_rules_protected(
    case_id: str,
    extra_orders: tuple[dict[str, Any], ...],
    extra_reports: tuple[dict[str, Any], ...],
    exam_master_unavailable: bool,
) -> None:
    """Codex 4 项独立反例：无论 exam_master 缺失还是空表，5 条规则均严禁误判 not_applicable，且不触发方案 B。"""
    quote, rows = _r2_scheme_b_base_rows()
    rows[ORDER_SOURCE] = (*rows[ORDER_SOURCE], *extra_orders)
    rows["exam_item_report"] = (*rows["exam_item_report"], *extra_reports)
    client = _DispatchLlmClient(_r2_scheme_b_positive_handler(quote))
    by_rule, execution = await _run_five_rules(
        rows_by_source=rows,
        llm_client=client,
        unavailable_sources=frozenset({"exam_master"}) if exam_master_unavailable else frozenset(),
        coverage="unknown" if exam_master_unavailable else "complete",
        visit_id=f"VIS-{case_id}-{'UNAVAIL' if exam_master_unavailable else 'EMPTY'}",
    )
    for rid in ALL_FIVE_RULES:
        assert by_rule[rid]["status"] != "not_applicable", (case_id, rid, by_rule[rid])
    scheme_b_calls = [c for c in client.calls if _protocol_kind(c["prompt"]) == "scheme_b"]
    assert len(scheme_b_calls) == 0
    assert execution.llm_call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "extra_orders", "extra_reports"),
    [
        ("order-not-canceled", ({"order_id": "CT-N1", "order_name": "胸部CT平扫", "order_status": "未取消", "prescribed_datetime": "2026-06-02 10:00:00"},), ()),
        ("order-not-void", ({"order_id": "CT-N2", "order_name": "胸部CT平扫", "order_status": "未作废", "prescribed_datetime": "2026-06-02 10:00:00"},), ()),
        ("order-not-deleted", ({"order_id": "CT-N3", "order_name": "胸部CT平扫", "order_status": "未删除", "prescribed_datetime": "2026-06-02 10:00:00"},), ()),
        ("order-pending", ({"order_id": "CT-P1", "order_name": "胸部CT平扫", "order_status": "待执行", "prescribed_datetime": "2026-06-02 10:00:00"},), ()),
        ("order-empty", ({"order_id": "CT-E1", "order_name": "胸部CT平扫", "order_status": "", "prescribed_datetime": "2026-06-02 10:00:00"},), ()),
        ("order-unknown", ({"order_id": "CT-U1", "order_name": "胸部CT平扫", "order_status": "待确认状态", "prescribed_datetime": "2026-06-02 10:00:00"},), ()),
        ("order-conflict-time", ({"order_id": "CT-C1", "order_name": "胸部CT平扫", "order_status": "已执行", "canceled_datetime": "2026-06-02 10:30:00", "prescribed_datetime": "2026-06-02 10:00:00"},), ()),
        ("order-conflict-cols", ({"order_id": "CT-C2", "order_name": "胸部CT平扫", "order_status": "已撤销", "exec_status": "已执行", "prescribed_datetime": "2026-06-02 10:00:00"},), ()),
        ("report-not-canceled", (), ({"document_id": "RN1", "exam_id": "EN1", "modality": "CT", "exam_name": "胸部CT平扫", "report_status": "未取消", "report_time": "2026-06-02 10:00:00", "exam_impression": "双肺纹理增多。"},)),
        ("report-not-deleted", (), ({"document_id": "RN2", "exam_id": "EN2", "modality": "CT", "exam_name": "胸部CT平扫", "report_status": "未删除", "report_time": "2026-06-02 10:00:00", "exam_impression": "双肺纹理增多。"},)),
        ("report-retracted", (), ({"document_id": "RP1", "exam_id": "EP1", "modality": "CT", "exam_name": "胸部CT平扫", "report_status": "已撤回", "report_time": "2026-06-02 10:00:00", "exam_impression": "双肺纹理增多。"},)),
        ("report-draft", (), ({"document_id": "RP2", "exam_id": "EP2", "modality": "CT", "exam_name": "胸部CT平扫", "report_status": "草稿", "report_time": "2026-06-02 10:00:00", "exam_impression": "双肺纹理增多。"},)),
        ("report-empty", (), ({"document_id": "RE1", "exam_id": "EE1", "modality": "CT", "exam_name": "胸部CT平扫", "report_status": "", "report_time": "2026-06-02 10:00:00", "exam_impression": "双肺纹理增多。"},)),
        ("report-unknown", (), ({"document_id": "RU1", "exam_id": "EU1", "modality": "CT", "exam_name": "胸部CT平扫", "report_status": "异常中间态", "report_time": "2026-06-02 10:00:00", "exam_impression": "双肺纹理增多。"},)),
        ("report-conflict-cols", (), ({"document_id": "RC1", "exam_id": "EC1", "modality": "CT", "exam_name": "胸部CT平扫", "report_status": "已作废", "document_status": "已发布", "report_time": "2026-06-02 10:00:00", "exam_impression": "双肺纹理增多。"},)),
    ],
)
async def test_r2_negated_unknown_conflict_empty_statuses_veto_scheme_b(
    case_id: str,
    extra_orders: tuple[dict[str, Any], ...],
    extra_reports: tuple[dict[str, Any], ...],
) -> None:
    """否定态、未执行/待执行/草稿/撤回、空状态、未知状态及冲突状态一律否决方案 B，5 条规则均不可判 not_applicable。"""
    quote, rows = _r2_scheme_b_base_rows()
    rows[ORDER_SOURCE] = (*rows[ORDER_SOURCE], *extra_orders)
    rows["exam_item_report"] = (*rows["exam_item_report"], *extra_reports)
    client = _DispatchLlmClient(_r2_scheme_b_positive_handler(quote))
    by_rule, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=client,
        visit_id=f"VIS-R2-GUARD-{case_id}",
    )
    for rid in ALL_FIVE_RULES:
        assert by_rule[rid]["status"] != "not_applicable", (case_id, rid, by_rule[rid])
    scheme_b_calls = [c for c in client.calls if _protocol_kind(c["prompt"]) == "scheme_b"]
    assert len(scheme_b_calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("exam_master_unavailable", [True, False])
async def test_r2_true_cancelled_order_and_true_void_report_control_allows_scheme_b(
    exam_master_unavailable: bool,
) -> None:
    """真已撤销医嘱 + 真已作废/已删除报告对照：无有效 CT/MRI 触发事件且正文证实未行检查时，5 条规则正常走方案 B 判不适用。"""
    quote, rows = _r2_scheme_b_base_rows()
    rows[ORDER_SOURCE] = (
        *rows[ORDER_SOURCE],
        {
            "order_id": "CT-CAN1",
            "order_name": "胸部CT平扫",
            "order_status": "已撤销",
            "canceled_datetime": "2026-06-02 10:05:00",
            "prescribed_datetime": "2026-06-02 10:00:00",
        },
        {
            "order_id": "MRI-DEL1",
            "order_name": "头颅MRI平扫",
            "order_status": "已删除",
            "prescribed_datetime": "2026-06-02 10:10:00",
        },
    )
    rows["exam_item_report"] = (
        *rows["exam_item_report"],
        {
            "document_id": "R-VOID1",
            "exam_id": "E-VOID1",
            "modality": "CT",
            "exam_name": "胸部CT平扫",
            "report_status": "已作废",
            "report_time": "2026-06-02 10:20:00",
            "exam_impression": "误传作废记录。",
        },
    )
    client = _DispatchLlmClient(_r2_scheme_b_positive_handler(quote))
    by_rule, execution = await _run_five_rules(
        rows_by_source=rows,
        llm_client=client,
        unavailable_sources=frozenset({"exam_master"}) if exam_master_unavailable else frozenset(),
        coverage="unknown" if exam_master_unavailable else "complete",
        visit_id=f"VIS-R2-TRUE-VOID-{'UNAVAIL' if exam_master_unavailable else 'EMPTY'}",
    )
    for rid in ALL_FIVE_RULES:
        assert by_rule[rid]["status"] == "not_applicable", (rid, by_rule[rid])
        assert by_rule[rid]["reason_code"] == "trigger_absent_complete"
    assert len(client.calls) == 1
    assert execution.llm_call_count == 1


@pytest.mark.asyncio
async def test_r2_cancelled_order_with_valid_report_and_mixed_orders_protection() -> None:
    """组合保护：1) 已撤销医嘱 + 同就诊有效 CT 报告不得判不适用；2) 已撤销与未撤销/执行医嘱共存时有效医嘱仍触发质控。"""
    quote, base_rows = _r2_scheme_b_base_rows()

    # 1) 已撤销 CT 医嘱 + 有效正式 CT 报告 -> 严禁方案 B 判不适用
    rows_cancel_plus_valid_rpt = {
        **base_rows,
        ORDER_SOURCE: (
            *base_rows[ORDER_SOURCE],
            {
                "order_id": "CT-CAN-ONLY",
                "order_name": "胸部CT平扫",
                "order_status": "已撤销",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "exam_item_report": (
            *base_rows["exam_item_report"],
            {
                "document_id": "R-VALID-1",
                "exam_id": "E-VALID-1",
                "modality": "CT",
                "exam_name": "胸部CT平扫",
                "report_status": "已发布",
                "report_time": "2026-06-02 11:00:00",
                "exam_impression": "右下肺炎性实变。",
            },
        ),
    }
    client1 = _DispatchLlmClient(_r2_scheme_b_positive_handler(quote))
    by_rule_1, _ = await _run_five_rules(
        rows_by_source=rows_cancel_plus_valid_rpt,
        llm_client=client1,
        visit_id="VIS-R2-CANCEL-PLUS-REPORT",
    )
    for rid in ALL_FIVE_RULES:
        assert by_rule_1[rid]["status"] != "not_applicable", (rid, by_rule_1[rid])
    scheme_b_calls_1 = [c for c in client1.calls if _protocol_kind(c["prompt"]) == "scheme_b"]
    assert len(scheme_b_calls_1) == 0

    # 2) 已撤销 CT 医嘱 + 未撤销 CT 医嘱共存 -> 不得误判不适用；若同时有正式关联报告则正常评为合规
    rows_mixed_orders_eval = {
        ORDER_SOURCE: (
            {
                "order_id": "V8||1",
                "order_name": "头颅CT平扫",
                "order_status": "已撤销",
                "canceled_datetime": "2026-06-02 09:05:00",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
            {
                "order_id": "V8||2",
                "order_name": "胸部CT平扫",
                "order_status": "未撤销",
                "prescribed_datetime": "2026-06-02 09:10:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "R-MIX-1",
                "exam_id": "E-MIX-1",
                "order_id": "V8||2",
                "modality": "CT",
                "exam_name": "胸部CT平扫",
                "report_status": "已发布",
                "report_time": "2026-06-02 12:00:00",
                "exam_impression": "双肺未见明显异常。",
            },
        ),
    }
    res_mix, _ = await _run_five_rules(
        rows_by_source=rows_mixed_orders_eval,
        llm_client=_DispatchLlmClient(lambda _p, _i: {}),
        rule_ids=("LX0609-06-01-03",),
        visit_id="VIS-R2-MIXED-ORDERS-03",
    )
    assert res_mix["LX0609-06-01-03"]["status"] == "compliant"


@pytest.mark.asyncio
async def test_r2_normal_executed_composite_and_narrative_vs_structured_conflict() -> None:
    """1) 正常已执行+复合医嘱正式报告正常通过实质质控（非无条件 data_gap）；2) 正文称未做CT但结构化有效CT存在时，结构化证据否决方案 B。"""
    # 1) 正常已执行/执行完成复合医嘱 + 正式报告 -> 06-01-03 合规（证明未以无条件 data_gap 掩盖）
    rows_composite_ok = {
        ORDER_SOURCE: (
            {
                "order_id": "V11||1",
                "order_name": "胸部CT平扫",
                "order_status": "已执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
            {
                "order_id": "V11||2",
                "order_name": "上腹部CT平扫",
                "order_status": "执行完成",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "R-COMP-1",
                "exam_id": "E-COMP-1",
                "order_id": "V11||1+V11||2",
                "modality": "CT",
                "exam_name": "胸部+上腹部CT平扫",
                "report_status": "已发布",
                "report_time": "2026-06-02 12:30:00",
                "exam_impression": "双肺及上腹部未见明显异常。",
            },
        ),
    }
    res_comp, _ = await _run_five_rules(
        rows_by_source=rows_composite_ok,
        llm_client=_DispatchLlmClient(lambda _p, _i: {}),
        rule_ids=("LX0609-06-01-03",),
        visit_id="VIS-R2-COMPOSITE-OK",
    )
    assert res_comp["LX0609-06-01-03"]["status"] == "compliant"

    # 2) 正文声称“未行CT及MRI检查”且模拟LLM正向排除，但结构化存在执行完成CT医嘱 -> 强制否决方案 B
    quote, rows_conflict = _r2_scheme_b_base_rows()
    rows_conflict[ORDER_SOURCE] = (
        *rows_conflict[ORDER_SOURCE],
        {
            "order_id": "CT-REAL-1",
            "order_name": "头颅MRI平扫",
            "order_status": "执行完成",
            "prescribed_datetime": "2026-06-03 08:30:00",
        },
    )
    client_conflict = _DispatchLlmClient(_r2_scheme_b_positive_handler(quote))
    by_rule_conflict, _ = await _run_five_rules(
        rows_by_source=rows_conflict,
        llm_client=client_conflict,
        visit_id="VIS-R2-NARRATIVE-VS-STRUCTURED",
    )
    for rid in ALL_FIVE_RULES:
        assert by_rule_conflict[rid]["status"] != "not_applicable", (rid, by_rule_conflict[rid])
    assert len(client_conflict.calls) == 0


# ---------------------------------------------------------------------------
# 5. MEDQC-CTMRI-FIX-01-R3：取消时间解析、执行态冲突、标题保护与培养检验兼容性永久回归
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_value", "expected_valid"),
    [
        ("2026-06-02 11:00:00", True),
        ("2026-06-02T11:00:00+08:00", True),
        ("2026-06-02 11:00", True),
        ("2026/06/02 11:00:00", True),
        ("2026-06-02", True),
        ("", False),
        ("   ", False),
        (None, False),
        ("无", False),
        ("暂无", False),
        ("-", False),
        ("--", False),
        ("N/A", False),
        ("null", False),
        ("None", False),
        ("abc", False),
        ("0000-00-00 00:00:00", False),
        ("1900-01-01 00:00:00", False),
        ("1970-01-01 00:00:00", False),
        ("9999-12-31 23:59:59", False),
        ("2026-02-30 10:00:00", False),
        ("2026-13-01 10:00:00", False),
        ("2026-06-02 25:00:00", False),
        (True, False),
        (12345, False),
    ],
)
def test_r3_cancel_datetime_strict_parsing_matrix(raw_value: Any, expected_valid: bool) -> None:
    """R3 取消时间严格日期时间解析矩阵：拒绝占位值、空白、非法日历及异常年份。"""
    assert trigger_absence.is_valid_cancel_datetime(raw_value) is expected_valid


@pytest.mark.parametrize(
    ("row", "expected_class", "expected_cancelled"),
    [
        # 占位/非法取消时间不得将有效或新开医嘱判为已撤销
        ({"order_status": "执行", "canceled_datetime": "无"}, "active", False),
        ({"order_status": "已执行", "canceled_datetime": "无"}, "active", False),
        ({"order_status": "执行中", "canceled_datetime": "暂无"}, "active", False),
        ({"order_status": "执行完成", "canceled_datetime": "2026-02-30 10:00:00"}, "active", False),
        ({"order_status": "新开", "canceled_datetime": "无"}, "active", False),
        ({"order_status": "新开", "cancel_datetime": "1900-01-01 00:00:00"}, "active", False),
        ({"order_status": "", "canceled_datetime": "无"}, "empty", False),
        # 执行、已执行、执行中、执行完成与合法取消时间同现 -> 统一冲突，禁止放行方案 B
        ({"order_status": "执行", "canceled_datetime": "2026-06-02 11:00:00"}, "conflict", False),
        ({"order_status": "已执行", "canceled_datetime": "2026-06-02 11:00:00"}, "conflict", False),
        ({"order_status": "执行中", "canceled_datetime": "2026-06-02 11:00:00"}, "conflict", False),
        ({"order_status": "执行完成", "canceled_datetime": "2026-06-02 11:00:00"}, "conflict", False),
        ({"order_status": "已完成", "revoke_time": "2026-06-02 11:00:00"}, "conflict", False),
        # 有效执行时间戳与已撤销状态同现 -> 冲突（不将医嘱执行时间当作检查实际完成时间）
        ({"order_status": "已撤销", "performed_datetime": "2026-06-02 10:30:00"}, "conflict", False),
        # 合法无冲突取消场景仍正常支持
        ({"order_status": "新开", "canceled_datetime": "2026-06-02 10:15:00"}, "cancelled", True),
        ({"order_status": "新开", "cancel_time": "2026/06/02 10:15:00"}, "cancelled", True),
        ({"order_status": "已撤销", "canceled_datetime": "无"}, "cancelled", True),
        ({"order_status": "已撤销", "canceled_datetime": "2026-06-02 10:15:00"}, "cancelled", True),
    ],
)
def test_r3_order_exec_and_cancel_time_conflict_matrix(
    row: Mapping[str, Any],
    expected_class: str,
    expected_cancelled: bool,
) -> None:
    """R3 取消时间与执行状态冲突矩阵：执行/已执行/执行中/执行完成口径完全一致。"""
    assert trigger_absence.classify_exam_order_status(row) == expected_class
    assert trigger_absence._is_cancelled_order(row) is expected_cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize("exam_master_unavailable", [True, False])
@pytest.mark.parametrize(
    ("case_id", "extra_orders", "extra_reports"),
    [
        (
            "CE-R3-01-exec-placeholder-cancel-time",
            (
                {
                    "order_id": "CT-2",
                    "order_name": "胸部CT平扫",
                    "order_status": "执行",
                    "prescribed_datetime": "2026-06-02 10:00:00",
                    "canceled_datetime": "无",
                },
            ),
            (),
        ),
        (
            "CE-R3-02-exec-valid-cancel-time-conflict",
            (
                {
                    "order_id": "CT-2",
                    "order_name": "胸部CT平扫",
                    "order_status": "执行",
                    "prescribed_datetime": "2026-06-02 10:00:00",
                    "canceled_datetime": "2026-06-02 11:00:00",
                },
            ),
            (),
        ),
        (
            "CE-R3-02-ctrl-executed-valid-cancel-time-conflict",
            (
                {
                    "order_id": "CT-2",
                    "order_name": "胸部CT平扫",
                    "order_status": "已执行",
                    "prescribed_datetime": "2026-06-02 10:00:00",
                    "canceled_datetime": "2026-06-02 11:00:00",
                },
            ),
            (),
        ),
        (
            "CE-R3-03-report-title-non-void",
            (),
            (
                {
                    "document_id": "R2",
                    "exam_id": "E2",
                    "modality": "CT",
                    "exam_name": "胸部CT平扫",
                    "report_status": "",
                    "document_title": "胸部CT报告（非作废）",
                    "report_time": "2026-06-02 10:00:00",
                    "exam_impression": "双肺纹理增多。",
                },
            ),
        ),
        (
            "CE-R3-04-report-title-not-revoked",
            (),
            (
                {
                    "document_id": "R2",
                    "exam_id": "E2",
                    "modality": "CT",
                    "exam_name": "胸部CT平扫",
                    "report_status": "",
                    "document_title": "胸部CT报告（未被撤销）",
                    "report_time": "2026-06-02 10:00:00",
                    "exam_impression": "双肺纹理增多。",
                },
            ),
        ),
        (
            "CE-R3-04B-report-title-only-void-without-status",
            (),
            (
                {
                    "document_id": "R2",
                    "exam_id": "E2",
                    "modality": "CT",
                    "exam_name": "胸部CT平扫",
                    "report_status": "",
                    "document_title": "胸部CT报告（已作废）",
                    "report_time": "2026-06-02 10:00:00",
                    "exam_impression": "双肺纹理增多。",
                },
            ),
        ),
    ],
)
async def test_r3_codex_issue1_and_issue2_counterexamples_all_five_rules_protected(
    case_id: str,
    extra_orders: tuple[dict[str, Any], ...],
    extra_reports: tuple[dict[str, Any], ...],
    exam_master_unavailable: bool,
) -> None:
    """Codex R3 问题1与问题2全部独立反例：无论 exam_master 缺失还是空表，5 条规则均严禁误判 not_applicable，0 次方案 B 调用。"""
    quote, rows = _r2_scheme_b_base_rows()
    rows[ORDER_SOURCE] = (*rows[ORDER_SOURCE], *extra_orders)
    rows["exam_item_report"] = (*rows["exam_item_report"], *extra_reports)
    client = _DispatchLlmClient(_r2_scheme_b_positive_handler(quote))
    by_rule, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=client,
        unavailable_sources=frozenset({"exam_master"}) if exam_master_unavailable else frozenset(),
        coverage="unknown" if exam_master_unavailable else "complete",
        visit_id=f"VIS-{case_id}-{'UNAVAIL' if exam_master_unavailable else 'EMPTY'}",
    )
    for rid in ALL_FIVE_RULES:
        assert by_rule[rid]["status"] != "not_applicable", (case_id, rid, by_rule[rid])
    scheme_b_calls = [c for c in client.calls if _protocol_kind(c["prompt"]) == "scheme_b"]
    assert len(scheme_b_calls) == 0


@pytest.mark.asyncio
async def test_r3_exec_order_with_placeholder_cancel_time_still_evaluates_compliant() -> None:
    """正向实质对照：order_status=执行 且 canceled_datetime=无 搭配正式报告时，06-01-03 正常判合规（非无条件 data_gap）。"""
    rows = {
        ORDER_SOURCE: (
            {
                "order_id": "CT-EXEC-1",
                "order_name": "胸部CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
                "canceled_datetime": "无",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "R-EXEC-1",
                "exam_id": "E-EXEC-1",
                "order_id": "CT-EXEC-1",
                "modality": "CT",
                "exam_name": "胸部CT平扫",
                "report_status": "已发布",
                "report_time": "2026-06-02 12:00:00",
                "exam_impression": "双肺未见明显异常。",
            },
        ),
    }
    res, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=_DispatchLlmClient(lambda _p, _i: {}),
        rule_ids=("LX0609-06-01-03",),
        visit_id="VIS-R3-EXEC-PLACEHOLDER-COMPLIANT",
    )
    assert res["LX0609-06-01-03"]["status"] == "compliant"


def test_r3_culture_multistatus_compatibility_restored_to_r1() -> None:
    """R3 问题3培养检验兼容性回归：多状态拼接与培养分支严格恢复 R1 原有行为，不受 CT/MRI 状态分类器影响。"""
    from types import SimpleNamespace
    from app.services.luxian_0609 import handbook_exam_lab
    from app.services.luxian_0609 import native_exam_lab_execution as native_exec

    proj = SimpleNamespace(precise_horizon=None, horizon_date=None)

    # 1) Codex 独立复现：status=已撤销 + document_status in ("", "已撤销", "Save") 均应正常排除
    for doc_status in ("", "已撤销", "Save", "已发布"):
        cancelled_master = {
            "item_name": "血培养",
            "lab_item_name": "血培养",
            "status": "已撤销",
            "document_status": doc_status,
            "report_time": "2026-06-02 11:00:00",
        }
        assert native_exec._missing_detail_culture_master_rows(
            rows_by_source={"labtest_master": [cancelled_master]},
            projection=proj,
        ) == (), doc_status

    # 2) 对照：有效无明细血培养主表仍正常检出缺失明细
    active_master = {
        "item_name": "血培养",
        "lab_item_name": "血培养",
        "status": "已审核",
        "document_status": "Save",
        "report_time": "2026-06-02 11:00:00",
    }
    missing = native_exec._missing_detail_culture_master_rows(
        rows_by_source={"labtest_master": [active_master]},
        projection=proj,
    )
    assert len(missing) == 1

    # 3) _effective_target_orders(fact_kind="culture") 与 handbook_exam_lab(imaging=False) 保持 R1 原口径
    culture_orders = (
        {"order_id": "CUL-1", "order_name": "血培养", "order_status": "已执行", "prescribed_datetime": "2026-06-02 09:00:00"},
        {"order_id": "CUL-2", "order_name": "痰培养", "order_status": "已撤销", "prescribed_datetime": "2026-06-02 09:10:00"},
    )
    eff_cul = native_exec._effective_target_orders({ORDER_SOURCE: culture_orders}, fact_kind="culture")
    assert [row["order_id"] for _, row in eff_cul] == ["CUL-1"]

    fact_cul_cancelled = handbook_exam_lab.extract_exam_report_fact(
        "L01",
        {"lab_item_name": "血培养", "report_status": "已撤销", "document_status": "Save"},
        imaging=False,
    )
    assert fact_cul_cancelled.excluded is True


# ---------------------------------------------------------------------------
# 6. MEDQC-CTMRI-FIX-01-R4：carried_datetime 执行冲突与取消早于开具时间保护永久回归
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "expected_class", "expected_cancelled"),
    [
        # 问题 1：carried_datetime 与 performed_datetime 等价冲突保护
        (
            {
                "order_status": "已撤销",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "carried_datetime": "2026-06-02 11:00:00",
            },
            "conflict",
            False,
        ),
        (
            {
                "order_status": "已撤销",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "performed_datetime": "2026-06-02 11:00:00",
            },
            "conflict",
            False,
        ),
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "carried_datetime": "2026-06-02 11:00:00",
                "canceled_datetime": "2026-06-02 12:00:00",
            },
            "conflict",
            False,
        ),
        # 占位/非法 carried_datetime 不污染合法撤销
        (
            {
                "order_status": "已撤销",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "carried_datetime": "无",
            },
            "cancelled",
            True,
        ),
        (
            {
                "order_status": "已撤销",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "carried_datetime": "2026-02-30 10:00:00",
            },
            "cancelled",
            True,
        ),
        (
            {
                "order_status": "已撤销",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "carried_datetime": "1900-01-01 00:00:00",
            },
            "cancelled",
            True,
        ),
        # 问题 2：取消时间早于医嘱开具时间 -> conflict
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "canceled_datetime": "2026-05-01 10:00:00",
            },
            "conflict",
            False,
        ),
        (
            {
                "order_status": "已撤销",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "canceled_datetime": "2026-06-02 09:59:59",
            },
            "conflict",
            False,
        ),
        # 精确时区换算：UTC 01:00 = +08:00 09:00 < 10:00+08 -> conflict；UTC 03:00 = +08:00 11:00 > 10:00+08 -> cancelled
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02T10:00:00+08:00",
                "canceled_datetime": "2026-06-02T01:00:00Z",
            },
            "conflict",
            False,
        ),
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02T10:00:00+08:00",
                "canceled_datetime": "2026-06-02T03:00:00Z",
            },
            "cancelled",
            True,
        ),
        # 区分纯日期与日期时间精度（严禁人为补造 00:00:00）
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "canceled_datetime": "2026-06-02",
            },
            "cancelled",
            True,
        ),
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "canceled_datetime": "2026-06-01",
            },
            "conflict",
            False,
        ),
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02",
                "canceled_datetime": "2026-05-01",
            },
            "conflict",
            False,
        ),
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02",
                "canceled_datetime": "2026-06-02",
            },
            "cancelled",
            True,
        ),
        # 同时间戳、正常开具后撤销、缺失开具时间 -> 均正常支持
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "canceled_datetime": "2026-06-02 10:00:00",
            },
            "cancelled",
            True,
        ),
        (
            {
                "order_status": "",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "canceled_datetime": "2026-06-02 10:15:00",
            },
            "cancelled",
            True,
        ),
        (
            {
                "order_status": "",
                "prescribed_datetime": None,
                "canceled_datetime": "2026-06-02 10:15:00",
            },
            "cancelled",
            True,
        ),
    ],
)
def test_r4_carried_datetime_and_cancel_before_prescribed_matrix(
    row: Mapping[str, Any],
    expected_class: str,
    expected_cancelled: bool,
) -> None:
    """R4 时间保护矩阵：carried_datetime 执行冲突及取消早于开具时间（含精度与时区）确定性校验。"""
    assert trigger_absence.classify_exam_order_status(row) == expected_class
    assert trigger_absence._is_cancelled_order(row) is expected_cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize("exam_master_unavailable", [True, False])
@pytest.mark.parametrize(
    ("case_id", "extra_order"),
    [
        (
            "CE-R4-01-carried-datetime-conflict",
            {
                "order_id": "CT-2",
                "order_name": "胸部CT平扫",
                "order_status": "已撤销",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "carried_datetime": "2026-06-02 11:00:00",
            },
        ),
        (
            "CE-R4-01-ctrl-performed-datetime-conflict",
            {
                "order_id": "CT-2",
                "order_name": "胸部CT平扫",
                "order_status": "已撤销",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "performed_datetime": "2026-06-02 11:00:00",
            },
        ),
        (
            "CE-R4-02-cancel-before-prescribed",
            {
                "order_id": "CT-2",
                "order_name": "胸部CT平扫",
                "order_status": "",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "canceled_datetime": "2026-05-01 10:00:00",
            },
        ),
        (
            "CE-R4-02-tz-cancel-before-prescribed",
            {
                "order_id": "CT-2",
                "order_name": "胸部CT平扫",
                "order_status": "",
                "prescribed_datetime": "2026-06-02T10:00:00+08:00",
                "canceled_datetime": "2026-06-02T01:00:00Z",
            },
        ),
    ],
)
async def test_r4_codex_two_counterexamples_all_five_rules_protected(
    case_id: str,
    extra_order: dict[str, Any],
    exam_master_unavailable: bool,
) -> None:
    """Codex R4 两项时间保护反例：无论 exam_master 缺失还是空表，5 条规则均严禁误判 not_applicable，0 次方案 B 调用。"""
    quote, rows = _r2_scheme_b_base_rows()
    rows[ORDER_SOURCE] = (*rows[ORDER_SOURCE], extra_order)
    client = _DispatchLlmClient(_r2_scheme_b_positive_handler(quote))
    by_rule, _ = await _run_five_rules(
        rows_by_source=rows,
        llm_client=client,
        unavailable_sources=frozenset({"exam_master"}) if exam_master_unavailable else frozenset(),
        coverage="unknown" if exam_master_unavailable else "complete",
        visit_id=f"VIS-{case_id}-{'UNAVAIL' if exam_master_unavailable else 'EMPTY'}",
    )
    for rid in ALL_FIVE_RULES:
        assert by_rule[rid]["status"] != "not_applicable", (case_id, rid, by_rule[rid])
    scheme_b_calls = [c for c in client.calls if _protocol_kind(c["prompt"]) == "scheme_b"]
    assert len(scheme_b_calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "cancel_order"),
    [
        (
            "normal-cancel-after-prescribed",
            {
                "order_id": "CT-OK-1",
                "order_name": "胸部CT平扫",
                "order_status": "",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "canceled_datetime": "2026-06-02 10:15:00",
            },
        ),
        (
            "same-day-date-only-cancel",
            {
                "order_id": "CT-OK-2",
                "order_name": "胸部CT平扫",
                "order_status": "",
                "prescribed_datetime": "2026-06-02 10:00:00",
                "canceled_datetime": "2026-06-02",
            },
        ),
    ],
)
async def test_r4_valid_cancel_after_prescribed_and_same_day_date_only_still_allows_scheme_b(
    case_id: str,
    cancel_order: dict[str, Any],
) -> None:
    """正向对照：正常开具后撤销及同日纯日期撤销仍可正常走方案 B 判定不适用（仅 1 次共享 LLM 调用）。"""
    quote, rows = _r2_scheme_b_base_rows()
    rows[ORDER_SOURCE] = (*rows[ORDER_SOURCE], cancel_order)
    client = _DispatchLlmClient(_r2_scheme_b_positive_handler(quote))
    by_rule, execution = await _run_five_rules(
        rows_by_source=rows,
        llm_client=client,
        visit_id=f"VIS-R4-POS-{case_id}",
    )
    for rid in ALL_FIVE_RULES:
        assert by_rule[rid]["status"] == "not_applicable", (case_id, rid, by_rule[rid])
        assert by_rule[rid]["reason_code"] == "trigger_absent_complete"
    assert len(client.calls) == 1
    assert execution.llm_call_count == 1
