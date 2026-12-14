"""正式任务从冻结材料、规则执行、补跑到结果交付的隔离回归。"""

from __future__ import annotations

import asyncio
import csv
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.database import clinical_connection as clinical
from app.database import connection
from app.database.models.v36_reports import DefectRectification, QCAppeal, SysUser
from app.routers import qc_sichuan
from app.services import case_material_snapshot as snapshots
from app.services import custom_qc_workspace_service as workspace
from app.services import sichuan_workspace_batch_worker as worker
from app.services.case_identity import CaseRef
from app.services.doctor_notification_service import Notification
from app.services.luxian_0609.rule_decision_settings import (
    capture_luxian_0609_task_runtime,
    capture_luxian_0609_task_settings,
    resolve_mainline_rule_decision_settings,
)
from app.services.qc_workspace import batch_record_identity, failed_rule_retry
from app.services.qc_workspace.canonical_result_store import keyed_ref
from app.services.sichuan_qc_service import SichuanQCService
from tests.unit import test_material_release_52_end_to_end as materials
from tests.unit.test_luxian_0609_task_plan_freeze_probe import _NoModel, _settings

REF = CaseRef(*materials.IDENTITY)
OTHER = CaseRef(REF.institute_id, "OTHER-PATIENT", "SECOND")
RULES = ("LX0609-01-02-01", "LX0609-06-01-04", "LX0609-06-01-05")
OWNER = {"id": "owner", "roles": ["qc_manager"], "role": "qc_manager"}
SOURCE = {
    "id": "independent_cdm",
    "url": "postgresql://reader@synthetic.invalid/db",
    "binding": clinical.build_source_binding("synthetic.invalid", None, "db", "reader"),
}
SIGNING_KEY = "phase2-synthetic-only"


class Batch:
    def __init__(self, service, engine, settings):
        self.service = service
        self.engine = engine
        self.settings = settings
        self.client = _NoModel()
        self.client.max_parallel_records = 4
        self.evaluator = object.__new__(SichuanQCService)
        self.evaluator.client = self.evaluator.adjudicator_client = self.client
        self.calls = []
        self.faults = {}
        self.evaluator.evaluate_running_final_bundle_input = self.evaluate

    async def evaluate(self, **kwargs):
        visit = kwargs["bundle"]["visit_id"]
        rules = tuple(kwargs["rule_ids"])
        self.calls.append((visit, rules))
        error = self.faults.get(visit, {}).get(sum(v == visit for v, _ in self.calls))
        if isinstance(error, Exception):
            raise error
        # 成功项始终来自生产规则。仅在规则执行边界注入指定的模型失败。
        result = await SichuanQCService.evaluate_running_final_bundle_input(self.evaluator, **kwargs)
        if error:
            for item in result["evaluation_results"]:
                rid = item["rule_id"]
                if rid in error:
                    item.clear()
                    item.update(
                        rule_id=rid, status="technical_error", result_status="technical_error",
                        display_status="technical_error", is_compliant=None, reason_code=error[rid],
                        metadata={"executor_type": "program", "technical_error_internal": True},
                    )
        return result

    def seed(self, job_id="root", *, refs=(REF,), rules=RULES, mode="serial", clock="08:00:00", incremental=False, paused=()):
        filters = {
            "clinical_source": SOURCE,
            "rule_set_key": qc_sichuan.LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": "2026-06-09",
            "rule_ids": list(rules),
            "selected_rule_ids": list(rules),
            "scoped_customer_rule_ids": list(rules) + list(paused),
            "paused_customer_rule_ids": list(paused),
            "record_refs": [r.as_dict() for r in refs],
            "record_evaluation_snapshot": [
                {**r.as_dict(), "record_id": r.visit_id, "record_key": r.as_key(),
                 "record_scene": "running", "evaluation_horizon": "2026-06-05",
                 "evaluation_basis": "task_frozen_date", "resolution_status": "resolved"}
                for r in refs
            ],
            **({"sample_pool_id": "synthetic-pool"} if incremental else {}),
            "validation_mode": "programmatic",
            "run_mode": mode,
            "max_parallel_records": 2,
            "query_scope": "running",
            "lx0609_task_settings": capture_luxian_0609_task_settings(
                resolve_mainline_rule_decision_settings(self.settings)
            ),
            "lx0609_task_runtime": capture_luxian_0609_task_runtime(self.evaluator),
        }
        now = datetime.now(timezone.utc)
        with self.engine.begin() as db:
            db.execute(self.service._batch_job_table.insert().values(
                id=job_id, draft_id="sichuan-rule-library", created_by="owner", scene="running",
                status="queued", rule_code="LX0609", rule_name="合成", scope="running",
                job_kind="leaf", total_records=len(refs), created_at=now, updated_at=now,
                record_ids_json=json.dumps([r.visit_id for r in refs]),
                filters_json=json.dumps(filters),
            ))
        for r in refs:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(materials, "IDENTITY", tuple(r))
                with clinical.selected(SOURCE):
                    state = materials._capture(patch, clock)
                    snapshots.persist(job_id, state)

    async def run(self, job_id="root"):
        async def provider():
            return self.evaluator

        await worker.run_sichuan_workspace_batch_job(
            job_id, workspace=self.service, qc_service_provider=provider,
        )

    def latest(self, ref=REF, rules=RULES):
        return self.service.build_latest_single_record_result_dto(
            **ref.as_dict(), expected_rule_ids=list(rules),
        )

    def jobs(self):
        table = self.service._batch_job_table
        with self.engine.connect() as db:
            return list(db.execute(sa.select(table).order_by(table.c.created_at)).mappings())

    def envelopes(self):
        with self.engine.connect() as db:
            return list(db.execute(sa.select(self.service._record_result_envelope_table)).mappings())


@pytest.fixture
def batch(monkeypatch, tmp_path):
    engine = sa.create_engine(
        f"sqlite:///{tmp_path / 'delivery.db'}",
        connect_args={"check_same_thread": False},
        execution_options={"schema_translate_map": {"qc": None}},
    )
    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path / "materials"))
    monkeypatch.setattr(workspace, "engine", engine)
    monkeypatch.setattr(workspace, "_draft_schema", lambda: None)
    service = workspace.CustomQCWorkspaceService(readonly=True)
    metadata = sa.MetaData()
    service._batch_job_table = service._batch_job_table.to_metadata(metadata, schema=None)
    service._record_result_envelope_table = service._record_result_envelope_table.to_metadata(metadata, schema=None)
    metadata.create_all(engine)
    for model in (SysUser, Notification, DefectRectification, QCAppeal):
        model.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(workspace, "_session", sessions)
    monkeypatch.setattr(connection, "SessionLocal", sessions)
    with sessions.begin() as session:
        for name, inst in (("owner", REF.institute_id), ("outsider", "other-institute")):
            session.add(SysUser(
                id=name, username=name, display_name=name, role="qc_manager",
                roles_json='["qc_manager"]', institute_id=inst, department="内科", is_active=True,
            ))
    for module in (workspace, batch_record_identity, qc_sichuan):
        monkeypatch.setattr(module, "customer_safe_projection_key", lambda: SIGNING_KEY)
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda **kw: service)
    monkeypatch.setattr(worker, "get_product_activation_service", lambda: SimpleNamespace(enforce=lambda: None))
    monkeypatch.setattr(clinical, "get_engine", lambda *_: engine)
    monkeypatch.setattr(materials.assembly, "_source_engine", lambda _: engine)
    # 跳过生产 PostgreSQL 的物化缓存表，保留冻结材料重建 bundle 的完整路径。
    monkeypatch.setattr(materials.assembly, "ensure_scene_bundle_tables", lambda **kw: None)
    monkeypatch.setattr(materials.assembly, "_load_scene_bundle", lambda **kw: None)
    monkeypatch.setattr(materials.assembly, "_upsert_scene_bundle", lambda **kw: None)
    monkeypatch.setattr(clinical, "configured", lambda: True)
    monkeypatch.setattr(failed_rule_retry, "_FAILED_RULE_AUTO_RETRY_DELAYS_SECONDS", (0, 0, 0))
    monkeypatch.setattr(service, "collect_records", lambda **kw: [
        {**r, "record_id": r["visit_id"], "scope": "running"} for r in kw["record_refs"]
    ])
    monkeypatch.setattr(service, "hydrate_records_with_medical_text", lambda rows: rows)
    settings = _settings(basic_timeliness=True)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    try:
        with clinical.selected(SOURCE):
            yield Batch(service, engine, settings)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_mandatory_progress_survives_preview(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    writes = []

    def write(**values):
        writes.append(values["processed_records"])
        return {"status": "running"}

    writer = worker._OrderedAsyncProgressWriter(job_id="progress", write_fn=write)
    original = writer._run_loop

    async def gated():
        started.set()
        await release.wait()
        await original()

    monkeypatch.setattr(writer, "_run_loop", gated)
    flush = asyncio.create_task(writer.flush_now({"processed_records": 1}))
    await asyncio.wait_for(started.wait(), timeout=3)
    try:
        writer.write_sync_serialized({"processed_records": 2})
    finally:
        release.set()
    result = await asyncio.wait_for(flush, timeout=3)
    await writer.drain()
    await writer.close_and_drain()
    assert writes == [1, 2]
    assert result == {"status": "running"}


@pytest.fixture
def http():
    return _client(OWNER)


def _client(user):
    app = FastAPI()
    app.include_router(qc_sichuan.router)
    app.dependency_overrides[qc_sichuan.get_current_user] = lambda: user
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local/api/v1/qc/sichuan/workspace/",
    )


