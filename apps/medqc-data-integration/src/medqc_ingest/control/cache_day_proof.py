"""在 ingest 和 CDM 的只读快照中核实指定上海业务日的 Caché 发布。"""

from contextlib import contextmanager
from datetime import date
from functools import lru_cache
from uuid import UUID

from medqc_ingest import daily_dual as dual
from medqc_ingest import periop_cache_guard, primary_store
from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.control.accepted import PROFILE, AcceptedManualCatalog
from medqc_ingest.domain import ErrorKind, IngestError
from medqc_ingest.exam_duplicates import INTERFACE as EXAM_INTERFACE


@lru_cache(maxsize=1)
def approved_cache_interfaces() -> frozenset[str]:
    return frozenset(AcceptedManualCatalog().get(PROFILE).specs)


def valid_cache_dependency(proof: object) -> bool:
    if not isinstance(proof, dict) or set(proof) != {"batch", "operation", "selected", "written"}:
        return False
    try:
        canonical_id = str(UUID(proof["operation"]))
    except (TypeError, ValueError, AttributeError):
        return False
    return (
        canonical_id == proof["operation"]
        and all(type(proof[key]) is int for key in ("batch", "selected", "written"))
        and proof["batch"] > 0
        and 0 <= proof["written"] <= proof["selected"]
    )


def _verify_member_receipts(
    iq, cq, interface, batch, day, operation, queue_hash, fetched, selected
):
    # 回放已确认的成员可以不再入选。按本批全部成员核回执，并核本次入选键确属该批。
    event_table = None
    if interface == dual.CACHE:
        event_table = dual.CACHE_EVENTS
    elif interface in periop_cache_guard.INTERFACES:
        event_table = periop_cache_guard.EVENTS
    conflict = ""
    if event_table:
        # 旧发布目标可能只装有标准回执。缺少事件表时仍须核实每份标准回执。
        cq.execute("SELECT to_regclass(%s) IS NOT NULL", (event_table,))
        if not cq.fetchone()[0]:
            event_table = None
    if event_table:
        # 反向保护明确保留冲突，不会为未写入的 Caché 行制造标准回执。
        same_interface = (
            " AND e.interface_name=c.interface_name"
            if interface in periop_cache_guard.INTERFACES
            else ""
        )
        conflict = (
            f" OR EXISTS (SELECT 1 FROM {event_table} e "
            "JOIN sync_delivery.operation h ON h.operation_id=e.operation_id "
            "JOIN sync_delivery.operation_item t ON t.operation_id=h.operation_id "
            "AND t.source_key_hash=e.source_key_hash AND t.generation=e.generation "
            "WHERE h.interface_name=c.interface_name AND h.source_epoch=c.source_epoch "
            "AND h.mapping_hash=c.mapping_hash AND h.queue_hash=%(queue)s "
            "AND h.written<h.selected "
            "AND e.source_epoch=c.source_epoch AND e.source_key_hash=m.key "
            "AND e.generation>=greatest(m.gen,i.generation) AND e.action='conflict_retained'"
            + same_interface
            + ")"
        )
    iq.execute(
        "SELECT m.source_key_hash,m.generation FROM sync_delivery.membership m "
        "JOIN sync_delivery.revision r USING(interface_name,source_key_hash,generation) "
        "WHERE m.interface_name=%s AND m.batch_id=%s AND m.source_date=%s",
        (interface, batch, day),
    )
    total = confirmed = items = 0
    while members := iq.fetchmany(512):
        keys, versions = zip(*members, strict=True)
        cq.execute(
            "SELECT count(*) FILTER (WHERE (i.generation IS NULL OR i.generation>=m.gen) "
            "AND (r.generation>=greatest(m.gen,i.generation)" + conflict + ")), "
            "count(i.source_key_hash) "
            "FROM unnest(%(keys)s::text[],%(versions)s::bigint[]) m(key,gen) "
            "JOIN sync_delivery.contract c ON c.interface_name=%(interface)s "
            "LEFT JOIN sync_delivery.operation_item i ON i.operation_id=%(operation)s "
            "AND i.source_key_hash=m.key "
            "LEFT JOIN sync_delivery.receipt r ON r.interface_name=c.interface_name "
            "AND r.source_epoch=c.source_epoch AND r.mapping_hash=c.mapping_hash "
            "AND r.activation=c.activation AND r.source_key_hash=m.key",
            {
                "keys": list(keys),
                "versions": list(versions),
                "interface": interface,
                "operation": operation,
                "queue": queue_hash,
            },
        )
        covered, matched = cq.fetchone()
        total += len(members)
        confirmed += covered
        items += matched
    require(total == fetched, "daily_dual_cache_batch_membership")
    require(confirmed == total and items == selected, "daily_dual_cache_member_receipt")


