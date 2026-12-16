"""LX0609-06-01-03 证据优先（有什么病历材料，就用什么材料做质控）回归测试。

覆盖核心契约：
1. 区分 QueryStatus.ERROR（本次读取失败 -> technical_error / source_query_error）、
   查询成功 0 行（本次材料中未见... -> not_applicable）与截断（读取结果截断 -> data_gap / source_truncated）；
2. exam_master 缺失（table_missing / empty_unconfirmed）时仍直接读取并展示正式 CT/MRI 报告，
   医生/管理员文案写明「本次材料中已见 1 份胸部CT正式报告」及主记录未确认原因；
3. 重点场景 1：腰椎 MRI 医嘱（裸“执行”）+ 仅肌骨彩超报告 -> 分开展示，绝不把彩超配给 MRI，
   non_target_reports 保留彩超名称与结果，保持裸“执行”未确认；
4. 2 次检查（1 匹配 1 未匹配）逐项列名与结果、汇总核对/匹配/未匹配项；
5. 关联歧义保留候选项目与已匹配正式报告结果，明确指出歧义项需复核；
6. 对照组：去掉 automatic_material 覆盖元数据 vs cdm-auto-v1（coverage="unknown"）结论与文案一致。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import nullcontext
import re
from typing import Any

import pytest
from sqlalchemy import create_engine, event as sa_event, inspect as sa_inspect, text as sa_text

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_ctx
from app.services.custom_qc_workspace_service import project_customer_safe_result_item
from app.services.luxian_0609 import source_evidence_reader as reader
from app.services.luxian_0609.canonical_result_finalizer import (
    luxian_0609_customer_result_contract_holds,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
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
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    SourceEvidenceQueryError,
    SourceEvidenceUnavailable,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.exam_lab_result_mapping import (
    safe_exam_lab_customer_display_facts,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.luxian_0609.source_registry import (
    SOURCE_REGISTRY_VERSION,
    resolve_luxian_0609_physical_source_entry,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.qc_workspace.canonical_result_store import (
    envelope_item_from_rule_result,
)

CT_RULE = "LX0609-06-01-03"
ORDER_SOURCE = "inpat_nondrug_order.exam_lab_order"
SOURCES = (ORDER_SOURCE, "exam_master", "exam_item_report")
_FORBIDDEN_WORDS = re.compile(
    r"(LLM|prompt|raw_response|medical_text|record_content|documents|bundle|embedding|\braw\b|\bevidence\b)",
    re.IGNORECASE,
)


class _ForbiddenLlmClient:
    async def generate(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("LX0609-06-01-03 不得调用模型")


def _unknown_scope(*, status: str, row_count: int) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": row_count,
        "publication": "receipt_unverified",
    }


def _assert_customer_copy_clean(canonical: Mapping[str, Any]) -> None:
    for field in ("findings", "evidence", "suggestion", "customer_message"):
        text = str(canonical.get(field) or "")
        assert not _FORBIDDEN_WORDS.search(text), f"{field} 含禁用内部词: {text}"
        assert "人工复核" not in text, f"{field} 不应使用会被前端改写的“人工复核”: {text}"


async def _run_060103(
    *,
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    unavailable_sources: frozenset[str] = frozenset(),
    error_sources: frozenset[str] = frozenset(),
    truncated_sources: frozenset[str] = frozenset(),
    with_unknown_coverage: bool = True,
) -> tuple[Any, dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    scopes: dict[str, dict[str, Any]] = {}
    if with_unknown_coverage:
        for key in SOURCES:
            if key in unavailable_sources or key in error_sources:
                scopes[key] = _unknown_scope(status="table_missing", row_count=0)
            else:
                rows = rows_by_source.get(key, ())
                scopes[key] = _unknown_scope(
                    status="available" if rows else "empty_unconfirmed",
                    row_count=len(rows),
                )

    def _read_rows(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        if key in error_sources:
            raise SourceEvidenceQueryError(f"{key} query error")
        if key in unavailable_sources:
            raise SourceEvidenceUnavailable(f"{key} unavailable")
        rows = tuple(dict(item) for item in rows_by_source.get(key, ()))
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=key in truncated_sources,
            limit_rows=200,
            material_scope=scopes.get(key) if with_unknown_coverage else None,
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
            selected_rule_ids=(CT_RULE,),
            institute_id="INST-EF",
            patient_id="PAT-EF",
            visit_id="VIS-EF",
            source_schema="cdm",
            created_at="2026-06-05T12:00:00+08:00",
            evaluation_as_of_date="2026-06-05",
            evaluation_horizon_policy="frozen_task_date",
            row_reader=_read_rows,
        )
        wrapper_rules = [{"rule_id": CT_RULE, "rule_code": CT_RULE, "name": CT_RULE}]
        execution = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(CT_RULE,),
            decision_rule_ids=(CT_RULE,),
            wrapper_rules=wrapper_rules,
            evidence_payload={},
            llm_client=_ForbiddenLlmClient(),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        assert execution.llm_call_count == 0
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(CT_RULE,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        canonical = aggregate_luxian_0609_results(
            wrapper_rules=wrapper_rules,
            execution_results=list(execution.results),
            reduced_decisions=reduced,
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=execution.customer_display_facts,
            audit_context={
                "visit_id": "VIS-EF",
                "model_name": "",
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
        )[0]
    assert luxian_0609_customer_result_contract_holds(canonical)
    _assert_customer_copy_clean(canonical)
    if canonical["status"] == "technical_error":
        return reduced[0], canonical, None, None
    envelope = envelope_item_from_rule_result(canonical, hmac_key="test-hmac-key")
    safe_dto = project_customer_safe_result_item(
        {**envelope, "institute_id": "INST-EF", "patient_id": "PAT-EF", "visit_id": "VIS-EF"},
        hmac_key="test-hmac-key",
    )
    return reduced[0], canonical, envelope, safe_dto


@pytest.mark.asyncio
async def test_06_01_03_distinguishes_query_error_empty_and_truncated() -> None:
    """区分查询失败（technical_error/source_query_error）、成功 0 行（not_applicable）与截断（source_truncated）。"""
    # 1. query_state == "error" -> technical_error / source_query_error
    for err_src in ("exam_item_report", "exam_master", ORDER_SOURCE):
        unavail = frozenset({"exam_master"}) if err_src == ORDER_SOURCE else frozenset()
        r_err, c_err, _, _ = await _run_060103(
            rows_by_source={},
            error_sources=frozenset({err_src}),
            unavailable_sources=unavail,
            with_unknown_coverage=True,
        )
        assert (r_err.final_state.value, r_err.reason_code) == ("technical_error", "source_query_error")
        assert (c_err["status"], c_err["reason_code"]) == ("technical_error", "source_query_error")
        assert "本次读取失败" in c_err["findings"]

    # 2. 查询成功 0 行（含 empty_unconfirmed / coverage="unknown"）-> not_applicable
    r_empty, c_empty, e_empty, dto_empty = await _run_060103(
        rows_by_source={ORDER_SOURCE: (), "exam_master": (), "exam_item_report": ()},
        with_unknown_coverage=True,
    )
    assert (r_empty.final_state.value, r_empty.reason_code) == ("not_applicable", "trigger_absent_complete")
    assert (c_empty["status"], c_empty["reason_code"]) == ("not_applicable", "trigger_absent_complete")
    assert "本次材料中未见" in c_empty["findings"]
    assert e_empty is not None and "本次材料中未见" in e_empty["findings"]
    assert dto_empty is not None and "本次材料中未见" in dto_empty["conclusion"]

    # 3. 截断 -> data_gap / source_truncated
    r_trunc, c_trunc, _, _ = await _run_060103(
        rows_by_source={
            ORDER_SOURCE: (),
            "exam_master": ({"exam_id": "E1", "exam_name": "胸部CT"},),
            "exam_item_report": (
                {
                    "document_id": "R1",
                    "exam_id": "E1",
                    "exam_name": "胸部CT",
                    "report_time": "2026-06-02 10:00:00",
                    "exam_impression": "双肺未见明显异常。",
                },
            ),
        },
        truncated_sources=frozenset({"exam_item_report"}),
        with_unknown_coverage=True,
    )
    assert (r_trunc.final_state.value, r_trunc.reason_code) == ("data_gap", "source_truncated")
    assert "读取结果截断" in c_trunc["findings"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("master_mode", "expected_reason"),
    [
        ("table_missing", "source_unavailable"),
        ("empty_unconfirmed", "source_readiness_unproven"),
    ],
)
async def test_06_01_03_single_formal_ct_report_with_missing_or_unconfirmed_master(
    master_mode: str,
    expected_reason: str,
) -> None:
    """1 份正式胸部CT报告 + exam_master 缺失/未确认：直接读出名称与结果，严禁写整次住院所有报告齐全。"""
    ct_report = {
        "document_id": "DOC-CT-1",
        "exam_id": "EX-CT-1",
        "exam_type": "CT",
        "exam_name": "胸部CT",
        "report_time": "2026-06-02 10:30:00",
        "exam_impression": "双肺纹理增多，未见明显实变影。",
    }
    rows: dict[str, Sequence[Mapping[str, Any]]] = {
        ORDER_SOURCE: (),
        "exam_item_report": (ct_report,),
    }
    if master_mode == "empty_unconfirmed":
        rows["exam_master"] = ()
    reduced, canonical, envelope, safe_dto = await _run_060103(
        rows_by_source=rows,
        unavailable_sources=frozenset({"exam_master"}) if master_mode == "table_missing" else frozenset(),
        with_unknown_coverage=True,
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", expected_reason)
    assert (canonical["status"], canonical["reason_code"]) == ("data_gap", expected_reason)
    facts = canonical["customer_display_facts"]
    assert safe_exam_lab_customer_display_facts(rule_id=CT_RULE, raw=facts) == facts
    assert facts["review_scope_complete"] is False
    assert facts["event_results"][0]["event_status"] == "compliant"
    assert facts["event_results"][0]["issue_kind"] == "report_present"
    assert facts["event_results"][0]["event_name"] == "胸部CT"
    assert facts["event_results"][0]["report_result"] == "双肺纹理增多，未见明显实变影。"

    findings = canonical["findings"]
    assert "本次材料中已见 1 份胸部CT正式报告" in findings
    assert "双肺纹理增多，未见明显实变影。" in findings
    assert "无法确认" in findings
    assert "整次住院所有报告齐全" not in findings
    assert "均找到可读取的对应报告" not in findings
    assert envelope is not None and envelope["findings"] == findings
    assert safe_dto is not None and safe_dto["conclusion"] == findings


@pytest.mark.asyncio
@pytest.mark.parametrize("master_mode", ["table_missing", "empty_unconfirmed"])
async def test_06_01_03_lumbar_mri_order_with_only_musculoskeletal_ultrasound_report(
    master_mode: str,
) -> None:
    """重点场景 1：腰椎 MRI 医嘱（裸“执行”）+ 仅肌骨彩超报告，分开展示、不配对、不误判完成。"""
    mri_order = {
        "order_id": "ORD-MRI-1",
        "order_name": "腰椎MRI",
        "order_status": "执行",
        "prescribed_datetime": "2026-06-02 08:30:00",
    }
    us_report = {
        "document_id": "DOC-US-1",
        "exam_id": "EX-US-1",
        "modality": "US",
        "exam_type": "US",
        "exam_name": "肌骨彩超",
        "report_time": "2026-06-02 10:00:00",
        "exam_impression": "右肩关节肌骨超声未见明显撕裂。",
    }
    rows: dict[str, Sequence[Mapping[str, Any]]] = {
        ORDER_SOURCE: (mri_order,),
        "exam_item_report": (us_report,),
    }
    if master_mode == "empty_unconfirmed":
        rows["exam_master"] = ()
    expected_reason = "source_unavailable" if master_mode == "table_missing" else "required_field_missing"

    reduced, canonical, envelope, safe_dto = await _run_060103(
        rows_by_source=rows,
        unavailable_sources=frozenset({"exam_master"}) if master_mode == "table_missing" else frozenset(),
        with_unknown_coverage=True,
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", expected_reason)
    facts = canonical["customer_display_facts"]
    assert safe_exam_lab_customer_display_facts(rule_id=CT_RULE, raw=facts) == facts

    # 1. 目标事件仅保留腰椎MRI，保持裸“执行”未确认，绝不配给肌骨彩超
    assert facts["event_results"][0]["event_status"] == "data_gap"
    assert facts["event_results"][0]["issue_kind"] == "execution_unconfirmed"
    assert facts["event_results"][0]["event_name"] == "腰椎MRI"
    assert facts["event_results"][0]["order_status"] == "执行"

    # 2. 非目标彩超报告保留在白名单 non_target_reports 中
    assert facts["non_target_reports"] == [
        {
            "exam_name": "肌骨彩超",
            "report_status": "formal_report",
            "report_result": "右肩关节肌骨超声未见明显撕裂。",
            "report_time": "2026-06-02 10:00:00",
        }
    ]

    # 3. 医生/管理员文案同时展示两项，写明“本次材料中未见对应的腰椎MRI报告”及“MRI 医嘱未匹配到对应报告”
    findings = canonical["findings"]
    assert "腰椎MRI" in findings
    assert "MRI 医嘱未匹配到对应报告" in findings
    assert "本次材料中未见对应的腰椎MRI报告" in findings
    assert "执行" in findings and "尚不能确认是否已完成检查" in findings
    assert "肌骨彩超" in findings
    assert "右肩关节肌骨超声未见明显撕裂。" in findings
    assert "未与CT/MRI医嘱配对" in findings

    # 4. 证据定位同时包含肌骨彩超报告与腰椎MRI医嘱，保证可点击阅读彩超报告
    evidence_ids = {ev["source_document_id"] for ev in canonical["customer_evidence"]}
    assert "DOC-US-1" in evidence_ids
    assert "ORD-MRI-1" in evidence_ids
    assert envelope is not None and safe_dto is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("master_present", [True, False])
async def test_06_01_03_two_exams_one_formal_one_unmatched(master_present: bool) -> None:
    """2 次检查（1 份正式报告 + 1 项未匹配）：逐项列出名称与结果，汇总核对数、匹配数与未匹配项。"""
    rows: dict[str, Sequence[Mapping[str, Any]]] = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-CT-1",
                "order_name": "胸部CT",
                "order_status": "已完成",
                "performed_datetime": "2026-06-02 09:00:00",
            },
            {
                "order_id": "ORD-MRI-2",
                "order_name": "头颅MRI",
                "order_status": "已完成",
                "performed_datetime": "2026-06-03 09:00:00",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "DOC-CT-1",
                "exam_id": "EX-CT-1",
                "order_id": "ORD-CT-1",
                "exam_type": "CT",
                "exam_name": "胸部CT",
                "report_time": "2026-06-02 11:00:00",
                "exam_impression": "双肺未见明显实变影。",
            },
        ),
    }
    if master_present:
        rows["exam_master"] = (
            {
                "exam_id": "EX-CT-1",
                "order_id": "ORD-CT-1",
                "exam_type": "CT",
                "exam_name": "胸部CT",
                "exam_time": "2026-06-02 09:00:00",
                "exam_result_status": "已完成",
            },
            {
                "exam_id": "EX-MRI-2",
                "order_id": "ORD-MRI-2",
                "exam_type": "MRI",
                "exam_name": "头颅MRI",
                "exam_time": "2026-06-03 09:00:00",
                "exam_result_status": "已完成",
            },
        )
    reduced, canonical, _, _ = await _run_060103(
        rows_by_source=rows,
        unavailable_sources=frozenset() if master_present else frozenset({"exam_master"}),
        with_unknown_coverage=True,
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", "target_report_missing")
    facts = canonical["customer_display_facts"]
    assert facts["event_results"][0]["event_name"] == "胸部CT"
    assert facts["event_results"][0]["report_result"] == "双肺未见明显实变影。"
    assert facts["event_results"][1]["event_name"] == "头颅MRI"
    assert facts["event_results"][1]["issue_kind"] == "report_missing"

    assert "共核对 2 项CT/MRI检查" in canonical["findings"]
    assert "已见 1 份正式报告" in canonical["findings"]
    assert "胸部CT" in canonical["findings"]
    assert "双肺未见明显实变影。" in canonical["findings"]
    assert "1 项未匹配到对应正式报告（头颅MRI）" in canonical["findings"]
    assert "1. 胸部CT：已见正式报告" in canonical["evidence"]
    assert "2. 头颅MRI 未匹配到对应报告" in canonical["evidence"]


@pytest.mark.asyncio
async def test_06_01_03_association_ambiguity_preserves_candidates_and_matched_report() -> None:
    """关联歧义：保留已匹配正式报告结果与候选歧义项目，明确指出需复核项。"""
    rows = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-HEAD-1",
                "order_name": "头颅CT",
                "order_status": "已完成",
                "performed_datetime": "2026-06-02 09:00:00",
            },
            {
                "order_id": "ORD-CHEST-AMB",
                "order_name": "胸部CT",
                "order_status": "已完成",
                "performed_datetime": "2026-06-03 09:00:00",
            },
        ),
        "exam_master": (
            {
                "exam_id": "EX-HEAD-1",
                "order_id": "ORD-HEAD-1",
                "exam_type": "CT",
                "exam_name": "头颅CT",
                "exam_time": "2026-06-02 09:00:00",
                "exam_result_status": "已完成",
            },
            {
                "exam_id": "EX-CHEST-A",
                "order_id": "ORD-CHEST-AMB",
                "exam_type": "CT",
                "exam_name": "胸部CT平扫",
                "exam_time": "2026-06-03 09:00:00",
                "exam_result_status": "已完成",
            },
            {
                "exam_id": "EX-CHEST-B",
                "order_id": "ORD-CHEST-AMB",
                "exam_type": "CT",
                "exam_name": "胸部CT增强",
                "exam_time": "2026-06-03 09:30:00",
                "exam_result_status": "已完成",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "DOC-HEAD-1",
                "exam_id": "EX-HEAD-1",
                "order_id": "ORD-HEAD-1",
                "exam_type": "CT",
                "exam_name": "头颅CT",
                "report_time": "2026-06-02 10:00:00",
                "exam_impression": "未见急性脑出血。",
            },
            {
                "document_id": "DOC-CHEST-A",
                "exam_id": "EX-CHEST-A",
                "order_id": "ORD-CHEST-AMB",
                "exam_type": "CT",
                "exam_name": "胸部CT平扫",
                "report_time": "2026-06-03 10:30:00",
                "exam_impression": "右肺下叶微小结节。",
            },
            {
                "document_id": "DOC-CHEST-B",
                "exam_id": "EX-CHEST-B",
                "order_id": "ORD-CHEST-AMB",
                "exam_type": "CT",
                "exam_name": "胸部CT增强",
                "report_time": "2026-06-03 11:00:00",
                "exam_impression": "增强未见异常强化。",
            },
        ),
    }
    reduced, canonical, _, _ = await _run_060103(
        rows_by_source=rows,
        with_unknown_coverage=True,
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", "association_failed")
    facts = canonical["customer_display_facts"]
    by_name = {ev["event_name"]: ev for ev in facts["event_results"] if "event_name" in ev}
    assert by_name["头颅CT"]["event_status"] == "compliant"
    assert by_name["头颅CT"]["report_result"] == "未见急性脑出血。"
    assert by_name["胸部CT平扫"]["issue_kind"] == "association_unresolved"
    assert by_name["胸部CT平扫"]["report_result"] == "右肺下叶微小结节。"
    assert by_name["胸部CT增强"]["issue_kind"] == "association_unresolved"
    assert by_name["胸部CT增强"]["report_result"] == "增强未见异常强化。"

    assert "未见急性脑出血。" in canonical["findings"]
    assert "存在关联歧义，需复核" in canonical["findings"]
    assert "胸部CT平扫" in canonical["findings"]
    assert "胸部CT增强" in canonical["findings"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    ["matched_with_master", "single_report_master_empty", "single_report_master_missing", "all_empty"],
)
async def test_06_01_03_coverage_metadata_removed_control(scenario: str) -> None:
    """对照组：去掉 automatic_material 覆盖元数据 vs cdm-auto-v1（coverage="unknown"）结果与文案一致。"""
    ct_report = {
        "document_id": "DOC-CT-1",
        "exam_id": "EX-CT-1",
        "order_id": "ORD-CT-1",
        "exam_type": "CT",
        "exam_name": "胸部CT",
        "report_time": "2026-06-02 10:30:00",
        "exam_impression": "双肺未见明显实变影。",
    }
    ct_master = {
        "exam_id": "EX-CT-1",
        "order_id": "ORD-CT-1",
        "exam_type": "CT",
        "exam_name": "胸部CT",
        "exam_time": "2026-06-02 09:00:00",
        "exam_result_status": "已完成",
    }
    ct_order = {
        "order_id": "ORD-CT-1",
        "order_name": "胸部CT",
        "order_status": "已完成",
        "performed_datetime": "2026-06-02 09:00:00",
    }
    if scenario == "matched_with_master":
        rows: dict[str, Sequence[Mapping[str, Any]]] = {
            ORDER_SOURCE: (ct_order,),
            "exam_master": (ct_master,),
            "exam_item_report": (ct_report,),
        }
        unavail: frozenset[str] = frozenset()
    elif scenario == "single_report_master_empty":
        rows = {ORDER_SOURCE: (), "exam_master": (), "exam_item_report": (ct_report,)}
        unavail = frozenset()
    elif scenario == "single_report_master_missing":
        rows = {ORDER_SOURCE: (), "exam_item_report": (ct_report,)}
        unavail = frozenset({"exam_master"})
    else:
        rows = {ORDER_SOURCE: (), "exam_master": (), "exam_item_report": ()}
        unavail = frozenset()

    r_unk, c_unk, e_unk, dto_unk = await _run_060103(
        rows_by_source=rows,
        unavailable_sources=unavail,
        with_unknown_coverage=True,
    )
    r_strip, c_strip, e_strip, dto_strip = await _run_060103(
        rows_by_source=rows,
        unavailable_sources=unavail,
        with_unknown_coverage=False,
    )
    assert (r_unk.final_state, r_unk.reason_code) == (r_strip.final_state, r_strip.reason_code)
    assert c_unk["status"] == c_strip["status"]
    assert c_unk["reason_code"] == c_strip["reason_code"]
    assert c_unk["findings"] == c_strip["findings"]
    assert c_unk["evidence"] == c_strip["evidence"]
    assert c_unk["suggestion"] == c_strip["suggestion"]
    assert c_unk["customer_display_facts"] == c_strip["customer_display_facts"]
    assert e_unk is not None and e_strip is not None
    assert dto_unk is not None and dto_strip is not None
    for key in (
        "status",
        "result_status",
        "reason_code",
        "findings",
        "conclusion",
        "suggestion",
        "customer_display_facts",
        "customer_evidence",
    ):
        assert e_unk.get(key) == e_strip.get(key)
    for key in ("status", "reason_code", "conclusion", "suggestion", "customer_display_facts", "evidence"):
        assert dto_unk.get(key) == dto_strip.get(key)


@pytest.mark.asyncio
async def test_06_01_03_sqlite_capture_path_lumbar_mri_and_ultrasound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 SQLite 取材路径（缺 exam_master 表）：腰椎 MRI 医嘱 + 仅肌骨彩超报告，与剥离元数据对照一致。"""
    from app.services.bundles import assembly as bundle_assembly

    inst, pat, vis = "INST-SQL", "PAT-SQL", "VIS-SQL"
    engine = create_engine("sqlite:///:memory:")

    @sa_event.listens_for(engine, "connect")
    def _do_connect(dbapi_connection, _connection_record):
        dbapi_connection.isolation_level = None

    @sa_event.listens_for(engine, "begin")
    def _do_begin(conn):
        conn.exec_driver_sql("BEGIN")

    try:
        with engine.begin() as conn:
            conn.execute(
                sa_text(
                    """
                    CREATE TABLE inpat_nondrug_order (
                        institute_id TEXT, patient_id TEXT, visit_id TEXT,
                        order_id TEXT, order_name TEXT, order_status TEXT,
                        start_time TEXT, order_time TEXT, prescribed_datetime TEXT
                    )
                    """
                )
            )
            conn.execute(
                sa_text(
                    """
                    INSERT INTO inpat_nondrug_order VALUES (
                        :inst, :pat, :vis, 'ORD-MRI-1', '腰椎MRI', '执行',
                        NULL, '2026-06-02 08:30:00', '2026-06-02 08:30:00'
                    )
                    """
                ),
                {"inst": inst, "pat": pat, "vis": vis},
            )
            conn.execute(
                sa_text(
                    """
                    CREATE TABLE exam_item_report (
                        institute_id TEXT, patient_id TEXT, visit_id TEXT,
                        document_id TEXT, exam_id TEXT, modality TEXT,
                        exam_type TEXT, item_code TEXT, item_name TEXT,
                        exam_name TEXT, exam_item_name TEXT, report_time TEXT,
                        exam_result TEXT, exam_impression TEXT, exam_conclusion TEXT,
                        impression TEXT, conclusion TEXT, description TEXT, record_content TEXT
                    )
                    """
                )
            )
            conn.execute(
                sa_text(
                    """
                    INSERT INTO exam_item_report VALUES (
                        :inst, :pat, :vis, 'DOC-US-1', 'EX-US-1', 'US',
                        'US', 'US01', '肌骨彩超', '肌骨彩超', '肌骨彩超',
                        '2026-06-02 10:00:00', NULL, '右肩关节肌骨超声未见明显撕裂。',
                        NULL, NULL, NULL, '右肩关节肌骨超声表现。', NULL
                    )
                    """
                ),
                {"inst": inst, "pat": pat, "vis": vis},
            )

        inspector = sa_inspect(engine)
        table_columns = {
            t: (tuple(c["name"] for c in inspector.get_columns(t)) if inspector.has_table(t) else ())
            for t in ("inpat_nondrug_order", "exam_master", "exam_item_report")
        }
        monkeypatch.setattr(bundle_assembly, "_source_engine", lambda _schema: engine)
        monkeypatch.setattr(bundle_assembly, "_get_table_columns", lambda _s, t: list(table_columns.get(t, ())))
        monkeypatch.setattr(bundle_assembly, "_default_source_schema", lambda: "main")
        monkeypatch.setattr(bundle_assembly, "_qualified_table", lambda _s, t: bundle_assembly._quote_ident(t))
        monkeypatch.setattr(reader, "_case_source_schema", lambda **_kw: "main")
        monkeypatch.setattr(snapshot_ctx, "source_binding", lambda _identity: "sqlite-capture-binding")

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
                for fn in (reader.read_luxian_0609_exam_lab_order_rows,):
                    try:
                        fn(**args)
                    except (reader.SourceEvidenceUnavailable, reader.SourceEvidenceQueryError):
                        pass
                for key in catalog["snapshot_source_keys"]:
                    try:
                        reader.read_luxian_0609_snapshot_source_rows(source_key=key, **args)
                    except (reader.SourceEvidenceUnavailable, reader.SourceEvidenceQueryError):
                        pass

        captured_with_cov = {k: v for k, v in state.items() if k not in {"engine", "connection"}}
        captured_no_cov = {
            k: v for k, v in captured_with_cov.items() if k != "automatic_material"
        }

        async def _run_captured(frozen_state: Mapping[str, Any]) -> dict[str, Any]:
            with snapshot_ctx.activate(frozen_state):
                session = build_luxian_0609_evidence_read_session(
                    selected_rule_ids=(CT_RULE,),
                    institute_id=inst,
                    patient_id=pat,
                    visit_id=vis,
                    source_schema="main",
                    created_at="2026-06-05T12:00:00+08:00",
                )
                wrapper_rules = [{"rule_id": CT_RULE, "rule_code": CT_RULE, "name": CT_RULE}]
                execution = await execute_luxian_0609_native_exam_lab_rules(
                    rule_ids=(CT_RULE,),
                    decision_rule_ids=(CT_RULE,),
                    wrapper_rules=wrapper_rules,
                    evidence_payload={},
                    llm_client=_ForbiddenLlmClient(),
                    evidence_snapshot=session.snapshot,
                    evidence_materials=session.materials,
                )
                reduced = bind_and_reduce_luxian_0609_rule_decisions(
                    decisions=execution.decisions,
                    expected_rule_ids=(CT_RULE,),
                    snapshot=session.snapshot,
                    evidence_materials=session.materials,
                )
                canonical = aggregate_luxian_0609_results(
                    wrapper_rules=wrapper_rules,
                    execution_results=list(execution.results),
                    reduced_decisions=reduced,
                    delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
                    customer_display_facts=execution.customer_display_facts,
                    audit_context={
                        "visit_id": vis,
                        "model_name": "",
                        "evidence_snapshot": session.snapshot,
                        "evidence_materials": session.materials,
                    },
                )[0]
            assert luxian_0609_customer_result_contract_holds(canonical)
            _assert_customer_copy_clean(canonical)
            return canonical

        res_cov = await _run_captured(captured_with_cov)
        res_no_cov = await _run_captured(captured_no_cov)
        assert res_cov["status"] == res_no_cov["status"] == "data_gap"
        assert res_cov["reason_code"] == res_no_cov["reason_code"] == "source_unavailable"
        assert res_cov["findings"] == res_no_cov["findings"]
        assert res_cov["customer_display_facts"] == res_no_cov["customer_display_facts"]
        assert "肌骨彩超" in res_cov["findings"]
        assert "本次材料中未见对应的腰椎MRI报告" in res_cov["findings"]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_06_01_03_flags_ct_mri_wrong_modality_conflict_and_keeps_composite_controls() -> None:
    """P1 #4: 同 exam_id 下 CT 与 MRI 冲突必须报关联歧义并保留报告摘要，同时不误伤 PET-CT/CTA/MRA/MRCP。"""
    # 1. 反例：同一 exam_id 下 MRI 医嘱/主记录与 CT 报告冲突
    _, canonical, _, _ = await _run_060103(
        rows_by_source={
            ORDER_SOURCE: (
                {
                    "order_id": "ORD-MOD-1",
                    "order_name": "腰椎MRI平扫",
                    "order_status": "已执行",
                },
            ),
            "exam_master": (
                {
                    "exam_id": "EX-MOD-1",
                    "order_id": "ORD-MOD-1",
                    "exam_name": "腰椎MRI平扫",
                    "modality": "MR",
                    "exam_time": "2026-06-03 08:30:00",
                },
            ),
            "exam_item_report": (
                {
                    "document_id": "RPT-MOD-1",
                    "exam_id": "EX-MOD-1",
                    "exam_name": "腰椎CT平扫",
                    "modality": "CT",
                    "report_time": "2026-06-03 10:00:00",
                    "exam_impression": "腰4-5椎间盘轻度膨出。",
                },
            ),
        },
    )
    assert (canonical["status"], canonical["reason_code"]) == ("data_gap", "association_failed")
    facts = canonical["customer_display_facts"]
    assert facts["event_results"][0]["issue_kind"] == "association_unresolved"
    assert facts["event_results"][0]["report_result"] == "腰4-5椎间盘轻度膨出。"
    assert "存在关联歧义" in canonical["findings"]
    assert "腰4-5椎间盘轻度膨出。" in canonical["evidence"]

    # 2. 同字段混合 CT/MRI 与 performed_dept 回退冲突也必须识别
    for conflict_row in (
        {"exam_id": "EX-MIX", "exam_name": "头颅CT/MRI平扫", "report_time": "2026-06-03 10:00:00", "exam_impression": "未见出血。"},
        {"exam_id": "EX-DEPT", "performed_dept": "MR检查室", "report_time": "2026-06-03 10:00:00", "exam_impression": "占位待排。"},
    ):
        master_rows = (
            [{"exam_id": "EX-DEPT", "exam_name": "胸部CT平扫", "exam_time": "2026-06-03 08:00:00"}]
            if conflict_row["exam_id"] == "EX-DEPT"
            else [{"exam_id": "EX-MIX", "exam_name": "头颅CT平扫", "exam_time": "2026-06-03 08:00:00"}]
        )
        _, c_mix, _, _ = await _run_060103(
            rows_by_source={
                ORDER_SOURCE: (),
                "exam_master": tuple(master_rows),
                "exam_item_report": ({**conflict_row, "document_id": f"DOC-{conflict_row['exam_id']}"},),
            },
        )
        assert (c_mix["status"], c_mix["reason_code"]) == ("data_gap", "association_failed")

    # 3. 正对照：PET-CT、CTA、MRA、MRCP 复合词与纯子串词不得误判模态冲突
    for exam_id, order_name, master_mod, report_name in (
        ("EX-PETCT", "全身PET-CT检查", "CT", "全身PET-CT"),
        ("EX-CTA", "冠脉CTA", "CT", "冠脉CT血管成像"),
        ("EX-MRA", "头颅MRA", "MR", "头颅磁共振血管成像"),
        ("EX-MRCP", "MRCP检查", "MR", "磁共振胰胆管成像"),
    ):
        _, c_ok, _, _ = await _run_060103(
            rows_by_source={
                ORDER_SOURCE: ({"order_id": f"O-{exam_id}", "order_name": order_name, "order_status": "已执行"},),
                "exam_master": ({"exam_id": exam_id, "order_id": f"O-{exam_id}", "exam_name": report_name, "modality": master_mod, "exam_time": "2026-06-03 08:00:00"},),
                "exam_item_report": ({"document_id": f"R-{exam_id}", "exam_id": exam_id, "exam_name": report_name, "modality": master_mod, "report_time": "2026-06-03 09:00:00", "exam_impression": "未见明显异常。"},),
            },
        )
        assert (c_ok["status"], c_ok["reason_code"]) == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
