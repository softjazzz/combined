"""068 隔离试点。固定单住院封闭源；不在计划任务中装配。"""

import hashlib
import json
import os
from contextlib import closing, contextmanager
from datetime import datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from .config import PassfilePostgresSettings, PostgresSettings
from .control.accepted import AcceptedManualCatalog
from .delivery import VersionedPublishService, contract_identity
from .domain import RunMode, build_records, project_record
from .repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from .service import ExtractService

ZONE = ZoneInfo("Asia/Shanghai")
WEB = ("web.discharge_record", "web.daily_course_record", "web.senior_course_record")
CLIN = "clinical.public.daily_course_record"
ID = ("institute_id", "patient_id", "visit_id")
REV = "discharge-time-v1"
KINDS = ("review", "held", "ambiguous_revision", "pending", "failed", "conflict", "deleted")


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def _isolated(settings, prefixes):
    # 只使用仓库支持的冻结配置。拒绝 libpq 从环境变量另选地址或服务。
    if (
        type(settings) not in (PostgresSettings, PassfilePostgresSettings)
        or settings.host != "127.0.0.1"
        or settings.port != 62996
        or not isinstance(settings.database, str)
        or not settings.database.startswith(prefixes)
        or os.environ.get("PGHOSTADDR")
        or os.environ.get("PGSERVICE")
    ):
        raise ValueError("isolated_only")


def _pair(settings):
    # 固定两侧对象，预检后不再读取调用者的可变列表。
    ingest, cdm = settings[0], settings[1]
    _isolated(ingest, "delivery_ingest_")
    _isolated(cdm, "delivery_cdm_")
    return ingest, cdm


def connect(settings):
    import psycopg2

    _isolated(settings, ("delivery_ingest_", "delivery_cdm_"))
    c = psycopg2.connect(**settings.connection_kwargs())
    try:
        with c.cursor() as q:
            q.execute(
                "select current_setting('cluster_name'), current_database(), "
                "host(inet_server_addr()), inet_server_port()"
            )
            cluster, database, host, port = q.fetchone()
            if cluster != "delivery_synthetic":
                raise ValueError("wrong_cluster")
            if (database, host, port) != (settings.database, settings.host, settings.port):
                raise ValueError("isolated_only")
            q.execute("set time zone 'Asia/Shanghai'")
        return c
    except BaseException:
        c.close()
        raise


class ClosedSource:
    """隔离适配器：一次查询读不可变全集。未声明来源、未读完和空集不同。"""

    def __init__(self, spec, records, day):
        self.columns = spec.source_columns
        self.records = tuple(tuple(r[k] for k in self.columns) for r in records)
        self.day = day
        self.offset = 0
        self.ended = False

    def open(self):
        pass

    def close(self):
        pass

    def query(self, spec, arguments):
        if arguments != (self.day,) or self.offset:
            raise ValueError("query_scope")
        return self

    def fetchmany(self, size):
        page = self.records[self.offset : self.offset + size]
        self.offset += len(page)
        self.ended = not page
        return list(page)


def collect(settings, day, observations=None):
    """读独立封闭源的登记范围及行。只对这个实验合同认定全集。"""
    ingest, cdm = _pair(settings)
    specs = AcceptedManualCatalog(projection_revision=REV).get("accepted_manual").specs
    result = {} if observations is None else observations
    with closing(connect(ingest)), closing(connect(cdm)) as db, db.cursor() as c:
        c.execute("select source, snapshot from proof_input.closed_source")
        snapshots = dict(c.fetchall())
    for src in (*WEB, CLIN):
        snap = snapshots.get(src)
        if (
            src == CLIN
            or not isinstance(snap, dict)
            or not isinstance(snap.get("records"), list)
            or "error" in snap
        ):
            continue
        spec = specs[src]
        adapter = ClosedSource(spec, snap["records"], day)
        r = ExtractService(
            lambda adapter=adapter: adapter, PostgresIngestRepository(ingest), 23
        ).run(spec, day, RunMode.REPLAY, *bounds(day, 0))
        result[src] = (r.batch_id, adapter.ended, digest(snap), 0)
        outcome = VersionedPublishService(
            PostgresIngestRepository(ingest), PostgresCdmRepository(cdm), revision=REV
        ).run(spec, source_date=datetime.fromisoformat(day).date(), batch_ids=[r.batch_id])
        result[src] = (r.batch_id, adapter.ended, digest(snap), outcome.written)
    return result


