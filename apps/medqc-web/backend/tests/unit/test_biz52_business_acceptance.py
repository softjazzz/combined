"""BIZ52：LX0609 全部 52 条正式启用规则离线业务效果验收回归套件。

覆盖范围：
1. 锁定 52 条正式启用规则清单（排除 31 条暂停占位、2 条 acceptance_only、5 条 excluded）。
2. 全量 52 条规则经真实 `case_material_capture.capture`（`case-material-v1 + cdm-auto-v1` 与
   `20261211` 生产 CDM 物理列结构）→ `SichuanQCService.evaluate_running_final_bundle_input`
   → 客户安全投影 → `067` 原有表落库与跨会话重读 → 医生/管理员双角色视图隔离。
3. 零真实 LLM 调用（确定性离线替身），零现场数据、零外网。
4. 重点规则深度验证（边界、反例防误报、字段/表缺失成对归因对照及新发现的危急值键冲突回归证据）。
"""

from __future__ import annotations

import copy
import json
import re
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.settings import Settings
from app.database import clinical_connection as clinical
from app.services import (
    case_material_capture as capture,
    case_material_snapshot as snapshot_ctx,
    cdm_publication_evidence,
    clinical_source_contract,
    custom_qc_workspace_service as ws_mod,
    daily_material_projection as daily_proj,
    primary_material_projection as primary_proj,
)
from app.services.bundles import assembly
from app.services.case_identity import CaseRef
from app.services.luxian_0609 import source_evidence_reader as reader
from app.services.luxian_0609.evaluation_horizon import (
    build_record_evaluation_horizon_snapshot,
)
from app.services.luxian_0609.phase_scope import (
    get_luxian_0609_acceptance_only_rule_ids,
    partition_luxian_0609_rule_scope,
)
from app.services.luxian_0609_result_schema import (
    CANONICAL_RESULT_DELIVERY_MODE,
    RULE_SET_VERSION,
)
from app.services.luxian_0609_rule_catalog import (
    LUXIAN_0609_RULE_SET_KEY,
    load_luxian_0609_rules,
)
from app.services.qc_workspace.canonical_result_store import (
    RECORD_RESULT_ENVELOPE_SCHEMA,
    keyed_ref,
)
from app.services.qc_workspace.result_role_projection import project_saved_result
from app.services.sample_validation_rule_sets import (
    LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS,
    get_luxian_0609_customer_delivery_rule_ids,
)
from app.services.sichuan_qc_service import SichuanQCService

_IDENTITY = ("INST-BIZ52", "PAT-BIZ52", "VIS-BIZ52")
_HMAC_KEY = "biz52-unit-acceptance-hmac-key-2026"
_BASE_KEYS = ("institute_id", "patient_id", "visit_id")

# 20261211 生产 CDM 真实物理列子集（与 DSH cdm-columns-20261211.tsv 一致，
# 不含生产缺失的 exam_master / inpat_prescription / physician_change_event 及
# discharge_record.record_datetime / crisis_value_record.test_id 等列）
_PROD_CDM_20261211_TABLES: dict[str, tuple[str, ...]] = {
    "inpat_registration": (
        *_BASE_KEYS, "admission_datetime", "discharge_datetime", "dept_name",
        "ward_name", "name", "sex", "age", "inpat_no", "mr_no",
    ),
    "admission_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "admission_datetime", "record_datetime", "submit_datetime",
        "chief_complaint", "history_of_present_illness", "past_history",
        "physical_exam", "preliminary_diagnosis", "record_content", "dept_name",
    ),
    "first_course_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "case_characteristic",
        "differential_diagnosis", "diagnosis_basis", "treatment_plan",
        "record_content", "dept_name",
    ),
    "daily_course_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content", "dept_name",
    ),
    "senior_course_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content", "dept_name",
        "physician_name", "physician_title",
    ),
    "discharge_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "admission_date", "discharge_date", "discharge_time", "submit_datetime",
        "admission_condition", "treatment_course", "discharge_condition",
        "discharge_order", "record_content", "dept_name",
    ),
    "death_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "death_time", "record_datetime", "submit_datetime", "record_content",
        "death_reason", "dept_name",
    ),
    "death_discussion": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "discussion_datetime", "record_datetime", "submit_datetime",
        "record_content", "dept_name",
    ),
    "rescue_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "rescue_begin_datetime", "rescue_end_datetime", "record_datetime",
        "submit_datetime", "record_content", "dept_name",
    ),
    "surgery_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "surgery_code", "surgery_name", "anesthesia_method",
        "surgery_begin_time", "surgery_end_time", "record_datetime",
        "submit_datetime", "surgery_process", "record_content", "dept_name",
    ),
    "pre_surgery_summary": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content", "dept_name",
    ),
    "anesthesia_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "anesthesia_method", "record_datetime", "submit_datetime",
        "record_content", "dept_name",
    ),
    "post_surgery_course": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content", "dept_name",
    ),
    "inpat_nondrug_order": (
        *_BASE_KEYS, "order_id", "order_name", "order_type", "order_status",
        "prescribed_datetime", "planned_start_datetime", "planned_end_datetime",
        "carried_datetime", "canceled_datetime", "dept_name",
    ),
    "inpat_drug_order": (
        *_BASE_KEYS, "order_id", "order_name", "drug_name", "order_type",
        "order_status", "dosage", "dosage_unit", "administration_route",
        "frequency", "prescribed_datetime", "planned_start_datetime",
        "planned_end_datetime", "canceled_datetime", "dept_name",
    ),
    "exam_item_report": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "exam_id", "exam_no", "item_name", "exam_name", "exam_type",
        "exam_findings", "exam_conclusion", "report_time", "record_content",
    ),
    "labtest_master": (
        *_BASE_KEYS, "test_id", "order_id", "labtest_subject", "specimen",
        "request_datetime", "report_datetime",
    ),
    "labtest_item_report": (
        *_BASE_KEYS, "document_id", "test_id", "test_no", "item_code",
        "item_name", "result", "unit", "reference_range", "abnormal_indicator",
        "report_time",
    ),
    "crisis_value_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content", "dept_name",
    ),
    "diagnosis": (
        *_BASE_KEYS, "diagnosis_id", "diagnosis_name", "diagnosis_code",
        "main_diag_flag", "diagnosis_type",
    ),
    "consultation_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content", "dept_name",
    ),
    "pathology_report": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "report_time", "record_content", "diagnosis_conclusion", "specimen_name",
    ),
    "shift_handover_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content", "dept_name",
    ),
    **{name: (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content",
        "transfer_date", "transferout_department", "transferin_department", "transfer_purpose",
    ) for name in ("transfer_in_record", "transfer_out_record")},
    "transfer_record": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content", "dept_name",
    ),
    "stage_summary": (
        *_BASE_KEYS, "document_id", "document_title", "document_status",
        "record_datetime", "submit_datetime", "record_content", "dept_name",
    ),
}

_CBC_NAMES = (
    "白细胞计数", "中性粒细胞百分数", "淋巴细胞百分数", "单核细胞百分数",
    "嗜酸性粒细胞百分数", "嗜碱性粒细胞百分数", "中性粒细胞绝对数", "淋巴细胞绝对数",
    "单核细胞绝对数", "嗜酸性粒细胞绝对数", "嗜碱性粒细胞绝对数", "红细胞计数",
    "血红蛋白", "红细胞比容", "平均红细胞体积", "平均红细胞血红蛋白量",
    "平均红细胞血红蛋白浓度", "红细胞体积分布宽度SD", "红细胞体积分布宽度CV", "血小板计数",
    "平均血小板体积", "血小板比容", "血小板体积分布宽度", "大型血小板比率",
)
_URINE_ITEMS = (
    ("AA081", "白细胞", "阴性"), ("AA082", "酮体定性", "阴性"), ("AA083", "亚硝酸盐", "阴性"),
    ("AA084", "尿胆原定性", "Normal"), ("AA085", "尿胆红素定性", "阴性"), ("AA086", "尿葡萄糖", "阴性"),
    ("AA087", "尿比重", "1.020"), ("AA088", "隐血", "阴性"), ("AA089", "尿蛋白定性", "阴性"),
    ("AA090", "酸碱度", "6.0"),
)


