"""出院带药处方查看与质控证据对照合成验收与回归测试（只读接口，不改动规则判定）。"""

from __future__ import annotations

from copy import deepcopy

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from app.core.security import get_current_user
from app.database import clinical_connection
from app.routers import emr_render
from app.services import case_material_snapshot as case_material
from app.services import clinical_sources, validation_material_source
from app.services.bundles import assembly, discharge_prescriptions


def _create_sqlite_clinical_engine(*schemas: str):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        for schema in schemas:
            conn.exec_driver_sql(f"ATTACH DATABASE ':memory:' AS {schema}")
            conn.exec_driver_sql(
                f"""
                CREATE TABLE {schema}.inpat_prescription (
                    institute_id TEXT,
                    patient_id TEXT,
                    visit_id TEXT,
                    prescription_id TEXT,
                    order_type TEXT,
                    order_status TEXT,
                    is_deleted TEXT,
                    prescribed_datetime TEXT,
                    prescribed_doctor TEXT,
                    dept_name TEXT
                )
                """
            )
            conn.exec_driver_sql(
                f"""
                CREATE TABLE {schema}.inpat_prescription_item (
                    institute_id TEXT,
                    patient_id TEXT,
                    visit_id TEXT,
                    prescription_id TEXT,
                    prescription_item_id TEXT,
                    generic_name TEXT,
                    brand_name TEXT,
                    drug_specification TEXT,
                    single_dose TEXT,
                    single_dose_unit TEXT,
                    drug_apply_method TEXT,
                    drug_frequency TEXT,
                    dose_form TEXT,
                    is_deleted TEXT
                )
                """
            )
    return engine


def _seed_case_237203(engine, schema: str = "cdm"):
    ident = dict(institute_id="H-LX", patient_id="PAT-237203", visit_id="237203")
    with engine.begin() as conn:
        conn.execute(
            text(
                f"""
                INSERT INTO {schema}.inpat_prescription
                (institute_id, patient_id, visit_id, prescription_id, order_type, order_status, is_deleted, prescribed_datetime, prescribed_doctor, dept_name)
                VALUES
                (:institute_id, :patient_id, :visit_id, 'RX-237203-01', '出院带药', '完成', '0', '2026-10-12 09:30:00', '张医生', '心血管内科'),
                (:institute_id, :patient_id, :visit_id, 'RX-237203-02', '普通医嘱', '完成', '0', '2026-10-12 09:31:00', '张医生', '心血管内科'),
                (:institute_id, :patient_id, :visit_id, 'RX-237203-03', '出院带药', '撤销', '0', '2026-10-12 09:32:00', '张医生', '心血管内科'),
                (:institute_id, :patient_id, :visit_id, 'RX-237203-04', '出院带药', '完成', '1', '2026-10-12 09:33:00', '张医生', '心血管内科'),
                ('H-LX', 'PAT-OTHER', '237203', 'RX-OTHER-PATIENT', '出院带药', '完成', '0', '2026-10-12 09:35:00', '李医生', '消化内科'),
                ('H-OTHER', 'PAT-237203', '237203', 'RX-OTHER-INST', '出院带药', '完成', '0', '2026-10-12 09:36:00', '王医生', '呼吸内科')
                """
            ),
            ident,
        )
        items = [
            # 7 种有效出院带药（含速效救心丸，及1条故意缺给药途径和频次以测“未提供”）
            ("RX-237203-01", "ITEM-1", "阿司匹林肠溶片", "", "100mg×30片", "100", "mg", "口服", "Qd", "0"),
            ("RX-237203-01", "ITEM-2", "硫酸氢氯吡格雷片", "", "75mg×7片", "75", "mg", "口服", "Qd", "0"),
            ("RX-237203-01", "ITEM-3", "阿托伐他汀钙片", "", "20mg×7片", "20", "mg", "口服", "Qn", "0"),
            ("RX-237203-01", "ITEM-4", "琥珀酸美托洛尔缓释片", "", "47.5mg×7片", "47.5", "mg", "口服", "Qd", "0"),
            ("RX-237203-01", "ITEM-5", "培哚普利叔丁胺片", "", "4mg×30片", "4", "mg", "口服", "Qd", "0"),
            ("RX-237203-01", "ITEM-6", "单硝酸异山梨酯缓释片", "", "40mg×24片", "40", "mg", "", "", "0"),
            ("RX-237203-01", "ITEM-7", "速效救心丸", "", "40mg×200粒", "6", "丸", "舌下含服", "必要时", "0"),
            # 被排除的行：普通医嘱、已撤销、已删除处方、已删除明细、孤立明细
            ("RX-237203-02", "ITEM-EX-1", "氯化钠注射液", "", "250ml", "250", "ml", "静滴", "Qd", "0"),
            ("RX-237203-03", "ITEM-EX-2", "硝酸甘油片", "", "0.5mg×100片", "0.5", "mg", "舌下含服", "必要时", "0"),
            ("RX-237203-04", "ITEM-EX-3", "呋塞米片", "", "20mg×100片", "20", "mg", "口服", "Qd", "0"),
            ("RX-237203-01", "ITEM-EX-4", "被删作废药", "", "10mg×10片", "10", "mg", "口服", "Qd", "1"),
            ("RX-ORPHAN", "ITEM-EX-5", "孤立处方明细药", "", "5mg×10片", "5", "mg", "口服", "Qd", "0"),
        ]
        for rx_id, item_id, gname, bname, spec, dose, unit, route, freq, deleted in items:
            conn.execute(
                text(
                    f"""
                    INSERT INTO {schema}.inpat_prescription_item
                    (institute_id, patient_id, visit_id, prescription_id, prescription_item_id, generic_name, brand_name, drug_specification, single_dose, single_dose_unit, drug_apply_method, drug_frequency, dose_form, is_deleted)
                    VALUES
                    (:institute_id, :patient_id, :visit_id, :rx_id, :item_id, :gname, :bname, :spec, :dose, :unit, :route, :freq, '', :deleted)
                    """
                ),
                {
                    **ident,
                    "rx_id": rx_id,
                    "item_id": item_id,
                    "gname": gname,
                    "bname": bname,
                    "spec": spec,
                    "dose": dose,
                    "unit": unit,
                    "route": route,
                    "freq": freq,
                    "deleted": deleted,
                },
            )
        # 同住院号不同患者、不同机构混淆行
        conn.execute(
            text(
                f"""
                INSERT INTO {schema}.inpat_prescription_item
                (institute_id, patient_id, visit_id, prescription_id, prescription_item_id, generic_name, brand_name, drug_specification, single_dose, single_dose_unit, drug_apply_method, drug_frequency, dose_form, is_deleted)
                VALUES
                ('H-LX', 'PAT-OTHER', '237203', 'RX-OTHER-PATIENT', 'OTHER-1', '奥美拉唑肠溶胶囊', '', '20mg×14粒', '20', 'mg', '口服', 'Bid', '', '0'),
                ('H-OTHER', 'PAT-237203', '237203', 'RX-OTHER-INST', 'OTHER-2', '氨溴索片', '', '30mg×20片', '30', 'mg', '口服', 'Tid', '', '0')
                """
            )
        )


