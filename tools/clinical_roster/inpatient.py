"""在院 v7 隔离端。仅允许本机专用合成集群，拒绝外部 DSN。"""

import argparse
from collections import Counter
import os
import time as timer
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import midnight
from inpatient_source import source_view
from psycopg2.extras import Json
from medqc_ingest.control.profiles import ProfileCatalog
from medqc_ingest.domain import canonical_json, sha256_hex
from roster import classify, clinical_signals, identity, project

LAB = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "MedqcInpatientLab03"
SOURCE = "inpatient_fixture_v3"
TARGET = "medqc_inpatient_cdm"
ZONE = timezone(timedelta(hours=8))
REV = "discharge-time-v1+exam-order-v1+lab-times-v1+anesthesia-method-v1"
SPECS = (
    ProfileCatalog({"accepted_manual": {"projection_revision": REV}})
    .get("accepted_manual")
    .specs
)
ID = ("institute_id", "patient_id", "visit_id")
# 来源事件列与目标列分开指定。缺失事件时间不从提交或修改时间推导。
TABLES = {
    "admission_record": ("admit", "admission_time", "admission_datetime"),
    "discharge_record": ("discharge", "discharge_time", "discharge_time"),
    "first_course_record": ("first", "record_time", "record_datetime"),
    "daily_course_record": ("note", "record_time", "record_datetime"),
    "senior_course_record": ("round", "round_time", None),
    "consultation_record": ("consult", "consultation_time", None),
    "transfer_in_record": ("transfer", "transferin_time", None),
    "inpat_drug_order": ("order", "prescribed_time", "prescribed_datetime"),
    "inpat_nondrug_order": ("order", "prescribed_time", "prescribed_datetime"),
    "surgery_record": ("surgery", "surgery_begin_time", "surgery_begin_time"),
    "anesthesia_record": (
        "anesthesia",
        "anesthesia_begin_time",
        "anesthesia_begin_datetime",
    ),
    "nursing_record": ("nursing", "record_time", None),
    "labtest_master": ("lab", "report_datetime", "report_datetime"),
    "labtest_item_report": ("lab", "report_time", "report_time"),
    "exam_item_report": ("exam", "report_time", "report_time"),
}
CACHE = {"labtest_master", "labtest_item_report", "exam_item_report"}
DOC = {
    "admit",
    "note",
    "first",
    "round",
    "consult",
    "surgery",
    "nursing",
    "anesthesia",
    "transfer",
}


def layout(table):
    if table == "surgery_record":
        return ID + ("document_id",), dict.fromkeys(
            (*ID, "document_id", "document_title", "record_content", "surgery_process"),
            "text",
        ) | dict.fromkeys(
            (
                "surgery_begin_time",
                "surgery_end_time",
                "submit_datetime",
                "last_modified_datetime",
                "record_datetime",
            ),
            "timestamp",
        )
    p = SPECS["web." + table].publish
    types = {
        "text": "text",
        "datetime": "timestamp",
        "timestamptz": "timestamptz",
        "date": "date",
    }
    assert p.table == table and p.primary_key[:3] == ID
    fields = {m.target: types[m.target_type] for m in p.mappings}
    if table == "first_course_record":
        fields["record_datetime"] = "timestamp"
    return p.primary_key, fields


def connect(name):
    if name not in (
        "inpatient_fixture_v3",
        "medqc_inpatient_cdm",
        "inpatient_fixture_test_v4",
        "inpatient_cdm_test_v4",
        "postgres",
    ):
        raise ValueError("isolated_database_only")
    db = psycopg2.connect(
        host="127.0.0.1",
        hostaddr="127.0.0.1",
        port=63483,
        user="roster_lab",
        dbname=name,
        password=(LAB / "local.secret").read_text().strip(),
        connect_timeout=3,
        options="-c timezone=Asia/Shanghai -c search_path=pg_catalog -c lock_timeout=2000",
    )
    try:
        with db, db.cursor() as q:
            q.execute(
                "SELECT current_database(),current_setting('cluster_name'),host(inet_server_addr()),inet_server_port(),current_user,current_setting('data_directory')"
            )
            *actual, path = q.fetchone()
            if (
                actual
                != [name, "inpatient_synthetic_v3", "127.0.0.1", 63483, "roster_lab"]
                or db.server_version // 10000 != 16
                or Path(path).resolve() != (LAB / "data").resolve()
            ):
                raise ValueError("isolated_cluster_only")
        return db
    except BaseException:
        db.close()
        raise