class _SQLiteConn:
    """兼容 PostgreSQL 只读事务与类型转换语法的内存 SQLite 连接包装器。"""

    def __init__(self, raw: Any):
        self._c = raw

    def __enter__(self) -> "_SQLiteConn":
        return self

    def __exit__(self, *args: Any) -> bool:
        return False

    def execution_options(self, **_: Any) -> "_SQLiteConn":
        return self

    def begin(self) -> Any:
        return nullcontext()

    def begin_nested(self) -> Any:
        return nullcontext()

    def exec_driver_sql(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        u = str(sql).strip().upper()
        if u.startswith("SET TRANSACTION") or u.startswith("SET LOCAL"):
            return None
        return self._c.exec_driver_sql(sql, *args, **kwargs)

    def execute(self, st: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
        return self._c.execute(st) if params is None else self._c.execute(st, params)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._c, name)


class _SQLiteEng:
    def __init__(self, eng: Any, raw: Any):
        self._e = eng
        self._raw = raw

    def connect(self) -> _SQLiteConn:
        return _SQLiteConn(self._raw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._e, name)


class _SpyStubLLMClient:
    """离线确定性 LLM 替身：记录调用次数并按规则返回受控 JSON，零外网调用。"""

    def __init__(self, responder: Callable[[str], Mapping[str, Any] | str] | None = None):
        self._responder = responder
        self.calls: list[str] = []
        self.model = "biz52-offline-stub"
        self.endpoint = "offline://biz52-stub"
        self.timeout = 30

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        payload: Any = self._responder(prompt) if self._responder else {}
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        self.calls.append(prompt)
        return {
            "text": text,
            "content": text,
            "raw_text": text,
            "finish_reason": "stop",
            "choices": [{"finish_reason": "stop", "message": {"content": text}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            "_api_time": 0.001,
        }

    async def chat_completion(self, messages: Any = None, **kwargs: Any) -> dict[str, Any]:
        prompt = ""
        if isinstance(messages, list):
            prompt = "\n".join(str(m.get("content") or "") for m in messages if isinstance(m, dict))
        return await self.generate(prompt, **kwargs)


def _make_task_settings() -> Settings:
    return Settings(
        _env_file=None,
        JWT_SECRET="biz52-unit-acceptance-secret-32-chars",
        LUXIAN_0609_CUSTOMER_AGGREGATION_ENABLED=True,
        LUXIAN_0609_MAINLINE_RULE_DECISION_ENABLED=True,
        LUXIAN_0609_UNIFIED_ENGINE_ENABLED=True,
        LUXIAN_0609_NATIVE_BASIC_TIMELINESS_ENABLED=True,
        LUXIAN_0609_TRIGGER_GATE_ENABLED=False,
    )


def _horizon_final(
    admit: str = "2026-11-22 08:00:00",
    discharge: str = "2026-12-07 10:00:00",
) -> dict[str, str]:
    return build_record_evaluation_horizon_snapshot(
        [
            {
                "record_id": _IDENTITY[2],
                "institute_id": _IDENTITY[0],
                "patient_id": _IDENTITY[1],
                "visit_id": _IDENTITY[2],
                "scope": "final",
                "admission_datetime": admit,
                "discharge_datetime": discharge,
            }
        ],
        task_frozen_date="2026-12-10",
    )[0]


def _base_visit(
    *,
    admit: str = "2026-11-22 08:00:00",
    discharge: str | None = "2026-12-07 10:00:00",
    admit_submit: str = "2026-11-22 10:00:00",
    chief: str = "反复咳嗽咳痰3天",
    hpi: str = "患者3天前受凉后出现咳嗽咳痰伴低热，门诊拟社区获得性肺炎收入院。",
    diag: str = "1. 社区获得性肺炎",
) -> dict[str, list[dict[str, Any]]]:
    reg: dict[str, Any] = {"admission_datetime": admit}
    if discharge is not None:
        reg["discharge_datetime"] = discharge
    return {
        "inpat_registration": [reg],
        "admission_record": [
            {
                "document_id": "ADM-1",
                "document_title": "入院记录",
                "document_status": "Save",
                "admission_datetime": admit,
                "submit_datetime": admit_submit,
                "chief_complaint": chief,
                "history_of_present_illness": hpi,
                "record_content": f"主诉：{chief}。\n现病史：{hpi}\n初步诊断：{diag}\n",
            }
        ],
    }


def _capture_cdm_snapshot(
    tables_data: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    extra_columns: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    extra_cols_map = extra_columns or {}
    effective_schema: dict[str, tuple[str, ...]] = {
        t: tuple(dict.fromkeys([*cols, *(extra_cols_map.get(t) or ())]))
        for t, cols in _PROD_CDM_20261211_TABLES.items()
    }
    assert not (set(tables_data) - set(effective_schema)), "合成表必须有对应结构，禁止静默漏读"
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, future=True)
    raw_conn = eng.connect()
    try:
        raw_conn.exec_driver_sql('ATTACH DATABASE ":memory:" AS cdm')
        for t, cols in effective_schema.items():
            col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
            raw_conn.exec_driver_sql(f'CREATE TABLE cdm."{t}" ({col_defs})')
            cols_set = set(cols)
            for row in tables_data.get(t, ()):
                extra = set(row) - cols_set
                if extra:
                    raise AssertionError(f"表 {t} 包含 20261211 CDM 不存在的列: {sorted(extra)}")
                full: dict[str, Any] = {}
                for k, v in zip(_BASE_KEYS, _IDENTITY):
                    if k in cols_set:
                        full[k] = v
                full.update(row)
                ks = [k for k in full if k in cols_set]
                raw_conn.exec_driver_sql(
                    f'INSERT INTO cdm."{t}" (' + ", ".join(f'"{k}"' for k in ks) + ") VALUES ("
                    + ", ".join(f":{k}" for k in ks) + ")",
                    {k: full[k] for k in ks},
                )
        compat = _SQLiteEng(eng, raw_conn)
        present = set(effective_schema)

        class _Insp:
            def has_table(self, t: str, schema: str | None = None) -> bool:
                return schema == "cdm" and t in present

            def get_table_names(self, schema: str | None = None) -> list[str]:
                return sorted(present) if schema == "cdm" else []

            def get_view_names(self, schema: str | None = None) -> list[str]:
                return []

            def get_columns(self, t: str, schema: str | None = None) -> list[dict[str, str]]:
                return [{"name": c} for c in effective_schema.get(t, ())] if schema == "cdm" and t in present else []

        fake_report = {
            "read_only": True,
            "account_read_only": True,
            "dependencies": [{"table": t, "status": "structure_ready"} for t in present],
        }
        if hasattr(assembly._get_table_columns, "cache_clear"):
            assembly._get_table_columns.cache_clear()
        with (
            patch.object(clinical, "configured", return_value=True),
            clinical.selected({"id": "independent_cdm", "binding": "synth-biz52"}),
            patch.object(assembly, "_source_engine", return_value=compat),
            patch.object(assembly, "engine", compat),
            patch.object(assembly, "_get_table_columns", side_effect=lambda s, t: list(effective_schema.get(t, ())) if t in present else []),
            patch.object(reader.bundle_assembly, "engine", compat),
            patch.object(reader.bundle_assembly, "_get_table_columns", side_effect=lambda s, t: list(effective_schema.get(t, ())) if t in present else []),
            patch.object(reader, "_case_source_schema", return_value="cdm"),
            patch.object(clinical_source_contract, "inspect_source", return_value=fake_report),
            patch.object(cdm_publication_evidence, "read_publication", return_value={"status": "metadata_unavailable", "rows": {}}),
            patch.object(capture, "inspect", return_value=_Insp()),
            patch.object(SichuanQCService, "_resolve_primary_diagnosis_context", return_value=None),
            patch.object(primary_proj, "capture_into", return_value=None),
            patch.object(daily_proj, "read_manifest", return_value=None),
        ):
            return capture.capture(identity=_IDENTITY)
    finally:
        raw_conn.close()
        eng.dispose()


async def _evaluate_rules(
    *,
    rule_ids: list[str],
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    horizon_snap: dict[str, str] | None = None,
    llm_responder: Callable[[str], Mapping[str, Any] | str] | None = None,
    extra_columns: Mapping[str, Sequence[str]] | None = None,
) -> tuple[dict[str, dict[str, Any]], _SpyStubLLMClient]:
    state = _capture_cdm_snapshot(tables, extra_columns=extra_columns)
    client = _SpyStubLLMClient(llm_responder)
    with (
        patch.object(clinical, "configured", return_value=True),
        clinical.selected({"id": "independent_cdm", "binding": "synth-biz52"}),
        snapshot_ctx.activate(state),
    ):
        service = object.__new__(SichuanQCService)
        service.client = service.adjudicator_client = client
        bundle = {
            "scene": (horizon_snap or {}).get("record_scene", "final"),
            "source_schema": "cdm",
            "visit_id": _IDENTITY[2],
            "institute_id": _IDENTITY[0],
            "patient_id": _IDENTITY[1],
            "record_id": _IDENTITY[2],
            "evaluation_horizon_snapshot": horizon_snap,
        }
        data = await service.evaluate_running_final_bundle_input(
            bundle,
            rule_set_key=LUXIAN_0609_RULE_SET_KEY,
            rule_ids=rule_ids,
            evaluation_as_of_date="2026-12-10",
            task_settings=_make_task_settings(),
            use_execution_cache=False,
        )
    ref = CaseRef(*_IDENTITY)
    by_rule: dict[str, dict[str, Any]] = {}
    for published in data.get("parsed_evaluation_results") or []:
        rid = str(published.get("rule_id") or "")
        item_with_id = {**published, **ref.as_dict(), "record_id": ref.visit_id, "record_key": ref.as_key()}
        safe_item = ws_mod.project_customer_safe_result_item(item_with_id, hmac_key=_HMAC_KEY)
        by_rule[rid] = {
            "published": published,
            "safe_item": safe_item,
            "status": str(published.get("result_status") or published.get("status") or ""),
            "reason_code": str(published.get("reason_code") or ""),
            "findings": str(published.get("findings") or ""),
            "suggestion": str(published.get("suggestion") or ""),
        }
    return by_rule, client


def _role_views(safe_item: Mapping[str, Any], *, rule_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ref = CaseRef(*_IDENTITY)
    envelope = {
        "job_id": f"biz52-{rule_id}",
        "record_ref": keyed_ref("rec", ref.as_key(), hmac_key=_HMAC_KEY),
        "items": [dict(safe_item)],
        "failed_rules": [],
        "failed_records": [],
    }
    admin_view = project_saved_result(envelope, restricted=False, single_record=True)
    doctor_view = project_saved_result(envelope, restricted=True, single_record=True)
    return list(admin_view.get("items") or []), list(doctor_view.get("items") or [])


def _stub_cv(events_by_idx: list[list[dict[str, Any]]]) -> Callable[[str], dict[str, Any]]:
    def _fn(prompt: str) -> dict[str, Any]:
        if '"candidate_doc_ids"' in prompt and "待核对材料：" in prompt:
            body = prompt.split("待核对材料：", 1)[1].split("请只返回严格 JSON", 1)[0].strip()
            data = json.loads(body)
            evs = list(data.get("events") or [])
            docs = list(data.get("documents") or [])
            quote = ""
            if events_by_idx and events_by_idx[0]:
                quote = str(events_by_idx[0][0].get("quote") or "")
            if len(evs) == 1 and len(docs) == 1 and quote and quote in str(docs[0].get("content") or ""):
                return {
                    "results": [{
                        "event_id": str(evs[0]["event_id"]),
                        "status": "matched",
                        "doc_id": str(docs[0]["doc_id"]),
                        "evidence_quote": quote,
                    }]
                }
            return {
                "results": [
                    {"event_id": str(e["event_id"]), "status": "not_found", "doc_id": "", "evidence_quote": ""}
                    for e in evs
                ]
            }
        doc_refs = re.findall(r'"document_ref"\s*:\s*"([^"]+)"', prompt) or ["cv1"]
        docs = []
        for i, ref in enumerate(doc_refs):
            evs = events_by_idx[i] if i < len(events_by_idx) else (events_by_idx[-1] if events_by_idx else [])
            docs.append({"document_ref": ref, "events": evs})
        return {"schema_version": "lx0609-critical-value-disposition-v3", "documents": docs}

    return _fn


def _cv_ev(
    quote: str | None,
    stamp: str | None,
    *,
    first: str = "unknown",
    state: str = "performed",
    basis: str | None = None,
) -> dict[str, Any]:
    return {
        "execution_state": state,
        "first_disposition_state": first,
        "quote": quote,
        "disposition_time_quote": stamp,
        "first_basis_quote": basis if basis is not None else ("首次有效处置" if first == "confirmed" else None),
    }


def _active_52_rule_ids() -> list[str]:
    delivery = list(get_luxian_0609_customer_delivery_rule_ids())
    acceptance_only = set(get_luxian_0609_acceptance_only_rule_ids())
    active_ids, _paused_ids = partition_luxian_0609_rule_scope(delivery)
    return [rid for rid in active_ids if rid not in acceptance_only]


def test_biz52_formal_active_catalog_is_locked_at_52() -> None:
    """校验 LX0609 正式启用规则基线严格锁定为 52 条（排除暂停/验收专用/排除项）。"""
    all_rules = load_luxian_0609_rules()
    delivery = list(get_luxian_0609_customer_delivery_rule_ids())
    acceptance_only = set(get_luxian_0609_acceptance_only_rule_ids())
    active_ids, paused_ids = partition_luxian_0609_rule_scope(delivery)
    active_52 = [rid for rid in active_ids if rid not in acceptance_only]

    assert len(all_rules) == 90
    assert len(delivery) == 85
    assert len(LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS) == 5
    assert len(paused_ids) == 31
    assert len(acceptance_only) == 2
    assert len(active_52) == 52
    assert len(set(active_52)) == 52


@pytest.mark.asyncio
async def test_biz52_all_52_active_rules_end_to_end_and_067_dual_role_roundtrip(tmp_path: Path) -> None:
    """全量 52 条规则经真实 cdm-auto-v1 取材、执行、067 落库跨会话重读与双角色投影，零异常零越权。"""
    active_52 = _active_52_rule_ids()
    by_rule_empty, _ = await _evaluate_rules(rule_ids=active_52, tables={})
    assert set(by_rule_empty.keys()) == set(active_52)
    for rid, res in by_rule_empty.items():
        assert res["status"] != "technical_error", f"{rid} 空材料出现技术失败: {res}"
        adm_items, doc_items = _role_views(res["safe_item"], rule_id=rid)
        assert len(adm_items) == 1
        assert len(doc_items) == 0, f"{rid} 空材料泄露至医生端: {doc_items}"

    # 3 条确定违规样本验证确定问题产出 + 067 落库后跨会话重读与双角色隔离
    same_hpi = (
        "患者于3天前无明显诱因出现畏寒发热，最高体温39.2℃，伴剧烈咳嗽、咳黄色脓痰及右侧胸痛，"
        "院外自服退热药效果欠佳，遂来我院急诊查胸部CT提示右下肺片状实变影，门诊以肺炎收入院。"
    )
    tables = _base_visit(hpi=same_hpi)
    tables["first_course_record"] = [{
        "document_id": "FC-BIZ52",
        "document_title": "首次病程记录",
        "document_status": "Save",
        "record_datetime": "2026-11-22 16:05:00",
        "submit_datetime": "2026-11-22 16:05:00",
        "case_characteristic": same_hpi,
        "record_content": f"一、病例特点：{same_hpi}",
    }]
    tables["surgery_record"] = [{
        "document_id": "SURG-BIZ52",
        "document_title": "手术记录",
        "document_status": "Save",
        "surgery_code": "51.2300",
        "surgery_name": "腹腔镜胆囊切除术",
        "anesthesia_method": "全身麻醉",
        "surgery_begin_time": "2026-11-25 09:00:00+08:00",
        "surgery_end_time": "2026-11-25 11:00:00+08:00",
        "record_datetime": "2026-11-26 15:00:00",
        "submit_datetime": "2026-11-26 15:00:00",
        "surgery_process": "全麻下顺利行腹腔镜胆囊切除术。",
        "record_content": "手术名称：腹腔镜胆囊切除术。",
    }]
    by_rule_defects, _ = await _evaluate_rules(
        rule_ids=["LX0609-01-02-01", "LX0609-12-01-01", "LX0609-04-02-01"],
        tables=tables,
    )
    for rid in ("LX0609-01-02-01", "LX0609-12-01-01", "LX0609-04-02-01"):
        assert by_rule_defects[rid]["status"] == "non_compliant"

    ref = CaseRef(*_IDENTITY)
    merged_52 = [
        {**(by_rule_defects[rid]["safe_item"] if rid in by_rule_defects else by_rule_empty[rid]["safe_item"]), **ref.as_dict(), "record_id": ref.visit_id}
        for rid in active_52
    ]

    db_path = tmp_path / "biz52_067.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    ws = ws_mod.CustomQCWorkspaceService()
    ws._batch_job_table.metadata.create_all(engine)
    ws._record_result_envelope_table.metadata.create_all(engine)
    job_id = "job-biz52-roundtrip"
    now = datetime.now(timezone.utc)
    rec_ref = keyed_ref("rec", ref.as_key(), hmac_key=_HMAC_KEY)
    envelope = {
        "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
        "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
        "job_id": job_id,
        "root_job_id": job_id,
        "record_ref": rec_ref,
        "record_id": ref.visit_id,
        "institute_id": ref.institute_id,
        "patient_id": ref.patient_id,
        "visit_id": ref.visit_id,
        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": RULE_SET_VERSION,
        "items": merged_52,
    }
    try:
        with sessions() as write_db:
            write_db.execute(
                sa.insert(ws._batch_job_table).values(
                    id=job_id,
                    draft_id="sichuan-rule-library",
                    job_kind="sichuan_batch",
                    rule_code=LUXIAN_0609_RULE_SET_KEY,
                    rule_name="BIZ52",
                    scene="final",
                    scope="selected_records",
                    status="completed",
                    total_records=1,
                    success_count=1,
                    failed_count=0,
                    created_by="biz52-admin",
                    created_at=now,
                    updated_at=now,
                    finished_at=now,
                    filters_json=json.dumps(
                        {
                            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                            "rule_set_version": RULE_SET_VERSION,
                            "selected_rule_ids": active_52,
                            "rule_ids": active_52,
                            "record_refs": [ref.as_dict()],
                            "customer_rule_count": len(active_52),
                        },
                        ensure_ascii=False,
                    ),
                    record_ids_json=json.dumps([ref.visit_id]),
                    summary_json=json.dumps(
                        {
                            "execution_status": "completed",
                            "total_records": 1,
                            "success_count": 1,
                            "failed_count": 0,
                            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                            "rule_set_version": RULE_SET_VERSION,
                        },
                        ensure_ascii=False,
                    ),
                    items_json=json.dumps(merged_52, ensure_ascii=False),
                    failed_records_json="[]",
                )
            )
            write_db.execute(
                sa.insert(ws._record_result_envelope_table).values(
                    id="env-biz52-unit-1",
                    job_id=job_id,
                    root_job_id=job_id,
                    created_by="biz52-admin",
                    record_id=ref.visit_id,
                    institute_id=ref.institute_id,
                    patient_id=ref.patient_id,
                    visit_id=ref.visit_id,
                    rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                    rule_set_version=RULE_SET_VERSION,
                    envelope_json=json.dumps(envelope, ensure_ascii=False),
                    result_count=len(merged_52),
                    created_at=now,
                    updated_at=now,
                )
            )
            write_db.commit()

        with (
            patch.object(ws_mod, "_session", sessions),
            patch.object(ws_mod, "customer_safe_projection_key", return_value=_HMAC_KEY),
        ):
            job = ws.get_batch_job(job_id=job_id, created_by="biz52-admin")
            assert job is not None
            hydrated = ws._load_batch_job_canonical_items(job=job, allow_partial=False)
            assert len(hydrated) == 52
            admin_items = list(project_saved_result({"items": hydrated, "failed_records": []}, restricted=False).get("items") or [])
            doctor_items = list(project_saved_result({"items": hydrated, "failed_records": []}, restricted=True).get("items") or [])
            assert len(admin_items) == 52
            assert len(doctor_items) == 3
            assert {it["rule_id"] for it in doctor_items} == {
                "LX0609-01-02-01",
                "LX0609-12-01-01",
                "LX0609-04-02-01",
            }
            for doc_item in doctor_items:
                assert doc_item["status"] == "non_compliant"
                assert str(doc_item.get("findings") or doc_item.get("conclusion") or "").strip()
                assert str(doc_item.get("suggestion") or "").strip()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_biz52_priority_010201_boundaries_and_submit_only_asymmetry() -> None:
    """01-02-01：7h59m/8h00m/8h01m 边界 + 现场 B 例仅 submit_datetime 不对称性 + 作废防误报。"""
    def _case(
        *,
        rec_dt: str | None,
        sub_dt: str,
        status: str = "Save",
        content: str = "一、病例特点：患者咳嗽发热3天。\n二、初步诊断：肺炎。\n三、诊疗计划：抗感染治疗。",
    ) -> dict[str, list[dict[str, Any]]]:
        d = _base_visit()
        row: dict[str, Any] = {
            "document_id": "FC-1",
            "document_title": "首次病程记录",
            "document_status": status,
            "submit_datetime": sub_dt,
            "record_content": content,
        }
        if rec_dt is not None:
            row["record_datetime"] = rec_dt
        d["first_course_record"] = [row]
        return d

    r_759, _ = await _evaluate_rules(rule_ids=["LX0609-01-02-01"], tables=_case(rec_dt=None, sub_dt="2026-11-22 15:59:00"))
    assert r_759["LX0609-01-02-01"]["status"] == "compliant"

    r_800, _ = await _evaluate_rules(rule_ids=["LX0609-01-02-01"], tables=_case(rec_dt=None, sub_dt="2026-11-22 16:00:00"))
    assert r_800["LX0609-01-02-01"]["status"] == "compliant"

    r_801_rec, _ = await _evaluate_rules(rule_ids=["LX0609-01-02-01"], tables=_case(rec_dt="2026-11-22 16:01:00", sub_dt="2026-11-22 16:01:00"))
    assert r_801_rec["LX0609-01-02-01"]["status"] == "non_compliant"
    assert r_801_rec["LX0609-01-02-01"]["reason_code"] == "threshold_exceeded"

    r_field_b, _ = await _evaluate_rules(rule_ids=["LX0609-01-02-01"], tables=_case(rec_dt=None, sub_dt="2026-11-22 17:25:09"))
    assert r_field_b["LX0609-01-02-01"]["status"] == "data_gap"
    assert r_field_b["LX0609-01-02-01"]["reason_code"] == "document_completion_time_missing"

    r_void, _ = await _evaluate_rules(rule_ids=["LX0609-01-02-01"], tables=_case(rec_dt="2026-11-22 19:00:00", sub_dt="2026-11-22 19:00:00", status="已作废"))
    assert r_void["LX0609-01-02-01"]["status"] == "data_gap"


@pytest.mark.asyncio
async def test_biz52_priority_060103_mri_and_unrelated_ultrasound() -> None:
    """06-01-03：生产缺 exam_master + 裸状态执行 MRI 与无关彩超防吞单、防误报。"""
    d = _base_visit()
    d["inpat_nondrug_order"] = [{
        "order_id": "ORD-MRI-1",
        "order_name": "腰椎MRI平扫",
        "order_type": "长期医嘱",
        "order_status": "执行",
        "prescribed_datetime": "2026-11-23 09:00:00",
        "planned_start_datetime": "2026-11-23 09:00:00",
    }]
    d["exam_item_report"] = [{
        "document_id": "EXR-US1",
        "document_title": "肌骨彩超报告",
        "document_status": "Save",
        "exam_id": "EX-US1",
        "exam_no": "EX-US1",
        "item_name": "右侧肩关节肌骨彩超",
        "exam_name": "肌骨彩超",
        "exam_type": "US",
        "exam_findings": "肌腱连续性好",
        "exam_conclusion": "未见明显异常",
        "report_time": "2026-11-23 15:00:00",
        "record_content": "检查项目：肌骨彩超。结论：未见明显异常。",
    }]
    res, _ = await _evaluate_rules(rule_ids=["LX0609-06-01-03"], tables=d)
    r = res["LX0609-06-01-03"]
    assert r["status"] == "data_gap"
    _, doc_items = _role_views(r["safe_item"], rule_id="LX0609-06-01-03")
    assert doc_items == []
    assert "腰椎MRI平扫" in r["findings"]


@pytest.mark.asyncio
async def test_biz52_priority_060401_schema_attribution_and_discovered_key_conflict_fp() -> None:
    """06-04-01：20261211 缺关联列归因、补齐 test_id 边界/防误报，以及新发现的单表缺 report_id 键冲突 FP。"""
    lm = {
        "test_id": "LAB-K1", "labtest_subject": "急诊电解质", "specimen": "血清",
        "request_datetime": "2026-11-24 09:00:00", "report_datetime": "2026-11-24 10:00:00",
    }
    li = {
        "document_id": "LIR-LAB-K1", "test_id": "LAB-K1", "test_no": "LAB-K1",
        "item_code": "K", "item_name": "血清钾", "result": "6.8", "unit": "mmol/L",
        "abnormal_indicator": "PH", "report_time": "2026-11-24 10:00:00",
    }
    lm_na = {
        "test_id": "LAB-NA1", "labtest_subject": "急诊电解质", "specimen": "血清",
        "request_datetime": "2026-11-24 09:00:00", "report_datetime": "2026-11-24 10:00:00",
    }
    li_na = {
        "document_id": "LIR-LAB-NA1", "test_id": "LAB-NA1", "test_no": "LAB-NA1",
        "item_code": "NA", "item_name": "血清钠", "result": "118", "unit": "mmol/L",
        "abnormal_indicator": "PL", "report_time": "2026-11-24 10:00:00",
    }

    # 1. 专表无编号，血清钾及结果唯一匹配时，按书写时间核对。
    d_prod = _base_visit()
    d_prod["labtest_master"], d_prod["labtest_item_report"] = [lm], [li]
    d_prod["crisis_value_record"] = [{
        "document_id": "CV-PROD", "document_title": "危急值处置记录", "document_status": "Save",
        "record_datetime": "2026-11-24 15:59:00", "submit_datetime": "2026-11-24 15:59:00",
        "record_content": "血清钾6.8mmol/L危急值，2026-11-24 15:59予葡萄糖酸钙静推降钾处理。",
    }]
    r_prod, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_prod,
        llm_responder=_stub_cv([[_cv_ev("2026-11-24 15:59予葡萄糖酸钙静推降钾处理。", "2026-11-24 15:59")]]),
    )
    assert r_prod["LX0609-06-04-01"]["status"] == "compliant"
    assert r_prod["LX0609-06-04-01"]["published"]["customer_display_facts"]["event_results"][0]["record_time"] == "2026-11-24 15:59:00"

    # 2. 书写在 5h59m 内合规。晚记不能从模型回复认定首次处置。
    ext_cols = {"crisis_value_record": ("report_id", "test_id")}
    d_ok = copy.deepcopy(d_prod)
    d_ok["crisis_value_record"][0]["test_id"] = "LAB-K1"
    r_ok, stub_ok = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_ok,
        extra_columns=ext_cols,
        llm_responder=_stub_cv([[_cv_ev("2026-11-24 15:59予葡萄糖酸钙静推降钾处理。", "2026-11-24 15:59")]]),
    )
    assert r_ok["LX0609-06-04-01"]["status"] == "compliant"
    assert not stub_ok.calls

    d_8h = _base_visit()
    d_8h["labtest_master"], d_8h["labtest_item_report"] = [lm], [li]
    d_8h["crisis_value_record"] = [{
        "document_id": "CV-8H", "document_title": "危急值处置记录", "document_status": "Save",
        "record_datetime": "2026-11-24 18:00:00", "submit_datetime": "2026-11-24 18:00:00",
        "record_content": "血清钾6.8mmol/L危急值，2026-11-24 18:00首次有效处置，予降钾治疗。",
        "test_id": "LAB-K1",
    }]
    r_8h, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_8h,
        extra_columns=ext_cols,
        llm_responder=_stub_cv([[_cv_ev("2026-11-24 18:00首次有效处置，予降钾治疗。", "2026-11-24 18:00", first="confirmed", basis="首次有效处置")]]),
    )
    assert r_8h["LX0609-06-04-01"]["status"] == "data_gap"
    assert r_8h["LX0609-06-04-01"]["published"]["customer_display_facts"]["event_results"][0]["interval_hours"] == 8

    d_unk = _base_visit()
    d_unk["labtest_master"], d_unk["labtest_item_report"] = [lm], [li]
    d_unk["crisis_value_record"] = [{
        "document_id": "CV-UNK", "document_title": "危急值处置记录", "document_status": "Save",
        "record_datetime": "2026-11-24 18:00:00", "submit_datetime": "2026-11-24 18:00:00",
        "record_content": "血清钾6.8mmol/L危急值，首次处置时间不详。",
        "test_id": "LAB-K1",
    }]
    r_unk, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_unk,
        extra_columns=ext_cols,
        llm_responder=_stub_cv([[_cv_ev(None, None, first="unknown", state="unknown")]]),
    )
    assert r_unk["LX0609-06-04-01"]["status"] == "data_gap"

    # 3. 双表均含 report_id 时，report_id(血钾) 与 test_id(血钠) 冲突被正确拦截为 data_gap
    d_conf_both = _base_visit()
    d_conf_both["labtest_master"] = [lm, lm_na]
    d_conf_both["labtest_item_report"] = [{**li, "report_id": "LAB-K1"}, {**li_na, "report_id": "LAB-NA1"}]
    d_conf_both["crisis_value_record"] = [{
        "document_id": "CV-CONF-BOTH", "document_title": "危急值处置记录", "document_status": "Save",
        "record_datetime": "2026-11-24 18:00:00", "submit_datetime": "2026-11-24 18:00:00",
        "record_content": "危急值处置：18:00首次有效处置，予处理。",
        "report_id": "LAB-K1", "test_id": "LAB-NA1",
    }]
    r_conf_both, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_conf_both,
        extra_columns={**ext_cols, "labtest_item_report": ("report_id",)},
        llm_responder=_stub_cv([[_cv_ev("18:00首次有效处置，予处理。", "18:00", first="confirmed", basis="首次有效处置")]]),
    )
    assert r_conf_both["LX0609-06-04-01"]["status"] == "data_gap"

    # 4. 修复后验证（原 060401_ext_key_conflict_k_vs_na）：labtest_item_report 无 report_id（20261211 结构），
    #    crisis_value_record 同时提供冲突的 report_id=LAB-K1 与 test_id=LAB-NA1 时，必须拦截为 association_failed，
    #    管理员可见具体关联冲突原因，医生端零错误指控。
    d_conf_prod = _base_visit()
    d_conf_prod["labtest_master"] = [lm, lm_na]
    d_conf_prod["labtest_item_report"] = [li, li_na]
    d_conf_prod["crisis_value_record"] = [{
        "document_id": "CV-CONF-PROD", "document_title": "危急值处置记录", "document_status": "Save",
        "record_datetime": "2026-11-24 18:00:00", "submit_datetime": "2026-11-24 18:00:00",
        "record_content": "危急值处置：18:00首次有效处置，予处理。",
        "report_id": "LAB-K1", "test_id": "LAB-NA1",
    }]
    r_conf_prod, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_conf_prod,
        extra_columns=ext_cols,
        llm_responder=_stub_cv([[_cv_ev("18:00首次有效处置，予处理。", "18:00", first="confirmed", basis="首次有效处置")]]),
    )
    item_conf = r_conf_prod["LX0609-06-04-01"]
    assert item_conf["status"] == "data_gap"
    assert item_conf["reason_code"] == "association_failed"
    assert "冲突" in item_conf["findings"] or "关联" in item_conf["findings"]
    ev_outcomes = {
        ev["critical_item_names"][0]: (ev["outcome"], ev["event_status"])
        for ev in item_conf["published"]["customer_display_facts"]["event_results"]
    }
    assert ev_outcomes == {
        "血清钾": ("association_failed", "data_gap"),
        "血清钠": ("association_failed", "data_gap"),
    }
    adm_items, doc_items = _role_views(item_conf["safe_item"], rule_id="LX0609-06-04-01")
    assert len(adm_items) == 1 and adm_items[0]["reason_code"] == "association_failed"
    assert doc_items == []