def bounds(day, offset=1):
    base = datetime.combine(datetime.fromisoformat(day).date(), time(), tzinfo=ZONE)
    return base - timedelta(days=offset), base + timedelta(days=1)


def fetch(c, sql, args=()):
    c.execute(sql, args)
    return c.fetchall()


# 仅限 068 隔离试点。锁定 discharge-time-v1 的合同，扩列需再次复核。
_DISCHARGE_MAPPING = "3317e7feecdcd73aadb02cc474aed3cd2f902a739a0cb40f3e762a2c16dc4652"
_DISCHARGE_EXTRA = {
    **dict.fromkeys(
        (
            "admission_condition",
            "positive_assist_exam",
            "treatment_course",
            "discharge_condition",
            "discharge_order",
            "v2_schema",
        ),
        "text",
    ),
    **dict.fromkeys(
        (
            "condition_transform",
            "resident_physician_sign",
            "attending_physician_sign",
            "chief_physician_sign",
            "age_year",
            "age_month",
        ),
        "character varying(100)",
    ),
    "chief_physician_sign_datetime": "timestamp with time zone",
}


def _discharge_shape(c, spec, mapping):
    """兼容旧 26 列及经过核验的 39 列，连全空列也验证实际数据库定义。"""
    if mapping != _DISCHARGE_MAPPING:
        return None
    actual = {
        n: (t, nn)
        for n, t, nn in fetch(
            c,
            """
        select attname,pg_catalog.format_type(atttypid,atttypmod),attnotnull
        from pg_catalog.pg_attribute where attrelid='cdm.discharge_record'::regclass
        and attnum>0 and not attisdropped""",
            (),
        )
    }
    owned = {v.target: v.target_type for v in spec.publish.mappings}
    if len(owned) != 26 or not owned.keys() <= actual.keys():
        return None
    extra = actual.keys() - owned.keys()
    if extra and (
        extra != _DISCHARGE_EXTRA.keys()
        or any(actual[k] != (t, False) for k, t in _DISCHARGE_EXTRA.items())
    ):
        return None
    for k, kind in owned.items():
        allowed = {
            "text": {"text", "character varying(100)"} if k != "record_content" else {"text"},
            "datetime": {"timestamp without time zone"},
            "date": {"date"},
        }[kind]
        typ, required = actual[k]
        if typ not in allowed or required != (k in spec.publish.primary_key):
            return None
    return extra


