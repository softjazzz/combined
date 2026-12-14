"""新任务创建防伪造来源链、暂停规则冻结、乐观锁与领取不水合合同（无业务补跑架构）。"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from app.services import custom_qc_workspace_service as workspace
from test_qc_partial_failure_persistence import (
    canonical_storage,
    _RERUN_RECORD_A,
    _RERUN_RULE_IDS,
    _canonical_item,
)

pytestmark = pytest.mark.usefixtures("workspace_tables_without_database")


def _rows(engine, table):
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(sa.select(table).order_by(table.c.id)).mappings().all()]


def test_creation_rejects_caller_supplied_material_lineage(canonical_storage):
    service, engine, jobs, _ = canonical_storage
    before = _rows(engine, jobs)
    with pytest.raises(ValueError, match="retry_lineage"):
        service.create_batch_job(
            draft={"id": "synthetic"},
            created_by="tester",
            scope="final",
            filters={"retry_lineage": {"material_job_id": "another-user-job"}},
            record_ids=[],
            total_records=0,
        )
    assert _rows(engine, jobs) == before


def test_create_freezes_paused_rule_reasons_and_preserves_attempt_fencing(
    canonical_storage,
):
    from app.services.luxian_0609 import phase_scope as phase_scope_module

    service, _engine, _jobs, _envelopes = canonical_storage
    created = service.create_batch_job(
        draft={"id": "sichuan-rule-library", "rule_code": "SC-BATCH", "name": "合成冻结测试", "scene": "final"},
        created_by="tester",
        scope="final",
        filters={
            "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
            "rule_ids": [_RERUN_RULE_IDS[0]],
            "scoped_customer_rule_ids": [_RERUN_RULE_IDS[0], "LX0609-07-04-02"],
            "paused_customer_rule_ids": ["LX0609-07-04-02"],
            "record_refs": [_RERUN_RECORD_A],
        },
        record_ids=[_RERUN_RECORD_A["visit_id"]],
        total_records=1,
        record_refs=[_RERUN_RECORD_A],
        draft_ids=[_RERUN_RULE_IDS[0]],
        execution_mode="multi",
        run_mode="parallel",
        rule_count=1,
    )
    assert created["filters"]["paused_customer_rule_reasons"] == {
        "LX0609-07-04-02": "charging_source_unavailable_customer_scope",
    }

    # 乐观锁 attempt_filters_json 校验保持正常，且过期 claim 被拒绝。
    claim = service.mark_batch_job_running(job_id=created["id"])
    assert isinstance(claim, str) and claim
    assert service.is_batch_job_canceled_or_missing(job_id=created["id"], attempt_filters_json=claim) is False
    completed_summary = {
        "execution_status": "completed",
        "total_records": 1,
        "success_count": 1,
        "failed_count": 0,
        "completed_rule_count": 2,
        "failed_rule_count": 0,
        "rule_results": [],
    }
    completed_items = [
        _canonical_item(_RERUN_RECORD_A, _RERUN_RULE_IDS[0]),
        {
            **phase_scope_module.build_luxian_0609_pending_definition_result("LX0609-07-04-02"),
            **_RERUN_RECORD_A,
            "record_id": _RERUN_RECORD_A["visit_id"],
        },
    ]
    assert (
        service.complete_batch_job(
            job_id=created["id"],
            attempt_filters_json="stale-attempt-filters",
            summary=completed_summary,
            items=completed_items,
            failed_records=[],
        )
        is False
    )
    assert (
        service.complete_batch_job(
            job_id=created["id"],
            attempt_filters_json=claim,
            summary=completed_summary,
            items=completed_items,
            failed_records=[],
        )
        is True
    )
    # 无业务补跑架构下不再提供 retry_batch_job。
    assert not hasattr(service, "retry_batch_job")


def test_claim_does_not_hydrate_saved_results(canonical_storage, monkeypatch):
    service, *_ = canonical_storage

    def unexpected_hydration(*args, **kwargs):
        pytest.fail("领取任务时不应还原已保存的结果")

    monkeypatch.setattr(workspace, "hydrate_batch_job_storage_payload", unexpected_hydration)
    assert service.mark_batch_job_running(job_id="rerun-job")
