import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from test_clinical_daily_postgres import write

from medqc_ingest import surgery_standard as std
from medqc_ingest.domain import IngestError
from medqc_ingest.surgery_recovery import PINS, recover


def seed(b):
    write(
        b.cdm,
        (
            Path(__file__).resolve().parents[1] / "candidate_setup/clinical-standard-surgery.sql"
        ).read_text(),
    )
    write(
        b.source,
        "UPDATE public.surgery_record SET document_id='MULTI||01',"
        "surgery_begin_time='2026-11-01 01:00:00+00',"
        "surgery_end_time='2026-11-01 02:00:00+00' WHERE document_id='DOC-0902'",
    )
    write(
        b.source,
        "INSERT INTO public.surgery_record SELECT (jsonb_populate_record("
        "NULL::public.surgery_record,to_jsonb(s)||%s::jsonb)).* "
        "FROM public.surgery_record s WHERE document_id='MULTI||01'",
        (
            json.dumps(
                {
                    "document_id": "MULTI||02",
                    "surgery_begin_time": "2026-11-05T01:00:00+00:00",
                    "surgery_end_time": "2026-11-05T02:00:00+00:00",
                }
            ),
        ),
    )


def exercise(b, case, tmp, job):
    with closing(sqlite3.connect(tmp / f"daily-{job}.sqlite3")) as db:
        anchor = json.loads(
            db.execute(
                "select anchor from discharge_roster_evidence where case_hash=?",
                (std.digest(case),),
            ).fetchone()[0]
        )
    rows = []
    c = b.contracts[std.KIND]
    with (
        std.locked_snapshot(b.ingest, "ingest", (), readonly=True) as iq,
        std.locked_snapshot(b.cdm, "cdm", (), readonly=True) as cq,
    ):
        ev = std._current_evidence(iq, c, case, require_complete=True)
        for doc, (rev, _) in ev.items():
            (m,) = std.primary_store._collect(
                iq, cq, "clinical", std.KIND, case, c, exact_key=rev.source_key
            )
            rows.append(
                {
                    "visit_digest": std.digest(sorted((d, r) for d, (r, _) in ev.items())),
                    "keys": [*case, doc],
                    "native": case,
                    "anchor": anchor,
                    "publication": {k: m["publication"][k] for k in PINS},
                    "body_sha256": sha256(m["body"].encode()).hexdigest(),
                }
            )
    assert len(rows) == 2
    # 独立诊断工具只读复算，不靠默认合同猜测生产批准。
    from sf02_readonly import inspect

    b.plan_hash = "synthetic"
    scope = [
        (
            f"S{i:03d}",
            tuple(row["keys"]),
            row["publication"]["source_key_hash"],
            row["publication"]["source_epoch"],
            row["publication"]["generation"],
        )
        for i, row in enumerate(rows)
    ]
    from types import SimpleNamespace

    policy = SimpleNamespace(clinical_institute=case[0], business_institute=case[0])
    result = inspect(b, scope, policy)
    from datetime import date

    from sf02_readonly import explain_day

    with (
        std.locked_snapshot(b.ingest, "ingest", (), readonly=True) as iq,
        std.locked_snapshot(b.cdm, "cdm", (), readonly=True) as cq,
    ):
        day = date.fromisoformat(anchor["day"])
        assert explain_day(iq, cq, case, day) == ["operation_or_scope_unverified"]
        assert explain_day(iq, cq, (*case[:2], "never"), day) == ["no_exact_day_member"]
    assert result["anchored_visits"] == 1
    assert result["counts"] == {
        "binding": {"unique": 2},
        "life": {"USABLE": 2},
        "operation": {"one": 2},
        "material": {"verified": 2},
        "version": {"matched": 2},
        "anchor": {"reconstructed": 2},
    }
    assert inspect(b, [(*scope[0][:-1], -1)], policy)["counts"]["version"] == {"drift": 1}
    for table in (std.OWNER, "cdm.surgery_record"):
        write(b.cdm, f"DELETE FROM {table} WHERE visit_id=%s", (case[2],))
    path = tmp / "synthetic.json"

    def run(phase, index=None):
        data = json.dumps(rows).encode()
        path.write_bytes(data)
        path.chmod(0o600)
        return recover(
            b,
            path,
            sha256(data).hexdigest(),
            phase,
            "TEST" if phase == "execute" else None,
            index_policy=index,
        )

    from sf02_plan94 import prepare

    policy.target = "isolated"

    def verify_plan(new_binding):
        data, checksum, counts = prepare(b, policy, scope, new_binding=new_binding)
        assert sha256(data).hexdigest() == checksum
        assert json.loads(data) == json.loads(json.dumps(rows))
        assert counts == (
            {"would_insert": 2, "would_bind_visits": 1} if new_binding else {"would_insert": 2}
        )
        with pytest.raises(IngestError):
            prepare(b, policy, scope, new_binding=not new_binding)

    # 并发时由真实每日标准化与历史恢复争用同一组 PG 会话锁。
    from unittest.mock import patch

    from medqc_ingest.surgery_recovery import pending

    original_write = pending._write_member
    collisions = []

    def contend(*args, **kwargs):
        with pytest.raises(IngestError) as busy:
            std.reconcile_case(
                b, b.cdm, case, case, {}, from_queue=True, serial=True, discharge_anchor=anchor
            )
        assert busy.value.location == "standard_busy"
        collisions.append(1)
        return original_write(*args, **kwargs)

    verify_plan(False)
    assert run("preview") == {"would_insert": 2}
    write(
        b.source,
        "UPDATE public.surgery_record SET surgery_process='changed' WHERE document_id='MULTI||02'",
    )
    with pytest.raises(IngestError) as err:
        run("execute")
    assert err.value.location == "serial_refreeze_required"
    write(
        b.source,
        "UPDATE public.surgery_record SET surgery_process=(SELECT surgery_process "
        "FROM public.surgery_record WHERE document_id='MULTI||01') "
        "WHERE document_id='MULTI||02'",
    )
    old = rows[-1]["body_sha256"]
    rows[-1]["body_sha256"] = "0" * 64
    with pytest.raises(IngestError):
        run("execute")
    rows[-1]["body_sha256"] = old
    assert run("preview") == {"would_insert": 2}
    with patch.object(pending, "_write_member", contend):
        assert run("execute") == {"inserted": 2}
    assert len(collisions) == 2
    assert run("execute") == run("readback") == {"unchanged": 2}

    # 模拟只有日底册索引、没有历史持久化绑定的两份同住院文书。
    from test_clinical_daily_postgres import read

    from medqc_ingest.daily_dual import BINDING
    from medqc_ingest.surgery_standard_single import AUDIT

    for table in (std.OWNER, "cdm.surgery_record", BINDING):
        write(b.cdm, f"DELETE FROM {table} WHERE visit_id=%s", (case[2],))
    for row in rows:
        write(b.cdm, f"DELETE FROM {AUDIT} WHERE case_doc_hash=%s", (std.digest(row["keys"]),))
    write(
        b.cdm, f"INSERT INTO {BINDING} VALUES(%s,%s,%s,%s,%s,%s)", (*case, *case[:2], "other-visit")
    )
    with pytest.raises(IngestError) as err:
        run("execute", policy)
    assert err.value.location == "binding_conflict"
    write(b.cdm, f"DELETE FROM {BINDING} WHERE visit_id=%s", (case[2],))
    verify_plan(True)
    checked = inspect(b, scope, policy, index_source=b.source)
    assert checked["index_documents"] == {"matched": 2}
    assert checked["index_matched_visits"] == 1
    assert checked["intersection_documents"] == 0
    policy.target = "isolated"
    with pytest.raises(IngestError):
        run("execute")
    query = f"SELECT count(*) FROM {BINDING} WHERE visit_id=%s"
    assert run("preview", policy) == {"would_insert": 2, "would_bind_visits": 1}
    assert read(b.cdm, query, (case[2],)) == [(0,)]
    rows[-1]["body_sha256"] = "0" * 64
    with pytest.raises(IngestError):
        run("execute", policy)
    assert read(b.cdm, query, (case[2],)) == [(0,)]
    rows[-1]["body_sha256"] = old
    assert run("execute", policy) == {"inserted": 2, "bound_visits": 1}
    assert read(b.cdm, query, (case[2],)) == [(1,)]
    assert run("readback", policy) == run("execute", policy) == {"unchanged": 2}
