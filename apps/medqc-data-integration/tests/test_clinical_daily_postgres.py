"""一次性PG16，合成源经真实只读适配器、既有正式发布和独立连接保存读回。"""

import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime, time, timedelta
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extras import Json
from test_clinical_daily_candidate import (
    CONTRACT,
    DAY,
    NATIVE_COLUMNS,
    complete_inspection,
    policy,
    scope,
)
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401

from medqc_ingest.clinical_candidate_migration import apply_candidate_schema
from medqc_ingest.clinical_daily import (
    INTERFACE,
    ClinicalAudit,
    ClinicalPgSource,
    extract_clinical,
    publish_clinical,
)
from medqc_ingest.config import source_zone
from medqc_ingest.daily_reconcile import (
    pending_cases,
    poll_confirmed,
    read_manifest,
    read_manifest_in_transaction,
    run_reconciliation,
    set_coverage,
    set_policy,
)
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import IngestError, RunMode, resolve_interface
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService


def read(settings, query, args=()):
    with closing(psycopg2.connect(**settings.connection_kwargs())) as c, c.cursor() as q:
        q.execute(query, args)
        return q.fetchall()


def write(settings, query, args=()):
    with closing(psycopg2.connect(**settings.connection_kwargs())) as c, c.cursor() as q:
        q.execute(query, args)
        c.commit()


@pytest.fixture
def environment(databases):  # noqa: F811
    settings, _ = databases
    ingest, cdm, source = settings
    for setting in (ingest, cdm):
        for _ in range(2):
            apply_candidate_schema(setting, "ingest" if setting is ingest else "cdm", ROOT)
    assert read(cdm, "SELECT current_setting('server_version_num')::int/10000") == [(16,)]
    assert cdm.port != 5432
    assert read(
        ingest,
        "SELECT is_enabled FROM sync_ops.source_interface WHERE interface_name=%s",
        (INTERFACE,),
    ) == [(False,)]
    spec = resolve_interface("web.daily_course_record")
    with closing(psycopg2.connect(**cdm.connection_kwargs())) as c, c.cursor() as q:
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
            sql.SQL("CREATE TABLE cdm.daily_course_record ({},PRIMARY KEY ({}))").format(
                sql.SQL(",").join(fields),
                sql.SQL(",").join(map(sql.Identifier, spec.publish.primary_key)),
            )
        )
        c.commit()
    write(
        source,
        "CREATE TABLE public.daily_course_record ("
        + ",".join('"' + name + '" text' for name in NATIVE_COLUMNS)
        + ")",
    )
    return settings


def scoped(source, **changes):
    return scope(source_identity=(source.host, source.port, source.database), **changes)


def native(source, doc="D1", body="合成补充正文", **values):
    data = dict.fromkeys(NATIVE_COLUMNS)
    data.update(
        institute_id="NATIVE",
        patient_id="00001",
        visit_id="0002",
        document_id=doc,
        document_title="日常病程记录",
        record_content=body,
        record_time="2026-01-01 10:00:00",
        source_status="SYNTHETIC_VALID",
        extra_native="合成未知列\n完整保留",
    )
    data.update(values)
    write(
        source,
        "INSERT INTO public.daily_course_record VALUES("
        + ",".join(["%s"] * len(NATIVE_COLUMNS))
        + ")",
        tuple(data[n] for n in NATIVE_COLUMNS),
    )


class FixedSource:
    def __init__(self, rows):
        self.rows = rows

    def open(self):
        pass

    def query(self, spec, arguments):
        self.columns, self.done = spec.source_columns, False
        return self

    def fetchmany(self, size):
        if self.done:
            return []
        self.done = True
        return [tuple(r[k] for k in self.columns) for r in self.rows]

    def close(self):
        pass


def base(settings, doc="BASE", body="合成基础正文", **changes):
    ingest, cdm, _ = settings
    spec = resolve_interface("web.daily_course_record")
    values = dict.fromkeys(spec.source_columns)
    values.update(
        institute_id="NATIVE",
        patient_id="00001",
        visit_id="0002",
        document_id=doc,
        document_title="日常病程记录",
        record_content=body,
        record_datetime="2026-01-01 10:00:00",
        document_status="SYNTHETIC_VALID",
    )
    values.update(changes)
    start = datetime.combine(DAY, time.min, source_zone("Asia/Shanghai"))
    extracted = ExtractService(
        lambda: FixedSource([values]), PostgresIngestRepository(ingest), 1
    ).run(spec, DAY.isoformat(), RunMode.REPLAY, start, start + timedelta(days=1))
    published = VersionedPublishService(
        PostgresIngestRepository(ingest),
        PostgresCdmRepository(cdm),
        revision="synthetic-cache-daily-v1",
    ).run(spec, source_date=DAY, batch_ids=[extracted.batch_id], operation_id=str(uuid4()))
    return extracted, published


def clinical(settings, *, operation=None, fault=lambda _: None):
    ingest, cdm, source = settings
    extracted = extract_clinical(source, ingest, CONTRACT, scoped(source), chunk_size=1)
    published = publish_clinical(
        ingest,
        cdm,
        CONTRACT,
        scoped(source),
        extracted.batch_id,
        operation or str(uuid4()),
        fault=fault,
    )
    return extracted, published


