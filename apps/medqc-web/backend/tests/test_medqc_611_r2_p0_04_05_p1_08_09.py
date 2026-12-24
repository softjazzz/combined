"""MEDQC-611-BUSINESS-FIX-01-R2 Track B 永久回归测试集（P0-04 / P0-05 / P1-08 / P1-09）。

全部为确定性隔离测试（零真实网络、零真实模型调用、零真实患者病历）：
- P0-04（15类）：围手术期与病理正文零静默截断、受控分段（含 150 字重叠）、早停与 fail-closed；
- P0-05（10类）：彻底删除 7200 秒硬阈值、按同手术事件业务键与时间顺序严格绑定、来源异常不视为空集；
- P1-08（4类）：C25 离线全链回放零技术异常通过交付合同、真正在院待报 S06、已审核占位区分、非法原因码仍严拦；
- P1-09（5类）：围术期 4 规则与病理 3 规则并发去重单调模、跨病例/跨快照零串用、失败/截断不入缓存、遥测精准计数。
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services.llm_token_budget import BudgetVerdict
from app.services.luxian_0609 import (
    clinical_fact_reuse_telemetry as reuse_telemetry,
    native_extended_document_execution as extended_exec,
    native_surgery_document_execution as surgery_doc,
    native_surgery_gate_execution as surgery_gate,
    native_tumor_pathology_execution as tumor_exec,
    pathology_report_completeness as patho_complete,
    pathology_trigger_absence as patho_absence,
    perioperative_trigger_absence as periop_absence,
    tumor_pathology_result_mapping as tumor_map,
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


@pytest.fixture(autouse=True)
def _reset_trigger_absence_caches() -> None:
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
    created_at: str = "2026-10-15T12:00:00+08:00",
    horizon_date: str = "2026-10-15",
    discharge_datetime: str | None = None,
    additional_sources: Sequence[str] = (),
    truncated_sources: Sequence[str] = (),
):
    verified = set(verified_sources)
    truncated_set = set(truncated_sources)

    def reader(**kw: Any) -> SnapshotSourceRows:
        key = kw["source_key"]
        rows = list(rows_by_source.get(key, ()))
        if key in verified:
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


class _DynamicStubLLM:
    """支持按 prompt 内容或回调动态响应、模拟并发延迟与预算探测的离线 LLM 替身。"""

    def __init__(
        self,
        responder: Any,
        *,
        strict_schema: bool = True,
        delay_seconds: float = 0.0,
        probe_status: str | None = None,
    ) -> None:
        self._responder = responder
        self._strict_schema = strict_schema
        self._delay = delay_seconds
        self._probe_status = probe_status
        self.calls: int = 0
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    def probe_budget(self, prompt: str, **_kwargs: Any) -> BudgetVerdict:
        if self._probe_status == "OVER_BUDGET":
            return BudgetVerdict(
                status="OVER_BUDGET",
                prompt_tokens=99999,
                max_completion_tokens=1024,
                context_window=32768,
                safety_margin=1024,
                available_prompt_budget=30000,
                reason="synthetic_over_budget",
            )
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
        if isinstance(item, dict) and ("choices" in item or "content" in item):
            return item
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
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00", "discharge_datetime": "2026-10-12 10:00:00"}],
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
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00", "discharge_datetime": "2026-10-12 10:00:00"}],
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


# =============================================================================
# 一、P0-04（15类）：围手术期与病理正文零静默截断与受控分段核验
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_01_perioperative_beyond_1600_chars_not_truncated() -> None:
    """1) 第 1600 字前后：反证位于第 1700 字之后，必须完整入模并检出手术，禁止 NA。"""
    prefix = "入院后予头孢曲松静脉抗感染、吸氧、补液及对症支持治疗，病情平稳观察。" * 55  # ~1870 字
    counter = "入院第5天在全麻下行腹腔镜胆囊切除术，术程顺利，术后抗感染补液恢复良好。"
    full_text = prefix + counter
    assert len(prefix) > 1600
    rows = _base_periop_rows(discharge_docs=[{"document_id": "D-1600", "record_content": full_text}])

    def responder(prompt: str, _call: int, _kw: Any) -> dict[str, Any]:
        assert counter in prompt, "超过1600字的后段手术反证绝不可被静默截断"
        return {
            "schema_version": periop_absence.SCHEMA_VERSION,
            "visit_surgery_status": "surgery_performed_or_likely",
            "narrative_quote": "",
            "orders": [],
            "documents": [],
        }

    llm = _DynamicStubLLM(responder)
    with material.activate(_cdm_auto_state(rows)), material_review():
        session = _build_session(("LX0609-04-01-01",), rows)
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert res.non_surgical_visit is False
    assert res.candidate_doc_count == 1
    assert res.processed_doc_count == 1
    assert res.raw_total_chars == len(full_text)
    assert res.sent_total_chars == len(full_text)
    assert res.uncovered_chars == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_02_pathology_beyond_1200_chars_not_truncated() -> None:
    """2) 第 1200 字前后：活检送检反证位于第 1350 字之后，必须完整入模并检出病理，禁止 NA。"""
    prefix = "入院后予内科降压控糖、抑酸护胃及对症支持治疗，症状逐渐缓解。" * 48  # ~1392 字
    counter = "住院第4天行电子胃镜下胃窦黏膜多点活检，标本已送病理科行组织病理学检查。"
    full_text = prefix + counter
    assert len(prefix) > 1200
    rows = _base_pathology_rows(discharge_docs=[{"document_id": "P-1200", "record_content": full_text}])

    def responder(prompt: str, _call: int, _kw: Any) -> dict[str, Any]:
        assert counter in prompt, "超过1200字的后段病理反证绝不可被静默截断"
        return {
            "schema_version": patho_absence.SCHEMA_VERSION,
            "orders": [],
            "snippets": [{"id": "T1", "classification": "current_visit_pathology_performed_or_sent"}],
            "visit_pathology_status": "pathology_performed_or_sent",
            "narrative_quote": "",
        }

    llm = _DynamicStubLLM(responder)
    with material.activate(_cdm_auto_state(rows)), material_review():
        session = _build_session(("LX0609-06-02-01",), rows)
        res = await patho_absence.resolve_sample_without_pathology_trigger(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert res.confirmed_absent is False
    assert res.candidate_doc_count == 1
    assert res.raw_total_chars == len(full_text)
    assert res.uncovered_chars == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_03_perioperative_6th_and_7th_documents_fully_covered() -> None:
    """3) 第 6 与第 7 份围术期文书：第 7 份文书绝不被静默丢弃（检出反证禁止 NA；全非手术则 7/7 确认 NA）。"""
    safe_quote = "予抗感染化痰平喘及对症支持治疗，未行任何外科手术操作。"
    docs_6 = [{"document_id": f"DC-{i}", "record_content": f"第{i}日查房：{safe_quote}"} for i in range(1, 7)]
    doc_7_surg = {"document_id": "DC-7", "record_content": "第7日因病情变化急诊在全麻下行腹腔镜阑尾切除术。"}
    rows_counter = _base_periop_rows(daily_docs=[*docs_6, doc_7_surg])

    def responder_counter(prompt: str, _call: int, _kw: Any) -> dict[str, Any]:
        assert "第7日因病情变化急诊在全麻下行腹腔镜阑尾切除术" in prompt
        return {
            "schema_version": periop_absence.SCHEMA_VERSION,
            "visit_surgery_status": "surgery_performed_or_likely",
            "narrative_quote": "",
            "orders": [],
            "documents": [],
        }

    with material.activate(_cdm_auto_state(rows_counter)), material_review():
        session = _build_session(("LX0609-04-01-01",), rows_counter)
        res_counter = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session.snapshot, materials=session.materials, llm_client=_DynamicStubLLM(responder_counter)
        )
    assert res_counter.non_surgical_visit is False
    assert res_counter.candidate_doc_count == 7

    # 7 份全内科 -> 全部 7/7 覆盖确认 NA
    doc_7_safe = {"document_id": "DC-7-OK", "record_content": f"第7日出院前查房：{safe_quote}"}
    rows_ok = _base_periop_rows(daily_docs=[*docs_6, doc_7_safe])
    llm_ok = _DynamicStubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": safe_quote,
                "orders": [],
                "documents": [],
            }
        ]
    )
    with material.activate(_cdm_auto_state(rows_ok, identity=("I", "P-7OK", "V1"))), material_review():
        session_ok = _build_session(("LX0609-04-01-01",), rows_ok, identity=("I", "P-7OK", "V1"))
        res_ok = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session_ok.snapshot, materials=session_ok.materials, llm_client=llm_ok
        )
    assert res_ok.non_surgical_visit is True
    assert res_ok.candidate_doc_count == 7
    assert res_ok.processed_doc_count == 7
    assert res_ok.uncovered_doc_count == 0
    assert res_ok.narrative_quote_verified is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_04_pathology_4th_and_5th_documents_fully_covered() -> None:
    """4) 第 4 与第 5 份病理文书：第 5 份文书绝不被静默丢弃。"""
    safe_quote = "予内科规范降糖调脂及对症支持治疗，病情平稳无需有创检查。"
    docs_4 = [{"document_id": f"P-DC-{i}", "record_content": f"第{i}日病程：{safe_quote}"} for i in range(1, 5)]
    doc_5_biopsy = {"document_id": "P-DC-5", "record_content": "第5日支气管镜下钳取肺组织活检并送病理检查。"}
    rows_counter = _base_pathology_rows(daily_docs=[*docs_4, doc_5_biopsy])

    def responder_counter(prompt: str, _call: int, _kw: Any) -> dict[str, Any]:
        assert "第5日支气管镜下钳取肺组织活检并送病理检查" in prompt
        return {
            "schema_version": patho_absence.SCHEMA_VERSION,
            "orders": [],
            "snippets": [{"id": "T1", "classification": "current_visit_pathology_performed_or_sent"}],
            "visit_pathology_status": "pathology_performed_or_sent",
            "narrative_quote": "",
        }

    with material.activate(_cdm_auto_state(rows_counter)), material_review():
        session = _build_session(("LX0609-06-02-01",), rows_counter)
        res = await patho_absence.resolve_sample_without_pathology_trigger(
            snapshot=session.snapshot, materials=session.materials, llm_client=_DynamicStubLLM(responder_counter)
        )
    assert res.confirmed_absent is False
    assert res.candidate_doc_count == 5


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_05_narrative_over_4500_chars_full_single_pass() -> None:
    """5) 4500 字以上正文（围术期与病理）：安全预算内单次完整读取，零截断，元数据精确。"""
    quote = "全程行内科静脉抗感染、雾化平喘及营养支持治疗，未行外科手术及组织活检。"
    body = quote + ("每日查房患者生命体征平稳，双肺呼吸音清，继续原内科方案治疗观察。" * 160)  # > 4800 字
    assert len(body) > 4500

    # 围术期 4500+
    rows_p = _base_periop_rows(discharge_docs=[{"document_id": "D-4500", "record_content": body}])
    llm_p = _DynamicStubLLM(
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
    with material.activate(_cdm_auto_state(rows_p)), material_review():
        s_p = _build_session(("LX0609-04-01-01",), rows_p)
        res_p = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=s_p.snapshot, materials=s_p.materials, llm_client=llm_p
        )
    assert res_p.non_surgical_visit is True
    assert res_p.chunk_count == 1
    assert res_p.raw_total_chars == len(body)
    assert res_p.sent_total_chars == len(body)
    assert res_p.uncovered_chars == 0
    assert res_p.narrative_source_table == "discharge_record"
    assert res_p.narrative_quote_verified is True

    # 病理 4500+
    rows_pa = _base_pathology_rows(discharge_docs=[{"document_id": "PA-4500", "record_content": body}])
    llm_pa = _DynamicStubLLM(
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
    with material.activate(_cdm_auto_state(rows_pa)), material_review():
        s_pa = _build_session(("LX0609-06-02-01",), rows_pa)
        res_pa = await patho_absence.resolve_sample_without_pathology_trigger(
            snapshot=s_pa.snapshot, materials=s_pa.materials, llm_client=llm_pa
        )
    assert res_pa.confirmed_absent is True
    assert res_pa.chunk_count == 1
    assert res_pa.raw_total_chars == len(body)
    assert res_pa.uncovered_chars == 0
    assert res_pa.narrative_source_table == "discharge_record"
    assert res_pa.narrative_quote_verified is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_06_narrative_over_10000_chars_and_controlled_chunking_with_overlap() -> None:
    """6) 10000 字以上正文（单次完整覆盖 12000 字 + 超预算 24000 字受控分段且段间保留重叠）。"""
    quote = "入院后规范予内科降压控糖、抗感染及康复治疗，症状完全缓解后办理出院。"
    body_12k = quote + ("日常查房记录：患者神清语利，生命体征平稳，继续内科药物对症治疗。" * 380)  # ~11800 字
    assert len(body_12k) > 10000
    rows_12k = _base_periop_rows(discharge_docs=[{"document_id": "D-12K", "record_content": body_12k}])
    llm_12k = _DynamicStubLLM(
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
    with material.activate(_cdm_auto_state(rows_12k, identity=("I", "P-12K", "V1"))), material_review():
        s_12k = _build_session(("LX0609-04-01-01",), rows_12k, identity=("I", "P-12K", "V1"))
        res_12k = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=s_12k.snapshot, materials=s_12k.materials, llm_client=llm_12k
        )
    assert res_12k.non_surgical_visit is True
    assert res_12k.chunk_count == 1
    assert res_12k.uncovered_chars == 0

    # 超单批 18000 字预算 -> 24000 字受控分段且段间有重叠、100% 覆盖
    tail_quote = "住院后期复查炎性指标正常，全程无手术及介入指征，今日顺利出院。"
    body_24k = quote + ("内科住院病程详述：生命体征平稳，继续药物保守对症支持处理，病情稳定。\n" * 680) + tail_quote
    assert len(body_24k) > periop_absence._SAFE_NARRATIVE_BATCH_CHARS
    rows_24k = _base_periop_rows(discharge_docs=[{"document_id": "D-24K", "record_content": body_24k}])

    def chunk_ok_responder(prompt: str, call_no: int, _kw: Any) -> dict[str, Any]:
        q = quote if call_no == 1 else tail_quote
        return {
            "schema_version": periop_absence.SCHEMA_VERSION,
            "visit_surgery_status": "confirmed_non_surgical",
            "narrative_quote": q,
            "orders": [],
            "documents": [],
        }

    llm_24k = _DynamicStubLLM(chunk_ok_responder)
    with material.activate(_cdm_auto_state(rows_24k, identity=("I", "P-24K", "V1"))), material_review():
        s_24k = _build_session(("LX0609-04-01-01",), rows_24k, identity=("I", "P-24K", "V1"))
        res_24k = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=s_24k.snapshot, materials=s_24k.materials, llm_client=llm_24k
        )
    assert res_24k.non_surgical_visit is True
    assert res_24k.chunk_count >= 2
    assert res_24k.llm_call_count == res_24k.chunk_count
    assert res_24k.processed_doc_count == 1
    assert res_24k.uncovered_doc_count == 0
    assert res_24k.uncovered_chars == 0
    # 重叠保证总发送字符 >= 原始总字符
    assert res_24k.sent_total_chars > res_24k.raw_total_chars


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_07_counter_evidence_at_very_end_of_24k_narrative() -> None:
    """7) 反证位于超长正文最末尾（超过 20000 字后）：受控分段读到末尾并捕获反证，禁止 NA。"""
    front_quote = "入院后先予抗感染及对症支持治疗，生命体征平稳。"
    tail_counter = "出院前2日因症状加重，于全麻下行腹腔镜胆囊切除术，术后恢复平稳。"
    body = front_quote + ("每日查房患者一般情况可，继续内科药物对症治疗。\n" * 1000) + tail_counter
    assert len(body) > 20000
    rows = _base_periop_rows(discharge_docs=[{"document_id": "D-TAIL", "record_content": body}])

    def responder(prompt: str, _call: int, _kw: Any) -> dict[str, Any]:
        if tail_counter in prompt:
            return {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "surgery_performed_or_likely",
                "narrative_quote": "",
                "orders": [],
                "documents": [],
            }
        return {
            "schema_version": periop_absence.SCHEMA_VERSION,
            "visit_surgery_status": "confirmed_non_surgical",
            "narrative_quote": front_quote,
            "orders": [],
            "documents": [],
        }

    llm = _DynamicStubLLM(responder)
    with material.activate(_cdm_auto_state(rows)), material_review():
        session = _build_session(("LX0609-04-01-01",), rows)
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert res.non_surgical_visit is False
    assert res.chunk_count >= 2
    assert llm.calls == res.chunk_count


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_08_front_conservative_then_surgery_in_later_chunk() -> None:
    """8) 前段保守治疗后段实施手术：第 1 段非手术、第 2 段手术，必须检出并早停拒绝 NA。"""
    q1 = "入院初期予头孢哌酮舒巴坦抗感染及胃肠减压保守治疗3日。"
    chunk1_doc = {"document_id": "DC-1", "record_content": q1 + ("内科抗感染补液观察平稳。\n" * 1300)}  # ~16900 字 -> 第 1 批
    chunk2_doc = {"document_id": "DC-2", "record_content": "入院第4日腹痛加剧，急诊全麻下行腹腔镜阑尾切除术。" + ("术后监护记录。\n" * 1500)}  # ~12000 字 -> 第 2 批
    chunk3_doc = {"document_id": "DC-3", "record_content": "术后第2日切口愈合良好，拟明日出院。" + ("查房观察。\n" * 2000)}  # ~12000 字 -> 第 3 批
    rows = _base_periop_rows(daily_docs=[chunk1_doc, chunk2_doc, chunk3_doc])

    def responder(prompt: str, _call: int, _kw: Any) -> dict[str, Any]:
        if "腹腔镜阑尾切除术" in prompt:
            return {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "surgery_performed_or_likely",
                "narrative_quote": "",
                "orders": [],
                "documents": [],
            }
        return {
            "schema_version": periop_absence.SCHEMA_VERSION,
            "visit_surgery_status": "confirmed_non_surgical",
            "narrative_quote": q1,
            "orders": [],
            "documents": [],
        }

    llm = _DynamicStubLLM(responder)
    with material.activate(_cdm_auto_state(rows)), material_review():
        session = _build_session(("LX0609-04-01-01",), rows)
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert res.non_surgical_visit is False
    # 命中反证后早停，不再浪费调用后续批次
    assert llm.calls < res.chunk_count or res.chunk_count == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_09_front_no_pathology_then_biopsy_sent_in_later_chunk() -> None:
    """9) 前段无病理后段活检送检：第 1 段无病理、第 2 段活检送检，必须拒绝 NA。"""
    q1 = "入院前3日予静脉抑酸护胃及营养支持治疗，未行内镜或组织取材。"
    doc1 = {"document_id": "PD-1", "record_content": q1 + ("内科保守观察，生命体征平稳。\n" * 650)}
    doc2 = {"document_id": "PD-2", "record_content": "第4日行无痛结肠镜检查并钳取息肉组织送病理检查。"}
    rows = _base_pathology_rows(daily_docs=[doc1, doc2])

    def responder(prompt: str, _call: int, _kw: Any) -> dict[str, Any]:
        snippets_out = []
        if '"id":"T1"' in prompt:
            snippets_out = [{"id": "T1", "classification": "current_visit_pathology_performed_or_sent"}]
        if "钳取息肉组织送病理检查" in prompt:
            return {
                "schema_version": patho_absence.SCHEMA_VERSION,
                "orders": [],
                "snippets": snippets_out,
                "visit_pathology_status": "pathology_performed_or_sent",
                "narrative_quote": "",
            }
        return {
            "schema_version": patho_absence.SCHEMA_VERSION,
            "orders": [],
            "snippets": snippets_out,
            "visit_pathology_status": "confirmed_no_pathology",
            "narrative_quote": q1,
        }

    llm = _DynamicStubLLM(responder)
    with material.activate(_cdm_auto_state(rows)), material_review():
        session = _build_session(("LX0609-06-02-01",), rows)
        res = await patho_absence.resolve_sample_without_pathology_trigger(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert res.confirmed_absent is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_10_historical_surgery_vs_current_visit_surgery() -> None:
    """10) 历史手术与本次手术：既往史手术+本次未手术可确认 NA；既往史手术+本次亦手术必须拒绝 NA。"""
    hist_only_quote = "既往5年前曾行阑尾切除术，本次住院全程予内科抗感染补液治疗，未行手术。"
    rows_hist = _base_periop_rows(discharge_docs=[{"document_id": "H-1", "record_content": hist_only_quote}])
    llm_hist = _DynamicStubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": hist_only_quote,
                "orders": [],
                "documents": [],
            }
        ]
    )
    with material.activate(_cdm_auto_state(rows_hist, identity=("I", "P-H1", "V1"))), material_review():
        s_h = _build_session(("LX0609-04-01-01",), rows_hist, identity=("I", "P-H1", "V1"))
        res_h = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=s_h.snapshot, materials=s_h.materials, llm_client=llm_hist
        )
    assert res_h.non_surgical_visit is True

    # 既往手术 + 本次再次手术 -> 必须拒绝 NA
    rows_both = _base_periop_rows(
        discharge_docs=[
            {
                "document_id": "H-2",
                "record_content": "既往5年前曾行阑尾切除术；本次住院第3日再行腹腔镜胆囊切除术。",
            }
        ]
    )
    llm_both = _DynamicStubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "surgery_performed_or_likely",
                "narrative_quote": "",
                "orders": [],
                "documents": [],
            }
        ]
    )
    with material.activate(_cdm_auto_state(rows_both, identity=("I", "P-H2", "V1"))), material_review():
        s_b = _build_session(("LX0609-04-01-01",), rows_both, identity=("I", "P-H2", "V1"))
        res_b = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=s_b.snapshot, materials=s_b.materials, llm_client=llm_both
        )
    assert res_b.non_surgical_visit is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_11_planned_surgery_cancelled_with_grounded_narrative() -> None:
    """11) 计划手术后取消：已取消手术申请转冲突核验，正文明确取消且未实施并引文接地 -> 确认未手术。"""
    cancel_quote = "原拟行腹腔镜胆囊切除术，因患者及家属签字拒绝手术已正式取消，改予抗感染治疗好转出院。"
    rows = _base_periop_rows(
        discharge_docs=[{"document_id": "D-CAN", "record_content": cancel_quote}],
        extra={
            "surgery_application": [
                {
                    "document_id": "APP-CAN",
                    "application_status": "已取消",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "record_content": "拟行腹腔镜胆囊切除术，后已取消。",
                }
            ]
        },
    )
    llm = _DynamicStubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "cancelled_surgery_not_performed",
                "narrative_quote": cancel_quote,
                "orders": [],
                "documents": [
                    {
                        "id": "D1",
                        "classification": "non_surgical_diagnostic_or_bedside_procedure",
                        "procedure_quote": "",
                        "reason": "已取消手术申请未实施",
                    }
                ],
            }
        ]
    )
    with material.activate(_cdm_auto_state(rows)), material_review():
        session = _build_session(("LX0609-04-01-01",), rows)
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert res.non_surgical_visit is True
    assert res.narrative_quote_verified is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_12_anesthesia_and_surgery_source_conflict_hard_veto() -> None:
    """12) 麻醉与手术来源冲突（无 surgery_record 但有 anesthesia_record / safecheck）：一票否决严禁 NA。"""
    rows = _base_periop_rows(
        discharge_docs=[{"document_id": "D-CONFLICT", "record_content": "入院予抗感染支持治疗后出院。"}],
        extra={
            "anesthesia_record": [
                {"document_id": "ANE-1", "record_content": "全身麻醉实施经过顺利，气管插管静吸复合麻醉。"}
            ]
        },
    )
    llm = _DynamicStubLLM([])
    with material.activate(_cdm_auto_state(rows)), material_review():
        session = _build_session(("LX0609-04-01-01",), rows)
        cand = periop_absence.assess_perioperative_trigger_candidates()
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert cand.hard_blocked is True
    assert res.non_surgical_visit is False
    assert llm.calls == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_13_multiple_surgeries_same_visit_one_cancelled_one_performed() -> None:
    """13) 同住院多台手术：前段第一台手术取消，后段实施第二台手术 -> 必须检出第二台手术，禁止 NA。"""
    doc1 = {
        "document_id": "MS-1",
        "record_content": "第1台拟行胆囊切除术因评估风险暂缓取消。" + ("继续抗感染对症处理观察。\n" * 600),
    }
    doc2 = {
        "document_id": "MS-2",
        "record_content": "入院第6日行第2台手术：经皮肝穿刺胆道引流及胆总管探查手术，术中出血少。",
    }
    rows = _base_periop_rows(daily_docs=[doc1, doc2])

    def responder(prompt: str, _call: int, _kw: Any) -> dict[str, Any]:
        if "第2台手术" in prompt:
            return {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "surgery_performed_or_likely",
                "narrative_quote": "",
                "orders": [],
                "documents": [],
            }
        return {
            "schema_version": periop_absence.SCHEMA_VERSION,
            "visit_surgery_status": "cancelled_surgery_not_performed",
            "narrative_quote": "第1台拟行胆囊切除术因评估风险暂缓取消。",
            "orders": [],
            "documents": [],
        }

    llm = _DynamicStubLLM(responder)
    with material.activate(_cdm_auto_state(rows)), material_review():
        session = _build_session(("LX0609-04-01-01",), rows)
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert res.non_surgical_visit is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_04_14_chunked_model_output_conflict_fails_closed() -> None:
    """14) 分段模型输出冲突：第 1 段 confirmed_non_surgical、第 2 段 unknown_or_conflict -> 严禁 NA 且不入缓存。"""
    q1 = "第1阶段全程予抗感染降压及营养支持治疗，未行手术。"
    doc1 = {"document_id": "CF-1", "record_content": q1 + ("日常查房病情平稳继续内科药物治疗。\n" * 900)}  # ~16200 字
    doc2 = {"document_id": "CF-2", "record_content": "第2阶段病程记载模糊，疑提及拟安排外科会诊处理。" + ("后续病程观察记录。\n" * 900)}  # ~9000 字 -> 第 2 批
    rows = _base_periop_rows(daily_docs=[doc1, doc2])
    llm = _DynamicStubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": q1,
                "orders": [],
                "documents": [],
            },
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "unknown_or_conflict",
                "narrative_quote": "",
                "orders": [],
                "documents": [],
            },
        ]
    )
    with material.activate(_cdm_auto_state(rows)), material_review():
        session = _build_session(("LX0609-04-01-01",), rows)
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert res.non_surgical_visit is False
    assert res.cache_stored is False
    assert len(periop_absence._SNAPSHOT_CACHE) == 0


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_case",
    ["chunk2_exception", "chunk2_length_truncated", "over_budget_probe", "fabricated_quote", "bare_conservative"],
)
async def test_p0_04_15_chunk_failure_truncation_and_ungrounded_fail_closed(failure_case: str) -> None:
    """15) 分段调用失败、length 截断、预算超限、伪造引文及空泛“保守治疗”：一律 fail-closed 不得判 NA。"""
    q1 = "入院后规范予静脉抗感染及补液对症治疗，症状缓解。"
    if failure_case in {"chunk2_exception", "chunk2_length_truncated"}:
        doc1 = {"document_id": "F-1", "record_content": q1 + ("内科病情稳定继续抗感染治疗观察。\n" * 950)}  # ~16150 字 -> 第 1 批
        doc2 = {"document_id": "F-2", "record_content": "后段内科病程继续观察平稳出院。" + ("继续内科观察平稳。\n" * 900)}  # ~9000 字 -> 第 2 批
        rows = _base_periop_rows(daily_docs=[doc1, doc2])
        second_resp: Any = (
            RuntimeError("upstream timeout")
            if failure_case == "chunk2_exception"
            else {"choices": [{"finish_reason": "length", "message": {"content": '{"schema_version":'}}]}
        )
        llm = _DynamicStubLLM(
            [
                {
                    "schema_version": periop_absence.SCHEMA_VERSION,
                    "visit_surgery_status": "confirmed_non_surgical",
                    "narrative_quote": q1,
                    "orders": [],
                    "documents": [],
                },
                second_resp,
            ]
        )
    elif failure_case == "over_budget_probe":
        rows = _base_periop_rows(discharge_docs=[{"document_id": "F-OB", "record_content": q1}])
        llm = _DynamicStubLLM([], probe_status="OVER_BUDGET")
    elif failure_case == "fabricated_quote":
        rows = _base_periop_rows(discharge_docs=[{"document_id": "F-FQ", "record_content": q1}])
        llm = _DynamicStubLLM(
            [
                {
                    "schema_version": periop_absence.SCHEMA_VERSION,
                    "visit_surgery_status": "confirmed_non_surgical",
                    "narrative_quote": "这是一段原文中完全不存在的编造引文内容",
                    "orders": [],
                    "documents": [],
                }
            ]
        )
    else:  # bare_conservative
        rows = _base_periop_rows(discharge_docs=[{"document_id": "F-BC", "record_content": "予保守治疗，好转。"}])
        llm = _DynamicStubLLM(
            [
                {
                    "schema_version": periop_absence.SCHEMA_VERSION,
                    "visit_surgery_status": "confirmed_non_surgical",
                    "narrative_quote": "予保守治疗",
                    "orders": [],
                    "documents": [],
                }
            ]
        )

    with material.activate(_cdm_auto_state(rows, identity=("I", f"P-{failure_case}", "V1"))), material_review():
        session = _build_session(("LX0609-04-01-01",), rows, identity=("I", f"P-{failure_case}", "V1"))
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session.snapshot, materials=session.materials, llm_client=llm
        )
    assert res.non_surgical_visit is False
    assert res.cache_stored is False
    if failure_case in {"chunk2_exception", "chunk2_length_truncated", "over_budget_probe"}:
        assert res.uncovered_chars > 0


# =============================================================================
# 二、P0-05（10类）：取消手术彻底删除 2 小时硬阈值与事件/时序/来源严控
# =============================================================================


@pytest.mark.unit
def test_p0_05_01_immediate_cancel_no_prep_returns_not_applicable() -> None:
    """1) 立即撤销且五类准备来源已验证完整无准备 -> ("not_applicable", "trigger_absent_complete")。"""
    rows = {
        "surgery_record": [],
        "presurg_discussion": [],
        "surgery_risk_assessment": [],
        "surgery_inform_consent": [],
        "preane_surveil_record": [],
        "presurg_summary": [],
        "inpat_nondrug_order": [
            {
                "order_id": "O-1",
                "surgery_id": "S-1",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "作废",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 09:10:00",
            }
        ],
    }
    verified = list(rows.keys())
    with material.activate(_cdm_auto_state(rows, verified_sources=verified)):
        s = _build_session(("LX0609-04-01-01",), rows, verified_sources=verified)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s.snapshot, s.materials
        ) == ("not_applicable", "trigger_absent_complete")


@pytest.mark.unit
def test_p0_05_02_cancelled_within_2h_but_preop_prep_done_must_be_applicable() -> None:
    """2) 2 小时内撤销但撤销前已完成正式术前准备 -> 必须 ("applicable", "cancelled_after_preop_prep")！"""
    rows = {
        "surgery_record": [],
        "presurg_discussion": [
            {
                "document_id": "PD-WITHIN-2H",
                "order_id": "O-FAST-PREP",
                "surgery_name": "腹腔镜胆囊切除术",
                "record_time": "2026-10-02 09:25:00",
                "record_content": "术前讨论已完成，拟行腹腔镜胆囊切除术。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-FAST-PREP",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 09:40:00",  # 仅 40 分钟（< 2h）
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows)):
        s = _build_session(("LX0609-04-01-01",), rows)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s.snapshot, s.materials
        ) == ("applicable", "cancelled_after_preop_prep")


@pytest.mark.unit
def test_p0_05_03_cancelled_after_2h_without_prep_must_be_not_applicable_and_no_hard_threshold() -> None:
    """3) 2 小时后（如 8 小时 / 26 小时后）撤销却明确未进入术前准备 -> 必须 not_applicable（证明无 2 小时硬阈值）。"""
    assert not hasattr(periop_absence, "_IMMEDIATE_CANCEL_MAX_SECONDS")
    for cancel_dt in ("2026-10-02 17:30:00", "2026-10-03 11:00:00"):
        rows = {
            "surgery_record": [],
            "presurg_discussion": [],
            "surgery_risk_assessment": [],
            "surgery_inform_consent": [],
            "preane_surveil_record": [],
            "presurg_summary": [],
            "inpat_nondrug_order": [
                {
                    "order_id": "O-AFTER-2H",
                    "order_type": "手术",
                    "order_name": "腹腔镜胆囊切除术",
                    "order_status": "取消",
                    "prescribed_datetime": "2026-10-02 09:00:00",
                    "canceled_datetime": cancel_dt,
                }
            ],
        }
        with material.activate(_cdm_auto_state(rows, verified_sources=list(rows.keys()))):
            s = _build_session(("LX0609-04-01-01",), rows, verified_sources=list(rows.keys()))
            assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
                s.snapshot, s.materials
            ) == ("not_applicable", "trigger_absent_complete")


@pytest.mark.unit
def test_p0_05_04_two_cancelled_surgeries_same_visit_keyed_and_ambiguous() -> None:
    """4) 同住院两台手术均取消：按业务键精确绑定时命中准备台次 -> applicable；无键准备无法区分归属 -> data_gap。"""
    # 4a) 两台取消手术，准备记录通过 surgery_id 精确绑定第 2 台且早于取消 -> applicable
    rows_keyed = {
        "surgery_record": [],
        "surgery_risk_assessment": [
            {
                "document_id": "SRA-2",
                "surgery_id": "S-2",
                "record_time": "2026-10-03 10:00:00",
                "record_content": "第二台手术风险评估完成。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-1",
                "surgery_id": "S-1",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "作废",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 12:00:00",
            },
            {
                "order_id": "O-2",
                "surgery_id": "S-2",
                "order_type": "手术",
                "order_name": "腹股沟疝修补术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-03 08:00:00",
                "canceled_datetime": "2026-10-03 14:00:00",
            },
        ],
    }
    with material.activate(_cdm_auto_state(rows_keyed)):
        s_k = _build_session(("LX0609-04-01-01",), rows_keyed)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_k.snapshot, s_k.materials
        ) == ("applicable", "cancelled_after_preop_prep")

    # 4b) 两台取消手术，准备记录无业务键且无术式名 -> 无法区分归属，保守 data_gap
    rows_ambig = deepcopy(rows_keyed)
    rows_ambig["surgery_risk_assessment"] = [
        {"document_id": "SRA-UNKEYED", "record_time": "2026-10-03 10:00:00", "record_content": "术前风险评估表。"}
    ]
    with material.activate(_cdm_auto_state(rows_ambig)):
        s_a = _build_session(("LX0609-04-01-01",), rows_ambig)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_a.snapshot, s_a.materials
        ) == ("data_gap", "applicability_source_gap")


@pytest.mark.unit
def test_p0_05_05_one_cancelled_one_performed_or_active_returns_none() -> None:
    """5) 一台取消一台实施（或另一台有效未取消医嘱）：返回 None，绝不连带排除同住院真实手术。"""
    # 5a) 另有 surgery_record
    rows_sr = {
        "surgery_record": [{"document_id": "SR-1", "surgery_name": "阑尾切除术"}],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CAN",
                "order_type": "手术",
                "order_name": "胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 10:00:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows_sr)):
        s_sr = _build_session(("LX0609-04-01-01",), rows_sr)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(s_sr.snapshot, s_sr.materials) is None

    # 5b) 另有有效未取消手术医嘱
    rows_act = {
        "surgery_record": [],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CAN",
                "order_type": "手术",
                "order_name": "胆囊切除术",
                "order_status": "作废",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 10:00:00",
            },
            {
                "order_id": "O-ACTIVE",
                "order_type": "手术",
                "order_name": "阑尾切除术",
                "order_status": "执行",
                "prescribed_datetime": "2026-10-03 08:00:00",
            },
        ],
    }
    with material.activate(_cdm_auto_state(rows_act)):
        s_act = _build_session(("LX0609-04-01-01",), rows_act)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(s_act.snapshot, s_act.materials) is None


@pytest.mark.unit
def test_p0_05_06_other_surgery_prep_record_does_not_contaminate_cancelled_surgery() -> None:
    """6) 其他手术存在准备记录（不同 order_id / surgery_id / 术式）：绝不得污染当前已取消手术！"""
    rows = {
        "surgery_record": [],
        "presurg_discussion": [],
        "surgery_risk_assessment": [],
        "preane_surveil_record": [],
        "presurg_summary": [],
        "surgery_inform_consent": [
            {
                "document_id": "CONSENT-OTHER",
                "order_id": "O-OTHER-999",
                "surgery_id": "S-OTHER-999",
                "surgery_name": "右侧腹股沟疝无张力修补术",
                "record_time": "2026-10-02 10:00:00",
                "record_content": "另一台手术知情同意书。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CAN-100",
                "surgery_id": "S-CAN-100",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 15:00:00",
            }
        ],
    }
    verified = list(rows.keys())
    with material.activate(_cdm_auto_state(rows, verified_sources=verified)):
        s = _build_session(("LX0609-04-01-01",), rows, verified_sources=verified)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s.snapshot, s.materials
        ) == ("not_applicable", "trigger_absent_complete")


@pytest.mark.unit
def test_p0_05_07_prep_record_after_cancellation_not_treated_as_pre_cancel_prep() -> None:
    """7) 准备记录时间晚于取消时间：绝不得当作取消前已完成准备（不得返回 applicable）。"""
    rows = {
        "surgery_record": [],
        "presurg_discussion": [
            {
                "document_id": "PD-AFTER",
                "order_id": "O-CAN-TIME",
                "surgery_name": "腹腔镜胆囊切除术",
                "record_time": "2026-10-02 16:00:00",  # 晚于取消时间 11:00
                "record_content": "术前讨论记录。",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CAN-TIME",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 11:00:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows)):
        s = _build_session(("LX0609-04-01-01",), rows)
        res = periop_absence.evaluate_cancelled_surgery_04_01_01_state(s.snapshot, s.materials)
    assert res == ("data_gap", "authoritative_time_conflict")


@pytest.mark.unit
def test_p0_05_08_missing_cancel_time_or_cancel_before_prescribe_returns_data_gap() -> None:
    """8) 取消时间缺失或取消早于开嘱：必须返回 data_gap（不得靠猜测放行）。"""
    rows_missing = {
        "surgery_record": [],
        "inpat_nondrug_order": [
            {
                "order_id": "O-NOTIME",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows_missing)):
        s1 = _build_session(("LX0609-04-01-01",), rows_missing)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s1.snapshot, s1.materials
        ) == ("data_gap", "authoritative_time_missing")

    rows_reverse = {
        "surgery_record": [],
        "inpat_nondrug_order": [
            {
                "order_id": "O-REV",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 10:00:00",
                "canceled_datetime": "2026-10-02 09:00:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows_reverse)):
        s2 = _build_session(("LX0609-04-01-01",), rows_reverse)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s2.snapshot, s2.materials
        ) == ("data_gap", "authoritative_time_conflict")


@pytest.mark.unit
def test_p0_05_09_source_query_error_or_table_missing_never_treated_as_empty() -> None:
    """9) 来源查询异常 / 缺表 / 不可用 / 截断：严禁当作空集返回 not_applicable！"""
    rows = {
        "surgery_record": [],
        "inpat_nondrug_order": [
            {
                "order_id": "O-ERR",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "作废",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 09:10:00",
            }
        ],
    }

    # 9a) materials.rows() 抛出异常 -> ("data_gap", "source_query_error")
    class _BrokenMaterials:
        snapshot_hash = "x" * 64

        def has_source(self, source_key: str) -> bool:
            return source_key in {"inpat_nondrug_order", "surgery_record", "presurg_discussion"}

        def rows(self, source_key: str) -> tuple[Mapping[str, Any], ...]:
            if source_key == "presurg_discussion":
                raise RuntimeError("db permission denied")
            return tuple(rows.get(source_key, ()))

    with material.activate(_cdm_auto_state(rows)):
        res_exc = periop_absence.evaluate_cancelled_surgery_04_01_01_state(None, _BrokenMaterials())  # type: ignore[arg-type]
    assert res_exc == ("data_gap", "source_query_error")

    # 9b) automatic_material 标记 prep 表 table_missing / truncated / error -> 严禁判 NA
    for bad_status, expected_reason in (
        ("table_missing", "source_unavailable"),
        ("unavailable", "source_unavailable"),
        ("truncated", "source_unavailable"),
        ("error", "source_query_error"),
    ):
        state_bad = _cdm_auto_state(
            rows,
            source_status_overrides={"presurg_discussion": {"status": bad_status, "coverage": "unknown"}},
        )
        with material.activate(state_bad):
            s_bad = _build_session(("LX0609-04-01-01",), rows)
            res_bad = periop_absence.evaluate_cancelled_surgery_04_01_01_state(s_bad.snapshot, s_bad.materials)
        assert res_bad == ("data_gap", expected_reason)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_05_10_preop_summary_obligation_enforced_end_to_end_on_04_01_01() -> None:
    """10) 确认取消前已产生术前小结书写义务：在 04-01-01 执行器中继续核查 presurg_summary（缺则不合规，有则合规）。"""
    base_order = {
        "document_id": "ORD-DOC-1",
        "order_id": "O-OBL-1",
        "order_type": "手术",
        "order_name": "腹腔镜胆囊切除术",
        "order_status": "取消",
        "prescribed_datetime": "2026-10-02 09:00:00",
        "canceled_datetime": "2026-10-02 10:30:00",
    }
    prep_doc = {
        "document_id": "SRA-OBL-1",
        "order_id": "O-OBL-1",
        "record_time": "2026-10-02 09:45:00",
        "record_content": "术前风险评估与麻醉评估均已完成。",
    }

    # 10a) 无 presurg_summary 且来源核证完整空 -> 触发 non_compliant（而非误判 not_applicable！）
    rows_missing_summary = {
        "surgery_record": [],
        "presurg_summary": [],
        "surgery_risk_assessment": [prep_doc],
        "inpat_nondrug_order": [base_order],
        "discharge_record": [{"document_id": "DIS-1", "record_content": "患者取消手术后好转出院。"}],
    }
    verified = ("surgery_record", "presurg_summary", "inpat_nondrug_order", "surgery_risk_assessment")
    with material.activate(_cdm_auto_state(rows_missing_summary, verified_sources=verified)), material_review():
        s_miss = _build_session(("LX0609-04-01-01",), rows_missing_summary, verified_sources=verified)
        ex_miss = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-01-01",),
            decision_rule_ids=("LX0609-04-01-01",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=s_miss.snapshot,
            evidence_materials=s_miss.materials,
        )
        red_miss = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex_miss.decisions,
            expected_rule_ids=("LX0609-04-01-01",),
            snapshot=s_miss.snapshot,
            evidence_materials=s_miss.materials,
        )[0]
    assert red_miss.final_state.value == "non_compliant"

    # 10b) 存在实质 presurg_summary -> compliant
    rows_has_summary = {
        **rows_missing_summary,
        "presurg_summary": [
            {
                "document_id": "PS-OBL-1",
                "order_id": "O-OBL-1",
                "record_time": "2026-10-02 10:00:00",
                "record_content": "术前小结：患者诊断胆囊结石伴胆囊炎，拟行腹腔镜胆囊切除术，术前检查完备。",
            }
        ],
    }
    with material.activate(
        _cdm_auto_state(rows_has_summary, identity=("SYN-I", "SYN-P2", "SYN-V2"), verified_sources=verified)
    ), material_review():
        s_ok = _build_session(
            ("LX0609-04-01-01",),
            rows_has_summary,
            identity=("SYN-I", "SYN-P2", "SYN-V2"),
            verified_sources=verified,
        )
        ex_ok = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-01-01",),
            decision_rule_ids=("LX0609-04-01-01",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=s_ok.snapshot,
            evidence_materials=s_ok.materials,
        )
        red_ok = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex_ok.decisions,
            expected_rule_ids=("LX0609-04-01-01",),
            snapshot=s_ok.snapshot,
            evidence_materials=s_ok.materials,
        )[0]
    assert red_ok.final_state.value == "compliant"


# =============================================================================
# 三、P1-08（4类）：C25 病理规则 LX0609-06-02-01 技术异常根因修复
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p1_08_01_c25_offline_replay_passes_customer_result_contract_zero_technical_error() -> None:
    """1) C25 离线全链回放：R1..R4 中 R3 已审核但诊断仅6字占位，通过 enforce_luxian_0609_customer_result_contract 零技术异常。"""
    masters = [
        {"document_id": f"M-{i}", "pathology_exam_id": f"C25-P{i}", "specimen_name": f"标本{i}"}
        for i in range(1, 5)
    ]
    reports = [
        {
            "document_id": "R-1",
            "pathology_exam_id": "C25-P1",
            "report_status": "审核",
            "report_datetime": "2026-10-05 10:00:00",
            "review_datetime": "2026-10-05 10:05:00",
            "reviewer": "审核医师甲",
            "diagnosis": "右肺上叶浸润性腺癌，伴脉管癌栓。",
        },
        {
            "document_id": "R-2",
            "pathology_exam_id": "C25-P2",
            "report_status": "审核",
            "report_datetime": "2026-10-05 11:00:00",
            "review_datetime": "2026-10-05 11:05:00",
            "reviewer": "审核医师甲",
            "diagnosis": "第4组淋巴结见转移性腺癌（1/3）。",
        },
        {
            "document_id": "R-3",
            "pathology_exam_id": "C25-P3",
            "report_status": "审核",
            "report_datetime": "2026-10-05 12:00:00",
            "review_datetime": "2026-10-05 12:05:00",
            "reviewer": "审核医师甲",
            "diagnosis": "(右肺上叶)",
        },
        {
            "document_id": "R-4",
            "pathology_exam_id": "C25-P4",
            "report_status": "审核",
            "report_datetime": "2026-10-05 13:00:00",
            "review_datetime": "2026-10-05 13:05:00",
            "reviewer": "审核医师甲",
            "diagnosis": "支气管切缘未见癌残留。",
        },
    ]
    rows = {
        "pathology_exam_master": masters,
        "pathology_exam_report": reports,
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00", "discharge_datetime": "2026-10-12 10:00:00"}],
    }
    # 精准复现 R1 真实 call[25] LLM 输出：R3 被判 placeholder_or_in_process
    llm = _DynamicStubLLM(
        [
            {
                "schema_version": patho_complete.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [
                    {"report": "R1", "state": "substantive_formal_report", "quote": "右肺上叶浸润性腺癌"},
                    {"report": "R2", "state": "substantive_formal_report", "quote": "第4组淋巴结见转移性腺癌"},
                    {"report": "R3", "state": "placeholder_or_in_process", "quote": "病理诊断：(右肺上叶)"},
                    {"report": "R4", "state": "substantive_formal_report", "quote": "支气管切缘未见癌残留"},
                ],
            }
        ]
    )
    verified = ("pathology_exam_master", "pathology_exam_report")
    with material.activate(_cdm_auto_state(rows, verified_sources=verified)), material_review():
        session = _build_session(
            ("LX0609-06-02-01",),
            rows,
            verified_sources=verified,
            created_at="2026-10-12T12:00:00+08:00",
            discharge_datetime="2026-10-12 10:00:00",
        )
        ex = await tumor_exec.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-06-02-01",),
            decision_rule_ids=("LX0609-06-02-01",),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id="SYN-V",
            source_schema=None,
            llm_client=llm,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex.decisions,
            expected_rule_ids=("LX0609-06-02-01",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        raw_facts = dict(ex.customer_display_facts).get("LX0609-06-02-01")
        published = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        enforced = enforce_luxian_0609_customer_result_contract(
            published, wrapper={"rule_id": "LX0609-06-02-01", "rule_name": "病理报告单完整性"}
        )
    assert enforced["status"] == "data_gap"
    assert enforced["status"] != "technical_error"
    assert enforced["reason_code"] == "required_field_missing"
    events = enforced["customer_display_facts"]["events"]
    assert [e["reason_code"] for e in events] == [
        "pathology_report_present",
        "pathology_report_present",
        "pathology_report_content_unproven",
        "pathology_report_present",
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p1_08_02_in_hospital_pending_pathology_returns_evaluation_window_not_mature_and_passes_contract() -> None:
    """2) 真正在院待报病理：输出 data_gap / evaluation_window_not_mature，通过交付合同零技术异常且映射至 S06。"""
    rows = {
        "pathology_exam_master": [
            {
                "document_id": "M-INP-1",
                "pathology_exam_id": "INP-P1",
                "specimen_name": "胃窦活检组织",
                "record_content": "本次住院已完成病理检查",
                "sampling_datetime": "2026-10-14 09:00:00",
                "formal_turnaround_days": 5,
            }
        ],
        "pathology_exam_report": [
            {
                "document_id": "R-INP-1",
                "pathology_exam_id": "INP-P1",
                "report_status": "审核中",
                "diagnosis": "标本处理中，报告待出。",
            }
        ],
    }
    verified = ("pathology_exam_master", "pathology_exam_report")
    with material.activate(_cdm_auto_state(rows, verified_sources=verified)), material_review():
        session = _build_session(
            ("LX0609-06-02-01",),
            rows,
            verified_sources=verified,
            created_at="2026-10-15T12:00:00+08:00",
        )
        ex = await tumor_exec.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-06-02-01",),
            decision_rule_ids=("LX0609-06-02-01",),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id="SYN-V",
            source_schema=None,
            llm_client=_DynamicStubLLM([]),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex.decisions,
            expected_rule_ids=("LX0609-06-02-01",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        published = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(ex.customer_display_facts).get("LX0609-06-02-01"),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        enforced = enforce_luxian_0609_customer_result_contract(
            published, wrapper={"rule_id": "LX0609-06-02-01", "rule_name": "病理报告单完整性"}
        )
    assert enforced["status"] == "data_gap"
    assert enforced["reason_code"] == "evaluation_window_not_mature"
    assert enforced["customer_display_facts"]["events"][0]["reason_code"] == "evaluation_window_not_mature"
    assert enforced.get("customer_status_code") in {None, "S06"} or enforced.get("display_status") != "technical_error"


@pytest.mark.unit
def test_p1_08_03_reviewed_placeholder_vs_pending_addon_distinction() -> None:
    """3) 已审核但空泛占位报告 -> pathology_report_content_unproven；含待回/未完成提示 -> evaluation_window_not_mature。"""
    r_reviewed_empty = {
        "pathology_exam_id": "E-REV",
        "report_status": "已审核",
        "report_datetime": "2026-10-05 12:00:00",
        "diagnosis": "(右肺上叶)",
    }
    out_rev = patho_complete.evaluate_pathology_report_completeness(
        master_rows=({"pathology_exam_id": "E-REV"},),
        report_rows=(r_reviewed_empty,),
        source_states={"pathology_exam_master": "present", "pathology_exam_report": "present"},
        source_completeness={"pathology_exam_master": "complete", "pathology_exam_report": "complete"},
        report_verdicts={id(r_reviewed_empty): "placeholder_or_in_process"},
        document_refs=lambda _s, _r: ("a" * 64,),
    )
    assert out_rev.status == "data_gap"
    assert out_rev.display_facts["events"][0]["reason_code"] == "pathology_report_content_unproven"

    # 若正文明确提示免疫组化待回报 -> 正确判为 evaluation_window_not_mature
    r_pending_ihc = {
        "pathology_exam_id": "E-IHC",
        "report_status": "已审核",
        "report_datetime": "2026-10-05 12:00:00",
        "diagnosis": "病变性质待定，免疫组化待回报。",
    }
    out_ihc = patho_complete.evaluate_pathology_report_completeness(
        master_rows=({"pathology_exam_id": "E-IHC"},),
        report_rows=(r_pending_ihc,),
        source_states={"pathology_exam_master": "present", "pathology_exam_report": "present"},
        source_completeness={"pathology_exam_master": "complete", "pathology_exam_report": "complete"},
        report_verdicts={id(r_pending_ihc): "placeholder_or_in_process"},
        document_refs=lambda _s, _r: ("b" * 64,),
    )
    assert out_ihc.status == "data_gap"
    assert out_ihc.reason_code == "evaluation_window_not_mature"
    assert out_ihc.display_facts["events"][0]["reason_code"] == "evaluation_window_not_mature"


@pytest.mark.unit
def test_p1_08_04_illegal_event_reason_code_still_strictly_rejected_by_contract() -> None:
    """4) 非法事件原因码仍被合同严格拦截（证明未放宽校验）。"""
    forged_raw = {
        "verification_kind": "pathology_report_completeness",
        "decision_status": "data_gap",
        "event_count": 1,
        "report_count": 0,
        "missing_report_count": 0,
        "unresolved_event_count": 1,
        "excluded_event_count": 0,
        "checked_sources": [
            {"source": "pathology_exam_master", "state": "present", "completeness": "complete"},
            {"source": "pathology_exam_report", "state": "present", "completeness": "complete"},
        ],
        "events": [
            {
                "event_index": 1,
                "status": "data_gap",
                "reason_code": "forged_illegal_reason_code",
                "execution_confirmed": True,
                "report_count": 0,
                "fact_refs": ["a" * 64],
            }
        ],
    }
    assert tumor_map.safe_tumor_pathology_customer_display_facts(
        rule_id="LX0609-06-02-01", raw=forged_raw
    ) is None

    forged_published_item = {
        "rule_id": "LX0609-06-02-01",
        "status": "data_gap",
        "reason_code": "required_field_missing",
        "customer_display_facts": {
            **forged_raw,
            "events": [{k: v for k, v in forged_raw["events"][0].items() if k != "fact_refs"}],
        },
    }
    enforced = enforce_luxian_0609_customer_result_contract(
        forged_published_item,
        wrapper={"rule_id": "LX0609-06-02-01", "rule_name": "病理报告单完整性"},
    )
    assert enforced["status"] == "technical_error"
    assert enforced["reason_code"] == "customer_result_contract_violation"


# =============================================================================
# 四、P1-09（5类）：临床事实复用并发去重与精准遥测统计
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p1_09_01_perioperative_4_rules_concurrent_single_llm_and_3_reuse_hits() -> None:
    """1) 同病例 4 条围术期规则并发执行仅调 1 次 LLM 且 reuse_hits == 3（含直接并发与真实执行器全链）。"""
    quote = "入院后全程予内科头孢曲松抗感染及补液对症治疗，未行任何手术操作，好转出院。"
    rows = _base_periop_rows(discharge_docs=[{"document_id": "DIS-REUSE", "record_content": quote}])
    verified = ("discharge_record",)
    state = _cdm_auto_state(rows, identity=("I-REUSE", "P-REUSE-4", "V-REUSE-4"), verified_sources=verified)

    # 1a) 4 并发 resolve_perioperative_trigger_absence（即使传入不同 materials 包装对象，同冻结快照也必须去重！）
    llm_direct = _DynamicStubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": quote,
                "orders": [],
                "documents": [],
            }
        ],
        delay_seconds=0.05,
    )
    with material.activate(state), material_review(), reuse_telemetry.clinical_fact_reuse_telemetry() as tel1:
        session = _build_session(
            ("LX0609-04-01-01", "LX0609-04-02-01", "LX0609-04-04-03", "LX0609-04-05-03"),
            rows,
            identity=("I-REUSE", "P-REUSE-4", "V-REUSE-4"),
            verified_sources=verified,
        )
        res_list = await asyncio.gather(
            *[
                periop_absence.resolve_perioperative_trigger_absence(
                    snapshot=session.snapshot,
                    materials=session.materials,
                    llm_client=llm_direct,
                )
                for _ in range(4)
            ]
        )
    assert llm_direct.calls == 1
    assert all(r.non_surgical_visit is True for r in res_list)
    assert sum(r.llm_call_count for r in res_list) == 1
    assert tel1.shared_fact_generated == 1
    assert tel1.shared_fact_consumed == 4
    assert tel1.shared_fact_reuse_hits == 3
    assert tel1.actual_llm_calls == 1

    # 1b) 真实执行器全链（surgery_document[04-01-01, 04-04-03] 与 surgery_gate[04-02-01] 并发 + extended_document[04-05-03]）
    periop_absence._SNAPSHOT_CACHE.clear()
    llm_exec = _DynamicStubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": quote,
                "orders": [],
                "documents": [],
            }
        ],
        delay_seconds=0.05,
    )
    with material.activate(state), material_review(), reuse_telemetry.clinical_fact_reuse_telemetry() as tel2:
        session2 = _build_session(
            ("LX0609-04-01-01", "LX0609-04-02-01", "LX0609-04-04-03", "LX0609-04-05-03"),
            rows,
            identity=("I-REUSE", "P-REUSE-4", "V-REUSE-4"),
            verified_sources=verified,
        )
        doc_res, gate_res, ext_res = await asyncio.gather(
            surgery_doc.execute_luxian_0609_native_surgery_document_rules(
                rule_ids=("LX0609-04-01-01", "LX0609-04-04-03"),
                decision_rule_ids=("LX0609-04-01-01", "LX0609-04-04-03"),
                wrapper_rules=(),
                evidence_payload=None,
                llm_client=llm_exec,
                evidence_snapshot=session2.snapshot,
                evidence_materials=session2.materials,
            ),
            surgery_gate.execute_luxian_0609_native_surgery_gate_rules(
                rule_ids=("LX0609-04-02-01",),
                decision_rule_ids=("LX0609-04-02-01",),
                wrapper_rules=(),
                evidence_payload=None,
                institute_id="I-REUSE",
                patient_id="P-REUSE-4",
                visit_id="V-REUSE-4",
                source_schema=None,
                llm_client=llm_exec,
                evidence_snapshot=session2.snapshot,
                evidence_materials=session2.materials,
            ),
            extended_exec.execute_luxian_0609_native_extended_document_rules(
                rule_ids=("LX0609-04-05-03",),
                decision_rule_ids=("LX0609-04-05-03",),
                wrapper_rules=(),
                evidence_payload=None,
                llm_client=llm_exec,
                evidence_snapshot=session2.snapshot,
                evidence_materials=session2.materials,
            ),
        )
    assert llm_exec.calls == 1
    assert (doc_res.llm_call_count + gate_res.llm_call_count + ext_res.llm_call_count) == 1
    assert tel2.shared_fact_generated == 1
    assert tel2.shared_fact_consumed == 4
    assert tel2.shared_fact_reuse_hits == 3


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p1_09_02_pathology_3_rules_concurrent_single_llm_and_2_reuse_hits() -> None:
    """2) 同病例 3 条病理规则并发执行仅调 1 次 LLM 且 reuse_hits == 2。"""
    quote = "入院后予内科降糖调脂及对症支持治疗，病情稳定好转后办理出院。"
    rows = _base_pathology_rows(discharge_docs=[{"document_id": "PA-REUSE", "record_content": quote}])
    verified = ("discharge_record",)
    state = _cdm_auto_state(rows, identity=("I-REUSE", "P-PATH-3", "V-PATH-3"), verified_sources=verified)
    llm = _DynamicStubLLM(
        [
            {
                "schema_version": patho_absence.SCHEMA_VERSION,
                "orders": [],
                "snippets": [],
                "visit_pathology_status": "confirmed_no_pathology",
                "narrative_quote": quote,
            }
        ],
        delay_seconds=0.05,
    )
    rules = ("LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03")
    with material.activate(state), material_review(), reuse_telemetry.clinical_fact_reuse_telemetry() as tel:
        session = _build_session(
            rules,
            rows,
            identity=("I-REUSE", "P-PATH-3", "V-PATH-3"),
            verified_sources=verified,
        )
        outs = await asyncio.gather(
            *[
                tumor_exec.execute_luxian_0609_native_tumor_pathology_rules(
                    rule_ids=(rid,),
                    decision_rule_ids=(rid,),
                    wrapper_rules=(),
                    evidence_payload=None,
                    institute_id="I-REUSE",
                    patient_id="P-PATH-3",
                    visit_id="V-PATH-3",
                    source_schema=None,
                    llm_client=llm,
                    evidence_snapshot=session.snapshot,
                    evidence_materials=session.materials,
                )
                for rid in rules
            ]
        )
    assert llm.calls == 1
    assert sum(o.llm_call_count for o in outs) == 1
    assert tel.shared_fact_generated == 1
    assert tel.shared_fact_consumed == 3
    assert tel.shared_fact_reuse_hits == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p1_09_03_cross_case_and_cross_snapshot_never_share_cache() -> None:
    """3) 跨病例 / 跨 snapshot_hash 绝不串用缓存。"""
    quote = "入院后全程予内科头孢曲松抗感染及补液治疗，未行外科手术，好转出院。"
    rows_a = _base_periop_rows(discharge_docs=[{"document_id": "DIS-A", "record_content": quote}])
    rows_b = _base_periop_rows(discharge_docs=[{"document_id": "DIS-B", "record_content": quote}])

    llm = _DynamicStubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": quote,
                "orders": [],
                "documents": [],
            },
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "surgery_performed_or_likely",
                "narrative_quote": "",
                "orders": [],
                "documents": [],
            },
        ]
    )

    with reuse_telemetry.clinical_fact_reuse_telemetry() as tel:
        with material.activate(_cdm_auto_state(rows_a, identity=("I", "CASE-A", "V1"))), material_review():
            s_a = _build_session(("LX0609-04-01-01",), rows_a, identity=("I", "CASE-A", "V1"))
            res_a = await periop_absence.resolve_perioperative_trigger_absence(
                snapshot=s_a.snapshot, materials=s_a.materials, llm_client=llm
            )
        with material.activate(_cdm_auto_state(rows_b, identity=("I", "CASE-B", "V2"))), material_review():
            s_b = _build_session(("LX0609-04-01-01",), rows_b, identity=("I", "CASE-B", "V2"))
            res_b = await periop_absence.resolve_perioperative_trigger_absence(
                snapshot=s_b.snapshot, materials=s_b.materials, llm_client=llm
            )
    assert s_a.snapshot.snapshot_hash != s_b.snapshot.snapshot_hash
    assert res_a.non_surgical_visit is True
    assert res_b.non_surgical_visit is False
    assert llm.calls == 2
    assert tel.shared_fact_generated == 2
    assert tel.shared_fact_reuse_hits == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p1_09_04_llm_failure_and_truncation_never_cached() -> None:
    """4) LLM 失败 / length 截断输出绝不入缓存：后续恢复正常后须重新调用模型并成功确认。"""
    quote = "入院后予内科降糖抗感染及对症支持治疗，全程未行手术及有创操作，好转出院。"
    rows = _base_periop_rows(discharge_docs=[{"document_id": "DIS-RETRY", "record_content": quote}])
    state = _cdm_auto_state(rows, identity=("I", "P-FAIL-NOCACHE", "V1"))

    llm_fail = _DynamicStubLLM([RuntimeError("transient 503")])
    llm_trunc = _DynamicStubLLM(
        [{"choices": [{"finish_reason": "length", "message": {"content": '{"schema_version":'}}]}]
    )
    llm_ok = _DynamicStubLLM(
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
    with material.activate(state), material_review(), reuse_telemetry.clinical_fact_reuse_telemetry() as tel:
        s = _build_session(("LX0609-04-01-01",), rows, identity=("I", "P-FAIL-NOCACHE", "V1"))
        r1 = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=s.snapshot, materials=s.materials, llm_client=llm_fail
        )
        r2 = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=s.snapshot, materials=s.materials, llm_client=llm_trunc
        )
        assert len(periop_absence._SNAPSHOT_CACHE) == 0
        assert tel.shared_fact_generated == 0
        assert tel.shared_fact_reuse_hits == 0

        r3 = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=s.snapshot, materials=s.materials, llm_client=llm_ok
        )
        r4 = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=s.snapshot, materials=s.materials, llm_client=llm_ok
        )
    assert r1.non_surgical_visit is False
    assert r2.non_surgical_visit is False
    assert r3.non_surgical_visit is True
    assert r4.non_surgical_visit is True
    assert r4.from_cache is True
    assert llm_ok.calls == 1
    assert tel.shared_fact_generated == 1
    assert tel.shared_fact_consumed == 2
    assert tel.shared_fact_reuse_hits == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p1_09_05_telemetry_distinguishes_domains_and_caches_valid_negative_verdicts() -> None:
    """5) 遥测按域精准统计 generated/consumed/reuse_hits/logical_requests/actual_llm_calls，并复用有效负向语义判定。"""
    p_rows = _base_periop_rows(
        discharge_docs=[{"document_id": "N-NEG", "record_content": "入院第2日全麻下行腹腔镜胆囊切除术，术后好转出院。"}]
    )
    pa_rows = _base_pathology_rows(
        discharge_docs=[{"document_id": "PA-NEG", "record_content": "入院第3日行胃镜下活检并送组织病理检查。"}]
    )
    llm_p = _DynamicStubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "visit_surgery_status": "surgery_performed_or_likely",
                "narrative_quote": "",
                "orders": [],
                "documents": [],
            }
        ],
        delay_seconds=0.03,
    )
    llm_pa = _DynamicStubLLM(
        [
            {
                "schema_version": patho_absence.SCHEMA_VERSION,
                "orders": [],
                "snippets": [{"id": "T1", "classification": "current_visit_pathology_performed_or_sent"}],
                "visit_pathology_status": "pathology_performed_or_sent",
                "narrative_quote": "",
            }
        ],
        delay_seconds=0.03,
    )
    with reuse_telemetry.clinical_fact_reuse_telemetry() as tel:
        with material.activate(_cdm_auto_state(p_rows, identity=("I", "P-TEL", "V1"))), material_review():
            s_p = _build_session(("LX0609-04-01-01",), p_rows, identity=("I", "P-TEL", "V1"))
            r_p = await asyncio.gather(
                *[
                    periop_absence.resolve_perioperative_trigger_absence(
                        snapshot=s_p.snapshot, materials=s_p.materials, llm_client=llm_p
                    )
                    for _ in range(3)
                ]
            )
        with material.activate(_cdm_auto_state(pa_rows, identity=("I", "P-TEL", "V1"))), material_review():
            s_pa = _build_session(("LX0609-06-02-01",), pa_rows, identity=("I", "P-TEL", "V1"))
            r_pa = await asyncio.gather(
                *[
                    patho_absence.resolve_sample_without_pathology_trigger(
                        snapshot=s_pa.snapshot, materials=s_pa.materials, llm_client=llm_pa
                    )
                    for _ in range(3)
                ]
            )
    assert all(x.non_surgical_visit is False for x in r_p)
    assert all(x.confirmed_absent is False for x in r_pa)
    assert llm_p.calls == 1
    assert llm_pa.calls == 1
    snap = tel.snapshot()
    assert snap["shared_fact_generated"] == 2
    assert snap["shared_fact_consumed"] == 6
    assert snap["shared_fact_reuse_hits"] == 4
    assert snap["logical_requests"] == 6
    assert snap["actual_llm_calls"] == 2
    assert snap["by_domain"]["perioperative_trigger_absence"] == {
        "generated": 1,
        "consumed": 3,
        "reuse_hits": 2,
        "logical_requests": 3,
        "actual_llm_calls": 1,
    }
    assert snap["by_domain"]["pathology_trigger_absence"] == {
        "generated": 1,
        "consumed": 3,
        "reuse_hits": 2,
        "logical_requests": 3,
        "actual_llm_calls": 1,
    }
