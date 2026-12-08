"""阶段 1 验收：unprocessed_records 断点续跑、快照复用、预算与取消屏障。"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.qc_worker.recovery import RecoveryOutcome, WorkerRecovery
from app.routers import qc_sichuan
from app.services import case_material_capture
from app.services import case_material_snapshot as materials
from app.services import custom_qc_workspace_service as workspace
from app.services import sichuan_workspace_batch_worker as batch_worker
from app.services.case_identity import CaseRef
from app.services.qc_workspace.unprocessed_record_retry import (
    UNPROCESSED_RECORD_RETRY_FILTER_KEY,
    build_unprocessed_record_retry_scope,
    merge_unprocessed_record_retry_results,
)

pytestmark = pytest.mark.usefixtures("workspace_tables_without_database")

_RULE_IDS = ("LX0609-01-01-01", "LX0609-01-02-01")


def _case_ref(index: int) -> dict[str, str]:
    return {
        "institute_id": "test-i",
        "patient_id": f"syn-p{index:02d}",
        "visit_id": f"syn-v{index:02d}",
    }


def _canonical_item(identity: dict[str, str], rule_id: str, *, fingerprint: str | None = None) -> dict:
    item = {
        **identity,
        "record_id": identity["visit_id"],
        "record_key": CaseRef.from_mapping(identity).as_key(),
        "rule_id": rule_id,
        "rule_code": rule_id,
        "rule_version": workspace.RULE_SET_VERSION,
        "schema_version": "lx0609-customer-result-v2",
        "status": "compliant",
        "result_status": "compliant",
        "display_status": "compliant",
        "is_compliant": True,
        "reason_code": "requirement_within_threshold",
        "findings": "已完成核对。",
    }
    if fingerprint is not None:
        item["case_material_fingerprint"] = fingerprint
    return item


def _install_retry_account(monkeypatch: pytest.MonkeyPatch):
    from app.database import connection
    from app.database.models.v36_reports import SysUser

    engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SysUser.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    with sessions.begin() as session:
        session.add(
            SysUser(
                id="tester",
                username="synthetic-resume-owner",
                display_name="合成续跑账号",
                password_hash="synthetic",
                role="qc_manager",
                institute_id="test-i",
                is_active=True,
            )
        )
    monkeypatch.setattr(connection, "SessionLocal", sessions)
    return engine


def _seed_material_snapshots(
    tmp_path, monkeypatch: pytest.MonkeyPatch, *, job_id: str, refs: list[dict[str, str]]
) -> dict[tuple[str, str, str], str]:
    from app.database import clinical_connection as material_clinical
    from app.services import clinical_sources
    from app.services.sample_programmatic_evidence import programmatic_source_tables

    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path / "materials"))
    fingerprints: dict[tuple[str, str, str], str] = {}
    empty_programmatic = {
        table: {"rows": []}
        for table in (*programmatic_source_tables(), "inpat_registration")
    }
    with material_clinical.selected(clinical_sources.legacy_snapshot()):
        for idx, ref in enumerate(refs, 1):
            identity = (ref["institute_id"], ref["patient_id"], ref["visit_id"])
            persisted = materials.persist(
                job_id,
                {
                    "protocol": materials.PROTOCOL,
                    "identity": list(identity),
                    "schema": "cdm",
                    "binding": "",
                    "tables": {},
                    "queries": {},
                    "programmatic_sources": empty_programmatic,
                    "domain_names": [],
                    "synthetic_case_no": idx,
                },
            )
            fingerprints[identity] = persisted["fingerprint"]
    return fingerprints


@pytest.fixture
def resume_storage(monkeypatch: pytest.MonkeyPatch):
    from app.services.qc_dispatch.repository import QCDispatchRepository

    account_engine = _install_retry_account(monkeypatch)
    service = workspace.CustomQCWorkspaceService()
    metadata = sa.MetaData()
    jobs = service._batch_job_table.to_metadata(metadata, schema=None)
    envelopes = service._record_result_envelope_table.to_metadata(metadata, schema=None)
    engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = sessionmaker(bind=engine)
    dispatch_repo = QCDispatchRepository(factory, jobs, schema=None)
    dispatch_repo.dispatch_table = dispatch_repo.dispatch_table.to_metadata(metadata, schema=None)
    dispatch_repo.outbox_table = dispatch_repo.outbox_table.to_metadata(metadata, schema=None)
    dispatch_repo.archive_table = dispatch_repo.archive_table.to_metadata(metadata, schema=None)
    metadata.create_all(engine)
    service._batch_job_table = jobs
    service._record_result_envelope_table = envelopes
    service._qc_dispatch = dispatch_repo
    monkeypatch.setattr(workspace, "_session", factory)
    yield service, engine, jobs, envelopes
    engine.dispose()
    account_engine.dispose()


def _insert_lx0609_job(
    engine,
    jobs,
    *,
    job_id: str,
    refs: list[dict[str, str]],
    status: str = "queued",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    extra_filters: dict | None = None,
    items: list[dict] | None = None,
    failed_records: list[dict] | None = None,
    summary: dict | None = None,
) -> None:
    from app.services import clinical_sources

    now = created_at or datetime(2026, 12, 7, 10, 0, 0)
    filters = {
        "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": workspace.RULE_SET_VERSION,
        "rule_ids": list(_RULE_IDS),
        "selected_rule_ids": list(_RULE_IDS),
        "scoped_customer_rule_ids": list(_RULE_IDS),
        "record_refs": list(refs),
        "clinical_source": clinical_sources.legacy_snapshot(),
        **(extra_filters or {}),
    }
    with engine.begin() as conn:
        conn.execute(
            jobs.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                created_by="tester",
                status=status,
                rule_code="LX0609",
                rule_name="27例断点续跑验收任务",
                scope="final",
                created_at=now,
                updated_at=updated_at or now,
                total_records=len(refs),
                record_ids_json=json.dumps([r["visit_id"] for r in refs]),
                filters_json=json.dumps(filters, ensure_ascii=False),
                items_json=json.dumps(items, ensure_ascii=False) if items is not None else None,
                failed_records_json=(
                    json.dumps(failed_records, ensure_ascii=False)
                    if failed_records is not None
                    else None
                ),
                summary_json=json.dumps(summary, ensure_ascii=False) if summary is not None else None,
            )
        )


def _build_synthetic_qc_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    service,
    refs: list[dict[str, str]],
    evaluated_visits: list[str],
    fingerprints_seen: dict[str, str],
    evaluated_calls: list[tuple[str, tuple[str, ...]]] | None = None,
):
    from app.core.settings import Settings
    from app.services.bundles import assembly as material_assembly
    from app.database import clinical_connection as material_clinical
    from app.services.luxian_0609.rule_decision_settings import (
        capture_luxian_0609_task_runtime,
        capture_luxian_0609_task_settings,
        resolve_mainline_rule_decision_settings,
    )
    from tests.unit.test_qc_sichuan_batch_throughput import (
        _ServiceStub,
        _luxian_native_settings,
    )

    qc_service = _ServiceStub()
    qc_service.client.max_parallel_records = 4
    settings = Settings(
        _env_file=None,
        JWT_SECRET="synthetic-unprocessed-resume-test",
        **vars(_luxian_native_settings()),
    )
    monkeypatch.setattr(batch_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        batch_worker,
        "get_product_activation_service",
        lambda: SimpleNamespace(enforce=lambda: None),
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
    monkeypatch.setattr(material_clinical, "configured", lambda: True)
    monkeypatch.setattr(
        case_material_capture,
        "capture",
        lambda **_kwargs: pytest.fail("补跑必须复用原任务快照，不得重新取材"),
    )

    def _collect_records(**kwargs):
        requested = kwargs.get("record_refs") or refs
        return [
            {
                **ref,
                "record_id": ref["visit_id"],
                "scope": "final",
                "medical_text": "synthetic",
            }
            for ref in requested
        ]

    monkeypatch.setattr(service, "collect_records", _collect_records)
    monkeypatch.setattr(service, "hydrate_records_with_medical_text", lambda records: records)

    async def _evaluate_bundle(**kwargs):
        bundle = kwargs.get("bundle") or {}
        visit_id = str(bundle.get("visit_id") or kwargs.get("visit_id") or "")
        institute_id = str(bundle.get("institute_id") or kwargs.get("institute_id") or "test-i")
        patient_id = str(bundle.get("patient_id") or kwargs.get("patient_id") or "")
        rule_ids = tuple(kwargs.get("rule_ids") or _RULE_IDS)
        evaluated_visits.append(visit_id)
        if evaluated_calls is not None:
            evaluated_calls.append((visit_id, rule_ids))
        active = materials.current()
        assert active is not None, "补跑必须激活原任务冻结快照"
        fingerprints_seen[visit_id] = active["fingerprint"]
        identity = {
            "institute_id": institute_id,
            "patient_id": patient_id,
            "visit_id": visit_id,
        }
        return {
            "evaluation_results": [
                _canonical_item(identity, rule_id)
                for rule_id in rule_ids
            ],
            "token_usage": {"total_tokens": 100, "prompt_tokens": 80, "completion_tokens": 20},
        }

    async def _evaluate_document_with_rules(**kwargs):
        visit_id = str(kwargs.get("source_visit_id") or kwargs.get("document_id") or "")
        institute_id = str(kwargs.get("source_institute_id") or "test-i")
        patient_id = str(kwargs.get("source_patient_id") or "")
        raw_rules = kwargs.get("rules") or ()
        rule_ids = tuple(
            str(rule.get("rule_id") or rule.get("rule_code") or "").strip().upper()
            for rule in raw_rules
            if isinstance(rule, dict) and str(rule.get("rule_id") or rule.get("rule_code") or "").strip()
        ) or _RULE_IDS
        evaluated_visits.append(visit_id)
        if evaluated_calls is not None:
            evaluated_calls.append((visit_id, rule_ids))
        active = materials.current()
        assert active is not None, "补跑必须激活原任务冻结快照"
        fingerprints_seen[visit_id] = active["fingerprint"]
        identity = {
            "institute_id": institute_id,
            "patient_id": patient_id,
            "visit_id": visit_id,
        }
        return {
            "evaluation_results": [
                _canonical_item(identity, rule_id)
                for rule_id in rule_ids
            ],
            "token_usage": {"total_tokens": 100, "prompt_tokens": 80, "completion_tokens": 20},
        }

    qc_service.evaluate_running_final_bundle_input = _evaluate_bundle
    qc_service.evaluate_document_with_rules = _evaluate_document_with_rules
    frozen_runtime_filters = {
        "lx0609_task_settings": capture_luxian_0609_task_settings(
            resolve_mainline_rule_decision_settings(settings)
        ),
        "lx0609_task_runtime": capture_luxian_0609_task_runtime(qc_service),
        "sample_pool_id": "SYNTHETIC-POOL-RESUME",
        "validation_mode": "programmatic",
        "run_mode": "parallel",
    }
    return qc_service, frozen_runtime_filters


@pytest.mark.asyncio
async def test_27_records_crash_after_10_resumes_remaining_17_reuses_snapshots_and_merges_canonical(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, engine, jobs, envelopes = resume_storage
    refs = [_case_ref(i) for i in range(1, 28)]
    job_id = str(uuid.uuid4())
    fingerprints = _seed_material_snapshots(tmp_path, monkeypatch, job_id=job_id, refs=refs)

    evaluated_visits: list[str] = []
    fingerprints_seen: dict[str, str] = {}
    qc_service, runtime_filters = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs,
        evaluated_visits=evaluated_visits,
        fingerprints_seen=fingerprints_seen,
    )
    _insert_lx0609_job(
        engine,
        jobs,
        job_id=job_id,
        refs=refs,
        status="queued",
        extra_filters=runtime_filters,
    )
    claim_filters_json = service.mark_batch_job_running(job_id=job_id)
    assert isinstance(claim_filters_json, str)

    # 模拟第 1..10 例完整落盘，第 11 例只保存了一半中间结果，随后进程强杀崩溃。
    first_10_items = [
        _canonical_item(ref, rule_id, fingerprint=fingerprints[(ref["institute_id"], ref["patient_id"], ref["visit_id"])])
        for ref in refs[:10]
        for rule_id in _RULE_IDS
    ]
    partial_11th_item = _canonical_item(
        refs[10],
        _RULE_IDS[0],
        fingerprint=fingerprints[(refs[10]["institute_id"], refs[10]["patient_id"], refs[10]["visit_id"])],
    )
    service.update_batch_job_progress(
        job_id=job_id,
        attempt_filters_json=claim_filters_json,
        step_key="run",
        rule_index=len(_RULE_IDS),
        rule_count=len(_RULE_IDS),
        processed_records=10,
        total_records=27,
        items=[*first_10_items, partial_11th_item],
        failed_records=[],
        summary_patch={"total_records": 27},
        progress_patch={"processed_records": 10, "total_records": 27},
    )

    # 租约过期，失联巡检将其标记为 failed 并自动派生未处理病例补跑任务。
    stale_time = datetime.utcnow() - timedelta(minutes=10)
    with engine.begin() as conn:
        conn.execute(jobs.update().where(jobs.c.id == job_id).values(updated_at=stale_time))

    submitted: list[str] = []
    outcome = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=submitted.append,
    )
    assert outcome["expired"] == (job_id,)
    assert len(outcome["resumed"]) == 1
    retry_job_id = outcome["resumed"][0]
    assert retry_job_id != job_id
    assert submitted == [retry_job_id]

    # 验收 1：已保存的前 10 例通过 saved_partial_task 立即可读；第 11 例不完整结果绝不伪造可读。
    for ref in refs[:10]:
        dto = service.build_latest_single_record_result_dto(
            institute_id=ref["institute_id"],
            patient_id=ref["patient_id"],
            visit_id=ref["visit_id"],
            rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
            rule_set_version=workspace.RULE_SET_VERSION,
        )
        assert dto["state"] == "ready"
        assert dto["data_origin"] == "saved_partial_task"
        assert dto["job_id"] == job_id
        assert dto["completed_rule_count"] == 2
        assert len(dto["items"]) == 2

    eleventh_dto = service.build_latest_single_record_result_dto(
        institute_id=refs[10]["institute_id"],
        patient_id=refs[10]["patient_id"],
        visit_id=refs[10]["visit_id"],
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
    )
    assert eleventh_dto["state"] == "technical_error"

    # 验收 2：补跑 attempt 仅包含剩余 17 例，且 material_job_id 指向原任务。
    retry_job = service.get_batch_job_for_processing(job_id=retry_job_id)
    assert retry_job is not None
    assert retry_job["filters"]["record_refs"] == refs[10:]
    assert len(retry_job["filters"]["record_refs"]) == 17
    assert retry_job["filters"]["retry_lineage"]["material_job_id"] == job_id
    assert retry_job["filters"][UNPROCESSED_RECORD_RETRY_FILTER_KEY]["preserved_count"] == 10
    assert retry_job["filters"][UNPROCESSED_RECORD_RETRY_FILTER_KEY]["remaining_count"] == 17

    # 验收 3：执行补跑；前 10 例模型调用为 0，后 17 例复用原快照（capture 0 次、指纹不变）。
    async def _fake_qc_service():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        retry_job_id,
        workspace=service,
        qc_service_provider=_fake_qc_service,
    )

    first_10_visits = {r["visit_id"] for r in refs[:10]}
    remaining_17_visits = [r["visit_id"] for r in refs[10:]]
    assert first_10_visits.isdisjoint(evaluated_visits)
    assert sorted(evaluated_visits) == sorted(remaining_17_visits)
    for ref in refs[10:]:
        identity = (ref["institute_id"], ref["patient_id"], ref["visit_id"])
        assert fingerprints_seen[ref["visit_id"]] == fingerprints[identity]

    # 验收 4：最终合并完成，27 例全部写入 Canonical Envelope，latest-result 无冲突选中补跑轮次。
    final_job = service.get_batch_job_for_processing(job_id=retry_job_id)
    assert final_job["status"] == "completed"
    assert final_job["total_records"] == 27
    assert len(final_job["items"]) == 54
    assert final_job["failed_records"] == []

    with engine.connect() as conn:
        env_rows = conn.execute(
            sa.select(envelopes.c.visit_id, envelopes.c.result_count).where(
                envelopes.c.root_job_id == retry_job_id
            )
        ).mappings().all()
    assert len(env_rows) == 27
    assert all(row["result_count"] == 2 for row in env_rows)

    for ref in refs:
        latest = service.build_latest_single_record_result_dto(
            institute_id=ref["institute_id"],
            patient_id=ref["patient_id"],
            visit_id=ref["visit_id"],
            rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
            rule_set_version=workspace.RULE_SET_VERSION,
        )
        assert latest["state"] == "ready"
        assert latest["is_complete"] is True
        assert latest["data_origin"] == "canonical_result_envelope"
        assert latest["job_id"] == retry_job_id
        assert len(latest["items"]) == 2


def test_unprocessed_retry_stops_at_failure_budget_exhausted(resume_storage) -> None:
    service, engine, jobs, _envelopes = resume_storage
    refs = [_case_ref(i) for i in range(1, 6)]
    current_id = str(uuid.uuid4())
    _insert_lx0609_job(
        engine,
        jobs,
        job_id=current_id,
        refs=refs,
        status="queued",
        extra_filters={"unprocessed_retry_budget": 2},
    )

    # 连续中断 3 次：前 2 次在预算内派生补跑，第 3 次预算耗尽停止并标记 retry_budget_exhausted。
    for round_index in range(1, 4):
        claim = service.mark_batch_job_running(job_id=current_id)
        assert isinstance(claim, str)
        saved_items = [
            _canonical_item(ref, rule_id)
            for ref in refs[:round_index]
            for rule_id in _RULE_IDS
        ]
        service.update_batch_job_progress(
            job_id=current_id,
            attempt_filters_json=claim,
            step_key="run",
            rule_index=2,
            rule_count=2,
            processed_records=round_index,
            total_records=len(refs),
            items=saved_items,
            failed_records=[],
        )
        with engine.begin() as conn:
            conn.execute(
                jobs.update()
                .where(jobs.c.id == current_id)
                .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
            )
        submitted: list[str] = []
        outcome = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
            service,
            stale_before=datetime.utcnow() - timedelta(minutes=3),
            submit_job=submitted.append,
        )
        assert outcome["expired"] == (current_id,)
        if round_index <= 2:
            assert len(outcome["resumed"]) == 1
            current_id = outcome["resumed"][0]
        else:
            assert outcome["resumed"] == ()
            assert submitted == []
            exhausted_job = service.get_batch_job_for_processing(job_id=current_id)
            assert exhausted_job["summary"]["unprocessed_record_retry"]["status"] == "exhausted"
            assert (
                exhausted_job["summary"]["unprocessed_record_retry"]["reason_code"]
                == "retry_budget_exhausted"
            )


@pytest.mark.asyncio
async def test_nonretryable_failed_case_is_excluded_from_unprocessed_records_and_preserved(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, engine, jobs, envelopes = resume_storage
    refs = [_case_ref(i) for i in range(1, 6)]
    job_id = str(uuid.uuid4())
    fingerprints = _seed_material_snapshots(tmp_path, monkeypatch, job_id=job_id, refs=refs)

    evaluated_visits: list[str] = []
    fingerprints_seen: dict[str, str] = {}
    qc_service, runtime_filters = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs,
        evaluated_visits=evaluated_visits,
        fingerprints_seen=fingerprints_seen,
    )
    _insert_lx0609_job(
        engine,
        jobs,
        job_id=job_id,
        refs=refs,
        status="queued",
        extra_filters=runtime_filters,
    )
    claim = service.mark_batch_job_running(job_id=job_id)
    assert isinstance(claim, str)

    # 第 1、2 例完整完成；第 3 例存在不可重试失败（privacy_guard_blocked）；第 4、5 例未处理。
    items = [
        _canonical_item(ref, rule_id, fingerprint=fingerprints[(ref["institute_id"], ref["patient_id"], ref["visit_id"])])
        for ref in refs[:2]
        for rule_id in _RULE_IDS
    ]
    nonretryable_failure = {
        **refs[2],
        "record_id": refs[2]["visit_id"],
        "record_key": CaseRef.from_mapping(refs[2]).as_key(),
        "rule_id": _RULE_IDS[0],
        "reason_code": "privacy_guard_blocked",
        "error_phase": "result_status",
        "error": "模型请求未通过隐私保护检查。",
    }
    service.update_batch_job_progress(
        job_id=job_id,
        attempt_filters_json=claim,
        step_key="run",
        rule_index=2,
        rule_count=2,
        processed_records=3,
        total_records=5,
        items=items,
        failed_records=[nonretryable_failure],
    )
    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == job_id)
            .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
        )

    submitted: list[str] = []
    outcome = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=submitted.append,
    )
    assert len(outcome["resumed"]) == 1
    retry_job_id = outcome["resumed"][0]
    retry_job = service.get_batch_job_for_processing(job_id=retry_job_id)
    # 不可重试的第 3 例绝不能被带入未处理补跑范围。
    assert retry_job["filters"]["record_refs"] == refs[3:]

    async def _fake_qc_service():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        retry_job_id,
        workspace=service,
        qc_service_provider=_fake_qc_service,
    )

    assert sorted(evaluated_visits) == ["syn-v04", "syn-v05"]
    final_job = service.get_batch_job_for_processing(job_id=retry_job_id)
    assert final_job["status"] == "failed"
    assert len(final_job["failed_records"]) == 1
    assert final_job["failed_records"][0]["visit_id"] == "syn-v03"
    assert final_job["failed_records"][0]["reason_code"] == "privacy_guard_blocked"
    # 第 1、2、4、5 共 4 例完整病例成功写入 Canonical Envelope。
    with engine.connect() as conn:
        env_visits = sorted(
            row["visit_id"]
            for row in conn.execute(
                sa.select(envelopes.c.visit_id).where(envelopes.c.root_job_id == retry_job_id)
            ).mappings()
        )
    assert env_visits == ["syn-v01", "syn-v02", "syn-v04", "syn-v05"]


def test_canceled_job_never_generates_unprocessed_record_retry(resume_storage) -> None:
    service, engine, jobs, _envelopes = resume_storage
    refs = [_case_ref(i) for i in range(1, 6)]
    job_id = str(uuid.uuid4())
    _insert_lx0609_job(engine, jobs, job_id=job_id, refs=refs, status="queued")
    claim = service.mark_batch_job_running(job_id=job_id)
    assert isinstance(claim, str)
    items = [_canonical_item(ref, rule_id) for ref in refs[:2] for rule_id in _RULE_IDS]
    service.update_batch_job_progress(
        job_id=job_id,
        attempt_filters_json=claim,
        step_key="run",
        rule_index=2,
        rule_count=2,
        processed_records=2,
        total_records=5,
        items=items,
        failed_records=[],
    )
    service.cancel_batch_job(job_id=job_id, created_by="tester")
    canceled_job = service.get_batch_job_for_processing(job_id=job_id)
    assert canceled_job["status"] == "canceled"
    assert build_unprocessed_record_retry_scope(canceled_job) is None
    assert (
        service.retry_batch_job(
            job_id=job_id,
            created_by="tester",
            automatic=True,
            expected_attempt_filters_json=canceled_job["_claim_filters_json"],
        )
        is None
    )


def test_mq_worker_recovery_schedules_unprocessed_records_and_respects_budget() -> None:
    refs = [_case_ref(i) for i in range(1, 6)]
    items = [_canonical_item(ref, rule_id) for ref in refs[:2] for rule_id in _RULE_IDS]

    def _mq_job(extra_filters=None):
        return {
            "id": "mq-job-1",
            "job_kind": "leaf",
            "created_by": "tester",
            "status": "failed",
            "filters": {
                "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
                "rule_ids": list(_RULE_IDS),
                "scoped_customer_rule_ids": list(_RULE_IDS),
                "record_refs": refs,
                "qc_dispatch": {"schema_version": 1, "mode": "rabbitmq"},
                **(extra_filters or {}),
            },
            "items": items,
            "failed_records": [],
            "_claim_filters_json": "attempt-v1",
        }

    class _Repo:
        def __init__(self, *, failure_count=0, failure_budget=2):
            self.dispatch = SimpleNamespace(
                mode="rabbitmq",
                generation=1,
                failure_count=failure_count,
                failure_budget=failure_budget,
                recovery_kind=None,
            )
            self.recoveries = []
            self.terminal = []

        def get_dispatch(self, _jid):
            return self.dispatch

        def get_job_status(self, _jid):
            return "failed"

        def register_recovery(self, job_id, generation, *, recovery_kind, reason_code, scope=None):
            self.dispatch.recovery_kind = recovery_kind
            self.recoveries.append((job_id, generation, recovery_kind, reason_code, scope))
            return True

        def record_terminal_failure(self, job_id, generation, *, error_code):
            self.terminal.append((job_id, generation, error_code))
            return True

    class _Ws:
        def __init__(self, job):
            self.job = job
            self.retry_calls = []

        def get_batch_job_for_processing(self, *, job_id):
            return self.job

        def list_record_result_case_refs(self, *, job_id):
            return ()

        def retry_batch_job(self, **kwargs):
            self.retry_calls.append(kwargs)
            return {"id": "mq-job-2", "status": "queued"}

    # 预算充足 -> 登记 unprocessed_records 并自动调度补跑。
    repo = _Repo(failure_count=0, failure_budget=2)
    ws = _Ws(_mq_job())
    outcome = WorkerRecovery(repository=repo, workspace=ws).recover_failed_job("mq-job-1")
    assert outcome == RecoveryOutcome.RETRY_SCHEDULED
    assert repo.recoveries[0][2] == "unprocessed_records"
    assert repo.recoveries[0][4]["preserved_count"] == 2
    assert repo.recoveries[0][4]["remaining_count"] == 3
    assert len(ws.retry_calls) == 1

    # 预算耗尽 -> 写终态 retry_budget_exhausted，不再调度补跑。
    exhausted_repo = _Repo(failure_count=2, failure_budget=2)
    exhausted_ws = _Ws(_mq_job())
    exhausted_outcome = WorkerRecovery(
        repository=exhausted_repo, workspace=exhausted_ws
    ).recover_failed_job("mq-job-1")
    assert exhausted_outcome == RecoveryOutcome.TERMINAL_FAILURE
    assert exhausted_repo.terminal == [("mq-job-1", 1, "retry_budget_exhausted")]
    assert exhausted_ws.retry_calls == []


def test_merge_unprocessed_record_retry_rejects_out_of_scope_and_preserved_overwrite() -> None:
    ref_a = _case_ref(1)
    ref_b = _case_ref(2)
    ref_c = _case_ref(3)
    preserved = [_canonical_item(ref_a, _RULE_IDS[0])]

    with pytest.raises(ValueError, match="unprocessed_record_retry_out_of_scope_item"):
        merge_unprocessed_record_retry_results(
            preserved_items=preserved,
            preserved_failures=[],
            retry_items=[_canonical_item(ref_a, _RULE_IDS[1])],
            retry_failures=[],
            preserved_record_refs=[ref_a],
            remaining_record_refs=[ref_b],
        )

    with pytest.raises(ValueError, match="unprocessed_record_retry_out_of_scope_failure"):
        merge_unprocessed_record_retry_results(
            preserved_items=preserved,
            preserved_failures=[],
            retry_items=[_canonical_item(ref_b, _RULE_IDS[0])],
            retry_failures=[{**ref_c, "rule_id": _RULE_IDS[0]}],
            preserved_record_refs=[ref_a],
            remaining_record_refs=[ref_b],
        )


@pytest.mark.asyncio
async def test_chained_zero_progress_crash_carries_forward_preserved_source_and_merges(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, engine, jobs, envelopes = resume_storage
    refs = [_case_ref(i) for i in range(1, 6)]
    job_1 = str(uuid.uuid4())
    fingerprints = _seed_material_snapshots(tmp_path, monkeypatch, job_id=job_1, refs=refs)

    evaluated_visits: list[str] = []
    fingerprints_seen: dict[str, str] = {}
    qc_service, runtime_filters = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs,
        evaluated_visits=evaluated_visits,
        fingerprints_seen=fingerprints_seen,
    )
    _insert_lx0609_job(
        engine,
        jobs,
        job_id=job_1,
        refs=refs,
        status="queued",
        extra_filters=runtime_filters,
    )
    claim_1 = service.mark_batch_job_running(job_id=job_1)
    assert isinstance(claim_1, str)
    items_1 = [
        _canonical_item(
            ref,
            rule_id,
            fingerprint=fingerprints[(ref["institute_id"], ref["patient_id"], ref["visit_id"])],
        )
        for ref in refs[:2]
        for rule_id in _RULE_IDS
    ]
    service.update_batch_job_progress(
        job_id=job_1,
        attempt_filters_json=claim_1,
        step_key="run",
        rule_index=2,
        rule_count=2,
        processed_records=2,
        total_records=5,
        items=items_1,
        failed_records=[],
    )
    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == job_1)
            .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
        )

    outcome_1 = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=lambda _jid: None,
    )
    assert len(outcome_1["resumed"]) == 1
    job_2 = outcome_1["resumed"][0]

    claim_2 = service.mark_batch_job_running(job_id=job_2)
    assert isinstance(claim_2, str)
    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == job_2)
            .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
        )

    outcome_2 = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=lambda _jid: None,
    )
    assert len(outcome_2["resumed"]) == 1
    job_3 = outcome_2["resumed"][0]
    row_3 = service.get_batch_job_for_processing(job_id=job_3)
    assert row_3 is not None
    scope_3 = row_3["filters"][UNPROCESSED_RECORD_RETRY_FILTER_KEY]
    assert scope_3["attempt"] == 2
    assert scope_3["source_job_id"] == job_1
    assert row_3["filters"]["retry_lineage"]["material_job_id"] == job_1
    assert row_3["filters"]["record_refs"] == refs[2:]

    async def _fake_qc_service():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        job_3,
        workspace=service,
        qc_service_provider=_fake_qc_service,
    )
    assert sorted(evaluated_visits) == ["syn-v03", "syn-v04", "syn-v05"]
    final_job = service.get_batch_job_for_processing(job_id=job_3)
    assert final_job["status"] == "completed"
    assert final_job["total_records"] == 5
    assert len(final_job["items"]) == 10
    with engine.connect() as conn:
        env_visits = sorted(
            row["visit_id"]
            for row in conn.execute(
                sa.select(envelopes.c.visit_id).where(envelopes.c.root_job_id == job_3)
            ).mappings()
        )
    assert env_visits == ["syn-v01", "syn-v02", "syn-v03", "syn-v04", "syn-v05"]


@pytest.mark.asyncio
async def test_partial_failed_case_preserves_valid_rule_items_and_failure_on_resume(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1：A 两条成功、B 一条成功加一条不可重试失败、C 未处理；续跑仅执行 C，新任务保留 5 有效加 1 失败且可回读 B。"""
    service, engine, jobs, envelopes = resume_storage
    refs = [_case_ref(1), _case_ref(2), _case_ref(3)]
    ref_a, ref_b, ref_c = refs
    job_id = str(uuid.uuid4())
    fingerprints = _seed_material_snapshots(tmp_path, monkeypatch, job_id=job_id, refs=refs)

    evaluated_visits: list[str] = []
    fingerprints_seen: dict[str, str] = {}
    qc_service, runtime_filters = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs,
        evaluated_visits=evaluated_visits,
        fingerprints_seen=fingerprints_seen,
    )
    _insert_lx0609_job(
        engine,
        jobs,
        job_id=job_id,
        refs=refs,
        status="queued",
        extra_filters=runtime_filters,
    )
    claim = service.mark_batch_job_running(job_id=job_id)
    assert isinstance(claim, str)

    fp_a = fingerprints[(ref_a["institute_id"], ref_a["patient_id"], ref_a["visit_id"])]
    fp_b = fingerprints[(ref_b["institute_id"], ref_b["patient_id"], ref_b["visit_id"])]
    items = [
        _canonical_item(ref_a, _RULE_IDS[0], fingerprint=fp_a),
        _canonical_item(ref_a, _RULE_IDS[1], fingerprint=fp_a),
        _canonical_item(ref_b, _RULE_IDS[0], fingerprint=fp_b),
    ]
    b_failure = {
        **ref_b,
        "record_id": ref_b["visit_id"],
        "record_key": CaseRef.from_mapping(ref_b).as_key(),
        "rule_id": _RULE_IDS[1],
        "reason_code": "privacy_guard_blocked",
        "error_phase": "result_status",
        "error": "模型请求未通过隐私保护检查。",
    }
    service.update_batch_job_progress(
        job_id=job_id,
        attempt_filters_json=claim,
        step_key="run",
        rule_index=2,
        rule_count=2,
        processed_records=2,
        total_records=3,
        items=items,
        failed_records=[b_failure],
    )
    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == job_id)
            .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
        )

    outcome = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=lambda _jid: None,
    )
    assert len(outcome["resumed"]) == 1
    retry_job_id = outcome["resumed"][0]
    retry_job = service.get_batch_job_for_processing(job_id=retry_job_id)
    assert retry_job is not None
    assert retry_job["filters"]["record_refs"] == [ref_c]

    async def _fake_qc_service():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        retry_job_id,
        workspace=service,
        qc_service_provider=_fake_qc_service,
    )

    assert evaluated_visits == ["syn-v03"]
    final_job = service.get_batch_job_for_processing(job_id=retry_job_id)
    assert final_job is not None
    assert final_job["status"] == "failed"
    assert len(final_job["items"]) == 5
    assert len(final_job["failed_records"]) == 1
    assert final_job["failed_records"][0]["visit_id"] == "syn-v02"
    assert final_job["failed_records"][0]["rule_id"] == _RULE_IDS[1]
    assert final_job["failed_records"][0]["reason_code"] == "privacy_guard_blocked"

    b_items = [item for item in final_job["items"] if item.get("visit_id") == "syn-v02"]
    assert len(b_items) == 1
    assert b_items[0]["rule_id"] == _RULE_IDS[0]
    assert b_items[0]["case_material_fingerprint"] == fp_b

    # 从新任务可以直接读回 B 的有效项与失败原因。
    b_latest = service.build_latest_single_record_result_dto(
        institute_id=ref_b["institute_id"],
        patient_id=ref_b["patient_id"],
        visit_id=ref_b["visit_id"],
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
    )
    assert b_latest["state"] == "ready"
    assert b_latest["data_origin"] == "saved_partial_task"
    assert b_latest["job_id"] == retry_job_id
    assert b_latest["execution_status"] == "partial_failed"
    assert b_latest["completed_rule_count"] == 1
    assert b_latest["failed_rule_ids"] == [_RULE_IDS[1]]
    assert len(b_latest["items"]) == 1
    assert b_latest["items"][0]["rule_id"] == _RULE_IDS[0]

    # A 和 C 均成功写入新任务的 Canonical Envelope。
    with engine.connect() as conn:
        env_visits = sorted(
            row["visit_id"]
            for row in conn.execute(
                sa.select(envelopes.c.visit_id).where(envelopes.c.root_job_id == retry_job_id)
            ).mappings()
        )
    assert env_visits == ["syn-v01", "syn-v03"]


