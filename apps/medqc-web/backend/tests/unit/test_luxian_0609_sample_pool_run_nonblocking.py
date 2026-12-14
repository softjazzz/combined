from __future__ import annotations

import asyncio
import logging
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.routers import qc_sample_pools


def _build_request() -> Request:
    req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/qc/sample-pools/pool-1/run",
            "headers": [],
        }
    )
    req.state.trace_id = "trace-nonblocking-test"
    return req


class _BlockingPoolServiceStub:
    def __init__(self, *, entered: threading.Event | None = None, release: threading.Event | None = None) -> None:
        self.entered = entered
        self.release = release
        self.thread_ids: List[int] = []
        self.updated_latest: Dict[str, Any] | None = None

    def get_pool(self, *, pool_id: str) -> Dict[str, Any] | None:
        self.thread_ids.append(threading.get_ident())
        if self.entered is not None and self.release is not None:
            self.entered.set()
            assert self.release.wait(2.0), "事件循环被 get_pool 同步查库阻塞"
        return {
            "id": pool_id,
            "name": "测试样本池",
            "scene": "running",
        }

    def inspect_run_selection(self, **_kwargs: Any) -> Dict[str, Any]:
        self.thread_ids.append(threading.get_ident())
        return {
            "ready": True,
            "reason_code": "ready",
            "selected_item_count": 1,
            "blocker_counts": {},
        }

    def get_runnable_items(self, **_kwargs: Any) -> List[Dict[str, Any]]:
        self.thread_ids.append(threading.get_ident())
        return [
            {
                "id": "item-1",
                "matched_institute_id": "INST-1",
                "matched_patient_id": "PAT-1",
                "matched_visit_id": "VIS-1",
                "candidate_rule_ids": ["LX0609-01-01-01"],
            }
        ]

    def update_pool_latest_job(self, *, pool_id: str, job_id: str, job_status: str) -> None:
        self.thread_ids.append(threading.get_ident())
        self.updated_latest = {"pool_id": pool_id, "job_id": job_id, "job_status": job_status}


class _BlockingWorkspaceStub:
    def __init__(
        self,
        *,
        entered: threading.Event | None = None,
        release: threading.Event | None = None,
        empty_scopes: set[str] | None = None,
    ) -> None:
        self.entered = entered
        self.release = release
        self.empty_scopes = set(empty_scopes or ())
        self.thread_ids: List[int] = []
        self.collect_scopes: List[str] = []
        self.created_jobs: List[Dict[str, Any]] = []

    def collect_records(self, *, scope: str, **_kwargs: Any) -> List[Dict[str, Any]]:
        self.thread_ids.append(threading.get_ident())
        self.collect_scopes.append(scope)
        if self.entered is not None and self.release is not None:
            self.entered.set()
            assert self.release.wait(2.0), "事件循环被 collect_records 同步查库阻塞"
        if scope in self.empty_scopes:
            return []
        return [
            {
                "institute_id": "INST-1",
                "patient_id": "PAT-1",
                "visit_id": "VIS-1",
                "scene": "running",
                "status": "in_hospital",
            }
        ]

    def create_batch_job(self, **kwargs: Any) -> Dict[str, Any]:
        self.thread_ids.append(threading.get_ident())
        job_id = f"job-{len(self.created_jobs) + 1}"
        job = {"id": job_id, "status": "queued", **kwargs}
        self.created_jobs.append(job)
        return job

    def update_parent_child_jobs(self, **kwargs: Any) -> Dict[str, Any]:
        self.thread_ids.append(threading.get_ident())
        return {"id": kwargs["parent_job_id"], "status": "queued"}


