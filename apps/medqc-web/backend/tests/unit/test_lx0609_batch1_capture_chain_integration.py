"""LX0609 生产形态取材链集成验收测试（隔离 SQLite `ATTACH ':memory:' AS cdm` + 真实 cdm-auto-v1）。

本测试文件严格对齐 `app/database/models/cdm.py` 真实 ORM 物理列集合（直接从 ORM 表定义派生，
不含任何 D 类虚构列，且 `discharge_record_diagnosis` 与生产一致默认缺表），沿真实取材与执行链验证
三条修改规则（LX0609-09-01-02、LX0609-08-01-05、LX0609-12-01-01）：

  物理 cdm.* 表（SQLite ATTACH ':memory:' AS cdm）
    -> case_material_capture.capture (真实 bundles/assembly.select_capture_records + material_document_sql_filter)
    -> case-material-v1 + cdm-auto-v1 (全部主备来源 coverage=unknown / can_judge_clinical_absence=False)
    -> case_material_snapshot.activate (冻结快照激活，断绝实时查库)
    -> build_luxian_0609_evidence_read_session (真实 source_evidence_reader.read_luxian_0609_snapshot_source_rows)
    -> 原生规则执行器 (09-01-02 v2 / 08-01-05 阶段 A / 12-01-01)
    -> bind_and_reduce_luxian_0609_rule_decisions
    -> aggregate_luxian_0609_results(canonical)
    -> envelope_item_from_rule_result（医生端展示文案与脱敏 source_ref）

注：本测试验证程序取材链、协议合同、引文校验与门控归约；不调用真实模型，不以模型替身证明真实 LLM 语义能力。
"""

from __future__ import annotations

from contextlib import nullcontext
from inspect import isawaitable
import json
import os
from typing import Any, Mapping, Sequence
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text

