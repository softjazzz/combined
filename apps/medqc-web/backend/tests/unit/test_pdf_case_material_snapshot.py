"""1026副本任务材料的不可变来源合同；只使用合成身份、配置和临时文件。"""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from sqlalchemy.engine import make_url

from app.database import clinical_connection as clinical, connection as business
from app.services import case_material_snapshot as material

IDENTITY = ("SYNTHETIC-I", "pdfp_SYNTHETIC", "pdfv_SYNTHETIC")


@pytest.fixture
def business_source(monkeypatch, tmp_path):
    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path))
    engine = SimpleNamespace(url=make_url("postgresql://synthetic@invalid.test/synthetic"))
    monkeypatch.setattr(business, "engine", engine)
    return engine


def test_pdf_binding_uses_business_source_and_ignores_independent_selection(business_source):
    with clinical.selected({"id": "legacy_pg", "binding": ""}):
        binding = material.source_binding(IDENTITY)
        state = {"protocol": material.PROTOCOL, "identity": list(IDENTITY), "binding": binding,
                 "schema": "pdfmat_012345abcdef", "tables": {"daily_course_record": [{"record_content": "v1"}]}}
        frozen = material.persist("pdf-task", state)
    with clinical.selected({"id": "independent_cdm", "binding": "other-cdm"}):
        assert material.load("pdf-task", IDENTITY)["fingerprint"] == frozen["fingerprint"]
    business_source.url = make_url("postgresql://synthetic@invalid.test/another_source")
    with pytest.raises(material.MaterialSnapshotError, match="source_mismatch"):
        material.load("pdf-task", IDENTITY)


def test_recording_cannot_open_another_source_connection():
    engine = SimpleNamespace(connect=lambda: pytest.fail("跨来源连接不得进入捕获"))
    with material.recording({"engine": object(), "connection": object()}):
        with pytest.raises(material.MaterialSnapshotError, match="source_mismatch"):
            with material.source_connection(engine):
                pass


def test_recording_cannot_create_session_for_another_source():
    with material.recording({"engine": object(), "connection": object()}):
        with pytest.raises(material.MaterialSnapshotError, match="source_mismatch"):
            material.session_bind(object())


def test_pdf_retry_replays_original_without_reopening_current_source(monkeypatch, business_source):
    from app.services import case_material_capture as capture
    state = {"protocol": material.PROTOCOL, "identity": list(IDENTITY),
             "binding": material.source_binding(IDENTITY), "schema": "pdfmat_012345abcdef",
             "tables": {"daily_course_record": [{"record_content": "v1"}]}}
    frozen = material.persist("pdf-original", state)
    monkeypatch.setattr(capture, "capture", lambda **_: pytest.fail("重试不得补造当前材料"))
    assert capture.obtain("pdf-original", IDENTITY, retry=True) == frozen
    with pytest.raises(material.MaterialSnapshotError, match="original_task_material_not_retained"):
        capture.obtain("pdf-old-without-snapshot", IDENTITY, retry=True)


