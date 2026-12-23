"""危急值已有处置但时间不可核对的执行、归约、交付回归。"""

import json

import pytest

from test_luxian_0609_native_extended_document_execution import _evaluate_selected
from app.services.luxian_0609_result_aggregator import aggregate_luxian_0609_results
from app.services.luxian_0609.critical_value_result_mapping import (
    validate_published_critical_value_facts,
    critical_value_customer_fact_status_is_valid,
)

RULES = ("LX0609-06-04-01", "LX0609-06-04-02")


async def evaluate(records, extra_items=()):
    rows = {
        "labtest_item_report": (
            {
                "test_id": "REPORT-A",
                "item_name": "血钾",
                "abnormal_indicator": "PH",
                "report_time": "2026-06-01 14:00:00",
            },
            *extra_items,
        ),
        "crisis_value_record": tuple(records),
        "evaluation_context.horizon": (
            {"horizon_datetime": "2026-06-02 12:00:00", "basis": "evaluation_as_of"},
        ),
    }
    snapshot, materials, execution, reduced = await _evaluate_selected(RULES, rows)
    canonical = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": rule} for rule in RULES],
        execution_results=[],
        reduced_decisions=reduced,
        customer_display_facts=execution.customer_display_facts,
        audit_context={"evidence_snapshot": snapshot, "evidence_materials": materials},
    )
    for result in canonical:
        # 模拟保存JSON后回读，经过与保存交付相同的已发布事实校验。
        facts = json.loads(json.dumps(result["customer_display_facts"]))
        valid, published = validate_published_critical_value_facts(
            rule_id=result["rule_id"], raw=facts
        )
        assert valid and published == facts
        assert critical_value_customer_fact_status_is_valid(
            rule_id=result["rule_id"], status=result["status"], safe_facts=facts
        )
    return snapshot, materials, execution, reduced, canonical


def disposition(time, key="REPORT-A"):
    return {
        "test_id": key,
        "record_time": time,
        "record_content": "已复查并完成危急值处置。",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "time,reason",
    [
        (None, "authoritative_time_missing"),
        ("not-a-time", "authoritative_time_missing"),
        ("2026-06-01 13:59:00", "authoritative_time_conflict"),
    ],
)
async def test_documented_disposition_time_gap_survives_delivery(time, reason):
    snapshot, materials, execution, reduced, canonical = await evaluate(
        [disposition(time)]
    )
    reference = materials.document_rows("crisis_value_record", snapshot=snapshot)[0][0]
    for decision, result in zip(reduced, canonical):
        assert decision.final_state.value == result["status"] == "data_gap"
        assert decision.reason_code == result["reason_code"] == reason
        assert "已找到与危急值报告关联的处置记录" in result["findings"]
        assert "未找到" not in result["findings"]
        assert result["customer_display_facts"]["event_results"][0]["outcome"] == reason
    assert all(reference in item.fact_refs for item in execution.decisions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "times,expected",
    [
        # #05 B（MEDQC-611 确认口径）：覆盖已证确认完全无处置记录，由 06-04-02 主责判违规，06-04-01 关联免重扣返回 not_applicable。
        ([], ("not_applicable", "non_compliant")),
        (["2026-06-01 16:00:00"], ("compliant", "compliant")),
        (["2026-06-01 21:00:00"], ("data_gap", "compliant")),
        ([None, "2026-06-01 16:00:00"], ("compliant", "compliant")),
        ([None, "2026-06-01 21:00:00"], ("data_gap", "compliant")),
    ],
)
async def test_disposition_protection_cases(times, expected):
    *_, canonical = await evaluate([disposition(time) for time in times])
    assert tuple(item["status"] for item in canonical) == expected


@pytest.mark.asyncio
async def test_other_report_does_not_cover_missing_time():
    *_, canonical = await evaluate([disposition(None, "OTHER")])
    assert all(
        item["status"] == "data_gap" and item["reason_code"] == "association_failed"
        for item in canonical
    )


@pytest.mark.asyncio
async def test_multiple_events_keep_uncertainty_local():
    *_, canonical = await evaluate(
        [disposition(None), disposition("2026-06-01 16:00:00", "REPORT-B")],
        (
            {
                "test_id": "REPORT-B",
                "item_name": "血钠",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 14:00:00",
            },
        ),
    )
    assert [item["status"] for item in canonical] == ["data_gap", "data_gap"]
    assert [
        event["outcome"]
        for event in canonical[0]["customer_display_facts"]["event_results"]
    ] == ["authoritative_time_missing", "timely"]
    assert [
        event["outcome"]
        for event in canonical[1]["customer_display_facts"]["event_results"]
    ] == ["authoritative_time_missing", "handled"]


