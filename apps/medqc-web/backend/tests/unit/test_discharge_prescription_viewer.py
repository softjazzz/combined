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


def test_capture_projection_retains_discharge_prescription_columns():
    cols = {
        "institute_id",
        "patient_id",
        "visit_id",
        "prescription_id",
        "prescription_item_id",
        "order_type",
        "order_status",
        "is_deleted",
        "generic_name",
        "brand_name",
        "drug_specification",
        "single_dose",
        "single_dose_unit",
        "drug_apply_method",
        "drug_frequency",
        "prescribed_datetime",
        "prescribed_doctor",
        "dept_name",
    }
    rx_proj = assembly.source_projection_columns("inpat_prescription", cols)
    item_proj = assembly.source_projection_columns("inpat_prescription_item", cols)
    assert {"prescription_id", "order_type", "order_status", "is_deleted", "prescribed_datetime"} <= rx_proj
    assert {
        "prescription_id",
        "prescription_item_id",
        "generic_name",
        "brand_name",
        "drug_specification",
        "single_dose",
        "single_dose_unit",
        "drug_apply_method",
        "drug_frequency",
        "is_deleted",
    } <= item_proj