@pytest.mark.parametrize("missing_identity_column,row_identity_valid,diagnosis_without_value", [
    (False, True, False), (True, True, False), (False, False, False), (True, False, False),
    (False, True, True),
])
def test_pdf_capture_validates_registry_in_the_single_readonly_transaction(monkeypatch, business_source, missing_identity_column, row_identity_valid, diagnosis_without_value):
    from app.services import case_material_capture as capture, validation_material_source as registry
    from app.services import sample_programmatic_evidence as evidence, daily_material_projection as daily
    from app.services.bundles import assembly, current_view
    from app.services.luxian_0609 import source_evidence_reader as reader
    # 服务模块有函数默认参数引用；先加载，避免临时reader替身泄漏到后续测试。
    from app.services.sichuan_qc_service import SichuanQCService  # noqa: F401

    events = []
    class Connection:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            events.append("closed")
        def execution_options(self, **options):
            assert options == {"isolation_level": "REPEATABLE READ"}
            return self
        def begin(self):
            return nullcontext()
        def begin_nested(self):
            return nullcontext()
        def exec_driver_sql(self, sql):
            events.append(sql)
    connection = Connection()
    business_source.connect = lambda: connection
    monkeypatch.setattr(assembly, "engine", business_source)
    monkeypatch.setattr(assembly, "_material_limits_for_variants", lambda **_: {"daily_course_record": 10, "patient_information": 1})
    def register(conn, identity):
        assert conn is connection and identity == IDENTITY
        assert "SET TRANSACTION READ ONLY" in events
        events.append("registry")
        return {"identity": list(identity), "schema": "pdfmat_012345abcdef", "original_document_ids": ["SYNTHETIC-D"]}
    monkeypatch.setattr(registry, "capture_validation_material", register, raising=False)
    monkeypatch.setattr(registry, "material_source_schema", lambda **_: pytest.fail("登记不能先读当前连接"))
    monkeypatch.setattr(capture, "inspect", lambda conn: SimpleNamespace(
        has_table=lambda table, schema: table in {"daily_course_record", "patient_information"} or (diagnosis_without_value and table == "diagnosis"),
        get_columns=lambda table, schema: [{"name": key} for key in (
            ("institute_id", "patient_id", "visit_id", "diagnosis_no", "diagnosis_type") if table == "diagnosis"
            else ("institute_id", "patient_id", "patient_name") if table == "patient_information"
            else ("institute_id", "patient_id", "visit_id", "document_id", "record_content"))
            if not (missing_identity_column and key == "institute_id")]))
    def select(**kwargs):
        assert events[-1] == "registry"
        assert material.context()["connection"] is connection
        assert kwargs["schema"] == "pdfmat_012345abcdef"
        if kwargs["table"] == "patient_information":
            return [{"institute_id": IDENTITY[0] if row_identity_valid else "OTHER-I", "patient_id": IDENTITY[1], "patient_name": "合成患者"}]
        return [{**dict(zip(("institute_id", "patient_id", "visit_id"), IDENTITY)), "document_id": "SYNTHETIC-D", "record_content": "v1"}] if kwargs["table"] == "daily_course_record" else []
    monkeypatch.setattr(assembly, "_select_records", select)
    monkeypatch.setattr(evidence, "capture_programmatic_sources", lambda state, check: {"daily_course_record": {"rows": state["tables"]["daily_course_record"]}})
    monkeypatch.setattr(current_view, "_assemble_current_documents", lambda **_: {"documents": [{"content": "v1"}]})
    monkeypatch.setattr(daily, "enabled", lambda: True)
    for name in ("read_luxian_0609_course_round_timeline", "has_luxian_0609_current_visit_unstable_order",
                 "read_luxian_0609_severity_order_rows", "read_luxian_0609_exam_lab_order_rows",
                 "read_luxian_0609_rescue_order_rows", "read_luxian_0609_discharge_horizon_rows",
                 "read_luxian_0609_snapshot_source_rows", "read_luxian_0609_native_source_rows",
                 "read_luxian_0609_runtime_source_rows"):
        monkeypatch.setattr(reader, name, lambda **_: None)
    with clinical.selected({"id": "independent_cdm", "binding": "unrelated-source"}):
        if missing_identity_column or not row_identity_valid:
            with pytest.raises(material.MaterialSnapshotError, match="source_mismatch"):
                capture.obtain("pdf-captured", IDENTITY)
            assert material.load("pdf-captured", IDENTITY) is None
            return
        frozen = capture.obtain("pdf-captured", IDENTITY)
    assert events[-1] == "closed"
    assert frozen["schema"] == "pdfmat_012345abcdef"
    assert frozen["validation_material"]["original_document_ids"] == ["SYNTHETIC-D"]
    assert frozen["read_contract"]["read_only"] is True
    assert "daily_material_manifest" not in frozen
    assert "connection" not in frozen and "engine" not in frozen
    assert frozen["programmatic_sources"]["daily_course_record"]["rows"][0]["record_content"] == "v1"
    assert frozen["read_contract"]["table_identity_columns"]["patient_information"] == ["institute_id", "patient_id"]
    with material.activate(frozen):
        # 无diagnosis表的缺口已保留，不阻断其他正文保存或回查当前库。
        with pytest.raises(reader.SourceEvidenceUnavailable):
            SichuanQCService._resolve_primary_diagnosis_context(**dict(zip(("institute_id", "patient_id", "visit_id"), IDENTITY)))
        rows = material.frozen_rows(frozen["schema"], "patient_information", IDENTITY, 1)
    assert rows[0]["patient_name"] == "合成患者" and "visit_id" not in rows[0]


