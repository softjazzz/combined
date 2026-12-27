"""LX0609-05-01-04 重点抗菌药专用目录触发与后续证据校验定向合成回归。

验证：
1. 仅有重点药专用目录命中两种药（通用 ANTIMICROBIALS 零命中）时，旧协议与 cdm-auto-v1
   均不再被通用目录提前退出，正常进入送检判断；
2. 触发后仍严格执行用药后送检、缺采样时间、检验来源不可用、物理截断与覆盖未知保护；
3. 同药重复开立或第二种药被撤销/作废/皮试/局部用药排除时，不凑成两种有效重点药；
4. 原先正常触发的组合结果一致，共用通用筛选的 LX0609-05-01-06 不受影响。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services import qc_reference_catalog_service as catalog_svc
from app.services.luxian_0609 import native_extended_document_execution as ned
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
from app.services.luxian_0609.extended_document.antimicrobial_action_extraction import (
    antimicrobial_names_in,
)
from app.services.luxian_0609.key_antimicrobial_catalog import key_antimicrobials_in_order
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.luxian_0609.source_registry import (
    SOURCE_REGISTRY_VERSION,
    resolve_luxian_0609_physical_source_entry,
)

RULE_056 = "LX0609-05-01-04"
RULE_058 = "LX0609-05-01-06"
IDENTITY = ("SYNTH_INST", "SYNTH_PAT_056", "SYNTH_VIS_056")
BASE_REG = ({"admission_date": "2026-06-01", "discharge_date": "2026-06-08"},)
BASE_HORIZON = (
    {
        "horizon_date": "2026-06-08",
        "horizon_datetime": "2026-06-08 10:00:00",
        "evaluation_basis": "discharge_datetime",
    },
)
SOURCE_KEYS = (
    "inpat_registration",
    "inpat_drug_order",
    "inpat_nondrug_order",
    "labtest_master",
    "labtest_item_report",
    "consultation_record",
    "senior_course_record",
    "daily_course_record",
    "evaluation_context.horizon",
)
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "inpat_registration": ("admission_date", "discharge_date"),
    "inpat_drug_order": (
        "order_id",
        "generic_name",
        "order_name",
        "drug_apply_method",
        "planned_start_datetime",
        "order_datetime",
        "order_status",
        "canceled_datetime",
    ),
    "inpat_nondrug_order": ("order_id", "order_name", "order_type", "order_status"),
    "labtest_master": ("test_id", "labtest_subject", "request_datetime", "sample_datetime"),
    "labtest_item_report": ("test_id", "lab_item_name", "result", "report_datetime"),
    "consultation_record": ("document_id", "record_time", "document_title", "record_content"),
    "senior_course_record": ("document_id", "record_time", "document_title", "record_content"),
    "daily_course_record": ("document_id", "record_time", "document_title", "record_content"),
    "evaluation_context": ("horizon_date", "horizon_datetime", "evaluation_basis"),
}


class _StubSpecialApprovalClient:
    """Stub LLM client for 05-01-06 control; never calls any real model."""

    def __init__(self, expected_quotes: Mapping[str, str]) -> None:
        self._expected_quotes = dict(expected_quotes)
        self.call_count = 0

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.call_count += 1
        payload = json.loads(prompt.rsplit("INPUT_JSON=", 1)[1])
        texts = {doc["doc_ref"]: doc["text"] for doc in payload["documents"]}
        events = []
        for ev in payload["events"]:
            quote = self._expected_quotes.get(ev["drug"], "")
            ref = next((r for r in ev["doc_refs"] if quote and quote in texts.get(r, "")), "")
            events.append(
                {
                    "event_id": ev["event_id"],
                    "documented_use": "yes" if ref else "no",
                    "approval_quote": quote if ref else "",
                    "quote_doc_refs": {"approval": ref} if ref else {},
                }
            )
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "schema_version": "lx0609_special_antimicrobial_approval_v1",
                                "events": events,
                            },
                            ensure_ascii=False,
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }


def _drug_order(order_id: str, name: str, start_time: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "order_id": order_id,
        "generic_name": name,
        "order_name": name,
        "drug_apply_method": "静脉滴注",
        "planned_start_datetime": start_time,
        "order_datetime": start_time,
        "order_status": "已执行",
    }
    row.update(extra)
    return row


def _protocol_state(
    protocol_mode: str,
    rows_by_key: Mapping[str, tuple[dict[str, Any], ...]],
) -> dict[str, Any]:
    if protocol_mode == "legacy":
        return {"protocol": material.PROTOCOL, "schema": "cdm", "identity": list(IDENTITY)}
    if protocol_mode == "cdm_auto_v1":
        sources: dict[str, dict[str, Any]] = {}
        for key in SOURCE_KEYS:
            table = key.split(".")[0]
            if table in sources:
                continue
            sources[table] = auto_scope.describe_source(
                TABLE_COLUMNS.get(table, ()),
                list(rows_by_key.get(key, ())),
                "structure_ready",
            )
        return {
            "protocol": material.PROTOCOL,
            "schema": "cdm",
            "identity": list(IDENTITY),
            "automatic_material": {
                "protocol": auto_scope.PROTOCOL,
                "sources": sources,
            },
        }
    raise ValueError(protocol_mode)


async def _run_rule(
    rule_id: str,
    rows_by_key: Mapping[str, tuple[dict[str, Any], ...]],
    *,
    protocol_mode: str,
    source_states: Mapping[str, str] | None = None,
    llm_client: Any = None,
) -> tuple[Any, Any, dict[str, Any] | None]:
    source_states = dict(source_states or {})
    state = _protocol_state(protocol_mode, rows_by_key)
    observations: list[SourceObservation] = []
    materials_map: dict[str, SnapshotSourceRows] = {}
    all_refs: list[str] = []

    with material.activate(state):
        for key in SOURCE_KEYS:
            st = source_states.get(key, "complete")
            rows = tuple(rows_by_key.get(key, ()))
            qv = resolve_luxian_0609_physical_source_entry(key).query_version
            if st in {"unavailable", "error"}:
                q_state = QueryStatus(st)
                comp = SourceCompleteness.UNPROVEN
                refs: tuple[str, ...] = ()
                count = None
                mat_scope = None
            else:
                mat_rows = SnapshotSourceRows.create(
                    source_key=key,
                    rows=rows or (({"placeholder": True},) if st == "truncated" else ()),
                    truncated=(st == "truncated"),
                    limit_rows=100,
                )
                materials_map[key] = mat_rows
                refs = build_material_document_refs(key, mat_rows.rows)
                q_state = QueryStatus.AVAILABLE if mat_rows.rows else QueryStatus.EMPTY
                comp = SourceCompleteness.TRUNCATED if st == "truncated" else SourceCompleteness.COMPLETE
                count = len(mat_rows.rows)
                mat_scope = mat_rows.material_scope
                all_refs.extend(refs)
            observations.append(
                SourceObservation.create(
                    source_key=key,
                    query_state=q_state,
                    completeness=comp,
                    record_count=count,
                    query_version=qv,
                    snapshot_ref=build_material_snapshot_ref(
                        source_key=key,
                        query_version=qv,
                        query_state=q_state,
                        completeness=comp,
                        document_refs=refs,
                        material_scope=mat_scope,
                    ),
                    error_code="QUERY_ERROR" if st == "error" else "",
                    reason_code="SOURCE_UNAVAILABLE" if st == "unavailable" else "",
                )
            )
        snapshot = Luxian0609EvidenceSnapshot.create(
            institute_id=IDENTITY[0],
            patient_id=IDENTITY[1],
            visit_id=IDENTITY[2],
            snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
            source_registry_version=SOURCE_REGISTRY_VERSION,
            observations=observations,
            facts=(),
            document_refs=all_refs,
            created_at="2026-06-10T12:00:00+08:00",
        )
        store = Luxian0609EvidenceMaterialStore.create(snapshot=snapshot, sources=materials_map)
        exec_res = await ned.execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            evidence_snapshot=snapshot,
            evidence_materials=store,
            llm_client=llm_client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=snapshot,
            evidence_materials=store,
        )[0]
    display = dict(exec_res.customer_display_facts[0][1]) if exec_res.customer_display_facts else None
    return exec_res.decisions[0], reduced, display


def _pre_drug_culture_rows() -> tuple[dict[str, Any], ...]:
    return (
        {
            "test_id": "T-PRE-1",
            "labtest_subject": "血培养及药敏",
            "request_datetime": "2026-06-02 08:00:00",
            "sample_datetime": "2026-06-02 09:00:00",
        },
    )


def _linezolid_caspofungin_orders() -> tuple[dict[str, Any], ...]:
    return (
        _drug_order("ord-lin", "利奈唑胺葡萄糖注射液", "2026-06-02 10:00:00"),
        _drug_order("ord-cas", "注射用醋酸卡泊芬净", "2026-06-02 10:30:00"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["legacy", "cdm_auto_v1"])
async def test_05_01_04_key_catalog_only_drugs_pre_specimen_enters_check_both_protocols(
    protocol_mode: str,
) -> None:
    orders = _linezolid_caspofungin_orders()
    # A10 整改后重点药目录药品已纳入通用抗菌药识别，同时专用重点药目录仍准确命中两种
    assert {name for row in orders for name in antimicrobial_names_in(row)} == {
        "利奈唑胺",
        "卡泊芬净",
    }
    assert {name for row in orders for name in key_antimicrobials_in_order(row)} == {
        "利奈唑胺",
        "卡泊芬净",
    }

    rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": orders,
        "labtest_master": _pre_drug_culture_rows(),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    raw, reduced, display = await _run_rule(RULE_056, rows, protocol_mode=protocol_mode)
    assert raw.qc_direction.value == "satisfied"
    assert raw.reason_code == "requirement_satisfied"
    assert reduced.final_state == "compliant"
    assert reduced.reason_code == "requirement_satisfied"
    assert display == {
        "verification_kind": "key_antimicrobial_specimen_check",
        "key_drug_count": 2,
        "specimen_before_first_order": True,
    }


@pytest.mark.asyncio
async def test_05_01_04_key_catalog_only_drugs_post_specimen_preserves_defect_and_coverage_guard() -> None:
    rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": _linezolid_caspofungin_orders(),
        "labtest_master": (
            {
                "test_id": "T-POST-1",
                "labtest_subject": "血培养及药敏",
                "request_datetime": "2026-06-02 14:00:00",
                "sample_datetime": "2026-06-02 15:00:00",
            },
        ),
        "evaluation_context.horizon": BASE_HORIZON,
    }

    raw_legacy, reduced_legacy, display_legacy = await _run_rule(RULE_056, rows, protocol_mode="legacy")
    assert raw_legacy.qc_direction.value == "defect"
    assert raw_legacy.reason_code == "requirement_violated"
    assert reduced_legacy.final_state == "non_compliant"
    assert reduced_legacy.reason_code == "requirement_violated"
    assert display_legacy == {
        "verification_kind": "key_antimicrobial_specimen_check",
        "key_drug_count": 2,
        "specimen_before_first_order": False,
    }

    raw_auto, reduced_auto, _ = await _run_rule(RULE_056, rows, protocol_mode="cdm_auto_v1")
    assert raw_auto.qc_direction.value == "defect"
    assert raw_auto.reason_code == "requirement_violated"
    assert reduced_auto.final_state == "data_gap"
    assert reduced_auto.reason_code == "source_readiness_unproven"
    assert reduced_auto.guard_origin_reason_code == "requirement_violated"


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["legacy", "cdm_auto_v1"])
async def test_05_01_04_key_catalog_only_drugs_preserves_missing_time_unavailable_and_truncated_guards(
    protocol_mode: str,
) -> None:
    orders = _linezolid_caspofungin_orders()

    # 1. 缺采样时间
    missing_time_rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": orders,
        "labtest_master": (
            {
                "test_id": "T-NOTIME-1",
                "labtest_subject": "血培养及药敏",
                "request_datetime": "2026-06-02 08:00:00",
                "sample_datetime": "",
            },
        ),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    _, reduced_time, _ = await _run_rule(RULE_056, missing_time_rows, protocol_mode=protocol_mode)
    assert reduced_time.final_state == "data_gap"
    assert reduced_time.reason_code == "authoritative_time_missing"

    # 2. 检验主表 0 行但非药品医嘱有有效培养医嘱（来源不可用守卫）
    unsynced_lab_rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": orders,
        "inpat_nondrug_order": (
            {"order_id": "ND-1", "order_type": "检验", "order_name": "血培养", "order_status": "已执行"},
        ),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    _, reduced_unavail, _ = await _run_rule(RULE_056, unsynced_lab_rows, protocol_mode=protocol_mode)
    assert reduced_unavail.final_state == "data_gap"
    assert reduced_unavail.reason_code == "source_unavailable"

    # 3. 药品医嘱物理截断
    pre_rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": orders,
        "labtest_master": _pre_drug_culture_rows(),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    _, reduced_drug_trunc, _ = await _run_rule(
        RULE_056, pre_rows, protocol_mode=protocol_mode, source_states={"inpat_drug_order": "truncated"}
    )
    assert reduced_drug_trunc.final_state == "data_gap"
    assert reduced_drug_trunc.reason_code == "source_truncated"

    # 4. 检验主表物理截断
    _, reduced_lab_trunc, _ = await _run_rule(
        RULE_056, pre_rows, protocol_mode=protocol_mode, source_states={"labtest_master": "truncated"}
    )
    assert reduced_lab_trunc.final_state == "data_gap"
    assert reduced_lab_trunc.reason_code == "source_truncated"


@pytest.mark.asyncio
async def test_05_01_04_duplicate_same_key_drug_does_not_trigger() -> None:
    rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": (
            _drug_order("ord-lin-1", "利奈唑胺葡萄糖注射液", "2026-06-02 10:00:00"),
            _drug_order("ord-lin-2", "利奈唑胺片", "2026-06-03 10:00:00"),
        ),
        "labtest_master": _pre_drug_culture_rows(),
        "evaluation_context.horizon": BASE_HORIZON,
    }

    raw_legacy, reduced_legacy, display_legacy = await _run_rule(RULE_056, rows, protocol_mode="legacy")
    assert raw_legacy.applicability.value == "not_applicable"
    assert raw_legacy.reason_code == "trigger_absent_complete"
    assert reduced_legacy.final_state == "not_applicable"
    assert display_legacy is None

    _, reduced_auto, _ = await _run_rule(RULE_056, rows, protocol_mode="cdm_auto_v1")
    assert reduced_auto.final_state == "data_gap"
    assert reduced_auto.reason_code == "source_readiness_unproven"
    assert reduced_auto.guard_origin_reason_code == "trigger_absent_complete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "excluded_second_order",
    [
        pytest.param(
            _drug_order("ord-cas-cancel", "注射用醋酸卡泊芬净", "2026-06-02 10:30:00", order_status="已撤销"),
            id="cancelled_status",
        ),
        pytest.param(
            _drug_order("ord-cas-void", "注射用醋酸卡泊芬净", "2026-06-02 10:30:00", order_status="已作废"),
            id="voided_status",
        ),
        pytest.param(
            _drug_order(
                "ord-cas-cancel-ts",
                "注射用醋酸卡泊芬净",
                "2026-06-02 10:30:00",
                canceled_datetime="2026-06-02 10:40:00",
            ),
            id="canceled_datetime",
        ),
        pytest.param(
            _drug_order("ord-cas-skin", "注射用醋酸卡泊芬净", "2026-06-02 10:30:00", drug_apply_method="皮试"),
            id="skin_test",
        ),
        pytest.param(
            _drug_order("ord-cas-local", "注射用醋酸卡泊芬净", "2026-06-02 10:30:00", drug_apply_method="滴眼"),
            id="local_route",
        ),
    ],
)
async def test_05_01_04_second_key_drug_excluded_does_not_trigger(
    excluded_second_order: dict[str, Any],
) -> None:
    rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": (
            _drug_order("ord-lin", "利奈唑胺葡萄糖注射液", "2026-06-02 10:00:00"),
            excluded_second_order,
        ),
        "labtest_master": _pre_drug_culture_rows(),
        "evaluation_context.horizon": BASE_HORIZON,
    }

    raw_legacy, reduced_legacy, display_legacy = await _run_rule(RULE_056, rows, protocol_mode="legacy")
    assert raw_legacy.applicability.value == "not_applicable"
    assert raw_legacy.reason_code == "trigger_absent_complete"
    assert reduced_legacy.final_state == "not_applicable"
    assert display_legacy is None

    _, reduced_auto, _ = await _run_rule(RULE_056, rows, protocol_mode="cdm_auto_v1")
    assert reduced_auto.final_state == "data_gap"
    assert reduced_auto.reason_code == "source_readiness_unproven"
    assert reduced_auto.guard_origin_reason_code == "trigger_absent_complete"


@pytest.mark.asyncio
async def test_05_01_04_active_reference_catalog_custom_key_drugs_trigger() -> None:
    import sqlalchemy as sa
    from sqlalchemy.orm import sessionmaker

    engine = sa.create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sa.pool.StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                """
                CREATE TABLE sync_config_registry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    namespace TEXT NOT NULL,
                    config_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    version INTEGER DEFAULT 1,
                    updated_by TEXT,
                    source TEXT,
                    change_reason TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(namespace, config_key)
                )
                """
            )
        )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    catalog_svc.upsert_catalog_item(
        IDENTITY[0],
        catalog_svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
        {"name": "院内重点药甲", "category": "测试类", "aliases": ["测试甲针"]},
        actor_id="test-actor",
        session_factory=factory,
    )
    catalog_svc.upsert_catalog_item(
        IDENTITY[0],
        catalog_svc.CATALOG_KEY_KEY_ANTIMICROBIAL,
        {"name": "院内重点药乙", "category": "测试类", "aliases": ["测试乙针"]},
        actor_id="test-actor",
        session_factory=factory,
    )
    frozen_snapshot = catalog_svc.capture_catalog_snapshots_for_institutes(
        [IDENTITY[0]], session_factory=factory
    )
    task_filters = {catalog_svc.LX0609_REFERENCE_CATALOGS_FILTER_KEY: frozen_snapshot}
    rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": (
            _drug_order("ord-ca", "测试甲针 500mg", "2026-06-02 10:00:00"),
            _drug_order("ord-cb", "测试乙针 200mg", "2026-06-02 10:30:00"),
        ),
        "labtest_master": _pre_drug_culture_rows(),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    try:
        with catalog_svc.activate_task_reference_catalogs(task_filters, IDENTITY[0]):
            assert all(antimicrobial_names_in(row) == () for row in rows["inpat_drug_order"])
            _, reduced_legacy, display = await _run_rule(RULE_056, rows, protocol_mode="legacy")
            _, reduced_auto, _ = await _run_rule(RULE_056, rows, protocol_mode="cdm_auto_v1")
    finally:
        engine.dispose()
    assert reduced_legacy.final_state == "compliant"
    assert reduced_auto.final_state == "compliant"
    assert display == {
        "verification_kind": "key_antimicrobial_specimen_check",
        "key_drug_count": 2,
        "specimen_before_first_order": True,
    }


@pytest.mark.asyncio
async def test_05_01_04_existing_general_key_combo_unchanged() -> None:
    orders = (
        _drug_order("ord-m", "注射用美罗培南", "2026-06-02 10:00:00"),
        _drug_order("ord-v", "注射用盐酸万古霉素", "2026-06-02 10:30:00"),
    )
    pre_rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": orders,
        "labtest_master": _pre_drug_culture_rows(),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    _, reduced_pre_legacy, _ = await _run_rule(RULE_056, pre_rows, protocol_mode="legacy")
    _, reduced_pre_auto, _ = await _run_rule(RULE_056, pre_rows, protocol_mode="cdm_auto_v1")
    assert reduced_pre_legacy.final_state == "compliant"
    assert reduced_pre_auto.final_state == "compliant"

    post_rows = {
        **pre_rows,
        "labtest_master": (
            {
                "test_id": "T-POST-MV",
                "labtest_subject": "血培养及药敏",
                "request_datetime": "2026-06-02 14:00:00",
                "sample_datetime": "2026-06-02 15:00:00",
            },
        ),
    }
    _, reduced_post_legacy, _ = await _run_rule(RULE_056, post_rows, protocol_mode="legacy")
    _, reduced_post_auto, _ = await _run_rule(RULE_056, post_rows, protocol_mode="cdm_auto_v1")
    assert reduced_post_legacy.final_state == "non_compliant"
    assert reduced_post_auto.final_state == "data_gap"
    assert reduced_post_auto.reason_code == "source_readiness_unproven"
    assert reduced_post_auto.guard_origin_reason_code == "requirement_violated"


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["legacy", "cdm_auto_v1"])
async def test_05_01_04_unlinked_pathogen_item_without_matching_master_returns_data_gap(
    protocol_mode: str,
) -> None:
    """Codex 复审反例：明细已识别血培养(test_id=CULTURE)，主表仅有血常规(test_id=OTHER)。

    不能把无法确定采样时间的血培养判为“用药前未送检”，也不得生成 specimen_before_first_order=false。
    """
    rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": _linezolid_caspofungin_orders(),
        "labtest_master": (
            {
                "test_id": "OTHER",
                "labtest_subject": "血常规",
                "request_datetime": "2026-06-02 08:00:00",
                "sample_datetime": "2026-06-02 08:30:00",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "CULTURE",
                "lab_item_name": "血培养及药敏",
                "result": "培养中",
                "report_datetime": "2026-06-03 10:00:00",
            },
        ),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    raw, reduced, display = await _run_rule(RULE_056, rows, protocol_mode=protocol_mode)
    assert raw.evidence_state.value == "data_gap"
    assert raw.reason_code == "authoritative_time_missing"
    assert reduced.final_state == "data_gap"
    assert reduced.reason_code == "authoritative_time_missing"
    assert display is None


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["legacy", "cdm_auto_v1"])
async def test_05_01_04_unkeyed_pathogen_item_without_pre_specimen_returns_data_gap(
    protocol_mode: str,
) -> None:
    """明细已识别血培养但缺 test_id 时，同样无法关联主表采样时间，返回受控待核且无缺陷展示。"""
    rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": _linezolid_caspofungin_orders(),
        "labtest_master": (
            {
                "test_id": "OTHER",
                "labtest_subject": "血常规",
                "request_datetime": "2026-06-02 08:00:00",
                "sample_datetime": "2026-06-02 08:30:00",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "",
                "lab_item_name": "血培养及药敏",
                "result": "阴性",
                "report_datetime": "2026-06-03 10:00:00",
            },
        ),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    raw, reduced, display = await _run_rule(RULE_056, rows, protocol_mode=protocol_mode)
    assert raw.evidence_state.value == "data_gap"
    assert raw.reason_code == "authoritative_time_missing"
    assert reduced.final_state == "data_gap"
    assert reduced.reason_code == "authoritative_time_missing"
    assert display is None


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["legacy", "cdm_auto_v1"])
async def test_05_01_04_unlinked_pathogen_item_still_compliant_when_another_linked_pre_culture_exists(
    protocol_mode: str,
) -> None:
    """正对照：即使有一条未关联主表的培养明细，只要另有一份明确在用药前采样的培养，仍应认可合规。"""
    rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": _linezolid_caspofungin_orders(),
        "labtest_master": (
            {
                "test_id": "OTHER",
                "labtest_subject": "血常规",
                "request_datetime": "2026-06-02 08:00:00",
                "sample_datetime": "2026-06-02 08:30:00",
            },
            {
                "test_id": "CULTURE-PRE",
                "labtest_subject": "需氧血培养",
                "request_datetime": "2026-06-02 08:10:00",
                "sample_datetime": "2026-06-02 09:00:00",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "CULTURE-UNLINKED",
                "lab_item_name": "痰培养及药敏",
                "result": "未见致病菌",
                "report_datetime": "2026-06-04 10:00:00",
            },
            {
                "test_id": "CULTURE-PRE",
                "lab_item_name": "需氧血培养",
                "result": "阴性",
                "report_datetime": "2026-06-04 12:00:00",
            },
        ),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    raw, reduced, display = await _run_rule(RULE_056, rows, protocol_mode=protocol_mode)
    assert raw.qc_direction.value == "satisfied"
    assert raw.reason_code == "requirement_satisfied"
    assert reduced.final_state == "compliant"
    assert reduced.reason_code == "requirement_satisfied"
    assert display == {
        "verification_kind": "key_antimicrobial_specimen_check",
        "key_drug_count": 2,
        "specimen_before_first_order": True,
    }


@pytest.mark.asyncio
async def test_05_01_06_control_remains_isolated_from_05_01_04_fix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(tmp_path / "freeze_058"))

    # 对照 1：同样只有利奈唑胺 + 卡泊芬净（不在特殊级抗菌药目录），05-01-06 仍不触发且 0 次模型调用
    non_special_rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": _linezolid_caspofungin_orders(),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    stub_unused = _StubSpecialApprovalClient({})
    raw_legacy, reduced_legacy, _ = await _run_rule(
        RULE_058, non_special_rows, protocol_mode="legacy", llm_client=stub_unused
    )
    _, reduced_auto, _ = await _run_rule(
        RULE_058, non_special_rows, protocol_mode="cdm_auto_v1", llm_client=stub_unused
    )
    assert stub_unused.call_count == 0
    assert raw_legacy.applicability.value == "not_applicable"
    assert reduced_legacy.final_state == "not_applicable"
    assert reduced_auto.final_state == "data_gap"
    assert reduced_auto.reason_code == "source_readiness_unproven"

    # 对照 2：特殊使用级抗菌药（美罗培南）+ 感染科主任医师同意会诊，05-01-06 仍正常判合规
    quote = "同意使用特殊级抗菌药物美罗培南抗感染治疗。"
    special_rows = {
        "inpat_registration": BASE_REG,
        "inpat_drug_order": (_drug_order("ord-sp", "注射用美罗培南", "2026-06-02 10:00:00"),),
        "consultation_record": (
            {
                "document_id": "consult-auth",
                "record_time": "2026-06-02 09:30:00",
                "document_title": "感染科会诊记录",
                "record_content": f"感染科李主任医师会诊意见：{quote}",
            },
        ),
        "evaluation_context.horizon": BASE_HORIZON,
    }
    stub_auth = _StubSpecialApprovalClient({"美罗培南": quote})
    _, reduced_sp_legacy, _ = await _run_rule(
        RULE_058, special_rows, protocol_mode="legacy", llm_client=stub_auth
    )
    _, reduced_sp_auto, _ = await _run_rule(
        RULE_058, special_rows, protocol_mode="cdm_auto_v1", llm_client=stub_auth
    )
    assert stub_auth.call_count == 1  # 第二次命中冻结缓存
    assert reduced_sp_legacy.final_state == "compliant"
    assert reduced_sp_auto.final_state == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["legacy", "cdm_auto_v1"])
@pytest.mark.parametrize("late", [False, True])
async def test_material_review_specimen_binds_exact_sources_without_inferring_omission(protocol_mode, late):
    from app.services.material_review import material_review

    sample = dict(_pre_drug_culture_rows()[0])
    if late:
        sample.update(request_datetime="2026-06-02 14:00:00", sample_datetime="2026-06-02 15:00:00")
    with material_review():
        raw, reduced, display = await _run_rule(RULE_056, {
            "inpat_registration": BASE_REG,
            "inpat_drug_order": _linezolid_caspofungin_orders(),
            "labtest_master": (sample,),
            "evaluation_context.horizon": BASE_HORIZON,
        }, protocol_mode=protocol_mode)
    assert len(set(raw.fact_refs)) == 3
    assert reduced.final_state == ("data_gap" if late else "compliant")
    assert (display is None) == late


@pytest.mark.asyncio
@pytest.mark.parametrize("status,when,expected", [
    ("已作废", "2026-06-02 09:30:00", "data_gap"),
    ("有效", "2026-06-04 09:30:00", "data_gap"),
    ("有效", "2026-06-02 09:30:00", "compliant"),
])
async def test_material_review_special_approval_only_uses_valid_timely_support(
    status, when, expected, monkeypatch, tmp_path,
):
    from app.services.material_review import material_review

    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(tmp_path))
    quote = "同意使用特殊级抗菌药物美罗培南抗感染治疗。"
    stub = _StubSpecialApprovalClient({"美罗培南": quote})
    with material_review():
        _, reduced, _ = await _run_rule(RULE_058, {
            "inpat_registration": BASE_REG,
            "inpat_drug_order": (_drug_order("ord-sp", "注射用美罗培南", "2026-06-02 10:00:00"),),
            "consultation_record": ({
                "document_id": "consult-auth", "record_time": when, "document_status": status,
                "document_title": "感染科会诊记录", "record_content": f"感染科李主任医师会诊意见：{quote}",
            },),
            "evaluation_context.horizon": BASE_HORIZON,
        }, protocol_mode="legacy", llm_client=stub)
    assert reduced.final_state == expected
    assert stub.call_count == int(status != "已作废")
    if status == "有效" and expected == "data_gap":
        from app.services.luxian_0609.customer_renderer import render_luxian_0609_customer_result

        result = render_luxian_0609_customer_result(decision=reduced)
        assert result["reason_code"] == "positive_assertion_not_explicit"
        assert "已见用药24小时后" in result["evidence"]
        assert "超出" not in result["suggestion"]


@pytest.mark.asyncio
@pytest.mark.parametrize("daily_available", [False, True])
async def test_material_review_effect_clinical_record_combines_daily_and_senior_once(
    daily_available, monkeypatch, tmp_path,
):
    from app.services.material_review import material_review
    from antimicrobial_effect_test_support import FrozenAntimicrobialEffectClient

    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(tmp_path))
    rows = ({"document_id": "E1", "record_time": "2026-06-04 10:00:00",
             "record_content": "美罗培南疗效评价：有效；安全性评价：未见药物不良反应。"},)
    with material_review():
        raw, reduced, display = await _run_rule("LX0609-05-01-03", {
            "inpat_registration": BASE_REG,
            "inpat_drug_order": (_drug_order("ord-sp", "注射用美罗培南", "2026-06-02 10:00:00"),),
            "daily_course_record": rows if daily_available else (),
            "senior_course_record": rows,
            "evaluation_context.horizon": BASE_HORIZON,
        }, source_states={} if daily_available else {"daily_course_record": "unavailable"},
           protocol_mode="cdm_auto_v1", llm_client=FrozenAntimicrobialEffectClient())
    assert reduced.final_state == "compliant"
    assert display["effect_evaluation_intervals"] == [48.0]
    assert len(set(raw.fact_refs)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [
    ("撤回", "not_applicable"), ("已撤回", "not_applicable"), ("已撤销", "not_applicable"),
    ("已作废", "not_applicable"), ("未执行", "not_applicable"),
    ("停止", "compliant"), ("已停止", "compliant"), ("已停用", "compliant"),
])
async def test_effect_withdrawn_order_does_not_trigger_evaluation(status, expected, monkeypatch, tmp_path):
    from test_qc_poc_material_to_verdict import EFFECT, SemanticDouble, course_rows, exercise

    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(tmp_path))
    rows = course_rows("C01")
    rows["inpat_drug_order"][0]["order_status"] = status
    client = SemanticDouble("C01")
    result = (await exercise((EFFECT,), rows, client))[EFFECT]
    assert result["status"] == expected
    assert len(client.prompts) == int(expected == "compliant")


@pytest.mark.asyncio
@pytest.mark.parametrize("gap,expected", [
    ("sample", "无法确认病原学标本采样时间"),
    ("order", "无法确认重点抗菌药物首次用药起点"),
    ("conflict", "申请在用药前，采样在用药后"),
    ("late", "仅见用药后的病原学采样"),
])
async def test_05_01_04_gap_identifies_time_without_substituting_request(gap, expected):
    from app.services.material_review import material_review
    from app.services.luxian_0609.customer_renderer import render_luxian_0609_customer_result

    orders = _linezolid_caspofungin_orders()
    if gap == "order":
        orders[0].update(planned_start_datetime=None, prescribed_datetime=None, order_datetime=None)
    row = {
        "test_id": "T1", "labtest_subject": "血培养",
        "request_datetime": "2026-06-02 13:00:00" if gap == "late" else "2026-06-02 08:00:00",
        "sample_datetime": "" if gap == "sample" else "2026-06-02 14:00:00",
    }
    with material_review():
        _, reduced, _ = await _run_rule(RULE_056, {
            "inpat_registration": BASE_REG,
            "inpat_drug_order": orders,
            "labtest_master": (row,),
            "evaluation_context.horizon": BASE_HORIZON,
        }, protocol_mode="cdm_auto_v1")
    assert reduced.final_state == "data_gap"
    result = render_luxian_0609_customer_result(decision=reduced)
    assert expected in result["findings"]
    from app.services.luxian_0609.customer_renderer import data_gap_customer_message
    assert data_gap_customer_message(
        rule_id=RULE_056, reason_code=reduced.reason_code, missing_sources=[]
    ) == result["evidence"]
    assert "缺少重点抗菌药物医嘱开立时间或病原学送检申请时间" not in str(result)


@pytest.mark.asyncio
async def test_05_01_06_real_candidate_limit_does_not_claim_late_special_approval(monkeypatch):
    from app.services.material_review import material_review
    from app.services.luxian_0609.customer_renderer import render_luxian_0609_customer_result
    from app.services.luxian_0609.extended_document import antimicrobial_order_reason

    monkeypatch.setattr(antimicrobial_order_reason, "MAX_DOCUMENTS", 1)
    quote = "同意使用特殊级抗菌药物美罗培南抗感染治疗。"
    stub = _StubSpecialApprovalClient({"美罗培南": quote})
    with material_review():
        _, reduced, _ = await _run_rule(RULE_058, {
            "inpat_registration": BASE_REG,
            "inpat_drug_order": (_drug_order("ord-sp", "注射用美罗培南", "2026-06-02 10:00:00"),),
            "consultation_record": tuple({
                "document_id": f"consult-{n}", "record_time": f"2026-06-02 09:{n}0:00",
                "document_title": "感染科会诊记录", "record_content": f"感染科李主任医师会诊意见：{quote}",
            } for n in (1, 2)),
            "evaluation_context.horizon": BASE_HORIZON,
        }, protocol_mode="cdm_auto_v1", llm_client=stub)
    result = render_luxian_0609_customer_result(decision=reduced)
    assert result["reason_code"] == "candidate_scope_incomplete"
    assert "超过单次核对上限" in result["evidence"]
    assert "24小时后" not in result["evidence"]
    assert stub.call_count == 0
