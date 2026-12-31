"""在全新专用合成集群运行 acceptance.py 后执行，改编自复审 independent.py 和 move.py。"""

from acceptance import setup, s, closing
from datetime import datetime, timedelta
from unittest.mock import patch
from collections import Counter

cfg = setup()
cfg["verified_pairs"] = [dict(host=["H", "3", "V"], native=["I", "3", "V"])]
assert cfg["clinical"]["database"] == "lab_clinical" and cfg["target"]["port"] == 63483
day = datetime(2031, 1, 5, tzinfo=s.v.ZONE)
at = day - timedelta(hours=6)


def source(sql, args=()):
    with closing(s.psycopg2.connect(service="clinical")) as db, db, db.cursor() as q:
        q.execute(
            "select current_database(),current_setting('cluster_name'),inet_server_port()"
        )
        assert q.fetchone() == ("lab_clinical", "inpatient_synthetic_v3", 63483)
        q.execute(sql, args)


def add(org):
    source(
        """insert into public.admission_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,admission_time,last_modified_time)
 select %s,i::text,'V','adm'||i::text,'入院','有效',%s,%s from generate_series(1,1000)i;
 insert into public.daily_course_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,last_modified_time)
 select %s,i::text,'V','day'||i::text,'病程','有效',%s,%s from generate_series(1,1000)i""",
        (org, at, at, org, at, at),
    )


def tick(t):
    with patch.object(s, "clock", return_value=t):
        print("tick", t, s.cycle(cfg), flush=True)


with s.session(cfg["target"], "target") as q:
    us = s.clock(q).microsecond
    assert us > 0
    q.execute("select count(*) from ward.frozen")
    assert q.fetchone()[0] == 3
print("live postgres microsecond", us)
add("WHOLE")
source(
    """insert into public.consultation_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,consultation_time,last_modified_time)
 values('WHOLE','1','V','doc-1','已会诊','有效',%s,%s,%s),('WHOLE','3','V','doc-2','会诊记录正文','有效',%s,NULL,%s);
 insert into public.senior_course_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,round_time,last_modified_time)
 values('WHOLE','3','V','doc-3','上级查房正文','有效',%s,NULL,%s);
 insert into public.admission_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,admission_time,last_modified_time)
 values('STATUS','1','V','adm-1','有效内容',NULL,%s,%s);
 insert into public.daily_course_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,last_modified_time)
 values('STATUS','1','V','day-1','病程','有效',%s,%s)""",
    (at,) * 11,
)
tick(day - timedelta(minutes=14))
with s.session(cfg["target"], "target") as q:
    q.execute(
        "select native,problem from ward.current_item where t='consultation_record' and k[4]='doc-1'"
    )
    print("before move", q.fetchall())
source(
    "update public.consultation_record set patient_id='2' where institute_id='WHOLE' and document_id='doc-1'"
)
add("FRACTION")
tick((day - timedelta(minutes=10)).replace(microsecond=us))
tick((day - timedelta(minutes=5)).replace(microsecond=us))
tick((day + timedelta(hours=3)).replace(microsecond=us))
with s.session(cfg["target"], "target") as q:
    q.execute(
        "select native,problem from ward.current_item where t='consultation_record' and k[4]='doc-1'"
    )
    print("after move", q.fetchall())
    q.execute(
        "select snapshot,sha256 from ward.clinical_roster_v1 where cutoff=%s", (day,)
    )
    z, h = q.fetchone()
    assert s.digest(z) == h
    for org in ["WHOLE", "FRACTION"]:
        rows = [x for x in z["rows"] if x["native"][0] == org]
        assert len(rows) == 1000 and all(x["status"] == "HIGH" for x in rows)
        materials = [m for x in rows for m in x["materials"]]
        assert Counter(m["kind"] for m in materials) == {
            "daily_course_record": 1000,
            "admission_record": 1000,
        }
        if org == "FRACTION":
            for item in materials:
                raw = datetime.fromisoformat(item["seen_exact"])
                assert (
                    raw.microsecond == us
                    and raw < datetime.fromisoformat(item["seen"]) <= day
                )
        print(org, len(rows), len(materials))
    assert not any(x["native"][0] == "STATUS" for x in z["rows"])
D = datetime(2031, 1, 6, tzinfo=s.v.ZONE)


