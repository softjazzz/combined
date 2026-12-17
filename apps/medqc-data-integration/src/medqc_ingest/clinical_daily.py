"""日常病程补充候选：显式病例授权、PG只读源、复用现有抽取和版本投递。

不注册到生产目录。日期只表示本次观测批次日，不是clinical源筛选谓词。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from uuid import UUID, uuid4

from medqc_ingest.config import PostgresSettings, source_zone
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import (
    ErrorKind,
    FieldMapping,
    IngestError,
    InterfaceSpec,
    PublishSpec,
    RunMode,
    advisory_lock_key,
    build_records,
    canonical_json,
    normalize,
    schema_signature,
    sha256_hex,
)
from medqc_ingest.repositories.postgres import (
    PostgresCdmRepository,
    PostgresIngestRepository,
    _connect,
    _ident,
)
from medqc_ingest.service import ExtractResult, ExtractService

INTERFACE = "clinical.public.daily_course_record"
REVISION = "clinical-daily-r2-v1"
KEYS = ("institute_id", "patient_id", "visit_id", "document_id")
COLUMNS = (
    *KEYS,
    "document_title",
    "record_content",
    "record_time",
    "submit_time",
    "modified_time",
    "source_status",
    "source_payload",
)


def require(condition: bool, location: str) -> None:
    if not condition:
        raise IngestError(ErrorKind.CONFIGURATION, location)


def independent_database(settings: PostgresSettings, role: str) -> None:
    production = settings.database == "medqc_sync_" + role and settings.port == 5432
    synthetic = (
        bool(re.fullmatch("delivery_" + role + r"_[a-f0-9]{12}", settings.database))
        and settings.port != 5432
    )
    require(
        settings.host == "127.0.0.1" and (production or synthetic),
        "clinical_independent_" + role + "_required",
    )


def clinical_source_database(settings: PostgresSettings) -> None:
    synthetic = (
        settings.host == "127.0.0.1"
        and settings.port != 5432
        and bool(re.fullmatch(r"medqc_sync_control_acceptance_20991101\d{6}", settings.database))
    )
    require(settings.database == "clinical_data" or synthetic, "clinical_source_database_scope")


@dataclass(frozen=True)
class ClinicalContract:
    """所有列及时间角色需经审批文件显式映射；不从列名猜模板或状态。"""

    columns: tuple[str, ...]
    mappings: tuple[tuple[str, str | None], ...]
    schema: str = "public"
    table: str = "daily_course_record"

    def __post_init__(self) -> None:
        require(
            self.schema == "public" and self.table == "daily_course_record",
            "clinical_daily_object_scope",
        )
        require(
            bool(self.columns) and len(set(self.columns)) == len(self.columns),
            "clinical_daily_columns",
        )
        require(
            all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", x) for x in self.columns),
            "clinical_daily_column_identifier",
        )
        require("record_status" in self.columns, "clinical_record_status_capture_required")
        targets = [k for k, _ in self.mappings]
        require(
            len(set(targets)) == len(targets) and set(targets) == set(COLUMNS[:-1]),
            "clinical_daily_mapping_fields",
        )
        fields = dict(self.mappings)
        require(
            all(fields[k] in self.columns for k in (*KEYS, "record_content")),
            "clinical_daily_key_body_mapping",
        )
        require(
            all(v is None or v in self.columns for v in fields.values()),
            "clinical_daily_mapping_source",
        )
        require(len({fields[k] for k in KEYS}) == 4, "clinical_daily_distinct_keys")

    @property
    def digest(self) -> str:
        return sha256_hex(
            canonical_json(
                {
                    "columns": self.columns,
                    "mappings": self.mappings,
                    "schema": self.schema,
                    "table": self.table,
                }
            )
        )

    @property
    def spec(self) -> InterfaceSpec:
        mappings = tuple(FieldMapping(n, n, "text") for n in COLUMNS)
        return InterfaceSpec(
            INTERFACE,
            INTERFACE,
            1,
            KEYS,
            "sync_material.clinical_daily_current",
            COLUMNS,
            REVISION + ":" + self.digest,
            PublishSpec("sync_material", "clinical_daily_current", KEYS, COLUMNS, mappings),
        )


@dataclass(frozen=True)
class ClinicalScope:
    native_cases: tuple[tuple[str, str, str], ...]
    observation_date: date
    contract_hash: str
    approval_id: str
    enabled: bool = False
    row_cap: int = 20000
    source_identity: tuple[str, int, str] | None = None

    def validate(self, contract: ClinicalContract) -> None:
        require(
            self.enabled and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", self.approval_id)),
            "clinical_daily_not_approved",
        )
        require(
            type(self.observation_date) is date and self.contract_hash == contract.digest,
            "clinical_daily_approval_contract",
        )
        require(
            1 <= len(self.native_cases) <= 20 and 1 <= self.row_cap <= 20000,
            "clinical_daily_scope_budget",
        )
        require(
            len(set(self.native_cases)) == len(self.native_cases), "clinical_daily_scope_duplicate"
        )
        require(
            all(
                len(k) == 3 and all(isinstance(v, str) and v.strip() for v in k)
                for k in self.native_cases
            ),
            "clinical_daily_scope_keys",
        )
        require(
            self.source_identity is not None
            and len(self.source_identity) == 3
            and isinstance(self.source_identity[0], str)
            and bool(self.source_identity[0])
            and isinstance(self.source_identity[1], int)
            and 1 <= self.source_identity[1] <= 65535
            and isinstance(self.source_identity[2], str)
            and bool(self.source_identity[2]),
            "clinical_source_identity_required",
        )

    @property
    def digest(self) -> str:
        return sha256_hex(
            canonical_json(
                {
                    "cases": sorted(self.native_cases),
                    "date": self.observation_date.isoformat(),
                    "contract": self.contract_hash,
                    "approval": self.approval_id,
                    "row_cap": self.row_cap,
                    "source_identity": self.source_identity,
                }
            )
        )


@dataclass(frozen=True)
class MemberScope(ClinicalScope):
    """一次只处理一个锁定版本，避免同病例的兄弟记录进入批次。"""

    document_id: str = ""
    row_hash: str = ""
    manifest_hash: str = ""

    def validate(self, contract: ClinicalContract) -> None:
        super().validate(contract)
        require(
            len(self.native_cases) == self.row_cap == 1
            and bool(self.document_id.strip())
            and all(re.fullmatch(r"[0-9a-f]{64}", h) for h in (self.row_hash, self.manifest_hash))
            and getattr(contract, "lifecycle_mode", None) == "record-hold-v1",
            "member_scope_invalid",
        )

    @property
    def digest(self) -> str:
        return sha256_hex(
            canonical_json([super().digest, self.manifest_hash, self.document_id, self.row_hash])
        )

    def verify(self, payload: Mapping[str, Any], row_hash: str) -> None:
        require(
            tuple(payload[k] for k in KEYS) == (*self.native_cases[0], self.document_id)
            and row_hash == self.row_hash,
            "member_version_mismatch",
        )


class ClinicalAudit(PostgresIngestRepository):
    """失败/缺键/重复键观测也保留；正式raw仍沿用原事务和错误语义。"""

    def __init__(self, settings: PostgresSettings, execution_id: str | None = None) -> None:
        super().__init__(settings)
        self.batch_id: int | None = None
        self.ordinal = 0
        self.execution_id = execution_id

    def start_batch(self, *args: Any) -> int:
        self._control.autocommit = False
        try:
            self.batch_id = super().start_batch(*args)
            if self.execution_id:
                with self._control.cursor() as q:
                    q.execute(
                        "UPDATE sync_ops.clinical_execution SET active_batch_id=%s "
                        "WHERE execution_id=%s",
                        (self.batch_id, self.execution_id),
                    )
            self._control.commit()
        except Exception:
            self._control.rollback()
            raise
        finally:
            self._control.autocommit = True
        self.ordinal = 0
        return self.batch_id

    def capture_metadata(self, contract: ClinicalContract, scope: ClinicalScope) -> None:
        require(self.batch_id is not None, "clinical_capture_batch_missing")
        scope_json = {**asdict(scope), "observation_date": scope.observation_date.isoformat()}
        with self._control.cursor() as q:
            q.execute(
                "INSERT INTO sync_ops.clinical_capture"
                "(batch_id,scope_hash,scope_json,column_names) "
                "VALUES(%s,%s,%s::jsonb,%s::jsonb)",
                (
                    self.batch_id,
                    scope.digest,
                    canonical_json(scope_json),
                    canonical_json(contract.columns),
                ),
            )

    def observe(self, rows: Sequence[Sequence[Any]]) -> None:
        with self._control.cursor() as q:
            q.executemany(
                "INSERT INTO sync_ops.clinical_observation "
                "(batch_id,ordinal,values_json) VALUES(%s,%s,%s::jsonb)",
                [
                    (
                        self.batch_id,
                        self.ordinal + i + 1,
                        canonical_json([normalize(v) for v in row]),
                    )
                    for i, row in enumerate(rows)
                ],
            )
        self.ordinal += len(rows)
        with self._control.cursor() as q:
            q.execute(
                "UPDATE sync_ops.clinical_capture SET observed=%s WHERE batch_id=%s",
                (self.ordinal, self.batch_id),
            )

    def complete(self) -> None:
        with self._control.cursor() as q:
            q.execute(
                "UPDATE sync_ops.clinical_capture SET fully_read=true,observed=%s "
                "WHERE batch_id=%s",
                (self.ordinal, self.batch_id),
            )


class ClinicalPgSource:
    def __init__(
        self,
        settings: PostgresSettings,
        contract: ClinicalContract,
        scope: ClinicalScope,
        audit: ClinicalAudit,
        *,
        connector: Callable[..., Any] = _connect,
    ) -> None:
        scope.validate(contract)
        clinical_source_database(settings)
        require(
            scope.source_identity == (settings.host, settings.port, settings.database),
            "clinical_source_endpoint_mismatch",
        )
        self.settings, self.contract, self.scope, self.audit = settings, contract, scope, audit
        self.connector = connector
        self.connection: Any = None
        self.cursor: Any = None
        self.count = 0
        self.columns = contract.spec.source_columns

    def open(self) -> None:
        self.connection = self.connector(
            self.settings, ErrorKind.SOURCE_CONNECT, "clinical_connect", readonly=True
        )
        with self.connection.cursor() as q:
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            q.execute("SET LOCAL statement_timeout='15s'")
            q.execute("SET LOCAL lock_timeout='3s'")
            q.execute("SELECT current_database(),current_setting('transaction_read_only')")
            require(q.fetchone() == (self.settings.database, "on"), "clinical_readonly_required")

    def query(self, spec: InterfaceSpec, arguments: Sequence[str]) -> ClinicalPgSource:
        require(
            spec == self.contract.spec
            and tuple(arguments) == (self.scope.observation_date.isoformat(),),
            "clinical_query_scope",
        )
        with self.connection.cursor() as q:
            q.execute(
                "SELECT a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s "
                "AND c.relname=%s AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum",
                (self.contract.schema, self.contract.table),
            )
            actual = {r[0] for r in q.fetchall()}
            require(set(self.contract.columns) <= actual, "clinical_native_columns_missing")
            q.execute(
                "SELECT c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=%s AND c.relname=%s",
                (self.contract.schema, self.contract.table),
            )
            require(q.fetchone() == ("r",), "clinical_native_relation_not_approved")
        mapping = dict(self.contract.mappings)
        metadata_check = getattr(self.contract, "validate_native_metadata", None)
        require(
            "is_deleted" not in actual
            or (
                "is_deleted" in self.contract.columns
                and callable(getattr(self.contract, "validate_lifecycle", None))
            ),
            "clinical_is_deleted_contract_required",
        )
        if metadata_check is not None:
            metadata_check(self.connection)

        def key_column(name: str) -> str:
            value = mapping[name]
            if value is None:
                raise IngestError(ErrorKind.CONFIGURATION, "clinical_key_mapping_missing")
            return value

        predicates = " AND ".join(_ident(key_column(k)) + "=%s" for k in KEYS[:3])
        where = " OR ".join("(" + predicates + ")" for _ in self.scope.native_cases)
        parameters = tuple(v for case in self.scope.native_cases for v in case)
        if isinstance(self.scope, MemberScope):
            where += " AND " + _ident(key_column("document_id")) + "=%s"
            parameters += (self.scope.document_id,)
        query = (
            "SELECT "
            + ",".join(map(_ident, self.contract.columns))
            + " FROM "
            + _ident(self.contract.schema)
            + "."
            + _ident(self.contract.table)
            + " WHERE "
            + where
            + " ORDER BY "
            + ",".join(_ident(key_column(k)) for k in KEYS)
        )
        self.cursor = self.connection.cursor(name="clinical_daily_scoped")
        self.cursor.execute(query, parameters)
        self.audit.capture_metadata(self.contract, self.scope)
        return self

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        rows = self.cursor.fetchmany(min(size, self.scope.row_cap - self.count + 1))
        self.audit.observe(rows)
        self.count += len(rows)
        if self.count > self.scope.row_cap:
            raise IngestError(ErrorKind.SOURCE_QUERY, "clinical_read_limit_partial")
        if not rows:
            if isinstance(self.scope, MemberScope):
                require(self.count == 1, "member_source_missing")
            self.audit.complete()
            return []
        output = []
        fields = dict(self.contract.mappings)
        for row in rows:
            require(len(row) == len(self.contract.columns), "clinical_native_width")
            native = dict(zip(self.contract.columns, row, strict=True))
            data = {
                key: native[field] if field is not None else None for key, field in fields.items()
            }
            require(
                tuple(data[k] for k in KEYS[:3]) in self.scope.native_cases,
                "clinical_case_out_of_scope",
            )
            # 时间按原值字符串保存；不做隐式时区/日期补齐。原类型仍在source_payload。
            for key in ("record_time", "submit_time", "modified_time"):
                value = data[key]
                if isinstance(value, datetime):
                    data[key] = value.isoformat()
                require(data[key] is None or isinstance(data[key], str), "clinical_time_scalar")
            require(
                data["record_content"] is None or isinstance(data["record_content"], str),
                "clinical_body_scalar",
            )
            data["source_payload"] = canonical_json(
                {
                    "columns": self.contract.columns,
                    "values": [normalize(v) for v in row],
                }
            )
            for key in ("surgery_process", "surgery_begin_time", "surgery_end_time"):
                if key in data:
                    if isinstance(data[key], datetime):
                        data[key] = data[key].isoformat()
                    require(
                        data[key] is None or isinstance(data[key], str), "clinical_extra_scalar"
                    )
            output.append(tuple(data[k] for k in self.columns))
        if isinstance(self.scope, MemberScope):
            for record in build_records(self.columns, output, KEYS):
                self.scope.verify(record.payload, record.row_hash)
        return output

    def close(self) -> None:
        cursor, self.cursor = self.cursor, None
        connection, self.connection = self.connection, None
        try:
            if cursor is not None:
                cursor.close()
        finally:
            if connection is not None:
                try:
                    connection.rollback()
                finally:
                    connection.close()


def extract_clinical(
    source_settings: PostgresSettings,
    ingest: PostgresSettings,
    contract: ClinicalContract,
    scope: ClinicalScope,
    *,
    chunk_size: int = 200,
    source_factory: Callable[[ClinicalAudit], Any] | None = None,
    execution_id: str | None = None,
    fault: Callable[[str], None] = lambda _: None,
) -> Any:
    scope.validate(contract)
    independent_database(ingest, "ingest")
    assert scope.source_identity is not None
    clinical_source_database(source_settings)
    require(
        scope.source_identity
        == (source_settings.host, source_settings.port, source_settings.database),
        "clinical_source_endpoint_mismatch",
    )
    execution_id = str(UUID(execution_id)) if execution_id else str(uuid4())
    with closing(_connect(ingest, ErrorKind.INGEST_CONNECT, "clinical_execution")) as state:
        state.autocommit = True
        with state.cursor() as q:
            q.execute(
                "INSERT INTO sync_ops.clinical_origin VALUES(%s,%s::jsonb) ON CONFLICT DO NOTHING",
                (contract.spec.name, canonical_json(scope.source_identity)),
            )
            q.execute(
                "SELECT endpoint_json FROM sync_ops.clinical_origin WHERE interface_name=%s",
                (contract.spec.name,),
            )
            require(
                q.fetchone()[0] == list(scope.source_identity), "clinical_source_origin_changed"
            )
            q.execute(
                "SELECT pg_try_advisory_lock(%s)",
                (advisory_lock_key("clinical-execution:" + execution_id),),
            )
            require(q.fetchone()[0], "clinical_execution_busy")
            q.execute(
                "INSERT INTO sync_ops.clinical_execution(execution_id,scope_hash) "
                "VALUES(%s,%s) ON CONFLICT DO NOTHING",
                (execution_id, scope.digest),
            )
            q.execute(
                "SELECT e.scope_hash,e.active_batch_id,b.status,b.rows_fetched,b.rows_inserted,"
                "b.rows_updated,b.rows_unchanged FROM sync_ops.clinical_execution e "
                "LEFT JOIN sync_ops.sync_batch b ON b.batch_id=e.active_batch_id "
                "WHERE execution_id=%s",
                (execution_id,),
            )
            previous = q.fetchone()
            require(previous[0] == scope.digest, "clinical_execution_scope_conflict")
            require(previous[2] != "running", "clinical_execution_running_unconfirmed")
            if previous[2] == "succeeded":
                return ExtractResult(
                    previous[1],
                    dict(
                        zip(
                            ("fetched", "inserted", "updated", "unchanged"),
                            previous[3:],
                            strict=True,
                        )
                    ),
                    schema_signature(contract.spec.source_columns)[0],
                    "held",
                )
        audit = ClinicalAudit(ingest, execution_id)
        factory = (
            (lambda: source_factory(audit))
            if source_factory
            else (lambda: ClinicalPgSource(source_settings, contract, scope, audit))
        )
        start = datetime.combine(scope.observation_date, time.min, source_zone("Asia/Shanghai"))
        result = ExtractService(factory, audit, chunk_size).run(
            contract.spec,
            scope.observation_date.isoformat(),
            RunMode.REPLAY,
            start,
            start + timedelta(days=1),
        )
        fault("after_extract_committed")
        return result


def validate_record_status(payload: Mapping[str, Any], contract: ClinicalContract) -> None:
    """只检查证据和未确认值，不解释删除/有效，不过滤行。NULL不代表有效。"""
    value = payload.get("source_payload")
    require(isinstance(value, str), "clinical_record_status_evidence_missing")
    assert isinstance(value, str)
    try:
        original = json.loads(value)
    except (ValueError, TypeError):
        raise IngestError(
            ErrorKind.PUBLISH_CONTRACT, "clinical_record_status_evidence_missing"
        ) from None
    require(
        isinstance(original, dict)
        and original.get("columns") == list(contract.columns)
        and isinstance(original.get("values"), list)
        and len(original["values"]) == len(contract.columns),
        "clinical_record_status_evidence_missing",
    )
    if getattr(contract, "lifecycle_mode", None) == "record-hold-v1":
        from medqc_ingest.record_lifecycle import RecordLifecycleContract

        require(isinstance(contract, RecordLifecycleContract), "clinical_record_lifecycle_contract")
        admission = contract.lifecycle_admission(original)
        require(admission["action"] in {"USABLE", "HOLD"}, "clinical_record_lifecycle_action")
        return
    if original["values"][contract.columns.index("record_status")] is not None:
        raise IngestError(
            ErrorKind.PUBLISH_CONTRACT, "clinical_record_status_semantics_unconfirmed"
        )
    lifecycle_check = getattr(contract, "validate_lifecycle", None)
    require(
        "is_deleted" not in contract.columns or callable(lifecycle_check),
        "clinical_is_deleted_contract_required",
    )
    if lifecycle_check is not None:
        lifecycle_check(original)


class _ClinicalTarget(PostgresCdmRepository):
    def __init__(self, settings: PostgresSettings, contract: ClinicalContract) -> None:
        super().__init__(settings)
        self.contract = contract

    def upsert_target(self, target: PublishSpec, rows: Sequence[Mapping[str, Any]]) -> int:
        for row in rows:
            validate_record_status(row, self.contract)
        return super().upsert_target(target, rows)


def publish_clinical(
    ingest: PostgresSettings,
    cdm: PostgresSettings,
    contract: ClinicalContract,
    scope: ClinicalScope,
    batch_id: int,
    operation_id: str,
    *,
    fault: Callable[[str], None] = lambda _: None,
) -> Any:
    scope.validate(contract)
    independent_database(ingest, "ingest")
    independent_database(cdm, "cdm")
    audit = PostgresIngestRepository(ingest)
    audit.connect_control()
    locked = False
    try:
        # connect_control幂等；原发布器在同一会话重入原生锁，不跳过其锁检查。
        locked = audit.acquire_lock("extract:" + contract.spec.name)
        if not locked:
            raise IngestError(ErrorKind.LOCK, "clinical_lifecycle_extract_busy")
        with closing(
            _connect(ingest, ErrorKind.INGEST_CONNECT, "clinical_publish_scope", readonly=True)
        ) as c:
            # 原extract锁跨越只读预检及正式发布，阻止检查后的正式抽取修订。
            with c.cursor() as q:
                q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                q.execute("SET LOCAL statement_timeout='15s'")
                q.execute("SET LOCAL lock_timeout='3s'")
                q.execute(
                    "SELECT x.scope_hash,x.fully_read,b.status,b.rows_fetched "
                    "FROM sync_ops.clinical_capture x "
                    "JOIN sync_ops.sync_batch b ON b.batch_id=x.batch_id "
                    "WHERE x.batch_id=%s AND b.interface_name=%s",
                    (batch_id, contract.spec.name),
                )
                row = q.fetchone()
                require(
                    row is not None and tuple(row[:3]) == (scope.digest, True, "succeeded"),
                    "clinical_publish_extract_scope_unconfirmed",
                )
                expected = row[3]
                if isinstance(scope, MemberScope):
                    require(expected == 1, "member_capture_count")
                require(0 <= expected <= scope.row_cap, "clinical_lifecycle_scope_budget")
            from medqc_ingest.daily_reconcile import refresh_clinical_publication

            refresh = getattr(contract, "refresh_publication", refresh_clinical_publication)
            refresh(ingest, cdm, contract, scope, fault=fault)
            captured_generation = None
            for current in (False, True):
                join = (
                    "JOIN sync_delivery.current_revision v ON v.interface_name=m.interface_name "
                    "AND v.source_key_hash=m.source_key_hash "
                    if current
                    else ""
                )
                generation = "v.generation" if current else "m.generation"
                with c.cursor(
                    name="clinical_lifecycle_current" if current else "clinical_lifecycle_batch"
                ) as q:
                    q.execute(
                        "SELECT r.payload,r.row_hash,r.generation FROM sync_delivery.membership m "
                        + join
                        + "JOIN sync_delivery.revision r ON r.generation="
                        + generation
                        + " AND r.interface_name=m.interface_name "
                        "AND r.source_key_hash=m.source_key_hash "
                        "WHERE m.batch_id=%s AND m.interface_name=%s ORDER BY m.source_key_hash",
                        (batch_id, contract.spec.name),
                    )
                    observed = 0
                    while rows := q.fetchmany(200):
                        for payload, row_hash, generation_id in rows:
                            require(
                                sha256_hex(canonical_json(payload)) == row_hash,
                                "clinical_lifecycle_raw_hash",
                            )
                            if isinstance(scope, MemberScope):
                                if current:
                                    require(
                                        generation_id == captured_generation,
                                        "member_generation_changed",
                                    )
                                else:
                                    captured_generation = generation_id
                                scope.verify(payload, row_hash)
                                action = contract.lifecycle_admission(
                                    json.loads(payload["source_payload"])
                                )
                                require(action["action"] == "USABLE", "member_lifecycle_hold")
                            validate_record_status(payload, contract)
                            observed += 1
                    require(observed == expected, "clinical_lifecycle_membership_incomplete")
            result = VersionedPublishService(
                audit,
                _ClinicalTarget(cdm, contract),
                revision=(
                    contract.spec.evidence_version
                    if hasattr(contract, "refresh_publication")
                    else REVISION + ":" + contract.digest
                ),
                fault=fault,
            ).run(
                contract.spec,
                source_date=scope.observation_date,
                batch_ids=[batch_id],
                operation_id=operation_id,
                **({"member_guard": scope.verify} if isinstance(scope, MemberScope) else {}),
            )
            refresh(ingest, cdm, contract, scope, fault=fault)
            return result
    finally:
        if locked:
            audit.release_lock("extract:" + contract.spec.name)
        audit.close()
