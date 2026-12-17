"""仅使用合成源与临时PG。跨块末行冲突不得误写首行。"""

import pytest
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401
from test_exam_duplicate_postgres import exam_db, extract, payload, publish, scalar  # noqa: F401
from test_phase1_postgres import prepare, read, row, send

from medqc_ingest.control.runner import _has_order_review, safe_result
from medqc_ingest.repositories.postgres import PostgresIngestRepository


def test_report_split(exam_db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(PostgresIngestRepository, "review_enabled", True, raising=False)
    rows = [payload(), payload(exam_id="other"), payload(impression="changed")]
    result = extract(exam_db, rows)
    assert result.counts["review_rows"] == 2
    assert _has_order_review(safe_result({"counts": result.counts}))
    assert publish(exam_db, result.batch_id).written == 1
    assert scalar(exam_db[1], "SELECT exam_id FROM cdm.exam_item_report") == "other"
    assert scalar(exam_db[0], "SELECT count(*) FROM cache_raw.replay_review") == 2
    result = extract(exam_db, [payload(exam_id="other", impression="old"), payload(exam_id="new")])
    assert result.counts["review_rows"] == 1
    assert publish(exam_db, result.batch_id).written == 1
    assert scalar(exam_db[1], "SELECT count(*) FROM cdm.exam_item_report") == 2


@pytest.mark.parametrize(
    "name",
    [
        "labtest_master",
        "labtest_item",
        "labtest_item_report",
        "inpat_drug_order",
        "inpat_nondrug_order",
    ],
)
def test_duplicate_no_first_wins(databases, name, monkeypatch):  # noqa: F811
    monkeypatch.setattr(PostgresIngestRepository, "review_enabled", True, raising=False)
    settings, _ = databases
    spec = prepare(settings, name)
    total = 787 if name == "labtest_master" else 25
    data = [row(spec, visit_id=str(i)) for i in range(total + 1)]
    data.append(
        dict(data[0], update_time="2025-12-15 01:01:01") if "update_time" in data[0] else data[0]
    )
    result, published = send(settings, spec, data)
    assert result.counts["review_rows"] == 2
    assert result.counts["review_keys"] == 1
    assert result.counts["fetched"] == total + 2
    assert published.written == total
    assert read(settings[1], f"SELECT count(*) FROM cdm.{name} WHERE visit_id='0'") == [(0,)]
    assert read(settings[0], "SELECT count(*) FROM cache_raw.replay_review") == [(2,)]
    again, pub = send(settings, spec, data[::-1])
    assert again.counts["unchanged"] == total and pub.written == 0
    assert read(settings[0], "SELECT count(*) FROM sync_ops.sync_checkpoint") == [(0,)]
