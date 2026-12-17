"""一次性PG16：真实只读源适配器→原抽取/版本发布→保存读回→新选择合同。"""

from contextlib import closing
from datetime import datetime, time, timedelta
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from test_clinical_daily_postgres import FixedSource, read, write
from test_clinical_primary import KINDS, contract, policy
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401

from medqc_ingest.clinical_daily import ClinicalScope, publish_clinical
from medqc_ingest.config import source_zone
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import IngestError, RunMode
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService

DAY = datetime(2026, 1, 29).date()


def store():
    from medqc_ingest import primary_store

    return primary_store


@pytest.fixture
def environment(databases):  # noqa: F811
    settings, _ = databases
    ingest, cdm, source = settings
    for role, cfg in (("ingest", ingest), ("cdm", cdm)):
        first = store().apply_schema(cfg, role, ROOT)
        assert first["status"] == "APPLIED"
        assert store().apply_schema(cfg, role, ROOT)["status"] == "ALREADY_APPLIED_VERIFIED"
    assert read(cdm, "SELECT current_setting('server_version_num')::int/10000") == [(16,)]
    for kind in KINDS:
        c = contract(kind)
        write(
            source,
            "CREATE TABLE public."
            + kind
            + " ("
            + ",".join('"' + n + '" text' for n in c.columns)
            + ")",
        )
        spec = store().cache_spec(kind)
        # 仅一次性测试库登记固定适配器；候选迁移不会登记/启用这些Caché接口。
        write(
            ingest,
            (
                "INSERT INTO sync_ops.source_interface "
                "(interface_name,procedure_name,argument_count,key_fields,publish_target,is_enabled,evidence_version)"
                " VALUES(%s,%s,1,%s::jsonb,%s,false,%s) ON CONFLICT DO NOTHING"
            ),
            (
                spec.name,
                spec.name,
                '["institute_id","patient_id","visit_id","document_id"]',
                spec.publish_target,
                spec.evidence_version,
            ),
        )
        with closing(psycopg2.connect(**cdm.connection_kwargs())) as conn, conn.cursor() as q:
            types = {
                "text": "text",
                "date": "date",
                "datetime": "timestamp",
                "timestamptz": "timestamptz",
            }
            fields = [
                sql.SQL("{} {}").format(sql.Identifier(m.target), sql.SQL(types[m.target_type]))
                for m in spec.publish.mappings
            ]
            q.execute(
                sql.SQL("CREATE TABLE cdm.{} ({},PRIMARY KEY ({}))").format(
                    sql.Identifier(spec.publish.table),
                    sql.SQL(",").join(fields),
                    sql.SQL(",").join(map(sql.Identifier, spec.publish.primary_key)),
                )
            )
            conn.commit()
    store().set_policy(cdm, policy())
    return settings


def native(settings, kind, doc="D1", body="clinical合成正文", **changes):
    c = contract(kind)
    values = dict.fromkeys(c.columns)
    values.update(
        institute_id="NATIVE",
        patient_id="00001",
        visit_id="0002",
        document_id=doc,
        record_content=body,
        surgery_process=body,
        record_time="2026-01-01 10:00:00",
        extra_original="中文\nNULL与空串分别保存",
    )
    values.update(changes)
    write(
        settings[2],
        "INSERT INTO public." + kind + " VALUES(" + ",".join(["%s"] * len(c.columns)) + ")",
        tuple(values[n] for n in c.columns),
    )


def extract(settings, kind, execution_id=None):
    c = contract(kind)
    source = settings[2]
    scope = ClinicalScope(
        (("NATIVE", "00001", "0002"),),
        DAY,
        c.digest,
        "SYNTHETIC_APPROVAL",
        True,
        source_identity=(source.host, source.port, source.database),
    )
    result = store().extract(
        settings[2], settings[0], settings[1], c, scope, execution_id=execution_id
    )
    return result, scope


def publish(settings, kind, result, scope, operation_id=None, **kw):
    return publish_clinical(
        settings[0],
        settings[1],
        contract(kind),
        scope,
        result.batch_id,
        operation_id or str(uuid4()),
        **kw,
    )


def cache(settings, kind, doc="D1", body="cache合成正文", **changes):
    spec = store().cache_spec(kind)
    values = dict.fromkeys(spec.source_columns)
    values.update(
        institute_id="NATIVE",
        patient_id="00001",
        visit_id="0002",
        document_id=doc,
        record_content=body,
        surgery_process=body,
        document_status="SYNTHETIC_VALID",
        record_datetime="2026-01-01 10:00:00",
    )
    values.update(changes)
    start = datetime.combine(DAY, time.min, source_zone("Asia/Shanghai"))
    result = ExtractService(
        lambda: FixedSource([values]), PostgresIngestRepository(settings[0]), 1
    ).run(spec, DAY.isoformat(), RunMode.REPLAY, start, start + timedelta(days=1))
    VersionedPublishService(
        PostgresIngestRepository(settings[0]),
        PostgresCdmRepository(settings[1]),
        revision="SYNTHETIC_CACHE",
    ).run(spec, source_date=DAY, batch_ids=[result.batch_id], operation_id=str(uuid4()))