def init_origins(q):
    # V5 曾将已编码的绑定冲突再次加前缀。仅首次升级重建，保留旧账供追查。
    q.execute(
        "SELECT to_regclass('ward.origin_seen'),to_regclass('ward.origin_seen_legacy')"
    )
    existing, archived = q.fetchone()
    if existing and archived:
        return
    if existing:
        q.execute("ALTER TABLE ward.origin_seen RENAME TO origin_seen_legacy")
    else:
        q.execute("""CREATE TABLE ward.origin_seen_legacy(
            interface_name text,origin text,host_key text[] NOT NULL,PRIMARY KEY(interface_name,origin))""")
    q.execute("""
        CREATE TABLE ward.origin_seen(LIKE ward.origin_seen_legacy INCLUDING ALL);
        ALTER TABLE ward.origin_seen ADD COLUMN blocked boolean NOT NULL DEFAULT false;
        """)
    restore_origin_history(q)
    q.execute("""
        INSERT INTO ward.origin_seen SELECT * FROM ward.cache_owner ON CONFLICT DO NOTHING;
        INSERT INTO ward.origin_seen SELECT * FROM ward.origin_seen_legacy
          WHERE origin NOT LIKE 'raw:raw:%' ON CONFLICT DO NOTHING;
        UPDATE ward.origin_seen s SET blocked=true
          FROM ward.origin_seen_legacy l WHERE s.interface_name=l.interface_name
          AND s.origin=l.origin AND s.host_key<>l.host_key;
        UPDATE ward.current_item i SET problem='source_owner_drift'
          FROM ward.cache_owner o JOIN ward.origin_seen s USING(interface_name,origin)
          WHERE i.source_table=o.interface_name AND i.source_key=o.host_key
          AND (s.blocked OR o.host_key<>s.host_key) AND i.problem IS NULL;
    """)


def restore_origin_history(q):
    # 完整来源行的 origin 是原始值，冲突摘要只有编码后的 origin。不能按最终原因码推测。
    q.execute("""
        INSERT INTO ward.origin_seen
          SELECT DISTINCT ON (source_table,token) source_table,token,source_key
          FROM (SELECT source_table,source_key,seq,
            CASE WHEN payload - 'origin' = '{}'::jsonb THEN payload->>'origin'
                 ELSE 'raw:'||(payload->>'origin') END AS token
            FROM ward.history WHERE payload->>'origin' IS NOT NULL) h
          ORDER BY source_table,token,seq ON CONFLICT DO NOTHING;
    """)


def recheck_status(q):
    # 升级事务内先撤掉受保护视图的可见性。保留原物理行、原始版本与历史。
    q.execute("""SELECT source_table,source_key,event->>'kind',
            jsonb_build_object('document_status',event->'data'->'document_status',
            'report_status',event->'data'->'report_status',
            'labtest_result_status',event->'data'->'labtest_result_status')
            FROM ward.current_item WHERE problem IS NULL AND event IS NOT NULL
            AND (event->'data') ?| array['document_status','report_status','labtest_result_status']
            FOR UPDATE""")
    for table, key, kind, data in q.fetchall():
        reason = midnight.status_problem(data, kind)
        if reason:
            q.execute(
                """WITH held AS (
                UPDATE ward.current_item SET problem=%s WHERE source_table=%s AND source_key=%s AND problem IS NULL
                RETURNING source_table,source_key,fingerprint,problem)
                INSERT INTO ward.history(observed,source_table,source_key,fingerprint,outcome,payload)
                SELECT clock_timestamp(),source_table,source_key,fingerprint,problem,'{"recheck":"v7"}'::jsonb FROM held""",
                (reason, table, key),
            )


