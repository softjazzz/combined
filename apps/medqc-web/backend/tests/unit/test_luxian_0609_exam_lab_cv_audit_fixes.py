"""1026 核查实锤 6 项检查/检验/危急值误判的纯合成单测与反例回归。"""

from __future__ import annotations

from datetime import datetime
import json

import pytest

from app.services.material_review import material_review
from app.services.luxian_0609.ct_order_course_consistency import (
    COURSE_SOURCES as CT_COURSE_SOURCES,
    build_ct_review_input,
)
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_material import (
    Luxian0609EvidenceMaterialStore,
    build_material_document_refs,
    build_material_snapshot_ref,
)
from app.services.luxian_0609.evidence_snapshot import (
    EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
    Luxian0609EvidenceSnapshot,
    SourceCompleteness,
    SourceObservation,
)
from app.services.luxian_0609.exam_lab_fact_extraction import (
    COURSE_SOURCE_KEYS,
    ExamLabEventFact,
    build_exam_lab_text_projection,
    events_for_family,
)
from app.services.luxian_0609.exam_lab_result_mapping import safe_exam_lab_customer_display_facts
from app.services.luxian_0609.extended_document.critical_value_family import (
    _lis_coverage_truncated,
    execute_critical_value_family,
)
from app.services.luxian_0609.handbook_exam_lab import build_handbook_ledger
from app.services.luxian_0609.native_exam_lab_execution import (
    _missing_detail_culture_master_rows,
    _reconcile_culture_record_facts,
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.luxian_0609.source_registry import (
    SOURCE_REGISTRY_VERSION,
    resolve_luxian_0609_physical_source_entry,
)


def _build_session(rows_by_source: dict[str, tuple[dict, ...]]):
    observations = []
    materials_map: dict[str, tuple[dict, ...]] = {}
    doc_refs: list[str] = []
    for source_key, rows in rows_by_source.items():
        entry = resolve_luxian_0609_physical_source_entry(source_key)
        query_state = QueryStatus.AVAILABLE if rows else QueryStatus.EMPTY
        row_refs = build_material_document_refs(source_key, rows)
        snapshot_ref = build_material_snapshot_ref(
            source_key=source_key,
            query_version=entry.query_version,
            query_state=query_state,
            completeness=SourceCompleteness.COMPLETE,
            document_refs=row_refs,
        )
        doc_refs.extend(row_refs)
        observations.append(
            SourceObservation(
                source_key=source_key,
                query_state=query_state,
                completeness=SourceCompleteness.COMPLETE,
                record_count=len(rows),
                snapshot_ref=snapshot_ref,
                query_version=entry.query_version,
            )
        )
        materials_map[source_key] = rows
    snapshot = Luxian0609EvidenceSnapshot.create(
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VIS",
        snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=tuple(observations),
        facts=(),
        document_refs=tuple(dict.fromkeys(doc_refs)),
        created_at="2026-10-01T00:00:00+08:00",
    )
    materials = Luxian0609EvidenceMaterialStore.create(
        snapshot=snapshot,
        sources={
            source_key: SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=False,
                limit_rows=max(len(rows) + 1, 100),
            )
            for source_key, rows in materials_map.items()
        },
    )
    return snapshot, materials


class _StubExamLabClient:
    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs):
        self.calls += 1
        return {"content": json.dumps(self.payload, ensure_ascii=False)}


# ---------------------------------------------------------------------------
# Fix #1: transfer_in_record coverage for CT/MRI (06-01-04 & 06-01-01)
# ---------------------------------------------------------------------------