def poll(settings):
    return store().poll(settings[0], settings[1], policy(), {k: contract(k) for k in KINDS})


def capture(settings):
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as conn:
        with conn.cursor() as q:
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result = store().read_in_transaction(conn, policy(), {k: contract(k) for k in KINDS})
        assert not conn.closed
        conn.rollback()
        return result


@pytest.mark.parametrize("kind", KINDS)
def test_real_pipeline_readback_idempotence_empty_body_and_old_selection(environment, kind):
    settings = environment
    cache(settings, kind)
    native(
        settings,
        kind,
        body="完整手术与病程\n" * 16000,
        record_content=None if kind == "surgery_record" else "完整病程\n" * 16000,
    )
    execution_id, operation_id = str(uuid4()), str(uuid4())
    first, scope = extract(settings, kind, execution_id)
    again, _ = extract(settings, kind, execution_id)
    assert again.batch_id == first.batch_id
    a = publish(settings, kind, first, scope, operation_id)
    b = publish(settings, kind, first, scope, operation_id)
    assert a.written == b.written == 1
    assert read(
        settings[1],
        "SELECT count(*) FROM sync_delivery.operation WHERE operation_id=%s",
        (operation_id,),
    ) == [(1,)]
    old = poll(settings)
    old_copy = capture(settings)
    assert old == old_copy
    item = next(i for i in old["items"] if i["document_type"] == kind)
    selected = next(v for v in old["materials"] if v["version_id"] == item["selected_version"])
    assert selected["source_namespace"] == "clinical" and len(selected["body"]) > 70000
    if kind == "surgery_record":
        assert selected["raw_fields"]["record_content"] is None
        assert selected["native_fields"]["record_content"] is None
    assert poll(settings)["selection_id"] == old["selection_id"]
    write(
        settings[2],
        "UPDATE public."
        + kind
        + " SET "
        + ("surgery_process" if kind == "surgery_record" else "record_content")
        + "=NULL",
    )
    newer, scope = extract(settings, kind)
    publish(settings, kind, newer, scope)
    new = poll(settings)
    item = next(i for i in new["items"] if i["document_type"] == kind)
    assert item["selection_reason"] == "CACHE_FALLBACK"
    cache_body = "surgery_process" if kind == "surgery_record" else "record_content"
    assert read(settings[1], "SELECT " + cache_body + " FROM cdm." + kind) == [("cache合成正文",)]
    assert new["selection_id"] != old["selection_id"]
    assert (
        read(
            settings[1],
            "SELECT result_json FROM sync_material.primary_manifest WHERE selection_id=%s",
            (old["selection_id"],),
        )[0][0]
        == old_copy
    )
    assert (
        read(
            settings[0],
            "SELECT count(*) FROM sync_delivery.revision WHERE interface_name=%s",
            (contract(kind).spec.name,),
        )[0][0]
        == 2
    )


def test_unknown_lifecycle_blocks_new_clinical_but_not_cache_or_old_snapshot(environment):
    settings = environment
    kind = "daily_course_record"
    cache(settings, kind)
    native(settings, kind)
    first, scope = extract(settings, kind)
    publish(settings, kind, first, scope)
    old = poll(settings)
    assert old["items"][0]["selection_reason"] == "CLINICAL_PRIMARY"
    write(settings[2], "UPDATE public.daily_course_record SET record_status='删除'")
    bad, scope = extract(settings, kind)
    with pytest.raises(IngestError, match="clinical_record_status_semantics_unconfirmed"):
        publish(settings, kind, bad, scope)
    new = capture(settings)
    assert new["coverage"][kind]["state"] == "BLOCKED"
    assert new["items"][0]["selection_reason"] == "CACHE_FALLBACK"
    assert old["items"][0]["selection_reason"] == "CLINICAL_PRIMARY"
    assert poll(settings)["items"][0]["selection_reason"] == "CACHE_FALLBACK"


