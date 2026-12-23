"""独立验证双钟接口的 Raw 防清空及目标条件写，不依赖投影前清洗。"""

from hashlib import sha256

import pytest
from test_supply_dual_pg import (  # noqa: F401
    T2,
    T3,
    case,
    databases,
    extract,
    item,
    publish,
    read,
    state,
    synthetic_pg,
    write,
)  # noqa: F401

# 按码点独立列举，不从被测实现生成预期结果。
SPACES = [chr(i) for i in range(0x110000) if chr(i).isspace()]
EMPTY = [None, "", "\r\n", *SPACES, "".join(SPACES)]
TEXT = [
    "\u2002中文\u202f",
    "\t English \n",
    "段落 \r\n下一行\n" * 600,
    "±µ×^||💊",
    "\u200b",
    "\u2060",
    "\ufeff",
]


def field(context):
    return "record_content" if context[2].name == "web.labtest_master" else "anesthesia_method"


def values(context, data, stamp):
    return [
        dict(item(context, stamp, stamp, key=str(n)), **{field(context): value})
        for n, value in enumerate(data)
    ]


def check_values(context, expected, raw):
    i, c, spec = context
    col = field(context)
    key = spec.key_fields[-1]
    if raw:
        rows = read(i, f"SELECT payload->>'{key}',payload->>'{col}' FROM cache_raw.source_record")
    else:
        rows = read(c, f"SELECT {key},{col} FROM {spec.publish_target}")
    assert len(rows) == len(expected)
    assert dict(rows) == {str(n): value for n, value in enumerate(expected)}


def history(i):
    return read(i, "SELECT row_hash FROM cache_raw.source_record_version ORDER BY row_hash")


def pending(i):
    return read(i, "SELECT desired,acknowledged FROM sync_delivery.pending ORDER BY desired")


@pytest.mark.parametrize("target", [False, True], ids=["raw", "cdm"])
def test_blank(case, target):  # noqa: F811
    i, c, spec = case
    n = len(EMPTY)
    original = ["active"] * n
    first = values(case, [None] * n if target else original, "2025-12-15 11:00:00")
    assert publish(case, extract(case, first)).written == n
    if target:
        write(c, f"UPDATE {spec.publish_target} SET {field(case)}='active'")
    before = state(case)
    versions = history(i)
    queue = pending(i)
    day = "2025-12-16"
    r = extract(case, values(case, EMPTY, T2), day)
    assert r.counts["updated"] == (n if target else 0)
    assert r.checkpoint_state == ("advanced" if target else "held")
    p = publish(case, r, day)
    assert p.selected == p.written == 0
    assert (p.diagnosis_counts if target else r.counts)["review_rows"] == n
    assert read(
        c, "SELECT count(*) FROM sync_delivery.operation WHERE selected=0 AND written=0"
    ) == [(1,)]
    reason = "supply_version_target" if target else "dual_clear"
    assert read(i, "SELECT reason,count(*) FROM cache_raw.replay_review GROUP BY reason") == [
        (reason, n)
    ]
    after = state(case)
    assert after[2:6] == before[2:6]
    check_values(case, original, False)
    check_values(case, EMPTY if target else original, True)
    if target:
        assert len(history(i)) == 2 * n
        assert after[6] != before[6]
        assert len(pending(i)) == n and all(a > b for a, b in pending(i))
    else:
        assert after == before and history(i) == versions and pending(i) == queue
    print("BLOCK", spec.name, reason, n, r.checkpoint_state, p.selected, p.written)
    fresh = values(case, ["restored"] * n, T3)
    assert publish(case, extract(case, fresh, day), day).written == n
    check_values(case, ["restored"] * n, False)
    assert all(a == b for a, b in pending(i))


def test_preserved(case):  # noqa: F811
    n = len(TEXT)
    assert (
        publish(case, extract(case, values(case, ["active"] * n, "2025-12-15 11:00:00"))).written
        == n
    )
    r = extract(case, values(case, TEXT, T2))
    assert publish(case, r).written == n
    for raw in (True, False):
        check_values(case, TEXT, raw)
    for index, text in enumerate(TEXT):
        print("EXACT", case[2].name, index, len(text), sha256(text.encode()).hexdigest())


@pytest.mark.parametrize("target", [False, True], ids=["raw", "cdm"])
@pytest.mark.parametrize("reverse", [False, True])
def test_blank_mix(case, target, reverse):  # noqa: F811
    i, c, spec = case
    initial = values(case, [None if target else "active"], "2025-12-15 11:00:00")
    assert publish(case, extract(case, initial)).written == 1
    if target:
        write(c, f"UPDATE {spec.publish_target} SET {field(case)}='active'")
    before = state(case)[4][0]
    data = values(case, ["\u2002\u202f"] + ["正文"] * 100, T2)
    if reverse:
        data.reverse()
    for expected in (100, 0):
        r = extract(case, data)
        p = publish(case, r)
        assert p.written == expected
        assert (p.diagnosis_counts if target else r.counts)["review_rows"] == 1
        assert before in state(case)[4]
        assert len(state(case)[5]) == 101
        check_values(case, ["active"] + ["正文"] * 100, False)
        print("MIX", spec.name, target, reverse, r.counts["updated"], p.selected, p.written)
