"""仅隔离 PG16，使用真正的出院发布、Clinical 源、Raw、CDM 及回执。"""
from contextlib import closing
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401
from test_phase1_postgres import DAY, prepare, read, row, send, write

from medqc_ingest import cli as root_cli
from medqc_ingest import clinical_consult as cc
from medqc_ingest.clinical_consult import (
    NAME,
    REV,
    SPEC,
    VisitIndexPolicy,
    collect,
    discover_discharge_proof,
)
from medqc_ingest.config import PostgresSettings
from medqc_ingest.domain import IngestError

HOST = ("HOST", "001", "002")
NATIVE = ("SITE", "001", "002")
POLICY = VisitIndexPolicy("HOST", "SITE", DAY, "isolated", "pg16")
APPROVAL = "SYNC-CONSULT-PG16-01"


@pytest.fixture
def setup(databases):  # noqa: F811
    settings, _ = databases
    i, c, s = settings
    discharge = prepare(settings, "discharge_record")
    web = prepare(settings, "consultation_record")
    write(c, """ALTER TABLE cdm.consultation_record ADD COLUMN record_time timestamptz;
    CREATE SCHEMA IF NOT EXISTS sync_material;
    CREATE TABLE sync_material.daily_dual_binding(
    institute_id text,patient_id text,visit_id text,native_institute_id text,
    native_patient_id text,native_visit_id text,PRIMARY KEY(institute_id,patient_id,visit_id),
    UNIQUE(native_institute_id,native_patient_id,native_visit_id))""")
    # 不再手工 INSERT sync_ops.source_interface：直接验证 migrations/011_clinical_consult_interface.sql 生效
    write(s, """CREATE SCHEMA cache;
    CREATE TABLE cache.clinical_patient_visit_cache_data(institute_id text,patient_id text,visit_id text);
    CREATE TABLE public.consultation_record(institute_id text, patient_id text, visit_id text,
    document_id text,visit_type text,record_content text,record_time timestamptz,
    last_modifier text,last_modifier_id text,last_modified_time timestamptz,update_time timestamptz,
    is_deleted bit(1),record_status text,document_status text,PRIMARY KEY(institute_id,document_id))""")
    item = row(discharge, institute_id="HOST", patient_id="001", visit_id="002", document_id="D",
               discharge_date=DAY, record_content="出院")
    batch, published = send(settings, discharge, [item])
    op = read(c, "SELECT operation_id::text FROM sync_delivery.operation WHERE interface_name=%s",
              (discharge.name,))[0][0]
    proof = dict(batch=batch.batch_id, operation=op, selected=published.selected, written=published.written)
    return settings, web, proof, discharge


def add(source, doc="N1", body="会诊申请\n  原文", deleted="0", status=None):
    write(source, """INSERT INTO public.consultation_record VALUES
    ('SITE','001','002',%s,'I',%s,'2025-12-14 21:00+00','甲','01',
     '2025-12-14 20:00+00','2025-12-14 21:00+00',%s,%s,NULL)""",
          (doc, body, deleted, status))


def run(setup, *, execute=True, approval_ref=APPROVAL, index_source=None):
    return collect(
        setup[0],
        POLICY,
        date.fromisoformat(DAY),
        setup[2],
        enabled=True,
        execute=execute,
        approval_ref=approval_ref,
        index_source=index_source,
    )


def index(s):
    write(s, "INSERT INTO cache.clinical_patient_visit_cache_data VALUES(%s,%s,%s)", NATIVE)


def bind(c, native=NATIVE):
    write(c, "INSERT INTO sync_material.daily_dual_binding VALUES(%s,%s,%s,%s,%s,%s)", HOST + native)


@pytest.mark.parametrize("existing", [False, True])
def test_no_daily(setup, existing):
    (i, c, s), _, proof, _ = setup
    with pytest.raises(IngestError, match="consult_disabled"):
        collect(setup[0], POLICY, date.fromisoformat(DAY), proof)
    if existing:
        bind(c)
    else:
        index(s)
    add(s)
    add(s, "N2", "独立第二篇")
    assert run(setup) == {"inserted": 2}
    assert run(setup) == {"unchanged": 2}
    assert read(c, "SELECT * FROM sync_material.daily_dual_binding") == [HOST + NATIVE]
    assert read(c, "SELECT document_id,record_content,(record_time AT TIME ZONE 'Asia/Shanghai')::text FROM cdm.consultation_record ORDER BY 1") == [
        ("N1", "会诊申请\n  原文", "2025-12-15 05:00:00"),
        ("N2", "独立第二篇", "2025-12-15 05:00:00"),
    ]
    assert read(i, "SELECT payload->>'is_deleted',payload->>'institute_id' FROM cache_raw.source_record WHERE interface_name=%s", (NAME,)) == [("0", "SITE")] * 2
    assert read(c, "SELECT count(*) FROM sync_delivery.receipt WHERE interface_name=%s", (NAME,)) == [(2,)]
    assert read(i, "SELECT count(*) FROM sync_delivery.pending WHERE interface_name=%s AND desired>acknowledged", (NAME,)) == [(0,)]


@pytest.mark.parametrize("mode", ["missing", "conflict", "reverse_conflict", "wrong_target", "wrong_institute"])
def test_identity(setup, mode):
    (i, c, s), _, proof, _ = setup
    add(s)
    if mode not in {"missing", "wrong_institute"}:
        index(s)
    if mode == "conflict":
        bind(c, ("SITE", "999", "002"))
    elif mode == "reverse_conflict":
        write(c, "INSERT INTO sync_material.daily_dual_binding VALUES(%s,%s,%s,%s,%s,%s)",
              ("HOST", "888", "002") + NATIVE)
    if mode == "wrong_target":
        write(c, "UPDATE cdm.discharge_record SET patient_id='X'")
        assert run(setup) == {}
    elif mode == "wrong_institute":
        other = VisitIndexPolicy("OTHER", "SITE", DAY, "isolated", "pg16")
        assert collect(setup[0], other, date.fromisoformat(DAY), proof, enabled=True, execute=True, approval_ref=APPROVAL) == {"institution_mismatch": 1}
    else:
        assert run(setup) == {"binding_review": 1}
    assert not read(i, "SELECT 1 FROM cache_raw.source_record WHERE interface_name=%s", (NAME,))
    assert not read(c, "SELECT 1 FROM cdm.consultation_record")


def test_default_disabled_and_formal_isolated_endpoint_rejected(setup):
    _, _, proof, _ = setup
    with pytest.raises(IngestError, match="consult_disabled"):
        collect(setup[0], POLICY, date.fromisoformat(DAY), proof)
    # 隔离库端点不能冒充 formal 模式
    formal = VisitIndexPolicy("HOST", "SITE", DAY, "formal", "pg16")
    with pytest.raises(IngestError, match="standard_production_endpoint"):
        collect(setup[0], formal, date.fromisoformat(DAY), proof, enabled=True)


