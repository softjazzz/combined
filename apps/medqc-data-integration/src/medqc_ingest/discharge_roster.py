"""按冻结出院记录、有效发布回执和 CDM 结构化出院日确认病例。"""

from datetime import date

from medqc_ingest.clinical_daily import KEYS, require
from medqc_ingest.clinical_roster import _identity
from medqc_ingest.daily_materials import digest
from medqc_ingest.domain import IngestError, _project_discharge_value

INTERFACE = "web.discharge_record"
DRIFT = "discharge_roster_anchor_changed"
EXCLUSION_REASONS = (
    "missing_discharge_date",
    "invalid_discharge_date",
    "outside_discharge_day",
    "invalid_identity_or_pin",
    "receipt_or_target_mismatch",
)


def _scope(iq, cq, day, proof, epoch):
    from medqc_ingest.control.cache_day_proof import valid_cache_dependency

    require(type(day) is date and isinstance(epoch, str) and valid_cache_dependency(proof), DRIFT)
    iq.execute(
        "SELECT b.rows_fetched FROM sync_ops.sync_batch b CROSS JOIN sync_delivery.identity e "
        "WHERE b.interface_name=%s AND b.batch_id=%s AND e.epoch::text=%s AND b.status='succeeded' "
        "AND b.window_start AT TIME ZONE 'Asia/Shanghai'=%s::date "
        "AND b.window_end AT TIME ZONE 'Asia/Shanghai'=(%s::date+1) "
        "AND b.rows_fetched=b.rows_inserted+b.rows_updated+b.rows_unchanged",
        (INTERFACE, proof["batch"], epoch, day, day),
    )
    batch = iq.fetchone()
    require(batch is not None, DRIFT)
    scope_hash = digest({"source_date": day.isoformat(), "batches": [proof["batch"]]})
    cq.execute(
        "SELECT c.mapping_hash,c.activation,o.queue_hash,o.commit_order "
        "FROM sync_delivery.operation o JOIN sync_delivery.contract c "
        "USING(interface_name,source_epoch,mapping_hash) "
        "WHERE o.operation_id=%s AND o.interface_name=%s AND o.source_epoch::text=%s "
        "AND o.scope_hash=%s AND o.selected=%s AND o.written=%s AND NOT c.bootstrap_required "
        "AND o.selected=(SELECT count(*) FROM sync_delivery.operation_item i "
        "WHERE i.operation_id=o.operation_id)",
        (proof["operation"], INTERFACE, epoch, scope_hash, proof["selected"], proof["written"]),
    )
    publication = cq.fetchone()
    require(publication is not None, DRIFT)
    mapping, activation, queue_hash, order = publication
    require(queue_hash == digest([mapping, activation]), DRIFT)
    return {
        "day": day.isoformat(),
        "proof": dict(proof),
        "source_epoch": epoch,
        "mapping_hash": mapping,
        "activation": activation,
        "scope_hash": scope_hash,
        "queue_hash": queue_hash,
        "commit_order": order,
        "rows_fetched": batch[0],
    }


def _candidate(raw, pin, key, generation, day):
    if not isinstance(raw, dict) or not all(field in raw for field in KEYS):
        return "invalid_identity_or_pin"
    try:
        keys = _identity(raw, KEYS)
    except IngestError:
        return "invalid_identity_or_pin"
    if digest(dict(zip(KEYS, keys, strict=True))) != key or digest(raw) != pin:
        return "invalid_identity_or_pin"
    discharge = raw.get("discharge_date")
    if isinstance(discharge, dict):
        kind = discharge.get("$type")
        field = "text" if kind == "str" else "iso"
        if kind not in ("date", "datetime", "str") or not isinstance(discharge.get(field), str):
            return "invalid_discharge_date"
    try:
        actual_day = _project_discharge_value(discharge, "date")
    except IngestError:
        return "invalid_discharge_date"
    if actual_day is None:
        return "missing_discharge_date"
    if actual_day != day:
        return "outside_discharge_day"
    return {
        "source_key_hash": key,
        "generation": generation,
        "row_hash": pin,
        "document_id": keys[-1],
        "target_key_hash": digest(dict(zip(KEYS[:3], keys[:3], strict=True))),
    }, keys


