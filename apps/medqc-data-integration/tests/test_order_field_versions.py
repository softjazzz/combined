"""同钟医嘱仅用合成输入验证。"""

from datetime import datetime

import pytest
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401
from test_phase1_postgres import ORDERS, prepare, read, row, send

from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.domain import IngestError, project_record
from medqc_ingest.repositories.postgres import PostgresCdmRepository
from medqc_ingest.supply_versions import order_conflict

T = "2025-12-15 01:02:03"
CONTEXT = {"discharge_date": "2025-12-15", "inpatient_duration": "5"}
CARRIED = dict(carried_datetime=T, carrier="synthetic", **CONTEXT)


@pytest.mark.parametrize("interface", ORDERS)
def test_tied_review(databases, interface):  # noqa: F811
    settings, _ = databases
    spec = prepare(settings, interface)
    drug = interface == ORDERS[0]
    name = "brand_name" if drug else "order_name"
    projected = {m.source for m in spec.publish.mappings}
    assert not projected.intersection({"discharge_date", "inpatient_duration", "carrier"})
    assert {name, "carried_datetime"} <= projected
    base = [row(spec, order_id=str(i), order_status="核实") for i in range(9)]
    base[2][name] = base[3][name] = "original"
    base[6]["carried_datetime"] = T
    base[7]["last_modified_datetime"] = None
    send(settings, spec, base, "2025-12-14")
    changes = [
        CONTEXT,
        {name: "filled"},
        {name: "replacement"},
        {name: None},
        CARRIED,
        dict(CARRIED, order_status="停止"),
        {"carried_datetime": None},
        dict(CARRIED),
        dict(CARRIED, **{name: "double"}),
    ]
    changed = [dict(old, **delta) for old, delta in zip(base, changes, strict=True)]
    result, pub = send(settings, spec, changed)
    assert result.counts["order_name_conflict"] == 2
    assert result.counts["order_clock_conflict"] == (5 if drug else 4)
    assert result.counts["updated"] == pub.selected == (2 if drug else 3)
    assert pub.written == (1 if drug else 2)
    assert read(
        settings[1],
        f"SELECT {name},carried_datetime,order_status FROM cdm.{interface} ORDER BY order_id",
    ) == [
        (
            "filled" if i == 1 else old[name],
            datetime.fromisoformat(T) if i == 6 or (not drug and i == 4) else None,
            "核实",
        )
        for i, old in enumerate(base)
    ]
    assert read(
        settings[0],
        "SELECT count(*) FROM sync_delivery.membership WHERE batch_id=%s",
        (result.batch_id,),
    ) == [(pub.selected,)]
    assert read(
        settings[1],
        "SELECT count(*) FROM sync_delivery.receipt r JOIN sync_delivery.operation_item i "
        "USING (source_key_hash,generation) WHERE i.operation_id=(SELECT operation_id "
        "FROM sync_delivery.operation ORDER BY commit_order DESC LIMIT 1)",
    ) == [(pub.selected,)]
    again, repeated = send(settings, spec, changed)
    assert again.counts["unchanged"] == pub.selected
    assert repeated.written == 0
    older, _ = send(settings, spec, [dict(base[0], **{name: "old"})], "2025-12-14")
    assert older.counts["order_older_window"] == 1

    # 不经抽取，直接验证 SQL 也拒绝覆盖原名称、清空、跨字段和状态变更。
    for index in [2, 3, 5, 6, 7, 8] + ([4] if drug else []):
        repo = PostgresCdmRepository(settings[1])
        repo.begin()
        try:
            candidate = project_record(spec, changed[index], explicit_window("2025-12-15")[0])
            with pytest.raises(IngestError, match="supply_version_target"):
                repo.upsert_target(spec.publish, [candidate])
        finally:
            repo.rollback()
            repo.close()


def test_tied_shape_restrictions():
    old = {
        "order_status": "核实",
        "last_modified_datetime": T,
        "order_name": None,
        "carried_datetime": None,
        "carrier": None,
        "update_time": T,
        "discharge_date": None,
        "inpatient_duration": None,
    }

    def reason(**fields):
        return order_conflict(old, dict(old, **fields), interface="web.inpat_nondrug_order")

    assert reason(order_name="  ") == "order_name_conflict"
    assert reason(order_name="新名称") is None
    assert reason(**CARRIED) is None
    for change in [
        {"carried_datetime": "bad"},
        {"carried_datetime": "2025-12-16"},
        {"carried_datetime": T, "update_time": "2025-12-15 02:00:00"},
        dict(**CARRIED, extra="x"),
        dict(order_status="停止", **CONTEXT),
        {"carrier": "x"},
        {"carried_datetime": T, "last_modified_datetime": None},
    ]:
        assert reason(**change) == "order_clock_conflict"
