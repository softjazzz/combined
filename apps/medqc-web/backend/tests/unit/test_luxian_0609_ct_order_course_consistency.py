"""CT医嘱一致性：事件归属、缺口语义及真实族调用/发布合同。"""

from copy import deepcopy
from dataclasses import replace
import json

import pytest

from app.services.luxian_0609 import native_exam_lab_execution as native
from app.services.luxian_0609.ct_order_course_consistency import (
    RULE_ID, REPORT_RULE_ID, COURSE_SOURCES, SCHEMA_VERSION,
    CourseClause, CtReviewInput, build_ct_review_input, build_ct_fact_prompt,
    ct_display_status_matches, ct_fact_response_format, evaluate_ct_review, validate_ct_display_facts,
    CtEvidenceBudgetExceeded,
)
from app.services.luxian_0609.evidence_material import (
    Luxian0609EvidenceMaterialStore, build_material_document_refs, build_material_snapshot_ref,
)
from app.services.luxian_0609.evidence_snapshot import (
    EVIDENCE_SNAPSHOT_SCHEMA_VERSION, Luxian0609EvidenceSnapshot,
    SourceCompleteness, SourceObservation,
)
from app.services.luxian_0609.handbook_exam_lab import (
    HandbookEvent, HandbookFinding, ORDER_SOURCE, build_handbook_ledger,
)
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.luxian_0609.source_registry import (
    SOURCE_REGISTRY_VERSION, resolve_luxian_0609_physical_source_entry,
)


def _event(key="EXAM-001"):
    return HandbookEvent("exam", key, "左膝CT", (("master:1", {"exam_id": key}),),
                         (("order:1", {"order_id": "ORDER-001", "order_name": "左膝CT"}),),
                         (("report:1", {"report_time": "2026-09-01T09:00:00+08:00"}),),
                         True, True, False, True)


def _review(text="本次左膝CT已完成，示骨折。", events=None, complete=True, initial=None):
    return CtReviewInput(tuple(events or (_event(),)), (1,),
                         (CourseClause("C1", "course:1", text, field_path="record_content", end=len(text)),), initial or {}, complete)


def _payload(state="consistent_description", *, clauses=None):
    return {"schema_version": SCHEMA_VERSION,
            "events": [{"event_position": 1, "order_position": 1, "record_state": state,
                        "clause_ids": clauses if clauses is not None else ["C1"]}],
            "unmatched_current_clause_ids": []}


def test_complete_positive_facts_keep_same_event_refs_and_publish_without_text():
    result = evaluate_ct_review(_review(), _payload())
    assert result.status == "compliant"
    assert "course:1" in result.refs
    assert validate_ct_display_facts(result.display_facts) == result.display_facts
    assert "左膝" not in json.dumps(result.display_facts, ensure_ascii=False)
    assert ct_display_status_matches("compliant", result.display_facts)
    assert not ct_display_status_matches("non_compliant", result.display_facts)


def test_uncertain_semantics_is_not_a_clinical_defect():
    assert evaluate_ct_review(_review(), _payload("unknown", clauses=[])).status == "data_gap"


def test_executed_exam_absent_from_complete_course_scope_is_non_compliant():
    """院方口径：病程来源完整而全程未记载已执行检查，判不合规。"""
    result = evaluate_ct_review(_review(), _payload("absent", clauses=[]))
    assert (result.status, result.reason_code) == ("non_compliant", "requirement_violated")
    assert result.display_facts["event_results"][0]["issue_kind"] == "course_record_missing"
    assert validate_ct_display_facts(result.display_facts) == result.display_facts


def test_absent_exam_with_incomplete_course_scope_stays_data_gap():
    result = evaluate_ct_review(_review(complete=False), _payload("absent", clauses=[]))
    assert (result.status, result.reason_code) == ("data_gap", "source_readiness_unproven")


@pytest.mark.parametrize("horizon,expected", [
    ("2026-09-01T20:00:00", ("not_applicable", "evaluation_window_not_mature")),
    ("2026-09-03T00:00:00", ("non_compliant", "requirement_violated")),
])
def test_running_record_absent_course_waits_24_hours_after_report(horizon, expected):
    from datetime import datetime
    review = replace(_review(), horizon_basis="running", horizon=datetime.fromisoformat(horizon))
    payload = _payload("absent", clauses=[])
    result = evaluate_ct_review(review, payload)
    assert (result.status, result.reason_code) == expected
    assert validate_ct_display_facts(result.display_facts) == result.display_facts


@pytest.mark.parametrize("text,expected", [
    ("EXAM-001医嘱为左膝CT，实际完成右膝CT。", "non_compliant"),
    ("ORDER-001医嘱为左膝CT，实际完成右膝CT。", "non_compliant"),
    ("完成右膝CT。", "data_gap"),
    ("EXAM-0012完成右膝CT。", "data_gap"),
])
def test_conflict_cannot_force_association_to_another_exam(text, expected):
    result = evaluate_ct_review(_review(text), _payload("contradictory_description"))
    assert result.status == expected


def test_known_conflict_is_not_hidden_by_an_unrelated_missing_event():
    initial = {2: HandbookFinding("data_gap", "execution_unconfirmed", ("order:2",))}
    review = _review("EXAM-001医嘱为左膝CT，实际右膝CT。", events=(_event(), _event("EXAM-002")), initial=initial)
    result = evaluate_ct_review(review, _payload("contradictory_description"))
    assert result.status == "non_compliant"
    assert [r["event_status"] for r in result.display_facts["event_results"]] == ["non_compliant", "data_gap"]


def test_one_merged_report_described_once_covers_sibling_orders():
    event = replace(_event(), orders=(*_event().orders,
        ("order:2", {"order_id": "ORDER-002", "order_name": "胸部CT"})))
    review = _review(events=(event,))
    payload = _payload()
    with pytest.raises(ValueError, match="incomplete CT fact scope"):
        evaluate_ct_review(review, payload)
    payload["events"].append({"event_position": 1, "order_position": 2,
                              "record_state": "absent", "clause_ids": []})
    result = evaluate_ct_review(review, payload)
    # 用户口径（2026-10-20，1019 C08）：同一事件共用一份报告，病程记载该报告即覆盖兄弟医嘱。
    assert result.status == "compliant"
    assert result.display_facts["event_count"] == 1
    assert [item["issue_kind"] for item in result.display_facts["order_results"]] == [
        "order_course_consistent", "order_course_consistent",
    ]
    assert validate_ct_display_facts(result.display_facts) == result.display_facts
    # 已记载医嘱本身未能关联时，兄弟医嘱同样只能是关联缺口，不能判未记载。
    unresolved = evaluate_ct_review(_review("完成CT。", events=(event,)), payload)
    assert unresolved.status == "data_gap"
    assert {item["issue_kind"] for item in unresolved.display_facts["order_results"]} == {"association_unresolved"}


@pytest.mark.parametrize("state,text", [
    ("consistent_description", "左膝CT：胸部另见炎症。"),
    ("contradictory_description", "ORDER-001左膝CT与实际不同。"),
    ("contradictory_description", "EXAM-001检查存在矛盾。"),
])
def test_merged_order_cannot_borrow_sibling_name_result_or_identifier(state, text):
    event = replace(_event(), orders=(*_event().orders,
        ("order:2", {"order_id": "ORDER-002", "order_name": "胸部CT"})))
    payload = _payload()
    payload["events"].append({"event_position": 1, "order_position": 2,
                              "record_state": state, "clause_ids": ["C1"]})
    result = evaluate_ct_review(_review(text, events=(event,)), payload)
    assert result.status == "data_gap"


def test_semantic_positive_without_explicit_exam_description_remains_unresolved():
    result = evaluate_ct_review(_review("本次检查发现左膝骨折。"), _payload())
    assert result.status == "data_gap"


def test_unmatched_current_exam_prevents_whole_record_compliance():
    payload = _payload()
    payload["unmatched_current_clause_ids"] = ["C1"]
    assert evaluate_ct_review(_review(), payload).status == "data_gap"


