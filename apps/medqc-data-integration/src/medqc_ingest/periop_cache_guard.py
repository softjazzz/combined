"""在版本发布事务中保护先到的 Clinical 术前和术后文书。"""

from dataclasses import dataclass

from medqc_ingest import daily_dedup_preview as dedup
from medqc_ingest import surgery_standard as standard
from medqc_ingest.clinical_daily import require
from medqc_ingest.domain import advisory_lock_key

INTERFACES = frozenset({"web.presurg_summary", "web.postsurg_firstcourse_record"})
EVENTS = "sync_material.clinical_periop_cache_event"


@dataclass(frozen=True)
class Owned:
    note: dedup.Note
    epoch: str
    key: str
    generation: int
    verified_stamp: bool


def enabled(q, kind):
    q.execute("SELECT to_regclass(%s) IS NOT NULL", (EVENTS,))
    return q.fetchone()[0] and standard._owner_exists(q, kind)


def _owned_rows(q, spec, case):
    target = spec.publish.qualified_name
    owner = standard._owner_table(spec.publish.table)
    recorded_at = (
        "s.record_datetime" if standard._has_record_datetime(q, spec.publish.table) else "NULL"
    )
    q.execute(
        f"SELECT s.document_id,s.record_content,{recorded_at},"
        f"o.source_epoch::text,o.source_key_hash,o.generation,o.row_stamp={standard.STAMP} "
        f"FROM {target} s JOIN {owner} o USING ({','.join(standard.KEYS)}) "
        "WHERE s.institute_id=%s AND s.patient_id=%s AND s.visit_id=%s "
        "AND o.row_stamp IS NOT NULL LIMIT 20001",
        case,
    )
    rows = q.fetchall()
    require(len(rows) <= 20000, "periop_cache_case_budget")
    return {
        doc: Owned(dedup.Note(doc, body, recorded), epoch, key, generation, stamp_ok)
        for doc, body, recorded, epoch, key, generation, stamp_ok in rows
    }


def _cache_notes(iq, interface, case, incoming):
    iq.execute(
        "SELECT payload FROM cache_raw.source_record WHERE interface_name=%s "
        "AND payload->>'institute_id'=%s AND payload->>'patient_id'=%s "
        "AND payload->>'visit_id'=%s LIMIT 20001",
        (interface, *case),
    )
    rows = iq.fetchall()
    require(len(rows) <= 20000, "periop_cache_case_budget")
    notes = {
        data["document_id"]: dedup.Note(
            data["document_id"],
            data.get("record_content"),
            dedup._record_time(data.get("record_datetime"), cache=True),
        )
        for (data,) in rows
    }
    notes[incoming.document_id] = incoming
    return notes.values()


def _is_current(iq, q, kind, matched):
    interface = "clinical.public." + kind
    iq.execute(
        "SELECT generation FROM sync_delivery.current_revision "
        "WHERE interface_name=%s AND source_key_hash=%s",
        (interface, matched.key),
    )
    if iq.fetchone() != (matched.generation,):
        return False
    q.execute(
        "SELECT 1 FROM sync_delivery.receipt r JOIN sync_delivery.contract c "
        "USING(interface_name,source_epoch,mapping_hash,activation) "
        "WHERE NOT c.bootstrap_required AND r.interface_name=%s AND r.source_epoch=%s "
        "AND r.source_key_hash=%s AND r.generation=%s",
        (interface, matched.epoch, matched.key, matched.generation),
    )
    return q.fetchone() is not None


def before_write(q, ingest, spec, projected, raw, epoch, generation, key, operation):
    q.execute("SET LOCAL TIME ZONE 'UTC'")
    keys = tuple(projected[field] for field in standard.KEYS)
    kind = spec.publish.table
    owned = _owned_rows(q, spec, keys[:3])
    incoming = dedup.Note(
        keys[3],
        projected["record_content"],
        dedup._record_time(raw.get("record_datetime"), cache=True),
    )
    body = dedup._body(incoming)
    normalized = dedup._normalized(incoming)
    related = [
        row.note
        for row in owned.values()
        if row.note.document_id == incoming.document_id
        or (
            normalized is not None
            and normalized == dedup._normalized(row.note)
            and not (
                row.verified_stamp
                and row.note.body == body
                and dedup._conflicting_time(incoming, row.note)
            )
        )
    ]
    if not related:
        return True
    clinical = "clinical.public." + kind
    q.execute(
        "SELECT pg_try_advisory_xact_lock_shared(%s)",
        (advisory_lock_key("target:" + clinical),),
    )
    require(q.fetchone()[0], "periop_cache_clinical_publish_busy")
    with standard.locked_snapshot(
        ingest,
        "ingest",
        [("extract:" + spec.name, True), ("extract:" + clinical, True)],
        readonly=True,
    ) as iq:
        decision = dedup.compare_case(_cache_notes(iq, spec.name, keys[:3], incoming), related)[
            incoming.document_id
        ]
        return _apply(
            q, iq, spec, keys, incoming, decision, owned, (epoch, generation, key, operation)
        )


def _apply(q, iq, spec, keys, incoming, decision, owned, evidence):
    epoch, generation, key, operation = evidence
    kind = spec.publish.table
    document = decision.matched_document_id
    matched = owned.get(document)
    promoted = False
    reason = "empty_cache_body" if decision.reason == "empty_clinical_body" else decision.reason
    if decision.action == "match":
        if not matched or not matched.verified_stamp or not _is_current(iq, q, kind, matched):
            reason = "clinical_ownership_unconfirmed"
        elif matched.note.record_time is not None and (
            incoming.record_time is None or "record_datetime" not in spec.publish.target_columns
        ):
            # 只在 Cache 能保留已确认记录时间时交接。
            reason = "record_time_not_comparable"
        else:
            q.execute(
                f"SELECT 1 FROM {spec.publish.qualified_name} WHERE {standard.WHERE_KEY}", keys
            )
            if document != incoming.document_id and q.fetchone() is not None:
                reason = "cache_target_already_present"
            else:
                action = standard._sync_row(
                    q,
                    (*keys[:3], document),
                    matched.epoch,
                    matched.key,
                    matched.generation,
                    None,
                    kind=kind,
                )
                promoted = action == "withdrawn"
                if not promoted:
                    reason = "clinical_ownership_unconfirmed"
    q.execute(
        f"INSERT INTO {EVENTS} VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (
            spec.name,
            epoch,
            key,
            generation,
            operation,
            "promoted" if promoted else "conflict_retained",
            reason,
            document,
        ),
    )
    return promoted
