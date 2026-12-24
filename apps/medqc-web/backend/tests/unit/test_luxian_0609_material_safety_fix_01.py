"""MEDQC-MATERIAL-SAFETY-FIX-01 三项确定性安全保护永久回归测试（纯合成数据，零 PHI）。

覆盖：
- A组（068 时间及审批保护，LX0609-08-02-02）：17 场景，全链路经正式执行器 + 绑定 + Finalizer；
- B组（来源健康状态白名单）：12 场景，覆盖 describe_source / assess_source_scope_health 及 08-01-02 / 08-02-02 / guard 正式链路；
- C组（肿瘤性质不确定及证据冲突保护，LX0609-08-01-04）：16 场景，全链路经正式执行器 + 绑定 + Finalizer。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import case_material_snapshot
from app.services.automatic_material_scope import (
    assess_source_scope_health,
    describe_source,
    source_scope_can_judge_absence_defect,
    source_scope_coverage_sufficient,
    source_scope_query_healthy,
    source_scope_query_readable_or_unconfirmed_empty,
)
from app.services.luxian_0609 import native_tumor_pathology_execution as tumor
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
from app.services.luxian_0609.executor_registry import (
    resolve_legacy_executor_material_source_keys,
)
from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    PASSAGE_SCHEMA_VERSION as DISCHARGE_APPROVAL_SCHEMA_VERSION,
)
from app.services.luxian_0609.extended_document.discharge_medication_extraction import (
    SCHEMA_VERSION as DISCHARGE_MED_SCHEMA_VERSION,
)
from app.services.luxian_0609.extended_document.shared import (
    expected_068_window_dates,
    has_substantive_course_body_068,
    resolve_predischarge_course_business_time_068,
    resolve_senior_round_event_time_strict,
)
from app.services.luxian_0609.malignancy_fact import (
    SCHEMA_VERSION as MALIGNANCY_SCHEMA_VERSION,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.oncology_plan_facts import (
    INDEXED_VERSION as ONCOLOGY_PLAN_SCHEMA_VERSION,
)
from app.services.material_review import (
    material_review,
    predischarge_approval_candidates_read,
)

CREATED_AT = "2026-07-05T09:00:00+08:00"
CONFLICT_SCHEMA = tumor._NARRATIVE_MALIGNANCY_CONFLICT_SCHEMA


class _Rule068ScriptedLLM:
    """按输入文书原文受控返回 068 审批抽取结果，绝不触发外网模型调用。"""

    def __init__(self, resolver):
        self._resolver = resolver
        self.calls: list[str] = []

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(prompt)
        payload = json.loads(prompt[prompt.index("[{") : prompt.rindex("}]") + 2])
        items = [self._resolver(doc) for doc in payload]
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "schema_version": DISCHARGE_APPROVAL_SCHEMA_VERSION,
                                "items": items,
                            },
                            ensure_ascii=False,
                        )
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 48, "total_tokens": 168},
            "_api_time": 0.01,
        }


def _default_068_resolver(doc: Mapping[str, Any]) -> dict[str, Any]:
    passages = doc.get("passages") or []
    full_text = " ".join(p.get("text", "") for p in passages)
    first_id = passages[0]["id"] if passages else ""
    if "自动出院" in full_text and "撤回" in full_text:
        return {
            "local_doc_id": doc["local_doc_id"],
            "opinion": "denied",
            "passage_id": first_id,
            "role": "senior",
            "discharge_context": "automatic",
            "automatic_discharge_event_id": "auto-evt-1",
            "automatic_discharge_event_status": "revoked",
            "automatic_discharge_evidence": {
                "senior_consulted_passage_id": "",
                "risk_informed_or_dissuaded_passage_id": "",
                "form_signed_passage_id": "",
            },
        }
    if "自动出院" in full_text and "签字" in full_text:
        p1 = passages[0]["id"]
        p2 = passages[1]["id"] if len(passages) > 1 else p1
        p3 = passages[2]["id"] if len(passages) > 2 else p2
        return {
            "local_doc_id": doc["local_doc_id"],
            "opinion": "automatic_discharge",
            "passage_id": p1,
            "role": "senior",
            "discharge_context": "automatic",
            "automatic_discharge_event_id": "auto-evt-1",
            "automatic_discharge_event_status": "active",
            "automatic_discharge_evidence": {
                "senior_consulted_passage_id": p1,
                "risk_informed_or_dissuaded_passage_id": p2,
                "form_signed_passage_id": p3,
            },
        }
    if "同意" in full_text and ("主任" in full_text or "上级" in full_text):
        return {
            "local_doc_id": doc["local_doc_id"],
            "opinion": "approved",
            "passage_id": first_id,
            "role": "senior",
        }
    return {
        "local_doc_id": doc["local_doc_id"],
        "opinion": "not_found",
        "passage_id": "",
        "role": "unknown",
    }


async def _run_068_formal(
    *,
    discharge_time: str = "2026-07-03 10:00:00",
    daily_rows: Sequence[Mapping[str, Any]] = (),
    senior_rows: Sequence[Mapping[str, Any]] = (),
    scopes: Mapping[str, Mapping[str, Any]] | None = None,
    publication_state: str = "metadata_unavailable",
    llm_client: Any = None,
) -> tuple[dict[str, Any], Any, Any]:
    rows_by_source: dict[str, tuple[Mapping[str, Any], ...]] = {
        "inpat_registration": (
            {"patient_status": "出院", "discharge_datetime": discharge_time},
        ),
        "discharge_record": (
            {
                "document_id": "DIS-01",
                "discharge_datetime": discharge_time,
                "record_content": "出院记录正文：患者病情好转出院。",
            },
        ),
        "death_record": (),
        "daily_course_record": tuple(daily_rows),
        "senior_course_record": tuple(senior_rows),
    }
    if scopes is None:
        auto_sources = {
            k: describe_source(
                {c for r in v for c in r},
                v,
            )
            for k, v in rows_by_source.items()
        }
    else:
        auto_sources = dict(scopes)

    snapshot_state = {
        "identity": ["SYN-INST", "SYN-PAT", "SYN-VIS"],
        "binding": "cdm-auto-v1:safety-fix-01",
        "tables": {k: list(v) for k, v in rows_by_source.items()},
        "automatic_material": {
            "protocol": "cdm-auto-v1",
            "sources": auto_sources,
            "publication": {
                "status": publication_state,
                "rows": {},
            },
        },
    }

    def reader(*, source_key: str, **_kwargs: Any) -> SnapshotSourceRows:
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows_by_source.get(source_key, ()),
            truncated=False,
            limit_rows=100,
            material_scope=auto_sources.get(source_key),
        )

    client = llm_client if llm_client is not None else _Rule068ScriptedLLM(_default_068_resolver)
    with material_review(), case_material_snapshot.activate(snapshot_state):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-08-02-02",),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-VIS",
            source_schema=None,
            created_at=CREATED_AT,
            row_reader=reader,
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-08-02-02",),
            decision_rule_ids=("LX0609-08-02-02",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=client,
        )
        (reduced,) = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-08-02-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(
                "LX0609-08-02-02"
            ),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    return final, reduced, execution


# ===========================================================================
# A组：068 上级医师查房权威时间及审批保护（17 项正式全链路场景）
# ===========================================================================


@pytest.mark.asyncio
async def test_group_a_01_d_minus_1_valid_senior_round_is_compliant() -> None:
    final, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-D1",
                "record_time": "2026-07-02 09:00:00",
                "record_content": "主任医师查房后同意患者明日出院。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
async def test_group_a_02_d0_valid_senior_round_is_compliant() -> None:
    final, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-D0",
                "record_time": "2026-07-03 08:30:00",
                "record_content": "主任医师查房后同意患者今日出院。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
async def test_group_a_03_d_minus_2_outside_window_is_excluded() -> None:
    final, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-D-2",
                "record_time": "2026-07-01 23:59:59",
                "record_content": "主任医师查房后同意患者择期出院。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_empty")


@pytest.mark.asyncio
async def test_group_a_04_d_plus_1_outside_window_is_excluded() -> None:
    final, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-D+1",
                "record_time": "2026-07-04 00:00:00",
                "record_content": "主任医师查房后同意患者出院。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_empty")


@pytest.mark.asyncio
async def test_group_a_05_in_window_round_out_of_window_submit_is_compliant() -> None:
    final, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-IN-SUB-OUT",
                "record_time": "2026-07-02 15:00:00",
                "submit_datetime": "2026-07-06 11:00:00",
                "record_content": "主任医师查房后同意患者明日出院。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
async def test_group_a_06_out_of_window_round_in_window_submit_is_not_compliant() -> None:
    final, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-OUT-SUB-IN",
                "record_time": "2026-06-30 09:00:00",
                "submit_datetime": "2026-07-03 08:30:00",
                "record_content": "主任医师查房后同意患者出院。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_empty")


@pytest.mark.asyncio
async def test_group_a_07_submit_datetime_only_never_masquerades_as_round_time() -> None:
    """方案 B（MEDQC-D2-068-TECH-FIX-01）：上级查房缺真实业务时间时允许 submit_datetime 作代理，
    但必须显式标注 approval_time_basis='submit_time_proxy' 且严禁伪装为真实查房时间；日常病程禁用代理。"""
    from app.services.luxian_0609.extended_document.shared import (
        resolve_predischarge_course_business_time_068,
        resolve_senior_round_event_time_strict,
    )

    senior_row = {
        "document_id": "SR-SUB-ONLY",
        "record_time": None,
        "record_datetime": None,
        "submit_time": "2026-07-03 08:30:00",
        "submit_datetime": "2026-07-03 08:30:00",
        "record_content": "主任医师查房后同意患者今日出院。",
    }
    # 严禁将 submit_datetime 伪装为真实查房业务时间
    assert resolve_senior_round_event_time_strict(senior_row) is None
    assert resolve_predischarge_course_business_time_068("senior_course_record", senior_row) is None

    final, _, _ = await _run_068_formal(senior_rows=(senior_row,))
    assert (final["status"], final["reason_code"]) == ("compliant", "requirement_satisfied")
    facts = final.get("customer_display_facts") or {}
    assert facts.get("approval_time_basis") == "submit_time_proxy"

    # 日常病程仍严禁使用 submit_datetime 代理
    daily_only_final, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-SUB-ONLY",
                "record_time": None,
                "record_datetime": None,
                "submit_datetime": "2026-07-03 08:30:00",
                "record_content": "上级医师查房同意患者今日出院。",
            },
        ),
    )
    assert (daily_only_final["status"], daily_only_final["reason_code"]) == (
        "data_gap",
        "authoritative_time_missing",
    )


@pytest.mark.asyncio
async def test_group_a_08_update_or_last_modified_only_never_masquerades_as_round_time() -> None:
    final, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-UPD-ONLY",
                "record_time": None,
                "last_modified_datetime": "2026-07-03 08:30:00",
                "update_time": "2026-07-03 08:30:00",
                "record_content": "主任医师查房后同意患者今日出院。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "authoritative_time_missing")


@pytest.mark.asyncio
async def test_group_a_09_missing_round_time_never_becomes_non_compliant() -> None:
    """即使同步声明 coverage=complete 且窗内日常病程未见审批，查房时间缺失仍不得判不合规。"""
    complete_scopes = {
        "inpat_registration": {
            "protocol": "cdm-auto-v1",
            "status": "available",
            "coverage": "complete",
            "can_judge_clinical_absence": True,
            "publication": "verified",
        },
        "discharge_record": {
            "protocol": "cdm-auto-v1",
            "status": "available",
            "coverage": "complete",
            "can_judge_clinical_absence": True,
            "publication": "verified",
        },
        "death_record": {
            "protocol": "cdm-auto-v1",
            "status": "empty",
            "coverage": "complete",
            "can_judge_clinical_absence": True,
            "publication": "verified",
        },
        "daily_course_record": {
            "protocol": "cdm-auto-v1",
            "status": "available",
            "coverage": "complete",
            "can_judge_clinical_absence": True,
            "publication": "verified",
        },
        "senior_course_record": {
            "protocol": "cdm-auto-v1",
            "status": "available",
            "coverage": "complete",
            "can_judge_clinical_absence": True,
            "publication": "verified",
        },
    }
    final, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-D0",
                "record_time": "2026-07-03 08:00:00",
                "record_content": "患者今日一般情况平稳，复查血常规。",
            },
        ),
        senior_rows=(
            {
                "document_id": "SR-NO-TIME",
                "record_time": None,
                "submit_datetime": "2026-07-03 08:30:00",
                "record_content": "查房查看患者病情变化，继续观察。",
            },
        ),
        scopes=complete_scopes,
        publication_state="metadata_available",
    )
    assert final["status"] == "data_gap"
    assert final["reason_code"] == "source_readiness_unproven"


@pytest.mark.asyncio
async def test_group_a_10_invalid_time_format_never_falls_back_to_submit_datetime() -> None:
    final, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-BAD-FMT",
                "record_time": "2026-07-99 25:99:00",
                "submit_datetime": "2026-07-03 08:30:00",
                "record_content": "主任医师查房后同意患者今日出院。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "authoritative_time_missing")


@pytest.mark.asyncio
async def test_group_a_11_utc_to_shanghai_cross_day_boundaries() -> None:
    # 2026-07-01T16:30:00Z == 2026-07-02 00:30:00+08:00 (D-1) -> compliant
    final_in, _, _ = await _run_068_formal(
        discharge_time="2026-07-03T02:00:00Z",  # 2026-07-03 10:00:00+08:00
        senior_rows=(
            {
                "document_id": "SR-UTC-D1",
                "record_time": "2026-07-01T16:30:00Z",
                "record_content": "主任医师查房后同意患者明日出院。",
            },
        ),
    )
    assert (final_in["status"], final_in["reason_code"]) == ("compliant", "requirement_satisfied")

    # 2026-07-03T16:00:00Z == 2026-07-04 00:00:00+08:00 (D+1) -> excluded
    final_out, _, _ = await _run_068_formal(
        discharge_time="2026-07-03T02:00:00Z",
        senior_rows=(
            {
                "document_id": "SR-UTC-D+1",
                "record_time": "2026-07-03T16:00:00Z",
                "record_content": "主任医师查房后同意患者今日出院。",
            },
        ),
    )
    assert (final_out["status"], final_out["reason_code"]) == ("data_gap", "source_empty")


@pytest.mark.asyncio
async def test_group_a_12_exact_midnight_d_minus_1_included_and_d_plus_1_excluded() -> None:
    assert expected_068_window_dates("2026-07-03 10:00:00") == ("2026-07-02", "2026-07-03")
    final_start, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-D1-ZERO",
                "record_time": "2026-07-02 00:00:00+08:00",
                "record_content": "主任医师查房后同意患者明日出院。",
            },
        ),
    )
    assert final_start["status"] == "compliant"

    final_end, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-D+1-ZERO",
                "record_time": "2026-07-04 00:00:00+08:00",
                "record_content": "主任医师查房后同意患者今日出院。",
            },
        ),
    )
    assert (final_end["status"], final_end["reason_code"]) == ("data_gap", "source_empty")


@pytest.mark.asyncio
async def test_group_a_13_daily_course_record_time_vs_submit_cross_day() -> None:
    # 日常病程 record_time 在 D-2，submit_datetime 在 D0 -> 按 record_time 排除
    final_out, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-OUT-SUB-IN",
                "record_time": "2026-07-01 10:00:00",
                "submit_datetime": "2026-07-03 08:00:00",
                "record_content": "上级医师查房同意患者出院。",
            },
        ),
    )
    assert (final_out["status"], final_out["reason_code"]) == ("data_gap", "source_empty")

    # 日常病程 record_time 在 D0，submit_datetime 在 D+2 -> 按 record_time 纳入且合规
    final_in, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-IN-SUB-OUT",
                "record_time": "2026-07-03 08:00:00",
                "submit_datetime": "2026-07-05 12:00:00",
                "record_content": "上级医师查房同意患者今日出院。",
            },
        ),
    )
    assert (final_in["status"], final_in["reason_code"]) == ("compliant", "requirement_satisfied")

    # 日常病程仅有 submit_datetime 无 record_time -> 不得冒充窗内时间
    final_sub_only, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-SUB-ONLY",
                "record_time": None,
                "submit_datetime": "2026-07-03 08:00:00",
                "record_content": "上级医师查房同意患者今日出院。",
            },
        ),
    )
    assert (final_sub_only["status"], final_sub_only["reason_code"]) == (
        "data_gap",
        "authoritative_time_missing",
    )


@pytest.mark.asyncio
async def test_group_a_14_undated_senior_does_not_block_independent_valid_approval() -> None:
    final, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-VALID-APPROVAL",
                "record_time": "2026-07-03 08:15:00",
                "record_content": "主任医师查房后同意患者今日出院。",
            },
        ),
        senior_rows=(
            {
                "document_id": "SR-SUB-ONLY",
                "record_time": None,
                "submit_datetime": "2026-07-03 08:30:00",
                "record_content": "患者一般情况可，继续观察。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
async def test_group_a_15_missing_time_and_unproven_coverage_stays_data_gap() -> None:
    final, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-NO-APPROVAL",
                "record_time": "2026-07-03 08:00:00",
                "record_content": "患者一般情况稳定，复查电解质。",
            },
        ),
        senior_rows=(
            {
                "document_id": "SR-NO-TIME",
                "record_time": None,
                "submit_datetime": "2026-07-03 09:00:00",
                "record_content": "继续目前治疗方案。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_readiness_unproven")


@pytest.mark.asyncio
async def test_group_a_16_automatic_discharge_and_revocation_protections_preserved() -> None:
    final_ok, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-AUTO-OK",
                "record_time": "2026-07-03 08:30:00",
                "record_content": (
                    "患者家属坚决要求自动出院，已请示上级医师。\n"
                    "向家属充分告知自动出院风险并反复劝阻无效。\n"
                    "家属已在自动出院知情同意书上签字确认。"
                ),
            },
        ),
    )
    assert (final_ok["status"], final_ok["reason_code"]) == ("compliant", "requirement_satisfied")

    final_revoked, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-AUTO-1",
                "record_time": "2026-07-02 10:00:00",
                "record_content": (
                    "患者家属坚决要求自动出院，已请示上级医师。\n"
                    "已告知风险并劝阻。\n"
                    "家属签字确认。"
                ),
            },
            {
                "document_id": "DR-AUTO-REV",
                "record_time": "2026-07-03 08:00:00",
                "record_content": "患者家属撤回自动出院申请，主任医师评估暂缓离院。",
            },
        ),
    )
    assert (final_revoked["status"], final_revoked["reason_code"]) == (
        "data_gap",
        "association_failed",
    )


@pytest.mark.asyncio
async def test_group_a_17_signature_only_or_empty_shell_never_passes_068() -> None:
    assert has_substantive_course_body_068({"record_content": "上级医师签名：张主任"}) is False
    assert (
        has_substantive_course_body_068(
            {"record_content": "上级医师查房记录：\n记录时间：2026-07-03 08:00\n上级医师签名：张主任"}
        )
        is False
    )
    final, _, _ = await _run_068_formal(
        senior_rows=(
            {
                "document_id": "SR-SIG-ONLY",
                "record_time": "2026-07-03 08:30:00",
                "record_content": "上级医师查房记录：\n上级医师签名：张主任",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "required_field_missing")


# ===========================================================================
# B组：来源查询健康状态白名单（12 项正式边界与全链路验证）
# ===========================================================================


@pytest.mark.parametrize(
    "bad_scope",
    [
        None,
        {},
        {"coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "", "coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "empty_unconfirmed", "coverage": "unknown", "can_judge_clinical_absence": False},
        {"status": "unrecognized", "coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "future_unknown_state", "coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "query_error"},
        {"status": "permission_denied"},
        {"status": "timeout"},
        {"status": "available", "truncated": True, "coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "available", "pagination_incomplete": True, "coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "available", "has_more": True, "coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "available", "version_status": "mismatch", "coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "available", "publication": "failed", "coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "available", "publication": "held", "coverage": "complete", "can_judge_clinical_absence": True},
        {"status": "available", "validation_material_state": "version_review", "coverage": "complete", "can_judge_clinical_absence": True},
    ],
)
def test_group_b_01_unhealthy_and_unknown_scopes_rejected_by_whitelist(bad_scope) -> None:
    health = assess_source_scope_health(bad_scope)
    assert not (health.query_success and health.query_trusted)
    assert health.coverage_sufficient is False
    assert health.can_judge_absence_defect is False
    assert source_scope_query_healthy(bad_scope) is False
    assert source_scope_coverage_sufficient(bad_scope) is False
    assert source_scope_can_judge_absence_defect(bad_scope) is False


def test_group_b_02_describe_source_never_upgrades_unknown_or_failed_status() -> None:
    for raw_status in ("unrecognized", "query_error", "timeout", "permission_denied", "unavailable", ""):
        scope = describe_source(("document_id",), ({"document_id": "d1"},), status=raw_status)
        assert scope["status"] == "unavailable"
        assert source_scope_query_healthy(scope) is False
    empty_unconfirmed = describe_source(("document_id",), (), status="structure_ready")
    assert empty_unconfirmed["status"] == "empty_unconfirmed"
    assert source_scope_query_healthy(empty_unconfirmed) is False
    assert source_scope_coverage_sufficient(empty_unconfirmed) is False


def test_group_b_03_to_05_distinguish_query_success_vs_coverage_vs_verified_empty() -> None:
    # B03: 正常查询有数据但覆盖未证
    avail_unproven = {
        "status": "available",
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "publication": "receipt_unverified",
    }
    h3 = assess_source_scope_health(avail_unproven)
    assert (h3.query_success, h3.query_trusted, h3.coverage_sufficient, h3.can_judge_absence_defect) == (
        True,
        True,
        False,
        False,
    )

    # B04: 正常查询 0 行但覆盖未证
    empty_unproven = {
        "status": "empty",
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "publication": "receipt_unverified",
    }
    h4 = assess_source_scope_health(empty_unproven)
    assert (h4.query_success, h4.query_trusted, h4.coverage_sufficient, h4.can_judge_absence_defect) == (
        True,
        True,
        False,
        False,
    )

    # B05: 明确可信空集
    verified_empty = {
        "status": "empty",
        "coverage": "complete",
        "can_judge_clinical_absence": True,
        "publication": "verified",
    }
    h5 = assess_source_scope_health(verified_empty)
    assert (h5.query_success, h5.query_trusted, h5.coverage_sufficient, h5.can_judge_absence_defect) == (
        True,
        True,
        True,
        True,
    )

    # B10: 单行 receipt_verified 不等于范围覆盖完整
    receipt_only = {
        "status": "available",
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "publication": "receipt_verified",
    }
    h10 = assess_source_scope_health(receipt_only)
    assert (h10.query_success, h10.query_trusted, h10.coverage_sufficient, h10.can_judge_absence_defect) == (
        True,
        True,
        False,
        False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rx_scope",
    [
        {},
        {"status": "unrecognized"},
        {"status": "timeout"},
        {"status": "permission_denied"},
        {"status": "query_error"},
        {"status": "available", "truncated": True},
        {"status": "available", "version_status": "mismatch"},
        {"status": "available", "publication": "failed"},
    ],
)
async def test_group_b_09_body_present_with_unknown_or_failed_rx_scope_blocks_08_01_02(rx_scope) -> None:
    """出院记录正文写“出院带药：无”，但处方来源范围未知/失败/截断/版本异常时，绝不得通过黑名单放行不适用。"""

    class _NoMedClient:
        async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "schema_version": DISCHARGE_MED_SCHEMA_VERSION,
                                    "state": "no_medications",
                                    "items": [],
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }

    rows = {
        "inpat_registration": ({"patient_status": "出院", "discharge_datetime": "2026-07-03 10:00:00"},),
        "discharge_record": (
            {
                "document_id": "DIS-NO-MED",
                "discharge_order": "出院带药：无。",
                "record_content": "出院带药：无。",
            },
        ),
        "death_record": (),
        "inpat_prescription": (),
        "inpat_prescription_item": (),
    }
    scopes = {
        "inpat_registration": describe_source({"patient_status"}, rows["inpat_registration"]),
        "discharge_record": describe_source({"document_id", "record_content"}, rows["discharge_record"]),
        "death_record": describe_source((), ()),
        "inpat_prescription": rx_scope,
        "inpat_prescription_item": rx_scope,
    }

    def reader(*, source_key: str, **_kwargs: Any) -> SnapshotSourceRows:
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows.get(source_key, ()),
            truncated=False,
            limit_rows=50,
            material_scope=scopes.get(source_key),
        )

    with material_review(), case_material_snapshot.activate(
        {"automatic_material": {"protocol": "cdm-auto-v1", "sources": scopes}}
    ):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-08-01-02",),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-VIS",
            source_schema=None,
            created_at=CREATED_AT,
            row_reader=reader,
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-08-01-02",),
            decision_rule_ids=("LX0609-08-01-02",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=_NoMedClient(),
        )
        (reduced,) = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-08-01-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert execution.decisions[0].affirmative_applicability is False
    assert reduced.final_state.value == "data_gap"


@pytest.mark.asyncio
async def test_group_b_10_receipt_verified_without_complete_coverage_blocks_068_absence_defect() -> None:
    """单行 receipt_verified 但 coverage=unknown / can_judge_clinical_absence=False 时，068 负向缺失必须停在待核。"""
    scopes = {
        "inpat_registration": {
            "protocol": "cdm-auto-v1",
            "status": "available",
            "coverage": "unknown",
            "can_judge_clinical_absence": False,
            "publication": "receipt_verified",
        },
        "discharge_record": {
            "protocol": "cdm-auto-v1",
            "status": "available",
            "coverage": "unknown",
            "can_judge_clinical_absence": False,
            "publication": "receipt_verified",
        },
        "death_record": {
            "protocol": "cdm-auto-v1",
            "status": "empty_unconfirmed",
            "coverage": "unknown",
            "can_judge_clinical_absence": False,
            "publication": "receipt_unverified",
        },
        "daily_course_record": {
            "protocol": "cdm-auto-v1",
            "status": "available",
            "coverage": "unknown",
            "can_judge_clinical_absence": False,
            "publication": "receipt_verified",
        },
        "senior_course_record": {
            "protocol": "cdm-auto-v1",
            "status": "empty_unconfirmed",
            "coverage": "unknown",
            "can_judge_clinical_absence": False,
            "publication": "receipt_unverified",
        },
    }
    final, _, _ = await _run_068_formal(
        daily_rows=(
            {
                "document_id": "DR-D0",
                "record_time": "2026-07-03 08:00:00",
                "record_content": "今日一般情况可，无特殊主诉。",
            },
        ),
        scopes=scopes,
        publication_state="metadata_available",
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_readiness_unproven")


@pytest.mark.asyncio
async def test_group_b_11_positive_evidence_not_blocked_by_other_source_unproven_coverage() -> None:
    """已有可信正向批准证据时，即使日常病程处于 empty_unconfirmed / coverage=unknown，仍应正常判合规。"""
    final, _, _ = await _run_068_formal(
        daily_rows=(),
        senior_rows=(
            {
                "document_id": "SR-POS",
                "record_time": "2026-07-03 08:30:00",
                "record_content": "主任医师查房后同意患者今日出院。",
            },
        ),
    )
    assert (final["status"], final["reason_code"]) == ("compliant", "requirement_satisfied")


# ===========================================================================
# C组：肿瘤性质不确定及证据冲突保护（LX0609-08-01-04，16 项正式全链路场景）
# ===========================================================================


class _TumorScriptedLLM:
    """按 prompt 协议分别响应 lx0609_malignancy_v1 / 冲突核验 / 出院肿瘤计划抽取。"""

    def __init__(
        self,
        *,
        malignancy_states: Mapping[str, str] | None = None,
        conflict_response: Any = None,
        plan_response: Any = None,
        raise_on_conflict: Exception | None = None,
        raise_on_malignancy: Exception | None = None,
    ):
        self.malignancy_states = dict(malignancy_states or {})
        self.conflict_response = conflict_response
        self.plan_response = plan_response
        self.raise_on_conflict = raise_on_conflict
        self.raise_on_malignancy = raise_on_malignancy
        self.calls: list[str] = []

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(prompt)
        if MALIGNANCY_SCHEMA_VERSION in prompt:
            if self.raise_on_malignancy is not None:
                raise self.raise_on_malignancy
            raw_input = prompt[prompt.index("输入：") + len("输入：") :].strip()
            items = json.loads(raw_input)
            results = [
                {
                    "ref": it["ref"],
                    "state": self.malignancy_states.get(
                        it["ref"],
                        self.malignancy_states.get(it["diagnosis_name"], "explicit_nonmalignant"),
                    ),
                }
                for it in items
            ]
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"schema_version": MALIGNANCY_SCHEMA_VERSION, "results": results},
                                ensure_ascii=False,
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                "_api_time": 0.01,
            }
        if CONFLICT_SCHEMA in prompt:
            if self.raise_on_conflict is not None:
                raise self.raise_on_conflict
            if isinstance(self.conflict_response, str):
                content = self.conflict_response
            else:
                content = json.dumps(self.conflict_response, ensure_ascii=False)
            return {
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 110, "completion_tokens": 25, "total_tokens": 135},
                "_api_time": 0.01,
            }
        if ONCOLOGY_PLAN_SCHEMA_VERSION in prompt:
            content = (
                self.plan_response
                if isinstance(self.plan_response, str)
                else json.dumps(self.plan_response, ensure_ascii=False)
            )
            return {
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
                "_api_time": 0.01,
            }
        raise AssertionError(f"unexpected prompt: {prompt[:120]}")


async def _run_08_01_04_formal(
    *,
    diagnosis_rows: Sequence[Mapping[str, Any]] = (),
    discharge_diag_rows: Sequence[Mapping[str, Any]] = (),
    discharge_rows: Sequence[Mapping[str, Any]] = (),
    llm_client: Any = None,
) -> tuple[dict[str, Any], Any, Any]:
    rule_id = "LX0609-08-01-04"
    rows = {
        "inpat_registration": ({"patient_status": "出院", "discharge_datetime": "2026-07-03 10:00:00"},),
        "inpat_registration.discharge_horizon": ({"discharge_datetime": "2026-07-03 10:00:00"},),
        "diagnosis": tuple(diagnosis_rows),
        "discharge_record_diagnosis": tuple(discharge_diag_rows),
        "discharge_record": tuple(discharge_rows),
        "death_record": (),
        "pathology_exam_report": (),
    }
    source_keys = resolve_legacy_executor_material_source_keys(
        ("tumor_pathology",), selected_rule_ids=(rule_id,)
    )
    scopes = {
        key: describe_source(
            {col for r in rows.get(key, ()) for col in r},
            rows.get(key, ()),
        )
        for key in set(source_keys).union(rows)
    }

    def reader(*, source_key: str, **_kwargs: Any) -> SnapshotSourceRows:
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows.get(source_key, ()),
            truncated=False,
            limit_rows=50,
            material_scope=scopes.get(source_key),
        )

    with material_review(), case_material_snapshot.activate(
        {"automatic_material": {"protocol": "cdm-auto-v1", "sources": scopes}}
    ):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-VIS",
            source_schema=None,
            created_at=CREATED_AT,
            row_reader=reader,
            additional_source_keys=source_keys,
        )
        execution = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=(rule_id,),
            wrapper_rules=[{"rule_id": rule_id, "custom_prompt": "{medical_text}"}],
            evidence_payload=None,
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-VIS",
            source_schema=None,
            llm_client=llm_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=(rule_id,),
        )
        (reduced,) = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(rule_id),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    return final, reduced, execution


@pytest.mark.asyncio
async def test_group_c_01_explicit_malignant_with_plan_is_compliant() -> None:
    body = "出院后一周至肿瘤科复查并继续行二周期化疗。"
    client = _TumorScriptedLLM(
        plan_response={
            "schema_version": ONCOLOGY_PLAN_SCHEMA_VERSION,
            "state": "both",
            "sentence_id": "s01",
        },
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-1", "diagnosis_name": "右肺腺癌", "diagnosis_code": "C34.9"},),
        discharge_rows=({"document_id": "DIS-1", "record_content": body, "discharge_order": body},),
        llm_client=client,
    )
    assert (final["status"], final["reason_code"]) == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
async def test_group_c_02_explicit_malignant_without_plan_stays_non_compliant() -> None:
    body = "出院后未制定抗肿瘤治疗计划及随访计划。"
    client = _TumorScriptedLLM(
        plan_response={
            "schema_version": ONCOLOGY_PLAN_SCHEMA_VERSION,
            "state": "explicit_no_plan",
            "sentence_id": "s01",
        },
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-1", "diagnosis_name": "结肠恶性肿瘤", "diagnosis_code": "C18.9"},),
        discharge_rows=({"document_id": "DIS-1", "record_content": body, "discharge_order": body},),
        llm_client=client,
    )
    assert (final["status"], final["reason_code"]) == ("non_compliant", "requirement_violated")


@pytest.mark.asyncio
async def test_group_c_03_explicit_benign_confirmed_no_conflict_is_not_applicable() -> None:
    narrative = "本次因急性胆囊炎伴胆囊结石行保守抗感染治疗好转出院，无恶性肿瘤诊断。"
    client = _TumorScriptedLLM(
        malignancy_states={"急性胆囊炎伴胆囊结石": "explicit_nonmalignant"},
        conflict_response={
            "schema_version": CONFLICT_SCHEMA,
            "state": "no_conflict",
            "evidence_quote": "急性胆囊炎伴胆囊结石行保守抗感染治疗好转出院",
        },
    )
    final, _, execution = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-BEN", "diagnosis_name": "急性胆囊炎伴胆囊结石"},),
        discharge_rows=({"document_id": "DIS-BEN", "treatment_course": narrative},),
        llm_client=client,
    )
    assert (final["status"], final["reason_code"]) == ("not_applicable", "trigger_absent_complete")
    assert execution.decisions[0].affirmative_applicability is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_tag,diag_name,narrative",
    [
        ("C04_pending_nature", "肺部肿物性质待定", "住院完善胸部CT示右肺肿物，性质待定，待病理回报。"),
        ("C05_suspected_malignant", "疑似右肺恶性肿瘤", "影像提示疑似右肺恶性肿瘤，建议上级医院明确诊治。"),
        ("C06_workup_inconclusive", "消化道占位待排", "住院排查消化道恶性肿瘤，肠镜活检结果尚未回。"),
        ("C12_equiv", "咯血待诊：感染？肿瘤？其他；右下肺团片影：脓肿？肿瘤？其他", "抗感染治疗后咯血好转，拟门诊复查胸部CT。"),
        ("C19_equiv", "肿瘤性贫血", "全血细胞减少，建议肿瘤血液科门诊随访。"),
        ("C22_equiv", "肺占位性病变", "结肠占位性病变，建议完善胃肠镜及肿瘤科随访。"),
    ],
)
async def test_group_c_04_to_06_and_c12_c19_c22_uncertain_never_becomes_not_applicable(
    case_tag: str, diag_name: str, narrative: str
) -> None:
    client = _TumorScriptedLLM(malignancy_states={diag_name: "uncertain"})
    final, _, execution = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": f"DG-{case_tag}", "diagnosis_name": diag_name},),
        discharge_rows=({"document_id": f"DIS-{case_tag}", "treatment_course": narrative},),
        llm_client=client,
    )
    assert final["status"] == "data_gap"
    assert final["reason_code"] == "required_field_missing"
    assert execution.decisions[0].applicability.value != "not_applicable"
    assert (
        final["customer_display_facts"]["verification_kind"]
        == "malignant_diagnosis_applicability_uncertain"
    )


@pytest.mark.asyncio
async def test_group_c_07_structured_benign_vs_narrative_malignant_conflict_via_llm() -> None:
    """结构化诊断为良性，但出院正文明确写明腺癌/化疗（不命中 4 条正则），经 LLM 语义冲突核验阻断不适用。"""
    narrative = "术后病理确诊右肺下叶低分化腺癌，建议出院后两周至肿瘤科行辅助化疗。"
    client = _TumorScriptedLLM(
        malignancy_states={"慢性支气管炎": "explicit_nonmalignant"},
        conflict_response={
            "schema_version": CONFLICT_SCHEMA,
            "state": "conflict_malignant_or_suspicious",
            "evidence_quote": "术后病理确诊右肺下叶低分化腺癌，建议出院后两周至肿瘤科行辅助化疗",
        },
    )
    final, _, execution = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-BEN", "diagnosis_name": "慢性支气管炎"},),
        discharge_rows=({"document_id": "DIS-CONF", "treatment_course": narrative},),
        llm_client=client,
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "association_failed")
    assert execution.decisions[0].applicability.value != "not_applicable"
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_group_c_08_structured_benign_vs_narrative_explicit_suspicion_blocked() -> None:
    narrative = "左肺下叶团块影，考虑:Ca伴瘤周转移可能，请结合临床。"
    client = _TumorScriptedLLM(malignancy_states={"肺部良性结节": "explicit_nonmalignant"})
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-BEN2", "diagnosis_name": "肺部良性结节"},),
        discharge_rows=({"document_id": "DIS-SUSP", "treatment_course": narrative},),
        llm_client=client,
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "association_failed")


@pytest.mark.asyncio
async def test_group_c_09_missing_structured_diagnosis_keeps_c18_original_data_gap() -> None:
    """双诊断表均为空时保持原程序 data_gap（不引入 POC 的 C18 全文语义分流）。"""
    client = _TumorScriptedLLM()
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=(),
        discharge_diag_rows=(),
        discharge_rows=(
            {
                "document_id": "DIS-C18",
                "treatment_course": "急性髓细胞白血病巩固化疗后好转，拟一月后返院继续化疗。",
            },
        ),
        llm_client=client,
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "required_field_missing")
    assert len(client.calls) == 0


@pytest.mark.asyncio
async def test_group_c_10_nonexistent_quote_in_conflict_check_never_becomes_not_applicable() -> None:
    narrative = "患者因社区获得性肺炎抗感染治疗后好转出院。"
    client = _TumorScriptedLLM(
        malignancy_states={"社区获得性肺炎": "explicit_nonmalignant"},
        conflict_response={
            "schema_version": CONFLICT_SCHEMA,
            "state": "no_conflict",
            "evidence_quote": "这是一段正文里完全不存在的幻觉引文",
        },
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-PNEU", "diagnosis_name": "社区获得性肺炎"},),
        discharge_rows=({"document_id": "DIS-PNEU", "treatment_course": narrative},),
        llm_client=client,
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "semantic_extraction_unresolved")


@pytest.mark.asyncio
async def test_group_c_11_llm_timeout_never_becomes_not_applicable() -> None:
    narrative = "患者因急性胃炎好转出院。"
    client = _TumorScriptedLLM(
        malignancy_states={"急性胃炎": "explicit_nonmalignant"},
        raise_on_conflict=TimeoutError("simulated llm timeout"),
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-GAS", "diagnosis_name": "急性胃炎"},),
        discharge_rows=({"document_id": "DIS-GAS", "treatment_course": narrative},),
        llm_client=client,
    )
    assert final["status"] == "technical_error"
    assert final["reason_code"] in {"model_timeout", "model_transport_error"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_raw", ["", "not valid json", '{"wrong_key": true}'])
async def test_group_c_12_llm_empty_or_invalid_json_never_becomes_not_applicable(bad_raw: str) -> None:
    narrative = "患者因急性胃炎好转出院。"
    client = _TumorScriptedLLM(
        malignancy_states={"急性胃炎": "explicit_nonmalignant"},
        conflict_response=bad_raw,
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-GAS", "diagnosis_name": "急性胃炎"},),
        discharge_rows=({"document_id": "DIS-GAS", "treatment_course": narrative},),
        llm_client=client,
    )
    assert (final["status"], final["reason_code"]) == ("technical_error", "model_invalid_output")


@pytest.mark.asyncio
async def test_group_c_13_llm_uncertain_conflict_state_never_becomes_not_applicable() -> None:
    narrative = "患者本次住院检查结果部分未回，出院后待进一步明确诊断。"
    client = _TumorScriptedLLM(
        malignancy_states={"腹痛待查": "explicit_nonmalignant"},
        conflict_response={
            "schema_version": CONFLICT_SCHEMA,
            "state": "uncertain",
            "evidence_quote": "",
        },
    )
    final, _, _ = await _run_08_01_04_formal(
        diagnosis_rows=({"document_id": "DG-UNC", "diagnosis_name": "腹痛待查"},),
        discharge_rows=({"document_id": "DIS-UNC", "treatment_course": narrative},),
        llm_client=client,
    )
    assert (final["status"], final["reason_code"]) == ("data_gap", "required_field_missing")
