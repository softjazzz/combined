from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_control_pipeline import FakeRepository, binding, task

from medqc_ingest.adapters.cache import JdbcSourceAdapter
from medqc_ingest.control.cli import build_parser
from medqc_ingest.control.pipeline import PipelineExecutor
from medqc_ingest.control.profiles import ProfileCatalog
from medqc_ingest.control.runner import UnitFailure


class SQLTimeoutException(Exception):
    def getSQLState(self):
        return "HYT00"

    def getErrorCode(self):
        return -400


@pytest.mark.parametrize("stage", ["jdbc_connect", "jdbc_call", "source_fetchmany", "empty"])
def test_diagnostics(monkeypatch, stage):
    db = FakeRepository()
    driver = Mock()
    cursor = driver.connect.return_value.cursor.return_value
    catalog = ProfileCatalog()
    name = "web.inpat_drug_order"
    spec = catalog.resolve_spec("core13", name)
    cursor.description = [(c, str) for c in spec.source_columns]
    cursor.fetchmany.return_value = []
    if stage != "empty":
        method = {
            "jdbc_connect": driver.connect,
            "jdbc_call": cursor.execute,
            "source_fetchmany": cursor.fetchmany,
        }[stage]
        method.side_effect = RuntimeError(SQLTimeoutException("secret-123"))
    monkeypatch.setattr("medqc_ingest.adapters.cache.importlib.import_module", lambda _: driver)
    source = JdbcSourceAdapter(
        SimpleNamespace(
            jdbc_driver="fake", jdbc_url="fake", jdbc_jars=(), user="fake", password=lambda: "fake"
        )
    )
    executor = PipelineExecutor(
        catalog,
        {"core13": binding()},
        repository_factory=lambda *_: db,
        source_factory=lambda _: source,
    )
    job, unit = task(interface=name)
    if stage == "empty":
        result = executor.execute(job, unit)
        assert result["counts"]["fetched"] == 0 and db.status == "succeeded"
        assert cursor.execute.call_args.args[1] == ("2026-10-26",) * 2
        return
    with pytest.raises(UnitFailure) as caught:
        executor.execute(job, unit)
    r = caught.value.result
    assert db.status == "failed" and not db.advanced and r["batch_id"] == 71
    assert r["error_location"] == stage and r["sqlstate"] == "HYT00" and r["native"] == -400
    assert r["jdbc_exception"] == "SQLTimeoutException" and r["elapsed_ms"] >= 0
    assert "secret" not in str(r)


def test_cli_recovery():
    args = build_parser().parse_args(
        [
            "job",
            "submit",
            "--profile",
            "accepted_manual",
            "--interface",
            "web.inpat_drug_order",
            "--plan-version",
            "2",
            "--idempotency-key",
            "recovery",
        ]
    )
    assert args.plan_version == 2


@pytest.mark.parametrize("n", [1, 2])
def test_dated_recovery_only_failed_units(n):
    from datetime import datetime, timezone

    from test_job_runner import FakeExecutor

    from medqc_ingest.control.admission import AdmissionService
    from medqc_ingest.control.memory import MemoryJobRepository
    from medqc_ingest.control.models import Actor
    from medqc_ingest.control.runner import JobRunner

    repo = MemoryJobRepository()
    catalog = ProfileCatalog({"accepted_manual": {"enabled": True, "ready": True}})
    orders = ["web.inpat_drug_order", "web.inpat_nondrug_order"]
    actor = Actor("synthetic", frozenset({"run"}))
    svc = AdmissionService(catalog, repo, clock=lambda: datetime(2026, 12, 16, tzinfo=timezone.utc))
    job = svc.submit(
        {
            "profile": "accepted_manual",
            "interfaces": orders + ["web.mr"],
            "mode": "replay",
            "plan_version": 2,
            "publish": True,
            "start_date": "2026-12-15",
            "end_date": "2026-12-15",
        },
        actor,
        "synthetic-recovery",
    )

    def fail(_, unit):
        if unit["phase"] == "extract" and unit["interface_name"] in orders[:n]:
            raise UnitFailure(
                "failed",
                "jdbc_call",
                result={
                    "error_kind": "source_query_error",
                    "error_location": "jdbc_call",
                    "sqlstate": "HYT00",
                    "jdbc_exception": "SQLTimeoutException",
                    "elapsed_ms": 10,
                    "native": -400,
                },
            )
        return {"batch_id": 2}

    assert JobRunner(repo, FakeExecutor(fail)).run(repo.claim("first"))["status"] == "failed"
    units = repo.units(job["job_id"])
    assert sum(u["status"] == "succeeded" for u in units) == 2 * (3 - n)
    repo.retry(job["job_id"], "synthetic")
    retry = FakeExecutor(lambda *_: {"batch_id": 5})
    assert JobRunner(repo, retry).run(repo.claim("second"))["status"] == "succeeded"
    assert len(retry.calls) == 2 * n


def test_driver_exception_without_codes_and_invalid_values():
    from time import monotonic

    from medqc_ingest.adapters.cache import JdbcFailure
    from medqc_ingest.control.api import _error

    class ProcedureError(Exception):
        def getSQLState(self):
            return "private-123"

        def getErrorCode(self):
            return 123456789

    result = JdbcFailure("jdbc_call", monotonic(), ProcedureError("private")).diagnostic
    assert set(result) == {"jdbc_exception", "elapsed_ms"}
    assert _error(result) == result


def test_version_rejects_unknown_and_tied_clocks():
    from medqc_ingest.domain import IngestError
    from medqc_ingest.supply_versions import check_change

    clock = {"last_modified_datetime": "2025-01-02 02:01:00", "update_time": "2025-01-02 02:01:00"}
    for bad in (None, "2025-01-02 02:01:00", "2025-01-02 02:00:59"):
        with pytest.raises(IngestError):
            check_change("web.inpat_drug_order", clock, dict(clock, update_time=bad))
    with pytest.raises(IngestError):
        check_change(
            "web.admission_record",
            {"recordcontent": "old"},
            {"recordcontent": "other", "source_revision": "1"},
        )
