"""复用隔离库发布夹具，在已发布的合成查房行上验证预演。"""

from contextlib import closing
from datetime import date
from types import SimpleNamespace

import pytest
from test_delivery_postgres import (
    ROOT,
    _admission_fixture,
    _admission_raw,
    databases,  # noqa: F401
    publish,
    synthetic_pg,  # noqa: F401
)

from medqc_ingest import senior_time_preview as preview


@pytest.fixture
def sample(databases):  # noqa: F811
    import psycopg2

    settings, _ = databases
    spec = _admission_fixture(settings, "senior_course_record")
    for doc in ("synthetic||2", "synthetic||4", "synthetic||6", "synthetic||8", "synthetic||9"):
        body = "synthetic body\n查房医师签名：张甲" if doc.endswith("||2") else "synthetic body"
        batch = _admission_raw(settings[0], spec, doc, body, "2026-11-23")
        assert publish((settings, spec), source_date=date(2026, 11, 23), batch_ids=[batch]).written

    binding = SimpleNamespace(ingest=settings[0], cdm=settings[1], source=settings[2])
    with (
        closing(psycopg2.connect(**binding.source.connection_kwargs())) as conn,
        conn.cursor() as q,
    ):
        q.execute(
            "CREATE TABLE public.daily_course_record "
            "(institute_id text,patient_id text,visit_id text,document_id text)"
        )
        q.execute(
            "CREATE TABLE public.senior_course_record "
            "(institute_id text,patient_id text,visit_id text,document_id text, "
            "record_content text,record_time timestamptz,is_deleted text,record_status text,"
            "last_modified_time timestamptz)"
        )
        q.execute("INSERT INTO public.daily_course_record VALUES ('C','P','V','synthetic||4')")
        q.execute(
            "INSERT INTO public.senior_course_record VALUES "
            "('C','P','V','synthetic||2','synthetic body','2026-11-17 09:37:03Z'),"
            "('C','P','V','synthetic||6','other body','2026-11-19 01:28:47Z'),"
            "('C','P','V','synthetic||8','other body','2026-11-21 00:45:22Z'),"
            "('C','P','V','synthetic||9','other body','2026-11-23 00:10:41Z')"
        )
        conn.commit()

    return binding, spec


def test_published_snapshot_and_cross_type_control(sample):
    import psycopg2

    binding, _ = sample

    def run():
        return preview.preview(binding, ("synthetic", "P", "V"), ("C", "P", "V"))

    rows = run()
    assert rows == run()
    assert [r["proposed_record_time"] for r in rows] == [
        "2026-11-17T17:37:03+08:00",
        None,
        "2026-11-19T09:28:47+08:00",
        "2026-11-21T08:45:22+08:00",
        "2026-11-23T08:10:41+08:00",
    ]
    for row in rows:
        if row["document_id"] == "synthetic||4":
            assert (row["action"], row["reason"], row["proposed_record_time_source"]) == (
                "review",
                "cross_type_only",
                None,
            )
        else:
            assert (row["action"], row["reason"], row["proposed_record_time_source"]) == (
                "eligible",
                "unique_senior_document",
                "clinical_data.public.senior_course_record.record_time",
            )
            assert row["cache_submit_datetime"] != row["proposed_record_time"]
    assert all(r["receipt"]["operation"] for r in rows)
    with closing(psycopg2.connect(**binding.cdm.connection_kwargs())) as conn, conn.cursor() as q:
        q.execute(
            "UPDATE cdm.senior_course_record SET record_content='changed' "
            "WHERE document_id='synthetic||2'"
        )
        conn.commit()
    changed = run()[0]
    assert (changed["reason"], changed["proposed_record_time"]) == (
        "cache_standard_row_mismatch",
        None,
    )


def _sql(settings, statement, args=()):
    import psycopg2

    with closing(psycopg2.connect(**settings.connection_kwargs())) as conn, conn.cursor() as q:
        q.execute(statement, args)
        result = q.fetchall() if q.description else []
        conn.commit()
        return result


CASE = ("synthetic", "P", "V")
NATIVE = ("C", "P", "V")
VIEW = "sync_material.senior_directory_time_current"


