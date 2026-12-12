"""真实生产 CDM 取材链集成测试（PR #184 正向不适用整改）。

严格仅使用 app/database/models/cdm.py 真实 ORM 物理列构造内存 SQLite cdm.* 表，
完整跑通：
  SQLite cdm.* -> case_material_capture.capture (cdm-auto-v1, coverage=unknown,
  can_judge_clinical_absence=False) -> case_material_snapshot.activate ->
  build_luxian_0609_evidence_read_session -> 生产规则执行器 ->
  bind_and_reduce_luxian_0609_rule_decisions -> aggregate_luxian_0609_results(canonical) ->
  envelope_item_from_rule_result（医生端展示）。

仅使用合成数据，不连接客户现场，不调用真实模型。
"""

from __future__ import annotations

from contextlib import nullcontext
from inspect import isawaitable
import os
from typing import Any, Mapping, Sequence
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine

from app.database import clinical_connection as clinical
from app.database.models import cdm as cdm_models
from app.services import (
    case_material_capture as capture,
    case_material_snapshot as snapshot_ctx,
    cdm_publication_evidence,
    clinical_source_contract,
    daily_material_projection as daily_proj,
    primary_material_projection as primary_proj,
)
from app.services.bundles import assembly
from app.services.luxian_0609 import source_evidence_reader as reader
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
from app.services.qc_workspace.canonical_result_store import (
    envelope_item_from_rule_result,
)
from app.services.sichuan_qc_service import SichuanQCService


IDENTITY = ("INST-AFF", "PAT-AFF", "VISIT-AFF")

# 严格从生产 CDM ORM 生成物理列清单，禁止注入生产不存在的虚构列。
_ORM_TABLE_MODELS = (
    cdm_models.PatientInformation,
    cdm_models.InpatRegistration,
    cdm_models.AdmissionRecord,
    cdm_models.FirstCourseRecord,
    cdm_models.DailyCourseRecord,
    cdm_models.SeniorCourseRecord,
    cdm_models.DischargeRecord,
    cdm_models.DeathRecord,
    cdm_models.InpatDrugOrder,
    cdm_models.InpatNondrugOrder,
    cdm_models.LabtestMaster,
    cdm_models.LabtestItem,
    cdm_models.LabtestItemReport,
    cdm_models.NursingRecord,
    cdm_models.MedicalRecordFrontpage,
    cdm_models.RescueRecord,
    cdm_models.SurgeryRecord,
    cdm_models.BloodtransRecord,
    cdm_models.PathologyExamReport,
    cdm_models.CrisisValueRecord,
    cdm_models.TransferInRecord,
    cdm_models.TransferOutRecord,
)
CDM_PHYSICAL_SCHEMAS: dict[str, tuple[str, ...]] = {
    model.__tablename__: tuple(col.name for col in model.__table__.columns)
    for model in _ORM_TABLE_MODELS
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


def _create_cdm_sqlite(tables_data: Mapping[str, Sequence[Mapping[str, Any]]]):
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        future=True,
    )
    raw_conn = eng.connect()
    raw_conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS cdm")
    present_tables = set(CDM_PHYSICAL_SCHEMAS)
    for table_name, cols in CDM_PHYSICAL_SCHEMAS.items():
        col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
        raw_conn.exec_driver_sql(f'CREATE TABLE cdm."{table_name}" ({col_defs})')
        cols_set = set(cols)
        for row in tables_data.get(table_name, ()):
            extra_keys = set(row) - cols_set
            assert not extra_keys, f"{table_name} 包含生产 CDM 不存在的列: {extra_keys}"
            full: dict[str, Any] = {}
            if "institute_id" in cols_set:
                full["institute_id"] = IDENTITY[0]
            if "patient_id" in cols_set:
                full["patient_id"] = IDENTITY[1]
            if "visit_id" in cols_set:
                full["visit_id"] = IDENTITY[2]
            full.update(row)
            keys = [k for k in full if k in cols_set]
            placeholders = ", ".join(f":{k}" for k in keys)
            quoted = ", ".join(f'"{k}"' for k in keys)
            raw_conn.exec_driver_sql(
                f'INSERT INTO cdm."{table_name}" ({quoted}) VALUES ({placeholders})',
                {k: full[k] for k in keys},
            )
    return eng, raw_conn, present_tables