@pytest.mark.asyncio
@pytest.mark.parametrize("time", [None, "not-a-time", "2026-06-01 13:59:00"])
async def test_time_gap_survives_canonical_store_roundtrip(time):
    from datetime import datetime
    from sqlalchemy import MetaData, create_engine
    from sqlalchemy.orm import Session
    import app.services.custom_qc_workspace_service as workspace_module
    from app.services.qc_workspace.canonical_result_store import (
        CanonicalResultStore,
        envelope_item_from_rule_result,
    )

    *_, canonical = await evaluate([disposition(time)])
    items = [
        {
            **result,
            "record_id": "V",
            "visit_id": "V",
            "institute_id": "I",
            "patient_id": "P",
        }
        for result in canonical
    ]
    table = workspace_module._record_result_envelopes_table().to_metadata(
        MetaData(), schema=None
    )
    engine = create_engine("sqlite://")
    table.metadata.create_all(engine)
    store = CanonicalResultStore(table)
    try:
        with Session(engine) as db:
            store.replace_for_job(
                db,
                job_row={
                    "id": "J",
                    "created_by": "reviewer",
                    "filters_json": json.dumps(
                        {
                            "rule_set_key": "luxian_0609_qc_v1",
                            "rule_set_version": "2026-06-09",
                        }
                    ),
                },
                items=items,
                now=datetime(2026, 10, 7, 12),
                projector=lambda raw: envelope_item_from_rule_result(
                    raw, hmac_key="test-key"
                ),
                projection_key="test-key",
            )
            db.commit()
            loaded = store.load_selected(
                db,
                root_job_id="J",
                institute_id="I",
                patient_id="P",
                visit_id="V",
                rule_set_key="luxian_0609_qc_v1",
                rule_set_version="2026-06-09",
            )
            assert len(loaded["items"]) == 2
            for original, saved in zip(items, loaded["items"]):
                assert saved["status"] == "data_gap"
                for key in (
                    "reason_code",
                    "customer_display_facts",
                    "findings",
                    "suggestion",
                ):
                    assert saved[key] == original[key]
    finally:
        engine.dispose()


def _d2_item(
    name: str,
    flag: str,
    report_time,
    event_key: str | None,
):
    from app.services.luxian_0609.extended_document_critical_value import (
        CriticalValueItem,
    )

    return CriticalValueItem(
        item_name=name,
        flag_values=(flag,),
        marker_text="",
        display_flag=flag,
        report_time=report_time,
        event_key=event_key,
    )


def _d2_evaluate(items, dispositions, *, rule_ids=("LX0609-06-04-01",)):
    from datetime import date
    from app.services.luxian_0609.extended_document_critical_value import (
        CriticalValueInput,
        evaluate_critical_value_rules,
    )

    outcomes = evaluate_critical_value_rules(
        rule_ids=rule_ids,
        inputs=CriticalValueInput(
            lab_item_error=None,
            crisis_error=None,
            lab_report_count=len(items),
            lab_detail_count=len(items),
            items=tuple(items),
            dispositions=tuple(dispositions),
            evaluation_horizon_date=date(2026, 7, 20),
            disposition_scope_complete=True,
        ),
    )
    return {item.rule_id: item for item in outcomes}