def _published(cq, scope, candidates):
    # 本次操作可以是零行重发。为每个候选绑定本次提交时已存在的、同一激活代次的原发布。
    records, keys = zip(*candidates, strict=True)
    institute, patient, visit, document = map(list, zip(*keys, strict=True))
    cq.execute(
        "SELECT r.source_key_hash,origin.operation_id::text,origin.scope_hash,selected.generation "
        "FROM unnest(%s::text[],%s::bigint[],%s::text[],%s::text[],%s::text[],%s::text[],"
        "%s::text[]) m(key,generation,target_hash,institute,patient,visit,document) "
        "JOIN sync_delivery.receipt r ON r.source_key_hash=m.key AND r.generation=m.generation "
        "AND r.target_key_hash=m.target_hash AND r.interface_name=%s AND r.source_epoch=%s "
        "AND r.mapping_hash=%s AND r.activation=%s "
        "JOIN cdm.discharge_record d ON (d.institute_id,d.patient_id,d.visit_id,d.document_id)="
        "(m.institute,m.patient,m.visit,m.document) AND d.discharge_date=%s::date "
        "LEFT JOIN sync_delivery.operation_item selected ON selected.operation_id=%s "
        "AND selected.source_key_hash=m.key "
        "JOIN LATERAL (SELECT o.operation_id,o.scope_hash FROM sync_delivery.operation o "
        "JOIN sync_delivery.operation_item i USING(operation_id) "
        "WHERE o.interface_name=r.interface_name AND o.source_epoch=r.source_epoch "
        "AND o.mapping_hash=r.mapping_hash AND o.queue_hash=%s AND o.commit_order<=%s "
        "AND o.written>0 AND i.source_key_hash=m.key AND i.generation=m.generation "
        "ORDER BY o.commit_order DESC LIMIT 1) origin ON true "
        "WHERE selected.generation IS NULL OR selected.generation=m.generation",
        (
            [r["source_key_hash"] for r in records],
            [r["generation"] for r in records],
            [r["target_key_hash"] for r in records],
            institute,
            patient,
            visit,
            document,
            INTERFACE,
            scope["source_epoch"],
            scope["mapping_hash"],
            scope["activation"],
            scope["day"],
            scope["proof"]["operation"],
            scope["queue_hash"],
            scope["commit_order"],
        ),
    )
    origins = {
        key: {
            "origin_operation": operation,
            "origin_scope_hash": origin_scope,
            "selected_generation": selected_generation,
        }
        for key, operation, origin_scope, selected_generation in cq.fetchall()
    }
    for record, keys in candidates:
        origin = origins.get(record["source_key_hash"])
        if origin is not None:
            yield keys[:3], scope | record | origin


def _anchors(iq, cq, day, proof, epoch, *, source_key=None, exclusions=None):
    scope = _scope(iq, cq, day, proof, epoch)
    params = (INTERFACE, proof["batch"], day)
    condition = ""
    if source_key is not None:
        condition = " AND m.source_key_hash=%s"
        params += (source_key,)
    iq.execute(
        "SELECT r.payload,r.row_hash,m.source_key_hash,m.generation "
        "FROM sync_delivery.membership m "
        "JOIN sync_delivery.revision r USING(interface_name,source_key_hash,generation) "
        "WHERE m.interface_name=%s AND m.batch_id=%s AND m.source_date=%s"
        + condition
        + " ORDER BY m.source_key_hash",
        params,
    )
    found = {}
    counts = dict.fromkeys(EXCLUSION_REASONS, 0) if exclusions is not None else None
    count = 0
    while rows := iq.fetchmany(256):
        count += len(rows)
        candidates = []
        for row in rows:
            candidate = _candidate(*row, day)
            if isinstance(candidate, str):
                if counts is not None:
                    counts[candidate] += 1
            else:
                candidates.append(candidate)
        if candidates:
            published = list(_published(cq, scope, candidates))
            if counts is not None:
                counts["receipt_or_target_mismatch"] += len(candidates) - len(published)
            for case, anchor in published:
                found.setdefault(case, anchor)
    require(source_key is not None or count == scope["rows_fetched"], DRIFT)
    if counts is not None:
        exclusions.update(counts)
    return found


def discover(iq, cq, day, proof, epoch, *, exclusions=None):
    """取得可入册病例，可选输出字典按冻结文书行记录本次各项排除数。"""
    return _anchors(iq, cq, day, proof, epoch, exclusions=exclusions)


def verify_anchor(iq, cq, case, anchor):
    """调用方持有出院记录抽取和目标发布锁，在同一事务内按冻结源键再次核对。"""
    try:
        day = date.fromisoformat(anchor["day"])
        key = anchor["source_key_hash"]
        require(isinstance(key, str) and bool(key), DRIFT)
        found = _anchors(iq, cq, day, anchor["proof"], anchor["source_epoch"], source_key=key)
        require(found.get(tuple(case)) == anchor, DRIFT)
    except (KeyError, TypeError, ValueError):
        require(False, DRIFT)
