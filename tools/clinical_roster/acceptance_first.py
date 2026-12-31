"""在 acceptance_r4 的全新临时 PG16 中验证首程两个微秒反例和整秒、缺时、仅提交对照。"""

from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

import ward_service as w


def check_first(cfg, db, cutoff):
    cfg = {
        **cfg,
        "cache_enabled": False,
        "clinical_tables": [*cfg["clinical_tables"], w.FIRST],
    }
    at = cutoff - timedelta(hours=6)
    modified = at + timedelta(hours=2)
    us = timedelta(microseconds=1)
    with closing(db("synclinical")) as c, c, c.cursor() as q:
        q.execute(
            "update daily_course_record set record_time=%s", (at - timedelta(hours=2),)
        )
        q.execute("""create table first_course_record (
          institute_id text, patient_id text, visit_id text, document_id text, is_deleted bit default B'0',
          record_time timestamptz, last_modified_time timestamptz, submit_time timestamptz,
          record_content text, case_characteristic text default '甲', diagnose_based_on text default '乙',
          differential_diagnosis text default '丙', treatment_plan text default '丁',
          primary key(institute_id,document_id));
          grant select on first_course_record to ward295_clinical_ro""")
        q.executemany(
            """insert into first_course_record(institute_id,patient_id,visit_id,document_id,record_time,last_modified_time,submit_time)
                         values ('CL','A',%s,%s,%s,%s,%s)""",
            [
                ("V1", "modified", at, modified + us, None),
                ("V2", "record", at + us, modified, None),
                ("V1", "whole", at, modified, None),
                ("V1", "absent", None, modified, None),
                ("V1", "submitted", None, modified, at),
            ],
        )
    w.install(cfg)

    def tick(minutes):
        with patch.object(
            w,
            "clock",
            return_value=cutoff + timedelta(minutes=minutes, microseconds=321),
        ):
            w.cycle(cfg)

    def read():
        with w.session(cfg["target"], "target") as q:
            q.execute(
                "select snapshot,sha256 from ward.clinical_roster_v1 order by cutoff"
            )
            return q.fetchall()

    tick(-12)
    tick(-6)
    assert read() == []
    with closing(db("synclinical")) as c, c, c.cursor() as q:
        q.execute(
            "update first_course_record set treatment_plan='改',last_modified_time=%s where document_id='modified'",
            (cutoff + timedelta(minutes=1, microseconds=1),),
        )
        q.execute(
            "update first_course_record set is_deleted=B'1' where document_id='record'"
        )
    tick(2)
    previous = read()
    assert previous == read() and len(previous) == 1

    def group(snapshot, kind):
        return {
            m["key"].split("/")[1]: m
            for r in snapshot["rows"]
            for m in r[kind]
            if m["key"].startswith(w.FIRST + "/")
        }

    snapshot, h = previous[0]
    assert w.digest(snapshot) == h and set(group(snapshot, "materials")) == {"whole"}
    content = group(snapshot, "content_only_materials")
    reasons = group(snapshot, "excluded")
    print(
        "首程仅内容",
        sorted(content),
        "时限排除",
        {k: v["reason"] for k, v in reasons.items()},
        flush=True,
    )
    assert set(content) == set(reasons) == {"record", "modified", "absent", "submitted"}
    for key, m in content.items():
        assert m["source"] == "clinical" and m["version"] == w.digest(m["data"])
        assert m["data"]["sections"]["treatment_plan"] == "丁" and m["data"][
            "record_content"
        ].endswith("诊疗计划：丁")
        assert (
            m["seen_exact"]
            == reasons[key]["seen"]
            == (cutoff - timedelta(minutes=12) + 321 * us).isoformat()
        )
        assert m["at"] == m["data"]["record_datetime"] == reasons[key]["at"]
        assert (
            m["modified_at"]
            == m["data"]["last_modified_datetime"]
            == reasons[key]["modified_at"]
        )
    assert (
        content["record"]["at"] == (at + us).isoformat()
        and reasons["record"]["reason"] == "subsecond_at"
    )
    assert (
        content["modified"]["modified_at"] == (modified + us).isoformat()
        and reasons["modified"]["reason"] == "subsecond_modified"
    )
    for k in ["absent", "submitted"]:
        assert content[k]["at"] is None and reasons[k]["reason"] == "missing_event_time"
    assert content["submitted"]["data"]["submit_datetime"] == at.isoformat()
    assert content["absent"]["data"]["submit_datetime"] is None
    for m in [-12, -6, 2]:
        tick(1440 + m)
    results = read()
    assert results == read() and len(results) == 2 and results[:1] == previous
    current = group(results[-1][0], "content_only_materials")
    assert "record" not in current and "record" not in group(
        results[-1][0], "materials"
    )
    assert current["modified"]["version"] != content["modified"]["version"]
    assert current["modified"]["data"]["sections"]["treatment_plan"] == "改"
    print("PASS PG16 首程时间精度、显式来源、章节修订、删除、午夜截面及历史复读")