@pytest.mark.asyncio
async def test_biz52_060401_key_association_matrix_order_invariance_and_dual_role_api(tmp_path: Path) -> None:
    """06-04-01 键关联全矩阵对照 + 输入反序不变性 + 真实保存与双角色 HTTP API 隔离验证。"""
    lm_k = {
        "test_id": "LAB-K1", "labtest_subject": "急诊电解质", "specimen": "血清",
        "request_datetime": "2026-11-24 09:00:00", "report_datetime": "2026-11-24 10:00:00",
    }
    li_k = {
        "document_id": "LIR-LAB-K1", "test_id": "LAB-K1", "test_no": "LAB-K1",
        "item_code": "K", "item_name": "血清钾", "result": "6.8", "unit": "mmol/L",
        "abnormal_indicator": "PH", "report_time": "2026-11-24 10:00:00",
    }
    lm_na = {
        "test_id": "LAB-NA1", "labtest_subject": "急诊电解质", "specimen": "血清",
        "request_datetime": "2026-11-24 09:00:00", "report_datetime": "2026-11-24 10:00:00",
    }
    li_na = {
        "document_id": "LIR-LAB-NA1", "test_id": "LAB-NA1", "test_no": "LAB-NA1",
        "item_code": "NA", "item_name": "血清钠", "result": "118", "unit": "mmol/L",
        "abnormal_indicator": "PL", "report_time": "2026-11-24 10:00:00",
    }
    lm_ca = {
        "test_id": "LAB-CA1", "labtest_subject": "急诊电解质", "specimen": "血清",
        "request_datetime": "2026-11-24 09:00:00", "report_datetime": "2026-11-24 10:00:00",
    }
    li_ca = {
        "document_id": "LIR-LAB-CA1", "test_id": "LAB-CA1", "test_no": "LAB-CA1",
        "item_code": "CA", "item_name": "血清钙", "result": "1.55", "unit": "mmol/L",
        "abnormal_indicator": "PL", "report_time": "2026-11-24 10:00:00",
    }
    ext_cv = {"crisis_value_record": ("report_id", "test_id")}
    ext_both = {"crisis_value_record": ("report_id", "test_id"), "labtest_item_report": ("report_id",)}

    def _cv_row(doc_id: str, dt: str, text: str, **keys: Any) -> dict[str, Any]:
        return {
            "document_id": doc_id,
            "document_title": "危急值处置记录",
            "document_status": "Save",
            "record_datetime": dt,
            "submit_datetime": dt,
            "record_content": text,
            **keys,
        }

    # (1) 仅 report_id（但检验表无 report_id，仅含同名 test_id=LAB-K1）：不得假设不同类型编号同值即对应 -> association_failed
    d_only_rep_no_col = _base_visit()
    d_only_rep_no_col["labtest_master"], d_only_rep_no_col["labtest_item_report"] = [lm_k], [li_k]
    d_only_rep_no_col["crisis_value_record"] = [
        _cv_row("CV-REP-ONLY", "2026-11-24 12:00:00", "2026-11-24 12:00已予降钾处理。", report_id="LAB-K1")
    ]
    r1, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_only_rep_no_col,
        extra_columns=ext_cv,
        llm_responder=_stub_cv([[_cv_ev("2026-11-24 12:00已予降钾处理。", "2026-11-24 12:00")]]),
    )
    assert (r1["LX0609-06-04-01"]["status"], r1["LX0609-06-04-01"]["reason_code"]) == ("data_gap", "association_failed")

    # (2) 仅 report_id 且检验表含 report_id：单键关联不被误拦 -> compliant
    d_only_rep_ok = _base_visit()
    d_only_rep_ok["labtest_master"] = [lm_k]
    d_only_rep_ok["labtest_item_report"] = [{**li_k, "report_id": "REP-K1"}]
    d_only_rep_ok["crisis_value_record"] = [
        _cv_row("CV-REP-OK", "2026-11-24 16:00:00", "2026-11-24 16:00已予降钾处理。", report_id="REP-K1")
    ]
    r2, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_only_rep_ok,
        extra_columns=ext_both,
        llm_responder=_stub_cv([[_cv_ev("2026-11-24 16:00已予降钾处理。", "2026-11-24 16:00")]]),
    )
    assert r2["LX0609-06-04-01"]["status"] == "compliant"  # 恰好 6 小时合规

    # (3) 仅 test_id（检验表有/无 report_id 均可正常单键关联）：早晚并存合规 + 仅晚未明示首次待核
    d_early_late = _base_visit()
    d_early_late["labtest_master"], d_early_late["labtest_item_report"] = [lm_k], [li_k]
    d_early_late["crisis_value_record"] = [
        _cv_row("CV-E", "2026-11-24 12:00:00", "2026-11-24 12:00已予静推葡萄糖酸钙。", test_id="LAB-K1"),
        _cv_row("CV-L", "2026-11-24 18:00:00", "2026-11-24 18:00复查血钾下降。", test_id="LAB-K1"),
    ]
    r3, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_early_late,
        extra_columns=ext_cv,
        llm_responder=_stub_cv([
            [_cv_ev("2026-11-24 12:00已予静推葡萄糖酸钙。", "2026-11-24 12:00")],
            [_cv_ev("2026-11-24 18:00复查血钾下降。", "2026-11-24 18:00", first="not_first")],
        ]),
    )
    assert r3["LX0609-06-04-01"]["status"] == "compliant"

    d_late_only = _base_visit()
    d_late_only["labtest_master"], d_late_only["labtest_item_report"] = [lm_k], [li_k]
    d_late_only["crisis_value_record"] = [
        _cv_row("CV-LO", "2026-11-24 18:00:00", "2026-11-24 18:00予降钾治疗。", test_id="LAB-K1"),
    ]
    r3b, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_late_only,
        extra_columns=ext_cv,
        llm_responder=_stub_cv([[_cv_ev("2026-11-24 18:00予降钾治疗。", "2026-11-24 18:00", first="unknown")]]),
    )
    assert r3b["LX0609-06-04-01"]["status"] == "data_gap"

    # (4) 双键一致且专表有首次时刻，才可确定超时
    d_dual_ok = _base_visit()
    d_dual_ok["labtest_master"] = [lm_k]
    d_dual_ok["labtest_item_report"] = [{**li_k, "report_id": "REP-K1"}]
    d_dual_ok["crisis_value_record"] = [
        _cv_row("CV-DUAL-OK", "2026-11-24 18:00:00", "2026-11-24 18:00首次有效处置，予降钾治疗。", report_id="REP-K1", test_id="LAB-K1")
    ]
    d_dual_ok["crisis_value_record"][0]["first_disposition_time"] = "2026-11-24 18:00:00"
    r4, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_dual_ok,
        extra_columns={**ext_both, "crisis_value_record": (*ext_both["crisis_value_record"], "first_disposition_time")},
        llm_responder=_stub_cv([[_cv_ev("2026-11-24 18:00首次有效处置，予降钾治疗。", "2026-11-24 18:00", first="confirmed", basis="首次有效处置")]]),
    )
    assert (r4["LX0609-06-04-01"]["status"], r4["LX0609-06-04-01"]["reason_code"]) == ("non_compliant", "threshold_exceeded")

    # (5) 双键冲突输入反序对照（[K, Na] vs [Na, K]）：输出结论、原因码与事件明细完全一致
    def _conflict_tables(reversed_order: bool) -> dict[str, list[dict[str, Any]]]:
        d = _base_visit()
        d["labtest_master"] = [lm_na, lm_k] if reversed_order else [lm_k, lm_na]
        d["labtest_item_report"] = [li_na, li_k] if reversed_order else [li_k, li_na]
        d["crisis_value_record"] = [
            _cv_row("CV-CONF-ORD", "2026-11-24 18:00:00", "18:00首次有效处置，予处理。", report_id="LAB-K1", test_id="LAB-NA1")
        ]
        return d

    r_fwd, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=_conflict_tables(False),
        extra_columns=ext_cv,
        llm_responder=_stub_cv([[_cv_ev("18:00首次有效处置，予处理。", "18:00", first="confirmed", basis="首次有效处置")]]),
    )
    r_rev, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=_conflict_tables(True),
        extra_columns=ext_cv,
        llm_responder=_stub_cv([[_cv_ev("18:00首次有效处置，予处理。", "18:00", first="confirmed", basis="首次有效处置")]]),
    )
    assert r_fwd["LX0609-06-04-01"]["status"] == r_rev["LX0609-06-04-01"]["status"] == "data_gap"
    assert r_fwd["LX0609-06-04-01"]["reason_code"] == r_rev["LX0609-06-04-01"]["reason_code"] == "association_failed"
    assert r_fwd["LX0609-06-04-01"]["findings"] == r_rev["LX0609-06-04-01"]["findings"]
    assert (
        r_fwd["LX0609-06-04-01"]["published"]["customer_display_facts"]["event_results"]
        == r_rev["LX0609-06-04-01"]["published"]["customer_display_facts"]["event_results"]
    )

    # (6) 不同事件隔离：血钾/血钠存在冲突处置，同时独立的血钙有唯一键确认超时 -> 仅血钙报超时，血钾与血钠均保持 association_failed
    d_three = _base_visit()
    d_three["labtest_master"] = [lm_k, lm_na, lm_ca]
    d_three["labtest_item_report"] = [li_k, li_na, li_ca]
    d_three["crisis_value_record"] = [
        _cv_row("CV-CONF-KNA", "2026-11-24 18:00:00", "18:00首次有效处置，予处理。", report_id="LAB-K1", test_id="LAB-NA1"),
        _cv_row("CV-CA-8H", "2026-11-24 18:00:00", "2026-11-24 18:00首次有效处置，静推补钙。", test_id="LAB-CA1"),
    ]
    def _stub_three(prompt: str) -> dict[str, Any]:
        pairs = re.findall(r'"document_ref"\s*:\s*"([^"]+)"[^}]*?"body"\s*:\s*"((?:[^"\\]|\\.)*)"', prompt)
        docs = []
        for ref, raw_c in pairs:
            if "静推补钙" in raw_c:
                docs.append({"document_ref": ref, "events": [_cv_ev("2026-11-24 18:00首次有效处置，静推补钙。", "2026-11-24 18:00", first="confirmed", basis="首次有效处置")]})
            else:
                docs.append({"document_ref": ref, "events": [_cv_ev("18:00首次有效处置，予处理。", "18:00", first="confirmed", basis="首次有效处置")]})
        return {"schema_version": "lx0609-critical-value-disposition-v3", "documents": docs}

    d_three["crisis_value_record"][1]["first_disposition_time"] = "2026-11-24 18:00:00"
    r_three, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-04-01"],
        tables=d_three,
        extra_columns={"crisis_value_record": (*ext_cv["crisis_value_record"], "first_disposition_time")},
        llm_responder=_stub_three,
    )
    three_res = r_three["LX0609-06-04-01"]
    assert three_res["status"] == "non_compliant"
    three_ev = {
        ev["critical_item_names"][0]: (ev["outcome"], ev["event_status"])
        for ev in three_res["published"]["customer_display_facts"]["event_results"]
    }
    assert three_ev == {
        "血清钾": ("association_failed", "data_gap"),
        "血清钠": ("association_failed", "data_gap"),
        "血清钙": ("overdue", "non_compliant"),
    }
    assert "血清钙" in three_res["findings"]
    assert "血清钠" not in three_res["findings"]

    # (7) 真实 067 SQLite 落库、跨会话重读与双角色投影校验（冲突结果仅管理员可见，医生端零错误指控）
    ref = CaseRef(*_IDENTITY)
    saved_item = {**r_fwd["LX0609-06-04-01"]["safe_item"], **ref.as_dict(), "record_id": ref.visit_id}
    db_path = tmp_path / "biz52_060401_conflict_067.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    ws = ws_mod.CustomQCWorkspaceService()
    ws._batch_job_table.metadata.create_all(engine)
    ws._record_result_envelope_table.metadata.create_all(engine)
    job_id = "job-060401-key-conflict"
    now = datetime.now(timezone.utc)
    rec_ref = keyed_ref("rec", ref.as_key(), hmac_key=_HMAC_KEY)
    envelope = {
        "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
        "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
        "job_id": job_id,
        "root_job_id": job_id,
        "record_ref": rec_ref,
        "record_id": ref.visit_id,
        "institute_id": ref.institute_id,
        "patient_id": ref.patient_id,
        "visit_id": ref.visit_id,
        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": RULE_SET_VERSION,
        "items": [saved_item],
    }
    try:
        with sessions() as write_db:
            write_db.execute(
                sa.insert(ws._batch_job_table).values(
                    id=job_id,
                    draft_id="sichuan-rule-library",
                    job_kind="leaf",
                    rule_code=LUXIAN_0609_RULE_SET_KEY,
                    rule_name="060401键冲突回归",
                    scene="final",
                    scope="selected_records",
                    status="completed",
                    total_records=1,
                    success_count=1,
                    failed_count=0,
                    created_by="biz52-admin",
                    created_at=now,
                    updated_at=now,
                    finished_at=now,
                    filters_json=json.dumps({
                        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                        "rule_set_version": RULE_SET_VERSION,
                        "selected_rule_ids": ["LX0609-06-04-01"],
                        "rule_ids": ["LX0609-06-04-01"],
                        "record_refs": [ref.as_dict()],
                        "customer_rule_count": 1,
                    }, ensure_ascii=False),
                    record_ids_json=json.dumps([ref.visit_id]),
                    summary_json=json.dumps({"execution_status": "completed", "total_records": 1, "rule_count": 1}),
                    items_json=json.dumps([saved_item], ensure_ascii=False),
                    failed_records_json="[]",
                )
            )
            write_db.execute(
                sa.insert(ws._record_result_envelope_table).values(
                    id="env-060401-conf-1",
                    job_id=job_id,
                    root_job_id=job_id,
                    created_by="biz52-admin",
                    record_id=ref.visit_id,
                    institute_id=ref.institute_id,
                    patient_id=ref.patient_id,
                    visit_id=ref.visit_id,
                    rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                    rule_set_version=RULE_SET_VERSION,
                    envelope_json=json.dumps(envelope, ensure_ascii=False),
                    result_count=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            write_db.commit()

        with (
            patch.object(ws_mod, "_session", sessions),
            patch.object(ws_mod, "customer_safe_projection_key", return_value=_HMAC_KEY),
        ):
            job = ws.get_batch_job(job_id=job_id, created_by="biz52-admin")
            assert job is not None
            hydrated = ws._load_batch_job_canonical_items(job=job, allow_partial=False)
            admin_view = project_saved_result({"items": hydrated, "failed_records": []}, restricted=False)
            doctor_view = project_saved_result({"items": hydrated, "failed_records": []}, restricted=True)
            assert len(admin_view["items"]) == 1
            assert admin_view["items"][0]["status"] == "data_gap"
            assert admin_view["items"][0]["reason_code"] == "association_failed"
            assert doctor_view["items"] == []

        # (8) 真实 FastAPI 双角色 HTTP API（管理员 vs 受限演示/医生）：核对具体关联冲突归属与零误指控
        from fastapi.testclient import TestClient
        from app.core import security as security_mod
        from app.main import create_app
        from app.routers import qc_sichuan as qc_sichuan_router
        from app.services import clinical_sources, doctor_case_scope, saved_result_access

        async def _allow_doctor_case(_req: Any, _user: Any) -> None:
            return None

        admin_user = {
            "id": "biz52-admin", "username": "admin_060401", "account": "admin_060401",
            "role": "admin", "roles": ["admin"], "institute_id": ref.institute_id,
            "department": "医务质控科", "is_active": True, "is_demo_account": False, "token_version": 1,
        }
        demo_user = {
            "id": "biz52-admin", "username": "demo", "account": "demo",
            "role": "admin", "roles": ["admin"], "institute_id": ref.institute_id,
            "department": "呼吸内科", "is_active": True, "is_demo_account": True, "token_version": 1,
        }
        doctor_user = {
            "id": "biz52-doctor", "username": "doc_060401", "account": "doc_060401",
            "role": "doctor", "roles": ["doctor"], "institute_id": ref.institute_id,
            "department": "呼吸内科", "is_active": True, "is_demo_account": False, "token_version": 1,
        }
        users_by_sub = {
            "admin_060401": admin_user,
            "demo_060401": demo_user,
            "doc_060401": doctor_user,
        }
        adm_tok = security_mod.create_access_token({"sub": "admin_060401", "role": "admin", "roles": ["admin"], "ver": 1})
        demo_tok = security_mod.create_access_token({"sub": "demo_060401", "role": "admin", "roles": ["admin"], "ver": 1})
        doc_tok = security_mod.create_access_token({"sub": "doc_060401", "role": "doctor", "roles": ["doctor"], "ver": 1})

        with (
            patch.object(ws_mod, "_session", sessions),
            patch.object(ws_mod, "customer_safe_projection_key", return_value=_HMAC_KEY),
            patch.object(qc_sichuan_router, "_sichuan_workspace_service", return_value=ws),
            patch.object(qc_sichuan_router, "customer_safe_projection_key", return_value=_HMAC_KEY),
            patch.object(clinical_sources, "prepare_request", return_value=None),
            patch.object(clinical_sources, "job_matches", return_value=True),
            patch.object(doctor_case_scope, "enforce_doctor_case_access", _allow_doctor_case),
            patch.object(saved_result_access, "saved_result_institute_scope", return_value=ref.institute_id),
            patch.object(security_mod, "resolve_user_by_subject", side_effect=lambda sub: users_by_sub.get(sub)),
            patch.object(security_mod, "_load_persistent_user_scope", return_value=None),
        ):
            client = TestClient(create_app())
            # 管理员：单病例接口可见具体关联冲突原因及血钾/血钠明细
            resp_adm = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{rec_ref}/result",
                headers={"Authorization": f"Bearer {adm_tok}"},
            )
            assert resp_adm.status_code == 200, resp_adm.text
            adm_data = resp_adm.json()["data"]
            adm_rule_items = adm_data.get("items") or []
            assert len(adm_rule_items) == 1
            assert adm_rule_items[0]["status"] == "data_gap"
            assert adm_rule_items[0]["reason_code"] == "association_failed"
            assert "血清钾" in adm_rule_items[0]["findings"] and "血清钠" in adm_rule_items[0]["findings"]

            # 受限演示角色：单病例接口零确定违规指控、不泄露待核明细
            resp_demo = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{rec_ref}/result",
                headers={"Authorization": f"Bearer {demo_tok}"},
            )
            assert resp_demo.status_code == 200, resp_demo.text
            demo_data = resp_demo.json()["data"]
            assert (demo_data.get("items") or []) == []

            # 医生角色：跨用户批任务单病例接口不可越权读回（403/404），且绝不返回错误指控
            resp_doc = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{rec_ref}/result",
                headers={"Authorization": f"Bearer {doc_tok}"},
            )
            assert resp_doc.status_code in (403, 404)
            assert "threshold_exceeded" not in resp_doc.text
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_biz52_priority_080101_schema_attribution_and_060305_060306_full_panels() -> None:
    """08-01-01 生产缺 record_datetime 成对归因 + 06-03-05/06 完整血/尿常规与短住院不适用。"""
    dis_row = {
        "document_id": "DIS-1",
        "document_title": "出院记录",
        "document_status": "Save",
        "admission_date": "2026-11-22",
        "discharge_date": "2026-12-07",
        "discharge_time": "2026-12-07 10:00:00",
        "submit_datetime": "2026-12-08 12:00:00",
        "admission_condition": "发热咳嗽3天入院。",
        "treatment_course": "入院后予抗感染治疗，病情好转出院。",
        "discharge_condition": "一般情况良好。",
        "discharge_order": "门诊随诊。",
        "record_content": "出院记录完整正文。",
    }
    d_dis_prod = _base_visit()
    d_dis_prod["discharge_record"] = [dis_row]
    r_dis_prod, _ = await _evaluate_rules(rule_ids=["LX0609-08-01-01"], tables=d_dis_prod)
    assert r_dis_prod["LX0609-08-01-01"]["status"] == "data_gap"
    assert r_dis_prod["LX0609-08-01-01"]["reason_code"] == "authoritative_time_missing"

    d_dis_ext = _base_visit()
    d_dis_ext["discharge_record"] = [{**dis_row, "record_datetime": "2026-12-08 12:00:00"}]
    r_dis_ext, _ = await _evaluate_rules(
        rule_ids=["LX0609-08-01-01"],
        tables=d_dis_ext,
        extra_columns={"discharge_record": ("record_datetime",)},
    )
    assert r_dis_ext["LX0609-08-01-01"]["status"] == "non_compliant"
    assert r_dis_ext["LX0609-08-01-01"]["reason_code"] == "threshold_exceeded"

    d_lab = _base_visit()
    d_lab["labtest_master"] = [
        {"test_id": "LAB-CBC1", "labtest_subject": "血常规", "specimen": "全血", "request_datetime": "2026-11-22 10:00:00", "report_datetime": "2026-11-22 11:30:00"},
        {"test_id": "LAB-UR1", "labtest_subject": "尿常规", "specimen": "尿液", "request_datetime": "2026-11-22 10:00:00", "report_datetime": "2026-11-22 12:00:00"},
    ]
    d_lab["labtest_item_report"] = [
        {
            "document_id": f"LIR-CBC-{idx:02d}", "test_id": "LAB-CBC1", "test_no": "LAB-CBC1",
            "item_code": f"AA{idx:03d}", "item_name": nm, "result": "6.5", "unit": "10^9/L",
            "reference_range": "3.5-9.5", "report_time": "2026-11-22 11:30:00",
        }
        for idx, nm in enumerate(_CBC_NAMES, 1)
    ] + [
        {
            "document_id": f"LIR-UR-{idx:02d}", "test_id": "LAB-UR1", "test_no": "LAB-UR1",
            "item_code": code, "item_name": nm, "result": val,
            "reference_range": val, "report_time": "2026-11-22 12:00:00",
        }
        for idx, (code, nm, val) in enumerate(_URINE_ITEMS, 1)
    ]
    r_lab, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-03-05", "LX0609-06-03-06"],
        tables=d_lab,
        horizon_snap=_horizon_final(),
    )
    assert r_lab["LX0609-06-03-05"]["status"] == "compliant"
    assert r_lab["LX0609-06-03-06"]["status"] == "compliant"

    # 完整终末住院仅 28h，三项均未到适用时点，不据此推定临床缺失。
    d_short = _base_visit(admit="2026-11-22 08:00:00", discharge="2026-11-23 12:00:00")
    h_short = _horizon_final("2026-11-22 08:00:00", "2026-11-23 12:00:00")
    r_short, _ = await _evaluate_rules(
        rule_ids=["LX0609-06-03-05", "LX0609-06-03-06", "LX0609-02-01-01"],
        tables=d_short,
        horizon_snap=h_short,
    )
    assert r_short["LX0609-06-03-05"]["status"] == "not_applicable"
    assert r_short["LX0609-06-03-06"]["status"] == "not_applicable"
    assert r_short["LX0609-02-01-01"]["status"] == "not_applicable"
    assert r_short["LX0609-02-01-01"]["reason_code"] == "evaluation_window_not_mature"


