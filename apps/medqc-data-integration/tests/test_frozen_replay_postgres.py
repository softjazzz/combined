"""仅合成材料：冻结适配器经过原发布器、回执和同事务读取，不调用源。"""

import importlib.util
import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg2
import pytest
from test_clinical_daily_postgres import read
from test_clinical_primary import KINDS, policy
from test_clinical_primary_postgres import DAY, cache
from test_clinical_primary_postgres import environment as environment  # noqa: F401
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401

from medqc_ingest import primary_store
from medqc_ingest.clinical_daily import ClinicalScope, publish_clinical
from medqc_ingest.config import source_zone
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import IngestError, RunMode
from medqc_ingest.frozen_replay import CacheFrozenSource, ClinicalFrozenSource, FrozenRows
from medqc_ingest.primary_metadata import real_contracts
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService


def test_trial_query_handles_literal_percent_without_parameters(environment):  # noqa: F811
    path = Path(__file__).resolve().parents[1] / "tools/run_frozen_primary_trial.py"
    spec = importlib.util.spec_from_file_location("frozen_trial_tool", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.query(environment[0], "SELECT 'clinical.public.%'") == [("clinical.public.%",)]


def synthetic_native(c, body="合成冻结病程", status=None, flag="0"):
    fields = dict.fromkeys(c.columns)
    fields.update(
        institute_id="NATIVE",
        patient_id="00001",
        visit_id="0002",
        document_id="D1",
        is_deleted=flag,
        record_content=body,
        record_status=status,
        surgery_process=body,
        sys_index_id=2**60 + 1,
        record_time={"$type": "datetime", "iso": "2026-01-01T10:00:00+00:00"},
    )
    return FrozenRows(c.columns, (tuple(fields[n] for n in c.columns),), "0" * 64, "SYNTHETIC")


def extraction(settings, c, frozen, execution=None):
    source, ingest, target = settings[2], settings[0], settings[1]
    scope = ClinicalScope(
        (("NATIVE", "00001", "0002"),),
        DAY,
        c.digest,
        "SYNTHETIC_FROZEN_ONLY",
        True,
        source_identity=(source.host, source.port, source.database),
    )
    result = primary_store.extract(
        source,
        ingest,
        target,
        c,
        scope,
        execution_id=execution,
        source_factory=lambda audit: ClinicalFrozenSource(frozen, c, scope, audit),
    )
    return result, scope


def capture(settings, contracts):
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as conn:
        with conn.cursor() as q:
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result = primary_store.read_in_transaction(conn, policy(), contracts)
        conn.rollback()
        return result


def test_synthetic_65_row_capture_actual_delivery_idempotence(environment):  # noqa: F811
    settings = environment
    spec = primary_store.cache_spec("daily_course_record")
    rows = []
    for i in range(65):
        d = dict.fromkeys(spec.source_columns)
        d.update(
            institute_id="NATIVE",
            patient_id="00001",
            visit_id="0002",
            document_id=f"D{i}",
            record_content="完整合成病程\n" + str(i),
            document_status="SYNTHETIC_VALID",
            record_datetime="2026-01-01 10:00:00",
        )
        rows.append(tuple(d[n] for n in spec.source_columns))
    frozen = FrozenRows(spec.source_columns, tuple(rows), "0" * 64, "SYNTHETIC", DAY.isoformat())
    start = datetime.combine(DAY, time.min, source_zone("Asia/Shanghai"))
    batch = ExtractService(
        lambda: CacheFrozenSource(frozen),
        PostgresIngestRepository(settings[0]),
        7,
    ).run(spec, DAY.isoformat(), RunMode.REPLAY, start, start + timedelta(days=1))
    operation = str(uuid4())
    for _ in range(2):
        VersionedPublishService(
            PostgresIngestRepository(settings[0]),
            PostgresCdmRepository(settings[1]),
            revision="SYNTHETIC_FROZEN_CACHE",
        ).run(spec, source_date=DAY, batch_ids=[batch.batch_id], operation_id=operation)
    again = ExtractService(
        lambda: CacheFrozenSource(frozen),
        PostgresIngestRepository(settings[0]),
        8,
    ).run(spec, DAY.isoformat(), RunMode.REPLAY, start, start + timedelta(days=1))
    assert again.counts["unchanged"] == 65
    assert read(settings[0], "SELECT count(*) FROM sync_delivery.revision") == [(65,)]
    assert read(settings[1], "SELECT count(*) FROM sync_delivery.operation") == [(1,)]
    assert read(settings[1], "SELECT count(*) FROM sync_delivery.receipt") == [(65,)]
    assert read(
        settings[1], "SELECT record_content FROM cdm.daily_course_record WHERE document_id='D1'"
    ) == [("完整合成病程\n1",)]


@pytest.mark.parametrize("kind", KINDS)
def test_synthetic_unknown_real_contract_blocks_but_cache_remains(environment, kind):  # noqa: F811
    settings = environment
    contracts = real_contracts()
    c = contracts[kind]
    cache(settings, kind, body="独立可靠合成Caché正文")
    frozen = synthetic_native(c)
    execution = str(uuid4())
    first, scope = extraction(settings, c, frozen, execution)
    again, _ = extraction(settings, c, frozen, execution)
    assert first.batch_id == again.batch_id
    with pytest.raises(IngestError, match="clinical_is_deleted_semantics_unconfirmed"):
        publish_clinical(settings[0], settings[1], c, scope, first.batch_id, str(uuid4()))
    assert read(settings[1], "SELECT count(*) FROM " + c.spec.publish_target) == [(0,)]
    observed = read(settings[0], "SELECT values_json FROM sync_ops.clinical_observation")
    assert observed == [([*frozen.rows[0]],)]
    result = primary_store.poll(settings[0], settings[1], policy(), contracts)
    assert result["items"][0]["selection_reason"] == "CACHE_FALLBACK"
    assert result == capture(settings, contracts)
    assert result["coverage"][kind]["state"] == "BLOCKED"


@pytest.mark.parametrize("kind", KINDS)
def test_synthetic_approved_positive_empty_fallback_old_snapshot_unchanged(
    environment,
    kind,  # noqa: F811
):
    settings = environment
    contracts = {
        k: replace(c, lifecycle_approvals=(("is_deleted", '"0"', "USABLE", "SYNTHETIC_ONLY"),))
        for k, c in real_contracts().items()
    }
    c = contracts[kind]
    cache(settings, kind, body="合成后备正文")
    frozen = synthetic_native(c)
    first, scope = extraction(settings, c, frozen)
    publish_clinical(settings[0], settings[1], c, scope, first.batch_id, str(uuid4()))
    old = primary_store.poll(settings[0], settings[1], policy(), contracts)
    assert old["items"][0]["selection_reason"] == "CLINICAL_PRIMARY"
    assert old == capture(settings, contracts)
    saved_copy = json.loads(json.dumps(old))
    empty = synthetic_native(c, body=None)
    second, scope = extraction(settings, c, empty)
    publish_clinical(settings[0], settings[1], c, scope, second.batch_id, str(uuid4()))
    newer = primary_store.poll(settings[0], settings[1], policy(), contracts)
    assert newer["items"][0]["selection_reason"] == "CACHE_FALLBACK"
    assert newer == capture(settings, contracts)
    assert read(
        settings[1],
        "SELECT result_json FROM sync_material.primary_manifest WHERE selection_id=%s",
        (old["selection_id"],),
    ) == [(saved_copy,)]
    assert read(
        settings[0],
        "SELECT count(*) FROM sync_delivery.revision WHERE interface_name=%s",
        (c.spec.name,),
    ) == [(2,)]
