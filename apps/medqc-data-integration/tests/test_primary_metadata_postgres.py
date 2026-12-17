"""199列真实结构的一次性PG16合成源，原抽取/发布入口保存读回。"""

import json
import re
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import psycopg2
import pytest
from test_clinical_daily_postgres import read, write
from test_clinical_primary import KINDS, policy
from test_clinical_primary_postgres import DAY, cache
from test_clinical_primary_postgres import environment as baseline_environment  # noqa: F401
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401

from medqc_ingest import primary_store
from medqc_ingest.clinical_daily import ClinicalScope, publish_clinical
from medqc_ingest.domain import IngestError
from medqc_ingest.primary_metadata import real_contracts


def approved_contracts(hold=False):
    rules = (("is_deleted", '"0"', "USABLE", "SYNTHETIC_BIT_ZERO"),)
    if hold:
        rules += (("is_deleted", '"1"', "HOLD", "SYNTHETIC_BIT_ONE_HELD"),)
    return {k: replace(c, lifecycle_approvals=rules) for k, c in real_contracts().items()}


@pytest.fixture
def environment(baseline_environment):  # noqa: F811
    settings = baseline_environment
    source = settings[2]
    assert (
        source.host == "127.0.0.1"
        and source.port == 62996
        and source.database.startswith("medqc_sync_control_acceptance_20991101")
    )
    # 只重建本夹具创建的空合成源表，原目标和版本流水线保持不变。
    for kind, c in real_contracts().items():
        write(source, "DROP TABLE public." + kind)
        fields = []
        for field in json.loads(c.metadata_json)["columns"]:
            typ = field["formatted_type"]
            assert re.fullmatch(
                r"text|bigint|bit\(1\)|character varying\([0-9]+\)|timestamp with time zone", typ
            )
            fields.append(
                '"' + field["name"] + '" ' + typ + ("" if field["nullable"] else " NOT NULL")
            )
        write(
            source,
            "CREATE TABLE public."
            + kind
            + " ("
            + ",".join(fields)
            + ",PRIMARY KEY(institute_id,document_id))",
        )
    write(source, 'ALTER DATABASE "' + source.database + "\" SET TimeZone='GMT'")
    return settings


