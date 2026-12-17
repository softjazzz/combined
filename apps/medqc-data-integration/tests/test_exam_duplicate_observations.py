"""检查报告真实抽取入口；仅合成数据，不连接医院环境。"""

from datetime import datetime, timedelta, timezone

import pytest
from test_service import FakeIngestRepository, FakeSourceCursor

from medqc_ingest.domain import IngestError, RunMode, resolve_interface
from medqc_ingest.service import ExtractService

SPEC = resolve_interface("web.exam_item_report")
START = datetime(2026, 11, 6, tzinfo=timezone(timedelta(hours=8)))


def payload(**changes):
    values = dict.fromkeys(SPEC.source_columns)
    values.update(dict.fromkeys(SPEC.key_fields, "synthetic-001"))
    values.update(
        impression="合成所见",
        report_datetime="2026-11-06T08:00:00",
        last_modified_datetime="2026-11-06T09:00:00",
        update_time="2026-11-06T09:00:01",
        mage_id="opaque-a",
    )
    values.update(changes)
    return values


class Source:
    def __init__(self, payloads):
        self.cursor = FakeSourceCursor(
            [[tuple(p[c] for c in SPEC.source_columns)] for p in payloads], SPEC.source_columns
        )
        self.calls = 0

    def open(self):
        pass

    def query(self, spec, arguments):
        self.calls += 1
        assert spec.name == SPEC.name and arguments == ("2026-11-06",) * 2
        return self.cursor

    def close(self):
        pass


class Repository(FakeIngestRepository):
    def __init__(self):
        super().__init__()
        self.observations = []
        self.selections = []
        self.fully_read = False

    def begin_exam_capture(self, batch_id, schema, columns):
        self.calls.append("capture_started")

    def append_exam_observations(self, batch_id, ordinal, payloads):
        assert ordinal == len(self.observations) + 1
        self.observations.extend(payloads)

    def complete_exam_capture(self, batch_id, count):
        assert count == len(self.observations)
        self.fully_read = True

    def write_exam_selection(self, batch_id, selection):
        self.selections.extend(selection)


def run(payloads, repository=None, mode=RunMode.REPLAY):
    source = Source(payloads)
    result = ExtractService(lambda: source, repository, 1).run(
        SPEC, "2026-11-06", mode, START, START + timedelta(days=1)
    )
    return result, source


def test_cross_chunk_duplicate_preserves_all_rows_and_selects_actual_dominant_row():
    old = payload()
    new = payload(
        mage_id="opaque-b",
        last_modified_datetime="2026-11-06T10:00:00",
        update_time="2026-11-06T10:00:01",
    )
    repo = Repository()
    result, source = run([new, old], repo)
    assert source.calls == 1 and source.cursor.closed
    assert repo.observations == [new, old] and repo.fully_read
    assert len(repo.rows) == 1 and repo.rows[0].payload == new
    assert repo.selections[0].ordinal == 1
    assert result.counts == {
        "fetched": 2,
        "inserted": 1,
        "updated": 0,
        "unchanged": 0,
        "canonical": 1,
        "duplicate_observations": 1,
    }


@pytest.mark.parametrize(
    "field,value",
    [
        ("impression", "不同所见"),
        ("report_status", "changed"),
        ("report_datetime", "2026-11-06T08:01:00"),
        ("item_name", "不同项目"),
    ],
)
def test_clinical_conflict_rolls_back_canonical_but_retains_complete_capture(field, value):
    repo = Repository()
    with pytest.raises(IngestError, match="exam_duplicate_clinical_conflict"):
        run([payload(), payload(**{field: value}), payload(exam_id="other")], repo)
    assert len(repo.observations) == 3 and repo.fully_read
    assert not repo.rows and not repo.selections and "rollback_data" in repo.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"mage_id": "other"},
        {"last_modified_datetime": "2026-11-06T10:00:00", "update_time": "2026-11-06T08:00:00"},
        {"last_modified_datetime": None},
        {"last_modified_datetime": "1840-12-31T00:00:00"},
        {"last_modified_datetime": "not-a-date"},
        {"last_modified_datetime": "2026-11-06"},
    ],
)
def test_ambiguous_version_is_rejected_without_losing_capture(changes):
    repo = Repository()
    with pytest.raises(IngestError, match="exam_duplicate_order_unproven"):
        run([payload(), payload(**changes)], repo)
    assert len(repo.observations) == 2 and repo.fully_read
    assert not repo.rows


def test_exact_duplicate_needs_no_timestamp_and_dry_never_opens_pg():
    row = payload(last_modified_datetime=None, update_time=None)
    repo = Repository()
    result, _ = run([row, row], repo)
    assert len(repo.observations) == 2 and len(repo.rows) == 1
    assert result.counts["duplicate_observations"] == 1
    unused = Repository()
    dry, _ = run([row, row], unused, RunMode.DRY)
    assert dry.counts["fetched"] == 2 and not unused.calls


def test_order_independent_even_when_later_row_dominates_crossed_candidates():
    from itertools import permutations

    rows = [
        payload(),
        payload(last_modified_datetime="2026-11-06T08:00:00", update_time="2026-11-06T10:00:00"),
        payload(last_modified_datetime="2026-11-06T11:00:00", update_time="2026-11-06T11:00:00"),
    ]
    for ordered in permutations(rows):
        repo = Repository()
        run(ordered, repo)
        assert repo.rows[0].payload == rows[2]


def test_count_whitelist_and_http_projection_preserve_observation_counts():
    from medqc_ingest.control.api import public_unit
    from medqc_ingest.control.memory import safe_result as stored
    from medqc_ingest.control.runner import safe_result as executed

    result, _ = run([payload(), payload()], Repository())
    controlled = executed({"counts": result.counts})
    assert public_unit({"result": stored(controlled)})["result"] == controlled


def test_timezone_normalization_and_payload_fields_not_in_whitelist_are_strict():
    from medqc_ingest.domain import build_records
    from medqc_ingest.exam_duplicates import ExamObservations

    repo = Repository()
    new = payload(last_modified_datetime="2026-11-06T02:00:00Z", update_time="2026-11-06T02:00:01Z")
    run([new, payload()], repo)
    assert repo.rows[0].payload == new
    # 未来增加未映射列时也不能悄悄忽略其差异。
    rows = [dict(payload(), future_raw_column="A"), dict(payload(), future_raw_column="B")]
    columns = tuple(rows[0])
    observations = ExamObservations()
    observations.extend(
        build_records(columns, [tuple(r[c] for c in columns) for r in rows], SPEC.key_fields)
    )
    with pytest.raises(IngestError, match="exam_duplicate_clinical_conflict"):
        observations.resolve()
