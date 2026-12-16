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
    view: str,
    transition: bool,
) -> None:
    """真实查询边界单行取消：单 SQL 快照下在查询执行前取消，总数与返回行严格一致，无二次水合竞态。"""
    service, engine = isolated_067_workspace
    assert not hasattr(service, "_select_list_page_ids")
    assert not hasattr(service, "_hydrated_list_rows_consistent")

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

    fired: list[str] = []

    def _before_list_sql(_conn, _cursor, statement, *_args):
        stmt = (statement or "").lower()
        if transition and not fired and "consistent_list_page" in stmt:
            fired.append("queued-single")
            canceled = service.cancel_batch_job(job_id="queued-single", created_by="owner")
            assert canceled is not None and canceled["status"] == "canceled"

    sa.event.listen(engine, "before_cursor_execute", _before_list_sql)
    try:
        page = getattr(service, view)(created_by="owner", status="queued", page=1, page_size=10)
    finally:
        sa.event.remove(engine, "before_cursor_execute", _before_list_sql)

    assert len(fired) == (1 if transition else 0)
    assert len(page.items) == page.total
    assert all(row["status"] == "queued" for row in page.items)
    assert page.total == (0 if transition else 1)


@pytest.mark.parametrize("view", ["list_batch_jobs", "list_batch_job_overviews"])
@pytest.mark.parametrize("changes", [1, 4])
@pytest.mark.parametrize("boundary", ["before_snapshot", "after_snapshot"])
def test_list_pagination_continuous_cancel_five_queued_jobs_single_query_boundary(
    isolated_067_workspace,
    view: str,
    changes: int,
    boundary: str,
) -> None:
    """五个排队任务连续取消 1 个或 4 个：在真实 SQL 快照前后边界触发确定性并发取消，
    绝不抛 RuntimeError、不漏行、不错报状态，且明确校验快照前/后两种可接受一致状态。"""
    service, engine = isolated_067_workspace
    t0 = datetime(2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc)
    for idx in range(5):
        _insert_batch_job(
            service,
            engine,
            job_id=f"job{idx}",
            status="queued",
            filters=_base_filters(),
            summary={"execution_status": "queued", "total_records": 1},
            items=[],
            failed_records=[],
            created_at=t0 + timedelta(seconds=idx),
        )

    fired: list[str] = []
    targets = [f"job{4 - k}" for k in range(changes)]
    list_sql_count = 0

    def _on_before(_conn, _cursor, statement, *_args):
        nonlocal list_sql_count
        stmt = (statement or "").lower()
        if "consistent_list_page" not in stmt:
            return
        list_sql_count += 1
        if boundary == "before_snapshot" and not fired:
            for jid in targets:
                res = service.cancel_batch_job(job_id=jid, created_by="owner")
                assert res is not None and res["status"] == "canceled"
                fired.append(jid)

    def _on_after(_conn, _cursor, statement, *_args):
        stmt = (statement or "").lower()
        if boundary == "after_snapshot" and "consistent_list_page" in stmt and not fired:
            for jid in targets:
                res = service.cancel_batch_job(job_id=jid, created_by="owner")
                assert res is not None and res["status"] == "canceled"
                fired.append(jid)

    sa.event.listen(engine, "before_cursor_execute", _on_before)
    sa.event.listen(engine, "after_cursor_execute", _on_after)
    try:
        page = getattr(service, view)(created_by="owner", status="queued", page=1, page_size=1)
    finally:
        sa.event.remove(engine, "before_cursor_execute", _on_before)
        sa.event.remove(engine, "after_cursor_execute", _on_after)

    assert list_sql_count == 1, f"应仅执行一次单查询快照，实际={list_sql_count}"
    assert fired == targets, f"真实查询边界并发钩子必须完整触发: {fired}"
    assert len(page.items) == 1
    assert page.items[0]["status"] == "queued"
    if boundary == "before_snapshot":
        # 取消发生在快照前：返回剩余队列中的最新一条（job3 或 job0），total 同步收敛为 5 - changes。
        assert page.total == 5 - changes
        assert page.items[0]["id"] == f"job{4 - changes}"
        assert page.items[0]["id"] not in fired
    else:
        # 取消发生在快照后：本次返回取消前一致快照（total=5, job4=queued），随后新读取立即看到剩余 5 - changes 条。
        assert page.total == 5
        assert page.items[0]["id"] == "job4"
        after_page = getattr(service, view)(created_by="owner", status="queued", page=1, page_size=1)
        assert after_page.total == 5 - changes
        assert len(after_page.items) == 1
        assert after_page.items[0]["id"] == f"job{4 - changes}"
        assert after_page.items[0]["status"] == "queued"