def test_transfer_in_record_included_in_ct_projection_and_preserves_first_course_prefix() -> None:
    assert "transfer_in_record" in COURSE_SOURCE_KEYS
    assert "transfer_in_record" in CT_COURSE_SOURCES

    projection = build_exam_lab_text_projection(
        rows_by_source={
            "exam_master": (
                {
                    "exam_id": "EX-SYN-1",
                    "order_id": "ORD-SYN-1",
                    "performed_dept": "CT室",
                    "report_time": "2026-09-21 11:24:19",
                },
            ),
            "exam_item_report": (
                {
                    "exam_id": "EX-SYN-1",
                    "document_id": "DOC-EX-1",
                    "item_name": "颅脑+胸部CT平扫",
                    "report_time": "2026-09-21 11:24:19",
                    "exam_impression": "脑白质脱髓鞘。右肺上下叶钙化灶。",
                },
            ),
            "first_course_record": (
                {
                    "document_id": "DOC-FC-1",
                    "record_time": "2026-09-21 10:05:00",
                    "record_content": "入院首次病程记录，拟完善头颅及胸部CT检查。",
                },
            ),
            "transfer_in_record": (
                {
                    "document_id": "DOC-TI-1",
                    "record_time": "2026-09-22 11:07:00",
                    "submit_datetime": "2026-09-22 11:13:17",
                    "record_content": "转入记录：2026-09-21 颅脑螺旋CT平扫 脑白质脱髓鞘。右肺上下叶钙化灶。",
                },
            ),
        }
    )
    # first_course_record 仍保持第 5 位（D05-），transfer_in_record 追加在末尾（D09-）
    assert any(ref.startswith("D05-") for ref in projection.course_times)
    ti_refs = [
        ref
        for ref, (src, _doc_id) in (projection.source_document_refs or {}).items()
        if src == "transfer_in_record"
    ]
    assert len(ti_refs) == 1
    assert ti_refs[0] in (projection.event_course_refs or {})[("exam", 1)]
    assert projection.course_times[ti_refs[0]] == datetime(2026, 9, 22, 11, 7, 0)

    # exam_lab_result_mapping 允许 source_type == "transfer_in_record"
    safe = safe_exam_lab_customer_display_facts(
        rule_id="LX0609-06-01-04",
        raw={
            "verification_kind": "exam_lab_requirement_checked",
            "subject": "ct_mri",
            "requirement": "result_recording_within_24h",
            "event_phase": "report",
            "checked_sources": ["exam_lab_report", "course_record"],
            "applicable": True,
            "requirement_met": True,
            "positive_state": "not_relevant",
            "report_time": "2026-09-21 11:24:19",
            "response_record_time": "2026-09-22 11:07:00",
            "threshold_hours": 24,
            "response_record_count": 1,
            "interval_hours": 23.71,
            "source_document_refs": [
                {"source_type": "exam_item_report", "source_document_id": "DOC-EX-1"},
                {"source_type": "transfer_in_record", "source_document_id": "DOC-TI-1"},
            ],
        },
    )
    assert safe is not None
    assert safe["applicable"] is True
    assert safe["requirement_met"] is True


def test_ct_order_course_consistency_reads_transfer_in_record_clauses() -> None:
    rows = {
        "inpat_nondrug_order.exam_lab_order": (
            {
                "order_id": "ORD-CT-1",
                "order_name": "胸部CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-09-21 09:30:00",
            },
        ),
        "exam_master": (
            {
                "exam_id": "EX-CT-1",
                "order_id": "ORD-CT-1",
                "performed_dept": "CT室",
                "report_time": "2026-09-21 11:24:19",
            },
        ),
        "exam_item_report": (
            {
                "exam_id": "EX-CT-1",
                "order_id": "ORD-CT-1",
                "item_name": "胸部CT平扫",
                "report_time": "2026-09-21 11:24:19",
                "exam_impression": "右肺上下叶钙化灶。",
            },
        ),
        "first_course_record": (),
        "daily_course_record": (),
        "senior_course_record": (),
        "rescue_record": (),
        "transfer_in_record": (
            {
                "document_id": "DOC-TI-CT",
                "record_time": "2026-09-22 11:07:00",
                "record_content": "2026-09-21 胸部CT平扫示右肺上下叶钙化灶。",
            },
        ),
    }
    snapshot, materials = _build_session(rows)
    with material_review():
        ledger = build_handbook_ledger(
            rule_ids=("LX0609-06-01-03",), snapshot=snapshot, materials=materials
        )
        review = build_ct_review_input(ledger=ledger, snapshot=snapshot, materials=materials)
    assert review.complete is True
    assert any(
        clause.source == "transfer_in_record" and "右肺上下叶钙化灶" in clause.text
        for clause in review.clauses
    )


