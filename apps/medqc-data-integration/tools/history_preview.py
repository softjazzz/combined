"""现场只读预演。使用两个只读角色，输出聚合，无 apply 入口。"""

import argparse
import json
from contextlib import ExitStack, closing
from collections import Counter
from datetime import date
from pathlib import Path
import psycopg2
import history_recovery as h


def scan(i, c, name, start, end, limit, keys, endpoint):
    h.need(
        name in h.FIELDS
        and 0 < limit <= 5000
        and date.fromisoformat(start) <= date.fromisoformat(end),
        "scope",
    )
    for q in i, c:
        h.need(h.one(q, "SHOW transaction_read_only") == ("on",), "readonly")
    if keys is None:
        i.execute(
            """SELECT DISTINCT source_key_hash FROM sync_delivery.membership
          WHERE interface_name=%s AND source_date BETWEEN %s AND %s ORDER BY 1 LIMIT %s""",
            (name, start, end, limit + 1),
        )
        keys = [r[0] for r in i]
    h.need(len(keys) <= limit, "split_scope")
    if not keys:
        return {"scanned": 0, "decision": "no_members"}
    keys = h.valid_keys(keys)
    field = h.STATUS[name][0]
    i.execute(
        """SELECT CASE WHEN NOT payload ? %s THEN 'absent'
      WHEN payload->>%s IS NULL THEN 'null' WHEN trim(payload->>%s)='' THEN 'blank'
      WHEN payload->>%s=%s THEN 'observed_match' ELSE 'other' END,count(*)
      FROM cache_raw.source_record WHERE interface_name=%s AND source_key_hash=ANY(%s) GROUP BY 1""",
        (field, field, field, field, h.FIELD_STATUS[name], name, keys),
    )
    report = dict(
        scanned=len(keys), states=dict(i.fetchall()), decision="precheck_only", approved=0
    )
    c.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema='cdm' AND table_name=%s",
        (name[4:],),
    )
    missing = set(h.FIELDS[name]) - {r[0] for r in c}
    if missing:
        return dict(report, blocked="missing_or_invisible", columns=sorted(missing))
    ctx = h.Context(i, c, name, endpoint=endpoint)
    ctx.preload(keys)
    counts, columns, reasons = Counter(), Counter(), Counter()
    for key in keys:
        try:
            e = ctx.examine(key, dict(start=start, end=end, category="field"))[0]
            h.need(e["pending"] in (None, [e["generation"]] * 2), "outstanding_delivery")
            counts[e["status"]] += 1
            columns.update(e["columns"])
            reasons.update(k + "." + v for k, v in e["reasons"].items())
        except h.Block as err:
            counts["review"] += 1
            reasons[str(err)] += 1
    return dict(report, counts=counts, columns=columns, reasons=reasons)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("ingest-user", "cdm-user", "start", "end"):
        p.add_argument("--" + k, required=True)
    p.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "localhost"))
    p.add_argument("--port", type=int, default=5432)
    p.add_argument("--limit", type=int, default=500)
    for k in ("keys", "passfile", "report"):
        p.add_argument("--" + k, type=Path, required=k != "keys")
    p.add_argument("--interface", choices=sorted(h.FIELDS), required=True)
    a = p.parse_args()
    h.protected(a.passfile)
    with ExitStack() as stack:
        qs = []
        for role, user in (("ingest", a.ingest_user), ("cdm", a.cdm_user)):
            db = "medqc_sync_" + role
            conn = stack.enter_context(
                closing(
                    psycopg2.connect(
                        host=a.host,
                        hostaddr="127.0.0.1",
                        port=a.port,
                        user=user,
                        dbname=db,
                        passfile=str(a.passfile.resolve()),
                        connect_timeout=5,
                        options="-c default_transaction_read_only=on -c statement_timeout=60000 -c lock_timeout=2000 -c search_path=pg_catalog -c timezone=UTC",
                    )
                )
            )
            conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
            q = stack.enter_context(conn.cursor())
            h.need(
                h.one(
                    q,
                    "SELECT current_database(),current_user,rolsuper FROM pg_roles WHERE rolname=current_user",
                )
                == (db, user, False),
                "role",
            )
            qs.append(q)
        report = scan(
            *qs,
            a.interface,
            a.start,
            a.end,
            a.limit,
            json.loads(h.protected(a.keys)) if a.keys else None,
            (a.host, a.port),
        )
        for q in qs:
            q.connection.rollback()
    h.save(a.report, h.canonical_json(report).encode())
    print(h.canonical_json(report))
    return 2 if report.get("blocked") or report.get("counts", {}).get("review") else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:
        print(json.dumps({"blocked": str(e) if isinstance(e, h.Block) else type(e).__name__}))
        raise SystemExit(1) from None
