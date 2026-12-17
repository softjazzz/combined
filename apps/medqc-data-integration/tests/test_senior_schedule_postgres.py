"""合成 PG16 中，实际发布单元经控制库触发独立目录复核。"""

from datetime import timedelta
from types import SimpleNamespace

from test_clinical_daily_postgres import FixedSource
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401
from test_senior_schedule import DAY, NOW, SENIOR, UPSTREAM, config
from test_senior_time_postgres import CASE, VIEW, _sql, installed, sample  # noqa: F401

from medqc_ingest.config import PassfilePostgresSettings
from medqc_ingest.control.admission import AdmissionService
from medqc_ingest.control.daily_followup import DailyFiles, DailyFollowups
from medqc_ingest.control.models import Actor
from medqc_ingest.control.pipeline import PipelineBinding, PipelineExecutor
from medqc_ingest.control.postgres import PostgresJobRepository
from medqc_ingest.control.primary_pilot import PilotBinding
from medqc_ingest.control.profiles import ProfileCatalog
from medqc_ingest.control.runner import JobRunner
from medqc_ingest.control.scheduler import Scheduler


def test_real_publish_and_index_removal_reconcile_existing_senior_rows(installed, tmp_path):  # noqa: F811
    db, _ = installed
    binding = PilotBinding(True, "synthetic-senior", {}, (), db.source, db.ingest, db.cdm)
    _sql(
        binding.cdm, (ROOT / "candidate_setup/clinical-daily-dual-isolated.sql").read_text("utf-8")
    )
    for migration in sorted((ROOT / "control_migrations").glob("*.sql")):
        _sql(binding.source, migration.read_text("utf-8"))
    _sql(binding.source, "GRANT USAGE ON SCHEMA sync_control TO synthetic_worker")
    _sql(
        binding.source,
        "GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control TO synthetic_worker",
    )
    passfile = tmp_path / "synthetic.pgpass"
    passfile.write_text(
        f"127.0.0.1:{binding.source.port}:*:synthetic_worker:synthetic\n", encoding="ascii"
    )
    control = PassfilePostgresSettings(
        "127.0.0.1", binding.source.port, binding.source.database, "synthetic_worker", passfile
    )
    queue = PostgresJobRepository(control)
    catalog = ProfileCatalog({"accepted_manual": {"enabled": True, "ready": True}})
    admission = AdmissionService(catalog, queue, clock=lambda: NOW)
    template = {
        "profile": "accepted_manual",
        "mode": "replay",
        "plan_version": 2,
        "publish": True,
        "start_date": DAY,
        "end_date": DAY,
    }
    cfg = config(tmp_path)
    cfg["visit_index"]["business_institute"] = CASE[0]
    files = DailyFiles.load(cfg)
    followups = DailyFollowups(Scheduler(queue, admission), queue, files)

    class Source(FixedSource):
        def query(self, spec, arguments):
            row = dict.fromkeys(spec.source_columns) | dict(
                zip(("institute_id", "patient_id", "visit_id"), CASE, strict=True)
            )
            if spec.name == UPSTREAM:
                row.update(documentid="synthetic||8", recordcontent="synthetic body")
            self.rows = [row]
            return super().query(spec, arguments)

    cache = PipelineBinding(
        SimpleNamespace(adapter="synthetic", host="127.0.0.1", port=1, namespace="test", user="synthetic"),
        binding.ingest,
        binding.cdm,
        delivery_revision="synthetic-v1",
    )
    runner = JobRunner(
        queue,
        PipelineExecutor(
            catalog,
            {
                "accepted_manual": cache,
                "daily_dual": files,
                "clinical_primary_pilot": binding,
            },
            source_factory=lambda _: Source([]),
        ),
    )

    def run():
        job = queue.claim("senior-test")
        outcome = runner.run(job)
        assert outcome["status"] == "succeeded", outcome
        return job

    actor = Actor("synthetic", frozenset({"run"}))
    admission.submit(template | {"interfaces": ["web.mr"]}, actor, "roster")
    run()
    followups.tick(NOW)
    assert queue.claim("senior-test") is None
    admission.submit(template | {"interfaces": [UPSTREAM]}, actor, "senior")
    run()
    followups.tick(NOW + timedelta(minutes=2))
    job = run()
    assert job["request"]["interfaces"] == [SENIOR]
    assert queue.units(job["job_id"])[0]["result"]["counts"]["senior_eligible"] == 4
    assert _sql(binding.cdm, f"SELECT count(*) FROM {VIEW}") == [(4,)]
    _sql(
        binding.source, "DELETE FROM cache.clinical_patient_visit_cache_data WHERE institute_id='C'"
    )
    followups.tick(NOW + timedelta(days=1))
    counts = queue.units(run()["job_id"])[0]["result"]["counts"]
    assert counts["senior_invalidated"] == 4
    assert counts["senior_fallback_binding_unconfirmed"] == 5
    assert _sql(binding.cdm, f"SELECT count(*) FROM {VIEW}") == [(0,)]