def ready(settings, p=None):
    ingest, cdm, _ = settings
    p = p or policy(shared_document_key_contract="synthetic-approved-shared-document-key")
    set_policy(cdm, p)
    poll_confirmed(ingest, cdm, p, CONTRACT)
    versions = [
        r[0]
        for r in read(
            cdm,
            "SELECT v.material_json FROM sync_material.document_version v "
            "JOIN sync_material.document_head h ON h.version_id=v.version_id",
        )
    ]
    versions = [
        v for v in versions if (v["source_namespace"], *v["native_key"][:3]) in p.native_cases
    ]
    evidence = complete_inspection(p, versions)
    # 合成责任方明确确认恢复后的当前发布证据；旧完成文件没有此token仍须被拒绝。
    health = read_manifest(cdm, p.case_id, CONTRACT)["coverage"]["clinical"].get(
        "publication_health"
    )
    if health:
        evidence["clinical"]["publication_token"] = health["token"]
    for source in ("cache", "clinical"):
        set_coverage(
            cdm,
            p,
            source,
            evidence[source],
            clinical_contract=CONTRACT,
        )
    run_reconciliation(cdm, p.case_id, CONTRACT)
    return p, read_manifest(cdm, p.case_id, CONTRACT)


def test_full_pipeline_preserves_all_native_fields_and_long_text(environment):
    ingest, cdm, source = environment
    text = "中文合成正文\n" * 30000
    native(source, body=text)
    # 其他机构同号记录不得串入此批准病例；不能靠姓名过滤。
    native(source, body="其他机构合成正文", institute_id="OTHER")
    extracted, published = clinical(environment)
    assert extracted.counts == {"fetched": 1, "inserted": 1, "updated": 0, "unchanged": 0}
    assert published.selected == published.written == 1
    row = read(
        cdm, "SELECT record_content,source_payload FROM sync_material.clinical_daily_current"
    )
    assert row[0][0] == text
    original = json.loads(row[0][1])
    assert original["columns"] == list(NATIVE_COLUMNS)
    assert original["values"][-1] == "合成未知列\n完整保留"
    assert original["values"][1] == "00001"
    assert read(ingest, "SELECT observed,fully_read FROM sync_ops.clinical_capture") == [(1, True)]
    base(environment)
    p, manifest = ready(environment)
    assert manifest["fresh"]
    assert len(manifest["rule_materials"]) == 2
    assert {i["state"] for i in manifest["items"]} == {"BASE_CONFIRMED", "SUPPLEMENT_CONFIRMED"}
    assert any(i["body"] == text for i in manifest["items"])
    assert pending_cases(cdm) == []
    repeated, published = clinical(environment)
    assert repeated.counts["unchanged"] == 1 and published.written == 0
    assert poll_confirmed(ingest, cdm, p, CONTRACT)["changed"] == 0
    assert read(ingest, "SELECT count(*) FROM sync_ops.sync_checkpoint") == [(0,)]


def test_cache_later_arrives_without_clinical_change_reclassifies_and_freezes_old(environment):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    p, initial = ready(environment)
    frozen = json.dumps(initial, ensure_ascii=False, sort_keys=True)
    assert len(initial["rule_materials"]) == 1
    base(environment, doc="D1", body="合成补充正文")
    # 即使漏掉通知/clinical没变，只读入口不沿用旧判定。
    assert not read_manifest(cdm, p.case_id, CONTRACT)["fresh"]
    assert poll_confirmed(ingest, cdm, p, CONTRACT)["changed"] == 1
    assert pending_cases(cdm) == [p.case_id]
    run_reconciliation(cdm, p.case_id, CONTRACT)
    after = read_manifest(cdm, p.case_id, CONTRACT)
    assert after["fresh"] and len(after["rule_materials"]) == 1
    assert {i["state"] for i in after["items"]} == {"EQUIVALENT_CONFIRMED"}
    assert json.dumps(initial, ensure_ascii=False, sort_keys=True) == frozen
    # 基础侧修订触发冲突，无需重新抽clinical。
    base(environment, doc="D1", body="合成数值发生变化9")
    poll_confirmed(ingest, cdm, p, CONTRACT)
    run_reconciliation(cdm, p.case_id, CONTRACT)
    conflict = read_manifest(cdm, p.case_id, CONTRACT)
    assert {i["state"] for i in conflict["items"]} == {"CONTENT_CONFLICT"}
    assert not conflict["rule_materials"]
    assert read(cdm, "SELECT count(*) FROM sync_material.document_version") == [(3,)]
    assert read(cdm, "SELECT count(*) FROM sync_material.decision") == [(3,)]


def test_clinical_revision_and_policy_only_change_have_independent_durable_work(environment):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    base(environment, doc="D1", body="合成补充正文")
    p, first = ready(environment)
    write(source, "UPDATE public.daily_course_record SET record_content=%s", ("合成修改",))
    clinical(environment)
    poll_confirmed(ingest, cdm, p, CONTRACT)
    assert pending_cases(cdm) == [p.case_id]
    run_reconciliation(cdm, p.case_id, CONTRACT)
    assert read_manifest(cdm, p.case_id, CONTRACT)["decision_id"] != first["decision_id"]
    updated = replace(p, rule_version="synthetic-rule-v2", identity_version="synthetic-map-v2")
    assert set_policy(cdm, updated)
    assert pending_cases(cdm) == [p.case_id]
    assert not read_manifest(cdm, p.case_id, CONTRACT)["fresh"]
    revised = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert revised["rule_version"] == "synthetic-rule-v2"
    assert revised["identity_mapping_version"] == "synthetic-map-v2"


def test_source_failure_and_zero_rows_do_not_block_base_or_delete_existing(environment):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    p, initial = ready(environment)
    write(source, "ALTER TABLE public.daily_course_record RENAME TO unavailable")
    with pytest.raises(IngestError):
        extract_clinical(source, ingest, CONTRACT, scoped(source))
    set_coverage(
        cdm,
        p,
        "clinical",
        {
            "state": "FAILED",
            "scope": "synthetic-limited-case",
            "observed_at": "2026-01-30T12:00:00+08:00",
        },
    )
    # 基础发布不调用任何补充逻辑，不受补充源故障影响。
    assert base(environment)[1].written == 1
    poll_confirmed(ingest, cdm, p, CONTRACT)
    result = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert len(result["rule_materials"]) == 2
    assert result["coverage"]["clinical"]["state"] == "FAILED"
    assert not result["can_judge_clinical_absence"]
    assert initial["coverage"]["clinical"]["state"] == "COMPLETE"
    write(source, "ALTER TABLE public.unavailable RENAME TO daily_course_record")
    write(source, "DELETE FROM public.daily_course_record")  # 仅合成源夹具。
    empty, pub = clinical(environment)
    assert empty.counts["fetched"] == pub.written == 0
    assert read(cdm, "SELECT count(*) FROM sync_material.clinical_daily_current") == [(1,)]