def step(i):
    with patch.object(s, "clock", return_value=D + timedelta(minutes=i)):
        s.cycle(cfg)


def modify(sql, p=()):
    with closing(s.psycopg2.connect(service="clinical")) as c, c, c.cursor() as q:
        q.execute(
            "select current_database(),current_setting('cluster_name'),inet_server_port()"
        )
        assert q.fetchone() == ("lab_clinical", "inpatient_synthetic_v3", 63483)
        q.execute(sql, p)


def inspect():
    with s.session(cfg["target"], "target") as q:
        q.execute(
            "select native,problem from ward.current_item where t='consultation_record' and k[4]='same-doc' order by native"
        )
        print("current_item", q.fetchall())
        q.execute(
            "select patient_id from cdm.consultation_record where document_id='same-doc' order by 1"
        )
        print("physical cdm", q.fetchall())


modify(
    """alter table public.consultation_record add primary key (institute_id,document_id);
insert into public.consultation_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,consultation_time,last_modified_time)
values('WHOLE','11','V','same-doc','合成病历11专属会诊证明','有效',%s,%s,%s)""",
    (D - timedelta(hours=1),) * 3,
)
step(-14)
inspect()
modify(
    "update public.consultation_record set patient_id='12' where institute_id='WHOLE' and document_id='same-doc'"
)
step(-10)
inspect()
step(-5)
step(180)
with s.session(cfg["target"], "target") as q:
    q.execute(
        "select snapshot,sha256 from ward.clinical_roster_v1 where cutoff=%s", (D,)
    )
    z, h = q.fetchone()
    assert s.digest(z) == h
    assert not any(
        item["key"].endswith("/same-doc") for x in z["rows"] for item in x["materials"]
    )
    q.execute(
        "select patient_id from cdm.consultation_record where document_id='same-doc'"
    )
    assert q.fetchall() == [("11",)]
    q.execute(
        "select problem from ward.current_item where k[4]='same-doc' and native[2]='12'"
    )
    assert q.fetchone() == ("source_owner_drift",)
print("跨患者阻断，冻结摘要校验通过")

# 正常修订后消失，再以另一住院号重现。旧文书及封存摘要必须保留。
modify(
    """insert into public.consultation_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,record_time,consultation_time,last_modified_time)
values('WHOLE','11','V','visit-doc','会诊','有效',%s,%s,%s)""",
    (D,) * 3,
)
step(181)
modify(
    "update public.consultation_record set record_content='修订',last_modified_time=%s where document_id='visit-doc'",
    (D + timedelta(hours=2),),
)
step(182)
modify(
    "update public.consultation_record set visit_id='V2' where document_id='visit-doc'"
)
step(183)
modify(
    """insert into public.admission_record(institute_id,patient_id,visit_id,document_id,record_content,document_status,admission_time,last_modified_time)
values('WHOLE','11','V2','A2','入院','有效',%s,%s)""",
    (D,) * 2,
)
step(184)
step(185)
with s.session(cfg["target"], "target") as q:
    q.execute(
        "select visit_id,record_content from cdm.consultation_record where document_id='visit-doc'"
    )
    assert q.fetchall() == [("V", "修订")]
    q.execute(
        "select problem from ward.current_item where k[4]='visit-doc' and native[3]='V2'"
    )
    assert q.fetchone() == ("source_owner_drift",)
    q.execute(
        "select snapshot,sha256 from ward.clinical_roster_v1 where cutoff=%s", (D,)
    )
    doc, sha = q.fetchone()
    assert s.digest(doc) == sha == h
print("合法修订、消失、跨住院改挂、重复执行和历史快照保护通过")

# 观察、事件、修订任一越过截止一微秒都不得可用。
with s.session(cfg["target"], "target") as q:
    q.execute(
        "select event from ward.current_item where t='daily_course_record' and native=ARRAY['FRACTION','1','V']"
    )
    event = q.fetchone()[0]
for field in ("seen", "at", "modified"):
    event0 = dict(event)
    event0[field] = (D + timedelta(microseconds=1)).isoformat()
    cases = s.midnight.group([(event0["native"], None, event0, event0["source"])])
    frozen = s.midnight.export(cases, {}, D, D, s.v.decide, s.v.CACHE)
    assert not frozen["rows"] and frozen["observation_only"][0]["status"] == "CONFLICT"
print("截止后一微秒三类时钟均拦截")
