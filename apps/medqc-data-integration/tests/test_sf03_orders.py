"""同一输入同时走源版本裁决、真实 PostgreSQL 目标守卫及正式抽取。"""

from concurrent.futures import ThreadPoolExecutor
from time import perf_counter

import pytest
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401
from test_phase1_postgres import ORDERS, prepare, read, row, send

from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.domain import IngestError, project_record
from medqc_ingest.repositories.postgres import PostgresCdmRepository
from medqc_ingest.supply_versions import order_conflict

A, B, C, D = [f"2025-12-15 0{i}:00:00" for i in range(1, 5)]


def pairs(spec):
    old = row(spec, order_status="核实", last_modified_datetime=None, update_time=A)
    for dst, event in [("执行", "carried_datetime"), ("停止", "planned_end_datetime")]:
        valid = dict(old, order_status=dst, last_modified_datetime=C, update_time=D, **{event: B})
        yield old, valid, False
        for delta in [
            {event: None},
            {event: A},
            {event: D},
            {"update_time": None},
            {"update_time": B},
            {"last_modified_datetime": None},
            {"canceled_datetime": C},
            {"record_content": "意外变化"},
        ]:
            yield old, dict(valid, **delta), False
        yield dict(old, update_time=None), valid, False
        yield dict(old, **{event: B}), valid, False
    yield (
        dict(old, order_status="执行"),
        dict(
            old,
            order_status="停止",
            last_modified_datetime=C,
            planned_end_datetime=B,
            update_time=D,
        ),
        False,
    )
    timed = dict(old, last_modified_datetime=A)
    for key in ("prescribed_datetime", "reviewed_datetime"):
        prev = dict(timed, **{key: C})
        yield (
            prev,
            dict(
                prev,
                order_status="执行",
                carried_datetime=B,
                last_modified_datetime=C,
                update_time=D,
            ),
            False,
        )
    prev = dict(timed, order_status="执行", carried_datetime=C)
    yield (
        prev,
        dict(
            prev,
            order_status="停止",
            planned_end_datetime=B,
            last_modified_datetime=D,
            update_time=D,
        ),
        False,
    )
    yield (
        prev,
        dict(
            prev,
            order_status="停止",
            planned_end_datetime=D,
            last_modified_datetime=D,
            update_time=D,
        ),
        True,
    )
    for status in ("取消", "停止", "撤销", "作废", "未知", None):
        yield (
            dict(old, last_modified_datetime=A),
            dict(old, order_status=status, last_modified_datetime=C, update_time=D),
            status not in ("未知", None),
        )
    for status in ["取消 ", "停止", "撤销", "　作废"]:
        for dest in ["新开", "执行"]:
            prev = dict(old, order_status=status, last_modified_datetime=A)
            yield prev, dict(prev, order_status=dest, last_modified_datetime=C), False
    for before, after, ok in [
        (A, C, True),
        (C, B, False),
        (B, B, False),
        (B, None, False),
        (None, None, False),
    ]:
        prev = dict(old, last_modified_datetime=before)
        yield prev, dict(prev, order_status="执行", last_modified_datetime=after, update_time=D), ok
    yield (
        dict(old, order_status="执行", last_modified_datetime=A),
        dict(old, last_modified_datetime=C),
        False,
    )


def direct(db, spec, data, commit=False):
    repo = PostgresCdmRepository(db)
    repo.begin()
    try:
        rec = project_record(spec, data, explicit_window("2025-12-15")[0])
        count = repo.upsert_target(spec.publish, [rec])
        if commit:
            repo.commit()
        return count
    finally:
        if not commit:
            repo.rollback()
        repo.close()


@pytest.mark.parametrize("interface", ORDERS)
def test_matrix(databases, interface):  # noqa: F811
    start = perf_counter()
    settings, _ = databases
    spec = prepare(settings, interface)
    tests = list(pairs(spec))
    before, after = [], []
    for i, (old, new, ok) in enumerate(tests):
        assert (order_conflict(old, new, interface=spec.name) is None) == ok
        before.append(dict(old, order_id=str(i)))
        after.append(dict(new, order_id=str(i)))
    send(settings, spec, before, "2025-12-14")
    for (_, _, ok), incoming in zip(tests, after, strict=True):
        if ok:
            assert direct(settings[1], spec, incoming) == 1
        else:
            with pytest.raises(IngestError, match="supply_version_target"):
                direct(settings[1], spec, incoming)
    result, published = send(settings, spec, after)
    expected = sum(t[2] for t in tests)
    assert result.counts["updated"] == published.written == expected
    assert (
        result.counts["order_terminal_change"] + result.counts["order_clock_conflict"]
        == len(tests) - expected
    )
    assert send(settings, spec, after)[1].written == 0
    assert send(settings, spec, before, "2025-12-14")[1].written == 0
    print("SF03", interface, len(tests), "pairs", expected, "accepted", perf_counter() - start)


def test_concurrent(databases):  # noqa: F811
    settings, _ = databases
    spec = prepare(settings, ORDERS[1])
    old, new, _ = next(pairs(spec))
    old["last_modified_datetime"] = A
    send(settings, spec, [old])
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: direct(settings[1], spec, new, True), range(2))) == [0, 1]
    assert read(settings[1], "SELECT order_status FROM cdm.inpat_nondrug_order") == [("执行",)]


@pytest.mark.parametrize("interface", ORDERS)
def test_codex_four(databases, interface):  # noqa: F811
    settings, _ = databases
    spec = prepare(settings, interface)
    o, n, _ = next(pairs(spec))
    p = dict(o, order_status="执行", carrier="X", carried_datetime=A)
    q = dict(
        p,
        order_status="停止",
        carrier=None,
        planned_end_datetime=B,
        last_modified_datetime=C,
        update_time=D,
    )
    cases = [
        (dict(o, **{field: C}), dict(n, **{field: C}))
        for field in ("prescribed_datetime", "reviewed_datetime")
    ]
    cases += [(dict(p, carried_datetime=C), dict(q, carried_datetime=C, carrier="X")), (p, q)]
    before, after = [
        [dict(pair[j], order_id=str(i)) for i, pair in enumerate(cases)] for j in range(2)
    ]
    send(settings, spec, before, "2025-12-14")
    results = []
    for old, new in zip(before, after, strict=True):
        try:
            sql = direct(settings[1], spec, new)
        except IngestError as exc:
            assert exc.location == "supply_version_target"
            sql = 0
        results.append((order_conflict(old, new, interface=spec.name), sql))
    result, pub = send(settings, spec, after)
    print(interface, results, "written", pub.written)
    assert results == [("order_clock_conflict", 0)] * 4
    assert result.counts["order_clock_conflict"] == 4 and pub.written == 0
    assert send(settings, spec, after)[1].written == 0
    assert read(settings[1], f"SELECT order_status FROM cdm.{interface} ORDER BY order_id") == [
        (r["order_status"],) for r in before
    ]