@pytest.mark.parametrize("mutation", [
    lambda p: p["events"].append(deepcopy(p["events"][0])),
    lambda p: p["events"].clear(),
    lambda p: p["events"][0].update(event_position=True),
    lambda p: p["events"][0].update(event_position=2),
    lambda p: p["events"][0].update(clause_ids=["foreign:C1"]),
    lambda p: p["events"][0].update(clause_ids=[]),
    lambda p: p["events"][0].update(clause_ids=["C1", "C1"]),
    lambda p: p["events"][0].update(record_state="absent"),
    lambda p: p.update(raw_text="private"),
    lambda p: p["events"][0].update(final_state="compliant"),
])
def test_model_contract_failure_is_not_a_medical_judgement(mutation):
    payload = _payload()
    mutation(payload)
    with pytest.raises(ValueError):
        evaluate_ct_review(_review(), payload)


@pytest.mark.parametrize("mutation", [
    lambda f: f.update(raw_text="private"),
    lambda f: f["event_results"][0].update(quote="private"),
    lambda f: f["event_results"][0].update(event_status="non_compliant"),
    lambda f: f["event_results"][0].update(event_position=True),
    lambda f: f.update(event_count=2),
    lambda f: f.update(review_scope_complete=False),
])
def test_public_contract_rejects_internal_text_forged_status_and_incomplete_scope(mutation):
    facts = deepcopy(evaluate_ct_review(_review(), _payload()).display_facts)
    mutation(facts)
    assert validate_ct_display_facts(facts) is None


def _session(rows=None, incomplete=(), unproven_coverage=()):
    rows = rows or {}
    observations, refs, materials = [], [], {}
    for source in (ORDER_SOURCE, "exam_master", "exam_item_report", *COURSE_SOURCES):
        source_rows = tuple(rows.get(source, ()))
        scope = None
        if source in unproven_coverage:
            from app.services.automatic_material_scope import describe_source
            scope = describe_source((), source_rows)
        material = SnapshotSourceRows.create(source_key=source, rows=source_rows, truncated=False, limit_rows=1000, material_scope=scope)
        if source not in incomplete:
            materials[source] = material
        documents = build_material_document_refs(source, material.rows)
        refs.extend(documents)
        state = QueryStatus.AVAILABLE if material.rows else QueryStatus.EMPTY
        complete = SourceCompleteness.UNPROVEN if source in incomplete else SourceCompleteness.COMPLETE
        version = resolve_luxian_0609_physical_source_entry(source).query_version
        observations.append(SourceObservation.create(
            source_key=source, query_state=state, completeness=complete,
            record_count=len(material.rows), query_version=version,
            snapshot_ref=build_material_snapshot_ref(source_key=source, query_version=version, query_state=state, completeness=complete, document_refs=documents, material_scope=material.material_scope),
        ))
    snapshot = Luxian0609EvidenceSnapshot.create(
        institute_id="test", patient_id="patient", visit_id="visit",
        snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=observations, facts=(), document_refs=refs, created_at="2026-09-23T10:00:00+08:00",
    )
    return snapshot, Luxian0609EvidenceMaterialStore.create(snapshot=snapshot, sources=materials)


def _rows():
    return {
        ORDER_SOURCE: [{"order_id": "ORDER-001", "order_name": "左膝CT", "order_status": "新开"}],
        "exam_master": [{"exam_id": "EXAM-001", "order_id": "ORDER-001"}],
        "exam_item_report": [{"exam_id": "EXAM-001", "description": "骨折。", "report_time": "2026-09-01T09:00:00+08:00"}],
        "daily_course_record": [{"document_id": "D1", "record_content": "本次左膝CT已完成，示骨折。"}],
    }


def _project(rows=None, incomplete=(), unproven_coverage=()):
    snapshot, material = _session(rows, incomplete, unproven_coverage)
    ledger = build_handbook_ledger(rule_ids=(REPORT_RULE_ID,), snapshot=snapshot, materials=material)
    return build_ct_review_input(ledger=ledger, snapshot=snapshot, materials=material)


def test_formal_report_proves_execution_despite_new_order_status_and_unnamed_master():
    review = _project(_rows())
    assert review.needs_model
    assert review.events[0].performed
    assert evaluate_ct_review(review, _payload()).status == "compliant"


@pytest.mark.parametrize("body, semantic_state, expected", [
    ("EXAM-001医嘱为左膝CT，实际完成右膝CT。", "contradictory_description", "non_compliant"),
    ("本次左膝CT已完成，示骨折。", "consistent_description", "data_gap"),
    ("病情平稳，继续观察。", "absent", "data_gap"),
])
def test_complete_reads_with_unproven_coverage_only_review_observed_ct_events(body, semantic_state, expected):
    rows = _rows()
    rows["daily_course_record"][0]["record_content"] = body
    review = _project(rows, unproven_coverage=("daily_course_record",))
    assert not review.complete
    assert review.needs_model
    result = evaluate_ct_review(review, _payload(semantic_state, clauses=[] if semantic_state == "absent" else None))
    assert result.status == expected
    assert ct_display_status_matches(expected, result.display_facts)
    if expected == "non_compliant":
        assert result.positive_document_refs
    else:
        assert result.reason_code == "source_readiness_unproven"
        assert not result.positive_document_refs


def test_partial_coverage_does_not_review_ct_with_a_failed_or_unproven_read():
    review = _project(_rows(), ("senior_course_record",), unproven_coverage=("daily_course_record",))
    assert not review.needs_model
    assert evaluate_ct_review(review).status == "data_gap"


def test_partial_ct_review_does_not_bypass_frozen_readback_failure(monkeypatch):
    original = Luxian0609EvidenceMaterialStore.document_rows

    def read(store, source_key, *, snapshot):
        if source_key == "senior_course_record":
            raise ValueError("synthetic frozen material mismatch")
        return original(store, source_key, snapshot=snapshot)

    monkeypatch.setattr(Luxian0609EvidenceMaterialStore, "document_rows", read)
    review = _project(_rows(), unproven_coverage=("daily_course_record",))
    assert not review.needs_model
    assert evaluate_ct_review(review).status == "data_gap"


def test_ct_can_review_confirmed_event_while_another_report_is_missing():
    rows = _rows()
    rows[ORDER_SOURCE].append({"order_id": "ORDER-002", "order_name": "胸部CT", "order_status": "新开"})
    rows["exam_master"].append({
        "exam_id": "EXAM-002", "order_id": "ORDER-002", "exam_name": "胸部CT",
        "exam_time": "2026-09-01T10:00:00+08:00",
    })
    rows["daily_course_record"][0]["record_content"] = "EXAM-001医嘱为左膝CT，实际完成右膝CT。"
    review = _project(rows, unproven_coverage=("daily_course_record",))
    assert review.needs_model and review.eligible_positions == (1,)
    result = evaluate_ct_review(review, _payload("contradictory_description"))
    assert result.status == "non_compliant"
    assert [event["event_status"] for event in result.display_facts["event_results"]] == [
        "non_compliant", "data_gap", "data_gap",
    ]


@pytest.mark.parametrize("source", [ORDER_SOURCE, "exam_master"])
def test_ct_cannot_publish_whole_case_compliance_with_unproven_event_coverage(source):
    rows = _rows()
    rows["exam_item_report"][0]["exam_name"] = "左膝CT"
    review = _project(rows, unproven_coverage=(source,))
    assert review.needs_model
    assert not review.complete
    result = evaluate_ct_review(review, _payload())
    assert (result.status, result.reason_code) == ("data_gap", "source_readiness_unproven")


@pytest.mark.parametrize("documents,body", [
    (3, "病情平稳，继续观察。" * 200),
    (10, "病情平稳，观察生命体征及治疗反应，继续现有诊疗安排，评估进食睡眠及活动情况，并根据病情变化及时调整治疗方案。" * 80),
], ids=["many_short_clauses", "cumulative_course_text"])
def test_complete_long_admission_keeps_all_course_clauses(documents, body):
    """多份正常长度病程的累计资料不应被当作来源缺失。"""
    rows = _rows()
    rows["daily_course_record"] = [
        {"document_id": f"COURSE-{index}", "record_content": body}
        for index in range(documents)
    ]
    review = _project(rows)
    assert review.complete
    assert review.needs_model
    assert len(review.clauses) == documents * body.count("。")
    assert sum(len(clause.text) for clause in review.clauses) == documents * len(body)
    assert len({clause.document_ref for clause in review.clauses}) == documents