def _seed_case_249588(engine, schema: str = "cdm"):
    ident = dict(institute_id="H-LX", patient_id="PAT-249588", visit_id="249588")
    with engine.begin() as conn:
        conn.execute(
            text(
                f"""
                INSERT INTO {schema}.inpat_prescription
                (institute_id, patient_id, visit_id, prescription_id, order_type, order_status, is_deleted, prescribed_datetime, prescribed_doctor, dept_name)
                VALUES
                (:institute_id, :patient_id, :visit_id, 'RX-249588-01', '出院带药', '完成', '0', '2026-10-15 10:00:00', '赵医生', '消化内科')
                """
            ),
            ident,
        )
        drugs = [
            ("ITEM-1", "瑞巴派特", "0.1 g×24片", "0.1", "g", "口服", "一天三次"),
            ("ITEM-2", "螺内酯", "20 mg×100片", "20", "mg", "口服", "一天一次"),
            ("ITEM-3", "雷贝拉唑钠肠溶片", "10mg×14片", "10", "mg", "口服", "Qd"),
            ("ITEM-4", "莫沙必利片", "5mg×24片", "5", "mg", "口服", "Tid"),
            ("ITEM-5", "铝碳酸镁咀嚼片", "0.5g×20片", "1", "g", "口服", "Tid"),
            ("ITEM-6", "双歧杆菌三联活菌胶囊", "210mg×24粒", "420", "mg", "口服", "Bid"),
            ("ITEM-7", "复方消化酶胶囊", "20粒/盒", "1", "粒", "口服", "Tid"),
            ("ITEM-8", "谷氨酰胺胶囊", "0.25g×24粒", "0.5", "g", "口服", "Tid"),
            ("ITEM-9", "曲美布汀分散片", "0.1g×20片", "0.1", "g", "口服", "Tid"),
        ]
        for item_id, name, spec, dose, unit, route, freq in drugs:
            conn.execute(
                text(
                    f"""
                    INSERT INTO {schema}.inpat_prescription_item
                    (institute_id, patient_id, visit_id, prescription_id, prescription_item_id, generic_name, brand_name, drug_specification, single_dose, single_dose_unit, drug_apply_method, drug_frequency, dose_form, is_deleted)
                    VALUES
                    (:institute_id, :patient_id, :visit_id, 'RX-249588-01', :item_id, :name, '', :spec, :dose, :unit, :route, :freq, '', '0')
                    """
                ),
                {
                    **ident,
                    "item_id": item_id,
                    "name": name,
                    "spec": spec,
                    "dose": dose,
                    "unit": unit,
                    "route": route,
                    "freq": freq,
                },
            )


def _build_client(monkeypatch, engine, *, user_role="admin", user_institute=None):
    monkeypatch.setattr(clinical_connection, "configured", lambda: True)
    monkeypatch.setattr(clinical_connection, "get_engine", lambda: engine)
    monkeypatch.setattr(clinical_connection, "source_binding", lambda: "synthetic-cdm-binding")
    monkeypatch.setattr(assembly, "engine", engine)
    assembly._columns_for_engine.cache_clear()

    app = FastAPI()
    app.include_router(emr_render.router, dependencies=[Depends(clinical_sources.bind_request)])
    user = {"id": "u-test", "roles": [user_role], "institute_id": user_institute}
    app.dependency_overrides[get_current_user] = lambda: user

    @app.middleware("http")
    async def attach_clinical_source(request, call_next):
        request.state.current_user = user
        request.state.clinical_source = {
            "id": "independent_cdm",
            "binding": "synthetic-cdm-binding",
        }
        return await call_next(request)

    return TestClient(app)


def test_case_237203_filtering_grouping_columns_and_cross_case_isolation(monkeypatch):
    engine = _create_sqlite_clinical_engine("cdm")
    _seed_case_237203(engine, "cdm")
    client = _build_client(monkeypatch, engine)

    resp = client.get(
        "/api/v1/emr/237203/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-237203",
            "visit_id": "237203",
            "source_view": "current",
        },
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["availability_status"] == "available"
    assert data["total_prescriptions"] == 1
    assert data["total_items"] == 7

    group = data["prescriptions"][0]
    assert group["prescription_id"] == "RX-237203-01"
    names = [item["drug_name"] for item in group["items"]]
    assert len(names) == 7
    assert "速效救心丸" in names
    assert all(
        excluded not in names
        for excluded in ("氯化钠注射液", "硝酸甘油片", "呋塞米片", "被删作废药", "孤立处方明细药", "奥美拉唑肠溶胶囊", "氨溴索片")
    )

    suxiao = next(item for item in group["items"] if item["drug_name"] == "速效救心丸")
    assert suxiao["specification"] == "40mg×200粒"
    assert suxiao["single_dose"] == "6"
    assert suxiao["single_dose_unit"] == "丸"
    assert suxiao["single_dose_display"] == "6丸"
    assert suxiao["route"] == "舌下含服"
    assert suxiao["frequency"] == "必要时"

    isosorbide = next(item for item in group["items"] if item["drug_name"] == "单硝酸异山梨酯缓释片")
    assert isosorbide["route"] == ""
    assert isosorbide["frequency"] == ""

    # 同住院号不同患者不得串病例
    resp_other = client.get(
        "/api/v1/emr/237203/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-OTHER",
            "visit_id": "237203",
            "source_view": "current",
        },
    )
    assert resp_other.status_code == 200
    other_items = resp_other.json()["data"]["prescriptions"][0]["items"]
    assert [item["drug_name"] for item in other_items] == ["奥美拉唑肠溶胶囊"]


def test_case_249588_preserves_verbatim_values_and_no_typo_fixing(monkeypatch):
    engine = _create_sqlite_clinical_engine("cdm")
    _seed_case_249588(engine, "cdm")
    client = _build_client(monkeypatch, engine)

    resp = client.get(
        "/api/v1/emr/249588/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-249588",
            "visit_id": "249588",
            "source_view": "current",
        },
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["availability_status"] == "available"
    assert data["total_items"] == 9
    items = data["prescriptions"][0]["items"]
    rebamipide = next(item for item in items if item["drug_name"] == "瑞巴派特")
    spironolactone = next(item for item in items if item["drug_name"] == "螺内酯")
    assert rebamipide["single_dose_display"] == "0.1 g"
    assert spironolactone["single_dose_display"] == "20 mg"