@pytest.fixture
def installed(sample):
    binding, spec = sample
    if _sql(binding.cdm, "SHOW server_version_num")[0][0][:2] != "16":
        pytest.skip("正式迁移验收要求显式指定独占 PG16")
    migration = (ROOT / "candidate_setup/senior-directory-time-formal.sql").read_text(
        encoding="utf-8"
    )
    _sql(binding.cdm, migration)
    _sql(binding.cdm, migration)
    _sql(
        binding.source,
        "CREATE SCHEMA cache; CREATE TABLE cache.clinical_patient_visit_cache_data "
        "(institute_id text,patient_id text,visit_id text);"
        "INSERT INTO cache.clinical_patient_visit_cache_data VALUES ('C','P','V')",
    )
    return binding, spec


def test_formal_arrivals_corrections_invalidation_and_recovery(installed, monkeypatch):
    from medqc_ingest import senior_time_formal as formal
    from medqc_ingest.domain import IngestError

    binding, spec = installed

    def run(execute=True, native=NATIVE, **opts):
        return formal.reconcile_visit(
            binding, CASE, native, execute=execute, approval_ref="SYNTHETIC-ONLY", **opts
        )[1]

    def visible():
        return _sql(
            binding.cdm,
            f"SELECT document_id, (record_datetime AT TIME ZONE "
            f"'Asia/Shanghai')::date::text,record_time_source FROM {VIEW} ORDER BY document_id",
        )

    def standard():
        return _sql(
            binding.cdm,
            "SELECT document_id,record_content,submit_datetime "
            "FROM cdm.senior_course_record ORDER BY document_id",
        )

    baseline = standard()
    initial = run(False)
    assert initial["inserted"] == 4 and initial["fallback"] == 1 and visible() == []
    assert run(expect_evidence_sha256=initial["evidence_sha256"]) == initial
    assert visible() == [
        (f"synthetic||{n}", f"2026-11-{d}", preview.CLINICAL_CLOCK)
        for n, d in ((2, 17), (6, 19), (8, 21), (9, 23))
    ]
    # 模拟目标已提交、调用方未收到成功应答后普通重试。
    assert run()["unchanged"] == 5
    assert _sql(binding.cdm, "SELECT count(*) FROM sync_material.senior_directory_time_event") == [
        (4,)
    ]
    assert standard() == baseline
    before = run(False)
    _sql(
        binding.source,
        "UPDATE public.senior_course_record SET record_time='2026-11-17 02:00Z' "
        "WHERE document_id='synthetic||6'",
    )
    with pytest.raises(IngestError, match="senior_preview_changed"):
        run(expect_evidence_sha256=before["evidence_sha256"])
    assert run()["updated"] == 1
    assert sum(row[1] == "2026-11-17" for row in visible()) == 2

    # 同号跨类型、删除、多候选同时使旧值退出视图，标准原文仍完整。
    _sql(
        binding.source,
        "INSERT INTO public.daily_course_record VALUES ('C','P','V','synthetic||6');"
        "UPDATE public.senior_course_record SET is_deleted='1' WHERE document_id='synthetic||8';"
        "INSERT INTO public.senior_course_record SELECT * FROM public.senior_course_record "
        "WHERE document_id='synthetic||9'",
    )
    removed = run()
    assert removed["invalidated"] == 3
    assert removed["reasons"]["cross_type_collision"] == 1
    assert removed["reasons"]["multiple_senior_candidates"] == 1
    assert removed["reasons"]["clinical_lifecycle_review"] == 1
    assert standard() == baseline
    assert run(native=None)["invalidated"] == 1
    assert not visible()
    _sql(
        binding.source,
        "DELETE FROM public.daily_course_record WHERE document_id='synthetic||4';"
        "INSERT INTO public.senior_course_record VALUES "
        "('C','P','V','synthetic||4','late','2026-11-24 12:00Z')",
    )
    # 已写入但未提交的事件与映射一起回滚。
    original = formal._persist

    def fail_after_first(*args):
        original(*args)
        raise ConnectionError("simulated")

    with monkeypatch.context() as patch:
        patch.setattr(formal, "_persist", fail_after_first)
        with pytest.raises(ConnectionError):
            run()
    assert not visible()
    assert run()["inserted"] == 2
    assert standard() == baseline

    # Clinical 先到，Caché 未发布时不能创建映射；有有效发布回执后可追认。
    _sql(
        binding.source,
        "INSERT INTO public.senior_course_record VALUES "
        "('C','P','V','synthetic||X','first','2026-11-25 12:00Z')",
    )
    assert run()["unchanged"] == 5
    batch = _admission_raw(binding.ingest, spec, "synthetic||X", "late cache", "2026-11-25")
    assert publish(
        ([binding.ingest, binding.cdm, binding.source], spec),
        source_date=date(2026, 11, 25),
        batch_ids=[batch],
    ).written
    assert run()["inserted"] == 1