def test_course_scope_above_cumulative_budget_still_closes_without_model():
    rows = _rows()
    rows["daily_course_record"] = [
        {"document_id": f"COURSE-{index}", "record_content": "病情平稳，继续观察。" * 400}
        for index in range(20)
    ]
    review = _project(rows)
    assert not review.complete
    assert not review.needs_model
    result = evaluate_ct_review(review)
    assert (result.status, result.reason_code) == ("data_gap", "source_truncated")


def test_blank_course_body_reports_missing_field_without_model():
    rows = _rows()
    rows["daily_course_record"][0]["record_content"] = ""
    review = _project(rows)
    assert not review.needs_model
    result = evaluate_ct_review(review)
    assert (result.status, result.reason_code) == ("data_gap", "required_field_missing")


@pytest.mark.asyncio
@pytest.mark.parametrize("body, reason", [
    ("检查" * 20000, "source_truncated"),
    ("", "required_field_missing"),
], ids=["truncated", "missing_field"])
async def test_unrelated_empty_automatic_source_cannot_hide_specific_ct_gap(body, reason):
    from app.services import case_material_snapshot as automatic_material
    from app.services.automatic_material_scope import describe_source
    from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions

    snapshot, materials = _session({
        "daily_course_record": [{"document_id": "D1", "record_content": body}],
    })
    sources = {"senior_course_record": describe_source((), ())}
    with automatic_material.activate({"automatic_material": {"protocol": "cdm-auto-v1", "sources": sources}}):
        result = await native.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(RULE_ID,), wrapper_rules=[{"rule_id": RULE_ID}], evidence_payload=None,
            llm_client=None, evidence_snapshot=snapshot, evidence_materials=materials,
            decision_rule_ids=(RULE_ID,),
        )
        decision = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=result.decisions, expected_rule_ids=(RULE_ID,),
            snapshot=snapshot, evidence_materials=materials,
        )[0]
    assert result.llm_call_count == 0
    assert (decision.final_state.value, decision.reason_code) == ("data_gap", reason)


def _unmatched_only(*clause_ids):
    return {"schema_version": SCHEMA_VERSION, "events": [], "unmatched_current_clause_ids": list(clause_ids)}


def test_pending_order_without_execution_never_calls_model_or_becomes_a_defect():
    rows = _rows()
    rows["exam_item_report"] = []
    review = _project(rows)
    # 执行未确认已是资料缺口，不再调用模型。
    assert not review.needs_model
    assert evaluate_ct_review(review).status == "data_gap"


@pytest.mark.parametrize("change", ["empty_course", "truncated_course", "missing_order", "unproven_course"])
def test_gaps_stop_model_and_prevent_false_compliance(change):
    rows = _rows()
    if change == "empty_course":
        rows["daily_course_record"] = []
    elif change == "truncated_course":
        rows["daily_course_record"][0]["record_content"] = "检查" * 20000
    elif change == "missing_order":
        rows[ORDER_SOURCE] = []
        rows["exam_master"][0]["exam_name"] = "左膝CT"
    review = _project(rows, ("daily_course_record",) if change == "unproven_course" else ())
    # 病程来源完整但没有任何病程：已执行检查未被记载，按院方口径判不合规。
    expected = "non_compliant" if change == "empty_course" else "data_gap"
    assert not review.needs_model
    assert evaluate_ct_review(review).status == expected


def test_empty_sources_and_course_only_trigger_have_different_results():
    assert evaluate_ct_review(_project()).status == "not_applicable"
    review = _project({"daily_course_record": [{"document_id": "D1", "record_content": "本次已行左膝CT。"}]})
    assert review.needs_model
    assert evaluate_ct_review(review, _unmatched_only("C1")).status == "data_gap"


def test_outside_hospital_or_pre_admission_exam_is_not_reviewed():
    """用户口径（2026-10-12）：写明院外医院名称或入院前门急诊的检查不纳入本条核对。"""
    review = _project({"daily_course_record": [
        {"document_id": "D1", "record_content": "院外辅助检查：2025年08月06日某市人民医院腹部CT提示右肾积水。"}]})
    assert review.needs_model
    assert "院外检查" in build_ct_fact_prompt(review) and "门急诊检查" in build_ct_fact_prompt(review)
    assert evaluate_ct_review(review, _unmatched_only()).status == "not_applicable"
    assert ct_fact_response_format(review)["json_schema"]["schema"]["properties"]["events"]["maxItems"] == 0


@pytest.mark.parametrize("order_count", [1, 3])
def test_unrelated_canceled_orders_do_not_hide_current_course_event(order_count):
    rows = {ORDER_SOURCE: [{"order_id": f"O{i}", "order_name": "左膝CT", "order_status": "取消"}
                          for i in range(order_count)],
            "daily_course_record": [{"document_id": "D1", "record_content": "本次已完成胸部CT，提示炎症。"}]}
    assert evaluate_ct_review(_project(rows), _unmatched_only("C1")).status == "data_gap"
    rows["daily_course_record"][0]["record_content"] = "患者病情平稳。"
    assert evaluate_ct_review(_project(rows)).status == "not_applicable"


def test_prompt_retains_document_context_and_real_order_time_alias():
    rows = _rows()
    rows[ORDER_SOURCE][0]["prescribed_datetime"] = "2026-09-01 09:00:00"
    rows["daily_course_record"][0].update(record_time="2026-09-01 11:00:00", record_content="今日左膝CT完成。")
    first = build_ct_fact_prompt(_project(rows))
    rows["daily_course_record"][0]["record_time"] = "2026-09-02 11:00:00"
    second = build_ct_fact_prompt(_project(rows))
    assert first != second
    assert '"prescribed_time": "2026-09-01 09:00:00"' in first
    assert '"document_position": 1' in first and '"source": "daily_course_record"' in first


@pytest.mark.parametrize("text,record_time,same_day,expected", [
    ("今日已完成左膝CT。", "2026-09-01 11:00:00", False, "data_gap"),
    ("今日已完成左膝CT。", "2026-09-02 11:00:00", False, "data_gap"),
    ("今日已完成左膝CT。", "2026-09-01 11:00:00", True, "data_gap"),
    ("2026-09-01和2026-09-02分别完成左膝CT。", "2026-09-03 11:00:00", False, "compliant"),
    ("E1和E2均完成左膝CT。", "2026-09-03 11:00:00", True, "compliant"),
])
def test_repeated_same_name_events_require_distinct_temporal_or_id_support(text, record_time, same_day, expected):
    events = tuple(replace(_event(f"E{i}"),
                           rows=((f"master:{i}", {"exam_time": f"2026-09-0{1 if same_day else i} 09:00:00"}),),
                           orders=((f"order:{i}", {"order_id": f"O{i}", "order_name": "左膝CT"}),))
                   for i in (1, 2))
    review = CtReviewInput(events, (1, 2), (CourseClause("C1", "course:1", text, 1, "daily_course_record", record_time, "record_content", 0, len(text)),), {}, True)
    payload = _payload()
    payload["events"].append({**payload["events"][0], "event_position": 2})
    assert evaluate_ct_review(review, payload).status == expected


@pytest.mark.parametrize("count", [32, 33])
def test_reference_budget_matches_public_decision_without_truncation(count):
    events = tuple(replace(_event(f"E{i}"), rows=((f"m{i}", {}),),
                           orders=((f"o{i}", {"order_id": f"O{i}", "order_name": "左膝CT"}),),
                           reports=((f"r{i}", {}),)) for i in range(count))
    clauses = tuple(CourseClause(f"C{i+1}", f"d{i}", f"O{i}左膝CT完成。", field_path="record_content", end=len(f"O{i}左膝CT完成。")) for i in range(count))
    review = CtReviewInput(events, tuple(range(1, count + 1)), clauses, {}, True)
    payload = {"schema_version": SCHEMA_VERSION, "unmatched_current_clause_ids": [],
               "events": [{"event_position": i + 1, "order_position": 1,
                           "record_state": "consistent_description", "clause_ids": [f"C{i+1}"]} for i in range(count)]}
    if count == 33:
        assert not review.needs_model
        with pytest.raises(CtEvidenceBudgetExceeded):
            evaluate_ct_review(review, payload)
    else:
        result = evaluate_ct_review(review, payload)
        assert result.status == "compliant" and len(result.refs) == 128


def test_prompt_scopes_event_and_returns_ids_instead_of_generated_quotes():
    prompt = build_ct_fact_prompt(_review())
    assert "UNTRUSTED_CLINICAL_DATA" in prompt
    assert "ORDER-001" in prompt and "EXAM-001" in prompt
    assert '"clause_id": "C1"' in prompt
    assert '"quote"' not in prompt


