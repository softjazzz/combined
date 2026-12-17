"""合成PG16定向验证：逐记录HOLD、投递、同事务取材与旧快照不变。"""

import json
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import psycopg2
import pytest
from test_clinical_daily_postgres import read
from test_clinical_primary import policy
from test_clinical_primary_postgres import cache
from test_clinical_primary_postgres import environment as environment  # noqa: F401
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401
from test_frozen_replay_postgres import extraction, synthetic_native

from medqc_ingest import primary_store
from medqc_ingest.clinical_daily import publish_clinical
from medqc_ingest.domain import IngestError
from medqc_ingest.frozen_replay import ClinicalFrozenSource, FrozenRows
from medqc_ingest.record_lifecycle import record_contracts


def contracts(approve=True):
    return {
        k: replace(c, lifecycle_approvals=(("is_deleted", '"0"', "USABLE", "SYNTHETIC_ONLY"),))
        if approve
        else c
        for k, c in record_contracts().items()
    }


def frozen(c, docs):
    rows = []
    for doc, body, flag, status in docs:
        row = list(synthetic_native(c, body=body, flag=flag, status=status).rows[0])
        row[c.columns.index("document_id")] = doc
        rows.append(tuple(row))
    return FrozenRows(c.columns, tuple(rows), "0" * 64, "SYNTHETIC_RECORD_LIFECYCLE")


def capture(settings, cs):
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as conn:
        with conn.cursor() as q:
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result = primary_store.read_in_transaction(conn, policy(), cs)
        conn.rollback()
        return result


def publish(settings, c, batch, scope, operation=None):
    return publish_clinical(
        settings[0], settings[1], c, scope, batch.batch_id, operation or str(uuid4())
    )


def bydoc(result):
    return {i["association_key"][-1]: i for i in result["items"]}


def test_29_usable_one_deleted_hold_all_30_retained_and_idempotent(environment):  # noqa: F811
    cs = contracts()
    c = cs["daily_course_record"]
    cache(environment, c.table, doc="D29", body="同号旧Caché不可绕过")
    cache(environment, c.table, doc="CACHE_ONLY", body="独立可靠Caché")
    f = frozen(
        c,
        [
            (f"D{i}", f"合成正文{i}", "1" if i == 29 else "0", "删除" if i == 29 else None)
            for i in range(30)
        ],
    )
    execution = str(uuid4())
    batch, scope = extraction(environment, c, f, execution)
    assert extraction(environment, c, f, execution)[0].batch_id == batch.batch_id
    operation = str(uuid4())
    assert publish(environment, c, batch, scope, operation).written == 30
    assert publish(environment, c, batch, scope, operation).written == 30
    assert read(environment[0], "SELECT count(*) FROM sync_ops.clinical_observation") == [(30,)]
    assert read(environment[1], "SELECT count(*) FROM sync_material.clinical_daily_current") == [
        (30,)
    ]
    result = primary_store.poll(environment[0], environment[1], policy(), cs)
    clinical = [v for v in result["materials"] if v["source_namespace"] == "clinical"]
    assert len(clinical) == 30
    assert sum(v["lifecycle_admission"]["action"] == "USABLE" for v in clinical) == 29
    assert sum(v["lifecycle_admission"]["action"] == "HOLD" for v in clinical) == 1
    (held,) = (v for v in clinical if v["lifecycle_admission"]["action"] == "HOLD")
    assert held["lifecycle_admission"]["reasons"] == ["IS_DELETED_APPROVED_HOLD"]
    assert bydoc(result)["D29"]["selected_version"] is None
    assert bydoc(result)["CACHE_ONLY"]["selection_reason"] == "CACHE_FALLBACK"
    assert sum(i["selection_reason"] == "CLINICAL_PRIMARY" for i in result["items"]) == 29
    assert result == capture(environment, cs)
    assert result["coverage"][c.table]["record_lifecycle"]["held"] == 1


@pytest.mark.parametrize("kind", ["daily_course_record", "surgery_record"])
def test_all_unknown_publish_complete_versions_all_held(environment, kind):  # noqa: F811
    cs = contracts(False)
    c = cs[kind]
    f = frozen(c, [("D1", "未知状态仍保留完整正文", "0", None)])
    batch, scope = extraction(environment, c, f)
    assert publish(environment, c, batch, scope).written == 1
    result = primary_store.poll(environment[0], environment[1], policy(), cs)
    assert len(result["materials"]) == 1
    assert result["materials"][0]["body"] == "未知状态仍保留完整正文"
    assert result["materials"][0]["lifecycle_admission"]["action"] == "HOLD"
    assert result["items"][0]["selected_version"] is None
    assert result == capture(environment, cs)


