"""独立 PG16 合成验收，限定专用本机实例和新数据库。"""

import os
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import patch
import ward_service as s
from ward_service import v, Json, DB, REG


def setup():
    assert v.LAB.parent.name == "roster-prod-01-lab"
    names = dict(
        target=DB, clinical="lab_clinical", cache="lab_cache", analytics="lab_analytics"
    )
    os.environ["PGPASSWORD"] = (v.LAB / "local.secret").read_text().strip()
    f = v.LAB / "services.conf"
    os.environ["PGSERVICEFILE"] = str(f)
    f.write_text(
        "".join(
            f"[{r}]\nhost=127.0.0.1\nport=63483\ndbname={name}\nuser=roster_lab\n"
            for r, name in names.items()
        )
    )
    cfg = dict(
        registration_time_verified=True,
        clinical_tables=sorted((set(v.TABLES) - v.CACHE) | {REG}),
        verified_pairs=[],
    )
    with closing(v.connect("postgres")) as db:
        db.autocommit = True
        with db.cursor() as q:
            for role, name in names.items():
                q.execute("SELECT oid FROM pg_database WHERE datname=%s", (name,))
                row = q.fetchone()
                if not row:
                    q.execute("CREATE DATABASE " + name)
                    q.execute("SELECT oid FROM pg_database WHERE datname=%s", (name,))
                    row = q.fetchone()
                cfg[role] = dict(
                    service=role,
                    database=name,
                    user="roster_lab",
                    oid=row[0],
                    ip="127.0.0.1",
                    port=63483,
                )
    with f.open("a") as out:
        out.write(
            "[ward_evidence]\nhost=127.0.0.1\nport=63483\ndbname=lab_analytics\nuser=ward_evidence_ro\n"
        )
    cfg["evidence"] = dict(
        cfg["analytics"], service="ward_evidence", user="ward_evidence_ro"
    )
    return cfg


def seed(cfg, base):
    with closing(s.psycopg2.connect(service="clinical")) as db, db, db.cursor() as q:
        for t in cfg["clinical_tables"]:
            clock = "admission_time" if t == REG else v.TABLES[t][1]
            fields = sorted(
                set(
                    (
                        *v.ID,
                        "document_id",
                        "order_id",
                        "record_content",
                        "document_status",
                        "visit_type",
                        "order_status",
                    )
                )
            )
            times = sorted({clock, "last_modified_time", "record_time", "submit_time"})
            q.execute(
                f"CREATE TABLE public.{t}("
                + ",".join(col + " text" for col in fields)
                + ","
                + ",".join(col + " timestamptz" for col in times)
                + ",is_deleted bit default B'0')"
            )
        q.execute(
            """insert into public.admission_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,admission_time,last_modified_time)
            select 'I',i::text,'V','A','入院','有效',case when i=4 then null else %s::timestamptz end,%s from generate_series(1,1000)i where i<>2""",
            (base, base),
        )
        q.execute(
            """insert into public.inpat_registration(institute_id,patient_id,visit_id,document_status,admission_time)
            select 'I',i::text,'V','有效',%s from generate_series(2,3)i""",
            (base,),
        )
        q.execute(
            """insert into public.daily_course_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,last_modified_time)
            select 'I',i::text,'V','D','原文','有效',%s,%s from generate_series(1,1001)i""",
            (base, base),
        )
        q.execute(
            """insert into public.first_course_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,last_modified_time)
            values('I','5','V','F','合成首次病程','有效',%s,%s)""",
            (base, base),
        )
        q.execute(
            """insert into public.nursing_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,last_modified_time)
            values('I','3','V','N','合成护理','有效',%s,%s)""",
            (base, base),
        )
    cfg["verified_pairs"] = [dict(host=["H", "3", "V"], native=["I", "3", "V"])]
    with closing(s.psycopg2.connect(service="cache")) as db, db, db.cursor() as q:
        q.execute(
            "CREATE SCHEMA cache_raw;CREATE TABLE cache_raw.source_record(interface_name text,source_key_hash text,payload jsonb)"
        )
        owners = []
        for t in sorted(v.CACHE):
            data = dict(
                institute_id="H",
                patient_id="3",
                visit_id="V",
                test_id="M",
                test_item_id="I",
                print_order_id="P",
                exam_id="E",
                exam_item_id="X",
                report_datetime=base.isoformat(),
                last_modified_datetime=base.isoformat(),
                record_content=t,
            )
            q.execute(
                "insert into cache_raw.source_record values(%s,%s,%s)",
                ("web." + t, t, Json(data)),
            )
            owners.append(
                ("web." + t, "synthetic-event-" + t, t, "H", "3", "V", s.digest(data))
            )
    from synthetic_identity import prepare

    with closing(s.psycopg2.connect(service="analytics")) as db, db, db.cursor() as q:
        q.execute(
            "CREATE ROLE ward_evidence_ro LOGIN PASSWORD %s",
            (os.environ["PGPASSWORD"],),
        )
        q.execute("""CREATE SCHEMA cache;CREATE SCHEMA sync_material;
          CREATE TABLE cache.clinical_patient_visit_cache_data(institute_id text,patient_id text,visit_id text);
          INSERT INTO cache.clinical_patient_visit_cache_data VALUES('I','3','V');
          CREATE TABLE sync_material.daily_dual_binding(institute_id text,patient_id text,visit_id text,
            native_institute_id text,native_patient_id text,native_visit_id text);
          INSERT INTO sync_material.daily_dual_binding VALUES('H','3','V','I','3','V')""")
        prepare(q, "H", "I", [("H", "3", "V")])
        q.executemany(
            "insert into proof.report_owner values(%s,%s,%s,%s,%s,%s,%s)", owners
        )


