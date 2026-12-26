"""现网 medqc_cdm_ro 最小权限与医生工作台 503/403/500 根治红队门禁测试。"""
from __future__ import annotations

from contextlib import contextmanager
import logging
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
import pytest
from sqlalchemy import Column, MetaData, String, Table, create_engine, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.routers import discharge_records as discharge_router
from app.routers import mdt_materials as mdt_router
from app.routers import patient_panorama as panorama_router
from app.services import clinical_case_catalog, clinical_read
from app.services.bundles import assembly, current_view
from app.services.discharge_record_gen import sources as discharge_sources
from app.services.mdt_material import context as mdt_context
from app.services.mdt_material import sources as mdt_sources
from app.services.medical_records import detail_service, export_service
from app.services.ward_round_briefing import sources as ward_sources


class _FakePGOrig(Exception):
    def __init__(self, message: str, *, pgcode: str | None = None, sqlstate: str | None = None):
        super().__init__(message)
        self.pgcode = pgcode
        self.sqlstate = sqlstate


def _pg_error(code: str, msg: str = "permission denied") -> ProgrammingError:
    return ProgrammingError("SELECT 1", {}, _FakePGOrig(msg, pgcode=code))


class _FakeResult:
    def __init__(self, *, one_or_none=None, mappings_all=None, scalar_one=None):
        self._one_or_none = one_or_none
        self._mappings_all = mappings_all if mappings_all is not None else []
        self._scalar_one = scalar_one

    def mappings(self):
        return self

    def one_or_none(self):
        return self._one_or_none

    def all(self):
        return list(self._mappings_all)

    def scalar_one(self):
        return self._scalar_one


class _FakePGConn:
    """模拟 PostgreSQL 连接的 pg_class / pg_attribute / has_*_privilege 查询。"""

    def __init__(self, table_specs: dict[tuple[str, str], dict[str, Any]] | None = None, *, raise_on_query: Exception | None = None):
        self.dialect = SimpleNamespace(name="postgresql")
        self._table_specs = table_specs or {}
        self._raise_on_query = raise_on_query
        self.savepoints_entered = 0
        self.savepoints_rolled_back = 0

    @contextmanager
    def begin_nested(self):
        self.savepoints_entered += 1
        try:
            yield self
        except Exception:
            self.savepoints_rolled_back += 1
            raise

    def execute(self, stmt, params=None):
        if self._raise_on_query is not None:
            raise self._raise_on_query
        sql = str(stmt)
        params = params or {}
        if "FROM pg_class c" in sql:
            key = (params["schema"], params["table"])
            spec = self._table_specs.get(key)
            if spec is None:
                return _FakeResult(one_or_none=None)
            return _FakeResult(one_or_none={"oid": spec["oid"], "readable": spec.get("table_readable", False)})
        if "FROM pg_attribute a" in sql:
            oid = params["oid"]
            for spec in self._table_specs.values():
                if spec["oid"] == oid:
                    attrs = [
                        {"attname": col, "readable": col in spec.get("readable_columns", set())}
                        for col in spec.get("all_columns", ())
                    ]
                    return _FakeResult(mappings_all=attrs)
            return _FakeResult(mappings_all=[])
        if "has_column_privilege" in sql:
            oid = params["oid"]
            col = params["column"]
            for spec in self._table_specs.values():
                if spec["oid"] == oid:
                    return _FakeResult(scalar_one=col in spec.get("readable_columns", set()))
            return _FakeResult(scalar_one=False)
        raise AssertionError(f"Unexpected SQL in _FakePGConn: {sql}")


# ---------------------------------------------------------------------------
# 1. clinical_read helpers
# ---------------------------------------------------------------------------