def init():
    with closing(connect("postgres")) as db:
        db.autocommit = True
        with db.cursor() as q:
            for name in (SOURCE, TARGET):
                q.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,))
                if not q.fetchone():
                    q.execute("CREATE DATABASE " + name)
    for name in (SOURCE, TARGET):
        with closing(connect(name)) as db, db, db.cursor() as q:
            if name == SOURCE:
                q.execute("""CREATE SCHEMA IF NOT EXISTS fixture;
                CREATE TABLE IF NOT EXISTS fixture.registration(
                  native text[] PRIMARY KEY, admission_time timestamptz,
                  reliable boolean NOT NULL DEFAULT false, status text NOT NULL, is_deleted boolean NOT NULL DEFAULT false);
                CREATE TABLE IF NOT EXISTS fixture.exit_plan(
                  native text[] PRIMARY KEY,documented_at timestamptz NOT NULL);
                CREATE TABLE IF NOT EXISTS fixture.binding(native text[] PRIMARY KEY,host text[] UNIQUE NOT NULL);
                """)
            else:
                q.execute("""CREATE SCHEMA IF NOT EXISTS cdm;
                CREATE SCHEMA IF NOT EXISTS ward;
                CREATE TABLE IF NOT EXISTS ward.current_item(
                 source_table text, source_key text[], fingerprint text NOT NULL,
                 native text[], event jsonb, problem text, first_seen timestamptz NOT NULL,
                 PRIMARY KEY(source_table,source_key));
                CREATE TABLE IF NOT EXISTS ward.history(
                 seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,observed timestamptz,
                 source_table text,source_key text[],fingerprint text,outcome text,payload jsonb);
                CREATE TABLE IF NOT EXISTS ward.roster(
                 institute_id text,patient_id text,visit_id text,status text,reasons text[],
                 verified_inpatient boolean NOT NULL DEFAULT false CHECK(NOT verified_inpatient),
                 admission_at timestamptz,last_activity_at timestamptz,checked_at timestamptz,
                 formal_host text[],coverage jsonb,primary key(institute_id,patient_id,visit_id));
                CREATE TABLE IF NOT EXISTS ward.cache_owner(
                  interface_name text,origin text,host_key text[] NOT NULL,
                  PRIMARY KEY(interface_name,origin),UNIQUE(interface_name,host_key));
                CREATE TABLE IF NOT EXISTS ward.observation(
                  observed timestamptz PRIMARY KEY,items jsonb NOT NULL,bindings jsonb NOT NULL);
                ALTER TABLE ward.observation ADD COLUMN IF NOT EXISTS frame_version smallint;
                """)
                init_origins(q)
                recheck_status(q)
                q.execute("""
                CREATE TABLE IF NOT EXISTS ward.daily(
                  cutoff timestamptz PRIMARY KEY,observed timestamptz NOT NULL,snapshot jsonb NOT NULL,sha256 text NOT NULL);
                CREATE TABLE IF NOT EXISTS ward.checkpoint(singleton boolean PRIMARY KEY CHECK(singleton),cutoff timestamptz);
                CREATE TABLE IF NOT EXISTS ward.transitions(
                 institute_id text,patient_id text,visit_id text,observed timestamptz,
                 previous_status text,status text,reasons text[]);
                CREATE OR REPLACE VIEW ward.active AS SELECT * FROM ward.roster WHERE status IN ('HIGH','NEW');""")
            for t, (_, clock, _) in TABLES.items():
                pk, fields = layout(t)
                if name == SOURCE:
                    # 独立合成源的扩展包承载相同语义的CDM列。没有模拟源版本号。
                    q.execute(f"""CREATE TABLE IF NOT EXISTS fixture.{t}(
                    {",".join(k + " text" for k in (*ID, pk[3] if len(pk) > 3 else "document_id"))},
                    {clock} timestamptz,recorded_at timestamptz,submit_time timestamptz,
                    last_modified_time timestamptz,is_deleted boolean NOT NULL DEFAULT false,
                    attrs jsonb NOT NULL,PRIMARY KEY({",".join((*ID, pk[3] if len(pk) > 3 else "document_id"))}))""")
                    source_view(q, t, *TABLES[t], pk, fields, t in CACHE)
                else:
                    q.execute(
                        f"CREATE TABLE IF NOT EXISTS cdm.{t}({','.join(k + ' ' + v for k, v in fields.items())},PRIMARY KEY({','.join(pk)}))"
                    )
                    q.execute(
                        f"""CREATE OR REPLACE VIEW ward.{t} AS SELECT m.* FROM cdm.{t} m JOIN ward.active r USING(institute_id,patient_id,visit_id)
                        WHERE EXISTS(SELECT 1 FROM ward.current_item i WHERE i.source_table='{t}' AND i.problem IS NULL
                         AND i.native=ARRAY[m.institute_id,m.patient_id,m.visit_id]
                         AND i.event->'target'=to_jsonb(m))"""
                    )


