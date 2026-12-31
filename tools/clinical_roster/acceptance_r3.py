"""仅限 acceptance.setup 校验的专用空白 PG16，临床字段均为合成。"""

from datetime import datetime, timedelta
from unittest.mock import patch
from contextlib import closing
import admission as a
from acceptance import setup, s

D = datetime(2031, 2, 2, tzinfo=s.v.ZONE)
H = timedelta(hours=1)
T = D - 12 * H
TABLES = [
    a.TABLE,
    "discharge_record",
    "daily_course_record",
    "senior_course_record",
    "consultation_record",
]


def seed():
    with closing(s.psycopg2.connect(service="clinical")) as c, c, c.cursor() as q:
        for t in TABLES:
            clock = s.v.TABLES[t][1]
            times = sorted({"record_time", "submit_time", "last_modified_time", clock})
            q.execute(f"""create table public.{t}(institute_id text default 'R3',patient_id text,visit_id text default 'V',
            document_id text, document_status text,record_status text,record_content text,is_deleted bit default B'0',
            {",".join(k + " timestamptz" for k in times)}, primary key(institute_id,document_id))""")
        q.execute(
            "alter table public.admission_record "
            + ",".join("add column " + col + " text" for col in a.SECTIONS)
        )
        q.execute(
            """insert into public.admission_record(patient_id,document_id,admission_time,last_modified_time,
            chief_complaint,history_of_present_illness,past_history,checkup,assist_exam)
            select i::text,'A'||i,%s,%s,'  合成主诉  ',E'现病史一\\n二','合成既往史','合成查体',case when i<=614 then '辅助检查' end
            from generate_series(1,619)i""",
            (T, T),
        )
        q.execute(
            """insert into public.daily_course_record(patient_id,document_id,record_time,last_modified_time,record_content)
            select i::text,'D'||i,%s,%s,'合成病程' from generate_series(1,619)i""",
            (T + H, T + H),
        )
        q.execute(
            """insert into public.admission_record(patient_id,document_id,admission_time,last_modified_time,
            document_status,chief_complaint)
            values ('1','A1b',%s,%s,'Save','第二份'),('invalid','x',%s,%s,'撤销','撤销'),
            ('no-body','y',%s,%s,'Save','　 '),('deleted','z',%s,%s,NULL,'删除')""",
            (T,) * 8,
        )
        q.execute(
            "update public.admission_record set is_deleted=B'1' where document_id='z'"
        )
        for t in ["consultation_record", "senior_course_record"]:
            q.execute(
                f"""insert into public.{t}(patient_id,document_id,record_time,record_content,record_status)
            values ('1','n1',%s,'仅供内容试评',NULL),('1','n2',%s,'状态冲突','删除')""",
                (T, T),
            )
        q.execute(
            """insert into public.senior_course_record(patient_id,document_id,round_time,record_content)
            values('1','n3',%s,'有时刻查房')""",
            (T + H,),
        )
        for table in (a.DX, a.TCM):
            q.execute(f"""create table public.{table}(institute_id text default 'R3',patient_id text,
            visit_id text default 'V',document_id text,diagnosis_id text,diagnosis_type text default '初步诊断',
            diagnosis_no integer,diagnosis_name text,is_deleted bit default B'0',last_modified_time timestamptz,
            primary key(institute_id,document_id,diagnosis_id))""")
        q.execute(
            """insert into public.admission_record_diagnosis(patient_id,document_id,diagnosis_id,diagnosis_no,diagnosis_name,last_modified_time)
          values ('1','A1','a',10,'甲',%s),('1','A1','b',2,'乙',%s),('1','A1b','a',1,'另文书',%s),
          ('2','A1','cross',1,'他人',%s),('2','missing','orphan',1,'孤儿',%s),('1','A1','deleted',3,'删除',%s),
          ('1','A1','future',4,'未来',%s),('no-body','y','only',1,'不能准入',%s)""",
            (T,) * 6 + (D + H, T),
        )
        q.execute(
            "update public.admission_record_diagnosis set is_deleted=B'1' where diagnosis_id='deleted'"
        )
        q.execute(
            "insert into public.admission_record_tcm_diagnosis(patient_id,document_id,diagnosis_id,diagnosis_type,diagnosis_name) values('1','A1','a','中医诊断','合成中医')"
        )
    with closing(s.psycopg2.connect(service="cache")) as c, c, c.cursor() as q:
        q.execute(
            "create schema cache_raw;create table cache_raw.source_record(interface_name text,source_key_hash text,payload jsonb)"
        )


