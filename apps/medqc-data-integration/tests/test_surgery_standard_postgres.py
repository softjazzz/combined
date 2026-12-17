"""PG16 底册真实发布路径和病历文书组装器，使用独立数据库及合成正文。"""

import json
import os
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_clinical_daily_postgres import read, write
from test_clinical_primary_postgres import cache
from test_clinical_primary_postgres import environment as baseline_environment  # noqa: F401
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401
from test_primary_metadata_postgres import environment, native  # noqa: F401
from test_record_lifecycle_postgres import contracts

from medqc_ingest import clinical_roster as roster
from medqc_ingest import surgery_standard as standard
from medqc_ingest.delivery import contract_identity
from medqc_ingest.domain import IngestError


def prepare_target(cdm):
    migration = (
        Path(__file__).resolve().parents[1] / "candidate_setup/clinical-standard-surgery.sql"
    ).read_text(encoding="utf8")
    write(cdm, migration)
    write(
        cdm,
        """
        GRANT USAGE ON SCHEMA cdm,sync_delivery,sync_material TO synthetic_worker;
        GRANT SELECT ON ALL TABLES IN SCHEMA sync_delivery,sync_material TO synthetic_worker;
        GRANT SELECT ON cdm.mr TO synthetic_worker;
        GRANT SELECT,INSERT,UPDATE,DELETE ON cdm.surgery_record TO synthetic_worker;
        GRANT INSERT,UPDATE ON sync_material.clinical_standard_surgery_owner,
          sync_material.clinical_standard_surgery_single_audit TO synthetic_worker
    """,
    )
    limited = replace(cdm, user="synthetic_worker")
    assert read(
        limited,
        "SELECT has_schema_privilege('sync_material','CREATE'),"
        "has_table_privilege('cdm.mr','UPDATE'),"
        "has_table_privilege('sync_delivery.contract','UPDATE')",
    ) == [(False, False, False)]
    return limited


def pin_standard_contract(scope):
    # 单类合成环境仅登记本夹具实际发布的合同，其余三类不伪造激活记录。
    def snapshot(roster_hash, day, binding, active):
        name = binding.contracts[standard.KIND].spec.name
        active[name] = read(
            binding.cdm,
            "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required "
            "FROM sync_delivery.contract WHERE interface_name=%s",
            (name,),
        )[0]
        return scope()

    return snapshot