@pytest.mark.asyncio
async def test_worker_captures_pdf_and_binds_every_result_item(monkeypatch, business_source):
    from app.services import sichuan_workspace_batch_worker as worker, case_material_capture as capture
    from app.services.bundles import assembly
    from test_qc_sichuan_batch_throughput import _WorkspaceStub, _ServiceStub
    workspace = _WorkspaceStub()
    workspace.job["record_ids"] = [IDENTITY[2]]
    workspace.job["record_refs"] = [dict(zip(("institute_id", "patient_id", "visit_id"), IDENTITY))]
    workspace.collect_records = lambda **_: [{**dict(zip(("institute_id", "patient_id", "visit_id"), IDENTITY)),
                                              "record_id": IDENTITY[2], "scope": "final"}]
    service = _ServiceStub(status_by_rule={key: "non_compliant" for key in ("SC-001", "SC-002", "SC-003")})
    business_source.dialect = SimpleNamespace(name="postgresql")
    monkeypatch.setattr(assembly, "engine", business_source)
    captures = []
    def obtain(job_id, identity, **kwargs):
        captures.append(identity)
        return {"schema": "pdfmat_012345abcdef", "fingerprint": "a" * 64, "identity": list(identity)}
    def project(**kwargs):
        assert material.current()["identity"] == list(IDENTITY)
        return {"medical_text": "SYNTHETIC-FROZEN"}
    monkeypatch.setattr(capture, "obtain", obtain)
    monkeypatch.setattr(assembly, "_assemble_scene_bundle", project)
    monkeypatch.setattr(worker, "get_product_activation_service", lambda: SimpleNamespace(enforce=lambda: None))
    def unexpected_failure(error):
        raise error
    monkeypatch.setattr(worker, "safe_exception_failure", unexpected_failure)
    async def evaluate_fixture(**kwargs):
        return await service.evaluate_document(document_id=IDENTITY[2], content="SYNTHETIC", rule_ids=kwargs.get("rule_ids"))
    monkeypatch.setattr(worker, "evaluate_running_final_bundle", evaluate_fixture)
    async def provider():
        return service
    with clinical.selected({"id": "legacy_pg", "binding": ""}):
        await worker.run_sichuan_workspace_batch_job(workspace.job["id"], workspace=workspace, qc_service_provider=provider)
    assert captures == [IDENTITY]
    assert workspace.items
    assert all(item["case_material_fingerprint"] == "a" * 64 for item in workspace.items)


@pytest.mark.parametrize("saved", [None, "a" * 64, "b" * 64])
def test_worker_binds_receipt_without_overwriting_mismatched_material(saved):
    from app.services.sichuan_workspace_batch_worker import _bind_item_material
    receipt = {"rule_id": "SYNTHETIC-RULE"}
    if saved is not None:
        receipt["material_fingerprint"] = saved
    item = {"applicability_receipt": receipt}
    if saved == "b" * 64:
        with pytest.raises(material.MaterialSnapshotError, match="source_mismatch"):
            _bind_item_material(item, "a" * 64)
    else:
        bound = _bind_item_material(item, "a" * 64)
        assert bound["case_material_fingerprint"] == bound["applicability_receipt"]["material_fingerprint"] == "a" * 64
        assert bound["applicability_receipt"] is not receipt
    assert receipt.get("material_fingerprint") == saved


@pytest.mark.asyncio
async def test_pdf_batch_capture_is_bounded_to_four_and_isolated_from_cdm_pool(monkeypatch, business_source):
    import asyncio
    from threading import Event, Lock
    from sqlalchemy import create_engine
    from sqlalchemy.pool import QueuePool
    from app.services import case_material_capture as capture
    from app.services.bundles import assembly

    engine = create_engine("sqlite:///:memory:", poolclass=QueuePool, pool_size=4, max_overflow=1)
    monkeypatch.setattr(business, "engine", engine)
    monkeypatch.setattr(assembly, "engine", engine)
    monkeypatch.setattr(clinical, "submit_capture", lambda *a, **k: pytest.fail("PDF 副本不得借用 CDM 取材池"))

    active, peak = 0, 0
    lock = Lock()
    full, release = Event(), Event()

    def fake_tx(source, identity, cancellation_check, after_table_read=None):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 4:
                full.set()
        release.wait(2)
        with lock:
            active -= 1
        return {
            "protocol": material.PROTOCOL, "identity": list(identity),
            "binding": material.source_binding(identity), "schema": "pdfmat_012345abcdef",
            "tables": {},
        }

    monkeypatch.setattr(capture, "_capture_transaction", fake_tx)
    identities = [("SYNTHETIC-I", f"pdfp_S{i}", f"pdfv_S{i}") for i in range(12)]
    try:
        with clinical.selected({"id": "legacy_pg", "binding": ""}):
            task = asyncio.gather(*(capture.obtain_for_batch("pdf-bounded-job", ident) for ident in identities))
            assert await asyncio.wait_for(asyncio.to_thread(full.wait, 2), 3)
            await asyncio.sleep(0.05)
            assert peak == 4
            release.set()
            results = await task
        assert len(results) == 12
        assert peak == 4
    finally:
        release.set()
        engine.dispose()


