"""正式 0609 独立重试身份与迟到执行尝试隔离回归。"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from app.database import connection as database_connection
from app.database.models.v36_reports import SysUser

from app.routers import qc_sichuan
from app.core.settings import Settings
from app.services.luxian_0609.rule_decision_settings import (
    LX0609_TASK_SETTINGS_FILTER_KEY,
    LX0609_TASK_RUNTIME_FILTER_KEY,
    capture_luxian_0609_task_settings,
    capture_luxian_0609_task_runtime,
    resolve_mainline_rule_decision_settings,
)
from app.services import custom_qc_workspace_service as workspace_module
from app.services.custom_qc_workspace_service import CustomQCWorkspaceService
from app.services import sichuan_workspace_batch_worker as batch_worker
from app.services.detached_task_runner import submit_detached_task
from app.services.luxian_0609.basic_timeliness_customer_projection import (
    safe_basic_timeliness_customer_display_facts,
)
from app.services.qc_workspace.canonical_result_store import CanonicalResultStore
from tests.unit.test_qc_sichuan_batch_throughput import _ServiceStub, _WorkspaceStub


RECORD_REFS = [{"institute_id": "inst-1", "patient_id": "patient-1", "visit_id": "visit-1"}]
MQ_JOB_ID = "11111111-1111-4111-8111-111111111111"


pytestmark = pytest.mark.usefixtures("workspace_tables_without_database")


@pytest.fixture
def storage(monkeypatch):
    engine = sa.create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(workspace_module, "engine", engine)
    monkeypatch.setattr(workspace_module, "_draft_schema", lambda: None)
    monkeypatch.setattr(workspace_module, "_sync_batch_job_parent_columns", lambda **_: None)
    service = CustomQCWorkspaceService()
    metadata = sa.MetaData()
    table = service._batch_job_table.to_metadata(metadata, schema=None)
    metadata.create_all(engine)
    envelope_table = service._record_result_envelope_table.to_metadata(sa.MetaData(), schema=None)
    envelope_table.create(bind=engine)
    SysUser.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database_connection, "SessionLocal", factory)
    with factory.begin() as session:
        session.add(SysUser(id="tester", username="tester", display_name="合成审计账号",
                            role="qc_manager", institute_id="inst-1", is_active=True))
    service._batch_job_table = table
    service._record_result_envelope_table = envelope_table
    monkeypatch.setattr(workspace_module, "_session", factory)
    with engine.begin() as connection:
        connection.execute(table.insert().values(
            id="attempt-job", draft_id="sichuan-rule-library", created_by="tester",
            status="queued", rule_code="LX0609", rule_name="隔离审计", scope="final",
            total_records=1, created_at=datetime(2026, 9, 24),
            updated_at=datetime(2026, 9, 24),
            filters_json=json.dumps({
                "rule_set_key": "luxian_0609_qc_v1", "record_refs": RECORD_REFS,
                "rule_ids": ["LX0609-01-01-01"],
            }),
        ))
    yield service, engine, table
    engine.dispose()


def _finish_precise_retryable_failure(service, *, job_id="attempt-job"):
    """通过真实完成入口产生精确失败范围，保留来源任务及新尝试的 CAS 验证。"""
    job = service.get_batch_job_for_processing(job_id=job_id)
    assert job is not None
    attempt = (
        service.mark_batch_job_running(job_id=job_id)
        if job["status"] == "queued" else job["_claim_filters_json"]
    )
    assert isinstance(attempt, str)
    assert service.complete_batch_job(
        job_id=job_id, attempt_filters_json=attempt,
        summary={"execution_status": "failed", "total_records": 1,
                 "completed_rule_count": 0, "failed_rule_count": 1},
        items=[], failed_records=[{
            "institute_id": "inst-1", "patient_id": "patient-1", "visit_id": "visit-1",
            "rule_id": "LX0609-01-01-01", "error_phase": "result_status",
            "reason_code": "model_timeout",
        }], persist_record_envelopes=False,
    ) is True


def _saved_rows(engine, table):
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(
            sa.select(table).order_by(table.c.id)
        ).mappings()]


def _stale_failed_completion(service: CustomQCWorkspaceService, attempt: str, *, job_id="attempt-job") -> bool | None:
    return service.complete_batch_job(
        job_id=job_id,
        attempt_filters_json=attempt,
        summary={
            "execution_status": "failed", "total_records": 1,
            "completed_rule_count": 0, "failed_rule_count": 1,
        },
        items=[],
        failed_records=[{
            "institute_id": "I", "patient_id": "P", "visit_id": "V",
            "rule_id": "LX0609-01-01-01", "error_phase": "execution",
        }],
    )


def _status(engine, table, job_id="attempt-job") -> str:
    with engine.connect() as connection:
        return connection.execute(sa.select(table.c.status).where(table.c.id == job_id)).scalar_one()


def test_restart_scan_selects_only_queued_luxian_leaves(storage):
    service, engine, table = storage
    rows = [
        ("paused-parent", "queued", "parent", "luxian_0609_qc_v1"),
        ("other-ruleset", "queued", "leaf", "luxian_0916_qc_v1"),
        ("already-running", "running", "leaf", "luxian_0609_qc_v1"),
        ("another-leaf", "queued", "leaf", "luxian_0609_qc_v1"),
    ]
    with engine.begin() as connection:
        for job_id, status, job_kind, rule_set_key in rows:
            connection.execute(table.insert().values(
                id=job_id, draft_id="synthetic-draft", created_by="tester",
                status=status, job_kind=job_kind, rule_code="LX0609",
                rule_name="重启扫描测试", scope="final", total_records=1,
                created_at=datetime(2026, 9, 25), updated_at=datetime(2026, 9, 25),
                filters_json=json.dumps({"rule_set_key": rule_set_key}),
            ))
    assert service.list_queued_luxian_0609_batch_job_ids() == (
        "attempt-job", "another-leaf",
    )


def test_stale_leased_attempt_fails_and_cannot_submit_late_result(storage):
    service, engine, table = storage
    attempt = service.mark_batch_job_running(job_id="attempt-job")
    assert isinstance(attempt, str)
    assert json.loads(attempt)["_lx0609_lease_v1"] == 1

    with engine.begin() as connection:
        connection.execute(
            table.update().where(table.c.id == "attempt-job").values(
                updated_at=datetime.utcnow() - timedelta(hours=1),
                summary_json=json.dumps({
                    "luxian_0609_usage_observation_complete": True,
                    "luxian_0609_usage_unknown_executor_keys": [],
                    "total_tokens": 12,
                }),
            )
        )

    assert service.fail_stale_luxian_0609_running_jobs(
        stale_before=datetime.utcnow() - timedelta(minutes=5),
    ) == ("attempt-job",)
    assert _status(engine, table) == "failed"
    failed = service.get_batch_job_for_processing(job_id="attempt-job")
    assert failed is not None
    assert failed["summary"]["luxian_0609_usage_observation_complete"] is False
    assert failed["summary"]["total_tokens"] == 12
    assert _stale_failed_completion(service, attempt) is False


def test_lease_renewal_prevents_stale_failure_and_legacy_attempt_is_not_reclaimed(storage):
    service, engine, table = storage
    attempt = service.mark_batch_job_running(job_id="attempt-job")
    assert isinstance(attempt, str)
    with engine.begin() as connection:
        connection.execute(
            table.update().where(table.c.id == "attempt-job").values(
                updated_at=datetime.utcnow() - timedelta(hours=1),
            )
        )

    assert service.renew_luxian_0609_batch_job_lease(
        job_id="attempt-job", attempt_filters_json=attempt,
    ) is True
    assert service.fail_stale_luxian_0609_running_jobs(
        stale_before=datetime.utcnow() - timedelta(minutes=5),
    ) == ()
    assert _status(engine, table) == "running"

    # 旧进程没有续约协议，不能仅凭更新时间推断它已死亡。
    legacy_filters = json.loads(attempt)
    legacy_filters.pop("_lx0609_lease_v1")
    with engine.begin() as connection:
        connection.execute(
            table.update().where(table.c.id == "attempt-job").values(
                filters_json=json.dumps(legacy_filters),
                updated_at=datetime.utcnow() - timedelta(days=1),
            )
        )
    assert service.fail_stale_luxian_0609_running_jobs(
        stale_before=datetime.utcnow() - timedelta(minutes=5),
    ) == ()
    assert _status(engine, table) == "running"


def test_lease_heartbeat_stops_when_attempt_is_no_longer_current(monkeypatch):
    observed = threading.Event()
    stopped = threading.Event()
    calls = []

    class Workspace:
        def renew_luxian_0609_batch_job_lease(self, *, job_id, attempt_filters_json):
            calls.append((job_id, attempt_filters_json))
            observed.set()
            return False

    monkeypatch.setattr(batch_worker, "LX0609_LEASE_HEARTBEAT_SECONDS", 0.01)
    thread = threading.Thread(
        target=batch_worker._renew_luxian_0609_lease_until_stopped,
        kwargs={
            "workspace": Workspace(), "job_id": "attempt-job",
            "attempt_filters_json": "frozen-attempt", "stopped": stopped,
        },
    )
    thread.start()
    try:
        assert observed.wait(timeout=1)
        thread.join(timeout=1)
        assert not thread.is_alive()
        assert calls == [("attempt-job", "frozen-attempt")]
    finally:
        stopped.set()


def test_expired_child_lease_refreshes_parent_without_publishing_result(storage):
    service, engine, table = storage
    with engine.begin() as connection:
        connection.execute(table.insert().values(
            id="lease-parent", draft_id="sichuan-rule-library", created_by="tester",
            status="running", job_kind="parent", rule_code="LX0609",
            rule_name="父任务", scope="final", total_records=1,
            child_job_ids_json='["attempt-job"]',
            created_at=datetime(2026, 9, 24), updated_at=datetime(2026, 9, 24),
            filters_json=json.dumps({"rule_set_key": "luxian_0609_qc_v1"}),
        ))
        connection.execute(
            table.update().where(table.c.id == "attempt-job").values(
                job_kind="child", parent_job_id="lease-parent",
            )
        )
    attempt = service.mark_batch_job_running(job_id="attempt-job")
    assert isinstance(attempt, str)
    with engine.begin() as connection:
        connection.execute(
            table.update().where(table.c.id == "attempt-job").values(
                updated_at=datetime.utcnow() - timedelta(hours=1),
            )
        )
    assert service.fail_stale_luxian_0609_running_jobs(
        stale_before=datetime.utcnow() - timedelta(minutes=5),
    ) == ("attempt-job",)
    with engine.connect() as connection:
        rows = connection.execute(sa.select(table.c.id, table.c.status)).all()
    assert dict(rows) == {"attempt-job": "failed", "lease-parent": "failed"}


def test_cancelled_terminal_rejects_late_completion_and_preserves_history(storage):
    service, engine, table = storage
    old_attempt = service.mark_batch_job_running(job_id="attempt-job")
    assert isinstance(old_attempt, str)
    canceled = service.cancel_batch_job(job_id="attempt-job", created_by="tester")
    assert canceled is not None and canceled["status"] == "canceled"
    assert _stale_failed_completion(service, old_attempt) is False
    before = _saved_rows(engine, table)
    assert not hasattr(service, "retry_batch_job")
    assert [row for row in _saved_rows(engine, table) if row["id"] == "attempt-job"] == before
    assert _stale_failed_completion(service, old_attempt) is False


def test_cancel_running_luxian_attempt_marks_cost_observation_unknown(storage):
    service, engine, table = storage
    attempt = service.mark_batch_job_running(job_id="attempt-job")
    assert isinstance(attempt, str)
    with engine.begin() as connection:
        connection.execute(
            table.update().where(table.c.id == "attempt-job").values(
                summary_json=json.dumps({
                    "luxian_0609_usage_observation_complete": True,
                    "luxian_0609_usage_unknown_executor_keys": [],
                }),
            )
        )

    canceled = service.cancel_batch_job(job_id="attempt-job", created_by="tester")

    assert canceled is not None and canceled["status"] == "canceled"
    assert canceled["summary"]["luxian_0609_usage_observation_complete"] is False
    assert canceled["summary"]["luxian_0609_usage_unknown_executor_keys"] == []
    assert _stale_failed_completion(service, attempt) is False


def test_unexpected_running_failure_does_not_keep_previous_cost_observation_complete(storage):
    service, engine, table = storage
    attempt = service.mark_batch_job_running(job_id="attempt-job")
    assert isinstance(attempt, str)
    with engine.begin() as connection:
        connection.execute(
            table.update().where(table.c.id == "attempt-job").values(
                summary_json=json.dumps({
                    "luxian_0609_usage_observation_complete": True,
                    "luxian_0609_usage_unknown_executor_keys": [],
                    "total_tokens": 12,
                }),
            )
        )

    service.fail_batch_job(
        job_id="attempt-job", error_message="synthetic outer worker failure",
        attempt_filters_json=attempt,
    )

    failed = service.get_batch_job_for_processing(job_id="attempt-job")
    assert failed is not None and failed["status"] == "failed"
    assert failed["summary"]["luxian_0609_usage_observation_complete"] is False
    assert failed["summary"]["luxian_0609_usage_unknown_executor_keys"] == []
    assert failed["summary"]["total_tokens"] == 12
    safe = workspace_module.project_customer_safe_batch_job(
        failed, hmac_key=workspace_module.customer_safe_projection_key(),
    )
    assert safe["summary"]["luxian_0609_usage_observation_complete"] is False


def test_queued_luxian_failure_does_not_claim_a_model_cost_observation(storage):
    service, _engine, _table = storage
    queued = service.get_batch_job_for_processing(job_id="attempt-job")
    assert queued is not None and queued["status"] == "queued"
    service.fail_batch_job(
        job_id="attempt-job", error_message="synthetic admission failure",
        queued_only=True, expected_queued_filters_json=queued["_claim_filters_json"],
    )
    failed = service.get_batch_job_for_processing(job_id="attempt-job")
    assert failed is not None and failed["status"] == "failed"
    assert "luxian_0609_usage_observation_complete" not in failed["summary"]


def test_nonformal_running_failure_keeps_its_existing_summary(storage):
    service, engine, table = storage
    with engine.begin() as connection:
        connection.execute(
            table.update().where(table.c.id == "attempt-job").values(
                filters_json=json.dumps({"rule_set_key": "other_ruleset"}),
                summary_json=json.dumps({"luxian_0609_usage_observation_complete": True}),
            )
        )
    assert service.mark_batch_job_running(job_id="attempt-job") is True
    service.fail_batch_job(job_id="attempt-job", error_message="synthetic other task failure")
    failed = service.get_batch_job_for_processing(job_id="attempt-job")
    assert failed is not None and failed["status"] == "failed"
    assert failed["summary"]["luxian_0609_usage_observation_complete"] is True


def test_running_job_can_be_claimed_by_two_workers(storage):
    service, engine, table = storage
    assert isinstance(service.mark_batch_job_running(job_id="attempt-job"), str)
    assert service.mark_batch_job_running(job_id="attempt-job") is False
    assert _status(engine, table) == "running"


def test_detached_runner_has_no_job_id_deduplication():
    async def work(job_id: str) -> str:
        await asyncio.sleep(0)
        return job_id

    first = submit_detached_task("audit", work, "same-job")
    second = submit_detached_task("audit", work, "same-job")
    assert first is not second
    assert first.result(timeout=3) == second.result(timeout=3) == "same-job"


def test_missing_attempt_cannot_write_claimed_formal_job_and_token_is_private(storage):
    service, engine, table = storage
    attempt = service.mark_batch_job_running(job_id="attempt-job")
    assert isinstance(attempt, str)
    assert workspace_module.LX0609_ATTEMPT_FILTER_KEY not in (
        service.get_batch_job_for_processing(job_id="attempt-job") or {}
    ).get("filters", {})
    assert service.update_batch_job_progress(
        job_id="attempt-job", step_key="run", rule_index=0,
        rule_count=1, processed_records=1, total_records=1,
    ) is None
    service.fail_batch_job(job_id="attempt-job", error_message="without-token")
    assert service.complete_batch_job(
        job_id="attempt-job", summary={"execution_status": "completed", "total_records": 1},
        items=[], failed_records=[], persist_record_envelopes=False,
    ) is None
    assert _status(engine, table) == "running"
    with engine.connect() as connection:
        assert connection.execute(sa.select(table.c.error_message)).scalar_one() is None


def test_preclaim_failure_cannot_fail_other_workers_running_attempt(storage):
    service, engine, table = storage
    # 1. Worker A 领取后，另一路径的领取前失败 (queued_only=True) 绝不得覆盖正在执行的任务。
    before_claim = service.get_batch_job_for_processing(job_id="attempt-job")
    assert before_claim is not None
    stale_queued_snapshot = before_claim["_claim_filters_json"]
    assert isinstance(service.mark_batch_job_running(job_id="attempt-job"), str)
    service.fail_batch_job(job_id="attempt-job", error_message="activation", queued_only=True)
    assert _status(engine, table) == "running"
    service.fail_batch_job(
        job_id="attempt-job",
        error_message="late-activation",
        queued_only=True,
        expected_queued_filters_json=stale_queued_snapshot,
    )
    assert _status(engine, table) == "running"

    # 2. 对独立排队任务，只有携带匹配原 queued 快照的领取前失败才能落地，不匹配快照必须拒绝。
    with engine.begin() as connection:
        connection.execute(table.insert().values(
            id="queued-job-2", draft_id="sichuan-rule-library", created_by="tester",
            status="queued", rule_code="LX0609", rule_name="排队任务2", scope="final",
            total_records=1, created_at=datetime(2026, 9, 25), updated_at=datetime(2026, 9, 25),
            filters_json=json.dumps({
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_ids": ["LX0609-06-01-04"],
                "record_refs": [{"institute_id": "test-i", "patient_id": "test-p", "visit_id": "test-v2"}],
            }),
        ))
    queued = service.get_batch_job_for_processing(job_id="queued-job-2")
    assert queued is not None
    service.fail_batch_job(
        job_id="queued-job-2",
        error_message="wrong-snapshot",
        queued_only=True,
        expected_queued_filters_json=stale_queued_snapshot,
    )
    assert _status(engine, table, "queued-job-2") == "queued"
    service.fail_batch_job(
        job_id="queued-job-2",
        error_message="activation",
        queued_only=True,
        expected_queued_filters_json=queued["_claim_filters_json"],
    )
    assert _status(engine, table, "queued-job-2") == "failed"


def test_parent_cancel_marks_running_child_usage_observation_incomplete(storage):
    service, engine, table = storage
    with engine.begin() as connection:
        connection.execute(table.update().where(table.c.id == "attempt-job").values(
            status="running", parent_job_id="parent-job",
            summary_json=json.dumps({
                "luxian_0609_usage_observation_complete": True,
                "total_tokens": 12,
            }),
        ))
        connection.execute(table.insert().values(
            id="parent-job", draft_id="sichuan-rule-library", created_by="tester",
            status="running", job_kind="parent", child_job_ids_json='["attempt-job"]',
            rule_code="LX0609", rule_name="父任务", scope="final", total_records=1,
            created_at=datetime(2026, 9, 24), updated_at=datetime(2026, 9, 24),
            filters_json=json.dumps({"rule_set_key": "luxian_0609_qc_v1"}),
        ))

    service.cancel_batch_job(job_id="parent-job", created_by="tester")

    with engine.connect() as connection:
        row = connection.execute(sa.select(table.c.status, table.c.summary_json).where(
            table.c.id == "attempt-job"
        )).one()
    assert row.status == "canceled"
    child_summary = json.loads(row.summary_json)
    assert child_summary["luxian_0609_usage_observation_complete"] is False
    assert child_summary["total_tokens"] == 12


def test_two_parent_refreshes_cannot_apply_old_child_snapshot_last(storage, monkeypatch):
    service, engine, table = storage
    with engine.begin() as connection:
        connection.execute(table.update().where(table.c.id == "attempt-job").values(parent_job_id="parent-job"))
        connection.execute(table.insert().values(
            id="parent-job", draft_id="sichuan-rule-library", created_by="tester",
            status="queued", job_kind="parent", child_job_ids_json='["attempt-job"]',
            rule_code="LX0609", rule_name="父任务", scope="final", total_records=1,
            created_at=datetime(2026, 9, 24), updated_at=datetime(2026, 9, 24),
            filters_json=json.dumps({"rule_set_key": "luxian_0609_qc_v1", "record_refs": RECORD_REFS, "rule_ids": ["LX0609-01-01-01"]}),
            summary_json=json.dumps({"progress": {"step_key": "queued"}}),
        ))
    original = service._parent_delivery
    interleaved = False

    def aggregate_then_newer_refresh(session, parent_job, *, include_items=True):
        nonlocal interleaved
        aggregate = original(session, parent_job, include_items=include_items)
        if not interleaved:
            interleaved = True
            assert isinstance(service.mark_batch_job_running(job_id="attempt-job"), str)
            service.refresh_parent_batch_job(parent_job_id="parent-job")
        return aggregate

    monkeypatch.setattr(service, "_parent_delivery", aggregate_then_newer_refresh)
    service.refresh_parent_batch_job(parent_job_id="parent-job")
    with engine.connect() as connection:
        row = connection.execute(sa.select(table.c.status, table.c.summary_json).where(
            table.c.id == "parent-job"
        )).one()
    assert row.status == "running"
    assert json.loads(row.summary_json)["progress"]["step_key"] == "running"


@pytest.mark.parametrize("parent_status,expected_writes", [("queued", 1), ("canceled", 0)])
def test_parent_refresh_keeps_normal_completion_and_cancellation(storage, monkeypatch, parent_status, expected_writes):
    service, engine, table = storage
    with engine.begin() as connection:
        connection.execute(table.update().where(table.c.id == "attempt-job").values(
            status="completed", parent_job_id="parent-job",
        ))
        connection.execute(table.insert().values(
            id="parent-job", draft_id="sichuan-rule-library", created_by="tester",
            status=parent_status, job_kind="parent", child_job_ids_json='["attempt-job"]',
            rule_code="LX0609", rule_name="父任务", scope="final", total_records=1,
            created_at=datetime(2026, 9, 24), updated_at=datetime(2026, 9, 24),
            filters_json=json.dumps({"rule_set_key": "luxian_0609_qc_v1", "record_refs": RECORD_REFS, "rule_ids": ["LX0609-01-01-01"]}),
        ))
    writes = []
    monkeypatch.setattr(service, "_write_record_result_envelopes", lambda *args, **kwargs: writes.append(kwargs))
    service.refresh_parent_batch_job(parent_job_id="parent-job")
    with engine.connect() as connection:
        status = connection.execute(sa.select(table.c.status).where(table.c.id == "parent-job")).scalar_one()
    assert status == ("canceled" if parent_status == "canceled" else "completed")
    assert len(writes) == expected_writes


def test_completed_parent_publishes_one_envelope_after_child_validation(storage):
    service, engine, table = storage
    envelope_table = service._record_result_envelope_table
    facts = safe_basic_timeliness_customer_display_facts(
        rule_id="LX0609-01-01-01",
        raw={
            "failure_kind": "timeliness_requirement_satisfied",
            "target_document": "admission_record", "source_label": "入院记录",
            "timeliness_state": "within", "threshold_hours": 24, "elapsed_hours": 1.0,
        },
    )
    assert facts is not None
    item = {
        "record_id": "visit-1", **RECORD_REFS[0],
        "schema_version": "lx0609-customer-result-v2", "rule_id": "LX0609-01-01-01",
        "status": "compliant", "result_status": "compliant",
        "display_status": "compliant", "is_compliant": True,
        "reason_code": "requirement_satisfied", "conclusion": "已核对",
        "customer_display_facts": facts,
    }
    with engine.begin() as connection:
        connection.execute(table.update().where(table.c.id == "attempt-job").values(
            status="running", parent_job_id="parent-job",
        ))
        connection.execute(table.insert().values(
            id="parent-job", draft_id="sichuan-rule-library", created_by="tester",
            status="queued", job_kind="parent", child_job_ids_json='["attempt-job"]',
            rule_code="LX0609", rule_name="父任务", scope="final", total_records=1,
            created_at=datetime(2026, 9, 24), updated_at=datetime(2026, 9, 24),
            filters_json=json.dumps({
                "rule_set_key": "luxian_0609_qc_v1", "rule_set_version": "2026-06-09",
                "rule_ids": ["LX0609-01-01-01"],
                "record_refs": RECORD_REFS,
            }),
        ))

    service.complete_batch_job(
        job_id="attempt-job",
        summary={"total_records": 1, "success_count": 1},
        items=[item], failed_records=[],
    )
    service.refresh_parent_batch_job(parent_job_id="parent-job")

    with engine.connect() as connection:
        rows = connection.execute(sa.select(envelope_table).where(
            envelope_table.c.root_job_id == "parent-job"
        )).mappings().all()
        parent_status = connection.execute(sa.select(table.c.status).where(
            table.c.id == "parent-job"
        )).scalar_one()
        envelope = CanonicalResultStore(envelope_table).load_selected(
            connection, root_job_id="parent-job", institute_id="inst-1", patient_id="patient-1",
            visit_id="visit-1", rule_set_key="luxian_0609_qc_v1", rule_set_version="2026-06-09",
        )
    assert parent_status == "completed"
    assert len(rows) == 1
    assert rows[0]["job_id"] == "parent-job"
    assert [published["rule_id"] for published in envelope["items"]] == ["LX0609-01-01-01"]


@pytest.mark.parametrize("second_child_outcome", ["completed", "partial_failed", "failed"])
def test_parent_exports_only_complete_cases_across_children(storage, second_child_outcome):
    service, engine, table = storage
    record_a = {"institute_id": "I", "patient_id": "P-A", "visit_id": "V-A"}
    record_b = {"institute_id": "I", "patient_id": "P-B", "visit_id": "V-B"}
    first_rule = "LX0609-01-01-01"
    second_rule = "LX0609-01-02-01"

    def filters(rule_ids):
        return json.dumps({
            "rule_set_key": "luxian_0609_qc_v1",
            "rule_set_version": "2026-06-09",
            "rule_ids": rule_ids,
            "record_refs": [record_a, record_b],
        })

    def item(record, rule_id, target_document, source_label, threshold):
        facts = safe_basic_timeliness_customer_display_facts(
            rule_id=rule_id,
            raw={
                "failure_kind": "timeliness_requirement_satisfied",
                "target_document": target_document,
                "source_label": source_label,
                "timeliness_state": "within",
                "threshold_hours": threshold,
                "elapsed_hours": 1.0,
            },
        )
        assert facts is not None
        return {
            **record,
            "record_id": record["visit_id"],
            "schema_version": "lx0609-customer-result-v2",
            "rule_id": rule_id,
            "status": "compliant",
            "result_status": "compliant",
            "display_status": "compliant",
            "is_compliant": True,
            "reason_code": "requirement_satisfied",
            "conclusion": "已核对",
            "customer_display_facts": facts,
        }

    first_items = [item(record, first_rule, "admission_record", "入院记录", 24) for record in (record_a, record_b)]
    second_items = [item(record_b, second_rule, "first_course_record", "首次病程记录", 8)]
    if second_child_outcome == "completed":
        second_items.insert(0, item(record_a, second_rule, "first_course_record", "首次病程记录", 8))
    failed_records = [] if second_child_outcome == "completed" else [{
        **record, "rule_id": second_rule,
        "reason_code": "model_invalid_output", "error_phase": "result_status",
    } for record in ([record_a] if second_child_outcome == "partial_failed" else [record_a, record_b])]
    if second_child_outcome == "failed":
        second_items.clear()
    with engine.begin() as connection:
        connection.execute(table.update().where(table.c.id == "attempt-job").values(
            status="running", parent_job_id="parent-job", total_records=2,
            filters_json=filters([first_rule]),
        ))
        connection.execute(table.insert().values(
            id="second-child", draft_id="sichuan-rule-library", created_by="tester",
            status="running", job_kind="child", parent_job_id="parent-job",
            rule_code="LX0609", rule_name="第二子任务", scope="final", total_records=2,
            created_at=datetime(2026, 9, 24), updated_at=datetime(2026, 9, 24),
            filters_json=filters([second_rule]),
        ))
        connection.execute(table.insert().values(
            id="parent-job", draft_id="sichuan-rule-library", created_by="tester",
            status="running", job_kind="parent",
            child_job_ids_json='["attempt-job", "second-child"]',
            rule_code="LX0609", rule_name="父任务", scope="final", total_records=2,
            record_ids_json=json.dumps(["V-A", "V-B"]),
            created_at=datetime(2026, 9, 24), updated_at=datetime(2026, 9, 24),
            filters_json=filters([first_rule, second_rule]),
        ))

    service.complete_batch_job(
        job_id="attempt-job",
        summary={"total_records": 2, "success_count": 2, "completed_rule_count": 2},
        items=first_items, failed_records=[],
    )
    service.complete_batch_job(
        job_id="second-child",
        summary={
            "total_records": 2,
            "success_count": len(second_items),
            "failed_count": len(failed_records),
            "execution_status": second_child_outcome,
            "completed_rule_count": len(second_items),
            "failed_rule_count": len(failed_records),
        },
        items=second_items,
        failed_records=failed_records,
    )
    service.refresh_parent_batch_job(parent_job_id="parent-job")
    service.refresh_parent_batch_job(parent_job_id="parent-job")
    parent = service.get_batch_job(job_id="parent-job", created_by="tester")
    expected_parent_status = "completed" if second_child_outcome == "completed" else "failed"
    assert parent is not None and parent["status"] == expected_parent_status
    assert parent["summary"]["execution_status"] == (
        "completed" if second_child_outcome == "completed" else "partial_failed"
    )
    exported_items = service._load_batch_job_export_items(job=parent)
    expected_success_count = len(second_items)
    assert parent["success_count"] == expected_success_count
    hydrated = qc_sichuan._hydrate_luxian_canonical_batch_job_or_409(
        workspace=service, job=parent,
    )
    safe_job = workspace_module.project_customer_safe_batch_job(
        hydrated, hmac_key="synthetic-parent-test-key",
    )
    assert safe_job["summary"]["success_count"] == expected_success_count
    assert len(safe_job["items"]) == len(exported_items)
    listed = service.list_batch_jobs(created_by="tester", status=expected_parent_status)
    listed_parent = next(job for job in listed.items if job["id"] == "parent-job")
    assert listed_parent["success_count"] == expected_success_count
    assert {row["rule_id"] for row in exported_items} == (
        {first_rule, second_rule} if expected_success_count else set()
    )
    assert len({row["record_ref"] for row in exported_items}) == expected_success_count
    for record, should_deliver in (
        (record_a, second_child_outcome == "completed"),
        (record_b, second_child_outcome != "failed"),
    ):
        latest = service.build_latest_single_record_result_dto(
            **record, expected_rule_ids=[first_rule, second_rule],
        )
        if should_deliver:
            assert latest["state"] == "ready"
            assert latest["is_complete"] is True
            assert {item["rule_id"] for item in latest["items"]} == {first_rule, second_rule}
            assert latest["job_id"] == "parent-job"
            exported_by_rule = {
                item["rule_id"]: item
                for item in exported_items
                if item["record_ref"] == latest["record_ref"]
            }
            for latest_item in latest["items"]:
                exported = exported_by_rule[latest_item["rule_id"]]
                for field in (
                    "status", "reason_code", "conclusion", "suggestion",
                    "customer_display_facts", "evidence",
                ):
                    assert latest_item.get(field) == exported.get(field)
        else:
            assert latest["state"] != "ready"
            assert latest["items"] == []
    with engine.connect() as connection:
        envelopes = connection.execute(sa.select(service._record_result_envelope_table).where(
            service._record_result_envelope_table.c.root_job_id == "parent-job"
        )).mappings().all()
    assert [(row["patient_id"], row["job_id"]) for row in envelopes] == (
        [("P-A", "parent-job"), ("P-B", "parent-job")]
        if second_child_outcome == "completed"
        else [("P-B", "parent-job")]
        if second_child_outcome == "partial_failed"
        else []
    )


def test_submission_dedup_candidates_do_not_load_result_payloads(storage):
    service, engine, table = storage
    statements = []
    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)
    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        rows = service.list_recent_batch_job_candidates(created_by="tester", cutoff=datetime(2026, 9, 23))
        assert [row["id"] for row in rows] == ["attempt-job"]
        assert all("summary_json" not in sql and "items_json" not in sql for sql in statements)
        assert service.list_recent_batch_job_candidates(created_by="other", cutoff=datetime(2026, 9, 23)) == []
        assert service.list_recent_batch_job_candidates(created_by="tester", cutoff=datetime(2026, 9, 25)) == []
        with engine.begin() as connection:
            connection.execute(table.update().values(parent_job_id="parent"))
        assert service.list_recent_batch_job_candidates(created_by="tester", cutoff=datetime(2026, 9, 23)) == []
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)


@pytest.fixture
def mq_storage(storage):
    from app.services.qc_dispatch.repository import QCDispatchRepository
    service, engine, table = storage
    repo = QCDispatchRepository(workspace_module._session, table, schema=None)
    repo.dispatch_table.metadata.create_all(engine)
    service._qc_dispatch = repo
    with workspace_module._session.begin() as session:
        filters = json.loads(session.execute(sa.select(table.c.filters_json)).scalar_one())
        filters["qc_dispatch"] = {"schema_version": 1, "mode": "rabbitmq"}
        session.execute(table.update().values(id=MQ_JOB_ID, filters_json=json.dumps(filters)))
        repo.add_dispatch(session, job_id=MQ_JOB_ID, mode="rabbitmq")
    return service, engine, table, repo
