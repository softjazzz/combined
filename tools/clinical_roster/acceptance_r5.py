"""复审 repro.py 的安全断言。仅由 acceptance_r4.py 的本机临时集群调用。"""

from contextlib import closing
from datetime import timedelta
import hashlib
import io
import json
import tarfile
import zipfile


def unpack_reader(path, root, head):
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    assert sha == "5ad783d0a110ab5f705465cb9b053f0df743fedfb93c2d859670e7dd28d11dca"
    backend = root / "medqc-running-qc-lab/backend"
    with zipfile.ZipFile(path) as z:
        assert json.loads(z.read("BUILD.json"))["git_commit"] == head
        with tarfile.open(
            fileobj=io.BytesIO(
                z.read("MedQC-Running-QC-296-2379a37fe-DOCKER-R2.tar.gz")
            )
        ) as archive:
            for member in archive:
                if member.isfile() and member.name.startswith(
                    "medqc-running-qc-lab/backend/app/"
                ):
                    dest = (root / member.name).resolve()
                    assert dest.is_relative_to(backend)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(archive.extractfile(member).read())
    print("DOCKER-R2", sha, head)
    return backend


def regression(w, cfg, db, tick, freeze, a, D, stored_before, attest, N):
    from app.services.running_qc_inpatient_adapter import (
        InpatientRosterUnavailableError,
    )

    def sql(name, statement, args=()):
        with closing(db(name)) as c, c, c.cursor() as q:
            q.execute(statement, args)
            return q.rowcount

    def blocked(at):
        try:
            a.read_frozen_snapshot(at)
        except InpatientRosterUnavailableError as e:
            assert e.code == "inpatient_roster_no_frozen_snapshot"
        else:
            raise AssertionError("blocked batch readable")

    def cycles():
        with w.session(cfg["target"], "target") as q:
            q.execute("select count(*) from ward.cycles")
            return q.fetchone()[0]

    def revoke(tag):
        assert (
            sql(
                "postgres",
                "delete from proof.report_owner where interface_name='web.exam_item_report' and event_id=%s",
                (tag,),
            )
            == 1
        )

    # 有真实候选时，不能把连接或权限故障视作单条材料错误。
    start = cycles()
    for role in ("cache", "evidence"):
        cfg[role]["oid"] += 1
        try:
            tick(D + timedelta(minutes=3))
        except ValueError as exc:
            assert str(exc) == "identity"
        else:
            raise AssertionError(role)
        cfg[role]["oid"] -= 1
    sql("syncache", "revoke select on cache_raw.source_record from ward295_cache_ro")
    try:
        tick(D + timedelta(minutes=3))
    except w.psycopg2.errors.InsufficientPrivilege:
        pass
    else:
        raise AssertionError("grant")
    sql("syncache", "grant select on cache_raw.source_record to ward295_cache_ro")
    assert cycles() == start
    print("PASS active Cache and evidence wrong OID, Cache SELECT denied: zero commits")

    revoke("SYN0")
    match = " where interface_name='web.exam_item_report' and payload->>'record_content'='SYN0'"
    assert (
        sql(
            "syncache",
            "update cache_raw.source_record set payload=payload-'exam_item_id'" + match,
        )
        == 1
    )
    result = tick(D + timedelta(minutes=4))
    assert (
        result["cache_rejected"] == {"web.exam_item_report:exam_item_id": 1}
        and cycles() == start + 1
    )
    blocked(D)
    x = freeze(1)
    assert len(x) == 6 and x[0]["exam_item_report"] == []
    assert all(
        x[i][t] == ["SYN" + str(i)]
        for i in (0, 1, 2, 5)
        for t in w.v.CACHE
        if i or t != "exam_item_report"
    )
    print(
        "X2 PASS invalid exam_item_id: 1 isolated, 11 reports, 6 Clinical; old batch blocked"
    )

    assert (
        sql(
            "syncache",
            """update cache_raw.source_record set payload=jsonb_set(payload,'{exam_item_id}',to_jsonb('ITEM'::text))"""
            + match,
        )
        == 1
    )
    at = D + timedelta(days=1)
    revoke("SYN1")
    assert not tick(at + timedelta(minutes=5))["cache_rejected"]
    blocked(at)
    blocked(D)
    assert a.read_frozen_snapshot(D - timedelta(days=2))["rows"]
    with w.session(cfg["target"], "target") as q:
        q.execute(
            "select snapshot,reason from ward.frozen join ward.blocked_batch b on b.batch=batch_id where cutoff=%s",
            (D,),
        )
        assert q.fetchone() == (stored_before, "cross_source_evidence_lost")
    attest()
    tick(at + timedelta(minutes=6))
    blocked(at)
    blocked(D)
    print(
        "X3 PASS separate valid-shape event revocation; immutable audit and no resurrection"
    )

    assert len(freeze(2)) == 6
    at = D + timedelta(days=2)
    cfg["cache"]["oid"] += 1
    good = cfg["verified_pairs"]
    cfg["verified_pairs"] = []
    assert w.preflight(cfg)["verified_pairs"] == 0
    before = cycles()
    tick(at + timedelta(minutes=3))
    assert cycles() == before + 1
    blocked(at)
    cfg.update(verified_pairs=good, cache_enabled=False)
    del cfg["cache"]
    del cfg["evidence"]
    assert not w.preflight(cfg)["verified_pairs"]
    clinical = freeze(3)
    assert len(clinical) == 6 and all(not any(x.values()) for x in clinical.values())
    print(
        "X1 PASS empty with wrong OID and explicit off without Cache/evidence: 6 Clinical only; revoked batch blocked"
    )

    at = D + timedelta(days=3)
    assert (
        sql(
            "synclinical",
            """insert into discharge_record values('CL','A','V1','OUT1','synthetic','synthetic','有效',B'0',%s)""",
            (at + timedelta(minutes=7),),
        )
        == 1
    )
    for day in (0, 16, 17, 18):
        tick(at + timedelta(days=day, minutes=10))
        with w.session(cfg["target"], "target") as q:
            q.execute("select status from ward.roster where native=%s", (list(N[0]),))
            assert q.fetchone() == ("OUT",)
            q.execute(
                "select count(*) from ward.history where t='exam_item_report' and k[2]='A' and k[3]='V1'"
            )
            assert q.fetchone()[0] > 0
            print("X4 PASS day", day, "OUT history retained")