def test_d2_pure_function_table_cases_preserve_confirmed_overdue():
    from datetime import datetime
    from app.services.luxian_0609.extended_document_critical_value import (
        CriticalValueDisposition,
    )

    item_a = _d2_item("血钾A", "PH", datetime(2026, 7, 15, 8, 0), "KA")
    disp_a = CriticalValueDisposition(datetime(2026, 7, 15, 20, 0), "KA", is_first_disposition=True)
    item_b = _d2_item("血钠B", "PL", datetime(2026, 7, 15, 9, 0), "KB")

    # 1. 只有 A：确认超时
    only_a = _d2_evaluate([item_a], [disp_a])["LX0609-06-04-01"]
    assert (only_a.final_state, only_a.reason_code) == (
        "non_compliant",
        "threshold_exceeded",
    )
    assert only_a.display_facts is not None
    assert [e["outcome"] for e in only_a.display_facts["event_results"]] == ["overdue"]
    assert only_a.display_facts["actual_interval_hours"] == [12.0]

    # 2. A + B，B 处置时间为 None：保留 A 超时，B 的时间缺失单独列出
    for ordered_items in ([item_a, item_b], [item_b, item_a]):
        res_none = _d2_evaluate(
            ordered_items,
            [disp_a, CriticalValueDisposition(None, "KB")],
            rule_ids=RULES,
        )
        out_01 = res_none["LX0609-06-04-01"]
        assert (out_01.final_state, out_01.reason_code) == (
            "non_compliant",
            "threshold_exceeded",
        )
        assert out_01.display_facts is not None
        by_name = {
            e["critical_item_names"][0]: e
            for e in out_01.display_facts["event_results"]
        }
        assert by_name["血钾A"]["outcome"] == "overdue"
        assert by_name["血钾A"]["interval_hours"] == 12.0
        assert by_name["血钠B"]["outcome"] == "authoritative_time_missing"
        assert "disposition_time" not in by_name["血钠B"]
        assert out_01.display_facts["actual_interval_hours"] == [12.0]
        assert critical_value_customer_fact_status_is_valid(
            rule_id="LX0609-06-04-01",
            status=out_01.final_state,
            safe_facts=out_01.display_facts,
        )
        # 06-04-02：A 已处置、B 处置时间缺失，仍须保持待核
        out_02 = res_none["LX0609-06-04-02"]
        assert (out_02.final_state, out_02.reason_code) == (
            "data_gap",
            "authoritative_time_missing",
        )

    # 3. A + B，B 处置早于报告（08:30）：保留 A 超时，B 的时间冲突单独列出
    res_early = _d2_evaluate(
        [item_a, item_b],
        [disp_a, CriticalValueDisposition(datetime(2026, 7, 15, 8, 30), "KB")],
        rule_ids=RULES,
    )
    out_01_early = res_early["LX0609-06-04-01"]
    assert (out_01_early.final_state, out_01_early.reason_code) == (
        "non_compliant",
        "threshold_exceeded",
    )
    assert out_01_early.display_facts is not None
    by_name_early = {
        e["critical_item_names"][0]: e
        for e in out_01_early.display_facts["event_results"]
    }
    assert by_name_early["血钾A"]["outcome"] == "overdue"
    assert by_name_early["血钾A"]["interval_hours"] == 12.0
    assert by_name_early["血钠B"]["outcome"] == "authoritative_time_conflict"
    assert "disposition_time" not in by_name_early["血钠B"]
    assert out_01_early.display_facts["actual_interval_hours"] == [12.0]
    assert critical_value_customer_fact_status_is_valid(
        rule_id="LX0609-06-04-01",
        status=out_01_early.final_state,
        safe_facts=out_01_early.display_facts,
    )
    out_02_early = res_early["LX0609-06-04-02"]
    assert (out_02_early.final_state, out_02_early.reason_code) == (
        "data_gap",
        "authoritative_time_conflict",
    )

    # 4. A + B，B 的报告时间为 None（对照组）：保留 A 超时，report_time_gaps 单列 B
    item_b_no_report = _d2_item("血钠B", "PL", None, "KB")
    res_no_report = _d2_evaluate(
        [item_a, item_b_no_report],
        [disp_a],
    )["LX0609-06-04-01"]
    assert (res_no_report.final_state, res_no_report.reason_code) == (
        "non_compliant",
        "threshold_exceeded",
    )
    assert res_no_report.display_facts is not None
    assert res_no_report.display_facts["report_time_gaps"] == [
        {
            "critical_item_names": ["血钠B"],
            "critical_flags": ["PL"],
            "issue": "authoritative_time_missing",
        }
    ]


