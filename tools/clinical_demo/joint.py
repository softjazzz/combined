"""独立进程运行。PYTHONPATH 需指向 AGY 演示业务 backend。"""

import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from ward import build, fixture, manage, read, at, verify
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
from app.services.clinical_demo_ward.pack_contract import validate_demo_pack_manifest
from app.services.clinical_demo_ward.clock import DemoWardContext, demo_context
from app.database import clinical_connection
from app.services.ward_round_briefing import build_brief
from app.services.clinical_demo_ward.time_slicer import (
    build_readonly_sliced_sqlite_engine,
)
from app.services.ward_assistant.roster_aggregator import (
    query_authorized_inpatients,
    collect_case_dynamics,
)


def check(engine, now, count):
    patients, total, truncated, status = query_authorized_inpatients(
        engine=engine, case_scope=None
    )
    assert status == "ok" and total == len(patients) == count and not truncated, (
        total,
        count,
        status,
    )
    patient = patients[0]
    activity = collect_case_dynamics(
        engine=engine,
        now=now,
        lookback_hours=48,
        **{k: patient[k] for k in ("institute_id", "patient_id", "visit_id")},
    )
    assert activity["items"], activity
    with engine.connect() as c:
        try:
            c.execute(text("UPDATE inpat_registration SET name='x' WHERE 0"))
        except OperationalError as exc:
            assert "readonly" in str(exc)
        else:
            raise AssertionError("切片不是只读")
        print(now.isoformat(), total, len(activity["items"]), "readonly")
        if not c.execute(
            text("SELECT 1 FROM sqlite_master WHERE name='exam_item_report'")
        ).scalar():
            return 0
        return c.execute(text("SELECT count(*) FROM exam_item_report")).scalar()


with TemporaryDirectory() as tmp:
    root = Path(tmp)
    manage(root, "init", "standard", build())
    folder = root / "demo_standard"
    validate_demo_pack_manifest(verify(folder), expected_mode="standard")
    rows = read(folder)
    for day, hour, count, images in [
        (1, 12, 14, 0),
        (2, 9, 15, 0),
        (2, 10, 15, 2),
        (3, 12, 16, 3),
        (4, 12, 14, 3),
    ]:
        now = datetime.fromisoformat(at(day, hour))
        eng = build_readonly_sliced_sqlite_engine(rows, demo_now=now)
        assert check(eng, now, count) == images
        eng.dispose()
    folder = root / "demo_historical"
    os.environ["DEMO_HISTORICAL_PACK_PATH"] = str(folder)
    for day, count in [(1, 14), (2, 15), (3, 16), (4, 14)]:
        cutoff = at(day, 12)
        manage(
            root,
            "init" if day == 1 else "reset",
            "historical",
            build(fixture(), cutoff),
        )
        meta = validate_demo_pack_manifest(verify(folder), expected_mode="historical")
        selection = dict(
            id="demo_historical",
            demo_mode="historical",
            demo_clock=cutoff,
            demo_ward_id="demo_historical",
            demo_pack_fingerprint=meta.fingerprint(),
        )
        ctx = DemoWardContext(
            "historical",
            "demo_historical",
            "demo:historical:demo_historical",
            "demo_historical",
            datetime.fromisoformat(cutoff),
            meta.fingerprint(),
            frozenset(
                (r.institute_id, r.patient_id, r.visit_id) for r in meta.wards[0].cases
            ),
        )
        with demo_context(ctx), clinical_connection.selected(selection):
            engine = clinical_connection.get_engine()
            assert engine.dialect.name == "sqlite"
            check(engine, datetime.fromisoformat(cutoff), count)
            facts = tasks = 0
            for patient in meta.wards[0].cases:
                brief = build_brief(
                    (patient.institute_id, patient.patient_id, patient.visit_id),
                    "round",
                    now=datetime.fromisoformat(cutoff),
                )
                assert brief["facts"] and brief["day"] is not None
                facts += len(brief["facts"])
                tasks += len(brief["tasks"])
            print("briefs", count, "facts", facts, "tasks", tasks)
            if day >= 2:
                assert tasks