def test_is_pg_privilege_or_missing_error_classification():
    assert clinical_read.is_pg_privilege_or_missing_error(_pg_error("42501")) is True
    assert clinical_read.is_pg_privilege_or_missing_error(_pg_error("42P01")) is True
    sqlstate_only = ProgrammingError("SELECT 1", {}, _FakePGOrig("denied", sqlstate="42501"))
    assert clinical_read.is_pg_privilege_or_missing_error(sqlstate_only) is True
    assert clinical_read.is_pg_privilege_or_missing_error(_pg_error("42601")) is False
    assert clinical_read.is_pg_privilege_or_missing_error(OperationalError("SELECT 1", {}, Exception("down"))) is False
    assert clinical_read.is_pg_privilege_or_missing_error(RuntimeError("boom")) is False
    assert clinical_read.is_pg_privilege_or_missing_error(None) is False


def test_filter_pg_readable_columns_sqlite_and_pg_modes():
    sqlite_conn = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    assert clinical_read.filter_pg_readable_columns(
        sqlite_conn, "cdm", "inpat_registration", ["institute_id", "bed_no", "institute_id"]
    ) == ["institute_id", "bed_no"]

    pg_conn = _FakePGConn(
        {
            ("cdm", "inpat_registration"): {
                "oid": 101,
                "table_readable": False,
                "all_columns": ("institute_id", "patient_id", "visit_id", "name", "contact_name", "bed_no"),
                "readable_columns": {"institute_id", "patient_id", "visit_id", "name"},
            },
            ("cdm", "mr"): {
                "oid": 102,
                "table_readable": True,
                "all_columns": ("institute_id", "patient_id", "visit_id", "name"),
                "readable_columns": {"institute_id", "patient_id", "visit_id", "name"},
            },
            ("cdm", "daily_death_record"): {
                "oid": 103,
                "table_readable": False,
                "all_columns": ("institute_id", "patient_id", "visit_id"),
                "readable_columns": set(),
            },
        }
    )

    assert clinical_read.filter_pg_readable_columns(
        pg_conn,
        "cdm",
        "inpat_registration",
        ["institute_id", "patient_id", "visit_id", "name", "contact_name", "bed_no", "nonexistent_col"],
    ) == ["institute_id", "patient_id", "visit_id", "name"]
    assert clinical_read.filter_pg_readable_columns(
        pg_conn, "cdm", "mr", ["institute_id", "name", "nonexistent_col"]
    ) == ["institute_id", "name"]
    assert clinical_read.filter_pg_readable_columns(
        pg_conn, "cdm", "daily_death_record", ["institute_id", "patient_id", "visit_id"]
    ) == []
    assert clinical_read.filter_pg_readable_columns(
        pg_conn, "cdm", "missing_table", ["institute_id"]
    ) == []
    assert pg_conn.savepoints_entered == 4

    pg_err_conn = _FakePGConn(raise_on_query=_pg_error("42501"))
    assert clinical_read.filter_pg_readable_columns(pg_err_conn, "cdm", "mr", ["institute_id"]) == []
    assert pg_err_conn.savepoints_rolled_back == 1


# ---------------------------------------------------------------------------
# 2. current_view._assemble_current_documents (P0-1)
# ---------------------------------------------------------------------------

