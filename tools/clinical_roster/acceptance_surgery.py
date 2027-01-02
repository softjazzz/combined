"""在临时 PG16 验证旧版封存、升级与手术结束时间。"""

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


def check_surgery(cfg, db, D, repo, user, key, port):
    cfg = dict(
        cfg, cache_enabled=False, clinical_tables=[*cfg["clinical_tables"], w.SURGERY]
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
                    f"5715ea9555d29028790a9e344f3f8b3d418004cb:tools/clinical_roster/{name}.py",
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
    later = D + day + timedelta(minutes=3)  # 封存轮为 +2 分钟，此时仍须隔离
    with closing(db("synclinical")) as c, c, c.cursor() as q:
        q.execute(
            "update daily_course_record set record_time=%s", (at - timedelta(hours=1),)
        )
        q.execute("""create table surgery_record(institute_id text,patient_id text,visit_id text,document_id text,surgery_begin_time timestamptz,surgery_end_time timestamptz,record_content text,submit_time timestamptz,last_modified_time timestamptz,record_status text,is_deleted bit default B'0',primary key(institute_id,document_id));
        grant select on surgery_record to ward295_clinical_ro""")
        q.executemany(
            """insert into surgery_record values('CL','A','V1',%s,%s,%s,'合成正文',%s,%s,NULL,B'0')""",
            [
                (k, a, r, at + timedelta(hours=3), at + timedelta(hours=4))
                for k, a, r in [
                    ("complete", at, rec),
                    ("open", at, None),
                    ("missing_start", None, rec),
                    ("reverse", at, at - timedelta(seconds=1)),
                    ("future", at, later),
                    ("delete", at, rec),
                    ("loss", at, rec),
                    ("same", at, rec),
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
            if m["kind"] == w.SURGERY
        }

    before = freeze(start, D)
    if not new:
        assert "surgery_end_time" not in items(before)["complete"]["data"]
    w.install(cfg)
    snap = freeze(w, D + day)
    assert before == a.read_frozen_snapshot(D) and snap == a.read_frozen_snapshot(
        D + day
    )
    normal = items(snap)
    print("Surgery keys", sorted(normal), flush=True)
    assert set(normal) == {"complete", "open", "delete", "same", "loss"}
    with w.session(cfg["target"], "target") as q:
        q.execute(
            "select problem from ward.current_item where t='surgery_record' and k[4]='future'"
        )
        assert q.fetchone() == ("future_metadata",)
        q.execute(
            "select surgery_end_time from cdm.surgery_record where document_id='complete'"
        )
        assert q.fetchone()[0] == rec.replace(tzinfo=None)
    assert normal["open"]["data"]["surgery_end_time"] is None
    for k, m in normal.items():
        assert m["at"] == m["data"]["surgery_begin_time"] == at.isoformat()
        assert m["source"] == "clinical" and m["version"] == w.digest(m["data"])
        if k != "open":
            assert m["data"]["surgery_end_time"] == rec.isoformat()
    if len(sys.argv) > 5:
        Path(sys.argv[5], "surgery-new.json" if new else "surgery.json").write_text(
            json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf8"
        )
    docs = {
        m["document_id"]: m
        for m in load_trial_case(snap, CaseRef("CL", "A", "V1")).documents[w.SURGERY]
    }
    assert (
        docs["complete"]["surgery_end_time"] == rec.isoformat()
        and docs["open"].get("surgery_end_time") is None
    )
    with closing(db("synclinical")) as c, c, c.cursor() as q:
        q.execute(
            "update surgery_record set surgery_end_time=%s,last_modified_time=%s where document_id in ('complete','open')",
            (later, later),
        )
        q.execute(
            "update surgery_record set surgery_end_time=null,last_modified_time=%s where document_id='loss'",
            (later,),
        )
        q.execute(
            "update surgery_record set surgery_end_time=%s where document_id='same'",
            (later,),
        )
        q.execute(
            "update surgery_record set is_deleted=B'1' where document_id='delete'"
        )
    end = freeze(w, D + 2 * day)
    after = items(end)
    assert after["future"]["data"]["surgery_end_time"] == later.isoformat()
    assert "delete" not in after and "delete" not in items(
        end, "content_only_materials"
    )
    for k in ("complete", "open"):
        assert (
            after[k]["data"]["surgery_end_time"] == later.isoformat()
            and after[k]["version"] != normal[k]["version"]
        )
    with w.session(cfg["target"], "target") as q:
        q.execute("select k[4],problem from ward.current_item where t='surgery_record'")
        problems = dict(q)
        print("synthetic outcomes", problems)
        assert (
            problems["loss"] == "metadata_loss"
            and problems["same"] == "clock_not_advanced"
        )
        assert (
            problems["reverse"] == "surgery_time_order"
            and problems["delete"] == "deletion_review"
        )
    assert snap == a.read_frozen_snapshot(D + day) and before == a.read_frozen_snapshot(
        D
    )
    engine.dispose()
    print("PASS surgery", "new" if new else "upgrade")