@pytest.mark.asyncio
async def test_biz52_priority_120101_placeholder_anti_fp_and_120102_copy() -> None:
    """12-01-01 模板占位符“待补充”防误报 + 12-01-02 高相似复制病程确定违规。"""
    d_ph = _base_visit(hpi="待补充")
    d_ph["first_course_record"] = [{
        "document_id": "FC-PH",
        "document_title": "首次病程记录",
        "document_status": "Save",
        "submit_datetime": "2026-11-22 12:00:00",
        "case_characteristic": "待补充",
        "record_content": "病例特点：待补充",
    }]
    r_ph, _ = await _evaluate_rules(rule_ids=["LX0609-12-01-01"], tables=d_ph)
    assert r_ph["LX0609-12-01-01"]["status"] == "data_gap"
    _, doc_items = _role_views(r_ph["LX0609-12-01-01"]["safe_item"], rule_id="LX0609-12-01-01")
    assert doc_items == []

    dup = (
        "患者今日精神尚可，夜间睡眠一般，仍有轻度咳嗽及少量白痰，无发热胸闷气促。"
        "查体：体温36.6℃，脉搏78次/分，呼吸18次/分，血压122/76mmHg，双肺呼吸音粗，"
        "右下肺可闻及散在湿啰音，心律齐，腹软无压痛，双下肢无水肿。继续予头孢曲松抗感染治疗。"
    )
    d_dup = _base_visit()
    d_dup["daily_course_record"] = [
        {"document_id": f"DC-{i}", "document_title": "日常病程记录", "document_status": "Save",
         "record_datetime": f"2026-11-{23 + i} 09:00:00", "submit_datetime": f"2026-11-{23 + i} 09:00:00",
         "record_content": dup}
        for i in range(3)
    ]
    r_dup, _ = await _evaluate_rules(rule_ids=["LX0609-12-01-02"], tables=d_dup)
    assert r_dup["LX0609-12-01-02"]["status"] == "non_compliant"
    assert r_dup["LX0609-12-01-02"]["reason_code"] == "threshold_exceeded"


