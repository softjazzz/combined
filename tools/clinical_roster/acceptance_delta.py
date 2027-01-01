"""独立 PG16 合成规模与真实语句取消，复用 acceptance_r4 创建的临时集群。"""

from contextlib import closing
from datetime import timedelta
from time import perf_counter
from unittest.mock import patch

import psycopg2
import ward_service as w


def check_delta(cfg, db, D):
    cfg = dict(cfg, cache_enabled=False)
    w.install(cfg)

    def source(sql, args=()):
        with closing(db("synclinical")) as c, c, c.cursor() as q:
            q.execute(sql, args)

    source(
        """truncate admission_record,discharge_record,daily_course_record;
    alter table daily_course_record add last_modified_time timestamptz;
    insert into admission_record select 'CL',i::text,'V','A'||i,'synthetic',repeat('A',512),'有效',B'0',%s from generate_series(1,101817) i;
    insert into discharge_record select 'CL',i::text,'V','D'||i,null,'end','有效',B'0',%s from generate_series(8369,101817) i;
    insert into daily_course_record select 'CL',i::text,'V','N'||i,null,repeat('N',512),'有效',B'0',%s,%s from generate_series(1,8368) i""",
        (
            D - timedelta(days=40),
            D - timedelta(days=30),
            D - timedelta(hours=5),
            D - timedelta(hours=4),
        ),
    )

    def tick(m):
        start = perf_counter()
        with patch.object(w, "clock", return_value=D + timedelta(minutes=m)):
            stats = w.cycle(cfg)
        print(m, stats, "seconds", round(perf_counter() - start, 3), flush=True)
        return stats

    def state():
        with w.session(cfg["target"], "target") as q:
            q.execute("""select (select count(*) from ward.cycles),(select count(*) from ward.history),
            (select count(*) from ward.frames),(select count(*) from ward.current_item),
            (select count(*) from cdm.daily_course_record),(select max(checked_at) from ward.roster),
            (select md5(string_agg(md5(m::text),'' order by document_id)) from cdm.daily_course_record m)""")
            return q.fetchone()

    with w.session(cfg["clinical"], "clinical") as q:
        q.execute(
            "select current_setting('transaction_read_only'), current_setting('statement_timeout')"
        )
        assert q.fetchone() == ("on", "2min")
        # 单表高基数探针：强制全范围读取，不改变实际观察的住院范围。
        full = {("CL", str(i), "V") for i in range(1, 101818)}
        saved = []
        for name in ("first", "repeat"):
            begin = perf_counter()
            current = []
            for _, (_, _, body, fp) in w.rows(q, "admission_record", full, saved):
                assert (body is None) == bool(saved)
                current.append(fp[9:])
            assert len(current) == 101817
            print(
                "source",
                name,
                len(current),
                round(perf_counter() - begin, 3),
                flush=True,
            )
            saved = current
    assert tick(-12)["changed"] == 16736
    assert tick(-6)["changed"] == 0
    before = state()
    source(
        """update daily_course_record set record_content='revision',last_modified_time=%s where document_id='N1';
    update daily_course_record set is_deleted=B'1' where document_id='N2';
    insert into daily_course_record values('CL','3','V','new',null,'added','有效',B'0',%s,%s)""",
        (D, D, D),
    )
    with closing(db(w.DB)) as c, c, c.cursor() as q:
        q.execute("""create function public.cancel_test() returns trigger language plpgsql as $$
        begin perform pg_cancel_backend(pg_backend_pid()); perform pg_sleep(1);return new;end $$;
        create trigger cancel_test before insert on ward.cycles for each row execute function public.cancel_test()""")
    try:
        tick(2)
        raise AssertionError("cancel expected")
    except psycopg2.errors.QueryCanceled:
        assert before == state()
        print("PASS cancelled target rollback")
    with closing(db(w.DB)) as c, c, c.cursor() as q:
        q.execute("drop trigger cancel_test on ward.cycles")
    stats = tick(3)
    assert stats["changed"] == 3 and stats["held"] == 1
    assert state()[4] == 8369
    with w.session(cfg["target"], "target") as q:
        q.execute("select count(*) from ward.frozen")
        assert q.fetchone() == (1,)
        q.execute(
            "select record_content from cdm.daily_course_record where document_id='N1'"
        )
        assert q.fetchone() == ("revision",)
    print("PASS initial unchanged insert delete revise rollback recovery freeze")