def _wire_common_stubs(monkeypatch: pytest.MonkeyPatch, pool_stub: Any, workspace_stub: Any) -> List[Any]:
    submitted: List[Any] = []
    monkeypatch.setenv("MEDQC_CLINICAL_SOURCE_MODE", "legacy_compat")
    monkeypatch.setattr(qc_sample_pools, "_service", lambda: pool_stub)
    monkeypatch.setattr(qc_sample_pools, "_workspace_service", lambda: workspace_stub)
    monkeypatch.setattr(qc_sample_pools, "_enforce_sample_pool_institute_access", lambda *_a, **_kw: None)
    monkeypatch.setattr(qc_sample_pools, "enforce_institute_access", lambda *_a, **_kw: None)
    monkeypatch.setattr(qc_sample_pools, "_find_recent_sample_validation_job", lambda **_kw: None)
    monkeypatch.setattr(qc_sample_pools, "assert_new_qc_task_dispatch_ready", lambda **_kw: None)
    monkeypatch.setattr(qc_sample_pools, "should_submit_detached_qc_task", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        qc_sample_pools,
        "submit_detached_task",
        lambda name, func, *args, **kwargs: submitted.append((name, args)) or SimpleNamespace(done=lambda: False),
    )
    monkeypatch.setattr(qc_sample_pools, "capture_catalog_snapshots_for_institutes", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        qc_sample_pools,
        "capture_luxian_0609_task_runtime",
        lambda *_a, **_kw: {
            "first_pass": {
                "model": "stub-model",
                "temperature": 0.2,
                "top_p": 0.9,
                "max_tokens": 16384,
            }
        },
    )

    async def _fake_load_config(**_kwargs: Any) -> Dict[str, Any]:
        return {"custom_parameters": {"execution_concurrency": {"max_parallel_records": 16}}}

    async def _fake_get_qc_service() -> Any:
        return SimpleNamespace()

    monkeypatch.setattr(qc_sample_pools.LLMConfigLoader, "load_config", staticmethod(_fake_load_config))
    monkeypatch.setattr(qc_sample_pools, "get_qc_service", _fake_get_qc_service)
    return submitted


