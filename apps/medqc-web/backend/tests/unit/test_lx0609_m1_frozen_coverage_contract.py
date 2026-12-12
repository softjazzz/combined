"""M1 共同冻结覆盖合同端到端测试（真实 capture -> persist -> load -> 双试点执行链）。

严格使用隔离临时 SQLite `cdm` 库与模型替身（_ForbiddenLlmClient）：
- 覆盖生产默认（无凭据供给 -> 全 unknown / unissued）
- 覆盖 Codex 4 项语义回归（精确时刻水位/跨日 6h 超时窗、禁止行倒推或书写时间代入院、双试点业务时间语义契约、contract_version 严格校验）
- 覆盖 query_error / truncated / table_missing / columns_missing / 规则专用字段缺失不阻断整表覆盖 / ghost dotted key 回归
- 覆盖新快照指纹敏感性、破损新快照拒载、缺失 scope 阻断、历史旧快照零改变回放
- 覆盖 4 组固定输入矩阵（unknown / complete / window date_gap / legacy snapshot）
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, event as sa_event, inspect as sa_inspect, text as sa_text

from app.database import clinical_connection as clinical
from app.services import automatic_material_scope as scope_mod
from app.services import case_material_capture as capture
from app.services import case_material_snapshot as material
from app.services import clinical_source_contract
from app.services import cdm_publication_evidence
from app.services.bundles import assembly, current_view
from app.services.frozen_coverage_contract import (
    COVERAGE_CONTRACT_VERSION,
    TableCoverageCredential,
    controlled_coverage_provider,
    evaluate_source_coverage,
    extract_case_business_window,
    scope_covers_event_window,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    luxian_0609_customer_result_contract_holds,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import QcDirection
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609 import source_evidence_reader as reader
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.qc_workspace.canonical_result_store import (
    envelope_item_from_rule_result,
)
from app.services.sichuan_qc_service import SichuanQCService


CT_RULE = "LX0609-06-01-03"
CV_RULE = "LX0609-06-04-01"
IDENTITY = ("INST-SYNTH-01", "PAT-SYNTH-01", "VIS-SYNTH-01")
SH_TZ = ZoneInfo("Asia/Shanghai")


class _ForbiddenLlmClient:
    async def generate(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("forbidden LLM call in deterministic M1 coverage tests")


class _SqlitePgCompatConnection:
    """兼容 PostgreSQL 事务只读与超时语句的只读 SQLite 连接包装。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __enter__(self) -> "_SqlitePgCompatConnection":
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def execution_options(self, **kwargs: Any) -> "_SqlitePgCompatConnection":
        return self

    def begin(self) -> Any:
        return nullcontext()

    def begin_nested(self) -> Any:
        return nullcontext()

    def exec_driver_sql(self, sql: str) -> None:
        return None

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        return self._inner.execute(statement, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _SqlitePgCompatEngine:
    """保留真实 SQLAlchemy pool，供 clinical.submit_capture 与 case_material_capture 使用。"""

    def __init__(self, real_engine: Any) -> None:
        self._real = real_engine
        self.pool = real_engine.pool
        self.url = real_engine.url

    def connect(self) -> Any:
        raw_conn = self._real.connect()

        class _Ctx:
            def __enter__(self_ctx) -> _SqlitePgCompatConnection:
                return _SqlitePgCompatConnection(raw_conn)

            def __exit__(self_ctx, *args: Any) -> None:
                raw_conn.close()

        return _Ctx()


def _create_cdm_sqlite_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    table_defs: dict[str, tuple[list[str], list[dict[str, Any]]]],
    *,
    columns_missing_tables: set[str] | None = None,
) -> tuple[Any, dict[str, list[str]]]:
    """构建带真实 schema `cdm` 的文件型 SQLite 源库并挂接到 capture 入口。"""
    tmp_path.mkdir(parents=True, exist_ok=True)
    main_db = tmp_path / "main.sqlite"
    cdm_db = tmp_path / "cdm.sqlite"
    real_engine = create_engine(f"sqlite:///{main_db}")

    @sa_event.listens_for(real_engine, "connect")
    def _attach_cdm(dbapi_conn: Any, _rec: Any) -> None:
        dbapi_conn.execute(f"ATTACH DATABASE '{cdm_db}' AS cdm")

    with real_engine.begin() as conn:
        for table_name, (cols, rows) in table_defs.items():
            col_ddl = ", ".join(f"{col} TEXT" for col in cols)
            conn.execute(sa_text(f"CREATE TABLE cdm.{table_name} ({col_ddl})"))
            if rows:
                placeholders = ", ".join(f":{col}" for col in cols)
                for row in rows:
                    payload = {col: row.get(col) for col in cols}
                    conn.execute(
                        sa_text(f"INSERT INTO cdm.{table_name} VALUES ({placeholders})"),
                        payload,
                    )

    schema_map = {table_name: list(cols) for table_name, (cols, _) in table_defs.items()}
    compat_engine = _SqlitePgCompatEngine(real_engine)

    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path / "case_materials"))
    monkeypatch.setattr(capture, "inspect", lambda conn: sa_inspect(getattr(conn, "_inner", conn)))
    monkeypatch.setattr(assembly, "_source_engine", lambda _schema: compat_engine)
    monkeypatch.setattr(assembly, "_default_source_schema", lambda: "cdm")
    monkeypatch.setattr(
        clinical_source_contract,
        "inspect_source",
        lambda _conn, **_kw: {
            "ok": True,
            "read_only": True,
            "account_read_only": True,
            "schema": "cdm",
            "dependencies": [
                {
                    "table": t_name,
                    "required": True,
                    "status": (
                        "columns_missing"
                        if columns_missing_tables and t_name in columns_missing_tables
                        else ("structure_ready" if t_name in schema_map else "table_missing")
                    ),
                    "missing_columns": ["required_col"]
                    if columns_missing_tables and t_name in columns_missing_tables
                    else [],
                }
                for t_name in sorted(set(clinical_source_contract.TABLES) | set(schema_map))
            ],
        },
    )
    monkeypatch.setattr(
        cdm_publication_evidence,
        "read_publication",
        lambda *_a, **_kw: {"status": "metadata_unavailable", "rows": {}},
    )
    monkeypatch.setattr(
        current_view,
        "_assemble_current_documents",
        lambda **_kw: {"documents": [], "documents_tree": []},
    )
    monkeypatch.setattr(
        SichuanQCService,
        "_resolve_primary_diagnosis_context",
        lambda **_kw: None,
    )
    return real_engine, schema_map


