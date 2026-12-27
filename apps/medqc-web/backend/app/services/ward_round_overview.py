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
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Mapping, Sequence

from sqlalchemy import bindparam, text as sql_text

from .clinical_read import (
    clinical_query,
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
    return datetime.now(_SHANGHAI_TZ).replace(tzinfo=None, microsecond=0)


def build_overview_case_key(institute_id: str, patient_id: str, visit_id: str) -> str:
    return f"{institute_id.strip()}||{patient_id.strip()}||{visit_id.strip()}"


def _query_batch_rows(
    engine: Any,
    *,
    schema: str,
    table_name: str,
    candidate_columns: Sequence[str],
    visit_ids: Sequence[str],
) -> list[dict[str, Any]]:
    """按 visit_id 列表执行单次只读批量查询；列缺失或权限不足时安全降级为空列表。"""
    if not visit_ids or engine is None:
        return []
    is_pg = getattr(getattr(engine, "dialect", None), "name", "") == "postgresql"
    try:
        cols = (
            filter_pg_readable_columns(engine, table_name, list(candidate_columns), schema=schema)
            if is_pg
            else list(candidate_columns)
        )
    except Exception as exc:
        if is_pg_privilege_or_missing_error(exc):
            return []
        logger.debug("inpatient-signals column inspect skipped table=%s err=%s", table_name, type(exc).__name__)
        return []
    required = {"institute_id", "patient_id", "visit_id"}
    if not required.issubset(set(cols)):
        return []
    col_sql = ", ".join(cols)
    table_sql = clinical_table_sql(table_name, schema=schema) if is_pg else table_name
    stmt = sql_text(
        f"SELECT {col_sql} FROM {table_sql} WHERE visit_id IN :visit_ids"
    ).bindparams(bindparam("visit_ids", expanding=True))
    try:
        with engine.connect() as conn:
            result = conn.execute(stmt, {"visit_ids": list(visit_ids)})
            return [dict(row._mapping) for row in result]
    except Exception as exc:
        if is_pg_privilege_or_missing_error(exc):
            return []
        logger.debug("inpatient-signals batch query skipped table=%s err=%s", table_name, type(exc).__name__)
        return []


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


def collect_inpatient_batch_signals(
    *,
    engine: Any,
    cases: Sequence[tuple[str, str, str]],
    now: datetime | None = None,
    lookback_hours: int = 24,
) -> dict[str, dict[str, Any]]:
    """对已鉴权的在院三坐标批量计算轻量信号（0 LLM）。"""
    clean_cases: list[tuple[str, str, str]] = []
    allowed_set: set[tuple[str, str, str]] = set()
    for iid, pid, vid in cases[:MAX_OVERVIEW_BATCH_SIZE]:
        tri = (iid.strip(), pid.strip(), vid.strip())
        if not all(tri) or tri in allowed_set:
            continue
        allowed_set.add(tri)
        clean_cases.append(tri)

    if not clean_cases:
        return {}

    now_dt = now or _hospital_now()
    cutoff_recent = now_dt - timedelta(hours=max(1, lookback_hours))
    visit_ids = list(dict.fromkeys(vid for _, _, vid in clean_cases))
    schema = clinical_read_schema()

    admissions: dict[tuple[str, str, str], datetime] = {}
    surgeries: dict[tuple[str, str, str], datetime] = {}
    recent_reports: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    recent_consults: dict[tuple[str, str, str], int] = defaultdict(int)
    recent_criticals: dict[tuple[str, str, str], int] = defaultdict(int)
    latest_times: dict[tuple[str, str, str], datetime] = {}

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
    for row in _query_batch_rows(
        engine,
        schema=schema,
        table_name="inpat_registration",
        candidate_columns=("institute_id", "patient_id", "visit_id", "admission_datetime", "admission_time"),
        visit_ids=visit_ids,
    ):
        tri = _row_tri(row)
        if tri is None:
            continue
        dt = _first_time(row, ("admission_datetime", "admission_time"))
        if dt is not None and dt <= now_dt:
            if tri not in admissions or dt < admissions[tri]:
                admissions[tri] = dt

    # 2. 最新有效手术时间（可选表，无权或空表安全降级）
    for table, fields in (
        (
            "surgery_record",
            (
                "surgery_end_time",
                "operation_end_time",
                "surgery_start_time",
                "operation_start_time",
                "surgery_datetime",
                "operation_datetime",
            ),
        ),
        (
            "anesthesia_record",
            ("anesthesia_end_time", "anesthesia_start_time", "anesthesia_datetime"),
        ),
    ):
        for row in _query_batch_rows(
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
            visit_ids=visit_ids,
        ):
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

    # 3. 近 24h 新报告份数（检验按 test_id/report_time 去重，检查/病理按 document_id 去重）
    for table, id_field, time_fields in (
        ("labtest_item_report", "test_id", ("report_time", "report_datetime")),
        ("exam_item_report", "document_id", ("report_time", "report_datetime")),
        ("pathology_exam_report", "document_id", ("report_time", "report_datetime")),
    ):
        for row in _query_batch_rows(
            engine,
            schema=schema,
            table_name=table,
            candidate_columns=(
                "institute_id",
                "patient_id",
                "visit_id",
                id_field,
                "document_id",
                "report_status",
                "document_status",
                "exam_result_status",
                *time_fields,
            ),
            visit_ids=visit_ids,
        ):
            tri = _row_tri(row)
            if tri is None or _is_inactive(row):
                continue
            dt = _first_time(row, time_fields)
            if dt is None or dt > now_dt:
                continue
            _note_latest(tri, dt)
            if dt >= cutoff_recent:
                dedup = str(row.get(id_field) or row.get("document_id") or dt.isoformat()).strip()
                recent_reports[tri].add(f"{table}:{dedup}")

    # 4. 近 24h 新会诊记录
    for row in _query_batch_rows(
        engine,
        schema=schema,
        table_name="consultation_record",
        candidate_columns=(
            "institute_id",
            "patient_id",
            "visit_id",
            "document_status",
            "consultation_time",
            "record_time",
            "submit_datetime",
        ),
        visit_ids=visit_ids,
    ):
        tri = _row_tri(row)
        if tri is None or _is_inactive(row):
            continue
        dt = _first_time(row, ("consultation_time", "record_time", "submit_datetime"))
        if dt is None or dt > now_dt:
            continue
        _note_latest(tri, dt)
        if dt >= cutoff_recent:
            recent_consults[tri] += 1

    # 5. 近 24h 危急值记录
    for row in _query_batch_rows(
        engine,
        schema=schema,
        table_name="crisis_value_record",
        candidate_columns=(
            "institute_id",
            "patient_id",
            "visit_id",
            "document_status",
            "report_time",
            "record_time",
            "submit_datetime",
        ),
        visit_ids=visit_ids,
    ):
        tri = _row_tri(row)
        if tri is None or _is_inactive(row):
            continue
        dt = _first_time(row, ("report_time", "record_time", "submit_datetime"))
        if dt is None or dt > now_dt:
            continue
        _note_latest(tri, dt)
        if dt >= cutoff_recent:
            recent_criticals[tri] += 1

    signals: dict[str, dict[str, Any]] = {}
    for tri in clean_cases:
        iid, pid, vid = tri
        admit = admissions.get(tri)
        op = surgeries.get(tri)
        signals[build_overview_case_key(iid, pid, vid)] = {
            "admission_days": max(1, (now_dt.date() - admit.date()).days + 1) if admit else None,
            "post_op_days": max(0, (now_dt.date() - op.date()).days) if op else None,
            "new_report_count": len(recent_reports.get(tri, ())),
            "new_consultation_count": recent_consults.get(tri, 0),
            "new_critical_count": recent_criticals.get(tri, 0),
            "latest_data_time": latest_times[tri].isoformat(timespec="seconds") if tri in latest_times else None,
        }
    return signals