def test_failed_invalid_duplicate_and_budget_observations_are_retained(environment):
    ingest, cdm, source = environment
    native(source)
    native(source)  # 同键原始两行不得静默去重。
    with pytest.raises(IngestError, match="duplicate_key"):
        extract_clinical(source, ingest, CONTRACT, scoped(source), chunk_size=1)
    assert read(ingest, "SELECT count(*) FROM sync_ops.clinical_observation") == [(2,)]
    assert read(
        ingest, "SELECT count(*) FROM cache_raw.source_record WHERE interface_name=%s", (INTERFACE,)
    ) == [(0,)]
    assert read(cdm, "SELECT count(*) FROM sync_material.clinical_daily_current") == [(0,)]
    write(source, "DELETE FROM public.daily_course_record")
    native(source, doc=None)
    with pytest.raises(IngestError):
        extract_clinical(source, ingest, CONTRACT, scoped(source))
    assert read(ingest, "SELECT count(*) FROM sync_ops.clinical_observation") == [(3,)]
    write(source, "DELETE FROM public.daily_course_record")
    native(source, doc="A")
    native(source, doc="B")
    with pytest.raises(IngestError, match="clinical_read_limit_partial"):
        extract_clinical(source, ingest, CONTRACT, scoped(source, row_cap=1), chunk_size=1)
    assert read(ingest, "SELECT count(*) FROM sync_ops.sync_batch WHERE status='succeeded'") == [
        (0,)
    ]


def test_formal_publish_commit_disconnect_recovery_does_not_reextract(environment):
    ingest, cdm, source = environment
    native(source)
    extracted = extract_clinical(source, ingest, CONTRACT, scoped(source))
    operation = str(uuid4())

    def crash(phase):
        if phase == "after_cdm_commit":
            raise RuntimeError("synthetic-disconnect")

    with pytest.raises(RuntimeError, match="synthetic-disconnect"):
        publish_clinical(
            ingest, cdm, CONTRACT, scoped(source), extracted.batch_id, operation, fault=crash
        )
    assert read(
        cdm, "SELECT count(*) FROM sync_delivery.operation WHERE operation_id=%s", (operation,)
    ) == [(1,)]
    recovered = publish_clinical(
        ingest, cdm, CONTRACT, scoped(source), extracted.batch_id, operation
    )
    assert recovered.confirmed_after_recovery == 1
    assert read(ingest, "SELECT count(*) FROM sync_ops.sync_batch") == [(1,)]
    p, result = ready(environment)
    assert len(result["rule_materials"]) == 1
    assert poll_confirmed(ingest, cdm, p, CONTRACT)["changed"] == 0


def test_decision_commit_disconnect_resume_and_immutable_storage(environment):
    _, cdm, source = environment
    native(source)
    clinical(environment)
    p, _ = ready(environment)
    p = replace(p, rule_version="synthetic-rule-2")
    set_policy(cdm, p)

    def crash(phase):
        if phase == "after_decision_commit":
            raise RuntimeError("synthetic-disconnect")

    with pytest.raises(RuntimeError):
        run_reconciliation(cdm, p.case_id, CONTRACT, fault=crash)
    assert pending_cases(cdm) == []
    before = read(cdm, "SELECT count(*) FROM sync_material.decision")
    run_reconciliation(cdm, p.case_id, CONTRACT)
    assert read(cdm, "SELECT count(*) FROM sync_material.decision") == before
    for table, column in (("document_version", "material_json"), ("decision", "result_json")):
        with pytest.raises(psycopg2.Error):
            write(cdm, f"UPDATE sync_material.{table} SET {column}='{{}}'::jsonb")


def test_actual_source_connection_is_readonly(environment):
    ingest, _, source = environment
    adapter = ClinicalPgSource(source, CONTRACT, scoped(source), ClinicalAudit(ingest))
    adapter.open()
    try:
        with adapter.connection.cursor() as q, pytest.raises(psycopg2.Error) as e:
            q.execute("INSERT INTO public.daily_course_record(document_id) VALUES('forbidden')")
        assert e.value.pgcode == "25006"
    finally:
        adapter.close()
        adapter.close()


def test_unpublished_raw_is_not_imported_and_wrong_scope_cannot_publish(environment):
    ingest, cdm, source = environment
    native(source)
    extracted = extract_clinical(source, ingest, CONTRACT, scoped(source))
    p = policy()
    set_policy(cdm, p)
    assert poll_confirmed(ingest, cdm, p, CONTRACT) == {"observed": 0, "changed": 0}
    with pytest.raises(IngestError, match="clinical_publish_extract_scope_unconfirmed"):
        publish_clinical(
            ingest,
            cdm,
            CONTRACT,
            scoped(source, approval_id="different-approval"),
            extracted.batch_id,
            str(uuid4()),
        )
    assert read(cdm, "SELECT count(*) FROM sync_delivery.operation") == [(0,)]


def test_pending_does_not_hide_independent_confirmed_base(environment):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    base(environment, doc="INDEPENDENT", body="合成独立可靠事实")
    base(environment, doc="D1", body="合成补充正文")
    p, initial = ready(environment)
    base(environment, doc="D1", body="合成新修订")
    stale = read_manifest(cdm, p.case_id, CONTRACT)
    assert not stale["fresh"]
    independent = [i for i in stale["items"] if i["native_key"][-1] == "INDEPENDENT"]
    assert independent[0]["version_id"] in stale["rule_materials"]
    assert initial["fresh"]
    with pytest.raises(IngestError, match="material_inputs_not_current"):
        run_reconciliation(cdm, p.case_id, CONTRACT)
    poll_confirmed(ingest, cdm, p, CONTRACT)
    result = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert result["rule_materials"] == [independent[0]["version_id"]]


