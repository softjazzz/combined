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
@pytest.mark.parametrize("incremental", (False, True))
async def test_rollback_does_not_promote_uncommitted_preview(batch, http, incremental):
    batch.seed(incremental=incremental)
    attempt = "root"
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
