"""增量发布：不可变revision、有索引待办和与临床写同事务的目标回执。"""

from __future__ import annotations

import sys
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass, replace
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from medqc_ingest.domain import (
    ErrorKind,
    IngestError,
    InterfaceSpec,
    KeyTracker,
    PublishLineage,
    advisory_lock_key,
    canonical_json,
    project_record,
    schema_signature,
    sha256_hex,
)
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository


def contract_identity(spec: InterfaceSpec, revision: str) -> str:
    # revision显式覆盖转换代码变更；不包含随机job/unit/attempt证据。
    return sha256_hex(
        canonical_json(
            {
                "revision": revision,
                "publish": asdict(spec.publish) if spec.publish else None,
                "source_columns": spec.source_columns,
                "key_fields": spec.key_fields,
            }
        )
    )


def require_delivery_metadata(ingest_settings: Any, cdm_settings: Any) -> None:
    """v2抽取前只读检查，不自动迁移；不读取临床数据。"""
    from medqc_ingest.repositories.postgres import _connect

    for settings, tables in (
        (
            ingest_settings,
            (
                "identity",
                "revision",
                "current_revision",
                "membership",
                "route",
                "pending",
                "destination_binding",
                "destination_anchor",
                "key_contract",
                "key_owner",
            ),
        ),
        (cdm_settings, ("identity", "contract", "receipt", "operation", "operation_item")),
    ):
        with (
            closing(
                _connect(settings, ErrorKind.CONFIGURATION, "delivery_preflight", readonly=True)
            ) as connection,
            connection.cursor() as cursor,
        ):
            for table in tables:
                cursor.execute("SELECT to_regclass(%s)", ("sync_delivery." + table,))
                if cursor.fetchone()[0] is None:
                    raise IngestError(ErrorKind.CONFIGURATION, "delivery_metadata_required")
                # table来自上面的固定内部白名单，仅读列结构并核对SELECT权限。
                cursor.execute(f"SELECT * FROM sync_delivery.{table} LIMIT 0")
            if settings is cdm_settings:
                cursor.execute("SELECT commit_order FROM sync_delivery.operation LIMIT 0")
                cursor.execute("SELECT bootstrap_required FROM sync_delivery.contract LIMIT 0")


def inspect_operation(cdm_settings: Any, operation_id: str) -> dict[str, Any]:
    """恢复核对入口：仅读目标提交回执，返回计数，不含患者键或payload。"""
    from medqc_ingest.repositories.postgres import _connect

    operation_id = str(UUID(operation_id))
    with (
        closing(
            _connect(cdm_settings, ErrorKind.CDM_CONNECT, "delivery_inspect", readonly=True)
        ) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "SELECT interface_name,selected,written FROM sync_delivery.operation "
            "WHERE operation_id=%s",
            (operation_id,),
        )
        row = cursor.fetchone()
        return {
            "operation_id": operation_id,
            "committed": row is not None,
            "interface_name": row[0] if row else None,
            "selected": row[1] if row else 0,
            "written": row[2] if row else 0,
        }


@dataclass(frozen=True)
class DeliveryResult:
    publish_batch_id: int
    selected: int
    written: int
    confirmed_after_recovery: int
    schema_hash: str
    diagnosis_counts: dict[str, int] | None = None