def _ref(case):
    return keyed_ref("rec", case.as_key(), hmac_key=SIGNING_KEY)


async def _data(http, url):
    response = await http.get(url)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _ready_record(http, case, rules, root="root"):
    record = await _data(http, f"batch-jobs/{root}/records/{_ref(case)}/result")
    latest = await _data(http, (
        f"records/{case.visit_id}/latest-result?institute_id={case.institute_id}"
        f"&patient_id={case.patient_id}"
    ))
    for view in (record, latest):
        assert view["job_id"] == root
        assert view["record_ref"] == _ref(case)
        assert view["state"] == "ready"
        assert view["is_complete"] is True
        assert view["executable_result_count"] == len(rules)
        assert [i["rule_id"] for i in view["items"]] == list(rules)
    assert latest["items"] == record["items"]
    return latest


async def _complete_batch(http, cases=(REF,), rules=RULES):
    detail = await _data(http, "batch-jobs/root")
    listing = await _data(http, "batch-jobs")
    listed = next(j for j in listing["items"] if j["id"] == "root")
    pairs = [(_ref(r), rule) for r in cases for rule in rules]
    for job in (detail, listed):
        assert job["status"] == "completed"
        summary = job["summary"]
        assert summary["execution_status"] == "completed"
        assert summary["complete_record_count"] == len(cases)
        assert summary["partial_record_count"] == 0
        assert summary["executable_result_count"] == len(pairs)
        assert summary["failed_rule_count"] == 0
        assert summary["failed_rule_ids"] == []
    assert [(i["record_ref"], i["rule_id"]) for i in detail["items"]] == pairs
    report = await http.get("batch-jobs/root/export?format=csv")
    assert report.status_code == 200, report.text
    records = csv.reader(report.text.splitlines())
    assert [(r[0], r[1]) for r in records if len(r) > 1 and r[1].startswith("LX0609-")] == pairs


def _active_and_paused():
    requested = (
        set(qc_sichuan.get_luxian_0609_customer_delivery_rule_ids())
        - qc_sichuan.get_luxian_0609_acceptance_only_rule_ids()
        - set(qc_sichuan.LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS)
    )
    rules, paused = materials.partition_luxian_0609_rule_scope(sorted(requested))
    assert (len(rules), len(paused)) == (52, 31)
    return rules, paused


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "active"])
async def test_native_scope(batch, http, scope, monkeypatch):
    assembled = []
    assemble = materials.assembly._assemble_scene_bundle

    def capture(**kwargs):
        assembled.append(CaseRef(kwargs["institute_id"], kwargs["patient_id"], kwargs["visit_id"]))
        return assemble(**kwargs)

    rules = RULES[:1]
    if scope == "active":
        rules, _ = _active_and_paused()
    batch.seed(rules=rules)
    monkeypatch.setattr(materials.assembly, "_assemble_scene_bundle", capture)
    await batch.run()
    assert assembled == [REF]
    assert batch.calls == [(REF.visit_id, tuple(rules))]
    assert [e["result_count"] for e in batch.envelopes()] == [len(rules)]
    async with http:
        result = await _ready_record(http, REF, rules)
        assert next(i for i in result["items"] if i["rule_id"] == RULES[0])["status"] == "compliant"
        await _complete_batch(http, rules=rules)


@pytest.mark.asyncio
async def test_auto_chain(batch, http, monkeypatch):
    a, b, c = RULES
    batch.seed()
    batch.faults[REF.visit_id] = {
        1: {b: "model_transport_error", c: "model_transport_error"},
        2: {c: "model_transport_error"},
    }
    committed = []
    retry = batch.service.retry_batch_job

    def capture_then_retry(**kwargs):
        committed.append(batch.latest())
        return retry(**kwargs)

    monkeypatch.setattr(batch.service, "retry_batch_job", capture_then_retry)
    await batch.run()
    committed.append(batch.latest())
    assert [rules for _, rules in batch.calls] == [RULES, (b, c), (c,)]
    jobs = batch.jobs()
    assert len({row["id"] for row in jobs}) == len(jobs) == 3
    assert [j["status"] for j in jobs] == ["failed", "failed", "completed"]
    attempts = [json.loads(j["items_json"]) for j in jobs]
    assert [[i["rule_id"] for i in items] for items in attempts] == [[a], [b], [c]]
    for n, record in enumerate(committed, start=1):
        assert record["job_id"] == "root"
        assert [i["rule_id"] for i in record["items"]] == list(RULES[:n])
        assert record["is_complete"] == (n == 3)
        assert record["executable_result_count"] == n
    assert len(committed) == 3
    for n, job in enumerate(jobs):
        original = batch.service.get_batch_job_attempt(job_id=job["id"])
        assert original["status"] == job["status"]
        assert [i["rule_id"] for i in original["items"]] == [RULES[n]]
    assert [e["result_count"] for e in batch.envelopes() if e["job_id"] == "root"] == [3]
    # 关闭连接并重新创建无状态服务，验证保存结果与读取不依赖执行进程的内存。
    batch.engine.dispose()
    reopened = workspace.CustomQCWorkspaceService(readonly=True)
    reopened._batch_job_table = batch.service._batch_job_table
    reopened._record_result_envelope_table = batch.service._record_result_envelope_table
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda **kw: reopened)
    async with http:
        result = await _ready_record(http, REF, RULES)
        assert len({i["case_material_fingerprint"] for i in result["items"]}) == 1
        await _complete_batch(http)
        for n, row in enumerate(jobs[1:], start=1):
            # 点开重试后页面按返回的子任务 ID 读取，仅展示当次子集。
            base = f"batch-jobs/{row['id']}"
            attempt = await _data(http, base)
            detail = await _data(http, f"{base}/records/{_ref(REF)}/result")
            assert attempt["status"] == row["status"]
            for view in (attempt, detail):
                assert view["job_id"] == row["id"]
                assert [i["rule_id"] for i in view["items"]] == [RULES[n]]
            exported = await http.get(f"{base}/export?format=csv")
            assert exported.status_code == 200
            csv_rows = csv.reader(exported.text.splitlines())
            assert [r[1] for r in csv_rows if r and r[0] == _ref(REF)] == [RULES[n]]
        assert await _ready_record(http, REF, RULES) == result


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ("serial", "parallel"))
async def test_frozen_order(batch, http, mode):
    batch.seed(refs=(REF, OTHER), mode=mode)
    arrived = asyncio.Event()

    async def reversed_completion(**kwargs):
        if mode == "parallel" and kwargs["bundle"]["visit_id"] == REF.visit_id:
            await asyncio.wait_for(arrived.wait(), timeout=5)
        result = await batch.evaluate(**kwargs)
        arrived.set()
        return result

    batch.evaluator.evaluate_running_final_bundle_input = reversed_completion
    await batch.run()
    assert [v for v, _ in batch.calls] == (
        [OTHER.visit_id, REF.visit_id] if mode == "parallel" else [REF.visit_id, OTHER.visit_id]
    )
    async with http:
        await _complete_batch(http, cases=(REF, OTHER))


@pytest.mark.asyncio
@pytest.mark.parametrize("incremental", (False, True))
@pytest.mark.parametrize("throws", (False, True))
async def test_mixed_failure(batch, http, throws, incremental):
    batch.seed(refs=(REF, OTHER), incremental=incremental)
    batch.faults[OTHER.visit_id] = {1: RuntimeError("synthetic") if throws else {RULES[1]: "model_invalid_output"}}
    await batch.run()
    async with http:
        await _ready_record(http, REF, RULES)
        job = await _data(http, "batch-jobs/root")
        assert job["summary"]["execution_status"] == "partial_failed"
        assert job["summary"]["failed_rule_count"] == (3 if throws else 1)
        assert job["summary"]["executable_result_count"] == (3 if throws else 5)
        assert len(job["failed_records"]) > 0
    assert [e["result_count"] for e in batch.envelopes()] == [3]
    assert not batch.latest(OTHER)["is_complete"]