def test_transfer_in_record_after_24h_still_non_compliant() -> None:
    """反例：转入记录超过报告后 24 小时，06-01-04 仍须判不合规。"""
    projection = build_exam_lab_text_projection(
        rows_by_source={
            "exam_item_report": (
                {
                    "exam_id": "EX-LATE-1",
                    "item_name": "颅脑CT平扫",
                    "report_time": "2026-09-21 11:00:00",
                    "exam_impression": "脑白质脱髓鞘。",
                },
            ),
            "transfer_in_record": (
                {
                    "document_id": "DOC-TI-LATE",
                    "record_time": "2026-09-22 12:30:00",
                    "record_content": "2026-09-21 颅脑CT平扫示脑白质脱髓鞘。",
                },
            ),
            "evaluation_context.horizon": (
                {"horizon_datetime": "2026-09-25 10:00:00", "basis": "discharge_date"},
            ),
        }
    )
    ti_ref = next(iter(projection.course_times))
    from app.services.luxian_0609.native_exam_lab_execution import _single_text_fact_outcome

    fact = ExamLabEventFact(
        rule_id="LX0609-06-01-04",
        applicability="applicable",
        semantic_state="present",
        positive_state="not_relevant",
        course_doc_refs=(ti_ref,),
        evidence_refs=(*events_for_family(projection, "exam")[0].document_refs, ti_ref),
        event_position=1,
    )
    outcome = _single_text_fact_outcome(
        rule_id="LX0609-06-01-04", fact=fact, projection=projection
    )
    assert outcome.status == "non_compliant"


# ---------------------------------------------------------------------------
# Fix #2: 06-03-03 same-batch identical culture sibling & verbatim in-window
# ---------------------------------------------------------------------------


def test_060303_reconciles_identical_same_batch_culture_sibling_over_early_conflict() -> None:
    projection = build_exam_lab_text_projection(
        rows_by_source={
            "labtest_master": (
                {
                    "test_id": "T-BOTTLE-1",
                    "labtest_subject": "微生物实验室",
                    "specimen": "外周血",
                    "report_datetime": "2026-04-25 09:35:19",
                },
                {
                    "test_id": "T-BOTTLE-2",
                    "labtest_subject": "微生物实验室",
                    "specimen": "外周血",
                    "report_datetime": "2026-04-25 09:35:19",
                },
            ),
            "labtest_item_report": (
                {
                    "test_id": "T-BOTTLE-1",
                    "item_name": "全血厌氧培养",
                    "report_time": "2026-04-25 09:35:19",
                    "result": "经厌氧培养五日无细菌生长",
                },
                {
                    "test_id": "T-BOTTLE-2",
                    "item_name": "全血厌氧培养",
                    "report_time": "2026-04-25 09:35:19",
                    "result": "经厌氧培养五日无细菌生长",
                },
            ),
            "senior_course_record": (
                {
                    "document_id": "DOC-EARLY-CONFLICT",
                    "record_time": "2026-04-25 09:32:28",
                    "submit_datetime": "2026-04-25 21:48:23",
                    "record_content": "查房记录：2026-04-25 全血厌氧培养 经厌氧培养五日无细菌生长。",
                },
                {
                    "document_id": "DOC-IN-WINDOW",
                    "record_time": "2026-04-26 09:30:15",
                    "submit_datetime": "2026-04-26 17:55:40",
                    "record_content": "查房记录：2026-04-25 全血厌氧培养 经厌氧培养五日无细菌生长。",
                },
            ),
        }
    )
    events = events_for_family(projection, "culture")
    assert len(events) == 2
    in_window_ref = next(
        ref
        for ref, (_src, doc_id) in (projection.source_document_refs or {}).items()
        if doc_id == "DOC-IN-WINDOW"
    )
    raw_facts = (
        ExamLabEventFact(
            rule_id="LX0609-06-03-03",
            applicability="applicable",
            semantic_state="absent",
            positive_state="not_relevant",
            course_doc_refs=(),
            evidence_refs=events[0].document_refs,
            event_position=1,
        ),
        ExamLabEventFact(
            rule_id="LX0609-06-03-03",
            applicability="applicable",
            semantic_state="present",
            positive_state="not_relevant",
            course_doc_refs=(in_window_ref,),
            evidence_refs=(*events[1].document_refs, in_window_ref),
            event_position=2,
        ),
    )
    reconciled = _reconcile_culture_record_facts(facts=raw_facts, projection=projection)
    assert reconciled[0].semantic_state == "present"
    assert in_window_ref in reconciled[0].course_doc_refs

    from app.services.luxian_0609.native_exam_lab_execution import _text_fact_outcome

    outcome = _text_fact_outcome(
        rule_id="LX0609-06-03-03", facts=reconciled, projection=projection
    )
    assert outcome.status == "compliant"