def decide(events, now, errors):
    visible = [e for e in events if e["at"] and datetime.fromisoformat(e["at"]) <= now]
    uncertain = any(
        e["kind"] == "discharge"
        and (not e["at"] or datetime.fromisoformat(e["at"]) > now)
        for e in events
    )
    status, reasons, admit = classify(
        [dict(e, kind="admit") if e["kind"] == "registration" else e for e in visible],
        now,
        datetime.fromisoformat,
    )
    signals = clinical_signals(visible)
    last = max((e["at"] for e in signals), default=None)
    if errors:
        status, reasons = "CONFLICT", sorted(errors)
    elif status not in ("CONFLICT", "OUT"):
        if uncertain:
            status, reasons = "LEAVING", ["exit_document_time_unconfirmed"]
        elif status == "LEAVING" and "exit_plan_not_discharge" in reasons:
            return status, reasons, admit, last
        elif (
            not admit
            and any(e["kind"] == "admit" for e in events)
            and any(
                e["kind"] != "consult"
                and now - datetime.fromisoformat(e["at"]) <= timedelta(days=3)
                for e in signals
            )
        ):
            status, reasons = "HIGH", ["admission_document_only", "recent_activity"]
        elif not admit and any(
            e["kind"] in {"first", "surgery", "note", "round", "transfer"}
            for e in events
        ):
            status, reasons = "C1", ["document_without_admission"]
        elif not admit and (
            status != "NEW"
            or any(
                e["kind"] == "order"
                and (now - datetime.fromisoformat(e["at"])).total_seconds() > 86400
                for e in visible
            )
        ):
            status, reasons = "C2", ["insufficient_admission_evidence"]
        elif (
            admit
            and (now - datetime.fromisoformat(admit)).total_seconds() > 259200
            and (
                not last
                or (now - datetime.fromisoformat(last)).total_seconds() > 259200
            )
        ):
            status, reasons = "SILENT", ["no_recent_event_keep_tracking"]
        elif status == "POSSIBLE":
            status, reasons = "C1", reasons
    return status, reasons, admit, last


def stamp(v):
    return datetime.fromisoformat(v).astimezone(ZONE).isoformat() if v else None


def make_event(t, key, native, row, old, now):
    kind, clock, dest = TABLES[t]
    pk, fields = layout(t)
    attrs = dict(row["attrs"])
    if kind == "order":
        visit = str(
            attrs["visit_type"] if attrs.get("visit_type") is not None else ""
        ).strip()
        if (visit and visit not in ("住院", "I")) or any(
            str(attrs.get(k) or "").strip() in ("出院带药", "出院用药", "门诊", "急诊")
            for k in ("order_type", "drug_type", "order_scope")
        ):
            return None, "non_inpatient_order"
    if row["is_deleted"]:
        return None, "deletion_review"
    if set(attrs) - fields.keys() or set(attrs) & {
        *pk,
        "document_id",
        "order_id" if kind == "order" else "",
        "last_modified_datetime",
        "submit_datetime",
        dest,
    }:
        return None, "field_contract"
    if kind in DOC and (
        not isinstance(attrs.get("record_content"), str)
        or not attrs["record_content"].strip()
    ):
        return None, "blank_document"
    problem = midnight.status_problem(attrs, kind)
    if problem:
        return None, problem
    if "record_datetime" in attrs:
        return None, "field_contract"
    at = stamp(row[clock])
    modified = stamp(row["last_modified_time"])
    if any(
        v and datetime.fromisoformat(v) > now
        for v in (modified, stamp(row["recorded_at"]), stamp(row["submit_time"]))
    ):
        return None, "future_metadata"
    if at and datetime.fromisoformat(at) > now and kind != "discharge":
        return None, "future_event"
    for col, val in attrs.items():
        if fields.get(col) in ("timestamp", "timestamptz", "date") and val:
            try:
                dt = datetime.fromisoformat(val)
            except (TypeError, ValueError):
                return None, "invalid_metadata"
            if (dt if dt.tzinfo else dt.replace(tzinfo=ZONE)) > now:
                return None, "future_metadata"
    if kind in ("order", "exam", "lab") and not at:
        return None, "unknown_event_time"
    if kind == "order":
        attrs["last_modified_datetime"] = modified
        attrs["order_class"] = "nondrug" if "nondrug" in t else "drug"
    if kind in DOC:
        attrs["body"] = attrs["record_content"]
    if old and (
        not modified
        or not old["modified"]
        or datetime.fromisoformat(modified) <= datetime.fromisoformat(old["modified"])
    ):
        return None, "clock_not_advanced"
    e = dict(
        native=native,
        key=key[-1],
        kind=kind,
        source=t,
        at=at,
        modified=modified,
        seen=now.isoformat(),
        data=attrs,
        state="active",
        version=(old["version"] + 1 if old else 1),
    )
    if old:
        if old["kind"] != kind or old["native"] != native or old["key"] != key[-1]:
            return None, "material_identity_drift"
        if (
            old["at"]
            and at
            and datetime.fromisoformat(old["at"]) > datetime.fromisoformat(at)
        ):
            return None, "event_time_regression"
        if old["at"] and not at:
            return None, "event_time_loss"
        if (
            kind in ("admit", "discharge")
            and old["at"] != at
            and not (kind in {"admit", "discharge"} and old["at"] is None and at)
        ):
            return None, "identity_time_drift"
        if (
            old["projection"].get("document_id")
            and old["projection"]["document_id"] != key[-1]
        ):
            return None, "document_drift"
        if any(
            old["projection"].get(k) and not row[src]
            for k, src in (
                ("submit_datetime", "submit_time"),
                ("record_datetime", "recorded_at"),
            )
        ):
            return None, "metadata_loss"
        errs = set()
        if t in CACHE:
            # 本地观察序号不是源版本。按投影实际保存的身份和源修改时钟判定。
            anchors = {
                "exam_item_report": ("exam_id", "item_id", "order_id", "report_status"),
                "labtest_master": ("order_id", "labtest_result_status"),
                "labtest_item_report": ("test_id", "item_id", "report_status"),
            }[t]
            if old["at"] != at or any(
                old["data"].get(k) != attrs.get(k) for k in anchors
            ):
                return None, "report_identity_changed"
            if any(
                str(v or "").strip() and not str(attrs.get(k) or "").strip()
                for k, v in old["data"].items()
            ):
                return None, "report_value_loss"
            if (
                old["data"].get("update_time")
                and attrs["update_time"] < old["data"]["update_time"]
            ):
                return None, "report_clock_regression"
        else:
            project({t: [dict(x, at=x["at"] or "") for x in (old, e)]}, errs)
        if errs:
            return None, sorted(errs)[0]
    data = {
        **dict(zip(pk, native + [key[-1]])),
        **{k: v for k, v in attrs.items() if k in fields},
    }
    if "document_id" in fields:
        data["document_id"] = key[-1]
    for col, value in (
        (dest, at),
        ("submit_datetime", stamp(row["submit_time"])),
        ("last_modified_datetime", modified),
        ("record_datetime", stamp(row["recorded_at"])),
    ):
        if col and col in fields and (value or col not in data):
            data[col] = value
    e["projection"] = data
    return e, None


