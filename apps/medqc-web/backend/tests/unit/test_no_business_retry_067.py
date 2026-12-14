"""无业务补跑架构（067 schema 不变）永久回归测试。

覆盖范围：
1. 历史补跑链只读读回（control / identity / empty / fingerprint / pending / two），
   确保详情、最新单病例、任务项查询与科室缺陷统计四条读路径完全一致，且零数据库写操作；
2. 列表与概览分页并发竞态（单行取消与多行 page_size=1 取消屏障），
   确保过滤条件下不泄漏状态已变更的行且不丢行；
3. 新任务单次执行契约：旧 /retry 接口返回 404、单次部分失败不自动补跑、
   独立重跑（Run1 完整 -> Run2 部分失败）读回与上一次有效结果指针、
   单次运行重复规则冲突拒绝、以及新任务科室统计不走历史多轮链路回溯。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.routers import custom_qc as custom_qc_router
from app.routers import qc_analytics as qc_analytics_router
from app.routers import qc_sichuan as qc_sichuan_router
from app.services import custom_qc_workspace_service as workspace_module
from app.services.case_identity import CaseRef
from app.services.custom_qc_workspace_service import CustomQCWorkspaceService
from app.services.material_job_lineage import retry_successor_id
from app.services.qc_workspace.canonical_result_store import keyed_ref
from app.services.qc_workspace.evaluation_items_store import (
    create_qc_evaluation_items_table,
    sync_job_evaluation_items_if_ready,
)

REF = CaseRef("TEST-INST", "PAT-001", "VISIT-001")
RULES = ("LX0609-01-01-01", "LX0609-01-02-01", "LX0609-02-01-01")
RULE_SET_KEY = workspace_module.LUXIAN_0609_RULE_SET_KEY
FINGERPRINT_OK = "a" * 64
FINGERPRINT_TAMPERED = "b" * 64


def _make_item(
    rule_id: str,
    *,
    ref: CaseRef = REF,
    status: str = "data_gap",
    fingerprint: str = FINGERPRINT_OK,
    material_job_id: str = "root",
) -> dict[str, Any]:
    return {
        **ref.as_dict(),
        "record_id": ref.visit_id,
        "record_key": ref.as_key(),
        "rule_id": rule_id,
        "rule_code": rule_id,
        "rule_name": rule_id,
        "status": status,
        "result_status": status,
        "display_status": status,
        "is_compliant": True if status == "compliant" else (False if status == "non_compliant" else None),
        "schema_version": "lx0609-customer-result-v2",
        "rule_version": "2026-06-09",
        "reason_code": "source_empty" if status == "data_gap" else ("requirement_violated" if status == "non_compliant" else "requirement_satisfied"),
        "findings": f"合成结论-{rule_id}-{status}",
        "conclusion": f"合成结论-{rule_id}-{status}",
        "suggestion": "请核查病历记录" if status == "non_compliant" else "无",
        "evidence": (
            [{"source_type": "admission_record", "quote": "入院记录与首次病程时间核对异常"}]
            if status == "non_compliant"
            else []
        ),
        "criterion_results": (
            [
                {
                    "criterion_id": "admission_timeliness_check",
                    "kind": "timeliness",
                    "status": "failed",
                    "reason_code": "threshold_exceeded",
                    "detail": "记录完成时间超过规则阈值",
                }
            ]
            if status == "non_compliant"
            else []
        ),
        "case_material_fingerprint": fingerprint,
        "material_job_id": material_job_id,
    }


def _make_failure(
    rule_id: str,
    *,
    ref: CaseRef = REF,
    drop_visit_id: bool = False,
) -> dict[str, Any]:
    row = {
        **ref.as_dict(),
        "record_id": ref.visit_id,
        "record_key": ref.as_key(),
        "rule_id": rule_id,
        "rule_code": rule_id,
        "rule_name": rule_id,
        "error_phase": "result_status",
        "reason_code": "model_invalid_output",
        "error_category": "model_output",
        "retryable": False,
    }
    if drop_visit_id:
        row.pop("visit_id", None)
    return row


@pytest.fixture
def isolated_067_workspace(monkeypatch: pytest.MonkeyPatch):
    engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    monkeypatch.setattr(workspace_module, "engine", engine)
    monkeypatch.setattr(workspace_module, "_draft_schema", lambda: None)
    monkeypatch.setattr(workspace_module, "_session", lambda: Session(engine))
    workspace_module._drafts_table.cache_clear()
    workspace_module._batch_jobs_table.cache_clear()
    workspace_module._record_result_envelopes_table.cache_clear()

    service = CustomQCWorkspaceService()
    service._draft_table.metadata.create_all(engine)
    service._batch_job_table.metadata.create_all(engine)
    service._record_result_envelope_table.metadata.create_all(engine)
    create_qc_evaluation_items_table(engine)

    # 同步指向同一隔离引擎，供 qc_analytics 路由使用。
    from sqlalchemy.orm import sessionmaker
    from app.database import connection as db_conn
    from app.services.qc_workspace import evaluation_items_store as eval_store

    monkeypatch.setattr(eval_store, "engine", engine, raising=False)
    monkeypatch.setattr(db_conn, "SessionLocal", sessionmaker(bind=engine))

    try:
        yield service, engine
    finally:
        workspace_module._drafts_table.cache_clear()
        workspace_module._batch_jobs_table.cache_clear()
        workspace_module._record_result_envelopes_table.cache_clear()
        engine.dispose()


def _base_filters(rule_ids: tuple[str, ...] = RULES, **extra: Any) -> dict[str, Any]:
    return {
        "rule_set_key": RULE_SET_KEY,
        "rule_set_version": "2026-06-09",
        "rule_versions": {r: "2026-06-09" for r in rule_ids},
        "rule_ids": list(rule_ids),
        "selected_rule_ids": list(rule_ids),
        "scoped_customer_rule_ids": list(rule_ids),
        "record_refs": [REF.as_dict()],
        "record_rule_map": {REF.as_key(): list(rule_ids)},
        **extra,
    }


def _insert_batch_job(
    service: CustomQCWorkspaceService,
    engine: sa.Engine,
    *,
    job_id: str,
    status: str,
    filters: dict[str, Any],
    summary: dict[str, Any],
    items: list[dict[str, Any]],
    failed_records: list[dict[str, Any]],
    created_at: datetime,
    created_by: str = "owner",
) -> None:
    with Session(engine) as session:
        session.execute(
            service._batch_job_table.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                rule_code="SC-BATCH",
                rule_name="合成质控批次",
                scene="final",
                scope="final",
                status=status,
                filters_json=json.dumps(filters, ensure_ascii=False),
                record_ids_json=json.dumps([REF.visit_id]),
                summary_json=json.dumps(summary, ensure_ascii=False),
                items_json=json.dumps(items, ensure_ascii=False),
                failed_records_json=json.dumps(failed_records, ensure_ascii=False),
                created_by=created_by,
                created_at=created_at,
                updated_at=created_at,
                finished_at=created_at if status in {"completed", "failed", "canceled"} else None,
                total_records=1,
                success_count=1 if status == "completed" else 0,
                failed_count=0 if status == "completed" else 1,
                issue_records=0,
                compliant_records=0,
                total_tokens=0,
                total_processing_time=0.1,
                job_kind="leaf",
                parent_job_id=None,
                child_job_ids_json="[]",
                child_summary_json="{}",
            )
        )
        session.commit()


def _insert_envelope(
    service: CustomQCWorkspaceService,
    engine: sa.Engine,
    *,
    envelope_id: str,
    root_job_id: str,
    source_job_id: str,
    items: list[dict[str, Any]],
    created_at: datetime,
    created_by: str = "owner",
) -> None:
    from app.core.settings import get_settings

    hmac_key = get_settings().JWT_SECRET
    rec_ref = keyed_ref("rec", REF.as_key(), hmac_key=hmac_key)
    env_items = [
        service._envelope_item_from_rule_result(it, hmac_key=hmac_key)
        for it in items
    ]
    payload = {
        "schema_version": "lx0609-record-result-envelope-v1",
        "delivery_mode": "canonical_straight_through",
        "job_id": source_job_id,
        "root_job_id": root_job_id,
        "record_id": REF.visit_id,
        "record_ref": rec_ref,
        "rule_set_key": RULE_SET_KEY,
        "rule_set_version": "2026-06-09",
        "items": env_items,
    }
    with Session(engine) as session:
        session.execute(
            service._record_result_envelope_table.insert().values(
                id=envelope_id,
                job_id=source_job_id,
                root_job_id=root_job_id,
                created_by=created_by,
                record_id=REF.visit_id,
                institute_id=REF.institute_id,
                patient_id=REF.patient_id,
                visit_id=REF.visit_id,
                rule_set_key=RULE_SET_KEY,
                rule_set_version="2026-06-09",
                envelope_json=json.dumps(payload, ensure_ascii=False),
                result_count=len(env_items),
                created_at=created_at,
                updated_at=created_at,
            )
        )
        session.commit()


def _sync_eval_items(
    engine: sa.Engine,
    *,
    job_id: str,
    root_job_id: str,
    items: list[dict[str, Any]],
    failed_records: list[dict[str, Any]],
    evaluated_at: datetime,
) -> None:
    with Session(engine) as session:
        sync_job_evaluation_items_if_ready(
            session,
            job_id=job_id,
            root_job_id=root_job_id,
            scene="final",
            rule_set_key=RULE_SET_KEY,
            rule_set_version="2026-06-09",
            fallback_rule_code="SC-BATCH",
            items=items,
            failed_records=failed_records,
            evaluated_at=evaluated_at,
        )
        session.commit()


def _seed_legacy_retry_chain(
    service: CustomQCWorkspaceService,
    engine: sa.Engine,
    mode: str,
) -> None:
    """按 067 表结构写入历史独立补跑链（control / identity / empty / fingerprint / pending / two）。"""
    t0 = datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)
    root_items = [_make_item(RULES[0])]
    if mode == "empty":
        root_failures: list[dict[str, Any]] = []
    elif mode == "identity":
        root_failures = [_make_failure(r, drop_visit_id=True) for r in RULES[1:]]
    else:
        root_failures = [_make_failure(r) for r in RULES[1:]]

    root_attempt_id = "attempt-root-0001"
    root_filters = _base_filters(
        RULES,
        **{
            workspace_module.LX0609_ATTEMPT_FILTER_KEY: root_attempt_id,
            "case_material_manifest": {
                REF.as_key(): {
                    "case_material_fingerprint": FINGERPRINT_OK,
                    "material_job_id": "root",
                }
            },
        },
    )
    root_filters_sha = hashlib.sha256(
        json.dumps(root_filters, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    _insert_batch_job(
        service,
        engine,
        job_id="root",
        status="failed",
        filters=root_filters,
        summary={
            "execution_status": "partial_failed",
            "frozen_rule_versions": {r: "2026-06-09" for r in RULES},
            "total_records": 1,
            "complete_record_count": 0,
            "partial_record_count": 1,
            "completed_rule_count": 1,
            "executable_result_count": 1,
            "failed_rule_count": len(root_failures),
            "rule_count": 3,
            "execution_rule_count": 3,
            "rule_results": [],
        },
        items=root_items,
        failed_records=root_failures,
        created_at=t0,
    )
    _sync_eval_items(
        engine,
        job_id="root",
        root_job_id="root",
        items=root_items,
        failed_records=[],
        evaluated_at=t0,
    )

    root_row_for_id = {
        "id": "root",
        "filters_json": json.dumps(root_filters, ensure_ascii=False),
    }
    retry1_id = retry_successor_id(root_row_for_id)

    # 历史补跑子任务 1
    retry1_attempt_id = "attempt-retry-0001"
    retry1_lineage = {
        "schema_version": "qc-retry-lineage-v1",
        "root_job_id": "root",
        "source_job_id": "root",
        "material_job_id": "root",
        "source_attempt": root_attempt_id,
        "source_filters_sha256": root_filters_sha,
        "attempt": 1,
        "trigger": "manual",
        "scope_kind": "failed_rules",
    }
    retry1_scope = {
        "schema_version": "failed-rule-retry-v1",
        "attempt": 1,
        "record_refs": [REF.as_dict()],
        "rule_ids": list(RULES[1:]),
        "record_rule_map": {REF.as_key(): list(RULES[1:])},
        "pending_count": 2,
    }
    retry1_filters = _base_filters(
        RULES[1:],
        **{
            workspace_module.LX0609_ATTEMPT_FILTER_KEY: retry1_attempt_id,
            "retry_lineage": retry1_lineage,
            "failed_rule_retry": retry1_scope,
            "material_origin": {"material_job_id": "root", "root_job_id": "root"},
        },
    )
    retry1_filters_json = json.dumps(retry1_filters, ensure_ascii=False)
    retry1_filters_sha = hashlib.sha256(retry1_filters_json.encode("utf-8")).hexdigest()
    retry2_id = retry_successor_id({"id": retry1_id, "filters_json": retry1_filters_json})
    if mode == "pending":
        _insert_batch_job(
            service,
            engine,
            job_id=retry1_id,
            status="queued",
            filters=retry1_filters,
            summary={"execution_status": "queued", "total_records": 1, "completed_rule_count": 0, "failed_rule_count": 0},
            items=[],
            failed_records=[],
            created_at=t0 + timedelta(seconds=10),
        )
        return

    if mode == "two":
        r1_items = [_make_item(RULES[1])]
        r1_failures = [_make_failure(RULES[2])]
        _insert_batch_job(
            service,
            engine,
            job_id=retry1_id,
            status="failed",
            filters=retry1_filters,
            summary={
                "execution_status": "partial_failed",
                "frozen_rule_versions": {r: "2026-06-09" for r in RULES[1:]},
                "total_records": 1,
                "completed_rule_count": 1,
                "executable_result_count": 1,
                "failed_rule_count": 1,
            },
            items=r1_items,
            failed_records=r1_failures,
            created_at=t0 + timedelta(seconds=10),
        )
        _sync_eval_items(
            engine,
            job_id=retry1_id,
            root_job_id="root",
            items=r1_items,
            failed_records=[],
            evaluated_at=t0 + timedelta(seconds=10),
        )

        r2_items = [_make_item(RULES[2])]
        r2_filters = _base_filters(
            (RULES[2],),
            **{
                workspace_module.LX0609_ATTEMPT_FILTER_KEY: "attempt-retry-0002",
                "retry_lineage": {
                    "schema_version": "qc-retry-lineage-v1",
                    "root_job_id": "root",
                    "source_job_id": retry1_id,
                    "material_job_id": "root",
                    "source_attempt": retry1_attempt_id,
                    "source_filters_sha256": retry1_filters_sha,
                    "attempt": 2,
                    "trigger": "manual",
                    "scope_kind": "failed_rules",
                },
                "failed_rule_retry": {
                    "schema_version": "failed-rule-retry-v1",
                    "attempt": 2,
                    "record_refs": [REF.as_dict()],
                    "rule_ids": [RULES[2]],
                    "record_rule_map": {REF.as_key(): [RULES[2]]},
                    "pending_count": 1,
                },
                "material_origin": {"material_job_id": "root", "root_job_id": "root"},
            },
        )
        _insert_batch_job(
            service,
            engine,
            job_id=retry2_id,
            status="completed",
            filters=r2_filters,
            summary={
                "execution_status": "completed",
                "frozen_rule_versions": {RULES[2]: "2026-06-09"},
                "total_records": 1,
                "completed_rule_count": 1,
                "executable_result_count": 1,
                "failed_rule_count": 0,
            },
            items=r2_items,
            failed_records=[],
            created_at=t0 + timedelta(seconds=20),
        )
        _sync_eval_items(
            engine,
            job_id=retry2_id,
            root_job_id="root",
            items=r2_items,
            failed_records=[],
            evaluated_at=t0 + timedelta(seconds=20),
        )
        _insert_envelope(
            service,
            engine,
            envelope_id="env-two",
            root_job_id="root",
            source_job_id=retry2_id,
            items=[_make_item(r) for r in RULES],
            created_at=t0 + timedelta(seconds=20),
        )
        return

    # control / identity / empty / fingerprint：单跳历史补跑 completed 且已写 3 条信封
    fp = FINGERPRINT_TAMPERED if mode == "fingerprint" else FINGERPRINT_OK
    r1_items = [_make_item(RULES[1], fingerprint=fp), _make_item(RULES[2], fingerprint=FINGERPRINT_OK)]
    _insert_batch_job(
        service,
        engine,
        job_id=retry1_id,
        status="completed",
        filters=retry1_filters,
        summary={
            "execution_status": "completed",
            "frozen_rule_versions": {r: "2026-06-09" for r in RULES[1:]},
            "total_records": 1,
            "completed_rule_count": 2,
            "executable_result_count": 2,
            "failed_rule_count": 0,
        },
        items=r1_items,
        failed_records=[],
        created_at=t0 + timedelta(seconds=10),
    )
    _sync_eval_items(
        engine,
        job_id=retry1_id,
        root_job_id="root",
        items=r1_items,
        failed_records=[],
        evaluated_at=t0 + timedelta(seconds=10),
    )
    # 模拟历史补跑曾晋升写入完整 3 项信封，检验读回在 identity/empty/fingerprint 下仍必须拒绝采信。
    _insert_envelope(
        service,
        engine,
        envelope_id=f"env-{mode}",
        root_job_id="root",
        source_job_id=retry1_id,
        items=[_make_item(RULES[0]), *r1_items],
        created_at=t0 + timedelta(seconds=10),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_count", "expected_complete", "expected_error"),
    [
        ("control", 3, True, None),
        ("identity", 1, False, "retry_result_scope_mismatch"),
        ("empty", 1, False, "retry_result_scope_mismatch"),
        ("fingerprint", 1, False, "retry_material_identity_mismatch"),
        ("pending", 1, False, None),
        ("two", 3, True, None),
    ],
)
async def test_legacy_retry_chain_all_four_read_paths_agree_and_zero_db_writes(
    isolated_067_workspace,
    mode: str,
    expected_count: int,
    expected_complete: bool,
    expected_error: str | None,
) -> None:
    service, engine = isolated_067_workspace
    _seed_legacy_retry_chain(service, engine, mode)

    writes: list[str] = []

    def _track_writes(_conn, _cursor, statement, _params, _ctx, _execmany):
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if head in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            writes.append(statement)

    sa.event.listen(engine, "before_cursor_execute", _track_writes)
    try:
        root = service.get_batch_job(job_id="root", created_by="owner")
        latest = service.build_latest_single_record_result_dto(**REF.as_dict())

        app = FastAPI()
        app.include_router(qc_analytics_router.router)
        user = {
            "id": "owner",
            "role": "qc_manager",
            "roles": ["qc_manager"],
            "institute_id": REF.institute_id,
        }
        app.dependency_overrides[qc_analytics_router.get_current_user] = lambda: user

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            items_resp = await client.get(f"{qc_analytics_router.router.prefix}/jobs/root/items")
            dep_resp = await client.get(f"{qc_analytics_router.router.prefix}/departments/defect-summary")

        assert items_resp.status_code == 200
        assert dep_resp.status_code == 200
        job_items_count = len(items_resp.json()["data"]["items"])
        dep_total = sum(g["total_items"] for g in dep_resp.json()["data"]["groups"])

        assert len(root["items"]) == expected_count
        assert len(latest["items"]) == expected_count
        assert job_items_count == expected_count
        assert dep_total == expected_count
        assert latest["is_complete"] is expected_complete
        assert root["summary"].get("retry_result_error") == expected_error
        assert writes == [], f"历史只读查询产生了非法写操作: {writes}"
    finally:
        sa.event.remove(engine, "before_cursor_execute", _track_writes)


@pytest.mark.parametrize("view", ["list_batch_jobs", "list_batch_job_overviews"])
@pytest.mark.parametrize("transition", [False, True])
def test_list_pagination_snapshot_consistency_single_row_cancel(
    isolated_067_workspace,
    monkeypatch: pytest.MonkeyPatch,
    view: str,
    transition: bool,
) -> None:
    service, engine = isolated_067_workspace
    t0 = datetime(2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc)
    _insert_batch_job(
        service,
        engine,
        job_id="queued-single",
        status="queued",
        filters=_base_filters(),
        summary={"execution_status": "queued", "total_records": 1},
        items=[],
        failed_records=[],
        created_at=t0,
    )

    original = service._select_list_page_ids
    fired = False

    def _select_with_cancel(*args: Any, **kwargs: Any):
        nonlocal fired
        result = original(*args, **kwargs)
        if transition and not fired and "queued-single" in result[0]:
            fired = True
            canceled = service.cancel_batch_job(job_id="queued-single", created_by="owner")
            assert canceled is not None and canceled["status"] == "canceled"
        return result

    monkeypatch.setattr(service, "_select_list_page_ids", _select_with_cancel)
    page = getattr(service, view)(created_by="owner", status="queued", page=1, page_size=10)

    assert len(page.items) == page.total
    assert all(row["status"] == "queued" for row in page.items)
    assert page.total == (0 if transition else 1)


@pytest.mark.parametrize("view", ["list_batch_jobs", "list_batch_job_overviews"])
def test_list_pagination_multi_row_cancel_barrier_returns_remaining_row_without_drop(
    isolated_067_workspace,
    monkeypatch: pytest.MonkeyPatch,
    view: str,
) -> None:
    """确定性双行取消屏障：page_size=1 时首行在选页与水合间被取消，重快照必须稳定返回次行而非空页或 canceled。"""
    service, engine = isolated_067_workspace
    t0 = datetime(2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc)
    _insert_batch_job(
        service,
        engine,
        job_id="queued-older",
        status="queued",
        filters=_base_filters(),
        summary={"execution_status": "queued", "total_records": 1},
        items=[],
        failed_records=[],
        created_at=t0,
    )
    _insert_batch_job(
        service,
        engine,
        job_id="queued-newer",
        status="queued",
        filters=_base_filters(),
        summary={"execution_status": "queued", "total_records": 1},
        items=[],
        failed_records=[],
        created_at=t0 + timedelta(seconds=5),
    )

    original = service._select_list_page_ids
    fired = False

    def _select_with_barrier(*args: Any, **kwargs: Any):
        nonlocal fired
        result = original(*args, **kwargs)
        if not fired and result[0] == ["queued-newer"]:
            fired = True
            canceled = service.cancel_batch_job(job_id="queued-newer", created_by="owner")
            assert canceled is not None and canceled["status"] == "canceled"
        return result

    monkeypatch.setattr(service, "_select_list_page_ids", _select_with_barrier)
    page = getattr(service, view)(created_by="owner", status="queued", page=1, page_size=1)

    assert fired is True
    assert page.total == 1
    assert [row["id"] for row in page.items] == ["queued-older"]
    assert all(row["status"] == "queued" for row in page.items)


@pytest.mark.asyncio
async def test_deleted_retry_endpoints_return_404_for_legacy_clients() -> None:
    app = FastAPI()
    app.include_router(qc_sichuan_router.router)
    app.include_router(custom_qc_router.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        r1 = await client.post("/api/v1/qc/sichuan/workspace/batch-jobs/job-1/retry")
        r2 = await client.post("/api/v1/custom-qc/workspace/batch-jobs/job-1/retry")
    assert r1.status_code == 404
    assert r2.status_code == 404


def test_single_run_duplicate_rule_conflict_is_rejected(isolated_067_workspace) -> None:
    service, engine = isolated_067_workspace
    t0 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
    _insert_batch_job(
        service,
        engine,
        job_id="dup-job",
        status="running",
        filters=_base_filters(),
        summary={"execution_status": "running", "total_records": 1},
        items=[],
        failed_records=[],
        created_at=t0,
    )
    dup_items = [
        _make_item(RULES[0], status="compliant", material_job_id="dup-job"),
        _make_item(RULES[0], status="non_compliant", material_job_id="dup-job"),
    ]
    with pytest.raises(ValueError, match="duplicate_rule_result_in_single_run"):
        service.complete_batch_job(
            job_id="dup-job",
            summary={"execution_status": "completed", "total_records": 1, "success_count": 1},
            items=dup_items,
            failed_records=[],
        )


@pytest.mark.asyncio
async def test_new_independent_rerun_and_single_run_analytics_fast_path(
    isolated_067_workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run1 完整 -> Run2 部分失败：Run1 保持不可变，latest 指向 Run2 并提供上一轮完整指针，且科室统计不触发历史链路回溯。"""
    service, engine = isolated_067_workspace
    t1 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 12, 11, 0, 0, tzinfo=timezone.utc)
    rerun_rules = ("LX0609-06-01-04", "LX0609-06-01-05", "LX0609-06-03-05")

    # Run1：完整，1 条确定问题 + 2 条合规
    r1_items = [
        _make_item(rerun_rules[0], status="non_compliant", material_job_id="run-1"),
        _make_item(rerun_rules[1], status="compliant", material_job_id="run-1"),
        _make_item(rerun_rules[2], status="compliant", material_job_id="run-1"),
    ]
    _insert_batch_job(
        service,
        engine,
        job_id="run-1",
        status="completed",
        filters=_base_filters(rerun_rules),
        summary={
            "execution_status": "completed",
            "frozen_rule_versions": {r: "2026-06-09" for r in rerun_rules},
            "total_records": 1,
            "complete_record_count": 1,
            "partial_record_count": 0,
            "completed_rule_count": 3,
            "executable_result_count": 3,
            "failed_rule_count": 0,
            "confirmed_issue_count": 1,
            "rule_count": 3,
            "execution_rule_count": 3,
        },
        items=r1_items,
        failed_records=[],
        created_at=t1,
    )
    _insert_envelope(
        service,
        engine,
        envelope_id="env-run-1",
        root_job_id="run-1",
        source_job_id="run-1",
        items=r1_items,
        created_at=t1,
    )
    _sync_eval_items(
        engine,
        job_id="run-1",
        root_job_id="run-1",
        items=r1_items,
        failed_records=[],
        evaluated_at=t1,
    )

    # Run2：独立新任务，部分失败（2 条合规 + 1 条技术失败）
    r2_items = [
        _make_item(rerun_rules[0], status="compliant", material_job_id="run-2"),
        _make_item(rerun_rules[1], status="compliant", material_job_id="run-2"),
    ]
    r2_failures = [_make_failure(rerun_rules[2])]
    _insert_batch_job(
        service,
        engine,
        job_id="run-2",
        status="failed",
        filters=_base_filters(rerun_rules),
        summary={
            "execution_status": "partial_failed",
            "frozen_rule_versions": {r: "2026-06-09" for r in rerun_rules},
            "total_records": 1,
            "complete_record_count": 0,
            "partial_record_count": 1,
            "completed_rule_count": 2,
            "executable_result_count": 2,
            "failed_rule_count": 1,
            "confirmed_issue_count": 0,
            "rule_count": 3,
            "execution_rule_count": 3,
            "rule_results": [],
        },
        items=r2_items,
        failed_records=r2_failures,
        created_at=t2,
    )
    _sync_eval_items(
        engine,
        job_id="run-2",
        root_job_id="run-2",
        items=r2_items,
        failed_records=r2_failures,
        evaluated_at=t2,
    )

    latest = service.build_latest_single_record_result_dto(**REF.as_dict())
    assert latest["job_id"] == "run-2", latest
    assert latest["state"] == "ready", latest
    assert latest["is_complete"] is False, latest
    assert latest["previous_complete_result_available"] is True
    assert latest["previous_complete_job_id"] == "run-1"

    prev_job = service.get_batch_job(job_id=latest["previous_complete_job_id"], created_by="owner")
    assert prev_job is not None
    prev_valid = service.get_batch_job_luxian_0609_record_result(
        job=prev_job,
        ref=REF,
    )
    assert prev_valid is not None
    assert prev_valid["job_id"] == "run-1"
    assert prev_valid["is_complete"] is True
    assert len(prev_valid["items"]) == 3

    # 新任务均为单次运行（COUNT(DISTINCT job_id) == 1），科室统计绝不应调用历史链路回溯。
    def _must_not_walk_legacy(*_args: Any, **_kwargs: Any):
        raise AssertionError("新任务单次执行不应触发历史多轮补跑链回溯")

    monkeypatch.setattr(
        CustomQCWorkspaceService,
        "resolve_effective_batch_job_lineages",
        _must_not_walk_legacy,
    )

    app = FastAPI()
    app.include_router(qc_analytics_router.router)
    user = {
        "id": "owner",
        "role": "qc_manager",
        "roles": ["qc_manager"],
        "institute_id": REF.institute_id,
    }
    app.dependency_overrides[qc_analytics_router.get_current_user] = lambda: user
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        dep_resp = await client.get(f"{qc_analytics_router.router.prefix}/departments/defect-summary")

    assert dep_resp.status_code == 200
    groups = dep_resp.json()["data"]["groups"]
    assert len(groups) == 1
    assert groups[0]["total_items"] == 3
    assert groups[0]["defect_items"] == 0
    assert groups[0]["technical_error_items"] == 1