def test_lifecycle(setup):
    (i, c, s), _, _, _ = setup
    index(s)
    add(s)
    add(s, "N2", "删除", "1", "删除")
    add(s, "N3", " \n\t  ")
    add(s, "N3B", "医师签名：")
    add(s, "N3C", "我科已执行")
    add(s, "N4", "未确认", "0", "撤销")
    write(s, """INSERT INTO public.consultation_record VALUES
    ('SITE','001','002','N5','I','缺时间原文',NULL,'甲','01',
     '2025-12-14 20:00+00','2025-12-14 21:00+00','0',NULL,NULL)""")
    assert run(setup) == dict(inserted=2, deleted=1, template_review=2, status_review=1, time_review=1)
    write(s, "UPDATE public.consultation_record SET record_content='修订',last_modified_time=now() WHERE document_id='N1'")
    assert run(setup)["version_or_identity_conflict"] == 1
    write(s, "UPDATE public.consultation_record SET is_deleted=B'1' WHERE document_id='N1'")
    assert run(setup)["delete_review"] == 1
    assert read(c, "SELECT document_id,record_content FROM cdm.consultation_record ORDER BY 1") == [
        ("N1", "会诊申请\n  原文"),
        ("N3C", "我科已执行"),
    ]
    assert read(i, "SELECT count(*) FROM sync_delivery.revision WHERE interface_name=%s", (NAME,)) == [(2,)]


@pytest.mark.parametrize("first", [True, False])
def test_web(setup, first):
    (i, c, s), web, _, _ = setup
    index(s)
    add(s)
    cache = row(web, institute_id="HOST", patient_id="001", visit_id="002", documentid="N1", recordcontent="Cache原文")
    if first:
        send(setup[0], web, [cache])
        assert run(setup) == {"target_conflict": 1}
        assert read(c, "SELECT record_content FROM cdm.consultation_record") == [("Cache原文",)]
    else:
        assert run(setup) == {"inserted": 1}
        with pytest.raises(IngestError, match="consult_clinical_owner"):
            send(setup[0], web, [cache])
        assert read(c, "SELECT record_content FROM cdm.consultation_record") == [("会诊申请\n  原文",)]


def test_web_duplicate_body_and_independent_cache_preserved(setup):
    """不同文号同正文拦截防重复；不同文号不同正文的独立 Cache 会诊正常保留。"""
    (i, c, s), web, _, _ = setup
    index(s)
    add(s, "N1", "会诊意见：建议完善动态心电图。")
    assert run(setup) == {"inserted": 1}

    dup_cache = row(web, institute_id="HOST", patient_id="001", visit_id="002",
                    documentid="W-DUP", recordcontent="会诊意见：建议完善动态心电图。")
    with pytest.raises(IngestError, match="consult_clinical_duplicate"):
        send(setup[0], web, [dup_cache])

    indep_cache = row(web, institute_id="HOST", patient_id="001", visit_id="002",
                      documentid="W-OK", recordcontent="另一科室独立会诊记录。")
    send(setup[0], web, [indep_cache])
    assert read(c, "SELECT document_id,record_content FROM cdm.consultation_record ORDER BY 1") == [
        ("N1", "会诊意见：建议完善动态心电图。"),
        ("W-OK", "另一科室独立会诊记录。"),
    ]

    add(s, "N-DUP-OF-WEB", "另一科室独立会诊记录。")
    assert run(setup) == {"unchanged": 1, "target_conflict": 1}


def test_cross_visit_document_id_collision_blocked(setup):
    """同机构不同住院出现相同 document_id（即使删除态）严禁跨病例覆盖或归为 delete_review。"""
    (i, c, s), _, proof1, discharge = setup
    index(s)
    add(s, "N1", "病例1会诊正文")
    assert run(setup) == {"inserted": 1}
    write(s, "DELETE FROM public.consultation_record WHERE document_id='N1'")
    write(s, "INSERT INTO cache.clinical_patient_visit_cache_data VALUES('SITE','002','009')")
    write(s, """INSERT INTO public.consultation_record VALUES
    ('SITE','002','009','N1','I','病例2复用文号','2025-12-14 21:00+00','甲','01',
     '2025-12-14 20:00+00','2025-12-14 21:00+00','1','删除',NULL)""")
    item2 = row(discharge, institute_id="HOST", patient_id="002", visit_id="009",
                document_id="D2", discharge_date=DAY, record_content="出院2")
    batch2, pub2 = send(setup[0], discharge, [item2])
    op2 = read(c, "SELECT operation_id::text FROM sync_delivery.operation WHERE interface_name=%s AND operation_id::text <> %s",
               (discharge.name, proof1["operation"]))[0][0]
    proof2 = dict(batch=batch2.batch_id, operation=op2, selected=pub2.selected, written=pub2.written)
    res = collect(setup[0], POLICY, date.fromisoformat(DAY), proof2, enabled=True, execute=True, approval_ref=APPROVAL)
    assert res["version_or_identity_conflict"] == 1
    assert "delete_review" not in res
    assert read(c, "SELECT patient_id,visit_id,document_id FROM cdm.consultation_record") == [("001", "002", "N1")]


def test_40_plus_4_catalog_unchanged():
    """新增 Clinical 会诊合同不污染原 40+4 默认调度目录。"""
    from medqc_ingest.control.accepted import AcceptedManualCatalog

    specs = AcceptedManualCatalog().get("accepted_manual").specs
    assert NAME not in specs
    assert "web.consultation_record" in specs
    assert len(specs) == 40


def test_separate_index_source_without_cache_schema_on_clinical_source(setup):
    """现场 clinical_data 无 cache schema 时，通过独立 index_source 连接完成住院核验与落库。"""
    (i, c, s), _, proof, _ = setup
    write(s, "DROP SCHEMA cache CASCADE")
    add(s, "N1", "会诊意见：建议加用阿司匹林。我科已执行具体医嘱。")
    write(c, "CREATE SCHEMA IF NOT EXISTS cache")
    write(c, "CREATE TABLE cache.clinical_patient_visit_cache_data(institute_id text,patient_id text,visit_id text)")
    write(c, "INSERT INTO cache.clinical_patient_visit_cache_data VALUES(%s,%s,%s)", NATIVE)

    assert run(setup, index_source=c) == {"inserted": 1}
    assert run(setup, index_source=c) == {"unchanged": 1}
    assert read(c, "SELECT * FROM sync_material.daily_dual_binding") == [(*HOST, *NATIVE)]
    assert read(c, "SELECT document_id,record_content FROM cdm.consultation_record") == [
        ("N1", "会诊意见：建议加用阿司匹林。我科已执行具体医嘱。")
    ]


def test_missing_visit_index_table_fail_closed_and_reuses_existing_binding(setup):
    """源库及索引连接均无 cache.clinical_patient_visit_cache_data 时：无绑定安全隔离，有绑定正常复用。"""
    (i, c, s), _, _, _ = setup
    write(s, "DROP SCHEMA cache CASCADE")
    add(s, "N1", "会诊意见：建议复查电解质。")

    assert run(setup) == {"visit_index_unavailable": 1}
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]
    assert read(i, "SELECT count(*) FROM cache_raw.source_record WHERE interface_name=%s", (NAME,)) == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_material.daily_dual_binding") == [(0,)]

    write(c, "INSERT INTO sync_material.daily_dual_binding VALUES(%s,%s,%s,%s,%s,%s)", (*HOST, *NATIVE))
    assert run(setup) == {"inserted": 1}
    assert read(c, "SELECT document_id FROM cdm.consultation_record") == [("N1",)]