@pytest.mark.parametrize("view", ["list_batch_jobs", "list_batch_job_overviews"])
def test_list_pagination_multi_row_cancel_barrier_returns_remaining_row_without_drop(
    isolated_067_workspace,
    view: str,
) -> None:
    """确定性双行取消屏障：page_size=1 时首行在查询快照前被取消，必须稳定返回次行而非空页或 canceled。"""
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

    fired = False

    def _cancel_newer_before_snapshot(_conn, _cursor, statement, *_args):
        nonlocal fired
        if not fired and "consistent_list_page" in (statement or "").lower():
            fired = True
            canceled = service.cancel_batch_job(job_id="queued-newer", created_by="owner")
            assert canceled is not None and canceled["status"] == "canceled"

    sa.event.listen(engine, "before_cursor_execute", _cancel_newer_before_snapshot)
    try:
        page = getattr(service, view)(created_by="owner", status="queued", page=1, page_size=1)
    finally:
        sa.event.remove(engine, "before_cursor_execute", _cancel_newer_before_snapshot)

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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_one_day", "expected_all"),
    [
        ("control", 2, 3),
        ("fingerprint", 0, 1),
        ("identity", 0, 1),
        ("empty", 0, 1),
    ],
)
async def test_department_analytics_window_legacy_chain_root_3d_child_1h_and_zero_writes(
    isolated_067_workspace,
    mode: str,
    expected_one_day: int,
    expected_all: int,
) -> None:
    """时间窗过滤下先定位候选根并在同授权范围全时段核验完整历史链，再按窗口与科室统计（零写）。

    复现 Codex test_window 反例：根任务明细 3 天前、子任务明细 1 小时前：
    - 合法链 control：最近 1 天=2，全时段=3；
    - 失信链 fingerprint/identity/empty：最近 1 天=0，全时段=1。
    """
    service, engine = isolated_067_workspace
    _seed_legacy_retry_chain(service, engine, mode)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    t_root = now - timedelta(days=3)
    t_child = now - timedelta(hours=1)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE qc_evaluation_items SET evaluated_at = :ts WHERE job_id = 'root'"
            ),
            {"ts": t_root},
        )
        conn.execute(
            sa.text(
                "UPDATE qc_evaluation_items SET evaluated_at = :ts WHERE job_id != 'root'"
            ),
            {"ts": t_child},
        )

    writes: list[str] = []

    def _track_writes(_conn, _cursor, statement, *_args):
        head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if head in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            writes.append(statement)

    sa.event.listen(engine, "before_cursor_execute", _track_writes)
    try:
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
            all_resp = await client.get(f"{qc_analytics_router.router.prefix}/departments/defect-summary")
            day1_resp = await client.get(f"{qc_analytics_router.router.prefix}/departments/defect-summary?days=1")

        assert items_resp.status_code == 200
        assert all_resp.status_code == 200
        assert day1_resp.status_code == 200

        n_items = len(items_resp.json()["data"]["items"])
        n_all = sum(g["total_items"] for g in all_resp.json()["data"]["groups"])
        n_day1 = sum(g["total_items"] for g in day1_resp.json()["data"]["groups"])
        assert n_items == expected_all
        assert n_all == expected_all
        assert n_day1 == expected_one_day
        assert writes == [], f"窗口科室统计产生了非法写操作: {writes}"

        # 跨机构严格隔离：另一机构用户绝不可见本机构历史链数据。
        other_user = {
            "id": "other-owner",
            "role": "qc_manager",
            "roles": ["qc_manager"],
            "institute_id": "OTHER-INST",
        }
        app.dependency_overrides[qc_analytics_router.get_current_user] = lambda: other_user
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            other_all = await client.get(f"{qc_analytics_router.router.prefix}/departments/defect-summary")
            other_day1 = await client.get(f"{qc_analytics_router.router.prefix}/departments/defect-summary?days=1")
        assert other_all.status_code == 200 and other_all.json()["data"]["groups"] == []
        assert other_day1.status_code == 200 and other_day1.json()["data"]["groups"] == []
    finally:
        sa.event.remove(engine, "before_cursor_execute", _track_writes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_count"),
    [
        ("control", 2),
        ("fingerprint", 0),
        ("identity", 0),
        ("empty", 0),
    ],
)
async def test_department_analytics_child_only_eval_items_still_verifies_full_legacy_chain(
    isolated_067_workspace,
    mode: str,
    expected_count: int,
) -> None:
    """仅子任务有 qc_evaluation_items 明细（根任务在明细表为 0 行）：仍须凭 job_id != root_job_id 触发全链核验。"""
    service, engine = isolated_067_workspace
    _seed_legacy_retry_chain(service, engine, mode)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    t_child = now - timedelta(hours=1)
    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM qc_evaluation_items WHERE job_id = 'root'"))
        conn.execute(
            sa.text("UPDATE qc_evaluation_items SET evaluated_at = :ts"),
            {"ts": t_child},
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
        all_resp = await client.get(f"{qc_analytics_router.router.prefix}/departments/defect-summary")
        day1_resp = await client.get(f"{qc_analytics_router.router.prefix}/departments/defect-summary?days=1")

    assert all_resp.status_code == 200
    assert day1_resp.status_code == 200
    assert sum(g["total_items"] for g in all_resp.json()["data"]["groups"]) == expected_count
    assert sum(g["total_items"] for g in day1_resp.json()["data"]["groups"]) == expected_count


@pytest.mark.asyncio
async def test_department_analytics_preserves_initial_batch_chunking_parent_child(
    isolated_067_workspace,
) -> None:
    """正常初始分块（job_kind='parent' + 多个子分块 job_id != root_job_id）在全时段与时间窗内均正常统计。"""
    service, engine = isolated_067_workspace
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    t_child = now - timedelta(hours=2)
    ref2 = CaseRef(REF.institute_id, "PAT-002", "VISIT-002")

    with Session(engine) as session:
        session.execute(
            service._batch_job_table.insert().values(
                id="chunk-parent",
                draft_id="sichuan-rule-library",
                rule_code="SC-BATCH",
                rule_name="初始分块父任务",
                scene="final",
                scope="final",
                status="completed",
                filters_json=json.dumps(_base_filters(), ensure_ascii=False),
                record_ids_json=json.dumps([REF.visit_id, ref2.visit_id]),
                summary_json=json.dumps({"execution_status": "completed", "total_records": 2}),
                items_json="[]",
                failed_records_json="[]",
                created_by="owner",
                created_at=t_child,
                updated_at=t_child,
                finished_at=t_child,
                total_records=2,
                success_count=2,
                failed_count=0,
                issue_records=0,
                compliant_records=2,
                total_tokens=0,
                total_processing_time=0.1,
                job_kind="parent",
                parent_job_id=None,
                child_job_ids_json=json.dumps(["chunk-c1", "chunk-c2"]),
                child_summary_json="{}",
            )
        )
        session.commit()

    c1_items = [_make_item(RULES[0], ref=REF, status="compliant", material_job_id="chunk-c1")]
    c2_items = [_make_item(RULES[0], ref=ref2, status="compliant", material_job_id="chunk-c2")]
    _sync_eval_items(engine, job_id="chunk-c1", root_job_id="chunk-parent", items=c1_items, failed_records=[], evaluated_at=t_child)
    _sync_eval_items(engine, job_id="chunk-c2", root_job_id="chunk-parent", items=c2_items, failed_records=[], evaluated_at=t_child)

    app = FastAPI()
    app.include_router(qc_analytics_router.router)
    user = {"id": "owner", "role": "qc_manager", "roles": ["qc_manager"], "institute_id": REF.institute_id}
    app.dependency_overrides[qc_analytics_router.get_current_user] = lambda: user
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        resp = await client.get(f"{qc_analytics_router.router.prefix}/departments/defect-summary?days=1")
    assert resp.status_code == 200
    assert sum(g["total_items"] for g in resp.json()["data"]["groups"]) == 2


def _build_isolated_dispatch_repo():
    from sqlalchemy.orm import sessionmaker
    from app.services.qc_dispatch.outbox import qc_dispatch_tables
    from app.services.qc_dispatch.repository import QCDispatchRepository

    engine = sa.create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    meta = sa.MetaData()
    jobs = sa.Table(
        "custom_qc_batch_jobs",
        meta,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("filters_json", sa.Text, nullable=False),
        sa.Column("items_json", sa.Text),
        sa.Column("failed_records_json", sa.Text),
        sa.Column("job_kind", sa.String(20)),
        sa.Column("parent_job_id", sa.String(36)),
        sa.Column("created_by", sa.String(64)),
    )
    meta.create_all(engine)
    tables = qc_dispatch_tables(schema=None)
    tables.dispatch.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    return QCDispatchRepository(sessions, jobs, None), sessions, jobs, tables, engine


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [None, "failed_scope", "unprocessed_records", "unstarted"])
async def test_legacy_retry_successor_created_mq_redelivery_acks_idempotently(kind: str | None) -> None:
    """历史任务已有合法 retry_successor_created 与持久化后继时，三种历史类型消息重投均幂等 ACK（不执行、不写死信、不断连循环）；普通失败正常结算。"""
    import uuid
    from types import SimpleNamespace
    from app.qc_worker.batch_consumer import BatchConsumer, ConsumerDecision
    from app.qc_worker.recovery import WorkerRecovery
    from app.services.qc_dispatch.contracts import BatchDispatchEnvelope, dispatch_filter_payload

    repo, sessions, jobs, tables, engine = _build_isolated_dispatch_repo()
    try:
        j, k = str(uuid.uuid4()), str(uuid.uuid4())
        with sessions.begin() as s:
            s.execute(
                jobs.insert().values(
                    id=j,
                    status="failed",
                    filters_json=json.dumps({"rule_set_key": RULE_SET_KEY, "qc_dispatch": dispatch_filter_payload("rabbitmq")}),
                    job_kind="leaf",
                    created_by="owner",
                )
            )
            repo.add_dispatch(s, job_id=j, mode="rabbitmq")
            s.execute(tables.dispatch.update().where(tables.dispatch.c.job_id == j).values(status="failed"))
            if kind:
                s.execute(
                    jobs.insert().values(
                        id=k,
                        status="queued",
                        filters_json=json.dumps({"rule_set_key": RULE_SET_KEY, "qc_dispatch": dispatch_filter_payload("rabbitmq")}),
                        job_kind="leaf",
                        created_by="owner",
                    )
                )
                repo.add_dispatch(s, job_id=k, mode="rabbitmq")
                s.execute(
                    tables.dispatch.update()
                    .where(tables.dispatch.c.job_id == j)
                    .values(
                        recovery_kind=kind,
                        recovery_reason_code="retry_successor_created",
                        recovery_scope_json=json.dumps({"retry_job_id": k}),
                    )
                )

        async def _forbidden(*_args):
            raise AssertionError("历史已失败/已建后继任务绝不应重复执行")

        class _Delivery:
            def __init__(self, body: bytes) -> None:
                self.body = body
                self.acked = False
                self.rejected = False

            async def ack(self) -> None:
                self.acked = True

            async def reject(self, *, requeue: bool = False) -> None:
                self.rejected = True

        recovery = WorkerRecovery(
            repository=repo,
            workspace=SimpleNamespace(get_batch_job_for_processing=lambda **kw: {"summary": {}}),
        )
        consumer = BatchConsumer(
            repository=repo,
            execute_job=_forbidden,
            recover_failed_job=recovery.recover_failed_job,
        )
        delivery = _Delivery(BatchDispatchEnvelope.new(job_id=j, generation=1).to_bytes())
        decision = await consumer.handle_delivery(delivery)

        assert delivery.acked is True
        assert delivery.rejected is False
        with sessions() as s:
            dead_rows = s.execute(
                sa.select(tables.outbox).where(
                    sa.and_(tables.outbox.c.job_id == j, tables.outbox.c.target == "dead")
                )
            ).all()
        if kind is None:
            assert decision == ConsumerDecision.ACK_FAILED_RECORDED
            assert len(dead_rows) == 1
        else:
            assert decision == ConsumerDecision.ACK_RECOVERY_REGISTERED
            assert dead_rows == [], "合法历史后继幂等 ACK 不得写入死信 Outbox"
            assert repo.get_dispatch(j).last_failure_code is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "defect_case,expected_reason",
    [
        ("successor_job_missing", "successor_job_missing"),
        ("successor_dispatch_missing", "successor_dispatch_missing"),
        ("successor_owner_mismatch", "successor_owner_mismatch"),
        ("successor_lineage_mismatch", "successor_lineage_mismatch"),
        ("wrong_source_only", "successor_lineage_mismatch"),
        ("wrong_root_only", "successor_lineage_mismatch"),
        ("malformed_lineage", "successor_lineage_malformed"),
        ("self_referencing_successor", "self_referencing_successor"),
        ("invalid_recovery_scope", "invalid_recovery_scope"),
        ("invalid_recovery_kind", "invalid_recovery_kind"),
    ],
)
async def test_legacy_retry_successor_missing_or_contradictory_refuses_blind_ack(
    defect_case: str,
    expected_reason: str,
) -> None:
    """后继缺失、归属矛盾、谱系矛盾/畸形、自引用或 scope/kind 非法时，安全记录原因后 reject(requeue=False)
    返回 REJECT_INVALID，不盲目 ACK、不执行、不覆盖写入死信，recovery 返回 SKIPPED 不崩协程。"""
    import uuid
    from types import SimpleNamespace
    from app.qc_worker.batch_consumer import BatchConsumer, ConsumerDecision
    from app.qc_worker.recovery import RecoveryOutcome, WorkerRecovery
    from app.services.qc_dispatch.contracts import BatchDispatchEnvelope, dispatch_filter_payload

    repo, sessions, jobs, tables, engine = _build_isolated_dispatch_repo()
    try:
        j, k = str(uuid.uuid4()), str(uuid.uuid4())
        with sessions.begin() as s:
            s.execute(
                jobs.insert().values(
                    id=j,
                    status="failed",
                    filters_json=json.dumps({"rule_set_key": RULE_SET_KEY, "qc_dispatch": dispatch_filter_payload("rabbitmq")}),
                    job_kind="leaf",
                    created_by="owner-a",
                )
            )
            repo.add_dispatch(s, job_id=j, mode="rabbitmq")
            s.execute(tables.dispatch.update().where(tables.dispatch.c.job_id == j).values(status="failed"))

            scope_json = json.dumps({"retry_job_id": j if defect_case == "self_referencing_successor" else k})
            rec_kind = "delivery" if defect_case == "invalid_recovery_kind" else "failed_scope"
            if defect_case == "invalid_recovery_scope":
                scope_json = "{not-json"

            if defect_case not in {"successor_job_missing", "self_referencing_successor", "invalid_recovery_scope"}:
                succ_owner = "owner-b" if defect_case == "successor_owner_mismatch" else "owner-a"
                succ_filters: dict[str, Any] = {
                    "rule_set_key": RULE_SET_KEY,
                    "qc_dispatch": dispatch_filter_payload("rabbitmq"),
                }
                if defect_case == "successor_lineage_mismatch":
                    succ_filters["retry_lineage"] = {
                        "schema_version": "qc-retry-lineage-v1",
                        "source_job_id": "unrelated-source",
                        "root_job_id": "unrelated-root",
                    }
                elif defect_case == "wrong_source_only":
                    succ_filters["retry_lineage"] = {
                        "schema_version": "qc-retry-lineage-v1",
                        "source_job_id": "another",
                        "root_job_id": j,
                    }
                elif defect_case == "wrong_root_only":
                    succ_filters["retry_lineage"] = {
                        "schema_version": "qc-retry-lineage-v1",
                        "source_job_id": j,
                        "root_job_id": "another",
                    }
                elif defect_case == "malformed_lineage":
                    succ_filters["retry_lineage"] = ["bad"]
                s.execute(
                    jobs.insert().values(
                        id=k,
                        status="queued",
                        filters_json=json.dumps(succ_filters),
                        job_kind="leaf",
                        created_by=succ_owner,
                    )
                )
                if defect_case != "successor_dispatch_missing":
                    repo.add_dispatch(s, job_id=k, mode="rabbitmq")

            s.execute(
                tables.dispatch.update()
                .where(tables.dispatch.c.job_id == j)
                .values(
                    recovery_kind=rec_kind,
                    recovery_reason_code="retry_successor_created",
                    recovery_scope_json=scope_json,
                )
            )

        async def _forbidden(*_args):
            raise AssertionError("矛盾后继绝不应触发执行")

        class _Delivery:
            def __init__(self, body: bytes) -> None:
                self.body = body
                self.acked = False
                self.rejected = False
                self.requeue: bool | None = None

            async def ack(self) -> None:
                self.acked = True

            async def reject(self, *, requeue: bool = False) -> None:
                self.rejected = True
                self.requeue = requeue

        ok, reason = repo.verify_legacy_retry_successor(j, 1)
        assert ok is False
        assert reason == expected_reason

        recovery = WorkerRecovery(
            repository=repo,
            workspace=SimpleNamespace(get_batch_job_for_processing=lambda **kw: {"summary": {}}),
        )
        consumer = BatchConsumer(
            repository=repo,
            execute_job=_forbidden,
            recover_failed_job=recovery.recover_failed_job,
        )
        delivery = _Delivery(BatchDispatchEnvelope.new(job_id=j, generation=1).to_bytes())
        decision = await consumer.handle_delivery(delivery)

        assert decision == ConsumerDecision.REJECT_INVALID
        assert delivery.acked is False
        assert delivery.rejected is True
        assert delivery.requeue is False
        assert recovery.recover_failed_job(j) == RecoveryOutcome.SKIPPED

        with sessions() as s:
            dead_rows = s.execute(
                sa.select(tables.outbox).where(
                    sa.and_(tables.outbox.c.job_id == j, tables.outbox.c.target == "dead")
                )
            ).all()
        assert dead_rows == [], "后继核验失败不得覆盖写入死信"
        assert repo.get_dispatch(j).last_failure_code is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_legacy_retry_successor_two_hop_poison_pill_and_transient_retry() -> None:
    """验证两跳链 J0->J1->J2、单医院单规则集 MQ 交接契约、prefetch=1 坏消息不阻塞后续正常任务，以及瞬时存储错误仍外抛重试。"""
    import uuid
    from types import SimpleNamespace
    from app.qc_worker.batch_consumer import BatchConsumer, ConsumerDecision
    from app.qc_worker.recovery import WorkerRecovery
    from app.services.qc_dispatch.contracts import BatchDispatchEnvelope, dispatch_filter_payload

    repo, sessions, jobs, tables, engine = _build_isolated_dispatch_repo()
    try:
        j0, j1, j2, j_bad, k_bad, j_good = [str(uuid.uuid4()) for _ in range(6)]
        base_f = {
            "rule_set_key": RULE_SET_KEY,
            "record_refs": [{"institute_id": "HOSP-A"}],
            "qc_dispatch": dispatch_filter_payload("rabbitmq"),
        }
        with sessions.begin() as s:
            # 1. 合法两跳链 J0 -> J1 -> J2（J2.source=J1, J2.root=J0）
            f1 = {**base_f, "retry_lineage": {"schema_version": "qc-retry-lineage-v1", "source_job_id": j0, "root_job_id": j0, "attempt": 1}}
            f2 = {
                **base_f,
                # 单医院单规则集定案：MQ 交接层不再重复拦截 rule_set_key / record_refs 院区
                "rule_set_key": "other-ruleset",
                "record_refs": [{"institute_id": "HOSP-B"}],
                "retry_lineage": {"schema_version": "qc-retry-lineage-v1", "source_job_id": j1, "root_job_id": j0, "attempt": 2},
            }
            s.execute(jobs.insert().values(id=j0, status="failed", filters_json=json.dumps(base_f), job_kind="leaf", created_by="owner"))
            s.execute(jobs.insert().values(id=j1, status="failed", filters_json=json.dumps(f1), job_kind="leaf", created_by="owner"))
            s.execute(jobs.insert().values(id=j2, status="queued", filters_json=json.dumps(f2), job_kind="leaf", created_by="owner"))
            for jid in (j0, j1, j2):
                repo.add_dispatch(s, job_id=jid, mode="rabbitmq")
            s.execute(tables.dispatch.update().where(tables.dispatch.c.job_id == j0).values(
                status="failed", recovery_kind="failed_scope", recovery_reason_code="retry_successor_created",
                recovery_scope_json=json.dumps({"retry_job_id": j1}),
            ))
            s.execute(tables.dispatch.update().where(tables.dispatch.c.job_id == j1).values(
                status="failed", recovery_kind="failed_scope", recovery_reason_code="retry_successor_created",
                recovery_scope_json=json.dumps({"retry_job_id": j2}),
            ))

            # 2. 队首坏消息 j_bad（两跳/单跳根矛盾）+ 队尾正常排队任务 j_good
            s.execute(jobs.insert().values(id=j_bad, status="failed", filters_json=json.dumps(base_f), job_kind="leaf", created_by="owner"))
            s.execute(jobs.insert().values(
                id=k_bad, status="queued",
                filters_json=json.dumps({**base_f, "retry_lineage": {"schema_version": "qc-retry-lineage-v1", "source_job_id": j_bad, "root_job_id": "wrong-root"}}),
                job_kind="leaf", created_by="owner",
            ))
            s.execute(jobs.insert().values(id=j_good, status="queued", filters_json=json.dumps(base_f), job_kind="leaf", created_by="owner"))
            for jid in (j_bad, k_bad, j_good):
                repo.add_dispatch(s, job_id=jid, mode="rabbitmq")
            s.execute(tables.dispatch.update().where(tables.dispatch.c.job_id == j_bad).values(
                status="failed", recovery_kind="failed_scope", recovery_reason_code="retry_successor_created",
                recovery_scope_json=json.dumps({"retry_job_id": k_bad}),
            ))

        class _Delivery:
            def __init__(self, body: bytes) -> None:
                self.body = body
                self.acked = False
                self.rejected = False
                self.requeue: bool | None = None

            async def ack(self) -> None:
                self.acked = True

            async def reject(self, *, requeue: bool = False) -> None:
                self.rejected = True
                self.requeue = requeue

        executed_ids: list[str] = []

        async def _execute(env: BatchDispatchEnvelope) -> None:
            executed_ids.append(env.job_id)
            with sessions.begin() as s:
                s.execute(jobs.update().where(jobs.c.id == env.job_id).values(status="completed"))

        recovery = WorkerRecovery(repository=repo, workspace=SimpleNamespace(get_batch_job_for_processing=lambda **kw: {"summary": {}}))
        consumer = BatchConsumer(repository=repo, execute_job=_execute, recover_failed_job=recovery.recover_failed_job)

        # 两跳链重投 J1 应幂等 ACK
        d_2hop = _Delivery(BatchDispatchEnvelope.new(job_id=j1, generation=1).to_bytes())
        assert await consumer.handle_delivery(d_2hop) == ConsumerDecision.ACK_RECOVERY_REGISTERED
        assert d_2hop.acked is True and d_2hop.rejected is False

        # 篡改 J2.root_job_id=j1（与 J1.root_job_id=j0 矛盾）应拒绝
        with sessions.begin() as s:
            f2_bad = {**f2, "retry_lineage": {**f2["retry_lineage"], "root_job_id": j1}}
            s.execute(jobs.update().where(jobs.c.id == j2).values(filters_json=json.dumps(f2_bad)))
        d_2hop_bad = _Delivery(BatchDispatchEnvelope.new(job_id=j1, generation=1).to_bytes())
        assert await consumer.handle_delivery(d_2hop_bad) == ConsumerDecision.REJECT_INVALID
        assert d_2hop_bad.acked is False and d_2hop_bad.rejected is True and d_2hop_bad.requeue is False

        # prefetch=1 顺序消费 [j_bad, j_good]：坏消息被拒收，正常任务立即执行完成
        d_bad = _Delivery(BatchDispatchEnvelope.new(job_id=j_bad, generation=1).to_bytes())
        d_good = _Delivery(BatchDispatchEnvelope.new(job_id=j_good, generation=1).to_bytes())
        assert await consumer.handle_delivery(d_bad) == ConsumerDecision.REJECT_INVALID
        assert await consumer.handle_delivery(d_good) == ConsumerDecision.ACK_TERMINAL
        assert d_bad.rejected is True and d_bad.requeue is False
        assert d_good.acked is True
        assert executed_ids == [j_good]

        # 瞬时数据库/网络异常不被吞成 REJECT_INVALID，保持外抛给基础设施重投
        def _boom(_jid: str, _gen: int):
            raise ConnectionError("transient db error")

        repo_flaky = SimpleNamespace(
            get_dispatch=repo.get_dispatch,
            get_job_status=repo.get_job_status,
            record_terminal_failure=repo.record_terminal_failure,
            verify_legacy_retry_successor=_boom,
        )
        d_flaky = _Delivery(BatchDispatchEnvelope.new(job_id=j_bad, generation=1).to_bytes())
        with pytest.raises(ConnectionError, match="transient db error"):
            await BatchConsumer(repository=repo_flaky, execute_job=_execute).handle_delivery(d_flaky)
        assert d_flaky.acked is False and d_flaky.rejected is False
    finally:
        engine.dispose()