def publish(q, t, e, old, *, document_pk=False):
    pk, fields = layout(t)
    if document_pk and t == "admission_record":
        pk = ID + ("document_id",)
    data = e["projection"]
    where = " AND ".join(k + "=%s" for k in pk)
    args = [data[k] for k in pk]
    if (
        args != list(e["native"]) + [e["key"]] * (len(pk) - 3)
        or data.get("document_id", e["key"]) != e["key"]
    ):
        return "projection_key_drift"
    q.execute(f"SELECT to_jsonb(m) FROM cdm.{t} m WHERE {where} FOR UPDATE", args)
    current = q.fetchone()
    if (current[0] if current else None) != (old["target"] if old else None):
        return "target_drift"
    if e is old:
        return None
    cols = ",".join(data)
    if old:
        stmt = f"UPDATE cdm.{t} AS m SET ({cols})=(SELECT {cols} FROM jsonb_populate_record(NULL::cdm.{t},%s)) WHERE {where}"
    else:
        stmt = f"INSERT INTO cdm.{t} AS m ({cols}) SELECT {cols} FROM jsonb_populate_record(NULL::cdm.{t},%s)"
    q.execute(stmt + " RETURNING to_jsonb(m)", [Json(data)] + (args if old else []))
    e["target"] = q.fetchone()[0]
    return None


def last_published(q, t, key):
    q.execute(
        "SELECT payload FROM ward.history WHERE source_table=%s AND source_key=%s AND outcome='published' ORDER BY seq DESC LIMIT 1",
        (t, key),
    )
    hit = q.fetchone()
    return hit[0] if hit else None