def test_same_body_different_time_and_source_namespace_persist(environment):
    ingest, cdm, source = environment
    native(source, doc="M01", body="相同合成正文", record_time="2026-06-10 08:18:44")
    native(source, doc="M03", body="相同合成正文", record_time="2026-06-18 18:01:22")
    clinical(environment)
    base(
        environment, doc="M01", body="同号不同来源的合成基础", record_datetime="2026-06-10 08:18:44"
    )
    p, result = ready(environment)
    assert len(result["items"]) == 3
    assert sum(i["state"] == "CONTENT_CONFLICT" for i in result["items"]) == 2
    assert len(result["rule_materials"]) == 1
    assert read(
        ingest,
        "SELECT interface_name,count(*) FROM cache_raw.source_record "
        "GROUP BY interface_name ORDER BY interface_name",
    ) == [(INTERFACE, 2), ("web.daily_course_record", 1)]
    # 只读清单携带完整来源身份/版本/回执和判定输入，供业务固定快照。
    for item in result["items"]:
        assert item["source_revision"]["source_namespace"] in {"cache", "clinical"}
        assert item["publication"]["generation"] > 0


def test_extract_commit_disconnect_resumes_successful_unit_without_new_source_read(environment):
    ingest, _, source = environment
    native(source)
    execution = str(uuid4())

    def crash(phase):
        if phase == "after_extract_committed":
            raise RuntimeError("synthetic-extract-disconnect")

    with pytest.raises(RuntimeError, match="synthetic-extract-disconnect"):
        extract_clinical(
            source, ingest, CONTRACT, scoped(source), execution_id=execution, fault=crash
        )
    write(source, "ALTER TABLE public.daily_course_record RENAME TO unavailable")
    # 若错误地重抽，会因源表不存在失败；成功恢复必须只读持久批次状态。
    recovered = extract_clinical(source, ingest, CONTRACT, scoped(source), execution_id=execution)
    assert recovered.counts["fetched"] == 1
    assert read(ingest, "SELECT count(*) FROM sync_ops.sync_batch") == [(1,)]
    with pytest.raises(IngestError, match="clinical_execution_scope_conflict"):
        extract_clinical(
            source, ingest, CONTRACT, scoped(source, approval_id="other"), execution_id=execution
        )


def test_untracked_candidate_objects_block_migration_without_overwrite(databases):  # noqa: F811
    settings, _ = databases
    ingest = settings[0]
    write(ingest, "CREATE TABLE sync_ops.clinical_capture (unrelated_existing text)")
    with pytest.raises(IngestError, match="clinical_schema_untracked_existing_objects"):
        apply_candidate_schema(ingest, "ingest", ROOT)
    assert read(
        ingest,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='sync_ops' AND table_name='clinical_capture'",
    ) == [("unrelated_existing",)]


def test_full_case_capture_does_not_miss_late_revision_or_null_clock(environment):
    ingest, cdm, source = environment
    native(source, record_time="2025-10-01 10:00:00", modified_time=None)
    clinical(environment)
    p, first = ready(environment)
    write(
        source,
        "UPDATE public.daily_course_record SET record_content=%s,modified_time=%s",
        ("合成39天以后到达的修订", "2026-05-01 12:00:00"),
    )
    revised, _ = clinical(environment)
    assert revised.counts["updated"] == 1
    poll_confirmed(ingest, cdm, p, CONTRACT)
    run_reconciliation(cdm, p.case_id, CONTRACT)
    after = read_manifest(cdm, p.case_id, CONTRACT)
    assert after["items"][0]["body"] == "合成39天以后到达的修订"
    assert first["items"][0]["body"] == "合成补充正文"
    assert read(ingest, "SELECT count(*) FROM sync_ops.sync_checkpoint") == [(0,)]


def test_review_graph_ambiguity_persists_without_releasing_conflict(environment):
    _, cdm, source = environment
    native(source)
    native(source, doc="M01", body="合成冲突")
    clinical(environment)
    base(environment, doc="D1", body="合成补充正文")
    key = lambda doc: json.dumps(["NATIVE", "00001", "0002", doc], separators=(",", ":"))  # noqa: E731
    p = policy(
        links=((key("D1"), key("M01"), "synthetic-explicit-link"),),
        shared_document_key_contract="synthetic-shared-key",
    )
    _, result = ready(environment, p)
    assert not result["rule_materials"]
    assert {i["state"] for i in result["items"]} == {"ASSOCIATION_AMBIGUOUS"}
    assert all(len(i["related_versions"]) == 3 for i in result["items"])
    assert read(cdm, "SELECT count(*) FROM sync_material.document_version") == [(3,)]


def test_review_required_null_needs_explicit_not_applicable_policy(environment):
    _, cdm, source = environment
    native(source, extra_native=None)
    clinical(environment)
    base(environment, doc="D1", body="合成补充正文", note=None)
    p = policy(
        shared_document_key_contract="synthetic-shared-key",
        equivalence_fields=(("note", "extra_native"),),
    )
    _, unknown = ready(environment, p)
    assert not unknown["rule_materials"]
    approved = replace(p, not_applicable_fields=(("note", "extra_native", "synthetic-NA"),))
    set_policy(cdm, approved)
    run_reconciliation(cdm, p.case_id, CONTRACT)
    result = read_manifest(cdm, p.case_id, CONTRACT)
    assert len(result["rule_materials"]) == 1
    assert {i["state"] for i in result["items"]} == {"EQUIVALENT_CONFIRMED"}
    assert unknown["policy_hash"] != result["policy_hash"]