async def test_06_01_03_excludes_voided_reports_with_document_status() -> None:
    """P1 #5: exam_item_report 必须投影 document_status，作废报告不得视为有效正式报告。"""
    from app.services.luxian_0609 import source_evidence_reader as reader

    projected = reader._NATIVE_SOURCE_FIELDS["exam_item_report"]
    for col in ("document_status", "report_status", "exam_result_status", "findings"):
        assert col in projected

    # 1. 已执行检查仅有 document_status='作废' 报告 -> 判缺报告，绝不判合规
    _, c_void, _, _ = await _run_060103(
        rows_by_source={
            ORDER_SOURCE: ({"order_id": "O-VOID-1", "order_name": "胸部CT平扫", "order_status": "已执行"},),
            "exam_master": ({"exam_id": "EX-VOID-1", "order_id": "O-VOID-1", "exam_name": "胸部CT平扫", "exam_time": "2026-06-03 09:00:00"},),
            "exam_item_report": (
                {
                    "document_id": "R-VOID-1",
                    "exam_id": "EX-VOID-1",
                    "exam_name": "胸部CT平扫",
                    "document_status": "作废",
                    "report_time": "2026-06-03 09:30:00",
                    "exam_impression": "误发内容应被忽略。",
                },
            ),
        },
    )
    assert (c_void["status"], c_void["reason_code"]) == ("data_gap", "target_report_missing")
    assert c_void["customer_display_facts"]["event_results"][0]["issue_kind"] == "report_missing"
    assert "误发内容应被忽略" not in c_void["findings"]

    # 2. 同 exam_id 既有作废报告又有新正式报告，及作废的非目标彩超报告均正确过滤
    _, c_reissued, _, _ = await _run_060103(
        rows_by_source={
            ORDER_SOURCE: ({"order_id": "O-RE-1", "order_name": "胸部CT平扫", "order_status": "已执行"},),
            "exam_master": ({"exam_id": "EX-RE-1", "order_id": "O-RE-1", "exam_name": "胸部CT平扫", "exam_time": "2026-06-03 09:00:00"},),
            "exam_item_report": (
                {
                    "document_id": "R-RE-VOID",
                    "exam_id": "EX-RE-1",
                    "exam_name": "胸部CT平扫",
                    "document_status": "作废",
                    "report_time": "2026-06-03 09:30:00",
                    "exam_impression": "作废误发结论。",
                },
                {
                    "document_id": "R-RE-OK",
                    "exam_id": "EX-RE-1",
                    "exam_name": "胸部CT平扫",
                    "document_status": "正常",
                    "report_time": "2026-06-03 10:00:00",
                    "exam_impression": "双肺未见明显实变。",
                },
                {
                    "document_id": "R-US-VOID",
                    "exam_id": "EX-US-VOID",
                    "exam_name": "肌骨彩超",
                    "document_status": "作废",
                    "report_time": "2026-06-03 10:15:00",
                    "exam_impression": "作废彩超内容。",
                },
            ),
        },
    )
    assert (c_reissued["status"], c_reissued["reason_code"]) == ("compliant", "requirement_satisfied")
    assert c_reissued["customer_display_facts"]["event_results"][0]["report_result"] == "双肺未见明显实变。"
    assert "non_target_reports" not in c_reissued["customer_display_facts"]
    assert "作废误发结论" not in c_reissued["findings"]