def test_current_view_pops_all_optional_frontpage_42501_errors(monkeypatch):
    identity = {"institute_id": "H1", "patient_id": "P1", "visit_id": "V1"}
    snapshot = assembly._MaterialSnapshot(
        key=("cdm", "H1", "P1", "V1"),
        rows_by_table={
            "admission_record": [
                {
                    **identity,
                    "document_id": "ADM-1",
                    "record_content": "主诉：咳嗽3天。",
                    "admission_datetime": "2026-01-01 09:00:00",
                }
            ]
        },
        errors_by_table={
            "mr": _pg_error("42501", "permission denied for table mr"),
            "mr_surgery": _pg_error("42501", "permission denied for table mr_surgery"),
            "mr_cost": _pg_error("42501", "permission denied for table mr_cost"),
            "mr_diagnosis": _pg_error("42P01", "relation mr_diagnosis does not exist"),
            "mr_bloodtrans": _pg_error("42501", "permission denied for table mr_bloodtrans"),
        },
    )
    monkeypatch.setattr(current_view, "material_source_schema", lambda **kw: "cdm")
    monkeypatch.setattr(assembly.clinical_connection, "configured", lambda: True)
    monkeypatch.setattr(assembly, "_build_material_snapshot", lambda **kw: snapshot)
    monkeypatch.setattr(
        assembly,
        "assemble_domain_bundle",
        lambda **kw: {"execution_domain": kw["execution_domain"], "documents": []},
    )
    monkeypatch.setattr(
        current_view.emr_view,
        "build_documents_from_domain_bundles",
        lambda bundles, **kw: [{"doc_type": "admission_record", "content": "主诉：咳嗽3天。"}],
    )
    monkeypatch.setattr(current_view.emr_view, "build_documents_tree", lambda docs: [])
    monkeypatch.setattr(current_view.emr_view, "_build_domain_projection_summary", lambda bundles: {})
    monkeypatch.setattr(current_view, "material_review_documents", lambda **kw: [])
    monkeypatch.setattr(current_view, "material_original_document_ids", lambda **kw: set())
    monkeypatch.setattr(current_view, "material_pg_preference_reviews", lambda **kw: {})

    result = current_view._assemble_current_documents(**identity)
    assert result["visit_id"] == "V1"
    assert len(result["documents"]) == 1
    assert snapshot.errors_by_table == {}

    # 非首页核心表（如 admission_record）报 42501 必须继续 fail-closed 抛异常
    core_err_snapshot = assembly._MaterialSnapshot(
        key=("cdm", "H1", "P1", "V1"),
        rows_by_table={},
        errors_by_table={"admission_record": _pg_error("42501")},
    )
    monkeypatch.setattr(assembly, "_build_material_snapshot", lambda **kw: core_err_snapshot)
    with pytest.raises(RuntimeError, match="current_document_source_read_failed"):
        current_view._assemble_current_documents(**identity)


# ---------------------------------------------------------------------------
# 3. discharge_record_gen.sources + routers/discharge_records (P0-2 / P1-4)
# ---------------------------------------------------------------------------

def _build_discharge_sqlite_engine():
    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE inpat_registration ("
            "institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, sex TEXT, age TEXT, "
            "admission_datetime TEXT, discharge_datetime TEXT, admission_dept_name TEXT, "
            "contact_name TEXT, currentaddress TEXT, death_time TEXT, is_deleted TEXT, documentstatus TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE mr ("
            "institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, sex TEXT, age TEXT, "
            "admission_datetime TEXT, discharge_datetime TEXT, admission_dept_name TEXT, discharge_dept_name TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE diagnosis ("
            "institute_id TEXT, patient_id TEXT, visit_id TEXT, diagnosis_name TEXT, diagnosis_type TEXT, "
            "diagnosis_no TEXT, diagnosis_main TEXT, diagnosis_id TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE admission_record ("
            "institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, sex TEXT, age TEXT, "
            "admission_datetime TEXT, dept_name TEXT, record_content TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE discharge_record ("
            "institute_id TEXT, patient_id TEXT, visit_id TEXT, discharge_datetime TEXT, dept_name TEXT)"
        ))
        for tbl in (
            "mr_surgery",
            "mr_diagnosis",
            "admission_record_diagnosis",
            "first_course_record_diagnosis",
            "daily_death_record",
            "daily_admission_record",
            "death_record",
        ):
            conn.execute(text(
                f"CREATE TABLE {tbl} (institute_id TEXT, patient_id TEXT, visit_id TEXT, diagnosis_name TEXT, surgery_name TEXT)"
            ))
    return eng