def test_empty_missing_material_and_db_error_isolation(monkeypatch):
    engine = _create_sqlite_clinical_engine("cdm")
    # 仅有非出院带药或0行有效处方
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO cdm.inpat_prescription
                (institute_id, patient_id, visit_id, prescription_id, order_type, order_status, is_deleted)
                VALUES ('H-LX', 'PAT-EMPTY', 'V-EMPTY', 'RX-E1', '普通医嘱', '完成', '0')
                """
            )
        )
    client = _build_client(monkeypatch, engine)
    empty_resp = client.get(
        "/api/v1/emr/V-EMPTY/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-EMPTY",
            "visit_id": "V-EMPTY",
            "source_view": "current",
        },
    )
    assert empty_resp.status_code == 200
    assert empty_resp.json()["data"]["availability_status"] == "empty"
    assert empty_resp.json()["data"]["message"] == "未见出院带药处方"

    # 材料表缺失 -> material_missing
    monkeypatch.setattr(assembly, "_get_table_columns", lambda *_args, **_kwargs: ())
    missing_resp = client.get(
        "/api/v1/emr/V-EMPTY/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-EMPTY",
            "visit_id": "V-EMPTY",
            "source_view": "current",
        },
    )
    assert missing_resp.status_code == 200
    assert missing_resp.json()["data"]["availability_status"] == "material_missing"

    # 读取异常 -> 503 且不泄露底层异常；同时其他文书接口 /documents 仍可正常返回
    monkeypatch.setattr(
        emr_render,
        "load_current_documents",
        lambda **_kwargs: {
            "documents": [
                {
                    "id": "D-ADM-1",
                    "document_id": "D-ADM-1",
                    "doc_type": "admission_record",
                    "doc_name": "入院记录",
                    "execution_domain": "admission",
                    "content": "入院记录正文",
                    "has_content": True,
                }
            ],
            "documents_tree": [],
            "empty_reason": "",
        },
    )

    def raise_failure(**_):
        raise RuntimeError("db-read-boom-internal")

    monkeypatch.setattr(
        "app.services.bundles.discharge_prescriptions.load_current_discharge_prescriptions",
        raise_failure,
    )
    err_resp = client.get(
        "/api/v1/emr/V-EMPTY/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-EMPTY",
            "visit_id": "V-EMPTY",
            "source_view": "current",
        },
    )
    assert err_resp.status_code == 503
    assert "db-read-boom-internal" not in err_resp.text

    docs_resp = client.get(
        "/api/v1/emr/V-EMPTY/documents",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-EMPTY",
            "visit_id": "V-EMPTY",
            "source_view": "current",
            "view": "full",
        },
    )
    assert docs_resp.status_code == 200
    assert len(docs_resp.json()["data"]["documents"]) == 1


def test_historical_snapshot_complete_vs_summary_only_and_mutated_live_db(monkeypatch):
    engine = _create_sqlite_clinical_engine("cdm")
    _seed_case_237203(engine, "cdm")
    # 模拟当前库新增第8个药物，验证历史冻结快照不会读到当前修改后的第8个药
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO cdm.inpat_prescription_item
                (institute_id, patient_id, visit_id, prescription_id, prescription_item_id, generic_name, brand_name, drug_specification, single_dose, single_dose_unit, drug_apply_method, drug_frequency, dose_form, is_deleted)
                VALUES
                ('H-LX', 'PAT-237203', '237203', 'RX-237203-01', 'ITEM-8-MUTATED', '当前新加药物', '', '10mg×10片', '10', 'mg', '口服', 'Qd', '', '0')
                """
            )
        )

    client = _build_client(monkeypatch, engine)
    monkeypatch.setattr(
        case_material,
        "identity_check",
        lambda frozen, identity: (
            None
            if frozen.get("identity") == list(identity)
            else (_ for _ in ()).throw(case_material.MaterialSnapshotError("mismatch"))
        ),
    )

    # 1. 完整历史冻结快照（仅保留当时的2条处方，不含后加的 ITEM-8-MUTATED）
    complete_snapshot = {
        "protocol": case_material.PROTOCOL,
        "identity": ["H-LX", "PAT-237203", "237203"],
        "binding": "synthetic-cdm-binding",
        "read_contract": {"discharge_prescription_retained": True},
        "columns": {
            "inpat_prescription": (
                "prescription_id",
                "order_type",
                "order_status",
                "is_deleted",
                "prescribed_datetime",
            ),
            "inpat_prescription_item": (
                "prescription_id",
                "prescription_item_id",
                "generic_name",
                "drug_specification",
                "single_dose",
                "single_dose_unit",
                "drug_apply_method",
                "drug_frequency",
                "is_deleted",
            ),
        },
        "tables": {
            "inpat_prescription": [
                {
                    "institute_id": "H-LX",
                    "patient_id": "PAT-237203",
                    "visit_id": "237203",
                    "prescription_id": "RX-HIST-1",
                    "order_type": "出院带药",
                    "order_status": "完成",
                    "is_deleted": "0",
                    "prescribed_datetime": "2026-10-10 08:00:00",
                }
            ],
            "inpat_prescription_item": [
                {
                    "institute_id": "H-LX",
                    "patient_id": "PAT-237203",
                    "visit_id": "237203",
                    "prescription_id": "RX-HIST-1",
                    "prescription_item_id": "HIST-ITEM-1",
                    "generic_name": "速效救心丸",
                    "drug_specification": "40mg×200粒",
                    "single_dose": "6",
                    "single_dose_unit": "丸",
                    "drug_apply_method": "舌下含服",
                    "drug_frequency": "必要时",
                    "is_deleted": "0",
                },
                {
                    "institute_id": "H-LX",
                    "patient_id": "PAT-237203",
                    "visit_id": "237203",
                    "prescription_id": "RX-HIST-1",
                    "prescription_item_id": "HIST-ITEM-2",
                    "generic_name": "速效救心丸",
                    "drug_specification": "40mg×60粒",
                    "single_dose": "4",
                    "single_dose_unit": "丸",
                    "drug_apply_method": "舌下含服",
                    "drug_frequency": "必要时",
                    "is_deleted": "0",
                },
            ],
        },
    }
    monkeypatch.setattr(case_material, "current", lambda: deepcopy(complete_snapshot))
    monkeypatch.setattr(
        "app.services.bundles.discharge_prescriptions.load_current_discharge_prescriptions",
        lambda **_kwargs: pytest.fail("历史快照查看绝不能回查当前库"),
    )

    hist_resp = client.get(
        "/api/v1/emr/237203/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-237203",
            "visit_id": "237203",
            "job_id": "job-hist-complete",
            "source_view": "saved",
        },
    )
    assert hist_resp.status_code == 200
    hist_data = hist_resp.json()["data"]
    assert hist_data["material_source"] == "historical_snapshot"
    assert hist_data["total_items"] == 2
    assert hist_data["prescriptions"][0]["prescription_id"] == "RX-HIST-1"
    # 验证同名多条不会被按药名去重折叠
    assert [item["prescription_item_id"] for item in hist_data["prescriptions"][0]["items"]] == [
        "HIST-ITEM-1",
        "HIST-ITEM-2",
    ]

    # 2. 旧快照仅有窄表头字段/未保存处方明细 -> 返回 not_retained + 明确提示，不回查当前库
    summary_only_snapshot = {
        "protocol": case_material.PROTOCOL,
        "identity": ["H-LX", "PAT-237203", "237203"],
        "binding": "synthetic-cdm-binding",
        "read_contract": {},
        "columns": {
            "inpat_prescription": ("prescription_id", "order_type"),
            "inpat_prescription_item": ("prescription_id",),
        },
        "tables": {
            "inpat_prescription": [{"prescription_id": "RX-OLD", "order_type": "出院带药"}],
            "inpat_prescription_item": [{"prescription_id": "RX-OLD"}],
        },
    }
    monkeypatch.setattr(case_material, "current", lambda: deepcopy(summary_only_snapshot))
    old_resp = client.get(
        "/api/v1/emr/237203/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-237203",
            "visit_id": "237203",
            "job_id": "job-hist-old",
            "source_view": "saved",
        },
    )
    assert old_resp.status_code == 200
    old_data = old_resp.json()["data"]
    assert old_data["availability_status"] == "not_retained"
    assert old_data["message"] == "本次质控未保存可查看的处方明细"
    assert old_data["prescriptions"] == []

    # 3. 无冻结快照对象时（历史任务未保存快照） -> 同样返回 not_retained，不回查当前库
    monkeypatch.setattr(case_material, "current", lambda: None)
    no_snap_resp = client.get(
        "/api/v1/emr/237203/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-237203",
            "visit_id": "237203",
            "job_id": "job-hist-missing",
            "source_view": "saved",
        },
    )
    assert no_snap_resp.status_code == 200
    assert no_snap_resp.json()["data"]["availability_status"] == "not_retained"
    assert no_snap_resp.json()["data"]["message"] == "本次质控未保存可查看的处方明细"

    # 4. source_view=current 与 job_id 冲突直接拒绝
    conflict_resp = client.get(
        "/api/v1/emr/237203/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-237203",
            "visit_id": "237203",
            "job_id": "job-hist-old",
            "source_view": "current",
        },
    )
    assert conflict_resp.status_code == 409


