"""在临时 PG16 验证旧版封存、升级与新增查房材料。"""

import subprocess
import sys
import json
import importlib.util
from pathlib import Path
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch
import sqlalchemy as sa
import ward_service as w
from app.services.running_qc_inpatient_adapter import (
    InpatientRosterAdapter,
    InpatientRosterAdapterConfig,
)
from app.services.running_qc import load_trial_case
from app.services.case_identity import CaseRef


def check_senior(cfg, db, D, repo, user, key, port):
    cfg = dict(
        cfg, cache_enabled=False, clinical_tables=[*cfg["clinical_tables"], w.ROUND]
    )

    def legacy(name):
        path = Path("old_" + name + ".py")
        path.write_bytes(
            subprocess.check_output(
                [
                    "git",
                    "-C",
                    repo,
                    "show",
                    f"d6e3163d93825a0d43b6812b7471de90dcfb5142:tools/clinical_roster/{name}.py",
                ]
            )
        )
        spec = importlib.util.spec_from_file_location(path.stem, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    new = sys.argv[6:] == ["new"]
    start = w if new else legacy("ward_service")
    if not new:
        start.midnight = legacy("midnight")
    start.install(cfg)
    day = timedelta(days=1)
    at = D - timedelta(hours=7)
    rec = at + timedelta(hours=2, microseconds=123456)
    later = D + day + timedelta(minutes=1)
    with closing(db("synclinical")) as c, c, c.cursor() as q:
        q.execute(
            "update daily_course_record set record_time=%s", (at - timedelta(hours=1),)
        )
        q.execute("""create table senior_course_record(institute_id text,patient_id text,visit_id text,document_id text,round_time timestamptz,record_time timestamptz,ward_round_type text,record_content text,submit_time timestamptz,last_modified_time timestamptz,record_status text,is_deleted bit default B'0',primary key(institute_id,document_id));
        grant select on senior_course_record to ward295_clinical_ro""")
        q.executemany(
            """insert into senior_course_record values('CL','A','V1',%s,%s,%s,'合成查房','合成正文',%s,%s,NULL,B'0')""",
            [
                (k, a, r, at + timedelta(hours=3), at + timedelta(hours=4))
                for k, a, r in [
                    ("dual", at, rec),
                    ("only", None, rec),
                    ("none", None, None),
                    ("future", later, rec),
                    ("late", at, later),
                    ("fraction", rec, rec),
                    ("delete", at, rec),
                ]
            ],
        )
    with closing(db(w.DB)) as c, c, c.cursor() as q:
        q.execute(
            "grant usage on schema ward to reader295; grant select on ward.clinical_roster_v1 to reader295"
        )
    engine = sa.create_engine(
        sa.URL.create(
            "postgresql+psycopg2",
            username=user,
            password=key,
            host="127.0.0.1",
            port=port,
            database=w.DB,
        ),
        connect_args={"options": "-c default_transaction_read_only=on"},
    )
    a = InpatientRosterAdapter(
        InpatientRosterAdapterConfig(
            enabled=True,
            expected_user=user,
            expected_port=port,
            expected_host="127.0.0.1",
        ),
        engine=engine,
    )

    def freeze(mod, d):
        for m in [-12, -6, 2]:
            with patch.object(
                mod, "clock", return_value=d + timedelta(minutes=m, microseconds=321)
            ):
                mod.cycle(cfg)
        return a.read_frozen_snapshot(d)

    def items(x, k="materials"):
        return {
            m["data"]["document_id"]: m
            for r in x["rows"]
            for m in r[k]
            if m["kind"] == w.ROUND
        }

    before = freeze(start, D)
    if not new:
        assert "record_datetime" not in items(before)["dual"]["data"]
    w.install(cfg)
    snap = freeze(w, D + day)
    assert before == a.read_frozen_snapshot(D)
    assert snap == a.read_frozen_snapshot(D + day)
    normal = items(snap)
    body = items(snap, "content_only_materials")
    print("new", new, "normal", list(normal), "body", list(body))
    assert set(normal) == {"dual", "delete"} and set(body) == {
        "only",
        "none",
        "fraction",
    }
    for m in [*normal.values(), *body.values()]:
        assert m["source"] == "clinical" and m["version"] == w.digest(m["data"])
        assert m["data"]["ward_round_type"] == "合成查房"
        assert m["data"]["record_datetime"] == (
            None if m == body["none"] else rec.isoformat()
        )
    assert (
        normal["dual"]["at"] == at.isoformat()
        and body["fraction"]["at"] == rec.isoformat()
    )
    assert body["only"]["at"] is body["none"]["at"] is None
    assert snap["trial_only"] and not snap["official_eligible"]
    assert all(
        m["key"] == w.ROUND + "/" + m["data"]["document_id"] for m in body.values()
    )
    if len(sys.argv) > 5:
        Path(sys.argv[5], "new.json" if new else "snapshot.json").write_text(
            json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf8"
        )
    docs = {
        m["document_id"]: m
        for m in load_trial_case(snap, CaseRef("CL", "A", "V1")).documents[w.ROUND]
    }
    assert (
        docs["dual"]["round_time"] == at.isoformat()
        and docs["dual"]["record_datetime"] == rec.isoformat()
    )
    assert (
        docs["only"]["_content_only_material"]
        and not docs["only"].get("round_time")
        and docs["only"]["record_content"] == "合成正文"
    )
    assert docs["only"]["ward_round_type"] == "合成查房"
    print("reader only record_datetime", docs["only"].get("record_datetime"))
    with closing(db("synclinical")) as c, c, c.cursor() as q:
        q.execute(
            "update senior_course_record set record_content='修订',record_time=%s,ward_round_type='修订类型',last_modified_time=%s where document_id='dual'",
            (later, later),
        )
        q.execute(
            "update senior_course_record set is_deleted=B'1' where document_id='delete'"
        )
    end = freeze(w, D + 2 * day)
    assert (
        items(end)["dual"]["data"]["record_content"] == "修订"
        and items(end)["dual"]["version"] != normal["dual"]["version"]
    )
    assert items(end)["dual"]["at"] == at.isoformat()
    assert items(end)["dual"]["data"]["record_datetime"] == later.isoformat()
    assert items(end)["dual"]["data"]["ward_round_type"] == "修订类型"
    assert "delete" not in items(end) and "delete" not in items(
        end, "content_only_materials"
    )
    assert snap == a.read_frozen_snapshot(D + day) and before == a.read_frozen_snapshot(
        D
    )
    engine.dispose()
    print("PASS senior")