@pytest.mark.asyncio
async def test_unprocessed_retry_fails_closed_when_remaining_case_snapshot_missing(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2：原任务从未为 C 建快照时，续跑必须明确返回 original_task_material_not_retained，且 CDM 读取次数为 0。"""
    from app.database import clinical_connection as material_clinical

    service, engine, jobs, _envelopes = resume_storage
    refs = [_case_ref(1), _case_ref(2), _case_ref(3)]
    job_id = str(uuid.uuid4())
    # 故意仅给 A、B 预建原任务快照，不为 C 建快照。
    fingerprints = _seed_material_snapshots(tmp_path, monkeypatch, job_id=job_id, refs=refs[:2])

    evaluated_visits: list[str] = []
    fingerprints_seen: dict[str, str] = {}
    qc_service, runtime_filters = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs,
        evaluated_visits=evaluated_visits,
        fingerprints_seen=fingerprints_seen,
    )
    cdm_read_calls = 0

    def _forbid_cdm(*_args, **_kwargs):
        nonlocal cdm_read_calls
        cdm_read_calls += 1
        raise AssertionError("缺失原快照的续跑绝不允许读取实时 CDM")

    monkeypatch.setattr(case_material_capture, "capture", _forbid_cdm)
    monkeypatch.setattr(case_material_capture, "_capture_source", _forbid_cdm)
    monkeypatch.setattr(material_clinical, "submit_capture", _forbid_cdm)

    _insert_lx0609_job(
        engine,
        jobs,
        job_id=job_id,
        refs=refs,
        status="queued",
        extra_filters=runtime_filters,
    )
    claim = service.mark_batch_job_running(job_id=job_id)
    assert isinstance(claim, str)
    items = [
        _canonical_item(
            ref,
            rule_id,
            fingerprint=fingerprints[(ref["institute_id"], ref["patient_id"], ref["visit_id"])],
        )
        for ref in refs[:2]
        for rule_id in _RULE_IDS
    ]
    service.update_batch_job_progress(
        job_id=job_id,
        attempt_filters_json=claim,
        step_key="run",
        rule_index=2,
        rule_count=2,
        processed_records=2,
        total_records=3,
        items=items,
        failed_records=[],
    )
    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == job_id)
            .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
        )

    outcome = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=lambda _jid: None,
    )
    assert len(outcome["resumed"]) == 1
    retry_job_id = outcome["resumed"][0]

    async def _fake_qc_service():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        retry_job_id,
        workspace=service,
        qc_service_provider=_fake_qc_service,
    )

    assert cdm_read_calls == 0
    assert evaluated_visits == []
    final_job = service.get_batch_job_for_processing(job_id=retry_job_id)
    assert final_job is not None
    assert final_job["status"] == "failed"
    assert final_job["summary"]["material_failure"]["code"] == "original_task_material_not_retained"
    assert len(final_job["items"]) == 4
    assert any(
        row.get("visit_id") == "syn-v03"
        and row.get("reason_code") == "original_task_material_not_retained"
        for row in final_job["failed_records"]
    )


@pytest.mark.asyncio
async def test_mq_worker_recovery_mixed_failed_and_unprocessed_includes_c_and_respects_b_policy(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2：MQ WorkerRecovery 遇到明确失败项 B 与未处理病例 C 并存时，将 C 纳入恢复且 B 遵守各自重试策略。"""
    service, engine, jobs, envelopes = resume_storage
    dispatch_repo = service._qc_dispatch

    def _seed_failed_mq_dispatch(job_id: str, failure_budget: int = 3) -> None:
        with workspace._session() as session:
            dispatch_repo.add_dispatch(session, job_id=job_id, mode="rabbitmq", enqueue_leaf=False)
            session.execute(
                sa.update(dispatch_repo.dispatch_table)
                .where(dispatch_repo.dispatch_table.c.job_id == job_id)
                .values(status="failed", failure_count=1, failure_budget=failure_budget)
            )
            session.commit()

    def _successor_id(source_job_id: str) -> str:
        rec = dispatch_repo.get_dispatch(source_job_id)
        assert rec is not None and rec.recovery_scope_json
        return json.loads(rec.recovery_scope_json)["retry_job_id"]

    # 子场景 1：B 为不可重试失败（privacy_guard_blocked），C 未处理 -> 仅恢复 C，B 不被重跑且保留有效项。
    refs_1 = [_case_ref(1), _case_ref(2), _case_ref(3)]
    ref_a1, ref_b1, ref_c1 = refs_1
    job_1 = str(uuid.uuid4())
    fps_1 = _seed_material_snapshots(tmp_path / "m1", monkeypatch, job_id=job_1, refs=refs_1)
    eval_visits_1: list[str] = []
    eval_calls_1: list[tuple[str, tuple[str, ...]]] = []
    qc_service_1, runtime_filters_1 = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs_1,
        evaluated_visits=eval_visits_1,
        fingerprints_seen={},
        evaluated_calls=eval_calls_1,
    )
    _insert_lx0609_job(
        engine,
        jobs,
        job_id=job_1,
        refs=refs_1,
        status="failed",
        extra_filters={**runtime_filters_1, "qc_dispatch": {"schema_version": 1, "mode": "rabbitmq"}},
        items=[
            _canonical_item(ref_a1, _RULE_IDS[0], fingerprint=fps_1[(ref_a1["institute_id"], ref_a1["patient_id"], ref_a1["visit_id"])]),
            _canonical_item(ref_a1, _RULE_IDS[1], fingerprint=fps_1[(ref_a1["institute_id"], ref_a1["patient_id"], ref_a1["visit_id"])]),
            _canonical_item(ref_b1, _RULE_IDS[0], fingerprint=fps_1[(ref_b1["institute_id"], ref_b1["patient_id"], ref_b1["visit_id"])]),
        ],
        failed_records=[
            {
                **ref_b1,
                "record_id": ref_b1["visit_id"],
                "record_key": CaseRef.from_mapping(ref_b1).as_key(),
                "rule_id": _RULE_IDS[1],
                "reason_code": "privacy_guard_blocked",
                "error_phase": "result_status",
            }
        ],
        summary={"execution_status": "partial_failed", "stale_attempt": True},
    )
    _seed_failed_mq_dispatch(job_1)

    outcome_1 = WorkerRecovery(repository=dispatch_repo, workspace=service).recover_failed_job(job_1)
    assert outcome_1 == RecoveryOutcome.RETRY_SCHEDULED
    rec_1 = dispatch_repo.get_dispatch(job_1)
    assert rec_1 is not None
    assert rec_1.recovery_kind == "unprocessed_records"
    retry_1_id = _successor_id(job_1)
    retry_1 = service.get_batch_job_for_processing(job_id=retry_1_id)
    assert retry_1 is not None
    assert retry_1["filters"]["record_refs"] == [ref_c1]

    # 子场景 2：B 为可重试失败（model_timeout），C 未处理 -> 恢复计划同时纳入 C（全规则）与 B（仅失败规则 R2），A 与 B.R1 均 0 调用。
    refs_2 = [_case_ref(11), _case_ref(12), _case_ref(13)]
    ref_a2, ref_b2, ref_c2 = refs_2
    job_2 = str(uuid.uuid4())
    fps_2 = _seed_material_snapshots(tmp_path / "m2", monkeypatch, job_id=job_2, refs=refs_2)
    eval_visits_2: list[str] = []
    eval_calls_2: list[tuple[str, tuple[str, ...]]] = []
    qc_service_2, runtime_filters_2 = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs_2,
        evaluated_visits=eval_visits_2,
        fingerprints_seen={},
        evaluated_calls=eval_calls_2,
    )
    _insert_lx0609_job(
        engine,
        jobs,
        job_id=job_2,
        refs=refs_2,
        status="failed",
        extra_filters={**runtime_filters_2, "qc_dispatch": {"schema_version": 1, "mode": "rabbitmq"}},
        items=[
            _canonical_item(ref_a2, _RULE_IDS[0], fingerprint=fps_2[(ref_a2["institute_id"], ref_a2["patient_id"], ref_a2["visit_id"])]),
            _canonical_item(ref_a2, _RULE_IDS[1], fingerprint=fps_2[(ref_a2["institute_id"], ref_a2["patient_id"], ref_a2["visit_id"])]),
            _canonical_item(ref_b2, _RULE_IDS[0], fingerprint=fps_2[(ref_b2["institute_id"], ref_b2["patient_id"], ref_b2["visit_id"])]),
        ],
        failed_records=[
            {
                **ref_b2,
                "record_id": ref_b2["visit_id"],
                "record_key": CaseRef.from_mapping(ref_b2).as_key(),
                "rule_id": _RULE_IDS[1],
                "reason_code": "model_timeout",
                "error_phase": "result_status",
                "retryable": True,
            }
        ],
        summary={"execution_status": "partial_failed", "stale_attempt": True},
    )
    _seed_failed_mq_dispatch(job_2)

    outcome_2 = WorkerRecovery(repository=dispatch_repo, workspace=service).recover_failed_job(job_2)
    assert outcome_2 == RecoveryOutcome.RETRY_SCHEDULED
    rec_2 = dispatch_repo.get_dispatch(job_2)
    assert rec_2 is not None
    assert rec_2.recovery_kind == "unprocessed_records"

    retry_2_id = _successor_id(job_2)
    retry_2 = service.get_batch_job_for_processing(job_id=retry_2_id)
    assert retry_2 is not None
    assert retry_2["filters"]["record_refs"] == [ref_b2, ref_c2]
    assert retry_2["filters"][UNPROCESSED_RECORD_RETRY_FILTER_KEY]["record_rule_map"] == {
        CaseRef.from_mapping(ref_b2).as_key(): [_RULE_IDS[1]],
        CaseRef.from_mapping(ref_c2).as_key(): list(_RULE_IDS),
    }
    assert "record_rule_map" not in retry_2["filters"]

    async def _fake_qc_service_2():
        return qc_service_2

    await batch_worker.run_sichuan_workspace_batch_job(
        retry_2_id,
        workspace=service,
        qc_service_provider=_fake_qc_service_2,
    )

    assert dict(eval_calls_2) == {
        "syn-v12": (_RULE_IDS[1],),
        "syn-v13": _RULE_IDS,
    }
    final_2 = service.get_batch_job_for_processing(job_id=retry_2_id)
    assert final_2["status"] == "completed"
    assert final_2["total_records"] == 3
    assert len(final_2["items"]) == 6
    assert final_2["failed_records"] == []
    with engine.connect() as conn:
        env_visits_2 = sorted(
            row["visit_id"]
            for row in conn.execute(
                sa.select(envelopes.c.visit_id).where(envelopes.c.root_job_id == retry_2_id)
            ).mappings()
        )
    assert env_visits_2 == ["syn-v11", "syn-v12", "syn-v13"]
    for ref in refs_2:
        latest = service.build_latest_single_record_result_dto(
            institute_id=ref["institute_id"],
            patient_id=ref["patient_id"],
            visit_id=ref["visit_id"],
            rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
            rule_set_version=workspace.RULE_SET_VERSION,
        )
        assert latest["state"] == "ready"
        assert latest["job_id"] == retry_2_id
        assert len(latest["items"]) == 2