def test_formal_view_requires_current_standard_receipt_and_access(installed):
    import psycopg2

    from medqc_ingest import senior_time_formal as formal

    binding, _ = installed
    formal.reconcile_visit(binding, CASE, NATIVE, execute=True, approval_ref="AUDIT-001")
    count = f"SELECT count(*) FROM {VIEW}"
    assert _sql(binding.cdm, count) == [(4,)]
    # 新代际和目标合同切换后，旧映射即使还在表中也立即退出可读视图。
    for update, expected in [
        ("UPDATE sync_delivery.contract SET activation=activation+1", 0),
        ("UPDATE sync_delivery.contract SET bootstrap_required=true", 0),
        ("UPDATE sync_delivery.contract SET source_epoch=gen_random_uuid()", 0),
        ("UPDATE sync_delivery.receipt SET generation=generation+1", 0),
        ("DELETE FROM sync_delivery.operation_item", 0),
        (
            "UPDATE cdm.senior_course_record SET record_content='tampered' "
            "WHERE document_id='synthetic||2'",
            3,
        ),
        (
            "UPDATE cdm.senior_course_record SET submit_datetime=timestamp '1990-01-01' "
            "WHERE document_id='synthetic||2'",
            3,
        ),
        ("DELETE FROM cdm.senior_course_record WHERE document_id='synthetic||2'", 3),
    ]:
        with (
            closing(psycopg2.connect(**binding.cdm.connection_kwargs())) as conn,
            conn.cursor() as q,
        ):
            q.execute(update)
            q.execute(count)
            assert q.fetchone() == (expected,)
            conn.rollback()
    _sql(
        binding.cdm,
        "GRANT USAGE ON SCHEMA cdm,sync_material TO synthetic_worker;"
        f"GRANT SELECT ON {VIEW} TO synthetic_worker",
    )
    assert _sql(binding.cdm, "SET LOCAL ROLE synthetic_worker; " + count) == [(0,)]
    _sql(binding.cdm, "GRANT SELECT ON cdm.senior_course_record TO synthetic_worker")
    assert _sql(binding.cdm, "SET LOCAL ROLE synthetic_worker; " + count) == [(4,)]
    _sql(binding.cdm, "DELETE FROM cdm.senior_course_record WHERE document_id='synthetic||2'")
    rows, counts = formal.reconcile_visit(
        binding, CASE, NATIVE, execute=True, approval_ref="AUDIT-002"
    )
    assert counts["invalidated"] == 1
    assert any(r["reason"] == "standard_missing" and r["effect"] == "invalidated" for r in rows)