def test_migration_011_registered_and_idempotent(setup):
    """验证 011_clinical_consult_interface.sql 自动登记、默认禁用且重复执行完全幂等。"""
    (i, _, _), _, _, _ = setup
    rows = read(
        i,
        "SELECT procedure_name,argument_count,key_fields,publish_target,is_enabled,evidence_version "
        "FROM sync_ops.source_interface WHERE interface_name=%s",
        (NAME,),
    )
    assert rows == [(NAME, 1, list(SPEC.key_fields), SPEC.publish_target, False, REV)]
    sql_text = (ROOT / "migrations/011_clinical_consult_interface.sql").read_text(encoding="utf-8")
    write(i, sql_text)
    rows_after = read(
        i,
        "SELECT procedure_name,argument_count,key_fields,publish_target,is_enabled,evidence_version "
        "FROM sync_ops.source_interface WHERE interface_name=%s",
        (NAME,),
    )
    assert rows_after == rows


def test_default_execute_is_readonly_preview_and_matches_execute(setup):
    """默认 execute=False 预演零写入，且 would_insert 与后续 execute=True 实际 inserted 完全一致。"""
    (i, c, s), _, proof, _ = setup
    index(s)
    add(s, "N1", "会诊意见：建议加用美托洛尔。")
    add(s, "N1-DUP-BODY", "会诊意见：建议加用美托洛尔。")  # 同批同正文不同文号 -> target_conflict
    add(s, "N2", "独立第二篇会诊意见。")
    add(s, "N3-DEL", "已删记录", "1", "删除")
    add(s, "N4-BLK", "医师签名：")
    add(s, "N5-ST", "未知状态", "0", "撤销")
    write(s, """INSERT INTO public.consultation_record VALUES
    ('SITE','001','002','N6-NT','I','缺时间',NULL,'甲','01',
     '2025-12-14 20:00+00','2025-12-14 21:00+00','0',NULL,NULL)""")

    # 默认不传 execute（即 execute=False）且不传 approval_ref：全程只读预演
    preview = collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True)
    assert preview == dict(
        would_insert=2,
        target_conflict=1,
        deleted=1,
        template_review=1,
        status_review=1,
        time_review=1,
    )
    # 预演后 4 张目标表均为 0 变更
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_material.daily_dual_binding") == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_delivery.receipt WHERE interface_name=%s", (NAME,)) == [(0,)]
    assert read(i, "SELECT count(*) FROM cache_raw.source_record WHERE interface_name=%s", (NAME,)) == [(0,)]

    # 正式受控执行后 inserted == preview["would_insert"]
    executed = run(setup, execute=True, approval_ref="SYNC-CONSULT-20261225-01")
    assert executed == dict(
        inserted=2,
        target_conflict=1,
        deleted=1,
        template_review=1,
        status_review=1,
        time_review=1,
    )
    # 执行后再次预演应返回 unchanged，不再报告 would_insert
    preview_after = collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True)
    assert preview_after == dict(
        unchanged=2,
        target_conflict=1,
        deleted=1,
        template_review=1,
        status_review=1,
        time_review=1,
    )


@pytest.mark.parametrize("bad_ref", [None, "", "   ", "bad space", "../escape", "中文审批号"])
def test_execute_requires_valid_approval_ref(setup, bad_ref):
    """execute=True 缺少或非法 approval_ref 必须拦截且 0 写入。"""
    (i, c, s), _, proof, _ = setup
    index(s)
    add(s, "N1", "会诊意见：建议复查。")
    with pytest.raises(IngestError, match="consult_approval_ref"):
        collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True, execute=True, approval_ref=bad_ref)
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_material.daily_dual_binding") == [(0,)]


def test_formal_validation_positive_and_negative(monkeypatch, tmp_path):
    """验证 formal 模式下端点、写角色、只读源事务、环境变量及审批号正反例（不连真实 5432/生产库）。"""
    pw = tmp_path / "pw"
    pw.write_text("x", encoding="utf-8")
    formal_policy = VisitIndexPolicy("HOST", "SITE", DAY, "formal", "FORMAL-INIT-01")
    ingest = PostgresSettings("127.0.0.1", 5432, "medqc_sync_ingest", "medqc_sync", pw)
    cdm_writer = PostgresSettings("127.0.0.1", 5432, "medqc_sync_cdm", "medqc_sync", pw)
    cdm_reader = PostgresSettings("127.0.0.1", 5432, "medqc_sync_cdm", "medqc_cdm_reader", pw)
    source = PostgresSettings("10.0.0.10", 5432, "clinical_data", "medqc_clinical_reader", pw)

    class _FakeCursor:
        def __init__(self, cfg, readonly_on=True, major=16):
            self.cfg = cfg
            self.readonly_on = readonly_on
            self.major = major
            self._result = None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            if "server_version_num" in sql:
                self._result = (self.cfg.database, self.cfg.user, self.major * 10000 + 4, self.cfg.port)
            elif "transaction_read_only" in sql:
                self._result = (self.cfg.database, "on" if self.readonly_on else "off")

        def fetchone(self):
            return self._result

    class _FakeConn:
        def __init__(self, cfg, **kw):
            self.cfg = cfg
            self.kw = kw

        def cursor(self):
            return _FakeCursor(self.cfg, **self.kw)

        def close(self):
            pass

    # 1) 正例：formal 预演允许只读 cdm 角色；formal 执行要求 cdm.user == medqc_sync 且合法审批号
    monkeypatch.setattr(cc, "_connect", lambda cfg, *a, **kw: _FakeConn(cfg))
    cc._validate((ingest, cdm_reader, source), formal_policy, execute=False)
    cc._validate((ingest, cdm_writer, source), formal_policy, execute=True, approval_ref="SYNC-CONSULT-20261225-01")

    # 2) 反例：formal execute 非 medqc_sync 写角色拒绝
    with pytest.raises(IngestError, match="consult_writer_role"):
        cc._validate((ingest, cdm_reader, source), formal_policy, execute=True, approval_ref="SYNC-CONSULT-20261225-01")

    # 3) 反例：formal 错误端口 / 错误库名 / 非 clinical_data 源库拒绝
    with pytest.raises(IngestError, match="standard_production_endpoint"):
        cc._validate((replace(ingest, port=62996), cdm_writer, source), formal_policy, execute=False)
    with pytest.raises(IngestError, match="consult_formal_source"):
        bad_src = PostgresSettings("127.0.0.1", 62996, "medqc_sync_control_acceptance_20991101123456", "u", pw)
        cc._validate((ingest, cdm_writer, bad_src), formal_policy, execute=False)

    # 4) 反例：PGHOSTADDR / PGSERVICE 环境变量劫持拒绝
    monkeypatch.setenv("PGHOSTADDR", "10.9.9.9")
    with pytest.raises(IngestError, match="consult_endpoint_env"):
        cc._validate((ingest, cdm_writer, source), formal_policy, execute=False)
    monkeypatch.delenv("PGHOSTADDR")

    # 5) 反例：源端未处于 transaction_read_only='on' 拒绝
    monkeypatch.setattr(cc, "_connect", lambda cfg, *a, **kw: _FakeConn(cfg, readonly_on=False))
    with pytest.raises(IngestError, match="consult_source_readonly"):
        cc._validate((ingest, cdm_reader, source), formal_policy, execute=False)

    # 6) 反例：目标库主版本非 PG16 拒绝
    monkeypatch.setattr(cc, "_connect", lambda cfg, *a, **kw: _FakeConn(cfg, major=15))
    with pytest.raises(IngestError, match="consult_formal_target"):
        cc._validate((ingest, cdm_reader, source), formal_policy, execute=False)