@pytest.mark.asyncio
async def test_f4_material_failure_on_c_keeps_a_and_b_readable_for_doctor_and_separates_execution_scope(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4 验收：C 取材失败时执行范围仍严格为 [C]，可查询结果范围为 [A, B, C]，医生端能完整读回 A、B 及 C 失败原因。"""
    from app.database import clinical_connection as material_clinical

    service, engine, jobs, _envelopes = resume_storage
    refs = [_case_ref(1), _case_ref(2), _case_ref(3)]
    ref_a, ref_b, ref_c = refs
    origin_job_id = str(uuid.uuid4())
    fingerprints = _seed_material_snapshots(tmp_path, monkeypatch, job_id=origin_job_id, refs=[ref_a, ref_b])
    fp_a = fingerprints[(ref_a["institute_id"], ref_a["patient_id"], ref_a["visit_id"])]
    fp_b = fingerprints[(ref_b["institute_id"], ref_b["patient_id"], ref_b["visit_id"])]

    evaluated_visits: list[str] = []
    qc_service, runtime_filters = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs,
        evaluated_visits=evaluated_visits,
        fingerprints_seen={},
    )
    cdm_read_calls = 0

    def _forbid_cdm(*_args, **_kwargs):
        nonlocal cdm_read_calls
        cdm_read_calls += 1
        raise AssertionError("无法证明从未取材时绝不允许读取实时 CDM")

    monkeypatch.setattr(case_material_capture, "capture", _forbid_cdm)
    monkeypatch.setattr(case_material_capture, "_capture_source", _forbid_cdm)
    monkeypatch.setattr(material_clinical, "submit_capture", _forbid_cdm)

    _insert_lx0609_job(
        engine,
        jobs,
        job_id=origin_job_id,
        refs=refs,
        status="queued",
        extra_filters=runtime_filters,
    )
    claim = service.mark_batch_job_running(job_id=origin_job_id)
    assert isinstance(claim, str)
    items = [
        _canonical_item(ref_a, _RULE_IDS[0], fingerprint=fp_a),
        _canonical_item(ref_a, _RULE_IDS[1], fingerprint=fp_a),
        _canonical_item(ref_b, _RULE_IDS[0], fingerprint=fp_b),
    ]
    b_failure = {
        **ref_b,
        "record_id": ref_b["visit_id"],
        "record_key": CaseRef.from_mapping(ref_b).as_key(),
        "rule_id": _RULE_IDS[1],
        "reason_code": "privacy_guard_blocked",
        "error_phase": "result_status",
        "error": "模型请求未通过隐私保护检查。",
    }
    service.update_batch_job_progress(
        job_id=origin_job_id,
        attempt_filters_json=claim,
        step_key="run",
        rule_index=2,
        rule_count=2,
        processed_records=2,
        total_records=3,
        items=items,
        failed_records=[b_failure],
    )
    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == origin_job_id)
            .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
        )

    outcome = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=lambda _jid: None,
    )
    assert len(outcome["resumed"]) == 1
    retry_job_id = outcome["resumed"][0]

    async def _fake_qc_service():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        retry_job_id,
        workspace=service,
        qc_service_provider=_fake_qc_service,
    )

    assert cdm_read_calls == 0
    assert evaluated_visits == []
    final_job = service.get_batch_job_for_processing(job_id=retry_job_id)
    assert final_job is not None
    assert final_job["status"] == "failed"
    # 执行范围与可查询结果范围严格分离，绝不扩大执行范围。
    assert final_job["record_ids"] == ["syn-v03"]
    assert final_job["filters"]["record_refs"] == [ref_c]
    assert final_job["filters"]["result_record_refs"] == refs
    assert final_job["total_records"] == 3
    assert final_job["summary"]["execution_record_count"] == 1
    assert final_job["summary"]["result_record_count"] == 3
    assert isinstance(final_job["summary"].get("rule_results"), list)

    # 医生端单病历最新结果：A 两项可读，B 有效项与失败原因可读，C 单独报取材失败。
    a_latest = service.build_latest_single_record_result_dto(
        institute_id=ref_a["institute_id"],
        patient_id=ref_a["patient_id"],
        visit_id=ref_a["visit_id"],
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
    )
    assert a_latest["state"] == "ready"
    assert a_latest["job_id"] == retry_job_id
    assert len(a_latest["items"]) == 2
    assert {item["rule_id"] for item in a_latest["items"]} == set(_RULE_IDS)

    b_latest = service.build_latest_single_record_result_dto(
        institute_id=ref_b["institute_id"],
        patient_id=ref_b["patient_id"],
        visit_id=ref_b["visit_id"],
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
    )
    assert b_latest["state"] == "ready"
    assert b_latest["data_origin"] == "saved_partial_task"
    assert b_latest["job_id"] == retry_job_id
    assert b_latest["execution_status"] == "partial_failed"
    assert b_latest["completed_rule_count"] == 1
    assert b_latest["failed_rule_ids"] == [_RULE_IDS[1]]
    assert len(b_latest["items"]) == 1
    assert b_latest["items"][0]["rule_id"] == _RULE_IDS[0]

    c_latest = service.build_latest_single_record_result_dto(
        institute_id=ref_c["institute_id"],
        patient_id=ref_c["patient_id"],
        visit_id=ref_c["visit_id"],
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
    )
    assert c_latest["state"] == "technical_error"
    assert c_latest["failure_stage"] == "material_capture"
    assert c_latest["reason_code"] == "original_task_material_not_retained"
    assert c_latest["job_id"] == retry_job_id

    # 批量摘要读模型同样可见 A、B、C。
    summaries = service.build_luxian_0609_completed_record_result_summaries(
        record_refs=refs,
        include_latest_partial=True,
    )
    assert summaries[tuple(CaseRef.from_mapping(ref_a))]["status"] == "ready"
    assert summaries[tuple(CaseRef.from_mapping(ref_b))]["status"] == "ready"
    assert summaries[tuple(CaseRef.from_mapping(ref_b))]["execution_status"] == "partial_failed"
    assert summaries[tuple(CaseRef.from_mapping(ref_c))]["status"] == "technical_error"


@pytest.mark.asyncio
async def test_f1_never_started_case_captures_first_time_under_resume_job_and_reuses_on_second_crash(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1 验收：有可靠追踪证明未开始取材的 C1/C2 允许在续跑任务首次取材并记录溯源；二次中断后复用 C1 且首次取材 C2。"""
    service, engine, jobs, envelopes = resume_storage
    refs = [_case_ref(1), _case_ref(2), _case_ref(3), _case_ref(4)]
    ref_a, ref_b, ref_c1, ref_c2 = refs
    origin_job_id = str(uuid.uuid4())
    # 原任务仅给 A、B 建了快照并开启追踪，C1、C2 从未开始取材。
    fingerprints = _seed_material_snapshots(tmp_path, monkeypatch, job_id=origin_job_id, refs=[ref_a, ref_b])
    materials.mark_capture_tracking_enabled(origin_job_id)
    materials.mark_capture_started(origin_job_id, (ref_a["institute_id"], ref_a["patient_id"], ref_a["visit_id"]))
    materials.mark_capture_started(origin_job_id, (ref_b["institute_id"], ref_b["patient_id"], ref_b["visit_id"]))

    captured_identities: list[tuple[str, str, str]] = []

    def _fake_capture(*, identity, cancellation_check=None):
        from app.services.sample_programmatic_evidence import programmatic_source_tables

        captured_identities.append(tuple(identity))
        empty_programmatic = {
            table: {"rows": []}
            for table in (*programmatic_source_tables(), "inpat_registration")
        }
        return {
            "protocol": materials.PROTOCOL,
            "identity": list(identity),
            "binding": materials.source_binding(identity),
            "schema": "cdm",
            "tables": {},
            "columns": {},
            "queries": {},
            "programmatic_sources": empty_programmatic,
            "domain_names": [],
            "read_contract": {},
            "captured_in_resume_for": identity[2],
        }

    evaluated_visits: list[str] = []
    fingerprints_seen: dict[str, str] = {}
    qc_service, runtime_filters = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs,
        evaluated_visits=evaluated_visits,
        fingerprints_seen=fingerprints_seen,
    )
    monkeypatch.setattr(case_material_capture, "capture", _fake_capture)

    async def _obtain_via_local_capture(job_id, identity, *, retry=False, cancellation_check=None):
        return case_material_capture.obtain(
            job_id, identity, retry=retry, cancellation_check=cancellation_check
        )

    monkeypatch.setattr(case_material_capture, "obtain_for_batch", _obtain_via_local_capture)

    _insert_lx0609_job(
        engine,
        jobs,
        job_id=origin_job_id,
        refs=refs,
        status="queued",
        extra_filters=runtime_filters,
    )
    claim_origin = service.mark_batch_job_running(job_id=origin_job_id)
    assert isinstance(claim_origin, str)
    fp_a = fingerprints[(ref_a["institute_id"], ref_a["patient_id"], ref_a["visit_id"])]
    fp_b = fingerprints[(ref_b["institute_id"], ref_b["patient_id"], ref_b["visit_id"])]
    origin_items = [
        _canonical_item(ref_a, _RULE_IDS[0], fingerprint=fp_a),
        _canonical_item(ref_a, _RULE_IDS[1], fingerprint=fp_a),
        _canonical_item(ref_b, _RULE_IDS[0], fingerprint=fp_b),
    ]
    b_failure = {
        **ref_b,
        "record_id": ref_b["visit_id"],
        "record_key": CaseRef.from_mapping(ref_b).as_key(),
        "rule_id": _RULE_IDS[1],
        "reason_code": "privacy_guard_blocked",
        "error_phase": "result_status",
        "error": "模型请求未通过隐私保护检查。",
    }
    service.update_batch_job_progress(
        job_id=origin_job_id,
        attempt_filters_json=claim_origin,
        step_key="run",
        rule_index=2,
        rule_count=2,
        processed_records=2,
        total_records=4,
        items=origin_items,
        failed_records=[b_failure],
    )
    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == origin_job_id)
            .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
        )

    # 第一次恢复：创建续跑任务 1，执行范围严格为 [C1, C2]。
    outcome_1 = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=lambda _jid: None,
    )
    assert len(outcome_1["resumed"]) == 1
    resume_1_id = outcome_1["resumed"][0]

    # 模拟续跑任务 1 首次取材并完成 C1，尚未开始 C2 即再次中断。
    claim_r1 = service.mark_batch_job_running(job_id=resume_1_id)
    assert isinstance(claim_r1, str)
    c1_identity = (ref_c1["institute_id"], ref_c1["patient_id"], ref_c1["visit_id"])
    materials.mark_capture_tracking_enabled(resume_1_id)
    materials.mark_capture_started(resume_1_id, c1_identity)
    c1_frozen = case_material_capture.obtain(resume_1_id, c1_identity, retry=False)
    fp_c1 = c1_frozen["fingerprint"]
    assert materials.load(origin_job_id, c1_identity) is None  # 绝不污染原任务快照目录
    assert materials.load(resume_1_id, c1_identity) is not None

    service.update_batch_job_progress(
        job_id=resume_1_id,
        attempt_filters_json=claim_r1,
        step_key="run",
        rule_index=2,
        rule_count=2,
        processed_records=3,
        total_records=4,
        items=[
            *origin_items,
            _canonical_item(ref_c1, _RULE_IDS[0], fingerprint=fp_c1),
            _canonical_item(ref_c1, _RULE_IDS[1], fingerprint=fp_c1),
        ],
        failed_records=[b_failure],
    )
    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == resume_1_id)
            .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
        )

    # 第二次恢复：仅剩 C2 未处理，C1 与 A、B 全部保留；C2 首次取材落盘在续跑任务 2 名下。
    outcome_2 = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=lambda _jid: None,
    )
    assert len(outcome_2["resumed"]) == 1
    resume_2_id = outcome_2["resumed"][0]
    resume_2_job = service.get_batch_job_for_processing(job_id=resume_2_id)
    assert resume_2_job is not None
    assert resume_2_job["filters"]["record_refs"] == [ref_c2]
    assert resume_2_job["filters"][UNPROCESSED_RECORD_RETRY_FILTER_KEY]["material_capture_job_ids"] == [resume_1_id]

    async def _fake_qc_service():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        resume_2_id,
        workspace=service,
        qc_service_provider=_fake_qc_service,
    )

    c2_identity = (ref_c2["institute_id"], ref_c2["patient_id"], ref_c2["visit_id"])
    assert evaluated_visits == ["syn-v04"]
    assert captured_identities == [c1_identity, c2_identity]
    assert materials.load(origin_job_id, c2_identity) is None  # 原任务快照目录保持干净
    assert materials.load(resume_2_id, c2_identity) is not None

    final_job = service.get_batch_job_for_processing(job_id=resume_2_id)
    assert final_job is not None
    assert final_job["status"] == "failed"  # B 仍保留不可重试失败
    assert len(final_job["items"]) == 7
    assert len(final_job["failed_records"]) == 1
    provenance = final_job["summary"]["material_provenance"][CaseRef.from_mapping(ref_c2).as_key()]
    assert provenance["material_capture_mode"] == "resume_first_capture"
    assert provenance["material_origin_job_id"] == resume_2_id
    assert provenance["origin_batch_job_id"] == origin_job_id
    assert provenance["material_captured_at"]
    assert provenance["material_fingerprint"] == fingerprints_seen["syn-v04"]

    # 医生端 4 例全部可读：A、C1、C2 为完整交付，B 为部分失败且保留有效项和失败原因。
    for ref in (ref_a, ref_c1, ref_c2):
        latest = service.build_latest_single_record_result_dto(
            institute_id=ref["institute_id"],
            patient_id=ref["patient_id"],
            visit_id=ref["visit_id"],
            rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
            rule_set_version=workspace.RULE_SET_VERSION,
        )
        assert latest["state"] == "ready"
        assert latest["job_id"] == resume_2_id
        assert len(latest["items"]) == 2
    b_latest = service.build_latest_single_record_result_dto(
        institute_id=ref_b["institute_id"],
        patient_id=ref_b["patient_id"],
        visit_id=ref_b["visit_id"],
        rule_set_key=workspace.LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=workspace.RULE_SET_VERSION,
    )
    assert b_latest["state"] == "ready"
    assert b_latest["job_id"] == resume_2_id
    assert b_latest["execution_status"] == "partial_failed"
    assert b_latest["completed_rule_count"] == 1
    assert b_latest["failed_rule_ids"] == [_RULE_IDS[1]]