def test_capture_timeout_starts_after_connection_acquisition(monkeypatch, business_source):
    from app.services import case_material_capture as capture, validation_material_source as registry
    from app.services import sample_programmatic_evidence as evidence, daily_material_projection as daily
    from app.services.bundles import assembly, current_view
    from app.services.luxian_0609 import source_evidence_reader as reader
    from app.services.sichuan_qc_service import SichuanQCService  # noqa: F401

    clock = [0.0]
    monkeypatch.setattr(capture.time, "monotonic", lambda: clock[0])

    class SlowConnectConnection:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def execution_options(self, **options):
            return self
        def begin(self):
            return nullcontext()
        def exec_driver_sql(self, sql):
            return None

    def slow_connect():
        clock[0] += 75.0  # 模拟连接池等待超过60秒，不得消耗事务预算。
        return SlowConnectConnection()

    business_source.connect = slow_connect
    monkeypatch.setattr(assembly, "engine", business_source)
    monkeypatch.setattr(assembly, "_material_limits_for_variants", lambda **_: {"daily_course_record": 10})
    monkeypatch.setattr(registry, "capture_validation_material", lambda conn, ident: {
        "identity": list(ident), "schema": "pdfmat_012345abcdef", "original_document_ids": [],
    }, raising=False)
    monkeypatch.setattr(capture, "inspect", lambda conn: SimpleNamespace(
        has_table=lambda table, schema: False, get_columns=lambda table, schema: [],
    ))
    monkeypatch.setattr(assembly, "_select_records", lambda **kwargs: [])
    monkeypatch.setattr(evidence, "capture_programmatic_sources", lambda state, check: {})
    monkeypatch.setattr(current_view, "_assemble_current_documents", lambda **_: {"documents": []})
    monkeypatch.setattr(daily, "enabled", lambda: False)
    for name in ("read_luxian_0609_course_round_timeline", "has_luxian_0609_current_visit_unstable_order",
                 "read_luxian_0609_severity_order_rows", "read_luxian_0609_exam_lab_order_rows",
                 "read_luxian_0609_rescue_order_rows", "read_luxian_0609_discharge_horizon_rows",
                 "read_luxian_0609_snapshot_source_rows", "read_luxian_0609_native_source_rows",
                 "read_luxian_0609_runtime_source_rows"):
        monkeypatch.setattr(reader, name, lambda **_: [])
    monkeypatch.setattr(SichuanQCService, "_resolve_primary_diagnosis_context", lambda **_: None)

    state = capture.capture(identity=IDENTITY)
    assert state["schema"] == "pdfmat_012345abcdef"

    # 但事务内真实读取耗时超过60秒时，仍须触发 material_capture_timeout。
    def slow_select(**kwargs):
        clock[0] += 61.0
        return []
    monkeypatch.setattr(assembly, "_select_records", slow_select)
    with pytest.raises(material.MaterialSnapshotError, match="material_capture_timeout"):
        capture.capture(identity=IDENTITY)


@pytest.fixture
def submitted_material(business_source):
    from app.services.clinical_source_contract import KEYS
    from app.services.material_review import _SAMPLE_SURGERY_SOURCES

    schema = "pdfmat_012345abcdef"
    keys = (*_SAMPLE_SURGERY_SOURCES, "inpat_nondrug_order", "admission_record", "inpat_registration",
            "discharge_record", "daily_course_record", "senior_course_record")
    state = {
        "identity": list(IDENTITY), "binding": material.source_binding(IDENTITY), "schema": schema,
        "validation_material": {"identity": list(IDENTITY), "schema": schema, "documents": []},
        "read_contract": {"table_identity_columns": {k: list(KEYS) for k in keys}},
        "tables": {k: [] for k in keys}, "columns": {k: list(KEYS) for k in keys},
    }
    state["tables"]["inpat_nondrug_order"] = [
        dict(zip(KEYS, IDENTITY), order_id="o1", order_name="血常规", order_type="检验", order_status="执行"),
    ]
    return state