def test_review_containment_preserves_bodies_and_withholds_supplement(environment):
    _, cdm, source = environment
    native(source, doc="M03", body="合成正文")
    clinical(environment)
    base(environment, doc="M01", body="合成正文及额外尾段")
    _, result = ready(environment)
    assert len(result["items"]) == 2 and len(result["rule_materials"]) == 1
    supplement = next(i for i in result["items"] if i["source_namespace"] == "clinical")
    assert supplement["state"] == "PENDING_RECONCILIATION"
    assert supplement["body"] == "合成正文" and supplement["related_versions"]


def test_review_completion_evidence_is_explicit_and_bound_to_actual_published_inputs(environment):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    p = policy()
    set_policy(cdm, p)
    poll_confirmed(ingest, cdm, p, CONTRACT)
    unknown = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert not unknown["rule_materials"]
    bad = complete_inspection(p, unknown["items"])["clinical"]
    bad["source_versions"] = []
    with pytest.raises(IngestError, match="material_completion_evidence_invalid"):
        set_coverage(cdm, p, "clinical", bad, clinical_contract=CONTRACT)
    _, confirmed = ready(environment, p)
    assert confirmed["rule_materials"]
    set_coverage(
        cdm,
        p,
        "clinical",
        {
            "state": "FAILED",
            "scope": "synthetic-scope",
            "observed_at": "2026-01-30T12:00:00+08:00",
        },
    )
    held = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert held["rule_materials"] == confirmed["rule_materials"]
    assert held["items"][0]["confirmation_retained"]
    base(environment, doc="NEW", body="合成新基础")
    old_proof = complete_inspection(p, confirmed["items"])["clinical"]
    with pytest.raises(IngestError, match="material_completion_inputs_not_current"):
        set_coverage(cdm, p, "clinical", old_proof, clinical_contract=CONTRACT)
    poll_confirmed(ingest, cdm, p, CONTRACT)
    result = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert len(result["rule_materials"]) == 2  # 独立可靠基础不因来源失败消失。
    assert confirmed["coverage"]["clinical"]["state"] == "COMPLETE"


def test_manifest_and_base_body_share_callers_readonly_repeatable_read_transaction(environment):
    _, cdm, _ = environment
    base(environment, body="合成旧基础正文")
    p, initial = ready(environment)
    with closing(psycopg2.connect(**cdm.connection_kwargs())) as c, c.cursor() as q:
        q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        q.execute("SET LOCAL statement_timeout='15s'")
        q.execute("SELECT record_content FROM cdm.daily_course_record")
        assert q.fetchone() == ("合成旧基础正文",)
        base(environment, body="合成新基础正文")  # 另一个连接已提交发布。
        manifest = read_manifest_in_transaction(cdm, c, p.case_id, CONTRACT)
        assert manifest["fresh"] and manifest["decision_id"] == initial["decision_id"]
        assert manifest["items"][0]["body"] == "合成旧基础正文"
        q.execute("SELECT record_content FROM cdm.daily_course_record")
        assert q.fetchone() == ("合成旧基础正文",)  # 入口未提交或回滚调用者事务。
        c.rollback()
    assert not read_manifest(cdm, p.case_id, CONTRACT)["fresh"]
    with closing(psycopg2.connect(**cdm.connection_kwargs())) as c:
        with pytest.raises(IngestError, match="material_capture_transaction_required"):
            read_manifest_in_transaction(cdm, c, p.case_id, CONTRACT)
        c.rollback()


def test_new_different_id_containment_cannot_reuse_prior_supplement_while_poll_is_pending(
    environment,
):
    ingest, cdm, source = environment
    native(source, doc="M03", body="合成正文")
    clinical(environment)
    p, initial = ready(environment)
    assert len(initial["rule_materials"]) == 1
    base(environment, doc="M01", body="合成正文及额外尾段")
    pending = read_manifest(cdm, p.case_id, CONTRACT)
    assert not pending["fresh"] and not pending["rule_materials"]
    poll_confirmed(ingest, cdm, p, CONTRACT)
    still_pending = read_manifest(cdm, p.case_id, CONTRACT)
    assert not still_pending["rule_materials"]
    final = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert len(final["rule_materials"]) == 1
    assert len(initial["rule_materials"]) == 1 and initial["items"][0]["confirmation"]


def test_coverage_roundtrip_and_new_confirmation_proof_have_stable_persistent_identities(
    environment,
):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    p = policy()
    set_policy(cdm, p)
    poll_confirmed(ingest, cdm, p, CONTRACT)
    unknown = {
        source_name: {
            "state": "UNKNOWN" if source_name == "cache" else "FAILED",
            "scope": "synthetic-fixed-scope",
            "observed_at": "2026-01-30T12:00:00+08:00",
        }
        for source_name in ("cache", "clinical")
    }

    def replay_unknown():
        for source_name, evidence in unknown.items():
            set_coverage(cdm, p, source_name, evidence)

    replay_unknown()
    initial = run_reconciliation(cdm, p.case_id, CONTRACT)
    _, confirmed = ready(environment, p)
    replay_unknown()
    held = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert held["input_hash"] != initial["input_hash"]
    assert held["items"][0]["confirmation_retained"]
    for _ in range(3):
        assert run_reconciliation(cdm, p.case_id, CONTRACT)["decision_id"] == held["decision_id"]
        assert read_manifest(cdm, p.case_id, CONTRACT)["fresh"]
    assert read(cdm, "SELECT count(*) FROM sync_material.decision") == [(3,)]
    proof = complete_inspection(p, held["items"])
    for source_name, evidence in proof.items():
        evidence.update(inspection_id="synthetic-second-proof", evidence_ref="synthetic-proof-2")
        set_coverage(cdm, p, source_name, evidence, clinical_contract=CONTRACT)
    second_confirmed = run_reconciliation(cdm, p.case_id, CONTRACT)
    replay_unknown()

    def crash(phase):
        if phase == "after_decision_commit":
            raise RuntimeError("synthetic-history-commit-disconnect")

    with pytest.raises(RuntimeError, match="synthetic-history-commit-disconnect"):
        run_reconciliation(cdm, p.case_id, CONTRACT, fault=crash)
    recovered = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert recovered["input_hash"] != held["input_hash"]
    assert recovered["items"][0]["confirmation"] == second_confirmed["items"][0]["confirmation"]
    assert read_manifest(cdm, p.case_id, CONTRACT)["fresh"]
    assert read(cdm, "SELECT count(*) FROM sync_material.decision") == [(5,)]
    assert pending_cases(cdm) == []
    assert initial["items"][0]["state"] == "PENDING_RECONCILIATION"
    assert (
        confirmed["items"][0]["confirmation"]["proof_hash"]
        != recovered["items"][0]["confirmation"]["proof_hash"]
    )