def test_publish_committed_interruption_retry_and_current_target_tamper(environment):
    settings = environment
    native(settings, "daily_course_record")
    first, scope = extract(settings, "daily_course_record")
    operation = str(uuid4())

    def fault(stage):
        if stage == "after_cdm_commit":
            raise RuntimeError("synthetic interruption")

    with pytest.raises(RuntimeError):
        publish(settings, "daily_course_record", first, scope, operation, fault=fault)
    publish(settings, "daily_course_record", first, scope, operation)
    poll(settings)
    write(
        settings[1], "UPDATE sync_material.clinical_daily_current SET record_content='篡改合成值'"
    )
    new = capture(settings)
    assert new["items"][0]["selected_version"] is None
    assert "PUBLICATION_STALE" in next(iter(new["items"][0]["exclusions"].values()))


def test_manifest_requires_readonly_repeatable_read(environment):
    settings = environment
    poll(settings)
    with (
        closing(psycopg2.connect(**settings[1].connection_kwargs())) as conn,
        pytest.raises(IngestError, match="primary_same_transaction_required"),
    ):
        store().read_in_transaction(conn, policy(), {k: contract(k) for k in KINDS})


def test_pending_attempt_cannot_be_cleared_by_polling_previous_success(environment):
    settings = environment
    kind = "daily_course_record"
    cache(settings, kind)
    native(settings, kind)
    good, scope = extract(settings, kind)
    publish(settings, kind, good, scope)
    poll(settings)
    # 模拟已登记下一次尝试、但尚未连源的进程中断；轮询不能复活旧READY。
    store()._invalidate(settings[1], contract(kind), scope, str(uuid4()))
    new = poll(settings)
    assert new["coverage"][kind]["state"] == "BLOCKED"
    assert new["items"][0]["selection_reason"] == "CACHE_FALLBACK"


def test_old_successful_execution_replay_does_not_replace_newer_pending_attempt(environment):
    settings = environment
    kind = "daily_course_record"
    cache(settings, kind)
    native(settings, kind)
    old_execution = str(uuid4())
    good, scope = extract(settings, kind, old_execution)
    publish(settings, kind, good, scope)
    old = poll(settings)
    newer_execution = str(uuid4())
    store()._invalidate(settings[1], contract(kind), scope, newer_execution)
    replayed, _ = extract(settings, kind, old_execution)
    assert replayed.batch_id == good.batch_id
    new = poll(settings)
    assert new["coverage"][kind]["evidence"]["primary_attempt"] == newer_execution
    assert new["coverage"][kind]["state"] == "BLOCKED"
    assert new["items"][0]["selection_reason"] == "CACHE_FALLBACK"
    assert old["items"][0]["selection_reason"] == "CLINICAL_PRIMARY"


def test_superseded_unfinished_execution_does_not_touch_source(environment):
    settings = environment
    c = contract("daily_course_record")
    source = settings[2]
    scope = ClinicalScope(
        (("NATIVE", "00001", "0002"),),
        DAY,
        c.digest,
        "SYNTHETIC_APPROVAL",
        True,
        source_identity=(source.host, source.port, source.database),
    )
    old, newer = str(uuid4()), str(uuid4())
    store()._invalidate(settings[1], c, scope, old)
    store()._invalidate(settings[1], c, scope, newer)

    def forbidden(*args):
        raise AssertionError("superseded attempt must not connect source")

    with pytest.raises(IngestError, match="primary_execution_superseded"):
        store().extract(
            source, settings[0], settings[1], c, scope, execution_id=old, source_factory=forbidden
        )
    assert read(settings[0], "SELECT count(*) FROM sync_ops.clinical_capture") == [(0,)]


def test_success_zero_capture_cannot_revalidate_previously_seen_but_now_missing_clinical(
    environment,
):
    settings = environment
    kind = "daily_course_record"
    cache(settings, kind)
    native(settings, kind)
    first, scope = extract(settings, kind)
    publish(settings, kind, first, scope)
    old = poll(settings)
    # 只删除一次性合成源行；不把源行消失解释成临床删除或有效旧文书。
    write(settings[2], "DELETE FROM public.daily_course_record")
    empty, scope = extract(settings, kind)
    assert empty.counts["fetched"] == 0
    publish(settings, kind, empty, scope)
    new = poll(settings)
    assert new["coverage"][kind]["state"] == "BLOCKED"
    assert new["items"][0]["selection_reason"] == "CACHE_FALLBACK"
    assert old["items"][0]["selection_reason"] == "CLINICAL_PRIMARY"