def _make_fake_inspector(present_tables: set[str]):
    class _FakeInspector:
        def has_table(self, table_name, schema=None):
            return schema == "cdm" and table_name in present_tables

        def get_table_names(self, schema=None):
            return sorted(present_tables) if schema == "cdm" else []

        def get_view_names(self, schema=None):
            return []

        def get_columns(self, table_name, schema=None):
            if schema == "cdm" and table_name in present_tables:
                return [{"name": col} for col in CDM_PHYSICAL_SCHEMAS.get(table_name, ())]
            return []

    return _FakeInspector()


async def _run_capture_chain_rule(
    *,
    rule_id: str,
    tables_data: Mapping[str, Sequence[Mapping[str, Any]]],
    evaluation_as_of_date: str | None = "2026-06-03",
) -> dict[str, Any]:
    """沿真实生产取材链执行单条规则并返回 raw/reduced/canonical/envelope/captured。"""
    base_tables: dict[str, list[dict[str, Any]]] = {
        "patient_information": [{"name": "合成患者", "sex": "男"}],
    }
    for key, rows in tables_data.items():
        base_tables[key] = [dict(r) for r in rows]

    eng, raw_conn, present_tables = _create_cdm_sqlite(base_tables)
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
            for checked in ("inpat_registration", "admission_record", "discharge_record", "death_record"):
                meta = captured["automatic_material"]["sources"][checked]
                assert meta["coverage"] == "unknown"
                assert meta["can_judge_clinical_absence"] is False

            with snapshot_ctx.activate(captured):
                session = build_luxian_0609_evidence_read_session(
                    selected_rule_ids=(rule_id,),
                    institute_id=IDENTITY[0],
                    patient_id=IDENTITY[1],
                    visit_id=IDENTITY[2],
                    source_schema="cdm",
                    created_at=f"{evaluation_as_of_date or '2026-06-05'}T12:00:00+08:00",
                    evaluation_as_of_date=evaluation_as_of_date,
                )
                if rule_id in {"LX0609-06-03-05", "LX0609-06-03-06"}:
                    execution = await execute_luxian_0609_native_exam_lab_rules(
                        rule_ids=(rule_id,),
                        decision_rule_ids=(rule_id,),
                        wrapper_rules=[{"rule_id": rule_id}],
                        evidence_payload=None,
                        evidence_snapshot=session.snapshot,
                        evidence_materials=session.materials,
                        llm_client=None,
                    )
                elif rule_id == "LX0609-02-01-02":
                    maybe = execute_luxian_0609_native_basic_timeliness(
                        rule_ids=(rule_id,),
                        decision_rule_ids=(rule_id,),
                        evidence_payload=None,
                        evidence_snapshot=session.snapshot,
                        evidence_materials=session.materials,
                    )
                    execution = await maybe if isawaitable(maybe) else maybe
                elif rule_id == "LX0609-02-01-03":
                    execution = await execute_luxian_0609_native_course_quality_rules(
                        rule_ids=(rule_id,),
                        decision_rule_ids=(rule_id,),
                        wrapper_rules=[{"rule_id": rule_id}],
                        evidence_payload=None,
                        institute_id=IDENTITY[0],
                        patient_id=IDENTITY[1],
                        visit_id=IDENTITY[2],
                        source_schema="cdm",
                        evidence_snapshot=session.snapshot,
                        evidence_materials=session.materials,
                        llm_client=None,
                    )
                else:
                    execution = await execute_luxian_0609_native_extended_document_rules(
                        rule_ids=(rule_id,),
                        decision_rule_ids=(rule_id,),
                        evidence_snapshot=session.snapshot,
                        evidence_materials=session.materials,
                        llm_client=None,
                    )

                raw = next(item for item in execution.decisions if item.rule_id == rule_id)
                reduced_tuple = bind_and_reduce_luxian_0609_rule_decisions(
                    decisions=(raw,),
                    expected_rule_ids=(rule_id,),
                    snapshot=session.snapshot,
                    evidence_materials=session.materials,
                )
                reduced = reduced_tuple[0]
                canonical = aggregate_luxian_0609_results(
                    wrapper_rules=[{"rule_id": rule_id, "name": rule_id}],
                    execution_results=[],
                    reduced_decisions=reduced_tuple,
                    delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
                    customer_display_facts=tuple(execution.customer_display_facts),
                    audit_context={
                        "evidence_snapshot": session.snapshot,
                        "evidence_materials": session.materials,
                    },
                )[0]
                envelope = envelope_item_from_rule_result(canonical)
                return {
                    "captured": captured,
                    "raw": raw,
                    "reduced": reduced,
                    "canonical": canonical,
                    "envelope": envelope,
                }
    finally:
        raw_conn.close()
        eng.dispose()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule_id",
    [
        "LX0609-06-03-05",
        "LX0609-06-03-06",
        "LX0609-02-01-02",
        "LX0609-02-01-03",
    ],
)
async def test_capture_chain_short_stay_rules_positive_and_void_admission_counterexample(rule_id):
    """真实 CDM 取材链：4 条短住院规则正例放行 not_applicable，作废入院记录反例保持 data_gap。"""
    # 1) 正例：真实 inpat_registration 精确入院与出院时间（48h <= 48h 且 < 72h）
    res_reg_ok = await _run_capture_chain_rule(
        rule_id=rule_id,
        tables_data={
            "inpat_registration": [
                {
                    "admission_datetime": "2026-06-01 08:00:00",
                    "discharge_datetime": "2026-06-03 08:00:00",
                    "inpat_no": "INP-SHORT-1",
                }
            ]
        },
        evaluation_as_of_date="2026-06-03",
    )
    assert res_reg_ok["reduced"].final_state.value == "not_applicable", rule_id
    assert res_reg_ok["reduced"].affirmative_applicability is True, rule_id
    assert res_reg_ok["envelope"]["status"] == "not_applicable", rule_id

    # 2) 反例（P1-1）：无登记表，仅有一份标题为“入院记录（已作废）”的入院记录 -> 必须保持 data_gap
    res_void_adm = await _run_capture_chain_rule(
        rule_id=rule_id,
        tables_data={
            "admission_record": [
                {
                    "document_id": "ADM-VOID-CHAIN",
                    "document_title": "入院记录（已作废）",
                    "document_status": "Save",
                    "admission_datetime": "2026-06-01 08:00:00",
                    "record_content": "入院记录正文",
                }
            ],
            "discharge_record": [
                {
                    "document_id": "DIS-CHAIN-1",
                    "document_title": "出院记录",
                    "document_status": "Save",
                    "discharge_date": "2026-06-03",
                    "discharge_time": "2026-06-03 08:00:00",
                    "record_content": "患者好转出院。",
                }
            ],
        },
        evaluation_as_of_date="2026-06-03",
    )
    assert res_void_adm["reduced"].final_state.value == "data_gap", rule_id
    assert res_void_adm["reduced"].affirmative_applicability is False, rule_id
    assert res_void_adm["envelope"]["status"] == "data_gap", rule_id

    # 3) 反例（P1-1 扩展）：有效入院记录 + 作废出院记录作为终点来源 -> 必须保持 data_gap
    res_void_dis = await _run_capture_chain_rule(
        rule_id=rule_id,
        tables_data={
            "admission_record": [
                {
                    "document_id": "ADM-OK-CHAIN",
                    "document_title": "入院记录",
                    "document_status": "Save",
                    "admission_datetime": "2026-06-01 08:00:00",
                    "record_content": "入院记录正文",
                }
            ],
            "discharge_record": [
                {
                    "document_id": "DIS-VOID-CHAIN",
                    "document_title": "出院记录（已作废）",
                    "document_status": "Save",
                    "discharge_date": "2026-06-03",
                    "discharge_time": "2026-06-03 08:00:00",
                    "record_content": "患者好转出院。",
                }
            ],
        },
        evaluation_as_of_date=None,
    )
    assert res_void_dis["reduced"].final_state.value == "data_gap", rule_id
    assert res_void_dis["reduced"].affirmative_applicability is False, rule_id
    assert res_void_dis["envelope"]["status"] == "data_gap", rule_id


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("rule_id", ["LX0609-08-01-02", "LX0609-08-01-05"])
async def test_capture_chain_death_exclusion_positive_and_p1_2_counterexamples(rule_id):
    """真实 CDM 取材链：08-01-02 / 08-01-05 有效死亡正向不适用，作废/早于入院/存活出院均保持 data_gap。"""
    # 1) 正例：真实 inpat_registration + 有效 death_record（死亡晚于入院，无普通出院记录）
    res_ok = await _run_capture_chain_rule(
        rule_id=rule_id,
        tables_data={
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00", "inpat_no": "INP-DEATH-1"}
            ],
            "death_record": [
                {
                    "document_id": "DEATH-CHAIN-1",
                    "document_title": "死亡记录",
                    "document_status": "Save",
                    "death_datetime": "2026-06-03 10:00:00",
                    "record_content": "患者经抢救无效临床死亡。",
                }
            ],
        },
    )
    assert res_ok["reduced"].final_state.value == "not_applicable", rule_id
    assert res_ok["reduced"].affirmative_applicability is True, rule_id
    assert res_ok["envelope"]["status"] == "not_applicable", rule_id

    # 2) 反例（P1-2a）：作废标题死亡记录 -> data_gap
    res_void = await _run_capture_chain_rule(
        rule_id=rule_id,
        tables_data={
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00", "inpat_no": "INP-DEATH-2"}
            ],
            "death_record": [
                {
                    "document_id": "DEATH-VOID-CHAIN",
                    "document_title": "死亡记录（已作废）",
                    "document_status": "Save",
                    "death_datetime": "2026-06-03 10:00:00",
                    "record_content": "患者临床死亡。",
                }
            ],
        },
    )
    assert res_void["reduced"].final_state.value == "data_gap", rule_id
    assert res_void["reduced"].affirmative_applicability is False, rule_id

    # 3) 反例（P1-2b）：死亡时间早于入院时间 -> data_gap
    res_before_adm = await _run_capture_chain_rule(
        rule_id=rule_id,
        tables_data={
            "inpat_registration": [
                {"admission_datetime": "2026-06-04 08:00:00", "inpat_no": "INP-DEATH-3"}
            ],
            "death_record": [
                {
                    "document_id": "DEATH-EARLY-CHAIN",
                    "document_title": "死亡记录",
                    "document_status": "Save",
                    "death_datetime": "2026-06-03 10:00:00",
                    "record_content": "患者临床死亡。",
                }
            ],
        },
    )
    assert res_before_adm["reduced"].final_state.value == "data_gap", rule_id
    assert res_before_adm["reduced"].affirmative_applicability is False, rule_id

    # 4) 反例（P1-2c）：同次住院存在“好转出院”出院记录 -> data_gap
    res_alive = await _run_capture_chain_rule(
        rule_id=rule_id,
        tables_data={
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00", "inpat_no": "INP-DEATH-4"}
            ],
            "death_record": [
                {
                    "document_id": "DEATH-ALIVE-CHAIN",
                    "document_title": "死亡记录",
                    "document_status": "Save",
                    "death_datetime": "2026-06-03 10:00:00",
                    "record_content": "患者临床死亡。",
                }
            ],
            "discharge_record": [
                {
                    "document_id": "DIS-ALIVE-CHAIN",
                    "document_title": "出院记录",
                    "document_status": "Save",
                    "discharge_condition": "好转出院",
                    "treatment_course": "患者治疗后好转出院。",
                }
            ],
        },
    )
    assert res_alive["reduced"].final_state.value == "data_gap", rule_id
    assert res_alive["reduced"].affirmative_applicability is False, rule_id


