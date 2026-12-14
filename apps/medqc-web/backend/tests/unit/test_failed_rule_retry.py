from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.routers import qc_sichuan
from app.services import custom_qc_workspace_service as workspace_module
from app.services.case_identity import CaseRef
from app.services.custom_qc_workspace_service import (
    CustomQCWorkspaceService,
    project_customer_safe_batch_job,
)
from app.services.qc_workspace.failed_rule_retry import merge_failed_rule_retry_results


def _row(rule_id: str, *, status: str | None = None) -> dict:
    row = {
        "institute_id": "hospital-1",
        "patient_id": "patient-1",
        "visit_id": "visit-1",
        "record_key": CaseRef("hospital-1", "patient-1", "visit-1").as_key(),
        "rule_id": rule_id,
    }
    if status:
        row["status"] = status
    return row


def test_merge_replaces_only_pending_failure_and_preserves_valid_result() -> None:
    valid = _row("LX0609-06-01-04", status="compliant")
    pending = _row("LX0609-06-01-05")
    recovered = _row("LX0609-06-01-05", status="non_compliant")

    items, failures = merge_failed_rule_retry_results(
        base_items=[valid],
        base_failures=[pending],
        retry_items=[recovered],
        retry_failures=[],
    )

    assert items == [valid, recovered]
    assert failures == []


def test_merge_rejects_out_of_scope_result() -> None:
    with pytest.raises(ValueError, match="范围外"):
        merge_failed_rule_retry_results(
            base_items=[_row("LX0609-06-01-04", status="compliant")],
            base_failures=[_row("LX0609-06-01-05")],
            retry_items=[_row("LX0609-04-01-03", status="compliant")],
            retry_failures=[],
        )


def test_merge_keeps_valid_results_when_retry_still_fails() -> None:
    valid = _row("LX0609-06-01-04", status="compliant")
    pending = {**_row("LX0609-06-01-05"), "reason_code": "model_invalid_output"}
    retry_failure = {**_row("LX0609-06-01-05"), "reason_code": "semantic_output_unknown"}

    items, failures = merge_failed_rule_retry_results(
        base_items=[valid],
        base_failures=[pending],
        retry_items=[],
        retry_failures=[retry_failure],
    )

    assert items == [valid]
    assert failures == [retry_failure]