@pytest.mark.asyncio
async def test_06_01_03_accepts_findings_only_formal_report_and_sqlite_projection(monkeypatch) -> None:
    """#8: 仅有 findings（检查所见）且含 document_status 的正式报告视为有效正文并可经 SQLite 投影抽取。"""
    from sqlalchemy import create_engine, text
    from app.services.luxian_0609 import source_evidence_reader as reader
    bundle_assembly = reader.bundle_assembly

    _, c_mem, _, _ = await _run_060103(
        rows_by_source={
            ORDER_SOURCE: ({"order_id": "O-FND-1", "order_name": "胸部CT平扫", "order_status": "已执行"},),
            "exam_master": ({"exam_id": "EX-FND-1", "order_id": "O-FND-1", "exam_name": "胸部CT平扫", "exam_time": "2026-06-03 09:00:00"},),
            "exam_item_report": (
                {
                    "document_id": "R-FND-1",
                    "exam_id": "EX-FND-1",
                    "exam_name": "胸部CT平扫",
                    "exam_result_status": "已报告",
                    "findings": "双肺纹理清晰，未见实变影。",
                },
            ),
        },
    )
    assert (c_mem["status"], c_mem["reason_code"]) == ("compliant", "requirement_satisfied")
    assert c_mem["customer_display_facts"]["event_results"][0]["report_result"] == "双肺纹理清晰，未见实变影。"
    assert "双肺纹理清晰，未见实变影。" in c_mem["findings"]

    # 验证 SQLite 真实投影列包含 findings 与 document_status
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE exam_item_report ("
                "institute_id TEXT, patient_id TEXT, visit_id TEXT, "
                "document_id TEXT, exam_id TEXT, exam_name TEXT, "
                "report_time TEXT, findings TEXT, document_status TEXT, exam_result_status TEXT)"
            ))
            conn.execute(text(
                "INSERT INTO exam_item_report VALUES "
                "('I1', 'P1', 'V1', 'R1', 'EX1', '胸部CT', '2026-06-03 10:00:00', '右肺上叶见微小结节。', '正常', '已报告'),"
                "('I1', 'P1', 'V1', 'R2', 'EX2', '头颅CT', '2026-06-03 11:00:00', '作废误传。', '作废', '已报告')"
            ))
        monkeypatch.setattr(bundle_assembly, "engine", engine)
        monkeypatch.setattr(bundle_assembly, "_default_source_schema", lambda: "main")
        monkeypatch.setattr(
            bundle_assembly,
            "_get_table_columns",
            lambda _schema, table: (
                ["institute_id", "patient_id", "visit_id", "document_id", "exam_id", "exam_name", "report_time", "findings", "document_status", "exam_result_status"]
                if table == "exam_item_report" else []
            ),
        )
        res = reader.read_luxian_0609_snapshot_source_rows(
            source_key="exam_item_report",
            institute_id="I1",
            patient_id="P1",
            visit_id="V1",
            source_schema="main",
        )
        by_doc = {row["document_id"]: row for row in res.rows}
        assert by_doc["R1"]["findings"] == "右肺上叶见微小结节。"
        assert by_doc["R1"]["document_status"] == "正常"
        assert by_doc["R1"]["exam_result_status"] == "已报告"
        assert "R2" not in by_doc
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_06_01_03_master_query_error_preserves_read_reports_and_display_facts() -> None:
    """#7: exam_master 查询失败时保留已读到的 CT/MRI 正式报告与非目标报告展示事实及引用。"""
    from app.services.luxian_0609.canonical_result_finalizer import (
        validate_luxian_0609_published_customer_display_facts,
    )
    from app.services.luxian_0609.exam_lab_result_mapping import (
        exam_lab_customer_fact_status_is_valid,
    )
    from app.services.qc_workspace.canonical_result_store import (
        envelope_item_from_rule_result,
    )

    reduced, canonical, _, _ = await _run_060103(
        rows_by_source={
            ORDER_SOURCE: (),
            "exam_master": (),
            "exam_item_report": (
                {
                    "document_id": "RPT-CT-KEEP",
                    "exam_id": "EX-CT-KEEP",
                    "exam_name": "胸部CT平扫",
                    "report_time": "2026-06-03 10:15:00",
                    "exam_impression": "右下肺微小结节，建议随访。",
                },
                {
                    "document_id": "RPT-US-KEEP",
                    "exam_id": "EX-US-KEEP",
                    "exam_name": "肌骨彩超",
                    "report_time": "2026-06-03 10:30:00",
                    "exam_impression": "右肩袖未见明显撕裂。",
                },
            ),
        },
        error_sources=frozenset({"exam_master"}),
        with_unknown_coverage=True,
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("technical_error", "source_query_error")
    assert (canonical["status"], canonical["reason_code"]) == ("technical_error", "source_query_error")
    facts = canonical.get("customer_display_facts")
    assert isinstance(facts, dict)
    assert facts["review_scope_complete"] is False
    assert facts["scope_gap_kind"] == "exam_master_query_error"
    ct_item = next(it for it in facts["event_results"] if it.get("issue_kind") == "report_present")
    assert ct_item["event_name"] == "胸部CT平扫"
    assert ct_item["report_result"] == "右下肺微小结节，建议随访。"
    assert ct_item["report_time"] == "2026-06-03 10:15:00"
    assert facts["non_target_reports"][0]["exam_name"] == "肌骨彩超"
    assert canonical.get("customer_evidence")
    assert exam_lab_customer_fact_status_is_valid(
        rule_id=CT_RULE, status="technical_error", safe_facts=facts,
    )
    assert not exam_lab_customer_fact_status_is_valid(
        rule_id=CT_RULE,
        status="technical_error",
        safe_facts={**facts, "scope_gap_kind": "exam_master_missing"},
    )
    envelope = envelope_item_from_rule_result(canonical, hmac_key="test-hmac-key")
    assert envelope["customer_display_facts"] == facts
    assert validate_luxian_0609_published_customer_display_facts(
        rule_id=CT_RULE,
        raw=envelope["customer_display_facts"],
        status="technical_error",
        reason_code="source_query_error",
    ) == facts


@pytest.mark.asyncio
@pytest.mark.parametrize("status_field", ["document_status", "record_status", "report_status", "exam_result_status"])
async def test_06_01_03_b05_b06_b07_pending_status_fields_block_formal_compliance(status_field: str) -> None:
    """B05/B06/B07: 四个状态字段之一为待审核时统一阻止判合规，单变量改已审核才通过。"""
    base_rows = {
        ORDER_SOURCE: ({"order_id": "O-PEND-1", "order_name": "胸部CT平扫", "order_status": "已执行"},),
        "exam_master": ({"exam_id": "EX-PEND-1", "order_id": "O-PEND-1", "exam_name": "胸部CT平扫", "exam_time": "2026-06-03 09:00:00"},),
        "exam_item_report": (
            {
                "document_id": "R-PEND-1",
                "exam_id": "EX-PEND-1",
                "exam_name": "胸部CT平扫",
                "report_time": "2026-06-03 10:00:00",
                status_field: "待审核",
                "exam_impression": "双肺未见明显异常。",
            },
        ),
    }
    _, c_pending, _, _ = await _run_060103(rows_by_source=base_rows)
    assert (c_pending["status"], c_pending["reason_code"]) == ("data_gap", "target_report_missing")
    assert c_pending["customer_display_facts"]["event_results"][0]["issue_kind"] == "report_content_unavailable"

    ok_rows = {
        **base_rows,
        "exam_item_report": ({**base_rows["exam_item_report"][0], status_field: "已审核"},),
    }
    _, c_ok, _, _ = await _run_060103(rows_by_source=ok_rows)
    assert (c_ok["status"], c_ok["reason_code"]) == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_field", "void_value"), [("document_status", "作废"), ("record_status", "作废"), ("document_status", "撤销")])
async def test_06_01_03_b08_voided_mri_does_not_pollute_valid_ct_same_exam_id(
    status_field: str, void_value: str,
) -> None:
    """B08: 同 exam_id 下有效胸部CT报告 + 作废/撤销腰椎MRI行不被污染；改正常则立即冲突。"""
    ct_plus_void_mri = {
        ORDER_SOURCE: ({"order_id": "O-B08-1", "order_name": "胸部CT平扫", "order_status": "已执行"},),
        "exam_master": ({"exam_id": "EX-B08", "order_id": "O-B08-1", "exam_name": "胸部CT平扫", "modality": "CT", "exam_time": "2026-06-03 09:00:00"},),
        "exam_item_report": (
            {
                "document_id": "R-B08-CT",
                "exam_id": "EX-B08",
                "exam_name": "胸部CT平扫",
                "modality": "CT",
                "document_status": "正常",
                "report_time": "2026-06-03 10:00:00",
                "exam_impression": "双肺未见明显实变影。",
            },
            {
                "document_id": "R-B08-VOID-MRI",
                "exam_id": "EX-B08",
                "exam_name": "腰椎MRI平扫",
                "modality": "MR",
                status_field: void_value,
                "report_time": "2026-06-03 09:30:00",
                "exam_impression": "作废误传MRI内容。",
            },
        ),
    }
    _, c_clean, _, _ = await _run_060103(rows_by_source=ct_plus_void_mri)
    assert (c_clean["status"], c_clean["reason_code"]) == ("compliant", "requirement_satisfied")
    assert c_clean["customer_display_facts"]["event_results"][0]["event_name"] == "胸部CT平扫"
    assert c_clean["customer_display_facts"]["event_results"][0]["report_result"] == "双肺未见明显实变影。"
    assert "作废误传MRI内容" not in c_clean["findings"]

    # 单变量反对照：同键作废 MRI 改为正常即触发关联冲突
    ct_plus_active_mri = {
        **ct_plus_void_mri,
        "exam_item_report": (
            ct_plus_void_mri["exam_item_report"][0],
            {**ct_plus_void_mri["exam_item_report"][1], status_field: "正常"},
        ),
    }
    _, c_conflict, _, _ = await _run_060103(rows_by_source=ct_plus_active_mri)
    assert (c_conflict["status"], c_conflict["reason_code"]) == ("data_gap", "association_failed")


@pytest.mark.asyncio
async def test_06_01_03_b09_b10_findings_and_exam_findings_equivalence_and_reader_projection(monkeypatch) -> None:
    """B09/B10: findings 与 exam_findings 均视为有效正文且抽取结果一致；reader 投影包含 exam_findings 与 record_status。"""
    from sqlalchemy import create_engine, text
    from app.services.luxian_0609 import source_evidence_reader as reader

    bundle_assembly = reader.bundle_assembly
    assert "exam_findings" in reader._NATIVE_SOURCE_FIELDS["exam_item_report"]
    assert "record_status" in reader._NATIVE_SOURCE_FIELDS["exam_item_report"]
    assert "record_status" in reader._NATIVE_SOURCE_FIELDS["exam_master"]

    outputs = []
    for body_field in ("findings", "exam_findings"):
        _, canonical, _, _ = await _run_060103(
            rows_by_source={
                ORDER_SOURCE: ({"order_id": f"O-{body_field}", "order_name": "胸部CT平扫", "order_status": "已执行"},),
                "exam_master": ({"exam_id": f"EX-{body_field}", "order_id": f"O-{body_field}", "exam_name": "胸部CT平扫", "exam_time": "2026-06-03 09:00:00"},),
                "exam_item_report": (
                    {
                        "document_id": f"R-{body_field}",
                        "exam_id": f"EX-{body_field}",
                        "exam_name": "胸部CT平扫",
                        "record_status": "已审核",
                        body_field: "右肺下叶见条索影。",
                    },
                ),
            },
        )
        assert (canonical["status"], canonical["reason_code"]) == ("compliant", "requirement_satisfied")
        assert canonical["customer_display_facts"]["event_results"][0]["report_result"] == "右肺下叶见条索影。"
        outputs.append((canonical["status"], canonical["reason_code"], canonical["findings"]))
    assert outputs[0] == outputs[1]

    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE exam_item_report ("
                "institute_id TEXT, patient_id TEXT, visit_id TEXT, "
                "document_id TEXT, exam_id TEXT, exam_name TEXT, "
                "report_time TEXT, exam_findings TEXT, record_status TEXT)"
            ))
            conn.execute(text(
                "INSERT INTO exam_item_report VALUES "
                "('I1', 'P1', 'V1', 'R1', 'EX1', '胸部CT', '2026-06-03 10:00:00', '双肺见斑片影。', '已审核')"
            ))
        monkeypatch.setattr(bundle_assembly, "engine", engine)
        monkeypatch.setattr(bundle_assembly, "_default_source_schema", lambda: "main")
        monkeypatch.setattr(
            bundle_assembly,
            "_get_table_columns",
            lambda _schema, table: (
                ["institute_id", "patient_id", "visit_id", "document_id", "exam_id", "exam_name", "report_time", "exam_findings", "record_status"]
                if table == "exam_item_report" else []
            ),
        )
        res = reader.read_luxian_0609_snapshot_source_rows(
            source_key="exam_item_report",
            institute_id="I1",
            patient_id="P1",
            visit_id="V1",
            source_schema="main",
        )
        assert res.rows[0]["exam_findings"] == "双肺见斑片影。"
        assert res.rows[0]["record_status"] == "已审核"
    finally:
        engine.dispose()