def test_customer_sample_material_copy_reads_bound_schema(monkeypatch):
    engine = _create_sqlite_clinical_engine("cdm", "pdfmat_abcdef123456")
    # 故意在 cdm 和副本 schema 放不同处方，验证副本严格读取其绑定 schema
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO pdfmat_abcdef123456.inpat_prescription
                (institute_id, patient_id, visit_id, prescription_id, order_type, order_status, is_deleted)
                VALUES ('CUSTOMER_TEST', 'pdfp_case1', 'pdfv_case1', 'RX-COPY-1', '出院带药', '完成', '0')
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO pdfmat_abcdef123456.inpat_prescription_item
                (institute_id, patient_id, visit_id, prescription_id, prescription_item_id, generic_name, drug_specification, single_dose, single_dose_unit, drug_apply_method, drug_frequency, is_deleted)
                VALUES ('CUSTOMER_TEST', 'pdfp_case1', 'pdfv_case1', 'RX-COPY-1', 'COPY-ITEM-1', '副本降压片', '5mg×14片', '5', 'mg', '口服', 'Qd', '0')
                """
            )
        )
    monkeypatch.setattr(
        validation_material_source,
        "_registered_schema",
        lambda inst, pat, vis: "pdfmat_abcdef123456",
    )
    client = _build_client(monkeypatch, engine)
    resp = client.get(
        "/api/v1/emr/pdfv_case1/discharge-prescriptions",
        params={
            "institute_id": "CUSTOMER_TEST",
            "patient_id": "pdfp_case1",
            "visit_id": "pdfv_case1",
            "source_view": "current",
        },
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["material_source"] == "material_copy"
    assert data["total_items"] == 1
    assert data["prescriptions"][0]["items"][0]["drug_name"] == "副本降压片"


def test_qc_preflight_columns_not_expanded_and_restricted_account_falls_back(monkeypatch):
    from app.services import clinical_source_contract

    full_item_cols = (
        "institute_id",
        "patient_id",
        "visit_id",
        "prescription_id",
        "prescription_item_id",
        "generic_name",
        "brand_name",
        "drug_specification",
        "single_dose",
        "single_dose_unit",
        "drug_apply_method",
        "drug_frequency",
        "dose_form",
        "is_deleted",
    )
    _required, selected = clinical_source_contract.read_columns(
        "inpat_prescription_item",
        full_item_cols,
        primary_documents_only=False,
    )
    # 浏览扩展展示列绝不能进入质控预检必需/读取列，避免扩大现场只读账号权限要求。
    assert "drug_specification" not in selected
    assert "single_dose" not in selected
    assert "single_dose_unit" not in selected
    assert "drug_frequency" not in selected

    # 模拟现场只读账号仅具备原列权限（访问扩展列报错），验证：
    # 1) 可选捕获不阻断质控取材；2) 浏览接口自动降级到基础列并正常展示药名与给药途径。
    engine = _create_sqlite_clinical_engine("cdm")
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO cdm.inpat_prescription
                (institute_id, patient_id, visit_id, prescription_id, order_type, order_status, is_deleted)
                VALUES ('H-LX', 'PAT-RESTRICT', 'V-RESTRICT', 'RX-RES-1', '出院带药', '完成', '0')
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO cdm.inpat_prescription_item
                (institute_id, patient_id, visit_id, prescription_id, prescription_item_id, generic_name, drug_specification, single_dose, single_dose_unit, drug_apply_method, drug_frequency, is_deleted)
                VALUES ('H-LX', 'PAT-RESTRICT', 'V-RESTRICT', 'RX-RES-1', 'RES-ITEM-1', '速效救心丸', '40mg×200粒', '6', '丸', '舌下含服', '必要时', '0')
                """
            )
        )

    orig_exec = discharge_prescriptions._execute_prescription_select

    def _deny_extended_columns(connection, *, selected_columns, **kwargs):
        forbidden = {"drug_specification", "single_dose", "single_dose_unit", "drug_frequency"}
        if set(selected_columns) & forbidden:
            raise PermissionError("permission denied for extended display columns")
        return orig_exec(connection, selected_columns=selected_columns, **kwargs)

    monkeypatch.setattr(discharge_prescriptions, "_execute_prescription_select", _deny_extended_columns)
    with engine.connect() as conn:
        with conn.begin():
            captured = discharge_prescriptions.capture_optional_discharge_prescriptions(
                connection=conn,
                schema="cdm",
                identity=("H-LX", "PAT-RESTRICT", "V-RESTRICT"),
                table_columns={
                    "inpat_prescription": assembly._get_table_columns("cdm", "inpat_prescription")
                    if False
                    else (
                        "institute_id",
                        "patient_id",
                        "visit_id",
                        "prescription_id",
                        "order_type",
                        "order_status",
                        "is_deleted",
                    ),
                    "inpat_prescription_item": full_item_cols,
                },
            )
    assert captured is not None
    assert captured["partial_columns"] is True
    assert len(captured["items"]) == 1
    assert captured["items"][0]["generic_name"] == "速效救心丸"
    assert "drug_specification" not in captured["items"][0]

    client = _build_client(monkeypatch, engine)
    resp = client.get(
        "/api/v1/emr/V-RESTRICT/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-RESTRICT",
            "visit_id": "V-RESTRICT",
            "source_view": "current",
        },
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["availability_status"] == "available"
    assert data["total_items"] == 1
    row = data["prescriptions"][0]["items"][0]
    assert row["drug_name"] == "速效救心丸"
    assert row["route"] == "舌下含服"
    assert row["specification"] == ""
    assert row["single_dose_display"] == ""
    assert row["frequency"] == ""


