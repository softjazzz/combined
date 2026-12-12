"""LX0609 生产形态取材链集成验收测试（隔离 SQLite `ATTACH ':memory:' AS cdm` + 真实 cdm-auto-v1）。

本测试文件不直接向规则注入手工拼装的内存行字典，而是沿真实生产取材与执行链端到端验证三条修改规则
（LX0609-09-01-02、LX0609-08-01-05、LX0609-12-01-01）：

  物理 cdm.* 表（SQLite ATTACH ':memory:' AS cdm，严格使用生产 CDM 列集合）
    -> case_material_capture.capture (真实 bundles/assembly.select_capture_records + material_document_sql_filter)
    -> case-material-v1 + cdm-auto-v1 (全部主备来源均由真实自动取材写入 coverage=unknown / can_judge_clinical_absence=False)
    -> case_material_snapshot.activate (冻结快照激活，断绝实时查库)
    -> build_luxian_0609_evidence_read_session (真实 source_evidence_reader.read_luxian_0609_snapshot_source_rows + _SNAPSHOT_SOURCE_FIELDS)
    -> 原生规则执行器 (09-01-02 / 08-01-05 / 12-01-01)
    -> bind_and_reduce_luxian_0609_rule_decisions
    -> aggregate_luxian_0609_results(canonical)
    -> envelope_item_from_rule_result（医生端展示文案与脱敏 source_ref）

覆盖要求中的 10 类生产形态场景：
1. 真实有效正向内容缺陷；
2. 无效/取消/未发生事件（区分 SQL 8 状态前置过滤 vs 透传规则层拦截）；
3. 空壳或模板文书；
4. 单篇内容截断（物理正文带 [截断]）；
5. 查询层物理截断（超过 _DOMAIN_FETCH_LIMITS 触发 SnapshotSourceRows.truncated=True）；
6. 正常合规；
7. 可疑多版本或身份冲突（物理表同 document_id 多行）；
8. coverage=unknown 且证据不足；
9. 结构化字段存在但正文为空；
10. 模型抽取失败或输出不合法的原有保护。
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

# 严格对齐真实 CDM ORM (app/database/models/cdm.py) 的物理列集合，不添加任何 D 类虚构列！
_DOC_COMMON_COLS = (
    "institute_id",
    "patient_id",
    "visit_id",
    "document_id",
    "document_title",
    "document_status",
    "record_content",
    "submit_datetime",
    "submitter",
    "submitter_id",
    "last_modified_datetime",
    "update_time",
)

CDM_PHYSICAL_SCHEMAS: dict[str, tuple[str, ...]] = {
    "patient_information": ("institute_id", "patient_id", "visit_id", "name", "sex"),
    "inpat_registration": (
        "institute_id",
        "patient_id",
        "visit_id",
        "admission_datetime",
        "discharge_datetime",
        "discharge_outcome",
        "inpat_no",
        "update_time",
    ),
    "admission_record": _DOC_COMMON_COLS
    + ("admission_datetime", "record_datetime", "chief_complaint", "history_of_present_illness"),
    "first_course_record": _DOC_COMMON_COLS
    + ("record_datetime", "case_characteristic", "diagnose_based_on", "differential_diagnosis", "treatment_plan"),
    "discharge_record": _DOC_COMMON_COLS
    + (
        "admission_date",
        "discharge_date",
        "discharge_time",
        "admission_condition",
        "positive_assist_exam",
        "treatment_course",
        "discharge_condition",
        "discharge_order",
        "condition_transform",
        "chief_physician_sign_datetime",
        "v2_schema",
    ),
    "discharge_record_diagnosis": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "diagnosis_no",
        "diagnosis_type",
        "diagnosis_name",
        "diagnosis_code",
        "update_time",
    ),
    "rescue_record": _DOC_COMMON_COLS + ("record_datetime", "physician_sign", "physician_sign_datetime"),
    "surgery_record": _DOC_COMMON_COLS
    + (
        "surgery_name",
        "surgery_code",
        "surgery_process",
        "surgery_begin_time",
        "surgery_end_time",
        "surgeon",
        "surgeon_sign",
        "anesthesia_method",
        "anesthesiologist",
    ),
    "pathology_exam_report": (
        "institute_id",
        "patient_id",
        "visit_id",
        "pathology_exam_id",
        "pathology_id",
        "specimen_name",
        "eye_findings",
        "microscope_findings",
        "diagnosis",
        "report_status",
        "report_datetime",
        "record_content",
        "update_time",
    ),
    "bloodtrans_record": _DOC_COMMON_COLS + ("record_datetime",),
    "transfer_out_record": _DOC_COMMON_COLS
    + ("record_datetime", "transferout_department", "transferin_department", "transfer_purpose", "transfer_date", "physician_sign"),
    "transfer_in_record": _DOC_COMMON_COLS
    + ("record_datetime", "transferout_department", "transferin_department", "transfer_purpose", "transfer_date", "physician_sign", "transfer_treatment_plan"),
    "crisis_value_record": _DOC_COMMON_COLS + ("record_datetime", "dept_name"),
    "death_record": _DOC_COMMON_COLS + ("record_datetime", "death_datetime"),
    "inpat_nondrug_order": (
        "institute_id",
        "patient_id",
        "visit_id",
        "order_id",
        "order_name",
        "order_status",
        "order_type",
        "prescribed_datetime",
        "planned_start_datetime",
        "planned_end_datetime",
        "reviewed_datetime",
        "carried_datetime",
        "canceled_datetime",
        "record_content",
        "update_time",
    ),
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
COPY_TEXT = "患者3天前无明显诱因出现咳嗽、咯痰伴发热，最高体温38.6度，外院抗感染效果欠佳，今来我院就诊收住入院。"
DIFF_TEXT = "老年男性，急性起病，咳嗽发热3天，双肺闻及湿啰音，血常规提示白细胞升高，拟社区获得性肺炎收入院。"
DC_BASIS = {
    "treatment": {"present": "已写明抗感染方案", "missing": "未写明诊疗措施"},
    "evolution": {"present": "已写明发热消退演变", "missing": "未写明病情演变"},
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


def _create_cdm_sqlite(tables_data: Mapping[str, Sequence[Mapping[str, Any]]], *, missing_tables: frozenset[str] = frozenset()):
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
        for row in tables_data.get(table_name, ()):
            full = {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                **row,
            }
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


def _dc_payload(*, missing_by_doc: Mapping[int, str] | None = None, event_count: int = 0, event_missing_docs: Sequence[int] = ()):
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


class _StubRescueLLM:
    def __init__(self, snapshot, materials, *, missing_by_id: Mapping[str, Sequence[str]] = (), fail: bool = False, invalid_json: bool = False):
        self.fail = fail
        self.invalid_json = invalid_json
        self.calls: list[str] = []
        items = []
        missing_map = dict(missing_by_id or {})
        try:
            doc_rows = materials.document_rows("rescue_record", snapshot=snapshot)
        except Exception:
            doc_rows = ()
        for ref, row in doc_rows:
            body = row.get("record_content") or ""
            doc_id = str(row.get("document_id") or "").strip()
            if not body.strip() or not doc_id:
                continue
            fields = {}
            for key, quote in RESCUE_SNIPPETS.items():
                if key in missing_map.get(doc_id, ()):
                    fields[key] = {"state": "absent", "start": 0, "end": len(body), "quote": None}
                elif quote in body:
                    start = body.index(quote)
                    fields[key] = {"state": "present", "start": start, "end": start + len(quote), "quote": quote}
                else:
                    fields[key] = {"state": "absent", "start": 0, "end": len(body), "quote": None}
            items.append({"document_ref": ref, "fields": fields})
        self.payload = {"schema_version": "lx0609-rescue-content-v1", "documents": items}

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
                "discharge_outcome": "好转",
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
                # 验证真实激活的 cdm-auto-v1 范围严格保留 coverage=unknown 与 can_judge_clinical_absence=False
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
# A. LX0609-09-01-02 生产形态取材链全场景集成验收
# ===========================================================================


@pytest.mark.asyncio
async def test_integration_090102_valid_defect_compliant_and_safety_scenarios():
    # 1. 真实有效正向内容缺陷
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
    )
    assert len(res_defect["raw"].positive_document_refs) == 1
    assert res_defect["reduced"].final_state.value == "non_compliant"
    assert res_defect["envelope"]["status"] == "non_compliant"
    assert len(res_defect["envelope"]["evidence"]) == 1
    assert res_defect["envelope"]["evidence"][0]["source_ref"].startswith("src_")
    assert "专业技术职称" in str(res_defect["envelope"].get("conclusion") or "")

    # 2. 无效/取消/未发生事件（SQL 层拦截“已作废” + 规则层拦截“未进行抢救。”与“本次抢救已取消。”）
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

    for cancel_body in ("未进行抢救。", "本次抢救已取消。"):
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
        )
        assert res_cancel["raw"].positive_document_refs == ()
        assert res_cancel["envelope"]["status"] == "data_gap"
        assert res_cancel["llm_call_count"] == res_cancel["stub_calls"] == 0
        assert "缺少" not in str(res_cancel["envelope"].get("conclusion") or "")

    # 3. 空壳/模板文书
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

    # 4. 单篇正文截断（[截断]）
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

    # 10. 模型超时与非法 JSON 保护
    for fail_kw in ({"llm_fail": True}, {"llm_invalid_json": True}):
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
# B. LX0609-08-01-05 生产形态取材链全场景集成验收
# ===========================================================================


@pytest.mark.asyncio
async def test_integration_080105_valid_defect_compliant_and_safety_scenarios():
    base_discharge = {
        "document_id": "DIS-INT-1",
        "document_title": "出院记录",
        "document_status": "Save",
        "treatment_course": DC_TEXT,
        "record_content": f"诊疗经过：{DC_TEXT}\n出院诊断：1. 社区获得性肺炎。",
    }

    # 1. 真实有效正向内容缺陷（阶段 A + 阶段 C 真实执行手术）
    res_stage_a = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={"discharge_record": [base_discharge]},
        dc_payload=_dc_payload(missing_by_doc={1: "evolution"}),
    )
    assert len(res_stage_a["raw"].positive_document_refs) == 1
    assert res_stage_a["envelope"]["status"] == "non_compliant"
    assert len(res_stage_a["envelope"]["evidence"]) == 1

    res_stage_c = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={
            "discharge_record": [base_discharge],
            "surgery_record": [
                {
                    "document_id": "SURG-INT-1",
                    "document_title": "手术记录",
                    "document_status": "Save",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "surgery_begin_time": "2026-12-02 09:00:00",
                    "surgery_end_time": "2026-12-02 10:10:00",
                    "surgery_process": "全麻下行腹腔镜胆囊切除术，术中未输血，术毕安返病房。",
                    "record_content": "全麻下行腹腔镜胆囊切除术，术中未输血，术毕安返病房。",
                }
            ],
        },
        dc_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
    )
    assert len(res_stage_c["raw"].positive_document_refs) == 2
    assert res_stage_c["envelope"]["status"] == "non_compliant"
    assert len(res_stage_c["envelope"]["evidence"]) == 2

    # 2. 无效/取消/未发生事件（取消手术、计划输血、待定病理）
    for src, row in (
        ("surgery_record", {"document_id": "S-CAN", "document_title": "手术记录", "surgery_name": "胆囊切除术", "record_content": "患者拒绝，取消原定手术。"}),
        ("bloodtrans_record", {"document_id": "B-PLAN", "document_title": "输血记录", "record_content": "计划输血，尚未开始。"}),
        ("pathology_exam_report", {"pathology_id": "P-PEND", "report_status": "待审", "record_content": "病理结果待定。"}),
    ):
        res_non_occ = await _run_production_capture_chain(
            rule_id=RULE_080105,
            tables_data={"discharge_record": [base_discharge], src: [row]},
            dc_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        )
        assert res_non_occ["raw"].positive_document_refs == ()
        assert res_non_occ["envelope"]["status"] == "data_gap"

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

    # 6. 正常合规（含父文书派生诊断 + 诊断子表缺失）
    res_ok = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={"discharge_record": [base_discharge]},
        missing_tables=frozenset({"discharge_record_diagnosis"}),
        dc_payload=_dc_payload(),
    )
    assert res_ok["envelope"]["status"] == "compliant"

    # 7. 同 document_id 重复冲突
    res_dup = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={
            "discharge_record": [base_discharge],
            "surgery_record": [
                {"document_id": "SURG-DUP", "surgery_name": "腹腔镜胆囊切除术", "record_content": "全麻下行腹腔镜胆囊切除术，术毕安返病房。"},
                {"document_id": "SURG-DUP", "surgery_name": "胆总管探查术", "record_content": "全麻下行胆总管探查术，术毕安返病房。"},
            ],
        },
        dc_payload=_dc_payload(event_count=2, event_missing_docs=(1,)),
    )
    assert res_dup["raw"].positive_document_refs == ()
    assert res_dup["envelope"]["status"] == "data_gap"

    # 8. coverage=unknown 且证据不足（零出院记录 / 仅含手术名称）
    res_zero = await _run_production_capture_chain(rule_id=RULE_080105, tables_data={"discharge_record": []})
    assert res_zero["envelope"]["status"] == "data_gap"
    assert res_zero["reduced"].reason_code == "source_readiness_unproven"

    # 9. 结构化 treatment_course 存在但 record_content 为空：真实 cdm-auto-v1 标记 body_empty，
    # 08-01-05 需全篇出院正文核对缺项，既有保护维持 data_gap / source_unavailable（0 次模型调用）。
    res_struct_only = await _run_production_capture_chain(
        rule_id=RULE_080105,
        tables_data={
            "discharge_record": [
                {"document_id": "DIS-STR", "document_title": "出院记录", "treatment_course": DC_TEXT, "record_content": ""}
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
            tables_data={"discharge_record": [base_discharge]},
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

    # 2a. 无效状态（"已作废" 由 SQL material_document_sql_filter 前置过滤 -> cdm-auto-v1 下不误判 not_applicable，保持 data_gap）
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

    # 2b. 透传过 SQL 的无效标题（"入院记录（已作废）"）及非 SQL 8 态无效状态（"草稿"）由规则层 document_validity_issue 拦截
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