@pytest.mark.unit
@pytest.mark.asyncio
async def test_capture_chain_p1_3_and_p1_4_course_round_counterexamples():
    """真实 CDM 取材链：P1-3 早于入院的不明查房与 P1-4 缺时间/缺正文的主任查房均保持 data_gap。"""
    # P1-3: 02-01-02
    res_p1_3 = await _run_capture_chain_rule(
        rule_id="LX0609-02-01-02",
        tables_data={
            "inpat_registration": [
                {
                    "admission_datetime": "2026-06-01 08:00:00",
                    "discharge_datetime": "2026-06-03 08:00:00",
                    "inpat_no": "INP-P13",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "D-PRIOR-CHAIN",
                    "document_title": "查房记录",
                    "document_status": "Save",
                    "record_datetime": "2026-05-31 10:00:00",
                    "record_content": "今日查房：患者情况稳定。",
                }
            ],
        },
        evaluation_as_of_date="2026-06-03",
    )
    assert res_p1_3["reduced"].final_state.value == "data_gap"
    assert res_p1_3["reduced"].affirmative_applicability is False
    assert res_p1_3["envelope"]["status"] == "data_gap"

    # P1-4: 02-01-03
    res_p1_4 = await _run_capture_chain_rule(
        rule_id="LX0609-02-01-03",
        tables_data={
            "inpat_registration": [
                {
                    "admission_datetime": "2026-06-01 08:00:00",
                    "discharge_datetime": "2026-06-03 08:00:00",
                    "inpat_no": "INP-P14",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "S1-EMPTY-CHAIN",
                    "document_title": "主任医师查房记录",
                    "document_status": "Save",
                }
            ],
        },
        evaluation_as_of_date="2026-06-03",
    )
    assert res_p1_4["reduced"].final_state.value == "data_gap"
    assert res_p1_4["reduced"].affirmative_applicability is False
    assert res_p1_4["envelope"]["status"] == "data_gap"