@pytest.mark.parametrize("clinical_value,expected", [(False, False), (0, True)])
def test_typed_required_field_survives_formal_publish_and_pg_readback(
    environment, clinical_value, expected
):
    _, _, source = environment
    # 仅合成源列：实际PG适配器返回JSON标量，保留数值与布尔的原类型。
    write(
        source,
        "ALTER TABLE public.daily_course_record ALTER COLUMN extra_native "
        "TYPE jsonb USING to_jsonb(extra_native)",
    )
    native(source, extra_native=Json(clinical_value))
    clinical(environment)
    base(environment, doc="D1", body="合成补充正文", note=0)
    p = policy(
        shared_document_key_contract="synthetic-shared-key",
        equivalence_fields=(("note", "extra_native"),),
    )
    _, result = ready(environment, p)
    cache_item = next(i for i in result["items"] if i["source_namespace"] == "cache")
    clinical_item = next(i for i in result["items"] if i["source_namespace"] == "clinical")
    assert type(cache_item["native_fields"]["note"]) is int
    assert type(clinical_item["native_fields"]["extra_native"]) is type(clinical_value)
    assert bool(result["rule_materials"]) == expected


def test_unconfirmed_lifecycle_retains_all_raw_rows_and_blocks_whole_publish(environment):
    ingest, cdm, source = environment
    write(
        source, "ALTER TABLE public.daily_course_record ADD COLUMN IF NOT EXISTS record_status text"
    )
    for i, status in enumerate((None, "删除", "", "SYNTHETIC_UNKNOWN")):
        native(source, doc=f"L{i}")
        write(
            source,
            "UPDATE public.daily_course_record SET record_status=%s WHERE document_id=%s",
            (status, f"L{i}"),
        )
    extracted = extract_clinical(source, ingest, CONTRACT, scoped(source))
    with pytest.raises(IngestError, match="clinical_record_status_semantics_unconfirmed"):
        publish_clinical(ingest, cdm, CONTRACT, scoped(source), extracted.batch_id, str(uuid4()))
    assert extracted.counts["fetched"] == 4
    assert read(ingest, "SELECT count(*) FROM sync_ops.clinical_observation") == [(4,)]
    payloads = read(
        ingest, "SELECT payload FROM cache_raw.source_record WHERE interface_name=%s", (INTERFACE,)
    )
    statuses = {}
    for (payload,) in payloads:
        original = json.loads(payload["source_payload"])
        statuses[payload["document_id"]] = original["values"][
            original["columns"].index("record_status")
        ]
    assert statuses == {"L0": None, "L1": "删除", "L2": "", "L3": "SYNTHETIC_UNKNOWN"}
    assert read(cdm, "SELECT count(*) FROM sync_material.clinical_daily_current") == [(0,)]
    assert read(cdm, "SELECT count(*) FROM sync_delivery.operation") == [(0,)]
    assert base(environment)[1].written == 1


def test_lifecycle_checks_frozen_batch_and_later_current_revision(environment):
    ingest, cdm, source = environment
    native(source)
    clean = extract_clinical(source, ingest, CONTRACT, scoped(source))
    write(source, "UPDATE public.daily_course_record SET record_status=%s", ("删除",))
    unknown = extract_clinical(source, ingest, CONTRACT, scoped(source))
    # publisher按批次键选择最新desired；不能只检查旧membership的NULL。
    with pytest.raises(IngestError, match="clinical_record_status_semantics_unconfirmed"):
        publish_clinical(ingest, cdm, CONTRACT, scoped(source), clean.batch_id, str(uuid4()))
    write(source, "UPDATE public.daily_course_record SET record_status=NULL")
    latest = extract_clinical(source, ingest, CONTRACT, scoped(source))
    with pytest.raises(IngestError, match="clinical_record_status_semantics_unconfirmed"):
        publish_clinical(ingest, cdm, CONTRACT, scoped(source), unknown.batch_id, str(uuid4()))
    published = publish_clinical(
        ingest, cdm, CONTRACT, scoped(source), latest.batch_id, str(uuid4())
    )
    assert published.written == 1
    assert read(ingest, "SELECT count(*) FROM sync_delivery.revision") == [(3,)]


def test_lifecycle_extract_lock_is_held_through_formal_publish(environment):
    from medqc_ingest.domain import advisory_lock_key

    ingest, cdm, source = environment
    native(source)
    extracted = extract_clinical(source, ingest, CONTRACT, scoped(source))
    checked = []
    lock = advisory_lock_key("extract:" + INTERFACE)

    def probe(phase):
        if phase == "before_cdm_commit":
            assert read(ingest, "SELECT pg_try_advisory_lock(%s)", (lock,)) == [(False,)]
            checked.append(phase)

    publish_clinical(
        ingest, cdm, CONTRACT, scoped(source), extracted.batch_id, str(uuid4()), fault=probe
    )
    assert checked == ["before_cdm_commit"]
    assert read(ingest, "SELECT pg_try_advisory_lock(%s)", (lock,)) == [(True,)]


