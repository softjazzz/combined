"""在院患者速览轻量批量只读信号服务（0 LLM，严格按页限流与三坐标隔离）。

仅面向当前页少量已授权在院患者（上限 25 例）执行轻量聚合查询，返回：
- admission_days（住院第 N 天，仅在可靠入院时间存在时返回）
- post_op_days（术后第 N 天，仅在可靠手术时间存在时返回）
- new_report_count（近 24 小时新返回检验/检查/病理报告份数）
- new_consultation_count（近 24 小时新返回会诊记录数）
- new_critical_count（近 24 小时危急值记录数）
- latest_data_time（最近一条动态记录时间）

所有可选 CDM 表在权限受限或表缺失时优雅降级跳过，不阻断列表展示。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any, Literal, Mapping, Sequence

from sqlalchemy import inspect as sa_inspect, text as sql_text

from .clinical_read import (
    clinical_read_schema,
    clinical_table_sql,
    filter_pg_readable_columns,
    is_pg_privilege_or_missing_error,
)
from .luxian_0609.basic_timeliness_facts import parse_authoritative_datetime as parse_time

logger = logging.getLogger(__name__)

MAX_OVERVIEW_BATCH_SIZE = 25
_SHANGHAI_TZ = timezone(timedelta(hours=8))
_INACTIVE_STATUSES = frozenset(
    {"已撤销", "撤销", "作废", "已作废", "取消", "已取消", "草稿", "未审核", "未发布"}
)


def _hospital_now() -> datetime:
    from .clinical_demo_ward.clock import effective_hospital_now_naive

    return effective_hospital_now_naive()


def _as_naive_hospital_dt(dt: datetime | None) -> datetime:
    if dt is None:
        return _hospital_now()
    if dt.tzinfo is not None:
        return dt.astimezone(_SHANGHAI_TZ).replace(tzinfo=None)
    return dt


def build_overview_case_key(institute_id: str, patient_id: str, visit_id: str) -> str:
    """与前端 buildCaseRecordKey(JSON.stringify([institute, patient, visit])) 保持 100% 一致。"""
    return json.dumps(
        [institute_id.strip(), patient_id.strip(), visit_id.strip()],
        ensure_ascii=False,
        separators=(",", ":"),
    )


_TABLE_DISPLAY_LABELS: dict[str, str] = {
    "inpat_registration": "住院登记",
    "surgery_record": "手术记录",
    "anesthesia_record": "麻醉记录",
    "labtest_item_report": "检验报告",
    "exam_item_report": "检查报告",
    "pathology_exam_report": "病理报告",
    "consultation_record": "会诊记录",
    "crisis_value_record": "危急值记录",
}

TableQueryStatus = Literal["ok", "missing", "error"]
SignalOverallStatus = Literal["ok", "partial", "unavailable"]


@dataclass(frozen=True)
class InpatientBatchSignalResult:
    signals: dict[str, dict[str, Any]]
    signal_status: SignalOverallStatus
    unavailable_sources: tuple[str, ...]
    failed_sources: tuple[str, ...]
    metric_availability: dict[str, bool]


def _query_batch_rows(
    engine: Any,
    *,
    schema: str | None,
    table_name: str,
    candidate_columns: Sequence[str],
    cases: Sequence[tuple[str, str, str]],
    cutoff_time_columns: Sequence[str] = (),
    cutoff_dt: datetime | None = None,
) -> tuple[list[dict[str, Any]], TableQueryStatus]:
    """按三坐标集合执行单次只读批量查询；明确区分成功(ok)、缺表/无权(missing)与查询异常(error)。"""
    if not cases:
        return [], "ok"
    if engine is None:
        return [], "error"
    is_pg = getattr(getattr(engine, "dialect", None), "name", "") == "postgresql"
    required = {"institute_id", "patient_id", "visit_id"}
    tri_clauses: list[str] = []
    params: dict[str, Any] = {}
    for idx, (iid, pid, vid) in enumerate(cases):
        tri_clauses.append(
            f"(institute_id = :i_{idx} AND patient_id = :p_{idx} AND visit_id = :v_{idx})"
        )
        params[f"i_{idx}"] = iid
        params[f"p_{idx}"] = pid
        params[f"v_{idx}"] = vid
    where_sql = "(" + " OR ".join(tri_clauses) + ")"

    try:
        with engine.connect() as conn:
            if is_pg:
                cols = filter_pg_readable_columns(
                    conn, schema or "public", table_name, candidate_columns
                )
            else:
                inspector = sa_inspect(conn)
                if not inspector.has_table(table_name):
                    return [], "missing"
                existing_cols = {c["name"] for c in inspector.get_columns(table_name)}
                cols = [c for c in dict.fromkeys(candidate_columns) if c in existing_cols]
            if not required.issubset(set(cols)):
                return [], "missing"
            col_sql = ", ".join(cols)
            table_sql = clinical_table_sql(table_name) if is_pg else table_name
            if is_pg and cutoff_dt is not None and cutoff_time_columns:
                active_time_cols = [c for c in cutoff_time_columns if c in cols]
                if active_time_cols:
                    # 预留 12 小时时区缓冲兼容 timestamp / timestamptz 混用，精确窗口由 Python 侧按 hospital_now 复筛
                    time_pred = " OR ".join(f"{col} >= :cutoff_dt" for col in active_time_cols)
                    where_sql = f"{where_sql} AND ({time_pred})"
                    params["cutoff_dt"] = cutoff_dt - timedelta(hours=12)
            stmt = sql_text(f"SELECT {col_sql} FROM {table_sql} WHERE {where_sql}")
            result = conn.execute(stmt, params)
            return [dict(row._mapping) for row in result], "ok"
    except Exception as exc:
        if is_pg_privilege_or_missing_error(exc):
            return [], "missing"
        if isinstance(exc, (TypeError, AttributeError, ValueError)):
            raise
        logger.warning(
            "inpatient-signals batch query failed table=%s err=%s",
            table_name,
            type(exc).__name__,
        )
        return [], "error"


def _is_inactive(row: Mapping[str, Any]) -> bool:
    for field in ("document_status", "report_status", "exam_result_status", "surgery_status", "status"):
        val = str(row.get(field) or "").strip()
        if val in _INACTIVE_STATUSES:
            return True
    return False


def _first_time(row: Mapping[str, Any], fields: Sequence[str]) -> datetime | None:
    for field in fields:
        dt = parse_time(row.get(field))
        if dt is not None:
            return dt
    return None


def collect_inpatient_batch_signals_with_status(
    *,
    engine: Any,
    cases: Sequence[tuple[str, str, str]],
    now: datetime | None = None,
    lookback_hours: int = 24,
) -> InpatientBatchSignalResult:
    """对已鉴权的在院三坐标批量计算轻量信号（0 LLM），并诚实返回数据源完整度状态。"""
    clean_cases: list[tuple[str, str, str]] = []
    allowed_set: set[tuple[str, str, str]] = set()
    for iid, pid, vid in cases[:MAX_OVERVIEW_BATCH_SIZE]:
        tri = (iid.strip(), pid.strip(), vid.strip())
        if not all(tri) or tri in allowed_set:
            continue
        allowed_set.add(tri)
        clean_cases.append(tri)

    if not clean_cases:
        return InpatientBatchSignalResult(
            signals={},
            signal_status="ok",
            unavailable_sources=(),
            failed_sources=(),
            metric_availability={
                "admission": True,
                "post_op": True,
                "new_report": True,
                "new_consultation": True,
                "new_critical": True,
            },
        )

    now_dt = _as_naive_hospital_dt(now)
    cutoff_recent = now_dt - timedelta(hours=max(1, lookback_hours))
    schema = clinical_read_schema()

    admissions: dict[tuple[str, str, str], datetime] = {}
    surgeries: dict[tuple[str, str, str], datetime] = {}
    recent_reports: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    recent_consults: dict[tuple[str, str, str], int] = defaultdict(int)
    recent_criticals: dict[tuple[str, str, str], int] = defaultdict(int)
    latest_times: dict[tuple[str, str, str], datetime] = {}
    table_status: dict[str, TableQueryStatus] = {}

    def _note_latest(tri: tuple[str, str, str], dt: datetime) -> None:
        if dt <= now_dt and (tri not in latest_times or dt > latest_times[tri]):
            latest_times[tri] = dt

    def _row_tri(row: Mapping[str, Any]) -> tuple[str, str, str] | None:
        tri = (
            str(row.get("institute_id") or "").strip(),
            str(row.get("patient_id") or "").strip(),
            str(row.get("visit_id") or "").strip(),
        )
        return tri if tri in allowed_set else None

    # 1. 入院时间
    admit_rows, table_status["inpat_registration"] = _query_batch_rows(
        engine,
        schema=schema,
        table_name="inpat_registration",
        candidate_columns=("institute_id", "patient_id", "visit_id", "admission_datetime", "admission_time"),
        cases=clean_cases,
    )
    for row in admit_rows:
        tri = _row_tri(row)
        if tri is None:
            continue
        dt = _first_time(row, ("admission_datetime", "admission_time"))
        if dt is not None and dt <= now_dt:
            if tri not in admissions or dt < admissions[tri]:
                admissions[tri] = dt

    # 2. 最新有效手术时间（对齐 cdm.py 真实列名，可选表无权或空表安全降级）
    for table, fields in (
        (
            "surgery_record",
            (
                "surgery_end_time",
                "surgery_end_datetime",
                "operation_end_time",
                "surgery_begin_time",
                "surgery_begin_datetime",
                "surgery_start_time",
                "operation_start_time",
                "surgery_datetime",
                "operation_datetime",
            ),
        ),
        (
            "anesthesia_record",
            (
                "surgery_end_datetime",
                "anesthesia_end_datetime",
                "surgery_begin_datetime",
                "anesthesia_begin_datetime",
                "leave_operateroom_datetime",
                "anesthesia_end_time",
                "anesthesia_start_time",
                "anesthesia_datetime",
            ),
        ),
    ):
        op_rows, table_status[table] = _query_batch_rows(
            engine,
            schema=schema,
            table_name=table,
            candidate_columns=(
                "institute_id",
                "patient_id",
                "visit_id",
                "document_status",
                "status",
                *fields,
            ),
            cases=clean_cases,
        )
        for row in op_rows:
            tri = _row_tri(row)
            if tri is None or _is_inactive(row):
                continue
            dt = _first_time(row, fields)
            if dt is None or dt > now_dt:
                continue
            if tri in admissions and dt < admissions[tri]:
                continue
            if tri not in surgeries or dt > surgeries[tri]:
                surgeries[tri] = dt
            _note_latest(tri, dt)

    # 3. 近 24h 新报告份数（检验按 test_id/document_id 去重，检查/病理按主键/document_id 去重）
    for table, id_fields, time_fields in (
        ("labtest_item_report", ("test_id", "document_id"), ("report_time", "report_datetime")),
        ("exam_item_report", ("document_id",), ("report_time", "report_datetime")),
        ("pathology_exam_report", ("pathology_exam_id", "pathology_id", "document_id"), ("report_time", "report_datetime")),
    ):
        rpt_rows, table_status[table] = _query_batch_rows(
            engine,
            schema=schema,
            table_name=table,
            candidate_columns=(
                "institute_id",
                "patient_id",
                "visit_id",
                *id_fields,
                "report_status",
                "document_status",
                "exam_result_status",
                *time_fields,
            ),
            cases=clean_cases,
            cutoff_time_columns=time_fields,
            cutoff_dt=cutoff_recent,
        )
        for row in rpt_rows:
            tri = _row_tri(row)
            if tri is None or _is_inactive(row):
                continue
            dt = _first_time(row, time_fields)
            if dt is None or dt > now_dt:
                continue
            _note_latest(tri, dt)
            if dt >= cutoff_recent:
                dedup = next(
                    (str(row.get(f) or "").strip() for f in id_fields if str(row.get(f) or "").strip()),
                    dt.isoformat(),
                )
                recent_reports[tri].add(f"{table}:{dedup}")

    # 4. 近 24h 新会诊记录
    consult_time_fields = ("consultation_time", "record_time", "submit_datetime")
    consult_rows, table_status["consultation_record"] = _query_batch_rows(
        engine,
        schema=schema,
        table_name="consultation_record",
        candidate_columns=(
            "institute_id",
            "patient_id",
            "visit_id",
            "document_status",
            *consult_time_fields,
        ),
        cases=clean_cases,
        cutoff_time_columns=consult_time_fields,
        cutoff_dt=cutoff_recent,
    )
    for row in consult_rows:
        tri = _row_tri(row)
        if tri is None or _is_inactive(row):
            continue
        dt = _first_time(row, consult_time_fields)
        if dt is None or dt > now_dt:
            continue
        _note_latest(tri, dt)
        if dt >= cutoff_recent:
            recent_consults[tri] += 1

    # 5. 近 24h 危急值记录（对齐 cdm.py 真实列 record_datetime）
    critical_time_fields = ("record_datetime", "report_time", "record_time", "submit_datetime")
    crit_rows, table_status["crisis_value_record"] = _query_batch_rows(
        engine,
        schema=schema,
        table_name="crisis_value_record",
        candidate_columns=(
            "institute_id",
            "patient_id",
            "visit_id",
            "document_status",
            *critical_time_fields,
        ),
        cases=clean_cases,
        cutoff_time_columns=critical_time_fields,
        cutoff_dt=cutoff_recent,
    )
    for row in crit_rows:
        tri = _row_tri(row)
        if tri is None or _is_inactive(row):
            continue
        dt = _first_time(row, critical_time_fields)
        if dt is None or dt > now_dt:
            continue
        _note_latest(tri, dt)
        if dt >= cutoff_recent:
            recent_criticals[tri] += 1

    succeeded = [tbl for tbl, st in table_status.items() if st == "ok"]
    failed = [tbl for tbl, st in table_status.items() if st == "error"]
    missing = [tbl for tbl, st in table_status.items() if st == "missing"]
    unavailable_labels = tuple(
        _TABLE_DISPLAY_LABELS.get(tbl, tbl) for tbl in (*failed, *missing)
    )
    failed_labels = tuple(_TABLE_DISPLAY_LABELS.get(tbl, tbl) for tbl in failed)

    if not succeeded:
        overall_status: SignalOverallStatus = "unavailable"
    elif failed or missing:
        overall_status = "partial"
    else:
        overall_status = "ok"

    report_tables = ("labtest_item_report", "exam_item_report", "pathology_exam_report")
    post_op_tables = ("surgery_record", "anesthesia_record")

    admission_ok = table_status.get("inpat_registration") == "ok"
    post_op_all_ok = all(table_status.get(t) == "ok" for t in post_op_tables)
    post_op_any_ok = any(table_status.get(t) == "ok" for t in post_op_tables)
    report_all_ok = all(table_status.get(t) == "ok" for t in report_tables)
    report_any_ok = any(table_status.get(t) == "ok" for t in report_tables)
    consult_ok = table_status.get("consultation_record") == "ok"
    critical_ok = table_status.get("crisis_value_record") == "ok"

    has_any_report = any(len(recent_reports.get(tri, ())) > 0 for tri in clean_cases)
    has_any_post_op = any(tri in surgeries for tri in clean_cases)

    # 统一规则：缺表、无权限(missing)与查询失败(error)均视作来源不可用，绝不伪造 0 值
    metric_availability: dict[str, bool] = {
        "admission": admission_ok,
        "post_op": post_op_all_ok or (post_op_any_ok and has_any_post_op),
        "new_report": report_all_ok or (report_any_ok and has_any_report),
        "new_consultation": consult_ok,
        "new_critical": critical_ok,
    }

    signals: dict[str, dict[str, Any]] = {}
    for tri in clean_cases:
        iid, pid, vid = tri
        admit = admissions.get(tri)
        op = surgeries.get(tri)
        rpt_count = len(recent_reports.get(tri, ()))
        if not report_any_ok or (not report_all_ok and rpt_count == 0):
            new_report_val: int | None = None
        else:
            new_report_val = rpt_count
        signals[build_overview_case_key(iid, pid, vid)] = {
            "admission_days": max(1, (now_dt.date() - admit.date()).days + 1) if admit else None,
            "post_op_days": max(0, (now_dt.date() - op.date()).days) if op else None,
            "new_report_count": new_report_val,
            "new_consultation_count": recent_consults.get(tri, 0) if consult_ok else None,
            "new_critical_count": recent_criticals.get(tri, 0) if critical_ok else None,
            "latest_data_time": latest_times[tri].isoformat(timespec="seconds") if tri in latest_times else None,
        }
    return InpatientBatchSignalResult(
        signals=signals,
        signal_status=overall_status,
        unavailable_sources=unavailable_labels,
        failed_sources=failed_labels,
        metric_availability=metric_availability,
    )


def collect_inpatient_batch_signals(
    *,
    engine: Any,
    cases: Sequence[tuple[str, str, str]],
    now: datetime | None = None,
    lookback_hours: int = 24,
) -> dict[str, dict[str, Any]]:
    """对已鉴权的在院三坐标批量计算轻量信号（兼容返回纯 dict）。"""
    return collect_inpatient_batch_signals_with_status(
        engine=engine,
        cases=cases,
        now=now,
        lookback_hours=lookback_hours,
    ).signals
