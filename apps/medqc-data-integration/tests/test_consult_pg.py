"""仅隔离 PG16，使用真正的出院发布、Clinical 源、Raw、CDM 及回执。"""
import json
from datetime import date

import pytest
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401
from test_phase1_postgres import DAY, prepare, read, row, send, write

from medqc_ingest.clinical_consult import NAME, SPEC, VisitIndexPolicy, collect
from medqc_ingest.domain import IngestError

HOST = ("HOST", "001", "002")
NATIVE = ("SITE", "001", "002")
POLICY = VisitIndexPolicy("HOST", "SITE", DAY, "isolated", "pg16")


@pytest.fixture
def setup(databases):  # noqa: F811
    settings, _ = databases
    i, c, s = settings
    discharge = prepare(settings, "discharge_record")
    web = prepare(settings, "consultation_record")
    write(c, """ALTER TABLE cdm.consultation_record ADD COLUMN record_time timestamp;
    CREATE SCHEMA IF NOT EXISTS sync_material;
    CREATE TABLE sync_material.daily_dual_binding(
    institute_id text,patient_id text,visit_id text,native_institute_id text,
    native_patient_id text,native_visit_id text,PRIMARY KEY(institute_id,patient_id,visit_id),
    UNIQUE(native_institute_id,native_patient_id,native_visit_id))""")
    write(i, "INSERT INTO sync_ops.source_interface(interface_name,procedure_name,"
          "argument_count,key_fields,publish_target) VALUES(%s,%s,1,%s,%s)",
          (NAME, NAME, json.dumps(SPEC.key_fields), SPEC.publish_target))
    write(s, """CREATE SCHEMA cache;
    CREATE TABLE cache.clinical_patient_visit_cache_data(institute_id text,patient_id text,visit_id text);
    CREATE TABLE public.consultation_record(institute_id text, patient_id text, visit_id text,
    document_id text,visit_type text,record_content text,record_time timestamptz,
    last_modifier text,last_modifier_id text,last_modified_time timestamptz,update_time timestamptz,
    is_deleted bit(1),record_status text,document_status text,PRIMARY KEY(institute_id,document_id))""")
    item = row(discharge,institute_id="HOST",patient_id="001",visit_id="002",document_id="D",
               discharge_date=DAY,record_content="出院")
    batch, published = send(settings,discharge,[item])
    op = read(c,"SELECT operation_id::text FROM sync_delivery.operation WHERE interface_name=%s",
              (discharge.name,))[0][0]
    proof=dict(batch=batch.batch_id,operation=op,selected=published.selected,written=published.written)
    return settings, web, proof, discharge


def add(source, doc="N1", body="会诊申请\n  原文", deleted="0", status=None):
    write(source, """INSERT INTO public.consultation_record VALUES
    ('SITE','001','002',%s,'I',%s,'2025-12-14 21:00+00','甲','01',
     '2025-12-14 20:00+00','2025-12-14 21:00+00',%s,%s,NULL)""",
          (doc,body,deleted,status))


def run(setup):
    return collect(setup[0],POLICY,date.fromisoformat(DAY),setup[2],enabled=True)


def index(s):
    write(s,"INSERT INTO cache.clinical_patient_visit_cache_data VALUES(%s,%s,%s)",NATIVE)


def bind(c, native=NATIVE):
    write(c,"INSERT INTO sync_material.daily_dual_binding VALUES(%s,%s,%s,%s,%s,%s)",HOST+native)


@pytest.mark.parametrize("existing",[False,True])
def test_no_daily(setup,existing):
    (i,c,s), _, proof, _ = setup
    with pytest.raises(IngestError,match="consult_disabled"):
        collect(setup[0],POLICY,date.fromisoformat(DAY),proof)
    if existing:
        bind(c)
    else:
        index(s)
    add(s)
    add(s,"N2","独立第二篇")
    assert run(setup)=={"inserted":2}
    assert run(setup)=={"unchanged":2}
    assert read(c,"SELECT * FROM sync_material.daily_dual_binding")==[HOST+NATIVE]
    assert read(c,"SELECT document_id,record_content,record_time::text FROM cdm.consultation_record ORDER BY 1")==[
        ("N1","会诊申请\n  原文","2025-12-15 05:00:00"),("N2","独立第二篇","2025-12-15 05:00:00")]
    assert read(i,"SELECT payload->>'is_deleted',payload->>'institute_id' FROM cache_raw.source_record WHERE interface_name=%s",(NAME,))==[("0","SITE")]*2
    assert read(c,"SELECT count(*) FROM sync_delivery.receipt WHERE interface_name=%s",(NAME,))==[(2,)]
    assert read(i,"SELECT count(*) FROM sync_delivery.pending WHERE interface_name=%s AND desired>acknowledged",(NAME,))==[(0,)]