class VersionedPublishService:
    def __init__(
        self,
        audit: PostgresIngestRepository,
        target: PostgresCdmRepository,
        chunk_size: int = 1000,
        *,
        revision: str,
        fault: Callable[[str], None] = lambda _: None,
        daily_clinical_contract: Any = None,
        require_daily_cache_guard: bool = False,
        require_periop_cache_guard: bool = False,
    ) -> None:
        self.audit, self.target, self.chunk_size = audit, target, chunk_size
        self.revision, self.fault = revision, fault
        self.daily_clinical_contract = daily_clinical_contract
        self.require_daily_cache_guard = require_daily_cache_guard
        self.require_periop_cache_guard = require_periop_cache_guard

    def run(
        self,
        spec: InterfaceSpec,
        *,
        source_date: date | None = None,
        batch_ids: list[int] | None = None,
        operation_id: str | None = None,
        member_guard: Callable[[dict[str, Any], str], None] | None = None,
    ) -> DeliveryResult:
        """日期任务必须提供本任务已成功抽取批次，不能用旧日期数据冒充成功。"""
        if spec.publish is None or not self.revision or not 1 <= self.chunk_size <= 5000:
            raise IngestError(ErrorKind.CONFIGURATION, "delivery_configuration")
        if source_date is not None and not batch_ids:
            raise IngestError(ErrorKind.PUBLISH_CONTRACT, "delivery_missing_extract_dependency")
        audit, target = self.audit, self.target
        locked = False
        extract_locked = False
        publish_id = None
        committing = False
        selected = written = recovered = 0
        mapping = contract_identity(spec, self.revision)
        operation_id = str(UUID(operation_id)) if operation_id else str(uuid4())
        scope_hash = sha256_hex(
            canonical_json(
                {
                    "source_date": source_date.isoformat() if source_date else None,
                    "batches": sorted(batch_ids or []),
                }
            )
        )
        schema_hash = schema_signature(spec.source_columns)[0]
        try:
            audit.connect_control()
            locked = audit.acquire_lock("publish:" + spec.name)
            if not locked:
                raise IngestError(ErrorKind.LOCK, "publish_lock_busy")
            from medqc_ingest.supply_versions import DUAL_CLOCK

            dual = spec.name in DUAL_CLOCK and "source_revision" not in spec.source_columns
            diagnosis = spec.name == "web.diagnosis"
            if diagnosis or dual:
                extract_locked = audit.acquire_lock("extract:" + spec.name)
                if not extract_locked:
                    raise IngestError(ErrorKind.LOCK, "extract_lock_busy")
            diag_counts = {} if diagnosis else None
            publish_id = audit.start_publish(spec.name, spec.evidence_version)
            target.begin()
            effective = target.prepare_target_contract(spec.publish)
            mapping = contract_identity(replace(spec, publish=effective), self.revision)
            from medqc_ingest.field_restore import fields_for

            extra = fields_for(spec.name, effective)
            from medqc_ingest import safecheck

            if spec.name == safecheck.NAME and "surgeon_statement" in effective.required_columns:
                if self.revision != "discharge-time-v1:delivery-1":
                    raise IngestError(ErrorKind.CONFIGURATION, "safecheck_incremental_only")
                extra = safecheck.FIELDS
            anesthesia = (
                spec.name == "web.anesthesia_record"
                and "anesthesia_method" in effective.required_columns
            )
            method_upgrade = bool(extra) or anesthesia
            incremental = method_upgrade and self.revision == "discharge-time-v1:delivery-1"
            if method_upgrade:
                if anesthesia:
                    from medqc_ingest.anesthesia_method import insert_new, protect, restore_field
                    extra = ("anesthesia_method",)
                else:
                    from medqc_ingest.field_restore import insert_new, protect, restore_field

                previous = replace(
                    effective,
                    required_columns=tuple(
                        k for k in effective.required_columns if k not in extra
                    ),
                    mappings=tuple(
                        m for m in effective.mappings if m.target not in extra
                    ),
                )
                prior_mapping = contract_identity(
                    replace(spec, publish=previous), self.revision
                )
            tc = target._connection
            ic = audit._control
            with tc.cursor() as c:
                c.execute("SET LOCAL lock_timeout='10s'")
                c.execute(
                    "SELECT pg_advisory_xact_lock_shared(%s)",
                    (advisory_lock_key("delivery:destination"),),
                )
                c.execute(
                    "SELECT pg_advisory_xact_lock(%s)", (advisory_lock_key("target:" + spec.name),)
                )
                c.execute("SELECT epoch::text FROM sync_delivery.identity")
                destination = c.fetchone()[0]
            daily_guard = None
            if (
                spec.name == "web.daily_course_record"
                and effective.qualified_name == "cdm.daily_course_record"
            ):
                from medqc_ingest import daily_dual

                with tc.cursor() as guard:
                    if daily_dual.reverse_enabled(guard):
                        daily_guard = daily_dual
            if self.require_daily_cache_guard and (
                daily_guard is None or self.daily_clinical_contract is None
            ):
                raise IngestError(ErrorKind.PUBLISH_CONTRACT, "daily_cache_guard_missing")
            periop_guard = None
            if self.require_periop_cache_guard:
                from medqc_ingest import periop_cache_guard
                from medqc_ingest.frozen_replay import require_isolated_target

                if target._settings.database == "medqc_sync_cdm":
                    from medqc_ingest.surgery_standard_single import _endpoint

                    _endpoint(target._settings, "cdm")
                    if target._settings.user != "medqc_sync":
                        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "periop_cache_guard_role")
                else:
                    require_isolated_target(target._settings, "cdm")
                with tc.cursor() as guard:
                    if (
                        spec.name in periop_cache_guard.INTERFACES
                        and effective.qualified_name == "cdm." + spec.name.removeprefix("web.")
                        and periop_cache_guard.enabled(guard, effective.table)
                    ):
                        periop_guard = periop_cache_guard
                if periop_guard is None:
                    raise IngestError(ErrorKind.PUBLISH_CONTRACT, "periop_cache_guard_missing")
            self._verify_destination(destination, spec.name)
            with ic.cursor() as c:
                c.execute("SELECT epoch::text FROM sync_delivery.identity")
                source = c.fetchone()[0]
                c.execute(
                    "SELECT column_names FROM sync_ops.source_schema WHERE interface_name=%s "
                    "AND schema_hash=%s",
                    (spec.name, schema_hash),
                )
                metadata = c.fetchone()
                if metadata is None or tuple(metadata[0]) != spec.source_columns:
                    raise IngestError(ErrorKind.PUBLISH_CONTRACT, "raw_schema_missing")
            # 必须先核对当前激活代际，再决定旧 operation 是否仍可恢复。
            with tc.cursor() as c:
                c.execute(
                    "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash) "
                    "VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                    (spec.name, source, mapping),
                )
                c.execute(
                    "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required FROM "
                    "sync_delivery.contract WHERE interface_name=%s",
                    (spec.name,),
                )
                active = c.fetchone()
                if tuple(active[:2]) != (source, mapping):
                    raise IngestError(ErrorKind.PUBLISH_CONTRACT, "delivery_activation_required")
                activation = active[2]
                bootstrap_required = active[3]
                if incremental and (bootstrap_required or source_date is None):
                    raise IngestError(ErrorKind.CONFIGURATION, "incremental_scope_required")
                if bootstrap_required and source_date is not None:
                    raise IngestError(ErrorKind.CONFIGURATION, "delivery_full_bootstrap_required")
            queue_hash = sha256_hex(canonical_json([mapping, activation]))
            # 停用是维护隔离信号；旧operation恢复也不能绕过，不能把漏入队当作零增量。
            if incremental:
                with ic.cursor() as guard:
                    guard.execute(
                        "SELECT active FROM sync_delivery.route WHERE destination=%s "
                        "AND interface_name=%s AND mapping_hash=%s FOR SHARE",
                        (destination, spec.name, queue_hash),
                    )
                    if guard.fetchone() != (True,):
                        raise IngestError(ErrorKind.CONFIGURATION, "upgrade_route_required")
            self._assert_route_active(destination, spec.name, queue_hash)
            with tc.cursor() as c:
                c.execute(
                    "SELECT source_epoch::text,interface_name,mapping_hash,selected,written,"
                    "queue_hash,scope_hash,commit_order "
                    "FROM sync_delivery.operation WHERE operation_id=%s",
                    (operation_id,),
                )
                previous = c.fetchone()
            if previous:
                if tuple(previous[:3]) != (source, spec.name, mapping) or previous[6] != scope_hash:
                    raise IngestError(ErrorKind.PUBLISH_CONTRACT, "delivery_operation_conflict")
                if previous[5] != queue_hash:
                    raise IngestError(ErrorKind.PUBLISH_CONTRACT, "delivery_operation_stale")
                self._recover_operation(
                    operation_id, destination, queue_hash, spec.name, publish_id, previous[7]
                )
                if diagnosis or dual:
                    # 已提交 operation 只包含成功项，遗留未确认键不得在恢复时虚报全批成功。
                    with ic.cursor() as c:
                        c.execute(
                            "SELECT count(*) FROM sync_delivery.pending p WHERE destination=%s "
                            "AND interface_name=%s AND mapping_hash=%s AND desired>acknowledged "
                            "AND (%s::bigint[] IS NULL OR EXISTS (SELECT 1 FROM "
                            "sync_delivery.membership m WHERE m.generation=p.desired "
                            "AND m.batch_id=ANY(%s::bigint[])))",
                            (destination, spec.name, queue_hash, batch_ids, batch_ids),
                        )
                        diag_counts = {"review_rows": c.fetchone()[0]}
                audit.mark_publish_succeeded(publish_id, schema_hash, previous[3], previous[4])
                return DeliveryResult(
                    publish_id, previous[3], previous[4], previous[3], schema_hash, diag_counts
                )
            if source_date is not None:
                with ic.cursor() as c:
                    c.execute(
                        "SELECT batch_id,status,window_start FROM sync_ops.sync_batch "
                        "WHERE interface_name=%s AND batch_id=ANY(%s)",
                        (spec.name, batch_ids),
                    )
                    batches = c.fetchall()
                from medqc_ingest.config import source_zone

                if len(batches) != len(set(batch_ids or [])) or any(
                    b[1] != "succeeded"
                    or b[2].astimezone(source_zone("Asia/Shanghai")).date() != source_date
                    for b in batches
                ):
                    raise IngestError(ErrorKind.PUBLISH_CONTRACT, "delivery_extract_not_succeeded")
            self._register(destination, queue_hash, spec, effective.source_key_fields)
            # 短事务固定generation选择集；服务端游标不会把所有payload拉进内存。
            from medqc_ingest.repositories.postgres import _connect

            read = _connect(
                audit._settings, ErrorKind.INGEST_CONNECT, "delivery_read", readonly=True
            )
            try:
                cursor = read.cursor(name="delivery_revision_stream")
                where = ""
                arguments: list[Any] = [destination, spec.name, queue_hash]
                if source_date is not None:
                    where = (
                        " AND EXISTS(SELECT 1 FROM sync_delivery.membership m "
                        "WHERE m.interface_name=p.interface_name AND "
                        "m.source_key_hash=p.source_key_hash AND m.source_date=%s "
                        "AND m.batch_id=ANY(%s)"
                        + (" AND m.generation=p.desired" if diagnosis or dual else "") + ")"
                    )
                    arguments.extend([source_date, batch_ids])
                cursor.execute(
                    "SELECT r.generation,r.source_key_hash,r.payload,r.completed_at,"
                    "r.batch_id,r.row_hash,r.schema_hash FROM sync_delivery.pending p "
                    "JOIN sync_delivery.revision r ON r.generation=p.desired "
                    "WHERE p.destination=%s AND p.interface_name=%s AND p.mapping_hash=%s "
                    "AND p.desired>p.acknowledged" + where + " ORDER BY p.source_key_hash",
                    arguments,
                )
                keys = KeyTracker()
                confirmed_batches: set[int] = set()
                audit.begin_publish_data()
                if diagnosis:
                    from medqc_ingest.diagnosis import target_checks
                    from collections import Counter

                    frozen = cursor.fetchall()
                    held, diag_present = target_checks(
                        read, tc, audit, replace(spec, publish=effective), frozen,
                        source, mapping, activation, queue_hash,
                    )
                    diag_counts.update(Counter(held.values()))
                    diag_counts.update(review_rows=len(held), diag_insert=0, diag_update=0)
                while rows := (frozen if diagnosis else cursor.fetchmany(self.chunk_size)):
                    if diagnosis:
                        frozen = []
                    for generation, key, payload, completed, batch, row_hash, actual_schema in rows:
                        if member_guard is not None:
                            member_guard(payload, row_hash)
                        if batch not in confirmed_batches:
                            with read.cursor() as confirmation:
                                confirmation.execute(
                                    "SELECT status FROM sync_ops.sync_batch WHERE batch_id=%s",
                                    (batch,),
                                )
                                observed = confirmation.fetchone()
                                if observed and observed[0] == "succeeded":
                                    confirmed_batches.add(batch)
                                else:
                                    confirmation.execute(
                                        "SELECT 1 FROM sync_delivery.membership m "
                                        "JOIN sync_ops.sync_batch b ON b.batch_id=m.batch_id "
                                        "WHERE m.generation=%s AND b.status='succeeded' LIMIT 1",
                                        (generation,),
                                    )
                                    if confirmation.fetchone() is None:
                                        raise IngestError(
                                            ErrorKind.PUBLISH_CONTRACT,
                                            "delivery_source_commit_unconfirmed",
                                        )
                        if actual_schema != schema_hash or set(payload) != set(spec.source_columns):
                            raise IngestError(ErrorKind.PUBLISH_CONTRACT, "raw_schema_mismatch")
                        if any(
                            payload[k] is None
                            or isinstance(payload[k], str)
                            and not payload[k].strip()
                            for k in spec.key_fields
                        ):
                            raise IngestError(ErrorKind.KEY, "raw_key_missing")
                        if getattr(audit, "strict", False) and any(
                            v is not None and not isinstance(v, str) for v in payload.values()
                        ):
                            raise IngestError(
                                ErrorKind.PUBLISH_CONTRACT, "periop_publish_raw_integrity"
                            )
                        if (
                            sha256_hex(canonical_json(payload)) != row_hash
                            or sha256_hex(canonical_json({k: payload[k] for k in spec.key_fields}))
                            != key
                        ):
                            raise IngestError(
                                ErrorKind.PUBLISH_CONTRACT, "raw_content_hash_mismatch"
                            )
                        projected = project_record(spec, payload, completed)
                        if diagnosis and key in held:
                            continue
                        if not diagnosis:  # 诊断已按相同规则批量核对并隔离冲突键。
                            # 查全局 current 的键归属索引，包含窗口外/尚未发布的键。
                            with read.cursor() as ownership:
                                ownership.execute(
                                    "SELECT EXISTS(SELECT 1 FROM sync_delivery.key_owner WHERE "
                                    "interface_name=%s AND mapping_hash=%s AND source_key_hash=%s), "
                                    "EXISTS(SELECT 1 FROM sync_delivery.key_owner a "
                                    "JOIN sync_delivery.key_owner b ON "
                                    "b.interface_name=a.interface_name AND "
                                    "b.mapping_hash=a.mapping_hash AND b.key_hash=a.key_hash "
                                    "AND b.source_key_hash<>a.source_key_hash "
                                    "WHERE a.interface_name=%s AND a.mapping_hash=%s "
                                    "AND a.source_key_hash=%s)",
                                    (spec.name, queue_hash, key, spec.name, queue_hash, key),
                                )
                                present, collision = ownership.fetchone()
                                if not present:
                                    raise IngestError(
                                        ErrorKind.CONFIGURATION, "delivery_key_ownership_missing"
                                    )
                                if collision:
                                    raise IngestError(
                                        ErrorKind.PUBLISH_CONTRACT, "target_key_not_unique"
                                    )
                        keys.extend(
                            [
                                sha256_hex(
                                    canonical_json({k: projected[k] for k in effective.primary_key})
                                )
                            ]
                        )
                        selected += 1
                        with tc.cursor() as c:
                            c.execute(
                                "SELECT generation,mapping_hash,activation FROM "
                                "sync_delivery.receipt WHERE source_epoch=%s AND "
                                "interface_name=%s AND source_key_hash=%s",
                                (source, spec.name, key),
                            )
                            receipt = c.fetchone()
                            if method_upgrade:
                                protect(
                                    c, effective, projected, receipt, activation, generation,
                                    source, key, mapping, prior_mapping, bootstrap_required, incremental,
                                )
                            if receipt and receipt[2] == activation and receipt[0] >= generation:
                                recovered += 1
                            else:
                                if spec.name == "web.consultation_record":
                                    from medqc_ingest.clinical_consult import guard_cache

                                    guard_cache(c, projected)
                                allow_write = daily_guard is None or daily_guard.cache_before_write(
                                    c,
                                    audit._settings,
                                    spec,
                                    projected,
                                    payload,
                                    source,
                                    generation,
                                    key,
                                    operation_id,
                                    self.daily_clinical_contract,
                                )
                                if periop_guard is not None:
                                    allow_write = periop_guard.before_write(
                                        c,
                                        audit._settings,
                                        replace(spec, publish=effective),
                                        projected,
                                        payload,
                                        source,
                                        generation,
                                        key,
                                        operation_id,
                                    )
                                if allow_write:
                                    if method_upgrade and bootstrap_required:
                                        written += restore_field(c, effective, projected)
                                    elif method_upgrade and receipt is None:
                                        written += insert_new(c, effective, projected)
                                    else:
                                        if (incremental and receipt[2] == activation - 1
                                                and spec.name == "web.exam_item_report"):
                                            # 已锁定旧回执和目标键。仅填原空列，其余列仍由原 SQL 守卫核对，
                                            # 如有临床差异，随同一目标事务回滚。
                                            where = " AND ".join(f"{k}=%s" for k in effective.primary_key)
                                            c.execute(
                                                "UPDATE cdm.exam_item_report SET order_id=%s "
                                                "WHERE order_id IS NULL AND " + where,
                                                (projected["order_id"],) + tuple(
                                                    projected[k] for k in effective.primary_key
                                                ),
                                            )
                                        try:
                                            changed = target.upsert_target(effective, [projected])
                                        except IngestError as exc:
                                            # 单行条件写未命中且回读不一致。保留 pending，不登记成功项。
                                            if not dual or exc.location != "supply_version_target":
                                                raise
                                            with audit._publish_data.cursor() as review:
                                                review.execute(
                                                    "INSERT INTO cache_raw.replay_review "
                                                    "(batch_id,interface_name,source_key_hash,row_hash,"
                                                    "reason,observations) VALUES (%s,%s,%s,%s,%s,1) "
                                                    "ON CONFLICT DO NOTHING",
                                                    (batch, spec.name, key, row_hash, exc.location),
                                                )
                                            if diag_counts is None:
                                                diag_counts = {"review_rows": 0}
                                            diag_counts["review_rows"] += 1
                                            selected -= 1
                                            continue
                                        written += changed
                                        if diagnosis:
                                            diag_counts["diag_update" if key in diag_present else "diag_insert"] += changed
                                    if daily_guard is not None or periop_guard is not None:
                                        from medqc_ingest.daily_dual import cache_readback

                                        cache_readback(
                                            c, replace(spec, publish=effective), projected
                                        )
                                    c.execute(
                                        "INSERT INTO sync_delivery.receipt "
                                        "VALUES(%s,%s,%s,%s,%s,%s,%s) "
                                        "ON CONFLICT(source_epoch,interface_name,source_key_hash) "
                                        "DO UPDATE SET generation=excluded.generation,"
                                        "mapping_hash=excluded.mapping_hash,"
                                        "activation=excluded.activation,"
                                        "target_key_hash=excluded.target_key_hash",
                                        (
                                            source,
                                            spec.name,
                                            key,
                                            generation,
                                            mapping,
                                            activation,
                                            sha256_hex(
                                                canonical_json(
                                                    {k: projected[k] for k in effective.primary_key}
                                                )
                                            ),
                                        ),
                                    )
                            c.execute(
                                "INSERT INTO sync_delivery.operation_item VALUES(%s,%s,%s)",
                                (operation_id, key, generation),
                            )
                        audit.write_publish_lineage(
                            publish_id, [PublishLineage(batch, key, row_hash)]
                        )
                        with audit._publish_data.cursor() as c:
                            c.execute(
                                "UPDATE sync_delivery.pending SET acknowledged="
                                "greatest(acknowledged,%s) WHERE destination=%s AND "
                                "interface_name=%s AND mapping_hash=%s AND source_key_hash=%s",
                                (generation, destination, spec.name, queue_hash, key),
                            )
                cursor.close()
            finally:
                read.close()
            with tc.cursor() as c:
                c.execute(
                    "INSERT INTO sync_delivery.operation(operation_id,source_epoch,interface_name,"
                    "mapping_hash,selected,written,queue_hash,scope_hash) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING commit_order",
                    (
                        operation_id,
                        source,
                        spec.name,
                        mapping,
                        selected,
                        written,
                        queue_hash,
                        scope_hash,
                    ),
                )
                commit_order = c.fetchone()[0]
                if method_upgrade and bootstrap_required:
                    # 每个入选源键已逐条锁定旧回执。反查余集，防止空批或漏选清除门禁。
                    c.execute(
                        "SELECT count(*),count(*) FILTER (WHERE activation=%s AND mapping_hash=%s) "
                        "FROM sync_delivery.receipt WHERE source_epoch=%s AND interface_name=%s",
                        (activation, mapping, source, spec.name),
                    )
                    if not selected or selected != written or c.fetchone() != (selected, selected):
                        raise IngestError(
                            ErrorKind.PUBLISH_CONTRACT,
                            "anesthesia_history_scope" if anesthesia else "field_history_scope",
                        )
                if bootstrap_required:
                    c.execute(
                        "UPDATE sync_delivery.contract SET bootstrap_required=false "
                        "WHERE interface_name=%s",
                        (spec.name,),
                    )
            self._write_anchor(destination, spec.name, operation_id, commit_order)
            self.fault("before_cdm_commit")
            committing = True
            target.commit()
            committing = False
            self.fault("after_cdm_commit")
            audit.commit_publish_data()
            self.fault("after_ingest_commit")
            audit.mark_publish_succeeded(publish_id, schema_hash, selected, written)
            return DeliveryResult(publish_id, selected, written, recovered, schema_hash, diag_counts)
        except Exception as error:
            target.rollback()
            audit.rollback_publish_data()
            # COMMIT未知由pipeline转入recovery；已确认目标回执支持后续恢复。
            if publish_id is not None:
                audit.mark_publish_failed(
                    publish_id, "unexpected_error", "commit_cdm" if committing else "delivery_run"
                )
            if not isinstance(error, IngestError) and getattr(error, "pgcode", None):
                if getattr(error, "pgcode", None) == "23505":
                    raise IngestError(ErrorKind.PUBLISH_CONTRACT, "target_key_not_unique") from None
                raise IngestError(
                    ErrorKind.CDM_WRITE, "commit_cdm" if committing else "delivery_storage"
                ) from None
            raise
        finally:
            # _register 只配对内层重入。外层会话锁也须显式逆序释放。
            unwinding = sys.exc_info()[0] is not None
            try:
                with ExitStack() as cleanup:
                    cleanup.callback(audit.close)
                    cleanup.callback(target.close)
                    if locked:
                        cleanup.callback(audit.release_lock, "publish:" + spec.name)
                    if extract_locked:
                        cleanup.callback(audit.release_lock, "extract:" + spec.name)
                    cleanup.callback(audit.drop_publish_data)
            except Exception:
                if not unwinding:
                    raise

    def _recover_operation(
        self,
        operation_id: str,
        destination: str,
        mapping: str,
        interface: str,
        publish_id: int,
        commit_order: int,
    ) -> None:
        """只读取已提交回执，不再次改写临床行；恢复已提交操作的原始计数。"""
        self.audit.begin_publish_data()
        with self.target._connection.cursor(name="delivery_reconcile") as c:
            c.execute(
                "SELECT source_key_hash,generation FROM sync_delivery.operation_item "
                "WHERE operation_id=%s ORDER BY source_key_hash",
                (operation_id,),
            )
            while items := c.fetchmany(self.chunk_size):
                with self.audit._publish_data.cursor() as ack:
                    for key, generation in items:
                        ack.execute(
                            "SELECT batch_id,row_hash FROM sync_delivery.revision "
                            "WHERE generation=%s AND source_key_hash=%s AND interface_name=%s",
                            (generation, key, interface),
                        )
                        revision = ack.fetchone()
                        if revision is None:
                            raise IngestError(
                                ErrorKind.PUBLISH_CONTRACT, "delivery_revision_missing"
                            )
                        self.audit.write_publish_lineage(
                            publish_id, [PublishLineage(revision[0], key, revision[1])]
                        )
                    ack.executemany(
                        "UPDATE sync_delivery.pending SET acknowledged="
                        "greatest(acknowledged,%s) WHERE destination=%s AND "
                        "interface_name=%s AND mapping_hash=%s AND source_key_hash=%s",
                        [(g, destination, interface, mapping, k) for k, g in items],
                    )
        self._write_anchor(destination, interface, operation_id, commit_order)
        self.audit.commit_publish_data()

    def _write_anchor(self, destination: str, interface: str, operation: str, order: int) -> None:
        # 与 pending ack 同一 ingest 事务；重试更早操作不能倒退锚点。
        with self.audit._publish_data.cursor() as c:
            c.execute(
                "INSERT INTO sync_delivery.destination_anchor VALUES(%s,%s,%s,%s) "
                "ON CONFLICT(destination,interface_name) DO UPDATE SET "
                "operation_id=excluded.operation_id,commit_order=excluded.commit_order "
                "WHERE excluded.commit_order>sync_delivery.destination_anchor.commit_order",
                (destination, interface, operation, order),
            )

    def _verify_destination(self, destination: str, interface: str) -> None:
        with self.target._connection.cursor() as c:
            c.execute(
                "SELECT current_database(),oid::bigint FROM pg_database "
                "WHERE datname=current_database()"
            )
            database = c.fetchone()
        binding = sha256_hex(
            canonical_json(
                [
                    self.target._settings.host.lower(),
                    self.target._settings.port,
                    *database,
                ]
            )
        )
        with self.audit._control.cursor() as c:
            c.execute(
                "INSERT INTO sync_delivery.destination_binding VALUES(%s,%s) "
                "ON CONFLICT DO NOTHING",
                (destination, binding),
            )
            c.execute(
                "SELECT binding_hash FROM sync_delivery.destination_binding WHERE destination=%s",
                (destination,),
            )
            if c.fetchone()[0] != binding:
                raise IngestError(ErrorKind.CONFIGURATION, "delivery_destination_binding_changed")
            c.execute(
                "SELECT operation_id::text,commit_order FROM sync_delivery.destination_anchor "
                "WHERE destination=%s AND interface_name=%s",
                (destination, interface),
            )
            anchor = c.fetchone()
            if anchor is None:
                c.execute(
                    "SELECT 1 FROM sync_delivery.pending WHERE destination=%s AND "
                    "interface_name=%s AND acknowledged>0 LIMIT 1",
                    (destination, interface),
                )
                if c.fetchone():
                    raise IngestError(
                        ErrorKind.CONFIGURATION, "delivery_destination_anchor_required"
                    )
        if anchor:
            with self.target._connection.cursor() as c:
                c.execute(
                    "SELECT 1 FROM sync_delivery.operation WHERE operation_id=%s "
                    "AND commit_order=%s AND interface_name=%s",
                    (*anchor, interface),
                )
                if c.fetchone() is None:
                    raise IngestError(
                        ErrorKind.CONFIGURATION, "delivery_destination_reconcile_required"
                    )

    def _assert_route_active(self, destination: str, interface: str, mapping: str) -> None:
        with self.audit._control.cursor() as c:
            c.execute(
                "SELECT active FROM sync_delivery.route WHERE destination=%s "
                "AND interface_name=%s AND mapping_hash=%s FOR SHARE",
                (destination, interface, mapping),
            )
            row = c.fetchone()
            if row is not None and row[0] is not True:
                raise IngestError(ErrorKind.CONFIGURATION, "delivery_route_inactive")

    def _register(
        self, destination: str, mapping: str, spec: InterfaceSpec, fields: tuple[str, ...]
    ) -> None:
        interface = spec.name
        # 当前合同的目标键必须由稳定源键派生；新类型须先提供正式键转换合同。
        if (
            not fields
            or not set(fields).issubset(spec.key_fields)
            or spec.publish is None
            or any(
                m.target_type != "text"
                for m in spec.publish.mappings
                if m.target in spec.publish.primary_key
            )
        ):
            raise IngestError(ErrorKind.PUBLISH_CONTRACT, "delivery_key_contract_unsupported")
        # 初始化队列与抽取使用同一锁，避免新route提交前源更新未入队的间隙。
        if not self.audit.acquire_lock("extract:" + interface):
            raise IngestError(ErrorKind.LOCK, "extract_lock_busy")
        try:
            with self.audit._control.cursor() as c:
                c.execute("BEGIN")
                c.execute(
                    "INSERT INTO sync_delivery.key_contract VALUES(%s,%s,%s) "
                    "ON CONFLICT DO NOTHING RETURNING interface_name",
                    (interface, mapping, list(fields)),
                )
                if c.fetchone():
                    c.execute(
                        "INSERT INTO sync_delivery.key_owner "
                        "SELECT interface_name,%s,source_key_hash,"
                        "sync_delivery.target_key_hash(payload,%s::text[]) "
                        "FROM cache_raw.source_record WHERE interface_name=%s",
                        (mapping, list(fields), interface),
                    )
                c.execute(
                    "INSERT INTO sync_delivery.route(destination,interface_name,mapping_hash) "
                    "VALUES(%s,%s,%s) ON CONFLICT DO NOTHING "
                    "RETURNING destination",
                    (destination, interface, mapping),
                )
                created = c.fetchone() is not None
                if not created:
                    self._assert_route_active(destination, interface, mapping)
                if created:
                    c.execute(
                        "SELECT 1 FROM sync_delivery.key_owner WHERE interface_name=%s "
                        "AND mapping_hash=%s GROUP BY key_hash HAVING count(*)>1 LIMIT 1",
                        (interface, mapping),
                    )
                    if c.fetchone():
                        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "target_key_not_unique")
                    c.execute(
                        "UPDATE sync_delivery.route SET active=false WHERE destination=%s "
                        "AND interface_name=%s AND mapping_hash<>%s",
                        (destination, interface, mapping),
                    )
                    c.execute(
                        "INSERT INTO sync_delivery.pending(destination,interface_name,mapping_hash,"
                        "source_key_hash,desired) SELECT %s,interface_name,%s,source_key_hash,"
                        "generation FROM sync_delivery.current_revision WHERE interface_name=%s "
                        "ON CONFLICT DO NOTHING",
                        (destination, mapping, interface),
                    )
                c.execute("COMMIT")
        except BaseException:
            with self.audit._control.cursor() as c:
                c.execute("ROLLBACK")
            raise
        finally:
            self.audit.release_lock("extract:" + interface)


