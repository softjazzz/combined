"""独立在院同步。只读 Clinical 与既有 Cache Raw，唯一写目标为专库。"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta
import json
import logging
import re
from pathlib import Path
import time
from uuid import uuid4

import psycopg2
from psycopg2.extras import Json, execute_values
from medqc_ingest.domain import denormalize
import inpatient as v
import midnight
import admission as adm
import ward_identity as guard

DB = "medqc_inpatient_cdm"
REG = "inpat_registration"
TABLES = set(v.TABLES) | {REG}
META = ("record_time", "submit_time", "last_modified_time", "is_deleted")


def digest(value):
    return v.sha256_hex(v.canonical_json(value))


def elapsed(start):
    return round((time.perf_counter() - start) * 1000)


def failure(exc):
    code = getattr(exc, "pgcode", None)
    # 仅用原始诊断做分类，绝不记录 SQL、参数或服务器返回的错误正文。
    if code == "57014":
        primary = (exc.diag.message_primary or "").lower()
        if "statement timeout" in primary or "语句超时" in primary:
            return "statement_timeout"
        if "user request" in primary or "用户请求" in primary:
            return "request_cancel"
        return "query_cancelled"
    if code == "55P03":
        return "lock_unavailable"
    return code or type(exc).__name__


class TimedCursor(psycopg2.extensions.cursor):
    def execute(self, query, vars=None):
        start = time.perf_counter()
        try:
            return super().execute(query, vars)
        except Exception as exc:
            # execute_values 可能已经内联了正文，只检查语句前缀的固定表名。
            prefix = query[:256]
            if isinstance(prefix, bytes):
                prefix = prefix.decode("ascii", errors="ignore")
            match = re.search(
                r"(?i)\b(?:from|into|update|join)\s+(?:public|cdm|ward|cache_raw)\.(\w+)",
                str(prefix),
            )
            name = match[1] if match else self.table
            if name not in TABLES | {
                adm.DX,
                adm.TCM,
                "source_record",
                "current_item",
                "origins",
                "frames",
                "cycles",
                "roster",
                "history",
                "frozen",
                "diagnosis_item",
                "frame_evidence",
                "blocked_batch",
            }:
                name = self.table
            logging.error(
                "phase=sql endpoint=%s table=%s ms=%d reason=%s",
                self.endpoint,
                name,
                elapsed(start),
                failure(exc),
            )
            raise


@contextmanager
def phase(name, endpoint, table="-"):
    start = time.perf_counter()
    try:
        yield
    except Exception as exc:
        logging.error(
            "phase=%s endpoint=%s table=%s ms=%d reason=%s",
            name,
            endpoint,
            table,
            elapsed(start),
            failure(exc),
        )
        raise
    logging.warning(
        "phase=%s endpoint=%s table=%s ms=%d result=ok",
        name,
        endpoint,
        table,
        elapsed(start),
    )


@contextmanager
def session(spec, role, write=False):
    if write and role != "target":
        raise ValueError("readonly_source")
    with (
        phase("session", role),
        closing(
            psycopg2.connect(
                service=spec["service"],
                connect_timeout=5,
                application_name="inpatient_" + role,
                options="-c timezone=Asia/Shanghai -c search_path=pg_catalog -c statement_timeout=120000 -c lock_timeout=3000",
            )
        ) as db,
    ):
        db.set_session(readonly=not write, isolation_level="REPEATABLE READ")
        with db, db.cursor(cursor_factory=TimedCursor) as q:
            q.endpoint, q.table = role, "-"
            q.execute("""SELECT current_database(),oid::text,host(inet_server_addr()),inet_server_port(),current_user,session_user,
                current_setting('transaction_read_only'),current_setting('server_version_num')::int
                FROM pg_database WHERE datname=current_database()""")
            name, oid, ip, port, user, login, ro, pg = q.fetchone()
            if role == "clinical" and login != user:
                raise ValueError("identity")
            if (name, oid, ip, port, user) != (
                spec["database"],
                str(spec["oid"]),
                spec["ip"],
                spec["port"],
                spec["user"],
            ) or ro != ("off" if write else "on"):
                raise ValueError("identity")
            if role == "target":
                if name != DB or pg // 10000 != 16:
                    raise ValueError("target")
                q.execute(
                    "SELECT pg_try_advisory_xact_lock(7031607)"
                    if write
                    else "SELECT true"
                )
                if not q.fetchone()[0]:
                    raise ValueError("busy")
            elif name == DB:
                raise ValueError("source")
            yield q


def install(cfg):
    with session(cfg["target"], "target", True) as q:
        q.execute(
            "SELECT to_regclass('ward.cycles'),to_regnamespace('ward'),to_regnamespace('cdm')"
        )
        marker, ward, cdm = q.fetchone()
        if not marker and (ward or cdm):
            raise ValueError("occupied_target")
        q.execute("""CREATE SCHEMA IF NOT EXISTS ward;
        CREATE SCHEMA IF NOT EXISTS cdm;
        REVOKE ALL ON SCHEMA ward,cdm FROM PUBLIC;
        CREATE TABLE IF NOT EXISTS ward.cycles(batch uuid PRIMARY KEY, observed timestamptz NOT NULL, stats jsonb NOT NULL);
        CREATE TABLE IF NOT EXISTS ward.current_item(t text,k text[],native text[],origin text,fp text,event jsonb,problem text,PRIMARY KEY(t,k));
        CREATE TABLE IF NOT EXISTS ward.origins(t text,origin text,k text[],PRIMARY KEY(t,origin));
        CREATE TABLE IF NOT EXISTS ward.history(seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,batch uuid,t text,k text[],fp text,event jsonb,problem text);
        CREATE TABLE IF NOT EXISTS ward.roster(native text[] PRIMARY KEY,status text,reasons text[],checked_at timestamptz,verified_inpatient boolean NOT NULL DEFAULT false CHECK(NOT verified_inpatient));
        CREATE INDEX IF NOT EXISTS inpatient_cycles_observed ON ward.cycles(observed);
        CREATE TABLE IF NOT EXISTS ward.frames(batch uuid PRIMARY KEY,observed timestamptz,confirmed timestamptz,cutoff timestamptz,snapshot jsonb,sha256 text);
        CREATE TABLE IF NOT EXISTS ward.frozen(batch_id uuid UNIQUE,cutoff timestamptz PRIMARY KEY,observed_at timestamptz,sha256 text,snapshot jsonb);
        """)
        guard.install(q)
        for t in v.TABLES:
            pk, fields = v.layout(t)
            q.execute(
                f"CREATE TABLE IF NOT EXISTS cdm.{t}({','.join(k + ' ' + ty for k, ty in fields.items())},PRIMARY KEY({','.join(pk)}))"
            )

        q.execute(
            "ALTER TABLE cdm.first_course_record ADD COLUMN IF NOT EXISTS record_datetime timestamp"
        )
        adm.install(q)


def instant(raw):
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) < 19:
        raise ValueError("time_precision")
    at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return (
        (at if at.tzinfo else at.replace(tzinfo=v.ZONE)).astimezone(v.ZONE).isoformat()
    )


def triple(xs):
    if len(xs) != 3 or not all(isinstance(x, str) and x and x == x.strip() for x in xs):
        raise ValueError("identity")
    return tuple(xs)


def links(cfg):
    if not isinstance(cfg.get("cache_enabled", True), bool):
        raise ValueError("cache_enabled")
    if cfg.get("cache_enabled") is False:
        return {}
    pairs = [
        (triple(x["host"]), triple(x["native"])) for x in cfg.get("verified_pairs", [])
    ]
    if len(dict(pairs)) != len(pairs) or len(set(dict(pairs).values())) != len(pairs):
        raise ValueError("ambiguous_mapping")
    return dict(pairs)


def columns(q, t):
    q.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s",
        (t,),
    )
    return {x for (x,) in q.fetchall()}


SURGERY = "surgery_record"
ROUND = "senior_course_record"
FIRST = "first_course_record"
CHAPTERS = {
    "case_characteristic": "病例特点",
    "diagnose_based_on": "诊断依据",
    "differential_diagnosis": "鉴别诊断",
    "treatment_plan": "诊疗计划",
}


def first_body(data, old):
    raw = data.get("record_content")
    chapters = {k: data[k] for k in CHAPTERS if k in data}
    if any(x is not None and not isinstance(x, str) for x in (raw, *chapters.values())):
        return None, "invalid_section"
    prior = old["projection"] if old else {}
    original = bool(raw and raw.strip())
    if old and not original and prior.get("content_origin", "original") == "original":
        return None, "original_loss"
    if any(
        (v or "").strip() and not (chapters.get(k) or "").strip()
        for k, v in prior.get("sections", {}).items()
    ):
        return None, "section_loss"
    if not original:
        data["record_content"] = "\n".join(
            f"{CHAPTERS[k]}：{v}" for k, v in chapters.items() if v and v.strip()
        )
    return dict(
        content_origin="original" if original else "structured",
        original_record_content=raw,
        sections=chapters,
        record_time=data.get("record_time"),
        submit_time=data.get("submit_time"),
        last_modified_time=data.get("last_modified_time"),
    ), None


def rows(q, t, scope, known):
    keys = (
        (*v.ID,)
        if t == REG
        else (*v.ID, v.layout(t)[0][3] if len(v.layout(t)[0]) > 3 else "document_id")
    )
    clock = "admission_time" if t == REG else v.TABLES[t][1]
    cols = columns(q, t)
    required = {*keys, clock, "is_deleted"}
    if t != REG and v.TABLES[t][0] in v.DOC:
        required.add("record_content")
    if not required <= cols:
        raise ValueError("clinical_contract_" + t)
    allowed = {
        "record_content",
        "document_title",
        "document_status",
        "order_status",
        "visit_type",
        "order_type",
        "drug_type",
        "order_name",
        "dept_name",
        "ward_name",
        "anesthesia_method",
        "surgery_process",
        "generic_name",
        "repeat_indicator",
    }
    if t in {adm.TABLE, "consultation_record", "senior_course_record"}:
        allowed.add("record_status")
    if t == adm.TABLE:
        allowed.update(adm.SECTIONS)
        required.add("document_status")
    if t == SURGERY:
        allowed.add("surgery_end_time")
    if t == ROUND:
        allowed.add("ward_round_type")
    if t == FIRST:
        allowed.update(CHAPTERS)
    if t == REG and "document_status" not in cols:
        raise ValueError("registration_contract")
    if not required <= cols:
        raise ValueError("admission_contract")
    names = sorted(required | (cols & (allowed | set(META))))
    # R2 没有读取 record_status。新增空元数据不应把同版本误判为修订。
    hash_input = "to_jsonb(x)"
    if "record_status" in names:
        hash_input = "CASE WHEN record_status IS NULL THEN to_jsonb(x)-'record_status' ELSE to_jsonb(x) END"
    # 指纹包含完整三键和材料键；未改变的行只返回身份和摘要。重复键一律交给隔离逻辑。
    body = "to_jsonb(x)"
    if t == FIRST:
        # 旧合同投影完全相同才能在相同源时钟下补充字段，不把升级当成源修订。
        legacy = "to_jsonb(x)" + "".join(f" - '{k}'" for k in CHAPTERS)
        body += f" || jsonb_build_object('_prior_fp',encode(sha256(convert_to(({legacy})::text,'UTF8')),'hex'))"
        hash_input = "jsonb_build_array('first-v1',to_jsonb(x))"
    if t == ROUND:
        # 旧摘要已含 record_time，仅排除当时未读取的查房类型。
        legacy = f"({hash_input}) - 'ward_round_type'"
        body += f" || jsonb_build_object('_prior_fp',encode(sha256(convert_to(({legacy})::text,'UTF8')),'hex'))"
        hash_input = f"jsonb_build_array('round-v1',{hash_input})"
    if t == SURGERY:
        # 仅在原列逐值不变时，允许旧版同钟补充结束时间。
        legacy = "to_jsonb(x) - 'surgery_end_time'"
        body += f" || jsonb_build_object('_prior_fp',encode(sha256(convert_to(({legacy})::text,'UTF8')),'hex'))"
        hash_input = "jsonb_build_array('surgery-end-v1',to_jsonb(x))"
    query = f"""WITH x AS (
        SELECT {",".join(names)} FROM public.{t}
        JOIN unnest(%s::text[],%s::text[],%s::text[]) s(institute_id,patient_id,visit_id) USING(institute_id,patient_id,visit_id)),
        delta AS MATERIALIZED (SELECT {",".join(keys)},{body} AS body,
        encode(sha256(convert_to(({hash_input})::text,'UTF8')),'hex') AS fp FROM x)
        SELECT {",".join(keys)},fp,CASE WHEN seen.hash IS NULL THEN body END
        FROM delta LEFT JOIN (SELECT DISTINCT unnest(%s::text[]) AS hash) seen ON seen.hash=delta.fp"""
    args = tuple(map(list, zip(*scope))) if scope else ([], [], [])
    q.execute(query, (*args, known))
    for *identity, rawfp, data in q:
        native = triple(identity[:3])
        key = native + ("registration" if t == REG else identity[3],)
        if not isinstance(key[-1], str) or not key[-1].strip():
            raise ValueError("source_key")
        yield (t, key), (native, None, data, "clinical:" + rawfp)


def validate(cfg):
    tables = set(cfg["clinical_tables"])
    if not {"admission_record", "discharge_record"} <= tables or tables - (
        TABLES - v.CACHE
    ):
        raise ValueError("tables")
    if REG in tables and cfg.get("registration_time_verified") is not True:
        raise ValueError("registration_not_confirmed")
    if cfg.get("followup_days", 14) < 1:
        raise ValueError("followup")
    links(cfg)
    return tables


def cache_session(cfg):
    # 只有显式关闭或没有候选才不建连接；不能以校验失败替代关闭。
    return session(cfg["cache"], "cache") if links(cfg) else nullcontext()


def preflight(cfg):
    tables = validate(cfg)
    with (
        session(cfg["clinical"], "clinical") as c,
        cache_session(cfg) as r,
        session(cfg["target"], "target") as q,
    ):
        document_tables(c, tables)
        for t in sorted(tables):
            list(rows(c, t, set(), []))
        adm.read(c, cfg.get("diagnosis_tables", []), set(), columns)
        if r is not None:
            r.execute(
                "SELECT interface_name,source_key_hash,payload FROM cache_raw.source_record LIMIT 0"
            )
        q.execute(
            "SELECT to_regclass('ward.cycles'),to_regnamespace('ward'),to_regnamespace('cdm')"
        )
        marker, ward, cdm = q.fetchone()
        if not marker and (ward or cdm):
            raise ValueError("occupied_target")
        approved, _ = guard.verify(cfg, links(cfg), session, clock(q))
    return dict(
        rejected_pairs=len(links(cfg)) - len(approved),
        interfaces=len(tables),
        verified_pairs=len(approved),
        installed=bool(marker),
    )


def document_tables(q, tables):
    # 会诊的机构+完整文书号有现场主键证据。其余仅接受目录实际证明的相同主键。
    q.execute(
        """
        SELECT r.relname FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_class r ON r.oid=c.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=r.relnamespace
        JOIN pg_catalog.pg_attribute a ON a.attrelid=r.oid AND a.attnum=ANY(c.conkey)
        WHERE n.nspname='public' AND c.contype='p' AND r.relname=ANY(%s)
        GROUP BY r.relname
        HAVING array_agg(a.attname::text ORDER BY a.attname::text COLLATE "C") =
               ARRAY['document_id','institute_id']
    """,
        ([t for t in tables if t != REG and v.TABLES[t][0] in v.DOC],),
    )
    result = {"consultation_record", *(name for (name,) in q)}
    if adm.TABLE not in result and columns(q, adm.TABLE).intersection(adm.SECTIONS):
        raise ValueError("unverified_admission_pk")
    return result


def clinical_pins(q, tables, prior, records, pins):
    # current_item 永不物理删除。升级先核对历史键，再登记首次观测，不能由排序裁决多归属。
    tables.update(t for t, origin in pins if t not in v.CACHE)
    owners = defaultdict(set)
    identities = {}
    for t, k in prior.keys() | records.keys():
        if t in tables:
            origin = "clinical:" + digest([t, k[0], k[3]])
            identities[t, k] = origin
            if (t, k) in prior:
                owners[t, origin].add(k)
    historical = set(owners)
    for (t, k), origin in identities.items():
        if (t, origin) not in historical:
            owners[t, origin].add(k)
    new = []
    for tag, keys in owners.items():
        if tag not in pins:
            # 空数组是多归属封锁标记；不能随源行消失而自动解除。
            pins[tag] = next(iter(keys)) if len(keys) == 1 else ()
            new.append((*tag, list(pins[tag])))
    if new:
        execute_values(q, "INSERT INTO ward.origins(t,origin,k) VALUES %s", new)
    return identities


def capture(cfg, now, previous, known):
    result = defaultdict(list)
    rejected = Counter()
    mapping, proofs = guard.verify(cfg, links(cfg), session, now)
    evidence = {}
    with session(cfg["clinical"], "clinical") as c, cache_session(cfg) as r:
        tables = validate(cfg)
        documents = document_tables(c, tables)
        anchors = tables & {
            REG,
            "admission_record",
            "discharge_record",
            "inpat_drug_order",
            "inpat_nondrug_order",
        }
        # 身份发现只读三键，已明确离院者保留有限复查窗口。
        scope = set()
        discovery = time.perf_counter()
        for t in sorted(anchors):
            if t.startswith("inpat_") and t != REG:
                c.execute(
                    f"SELECT DISTINCT institute_id,patient_id,visit_id FROM public.{t} WHERE prescribed_time >= %s",
                    (now - timedelta(days=3),),
                )
            else:
                c.execute(
                    f"SELECT DISTINCT institute_id,patient_id,visit_id FROM public.{t}"
                )
            scope.update(triple(k) for k in c)
        c.execute(
            "SELECT institute_id,patient_id,visit_id,discharge_time FROM public.discharge_record WHERE is_deleted='0'::bit AND discharge_time IS NOT NULL"
        )
        for *k, end in c:
            if (
                datetime.fromisoformat(instant(end.isoformat()))
                < now - timedelta(days=cfg.get("followup_days", 14))
                and tuple(k) not in previous
            ):
                scope.discard(tuple(k))
        scope.update(previous)
        logging.warning(
            "phase=discover endpoint=clinical ms=%d scope=%d",
            elapsed(discovery),
            len(scope),
        )
        for t in sorted(tables):
            c.table = t
            with phase("delta", "clinical", t):
                for key, val in rows(c, t, scope, known[t]):
                    result[key].append(val)
            c.table = "-"
        children = adm.read(c, cfg.get("diagnosis_tables", []), scope, columns)
        hosts = [h for h, n in mapping.items() if n in scope]
        if hosts:
            r.execute(
                """SELECT interface_name,source_key_hash,payload FROM cache_raw.source_record
            JOIN unnest(%s::text[],%s::text[],%s::text[]) h(i,p,v)
            ON payload->>'institute_id'=h.i AND payload->>'patient_id'=h.p AND payload->>'visit_id'=h.v
            WHERE interface_name=ANY(%s)""",
                (*map(list, zip(*hosts)), ["web." + x for x in v.CACHE]),
            )
            for interface, origin, data in r:
                t = interface[4:]
                contract = v.SPECS[interface]
                # 缺键时不能构造材料身份。只记合同字段名和计数，不输出源值。
                invalid = next(
                    (
                        col
                        for col in contract.key_fields
                        if not isinstance(data.get(col), str) or not data[col].strip()
                    ),
                    None,
                )
                if invalid or not origin:
                    rejected[interface + ":" + (invalid or "source_key_hash")] += 1
                    continue
                host = triple([data[k] for k in v.ID])
                pk = v.layout(t)[0][-1]
                spec = contract.publish
                event, owner, fp = proofs.get((interface, origin), (None, None, None))
                trusted = event if owner == host and fp == digest(data) else None
                data = {col: denormalize(val) for col, val in data.items()}
                if spec.derived_document_id:
                    derived = spec.derived_document_id
                    parts = [data.get(col) for col in derived.source_fields]
                    if not all(isinstance(x, str) and x.strip() for x in parts):
                        rejected[interface + ":exam_identity"] += 1
                        continue
                    doc = derived.prefix + digest([interface, *parts])
                else:
                    doc = data.get(
                        next(m.source for m in spec.mappings if m.target == pk)
                    )
                if not isinstance(doc, str) or not doc.strip():
                    rejected[interface + ":cache_key"] += 1
                    continue
                evidence[t, host + (doc,)] = trusted
                result[t, host + (doc,)].append(
                    (mapping[host], str(origin), data, None)
                )
    return result, mapping, scope, documents, children, evidence, proofs, rejected


def convert(t, k, n, data, old, now):
    deleted = data.get("is_deleted", False if t in v.CACHE else None)
    if str(deleted).lower() not in ("false", "0"):
        return None, "deletion_review"
    if t == REG:
        if data.get("document_status") != "有效":
            return None, "registration_untrusted"
        at = instant(data["admission_time"])
        if not at or datetime.fromisoformat(at) > now:
            return None, "registration_untrusted"
        if old and old["at"] != at:
            return None, "identity_time_drift"
        return dict(
            native=list(n),
            kind="registration",
            source=t,
            at=at,
            seen=now.isoformat(),
            data={},
        ), None
    kind, clock, dest = v.TABLES[t]
    reason = midnight.status_problem(data, kind)
    if reason:
        return None, reason
    extra = {}
    if kind in {"admit", "consult", "round"}:
        if data.get("record_status") not in (None, "", "有效", "Save") or data.get(
            "document_status"
        ) not in (None, "有效", "Save"):
            return None, "lifecycle_review"
        if data.get("visit_type") not in (None, "", "I", "住院"):
            return None, "non_inpatient_document"
    if t == FIRST:
        data = dict(data)
        extra, problem = first_body(data, old)
        if problem:
            return None, problem
    if kind == "admit":
        extra, problem = adm.assemble(data, old)
        if problem:
            return None, problem
    if t in v.CACHE and data.get("visit_type") not in (None, "", "I", "住院"):
        return None, "report_visit_type"
    if kind == "order" and data.get("visit_type") not in ("I", "住院"):
        return None, "order_scope_unknown"
    if t in v.CACHE:
        selected = {
            m.target: data[m.source]
            for m in v.SPECS["web." + t].publish.mappings
            if m.source in data
        }
        at = selected.get(dest)
        modified = selected.get("last_modified_datetime")
        submit = selected.get("submit_datetime")
        recorded = selected.get("record_datetime")
    else:
        selected = data
        at = data.get(clock)
        modified = data.get("last_modified_time")
        submit = data.get("submit_time")
        recorded = data.get("record_time")
    pk, fields = v.layout(t)
    excluded = {
        *pk,
        "document_id",
        dest,
        "submit_datetime",
        "record_datetime",
        "last_modified_datetime",
    }
    attrs = {
        col: val
        for col, val in selected.items()
        if col in fields and col not in excluded and val is not None
    }
    row = dict(
        attrs=attrs,
        is_deleted=False,
        last_modified_time=instant(modified),
        recorded_at=instant(recorded),
        submit_time=instant(submit),
    )
    row[clock] = instant(at)
    if t == SURGERY:
        end = instant(data.get("surgery_end_time"))
        if (
            end
            and row[clock]
            and datetime.fromisoformat(end) < datetime.fromisoformat(row[clock])
        ):
            return None, "surgery_time_order"
        if not end and old and old["projection"].get("surgery_end_time"):
            return None, "metadata_loss"
        # 沿用 make_event 的未来时间、版本及元数据校验。
        attrs["surgery_end_time"] = end
    event, reason = v.make_event(t, list(k), list(n), row, old, now)
    if event and t == ROUND:
        # 只扩展在院投影，不补事件时间。
        extra = dict(
            record_datetime=row["recorded_at"],
            ward_round_type=data.get("ward_round_type"),
        )
    if event and extra:
        event["document_details"] = extra
    return event, reason


def clock(q):
    q.execute("SELECT clock_timestamp()")
    return q.fetchone()[0]


def seal(q, now):
    # 另一事务看到已提交帧，才可在午夜前确认。过窗不追认。
    q.execute(
        "UPDATE ward.frames SET confirmed=%s WHERE confirmed IS NULL AND observed<=%s AND cutoff>=%s",
        (now, now, now),
    )
    q.execute(
        """INSERT INTO ward.frozen(batch_id,cutoff,observed_at,snapshot,sha256) SELECT DISTINCT ON (cutoff) batch,cutoff,observed,snapshot,sha256
        FROM ward.frames WHERE snapshot->>'guard_revision'='3' AND confirmed<=cutoff AND cutoff<=%s ORDER BY cutoff,observed DESC ON CONFLICT DO NOTHING""",
        (now,),
    )
    q.execute("DELETE FROM ward.frames WHERE cutoff<=%s", (now,))


@phase("cycle", "target")
def cycle(cfg):
    batch = str(uuid4())
    with session(cfg["target"], "target", True) as q:
        now = clock(q)
        q.execute("select max(observed) from ward.cycles")
        last = q.fetchone()[0]
        if last and now <= last:
            raise ValueError("clock_regression")
        q.execute("select native from ward.roster where status<>'OUT'")
        previous = {tuple(k) for (k,) in q}
        q.execute("SELECT t,k,native,origin,fp,event,problem FROM ward.current_item")
        prior = {
            (t, tuple(k)): (tuple(n), origin, fp, event, problem)
            for t, k, n, origin, fp, event, problem in q
        }
        known = defaultdict(list)
        retry = {"future_event", "future_metadata", "registration_untrusted"}
        for (t, _), (_, _, fp, _, reason) in prior.items():
            if fp.startswith("clinical:") and reason not in retry:
                known[t].append(fp[9:])
        records, mapping, scope, documents, children, evidence, proofs, rejected = (
            capture(cfg, now, previous, known)
        )
        publish_start = time.perf_counter()
        q.execute("select t,origin,k from ward.origins")
        pins = {(t, origin): tuple(k) for t, origin, k in q}
        sources = clinical_pins(q, documents, prior, records, pins)
        # 历史归属依据与当轮材料质量分离。重复行不撤销独立证据仍有效的旧批次。
        active = {guard.token([h, n]) for h, n in mapping.items()}
        active.update(
            guard.token([interface, origin, host, mapping[host], event])
            for (interface, origin), (event, host, _) in proofs.items()
            if host in mapping
        )
        used = {}
        updates = []
        changes = []
        items = []
        for t, k in sorted(set(prior) | set(records)):
            found = records.get((t, k), [])
            before = prior.get((t, k))
            oldn, oldsrc, oldfp, old, prev = before or (None,) * 5
            if not found and oldn not in scope and t not in v.CACHE:
                continue
            n, src, data, rawfp = found[0] if found else (oldn, oldsrc, {}, None)
            reason = None
            if not found:
                reason = "source_missing"
            if len(found) > 1:
                reason = "duplicate_source_key"
            if (t, k) in sources:
                src = sources[t, k]
                if pins[t, src] != k:
                    reason = "source_owner_drift"
            if t in v.CACHE:
                for _, origin, _, _ in found:
                    if (t, origin) not in pins:
                        pins[t, origin] = k
                        q.execute(
                            "insert into ward.origins values(%s,%s,%s)",
                            (t, origin, list(k)),
                        )
                    if pins[t, origin] != k:
                        reason = "source_owner_drift"
                if before and k[:3] not in mapping:
                    reason = "mapping_revoked"
                elif before and mapping.get(k[:3]) != oldn:
                    n = oldn
                    reason = "binding_drift"
                elif oldsrc and src != oldsrc:
                    reason = "source_owner_drift"
                if not reason:
                    stable = evidence.get((t, k))
                    reason = guard.check_report(q, t, k, n, stable)
                    if not reason:
                        used[t, n, k[-1]] = guard.token(
                            ["web." + t, src, k[:3], n, stable]
                        )
            if t not in v.CACHE and prev == "binding_drift" and (not found or reason):
                reason = "binding_drift"
            fp = rawfp if rawfp and not reason else digest([found, reason])
            event = old
            if fp == oldfp and prev not in retry:
                reason = prev
            else:
                if not reason:
                    try:
                        enrich = (
                            old
                            and not prev
                            and (
                                (
                                    t == SURGERY
                                    and "surgery_end_time" not in old["projection"]
                                    and old["target"].get("surgery_end_time") is None
                                )
                                or (
                                    t == FIRST
                                    and "record_datetime" not in old["target"]
                                )
                                or (
                                    t == ROUND
                                    and "record_datetime" not in old["projection"]
                                )
                            )
                            and oldfp == "clinical:" + data["_prior_fp"]
                        )
                        # 旧库首次补列遇未来时间，只重试同一份已核验的源版本。
                        if t == SURGERY and old and prev == "future_metadata":
                            enrich = old.get("pending_end_fp") == fp
                        candidate, reason = convert(
                            t, k, n, data, None if enrich else old, now
                        )
                        if t == SURGERY and enrich and reason == "future_metadata":
                            event = dict(old, pending_end_fp=fp)
                        if enrich and candidate:
                            candidate["version"] = old["version"]
                    except (TypeError, ValueError, OverflowError):
                        reason = "invalid_source_value"
                    if not reason and t != REG:
                        if (
                            t == FIRST
                            and old
                            and "record_datetime" not in old["target"]
                        ):
                            # 升级新增列仅允许空值，整行漂移比较仍由 publish 完成。
                            old = dict(
                                old, target=dict(old["target"], record_datetime=None)
                            )
                        reason = v.publish(q, t, candidate, old, document_pk=True)
                        if not reason and t in {adm.TABLE, FIRST, ROUND}:
                            candidate["projection"].update(
                                candidate.pop("document_details")
                            )
                    if not reason:
                        event = candidate
                if t not in v.CACHE and reason and prev == "binding_drift":
                    reason = "binding_drift"
                updates.append(
                    (
                        t,
                        list(k),
                        list(n),
                        oldsrc or src,
                        fp,
                        Json(event) if event else None,
                        reason,
                    )
                )
                changes.append(
                    (batch, t, list(k), fp, Json(event) if event else None, reason)
                )
            if (
                t == adm.TABLE
                and event
                and not reason
                and "sections" not in event["projection"]
            ):
                # 旧版仅能发布已有有效原文，不反推旧章节。
                event["projection"].update(
                    sections={}, content_origin="original", review_verified=False
                )
            if t in v.CACHE and reason == "binding_drift":
                reason = "cache_binding_drift"
            # 已过回访期的历史报告仍记审计，不能独自重建住院状态。
            if t not in v.CACHE or n in scope:
                items.append((list(n), reason, event, t))
        if updates:
            execute_values(
                q,
                """INSERT INTO ward.current_item VALUES %s ON CONFLICT(t,k) DO UPDATE
            SET fp=excluded.fp,event=excluded.event,problem=excluded.problem""",
                updates,
            )
            execute_values(
                q,
                "INSERT INTO ward.history(batch,t,k,fp,event,problem) VALUES %s",
                changes,
            )
        dx_held, dx_changes = adm.reconcile(
            q, batch, items, children, now, scope, instant
        )
        cases = midnight.group(items)
        roster = []
        for native, (events, errors, details) in cases.items():
            if (
                details.get(REG, {}).get("held")
                and "identity_time_drift" in details[REG]["held"]
            ):
                errors.add("identity_time_drift")
            status, reasons, admit, _ = v.decide(events, now, errors)
            if status in ("NEW", "HIGH") and not any(
                e["kind"] in ("admit", "registration") for e in events
            ):
                status, reasons = "C2", ["missing_admission_basis"]
            roster.append((list(native), status, reasons, now))
        if roster:
            execute_values(
                q,
                """INSERT INTO ward.roster(native,status,reasons,checked_at) VALUES %s ON CONFLICT(native)
            DO UPDATE SET status=excluded.status,reasons=excluded.reasons,checked_at=excluded.checked_at""",
                roster,
            )
        logging.warning(
            "phase=publish endpoint=target ms=%d changes=%d",
            elapsed(publish_start),
            len(changes),
        )
        freeze_start = time.perf_counter()
        observed = clock(q)
        if observed < now:
            raise ValueError("clock_regression")
        guard.invalidate(q, active)
        seal(q, observed)
        day = observed.replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = day + timedelta(days=1)
        if cutoff - now <= timedelta(minutes=15) and now >= day:
            snap = midnight.export(
                cases,
                {n: list(h) for h, n in mapping.items()},
                observed,
                cutoff,
                v.decide,
                v.CACHE,
            )
            snap.update(
                guard_revision=3,
                source_id="clinical_inpatient_v1",
                batch_id=batch,
                official_eligible=False,
            )
            required = set()
            for row in snap["rows"]:
                if row["formal_host"]:
                    required.add(guard.token([row["formal_host"], row["native"]]))
                for m in row["materials"] + row["content_only_materials"]:
                    if m["kind"] in v.CACHE:
                        required.add(
                            used[
                                m["kind"],
                                tuple(row["native"]),
                                m["key"].split("/", 1)[-1],
                            ]
                        )
                row["official_eligible"] = False
                row["coverage"]["cache"] = dict(
                    completeness="partial", through=None, complete_sources=[]
                )
            q.execute(
                "INSERT INTO ward.frame_evidence VALUES(%s,%s,%s)",
                (batch, digest(snap), sorted(required)),
            )
            q.execute(
                "insert into ward.frames values(%s,%s,NULL,%s,%s,%s)",
                (batch, observed, cutoff, Json(snap), digest(snap)),
            )
        logging.warning("phase=freeze endpoint=target ms=%d", elapsed(freeze_start))
        stats = dict(
            rejected_pairs=len(links(cfg)) - len(mapping),
            diagnosis_held=dx_held,
            diagnosis_changed=dx_changes,
            cases=len(cases),
            changed=len(changes),
            cache_rejected=dict(rejected),
            held=sum(bool(i[1]) for i in items) + sum(rejected.values()),
            active=sum(r[1] in ("HIGH", "NEW") for r in roster),
        )
        q.execute(
            "insert into ward.cycles values(%s,%s,%s)", (batch, observed, Json(stats))
        )
    return stats


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["check", "install", "once", "watch", "status"])
    p.add_argument("config")
    args = p.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf8"))
    if args.action == "status":
        with session(cfg["target"], "target") as q:
            q.execute(
                "select observed,stats,(select max(cutoff) from ward.frozen) from ward.cycles order by observed desc limit 1"
            )
            print(q.fetchone())
        return
    if args.action == "check":
        print(preflight(cfg))
        return
    if cfg.get("enabled") is not True:
        raise ValueError("disabled")
    if args.action == "install":
        preflight(cfg)
        return install(cfg)
    if args.action == "once":
        return print(cycle(cfg))
    if cfg.get("schedule") is not True:
        raise ValueError("disabled")
    interval = cfg.get("interval_seconds", 180)
    if not 60 <= interval <= 300:
        raise ValueError("interval")
    while True:
        try:
            logging.warning("cycle %s", cycle(cfg))
        except Exception as exc:
            logging.error(
                "cycle_failed %s %s", type(exc).__name__, getattr(exc, "pgcode", None)
            )
        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        logging.error("stopped %s %s", type(exc).__name__, getattr(exc, "pgcode", None))
        raise SystemExit(1) from None
