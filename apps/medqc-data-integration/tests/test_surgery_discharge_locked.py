import pytest

from medqc_ingest import surgery_discharge_locked as locked
from medqc_ingest import surgery_standard as standard
from medqc_ingest.domain import IngestError


def test_scope_keeps_leading_zero_and_refuses_drift(monkeypatch):
    from hashlib import sha256
    from uuid import UUID

    rows = [
        ",".join(
            (
                "surgery_record",
                "H",
                "0001",
                str(i),
                f"doc{i}",
                str(UUID(int=1)),
                f"{i:064x}",
                "15",
                "3",
                "588",
                "a" * 64,
                "b" * 64,
                "b" * 64,
                "1",
                "1",
                "missing",
            )
        )
        for i in range(6)
    ]

    def parse(lines):
        raw = (",".join(locked.FIELDS) + "\n" + "\n".join(lines)).encode()
        return locked.parse_scope(raw, sha256(raw).hexdigest())

    assert parse(rows)[0].keys == ("H", "0001", "0", "doc0")
    raw = (",".join(locked.FIELDS) + "\n" + "\n".join(rows)).encode()
    monkeypatch.setattr(locked, "SCOPE_SHA", sha256(raw).hexdigest())
    ordinals, subset = locked.selected_items(raw, matched_four=True)
    assert ordinals == [3, 4, 5, 6]
    assert [item.keys[-1] for item in subset] == ["doc2", "doc3", "doc4", "doc5"]
    assert len(locked.selected_items(raw, matched_four=False)[1]) == 6
    with pytest.raises(IngestError, match="surgery_scope_hash"):
        locked.selected_items(raw.replace(b"doc0", b"edit"), matched_four=True)
    with pytest.raises(IngestError):
        parse(rows[:-1] + rows[:1])
    with pytest.raises(IngestError):
        locked.parse_scope(b"bad", "0" * 64)


def test_insert_only_rejects_withdrawal_before_sql():
    assert standard._sync_row(None, (), "", "", 1, None, insert_only=True) == "conflict"


def test_diagnostic_same_instant_requires_two_offset_datetimes():
    def ts(iso):
        return {"$type": "datetime", "iso": iso}

    assert locked.same_instant(ts("2026-12-03T09:00:00+08:00"), ts("2026-12-03T01:00:00+00:00"))
    assert not locked.same_instant(ts("2026-12-03T09:00:00"), ts("2026-12-03T09:00:00+08:00"))
    assert not locked.same_instant("2026-12-03", None)
