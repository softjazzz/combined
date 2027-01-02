"""仅新建临时 PG16 集群和合成数据。需要含 #296 的本地仓库、PG16 bin。"""

import sys
import subprocess as sp
import os
import tempfile
import secrets
import socket
import json
import zipfile
from pathlib import Path
from datetime import datetime, timedelta
from unittest.mock import patch
from contextlib import closing


def acceptance(folder):
    if not __debug__:
        raise SystemExit("assertions required")
    repo, pg = map(lambda x: Path(x).resolve(), sys.argv[1:3])
    docker = (
        Path(sys.argv[3]).resolve()
        if len(sys.argv) > 3 and sys.argv[3] != "git"
        else None
    )
    here = Path(__file__).resolve().parent
    root = Path(folder)
    for k in list(os.environ):
        if k.startswith("PG") or k in ("DATABASE_URL", "OPENAI_API_KEY"):
            os.environ.pop(k)
    os.chdir(root)

    sys.path.insert(0, str(here))
    head = "2379a37fece2fe1a8725e91c50cdd8a41bdaef10"
    senior = len(sys.argv) > 4 and sys.argv[4] == "senior"
    if senior or (len(sys.argv) > 4 and sys.argv[4] in {"delta", "surgery"}):
        backend = repo / "apps/medqc-web/backend"
    elif docker:
        from acceptance_r5 import unpack_reader

        backend = unpack_reader(docker, root, head)
    else:
        sp.run(
            [
                "git",
                "-C",
                repo,
                "archive",
                "-o",
                root / "agy.zip",
                head,
                "apps/medqc-web/backend/app",
            ],
            check=True,
        )
        with zipfile.ZipFile("agy.zip") as z:
            z.extractall()
        backend = root / "apps/medqc-web/backend"
    sys.path[:0] = [
        str(here),
        str(here.parents[1] / "apps/medqc-data-integration/src"),
        str(backend),
    ]
    import ward_service as w
    from synthetic_identity import prepare
    from medqc_ingest.domain import build_records
    from medqc_ingest.daily_dual import bind_case, binding_rows
    from medqc_ingest.clinical_consult import _resolve_cases
    from medqc_ingest.clinical_visit_index import VisitIndexPolicy
    from types import SimpleNamespace
    from app.services.running_qc_inpatient_adapter import (
        InpatientRosterAdapter,
        InpatientRosterAdapterConfig,
    )
    from app.services.running_qc import load_trial_case
    from app.services.case_identity import CaseRef
    import sqlalchemy as sa
    import psycopg2 as psy
    from psycopg2.extras import Json

    def run(tool, *args):
        sp.run(
            [pg / (tool + (".exe" if os.name == "nt" else "")), *args],
            stdout=sp.DEVNULL,
            check=True,
        )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    pw = secrets.token_hex(20)
    Path("tmpkey").write_text(pw)
    run(
        "initdb",
        "-A",
        "scram-sha-256",
        "--pwfile=tmpkey",
        "-U",
        "synthetic",
        "-D",
        "pg",
        "--locale=C",
        "-E",
        "UTF8",
    )
    Path("tmpkey").write_text("")
    D = datetime(2032, 1, 4, tzinfo=w.v.ZONE)
    T = D - timedelta(days=3, hours=10)
    N = [
        ("CL", "A", "V1"),
        ("CL", "A", "V2"),
        ("CL", "B", "V1"),
        ("CL", "C", "V1"),
        ("CL", "X", "V1"),
        ("CL", "Y", "V1"),
    ]
    H = [("OTHER" if i == 4 else "CA", n[1], n[2]) for i, n in enumerate(N)]

    def pair(i, j=None):
        return dict(host=H[i], native=N[i if j is None else j])

    def db(name):
        return psy.connect(
            host="127.0.0.1", port=port, user="synthetic", password=pw, dbname=name
        )

    def pairs(q, rows):
        # 合成独立索引和人工确认的机构对照，不能用于现场
        out = []
        for host, native in rows:
            if (host[0], native[0]) != ("CA", "CL") or (host, native) not in [
                (H[i], N[i]) for i in (0, 1, 2, 5)
            ]:
                continue
            if binding_rows(q, host, native) != [host + native]:
                continue
            bind_case(q, host, native, execute=False)
            out.append(dict(host=host, native=native))
        w.links({"verified_pairs": out})
        return out

    def raw(q, i, t, tag, origin=None):
        data = dict(zip(w.v.ID, H[i]))
        data.update(
            report_datetime=T.isoformat(),
            last_modified_datetime=T.isoformat(),
            record_content=tag,
            order_id="O",
            test_id="TEST",
            test_item_id="K",
            print_order_id="PRINT",
            exam_id=tag if tag.startswith("MOVE-") else "E",
            exam_item_id="ITEM",
            result=tag,
            item_name="SYN",
        )
        iface = "web." + t
        rec = build_records(
            list(data), [list(data.values())], w.v.SPECS[iface].key_fields
        )[0]
        q.execute(
            "insert into cache_raw.source_record values (%s,%s,%s)",
            (iface, origin or rec.source_key_hash, Json(rec.payload)),
        )
        return rec.source_key_hash

    def main():
        cfg = json.loads((here / "config.example.json").read_text())
        cfg.update(
            enabled=True,
            clinical_tables=[
                "admission_record",
                "daily_course_record",
                "discharge_record",
            ],
        )
        services = ""
        with closing(db("postgres")) as c:
            c.autocommit = True
            q = c.cursor()
            q.execute("show data_directory")
            assert (
                Path(q.fetchone()[0]).resolve() == (root / "pg").resolve()
                and c.server_version // 10000 == 16
            )
            print("PG", c.server_version, "Python", sys.version.split()[0])
            for role, user, name in [
                ("clinical", "ward295_clinical_ro", "synclinical"),
                ("cache", "ward295_cache_ro", "syncache"),
                ("target", "ward295_owner", w.DB),
                ("reader", "reader295", w.DB),
            ]:
                key = secrets.token_hex(20)
                q.execute("create role " + user + " login password %s", (key,))
                if role == "reader":
                    break
                q.execute(
                    "create database "
                    + name
                    + (" owner " + user if role == "target" else "")
                )
                q.execute("select oid from pg_database where datname=%s", (name,))
                cfg[role].update(
                    port=port, oid=q.fetchone()[0], user=user, database=name
                )
                services += f"[ward_{role}]\nhost=127.0.0.1\nport={port}\ndbname={name}\nuser={user}\npassword={key}\n"
            proofkey = secrets.token_hex(20)
            q.execute("create role ward_evidence_ro login password %s", (proofkey,))
            q.execute("select oid from pg_database where datname='postgres'")
            cfg["evidence"] = dict(
                service="ward_evidence",
                user="ward_evidence_ro",
                ip="127.0.0.1",
                port=port,
                oid=q.fetchone()[0],
                database="postgres",
            )
            services += f"[ward_evidence]\nhost=127.0.0.1\nport={port}\ndbname=postgres\nuser=ward_evidence_ro\npassword={proofkey}\n"
        Path("services").write_text(services)
        os.environ["PGSERVICEFILE"] = str(root / "services")
        with closing(db("synclinical")) as c, c, c.cursor() as q:
            for t in cfg["clinical_tables"]:
                clock = w.v.TABLES[t][1]
                q.execute(
                    f"create table {t}(institute_id text, patient_id text,visit_id text,document_id text,chief_complaint text,record_content text,document_status text,is_deleted bit default B'0',{clock} timestamptz,primary key(institute_id,document_id))"
                )
                if t != "discharge_record":
                    for i, n in enumerate(N):
                        q.execute(
                            f"insert into {t} values(%s,%s,%s,%s,'synthetic','synthetic','有效',B'0',%s)",
                            (*n, t + str(i), T),
                        )
            for t in cfg["diagnosis_tables"]:
                q.execute(
                    f"create table {t}(institute_id text,patient_id text,visit_id text,document_id text,diagnosis_id text,is_deleted bit,diagnosis_type text,diagnosis_name text)"
                )
            q.execute(
                "grant select on all tables in schema public to ward295_clinical_ro"
            )
        if len(sys.argv) > 4 and sys.argv[4] == "delta":
            from acceptance_delta import check_delta

            return check_delta(cfg, db, D)
        if len(sys.argv) > 4 and sys.argv[4] == "surgery":
            from acceptance_surgery import check_surgery

            return check_surgery(cfg, db, D, repo, user, key, port)
        if senior:
            from acceptance_senior import check_senior

            return check_senior(cfg, db, D, repo, user, key, port)
        if len(sys.argv) > 4 and sys.argv[4] == "first":
            from acceptance_first import check_first

            return check_first(cfg, db, D)

        from acceptance_reader import check_readers

        check_readers(cfg, db, services)
        with closing(db("syncache")) as c, c, c.cursor() as q:
            q.execute(
                "create schema cache_raw;create table cache_raw.source_record(interface_name text,source_key_hash text,payload jsonb);grant usage on schema cache_raw to ward295_cache_ro;grant select on cache_raw.source_record to ward295_cache_ro"
            )
            for i in range(6):
                for t in sorted(w.v.CACHE):
                    raw(q, i, t, "SYN" + str(i))
        with closing(db("postgres")) as c, c, c.cursor() as q:
            q.execute(
                "create schema sync_material;create table sync_material.daily_dual_binding(institute_id text,patient_id text,visit_id text,native_institute_id text,native_patient_id text,native_visit_id text,unique(institute_id,patient_id,visit_id),unique(native_institute_id,native_patient_id,native_visit_id))"
            )
            for i in [0, 1, 2, 4, 5]:
                bind_case(q, H[i], N[i], execute=True)
            q.execute(
                "create schema cache; create table cache.clinical_patient_visit_cache_data(institute_id text,patient_id text,visit_id text)"
            )
            q.executemany(
                "insert into cache.clinical_patient_visit_cache_data values (%s,%s,%s)",
                N,
            )
            q.execute(
                "grant usage on schema cache to reader295; grant select on cache.clinical_patient_visit_cache_data to reader295"
            )
            c.commit()
            pol = VisitIndexPolicy("CA", "CL", "2031-01-01", "isolated", "SYN")
            idx = SimpleNamespace(
                database="postgres",
                connection_kwargs=lambda: dict(
                    host="127.0.0.1",
                    port=port,
                    user=user,
                    password=key,
                    dbname="postgres",
                ),
            )
            res = _resolve_cases(q, idx, pol, H)
            assert res[H[4]] == ("institution_mismatch", None)
            assert res[H[3]] == ("bound", N[3]) and not binding_rows(q, H[3], N[3])
            print(
                "PASS real resolver: existing ledger 4, index-only 1 withheld without host proof, wrong institution 1"
            )
            good = pairs(
                q, [(h, n) for h, (state, n) in res.items() if state == "bound"]
            )
            assert len(good) == 4
            prepare(q, "CA", "CL", [H[i] for i in (0, 1, 2, 5)])

        def attest():
            with closing(db("syncache")) as c, c.cursor() as q:
                q.execute(
                    "select interface_name,source_key_hash,payload from cache_raw.source_record"
                )
                evidence = [
                    (t, d["record_content"], h, *(d[k] for k in w.v.ID), w.digest(d))
                    for t, h, d in q
                    if d["record_content"] != "DUPLICATE"
                ]
            with closing(db("postgres")) as c, c, c.cursor() as q:
                q.execute("truncate proof.report_owner")
                q.executemany(
                    "insert into proof.report_owner values(%s,%s,%s,%s,%s,%s,%s)",
                    evidence,
                )

        attest()
        import importlib.util

        source = sp.check_output(
            [
                "git",
                "-C",
                repo,
                "show",
                "f4f34c7efdf1c568bd9af080a85eb64410a11772:tools/clinical_roster/ward_service.py",
            ]
        )
        Path("legacy.py").write_bytes(source)
        spec = importlib.util.spec_from_file_location("legacy", root / "legacy.py")
        legacy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(legacy)
        legacy.install(cfg)
        with closing(db(w.DB)) as c, c, c.cursor() as q:
            q.execute(
                "grant usage on schema ward to reader295; grant select on ward.clinical_roster_v1 to reader295"
            )
        engine = sa.create_engine(
            sa.URL.create(
                "postgresql+psycopg2",
                username=user,
                password=key,
                host="127.0.0.1",
                port=port,
                database=w.DB,
            ),
            connect_args={"options": "-c default_transaction_read_only=on"},
        )
        a = InpatientRosterAdapter(
            InpatientRosterAdapterConfig(
                enabled=True,
                expected_user=user,
                expected_port=port,
                expected_host="127.0.0.1",
            ),
            engine=engine,
        )

        def tick(at):
            with patch.object(
                w, "clock", return_value=at + timedelta(microseconds=321)
            ):
                return w.cycle(cfg)

        def freeze(day):
            with closing(db("synclinical")) as c, c, c.cursor() as q:
                if day >= -2:
                    q.execute(
                        "insert into daily_course_record select institute_id,patient_id,visit_id,document_id||%s,chief_complaint,record_content,document_status,is_deleted,%s from daily_course_record where length(document_id)<22",
                        (str(day), D + timedelta(days=day, hours=-5)),
                    )
            cut = D + timedelta(days=day)
            for mins in [-12, -6, 2]:
                stats = tick(cut + timedelta(minutes=mins))
            snap = a.read_frozen_snapshot(cut)
            assert snap == a.read_frozen_snapshot(
                cut, expected_batch_id=snap["batch_id"], expected_sha256=snap["sha256"]
            )
            result = {}
            assert snap["official_eligible"] is False and snap["trial_only"] is True
            for row in snap["rows"]:
                idx = N.index(tuple(row["native"]))
                case = load_trial_case(snap, CaseRef(*N[idx]))
                result[idx] = {
                    t: [d["record_content"] for d in case.documents.get(t, [])]
                    for t in sorted(w.v.CACHE)
                }
            print(day, stats, snap["sha256"], result, flush=True)
            assert all(
                row["verified_inpatient"] is False
                and row["official_eligible"] is False
                and row["coverage"]["clinical"]["completeness"] == "partial"
                for row in snap["rows"]
            )
            return result

        for bad in [[pair(0), pair(0, 1)], [pair(0), pair(1, 0)]]:
            cfg["verified_pairs"] = bad
            try:
                tick(T)
            except ValueError as e:
                assert str(e) == "ambiguous_mapping"
            else:
                raise AssertionError
        with w.session(cfg["target"], "target") as q:
            q.execute("select count(*) from ward.cycles")
            assert q.fetchone() == (0,)
        print("both ambiguous directions rejected, cycles=0")
        cfg["verified_pairs"] = [pair(3, 4), pair(4, 3)]
        legacy_cut = D - timedelta(days=3)
        for m in (-12, -6, 2):
            with patch.object(
                legacy, "clock", return_value=legacy_cut + timedelta(minutes=m)
            ):
                legacy.cycle(cfg)
        dirty = a.read_frozen_snapshot(legacy_cut)
        assert (
            load_trial_case(dirty, CaseRef(*N[3])).documents["exam_item_report"][0][
                "record_content"
            ]
            == "SYN4"
        )
        w.install(cfg)
        w.install(cfg)
        with w.session(cfg["target"], "target") as q:
            q.execute(
                "select snapshot,reason from ward.frozen join ward.blocked_batch b on batch=batch_id where cutoff=%s",
                (legacy_cut,),
            )
            original, reason = q.fetchone()
            assert (
                w.digest(original) == dirty["sha256"]
                and reason == "legacy_cache_unverified"
            )
        print("PASS legacy R3 polluted snapshot preserved and quarantined")
        cfg["verified_pairs"] = []
        empty = freeze(-2)
        assert len(empty) == 6 and not any(
            v for m in empty.values() for v in m.values()
        )
        print("C1 PASS Clinical only")
        cfg["verified_pairs"] = [
            pair(0, 2),
            pair(2, 0),
            pair(1),
            pair(5),
            pair(3),
            pair(4),
        ]
        with patch.object(w, "clock", return_value=D):
            assert w.preflight(cfg)["rejected_pairs"] == 4
        badfirst = freeze(-1)
        assert len(badfirst) == 6 and all(
            not any(badfirst[i].values()) for i in (0, 2, 3, 4)
        )
        print(
            "C2 PASS same institution swaps rejected, unconfirmed and wrong institution withheld"
        )
        cfg["verified_pairs"] = good
        x = freeze(0)
        baseline = a.read_frozen_snapshot(D)
        first_rows = baseline["rows"]
        with w.session(cfg["target"], "target") as q:
            q.execute("select snapshot from ward.frozen where cutoff=%s", (D,))
            stored_before = q.fetchone()[0]
            assert w.digest(stored_before) == baseline["sha256"]
        assert len(x) == 6
        for i in range(6):
            for t in w.v.CACHE:
                assert x[i][t] == ([] if i in (3, 4) else ["SYN" + str(i)])
        print(
            "PASS 12 reports; no mapping and unapproved institution withheld; repeated numbers across visits distinct"
        )
        if len(sys.argv) > 4 and sys.argv[4] == "X":
            from acceptance_r5 import regression

            regression(w, cfg, db, tick, freeze, a, D, stored_before, attest, N)
            engine.dispose()
            return
        # 以下为隔离反例。两个检查原件属于 A，随后在 B 出现同内容。
        with closing(db("syncache")) as c, c, c.cursor() as q:
            origins = [
                raw(q, 0, "exam_item_report", tag)
                for tag in ["MOVE-FIXED", "MOVE-REHASH"]
            ]
        attest()
        tick(D + timedelta(minutes=5))
        with w.session(cfg["target"], "target") as q:
            q.execute(
                "select record_content from cdm.exam_item_report where patient_id='A' and visit_id='V1'"
            )
            assert {r[0] for r in q} == {"SYN0", "MOVE-FIXED", "MOVE-REHASH"}
            print("PASS two synthetic originals confirmed under A/V1 before transfer")
        with closing(db("syncache")) as c, c, c.cursor() as q:
            q.execute(
                "delete from cache_raw.source_record where payload->>'record_content' like 'MOVE-%%'"
            )
            raw(q, 2, "exam_item_report", "MOVE-FIXED", origins[0])
            changed = raw(q, 2, "exam_item_report", "MOVE-REHASH")
            assert changed != origins[1]
            raw(q, 5, "labtest_master", "DUPLICATE")
            raw(q, 2, "exam_item_report", "MOVE-NO-PROOF")
        attest()
        with closing(db("postgres")) as c, c, c.cursor() as q:
            q.execute("delete from proof.report_owner where event_id='MOVE-NO-PROOF'")
        y = freeze(1)
        assert len(y) == 6 and "MOVE-" not in str(y)
        assert y[5]["labtest_master"] == [] and y[5]["exam_item_report"] == ["SYN5"]
        with w.session(cfg["target"], "target") as q:
            q.execute(
                "select problem,count(*) from ward.current_item where problem is not null group by problem"
            )
            problems = dict(q.fetchall())
            print("reasons", problems)
            assert all(
                problems[k] == 1
                for k in [
                    "source_owner_drift",
                    "report_owner_conflict",
                    "report_unverified",
                    "duplicate_source_key",
                ]
            )
            q.execute(
                "select count(*) from cdm.exam_item_report where patient_id='B' and record_content like 'MOVE-%'"
            )
            assert q.fetchone() == (0,)
        print(
            "PASS moved with unchanged or regenerated origin, missing proof, same-number controls"
        )
        assert a.read_frozen_snapshot(D)["rows"] == first_rows
        cfg["verified_pairs"] = []
        z = freeze(2)
        assert len(z) == 6 and not any(v for m in z.values() for v in m.values())
        print("C3 PASS mapping withdrawal preserves all six Clinical cases")

        def blocked(cut):
            from app.services.running_qc_inpatient_adapter import (
                InpatientRosterUnavailableError,
            )

            try:
                a.read_frozen_snapshot(cut)
            except InpatientRosterUnavailableError as e:
                assert e.code == "inpatient_roster_no_frozen_snapshot"
            else:
                raise AssertionError("blocked batch visible")

        blocked(D)
        blocked(legacy_cut)
        assert a.read_frozen_snapshot(D - timedelta(days=2))["rows"]
        with w.session(cfg["target"], "target") as q:
            q.execute(
                "select snapshot,sha256,reason from ward.frozen join ward.blocked_batch b on b.batch=batch_id where cutoff=%s",
                (D,),
            )
            old, h, reason = q.fetchone()
            assert (
                old == stored_before
                and w.digest(old) == h
                and reason == "cross_source_evidence_lost"
            )
        print(
            "C4 PASS #296 refused old batch; original preserved; Clinical-only unaffected"
        )
        with closing(db("postgres")) as c, c, c.cursor() as q:
            q.execute(
                "update sync_material.daily_dual_binding set native_patient_id='wrong' where patient_id='A' and visit_id='V1'"
            )
        cfg["verified_pairs"] = good
        with patch.object(w, "clock", return_value=D):
            assert w.preflight(cfg)["rejected_pairs"] == 1
        print("PASS contradictory binding veto")
        with closing(db("postgres")) as c, c, c.cursor() as q:
            q.execute("insert into proof.host_stay values('CA','C','V1')")
        cfg["verified_pairs"] = [pair(3)]
        with patch.object(w, "clock", return_value=D):
            assert w.preflight(cfg)["verified_pairs"] == 1
            assert not w.preflight({**cfg, "evidence": None})["verified_pairs"]
        print("PASS index + independent host proof, fail closed without proof service")
        engine.dispose()

    if __name__ == "__main__":
        run(
            "pg_ctl",
            "-D",
            "pg",
            "-l",
            "lab.log",
            "-o",
            f"-h 127.0.0.1 -p {port} -c cluster_name=cross295"
            + (f" -k {root}" if os.name == "posix" else ""),
            "-w",
            "start",
        )
        try:
            main()
        finally:
            run("pg_ctl", "-D", "pg", "-m", "fast", "-w", "stop")
            Path("services").write_text("")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="cross295-r4-") as folder:
        old = Path.cwd()
        try:
            acceptance(folder)
        finally:
            os.chdir(old)