def test_discharge_load_material_reads_mr_and_survives_excluded_42501(monkeypatch):
    """现网核心事实：inpat_registration 为 0 行而 cdm.mr 可读时必须读取 mr，且 daily_death_record 等 42501 降级不报错。"""
    eng = _build_discharge_sqlite_engine()
    identity = {"institute_id": "H1", "patient_id": "P1", "visit_id": "V1"}
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO mr (institute_id, patient_id, visit_id, name, sex, age, admission_datetime, discharge_datetime, admission_dept_name, discharge_dept_name) "
                "VALUES ('H1', 'P1', 'V1', '测试甲', '男', '52', '2026-01-01 08:00:00', '2026-01-08 10:00:00', '心内科', '心内科')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO diagnosis (institute_id, patient_id, visit_id, diagnosis_name, diagnosis_type, diagnosis_no, diagnosis_main, diagnosis_id) "
                "VALUES ('H1', 'P1', 'V1', '高血压', '出院主要诊断', '1', '是', 'D1')"
            )
        )

    denied_tables = {
        "daily_death_record",
        "daily_admission_record",
        "death_record",
        "mr_surgery",
        "admission_record_diagnosis",
        "first_course_record_diagnosis",
    }
    selected_cols_by_table: dict[str, list[str]] = {}

    class _GuardedConn:
        def __init__(self, inner):
            self._inner = inner
            self.dialect = inner.dialect

        def begin_nested(self):
            return self._inner.begin_nested()

        def execute(self, stmt, *args, **kwargs):
            sql = str(stmt)
            for tbl in denied_tables:
                if f"FROM {tbl}" in sql or f'FROM "{tbl}"' in sql:
                    raise _pg_error("42501", f"permission denied for table {tbl}")
            return self._inner.execute(stmt, *args, **kwargs)

    @contextmanager
    def _fake_source_conn(_engine):
        with eng.connect() as conn:
            yield _GuardedConn(conn)

    def _fake_filter(conn, schema, table_name, columns):
        cols = list(columns)
        if table_name == "inpat_registration":
            cols = [c for c in cols if c not in {"contact_name", "currentaddress", "death_time", "is_deleted", "documentstatus"}]
        selected_cols_by_table[table_name] = cols
        return cols

    monkeypatch.setattr(discharge_sources.assembly.clinical_connection, "configured", lambda: False)
    monkeypatch.setattr(discharge_sources.assembly, "default_source_schema", lambda: None)
    monkeypatch.setattr(discharge_sources.assembly, "resolve_source_engine", lambda _schema: eng)
    monkeypatch.setattr(
        discharge_sources.assembly,
        "_get_table_columns",
        lambda _schema, name: tuple(
            row[1] for row in eng.connect().execute(text(f"PRAGMA table_info({name})")).all()
        ),
    )
    monkeypatch.setattr(discharge_sources.case_material_snapshot, "source_connection", _fake_source_conn)
    monkeypatch.setattr(discharge_sources.case_material_snapshot, "source_binding", lambda _k: "bind-1")
    monkeypatch.setattr(discharge_sources, "filter_pg_readable_columns", _fake_filter)
    monkeypatch.setattr(
        discharge_sources,
        "load_current_documents",
        lambda **kw: {"documents": [{"doc_type": "admission_record", "content": "入院记录"}], "current_record": {"admission_time": "2026-01-01 08:00:00"}},
    )
    monkeypatch.setattr(
        discharge_sources,
        "load_current_discharge_prescriptions",
        lambda **kw: {"availability_status": "empty"},
    )

    mat = discharge_sources.load_material(identity)
    assert mat.frontpage["name"] == "测试甲"
    assert mat.frontpage["admission_dept_name"] == "心内科"
    assert len(mat.diagnoses) == 1
    assert "contact_name" not in selected_cols_by_table["inpat_registration"]
    assert "currentaddress" not in selected_cols_by_table["inpat_registration"]
    assert "death_time" not in selected_cols_by_table["inpat_registration"]
    assert "is_deleted" not in selected_cols_by_table["inpat_registration"]
    assert "documentstatus" not in selected_cols_by_table["inpat_registration"]