def native(settings, kind, body=None):
    c = real_contracts()[kind]
    row = dict.fromkeys(c.columns)
    row.update(
        institute_id="NATIVE",
        patient_id="00001",
        visit_id="0002",
        document_id="D1",
        is_deleted="0",
        record_content="合成完整正文\n第二行" if body is None else body,
        sys_index_id=2**60 + 1,
        v2_schema='{"synthetic":true,"raw":"原始结构保留"}',
        record_time=datetime(2026, 1, 1, 4, 5, 6, 123456, tzinfo=timezone.utc),
        submit_time=datetime(2026, 1, 1, 5, 6, 7, tzinfo=timezone.utc),
        last_modified_time=datetime(2026, 1, 2, 5, 6, 7, tzinfo=timezone.utc),
    )
    if kind == "surgery_record":
        row.update(
            surgery_process="甲\n" * 1000,
            record_content="短",
            intraoperative_treatment="独立术中处理\n不拼接",
            surgery_begin_time=datetime(2026, 1, 1, 1, 2, 3, tzinfo=timezone.utc),
            surgery_end_time=datetime(2026, 1, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
    if kind == "presurg_summary":
        row.update(
            summary_time=datetime(2026, 1, 1, 0, 1, 2, tzinfo=timezone.utc), record_time=None
        )
    if kind == "postsurg_firstcourse_record":
        row.update(
            surgery_time=datetime(2026, 1, 1, 1, 2, 3, tzinfo=timezone.utc), record_time=None
        )
    write(
        settings[2],
        "INSERT INTO public." + kind + " VALUES(" + ",".join(["%s"] * len(c.columns)) + ")",
        tuple(row[n] for n in c.columns),
    )
    return row


def extract(settings, c, execution_id=None):
    src = settings[2]
    scope = ClinicalScope(
        (("NATIVE", "00001", "0002"),),
        DAY,
        c.digest,
        "SYNTHETIC_REAL_FIELDS",
        True,
        source_identity=(src.host, src.port, src.database),
    )
    result = primary_store.extract(
        src, settings[0], settings[1], c, scope, execution_id=execution_id
    )
    return result, scope


@pytest.mark.parametrize("kind", KINDS)
def test_real_typed_pipeline_all_native_fields_times_bits_and_history(environment, kind):
    settings = environment
    contracts = approved_contracts()
    c = contracts[kind]
    cache(settings, kind)
    original = native(settings, kind)
    execution, operation = str(uuid4()), str(uuid4())
    first, scope = extract(settings, c, execution)
    assert extract(settings, c, execution)[0].batch_id == first.batch_id
    a = publish_clinical(settings[0], settings[1], c, scope, first.batch_id, operation)
    b = publish_clinical(settings[0], settings[1], c, scope, first.batch_id, operation)
    assert a.written == b.written == 1
    old = primary_store.poll(settings[0], settings[1], policy(), contracts)
    item = next(i for i in old["items"] if i["document_type"] == kind)
    selected = next(v for v in old["materials"] if v["version_id"] == item["selected_version"])
    assert selected["source_namespace"] == "clinical"
    assert len(selected["native_fields"]) == len(c.columns)
    assert selected["native_fields"]["sys_index_id"] == 2**60 + 1
    assert selected["native_fields"]["is_deleted"] == "0"
    assert selected["native_primary_key"] == {"institute_id": "NATIVE", "document_id": "D1"}
    if kind == "surgery_record":
        assert selected["body"] == original["surgery_process"] and len(selected["body"]) == 2000
        assert selected["raw_fields"]["record_content"] == "短"
        assert (
            selected["native_fields"]["intraoperative_treatment"]
            == original["intraoperative_treatment"]
        )
    if kind in {"presurg_summary", "postsurg_firstcourse_record"}:
        field = "summary_time" if kind == "presurg_summary" else "surgery_time"
        assert selected["times"]["record_time"] is None
        assert datetime.fromisoformat(selected["source_times"][field]["value"]) == original[field]
    assert (
        read(
            settings[1],
            "SELECT result_json FROM sync_material.primary_manifest WHERE selection_id=%s",
            (old["selection_id"],),
        )[0][0]
        == old
    )
    write(settings[2], "UPDATE public." + kind + " SET is_deleted=B'1'")
    changed, scope = extract(settings, c)
    with pytest.raises(IngestError, match="clinical_is_deleted_semantics_unconfirmed"):
        publish_clinical(settings[0], settings[1], c, scope, changed.batch_id, str(uuid4()))
    new = primary_store.poll(settings[0], settings[1], policy(), contracts)
    assert (
        next(i for i in new["items"] if i["document_type"] == kind)["selection_reason"]
        == "CACHE_FALLBACK"
    )
    assert (
        read(
            settings[1],
            "SELECT result_json FROM sync_material.primary_manifest WHERE selection_id=%s",
            (old["selection_id"],),
        )[0][0]
        == old
    )


@pytest.mark.parametrize("change", ["type", "nullable", "primary_key", "new_column"])
def test_real_source_structure_drift_stops_before_clinical_rows(environment, change):
    settings = environment
    c = approved_contracts()["surgery_record"]
    query = {
        "type": "ALTER TABLE public.surgery_record ALTER COLUMN surgery_process TYPE text",
        "nullable": "ALTER TABLE public.surgery_record ALTER COLUMN patient_id SET NOT NULL",
        "primary_key": "ALTER TABLE public.surgery_record DROP CONSTRAINT surgery_record_pkey",
        "new_column": "ALTER TABLE public.surgery_record ADD COLUMN future_unapproved text",
    }[change]
    write(settings[2], query)
    with pytest.raises(IngestError, match="clinical_real_source_"):
        extract(settings, c)
    assert read(settings[0], "SELECT count(*) FROM sync_ops.clinical_observation") == [(0,)]


def test_known_hold_value_published_as_held_without_deleting_or_using_it(environment):
    settings = environment
    contracts = approved_contracts(hold=True)
    c = contracts["daily_course_record"]
    cache(settings, "daily_course_record")
    native(settings, "daily_course_record")
    write(settings[2], "UPDATE public.daily_course_record SET is_deleted=B'1'")
    batch, scope = extract(settings, c)
    publish_clinical(settings[0], settings[1], c, scope, batch.batch_id, str(uuid4()))
    result = primary_store.poll(settings[0], settings[1], policy(), contracts)
    assert result["items"][0]["selection_reason"] == "CACHE_FALLBACK"
    clinical = next(v for v in result["materials"] if v["source_namespace"] == "clinical")
    assert clinical["lifecycle_admission"]["action"] == "HOLD" and clinical["body"]
    assert read(settings[1], "SELECT count(*) FROM sync_material.clinical_daily_current") == [(1,)]


def test_source_2000_limit_is_not_candidate_truncation(environment):
    settings = environment
    native(settings, "surgery_record")
    with pytest.raises(psycopg2.errors.StringDataRightTruncation):
        write(settings[2], "UPDATE public.surgery_record SET surgery_process=%s", ("甲" * 2001,))
    assert read(settings[2], "SELECT length(surgery_process) FROM public.surgery_record") == [
        (2000,)
    ]


def test_omitting_native_bit_column_does_not_bypass_lifecycle_gate(environment):
    from medqc_ingest.clinical_primary import PrimaryContract

    settings = environment
    full = real_contracts()["daily_course_record"]
    bare = PrimaryContract(tuple(n for n in full.columns if n != "is_deleted"), full.mappings)
    native(settings, "daily_course_record")
    with pytest.raises(IngestError, match="clinical_is_deleted_contract_required"):
        extract(settings, bare)
    assert read(settings[0], "SELECT count(*) FROM sync_ops.clinical_observation") == [(0,)]