def test_discover_discharge_proof_and_cli_controls(setup, monkeypatch, tmp_path, capsys):
    """验证单日出院证明自动解析、CLI 默认关闭保护、--preview 零写入与 --execute 受控落库。"""
    (i, c, s), _, proof, _ = setup
    index(s)
    add(s, "N1", "会诊意见：建议加用氯吡格雷75mg qd。")

    # 1) 自动解析单日出院证明与无记录日期拦截
    assert discover_discharge_proof(i, c, date.fromisoformat(DAY)) == proof
    with pytest.raises(IngestError, match="consult_discharge_proof_missing"):
        discover_discharge_proof(i, c, date(2025, 12, 16))

    fake_runtime = SimpleNamespace(
        load_bindings=lambda: {
            "clinical_primary_pilot": SimpleNamespace(enabled=True, ingest=i, cdm=c, source=s),
            "daily_dual": SimpleNamespace(visit_index=POLICY),
        }
    )
    monkeypatch.setattr(cc.ControlRuntime, "load", lambda path, role="worker": fake_runtime)
    cfg = tmp_path / "worker.json"
    cfg.write_text("{}", encoding="utf-8")

    # 2) 默认未传 --enable -> 拒绝 consult_disabled 且 0 写入
    assert cc.main(["--worker-config", str(cfg), "--day", DAY, "--preview"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "consult_disabled"
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]

    # 3) --enable --execute 缺少 --approval-ref -> 拒绝 consult_approval_ref
    assert cc.main(["--worker-config", str(cfg), "--day", DAY, "--enable", "--execute"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "consult_approval_ref"
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]

    # 4) 经 medqc-ingest clinical-consult 子命令执行 --enable --preview -> 零写入 + 输出脱敏报告
    out_preview = tmp_path / "preview.json"
    assert root_cli.main([
        "clinical-consult",
        "--worker-config", str(cfg),
        "--day", DAY,
        "--enable",
        "--preview",
        "--output", str(out_preview),
    ]) == 0
    preview_payload = json.loads(capsys.readouterr().out)
    assert preview_payload["mode"] == "preview"
    assert preview_payload["counts"] == {"would_insert": 1}
    assert preview_payload["proof"] == proof
    assert json.loads(out_preview.read_text(encoding="utf-8")) == preview_payload
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_material.daily_dual_binding") == [(0,)]

    # 5) 显式 --enable --execute --approval-ref -> 成功落库且二次执行幂等 unchanged
    assert cc.main([
        "--worker-config", str(cfg),
        "--day", DAY,
        "--enable",
        "--execute",
        "--approval-ref", "SYNC-CONSULT-20261225-01",
    ]) == 0
    exec_payload = json.loads(capsys.readouterr().out)
    assert exec_payload["mode"] == "execute"
    assert exec_payload["approval_ref"] == "SYNC-CONSULT-20261225-01"
    assert exec_payload["counts"] == {"inserted": 1}
    assert read(c, "SELECT document_id FROM cdm.consultation_record") == [("N1",)]


def test_daily_followup_consult_config_defaults_and_fail_closed(tmp_path):
    """验证 daily_dual.clinical_consult 默认关闭向后兼容、非 bool 与缺 visit_index 均 fail-closed。"""
    from medqc_ingest.control.daily_followup import DailyFiles
    from medqc_ingest.control.models import ControlError

    base_cfg = {
        "state_directory": str(tmp_path),
        "four_documents": True,
        "discharge_roster": True,
        "visit_index": {
            "business_institute": "HOST",
            "clinical_institute": "SITE",
            "first_discharge_day": DAY,
            "target": "isolated",
            "approval_ref": "PG16-DAILY",
        },
    }
    # 1) 旧配置未包含 clinical_consult 键 -> 严格默认 False，完全向后兼容
    loaded_default = DailyFiles.load(base_cfg)
    assert loaded_default.clinical_consult is False

    # 2) 显式 False -> 正常加载
    assert DailyFiles.load({**base_cfg, "clinical_consult": False}).clinical_consult is False

    # 3) 显式 True + visit_index -> 正常加载且生成 64 位策略摘要
    loaded_enabled = DailyFiles.load({**base_cfg, "clinical_consult": True})
    assert loaded_enabled.clinical_consult is True
    digest = loaded_enabled.consult_policy_digest()
    assert len(digest) == 64 and digest == loaded_enabled.consult_policy_digest()

    # 4) 非 bool 值 -> fail-closed
    for bad in ("true", "false", 1, 0, None, {}, []):
        with pytest.raises(ControlError) as exc:
            DailyFiles.load({**base_cfg, "clinical_consult": bad})
        assert exc.value.location == "daily_dual_clinical_consult"

    # 5) 开启 clinical_consult 但缺少 visit_index -> fail-closed
    no_policy_cfg = {
        "state_directory": str(tmp_path),
        "case_bindings": str(tmp_path / "bindings.csv"),
        "clinical_consult": True,
    }
    with pytest.raises(ControlError) as exc:
        DailyFiles.load(no_policy_cfg)
    assert exc.value.location == "daily_dual_clinical_consult"


def test_daily_followup_consult_end_to_end_pg16(setup, tmp_path):
    """隔离 PG16 端到端验证每日出院随动：默认不触发、开启后自动补写、保护既有 Cache、幂等重放与失败可观测。"""
    from datetime import datetime, timedelta, timezone
    from medqc_ingest.config import PassfilePostgresSettings
    from medqc_ingest.control.admission import AdmissionService
    from medqc_ingest.control.daily_followup import (
        CONSULT_INTERFACE,
        DailyFiles,
        DailyFollowups,
        execute_daily,
    )
    from medqc_ingest.control.models import Actor, ControlError
    from medqc_ingest.control.pipeline import PipelineBinding, PipelineExecutor
    from medqc_ingest.control.postgres import PostgresJobRepository
    from medqc_ingest.control.primary_pilot import PilotBinding
    from medqc_ingest.control.profiles import ProfileCatalog
    from medqc_ingest.control.runner import JobRunner, UnitFailure
    from medqc_ingest.control.scheduler import Scheduler
    from test_clinical_daily_postgres import FixedSource

    (i, c, s), web, _, discharge = setup
    # 预置控制面库表（复用独立源库挂载 sync_control schema，隔离 62996 集群）
    for migration in sorted((ROOT / "control_migrations").glob("*.sql")):
        write(s, migration.read_text(encoding="utf-8"))
    write(s, "GRANT USAGE ON SCHEMA sync_control TO synthetic_worker")
    write(s, "GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control TO synthetic_worker")
    passfile = tmp_path / "synthetic.pgpass"
    passfile.write_text(f"127.0.0.1:{s.port}:*:synthetic_worker:synthetic\n", encoding="ascii")
    passfile.chmod(0o600)
    control_pg = PassfilePostgresSettings("127.0.0.1", s.port, s.database, "synthetic_worker", passfile)
    queue = PostgresJobRepository(control_pg)
    catalog = ProfileCatalog(
        {
            "accepted_manual": {
                "enabled": True,
                "ready": True,
                "projection_revision": "discharge-time-v1",
            }
        }
    )
    now = datetime(2025, 12, 16, 2, 0, tzinfo=timezone.utc)  # 上海 2025-12-16 10:00，覆盖前一日 2025-12-15
    admission = AdmissionService(catalog, queue, clock=lambda: now)

    # 预置：1 条独立 Cache 已有会诊（必须保留不被覆盖）+ 1 条 Clinical 缺失会诊 + 1 条同正文冲突
    index(s)
    cache_existing = row(
        web,
        institute_id="HOST",
        patient_id="001",
        visit_id="002",
        documentid="W-KEEP",
        recordcontent="既有Cache独立会诊记录，不可覆盖。",
    )
    send(setup[0], web, [cache_existing])
    add(s, "N-NEW", "Clinical新增会诊意见：建议加用美托洛尔。")
    add(s, "N-DUP-CACHE", "既有Cache独立会诊记录，不可覆盖。")

    base_daily_cfg = {
        "state_directory": str(tmp_path),
        "four_documents": True,
        "discharge_roster": True,
        "visit_index": {
            "business_institute": "HOST",
            "clinical_institute": "SITE",
            "first_discharge_day": DAY,
            "target": "isolated",
            "approval_ref": "PG16-AUTO",
        },
    }
    binding = PilotBinding(True, "synthetic-consult", {}, (), s, i, c)

    class _DischargeSource(FixedSource):
        def query(self, spec, arguments):
            self.rows = [
                row(
                    discharge,
                    institute_id="HOST",
                    patient_id="001",
                    visit_id="002",
                    document_id="D",
                    discharge_date=DAY,
                    record_content="出院",
                )
            ]
            return super().query(spec, arguments)

    cache_binding = PipelineBinding(
        SimpleNamespace(adapter="synthetic", host="127.0.0.1", port=1, namespace="test", user="synthetic"),
        i,
        c,
        delivery_revision="discharge-time-v1",
    )

    def make_runner(files_obj):
        return JobRunner(
            queue,
            PipelineExecutor(
                catalog,
                {
                    "accepted_manual": cache_binding,
                    "daily_dual": files_obj,
                    "clinical_primary_pilot": binding,
                },
                source_factory=lambda _: _DischargeSource([]),
            ),
        )

    # 通过控制面发布 web.discharge_record，使 latest_daily_cache_units 具备真实已验证回执
    actor = Actor("synthetic", frozenset({"run"}))
    admission.submit(
        {
            "profile": "accepted_manual",
            "interfaces": ["web.discharge_record"],
            "mode": "replay",
            "plan_version": 2,
            "publish": True,
            "start_date": DAY,
            "end_date": DAY,
        },
        actor,
        "discharge-day-seed",
    )
    seed_job = queue.claim("consult-worker")
    seed_out = make_runner(DailyFiles.load(base_daily_cfg)).run(seed_job)
    assert seed_out["status"] == "succeeded", (seed_out, queue.units(seed_job["job_id"]))

    # 1) 默认关闭 clinical_consult=False：tick 后队列中无任何会诊随动任务，CDM 不新增
    files_off = DailyFiles.load(base_daily_cfg)
    followups_off = DailyFollowups(Scheduler(queue, admission), queue, files_off)
    followups_off.tick(now)
    assert queue.claim("consult-worker") is None
    assert read(c, "SELECT document_id FROM cdm.consultation_record") == [("W-KEEP",)]

    # 2) 显式开启 clinical_consult=True：tick 自动入队并由 JobRunner 执行补写
    files_on = DailyFiles.load({**base_daily_cfg, "clinical_consult": True})
    followups_on = DailyFollowups(Scheduler(queue, admission), queue, files_on)
    followups_on.tick(now + timedelta(minutes=2))
    consult_job = queue.claim("consult-worker")
    assert consult_job is not None
    assert consult_job["request"]["interfaces"] == [CONSULT_INTERFACE]
    outcome = make_runner(files_on).run(consult_job)
    assert outcome["status"] == "succeeded", outcome
    unit_res = queue.units(consult_job["job_id"])[0]["result"]
    assert unit_res["counts"] == {"consult_inserted": 1, "consult_target_conflict": 1}
    assert read(c, "SELECT document_id,record_content FROM cdm.consultation_record ORDER BY 1") == [
        ("N-NEW", "Clinical新增会诊意见：建议加用美托洛尔。"),
        ("W-KEEP", "既有Cache独立会诊记录，不可覆盖。"),
    ]

    # 3) guard_cache 仍保护已落库 Clinical 行不被晚到 Cache 覆写
    late_cache = row(
        web,
        institute_id="HOST",
        patient_id="001",
        visit_id="002",
        documentid="N-NEW",
        recordcontent="晚到Cache企图覆盖",
    )
    with pytest.raises(IngestError, match="consult_clinical_owner"):
        send(setup[0], web, [late_cache])

    # 4) 次日重扫：幂等 unchanged，零重复写入
    followups_on.tick(now + timedelta(days=1))
    replay_job = queue.claim("consult-worker")
    assert replay_job is not None
    assert make_runner(files_on).run(replay_job)["status"] == "succeeded"
    replay_res = queue.units(replay_job["job_id"])[0]["result"]
    assert replay_res["counts"] == {"consult_unchanged": 1, "consult_target_conflict": 1}
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(2,)]

    # 5) 异常可观测性：执行前开关被关闭 -> ControlError(consult_policy_changed)；底层异常 -> UnitFailure 不吞错
    with pytest.raises(ControlError) as cfg_err:
        execute_daily(replay_job, files_off, binding)
    assert cfg_err.value.location == "consult_policy_changed"

    bad_binding = PilotBinding(True, "synthetic-consult", {}, (), replace(s, database="clinical_data"), i, c)
    with pytest.raises(UnitFailure) as fail_err:
        execute_daily(replay_job, files_on, bad_binding)
    assert fail_err.value.location == "consult_isolated_only"


def test_cli_date_range_preview_execute_replay_and_midway_failure(setup, monkeypatch, tmp_path, capsys):
    """验证 CLI --day-from/--day-to 参数守卫、全区间预演零写入、中途缺证明清晰报错及补齐后幂等重跑。"""
    from medqc_ingest.control.pipeline import explicit_window
    from medqc_ingest.delivery import VersionedPublishService
    from medqc_ingest.domain import RunMode
    from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
    from medqc_ingest.service import ExtractService
    from test_phase1_postgres import Source

    (i, c, s), _, _, discharge = setup

    def seed_day(day_str, pid, vid, doc_id, body):
        item = row(
            discharge,
            institute_id="HOST",
            patient_id=pid,
            visit_id=vid,
            document_id=f"DIS-{day_str}",
            discharge_date=day_str,
            record_content=f"出院-{day_str}",
        )
        send(setup[0], discharge, [item], day=day_str)
        write(s, "INSERT INTO cache.clinical_patient_visit_cache_data VALUES(%s,%s,%s)", ("SITE", pid, vid))
        write(
            s,
            """INSERT INTO public.consultation_record VALUES
            ('SITE',%s,%s,%s,'I',%s,'2025-12-14 21:00+00','甲','01',
             '2025-12-14 20:00+00','2025-12-14 21:00+00','0',NULL,NULL)""",
            (pid, vid, doc_id, body),
        )

    # 2025-12-15 已由 setup 准备出院证明，补齐对应患者索引与会诊；再补 12-16 与 12-18（故意留空 12-17）
    index(s)
    add(s, "N-15", "12月15日会诊正文。")
    seed_day("2025-12-16", "002", "016", "N-16", "12月16日会诊正文。")
    seed_day("2025-12-18", "004", "018", "N-18", "12月18日会诊正文。")

    fake_runtime = SimpleNamespace(
        load_bindings=lambda: {
            "clinical_primary_pilot": SimpleNamespace(enabled=True, ingest=i, cdm=c, source=s),
            "daily_dual": SimpleNamespace(visit_index=POLICY),
        }
    )
    monkeypatch.setattr(cc.ControlRuntime, "load", lambda path, role="worker": fake_runtime)
    cfg = tmp_path / "worker.json"
    cfg.write_text("{}", encoding="utf-8")
    proof_dummy = tmp_path / "proof.json"
    proof_dummy.write_text("{}", encoding="utf-8")

    # 1) 参数守卫反例
    bad_cases = [
        (["--worker-config", str(cfg), "--enable", "--preview"], "consult_day_required"),
        (["--worker-config", str(cfg), "--day", DAY, "--day-from", DAY, "--day-to", DAY, "--enable"], "consult_day_mode_conflict"),
        (["--worker-config", str(cfg), "--day-from", DAY, "--enable"], "consult_day_range_pair_required"),
        (["--worker-config", str(cfg), "--day-to", DAY, "--enable"], "consult_day_range_pair_required"),
        (["--worker-config", str(cfg), "--day-from", DAY, "--day-to", "2025-12-16", "--proof-file", str(proof_dummy), "--enable"], "consult_range_proof_file_forbidden"),
        (["--worker-config", str(cfg), "--day-from", "2025-12-16", "--day-to", DAY, "--enable"], "consult_day_range_order"),
        (["--worker-config", str(cfg), "--day-from", "2025-01-01", "--day-to", "2025-04-02", "--enable"], "consult_day_range_limit"),
        (["--worker-config", str(cfg), "--day-from", "2099-01-01", "--day-to", "2099-01-02", "--enable"], "consult_future_day_forbidden"),
        (["--worker-config", str(cfg), "--day-from", DAY, "--day-to", "2025-12-16", "--preview"], "consult_disabled"),
        (["--worker-config", str(cfg), "--day-from", DAY, "--day-to", "2025-12-16", "--enable", "--execute"], "consult_approval_ref"),
    ]
    for argv, expected_err in bad_cases:
        assert cc.main(argv) == 1
        assert json.loads(capsys.readouterr().out)["error"] == expected_err

    # 无效 ISO 日期被 argparse 拦截
    with pytest.raises(SystemExit):
        cc.build_parser().parse_args(["--worker-config", str(cfg), "--day-from", "2025-02-30", "--day-to", "2025-03-01"])

    # 2) 区间 --preview：2025-12-15..2025-12-16 全程零写入，输出每日 + 汇总计数
    out_preview = tmp_path / "range-preview.json"
    assert root_cli.main([
        "clinical-consult",
        "--worker-config", str(cfg),
        "--day-from", "2025-12-15",
        "--day-to", "2025-12-16",
        "--enable",
        "--preview",
        "--output", str(out_preview),
    ]) == 0
    prev = json.loads(capsys.readouterr().out)
    assert prev["mode"] == "preview"
    assert prev["completed_days"] == ["2025-12-15", "2025-12-16"]
    assert prev["failed_day"] is None and prev["pending_days"] == []
    assert prev["counts"] == {"would_insert": 2}
    assert [d["day"] for d in prev["daily"]] == ["2025-12-15", "2025-12-16"]
    assert json.loads(out_preview.read_text(encoding="utf-8")) == prev
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_material.daily_dual_binding") == [(0,)]

    # 3) 中途单日失败（2025-12-17 缺少出院证明）：返回 1，精确报告已完成/失败/未执行清单
    out_fail = tmp_path / "range-fail.json"
    assert cc.main([
        "--worker-config", str(cfg),
        "--day-from", "2025-12-15",
        "--day-to", "2025-12-18",
        "--enable",
        "--execute",
        "--approval-ref", "SYNC-RANGE-01",
        "--output", str(out_fail),
    ]) == 1
    failed = json.loads(capsys.readouterr().out)
    assert failed["error"] == "consult_discharge_proof_missing"
    assert failed["failed_day"] == "2025-12-17"
    assert failed["completed_days"] == ["2025-12-15", "2025-12-16"]
    assert failed["pending_days"] == ["2025-12-18"]
    assert failed["counts"] == {"inserted": 2}
    assert json.loads(out_fail.read_text(encoding="utf-8")) == failed
    assert read(c, "SELECT document_id FROM cdm.consultation_record ORDER BY 1") == [("N-15",), ("N-16",)]

    # 4) 补齐 2025-12-17 后重跑全区间：已落库两日幂等 unchanged，缺失两日 inserted
    seed_day("2025-12-17", "003", "017", "N-17", "12月17日会诊正文。")
    assert cc.main([
        "--worker-config", str(cfg),
        "--day-from", "2025-12-15",
        "--day-to", "2025-12-18",
        "--enable",
        "--execute",
        "--approval-ref", "SYNC-RANGE-02",
    ]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["completed_days"] == ["2025-12-15", "2025-12-16", "2025-12-17", "2025-12-18"]
    assert done["failed_day"] is None and done["pending_days"] == []
    assert done["counts"] == {"unchanged": 2, "inserted": 2}
    assert read(c, "SELECT document_id FROM cdm.consultation_record ORDER BY 1") == [
        ("N-15",),
        ("N-16",),
        ("N-17",),
        ("N-18",),
    ]


def test_daily_followup_consult_without_four_documents_enqueues_and_executes_pg16(setup, tmp_path):
    """回归：four_documents=False 且 clinical_consult=True 时 tick() 仍能查询 web.discharge_record 并入队执行。"""
    from datetime import datetime, timezone
    from medqc_ingest.config import PassfilePostgresSettings
    from medqc_ingest.control.admission import AdmissionService
    from medqc_ingest.control.daily_followup import (
        CONSULT_INTERFACE,
        DailyFiles,
        DailyFollowups,
    )
    from medqc_ingest.control.models import Actor
    from medqc_ingest.control.pipeline import PipelineBinding, PipelineExecutor
    from medqc_ingest.control.postgres import PostgresJobRepository
    from medqc_ingest.control.primary_pilot import PilotBinding
    from medqc_ingest.control.profiles import ProfileCatalog
    from medqc_ingest.control.runner import JobRunner
    from medqc_ingest.control.scheduler import Scheduler
    from test_clinical_daily_postgres import FixedSource

    (i, c, s), _, _, discharge = setup
    for migration in sorted((ROOT / "control_migrations").glob("*.sql")):
        write(s, migration.read_text(encoding="utf-8"))
    write(s, "GRANT USAGE ON SCHEMA sync_control TO synthetic_worker")
    write(s, "GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control TO synthetic_worker")
    passfile = tmp_path / "synthetic.pgpass"
    passfile.write_text(f"127.0.0.1:{s.port}:*:synthetic_worker:synthetic\n", encoding="ascii")
    passfile.chmod(0o600)
    control_pg = PassfilePostgresSettings("127.0.0.1", s.port, s.database, "synthetic_worker", passfile)
    queue = PostgresJobRepository(control_pg)
    catalog = ProfileCatalog(
        {
            "accepted_manual": {
                "enabled": True,
                "ready": True,
                "projection_revision": "discharge-time-v1",
            }
        }
    )
    now = datetime(2025, 12, 16, 2, 0, tzinfo=timezone.utc)
    admission = AdmissionService(catalog, queue, clock=lambda: now)

    index(s)
    add(s, "N-NO-FOUR", "仅开启clinical_consult时的会诊正文。")
    binding = PilotBinding(True, "synthetic-consult", {}, (), s, i, c)

    class _DischargeSource(FixedSource):
        def query(self, spec, arguments):
            self.rows = [
                row(
                    discharge,
                    institute_id="HOST",
                    patient_id="001",
                    visit_id="002",
                    document_id="D",
                    discharge_date=DAY,
                    record_content="出院",
                )
            ]
            return super().query(spec, arguments)

    cache_binding = PipelineBinding(
        SimpleNamespace(adapter="synthetic", host="127.0.0.1", port=1, namespace="test", user="synthetic"),
        i,
        c,
        delivery_revision="discharge-time-v1",
    )
    files_no_four = DailyFiles(
        case_bindings=None,
        state_directory=tmp_path,
        four_documents=False,
        visit_index=POLICY,
        clinical_consult=True,
    )
    runner = JobRunner(
        queue,
        PipelineExecutor(
            catalog,
            {
                "accepted_manual": cache_binding,
                "daily_dual": files_no_four,
                "clinical_primary_pilot": binding,
            },
            source_factory=lambda _: _DischargeSource([]),
        ),
    )

    actor = Actor("synthetic", frozenset({"run"}))
    admission.submit(
        {
            "profile": "accepted_manual",
            "interfaces": ["web.discharge_record"],
            "mode": "replay",
            "plan_version": 2,
            "publish": True,
            "start_date": DAY,
            "end_date": DAY,
        },
        actor,
        "discharge-seed-no-four",
    )
    assert runner.run(queue.claim("consult-worker"))["status"] == "succeeded"

    followups = DailyFollowups(Scheduler(queue, admission), queue, files_no_four)
    followups.tick(now)
    job = queue.claim("consult-worker")
    assert job is not None
    assert job["request"]["interfaces"] == [CONSULT_INTERFACE]
    outcome = runner.run(job)
    assert outcome["status"] == "succeeded", outcome
    assert queue.units(job["job_id"])[0]["result"]["counts"] == {"consult_inserted": 1}
    assert read(c, "SELECT document_id FROM cdm.consultation_record") == [("N-NO-FOUR",)]


def test_preview_and_execute_fail_closed_on_record_time_type_mismatch(setup):
    """--preview 与 --execute 均提前只读校验目标列类型与存在性，不兼容时 fail-closed 且零写入。"""
    (i, c, s), _, proof, _ = setup
    index(s)
    add(s, "N1", "会诊意见：建议完善心超。")

    # 1) record_time 为不兼容的 timestamp without time zone -> --preview 即拦截
    write(c, "ALTER TABLE cdm.consultation_record ALTER COLUMN record_time TYPE timestamp")
    with pytest.raises(IngestError, match="cdm_required_columns_missing"):
        collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True, execute=False)
    # --execute 也在 ExtractService 之前拦截，不污染 cache_raw / sync_batch
    with pytest.raises(IngestError, match="cdm_required_columns_missing"):
        run(setup, execute=True)
    assert read(i, "SELECT count(*) FROM cache_raw.source_record WHERE interface_name=%s", (NAME,)) == [(0,)]
    assert read(i, "SELECT count(*) FROM sync_ops.sync_batch WHERE interface_name=%s", (NAME,)) == [(0,)]
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]

    # 2) 即使当日无会诊源行，--preview 仍提前暴露列缺失
    write(s, "DELETE FROM public.consultation_record")
    write(c, "ALTER TABLE cdm.consultation_record DROP COLUMN record_time")
    with pytest.raises(IngestError, match="cdm_required_columns_missing"):
        collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True, execute=False)


