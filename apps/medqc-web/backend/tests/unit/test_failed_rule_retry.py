from __future__ import annotations

import pytest

from app.services.case_identity import CaseRef
from app.services.qc_workspace.failed_rule_retry import (
    build_failed_rule_auto_retry_plan,
    build_failed_rule_retry_scope,
    merge_failed_rule_retry_results,
)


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


def test_scope_uses_only_failed_record_rule_pairs() -> None:
    job = {
        "status": "failed",
        "job_kind": "leaf",
        "summary": {"execution_status": "partial_failed"},
        "items": [_row("LX0609-06-01-04", status="compliant")],
        "failed_records": [
            _row("LX0609-06-01-05"),
            {
                "visit_id": "visit-2",
                "rule_id": "LX0609-04-01-03",
            },
        ],
        "filters": {
            "rule_ids": ["LX0609-06-01-04", "LX0609-06-01-05", "LX0609-04-01-03"],
            "record_refs": [
                {
                    "institute_id": "hospital-1",
                    "patient_id": "patient-1",
                    "visit_id": "visit-1",
                },
                {
                    "institute_id": "hospital-1",
                    "patient_id": "patient-2",
                    "visit_id": "visit-2",
                },
            ],
        },
    }

    result = build_failed_rule_retry_scope(job)

    assert result is not None
    scope, normalized_failures = result
    assert scope["rule_ids"] == ["LX0609-06-01-05", "LX0609-04-01-03"]
    assert scope["pending_count"] == 2
    assert scope["record_rule_map"] == {
        '["hospital-1","patient-1","visit-1"]': ["LX0609-06-01-05"],
        '["hospital-1","patient-2","visit-2"]': ["LX0609-04-01-03"],
    }
    assert normalized_failures[1]["patient_id"] == "patient-2"


def test_scope_rejects_ambiguous_legacy_visit_identity() -> None:
    job = {
        "status": "failed",
        "summary": {"execution_status": "partial_failed"},
        "items": [_row("LX0609-06-01-04", status="compliant")],
        "failed_records": [{"visit_id": "visit-1", "rule_id": "LX0609-06-01-05"}],
        "filters": {
            "record_refs": [
                {"institute_id": "hospital-1", "patient_id": "patient-1", "visit_id": "visit-1"},
                {"institute_id": "hospital-2", "patient_id": "patient-2", "visit_id": "visit-1"},
            ]
        },
    }

    with pytest.raises(ValueError, match="无法唯一定位"):
        build_failed_rule_retry_scope(job)


def test_scope_supports_all_model_results_failed() -> None:
    job = {
        "status": "failed",
        "summary": {"execution_status": "failed"},
        "items": [],
        "failed_records": [_row("LX0609-06-01-05")],
        "filters": {
            "record_refs": [
                {
                    "institute_id": "hospital-1",
                    "patient_id": "patient-1",
                    "visit_id": "visit-1",
                }
            ]
        },
    }

    result = build_failed_rule_retry_scope(job)

    assert result is not None
    scope, _ = result
    assert scope["pending_count"] == 1
    assert scope["rule_ids"] == ["LX0609-06-01-05"]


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


def test_auto_retry_plan_retries_explicit_transient_failures_until_limit() -> None:
    failure = {**_row("LX0609-06-01-05"), "error_phase": "result_status", "reason_code": "model_timeout"}

    first = build_failed_rule_auto_retry_plan(
        summary={"execution_status": "partial_failed"},
        failures=[failure],
    )
    last = build_failed_rule_auto_retry_plan(
        summary={"execution_status": "partial_failed"},
        failures=[failure],
        retry_scope={"attempt": 3},
    )

    assert first == {
        "max_attempts": 3,
        "completed_attempts": 0,
        "remaining_failure_count": 1,
        "status": "planned",
        "should_retry": True,
        "next_attempt": 1,
        "delay_seconds": 0.0,
    }
    assert last["status"] == "exhausted"
    assert last["should_retry"] is False