def _final_discharge(advice: str = "出院后注意休息，按时用药。") -> dict[str, Any]:
    course = "予头孢曲松抗感染，体温逐渐恢复正常，病情好转办理出院。"
    return {
        "document_id": "DIS-1", "document_title": "出院记录", "document_status": "Save",
        "admission_date": "2026-11-22", "discharge_date": "2026-12-07",
        "discharge_time": "2026-12-07 10:00:00", "submit_datetime": "2026-12-08 08:00:00",
        "admission_condition": "发热咳嗽3天入院。", "treatment_course": course,
        "discharge_condition": "症状缓解，一般情况良好。", "discharge_order": advice,
        "record_content": f"入院情况：发热咳嗽3天入院。\n诊疗经过：{course}\n"
                          f"出院情况：症状缓解，一般情况良好。\n出院医嘱：{advice}",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["ordinary", "cancelled", "inconsistent", "death", "discussion", "absent"])
async def test_biz52_death_scope_is_based_on_the_terminal_document(change: str) -> None:
    data = _base_visit()
    doc = _final_discharge()
    if change != "absent":
        data["discharge_record"] = [doc]
    if change == "cancelled":
        doc["document_status"] = "作废"
    elif change == "inconsistent":
        doc["discharge_time"] = "2026-12-06 10:00:00"
    elif change == "death":
        doc["discharge_condition"] = "死亡"
    elif change == "discussion":
        data["death_discussion"] = [{
            "document_id": "DD-1", "document_title": "死亡病例讨论记录", "document_status": "Save",
            "submit_datetime": "2026-12-09 12:00:00", "record_content": "患者于12月7日死亡，科室组织讨论。",
        }]
    ids = ["LX0609-" + number for number in ("04-02-06", "04-02-08", "04-02-09", "09-02-01")]
    cases, _ = await _evaluate_rules(rule_ids=ids, tables=data, horizon_snap=_horizon_final())
    observed = {key: (c["status"], c["reason_code"]) for key, c in cases.items()}
    assert set(observed) == set(ids)
    assert {item[0] for item in observed.values()} == {
        "not_applicable" if change == "ordinary" else "data_gap"
    }, observed
    if change == "discussion":
        assert cases["LX0609-04-02-06"]["reason_code"] == "source_empty"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["local", "inconsistent", "other", "missing", "cancelled"])