def test_legacy_snapshot_reads_frozen_queries_when_tables_lack_detail_columns(monkeypatch):
    from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows

    identity = ("H-LX", "PAT-237203", "237203")
    monkeypatch.setattr(case_material, "source_binding", lambda _identity: "synthetic-cdm-binding")
    rx_qkey = case_material.query_key(
        "read_luxian_0609_snapshot_source_rows",
        {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "source_key": "inpat_prescription",
            "source_schema": "cdm",
        },
        "cdm",
    )
    item_qkey = case_material.query_key(
        "read_luxian_0609_snapshot_source_rows",
        {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "source_key": "inpat_prescription_item",
            "source_schema": "cdm",
        },
        "cdm",
    )
    legacy_snapshot = {
        "protocol": case_material.PROTOCOL,
        "identity": list(identity),
        "binding": "synthetic-cdm-binding",
        "schema": "cdm",
        "read_contract": {},
        "columns": {
            "inpat_prescription": ("create_time", "dept_name", "institute_id", "patient_id", "visit_id"),
            "inpat_prescription_item": ("create_time", "institute_id", "patient_id", "visit_id"),
        },
        "tables": {
            "inpat_prescription": [{"create_time": "2026-10-10", "dept_name": "心内科"}],
            "inpat_prescription_item": [{"create_time": "2026-10-10"}],
        },
        "queries": {
            rx_qkey: {
                "value": case_material.encode(
                    SnapshotSourceRows.create(
                        source_key="inpat_prescription",
                        rows=[
                            {
                                "prescription_id": "RX-LEGACY-1",
                                "order_type": "出院带药",
                                "order_status": "完成",
                                "is_deleted": False,
                            }
                        ],
                        truncated=False,
                        limit_rows=200,
                    )
                )
            },
            item_qkey: {
                "value": case_material.encode(
                    SnapshotSourceRows.create(
                        source_key="inpat_prescription_item",
                        rows=[
                            {
                                "prescription_id": "RX-LEGACY-1",
                                "prescription_item_id": "LEG-1",
                                "generic_name": "速效救心丸",
                                "drug_apply_method": "舌下含服",
                                "is_deleted": False,
                            },
                            {
                                "prescription_id": "RX-LEGACY-1",
                                "prescription_item_id": "LEG-DEL",
                                "generic_name": "已删药品",
                                "drug_apply_method": "口服",
                                "is_deleted": True,
                            },
                        ],
                        truncated=False,
                        limit_rows=200,
                    )
                )
            },
        },
    }

    payload = discharge_prescriptions.load_frozen_discharge_prescriptions(legacy_snapshot, identity)
    assert payload["availability_status"] == "available"
    assert payload["material_source"] == "historical_snapshot"
    assert payload["total_items"] == 1
    assert payload["prescriptions"][0]["prescription_id"] == "RX-LEGACY-1"
    item = payload["prescriptions"][0]["items"][0]
    assert item["drug_name"] == "速效救心丸"
    assert item["route"] == "舌下含服"
    assert item["specification"] == ""
    assert item["single_dose_display"] == ""
    assert item["frequency"] == ""