def test_060303_reconcile_does_not_fabricate_when_different_result_or_missing_in_window() -> None:
    """反例：结果不同的两瓶培养不互相借用；仅有早于报告冲突病程而无24h内记录仍保持冲突。"""
    projection = build_exam_lab_text_projection(
        rows_by_source={
            "labtest_item_report": (
                {
                    "test_id": "T-DIFF-1",
                    "item_name": "全血厌氧培养",
                    "report_time": "2026-04-25 09:35:19",
                    "result": "检出大肠埃希菌阳性生长",
                },
                {
                    "test_id": "T-DIFF-2",
                    "item_name": "全血厌氧培养",
                    "report_time": "2026-04-25 09:35:19",
                    "result": "经厌氧培养五日无细菌生长",
                },
            ),
            "senior_course_record": (
                {
                    "document_id": "DOC-ONLY-NEG",
                    "record_time": "2026-04-26 09:30:15",
                    "record_content": "查房记录：2026-04-25 全血厌氧培养 经厌氧培养五日无细菌生长。",
                },
            ),
        }
    )
    events = events_for_family(projection, "culture")
    only_neg_ref = next(iter(projection.course_times))
    raw_facts = (
        ExamLabEventFact(
            rule_id="LX0609-06-03-03",
            applicability="applicable",
            semantic_state="absent",
            positive_state="not_relevant",
            course_doc_refs=(),
            evidence_refs=events[0].document_refs,
            event_position=1,
        ),
        ExamLabEventFact(
            rule_id="LX0609-06-03-03",
            applicability="applicable",
            semantic_state="present",
            positive_state="not_relevant",
            course_doc_refs=(only_neg_ref,),
            evidence_refs=(*events[1].document_refs, only_neg_ref),
            event_position=2,
        ),
    )
    reconciled = _reconcile_culture_record_facts(facts=raw_facts, projection=projection)
    # 阳性瓶结果与阴性瓶不同，绝不能借用阴性瓶病程
    assert reconciled[0].semantic_state == "absent"
    assert reconciled[0].course_doc_refs == ()


# ---------------------------------------------------------------------------
# Fix #3: 06-03-04 fail-closed when in-stay culture master lacks item detail
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_060304_blocks_not_applicable_when_in_stay_culture_master_missing_details() -> None:
    rows = {
        "inpat_nondrug_order.exam_lab_order": (
            {
                "order_id": "ORD-BC-1",
                "order_name": "全血需氧培养",
                "order_status": "执行",
                "prescribed_datetime": "2026-06-23 14:29:50",
            },
            {
                "order_id": "ORD-ASC-1",
                "order_name": "腹水一般细菌培养",
                "order_status": "执行",
                "prescribed_datetime": "2026-07-10 15:34:38",
            },
        ),
        "labtest_master": (
            {
                "test_id": "T-BC-MISSING",
                "labtest_subject": "微生物实验室",
                "specimen": "外周血",
                "request_datetime": "2026-06-23 14:29:05",
                "report_datetime": "2026-06-26 10:46:07",
            },
            {
                "test_id": "T-ASC-NEG",
                "labtest_subject": "微生物实验室",
                "specimen": "腹水",
                "request_datetime": "2026-07-10 15:31:34",
                "report_datetime": "2026-07-12 09:52:40",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "T-ASC-NEG",
                "item_name": "腹水一般细菌培养及鉴定",
                "report_time": "2026-07-12 09:52:40",
                "result": "培养两日无细菌生长",
            },
        ),
        "first_course_record": (),
        "daily_course_record": (
            {
                "document_id": "DOC-DAILY-1",
                "record_time": "2026-07-12 11:00:00",
                "record_content": "腹水一般细菌培养：培养两日无细菌生长。",
            },
        ),
        "senior_course_record": (),
        "rescue_record": (),
        "transfer_in_record": (),
        "consultation_record": (),
        "evaluation_context.horizon": (
            {"horizon_datetime": "2026-07-15 16:20:00", "basis": "discharge_date"},
        ),
    }
    snapshot, materials = _build_session(rows)
    client = _StubExamLabClient(
        {
            "schema_version": "lx0609-exam-lab-text-facts-v3",
            "facts": [
                {
                    "rule_id": "LX0609-06-03-04",
                    "applicability": "not_applicable",
                    "semantic_state": "absent",
                    "positive_state": "negative",
                    "course_doc_positions": [],
                }
            ],
        }
    )
    with material_review():
        exec_res = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=("LX0609-06-03-04",),
            decision_rule_ids=("LX0609-06-03-04",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=client,
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-06-03-04",),
            snapshot=snapshot,
            evidence_materials=materials,
        )
    assert reduced[0].final_state.value == "data_gap"
    assert reduced[0].reason_code == "required_field_missing"