@pytest.mark.parametrize("variant", ["other", "surgery", "unknown", "empty", "missing", "automatic", "candidate", "anesthesia"])
def test_pdf_non_surgical_scope_requires_actual_orders_and_no_counter_evidence(submitted_material, variant):
    from app.services.material_review import material_review, sample_has_only_non_surgery_orders

    state = submitted_material
    orders = state["tables"]["inpat_nondrug_order"]
    if variant == "surgery":
        orders[0]["order_type"] = "手术"
    elif variant == "unknown":
        orders[0]["order_status"] = ""
    elif variant == "empty":
        orders.clear()
    elif variant == "missing":
        del state["columns"]["surgery_record"]
    elif variant == "automatic":
        state["automatic_material"] = {"protocol": "cdm-auto-v1"}
    elif variant == "candidate":
        state["validation_material"]["documents"].append({"target_table": "surgery_record", "state": "held"})
    elif variant == "anesthesia":
        state["tables"]["anesthesia_record"].append({"document_id": "A"})
    with material.activate(state):
        assert not sample_has_only_non_surgery_orders()
        with material_review():
            assert sample_has_only_non_surgery_orders() is (variant == "other")


@pytest.mark.parametrize("variant", ["dated", "empty", "no_clock", "truncated", "missing", "auto", "damaged", "filtered", "held"])
def test_only_readable_dated_sample_courses_can_support_interval(submitted_material, variant):
    from app.services.luxian_0609.evidence_material import EvidenceMaterialTruncated
    from app.services.material_review import material_review, sample_course_candidates_read

    keys = ("daily_course_record", "senior_course_record")
    state = submitted_material
    row = {"record_content": "完成查房记录。", "record_time": "2026-01-01 10:00:00"}
    if variant == "no_clock":
        del row["record_time"]
    if variant == "held":
        row["validation_material_state"] = "held"
    if variant == "filtered":
        state["tables"][keys[0]].append({"record_content": "另一条记录"})
    if variant == "damaged":
        row["content_truncated"] = True
    if variant == "auto":
        state["automatic_material"] = {}
    if variant != "empty":
        state["tables"][keys[1]].append(row)

    def read(key):
        if key == keys[0] and variant == "truncated":
            raise EvidenceMaterialTruncated()
        if variant == "filtered" and key == keys[0]:
            return ()
        return state["tables"][key]

    store = SimpleNamespace(rows=read, has_source=lambda key: variant != "missing", permits_absence=lambda key: True)
    with material.activate(state), material_review():
        assert sample_course_candidates_read(store, keys) is (variant == "dated")


@pytest.mark.parametrize("variant", ["normal", "wrong_date", "reversed", "death", "invalid", "live", "duplicate", "conflict"])
def test_pdf_ordinary_discharge_fallback_binds_both_documents(submitted_material, variant):
    from app.services.luxian_0609.affirmative_applicability_evidence import ordinary_discharge_refs
    from app.services.material_review import material_review

    state = submitted_material
    reg = {}
    admission = {"document_id": "A", "admission_datetime": "2026-01-01 10:00:00"}
    discharge = {
        "document_id": "D", "document_title": "出院记录", "discharge_time": "2026-01-04 10:00:00",
        "discharge_condition": "好转出院", "discharge_order": "定期门诊复查",
        "record_content": "治疗后症状明显改善，病情稳定，今日出院，嘱定期门诊复查。",
    }
    if variant == "conflict":
        discharge["discharge_datetime"] = "2026-01-06 10:00:00"
    if variant == "wrong_date":
        discharge["admission_date"] = "2026-01-02"
    if variant == "reversed":
        admission["admission_datetime"] = "2026-01-09 10:00:00"
    if variant == "death":
        discharge["discharge_condition"] = "死亡"
    if variant == "invalid":
        admission["validation_material_state"] = "held"
    if variant == "live":
        state["automatic_material"] = {}
    docs = {"admission_record": [("a", admission)] * (2 if variant == "duplicate" else 1),
            "discharge_record": [("d", discharge)], "inpat_registration": [("r", reg)]}
    store = SimpleNamespace(document_rows=lambda key, snapshot: docs[key])
    snapshot = SimpleNamespace(created_at="2026-01-10 12:00:00")
    with material.activate(state), material_review():
        assert ordinary_discharge_refs(snapshot, store) == (("r", "d", "a") if variant == "normal" else ())