def test_deleted_bool_items_missing_and_truncation_are_distinct(monkeypatch):
    identity = ("H-LX", "PAT-EDGE", "V-EDGE")

    # 1. 明细 is_deleted=True（Python bool）必须被排除；表头有效但明细为空时返回 items_missing，而非“未见出院带药处方”
    items_missing = discharge_prescriptions.build_discharge_prescriptions_payload(
        identity=identity,
        prescription_rows=[
            {
                "institute_id": "H-LX",
                "patient_id": "PAT-EDGE",
                "visit_id": "V-EDGE",
                "prescription_id": "RX-ONLY-HEADER",
                "order_type": "出院带药",
                "order_status": "完成",
                "is_deleted": False,
            }
        ],
        item_rows=[
            {
                "institute_id": "H-LX",
                "patient_id": "PAT-EDGE",
                "visit_id": "V-EDGE",
                "prescription_id": "RX-ONLY-HEADER",
                "prescription_item_id": "DEL-BOOL-1",
                "generic_name": "被逻辑删除的药",
                "is_deleted": True,
            }
        ],
        material_source="current",
    )
    assert items_missing["availability_status"] == "items_missing"
    assert items_missing["total_prescriptions"] == 1
    assert items_missing["total_items"] == 0
    assert items_missing["message"] != "未见出院带药处方"

    # 2. 读取超过上限（limit+1 探测命中）返回 incomplete + is_truncated=True
    engine = _create_sqlite_clinical_engine("cdm")
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO cdm.inpat_prescription
                (institute_id, patient_id, visit_id, prescription_id, order_type, order_status, is_deleted)
                VALUES ('H-LX', 'PAT-TRUNC', 'V-TRUNC', 'RX-T1', '出院带药', '完成', '0')
                """
            )
        )
        for idx in range(3):
            conn.execute(
                text(
                    """
                    INSERT INTO cdm.inpat_prescription_item
                    (institute_id, patient_id, visit_id, prescription_id, prescription_item_id, generic_name, is_deleted)
                    VALUES ('H-LX', 'PAT-TRUNC', 'V-TRUNC', 'RX-T1', :iid, :name, '0')
                    """
                ),
                {"iid": f"T-{idx}", "name": f"药{idx}"},
            )
    monkeypatch.setattr(discharge_prescriptions, "VIEW_ROW_LIMIT", 2)
    client = _build_client(monkeypatch, engine)
    trunc_resp = client.get(
        "/api/v1/emr/V-TRUNC/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-TRUNC",
            "visit_id": "V-TRUNC",
            "source_view": "current",
        },
    )
    assert trunc_resp.status_code == 200
    trunc_data = trunc_resp.json()["data"]
    assert trunc_data["availability_status"] == "incomplete"
    assert trunc_data["is_truncated"] is True
    assert trunc_data["total_items"] == 2


def test_missing_validity_column_privilege_returns_validity_unverifiable(monkeypatch):
    engine = _create_sqlite_clinical_engine("cdm")
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO cdm.inpat_prescription
                (institute_id, patient_id, visit_id, prescription_id, order_type, order_status, is_deleted)
                VALUES ('H-LX', 'PAT-VAL', 'V-VAL', 'RX-DEL-1', '出院带药', '完成', '1')
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO cdm.inpat_prescription_item
                (institute_id, patient_id, visit_id, prescription_id, prescription_item_id, generic_name, drug_specification, single_dose, single_dose_unit, drug_apply_method, drug_frequency, is_deleted)
                VALUES ('H-LX', 'PAT-VAL', 'V-VAL', 'RX-DEL-1', 'V-ITEM-1', '已删处方药', '10mg', '10', 'mg', '口服', 'Qd', '0')
                """
            )
        )

    client = _build_client(monkeypatch, engine)

    # 1. 无权读取 is_deleted 时，不能把已删除处方当成有效展示，必须返回“无法核实处方有效性”
    monkeypatch.setattr(
        discharge_prescriptions,
        "_filter_pg_readable_columns",
        lambda _conn, *, schema, table, candidate_columns: (
            [col for col in candidate_columns if col != "is_deleted"],
            True,
        ),
    )
    resp_no_del = client.get(
        "/api/v1/emr/V-VAL/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-VAL",
            "visit_id": "V-VAL",
            "source_view": "current",
        },
    )
    assert resp_no_del.status_code == 200
    data_no_del = resp_no_del.json()["data"]
    assert data_no_del["availability_status"] == "validity_unverifiable"
    assert data_no_del["message"] == "无法核实处方有效性"
    assert data_no_del["prescriptions"] == []

    # 2. 无权读取 order_status 时，不能误报“未见出院带药处方”，必须返回“无法核实处方有效性”
    monkeypatch.setattr(
        discharge_prescriptions,
        "_filter_pg_readable_columns",
        lambda _conn, *, schema, table, candidate_columns: (
            [col for col in candidate_columns if col != "order_status"],
            True,
        ),
    )
    resp_no_status = client.get(
        "/api/v1/emr/V-VAL/discharge-prescriptions",
        params={
            "institute_id": "H-LX",
            "patient_id": "PAT-VAL",
            "visit_id": "V-VAL",
            "source_view": "current",
        },
    )
    assert resp_no_status.status_code == 200
    data_no_status = resp_no_status.json()["data"]
    assert data_no_status["availability_status"] == "validity_unverifiable"
    assert data_no_status["message"] == "无法核实处方有效性"
    assert data_no_status["message"] != "未见出院带药处方"


def test_partial_missing_items_keeps_both_valid_headers_and_counts_all_headers():
    identity = ("H-LX", "PAT-PARTIAL", "V-PARTIAL")
    payload = discharge_prescriptions.build_discharge_prescriptions_payload(
        identity=identity,
        prescription_rows=[
            {
                "institute_id": "H-LX",
                "patient_id": "PAT-PARTIAL",
                "visit_id": "V-PARTIAL",
                "prescription_id": "RX-A",
                "order_type": "出院带药",
                "order_status": "完成",
                "is_deleted": "0",
                "prescribed_datetime": "2026-10-12 09:00:00",
            },
            {
                "institute_id": "H-LX",
                "patient_id": "PAT-PARTIAL",
                "visit_id": "V-PARTIAL",
                "prescription_id": "RX-B",
                "order_type": "出院带药",
                "order_status": "完成",
                "is_deleted": "0",
                "prescribed_datetime": "2026-10-12 09:10:00",
            },
        ],
        item_rows=[
            {
                "institute_id": "H-LX",
                "patient_id": "PAT-PARTIAL",
                "visit_id": "V-PARTIAL",
                "prescription_id": "RX-A",
                "prescription_item_id": "A-1",
                "generic_name": "阿司匹林肠溶片",
                "drug_specification": "100mg×30片",
                "single_dose": "100",
                "single_dose_unit": "mg",
                "drug_apply_method": "口服",
                "drug_frequency": "Qd",
                "is_deleted": "0",
            }
        ],
        material_source="current",
    )
    assert payload["availability_status"] == "available"
    assert payload["total_prescriptions"] == 2
    assert payload["total_items"] == 1
    by_id = {group["prescription_id"]: group for group in payload["prescriptions"]}
    assert set(by_id) == {"RX-A", "RX-B"}
    assert by_id["RX-A"]["items_missing"] is False
    assert len(by_id["RX-A"]["items"]) == 1
    assert by_id["RX-B"]["items_missing"] is True
    assert by_id["RX-B"]["items"] == []


