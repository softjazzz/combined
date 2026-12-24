"""MEDQC-D2-068-TECH-FIX-01 Track B 永久回归单测：
- P0-2 (C06 LX0609-09-01-02): 抢救记录事件依据句子编号非连续/不存在/跨文书的有界 1 次修复重试、严禁跨句拼接、严守原文锚定与 D1 document_ref 62 vs 64 长度校验。
- P0-4 (C30 LX0609-06-02-02): 肿瘤病理取材记录 4 种合法 checked_target_sources 组合（含 surgery_record + senior_course_record）全链路交付合同及非法展示事实严格 fail-closed。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services.luxian_0609 import rescue_record_completeness as rrc
from app.services.luxian_0609.canonical_result_finalizer import (
    CUSTOMER_RESULT_CONTRACT_VIOLATION,
    finalize_luxian_0609_executor_customer_display_facts,
    finalize_luxian_0609_reduced_customer_result,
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
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_tumor_pathology_execution import (
    execute_luxian_0609_native_tumor_pathology_rules,
)
from app.services.luxian_0609.tumor_pathology_result_mapping import (
    safe_tumor_pathology_customer_display_facts,
    tumor_pathology_customer_fact_status_is_valid,
)
from app.services.material_review import material_review


_CREATED_AT = "2026-12-10T12:00:00+08:00"
_EVAL_DATE = "2026-12-10"
_INST = "SYN-INST"
_PAT = "SYN-PAT-D2-B"
_VIS = "SYN-VIS-D2-B"

_RESCUE_BODY = (
    "患者突发呼吸困难、血氧饱和度下降至78%。"
    "立即通知值班医师及麻醉科床旁会诊。"
    "抢救时间：2026-12-08 10:15，予气管插管、呼吸机辅助通气及肾上腺素静推抢救。"
    "经积极抢救后患者自主心律恢复、生命体征趋稳。"
    "参加抢救医务人员：张伟主任医师、李敏主治医师。"
)

_RESCUE_BODY_2 = (
    "患者再次出现室颤伴意识丧失。"
    "抢救时间：2026-12-08 15:20，立即行胸外心脏按压及电除颤抢救。"
    "抢救后窦性心律恢复、血压回升。"
    "参加抢救医务人员：王强副主任医师、赵丽主治医师。"
)


def _make_session(
    rule_ids: tuple[str, ...],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    scopes: Mapping[str, Mapping[str, Any]] | None = None,
):
    scope_map = dict(scopes or {})

    def _reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        raw = rows_by_source.get(source_key)
        if raw is None and source_key == "inpat_registration.discharge_horizon":
            raw = rows_by_source.get("inpat_registration", ())
        if raw is None and source_key == "evaluation_context.horizon":
            raw = (
                {
                    "evaluation_as_of_date": _EVAL_DATE,
                    "evaluation_horizon_policy": "authoritative_discharge",
                    "evaluation_horizon_datetime": "2026-12-10 12:00:00",
                    "discharge_datetime": "2026-12-10 12:00:00",
                    "discharge_date": _EVAL_DATE,
                },
            )
        rows = tuple(dict(r) for r in (raw or ()))
        sc = scope_map.get(source_key) or {
            "protocol": auto_scope.PROTOCOL,
            "status": "available" if rows else "empty_confirmed",
            "coverage": "complete",
            "can_judge_clinical_absence": True,
            "row_count": len(rows),
            "publication": "receipt_verified",
        }
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=dict(sc),
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id=_INST,
        patient_id=_PAT,
        visit_id=_VIS,
        source_schema="cdm",
        created_at=_CREATED_AT,
        evaluation_as_of_date=_EVAL_DATE,
        row_reader=_reader,
    )


class _ScriptedLLM:
    def __init__(self, replies: Sequence[dict[str, Any] | str]) -> None:
        self._replies = list(replies)
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return False

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        idx = len(self.prompts)
        self.prompts.append(prompt)
        reply = self._replies[min(idx, len(self._replies) - 1)]
        content = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 110, "completion_tokens": 42, "total_tokens": 152},
        }


def _rescue_doc_entry(ref: str, body: str, occ_quote: str) -> dict[str, Any]:
    def _atom(sub: str) -> dict[str, Any]:
        start = body.index(sub)
        return {"state": "present", "start": start, "end": start + len(sub), "quote": sub}

    if body == _RESCUE_BODY:
        fields = {
            "condition_change": _atom("突发呼吸困难、血氧饱和度下降至78%"),
            "rescue_time": _atom("抢救时间：2026-12-08 10:15"),
            "rescue_measures": _atom("予气管插管、呼吸机辅助通气及肾上腺素静推抢救"),
            "rescue_outcome": _atom("经积极抢救后患者自主心律恢复、生命体征趋稳"),
            "participant_names": _atom("张伟主任医师、李敏主治医师"),
            "participant_titles": _atom("主任医师、李敏主治医师"),
        }
    else:
        fields = {
            "condition_change": _atom("再次出现室颤伴意识丧失"),
            "rescue_time": _atom("抢救时间：2026-12-08 15:20"),
            "rescue_measures": _atom("立即行胸外心脏按压及电除颤抢救"),
            "rescue_outcome": _atom("抢救后窦性心律恢复、血压回升"),
            "participant_names": _atom("王强副主任医师、赵丽主治医师"),
            "participant_titles": _atom("副主任医师、赵丽主治医师"),
        }
    return {
        "document_ref": ref,
        "rescue_occurred": {"status": "occurred", "quote": occ_quote},
        "fields": fields,
    }


def _rescue_payload(entries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {"schema_version": "lx0609-rescue-content-v4", "documents": list(entries)}


def _rescue_session(bodies: Sequence[str] = (_RESCUE_BODY,)):
    rows = [
        {
            "document_id": f"R-D2-{idx}",
            "document_status": "Save",
            "record_time": f"2026-12-08 1{idx}:00:00",
            "record_content": body,
        }
        for idx, body in enumerate(bodies, start=1)
    ]
    return _make_session(
        ("LX0609-09-01-02",),
        {"rescue_record": rows, "inpat_nondrug_order.rescue_order": []},
    )


# ===========================================================================
# P0-2 (C06 LX0609-09-01-02): Rescue Evidence Sentence Validation & Repair
# ===========================================================================


@pytest.mark.unit
def test_p02_prompt_explicitly_forbids_non_contiguous_and_cross_doc_sentence_ids() -> None:
    doc = rrc._Document(
        document_ref="a" * 64,
        document_id="R-D2-1",
        record_time="2026-12-08 11:00:00",
        body=_RESCUE_BODY,
        scope="complete",
        python_time=rrc._python_time(_RESCUE_BODY),
    )
    prompt = rrc._prompt((doc,))
    assert "严格连续相邻" in prompt
    assert "D1-S1,D1-S2" in prompt
    assert "非连续编号" in prompt
    assert "严禁引用其他文书的句子编号" in prompt


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("occ_quote", ["D1-S3", "D1-S1,D1-S2"])
async def test_p02_single_and_contiguous_sentence_ids_pass_in_one_call(occ_quote: str) -> None:
    session = _rescue_session()
    real_ref, _ = session.materials.document_rows("rescue_record", snapshot=session.snapshot)[0]
    assert len(real_ref) == 64

    llm = _ScriptedLLM([_rescue_payload([_rescue_doc_entry(real_ref, _RESCUE_BODY, occ_quote)])])
    with material_review():
        ex = await rrc.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=llm,
        )
    assert ex.llm_call_count == 1
    assert ex.decisions[0].evidence_state is EvidenceState.SUFFICIENT
    assert ex.decisions[0].qc_direction is QcDirection.SATISFIED
    assert ex.model_failure_diagnostics is None


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("repaired_quote", ["D1-S3", "D1-S3,D1-S4"])
async def test_p02_non_contiguous_sentence_ids_never_stitched_and_recovers_on_single_retry(
    repaired_quote: str,
) -> None:
    session = _rescue_session()
    real_ref, _ = session.materials.document_rows("rescue_record", snapshot=session.snapshot)[0]
    doc = rrc._Document(
        document_ref=real_ref,
        document_id="R-D2-1",
        record_time="2026-12-08 11:00:00",
        body=_RESCUE_BODY,
        scope="complete",
        python_time=rrc._python_time(_RESCUE_BODY),
    )
    bad_payload = _rescue_payload([_rescue_doc_entry(real_ref, _RESCUE_BODY, "D1-S1,D1-S3,D1-S4")])
    good_payload = _rescue_payload([_rescue_doc_entry(real_ref, _RESCUE_BODY, repaired_quote)])

    # Direct _parse MUST reject (never stitch non-contiguous sentences!)
    with pytest.raises(rrc._RecoverableFormatError) as exc_info:
        rrc._parse({"content": bad_payload}, (doc,))
    assert exc_info.value.validation_code == "non_contiguous_sentence_ids"
    assert exc_info.value.stage == "evidence_validation"

    llm = _ScriptedLLM([bad_payload, good_payload])
    with material_review():
        ex = await rrc.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=llm,
        )
    assert ex.llm_call_count == 2
    assert len(llm.prompts) == 2
    assert "non_contiguous_sentence_ids" in llm.prompts[1]
    assert "严禁跳句拼接非连续编号" in llm.prompts[1]
    assert ex.decisions[0].evidence_state is EvidenceState.SUFFICIENT
    assert ex.decisions[0].qc_direction is QcDirection.SATISFIED
    assert ex.model_failure_diagnostics is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p02_non_contiguous_sentence_ids_fails_strictly_if_retry_still_invalid() -> None:
    session = _rescue_session()
    real_ref, _ = session.materials.document_rows("rescue_record", snapshot=session.snapshot)[0]
    bad_payload = _rescue_payload([_rescue_doc_entry(real_ref, _RESCUE_BODY, "D1-S1,D1-S3,D1-S4")])
    good_payload = _rescue_payload([_rescue_doc_entry(real_ref, _RESCUE_BODY, "D1-S3")])

    # 3 replies queued to prove strict cap at 2 calls (1 initial + 1 repair retry)
    llm = _ScriptedLLM([bad_payload, bad_payload, good_payload])
    with material_review():
        ex = await rrc.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=llm,
        )
    assert ex.llm_call_count == 2
    dec = ex.decisions[0]
    assert dec.applicability is ApplicabilityState.ERROR
    assert dec.evidence_state is EvidenceState.TECHNICAL_ERROR
    assert dec.qc_direction is QcDirection.UNKNOWN
    assert dec.reason_code == "model_invalid_output"
    diag = ex.model_failure_diagnostics
    assert diag is not None
    assert diag["execution_stage"] == "evidence_validation"
    assert diag["error_subtype"] == "model_invalid_output"
    assert diag["retry_triggered"] is True
    assert diag["evidence_verified"] is False
    assert "evidence_grounding_failed" in diag["validation_codes"]
    assert "format_repair_failed" in diag["validation_codes"]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("bad_token", ["D1-S99", "D2-S1"])
async def test_p02_nonexistent_and_cross_doc_sentence_ids_retry_success_and_failure(
    bad_token: str,
) -> None:
    # Include 2 documents so D2-S1 is a genuinely valid sentence ID on doc 2,
    # verifying doc 1 CANNOT cross-reference doc 2's sentence ID!
    session = _rescue_session((_RESCUE_BODY, _RESCUE_BODY_2))
    rows = session.materials.document_rows("rescue_record", snapshot=session.snapshot)
    ref1, ref2 = rows[0][0], rows[1][0]
    doc1 = rrc._Document(ref1, "R-D2-1", "2026-12-08 11:00:00", _RESCUE_BODY, "complete", rrc._python_time(_RESCUE_BODY))
    doc2 = rrc._Document(ref2, "R-D2-2", "2026-12-08 12:00:00", _RESCUE_BODY_2, "complete", rrc._python_time(_RESCUE_BODY_2))

    bad_payload = _rescue_payload([
        _rescue_doc_entry(ref1, _RESCUE_BODY, bad_token),
        _rescue_doc_entry(ref2, _RESCUE_BODY_2, "D2-S2"),
    ])
    good_payload = _rescue_payload([
        _rescue_doc_entry(ref1, _RESCUE_BODY, "D1-S3"),
        _rescue_doc_entry(ref2, _RESCUE_BODY_2, "D2-S2"),
    ])

    with pytest.raises(rrc._RecoverableFormatError) as exc_info:
        rrc._parse({"content": bad_payload}, (doc1, doc2))
    assert exc_info.value.validation_code == "evidence_grounding_failed"
    assert exc_info.value.stage == "evidence_validation"

    # 1) Retry succeeds -> sufficient / compliant in 2 calls
    llm_ok = _ScriptedLLM([bad_payload, good_payload])
    with material_review():
        ex_ok = await rrc.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=llm_ok,
        )
    assert ex_ok.llm_call_count == 2
    assert "evidence_grounding_failed" in llm_ok.prompts[1]
    assert "严禁填写不存在的编号或引用其他文书的句子编号" in llm_ok.prompts[1]
    assert ex_ok.decisions[0].evidence_state is EvidenceState.SUFFICIENT
    assert ex_ok.decisions[0].qc_direction is QcDirection.SATISFIED

    # 2) Retry still fails -> strict technical_error in 2 calls
    llm_fail = _ScriptedLLM([bad_payload, bad_payload, good_payload])
    with material_review():
        ex_fail = await rrc.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=llm_fail,
        )
    assert ex_fail.llm_call_count == 2
    assert ex_fail.decisions[0].evidence_state is EvidenceState.TECHNICAL_ERROR
    assert ex_fail.decisions[0].reason_code == "model_invalid_output"
    diag = ex_fail.model_failure_diagnostics
    assert diag is not None
    assert diag["execution_stage"] == "evidence_validation"
    assert diag["retry_triggered"] is True
    assert "evidence_grounding_failed" in diag["validation_codes"]
    assert "format_repair_failed" in diag["validation_codes"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p02_unbound_verbatim_quote_strictly_rejected_without_retry() -> None:
    session = _rescue_session()
    real_ref, _ = session.materials.document_rows("rescue_record", snapshot=session.snapshot)[0]
    bad_payload = _rescue_payload([
        _rescue_doc_entry(real_ref, _RESCUE_BODY, "该句完全不存在于当前抢救记录正文中。"),
    ])
    good_payload = _rescue_payload([_rescue_doc_entry(real_ref, _RESCUE_BODY, "D1-S3")])

    llm = _ScriptedLLM([bad_payload, good_payload])
    with material_review():
        ex = await rrc.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=llm,
        )
    assert ex.llm_call_count == 1
    assert ex.decisions[0].evidence_state is EvidenceState.TECHNICAL_ERROR
    assert ex.decisions[0].reason_code == "model_invalid_output"
    assert ex.model_failure_diagnostics is not None
    assert ex.model_failure_diagnostics["retry_triggered"] is False
    assert "evidence_grounding_failed" in ex.model_failure_diagnostics["validation_codes"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p02_d1_document_ref_62_vs_64_mismatch_strictly_rejected() -> None:
    session = _rescue_session()
    real_ref, _ = session.materials.document_rows("rescue_record", snapshot=session.snapshot)[0]
    assert len(real_ref) == 64
    truncated_ref_62 = real_ref[:62]
    assert len(truncated_ref_62) == 62

    bad_payload = _rescue_payload([_rescue_doc_entry(truncated_ref_62, _RESCUE_BODY, "D1-S3")])
    good_payload = _rescue_payload([_rescue_doc_entry(real_ref, _RESCUE_BODY, "D1-S3")])

    llm = _ScriptedLLM([bad_payload, good_payload])
    with material_review():
        ex = await rrc.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=llm,
        )
    assert ex.llm_call_count == 1
    assert ex.decisions[0].evidence_state is EvidenceState.TECHNICAL_ERROR
    assert ex.decisions[0].reason_code == "model_invalid_output"
    assert ex.model_failure_diagnostics is not None
    assert ex.model_failure_diagnostics["retry_triggered"] is False


# ===========================================================================
# P0-4 (C30 LX0609-06-02-02): Tumor Pathology Sampling Display Facts Contract
# ===========================================================================


def _c30_base_rows(
    *,
    include_surgery: bool = True,
    include_daily: bool = True,
    include_senior: bool = True,
    two_events: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    masters = [
        {
            "document_id": "PM-C30-1",
            "pathology_id": "PATH-C30-1",
            "specimen_name": "右肺上叶结节切除标本",
            "apply_time": "2026-12-05 11:00:00",
        }
    ]
    reports = [
        {
            "document_id": "PR-C30-1",
            "pathology_id": "PATH-C30-1",
            "specimen_name": "右肺上叶结节切除标本",
            "report_time": "2026-12-07 14:30:00",
            "pathology_diagnosis": "右肺上叶浸润性腺癌。",
            "report_status": "已审核",
            "record_content": "标本名称：右肺上叶结节切除标本。病理诊断：右肺上叶浸润性腺癌。",
        }
    ]
    if two_events:
        masters.append(
            {
                "document_id": "PM-C30-2",
                "pathology_id": "PATH-C30-2",
                "specimen_name": "纵隔淋巴结活检标本",
                "apply_time": "2026-12-05 11:20:00",
            }
        )
        reports.append(
            {
                "document_id": "PR-C30-2",
                "pathology_id": "PATH-C30-2",
                "specimen_name": "纵隔淋巴结活检标本",
                "report_time": "2026-12-07 15:00:00",
                "pathology_diagnosis": "纵隔淋巴结反应性增生。",
                "report_status": "已审核",
                "record_content": "标本名称：纵隔淋巴结活检标本。病理诊断：纵隔淋巴结反应性增生。",
            }
        )
    return {
        "pathology_exam_master": masters,
        "pathology_exam_report": reports,
        "surgery_record": (
            [
                {
                    "document_id": "SR-C30-1",
                    "document_status": "Save",
                    "surgery_begin_time": "2026-12-05 09:00:00",
                    "record_time": "2026-12-05 13:00:00",
                    "record_content": "术中完整切除右肺上叶结节，切取标本送常规病理检查。",
                    "surgery_process": "术中完整切除右肺上叶结节，切取标本送常规病理检查。",
                }
            ]
            if include_surgery
            else []
        ),
        "daily_course_record": (
            [
                {
                    "document_id": "DC-C30-1",
                    "document_status": "Save",
                    "record_time": "2026-12-06 09:00:00",
                    "record_content": "今日行内镜下活检取胃窦黏膜组织送常规病理检查，术后生命体征平稳。",
                }
            ]
            if include_daily
            else []
        ),
        "senior_course_record": (
            [
                {
                    "document_id": "SC-C30-1",
                    "document_status": "Save",
                    "record_time": "2026-12-06 10:00:00",
                    "record_content": "主任医师查房：昨日已取纵隔淋巴结及右肺上叶结节标本送病理检查，待病理回报。",
                }
            ]
            if include_senior
            else []
        ),
        "inpat_registration": [
            {
                "admission_datetime": "2026-12-04 08:00:00",
                "discharge_datetime": "2026-12-10 12:00:00",
            }
        ],
    }


class _PathologyDocLLM:
    def __init__(self, assignments: Sequence[tuple[str, str] | None]) -> None:
        self._assignments = list(assignments)

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        marker = "INPUT_JSON="
        data = json.loads(prompt[prompt.index(marker) + len(marker):])
        docs_by_label = {doc["source_type"]: doc["document"] for doc in data["documents"]}
        items = []
        for idx, ev in enumerate(data["pathology_events"]):
            target = self._assignments[min(idx, len(self._assignments) - 1)]
            if target is None:
                items.append(
                    {"event": ev["event"], "state": "not_documented", "document": None, "quote": None}
                )
            else:
                label, quote = target
                items.append(
                    {
                        "event": ev["event"],
                        "state": "documented",
                        "document": docs_by_label[label],
                        "quote": quote,
                    }
                )
        reply = {"schema_version": "lx0609-pathology-documentation-facts-v1", "events": items}
        return {
            "choices": [{"message": {"content": json.dumps(reply, ensure_ascii=False)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 35, "total_tokens": 155},
        }


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("assignments", "two_events", "expected_documented"),
    [
        ([("手术记录", "术中完整切除右肺上叶结节，切取标本送常规病理检查。")], False, ["surgery_record"]),
        ([("上级医师查房记录", "昨日已取纵隔淋巴结及右肺上叶结节标本送病理检查")], False, ["senior_course_record"]),
        (
            [
                ("手术记录", "术中完整切除右肺上叶结节，切取标本送常规病理检查。"),
                ("上级医师查房记录", "昨日已取纵隔淋巴结及右肺上叶结节标本送病理检查"),
            ],
            True,
            ["surgery_record", "senior_course_record"],
        ),
    ],
)
async def test_p04_c30_surgical_plus_senior_compliant_passes_full_finalizer_contract(
    assignments: Sequence[tuple[str, str]],
    two_events: bool,
    expected_documented: list[str],
) -> None:
    session = _make_session(
        ("LX0609-06-02-02",),
        _c30_base_rows(include_surgery=True, include_daily=True, include_senior=True, two_events=two_events),
    )
    with material_review():
        res = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-06-02-02",),
            wrapper_rules=[],
            evidence_payload={},
            institute_id=_INST,
            patient_id=_PAT,
            visit_id=_VIS,
            source_schema="cdm",
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=("LX0609-06-02-02",),
            llm_client=_PathologyDocLLM(assignments),
        )
        raw_facts = dict(res.customer_display_facts)["LX0609-06-02-02"]
        assert raw_facts["checked_target_sources"] == [
            {"source": "surgery_record", "state": "present"},
            {"source": "senior_course_record", "state": "present"},
        ]
        assert raw_facts["documented_sources"] == expected_documented

        safe_facts = safe_tumor_pathology_customer_display_facts(
            rule_id="LX0609-06-02-02", raw=raw_facts
        )
        assert safe_facts is not None
        assert safe_facts["checked_target_sources"] == raw_facts["checked_target_sources"]
        assert safe_facts["documented_sources"] == expected_documented
        assert (
            tumor_pathology_customer_fact_status_is_valid(
                rule_id="LX0609-06-02-02", status="compliant", safe_facts=safe_facts
            )
            is True
        )

        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res.decisions,
            snapshot=session.snapshot,
            expected_rule_ids=("LX0609-06-02-02",),
            evidence_materials=session.materials,
        )
        assert reduced[0].final_state == "compliant"

        finalized = finalize_luxian_0609_reduced_customer_result(
            decision=reduced[0],
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert finalized["status"] == "compliant"
    assert finalized["customer_display_facts"] == safe_facts
    assert "delivery_contract_diagnostics" not in (finalized.get("metadata") or {})


@pytest.mark.unit
def test_p04_c30_surgical_plus_senior_non_compliant_passes_full_finalizer_contract() -> None:
    session = _make_session(
        ("LX0609-06-02-02",),
        _c30_base_rows(include_surgery=True, include_daily=True, include_senior=True),
    )
    master_ref = session.materials.document_rows("pathology_exam_master", snapshot=session.snapshot)[0][0]
    report_ref = session.materials.document_rows("pathology_exam_report", snapshot=session.snapshot)[0][0]
    surgery_ref = session.materials.document_rows("surgery_record", snapshot=session.snapshot)[0][0]
    senior_ref = session.materials.document_rows("senior_course_record", snapshot=session.snapshot)[0][0]

    raw_facts = {
        "failure_kind": "pathology_sampling_not_documented",
        "pathology_trigger_sources": ["pathology_exam_master", "pathology_exam_report"],
        "checked_target_sources": [
            {"source": "surgery_record", "state": "present"},
            {"source": "senior_course_record", "state": "present"},
        ],
    }
    decision = RuleDecision(
        rule_id="LX0609-06-02-02",
        snapshot_hash=session.snapshot.snapshot_hash,
        applicability=ApplicabilityState.APPLICABLE,
        evidence_state=EvidenceState.SUFFICIENT,
        qc_direction=QcDirection.DEFECT,
        reason_code="requirement_violated",
        fact_refs=(master_ref, report_ref, surgery_ref, senior_ref),
        evaluator_version="lx0609-tumor-pathology-v2",
        confidence=1.0,
    )
    with material_review():
        safe_facts = safe_tumor_pathology_customer_display_facts(
            rule_id="LX0609-06-02-02", raw=raw_facts
        )
        assert safe_facts == raw_facts
        assert (
            tumor_pathology_customer_fact_status_is_valid(
                rule_id="LX0609-06-02-02", status="non_compliant", safe_facts=safe_facts
            )
            is True
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            snapshot=session.snapshot,
            expected_rule_ids=("LX0609-06-02-02",),
            evidence_materials=session.materials,
        )
        finalized = finalize_luxian_0609_reduced_customer_result(
            decision=reduced[0],
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert finalized["status"] == "non_compliant"
    assert finalized["customer_display_facts"] == safe_facts
    assert "delivery_contract_diagnostics" not in (finalized.get("metadata") or {})


@pytest.mark.unit
@pytest.mark.parametrize(
    ("checked", "documented"),
    [
        ([{"source": "surgery_record", "state": "present"}], ["surgery_record"]),
        (
            [
                {"source": "surgery_record", "state": "present"},
                {"source": "senior_course_record", "state": "present"},
            ],
            ["senior_course_record"],
        ),
        (
            [
                {"source": "surgery_record", "state": "empty"},
                {"source": "daily_course_record", "state": "present"},
            ],
            ["daily_course_record"],
        ),
        (
            [
                {"source": "surgery_record", "state": "empty"},
                {"source": "daily_course_record", "state": "present"},
                {"source": "senior_course_record", "state": "present"},
            ],
            ["daily_course_record", "senior_course_record"],
        ),
    ],
)
def test_p04_all_four_legal_target_combinations_pass_compliant_and_non_compliant(
    checked: list[dict[str, str]], documented: list[str]
) -> None:
    compliant_facts = {
        "verification_kind": "pathology_sampling_documentation_check",
        "pathology_trigger_sources": ["pathology_exam_report"],
        "checked_target_sources": checked,
        "documented_sources": documented,
        "requirement_met": True,
    }
    safe_ok = safe_tumor_pathology_customer_display_facts(
        rule_id="LX0609-06-02-02", raw=compliant_facts
    )
    assert safe_ok == compliant_facts
    assert tumor_pathology_customer_fact_status_is_valid(
        rule_id="LX0609-06-02-02", status="compliant", safe_facts=safe_ok
    ) is True

    non_compliant_facts = {
        "failure_kind": "pathology_sampling_not_documented",
        "pathology_trigger_sources": ["pathology_exam_master", "pathology_exam_report"],
        "checked_target_sources": checked,
    }
    safe_nc = safe_tumor_pathology_customer_display_facts(
        rule_id="LX0609-06-02-02", raw=non_compliant_facts
    )
    assert safe_nc == non_compliant_facts
    assert tumor_pathology_customer_fact_status_is_valid(
        rule_id="LX0609-06-02-02", status="non_compliant", safe_facts=safe_nc
    ) is True


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "bad_facts"),
    [
        # Missing documented_sources
        (
            "compliant",
            {
                "verification_kind": "pathology_sampling_documentation_check",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "surgery_record", "state": "present"},
                    {"source": "senior_course_record", "state": "present"},
                ],
                "requirement_met": True,
            },
        ),
        # Empty documented_sources
        (
            "compliant",
            {
                "verification_kind": "pathology_sampling_documentation_check",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "surgery_record", "state": "present"},
                    {"source": "senior_course_record", "state": "present"},
                ],
                "documented_sources": [],
                "requirement_met": True,
            },
        ),
        # Illegal source: pathology_exam_report
        (
            "compliant",
            {
                "verification_kind": "pathology_sampling_documentation_check",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "surgery_record", "state": "present"},
                    {"source": "senior_course_record", "state": "present"},
                ],
                "documented_sources": ["pathology_exam_report"],
                "requirement_met": True,
            },
        ),
        # Illegal source: admission_record
        (
            "compliant",
            {
                "verification_kind": "pathology_sampling_documentation_check",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "surgery_record", "state": "present"},
                    {"source": "senior_course_record", "state": "present"},
                ],
                "documented_sources": ["admission_record"],
                "requirement_met": True,
            },
        ),
        # documented_sources not in checked_target_sources
        (
            "compliant",
            {
                "verification_kind": "pathology_sampling_documentation_check",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "surgery_record", "state": "present"},
                    {"source": "senior_course_record", "state": "present"},
                ],
                "documented_sources": ["daily_course_record"],
                "requirement_met": True,
            },
        ),
        # requirement_met=False on compliant
        (
            "compliant",
            {
                "verification_kind": "pathology_sampling_documentation_check",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "surgery_record", "state": "present"},
                    {"source": "senior_course_record", "state": "present"},
                ],
                "documented_sources": ["surgery_record"],
                "requirement_met": False,
            },
        ),
        # Illegal checked_target_sources combinations
        (
            "compliant",
            {
                "verification_kind": "pathology_sampling_documentation_check",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "senior_course_record", "state": "present"},
                ],
                "documented_sources": ["senior_course_record"],
                "requirement_met": True,
            },
        ),
        (
            "compliant",
            {
                "verification_kind": "pathology_sampling_documentation_check",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "senior_course_record", "state": "present"},
                    {"source": "surgery_record", "state": "present"},
                ],
                "documented_sources": ["surgery_record"],
                "requirement_met": True,
            },
        ),
        (
            "non_compliant",
            {
                "failure_kind": "pathology_sampling_not_documented",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "daily_course_record", "state": "present"},
                    {"source": "senior_course_record", "state": "present"},
                ],
            },
        ),
        (
            "non_compliant",
            {
                "failure_kind": "pathology_sampling_not_documented",
                "pathology_trigger_sources": ["pathology_exam_report"],
                "checked_target_sources": [
                    {"source": "surgery_record", "state": "present"},
                    {"source": "pathology_exam_report", "state": "present"},
                ],
            },
        ),
    ],
)
def test_p04_illegal_facts_strictly_blocked_by_validator_and_finalizer(
    status: str, bad_facts: dict[str, Any]
) -> None:
    safe_facts = safe_tumor_pathology_customer_display_facts(
        rule_id="LX0609-06-02-02", raw=bad_facts
    )
    assert safe_facts is None
    assert (
        tumor_pathology_customer_fact_status_is_valid(
            rule_id="LX0609-06-02-02", status=status, safe_facts=safe_facts
        )
        is False
    )
    with material_review():
        finalized, handled = finalize_luxian_0609_executor_customer_display_facts(
            result={
                "rule_id": "LX0609-06-02-02",
                "status": status,
                "reason_code": "pathology_sampling_recorded" if status == "compliant" else "pathology_sampling_not_documented",
                "customer_display_facts": bad_facts,
            },
            raw_facts=bad_facts,
        )
    assert handled is True
    assert finalized["status"] == "technical_error"
    assert finalized["reason_code"] == CUSTOMER_RESULT_CONTRACT_VIOLATION
    assert "customer_display_facts" not in finalized
    diag = (finalized.get("metadata") or {}).get("delivery_contract_diagnostics")
    assert diag is not None
    assert diag["failure_kind"] == "display_facts_contract_violation"