def check_same_generation_enrichment(cdm, limited, args, body, monkeypatch, capsys):
    import psycopg2
    from psycopg2 import sql

    from medqc_ingest import surgery_standard_single as single

    name = "delivery_cdm_" + uuid4().hex[:12]
    # 独立合成目标复制本夹具已经审计的行，证据库仍是只读输入。
    admin = replace(cdm, database="postgres")
    with closing(psycopg2.connect(**admin.connection_kwargs())) as conn, conn.cursor() as q:
        conn.autocommit = True
        q.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(cdm.database)
            )
        )
    isolated = replace(cdm, database=name)
    isolated_worker = replace(limited, database=name)
    monkeypatch.setattr(roster, "_isolated_target", lambda _: isolated_worker)
    migration = (
        Path(__file__).resolve().parents[1]
        / "candidate_setup/clinical-surgery-record-datetime-isolated.sql"
    ).read_text(encoding="utf8")
    with pytest.raises(
        psycopg2.errors.RaiseException, match="standard_enrichment_isolated_database"
    ):
        write(admin, migration)
    write(isolated, migration)
    local_record_time = datetime(2026, 11, 13, 18, 42, 49)

    def snapshot(db):
        return read(
            db,
            "SELECT dept_name,surgery_name,surgeon,anesthesia_method,surgery_process,"
            "record_content,surgery_begin_time,surgery_end_time,record_datetime "
            "FROM cdm.surgery_record",
        )

    before = snapshot(isolated)
    evidence = read(cdm, "SELECT to_jsonb(s) FROM cdm.surgery_record s")
    receipt = read(cdm, "SELECT to_jsonb(r) FROM sync_delivery.receipt r")
    previous_stamp = read(isolated, f"SELECT row_stamp FROM {standard.OWNER}")[0][0]
    cmd = ["surgery-standard", *args, "--enrich-existing", "--isolated-cdm", "synthetic.json"]
    assert roster.main([*cmd[:-2], "--execute"]) == 1
    with monkeypatch.context() as verify_scope:
        verify_scope.setattr(roster, "_isolated_target", lambda _: limited)
        assert roster.main([*cmd, "--execute"]) == 1
    assert snapshot(isolated) == before
    assert roster.main(cmd) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["state"] == "would_enrich"
    assert snapshot(isolated) == before

    # 审计更新失败时，字段补齐和归属指纹都要回滚。
    write(
        isolated,
        sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_enrichment CHECK (row_stamp = {})").format(
            sql.Identifier(*single.AUDIT.split(".")), sql.Literal(previous_stamp)
        ),
    )
    assert roster.main([*cmd, "--execute"]) == 1
    assert json.loads(capsys.readouterr().err.splitlines()[-1])["sqlstate"] == "23514"
    assert snapshot(isolated) == before
    assert read(isolated, f"SELECT row_stamp FROM {standard.OWNER}") == [(previous_stamp,)]
    assert read(isolated, f"SELECT row_stamp FROM {single.AUDIT}") == [(previous_stamp,)]
    write(isolated, f"ALTER TABLE {single.AUDIT} DROP CONSTRAINT reject_enrichment")
    assert roster.main([*cmd, "--execute"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["state"] == "enriched"
    assert snapshot(isolated) == [
        ("合成科室", "合成项目", "合成术者", "合成麻醉", *before[0][4:-1], local_record_time)
    ]
    assert snapshot(isolated)[0][4] == body
    stamp = read(
        isolated, f"SET LOCAL TIME ZONE 'UTC'; SELECT {standard.STAMP} FROM cdm.surgery_record s"
    )[0][0]
    assert stamp != previous_stamp
    assert read(isolated, f"SELECT generation,row_stamp FROM {standard.OWNER}") == [(861733, stamp)]
    assert read(
        isolated,
        f"SELECT generation,activation,row_stamp,insert_ref,rollback_ref FROM {single.AUDIT}",
    ) == [(861733, 3, stamp, "test-approve", None)]
    assert roster.main([*cmd, "--execute"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["state"] == "unchanged"
    assert read(isolated, f"SELECT generation,row_stamp FROM {standard.OWNER}") == [(861733, stamp)]
    assert read(cdm, "SELECT to_jsonb(s) FROM cdm.surgery_record s") == evidence
    assert read(cdm, "SELECT to_jsonb(r) FROM sync_delivery.receipt r") == receipt
    check_record_time_in_business_view(isolated_worker, monkeypatch)
    write(isolated, "UPDATE cdm.surgery_record SET dept_name='第三方修改'")
    assert roster.main([*cmd, "--execute"]) == 1
    assert snapshot(isolated)[0][0] == "第三方修改"


def check_record_time_in_business_view(settings, monkeypatch):
    import psycopg2
    from app.services.bundles import assembly, emr_view
    from sqlalchemy import create_engine

    engine = create_engine(
        "postgresql+psycopg2://", creator=lambda: psycopg2.connect(**settings.connection_kwargs())
    )
    try:
        with monkeypatch.context() as business:
            business.delenv("QC_PRIMARY_FOUR_MATERIAL_ENABLED", raising=False)
            business.delenv("QC_DAILY_MATERIAL_ENABLED", raising=False)
            business.setattr(assembly.clinical_connection, "configured", lambda: True)
            business.setattr(assembly.clinical_connection, "get_engine", lambda: engine)
            business.setattr(assembly, "_default_source_schema", lambda: "cdm")
            rows = assembly._select_records(
                schema="cdm",
                table="surgery_record",
                institute_id="机构号",
                patient_id="00001",
                visit_id="9000001",
            )
        assert len(rows) == 1 and rows[0]["document_id"] == "9000002||1"
        entry = assembly._inventory_entry(table_name="surgery_record", row=rows[0])
        view_args = {"raw_doc": entry, "index": 0, "execution_domain": "surgery"}
        directory = emr_view._normalize_source_document_summary(**view_args)
        document = emr_view._normalize_source_document(**view_args)
        for item in (directory, document):
            assert item["record_time"] == "2026-11-13 18:42:49"
            assert item["record_time_source"] == "source_record_time"
        assert "记录时间: 2026-11-13 18:42:49" in document["content"]
    finally:
        engine.dispose()


def check_production_enrichment(cdm, binding, args, body, monkeypatch, capsys):
    from psycopg2 import sql

    from medqc_ingest import surgery_standard_single as single

    # 正式入口的端点校验仅在夹具中换成本机隔离 PG，DDL 使用隔离对象所有者。
    def synthetic_endpoint(settings, role):
        assert settings == {"cdm": binding.cdm, "ingest": binding.ingest}[role]

    def has_column(table, name):
        return read(
            cdm,
            "SELECT EXISTS (SELECT 1 FROM pg_attribute "
            "WHERE attrelid=to_regclass(%s) AND attname=%s AND attnum>0 AND NOT attisdropped)",
            (table, name),
        ) == [(True,)]

    original = read(cdm, "SELECT to_jsonb(s) FROM cdm.surgery_record s")
    old_stamp = read(cdm, f"SELECT row_stamp FROM {standard.OWNER}")[0][0]
    other = ("机构号", "00002", "9999999", "其他文书")
    write(
        cdm,
        "INSERT INTO cdm.surgery_record "
        "(institute_id,patient_id,visit_id,document_id,surgery_process) "
        "VALUES (%s,%s,%s,%s,'已有其他来源正文')",
        other,
    )
    other_before = read(
        cdm, f"SELECT to_jsonb(s) FROM cdm.surgery_record s WHERE {standard.WHERE_KEY}", other
    )
    write(
        cdm,
        f"INSERT INTO {standard.OWNER} VALUES "
        "(%s,%s,%s,%s,(SELECT epoch FROM sync_delivery.identity),'other-native',9,'other-stamp')",
        other,
    )
    cmd = [
        "surgery-standard",
        *args,
        "--execute",
        "--production-action",
        "enrich",
        "--approval-ref",
        "test-enrich",
    ]
    previous = binding.cdm
    binding.cdm = cdm
    try:
        with monkeypatch.context() as production:
            production.setattr(single, "_endpoint", synthetic_endpoint)
            assert roster.main([*cmd[:-1], "test-approve"]) == 1
            assert "standard_enrichment_approval" in capsys.readouterr().err
            assert roster.main(cmd) == 1
            assert "standard_enrichment_other_active_fingerprints" in capsys.readouterr().err
            assert not has_column("cdm.surgery_record", "record_datetime")
            assert read(
                cdm, f"SELECT row_stamp FROM {standard.OWNER} WHERE {standard.WHERE_KEY}", other
            ) == [("other-stamp",)]
            write(cdm, f"DELETE FROM {standard.OWNER} WHERE {standard.WHERE_KEY}", other)
            write(
                cdm,
                f"INSERT INTO {single.AUDIT} "
                "(case_doc_hash,source_key_hash,source_epoch,generation,activation,"
                "body_sha256,row_stamp,insert_ref) VALUES ('other-case','other-native',"
                "(SELECT epoch FROM sync_delivery.identity),9,3,'other-body','other-stamp','old')",
            )
            assert roster.main(cmd) == 1
            assert "standard_enrichment_other_active_fingerprints" in capsys.readouterr().err
            assert not has_column("cdm.surgery_record", "record_datetime")
            write(cdm, f"DELETE FROM {single.AUDIT} WHERE case_doc_hash='other-case'")

            # 模拟审计落库失败，验证列结构、正文和归属状态一起回滚。
            write(
                cdm,
                sql.SQL(
                    "ALTER TABLE {} ADD CONSTRAINT reject_enrichment CHECK (row_stamp = {})"
                ).format(sql.Identifier(*single.AUDIT.split(".")), sql.Literal(old_stamp)),
            )
            assert roster.main(cmd) == 1
            assert json.loads(capsys.readouterr().err.splitlines()[-1])["sqlstate"] == "23514"
            assert not has_column("cdm.surgery_record", "record_datetime")
            assert not has_column(single.AUDIT, "enrich_ref")
            assert (
                read(cdm, "SELECT to_jsonb(s) FROM cdm.surgery_record s WHERE visit_id='9000001'")
                == original
            )
            assert read(cdm, f"SELECT row_stamp FROM {standard.OWNER}") == [(old_stamp,)]
            write(cdm, f"ALTER TABLE {single.AUDIT} DROP CONSTRAINT reject_enrichment")

            # 模拟现场已预建两列。同步角色继续使用原有 DML 权限，不拥有这些表。
            write(
                cdm,
                "ALTER TABLE cdm.surgery_record ADD COLUMN record_datetime timestamp; "
                f"ALTER TABLE {single.AUDIT} ADD COLUMN enrich_ref text",
            )
            binding.cdm = previous
            assert read(
                binding.cdm,
                "SELECT pg_has_role(relowner, 'USAGE') FROM pg_class "
                "WHERE oid IN ('cdm.surgery_record'::regclass, to_regclass(%s))",
                (single.AUDIT,),
            ) == [(False,), (False,)]
            assert roster.main(cmd) == 0
            assert json.loads(capsys.readouterr().out.splitlines()[-1])["state"] == "enriched"
            assert read(
                cdm,
                "SELECT dept_name,surgery_name,surgeon,anesthesia_method,"
                "record_datetime,surgery_process FROM cdm.surgery_record WHERE visit_id='9000001'",
            ) == [
                (
                    "合成科室",
                    "合成项目",
                    "合成术者",
                    "合成麻醉",
                    datetime(2026, 11, 13, 18, 42, 49),
                    body,
                ),
            ]
            assert (
                read(
                    cdm,
                    f"SELECT to_jsonb(s)-'record_datetime' FROM cdm.surgery_record s "
                    f"WHERE {standard.WHERE_KEY}",
                    other,
                )
                == other_before
            )
            stamp = read(
                cdm,
                f"SET LOCAL TIME ZONE 'UTC'; SELECT {standard.STAMP} "
                "FROM cdm.surgery_record s WHERE visit_id='9000001'",
            )[0][0]
            assert read(cdm, f"SELECT generation,row_stamp FROM {standard.OWNER}") == [
                (861733, stamp)
            ]
            assert read(
                cdm,
                f"SELECT generation,activation,row_stamp,insert_ref,enrich_ref FROM {single.AUDIT}",
            ) == [(861733, 3, stamp, "test-approve", "test-enrich")]
            assert roster.main(cmd) == 0
            assert json.loads(capsys.readouterr().out.splitlines()[-1])["state"] == "unchanged"
            assert read(cdm, f"SELECT row_stamp,enrich_ref FROM {single.AUDIT}") == [
                (stamp, "test-enrich")
            ]
    finally:
        binding.cdm = previous
    write(cdm, f"DELETE FROM cdm.surgery_record WHERE {standard.WHERE_KEY}", other)


@pytest.mark.parametrize(
    "has_record_datetime,single",
    [(False, False), (True, False), (False, True)],
    ids=["onsite-schema", "with-time", "controlled-single"],
)
def test_surgery_standard_roster_cli(
    environment,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
    has_record_datetime,
    single,
):
    ingest, cdm, source = environment
    limited = prepare_target(cdm)
    if not has_record_datetime:
        write(cdm, "ALTER TABLE cdm.surgery_record DROP COLUMN record_datetime")
    if single:
        write(
            cdm,
            "ALTER TABLE cdm.surgery_record "
            "ADD COLUMN IF NOT EXISTS dept_name varchar(100),"
            "ADD COLUMN IF NOT EXISTS surgery_name text,"
            "ADD COLUMN IF NOT EXISTS surgeon varchar(100),"
            "ADD COLUMN IF NOT EXISTS anesthesia_method varchar(100)",
        )
    binding = SimpleNamespace(
        ingest=ingest, cdm=cdm, source=source, contracts=contracts(), validate=lambda: None
    )
    # 本用例验证合同已批准的同键删除，未知删除在 revision_family 中单独覆盖。
    surgery = binding.contracts[standard.KIND]
    binding.contracts[standard.KIND] = replace(
        surgery, lifecycle_approvals=(*surgery.lifecycle_approvals,
            ("is_deleted", '"1"', "HOLD", "SYNTHETIC_APPROVED_DELETION")),
    )
    monkeypatch.setattr(roster, "load_binding", lambda _: binding)
    monkeypatch.setattr(roster, "_isolated_target", lambda path: limited)
    monkeypatch.setattr(standard, "_manifest", pin_standard_contract(lambda: fingerprint))
    monkeypatch.setattr(roster, "_manifest", lambda *args: fingerprint)
    business = Path(__file__).resolve().parents[2] / "medqc-web" / "backend"
    monkeypatch.syspath_prepend(os.environ.get("MEDQC_TEST_BUSINESS_BACKEND", str(business)))
    from app.services.document_assembly.assembler import assemble_document

    day = date(2026, 11, 20)
    case = ("机构号", "00001", "9000001")
    face = ("NATIVE", *case[1:])
    write(cdm, "INSERT INTO cdm.mr(institute_id,patient_id,visit_id) VALUES(%s,%s,%s)", case)
    native(environment, standard.KIND)
    body = "测" * 492 + "\n终"
    doc = "9000002||1"
    write(
        source,
        "UPDATE surgery_record SET document_id=%s,visit_id=%s,surgery_process=%s,"
        "dept_name='合成科室',surgery_name='合成项目',surgeon='合成术者',"
        "anesthesia_method='合成麻醉'",
        (doc, case[-1], body),
    )
    if single:
        write(
            source,
            "UPDATE surgery_record SET record_time=%s,submit_time=NULL",
            ("2026-11-13T10:42:49Z",),
        )
    seq = read(ingest, "SELECT pg_get_serial_sequence('sync_delivery.revision','generation')")[0][0]
    write(ingest, "SELECT setval(%s::regclass,861732)", (seq,))
    spec = binding.contracts[standard.KIND].spec
    epoch = read(ingest, "SELECT epoch FROM sync_delivery.identity")[0][0]
    write(
        cdm,
        "INSERT INTO sync_delivery.contract"
        "(interface_name,source_epoch,mapping_hash,activation) "
        "VALUES(%s,%s,%s,3)",
        (spec.name, epoch, contract_identity(spec, spec.evidence_version)),
    )
    roster_csv = tmp_path / "roster.csv"
    cases_csv = tmp_path / "cases.csv"
    roster_csv.write_text(",".join(roster.CASE_FIELDS) + "\n" + ",".join(case), encoding="utf8")
    cases_csv.write_text(
        ",".join((*roster.CASE_FIELDS, *roster.NATIVE_FIELDS)) + "\n" + ",".join((*case, *face)),
        encoding="utf8",
    )
    config = tmp_path / "bindings.json"
    config.write_text('{"profiles":{"clinical_primary_pilot":{}}}')
    args = [
        "--roster",
        str(roster_csv),
        "--case-bindings",
        str(cases_csv),
        "--bindings",
        str(config),
        "--day",
        day.isoformat(),
    ]
    execute = ["--execute", "--isolated-cdm", str(tmp_path / "isolated.json")]

    def capture(folder):
        folder.mkdir()
        with closing(roster.open_run(folder / "run.sqlite3")) as db:
            roster._pin_run(db, fingerprint, (face,), initialize=True)
            roster.run_units(db, "capture", retry=False, worker=roster.capture_worker(binding, day))

    def query():
        return read(
            cdm,
            "SELECT institute_id,patient_id,visit_id,document_id,surgery_process,record_content "
            "FROM cdm.surgery_record ORDER BY document_id",
        )

    fingerprint = "a" * 64
    first = tmp_path / "first"
    capture(first)
    a = [*args, "--state-dir", str(first)]
    assert roster.main(["publish", *a, "--execute"]) == 0
    assert query() == []
    activation = read(
        cdm,
        "SELECT activation FROM sync_delivery.contract "
        "WHERE interface_name='clinical.public.surgery_record'",
    )[0][0]
    assert activation == 3
    check = [
        "--visit",
        case[-1],
        "--expect-document",
        doc,
        "--expect-generation",
        "861733",
        "--expect-activation",
        str(activation),
    ]
    assert roster.main(["surgery-standard", *a, *check]) == 0
    expected = json.loads(capsys.readouterr().out.splitlines()[-1])["expected"]
    assert expected["target_has_record_datetime"] is has_record_datetime
    assert query() == []
    operation_count = read(cdm, "SELECT count(*) FROM sync_delivery.operation")
    if single:
        from hashlib import sha256

        from medqc_ingest import surgery_standard_single as prod

        args_single = ["surgery-standard", *a, *check, "--execute"]
        insert = [*args_single, "--production-action", "insert", "--approval-ref", "test-approve"]
        undo = [*args_single, "--production-action", "rollback", "--approval-ref", "test-undo"]
        assert roster.main([*args_single, "--production-action", "insert"]) == 1
        assert roster.main(insert) == 1  # 真实范围锁拦截测试三键
        std_key = standard.digest([*case, doc])
        monkeypatch.setattr(prod, "BUSINESS_KEY_SHA", std_key)
        assert roster.main(insert) == 1  # 正式入口拒绝合成端点

        def test_endpoint(settings, role):
            assert settings == {"cdm": limited, "ingest": ingest}[role]

        binding.cdm = limited
        monkeypatch.setattr(prod, "_endpoint", test_endpoint)
        monkeypatch.setattr(prod, "_manifest", lambda *args: fingerprint)
        assert roster.main(insert) == 1  # 合成正文不等于现场摘要
        assert query() == []
        monkeypatch.setattr(prod, "BODY_SHA", sha256(body.encode()).hexdigest())
        assert roster.main(insert) == 0
        assert json.loads(capsys.readouterr().out.splitlines()[-1])["state"] == "inserted"
        assert query() == [(*case, doc, body, "短")]
        assert roster.main(insert) == 0
        assert json.loads(capsys.readouterr().out.splitlines()[-1])["state"] == "unchanged"
        assert read(cdm, f"SELECT case_doc_hash,insert_ref,rollback_ref FROM {prod.AUDIT}") == [
            (std_key, "test-approve", None)
        ]
        check_same_generation_enrichment(cdm, limited, [*a, *check], body, monkeypatch, capsys)
        check_production_enrichment(cdm, binding, [*a, *check], body, monkeypatch, capsys)
        write(cdm, "UPDATE cdm.surgery_record SET record_content='外部改动'")
        assert roster.main(undo) == 1
        assert query()[0][-1] == "外部改动"
        write(cdm, "UPDATE cdm.surgery_record SET record_content='短'")
        # 让合成删除版本经过正常投递门控，写入 ingest 当前修订并保持 HOLD。
        write(source, "UPDATE surgery_record SET is_deleted='1'")
        fingerprint = "b" * 64
        held = tmp_path / "held"
        binding.cdm = cdm
        capture(held)
        assert roster.main(["publish", *args, "--state-dir", str(held), "--execute"]) == 0
        binding.cdm = limited
        fingerprint = "a" * 64
        assert roster.main(insert) == 1
        assert "standard_single_lifecycle" in capsys.readouterr().err
        assert roster.main(undo) == 0
        assert roster.main(undo) == 0 and query() == []
        assert read(cdm, f"SELECT rollback_ref FROM {prod.AUDIT}") == [("test-undo",)]
        assert read(cdm, "SELECT count(*) FROM sync_delivery.operation") == operation_count
        return
    assert roster.main(["surgery-standard", *a, *execute, *check]) == 0
    assert query() == [(*case, doc, body, "短")]
    assert read(cdm, "SELECT submit_datetime FROM cdm.surgery_record") == [
        (datetime(2026, 1, 1, 13, 6, 7),)
    ]
    if has_record_datetime:
        assert read(cdm, "SELECT record_datetime FROM cdm.surgery_record") == [
            (datetime(2026, 1, 1, 12, 5, 6, 123456),)
        ]
    assert (
        body
        in assemble_document(
            "surgery_record",
            dict(zip((*roster.KEYS, "surgery_process", "record_content"), query()[0], strict=True)),
        ).assembled_text
    )
    assert roster.main(["surgery-standard", *a, *execute, *check]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["counts"]["unchanged"] == 1
    assert read(cdm, "SELECT count(*) FROM sync_delivery.operation") == operation_count
    # 成功的新代际替换同一行；重放旧账本不覆盖已经核实的新版本。
    next_body = "改" + body[1:]
    write(source, "UPDATE surgery_record SET surgery_process=%s", (next_body,))
    fingerprint = "c" * 64
    newer = tmp_path / "updated"
    capture(newer)
    assert roster.main(["publish", *args, "--state-dir", str(newer), *execute]) == 0
    assert query() == [(*case, doc, next_body, "短")]
    fingerprint = "a" * 64
    assert roster.main(["surgery-standard", *a, *execute]) == 1
    assert query() == [(*case, doc, next_body, "短")]
    # 相同底册下源端产生新版，发布前逐条 HOLD，已有正式投影和旧回执仍然存在。
    write(source, "UPDATE surgery_record SET is_deleted='1',surgery_process='合成删除版本'")
    fingerprint = "b" * 64
    second = tmp_path / "second"
    capture(second)
    b = [*args, "--state-dir", str(second)]
    assert roster.main(["publish", *b, *execute]) == 0
    assert query() == []
    assert read(
        cdm, "SELECT length(surgery_process) FROM sync_material.clinical_surgery_record_current"
    ) == [(494,)]
    fingerprint = "a" * 64
    assert roster.main(["surgery-standard", *a, *execute]) == 0
    assert query() == []
    # 第三方使用同一标准四键后，即使本入口有历史登记也不能清理该行。
    write(
        cdm,
        "INSERT INTO cdm.surgery_record"
        "(institute_id,patient_id,visit_id,document_id,surgery_process) "
        "VALUES(%s,%s,%s,%s,'独立来源')",
        (*case, doc),
    )
    assert roster.main(["surgery-standard", *a, *execute]) == 1
    assert query()[0][4] == "独立来源"
    unsafe = replace(cdm, port=5432, database="medqc_sync_cdm")
    with pytest.raises(IngestError, match="frozen_isolated_target"):
        standard.reconcile_case(binding, unsafe, case, face, {})
    write(cdm, "ALTER TABLE cdm.surgery_record DROP COLUMN surgery_process")
    assert roster.main(["surgery-standard", *a, *check]) == 1
    assert "standard_required_columns_missing" in capsys.readouterr().err


def test_batch_repairs_same_version_resumes_and_isolates_failed_cases(
    environment,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
):
    ingest, cdm, source = environment
    limited = prepare_target(cdm)
    binding = SimpleNamespace(
        ingest=ingest, cdm=cdm, source=source, contracts=contracts(), validate=lambda: None
    )
    kind = standard.KIND
    c = binding.contracts[kind]
    epoch = read(ingest, "SELECT epoch FROM sync_delivery.identity")[0][0]
    for candidate in binding.contracts.values():
        spec = candidate.spec
        write(
            cdm,
            "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash,"
            "activation) VALUES(%s,%s,%s,3)",
            (spec.name, epoch, contract_identity(spec, spec.evidence_version)),
        )
    base = native(environment, kind)
    write(source, "UPDATE public.surgery_record SET document_id='D1||1' WHERE document_id='D1'")
    case_a = ("机构号", "00001", "0002")
    case_b = ("机构号", "00001", "0003")
    case_zero = ("机构号", "00002", "0004")
    cases = [case_a, case_b, case_zero]
    for extra in (
        {"document_id": "D2", "visit_id": "0003", "surgery_process": "第二台合成手术"},
        {"document_id": "H1", "is_deleted": "1"},
    ):
        row = {**base, **extra}
        write(
            source,
            "INSERT INTO public.surgery_record VALUES(" + ",".join(["%s"] * len(c.columns)) + ")",
            tuple(row[name] for name in c.columns),
        )
    insert_mr = "INSERT INTO cdm.mr(institute_id,patient_id,visit_id) VALUES(%s,%s,%s)"
    for case in (case_a, case_zero):
        write(cdm, insert_mr, case)
    roster_path = tmp_path / "roster.csv"
    bindings_path = tmp_path / "cases.csv"
    roster_path.write_text("\n".join(",".join(x) for x in [roster.CASE_FIELDS, *cases]), "utf8")
    bindings_path.write_text(
        "\n".join(
            ",".join(x)
            for x in [
                (*roster.CASE_FIELDS, *roster.NATIVE_FIELDS),
                *((*case, "NATIVE", *case[1:]) for case in cases),
            ]
        ),
        "utf8",
    )
    config = tmp_path / "binding.json"
    config.write_text('{"profiles":{"clinical_primary_pilot":{}}}')
    monkeypatch.setattr(roster, "load_binding", lambda _: binding)
    monkeypatch.setattr(roster, "_isolated_target", lambda _: limited)
    for label in ("initial", "same-version"):
        binding.plan_hash = standard.digest(label)
        folder = tmp_path / label
        folder.mkdir()
        args = [
            "--roster",
            str(roster_path),
            "--case-bindings",
            str(bindings_path),
            "--bindings",
            str(config),
            "--day",
            "2026-11-20",
            "--state-dir",
            str(folder),
        ]
        assert roster.main(["capture", *args]) == 0
        assert roster.main(["publish", *args, "--execute"]) == 0
    ops = read(cdm, "SELECT count(*) FROM sync_delivery.operation")
    standard_args = ["surgery-standard", *args]
    execute = [*standard_args, "--execute", "--isolated-cdm", "synthetic.json"]

    def last():
        return json.loads(capsys.readouterr().out.splitlines()[-1])

    assert roster.main([*standard_args, "--execute"]) == 1
    assert roster.main(standard_args) == 1
    preview = last()
    assert preview["visit_states"] == {"succeeded": 2, "failed": 1}
    assert preview["not_verified"] == 1 and preview["frozen_members"] == 3
    assert preview["errors"] == {"standard_business_case_missing": 1}
    assert read(cdm, "SELECT count(*) FROM cdm.surgery_record") == [(0,)]
    write(cdm, insert_mr, case_b)
    real = standard.reconcile_case
    attempts = []

    def trace(binding, target, case, *args, **kwargs):
        attempts.append(case)
        return real(binding, target, case, *args, **kwargs)

    monkeypatch.setattr(standard, "reconcile_case", trace)
    assert roster.main([*standard_args, "--retry"]) == 0 and attempts == [case_b]
    preview = last()
    assert preview["dispositions"] == {"usable": 2, "held": 1}
    assert preview["actions"] == {"would_insert": 2, "absent": 1}
    assert preview["original_delivery"] == {"same_version": 2, "held": 1}
    assert preview["not_verified"] == 0
    collect = standard.primary_store._collect
    with monkeypatch.context() as patch:

        def missing_receipt(iq, cq, namespace, kind, native_case, contract, *, exact_key):
            if native_case[2] == case_a[2]:
                return []
            return collect(iq, cq, namespace, kind, native_case, contract, exact_key=exact_key)

        patch.setattr(standard.primary_store, "_collect", missing_receipt)
        assert roster.main(standard_args) == 1
        partial = last()
        assert partial["visit_states"] == {"succeeded": 2, "review": 1}
        assert partial["dispositions"] == {"usable": 1, "unconfirmed": 1, "held": 1}

    def crash_after_commit(binding, target, case, *args, **kwargs):
        result = real(binding, target, case, *args, **kwargs)
        if case == case_a:
            raise KeyboardInterrupt
        return result

    with monkeypatch.context() as patch:
        patch.setattr(standard, "reconcile_case", crash_after_commit)
        with pytest.raises(KeyboardInterrupt):
            roster.main(execute)
    assert read(cdm, "SELECT document_id FROM cdm.surgery_record WHERE visit_id='0002'") == [
        ("D1||1",)
    ]
    attempts.clear()
    roster.main([*execute, "--retry"])
    assert attempts == [case_a]
    resumed = last()
    assert resumed["actions"]["unchanged"] == 1
    if resumed["visit_states"].get("pending"):
        assert roster.main(execute) == 0
        last()
    assert read(cdm, "SELECT document_id FROM cdm.surgery_record ORDER BY document_id") == [
        ("D1||1",),
        ("D2",),
    ]
    assert roster.main(execute) == 0
    assert last()["actions"] == {"unchanged": 2, "absent": 1}
    # 人工/外来源同文异号留待核，不覆盖、不借用其单号，也不把它认作本入口行。
    write(cdm, "DELETE FROM cdm.surgery_record WHERE document_id='D2'")
    write(
        cdm,
        "INSERT INTO cdm.surgery_record(institute_id,patient_id,visit_id,document_id,"
        "surgery_process) VALUES(%s,%s,%s,'other','第二台合成手术')",
        case_b,
    )
    assert roster.main(execute) == 1
    reviewed = last()
    assert reviewed["dispositions"] == {"usable": 1, "held": 1, "possible_duplicate": 1}
    assert read(cdm, "SELECT document_id FROM cdm.surgery_record ORDER BY document_id") == [
        ("D1||1",),
        ("other",),
    ]
    assert read(cdm, "SELECT count(*) FROM sync_delivery.operation") == ops

    def new_capture(label):
        binding.plan_hash = standard.digest(label)
        path = tmp_path / label
        path.mkdir()
        next_args = [*args[:-1], str(path)]
        assert roster.main(["capture", *next_args]) == 0
        assert roster.main(["publish", *next_args, "--execute"]) == 0
        return [
            "surgery-standard",
            *next_args,
            "--visit",
            case_a[2],
            "--execute",
            "--isolated-cdm",
            "synthetic.json",
        ]

    write(source, "DELETE FROM public.surgery_record WHERE document_id='D1||1'")
    absent = new_capture("missing-from-next-capture")
    assert roster.main(absent) == 1
    assert last()["counts"]["previous_owner_unconfirmed_presence"] == 1
    assert read(cdm, "SELECT document_id FROM cdm.surgery_record WHERE visit_id='0002'") == [
        ("D1||1",)
    ]
    held = {**base, "document_id": "D1||2", "is_deleted": "1"}
    write(
        source,
        "INSERT INTO public.surgery_record VALUES(" + ",".join(["%s"] * len(c.columns)) + ")",
        tuple(held[name] for name in c.columns),
    )
    held_args = new_capture("explicit-later-hold")
    # 只剩异号 HOLD，不能证明原文书失效。
    write(
        ingest,
        "DELETE FROM cache_raw.source_record WHERE interface_name=%s "
        "AND payload->>'document_id'='D1||1'",
        (c.spec.name,),
    )
    for _ in range(2):
        assert roster.main(held_args) == 1
        assert last()["counts"]["previous_owner_unconfirmed_presence"] == 1
        assert read(cdm, "SELECT document_id FROM cdm.surgery_record WHERE visit_id='0002'") == [
            ("D1||1",)
        ]


def test_formal_pending_batch_reuses_frozen_versions(
    environment,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
):
    import psycopg2
    from psycopg2 import sql

    from medqc_ingest import surgery_standard_pending as pending_batch
    from medqc_ingest import surgery_standard_single as single

    ingest, cdm, source = environment
    limited = prepare_target(cdm)
    write(
        cdm,
        "ALTER TABLE cdm.surgery_record ADD COLUMN IF NOT EXISTS dept_name varchar(100),"
        "ADD COLUMN IF NOT EXISTS surgery_name text,ADD COLUMN IF NOT EXISTS surgeon varchar(100),"
        "ADD COLUMN IF NOT EXISTS anesthesia_method varchar(100),"
        "ALTER COLUMN dept_name TYPE varchar(100),ALTER COLUMN surgeon TYPE varchar(100),"
        "ALTER COLUMN anesthesia_method TYPE varchar(100)",
    )
    binding = SimpleNamespace(
        ingest=ingest,
        cdm=cdm,
        source=source,
        contracts=contracts(),
        validate=lambda: None,
        plan_hash=standard.digest("formal-batch"),
    )
    epoch = read(ingest, "SELECT epoch FROM sync_delivery.identity")[0][0]
    for contract in binding.contracts.values():
        spec = contract.spec
        write(
            cdm,
            "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash,"
            "activation) VALUES(%s,%s,%s,3)",
            (spec.name, epoch, contract_identity(spec, spec.evidence_version)),
        )
    base = native(environment, standard.KIND)
    case = ("机构号", "00001", "0002")
    for extra in (
        {"document_id": "D2", "surgery_process": "第二份合成手术经过"},
        {"document_id": "HELD", "is_deleted": "1"},
    ):
        row = {**base, **extra}
        write(
            source,
            "INSERT INTO public.surgery_record VALUES(" + ",".join(["%s"] * len(row)) + ")",
            tuple(row[n] for n in binding.contracts[standard.KIND].columns),
        )
    write(
        source,
        "UPDATE public.surgery_record SET dept_name='科室',surgery_name='术式',"
        "surgeon='术者',anesthesia_method='麻醉',record_time='2026-11-13T10:42:49Z'",
    )
    write(cdm, "INSERT INTO cdm.mr(institute_id,patient_id,visit_id) VALUES(%s,%s,%s)", case)
    roster_csv = tmp_path / "roster.csv"
    roster_csv.write_text(",".join(roster.CASE_FIELDS) + "\n" + ",".join(case), "utf8")
    bindings_csv = tmp_path / "cases.csv"
    bindings_csv.write_text(
        ",".join((*roster.CASE_FIELDS, *roster.NATIVE_FIELDS))
        + "\n"
        + ",".join((*case, "NATIVE", *case[1:])),
        "utf8",
    )
    config = tmp_path / "bindings.json"
    config.write_text('{"profiles":{"clinical_primary_pilot":{}}}')
    monkeypatch.setattr(roster, "load_binding", lambda _: binding)
    args = [
        "--roster",
        str(roster_csv),
        "--case-bindings",
        str(bindings_csv),
        "--bindings",
        str(config),
        "--day",
        "2026-11-20",
        "--state-dir",
        str(tmp_path),
    ]
    assert roster.main(["capture", *args]) == 0
    assert roster.main(["publish", *args, "--execute"]) == 0
    assert roster.main(["surgery-standard", *args]) == 0
    baseline = tmp_path / json.loads(capsys.readouterr().out.splitlines()[-1])["ledger"]
    pending = tmp_path / "pending.json"
    pending.write_text(json.dumps([(*case, "D1"), (*case, "D2")]), "utf8")
    cmd = [
        "surgery-standard-pending",
        *args,
        "--baseline-ledger",
        str(baseline),
        "--pending",
        str(pending),
        "--pending-sha256",
        sha256(pending.read_bytes()).hexdigest(),
    ]
    # 正式分支在隔离 PG 上仅替换端点门禁，写入使用非所有者 DML 身份。
    binding.cdm = limited
    monkeypatch.setattr(single, "_endpoint", standard.require_isolated_target)
    monkeypatch.setattr(pending_batch, "PENDING_COUNT", 2)
    monkeypatch.setattr(pending_batch, "VISIT_COUNT", 1)
    monkeypatch.setattr(pending_batch, "FROZEN_COUNT", 3)
    execute = [*cmd, "--execute", "--approval-ref", "formal-batch-test"]
    assert roster.main(execute) == 1
    assert "standard_pending_preview_required" in capsys.readouterr().err
    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps([(*case, "D1"), (*case, "HELD")]), "utf8")
    assert (
        roster.main(
            [
                *cmd[:-4],
                "--pending",
                str(invalid),
                "--pending-sha256",
                sha256(invalid.read_bytes()).hexdigest(),
            ]
        )
        == 1
    )
    assert "standard_pending_unapproved_member" in capsys.readouterr().err
    assert roster.main(cmd) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["actions"] == {"would_insert": 2}
    assert read(cdm, "SELECT count(*) FROM cdm.surgery_record") == [(0,)]

    admin = replace(cdm, database="postgres")
    isolated = replace(limited, database="delivery_cdm_" + uuid4().hex[:12])
    with closing(psycopg2.connect(**admin.connection_kwargs())) as conn, conn.cursor() as q:
        conn.autocommit = True
        q.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(isolated.database), sql.Identifier(cdm.database)
            )
        )
    monkeypatch.setattr(roster, "_isolated_target", lambda _: isolated)
    assert roster.main([*cmd, "--execute", "--isolated-cdm", "synthetic.json"]) == 0
    assert read(isolated, "SELECT count(*) FROM cdm.surgery_record") == [(2,)]
    assert read(cdm, "SELECT count(*) FROM cdm.surgery_record") == [(0,)]
    capsys.readouterr()
    doc_hash = standard.digest([*case, "D2"])
    write(
        cdm,
        sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_one CHECK (case_doc_hash <> {})").format(
            sql.Identifier(*single.AUDIT.split(".")), sql.Literal(doc_hash)
        ),
    )
    assert roster.main(execute) == 1
    first = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert first["actions"] == {"inserted": 1} and first["errors"] == {"standard_sqlstate_23514": 1}
    assert read(cdm, "SELECT document_id FROM cdm.surgery_record") == [("D1",)]
    assert read(cdm, f"SELECT document_id FROM {standard.OWNER}") == [("D1",)]
    write(cdm, f"ALTER TABLE {single.AUDIT} DROP CONSTRAINT reject_one")
    attempts = []
    process = pending_batch._process

    def trace(binding, destination, contract, member, approval):
        attempts.append(member[0][-1])
        return process(binding, destination, contract, member, approval)

    monkeypatch.setattr(pending_batch, "_process", trace)
    assert roster.main([*execute, "--retry"]) == 0 and attempts == ["D2"]
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["actions"] == {"inserted": 2}
    assert read(
        cdm,
        "SELECT document_id,dept_name,surgery_name,surgeon,anesthesia_method,record_datetime "
        "FROM cdm.surgery_record ORDER BY document_id",
    ) == [
        (doc, "科室", "术式", "术者", "麻醉", datetime(2026, 11, 13, 18, 42, 49))
        for doc in ("D1", "D2")
    ]
    assert read(cdm, f"SELECT insert_ref FROM {single.AUDIT}") == [("formal-batch-test",)] * 2
    assert roster.main(execute) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["actions"] == {"unchanged": 2}
    # 发布证据随后推进时，原白名单成员只会待核；批量入口不会替换或撤回旧行。
    binding.cdm = cdm
    write(
        source,
        "UPDATE public.surgery_record SET surgery_process='合成更新版' WHERE document_id='D2'",
    )
    next_run = tmp_path / "updated"
    next_run.mkdir()
    next_args = [*args[:-1], str(next_run)]
    assert roster.main(["capture", *next_args]) == 0
    assert roster.main(["publish", *next_args, "--execute"]) == 0
    binding.cdm = limited
    assert roster.main(execute) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["actions"] == {
        "unchanged": 1,
        "unconfirmed": 1,
    }
    assert read(cdm, "SELECT surgery_process FROM cdm.surgery_record WHERE document_id='D2'") == [
        ("第二份合成手术经过",)
    ]


@pytest.fixture
def standard_revision_run(environment, tmp_path, monkeypatch, capsys, request):  # noqa: F811
    ingest, cdm, source = environment
    target = prepare_target(cdm)
    case = ("SYNTHETIC_CDM", "00001", "0002")
    binding = SimpleNamespace(
        ingest=ingest, cdm=cdm, source=source, contracts=contracts(), validate=lambda: None
    )
    kind = standard.KIND
    if getattr(request, "param", True):
        contract = binding.contracts[kind]
        binding.contracts[kind] = replace(
            contract,
            lifecycle_approvals=(
                *contract.lifecycle_approvals,
                ("is_deleted", '"1"', "HOLD", "SYNTHETIC_APPROVED_DELETION"),
            ),
        )
    epoch = read(ingest, "SELECT epoch FROM sync_delivery.identity")[0][0]
    for contract in binding.contracts.values():
        spec = contract.spec
        write(
            cdm,
            "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash,"
            "activation) VALUES (%s,%s,%s,3)",
            (spec.name, epoch, contract_identity(spec, spec.evidence_version)),
        )

    source_row = native(environment, kind)
    write(source, "UPDATE public.surgery_record SET document_id='SYN||1' WHERE document_id='D1'")
    write(cdm, "INSERT INTO cdm.mr(institute_id,patient_id,visit_id) VALUES (%s,%s,%s)", case)

    roster_csv = tmp_path / "roster.csv"
    cases_csv = tmp_path / "cases.csv"
    config = tmp_path / "bindings.json"
    roster_csv.write_text(",".join(roster.CASE_FIELDS) + "\n" + ",".join(case), encoding="utf8")
    cases_csv.write_text(
        ",".join((*roster.CASE_FIELDS, *roster.NATIVE_FIELDS))
        + "\n"
        + ",".join((*case, "NATIVE", *case[1:])),
        encoding="utf8",
    )
    config.write_text('{"profiles":{"clinical_primary_pilot":{}}}', encoding="utf8")
    monkeypatch.setattr(roster, "load_binding", lambda _: binding)
    monkeypatch.setattr(roster, "_isolated_target", lambda _: target)
    base = [
        "--roster",
        str(roster_csv),
        "--case-bindings",
        str(cases_csv),
        "--bindings",
        str(config),
        "--day",
        "2026-11-20",
    ]

    def capture_and_publish(label):
        binding.plan_hash = standard.digest(label)
        folder = tmp_path / label
        folder.mkdir()
        args = [*base, "--state-dir", str(folder)]
        assert roster.main(["capture", *args]) == 0
        assert roster.main(["publish", *args, "--execute"]) == 0
        capsys.readouterr()
        return ["surgery-standard", *args, "--execute", "--isolated-cdm", "synthetic.json"]

    def reconcile(args):
        result = roster.main(args)
        streams = capsys.readouterr()
        return result, json.loads((streams.out or streams.err).splitlines()[-1])

    def rows():
        return read(
            cdm, "SELECT document_id,surgery_process FROM cdm.surgery_record ORDER BY document_id"
        )

    def owners():
        return read(
            cdm,
            f"SELECT document_id,generation,row_stamp FROM {standard.OWNER} ORDER BY document_id",
        )

    initial_args = capture_and_publish("initial")
    assert reconcile(initial_args)[0] == 0
    assert rows() == [("SYN||1", source_row["surgery_process"])]

    def publish_revision(old_flag, old_status, new_flag, new_status):
        write(
            source,
            "UPDATE public.surgery_record SET is_deleted=%s,record_status=%s "
            "WHERE document_id='SYN||1'",
            (old_flag, old_status),
        )
        replacement = {
            **source_row,
            "document_id": "SYN||2",
            "is_deleted": new_flag,
            "record_status": new_status,
            "surgery_process": "新版合成手术经过",
        }
        columns = binding.contracts[kind].columns
        write(
            source,
            "INSERT INTO public.surgery_record VALUES(" + ",".join(["%s"] * len(columns)) + ")",
            tuple(replacement[column] for column in columns),
        )
        return capture_and_publish("revised")

    def generation(doc):
        return read(
            ingest,
            "SELECT v.generation FROM sync_delivery.current_revision v "
            "JOIN cache_raw.source_record p USING(interface_name,source_key_hash) "
            "WHERE p.interface_name='clinical.public.surgery_record' "
            "AND p.payload->>'document_id'=%s",
            (doc,),
        )[0][0]

    return SimpleNamespace(
        ingest=ingest,
        cdm=cdm,
        source=source,
        binding=binding,
        initial_args=initial_args,
        capture_and_publish=capture_and_publish,
        publish_revision=publish_revision,
        reconcile=reconcile,
        rows=rows,
        owners=owners,
        generation=generation,
    )


@pytest.mark.parametrize(
    ("standard_revision_run", "old_flag", "old_status", "new_flag", "new_status", "dispositions"),
    [
        pytest.param(
            True,
            "1",
            None,
            "0",
            None,
            {"held": 1, "ambiguous_revision": 1},
            id="approved-old-deletion",
        ),
        pytest.param(
            True,
            "1",
            "待核",
            "0",
            None,
            {"held": 1, "ambiguous_revision": 1},
            id="old-hold-with-pending-status",
        ),
        pytest.param(
            False,
            "1",
            None,
            "0",
            None,
            {"held": 1, "ambiguous_revision": 1},
            id="old-hold-with-unconfirmed-deletion",
        ),
        pytest.param(True, "0", None, "0", None, {"ambiguous_revision": 2}, id="both-usable"),
        pytest.param(
            True, "0", None, "1", None, {"held": 1, "ambiguous_revision": 1}, id="new-approved-hold"
        ),
        pytest.param(
            True,
            "0",
            None,
            "0",
            "待核",
            {"held": 1, "ambiguous_revision": 1},
            id="new-unconfirmed-hold",
        ),
    ],
    indirect=["standard_revision_run"],
)
def test_standard_surgery_revision_family(
    standard_revision_run, old_flag, old_status, new_flag, new_status, dispositions
):
    run = standard_revision_run
    original_rows, original_owners = run.rows(), run.owners()
    args = run.publish_revision(old_flag, old_status, new_flag, new_status)
    # 删除只撤回对应的完整键。其他成员必须独立判定，不因兄弟删除而晋升。
    keep = old_flag == "0" or old_status is not None or not any(
        x[1] == '"1"' for x in run.binding.contracts[standard.KIND].lifecycle_approvals
    )
    for attempt in (args[:-3], args, args):
        code, report = run.reconcile(attempt)
        assert code == 1 and report["dispositions"] == dispositions
        assert not {"inserted", "updated", "would_insert"}.intersection(report["actions"])
        if keep:
            assert report["actions"] == {"retained": 1, "absent": 1}
            assert (run.rows(), run.owners()) == (original_rows, original_owners)
        elif attempt != args:
            assert report["actions"] == {"would_withdraw": 1, "absent": 1}
            assert (run.rows(), run.owners()) == (original_rows, original_owners)
        else:
            assert run.rows() == []
            assert run.owners() == [("SYN||1", run.generation("SYN||1"), None)]
    stamped = run.owners()
    run.binding.plan_hash = standard.digest("initial")
    replay_code, replay = run.reconcile(run.initial_args)
    assert replay_code == int(keep)
    assert not {"inserted", "updated", "withdrawn"}.intersection(replay["actions"])
    assert run.rows() == (original_rows if keep else []) and run.owners() == stamped


@pytest.mark.parametrize("blocker", ["edited", "missing", "unowned", "single"])
def test_standard_revision_requires_retiring_the_existing_row(standard_revision_run, blocker):
    run = standard_revision_run
    args = run.publish_revision("1", None, "0", None)
    if blocker == "edited":
        write(run.cdm, "UPDATE cdm.surgery_record SET surgery_process='外部修改'")
    if blocker in {"missing", "unowned"}:
        write(run.source, "DELETE FROM public.surgery_record WHERE document_id='SYN||1'")
        if blocker == "missing":
            write(
                run.ingest,
                "DELETE FROM cache_raw.source_record "
                "WHERE interface_name='clinical.public.surgery_record' "
                "AND payload->>'document_id'='SYN||1'",
            )
        else:
            write(run.cdm, f"DELETE FROM {standard.OWNER} WHERE document_id='SYN||1'")
        args = run.capture_and_publish("only-new")
    expect = []
    if blocker == "single":
        expect = [
            "--visit",
            "0002",
            "--expect-document",
            "SYN||2",
            "--expect-generation",
            str(run.generation("SYN||2")),
            "--expect-activation",
            "3",
        ]
    before_rows, before_owners = run.rows(), run.owners()
    for invocation in ([*args[:-3], *expect], [*args, *expect], [*args, *expect]):
        code, report = run.reconcile(invocation)
        assert code == 1
        if blocker == "single":
            assert report["error"] == "standard_expected_document"
            assert (run.rows(), run.owners()) == (before_rows, before_owners)
            continue
        if blocker == "unowned":
            assert report["counts"]["ambiguous_revision"] == 1
        else:
            assert report["counts"].get("conflict", 0) >= 1
        assert not {"inserted", "would_insert", "withdrawn"}.intersection(report["counts"])
        assert run.rows() == before_rows and run.owners() == before_owners


def test_standard_revision_checks_both_evidence_and_isolated_target(
    standard_revision_run, monkeypatch
):
    import psycopg2
    from psycopg2 import sql

    run = standard_revision_run
    assert run.cdm.host == "127.0.0.1" and run.cdm.port == 62996
    args = run.publish_revision("1", None, "0", None)
    isolated = replace(run.cdm, database="delivery_cdm_fedcba987654")
    admin = replace(run.cdm, database="postgres")
    with closing(psycopg2.connect(**admin.connection_kwargs())) as connection:
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(isolated.database), sql.Identifier(run.cdm.database)
                )
            )
    monkeypatch.setattr(
        roster, "_isolated_target", lambda _: replace(isolated, user="synthetic_worker")
    )
    query = "SELECT document_id,surgery_process FROM cdm.surgery_record ORDER BY document_id"
    original = run.rows()
    write(run.cdm, "UPDATE cdm.surgery_record SET surgery_process='正式证据侧指纹冲突'")
    code, blocked = run.reconcile(args)
    assert code == 1 and blocked["dispositions"] == {"held": 1, "ambiguous_revision": 1}
    assert blocked["actions"]["conflict"] == 1
    assert read(isolated, query) == original

    write(run.cdm, "UPDATE cdm.surgery_record SET surgery_process=%s", (original[0][1],))
    evidence_before = run.rows(), run.owners()
    code, accepted = run.reconcile(args)
    assert code == 1 and accepted["actions"] == {"withdrawn": 1, "absent": 1}
    assert read(isolated, query) == []
    assert (run.rows(), run.owners()) == evidence_before
    repeat_code, repeat = run.reconcile(args)
    assert repeat_code == 1
    assert repeat["actions"] == {"absent": 2}
    assert (run.rows(), run.owners()) == evidence_before