def test_department_analytics_excludes_missing_root_unlisted_chunk_and_spoofed_leaf_child(
    isolated_067_workspace,
) -> None:
    """科室统计：缺根孤儿排除、分块父任务显式 child_job_ids_json 排除未登记子任务、已完成叶任务拦截伪造子行。"""
    from app.services.qc_workspace.evaluation_items_store import query_department_defect_summary

    service, engine = isolated_067_workspace
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ref2 = CaseRef(REF.institute_id, "PAT-002", "VISIT-002")
    ref3 = CaseRef(REF.institute_id, "PAT-003", "VISIT-003")
    ref4 = CaseRef(REF.institute_id, "PAT-004", "VISIT-004")

    with Session(engine) as sess:
        # 1. 缺失根任务的孤儿明细
        _sync_eval_items(
            engine,
            job_id="orphan-child",
            root_job_id="deleted-root",
            items=[_make_item(RULES[0], ref=REF, status="non_compliant", material_job_id="orphan-child")],
            failed_records=[],
            evaluated_at=now,
        )
        # 2. 初始分块父任务只登记 chunk-1/chunk-2，额外挂靠未登记 unlisted-chunk
        sess.execute(
            service._batch_job_table.insert().values(
                id="chunk-parent",
                draft_id="sichuan-rule-library",
                rule_code="SC-BATCH",
                rule_name="分块父",
                scene="final",
                scope="final",
                status="completed",
                filters_json=json.dumps(_base_filters(), ensure_ascii=False),
                record_ids_json=json.dumps([REF.visit_id, ref2.visit_id]),
                summary_json=json.dumps({"execution_status": "completed", "total_records": 2}),
                items_json="[]",
                failed_records_json="[]",
                created_by="owner",
                created_at=now,
                updated_at=now,
                finished_at=now,
                total_records=2,
                success_count=2,
                failed_count=0,
                issue_records=0,
                compliant_records=2,
                total_tokens=0,
                total_processing_time=0.1,
                job_kind="parent",
                parent_job_id=None,
                child_job_ids_json=json.dumps(["chunk-1", "chunk-2"]),
                child_summary_json="{}",
            )
        )
        # 3. 已完成单次叶任务 + 伪造子行
        sess.execute(
            service._batch_job_table.insert().values(
                id="leaf-done",
                draft_id="sichuan-rule-library",
                rule_code="SC-BATCH",
                rule_name="单次叶",
                scene="final",
                scope="final",
                status="completed",
                filters_json=json.dumps(_base_filters(), ensure_ascii=False),
                record_ids_json=json.dumps([REF.visit_id]),
                summary_json=json.dumps({"execution_status": "completed", "total_records": 1}),
                items_json="[]",
                failed_records_json="[]",
                created_by="owner",
                created_at=now,
                updated_at=now,
                finished_at=now,
                total_records=1,
                success_count=1,
                failed_count=0,
                issue_records=0,
                compliant_records=1,
                total_tokens=0,
                total_processing_time=0.1,
                job_kind="leaf",
                parent_job_id=None,
                child_job_ids_json="[]",
                child_summary_json="{}",
            )
        )
        sess.commit()

    _sync_eval_items(engine, job_id="chunk-1", root_job_id="chunk-parent", items=[_make_item(RULES[0], ref=REF, status="compliant", material_job_id="chunk-1")], failed_records=[], evaluated_at=now)
    _sync_eval_items(engine, job_id="chunk-2", root_job_id="chunk-parent", items=[_make_item(RULES[0], ref=ref2, status="compliant", material_job_id="chunk-2")], failed_records=[], evaluated_at=now)
    _sync_eval_items(engine, job_id="unlisted-chunk", root_job_id="chunk-parent", items=[_make_item(RULES[0], ref=ref3, status="non_compliant", material_job_id="unlisted-chunk")], failed_records=[], evaluated_at=now)
    _sync_eval_items(engine, job_id="leaf-done", root_job_id="leaf-done", items=[_make_item(RULES[1], ref=ref4, status="compliant", material_job_id="leaf-done")], failed_records=[], evaluated_at=now)
    _sync_eval_items(engine, job_id="spoofed-leaf-child", root_job_id="leaf-done", items=[_make_item(RULES[1], ref=ref3, status="non_compliant", material_job_id="spoofed-leaf-child")], failed_records=[], evaluated_at=now)

    with Session(engine) as sess:
        lineages = service.resolve_effective_batch_job_lineages(
            sess, ["deleted-root", "chunk-parent", "leaf-done"]
        )
        assert lineages["deleted-root"] == ()
        assert lineages["chunk-parent"] == ("chunk-parent", "chunk-1", "chunk-2")
        assert lineages["leaf-done"] == ("leaf-done",)

        rows = query_department_defect_summary(sess, institute_id=REF.institute_id)
        # 仅统计 chunk-1 (REF, R0)、chunk-2 (ref2, R0) 和 leaf-done (REF, R1)，共 3 项；
        # 缺根孤儿、未登记分块子任务与伪造叶任务子行全部排除（0 项 defect_items）。
        assert sum(r["total_items"] for r in rows) == 3
        assert sum(r["defect_items"] for r in rows) == 0