@pytest.mark.asyncio
async def test_f1_capture_started_but_missing_snapshot_fails_closed_with_zero_cdm(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1 边界验收：原任务已开启追踪且 C 已标记开始取材但快照丢失，绝不能误判为从未开始，必须 fail-closed 且 0 次读 CDM。"""
    from app.database import clinical_connection as material_clinical

    service, engine, jobs, _envelopes = resume_storage
    refs = [_case_ref(1), _case_ref(2), _case_ref(3)]
    ref_a, ref_b, ref_c = refs
    origin_job_id = str(uuid.uuid4())
    fingerprints = _seed_material_snapshots(tmp_path, monkeypatch, job_id=origin_job_id, refs=[ref_a, ref_b])
    materials.mark_capture_tracking_enabled(origin_job_id)
    # 故意标记 C 已开始取材，但没有落盘快照（模拟取材后快照丢失/损坏）。
    materials.mark_capture_started(origin_job_id, (ref_c["institute_id"], ref_c["patient_id"], ref_c["visit_id"]))

    evaluated_visits: list[str] = []
    qc_service, runtime_filters = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=refs,
        evaluated_visits=evaluated_visits,
        fingerprints_seen={},
    )
    cdm_read_calls = 0

    def _forbid_cdm(*_args, **_kwargs):
        nonlocal cdm_read_calls
        cdm_read_calls += 1
        raise AssertionError("已开始取材但快照丢失绝不允许重读实时 CDM")

    monkeypatch.setattr(case_material_capture, "capture", _forbid_cdm)
    monkeypatch.setattr(case_material_capture, "_capture_source", _forbid_cdm)
    monkeypatch.setattr(material_clinical, "submit_capture", _forbid_cdm)

    _insert_lx0609_job(engine, jobs, job_id=origin_job_id, refs=refs, status="queued", extra_filters=runtime_filters)
    claim = service.mark_batch_job_running(job_id=origin_job_id)
    assert isinstance(claim, str)
    items = [
        _canonical_item(ref, rule_id, fingerprint=fingerprints[(ref["institute_id"], ref["patient_id"], ref["visit_id"])])
        for ref in (ref_a, ref_b)
        for rule_id in _RULE_IDS
    ]
    service.update_batch_job_progress(
        job_id=origin_job_id,
        attempt_filters_json=claim,
        step_key="run",
        rule_index=2,
        rule_count=2,
        processed_records=2,
        total_records=3,
        items=items,
        failed_records=[],
    )
    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == origin_job_id)
            .values(updated_at=datetime.utcnow() - timedelta(minutes=10))
        )

    outcome = qc_sichuan.recover_stale_legacy_luxian_0609_jobs(
        service,
        stale_before=datetime.utcnow() - timedelta(minutes=3),
        submit_job=lambda _jid: None,
    )
    assert len(outcome["resumed"]) == 1
    retry_job_id = outcome["resumed"][0]

    async def _fake_qc_service():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        retry_job_id,
        workspace=service,
        qc_service_provider=_fake_qc_service,
    )

    assert cdm_read_calls == 0
    assert evaluated_visits == []
    final_job = service.get_batch_job_for_processing(job_id=retry_job_id)
    assert final_job is not None
    assert final_job["status"] == "failed"
    assert final_job["summary"]["material_failure"]["code"] == "original_task_material_not_retained"


@pytest.mark.asyncio
async def test_f2_legacy_failed_rule_retry_without_retry_lineage_fails_closed_on_missing_snapshot(
    resume_storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2 回归验收：旧式同任务 failed_rule_retry（无 retry_lineage）缺快照时必须 fail-closed，绝不改读实时 CDM。"""
    from app.database import clinical_connection as material_clinical
    from app.services.qc_workspace.failed_rule_retry import (
        FAILED_RULE_RETRY_FILTER_KEY,
        FAILED_RULE_RETRY_SCHEMA_VERSION,
    )

    service, engine, jobs, _envelopes = resume_storage
    ref_a = _case_ref(1)
    legacy_job_id = str(uuid.uuid4())
    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path / "empty-materials"))

    evaluated_visits: list[str] = []
    qc_service, runtime_filters = _build_synthetic_qc_service(
        monkeypatch,
        service=service,
        refs=[ref_a],
        evaluated_visits=evaluated_visits,
        fingerprints_seen={},
    )
    cdm_read_calls = 0

    def _forbid_cdm(*_args, **_kwargs):
        nonlocal cdm_read_calls
        cdm_read_calls += 1
        raise AssertionError("旧式失败规则重试缺快照绝不允许读取实时 CDM")

    monkeypatch.setattr(case_material_capture, "capture", _forbid_cdm)
    monkeypatch.setattr(case_material_capture, "_capture_source", _forbid_cdm)
    monkeypatch.setattr(material_clinical, "submit_capture", _forbid_cdm)

    legacy_filters = {
        **runtime_filters,
        FAILED_RULE_RETRY_FILTER_KEY: {
            "schema_version": FAILED_RULE_RETRY_SCHEMA_VERSION,
            "attempt": 1,
            "max_attempts": 2,
            "record_refs": [ref_a],
            "rule_ids": [_RULE_IDS[1]],
            "record_rule_map": {CaseRef.from_mapping(ref_a).as_key(): [_RULE_IDS[1]]},
        },
    }
    _insert_lx0609_job(
        engine,
        jobs,
        job_id=legacy_job_id,
        refs=[ref_a],
        status="queued",
        extra_filters=legacy_filters,
    )

    async def _fake_qc_service():
        return qc_service

    await batch_worker.run_sichuan_workspace_batch_job(
        legacy_job_id,
        workspace=service,
        qc_service_provider=_fake_qc_service,
    )

    assert cdm_read_calls == 0
    assert evaluated_visits == []
    final_job = service.get_batch_job_for_processing(job_id=legacy_job_id)
    assert final_job is not None
    assert final_job["status"] == "failed"
    assert final_job["summary"]["material_failure"]["code"] == "original_task_material_not_retained"