@contextmanager
def verified_cache_snapshot(binding, day, evidence, interfaces, *, check_extract_history=False):
    """核对批次后保持同一组快照，便于 Clinical 后置继续核对底册。"""
    scopes = [("extract:" + name, True) for name in sorted(interfaces)]
    locks = [
        ("delivery:destination", True),
        *(("target:" + name, True) for name in sorted(interfaces)),
    ]
    with (
        std.locked_snapshot(binding.ingest, "ingest", scopes, readonly=True) as iq,
        std.locked_snapshot(binding.cdm, "cdm", locks, readonly=True) as cq,
    ):
        if check_extract_history and interfaces:
            # dry 从不创建批次。缺项须无重叠抽取，复用项须没有更新的重叠批次。
            names = sorted(interfaces)
            known_batches = [
                evidence[name]["batch"] if name in evidence else None for name in names
            ]
            iq.execute(
                "SELECT p.batch_id IS NULL FROM sync_ops.sync_batch b "
                "JOIN unnest(%s::text[], %s::bigint[]) p(interface_name,batch_id) "
                "USING(interface_name) WHERE (p.batch_id IS NULL OR b.batch_id>p.batch_id) "
                "AND window_start < ((%s::date+1)::timestamp AT TIME ZONE 'Asia/Shanghai') "
                "AND window_end > (%s::date::timestamp AT TIME ZONE 'Asia/Shanghai') LIMIT 1",
                (names, known_batches, day, day),
            )
            overlap = iq.fetchone()
            if overlap is not None:
                location = "cache_day_existing_extract" if overlap[0] else "cache_day_newer_extract"
                raise IngestError(ErrorKind.CONFIGURATION, location)
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        (ingest_epoch,) = iq.fetchone()
        batches = {}
        for interface, proof in evidence.items():
            batch, operation = proof["batch"], proof["operation"]
            iq.execute(
                "SELECT rows_fetched,rows_inserted+rows_updated+rows_unchanged "
                "FROM sync_ops.sync_batch WHERE interface_name=%s AND batch_id=%s "
                "AND status='succeeded' "
                "AND window_start AT TIME ZONE 'Asia/Shanghai'=%s::date "
                "AND window_end AT TIME ZONE 'Asia/Shanghai'=(%s::date+1)",
                (interface, batch, day, day),
            )
            observed = iq.fetchone()
            require(
                observed is not None and observed[0] is not None,
                "daily_dual_cache_extract_unconfirmed",
            )
            fetched, canonical = observed
            if interface == EXAM_INTERFACE and fetched != canonical:
                # 多次检查观测可归入同一源键。成员数只取经抽取选择账本证实的规范行数。
                iq.execute(
                    "SELECT c.observed_count,count(s.source_key_hash),"
                    "coalesce(sum(s.observation_count),0) FROM sync_ops.exam_capture c "
                    "LEFT JOIN cache_raw.exam_selection s USING(batch_id) "
                    "WHERE c.batch_id=%s AND c.fully_read GROUP BY c.observed_count",
                    (batch,),
                )
                require(
                    iq.fetchone() == (fetched, canonical, fetched),
                    "daily_dual_cache_batch_membership",
                )
            else:
                require(fetched == canonical, "daily_dual_cache_batch_membership")
            expected_scope = primary_store.digest(
                {"source_date": day.isoformat(), "batches": [batch]}
            )
            cq.execute(
                "SELECT o.selected,o.written,o.queue_hash,c.mapping_hash,c.activation, "
                "c.source_epoch::text,(SELECT count(*) FROM sync_delivery.operation_item i "
                "WHERE i.operation_id=o.operation_id) FROM sync_delivery.operation o "
                "JOIN sync_delivery.contract c USING(interface_name,source_epoch,mapping_hash) "
                "WHERE o.interface_name=%s AND o.operation_id=%s AND o.scope_hash=%s "
                "AND NOT c.bootstrap_required",
                (interface, operation, expected_scope),
            )
            publication = cq.fetchone()
            require(
                publication is not None
                and publication[:2] == (proof["selected"], proof["written"]),
                "daily_dual_cache_publish_unconfirmed",
            )
            queue_hash, mapping, activation, epoch, items = publication[2:]
            require(
                queue_hash == primary_store.digest([mapping, activation])
                and items == proof["selected"]
                and epoch == ingest_epoch,
                "four_trial_cache_receipt_scope",
            )
            _verify_member_receipts(
                iq, cq, interface, batch, day, operation, queue_hash, canonical, items
            )
            batches[interface] = (batch, canonical)

        yield iq, cq, ingest_epoch, batches


def verify_cache_day(
    binding, day: date, evidence: dict, *, approved_interfaces=None, attempted_interfaces=()
) -> None:
    """核对发布回执。全量计划还检查较新抽取及本作业尚未尝试的缺项。"""
    approved = approved_cache_interfaces()
    require(type(day) is date and isinstance(evidence, dict), "cache_day_evidence")
    interfaces = set(evidence) if approved_interfaces is None else set(approved_interfaces)
    attempted = set(attempted_interfaces)
    require(
        bool(interfaces)
        and evidence.keys() <= interfaces <= approved
        and (approved_interfaces is None or interfaces == approved)
        and (not attempted or approved_interfaces is not None)
        and attempted <= interfaces - evidence.keys()
        and all(valid_cache_dependency(proof) for proof in evidence.values()),
        "cache_day_evidence",
    )
    with verified_cache_snapshot(
        binding,
        day,
        evidence,
        interfaces - attempted,
        check_extract_history=approved_interfaces is not None,
    ):
        pass
