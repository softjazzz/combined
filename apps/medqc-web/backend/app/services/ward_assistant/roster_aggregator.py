"""AI 管床助手 V1.1 全量在院 SQL 下推聚合与单患者双时间戳新动态服务（0 LLM）。

核心设计原则：
1. 突破 20 例限制：按授权范围（DoctorCaseScope / DepartmentCaseScope / 机构范围）查询全量在院患者，
   安全上限 `MAX_ROSTER_CAP = 200`，超限诚实返回 `truncated=True, total_authorized=N, cap=200`。
2. SQL 侧 `GROUP BY (institute_id, patient_id, visit_id)` 下推聚合 7 张临床动态/手术表，
   严禁将明细行拉回 Python 内存循环。
3. 双时间戳防漏看：过滤谓词使用 `COALESCE(update_time, submit_datetime, report_time, record_time) >= window_start`
   （动态探测可读列），展示与排序始终使用临床时间；同步晚于临床 > 2h 标 `is_late_sync=True`。
4. 严格沿用 PR #283 R3 三态 `ok | missing | error` 分源独立降级：不可用来源指标返回 `None` 与
   `metric_availability[k]=False`，绝不伪造 0。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any, Literal, Mapping, Sequence

from sqlalchemy import inspect as sa_inspect, text as sql_text

from ...database import clinical_connection
from ...database.connection import engine as app_engine
from ..clinical_read import (
    clinical_read_schema,
    clinical_table_sql,
    filter_pg_readable_columns,
    is_pg_privilege_or_missing_error,
)
from ..doctor_case_scope import DepartmentCaseScope, DoctorCaseScope, is_department_case_scope
from ..luxian_0609.basic_timeliness_facts import parse_authoritative_datetime as parse_time
from ..ward_round_overview import build_overview_case_key
from .access import build_case_authorizer
from .state_store import (
    get_global_watermark,
    hospital_today,
    list_todos,
    load_patient_states_map,
)

logger = logging.getLogger(__name__)

MAX_ROSTER_CAP = 200
_FILTER_SCAN_SAFETY_CAP = 5000
LATE_SYNC_THRESHOLD_HOURS = 2.0
_TRI_KEY_CHUNK_SIZE = 100
_SHANGHAI_TZ = timezone(timedelta(hours=8))
_DIAG_NO_RE = re.compile(r"^第?\s*(\d+)\s*$")
_MAIN_DIAG_EXPLICIT_TEXT_FLAGS = frozenset({"主", "主要", "主诊断", "main", "primary"})
_MAIN_DIAG_RAW_VENDOR_FLAGS = frozenset({"1", "y", "yes", "true", "t", "是"})
_SECONDARY_DIAG_TOKENS = (
    "次诊断",
    "次要",
    "次级",
    "副诊断",
    "附加",
    "其他",
    "其它",
    "伴随",
    "并发症",
    "合并",
    "辅助",
    "secondary",
    "other",
)
UNCONFIRMED_MAIN_DIAGNOSIS_LABEL = "主诊断待核实"

_INACTIVE_STATUSES = (
    "已撤销",
    "撤销",
    "作废",
    "已作废",
    "取消",
    "已取消",
    "草稿",
    "未审核",
    "未发布",
)
_INACTIVE_SQL_LIST = ", ".join(f"'{s}'" for s in _INACTIVE_STATUSES)
_REVISED_STATUS_TOKENS = ("修订", "更正", "重发", "修改", "修正", "补发")
_BED_NUM_RE = re.compile(r"(\d+)")

TableQueryStatus = Literal["ok", "missing", "error"]
SignalOverallStatus = Literal["ok", "partial", "unavailable"]

TABLE_DISPLAY_LABELS: dict[str, str] = {
    "inpat_registration": "住院登记",
    "surgery_record": "手术记录",
    "anesthesia_record": "麻醉记录",
    "labtest_item_report": "检验报告",
    "exam_item_report": "检查报告",
    "pathology_exam_report": "病理报告",
    "consultation_record": "会诊记录",
    "crisis_value_record": "危急值记录",
}

_STATUS_COLUMNS = (
    "document_status",
    "report_status",
    "exam_result_status",
    "surgery_status",
    "status",
)
_SYNC_TIME_CANDIDATES = (
    "update_time",
    "last_modified_datetime",
    "submit_datetime",
)
_KNOWN_PG_TIMESTAMPTZ_COLS = frozenset(
    {
        "consultation_time",
        "record_time",
        "surgery_begin_time",
        "surgery_end_time",
        "shift_time",
        "death_datetime",
    }
)


@dataclass(frozen=True)
class RosterSignalResult:
    signals: dict[str, dict[str, Any]]
    signal_status: SignalOverallStatus
    unavailable_sources: tuple[str, ...]
    failed_sources: tuple[str, ...]
    metric_availability: dict[str, bool]
    table_status: dict[str, TableQueryStatus]


def _hospital_now_naive() -> datetime:
    from ..clinical_demo_ward.clock import effective_hospital_now_naive

    return effective_hospital_now_naive()


def _as_naive_hospital(dt: datetime | None) -> datetime:
    if dt is None:
        return _hospital_now_naive()
    if dt.tzinfo is not None:
        return dt.astimezone(_SHANGHAI_TZ).replace(tzinfo=None, microsecond=0)
    return dt.replace(microsecond=0)


def _active_clinical_engine(explicit_engine: Any = None) -> Any:
    if explicit_engine is not None:
        return explicit_engine
    from ..clinical_demo_ward.clock import DEMO_SOURCE_IDS
    selection = clinical_connection.current_selection()
    selection_id = (
        str(selection.get("id") or "").strip().lower()
        if isinstance(selection, Mapping)
        else ""
    )
    if selection_id in DEMO_SOURCE_IDS:
        return clinical_connection.get_engine()
    if selection_id == "independent_cdm":
        try:
            return clinical_connection.get_engine()
        except Exception as exc:
            logger.warning(
                "ward_assistant_independent_cdm_engine_unavailable err=%s",
                type(exc).__name__,
            )
            return None
    if selection_id == "legacy_pg":
        return app_engine
    if clinical_connection.configured():
        try:
            return clinical_connection.get_engine()
        except Exception as exc:
            logger.warning(
                "ward_assistant_configured_cdm_engine_unavailable err=%s",
                type(exc).__name__,
            )
            return None
    return app_engine


def _probe_readable_columns(
    conn: Any,
    *,
    is_pg: bool,
    schema: str | None,
    table_name: str,
    candidate_columns: Sequence[str],
) -> list[str] | None:
    """探测表是否存在及可读列；表缺失或无权返回 None。"""
    if is_pg:
        cols = filter_pg_readable_columns(
            conn, schema or "public", table_name, candidate_columns
        )
        return cols if cols else None
    inspector = sa_inspect(conn)
    if not inspector.has_table(table_name):
        return None
    existing = {c["name"] for c in inspector.get_columns(table_name)}
    return [c for c in dict.fromkeys(candidate_columns) if c in existing]


def _table_sql(table_name: str, *, is_pg: bool) -> str:
    return clinical_table_sql(table_name) if is_pg else table_name


def _sqlite_ts_expr(col: str) -> str:
    return f"NULLIF(replace(substr(trim(CAST({col} AS TEXT)), 1, 19), 'T', ' '), '')"


def _probe_pg_tz_columns(
    conn: Any,
    *,
    is_pg: bool,
    schema: str | None,
    table_name: str,
    columns: Sequence[str],
) -> set[str]:
    """在 PostgreSQL 上探测哪些时间列为 timestamp with time zone，用于统一转为东八区 timestamp。"""
    if not is_pg or not columns:
        return set()
    target_schema = (schema or "public").strip()
    try:
        with conn.begin_nested():
            rows = conn.execute(
                sql_text(
                    """
                    SELECT a.attname, format_type(a.atttypid, a.atttypmod) AS pg_type
                    FROM pg_attribute a
                    JOIN pg_class c ON c.oid = a.attrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = :schema
                      AND c.relname = :table
                      AND a.attnum > 0
                      AND NOT a.attisdropped
                    """
                ),
                {"schema": target_schema, "table": table_name},
            ).mappings().all()
            if rows:
                col_set = set(columns)
                return {
                    str(r["attname"])
                    for r in rows
                    if str(r["attname"]) in col_set
                    and "with time zone" in str(r["pg_type"] or "").lower()
                }
    except Exception:
        pass
    return {c for c in columns if c in _KNOWN_PG_TIMESTAMPTZ_COLS}


def _time_col_expr(col: str, *, is_pg: bool, tz_cols: set[str] | frozenset[str] = frozenset()) -> str:
    """将单列时间表达式统一归一化为东八区无时区口径，避免 PG timestamp/timestamptz 混用 8h 漂移。"""
    if is_pg:
        if col in tz_cols:
            return f"({col} AT TIME ZONE 'Asia/Shanghai')"
        return f"CAST({col} AS TIMESTAMP)"
    return _sqlite_ts_expr(col)


def _coalesce_time_expr(
    cols: Sequence[str],
    *,
    is_pg: bool,
    tz_cols: set[str] | frozenset[str] = frozenset(),
) -> str:
    if not cols:
        return "NULL"
    exprs = [_time_col_expr(c, is_pg=is_pg, tz_cols=tz_cols) for c in cols]
    return exprs[0] if len(exprs) == 1 else f"COALESCE({', '.join(exprs)})"


def _any_time_ge_expr(
    cols: Sequence[str],
    *,
    param_name: str,
    is_pg: bool,
    tz_cols: set[str] | frozenset[str] = frozenset(),
) -> str:
    """只要任一同步时间列或临床时间列 >= window_start 即命中，避免过期 update_time 漏掉当日新报告。"""
    parts = [
        f"({_time_col_expr(c, is_pg=is_pg, tz_cols=tz_cols)}) >= :{param_name}"
        for c in cols
    ]
    return "(" + " OR ".join(parts) + ")"


def _inactive_filter_clauses(avail_cols: Sequence[str], *, alias: str = "") -> list[str]:
    prefix = f"{alias}." if alias else ""
    clauses: list[str] = []
    for col in _STATUS_COLUMNS:
        if col in avail_cols:
            clauses.append(
                f"COALESCE(TRIM(CAST({prefix}{col} AS TEXT)), '') NOT IN ({_INACTIVE_SQL_LIST})"
            )
    return clauses


def _build_tri_key_where(
    chunk: Sequence[tuple[str, str, str]],
    *,
    alias: str = "",
) -> tuple[str, dict[str, Any]]:
    prefix = f"{alias}." if alias else ""
    parts: list[str] = []
    params: dict[str, Any] = {}
    for idx, (iid, pid, vid) in enumerate(chunk):
        parts.append(
            f"({prefix}institute_id = :i_{idx} AND {prefix}patient_id = :p_{idx} AND {prefix}visit_id = :v_{idx})"
        )
        params[f"i_{idx}"] = iid
        params[f"p_{idx}"] = pid
        params[f"v_{idx}"] = vid
    return "(" + " OR ".join(parts) + ")", params


def _normalize_dept_py(value: str | None) -> str:
    s = str(value or "").replace("\u3000", " ").replace("\t", " ").strip()
    return s.replace("(", "（").replace(")", "）")


def _sql_normalize_dept_expr(col_sql: str) -> str:
    return (
        f"REPLACE(REPLACE(TRIM(REPLACE(CAST({col_sql} AS TEXT), '\u3000', ' ')), '(', '（'), ')', '）')"
    )


def _bed_sort_key(bed_no: str) -> tuple[int, int, str]:
    clean = str(bed_no or "").strip()
    if not clean:
        return (1, 999999, "")
    m = _BED_NUM_RE.search(clean)
    return (0, int(m.group(1)) if m else 999998, clean)


# ==================== 1. 突破 20 例：授权在院全量查询 ====================


def query_authorized_inpatients(
    *,
    engine: Any,
    case_scope: DepartmentCaseScope | DoctorCaseScope | None,
    institute_id: str | None = None,
    max_cap: int | None = MAX_ROSTER_CAP,
    restrict_case_refs: Sequence[tuple[str, str, str]] | None = None,
) -> tuple[list[dict[str, Any]], int, bool, TableQueryStatus]:
    """从临床数据源按授权范围 SQL 下推查询在院患者全量，左连 admission_record.bed_no。

    返回 `(patients[:max_cap], total_authorized, truncated, inpat_registration_status)`。
    """
    if isinstance(case_scope, DoctorCaseScope) and not case_scope.case_refs:
        return [], 0, False, "ok"
    if engine is None:
        return [], 0, False, "error"

    restricted_tris: list[tuple[str, str, str]] | None = None
    if restrict_case_refs is not None:
        seen_r: set[tuple[str, str, str]] = set()
        restricted_tris = []
        allowed_doc_refs = (
            set(case_scope.case_refs)
            if isinstance(case_scope, DoctorCaseScope)
            else None
        )
        for iid_r, pid_r, vid_r in restrict_case_refs:
            tri = (str(iid_r or "").strip(), str(pid_r or "").strip(), str(vid_r or "").strip())
            if not all(tri) or tri in seen_r:
                continue
            if allowed_doc_refs is not None and tri not in allowed_doc_refs:
                continue
            if institute_id and str(institute_id).strip() and tri[0] != str(institute_id).strip():
                continue
            seen_r.add(tri)
            restricted_tris.append(tri)
        if not restricted_tris:
            return [], 0, False, "ok"

    effective_cap = max_cap if (max_cap is not None and max_cap > 0) else _FILTER_SCAN_SAFETY_CAP
    is_pg = getattr(getattr(engine, "dialect", None), "name", "") == "postgresql"
    schema = clinical_read_schema()

    reg_candidates = (
        "institute_id",
        "patient_id",
        "visit_id",
        "name",
        "sex",
        "age",
        "age_year",
        "age_month",
        "inpat_no",
        "mr_no",
        "admission_dept_name",
        "discharge_dept_name",
        "admission_datetime",
        "admission_time",
        "discharge_datetime",
        "discharge_time",
        "bed_no",
    )
    adm_candidates = (
        "institute_id",
        "patient_id",
        "visit_id",
        "bed_no",
        "dept_name",
        "attending_physician_sign",
        "name",
        "sex",
        "age",
        "inpat_no",
        "mr_no",
        "admission_datetime",
        "document_status",
    )

    try:
        with engine.connect() as conn:
            reg_cols = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="inpat_registration",
                candidate_columns=reg_candidates,
            )
            if not reg_cols or not {"institute_id", "patient_id", "visit_id"}.issubset(reg_cols):
                # 兼容仅部分表存在的场景（如 R3 反例）：若 DoctorCaseScope 有显式三坐标，保留空骨架并标记 missing
                if isinstance(case_scope, DoctorCaseScope) and case_scope.case_refs:
                    source_refs = restricted_tris if restricted_tris is not None else list(case_scope.case_refs)
                    total = len(source_refs)
                    capped = source_refs[:effective_cap]
                    stubs = [
                        {
                            "institute_id": iid,
                            "patient_id": pid,
                            "visit_id": vid,
                            "name": "",
                            "sex": "",
                            "age": "",
                            "inpat_no": "",
                            "mr_no": "",
                            "department": case_scope.department,
                            "bed_no": "",
                            "attending_doctor": case_scope.doctor_name,
                            "admission_datetime": None,
                        }
                        for iid, pid, vid in capped
                    ]
                    return stubs, total, total > effective_cap, "missing"
                return [], 0, False, "missing"

            adm_cols = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="admission_record",
                candidate_columns=adm_candidates,
            )
            has_adm = bool(
                adm_cols and {"institute_id", "patient_id", "visit_id"}.issubset(adm_cols)
            )

            reg_table = _table_sql("inpat_registration", is_pg=is_pg)
            adm_join_sql = ""
            adm_select_parts: list[str] = []
            if has_adm and adm_cols is not None:
                adm_table = _table_sql("admission_record", is_pg=is_pg)
                adm_agg_cols = ["institute_id", "patient_id", "visit_id"]
                for col, alias_col in (
                    ("bed_no", "adm_bed_no"),
                    ("dept_name", "adm_dept_name"),
                    ("attending_physician_sign", "adm_attending_doctor"),
                    ("name", "adm_name"),
                    ("sex", "adm_sex"),
                    ("age", "adm_age"),
                    ("inpat_no", "adm_inpat_no"),
                    ("mr_no", "adm_mr_no"),
                    ("admission_datetime", "adm_admission_datetime"),
                ):
                    if col in adm_cols:
                        adm_agg_cols.append(f"MAX(NULLIF(TRIM(CAST({col} AS TEXT)), '')) AS {alias_col}")
                        adm_select_parts.append(f"adm.{alias_col}")
                adm_where_parts = _inactive_filter_clauses(adm_cols)
                adm_where_sql = f" WHERE {' AND '.join(adm_where_parts)}" if adm_where_parts else ""
                adm_subquery = (
                    f"(SELECT {', '.join(adm_agg_cols)} FROM {adm_table}{adm_where_sql} "
                    "GROUP BY institute_id, patient_id, visit_id) adm"
                )
                adm_join_sql = (
                    f" LEFT JOIN {adm_subquery} "
                    "ON adm.institute_id = r.institute_id "
                    "AND adm.patient_id = r.patient_id "
                    "AND adm.visit_id = r.visit_id"
                )

            where_clauses: list[str] = []
            params: dict[str, Any] = {}

            # 仅在院患者：排除已有出院时间的记录
            for dis_col in ("discharge_datetime", "discharge_time"):
                if dis_col in reg_cols:
                    where_clauses.append(
                        f"(r.{dis_col} IS NULL OR TRIM(CAST(r.{dis_col} AS TEXT)) = '')"
                    )

            if isinstance(case_scope, DoctorCaseScope):
                where_clauses.append("r.institute_id = :scope_inst")
                params["scope_inst"] = case_scope.institute_id
                target_refs = restricted_tris if restricted_tris is not None else list(case_scope.case_refs)
                ref_chunks = [
                    target_refs[i : i + _TRI_KEY_CHUNK_SIZE]
                    for i in range(0, len(target_refs), _TRI_KEY_CHUNK_SIZE)
                ]
            elif is_department_case_scope(case_scope) and case_scope is not None:
                where_clauses.append("r.institute_id = :scope_inst")
                params["scope_inst"] = case_scope.institute_id
                dept_candidates = [
                    f"NULLIF(TRIM(CAST(r.{c} AS TEXT)), '')"
                    for c in ("discharge_dept_name", "admission_dept_name")
                    if c in reg_cols
                ]
                if has_adm and adm_cols and "dept_name" in adm_cols:
                    dept_candidates.append("NULLIF(TRIM(CAST(adm.adm_dept_name AS TEXT)), '')")
                if not dept_candidates:
                    # fail-closed：科室归属列全部不可读时严禁去掉科室 WHERE 退化为全院查询
                    return [], 0, False, "missing"
                dept_coalesce = (
                    dept_candidates[0]
                    if len(dept_candidates) == 1
                    else f"COALESCE({', '.join(dept_candidates)})"
                )
                where_clauses.append(f"{_sql_normalize_dept_expr(dept_coalesce)} = :scope_dept")
                params["scope_dept"] = case_scope.normalized_department()
                ref_chunks = (
                    [
                        restricted_tris[i : i + _TRI_KEY_CHUNK_SIZE]
                        for i in range(0, len(restricted_tris), _TRI_KEY_CHUNK_SIZE)
                    ]
                    if restricted_tris is not None
                    else None
                )
            else:
                if institute_id and str(institute_id).strip():
                    where_clauses.append("r.institute_id = :scope_inst")
                    params["scope_inst"] = str(institute_id).strip()
                ref_chunks = (
                    [
                        restricted_tris[i : i + _TRI_KEY_CHUNK_SIZE]
                        for i in range(0, len(restricted_tris), _TRI_KEY_CHUNK_SIZE)
                    ]
                    if restricted_tris is not None
                    else None
                )

            reg_select_parts = [f"r.{c} AS reg_{c}" for c in reg_cols]
            select_sql = ", ".join(reg_select_parts + adm_select_parts)

            admit_order_col = (
                "r.admission_datetime"
                if "admission_datetime" in reg_cols
                else ("r.admission_time" if "admission_time" in reg_cols else "r.visit_id")
            )
            order_sql = f"ORDER BY {admit_order_col} DESC, r.patient_id ASC, r.visit_id ASC"

            if ref_chunks is not None:
                collected: list[dict[str, Any]] = []
                seen_tris: set[tuple[str, str, str]] = set()
                for chunk in ref_chunks:
                    tri_sql, tri_params = _build_tri_key_where(chunk, alias="r")
                    full_where = " AND ".join([*where_clauses, tri_sql])
                    stmt = sql_text(
                        f"SELECT {select_sql} FROM {reg_table} r{adm_join_sql} "
                        f"WHERE {full_where} {order_sql}"
                    )
                    for row in conn.execute(stmt, {**params, **tri_params}):
                        m = dict(row._mapping)
                        tri = (
                            str(m.get("reg_institute_id") or "").strip(),
                            str(m.get("reg_patient_id") or "").strip(),
                            str(m.get("reg_visit_id") or "").strip(),
                        )
                        if all(tri) and tri not in seen_tris:
                            seen_tris.add(tri)
                            collected.append(m)
                total_authorized = len(collected)
                rows_raw = collected[:effective_cap]
            else:
                where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
                count_stmt = sql_text(
                    f"SELECT COUNT(*) FROM {reg_table} r{adm_join_sql}{where_sql}"
                )
                total_authorized = int(conn.execute(count_stmt, params).scalar() or 0)
                if total_authorized == 0:
                    return [], 0, False, "ok"
                data_stmt = sql_text(
                    f"SELECT {select_sql} FROM {reg_table} r{adm_join_sql}{where_sql} "
                    f"{order_sql} LIMIT :max_cap"
                )
                rows_raw = [
                    dict(row._mapping)
                    for row in conn.execute(data_stmt, {**params, "max_cap": effective_cap})
                ]

            patients: list[dict[str, Any]] = []
            for m in rows_raw:
                iid = str(m.get("reg_institute_id") or "").strip()
                pid = str(m.get("reg_patient_id") or "").strip()
                vid = str(m.get("reg_visit_id") or "").strip()
                if not (iid and pid and vid):
                    continue
                bed_no = str(m.get("adm_bed_no") or m.get("reg_bed_no") or "").strip()
                dept = str(
                    m.get("reg_discharge_dept_name")
                    or m.get("reg_admission_dept_name")
                    or m.get("adm_dept_name")
                    or ""
                ).strip()
                name = str(m.get("reg_name") or m.get("adm_name") or "").strip()
                sex = str(m.get("reg_sex") or m.get("adm_sex") or "").strip()
                age = str(
                    m.get("reg_age")
                    or m.get("reg_age_year")
                    or m.get("adm_age")
                    or ""
                ).strip()
                inpat_no = str(m.get("reg_inpat_no") or m.get("adm_inpat_no") or "").strip()
                mr_no = str(m.get("reg_mr_no") or m.get("adm_mr_no") or "").strip()
                attending = str(m.get("adm_attending_doctor") or "").strip()
                admit_raw = (
                    m.get("reg_admission_datetime")
                    or m.get("reg_admission_time")
                    or m.get("adm_admission_datetime")
                )
                admit_dt = parse_time(admit_raw)
                patients.append(
                    {
                        "institute_id": iid,
                        "patient_id": pid,
                        "visit_id": vid,
                        "name": name,
                        "sex": sex,
                        "age": age,
                        "inpat_no": inpat_no,
                        "mr_no": mr_no,
                        "department": dept,
                        "bed_no": bed_no,
                        "attending_doctor": attending,
                        "admission_datetime": admit_dt.isoformat(timespec="seconds") if admit_dt else None,
                        "_admission_dt": admit_dt,
                    }
                )
            return patients, total_authorized, total_authorized > effective_cap, "ok"
    except Exception as exc:
        if is_pg_privilege_or_missing_error(exc):
            return [], 0, False, "missing"
        logger.warning(
            "ward_assistant_authorized_inpatients_query_failed err=%s",
            type(exc).__name__,
        )
        return [], 0, False, "error"


def _inspect_roster_coverage(
    *,
    engine: Any,
    institute_id: str | None,
    inpat_status: TableQueryStatus,
    total_authorized: int,
) -> tuple[str, str]:
    """区分真实 0 在院与现场登记表无覆盖（inpat_registration 可读但 0 行、admission_record 有数据）。"""
    if inpat_status in {"missing", "error"}:
        return (
            "registration_unavailable",
            "住院登记表（inpat_registration）当前不可用，无法确认在院患者名单。",
        )
    if total_authorized > 0 or engine is None:
        return "ok", ""
    is_pg = getattr(getattr(engine, "dialect", None), "name", "") == "postgresql"
    schema = clinical_read_schema()
    inst = str(institute_id or "").strip()
    try:
        with engine.connect() as conn:
            reg_cols = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="inpat_registration",
                candidate_columns=("institute_id", "patient_id", "visit_id"),
            )
            if not reg_cols:
                return (
                    "registration_unavailable",
                    "住院登记表（inpat_registration）当前不可用，无法确认在院患者名单。",
                )
            reg_table = _table_sql("inpat_registration", is_pg=is_pg)
            reg_params: dict[str, Any] = {}
            reg_where = ""
            if inst and "institute_id" in reg_cols:
                reg_where = " WHERE institute_id = :inst"
                reg_params["inst"] = inst
            reg_total = int(
                conn.execute(sql_text(f"SELECT COUNT(*) FROM {reg_table}{reg_where}"), reg_params).scalar()
                or 0
            )
            if reg_total > 0:
                return "ok", ""

            adm_cols = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="admission_record",
                candidate_columns=("institute_id", "patient_id", "visit_id", *_STATUS_COLUMNS),
            )
            if not adm_cols:
                return "ok", ""
            adm_table = _table_sql("admission_record", is_pg=is_pg)
            adm_clauses = _inactive_filter_clauses(adm_cols)
            adm_params: dict[str, Any] = {}
            if inst and "institute_id" in adm_cols:
                adm_clauses.append("institute_id = :inst")
                adm_params["inst"] = inst
            adm_where = f" WHERE {' AND '.join(adm_clauses)}" if adm_clauses else ""
            has_adm_row = conn.execute(
                sql_text(f"SELECT 1 FROM {adm_table}{adm_where} LIMIT 1"),
                adm_params,
            ).first()
            if has_adm_row is not None:
                return (
                    "registration_empty_with_admissions",
                    "住院登记表（inpat_registration）当前可读但为 0 行，而入院记录表存在病例数据；"
                    "当前临床源缺少权威在院登记覆盖，不可将其视为已确认 0 名在院患者，也不以缺少出院时间推断在院。",
                )
    except Exception:
        return "ok", ""
    return "ok", ""


# ==================== 2. SQL 侧 GROUP BY 下推聚合 7 表 ====================


def _aggregate_windowed_table_sql(
    engine: Any,
    *,
    schema: str | None,
    table_name: str,
    cases: Sequence[tuple[str, str, str]],
    clinical_time_cols: Sequence[str],
    dedup_id_cols: Sequence[str],
    window_start: datetime,
    now_dt: datetime,
) -> tuple[dict[tuple[str, str, str], dict[str, Any]], TableQueryStatus]:
    """在 SQL 侧以 `GROUP BY (institute_id, patient_id, visit_id)` 聚合单表计数、最新临床时间与迟到同步数。"""
    if not cases:
        return {}, "ok"
    if engine is None:
        return {}, "error"

    is_pg = getattr(getattr(engine, "dialect", None), "name", "") == "postgresql"
    candidate_columns = (
        "institute_id",
        "patient_id",
        "visit_id",
        *dedup_id_cols,
        *_STATUS_COLUMNS,
        *_SYNC_TIME_CANDIDATES,
        *clinical_time_cols,
    )

    try:
        with engine.connect() as conn:
            avail = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name=table_name,
                candidate_columns=candidate_columns,
            )
            if not avail or not {"institute_id", "patient_id", "visit_id"}.issubset(avail):
                return {}, "missing"

            avail_clinical = [c for c in clinical_time_cols if c in avail]
            avail_sync = [c for c in _SYNC_TIME_CANDIDATES if c in avail]
            effective_cols = list(dict.fromkeys([*avail_sync, *avail_clinical]))
            if not effective_cols:
                return {}, "missing"

            tz_cols = _probe_pg_tz_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name=table_name,
                columns=effective_cols,
            )
            clinical_expr = _coalesce_time_expr(
                avail_clinical or effective_cols, is_pg=is_pg, tz_cols=tz_cols
            )
            effective_expr = _coalesce_time_expr(
                effective_cols, is_pg=is_pg, tz_cols=tz_cols
            )
            sync_only_expr = (
                _coalesce_time_expr(avail_sync, is_pg=is_pg, tz_cols=tz_cols)
                if avail_sync
                else None
            )

            # 去重计数表达式
            avail_ids = [c for c in dedup_id_cols if c in avail]
            if avail_ids:
                id_parts = [f"NULLIF(TRIM(CAST({c} AS TEXT)), '')" for c in avail_ids]
                id_parts.append(f"CAST({clinical_expr} AS TEXT)")
                count_expr = f"COUNT(DISTINCT COALESCE({', '.join(id_parts)}))"
            else:
                count_expr = "COUNT(*)"

            # 迟到同步检测（同步晚于临床 > 2h；PG 两侧均已统一为东八区 timestamp）
            if sync_only_expr and avail_clinical:
                if is_pg:
                    late_cond = (
                        f"({sync_only_expr} IS NOT NULL AND {clinical_expr} IS NOT NULL "
                        f"AND EXTRACT(EPOCH FROM (({sync_only_expr}) - ({clinical_expr}))) > {int(LATE_SYNC_THRESHOLD_HOURS * 3600)})"
                    )
                else:
                    late_cond = (
                        f"({sync_only_expr} IS NOT NULL AND {clinical_expr} IS NOT NULL "
                        f"AND (julianday({sync_only_expr}) - julianday({clinical_expr})) * 24.0 > {LATE_SYNC_THRESHOLD_HOURS})"
                    )
                late_expr = f"SUM(CASE WHEN {late_cond} THEN 1 ELSE 0 END)"
            else:
                late_expr = "0"

            # 修订检测（状态含修订词，或 last_modified_datetime 晚于 submit_datetime > 5 分钟）
            rev_conds: list[str] = []
            for col in _STATUS_COLUMNS:
                if col in avail:
                    for tok in _REVISED_STATUS_TOKENS:
                        rev_conds.append(f"COALESCE(CAST({col} AS TEXT), '') LIKE '%{tok}%'")
            if "last_modified_datetime" in avail and "submit_datetime" in avail:
                mod_e = _time_col_expr("last_modified_datetime", is_pg=is_pg, tz_cols=tz_cols)
                sub_e = _time_col_expr("submit_datetime", is_pg=is_pg, tz_cols=tz_cols)
                if is_pg:
                    rev_conds.append(
                        f"({mod_e} IS NOT NULL AND {sub_e} IS NOT NULL AND EXTRACT(EPOCH FROM (({mod_e}) - ({sub_e}))) > 300)"
                    )
                else:
                    rev_conds.append(
                        f"({mod_e} IS NOT NULL AND {sub_e} IS NOT NULL AND (julianday({mod_e}) - julianday({sub_e})) * 86400.0 > 300)"
                    )
            revised_expr = (
                f"SUM(CASE WHEN ({' OR '.join(rev_conds)}) THEN 1 ELSE 0 END)"
                if rev_conds
                else "0"
            )

            max_time_selects = [
                f"MAX({_time_col_expr(col, is_pg=is_pg, tz_cols=tz_cols)}) AS max_t_{idx}"
                for idx, col in enumerate(effective_cols)
            ]

            table_sql = _table_sql(table_name, is_pg=is_pg)
            base_where = _inactive_filter_clauses(avail)
            base_where.append(
                _any_time_ge_expr(
                    effective_cols,
                    param_name="window_start",
                    is_pg=is_pg,
                    tz_cols=tz_cols,
                )
            )
            base_where.append(f"(({clinical_expr}) IS NULL OR ({clinical_expr}) <= :now_upper)")
            if is_pg:
                window_param: Any = window_start
                now_param: Any = now_dt
            else:
                window_param = window_start.strftime("%Y-%m-%d %H:%M:%S")
                now_param = now_dt.strftime("%Y-%m-%d %H:%M:%S")

            merged: dict[tuple[str, str, str], dict[str, Any]] = {}
            for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                tri_sql, tri_params = _build_tri_key_where(chunk)
                where_sql = " AND ".join([tri_sql, *base_where])
                stmt = sql_text(
                    f"SELECT institute_id, patient_id, visit_id, "
                    f"{count_expr} AS item_count, "
                    f"MAX({clinical_expr}) AS latest_clinical_time, "
                    f"MAX({effective_expr}) AS latest_sync_time, "
                    f"{', '.join(max_time_selects)}, "
                    f"{late_expr} AS late_sync_count, "
                    f"{revised_expr} AS revised_count "
                    f"FROM {table_sql} "
                    f"WHERE {where_sql} "
                    f"GROUP BY institute_id, patient_id, visit_id"
                )
                rows = conn.execute(
                    stmt,
                    {**tri_params, "window_start": window_param, "now_upper": now_param},
                )
                for row in rows:
                    m = row._mapping
                    tri = (
                        str(m["institute_id"] or "").strip(),
                        str(m["patient_id"] or "").strip(),
                        str(m["visit_id"] or "").strip(),
                    )
                    visible_candidates = [
                        dt
                        for idx in range(len(effective_cols))
                        if (dt := parse_time(m[f"max_t_{idx}"])) is not None
                    ]
                    latest_clinical = parse_time(m["latest_clinical_time"])
                    latest_sync = parse_time(m["latest_sync_time"])
                    if latest_clinical is not None:
                        visible_candidates.append(latest_clinical)
                    if latest_sync is not None:
                        visible_candidates.append(latest_sync)
                    latest_visible = max(visible_candidates) if visible_candidates else None
                    merged[tri] = {
                        "count": int(m["item_count"] or 0),
                        "latest_clinical_time": latest_clinical,
                        "latest_sync_time": latest_sync,
                        "latest_visible_time": latest_visible,
                        "late_sync_count": int(m["late_sync_count"] or 0),
                        "revised_count": int(m["revised_count"] or 0),
                    }
            return merged, "ok"
    except Exception as exc:
        if is_pg_privilege_or_missing_error(exc):
            return {}, "missing"
        if isinstance(exc, (TypeError, AttributeError, ValueError)):
            raise
        logger.warning(
            "ward_assistant_sql_group_by_failed table=%s err=%s",
            table_name,
            type(exc).__name__,
        )
        return {}, "error"


def _aggregate_latest_surgery_sql(
    engine: Any,
    *,
    schema: str | None,
    table_name: str,
    cases: Sequence[tuple[str, str, str]],
    surgery_time_cols: Sequence[str],
    now_dt: datetime,
) -> tuple[dict[tuple[str, str, str], datetime], TableQueryStatus]:
    """在 SQL 侧以 `GROUP BY (institute_id, patient_id, visit_id)` 计算每患者最新有效手术/麻醉时间。"""
    if not cases:
        return {}, "ok"
    if engine is None:
        return {}, "error"

    is_pg = getattr(getattr(engine, "dialect", None), "name", "") == "postgresql"
    candidate_columns = (
        "institute_id",
        "patient_id",
        "visit_id",
        *_STATUS_COLUMNS,
        *surgery_time_cols,
    )

    try:
        with engine.connect() as conn:
            avail = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name=table_name,
                candidate_columns=candidate_columns,
            )
            if not avail or not {"institute_id", "patient_id", "visit_id"}.issubset(avail):
                return {}, "missing"
            avail_times = [c for c in surgery_time_cols if c in avail]
            if not avail_times:
                return {}, "missing"

            tz_cols = _probe_pg_tz_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name=table_name,
                columns=avail_times,
            )
            time_expr = _coalesce_time_expr(avail_times, is_pg=is_pg, tz_cols=tz_cols)
            table_sql = _table_sql(table_name, is_pg=is_pg)
            base_where = _inactive_filter_clauses(avail)
            base_where.append(f"({time_expr}) IS NOT NULL")
            base_where.append(f"({time_expr}) <= :now_upper")
            now_param: Any = now_dt if is_pg else now_dt.strftime("%Y-%m-%d %H:%M:%S")

            merged: dict[tuple[str, str, str], datetime] = {}
            for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                tri_sql, tri_params = _build_tri_key_where(chunk)
                where_sql = " AND ".join([tri_sql, *base_where])
                stmt = sql_text(
                    f"SELECT institute_id, patient_id, visit_id, "
                    f"MAX({time_expr}) AS latest_op_time "
                    f"FROM {table_sql} "
                    f"WHERE {where_sql} "
                    f"GROUP BY institute_id, patient_id, visit_id"
                )
                for row in conn.execute(stmt, {**tri_params, "now_upper": now_param}):
                    m = row._mapping
                    tri = (
                        str(m["institute_id"] or "").strip(),
                        str(m["patient_id"] or "").strip(),
                        str(m["visit_id"] or "").strip(),
                    )
                    op_dt = parse_time(m["latest_op_time"])
                    if op_dt is not None:
                        merged[tri] = op_dt
            return merged, "ok"
    except Exception as exc:
        if is_pg_privilege_or_missing_error(exc):
            return {}, "missing"
        if isinstance(exc, (TypeError, AttributeError, ValueError)):
            raise
        logger.warning(
            "ward_assistant_surgery_group_by_failed table=%s err=%s",
            table_name,
            type(exc).__name__,
        )
        return {}, "error"


def _aggregate_admission_times_sql(
    engine: Any,
    *,
    schema: str | None,
    cases: Sequence[tuple[str, str, str]],
    now_dt: datetime,
) -> tuple[dict[tuple[str, str, str], datetime], TableQueryStatus]:
    if not cases:
        return {}, "ok"
    if engine is None:
        return {}, "error"
    is_pg = getattr(getattr(engine, "dialect", None), "name", "") == "postgresql"
    try:
        with engine.connect() as conn:
            avail = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="inpat_registration",
                candidate_columns=(
                    "institute_id",
                    "patient_id",
                    "visit_id",
                    "admission_datetime",
                    "admission_time",
                ),
            )
            if not avail or not {"institute_id", "patient_id", "visit_id"}.issubset(avail):
                return {}, "missing"
            time_cols = [c for c in ("admission_datetime", "admission_time") if c in avail]
            if not time_cols:
                return {}, "ok"
            time_expr = _coalesce_time_expr(time_cols, is_pg=is_pg)
            table_sql = _table_sql("inpat_registration", is_pg=is_pg)
            now_param: Any = now_dt if is_pg else now_dt.strftime("%Y-%m-%d %H:%M:%S")
            merged: dict[tuple[str, str, str], datetime] = {}
            for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                tri_sql, tri_params = _build_tri_key_where(chunk)
                stmt = sql_text(
                    f"SELECT institute_id, patient_id, visit_id, MIN({time_expr}) AS admit_time "
                    f"FROM {table_sql} "
                    f"WHERE {tri_sql} AND ({time_expr}) IS NOT NULL AND ({time_expr}) <= :now_upper "
                    f"GROUP BY institute_id, patient_id, visit_id"
                )
                for row in conn.execute(stmt, {**tri_params, "now_upper": now_param}):
                    m = row._mapping
                    tri = (
                        str(m["institute_id"] or "").strip(),
                        str(m["patient_id"] or "").strip(),
                        str(m["visit_id"] or "").strip(),
                    )
                    dt = parse_time(m["admit_time"])
                    if dt is not None:
                        merged[tri] = dt
            return merged, "ok"
    except Exception as exc:
        if is_pg_privilege_or_missing_error(exc):
            return {}, "missing"
        logger.warning("ward_assistant_admit_group_by_failed err=%s", type(exc).__name__)
        return {}, "error"


def _parse_diag_no(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    text_val = str(raw).strip()
    if not text_val:
        return None
    m = _DIAG_NO_RE.match(text_val)
    if not m:
        return None
    return int(m.group(1))


def _select_main_diagnosis(rows: Sequence[Mapping[str, Any]]) -> tuple[str, bool]:
    """按正式诊断类别与序号合同选择主诊断；严禁把次诊断判为主诊断，也禁止用未映射的厂商原始 main_diag_flag 覆盖可靠字段或猜测冲突。"""
    if not rows:
        return "", True

    # 按诊断名去重聚合其最优优先级与原始标记状态，避免同一诊断多条记录造成伪冲突
    # info = (type_rank, diag_no, is_secondary, has_raw_vendor_flag)
    best_by_name: dict[str, tuple[int, int | None, bool, bool]] = {}
    for row in rows:
        name = str(row.get("diagnosis_name") or "").strip()
        if not name:
            continue
        dtype = str(row.get("diagnosis_type") or row.get("diagnosis_category") or "").strip()
        dtype_l = dtype.lower()
        flag_raw = str(row.get("main_diag_flag") or "").strip().lower()
        no_raw = (
            row.get("diagnosis_no")
            if row.get("diagnosis_no") is not None
            else row.get("diagnosis_seq")
        )
        diag_no = _parse_diag_no(no_raw)

        is_secondary = dtype_l == "次" or any(tok in dtype_l for tok in _SECONDARY_DIAG_TOKENS)
        has_primary_word = (
            "主要" in dtype_l
            or "主诊断" in dtype_l
            or dtype_l in {"主", "main", "primary"}
        )
        # CDM 明确定义 main_diag_flag 为厂商原始代码，不直接解释真假；仅明确的语义文本可作主诊断依据
        has_explicit_flag_text = flag_raw in _MAIN_DIAG_EXPLICIT_TEXT_FLAGS
        has_raw_vendor_flag = flag_raw in _MAIN_DIAG_RAW_VENDOR_FLAGS

        if not is_secondary and has_primary_word and "出院" in dtype_l:
            type_rank = 0
        elif not is_secondary and has_primary_word and "入院" not in dtype_l:
            type_rank = 1
        elif not is_secondary and has_primary_word and "入院" in dtype_l:
            type_rank = 2
        elif not is_secondary and has_explicit_flag_text:
            type_rank = 3
        elif not is_secondary:
            type_rank = 10
        else:
            type_rank = 20

        cand = (type_rank, diag_no, is_secondary, has_raw_vendor_flag)
        prev = best_by_name.get(name)
        if prev is None:
            best_by_name[name] = cand
        else:
            prev_key = (prev[0], prev[1] if prev[1] is not None else 10**9)
            cand_key = (cand[0], cand[1] if cand[1] is not None else 10**9)
            merged_raw_flag = prev[3] or cand[3]
            if cand_key < prev_key:
                best_by_name[name] = (cand[0], cand[1], cand[2], merged_raw_flag)
            else:
                best_by_name[name] = (prev[0], prev[1], prev[2], merged_raw_flag)

    if not best_by_name:
        return "", True

    candidates = [
        (name, info[0], info[1], info[2], info[3])
        for name, info in best_by_name.items()
    ]

    # 1. 优先明确主诊断类别 / 显式主诊断文本（出院主要 > 主要诊断 > 入院主要 > 显式主诊断文本）
    primaries = [c for c in candidates if c[1] <= 3]
    if primaries:
        best_rank = min(c[1] for c in primaries)
        tier = [c for c in primaries if c[1] == best_rank]
        if len(tier) == 1:
            return tier[0][0], False
        if all(c[2] is not None for c in tier):
            min_no = min(int(c[2]) for c in tier if c[2] is not None)
            winners = [c for c in tier if c[2] == min_no]
            if len(winners) == 1:
                return winners[0][0], False
        return UNCONFIRMED_MAIN_DIAGNOSIS_LABEL, True

    # 2. 无明确主诊断类别时，仅在非次诊断集合中按 diagnosis_no 数值升序择优；
    #    若序号靠后的诊断带有未映射厂商原码 main_diag_flag（而序号最靠前者未带），视为信号冲突不猜测
    non_sec = [c for c in candidates if not c[3]]
    if not non_sec:
        return UNCONFIRMED_MAIN_DIAGNOSIS_LABEL, True

    if all(c[2] is not None for c in non_sec):
        min_no = min(int(c[2]) for c in non_sec if c[2] is not None)
        winners = [c for c in non_sec if c[2] == min_no]
        if len(winners) == 1:
            winner = winners[0]
            other_has_raw_flag = any(
                c[4] for c in non_sec if c[0] != winner[0]
            )
            if other_has_raw_flag and not winner[4]:
                return UNCONFIRMED_MAIN_DIAGNOSIS_LABEL, True
            return winner[0], False
        return UNCONFIRMED_MAIN_DIAGNOSIS_LABEL, True

    # 3. 缺少可区分主次的类别/序号或仅有未映射厂商原码：绝不按字母序或原码猜测
    return UNCONFIRMED_MAIN_DIAGNOSIS_LABEL, True


def _aggregate_main_diagnosis_sql(
    engine: Any,
    *,
    schema: str | None,
    cases: Sequence[tuple[str, str, str]],
) -> dict[tuple[str, str, str], tuple[str, bool]]:
    """按诊断类别与序号合同选择主诊断（废弃 MIN(diagnosis_name) 字母序误选）。"""
    if not cases or engine is None:
        return {}
    is_pg = getattr(getattr(engine, "dialect", None), "name", "") == "postgresql"
    try:
        with engine.connect() as conn:
            avail = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="diagnosis",
                candidate_columns=(
                    "institute_id",
                    "patient_id",
                    "visit_id",
                    "diagnosis_name",
                    "diagnosis_type",
                    "diagnosis_category",
                    "main_diag_flag",
                    "diagnosis_no",
                    "diagnosis_seq",
                    *_STATUS_COLUMNS,
                ),
            )
            if not avail or not {"institute_id", "patient_id", "visit_id", "diagnosis_name"}.issubset(avail):
                return {}
            table_sql = _table_sql("diagnosis", is_pg=is_pg)
            base_where = [
                "diagnosis_name IS NOT NULL",
                "TRIM(CAST(diagnosis_name AS TEXT)) <> ''",
                *_inactive_filter_clauses(avail),
            ]
            grouped_rows: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
            select_cols = ", ".join(avail)
            for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                tri_sql, tri_params = _build_tri_key_where(chunk)
                where_sql = " AND ".join([tri_sql, *base_where])
                stmt = sql_text(
                    f"SELECT {select_cols} FROM {table_sql} WHERE {where_sql}"
                )
                for row in conn.execute(stmt, tri_params):
                    m = dict(row._mapping)
                    tri = (
                        str(m.get("institute_id") or "").strip(),
                        str(m.get("patient_id") or "").strip(),
                        str(m.get("visit_id") or "").strip(),
                    )
                    if all(tri):
                        grouped_rows.setdefault(tri, []).append(m)
            return {
                tri: _select_main_diagnosis(rows)
                for tri, rows in grouped_rows.items()
            }
    except Exception:
        return {}


def collect_ward_roster_signals_sql(
    *,
    engine: Any,
    cases: Sequence[tuple[str, str, str]],
    window_start: datetime | None = None,
    now: datetime | None = None,
    lookback_hours: int = 24,
    preloaded_admissions: Mapping[tuple[str, str, str], datetime] | None = None,
    preloaded_inpat_status: TableQueryStatus | None = None,
    max_cap: int | None = MAX_ROSTER_CAP,
) -> RosterSignalResult:
    """对授权三坐标集合执行全量 SQL GROUP BY 聚合，严格遵循 R3 三态降级。"""
    clean_cases: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    sliced_cases = cases[:max_cap] if (max_cap is not None and max_cap > 0) else cases
    for iid, pid, vid in sliced_cases:
        tri = (str(iid or "").strip(), str(pid or "").strip(), str(vid or "").strip())
        if all(tri) and tri not in seen:
            seen.add(tri)
            clean_cases.append(tri)

    if not clean_cases:
        if preloaded_inpat_status in {"missing", "error"}:
            lbl = TABLE_DISPLAY_LABELS["inpat_registration"]
            return RosterSignalResult(
                signals={},
                signal_status="unavailable",
                unavailable_sources=(lbl,),
                failed_sources=(lbl,) if preloaded_inpat_status == "error" else (),
                metric_availability={
                    "admission": False,
                    "post_op": False,
                    "new_report": False,
                    "new_consultation": False,
                    "new_critical": False,
                },
                table_status={"inpat_registration": preloaded_inpat_status},
            )
        return RosterSignalResult(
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
            table_status={},
        )

    now_dt = _as_naive_hospital(now)
    win_start = (
        _as_naive_hospital(window_start)
        if window_start is not None
        else now_dt - timedelta(hours=max(1, lookback_hours))
    )
    schema = clinical_read_schema()
    table_status: dict[str, TableQueryStatus] = {}

    if preloaded_admissions is not None and preloaded_inpat_status is not None:
        admissions = dict(preloaded_admissions)
        table_status["inpat_registration"] = preloaded_inpat_status
    else:
        admissions, table_status["inpat_registration"] = _aggregate_admission_times_sql(
            engine, schema=schema, cases=clean_cases, now_dt=now_dt
        )

    # 手术 / 麻醉最新时间
    surg_map, table_status["surgery_record"] = _aggregate_latest_surgery_sql(
        engine,
        schema=schema,
        table_name="surgery_record",
        cases=clean_cases,
        surgery_time_cols=(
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
        now_dt=now_dt,
    )
    anes_map, table_status["anesthesia_record"] = _aggregate_latest_surgery_sql(
        engine,
        schema=schema,
        table_name="anesthesia_record",
        cases=clean_cases,
        surgery_time_cols=(
            "surgery_end_datetime",
            "anesthesia_end_datetime",
            "surgery_begin_datetime",
            "anesthesia_begin_datetime",
            "leave_operateroom_datetime",
            "anesthesia_end_time",
            "anesthesia_start_time",
            "anesthesia_datetime",
        ),
        now_dt=now_dt,
    )

    surgeries: dict[tuple[str, str, str], datetime] = {}
    for tri in clean_cases:
        admit_dt = admissions.get(tri)
        cands = [dt for dt in (surg_map.get(tri), anes_map.get(tri)) if dt is not None]
        if admit_dt is not None:
            cands = [dt for dt in cands if dt >= admit_dt]
        if cands:
            surgeries[tri] = max(cands)

    # 3 类报告表（SQL GROUP BY 下推 + 双时间戳过滤）
    lab_agg, table_status["labtest_item_report"] = _aggregate_windowed_table_sql(
        engine,
        schema=schema,
        table_name="labtest_item_report",
        cases=clean_cases,
        clinical_time_cols=("report_time", "report_datetime"),
        dedup_id_cols=("test_id", "document_id"),
        window_start=win_start,
        now_dt=now_dt,
    )
    exam_agg, table_status["exam_item_report"] = _aggregate_windowed_table_sql(
        engine,
        schema=schema,
        table_name="exam_item_report",
        cases=clean_cases,
        clinical_time_cols=("report_time", "report_datetime"),
        dedup_id_cols=("document_id",),
        window_start=win_start,
        now_dt=now_dt,
    )
    path_agg, table_status["pathology_exam_report"] = _aggregate_windowed_table_sql(
        engine,
        schema=schema,
        table_name="pathology_exam_report",
        cases=clean_cases,
        clinical_time_cols=("report_datetime", "report_time"),
        dedup_id_cols=("pathology_exam_id", "pathology_id", "document_id"),
        window_start=win_start,
        now_dt=now_dt,
    )

    # 会诊 & 危急值（SQL GROUP BY 下推 + 双时间戳过滤）
    consult_agg, table_status["consultation_record"] = _aggregate_windowed_table_sql(
        engine,
        schema=schema,
        table_name="consultation_record",
        cases=clean_cases,
        clinical_time_cols=("consultation_time", "record_time", "submit_datetime"),
        dedup_id_cols=("document_id",),
        window_start=win_start,
        now_dt=now_dt,
    )
    crit_agg, table_status["crisis_value_record"] = _aggregate_windowed_table_sql(
        engine,
        schema=schema,
        table_name="crisis_value_record",
        cases=clean_cases,
        clinical_time_cols=("record_datetime", "report_time", "record_time", "submit_datetime"),
        dedup_id_cols=("document_id",),
        window_start=win_start,
        now_dt=now_dt,
    )

    succeeded = [tbl for tbl, st in table_status.items() if st == "ok"]
    failed = [tbl for tbl, st in table_status.items() if st == "error"]
    missing = [tbl for tbl, st in table_status.items() if st == "missing"]
    unavailable_labels = tuple(TABLE_DISPLAY_LABELS.get(tbl, tbl) for tbl in (*failed, *missing))
    failed_labels = tuple(TABLE_DISPLAY_LABELS.get(tbl, tbl) for tbl in failed)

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

    has_any_report = any(
        (lab_agg.get(tri, {}).get("count", 0) + exam_agg.get(tri, {}).get("count", 0) + path_agg.get(tri, {}).get("count", 0)) > 0
        for tri in clean_cases
    )
    has_any_post_op = any(tri in surgeries for tri in clean_cases)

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
        admit_dt = admissions.get(tri)
        op_dt = surgeries.get(tri)
        rpt_parts = (lab_agg.get(tri), exam_agg.get(tri), path_agg.get(tri))
        rpt_count = sum(int(p["count"]) for p in rpt_parts if p is not None)
        if not report_any_ok or (not report_all_ok and rpt_count == 0):
            new_report_val: int | None = None
        else:
            new_report_val = rpt_count

        con_rec = consult_agg.get(tri)
        crit_rec = crit_agg.get(tri)

        late_sync_total = sum(
            int(rec["late_sync_count"])
            for rec in (*rpt_parts, con_rec, crit_rec)
            if rec is not None
        )
        revised_total = sum(
            int(rec.get("revised_count") or 0)
            for rec in (*rpt_parts, con_rec, crit_rec)
            if rec is not None
        )

        clinical_times = [
            rec["latest_clinical_time"]
            for rec in (*rpt_parts, con_rec, crit_rec)
            if rec is not None and rec.get("latest_clinical_time") is not None
        ]
        if op_dt is not None:
            clinical_times.append(op_dt)
        latest_clinical = max(clinical_times) if clinical_times else None

        visible_times = [
            rec["latest_visible_time"]
            for rec in (*rpt_parts, con_rec, crit_rec)
            if rec is not None and rec.get("latest_visible_time") is not None
        ]
        if op_dt is not None:
            visible_times.append(op_dt)
        latest_visible = max(visible_times) if visible_times else latest_clinical

        report_times = [
            rec["latest_clinical_time"]
            for rec in rpt_parts
            if rec is not None and rec.get("latest_clinical_time") is not None
        ]
        latest_report_time = max(report_times) if report_times else None

        signals[build_overview_case_key(iid, pid, vid)] = {
            "admission_days": max(1, (now_dt.date() - admit_dt.date()).days + 1) if admit_dt else None,
            "post_op_days": max(0, (now_dt.date() - op_dt.date()).days) if op_dt else None,
            "new_report_count": new_report_val,
            "new_consultation_count": int(con_rec["count"]) if (consult_ok and con_rec) else (0 if consult_ok else None),
            "new_critical_count": int(crit_rec["count"]) if (critical_ok and crit_rec) else (0 if critical_ok else None),
            "late_sync_count": late_sync_total,
            "is_late_sync": late_sync_total > 0,
            "revised_count": revised_total,
            "has_revised": revised_total > 0,
            "latest_report_time": latest_report_time.isoformat(timespec="seconds") if latest_report_time else None,
            "latest_data_time": latest_clinical.isoformat(timespec="seconds") if latest_clinical else None,
            "latest_visible_time": latest_visible.isoformat(timespec="seconds") if latest_visible else None,
        }

    return RosterSignalResult(
        signals=signals,
        signal_status=overall_status,
        unavailable_sources=unavailable_labels,
        failed_sources=failed_labels,
        metric_availability=metric_availability,
        table_status=table_status,
    )


# ==================== 3. 管床速览全量装配 ====================


def resolve_window_start(
    *,
    window: str,
    custom_since: str | None,
    now_dt: datetime,
    global_watermark: datetime | None,
) -> tuple[datetime, str, bool]:
    """解析时间窗起点，返回 `(window_start_naive, 合法联合类型 window, fallback_applied)`。"""
    mode = str(window or "since_last").strip().lower()
    if mode == "48h":
        return now_dt - timedelta(hours=48), "48h", False
    if mode == "24h":
        return now_dt - timedelta(hours=24), "24h", False
    if mode == "custom":
        if custom_since:
            parsed = parse_time(custom_since)
            if parsed is not None:
                return _as_naive_hospital(parsed), "custom", False
        return now_dt - timedelta(hours=24), "24h", True
    if mode == "since_last":
        if global_watermark is not None:
            return _as_naive_hospital(global_watermark), "since_last", False
        return now_dt - timedelta(hours=24), "since_last", True
    return now_dt - timedelta(hours=24), "24h", True


def _compute_importance_score(item: Mapping[str, Any]) -> int:
    score = 0
    if (item.get("new_critical_count") or 0) > 0:
        score += 100
    if item.get("is_priority"):
        score += 50
    if item.get("is_starred"):
        score += 40
    if (item.get("new_consultation_count") or 0) > 0:
        score += 30
    post_op = item.get("post_op_days")
    if post_op is not None and post_op <= 3:
        score += 25
    if (item.get("overdue_todo_count") or 0) > 0:
        score += 20
    if (item.get("new_report_count") or 0) > 0:
        score += 15
    if item.get("is_late_sync"):
        score += 10
    return score


def _assemble_roster_entries(
    *,
    raw_patients: Sequence[Mapping[str, Any]],
    sig_result: RosterSignalResult,
    diag_map: Mapping[tuple[str, str, str], tuple[str, bool]],
    states_map: Mapping[tuple[str, str, str], Mapping[str, Any]],
    open_todos_by_case: Mapping[tuple[str, str, str], int],
    overdue_todos_by_case: Mapping[tuple[str, str, str], int],
    global_watermark: datetime | None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for p in raw_patients:
        tri = (p["institute_id"], p["patient_id"], p["visit_id"])
        ckey = build_overview_case_key(*tri)
        sig = sig_result.signals.get(ckey, {})
        st = states_map.get(tri, {})
        new_rpt = sig.get("new_report_count")
        new_con = sig.get("new_consultation_count")
        new_crit = sig.get("new_critical_count")
        has_new = bool(
            (new_rpt is not None and new_rpt > 0)
            or (new_con is not None and new_con > 0)
            or (new_crit is not None and new_crit > 0)
        )
        case_viewed_raw = st.get("last_viewed_at")
        latest_data_raw = sig.get("latest_data_time")
        latest_visible_raw = sig.get("latest_visible_time")
        viewed_candidates = [
            _as_naive_hospital(dt)
            for dt in (parse_time(case_viewed_raw), global_watermark)
            if dt is not None
        ]
        effective_viewed_naive = max(viewed_candidates) if viewed_candidates else None
        visible_dt = parse_time(latest_visible_raw) or parse_time(latest_data_raw)

        has_unread = has_new
        if has_new and effective_viewed_naive is not None:
            if visible_dt is None or _as_naive_hospital(visible_dt) <= effective_viewed_naive:
                has_unread = False

        diag_pair = diag_map.get(tri)
        if diag_pair is not None:
            main_diag_text, main_diag_unconfirmed = diag_pair
        else:
            main_diag_text, main_diag_unconfirmed = "", True

        entry: dict[str, Any] = {
            "case_key": ckey,
            "institute_id": p["institute_id"],
            "patient_id": p["patient_id"],
            "visit_id": p["visit_id"],
            "name": p["name"],
            "sex": p["sex"],
            "age": p["age"],
            "inpat_no": p["inpat_no"],
            "mr_no": p["mr_no"],
            "department": p["department"],
            "bed_no": p["bed_no"],
            "attending_doctor": p["attending_doctor"],
            "admission_datetime": p["admission_datetime"],
            "main_diagnosis": main_diag_text,
            "main_diagnosis_unconfirmed": main_diag_unconfirmed,
            "admission_days": sig.get("admission_days"),
            "post_op_days": sig.get("post_op_days"),
            "new_report_count": new_rpt,
            "new_consultation_count": new_con,
            "new_critical_count": new_crit,
            "late_sync_count": int(sig.get("late_sync_count") or 0),
            "is_late_sync": bool(sig.get("is_late_sync")),
            "revised_count": int(sig.get("revised_count") or 0),
            "has_revised": bool(sig.get("has_revised")),
            "latest_report_time": sig.get("latest_report_time"),
            "latest_data_time": latest_data_raw,
            "latest_visible_time": latest_visible_raw,
            "has_new_dynamics": has_new,
            "has_unread": has_unread,
            "is_starred": bool(st.get("is_starred", False)),
            "is_priority": bool(st.get("is_priority", False)),
            "personal_memo": str(st.get("personal_memo", "")),
            "shift_handover_note": str(st.get("shift_handover_note", "")),
            "shift_included": bool(st.get("shift_included", False)),
            "shift_sort_order": int(st.get("shift_sort_order", 1000)),
            "last_viewed_at": st.get("last_viewed_at"),
            "open_todo_count": open_todos_by_case.get(tri, 0),
            "overdue_todo_count": overdue_todos_by_case.get(tri, 0),
        }
        entry["importance_score"] = _compute_importance_score(entry)
        entries.append(entry)
    return entries


def collect_ward_patients_by_refs(
    *,
    engine: Any = None,
    actor: Mapping[str, Any],
    case_scope: DepartmentCaseScope | DoctorCaseScope | None,
    clinical_source_id: str,
    case_refs: Sequence[tuple[str, str, str]],
    window: str = "24h",
    custom_since: str | None = None,
    now: datetime | None = None,
    states_map: Mapping[tuple[str, str, str], Mapping[str, Any]] | None = None,
    todos_payload: Mapping[str, Any] | None = None,
    session: Any = None,
) -> list[dict[str, Any]]:
    """按显式三坐标集合从授权临床库补查完整在院患者条目（用于交班清单补齐落在 200 名之后的已选患者）。"""
    if not case_refs:
        return []
    active_engine = _active_clinical_engine(engine)
    now_dt = _as_naive_hospital(now)
    actor_id = str(actor["actor_id"])
    actor_inst = str(actor.get("institute_id") or "")
    scope_inst = actor_inst if not actor.get("is_global_institute") else None

    watermark = get_global_watermark(
        actor_id=actor_id,
        institute_id=actor_inst,
        clinical_source_id=clinical_source_id,
        session=session,
    )
    window_start, _resolved_window, _window_fallback = resolve_window_start(
        window=window,
        custom_since=custom_since,
        now_dt=now_dt,
        global_watermark=watermark,
    )
    raw_patients, _total, _trunc, inpat_status = query_authorized_inpatients(
        engine=active_engine,
        case_scope=case_scope,
        institute_id=scope_inst,
        max_cap=None,
        restrict_case_refs=case_refs,
    )
    if not raw_patients:
        return []

    cases = [(p["institute_id"], p["patient_id"], p["visit_id"]) for p in raw_patients]
    preloaded_admissions = {
        (p["institute_id"], p["patient_id"], p["visit_id"]): p["_admission_dt"]
        for p in raw_patients
        if p.get("_admission_dt") is not None
    }
    sig_result = collect_ward_roster_signals_sql(
        engine=active_engine,
        cases=cases,
        window_start=window_start,
        now=now_dt,
        preloaded_admissions=preloaded_admissions if inpat_status == "ok" else None,
        preloaded_inpat_status=inpat_status,
        max_cap=None,
    )
    diag_map = _aggregate_main_diagnosis_sql(
        active_engine, schema=clinical_read_schema(), cases=cases
    )
    resolved_states = (
        dict(states_map)
        if states_map is not None
        else load_patient_states_map(
            actor_id=actor_id,
            institute_id=scope_inst,
            clinical_source_id=clinical_source_id,
            session=session,
        )
    )
    if todos_payload is None:
        case_authorizer = build_case_authorizer(
            case_scope=case_scope, actor=actor, engine=active_engine
        )
        todos_payload = list_todos(
            actor_id=actor_id,
            institute_id=scope_inst,
            clinical_source_id=clinical_source_id,
            today=now_dt.date(),
            case_authorizer=case_authorizer,
            session=session,
        )
    open_todos_by_case: dict[tuple[str, str, str], int] = {}
    overdue_todos_by_case: dict[tuple[str, str, str], int] = {}
    for todo in todos_payload.get("items", []):
        if todo.get("status") in {"open", "deferred"}:
            tri = (todo["institute_id"], todo["patient_id"], todo["visit_id"])
            open_todos_by_case[tri] = open_todos_by_case.get(tri, 0) + 1
            if todo.get("is_overdue"):
                overdue_todos_by_case[tri] = overdue_todos_by_case.get(tri, 0) + 1

    return _assemble_roster_entries(
        raw_patients=raw_patients,
        sig_result=sig_result,
        diag_map=diag_map,
        states_map=resolved_states,
        open_todos_by_case=open_todos_by_case,
        overdue_todos_by_case=overdue_todos_by_case,
        global_watermark=watermark,
    )


def collect_ward_roster(
    *,
    engine: Any = None,
    actor: Mapping[str, Any],
    case_scope: DepartmentCaseScope | DoctorCaseScope | None,
    clinical_source_id: str,
    window: str = "since_last",
    custom_since: str | None = None,
    sort: str = "priority",
    filter_mode: str = "all",
    q: str = "",
    now: datetime | None = None,
    session: Any = None,
) -> dict[str, Any]:
    """装配全量授权在院花名册 + 4 格分源独立 KPI + 个人状态与待办统计。"""
    active_engine = _active_clinical_engine(engine)
    now_dt = _as_naive_hospital(now)
    actor_id = str(actor["actor_id"])
    actor_inst = str(actor.get("institute_id") or "")
    scope_inst = actor_inst if not actor.get("is_global_institute") else None

    watermark = get_global_watermark(
        actor_id=actor_id,
        institute_id=actor_inst,
        clinical_source_id=clinical_source_id,
        session=session,
    )
    window_start, resolved_window, window_fallback = resolve_window_start(
        window=window,
        custom_since=custom_since,
        now_dt=now_dt,
        global_watermark=watermark,
    )

    states_map = load_patient_states_map(
        actor_id=actor_id,
        institute_id=scope_inst,
        clinical_source_id=clinical_source_id,
        session=session,
    )
    # 仅传入调用方显式指定的 engine（生产 HTTP 请求下为 None，与 GET /todos 共用同一 case_scope.require_case 口径）
    case_authorizer = build_case_authorizer(
        case_scope=case_scope, actor=actor, engine=engine
    )
    todos_payload = list_todos(
        actor_id=actor_id,
        institute_id=scope_inst,
        clinical_source_id=clinical_source_id,
        today=now_dt.date(),
        case_authorizer=case_authorizer,
        session=session,
    )

    fmode = str(filter_mode or "all").strip().lower()
    keyword = str(q or "").strip().lower()

    # 先在授权范围内按筛选条件筛查，再执行 200 上限截断，避免符合筛选的患者因落于第 201 名之外而丢失
    restrict_refs: list[tuple[str, str, str]] | None = None
    if fmode == "starred":
        restrict_refs = [tri for tri, st in states_map.items() if st.get("is_starred")]
    elif fmode == "shift_included":
        restrict_refs = [
            tri
            for tri, st in states_map.items()
            if st.get("shift_included") or st.get("is_starred")
        ]

    needs_full_scan = bool(
        keyword or fmode in {"has_dynamics", "new", "dynamic", "post_op", "critical"}
    )
    if restrict_refs is not None:
        raw_patients, _matched_total, _matched_trunc, inpat_status = query_authorized_inpatients(
            engine=active_engine,
            case_scope=case_scope,
            institute_id=scope_inst,
            max_cap=None,
            restrict_case_refs=restrict_refs,
        )
        # 仍获取完整授权在院总数，保持 total_authorized 口径准确
        _all_probe, total_authorized, _all_trunc, probe_status = query_authorized_inpatients(
            engine=active_engine,
            case_scope=case_scope,
            institute_id=scope_inst,
            max_cap=1,
        )
        if probe_status in {"missing", "error"}:
            inpat_status = probe_status
    elif needs_full_scan:
        raw_patients, total_authorized, _scan_trunc, inpat_status = query_authorized_inpatients(
            engine=active_engine,
            case_scope=case_scope,
            institute_id=scope_inst,
            max_cap=None,
        )
    else:
        raw_patients, total_authorized, _base_trunc, inpat_status = query_authorized_inpatients(
            engine=active_engine,
            case_scope=case_scope,
            institute_id=scope_inst,
            max_cap=MAX_ROSTER_CAP,
        )

    roster_coverage_status, roster_coverage_notice = _inspect_roster_coverage(
        engine=active_engine,
        institute_id=scope_inst,
        inpat_status=inpat_status,
        total_authorized=total_authorized,
    )

    cases = [(p["institute_id"], p["patient_id"], p["visit_id"]) for p in raw_patients]
    preloaded_admissions = {
        (p["institute_id"], p["patient_id"], p["visit_id"]): p["_admission_dt"]
        for p in raw_patients
        if p.get("_admission_dt") is not None
    }

    sig_result = collect_ward_roster_signals_sql(
        engine=active_engine,
        cases=cases,
        window_start=window_start,
        now=now_dt,
        preloaded_admissions=preloaded_admissions if inpat_status == "ok" else None,
        preloaded_inpat_status=inpat_status,
        max_cap=None,
    )
    if roster_coverage_status == "registration_empty_with_admissions":
        sig_result = RosterSignalResult(
            signals={},
            signal_status="unavailable",
            unavailable_sources=("住院登记（无在院覆盖）",),
            failed_sources=(),
            metric_availability={
                "admission": False,
                "post_op": False,
                "new_report": False,
                "new_consultation": False,
                "new_critical": False,
            },
            table_status={**sig_result.table_status, "inpat_registration": "missing"},
        )

    diag_map = _aggregate_main_diagnosis_sql(
        active_engine, schema=clinical_read_schema(), cases=cases
    )

    open_todos_by_case: dict[tuple[str, str, str], int] = {}
    overdue_todos_by_case: dict[tuple[str, str, str], int] = {}
    for todo in todos_payload["items"]:
        if todo["status"] in {"open", "deferred"}:
            tri = (todo["institute_id"], todo["patient_id"], todo["visit_id"])
            open_todos_by_case[tri] = open_todos_by_case.get(tri, 0) + 1
            if todo["is_overdue"]:
                overdue_todos_by_case[tri] = overdue_todos_by_case.get(tri, 0) + 1

    all_items = _assemble_roster_entries(
        raw_patients=raw_patients,
        sig_result=sig_result,
        diag_map=diag_map,
        states_map=states_map,
        open_todos_by_case=open_todos_by_case,
        overdue_todos_by_case=overdue_todos_by_case,
        global_watermark=watermark,
    )

    # 筛选与搜索（在 200 上限截断前完成）
    filtered = list(all_items)
    if fmode in {"has_dynamics", "new", "dynamic"}:
        filtered = [x for x in filtered if x["has_new_dynamics"]]
    elif fmode == "starred":
        filtered = [x for x in filtered if x["is_starred"]]
    elif fmode == "post_op":
        filtered = [x for x in filtered if x["post_op_days"] is not None]
    elif fmode == "critical":
        filtered = [x for x in filtered if (x["new_critical_count"] or 0) > 0]
    elif fmode == "shift_included":
        filtered = [x for x in filtered if x["shift_included"] or x["is_starred"]]

    if keyword:
        filtered = [
            x
            for x in filtered
            if any(
                keyword in str(x.get(field) or "").lower()
                for field in (
                    "name",
                    "bed_no",
                    "inpat_no",
                    "mr_no",
                    "patient_id",
                    "visit_id",
                    "department",
                    "main_diagnosis",
                    "personal_memo",
                )
            )
        ]

    sort_mode = str(sort or "priority").strip().lower()
    if sort_mode == "bed":
        filtered.sort(key=lambda x: (_bed_sort_key(x["bed_no"]), x["patient_id"], x["visit_id"]))
    elif sort_mode == "visit":
        filtered.sort(
            key=lambda x: (
                x.get("admission_datetime") or "",
                x["visit_id"],
                x["patient_id"],
            ),
            reverse=True,
        )
    else:
        filtered.sort(
            key=lambda x: (
                -int(x["importance_score"]),
                _bed_sort_key(x["bed_no"]),
                x["patient_id"],
                x["visit_id"],
            )
        )

    total_filtered = len(filtered)
    if fmode == "all" and not keyword:
        truncated = total_authorized > MAX_ROSTER_CAP
    else:
        truncated = total_filtered > MAX_ROSTER_CAP
    capped_items = filtered[:MAX_ROSTER_CAP]

    # 4 格分源独立 KPI（遵循 metric_availability，不可用必返 None，绝不伪造 0；部分报告子表可用时显式标明 partial）
    ma = sig_result.metric_availability
    report_tables = ("labtest_item_report", "exam_item_report", "pathology_exam_report")
    post_op_tables = ("surgery_record", "anesthesia_record")
    report_all_ok = bool(sig_result.table_status) and all(
        sig_result.table_status.get(t) == "ok" for t in report_tables
    )
    post_op_all_ok = bool(sig_result.table_status) and all(
        sig_result.table_status.get(t) == "ok" for t in post_op_tables
    )
    summary = {
        "total_inpatients": len(capped_items) if (fmode == "all" and not keyword) else total_authorized,
        "total_authorized": total_authorized,
        "truncated": truncated,
        "cap": MAX_ROSTER_CAP,
        "roster_coverage_status": roster_coverage_status,
        "roster_coverage_notice": roster_coverage_notice,
        "starred_count": sum(1 for x in all_items if x["is_starred"]),
        "new_report_total": (
            sum(int(x["new_report_count"]) for x in all_items if x["new_report_count"] is not None)
            if ma.get("new_report")
            else None
        ),
        "new_report_patients": (
            sum(1 for x in all_items if x["new_report_count"] is not None and x["new_report_count"] > 0)
            if ma.get("new_report")
            else None
        ),
        "new_report_partial": bool(ma.get("new_report") and not report_all_ok),
        "new_consultation_total": (
            sum(
                int(x["new_consultation_count"])
                for x in all_items
                if x["new_consultation_count"] is not None
            )
            if ma.get("new_consultation")
            else None
        ),
        "new_consultation_patients": (
            sum(
                1
                for x in all_items
                if x["new_consultation_count"] is not None and x["new_consultation_count"] > 0
            )
            if ma.get("new_consultation")
            else None
        ),
        "new_critical_total": (
            sum(
                int(x["new_critical_count"])
                for x in all_items
                if x["new_critical_count"] is not None
            )
            if ma.get("new_critical")
            else None
        ),
        "new_critical_patients": (
            sum(
                1
                for x in all_items
                if x["new_critical_count"] is not None and x["new_critical_count"] > 0
            )
            if ma.get("new_critical")
            else None
        ),
        "post_op_patients": (
            sum(1 for x in all_items if x["post_op_days"] is not None)
            if ma.get("post_op")
            else None
        ),
        "post_op_partial": bool(ma.get("post_op") and not post_op_all_ok),
        "late_sync_total": sum(int(x["late_sync_count"] or 0) for x in all_items),
        "todo_counts": todos_payload["counts"],
    }

    return {
        "scope_title": actor.get("scope_title") or "在院患者速览",
        "clinical_source_id": clinical_source_id,
        "window": resolved_window,
        "window_fallback_applied": window_fallback,
        "window_start": window_start.isoformat(timespec="seconds"),
        "window_end": now_dt.isoformat(timespec="seconds"),
        "last_viewed_at": watermark.isoformat(timespec="seconds") if watermark else None,
        "truncated": truncated,
        "total_authorized": total_authorized,
        "cap": MAX_ROSTER_CAP,
        "roster_coverage_status": roster_coverage_status,
        "roster_coverage_notice": roster_coverage_notice,
        "signal_status": sig_result.signal_status,
        "unavailable_sources": list(sig_result.unavailable_sources),
        "failed_sources": list(sig_result.failed_sources),
        "metric_availability": sig_result.metric_availability,
        "summary": summary,
        "items": capped_items,
        "total_filtered": total_filtered,
    }


# ==================== 4. 单患者双时间戳新动态详情 ====================


def _detect_is_revised(row: Mapping[str, Any]) -> bool:
    for col in _STATUS_COLUMNS:
        val = str(row.get(col) or "").strip()
        if any(tok in val for tok in _REVISED_STATUS_TOKENS):
            return True
    mod_dt = parse_time(row.get("last_modified_datetime"))
    sub_dt = parse_time(row.get("submit_datetime"))
    if mod_dt is not None and sub_dt is not None and (mod_dt - sub_dt) > timedelta(minutes=5):
        return True
    return False


def collect_case_dynamics(
    *,
    engine: Any = None,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    window_start: datetime | None = None,
    now: datetime | None = None,
    lookback_hours: int = 24,
    limit_per_table: int = 200,
) -> dict[str, Any]:
    """查询单患者窗口内新动态明细（双时间戳过滤、按临床时间倒序展示、标出迟到同步与修订，分源诚实降级）。"""
    active_engine = _active_clinical_engine(engine)
    now_dt = _as_naive_hospital(now)
    win_start = (
        _as_naive_hospital(window_start)
        if window_start is not None
        else now_dt - timedelta(hours=max(1, lookback_hours))
    )
    schema = clinical_read_schema()
    is_pg = (
        getattr(getattr(active_engine, "dialect", None), "name", "") == "postgresql"
        if active_engine is not None
        else False
    )

    specs: list[dict[str, Any]] = [
        {
            "table": "crisis_value_record",
            "category": "critical",
            "label": "危急值",
            "clinical_cols": ("record_datetime", "report_time", "record_time", "submit_datetime"),
            "title_cols": ("document_title",),
            "summary_cols": ("record_content",),
            "id_cols": ("document_id",),
            "extra_cols": (),
        },
        {
            "table": "consultation_record",
            "category": "consultation",
            "label": "会诊",
            "clinical_cols": ("consultation_time", "record_time", "submit_datetime"),
            "title_cols": ("document_title",),
            "summary_cols": ("record_content",),
            "id_cols": ("document_id",),
            "extra_cols": (),
        },
        {
            "table": "labtest_item_report",
            "category": "lab",
            "label": "检验报告",
            "clinical_cols": ("report_time", "report_datetime"),
            "title_cols": ("item_name", "document_title"),
            "summary_cols": ("result", "record_content"),
            "id_cols": ("test_id", "document_id"),
            "extra_cols": ("unit", "abnormal_indicator", "reference_range"),
        },
        {
            "table": "exam_item_report",
            "category": "exam",
            "label": "检查报告",
            "clinical_cols": ("report_time", "report_datetime"),
            "title_cols": ("exam_item_name", "exam_name", "item_name", "document_title"),
            "summary_cols": ("exam_conclusion", "conclusion", "exam_impression", "impression", "diagnosis", "exam_result", "record_content"),
            "id_cols": ("document_id",),
            "extra_cols": (),
        },
        {
            "table": "pathology_exam_report",
            "category": "pathology",
            "label": "病理报告",
            "clinical_cols": ("report_datetime", "report_time"),
            "title_cols": ("specimen_name",),
            "summary_cols": ("diagnosis", "eye_findings", "record_content"),
            "id_cols": ("pathology_exam_id", "pathology_id", "document_id"),
            "extra_cols": (),
        },
    ]

    items: list[dict[str, Any]] = []
    table_status: dict[str, TableQueryStatus] = {}
    cat_counts: dict[str, int] = {"critical": 0, "consultation": 0, "lab": 0, "exam": 0, "pathology": 0}

    for spec in specs:
        tbl = spec["table"]
        if active_engine is None:
            table_status[tbl] = "error"
            continue
        candidates = (
            "institute_id",
            "patient_id",
            "visit_id",
            *spec["id_cols"],
            *spec["title_cols"],
            *spec["summary_cols"],
            *spec["extra_cols"],
            *_STATUS_COLUMNS,
            *_SYNC_TIME_CANDIDATES,
            *spec["clinical_cols"],
        )
        try:
            with active_engine.connect() as conn:
                avail = _probe_readable_columns(
                    conn, is_pg=is_pg, schema=schema, table_name=tbl, candidate_columns=candidates
                )
                if not avail or not {"institute_id", "patient_id", "visit_id"}.issubset(avail):
                    table_status[tbl] = "missing"
                    continue
                avail_clinical = [c for c in spec["clinical_cols"] if c in avail]
                avail_sync = [c for c in _SYNC_TIME_CANDIDATES if c in avail]
                effective_cols = list(dict.fromkeys([*avail_sync, *avail_clinical]))
                if not effective_cols:
                    table_status[tbl] = "missing"
                    continue

                tz_cols = _probe_pg_tz_columns(
                    conn,
                    is_pg=is_pg,
                    schema=schema,
                    table_name=tbl,
                    columns=effective_cols,
                )
                clinical_expr = _coalesce_time_expr(
                    avail_clinical or effective_cols, is_pg=is_pg, tz_cols=tz_cols
                )
                where_parts = [
                    "institute_id = :iid",
                    "patient_id = :pid",
                    "visit_id = :vid",
                    *_inactive_filter_clauses(avail),
                    _any_time_ge_expr(
                        effective_cols,
                        param_name="window_start",
                        is_pg=is_pg,
                        tz_cols=tz_cols,
                    ),
                    f"(({clinical_expr}) IS NULL OR ({clinical_expr}) <= :now_upper)",
                ]
                win_param: Any = win_start if is_pg else win_start.strftime("%Y-%m-%d %H:%M:%S")
                now_param: Any = now_dt if is_pg else now_dt.strftime("%Y-%m-%d %H:%M:%S")
                stmt = sql_text(
                    f"SELECT {', '.join(avail)} FROM {_table_sql(tbl, is_pg=is_pg)} "
                    f"WHERE {' AND '.join(where_parts)} "
                    f"ORDER BY {clinical_expr} DESC LIMIT :lim"
                )
                rows = [
                    dict(r._mapping)
                    for r in conn.execute(
                        stmt,
                        {
                            "iid": institute_id,
                            "pid": patient_id,
                            "vid": visit_id,
                            "window_start": win_param,
                            "now_upper": now_param,
                            "lim": limit_per_table,
                        },
                    )
                ]
            table_status[tbl] = "ok"
            for row in rows:
                clinical_dt = next(
                    (parse_time(row.get(c)) for c in avail_clinical if parse_time(row.get(c)) is not None),
                    None,
                )
                sync_dt = next(
                    (parse_time(row.get(c)) for c in avail_sync if parse_time(row.get(c)) is not None),
                    None,
                )
                display_dt = clinical_dt or sync_dt
                if display_dt is None:
                    continue
                is_late_sync = bool(
                    sync_dt is not None
                    and clinical_dt is not None
                    and (sync_dt - clinical_dt) > timedelta(hours=LATE_SYNC_THRESHOLD_HOURS)
                )
                is_revised = _detect_is_revised(row)
                doc_id = next(
                    (str(row.get(c) or "").strip() for c in spec["id_cols"] if str(row.get(c) or "").strip()),
                    "",
                )
                title = next(
                    (str(row.get(c) or "").strip() for c in spec["title_cols"] if str(row.get(c) or "").strip()),
                    spec["label"],
                )
                summary = next(
                    (str(row.get(c) or "").strip() for c in spec["summary_cols"] if str(row.get(c) or "").strip()),
                    "",
                )
                if tbl == "labtest_item_report":
                    unit = str(row.get("unit") or "").strip()
                    abn = str(row.get("abnormal_indicator") or "").strip()
                    if summary and unit and unit not in summary:
                        summary = f"{summary} {unit}"
                    if abn:
                        summary = f"{summary} ({abn})" if summary else abn
                is_abnormal = bool(
                    tbl == "crisis_value_record"
                    or str(row.get("abnormal_indicator") or "").strip() not in {"", "N", "正常", "正常范围"}
                )
                cat_counts[spec["category"]] += 1
                items.append(
                    {
                        "category": spec["category"],
                        "source_table": tbl,
                        "source_label": TABLE_DISPLAY_LABELS.get(tbl, spec["label"]),
                        "document_id": doc_id,
                        "title": title,
                        "summary": summary[:300],
                        "is_abnormal": is_abnormal,
                        "is_critical": tbl == "crisis_value_record",
                        "clinical_time": display_dt.isoformat(timespec="seconds"),
                        "sync_time": sync_dt.isoformat(timespec="seconds") if sync_dt else None,
                        "is_late_sync": is_late_sync,
                        "is_revised": is_revised,
                        "_sort_dt": display_dt,
                    }
                )
        except Exception as exc:
            if is_pg_privilege_or_missing_error(exc):
                table_status[tbl] = "missing"
            else:
                logger.warning(
                    "ward_assistant_case_dynamics_failed table=%s err=%s",
                    tbl,
                    type(exc).__name__,
                )
                table_status[tbl] = "error"

    # 始终按临床时间倒序展示
    items.sort(key=lambda x: (x["_sort_dt"], x["is_critical"]), reverse=True)
    for item in items:
        item.pop("_sort_dt", None)

    succeeded = [t for t, s in table_status.items() if s == "ok"]
    failed = [t for t, s in table_status.items() if s == "error"]
    missing = [t for t, s in table_status.items() if s == "missing"]
    if not succeeded:
        overall: SignalOverallStatus = "unavailable"
    elif failed or missing:
        overall = "partial"
    else:
        overall = "ok"

    report_tables = ("labtest_item_report", "exam_item_report", "pathology_exam_report")
    report_all_ok = all(table_status.get(t) == "ok" for t in report_tables)
    report_any_ok = any(table_status.get(t) == "ok" for t in report_tables)
    report_total = cat_counts["lab"] + cat_counts["exam"] + cat_counts["pathology"]

    metric_availability = {
        "new_report": report_all_ok or (report_any_ok and report_total > 0),
        "new_consultation": table_status.get("consultation_record") == "ok",
        "new_critical": table_status.get("crisis_value_record") == "ok",
    }

    source_status = [
        {
            "source": spec["table"],
            "label": TABLE_DISPLAY_LABELS.get(spec["table"], spec["label"]),
            "status": table_status.get(spec["table"], "missing"),
        }
        for spec in specs
    ]

    return {
        "institute_id": institute_id,
        "patient_id": patient_id,
        "visit_id": visit_id,
        "window_start": win_start.isoformat(timespec="seconds"),
        "window_end": now_dt.isoformat(timespec="seconds"),
        "signal_status": overall,
        "source_status": source_status,
        "unavailable_sources": [
            TABLE_DISPLAY_LABELS.get(t, t) for t in (*failed, *missing)
        ],
        "failed_sources": [TABLE_DISPLAY_LABELS.get(t, t) for t in failed],
        "metric_availability": metric_availability,
        "counts": {
            "new_report": report_total if metric_availability["new_report"] else None,
            "new_consultation": cat_counts["consultation"] if metric_availability["new_consultation"] else None,
            "new_critical": cat_counts["critical"] if metric_availability["new_critical"] else None,
            "late_sync": sum(1 for x in items if x["is_late_sync"]),
        },
        "items": items,
    }


__all__ = [
    "LATE_SYNC_THRESHOLD_HOURS",
    "MAX_ROSTER_CAP",
    "RosterSignalResult",
    "TABLE_DISPLAY_LABELS",
    "UNCONFIRMED_MAIN_DIAGNOSIS_LABEL",
    "collect_case_dynamics",
    "collect_ward_patients_by_refs",
    "collect_ward_roster",
    "collect_ward_roster_signals_sql",
    "query_authorized_inpatients",
    "resolve_window_start",
]
