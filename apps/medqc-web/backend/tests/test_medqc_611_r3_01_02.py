"""MEDQC-611-BUSINESS-FIX-01-R3 Track 1 永久回归测试集（R3-01 / R3-02）。

全部为确定性隔离测试（零真实网络、零真实模型调用、零真实患者病历）：
- R3-01（11类）：截断材料进入非事件排除前的安全保护（围术期 04-01-01/04-02-01/04-04-03/04-05-03
  与病理 06-02-01/06-02-02/06-02-03；每类均覆盖候选层 + 适用性/解析层 + 正式最终规则状态）；
- R3-02（12类）：取消手术后术前准备来源覆盖保护（LX0609-04-01-01；覆盖条件 A 正向未准备证据、
  条件 B 五类准备来源覆盖完整验证、无固定时间阈值、时序/多台隔离/异常/冲突与正式执行链收口）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services.llm_token_budget import BudgetVerdict
from app.services.luxian_0609 import (
    native_extended_document_execution as extended_exec,
    native_surgery_document_execution as surgery_doc,
    native_surgery_gate_execution as surgery_gate,
    native_tumor_pathology_execution as tumor_exec,
    pathology_trigger_absence as patho_absence,
    perioperative_trigger_absence as periop_absence,
    surgery_applicability,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    enforce_luxian_0609_customer_result_contract,
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.material_review import material_review

PERIOP_FOUR_RULES = (
    "LX0609-04-01-01",
    "LX0609-04-02-01",
    "LX0609-04-04-03",
    "LX0609-04-05-03",
)
PATHOLOGY_THREE_RULES = (
    "LX0609-06-02-01",
    "LX0609-06-02-02",
    "LX0609-06-02-03",
)
PREOP_FIVE_TABLES = (
    "presurg_discussion",
    "surgery_risk_assessment",
    "surgery_inform_consent",
    "preane_surveil_record",
    "presurg_summary",
)


@pytest.fixture(autouse=True)
def _reset_caches() -> None:
    periop_absence._SNAPSHOT_CACHE.clear()
    periop_absence._INFLIGHT.clear()
    patho_absence._SNAPSHOT_CACHE.clear()
    patho_absence._INFLIGHT.clear()
    patho_absence._VERIFIED_ABSENCE.clear()


def _cdm_auto_state(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    identity: tuple[str, str, str] = ("SYN-I", "SYN-P", "SYN-V"),
    binding: str | None = None,
    verified_sources: Sequence[str] = (),
    source_status_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    verified = set(verified_sources)
    sources: dict[str, dict[str, Any]] = {}
    all_keys = set(rows_by_source) | verified | set(source_status_overrides or {})
    for key in sorted(all_keys):
        rows = list(rows_by_source.get(key, ()))
        if key in (source_status_overrides or {}):
            sources[key] = {"protocol": auto_scope.PROTOCOL, **dict((source_status_overrides or {})[key])}
        elif key in verified:
            sources[key] = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty",
                "coverage": "complete",
                "can_judge_clinical_absence": True,
                "publication": "verified",
            }
        else:
            sources[key] = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty_unconfirmed",
                "coverage": "unknown",
                "can_judge_clinical_absence": False,
                "publication": "receipt_unverified",
            }
    return {
        "identity": list(identity),
        "binding": binding or f"auto:{':'.join(identity)}",
        "tables": {k: list(v) for k, v in rows_by_source.items()},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": sources,
        },
    }


def _build_session(
    rules: tuple[str, ...],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    identity: tuple[str, str, str] = ("SYN-I", "SYN-P", "SYN-V"),
    verified_sources: Sequence[str] = (),
    source_status_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    truncated_sources: Sequence[str] = (),
    created_at: str = "2026-10-15T12:00:00+08:00",
    horizon_date: str = "2026-10-15",
    discharge_datetime: str | None = "2026-10-12 10:00:00",
    additional_sources: Sequence[str] = (),
):
    verified = set(verified_sources)
    truncated_set = set(truncated_sources)
    overrides = dict(source_status_overrides or {})

    def reader(**kw: Any) -> SnapshotSourceRows:
        key = kw["source_key"]
        rows = list(rows_by_source.get(key, ()))
        if key in overrides:
            scope = {"protocol": auto_scope.PROTOCOL, **dict(overrides[key])}
        elif key in verified:
            scope = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty",
                "coverage": "complete",
                "can_judge_clinical_absence": True,
                "publication": "verified",
            }
        else:
            scope = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty_unconfirmed",
                "coverage": "unknown",
                "can_judge_clinical_absence": False,
                "publication": "receipt_unverified",
            }
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=key in truncated_set,
            limit_rows=200,
            material_scope=scope,
        )

    horizon_snapshot = None
    if discharge_datetime:
        horizon_snapshot = {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "record_scene": "final",
            "evaluation_basis": "discharge_datetime",
            "resolution_status": "resolved",
            "evaluation_horizon": discharge_datetime[:10],
            "admission_datetime": "2026-10-01 08:00:00",
            "discharge_datetime": discharge_datetime,
            "discharge_time_precision": "datetime",
        }
    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rules,
        institute_id=identity[0],
        patient_id=identity[1],
        visit_id=identity[2],
        source_schema=None,
        created_at=created_at,
        evaluation_as_of_date=horizon_date,
        evaluation_horizon_snapshot=horizon_snapshot,
        row_reader=reader,
        additional_source_keys=tuple(additional_sources),
    )


class _StubLLM:
    def __init__(self, responder: Any, *, delay_seconds: float = 0.0) -> None:
        self._responder = responder
        self._delay = delay_seconds
        self.calls: int = 0
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    def probe_budget(self, prompt: str, **_kwargs: Any) -> BudgetVerdict:
        return BudgetVerdict(
            status="ACCEPT",
            prompt_tokens=max(1, len(prompt) // 4),
            max_completion_tokens=1024,
            context_window=65536,
            safety_margin=1024,
            available_prompt_budget=63000,
            reason="ok",
        )

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        call_no = self.calls
        self.prompts.append(prompt)
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        if callable(self._responder):
            item = self._responder(prompt, call_no, kwargs)
        else:
            seq = list(self._responder)
            item = seq[min(call_no - 1, len(seq) - 1)]
        if isinstance(item, Exception):
            raise item
        content = json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else str(item)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
        }


def _base_periop_rows(
    *,
    discharge_docs: Sequence[Mapping[str, Any]] = (),
    daily_docs: Sequence[Mapping[str, Any]] = (),
    senior_docs: Sequence[Mapping[str, Any]] = (),
    first_docs: Sequence[Mapping[str, Any]] = (),
    extra: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, list[dict[str, Any]]] = {
        "inpat_registration": [
            {"admission_datetime": "2026-10-01 08:00:00", "discharge_datetime": "2026-10-12 10:00:00"}
        ],
        "discharge_record": [dict(r) for r in discharge_docs],
        "daily_course_record": [dict(r) for r in daily_docs],
        "senior_course_record": [dict(r) for r in senior_docs],
        "first_course_record": [dict(r) for r in first_docs],
        "surgery_record": [],
        "anesthesia_record": [],
        "surgery_safecheck_record": [],
        "surgery_application": [],
        "surgery_risk_assessment": [],
        "inpat_nondrug_order": [],
        "presurg_summary": [],
        "postsurg_firstcourse_record": [],
    }
    for k, v in (extra or {}).items():
        rows[k] = [dict(r) for r in v]
    return rows


def _base_pathology_rows(
    *,
    discharge_docs: Sequence[Mapping[str, Any]] = (),
    daily_docs: Sequence[Mapping[str, Any]] = (),
    senior_docs: Sequence[Mapping[str, Any]] = (),
    first_docs: Sequence[Mapping[str, Any]] = (),
    extra: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, list[dict[str, Any]]] = {
        "inpat_registration": [
            {"admission_datetime": "2026-10-01 08:00:00", "discharge_datetime": "2026-10-12 10:00:00"}
        ],
        "discharge_record": [dict(r) for r in discharge_docs],
        "daily_course_record": [dict(r) for r in daily_docs],
        "senior_course_record": [dict(r) for r in senior_docs],
        "first_course_record": [dict(r) for r in first_docs],
        "pathology_exam_master": [],
        "pathology_exam_report": [],
        "surgery_record": [],
        "inpat_nondrug_order": [],
    }
    for k, v in (extra or {}).items():
        rows[k] = [dict(r) for r in v]
    return rows


async def _run_periop_four_rules(
    *,
    session: Any,
    llm_client: Any,
) -> dict[str, tuple[str, str]]:
    """执行围术期 4 条正式规则并经 binding + reduction 收口，返回 {rule_id: (final_state, reason_code)}。"""
    doc_res = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
        rule_ids=("LX0609-04-01-01", "LX0609-04-04-03"),
        decision_rule_ids=("LX0609-04-01-01", "LX0609-04-04-03"),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=llm_client,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    identity = tuple((material.current() or {}).get("identity") or ("SYN-I", "SYN-P", "SYN-V"))
    gate_res = await surgery_gate.execute_luxian_0609_native_surgery_gate_rules(
        rule_ids=("LX0609-04-02-01",),
        decision_rule_ids=("LX0609-04-02-01",),
        wrapper_rules=(),
        evidence_payload=None,
        institute_id=str(identity[0]),
        patient_id=str(identity[1]),
        visit_id=str(identity[2]),
        source_schema=None,
        llm_client=llm_client,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    ext_res = await extended_exec.execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-03",),
        decision_rule_ids=("LX0609-04-05-03",),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=llm_client,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=(*doc_res.decisions, *gate_res.decisions, *ext_res.decisions),
        expected_rule_ids=PERIOP_FOUR_RULES,
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    return {item.rule_id: (item.final_state.value, item.reason_code) for item in reduced}


async def _run_pathology_three_rules(
    *,
    session: Any,
    llm_client: Any,
) -> dict[str, tuple[str, str]]:
    """执行病理 3 条正式规则并经 binding + reduction 收口，返回 {rule_id: (final_state, reason_code)}。"""
    identity = tuple((material.current() or {}).get("identity") or ("SYN-I", "SYN-P", "SYN-V"))
    ex = await tumor_exec.execute_luxian_0609_native_tumor_pathology_rules(
        rule_ids=PATHOLOGY_THREE_RULES,
        decision_rule_ids=PATHOLOGY_THREE_RULES,
        wrapper_rules=(),
        evidence_payload=None,
        institute_id=str(identity[0]),
        patient_id=str(identity[1]),
        visit_id=str(identity[2]),
        source_schema=None,
        llm_client=llm_client,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=ex.decisions,
        expected_rule_ids=PATHOLOGY_THREE_RULES,
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    return {item.rule_id: (item.final_state.value, item.reason_code) for item in reduced}


async def _run_04_01_01_end_to_end(
    *,
    session: Any,
    llm_client: Any = None,
) -> tuple[str, str, dict[str, Any]]:
    """执行正式 LX0609-04-01-01 全链（执行器 -> binding/reduction -> finalizer -> contract）。"""
    ex = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
        rule_ids=("LX0609-04-01-01",),
        decision_rule_ids=("LX0609-04-01-01",),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=llm_client,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=ex.decisions,
        expected_rule_ids=("LX0609-04-01-01",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    published = finalize_luxian_0609_reduced_customer_result(
        decision=reduced,
        raw_customer_display_facts=dict(ex.customer_display_facts).get("LX0609-04-01-01"),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    enforced = enforce_luxian_0609_customer_result_contract(
        published,
        wrapper={"rule_id": "LX0609-04-01-01", "rule_name": "术前小结"},
    )
    return reduced.final_state.value, reduced.reason_code, enforced


# =============================================================================
# 一、R3-01（11类）：截断材料进入非事件排除前的安全保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_01_01_untruncated_complete_narratives_confirm_not_applicable() -> None:
    """R3-01 #1：未截断完整文书（围术期与病理双链），候选层+适用性层+最终正式规则均准确判 not_applicable。"""
    quote = "入院后全程予静脉抗感染、吸氧及内科对症支持治疗，未行外科手术亦未行病理组织活检，好转出院。"
    periop_rows = _base_periop_rows(
        discharge_docs=[{"document_id": "D1", "record_content": quote}],
        daily_docs=[{"document_id": "D2", "record_content": "查房生命体征平稳，继续抗感染药物治疗观察。"}],
    )
    periop_llm = _StubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": quote,
                "orders": [],
                "documents": [],
            }
        ]
    )
    with material.activate(_cdm_auto_state(periop_rows, identity=("I", "R3-01-01-P", "V1"))), material_review():
        sess = _build_session(PERIOP_FOUR_RULES, periop_rows, identity=("I", "R3-01-01-P", "V1"))
        cand = periop_absence.assess_perioperative_trigger_candidates(snapshot=sess.snapshot)
        assert cand.hard_blocked is False
        assert cand.raw_narrative_doc_count == 2
        assert len(cand.narrative_docs) == 2
        assert cand.excluded_narrative_docs == ()
        assert cand.integrity_risk_sources == ()
        assert cand.has_truncated_narrative is False

        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=sess.snapshot, materials=sess.materials, llm_client=periop_llm
        )
        assert res.non_surgical_visit is True
        assert res.non_local_anesthesia_absent is True
        assert res.raw_narrative_doc_count == 2
        assert res.processed_doc_count == 2
        assert res.has_truncated_narrative is False

        app = surgery_applicability.resolve_surgery_applicability(
            snapshot=sess.snapshot, materials=sess.materials, observed_material=True
        )
        assert app.state == "not_applicable"
        final = await _run_periop_four_rules(session=sess, llm_client=periop_llm)
    for rid in PERIOP_FOUR_RULES:
        assert final[rid][0] == "not_applicable"

    # 病理双链
    patho_rows = _base_pathology_rows(
        discharge_docs=[{"document_id": "PD1", "record_content": quote}],
        daily_docs=[{"document_id": "PD2", "record_content": "继续内科抗感染补液支持治疗，病情稳定。"}],
    )
    patho_llm = _StubLLM(
        [
            {
                "schema_version": patho_absence.SCHEMA_VERSION,
                "orders": [],
                "snippets": [{"id": "T1", "classification": "planned_suggested_or_refused"}],
                "visit_pathology_status": "confirmed_no_pathology",
                "narrative_quote": quote,
            }
        ]
    )
    with material.activate(_cdm_auto_state(patho_rows, identity=("I", "R3-01-01-PA", "V1"))), material_review():
        psess = _build_session(PATHOLOGY_THREE_RULES, patho_rows, identity=("I", "R3-01-01-PA", "V1"))
        pcand = patho_absence.assess_sample_pathology_trigger_candidates(snapshot=psess.snapshot)
        assert pcand.hard_blocked is False
        assert pcand.raw_narrative_doc_count == 2
        assert len(pcand.narrative_snippets) == 2
        assert pcand.excluded_narrative_docs == ()
        assert pcand.has_truncated_narrative is False

        pres = await patho_absence.resolve_sample_without_pathology_trigger(
            snapshot=psess.snapshot, materials=psess.materials, llm_client=patho_llm
        )
        assert pres.confirmed_absent is True
        assert pres.processed_doc_count == 2
        pfinal = await _run_pathology_three_rules(session=psess, llm_client=patho_llm)
    for rid in PATHOLOGY_THREE_RULES:
        assert pfinal[rid][0] == "not_applicable"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trunc_fields",
    [
        {"truncated": True},
        {"is_truncated": True},
        {"record_content": "昨日已行腹腔镜胆囊切除术。[正文截断]"},
    ],
)
async def test_r3_01_02_truncated_daily_course_with_surgery_counter_evidence_blocked(
    trunc_fields: dict[str, Any],
) -> None:
    """R3-01 #2：截断日常病程含手术反证（含 Codex 复现场景），绝不可静默过滤并判 NA！"""
    daily_doc = {
        "document_id": "D2",
        "document_title": "日常病程记录",
        "record_content": "昨日已行腹腔镜胆囊切除术。",
        **trunc_fields,
    }
    rows = _base_periop_rows(
        discharge_docs=[{"document_id": "D1", "record_content": "本次住院仅行药物保守治疗，未行手术。"}],
        daily_docs=[daily_doc],
    )
    llm = _StubLLM([])
    ident = ("I", f"R3-01-02-{sorted(trunc_fields.keys())[0]}", "V1")
    with material.activate(_cdm_auto_state(rows, identity=ident)), material_review():
        sess = _build_session(PERIOP_FOUR_RULES, rows, identity=ident)
        # 1) 候选层
        cand = periop_absence.assess_perioperative_trigger_candidates(snapshot=sess.snapshot)
        assert cand.hard_blocked is True
        assert cand.has_truncated_narrative is True
        assert cand.raw_narrative_doc_count == 2
        assert [d.source_table for d in cand.narrative_docs] == ["discharge_record"]
        assert len(cand.excluded_narrative_docs) == 1
        assert cand.excluded_narrative_docs[0].source_table == "daily_course_record"
        assert cand.excluded_narrative_docs[0].blocks_absence is True
        assert "腹腔镜胆囊切除术" in cand.excluded_narrative_docs[0].excerpt_preview
        assert "daily_course_record" in cand.integrity_risk_sources
        assert "body_truncated" in cand.integrity_risk_reasons

        # 2) 适用性/解析层
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=sess.snapshot, materials=sess.materials, llm_client=llm
        )
        assert res.non_surgical_visit is False
        assert res.non_local_anesthesia_absent is False
        assert res.hard_blocked is True
        assert res.has_truncated_narrative is True
        assert res.processed_doc_count == 0
        assert res.cache_stored is False
        assert llm.calls == 0

        app = surgery_applicability.resolve_surgery_applicability(
            snapshot=sess.snapshot, materials=sess.materials, observed_material=True
        )
        assert app.state == "data_gap"

        # 3) 最终正式规则状态
        final = await _run_periop_four_rules(session=sess, llm_client=llm)
    for rid in PERIOP_FOUR_RULES:
        assert final[rid][0] == "data_gap"
        assert final[rid][1] not in {"performed_event_absent", "trigger_absent_complete"}
    for rid in ("LX0609-04-01-01", "LX0609-04-02-01", "LX0609-04-04-03"):
        assert final[rid][1] == "source_truncated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_01_03_truncated_first_course_with_surgery_counter_evidence_blocked() -> None:
    """R3-01 #3：截断首次病程含手术反证 -> 候选层、适用性层与最终 4 规则全部安全阻断为 data_gap。"""
    rows = _base_periop_rows(
        discharge_docs=[{"document_id": "D1", "record_content": "本次住院予内科规范药物保守治疗，未行手术。"}],
        first_docs=[
            {
                "document_id": "FC-1",
                "record_content": "急诊入院后拟即刻全麻下行阑尾切除术，已送手术室实施。",
                "is_truncated": True,
            }
        ],
    )
    llm = _StubLLM([])
    with material.activate(_cdm_auto_state(rows, identity=("I", "R3-01-03", "V1"))), material_review():
        sess = _build_session(PERIOP_FOUR_RULES, rows, identity=("I", "R3-01-03", "V1"))
        cand = periop_absence.assess_perioperative_trigger_candidates(snapshot=sess.snapshot)
        assert cand.hard_blocked is True
        assert cand.has_truncated_narrative is True
        assert cand.raw_narrative_doc_count == 2
        assert "first_course_record" in cand.integrity_risk_sources
        assert any(
            e.source_table == "first_course_record" and e.blocks_absence
            for e in cand.excluded_narrative_docs
        )

        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=sess.snapshot, materials=sess.materials, llm_client=llm
        )
        assert res.non_surgical_visit is False
        assert llm.calls == 0

        app = surgery_applicability.resolve_surgery_applicability(
            snapshot=sess.snapshot, materials=sess.materials, observed_material=True
        )
        assert app.state == "data_gap"
        final = await _run_periop_four_rules(session=sess, llm_client=llm)
    for rid in PERIOP_FOUR_RULES:
        assert final[rid][0] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_01_04_truncated_senior_course_and_non_narrative_doc_with_pathology_counter_blocked() -> None:
    """R3-01 #4：截断上级查房含病理反证 + 非叙事合法文书截断扫描路径，病理 3 规则均安全阻断为 data_gap。"""
    rows = _base_pathology_rows(
        discharge_docs=[{"document_id": "PD1", "record_content": "住院期间予内科抗感染治疗，未行组织病理检查。"}],
        senior_docs=[
            {
                "document_id": "SC-1",
                "record_content": "上级医师查房：昨日支气管镜下钳取肺组织活检标本送病理检查。",
                "truncated": True,
            }
        ],
    )
    llm = _StubLLM([])
    with material.activate(_cdm_auto_state(rows, identity=("I", "R3-01-04-SC", "V1"))), material_review():
        sess = _build_session(PATHOLOGY_THREE_RULES, rows, identity=("I", "R3-01-04-SC", "V1"))
        cand = patho_absence.assess_sample_pathology_trigger_candidates(snapshot=sess.snapshot)
        assert cand.hard_blocked is True
        assert cand.has_truncated_narrative is True
        assert cand.raw_narrative_doc_count == 2
        assert [s.source_table for s in cand.narrative_snippets] == ["discharge_record"]
        assert "senior_course_record" in cand.integrity_risk_sources
        assert any(
            e.source_table == "senior_course_record" and "送病理检查" in e.excerpt_preview
            for e in cand.excluded_narrative_docs
        )

        res = await patho_absence.resolve_sample_without_pathology_trigger(
            snapshot=sess.snapshot, materials=sess.materials, llm_client=llm
        )
        assert res.confirmed_absent is False
        assert res.has_truncated_narrative is True
        assert res.cache_stored is False
        assert llm.calls == 0

        final = await _run_pathology_three_rules(session=sess, llm_client=llm)
    for rid in PATHOLOGY_THREE_RULES:
        assert final[rid] == ("data_gap", "source_truncated")

    # 同步核验非叙事合法文书（如 consultation_record）在 candidate_snippets 扫描路径中含截断亦阻断
    rows_non_narr = _base_pathology_rows(
        discharge_docs=[{"document_id": "PD2", "record_content": "本次住院全程内科药物保守治疗，未行任何活检。"}],
        extra={
            "consultation_record": [
                {
                    "document_id": "CONS-1",
                    "record_content": "消化内科会诊意见：建议胃镜检查……",
                    "truncated": True,
                }
            ]
        },
    )
    with material.activate(_cdm_auto_state(rows_non_narr, identity=("I", "R3-01-04-NN", "V1"))), material_review():
        sess2 = _build_session(PATHOLOGY_THREE_RULES, rows_non_narr, identity=("I", "R3-01-04-NN", "V1"))
        cand2 = patho_absence.assess_sample_pathology_trigger_candidates(snapshot=sess2.snapshot)
        assert cand2.hard_blocked is True
        assert cand2.has_truncated_narrative is True
        assert "consultation_record" in cand2.integrity_risk_sources
        final2 = await _run_pathology_three_rules(session=sess2, llm_client=llm)
    for rid in PATHOLOGY_THREE_RULES:
        assert final2[rid] == ("data_gap", "source_truncated")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_01_05_truncated_discharge_treatment_course_blocked() -> None:
    """R3-01 #5：截断出院诊疗经过（treatment_course 截断标记或 content_complete=False），围术期与病理双模块均阻断。"""
    p_rows = _base_periop_rows(
        discharge_docs=[
            {
                "document_id": "DIS-TC-1",
                "treatment_course": "入院后予头孢曲松抗感染对症治疗……[内容截断]",
                "record_content": "出院记录基本正常。",
            }
        ],
        daily_docs=[{"document_id": "DC-1", "record_content": "查房患者体温正常，继续内科药物治疗。"}],
    )
    llm = _StubLLM([])
    with material.activate(_cdm_auto_state(p_rows, identity=("I", "R3-01-05-P", "V1"))), material_review():
        sess = _build_session(PERIOP_FOUR_RULES, p_rows, identity=("I", "R3-01-05-P", "V1"))
        cand = periop_absence.assess_perioperative_trigger_candidates(snapshot=sess.snapshot)
        assert cand.hard_blocked is True
        assert cand.has_truncated_narrative is True
        assert "discharge_record" in cand.integrity_risk_sources
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=sess.snapshot, materials=sess.materials, llm_client=llm
        )
        assert res.non_surgical_visit is False
        final = await _run_periop_four_rules(session=sess, llm_client=llm)
    for rid in PERIOP_FOUR_RULES:
        assert final[rid][0] == "data_gap"

    # 病理模块：treatment_course_complete=False 同样触发阻断
    pa_rows = _base_pathology_rows(
        discharge_docs=[
            {
                "document_id": "DIS-TC-2",
                "treatment_course": "入院后予内科降压降糖治疗。",
                "treatment_course_complete": False,
            }
        ],
        daily_docs=[{"document_id": "DC-2", "record_content": "继续内科保守治疗观察。"}],
    )
    with material.activate(_cdm_auto_state(pa_rows, identity=("I", "R3-01-05-PA", "V1"))), material_review():
        psess = _build_session(PATHOLOGY_THREE_RULES, pa_rows, identity=("I", "R3-01-05-PA", "V1"))
        pcand = patho_absence.assess_sample_pathology_trigger_candidates(snapshot=psess.snapshot)
        assert pcand.hard_blocked is True
        assert pcand.has_truncated_narrative is True
        assert "discharge_record" in pcand.integrity_risk_sources
        pfinal = await _run_pathology_three_rules(session=psess, llm_client=llm)
    for rid in PATHOLOGY_THREE_RULES:
        assert pfinal[rid] == ("data_gap", "source_truncated")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_01_06_missing_narrative_with_structured_event_enters_applicable_qc() -> None:
    """R3-01 #6：正文缺失（或截断）但存在结构化手术/病理事件反证 -> 绝不误判 NA，正常进入适用质控！"""
    # 围术期：出院/病程缺失，但存在已实施手术记录 + 术前小结 -> 04-01-01 适用且 compliant
    p_rows = _base_periop_rows(
        extra={
            "surgery_record": [
                {
                    "document_id": "SR-1",
                    "surgery_id": "S-1",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "surgery_begin_datetime": "2026-10-03 09:00:00+08",
                    "surgery_end_datetime": "2026-10-03 10:30:00+08",
                    "record_time": "2026-10-03 11:00:00+08",
                    "record_content": "全麻下行腹腔镜胆囊切除术，手术顺利。",
                }
            ],
            "presurg_summary": [
                {
                    "document_id": "PS-1",
                    "surgery_id": "S-1",
                    "record_time": "2026-10-02 16:00:00",
                    "record_content": "术前小结：胆囊结石伴急性胆囊炎，拟行腹腔镜胆囊切除术，术前准备完善。",
                }
            ],
        }
    )
    verified_p = ("surgery_record", "presurg_summary")
    with material.activate(_cdm_auto_state(p_rows, identity=("I", "R3-01-06-P", "V1"), verified_sources=verified_p)), material_review():
        sess = _build_session(("LX0609-04-01-01",), p_rows, identity=("I", "R3-01-06-P", "V1"), verified_sources=verified_p)
        cand = periop_absence.assess_perioperative_trigger_candidates(snapshot=sess.snapshot)
        assert cand.hard_blocked is True
        app = surgery_applicability.resolve_surgery_applicability(
            snapshot=sess.snapshot, materials=sess.materials, observed_material=True
        )
        assert app.state == "applicable"
        st, _rc, _enforced = await _run_04_01_01_end_to_end(session=sess)
        assert st == "compliant"

    # 病理：正文缺失，但存在 pathology_exam_master + 完整已审核 pathology_exam_report -> 06-02-01 正常进入适用质控并判 compliant
    pa_rows = _base_pathology_rows(
        extra={
            "pathology_exam_master": [
                {"document_id": "PM-1", "pathology_exam_id": "PE-1", "specimen_name": "胃窦黏膜活检"}
            ],
            "pathology_exam_report": [
                {
                    "document_id": "PR-1",
                    "pathology_exam_id": "PE-1",
                    "report_status": "审核",
                    "report_datetime": "2026-10-05 14:00:00",
                    "review_datetime": "2026-10-05 14:10:00",
                    "reviewer": "审核医师",
                    "diagnosis": "(胃窦)中度慢性非萎缩性胃炎伴活动。",
                }
            ],
        }
    )
    verified_pa = ("pathology_exam_master", "pathology_exam_report")
    from app.services.luxian_0609 import pathology_report_completeness as patho_complete

    pa_llm = _StubLLM(
        [
            {
                "schema_version": patho_complete.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [
                    {
                        "report": "R1",
                        "state": "substantive_formal_report",
                        "quote": "(胃窦)中度慢性非萎缩性胃炎伴活动",
                    }
                ],
            }
        ]
    )
    with material.activate(_cdm_auto_state(pa_rows, identity=("I", "R3-01-06-PA", "V1"), verified_sources=verified_pa)), material_review():
        psess = _build_session(("LX0609-06-02-01",), pa_rows, identity=("I", "R3-01-06-PA", "V1"), verified_sources=verified_pa)
        pcand = patho_absence.assess_sample_pathology_trigger_candidates(snapshot=psess.snapshot)
        assert pcand.hard_blocked is True
        ex = await tumor_exec.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-06-02-01",),
            decision_rule_ids=("LX0609-06-02-01",),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id="I",
            patient_id="R3-01-06-PA",
            visit_id="V1",
            source_schema=None,
            llm_client=pa_llm,
            evidence_snapshot=psess.snapshot,
            evidence_materials=psess.materials,
        )
        red = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex.decisions,
            expected_rule_ids=("LX0609-06-02-01",),
            snapshot=psess.snapshot,
            evidence_materials=psess.materials,
        )[0]
    assert red.final_state.value == "compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_01_07_complete_non_event_coexists_with_truncated_doc_never_na() -> None:
    """R3-01 #7：单份完整非事件证据与另一份截断文书并存（即使截断文书未见反证词）-> 严禁拿剩余文书判 NA。"""
    p_rows = _base_periop_rows(
        discharge_docs=[{"document_id": "D-FULL", "record_content": "本次住院全程内科药物保守治疗，未行手术，好转出院。"}],
        daily_docs=[{"document_id": "D-TRUNC", "record_content": "第3日查房：今日患者精神尚可……", "truncated": True}],
    )
    llm = _StubLLM([])
    with material.activate(_cdm_auto_state(p_rows, identity=("I", "R3-01-07-P", "V1"))), material_review():
        sess = _build_session(PERIOP_FOUR_RULES, p_rows, identity=("I", "R3-01-07-P", "V1"))
        cand = periop_absence.assess_perioperative_trigger_candidates(snapshot=sess.snapshot)
        assert cand.hard_blocked is True
        assert cand.raw_narrative_doc_count == 2
        assert len(cand.narrative_docs) == 1
        assert len(cand.excluded_narrative_docs) == 1
        assert cand.has_truncated_narrative is True
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=sess.snapshot, materials=sess.materials, llm_client=llm
        )
        assert res.non_surgical_visit is False
        assert llm.calls == 0
        final = await _run_periop_four_rules(session=sess, llm_client=llm)
    for rid in PERIOP_FOUR_RULES:
        assert final[rid][0] == "data_gap"

    pa_rows = _base_pathology_rows(
        discharge_docs=[{"document_id": "PD-FULL", "record_content": "本次住院全程予降压控糖治疗，未行病理检查。"}],
        daily_docs=[{"document_id": "PD-TRUNC", "record_content": "第4日查房：继续对症治疗……", "content_complete": False}],
    )
    with material.activate(_cdm_auto_state(pa_rows, identity=("I", "R3-01-07-PA", "V1"))), material_review():
        psess = _build_session(PATHOLOGY_THREE_RULES, pa_rows, identity=("I", "R3-01-07-PA", "V1"))
        pcand = patho_absence.assess_sample_pathology_trigger_candidates(snapshot=psess.snapshot)
        assert pcand.hard_blocked is True
        assert pcand.has_truncated_narrative is True
        pfinal = await _run_pathology_three_rules(session=psess, llm_client=llm)
    for rid in PATHOLOGY_THREE_RULES:
        assert pfinal[rid] == ("data_gap", "source_truncated")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("bad_status", ["error", "unavailable", "table_missing", "truncated"])
