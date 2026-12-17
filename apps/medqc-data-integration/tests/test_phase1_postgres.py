"""仅使用本机构造的输入、独立集群和正式抽取发布实现。"""

import json
from datetime import date

import pytest
import test_delivery_postgres as pg
from test_clinical_daily_postgres import read, write
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401
from test_service import FakeSourceCursor

from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.control.profiles import ProfileCatalog
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import RunMode
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService

BASE = ProfileCatalog({"accepted_manual": {}}).get("accepted_manual").specs
ORDERS = ("inpat_drug_order", "inpat_nondrug_order")
DAY = "2025-12-15"


def row(spec, **kwargs):
    data = dict.fromkeys(spec.source_columns)
    data.update(dict.fromkeys(spec.key_fields, "001"))
    for field in ("update_time", "last_modified_datetime", "updatetime", "lastmodifieddatetime"):
        if field in data:
            data[field] = DAY + " 00:00:01"
    assert set(kwargs) <= data.keys()
    return dict(data, **kwargs)


def prepare(settings, name):
    spec = pg._admission_fixture(settings, name)
    write(
        settings[0],
        "INSERT INTO sync_ops.source_interface(interface_name,procedure_name,"
        "argument_count,key_fields,publish_target) VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (
            spec.name,
            spec.name,
            spec.argument_count,
            json.dumps(spec.key_fields),
            spec.publish_target,
        ),
    )
    return spec


class Source:
    def __init__(self, rows):
        self.rows = rows

    def open(self):
        pass

    def close(self):
        pass

    def query(self, spec, arguments):
        assert len(arguments) == spec.argument_count and len(set(arguments)) == 1
        cols = spec.source_columns
        rows = [tuple(r[k] for k in cols) for r in self.rows]
        return FakeSourceCursor([rows[i : i + 23] for i in range(0, len(rows), 23)], cols)


def send(settings, spec, rows, day=DAY, mode=RunMode.REPLAY):
    result = ExtractService(lambda: Source(rows), PostgresIngestRepository(settings[0]), 23).run(
        spec, day, mode, *explicit_window(day)
    )
    pub = VersionedPublishService(
        PostgresIngestRepository(settings[0]),
        PostgresCdmRepository(settings[1]),
        revision="discharge-time-v1",
    ).run(spec, source_date=date.fromisoformat(day), batch_ids=[result.batch_id])
    return result, pub


@pytest.mark.parametrize("index", [0, 1])
def test_order_flow(databases, index):  # noqa: F811
    settings, _ = databases
    spec = prepare(settings, ORDERS[index])
    counts = ((136, 8, 70), (317, 28, 87))[index]
    rows = [
        row(spec, patient_id=p, order_id=f"{i:04d}", order_status="新开")
        for p, n in zip("ABC", counts, strict=True)
        for i in range(n)
    ]
    total = sum(counts)
    result, pub = send(settings, spec, rows)
    assert result.counts["fetched"] == pub.selected == pub.written == total
    for table in ("cache_raw.source_record", "sync_delivery.revision"):
        assert read(settings[0], f"SELECT count(*) FROM {table}") == [(total,)]
    target = spec.publish_target
    assert read(
        settings[1],
        f"SELECT patient_id,count(distinct order_id) FROM {target} "
        "WHERE order_status='新开' AND carried_datetime IS NULL GROUP BY 1 ORDER BY 1",
    ) == list(zip("ABC", counts, strict=True))
    assert read(settings[1], "SELECT count(*) FROM sync_delivery.receipt") == [(total,)]
    assert send(settings, spec, rows)[1].written == 0
    assert not read(settings[0], "SELECT * FROM sync_ops.sync_checkpoint")
    more = [
        dict(rows[0], institute_id="002", order_status=None),
        dict(rows[0], visit_id="002", order_status="草稿"),
        dict(rows[0], patient_id="D", order_status="未定义代码"),
    ]
    assert send(settings, spec, more)[1].written == 3
    for i, statuses in enumerate([("核实", "执行", "停止"), ("执行", "停止"), ("撤销",)]):
        for j, status in enumerate(statuses, 16):
            d = f"2025-12-{j}"
            t = d + " 00:00:01"
            change = dict(rows[i], order_status=status, update_time=t, last_modified_datetime=t)
            assert send(settings, spec, [change], d)[1].written == 1
    held, publication = send(settings, spec, rows[:1])
    assert held.counts["order_older_window"] == 1 and publication.written == 0
    assert read(
        settings[1],
        f"SELECT order_status FROM {target} WHERE patient_id='A' AND "
        "visit_id='001' AND institute_id='001' AND order_id='0000'",
    ) == [("停止",)]
    assert read(settings[1], f"SELECT count(*) FROM {target}") == [(total + 3,)]