def test_source_account_column_insert_is_not_readonly(environment, monkeypatch):
    from medqc_ingest.primary_cli import preflight

    settings = environment
    source = settings[2]
    write(source, "GRANT USAGE ON SCHEMA public TO synthetic_worker")
    for kind in KINDS:
        write(source, "GRANT SELECT ON public." + kind + " TO synthetic_worker")
    monkeypatch.delenv("MEDQC_PG_PASSFILE", raising=False)
    for name, value in {
        "HOST": source.host,
        "PORT": str(source.port),
        "DATABASE": source.database,
        "USER": "synthetic_worker",
        "PASSWORD_FILE": str(source.password_file),
    }.items():
        monkeypatch.setenv("MEDQC_CLINICAL_PG_" + name, value)
    assert preflight({k: contract(k) for k in KINDS})["status"] == "SOURCE_READONLY_PREFLIGHT_PASS"
    write(source, "GRANT INSERT(record_content) ON public.daily_course_record TO synthetic_worker")
    assert read(
        source,
        "SELECT has_table_privilege('synthetic_worker','public.daily_course_record','INSERT')",
    ) == [(False,)]
    with pytest.raises(IngestError, match="primary_source_column_write_privilege"):
        preflight({k: contract(k) for k in KINDS})


def test_new_cache_publication_is_visible_as_unmaterialized_coverage(environment):
    settings = environment
    cache(settings, "daily_course_record")
    poll(settings)
    cache(settings, "daily_course_record", doc="NEW")
    new = capture(settings)
    assert new["coverage"]["daily_course_record"]["capture_refresh_required"] is True
    assert new["absence_is_clinical_missing"] is False


def test_cross_institution_isolation_and_failed_partial_capture_keeps_observation(environment):
    settings = environment
    native(settings, "daily_course_record", doc="D1")
    native(settings, "daily_course_record", doc="D1", institute_id="OTHER_HOSPITAL")
    first, scope = extract(settings, "daily_course_record")
    assert first.counts["fetched"] == 1
    publish(settings, "daily_course_record", first, scope)
    assert len(poll(settings)["materials"]) == 1
    # 同机构重复文书键是失败，不被临时去重；观测仍完整留存。
    native(settings, "daily_course_record", doc="D1", body="另一版本不伪装重复")
    with pytest.raises(IngestError):
        extract(settings, "daily_course_record")
    assert capture(settings)["items"][0]["selected_version"] is None
    assert read(settings[0], "SELECT max(observed) FROM sync_ops.clinical_capture")[0][0] == 2


def test_clinical_and_later_cache_equivalent_are_selected_once_with_history(environment):
    settings = environment
    native(settings, "daily_course_record", body="两侧同文")
    first, scope = extract(settings, "daily_course_record")
    publish(settings, "daily_course_record", first, scope)
    old = poll(settings)
    cache(settings, "daily_course_record", body="两侧同文")
    new = poll(settings)
    assert len(old["materials"]) == 1 and len(new["materials"]) == 2
    assert len(new["items"]) == 1
    assert new["items"][0]["selection_reason"] == "CLINICAL_PRIMARY"
    assert (
        read(
            settings[1],
            "SELECT result_json FROM sync_material.primary_manifest WHERE selection_id=%s",
            (old["selection_id"],),
        )[0][0]
        == old
    )


def test_read_transaction_stays_consistent_while_other_connection_publishes(environment):
    settings = environment
    native(settings, "daily_course_record", body="旧文")
    first, scope = extract(settings, "daily_course_record")
    publish(settings, "daily_course_record", first, scope)
    old = poll(settings)
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as conn:
        with conn.cursor() as q:
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        before = store().read_in_transaction(conn, policy(), {k: contract(k) for k in KINDS})
        write(settings[2], "UPDATE public.daily_course_record SET record_content='新文'")
        second, scope = extract(settings, "daily_course_record")
        publish(settings, "daily_course_record", second, scope)
        assert (
            store().read_in_transaction(conn, policy(), {k: contract(k) for k in KINDS})
            == before
            == old
        )
        conn.rollback()
    assert capture(settings)["items"][0]["selected_version"] is None
    assert poll(settings)["items"][0]["selected_version"] != old["items"][0]["selected_version"]


def test_additive_migration_preserves_old_candidate_rows_and_rejects_drift(databases):  # noqa: F811
    from medqc_ingest.clinical_candidate_migration import apply_candidate_schema

    settings, _ = databases
    cdm = settings[1]
    apply_candidate_schema(cdm, "cdm", ROOT)
    write(
        cdm,
        (
            "INSERT INTO "
            "sync_material.clinical_daily_current(institute_id,patient_id,visit_id,document_id,record_content,source_payload)"
            " VALUES('KEEP','P','V','D','旧候选正文','{}')"
        ),
    )
    store().apply_schema(cdm, "cdm", ROOT)
    assert read(cdm, "SELECT record_content FROM sync_material.clinical_daily_current") == [
        ("旧候选正文",)
    ]
    write(
        cdm, ("ALTER TABLE sync_material.clinical_surgery_record_current ADD COLUMN untracked text")
    )
    with pytest.raises(IngestError, match="primary_schema_columns"):
        store().apply_schema(cdm, "cdm", ROOT)