@pytest.mark.parametrize(
    "case_name,items_spec,dispositions_spec,expected_reason",
    [
        (
            "unkeyed_disposition_with_two_reports",
            [
                ("血钾A", "PH", (2026, 7, 15, 8, 0), "KA"),
                ("血钠B", "PL", (2026, 7, 15, 9, 0), "KB"),
            ],
            [((2026, 7, 15, 20, 0), "KA"), (None, None)],
            "association_failed",
        ),
        (
            "unkeyed_valid_time_disposition_with_two_reports",
            [
                ("血钾A", "PH", (2026, 7, 15, 8, 0), "KA"),
                ("血钠B", "PL", (2026, 7, 15, 9, 0), "KB"),
            ],
            [((2026, 7, 15, 20, 0), "KA"), ((2026, 7, 15, 10, 0), None)],
            "association_failed",
        ),
        (
            "unknown_key_disposition_with_two_reports",
            [
                ("血钾A", "PH", (2026, 7, 15, 8, 0), "KA"),
                ("血钠B", "PL", (2026, 7, 15, 9, 0), "KB"),
            ],
            [((2026, 7, 15, 20, 0), "KA"), (None, "UNKNOWN")],
            "association_failed",
        ),
        (
            "missing_report_key_with_two_reports",
            [
                ("血钾A", "PH", (2026, 7, 15, 8, 0), "KA"),
                ("血钠B", "PL", (2026, 7, 15, 9, 0), None),
            ],
            [((2026, 7, 15, 20, 0), "KA")],
            "association_failed",
        ),
        (
            "same_key_report_time_conflict",
            [
                ("血钾A", "PH", (2026, 7, 15, 8, 0), "KA"),
                ("血钠B", "PL", (2026, 7, 15, 9, 0), "KA"),
            ],
            [((2026, 7, 15, 20, 0), "KA"), (None, "KA")],
            "association_failed",
        ),
        (
            "event_a_own_disposition_time_missing",
            [
                ("血钾A", "PH", (2026, 7, 15, 8, 0), "KA"),
                ("血钠B", "PL", (2026, 7, 15, 9, 0), "KB"),
            ],
            [
                ((2026, 7, 15, 20, 0), "KA"),
                (None, "KA"),
                ((2026, 7, 15, 10, 0), "KB"),
            ],
            "authoritative_time_missing",
        ),
        (
            "event_a_own_disposition_time_conflict",
            [
                ("血钾A", "PH", (2026, 7, 15, 8, 0), "KA"),
                ("血钠B", "PL", (2026, 7, 15, 9, 0), "KB"),
            ],
            [
                ((2026, 7, 15, 20, 0), "KA"),
                ((2026, 7, 15, 7, 30), "KA"),
                ((2026, 7, 15, 10, 0), "KB"),
            ],
            "authoritative_time_conflict",
        ),
    ],
)
def test_d2_ambiguous_attribution_or_incomplete_event_a_stays_data_gap(
    case_name, items_spec, dispositions_spec, expected_reason
):
    from datetime import datetime
    from app.services.luxian_0609.extended_document_critical_value import (
        CriticalValueDisposition,
    )

    items = [
        _d2_item(name, flag, datetime(*ts), key)
        for name, flag, ts, key in items_spec
    ]
    dispositions = [
        CriticalValueDisposition(datetime(*ts) if ts is not None else None, key)
        for ts, key in dispositions_spec
    ]
    outcome = _d2_evaluate(items, dispositions)["LX0609-06-04-01"]
    assert (outcome.final_state, outcome.reason_code) == (
        "data_gap",
        expected_reason,
    ), case_name