@pytest.mark.asyncio
async def test_manual_retry_isolated_then_duplicate_and_late_delivery(batch, http):
    batch.seed(refs=(REF, OTHER))
    batch.faults[OTHER.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    await batch.run()
    original = batch.jobs()[0]
    prior = batch.latest()
    assert prior["is_complete"] is True
    child = batch.service.retry_batch_job(job_id="root", created_by="owner")
    assert child["id"] != "root"
    assert child["filters"]["rule_ids"] == [RULES[1]]
    duplicate = batch.service.retry_batch_job(job_id="root", created_by="owner")
    assert duplicate["id"] == child["id"] and duplicate["idempotency_reused"]
    await batch.run(child["id"])
    await batch.run(child["id"])
    await batch.run("root")
    batch.service.fail_batch_job(
        job_id="root", attempt_filters_json=original["filters_json"], error_message="late-old-attempt",
    )
    assert [v for v, _ in batch.calls] == [REF.visit_id, OTHER.visit_id, OTHER.visit_id]
    assert batch.calls[-1][1] == RULES[1:2]
    assert len(batch.jobs()) == 2
    assert batch.jobs()[0]["items_json"] == original["items_json"]
    assert batch.jobs()[0]["error_message"] != "late-old-attempt"
    assert batch.latest()["items"] == prior["items"]
    with batch.engine.connect() as db:
        notices = list(db.execute(sa.select(Notification.__table__)).mappings())
    assert len(notices) == 2
    assert {n["visit_id"] for n in notices} == {REF.visit_id, OTHER.visit_id}
    assert all(n["recipient_id"] == "owner" and n["record_id"] == "root" and not n["is_read"] for n in notices)
    async with http:
        await _ready_record(http, OTHER, RULES)
        await _complete_batch(http, cases=(REF, OTHER))


@pytest.mark.asyncio
async def test_exhausted_automatic_retry_preserves_successes(batch, http):
    batch.seed()
    batch.faults[REF.visit_id] = {i: {RULES[-1]: "model_transport_error"} for i in range(1, 5)}
    await batch.run()
    assert [r for _, r in batch.calls] == [RULES] + [RULES[-1:]] * 3
    assert len(batch.jobs()) == 4
    async with http:
        root = await _data(http, "batch-jobs/root")
        assert [i["rule_id"] for i in root["items"]] == list(RULES[:-1])
        summary = root["summary"]
        assert summary["failed_rule_count"] == 1
        assert summary["execution_status"] == "partial_failed"
        assert summary["automatic_failed_rule_retry"]["status"] == "exhausted"
        assert summary["automatic_failed_rule_retry"]["completed_attempts"] == 3
        assert not batch.latest()["is_complete"]
        assert not batch.envelopes()
        manual = batch.service.retry_batch_job(job_id="root", created_by="owner")
        assert manual["status"] == "queued"
        await batch.run(manual["id"])
        assert [r for _, r in batch.calls] == [RULES] + [RULES[-1:]] * 4
        await _assert_current_views(http, 3)


@pytest.mark.asyncio
async def test_unrelated_root_does_not_supply_missing_rules(batch):
    batch.seed()
    await batch.run()
    first = batch.latest()
    batch.seed("different", clock="09:00:00")
    batch.faults[REF.visit_id] = {2: {RULES[1]: "model_invalid_output"}}
    await batch.run("different")
    later = batch.latest()
    assert first["job_id"] == "root" and first["is_complete"]
    assert later["job_id"] == "different" and not later["is_complete"]
    assert [i["rule_id"] for i in later["items"]] == [RULES[0], RULES[2]]
    assert first["items"][0]["case_material_fingerprint"] != later["items"][0]["case_material_fingerprint"]
    assert [e["job_id"] for e in batch.envelopes()] == ["root"]


@pytest.mark.asyncio
async def test_cancel_during_evaluation_rejects_late_writes(batch):
    batch.seed()
    activated = asyncio.Event()
    release = asyncio.Event()

    async def held(**kwargs):
        activated.set()
        await release.wait()
        return await batch.evaluate(**kwargs)

    batch.evaluator.evaluate_running_final_bundle_input = held
    task = asyncio.create_task(batch.run())
    try:
        await asyncio.wait_for(activated.wait(), timeout=5)
        claim = batch.jobs()[0]["filters_json"]
        assert batch.service.cancel_batch_job(job_id="root", created_by="owner")["status"] == "canceled"
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=10)
    batch.service.update_batch_job_progress(
        job_id="root", step_key="run", rule_index=1, rule_count=3, processed_records=1,
        total_records=1, attempt_filters_json=claim, summary_patch={"late": True},
    )
    batch.service.fail_batch_job(job_id="root", attempt_filters_json=claim, error_message="late-cancel")
    saved = batch.jobs()[0]
    assert saved["status"] == "canceled" and saved["error_message"] != "late-cancel"
    assert "late" not in json.loads(saved["summary_json"])
    assert not batch.envelopes()


def test_legacy_retry_keeps_id(batch):
    """旧版原地重试从入队开始隔离旧回调；只有本轮已领取者能交付。"""
    service = batch.service
    table = service._batch_job_table
    filters = {
        "rule_set_key": "sample_programmatic_v1", "rule_set_version": "1.0",
        "rule_ids": ["SC-1", "SC-2"], "record_refs": [REF.as_dict()], "validation_mode": "programmatic",
    }
    record = {**REF.as_dict(), "record_key": REF.as_key(), "record_id": REF.visit_id}
    old = {**record, "rule_id": "SC-1", "status": "compliant", "result_status": "compliant", "is_compliant": True}
    now = datetime.now(timezone.utc)
    with batch.engine.begin() as db:
        db.execute(table.insert().values(
            id="legacy", draft_id="sichuan-rule-library", created_by="owner", scene="running",
            status="failed", rule_code="SC", rule_name="合成", scope="running", job_kind="leaf",
            total_records=1, created_at=now, updated_at=now, record_ids_json=json.dumps([REF.visit_id]),
            filters_json=json.dumps(filters), summary_json=json.dumps({"execution_status": "partial_failed"}),
            items_json=json.dumps([old]), failed_records_json=json.dumps([
                {**record, "rule_id": "SC-2", "error_phase": "result_status", "reason_code": "model_transport_error"}
            ]),
        ))

    def reject_old_callbacks(status):
        before = batch.jobs()
        assert [j["status"] for j in before] == [status]
        service.fail_batch_job(job_id="legacy", error_message="late-old-attempt")
        service.update_batch_job_progress(
            job_id="legacy", step_key="run", rule_index=1, rule_count=2, processed_records=0,
            total_records=1, summary_patch={"stale": True}, items=[], failed_records=[],
        )
        service.complete_batch_job(
            job_id="legacy", summary={"execution_status": "completed", "completed_rule_count": 1},
            items=[old], failed_records=[],
        )
        assert before == batch.jobs()

    retry = service.retry_batch_job(job_id="legacy", created_by="owner")
    assert retry["id"] == "legacy" and retry["filters"]["failed_rule_retry"]["rule_ids"] == ["SC-2"]
    reject_old_callbacks("queued")
    claim = service.mark_batch_job_running(job_id="legacy")
    assert isinstance(claim, str) and claim == batch.jobs()[0]["filters_json"]
    reject_old_callbacks("running")
    results = [old, {**old, "rule_id": "SC-2"}]
    assert service.complete_batch_job(
        job_id="legacy", summary={"execution_status": "completed", "completed_rule_count": 2},
        items=results, failed_records=[], attempt_filters_json=claim,
    )
    reject_old_callbacks("completed")
    assert [r["rule_id"] for r in json.loads(batch.jobs()[0]["items_json"])] == ["SC-1", "SC-2"]


@pytest.mark.asyncio
async def test_worker_barrier_does_not_lose_completed_case(batch, monkeypatch):
    """首例预览有延迟，完整结果刚排队时并发病例发布首条预览。"""
    batch.seed(refs=(REF, OTHER), mode="parallel", incremental=True)
    enqueued = asyncio.Event()
    preview = asyncio.Event()
    writer = worker._OrderedAsyncProgressWriter
    wake = writer._ensure_worker_running
    persisted = []
    update = batch.service.update_batch_job_progress
    delayed = []
    pending = []

    def gate(self):
        if not enqueued.is_set() and self._queue and self._queue[-1][-1] is not None:
            pending.append(self)
            enqueued.set()
            return
        wake(self)

    def observe(**kw):
        result = update(**kw)
        if kw.get("items"):
            saved = batch.jobs()[0]
            rows = json.loads(saved["items_json"])
            persisted.append((kw["processed_records"], kw["rule_index"], [i["visit_id"] for i in rows]))
        return result

    async def interleave(**kwargs):
        from app.services.luxian_0609.live_results import live_result_scope, live_result_sink
        sink = live_result_sink()
        if kwargs["bundle"]["visit_id"] == REF.visit_id:
            with live_result_scope(lambda *a: delayed.append((sink, a))):
                return await batch.evaluate(**kwargs)
        await asyncio.wait_for(enqueued.wait(), timeout=5)

        def publish(*a):
            sink(*a)
            preview.set()
            wake(pending[0])

        with live_result_scope(publish):
            result = await batch.evaluate(**kwargs)
        for first_sink, event in delayed:
            first_sink(*event)
        return result

    monkeypatch.setattr(writer, "_ensure_worker_running", gate)
    monkeypatch.setattr(batch.service, "update_batch_job_progress", observe)
    batch.evaluator.evaluate_running_final_bundle_input = interleave
    await asyncio.wait_for(batch.run(), timeout=15)
    assert enqueued.is_set() and preview.is_set()
    assert (1, len(RULES), [REF.visit_id] * len(RULES)) in persisted
    # 并发预览允许被合并或跳过，但不能冲掉完整结果。
    assert all(visits.count(REF.visit_id) == len(RULES) for n, _, visits in persisted if n >= 1)
    assert batch.jobs()[0]["status"] == "completed"
    assert sorted(e["result_count"] for e in batch.envelopes()) == [3, 3]


@pytest.mark.asyncio
async def test_cross_institute_api_denies_latest(batch):
    batch.seed()
    await batch.run()
    async with _client({**OWNER, "id": "outsider"}) as http:
        response = await http.get(
            f"records/{REF.visit_id}/latest-result?institute_id={REF.institute_id}&patient_id={REF.patient_id}"
        )
        assert response.status_code == 403
        assert _ref(REF) not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ("case_material_fingerprint", "rule_version", "evaluation_horizon"))