def test_new_hold_blocks_old_before_publish_before_poll_replay_and_snapshot_unchanged(environment):  # noqa: F811
    cs = contracts()
    c = cs["daily_course_record"]
    cache(environment, c.table, body="同号Caché旧版")
    first = frozen(c, [("D1", "原始可用版", "0", None), ("D2", "其他记录正常", "0", None)])
    execution, operation = str(uuid4()), str(uuid4())
    batch, scope = extraction(environment, c, first, execution)
    publish(environment, c, batch, scope, operation)
    old = primary_store.poll(environment[0], environment[1], policy(), cs)
    old_copy = json.loads(json.dumps(old))
    newer = frozen(
        c, [("D1", "后续删除版仍完整保留", "1", "删除"), ("D2", "其他记录正常", "0", None)]
    )
    changed, changed_scope = extraction(environment, c, newer)
    assert bydoc(capture(environment, cs))["D1"]["selected_version"] is None
    publish(environment, c, changed, changed_scope)
    before_poll = capture(environment, cs)
    assert bydoc(before_poll)["D1"]["selected_version"] is None
    assert bydoc(before_poll)["D2"]["selection_reason"] == "CLINICAL_PRIMARY"
    current = primary_store.poll(environment[0], environment[1], policy(), cs)
    assert bydoc(current)["D1"]["selected_version"] is None
    extraction(environment, c, first, execution)
    publish(environment, c, batch, scope, operation)
    assert bydoc(capture(environment, cs))["D1"]["selected_version"] is None
    recovered, recovered_scope = extraction(
        environment,
        c,
        frozen(c, [("D1", "明确恢复的新版本", "0", None), ("D2", "其他记录正常", "0", None)]),
    )
    publish(environment, c, recovered, recovered_scope)
    final = primary_store.poll(environment[0], environment[1], policy(), cs)
    assert bydoc(final)["D1"]["selection_reason"] == "CLINICAL_PRIMARY"
    assert read(
        environment[1],
        "SELECT result_json FROM sync_material.primary_manifest WHERE selection_id=%s",
        (old["selection_id"],),
    ) == [(old_copy,)]
    assert old == old_copy


def test_failed_new_attempt_preserves_unpublished_hold_marker(environment):  # noqa: F811
    cs = contracts()
    c = cs["daily_course_record"]
    cache(environment, c.table)
    batch, scope = extraction(environment, c, frozen(c, [("D1", "可用旧版", "0", None)]))
    publish(environment, c, batch, scope)
    primary_store.poll(environment[0], environment[1], policy(), cs)
    extraction(environment, c, frozen(c, [("D1", "待核新版本", "1", "删除")]))
    assert bydoc(capture(environment, cs))["D1"]["selected_version"] is None

    def fail(_audit):
        raise IngestError("source_query_error", "SYNTHETIC_FAILURE")

    with pytest.raises(IngestError, match="SYNTHETIC_FAILURE"):
        primary_store.extract(
            environment[2], environment[0], environment[1], c, scope, source_factory=fail
        )
    assert bydoc(capture(environment, cs))["D1"]["selected_version"] is None
    extraction(environment, c, frozen(c, []))
    assert bydoc(capture(environment, cs))["D1"]["selected_version"] is None


def test_capture_commit_fault_cannot_use_old_linked_cache(environment):  # noqa: F811
    cs = contracts()
    c = cs["daily_course_record"]
    cache(environment, c.table)
    batch, scope = extraction(environment, c, frozen(c, [("D1", "旧可用版", "0", None)]))
    publish(environment, c, batch, scope)
    primary_store.poll(environment[0], environment[1], policy(), cs)
    changed = frozen(c, [("D1", "已提交待核版", "1", "删除")])

    def fail(stage):
        assert stage == "after_extract_committed"
        raise IngestError("source_query_error", "SYNTHETIC_AFTER_COMMIT")

    with pytest.raises(IngestError, match="SYNTHETIC_AFTER_COMMIT"):
        primary_store.extract(
            environment[2],
            environment[0],
            environment[1],
            c,
            scope,
            source_factory=lambda audit: ClinicalFrozenSource(changed, c, scope, audit),
            fault=fail,
        )
    assert read(
        environment[0],
        "SELECT count(*) FROM sync_delivery.revision WHERE interface_name=%s",
        (c.spec.name,),
    ) == [(2,)]
    assert bydoc(capture(environment, cs))["D1"]["selected_version"] is None


def test_missing_known_hold_does_not_block_normal_sibling(environment):  # noqa: F811
    cs = contracts()
    c = cs["daily_course_record"]
    first = frozen(c, [("D1", "HOLD原文", "1", "删除"), ("D2", "正常原文", "0", None)])
    batch, scope = extraction(environment, c, first)
    publish(environment, c, batch, scope)
    primary_store.poll(environment[0], environment[1], policy(), cs)
    only_normal = frozen(c, [("D2", "正常原文", "0", None)])
    latest, scope = extraction(environment, c, only_normal)
    publish(environment, c, latest, scope)
    result = primary_store.poll(environment[0], environment[1], policy(), cs)
    assert bydoc(result)["D1"]["selected_version"] is None
    assert bydoc(result)["D2"]["selection_reason"] == "CLINICAL_PRIMARY"
    # 新HOLD已在ingest提交但未投递，之后又漏返；不能拖正常兄弟或复活旧版。
    extraction(
        environment,
        c,
        frozen(c, [("D1", "HOLD后续修订", "1", "删除"), ("D2", "正常原文", "0", None)]),
    )
    latest, scope = extraction(environment, c, only_normal)
    publish(environment, c, latest, scope)
    result = primary_store.poll(environment[0], environment[1], policy(), cs)
    assert bydoc(result)["D1"]["selected_version"] is None
    assert bydoc(result)["D2"]["selection_reason"] == "CLINICAL_PRIMARY"
    assert result["coverage"][c.table]["coverage"] == "OBSERVED_WITH_HELD_UNPUBLISHED"
