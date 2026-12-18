"""按单篇完整键复用正式投影。历史与积压只新增，不更新、不撤回。"""

import json
from contextlib import closing, contextmanager
from datetime import timedelta

from . import clinical_roster, discharge_roster
from . import daily_dual as dual
from . import surgery_standard as std
from .domain import IngestError
from .frozen_replay import require_isolated_target

KINDS = (dual.KIND, "presurg_summary", "postsurg_firstcourse_record")


class Gap(ValueError):
    pass


def need(ok, reason):
    if not ok:
        raise Gap(reason)


def one(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchone()


def evaluate(
    i,
    q,
    b,
    kind,
    case,
    native,
    doc,
    anchor,
    *,
    independent_dates=False,
    write=False,
    expected=None,
):
    need(
        kind in KINDS and len(case) == len(native) == 3 and case[1:] == native[1:] and doc,
        "identity",
    )
    if write:
        for role in ("ingest", "cdm"):
            require_isolated_target(getattr(b, role), role)
    keys = (*case, doc)
    contract = b.contracts[kind]
    epoch = one(i, "SELECT epoch::text FROM sync_delivery.identity")[0]
    active = one(
        q,
        "SELECT "
        "source_epoch::text,mapping_hash,activation,bootstrap_required "
        "FROM sync_delivery.contract WHERE interface_name=%s",
        (contract.spec.name,),
    )
    need(
        active
        and active[0] == epoch
        and active[1] == dual.contract_identity(contract.spec, contract.spec.evidence_version)
        and not active[3],
        "contract",
    )
    need(anchor and anchor["source_epoch"] == epoch, "discharge_anchor")
    discharge_roster.verify_anchor(i, q, case, anchor)
    need(dual.binding_rows(q, case, native) == [(*case, *native)], "binding")
    th = std.digest(dict(zip(std.KEYS, keys, strict=True)))
    need(
        not one(
            q,
            "SELECT 1 FROM sync_delivery.receipt WHERE interface_name=%s "
            "AND target_key_hash=%s LIMIT 1",
            ("web." + kind, th),
        ),
        "web_receipt",
    )
    owner = dual.OWNER if kind == dual.KIND else std._owner_table(kind)
    present = one(q, f"SELECT 1 FROM cdm.{kind} WHERE {std.WHERE_KEY}", keys)
    owned = one(q, f"SELECT 1 FROM {owner} WHERE {std.WHERE_KEY}", keys)
    need(not present and not owned, "target_or_owner")
    records = std._current_evidence(i, contract, native, require_complete=True)
    need(doc in records, "missing_revision")
    rev = records[doc][0]
    need(rev.action == "USABLE", "lifecycle")
    seal = std.digest(
        [
            kind,
            case,
            native,
            doc,
            anchor,
            active,
            independent_dates,
            sorted(
                (d, r.source_key, r.pin, r.generation, r.action) for d, (r, _) in records.items()
            ),
        ]
    )
    if write:
        need(expected == seal, "plan_drift")
    if kind == dual.KIND:
        action, reason, pub, other = dual._current_result(
            i,
            q,
            keys,
            native,
            contract,
            records,
            rev,
            dual.dedup._clinical_notes(records, {}),
            epoch,
            False,
            historical_format_review=False,
            independent_dates=independent_dates,
        )
        need(
            action == "would_insert" and pub and not other,
            reason if action == "review" else "daily_conflict",
        )
        if write:
            m = dual.clinical_publication(i, q, native, contract, rev)
            need(m and tuple(m["native_key"]) == (*native, doc), "daily_identity")
            dual.write_row(
                q,
                keys,
                dual.standard._values(m),
                pub,
                execute=True,
                expected_stamp=None,
            )
            dual.record(q, keys, rev, epoch, "inserted", reason, publication=pub)
    else:
        blocked, _ = std._revision_blocks({d: v[0] for d, v in records.items()}, kind=kind)
        need(not blocked(doc, rev), "family")
        materials = std.primary_store._collect(
            i, q, "clinical", kind, native, contract, exact_key=rev.source_key
        )
        need(len(materials) == 1, "material")
        m = materials[0]
        pub = m["publication"]
        need(
            tuple(m["native_key"]) == (*native, doc)
            and pub["generation"] == rev.generation
            and pub["row_hash"] == rev.pin
            and m["body"]
            and m["body"].strip(),
            "version_or_empty",
        )
        values = std._values(m, std._has_record_datetime(q, kind), kind)
        action = std._sync_row(
            q,
            keys,
            epoch,
            rev.source_key,
            rev.generation,
            values,
            write=write,
            insert_only=True,
            kind=kind,
        )
        need(action == ("inserted" if write else "would_insert"), "standard_conflict")

    return seal


@contextmanager
def locked(b, kind, write):
    need(kind in KINDS, "kind")
    if write:
        for role in ("ingest", "cdm"):
            require_isolated_target(getattr(b, role), role)
    c = b.contracts[kind]
    scopes, locks = std.case_snapshot_locks(
        c, [("extract:web." + kind, True), ("extract:" + c.spec.name, True)], True
    )
    with (
        std.locked_snapshot(b.ingest, "ingest", scopes, readonly=True) as i,
        std.locked_snapshot(b.cdm, "cdm", locks, readonly=not write) as q,
    ):
        yield i, q


def retry_one(b, kind, task, policy):
    case, native, doc, anchor = task
    case, native = tuple(case), tuple(native)
    need(
        anchor and case[0] == policy.business_institute and native[0] == policy.clinical_institute,
        "anchor_or_mapping",
    )
    with locked(b, kind, True) as (i, q):
        args = (i, q, b, kind, case, native, doc, anchor)
        seal = evaluate(*args, independent_dates=True)
        evaluate(*args, independent_dates=True, write=True, expected=seal)


def track(db, state, b, resolved, anchors, today, policy):
    """逐键登记跨日积压。每次最多复核32份；业务待核按周、技术失败最多重试两次。"""
    path = state / "document-pending.sqlite3"
    by_native = {v: k for k, v in resolved.items()}
    with closing(clinical_roster._private_db(path)) as store, store:
        store.execute("""CREATE TABLE IF NOT EXISTS pending(
          kind TEXT,k TEXT,pin TEXT,task TEXT,first_day TEXT,last_day TEXT,
          status TEXT,reason TEXT,attempts INTEGER,due TEXT,PRIMARY KEY(kind,k))""")
        store.execute("BEGIN IMMEDIATE")
        outcomes = {
            (kind, key): (action, reason)
            for kind, key, action, reason in db.execute(
                "SELECT kind,source_key_hash,action,reason FROM document_outcome"
            )
        }
        for payload, published in db.execute(
            "SELECT payload,state FROM units WHERE phase='publish'"
        ):
            m = json.loads(payload)
            kind, key, pin = m["kind"], m["source_key"], m["pin"]
            native = tuple(m["keys"][:3])
            case = by_native[native]
            task = json.dumps([case, native, m["keys"][3], anchors.get(case)], sort_keys=True)
            action, reason = outcomes.get((kind, key), ("failed", "technical"))
            if kind == dual.KIND and (kind, key) not in outcomes:
                row = db.execute(
                    "SELECT state,result FROM units WHERE phase='daily_standard' AND unit_key=?",
                    (key,),
                ).fetchone()
                if row and row[0] != "failed" and row[1]:
                    r = json.loads(row[1])
                    action, reason = r["action"], r.get("reason")
            if action in (
                "inserted",
                "updated",
                "duplicate",
                "unchanged",
                "replaced",
                "deduplicated",
                "retained",
            ):
                status = "success"
            elif action in (
                "withdrawn",
                "excluded",
                "revoked",
                "held_withdrawn",
            ) or reason in ("source_deleted", "revoked"):
                status = "excluded"
            elif action == "failed":
                status = "failed"
            else:
                status = "review"
            eligible = (
                kind in KINDS
                and anchors.get(case)
                and published == "succeeded"
                and (
                    (
                        status == "review"
                        and action != "conflict"
                        and reason not in ("empty", "held", "same_id_body_conflict")
                    )
                    or status == "failed"
                )
            )

            due = today + timedelta(days=1 if status == "failed" else 7) if eligible else None
            store.execute(
                """INSERT INTO pending VALUES (?,?,?,?,?,?,?,?,0,?)
            ON CONFLICT(kind,k) DO UPDATE SET last_day=excluded.last_day,
            pin=excluded.pin,task=excluded.task,status=excluded.status,reason=excluded.reason,
            attempts=CASE WHEN pending.pin=excluded.pin AND
            pending.status=excluded.status THEN pending.attempts ELSE 0 END,
            due=CASE
              WHEN excluded.due IS NULL THEN NULL
              WHEN pending.pin=excluded.pin AND pending.status=excluded.status
                AND pending.status='failed' AND pending.attempts>=2 THEN NULL
              WHEN pending.pin=excluded.pin AND pending.status=excluded.status
                AND pending.task=excluded.task AND pending.reason IS excluded.reason
                AND pending.due IS NOT NULL THEN pending.due
              ELSE excluded.due END WHERE excluded.last_day>=pending.last_day""",
                (
                    kind,
                    key,
                    pin,
                    task,
                    today.isoformat(),
                    today.isoformat(),
                    status,
                    reason,
                    due.isoformat() if due else None,
                ),
            )
        for kind, key, task, attempts in store.execute(
            "SELECT kind,k,task,attempts FROM pending WHERE due<=? AND "
            "last_day<=? ORDER BY due,kind,k LIMIT 32",
            (today.isoformat(), today.isoformat()),
        ).fetchall():
            try:
                retry_one(b, kind, json.loads(task), policy)
                status, reason, due = "success", "inserted", None
            except Gap as err:
                status, reason, due = "review", str(err), today + timedelta(days=7)
                attempts = 0
            except Exception as err:
                attempts += 1
                reason = err.location if isinstance(err, IngestError) else "technical"
                status = "failed"
                due = today + timedelta(days=1) if attempts < 2 else None
            store.execute(
                "UPDATE pending SET "
                "status=?,reason=?,due=?,attempts=?,last_day=? WHERE kind=? AND k=?",
                (
                    status,
                    reason,
                    due.isoformat() if due else None,
                    attempts,
                    today.isoformat(),
                    kind,
                    key,
                ),
            )

        summary = counts(store, today)
        store.execute("CREATE TABLE IF NOT EXISTS stats(day TEXT PRIMARY KEY,summary TEXT)")
        store.execute(
            "INSERT OR REPLACE INTO stats VALUES (?,?)",
            (today.isoformat(), json.dumps(summary, sort_keys=True)),
        )
        return summary


def counts(store, day):
    return {
        kind: dict(zip(("new", "success", "failed", "review", "backlog"), values, strict=True))
        for kind, *values in store.execute(
            """SELECT kind,sum(first_day=?),sum(status='success' AND last_day=?),
       sum(status='failed'),sum(status='review'),sum(first_day<? AND status IN ('failed','review'))
       FROM pending GROUP BY kind""",
            (day.isoformat(),) * 3,
        )
    }