@pytest.mark.asyncio
async def test_sample_pool_run_offloads_sync_db_stages_off_event_loop_and_logs_stage_timings(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    main_thread = threading.get_ident()
    stage1_entered = threading.Event()
    stage1_release = threading.Event()
    stage2_entered = threading.Event()
    stage2_release = threading.Event()

    pool_stub = _BlockingPoolServiceStub(entered=stage1_entered, release=stage1_release)
    workspace_stub = _BlockingWorkspaceStub(entered=stage2_entered, release=stage2_release)
    submitted = _wire_common_stubs(monkeypatch, pool_stub, workspace_stub)

    async def _concurrent_unblocker() -> List[str]:
        seen: List[str] = []
        for label, entered, release in (
            ("stage1", stage1_entered, stage1_release),
            ("stage2", stage2_entered, stage2_release),
        ):
            for _ in range(400):
                if entered.is_set():
                    seen.append(label)
                    release.set()
                    break
                await asyncio.sleep(0.002)
            else:
                pytest.fail(f"主事件循环被阻塞，无法响应并发协程（{label}）")
        return seen

    payload = qc_sample_pools.SamplePoolRunRequest(
        rule_set_key="luxian_0609_qc_v1",
        validation_mode="customer",
        selected_rule_ids=["LX0609-01-01-01"],
        sample_item_ids=["item-1"],
        record_refs=[{"institute_id": "INST-1", "patient_id": "PAT-1", "visit_id": "VIS-1"}],
        group_by_luxian_family=False,
    )

    with caplog.at_level(logging.INFO, logger=qc_sample_pools.__name__):
        resp, unblocked = await asyncio.gather(
            qc_sample_pools.run_sample_pool_intrinsic_validation(
                request=_build_request(),
                pool_id="pool-1",
                payload=payload,
                current_user={"id": "admin-1", "roles": ["admin"]},
            ),
            _concurrent_unblocker(),
        )

    assert unblocked == ["stage1", "stage2"]
    assert resp["success"] is True
    assert resp["data"]["job_id"] == "job-1"
    assert len(submitted) == 1
    assert pool_stub.thread_ids and all(tid != main_thread for tid in pool_stub.thread_ids)
    assert workspace_stub.thread_ids and all(tid != main_thread for tid in workspace_stub.thread_ids)

    timing_logs = [rec.getMessage() for rec in caplog.records if "sample_pool_run.stage_timing" in rec.getMessage()]
    assert len(timing_logs) == 1
    log_line = timing_logs[0]
    for field in (
        "selection_ms=",
        "llm_config_ms=",
        "collect_snapshot_ms=",
        "runtime_snapshot_ms=",
        "persist_dispatch_ms=",
        "total_admit_ms=",
    ):
        assert field in log_line
    assert "PAT-1" not in log_line and "VIS-1" not in log_line


@pytest.mark.asyncio
async def test_formal_fast_screen_full_preserves_strict_final_scope_without_all_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool_stub = _BlockingPoolServiceStub()
    workspace_stub = _BlockingWorkspaceStub(empty_scopes={"final"})
    _wire_common_stubs(monkeypatch, pool_stub, workspace_stub)

    payload = qc_sample_pools.SamplePoolRunRequest(
        validation_mode="formal_fast_screen_full",
        sample_item_ids=["item-1"],
        record_refs=[{"institute_id": "INST-1", "patient_id": "PAT-1", "visit_id": "VIS-1"}],
    )

    with pytest.raises(HTTPException) as exc_info:
        await qc_sample_pools.run_sample_pool_intrinsic_validation(
            request=_build_request(),
            pool_id="pool-1",
            payload=payload,
            current_user={"id": "admin-1", "roles": ["admin"]},
        )

    assert exc_info.value.status_code == 422
    assert "未同步为终末病历" in str(exc_info.value.detail)
    assert workspace_stub.collect_scopes == ["final"]


@pytest.mark.asyncio
async def test_customer_mode_preserves_running_to_all_scope_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool_stub = _BlockingPoolServiceStub()
    workspace_stub = _BlockingWorkspaceStub(empty_scopes={"running"})
    _wire_common_stubs(monkeypatch, pool_stub, workspace_stub)

    payload = qc_sample_pools.SamplePoolRunRequest(
        rule_set_key="luxian_0609_qc_v1",
        validation_mode="customer",
        selected_rule_ids=["LX0609-01-01-01"],
        sample_item_ids=["item-1"],
        record_refs=[{"institute_id": "INST-1", "patient_id": "PAT-1", "visit_id": "VIS-1"}],
        group_by_luxian_family=False,
    )

    resp = await qc_sample_pools.run_sample_pool_intrinsic_validation(
        request=_build_request(),
        pool_id="pool-1",
        payload=payload,
        current_user={"id": "admin-1", "roles": ["admin"]},
    )

    assert resp["success"] is True
    assert workspace_stub.collect_scopes == ["running", "all"]
    assert workspace_stub.created_jobs[0]["scope"] == "all"


@pytest.mark.asyncio
async def test_grouped_family_parent_child_creation_runs_off_event_loop_with_timing_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    main_thread = threading.get_ident()
    stage3_entered = threading.Event()
    stage3_release = threading.Event()

    pool_stub = _BlockingPoolServiceStub()

    class _Stage3BlockingWorkspace(_BlockingWorkspaceStub):
        def create_batch_job(self, **kwargs: Any) -> Dict[str, Any]:
            if not self.created_jobs:
                stage3_entered.set()
                assert stage3_release.wait(2.0), "事件循环被父子任务建单阻塞"
            return super().create_batch_job(**kwargs)

    workspace_stub = _Stage3BlockingWorkspace()
    submitted = _wire_common_stubs(monkeypatch, pool_stub, workspace_stub)

    async def _unblock_stage3() -> str:
        for _ in range(400):
            if stage3_entered.is_set():
                stage3_release.set()
                return "unblocked"
            await asyncio.sleep(0.002)
        pytest.fail("主事件循环被 Stage 3 建单阻塞")

    payload = qc_sample_pools.SamplePoolRunRequest(
        rule_set_key="luxian_0609_qc_v1",
        validation_mode="customer",
        selected_rule_ids=["LX0609-01-01-01", "LX0609-04-04-03"],
        sample_item_ids=["item-1"],
        record_refs=[{"institute_id": "INST-1", "patient_id": "PAT-1", "visit_id": "VIS-1"}],
        group_by_luxian_family=True,
    )

    with caplog.at_level(logging.INFO, logger=qc_sample_pools.__name__):
        resp, status = await asyncio.gather(
            qc_sample_pools.run_sample_pool_intrinsic_validation(
                request=_build_request(),
                pool_id="pool-1",
                payload=payload,
                current_user={"id": "admin-1", "roles": ["admin"]},
            ),
            _unblock_stage3(),
        )

    assert status == "unblocked"
    assert resp["success"] is True
    assert resp["data"]["job_kind"] == "parent"
    assert len(resp["data"]["child_job_ids"]) == 2
    assert len(submitted) == 2
    assert all(tid != main_thread for tid in workspace_stub.thread_ids)
    timing_logs = [rec.getMessage() for rec in caplog.records if "sample_pool_run.stage_timing" in rec.getMessage()]
    assert len(timing_logs) == 1
    assert "job_kind=parent" in timing_logs[0]


@pytest.mark.asyncio
async def test_concurrent_identical_requests_deduplicate_and_dispatch_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool_stub = _BlockingPoolServiceStub()
    persisted_jobs: List[Dict[str, Any]] = []
    persisted_lock = threading.Lock()
    both_entered_stage3 = threading.Barrier(2, timeout=2.0)

    class _SlowCreateWorkspace(_BlockingWorkspaceStub):
        def create_batch_job(self, **kwargs: Any) -> Dict[str, Any]:
            # 模拟查重后建单耗时，若无范围锁，并发请求必然在此窗口同时建单。
            time.sleep(0.08)
            job = super().create_batch_job(**kwargs)
            with persisted_lock:
                persisted_jobs.append(job)
            return job

    workspace_stub = _SlowCreateWorkspace()
    submitted = _wire_common_stubs(monkeypatch, pool_stub, workspace_stub)

    orig_build_hash = qc_sample_pools.build_sample_validation_execution_scope_hash

    def _synced_build_hash(*args: Any, **kwargs: Any) -> str:
        digest = orig_build_hash(*args, **kwargs)
        # 强制两个并发请求在同一时刻抵达查重/建单临界区。
        both_entered_stage3.wait()
        return digest

    def _lookup_recent_job(*, created_by: str, execution_scope_hash: str, **_kwargs: Any) -> Dict[str, Any] | None:
        with persisted_lock:
            for job in persisted_jobs:
                filters = job.get("filters") or {}
                if (
                    str(job.get("created_by") or "") == str(created_by)
                    and str(filters.get("execution_scope_hash") or "") == str(execution_scope_hash)
                ):
                    return job
        return None

    monkeypatch.setattr(qc_sample_pools, "build_sample_validation_execution_scope_hash", _synced_build_hash)
    monkeypatch.setattr(qc_sample_pools, "_find_recent_sample_validation_job", _lookup_recent_job)

    payload = qc_sample_pools.SamplePoolRunRequest(
        rule_set_key="luxian_0609_qc_v1",
        validation_mode="customer",
        selected_rule_ids=["LX0609-01-01-01"],
        sample_item_ids=["item-1"],
        record_refs=[{"institute_id": "INST-1", "patient_id": "PAT-1", "visit_id": "VIS-1"}],
        group_by_luxian_family=False,
    )

    resp_a, resp_b = await asyncio.gather(
        qc_sample_pools.run_sample_pool_intrinsic_validation(
            request=_build_request(),
            pool_id="pool-1",
            payload=payload,
            current_user={"id": "admin-1", "roles": ["admin"]},
        ),
        qc_sample_pools.run_sample_pool_intrinsic_validation(
            request=_build_request(),
            pool_id="pool-1",
            payload=payload,
            current_user={"id": "admin-1", "roles": ["admin"]},
        ),
    )

    assert resp_a["success"] is True and resp_b["success"] is True
    assert resp_a["data"]["execution_scope_hash"] == resp_b["data"]["execution_scope_hash"]
    assert resp_a["data"]["job_id"] == resp_b["data"]["job_id"] == "job-1"
    assert sorted([bool(resp_a["data"]["deduplicated"]), bool(resp_b["data"]["deduplicated"])]) == [False, True]
    assert len(workspace_stub.created_jobs) == 1
    assert len(submitted) == 1
    assert qc_sample_pools._SAMPLE_RUN_DEDUP_LOCKS == {}


@pytest.mark.asyncio
async def test_concurrent_different_scopes_still_execute_in_parallel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool_stub = _BlockingPoolServiceStub()
    parallel_barrier = threading.Barrier(2, timeout=2.0)

    class _ParallelBarrierWorkspace(_BlockingWorkspaceStub):
        def create_batch_job(self, **kwargs: Any) -> Dict[str, Any]:
            # 若范围锁误做成全局锁，两路不同范围请求会在此死锁超时。
            parallel_barrier.wait()
            return super().create_batch_job(**kwargs)

    workspace_stub = _ParallelBarrierWorkspace()
    submitted = _wire_common_stubs(monkeypatch, pool_stub, workspace_stub)

    payload_a = qc_sample_pools.SamplePoolRunRequest(
        rule_set_key="luxian_0609_qc_v1",
        validation_mode="customer",
        selected_rule_ids=["LX0609-01-01-01"],
        sample_item_ids=["item-1"],
        record_refs=[{"institute_id": "INST-1", "patient_id": "PAT-1", "visit_id": "VIS-1"}],
        group_by_luxian_family=False,
    )
    payload_b = qc_sample_pools.SamplePoolRunRequest(
        rule_set_key="luxian_0609_qc_v1",
        validation_mode="customer",
        selected_rule_ids=["LX0609-04-04-03"],
        sample_item_ids=["item-1"],
        record_refs=[{"institute_id": "INST-1", "patient_id": "PAT-1", "visit_id": "VIS-1"}],
        group_by_luxian_family=False,
    )

    resp_a, resp_b = await asyncio.gather(
        qc_sample_pools.run_sample_pool_intrinsic_validation(
            request=_build_request(),
            pool_id="pool-1",
            payload=payload_a,
            current_user={"id": "admin-1", "roles": ["admin"]},
        ),
        qc_sample_pools.run_sample_pool_intrinsic_validation(
            request=_build_request(),
            pool_id="pool-1",
            payload=payload_b,
            current_user={"id": "admin-1", "roles": ["admin"]},
        ),
    )

    assert resp_a["data"]["job_id"] != resp_b["data"]["job_id"]
    assert resp_a["data"]["deduplicated"] is False
    assert resp_b["data"]["deduplicated"] is False
    assert len(submitted) == 2
    assert qc_sample_pools._SAMPLE_RUN_DEDUP_LOCKS == {}


@pytest.mark.asyncio
async def test_formal_fast_screen_full_rejects_partial_final_match_while_customer_allows_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    two_items = [
        {
            "id": "item-1",
            "matched_institute_id": "INST-1",
            "matched_patient_id": "PAT-1",
            "matched_visit_id": "VIS-1",
            "candidate_rule_ids": ["LX0609-01-01-01"],
        },
        {
            "id": "item-2",
            "matched_institute_id": "INST-1",
            "matched_patient_id": "PAT-2",
            "matched_visit_id": "VIS-2",
            "candidate_rule_ids": ["LX0609-01-01-01"],
        },
    ]
    two_records = [
        {
            "institute_id": "INST-1",
            "patient_id": "PAT-1",
            "visit_id": "VIS-1",
            "scene": "final",
            "status": "discharged",
        },
        {
            "institute_id": "INST-1",
            "patient_id": "PAT-2",
            "visit_id": "VIS-2",
            "scene": "running",
            "status": "in_hospital",
        },
    ]

    class _TwoItemPoolStub(_BlockingPoolServiceStub):
        def get_runnable_items(self, **_kwargs: Any) -> List[Dict[str, Any]]:
            return list(two_items)

    class _PartialMatchWorkspaceStub(_BlockingWorkspaceStub):
        def collect_records(self, *, scope: str, **_kwargs: Any) -> List[Dict[str, Any]]:
            self.collect_scopes.append(scope)
            if scope in {"final", "running"}:
                return [two_records[0]]
            return list(two_records)

    # 1. 正式终末模式：两份选中仅一份在 final 命中，必须直接 422 拒绝，禁止回退 scope=all
    formal_pool = _TwoItemPoolStub()
    formal_workspace = _PartialMatchWorkspaceStub()
    _wire_common_stubs(monkeypatch, formal_pool, formal_workspace)

    formal_payload = qc_sample_pools.SamplePoolRunRequest(
        validation_mode="formal_fast_screen_full",
        sample_item_ids=["item-1", "item-2"],
        record_refs=[
            {"institute_id": "INST-1", "patient_id": "PAT-1", "visit_id": "VIS-1"},
            {"institute_id": "INST-1", "patient_id": "PAT-2", "visit_id": "VIS-2"},
        ],
    )
    with pytest.raises(HTTPException) as exc_info:
        await qc_sample_pools.run_sample_pool_intrinsic_validation(
            request=_build_request(),
            pool_id="pool-1",
            payload=formal_payload,
            current_user={"id": "admin-1", "roles": ["admin"]},
        )

    assert exc_info.value.status_code == 422
    assert "未同步为终末病历" in str(exc_info.value.detail)
    assert formal_workspace.collect_scopes == ["final"]
    assert formal_workspace.created_jobs == []

    # 2. 客户样本模式：两份选中仅一份在 running 命中，仍允许回退 scope=all 覆盖全部 2 份
    customer_pool = _TwoItemPoolStub()
    customer_workspace = _PartialMatchWorkspaceStub()
    _wire_common_stubs(monkeypatch, customer_pool, customer_workspace)

    customer_payload = qc_sample_pools.SamplePoolRunRequest(
        rule_set_key="luxian_0609_qc_v1",
        validation_mode="customer",
        selected_rule_ids=["LX0609-01-01-01"],
        sample_item_ids=["item-1", "item-2"],
        record_refs=[
            {"institute_id": "INST-1", "patient_id": "PAT-1", "visit_id": "VIS-1"},
            {"institute_id": "INST-1", "patient_id": "PAT-2", "visit_id": "VIS-2"},
        ],
        group_by_luxian_family=False,
    )
    resp = await qc_sample_pools.run_sample_pool_intrinsic_validation(
        request=_build_request(),
        pool_id="pool-1",
        payload=customer_payload,
        current_user={"id": "admin-1", "roles": ["admin"]},
    )

    assert resp["success"] is True
    assert customer_workspace.collect_scopes == ["running", "all"]
    assert customer_workspace.created_jobs[0]["scope"] == "all"
    assert resp["data"]["record_count"] == 2