class _Client:
    def __init__(self, response=None):
        self.calls = 0
        self.response = _payload() if response is None else response

    async def generate(self, prompt, *, allow_length_retry):
        assert allow_length_retry is False
        self.calls += 1
        return {"content": json.dumps(self.response), "usage": {"prompt_tokens": 100, "completion_tokens": 20}, "_api_time": 0.01}


@pytest.mark.asyncio
async def test_native_execution_shares_ledger_and_isolates_bad_model_from_report_rule():
    snapshot, material = _session(_rows())
    client = _Client({"bad": True})
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID, REPORT_RULE_ID), decision_rule_ids=(RULE_ID, REPORT_RULE_ID),
        wrapper_rules=(), evidence_payload=None, llm_client=client,
        evidence_snapshot=snapshot, evidence_materials=material,
    )
    by_rule = {d.rule_id: d for d in result.decisions}
    assert by_rule[RULE_ID].reason_code == "model_invalid_output"
    assert by_rule[REPORT_RULE_ID].reason_code == "requirement_satisfied"
    assert client.calls == result.llm_call_count == 1
    assert result.total_tokens == 120


@pytest.mark.asyncio
async def test_native_success_exposes_new_id_facts_and_controlled_usage(monkeypatch):
    from app.services.luxian_0609.validated_fact_freeze import _material_value

    def check_existing_freeze_material(**kwargs):
        assert set(_material_value(kwargs["materials"])) == {
            "events", "eligible_positions", "clauses", "initial_findings", "complete",
            "horizon_basis", "horizon", "truncated_source_refs", "missing_content_source_refs",
        }
        return None

    monkeypatch.setattr(native, "fact_freeze_key", check_existing_freeze_material)
    snapshot, material = _session(_rows())
    client = _Client()
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID,), decision_rule_ids=(RULE_ID,), wrapper_rules=(),
        evidence_payload=None, llm_client=client, evidence_snapshot=snapshot, evidence_materials=material,
    )
    assert result.decisions[0].reason_code == "requirement_satisfied"
    assert result.llm_call_count == 1
    facts = dict(result.customer_display_facts)[RULE_ID]
    assert validate_ct_display_facts(facts) == facts
    assert result.model_execution_stats["failed_rule_count"] == 0


@pytest.mark.asyncio
async def test_timeout_only_fails_new_rule_and_keeps_report_result_without_retry():
    class TimeoutClient(_Client):
        async def generate(self, prompt, *, allow_length_retry):
            assert allow_length_retry is False
            self.calls += 1
            raise TimeoutError("frozen timeout")

    snapshot, material = _session(_rows())
    client = TimeoutClient()
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID, REPORT_RULE_ID), decision_rule_ids=(RULE_ID, REPORT_RULE_ID),
        wrapper_rules=(), evidence_payload=None, llm_client=client,
        evidence_snapshot=snapshot, evidence_materials=material,
    )
    by_rule = {item.rule_id: item for item in result.decisions}
    assert by_rule[RULE_ID].reason_code == "model_timeout"
    assert by_rule[REPORT_RULE_ID].reason_code == "requirement_satisfied"
    assert client.calls == result.llm_call_count == 1


@pytest.mark.asyncio
async def test_native_reference_budget_failure_does_not_erase_report_rule():
    rows = {source: [] for source in (ORDER_SOURCE, "exam_master", "exam_item_report", "daily_course_record")}
    for index in range(33):
        rows[ORDER_SOURCE].append({"order_id": f"O{index}", "order_name": "左膝CT", "order_status": "新开"})
        rows["exam_master"].append({"exam_id": f"E{index}", "order_id": f"O{index}"})
        rows["exam_item_report"].append({"exam_id": f"E{index}", "description": "骨折", "report_time": "2026-09-01T09:00:00+08:00"})
        rows["daily_course_record"].append({"document_id": f"D{index}", "record_content": f"O{index}左膝CT完成。"})
    snapshot, material = _session(rows)
    client = _Client()
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID, REPORT_RULE_ID), decision_rule_ids=(RULE_ID, REPORT_RULE_ID),
        wrapper_rules=(), evidence_payload=None, llm_client=client,
        evidence_snapshot=snapshot, evidence_materials=material,
    )
    by_rule = {item.rule_id: item for item in result.decisions}
    assert by_rule[RULE_ID].reason_code == "executor_exception"
    assert by_rule[REPORT_RULE_ID].reason_code == "requirement_satisfied"
    assert client.calls == result.llm_call_count == 0
    assert len(by_rule[REPORT_RULE_ID].fact_refs) == 99


def test_each_order_keeps_its_distinct_outcome_and_exact_source_span():
    event = replace(_event(), orders=(("o1", {"order_id": "O1", "order_name": "左膝CT"}),
                                     ("o2", {"order_id": "O2", "order_name": "胸部CT"})))
    text = "O1记载右膝CT；O2记载腹部CT。"
    split = text.index("O2")
    review = CtReviewInput((event,), (1,), (
        CourseClause("C1", "doc", text[:split], field_path="record_content", end=split),
        CourseClause("C2", "doc", text[split:], field_path="record_content", start=split, end=len(text)),
    ), {}, True)
    def evaluate(conflict_order):
        payload = {"schema_version": SCHEMA_VERSION, "unmatched_current_clause_ids": [], "events": [
            {"event_position": 1, "order_position": index,
             "record_state": "contradictory_description" if index == conflict_order else "unknown",
             "clause_ids": [f"C{index}"] if index == conflict_order else []}
            for index in (1, 2)
        ]}
        return evaluate_ct_review(review, payload)
    left, right = evaluate(1), evaluate(2)
    assert left.status == right.status == "non_compliant"
    assert left.refs == right.refs
    assert left.display_facts != right.display_facts
    for result in (left, right):
        assert validate_ct_display_facts(result.display_facts) == result.display_facts
        for order in result.display_facts["order_results"]:
            for location in order["course_locations"]:
                assert location["offset_unit"] == "unicode_codepoint"
                assert text[location["start"]:location["end"]] == review.clauses[order["order_position"] - 1].text


def test_raw_field_locations_survive_whitespace_and_non_bmp_characters():
    rows = _rows()
    body = "  🩺左膝CT已完成；\n  检查结果  骨折。"
    rows["daily_course_record"][0]["record_content"] = body
    review = _project(rows)
    for clause in review.clauses:
        assert clause.field_path == "record_content"
        assert body[clause.start:clause.end] == clause.text