async def test_biz52_local_anesthesia_without_separate_form(kind: str) -> None:
    data = _base_visit()
    method = {"other": "全身麻醉", "missing": ""}.get(kind, "局部麻醉")
    process = "全麻" if kind == "inconsistent" else method
    data["surgery_record"] = [{
        "document_id": "SURG-1", "document_title": "手术记录",
        "document_status": "作废" if kind == "cancelled" else "Save",
        "surgery_code": "86.3", "surgery_name": "体表脂肪瘤切除术",
        "anesthesia_method": method,
        "surgery_begin_time": "2026-11-25 09:00:00+08:00", "surgery_end_time": "2026-11-25 11:00:00+08:00",
        "submit_datetime": "2026-11-26 10:00:00", "record_datetime": "2026-11-26 10:00:00",
        "surgery_process": f"{process}下顺利行体表脂肪瘤切除术，术中出血少，安返病房。",
        "record_content": f"手术名称：体表脂肪瘤切除术\n麻醉方式：{method}\n手术经过：顺利完成。",
    }]
    rid = "LX0609-04-04-03"
    result, _ = await _evaluate_rules(rule_ids=[rid], tables=data, horizon_snap=_horizon_final())
    assert result[rid]["status"] == ("not_applicable" if kind == "local" else "data_gap"), (
        result[rid]["reason_code"], result[rid]["findings"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("state,expected", [
    ("not_documented", "non_compliant"), ("unknown", "data_gap"), ("follow_up", "compliant"),
])
async def test_biz52_oncology_followup_whole_discharge_evidence(state: str, expected: str) -> None:
    data = _base_visit(diag="右肺腺癌（恶性肿瘤）")
    data["diagnosis"] = [{
        "diagnosis_id": "DG-CA1", "diagnosis_name": "右肺恶性肿瘤", "diagnosis_code": "C34.900",
        "main_diag_flag": "1", "diagnosis_type": "出院诊断",
    }]
    advice = "出院后两周返肿瘤科复查胸部CT。" if state == "follow_up" else "出院后注意休息，保持室内通风。"
    data["discharge_record"] = [_final_discharge(advice)]
    calls = []

    def respond(prompt: str) -> dict:
        if "lx0609_malignancy_v1" in prompt:
            refs = dict.fromkeys(re.findall(r'"ref"\s*:\s*"([^"]+)"', prompt))
            return {"schema_version": "lx0609_malignancy_v1",
                    "results": [{"ref": ref, "state": "explicit_malignant"} for ref in refs]}
        calls.append(prompt)
        return {"schema_version": "lx0609-oncology-plan-v2", "state": state,
                "quote": "" if state == "unknown" else advice}

    rid = "LX0609-08-01-04"
    result, _ = await _evaluate_rules(
        rule_ids=[rid], tables=data, horizon_snap=_horizon_final(), llm_responder=respond,
    )
    assert len(calls) == 1 and advice in calls[0] and "lx0609-oncology-plan-v2" in calls[0]
    assert result[rid]["status"] == expected, (result[rid]["reason_code"], result[rid]["findings"])


def test_biz52_oncology_claim_requires_a_complete_discharge_order_in_current_protocol() -> None:
    from app.services.luxian_0609.oncology_plan_facts import plan_sentences, plan_state

    doc = _final_discharge()
    payload = {"schema_version": "lx0609-oncology-plan-v2", "state": "not_documented",
               "quote": doc["discharge_order"]}
    for change in ({"record_content": ""}, {"document_status": "作废"}, {"discharge_order": ""}):
        modified = {**doc, **change}
        assert plan_state(json.dumps(payload), plan_sentences(doc), document=modified) == "unknown"
    with pytest.raises(ValueError):
        plan_state(json.dumps({**payload, "schema_version": "lx0609-oncology-plan-v1"}),
                   plan_sentences(doc), document=doc)


def test_biz52_consultation_requires_full_feedback_even_after_a_numbered_opinion() -> None:
    from app.services.luxian_0609.consultation_disposition_record import _has_complete_generic_feedback

    opinion = "1.完善心脏彩超；2.加用美托洛尔25mg bid控制心率。"
    role = {"opinion_quotes": [opinion], "feedback_quotes": ["已按会诊意见处理。"]}
    source = f"心内科会诊记录；会诊意见：{opinion}我科处理：已按会诊意见处理。"
    assert _has_complete_generic_feedback(source, role, "心内科会诊记录")
    assert not _has_complete_generic_feedback(source + "已完善心脏彩超。", role, "心内科会诊记录")
    assert not _has_complete_generic_feedback(source.replace("我科处理：", ""), role, "心内科会诊记录")


def test_biz52_save_is_not_itself_a_report_release_or_a_veto() -> None:
    from app.services.luxian_0609.exam_report_identity import report_status_blocks_release

    report = {"document_status": "Save", "report_time": "2026-11-23 12:00:00",
              "exam_id": "EX-1", "exam_conclusion": "两肺纹理增多。"}
    assert not report_status_blocks_release(report, imaging_report=True)
    assert report_status_blocks_release(report)
    for change in ({"report_time": ""}, {"report_time": "无效"}, {"exam_id": ""},
                   {"exam_conclusion": "待审核"}, {"exam_conclusion": "未填写"},
                   {"record_content": "初步报告：肺纹理增多。"}, {"report_status": "待确认"},
                   {"document_status": "作废"}, {"truncated": True}):
        assert report_status_blocks_release({**report, **change}, imaging_report=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("department,expected", [("呼吸内科", "compliant"), ("心内科", "data_gap")])
async def test_biz52_transfer_short_order_still_checks_destination(department: str, expected: str) -> None:
    data = _base_visit()
    data["inpat_nondrug_order"] = [{
        "order_id": "OR-T", "order_name": "转呼吸内科", "order_type": "长期医嘱",
        "order_status": "执行", "prescribed_datetime": "2026-11-25 10:00:00",
        "planned_start_datetime": "2026-11-25 10:00:00",
    }]
    for key, title, clock in (
        ("transfer_out_record", "转出", "10:30:00"), ("transfer_in_record", "转入", "18:00:00")
    ):
        data[key] = [{
            "document_id": "T-" + key, "document_title": title + "记录", "document_status": "Save",
            "transfer_date": "2026-11-25 10:00:00", "record_datetime": "2026-11-25 " + clock,
            "submit_datetime": "2026-11-25 " + clock, "transferout_department": "急诊科",
            "transferin_department": department, "record_content": f"患者已{title}至{department}，完成交接。",
        }]
    ids = ["LX0609-10-02-01", "LX0609-10-02-02"]
    result, _ = await _evaluate_rules(rule_ids=ids, tables=data, horizon_snap=_horizon_final())
    assert {k: r["status"] for k, r in result.items()} == dict.fromkeys(ids, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["unrelated", "empty", "cancelled", "contradictory", "unidentified"])
async def test_biz52_no_trigger_needs_identifiable_orders(scenario: str) -> None:
    data = _base_visit()
    order = {
        "order_id": "OR-N", "order_name": "胸部CT平扫", "order_type": "长期医嘱", "order_status": "执行",
        "prescribed_datetime": "2026-11-23 09:00:00", "planned_start_datetime": "2026-11-23 09:00:00",
    }
    data["inpat_nondrug_order"] = [] if scenario == "empty" else [order]
    if scenario == "cancelled":
        order["order_status"] = "作废"
    if scenario == "contradictory":
        order["canceled_datetime"] = "2026-11-24 08:00:00"
    if scenario == "unidentified":
        data["inpat_nondrug_order"].append({**order, "order_id": "OR-2", "order_name": ""})
    ids = ["LX0609-" + suffix for suffix in
           ("09-01-01", "09-01-02", "02-01-04", "02-01-05", "10-02-01", "10-02-02")]
    result, _ = await _evaluate_rules(rule_ids=ids, tables=data, horizon_snap=_horizon_final())
    expected = "not_applicable" if scenario == "unrelated" else "data_gap"
    assert {k: r["status"] for k, r in result.items()} == dict.fromkeys(ids, expected)