def test_list_unified_cte_no_global_switch_compacted_parity_and_cross_day_recovery(
    isolated_067_workspace,
) -> None:
    """验证删除全局 _has_legacy_retry_children 后：统一 CTE 支持跨日历史恢复、压缩列表语义等价且详情不受裁剪影响。"""
    import hashlib
    from app.services.clinical_sources import legacy_snapshot
    from app.services.material_job_lineage import retry_successor_id
    from app.services.qc_workspace.failed_rule_retry import (
        FAILED_RULE_RETRY_FILTER_KEY,
        FAILED_RULE_RETRY_SCHEMA_VERSION,
    )

    service, engine = isolated_067_workspace
    assert not hasattr(service, "_has_legacy_retry_children")

    t_day1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    t_day2 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
    ref_key = REF.as_key()
    two_rules = RULES[:2]
    root_filters = {
        **_base_filters(refs=(REF,), rules=two_rules),
        "record_rule_map": {ref_key: list(two_rules)},
        "clinical_source": legacy_snapshot(),
        "_lx0609_attempt_id": "att-cross-root",
    }
    root_filters_json = json.dumps(root_filters, ensure_ascii=False, sort_keys=True)
    root_hash = hashlib.sha256(root_filters_json.encode("utf-8")).hexdigest()
    root_items = [{**_make_item(two_rules[0], ref=REF, status="compliant", material_job_id="cross-root", fingerprint="fp-1"), "rule_version": "v1"}]
    root_failures = [
        {
            **REF.as_dict(),
            "record_id": REF.visit_id,
            "record_key": ref_key,
            "rule_id": two_rules[1],
            "rule_code": two_rules[1],
            "rule_name": two_rules[1],
            "rule_version": "v1",
            "error_code": "timeout",
            "case_material_fingerprint": "fp-1",
        }
    ]
    root_summary = {
        "execution_status": "partial_failed",
        "total_records": 1,
        "rule_count": 2,
        "frozen_rule_versions": {two_rules[0]: "v1", two_rules[1]: "v1"},
        "material_provenance": {ref_key: {"origin_batch_job_id": "cross-root", "material_fingerprint": "fp-1"}},
        "rule_results": [
            {"rule_id": two_rules[0], "rule_code": two_rules[0], "rule_name": two_rules[0], "total_records": 1, "compliant_records": 1, "issue_records": 0},
            {"rule_id": two_rules[1], "rule_code": two_rules[1], "rule_name": two_rules[1], "total_records": 1, "compliant_records": 0, "issue_records": 0},
        ],
    }
    _insert_batch_job(
        service, engine, job_id="cross-root", status="failed",
        filters=root_filters, summary=root_summary, items=root_items,
        failed_records=root_failures, created_at=t_day1,
    )
    with engine.begin() as conn:
        conn.execute(
            service._batch_job_table.update()
            .where(service._batch_job_table.c.id == "cross-root")
            .values(filters_json=root_filters_json)
        )
    child_id = retry_successor_id({"id": "cross-root", "filters_json": root_filters_json})
    child_scope = {
        "schema_version": FAILED_RULE_RETRY_SCHEMA_VERSION,
        "rule_ids": [RULES[1]],
        "record_refs": [REF.as_dict()],
        "record_rule_map": {ref_key: [RULES[1]]},
        "pending_count": 1,
    }
    child_filters = {
        **root_filters,
        "rule_ids": [RULES[1]],
        "selected_rule_ids": [RULES[1]],
        "scoped_customer_rule_ids": [RULES[1]],
        "record_rule_map": {ref_key: [RULES[1]]},
        FAILED_RULE_RETRY_FILTER_KEY: child_scope,
        "retry_lineage": {
            "schema_version": "qc-retry-lineage-v1",
            "source_job_id": "cross-root",
            "root_job_id": "cross-root",
            "material_job_id": "cross-root",
            "source_attempt": "att-cross-root",
            "source_filters_sha256": root_hash,
            "attempt": 1,
            "trigger": "automatic",
        },
        "_lx0609_attempt_id": f"att-{child_id}",
    }
    child_items = [{**_make_item(two_rules[1], ref=REF, status="compliant", material_job_id="cross-root", fingerprint="fp-1"), "rule_version": "v1"}]
    child_summary = {
        "execution_status": "completed",
        "total_records": 1,
        "rule_count": 1,
        "frozen_rule_versions": {RULES[1]: "v1"},
        "material_provenance": {ref_key: {"origin_batch_job_id": "cross-root", "material_fingerprint": "fp-1"}},
        "rule_results": [
            {"rule_id": RULES[1], "rule_code": RULES[1], "rule_name": RULES[1], "total_records": 1, "compliant_records": 1, "issue_records": 0},
        ],
    }
    _insert_batch_job(
        service, engine, job_id=child_id, status="completed",
        filters=child_filters, summary=child_summary, items=child_items,
        failed_records=[], created_at=t_day2,
    )
    # 压缩存储标记任务：验证条件列裁剪下列表仍按需恢复 rule_results，且详情完整返回 items
    compacted_summary = {
        "execution_status": "completed",
        "total_records": 1,
        "rule_count": 1,
        "_storage_compaction": {"rule_results_items_omitted": True},
        "rule_results": [{"rule_id": RULES[0], "rule_code": RULES[0], "rule_name": RULES[0], "total_records": 1, "compliant_records": 1, "issue_records": 0}],
    }
    _insert_batch_job(
        service, engine, job_id="compacted-done", status="completed",
        filters=_base_filters(refs=(REF,), rules=(RULES[0],)),
        summary=compacted_summary,
        items=[_make_item(RULES[0], ref=REF, status="compliant", material_job_id="compacted-done")],
        failed_records=[],
        created_at=t_day1 + timedelta(minutes=5),
    )

    page_day1 = service.list_batch_jobs(
        created_by="owner", status="completed",
        created_start_date="2026-12-01", created_end_date="2026-12-01",
        include_children=False,
    )
    assert page_day1.total == 2
    assert [row["id"] for row in page_day1.items] == ["compacted-done", "cross-root"]
    assert all(row["status"] == "completed" for row in page_day1.items)
    assert page_day1.items[0]["rule_results"][0]["rule_id"] == RULES[0]

    page_fail = service.list_batch_jobs(
        created_by="owner", status="failed",
        created_start_date="2026-12-01", created_end_date="2026-12-01",
        include_children=False,
    )
    assert page_fail.total == 0

    # 详情读取不受列表列裁剪影响，仍完整返回 items
    detail = service.get_batch_job(job_id="compacted-done", created_by="owner")
    assert detail is not None and len(detail["items"]) == 1