async def test_r3_01_08_required_narrative_source_read_failure_blocked(bad_status: str) -> None:
    """R3-01 #8：必要叙事来源读取失败/缺失/不可用/截断（来源级状态）-> 候选层与正式规则均安全阻断。"""
    daily_partial = (
        [{"document_id": "DC-PART-1", "record_content": "第1日查房病情平稳。"}]
        if bad_status == "truncated"
        else []
    )
    p_rows = _base_periop_rows(
        discharge_docs=[{"document_id": "D1", "record_content": "本次住院全程内科抗感染治疗，未行手术。"}],
        daily_docs=daily_partial,
    )
    overrides = {"daily_course_record": {"status": bad_status, "coverage": "unknown"}}
    ident_p = ("I", f"R3-01-08-P-{bad_status}", "V1")
    llm = _StubLLM([])
    with material.activate(
        _cdm_auto_state(p_rows, identity=ident_p, source_status_overrides=overrides)
    ), material_review():
        sess = _build_session(
            PERIOP_FOUR_RULES,
            p_rows,
            identity=ident_p,
            source_status_overrides=overrides,
            truncated_sources=("daily_course_record",) if bad_status == "truncated" else (),
        )
        cand = periop_absence.assess_perioperative_trigger_candidates(snapshot=sess.snapshot)
        assert cand.hard_blocked is True
        assert "daily_course_record" in cand.integrity_risk_sources
        assert cand.has_truncated_narrative is (bad_status == "truncated")

        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=sess.snapshot, materials=sess.materials, llm_client=llm
        )
        assert res.non_surgical_visit is False
        assert llm.calls == 0

        final = await _run_periop_four_rules(session=sess, llm_client=llm)
    for rid in PERIOP_FOUR_RULES:
        assert final[rid][0] == "data_gap"

    pa_rows = _base_pathology_rows(
        discharge_docs=[{"document_id": "PD1", "record_content": "本次住院全程内科降糖治疗，未行病理检查。"}],
        daily_docs=daily_partial,
    )
    ident_pa = ("I", f"R3-01-08-PA-{bad_status}", "V1")
    with material.activate(
        _cdm_auto_state(pa_rows, identity=ident_pa, source_status_overrides=overrides)
    ), material_review():
        psess = _build_session(
            PATHOLOGY_THREE_RULES,
            pa_rows,
            identity=ident_pa,
            source_status_overrides=overrides,
            truncated_sources=("daily_course_record",) if bad_status == "truncated" else (),
        )
        pcand = patho_absence.assess_sample_pathology_trigger_candidates(snapshot=psess.snapshot)
        assert pcand.hard_blocked is True
        assert "daily_course_record" in pcand.integrity_risk_sources
        pfinal = await _run_pathology_three_rules(session=psess, llm_client=llm)
    for rid in PATHOLOGY_THREE_RULES:
        assert pfinal[rid][0] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_01_09_valid_version_and_explicit_void_vs_version_conflict() -> None:
    """R3-01 #9：合法版本+明确作废稿不误阻断；行级或来源级 version_status=='conflict' 必须阻断。"""
    quote = "入院后予静脉抗感染及内科支持治疗，未行外科手术，病情好转出院。"
    # 9a) 合法版本 + 明确作废稿 -> 明确作废稿安全排除 (blocks_absence=False)，不阻断正常 NA
    rows_valid = _base_periop_rows(
        discharge_docs=[
            {
                "document_id": "D-OK",
                "document_status": "终版",
                "version_status": "verified",
                "record_content": quote,
            },
            {
                "document_id": "D-VOID",
                "document_status": "已作废",
                "record_content": "误录草稿已作废。",
            },
        ]
    )
    llm_ok = _StubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": quote,
                "orders": [],
                "documents": [],
            }
        ]
    )
    with material.activate(_cdm_auto_state(rows_valid, identity=("I", "R3-01-09-OK", "V1"))), material_review():
        s_ok = _build_session(PERIOP_FOUR_RULES, rows_valid, identity=("I", "R3-01-09-OK", "V1"))
        cand_ok = periop_absence.assess_perioperative_trigger_candidates(snapshot=s_ok.snapshot)
        assert cand_ok.hard_blocked is False
        assert cand_ok.raw_narrative_doc_count == 2
        assert len(cand_ok.narrative_docs) == 1
        assert len(cand_ok.excluded_narrative_docs) == 1
        assert cand_ok.excluded_narrative_docs[0].reason == "void_or_deleted_document"
        assert cand_ok.excluded_narrative_docs[0].blocks_absence is False
        final_ok = await _run_periop_four_rules(session=s_ok, llm_client=llm_ok)
    for rid in PERIOP_FOUR_RULES:
        assert final_ok[rid][0] == "not_applicable"

    # 9b) 行级 version_status="conflict" -> 必须 hard_blocked=True，全部返回 data_gap
    rows_conflict = _base_periop_rows(
        discharge_docs=[{"document_id": "D-OK", "record_content": quote}],
        daily_docs=[
            {
                "document_id": "DC-CONF",
                "version_status": "conflict",
                "record_content": "多版本冲突病程记录。",
            }
        ],
    )
    llm_unused = _StubLLM([])
    with material.activate(_cdm_auto_state(rows_conflict, identity=("I", "R3-01-09-CF", "V1"))), material_review():
        s_cf = _build_session(PERIOP_FOUR_RULES, rows_conflict, identity=("I", "R3-01-09-CF", "V1"))
        cand_cf = periop_absence.assess_perioperative_trigger_candidates(snapshot=s_cf.snapshot)
        assert cand_cf.hard_blocked is True
        assert "daily_course_record" in cand_cf.integrity_risk_sources
        assert "version_conflict" in cand_cf.integrity_risk_reasons
        assert any(
            e.document_id == "DC-CONF" and e.blocks_absence is True
            for e in cand_cf.excluded_narrative_docs
        )
        final_cf = await _run_periop_four_rules(session=s_cf, llm_client=llm_unused)
    assert llm_unused.calls == 0
    for rid in PERIOP_FOUR_RULES:
        assert final_cf[rid][0] == "data_gap"

    # 9c) 病理来源级 version_status="conflict" -> 必须 hard_blocked=True，病理 3 规则全 data_gap
    pa_rows = _base_pathology_rows(
        discharge_docs=[{"document_id": "PD-OK", "record_content": quote}]
    )
    ver_overrides = {
        "senior_course_record": {
            "status": "available",
            "coverage": "unknown",
            "version_status": "conflict",
        }
    }
    with material.activate(
        _cdm_auto_state(pa_rows, identity=("I", "R3-01-09-PA-CF", "V1"), source_status_overrides=ver_overrides)
    ), material_review():
        ps_cf = _build_session(
            PATHOLOGY_THREE_RULES,
            pa_rows,
            identity=("I", "R3-01-09-PA-CF", "V1"),
            source_status_overrides=ver_overrides,
        )
        pcand_cf = patho_absence.assess_sample_pathology_trigger_candidates(snapshot=ps_cf.snapshot)
        assert pcand_cf.hard_blocked is True
        assert "senior_course_record" in pcand_cf.integrity_risk_sources
        assert "version_conflict" in pcand_cf.integrity_risk_reasons
        pfinal_cf = await _run_pathology_three_rules(session=ps_cf, llm_client=llm_unused)
    for rid in PATHOLOGY_THREE_RULES:
        assert pfinal_cf[rid][0] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_01_10_unrelated_source_missing_does_not_block_non_event() -> None:
    """R3-01 #10：无关来源缺失（不在合法评价范围的表）不阻断正常非事件判断。"""
    quote = "入院后全程予规范内科药物保守治疗，未行外科手术与组织病理检查，平稳出院。"
    unrelated_overrides = {
        "unrelated_nursing_sheet": {"status": "table_missing", "coverage": "unknown"},
        "bloodtrans_record": {"status": "unavailable", "coverage": "unknown"},
        "labtest_master": {"status": "error", "coverage": "unknown"},
    }
    p_rows = _base_periop_rows(discharge_docs=[{"document_id": "D1", "record_content": quote}])
    p_llm = _StubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": quote,
                "orders": [],
                "documents": [],
            }
        ]
    )
    with material.activate(
        _cdm_auto_state(p_rows, identity=("I", "R3-01-10-P", "V1"), source_status_overrides=unrelated_overrides)
    ), material_review():
        sess = _build_session(PERIOP_FOUR_RULES, p_rows, identity=("I", "R3-01-10-P", "V1"))
        cand = periop_absence.assess_perioperative_trigger_candidates(snapshot=sess.snapshot)
        assert cand.hard_blocked is False
        assert cand.integrity_risk_sources == ()
        final = await _run_periop_four_rules(session=sess, llm_client=p_llm)
    for rid in PERIOP_FOUR_RULES:
        assert final[rid][0] == "not_applicable"

    pa_rows = _base_pathology_rows(discharge_docs=[{"document_id": "PD1", "record_content": quote}])
    pa_llm = _StubLLM(
        [
            {
                "schema_version": patho_absence.SCHEMA_VERSION,
                "orders": [],
                "snippets": [{"id": "T1", "classification": "planned_suggested_or_refused"}],
                "visit_pathology_status": "confirmed_no_pathology",
                "narrative_quote": quote,
            }
        ]
    )
    with material.activate(
        _cdm_auto_state(pa_rows, identity=("I", "R3-01-10-PA", "V1"), source_status_overrides=unrelated_overrides)
    ), material_review():
        psess = _build_session(PATHOLOGY_THREE_RULES, pa_rows, identity=("I", "R3-01-10-PA", "V1"))
        pcand = patho_absence.assess_sample_pathology_trigger_candidates(snapshot=psess.snapshot)
        assert pcand.hard_blocked is False
        assert pcand.integrity_risk_sources == ()
        pfinal = await _run_pathology_three_rules(session=psess, llm_client=pa_llm)
    for rid in PATHOLOGY_THREE_RULES:
        assert pfinal[rid][0] == "not_applicable"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_01_11_valid_complete_long_materials_preserve_chunked_and_shared_reuse_na() -> None:
    """R3-01 #11：有效完整超长材料仍正常通过 R2 受控分段与 4 规则共享事实复用判 not_applicable。"""
    q1 = "入院前期予静脉抗感染、吸氧及营养支持治疗，无手术指征。"
    q2 = "后期复查指标恢复正常，全程未行手术及介入操作，今日办理出院。"
    long_body = q1 + ("日常查房患者一般情况可，生命体征平稳，继续内科药物对症治疗。\n" * 680) + q2
    assert len(long_body) > periop_absence._SAFE_NARRATIVE_BATCH_CHARS
    rows = _base_periop_rows(discharge_docs=[{"document_id": "D-LONG", "record_content": long_body}])

    def responder(_prompt: str, call_no: int, _kw: Any) -> dict[str, Any]:
        return {
            "schema_version": periop_absence.SCHEMA_VERSION,
            "visit_surgery_status": "confirmed_non_surgical",
            "narrative_quote": q1 if call_no == 1 else q2,
            "orders": [],
            "documents": [],
        }

    llm = _StubLLM(responder)
    with material.activate(_cdm_auto_state(rows, identity=("I", "R3-01-11", "V1"))), material_review():
        sess = _build_session(PERIOP_FOUR_RULES, rows, identity=("I", "R3-01-11", "V1"))
        res1 = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=sess.snapshot, materials=sess.materials, llm_client=llm
        )
        assert res1.non_surgical_visit is True
        assert res1.chunk_count >= 2
        assert res1.raw_narrative_doc_count == 1
        assert res1.processed_doc_count == 1
        assert res1.uncovered_chars == 0
        assert res1.has_truncated_narrative is False
        calls_after_first = llm.calls
        assert calls_after_first == res1.chunk_count

        # 4 规则全链复用缓存，不再重复调模
        final = await _run_periop_four_rules(session=sess, llm_client=llm)
    assert llm.calls == calls_after_first
    for rid in PERIOP_FOUR_RULES:
        assert final[rid][0] == "not_applicable"