def run():
    cfg = setup()
    day = datetime(2031, 1, 2, tzinfo=v.ZONE)
    h = timedelta(hours=1)
    seed(cfg, day - 27 * h)
    print(s.preflight(cfg))
    s.install(cfg)
    s.install(cfg)
    assert s.preflight(cfg)["installed"]

    def tick(at):
        with patch.object(s, "clock", return_value=at):
            result = s.cycle(cfg)
            print(at, result, flush=True)
            return result

    def read():
        with s.session(cfg["target"], "target") as q:
            q.execute(
                "select snapshot,sha256 from ward.clinical_roster_v1 order by cutoff"
            )
            return q.fetchall()

    try:
        s.install({**cfg, "target": cfg["clinical"]})
    except ValueError:
        pass
    else:
        raise AssertionError("wrong target")
    for i in range(3):
        at = day + 24 * i * h
        tick(at - h / 6)
        assert tick(at - h / 12)["changed"] == 0
        if not i:
            with (
                closing(s.psycopg2.connect(service="clinical")) as c,
                c,
                c.cursor() as q,
            ):
                q.execute(
                    "update public.daily_course_record set record_content='修订',last_modified_time=%s where patient_id='1'",
                    (at + h,),
                )
                q.execute(
                    "update public.daily_course_record set is_deleted=B'1' where patient_id='5'"
                )
                q.execute(
                    "insert into public.discharge_record(institute_id,patient_id,visit_id,document_id,discharge_time,last_modified_time) values('I','6','V','EXIT',%s,%s)",
                    (at + h, at + h),
                )
                q.execute(
                    "insert into public.admission_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,admission_time,last_modified_time) values('I','1002','V','A','新入院','有效',%s,%s)",
                    (at + h, at + h),
                )
                q.execute(
                    "insert into public.daily_course_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,last_modified_time) values('I','7','V','LATE','迟到','有效',%s,%s)",
                    (at - 2 * h, at + h),
                )
            with patch.object(s, "seal", side_effect=RuntimeError("interrupted")):
                try:
                    tick(at + 2 * h)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError()
            assert not read()
        if i == 1:
            with (
                closing(s.psycopg2.connect(service="clinical")) as c,
                c,
                c.cursor() as q,
            ):
                q.execute(
                    "insert into public.daily_course_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,last_modified_time) select 'I',i::text,'V','D2','次日','有效',%s,%s from generate_series(1,1002)i where i<>6",
                    (at + h, at + h),
                )
        tick(at + 2 * h)
        frozen = read()
        assert len(frozen) == i + 1
        snap, sha = frozen[-1]
        assert (
            s.digest(snap) == sha
            and snap["trial_only"]
            and not snap["official_eligible"]
        )
        rows = {r["patient_id"]: r for r in snap["rows"]}
        assert "1001" not in rows and len(rows) == 1000
        assert all(
            not r["verified_inpatient"]
            and r["coverage"]["clinical"]["completeness"] == "partial"
            for r in rows.values()
        )

        def bodies(p):
            return [m["data"].get("record_content") for m in rows[p]["materials"]]

        assert ("修订" in bodies("1")) == bool(i)
        assert ("迟到" in bodies("7")) == bool(i)
        assert ("6" in rows) == (i == 0)
        assert ("1002" in rows) == bool(i)
        assert ("原文" in bodies("5")) == (i == 0)
        assert {"合成护理", *v.CACHE} <= set(bodies("3"))
        assert [rows[str(j)]["admission_basis"]["type"] for j in range(1, 5)] == [
            "A",
            "B",
            "AB",
            "A",
        ]
        assert not rows["4"]["time_eligible"]
        if not i:
            first = sha
        assert first == frozen[0][1]
        print("frozen", sha, len(rows))


if __name__ == "__main__":
    run()