def test_null_lifecycle_and_primary_status_are_not_rewritten_as_valid(environment):
    _, cdm, source = environment
    native(source, record_status=None, source_status=None)
    clinical(environment)
    _, result = ready(environment)
    item = result["items"][0]
    assert item["source_status"] is None
    assert item["native_fields"]["record_status"] is None
    assert item["field_availability"]["source_status"] == "UNCONFIRMED"
    assert read(cdm, "SELECT source_status FROM sync_material.clinical_daily_current") == [(None,)]


def test_blocked_publication_invalidates_new_tasks_but_preserves_history_and_base(environment):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    base(environment)
    p, before = ready(environment)
    frozen = json.dumps(before, ensure_ascii=False, sort_keys=True)
    old_decision = read(
        cdm,
        "SELECT result_json FROM sync_material.decision WHERE decision_id=%s",
        (before["decision_id"],),
    )[0][0]
    write(source, "UPDATE public.daily_course_record SET record_status=%s", ("删除",))
    extracted = extract_clinical(source, ingest, CONTRACT, scoped(source))
    with pytest.raises(IngestError, match="clinical_record_status_semantics_unconfirmed"):
        publish_clinical(ingest, cdm, CONTRACT, scoped(source), extracted.batch_id, str(uuid4()))
    # 新任务在publish返回受阻时就能看到降级，不依赖业务读取ingest。
    immediate = read_manifest(cdm, p.case_id, CONTRACT)
    assert not immediate["fresh"]
    assert immediate["coverage"]["clinical"]["state"] == "PARTIAL"
    poll_confirmed(ingest, cdm, p, CONTRACT)
    after = read_manifest(cdm, p.case_id, CONTRACT)
    assert not after["fresh"]
    assert all(not i["rule_usable"] for i in after["items"] if i["source_namespace"] == "clinical")
    assert any(i["rule_usable"] for i in after["items"] if i["source_namespace"] == "cache")
    result = run_reconciliation(cdm, p.case_id, CONTRACT)
    assert all(not i["rule_usable"] for i in result["items"] if i["source_namespace"] == "clinical")
    assert len(result["rule_materials"]) == 1
    assert result["decision_id"] != before["decision_id"]
    for _ in range(2):
        poll_confirmed(ingest, cdm, p, CONTRACT)
        assert run_reconciliation(cdm, p.case_id, CONTRACT)["decision_id"] == result["decision_id"]
    assert read(
        cdm,
        "SELECT result_json FROM sync_material.decision WHERE decision_id=%s",
        (before["decision_id"],),
    ) == [(old_decision,)]
    assert json.dumps(before, ensure_ascii=False, sort_keys=True) == frozen
    assert read(cdm, "SELECT count(*) FROM sync_material.clinical_daily_current") == [(1,)]


def test_lost_health_notification_recovers_from_durable_capture_and_is_idempotent(environment):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    base(environment)
    p, before = ready(environment)
    write(source, "UPDATE public.daily_course_record SET record_status=%s", ("删除",))
    extracted = extract_clinical(source, ingest, CONTRACT, scoped(source))

    def crash(phase):
        if phase == "before_clinical_health_commit":
            raise RuntimeError("synthetic-health-notification-disconnect")

    with pytest.raises(RuntimeError, match="synthetic-health-notification-disconnect"):
        publish_clinical(
            ingest, cdm, CONTRACT, scoped(source), extracted.batch_id, str(uuid4()), fault=crash
        )
    # 不宣称两库原子：未提交通知前CDM尚无该事实；显式poll从持久raw恢复，不重抽源。
    assert read_manifest(cdm, p.case_id, CONTRACT)["fresh"]
    poll_confirmed(ingest, cdm, p, CONTRACT)
    recovered = read_manifest(cdm, p.case_id, CONTRACT)
    assert not recovered["fresh"]
    assert len(recovered["rule_materials"]) == 1
    health = recovered["coverage"]["clinical"]["publication_health"]
    poll_confirmed(ingest, cdm, p, CONTRACT)
    assert (
        read_manifest(cdm, p.case_id, CONTRACT)["coverage"]["clinical"]["publication_health"]
        == health
    )
    assert read(cdm, "SELECT count(*) FROM sync_material.document_version") == [(2,)]
    assert before["coverage"]["clinical"]["state"] == "COMPLETE"


def test_recovered_publication_requires_new_completion_evidence(environment):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    p, before = ready(environment)
    stale_proof = complete_inspection(p, before["items"])["clinical"]
    write(source, "UPDATE public.daily_course_record SET record_status=%s", ("删除",))
    extracted = extract_clinical(source, ingest, CONTRACT, scoped(source))
    with pytest.raises(IngestError, match="clinical_record_status_semantics_unconfirmed"):
        publish_clinical(ingest, cdm, CONTRACT, scoped(source), extracted.batch_id, str(uuid4()))
    with pytest.raises(IngestError, match="clinical_publication_not_ready"):
        set_coverage(cdm, p, "clinical", stale_proof, clinical_contract=CONTRACT)
    # 普通UNKNOWN更新不能擦掉阻断。
    set_coverage(
        cdm,
        p,
        "clinical",
        {"state": "UNKNOWN", "scope": "synthetic", "observed_at": "2026-01-30T12:00:00+08:00"},
    )
    assert not read_manifest(cdm, p.case_id, CONTRACT)["items"][0]["rule_usable"]
    write(source, "UPDATE public.daily_course_record SET record_status=NULL")
    clinical(environment)
    poll_confirmed(ingest, cdm, p, CONTRACT)
    observed = read_manifest(cdm, p.case_id, CONTRACT)
    health = observed["coverage"]["clinical"]["publication_health"]
    assert health["state"] == "READY_FOR_INSPECTION" and health["requires_reconfirmation"]
    assert observed["coverage"]["clinical"]["state"] != "COMPLETE"
    run_reconciliation(cdm, p.case_id, CONTRACT)
    assert not read_manifest(cdm, p.case_id, CONTRACT)["rule_materials"]
    with pytest.raises(IngestError, match="clinical_publication_reconfirmation_required"):
        set_coverage(cdm, p, "clinical", stale_proof, clinical_contract=CONTRACT)
    _, confirmed = ready(environment, p)
    assert confirmed["fresh"] and len(confirmed["rule_materials"]) == 1
    assert not confirmed["coverage"]["clinical"]["publication_health"]["requires_reconfirmation"]
    poll_confirmed(ingest, cdm, p, CONTRACT)
    assert read_manifest(cdm, p.case_id, CONTRACT)["fresh"]
    assert before["coverage"]["clinical"]["state"] == "COMPLETE"