def test_discharge_load_material_404_rescue_and_true_empty_404(monkeypatch):
    """inpat_registration 与 mr 均 0 行时：有 admission_record/当前文书则合成最小 registration 避免 404；全空仍返回 404。"""
    eng = _build_discharge_sqlite_engine()
    identity = {"institute_id": "H1", "patient_id": "P2", "visit_id": "V2"}
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO admission_record (institute_id, patient_id, visit_id, name, sex, age, admission_datetime, dept_name, record_content) "
                "VALUES ('H1', 'P2', 'V2', '测试乙', '女', '44', '2026-02-01 10:00:00', '呼吸科', '主诉：发热2天。')"
            )
        )

    @contextmanager
    def _fake_source_conn(_engine):
        with eng.connect() as conn:
            yield conn

    monkeypatch.setattr(discharge_sources.assembly.clinical_connection, "configured", lambda: False)
    monkeypatch.setattr(discharge_sources.assembly, "default_source_schema", lambda: None)
    monkeypatch.setattr(discharge_sources.assembly, "resolve_source_engine", lambda _schema: eng)
    monkeypatch.setattr(
        discharge_sources.assembly,
        "_get_table_columns",
        lambda _schema, name: tuple(
            row[1] for row in eng.connect().execute(text(f"PRAGMA table_info({name})")).all()
        ),
    )
    monkeypatch.setattr(discharge_sources.case_material_snapshot, "source_connection", _fake_source_conn)
    monkeypatch.setattr(discharge_sources.case_material_snapshot, "source_binding", lambda _k: "bind-2")
    monkeypatch.setattr(
        discharge_sources,
        "load_current_documents",
        lambda **kw: {
            "documents": (
                [{"doc_type": "admission_record", "content": "主诉：发热2天。"}]
                if kw["visit_id"] == "V2"
                else []
            ),
            "current_record": {"admission_time": "2026-02-01 10:00:00" if kw["visit_id"] == "V2" else ""},
        },
    )
    monkeypatch.setattr(
        discharge_sources,
        "load_current_discharge_prescriptions",
        lambda **kw: {"availability_status": "empty"},
    )

    mat = discharge_sources.load_material(identity)
    assert mat.frontpage == {}
    assert mat.registration["admission_datetime"] == "2026-02-01 10:00:00"
    assert mat.registration["admission_dept_name"] == "呼吸科"
    assert mat.registration["name"] == "测试乙"

    # 真正全空病例仍返回 404
    with pytest.raises(HTTPException) as exc_info:
        discharge_sources.load_material({"institute_id": "H1", "patient_id": "P_NONE", "visit_id": "V_NONE"})
    assert exc_info.value.status_code == 404


def test_discharge_router_logs_sanitized_error_type(monkeypatch, caplog):
    payload = discharge_router.PrepareRequest(institute_id="H1", patient_id="P1", visit_id="V1")
    monkeypatch.setattr(
        discharge_router,
        "_resolve_authorized_tri_key",
        lambda *a, **kw: ("H1", "P1", "V1", {"admin"}),
    )
    monkeypatch.setattr(discharge_router, "get_case_access_scope", lambda _req: None)
    monkeypatch.setattr(
        discharge_router,
        "load_material",
        lambda _ident: (_ for _ in ()).throw(RuntimeError("SENSITIVE_PII_SHOULD_NOT_LOG")),
    )
    with caplog.at_level(logging.WARNING, logger=discharge_router.logger.name):
        with pytest.raises(HTTPException) as exc_info:
            discharge_router._read(SimpleNamespace(), {"id": "u1"}, payload)
    assert exc_info.value.status_code == 503
    assert "discharge_record_material_read_failed error_type=RuntimeError" in caplog.text
    assert "SENSITIVE_PII_SHOULD_NOT_LOG" not in caplog.text


# ---------------------------------------------------------------------------
# 4. mdt_material.sources / context / router (P0-3 / P1-4)
# ---------------------------------------------------------------------------