# =============================================================================
# 二、R3-02（12类）：取消手术后术前准备来源覆盖保护（LX0609-04-01-01）
# =============================================================================


def _empty_preop_tables() -> dict[str, list[dict[str, Any]]]:
    return {t: [] for t in ("surgery_record", *PREOP_FIVE_TABLES)}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_01_codex_26h_cancel_unverified_five_sources_must_be_data_gap() -> None:
    """R3-02 #1：Codex 原 26 小时取消五来源覆盖未知（empty_unconfirmed/unknown）-> 必须 data_gap / source_readiness_unproven。"""
    assert not hasattr(periop_absence, "_IMMEDIATE_CANCEL_MAX_SECONDS")
    rows = {
        **_empty_preop_tables(),
        "inpat_nondrug_order": [
            {
                "order_id": "O-CODEX-26H",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-03 11:00:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows, identity=("I", "R3-02-01", "V1"))), material_review():
        sess = _build_session(("LX0609-04-01-01",), rows, identity=("I", "R3-02-01", "V1"))
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            sess.snapshot, sess.materials
        ) == ("data_gap", "source_readiness_unproven")
        st, rc, enforced = await _run_04_01_01_end_to_end(session=sess)
    assert (st, rc) == ("data_gap", "source_readiness_unproven")
    assert enforced["status"] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_02_26h_cancel_with_verified_complete_sources_is_not_applicable() -> None:
    """R3-02 #2：相同 26 小时取消条件，但五类必要术前准备来源已验证完整 -> not_applicable（无硬时间阈值）。"""
    rows = {
        **_empty_preop_tables(),
        "inpat_nondrug_order": [
            {
                "order_id": "O-VER-26H",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-03 11:00:00",
            }
        ],
    }
    verified = list(rows.keys())
    with material.activate(
        _cdm_auto_state(rows, identity=("I", "R3-02-02", "V1"), verified_sources=verified)
    ), material_review():
        sess = _build_session(
            ("LX0609-04-01-01",), rows, identity=("I", "R3-02-02", "V1"), verified_sources=verified
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            sess.snapshot, sess.materials
        ) == ("not_applicable", "trigger_absent_complete")
        st, _rc, enforced = await _run_04_01_01_end_to_end(session=sess)
    assert st == "not_applicable"
    assert enforced["status"] == "not_applicable"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "affirmative_fields",
    [
        {"preop_preparation_started": False},
        {"entered_preop_preparation": False},
        {"immediate_revoke_before_prep": True},
        {"cancel_reason": "误开立即撤销，未进入术前准备"},
        {"revoke_reason": "尚未行术前准备即撤销医嘱"},
    ],
)
async def test_r3_02_03_immediate_revoke_with_explicit_no_prep_evidence_is_not_applicable(
    affirmative_fields: dict[str, Any],
) -> None:
    """R3-02 #3：立即撤销且携带明确可靠未进入术前准备正向依据 -> 条件 A 独立成立 not_applicable。"""
    rows = {
        **_empty_preop_tables(),
        "inpat_nondrug_order": [
            {
                "order_id": "O-AFF-1",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "作废",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 09:08:00",
                **affirmative_fields,
            }
        ],
    }
    ident = ("I", f"R3-02-03-{sorted(affirmative_fields.keys())[0]}", "V1")
    with material.activate(_cdm_auto_state(rows, identity=ident)), material_review():
        sess = _build_session(("LX0609-04-01-01",), rows, identity=ident)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            sess.snapshot, sess.materials
        ) == ("not_applicable", "trigger_absent_complete")
        st, _rc, enforced = await _run_04_01_01_end_to_end(session=sess)
    assert st == "not_applicable"
    assert enforced["status"] == "not_applicable"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_04_cancelled_within_2h_with_preop_prep_started_is_applicable() -> None:
    """R3-02 #4：开具 2 小时以内已经进入术前准备 -> applicable（继续核查术前小结，绝不因 <2h 误排）。"""
    rows = {
        **_empty_preop_tables(),
        "presurg_discussion": [
            {
                "document_id": "PD-35M",
                "order_id": "O-35M",
                "surgery_name": "腹腔镜胆囊切除术",
                "record_time": "2026-10-02 09:20:00",
                "record_content": "术前讨论已完成，评估可行手术。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-35M",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 09:35:00",  # 35 分钟 (< 2h)
            }
        ],
    }
    verified = ("surgery_record", "presurg_summary", "inpat_nondrug_order", "presurg_discussion")
    with material.activate(
        _cdm_auto_state(rows, identity=("I", "R3-02-04", "V1"), verified_sources=verified)
    ), material_review():
        sess = _build_session(
            ("LX0609-04-01-01",), rows, identity=("I", "R3-02-04", "V1"), verified_sources=verified
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            sess.snapshot, sess.materials
        ) == ("applicable", "cancelled_after_preop_prep")
        st, _rc, enforced = await _run_04_01_01_end_to_end(session=sess)
    assert st == "non_compliant"
    assert enforced["status"] == "non_compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_05_cancelled_after_26h_without_reliable_prep_evidence_is_data_gap() -> None:
    """R3-02 #5：开具 26 小时后撤销，仅有泛泛取消备注且无可靠未准备证据、准备表未验证 -> data_gap。"""
    rows = {
        **_empty_preop_tables(),
        "inpat_nondrug_order": [
            {
                "order_id": "O-26H-VAGUE",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "cancel_reason": "患者及家属商议后决定取消手术",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-03 11:00:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows, identity=("I", "R3-02-05", "V1"))), material_review():
        sess = _build_session(("LX0609-04-01-01",), rows, identity=("I", "R3-02-05", "V1"))
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            sess.snapshot, sess.materials
        ) == ("data_gap", "source_readiness_unproven")
        st, rc, _enforced = await _run_04_01_01_end_to_end(session=sess)
    assert (st, rc) == ("data_gap", "source_readiness_unproven")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_06_same_surgery_prep_before_cancel_is_applicable() -> None:
    """R3-02 #6：同台手术准备早于取消 -> applicable；存在术前小结时最终判 compliant。"""
    rows = {
        **_empty_preop_tables(),
        "surgery_inform_consent": [
            {
                "document_id": "SIC-1",
                "surgery_id": "S-SAME-1",
                "surgery_name": "腹腔镜胆囊切除术",
                "record_time": "2026-10-02 14:00:00",
                "record_content": "手术知情同意书已签署。",
            }
        ],
        "presurg_summary": [
            {
                "document_id": "PS-SAME-1",
                "surgery_id": "S-SAME-1",
                "record_time": "2026-10-02 15:00:00",
                "record_content": "术前小结：胆囊结石伴胆囊炎，拟行腹腔镜胆囊切除术，术前评估完备。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-SAME-1",
                "surgery_id": "S-SAME-1",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 18:00:00",
            }
        ],
    }
    verified = ("surgery_record", "presurg_summary", "inpat_nondrug_order", "surgery_inform_consent")
    with material.activate(
        _cdm_auto_state(rows, identity=("I", "R3-02-06", "V1"), verified_sources=verified)
    ), material_review():
        sess = _build_session(
            ("LX0609-04-01-01",), rows, identity=("I", "R3-02-06", "V1"), verified_sources=verified
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            sess.snapshot, sess.materials
        ) == ("applicable", "cancelled_after_preop_prep")
        st, _rc, enforced = await _run_04_01_01_end_to_end(session=sess)
    assert st == "compliant"
    assert enforced["status"] == "compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_07_prep_time_after_cancel_time_is_data_gap_conflict() -> None:
    """R3-02 #7：同台准备时间晚于取消时间 -> data_gap / authoritative_time_conflict。"""
    rows = {
        **_empty_preop_tables(),
        "presurg_discussion": [
            {
                "document_id": "PD-LATE",
                "order_id": "O-CONFLICT",
                "surgery_name": "腹腔镜胆囊切除术",
                "record_time": "2026-10-02 16:00:00",
                "record_content": "术前讨论记录。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CONFLICT",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 11:00:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows, identity=("I", "R3-02-07", "V1"))), material_review():
        sess = _build_session(("LX0609-04-01-01",), rows, identity=("I", "R3-02-07", "V1"))
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            sess.snapshot, sess.materials
        ) == ("data_gap", "authoritative_time_conflict")
        st, rc, _enforced = await _run_04_01_01_end_to_end(session=sess)
    assert (st, rc) == ("data_gap", "authoritative_time_conflict")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_08_missing_cancel_time_is_data_gap() -> None:
    """R3-02 #8：取消时间缺失 -> data_gap / authoritative_time_missing（即使来源已验证亦不可放行 NA）。"""
    rows = {
        **_empty_preop_tables(),
        "inpat_nondrug_order": [
            {
                "order_id": "O-MISS-TIME",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
            }
        ],
    }
    verified = list(rows.keys())
    with material.activate(
        _cdm_auto_state(rows, identity=("I", "R3-02-08", "V1"), verified_sources=verified)
    ), material_review():
        sess = _build_session(
            ("LX0609-04-01-01",), rows, identity=("I", "R3-02-08", "V1"), verified_sources=verified
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            sess.snapshot, sess.materials
        ) == ("data_gap", "authoritative_time_missing")
        st, rc, _enforced = await _run_04_01_01_end_to_end(session=sess)
    assert (st, rc) == ("data_gap", "authoritative_time_missing")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_09_multiple_surgeries_one_cancelled_one_performed() -> None:
    """R3-02 #9：多台手术（一台取消、一台已实施）-> 返回 None，绝不连带排除，正式 04-01-01 核查术前小结。"""
    rows = {
        **_empty_preop_tables(),
        "surgery_record": [
            {
                "document_id": "SR-DONE",
                "surgery_id": "S-DONE",
                "surgery_name": "腹腔镜阑尾切除术",
                "surgery_begin_datetime": "2026-10-03 10:00:00+08",
                "surgery_end_datetime": "2026-10-03 11:00:00+08",
                "record_time": "2026-10-03 11:30:00+08",
                "record_content": "全麻下行腹腔镜阑尾切除术，过程顺利。",
            }
        ],
        "presurg_summary": [
            {
                "document_id": "PS-DONE",
                "surgery_id": "S-DONE",
                "record_time": "2026-10-03 08:30:00",
                "record_content": "术前小结：急性阑尾炎，拟行腹腔镜阑尾切除术，术前检查完善。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CAN-ONE",
                "surgery_id": "S-CAN-ONE",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "preop_preparation_started": False,
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 09:10:00",
            }
        ],
    }
    verified = list(rows.keys())
    with material.activate(
        _cdm_auto_state(rows, identity=("I", "R3-02-09", "V1"), verified_sources=verified)
    ), material_review():
        sess = _build_session(
            ("LX0609-04-01-01",), rows, identity=("I", "R3-02-09", "V1"), verified_sources=verified
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            sess.snapshot, sess.materials
        ) is None
        st, _rc, _enforced = await _run_04_01_01_end_to_end(session=sess)
    # 存在另一台已实施手术且具备术前小结 -> 正常进入适用质控判 compliant，绝不被取消手术连带判 NA
    assert st == "compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_10_other_surgery_prep_isolated_no_contamination() -> None:
    """R3-02 #10：另一台手术存在术前准备记录（隔离不污染当前取消手术）；覆盖未知仍 data_gap，覆盖验证后 NA。"""
    rows = {
        **_empty_preop_tables(),
        "surgery_inform_consent": [
            {
                "document_id": "SIC-OTHER",
                "order_id": "O-OTHER-888",
                "surgery_id": "S-OTHER-888",
                "surgery_name": "右侧腹股沟疝无张力修补术",
                "record_time": "2026-10-02 10:00:00",
                "record_content": "另一台手术知情同意书。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CUR-100",
                "surgery_id": "S-CUR-100",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 15:00:00",
            }
        ],
    }
    # 10a) 覆盖未验证 -> 不被另一台污染成 applicable，但因覆盖未知返回 data_gap
    with material.activate(_cdm_auto_state(rows, identity=("I", "R3-02-10A", "V1"))), material_review():
        s_unv = _build_session(("LX0609-04-01-01",), rows, identity=("I", "R3-02-10A", "V1"))
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_unv.snapshot, s_unv.materials
        ) == ("data_gap", "source_readiness_unproven")
        st_a, rc_a, _ = await _run_04_01_01_end_to_end(session=s_unv)
    assert (st_a, rc_a) == ("data_gap", "source_readiness_unproven")

    # 10b) 五类准备表覆盖已验证 -> 隔离另一台记录，正确返回 not_applicable
    verified = list(rows.keys())
    with material.activate(
        _cdm_auto_state(rows, identity=("I", "R3-02-10B", "V1"), verified_sources=verified)
    ), material_review():
        s_ver = _build_session(
            ("LX0609-04-01-01",), rows, identity=("I", "R3-02-10B", "V1"), verified_sources=verified
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_ver.snapshot, s_ver.materials
        ) == ("not_applicable", "trigger_absent_complete")
        st_b, _rc_b, _ = await _run_04_01_01_end_to_end(session=s_ver)
    assert st_b == "not_applicable"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_11_read_error_version_conflict_and_partial_unverified_coverage_data_gap() -> None:
    """R3-02 #11：读取异常、版本冲突、以及仅部分术前准备来源覆盖完整（5缺1未知）-> 全部 fail-closed data_gap。"""
    base_rows = {
        **_empty_preop_tables(),
        "inpat_nondrug_order": [
            {
                "order_id": "O-PARTIAL",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 10:00:00",
            }
        ],
    }

    # 11a) 5 类准备表中仅 4 类 verified，第 5 类 preane_surveil_record 覆盖未知 -> data_gap / source_readiness_unproven
    partial_verified = [
        "surgery_record",
        "inpat_nondrug_order",
        "presurg_discussion",
        "surgery_risk_assessment",
        "surgery_inform_consent",
        "presurg_summary",
    ]
    with material.activate(
        _cdm_auto_state(base_rows, identity=("I", "R3-02-11A", "V1"), verified_sources=partial_verified)
    ), material_review():
        s_part = _build_session(
            ("LX0609-04-01-01",),
            base_rows,
            identity=("I", "R3-02-11A", "V1"),
            verified_sources=partial_verified,
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_part.snapshot, s_part.materials
        ) == ("data_gap", "source_readiness_unproven")
        st_a, rc_a, _ = await _run_04_01_01_end_to_end(session=s_part)
    assert (st_a, rc_a) == ("data_gap", "source_readiness_unproven")

    # 11b) 来源存在 version_status="conflict"（即使其他条件完备甚至带正向未准备标志）-> 仍阻断 data_gap
    rows_with_flag = {
        **base_rows,
        "inpat_nondrug_order": [{**base_rows["inpat_nondrug_order"][0], "preop_preparation_started": False}],
    }
    ver_conflict = {
        "surgery_risk_assessment": {
            "status": "empty",
            "coverage": "complete",
            "can_judge_clinical_absence": True,
            "publication": "verified",
            "version_status": "conflict",
        }
    }
    all_keys = list(rows_with_flag.keys())
    with material.activate(
        _cdm_auto_state(
            rows_with_flag,
            identity=("I", "R3-02-11B", "V1"),
            verified_sources=all_keys,
            source_status_overrides=ver_conflict,
        )
    ), material_review():
        s_vc = _build_session(
            ("LX0609-04-01-01",),
            rows_with_flag,
            identity=("I", "R3-02-11B", "V1"),
            verified_sources=all_keys,
            source_status_overrides=ver_conflict,
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_vc.snapshot, s_vc.materials
        ) == ("data_gap", "source_unavailable")
        st_b, rc_b, _ = await _run_04_01_01_end_to_end(session=s_vc)
    assert (st_b, rc_b) == ("data_gap", "source_unavailable")

    # 11c) 来源读取异常（permission_denied）-> data_gap / source_query_error
    err_override = {"presurg_discussion": {"status": "permission_denied", "coverage": "unknown"}}
    with material.activate(
        _cdm_auto_state(
            rows_with_flag,
            identity=("I", "R3-02-11C", "V1"),
            source_status_overrides=err_override,
        )
    ), material_review():
        s_err = _build_session(
            ("LX0609-04-01-01",),
            rows_with_flag,
            identity=("I", "R3-02-11C", "V1"),
            source_status_overrides=err_override,
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_err.snapshot, s_err.materials
        ) == ("data_gap", "source_query_error")
        st_c, rc_c, _ = await _run_04_01_01_end_to_end(session=s_err)
    assert st_c == "data_gap"
    assert rc_c in {"source_query_error", "source_unavailable"}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_02_12_affirmative_non_event_evidence_independently_valid_and_conflict_safe() -> None:
    """R3-02 #12：可靠正向未准备证据独立成立（不依赖固定时间阈值），但遇同台准备记录或截断病程仍严拦。"""
    # 12a) 30 小时后取消，但同事件已取消手术申请明确记载尚未行术前准备 -> 条件 A 独立成立 not_applicable
    rows_app_aff = {
        **_empty_preop_tables(),
        "surgery_application": [
            {
                "document_id": "APP-1",
                "surgery_id": "S-APP-30H",
                "surgery_name": "腹腔镜胆囊切除术",
                "application_status": "已取消",
                "cancel_reason": "患者改期出院，尚未行术前准备",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-APP-30H",
                "surgery_id": "S-APP-30H",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-03 15:00:00",  # 30 小时
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows_app_aff, identity=("I", "R3-02-12A", "V1"))), material_review():
        s_a = _build_session(("LX0609-04-01-01",), rows_app_aff, identity=("I", "R3-02-12A", "V1"))
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_a.snapshot, s_a.materials
        ) == ("not_applicable", "trigger_absent_complete")
        st_a, _rc_a, _ = await _run_04_01_01_end_to_end(session=s_a)
    assert st_a == "not_applicable"

    # 12b) 同事件既声称未准备，又存在截断日常病程 -> R3-01 交叉护栏必须拦回 data_gap / source_truncated
    rows_trunc = {
        **rows_app_aff,
        "daily_course_record": [
            {"document_id": "DC-TRUNC", "record_content": "病程正文……", "truncated": True}
        ],
    }
    with material.activate(_cdm_auto_state(rows_trunc, identity=("I", "R3-02-12B", "V1"))), material_review():
        s_b = _build_session(("LX0609-04-01-01",), rows_trunc, identity=("I", "R3-02-12B", "V1"))
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_b.snapshot, s_b.materials
        ) == ("data_gap", "source_truncated")
        st_b, rc_b, _ = await _run_04_01_01_end_to_end(session=s_b)
    assert (st_b, rc_b) == ("data_gap", "source_truncated")
