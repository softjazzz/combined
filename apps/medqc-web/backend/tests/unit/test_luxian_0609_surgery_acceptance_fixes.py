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


async def _run_doc_rule(rule_id: str, *, llm_client=None, **sources) -> tuple[str, str]:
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
        llm_client=llm_client,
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
    import json

    class _LocalConfirmClient:
        async def generate(self, prompt: str, **_kwargs):
            inp = json.loads(prompt.split("INPUT_JSON=", 1)[1])
            events = []
            for item in inp["documents"]:
                body = str(item.get("body") or "")
                if "麻醉方式：局部麻醉" in body:
                    events.append({"event": item["event"], "method_category": "local_only", "quote": "麻醉方式：局部麻醉"})
                else:
                    events.append({"event": item["event"], "method_category": "no_method_mentioned", "quote": None})
            payload = {
                "schema_version": "lx0609-anesthesia-method-semantics-v1",
                "events": events,
            }
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
                "_api_time": 0.01,
            }

    actual = await _run_doc_rule(
        "LX0609-04-04-03",
        llm_client=_LocalConfirmClient() if expected[0] == "not_applicable" else None,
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


def test_04_01_02_host_name_glued_location_and_admin_titles() -> None:
    """HIS host_name frequently appends '讨论地点：:...' and admin titles like '科主任'."""
    cases = [
        ("张三副主任医师讨论地点：:耳鼻咽喉科医师办公室", {"张三"}),
        ("李四主治医师讨论地点：:眼科医师办公室", {"李四"}),
        ("王五科主任讨论地点：:妇产科医生办公室", {"王五"}),
        ("赵六副主任讨论地点：:神经外科办公室", {"赵六"}),
        ("钱七讨论地点：:泌尿外科医生办公室", {"钱七"}),
        ("孙八医师查房讨论地点：:骨科示教室", {"孙八"}),
    ]
    for raw_host, expected in cases:
        parsed = surgery_doc._discussion_participants(
            [{"document_id": "d1", "host_name": raw_host, "discuss_staff": ""}]
        )
        assert parsed == expected, f"failed on {raw_host!r}: got {parsed!r}"

    # Labeled host signature inside host_summary is also extracted without leaking prose.
    summary_row = {
        "document_id": "d2",
        "host_name": "",
        "discuss_staff": "乙主刀主治医师",
        "host_summary": "患者术前检查完善，未参会丁医生曾会诊。\n主持人签名：周九主任医师",
    }
    people = surgery_doc._discussion_participants([summary_row])
    assert people == {"乙主刀", "周九"}
    assert "丁医生" not in people


@pytest.mark.asyncio
async def test_04_04_03_multi_surgery_pg_two_digit_tz_offset_matching() -> None:
    """PostgreSQL text timestamptz '+00'/'+08' offsets must parse cleanly in Python 3.10."""
    from app.services.luxian_0609.extended_document.shared import _parse_datetime

    # 2026-09-08 01:00:00+00 == 2026-09-08 09:00:00+08:00 (Asia/Shanghai)
    dt_utc = _parse_datetime("2026-09-08 01:00:00+00")
    dt_sh = _parse_datetime("2026-09-08 09:00:00+08")
    assert dt_utc is not None
    assert dt_utc == dt_sh

    # 2 surgeries with +00 offsets, only 1 anesthesia record matching surgery #2 -> non_compliant (missing #1)
    missing_one = await _run_doc_rule(
        "LX0609-04-04-03",
        surgery_record=(
            {
                "document_id": "surg-1",
                "surgery_name": "第一次手术",
                "anesthesia_method": "静吸复合全麻",
                "surgery_begin_time": "2026-09-05 01:00:00+00",
                "surgery_process": "第一台手术过程。",
            },
            {
                "document_id": "surg-2",
                "surgery_name": "第二次手术",
                "anesthesia_method": "静吸复合全麻",
                "surgery_begin_time": "2026-09-08 01:00:00+00",
                "surgery_process": "第二台手术过程。",
            },
        ),
        anesthesia_record=(
            {
                "document_id": "anes-2",
                "record_content": "手术开始时间：2026-09-08 09:00:00+08:00\n麻醉方式：静吸复合全麻",
            },
        ),
    )
    assert missing_one == ("non_compliant", "required_document_missing")

    # Both surgeries covered by matching anesthesia records -> compliant
    both_covered = await _run_doc_rule(
        "LX0609-04-04-03",
        surgery_record=(
            {
                "document_id": "surg-1",
                "surgery_name": "第一次手术",
                "anesthesia_method": "静吸复合全麻",
                "surgery_begin_time": "2026-09-05 01:00:00+00",
                "surgery_process": "第一台手术过程。",
            },
            {
                "document_id": "surg-2",
                "surgery_name": "第二次手术",
                "anesthesia_method": "静吸复合全麻",
                "surgery_begin_time": "2026-09-08 01:00:00+00",
                "surgery_process": "第二台手术过程。",
            },
        ),
        anesthesia_record=(
            {
                "document_id": "anes-1",
                "surgery_begin_datetime": "2026-09-05 09:00:00+08",
                "record_content": "麻醉方式：静吸复合全麻",
            },
            {
                "document_id": "anes-2",
                "record_content": "手术开始时间：2026-09-08 09:00:00+08:00\n麻醉方式：静吸复合全麻",
            },
        ),
    )
    assert both_covered == ("compliant", "requirement_satisfied")


def test_04_01_02_rescue_quote_grounding_allows_verbatim_chinese_sentence_up_to_300_chars() -> None:
    from app.services.luxian_0609.preop_discussion_rescue_verification import (
        MAX_QUOTE_CHARS,
        _quote_grounded,
    )

    assert MAX_QUOTE_CHARS >= 300
    long_sentence = (
        "患者突发剧烈腹痛伴休克表现，血压持续下降至80/50mmHg，心率增快至128次/分，血氧饱和度下降至88%，"
        "急诊CT提示空腔脏器穿孔并弥漫性腹膜炎、腹腔大量积液及膈下游离气体，经快速补液、输血及去甲肾上腺素持续泵入升压维持生命体征仍不稳定，"
        "病情危重随时可能危及生命，为紧急挽救患者生命，向家属充分告知手术风险后立即急诊入手术室行剖腹探查及穿孔修补术。"
    )
    assert 140 < len(long_sentence) <= MAX_QUOTE_CHARS
    body = f"入院病程记录：{long_sentence}术后转ICU监护。"
    assert _quote_grounded(long_sentence, sent_body=body, original_body=body) is True

    # Still rejects fabricated quotes and quotes exceeding MAX_QUOTE_CHARS
    assert _quote_grounded("捏造的抢救经过原句", sent_body=body, original_body=body) is False
    too_long = "病" * (MAX_QUOTE_CHARS + 1)
    assert _quote_grounded(too_long, sent_body=too_long, original_body=too_long) is False


def test_04_01_02_auxiliary_short_or_ellipsis_citation_dropped_when_grounded_citation_exists() -> None:
    import json
    from app.services.luxian_0609.preop_discussion_rescue_verification import (
        SCHEMA_VERSION,
        _parse_and_validate_response,
    )

    body_1 = "患者突发失血性休克，血压测不出，为挽救患者生命立即急诊手术。"
    body_2 = "急诊手术：是。术中见腹腔大量积血，持续升压维持生命体征。"
    prepared = [
        {
            "event_index": 1,
            "surgery_key": "S1",
            "documents": [
                {
                    "alias": "d1",
                    "document_ref": "doc-1",
                    "source_key": "daily_course_record",
                    "sent_body": body_1,
                    "original_body": body_1,
                },
                {
                    "alias": "d2",
                    "document_ref": "doc-2",
                    "source_key": "surgery_record",
                    "sent_body": body_2,
                    "original_body": body_2,
                },
            ],
        }
    ]

    def _resp(citations: list[dict[str, str]], verdict: str = "lifesaving_confirmed") -> dict:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "surgeries": [
                {
                    "surgery_key": "S1",
                    "verdict": verdict,
                    "summary": "急诊失血性休克为挽救生命立即手术",
                    "citations": citations,
                    "missing_evidence": [],
                }
            ],
        }
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps(payload, ensure_ascii=False)},
                }
            ]
        }

    # 1 grounded verbatim citation + 1 auxiliary 1-char quote -> keeps only verified citation
    verdicts = _parse_and_validate_response(
        _resp(
            [
                {"document_ref": "d1", "quote": "为挽救患者生命立即急诊手术"},
                {"document_ref": "d2", "quote": "是"},
            ]
        ),
        prepared,
    )
    assert len(verdicts[1].citations) == 1
    assert verdicts[1].citations[0].document_ref == "doc-1"

    # Sole ungrounded / ellipsis citation -> still fails closed with ValueError
    with pytest.raises(ValueError, match="citation_quote_not_grounded"):
        _parse_and_validate_response(
            _resp([{"document_ref": "d1", "quote": "失血性休克…立即急诊手术"}]),
            prepared,
        )

    # Cross-surgery / unknown document_ref -> still fails closed even when another citation is grounded
    with pytest.raises(ValueError, match="citation_ref_not_in_surgery_scope"):
        _parse_and_validate_response(
            _resp(
                [
                    {"document_ref": "d1", "quote": "为挽救患者生命立即急诊手术"},
                    {"document_ref": "d99", "quote": "不存在的文书引用"},
                ]
            ),
            prepared,
        )