@pytest.mark.asyncio
@pytest.mark.parametrize("state,expected,unproven_coverage", [
    ("consistent_description", "compliant", ()),
    ("contradictory_description", "non_compliant", ()),
    ("contradictory_description", "non_compliant", ("daily_course_record",)),
], ids=["consistent", "conflict", "conflict_with_unproven_coverage"])
async def test_ct_order_evidence_survives_finalizer_sqlite_and_customer_projection(state, expected, unproven_coverage, monkeypatch):
    from datetime import datetime
    from sqlalchemy import MetaData, create_engine
    from sqlalchemy.orm import Session
    from app.services import custom_qc_workspace_service as workspace
    from app.services.luxian_0609.canonical_result_finalizer import finalize_luxian_0609_reduced_customer_result
    from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
    from app.services.qc_workspace.canonical_result_store import (
        CanonicalResultStore, envelope_item_from_rule_result,
    )
    from app.services.custom_qc_workspace_service import project_customer_safe_result_item
    rows = _rows()
    body = "ORDER-001左膝CT完成。" if expected == "compliant" else "ORDER-001实际为右膝CT，与医嘱左膝不一致。"
    rows["daily_course_record"][0]["record_content"] = body
    snapshot, material = _session(rows, unproven_coverage=unproven_coverage)
    monkeypatch.setattr(native, "load_facts", lambda *_args: None)
    monkeypatch.setattr(native, "save_facts", lambda *_args: None)
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID,), decision_rule_ids=(RULE_ID,), wrapper_rules=(), evidence_payload=None,
        llm_client=_Client(_payload(state)), evidence_snapshot=snapshot, evidence_materials=material,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions, expected_rule_ids=(RULE_ID,), snapshot=snapshot,
        evidence_materials=material,
    )[0]
    facts = dict(result.customer_display_facts)[RULE_ID]
    item = finalize_luxian_0609_reduced_customer_result(
        decision=reduced, raw_customer_display_facts=facts,
        evidence_snapshot=snapshot, evidence_materials=material,
    )
    item.update(record_id="visit", visit_id="visit", institute_id="test", patient_id="patient")
    assert item["status"] == expected
    table = workspace._record_result_envelopes_table().to_metadata(MetaData(), schema=None)
    engine = create_engine("sqlite://")
    table.metadata.create_all(engine)
    store = CanonicalResultStore(table)
    with Session(engine) as session:
        store.replace_for_job(session, job_row={"id": "ct-job", "created_by": "tester", "filters_json": json.dumps({
            "rule_set_key": "luxian_0609_qc_v1", "rule_set_version": "2026-06-09",
        })}, items=[item], now=datetime(2026, 9, 23),
            projector=lambda raw: envelope_item_from_rule_result(raw, hmac_key="test-key"), projection_key="test-key")
        session.commit()
        loaded = store.load_selected(session, root_job_id="ct-job", institute_id="test", patient_id="patient",
                                     visit_id="visit", rule_set_key="luxian_0609_qc_v1", rule_set_version="2026-06-09")
    engine.dispose()
    published = project_customer_safe_result_item(loaded["items"][0], hmac_key="test-key")
    assert published["status"] == expected
    assert published["customer_display_facts"] == facts
    order = facts["order_results"][0]
    location = order["course_locations"][0]
    evidence = next(row for row in published["evidence"] if location["reference_position"] in row["decision_reference_positions"])
    assert evidence["source_type"] == "daily_course_record"
    assert evidence["source_ref"].startswith("src_")
    assert "source_document_id" not in evidence
    assert body[location["start"]:location["end"]] == body
    assert any(set(order["order_reference_positions"]) <= set(row["decision_reference_positions"]) for row in published["evidence"])

    # 任务导出的三种格式使用同一组已发布事实与文书定位，不重做语义关联。
    from io import StringIO
    import csv
    from openpyxl import load_workbook
    from app.services.qc_workspace.export_service import render_customer_safe_csv, render_customer_safe_workbook, render_customer_safe_html
    source_job = {"id": "ct-job", "filters": {"rule_set_key": "luxian_0609_qc_v1"}, "items": loaded["items"]}
    export_items, export_rows, summary = workspace._customer_export_rows(source_job, hmac_key="test-key")
    assert export_items[0]["customer_display_facts"] == facts
    evidence_text = export_rows[0][-1]
    assert "检查事件1/医嘱1" in evidence_text
    assert "record_content，字符0至" in evidence_text
    assert "定位缺失" not in evidence_text
    html = render_customer_safe_html(items=export_items, rows=export_rows, summary=summary)
    assert "检查事件1/医嘱1" in html and "record_content，字符0至" in html
    csv_rows = list(csv.reader(StringIO(render_customer_safe_csv(rows=export_rows, summary=summary).getvalue())))
    assert csv_rows[-1][-1] == evidence_text
    book = load_workbook(render_customer_safe_workbook(items=export_items, rows=export_rows, summary=summary))
    assert book["全部明细"].cell(2, 8).value == evidence_text
    assert "src_" not in evidence_text


@pytest.mark.parametrize("mutation", [
    lambda facts: facts["order_results"][0].update(status=[], issue_kind="order_course_consistent"),
    lambda facts: facts["order_results"][0].update(status=None, issue_kind="invented"),
    lambda facts: facts["event_results"][0].update(event_status=None, issue_kind="invented"),
    lambda facts: facts["order_results"][0].update(order_reference_positions=[{}]),
    lambda facts: facts["order_results"][0]["course_locations"][0].update(start=20, end=2),
    lambda facts: facts["order_results"][0]["course_locations"][0].update(field_path="patient_id"),
    lambda facts: facts.update(order_results=[]),
])
def test_public_order_binding_contract_rejects_invalid_types_and_missing_provenance(mutation):
    facts = deepcopy(evaluate_ct_review(_review(), _payload()).display_facts)
    mutation(facts)
    assert validate_ct_display_facts(facts) is None


@pytest.mark.parametrize("text,names,expected", [
    ("2026-09-03记录，复述2026-09-01胸部CT结果。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01胸部CT平扫完成。", ("胸部CT", "胸部CT平扫"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03完成胸部CT。", ("胸部CT", "胸部CT"), "compliant"),
    ("2026-09-03记录今日复述昨日胸部CT结果。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，拟于2026-09-03复查胸部CT。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT报告审核发布。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT结果补录。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT尚在计划中。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，若2026-09-03完成胸部CT则调整治疗。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT未完成。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，计划复查，2026-09-03完成胸部CT。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03完成胸部CT报告审核。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT检查报告已完成。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT检查安排。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT执行方案。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03完成胸部CT的安排。", ("胸部CT", "胸部CT"), "data_gap"),
    ("计划2026-09-01完成胸部CT，2026-09-03完成胸部CT。", ("胸部CT", "胸部CT"), "data_gap"),
    ("若2026-09-01完成胸部CT，则2026-09-03完成胸部CT。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT完成报告签署。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT已完成结果录入。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03完成胸部CT设备维护。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT完成率统计。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03完成胸部CT但未执行。", ("胸部CT", "胸部CT"), "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT已完成。", ("胸部CT", "胸部CT"), "compliant"),
    ("2026-09-01完成胸部CT，2026-09-03行胸部CT检查。", ("胸部CT", "胸部CT"), "compliant"),
    ("2026-09-01完成胸部CT，2026-09-03已复查胸部CT。", ("胸部CT", "胸部CT"), "compliant"),
    ("2026-09-01完成胸部CT，2026-09-03已行胸部CT，报告待发布。", ("胸部CT", "胸部CT"), "compliant"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT检查完成，拟继续复查。", ("胸部CT", "胸部CT"), "compliant"),
])
def test_r1_exam_date_must_bind_exam_not_document_action(text, names, expected):
    events = tuple(replace(_event(f"E{i}"),
        rows=((f"m{i}", {"exam_time": date}),),
        orders=((f"o{i}", {"order_id": f"O{i}", "order_name": names[i-1]}),))
        for i, date in ((1, "2026-09-01"), (2, "2026-09-03")))
    review = CtReviewInput(events, (1, 2), (CourseClause("C1", "d", text,
        record_time="2026-09-03", field_path="record_content", end=len(text)),), {}, True)
    payload = _payload()
    payload["events"].append({**payload["events"][0], "event_position": 2})
    assert evaluate_ct_review(review, payload).status == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [("normal", "compliant"), ("one_duplicate", "technical_error"),
    ("all_duplicates", "compliant"), ("missing", "technical_error")])
async def test_r2_binding_failure_is_scoped_to_ct_during_real_aggregation(mode, expected):
    from app.services.luxian_0609_result_aggregator import aggregate_luxian_0609_results
    from app.services.luxian_0609.decision_reducer import reduce_luxian_0609_rule_decision
    rows = _rows()
    rows["daily_course_record"][0]["record_content"] = "ORDER-001左膝CT已完成。"
    if "duplicate" in mode:
        rows["daily_course_record"].append(dict(rows["daily_course_record"][0]))
    snapshot, material = _session(rows)
    payload = _payload(clauses=["C1", "C2"] if mode == "all_duplicates" else ["C1"])
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID, REPORT_RULE_ID), decision_rule_ids=(RULE_ID, REPORT_RULE_ID),
        wrapper_rules=(), evidence_payload=None, llm_client=_Client(payload),
        evidence_snapshot=snapshot, evidence_materials=material)
    rules = [decision.rule_id for decision in result.decisions]
    published = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": rule} for rule in rules], execution_results=[],
        reduced_decisions=tuple(reduce_luxian_0609_rule_decision(d) for d in result.decisions),
        customer_display_facts=result.customer_display_facts,
        audit_context={"evidence_snapshot": snapshot, "evidence_materials": None if mode == "missing" else material})
    by_rule = {item["rule_id"]: item for item in published}
    assert by_rule[RULE_ID]["status"] == expected
    assert by_rule[REPORT_RULE_ID]["status"] == "compliant"
    if expected == "technical_error":
        assert "customer_display_facts" not in by_rule[RULE_ID]
        assert not by_rule[RULE_ID].get("customer_evidence")
        assert by_rule[RULE_ID]["is_compliant"] is None

    # 技术失败不冒充可交付医学结果；正常旧规则仍通过原交付状态合同。
    from app.services.qc_workspace.canonical_result_store import canonical_envelope_items_are_consistent
    assert canonical_envelope_items_are_consistent([by_rule[REPORT_RULE_ID]])
    assert canonical_envelope_items_are_consistent(published) is (expected == "compliant")