def tick(now):
    if now.tzinfo is None or now.microsecond:
        raise ValueError("clock")
    now = now.astimezone(ZONE)
    changes = reviews = 0
    with (
        closing(connect(TARGET)) as target,
        target,
        target.cursor() as q,
        closing(connect(SOURCE)) as src,
    ):
        q.execute("SELECT pg_try_advisory_xact_lock(6348303)")
        if not q.fetchone()[0]:
            raise ValueError("busy")
        q.execute("SELECT cutoff FROM ward.checkpoint")
        cutoff = q.fetchone()
        if cutoff and now < cutoff[0]:
            raise ValueError("cutoff_regression")
        src.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with src, src.cursor() as r:
            r.execute("SELECT host,native FROM fixture.binding")
            links = {identity(h): identity(n) for h, n in r.fetchall()}
            reverse = {n: h for h, n in links.items()}
            # 结构化计划仅用作隔离信号。绝不从正文猜测，不能等同实际出院。
            r.execute(
                "SELECT native,documented_at FROM fixture.exit_plan WHERE documented_at<=%s",
                (now,),
            )
            plans = [(identity(n), at.isoformat()) for n, at in r.fetchall()]
            r.execute(
                "SELECT native,admission_time,reliable,status,is_deleted FROM fixture.registration"
            )
            registrations = r.fetchall()
            q.execute(
                """SELECT i.source_table,i.source_key FROM ward.current_item i WHERE i.source_table=ANY(%s)
                     AND i.event IS NOT NULL AND NOT EXISTS(SELECT 1 FROM ward.cache_owner o
                     WHERE o.interface_name=i.source_table AND o.host_key=i.source_key)""",
                (list(CACHE),),
            )
            legacy = {(t, tuple(k)) for t, k in q.fetchall()}
            q.execute(
                "SELECT source_table,source_key,fingerprint,native,problem FROM ward.current_item"
            )
            prior = {
                (t, tuple(k)): (fp, n, reason) for t, k, fp, n, reason in q.fetchall()
            }

            # 非文本就诊类型沿用原有保护。
            q.execute("""SELECT source_table,source_key FROM ward.current_item WHERE problem IS NULL
                AND event->'data'->'visit_type'='0'::jsonb""")
            recheck = {(t, tuple(k)) for t, k in q.fetchall()}
            unresolved = {k for k, v in prior.items() if v[2] == "binding_drift"}

            def ingest(t, key, fp, native, row, reason):
                nonlocal changes, reviews
                q.execute(
                    "SELECT event FROM ward.current_item WHERE source_table=%s AND source_key=%s",
                    (t, key),
                )
                saved = q.fetchone()
                old = saved[0] if saved else None
                e = None
                if old and list(native or []) != old["native"]:
                    reason = "binding_drift"
                    native = old["native"]
                if not reason:
                    if (
                        old
                        and (t, tuple(key)) in unresolved
                        and not midnight.status_problem(old["data"], old["kind"])
                        and row == last_published(q, t, key)
                    ):
                        e = old
                    else:
                        e, reason = make_event(t, key, list(native), row, old, now)
                    if not reason:
                        reason = publish(q, t, e, old)
                if reason and (t, tuple(key)) in unresolved:
                    reason = "binding_drift"
                if reason:
                    reviews += 1
                else:
                    changes += 1
                q.execute(
                    """INSERT INTO ward.history(observed,source_table,source_key,fingerprint,outcome,payload)
                  VALUES(%s,%s,%s,%s,%s,%s)""",
                    (now, t, key, fp, reason or "published", Json(row)),
                )
                q.execute(
                    """INSERT INTO ward.current_item VALUES(%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(source_table,source_key) DO UPDATE SET fingerprint=excluded.fingerprint,
                native=excluded.native,event=excluded.event,problem=excluded.problem""",
                    (
                        t,
                        key,
                        fp,
                        native,
                        (Json(old) if old else None) if reason else Json(e),
                        reason,
                        now,
                    ),
                )

            # 先比较完整键和摘要，只有变化的材料才传输正文。遗漏也必须隔离。
            for t in TABLES:
                pk, _ = layout(t)
                cols = (*ID, pk[3] if len(pk) > 3 else "document_id")
                r.execute(
                    f"SELECT {','.join(cols)},{'origin,' if t in CACHE else ''}encode(sha256(convert_to(to_jsonb(x)::text,'UTF8')),'hex') FROM observed.{t} x"
                )
                records = r.fetchall()
                counts = Counter(tuple(x[:4]) for x in records)
                visited = set()
                for *key, digest in records:
                    origin = key.pop() if t in CACHE else None
                    source = identity(key[:3])
                    if not isinstance(key[-1], str) or not key[-1].startswith("DEMO_"):
                        raise ValueError("synthetic_only")
                    native = links.get(source) if t in CACHE else source
                    duplicate = counts[tuple(key)] > 1
                    if t in CACHE:
                        token = (
                            "raw:" + origin
                            if origin
                            else "fixture:" + canonical_json(key)
                        )
                        if origin is not None and not origin.strip():
                            prior.pop((t, tuple(key)), None)
                            ingest(
                                t,
                                key,
                                "invalid_origin",
                                list(native) if native else None,
                                {},
                                "empty_cache_origin",
                            )
                            continue
                        q.execute(
                            "SELECT origin,host_key FROM ward.cache_owner WHERE interface_name=%s AND (origin=%s OR host_key=%s)",
                            (t, token, key),
                        )
                        owners = q.fetchall()
                        # 首见与允许发布分离，首次被拒的来源也不可改挂。
                        # 仅有旧双前缀记录时不能确定是否为合法的同名原始键。
                        if token.startswith("raw:raw:"):
                            q.execute(
                                """SELECT EXISTS(SELECT 1 FROM ward.origin_seen_legacy l
                                WHERE interface_name=%s AND origin=%s AND NOT EXISTS(
                                SELECT 1 FROM ward.origin_seen s WHERE s.interface_name=l.interface_name AND s.origin=l.origin))""",
                                (t, token),
                            )
                            if q.fetchone()[0]:
                                prior.pop((t, tuple(key)), None)
                                ingest(
                                    t,
                                    key,
                                    "ambiguous_origin",
                                    list(native) if native else None,
                                    {},
                                    "legacy_cache_owner_unverified",
                                )
                                continue
                        q.execute(
                            "INSERT INTO ward.origin_seen VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                            (t, token, key),
                        )
                        q.execute(
                            "SELECT host_key,blocked FROM ward.origin_seen WHERE interface_name=%s AND origin=%s",
                            (t, token),
                        )
                        pinned, blocked = q.fetchone()
                        unsafe = blocked or (t, tuple(key)) in legacy
                        if (
                            not duplicate
                            and not owners
                            and pinned == key
                            and not unsafe
                        ):
                            q.execute(
                                "INSERT INTO ward.cache_owner VALUES(%s,%s,%s)",
                                (t, token, key),
                            )
                        elif not duplicate and (
                            unsafe or pinned != key or owners != [(token, key)]
                        ):
                            # 先拦截改挂，不能向新三键写入，旧键缺失由后续差集隔离。
                            fp = sha256_hex(
                                canonical_json([digest, token, "drift", native])
                            )
                            prev = prior.pop((t, tuple(key)), None)
                            if not prev or prev[0] != fp:
                                ingest(
                                    t,
                                    key,
                                    fp,
                                    list(native) if native else None,
                                    {"origin": token},
                                    "legacy_cache_owner_unverified"
                                    if unsafe
                                    else "source_owner_drift",
                                )
                            continue
                    if duplicate:
                        if tuple(key) not in visited:
                            visited.add(tuple(key))
                            prev = prior.pop((t, tuple(key)), None)
                            duplicate_fp = sha256_hex(
                                canonical_json(["duplicate", native])
                            )
                            if not prev or prev[0] != duplicate_fp:
                                ingest(
                                    t,
                                    key,
                                    duplicate_fp,
                                    list(native) if native else None,
                                    {},
                                    "duplicate_source_key",
                                )
                        continue
                    fp = sha256_hex(canonical_json([digest, native]))
                    prev = prior.pop((t, tuple(key)), None)
                    if (
                        prev
                        and prev[0] == fp
                        and (t, tuple(key)) not in recheck
                        and prev[2]
                        not in ("future_event", "future_metadata", "unknown_admission")
                    ):
                        continue
                    r.execute(
                        f"SELECT to_jsonb(x) FROM observed.{t} x WHERE "
                        + " AND ".join(k + "=%s" for k in cols),
                        key,
                    )
                    row = r.fetchone()[0]
                    ingest(
                        t,
                        key,
                        fp,
                        list(native) if native else None,
                        row,
                        None if native else "binding_unresolved",
                    )
            for (t, key), (fp, native, reason) in prior.items():
                drift = (
                    t in CACHE
                    and native
                    and links.get(key[:3]) != tuple(native)
                    and last_published(q, t, list(key)) is not None
                )
                if fp != "absent" or (drift and reason != "binding_drift"):
                    ingest(
                        t,
                        list(key),
                        "absent",
                        native,
                        {},
                        "binding_drift"
                        if drift or reason == "binding_drift"
                        else "source_missing",
                    )

        q.execute("""SELECT native,problem,event,source_table FROM ward.current_item
                  WHERE native IS NOT NULL ORDER BY source_table,source_key""")
        items = q.fetchall()
        for n, at, reliable, status, deleted in registrations:
            native = list(identity(n))
            problem = None
            if deleted or status != "有效":
                problem = "inactive_registration"
            elif not at or not reliable:
                problem = "untrusted_registration_time"
            elif at > now:
                problem = "future_registration"
            items.append(
                (
                    native,
                    problem,
                    None
                    if problem
                    else dict(
                        native=native,
                        kind="registration",
                        source="inpat_registration",
                        at=at.astimezone(ZONE).isoformat(),
                        seen=now.isoformat(),
                        data={},
                    ),
                    "inpat_registration",
                )
            )
        for native, at in plans:
            items.append(
                (
                    list(native),
                    None,
                    dict(
                        at=at,
                        seen=now.isoformat(),
                        kind="exit_plan",
                        source="exit_plan",
                        data={},
                    ),
                    "exit_plan",
                )
            )
        cases = midnight.group(items)
        # 登记行单独消失时，同样保留后台追踪，不能遗留活跃状态。
        q.execute(
            "SELECT institute_id,patient_id,visit_id FROM ward.roster WHERE coverage ? 'inpat_registration'"
        )
        for k in q.fetchall():
            if k not in cases:
                cases[k] = (
                    [],
                    set(),
                    {
                        "inpat_registration": {
                            "complete": False,
                            "held": ["source_missing"],
                        }
                    },
                )
        # 按实测完成时间记录。每个午夜只保留最近一轮成功观察，非午夜不复制正文。
        if TARGET == "medqc_inpatient_cdm":
            q.execute("SELECT clock_timestamp()")
            observed = q.fetchone()[0]
        else:
            observed = now
        day = observed.replace(hour=0, minute=0, second=0, microsecond=0)
        boundary = day if observed == day else day + timedelta(days=1)
        if boundary - observed <= timedelta(minutes=15):
            q.execute(
                "DELETE FROM ward.observation WHERE frame_version=7 AND observed BETWEEN %s AND %s",
                (boundary - timedelta(minutes=15), boundary),
            )
            q.execute(
                "INSERT INTO ward.observation(observed,items,bindings,frame_version) VALUES(%s,%s,%s,7)",
                (observed, Json(items), Json(sorted(reverse.items()))),
            )
        if observed >= day + timedelta(hours=2):
            q.execute(
                "SELECT EXISTS(SELECT 1 FROM ward.observation WHERE frame_version=7 AND observed BETWEEN %s AND %s) AND NOT EXISTS(SELECT 1 FROM ward.daily WHERE cutoff=%s)",
                (day - timedelta(minutes=15), day, day),
            )
            if q.fetchone()[0]:
                midnight.freeze(q, day, observed, decide, CACHE)
        for key, (events, errors, coverage) in cases.items():
            status, reasons, admit, last = decide(events, now, errors)
            host = reverse.get(key)
            q.execute(
                "SELECT status FROM ward.roster WHERE institute_id=%s AND patient_id=%s AND visit_id=%s",
                key,
            )
            previous = q.fetchone()
            if not previous or previous[0] != status:
                q.execute(
                    "INSERT INTO ward.transitions VALUES(%s,%s,%s,%s,%s,%s,%s)",
                    (*key, now, previous[0] if previous else None, status, reasons),
                )
            q.execute(
                """INSERT INTO ward.roster VALUES(%s,%s,%s,%s,%s,false,%s,%s,%s,%s,%s)
              ON CONFLICT(institute_id,patient_id,visit_id) DO UPDATE SET
              status=excluded.status,reasons=excluded.reasons,admission_at=excluded.admission_at,
              last_activity_at=excluded.last_activity_at,checked_at=excluded.checked_at,
              formal_host=excluded.formal_host,coverage=excluded.coverage""",
                (
                    *key,
                    status,
                    reasons,
                    admit,
                    last,
                    now,
                    list(host) if host else None,
                    Json(coverage),
                ),
            )
        q.execute(
            "INSERT INTO ward.checkpoint VALUES(true,%s) ON CONFLICT(singleton) DO UPDATE SET cutoff=excluded.cutoff",
            (now,),
        )
        q.execute("SELECT count(*) FROM ward.current_item WHERE problem IS NOT NULL")
        return dict(
            published=changes,
            review=reviews,
            unresolved=q.fetchone()[0],
            episodes=len(cases),
        )


def freeze(cutoff):
    with closing(connect(TARGET)) as db, db, db.cursor() as q:
        q.execute("SELECT pg_advisory_xact_lock(6348303)")
        q.execute("SELECT clock_timestamp()")
        return midnight.freeze(q, cutoff, q.fetchone()[0], decide, CACHE)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["init", "once", "watch", "freeze"])
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--day", type=datetime.fromisoformat)
    args = parser.parse_args()
    if args.action == "init":
        init()
    elif args.action == "freeze":
        if not args.day or args.day.tzinfo:
            parser.error("local day required")
        result = freeze(args.day.replace(tzinfo=ZONE))
        print(result["as_of"], len(result["rows"]), sha256_hex(canonical_json(result)))
    else:
        if args.interval < 1:
            parser.error("interval")
        while True:
            print(tick(datetime.now(ZONE).replace(microsecond=0)), flush=True)
            if args.action == "once":
                break
            timer.sleep(args.interval)