def reconcile(i, c, spec, identity, day, snap, batch, info):
    """逐键比对封闭源、批次、Raw、当前版本、归属、实际投影及回执。"""
    name = spec.name
    fail = info["reasons"].append
    if not batch or batch[2] != digest(snap) or not batch[1]:
        fail("observation_changed")
        return
    bid = batch[0]
    records = build_records(
        spec.source_columns,
        [tuple(r[k] for k in spec.source_columns) for r in snap["records"]],
        spec.key_fields,
    )
    expected = {r.source_key_hash: r for r in records}
    info["keys_sha256"] = digest(
        sorted(
            digest(
                {
                    m.target: r.payload[m.source]
                    for m in spec.publish.mappings
                    if m.target in spec.publish.primary_key
                }
            )
            for r in records
        )
    )
    if name == WEB[2] and (
        not isinstance(snap.get("events"), dict)
        or set(snap["events"]) != {r.payload["documentid"] for r in records}
    ):
        fail("event_set")
    if len(expected) != len(records):
        fail("duplicate_key")
    if fetch(
        i,
        (
            "select status,rows_fetched,window_start,window_end from "
            "sync_ops.sync_batch where batch_id=%s and interface_name=%s"
        ),
        (bid, name),
    ) != [("succeeded", len(records), *bounds(day, 0))]:
        fail("batch_mismatch")
    for table in ("sync_batch", "publish_batch"):
        if fetch(
            i,
            f"select status from sync_ops.{table} where interface_name=%s "
            "order by started_at desc limit 1",
            (name,),
        ) != [("succeeded",)] or fetch(
            i,
            f"select 1 from sync_ops.{table} where interface_name=%s and status='running' limit 1",
            (name,),
        ):
            info["unresolved"]["failed"] += 1
            fail("batch_not_closed")
    epoch = fetch(i, "select epoch::text from sync_delivery.identity")[0][0]
    dest = fetch(c, "select epoch::text from sync_delivery.identity")[0][0]
    mapping = contract_identity(spec, REV)
    contract = fetch(
        c,
        (
            "select activation from sync_delivery.contract where "
            "interface_name=%s and source_epoch=%s and mapping_hash=%s and "
            "not bootstrap_required"
        ),
        (name, epoch, mapping),
    )
    if len(contract) != 1 or fetch(
        i,
        (
            "select mapping_hash from sync_delivery.route where "
            "destination=%s and interface_name=%s and active"
        ),
        (dest, name),
    ) != [(digest([mapping, contract[0][0]]),)]:
        fail("contract_drift")
        return
    db, oid, port = fetch(
        c,
        (
            "select current_database(),oid::bigint,inet_server_port() from "
            "pg_database where datname=current_database()"
        ),
    )[0]
    if fetch(
        i,
        ("select binding_hash from sync_delivery.destination_binding where destination=%s"),
        (dest,),
    ) != [(digest(["127.0.0.1", port, db, oid]),)]:
        fail("destination")
    anchor = fetch(
        i,
        (
            "select operation_id::text,commit_order from "
            "sync_delivery.destination_anchor where destination=%s and "
            "interface_name=%s"
        ),
        (dest, name),
    )
    if (
        anchor
        != fetch(
            c,
            (
                "select operation_id::text,commit_order from "
                "sync_delivery.operation where interface_name=%s order by "
                "commit_order desc limit 1"
            ),
            (name,),
        )
        or not anchor
    ):
        fail("operation_anchor")
    activation = contract[0][0]
    info["versions"] = {
        "source_epoch": epoch,
        "epoch": dest,
        "mapping": mapping,
        "activation": activation,
        "batch": bid,
        "projection": REV,
    }
    raw = fetch(
        i,
        """    select r.source_key_hash,r.payload,v.generation,v.completed_at,
    v.row_hash=r.row_hash and r.payload=v.payload and m.generation=v.generation,
    k.key_hash=sync_delivery.target_key_hash(r.payload,h.source_fields)  and
    exists(select 1 from sync_delivery.pending p where p.destination=%s and
    p.interface_name=r.interface_name  and p.mapping_hash=k.mapping_hash and
    p.source_key_hash=r.source_key_hash and p.desired=v.generation and
    p.acknowledged=v.generation),r.row_hash  from cache_raw.source_record r  join
    sync_delivery.current_revision j using(interface_name,source_key_hash)  join
    sync_delivery.revision v using(interface_name,source_key_hash,generation)  left join
    sync_delivery.membership m on m.interface_name=r.interface_name and
    m.source_key_hash=r.source_key_hash and m.batch_id=%s  left join
    sync_delivery.key_owner k on k.interface_name=r.interface_name and
    k.source_key_hash=r.source_key_hash and k.mapping_hash=%s  left join
    sync_delivery.key_contract h on h.interface_name=r.interface_name and
    h.mapping_hash=k.mapping_hash  where r.interface_name=%s""",
        (dest, bid, digest([mapping, activation]), name),
    )
    info["raw"] = len(raw)
    if len(raw) != len(expected) or {r[0] for r in raw} != set(expected):
        fail("raw_set")
    pending = fetch(
        i,
        (
            "select count(*) from sync_delivery.pending where "
            "interface_name=%s and destination=%s and desired>acknowledged"
        ),
        (name, dest),
    )[0][0]
    if fetch(
        i,
        (
            "select count(*) from sync_delivery.pending where destination=%s "
            "and interface_name=%s and mapping_hash=%s and "
            "desired=acknowledged"
        ),
        (dest, name, digest([mapping, activation])),
    )[0][0] != len(expected):
        fail("acknowledgement")
    if pending:
        info["unresolved"]["pending"] += pending
        fail("pending")
    receipts = fetch(
        c,
        """    select r.source_key_hash,r.generation,r.target_key_hash from sync_delivery.receipt r
    where r.interface_name=%s and r.source_epoch=%s and r.activation=%s and
    r.mapping_hash=%s and exists  (select 1 from sync_delivery.operation o join
    sync_delivery.operation_item a using(operation_id)  where
    o.interface_name=r.interface_name and o.source_epoch=r.source_epoch and
    o.mapping_hash=r.mapping_hash  and a.source_key_hash=r.source_key_hash and
    a.generation=r.generation and o.queue_hash=%s)""",
        (name, epoch, activation, mapping, digest([mapping, activation])),
    )
    if len(receipts) != len(expected) or fetch(
        c, "select count(*) from sync_delivery.receipt where interface_name=%s", (name,)
    )[0][0] != len(expected):
        fail("receipt_set")
    extra = _discharge_shape(c, spec, mapping) if name == WEB[0] else set()
    if extra is None:
        fail("target_schema")
        return
    targets = fetch(c, f"select to_jsonb(t) from cdm.{spec.publish.table} t")
    pk = spec.publish.primary_key
    target = {digest({k: r[k] for k in pk}): r for (r,) in targets}
    info["published"] = len(targets)
    if len(targets) != len(records) or len(target) != len(targets):
        fail("target_set")
    for key, payload, g, completed, current, owner, row_hash in raw:
        if (
            key not in expected
            or payload != expected[key].payload
            or not current
            or not owner
            or row_hash != expected[key].row_hash
        ):
            fail("raw_or_owner")
            continue
        row = project_record(spec, payload, completed)
        k = digest({x: row[x] for x in pk})
        if (key, g, k) not in receipts:
            fail("receipt_version")
        if any(row[x] != identity[x] for x in ID):
            fail("identity")
        if (
            not str(row.get("record_content") or "").strip()
            or row.get("document_status") != "SIGNED"
        ):
            fail("status_or_body")
        if name == WEB[0]:
            if row.get("discharge_time") != datetime.fromisoformat(snap["anchor"]).replace(
                tzinfo=None
            ):
                fail("anchor")
        else:
            # 查房业务时间仅采用试验源按完整键提供的事件时间，不把提交时间当作业务日期。
            clocks = snap.get("events")
            event = clocks.get(row["document_id"]) if isinstance(clocks, dict) else None
            try:
                moment = datetime.fromisoformat(event) if isinstance(event, str) else None
            except ValueError:
                moment = None
            if (
                moment is None
                or moment.utcoffset() != timedelta(hours=8)
                or moment.isoformat() != event
            ):
                fail("event_conflict" if isinstance(event, list) else "event_missing_or_invalid")
                continue
            if not bounds(day)[0] <= moment < bounds(day)[1]:
                fail("event_window")
                continue
            if name == WEB[1] and row.get("record_datetime") != moment.replace(tzinfo=None):
                fail("event_clock")
        normalized = {x: v.isoformat() if hasattr(v, "isoformat") else v for x, v in row.items()}
        if (
            k not in target
            or target[k].keys() != normalized.keys() | extra
            or any(target[k][field] is not None for field in extra)
            or any(target[k][field] != value for field, value in normalized.items())
        ):
            fail("target_drift")
            continue
        evidence = {"target_key_hash": k, "generation": g, "row_sha256": digest(target[k])}
        if name == WEB[2]:
            evidence.update(
                event_time=event,
                event_source="isolated.closed_source.events",
                event_semantic="senior_round",
                submit_datetime=target[k].get("submit_datetime"),
                time_status="verified",
            )
            evidence["event_sha256"] = digest(evidence)
        info["rows"].append(evidence)
    info["rows"].sort(key=lambda r: r["target_key_hash"])
    info["published_sha256"] = digest(info["rows"])


