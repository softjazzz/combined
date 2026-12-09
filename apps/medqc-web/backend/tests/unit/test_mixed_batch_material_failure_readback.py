"""混合批次（完整 + 规则部分失败 + 取材失败）读回与写侧收尾验收测试。

纯合成数据、隔离 SQLite、零真实模型调用，覆盖：
1. 历史 ef84ef6d0 形态任务（0 Canonical 信封、summary.rule_results 缺失）只读恢复：
   - 完整病例 -> 全部规则可读且 is_complete=True
   - 规则部分失败病例 -> 已保存项 + 明确失败规则，is_complete=False
   - 取材失败病例 -> 0 项，failure_stage="material_capture", reason_code="material_capture_failed"
   - 严格防线：缺项/脏三键/无真实取材失败/跨病例/不静默回退旧信封均 fail-closed
2. 真实 worker（run_sichuan_workspace_batch_job）跑通合成混合批次端到端：
   - 落库：完整病例独立生成 Canonical 信封；summary 保留 rule_results、execution_status、
     completed_rule_count 及完整/部分完成/取材失败病例与正式启用规则计数
   - 医生端读回：单病历 latest-result、批量摘要、任务详情 _hydrate_luxian_canonical_batch_job_or_409
   - 演示账号裁剪：items 仍仅留确定问题，但聚合进度计数不被确定问题数覆盖
"""

from __future__ import annotations

from datetime import datetime
import json
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.settings import Settings
from app.database import clinical_connection as material_clinical
from app.routers import qc_sichuan
from app.services import (
    case_material_capture,
    case_material_snapshot,
    clinical_sources,
    custom_qc_workspace_service as workspace,
    sichuan_workspace_batch_worker as batch_worker,
)
from app.services.bundles import assembly as material_assembly
from app.services.case_identity import CaseRef
from app.services.luxian_0609.customer_explanation_contract import CRITERION_KINDS
from app.services.luxian_0609.rule_decision_settings import (
    LX0609_TASK_RUNTIME_FILTER_KEY,
    LX0609_TASK_SETTINGS_FILTER_KEY,
    capture_luxian_0609_task_runtime,
    capture_luxian_0609_task_settings,
    resolve_mainline_rule_decision_settings,
)
from app.services.qc_workspace.canonical_result_store import CanonicalResultStore, envelope_item_from_rule_result
from tests.unit.test_qc_sichuan_batch_throughput import _ServiceStub, _luxian_native_settings

_SYN_CRITERION = {
    "criterion_id": "syn_criterion_1",
    "kind": sorted(CRITERION_KINDS)[0],
    "status": "failed",
    "reason_code": "synthetic_defect",
}


def _pick_rules() -> tuple[str, str, str]:
    picked: list[str] = []
    probe_ref = {"institute_id": "SYN-INST", "patient_id": "pdfp_probe", "visit_id": "pdfv_probe"}
    for rule_id in sorted(workspace._luxian_0609_catalog_rule_ids()):
        ok = True
        for st in ("non_compliant", "compliant", "not_executed"):
            try:
                workspace.project_customer_safe_result_item(
                    _make_item(probe_ref, rule_id, st),
                    hmac_key="synthetic-hmac-key",
                )
            except Exception:
                ok = False
                break
        if ok:
            picked.append(rule_id)
            if len(picked) == 3:
                break
    assert len(picked) == 3
    return picked[0], picked[1], picked[2]


def _make_item(ref: dict[str, str], rule_id: str, status: str) -> dict:
    rule_meta = workspace.get_luxian_0609_rule(rule_id) or {}
    item = {
        "schema_version": "lx0609-customer-result-v2",
        "institute_id": ref["institute_id"],
        "patient_id": ref["patient_id"],
        "visit_id": ref["visit_id"],
        "record_id": ref["visit_id"],
        "record_key": CaseRef.from_mapping(ref).as_key(),
        "rule_id": rule_id,
        "rule_version": str(rule_meta.get("rule_version") or ""),
        "rule_name": f"合成规则-{rule_id}",
        "status": status,
        "result_status": status,
        "display_status": status,
        "is_compliant": True if status == "compliant" else (False if status == "non_compliant" else None),
        "reason_code": (
            "requirement_satisfied"
            if status == "compliant"
            else ("not_executed_placeholder" if status == "not_executed" else "requirement_violated")
        ),
        "conclusion": f"合成结论-{rule_id}",
        "customer_display_facts": {},
    }
    if status == "non_compliant":
        item["criterion_results"] = [dict(_SYN_CRITERION)]
    return item


_R1, _R2, _R3_PAUSED = _pick_rules()
_ENABLED_RULES = [_R1, _R2]
_ALL_RULES = [_R1, _R2, _R3_PAUSED]

_REF_05 = {"institute_id": "SYN-INST-01", "patient_id": "pdfp_syn_05", "visit_id": "pdfv_syn_05"}
_REF_01 = {"institute_id": "SYN-INST-01", "patient_id": "pdfp_syn_01", "visit_id": "pdfv_syn_01"}
_REF_02 = {"institute_id": "SYN-INST-01", "patient_id": "pdfp_syn_02", "visit_id": "pdfv_syn_02"}
_ALL_REFS = [_REF_05, _REF_01, _REF_02]


def _rule_failure(ref: dict[str, str], rule_id: str) -> dict:
    return {
        **ref,
        "record_id": ref["visit_id"],
        "record_key": CaseRef.from_mapping(ref).as_key(),
        "rule_id": rule_id,
        "error_phase": "result_status",
        "reason_code": "llm_timeout",
        "error": "synthetic_rule_timeout",
    }


def _material_failure(ref: dict[str, str]) -> dict:
    return {
        **ref,
        "record_id": ref["visit_id"],
        "record_key": CaseRef.from_mapping(ref).as_key(),
        "error_phase": "material_capture",
        "material_failure_stage": "capture",
        "reason_code": "material_capture_failed",
        "error": "material_capture_failed",
    }


@pytest.fixture
def isolated_storage(monkeypatch: pytest.MonkeyPatch, tmp_path):
    engine = sa.create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    metadata = sa.MetaData()
    jobs = workspace._batch_jobs_table(readonly=True).to_metadata(metadata, schema=None)
    envelopes = workspace._record_result_envelopes_table().to_metadata(metadata, schema=None)
    metadata.create_all(engine)

    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    service = object.__new__(workspace.CustomQCWorkspaceService)
    service._batch_job_table = jobs
    service._record_result_envelope_table = envelopes
    service._qc_dispatch = None

    monkeypatch.setattr(workspace, "_session", factory)
    monkeypatch.setattr(workspace, "customer_safe_projection_key", lambda: "synthetic-hmac-key")
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: "synthetic-hmac-key")
    monkeypatch.setattr(case_material_snapshot, "storage_root", lambda: tmp_path)
    monkeypatch.setattr(
        "app.services.validation_material_source._registered_schema",
        lambda *_args, **_kwargs: "pdfmat_012345abcdef",
    )
    yield service, engine, jobs, envelopes
    engine.dispose()


def _insert_historical_ef84ef6d0_job(
    engine,
    jobs,
    *,
    job_id: str,
    items: list[dict],
    failures: list[dict],
    summary: dict,
    finished_at: datetime | None = None,
) -> None:
    now = finished_at or datetime(2026, 12, 8, 14, 33, 15)
    filters = {
        "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": workspace.RULE_SET_VERSION,
        "rule_ids": list(_ENABLED_RULES),
        "selected_rule_ids": list(_ENABLED_RULES),
        "scoped_customer_rule_ids": list(_ALL_RULES),
        "paused_customer_rule_ids": [_R3_PAUSED],
        "customer_rule_count": len(_ALL_RULES),
        "execution_rule_count": len(_ENABLED_RULES),
        "record_refs": list(_ALL_REFS),
        "clinical_source": clinical_sources.legacy_snapshot(),
    }
    with engine.begin() as conn:
        conn.execute(
            jobs.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                created_by="tester",
                status="failed",
                job_kind="leaf",
                rule_code="LX0609",
                rule_name="客户样本验证-历史混合批次",
                scope="final",
                created_at=now,
                updated_at=now,
                finished_at=now,
                total_records=len(_ALL_REFS),
                success_count=1,
                failed_count=2,
                record_ids_json=json.dumps([r["visit_id"] for r in _ALL_REFS]),
                filters_json=json.dumps(filters, ensure_ascii=False),
                items_json=json.dumps(items, ensure_ascii=False),
                failed_records_json=json.dumps(failures, ensure_ascii=False),
                summary_json=json.dumps(summary, ensure_ascii=False),
            )
        )


