from contextlib import closing
from time import perf_counter

import psycopg2
import pytest
from test_delivery_postgres import ROOT, databases, extract, publish, synthetic_pg  # noqa: F401

from medqc_ingest.control.accepted import (
    ANESTHESIA_REVISION,
    DISCHARGE_TIME_REVISION,
    UNIFIED_REVISION,
    AcceptedManualCatalog,
)
from medqc_ingest.delivery import activate_contract, contract_identity
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository


def test_anesthesia(databases, monkeypatch):  # noqa: F811
    import test_delivery_postgres as fixtures

    settings, _ = databases
    ingest, cdm, _ = settings
    name = "web.anesthesia_record"
    base, new = [
        AcceptedManualCatalog(projection_revision=r).approved.specs
        for r in (DISCHARGE_TIME_REVISION, ANESTHESIA_REVISION)
    ]
    assert len(new) == 40 and [k for k in base if base[k] != new[k]] == [name]
    combined = AcceptedManualCatalog(projection_revision=UNIFIED_REVISION).approved.specs
    assert combined[name] == new[name]
    spec = base[name]
    import json

    from test_clinical_daily_postgres import write

    write(
        ingest,
        "INSERT INTO sync_ops.source_interface(interface_name,procedure_name,"
        "argument_count,key_fields,publish_target) VALUES(%s,%s,%s,%s,%s)",
        (name, name, spec.argument_count, json.dumps(spec.key_fields), spec.publish_target),
    )
    ddl = (ROOT / "candidate_setup/anesthesia-method.sql").read_text(encoding="utf8")
    cols = ",".join(
        m.target + " " + ("timestamp" if m.target_type == "datetime" else m.target_type)
        for m in spec.publish.mappings
    )
    original = fixtures.build_records

    def build(columns, rows, keys):
        amended = []
        for row in rows:
            vals = list(row)
            # 让 B 是可入 Raw 的真实较新修订，确保删除回执反例仍走到目标归属检查。
            stamp = "2026-11-03 01:00:00" if vals[columns.index("name")] == "B" else "2026-11-01 01:00:00"
            for field in ("last_modified_datetime", "update_time"):
                vals[columns.index(field)] = stamp
            vals[columns.index("anesthesia_method")] = (
                "  合成原值 " + vals[columns.index("patient_id")] + " "
            )
            amended.append(tuple(vals))
        return original(columns, amended, keys)

    monkeypatch.setattr(fixtures, "build_records", build)
    with closing(psycopg2.connect(**cdm.connection_kwargs())) as c, c.cursor() as q:
        c.autocommit = True
        q.execute(
            f"CREATE TABLE cdm.anesthesia_record({cols},PRIMARY "
            "KEY(institute_id,patient_id,visit_id,document_id))"
        )
        extract(ingest, spec, count=1012)
        assert publish((settings, spec)).written == 1012
        q.execute(ddl)
        q.execute(ddl)
        q.execute(
            "DO $$ BEGIN IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='medqc_cdm_ro') "
            "THEN CREATE ROLE medqc_cdm_ro LOGIN; END IF; END $$;GRANT USAGE ON SCHEMA cdm "
            "TO medqc_cdm_ro;GRANT SELECT ON cdm.anesthesia_record TO medqc_cdm_ro"
        )
        q.execute(
            "CREATE TEMP TABLE old_rx AS SELECT to_jsonb(a)-'anesthesia_method' AS payload "
            "FROM cdm.anesthesia_record a;CREATE TEMP TABLE old_receipts AS SELECT * FROM "
            "sync_delivery.receipt"
        )
        activate_contract(
            PostgresIngestRepository(ingest),
            PostgresCdmRepository(cdm),
            new[name],
            "synthetic-v1",
            contract_identity(spec, "synthetic-v1"),
        )
        q.execute("UPDATE sync_delivery.receipt SET mapping_hash='invalid'")
        with pytest.raises(Exception, match="anesthesia_history_conflict"):
            publish((settings, new[name]))
        q.execute(
            "UPDATE sync_delivery.receipt SET mapping_hash=%s",
            (contract_identity(spec, "synthetic-v1"),),
        )
        q.execute("UPDATE cdm.anesthesia_record SET name='external' WHERE patient_id='P3'")
        with pytest.raises(Exception, match="anesthesia_history_conflict"):
            publish((settings, new[name]))
        q.execute("SELECT count(anesthesia_method) FROM cdm.anesthesia_record")
        assert q.fetchone() == (0,)
        q.execute("UPDATE cdm.anesthesia_record SET name='A' WHERE patient_id='P3'")
        q.execute("""INSERT INTO sync_delivery.receipt
            SELECT source_epoch,interface_name,'unselected',generation,mapping_hash,
                   activation,'unselected' FROM old_receipts LIMIT 1""")
        with pytest.raises(Exception, match="anesthesia_history_scope"):
            publish((settings, new[name]))
        q.execute("SELECT count(anesthesia_method) FROM cdm.anesthesia_record")
        assert q.fetchone() == (0,)
        q.execute("DELETE FROM sync_delivery.receipt WHERE source_key_hash='unselected'")
        start = perf_counter()
        stats = publish((settings, new[name]))
        print("bootstrap_seconds", perf_counter() - start)
        assert stats.written == stats.selected == 1012
        assert publish((settings, new[name])).selected == 0
        q.execute(
            "SELECT payload FROM old_rx EXCEPT ALL SELECT to_jsonb(a)-'anesthesia_method' "
            "FROM cdm.anesthesia_record a"
        )
        assert q.fetchall() == []
        q.execute("""SELECT count(*) FROM sync_delivery.receipt r JOIN old_receipts o
            USING(interface_name,source_epoch,generation,source_key_hash,target_key_hash)
            WHERE r.activation=o.activation+1 AND r.mapping_hash<>o.mapping_hash""")
        assert q.fetchone() == (1012,)
        kw = cdm.connection_kwargs()
        kw["user"] = "medqc_cdm_ro"
        with closing(psycopg2.connect(**kw)) as reader, reader.cursor() as rq:
            reader.set_session(readonly=True)
            rq.execute(
                "SELECT current_user,has_table_privilege('cdm.anesthesia_record','SELECT'),"
                "has_table_privilege('cdm.anesthesia_record','INSERT,UPDATE,DELETE,TRUNCATE')"
            )
            assert rq.fetchone() == ("medqc_cdm_ro", True, False)
            rq.execute(
                "SELECT count(*) FROM cdm.anesthesia_record WHERE anesthesia_method='  合成原值 "
                "'||patient_id||' '"
            )
            assert rq.fetchone() == (1012,)
        extract(ingest, new[name], day="2026-11-02", count=1013)
        assert publish((settings, new[name])).written == 1
        q.execute(
            "SELECT count(*) FROM cdm.anesthesia_record WHERE anesthesia_method='  合成原值 "
            "'||patient_id||' '"
        )
        assert q.fetchone() == (1013,)
        print("AN02 1012 historical rows + 1 new, originals and reader ACL verified")
        q.execute("DELETE FROM sync_delivery.receipt")
        extract(ingest, new[name], "B", day="2026-11-03", count=1)
        with pytest.raises(Exception, match="anesthesia_history_conflict"):
            publish((settings, new[name]))
        q.execute("SELECT count(*) FROM cdm.anesthesia_record WHERE name='B'")
        assert q.fetchone() == (0,)