def activate_contract(
    audit: PostgresIngestRepository,
    target: PostgresCdmRepository,
    spec: InterfaceSpec,
    revision: str,
    expected: str,
) -> None:
    """显式管理动作：乐观校验旧映射后增加activation；不能在常规发布时自动调用。"""
    if spec.publish is None:
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "unsupported_publish_target")
    try:
        audit.connect_control()
        with audit._control.cursor() as c:
            c.execute("SELECT epoch::text FROM sync_delivery.identity")
            source = c.fetchone()[0]
        target.begin()
        effective = target.prepare_target_contract(spec.publish)
        mapping = contract_identity(replace(spec, publish=effective), revision)
        with target._connection.cursor() as c:
            c.execute("SET LOCAL lock_timeout='10s'")
            c.execute(
                "SELECT pg_advisory_xact_lock_shared(%s)",
                (advisory_lock_key("delivery:destination"),),
            )
            c.execute(
                "SELECT pg_advisory_xact_lock(%s)", (advisory_lock_key("target:" + spec.name),)
            )
            c.execute(
                "UPDATE sync_delivery.contract SET mapping_hash=%s,source_epoch=%s,"
                "activation=activation+1,bootstrap_required=true "
                "WHERE interface_name=%s AND mapping_hash=%s",
                (mapping, source, spec.name, expected),
            )
            if c.rowcount != 1:
                raise IngestError(ErrorKind.PUBLISH_CONTRACT, "delivery_activation_conflict")
        target.commit()
    except BaseException:
        target.rollback()
        raise
    finally:
        target.close()
        audit.close()


def rebind_destination(target: PostgresCdmRepository, expected_epoch: str) -> str:
    """管理员显式重新绑定：旋转目标代际并要求全接口重新核对；不改临床数据。"""
    expected_epoch = str(UUID(expected_epoch))
    new_epoch = str(uuid4())
    try:
        target.begin()
        with target._connection.cursor() as c:
            c.execute("SET LOCAL lock_timeout='10s'")
            c.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (advisory_lock_key("delivery:destination"),),
            )
            c.execute(
                "UPDATE sync_delivery.identity SET epoch=%s WHERE epoch=%s",
                (new_epoch, expected_epoch),
            )
            if c.rowcount != 1:
                raise IngestError(ErrorKind.CONFIGURATION, "delivery_rebind_conflict")
            c.execute(
                "UPDATE sync_delivery.contract SET activation=activation+1,bootstrap_required=true"
            )
        target.commit()
        return new_epoch
    except BaseException:
        target.rollback()
        raise
    finally:
        target.close()