def test_auto_retry_plan_does_not_repeat_non_model_failure() -> None:
    failure = {**_row("LX0609-06-01-05"), "error_phase": "record_load"}

    plan = build_failed_rule_auto_retry_plan(
        summary={"execution_status": "partial_failed"},
        failures=[failure],
    )

    assert plan["status"] == "not_retryable"
    assert plan["should_retry"] is False


@pytest.mark.parametrize(("rule", "reason"), [
    ("LX0609-05-01-03", "model_invalid_output"),
    ("LX0609-05-01-03", "model_timeout"),
    ("LX0609-03-01-04", "execution_program_error"),
    ("LX0609-03-01-04", "model_configuration_error"),
    ("LX0609-03-01-04", "model_invalid_output"),
])
def test_terminal_failure_is_not_whole_rule_automatically_retried(rule, reason):
    failure = {**_row(rule), "reason_code": reason, "error_phase": "result_status"}
    plan = build_failed_rule_auto_retry_plan(summary={"execution_status": "partial_failed"}, failures=[failure])
    assert plan["status"] == "not_retryable"
    assert plan["should_retry"] is False
    job = {"status": "failed", "summary": {"execution_status": "partial_failed"}, "failed_records": [failure]}
    assert build_failed_rule_retry_scope(job, automatic_only=True) is None
    assert build_failed_rule_retry_scope(job) is not None  # 人工明确发起仍可定向重跑。