def test_automatic_retry_successor_readonly_overlay_tracks_lifecycle_and_preserves_parent(
    monkeypatch,
) -> None:
    engine = sa.create_engine("sqlite:///:memory:")
    monkeypatch.setattr(workspace_module, "engine", engine)
    monkeypatch.setattr(workspace_module, "_draft_schema", lambda: None)
    monkeypatch.setattr(workspace_module, "_session", lambda: Session(engine))
    workspace_module._drafts_table.cache_clear()
    workspace_module._batch_jobs_table.cache_clear()
    service = CustomQCWorkspaceService(readonly=True)
    service._batch_job_table.metadata.create_all(engine)

    now = datetime(2026, 12, 3, 6, 0, 0, tzinfo=timezone.utc)
    parent_id = "job-parent-0001"
    manual_retry_id = "job-manual-0001"
    auto_retry_id = "job-auto-0001"
    parent_summary = {
        "rule_count": 42,
        "total_records": 20,
        "success_count": 19,
        "failed_count": 1,
        "completed_rule_count": 839,
        "failed_rule_count": 1,
        "execution_status": "partial_failed",
        "automatic_failed_rule_retry": {
            "status": "planned",
            "should_retry": True,
            "max_attempts": 2,
            "completed_attempts": 0,
            "next_attempt": 1,
            "delay_seconds": 15.0,
            "remaining_failure_count": 1,
        },
    }
    parent_filters = {
        "rule_set_key": "luxian_0609_v1",
        "scoped_customer_rule_ids": ["LX0609-02-01-05"],
        "record_refs": [
            {"institute_id": "hosp-1", "patient_id": "pat-1", "visit_id": "visit-1"},
        ],
    }

    def _insert_job(
        *,
        job_id: str,
        status: str,
        filters: dict,
        summary: dict,
        total_records: int,
        success_count: int,
        failed_count: int,
        created_at: datetime,
    ) -> None:
        with Session(engine) as session:
            session.execute(
                service._batch_job_table.insert().values(
                    id=job_id,
                    draft_id="draft-1",
                    rule_code="LX0609",
                    rule_name="合成泸县验证",
                    scene="final",
                    scope="final",
                    status=status,
                    filters_json=json.dumps(filters, ensure_ascii=False),
                    record_ids_json=json.dumps(["visit-1"]),
                    summary_json=json.dumps(summary, ensure_ascii=False),
                    items_json="[]",
                    failed_records_json="[]",
                    created_by="tester",
                    created_at=created_at,
                    updated_at=created_at,
                    total_records=total_records,
                    success_count=success_count,
                    failed_count=failed_count,
                    issue_records=0,
                    compliant_records=success_count,
                    total_tokens=0,
                    total_processing_time=0.0,
                    job_kind="leaf",
                    parent_job_id=None,
                    child_job_ids_json="[]",
                    child_summary_json="{}",
                )
            )
            session.commit()

    try:
        _insert_job(
            job_id=parent_id,
            status="failed",
            filters=parent_filters,
            summary=parent_summary,
            total_records=20,
            success_count=19,
            failed_count=1,
            created_at=now,
        )
        # 历史只读兼容：手动补跑任务不得覆盖 automatic_failed_rule_retry 状态。
        _insert_job(
            job_id=manual_retry_id,
            status="completed",
            filters={
                **parent_filters,
                "retry_lineage": {
                    "schema_version": "qc-retry-lineage-v1",
                    "source_job_id": parent_id,
                    "root_job_id": parent_id,
                    "attempt": 1,
                    "trigger": "manual",
                },
            },
            summary={"completed_rule_count": 1, "failed_rule_count": 0},
            total_records=1,
            success_count=1,
            failed_count=0,
            created_at=now + timedelta(seconds=5),
        )
        before_auto = service.get_batch_job(job_id=parent_id, created_by="tester")
        assert before_auto["summary"]["automatic_failed_rule_retry"]["status"] == "planned"
        assert "successor_job_id" not in before_auto["summary"]["automatic_failed_rule_retry"]

        # 历史只读兼容：存在历史自动补跑后继时只读叠加展示，但响应头直接返回真实任务状态 failed（不再输出 retrying）。
        _insert_job(
            job_id=auto_retry_id,
            status="queued",
            filters={
                **parent_filters,
                "retry_lineage": {
                    "schema_version": "qc-retry-lineage-v1",
                    "source_job_id": parent_id,
                    "root_job_id": parent_id,
                    "attempt": 1,
                    "trigger": "automatic",
                },
            },
            summary={"completed_rule_count": 0, "failed_rule_count": 0},
            total_records=1,
            success_count=0,
            failed_count=0,
            created_at=now + timedelta(seconds=10),
        )
        queued_view = service.get_batch_job(job_id=parent_id, created_by="tester")
        assert queued_view["summary"]["automatic_failed_rule_retry"]["status"] == "queued"
        assert queued_view["summary"]["automatic_failed_rule_retry"]["should_retry"] is True
        assert queued_view["summary"]["automatic_failed_rule_retry"]["successor_job_id"] == auto_retry_id
        assert qc_sichuan._batch_job_status_for_header(queued_view) == "failed"

        # 历史自动补跑完成后，原任务只读叠加为 completed + remaining_failure_count=0，安全投影保留白名单字段。
        with Session(engine) as session:
            session.execute(
                sa.update(service._batch_job_table)
                .where(service._batch_job_table.c.id == auto_retry_id)
                .values(
                    status="completed",
                    success_count=1,
                    failed_count=0,
                    summary_json=json.dumps(
                        {"completed_rule_count": 1, "failed_rule_count": 0},
                        ensure_ascii=False,
                    ),
                )
            )
            session.commit()

        recovered_view = service.get_batch_job(job_id=parent_id, created_by="tester")
        retry_view = recovered_view["summary"]["automatic_failed_rule_retry"]
        assert recovered_view["status"] == "failed"
        assert retry_view["status"] == "completed"
        assert retry_view["should_retry"] is False
        assert retry_view["remaining_failure_count"] == 0
        assert retry_view["completed_attempts"] == 1
        assert retry_view["recovered_record_count"] == 1
        assert retry_view["recovered_rule_count"] == 1
        assert retry_view["successor_job_id"] == auto_retry_id
        assert retry_view["successor_status"] == "completed"

        listed = service.list_batch_jobs(created_by="tester", page=1, page_size=20)
        listed_parent = next(item for item in listed.items if item["id"] == parent_id)
        projected = project_customer_safe_batch_job(
            listed_parent, hmac_key="test-hmac-key", _validate_luxian=False
        )
        projected_retry = projected["summary"]["automatic_failed_rule_retry"]
        assert projected_retry["status"] == "completed"
        assert projected_retry["remaining_failure_count"] == 0
        assert projected_retry["recovered_record_count"] == 1
        assert projected_retry["recovered_rule_count"] == 1
        assert projected_retry["successor_job_id"] == auto_retry_id
        assert projected_retry["successor_status"] == "completed"

        # 历史只读读回绝不改写原任务数据库行。
        with Session(engine) as session:
            raw_row = session.execute(
                sa.select(service._batch_job_table).where(
                    service._batch_job_table.c.id == parent_id
                )
            ).mappings().first()
            raw_summary = json.loads(raw_row["summary_json"])
            assert raw_row["status"] == "failed"
            assert raw_summary["automatic_failed_rule_retry"]["status"] == "planned"
            assert "successor_job_id" not in raw_summary["automatic_failed_rule_retry"]
    finally:
        workspace_module._drafts_table.cache_clear()
        workspace_module._batch_jobs_table.cache_clear()
        engine.dispose()