from app.database import clinical_connection as clinical
from app.database.models import cdm as cdm_models
from app.services import (
    automatic_material_scope as auto_scope,
    case_material_capture as capture,
    case_material_snapshot as material,
    cdm_publication_evidence,
    clinical_source_contract,
    daily_material_projection as daily_proj,
    primary_material_projection as primary_proj,
)
from app.services.bundles import assembly
from app.services.luxian_0609 import source_evidence_reader as reader
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document import discharge_course_stages as dc_stages
from app.services.luxian_0609.extended_document.discharge_course_content import (
    RULE_ID as RULE_080105,
    SCHEMA as DC_SCHEMA,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.rescue_record_completeness import (
    RESCUE_COMPLETENESS_RULE_ID as RULE_090102,
    _eligible_body_sentence_spans,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
from app.services.qc_workspace.canonical_result_store import envelope_item_from_rule_result
from app.services.sichuan_qc_service import SichuanQCService


RULE_120101 = "LX0609-12-01-01"
IDENTITY = ("INST-INT", "PAT-INT", "VISIT-INT")

# 直接从生产 CDM ORM（app/database/models/cdm.py）生成真实物理列集合，确保 100% 列一致；
# 注意：真实 CDM 中不存在 discharge_record_diagnosis 物理表（缺表由父出院记录正文派生诊断）。
_ORM_TABLE_MODELS = (
    cdm_models.PatientInformation,
    cdm_models.InpatRegistration,
    cdm_models.AdmissionRecord,
    cdm_models.FirstCourseRecord,
    cdm_models.DischargeRecord,
    cdm_models.RescueRecord,
    cdm_models.SurgeryRecord,
    cdm_models.PathologyExamReport,
    cdm_models.BloodtransRecord,
    cdm_models.TransferOutRecord,
    cdm_models.TransferInRecord,
    cdm_models.CrisisValueRecord,
    cdm_models.DeathRecord,
    cdm_models.InpatNondrugOrder,
)
CDM_PHYSICAL_SCHEMAS: dict[str, tuple[str, ...]] = {
    model.__tablename__: tuple(col.name for col in model.__table__.columns)
    for model in _ORM_TABLE_MODELS
}

RESCUE_SNIPPETS = {
    "condition_change": "病情变化：患者突发呼吸困难，血氧饱和度降至78%。",
    "rescue_time": "抢救时间：2026-12-05 09:30。",
    "rescue_measures": "抢救措施：立即给予高流量吸氧、静脉推注甲强龙40mg并持续心电监护。",
    "rescue_outcome": "抢救结果：20分钟后呼吸困难明显缓解，生命体征平稳。",
    "participant_names": "参加医务人员姓名：张测试。",
    "participant_titles": "参加医务人员专业技术职称：主治医师。",
}
DC_TEXT = "入院后予头孢曲松抗感染治疗。发热消退，咳嗽较前减轻。出院时体温正常、能自主活动。"
# 正文真实缺少病情演变（仅记录抗感染治疗、完善辅助检查与出院转归），避免正例自相矛盾。
DC_TEXT_NO_EVOLUTION = "入院后予头孢曲松2.0g静滴抗感染治疗5天。住院期间完善血常规、胸片及肝肾功能检查。出院时体温正常、能自主活动。"
COPY_TEXT = "患者3天前无明显诱因出现咳嗽、咯痰伴发热，最高体温38.6度，外院抗感染效果欠佳，今来我院就诊收住入院。"
DIFF_TEXT = "老年男性，急性起病，咳嗽发热3天，双肺闻及湿啰音，血常规提示白细胞升高，拟社区获得性肺炎收入院。"
DC_BASIS = {
    "treatment": {"present": "已写明抗感染方案", "missing": "未写明诊疗措施"},
    "evolution": {"present": "已写明发热消退演变", "missing": "仅记录用药与辅助检查，未交代病情演变"},
    "outcome": {"present": "已写明出院转归", "missing": "未写明疗效转归"},
}


class _SQLiteCompatConnection:
    def __init__(self, raw_conn):
        self._conn = raw_conn

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execution_options(self, **_kwargs):
        return self

    def begin(self):
        return nullcontext()

    def begin_nested(self):
        return nullcontext()

    def exec_driver_sql(self, sql, *args, **kwargs):
        upper = str(sql).strip().upper()
        if upper.startswith("SET TRANSACTION") or upper.startswith("SET LOCAL"):
            return None
        return self._conn.exec_driver_sql(sql, *args, **kwargs)

    def execute(self, statement, params=None, *args, **kwargs):
        if params is None:
            return self._conn.execute(statement)
        return self._conn.execute(statement, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _SQLiteCompatEngine:
    def __init__(self, engine, raw_conn):
        self._engine = engine
        self._raw_conn = raw_conn

    def connect(self):
        return _SQLiteCompatConnection(self._raw_conn)

    def __getattr__(self, name):
        return getattr(self._engine, name)


def _create_cdm_sqlite(
    tables_data: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    missing_tables: frozenset[str] = frozenset(),
):
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, future=True)
    raw_conn = eng.connect()
    raw_conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS cdm")
    present_tables = set()
    for table_name, cols in CDM_PHYSICAL_SCHEMAS.items():
        if table_name in missing_tables:
            continue
        present_tables.add(table_name)
        col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
        raw_conn.exec_driver_sql(f'CREATE TABLE cdm."{table_name}" ({col_defs})')
        cols_set = set(cols)
        for row in tables_data.get(table_name, ()):
            full: dict[str, Any] = {}
            if "institute_id" in cols_set:
                full["institute_id"] = IDENTITY[0]
            if "patient_id" in cols_set:
                full["patient_id"] = IDENTITY[1]
            if "visit_id" in cols_set:
                full["visit_id"] = IDENTITY[2]
            full.update(row)
            present_cols = [c for c in cols if c in full]
            placeholders = ", ".join(f":{c}" for c in present_cols)
            col_sql = ", ".join(f'"{c}"' for c in present_cols)
            raw_conn.execute(
                text(f'INSERT INTO cdm."{table_name}" ({col_sql}) VALUES ({placeholders})'),
                {c: full[c] for c in present_cols},
            )
    raw_conn.commit()
    return eng, raw_conn, present_tables


def _make_fake_inspector(present_tables: set[str]):
    class _Inspector:
        def has_table(self, name, schema=None):
            return schema == "cdm" and name in present_tables

        def get_columns(self, name, schema=None):
            if schema != "cdm" or name not in present_tables:
                return []
            return [{"name": c} for c in CDM_PHYSICAL_SCHEMAS[name]]

    return _Inspector()


def _dc_payload(
    *,
    missing_by_doc: Mapping[int, str] | None = None,
    event_count: int = 0,
    event_missing_docs: Sequence[int] = (),
):
    missing_map = dict(missing_by_doc or {})
    discharges = [
        {
            "document_index": 1,
            "fields": {
                field: {
                    "state": "missing" if missing_map.get(1) == field else "present",
                    "span_id": None if missing_map.get(1) == field else idx,
                    "conflict_span_id": None,
                    "conflict_kind": "none",
                    "basis": DC_BASIS[field]["missing" if missing_map.get(1) == field else "present"],
                }
                for idx, field in enumerate(dc_stages.FIELDS, 1)
            },
        }
    ]
    events = [
        {
            "event_id": ev_id,
            "matches": [
                {
                    "document_index": 1,
                    "state": "missing" if 1 in event_missing_docs else "present",
                    "span_id": None if 1 in event_missing_docs else 1,
                    "conflict_span_id": None,
                    "conflict_kind": "none",
                }
            ],
        }
        for ev_id in range(1, event_count + 1)
    ]
    return {
        "A": {"schema_version": f"{DC_SCHEMA}-A", "discharges": discharges},
        "C": {"schema_version": f"{DC_SCHEMA}-C", "events": events},
    }


class _StubDCLLM:
    def __init__(self, payloads: Mapping[str, Any] | None = None, *, fail: bool = False, invalid_json: bool = False):
        self.payloads = payloads or _dc_payload()
        self.fail = fail
        self.invalid_json = invalid_json
        self.calls: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs) -> dict[str, Any]:
        self.calls.append(prompt)
        if self.fail:
            raise TimeoutError("synthetic dc timeout")
        if self.invalid_json:
            return {"content": "NOT_JSON", "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        stage = prompt.splitlines()[0][-1]
        return {
            "content": json.dumps(self.payloads[stage], ensure_ascii=False),
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            "response_time": 0.1,
        }


def _sentence_id_for_body(body: str, fragment: str | None = None, *, doc_index: int = 1) -> str | None:
    spans = _eligible_body_sentence_spans(body)
    if not spans:
        return None
    if fragment is not None:
        for sent_index, (_, _, text) in enumerate(spans, start=1):
            if fragment in text:
                return f"D{doc_index}-S{sent_index}"
    for key in ("rescue_measures", "condition_change", "rescue_outcome"):
        snippet = RESCUE_SNIPPETS[key]
        for sent_index, (_, _, text) in enumerate(spans, start=1):
            if snippet in text:
                return f"D{doc_index}-S{sent_index}"
    return f"D{doc_index}-S1"


def _build_rescue_occurrence(
    body: str,
    spec: tuple[str, str | None] | None,
    *,
    doc_index: int = 1,
) -> dict[str, Any]:
    if spec is not None:
        status, fragment = spec
        if status == "unknown":
            return {"status": "unknown", "evidence_sentence_ids": []}
        if status == "not_occurred" and fragment is None:
            return {"status": "not_occurred", "evidence_sentence_ids": []}
        sid = _sentence_id_for_body(body, fragment, doc_index=doc_index)
        return {"status": status, "evidence_sentence_ids": [sid] if sid else []}
    for key in ("rescue_measures", "condition_change", "rescue_outcome"):
        snippet = RESCUE_SNIPPETS[key]
        if snippet in body:
            sid = _sentence_id_for_body(body, snippet, doc_index=doc_index)
            return {"status": "occurred", "evidence_sentence_ids": [sid] if sid else []}
    return {"status": "unknown", "evidence_sentence_ids": []}


class _StubRescueLLM:
    def __init__(
        self,
        snapshot,
        materials,
        *,
        missing_by_id: Mapping[str, Sequence[str]] = (),
        occurred_by_id: Mapping[str, tuple[str, str | None]] = (),
        raw_payload: Mapping[str, Any] | None = None,
        fail: bool = False,
        invalid_json: bool = False,
    ):
        self.fail = fail
        self.invalid_json = invalid_json
        self.calls: list[str] = []
        if raw_payload is not None:
            self.payload = raw_payload
            return
        items = []
        missing_map = dict(missing_by_id or {})
        occurred_map = dict(occurred_by_id or {})
        try:
            doc_rows = materials.document_rows("rescue_record", snapshot=snapshot)
        except Exception:
            doc_rows = ()
        candidate_index = 0
        for ref, row in doc_rows:
            body = row.get("record_content") or ""
            doc_id = str(row.get("document_id") or "").strip()
            if not body.strip() or not doc_id or not _eligible_body_sentence_spans(body):
                continue
            candidate_index += 1
            occurrence = _build_rescue_occurrence(body, occurred_map.get(doc_id), doc_index=candidate_index)
            fields = {}
            for key, quote in RESCUE_SNIPPETS.items():
                if key in missing_map.get(doc_id, ()):
                    fields[key] = {"state": "absent", "start": 0, "end": len(body), "quote": None}
                elif quote in body:
                    start = body.index(quote)
                    fields[key] = {"state": "present", "start": start, "end": start + len(quote), "quote": quote}
                else:
                    fields[key] = {"state": "absent", "start": 0, "end": len(body), "quote": None}
            items.append({"document_ref": ref, "rescue_occurred": occurrence, "fields": fields})
        self.payload = {"schema_version": "lx0609-rescue-content-v3", "documents": items}

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs) -> dict[str, Any]:
        self.calls.append(prompt)
        if self.fail:
            raise TimeoutError("synthetic rescue timeout")
        if self.invalid_json:
            return {"content": "{bad", "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        return {
            "content": json.dumps(self.payload, ensure_ascii=False),
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            "response_time": 0.1,
        }


async def _run_production_capture_chain(
    *,
    rule_id: str,
    tables_data: Mapping[str, Sequence[Mapping[str, Any]]],
    missing_tables: frozenset[str] = frozenset(),
    dc_payload: Mapping[str, Any] | None = None,
    rescue_missing_by_id: Mapping[str, Sequence[str]] = (),
    rescue_occurred_by_id: Mapping[str, tuple[str, str | None]] = (),
    raw_rescue_payload: Mapping[str, Any] | None = None,
    llm_fail: bool = False,
    llm_invalid_json: bool = False,
):
    """沿真实生产 SQLite cdm.* -> capture -> cdm-auto-v1 -> snapshot -> rule -> envelope 全链执行。"""
    base_tables: dict[str, list[dict[str, Any]]] = {
        "patient_information": [{"name": "合成患者", "sex": "男"}],
        "inpat_registration": [
            {
                "admission_datetime": "2026-12-01 09:00:00",
                "discharge_datetime": "2026-12-08 10:00:00",
                "inpat_no": "INP-INT-01",
                "update_time": "2026-12-08 10:00:00",
            }
        ],
    }
    for key, rows in tables_data.items():
        base_tables[key] = [dict(r) for r in rows]

    eng, raw_conn, present_tables = _create_cdm_sqlite(base_tables, missing_tables=missing_tables)
    compat_engine = _SQLiteCompatEngine(eng, raw_conn)
    fake_inspector = _make_fake_inspector(present_tables)
    fake_report = {
        "read_only": True,
        "account_read_only": True,
        "dependencies": [{"table": t, "status": "structure_ready"} for t in present_tables],
    }
    env_overrides = {
        "QC_PRIMARY_FOUR_MATERIAL_ENABLED": "false",
        "QC_DAILY_MATERIAL_ENABLED": "false",
    }

    if hasattr(assembly._get_table_columns, "cache_clear"):
        assembly._get_table_columns.cache_clear()

    try:
        with (
            patch.dict(os.environ, env_overrides, clear=False),
            patch.object(clinical, "configured", return_value=True),
            clinical.selected({"id": "independent_cdm", "binding": "synthetic-cdm-sqlite"}),
            patch.object(assembly, "_source_engine", return_value=compat_engine),
            patch.object(assembly, "engine", compat_engine),
            patch.object(
                assembly,
                "_get_table_columns",
                side_effect=lambda schema, table: list(CDM_PHYSICAL_SCHEMAS.get(table, ())) if table in present_tables else [],
            ),
            patch.object(reader.bundle_assembly, "engine", compat_engine),
            patch.object(
                reader.bundle_assembly,
                "_get_table_columns",
                side_effect=lambda schema, table: list(CDM_PHYSICAL_SCHEMAS.get(table, ())) if table in present_tables else [],
            ),
            patch.object(reader, "_case_source_schema", return_value="cdm"),
            patch.object(clinical_source_contract, "inspect_source", return_value=fake_report),
            patch.object(
                cdm_publication_evidence,
                "read_publication",
                return_value={"status": "metadata_unavailable", "rows": {}},
            ),
            patch.object(capture, "inspect", return_value=fake_inspector),
            patch.object(SichuanQCService, "_resolve_primary_diagnosis_context", return_value=None),
            patch.object(primary_proj, "capture_into", return_value=None),
            patch.object(daily_proj, "read_manifest", return_value=None),
        ):
            captured = capture.capture(identity=IDENTITY)
            assert captured["automatic_material"]["protocol"] == "cdm-auto-v1"
            for checked_src in ("discharge_record", "rescue_record", "admission_record", "first_course_record"):
                src_meta = captured["automatic_material"]["sources"][checked_src]
                assert src_meta["coverage"] == "unknown"
                assert src_meta["can_judge_clinical_absence"] is False

            with material.activate(captured):
                for checked_src in ("discharge_record", "rescue_record", "admission_record"):
                    active_meta = auto_scope.source_scope(checked_src)
                    assert active_meta is not None
                    assert active_meta["protocol"] == "cdm-auto-v1"
                    assert active_meta["coverage"] == "unknown"
                    assert active_meta["can_judge_clinical_absence"] is False

                session = build_luxian_0609_evidence_read_session(
                    selected_rule_ids=(rule_id,),
                    institute_id=IDENTITY[0],
                    patient_id=IDENTITY[1],
                    visit_id=IDENTITY[2],
                    source_schema="cdm",
                    created_at="2026-12-09T12:00:00+08:00",
                    evaluation_as_of_date="2026-12-09",
                )
                snapshot = session.snapshot
                materials = session.materials

                if rule_id == RULE_090102:
                    llm = _StubRescueLLM(
                        snapshot,
                        materials,
                        missing_by_id=rescue_missing_by_id,
                        occurred_by_id=rescue_occurred_by_id,
                        raw_payload=raw_rescue_payload,
                        fail=llm_fail,
                        invalid_json=llm_invalid_json,
                    )
                    executed = execute_luxian_0609_native_basic_timeliness(
                        rule_ids=(RULE_090102,),
                        decision_rule_ids=(RULE_090102,),
                        evidence_payload=None,
                        evidence_snapshot=snapshot,
                        evidence_materials=materials,
                        llm_client=llm,
                    )
                    if isawaitable(executed):
                        executed = await executed
                    stub_calls = len(llm.calls)
                elif rule_id == RULE_080105:
                    llm = _StubDCLLM(dc_payload, fail=llm_fail, invalid_json=llm_invalid_json)
                    executed = await execute_luxian_0609_native_extended_document_rules(
                        rule_ids=(RULE_080105,),
                        decision_rule_ids=(RULE_080105,),
                        evidence_snapshot=snapshot,
                        evidence_materials=materials,
                        llm_client=llm,
                    )
                    stub_calls = len(llm.calls)
                elif rule_id == RULE_120101:
                    executed = await execute_luxian_0609_native_course_quality_rules(
                        rule_ids=(RULE_120101,),
                        decision_rule_ids=(RULE_120101,),
                        wrapper_rules=[get_luxian_0609_rule(RULE_120101)],
                        evidence_payload=None,
                        llm_client=None,
                        evidence_snapshot=snapshot,
                        evidence_materials=materials,
                    )
                    stub_calls = 0
                else:
                    raise AssertionError(f"unexpected rule_id: {rule_id}")

                [raw] = executed.decisions
                [reduced] = bind_and_reduce_luxian_0609_rule_decisions(
                    decisions=(raw,),
                    expected_rule_ids=(rule_id,),
                    snapshot=snapshot,
                    evidence_materials=materials,
                )
                finalized = finalize_luxian_0609_reduced_customer_result(
                    decision=reduced,
                    raw_customer_display_facts=dict(executed.customer_display_facts).get(rule_id),
                    evidence_snapshot=snapshot,
                    evidence_materials=materials,
                )
                [canonical] = aggregate_luxian_0609_results(
                    wrapper_rules=[get_luxian_0609_rule(rule_id)],
                    execution_results=[],
                    reduced_decisions=(),
                    canonical_results=(finalized,),
                    delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
                )
                envelope = envelope_item_from_rule_result(
                    canonical,
                    hmac_key="synthetic-test-hmac-key",
                )
                return {
                    "captured": captured,
                    "snapshot": snapshot,
                    "materials": materials,
                    "raw": raw,
                    "reduced": reduced,
                    "canonical": canonical,
                    "envelope": envelope,
                    "llm_call_count": executed.llm_call_count,
                    "stub_calls": stub_calls,
                }
    finally:
        raw_conn.close()
        eng.dispose()


def _rescue_body(*, missing: Sequence[str] = ()) -> str:
    return "\n".join(val for key, val in RESCUE_SNIPPETS.items() if key not in missing)


# ===========================================================================
# A. LX0609-09-01-02 生产形态取材链全场景集成验收（含第四轮 3 反例 + 1 反向对照）
# ===========================================================================


@pytest.mark.asyncio
async def test_integration_090102_valid_defect_compliant_and_safety_scenarios():
    # 1. 真实有效正向内容缺陷（v2 单次调用，occurred + 缺专业技术职称）
    res_defect = await _run_production_capture_chain(
        rule_id=RULE_090102,
        tables_data={
            "rescue_record": [
                {
                    "document_id": "R-INT-DEF",
                    "document_title": "抢救记录",
                    "document_status": "Save",
                    "record_datetime": "2026-12-05 10:00:00",
                    "record_content": _rescue_body(missing=("participant_titles",)),
                }
            ]
        },
        rescue_missing_by_id={"R-INT-DEF": ("participant_titles",)},
        rescue_occurred_by_id={"R-INT-DEF": ("occurred", RESCUE_SNIPPETS["rescue_measures"])},
    )
    assert res_defect["raw"].evaluator_version == "lx0609-rescue-content-v3"
    assert len(res_defect["raw"].positive_document_refs) == 1
    assert res_defect["reduced"].final_state.value == "non_compliant"
    assert res_defect["envelope"]["status"] == "non_compliant"
    assert len(res_defect["envelope"]["evidence"]) == 1
    assert res_defect["envelope"]["evidence"][0]["source_ref"].startswith("src_")
    assert res_defect["llm_call_count"] == res_defect["stub_calls"] == 1
    assert "专业技术职称" in str(res_defect["envelope"].get("conclusion") or "")

    # 2a. SQL 层前置过滤 “已作废”
    res_sql_void = await _run_production_capture_chain(
        rule_id=RULE_090102,
        tables_data={
            "rescue_record": [
                {
                    "document_id": "R-SQL-VOID",
                    "document_title": "抢救记录",
                    "document_status": "已作废",
                    "record_datetime": "2026-12-05 10:00:00",
                    "record_content": _rescue_body(missing=("participant_titles",)),
                }
            ]
        },
    )
    assert res_sql_void["captured"]["tables"]["rescue_record"] == []
    assert res_sql_void["envelope"]["status"] == "data_gap"
    assert res_sql_void["llm_call_count"] == 0

    # 2b. 第三/四轮全部 5 项非发生抢救反例（经单次 LLM v2 返回 not_occurred 后均保持 data_gap，绝不报缺六项）
    for cancel_body, quote in (
        ("未进行抢救。", "未进行抢救。"),
        ("本次抢救已取消。", "本次抢救已取消。"),
        ("患者生命体征平稳。本次未抢救。", "本次未抢救。"),
        ("未予肾上腺素。", "未予肾上腺素。"),
        ("拟予心电监护。", "拟予心电监护。"),
    ):
        res_cancel = await _run_production_capture_chain(
            rule_id=RULE_090102,
            tables_data={
                "rescue_record": [
                    {
                        "document_id": "R-INT-CAN",
                        "document_title": "抢救记录",
                        "document_status": "Save",
                        "record_datetime": "2026-12-05 10:00:00",
                        "record_content": cancel_body,
                    }
                ]
            },
            rescue_missing_by_id={"R-INT-CAN": tuple(RESCUE_SNIPPETS)},
            rescue_occurred_by_id={"R-INT-CAN": ("not_occurred", quote)},
        )
        assert res_cancel["raw"].positive_document_refs == ()
        assert res_cancel["envelope"]["status"] == "data_gap"
        assert res_cancel["llm_call_count"] == res_cancel["stub_calls"] == 1
        assert "缺少" not in str(res_cancel["envelope"].get("conclusion") or "")

    # 2c. 第四轮反向对照：“已实施抢救，抢救无效。”不被正则拦截，经单次 LLM v2 正常进入完整性判定
    res_reverse = await _run_production_capture_chain(
        rule_id=RULE_090102,
        tables_data={
            "rescue_record": [
                {
                    "document_id": "R-INT-REV",
                    "document_title": "抢救记录",
                    "document_status": "Save",
                    "record_datetime": "2026-12-05 10:00:00",
                    "record_content": "已实施抢救，抢救无效。",
                }
            ]
        },
        rescue_missing_by_id={"R-INT-REV": ("condition_change", "rescue_time", "rescue_measures", "participant_names", "participant_titles")},
        rescue_occurred_by_id={"R-INT-REV": ("occurred", "已实施抢救")},
    )
    assert res_reverse["llm_call_count"] == res_reverse["stub_calls"] == 1
    assert res_reverse["envelope"]["status"] == "non_compliant"
    assert len(res_reverse["raw"].positive_document_refs) == 1

    # 3. 空壳/模板文书（模型前终止，0 调用）
    res_tpl = await _run_production_capture_chain(
        rule_id=RULE_090102,
        tables_data={
            "rescue_record": [
                {"document_id": "R-TPL", "document_title": "抢救记录", "record_datetime": "2026-12-05 10:00:00", "record_content": "请输入病历内容"}
            ]
        },
    )
    assert res_tpl["envelope"]["status"] == "data_gap"
    assert res_tpl["llm_call_count"] == 0

    # 4. 单篇正文截断（[截断]，模型前终止，0 调用）
    res_single_trunc = await _run_production_capture_chain(
        rule_id=RULE_090102,
        tables_data={
            "rescue_record": [
                {
                    "document_id": "R-TR",
                    "document_title": "抢救记录",
                    "record_datetime": "2026-12-05 10:00:00",
                    "record_content": _rescue_body(missing=("participant_titles",)) + "[截断]",
                }
            ]
        },
    )
    assert res_single_trunc["envelope"]["status"] == "data_gap"
    assert res_single_trunc["llm_call_count"] == 0

    # 5. 查询层物理截断（51 行超过 rescue_record 默认 limit=50）
    many_rescues = [
        {
            "document_id": f"R-BULK-{i:03d}",
            "document_title": "抢救记录",
            "record_datetime": f"2026-12-05 09:{i % 60:02d}:00",
            "record_content": _rescue_body(missing=("participant_titles",)),
        }
        for i in range(51)
    ]
    res_query_trunc = await _run_production_capture_chain(
        rule_id=RULE_090102,
        tables_data={"rescue_record": many_rescues},
    )
    assert res_query_trunc["reduced"].final_state.value == "data_gap"
    assert res_query_trunc["reduced"].reason_code == "source_truncated"
    assert res_query_trunc["envelope"]["status"] == "data_gap"
    assert res_query_trunc["llm_call_count"] == 0

    # 6. 正常合规
    res_ok = await _run_production_capture_chain(
        rule_id=RULE_090102,
        tables_data={
            "rescue_record": [
                {
                    "document_id": "R-INT-OK",
                    "document_title": "抢救记录",
                    "document_status": "Save",
                    "record_datetime": "2026-12-05 10:00:00",
                    "record_content": _rescue_body(),
                }
            ]
        },
    )
    assert res_ok["envelope"]["status"] == "compliant"
    assert len(res_ok["envelope"]["evidence"]) == 1

    # 7. 可疑多版本/身份冲突（同 document_id 两行）
    res_dup = await _run_production_capture_chain(
        rule_id=RULE_090102,
        tables_data={
            "rescue_record": [
                {"document_id": "R-DUP", "document_title": "抢救记录", "record_datetime": "2026-12-05 09:00:00", "record_content": _rescue_body(missing=("participant_titles",))},
                {"document_id": "R-DUP", "document_title": "抢救记录", "record_datetime": "2026-12-05 10:00:00", "record_content": _rescue_body()},
            ]
        },
    )
    assert res_dup["raw"].positive_document_refs == ()
    assert res_dup["envelope"]["status"] == "data_gap"
    assert res_dup["llm_call_count"] == 0

    # 8. coverage=unknown 零行证据不足
    res_zero = await _run_production_capture_chain(rule_id=RULE_090102, tables_data={"rescue_record": []})
    assert res_zero["envelope"]["status"] == "data_gap"
    assert res_zero["reduced"].reason_code == "source_readiness_unproven"

    # 9. 结构化元数据存在但正文为空
    res_empty_body = await _run_production_capture_chain(
        rule_id=RULE_090102,
        tables_data={
            "rescue_record": [
                {"document_id": "R-EMPTY", "document_title": "抢救记录", "record_datetime": "2026-12-05 10:00:00", "physician_sign": "张测试", "record_content": ""}
            ]
        },
    )
    assert res_empty_body["envelope"]["status"] == "data_gap"
    assert res_empty_body["llm_call_count"] == 0

    # 10. 模型超时、非法 JSON、旧版 v1/v2 与 v3 非法 sentence_id 保护
    for fail_kw in (
        {"llm_fail": True},
        {"llm_invalid_json": True},
        {"raw_rescue_payload": {"schema_version": "lx0609-rescue-content-v1", "documents": []}},
        {"raw_rescue_payload": {"schema_version": "lx0609-rescue-content-v2", "documents": []}},
        {"raw_rescue_payload": {"schema_version": "lx0609-rescue-content-v3", "documents": []}},
    ):
        res_llm_err = await _run_production_capture_chain(
            rule_id=RULE_090102,
            tables_data={
                "rescue_record": [
                    {"document_id": "R-LLM-ERR", "document_title": "抢救记录", "record_datetime": "2026-12-05 10:00:00", "record_content": _rescue_body()}
                ]
            },
            **fail_kw,
        )
        assert res_llm_err["envelope"]["status"] == "data_gap"
        assert res_llm_err["raw"].positive_document_refs == ()


# ===========================================================================
# B. LX0609-08-01-05 生产形态取材链全场景集成验收（真实缺少诊断子表 + 第四轮 8 反例）
# ===========================================================================


@pytest.mark.asyncio
async def test_integration_080105_valid_defect_compliant_and_safety_scenarios():
    # 注意：CDM_PHYSICAL_SCHEMAS 不含 discharge_record_diagnosis，与生产缺表形态完全一致！
    base_complete_discharge = {
        "document_id": "DIS-INT-OK",
        "document_title": "出院记录",
        "document_status": "Save",
        "treatment_course": DC_TEXT,
        "record_content": f"诊疗经过：{DC_TEXT}\n出院诊断：1. 社区获得性肺炎。",
    }
    base_missing_evolution_discharge = {
        "document_id": "DIS-INT-DEF",
        "document_title": "出院记录",
        "document_status": "Save",
        "treatment_course": DC_TEXT_NO_EVOLUTION,
        "record_content": f"诊疗经过：{DC_TEXT_NO_EVOLUTION}\n出院诊断：1. 社区获得性肺炎。",
    }

    # 1a. 生产缺少 discharge_record_diagnosis 子表时，阶段 A 真实缺病情演变仍可独立放行 non_compliant
    res_stage_a = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={"discharge_record": [base_missing_evolution_discharge]},
        dc_payload=_dc_payload(missing_by_doc={1: "evolution"}),
    )
    assert res_stage_a["captured"]["automatic_material"]["sources"]["discharge_record_diagnosis"]["status"] == "table_missing"
    assert len(res_stage_a["raw"].positive_document_refs) == 1
    assert res_stage_a["envelope"]["status"] == "non_compliant"
    assert len(res_stage_a["envelope"]["evidence"]) == 1
    assert "病情演变" in str(res_stage_a["envelope"].get("findings") or "")

    # 1b. 阶段 A 缺陷 + 阶段 C 事件全部 present -> 阶段 A 独立成立且不混入阶段 C 指控
    res_stage_a_with_c_present = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={
            "discharge_record": [base_missing_evolution_discharge],
            "surgery_record": [{"document_id": "S-PRESENT", "document_status": "Save", "record_content": "术前谈话：告知术中出血风险。"}],
        },
        dc_payload=_dc_payload(missing_by_doc={1: "evolution"}, event_count=1, event_missing_docs=()),
    )
    assert len(res_stage_a_with_c_present["raw"].positive_document_refs) == 1
    assert res_stage_a_with_c_present["envelope"]["status"] == "non_compliant"
    assert "未提及住院期间的实际手术" not in str(res_stage_a_with_c_present["envelope"].get("findings") or "")

    # 1c. 阶段 A 缺陷 + 阶段 C 同时存在 missing -> 整体 fail-closed 为 data_gap，不泄露未证实阶段 C 指控
    res_stage_ac_mixed = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={
            "discharge_record": [base_missing_evolution_discharge],
            "surgery_record": [{"document_id": "S-MIX", "document_status": "Save", "record_content": "术前谈话：告知术中出血风险。"}],
        },
        dc_payload=_dc_payload(missing_by_doc={1: "evolution"}, event_count=1, event_missing_docs=(1,)),
    )
    assert res_stage_ac_mixed["raw"].positive_document_refs == ()
    assert res_stage_ac_mixed["envelope"]["status"] == "data_gap"
    assert "未提及住院期间的实际手术" not in str(res_stage_ac_mixed["envelope"].get("findings") or "")

    # 2. 第四轮全部 8 项 08-01-05 反例（均经真实 SQLite + cdm-auto-v1，全部保持 data_gap）
    for src, row in (
        ("surgery_record", {"document_id": "E1", "document_status": "Save", "record_content": "术前检查结束，患者安返病房。"}),
        ("surgery_record", {"document_id": "E1", "document_status": "Save", "record_content": "术前谈话：告知术中出血风险。"}),
        ("rescue_record", {"document_id": "E1", "document_status": "Save", "record_content": "患者生命体征平稳。本次未抢救。"}),
        ("rescue_record", {"document_id": "E1", "document_status": "Save", "record_content": "拟予心电监护。"}),
        ("pathology_exam_report", {"pathology_id": "P", "record_content": "送检目的：排除胃癌。"}),
        ("pathology_exam_report", {"pathology_id": "P", "record_content": "临床诊断：胃癌。"}),
        ("bloodtrans_record", {"document_id": "E1", "document_status": "Save", "record_content": "输血后注意事项已告知患者。"}),
        ("crisis_value_record", {"document_id": "E1", "document_status": "Save", "record_content": "血钾 4.0 mmol/L，结果正常。"}),
    ):
        res_non_occ = await _run_production_capture_chain(
            rule_id=RULE_080105,
            tables_data={"discharge_record": [base_complete_discharge], src: [row]},
            dc_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        )
        assert res_non_occ["raw"].positive_document_refs == (), (src, row)
        assert res_non_occ["envelope"]["status"] == "data_gap", (src, row)
        assert "出院记录未提及住院期间的" not in str(res_non_occ["envelope"].get("findings") or ""), (src, row)

    # 3. 模板出院记录空壳（0 次模型调用）
    for tpl in ("请输入病历内容", "暂无相关病历资料", "诊疗经过：待填写"):
        res_tpl = await _run_production_capture_chain(
            rule_id=RULE_080105,
            tables_data={
                "discharge_record": [
                    {"document_id": "DIS-TPL", "document_title": "出院记录", "treatment_course": tpl, "record_content": tpl}
                ]
            },
            dc_payload=_dc_payload(missing_by_doc={1: "treatment"}),
        )
        assert res_tpl["envelope"]["status"] == "data_gap"
        assert res_tpl["llm_call_count"] == res_tpl["stub_calls"] == 0

    # 4. 单篇正文截断（[截断]）
    res_single_trunc = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={
            "discharge_record": [
                {"document_id": "DIS-TR", "document_title": "出院记录", "treatment_course": DC_TEXT + "[截断]", "record_content": DC_TEXT + "[截断]"}
            ]
        },
    )
    assert res_single_trunc["reduced"].reason_code == "source_truncated"
    assert res_single_trunc["envelope"]["status"] == "data_gap"
    assert res_single_trunc["llm_call_count"] == 0

    # 5. 查询层物理截断（21 行超过 discharge_record 默认 limit=20）
    many_discharges = [
        {"document_id": f"DIS-B-{i:02d}", "document_title": "出院记录", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
        for i in range(21)
    ]
    res_query_trunc = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={"discharge_record": many_discharges},
    )
    assert res_query_trunc["reduced"].reason_code == "source_truncated"
    assert res_query_trunc["envelope"]["status"] == "data_gap"
    assert res_query_trunc["llm_call_count"] == 0

    # 6. 正常合规（生产缺诊断子表 + 父文书派生诊断）
    res_ok = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={"discharge_record": [base_complete_discharge]},
        dc_payload=_dc_payload(),
    )
    assert res_ok["envelope"]["status"] == "compliant"

    # 7. 同 document_id 重复冲突
    res_dup = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={
            "discharge_record": [
                base_missing_evolution_discharge,
                {**base_missing_evolution_discharge, "record_content": f"诊疗经过：{DC_TEXT_NO_EVOLUTION}修订版。"},
            ],
        },
        dc_payload=_dc_payload(missing_by_doc={1: "evolution"}),
    )
    assert res_dup["raw"].positive_document_refs == ()
    assert res_dup["envelope"]["status"] == "data_gap"

    # 8. coverage=unknown 零出院记录
    res_zero = await _run_production_capture_chain(rule_id=RULE_080105, tables_data={"discharge_record": []})
    assert res_zero["envelope"]["status"] == "data_gap"
    assert res_zero["reduced"].reason_code == "source_readiness_unproven"

    # 9. 结构化 treatment_course 存在但 record_content 为空：真实 cdm-auto-v1 标记 body_empty，维持 data_gap / source_unavailable
    res_struct_only = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={
            "discharge_record": [
                {"document_id": "DIS-STR", "document_title": "出院记录", "treatment_course": DC_TEXT_NO_EVOLUTION, "record_content": ""}
            ]
        },
        dc_payload=_dc_payload(missing_by_doc={1: "outcome"}),
    )
    assert res_struct_only["captured"]["automatic_material"]["sources"]["discharge_record"]["status"] == "body_empty"
    assert res_struct_only["raw"].positive_document_refs == ()
    assert res_struct_only["reduced"].reason_code == "source_unavailable"
    assert res_struct_only["envelope"]["status"] == "data_gap"
    assert res_struct_only["llm_call_count"] == res_struct_only["stub_calls"] == 0

    # 10. 模型抽取超时与非法输出保护
    for fail_kw in ({"llm_fail": True}, {"llm_invalid_json": True}):
        res_err = await _run_production_capture_chain(
            rule_id=RULE_080105,
            tables_data={"discharge_record": [base_complete_discharge]},
            **fail_kw,
        )
        assert res_err["envelope"]["status"] == "data_gap"
        assert res_err["raw"].positive_document_refs == ()