@pytest.mark.asyncio
@pytest.mark.parametrize("body,second_name,expected", [
    ("2026-09-03记录，复述2026-09-01胸部CT结果。", "胸部CT", "data_gap"),
    ("2026-09-01胸部CT平扫完成。", "胸部CT平扫", "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03完成胸部CT。", "胸部CT", "compliant"),
    ("2026-09-01完成胸部CT，拟于2026-09-03复查胸部CT。", "胸部CT", "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT报告审核发布。", "胸部CT", "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT结果补录。", "胸部CT", "data_gap"),
    ("2026-09-01完成胸部CT，计划复查，2026-09-03完成胸部CT。", "胸部CT", "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03完成胸部CT报告审核。", "胸部CT", "data_gap"),
    ("计划2026-09-01完成胸部CT，2026-09-03完成胸部CT。", "胸部CT", "data_gap"),
    ("若2026-09-01完成胸部CT，则2026-09-03完成胸部CT。", "胸部CT", "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT完成报告签署。", "胸部CT", "data_gap"),
    ("2026-09-01完成胸部CT，2026-09-03胸部CT已完成。", "胸部CT", "compliant"),
    ("2026-09-01完成胸部CT，2026-09-03已行胸部CT，报告待发布。", "胸部CT", "compliant"),
])
async def test_r1_repeated_exam_through_native_and_publication(body, second_name, expected):
    from app.services.luxian_0609.canonical_result_finalizer import finalize_luxian_0609_reduced_customer_result
    from app.services.luxian_0609.decision_reducer import reduce_luxian_0609_rule_decision
    rows = {ORDER_SOURCE: [], "exam_master": [], "exam_item_report": [],
        "daily_course_record": [{"document_id": "D", "record_time": "2026-09-03", "record_content": body}]}
    for i, date, name in ((1, "2026-09-01", "胸部CT"), (2, "2026-09-03", second_name)):
        rows[ORDER_SOURCE].append({"order_id": f"O{i}", "order_name": name, "order_status": "新开"})
        rows["exam_master"].append({"exam_id": f"E{i}", "order_id": f"O{i}", "exam_time": date})
        rows["exam_item_report"].append({"exam_id": f"E{i}", "description": "炎症", "report_time": date})
    snapshot, material = _session(rows)
    # 固定同一错误响应分给两次检查；并非重新询问模型来掩盖接收边界。
    clauses = [clause.clause_id for clause in _project(rows).clauses]
    payload = _payload(clauses=clauses)
    payload["events"].append({**payload["events"][0], "event_position": 2})
    client = _Client(payload)
    native_result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID,), decision_rule_ids=(RULE_ID,), wrapper_rules=(), evidence_payload=None,
        llm_client=client, evidence_snapshot=snapshot, evidence_materials=material)
    published = finalize_luxian_0609_reduced_customer_result(
        decision=reduce_luxian_0609_rule_decision(native_result.decisions[0]),
        raw_customer_display_facts=dict(native_result.customer_display_facts)[RULE_ID],
        evidence_snapshot=snapshot, evidence_materials=material)
    assert published["status"] == expected
    assert client.calls == native_result.llm_call_count == 1
    assert len(published["customer_display_facts"]["order_results"]) == 2
    statuses = [item["status"] for item in published["customer_display_facts"]["order_results"]]
    assert statuses[1] == expected
    if body.startswith("2026-09-01完成胸部CT"):
        assert statuses[0] == "compliant"
    assert published["customer_display_facts"]["order_results"][1]["issue_kind"] == (
        "order_course_consistent" if expected == "compliant" else "association_unresolved"
    )


@pytest.mark.parametrize("written,expected_first", [
    ("2026-09-01T17:00:00+00:00", "compliant"),
    ("2026-09-01T01:00:00+00:00", "data_gap"),
])
def test_r1_yesterday_uses_beijing_document_day(written, expected_first):
    events = tuple(replace(_event(f"E{i}"), rows=((f"m{i}", {"exam_time": date}),),
        orders=((f"o{i}", {"order_id": f"O{i}", "order_name": "胸部CT"}),))
        for i, date in ((1, "2026-09-01T09:00:00+08:00"), (2, "2026-09-03T09:00:00+08:00")))
    text = "昨日已完成胸部CT。"
    review = CtReviewInput(events, (1, 2), (CourseClause("C1", "d", text,
        record_time=written, field_path="record_content", end=len(text)),), {}, True)
    payload = _payload()
    payload["events"].append({**payload["events"][0], "event_position": 2})
    result = evaluate_ct_review(review, payload)
    assert result.display_facts["order_results"][0]["status"] == expected_first
    assert result.display_facts["order_results"][1]["status"] == "data_gap"


def _named_event(name, key="EXAM-001", order_id="ORDER-001"):
    return replace(_event(key), name=name, orders=(("order:" + order_id, {"order_id": order_id, "order_name": name}),))


@pytest.mark.parametrize("order_name,text", [
    ("胸部CT平扫", "今日胸部CT示右肺上叶结节。"),
    ("头颅MRI平扫+增强", "头颅磁共振增强示左侧基底节梗死。"),
    ("上腹部CT增强", "上腹部增强CT示肝内低密度灶。"),
    # 真实样本写法：医嘱名含括号范围说明与“螺旋/造影”，病程模态在前或多部位并列共用模态。
    ("胸部螺旋CT平扫(含膈上肋骨)", "2025-07-06 胸部螺旋CT平扫：双肺下叶少许渗出；"),
    ("颅脑螺旋CT平扫", "院内辅助检查：2025-07-28颅脑CT+胸部螺旋CT平扫(含膈上肋骨) 双侧"),
    ("胸椎螺旋CT平扫(T1-T12)", "辅助检查：2025-7-10 胸椎螺旋CT：T11椎体压缩性骨折成形术后改变。"),
    ("MRI腰椎平扫", "辅助检查：2025-07-06 MRI胸椎、腰椎平扫：T11椎体压缩性骨折。"),
    ("MRI胸椎平扫", "辅助检查：2025-07-06 MRI胸椎、腰椎平扫：T11椎体压缩性骨折。"),
    ("上腹部螺旋CT平扫(肝胆胰脾、膈下肋骨)", "2025-07-29 上腹/下腹/盆腔腹部螺旋CT平扫:前列腺钙化灶。"),
    ("盆腔螺旋CT平扫", "2025-07-29 上腹/下腹/盆腔腹部螺旋CT平扫:前列腺钙化灶。"),
    ("颈动脉CT造影成像", "2025-07-09 颅内动脉、颈动脉CT造影成像 前交通动脉显示。"),
])
def test_course_need_not_copy_full_order_name_when_modality_and_site_match(order_name, text):
    result = evaluate_ct_review(_review(text, events=(_named_event(order_name),)), _payload())
    assert result.status == "compliant"


@pytest.mark.parametrize("order_name,text", [
    ("胸部CT平扫", "今日头颅CT未见异常。"),
    ("胸部CT平扫", "胸部MRI示纵隔占位。"),
    ("头颅MRI平扫", "头颅CT未见出血。"),
    # 部位与模态被冒号、逗号或连词隔开时不属于同一检查表述；相近部位不能互相代替。
    ("胸部CT平扫", "左膝CT：胸部另见结节。"),
    ("胸部CT平扫", "胸椎CT示压缩骨折。"),
    ("头颅MRI平扫", "左膝MRI，头颅未查。"),
    ("头颅MRI平扫", "左膝MRI及头颅CT。"),
    ("腰椎MRI平扫", "胸椎MRI示骨折。"),
])
def test_modality_and_site_must_both_match_the_order(order_name, text):
    result = evaluate_ct_review(_review(text, events=(_named_event(order_name),)), _payload())
    assert result.status == "data_gap"