def test_060304_allows_not_applicable_when_missing_detail_master_is_post_discharge() -> None:
    """反例：缺明细的微生物培养报告时间晚于出院时间（出院后补报），不阻断在院 06-03-04。"""
    rows_by_source = {
        "inpat_nondrug_order.exam_lab_order": (
            {
                "order_id": "ORD-FUNG-1",
                "order_name": "痰真菌培养",
                "order_status": "执行",
                "prescribed_datetime": "2026-09-18 09:18:10",
            },
        ),
        "labtest_master": (
            {
                "test_id": "T-POST-DISCHARGE",
                "labtest_subject": "微生物实验室",
                "specimen": "痰",
                "request_datetime": "2026-09-18 09:17:39",
                "report_datetime": "2026-09-25 09:14:46",
            },
            {
                "test_id": "T-IN-STAY-NEG",
                "labtest_subject": "微生物实验室",
                "specimen": "痰",
                "request_datetime": "2026-09-18 09:17:39",
                "report_datetime": "2026-09-20 08:48:54",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "T-IN-STAY-NEG",
                "item_name": "痰一般细菌培养及鉴定",
                "report_time": "2026-09-20 08:48:54",
                "result": "正常菌群生长",
            },
        ),
        "evaluation_context.horizon": (
            {"horizon_datetime": "2026-09-23 08:10:00", "basis": "discharge_date"},
        ),
    }
    projection = build_exam_lab_text_projection(rows_by_source=rows_by_source)
    assert _missing_detail_culture_master_rows(rows_by_source, projection) == ()


# ---------------------------------------------------------------------------
# Fix #4: 06-04-01 & 06-04-02 LIS coverage span truncation guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_0604_blocks_not_applicable_when_lis_truncated_with_later_lab_orders() -> None:
    rows = {
        "labtest_master": (
            {
                "test_id": "T-EARLY-1",
                "labtest_subject": "生化实验室",
                "report_datetime": "2025-10-20 10:52:05",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "T-EARLY-1",
                "item_name": "血钾",
                "result": "4.1",
                "result_flag": "",
                "report_time": "2025-10-20 10:52:05",
            },
        ),
        "inpat_nondrug_order": (
            {
                "order_id": "ORD-LATE-LAB",
                "order_type": "检验",
                "order_name": "血气分析",
                "order_status": "新开",
                "planned_start_datetime": "2026-01-29 05:00:16+08:00",
            },
        ),
        "crisis_value_record": (),
        "daily_course_record": (),
        "senior_course_record": (),
        "first_course_record": (),
        "rescue_record": (),
        "evaluation_context.horizon": (
            {"horizon_datetime": "2026-01-29 09:26:00", "basis": "discharge_date"},
        ),
    }
    snapshot, materials = _build_session(rows)
    with material_review():
        res = await execute_critical_value_family(
            rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            horizon_rows=rows["evaluation_context.horizon"],
            horizon_error="",
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res.decisions,
            expected_rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            snapshot=snapshot,
            evidence_materials=materials,
        )
    assert [(d.rule_id, d.final_state.value, d.reason_code) for d in reduced] == [
        ("LX0609-06-04-01", "data_gap", "source_truncated"),
        ("LX0609-06-04-02", "data_gap", "source_truncated"),
    ]