def test_qc_reader_takes_both_sources_from_standard_table(environment, monkeypatch):  # noqa: F811
    import psycopg2
    from sqlalchemy import create_engine

    ingest, cdm, _ = environment
    business = Path(__file__).resolve().parents[2] / "medqc-web" / "backend"
    deployed_code = os.environ.get("MEDQC_TEST_BUSINESS_BACKEND")
    monkeypatch.syspath_prepend(deployed_code or str(business))
    from app.services.bundles import assembly

    if deployed_code:
        assert Path(assembly.__file__).resolve().is_relative_to(Path(deployed_code).resolve())
    monkeypatch.delenv("QC_PRIMARY_FOUR_MATERIAL_ENABLED", raising=False)
    monkeypatch.delenv("QC_DAILY_MATERIAL_ENABLED", raising=False)
    case = ("机构号", "00001", "0002")
    kind = standard.KIND
    limited = prepare_target(cdm)
    cache(environment, kind, doc="CACHE1", body="一份合成手术经过", institute_id=case[0])
    write(
        cdm,
        """CREATE ROLE synthetic_qc_material_reader LOGIN;
        ALTER ROLE synthetic_qc_material_reader SET default_transaction_read_only=on;
        GRANT USAGE ON SCHEMA cdm TO synthetic_qc_material_reader;
        GRANT SELECT ON cdm.surgery_record TO synthetic_qc_material_reader""",
    )
    reader = replace(cdm, user="synthetic_qc_material_reader")
    assert read(
        reader,
        "SELECT current_setting('transaction_read_only'),"
        "has_table_privilege('cdm.surgery_record','INSERT')",
    ) == [("on", False)]
    engine = create_engine(
        "postgresql+psycopg2://", creator=lambda: psycopg2.connect(**reader.connection_kwargs())
    )
    monkeypatch.setattr(assembly.clinical_connection, "configured", lambda: True)
    monkeypatch.setattr(assembly.clinical_connection, "get_engine", lambda: engine)
    monkeypatch.setattr(assembly, "_default_source_schema", lambda: "cdm")
    coordinates = dict(zip(roster.CASE_FIELDS, case, strict=True))

    def current():
        return assembly._select_records(schema="cdm", table=kind, limit=20, **coordinates)

    try:
        before = current()
        assert [(r["document_id"], r["surgery_process"]) for r in before] == [
            ("CACHE1", "一份合成手术经过")
        ]
        epoch = read(ingest, "SELECT epoch::text FROM sync_delivery.identity")[0][0]
        keys = (*case, "CLINICAL1||1")
        with standard.locked_snapshot(limited, "cdm", [], readonly=False) as q:
            assert (
                standard._sync_row(
                    q,
                    keys,
                    epoch,
                    standard.digest(["合成原生键"]),
                    7,
                    {"surgery_process": "另一份合成手术经过", "record_content": "摘要"},
                )
                == "inserted"
            )
        after = current()
        assert {(r["document_id"], r["surgery_process"]) for r in after} == {
            ("CACHE1", "一份合成手术经过"),
            ("CLINICAL1||1", "另一份合成手术经过"),
        }
        if deployed_code:
            from app.services import automatic_material_scope, case_material_snapshot

            assert (
                automatic_material_scope.describe_source(after[0], after)["status"] == "available"
            )
            monkeypatch.setattr(assembly.clinical_connection, "source_binding", lambda: "synthetic")
            snapshot = {
                "schema": "cdm",
                "identity": list(case),
                "binding": "synthetic",
                "tables": {kind: before},
                "columns": {kind: tuple(before[0])},
            }
            with case_material_snapshot.activate(snapshot):
                assert current() == before
    finally:
        engine.dispose()