def test_whole_blocked_batch_degrades_only_its_bound_cases(environment):
    ingest, cdm, source = environment
    cases = (("NATIVE", "00001", "0002"), ("NATIVE", "00003", "0004"))
    native(source)
    native(source, patient_id="00003", visit_id="0004")
    combined = scoped(source, native_cases=cases)
    batch = extract_clinical(source, ingest, CONTRACT, combined)
    publish_clinical(ingest, cdm, CONTRACT, combined, batch.batch_id, str(uuid4()))
    p1, before = ready(environment)
    p2 = policy(
        canonical_case=("ORG", "P2", "V2"),
        native_cases=(("cache", *cases[1]), ("clinical", *cases[1])),
        clinical_type_approvals=(
            (
                json.dumps([*cases[1], "D1"], separators=(",", ":")),
                "daily_course_record",
                "synthetic-type",
            ),
        ),
    )
    ready(environment, p2)
    unrelated = policy(
        canonical_case=("ORG", "OTHER", "VISIT"),
        native_cases=(("cache", "OTHER", "P", "V"), ("clinical", "OTHER", "P", "V")),
        clinical_type_approvals=(),
    )
    _, untouched = ready(environment, unrelated)
    write(
        source,
        "UPDATE public.daily_course_record SET record_status='删除' WHERE patient_id='00003'",
    )
    batch = extract_clinical(source, ingest, CONTRACT, combined)
    with pytest.raises(IngestError, match="clinical_record_status_semantics_unconfirmed"):
        publish_clinical(ingest, cdm, CONTRACT, combined, batch.batch_id, str(uuid4()))
    for p in (p1, p2):
        current = read_manifest(cdm, p.case_id, CONTRACT)
        assert not current["fresh"]
        assert current["coverage"]["clinical"]["publication_health"]["requires_reconfirmation"]
    assert read_manifest(cdm, unrelated.case_id, CONTRACT) == untouched
    assert before["coverage"]["clinical"]["state"] == "COMPLETE"


class FailedAfterCapture(FixedSource):
    def __init__(self, audit, capture_scope):
        super().__init__([])
        self.audit, self.capture_scope = audit, capture_scope

    def query(self, spec, arguments):
        self.audit.capture_metadata(CONTRACT, self.capture_scope)
        return super().query(spec, arguments)

    def fetchmany(self, size):
        raise IngestError("source_query_error", "synthetic_failure_after_capture")


def failed_capture(environment):
    ingest, _, source = environment
    capture_scope = scoped(source)
    with pytest.raises(IngestError, match="synthetic_failure_after_capture"):
        extract_clinical(
            source,
            ingest,
            CONTRACT,
            capture_scope,
            source_factory=lambda audit: FailedAfterCapture(audit, capture_scope),
        )


def test_later_failed_capture_cannot_hide_lost_whole_batch_blockage(environment):
    ingest, cdm, source = environment
    native(source)
    native(source, patient_id="00003", visit_id="0004")
    combined = scoped(
        source, native_cases=(("NATIVE", "00001", "0002"), ("NATIVE", "00003", "0004"))
    )
    batch = extract_clinical(source, ingest, CONTRACT, combined)
    publish_clinical(ingest, cdm, CONTRACT, combined, batch.batch_id, str(uuid4()))
    p, _ = ready(environment)
    write(
        source,
        "UPDATE public.daily_course_record SET record_status='删除' WHERE patient_id='00003'",
    )
    batch = extract_clinical(source, ingest, CONTRACT, combined)

    def crash(phase):
        if phase == "before_clinical_health_commit":
            raise RuntimeError("synthetic-notification-lost")

    with pytest.raises(RuntimeError, match="synthetic-notification-lost"):
        publish_clinical(ingest, cdm, CONTRACT, combined, batch.batch_id, str(uuid4()), fault=crash)
    failed_capture(environment)
    poll_confirmed(ingest, cdm, p, CONTRACT)
    after = read_manifest(cdm, p.case_id, CONTRACT)
    assert not after["fresh"]
    assert not after["rule_materials"]
    assert after["coverage"]["clinical"]["publication_health"]["state"] == "BLOCKED"


def test_same_revision_failed_capture_does_not_revoke_reconfirmed_material(environment):
    ingest, cdm, source = environment
    native(source)
    clinical(environment)
    p, _ = ready(environment)
    write(source, "UPDATE public.daily_course_record SET record_status='删除'")
    batch = extract_clinical(source, ingest, CONTRACT, scoped(source))
    with pytest.raises(IngestError, match="clinical_record_status_semantics_unconfirmed"):
        publish_clinical(ingest, cdm, CONTRACT, scoped(source), batch.batch_id, str(uuid4()))
    write(source, "UPDATE public.daily_course_record SET record_status=NULL")
    clinical(environment)
    _, confirmed = ready(environment, p)
    assert len(confirmed["rule_materials"]) == 1
    failed_capture(environment)
    poll_confirmed(ingest, cdm, p, CONTRACT)
    after = read_manifest(cdm, p.case_id, CONTRACT)
    assert after == confirmed
