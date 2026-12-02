"""病历池通用服务端排序（出院/入院日期正倒序与 NULLS LAST）双源单测。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.security import get_current_user
from app.database import clinical_connection
from app.database.connection import Base
from app.database.models.cdm import (
    AdmissionRecord,
    DischargeRecord,
    InpatRegistration,
    MedicalRecordFrontpage,
)
from app.routers import medical_records_query
from app.services import clinical_case_catalog
from app.services.frontpage_settings import FrontpageExtractionSettings
from app.services.medical_records import query_service as query_service_module
from app.services.clinical_case_catalog import PipelineError


class _DummyQueueService:
    def get_state_map(self, **_kwargs):
        return {}

    def backfill_frontpage_generate(self, **_kwargs):
        return None


def _build_cdm_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
    for model in (InpatRegistration, AdmissionRecord, DischargeRecord):
        model.__table__.to_metadata(MetaData(), schema="cdm").create(engine)
    return engine


def _seed_cdm_records(engine) -> None:
    with Session(engine.execution_options(schema_translate_map={None: "cdm"})) as session:
        session.add_all(
            [
                InpatRegistration(
                    institute_id="H1",
                    patient_id="P1",
                    visit_id="V-OLD-DISCH",
                    name="早出院",
                    admission_dept_name="骨科",
                    admission_datetime=datetime(2026, 10, 5, 8, 0),
                    discharge_datetime=datetime(2026, 10, 10, 10, 0),
                    last_modified_datetime=datetime(2026, 10, 20, 9, 0),
                ),
                InpatRegistration(
                    institute_id="H1",
                    patient_id="P2",
                    visit_id="V-NEW-DISCH",
                    name="新出院",
                    admission_dept_name="骨科",
                    admission_datetime=datetime(2026, 10, 12, 8, 0),
                    discharge_datetime=datetime(2026, 10, 18, 16, 0),
                    last_modified_datetime=datetime(2026, 10, 18, 17, 0),
                ),
                InpatRegistration(
                    institute_id="H1",
                    patient_id="P3",
                    visit_id="V-NO-DISCH-NEW-ADM",
                    name="未出院新入院",
                    admission_dept_name="骨科",
                    admission_datetime=datetime(2026, 10, 19, 9, 0),
                    discharge_datetime=None,
                    last_modified_datetime=datetime(2026, 10, 25, 12, 0),
                ),
                InpatRegistration(
                    institute_id="H1",
                    patient_id="P4",
                    visit_id="V-NO-DISCH-OLD-ADM",
                    name="未出院早入院",
                    admission_dept_name="骨科",
                    admission_datetime=datetime(2026, 10, 1, 9, 0),
                    discharge_datetime=None,
                    last_modified_datetime=datetime(2026, 10, 15, 12, 0),
                ),
            ]
        )
        session.commit()


def test_cdm_workstation_sorting_discharge_admission_and_nulls_last(monkeypatch):
    engine = _build_cdm_engine()
    try:
        _seed_cdm_records(engine)
        monkeypatch.setattr(clinical_connection, "configured", lambda: True)
        monkeypatch.setattr(clinical_connection, "get_engine", lambda: engine)
        clinical_case_catalog.catalog.cache_clear()

        def run(**kwargs):
            return clinical_case_catalog.workstation(
                qc_summary_mode="deferred",
                qc_projection_loader=lambda _refs: {},
                **kwargs,
            )

        # 默认排序：最近更新优先
        default_res = run()
        assert [r["id"] for r in default_res["records"]] == [
            "V-NO-DISCH-NEW-ADM",
            "V-OLD-DISCH",
            "V-NEW-DISCH",
            "V-NO-DISCH-OLD-ADM",
        ]

        # 出院日期倒序：已出院最新在前，未出院 NULLS LAST 且按入院日期倒序
        disch_desc = run(sort_by="discharge", sort_order="desc")
        assert [r["id"] for r in disch_desc["records"]] == [
            "V-NEW-DISCH",
            "V-OLD-DISCH",
            "V-NO-DISCH-NEW-ADM",
            "V-NO-DISCH-OLD-ADM",
        ]

        # 跨页稳定性：page_size=2 分两页拼起来与全量一致
        p1 = run(sort_by="discharge", sort_order="desc", page=1, page_size=2)
        p2 = run(sort_by="discharge", sort_order="desc", page=2, page_size=2)
        assert [r["id"] for r in p1["records"]] + [r["id"] for r in p2["records"]] == [
            "V-NEW-DISCH",
            "V-OLD-DISCH",
            "V-NO-DISCH-NEW-ADM",
            "V-NO-DISCH-OLD-ADM",
        ]

        # 出院日期正序：最早出院在前，未出院依然 NULLS LAST（且按入院日期正序）
        disch_asc = run(sort_by="discharge", sort_order="asc")
        assert [r["id"] for r in disch_asc["records"]] == [
            "V-OLD-DISCH",
            "V-NEW-DISCH",
            "V-NO-DISCH-OLD-ADM",
            "V-NO-DISCH-NEW-ADM",
        ]

        # 入院日期倒序 / 正序
        adm_desc = run(sort_by="admission", sort_order="desc")
        assert [r["id"] for r in adm_desc["records"]] == [
            "V-NO-DISCH-NEW-ADM",
            "V-NEW-DISCH",
            "V-OLD-DISCH",
            "V-NO-DISCH-OLD-ADM",
        ]
        adm_asc = run(sort_by="admission", sort_order="asc")
        assert [r["id"] for r in adm_asc["records"]] == [
            "V-NO-DISCH-OLD-ADM",
            "V-OLD-DISCH",
            "V-NEW-DISCH",
            "V-NO-DISCH-NEW-ADM",
        ]

        # 向后兼容旧参数 inpatient_sort
        compat_longest = run(inpatient_sort="longest")
        assert [r["id"] for r in compat_longest["records"]] == [
            "V-NO-DISCH-OLD-ADM",
            "V-OLD-DISCH",
            "V-NEW-DISCH",
            "V-NO-DISCH-NEW-ADM",
        ]

        # 按出院日期范围精准筛选 + 出院日期倒排
        disch_filtered = run(
            date_field="discharge",
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 15),
            sort_by="discharge",
            sort_order="desc",
        )
        assert [r["id"] for r in disch_filtered["records"]] == ["V-OLD-DISCH"]

        # 非法排序字段/方向返回 422
        with pytest.raises(PipelineError) as exc_info:
            run(sort_by="invalid_field")
        assert exc_info.value.status == 422

        with pytest.raises(PipelineError) as exc_info2:
            run(sort_by="discharge", sort_order="sideways")
        assert exc_info2.value.status == 422
    finally:
        clinical_case_catalog.catalog.cache_clear()
        engine.dispose()


def test_legacy_pg_workstation_sorting_and_python_sort_parity(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    translated_engine = engine.execution_options(
        schema_translate_map={"cdm": None, "qc": None, "sys": None}
    )
    Base.metadata.create_all(translated_engine)
    monkeypatch.setattr(clinical_connection, "configured", lambda: False)
    monkeypatch.setattr(
        query_service_module,
        "_load_latest_luxian_0609_qc_summaries",
        lambda refs, **_kwargs: {
            (str(ref["institute_id"]), str(ref["patient_id"]), str(ref["visit_id"])): {
                "status": "not_run"
            }
            for ref in refs
        },
    )

    with Session(translated_engine) as session:
        session.add_all(
            [
                MedicalRecordFrontpage(
                    institute_id="H1",
                    patient_id="P1",
                    visit_id="V-OLD-DISCH",
                    name="早出院",
                    admission_dept_name="心内科",
                    admission_datetime=datetime(2026, 10, 5, 8, 0),
                    discharge_datetime=datetime(2026, 10, 10, 10, 0),
                    update_time=datetime(2026, 10, 20, 9, 0),
                ),
                MedicalRecordFrontpage(
                    institute_id="H1",
                    patient_id="P2",
                    visit_id="V-NEW-DISCH",
                    name="新出院",
                    admission_dept_name="心内科",
                    admission_datetime=datetime(2026, 10, 12, 8, 0),
                    discharge_datetime=datetime(2026, 10, 18, 16, 0),
                    update_time=datetime(2026, 10, 18, 17, 0),
                ),
                MedicalRecordFrontpage(
                    institute_id="H1",
                    patient_id="P3",
                    visit_id="V-NO-DISCH",
                    name="未出院",
                    admission_dept_name="心内科",
                    admission_datetime=datetime(2026, 10, 19, 9, 0),
                    discharge_datetime=None,
                    update_time=datetime(2026, 10, 25, 12, 0),
                ),
            ]
        )
        session.commit()

    def session_factory():
        return Session(translated_engine)

    def run(**kwargs):
        return query_service_module.get_workstation_data(
            session_factory=session_factory,
            settings_loader=lambda: (FrontpageExtractionSettings(show_demo_records=False), None),
            demo_policy=lambda *_: False,
            qc_summary_mode="deferred",
            **kwargs,
        )

    assert [r["id"] for r in run(sort_by="discharge", sort_order="desc")["records"]] == [
        "V-NEW-DISCH",
        "V-OLD-DISCH",
        "V-NO-DISCH",
    ]
    assert [r["id"] for r in run(sort_by="discharge", sort_order="asc")["records"]] == [
        "V-OLD-DISCH",
        "V-NEW-DISCH",
        "V-NO-DISCH",
    ]
    assert [r["id"] for r in run(sort_by="admission", sort_order="asc")["records"]] == [
        "V-OLD-DISCH",
        "V-NEW-DISCH",
        "V-NO-DISCH",
    ]
    assert [r["id"] for r in run(sort_by="admission", sort_order="desc")["records"]] == [
        "V-NO-DISCH",
        "V-NEW-DISCH",
        "V-OLD-DISCH",
    ]

    # Python 内存排序路径与 SQL 行为完全一致
    py_records = [
        SimpleNamespace(
            visit_id="V-OLD-DISCH",
            admission_datetime=datetime(2026, 10, 5, 8, 0),
            discharge_datetime=datetime(2026, 10, 10, 10, 0),
            update_time=datetime(2026, 10, 20, 9, 0),
        ),
        SimpleNamespace(
            visit_id="V-NEW-DISCH",
            admission_datetime=datetime(2026, 10, 12, 8, 0),
            discharge_datetime=datetime(2026, 10, 18, 16, 0),
            update_time=datetime(2026, 10, 18, 17, 0),
        ),
        SimpleNamespace(
            visit_id="V-NO-DISCH",
            admission_datetime=datetime(2026, 10, 19, 9, 0),
            discharge_datetime=None,
            update_time=datetime(2026, 10, 25, 12, 0),
        ),
    ]
    assert [
        r.visit_id
        for r in query_service_module._workstation_sorted_records(
            py_records, "default", sort_by="discharge", sort_order="desc"
        )
    ] == ["V-NEW-DISCH", "V-OLD-DISCH", "V-NO-DISCH"]
    assert [
        r.visit_id
        for r in query_service_module._workstation_sorted_records(
            py_records, "default", sort_by="discharge", sort_order="asc"
        )
    ] == ["V-OLD-DISCH", "V-NEW-DISCH", "V-NO-DISCH"]

    engine.dispose()


def test_workstation_router_forwards_and_validates_sort_params(monkeypatch):
    captured: list[dict] = []

    def fake_get_workstation_data(**kwargs):
        captured.append(kwargs)
        return {"records": [], "total": 0, "departments": [], "doctors": []}

    monkeypatch.setattr(medical_records_query, "get_workstation_data", fake_get_workstation_data)
    monkeypatch.setattr(
        medical_records_query, "_effective_case_scope", lambda _req, _user: None
    )

    app = FastAPI()
    app.include_router(medical_records_query.router, prefix="/api/medical-records")
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "u1",
        "roles": ["admin"],
        "is_demo_account": False,
    }
    client = TestClient(app)

    ok_resp = client.get(
        "/api/medical-records/workstation",
        params={"sort_by": "discharge", "sort_order": "desc", "date_field": "discharge"},
    )
    assert ok_resp.status_code == 200
    assert captured[-1]["sort_by"] == "discharge"
    assert captured[-1]["sort_order"] == "desc"
    assert captured[-1]["date_field"] == "discharge"

    bad_by = client.get(
        "/api/medical-records/workstation",
        params={"sort_by": "unknown"},
    )
    assert bad_by.status_code == 422

    bad_order = client.get(
        "/api/medical-records/workstation",
        params={"sort_by": "discharge", "sort_order": "random"},
    )
    assert bad_order.status_code == 422