def test_batch_20051_residual_resumes_idempotently_without_manual_cleanup(setup):
    """复现现场 batch 20051 断点残留：cache_raw 已有首行、CDM/receipt/binding 均为 0，无需手工清理即可幂等续传。"""
    from datetime import datetime, timedelta, timezone
    from medqc_ingest.control.pipeline import explicit_window
    from medqc_ingest.delivery import VersionedPublishService
    from medqc_ingest.domain import RunMode
    from medqc_ingest.repositories.postgres import PostgresIngestRepository
    from medqc_ingest.service import ExtractService

    (i, c, s), _, proof, _ = setup
    index(s)
    add(s, "N-20051", "现场首条会诊记录：建议复查血气分析。")

    # 1) 精确模拟旧版（record_time='datetime'）现场故障：ExtractService 提交 raw，随后 Publish 在目标类型校验失败
    legacy_mappings = tuple(
        replace(m, target_type="datetime") if m.target == "record_time" else m
        for m in SPEC.publish.mappings
    )
    legacy_spec = replace(SPEC, publish=replace(SPEC.publish, mappings=legacy_mappings))
    src_row = read(
        s,
        "SELECT " + ",".join(cc.FIELDS) + " FROM public.consultation_record WHERE document_id='N-20051'",
    )[0]
    first_batch = ExtractService(
        lambda: cc._Member((*src_row, HOST[0])),
        PostgresIngestRepository(i),
        1,
    ).run(SPEC, DAY, RunMode.INCREMENTAL, *explicit_window(DAY))
    with pytest.raises(IngestError, match="cdm_required_columns_missing"):
        VersionedPublishService(
            PostgresIngestRepository(i),
            cc._InsertOnly(c, HOST, NATIVE),
            revision=REV,
        ).run(legacy_spec, source_date=date.fromisoformat(DAY), batch_ids=[first_batch.batch_id])

    # 确认与现场完全一致的残留态：raw +1 / sync_batch +1，CDM / receipt / binding / contract 均为 0
    assert read(i, "SELECT count(*) FROM cache_raw.source_record WHERE interface_name=%s", (NAME,)) == [(1,)]
    assert read(i, "SELECT count(*) FROM sync_ops.sync_batch WHERE interface_name=%s AND status='succeeded'", (NAME,)) == [(1,)]
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_delivery.receipt WHERE interface_name=%s", (NAME,)) == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_material.daily_dual_binding") == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_delivery.contract WHERE interface_name=%s", (NAME,)) == [(0,)]

    # 2) 不清理任何残留，先跑新版 --preview -> 报告 would_insert=1 且 0 写入
    assert run(setup, execute=False) == {"would_insert": 1}
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]

    # 3) 直接跑新版 --execute -> 自动幂等发布 inserted=1，CDM 精确落库
    assert run(setup, execute=True) == {"inserted": 1}
    expected_rt = datetime(2025, 12, 15, 5, 0, tzinfo=timezone(timedelta(hours=8)))
    rows = read(c, "SELECT document_id,record_content,record_time,last_modified_datetime,update_time FROM cdm.consultation_record")
    assert len(rows) == 1
    assert rows[0][0] == "N-20051"
    assert rows[0][1] == "现场首条会诊记录：建议复查血气分析。"
    assert rows[0][2] == expected_rt
    assert rows[0][3] == datetime(2025, 12, 15, 4, 0)
    assert rows[0][4] == datetime(2025, 12, 15, 5, 0)
    assert read(c, "SELECT count(*) FROM sync_delivery.receipt WHERE interface_name=%s", (NAME,)) == [(1,)]
    assert read(c, "SELECT * FROM sync_material.daily_dual_binding") == [HOST + NATIVE]
    assert read(i, "SELECT count(*) FROM sync_delivery.pending WHERE interface_name=%s AND desired>acknowledged", (NAME,)) == [(0,)]

    # 4) 二次 --preview 返回 unchanged=1（无 would_insert）
    assert run(setup, execute=False) == {"unchanged": 1}