def evaluate(i, c, identity, day, batches, run_id):
    specs = AcceptedManualCatalog(projection_revision=REV).get("accepted_manual").specs
    start, end = bounds(day)
    snapshots = dict(fetch(c, "select source,snapshot from proof_input.closed_source"))
    sources = {}
    errors = []
    if set(snapshots) != {*WEB, CLIN}:
        errors.append("source_scope")
    now = fetch(c, "select clock_timestamp()")[0][0]
    anchor = snapshots.get(WEB[0], {}).get("anchor", "")
    if (
        not anchor
        or datetime.fromisoformat(anchor).utcoffset() != timedelta(hours=8)
        or not end - timedelta(days=1) <= datetime.fromisoformat(anchor) < end
    ):
        errors.append("anchor_date")
    if len(snapshots.get(WEB[0], {}).get("records", [])) != 1:
        errors.append("anchor_count")
    for name in (*WEB, CLIN):
        s = snapshots.get(name)
        if not isinstance(s, dict):
            s = {}
        valid_array = isinstance(s.get("records"), list)
        rows = s["records"] if valid_array else []
        query = {
            "parameter": day,
            "start": s.get("start", ""),
            "end": s.get("end", ""),
            "semantic": s.get("semantic", ""),
            "observation": "not_queried"
            if not s
            else "failed"
            if "error" in s
            else "rows"
            if rows
            else "empty",
            "ended": bool(s)
            and "error" not in s
            and (name == CLIN or bool(batches.get(name, [None, False])[1])),
            "page_complete": valid_array
            and type(s.get("total")) is int
            and s["total"] == len(rows)
            and s.get("next") is None
            and "next" in s,
            "final": s.get("seal") == "closed-case-v1",
        }
        if not valid_array or not query["page_complete"]:
            query["ended"] = False
            if s and not valid_array:
                query["observation"] = "failed"
        query["ended"] = bool(query["ended"])
        info = {
            "keys_sha256": digest([]),
            "published_sha256": digest([]),
            "returned": len(rows),
            "raw": 0,
            "published": 0,
            "excluded": 0,
            "reasons": [],
            "query": query,
            "versions": {},
            "rows": [],
            "unresolved": dict.fromkeys(KINDS, 0),
        }
        sources[name] = info
        fail = info["reasons"].append
        if not s:
            fail("not_queried")
        elif "error" in s:
            info["unresolved"]["failed"] += 1
            fail("query_failed")
        else:
            if s.get("identity") != identity or s.get("anchor") != anchor:
                fail("identity_or_anchor")
            if query["semantic"] != "case-business-window-v1" or (query["start"], query["end"]) != (
                start.isoformat(),
                end.isoformat(),
            ):
                fail("query_window")
            if not query["ended"] or not query["page_complete"]:
                fail("pagination")
            if not query["final"]:
                fail("finality_unknown")
            if type(s.get("filtered")) is not int or s["filtered"] != 0:
                fail("filtered")
            if not valid_array:
                fail("records_invalid")
            if s.get("outcomes") != []:
                fail("unresolved")
                for state in s["outcomes"] if isinstance(s.get("outcomes"), list) else []:
                    info["unresolved"][state if state in KINDS else "conflict"] += 1
            if name == CLIN:
                if rows:
                    fail("clinical_standard_ownership_unproven")
                if s.get("events", {}) != {}:
                    fail("clinical_event_mismatch")
                if s.get("bindings") != [identity]:
                    fail("binding")
                info["versions"] = {
                    "binding_digest": digest(s.get("bindings")),
                    "contract": "closed-case-v1",
                }
            else:
                reconcile(i, c, specs[name], identity, day, s, batches.get(name), info)
        errors.extend(name + ":" + e for e in info["reasons"])
    return {
        "protocol": "cdm-coverage-068-v2",
        "rule_id": "LX0609-08-02-02",
        "environment": "isolated",
        "proof_id": str(uuid4()),
        "run_id": run_id,
        "identity": identity,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "discharge_at": anchor,
        "generated_at": now.isoformat(),
        "as_of": now.isoformat(),
        "expires_at": (now + timedelta(seconds=60)).isoformat(),
        "input_sha256": digest(snapshots),
        "sources": sources,
        "status": (
            "unknown" if any(not x["query"]["final"] for x in sources.values()) else "partial"
        )
        if errors
        else "complete",
        "eligible": not errors,
        "reasons": sorted(set(errors)),
    }