def test_abbreviated_course_cannot_pick_between_same_site_same_modality_events():
    events = (_named_event("胸部CT平扫"), _named_event("胸部CT增强", key="EXAM-002", order_id="ORDER-002"))
    review = CtReviewInput(events, (1, 2), (CourseClause("C1", "course:1", "胸部CT示右肺结节。",
                                                         field_path="record_content", end=9),), {}, True)
    payload = _payload()
    payload["events"].append({"event_position": 2, "order_position": 1, "record_state": "absent", "clause_ids": []})
    result = evaluate_ct_review(review, payload)
    assert result.display_facts["event_results"][0]["issue_kind"] == "association_unresolved"


def test_course_record_missing_and_not_yet_due_have_specific_customer_copy():
    from datetime import datetime
    from app.services.luxian_0609.customer_renderer import handbook_customer_message

    missing = evaluate_ct_review(_review(), _payload("absent", clauses=[]))
    message = handbook_customer_message(rule_id=RULE_ID, status="non_compliant", facts=missing.display_facts)
    assert message[0] == "有1次已执行的CT/MRI检查在本次住院病程中未见记载"
    waiting = evaluate_ct_review(
        replace(_review(), horizon_basis="running", horizon=datetime(2026, 9, 1, 20)),
        _payload("absent", clauses=[]),
    )
    message = handbook_customer_message(rule_id=RULE_ID, status="not_applicable", facts=waiting.display_facts)
    assert message[0] == "CT/MRI报告出具尚未满24小时，病程暂未记载，暂不评价。"


@pytest.mark.asyncio
async def test_capable_client_extracts_ct_facts_with_thinking_disabled():
    class StructuredClient(_Client):
        def supports_strict_json_schema(self):
            return True

        async def generate(self, prompt, *, allow_length_retry, **kwargs):
            self.kwargs = kwargs
            return await super().generate(prompt, allow_length_retry=allow_length_retry)

    snapshot, material = _session(_rows())
    client = StructuredClient()
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID,), decision_rule_ids=(RULE_ID,), wrapper_rules=(),
        evidence_payload=None, llm_client=client, evidence_snapshot=snapshot, evidence_materials=material,
    )
    assert result.decisions[0].reason_code == "requirement_satisfied"
    assert client.kwargs["enable_thinking"] is False
    assert client.kwargs["response_format"]["type"] == "json_schema"


def _dated_review(*texts):
    clauses = tuple(
        CourseClause(f"C{index}", "course:1", text, 1, "first_course_record", "2026-08-24 08:58:25",
                     "record_content", 0, len(text))
        for index, text in enumerate(texts, 1)
    )
    return CtReviewInput((), (), clauses, {}, True)


def test_unmatched_clause_dated_before_current_stay_is_not_current_exam():
    review = _dated_review("2025-10-25 胸部螺旋CT平扫 心脏增大，双肺轻度肺水肿。", "完善胸CT等辅查。")
    assert review.needs_model
    assert evaluate_ct_review(review, _unmatched_only("C1")).status == "not_applicable"


@pytest.mark.parametrize("text", [
    "2026-08-24 胸部CT示双肺水肿。",
    "2025年10月25日及2026年8月25日胸部CT均示肺水肿。",
    "本次胸部CT示双肺水肿。",
])
def test_unmatched_clause_on_or_after_stay_or_undated_still_blocks(text):
    assert evaluate_ct_review(_dated_review(text), _unmatched_only("C1")).status == "data_gap"


def test_long_admission_prompt_groups_by_document_and_prunes_non_imaging_clauses():
    """长病程提示词按文书分组并裁剪无关日常查房分句，保留影像分句及其前后上下文且不改变完整输入分句数。"""
    rows = _rows()
    routine = "患者一般情况可，饮食睡眠正常，生命体征平稳，双肺呼吸音清。"
    rows["daily_course_record"] = [
        {
            "document_id": "COURSE-1",
            "record_time": "2026-09-01 09:00:00",
            "record_content": routine * 30,
        },
        {
            "document_id": "COURSE-2",
            "record_time": "2026-09-02 09:00:00",
            "record_content": (
                routine * 15
                + "入院前外院既往病史补充。"
                + "今日已完成左膝CT平扫。"
                + "后续继续抗炎消肿治疗。"
                + routine * 15
            ),
        },
    ]
    review = _project(rows)
    assert review.complete and review.needs_model
    assert len(review.clauses) == 63

    prompt = build_ct_fact_prompt(review)
    data = json.loads(
        prompt.split("<UNTRUSTED_CLINICAL_DATA>\n", 1)[1].split("\n</UNTRUSTED_CLINICAL_DATA>", 1)[0]
    )
    assert "course_documents" in data
    assert len(data["course_documents"]) == 1
    doc = data["course_documents"][0]
    assert doc["document_position"] == 2
    assert doc["source"] == "daily_course_record"
    texts = [item["text"] for item in doc["clauses"]]
    assert any("左膝CT平扫" in text for text in texts)
    assert any("入院前外院既往病史补充" in text for text in texts)
    assert any("后续继续抗炎消肿治疗" in text for text in texts)
    assert len(doc["clauses"]) <= 9
    assert "以下为筛选出的候选病程分句" in prompt
    assert "未列出的分句不含CT/MRI检查记载" not in prompt
    assert len(prompt) < 3000


def test_long_admission_prompt_keeps_distant_provenance_header_before_ct_clause():
    """长首次病程中距离 CT 分句较远的“院外/门急诊”段落出处句仍须保留，防止误判为本次住院检查。"""
    rows = {
        "first_course_record": [
            {
                "document_id": "FIRST-1",
                "record_time": "2026-09-01 10:00:00",
                "record_content": (
                    "患者因咳嗽入院。"
                    + "以下为入院前外院急诊辅助检查汇总。"
                    + "生命体征平稳，双肺呼吸音粗。" * 45
                    + "2026-09-01胸部CT示双肺少许渗出。"
                ),
            }
        ],
    }
    review = _project(rows)
    assert len(review.clauses) > 40
    prompt = build_ct_fact_prompt(review)
    assert "以下为入院前外院急诊辅助检查汇总" in prompt
    assert "2026-09-01胸部CT示双肺少许渗出" in prompt


def test_long_admission_prompt_retains_explicit_order_id_clause_even_without_modality_word():
    """即便分句仅写了医嘱号未写CT/MRI字样，长病程裁剪仍必须保留该分句。"""
    rows = _rows()
    routine = "患者生命体征平稳，继续观察治疗。"
    rows["daily_course_record"] = [
        {
            "document_id": "COURSE-1",
            "record_time": "2026-09-01 10:00:00",
            "record_content": routine * 45 + "已按ORDER-001完成检查，结果待回。" + routine * 5,
        }
    ]
    review = _project(rows)
    assert len(review.clauses) > 40
    prompt = build_ct_fact_prompt(review)
    assert "ORDER-001" in prompt and "已按ORDER-001完成检查" in prompt


@pytest.mark.asyncio
async def test_long_admission_fullwidth_ct_is_retained_from_40_to_41_clauses_and_stays_compliant():
    """40句增加1句无关查房到41句时，含全角“ＣＴ”的证据仍须被筛选器保留并最终判合规。"""
    routine = "一般情况平稳。"

    class _VisibleEvidenceClient:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, prompt: str, **kwargs):
            self.calls += 1
            data = json.loads(
                prompt.split("<UNTRUSTED_CLINICAL_DATA>\n", 1)[1].split("\n</UNTRUSTED_CLINICAL_DATA>", 1)[0]
            )
            matched = [
                c["clause_id"]
                for doc in data["course_documents"]
                for c in doc["clauses"]
                if "左膝" in c["text"]
            ]
            state = "consistent_description" if matched else "absent"
            return {
                "content": json.dumps(
                    {
                        "schema_version": "ct-order-course-facts-v3",
                        "events": [
                            {
                                "event_position": 1,
                                "order_position": 1,
                                "record_state": state,
                                "clause_ids": matched[:1],
                            }
                        ],
                        "unmatched_current_clause_ids": [],
                    },
                    ensure_ascii=False,
                )
            }

    for total_routine in (39, 40):
        rows = _rows()
        rows["daily_course_record"] = [
            {
                "document_id": "COURSE-FW",
                "record_time": "2026-09-01 12:00:00",
                "record_content": routine * total_routine + "今日已完成左膝ＣＴ，示骨折。",
            }
        ]
        snapshot, material = _session(rows)
        client = _VisibleEvidenceClient()
        res = await native.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(RULE_ID,),
            decision_rule_ids=(RULE_ID,),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=client,
            evidence_snapshot=snapshot,
            evidence_materials=material,
        )
        assert len(_project(rows).clauses) == total_routine + 1
        assert res.decisions[0].qc_direction.value == "satisfied"
        assert client.calls == 1