@pytest.mark.parametrize("session_tz", ["UTC", "Asia/Shanghai"])
@pytest.mark.parametrize("source_naive", [False, True])
def test_timestamptz_readback_across_session_timezones_and_naive_source(setup, session_tz, source_naive):
    """验证源端 aware/naive record_time 在 PG 会话时区为 UTC 与 Asia/Shanghai 下均精准落库且通过 consult_readback。"""
    from datetime import datetime, timedelta, timezone

    (i, c, s), _, _, _ = setup
    index(s)
    if source_naive:
        write(s, "ALTER TABLE public.consultation_record ALTER COLUMN record_time TYPE timestamp WITHOUT TIME ZONE")
        write(
            s,
            """INSERT INTO public.consultation_record VALUES
            ('SITE','001','002','N-TZ','I','时区回读验证','2025-12-15 05:00:00','甲','01',
             '2025-12-14 20:00+00','2025-12-14 21:00+00','0',NULL,NULL)""",
        )
    else:
        add(s, "N-TZ", "时区回读验证")

    write(c, f"ALTER DATABASE {c.database} SET TimeZone TO '{session_tz}'")
    assert run(setup, execute=True) == {"inserted": 1}
    assert run(setup, execute=False) == {"unchanged": 1}

    expected_rt = datetime(2025, 12, 15, 5, 0, tzinfo=timezone(timedelta(hours=8)))
    stored = read(
        c,
        "SELECT record_time,(record_time AT TIME ZONE 'UTC')::text,"
        "(record_time AT TIME ZONE 'Asia/Shanghai')::text,"
        "last_modified_datetime,update_time FROM cdm.consultation_record WHERE document_id='N-TZ'",
    )
    assert stored == [(
        expected_rt,
        "2025-12-14 21:00:00",
        "2025-12-15 05:00:00",
        datetime(2025, 12, 15, 4, 0),
        datetime(2025, 12, 15, 5, 0),
    )]