def test_mdt_sources_optional_42501_degrades_and_filters_identifiers(monkeypatch):
    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE inpat_registration ("
            "institute_id TEXT, patient_id TEXT, visit_id TEXT, admission_datetime TEXT, "
            "admission_dept_name TEXT, name TEXT, telephone TEXT, address TEXT, "
            "contact_name TEXT, contact_telephone TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO inpat_registration VALUES "
            "('H1', 'P1', 'V1', '2026-01-01 08:00:00', '肿瘤科', '患者甲', '13800000000', '保密住址', '家属', '13900000000')"
        ))
        conn.execute(text(
            "CREATE TABLE mr_diagnosis (institute_id TEXT, patient_id TEXT, visit_id TEXT, diagnosis_name TEXT)"
        ))

    executed_sqls: list[str] = []

    class _GuardedConn:
        def __init__(self, inner):
            self._inner = inner
            self.dialect = inner.dialect
            self.engine = eng

        def begin_nested(self):
            return self._inner.begin_nested()

        def execute(self, stmt, params=None):
            sql = str(stmt)
            executed_sqls.append(sql)
            if "FROM mr_diagnosis" in sql or 'FROM "mr_diagnosis"' in sql:
                raise _pg_error("42501", "permission denied for table mr_diagnosis")
            return self._inner.execute(stmt, params or {})

    @contextmanager
    def _fake_connection(_schema):
        with eng.connect() as conn:
            yield _GuardedConn(conn)

    def _fake_filter(_conn, _schema, table_name, columns):
        if table_name == "inpat_registration":
            return [c for c in columns if c not in {"telephone", "address", "contact_name", "contact_telephone"}]
        return list(columns)

    orig_inspect = mdt_sources.inspect
    monkeypatch.setattr(mdt_sources, "_connection", _fake_connection)
    monkeypatch.setattr(mdt_sources, "inspect", lambda _conn: orig_inspect(eng))
    monkeypatch.setattr(mdt_sources, "filter_pg_readable_columns", _fake_filter)
    monkeypatch.setattr(mdt_sources, "material_source_schema", lambda **kw: None)
    monkeypatch.setattr(mdt_sources.assembly, "default_source_schema", lambda: None)
    monkeypatch.setattr(mdt_sources.material, "context", lambda: None)
    monkeypatch.setattr(mdt_sources.material, "source_binding", lambda _ident: "b1")

    _, tables = mdt_sources._read(
        ("H1", "P1", "V1"),
        ("inpat_registration",),
        for_model=True,
        optional=("mr_diagnosis",),
    )
    assert len(tables["inpat_registration"]) == 1
    assert tables["mr_diagnosis"] == []
    reg_sql = next(sql for sql in executed_sqls if "inpat_registration" in sql)
    for forbidden in ("telephone", "address", "contact_name", "contact_telephone"):
        assert forbidden not in reg_sql


def test_mdt_context_and_router_log_sanitized_error_type(monkeypatch, caplog):
    monkeypatch.setattr(mdt_context, "source_binding", lambda _k: (_ for _ in ()).throw(ValueError("PII_SECRET")))
    with caplog.at_level(logging.WARNING, logger=mdt_context.logger.name):
        with pytest.raises(HTTPException) as exc_info:
            mdt_context.read_case(
                case={"institute_id": "H1", "patient_id": "P1", "visit_id": "V1"},
                user={"id": "u1"},
                roles={"doctor"},
                source_id="src1",
            )
    assert exc_info.value.status_code == 503
    assert "mdt_read_case_failed error_type=ValueError" in caplog.text
    assert "PII_SECRET" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=mdt_router.logger.name):
        with pytest.raises(HTTPException) as exc_info2:
            with mdt_router._safe_errors():
                raise KeyError("SQL_PARAM_SECRET")
    assert exc_info2.value.status_code == 503
    assert "mdt_route_failed error_type=KeyError" in caplog.text
    assert "SQL_PARAM_SECRET" not in caplog.text


# ---------------------------------------------------------------------------
# 5. routers/patient_panorama.py (P0-6 / P1-1 / P1-4)
# ---------------------------------------------------------------------------