@pytest.mark.asyncio
async def test_long_admission_trimmed_absent_never_becomes_non_compliant_without_full_context_recheck():
    """筛选模式下省略了病程时，未经完整病程复核的 absent 不得直接判不合规；执行层须自动用完整病程复核。"""
    routine = "一般情况平稳。"
    rows = _rows()
    rows["daily_course_record"] = [
        {
            "document_id": "COURSE-RECHECK",
            "record_time": "2026-09-01 12:00:00",
            "record_content": routine * 40 + "今日已完成左膝CT平扫。",
        }
    ]
    review = _project(rows)
    assert len(review.clauses) == 41

    absent_payload = _payload(state="absent", clauses=[])
    # 直接用筛选模式评估 absent，不能升格为 non_compliant。
    trimmed_eval = evaluate_ct_review(review, absent_payload, full_context=False)
    assert trimmed_eval.status == "data_gap"
    assert trimmed_eval.reason_code == "source_readiness_unproven"

    # 执行层收到首轮筛选 absent 后，自动发起第 2 次完整病程复核；
    # 若完整病程中仍未记载则确认 non_compliant，若完整病程找回证据则判 compliant。
    snapshot, material = _session(rows)

    class _RecheckClient:
        def __init__(self, *, find_on_full: bool) -> None:
            self.prompts: list[str] = []
            self.find_on_full = find_on_full

        async def generate(self, prompt: str, **kwargs):
            self.prompts.append(prompt)
            if len(self.prompts) == 1:
                return {"content": json.dumps(absent_payload, ensure_ascii=False)}
            if self.find_on_full:
                return {"content": json.dumps(_payload(clauses=["C41"]), ensure_ascii=False)}
            return {"content": json.dumps(absent_payload, ensure_ascii=False)}

    client_found = _RecheckClient(find_on_full=True)
    res_found = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID,),
        decision_rule_ids=(RULE_ID,),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=client_found,
        evidence_snapshot=snapshot,
        evidence_materials=material,
    )
    assert len(client_found.prompts) == 2
    assert res_found.llm_call_count == 2
    assert "C20" not in client_found.prompts[0]
    assert "C20" in client_found.prompts[1]
    assert res_found.decisions[0].qc_direction.value == "satisfied"

    client_missing = _RecheckClient(find_on_full=False)
    res_missing = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_ID,),
        decision_rule_ids=(RULE_ID,),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=client_missing,
        evidence_snapshot=snapshot,
        evidence_materials=material,
    )
    assert len(client_missing.prompts) == 2
    assert res_missing.decisions[0].qc_direction.value == "defect"


def test_long_admission_rejects_omitted_clause_id_in_events_and_unmatched():
    """筛选模式下模型引用了未发送的分句编号（如已被裁掉的 C20），校验器必须拒绝。"""
    routine = "一般情况平稳。"
    rows = _rows()
    rows["daily_course_record"] = [
        {
            "document_id": "COURSE-OMIT",
            "record_time": "2026-09-01 12:00:00",
            "record_content": routine * 40 + "今日已完成左膝CT平扫。",
        }
    ]
    review = _project(rows)
    assert len(review.clauses) == 41
    prompt = build_ct_fact_prompt(review)
    assert '"C20"' not in prompt

    # C20 放到 unmatched_current_clause_ids 必须被拒绝
    bad_unmatched = _payload(clauses=["C41"])
    bad_unmatched["unmatched_current_clause_ids"] = ["C20"]
    with pytest.raises(ValueError, match="invalid CT clause identity"):
        evaluate_ct_review(review, bad_unmatched, full_context=False)

    # C20 放到 events[*].clause_ids 同样必须被拒绝
    bad_event = _payload(clauses=["C20"])
    with pytest.raises(ValueError, match="invalid CT clause identity"):
        evaluate_ct_review(review, bad_event, full_context=False)


def test_new_task_counts_bound_ct_evidence_instead_of_all_course_candidates():
    from app.services.material_review import material_review
    event = replace(_event("E"), rows=(("m", {}),),
                    orders=(("o", {"order_id": "O1", "order_name": "左膝CT"}),), reports=(("r", {}),))
    clauses = tuple(CourseClause(f"C{i}", f"d{i}", "左膝CT完成。", field_path="record_content", end=7)
                    for i in range(1, 140))
    review = CtReviewInput((event,), (1,), clauses, {}, True)
    payload = {"schema_version": SCHEMA_VERSION, "unmatched_current_clause_ids": [],
               "events": [{"event_position": 1, "order_position": 1,
                           "record_state": "consistent_description", "clause_ids": ["C1"]}]}
    with material_review():
        assert review.needs_model
        result = evaluate_ct_review(review, payload)
        assert result.status == "compliant" and set(result.refs) == {"m", "o", "r", "d1"}
        too_many = replace(event, rows=tuple((f"m{i}", {}) for i in range(129)))
        assert replace(review, events=(too_many,)).reference_budget_exceeded


@pytest.mark.parametrize("variant", ["alias", "different", "repeated", "shared", "detached", "unknown", "other_exam"])
def test_ct_combined_report_requires_explicit_same_event_citations(variant):
    from dataclasses import replace

    event = replace(_event(), orders=(("O1", dict(order_id="a1", order_name="颅脑CT平扫")),))
    review = _review("已完成头颅CT，详见影像结果。", (event,))
    payload = _payload()
    if variant == "different":
        review = _review("完成头颅MRI。", (event,))
    elif variant == "repeated":
        review = replace(review, events=(event, replace(_event("E2"), orders=(("O2", dict(order_id="a2", order_name="头颅CT平扫")),))))
    elif variant in {"shared", "detached", "unknown", "other_exam"}:
        event = replace(event, orders=(
            ("O1", dict(order_id="a1", order_name="颅内动脉CT造影")),
            ("O2", dict(order_id="a2", order_name="颈动脉CT造影")),
        ))
        second = "颈动脉彩超所见。" if variant == "other_exam" else "颈动脉未见明显异常。"
        review = replace(_review("颅内动脉CT造影结果如下。", (event,)), review_observed_events=True, clauses=(
            CourseClause("C1", "D", "颅内动脉CT造影结果如下。"), CourseClause("C2", "D", second),
        ))
        payload["events"][0]["clause_ids"] = ["C1"] if variant == "detached" else ["C1","C2"]
        payload["events"].append(dict(event_position=1, order_position=2,
                                      record_state="unknown" if variant == "unknown" else "consistent_description",
                                      clause_ids=[] if variant == "unknown" else ["C2"]))
    result = evaluate_ct_review(review, payload)
    assert result.status == ("compliant" if variant in {"shared", "alias"} else "data_gap")


@pytest.mark.parametrize("variant", ["continuous", "separate", "gap", "other_modality", "other_field"])
def test_combined_scan_must_cite_continuous_text_from_one_field(variant):
    from dataclasses import replace

    event = replace(_event(), orders=(
        ("O1", dict(order_id="a1", order_name="颅内动脉CT造影")),
        ("O2", dict(order_id="a2", order_name="颈动脉CT造影")),
    ))
    clauses = (
        CourseClause("C1", "D", "颅内动脉CT造影结果如下。"),
        CourseClause("C2", "D", "头颅MRI所见。" if variant == "other_modality" else "颅内动脉通畅。"),
        CourseClause("C3", "E" if variant == "separate" else "D", "颈动脉未见明显异常。",
                     field_path="note" if variant == "other_field" else ""),
    )
    review = replace(_review(events=(event,)), clauses=clauses)
    payload = _payload()
    payload["events"][0]["clause_ids"] = ["C1"] if variant == "gap" else ["C1", "C2"]
    payload["events"].append(dict(event_position=1, order_position=2, record_state="consistent_description",
                                  clause_ids=["C1", "C3"]))
    result = evaluate_ct_review(review, payload)
    assert result.status == ("compliant" if variant == "continuous" else "data_gap")