@pytest.mark.parametrize("mode",["missing","conflict","reverse_conflict","wrong_target","wrong_institute"])
def test_identity(setup,mode):
    (i,c,s),_,proof,_=setup
    add(s)
    if mode not in {"missing","wrong_institute"}:
        index(s)
    if mode=="conflict":
        bind(c,("SITE","999","002"))
    elif mode=="reverse_conflict":
        write(c,"INSERT INTO sync_material.daily_dual_binding VALUES(%s,%s,%s,%s,%s,%s)",
              ("HOST","888","002")+NATIVE)
    if mode=="wrong_target":
        write(c,"UPDATE cdm.discharge_record SET patient_id='X'")
        assert run(setup)=={}
    elif mode=="wrong_institute":
        other = VisitIndexPolicy("OTHER","SITE",DAY,"isolated","pg16")
        assert collect(setup[0],other,date.fromisoformat(DAY),proof,enabled=True)=={"institution_mismatch":1}
    else:
        assert run(setup)=={"binding_review":1}
    assert not read(i,"SELECT 1 FROM cache_raw.source_record WHERE interface_name=%s",(NAME,))
    assert not read(c,"SELECT 1 FROM cdm.consultation_record")


def test_default_disabled_and_formal_rejected(setup):
    _, _, proof, _ = setup
    with pytest.raises(IngestError, match="consult_disabled"):
        collect(setup[0], POLICY, date.fromisoformat(DAY), proof)
    formal = VisitIndexPolicy("HOST", "SITE", DAY, "formal", "pg16")
    with pytest.raises(IngestError, match="consult_disabled"):
        collect(setup[0], formal, date.fromisoformat(DAY), proof, enabled=True)


def test_lifecycle(setup):
    (i,c,s),_,_,_=setup
    index(s)
    add(s)
    add(s,"N2","删除","1","删除")
    add(s,"N3"," \n\t  ")
    add(s,"N3B","医师签名：")
    add(s,"N3C","我科已执行")
    add(s,"N4","未确认","0","撤销")
    write(s,"""INSERT INTO public.consultation_record VALUES
    ('SITE','001','002','N5','I','缺时间原文',NULL,'甲','01',
     '2025-12-14 20:00+00','2025-12-14 21:00+00','0',NULL,NULL)""")
    assert run(setup)==dict(inserted=2,deleted=1,template_review=2,status_review=1,time_review=1)
    write(s,"UPDATE public.consultation_record SET record_content='修订',last_modified_time=now() WHERE document_id='N1'")
    assert run(setup)["version_or_identity_conflict"]==1
    write(s,"UPDATE public.consultation_record SET is_deleted=B'1' WHERE document_id='N1'")
    assert run(setup)["delete_review"]==1
    assert read(c,"SELECT document_id,record_content FROM cdm.consultation_record ORDER BY 1")==[
        ("N1","会诊申请\n  原文"),("N3C","我科已执行")]
    assert read(i,"SELECT count(*) FROM sync_delivery.revision WHERE interface_name=%s",(NAME,))==[(2,)]


@pytest.mark.parametrize("first",[True,False])
def test_web(setup,first):
    (i,c,s),web,_,_=setup
    index(s)
    add(s)
    cache = row(web,institute_id="HOST",patient_id="001",visit_id="002",documentid="N1",recordcontent="Cache原文")
    if first:
        send(setup[0],web,[cache])
        assert run(setup)=={"target_conflict":1}
        assert read(c,"SELECT record_content FROM cdm.consultation_record")==[("Cache原文",)]
    else:
        assert run(setup)=={"inserted":1}
        with pytest.raises(IngestError,match="consult_clinical_owner"):
            send(setup[0],web,[cache])
        assert read(c,"SELECT record_content FROM cdm.consultation_record")==[("会诊申请\n  原文",)]