@pytest.mark.asyncio
async def test_0604_preserves_not_applicable_when_lis_covers_all_effective_lab_orders() -> None:
    """反例：正常完整无危急值病例（或仅有已撤销/非检验医嘱晚于末次报告）维持 not_applicable。"""
    rows = {
        "labtest_master": (
            {
                "test_id": "T-FULL-1",
                "labtest_subject": "生化实验室",
                "report_datetime": "2026-09-20 11:21:10",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "T-FULL-1",
                "item_name": "血钾",
                "result": "4.0",
                "result_flag": "",
                "report_time": "2026-09-20 11:21:10",
            },
        ),
        "inpat_nondrug_order": (
            {
                "order_id": "ORD-LAB-COVERED",
                "order_type": "检验",
                "order_name": "电解质",
                "order_status": "执行",
                "planned_start_datetime": "2026-09-20 08:00:00+08:00",
            },
            {
                "order_id": "ORD-LAB-CANCELLED",
                "order_type": "检验",
                "order_name": "血常规",
                "order_status": "撤销",
                "planned_start_datetime": "2026-09-25 08:00:00+08:00",
            },
            {
                "order_id": "ORD-NONLAB-LATE",
                "order_type": "护理",
                "order_name": "一级护理",
                "order_status": "执行",
                "planned_start_datetime": "2026-09-25 08:00:00+08:00",
            },
        ),
        "crisis_value_record": (),
        "daily_course_record": (),
        "senior_course_record": (),
        "first_course_record": (),
        "rescue_record": (),
        "evaluation_context.horizon": (
            {"horizon_datetime": "2026-09-21 08:41:00", "basis": "discharge_date"},
        ),
    }
    assert not _lis_coverage_truncated(
        lab_master_rows=rows["labtest_master"],
        lab_item_rows=rows["labtest_item_report"],
        nondrug_order_rows=rows["inpat_nondrug_order"],
    )
    snapshot, materials = _build_session(rows)
    with material_review():
        res = await execute_critical_value_family(
            rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            horizon_rows=rows["evaluation_context.horizon"],
            horizon_error="",
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res.decisions,
            expected_rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            snapshot=snapshot,
            evidence_materials=materials,
        )
    assert [(d.rule_id, d.final_state.value, d.reason_code) for d in reduced] == [
        ("LX0609-06-04-01", "not_applicable", "trigger_absent_complete"),
        ("LX0609-06-04-02", "not_applicable", "trigger_absent_complete"),
    ]


@pytest.mark.unit
def test_exam_finding_analysis_redacts_transfer_in_header_before_comma_fragmentation():
    """转入记录开头含“新建S章节:姓名，女，75岁”时，必须在逗号切片前先完整脱敏。"""
    from app.services.luxian_0609.exam_finding_analysis import _course_text, _fragments
    from app.services.luxian_0609.exam_lab_fact_extraction import ExamLabTextProjection

    projection = ExamLabTextProjection(
        context="",
        document_refs=frozenset({"D09-01"}),
        course_times={"D09-01": None},
        course_candidates={
            "D09-01": (
                "新建S章节:张三，女，75岁，因头晕入院，完善头颅CT提示腔隙性脑梗死，已调整抗血小板方案。",
                "transfer_in_record",
            )
        },
    )
    course = _course_text(projection, "D09-01")
    fragments = _fragments(course, "D09-01:C", 80)
    assert "张三" not in course
    assert "[患者姓名已脱敏]" in course
    assert all("张三" not in part["text"] for part in fragments)


@pytest.mark.unit
def test_ct_display_facts_accepts_four_digit_clause_ids_within_max_clauses():
    """MAX_CLAUSES=2048 下，C1000..C2048 应通过展示事实合同校验，越界仍被拒绝。"""
    from app.services.luxian_0609.ct_order_course_consistency import (
        MAX_CLAUSES,
        validate_ct_display_facts,
    )

    def _facts(clause_id: str) -> dict[str, Any]:
        return {
            "verification_kind": "ct_order_course_review",
            "subject": "ct_mri",
            "requirement": "order_course_consistency",
            "review_scope_complete": True,
            "event_count": 1,
            "event_results": [
                {
                    "event_position": 1,
                    "event_status": "compliant",
                    "issue_kind": "order_course_consistent",
                }
            ],
            "order_results": [
                {
                    "event_position": 1,
                    "order_position": 1,
                    "status": "compliant",
                    "issue_kind": "order_course_consistent",
                    "order_reference_positions": [1],
                    "course_locations": [
                        {
                            "reference_position": 2,
                            "field_path": "record_content",
                            "start": 0,
                            "end": 12,
                            "clause_id": clause_id,
                            "offset_unit": "unicode_codepoint",
                        }
                    ],
                }
            ],
        }

    assert validate_ct_display_facts(_facts("C1024")) is not None
    assert validate_ct_display_facts(_facts(f"C{MAX_CLAUSES}")) is not None
    assert validate_ct_display_facts(_facts(f"C{MAX_CLAUSES + 1}")) is None
    assert validate_ct_display_facts(_facts("C0")) is None