def test_patient_panorama_mr_42501_fallback_and_no_select_star(monkeypatch):
    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE inpat_registration ("
            "institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, sex TEXT, age TEXT, "
            "admission_datetime TEXT, discharge_datetime TEXT, admission_dept_name TEXT, "
            "contact_name TEXT, currentaddress TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO inpat_registration VALUES "
            "('H1', 'P1', 'V1', '患者丙', '男', '60', '2026-01-01', '2026-01-05', '普外科', '私密联系人', '私密住址')"
        ))

    monkeypatch.setattr(panorama_router, "_active_clinical_engine", lambda: eng)
    monkeypatch.setattr(panorama_router, "clinical_read_schema", lambda: None)
    monkeypatch.setattr(panorama_router, "clinical_table_sql", lambda name: name)
    monkeypatch.setattr(
        panorama_router,
        "inspect_institute_scope",
        lambda _u: SimpleNamespace(kind="global", institute_id=None),
    )

    class _DeniedMrQuery:
        def filter(self, *a, **kw):
            return self

        def distinct(self):
            return self

        def limit(self, _n):
            return self

        def all(self):
            raise _pg_error("42501", "permission denied for table mr")

    monkeypatch.setattr(panorama_router, "clinical_query", lambda *a, **kw: _DeniedMrQuery())

    req = SimpleNamespace(state=SimpleNamespace())
    iid, pid, vid, roles = panorama_router._resolve_authorized_tri_key(
        req,
        {"id": "admin1", "role": "admin"},
        visit_id="V1",
    )
    assert (iid, pid, vid) == ("H1", "P1", "V1")
    assert "admin" in roles

    # 验证 _load_case_documents_and_registration 不发 SELECT * 且正确加载安全列
    from app.routers import emr_render
    from app.services.bundles import current_view as cv_mod

    monkeypatch.setattr(emr_render, "_load_documents_from_bundle", lambda **kw: {"documents": []})
    monkeypatch.setattr(cv_mod, "load_current_documents", lambda **kw: {"documents": [{"doc_type": "admission_record"}]})

    seen_sql: list[str] = []
    orig_execute = Session.execute

    def _spy_execute(self, stmt, *args, **kwargs):
        seen_sql.append(str(stmt))
        return orig_execute(self, stmt, *args, **kwargs)

    monkeypatch.setattr(Session, "execute", _spy_execute)
    docs, reg = panorama_router._load_case_documents_and_registration(
        institute_id="H1", patient_id="P1", visit_id="V1"
    )
    assert len(docs) == 1
    assert reg["name"] == "患者丙"
    assert reg["admission_dept_name"] == "普外科"
    assert "contact_name" not in reg
    assert "currentaddress" not in reg
    reg_sqls = [sql for sql in seen_sql if "FROM inpat_registration" in sql]
    assert reg_sqls and all("SELECT *" not in sql for sql in reg_sqls)


# ---------------------------------------------------------------------------
# 6. ward_round_briefing.sources (P2-1)
# ---------------------------------------------------------------------------

def test_ward_round_briefing_skips_mr_and_nursing_42501_without_noisy_gaps(monkeypatch):
    snapshot = assembly._MaterialSnapshot(
        key=("cdm", "H1", "P1", "V1"),
        rows_by_table={
            "admission_record": [
                {"institute_id": "H1", "patient_id": "P1", "visit_id": "V1", "document_id": "A1"}
            ]
        },
        errors_by_table={
            "mr": _pg_error("42501", "permission denied for table mr"),
            "nursing_record": _pg_error("42501", "permission denied for table nursing_record"),
        },
    )
    monkeypatch.setattr(ward_sources, "material_source_schema", lambda **kw: "cdm")
    monkeypatch.setattr(ward_sources.assembly.clinical_connection, "configured", lambda: True)
    monkeypatch.setattr(ward_sources.assembly, "_build_material_snapshot", lambda **kw: snapshot)

    rows, gaps = ward_sources.load_rows(("H1", "P1", "V1"))
    assert rows["mr"] == []
    assert rows["nursing_record"] == []
    assert "病案首页读取受限" not in gaps
    assert "护理记录读取受限" not in gaps

    # 核心主表报错仍必须写入 gaps
    snapshot.errors_by_table["admission_record"] = _pg_error("42501")
    _, gaps_with_core_err = ward_sources.load_rows(("H1", "P1", "V1"))
    assert "入院记录读取受限" in gaps_with_core_err