def verify_digest(payload, expected):
    """复算历史行及其查房事件链，不接受只改时间或只改外层摘要。"""
    if digest(payload) != expected or payload["protocol"] != "cdm-coverage-068-v2":
        raise ValueError("proof_digest")
    senior = payload["sources"][WEB[2]]
    for row in senior["rows"]:
        if row.get("event_sha256") != digest({k: v for k, v in row.items() if k != "event_sha256"}):
            raise ValueError("event_digest")
    if payload["eligible"] and senior["published_sha256"] != digest(senior["rows"]):
        raise ValueError("published_digest")


@contextmanager
def issue(settings, day, batches, run_id):
    """仅供独立验收三库。持有两侧只读窗口时消费，任一事务结束即失效。"""
    ingest, cdm = _pair(settings)
    with (
        closing(connect(ingest)) as ing,
        closing(connect(cdm)) as target,
        closing(connect(cdm)) as writer,
        ing.cursor() as i,
        target.cursor() as c,
        writer.cursor() as w,
    ):
        if not isinstance(run_id, str) or not run_id or len(run_id) > 100:
            raise ValueError("run_id")
        leases = []
        for cur, tables in (
            (
                i,
                (
                    "sync_ops.sync_batch sync_ops.publish_batch "
                    "cache_raw.source_record sync_delivery.identity "
                    "sync_delivery.route sync_delivery.revision "
                    "sync_delivery.current_revision sync_delivery.membership "
                    "sync_delivery.pending sync_delivery.key_owner "
                    "sync_delivery.key_contract sync_delivery.destination_binding "
                    "sync_delivery.destination_anchor"
                ),
            ),
            (
                c,
                (
                    "proof_input.closed_source sync_delivery.contract "
                    "sync_delivery.identity sync_delivery.receipt "
                    "sync_delivery.operation sync_delivery.operation_item "
                    "cdm.daily_course_record cdm.senior_course_record "
                    "cdm.discharge_record"
                ),
            ),
        ):
            cur.execute("set local idle_in_transaction_session_timeout='75s'")
            cur.execute("lock table " + ",".join(sorted(tables.split())) + " in share mode nowait")
            leases.append(fetch(cur, "select pg_backend_pid(),pg_current_xact_id()::text")[0])
        ids = fetch(c, "select institute_id,patient_id,visit_id from cdm.discharge_record")
        if len(ids) != 1 or not all(ids[0]):
            raise ValueError("anchor_identity")
        proof = evaluate(i, c, dict(zip(ID, ids[0], strict=True)), day, batches, run_id)
        w.execute(
            """    insert into sync_delivery.coverage_068_history
    (proof_id,run_id,payload,proof_sha256,ing_pid,ing_xid,cdm_pid,cdm_xid)
    values(%s,%s,%s,%s,%s,%s,%s,%s) on conflict(run_id) do nothing""",
            (proof["proof_id"], run_id, json.dumps(proof), digest(proof), *leases[0], *leases[1]),
        )
        if not w.rowcount:
            raise ValueError("run_already_recorded")
        w.execute(
            "select payload,proof_sha256 from sync_delivery.coverage_068_history where run_id=%s",
            (run_id,),
        )
        stored, checksum = w.fetchone()
        verify_digest(stored, checksum)
        if stored != proof:
            raise ValueError("proof_drift")
        writer.commit()
        yield proof
