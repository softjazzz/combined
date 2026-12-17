from contextlib import closing
from time import perf_counter

import psycopg2
import pytest
from test_delivery_postgres import ROOT, databases, extract, publish, synthetic_pg  # noqa: F401
from test_phase1_postgres import prepare

from medqc_ingest.control.accepted import (
    BOTH_REVISION,
    DISCHARGE_TIME_REVISION,
    EXAM_REVISION,
    LAB_REVISION,
    UNIFIED_REVISION,
    AcceptedManualCatalog,
)
from medqc_ingest.delivery import activate_contract, contract_identity
from medqc_ingest.domain import IngestError
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository


def catalog(revision):
    return AcceptedManualCatalog(projection_revision=revision).approved.specs


def test_overlays():
    base = catalog(DISCHARGE_TIME_REVISION)
    for revision, changed in (
        (UNIFIED_REVISION, {"web.exam_item_report", "web.labtest_master", "web.anesthesia_record"}),
        (EXAM_REVISION, {"web.exam_item_report"}),
        (LAB_REVISION, {"web.labtest_master"}),
        (BOTH_REVISION, {"web.exam_item_report", "web.labtest_master"}),
    ):
        new = catalog(revision)
        assert len(new) == 40 and new.keys() == base.keys()
        assert {k for k in base if new[k] != base[k]} == changed
        for key in changed:
            assert new[key].publish.primary_key == base[key].publish.primary_key
            assert new[key].source_columns == base[key].source_columns
            assert new[key].key_fields == base[key].key_fields


@pytest.mark.parametrize("exam", [True, False])
def test_history(databases, monkeypatch, exam):  # noqa: F811
    import test_delivery_postgres as fixtures

    settings, _ = databases
    ingest, cdm, _ = settings
    table = "exam_item_report" if exam else "labtest_master"
    spec = prepare(settings, table)
    new = catalog(UNIFIED_REVISION)[spec.name]
    ddl = (
        ROOT / ("candidate_setup/sf03-exam.sql" if exam else "candidate_setup/sf03-lab.sql")
    ).read_text(encoding="utf8")
    original = fixtures.build_records
    ids = [
        f" A{i}" + (("^" if i % 2 else "+") + f"B{i}" if i < 19 else "") + " " for i in range(118)
    ]

    def build(columns, rows, keys):
        amended = []
        for i, row in enumerate(rows):
            vals = list(row)
            if exam:
                vals[columns.index("order_id")] = ids[i]
            else:
                vals[columns.index("sample_datetime")] = "2026-10-30 10:14:01"
                vals[columns.index("received_datetime")] = "2026-10-30 10:45:01"
            amended.append(tuple(vals))
        return original(columns, amended, keys)

    monkeypatch.setattr(fixtures, "build_records", build)
    field = "order_id" if exam else "sample_datetime"
    minus = "-'order_id'" if exam else "-'sample_datetime'-'received_datetime'"
    with closing(psycopg2.connect(**cdm.connection_kwargs())) as c, c.cursor() as q:
        c.autocommit = True
        extract(ingest, spec, count=117)
        assert publish((settings, spec)).written == 117
        q.execute(
            f"CREATE TEMP TABLE orig AS SELECT to_jsonb(t) p FROM cdm.{table} t;"
            "CREATE TEMP TABLE receipts AS SELECT * FROM sync_delivery.receipt"
        )
        q.execute(ddl)
        q.execute(ddl)
        activate_contract(
            PostgresIngestRepository(ingest),
            PostgresCdmRepository(cdm),
            new,
            "synthetic-v1",
            contract_identity(spec, "synthetic-v1"),
        )
        q.execute(f"UPDATE cdm.{table} SET name='external' WHERE patient_id='P3'")
        with pytest.raises(IngestError, match="field_history_conflict"):
            publish((settings, new))
        q.execute(f"UPDATE cdm.{table} SET name='A' WHERE patient_id='P3'")

        occupied = "existing" if exam else "2026-01-01 00:00:01"
        q.execute(f"UPDATE cdm.{table} SET {field}=%s WHERE patient_id='P2'", (occupied,))
        with pytest.raises(IngestError, match="field_history_conflict"):
            publish((settings, new))
        q.execute(f"UPDATE cdm.{table} SET {field}=NULL WHERE patient_id='P2'")

        def fault(stage):
            if stage == "before_cdm_commit":
                raise RuntimeError("rollback")

        with pytest.raises(RuntimeError, match="rollback"):
            publish((settings, new), fault=fault)
        q.execute(f"SELECT count({field}) FROM cdm.{table}")
        assert q.fetchone() == (0,)
        start = perf_counter()
        assert publish((settings, new)).written == 117
        print(table, "117 bootstrap_seconds", perf_counter() - start)
        assert publish((settings, new)).selected == 0
        q.execute(f"SELECT p FROM orig EXCEPT ALL SELECT to_jsonb(t){minus} FROM cdm.{table} t")
        assert q.fetchall() == []
        q.execute("""SELECT count(*) FROM sync_delivery.receipt r JOIN receipts o
            USING(interface_name,source_epoch,generation,source_key_hash,target_key_hash)
            WHERE r.activation=o.activation+1 AND r.mapping_hash<>o.mapping_hash""")
        assert q.fetchone() == (117,)
        q.execute(
            "DO $$ BEGIN IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='medqc_cdm_ro') "
            "THEN CREATE ROLE medqc_cdm_ro LOGIN; END IF; END $$;GRANT USAGE ON SCHEMA cdm "
            f"TO medqc_cdm_ro; GRANT SELECT ON cdm.{table} TO medqc_cdm_ro"
        )
        kw = dict(cdm.connection_kwargs(), user="medqc_cdm_ro")
        with closing(psycopg2.connect(**kw)) as reader, reader.cursor() as rq:
            reader.set_session(readonly=True)
            if exam:
                rq.execute("SELECT patient_id,order_id FROM cdm.exam_item_report")
                assert dict(rq.fetchall()) == {f"P{i}": v for i, v in enumerate(ids[:117])}
                # 仅模拟候选连接结构，不断言组合号语义或实际检查时间。
                rq.execute("""WITH orders AS (
                    SELECT 'synthetic' institute_id, 'P'||i patient_id,'V' visit_id,
                           'A'||i oid,'执行' status FROM generate_series(0,29) i
                    UNION ALL SELECT 'synthetic','P'||i,'V','B'||i,'执行'
                    FROM generate_series(0,18) i
                    UNION ALL SELECT 'synthetic','P0','other','A0','执行')
                    SELECT count(distinct r.patient_id),count(*) FROM cdm.exam_item_report r
                    CROSS JOIN LATERAL regexp_split_to_table(trim(r.order_id),'[+^]') k
                    JOIN orders o ON k=o.oid WHERE o.status='执行' AND
                    (r.institute_id,r.patient_id,r.visit_id)=(o.institute_id,o.patient_id,o.visit_id)""")
                assert rq.fetchone() == (30, 49)
            else:
                rq.execute("""SELECT count(*) FROM cdm.labtest_master
                    WHERE sample_datetime='2026-10-30 10:14:01'
                    AND received_datetime='2026-10-30 10:45:01'""")
                assert rq.fetchone() == (117,)

        extract(ingest, new, day="2026-11-02", count=118)
        assert publish((settings, new)).written == 1
        q.execute(f"SELECT count({field}) FROM cdm.{table}")
        assert q.fetchone() == (118,)