# ---------------------------------------------------------------------------
# 7. clinical_case_catalog.py (P1-5)
# ---------------------------------------------------------------------------

def test_clinical_case_catalog_filters_ungranted_inpat_registration_columns(monkeypatch):
    meta = MetaData()
    reg_tbl = Table(
        "inpat_registration",
        meta,
        Column("institute_id", String),
        Column("patient_id", String),
        Column("visit_id", String),
        Column("name", String),
        Column("sex", String),
        Column("age", String),
        Column("bed_no", String),
        Column("insurance_type_name", String),
        Column("admission_datetime", String),
        Column("discharge_datetime", String),
        Column("admission_dept_name", String),
        schema="cdm",
    )
    adm_tbl = Table(
        "admission_record",
        meta,
        Column("institute_id", String),
        Column("patient_id", String),
        Column("visit_id", String),
        Column("admission_datetime", String),
        Column("dept_name", String),
        schema="cdm",
    )
    dis_tbl = Table(
        "discharge_record",
        meta,
        Column("institute_id", String),
        Column("patient_id", String),
        Column("visit_id", String),
        Column("discharge_datetime", String),
        Column("dept_name", String),
        schema="cdm",
    )
    tables_map = {"inpat_registration": reg_tbl, "admission_record": adm_tbl, "discharge_record": dis_tbl}

    class _FakePGEngine:
        dialect = postgresql.dialect()

        @contextmanager
        def connect(self):
            yield SimpleNamespace(dialect=self.dialect)

    monkeypatch.setattr(clinical_case_catalog, "cached_engine_has_table", lambda _e, name, schema="cdm": name in tables_map)
    monkeypatch.setattr(clinical_case_catalog, "get_cached_cdm_table", lambda _e, name, schema="cdm": tables_map[name])
    monkeypatch.setattr(
        clinical_case_catalog,
        "filter_pg_readable_columns",
        lambda _conn, _schema, table_name, cols: [
            c for c in cols if c not in {"bed_no", "insurance_type_name"}
        ]
        if table_name == "inpat_registration"
        else list(cols),
    )

    subq = clinical_case_catalog._compile_catalog_subquery(_FakePGEngine(), include_frontpage=False)
    compiled_sql = str(subq.compile(dialect=postgresql.dialect()))
    assert "bed_no" not in compiled_sql
    assert "insurance_type_name" not in compiled_sql


# ---------------------------------------------------------------------------
# 8. medical_records export_service & detail_service get_frontpage_sheet (P1-6)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("service_mod", [export_service, detail_service])
def test_frontpage_sheet_degrades_gracefully_on_42501(monkeypatch, service_mod):
    class _FakeQuery:
        def __init__(self, model):
            self._model = model

        def filter_by(self, **kw):
            return self

        def filter(self, *a, **kw):
            return self

        def order_by(self, *a, **kw):
            return self

        def distinct(self):
            return self

        def limit(self, _n):
            return self

        def first(self):
            if self._model.__tablename__ in {"mr", "mr_cost"}:
                raise _pg_error("42501", f"permission denied for table {self._model.__tablename__}")
            return None

        def all(self):
            if self._model.__tablename__ in {"mr", "mr_surgery"}:
                raise _pg_error("42501", f"permission denied for table {self._model.__tablename__}")
            return []

    class _FakeSession:
        def __init__(self):
            self.rollbacks = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def rollback(self):
            self.rollbacks += 1

        def execute(self, stmt, params=None):
            raise _pg_error("42501", f"permission denied in {stmt}")

    fake_session = _FakeSession()
    from app.database import clinical_connection

    monkeypatch.setattr(clinical_connection, "configured", lambda: False)
    monkeypatch.setattr(service_mod, "clinical_query", lambda _sess, model: _FakeQuery(model))

    sheet = service_mod.get_frontpage_sheet(
        "P1",
        "V1",
        session_factory=lambda: fake_session,
        institute_id="H1",
    )
    assert sheet["basic"] == {}
    assert sheet["surgeries"] == []
    assert sheet["cost"] == {}
    assert fake_session.rollbacks >= 3