def test_batch_visit_index_resolution_mixed_cases_and_chunking(setup, monkeypatch):
    """验证单日批量住院索引解析（混合已绑定/冲突/异机构/唯一命中/缺失）及分批查询与原语义 100% 等价。"""
    (i, c, s), _, _, discharge = setup

    # 在同一出院日写入 7 份出院底册（含既有 HOST/001/002）：
    # 001: 已干净绑定；002: 绑定冲突；003: 异机构 OTHER；004/005/006: 未绑定且唯一命中索引；007: 未绑定且缺失索引
    discharge_rows = [
        row(discharge, institute_id="HOST", patient_id="001", visit_id="002", document_id="D", discharge_date=DAY, record_content="出院"),
        row(discharge, institute_id="HOST", patient_id="002", visit_id="002", document_id="D2", discharge_date=DAY, record_content="出院2"),
        row(discharge, institute_id="OTHER", patient_id="003", visit_id="003", document_id="D3", discharge_date=DAY, record_content="出院3"),
        row(discharge, institute_id="HOST", patient_id="004", visit_id="004", document_id="D4", discharge_date=DAY, record_content="出院4"),
        row(discharge, institute_id="HOST", patient_id="005", visit_id="005", document_id="D5", discharge_date=DAY, record_content="出院5"),
        row(discharge, institute_id="HOST", patient_id="006", visit_id="006", document_id="D6", discharge_date=DAY, record_content="出院6"),
        row(discharge, institute_id="HOST", patient_id="007", visit_id="007", document_id="D7", discharge_date=DAY, record_content="出院7"),
    ]
    batch, pub = send(setup[0], discharge, discharge_rows)
    op = read(
        c,
        "SELECT operation_id::text FROM sync_delivery.operation WHERE interface_name=%s ORDER BY commit_order DESC LIMIT 1",
        (discharge.name,),
    )[0][0]
    proof = dict(batch=batch.batch_id, operation=op, selected=pub.selected, written=pub.written)

    # 预置 daily_dual_binding：001 干净绑定，002 冲突绑定
    bind(c, NATIVE)
    write(
        c,
        "INSERT INTO sync_material.daily_dual_binding VALUES('HOST','002','002','SITE','999','002')",
    )
    # 预置远程索引：004/005/006 唯一命中，007 缺失
    for pid, vid in (("004", "004"), ("005", "005"), ("006", "006")):
        write(s, "INSERT INTO cache.clinical_patient_visit_cache_data VALUES('SITE',%s,%s)", (pid, vid))
    # 预置会诊文书
    for pid, vid, doc in (
        ("001", "002", "DOC-001"),
        ("002", "002", "DOC-002"),
        ("004", "004", "DOC-004"),
        ("005", "005", "DOC-005"),
        ("006", "006", "DOC-006"),
        ("007", "007", "DOC-007"),
    ):
        write(
            s,
            """INSERT INTO public.consultation_record VALUES
            ('SITE',%s,%s,%s,'I','会诊正文-' || %s,'2025-12-14 21:00+00','甲','01',
             '2025-12-14 20:00+00','2025-12-14 21:00+00','0',NULL,NULL)""",
            (pid, vid, doc, doc),
        )

    calls = []
    real_binding_csv = cc.binding_csv

    def spy_binding_csv(settings_arg, cases_arg, policy_arg):
        calls.append(frozenset(cases_arg))
        return real_binding_csv(settings_arg, cases_arg, policy_arg)

    monkeypatch.setattr(cc, "binding_csv", spy_binding_csv)

    # 1) 默认批大小（500）：仅调用 1 次 binding_csv，仅包含 4 个未绑定病例
    preview = collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True, execute=False)
    assert preview == {"would_insert": 4, "binding_review": 2, "institution_mismatch": 1}
    assert calls == [
        frozenset({
            ("HOST", "004", "004"),
            ("HOST", "005", "005"),
            ("HOST", "006", "006"),
            ("HOST", "007", "007"),
        })
    ]

    # 2) 验证分批（INDEX_BATCH_SIZE=2）：精确按 2 批查询，结果 100% 等价
    calls.clear()
    monkeypatch.setattr(cc, "INDEX_BATCH_SIZE", 2)
    preview_chunked = collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True, execute=False)
    assert preview_chunked == preview
    assert len(calls) == 2
    assert set().union(*calls) == {
        ("HOST", "004", "004"),
        ("HOST", "005", "005"),
        ("HOST", "006", "006"),
        ("HOST", "007", "007"),
    }

    # 3) 执行落库：4 条命中写入，后续再次预演不再向远程索引查询已绑定的 004/005/006
    calls.clear()
    monkeypatch.setattr(cc, "INDEX_BATCH_SIZE", 500)
    executed = collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True, execute=True, approval_ref=APPROVAL)
    assert executed == {"inserted": 4, "binding_review": 2, "institution_mismatch": 1}
    assert read(c, "SELECT document_id FROM cdm.consultation_record ORDER BY 1") == [
        ("DOC-001",),
        ("DOC-004",),
        ("DOC-005",),
        ("DOC-006",),
    ]
    calls.clear()
    after_preview = collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True, execute=False)
    assert after_preview == {"unchanged": 4, "binding_review": 2, "institution_mismatch": 1}
    assert calls == [frozenset({("HOST", "007", "007")})]