def test_d2_preserves_060402_confirmed_unhandled_alongside_sibling_timing_issue():
    from datetime import datetime
    from app.services.luxian_0609.extended_document_critical_value import (
        CriticalValueDisposition,
    )

    item_a = _d2_item("血钾A", "PH", datetime(2026, 7, 15, 8, 0), "KA")
    item_b = _d2_item("血钠B", "PL", datetime(2026, 7, 15, 9, 0), "KB")
    res = _d2_evaluate(
        [item_a, item_b],
        [CriticalValueDisposition(None, "KB")],
        rule_ids=RULES,
    )
    assert (res["LX0609-06-04-02"].final_state, res["LX0609-06-04-02"].reason_code) == (
        "non_compliant",
        "required_document_missing",
    )
    assert (res["LX0609-06-04-01"].final_state, res["LX0609-06-04-01"].reason_code) == (
        "data_gap",
        "authoritative_time_missing",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "b_disp_time,expected_b_outcome,expected_b_phrase",
    [
        (None, "authoritative_time_missing", "处置时间缺失或无法解析"),
        ("2026-06-01 13:30:00", "authoritative_time_conflict", "处置时间早于报告时间"),
    ],
)
async def test_d2_overdue_survives_sibling_disposition_time_issue_through_delivery_and_store(
    b_disp_time, expected_b_outcome, expected_b_phrase
):
    from datetime import datetime
    from sqlalchemy import MetaData, create_engine
    from sqlalchemy.orm import Session
    import app.services.custom_qc_workspace_service as workspace_module
    from app.services.qc_workspace.canonical_result_store import (
        CanonicalResultStore,
        envelope_item_from_rule_result,
    )

    *_, reduced, canonical = await evaluate(
        [
            {**disposition("2026-06-01 22:00:00", "REPORT-A"), "is_first_disposition": True},
            disposition(b_disp_time, "REPORT-B"),
        ],
        (
            {
                "test_id": "REPORT-B",
                "item_name": "血钠",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 14:00:00",
            },
        ),
    )
    assert [item.final_state.value for item in reduced] == ["non_compliant", "data_gap"]
    assert [item["status"] for item in canonical] == ["non_compliant", "data_gap"]
    result_01 = canonical[0]
    assert result_01["reason_code"] == "threshold_exceeded"
    events_01 = result_01["customer_display_facts"]["event_results"]
    assert [e["outcome"] for e in events_01] == ["overdue", expected_b_outcome]
    assert "已确认问题：血钾：处置已超过报告后6小时时限。" in result_01["findings"]
    assert f"另有血钠的{expected_b_phrase}" in result_01["findings"]
    assert not critical_value_customer_fact_status_is_valid(
        rule_id="LX0609-06-04-01",
        status="data_gap",
        safe_facts=result_01["customer_display_facts"],
    )

    # 验证持久化写入和回读完整保留 06-04-01 的 non_compliant 结论与展示事实。
    items = [
        {
            **result,
            "record_id": "V",
            "visit_id": "V",
            "institute_id": "I",
            "patient_id": "P",
        }
        for result in canonical
    ]
    table = workspace_module._record_result_envelopes_table().to_metadata(
        MetaData(), schema=None
    )
    engine = create_engine("sqlite://")
    table.metadata.create_all(engine)
    store = CanonicalResultStore(table)
    try:
        with Session(engine) as db:
            store.replace_for_job(
                db,
                job_row={
                    "id": "J-D2",
                    "created_by": "reviewer",
                    "filters_json": json.dumps(
                        {
                            "rule_set_key": "luxian_0609_qc_v1",
                            "rule_set_version": "2026-06-09",
                        }
                    ),
                },
                items=items,
                now=datetime(2026, 10, 7, 12),
                projector=lambda raw: envelope_item_from_rule_result(
                    raw, hmac_key="test-key"
                ),
                projection_key="test-key",
            )
            db.commit()
            loaded = store.load_selected(
                db,
                root_job_id="J-D2",
                institute_id="I",
                patient_id="P",
                visit_id="V",
                rule_set_key="luxian_0609_qc_v1",
                rule_set_version="2026-06-09",
            )
            by_rule = {item["rule_id"]: item for item in loaded["items"]}
            assert by_rule["LX0609-06-04-01"]["status"] == "non_compliant"
            assert by_rule["LX0609-06-04-01"]["reason_code"] == "threshold_exceeded"
            assert (
                by_rule["LX0609-06-04-01"]["customer_display_facts"]
                == result_01["customer_display_facts"]
            )
            assert by_rule["LX0609-06-04-01"]["findings"] == result_01["findings"]
            assert by_rule["LX0609-06-04-02"]["status"] == "data_gap"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_d2_overdue_with_both_disposition_and_report_time_gaps_survives_delivery():
    *_, reduced, canonical = await evaluate(
        [
            {**disposition("2026-06-01 22:00:00", "REPORT-A"), "is_first_disposition": True},
            disposition(None, "REPORT-B"),
        ],
        (
            {
                "test_id": "REPORT-B",
                "item_name": "血钠",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-01 14:00:00",
            },
            {
                "test_id": "REPORT-C",
                "item_name": "血钙",
                "abnormal_indicator": "PL",
                "report_time": None,
            },
        ),
    )
    assert [item.final_state.value for item in reduced] == ["non_compliant", "data_gap"]
    result_01 = canonical[0]
    assert (result_01["status"], result_01["reason_code"]) == (
        "non_compliant",
        "threshold_exceeded",
    )
    facts_01 = result_01["customer_display_facts"]
    assert [e["outcome"] for e in facts_01["event_results"]] == [
        "overdue",
        "authoritative_time_missing",
    ]
    assert facts_01["report_time_gaps"] == [
        {
            "critical_item_names": ["血钙"],
            "critical_flags": ["PL"],
            "issue": "authoritative_time_missing",
        }
    ]
    assert "血钾：处置已超过报告后6小时时限。" in result_01["findings"]
    assert "血钠的处置时间缺失或无法解析" in result_01["findings"]
    assert "血钙的报告时间缺失或无法解析" in result_01["findings"]