@pytest.mark.usefixtures("workspace_tables_without_database")
@pytest.mark.asyncio
async def test_06_01_03_c07_batch_job_failure_persistence_and_readback_preserves_ct_report(
    monkeypatch, tmp_path,
) -> None:
    """C07: LX0609-06-01-03 + technical_error(exam_master 读取失败) 经真实批任务保存与读回仍保留已读到 CT 报告。"""
    import json
    from datetime import datetime, timezone
    import sqlalchemy as sa
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.services import custom_qc_workspace_service as workspace
    from app.services.case_identity import CaseRef
    from app.services.qc_workspace.canonical_result_store import keyed_ref
    from app.services.qc_workspace.execution_failure import _build_luxian_execution_failure_record

    _, canonical_err, _, _ = await _run_060103(
        rows_by_source={
            ORDER_SOURCE: (),
            "exam_master": (),
            "exam_item_report": (
                {
                    "document_id": "RPT-C07-CT",
                    "exam_id": "EX-C07-CT",
                    "exam_name": "胸部CT平扫",
                    "report_time": "2026-06-03 10:15:00",
                    "exam_impression": "右下肺微小结节，建议随访。",
                },
            ),
        },
        error_sources=frozenset({"exam_master"}),
        with_unknown_coverage=True,
    )
    assert "本次材料中已见 1 份胸部CT平扫正式报告" in canonical_err["findings"]
    assert "检查执行清单（exam_master）本次读取失败" in canonical_err["findings"]

    ref = CaseRef("INST-C07", "PAT-C07", "VIS-C07")
    failure_row = _build_luxian_execution_failure_record(
        rule_job_id="job-c07",
        rule_id=CT_RULE,
        rule_code=CT_RULE,
        rule_name="CT/MRI 报告完整性",
        record_id=ref.visit_id,
        record_key=ref.as_key(),
        institute_id=ref.institute_id,
        patient_id=ref.patient_id,
        visit_id=ref.visit_id,
        raw_status=canonical_err["status"],
        eval_item=canonical_err,
        metadata={},
    )
    assert failure_row["customer_display_facts"] == canonical_err["customer_display_facts"]
    assert failure_row["findings"] == canonical_err["findings"]

    # 其他规则（非 06-01-03）不得透传原始 findings 或展示事实
    other_failure = _build_luxian_execution_failure_record(
        rule_job_id="job-c07",
        rule_id="LX0609-06-01-01",
        rule_code="LX0609-06-01-01",
        rule_name="CT医嘱病程一致",
        record_id=ref.visit_id,
        record_key=ref.as_key(),
        institute_id=ref.institute_id,
        patient_id=ref.patient_id,
        visit_id=ref.visit_id,
        raw_status="technical_error",
        eval_item={"status": "technical_error", "reason_code": "model_timeout", "findings": "SECRET_RAW_TRACE", "customer_display_facts": {"raw": "secret"}},
        metadata={},
    )
    assert "findings" not in other_failure
    assert "customer_display_facts" not in other_failure

    service = workspace.CustomQCWorkspaceService()
    metadata = sa.MetaData()
    batch_table = service._batch_job_table.to_metadata(metadata, schema=None)
    envelope_table = service._record_result_envelope_table.to_metadata(metadata, schema=None)
    engine = create_engine(f"sqlite:///{tmp_path / 'c07_partial_readback.db'}")
    try:
        metadata.create_all(engine)
        factory = sessionmaker(bind=engine)
        service._batch_job_table = batch_table
        service._record_result_envelope_table = envelope_table
        monkeypatch.setattr(workspace, "_session", factory)

        other_rule = "LX0609-06-03-02"
        record_ref = keyed_ref("rec", ref.as_key(), hmac_key="test-c07-hmac")
        compliant_item = {
            **ref.as_dict(),
            "record_id": ref.visit_id,
            "record_ref": record_ref,
            "rule_id": other_rule,
            "rule_code": other_rule,
            "rule_name": "微生物培养报告完整性",
            "rule_version": "2026-06-09",
            "schema_version": "lx0609-customer-result-v2",
            "status": "not_applicable",
            "result_status": "not_applicable",
            "display_status": "not_applicable",
            "is_compliant": None,
            "reason_code": "trigger_absent_complete",
            "findings": "本次材料中未见微生物培养检查记录。",
            "conclusion": "本次材料中未见微生物培养检查记录。",
            "suggestion": "",
            "customer_display_facts": {
                "verification_kind": "handbook_exam_lab_review",
                "subject": "microbiology_culture",
                "requirement": "report_completeness",
                "checked_sources": ["exam_lab_order", "labtest_master", "exam_lab_report"],
                "event_count": 0,
                "event_results": [],
                "review_scope_complete": True,
            },
        }
        now = datetime(2026, 6, 5, 12, 0, tzinfo=timezone.utc)
        filters = {
            "rule_set_key": "luxian_0609_qc_v1",
            "rule_set_version": "2026-06-09",
            "rule_ids": [CT_RULE, other_rule],
            "selected_rule_ids": [CT_RULE, other_rule],
            "customer_rule_ids": [CT_RULE, other_rule],
            "execution_rule_ids": [CT_RULE, other_rule],
            "record_refs": [ref.as_dict()],
        }
        with engine.begin() as conn:
            conn.execute(
                batch_table.insert().values(
                    id="job-c07",
                    draft_id="sichuan-rule-library",
                    created_by="admin-c07",
                    status="queued",
                    rule_code="LX0609",
                    rule_name="双试点隔离任务",
                    scope="final",
                    total_records=1,
                    filters_json=json.dumps(filters, ensure_ascii=False),
                    created_at=now,
                    updated_at=now,
                )
            )
        claim = service.mark_batch_job_running(job_id="job-c07")
        summary = {
            "execution_status": "partial_failed",
            "total_records": 1,
            "success_count": 0,
            "failed_count": 1,
            "issue_records": 0,
            "compliant_records": 0,
            "completed_rule_count": 1,
            "failed_rule_count": 1,
            "failed_rule_ids": [CT_RULE],
            "rule_results": [
                {"rule_code": other_rule, "items": [compliant_item]},
                {"rule_code": CT_RULE, "items": []},
            ],
        }
        assert service.complete_batch_job(
            job_id="job-c07",
            attempt_filters_json=claim,
            summary=summary,
            items=[compliant_item],
            failed_records=[failure_row],
        )

        # 1. 管理员读回批任务明细与单病历失败详情均保留 CT 报告 findings 与 customer_display_facts
        stored_job = service.get_batch_job(job_id="job-c07")
        assert stored_job is not None
        safe_job = workspace.project_customer_safe_batch_job(stored_job, hmac_key="test-c07-hmac")
        assert len(safe_job["failed_records"]) == 1
        assert safe_job["failed_records"][0]["rule_id"] == CT_RULE
        assert "本次材料中已见 1 份胸部CT平扫正式报告" in safe_job["failed_records"][0]["findings"]
        assert safe_job["failed_records"][0]["customer_display_facts"]["scope_gap_kind"] == "exam_master_query_error"

        record_result = service.get_batch_job_luxian_0609_record_result(
            job=stored_job,
            ref=ref,
            projection_key="test-c07-hmac",
            session_factory=factory,
        )
        assert record_result["execution_status"] == "partial_failed"
        assert len(record_result["failed_rules"]) == 1
        failed_entry = record_result["failed_rules"][0]
        assert failed_entry["rule_id"] == CT_RULE
        assert failed_entry["reason_code"] == "source_query_error"
        assert failed_entry["error_category"] == "material"
        assert failed_entry["retryable"] is False
        assert failed_entry["error"] == "数据源读取失败，请排查数据源查询状态后重试。"
        assert "本次材料中已见 1 份胸部CT平扫正式报告" in failed_entry["findings"]
        assert "检查执行清单（exam_master）本次读取失败" in failed_entry["findings"]
        assert failed_entry["customer_display_facts"]["scope_gap_kind"] == "exam_master_query_error"
        assert failed_entry["customer_display_facts"]["event_results"][0]["report_result"] == "右下肺微小结节，建议随访。"
    finally:
        engine.dispose()