def _base_pilot_tables(
    *,
    admission_dt: str = "2026-06-01 08:00:00",
    discharge_dt: str | None = "2026-06-03 10:00:00",
    exam_masters: list[dict[str, Any]] | None = None,
    exam_reports: list[dict[str, Any]] | None = None,
    nondrug_orders: list[dict[str, Any]] | None = None,
    lab_masters: list[dict[str, Any]] | None = None,
    lab_reports: list[dict[str, Any]] | None = None,
    crisis_rows: list[dict[str, Any]] | None = None,
    daily_rows: list[dict[str, Any]] | None = None,
    senior_rows: list[dict[str, Any]] | None = None,
    include_exam_master: bool = True,
    omit_rule_specific_fields: bool = False,
) -> dict[str, tuple[list[str], list[dict[str, Any]]]]:
    """构造双试点隔离 CDM 表定义；支持刻意缺失 sample_datetime / test_id / carried_datetime。"""
    inst, pat, vis = IDENTITY
    reg_row = {
        "institute_id": inst,
        "patient_id": pat,
        "visit_id": vis,
        "admission_datetime": admission_dt,
        "discharge_datetime": discharge_dt,
    }
    tables: dict[str, tuple[list[str], list[dict[str, Any]]]] = {
        "inpat_registration": (
            ["institute_id", "patient_id", "visit_id", "admission_datetime", "discharge_datetime"],
            [reg_row],
        ),
        "admission_record": (
            [
                "institute_id",
                "patient_id",
                "visit_id",
                "document_id",
                "document_title",
                "record_time",
                "admission_datetime",
                "record_content",
            ],
            [
                {
                    "institute_id": inst,
                    "patient_id": pat,
                    "visit_id": vis,
                    "document_id": "ADM-1",
                    "document_title": "入院记录",
                    "record_time": admission_dt,
                    "admission_datetime": admission_dt,
                    "record_content": "主诉：检查入院。",
                }
            ],
        ),
        "inpat_nondrug_order": (
            [
                "institute_id",
                "patient_id",
                "visit_id",
                "order_id",
                "order_name",
                "order_status",
                "prescribed_datetime",
                "order_time",
                "start_time",
            ]
            + ([] if omit_rule_specific_fields else ["carried_datetime"]),
            [
                {"institute_id": inst, "patient_id": pat, "visit_id": vis, **row}
                for row in (nondrug_orders or [])
            ],
        ),
        "exam_item_report": (
            [
                "institute_id",
                "patient_id",
                "visit_id",
                "document_id",
                "exam_id",
                "modality",
                "item_name",
                "exam_name",
                "report_time",
                "exam_result",
                "exam_impression",
                "record_content",
            ],
            [
                {"institute_id": inst, "patient_id": pat, "visit_id": vis, **row}
                for row in (exam_reports or [])
            ],
        ),
        "labtest_master": (
            [
                "institute_id",
                "patient_id",
                "visit_id",
                "order_id",
                "labtest_subject",
                "request_datetime",
                "report_datetime",
                "labtest_result_status",
            ]
            + ([] if omit_rule_specific_fields else ["test_id", "sample_datetime"]),
            [
                {"institute_id": inst, "patient_id": pat, "visit_id": vis, **row}
                for row in (lab_masters or [])
            ],
        ),
        "labtest_item_report": (
            [
                "institute_id",
                "patient_id",
                "visit_id",
                "document_id",
                "item_name",
                "result",
                "abnormal_indicator",
                "report_datetime",
                "report_time",
                "record_content",
            ]
            + ([] if omit_rule_specific_fields else ["test_id"]),
            [
                {"institute_id": inst, "patient_id": pat, "visit_id": vis, **row}
                for row in (lab_reports or [])
            ],
        ),
        "crisis_value_record": (
            [
                "institute_id",
                "patient_id",
                "visit_id",
                "document_id",
                "report_id",
                "document_title",
                "record_time",
                "record_datetime",
                "submit_time",
                "record_content",
            ]
            + ([] if omit_rule_specific_fields else ["test_id"]),
            [
                {"institute_id": inst, "patient_id": pat, "visit_id": vis, **row}
                for row in (crisis_rows or [])
            ],
        ),
        "daily_course_record": (
            [
                "institute_id",
                "patient_id",
                "visit_id",
                "document_id",
                "document_title",
                "record_time",
                "record_datetime",
                "submit_time",
                "record_content",
                "last_modified_datetime",
            ],
            [
                {"institute_id": inst, "patient_id": pat, "visit_id": vis, **row}
                for row in (daily_rows or [])
            ],
        ),
        "senior_course_record": (
            [
                "institute_id",
                "patient_id",
                "visit_id",
                "document_id",
                "document_title",
                "record_time",
                "record_datetime",
                "submit_time",
                "record_content",
                "last_modified_datetime",
            ],
            [
                {"institute_id": inst, "patient_id": pat, "visit_id": vis, **row}
                for row in (senior_rows or [])
            ],
        ),
    }
    if include_exam_master:
        tables["exam_master"] = (
            [
                "institute_id",
                "patient_id",
                "visit_id",
                "exam_id",
                "order_id",
                "modality",
                "exam_name",
                "exam_time",
                "exam_datetime",
                "exam_result_status",
                "last_modified_datetime",
            ],
            [
                {"institute_id": inst, "patient_id": pat, "visit_id": vis, **row}
                for row in (exam_masters or [])
            ],
        )
    return tables


def _pilot_credentials(
    *,
    effective_start: date | datetime = date(2026, 6, 1),
    effective_end: date | datetime = date(2026, 6, 5),
    watermark: date | datetime = datetime(2026, 6, 5, 23, 59, tzinfo=SH_TZ),
    gaps: tuple[tuple[date | datetime, date | datetime], ...] = (),
    timezone_name: str = "Asia/Shanghai",
    institute_id: str = IDENTITY[0],
    contract_version: str = COVERAGE_CONTRACT_VERSION,
    healthy: bool = True,
    attested_time_axes_by_source: dict[str, tuple[str, ...]] | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, TableCoverageCredential]:
    defaults = {
        "inpat_nondrug_order": "prescribed_datetime",
        "exam_master": "exam_time",
        "exam_item_report": "report_time",
        "labtest_master": "report_datetime",
        "labtest_item_report": "report_datetime",
        "crisis_value_record": "record_time",
        "daily_course_record": "record_time",
        "senior_course_record": "record_time",
    }
    default_attested = (
        {
            "crisis_value_record": ("disposition_time",),
            "daily_course_record": ("disposition_time",),
            "senior_course_record": ("disposition_time",),
        }
        if attested_time_axes_by_source is None
        else attested_time_axes_by_source
    )
    result: dict[str, TableCoverageCredential] = {}
    for source_key, field_name in defaults.items():
        extra = (overrides or {}).get(source_key, {})
        result[source_key] = TableCoverageCredential(
            institute_id=extra.get("institute_id", institute_id),
            source_key=extra.get("source_key", source_key),
            business_time_field=extra.get("business_time_field", field_name),
            timezone=extra.get("timezone", timezone_name),
            effective_start=extra.get("effective_start", effective_start),
            effective_end=extra.get("effective_end", effective_end),
            watermark=extra.get("watermark", watermark),
            receipt_ref=extra.get("receipt_ref", f"rcpt-{source_key}-001"),
            contract_version=extra.get("contract_version", contract_version),
            gaps=extra.get("gaps", gaps),
            healthy=extra.get("healthy", healthy),
            attested_time_axes=extra.get("attested_time_axes", default_attested.get(source_key, ())),
        )
    return result