def test_formal_cli_without_scheduler_rechecks_binding_after_wait(
    installed, tmp_path, monkeypatch, capsys
):
    import hashlib
    import json
    import time
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    import psycopg2

    from medqc_ingest import senior_time_formal as formal
    from medqc_ingest.domain import advisory_lock_key

    binding, _ = installed
    # 独立 worker 仅可查询发布证据、写目录映射及追加变动事件。
    _sql(
        binding.cdm,
        "GRANT USAGE ON SCHEMA sync_material,sync_delivery,cdm TO synthetic_worker;"
        "GRANT SELECT ON ALL TABLES IN SCHEMA sync_delivery TO synthetic_worker;"
        "GRANT SELECT ON cdm.senior_course_record TO synthetic_worker;"
        "GRANT SELECT,INSERT,UPDATE,DELETE ON sync_material.senior_directory_time "
        "TO synthetic_worker; GRANT INSERT ON sync_material.senior_directory_time_event "
        "TO synthetic_worker",
    )
    worker = SimpleNamespace(
        cdm=replace(binding.cdm, user="synthetic_worker"),
        source=binding.source,
        ingest=binding.ingest,
        enabled=True,
    )
    runtime = SimpleNamespace(load_bindings=lambda: {"clinical_primary_pilot": worker})
    monkeypatch.setattr(formal.ControlRuntime, "load", lambda *args, **kwargs: runtime)
    csv_file = tmp_path / "bindings.csv"
    data = (
        ",".join((*preview.roster.CASE_FIELDS, *preview.roster.NATIVE_FIELDS))
        + "\nsynthetic,P,V,C,P,V\n"
    ).encode()
    csv_file.write_bytes(data)
    args = [
        "--worker-config",
        str(tmp_path / "worker.json"),
        "--case-bindings",
        str(csv_file),
        "--case-bindings-sha256",
        hashlib.sha256(data).hexdigest(),
        "--visit-id",
        "V",
        "--day",
        "2026-11-23",
    ]
    execute = ["--execute", "--approval-ref", "SYNTHETIC-CLI"]
    preview_file = tmp_path / "before.json"
    assert formal.main([*args, "--output", str(preview_file)]) == 0
    pinned = json.loads(preview_file.read_bytes())
    assert pinned["inserted"] == 4 and pinned["mode"] == "preview"
    assert (
        formal.main(
            [
                *args,
                *execute,
                "--expect-evidence-sha256",
                pinned["evidence_sha256"],
                "--output",
                str(tmp_path / "applied.json"),
            ]
        )
        == 0
    )
    assert formal.main([*args, *execute, "--output", str(preview_file)]) == 1
    assert json.loads(preview_file.read_bytes()) == pinned
    capsys.readouterr()
    # 让定向 CSV 任务明确等在发布锁上，再撤销索引。它取锁后必须重读并失效。
    with (
        closing(psycopg2.connect(**binding.cdm.connection_kwargs())) as blocker,
        blocker.cursor() as q,
    ):
        q.execute(
            "SELECT pg_advisory_xact_lock(%s)", (advisory_lock_key("target:" + preview.INTERFACE),)
        )
        with ThreadPoolExecutor(1) as pool:
            output = tmp_path / "after.json"
            job = pool.submit(formal.main, [*args, *execute, "--output", str(output)])
            try:
                deadline = time.monotonic() + 7
                while time.monotonic() < deadline:
                    q.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks "
                        "WHERE locktype='advisory' AND NOT granted)"
                    )
                    if q.fetchone()[0]:
                        break
                    time.sleep(0.05)
                else:
                    pytest.fail("定向任务没有等待目标发布锁")
                _sql(binding.source, "DELETE FROM cache.clinical_patient_visit_cache_data")
            finally:
                blocker.commit()
            assert job.result(timeout=15) == 0
    after = json.loads(output.read_bytes())
    assert after["invalidated"] == 4 and after["binding_missing"] == 1
    assert _sql(binding.cdm, f"SELECT count(*) FROM {VIEW}") == [(0,)]
    _sql(binding.source, "INSERT INTO cache.clinical_patient_visit_cache_data VALUES ('C','P','V')")
    _sql(
        binding.cdm,
        "CREATE TABLE sync_material.daily_dual_binding "
        "(institute_id text,patient_id text,visit_id text,native_institute_id text,"
        "native_patient_id text,native_visit_id text);"
        "GRANT SELECT ON sync_material.daily_dual_binding TO synthetic_worker;"
        "INSERT INTO sync_material.daily_dual_binding VALUES ('other','P','V','C','P','V')",
    )
    conflict = tmp_path / "conflict.json"
    assert formal.main([*args, *execute, "--output", str(conflict)]) == 0
    assert json.loads(conflict.read_bytes())["binding_conflicts"] == 1
    assert _sql(binding.cdm, f"SELECT count(*) FROM {VIEW}") == [(0,)]