def test_interrupted_retry_does_not_count_previous_attempt(tmp_path):
    from medqc_ingest.surgery_standard_batch import _summary

    with closing(roster.open_run(tmp_path / "checkpoint.sqlite3")) as db:
        db.execute(
            "INSERT INTO units VALUES('standard:1','sample','{}','running',?)",
            (json.dumps({"reason": "standard_busy"}),),
        )
        result = _summary(db, "standard:1", 1, "isolated", "checkpoint.sqlite3")
    assert result["not_verified"] == 1 and result["dispositions"] == {}
    assert result["visit_states"] == {"running": 1}


def test_prefix_alone_preserves_current_owner(standard_revision_run):
    run = standard_revision_run
    before = run.rows(), run.owners()
    write(
        run.source,
        "INSERT INTO public.surgery_record SELECT (jsonb_populate_record("
        "NULL::public.surgery_record,to_jsonb(s)||%s::jsonb)).* FROM public.surgery_record s "
        "WHERE document_id='SYN||1'",
        (json.dumps({"document_id": "SYN||2",
                     "surgery_begin_time":"2026-01-05T01:02:03+00:00",
                     "surgery_end_time":"2026-01-05T02:03:04+00:00",
                     "surgery_process": "另一份合成手术经过"}),),
    )
    args = run.capture_and_publish("another")
    assert run.generation("SYN||1") == before[1][0][1]
    for attempt in (args[:-3], args, args):
        code, result = run.reconcile(attempt)
        assert code == 1 and result["dispositions"] == {"ambiguous_revision": 2}
        assert (run.rows(), run.owners()) == before
        assert result["actions"] == {"retained": 1, "absent": 1}

    serial = [*args, "--isolated-surgery-serial"]
    code, result = run.reconcile(serial)
    assert code == 0 and result["actions"] == {"unchanged": 1, "inserted": 1}
    assert run.rows()[0] == before[0][0] and len(run.rows()) == 2
    assert run.owners()[0] == before[1][0]
    assert run.reconcile(serial)[1]["actions"] == {"unchanged": 2}