def test_preserve_existing_contracts():
    specs = catalog(BOTH_REVISION)
    required = {
        "pathology_exam_report": {"review_datetime", "reviewer", "pathology_exam_id"},
        "pathology_exam_master": {"clinical_history", "pathology_exam_id"},
        "labtest_master": {"test_id", "order_id", "report_datetime", "specimen"},
        "anesthesia_record": {"leave_operateroom_datetime", "anesthetist_sign_datetime"},
        "surgery_risk_assessment": {"application_id"},
        "inpat_nondrug_order": {"carried_datetime"},
    }
    for table, cols in required.items():
        mappings = specs["web." + table].publish.mappings
        assert cols <= {m.target for m in mappings if m.source == m.target}
    report = specs["web.labtest_item_report"].publish
    assert {m.target for m in report.mappings if m.source == "print_order_id"} == {"document_id"}
    assert {m.target for m in report.mappings if m.source == "report_datetime"} == {"report_time"}


def test_lab_precision():
    from datetime import datetime

    from test_phase1_postgres import row

    from medqc_ingest.domain import project_record

    spec = catalog(LAB_REVISION)["web.labtest_master"]
    data = row(spec, sample_datetime="2026-01-01 20:00:00+00:00")
    mapped = project_record(spec, data, datetime(2026, 1, 3))
    assert mapped["sample_datetime"] == datetime(2026, 1, 2, 4)
    assert mapped["received_datetime"] is None
    with pytest.raises(IngestError, match="lab_time_precision"):
        project_record(spec, dict(data, sample_datetime="2026-01-01"), datetime(2026, 1, 3))