# ===========================================================================
# C. LX0609-12-01-01 生产形态取材链全场景集成验收
# ===========================================================================


@pytest.mark.asyncio
async def test_integration_120101_valid_defect_compliant_and_safety_scenarios():
    # 1. 真实有效正向内容缺陷（含真实 document_status="Save" 中性语义）
    res_copy = await _run_production_capture_chain(
        rule_id=RULE_120101,
        tables_data={
            "admission_record": [
                {
                    "document_id": "ADM-INT-1",
                    "document_title": "入院记录",
                    "document_status": "Save",
                    "history_of_present_illness": COPY_TEXT,
                    "record_content": f"现病史：{COPY_TEXT}",
                }
            ],
            "first_course_record": [
                {
                    "document_id": "FC-INT-1",
                    "document_title": "首次病程记录",
                    "document_status": "Save",
                    "case_characteristic": COPY_TEXT,
                    "record_content": f"病例特点：{COPY_TEXT}",
                }
            ],
        },
    )
    assert len(res_copy["raw"].positive_document_refs) == 2
    assert res_copy["envelope"]["status"] == "non_compliant"
    assert len(res_copy["envelope"]["evidence"]) == 2
    assert all(item["source_ref"].startswith("src_") for item in res_copy["envelope"]["evidence"])

    # 2a. 无效状态（"已作废" 由 SQL material_document_sql_filter 前置过滤 -> cdm-auto-v1 下保持 data_gap）
    res_sql_void = await _run_production_capture_chain(
        rule_id=RULE_120101,
        tables_data={
            "admission_record": [
                {"document_id": "ADM-VOID-SQL", "document_title": "入院记录", "document_status": "已作废", "history_of_present_illness": COPY_TEXT}
            ],
            "first_course_record": [
                {"document_id": "FC-OK", "document_title": "首次病程记录", "case_characteristic": COPY_TEXT}
            ],
        },
    )
    assert res_sql_void["captured"]["tables"]["admission_record"] == []
    assert res_sql_void["envelope"]["status"] == "data_gap"
    assert res_sql_void["reduced"].reason_code == "source_readiness_unproven"

    # 2b. 透传过 SQL 的无效标题（"入院记录（已作废）"）及非 SQL 8 态无效状态（"草稿"）由规则层拦截
    for adm_extra in (
        {"document_title": "入院记录（已作废）", "document_status": "Save"},
        {"document_title": "入院记录", "document_status": "草稿"},
    ):
        res_rule_void = await _run_production_capture_chain(
            rule_id=RULE_120101,
            tables_data={
                "admission_record": [
                    {"document_id": "ADM-VOID-RULE", "history_of_present_illness": COPY_TEXT, **adm_extra}
                ],
                "first_course_record": [
                    {"document_id": "FC-OK", "document_title": "首次病程记录", "case_characteristic": COPY_TEXT}
                ],
            },
        )
        assert len(res_rule_void["captured"]["tables"]["admission_record"]) == 1
        assert res_rule_void["raw"].positive_document_refs == ()
        assert res_rule_void["envelope"]["status"] == "data_gap"

    # 3. 模板提示文书
    res_tpl = await _run_production_capture_chain(
        rule_id=RULE_120101,
        tables_data={
            "admission_record": [{"document_id": "ADM-TPL", "document_title": "入院记录", "history_of_present_illness": "请输入病历内容"}],
            "first_course_record": [{"document_id": "FC-TPL", "document_title": "首次病程记录", "case_characteristic": "请输入病历内容"}],
        },
    )
    assert res_tpl["envelope"]["status"] == "data_gap"

    # 4. 单篇字段截断（[截断]）
    res_single_trunc = await _run_production_capture_chain(
        rule_id=RULE_120101,
        tables_data={
            "admission_record": [{"document_id": "ADM-TR", "document_title": "入院记录", "history_of_present_illness": COPY_TEXT + "[截断]"}],
            "first_course_record": [{"document_id": "FC-TR", "document_title": "首次病程记录", "case_characteristic": COPY_TEXT + "[截断]"}],
        },
    )
    assert res_single_trunc["envelope"]["status"] == "data_gap"

    # 5. 查询层物理截断（21 行超过 admission_record 默认 limit=20）
    many_admissions = [
        {"document_id": f"ADM-B-{i:02d}", "document_title": "入院记录", "history_of_present_illness": COPY_TEXT}
        for i in range(21)
    ]
    res_query_trunc = await _run_production_capture_chain(
        rule_id=RULE_120101,
        tables_data={
            "admission_record": many_admissions,
            "first_course_record": [{"document_id": "FC-OK", "document_title": "首次病程记录", "case_characteristic": COPY_TEXT}],
        },
    )
    assert res_query_trunc["reduced"].reason_code == "source_truncated"
    assert res_query_trunc["envelope"]["status"] == "data_gap"

    # 6. 正常合规（内容不同）
    res_ok = await _run_production_capture_chain(
        rule_id=RULE_120101,
        tables_data={
            "admission_record": [{"document_id": "ADM-OK", "document_title": "入院记录", "history_of_present_illness": COPY_TEXT}],
            "first_course_record": [{"document_id": "FC-OK", "document_title": "首次病程记录", "case_characteristic": DIFF_TEXT}],
        },
    )
    assert res_ok["envelope"]["status"] == "compliant"

    # 7. 多版本/重复身份冲突（同次住院两份入院记录）
    res_multi = await _run_production_capture_chain(
        rule_id=RULE_120101,
        tables_data={
            "admission_record": [
                {"document_id": "ADM-DUP", "document_title": "入院记录", "history_of_present_illness": COPY_TEXT},
                {"document_id": "ADM-DUP", "document_title": "入院记录", "history_of_present_illness": COPY_TEXT},
            ],
            "first_course_record": [{"document_id": "FC-OK", "document_title": "首次病程记录", "case_characteristic": COPY_TEXT}],
        },
    )
    assert res_multi["raw"].positive_document_refs == ()
    assert res_multi["envelope"]["status"] == "data_gap"

    # 8. coverage=unknown 零行证据不足
    res_zero = await _run_production_capture_chain(
        rule_id=RULE_120101,
        tables_data={"admission_record": [], "first_course_record": []},
    )
    assert res_zero["envelope"]["status"] == "data_gap"
    assert res_zero["reduced"].reason_code == "source_readiness_unproven"

    # 9. 结构化栏目存在但正文 record_content 为空（仍可正常判定复制病历）
    res_struct_only = await _run_production_capture_chain(
        rule_id=RULE_120101,
        tables_data={
            "admission_record": [{"document_id": "ADM-STR", "document_title": "入院记录", "history_of_present_illness": COPY_TEXT, "record_content": ""}],
            "first_course_record": [{"document_id": "FC-STR", "document_title": "首次病程记录", "case_characteristic": COPY_TEXT, "record_content": ""}],
        },
    )
    assert res_struct_only["envelope"]["status"] == "non_compliant"
    assert len(res_struct_only["raw"].positive_document_refs) == 2