def test_serial_exact_duplicate(standard_revision_run):
    run = standard_revision_run
    before = run.rows(), run.owners()
    write(
        run.source,
        "INSERT INTO public.surgery_record SELECT (jsonb_populate_record("
        "NULL::public.surgery_record,to_jsonb(s)||%s::jsonb)).* FROM public.surgery_record s "
        "WHERE document_id='SYN||1'",
        (json.dumps({"document_id": "SYN||02"}),),
    )
    args = run.capture_and_publish("same-body")
    code, result = run.reconcile([*args, "--isolated-surgery-serial"])
    assert code == 1 and result["dispositions"] == {"possible_duplicate": 2}
    assert (run.rows(), run.owners()) == before


@pytest.mark.parametrize("standard_revision_run,flag,status,removed",
    [(True,"1",None,True),(False,"1",None,False),(True,"0","作废",False)],
    indirect=["standard_revision_run"])
def test_serial_lifecycle(standard_revision_run,flag,status,removed):
    run=standard_revision_run
    before=run.rows()
    write(run.source, "UPDATE public.surgery_record SET is_deleted=%s,record_status=%s "
          "WHERE document_id='SYN||1'",(flag,status))
    args=run.capture_and_publish("held-serial")
    for _ in range(2):
        run.reconcile([*args, "--isolated-surgery-serial"])
        assert run.rows()==([] if removed else before)
    if removed:
        assert run.owners()[0][2] is None
        write(run.source,"UPDATE public.surgery_record SET is_deleted='0', surgery_process='late' "
              "WHERE document_id='SYN||1'")
        latest=run.capture_and_publish("stale-serial")
        run.reconcile([*latest, "--isolated-surgery-serial"])
        assert run.rows()==[] and run.owners()[0][2] is None