def test_web_duplicate_body_and_independent_cache_preserved(setup):
    """不同文号同正文拦截防重复；不同文号不同正文的独立 Cache 会诊正常保留。"""
    (i, c, s), web, _, _ = setup
    index(s)
    add(s, "N1", "会诊意见：建议完善动态心电图。")
    assert run(setup) == {"inserted": 1}

    # 1) Web 后到：不同文号、同正文 -> 拦截 consult_clinical_duplicate
    dup_cache = row(web, institute_id="HOST", patient_id="001", visit_id="002",
                    documentid="W-DUP", recordcontent="会诊意见：建议完善动态心电图。")
    with pytest.raises(IngestError, match="consult_clinical_duplicate"):
        send(setup[0], web, [dup_cache])

    # 2) Web 后到：不同文号、不同正文 -> 合法独立文书正常写入，保留 Cache 原有能力
    indep_cache = row(web, institute_id="HOST", patient_id="001", visit_id="002",
                      documentid="W-OK", recordcontent="另一科室独立会诊记录。")
    send(setup[0], web, [indep_cache])
    assert read(c, "SELECT document_id,record_content FROM cdm.consultation_record ORDER BY 1") == [
        ("N1", "会诊意见：建议完善动态心电图。"),
        ("W-OK", "另一科室独立会诊记录。"),
    ]

    # 3) Clinical 后续出现与 Web 已有记录同正文的不同文号 -> target_conflict，不重复入 CDM
    add(s, "N-DUP-OF-WEB", "另一科室独立会诊记录。")
    assert run(setup) == {"unchanged": 1, "target_conflict": 1}


def test_cross_visit_document_id_collision_blocked(setup):
    """同机构不同住院出现相同 document_id（即使删除态）严禁跨病例覆盖或归为 delete_review。"""
    (i, c, s), _, proof1, discharge = setup
    index(s)
    add(s, "N1", "病例1会诊正文")
    assert run(setup) == {"inserted": 1}
    # 模拟源表删除原行后另一住院复用了同一 document_id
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
    res = collect(setup[0], POLICY, date.fromisoformat(DAY), proof2, enabled=True)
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
    # 彻底移除会诊源库上的 cache schema，验证不硬编码假定 clinical_data 存在该表
    write(s, "DROP SCHEMA cache CASCADE")
    add(s, "N1", "会诊意见：建议加用阿司匹林。我科已执行具体医嘱。")
    # 将住院索引表建在独立连接（本例为 CDM 库），显式通过 index_source 传入
    write(c, "CREATE SCHEMA IF NOT EXISTS cache")
    write(c, "CREATE TABLE cache.clinical_patient_visit_cache_data(institute_id text,patient_id text,visit_id text)")
    write(c, "INSERT INTO cache.clinical_patient_visit_cache_data VALUES(%s,%s,%s)", NATIVE)

    assert collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True, index_source=c) == {"inserted": 1}
    assert collect(setup[0], POLICY, date.fromisoformat(DAY), proof, enabled=True, index_source=c) == {"unchanged": 1}
    assert read(c, "SELECT * FROM sync_material.daily_dual_binding") == [(*HOST, *NATIVE)]
    assert read(c, "SELECT document_id,record_content FROM cdm.consultation_record") == [
        ("N1", "会诊意见：建议加用阿司匹林。我科已执行具体医嘱。")
    ]


def test_missing_visit_index_table_fail_closed_and_reuses_existing_binding(setup):
    """源库及索引连接均无 cache.clinical_patient_visit_cache_data 时：无绑定安全隔离，有绑定正常复用。"""
    (i, c, s), _, proof, _ = setup
    write(s, "DROP SCHEMA cache CASCADE")
    add(s, "N1", "会诊意见：建议复查电解质。")

    # 1) 无既有绑定且索引表不可用 -> fail-closed 隔离为 visit_index_unavailable，不猜键、不写 CDM/Raw
    assert run(setup) == {"visit_index_unavailable": 1}
    assert read(c, "SELECT count(*) FROM cdm.consultation_record") == [(0,)]
    assert read(i, "SELECT count(*) FROM cache_raw.source_record WHERE interface_name=%s", (NAME,)) == [(0,)]
    assert read(c, "SELECT count(*) FROM sync_material.daily_dual_binding") == [(0,)]

    # 2) 存在既有有效 daily_dual_binding 时，即使源库无 cache schema 仍可正常复用绑定并落库
    write(c, "INSERT INTO sync_material.daily_dual_binding VALUES(%s,%s,%s,%s,%s,%s)", (*HOST, *NATIVE))
    assert run(setup) == {"inserted": 1}
    assert read(c, "SELECT document_id FROM cdm.consultation_record") == [("N1",)]