def test_mixed_terminal_and_transient_failures_retry_only_transient_and_retain_both():
    terminal = {**_row("LX0609-05-01-03"), "reason_code": "model_invalid_output", "error_phase": "result_status"}
    transient = {**_row("LX0609-03-01-04"), "reason_code": "model_timeout", "error_phase": "result_status"}
    job = {"status": "failed", "summary": {"execution_status": "partial_failed"},
           "failed_records": [terminal, transient]}
    scope, failures = build_failed_rule_retry_scope(job, automatic_only=True)
    assert scope["rule_ids"] == ["LX0609-03-01-04"]
    assert scope["pending_count"] == 1
    assert len(failures) == 2
    plan = build_failed_rule_auto_retry_plan(summary=job["summary"], failures=failures)
    assert plan["should_retry"] is True
    recovered = {**transient, "status": "compliant"}
    items, remaining = merge_failed_rule_retry_results(base_items=[], base_failures=failures,
                                                       retry_items=[recovered], retry_failures=[])
    assert items == [recovered]
    assert remaining == [failures[0]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("workspace_tables_without_database")
@pytest.mark.parametrize("recovered", [True, False], ids=["recovered", "still_failed"])
@pytest.mark.parametrize("independent", [False, True], ids=["legacy_same_id", "independent_attempt"])
async def test_formal_worker_parent_retry_canonical_and_route_agree(
    monkeypatch, recovered, independent
):
    """实际 Worker 分类、定向补跑、父统计、内存保存及路由共用同一合成结果。"""
    import copy
    import json
    from datetime import datetime
    from types import SimpleNamespace
    from sqlalchemy import MetaData, create_engine
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool
    from starlette.requests import Request
    import app.services.custom_qc_workspace_service as workspace_module
    from app.routers import qc_sichuan
    from app.services import sichuan_workspace_batch_worker as worker
    from app.services.custom_qc_workspace_service import CustomQCWorkspaceService
    from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
    from app.services.qc_workspace.canonical_result_store import (
        CanonicalResultStore,
        envelope_item_from_rule_result,
    )
    from test_qc_sichuan_batch_throughput import (
        _WorkspaceStub,
        _ServiceStub,
        _configure_formal_customer_sample_batch_fixture,
        _freeze_formal_customer_batch_fixture_runtime,
    )
    from test_qc_sichuan_result_review import _admission_facts

    rule_id = "LX0609-01-01-01"
    rule = get_luxian_0609_rule(rule_id)
    table = workspace_module._record_result_envelopes_table().to_metadata(
        MetaData(), schema=None
    )
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    table.metadata.create_all(engine)
    store = CanonicalResultStore(table)
    children = []
    calls = []
    observation_roots = []
    snapshots = []
    parent = {
        "id": "synthetic-parent",
        "job_kind": "parent",
        "status": "failed",
        "created_by": "tester",
        "total_records": 2,
        "draft_id": "sichuan-rule-library",
        "filters": {
            "rule_set_key": "luxian_0609_qc_v1",
            "rule_set_version": "2026-06-09",
            "rule_ids": [rule_id],
            "scoped_customer_rule_ids": [rule_id],
        },
    }

    class Workspace(_WorkspaceStub):
        def complete_batch_job(self, **kwargs):
            super().complete_batch_job(**kwargs)
            items = kwargs["items"]
            assert all(item["status"] != "technical_error" for item in items)
            with Session(engine) as db:
                filters = {
                    **self.job["filters"],
                    "record_refs": self.job["filters"]["record_refs"] if items else [],
                }
                store.replace_for_job(
                    db,
                    job_row={**self.job, "filters_json": json.dumps(filters)},
                    items=items,
                    now=datetime(2026, 11, 9),
                    projection_key="synthetic-retry-key",
                    projector=lambda item: envelope_item_from_rule_result(
                        item, hmac_key="synthetic-retry-key"
                    ),
                )
                db.commit()
            snapshots.append(copy.deepcopy(self.job))

        def update_batch_job_progress(self, **kwargs):
            items = kwargs.pop("items", None)
            failures = kwargs.pop("failed_records", None)
            super().update_batch_job_progress(**kwargs)
            if items is not None:
                self.items = list(items)
            if failures is not None:
                self.failed_records = list(failures)

    service = _ServiceStub()
    for index in (1, 2):
        child = Workspace()
        _configure_formal_customer_sample_batch_fixture(
            child, rule_ids=[rule_id], record_ids=[f"visit-{index:03d}"]
        )
        child.job.update(
            id=f"synthetic-child-{index}",
            parent_job_id=parent["id"],
            job_kind="child",
            total_records=1,
            created_by="tester",
            rule_code="LX0609",
            rule_name="合成入院时限核查",
        )
        settings = _freeze_formal_customer_batch_fixture_runtime(child, service)
        children.append(child)
    parent["child_job_ids"] = [child.job["id"] for child in children]
    parent["filters"]["record_refs"] = [
        child.job["filters"]["record_refs"][0] for child in children
    ]
    attempt = {"retry": False}

    async def evaluate(**kwargs):
        from app.services.llm_observability import current_llm_observation_context
        observation_roots.append(current_llm_observation_context().root_job_id)
        visit = kwargs["bundle"]["visit_id"]
        active = tuple(kwargs["rule_ids"])
        calls.append((visit, active))
        failed = visit == "visit-002" and (not attempt["retry"] or not recovered)
        item = {
            "rule_id": rule_id,
            "rule_version": rule["rule_version"],
            "schema_version": "lx0609-customer-result-v2",
            "status": "technical_error" if failed else "compliant",
            "is_compliant": None if failed else True,
            "reason_code": "model_invalid_output"
            if failed
            else "requirement_satisfied",
            "metadata": {
                "executor_type": "program",
                "technical_error_internal": failed,
            },
        }
        if not failed:
            item.update(
                customer_display_facts=_admission_facts(), findings="入院记录在24小时内完成。"
            )
        return {
            "evaluation_results": [item],
            "token_usage": {
                "total_tokens": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
            },
            "luxian_0609_usage_observation_complete": True,
            "luxian_0609_usage_unknown_executor_keys": [],
        }

    service.evaluate_running_final_bundle_input = evaluate
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "load_luxian_0609_rules", lambda: [rule])
    monkeypatch.setattr(
        worker,
        "get_product_activation_service",
        lambda: SimpleNamespace(enforce=lambda: None),
    )

    async def provider():
        return service

    aggregate_service = CustomQCWorkspaceService()

    def aggregate():
        class Rows:
            def mappings(self):
                return self

            def all(self):
                return [copy.deepcopy(child.job) for child in children]

        class ReadSession:
            def execute(self, _statement):
                return Rows()

        with monkeypatch.context() as scoped:
            scoped.setattr(
                workspace_module,
                "_row_to_batch_job",
                lambda row, include_items=True: row,
            )
            return aggregate_service._aggregate_parent_job(ReadSession(), parent)

    class RouteWorkspace:
        def get_batch_job(self, *, job_id, created_by):
            assert (job_id, created_by) == (parent["id"], "tester")
            return aggregate()

        def _load_batch_job_canonical_items(self, *, job, allow_partial=False):
            return store.load_root_job_items(
                job=job,
                session_factory=lambda: Session(engine),
                allow_partial=allow_partial,
            )

    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", RouteWorkspace)

    async def route():
        return await qc_sichuan.get_workspace_batch_job(
            Request({"type": "http", "headers": []}),
            parent["id"],
            current_user={"id": "tester"},
        )

    try:
        for child in children:
            await worker.run_sichuan_workspace_batch_job(
                child.job["id"], workspace=child, qc_service_provider=provider
            )
        before = aggregate()
        assert before["status"] == "failed"
        assert (before["success_count"], before["failed_count"]) == (1, 1)
        assert (
            before["summary"]["completed_rule_count"],
            before["summary"]["failed_rule_count"],
        ) == (1, 1)
        before_route = (await route())["data"]
        assert len(before_route["items"]) == 1
        assert before_route["summary"]["failed_rule_count"] == 1
        assert before_route["failed_count"] == 1
        assert children[1].failed_records[0]["rule_id"] == rule_id
        assert before_route["summary"]["status_counts"] == {"compliant": 1}
        original_success = copy.deepcopy(children[0].job)
        failed_child = children[1]
        scope, failures = build_failed_rule_retry_scope(failed_child.job)
        assert scope["pending_count"] == 1 and scope["rule_ids"] == [rule_id]
        if independent:
            import hashlib
            import uuid
            from app.services import case_material_capture, validation_material_source
            from app.database import clinical_connection
            source_job = copy.deepcopy(failed_child.job)
            source_raw = json.dumps(source_job["filters"])
            source_hash = hashlib.sha256(source_raw.encode()).hexdigest()
            new_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"medqc:retry:v1:{source_job['id']}:{source_hash}"))
            retry_child = Workspace()
            retry_child.job = copy.deepcopy(source_job)
            retry_child.job.update(id=new_id, parent_job_id=None,
                                   status="queued", items=[], failed_records=[], summary={})
            retry_child.job["filters"]["failed_rule_retry"] = scope
            retry_child.job["filters"]["retry_lineage"] = {
                "schema_version": "qc-retry-lineage-v1", "source_filters_sha256": source_hash,
                "source_attempt": source_job["filters"].get("_lx0609_attempt_id") or "",
                "source_job_id": source_job["id"], "root_job_id": source_job["id"],
                "material_job_id": parent["id"], "attempt": 1, "trigger": "manual",
            }
            retry_child.job["_claim_filters_json"] = json.dumps(retry_child.job["filters"])
            related_jobs = {source_job["id"]: {**source_job, "_claim_filters_json": source_raw},
                            parent["id"]: parent, new_id: retry_child.job}
            monkeypatch.setattr(retry_child, "get_batch_job_for_processing", lambda *, job_id: related_jobs.get(job_id))
            material_calls = []
            def frozen_material(job_id, identity, *, retry, cancellation_check):
                material_calls.append((job_id, identity, retry))
                return None
            monkeypatch.setattr(case_material_capture, "obtain", frozen_material)
            monkeypatch.setattr(clinical_connection, "configured", lambda: True)
            monkeypatch.setattr(validation_material_source, "is_material_copy", lambda *_: False)
            attempt["retry"] = True
            await worker.run_sichuan_workspace_batch_job(
                retry_child.job["id"], workspace=retry_child, qc_service_provider=provider)
            assert failed_child.job == source_job
            assert children[0].job == original_success
            assert aggregate() == before
            assert (await route())["data"]["items"] == before_route["items"]
            assert len(retry_child.items) == int(recovered)
            assert retry_child.summary["completed_rule_count"] == int(recovered)
            assert retry_child.summary["failed_rule_count"] == int(not recovered)
            assert retry_child.summary["total_records"] == 1
            assert retry_child.summary["retry_recovered_count"] == int(recovered)
            assert material_calls == [(parent["id"], tuple(source_job["filters"]["record_refs"][0][key]
                for key in ("institute_id", "patient_id", "visit_id")), True)]
            assert calls == [("visit-001", (rule_id,)), ("visit-002", (rule_id,)), ("visit-002", (rule_id,))]
            assert observation_roots == [parent["id"], parent["id"], retry_child.job["id"]]
            return
        failed_child.job["filters"]["failed_rule_retry"] = scope
        failed_child.job.update(status="queued", failed_records=failures)
        attempt["retry"] = True
        await worker.run_sichuan_workspace_batch_job(
            failed_child.job["id"], workspace=failed_child, qc_service_provider=provider
        )
        assert children[0].job == original_success
        assert calls == [
            ("visit-001", (rule_id,)),
            ("visit-002", (rule_id,)),
            ("visit-002", (rule_id,)),
        ]
        after = aggregate()
        expected = 2 if recovered else 1
        assert after["status"] == ("completed" if recovered else "failed")
        assert (after["success_count"], after["failed_count"]) == (
            expected,
            2 - expected,
        )
        assert after["summary"]["completed_rule_count"] == expected
        assert after["summary"]["failed_rule_count"] == 2 - expected
        assert failed_child.summary["retry_recovered_count"] == int(recovered)
        assert failed_child.summary["retry_remaining_count"] == int(not recovered)
        projected = (await route())["data"]
        assert projected["summary"]["status_counts"] == {"compliant": expected}
        assert len(projected["items"]) == expected
        assert projected["summary"]["failed_rule_count"] == 2 - expected
        assert projected["failed_count"] == 2 - expected
        assert all(item["status"] == "compliant" for item in projected["items"])
        assert projected["items"][0] == before_route["items"][0]
        assert len(snapshots) == 3
    finally:
        engine.dispose()


def test_automatic_retry_successor_readonly_overlay_tracks_lifecycle_and_preserves_parent(
    monkeypatch,
) -> None:
    from datetime import datetime, timedelta, timezone
    import json
    import sqlalchemy as sa
    from sqlalchemy.orm import Session
    from app.routers import qc_sichuan
    from app.services import custom_qc_workspace_service as workspace_module
    from app.services.custom_qc_workspace_service import (
        CustomQCWorkspaceService,
        project_customer_safe_batch_job,
    )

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
        # 手动补跑任务不得覆盖 automatic_failed_rule_retry 状态。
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

        # 自动补跑入队后，原任务只读叠加为 queued，且响应头状态为 retrying。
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
        assert qc_sichuan._batch_job_status_for_header(queued_view) == "retrying"

        # 自动补跑完成后，原任务只读叠加为 completed + remaining_failure_count=0，安全投影保留白名单字段。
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

        # 列表接口同样生效，且安全投影保留新增零 PHI 字段。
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

        # 原任务数据库终态快照绝不被改写（preserve_terminal_job=True）。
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