def test_historical_ef84ef6d0_job_readback_recovers_complete_and_partial_without_db_mutation(
    isolated_storage,
) -> None:
    """历史 ef84ef6d0 任务（0 信封、缺 rule_results）只读恢复三类病例且不回退旧信封。"""
    service, engine, jobs, envelopes = isolated_storage

    # 先写一轮更早的已完成旧信封，确认新任务读回绝不静默退回旧轮结果。
    old_job_id = str(uuid.uuid4())
    old_time = datetime(2026, 12, 7, 10, 0, 0)
    old_filters = {
        "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": workspace.RULE_SET_VERSION,
        "rule_ids": list(_ENABLED_RULES),
        "scoped_customer_rule_ids": list(_ALL_RULES),
        "paused_customer_rule_ids": [_R3_PAUSED],
        "record_refs": list(_ALL_REFS),
        "clinical_source": clinical_sources.legacy_snapshot(),
    }
    with engine.begin() as conn:
        old_row = {
            "id": old_job_id,
            "draft_id": "sichuan-rule-library",
            "created_by": "tester",
            "status": "completed",
            "job_kind": "leaf",
            "rule_code": "LX0609",
            "rule_name": "旧轮次",
            "scope": "final",
            "created_at": old_time,
            "updated_at": old_time,
            "finished_at": old_time,
            "total_records": len(_ALL_REFS),
            "record_ids_json": json.dumps([r["visit_id"] for r in _ALL_REFS]),
            "filters_json": json.dumps(old_filters, ensure_ascii=False),
        }
        conn.execute(jobs.insert().values(**old_row))
        CanonicalResultStore(envelopes).replace_for_job(
            conn,
            job_row=old_row,
            items=[
                _make_item(ref, rid, "compliant" if rid != _R3_PAUSED else "not_executed")
                for ref in _ALL_REFS
                for rid in _ALL_RULES
            ],
            now=old_time,
            projector=lambda raw: envelope_item_from_rule_result(raw, hmac_key="synthetic-hmac-key"),
            projection_key="synthetic-hmac-key",
        )

    # 写入严格还原 ef84ef6d0 现场的失败任务：summary.rule_results 缺失、0 新信封。
    hist_job_id = str(uuid.uuid4())
    hist_items = [
        _make_item(_REF_05, _R1, "non_compliant"),
        _make_item(_REF_05, _R2, "compliant"),
        _make_item(_REF_05, _R3_PAUSED, "not_executed"),
        _make_item(_REF_01, _R1, "non_compliant"),
        _make_item(_REF_01, _R3_PAUSED, "not_executed"),
    ]
    hist_failures = [
        _rule_failure(_REF_01, _R2),
        _material_failure(_REF_02),
    ]
    hist_summary = {
        "total_records": 3,
        "processed_records": 3,
        "success_count": 1,
        "failed_count": 2,
        "customer_rule_count": 3,
        "execution_rule_count": 2,
        "failed_rule_count": 1,
        "material_failed_record_count": 1,
        "status_counts": {"non_compliant": 2, "compliant": 1, "not_executed": 2},
        "material_failure": {
            "code": "material_capture_failed",
            "stage": "material_capture",
            "message": "病历材料捕获失败，未开始执行该病历的质控规则。",
        },
    }
    _insert_historical_ef84ef6d0_job(
        engine,
        jobs,
        job_id=hist_job_id,
        items=hist_items,
        failures=hist_failures,
        summary=hist_summary,
    )

    # 验收 1：病例 05（完整）读回本轮全部 3 项，is_complete=True，绝不退回 old_job_id。
    dto_05 = service.build_latest_single_record_result_dto(
        **_REF_05,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert dto_05["state"] == "ready"
    assert dto_05["job_id"] == hist_job_id
    assert dto_05["data_origin"] == "saved_partial_task"
    assert dto_05["is_complete"] is True
    assert dto_05["result_rule_count"] == 3
    assert len(dto_05["items"]) == 3
    assert dto_05["failed_rules"] == []

    # 验收 2：病例 01（部分完成）读回本轮 2 项 + 1 条明确失败规则，is_complete=False。
    dto_01 = service.build_latest_single_record_result_dto(
        **_REF_01,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert dto_01["state"] == "ready"
    assert dto_01["job_id"] == hist_job_id
    assert dto_01["is_complete"] is False
    assert dto_01["result_rule_count"] == 2
    assert len(dto_01["items"]) == 2
    assert dto_01["failed_rule_ids"] == [_R2]
    assert dto_01["failed_rules"] == [{"rule_id": _R2}]

    # 验收 3：病例 02（取材失败）返回 0 项并明确提示资料准备失败。
    dto_02 = service.build_latest_single_record_result_dto(
        **_REF_02,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert dto_02["state"] == "technical_error"
    assert dto_02["job_id"] == hist_job_id
    assert dto_02["failure_stage"] == "material_capture"
    assert dto_02["reason_code"] == "material_capture_failed"
    assert dto_02["items"] == []
    assert dto_02["result_rule_count"] == 0

    # 批量摘要 DTO 与单病历读回严格一致。
    bulk = service.build_latest_luxian_0609_record_result_dtos(
        record_refs=_ALL_REFS,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
    )
    k05 = tuple(CaseRef.from_mapping(_REF_05))
    k01 = tuple(CaseRef.from_mapping(_REF_01))
    k02 = tuple(CaseRef.from_mapping(_REF_02))
    assert bulk[k05]["state"] == "ready" and bulk[k05]["is_complete"] is True and len(bulk[k05]["items"]) == 3
    assert bulk[k01]["state"] == "ready" and bulk[k01]["is_complete"] is False and bulk[k01]["failed_rule_ids"] == [_R2]
    assert bulk[k02]["state"] == "technical_error" and bulk[k02]["failure_stage"] == "material_capture"

    # 历史任务经过客户安全投影与演示账号裁剪后，保留真实聚合进度计数（不被 2 项确定问题覆盖）。
    raw_job = service.get_batch_job(job_id=hist_job_id)
    safe_job = workspace.project_customer_safe_batch_job(raw_job, hmac_key="synthetic-hmac-key")
    demo_job = qc_sichuan._trim_batch_job_for_demo_account(safe_job)
    assert len(demo_job["items"]) == 2
    assert demo_job["summary"]["status_counts"] == {"non_compliant": 2}
    assert demo_job["summary"]["completed_rule_count"] == 5
    assert demo_job["summary"]["executable_result_count"] == 3
    assert demo_job["summary"]["confirmed_issue_count"] == 2
    assert demo_job["summary"]["failed_rule_count"] == 1
    assert demo_job["summary"]["complete_record_count"] == 1
    assert demo_job["summary"]["partial_record_count"] == 1
    assert demo_job["summary"]["material_failed_record_count"] == 1


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_rule_on_complete_case",
        "untrimmed_identity",
        "spoofed_material_failure_without_capture_row",
        "contradictory_items_and_capture_failure",
    ],
)
def test_historical_readback_fails_closed_on_integrity_violations(
    isolated_storage, tamper_case: str
) -> None:
    """任一合同/三键/范围破坏均严格 fail-closed，绝不误放行。"""
    service, engine, jobs, _envelopes = isolated_storage
    job_id = str(uuid.uuid4())
    items = [
        _make_item(_REF_05, _R1, "non_compliant"),
        _make_item(_REF_05, _R2, "compliant"),
        _make_item(_REF_05, _R3_PAUSED, "not_executed"),
    ]
    failures = [_material_failure(_REF_02)]
    summary = {
        "total_records": 3,
        "material_failure": {"code": "material_capture_failed", "stage": "material_capture"},
        "material_failed_record_count": 1,
    }
    target = _REF_05
    if tamper_case == "missing_rule_on_complete_case":
        items = items[:2]  # 缺 _R3_PAUSED 且无失败记录
    elif tamper_case == "untrimmed_identity":
        items[0]["patient_id"] = " " + items[0]["patient_id"]
    elif tamper_case == "spoofed_material_failure_without_capture_row":
        failures = [_rule_failure(_REF_01, _R2)]
    elif tamper_case == "contradictory_items_and_capture_failure":
        items.append(_make_item(_REF_02, _R1, "compliant"))
        target = _REF_02

    _insert_historical_ef84ef6d0_job(
        engine, jobs, job_id=job_id, items=items, failures=failures, summary=summary
    )
    dto = service.build_latest_single_record_result_dto(
        **target,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert dto["state"] == "technical_error"
    assert dto["reason_code"] == "saved_partial_result_invalid"
    assert dto["items"] == []


@pytest.mark.asyncio
async def test_real_worker_mixed_batch_writes_complete_envelopes_and_reads_back_cleanly(
    isolated_storage, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """真实 worker 执行合成混合批次（完整 + 规则失败 + 取材失败），端到端验证落库与医生读回。"""
    service, engine, jobs, envelopes = isolated_storage
    qc_service = _ServiceStub()
    qc_service.client.max_parallel_records = 3
    base_settings = vars(_luxian_native_settings())
    base_settings["LUXIAN_0609_NATIVE_EXECUTION_ENABLED"] = False
    settings = Settings(
        _env_file=None,
        JWT_SECRET="synthetic-mixed-worker-test-secret-0123456789",
        **base_settings,
    )
    monkeypatch.setattr(batch_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        batch_worker,
        "get_product_activation_service",
        lambda: SimpleNamespace(enforce=lambda: None),
    )
    monkeypatch.setattr(
        material_assembly,
        "engine",
        SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
    )
    monkeypatch.setattr(
        material_assembly,
        "_assemble_scene_bundle",
        lambda **_kwargs: {"medical_text": "synthetic-bundle-text"},
    )
    monkeypatch.setattr(
        batch_worker,
        "load_running_final_bundle",
        lambda **kwargs: {
            "institute_id": kwargs.get("institute_id", ""),
            "patient_id": kwargs.get("patient_id", ""),
            "visit_id": kwargs.get("visit_id", ""),
            "medical_text": "synthetic-bundle-text",
            "document_inventory": [{"document_type": "admission_record", "title": "入院记录"}],
        },
    )
    monkeypatch.setattr(material_clinical, "configured", lambda: False)

    # 病例 05 / 01 取材成功，病例 02 在 capture 阶段抛出取材失败。
    from app.services.sample_programmatic_evidence import programmatic_source_tables

    empty_programmatic = {
        table: {"rows": []}
        for table in (*programmatic_source_tables(), "inpat_registration")
    }

    async def _fake_obtain_for_batch(job_id, identity, **_kwargs):
        if identity[2] == _REF_02["visit_id"]:
            raise case_material_snapshot.MaterialSnapshotError("material_capture_failed")
        return {
            "protocol": case_material_snapshot.PROTOCOL,
            "identity": list(identity),
            "schema": "pdfmat_012345abcdef",
            "binding": case_material_snapshot.source_binding(identity),
            "fingerprint": "a" * 64,
            "tables": {},
            "queries": {},
            "programmatic_sources": empty_programmatic,
            "domain_names": [],
            "validation_material": {
                "identity": list(identity),
                "schema": "pdfmat_012345abcdef",
                "original_document_ids": [],
                "documents": [],
                "excluded_document_ids": {},
            },
        }

    monkeypatch.setattr(case_material_capture, "obtain_for_batch", _fake_obtain_for_batch)
    monkeypatch.setattr(
        service,
        "collect_records",
        lambda **kwargs: [
            {**ref, "record_id": ref["visit_id"], "scope": "final", "medical_text": "synthetic"}
            for ref in (kwargs.get("record_refs") or _ALL_REFS)
        ],
    )
    monkeypatch.setattr(service, "hydrate_records_with_medical_text", lambda records: records)

    # 构造规则评估输出：病例 05 两条启用规则均成功，病例 01 第二条规则失败。
    def _build_eval_results(visit_id: str, rule_ids: list[str]) -> dict:
        ref = _REF_05 if visit_id == _REF_05["visit_id"] else _REF_01
        results = []
        for rule_id in rule_ids:
            if visit_id == _REF_01["visit_id"] and rule_id == _R2:
                results.append(
                    {
                        "rule_id": rule_id,
                        "rule_name": f"合成规则-{rule_id}",
                        "status": "technical_error",
                        "result_status": "technical_error",
                        "reason_code": "llm_timeout",
                        "error": "synthetic_rule_timeout",
                    }
                )
            else:
                st = "non_compliant" if rule_id == _R1 else "compliant"
                results.append(_make_item(ref, rule_id, st))
        return {"evaluation_results": results, "failed_records": []}

    async def _fake_evaluate_bundle(**kwargs):
        bundle = kwargs.get("bundle") or {}
        visit_id = str(bundle.get("visit_id") or kwargs.get("visit_id") or "")
        return _build_eval_results(visit_id, list(kwargs.get("rule_ids") or _ENABLED_RULES))

    async def _fake_evaluate_document_with_rules(**kwargs):
        visit_id = str(kwargs.get("source_visit_id") or kwargs.get("document_id") or "")
        raw_rules = kwargs.get("rules") or ()
        rule_ids = [
            str(rule.get("rule_id") or rule.get("rule_code") or "").strip().upper()
            for rule in raw_rules
            if isinstance(rule, dict) and str(rule.get("rule_id") or rule.get("rule_code") or "").strip()
        ] or list(_ENABLED_RULES)
        return _build_eval_results(visit_id, rule_ids)

    qc_service.evaluate_running_final_bundle_input = _fake_evaluate_bundle
    qc_service.evaluate_document_with_rules = _fake_evaluate_document_with_rules

    job_id = str(uuid.uuid4())
    now = datetime(2026, 12, 8, 15, 0, 0)
    filters = {
        "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": workspace.RULE_SET_VERSION,
        "rule_ids": list(_ENABLED_RULES),
        "selected_rule_ids": list(_ENABLED_RULES),
        "scoped_customer_rule_ids": list(_ALL_RULES),
        "paused_customer_rule_ids": [_R3_PAUSED],
        "customer_rule_count": len(_ALL_RULES),
        "execution_rule_count": len(_ENABLED_RULES),
        "record_refs": list(_ALL_REFS),
        "clinical_source": clinical_sources.legacy_snapshot(),
        "validation_mode": "programmatic",
        "run_mode": "parallel",
        LX0609_TASK_SETTINGS_FILTER_KEY: capture_luxian_0609_task_settings(
            resolve_mainline_rule_decision_settings(settings)
        ),
        LX0609_TASK_RUNTIME_FILTER_KEY: capture_luxian_0609_task_runtime(qc_service),
    }
    with engine.begin() as conn:
        conn.execute(
            jobs.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                created_by="tester",
                status="queued",
                job_kind="leaf",
                rule_code="LX0609",
                rule_name="合成混合批次-真实Worker",
                scope="final",
                created_at=now,
                updated_at=now,
                total_records=len(_ALL_REFS),
                record_ids_json=json.dumps([r["visit_id"] for r in _ALL_REFS]),
                filters_json=json.dumps(filters, ensure_ascii=False),
            )
        )

    async def _provider():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        job_id,
        workspace=service,
        qc_service_provider=_provider,
    )

    saved_job = service.get_batch_job(job_id=job_id)
    assert saved_job is not None
    assert saved_job["status"] == "failed"
    assert saved_job["error_message"] == "material_capture_failed", (
        f"items={len(saved_job.get('items') or [])}, "
        f"failures={saved_job.get('failed_records')}, "
        f"summary={saved_job.get('summary')}"
    )
    summary = saved_job["summary"]
    assert summary["execution_status"] == "partial_failed"
    assert isinstance(summary.get("rule_results"), list)
    assert summary["complete_record_count"] == 1
    assert summary["partial_record_count"] == 1
    assert summary["material_failed_record_count"] == 1
    assert summary["failed_rule_count"] == 1
    assert summary["executable_result_count"] == 3
    assert summary["confirmed_issue_count"] == 2
    assert summary["completed_rule_count"] == 5

    # P1 验收：逐规则统计严格按本规则实际保存的病例结果计算，取材失败（零结果）病例贡献为 0，并单列取材阻断。
    by_rule = {
        str(rr.get("rule_code") or rr.get("rule_id") or "").strip().upper(): rr
        for rr in summary["rule_results"]
    }
    assert by_rule[_R1]["total_records"] == 3
    assert by_rule[_R1]["success_count"] == 2
    assert by_rule[_R1]["failed_count"] == 0
    assert by_rule[_R1]["material_blocked_records"] == 1
    assert by_rule[_R1]["issue_records"] == 2
    assert by_rule[_R1]["compliant_records"] == 0

    assert by_rule[_R2]["total_records"] == 3
    assert by_rule[_R2]["success_count"] == 1
    assert by_rule[_R2]["failed_count"] == 1
    assert by_rule[_R2]["material_blocked_records"] == 1
    assert by_rule[_R2]["issue_records"] == 0
    assert by_rule[_R2]["compliant_records"] == 1

    assert by_rule[_R3_PAUSED]["total_records"] == 3
    assert by_rule[_R3_PAUSED]["success_count"] == 2
    assert by_rule[_R3_PAUSED]["failed_count"] == 0
    assert by_rule[_R3_PAUSED]["material_blocked_records"] == 1
    assert by_rule[_R3_PAUSED]["compliant_records"] == 0

    # 关键验收：仅完整病例 05 写入 Canonical 信封；01 和 02 不写信封。
    with engine.connect() as conn:
        env_visits = [
            row["visit_id"]
            for row in conn.execute(
                sa.select(envelopes.c.visit_id).where(envelopes.c.root_job_id == job_id)
            ).mappings()
        ]
    assert env_visits == [_REF_05["visit_id"]]

    # 医生端单病历读回：05 走 Canonical 信封且完整，01 走 saved_partial_task 带 1 失败，02 报取材失败。
    r05 = service.build_latest_single_record_result_dto(
        **_REF_05,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert r05["state"] == "ready"
    assert r05["data_origin"] == "canonical_result_envelope"
    assert r05["is_complete"] is True
    assert r05["result_rule_count"] == 3

    r01 = service.build_latest_single_record_result_dto(
        **_REF_01,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert r01["state"] == "ready"
    assert r01["data_origin"] == "saved_partial_task"
    assert r01["is_complete"] is False
    assert r01["result_rule_count"] == 2
    assert r01["failed_rule_ids"] == [_R2]

    r02 = service.build_latest_single_record_result_dto(
        **_REF_02,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert r02["state"] == "technical_error"
    assert r02["failure_stage"] == "material_capture"
    assert r02["reason_code"] == "material_capture_failed"
    assert r02["items"] == []

    # 任务详情水合不返回 409，合并完整病例信封 + 部分失败病例有效项，保留取材失败记录。
    hydrated = qc_sichuan._hydrate_luxian_canonical_batch_job_or_409(
        workspace=service,
        job=saved_job,
    )
    assert len(hydrated["items"]) == 5

    # 演示账号裁剪后，items 仅留 2 条确定问题，但进度与口径计数完整保留。
    safe = workspace.project_customer_safe_batch_job(hydrated, hmac_key="synthetic-hmac-key")
    demo = qc_sichuan._trim_batch_job_for_demo_account(safe)
    assert len(demo["items"]) == 2
    assert demo["summary"]["completed_rule_count"] == 5
    assert demo["summary"]["executable_result_count"] == 3
    assert demo["summary"]["confirmed_issue_count"] == 2
    assert demo["summary"]["complete_record_count"] == 1
    assert demo["summary"]["partial_record_count"] == 1
    assert demo["summary"]["material_failed_record_count"] == 1


@pytest.mark.asyncio
async def test_unprocessed_resume_material_failure_batch_job_detail_returns_200_not_409(
    isolated_storage, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """P1 验收：断点续跑（A 已保存，续跑仅执行 B/C 且 C 取材失败）后任务详情接口返回 200 而非 409。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.core.security import get_current_user
    from app.services.qc_workspace.unprocessed_record_retry import UNPROCESSED_RECORD_RETRY_FILTER_KEY
    from app.services.sample_programmatic_evidence import programmatic_source_tables

    service, engine, jobs, envelopes = isolated_storage
    qc_service = _ServiceStub()
    qc_service.client.max_parallel_records = 2
    base_settings = vars(_luxian_native_settings())
    base_settings["LUXIAN_0609_NATIVE_EXECUTION_ENABLED"] = False
    settings = Settings(
        _env_file=None,
        JWT_SECRET="synthetic-resume-detail-test-secret-0123456789",
        **base_settings,
    )
    monkeypatch.setattr(batch_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        batch_worker,
        "get_product_activation_service",
        lambda: SimpleNamespace(enforce=lambda: None),
    )
    monkeypatch.setattr(
        material_assembly,
        "engine",
        SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
    )
    monkeypatch.setattr(
        material_assembly,
        "_assemble_scene_bundle",
        lambda **_kwargs: {"medical_text": "synthetic-bundle-text"},
    )
    monkeypatch.setattr(
        batch_worker,
        "load_running_final_bundle",
        lambda **kwargs: {
            "institute_id": kwargs.get("institute_id", ""),
            "patient_id": kwargs.get("patient_id", ""),
            "visit_id": kwargs.get("visit_id", ""),
            "medical_text": "synthetic-bundle-text",
            "document_inventory": [{"document_type": "admission_record", "title": "入院记录"}],
        },
    )
    inst = _REF_05["institute_id"]
    ref_a = {"institute_id": inst, "patient_id": "syn_resume_p01", "visit_id": "syn_resume_v01"}
    ref_b = {"institute_id": inst, "patient_id": "syn_resume_p02", "visit_id": "syn_resume_v02"}
    ref_c = {"institute_id": inst, "patient_id": "syn_resume_p03", "visit_id": "syn_resume_v03"}
    all_resume_refs = [ref_a, ref_b, ref_c]

    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path / "materials"))
    monkeypatch.setattr(material_clinical, "configured", lambda: False)
    monkeypatch.setattr(
        service,
        "collect_records",
        lambda **kwargs: [
            {**ref, "record_id": ref["visit_id"], "scope": "final", "medical_text": "synthetic"}
            for ref in (kwargs.get("record_refs") or [ref_b, ref_c])
        ],
    )
    monkeypatch.setattr(service, "hydrate_records_with_medical_text", lambda records: records)

    # 原任务已保存病例 A 的完整 3 项，且仅为 A、B 保留了快照，C 缺少快照触发取材失败。
    origin_job_id = str(uuid.uuid4())
    origin_time = datetime(2026, 12, 8, 14, 0, 0)
    empty_programmatic = {
        table: {"rows": []}
        for table in (*programmatic_source_tables(), "inpat_registration")
    }
    fingerprints: dict[str, str] = {}
    with material_clinical.selected(clinical_sources.legacy_snapshot()):
        for ref in (ref_a, ref_b):
            identity = (ref["institute_id"], ref["patient_id"], ref["visit_id"])
            persisted = case_material_snapshot.persist(
                origin_job_id,
                {
                    "protocol": case_material_snapshot.PROTOCOL,
                    "identity": list(identity),
                    "schema": "public",
                    "binding": case_material_snapshot.source_binding(identity),
                    "tables": {},
                    "queries": {},
                    "programmatic_sources": empty_programmatic,
                    "domain_names": [],
                    "validation_material": {
                        "identity": list(identity),
                        "schema": "public",
                        "original_document_ids": [],
                        "documents": [],
                        "excluded_document_ids": {},
                    },
                },
            )
            fingerprints[ref["visit_id"]] = persisted["fingerprint"]

    origin_items_a = [
        {**_make_item(ref_a, _R1, "non_compliant"), "case_material_fingerprint": fingerprints[ref_a["visit_id"]]},
        {**_make_item(ref_a, _R2, "compliant"), "case_material_fingerprint": fingerprints[ref_a["visit_id"]]},
        {**_make_item(ref_a, _R3_PAUSED, "not_executed"), "case_material_fingerprint": fingerprints[ref_a["visit_id"]]},
    ]
    common_rule_filters = {
        "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": workspace.RULE_SET_VERSION,
        "rule_ids": list(_ENABLED_RULES),
        "selected_rule_ids": list(_ENABLED_RULES),
        "scoped_customer_rule_ids": list(_ALL_RULES),
        "paused_customer_rule_ids": [_R3_PAUSED],
        "customer_rule_count": len(_ALL_RULES),
        "execution_rule_count": len(_ENABLED_RULES),
        "clinical_source": clinical_sources.legacy_snapshot(),
        "validation_mode": "programmatic",
        "run_mode": "parallel",
        LX0609_TASK_SETTINGS_FILTER_KEY: capture_luxian_0609_task_settings(
            resolve_mainline_rule_decision_settings(settings)
        ),
        LX0609_TASK_RUNTIME_FILTER_KEY: capture_luxian_0609_task_runtime(qc_service),
    }

    import hashlib

    origin_filters_raw = json.dumps(
        {**common_rule_filters, "record_refs": list(all_resume_refs)},
        ensure_ascii=False,
    )
    origin_filters_sha256 = hashlib.sha256(origin_filters_raw.encode("utf-8")).hexdigest()
    retry_job_id = str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"medqc:retry:v1:{origin_job_id}:{origin_filters_sha256}")
    )
    retry_time = datetime(2026, 12, 8, 15, 10, 0)
    with engine.begin() as conn:
        conn.execute(
            jobs.insert().values(
                id=origin_job_id,
                draft_id="sichuan-rule-library",
                created_by="tester",
                status="failed",
                job_kind="leaf",
                rule_code="LX0609",
                rule_name="原任务",
                scope="final",
                created_at=origin_time,
                updated_at=origin_time,
                finished_at=origin_time,
                total_records=3,
                record_ids_json=json.dumps([r["visit_id"] for r in all_resume_refs]),
                filters_json=origin_filters_raw,
                items_json=json.dumps(origin_items_a, ensure_ascii=False),
                failed_records_json="[]",
                summary_json=json.dumps({"total_records": 3, "stale_attempt": True}),
            )
        )
        conn.execute(
            jobs.insert().values(
                id=retry_job_id,
                draft_id="sichuan-rule-library",
                created_by="tester",
                status="queued",
                job_kind="leaf",
                rule_code="LX0609",
                rule_name="续跑任务-BC执行",
                scope="final",
                created_at=retry_time,
                updated_at=retry_time,
                total_records=2,
                # 执行范围仅 B/C；合并结果范围登记在 result_record_refs 与 original_record_refs（A/B/C）。
                record_ids_json=json.dumps([ref_b["visit_id"], ref_c["visit_id"]]),
                filters_json=json.dumps(
                    {
                        **common_rule_filters,
                        "record_refs": [ref_b, ref_c],
                        "result_record_refs": list(all_resume_refs),
                        "retry_lineage": {
                            "schema_version": "qc-retry-lineage-v1",
                            "source_job_id": origin_job_id,
                            "source_filters_sha256": origin_filters_sha256,
                            "source_attempt": "",
                            "root_job_id": origin_job_id,
                            "material_job_id": origin_job_id,
                            "attempt": 1,
                        },
                        UNPROCESSED_RECORD_RETRY_FILTER_KEY: {
                            "schema_version": "unprocessed-record-retry-v1",
                            "source_job_id": origin_job_id,
                            "attempt": 1,
                            "max_attempts": 3,
                            "preserved_count": 1,
                            "remaining_count": 2,
                            "preserved_record_refs": [ref_a],
                            "failed_record_refs": [],
                            "unprocessed_record_refs": [ref_b, ref_c],
                            "record_refs": [ref_b, ref_c],
                            "original_record_refs": list(all_resume_refs),
                            "retryable_partial_count": 0,
                        },
                    },
                    ensure_ascii=False,
                ),
            )
        )

    async def _fake_eval_b(**kwargs):
        raw_rules = kwargs.get("rules") or ()
        rule_ids = [
            str(rule.get("rule_id") or rule.get("rule_code") or "").strip().upper()
            for rule in raw_rules
            if isinstance(rule, dict) and str(rule.get("rule_id") or rule.get("rule_code") or "").strip()
        ] or list(_ENABLED_RULES)
        results = []
        for rule_id in rule_ids:
            if rule_id == _R2:
                results.append(
                    {
                        "rule_id": rule_id,
                        "rule_name": f"合成规则-{rule_id}",
                        "status": "technical_error",
                        "result_status": "technical_error",
                        "reason_code": "llm_timeout",
                        "error": "synthetic_rule_timeout",
                    }
                )
            else:
                results.append(_make_item(ref_b, rule_id, "non_compliant"))
        return {"evaluation_results": results, "failed_records": []}

    qc_service.evaluate_running_final_bundle_input = _fake_eval_b
    qc_service.evaluate_document_with_rules = _fake_eval_b

    async def _provider():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        retry_job_id,
        workspace=service,
        qc_service_provider=_provider,
    )

    saved_retry = service.get_batch_job(job_id=retry_job_id)
    assert saved_retry is not None
    assert saved_retry["status"] == "failed"
    assert saved_retry["total_records"] == 3
    # 执行范围保持 B/C，未扩大重跑 A。
    assert saved_retry["record_ids"] == [ref_b["visit_id"], ref_c["visit_id"]]
    assert saved_retry["filters"]["record_refs"] == [ref_b, ref_c]
    assert saved_retry["filters"]["result_record_refs"] == list(all_resume_refs)

    # 逐规则统计同样不计入取材失败的 C（贡献均为 0）。
    retry_by_rule = {
        str(rr.get("rule_code") or rr.get("rule_id") or "").strip().upper(): rr
        for rr in saved_retry["summary"]["rule_results"]
    }
    assert retry_by_rule[_R1]["success_count"] == 2
    assert retry_by_rule[_R1]["compliant_records"] == 0
    assert retry_by_rule[_R1]["material_blocked_records"] == 1
    assert retry_by_rule[_R2]["success_count"] == 1
    assert retry_by_rule[_R2]["failed_count"] == 1
    assert retry_by_rule[_R2]["compliant_records"] == 1
    assert retry_by_rule[_R2]["material_blocked_records"] == 1

    # 真实任务详情 HTTP 接口返回 200（不再因 2 != 3 报 409）。
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: service)
    monkeypatch.setattr(qc_sichuan, "_resolve_batch_job_institute_scope_sync", lambda _u: None)
    app = FastAPI()
    app.include_router(qc_sichuan.router)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "tester",
        "roles": ["sync_admin"],
    }
    with TestClient(app) as client:
        resp = client.get(f"/api/v1/qc/sichuan/workspace/batch-jobs/{retry_job_id}")
    assert resp.status_code == 200, resp.text
    detail_data = resp.json()["data"]
    assert len(detail_data["items"]) == 5
    assert detail_data["summary"]["complete_record_count"] == 1
    assert detail_data["summary"]["partial_record_count"] == 1
    assert detail_data["summary"]["material_failed_record_count"] == 1

    # 单病历读回：A 保留完整原结果，B 可读部分项与失败规则，C 展示取材失败。
    a_dto = service.build_latest_single_record_result_dto(
        **ref_a,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert a_dto["state"] == "ready"
    assert a_dto["job_id"] == retry_job_id
    assert a_dto["data_origin"] == "canonical_result_envelope"
    assert a_dto["is_complete"] is True
    assert len(a_dto["items"]) == 3

    b_dto = service.build_latest_single_record_result_dto(
        **ref_b,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert b_dto["state"] == "ready"
    assert b_dto["job_id"] == retry_job_id
    assert b_dto["is_complete"] is False
    assert len(b_dto["items"]) == 2
    assert b_dto["failed_rule_ids"] == [_R2]

    c_dto = service.build_latest_single_record_result_dto(
        **ref_c,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert c_dto["state"] == "technical_error"
    assert c_dto["job_id"] == retry_job_id
    assert c_dto["failure_stage"] == "material_capture"
    assert c_dto["reason_code"] == "original_task_material_not_retained"
    assert c_dto["items"] == []


@pytest.mark.asyncio
async def test_ordinary_custom_rule_all_compliant_reports_success_1_compliant_1_with_0_items(
    isolated_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 验收：普通自定义规则（仅保存问题项、合规省略明细）1 份病例全合规时，明细 0 条且成功 1、合规 1。"""
    service, engine, jobs, _envelopes = isolated_storage
    qc_service = _ServiceStub()
    qc_service.client.max_parallel_records = 1
    base_settings = vars(_luxian_native_settings())
    base_settings["LUXIAN_0609_NATIVE_EXECUTION_ENABLED"] = False
    settings = Settings(
        _env_file=None,
        JWT_SECRET="synthetic-custom-rule-compliant-secret-0123456789",
        **base_settings,
    )
    monkeypatch.setattr(batch_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        batch_worker,
        "get_product_activation_service",
        lambda: SimpleNamespace(enforce=lambda: None),
    )
    monkeypatch.setattr(
        material_assembly,
        "engine",
        SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
    )
    monkeypatch.setattr(material_clinical, "configured", lambda: False)

    custom_rule_id = "CUSTOM-RULE-001"
    custom_ref = {
        "institute_id": _REF_05["institute_id"],
        "patient_id": "syn_custom_p01",
        "visit_id": "syn_custom_v01",
    }
    monkeypatch.setattr(
        qc_service,
        "get_rule_by_id",
        lambda rule_id: (
            {
                "id": custom_rule_id,
                "rule_id": custom_rule_id,
                "rule_code": custom_rule_id,
                "name": "普通自定义合规测试规则",
                "rule_name": "普通自定义合规测试规则",
                "target_document_type": "admission_record",
                "rule_type": "llm",
                "enabled": True,
            }
            if str(rule_id or "").strip().upper() == custom_rule_id
            else None
        ),
    )
    monkeypatch.setattr(
        service,
        "collect_records",
        lambda **_kwargs: [
            {
                **custom_ref,
                "record_id": custom_ref["visit_id"],
                "scope": "final",
                "medical_text": "synthetic-custom-text",
            }
        ],
    )
    monkeypatch.setattr(service, "hydrate_records_with_medical_text", lambda records: records)
    monkeypatch.setattr(
        batch_worker,
        "load_running_final_bundle",
        lambda **kwargs: {
            "institute_id": kwargs.get("institute_id", ""),
            "patient_id": kwargs.get("patient_id", ""),
            "visit_id": kwargs.get("visit_id", ""),
            "medical_text": "synthetic-custom-text",
            "document_inventory": [{"document_type": "admission_record", "title": "入院记录"}],
        },
    )

    async def _eval_compliant(**_kwargs):
        return {
            "evaluation_results": [
                {
                    "rule_id": custom_rule_id,
                    "rule_code": custom_rule_id,
                    "rule_name": "普通自定义合规测试规则",
                    "status": "compliant",
                    "result_status": "compliant",
                    "conclusion": "符合普通规则要求",
                    "evidence": "synthetic-evidence",
                    "metadata": {"executor_type": "program", "tokens_used": 0, "api_time": 0.01},
                }
            ],
            "failed_records": [],
        }

    qc_service.evaluate_running_final_bundle_input = _eval_compliant
    qc_service.evaluate_document_with_rules = _eval_compliant

    job_id = str(uuid.uuid4())
    now = datetime(2026, 12, 8, 16, 0, 0)
    with engine.begin() as conn:
        conn.execute(
            jobs.insert().values(
                id=job_id,
                draft_id="custom-rule-draft",
                created_by="tester",
                status="queued",
                job_kind="leaf",
                rule_code=custom_rule_id,
                rule_name="普通自定义规则全合规",
                scope="final",
                created_at=now,
                updated_at=now,
                total_records=1,
                record_ids_json=json.dumps([custom_ref["visit_id"]]),
                filters_json=json.dumps(
                    {
                        "rule_ids": [custom_rule_id],
                        "selected_rule_ids": [custom_rule_id],
                        "record_refs": [custom_ref],
                        "clinical_source": clinical_sources.legacy_snapshot(),
                        "run_mode": "parallel",
                    },
                    ensure_ascii=False,
                ),
            )
        )

    async def _provider():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        job_id,
        workspace=service,
        qc_service_provider=_provider,
    )

    saved_job = service.get_batch_job(job_id=job_id)
    assert saved_job is not None
    assert saved_job["status"] == "completed"
    assert saved_job["items"] == []
    rule_results = saved_job["summary"]["rule_results"]
    assert len(rule_results) == 1
    rr = rule_results[0]
    assert rr["rule_code"] == custom_rule_id
    assert rr["items"] == []
    assert rr["total_records"] == 1
    assert rr["success_count"] == 1
    assert rr["compliant_records"] == 1
    assert rr["issue_records"] == 0
    assert rr["failed_count"] == 0
    assert rr["material_blocked_records"] == 0


@pytest.mark.asyncio
async def test_failed_rule_retry_material_failure_counts_blocked_case_and_preserves_old_results(
    isolated_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 验收：同 ID 失败规则补跑（merge_retry_history）遇到取材失败时，取材失败计为 1 且旧结果仍可读。"""
    from app.services.qc_workspace.failed_rule_retry import (
        FAILED_RULE_RETRY_FILTER_KEY,
        FAILED_RULE_RETRY_SCHEMA_VERSION,
    )

    service, engine, jobs, _envelopes = isolated_storage
    qc_service = _ServiceStub()
    qc_service.client.max_parallel_records = 1
    base_settings = vars(_luxian_native_settings())
    base_settings["LUXIAN_0609_NATIVE_EXECUTION_ENABLED"] = False
    settings = Settings(
        _env_file=None,
        JWT_SECRET="synthetic-failed-retry-material-secret-0123456789",
        **base_settings,
    )
    monkeypatch.setattr(batch_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        batch_worker,
        "get_product_activation_service",
        lambda: SimpleNamespace(enforce=lambda: None),
    )
    monkeypatch.setattr(
        material_assembly,
        "engine",
        SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
    )
    monkeypatch.setattr(material_clinical, "configured", lambda: False)

    ref_a = {
        "institute_id": _REF_05["institute_id"],
        "patient_id": "syn_fr_p01",
        "visit_id": "syn_fr_v01",
    }
    case_key_a = CaseRef.from_mapping(ref_a).as_key()
    monkeypatch.setattr(
        service,
        "collect_records",
        lambda **_kwargs: [
            {**ref_a, "record_id": ref_a["visit_id"], "scope": "final", "medical_text": "synthetic"}
        ],
    )
    monkeypatch.setattr(service, "hydrate_records_with_medical_text", lambda records: records)

    async def _fail_capture(*_args, **_kwargs):
        raise case_material_snapshot.MaterialSnapshotError("material_capture_failed")

    monkeypatch.setattr(case_material_capture, "obtain_for_batch", _fail_capture)

    prev_items = [
        _make_item(ref_a, _R1, "non_compliant"),
        _make_item(ref_a, _R3_PAUSED, "not_executed"),
    ]
    prev_failures = [
        {
            **ref_a,
            "record_id": ref_a["visit_id"],
            "record_key": case_key_a,
            "rule_id": _R2,
            "rule_code": _R2,
            "error_phase": "result_status",
            "reason_code": "llm_timeout",
            "error": "previous_attempt_timeout",
        }
    ]
    job_id = str(uuid.uuid4())
    now = datetime(2026, 12, 8, 16, 10, 0)
    with engine.begin() as conn:
        conn.execute(
            jobs.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                created_by="tester",
                status="queued",
                job_kind="leaf",
                rule_code="LX0609",
                rule_name="失败规则同ID补跑-取材失败",
                scope="final",
                created_at=now,
                updated_at=now,
                total_records=1,
                record_ids_json=json.dumps([ref_a["visit_id"]]),
                filters_json=json.dumps(
                    {
                        "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
                        "rule_set_version": workspace.RULE_SET_VERSION,
                        "rule_ids": list(_ENABLED_RULES),
                        "selected_rule_ids": list(_ENABLED_RULES),
                        "scoped_customer_rule_ids": list(_ALL_RULES),
                        "paused_customer_rule_ids": [_R3_PAUSED],
                        "customer_rule_count": len(_ALL_RULES),
                        "execution_rule_count": len(_ENABLED_RULES),
                        "record_refs": [ref_a],
                        "clinical_source": clinical_sources.legacy_snapshot(),
                        "validation_mode": "programmatic",
                        "run_mode": "parallel",
                        FAILED_RULE_RETRY_FILTER_KEY: {
                            "schema_version": FAILED_RULE_RETRY_SCHEMA_VERSION,
                            "attempt": 1,
                            "max_attempts": 3,
                            "record_refs": [ref_a],
                            "rule_ids": [_R2],
                            "record_rule_map": {case_key_a: [_R2]},
                        },
                        LX0609_TASK_SETTINGS_FILTER_KEY: capture_luxian_0609_task_settings(
                            resolve_mainline_rule_decision_settings(settings)
                        ),
                        LX0609_TASK_RUNTIME_FILTER_KEY: capture_luxian_0609_task_runtime(qc_service),
                    },
                    ensure_ascii=False,
                ),
                items_json=json.dumps(prev_items, ensure_ascii=False),
                failed_records_json=json.dumps(prev_failures, ensure_ascii=False),
                summary_json=json.dumps(
                    {
                        "total_records": 1,
                        "execution_status": "partial_failed",
                        "rule_results": [
                            {"rule_code": _R1, "rule_name": f"合成规则-{_R1}", "total_records": 1},
                            {"rule_code": _R2, "rule_name": f"合成规则-{_R2}", "total_records": 1},
                            {"rule_code": _R3_PAUSED, "rule_name": f"合成规则-{_R3_PAUSED}", "total_records": 1},
                        ],
                    },
                    ensure_ascii=False,
                ),
            )
        )

    async def _provider():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        job_id,
        workspace=service,
        qc_service_provider=_provider,
    )

    saved_job = service.get_batch_job(job_id=job_id)
    assert saved_job is not None
    assert saved_job["status"] == "failed"
    summary = saved_job["summary"]
    assert summary["material_failure"]["code"] == "material_capture_failed"
    assert summary["material_failed_record_count"] == 1
    assert summary["failed_rule_count"] == 1
    # 合并结果分母保留原任务冻结范围（清单 3 条、可执行 2 条），不用本次 1 条补跑作分母。
    assert summary["customer_rule_count"] == 3
    assert summary["execution_rule_count"] == 2
    assert summary["completed_rule_count"] == 2
    assert summary["executable_result_count"] == 1
    assert summary["failed_rule_retry_material_failure"] == {
        "attempted_item_count": 1,
        "material_failed_record_count": 1,
        "preserved_results_readable": True,
    }
    assert len(saved_job["items"]) == 2
    assert len(saved_job["failed_records"]) == 1
    assert saved_job["failed_records"][0]["rule_id"] == _R2

    # 旧结果与失败规则原因对医生端依然可读。
    a_dto = service.build_latest_single_record_result_dto(
        **ref_a,
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
        expected_rule_ids=_ALL_RULES,
    )
    assert a_dto["state"] == "ready"
    assert a_dto["job_id"] == job_id
    assert a_dto["is_complete"] is False
    assert len(a_dto["items"]) == 2
    assert a_dto["failed_rule_ids"] == [_R2]

    # 客户安全投影与演示账号裁剪均须保留 failed_rule_retry_material_failure 与原冻结规则分母。
    safe = workspace.project_customer_safe_batch_job(saved_job, hmac_key="synthetic-hmac-key")
    demo = qc_sichuan._trim_batch_job_for_demo_account(safe)
    for projected_name, projected in (("safe", safe), ("demo", demo)):
        proj_summary = projected["summary"]
        assert proj_summary["total_records"] == 1, projected_name
        assert proj_summary["complete_record_count"] == 0, projected_name
        assert proj_summary["partial_record_count"] == 1, projected_name
        assert proj_summary["material_failed_record_count"] == 1, projected_name
        assert proj_summary["customer_rule_count"] == 3, projected_name
        assert proj_summary["execution_rule_count"] == 2, projected_name
        assert proj_summary["executable_result_count"] == 1, projected_name
        assert proj_summary["failed_rule_count"] == 1, projected_name
        assert proj_summary["failed_rule_retry_material_failure"] == {
            "attempted_item_count": 1,
            "material_failed_record_count": 1,
            "preserved_results_readable": True,
        }, projected_name
    assert len(demo["items"]) == 1
    assert demo["failed_records"] == []
    assert "material_failure" not in demo["summary"]

    # 类型异常字段按 fail-closed 丢弃，不透传给客户接口。
    tampered = {
        **saved_job,
        "summary": {
            **saved_job["summary"],
            "failed_rule_retry_material_failure": {
                "attempted_item_count": True,
                "material_failed_record_count": 1,
                "preserved_results_readable": "yes",
            },
        },
    }
    tampered_safe = workspace.project_customer_safe_batch_job(tampered, hmac_key="synthetic-hmac-key")
    assert "failed_rule_retry_material_failure" not in tampered_safe["summary"]


@pytest.mark.asyncio
async def test_real_worker_legacy_visit_id_record_rule_map_counts_both_cases_complete(
    isolated_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 真实 worker 端到端验收：旧格式 visit_id 键的 record_rule_map（A=R1、B=R2）各自交齐时，worker 与客户投影均报 2 份完整。"""
    service, engine, jobs, _envelopes = isolated_storage
    qc_service = _ServiceStub()
    qc_service.client.max_parallel_records = 2
    base_settings = vars(_luxian_native_settings())
    base_settings["LUXIAN_0609_NATIVE_EXECUTION_ENABLED"] = False
    settings = Settings(
        _env_file=None,
        JWT_SECRET="synthetic-legacy-map-worker-secret-0123456789",
        **base_settings,
    )
    monkeypatch.setattr(batch_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        batch_worker,
        "get_product_activation_service",
        lambda: SimpleNamespace(enforce=lambda: None),
    )
    monkeypatch.setattr(
        material_assembly,
        "engine",
        SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
    )
    monkeypatch.setattr(
        material_assembly,
        "_assemble_scene_bundle",
        lambda **_kwargs: {"medical_text": "synthetic-bundle-text"},
    )
    monkeypatch.setattr(
        batch_worker,
        "load_running_final_bundle",
        lambda **kwargs: {
            "institute_id": kwargs.get("institute_id", ""),
            "patient_id": kwargs.get("patient_id", ""),
            "visit_id": kwargs.get("visit_id", ""),
            "medical_text": "synthetic-bundle-text",
            "document_inventory": [{"document_type": "admission_record", "title": "入院记录"}],
        },
    )
    monkeypatch.setattr(material_clinical, "configured", lambda: False)

    from app.services.sample_programmatic_evidence import programmatic_source_tables

    empty_programmatic = {
        table: {"rows": []}
        for table in (*programmatic_source_tables(), "inpat_registration")
    }

    async def _fake_obtain_for_batch(job_id, identity, **_kwargs):
        return {
            "protocol": case_material_snapshot.PROTOCOL,
            "identity": list(identity),
            "schema": "pdfmat_012345abcdef",
            "binding": case_material_snapshot.source_binding(identity),
            "fingerprint": "c" * 64,
            "tables": {},
            "queries": {},
            "programmatic_sources": empty_programmatic,
            "domain_names": [],
            "validation_material": {
                "identity": list(identity),
                "schema": "pdfmat_012345abcdef",
                "original_document_ids": [],
                "documents": [],
                "excluded_document_ids": {},
            },
        }

    ref_a = {
        "institute_id": _REF_05["institute_id"],
        "patient_id": "syn_legacy_p01",
        "visit_id": "syn_legacy_v01",
    }
    ref_b = {
        "institute_id": _REF_05["institute_id"],
        "patient_id": "syn_legacy_p02",
        "visit_id": "syn_legacy_v02",
    }
    ref_c = {
        "institute_id": _REF_05["institute_id"],
        "patient_id": "syn_legacy_p03",
        "visit_id": "syn_legacy_v03",
    }
    three_refs = [ref_a, ref_b, ref_c]

    async def _fake_obtain_for_batch_with_c(job_id, identity, **_kwargs):
        if identity[2] == ref_c["visit_id"]:
            raise case_material_snapshot.MaterialSnapshotError("material_capture_failed")
        return await _fake_obtain_for_batch(job_id, identity, **_kwargs)

    monkeypatch.setattr(case_material_capture, "obtain_for_batch", _fake_obtain_for_batch_with_c)
    monkeypatch.setattr(
        service,
        "collect_records",
        lambda **kwargs: [
            {**ref, "record_id": ref["visit_id"], "scope": "final", "medical_text": "synthetic"}
            for ref in (kwargs.get("record_refs") or three_refs)
        ],
    )
    monkeypatch.setattr(service, "hydrate_records_with_medical_text", lambda records: records)

    def _build_eval_results(visit_id: str, rule_ids: list[str]) -> dict:
        ref = ref_a if visit_id == ref_a["visit_id"] else ref_b
        return {
            "evaluation_results": [_make_item(ref, rule_id, "compliant") for rule_id in rule_ids],
            "failed_records": [],
        }

    async def _fake_evaluate_bundle(**kwargs):
        bundle = kwargs.get("bundle") or {}
        visit_id = str(bundle.get("visit_id") or kwargs.get("visit_id") or "")
        return _build_eval_results(visit_id, list(kwargs.get("rule_ids") or _ENABLED_RULES))

    async def _fake_evaluate_document_with_rules(**kwargs):
        visit_id = str(kwargs.get("source_visit_id") or kwargs.get("document_id") or "")
        raw_rules = kwargs.get("rules") or ()
        rule_ids = [
            str(rule.get("rule_id") or rule.get("rule_code") or "").strip().upper()
            for rule in raw_rules
            if isinstance(rule, dict) and str(rule.get("rule_id") or rule.get("rule_code") or "").strip()
        ] or list(_ENABLED_RULES)
        return _build_eval_results(visit_id, rule_ids)

    qc_service.evaluate_running_final_bundle_input = _fake_evaluate_bundle
    qc_service.evaluate_document_with_rules = _fake_evaluate_document_with_rules

    job_id = str(uuid.uuid4())
    now = datetime(2026, 12, 8, 16, 0, 0)
    from app.services.qc_workspace.failed_rule_retry import (
        FAILED_RULE_RETRY_FILTER_KEY,
        FAILED_RULE_RETRY_SCHEMA_VERSION,
    )

    filters = {
        "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": workspace.RULE_SET_VERSION,
        "rule_ids": [_R1, _R2],
        "selected_rule_ids": [_R1, _R2],
        "scoped_customer_rule_ids": [_R1, _R2],
        "customer_rule_count": 2,
        "execution_rule_count": 2,
        "record_refs": list(three_refs),
        # 旧格式：以 visit_id 作为 record_rule_map 键，A 只配 R1、B 只配 R2、C 配 R1（取材失败）。
        "record_rule_map": {
            ref_a["visit_id"]: [_R1],
            ref_b["visit_id"]: [_R2],
            ref_c["visit_id"]: [_R1],
        },
        FAILED_RULE_RETRY_FILTER_KEY: {
            "schema_version": FAILED_RULE_RETRY_SCHEMA_VERSION,
            "attempt": 1,
            "max_attempts": 3,
            "rule_ids": [_R1, _R2],
            "record_refs": list(three_refs),
            "record_rule_map": {
                ref_a["visit_id"]: [_R1],
                ref_b["visit_id"]: [_R2],
                ref_c["visit_id"]: [_R1],
            },
        },
        "clinical_source": clinical_sources.legacy_snapshot(),
        "validation_mode": "programmatic",
        "run_mode": "parallel",
        LX0609_TASK_SETTINGS_FILTER_KEY: capture_luxian_0609_task_settings(
            resolve_mainline_rule_decision_settings(settings)
        ),
        LX0609_TASK_RUNTIME_FILTER_KEY: capture_luxian_0609_task_runtime(qc_service),
    }
    prev_failures = [
        {
            **ref_a,
            "record_id": ref_a["visit_id"],
            "record_key": CaseRef.from_mapping(ref_a).as_key(),
            "rule_id": _R1,
            "rule_code": _R1,
            "error_phase": "result_status",
            "reason_code": "llm_timeout",
            "error": "synthetic_rule_timeout",
        },
        {
            **ref_b,
            "record_id": ref_b["visit_id"],
            "record_key": CaseRef.from_mapping(ref_b).as_key(),
            "rule_id": _R2,
            "rule_code": _R2,
            "error_phase": "result_status",
            "reason_code": "llm_timeout",
            "error": "synthetic_rule_timeout",
        },
        {
            **ref_c,
            "record_id": ref_c["visit_id"],
            "record_key": CaseRef.from_mapping(ref_c).as_key(),
            "rule_id": _R1,
            "rule_code": _R1,
            "error_phase": "result_status",
            "reason_code": "llm_timeout",
            "error": "synthetic_rule_timeout",
        },
    ]
    with engine.begin() as conn:
        conn.execute(
            jobs.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                created_by="tester",
                status="queued",
                job_kind="leaf",
                rule_code="LX0609",
                rule_name="合成旧格式逐例规则映射-真实Worker",
                scope="final",
                created_at=now,
                updated_at=now,
                total_records=3,
                record_ids_json=json.dumps([r["visit_id"] for r in three_refs]),
                filters_json=json.dumps(filters, ensure_ascii=False),
                items_json=json.dumps([], ensure_ascii=False),
                failed_records_json=json.dumps(prev_failures, ensure_ascii=False),
                summary_json=json.dumps(
                    {
                        "total_records": 3,
                        "execution_status": "failed",
                        "rule_results": [
                            {"rule_code": _R1, "rule_name": f"合成规则-{_R1}", "total_records": 3},
                            {"rule_code": _R2, "rule_name": f"合成规则-{_R2}", "total_records": 3},
                        ],
                    },
                    ensure_ascii=False,
                ),
            )
        )

    async def _provider():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        job_id,
        workspace=service,
        qc_service_provider=_provider,
    )

    saved_job = service.get_batch_job(job_id=job_id)
    assert saved_job is not None
    assert saved_job["status"] == "failed"
    assert saved_job["summary"]["complete_record_count"] == 2
    assert saved_job["summary"]["material_failed_record_count"] == 1
    assert len(saved_job["items"]) == 2

    # 客户安全投影（即使旧摘要缺失 complete_record_count）也同样报 2 份完整。
    legacy_summary = {
        k: v for k, v in saved_job["summary"].items() if k != "complete_record_count"
    }
    projected = workspace.project_customer_safe_batch_job(
        {**saved_job, "summary": legacy_summary},
        hmac_key="synthetic-hmac-key",
    )
    assert projected["summary"]["complete_record_count"] == 2


