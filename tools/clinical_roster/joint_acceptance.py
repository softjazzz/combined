"""仅在 acceptance.py 所建隔离库运行，另库验证 AGY 试评和统计。"""

import asyncio
import sys
import os
from acceptance import setup, s
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

os.environ.update(
    ENV="test",
    DATABASE_URL="sqlite:///:memory:",
    DB_SCHEMA_MODE="single",
    QC_DAILY_SCHEDULER_ENABLED="false",
    JWT_SECRET="synthetic-only-test-123456789123456789",
)
sys.path.insert(0, sys.argv[1])
from app.core.settings import get_settings
from app.services.case_identity import CaseRef
from app.services.running_qc import load_trial_case, evaluate_running_case
from app.services.running_qc_scheduled_pipeline import (
    sync_running_batch_to_tracking_and_analytics,
)
from app.services.running_qc_tracking import create_running_qc_tracking_tables
from app.services.running_qc_analytics_store import (
    create_running_qc_analytics_snapshot_tables,
)


class Offline:
    calls = 0

    async def generate(self, *a, **kw):
        self.calls += 1
        raise AssertionError("no model")


async def run():
    cfg = setup()
    engine = sa.create_engine(
        "postgresql+psycopg2://",
        creator=lambda: s.psycopg2.connect(service="analytics"),
    )
    with engine.begin() as c:
        assert c.scalar(sa.text("select current_database()")) == "lab_analytics"
        c.execute(sa.text("create schema if not exists qc"))
    runs, tracks = create_running_qc_tracking_tables(engine)
    cases, issues = create_running_qc_analytics_snapshot_tables(engine)
    client = Offline()
    rule = "LX0609-01-01-01"
    with s.session(cfg["target"], "target") as q:
        q.execute("select snapshot,sha256 from ward.clinical_roster_v1 order by cutoff")
        snaps = q.fetchall()
    r2 = "--r2" in sys.argv[2:]
    r3 = "--r3" in sys.argv[2:]
    if r3:
        assert len(snaps) == 2
    if r2:
        assert len(snaps) == 5
    for index, (snap, sha) in enumerate(snaps):
        org = "R3" if r3 else "FRACTION" if r2 and index >= 3 else "I"
        assert s.digest(snap) == sha
        frozen = []
        items = []
        for row in snap["rows"]:
            if row["native"][0] != org or (
                not r3 and row["patient_id"] not in {"1", "2", "3", "4"}
            ):
                continue
            ref = CaseRef(*row["native"])
            obj = load_trial_case(snap, ref)
            assert obj.is_trial and not obj.complete and not obj.verified_inpatient
            assert (
                row["admission_basis"]["type"] == obj.admission_basis_type
                and obj.time_eligible == row["time_eligible"]
            )
            if r3:
                assert len(snap["rows"]) == 619 and obj.admission_basis_type == "A"
                admissions = obj.documents["admission_record"]
                assert all(
                    d["sections"] and d["review_verified"] is False for d in admissions
                )
                if row["patient_id"] == "1":
                    assert len(admissions) == 2
                    by_doc = {d["document_id"]: d for d in admissions}
                    assert len(by_doc["A1b"]["diagnoses"]) == 1 - index
                    assert by_doc["A1"]["diagnoses"][0]["diagnosis_name"] == (
                        "未来" if index else "乙"
                    )
                    for kind in ("senior_course_record", "consultation_record"):
                        revs = obj.material_revisions[kind]
                        assert (
                            sum(
                                m.get("content_only", False) and not m["at"]
                                for m in revs
                            )
                            == 1
                        )
                        source = obj.read(
                            source_key=kind, **ref.as_dict(), source_schema=None
                        )
                        assert len(source.rows) == (
                            2 if kind == "senior_course_record" else 1
                        )
                        assert not source.material_scope["can_judge_clinical_absence"]
                if row["patient_id"] not in {"1", "2", "615", "619"}:
                    continue
            elif org == "FRACTION":
                assert row["status"] == "HIGH"
                assert len(row["materials"]) == 2
                assert all(m.get("seen_exact") for m in row["materials"])
                assert obj.documents["daily_course_record"]
            elif row["patient_id"] == "3":
                for t in ("nursing_record", *s.v.CACHE):
                    src = obj.read(source_key=t, **ref.as_dict(), source_schema=None)
                    assert (
                        len(src.rows) == 1
                        and not src.material_scope["can_judge_clinical_absence"]
                    )
            if org == "I" and row["patient_id"] == "4":
                assert obj.documents["admission_record"] and not obj.time_eligible
            result = await evaluate_running_case(
                obj, rule_ids=[rule], llm_client=client, settings=get_settings()
            )
            assert (
                len(result["results"]) == 1 and result["usage"]["llm_call_count"] == 0
            )
            frozen.append(
                dict(
                    **ref.as_dict(),
                    roster_status=obj.status,
                    verified_inpatient=False,
                    is_trial=True,
                )
            )
            items.append({**result["results"][0], **ref.as_dict()})
        assert len(frozen) == 4
        for _ in range(2):
            out = sync_running_batch_to_tracking_and_analytics(
                sessionmaker(bind=engine),
                run_key="trial-" + snap["batch_id"],
                source_id=snap["source_id"],
                institute_id=org,
                qc_date=snap["as_of"][:10],
                evaluation_cutoff=snap["as_of"],
                frozen_cases=frozen,
                items=items,
                trigger_mode="manual",
                batch_role="supplemental",
                is_official_batch=False,
                evaluated_rule_ids=[rule],
            )
            assert out["persisted"], out
        print(org, snap["as_of"], len(frozen), out.get("task_status"), flush=True)
    with engine.connect() as c:
        counts = [
            c.scalar(sa.select(sa.func.count()).select_from(t))
            for t in (runs, tracks, cases, issues)
        ]
        print("runs tracks cases issues", counts, "model", client.calls)
        assert (
            counts[0] == len(snaps) == (2 if r3 else 5 if r2 else 3)
            and counts[2] == (8 if r3 else 20 if r2 else 12)
            and client.calls == 0
        )
        assert not c.scalar(
            sa.select(sa.func.count())
            .select_from(cases)
            .where(cases.c.is_trial.is_not(True))
        )
        assert not c.scalar(
            sa.select(sa.func.count())
            .select_from(cases)
            .where(cases.c.is_official_batch.is_not(False))
        )
        assert not c.scalar(
            sa.select(sa.func.count())
            .select_from(runs)
            .where(runs.c.is_trial.is_not(True))
        )
        print("trial only, official cases 0")


if __name__ == "__main__":
    asyncio.run(run())
