"""LX0609-06-04-01 (危急值 6 小时处置) 与双试点共享 scope/finalizer 证据优先契约测试。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from datetime import datetime
import json
import re
from typing import Any

import pytest
from sqlalchemy import Column, MetaData, String, Table, create_engine, insert

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_ctx
from app.services.luxian_0609 import source_evidence_reader as reader
from app.services.luxian_0609.applicability_receipt import (
    validate_applicability_receipt,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    luxian_0609_customer_result_contract_holds,
    validate_luxian_0609_published_customer_display_facts,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    SourceEvidenceQueryError,
    SourceEvidenceUnavailable,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.qc_workspace.canonical_result_store import envelope_item_from_rule_result

RULE_01 = "LX0609-06-04-01"
RULE_02 = "LX0609-06-04-02"
CRITICAL_SOURCES = (
    "labtest_master",
    "labtest_item_report",
    "crisis_value_record",
    "daily_course_record",
    "senior_course_record",
)
FORBIDDEN_CUSTOMER_TEXT_PATTERN = re.compile(
    r"LLM|prompt|raw_response|medical_text|record_content|documents|bundle|embedding|\braw\b|\bevidence\b",
    re.IGNORECASE,
)


@pytest.fixture(autouse=True)
def _sqlite_and_no_network(monkeypatch):
    import httpx
    import socket
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    def _blocked(*_args, **_kwargs):
        raise AssertionError("证据优先单元测试禁止外部网络调用")

    def _sqlite_only(connection, *_args):
        assert connection.dialect.name == "sqlite"

    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(httpx.Client, "send", _blocked)
    monkeypatch.setattr(httpx.AsyncClient, "send", _blocked)
    event.listen(Engine, "before_cursor_execute", _sqlite_only)
    yield
    event.remove(Engine, "before_cursor_execute", _sqlite_only)


def _unknown_scope(*, status: str, row_count: int) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": row_count,
        "publication": "receipt_unverified",
    }


def _assert_clean_customer_copy(result: Mapping[str, Any]) -> None:
    assert luxian_0609_customer_result_contract_holds(result)
    envelope = envelope_item_from_rule_result(result, hmac_key="pilot-test-key")
    assert envelope["status"] == result["status"]
    for field in ("findings", "evidence", "suggestion", "customer_message"):
        text = str(result.get(field) or "")
        assert not FORBIDDEN_CUSTOMER_TEXT_PATTERN.search(text), f"{field} leaked forbidden token: {text}"
        assert "同步覆盖未知" not in text, f"{field} leaked 同步覆盖未知: {text}"
        assert "数据同步状态未确认" not in text, f"{field} leaked 数据同步状态未确认: {text}"
        assert "人工复核" not in text, f"{field} leaked 人工复核: {text}"


async def _run_pilot_pipeline(
    *,
    sources: dict[str, list[dict[str, Any]]],
    rule_ids: tuple[str, ...] = (RULE_01,),
    unavailable: set[str] = frozenset(),
    truncated: set[str] = frozenset(),
    query_errors: set[str] = frozenset(),
    with_unknown_coverage: bool = True,
    evaluation_as_of_date: str | None = None,
    created_at: str = "2026-06-03T12:00:00+08:00",
    llm_client: Any = None,
    execution_out: list[Any] | None = None,
) -> tuple[Any, dict[str, dict[str, Any]]]:
    if evaluation_as_of_date is None:
        evaluation_as_of_date = "2026-06-03"

    scopes: dict[str, dict[str, Any]] = {}
    if with_unknown_coverage:
        for key in CRITICAL_SOURCES:
            if key in unavailable or key in query_errors:
                scopes[key] = _unknown_scope(status="table_missing", row_count=0)
            else:
                rows = sources.get(key, ())
                scopes[key] = _unknown_scope(
                    status="available" if rows else "empty_unconfirmed",
                    row_count=len(rows),
                )

    def _read_source(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        if source_key in query_errors:
            raise SourceEvidenceQueryError(f"{source_key} simulated query failure")
        if source_key in unavailable:
            raise SourceEvidenceUnavailable(f"{source_key} table_missing")
        rows = tuple(dict(row) for row in sources.get(source_key, ()))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=source_key in truncated,
            limit_rows=len(rows) if source_key in truncated and rows else 200,
            material_scope=scopes.get(source_key) if with_unknown_coverage else None,
        )

    ctx = (
        snapshot_ctx.activate(
            {"automatic_material": {"protocol": auto_scope.PROTOCOL, "sources": scopes}}
        )
        if with_unknown_coverage
        else nullcontext()
    )
    with ctx:
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=rule_ids,
            institute_id="INST-01",
            patient_id="PAT-01",
            visit_id="VIS-01",
            source_schema="cdm",
            created_at=created_at,
            evaluation_as_of_date=evaluation_as_of_date,
            evaluation_horizon_policy="frozen_task_date",
            row_reader=_read_source,
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=rule_ids,
            decision_rule_ids=rule_ids,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=llm_client,
        )
        if llm_client is None:
            assert execution.llm_call_count == 0
        if execution_out is not None:
            execution_out.append(execution)
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=rule_ids,
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        canonical = aggregate_luxian_0609_results(
            wrapper_rules=[{"rule_id": rule_id} for rule_id in rule_ids],
            execution_results=[],
            reduced_decisions=reduced,
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=execution.customer_display_facts,
            audit_context={
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
        )
    by_rule = {item["rule_id"]: item for item in canonical}
    for result in by_rule.values():
        _assert_clean_customer_copy(result)
        validate_luxian_0609_published_customer_display_facts(
            rule_id=result["rule_id"],
            raw=result.get("customer_display_facts"),
            status=result["status"],
            reason_code=result["reason_code"],
        )
    return reduced, by_rule


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dispositions", "expected_interval"),
    [
        (
            [{"document_id": "CV-1", "test_id": "T1", "record_time": "2026-06-01 12:00:00", "record_content": "已完成血钾危急值复查及补钾处置。"}],
            2.0,
        ),
        (
            [{"document_id": "CV-2", "test_id": "T1", "record_time": "2026-06-01 16:00:00", "record_content": "已完成血钾危急值复查及补钾处置。"}],
            6.0,
        ),
        (
            [
                {"document_id": "CV-EARLY", "test_id": "T1", "record_time": "2026-06-01 12:00:00", "record_content": "已完成血钾危急值复查及补钾处置。"},
                {"document_id": "CV-LATE", "test_id": "T1", "record_time": "2026-06-01 18:00:00", "record_content": "再次复查血钾并记录危急值处置。"},
            ],
            2.0,
        ),
    ],
)
async def test_scenario1_timely_exact_6h_and_earlier_disposition_compliant(dispositions, expected_interval):
    sources = {
        "labtest_master": [{"test_id": "T1", "labtest_subject": "电解质"}],
        "labtest_item_report": [
            {
                "document_id": "LAB-1",
                "test_id": "T1",
                "item_name": "血钾",
                "result": "2.6",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 10:00:00",
            }
        ],
        "crisis_value_record": dispositions,
        "daily_course_record": [],
        "senior_course_record": [],
    }
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01,))
    res = by_rule[RULE_01]
    assert (res["status"], res["reason_code"]) == ("compliant", "requirement_within_threshold")
    assert res["customer_display_facts"]["event_results"][0]["interval_hours"] == expected_interval
    assert not res["customer_display_facts"]["disposition_times"]
    assert res["customer_display_facts"]["event_results"][0]["outcome"] == "timely"
    if len(dispositions) == 2:
        doc_ids = {item["source_document_id"] for item in res["customer_evidence"]}
        assert doc_ids == {"LAB-1", "CV-EARLY", "CV-LATE"}
        assert res["customer_display_facts"]["event_results"][0]["record_time"] == "2026-06-01 12:00:00"


@pytest.mark.asyncio
async def test_scenario1_one_second_over_6h_with_explicit_first_is_overdue():
    sources = {
        "labtest_item_report": [
            {"document_id": "LAB-1", "test_id": "T1", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"}
        ],
        "crisis_value_record": [
            {"document_id": "CV-1", "test_id": "T1", "record_time": "2026-06-01 16:00:01", "is_first_disposition": True, "record_content": "首次危急值处置。"}
        ],
    }
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01,))
    assert (by_rule[RULE_01]["status"], by_rule[RULE_01]["reason_code"]) == ("non_compliant", "threshold_exceeded")


@pytest.mark.asyncio
async def test_scenario8_coverage_metadata_stripped_control_matches_unknown_coverage():
    sources = {
        "labtest_master": [{"test_id": "T1", "labtest_subject": "电解质"}],
        "labtest_item_report": [
            {"document_id": "LAB-1", "test_id": "T1", "item_name": "血钾", "abnormal_indicator": "PH", "report_time": "2026-06-01 10:00:00"}
        ],
        "crisis_value_record": [
            {"document_id": "CV-1", "test_id": "T1", "record_time": "2026-06-01 12:00:00", "record_content": "已予降钾处置并复查。"}
        ],
    }
    _, with_unknown = await _run_pilot_pipeline(sources=sources, with_unknown_coverage=True)
    _, stripped = await _run_pilot_pipeline(sources=sources, with_unknown_coverage=False)
    for key in ("status", "reason_code", "findings", "evidence", "suggestion", "customer_display_facts", "customer_evidence"):
        assert with_unknown[RULE_01][key] == stripped[RULE_01][key]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_course", [False, True])
async def test_scenario2a_only_1800_disposition_without_explicit_first_is_reviewable_data_gap(use_course):
    sources = {
        "labtest_master": [{"test_id": "T1", "labtest_subject": "电解质"}],
        "labtest_item_report": [
            {"document_id": "LAB-1", "test_id": "T1", "item_name": "血钾", "result": "2.6", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"}
        ],
        "crisis_value_record": [] if use_course else [
            {"document_id": "CV-18", "test_id": "T1", "record_time": "2026-06-01 18:00:00", "record_content": "已予补钾并复查血钾。"}
        ],
        "daily_course_record": [
            {
                "document_id": "DC-18",
                "document_title": "危急值处理记录",
                "record_time": "2026-06-01 18:00:00",
                "record_content": "接血钾危急值2.6mmol/L，已予补钾并复查电解质。",
            }
        ] if use_course else [],
    }
    stub_client = (
        _ScriptedFakeLlmClient(
            [
                _fake_generate_response(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "event_id": "E1",
                                    "status": "matched",
                                    "doc_id": "D1",
                                    "evidence_quote": "接血钾危急值2.6mmol/L，已予补钾",
                                }
                            ]
                        },
                        ensure_ascii=False,
                    )
                )
            ]
        )
        if use_course
        else None
    )
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01,), llm_client=stub_client)
    res = by_rule[RULE_01]
    assert (res["status"], res["reason_code"]) == ("data_gap", "linkage_unresolved")
    assert res["status"] != "non_compliant"  # 医生端仅展示 non_compliant 问题，不得误报医生超时
    event = res["customer_display_facts"]["event_results"][0]
    assert event["outcome"] == "late_disposition_unconfirmed"
    assert event["record_time"] == "2026-06-01 18:00:00"
    assert "disposition_time" not in event
    assert event["interval_hours"] == 8.0
    assert "血钾" in res["findings"]
    assert "2026-06-01 10:00:00" in res["findings"]
    assert "已见记录距报告 8 小时" in res["findings"]
    assert "待核实" in res["findings"]
    doc_ids = {item["source_document_id"] for item in res["customer_evidence"]}
    assert doc_ids == {"LAB-1", "DC-18" if use_course else "CV-18"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("crisis_row", "expected_status", "expected_reason", "expected_hours"),
    [
        (
            {"document_id": "CV-EX1", "test_id": "T1", "record_time": "2026-06-01 18:00:00", "is_first_disposition": True, "record_content": "已予危急值处理。"},
            "non_compliant",
            "threshold_exceeded",
            8.0,
        ),
        (
            {"document_id": "CV-EX2", "test_id": "T1", "record_time": "2026-06-01 19:00:00", "first_disposition_time": "2026-06-01 18:00:00", "record_content": "已予危急值处理。"},
            "non_compliant",
            "threshold_exceeded",
            8.0,
        ),
        (
            {"document_id": "CV-EX3", "test_id": "T1", "record_time": "2026-06-01 19:00:00", "record_content": "首次处置时间：2026-06-01 18:00:00，予以补钾处置。"},
            "data_gap",
            "linkage_unresolved",
            9.0,
        ),
        (
            {"document_id": "CV-EX4", "test_id": "T1", "record_time": "2026-06-01 12:00:00", "record_content": "首次危急值处置：已予补钾并复查。"},
            "compliant",
            "requirement_within_threshold",
            2.0,
        ),
    ],
)
async def test_scenario2b_explicit_first_disposition_judged_directly_without_coverage(
    crisis_row, expected_status, expected_reason, expected_hours
):
    sources = {
        "labtest_item_report": [
            {"document_id": "LAB-1", "test_id": "T1", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"}
        ],
        "crisis_value_record": [crisis_row],
    }
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01,), with_unknown_coverage=False)
    res = by_rule[RULE_01]
    assert (res["status"], res["reason_code"]) == (expected_status, expected_reason)
    assert res["customer_display_facts"]["event_results"][0]["interval_hours"] == expected_hours


@pytest.mark.asyncio
async def test_scenario4_no_disposition_is_data_gap_source_empty_while_060402_stays_non_compliant():
    sources = {
        "labtest_master": [{"test_id": "T1", "labtest_subject": "电解质"}],
        "labtest_item_report": [
            {"document_id": "LAB-1", "test_id": "T1", "item_name": "血钾", "abnormal_indicator": "PH", "report_time": "2026-06-01 10:00:00"}
        ],
        "crisis_value_record": [],
        "daily_course_record": [],
    }
    _, by_rule_cov = await _run_pilot_pipeline(
        sources=sources,
        rule_ids=(RULE_01, RULE_02),
        unavailable={"senior_course_record"},
        with_unknown_coverage=True,
    )
    r1 = by_rule_cov[RULE_01]
    assert (r1["status"], r1["reason_code"]) == ("data_gap", "candidate_scope_incomplete")
    assert "血钾" in r1["findings"]
    assert "2026-06-01 10:00:00" in r1["findings"]
    assert "本次材料中未见对应处置记录" in r1["findings"]
    # 非试点 06-04-02 在未知同步覆盖下保持资料不足（candidate_scope_incomplete / source_readiness_unproven）
    assert by_rule_cov[RULE_02]["status"] == "data_gap"
    assert by_rule_cov[RULE_02]["reason_code"] in {"candidate_scope_incomplete", "source_readiness_unproven"}

    _, by_rule_direct = await _run_pilot_pipeline(
        sources=sources,
        rule_ids=(RULE_01, RULE_02),
        with_unknown_coverage=False,
    )
    # #05 B：覆盖已证且确认完全无处置记录 -> 06-04-02 主责判违规，06-04-01 关联免重扣判 not_applicable。
    assert (by_rule_direct[RULE_01]["status"], by_rule_direct[RULE_01]["reason_code"]) == (
        "not_applicable",
        "eligibility_not_met",
    )
    assert (by_rule_direct[RULE_02]["status"], by_rule_direct[RULE_02]["reason_code"]) == (
        "non_compliant",
        "required_document_missing",
    )


@pytest.mark.asyncio
async def test_scenario4_immature_window_is_not_applicable():
    sources = {
        "labtest_master": [{"test_id": "T1", "labtest_subject": "电解质"}],
        "labtest_item_report": [
            {"document_id": "LAB-1", "test_id": "T1", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"}
        ],
        "crisis_value_record": [],
    }
    _, by_rule = await _run_pilot_pipeline(
        sources=sources,
        rule_ids=(RULE_01,),
        created_at="2026-06-01T14:00:00+08:00",
        evaluation_as_of_date="2026-06-01",
    )
    assert (by_rule[RULE_01]["status"], by_rule[RULE_01]["reason_code"]) == (
        "not_applicable",
        "evaluation_window_not_mature",
    )


@pytest.mark.asyncio
async def test_scenario5_multiple_critical_values_ambiguous_linkage():
    sources = {
        "labtest_item_report": [
            {"document_id": "LAB-K", "test_id": "TK", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"},
            {"document_id": "LAB-NA", "test_id": "TNA", "item_name": "血钠", "abnormal_indicator": "PH", "report_time": "2026-06-01 11:00:00"},
        ],
        "crisis_value_record": [
            {"document_id": "CV-AMB", "record_time": "2026-06-01 12:00:00", "record_content": "已对本次危急值处置。"}
        ],
    }
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01,))
    res = by_rule[RULE_01]
    assert (res["status"], res["reason_code"]) == ("data_gap", "association_failed")
    assert "血钾" in res["findings"] and "血钠" in res["findings"]
    assert "2026-06-01 10:00:00" in res["findings"] and "2026-06-01 11:00:00" in res["findings"]


@pytest.mark.asyncio
async def test_scenario6_zero_critical_values_query_error_and_truncated():
    # 0 PL/PH critical values under coverage="unknown"
    reduced_na, by_rule_na = await _run_pilot_pipeline(
        sources={
            "labtest_item_report": [
                {"document_id": "LAB-N", "test_id": "TN", "item_name": "血钾", "abnormal_indicator": "N", "report_time": "2026-06-01 10:00:00"}
            ],
            "crisis_value_record": [],
        },
        rule_ids=(RULE_01,),
    )
    assert (by_rule_na[RULE_01]["status"], by_rule_na[RULE_01]["reason_code"]) == ("not_applicable", "trigger_absent_complete")
    assert "本次材料中未见" in by_rule_na[RULE_01]["findings"]
    assert reduced_na[0].final_state.value == "not_applicable"
    assert reduced_na[0].reason_code == "trigger_absent_complete"

    # Query error -> technical_error / source_query_error
    _, by_rule_err = await _run_pilot_pipeline(
        sources={
            "labtest_item_report": [
                {"document_id": "LAB-1", "test_id": "T1", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"}
            ]
        },
        rule_ids=(RULE_01,),
        query_errors={"crisis_value_record"},
    )
    assert (by_rule_err[RULE_01]["status"], by_rule_err[RULE_01]["reason_code"]) == ("technical_error", "source_query_error")
    assert "本次读取失败" in by_rule_err[RULE_01]["findings"]

    # Truncated -> data_gap / source_truncated
    _, by_rule_trunc = await _run_pilot_pipeline(
        sources={
            "labtest_item_report": [
                {"document_id": "LAB-1", "test_id": "T1", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"}
            ],
            "crisis_value_record": [
                {"document_id": "CV-OTHER", "record_time": "2026-06-01 11:00:00", "record_content": "一般护理巡视记录。"}
            ],
        },
        rule_ids=(RULE_01,),
        truncated={"crisis_value_record"},
    )
    assert (by_rule_trunc[RULE_01]["status"], by_rule_trunc[RULE_01]["reason_code"]) == ("data_gap", "source_truncated")
    assert "读取结果截断" in by_rule_trunc[RULE_01]["findings"]


@pytest.mark.asyncio
async def test_sqlite_capture_projects_report_id_test_id_and_first_disposition_fields(monkeypatch):
    for required in ("report_id", "test_id", "first_disposition_time", "is_first_disposition"):
        assert required in reader._SNAPSHOT_SOURCE_FIELDS["crisis_value_record"]

    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    lab_table = Table(
        "labtest_item_report",
        metadata,
        Column("id", String, primary_key=True),
        Column("institute_id", String),
        Column("patient_id", String),
        Column("visit_id", String),
        Column("document_id", String),
        Column("test_id", String),
        Column("item_name", String),
        Column("result", String),
        Column("abnormal_indicator", String),
        Column("report_time", String),
    )
    crisis_table = Table(
        "crisis_value_record",
        metadata,
        Column("id", String, primary_key=True),
        Column("institute_id", String),
        Column("patient_id", String),
        Column("visit_id", String),
        Column("document_id", String),
        Column("report_id", String),
        Column("test_id", String),
        Column("record_time", String),
        Column("first_disposition_time", String),
        Column("is_first_disposition", String),
        Column("document_title", String),
        Column("record_content", String),
    )
    metadata.create_all(engine)
    inst, pat, vis = "INST-SQL", "PAT-SQL", "VIS-SQL"
    with engine.begin() as conn:
        conn.execute(
            insert(lab_table).values(
                id="L-1",
                institute_id=inst,
                patient_id=pat,
                visit_id=vis,
                document_id="LAB-SQL-1",
                test_id="TEST-100",
                item_name="血钾",
                result="2.5",
                abnormal_indicator="PL",
                report_time="2026-06-01 10:00:00",
            )
        )
        conn.execute(
            insert(crisis_table).values(
                id="C-1",
                institute_id=inst,
                patient_id=pat,
                visit_id=vis,
                document_id="CV-SQL-1",
                report_id="REP-100",
                test_id="TEST-100",
                record_time="2026-06-01 19:00:00",
                first_disposition_time="2026-06-01 18:00:00",
                is_first_disposition="true",
                document_title="危急值处置记录",
                record_content="已予补钾处置。",
            )
        )

    bundle_assembly = reader.bundle_assembly
    table_columns = {
        "labtest_item_report": [c.name for c in lab_table.columns],
        "crisis_value_record": [c.name for c in crisis_table.columns],
    }
    monkeypatch.setattr(bundle_assembly, "_source_engine", lambda _schema: engine)
    monkeypatch.setattr(bundle_assembly, "_get_table_columns", lambda _s, t: table_columns.get(t, ()))
    monkeypatch.setattr(bundle_assembly, "_qualified_table", lambda _s, t: bundle_assembly._quote_ident(t))
    monkeypatch.setattr(reader, "_case_source_schema", lambda **_kw: "main")
    monkeypatch.setattr(snapshot_ctx, "source_binding", lambda _identity: "sqlite-capture-binding")

    try:
        with engine.begin() as conn:
            state: dict[str, Any] = {
                "identity": [inst, pat, vis],
                "binding": "sqlite-capture-binding",
                "schema": "main",
                "engine": engine,
                "connection": conn,
                "columns": dict(table_columns),
                "tables": {},
                "queries": {},
            }
            args = {"institute_id": inst, "patient_id": pat, "visit_id": vis, "source_schema": "main"}
            catalog = reader.capture_source_catalog()
            with snapshot_ctx.recording(state):
                rows_res = reader.read_luxian_0609_snapshot_source_rows(source_key="crisis_value_record", **args)
                assert rows_res.rows[0]["report_id"] == "REP-100"
                assert rows_res.rows[0]["test_id"] == "TEST-100"
                assert rows_res.rows[0]["first_disposition_time"] == "2026-06-01 18:00:00"
                assert rows_res.rows[0]["is_first_disposition"] == "true"
                for key in catalog["snapshot_source_keys"]:
                    try:
                        reader.read_luxian_0609_snapshot_source_rows(source_key=key, **args)
                    except (reader.SourceEvidenceUnavailable, reader.SourceEvidenceQueryError):
                        pass

        captured_with_cov = {k: v for k, v in state.items() if k not in {"engine", "connection"}}
        captured_no_cov = {k: v for k, v in captured_with_cov.items() if k != "automatic_material"}

        async def _eval_frozen(frozen_state: Mapping[str, Any]) -> dict[str, Any]:
            with snapshot_ctx.activate(frozen_state):
                session = build_luxian_0609_evidence_read_session(
                    selected_rule_ids=(RULE_01,),
                    institute_id=inst,
                    patient_id=pat,
                    visit_id=vis,
                    source_schema="main",
                    created_at="2026-06-03T12:00:00+08:00",
                )
                execution = await execute_luxian_0609_native_extended_document_rules(
                    rule_ids=(RULE_01,),
                    decision_rule_ids=(RULE_01,),
                    evidence_snapshot=session.snapshot,
                    evidence_materials=session.materials,
                    llm_client=None,
                )
                reduced = bind_and_reduce_luxian_0609_rule_decisions(
                    decisions=execution.decisions,
                    expected_rule_ids=(RULE_01,),
                    snapshot=session.snapshot,
                    evidence_materials=session.materials,
                )
                canonical = aggregate_luxian_0609_results(
                    wrapper_rules=[{"rule_id": RULE_01}],
                    execution_results=[],
                    reduced_decisions=reduced,
                    delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
                    customer_display_facts=execution.customer_display_facts,
                    audit_context={"evidence_snapshot": session.snapshot, "evidence_materials": session.materials},
                )
            return canonical[0]

        res_cov = await _eval_frozen(captured_with_cov)
        res_no_cov = await _eval_frozen(captured_no_cov)
        assert (res_cov["status"], res_cov["reason_code"]) == ("non_compliant", "threshold_exceeded")
        assert res_cov["customer_display_facts"]["actual_interval_hours"] == [8.0]
        assert res_cov["findings"] == res_no_cov["findings"]
        assert res_cov["customer_display_facts"] == res_no_cov["customer_display_facts"]
    finally:
        engine.dispose()


def test_scenario7_non_pilot_rules_keep_existing_coverage_guard():
    scopes = {
        "inpat_registration": _unknown_scope(status="empty_unconfirmed", row_count=0),
        "admission_record": _unknown_scope(status="empty_unconfirmed", row_count=0),
        "daily_course_record": _unknown_scope(status="empty_unconfirmed", row_count=0),
        "senior_course_record": _unknown_scope(status="empty_unconfirmed", row_count=0),
        "inpat_nondrug_order": _unknown_scope(status="empty_unconfirmed", row_count=0),
    }

    def _read_empty(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        return SnapshotSourceRows.create(
            source_key=key,
            rows=(),
            truncated=False,
            limit_rows=200,
            material_scope=scopes.get(key) or _unknown_scope(status="empty_unconfirmed", row_count=0),
        )

    with snapshot_ctx.activate({"automatic_material": {"protocol": auto_scope.PROTOCOL, "sources": scopes}}):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-02-01-03",),
            institute_id="INST-01",
            patient_id="PAT-01",
            visit_id="VIS-01",
            source_schema="cdm",
            created_at="2026-06-03T12:00:00+08:00",
            row_reader=_read_empty,
        )
        snapshot_fact_refs = tuple(
            obs.snapshot_ref.removeprefix("sha256:")
            for obs in session.snapshot.observations
            if obs.source_key == "daily_course_record"
        )
        decision = RuleDecision(
            rule_id="LX0609-02-01-03",
            snapshot_hash=session.snapshot.snapshot_hash,
            applicability=ApplicabilityState.NOT_APPLICABLE,
            evidence_state=EvidenceState.SUFFICIENT,
            qc_direction=QcDirection.UNKNOWN,
            reason_code="trigger_absent_complete",
            fact_refs=snapshot_fact_refs,
            evaluator_version="1.0",
            confidence=None,
            criterion_results=(),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=("LX0609-02-01-03",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert reduced[0].final_state.value == "data_gap"
    assert reduced[0].reason_code == "source_readiness_unproven"


@pytest.mark.parametrize(
    ("row", "expected_dt", "expected_first"),
    [
        # 反例：不确定 / 未实施 / 计划词 / 缺少有效时间的“首次处置时间”，均不得误判明确首次处置
        ({"record_content": "首次处置时间不详。已予补钾处理。"}, datetime(2026, 6, 1, 18, 0), False),
        ({"record_content": "首次处置尚未实施，计划复查。"}, datetime(2026, 6, 1, 18, 0), False),
        ({"record_content": "首次处置，尚未实施。"}, datetime(2026, 6, 1, 18, 0), False),
        ({"record_content": "首次处置时间待确认，拟进一步处理。"}, datetime(2026, 6, 1, 18, 0), False),
        ({"record_content": "首次有效处置时间："}, datetime(2026, 6, 1, 18, 0), False),
        ({"record_content": "未记录首次有效处置时间。"}, datetime(2026, 6, 1, 18, 0), False),
        ({"document_title": "首次危急值处置记录（待确认）", "record_content": ""}, datetime(2026, 6, 1, 18, 0), False),
        # 正例：显式时间 / 明确肯定已完成首次处置 / 无否定标题
        ({"record_content": "首次有效处置时间 18:00"}, datetime(2026, 6, 1, 18, 0), True),
        ({"record_content": "首次有效处置时间：2026-06-01 18:00"}, datetime(2026, 6, 1, 18, 0), True),
        ({"record_content": "本次为首次危急值处置，已予补钾。"}, datetime(2026, 6, 1, 19, 0), True),
        ({"record_content": "已完成首次有效处置，拟2小时后复查电解质。"}, datetime(2026, 6, 1, 19, 0), True),
        ({"record_content": "首次危急值处置已实施。"}, datetime(2026, 6, 1, 19, 0), True),
        ({"document_title": "首次危急值处置记录", "record_content": "已予补钾处置。"}, datetime(2026, 6, 1, 19, 0), True),
    ],
)
def test_p1_extract_explicit_first_disposition_unknown_and_planned_guards(
    row: dict[str, Any], expected_dt: datetime, expected_first: bool
) -> None:
    from app.services.luxian_0609.extended_document_critical_value import (
        extract_explicit_first_disposition,
    )

    row_time = datetime(2026, 6, 1, 19, 0) if expected_first and "18:00" not in str(row) else datetime(2026, 6, 1, 18, 0)
    if "首次有效处置时间 18:00" in str(row) or "2026-06-01 18:00" in str(row):
        row_time = datetime(2026, 6, 1, 19, 0)
    disp_dt, is_first, _ = extract_explicit_first_disposition(row, row_time)
    assert is_first is expected_first
    assert disp_dt == expected_dt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record_content", "expected_reason", "expected_outcome"),
    [
        ("首次处置时间不详。已予补钾处理。", "linkage_unresolved", "late_disposition_unconfirmed"),
        ("首次处置尚未实施，计划复查。", "candidate_scope_incomplete", "unhandled"),
        ("首次处置，尚未实施。", "candidate_scope_incomplete", "unhandled"),
    ],
)
async def test_p1_unknown_or_planned_first_disposition_stays_data_gap_in_pipeline(
    record_content: str, expected_reason: str, expected_outcome: str
) -> None:
    sources = {
        "labtest_item_report": [
            {"document_id": "LAB-1", "test_id": "T1", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"}
        ],
        "crisis_value_record": [
            {"document_id": "CV-18", "test_id": "T1", "record_time": "2026-06-01 18:00:00", "record_content": record_content}
        ],
    }
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01,))
    res = by_rule[RULE_01]
    assert (res["status"], res["reason_code"]) == ("data_gap", expected_reason)
    assert res["customer_display_facts"]["event_results"][0]["outcome"] == expected_outcome
    assert res["customer_display_facts"]["event_results"][0]["event_status"] == "data_gap"


@pytest.mark.asyncio
async def test_p1_two_keys_conflict_on_disposition_row_becomes_association_failed() -> None:
    # 同一处置行 report_id 指向血钾(R-A) 且 test_id 指向血钠(T-B) -> 冲突，不得将超时归给血钾
    sources = {
        "labtest_item_report": [
            {"document_id": "LAB-A", "report_id": "R-A", "test_id": "T-A", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 08:00:00"},
            {"document_id": "LAB-B", "report_id": "R-B", "test_id": "T-B", "item_name": "血钠", "abnormal_indicator": "PH", "report_time": "2026-06-01 09:00:00"},
        ],
        "crisis_value_record": [
            {
                "document_id": "CV-CONFLICT",
                "report_id": "R-A",
                "test_id": "T-B",
                "record_time": "2026-06-01 16:00:00",
                "is_first_disposition": True,
                "record_content": "首次危急值处置。",
            }
        ],
    }
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01, RULE_02))
    for rid in (RULE_01, RULE_02):
        res = by_rule[rid]
        assert (res["status"], res["reason_code"]) == ("data_gap", "association_failed")
        outcomes = [ev["outcome"] for ev in res["customer_display_facts"]["event_results"]]
        assert outcomes == ["association_failed", "association_failed"]
    assert "关键标识（如报告号与检验号）可能存在冲突或归属未确认" in by_rule[RULE_01]["findings"]
    assert "血钾" in by_rule[RULE_01]["findings"] and "血钠" in by_rule[RULE_01]["findings"]


@pytest.mark.asyncio
async def test_mixed_confirmed_overdue_and_late_unconfirmed_splits_doctor_and_admin_copy() -> None:
    from app.services.luxian_0609.customer_renderer import critical_value_admin_pending_summary

    sources = {
        "labtest_item_report": [
            {"document_id": "LAB-A", "report_id": "R-A", "test_id": "T-A", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 08:00:00"},
            {"document_id": "LAB-B", "report_id": "R-B", "test_id": "T-B", "item_name": "血钠", "abnormal_indicator": "PH", "report_time": "2026-06-01 09:00:00"},
        ],
        "crisis_value_record": [
            {"document_id": "CV-A", "report_id": "R-A", "test_id": "T-A", "record_time": "2026-06-01 16:00:00", "is_first_disposition": True, "record_content": "首次危急值处置。"},
            {"document_id": "CV-B", "report_id": "R-B", "test_id": "T-B", "record_time": "2026-06-01 18:00:00", "record_content": "已予纠钠处置。"},
        ],
    }
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01,))
    res = by_rule[RULE_01]
    assert (res["status"], res["reason_code"]) == ("non_compliant", "threshold_exceeded")
    by_item = {ev["critical_item_names"][0]: ev for ev in res["customer_display_facts"]["event_results"]}
    assert by_item["血钾"]["outcome"] == "overdue"
    assert by_item["血钾"]["interval_hours"] == 8.0
    assert by_item["血钠"]["outcome"] == "late_disposition_unconfirmed"
    assert by_item["血钠"]["interval_hours"] == 9.0
    # 医生端可见 findings 只展示已确认的血钾超时，不混入血钠待核项
    assert res["findings"] == "危急值项目：血钾；报告时间：2026-06-01 08:00:00；处置时间：2026-06-01 16:00:00；实际间隔 8 小时，规定时限 6 小时。"
    assert "血钠" not in res["findings"]
    assert "首次有效处置时间未确认" not in res["findings"]
    assert "请复核" not in res["findings"]
    # 管理员待复核补充摘要完整保留血钠待核线索
    pending = critical_value_admin_pending_summary(res["customer_display_facts"])
    assert pending is not None
    assert "另有待复核项：" in pending
    assert "血钠" in pending
    assert "9 小时" in pending
    assert "首次有效处置时间未确认" in pending


@pytest.mark.parametrize(
    ("scope_gap_kind", "expected_error_phrase"),
    [
        ("exam_master_query_error", "检查执行清单（exam_master）本次读取失败，暂无法确认住院期间全部应查项目是否齐全。"),
        ("report_source_query_error", "检查报告来源（exam_item_report）本次读取失败，暂无法确认全部检查报告是否齐全。"),
        ("order_source_query_error", "检查医嘱来源本次读取失败，暂无法确认全部已开立检查是否齐全。"),
    ],
)
def test_060103_technical_error_preserves_read_reports_and_gap_source_in_renderer(
    scope_gap_kind: str, expected_error_phrase: str
) -> None:
    from app.services.luxian_0609.customer_renderer import handbook_customer_message

    facts_with_read = {
        "event_count": 1,
        "review_scope_complete": False,
        "scope_gap_kind": scope_gap_kind,
        "event_results": [
            {
                "event_name": "头颅CT",
                "event_status": "compliant",
                "issue_kind": "report_present",
                "report_result": "合成报告内容",
                "report_time": "2026-06-01 10:00:00",
            }
        ],
        "non_target_reports": [
            {
                "exam_name": "肌骨彩超",
                "exam_type": "US",
                "report_status": "formal_report",
                "report_result": "右肩关节未见撕裂",
                "report_time": "2026-06-01 11:00:00",
            }
        ],
    }
    rendered = handbook_customer_message(
        rule_id="LX0609-06-01-03",
        status="technical_error",
        facts=facts_with_read,
    )
    assert rendered is not None
    findings, evidence, suggestion = rendered
    assert "本次材料中已见 1 份头颅CT正式报告（检查结果：合成报告内容）" in findings
    assert "肌骨彩超" in findings
    assert expected_error_phrase in findings
    assert "头颅CT" in evidence
    assert "排查数据源查询故障" in suggestion

    rendered_empty = handbook_customer_message(
        rule_id="LX0609-06-01-03",
        status="technical_error",
        facts={
            "event_count": 0,
            "review_scope_complete": False,
            "scope_gap_kind": scope_gap_kind,
            "event_results": [],
        },
    )
    assert rendered_empty is not None
    assert rendered_empty[0] == expected_error_phrase


def _fake_generate_response(
    content: str,
    *,
    prompt_tokens: int = 12,
    completion_tokens: int = 8,
    api_time: float = 0.015,
) -> dict[str, Any]:
    return {
        "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
        "_api_time": api_time,
    }


class _ScriptedFakeLlmClient:
    def __init__(self, responses: list[Any], *, model: str = "fake-cv-model") -> None:
        self._responses = list(responses)
        self.model = model
        self.calls: list[str] = []

    async def generate(self, prompt: str, **_kwargs: Any) -> Any:
        self.calls.append(prompt)
        if not self._responses:
            raise AssertionError("unexpected extra LLM call")
        next_item = self._responses.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item


def _llm_json_doc(
    *,
    document_ref: str = "cv1",
    execution_state: str,
    first_disposition_state: str = "unknown",
    quote: str | None = None,
    disposition_time_quote: str | None = None,
    first_basis_quote: str | None = None,
) -> str:
    import json
    from app.services.luxian_0609.extended_document.critical_value_disposition_extraction import (
        LEGACY_SCHEMA_VERSION, SCHEMA_VERSION,
    )

    if first_basis_quote is not None:
        return json.dumps({
            "schema_version": SCHEMA_VERSION,
            "documents": [{"document_ref": document_ref, "events": [{
                "execution_state": execution_state,
                "first_disposition_state": first_disposition_state,
                "quote": quote,
                "disposition_time_quote": disposition_time_quote,
                "first_basis_quote": first_basis_quote,
            }]}],
        }, ensure_ascii=False)
    return json.dumps(
        {
            "schema_version": LEGACY_SCHEMA_VERSION,
            "documents": [
                {
                    "document_ref": document_ref,
                    "execution_state": execution_state,
                    "first_disposition_state": first_disposition_state,
                    "quote": quote,
                    "disposition_time_quote": disposition_time_quote,
                }
            ],
        },
        ensure_ascii=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "record_time", "record_content"),
    [
        (
            "首次危急值处置记录",
            "2026-06-01 18:00:00",
            "12:00 血钾 2.8 已补钾。首次危急值处置时间 12:00",
        ),
        (
            "首次危急值处置记录",
            "2026-06-01 18:00:00",
            "12:00 已予补钾处理",
        ),
    ],
)
async def test_a07_a08_content_overrides_document_title_first_disposition(
    title: str, record_time: str, record_content: str
) -> None:
    sources = {
        "labtest_item_report": [
            {
                "document_id": "LAB-1",
                "test_id": "T1",
                "item_name": "血钾",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 10:00:00",
            }
        ],
        "crisis_value_record": [
            {
                "document_id": "CV-A07",
                "test_id": "T1",
                "document_title": title,
                "record_time": record_time,
                "record_content": record_content,
            }
        ],
    }
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01, RULE_02))
    r01 = by_rule[RULE_01]
    assert (r01["status"], r01["reason_code"]) == ("data_gap", "linkage_unresolved")
    ev0 = r01["customer_display_facts"]["event_results"][0]
    assert ev0["record_time"] == record_time and "disposition_time" not in ev0
    assert ev0["interval_hours"] == 8.0
    assert ev0["outcome"] == "late_disposition_unconfirmed"
    assert by_rule[RULE_02]["status"] == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record_time", "record_content"),
    [
        ("2026-06-01 12:00:00", "已通知医师，拟复查，未予处置"),
        ("2026-06-01 18:00:00", "计划复查血钾，尚未处置"),
    ],
)
async def test_a09_a10_unperformed_or_planned_never_treated_as_performed(
    record_time: str, record_content: str
) -> None:
    sources = {
        "labtest_item_report": [
            {
                "document_id": "LAB-1",
                "test_id": "T1",
                "item_name": "血钾",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 10:00:00",
            }
        ],
        "crisis_value_record": [
            {
                "document_id": "CV-UNPERF",
                "test_id": "T1",
                "record_time": record_time,
                "record_content": record_content,
            }
        ],
    }
    _, by_rule = await _run_pilot_pipeline(
        sources=sources, rule_ids=(RULE_01, RULE_02), with_unknown_coverage=False
    )
    # A01 P0：仅“拟复查/未予处置/尚未处置”不得被当成已处置合规，06-04-02 判不合规、06-04-01 判不适用。
    r01 = by_rule[RULE_01]
    assert (r01["status"], r01["reason_code"]) == ("not_applicable", "eligibility_not_met")
    assert by_rule[RULE_02]["status"] == "non_compliant"
    assert not by_rule[RULE_02]["customer_display_facts"]["disposition_times"]


@pytest.mark.asyncio
async def test_a14_unhandled_event_status_is_data_gap_on_060401_and_non_compliant_on_060402() -> None:
    sources = {
        "labtest_item_report": [
            {
                "document_id": "LAB-1",
                "test_id": "T1",
                "item_name": "血钾",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 08:00:00",
            },
            {
                "document_id": "LAB-2",
                "test_id": "T2",
                "item_name": "血钠",
                "abnormal_indicator": "PH",
                "report_time": "2026-06-01 09:00:00",
            },
        ],
        "crisis_value_record": [
            {
                "document_id": "CV-1",
                "test_id": "T1",
                "record_time": "2026-06-01 10:00:00",
                "record_content": "已予补钾处理",
            }
        ],
    }
    _, by_rule = await _run_pilot_pipeline(
        sources=sources, rule_ids=(RULE_01, RULE_02), with_unknown_coverage=False
    )
    ev01 = by_rule[RULE_01]["customer_display_facts"]["event_results"]
    assert ev01[0]["outcome"] == "timely"
    assert ev01[0]["event_status"] == "compliant"
    assert ev01[1]["outcome"] == "unhandled"
    assert ev01[1]["event_status"] == "data_gap"
    ev02 = by_rule[RULE_02]["customer_display_facts"]["event_results"]
    assert ev02[1]["outcome"] == "unhandled"
    assert ev02[1]["event_status"] == "non_compliant"


@pytest.mark.asyncio
async def test_a15_input_row_order_swap_produces_identical_conclusion_and_evidence() -> None:
    lab_rows = [
        {
            "document_id": "LAB-2",
            "report_id": "R2",
            "test_id": "T2",
            "item_name": "血钙", "result": "1.2",
            "abnormal_indicator": "PL",
            "report_time": "2026-06-01 09:00:00",
        },
        {
            "document_id": "LAB-1",
            "report_id": "R1",
            "test_id": "T1",
            "item_name": "血钾",
            "abnormal_indicator": "PH",
            "report_time": "2026-06-01 08:00:00",
        },
        {
            "document_id": "LAB-1B",
            "report_id": "R1",
            "test_id": "T1",
            "item_name": "肌酐",
            "abnormal_indicator": "PH",
            "report_time": "2026-06-01 08:00:00",
        },
    ]
    crisis_rows = [
        {
            "document_id": "CV-18",
            "report_id": "R1",
            "record_time": "2026-06-01 18:00:00",
            "record_content": "复测血钾后继续随访",
        },
        {
            "document_id": "CV-10",
            "report_id": "R1",
            "record_time": "2026-06-01 10:00:00",
            "record_content": "已予降钾治疗",
        },
    ]
    course_rows = [
        {
            "document_id": "DC-2",
            "record_time": "2026-06-01 19:00:00",
            "document_title": "日常病程记录",
            "record_content": "继续观察。",
        },
        {
            "document_id": "DC-1",
            "record_time": "2026-06-01 11:00:00",
            "document_title": "危急值处理记录",
            "record_content": "患者血钙 1.2 PL，已予静推葡萄糖酸钙处理。",
        },
    ]
    forward_exec: list[Any] = []
    reverse_exec: list[Any] = []
    def _a15_client():
        return _ScriptedFakeLlmClient(
            [
                _fake_generate_response(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "event_id": "E1",
                                    "status": "matched",
                                    "doc_id": "D1",
                                    "evidence_quote": "患者血钙 1.2 PL，已予静推葡萄糖酸钙处理",
                                }
                            ]
                        },
                        ensure_ascii=False,
                    )
                )
            ]
        )

    forward_reduced, forward_by_rule = await _run_pilot_pipeline(
        sources={
            "labtest_item_report": list(lab_rows),
            "crisis_value_record": list(crisis_rows),
            "daily_course_record": list(course_rows),
        },
        rule_ids=(RULE_01, RULE_02),
        llm_client=_a15_client(),
        execution_out=forward_exec,
    )
    reverse_reduced, reverse_by_rule = await _run_pilot_pipeline(
        sources={
            "labtest_item_report": list(reversed(lab_rows)),
            "crisis_value_record": list(reversed(crisis_rows)),
            "daily_course_record": list(reversed(course_rows)),
        },
        rule_ids=(RULE_01, RULE_02),
        llm_client=_a15_client(),
        execution_out=reverse_exec,
    )
    for rid in (RULE_01, RULE_02):
        for key in ("status", "reason_code", "customer_display_facts", "findings", "evidence", "suggestion"):
            assert forward_by_rule[rid][key] == reverse_by_rule[rid][key], f"{rid}.{key}"
    assert [
        (d.rule_id, d.final_state if hasattr(d, "final_state") else d.qc_direction.value, d.reason_code)
        for d in forward_reduced
    ] == [
        (d.rule_id, d.final_state if hasattr(d, "final_state") else d.qc_direction.value, d.reason_code)
        for d in reverse_reduced
    ]


@pytest.mark.asyncio
async def test_layer2_fake_llm_performed_cache_and_structured_skip() -> None:
    sources = {
        "labtest_item_report": [
            {
                "document_id": "LAB-1",
                "test_id": "T1",
                "item_name": "血钾",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 10:00:00",
            }
        ],
        "crisis_value_record": [
            {
                "document_id": "CV-LLM-1",
                "test_id": "T1",
                "document_title": "危急值处置记录",
                "record_time": "2026-06-01 18:00:00",
                "record_content": "患者低钾危急值，护理协助于 12:00 予口服氯化钾缓释片（缓存唯一标识K1）。",
            }
        ],
    }
    # A01：含正文的危急值专表必须经 LLM 医学语义核验（使用匹配契约 JSON），纯结构化无正文记录跳过模型。
    client = _ScriptedFakeLlmClient(
        [
            _fake_generate_response(
                json.dumps(
                    {
                        "results": [
                            {
                                "event_id": "E1",
                                "status": "matched",
                                "doc_id": "D1",
                                "evidence_quote": "12:00 予口服氯化钾缓释片",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                prompt_tokens=30,
                completion_tokens=15,
            ),
            _fake_generate_response(
                json.dumps(
                    {
                        "results": [
                            {
                                "event_id": "E1",
                                "status": "matched",
                                "doc_id": "D1",
                                "evidence_quote": "12:00 予口服氯化钾缓释片",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                prompt_tokens=30,
                completion_tokens=15,
            ),
        ],
        model="fake-perf-model",
    )
    executions: list[Any] = []
    _, first_run = await _run_pilot_pipeline(
        sources=sources, rule_ids=(RULE_01,), llm_client=client, execution_out=executions
    )
    assert first_run[RULE_01]["status"] == "data_gap"
    assert first_run[RULE_01]["customer_display_facts"]["event_results"][0]["interval_hours"] == 8.0
    assert executions[0].llm_call_count == 1
    assert executions[0].prompt_tokens == 30 and executions[0].completion_tokens == 15

    _, second_run = await _run_pilot_pipeline(
        sources=sources, rule_ids=(RULE_01,), llm_client=client, execution_out=executions
    )
    assert second_run[RULE_01]["status"] == "data_gap"

    # 纯结构化无正文记录时，即使传入 llm_client 也跳过 LLM（0 次调用）
    structured_sources = {
        "labtest_item_report": sources["labtest_item_report"],
        "crisis_value_record": [
            {
                "document_id": "CV-STRUCT",
                "test_id": "T1",
                "record_time": "2026-06-01 18:00:00",
                "first_disposition_time": "2026-06-01 12:00:00",
                "is_first_disposition": True,
                "record_content": "",
            }
        ],
    }
    strict_unused_client = _ScriptedFakeLlmClient([], model="strict-unused")
    _, struct_run = await _run_pilot_pipeline(
        sources=structured_sources,
        rule_ids=(RULE_01,),
        llm_client=strict_unused_client,
        execution_out=executions,
    )
    assert struct_run[RULE_01]["status"] == "compliant"
    assert executions[2].llm_call_count == 0
    assert len(strict_unused_client.calls) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exec_state", "first_state", "quote", "expected_status", "expected_reason", "expected_outcome"),
    [
        ("unperformed", "unknown", "拟稍后复查电解质再评估", "data_gap", "source_empty", "unperformed_only"),
        ("unknown", "unknown", None, "data_gap", "positive_assertion_not_explicit", "unhandled"),
        ("performed", "not_first", "后续继续密切监测", "data_gap", "linkage_unresolved", "late_disposition_unconfirmed"),
    ],
)
async def test_layer2_fake_llm_semantic_states_and_060402_independence(
    exec_state: str,
    first_state: str,
    quote: str | None,
    expected_status: str,
    expected_reason: str,
    expected_outcome: str,
) -> None:
    content = quote or "已接危急值电话，请示上级医师待后续决定"
    sources = {
        "labtest_item_report": [
            {
                "document_id": "LAB-1",
                "test_id": "T1",
                "item_name": "血钾",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 10:00:00",
            }
        ],
        "crisis_value_record": [
            {
                "document_id": f"CV-{exec_state}-{first_state}",
                "test_id": "T1",
                "record_time": "2026-06-01 18:00:00",
                "record_content": f"{content}（tag={exec_state}-{first_state}）",
            }
        ],
    }
    client = _ScriptedFakeLlmClient(
        [
            _fake_generate_response(
                json.dumps(
                    {
                        "results": [
                            {
                                "event_id": "E1",
                                "status": "matched" if exec_state == "performed" else "not_found",
                                "doc_id": "D1" if exec_state == "performed" else "",
                                "evidence_quote": quote or "" if exec_state == "performed" else "",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            )
        ],
        model=f"fake-sem-{exec_state}-{first_state}",
    )
    _, by_rule = await _run_pilot_pipeline(
        sources=sources, rule_ids=(RULE_01, RULE_02), llm_client=client
    )
    r01 = by_rule[RULE_01]
    assert len(client.calls) == 1
    if exec_state == "performed":
        assert (r01["status"], r01["reason_code"]) == ("data_gap", "linkage_unresolved")
        assert r01["customer_display_facts"]["event_results"][0]["outcome"] == "late_disposition_unconfirmed"
        assert r01["customer_display_facts"]["event_results"][0]["event_status"] == "data_gap"
    else:
        assert r01["status"] == "data_gap"
        assert r01["customer_display_facts"]["event_results"][0]["outcome"] == "unhandled"
        assert r01["customer_display_facts"]["event_results"][0]["event_status"] == "data_gap"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("responses", "expected_reason"),
    [
        (["not valid json", "still invalid"], "model_parse_error"),
        (
            [
                _llm_json_doc(
                    execution_state="performed",
                    first_disposition_state="confirmed",
                    quote="这段文本并不存在于原始正文中",
                ),
                _llm_json_doc(
                    execution_state="performed",
                    first_disposition_state="confirmed",
                    quote="仍然不存在于正文",
                ),
            ],
            "model_invalid_output",
        ),
        ([TimeoutError("llm timed out")], "model_timeout"),
        ([ConnectionError("connection reset")], "model_transport_error"),
    ],
)
async def test_layer2_fake_llm_technical_failures_only_fail_060401_and_keep_060402(
    responses: list[Any], expected_reason: str
) -> None:
    wrapped = [
        _fake_generate_response(item) if isinstance(item, str) else item
        for item in responses
    ]
    sources = {
        "labtest_item_report": [
            {
                "document_id": "LAB-1",
                "test_id": "T1",
                "item_name": "血钾",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 10:00:00",
            }
        ],
        "crisis_value_record": [
            {
                "document_id": "CV-ERR",
                "test_id": "T1",
                "record_time": "2026-06-01 12:00:00",
                "record_content": f"已予补钾处置（err={expected_reason}-{len(wrapped)}）。",
            }
        ],
    }
    client = _ScriptedFakeLlmClient(wrapped, model=f"fake-err-{expected_reason}")
    _, by_rule = await _run_pilot_pipeline(
        sources=sources, rule_ids=(RULE_01, RULE_02), llm_client=client
    )
    # A02 P0：带正文记录的模型调用失败/非法输出/幻觉引文必须 fail-closed 隔离为 technical_error，绝不伪装合规或违规。
    assert client.calls
    assert (by_rule[RULE_01]["status"], by_rule[RULE_01]["reason_code"]) == ("technical_error", expected_reason)
    assert (by_rule[RULE_02]["status"], by_rule[RULE_02]["reason_code"]) == ("technical_error", expected_reason)


def test_critical_value_result_mapping_rejects_mismatched_event_status() -> None:
    from app.services.luxian_0609.critical_value_result_mapping import (
        safe_critical_value_customer_display_facts,
    )

    valid_unhandled = {
        "verification_kind": "critical_value_timeliness_check",
        "critical_item_names": ["血钾"],
        "critical_flags": ["PL"],
        "report_times": ["2026-06-01 10:00:00"],
        "disposition_times": [],
        "threshold_hours": 6,
        "actual_interval_hours": [],
        "event_results": [
            {
                "critical_item_names": ["血钾"],
                "critical_flags": ["PL"],
                "report_time": "2026-06-01 10:00:00",
                "outcome": "unhandled",
                "event_status": "data_gap",
            }
        ],
    }
    assert safe_critical_value_customer_display_facts(rule_id=RULE_01, raw=valid_unhandled) is not None

    forged = {
        **valid_unhandled,
        "event_results": [{**valid_unhandled["event_results"][0], "event_status": "non_compliant"}],
    }
    assert safe_critical_value_customer_display_facts(rule_id=RULE_01, raw=forged) is None


@pytest.mark.asyncio
async def test_phase2a_a14_mixed_overdue_and_unhandled_role_projection() -> None:
    from app.services.luxian_0609.customer_renderer import (
        critical_value_admin_pending_summary,
        project_critical_value_item_for_role,
    )

    sources = {
        "labtest_item_report": [
            {
                "document_id": "LAB-1",
                "test_id": "T1",
                "item_name": "血钾",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 10:00:00",
            },
            {
                "document_id": "LAB-2",
                "test_id": "T2",
                "item_name": "血钠",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 10:00:00",
            },
        ],
        "crisis_value_record": [
            {
                "document_id": "C1",
                "test_id": "T1",
                "record_time": "2026-06-01 18:00:00", "first_disposition_time": "2026-06-01 18:00:00",
                "record_content": "首次有效处置时间：18:00，已予补钾。",
            }
        ],
    }
    _, by_rule = await _run_pilot_pipeline(sources=sources, rule_ids=(RULE_01,))
    raw_item = {
        **by_rule[RULE_01],
        "conclusion": by_rule[RULE_01]["findings"],
        "customer_conclusion": by_rule[RULE_01]["findings"],
        "customer_suggestion": by_rule[RULE_01]["suggestion"],
    }
    assert raw_item["status"] == "non_compliant"
    assert raw_item["reason_code"] == "threshold_exceeded"

    pending = critical_value_admin_pending_summary(raw_item["customer_display_facts"])
    assert pending == "另有待复核项：血钠（报告时间 2026-06-01 10:00:00）：本次材料中未见有效处置记录，请核实。"

    doctor_item = project_critical_value_item_for_role(raw_item, role="doctor")
    assert "admin_pending_summary" not in doctor_item
    assert [ev["critical_item_names"] for ev in doctor_item["customer_display_facts"]["event_results"]] == [["血钾"]]
    assert doctor_item["customer_display_facts"]["critical_value_items"] == ["血钾"]
    assert doctor_item["customer_display_facts"]["disposition_times"] == ["2026-06-01 18:00:00"]
    assert doctor_item["customer_display_facts"]["actual_interval_hours"] == [8.0]
    assert "血钠" not in doctor_item["findings"]
    assert "另有待复核项" not in doctor_item["findings"]
    assert "血钾" in doctor_item["findings"]
    assert "8 小时" in doctor_item["findings"]

    admin_item = project_critical_value_item_for_role(raw_item, role="admin")
    assert admin_item["admin_pending_summary"] == pending
    assert "另有待复核项：血钠" in admin_item["findings"]
    assert "另有待复核项：血钠" in admin_item["conclusion"]
    assert len(admin_item["customer_display_facts"]["event_results"]) == 2
    admin_again = project_critical_value_item_for_role(admin_item, role="admin")
    assert admin_again["findings"].count("另有待复核项：") == 1
    assert "admin_pending_summary" not in raw_item

    # 单纯 unhandled (06-04-01 data_gap) 不应触发管理员混合待复核摘要
    assert (
        critical_value_admin_pending_summary(
            {
                "verification_kind": "critical_value_timeliness_check",
                "event_results": [
                    {
                        "critical_item_names": ["血钠"],
                        "critical_flags": ["PL"],
                        "report_time": "2026-06-01 10:00:00",
                        "outcome": "unhandled",
                        "event_status": "data_gap",
                    }
                ],
            }
        )
        is None
    )


def test_phase2a_role_projection_handles_unperformed_gaps_and_legacy_c10_records() -> None:
    from app.services.luxian_0609.customer_renderer import (
        critical_value_admin_pending_summary,
        project_critical_value_item_for_role,
    )

    mixed_item = {
        "rule_id": RULE_01,
        "status": "non_compliant",
        "reason_code": "threshold_exceeded",
        "findings": "已确认问题：血钾：处置已超过报告后6小时时限。另有血氯的报告时间缺失或无法解析，暂无法核对这些项目的报告后处置。",
        "conclusion": "已确认问题：血钾：处置已超过报告后6小时时限。",
        "suggestion": "请核对并整改上述已确认的危急值处置问题；对另列的报告时间缺口项目，先核查源系统时间及同步情况。",
        "customer_suggestion": "请核对并整改上述已确认的危急值处置问题；对另列的报告时间缺口项目，先核查源系统时间及同步情况。",
        "customer_display_facts": {
            "verification_kind": "critical_value_timeliness_check",
            "critical_item_names": ["血钾", "血钠", "血镁"],
            "critical_flags": ["PL", "PH", "PL"],
            "report_times": ["2026-06-01 08:00:00", "2026-06-01 09:00:00", "2026-06-01 10:00:00"],
            "disposition_times": ["2026-06-01 16:00:00"],
            "actual_interval_hours": [8.0],
            "report_time_gaps": [{"critical_item_names": ["血氯"], "issue": "authoritative_time_missing"}],
            "event_results": [
                {
                    "critical_item_names": ["血钾"],
                    "critical_flags": ["PL"],
                    "report_time": "2026-06-01 08:00:00",
                    "disposition_time": "2026-06-01 16:00:00",
                    "interval_hours": 8.0,
                    "outcome": "overdue",
                    "event_status": "non_compliant",
                },
                {
                    "critical_item_names": ["血钠"],
                    "critical_flags": ["PH"],
                    "report_time": "2026-06-01 09:00:00",
                    "outcome": "unperformed_only",
                    "event_status": "data_gap",
                },
                {
                    "critical_item_names": ["血镁"],
                    "critical_flags": ["PL"],
                    "report_time": "2026-06-01 10:00:00",
                    "disposition_time": "2026-06-01 19:00:00",
                    "interval_hours": 9.0,
                    "outcome": "late_disposition_unconfirmed",
                    "event_status": "data_gap",
                },
            ],
        },
    }
    summary = critical_value_admin_pending_summary(mixed_item["customer_display_facts"])
    assert summary is not None
    assert "血钠（报告时间 2026-06-01 09:00:00）：已见未实施或计划性记录" in summary
    assert "血镁（报告时间 2026-06-01 10:00:00）" in summary
    assert "血氯的报告时间缺失或无法解析" in summary

    doctor_proj = project_critical_value_item_for_role(mixed_item, role="doctor")
    assert "血钠" not in doctor_proj["findings"]
    assert "血镁" not in doctor_proj["findings"]
    assert "血氯" not in doctor_proj["findings"]
    assert doctor_proj["suggestion"] == "请核实危急值首次有效处置超过 6 小时的原因，及时规范危急值报告后处置流程。"
    assert "report_time_gaps" not in doctor_proj["customer_display_facts"]

    # C10 历史旧库记录完全缺 event_results 时，仅做安全字段保留兼容
    legacy_c10 = {
        "rule_id": RULE_01,
        "status": "non_compliant",
        "findings": "危急值项目：血钾；实际间隔 8 小时，规定时限 6 小时。",
        "admin_pending_summary": "legacy",
        "customer_display_facts": {"critical_item_names": ["血钾"], "report_time_gaps": [{"issue": "x"}]},
    }
    legacy_doc = project_critical_value_item_for_role(legacy_c10, role="doctor")
    assert "admin_pending_summary" not in legacy_doc
    assert "report_time_gaps" not in legacy_doc["customer_display_facts"]
    assert legacy_doc["findings"] == legacy_c10["findings"]

    with pytest.raises(ValueError, match="unsupported role"):
        project_critical_value_item_for_role(mixed_item, role="guest")  # type: ignore[arg-type]