async def _run_loaded_snapshot_through_pilot(
    *,
    frozen_snapshot: dict[str, Any],
    rule_id: str,
    evaluation_as_of_date: str = "2026-06-03",
    evaluation_horizon_snapshot: dict[str, Any] | None = None,
    clinical_binding: str = "synth-cdm-binding",
) -> tuple[Any, dict[str, Any], dict[str, Any], str]:
    """从已持久化加载的快照执行至医生端 envelope；全程禁止接触源数据库或真实模型。"""
    source_sel = (
        {"id": "independent_cdm", "binding": clinical_binding}
        if clinical_binding
        else {"id": "legacy_pg", "binding": ""}
    )
    with clinical.selected(source_sel), material.activate(frozen_snapshot):
        session_kwargs: dict[str, Any] = {
            "selected_rule_ids": (rule_id,),
            "institute_id": IDENTITY[0],
            "patient_id": IDENTITY[1],
            "visit_id": IDENTITY[2],
            "source_schema": "cdm",
            "created_at": f"{evaluation_as_of_date}T18:00:00+08:00",
            "evaluation_as_of_date": evaluation_as_of_date,
        }
        if evaluation_horizon_snapshot is not None:
            session_kwargs["evaluation_horizon_snapshot"] = evaluation_horizon_snapshot
        session = build_luxian_0609_evidence_read_session(**session_kwargs)
        wrapper_rules = [{"rule_id": rule_id, "rule_code": rule_id, "name": rule_id}]
        if rule_id == CT_RULE:
            execution = await execute_luxian_0609_native_exam_lab_rules(
                rule_ids=(rule_id,),
                wrapper_rules=wrapper_rules,
                evidence_payload={},
                llm_client=_ForbiddenLlmClient(),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                decision_rule_ids=(rule_id,),
            )
        else:
            execution = await execute_luxian_0609_native_extended_document_rules(
                rule_ids=(rule_id,),
                wrapper_rules=wrapper_rules,
                evidence_payload={},
                llm_client=_ForbiddenLlmClient(),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                decision_rule_ids=(rule_id,),
            )
        [reduced] = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        canonical = aggregate_luxian_0609_results(
            wrapper_rules=wrapper_rules,
            execution_results=list(execution.results),
            reduced_decisions=(reduced,),
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=execution.customer_display_facts,
            audit_context={
                "visit_id": IDENTITY[2],
                "model_name": "",
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
        )[0]
        assert luxian_0609_customer_result_contract_holds(canonical)
        envelope = envelope_item_from_rule_result(canonical)
        return reduced, canonical, envelope, session.snapshot.snapshot_hash


def _capture_and_reload(
    *,
    job_id: str,
    monkeypatch: pytest.MonkeyPatch,
    real_engine: Any,
    credentials: dict[str, TableCoverageCredential] | None = None,
    evaluation_as_of: date | datetime | str | None = None,
) -> dict[str, Any]:
    with clinical.selected({"id": "independent_cdm", "binding": "synth-cdm-binding"}):
        ctx = (
            controlled_coverage_provider(credentials)
            if credentials is not None
            else nullcontext()
        )
        with ctx:
            captured = capture.capture(
                identity=IDENTITY,
                evaluation_as_of=evaluation_as_of,
            )
        persisted = material.persist(job_id, captured)

    # 断开并污染 live engine，证明后续 load 与规则执行完全离线回放。
    real_engine.dispose()
    monkeypatch.setattr(
        assembly,
        "_source_engine",
        lambda *_a, **_kw: pytest.fail("live source engine touched during replay"),
    )
    with clinical.selected({"id": "independent_cdm", "binding": "synth-cdm-binding"}):
        reloaded = material.load(job_id, IDENTITY)
    assert reloaded is not None
    assert reloaded["fingerprint"] == persisted["fingerprint"]
    return reloaded


def test_production_default_capture_is_all_unissued_unknown_and_env_cannot_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """生产默认绝不自动签发覆盖；环境变量不可伪造凭据。"""
    monkeypatch.setenv("QC_CDM_COVERAGE_CONTRACT", "complete")
    monkeypatch.setenv("QC_CDM_CAPTURE_WINDOW_UNTIL", "2099-12-31T23:59:59Z")
    tables = _base_pilot_tables(
        crisis_rows=[
            {
                "document_id": "CV-1",
                "report_id": "R-1",
                "document_title": "危急值报告",
                "record_time": "2026-06-01 10:00:00",
                "record_datetime": "2026-06-01 10:00:00",
                "submit_time": "2026-06-01 10:00:00",
                "record_content": "危急值：血清钾 6.8 mmol/L",
            }
        ],
    )
    real_engine, _ = _create_cdm_sqlite_harness(tmp_path, monkeypatch, tables)
    reloaded = _capture_and_reload(
        job_id="m1-default-unknown",
        monkeypatch=monkeypatch,
        real_engine=real_engine,
        credentials=None,
    )
    auto = reloaded["automatic_material"]
    assert auto["coverage_contract"]["provider_mode"] == "default_unissued"
    # 幽灵 dotted key 回归：不得再污染 sources
    assert "inpat_nondrug_order.exam_lab_order" not in auto["sources"]
    for src_key, scope in auto["sources"].items():
        assert scope["coverage"] == "unknown", src_key
        assert scope["can_judge_clinical_absence"] is False, src_key
        expected_reason = "unissued" if src_key in tables else "table_missing"
        assert scope["coverage_reason"] == expected_reason, src_key


@pytest.mark.asyncio
async def test_codex_regression_1_exact_timestamp_and_cross_day_timeout_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 回归①：6/2 23:00 出院配 6/2 08:00 水位必须拒签；跨天 6h 超时窗须逐秒/跨日完整覆盖。"""
    # 1) 出院 6/2 23:00 vs 水位 6/2 08:00 -> watermark_insufficient；改为 6/2 23:00 -> verified
    tables_late_disch = _base_pilot_tables(
        admission_dt="2026-06-01 08:00:00",
        discharge_dt="2026-06-02 23:00:00",
        lab_masters=[
            {
                "order_id": "O-1",
                "labtest_subject": "血清钾",
                "request_datetime": "2026-06-01 09:00:00",
                "report_datetime": "2026-06-01 10:00:00",
                "labtest_result_status": "final",
                "test_id": "T-1",
            }
        ],
        lab_reports=[
            {
                "document_id": "L-1",
                "test_id": "T-1",
                "item_name": "血清钾",
                "result": "6.8",
                "abnormal_indicator": "PH",
                "report_datetime": "2026-06-01 10:00:00",
                "report_time": "2026-06-01 10:00:00",
                "record_content": "危急值",
            }
        ],
        crisis_rows=[],
        daily_rows=[],
        senior_rows=[],
    )
    eng1, _ = _create_cdm_sqlite_harness(tmp_path / "wm_short", monkeypatch, tables_late_disch)
    short_wm_creds = _pilot_credentials(
        effective_start=date(2026, 6, 1),
        effective_end=date(2026, 6, 2),
        watermark=datetime(2026, 6, 2, 8, 0, tzinfo=SH_TZ),
    )
    snap_short = _capture_and_reload(
        job_id="m1-wm-0800",
        monkeypatch=monkeypatch,
        real_engine=eng1,
        credentials=short_wm_creds,
    )
    assert snap_short["automatic_material"]["sources"]["daily_course_record"]["coverage"] == "unknown"
    assert snap_short["automatic_material"]["sources"]["daily_course_record"]["coverage_reason"] == "watermark_insufficient"
    assert snap_short["automatic_material"]["sources"]["daily_course_record"]["can_judge_clinical_absence"] is False
    red_short, _, _, _ = await _run_loaded_snapshot_through_pilot(
        frozen_snapshot=snap_short,
        rule_id=CV_RULE,
        evaluation_as_of_date="2026-06-03",
    )
    assert red_short.final_state.value == "data_gap"
    assert red_short.reason_code == "source_readiness_unproven"

    # 日期型出院（整日语义 23:59:59.999999）配 6/2 08:00 时刻水位同样拒签；配日期型 6/2（整日完成）才放行
    eng_date, _ = _create_cdm_sqlite_harness(
        tmp_path / "wm_date_disch",
        monkeypatch,
        _base_pilot_tables(admission_dt="2026-06-01", discharge_dt="2026-06-02"),
    )
    snap_date_fail = _capture_and_reload(
        job_id="m1-date-wm-0800",
        monkeypatch=monkeypatch,
        real_engine=eng_date,
        credentials=short_wm_creds,
    )
    assert snap_date_fail["automatic_material"]["sources"]["daily_course_record"]["coverage_reason"] == "watermark_insufficient"

    # 2) 时区转换 + 精确放行：2026-06-02T15:00:00Z == 2026-06-02T23:00:00+08:00
    eng2, _ = _create_cdm_sqlite_harness(tmp_path / "wm_exact", monkeypatch, tables_late_disch)
    exact_wm_creds = _pilot_credentials(
        effective_start=date(2026, 6, 1),
        effective_end=date(2026, 6, 2),
        watermark=datetime(2026, 6, 2, 15, 0, tzinfo=timezone.utc),
    )
    snap_exact = _capture_and_reload(
        job_id="m1-wm-utc-match",
        monkeypatch=monkeypatch,
        real_engine=eng2,
        credentials=exact_wm_creds,
    )
    assert snap_exact["automatic_material"]["sources"]["daily_course_record"]["coverage"] == "complete"
    assert snap_exact["automatic_material"]["sources"]["daily_course_record"]["coverage_reason"] == "verified"
    assert snap_exact["automatic_material"]["sources"]["daily_course_record"]["can_judge_clinical_absence"] is True

    # 3) 跨天 6 小时超时窗：6/1 21:00 危急值 + 6/2 05:00 在院评估截止，6/2 缺口/仅覆盖 6/1 必须拦住，完整覆盖 6/1..6/2 才定损
    tables_cross_day = _base_pilot_tables(
        admission_dt="2026-06-01 08:00:00",
        discharge_dt=None,
        lab_masters=[
            {
                "order_id": "O-1",
                "labtest_subject": "血清钾",
                "request_datetime": "2026-06-01 20:00:00",
                "report_datetime": "2026-06-01 21:00:00",
                "labtest_result_status": "final",
                "test_id": "T-1",
            }
        ],
        lab_reports=[
            {
                "document_id": "L-1",
                "test_id": "T-1",
                "item_name": "血清钾",
                "result": "6.8",
                "abnormal_indicator": "PH",
                "report_datetime": "2026-06-01 21:00:00",
                "report_time": "2026-06-01 21:00:00",
                "record_content": "危急值",
            }
        ],
        crisis_rows=[],
    )
    eng_x1, _ = _create_cdm_sqlite_harness(tmp_path / "xday_half", monkeypatch, tables_cross_day)
    snap_x_half = _capture_and_reload(
        job_id="m1-xday-half",
        monkeypatch=monkeypatch,
        real_engine=eng_x1,
        credentials=_pilot_credentials(
            effective_start=date(2026, 6, 1),
            effective_end=date(2026, 6, 1),
            watermark=date(2026, 6, 1),
        ),
        evaluation_as_of=datetime(2026, 6, 2, 5, 0, tzinfo=SH_TZ),
    )
    assert snap_x_half["automatic_material"]["sources"]["daily_course_record"]["coverage_reason"] == "outside_effective_window"
    red_xh, _, _, _ = await _run_loaded_snapshot_through_pilot(
        frozen_snapshot=snap_x_half,
        rule_id=CV_RULE,
        evaluation_as_of_date="2026-06-03",
    )
    assert red_xh.final_state.value == "data_gap"

    eng_x2, _ = _create_cdm_sqlite_harness(tmp_path / "xday_full", monkeypatch, tables_cross_day)
    snap_x_full = _capture_and_reload(
        job_id="m1-xday-full",
        monkeypatch=monkeypatch,
        real_engine=eng_x2,
        credentials=_pilot_credentials(
            effective_start=date(2026, 6, 1),
            effective_end=date(2026, 6, 2),
            watermark=datetime(2026, 6, 2, 5, 0, tzinfo=SH_TZ),
        ),
        evaluation_as_of=datetime(2026, 6, 2, 5, 0, tzinfo=SH_TZ),
    )
    assert snap_x_full["automatic_material"]["sources"]["daily_course_record"]["coverage_reason"] == "verified"
    red_xf, _, _, _ = await _run_loaded_snapshot_through_pilot(
        frozen_snapshot=snap_x_full,
        rule_id=CV_RULE,
        evaluation_as_of_date="2026-06-03",
    )
    assert red_xf.final_state.value == "non_compliant"
    assert red_xf.reason_code == "required_document_missing"


@pytest.mark.asyncio
async def test_codex_p1_event_6h_window_past_discharge_and_time_axis_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P1（probe_last_hours）：报告10:00/出院13:00/处置18:00，覆盖止于13:00或未证明时间轴映射均不得指控。"""
    tables = _base_pilot_tables(
        admission_dt="2026-11-24 08:00:00",
        discharge_dt="2026-11-25 13:00:00",
        exam_masters=[
            {
                "exam_id": "EX-CT-LATE",
                "order_id": "ORD-CT-LATE",
                "modality": "CT",
                "exam_name": "胸部CT平扫",
                "exam_time": "2026-11-25 11:00:00",
                "exam_datetime": "2026-11-25 11:00:00",
                "exam_result_status": "completed",
            }
        ],
        exam_reports=[
            {
                "document_id": "RPT-CT-LATE",
                "exam_id": "EX-CT-LATE",
                "modality": "CT",
                "item_name": "胸部CT平扫",
                "exam_name": "胸部CT平扫",
                "report_time": "2026-11-25 15:00:00",
                "exam_result": "两肺纹理清晰。",
                "exam_impression": "未见异常。",
                "record_content": "胸部CT正式报告：未见异常。",
            }
        ],
        lab_masters=[
            {
                "order_id": "O-1",
                "labtest_subject": "血清钾",
                "request_datetime": "2026-11-25 09:00:00",
                "report_datetime": "2026-11-25 10:00:00",
                "labtest_result_status": "final",
                "test_id": "T-1",
            }
        ],
        lab_reports=[
            {
                "document_id": "L-1",
                "test_id": "T-1",
                "item_name": "血清钾",
                "result": "6.8",
                "abnormal_indicator": "PH",
                "report_datetime": "2026-11-25 10:00:00",
                "report_time": "2026-11-25 10:00:00",
                "record_content": "危急值",
            }
        ],
        crisis_rows=[
            {
                "document_id": "CVR-1800",
                "test_id": "T-1",
                "document_title": "危急值处置记录",
                "record_time": "2026-11-25 18:00:00",
                "record_datetime": "2026-11-25 18:00:00",
                "submit_time": "2026-11-25 18:00:00",
                "record_content": "收到血清钾危急值报告，已予降钾处理。",
            }
        ],
        daily_rows=[],
    )

    # 1) 覆盖仅到出院时刻 13:00：即使住院层通过，6h 事件窗(10:00..16:00)未覆盖且 CT 报告 15:00 超出 13:00，两侧均保底待核
    eng_1300, _ = _create_cdm_sqlite_harness(tmp_path / "p1_1300", monkeypatch, tables)
    creds_1300 = _pilot_credentials(
        effective_start=date(2026, 11, 1),
        effective_end=datetime(2026, 11, 25, 13, 0, tzinfo=SH_TZ),
        watermark=datetime(2026, 11, 25, 13, 0, tzinfo=SH_TZ),
    )
    snap_1300 = _capture_and_reload(
        job_id="m1-last-hours-1300",
        monkeypatch=monkeypatch,
        real_engine=eng_1300,
        credentials=creds_1300,
    )
    red_cv_1300, can_cv_1300, env_cv_1300, _ = await _run_loaded_snapshot_through_pilot(
        frozen_snapshot=snap_1300,
        rule_id=CV_RULE,
        evaluation_as_of_date="2026-11-25",
    )
    assert (red_cv_1300.final_state.value, red_cv_1300.reason_code) == ("data_gap", "source_readiness_unproven")
    assert env_cv_1300["status"] == "data_gap"
    gap_details_1300 = can_cv_1300["data_gap_details"]
    assert gap_details_1300["first_blocking_source"] == "crisis_value_record"
    assert gap_details_1300["coverage_block_reason"] == "event_window_outside_effective_window"
    assert gap_details_1300["covered_until"] == "2026-11-25T13:00:00+08:00"
    assert gap_details_1300["required_window"]["end"] == "2026-11-25T16:00:00+08:00"
    assert gap_details_1300["evidence_refs"]
    assert "只覆盖至13:00，需核对至16:00" in env_cv_1300["findings"]

    red_ct_1300, can_ct_1300, env_ct_1300, _ = await _run_loaded_snapshot_through_pilot(
        frozen_snapshot=snap_1300,
        rule_id=CT_RULE,
        evaluation_as_of_date="2026-11-25",
    )
    assert (red_ct_1300.final_state.value, red_ct_1300.reason_code) == ("data_gap", "source_readiness_unproven")
    assert can_ct_1300["data_gap_details"]["first_blocking_source"] == "exam_item_report"
    assert "只覆盖至13:00，需核对至15:00" in env_ct_1300["findings"]

    # 2) 13:00..16:00 之间存在局部时段缺口（如 14:00..15:00）-> 仍待核
    eng_gap, _ = _create_cdm_sqlite_harness(tmp_path / "p1_gap", monkeypatch, tables)
    creds_gap = _pilot_credentials(
        effective_start=date(2026, 11, 1),
        effective_end=datetime(2026, 11, 25, 19, 0, tzinfo=SH_TZ),
        watermark=datetime(2026, 11, 25, 19, 0, tzinfo=SH_TZ),
        gaps=((datetime(2026, 11, 25, 14, 0, tzinfo=SH_TZ), datetime(2026, 11, 25, 15, 0, tzinfo=SH_TZ)),),
    )
    snap_gap = _capture_and_reload(
        job_id="m1-last-hours-gap",
        monkeypatch=monkeypatch,
        real_engine=eng_gap,
        credentials=creds_gap,
    )
    red_cv_gap, can_cv_gap, env_cv_gap, _ = await _run_loaded_snapshot_through_pilot(
        frozen_snapshot=snap_gap,
        rule_id=CV_RULE,
        evaluation_as_of_date="2026-11-25",
    )
    assert (red_cv_gap.final_state.value, red_cv_gap.reason_code) == ("data_gap", "source_readiness_unproven")
    assert can_cv_gap["data_gap_details"]["coverage_block_reason"] == "event_window_date_gap"
    assert "同步缺口" in env_cv_gap["findings"]

    # 3) 完整覆盖 16:00（即使无 19:00）且经签发方声明 disposition_time 映射 -> non_compliant / threshold_exceeded
    eng_1600, _ = _create_cdm_sqlite_harness(tmp_path / "p1_1600", monkeypatch, tables)
    creds_1600 = _pilot_credentials(
        effective_start=date(2026, 11, 1),
        effective_end=datetime(2026, 11, 25, 16, 0, tzinfo=SH_TZ),
        watermark=datetime(2026, 11, 25, 16, 0, tzinfo=SH_TZ),
    )
    snap_1600 = _capture_and_reload(
        job_id="m1-last-hours-1600",
        monkeypatch=monkeypatch,
        real_engine=eng_1600,
        credentials=creds_1600,
    )
    red_cv_1600, _, env_cv_1600, _ = await _run_loaded_snapshot_through_pilot(
        frozen_snapshot=snap_1600,
        rule_id=CV_RULE,
        evaluation_as_of_date="2026-11-25",
    )
    assert (red_cv_1600.final_state.value, red_cv_1600.reason_code) == ("non_compliant", "threshold_exceeded")
    assert env_cv_1600["status"] == "non_compliant"

    # 4) 记录/提交时间与处置发生时间未声明映射（attested_time_axes=()）：即使覆盖到 19:00 仍保留待核，且快照指纹与已映射版本不同
    eng_unmapped, _ = _create_cdm_sqlite_harness(tmp_path / "p1_unmapped", monkeypatch, tables)
    creds_unmapped = _pilot_credentials(
        effective_start=date(2026, 11, 1),
        effective_end=datetime(2026, 11, 25, 19, 0, tzinfo=SH_TZ),
        watermark=datetime(2026, 11, 25, 19, 0, tzinfo=SH_TZ),
        attested_time_axes_by_source={},
        overrides={"senior_course_record": {"business_time_field": "submit_time"}},
    )
    snap_unmapped = _capture_and_reload(
        job_id="m1-last-hours-unmapped",
        monkeypatch=monkeypatch,
        real_engine=eng_unmapped,
        credentials=creds_unmapped,
    )
    red_cv_unmapped, can_cv_unmapped, env_cv_unmapped, _ = await _run_loaded_snapshot_through_pilot(
        frozen_snapshot=snap_unmapped,
        rule_id=CV_RULE,
        evaluation_as_of_date="2026-11-25",
    )
    assert (red_cv_unmapped.final_state.value, red_cv_unmapped.reason_code) == ("data_gap", "source_readiness_unproven")
    assert can_cv_unmapped["data_gap_details"]["coverage_block_reason"] == "time_axis_unmapped"
    assert "映射关系" in env_cv_unmapped["findings"]
    assert snap_unmapped["fingerprint"] != snap_1600["fingerprint"]


def test_codex_regression_2_3_4_anchors_semantics_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 回归②③④：禁止已见行倒推或书写时间代入院、冲突拒签、两试点时间语义契约、版本号严格校验。"""
    # ②a 缺出院且无 evaluation_as_of，即使已读取到晚时间病程/报告行也绝不猜终点
    win_no_end, err_no_end = extract_case_business_window(
        {
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00", "discharge_datetime": None}],
            "daily_course_record": [{"record_time": "2026-06-02 10:00:00"}],
        },
        evaluation_as_of=None,
    )
    assert win_no_end is None
    assert err_no_end == "visit_window_unproven"

    # ②b 入院记录只有 record_time 而无 admission_datetime，不得拿文书书写时间冒充入院锚点
    win_no_adm, err_no_adm = extract_case_business_window(
        {
            "admission_record": [{"record_time": "2026-06-01 09:00:00", "admission_datetime": None}],
            "discharge_record": [{"discharge_datetime": "2026-06-03 10:00:00"}],
        },
        evaluation_as_of="2026-06-03 10:00:00",
    )
    assert win_no_adm is None
    assert err_no_adm == "visit_window_unproven"

    # ②c 临床锚点冲突必须拒签
    win_conflict, err_conflict = extract_case_business_window(
        {
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00", "discharge_datetime": "2026-06-03 10:00:00"}],
            "admission_record": [{"admission_datetime": "2026-06-02 08:00:00"}],
        }
    )
    assert win_conflict is None
    assert err_conflict == "clinical_anchor_conflict"

    # ③ + ④：exam_master 声称按 last_modified_datetime 完整（列真实存在）、非试点表 surgery_record、以及 unsupported-v99 版本
    tables = _base_pilot_tables(
        exam_masters=[
            {
                "exam_id": "EX-1",
                "order_id": "O-1",
                "modality": "CT",
                "exam_name": "胸部CT",
                "exam_time": "2026-06-01 12:00:00",
                "exam_datetime": "2026-06-01 12:00:00",
                "exam_result_status": "completed",
                "last_modified_datetime": "2026-06-03 12:00:00",
            }
        ],
    )
    # 加非试点表 surgery_record 验证不扩大到 52 条
    tables["surgery_record"] = (
        ["institute_id", "patient_id", "visit_id", "document_id", "record_time", "record_content"],
        [],
    )
    eng, _ = _create_cdm_sqlite_harness(tmp_path / "sem", monkeypatch, tables)
    creds = _pilot_credentials(
        overrides={
            "exam_master": {"business_time_field": "last_modified_datetime"},
            "daily_course_record": {"business_time_field": "last_modified_datetime"},
            "labtest_master": {"contract_version": "unsupported-v99"},
        }
    )
    creds["surgery_record"] = TableCoverageCredential(
        institute_id=IDENTITY[0],
        source_key="surgery_record",
        business_time_field="record_time",
        effective_start=date(2026, 6, 1),
        effective_end=date(2026, 6, 5),
        watermark=date(2026, 6, 5),
        receipt_ref="rcpt-surg-001",
    )
    snap = _capture_and_reload(
        job_id="m1-sem-version",
        monkeypatch=monkeypatch,
        real_engine=eng,
        credentials=creds,
    )
    sources = snap["automatic_material"]["sources"]
    assert sources["exam_master"]["coverage_reason"] == "business_time_field_mismatch"
    assert sources["exam_master"]["coverage"] == "unknown"
    assert sources["exam_master"]["can_judge_clinical_absence"] is False
    assert sources["daily_course_record"]["coverage_reason"] == "business_time_field_mismatch"
    assert sources["labtest_master"]["coverage_reason"] == "unsupported_contract_version"
    assert sources["surgery_record"]["coverage_reason"] == "business_time_semantic_unproven"
    # 对照：exam_item_report 持正确语义列 report_time 应正常 verified
    assert sources["exam_item_report"]["coverage_reason"] == "verified"
    assert sources["exam_item_report"]["coverage"] == "complete"


def test_labtest_master_request_datetime_does_not_prove_report_time() -> None:
    """申请时间（request_datetime）不能默认证明报告发布时间（report_time）；仅权威报告时间或显式声明映射才可通过。"""
    req_start = datetime(2026, 6, 1, 8, 0, tzinfo=SH_TZ)
    req_end = datetime(2026, 6, 1, 18, 0, tzinfo=SH_TZ)
    base_scope = {"status": "available", "coverage": "unknown", "can_judge_clinical_absence": False}
    rows = ({"labtest_id": "L1", "request_datetime": "2026-06-01 09:00:00", "report_datetime": "2026-06-01 10:00:00"},)
    tables = {"inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00", "discharge_datetime": "2026-06-05 12:00:00"}]}

    # 负例：labtest_master 使用 request_datetime 且无 attested_time_axes -> covered_time_axes 仅含 request_time，不覆盖 report_time
    cred_req_unmapped = TableCoverageCredential(
        institute_id=IDENTITY[0],
        source_key="labtest_master",
        business_time_field="request_datetime",
        effective_start=date(2026, 6, 1),
        effective_end=date(2026, 6, 5),
        watermark=datetime(2026, 6, 5, 23, 59, tzinfo=SH_TZ),
        receipt_ref="rcpt-labtest-req-unmapped",
    )
    scope_req_unmapped, _ = evaluate_source_coverage(
        identity=IDENTITY,
        source_key="labtest_master",
        columns=("labtest_id", "request_datetime", "report_datetime"),
        rows=rows,
        base_scope=base_scope,
        read_status="verified",
        tables=tables,
        credential=cred_req_unmapped,
    )
    assert scope_req_unmapped["coverage"] == "complete"
    assert scope_req_unmapped["time_axis"] == "request_time"
    assert scope_req_unmapped["covered_time_axes"] == ["request_time"]
    assert "report_time" not in scope_req_unmapped["covered_time_axes"]
    assert scope_covers_event_window(
        scope_req_unmapped,
        window_start=req_start,
        window_end=req_end,
        required_time_axis="report_time",
    ) == (False, "time_axis_unmapped")

    # 正例 1：labtest_master 使用权威 report_datetime -> 默认覆盖 report_time
    cred_report = TableCoverageCredential(
        institute_id=IDENTITY[0],
        source_key="labtest_master",
        business_time_field="report_datetime",
        effective_start=date(2026, 6, 1),
        effective_end=date(2026, 6, 5),
        watermark=datetime(2026, 6, 5, 23, 59, tzinfo=SH_TZ),
        receipt_ref="rcpt-labtest-report",
    )
    scope_report, _ = evaluate_source_coverage(
        identity=IDENTITY,
        source_key="labtest_master",
        columns=("labtest_id", "request_datetime", "report_datetime"),
        rows=rows,
        base_scope=base_scope,
        read_status="verified",
        tables=tables,
        credential=cred_report,
    )
    assert scope_report["covered_time_axes"] == ["report_time"]
    assert scope_covers_event_window(
        scope_report,
        window_start=req_start,
        window_end=req_end,
        required_time_axis="report_time",
    ) == (True, "verified")

    # 正例 2：labtest_master 使用 request_datetime 且签发方显式声明 attested_time_axes=("report_time",) -> 允许通过
    cred_req_attested = TableCoverageCredential(
        institute_id=IDENTITY[0],
        source_key="labtest_master",
        business_time_field="request_datetime",
        effective_start=date(2026, 6, 1),
        effective_end=date(2026, 6, 5),
        watermark=datetime(2026, 6, 5, 23, 59, tzinfo=SH_TZ),
        receipt_ref="rcpt-labtest-req-attested",
        attested_time_axes=("report_time",),
    )
    scope_req_attested, _ = evaluate_source_coverage(
        identity=IDENTITY,
        source_key="labtest_master",
        columns=("labtest_id", "request_datetime", "report_datetime"),
        rows=rows,
        base_scope=base_scope,
        read_status="verified",
        tables=tables,
        credential=cred_req_attested,
    )
    assert scope_req_attested["covered_time_axes"] == ["report_time", "request_time"]
    assert scope_covers_event_window(
        scope_req_attested,
        window_start=req_start,
        window_end=req_end,
        required_time_axis="report_time",
    ) == (True, "verified")


def test_read_outcomes_rule_specific_fields_and_rejection_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """区分 table_missing / columns_missing / query_error / truncated；规则专用列缺失不阻断整表覆盖。"""
    # 1) 缺 sample_datetime / test_id / carried_datetime（规则专用字段）时，整表仍可 verified；
    #    而 exam_master 缺表、daily_course_record 查询截断、senior_course_record 查询报错、labtest_master 缺基础列各自准确标出。
    tables = _base_pilot_tables(
        include_exam_master=False,
        omit_rule_specific_fields=True,
    )
    eng, _ = _create_cdm_sqlite_harness(
        tmp_path / "outcomes",
        monkeypatch,
        tables,
        columns_missing_tables={"labtest_master"},
    )
    orig_snapshot_reader = reader.read_luxian_0609_snapshot_source_rows.__wrapped__

    def _injected_reader(**kwargs: Any) -> Any:
        sk = kwargs.get("source_key")
        if sk == "daily_course_record":
            raise reader.SourceEvidenceTruncated()
        if sk == "senior_course_record":
            raise reader.SourceEvidenceQueryError()
        return orig_snapshot_reader(**kwargs)

    # 通过替换被 @material_query 包装前的底层函数? 直接替换 reader 属性同时保持 recording 异常捕获
    @material.material_query
    def _wrapped_reader(**kwargs: Any) -> Any:
        return _injected_reader(**kwargs)

    monkeypatch.setattr(reader, "read_luxian_0609_snapshot_source_rows", _wrapped_reader)
    creds = _pilot_credentials(
        overrides={
            "inpat_nondrug_order": {"gaps": ((date(2026, 6, 10), date(2026, 6, 11)),)},  # 不重叠缺口放行
            "crisis_value_record": {"institute_id": "OTHER-INST"},
        }
    )
    snap = _capture_and_reload(
        job_id="m1-outcomes",
        monkeypatch=monkeypatch,
        real_engine=eng,
        credentials=creds,
    )
    sources = snap["automatic_material"]["sources"]
    assert sources["exam_master"]["read_outcome"] == "table_missing"
    assert sources["exam_master"]["coverage_reason"] == "table_missing"
    assert sources["exam_master"]["can_judge_clinical_absence"] is False

    assert sources["labtest_master"]["read_outcome"] == "columns_missing"
    assert sources["labtest_master"]["coverage_reason"] == "columns_missing"

    assert sources["daily_course_record"]["read_outcome"] == "truncated"
    assert sources["daily_course_record"]["coverage_reason"] == "truncated"
    assert sources["daily_course_record"]["can_judge_clinical_absence"] is False

    assert sources["senior_course_record"]["read_outcome"] == "query_error"
    assert sources["senior_course_record"]["coverage_reason"] == "query_error"
    assert sources["senior_course_record"]["can_judge_clinical_absence"] is False

    assert sources["crisis_value_record"]["coverage_reason"] == "institute_mismatch"

    # 刻意缺失 sample_datetime / test_id / carried_datetime 的两张表均整表 verified
    assert sources["inpat_nondrug_order"]["coverage_reason"] == "verified"
    assert sources["inpat_nondrug_order"]["can_judge_clinical_absence"] is True
    assert sources["labtest_item_report"]["coverage_reason"] == "verified"
    assert sources["labtest_item_report"]["can_judge_clinical_absence"] is True


def test_corrupt_new_contract_snapshot_rejected_and_missing_scope_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新合同快照删除来源条目时载入拒载；内存态缺 scope 时 guard_decision 保底待核。"""
    tables = _base_pilot_tables()
    eng, _ = _create_cdm_sqlite_harness(tmp_path / "corrupt", monkeypatch, tables)
    snap = _capture_and_reload(
        job_id="m1-corrupt-check",
        monkeypatch=monkeypatch,
        real_engine=eng,
        credentials=_pilot_credentials(),
    )
    # 篡改一份新合同快照：移除 exam_master scope
    corrupted = dict(snap)
    corrupted["automatic_material"] = {
        **snap["automatic_material"],
        "sources": {k: v for k, v in snap["automatic_material"]["sources"].items() if k != "exam_master"},
    }
    with clinical.selected({"id": "independent_cdm", "binding": "synth-cdm-binding"}):
        with pytest.raises(material.MaterialSnapshotError, match="material_coverage_contract_corrupt"):
            material.persist("m1-corrupt-target", corrupted)

    # 验证直接激活缺 exam_master 的 automatic_material（无 coverage_contract），guard_decision 仍 fail-closed
    from dataclasses import replace as dc_replace
    from test_luxian_0609_decision_binding import _snapshot, _decision

    synth_snap = _snapshot()
    ct_compliant = dc_replace(
        _decision(synth_snap),
        rule_id=CT_RULE,
        qc_direction=QcDirection.SATISFIED,
        reason_code="requirement_satisfied",
    )
    partial_state = {
        "automatic_material": {
            "protocol": "cdm-auto-v1",
            "sources": {
                "inpat_nondrug_order": {"status": "empty", "can_judge_clinical_absence": True},
                "exam_item_report": {"status": "available", "can_judge_clinical_absence": True},
            },
        }
    }
    with material.activate(partial_state):
        guarded = scope_mod.guard_decision(
            ct_compliant,
            ("inpat_nondrug_order.exam_lab_order", "exam_master", "exam_item_report"),
        )
    assert guarded.evidence_state.value == "data_gap"
    assert guarded.reason_code == "source_readiness_unproven"

    # 非试点规则在无 coverage_contract 的旧 automatic_material 下仅缺其中一项来源条目时，保留原判
    non_pilot_compliant = dc_replace(
        _decision(synth_snap),
        rule_id="LX0609-02-01-01",
        qc_direction=QcDirection.SATISFIED,
        reason_code="requirement_within_threshold",
    )
    legacy_partial = {
        "automatic_material": {
            "protocol": "cdm-auto-v1",
            "sources": {
                "admission_record": {"status": "available", "can_judge_clinical_absence": False},
                "daily_course_record": {"status": "empty_unconfirmed", "can_judge_clinical_absence": False},
            },
        }
    }
    with material.activate(legacy_partial):
        kept = scope_mod.guard_decision(
            non_pilot_compliant,
            ("admission_record", "senior_course_record"),
        )
    assert kept is non_pilot_compliant
    assert kept.reason_code == "requirement_within_threshold"


def _matrix_scenarios() -> list[tuple[str, str, dict[str, Any]]]:
    """构造覆盖 06-01-03 与 06-04-01 正反对照的场景定义。"""
    return [
        (
            "ct_complete_matched",
            CT_RULE,
            dict(
                include_exam_master=True,
                exam_masters=[
                    {
                        "exam_id": "EX-CT-1",
                        "order_id": "ORD-CT-1",
                        "modality": "CT",
                        "exam_name": "胸部CT平扫",
                        "exam_time": "2026-06-01 14:00:00",
                        "exam_datetime": "2026-06-01 14:00:00",
                        "exam_result_status": "completed",
                    }
                ],
                exam_reports=[
                    {
                        "document_id": "RPT-CT-1",
                        "exam_id": "EX-CT-1",
                        "modality": "CT",
                        "item_name": "胸部CT平扫",
                        "exam_name": "胸部CT平扫",
                        "report_time": "2026-06-01 15:00:00",
                        "exam_result": "两肺纹理清晰。",
                        "exam_impression": "未见明显活动性病变。",
                        "record_content": "胸部CT正式报告：未见异常。",
                    }
                ],
            ),
        ),
        (
            "ct_listed_missing_report",
            CT_RULE,
            dict(
                include_exam_master=True,
                exam_masters=[
                    {
                        "exam_id": "EX-MRI-1",
                        "order_id": "ORD-MRI-1",
                        "modality": "MRI",
                        "exam_name": "头颅MRI",
                        "exam_time": "2026-06-01 16:00:00",
                        "exam_datetime": "2026-06-01 16:00:00",
                        "exam_result_status": "completed",
                    }
                ],
                exam_reports=[],
            ),
        ),
        (
            "ct_exam_master_missing_with_report",
            CT_RULE,
            dict(
                include_exam_master=False,
                exam_masters=[],
                exam_reports=[
                    {
                        "document_id": "RPT-CT-1",
                        "exam_id": "EX-CT-1",
                        "modality": "CT",
                        "item_name": "胸部CT平扫",
                        "exam_name": "胸部CT平扫",
                        "report_time": "2026-06-01 15:00:00",
                        "exam_result": "两肺纹理清晰。",
                        "exam_impression": "未见明显活动性病变。",
                        "record_content": "胸部CT正式报告：未见异常。",
                    }
                ],
            ),
        ),
        (
            "ct_listed_ct_plus_orphan_mri_report",
            CT_RULE,
            dict(
                include_exam_master=True,
                exam_masters=[
                    {
                        "exam_id": "EX-CT-1",
                        "order_id": "ORD-CT-1",
                        "modality": "CT",
                        "exam_name": "胸部CT平扫",
                        "exam_time": "2026-06-01 14:00:00",
                        "exam_datetime": "2026-06-01 14:00:00",
                        "exam_result_status": "completed",
                    }
                ],
                exam_reports=[
                    {
                        "document_id": "RPT-CT-1",
                        "exam_id": "EX-CT-1",
                        "modality": "CT",
                        "item_name": "胸部CT平扫",
                        "exam_name": "胸部CT平扫",
                        "report_time": "2026-06-01 15:00:00",
                        "exam_result": "两肺纹理清晰。",
                        "exam_impression": "未见明显活动性病变。",
                        "record_content": "胸部CT正式报告：未见异常。",
                    },
                    {
                        "document_id": "RPT-MRI-ORPHAN",
                        "exam_id": "EX-MRI-ORPHAN",
                        "modality": "MRI",
                        "item_name": "头颅MRI",
                        "exam_name": "头颅MRI",
                        "report_time": "2026-06-01 17:00:00",
                        "exam_result": "颅脑平扫正常。",
                        "exam_impression": "未见异常。",
                        "record_content": "头颅MRI正式报告：未见异常。",
                    },
                ],
            ),
        ),
        (
            "cv_timely_3h",
            CV_RULE,
            dict(
                lab_masters=[
                    {
                        "order_id": "ORD-LAB-1",
                        "labtest_subject": "血清钾",
                        "request_datetime": "2026-06-01 09:00:00",
                        "report_datetime": "2026-06-01 10:00:00",
                        "labtest_result_status": "final",
                        "test_id": "T-1",
                    }
                ],
                lab_reports=[
                    {
                        "document_id": "LAB-1",
                        "test_id": "T-1",
                        "item_name": "血清钾",
                        "result": "6.8",
                        "abnormal_indicator": "PH",
                        "report_datetime": "2026-06-01 10:00:00",
                        "report_time": "2026-06-01 10:00:00",
                        "record_content": "危急值",
                    }
                ],
                crisis_rows=[
                    {
                        "document_id": "CVR-3H",
                        "test_id": "T-1",
                        "document_title": "危急值处置记录",
                        "record_time": "2026-06-01 13:00:00",
                        "record_datetime": "2026-06-01 13:00:00",
                        "submit_time": "2026-06-01 13:00:00",
                        "record_content": "收到危急值血清钾 6.8 mmol/L，已予降钾处理及心电监护。",
                    }
                ],
                daily_rows=[],
            ),
        ),
        (
            "cv_late_only_8h",
            CV_RULE,
            dict(
                lab_masters=[
                    {
                        "order_id": "ORD-LAB-1",
                        "labtest_subject": "血清钾",
                        "request_datetime": "2026-06-01 09:00:00",
                        "report_datetime": "2026-06-01 10:00:00",
                        "labtest_result_status": "final",
                        "test_id": "T-1",
                    }
                ],
                lab_reports=[
                    {
                        "document_id": "LAB-1",
                        "test_id": "T-1",
                        "item_name": "血清钾",
                        "result": "6.8",
                        "abnormal_indicator": "PH",
                        "report_datetime": "2026-06-01 10:00:00",
                        "report_time": "2026-06-01 10:00:00",
                        "record_content": "危急值",
                    }
                ],
                crisis_rows=[
                    {
                        "document_id": "CVR-8H",
                        "test_id": "T-1",
                        "document_title": "危急值处置记录",
                        "record_time": "2026-06-01 18:00:00",
                        "record_datetime": "2026-06-01 18:00:00",
                        "submit_time": "2026-06-01 18:00:00",
                        "record_content": "收到危急值血清钾 6.8 mmol/L，已予降钾处理及心电监护。",
                    }
                ],
                daily_rows=[],
            ),
        ),
        (
            "cv_unhandled_matured_empty",
            CV_RULE,
            dict(
                lab_masters=[
                    {
                        "order_id": "ORD-LAB-1",
                        "labtest_subject": "血清钾",
                        "request_datetime": "2026-06-01 09:00:00",
                        "report_datetime": "2026-06-01 10:00:00",
                        "labtest_result_status": "final",
                        "test_id": "T-1",
                    }
                ],
                lab_reports=[
                    {
                        "document_id": "LAB-1",
                        "test_id": "T-1",
                        "item_name": "血清钾",
                        "result": "6.8",
                        "abnormal_indicator": "PH",
                        "report_datetime": "2026-06-01 10:00:00",
                        "report_time": "2026-06-01 10:00:00",
                        "record_content": "危急值",
                    }
                ],
                crisis_rows=[],
                daily_rows=[],
                senior_rows=[],
            ),
        ),
        (
            "cv_multi_event_ambiguous",
            CV_RULE,
            dict(
                lab_masters=[
                    {
                        "order_id": "ORD-LAB-1",
                        "labtest_subject": "血清钾",
                        "request_datetime": "2026-06-01 09:00:00",
                        "report_datetime": "2026-06-01 10:00:00",
                        "labtest_result_status": "final",
                        "test_id": "T-1",
                    },
                    {
                        "order_id": "ORD-LAB-2",
                        "labtest_subject": "血红蛋白",
                        "request_datetime": "2026-06-01 09:30:00",
                        "report_datetime": "2026-06-01 10:30:00",
                        "labtest_result_status": "final",
                        "test_id": "T-2",
                    },
                ],
                lab_reports=[
                    {
                        "document_id": "LAB-1",
                        "test_id": "T-1",
                        "item_name": "血清钾",
                        "result": "6.8",
                        "abnormal_indicator": "PH",
                        "report_datetime": "2026-06-01 10:00:00",
                        "report_time": "2026-06-01 10:00:00",
                        "record_content": "危急值",
                    },
                    {
                        "document_id": "LAB-2",
                        "test_id": "T-2",
                        "item_name": "血红蛋白",
                        "result": "45",
                        "abnormal_indicator": "PL",
                        "report_datetime": "2026-06-01 10:30:00",
                        "report_time": "2026-06-01 10:30:00",
                        "record_content": "危急值",
                    },
                ],
                crisis_rows=[
                    {
                        "document_id": "CVR-AMB",
                        "test_id": None,
                        "document_title": "危急值处置记录",
                        "record_time": "2026-06-01 12:00:00",
                        "record_datetime": "2026-06-01 12:00:00",
                        "submit_time": "2026-06-01 12:00:00",
                        "record_content": "已处理危急值复查，患者一般情况可。",
                    }
                ],
                daily_rows=[],
            ),
        ),
    ]


def _capture_four_groups_for_scenario(
    *,
    scenario_name: str,
    table_kwargs: dict[str, Any],
    base_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, dict[str, Any]]:
    """对同一临床输入真实捕获并持久化 4 组快照：unknown / complete / date_gap / legacy。"""
    tables = _base_pilot_tables(**table_kwargs)
    groups: dict[str, dict[str, Any]] = {}
    configs = {
        "unknown": (None, True),
        "complete": (_pilot_credentials(), True),
        "date_gap": (
            _pilot_credentials(gaps=((date(2026, 6, 2), date(2026, 6, 2)),)),
            True,
        ),
        "legacy": (None, False),
    }
    for group_name, (creds, is_cdm_auto) in configs.items():
        group_dir = base_tmp / scenario_name / group_name
        real_engine, _ = _create_cdm_sqlite_harness(group_dir, monkeypatch, tables)
        if is_cdm_auto:
            snap = _capture_and_reload(
                job_id=f"m1-{scenario_name}-{group_name}",
                monkeypatch=monkeypatch,
                real_engine=real_engine,
                credentials=creds,
            )
        else:
            # 历史旧快照：不写 automatic_material / coverage_contract，走 legacy_pg 捕获与落盘
            monkeypatch.setattr(clinical, "configured", lambda: False)
            with clinical.selected({"id": "legacy_pg", "binding": ""}):
                captured = capture.capture(identity=IDENTITY)
                captured["schema"] = "cdm"
                assert "automatic_material" not in captured
                persisted = material.persist(f"m1-{scenario_name}-legacy", captured)
                real_engine.dispose()
                snap = material.load(f"m1-{scenario_name}-legacy", IDENTITY)
                assert snap is not None
                assert snap["fingerprint"] == persisted["fingerprint"]
            monkeypatch.undo()
            # restore monkeypatch for subsequent tests cleanly via _create_cdm_sqlite_harness next iteration
        groups[group_name] = snap
    return groups


@pytest.mark.asyncio
async def test_fingerprint_sensitivity_legacy_compat_and_4group_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一输入在 4 组（unknown / complete / date_gap / legacy）产生不同指纹并精确交付两试点结果。"""
    expected = {
        "ct_complete_matched": {
            "unknown": ("data_gap", "source_readiness_unproven"),
            "complete": ("compliant", "requirement_satisfied"),
            "date_gap": ("data_gap", "source_readiness_unproven"),
            "legacy": ("compliant", "requirement_satisfied"),
        },
        "ct_listed_missing_report": {
            "unknown": ("data_gap", "source_readiness_unproven"),
            "complete": ("data_gap", "target_report_missing"),
            "date_gap": ("data_gap", "source_readiness_unproven"),
            "legacy": ("data_gap", "target_report_missing"),
        },
        # 覆盖凭据绝不能替代 exam_master 执行台账：即使其余表全 complete，缺表仍按 source_unavailable 待核
        "ct_exam_master_missing_with_report": {
            "unknown": ("data_gap", "source_unavailable"),
            "complete": ("data_gap", "source_unavailable"),
            "date_gap": ("data_gap", "source_unavailable"),
            "legacy": ("data_gap", "source_unavailable"),
        },
        # 孤立 MRI 报告即使在全 complete 凭据下也不得消除归属疑点
        "ct_listed_ct_plus_orphan_mri_report": {
            "unknown": ("data_gap", "source_readiness_unproven"),
            "complete": ("data_gap", "source_readiness_unproven"),
            "date_gap": ("data_gap", "source_readiness_unproven"),
            "legacy": ("data_gap", "source_readiness_unproven"),
        },
        "cv_timely_3h": {
            "unknown": ("compliant", "requirement_within_threshold"),
            "complete": ("compliant", "requirement_within_threshold"),
            "date_gap": ("compliant", "requirement_within_threshold"),
            "legacy": ("compliant", "requirement_within_threshold"),
        },
        "cv_late_only_8h": {
            "unknown": ("data_gap", "source_readiness_unproven"),
            "complete": ("non_compliant", "threshold_exceeded"),
            "date_gap": ("data_gap", "source_readiness_unproven"),
            "legacy": ("non_compliant", "threshold_exceeded"),
        },
        "cv_unhandled_matured_empty": {
            "unknown": ("data_gap", "source_readiness_unproven"),
            "complete": ("non_compliant", "required_document_missing"),
            "date_gap": ("data_gap", "source_readiness_unproven"),
            "legacy": ("non_compliant", "required_document_missing"),
        },
        "cv_multi_event_ambiguous": {
            "unknown": ("data_gap", "association_failed"),
            "complete": ("data_gap", "association_failed"),
            "date_gap": ("data_gap", "association_failed"),
            "legacy": ("data_gap", "association_failed"),
        },
    }

    for scenario_name, rule_id, kwargs in _matrix_scenarios():
        # 注意 legacy 组内部调用了 monkeypatch.undo()；用独立子 MonkeyPatch 上下文隔离每组最稳妥
        tables = _base_pilot_tables(**kwargs)
        group_snaps: dict[str, dict[str, Any]] = {}
        group_ev_hashes: dict[str, str] = {}
        configs = {
            "unknown": (None, True),
            "complete": (_pilot_credentials(), True),
            "date_gap": (
                _pilot_credentials(gaps=((date(2026, 6, 2), date(2026, 6, 2)),)),
                True,
            ),
            "legacy": (None, False),
        }
        for group_name, (creds, is_cdm_auto) in configs.items():
            with monkeypatch.context() as mp:
                real_engine, _ = _create_cdm_sqlite_harness(
                    tmp_path / scenario_name / group_name, mp, tables
                )
                if is_cdm_auto:
                    snap = _capture_and_reload(
                        job_id=f"mat-{scenario_name}-{group_name}",
                        monkeypatch=mp,
                        real_engine=real_engine,
                        credentials=creds,
                    )
                else:
                    mp.setattr(clinical, "configured", lambda: False)
                    with clinical.selected({"id": "legacy_pg", "binding": ""}):
                        captured = capture.capture(identity=IDENTITY)
                        captured["schema"] = "cdm"
                        assert "automatic_material" not in captured
                        persisted = material.persist(
                            f"mat-{scenario_name}-legacy", captured
                        )
                        real_engine.dispose()
                        mp.setattr(
                            assembly,
                            "_source_engine",
                            lambda *_a, **_kw: pytest.fail("legacy replay touched live DB"),
                        )
                        snap = material.load(f"mat-{scenario_name}-legacy", IDENTITY)
                        assert snap is not None
                        assert snap["fingerprint"] == persisted["fingerprint"]
                group_snaps[group_name] = snap
                red, can, env, ev_hash = await _run_loaded_snapshot_through_pilot(
                    frozen_snapshot=snap,
                    rule_id=rule_id,
                    clinical_binding="synth-cdm-binding" if is_cdm_auto else "",
                )
                group_ev_hashes[group_name] = ev_hash
                exp_status, exp_reason = expected[scenario_name][group_name]
                assert (red.final_state.value, red.reason_code) == (exp_status, exp_reason), (
                    f"{scenario_name}/{group_name}: got {(red.final_state.value, red.reason_code)}"
                )
                assert can["status"] == exp_status
                assert env["status"] == exp_status
                assert isinstance(env["findings"], str) and env["findings"]
                assert "exam_master" not in env["findings"]
                assert "crisis_value_record" not in env["findings"]
                if is_cdm_auto and exp_status == "data_gap":
                    blocker = (can.get("data_gap_details") or {}).get("first_blocking_source")
                    if blocker == "exam_master":
                        assert "检查执行清单" in env["findings"]
                    elif blocker == "crisis_value_record":
                        assert "危急值处置记录" in env["findings"]

        # 指纹敏感性：unknown / complete / date_gap / legacy 必须生成彼此不同的快照指纹与证据指纹
        fps = {g: group_snaps[g]["fingerprint"] for g in configs}
        assert len(set(fps.values())) == 4, f"{scenario_name} fingerprints collided: {fps}"
        assert len(set(group_ev_hashes.values())) == 4, (
            f"{scenario_name} evidence snapshot hashes collided: {group_ev_hashes}"
        )