def run():
    cfg = setup()
    cfg.update(clinical_tables=TABLES, diagnosis_tables=[a.DX, a.TCM])
    seed()
    print(s.preflight(cfg))
    s.install(cfg)
    s.install(cfg)

    def tick(at):
        with patch.object(s, "clock", return_value=at + timedelta(microseconds=321)):
            result = s.cycle(cfg)
            print(at, result, flush=True)
            return result

    def read():
        with s.session(cfg["target"], "target") as q:
            q.execute(
                "select snapshot,sha256 from ward.clinical_roster_v1 order by cutoff"
            )
            docs = q.fetchall()
            assert all(s.digest(z) == h for z, h in docs)
            return docs

    tick(D - timedelta(minutes=12))
    again = tick(D - timedelta(minutes=6))
    assert not again["changed"] and not again["diagnosis_changed"]
    with closing(s.psycopg2.connect(service="clinical")) as c, c, c.cursor() as q:
        q.execute(
            "update public.admission_record set chief_complaint='新主诉',last_modified_time=%s where document_id='A1'",
            (D + H,),
        )
        q.execute(
            "update public.admission_record_diagnosis set diagnosis_name='同钟冲突' where diagnosis_id='b'"
        )
        q.execute(
            "update public.admission_record_diagnosis set diagnosis_name='甲修订',last_modified_time=%s where diagnosis_id='a' and document_id='A1'",
            (D + H,),
        )
        q.execute(
            "update public.admission_record_diagnosis set is_deleted=B'1' where document_id='A1b'"
        )
    tick(D + 3 * H)
    first = read()[0][1]
    tick(D + 24 * H - timedelta(minutes=12))
    tick(D + 24 * H - timedelta(minutes=6))
    tick(D + 27 * H)
    docs = read()
    assert len(docs) == 2 and docs[0][1] == first
    for i, (snap, h) in enumerate(docs):
        rows = {r["patient_id"]: r for r in snap["rows"]}
        assert set(rows) == {str(j) for j in range(1, 620)}
        assert all(
            not r["verified_inpatient"]
            and not r["official_eligible"]
            and r["coverage"]["clinical"]["completeness"] == "partial"
            for r in rows.values()
        )
        assert (
            sum(
                any(
                    "assist_exam" in m["data"]["sections"]
                    for m in r["materials"]
                    if m["kind"] == a.TABLE
                )
                for r in rows.values()
            )
            == 614
        )
        one = rows["1"]
        admissions = {
            m["data"]["document_id"]: m["data"]
            for m in one["materials"]
            if m["kind"] == a.TABLE
        }
        main, second = admissions["A1"], admissions["A1b"]
        for diag in main["diagnoses"]:
            observed = datetime.fromisoformat(diag["observed_at"])
            assert observed <= datetime.fromisoformat(snap["observed_at"])
            assert (observed > D) == (bool(i) and diag["source_table"] == a.DX)
        assert (
            len(admissions) == 2
            and main["document_status"] is None
            and second["document_status"] == "Save"
        )
        assert (
            second["record_content"] == "主诉：第二份" and not second["review_verified"]
        )
        assert main["sections"]["chief_complaint"] == (
            "新主诉" if i else "  合成主诉  "
        )
        assert (
            "现病史一\n二" in main["record_content"]
            and "第二份" not in main["record_content"]
        )
        assert [d["diagnosis_name"] for d in main["diagnoses"]] == (
            ["未来", "甲修订", "合成中医"] if i else ["乙", "甲", "合成中医"]
        )
        assert [d["diagnosis_name"] for d in second["diagnoses"]] == (
            [] if i else ["另文书"]
        )
        assert {m["kind"] for m in one["content_only_materials"]} == {
            "consultation_record",
            "senior_course_record",
        }
        assert all(
            m["at"] is None and m["data"]["record_content"] == "仅供内容试评"
            for m in one["content_only_materials"]
        )
        assert [
            m["data"]["record_content"]
            for m in one["materials"]
            if m["kind"] == "senior_course_record"
        ] == ["有时刻查房"]
        print(
            "frozen",
            h,
            len(rows),
            "five sections 614 partial 5; identity, revision, lifecycle, untimed OK",
        )


if __name__ == "__main__":
    run()