def test_snapshot_persist_drops_optional_views_only_when_optional_views_cause_overflow(
    monkeypatch, tmp_path
):
    from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows

    identity = ("H-LX", "PAT-CAP", "V-CAP")
    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path))
    monkeypatch.setattr(case_material, "source_binding", lambda _identity: "synthetic-cdm-binding")
    monkeypatch.setattr(case_material, "MAX_BYTES", 4096)

    rx_qkey = case_material.query_key(
        "read_luxian_0609_snapshot_source_rows",
        {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "source_key": "inpat_prescription",
            "source_schema": "cdm",
        },
        "cdm",
    )
    item_qkey = case_material.query_key(
        "read_luxian_0609_snapshot_source_rows",
        {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "source_key": "inpat_prescription_item",
            "source_schema": "cdm",
        },
        "cdm",
    )
    core_snapshot = {
        "protocol": case_material.PROTOCOL,
        "identity": list(identity),
        "binding": "synthetic-cdm-binding",
        "schema": "cdm",
        "read_contract": {"discharge_prescription_retained": True},
        "columns": {},
        "tables": {},
        "queries": {
            rx_qkey: {
                "value": case_material.encode(
                    SnapshotSourceRows.create(
                        source_key="inpat_prescription",
                        rows=[
                            {
                                "prescription_id": "RX-CAP-1",
                                "order_type": "出院带药",
                                "order_status": "完成",
                                "is_deleted": False,
                            }
                        ],
                        truncated=False,
                        limit_rows=200,
                    )
                )
            },
            item_qkey: {
                "value": case_material.encode(
                    SnapshotSourceRows.create(
                        source_key="inpat_prescription_item",
                        rows=[
                            {
                                "prescription_id": "RX-CAP-1",
                                "prescription_item_id": "CAP-1",
                                "generic_name": "速效救心丸",
                                "drug_apply_method": "舌下含服",
                                "is_deleted": False,
                            }
                        ],
                        truncated=False,
                        limit_rows=200,
                    )
                )
            },
        },
        # 追加超大可选浏览材料使其超出 4096 上限
        "optional_views": {
            "discharge_prescriptions": {
                "prescriptions": [{"prescription_id": "RX-CAP-1", "pad": "x" * 5000}],
                "items": [],
            }
        },
    }

    persisted = case_material.persist("job-cap-optional", core_snapshot)
    assert "optional_views" not in persisted
    assert persisted["read_contract"].get("discharge_prescription_retained") is None
    # 舍弃 optional_views 后，处方浏览仍可复用既有冻结 queries
    frozen_rx = discharge_prescriptions.load_frozen_discharge_prescriptions(persisted, identity)
    assert frozen_rx["availability_status"] == "available"
    assert frozen_rx["prescriptions"][0]["items"][0]["drug_name"] == "速效救心丸"

    # 若原质控核心材料本身超限，仍保持原有 material_snapshot_capacity_exceeded 保护
    oversized_core = {
        **core_snapshot,
        "tables": {"admission_record": [{"record_content": "y" * 5000}]},
    }
    with pytest.raises(case_material.MaterialSnapshotError, match="material_snapshot_capacity_exceeded"):
        case_material.persist("job-cap-core-oversized", oversized_core)


def test_historical_snapshot_verifies_validity_across_all_three_sources_and_prefers_complete_source(
    monkeypatch,
):
    from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows

    identity = ("H-LX", "PAT-HVAL", "V-HVAL")
    monkeypatch.setattr(case_material, "source_binding", lambda _identity: "synthetic-cdm-binding")
    rx_qkey = case_material.query_key(
        "read_luxian_0609_snapshot_source_rows",
        {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "source_key": "inpat_prescription",
            "source_schema": "cdm",
        },
        "cdm",
    )
    item_qkey = case_material.query_key(
        "read_luxian_0609_snapshot_source_rows",
        {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "source_key": "inpat_prescription_item",
            "source_schema": "cdm",
        },
        "cdm",
    )
    full_columns = {
        "inpat_prescription": ("prescription_id", "order_type", "order_status", "is_deleted"),
        "inpat_prescription_item": ("prescription_id", "prescription_item_id", "generic_name", "is_deleted"),
    }

    # 1. optional_views 缺少 item.is_deleted（但元数据存在 is_deleted）且无其他完整来源 -> validity_unverifiable
    snap_opt_missing_del = {
        "protocol": case_material.PROTOCOL,
        "identity": list(identity),
        "binding": "synthetic-cdm-binding",
        "schema": "cdm",
        "columns": full_columns,
        "tables": {},
        "optional_views": {
            "discharge_prescriptions": {
                "prescriptions": [
                    {
                        "prescription_id": "RX-1",
                        "order_type": "出院带药",
                        "order_status": "完成",
                        "is_deleted": False,
                    }
                ],
                "items": [
                    {
                        "prescription_id": "RX-1",
                        "prescription_item_id": "I-1",
                        "generic_name": "未核实删除状态的药",
                    }
                ],
            }
        },
    }
    res_opt = discharge_prescriptions.load_frozen_discharge_prescriptions(snap_opt_missing_del, identity)
    assert res_opt["availability_status"] == "validity_unverifiable"
    assert res_opt["message"] == "无法核实处方有效性"
    assert res_opt["prescriptions"] == []

    # 2. tables 缺少 header.order_status -> 不能误报“未见出院带药处方”，必须返回 validity_unverifiable
    snap_tbl_missing_status = {
        "protocol": case_material.PROTOCOL,
        "identity": list(identity),
        "binding": "synthetic-cdm-binding",
        "schema": "cdm",
        "read_contract": {"discharge_prescription_retained": True},
        "columns": full_columns,
        "tables": {
            "inpat_prescription": [
                {"prescription_id": "RX-1", "order_type": "出院带药", "is_deleted": False}
            ],
            "inpat_prescription_item": [
                {
                    "prescription_id": "RX-1",
                    "prescription_item_id": "I-1",
                    "generic_name": "某药",
                    "is_deleted": False,
                }
            ],
        },
    }
    res_tbl = discharge_prescriptions.load_frozen_discharge_prescriptions(snap_tbl_missing_status, identity)
    assert res_tbl["availability_status"] == "validity_unverifiable"
    assert res_tbl["message"] == "无法核实处方有效性"

    # 3. queries 缺少 item.is_deleted -> validity_unverifiable
    snap_q_missing_del = {
        "protocol": case_material.PROTOCOL,
        "identity": list(identity),
        "binding": "synthetic-cdm-binding",
        "schema": "cdm",
        "columns": full_columns,
        "tables": {},
        "queries": {
            rx_qkey: {
                "value": case_material.encode(
                    SnapshotSourceRows.create(
                        source_key="inpat_prescription",
                        rows=[
                            {
                                "prescription_id": "RX-1",
                                "order_type": "出院带药",
                                "order_status": "完成",
                                "is_deleted": False,
                            }
                        ],
                        truncated=False,
                        limit_rows=200,
                    )
                )
            },
            item_qkey: {
                "value": case_material.encode(
                    SnapshotSourceRows.create(
                        source_key="inpat_prescription_item",
                        rows=[
                            {
                                "prescription_id": "RX-1",
                                "prescription_item_id": "I-1",
                                "generic_name": "漏存删除标记的药",
                            }
                        ],
                        truncated=False,
                        limit_rows=200,
                    )
                )
            },
        },
    }
    res_q = discharge_prescriptions.load_frozen_discharge_prescriptions(snap_q_missing_del, identity)
    assert res_q["availability_status"] == "validity_unverifiable"
    assert res_q["message"] == "无法核实处方有效性"

    # 4. 同一快照内 optional_views 缺字段但 queries 具备完整有效性字段 -> 优先使用同一快照内完整来源
    snap_fallback_within_same_snapshot = {
        **snap_opt_missing_del,
        "queries": {
            rx_qkey: {
                "value": case_material.encode(
                    SnapshotSourceRows.create(
                        source_key="inpat_prescription",
                        rows=[
                            {
                                "prescription_id": "RX-1",
                                "order_type": "出院带药",
                                "order_status": "完成",
                                "is_deleted": False,
                            }
                        ],
                        truncated=False,
                        limit_rows=200,
                    )
                )
            },
            item_qkey: {
                "value": case_material.encode(
                    SnapshotSourceRows.create(
                        source_key="inpat_prescription_item",
                        rows=[
                            {
                                "prescription_id": "RX-1",
                                "prescription_item_id": "I-DEL",
                                "generic_name": "已删药",
                                "is_deleted": True,
                            },
                            {
                                "prescription_id": "RX-1",
                                "prescription_item_id": "I-OK",
                                "generic_name": "有效药",
                                "drug_apply_method": "口服",
                                "is_deleted": False,
                            },
                        ],
                        truncated=False,
                        limit_rows=200,
                    )
                )
            },
        },
    }
    res_complete = discharge_prescriptions.load_frozen_discharge_prescriptions(
        snap_fallback_within_same_snapshot, identity
    )
    assert res_complete["availability_status"] == "available"
    assert res_complete["total_items"] == 1
    assert res_complete["prescriptions"][0]["items"][0]["drug_name"] == "有效药"


