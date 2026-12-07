"""Regression tests for the 3 surgery acceptance fixes validated against 1026-PDF samples.

Covers:
1. LX0609-04-04-03: compound / multi-source non-local anesthesia agreement vs true local/non-local conflict.
2. LX0609-04-03-01: single confirmed surgery + single safecheck same-day <= 30m clock tolerance vs > 30m / multi-surgery strictness.
3. LX0609-04-01-02: PDF-supplemented presurg_discussion labeled-line participant fallback & HIS prose-dump guard.
"""

from __future__ import annotations

import pytest

from app.services.luxian_0609 import native_execution
from app.services.luxian_0609 import native_surgery_document_execution as surgery_doc
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)


async def _run_doc_rule(rule_id: str, **sources) -> tuple[str, str]:
    def reader(**kwargs):
        source = kwargs["source_key"]
        rows = sources.get(source, ())
        if source == "evaluation_context.horizon":
            rows = ({"horizon_date": "2026-09-30"},)
        return SnapshotSourceRows.create(
            source_key=source, rows=rows, truncated=False, limit_rows=50
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(rule_id,),
        institute_id="INST1",
        patient_id="P1",
        visit_id="V1",
        source_schema=None,
        created_at="2026-09-30T12:00:00+08:00",
        row_reader=reader,
    )
    result = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
        rule_ids=(rule_id,),
        decision_rule_ids=(rule_id,),
        wrapper_rules=[],
        evidence_payload=None,
        llm_client=None,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions,
        expected_rule_ids=(rule_id,),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    final = finalize_luxian_0609_reduced_customer_result(
        decision=reduced,
        raw_customer_display_facts=dict(result.customer_display_facts).get(rule_id),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    return final["status"], final["reason_code"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surgery_method", "anesthesia_content", "expected"),
    [
        (
            "静吸复合全麻+神经阻滞麻醉",
            "麻醉方式：静吸复合全麻\n麻醉过程平稳。",
            ("compliant", "requirement_satisfied"),
        ),
        (
            "静脉麻醉+局麻(08:05-09:50)",
            "麻醉方式：静脉麻醉(非插管)\n麻醉过程平稳。",
            ("compliant", "requirement_satisfied"),
        ),
        (
            "局部浸润麻醉(术区)",
            "麻醉方式：局部麻醉\n术中生命体征平稳。",
            ("not_applicable", "eligibility_not_met"),
        ),
        (
            "局部麻醉",
            "麻醉方式：全身麻醉\n麻醉过程平稳。",
            ("data_gap", "applicability_source_gap"),
        ),
    ],
)
async def test_04_04_03_compound_nonlocal_agreement_and_conflict_fail_closed(
    surgery_method: str, anesthesia_content: str, expected: tuple[str, str]
) -> None:
    actual = await _run_doc_rule(
        "LX0609-04-04-03",
        surgery_record=(
            {
                "document_id": "surg-1",
                "surgery_name": "合成手术",
                "anesthesia_method": surgery_method,
                "surgeon": "术者甲",
                "surgery_begin_time": "2026-09-08 08:05:00+08:00",
                "surgery_process": "完整手术过程记录。",
            },
        ),
        anesthesia_record=(
            {
                "document_id": "anes-1",
                "record_content": anesthesia_content,
            },
        ),
    )
    assert actual == expected


@pytest.mark.parametrize(
    ("safecheck_time", "expected"),
    [
        ("2026-07-30 11:43:00", None),  # +3 min same day -> passes single-surgery linkage
        ("2026-07-30 12:10:00", None),  # +30 min boundary same day -> passes
        ("2026-07-30 12:11:00", ("data_gap", "association_failed")),  # +31 min -> fails closed
        ("2026-07-31 11:40:00", ("data_gap", "association_failed")),  # different day -> fails closed
    ],
)
def test_04_03_01_single_surgery_safecheck_tolerance(
    safecheck_time: str, expected: tuple[str, str] | None
) -> None:
    surgery_rows = (
        {
            "document_id": "surg-1",
            "surgery_begin_time": "2026-07-30 11:40:00+08:00",
            "surgery_process": "完整手术记录过程。",
        },
    )
    safecheck_rows = (
        {
            "document_id": "sc-1",
            "record_content": f"手术时间：{safecheck_time}\n麻醉前核查完成。",
        },
    )
    assert (
        native_execution._resolve_multi_surgery_safecheck_linkage(
            surgery_rows=surgery_rows,
            safecheck_rows=safecheck_rows,
        )
        == expected
    )


def test_04_03_01_multi_surgery_keeps_strict_exact_minute_bijection() -> None:
    surgery_rows = (
        {
            "document_id": "surg-1",
            "surgery_begin_time": "2026-07-30 08:00:00+08:00",
            "surgery_process": "第一台手术实质记录。",
        },
        {
            "document_id": "surg-2",
            "surgery_begin_time": "2026-07-30 14:00:00+08:00",
            "surgery_process": "第二台手术实质记录。",
        },
    )
    safecheck_rows = (
        {
            "document_id": "sc-1",
            "record_content": "手术时间：2026-07-30 08:03:00\n核查完成。",
        },
        {
            "document_id": "sc-2",
            "record_content": "手术时间：2026-07-30 14:00:00\n核查完成。",
        },
    )
    assert native_execution._resolve_multi_surgery_safecheck_linkage(
        surgery_rows=surgery_rows,
        safecheck_rows=safecheck_rows,
    ) == ("data_gap", "association_failed")


def test_04_01_02_discussion_participants_pdf_content_fallback_and_prose_dump_guard() -> None:
    # 1. PDF-supplemented presurg_discussion with empty structured columns extracts labeled lines only
    pdf_row = {
        "document_id": "pdf-disc-1",
        "discuss_staff": "",
        "host_name": "",
        "physician_sign": "",
        "record_content": (
            "讨论时间：2026-09-09 15:48\n"
            "主持人：甲主任主任医师\n"
            "参加讨论者：甲主任主任医师、乙主刀主治医师、丙住院住院医师\n"
            "讨论内容：患者术前检查完善，拟请丁外院会诊。\n"
            "主持人小结意见：同意手术方案。\n"
        ),
    }
    pdf_people = surgery_doc._discussion_participants([pdf_row])
    assert pdf_people == {"甲主任", "乙主刀", "丙住院"}
    assert "丁外院" not in pdf_people

    # 2. Content without explicit participant headers yields empty set (fails closed to data_gap)
    no_header_row = {
        "document_id": "pdf-disc-2",
        "record_content": "讨论内容：乙主刀主治医师拟明日行手术治疗，无明显禁忌。",
    }
    assert surgery_doc._discussion_participants([no_header_row]) == set()

    # 3. HIS prose-dump inside discuss_staff extracts leading attendee list & titled speakers only (not prose!)
    prose_dump_row = {
        "document_id": "his-disc-1",
        "host_name": "甲主任主任医师",
        "discuss_staff": (
            "甲主任主任医师 乙主刀主治医师 丙住院住院医师 戊护士长病史汇报："
            "患者因外伤入院，入院时情况：一般情况可，辅助检查：CT提示骨折，目前诊断：L3椎体骨折。"
            "未参会医生己未到曾参与门诊诊治，无手术禁忌。"
            "参加人员发言：丙住院住院医师：术前准备完善。乙主刀主治医师：拟明日行微创手术。"
        ),
    }
    his_people = surgery_doc._discussion_participants([prose_dump_row])
    assert {"甲主任", "乙主刀", "丙住院"}.issubset(his_people)
    assert len(his_people) <= 6
    assert not any("患者" in p or "己未到" in p or "骨折" in p for p in his_people)