async def test_retry_refuses_conflicting_source(batch, field):
    batch.seed()
    batch.faults[REF.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    await batch.run()
    child = batch.service.retry_batch_job(job_id="root", created_by="owner")
    table = batch.service._batch_job_table
    with batch.engine.begin() as db:
        if field == "evaluation_horizon":
            filters = json.loads(batch.jobs()[-1]["filters_json"])
            filters["record_evaluation_snapshot"][0][field] = "2026-06-30"
            db.execute(table.update().where(table.c.id == child["id"]).values(filters_json=json.dumps(filters)))
        else:
            original = json.loads(batch.jobs()[0]["items_json"])
            original[0][field] = "9" * 64 if field == "case_material_fingerprint" else "2026-12-01"
            db.execute(table.update().where(table.c.id == "root").values(items_json=json.dumps(original)))
    await batch.run(child["id"])
    row = batch.jobs()[-1]
    assert row["status"] == "failed"
    code = json.loads(row["summary_json"])["execution_error"]["reason_code"]
    assert code == ("retry_material_identity_mismatch" if field == "case_material_fingerprint"
                    else "retry_result_scope_mismatch")
    assert not batch.envelopes()
    assert batch.service.get_batch_job(job_id="root")["status"] == "failed"


async def _assert_current_views(http, n):
    """仅检查根任务的有效集合，派生任务各自的历史范围不参与核账。"""
    status = "completed" if n == 3 else "failed"
    opposite = "failed" if n == 3 else "completed"
    root = await _data(http, "batch-jobs/root")
    assert root["status"] == status
    assert root["summary"]["executable_result_count"] == n
    assert root["summary"]["failed_rule_count"] == 3 - n
    assert [i["rule_id"] for i in root["items"]] == list(RULES[:n])
    for path in (f"batch-jobs/root/records/{_ref(REF)}/result",
                 f"records/{REF.visit_id}/latest-result?institute_id={REF.institute_id}&patient_id={REF.patient_id}"):
        result = await _data(http, path)
        assert result["job_id"] == "root"
        assert result["is_complete"] is (n == 3)
        assert [i["rule_id"] for i in result["items"]] == list(RULES[:n])
    export = await http.get("batch-jobs/root/export?format=csv")
    assert export.status_code == 200, export.text
    rows = csv.reader(export.text.splitlines())
    assert [r[1] for r in rows if r and r[0] == _ref(REF)] == list(RULES[:n])
    for view in ("", "overview"):
        rows = await _data(http, f"batch-jobs?view={view}&status={status}")
        assert rows["total"] == len(rows["items"])
        assert "root" in {j["id"] for j in rows["items"]}
        assert all(j["status"] == status for j in rows["items"])
        others = await _data(http, f"batch-jobs?view={view}&status={opposite}")
        assert "root" not in {j["id"] for j in others["items"]}


@pytest.mark.asyncio
async def test_each_retry_round_is_visible_in_all_views(batch, http):
    _, b, c = RULES
    batch.seed()
    batch.faults[REF.visit_id] = {
        1: {b: "model_invalid_output", c: "model_invalid_output"},
        2: {c: "model_invalid_output"},
    }
    async with http:
        attempt = "root"
        for n in range(1, 4):
            if n > 1:
                attempt = batch.service.retry_batch_job(job_id=attempt, created_by="owner")["id"]
            await batch.run(attempt)
            ref = tuple(REF)
            summary = batch.service.build_luxian_0609_completed_record_result_summaries(
                record_refs=[REF.as_dict()], include_latest_partial=True, include_rule_set_context=True,
            )[ref]
            assert summary["status"] == "ready"
            assert summary["executable_result_count"] == n
            assert summary.get("failed_rule_count", 0) == 3 - n
            dto = batch.service.build_latest_luxian_0609_record_result_dtos(record_refs=[REF.as_dict()])[ref]
            assert dto["job_id"] == "root"
            assert [i["rule_id"] for i in dto["items"]] == list(RULES[:n])
            await _assert_current_views(http, n)


@pytest.mark.asyncio
async def test_legacy_last_subset_only_reads_full_without_rewriting(batch, http):
    """重建 #190 的存储形态，仅末轮子集有信封，历史失败行尚无材料指纹。"""
    _, b, c = RULES
    batch.seed()
    batch.faults[REF.visit_id] = {
        1: {b: "model_transport_error", c: "model_transport_error"},
        2: {c: "model_transport_error"},
    }
    await batch.run()
    jobs = batch.jobs()
    assert len(jobs) == 3
    last = jobs[-1]
    table = batch.service._batch_job_table
    with sessionmaker(bind=batch.engine).begin() as session:
        session.execute(batch.service._record_result_envelope_table.delete())
        for row in jobs:
            failures = json.loads(row["failed_records_json"] or "[]")
            for item in failures:
                item.pop("case_material_fingerprint", None)
                item.pop("rule_version", None)
            session.execute(table.update().where(table.c.id == row["id"]).values(
                failed_records_json=json.dumps(failures),
            ))
        batch.service._write_record_result_envelopes(
            session, job_row=dict(last), items=json.loads(last["items_json"]), now=last["finished_at"],
        )
    original = batch.envelopes()
    assert [(e["job_id"], e["result_count"]) for e in original] == [(last["id"], 1)]
    async with http:
        await _assert_current_views(http, 3)
    assert original == batch.envelopes()


@pytest.mark.asyncio
async def test_two_case_retry_keeps_distinct_frozen_rule_subsets(batch, http):
    batch.seed(refs=(REF, OTHER), mode="parallel")
    batch.faults[REF.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    batch.faults[OTHER.visit_id] = {1: {RULES[2]: "model_invalid_output"}}
    await batch.run()
    assert not batch.envelopes()
    retry_id = batch.service.retry_batch_job(job_id="root", created_by="owner")["id"]
    await batch.run(retry_id)
    assert sorted(batch.calls[2:]) == sorted([(REF.visit_id, RULES[1:2]), (OTHER.visit_id, RULES[2:])])
    envelopes = batch.envelopes()
    assert len(envelopes) == 4
    assert {(e["job_id"], e["visit_id"], e["result_count"]) for e in envelopes} == {
        (job, r.visit_id, count) for r in (REF, OTHER) for job, count in (("root", 3), (retry_id, 1))
    }
    async with http:
        await _complete_batch(http, cases=(REF, OTHER))
        subset = await _data(http, f"batch-jobs/{retry_id}")
        assert [(i["record_ref"], i["rule_id"]) for i in subset["items"]] == [
            (_ref(REF), RULES[1]), (_ref(OTHER), RULES[2]),
        ]
        for case, rule in ((REF, RULES[1]), (OTHER, RULES[2])):
            detail = await _data(http, f"batch-jobs/{retry_id}/records/{_ref(case)}/result")
            assert [i["rule_id"] for i in detail["items"]] == [rule]
            assert detail["is_complete"]
            await _ready_record(http, case, RULES)


@pytest.mark.asyncio
async def test_complete_catalog_retry_preserves_rule_versions_and_paused_counts(batch, http):
    rules, paused = _active_and_paused()
    batch.seed(rules=rules, paused=paused)
    batch.faults[REF.visit_id] = {1: {RULES[1]: "model_transport_error"}}
    await batch.run()
    assert [len(r) for _, r in batch.calls] == [52, 1]
    original = json.loads(batch.jobs()[0]["items_json"])
    versions = {i["rule_id"]: i["rule_version"] for i in original}
    assert len(set(versions.values())) > 1
    assert [e["result_count"] for e in batch.envelopes() if e["job_id"] == "root"] == [83]
    async with http:
        latest = await _data(http, (
            f"records/{REF.visit_id}/latest-result?institute_id={REF.institute_id}&patient_id={REF.patient_id}"
        ))
        assert latest["job_id"] == "root" and latest["is_complete"]
        assert (latest["executable_result_count"], latest["paused_placeholder_count"]) == (52, 31)
        assert {i["rule_id"] for i in latest["items"] if i["status"] == "not_executed"} == set(paused)
        assert all(i["rule_version"] == versions[i["rule_id"]] for i in latest["items"] if i["rule_id"] in versions)


@pytest.mark.asyncio
@pytest.mark.parametrize("incremental", (False, True))
@pytest.mark.parametrize("retry", (False, True))
async def test_rollback_does_not_promote_uncommitted_preview(batch, http, incremental, retry):
    batch.seed(incremental=incremental)
    attempt = "root"
    if retry:
        batch.faults[REF.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
        await batch.run()
        attempt = batch.service.retry_batch_job(job_id="root", created_by="owner")["id"]
    table = batch.service._record_result_envelope_table
    failed_inserts = []

    def fail_insert(conn, cursor, statement, *args):
        if statement.lower().startswith("insert into") and table.name in statement:
            failed_inserts.append(statement)
            raise RuntimeError("合成信封写入失败")

    sa.event.listen(batch.engine, "before_cursor_execute", fail_insert)
    try:
        await batch.run(attempt)
    finally:
        sa.event.remove(batch.engine, "before_cursor_execute", fail_insert)
    assert len(failed_inserts) == 1
    assert not batch.envelopes()
    assert batch.jobs()[-1]["status"] == "failed"
    latest = batch.latest()
    assert not latest["is_complete"]
    async with http:
        failed = await _data(http, f"batch-jobs/{attempt}")
        assert failed["status"] == "failed" and not failed["items"]
        assert not failed["summary"].get("executable_result_count")
        if retry:
            root = await _data(http, "batch-jobs/root")
            assert root["status"] == "failed" and root["summary"]["failed_rule_count"] == 1
            for view in (latest, root):
                assert [i["rule_id"] for i in view["items"]] == [RULES[0], RULES[2]]
            manual = batch.service.retry_batch_job(job_id="root", created_by="owner")
            assert manual["status"] == "queued" and manual["id"] not in {"root", attempt}
            await batch.run(manual["id"])
            assert [rules for _, rules in batch.calls] == [RULES, RULES[1:2], RULES[1:2]]
            assert [e["result_count"] for e in batch.envelopes() if e["job_id"] == "root"] == [3]
            await _assert_current_views(http, 3)
            original = await _data(http, f"batch-jobs/{attempt}")
            assert original["status"] == "failed" and not original["items"]


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_cases", [False, True])
async def test_mixed_retry_manual_after_automatic_subset(batch, http, separate_cases):
    a, b, c = RULES
    target = OTHER if separate_cases else REF
    cases = (REF, OTHER) if separate_cases else (REF,)
    batch.seed(refs=cases)
    batch.faults[REF.visit_id] = {1: {b: "model_transport_error"}}
    batch.faults.setdefault(target.visit_id, {1: {}})[1][c] = "model_invalid_output"
    await batch.run()
    root, auto = batch.jobs()
    assert auto["status"] == "completed"
    calls = [(r.visit_id, RULES) for r in cases] + [(REF.visit_id, (b,))]
    assert batch.calls == calls
    async with http:
        before = await _data(http, "batch-jobs/root")
        assert before["status"] == "failed"
        assert before["summary"]["executable_result_count"] == 3 * len(cases) - 1
        assert before["summary"]["failed_rule_count"] == 1
        assert [i["rule_id"] for i in batch.latest(target)["items"]] == [a, b]
        if separate_cases:
            await _ready_record(http, REF, RULES)
        # 已成功的自动补跑子集不能占用唯一后继 ID，挡住其他规则的手动补跑。
        with pytest.raises(ValueError, match="请从原任务补跑剩余失败规则"):
            batch.service.retry_batch_job(job_id=auto["id"], created_by="owner")
        assert len(batch.jobs()) == 2
        manual = batch.service.retry_batch_job(job_id=root["id"], created_by="owner")
        assert manual["status"] == "queued"
        assert manual["id"] not in {root["id"], auto["id"]}
        duplicate = batch.service.retry_batch_job(job_id=root["id"], created_by="owner")
        assert duplicate["id"] == manual["id"]
        await batch.run(manual["id"])
        assert batch.calls == calls + [(target.visit_id, (c,))]
        await _complete_batch(http, cases=cases)
        for case in cases:
            await _ready_record(http, case, RULES)
    assert [e["result_count"] for e in batch.envelopes() if e["job_id"] == "root"] == [3] * len(cases)
    assert [len(json.loads(j["items_json"])) for j in batch.jobs()] == [3 * len(cases) - 2, 1, 1]


@pytest.mark.asyncio
async def test_canceled_retry_requires_explicit_root_request(batch, http):
    batch.seed()
    batch.faults[REF.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    await batch.run()
    service = batch.service
    first = service.retry_batch_job(job_id="root", created_by="owner")["id"]
    assert service.cancel_batch_job(job_id=first, created_by="owner")["status"] == "canceled"
    await batch.run(first)
    assert len(batch.jobs()) == 2
    assert batch.calls == [(REF.visit_id, RULES)]
    assert not batch.latest()["is_complete"]
    assert not batch.envelopes()

    resumed = service.retry_batch_job(job_id="root", created_by="owner")
    assert resumed["status"] == "queued" and resumed["id"] not in {"root", first}
    await batch.run(resumed["id"])
    assert batch.calls == [(REF.visit_id, RULES), (REF.visit_id, RULES[1:2])]
    assert service.get_batch_job_attempt(job_id=first)["status"] == "canceled"
    async with http:
        await _assert_current_views(http, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["invalid", "version"])
async def test_invalid_retry_chain_degrades_gracefully_across_detail_list_overview_and_siblings(
    batch, http, mode
):
    """F-01 & F-06: 损坏或缺失版本的补跑链降级保留根尝试，所有读入口与健康兄弟任务均不 500/409。"""
    http._transport.raise_app_exceptions = False
    batch.seed(job_id="root", refs=(REF,))
    batch.seed(job_id="sibling-ok", refs=(OTHER,))
    service = batch.service
    batch.faults[REF.visit_id] = {1: {r: "model_invalid_output" for r in RULES[1:]}}
    await batch.run("root")
    await batch.run("sibling-ok")
    child = service.retry_batch_job(job_id="root", created_by="owner")["id"]
    await batch.run(child)

    t = service._batch_job_table
    j = [row for row in batch.jobs() if row["id"] == child][0]
    rows = json.loads(j["items_json"])
    summary = json.loads(j["summary_json"])
    if mode == "invalid":
        rows[0]["case_material_fingerprint"] = "b" * 64
    else:
        summary.pop("frozen_rule_versions", None)
        for r in rows:
            r.pop("rule_version", None)
    with batch.engine.begin() as db:
        db.execute(
            t.update()
            .where(t.c.id == child)
            .values(items_json=json.dumps(rows), summary_json=json.dumps(summary))
        )

    svc_root = service.get_batch_job(job_id="root")
    assert svc_root["status"] == "failed"
    assert svc_root["summary"].get("retry_result_error") in {
        "retry_material_identity_mismatch",
        "retry_result_scope_mismatch",
    }

    async with http:
        detail_resp = await http.get("batch-jobs/root")
        assert detail_resp.status_code == 200, detail_resp.text
        detail_data = detail_resp.json()["data"]
        assert detail_data["status"] == "failed"
        assert len(detail_data["items"]) == 1
        assert detail_data["items"][0]["rule_id"] == RULES[0]

        sibling_resp = await http.get("batch-jobs/sibling-ok")
        assert sibling_resp.status_code == 200, sibling_resp.text
        assert sibling_resp.json()["data"]["status"] == "completed"

        for url in ("batch-jobs", "batch-jobs?view=overview"):
            resp = await http.get(url)
            assert resp.status_code == 200, f"{url}: {resp.text}"
            by_id = {row["id"]: row for row in resp.json()["data"]["items"]}
            assert by_id["root"]["status"] == "failed"
            assert by_id["sibling-ok"]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cancel", "rollback"])
async def test_direct_retry_of_canceled_or_rolled_back_child_rebases_to_root_and_converges(
    batch, http, mode
):
    """F-02: 直接对已取消或落库回滚的补跑子任务发起重试，必须回到根任务补齐且不污染 latest-result。"""
    from datetime import datetime, timedelta

    batch.seed()
    service = batch.service
    batch.faults[REF.visit_id] = {1: {r: "model_invalid_output" for r in RULES[1:]}}
    await batch.run()
    child = service.retry_batch_job(job_id="root", created_by="owner")["id"]

    if mode == "cancel":
        service.cancel_batch_job(job_id=child, created_by="owner")
    else:
        def fail(conn, cursor, stmt, *args):
            if stmt.lower().startswith("insert into") and service._record_result_envelope_table.name in stmt:
                raise RuntimeError("synthetic envelope failure")

        sa.event.listen(batch.engine, "before_cursor_execute", fail)
        try:
            await batch.run(child)
        finally:
            sa.event.remove(batch.engine, "before_cursor_execute", fail)

    nxt = service.retry_batch_job(job_id=child, created_by="owner")
    assert "failed_rule_retry" in nxt["filters"]
    assert nxt["filters"]["retry_lineage"]["root_job_id"] == "root"
    await batch.run(nxt["id"])

    # 即使子任务时间戳晚 60 秒，latest-result 仍必须指向完整 3 规则的根任务，不得退化成 2 规则子集。
    later = datetime.utcnow() + timedelta(seconds=60)
    with batch.engine.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE custom_qc_batch_jobs SET created_at = :t, finished_at = :t, updated_at = :t WHERE id = :id"
            ),
            {"t": later, "id": nxt["id"]},
        )
        conn.execute(
            sa.text(
                "UPDATE luxian_0609_record_result_envelopes SET created_at = :t, updated_at = :t WHERE job_id = :id"
            ),
            {"t": later, "id": nxt["id"]},
        )

    root = service.get_batch_job(job_id="root")
    latest = service.build_latest_single_record_result_dto(**REF.as_dict())
    redo = service.retry_batch_job(job_id="root", created_by="owner")
    assert root["status"] == "completed" and len(root["items"]) == 3
    assert latest["job_id"] == "root" and len(latest["items"]) == 3 and latest["is_complete"] is True
    assert redo["id"] == nxt["id"] and redo["status"] == "completed"
    assert redo.get("idempotency_reused") is True


@pytest.mark.asyncio
async def test_legacy_root_without_frozen_versions_rejects_live_catalog_drift(batch, monkeypatch):
    """F-07: 旧根任务缺 frozen_rule_versions 时严禁回退实时规则目录把不同版本结果静默合入。"""
    from app.services import luxian_0609_rule_catalog as cat
    from app.services.qc_workspace import effective_retry as er

    batch.seed()
    service = batch.service
    batch.faults[REF.visit_id] = {1: {RULES[1]: "model_invalid_output", RULES[2]: "model_invalid_output"}}
    await batch.run()

    # 剥离旧根任务的 frozen_rule_versions 与 failed_records.rule_version，模拟 #190 历史库形态
    t = service._batch_job_table
    with batch.engine.begin() as conn:
        j0 = dict(conn.execute(sa.select(t).where(t.c.id == "root")).mappings().one())
        s0 = json.loads(j0["summary_json"])
        s0.pop("frozen_rule_versions", None)
        fr0 = json.loads(j0["failed_records_json"])
        for row in fr0:
            row.pop("rule_version", None)
        conn.execute(
            t.update().where(t.c.id == "root").values(
                summary_json=json.dumps(s0), failed_records_json=json.dumps(fr0)
            )
        )

    orig_load = cat.load_luxian_0609_rules

    def bumped_catalog():
        rows = [dict(r) for r in orig_load()]
        for r in rows:
            if r["rule_id"] in (RULES[1], RULES[2]):
                r["rule_version"] = "v999-live-drift"
        return rows

    monkeypatch.setattr(cat, "load_luxian_0609_rules", bumped_catalog)
    j1 = service.retry_batch_job(job_id="root", created_by="owner")
    await batch.run(j1["id"])
    # 即使写入阶段已拦截或手工篡改版本，resolve_current 均不得把 v999-live-drift 合入完成状态
    with batch.engine.begin() as conn:
        j1_row = dict(conn.execute(sa.select(t).where(t.c.id == j1["id"])).mappings().one())
        if j1_row["items_json"]:
            items1 = json.loads(j1_row["items_json"])
            for it in items1:
                it["rule_version"] = "v999-live-drift"
            s1 = json.loads(j1_row["summary_json"] or "{}")
            s1["frozen_rule_versions"] = {RULES[1]: "v999-live-drift", RULES[2]: "v999-live-drift"}
            conn.execute(
                t.update().where(t.c.id == j1["id"]).values(
                    items_json=json.dumps(items1), summary_json=json.dumps(s1)
                )
            )

    root_after = service.get_batch_job(job_id="root")
    assert root_after["status"] == "failed"
    assert all(it.get("rule_version") != "v999-live-drift" for it in root_after["items"])
    with sessionmaker(bind=batch.engine)() as s:
        row0 = s.execute(sa.select(t).where(t.c.id == "root")).mappings().one()
        try:
            resolved = er.resolve_current(s, t, row0, decode=workspace._row_to_batch_job)
        except Exception:
            resolved = None
        if resolved is not None:
            assert resolved["status"] == "failed"
            assert all(it.get("rule_version") != "v999-live-drift" for it in resolved["items"])


@pytest.mark.asyncio
async def test_top_level_evaluation_horizon_mismatch_blocks_retry_merge(batch):
    """F-14: 顶层 filters.evaluation_horizon 被篡改时必须拒绝合并。"""
    batch.seed()
    service = batch.service
    batch.faults[REF.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    await batch.run()
    j1 = service.retry_batch_job(job_id="root", created_by="owner")["id"]
    await batch.run(j1)
    t = service._batch_job_table
    with batch.engine.begin() as conn:
        row = dict(conn.execute(sa.select(t).where(t.c.id == j1)).mappings().one())
        f1 = json.loads(row["filters_json"])
        f1["evaluation_horizon"] = "2020-01-01"
        conn.execute(t.update().where(t.c.id == j1).values(filters_json=json.dumps(f1)))
    root = service.get_batch_job(job_id="root")
    assert root["status"] == "failed"
    assert root["summary"].get("retry_result_error") == "retry_result_scope_mismatch"


@pytest.mark.asyncio
async def test_recovered_root_aligned_across_eval_items_sample_pool_analytics_and_legacy_workstation(batch):
    """F-03, F-04, F-05: 补齐根任务在明细表、样本池、分析鉴权与旧库工作站摘要全部一致可见。"""
    from app.routers import qc_analytics
    from app.services.qc_workspace.evaluation_items_store import (
        create_qc_evaluation_items_table,
        query_evaluation_items_page,
        query_job_rule_breakdown,
    )

    create_qc_evaluation_items_table(batch.engine)
    batch.seed()
    service = batch.service
    batch.faults[REF.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    await batch.run()
    j1 = service.retry_batch_job(job_id="root", created_by="owner")["id"]
    await batch.run(j1)

    with sessionmaker(bind=batch.engine)() as s:
        # F-03: qc_evaluation_items 按 root_job_id 聚合必须含补跑后的全部 3 条规则且无重复计数
        breakdown = query_job_rule_breakdown(s, root_job_id="root")
        assert {row["rule_id"] for row in breakdown} == set(RULES)
        assert sum(row["total_count"] for row in breakdown) == 3
        page = query_evaluation_items_page(s, root_job_id="root", page=1, page_size=20)
        assert page["total"] == 3
        assert {row["rule_id"] for row in page["items"]} == set(RULES)

        # F-04: resolve_effective_batch_job_statuses 与 qc_analytics._authorize_batch_job_access 均识别为 completed
        statuses = service.resolve_effective_batch_job_statuses(s, ["root"])
        assert statuses["root"] == "completed"
        row_info = qc_analytics._authorize_batch_job_access(
            s,
            job_id="root",
            current_user={"id": "owner", "roles": ["admin"], "institute_id": REF.institute_id},
        )
        assert row_info["job"]["status"] == "completed"

    # F-05: 移除根信封模拟 #190 历史库，include_latest_partial=False 仍须只读识别补齐后的 completed 根任务
    with batch.engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM luxian_0609_record_result_envelopes WHERE job_id = 'root'"))
    summaries = service.build_luxian_0609_completed_record_result_summaries(
        record_refs=[REF.as_dict()], include_latest_partial=False
    )
    entry = summaries[(REF.institute_id, REF.patient_id, REF.visit_id)]
    assert entry["status"] == "ready"
    assert entry["job_id"] == "root"
    assert entry["execution_status"] == "completed"


@pytest.mark.asyncio
async def test_status_pagination_filter_on_mixed_recovered_failed_and_legacy_jobs(batch):
    """S4 分页优化正确性：含已补齐根任务、真正失败任务、完成任务与旧库无信封补齐根任务时的总数、分页与隔离。"""
    batch.seed(job_id="job-ok", refs=(REF,))
    batch.seed(job_id="job-fail", refs=(OTHER,))
    batch.seed(job_id="job-rec-env", refs=(REF,))
    batch.seed(job_id="job-rec-legacy", refs=(OTHER,))
    service = batch.service

    batch.faults[REF.visit_id] = {1: {}}
    await batch.run("job-ok")

    batch.faults[OTHER.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    await batch.run("job-fail")

    batch.faults[REF.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    await batch.run("job-rec-env")
    j1 = service.retry_batch_job(job_id="job-rec-env", created_by="owner")["id"]
    batch.faults[REF.visit_id] = {1: {}}
    await batch.run(j1)

    batch.faults[OTHER.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    await batch.run("job-rec-legacy")
    j2 = service.retry_batch_job(job_id="job-rec-legacy", created_by="owner")["id"]
    batch.faults[OTHER.visit_id] = {1: {}}
    await batch.run(j2)
    # 模拟 #190 历史库：移除 job-rec-legacy 的根信封，验证无信封路径同样可被状态筛选识别为 completed
    with batch.engine.begin() as conn:
        conn.execute(
            sa.text("DELETE FROM luxian_0609_record_result_envelopes WHERE job_id = 'job-rec-legacy'")
        )

    comp = service.list_batch_job_overviews(status="completed", page=1, page_size=2, created_by="owner")
    comp_all = service.list_batch_job_overviews(status="completed", page=1, page_size=20, created_by="owner")
    comp_ids = {item["id"] for item in comp_all.items}
    assert {"job-ok", "job-rec-env", "job-rec-legacy"}.issubset(comp_ids)
    assert "job-fail" not in comp_ids
    assert comp.total == comp_all.total
    assert len(comp.items) == 2

    failed = service.list_batch_job_overviews(status="failed", page=1, page_size=20, created_by="owner")
    failed_ids = {item["id"] for item in failed.items}
    assert "job-fail" in failed_ids
    assert not ({"job-ok", "job-rec-env", "job-rec-legacy"} & failed_ids)

    # 租户/创建者隔离：other-owner 看不到 owner 的任务
    other_owner = service.list_batch_job_overviews(status="completed", page=1, page_size=20, created_by="other-owner")
    assert other_owner.total == 0 and other_owner.items == []


def test_native_fast_path_and_owned_finalizer_preserve_immutability_and_contracts():
    """验证吸收自 #192 的 owned finalizer 不污染调用方入参且不跳过任何合同校验。"""
    from copy import deepcopy
    from app.services.luxian_0609.canonical_result_finalizer import (
        finalize_luxian_0609_canonical_result,
        finalize_luxian_0609_executor_customer_display_facts,
    )

    sample = {
        "rule_id": "LX0609-01-01-01",
        "rule_code": "LX0609-01-01-01",
        "rule_name": "入院记录24小时内完成",
        "status": "compliant",
        "result_status": "compliant",
        "display_status": "compliant",
        "is_compliant": True,
        "reason_code": "requirement_within_threshold",
        "findings": "入院记录在24小时内完成。",
        "customer_display_facts": {"hours": 3.5},
    }
    before = deepcopy(sample)
    out_facts, _ = finalize_luxian_0609_executor_customer_display_facts(
        result=sample, raw_facts=sample["customer_display_facts"]
    )
    assert sample == before, "公开函数 finalize_luxian_0609_executor_customer_display_facts 不得修改调用方入参"
    assert out_facts is not sample["customer_display_facts"]

    out_canon = finalize_luxian_0609_canonical_result(sample)
    assert sample == before, "公开函数 finalize_luxian_0609_canonical_result 不得修改调用方入参"
    assert out_canon is not sample
    assert out_canon["result_status"] == "compliant"
    assert out_canon["status"] == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "invalid", "version", "legacy", "legacy_no_evidence"])
async def test_stage1_unified_status_filter_and_version_proof_across_all_views(batch, http, mode):
    """阶段一 ①+②+F-13：统一当前有效状态、逐规则版本核验与零子集重复计数，全读入口完全一致。"""
    batch.seed()
    service = batch.service
    batch.faults[REF.visit_id] = {1: {r: "model_invalid_output" for r in RULES[1:]}}
    await batch.run()
    child = service.retry_batch_job(job_id="root", created_by="owner")["id"]
    await batch.run(child)

    t = service._batch_job_table
    j0, j1 = batch.jobs()
    rows = json.loads(j1["items_json"])
    sm = json.loads(j1["summary_json"])
    with batch.engine.begin() as db:
        if mode == "invalid":
            rows[0]["case_material_fingerprint"] = "b" * 64
        elif mode == "version":
            sm.pop("frozen_rule_versions", None)
            for r in rows:
                r.pop("rule_version", None)
        elif mode == "legacy":
            # 旧根任务缺 frozen_rule_versions 且失败规则记录为 vPrevious，绝不能被同轮其他规则版本背书。
            root_sm = json.loads(j0["summary_json"])
            root_sm.pop("frozen_rule_versions", None)
            failed = json.loads(j0["failed_records_json"])
            failed[0]["rule_version"] = "vPrevious"
            db.execute(
                t.update()
                .where(t.c.id == "root")
                .values(summary_json=json.dumps(root_sm), failed_records_json=json.dumps(failed))
            )
        elif mode == "legacy_no_evidence":
            # 旧根任务既无 frozen_rule_versions 又无失败规则 rule_version，无证据禁止自动合并。
            root_sm = json.loads(j0["summary_json"])
            root_sm.pop("frozen_rule_versions", None)
            failed = json.loads(j0["failed_records_json"])
            for r in failed:
                r.pop("rule_version", None)
            db.execute(
                t.update()
                .where(t.c.id == "root")
                .values(summary_json=json.dumps(root_sm), failed_records_json=json.dumps(failed))
            )
        db.execute(
            t.update()
            .where(t.c.id == child)
            .values(items_json=json.dumps(rows), summary_json=json.dumps(sm))
        )

    expected_status = "completed" if mode == "normal" else "failed"
    expected_count = 3 if mode == "normal" else 1
    expected_rules = list(RULES) if mode == "normal" else [RULES[0]]

    async with http:
        detail = await _data(http, "batch-jobs/root")
        assert detail["status"] == expected_status
        assert [i["rule_id"] for i in detail["items"]] == expected_rules

        # 普通列表与 overview 必须先于分页按同一权威状态筛选，且不把补跑子集重复计入主列表（F-13）。
        for view in ("", "overview"):
            for st in ("completed", "failed"):
                page = await _data(http, f"batch-jobs?view={view}&status={st}")
                roots = [j["status"] for j in page["items"] if j["id"] == "root"]
                assert roots == ([st] if expected_status == st else []), (mode, view, st, page)
                assert page["total"] == (1 if expected_status == st else 0), (mode, view, st, page)
                assert child not in {j["id"] for j in page["items"]}

        # 最新单病例、批内单病例与导出均与根详情保持一致，不采信已失信的旧根信封。
        for path in (
            f"batch-jobs/root/records/{_ref(REF)}/result",
            f"records/{REF.visit_id}/latest-result?institute_id={REF.institute_id}&patient_id={REF.patient_id}",
        ):
            rec = await _data(http, path)
            assert rec["job_id"] == "root"
            assert rec["is_complete"] is (mode == "normal")
            assert [i["rule_id"] for i in rec["items"]] == expected_rules

        export = await http.get("batch-jobs/root/export?format=csv")
        assert export.status_code == 200
        exported_rules = [r[1] for r in csv.reader(export.text.splitlines()) if r and r[0] == _ref(REF)]
        assert exported_rules == expected_rules

    # 旁路状态解析与病历池摘要同样与单一权威状态一致。
    with sessionmaker(bind=batch.engine)() as s:
        assert service.resolve_effective_batch_job_statuses(s, ["root"])["root"] == expected_status
    summary_strict = service.build_luxian_0609_completed_record_result_summaries(
        record_refs=[REF.as_dict()], include_latest_partial=False
    )[(REF.institute_id, REF.patient_id, REF.visit_id)]
    if mode == "normal":
        assert summary_strict["status"] == "ready"
        assert summary_strict["executable_result_count"] == 3
    else:
        assert summary_strict["status"] == "not_run"
    summary_partial = service.build_luxian_0609_completed_record_result_summaries(
        record_refs=[REF.as_dict()], include_latest_partial=True
    )[(REF.institute_id, REF.patient_id, REF.visit_id)]
    assert summary_partial["status"] == "ready"
    assert summary_partial["executable_result_count"] == expected_count


@pytest.mark.asyncio
async def test_stage1_analytics_unified_role_policy_and_child_attempt_lineage(batch):
    """阶段一 ③+④：分析路由统一医生角色策略，区分根任务合法派生链与子任务原轮详情，防止跨用户越权。"""
    from app.routers import qc_analytics as q
    from app.services.qc_workspace.evaluation_items_store import create_qc_evaluation_items_table

    create_qc_evaluation_items_table(batch.engine)
    batch.seed()
    batch.faults[REF.visit_id] = {1: {RULES[1]: "model_invalid_output"}}
    await batch.run()
    child = batch.service.retry_batch_job(job_id="root", created_by="owner")["id"]
    await batch.run(child)

    app = FastAPI()
    app.include_router(q.router)
    active_user = {"id": "owner", "roles": ["doctor"], "role": "doctor", "institute_id": REF.institute_id}
    app.dependency_overrides[q.get_current_user] = lambda: active_user

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local/api/v1/qc/analytics/jobs/",
    ) as client:
        # 1. 普通医生访问本人任务：不得返回 data_gap/technical_error，且 rule-breakdown 不把未完成写成合规。
        for query in ("", "?status=data_gap", "?status=technical_error"):
            r_doc = await client.get(f"root/items{query}")
            assert r_doc.status_code == 200
            doc_items = r_doc.json()["data"]["items"]
            assert not any(
                it["status"] in ("data_gap", "technical_error", "uncertain", "not_executed")
                for it in doc_items
            )
        r_doc_br = await client.get("root/rule-breakdown")
        assert r_doc_br.status_code == 200
        for row in r_doc_br.json()["data"]["rules"]:
            assert row["data_gap"] == 0 and row["technical_error"] == 0 and row["compliant"] == 0

        # 2. 质控管理员查看根任务（完整合法派生链 3 项）与补跑子任务（仅本轮原轮 1 项，不为空且不混入根尝试）。
        active_user.update(role="qc_manager", roles=["qc_manager"])
        r_root = await client.get("root/items")
        assert r_root.status_code == 200
        root_items = r_root.json()["data"]["items"]
        assert len(root_items) == 3
        assert {it["rule_id"] for it in root_items} == set(RULES)

        r_child = await client.get(f"{child}/items")
        assert r_child.status_code == 200
        child_items = r_child.json()["data"]["items"]
        assert len(child_items) == 1
        assert child_items[0]["rule_id"] == RULES[1]
        assert child_items[0]["job_id"] == child

        r_child_br = await client.get(f"{child}/rule-breakdown")
        assert r_child_br.status_code == 200
        assert [r["rule_id"] for r in r_child_br.json()["data"]["rules"]] == [RULES[1]]

        # 3. 篡改子任务材料指纹使派生链失信后，根任务 /items 仅保留原轮 2 项，不得混入失信子任务结果。
        t = batch.service._batch_job_table
        j1 = [row for row in batch.jobs() if row["id"] == child][0]
        tampered_rows = json.loads(j1["items_json"])
        tampered_rows[0]["case_material_fingerprint"] = "b" * 64
        with batch.engine.begin() as db:
            db.execute(t.update().where(t.c.id == child).values(items_json=json.dumps(tampered_rows)))
        r_root_degraded = await client.get("root/items")
        assert r_root_degraded.status_code == 200
        degraded_items = r_root_degraded.json()["data"]["items"]
        assert len(degraded_items) == 2
        assert {it["rule_id"] for it in degraded_items} == {RULES[0], RULES[2]}

        # 4. 非本人账号访问子任务返回统一 404，防止跨用户/跨机构越权。
        active_user.update(id="other-user", role="qc_manager", roles=["qc_manager"])
        r_other = await client.get(f"{child}/items")
        assert r_other.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "control",
        "two",
        "terminal",
        "marker",
        "error",
        "malformed_provenance",
        "malformed_versions",
        "malformed_receipt",
    ],
)
async def test_stage1_r2_boundary_matrix_unified_delivery_and_analytics_fail_closed(
    batch, http, monkeypatch, mode
):
    """阶段一第二轮：缺终态/缺补跑标记/畸形元数据/解析异常全部按单一权威有效交付失败闭合，全入口一致。"""
    from app.routers import qc_analytics as q
    from app.services.qc_workspace.evaluation_items_store import create_qc_evaluation_items_table

    create_qc_evaluation_items_table(batch.engine)
    http._transport.raise_app_exceptions = False
    batch.seed()
    service = batch.service
    batch.faults[REF.visit_id] = {1: {r: "model_invalid_output" for r in RULES[1:]}}
    if mode == "two":
        batch.faults[REF.visit_id][2] = {RULES[2]: "model_invalid_output"}
    await batch.run()
    child = service.retry_batch_job(job_id="root", created_by="owner")["id"]
    await batch.run(child)
    if mode == "two":
        child2 = service.retry_batch_job(job_id="root", created_by="owner")["id"]
        await batch.run(child2)

    j = batch.jobs()[1]
    t = service._batch_job_table
    with batch.engine.begin() as db:
        if mode == "terminal":
            sm = json.loads(j["summary_json"])
            sm.pop("execution_status")
            db.execute(t.update().where(t.c.id == child).values(summary_json=json.dumps(sm)))
        elif mode == "marker":
            f = json.loads(j["filters_json"])
            f.pop("failed_rule_retry")
            db.execute(t.update().where(t.c.id == child).values(filters_json=json.dumps(f)))
        elif mode == "error":
            rows = json.loads(j["items_json"])
            rows[0]["case_material_fingerprint"] = "b" * 64
            db.execute(t.update().where(t.c.id == child).values(items_json=json.dumps(rows)))
        elif mode == "malformed_provenance":
            sm = json.loads(j["summary_json"])
            sm["material_provenance"] = ["legacy"]
            db.execute(t.update().where(t.c.id == child).values(summary_json=json.dumps(sm)))
        elif mode == "malformed_versions":
            sm = json.loads(j["summary_json"])
            sm["frozen_rule_versions"] = ["2026-06-09"]
            db.execute(t.update().where(t.c.id == child).values(summary_json=json.dumps(sm)))
        elif mode == "malformed_receipt":
            rows = json.loads(j["items_json"])
            rows[0]["applicability_receipt"] = ["corrupt"]
            db.execute(t.update().where(t.c.id == child).values(items_json=json.dumps(rows)))

    is_complete_expected = mode in ("control", "two")
    expected_status = "completed" if is_complete_expected else "failed"
    expected_rules = list(RULES) if is_complete_expected else [RULES[0]]

    async with http:
        det = await http.get("batch-jobs/root")
        assert det.status_code == 200
        detail = det.json()["data"]
        assert detail["status"] == expected_status
        assert [i["rule_id"] for i in detail["items"]] == expected_rules

        for path in (
            f"batch-jobs/root/records/{_ref(REF)}/result",
            f"records/{REF.visit_id}/latest-result?institute_id={REF.institute_id}&patient_id={REF.patient_id}",
        ):
            rec_resp = await http.get(path)
            assert rec_resp.status_code == 200
            rec = rec_resp.json()["data"]
            assert rec["job_id"] == "root"
            assert rec["is_complete"] is is_complete_expected
            assert [i["rule_id"] for i in rec["items"]] == expected_rules

        export = await http.get("batch-jobs/root/export?format=csv")
        assert export.status_code == 200
        exported_rules = [r[1] for r in csv.reader(export.text.splitlines()) if r and r[0] == _ref(REF)]
        assert exported_rules == expected_rules

        for view_qs in ("", "&view=overview"):
            comp = await _data(http, f"batch-jobs?status=completed{view_qs}")
            fail = await _data(http, f"batch-jobs?status=failed{view_qs}")
            comp_root_ids = [i["id"] for i in comp["items"] if i["id"] == "root"]
            fail_root_ids = [i["id"] for i in fail["items"] if i["id"] == "root"]
            assert comp_root_ids == (["root"] if is_complete_expected else [])
            assert fail_root_ids == ([] if is_complete_expected else ["root"])
            if mode != "marker":
                assert comp["total"] == (1 if is_complete_expected else 0)
                assert fail["total"] == (0 if is_complete_expected else 1)

    # 病历池摘要严格口径与部分口径一致。
    summary_strict = service.build_luxian_0609_completed_record_result_summaries(
        record_refs=[REF.as_dict()], include_latest_partial=False
    )[(REF.institute_id, REF.patient_id, REF.visit_id)]
    if is_complete_expected:
        assert summary_strict["status"] == "ready"
        assert summary_strict["executable_result_count"] == 3
    elif mode == "marker":
        # marker 剥离了 J1 的 failed_rule_retry，root 的 3 项旧根信封已被拒信（不会出现 3 项）。
        assert summary_strict.get("executable_result_count") != 3
    else:
        assert summary_strict["status"] == "not_run"
    summary_partial = service.build_luxian_0609_completed_record_result_summaries(
        record_refs=[REF.as_dict()], include_latest_partial=True
    )[(REF.institute_id, REF.patient_id, REF.visit_id)]
    assert summary_partial["status"] == "ready"
    assert summary_partial["executable_result_count"] == len(expected_rules)

    # 分析路由：即便派生链解析抛运行时异常（error），仍必须失败闭合仅返回根尝试结果。
    app = FastAPI()
    app.include_router(q.router)
    mgr = {"id": "owner", "role": "qc_manager", "roles": ["qc_manager"], "institute_id": REF.institute_id}
    app.dependency_overrides[q.get_current_user] = lambda: mgr
    if mode == "error":
        def _boom(*args, **kwargs):
            raise RuntimeError("offline resolution failure")

        monkeypatch.setattr(type(service), "resolve_effective_batch_job_lineage", _boom)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local",
    ) as ac:
        r_items = await ac.get(f"{q.router.prefix}/jobs/root/items")
        assert r_items.status_code == 200
        assert len(r_items.json()["data"]["items"]) == len(expected_rules)
        r_br = await ac.get(f"{q.router.prefix}/jobs/root/rule-breakdown")
        assert r_br.status_code == 200
        assert r_br.json()["data"]["total_items"] == len(expected_rules)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_state", ["running", "terminal", "marker"])
async def test_stage1_r2_partial_batch_preserves_complete_case_while_isolating_unrecovered_case(
    batch, http, retry_state
):
    """混批中首轮已成功的病例 A 与补跑进行中/缺终态/缺标记的病例 B 互不串扰。"""
    batch.seed(refs=(REF, OTHER))
    service = batch.service
    batch.faults[OTHER.visit_id] = {1: {r: "model_invalid_output" for r in RULES[1:]}}
    await batch.run()
    child = service.retry_batch_job(job_id="root", created_by="owner")["id"]
    t = service._batch_job_table
    if retry_state == "running":
        with batch.engine.begin() as db:
            db.execute(t.update().where(t.c.id == child).values(status="running"))
    else:
        await batch.run(child)
        j = [row for row in batch.jobs() if row["id"] == child][0]
        with batch.engine.begin() as db:
            if retry_state == "terminal":
                sm = json.loads(j["summary_json"])
                sm.pop("execution_status")
                db.execute(t.update().where(t.c.id == child).values(summary_json=json.dumps(sm)))
            else:
                f = json.loads(j["filters_json"])
                f.pop("failed_rule_retry")
                db.execute(t.update().where(t.c.id == child).values(filters_json=json.dumps(f)))

    async with http:
        det = await _data(http, "batch-jobs/root")
        assert det["status"] == "failed"
        ref_items = [i["rule_id"] for i in det["items"] if i["record_ref"] == _ref(REF)]
        other_items = [i["rule_id"] for i in det["items"] if i["record_ref"] == _ref(OTHER)]
        assert ref_items == list(RULES)
        assert other_items == [RULES[0]]

        rec_ok = await _data(
            http, f"records/{REF.visit_id}/latest-result?institute_id={REF.institute_id}&patient_id={REF.patient_id}"
        )
        assert rec_ok["is_complete"] is True and [i["rule_id"] for i in rec_ok["items"]] == list(RULES)

        rec_partial = await _data(
            http,
            f"records/{OTHER.visit_id}/latest-result?institute_id={OTHER.institute_id}&patient_id={OTHER.patient_id}",
        )
        assert rec_partial["is_complete"] is False and [i["rule_id"] for i in rec_partial["items"]] == [RULES[0]]


@pytest.mark.asyncio
async def test_stage1_r2_same_timestamp_pagination_has_deterministic_tie_breaker(batch):
    """相同 created_at 的多个任务分页排序稳定，按 (created_at DESC, id DESC) 无重复、无漏项。"""
    service = batch.service
    fixed_ts = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
    job_ids = [f"job-tie-{idx:02d}" for idx in range(6)]
    for jid in job_ids:
        batch.seed(job_id=jid)
    t = service._batch_job_table
    with batch.engine.begin() as db:
        db.execute(t.update().where(t.c.id.in_(job_ids)).values(created_at=fixed_ts))

    expected_order = sorted(job_ids, reverse=True)
    for fn in (service.list_batch_jobs, service.list_batch_job_overviews):
        collected = []
        for page in (1, 2, 3):
            res = fn(created_by="owner", page=page, page_size=2)
            assert res.total == 6
            collected.extend(item["id"] for item in res.items)
        assert collected == expected_order