def test_historical_native_query_row_list_and_partial_empty_optional_view_fallback(monkeypatch):
    identity = ("H-LX", "PAT-NAT", "V-NAT")
    monkeypatch.setattr(case_material, "source_binding", lambda _identity: "synthetic-cdm-binding")
    rx_native_qkey = case_material.query_key(
        "read_luxian_0609_native_source_rows",
        {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "source_key": "inpat_prescription",
            "source_schema": "cdm",
        },
        "cdm",
    )
    item_native_qkey = case_material.query_key(
        "read_luxian_0609_native_source_rows",
        {
            "institute_id": identity[0],
            "patient_id": identity[1],
            "visit_id": identity[2],
            "source_key": "inpat_prescription_item",
            "source_schema": "cdm",
        },
        "cdm",
    )
    full_columns = {
        "inpat_prescription": ("prescription_id", "order_type", "order_status", "is_deleted"),
        "inpat_prescription_item": (
            "prescription_id",
            "prescription_item_id",
            "generic_name",
            "drug_apply_method",
            "is_deleted",
        ),
    }

    # 1. 精确命中的 native 查询以 list[dict] 形式冻结，必须能正常回读并通过有效性检查
    native_list_snapshot = {
        "protocol": case_material.PROTOCOL,
        "identity": list(identity),
        "binding": "synthetic-cdm-binding",
        "schema": "cdm",
        "columns": full_columns,
        "tables": {},
        "queries": {
            rx_native_qkey: {
                "value": case_material.encode(
                    [
                        {
                            "prescription_id": "RX-NAT-1",
                            "order_type": "出院带药",
                            "order_status": "完成",
                            "is_deleted": False,
                        }
                    ]
                )
            },
            item_native_qkey: {
                "value": case_material.encode(
                    [
                        {
                            "prescription_id": "RX-NAT-1",
                            "prescription_item_id": "NAT-1",
                            "generic_name": "速效救心丸",
                            "drug_apply_method": "舌下含服",
                            "is_deleted": False,
                        },
                        {
                            "prescription_id": "RX-NAT-1",
                            "prescription_item_id": "NAT-DEL",
                            "generic_name": "已删药",
                            "drug_apply_method": "口服",
                            "is_deleted": True,
                        },
                    ]
                )
            },
        },
    }
    res_native = discharge_prescriptions.load_frozen_discharge_prescriptions(
        native_list_snapshot, identity
    )
    assert res_native["availability_status"] == "available"
    assert res_native["total_prescriptions"] == 1
    assert res_native["total_items"] == 1
    assert res_native["prescriptions"][0]["items"][0]["drug_name"] == "速效救心丸"
    assert res_native["prescriptions"][0]["items"][0]["route"] == "舌下含服"

    # 2. native 查询记录了 error 时保留原有失败语义，返回 not_retained（不误当空处方）
    native_error_snapshot = {
        **native_list_snapshot,
        "queries": {
            rx_native_qkey: {"error": "SourceEvidenceTruncated"},
            item_native_qkey: native_list_snapshot["queries"][item_native_qkey],
        },
    }
    res_err = discharge_prescriptions.load_frozen_discharge_prescriptions(
        native_error_snapshot, identity
    )
    assert res_err["availability_status"] == "not_retained"

    # 3. 同一快照中 tables 有完整处方，optional_views 标为 partial_columns 且表头为空/明细有一行 ->
    #    不得过早返回 empty，必须继续核对同快照的完整 tables
    partial_empty_with_complete_tables = {
        "protocol": case_material.PROTOCOL,
        "identity": list(identity),
        "binding": "synthetic-cdm-binding",
        "schema": "cdm",
        "read_contract": {"discharge_prescription_retained": True},
        "columns": full_columns,
        "optional_views": {
            "discharge_prescriptions": {
                "prescriptions": [],
                "items": [
                    {
                        "prescription_id": "RX-TBL-1",
                        "prescription_item_id": "T-1",
                        "generic_name": "阿司匹林",
                        "is_deleted": False,
                    }
                ],
                "partial_columns": True,
            }
        },
        "tables": {
            "inpat_prescription": [
                {
                    "prescription_id": "RX-TBL-1",
                    "order_type": "出院带药",
                    "order_status": "完成",
                    "is_deleted": False,
                }
            ],
            "inpat_prescription_item": [
                {
                    "prescription_id": "RX-TBL-1",
                    "prescription_item_id": "T-1",
                    "generic_name": "阿司匹林",
                    "drug_apply_method": "口服",
                    "is_deleted": False,
                }
            ],
        },
    }
    res_fallback = discharge_prescriptions.load_frozen_discharge_prescriptions(
        partial_empty_with_complete_tables, identity
    )
    assert res_fallback["availability_status"] == "available"
    assert res_fallback["total_prescriptions"] == 1
    assert res_fallback["total_items"] == 1
    assert res_fallback["prescriptions"][0]["items"][0]["drug_name"] == "阿司匹林"

    # 4. 仅有 partial_columns 空表头且同快照无其他完整来源 -> 返回 validity_unverifiable，而非 empty
    only_partial_empty = {
        **partial_empty_with_complete_tables,
        "read_contract": {},
        "tables": {},
    }
    res_unverifiable = discharge_prescriptions.load_frozen_discharge_prescriptions(
        only_partial_empty, identity
    )
    assert res_unverifiable["availability_status"] == "validity_unverifiable"
    assert res_unverifiable["message"] == "无法核实处方有效性"
