"""MEDQC-BIZ-FIX-03 死亡规则族正向存活出院适用性回归测试（cdm-auto-v1 生产口径）。

覆盖全部 4 条死亡相关规则（LX0609-04-02-06 / LX0609-04-02-08 / LX0609-04-02-09 / LX0609-09-02-01）：
1. 显式存活出院 + inpat_registration 空表（empty_unconfirmed）-> 4 条全部 not_applicable
2. 显式存活出院 + death_record / death_discussion 空表（empty_unconfirmed）-> 4 条全部 not_applicable
3. inpat_registration 与 discharge_record 均确认存活出院 -> 4 条全部 not_applicable
4. 显式死亡 + death_record 与 death_discussion 齐全 -> 进入真实死亡规则（非 not_applicable）
5. 显式死亡但缺 death_record / death_discussion -> 进入死亡规则或 data_gap（绝不 not_applicable）
6. 有出院记录但转归不明/非标准（转归未知 / 裸今日出院 / 自动出院 / 非医嘱离院 / 转院 / 其他 / 未愈 / 放弃治疗 / 危重 / 濒死 / 不详 / 未知 / 否定好转）-> 保留 data_gap（绝不快路径放行）
7. 存活与死亡证据冲突（登记表死亡 / 正文抢救无效死亡 / 死亡记录 / 死亡讨论）-> fail-closed（绝不 not_applicable）
8. 仅有 discharge_time（缺出院情况或出院医嘱）-> 保留 data_gap
9. 跨就诊严格 visit_id 隔离（同患者不同 visit 死亡不串入，同快照跨 visit 混入 fail-closed）
10. 东华生产 cdm-auto-v1 形态（inpat_registration=0、结构化 discharge_condition/discharge_order=None、单行 record_content 含出院情况+出院医嘱+出院带药）-> 4 条全部 not_applicable
11. 真实隔离 SQLite 端到端落库 + 管理员/医生双角色 API 读回隔离验证
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

import pytest

from app.routers import qc_sichuan
from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_context
from app.services.case_identity import CaseRef
from app.services.luxian_0609.applicability_receipt import build_applicability_receipt
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evaluation_horizon import (
    build_record_evaluation_horizon_snapshot,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY,
    SnapshotSourceRows,
    SourceEvidenceUnavailable,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.material_review import material_review
from app.services.qc_workspace.canonical_result_store import (
    envelope_item_from_rule_result,
    keyed_ref,
)
from tests.unit import test_pr187_real_db_dual_role_end_to_end as real_db_e2e

DEATH_RULES: tuple[str, ...] = (
    "LX0609-04-02-06",
    "LX0609-04-02-08",
    "LX0609-04-02-09",
    "LX0609-09-02-01",
)

_CDM_AUTO_COLUMNS: dict[str, tuple[str, ...]] = {
    "inpat_registration": (
        "institute_id",
        "patient_id",
        "visit_id",
        "admission_datetime",
        "discharge_datetime",
        "discharge_status",
        "discharge_type",
        "patient_status",
        "death_datetime",
    ),
    "admission_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "document_title",
        "document_status",
        "admission_datetime",
        "record_datetime",
        "record_content",
    ),
    "discharge_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "document_title",
        "document_status",
        "admission_date",
        "discharge_date",
        "discharge_time",
        "discharge_condition",
        "condition_transform",
        "discharge_order",
        "record_content",
    ),
    "death_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "document_title",
        "document_status",
        "death_datetime",
        "record_time",
        "record_content",
    ),
    "death_discussion": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "document_title",
        "document_status",
        "record_time",
        "record_content",
    ),
}


def _cdm_auto_state(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    status_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """严格通过 describe_source 构造真实 cdm-auto-v1 快照（绝不伪造 coverage=complete）。"""
    status_overrides = status_overrides or {}
    all_keys = {
        key.split(".")[0]
        for key in (set(_CDM_AUTO_COLUMNS) | set(rows_by_source) | set(status_overrides))
        if not key.startswith("evaluation_context.")
    }
    sources: dict[str, dict[str, Any]] = {}
    for key in sorted(all_keys):
        rows = list(rows_by_source.get(key, ()))
        columns = _CDM_AUTO_COLUMNS.get(key, ())
        status = status_overrides.get(key, "structure_ready")
        described = auto_scope.describe_source(columns, rows, status=status)
        assert described["protocol"] == "cdm-auto-v1"
        assert described["coverage"] == "unknown"
        assert described["can_judge_clinical_absence"] is False
        sources[key] = described
    return {
        "tables": {key: list(rows) for key, rows in rows_by_source.items()},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": sources,
        },
    }


def _make_reader(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    truncated_sources: Sequence[str] = (),
    unavailable_sources: Sequence[str] = (),
):
    truncated_set = set(truncated_sources)
    unavailable_set = set(unavailable_sources)

    def reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        if source_key in unavailable_set:
            raise SourceEvidenceUnavailable(f"{source_key}_unavailable")
        rows = tuple(dict(row) for row in rows_by_source.get(source_key, ()))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=source_key in truncated_set,
            limit_rows=100,
        )

    return reader


def _make_visit_filtered_reader(
    multi_visit_tables: Mapping[str, Sequence[Mapping[str, Any]]],
):
    """按 (institute_id, patient_id, visit_id) 严格过滤读取，模拟真实 CDM 查询隔离。"""

    def reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        inst = kwargs.get("institute_id")
        pat = kwargs.get("patient_id")
        vis = kwargs.get("visit_id")
        matched = []
        for row in multi_visit_tables.get(source_key, ()):
            if (
                row.get("institute_id") == inst
                and row.get("patient_id") == pat
                and row.get("visit_id") == vis
            ):
                matched.append(dict(row))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=tuple(matched),
            truncated=False,
            limit_rows=100,
        )

    return reader


async def _run_death_family_under_cdm_auto(
    *,
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    ref: CaseRef = CaseRef("INST-DH", "PAT-DH-001", "VIS-DH-001"),
    created_at: str = "2026-09-25T10:00:00+08:00",
    horizon_discharge_dt: str | None = "2026-09-17 09:15:00",
    truncated_sources: Sequence[str] = (),
    unavailable_sources: Sequence[str] = (),
    status_overrides: Mapping[str, str] | None = None,
    llm_client: Any = None,
    custom_reader: Any = None,
):
    """走真实生产协议：cdm-auto-v1 + material_review -> 原生执行 -> bind_and_reduce -> receipt -> canonical -> envelope。"""
    effective_rows = {key: list(rows) for key, rows in rows_by_source.items()}
    horizon_snapshot = None
    if horizon_discharge_dt is not None:
        effective_rows[CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY] = [
            {"discharge_datetime": horizon_discharge_dt}
        ]
        admit_dt = (
            (effective_rows.get("inpat_registration") or [{}])[0].get("admission_datetime")
            or (effective_rows.get("admission_record") or [{}])[0].get("admission_datetime")
            or "2026-09-10 08:30:00"
        )
        horizon_snapshot = build_record_evaluation_horizon_snapshot(
            [
                {
                    "record_id": ref.visit_id,
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "scope": "final",
                    "admission_datetime": admit_dt,
                    "discharge_datetime": horizon_discharge_dt,
                }
            ],
            task_frozen_date=created_at[:10],
        )[0]

    state = _cdm_auto_state(effective_rows, status_overrides=status_overrides)
    reader = custom_reader or _make_reader(
        effective_rows,
        truncated_sources=truncated_sources,
        unavailable_sources=unavailable_sources,
    )
    with snapshot_context.activate(state), material_review():
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=DEATH_RULES,
            institute_id=ref.institute_id,
            patient_id=ref.patient_id,
            visit_id=ref.visit_id,
            source_schema=None,
            created_at=created_at,
            evaluation_horizon_snapshot=horizon_snapshot,
            row_reader=reader,
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=DEATH_RULES,
            decision_rule_ids=DEATH_RULES,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=llm_client,
        )
        reduced_tuple = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=DEATH_RULES,
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        canonical_list = aggregate_luxian_0609_results(
            wrapper_rules=[{"rule_id": rule_id, "name": rule_id} for rule_id in DEATH_RULES],
            execution_results=[],
            reduced_decisions=reduced_tuple,
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=execution.customer_display_facts,
            audit_context={
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
        )
        receipts: dict[str, dict[str, Any]] = {}
        for item in reduced_tuple:
            if item.final_state.value == "not_applicable":
                receipts[item.rule_id] = build_applicability_receipt(
                    decision=item,
                    snapshot=session.snapshot,
                    materials=session.materials,
                )
        reduced_by_rule = {item.rule_id: item for item in reduced_tuple}
        canonical_by_rule = {item["rule_id"]: item for item in canonical_list}
        envelope_by_rule = {
            item["rule_id"]: envelope_item_from_rule_result(item) for item in canonical_list
        }
    return {
        "state": state,
        "session": session,
        "execution": execution,
        "reduced": reduced_by_rule,
        "canonical": canonical_by_rule,
        "envelope": envelope_by_rule,
        "receipts": receipts,
    }


def _base_admission(
    ref: CaseRef = CaseRef("INST-DH", "PAT-DH-001", "VIS-DH-001"),
    **overrides: Any,
) -> dict[str, Any]:
    return {
        "institute_id": ref.institute_id,
        "patient_id": ref.patient_id,
        "visit_id": ref.visit_id,
        "document_id": "ADM-DH-001",
        "document_title": "入院记录",
        "document_status": "Save",
        "admission_datetime": "2026-09-10 08:30:00",
        "record_datetime": "2026-09-10 10:15:00",
        "record_content": "主诉：右上腹痛2天。现病史：患者2天前进食油腻食物后出现右上腹痛。初步诊断：急性胆囊炎。",
        **overrides,
    }


def _base_alive_discharge(
    ref: CaseRef = CaseRef("INST-DH", "PAT-DH-001", "VIS-DH-001"),
    **overrides: Any,
) -> dict[str, Any]:
    return {
        "institute_id": ref.institute_id,
        "patient_id": ref.patient_id,
        "visit_id": ref.visit_id,
        "document_id": "DIS-DH-001",
        "document_title": "出院记录",
        "document_status": "Save",
        "admission_date": "2026-09-10",
        "discharge_date": "2026-09-17",
        "discharge_time": "2026-09-17 09:15:00",
        "discharge_condition": "患者一般情况良好，生命体征平稳，症状明显缓解，准予出院。",
        "condition_transform": "好转",
        "discharge_order": "1、注意休息，清淡饮食；2、2周后门诊随访复查。",
        "record_content": (
            "患者因急性胆囊炎入院，经抗感染、解痉止痛等治疗后病情明显好转，"
            "一般情况良好，生命体征平稳，准予出院，嘱门诊随访。"
        ),
        **overrides,
    }


# ---------------------------------------------------------------------------
# 场景 1 & 2：显式存活出院 + 空 inpat_registration / 空 death_record & death_discussion
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scenario_1_and_2_alive_discharge_with_empty_registration_and_death_tables():
    """场景 1 & 2：inpat_registration、death_record、death_discussion 均为 empty_unconfirmed，
    但同次住院入院记录与出院记录具备明确存活出院证据 -> 4 条死亡规则全部 not_applicable（0 LLM）。
    """
    out = await _run_death_family_under_cdm_auto(
        rows_by_source={
            "inpat_registration": [],
            "death_record": [],
            "death_discussion": [],
            "admission_record": [_base_admission()],
            "discharge_record": [_base_alive_discharge()],
        },
    )
    assert out["execution"].llm_call_count == 0
    # 确认未篡改全局来源覆盖态
    sources_scope = out["state"]["automatic_material"]["sources"]
    for empty_key in ("inpat_registration", "death_record", "death_discussion"):
        assert sources_scope[empty_key]["status"] == "empty_unconfirmed"
        assert sources_scope[empty_key]["coverage"] == "unknown"
        assert sources_scope[empty_key]["can_judge_clinical_absence"] is False

    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value == "not_applicable", rule_id
        assert out["reduced"][rule_id].reason_code == "trigger_absent_complete", rule_id
        assert out["reduced"][rule_id].affirmative_applicability is True, rule_id
        assert out["canonical"][rule_id]["status"] == "not_applicable", rule_id
        assert out["envelope"][rule_id]["status"] == "not_applicable", rule_id
        receipt = out["receipts"][rule_id]
        assert receipt["affirmative_applicability"] is True
        depended = {c["source_key"] for c in receipt["source_checks"] if c["depended_on"]}
        assert depended == {"admission_record", "discharge_record"}
        for check in receipt["source_checks"]:
            if check["source_key"] in {"inpat_registration", "death_record", "death_discussion"}:
                assert check["depended_on"] is False


# ---------------------------------------------------------------------------
# 场景 3：inpat_registration 与 discharge_record 均确认存活出院
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scenario_3_both_registration_and_discharge_confirm_alive():
    """场景 3：登记表与出院记录均有效、时间一致且确认存活出院 -> 4 条死亡规则全部 not_applicable。"""
    ref = CaseRef("INST-DH", "PAT-DH-003", "VIS-DH-003")
    out = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source={
            "inpat_registration": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "admission_datetime": "2026-09-10 08:30:00",
                    "discharge_datetime": "2026-09-17 09:15:00",
                    "patient_status": "已出院",
                    "discharge_status": "治愈",
                    "discharge_type": "医嘱离院",
                }
            ],
            "admission_record": [_base_admission(ref)],
            "discharge_record": [_base_alive_discharge(ref)],
            "death_record": [],
            "death_discussion": [],
        },
    )
    assert out["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value == "not_applicable", rule_id
        assert out["reduced"][rule_id].reason_code == "trigger_absent_complete", rule_id
        assert out["reduced"][rule_id].affirmative_applicability is True, rule_id
        receipt = out["receipts"][rule_id]
        depended = {c["source_key"] for c in receipt["source_checks"] if c["depended_on"]}
        assert depended == {"inpat_registration", "discharge_record"}


# ---------------------------------------------------------------------------
# 场景 4：显式死亡 + death_record & death_discussion 齐全 -> 进入真实死亡规则
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scenario_4_explicit_death_with_death_record_and_discussion_enters_death_rules():
    """场景 4：存在有效死亡记录与按时死亡病例讨论记录 -> 进入真实死亡规则（4 条均为 compliant，非 not_applicable）。"""
    ref = CaseRef("INST-DH", "PAT-DH-004", "VIS-DH-004")
    out = await _run_death_family_under_cdm_auto(
        ref=ref,
        horizon_discharge_dt="2026-09-17 14:30:00",
        rows_by_source={
            "inpat_registration": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "admission_datetime": "2026-09-10 08:30:00",
                    "death_datetime": "2026-09-17 14:30:00",
                    "discharge_status": "死亡",
                }
            ],
            "admission_record": [_base_admission(ref)],
            "death_record": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "document_id": "DEATH-004",
                    "document_title": "死亡记录",
                    "document_status": "Save",
                    "death_datetime": "2026-09-17 14:30:00",
                    "record_time": "2026-09-17 18:00:00",
                    "record_content": "死亡时间：2026-09-17 14:30，经抢救无效宣告临床死亡。",
                }
            ],
            "death_discussion": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "document_id": "DD-004",
                    "document_title": "死亡病例讨论记录",
                    "document_status": "Save",
                    "record_time": "2026-09-20 10:00:00",
                    "record_content": "科内组织死亡病例讨论，分析死亡原因及救治经过。",
                }
            ],
        },
    )
    assert out["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value == "compliant", rule_id
        assert out["canonical"][rule_id]["status"] == "compliant", rule_id
        assert rule_id not in out["receipts"]


# ---------------------------------------------------------------------------
# 场景 5：显式死亡但缺死亡记录 / 死亡讨论 -> 绝不 not_applicable
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    ["reg_death_missing_docs", "discharge_transform_death", "discharge_body_clinical_death"],
)
async def test_scenario_5_explicit_death_missing_required_docs_never_not_applicable(variant):
    """场景 5：登记表或出院记录显式指示死亡、但缺失死亡记录/死亡讨论 -> 进入死亡规则或 data_gap，绝不误判 not_applicable。"""
    ref = CaseRef("INST-DH", "PAT-DH-005", f"VIS-DH-005-{variant}")
    rows: dict[str, list[dict[str, Any]]] = {
        "inpat_registration": [],
        "admission_record": [_base_admission(ref)],
        "discharge_record": [],
        "death_record": [],
        "death_discussion": [],
    }
    if variant == "reg_death_missing_docs":
        rows["inpat_registration"] = [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "admission_datetime": "2026-09-10 08:30:00",
                "death_datetime": "2026-09-17 09:15:00",
                "discharge_status": "死亡",
            }
        ]
    elif variant == "discharge_transform_death":
        rows["discharge_record"] = [
            _base_alive_discharge(
                ref,
                condition_transform="死亡",
                discharge_condition="死亡",
                record_content="患者经抢救无效死亡。出院情况：死亡。出院医嘱：尸体料理。",
            )
        ]
    elif variant == "discharge_body_clinical_death":
        rows["discharge_record"] = [
            _base_alive_discharge(
                ref,
                condition_transform=None,
                discharge_condition=None,
                discharge_order=None,
                record_content="诊疗经过：突发心跳呼吸停止，经抢救无效宣告临床死亡。出院情况：患者已临床死亡。出院医嘱：通知家属办理后事。",
            )
        ]

    out = await _run_death_family_under_cdm_auto(ref=ref, rows_by_source=rows)
    assert out["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value in {"non_compliant", "data_gap"}, (
            variant,
            rule_id,
            out["reduced"][rule_id].final_state.value,
        )
        assert out["canonical"][rule_id]["status"] != "not_applicable"
        assert rule_id not in out["receipts"]


# ---------------------------------------------------------------------------
# 场景 6：出院记录存在但转归不明 / 非标准出院 -> 严格 fail-closed 保留 data_gap
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "discharge_overrides"),
    [
        (
            "outcome_unknown_section",
            {
                "condition_transform": None,
                "discharge_condition": None,
                "discharge_order": None,
                "record_content": "诊疗经过：住院观察。出院情况：转归未知。出院医嘱：注意休息，必要时复诊。",
            },
        ),
        (
            "bare_discharged_today",
            {
                "condition_transform": None,
                "discharge_condition": None,
                "discharge_order": None,
                "record_content": "诊疗经过：完成常规检查。出院情况：今日出院。出院医嘱：注意休息，门诊随访。",
            },
        ),
        (
            "against_medical_advice",
            {
                "condition_transform": None,
                "discharge_condition": None,
                "discharge_order": None,
                "record_content": "诊疗经过：予对症支持治疗。出院情况：生命体征尚可，家属要求自动出院。出院医嘱：院外继续治疗，门诊随访。",
            },
        ),
        (
            "non_medical_order_discharge",
            {
                "condition_transform": "非医嘱离院",
                "discharge_condition": "病情平稳，非医嘱离院。",
                "discharge_order": "外院继续治疗。",
            },
        ),
        (
            "transfer_hospital",
            {
                "condition_transform": "医嘱转院",
                "discharge_condition": "病情好转，医嘱转院至上级医院进一步治疗。",
                "discharge_order": "携病历资料转上级医院就诊。",
            },
        ),
        (
            "other_outcome_code",
            {
                "condition_transform": "其他",
                "discharge_condition": "一般情况可，生命体征平稳。",
                "discharge_order": "门诊随访。",
            },
        ),
        (
            "unhealed_abandon_treatment",
            {
                "condition_transform": "未愈",
                "discharge_condition": "病情未愈，家属放弃治疗签字出院。",
                "discharge_order": "院外对症支持。",
            },
        ),
        (
            "critical_moribund",
            {
                "condition_transform": None,
                "discharge_condition": None,
                "discharge_order": None,
                "record_content": "诊疗经过：病情持续加重。出院情况：病情危重，濒死状态。出院医嘱：院外支持。",
            },
        ),
        (
            "unknown_text",
            {
                "condition_transform": "不详",
                "discharge_condition": "一般情况好，转归不详。",
                "discharge_order": "门诊随访。",
            },
        ),
        (
            "negated_improvement",
            {
                "condition_transform": None,
                "discharge_condition": None,
                "discharge_order": None,
                "record_content": "诊疗经过：治疗后未见好转。出院情况：症状未缓解，生命体征不平稳。出院医嘱：建议复诊。",
            },
        ),
        (
            "narrative_self_discharge_hidden",
            {
                "condition_transform": "好转",
                "discharge_condition": "一般情况可，生命体征平稳。",
                "discharge_order": "门诊随访。",
                "record_content": "经治疗后家属签字自动出院，办理离院手续。",
            },
        ),
    ],
)
async def test_scenario_6_unknown_or_nonstandard_discharge_outcomes_stay_data_gap(
    case_id, discharge_overrides
):
    """场景 6：转归未知、裸今日出院、自动出院、转院、其他、未愈、危重/濒死等严禁快路径判 not_applicable。"""
    ref = CaseRef("INST-DH", "PAT-DH-006", f"VIS-DH-006-{case_id}")
    out = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source={
            "inpat_registration": [],
            "death_record": [],
            "death_discussion": [],
            "admission_record": [_base_admission(ref)],
            "discharge_record": [_base_alive_discharge(ref, **discharge_overrides)],
        },
    )
    assert out["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value == "data_gap", (case_id, rule_id)
        assert out["reduced"][rule_id].affirmative_applicability is False, (case_id, rule_id)
        assert out["canonical"][rule_id]["status"] == "data_gap", (case_id, rule_id)
        assert rule_id not in out["receipts"]


class _AliveSemanticsStubLLM:
    """死亡族语义核验替身：仅用于验证 needs_alive_semantics=True 路由与严格 fail-closed 边界。"""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        self._payload = dict(payload)
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(self._payload, ensure_ascii=False),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 180, "completion_tokens": 32, "total_tokens": 212},
        }


# ---------------------------------------------------------------------------
# 场景 6B：Codex 3 个自由文本反例 × 4 条死亡规则（12 组合）永久回归锁定
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "discharge_condition_clause"),
    [
        ("codex_ce1_negation", "尚未明显好转"),
        ("codex_ce2_recommendation", "建议康复训练"),
        ("codex_ce3_conditional", "若病情好转可出院"),
    ],
)
async def test_scenario_6b_codex_three_counterexamples_never_false_pass_across_all_four_death_rules(
    case_id: str,
    discharge_condition_clause: str,
) -> None:
    """永久锁定 3 个反例（否定/建议/条件）× 4 条死亡规则 = 12 组合：
    无模型（llm_client=None）与模型返回 unknown 均严格 fail-closed 保留 data_gap，绝不误判 not_applicable。
    """
    ref = CaseRef("INST-DH", "PAT-CODEX-CE", f"VIS-{case_id}")
    rows = {
        "inpat_registration": [],
        "death_record": [],
        "death_discussion": [],
        "admission_record": [_base_admission(ref, document_id=f"ADM-{case_id}")],
        "discharge_record": [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "document_id": f"DIS-{case_id}",
                "document_title": "出院记录",
                "document_status": "Save",
                "admission_date": "2026-09-10",
                "discharge_date": "2026-09-17",
                "discharge_time": "2026-09-17 09:15:00",
                "discharge_condition": None,
                "condition_transform": None,
                "discharge_order": None,
                "record_content": (
                    f"诊疗经过：入院后予常规治疗。出院情况：{discharge_condition_clause}。"
                    "出院医嘱：1、注意休息；2、一周后门诊复查。"
                ),
            }
        ],
    }

    # 1) 无 LLM（llm_client=None）：自由文本出院情况不得走零调用快路径，4 条死亡规则全部 data_gap
    out_nollm = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source=rows,
        llm_client=None,
    )
    assert out_nollm["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out_nollm["reduced"][rule_id].final_state.value == "data_gap", (case_id, "no_llm", rule_id)
        assert out_nollm["reduced"][rule_id].affirmative_applicability is False
        assert out_nollm["canonical"][rule_id]["status"] == "data_gap"
        assert rule_id not in out_nollm["receipts"]

    # 2) 接入 LLM 并返回 unknown：仅共享 1 次语义核验调用，4 条死亡规则全部 data_gap
    unknown_llm = _AliveSemanticsStubLLM({"status": "unknown", "evidence_quote": ""})
    out_unknown = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source=rows,
        llm_client=unknown_llm,
    )
    assert out_unknown["execution"].llm_call_count == 1
    assert len(unknown_llm.prompts) == 1
    for rule_id in DEATH_RULES:
        assert out_unknown["reduced"][rule_id].final_state.value == "data_gap", (case_id, "unknown", rule_id)
        assert out_unknown["canonical"][rule_id]["status"] == "data_gap"
        assert rule_id not in out_unknown["receipts"]

    # 3) 即使 LLM 误报 alive_discharge 但提供未命中原文的伪造引文，仍 fail-closed 保留 data_gap
    ungrounded_llm = _AliveSemanticsStubLLM(
        {"status": "alive_discharge", "evidence_quote": "原文不存在的捏造痊愈出院表述"}
    )
    out_ungrounded = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source=rows,
        llm_client=ungrounded_llm,
    )
    assert out_ungrounded["execution"].llm_call_count == 1
    for rule_id in DEATH_RULES:
        assert out_ungrounded["reduced"][rule_id].final_state.value == "data_gap", (case_id, "ungrounded", rule_id)
        assert rule_id not in out_ungrounded["receipts"]


# ---------------------------------------------------------------------------
# 场景 7：存活与死亡证据冲突 -> 严格 fail-closed（绝不 not_applicable）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "conflict_kind",
    [
        "reg_death_vs_alive_discharge",
        "narrative_clinical_death_vs_alive_condition",
        "death_record_vs_alive_discharge",
        "death_discussion_vs_alive_discharge",
    ],
)
async def test_scenario_7_conflicting_alive_vs_death_evidence_never_not_applicable(conflict_kind):
    """场景 7：任一权威来源或正文出现死亡冲突证据时，一律不得判定 not_applicable。"""
    ref = CaseRef("INST-DH", "PAT-DH-007", f"VIS-DH-007-{conflict_kind}")
    rows: dict[str, list[dict[str, Any]]] = {
        "inpat_registration": [],
        "admission_record": [_base_admission(ref)],
        "discharge_record": [_base_alive_discharge(ref)],
        "death_record": [],
        "death_discussion": [],
    }
    if conflict_kind == "reg_death_vs_alive_discharge":
        rows["inpat_registration"] = [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "admission_datetime": "2026-09-10 08:30:00",
                "discharge_datetime": "2026-09-17 09:15:00",
                "discharge_status": "死亡",
            }
        ]
    elif conflict_kind == "narrative_clinical_death_vs_alive_condition":
        rows["discharge_record"] = [
            _base_alive_discharge(
                ref,
                record_content="诊疗经过：后病情突然恶化，经抢救无效宣告临床死亡。出院情况：好转出院。出院医嘱：门诊随访。",
            )
        ]
    elif conflict_kind == "death_record_vs_alive_discharge":
        rows["death_record"] = [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "document_id": "DEATH-007",
                "document_title": "死亡记录",
                "document_status": "Save",
                "death_datetime": "2026-09-17 09:15:00",
                "record_time": "2026-09-17 12:00:00",
                "record_content": "死亡时间：2026-09-17 09:15，临床死亡。",
            }
        ]
    elif conflict_kind == "death_discussion_vs_alive_discharge":
        rows["death_discussion"] = [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "document_id": "DD-007",
                "document_title": "死亡病例讨论记录",
                "document_status": "Save",
                "record_time": "2026-09-19 10:00:00",
                "record_content": "死亡病例讨论内容。",
            }
        ]

    out = await _run_death_family_under_cdm_auto(ref=ref, rows_by_source=rows)
    assert out["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value != "not_applicable", (
            conflict_kind,
            rule_id,
        )
        assert out["canonical"][rule_id]["status"] != "not_applicable", (conflict_kind, rule_id)
        assert rule_id not in out["receipts"]


# ---------------------------------------------------------------------------
# 场景 8：仅有 discharge_time / 空模板出院医嘱 / 缺入院记录 -> 保留 data_gap
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    ["only_discharge_time", "template_only_order", "missing_admission_record"],
)
async def test_scenario_8_discharge_time_only_or_incomplete_proof_stays_data_gap(variant):
    """场景 8：仅有出院时间、空模板医嘱或缺少同次住院入院记录，均不得推定存活出院。"""
    ref = CaseRef("INST-DH", "PAT-DH-008", f"VIS-DH-008-{variant}")
    admission_rows = [] if variant == "missing_admission_record" else [_base_admission(ref)]
    if variant == "only_discharge_time":
        discharge_row = {
            "institute_id": ref.institute_id,
            "patient_id": ref.patient_id,
            "visit_id": ref.visit_id,
            "document_id": "DIS-TIME-ONLY",
            "document_title": "出院记录",
            "document_status": "Save",
            "admission_date": "2026-09-10",
            "discharge_date": "2026-09-17",
            "discharge_time": "2026-09-17 09:15:00",
            "discharge_condition": None,
            "condition_transform": None,
            "discharge_order": None,
            "record_content": "患者于2026-09-10入院，2026-09-17办理出院。",
        }
    elif variant == "template_only_order":
        discharge_row = _base_alive_discharge(
            ref,
            discharge_condition=None,
            condition_transform=None,
            discharge_order=None,
            record_content="诊疗经过：住院抗感染治疗。出院情况：一般情况好，生命体征平稳，好转出院。出院医嘱：随访方式：注意事项：",
        )
    else:
        discharge_row = _base_alive_discharge(ref)

    out = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source={
            "inpat_registration": [],
            "death_record": [],
            "death_discussion": [],
            "admission_record": admission_rows,
            "discharge_record": [discharge_row],
        },
    )
    assert out["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value == "data_gap", (variant, rule_id)
        assert out["reduced"][rule_id].affirmative_applicability is False, (variant, rule_id)
        assert rule_id not in out["receipts"]


# ---------------------------------------------------------------------------
# 场景 9：严格 visit_id 隔离（同患者另一就诊死亡不串入，且同快照跨就诊混入 fail-closed）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scenario_9_strict_visit_id_isolation_and_cross_visit_rejection():
    """场景 9a：同患者 VIS-ALIVE-1 存活出院、VIS-DEATH-2 死亡，两就诊完全隔离互不串入；
    场景 9b：若上游异常将不同 visit_id 的入院/出院记录混入同一快照，严格 fail-closed 保留 data_gap。
    """
    ref_alive = CaseRef("INST-DH", "PAT-MULTI-VISIT", "VIS-ALIVE-1")
    ref_death = CaseRef("INST-DH", "PAT-MULTI-VISIT", "VIS-DEATH-2")
    multi_tables = {
        "inpat_registration": [],
        "admission_record": [
            _base_admission(ref_alive, document_id="ADM-V1"),
            _base_admission(
                ref_death,
                document_id="ADM-V2",
                admission_datetime="2026-09-20 08:00:00",
            ),
        ],
        "discharge_record": [
            _base_alive_discharge(ref_alive, document_id="DIS-V1"),
        ],
        "death_record": [
            {
                "institute_id": ref_death.institute_id,
                "patient_id": ref_death.patient_id,
                "visit_id": ref_death.visit_id,
                "document_id": "DEATH-V2",
                "document_title": "死亡记录",
                "document_status": "Save",
                "death_datetime": "2026-09-22 10:00:00",
                "record_time": "2026-09-22 14:00:00",
                "record_content": "死亡时间：2026-09-22 10:00，临床死亡。",
            }
        ],
        "death_discussion": [
            {
                "institute_id": ref_death.institute_id,
                "patient_id": ref_death.patient_id,
                "visit_id": ref_death.visit_id,
                "document_id": "DD-V2",
                "document_title": "死亡病例讨论记录",
                "document_status": "Save",
                "record_time": "2026-09-24 10:00:00",
                "record_content": "科内完成死亡病例讨论。",
            }
        ],
    }
    filtered_reader = _make_visit_filtered_reader(multi_tables)

    # 9a-1: 评估 VIS-ALIVE-1（另一就诊 VIS-DEATH-2 的死亡材料不得串入）
    out_alive = await _run_death_family_under_cdm_auto(
        ref=ref_alive,
        rows_by_source={
            "inpat_registration": [],
            "admission_record": [multi_tables["admission_record"][0]],
            "discharge_record": [multi_tables["discharge_record"][0]],
            "death_record": [],
            "death_discussion": [],
        },
        custom_reader=filtered_reader,
    )
    for rule_id in DEATH_RULES:
        assert out_alive["reduced"][rule_id].final_state.value == "not_applicable", rule_id
        assert out_alive["reduced"][rule_id].affirmative_applicability is True

    # 9a-2: 评估 VIS-DEATH-2（另一就诊 VIS-ALIVE-1 的存活出院不得串入）
    out_death = await _run_death_family_under_cdm_auto(
        ref=ref_death,
        horizon_discharge_dt="2026-09-22 10:00:00",
        rows_by_source={
            "inpat_registration": [],
            "admission_record": [multi_tables["admission_record"][1]],
            "discharge_record": [],
            "death_record": [multi_tables["death_record"][0]],
            "death_discussion": [multi_tables["death_discussion"][0]],
        },
        custom_reader=filtered_reader,
    )
    for rule_id in DEATH_RULES:
        assert out_death["reduced"][rule_id].final_state.value == "compliant", rule_id
        assert rule_id not in out_death["receipts"]

    # 9b: 若同快照内混入不同 visit_id 的出院记录，必须 fail-closed 保留 data_gap
    out_corrupt = await _run_death_family_under_cdm_auto(
        ref=ref_alive,
        rows_by_source={
            "inpat_registration": [],
            "admission_record": [_base_admission(ref_alive, document_id="ADM-V1")],
            "discharge_record": [
                _base_alive_discharge(
                    CaseRef("INST-DH", "PAT-MULTI-VISIT", "VIS-OTHER-999"),
                    document_id="DIS-LEAK",
                )
            ],
            "death_record": [],
            "death_discussion": [],
        },
    )
    for rule_id in DEATH_RULES:
        assert out_corrupt["reduced"][rule_id].final_state.value == "data_gap", rule_id
        assert out_corrupt["reduced"][rule_id].affirmative_applicability is False
        assert rule_id not in out_corrupt["receipts"]


# ---------------------------------------------------------------------------
# 场景 10：东华生产 cdm-auto-v1 真实形态（单行无换行正文 + 结构化列全 NULL）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scenario_10_production_donghua_cdm_auto_single_line_null_structured_columns():
    """场景 10：完全复刻东华生产导出形态（inpat_registration=0、discharge_condition=NULL、
    discharge_order=NULL、单行无换行 record_content 含出院诊断/出院情况/出院医嘱/出院带药）：
    - 无结构化转归列时绝不靠自由文本正则快放行（llm_client=None -> data_gap）；
    - 经受控语义核验（单次共享 LLM 调用）确认存活出院并逐字引文命中后 -> 4 条死亡规则全部 not_applicable。
    """
    ref = CaseRef("INST-DH-PROD", "PAT-PROD-A", "VIS-PROD-A")
    alive_quote = "患者一般情况良好，生命体征平稳，无腹痛发热，饮食睡眠可，准予出院。"
    single_line_body = (
        "住院号：20260910001 科室：普通外科 患者因右上腹阵发性绞痛2天入院。"
        "体格检查：体温36.6℃，脉搏78次/分，呼吸18次/分，血压122/76mmHg，腹软，右上腹轻压痛。"
        "辅助检查：血常规、肝肾功能及腹部彩超回报提示胆囊结石伴急性胆囊炎。"
        "诊疗经过：入院后予抗感染、解痉止痛、护胃补液等规范保守治疗，患者腹痛逐渐消失，复查炎症指标恢复正常。"
        "出院诊断：1、急性胆囊炎；2、胆囊结石。"
        f"出院情况：{alive_quote}"
        "出院医嘱：1、注意休息，低脂清淡饮食；2、2周后普外科门诊随访，不适随诊。"
        "出院带药：头孢克肟胶囊 0.1g 口服 每日2次 共5天。"
    )
    assert "\n" not in single_line_body
    prod_rows = {
        "inpat_registration": [],
        "death_record": [],
        "death_discussion": [],
        "admission_record": [_base_admission(ref, document_id="ADM-PROD-A")],
        "discharge_record": [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "document_id": "DIS-PROD-A",
                "document_title": "出院记录",
                "document_status": "Save",
                "admission_date": "2026-09-10",
                "discharge_date": "2026-09-17",
                "discharge_time": "2026-09-17 09:15:00",
                "discharge_condition": None,
                "condition_transform": None,
                "discharge_order": None,
                "record_content": single_line_body,
            }
        ],
    }

    # 1) 无 LLM 时不得仅靠自由文本出院情况快路径放行 -> 4 条死亡规则严格保持 data_gap
    out_nollm = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source=prod_rows,
        llm_client=None,
    )
    assert out_nollm["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out_nollm["reduced"][rule_id].final_state.value == "data_gap", rule_id
        assert rule_id not in out_nollm["receipts"]

    # 2) 经单次受控语义核验确认常规存活出院 -> 4 条死亡规则全部 not_applicable
    alive_llm = _AliveSemanticsStubLLM({"status": "alive_discharge", "evidence_quote": alive_quote})
    out = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source=prod_rows,
        llm_client=alive_llm,
    )
    assert out["execution"].llm_call_count == 1
    assert len(alive_llm.prompts) == 1
    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value == "not_applicable", rule_id
        assert out["reduced"][rule_id].reason_code == "trigger_absent_complete", rule_id
        assert out["reduced"][rule_id].affirmative_applicability is True, rule_id
        assert out["canonical"][rule_id]["status"] == "not_applicable", rule_id
        assert out["envelope"][rule_id]["status"] == "not_applicable", rule_id
        receipt = out["receipts"][rule_id]
        depended = {c["source_key"] for c in receipt["source_checks"] if c["depended_on"]}
        assert depended == {"admission_record", "discharge_record"}

    # 反例：若正文存在重复「出院情况」栏目（歧义），必须 fail-closed 保留 data_gap 且不调用模型
    dup_body = single_line_body + "出院情况：另见其他记录。"
    dup_llm = _AliveSemanticsStubLLM({"status": "alive_discharge", "evidence_quote": alive_quote})
    out_dup = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source={
            "inpat_registration": [],
            "death_record": [],
            "death_discussion": [],
            "admission_record": [_base_admission(ref, document_id="ADM-PROD-A")],
            "discharge_record": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "document_id": "DIS-PROD-DUP",
                    "document_title": "出院记录",
                    "document_status": "Save",
                    "admission_date": "2026-09-10",
                    "discharge_date": "2026-09-17",
                    "discharge_time": "2026-09-17 09:15:00",
                    "discharge_condition": None,
                    "condition_transform": None,
                    "discharge_order": None,
                    "record_content": dup_body,
                }
            ],
        },
        llm_client=dup_llm,
    )
    assert out_dup["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out_dup["reduced"][rule_id].final_state.value == "data_gap", rule_id


# ---------------------------------------------------------------------------
# 场景 11：真实隔离 SQLite 端到端落库 + 管理员/医生双角色读回验证
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scenario_11_isolated_sqlite_save_and_admin_vs_doctor_readback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """场景 11：将存活出院（4 条 not_applicable）与转归未知（4 条 data_gap）真实执行结果
    写入隔离 SQLite，验证管理员读回完整证据与状态、医生端严格屏蔽 data_gap 与内部诊断。
    """
    engine, _, service, batch_table, _ = real_db_e2e._build_isolated_workspace(
        monkeypatch, tmp_path, "medqc_biz_fix_03_death_e2e.db"
    )
    try:
        ref_alive = CaseRef("INST-E2E-DH", "PAT-ALIVE", "VIS-ALIVE")
        ref_unknown = CaseRef("INST-E2E-DH", "PAT-UNKNOWN", "VIS-UNKNOWN")

        alive_quote_sql = "患者一般情况良好，生命体征平稳，症状缓解，准予出院。"
        out_alive = await _run_death_family_under_cdm_auto(
            ref=ref_alive,
            rows_by_source={
                "inpat_registration": [],
                "death_record": [],
                "death_discussion": [],
                "admission_record": [_base_admission(ref_alive, document_id="ADM-SQL-1")],
                "discharge_record": [
                    {
                        "institute_id": ref_alive.institute_id,
                        "patient_id": ref_alive.patient_id,
                        "visit_id": ref_alive.visit_id,
                        "document_id": "DIS-SQL-1",
                        "document_title": "出院记录",
                        "document_status": "Save",
                        "admission_date": "2026-09-10",
                        "discharge_date": "2026-09-17",
                        "discharge_time": "2026-09-17 09:15:00",
                        "discharge_condition": None,
                        "condition_transform": None,
                        "discharge_order": None,
                        "record_content": (
                            "诊疗经过：抗感染治疗后恢复顺利。"
                            f"出院情况：{alive_quote_sql}"
                            "出院医嘱：注意休息，2周后门诊随访。"
                        ),
                    }
                ],
            },
            llm_client=_AliveSemanticsStubLLM(
                {"status": "alive_discharge", "evidence_quote": alive_quote_sql}
            ),
        )
        out_unknown = await _run_death_family_under_cdm_auto(
            ref=ref_unknown,
            rows_by_source={
                "inpat_registration": [],
                "death_record": [],
                "death_discussion": [],
                "admission_record": [_base_admission(ref_unknown, document_id="ADM-SQL-2")],
                "discharge_record": [
                    {
                        "institute_id": ref_unknown.institute_id,
                        "patient_id": ref_unknown.patient_id,
                        "visit_id": ref_unknown.visit_id,
                        "document_id": "DIS-SQL-2",
                        "document_title": "出院记录",
                        "document_status": "Save",
                        "admission_date": "2026-09-10",
                        "discharge_date": "2026-09-17",
                        "discharge_time": "2026-09-17 09:15:00",
                        "discharge_condition": None,
                        "condition_transform": None,
                        "discharge_order": None,
                        "record_content": (
                            "诊疗经过：住院观察治疗。"
                            "出院情况：转归未知。"
                            "出院医嘱：注意休息。"
                        ),
                    }
                ],
            },
        )

        items_alive = [
            {**out_alive["canonical"][rid], **ref_alive.as_dict(), "record_id": ref_alive.visit_id}
            for rid in DEATH_RULES
        ]
        items_unknown = [
            {
                **out_unknown["canonical"][rid],
                **ref_unknown.as_dict(),
                "record_id": ref_unknown.visit_id,
            }
            for rid in DEATH_RULES
        ]
        all_refs = [ref_alive, ref_unknown]
        all_items = [*items_alive, *items_unknown]
        job_id = "job-biz-fix-03-death"
        real_db_e2e._seed_job_and_complete(
            engine=engine,
            service=service,
            batch_table=batch_table,
            job_id=job_id,
            selected_rule_ids=list(DEATH_RULES),
            refs=all_refs,
            items=all_items,
            failed_records=[],
            rule_results=[
                {
                    "rule_code": rid,
                    "items": [
                        next(it for it in items_alive if it["rule_id"] == rid),
                        next(it for it in items_unknown if it["rule_id"] == rid),
                    ],
                }
                for rid in DEATH_RULES
            ],
        )

        rref_alive = keyed_ref("rec", ref_alive.as_key(), hmac_key=real_db_e2e.SYNTHETIC_KEY)
        rref_unknown = keyed_ref("rec", ref_unknown.as_key(), hmac_key=real_db_e2e.SYNTHETIC_KEY)

        for role_label, user_dict, doc_scope, is_restricted in real_db_e2e._roles_fixture(all_refs):
            req = SimpleNamespace(
                state=SimpleNamespace(
                    trace_id=f"trace-biz-fix-03-{role_label}",
                    **({"doctor_case_scope": doc_scope} if doc_scope is not None else {}),
                )
            )
            detail = (
                await qc_sichuan.get_workspace_batch_job(
                    request=req, job_id=job_id, current_user=user_dict
                )
            )["data"]
            rec_alive = (
                await qc_sichuan.get_workspace_batch_job_record_result(
                    request=req,
                    job_id=job_id,
                    record_ref=rref_alive,
                    current_user=user_dict,
                )
            )["data"]
            rec_unknown = (
                await qc_sichuan.get_workspace_batch_job_record_result(
                    request=req,
                    job_id=job_id,
                    record_ref=rref_unknown,
                    current_user=user_dict,
                )
            )["data"]

            if is_restricted:
                # 医生 / demo-manager：零确定问题病例不暴露 data_gap 或内部诊断码
                assert detail["failed_records"] == []
                assert all(it["status"] != "data_gap" for it in detail["items"])
                for rec_data in (rec_alive, rec_unknown):
                    assert rec_data["failed_rules"] == []
                    assert rec_data["items"] == []
                    assert rec_data["confirmed_issue_count"] == 0
                    serialized = json.dumps(rec_data, ensure_ascii=False)
                    assert "data_gap" not in serialized
                    assert "source_readiness_unproven" not in serialized
                    assert "affirmative_applicability" not in serialized
            else:
                # 管理员 / qc_manager：完整读回存活出院 not_applicable（含证据回执来源）与转归未知 data_gap
                alive_by_rule = {it["rule_id"]: it for it in rec_alive["items"]}
                unknown_by_rule = {it["rule_id"]: it for it in rec_unknown["items"]}
                assert set(alive_by_rule) == set(DEATH_RULES)
                assert set(unknown_by_rule) == set(DEATH_RULES)
                for rid in DEATH_RULES:
                    assert alive_by_rule[rid]["status"] == "not_applicable", (role_label, rid)
                    assert alive_by_rule[rid]["reason_code"] == "trigger_absent_complete", (
                        role_label,
                        rid,
                    )
                    receipt = out_alive["receipts"][rid]
                    depended = {
                        c["source_key"] for c in receipt["source_checks"] if c["depended_on"]
                    }
                    assert depended == {"admission_record", "discharge_record"}
                    assert unknown_by_rule[rid]["status"] == "data_gap", (role_label, rid)
                    assert unknown_by_rule[rid]["reason_code"] == "source_readiness_unproven", (
                        role_label,
                        rid,
                    )
    finally:
        engine.dispose()
