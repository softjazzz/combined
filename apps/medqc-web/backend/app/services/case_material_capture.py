"""一次病历短只读事务；捕获既有投影和读合同，不新增临床判断。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
import logging
from threading import Event, Lock
import time
from weakref import WeakKeyDictionary

from sqlalchemy import exc as sqlalchemy_errors, inspect

from . import case_material_snapshot as material
from ..database import clinical_connection as clinical

logger = logging.getLogger(__name__)
_business_capture_executors: WeakKeyDictionary[object, ThreadPoolExecutor] = WeakKeyDictionary()
_business_capture_executors_lock = Lock()

_CAPTURE_LOG_CODES = frozenset({
    "material_capture_timeout",
    "material_table_capacity_exceeded",
    "programmatic_material_capacity_exceeded",
    "material_value_type_unsupported",
    "material_snapshot_capacity_exceeded",
    "material_symlink_forbidden",
    "material_schema_mismatch",
    "primary_material_independent_cdm_required",
    "daily_material_independent_cdm_required",
})


def _log_capture_failure(stage, error):
    code = "unknown"
    if isinstance(error, material.MaterialSnapshotError):
        from .material_admission import MESSAGES
        raw_code = str(error)
        if raw_code in MESSAGES or raw_code == "material_capture_cancelled":
            return  # 已有独立的对外原因码，或走既有取消语义。
        if raw_code in _CAPTURE_LOG_CODES:
            code = raw_code
    elif isinstance(error, sqlalchemy_errors.TimeoutError):
        code = "source_connection_pool_timeout"
    elif isinstance(error, sqlalchemy_errors.OperationalError):
        code = "source_database_operational_error"
    elif stage == "snapshot_persist" and isinstance(error, OSError):
        code = "snapshot_io_error"
    if stage == "source_read":
        explicit_stage = getattr(error, "capture_stage", None)
        if explicit_stage == "source_validation":
            stage = explicit_stage
    logger.error("material_capture_failed stage=%s code=%s", stage, code)


def _capture_source(identity):
    from .bundles import assembly
    from .validation_material_source import material_source_schema, is_material_copy

    pdf_copy = is_material_copy(identity[1], identity[2])
    coordinates = dict(zip(("institute_id", "patient_id", "visit_id"), identity))
    # 副本登记与正文必须来自同一个一致性事务，不能先用缓存或另一连接解析schema。
    schema = None if pdf_copy else material_source_schema(default_schema=assembly.default_source_schema(), **coordinates)
    engine = assembly.engine if pdf_copy else assembly.resolve_source_engine(schema)
    if engine is None:
        raise material.MaterialSnapshotError("material_source_unavailable")
    return engine, schema, pdf_copy


def _submit_business_capture(engine, operation, *args, **kwargs):
    """业务库/PDF副本按连接池限流至最多四路取材，避免高并发批量任务挤爆连接池与超时。"""
    pool = engine.pool
    with _business_capture_executors_lock:
        executor = _business_capture_executors.get(pool)
        if executor is None:
            executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="medqc-business-capture")
            _business_capture_executors[pool] = executor
    return executor.submit(copy_context().run, operation, *args, **kwargs)


def _select_capture_submitter(source):
    engine, schema, pdf_copy = source
    if not pdf_copy and schema == "cdm" and clinical.configured():
        return clinical.submit_capture
    if getattr(engine, "pool", None) is not None:
        return _submit_business_capture
    return None


def capture(*, identity, cancellation_check=None, after_table_read=None, evaluation_as_of=None):
    source = _capture_source(identity)
    submitter = _select_capture_submitter(source)
    if submitter is not None:
        return submitter(
            source[0],
            _capture_transaction,
            source,
            identity,
            cancellation_check,
            after_table_read,
            evaluation_as_of,
        ).result()
    return _capture_transaction(
        source,
        identity,
        cancellation_check,
        after_table_read,
        evaluation_as_of,
    )


def _capture_transaction(
    source,
    identity,
    cancellation_check,
    after_table_read=None,
    evaluation_as_of=None,
):
    from .bundles import assembly, current_view, emr_view
    from .luxian_0609 import source_evidence_reader as reader
    from .luxian_0609.clinical_material_policy import CLINICAL_MATERIAL_POLICY_VERSION, clinical_source_keys
    from .sample_programmatic_evidence import capture_programmatic_sources, programmatic_source_tables

    engine, schema, pdf_copy = source
    coordinates = dict(zip(("institute_id", "patient_id", "visit_id"), identity))
    state = {"protocol": material.PROTOCOL, "identity": list(identity), "binding": material.source_binding(identity),
             "schema": schema, "columns": {}, "tables": {}, "queries": {},
             "clinical_material_policy": CLINICAL_MATERIAL_POLICY_VERSION}
    source_statuses: dict[str, str] = {}
    started: float | None = None
    last_cancel_check = 0.0

    def check():
        nonlocal last_cancel_check
        if cancellation_check and time.monotonic() - last_cancel_check >= 0.25:
            last_cancel_check = time.monotonic()
            if cancellation_check():
                raise material.MaterialSnapshotError("material_capture_cancelled")
        if started is not None and time.monotonic() - started > 60:
            raise material.MaterialSnapshotError("material_capture_timeout")

    # 等待取材席位与获取数据库连接不消耗60秒事务预算，进入连接前先核对任务取消状态。
    check()
    with engine.connect() as connection:
        connection = connection.execution_options(isolation_level="REPEATABLE READ")
        with connection.begin():
            started = time.monotonic()
            check()
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL statement_timeout=10000")
            state.update(engine=engine, connection=connection)
            if pdf_copy:
                from .validation_material_source import capture_validation_material
                with material.recording(state):
                    state["validation_material"] = capture_validation_material(connection, identity)
                schema = state["validation_material"]["schema"]
                state["schema"] = schema
            state["read_contract"] = {"schema": schema, "read_only": True,
                                      "isolation_level": "REPEATABLE READ",
                                      "identity_columns": list(coordinates)}
            if pdf_copy:
                state["read_contract"]["table_identity_columns"] = {}
            if clinical.configured() and schema == "cdm":
                from .clinical_source_contract import inspect_source
                from .automatic_material_scope import PROTOCOL, validate_read_contract
                report = inspect_source(connection, check_rows=False, primary_documents_only=True)
                source_statuses = validate_read_contract(report)
                state["read_contract"]["source_report"] = report
                state["automatic_material"] = {"protocol": PROTOCOL, "sources": {}}
            from . import daily_material_projection as daily, primary_material_projection as primary
            if not pdf_copy and primary.enabled():
                if not clinical.configured() or schema != "cdm":
                    raise material.MaterialSnapshotError("primary_material_independent_cdm_required")
                primary.capture_into(state, connection, identity)
            elif not pdf_copy and daily.enabled():
                if not clinical.configured() or schema != "cdm":
                    raise material.MaterialSnapshotError("daily_material_independent_cdm_required")
                state["daily_material_manifest"] = daily.read_manifest(connection, identity)
            with material.recording(state):
                from .frozen_coverage_contract import VIRTUAL_SOURCE_KEYS

                capture_catalog = reader.capture_source_catalog()
                limits = assembly.capture_material_limits()
                raw_names = (
                    set(limits)
                    | set(capture_catalog["native_source_keys"])
                    | set(programmatic_source_tables())
                    | {"mr", "mr_diagnosis", "mr_cost", "mr_surgery", "diagnosis", "inpat_registration"}
                )
                physical_names = {
                    name.split(".")[0]
                    for name in raw_names
                    if str(name).strip().lower() not in VIRTUAL_SOURCE_KEYS
                    and name.split(".")[0].strip().lower() != "evaluation_context"
                }
                names = set(clinical_source_keys(physical_names))
                inspector = inspect(connection)
                # 目录元数据也来自本事务；缺表不与权限错误混为一谈。
                for table in sorted(names):
                    check()
                    state["columns"][table] = tuple(column["name"] for column in inspector.get_columns(table, schema=schema)) if inspector.has_table(table, schema=schema) else ()
                    if pdf_copy and state["columns"][table]:
                        from .clinical_source_contract import material_identity_columns
                        material.validate_table_identity(table, state["columns"][table], identity, ())
                        state["read_contract"]["table_identity_columns"][table] = list(material_identity_columns(table, state["columns"][table]))
                for table in sorted(names):
                    check()
                    status = source_statuses.get(table, "structure_ready") if "automatic_material" in state else "structure_ready"
                    # 不对缺列来源执行不完整 SQL；其他来源仍在本事务捕获。
                    rows = [] if status == "columns_missing" and primary.scope(table) is None else assembly.select_capture_records(schema=schema, table=table, **coordinates, limit=10001)
                    if len(rows) >= 10001:
                        raise material.MaterialSnapshotError("material_table_capacity_exceeded")
                    if pdf_copy and state["columns"][table]:
                        material.validate_table_identity(table, state["columns"][table], identity, rows)
                    state["tables"][table] = rows
                    if "automatic_material" in state:
                        from .automatic_material_scope import describe_source
                        state["automatic_material"]["sources"][table] = describe_source(
                            state["columns"][table], rows,
                            status if state["columns"][table] else "table_missing")
                    if after_table_read:
                        after_table_read(table)
                if "inpat_prescription" in state["tables"] and "inpat_prescription_item" in state["tables"]:
                    from .bundles.discharge_prescriptions import capture_optional_discharge_prescriptions
                    optional_rx = capture_optional_discharge_prescriptions(
                        connection=connection,
                        schema=schema,
                        identity=identity,
                        table_columns=state["columns"],
                    )
                    if optional_rx is not None:
                        state.setdefault("optional_views", {})["discharge_prescriptions"] = optional_rx
                        state["read_contract"]["discharge_prescription_retained"] = True
                if "automatic_material" in state:
                    from .cdm_publication_evidence import read_publication
                    from .frozen_coverage_contract import (
                        COVERAGE_CONTRACT_VERSION,
                        current_coverage_provider,
                        evaluate_source_coverage,
                    )

                    publication = read_publication(connection, state["tables"])
                    state["automatic_material"]["publication"] = publication
                    provider = current_coverage_provider()
                    contract_sources = {}
                    for table, scope in list(state["automatic_material"]["sources"].items()):
                        scope["publication_evidence"] = publication["rows"].get(table, [])
                        scope["publication_metadata_status"] = publication["status"]
                        credential = provider(identity, table) if provider is not None else None
                        read_status = (
                            "table_missing"
                            if not state["columns"].get(table)
                            else (
                                "columns_missing"
                                if source_statuses.get(table) == "columns_missing"
                                else "structure_ready"
                            )
                        )
                        evaluated_scope, contract_entry = evaluate_source_coverage(
                            identity=identity,
                            source_key=table,
                            columns=state["columns"].get(table, ()),
                            rows=state["tables"].get(table, ()),
                            base_scope=scope,
                            read_status=read_status,
                            tables=state["tables"],
                            credential=credential,
                            evaluation_as_of=evaluation_as_of,
                        )
                        state["automatic_material"]["sources"][table] = evaluated_scope
                        contract_sources[table] = contract_entry
                    state["automatic_material"]["coverage_contract"] = {
                        "version": COVERAGE_CONTRACT_VERSION,
                        "provider_mode": "controlled_supply" if provider is not None else "default_unissued",
                        "sources": contract_sources,
                    }
                # 旧程序取证需要完整结构化行，不能以Bundle文本投影代替。
                state["programmatic_sources"] = capture_programmatic_sources(state, check)
                arguments = {**coordinates, "source_schema": schema}
                query_error_tables: set[str] = set()
                truncated_tables: set[str] = set()
                functions = (
                    (reader.read_luxian_0609_course_round_timeline, ("daily_course_record", "senior_course_record")),
                    (reader.has_luxian_0609_current_visit_unstable_order, ("inpat_nondrug_order",)),
                    (reader.read_luxian_0609_severity_order_rows, ("inpat_nondrug_order",)),
                    (reader.read_luxian_0609_exam_lab_order_rows, ("inpat_nondrug_order",)),
                    (reader.read_luxian_0609_rescue_order_rows, ("inpat_nondrug_order",)),
                    (reader.read_luxian_0609_discharge_horizon_rows, ("discharge_record",)),
                )
                for function, target_tables in functions:
                    check()
                    try:
                        result = function(**arguments)
                        if isinstance(result, reader.SnapshotSourceRows) and result.truncated:
                            truncated_tables.update(target_tables)
                    except reader.SourceEvidenceTruncated:
                        truncated_tables.update(target_tables)
                    except reader.SourceEvidenceQueryError:
                        query_error_tables.update(target_tables)
                    except reader.SourceEvidenceUnavailable:
                        pass
                for function, keys in (
                    (reader.read_luxian_0609_snapshot_source_rows, capture_catalog["snapshot_source_keys"]),
                    (reader.read_luxian_0609_native_source_rows, capture_catalog["native_source_keys"]),
                    (reader.read_luxian_0609_runtime_source_rows, capture_catalog["runtime_source_keys"]),
                ):
                    for key in clinical_source_keys(keys):
                        if function is reader.read_luxian_0609_native_source_rows and "." in str(key):
                            continue
                        check()
                        base_table = str(key).split(".")[0]
                        try:
                            result = function(source_key=key, **arguments)
                            if isinstance(result, reader.SnapshotSourceRows) and result.truncated:
                                truncated_tables.add(base_table)
                        except reader.SourceEvidenceTruncated:
                            truncated_tables.add(base_table)
                        except reader.SourceEvidenceQueryError:
                            query_error_tables.add(base_table)
                        except reader.SourceEvidenceUnavailable:
                            pass
                if "automatic_material" in state and (query_error_tables or truncated_tables):
                    from .frozen_coverage_contract import current_coverage_provider, evaluate_source_coverage

                    provider = current_coverage_provider()
                    affected = (query_error_tables | truncated_tables) & set(state["automatic_material"]["sources"])
                    for table in sorted(affected):
                        read_status = "query_error" if table in query_error_tables else "truncated"
                        credential = provider(identity, table) if provider is not None else None
                        updated_scope, contract_entry = evaluate_source_coverage(
                            identity=identity,
                            source_key=table,
                            columns=state["columns"].get(table, ()),
                            rows=state["tables"].get(table, ()),
                            base_scope=state["automatic_material"]["sources"][table],
                            read_status=read_status,
                            tables=state["tables"],
                            credential=credential,
                            evaluation_as_of=evaluation_as_of,
                        )
                        state["automatic_material"]["sources"][table] = updated_scope
                        state["automatic_material"]["coverage_contract"]["sources"][table] = contract_entry
                    encoded_scopes = {
                        table: material.encode(state["automatic_material"]["sources"][table])
                        for table in affected
                    }
                    for recorded in state["queries"].values():
                        val = recorded.get("value") if isinstance(recorded, dict) else None
                        src_rows = val.get("$source_rows") if isinstance(val, dict) else None
                        if isinstance(src_rows, dict):
                            base_table = str(src_rows.get("source_key") or "").split(".")[0]
                            if base_table in encoded_scopes:
                                src_rows["material_scope"] = encoded_scopes[base_table]
                # 调用原投影owner，历史文书直接使用该固定渲染材料而非最新公共Bundle。
                state["documents"] = current_view.assemble_current_documents(**coordinates)
                from .sichuan_qc_service import SichuanQCService
                # 辅助查询也必须保存缺口回执；不能因缺诊断字段中断其他材料，
                # 也不能跳过捕获后让相关规则回查当前库。权限/连接/身份异常仍抛出。
                try:
                    diagnosis = SichuanQCService._resolve_primary_diagnosis_context(**coordinates)
                except reader.SourceEvidenceUnavailable:
                    diagnosis = None
                if diagnosis:
                    departments = {str(row.get("dept_name") or "").strip() for row in state["tables"].get("first_course_record", ())}
                    for department in sorted(departments - {""}):
                        check()
                        # 复用原有最多10份的同病种对照，不新选队列、不改变相似度规则。
                        try:
                            SichuanQCService._load_same_disease_first_course_candidates(
                                institute_id=identity[0],current_patient_id=identity[1],current_visit_id=identity[2],
                                dept_name=department,diagnosis_code=str(diagnosis.get("diagnosis_code") or ""),
                                diagnosis_name=str(diagnosis.get("diagnosis_name") or ""),limit=10)
                        except reader.SourceEvidenceUnavailable:
                            pass  # material_query已保存该调用的缺口，其他文书继续捕获。
                state["domain_names"] = list(emr_view.DOMAIN_LOAD_ORDER)
                check()
            state.pop("engine")
            state.pop("connection")
    # 此处没有源库事务/连接；后续持久化和模型执行不会持有源事务。
    return state


def obtain(job_id, identity, *, retry=False, cancellation_check=None):
    existing = material.load(job_id, identity)
    if existing is not None:
        return existing
    if retry:
        raise material.MaterialSnapshotError("original_task_material_not_retained")
    with _capture_failure("source_read"):
        captured = capture(identity=identity, cancellation_check=cancellation_check)
    with _capture_failure("snapshot_persist"):
        return material.persist(job_id, captured)


_DEFAULT_CAPTURE = capture
_DEFAULT_OBTAIN = obtain


async def obtain_for_batch(job_id, identity, *, retry=False, cancellation_check=None):
    """批任务异步等待来源池的取材席位，快照落盘和后续执行均在席位之外。"""
    if retry or obtain is not _DEFAULT_OBTAIN or capture is not _DEFAULT_CAPTURE:
        return await asyncio.to_thread(obtain, job_id, identity, retry=retry, cancellation_check=cancellation_check)
    existing = await asyncio.to_thread(material.load, job_id, identity)
    if existing is not None:
        return existing
    cancelled = Event()

    def check_cancelled():
        return cancelled.is_set() or bool(cancellation_check and cancellation_check())

    with _capture_failure("source_read"):
        source = await asyncio.to_thread(_capture_source, identity)
        submitter = _select_capture_submitter(source)
        if submitter is not None:
            queued = submitter(source[0], _capture_transaction, source, identity, check_cancelled)
            try:
                captured = await asyncio.wrap_future(queued)
            except asyncio.CancelledError:
                cancelled.set()
                queued.cancel()
                raise
        else:
            captured = await asyncio.to_thread(_capture_transaction, source, identity, check_cancelled)
    with _capture_failure("snapshot_persist"):
        return await asyncio.to_thread(material.persist, job_id, captured)


@contextmanager
def _capture_failure(stage):
    try:
        yield
    except material.MaterialSnapshotError as error:
        _log_capture_failure(stage, error)
        raise
    except Exception as error:
        if type(error).__name__ == "QCJobCancelled":
            raise
        _log_capture_failure(stage, error)
        raise material.MaterialSnapshotError("material_capture_failed") from None


def pdf_retry_materials(job, lookup):
    """PDF重试准入只依赖已保存任务链、可信三键及原快照，不查询当前登记。"""
    from .material_job_lineage import MaterialLineageError

    try:
        return _pdf_retry_materials(job, lookup)
    except MaterialLineageError:
        # 不暴露内部链字段；仅转换解析器自身的合同拒绝，不吞任意ValueError。
        raise material.MaterialSnapshotError("material_retry_lineage_invalid") from None


def _pdf_retry_materials(job, lookup):
    from .material_job_lineage import _filters, _refs, resolve_material_job_id
    from .qc_workspace.failed_rule_retry import FAILED_RULE_RETRY_FILTER_KEY, FAILED_RULE_RETRY_SCHEMA_VERSION
    from .validation_material_source import is_material_copy, material_source_schema

    filters, _ = _filters(job)
    retry_scope = filters.get(FAILED_RULE_RETRY_FILTER_KEY)
    failed_retry = isinstance(retry_scope, dict) and retry_scope.get("schema_version") == FAILED_RULE_RETRY_SCHEMA_VERSION
    if filters.get("retry_lineage") is None and not failed_retry:
        return None
    raw_refs = filters.get("record_refs") or []
    if not any(isinstance(ref, dict) and is_material_copy(ref.get("patient_id", ""), ref.get("visit_id", "")) for ref in raw_refs):
        return None
    accepted = _refs(filters)
    from .clinical_sources import saved_snapshot
    if saved_snapshot(filters)["id"] != "legacy_pg":
        raise material.MaterialSnapshotError("material_identity_or_source_mismatch")
    selected = _refs(retry_scope) if failed_retry else accepted
    if not selected.issubset(accepted) or not all(
        patient.startswith("pdfp_") and visit.startswith("pdfv_") for _, patient, visit in accepted
    ):
        raise material.MaterialSnapshotError("material_identity_or_source_mismatch")
    owner = resolve_material_job_id(job, lookup)
    result = {}
    for identity in sorted(selected):
        frozen = material.load(owner, identity)
        if frozen is None:
            raise material.MaterialSnapshotError("original_task_material_not_retained")
        # 冻结登记也必须是该完整身份/schema；只存在同名任务文件并不足够。
        with material.activate(frozen):
            material_source_schema(default_schema=frozen["schema"], requested_schema=frozen["schema"],
                                   **dict(zip(("institute_id", "patient_id", "visit_id"), identity)))
        result[identity] = frozen
    return result
