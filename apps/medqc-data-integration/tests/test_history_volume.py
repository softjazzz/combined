"""仅随离线套件显式运行。使用真实旧版抽取与投递建立合成存量。"""

import json
import resource
import time
import psycopg2
from psycopg2.extensions import cursor
from test_history_recovery import (
    h,
    up,
    row,
    auth,
    prepare,
    read,
    write,
    daily,
    ROOT,
    databases,  # noqa: F401
    synthetic_pg,  # noqa: F401
    DAY,
)

SIZES = {"web.labtest_master": 54830, "web.exam_item_report": 17003, "web.anesthesia_record": 1029}


def observed(spec, num):
    # 独立固定审计表 02 的原值，不读取被测工具状态表。
    states = {
        "web.labtest_master": dict(
            labtest_result_status=None,
            sample_datetime=None if num <= 473 else "2025-12-15 11:01:02",
            received_datetime="2025-12-15 12:01:02",
        ),
        "web.exam_item_report": dict(report_status="已出报告", order_id=" 001^002+003 "),
        "web.anesthesia_record": dict(document_status="保存", anesthesia_method=" 合成原值 "),
    }
    return row(spec, **{spec.key_fields[-1]: str(num).zfill(4)}, **states[spec.name])


def test_volume(databases, monkeypatch):  # noqa: F811
    s, _ = databases
    i, c, _ = s
    old = up.specs(up.DISCHARGE_TIME_REVISION)
    new = up.specs(up.UNIFIED_REVISION)
    write(c, (ROOT / "candidate_setup/history-audit.sql").read_text())
    dst = read(c, "SELECT epoch FROM sync_delivery.identity")[0][0]
    for name, n in SIZES.items():
        spec = old[name]
        prepare(s, spec.publish.table)
        data = [observed(spec, x) for x in range(1, n + 1)]
        start = time.monotonic()
        for off in [0, *range(250, n, 5000)]:
            part = data[off : (250 if off == 0 else off + 5000)]
            assert daily(s, spec, part).written == len(part)
            for cfg in (i, c):
                write(cfg, "ANALYZE")
            print("old", name, off + len(part), round(time.monotonic() - start, 2), flush=True)
        del data
        prev = up.queue(h.contract_identity(spec, up.DELIVERY), 1)
        mapping = h.contract_identity(new[name], up.DELIVERY)
        nxt = up.queue(mapping, 2)
        write(
            c,
            "UPDATE sync_delivery.contract SET mapping_hash=%s,activation=2 WHERE interface_name=%s",
            (mapping, name),
        )
        write(i, "UPDATE sync_delivery.route SET active=false WHERE interface_name=%s", (name,))
        write(i, "INSERT INTO sync_delivery.route VALUES(%s,%s,%s,true)", (dst, name, nxt))
        for table, cols in (
            ("key_contract", "source_fields"),
            ("key_owner", "source_key_hash,key_hash"),
        ):
            write(
                i,
                f"INSERT INTO sync_delivery.{table} SELECT interface_name,%s,{cols} FROM sync_delivery.{table} WHERE interface_name=%s AND mapping_hash=%s",
                (nxt, name, prev),
            )
    for file in up.DDL[2:]:
        write(c, (ROOT / file).read_text())
    for cfg in i, c:
        write(cfg, "ANALYZE")

    def protected():
        result = []
        for cfg, tables in [
            (
                i,
                "cache_raw.source_record sync_delivery.revision sync_delivery.current_revision sync_delivery.pending sync_delivery.key_owner sync_delivery.route sync_ops.sync_checkpoint sync_delivery.destination_anchor",
            ),
            (
                c,
                "sync_delivery.receipt sync_delivery.operation sync_delivery.operation_item sync_delivery.contract",
            ),
        ]:
            for t in tables.split():
                result.append(
                    read(
                        cfg,
                        f"SELECT count(*),bit_xor(hashtextextended(to_jsonb(x)::text,0)) FROM {t} x",
                    )
                )
        for name, spec in [(k, new[k]) for k in SIZES]:
            cols = ",".join(old[name].publish.target_columns)
            result.append(
                read(
                    c,
                    f"SELECT count(*),bit_xor(hashtextextended(to_jsonb(x)::text,0)) FROM (SELECT {cols} FROM {spec.publish_target}) x",
                )
            )
        return result

    before = protected()
    connect = psycopg2.connect
    calls = 0
    locks = []

    class Meter(cursor):
        def execute(self, sql, *args, **kw):
            nonlocal calls
            calls += 1
            if str(sql).startswith("SELECT pg_try_advisory_xact_lock_shared"):
                locks.append(time.monotonic())
            return super().execute(sql, *args, **kw)

    def measured(*a, **kw):
        kw.setdefault("cursor_factory", Meter)
        return connect(*a, **kw)

    monkeypatch.setattr(psycopg2, "connect", measured)

    def measure(fn):
        locks.clear()
        base = calls
        start = time.monotonic()
        result = fn()
        end = time.monotonic()
        return result, [
            round(end - start, 3),
            calls - base,
            round(end - locks[0], 3) if locks else 0,
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        ]

    total = 0
    for name, n in SIZES.items():
        spec = new[name]
        keys = [
            k
            for (k,) in read(
                i,
                "SELECT source_key_hash FROM cache_raw.source_record WHERE interface_name=%s ORDER BY 1",
                (name,),
            )
        ]
        assert len(set(keys)) == len(keys) == n
        seen = set()
        for off in range(0, n, 5000):
            part = keys[off : off + 5000]
            stats = dict(name=name, offset=off, count=len(part))
            plan, stats["plan"] = measure(
                lambda: h.plan_for((i, c), name, "field", DAY, DAY, part, 5000, 5000)
            )
            assert len(h.selected(plan)) == len(part), plan["entries"][0].get("reason")
            assert not seen.intersection(part)
            seen.update(e["key"] for e in h.selected(plan))
            total += sum(len(e["columns"]) for e in h.selected(plan))
            for mode in ("dry-run", "apply", "verify", "resume"):
                result, stats[mode] = measure(lambda: h.run((i, c), plan, mode, auth(plan)))
                assert result["status"] == "ok", result["results"][-1]
                if mode == "resume":
                    assert all(v["status"] == "verified" for v in result["results"])
            print("METRIC", json.dumps(stats), flush=True)
        assert seen == set(keys)
        assert read(
            c,
            "SELECT count(*) FROM sync_delivery.history_action_v1 WHERE interface_name=%s",
            (name,),
        ) == [(n,)]
    assert total == 127219
    assert before == protected()
    assert read(
        c,
        "SELECT count(*) FROM cdm.labtest_master WHERE labtest_result_status IS NULL AND received_datetime=timestamp '2025-12-15 12:01:02' AND sample_datetime IS NOT DISTINCT FROM CASE WHEN test_id::int>473 THEN timestamp '2025-12-15 11:01:02' END",
    ) == [(54830,)]
    assert read(c, "SELECT count(*) FROM cdm.exam_item_report WHERE order_id=' 001^002+003 '") == [
        (17003,)
    ]
    assert read(
        c,
        "SELECT count(*) FROM cdm.anesthesia_record WHERE document_status='保存' AND anesthesia_method=' 合成原值 '",
    ) == [(1029,)]
    later = observed(new["web.exam_item_report"], 1)
    later.update(update_time="2025-12-15 16:00:00", last_modified_datetime="2025-12-15 16:00:00")
    assert daily(s, new["web.exam_item_report"], [later]).written == 1
    assert daily(s, new["web.exam_item_report"], [later]).selected == 0
    print("verified 72862 records, 127219 fields, 473 null, protected snapshots, normal delivery")
