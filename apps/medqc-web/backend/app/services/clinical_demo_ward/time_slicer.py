"""临床演示病区物理时点切片只读引擎：严格按 demo_now 排除全部未来记录并遮蔽未来出院/医嘱终态。

核心安全保证：
1. 任何临床时间或提交/审核/签署/可见时间 > demo_now 的记录在进入 SQLite 引擎前即被物理剔除；
   因此无论列表、速览、新动态、查房要点、今日病程、工作清单、诊疗全景、MDT、出院起草或原文查看，
   均在物理层绝对不可能读到未来资料。
2. 未到入院时间的患者整例排除；尚未到达出院时间的患者自动遮蔽 discharge_datetime / 转归字段并排除
   discharge_record / mr / death_record 等终末表，使其真实呈现为在院状态。
3. 构建完成后启用 SQLite `PRAGMA query_only = ON`，保证演示临床库绝对只读。
"""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from datetime import datetime
import re
from threading import Lock
from typing import Any, Mapping, Sequence

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from ..luxian_0609.basic_timeliness_facts import parse_authoritative_datetime as parse_time

Row = dict[str, Any]

_MAX_ENGINE_CACHE = 24
_ENGINE_CACHE: OrderedDict[tuple[str, str, str, str], Engine] = OrderedDict()
_ENGINE_CACHE_LOCK = Lock()

_DISCHARGE_ONLY_TABLES = frozenset(
    {
        "discharge_record",
        "discharge_record_diagnosis",
        "mr",
        "mr_diagnosis",
        "mr_surgery",
        "mr_cost",
        "death_record",
        "death_discussion",
    }
)
_ORDER_TABLES = frozenset({"inpat_drug_order", "inpat_nondrug_order"})
_STATIC_CASE_TABLES = frozenset(
    {
        "inpat_registration",
        "patient_information",
    }
)
_ADMISSION_LINKED_DIAG_TABLES = frozenset(
    {
        "diagnosis",
        "admission_record_diagnosis",
        "first_course_record_diagnosis",
    }
)

_POST_ORDER_STATUS_TOKENS = (
    "执行",
    "停止",
    "停用",
    "终止",
    "取消",
    "撤销",
    "作废",
    "完成",
)
_FUTURE_ORDER_TIME_FIELDS = (
    "carried_datetime",
    "execute_datetime",
    "exec_datetime",
    "executed_at",
    "stop_datetime",
    "stop_time",
    "order_stop_datetime",
    "end_datetime",
    "planned_end_datetime",
    "canceled_datetime",
    "cancel_datetime",
)

# 各表临床主时间字段优先级
_TABLE_PRIMARY_TIME_FIELDS: dict[str, tuple[str, ...]] = {
    "admission_record": ("record_datetime", "record_time", "admission_datetime", "submit_datetime"),
    "first_course_record": ("record_datetime", "record_time", "submit_datetime"),
    "daily_course_record": ("round_datetime", "record_datetime", "record_time", "submit_datetime"),
    "senior_course_record": ("round_datetime", "record_datetime", "record_time", "submit_datetime"),
    "consultation_record": ("consultation_time", "record_time", "record_datetime", "submit_datetime"),
    "nursing_record": ("record_datetime", "record_time", "nurse_sign_datetime", "submit_datetime"),
    "crisis_value_record": ("report_time", "record_time", "record_datetime", "submit_datetime"),
    "rescue_record": ("rescue_datetime", "record_datetime", "record_time", "submit_datetime"),
    "labtest_item_report": ("report_time", "report_datetime", "review_datetime", "submit_datetime"),
    "labtest_master": ("apply_datetime", "order_datetime", "prescribed_datetime", "sample_datetime", "record_time"),
    "exam_item_report": ("report_time", "report_datetime", "exam_datetime", "review_datetime"),
    "exam_master": ("apply_datetime", "order_datetime", "prescribed_datetime", "exam_datetime", "record_time"),
    "pathology_exam_report": ("report_time", "report_datetime", "review_datetime", "submit_datetime"),
    "pathology_exam_master": ("apply_datetime", "order_datetime", "sample_datetime", "record_time"),
    "presurg_summary": ("record_datetime", "record_time", "submit_datetime"),
    "presurg_discussion": ("discussion_datetime", "record_datetime", "record_time", "submit_datetime"),
    "surgery_record": ("surgery_end_time", "surgery_end_datetime", "surgery_begin_time", "surgery_begin_datetime", "record_datetime"),
    "anesthesia_record": ("anesthesia_end_time", "surgery_end_time", "surgery_begin_time", "record_datetime"),
    "postsurg_firstcourse_record": ("record_datetime", "record_time", "submit_datetime"),
    "postane_surveil_record": ("record_datetime", "record_time", "submit_datetime"),
    "handover_record": ("shift_time", "record_datetime", "record_time", "submit_datetime"),
    "handoff_record": ("shift_time", "record_datetime", "record_time", "submit_datetime"),
    "transfer_in_record": ("transfer_datetime", "record_datetime", "record_time", "submit_datetime"),
    "transfer_out_record": ("transfer_datetime", "record_datetime", "record_time", "submit_datetime"),
    "discharge_record": ("discharge_datetime", "record_datetime", "record_time", "submit_datetime"),
    "inpat_bill_item": ("bill_datetime", "charge_datetime", "record_time"),
}

_VISIBILITY_TIME_FIELDS = (
    "available_at",
    "created_at",
    "submit_datetime",
    "submit_time",
    "review_datetime",
    "physician_sign_datetime",
    "nurse_sign_datetime",
    "seniorphy_sign_datetime",
    "last_modified_datetime",
    "modified_datetime",
    "update_time",
    "updated_at",
)

_SAFE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_SHORT_TZ_RE = re.compile(r"([+-]\d{2})$")
_DATE_ONLY_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")


def _tri_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(row.get("institute_id") or "").strip(),
        str(row.get("patient_id") or "").strip(),
        str(row.get("visit_id") or "").strip(),
    )


def _has_non_empty_value(raw: Any) -> bool:
    if raw is None:
        return False
    if isinstance(raw, str):
        return bool(raw.strip())
    return True


def _naive_dt(raw: Any) -> datetime | None:
    from datetime import timedelta, timezone

    shanghai = timezone(timedelta(hours=8))
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        text_val = str(raw).strip()
        if not text_val:
            return None
        # 兼容 PostgreSQL timestamptz 简写偏移（如 +08 / -05）
        normalized = _SHORT_TZ_RE.sub(r"\1:00", text_val)
        dt = parse_time(normalized)
        if dt is None:
            m_date = _DATE_ONLY_RE.fullmatch(normalized)
            if m_date is not None:
                try:
                    dt = datetime(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)), 0, 0, 0)
                except ValueError:
                    dt = None
            else:
                iso_candidate = normalized.replace(" ", "T")
                if iso_candidate.endswith("Z"):
                    iso_candidate = iso_candidate[:-1] + "+00:00"
                try:
                    dt = datetime.fromisoformat(iso_candidate)
                except ValueError:
                    dt = None
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(shanghai).replace(tzinfo=None)
    return dt


def _effective_row_visibility_time(table_name: str, row: Mapping[str, Any]) -> datetime | None:
    """计算事件行真实最早可见时点：取全部主时间字段及提交/审核/签署/修订时间的最大值；脏串 fail-closed。"""
    primary_fields = _TABLE_PRIMARY_TIME_FIELDS.get(
        table_name,
        (
            "report_time",
            "report_datetime",
            "consultation_time",
            "round_datetime",
            "record_datetime",
            "record_time",
            "diagnosis_datetime",
            "diagnosis_time",
            "prescribed_datetime",
            "submit_datetime",
        ),
    )
    times: list[datetime] = []
    seen_fields: set[str] = set()
    for field in (*primary_fields, *_VISIBILITY_TIME_FIELDS):
        if field in seen_fields:
            continue
        seen_fields.add(field)
        raw_val = row.get(field)
        if not _has_non_empty_value(raw_val):
            continue
        dt = _naive_dt(raw_val)
        if dt is None:
            # 非空时间字段无法解析时按 fail-closed 视为不可见，严禁放行潜在未来记录
            return datetime.max
        times.append(dt)
    if not times:
        return None
    return max(times)


def _slice_order_row(row: Row, demo_now: datetime) -> Row | None:
    prescribed = _naive_dt(
        row.get("prescribed_datetime")
        or row.get("start_time")
        or row.get("planned_start_datetime")
    )
    if prescribed is None or prescribed > demo_now:
        return None
    # 晚提交、晚审核或晚修订的医嘱无法还原旧版本内容时，直接物理排除，严禁改写修订时间提前放行
    for vis_field in _VISIBILITY_TIME_FIELDS:
        raw_vis = row.get(vis_field)
        if not _has_non_empty_value(raw_vis):
            continue
        vis_dt = _naive_dt(raw_vis)
        if vis_dt is None or vis_dt > demo_now:
            return None

    sliced = deepcopy(row)
    future_transition = False
    for field in _FUTURE_ORDER_TIME_FIELDS:
        raw_val = sliced.get(field)
        if not _has_non_empty_value(raw_val):
            continue
        dt = _naive_dt(raw_val)
        if dt is None or dt > demo_now:
            sliced[field] = None
            future_transition = True

    if future_transition:
        for status_field in ("order_status", "status"):
            raw_status = str(sliced.get(status_field) or "").strip()
            if raw_status and any(tok in raw_status for tok in _POST_ORDER_STATUS_TOKENS):
                sliced[status_field] = "已开立"
    return sliced


def slice_cdm_tables_at_clock(
    raw_tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    demo_now: datetime,
    allowed_cases: set[tuple[str, str, str]] | frozenset[tuple[str, str, str]] | None = None,
) -> dict[str, list[Row]]:
    """按 demo_now 对原始 CDM 表字典执行严格物理时点切片，绝不放行任何未来数据。"""
    cutoff = demo_now.replace(tzinfo=None, microsecond=0)
    visible_cases: dict[tuple[str, str, str], datetime] = {}
    discharged_cases: set[tuple[str, str, str]] = set()
    sliced_tables: dict[str, list[Row]] = {}

    # 1. 先筛 inpat_registration：决定哪些病例已入院、是否已到达出院时点
    sliced_regs: list[Row] = []
    for raw_reg in raw_tables.get("inpat_registration", ()):
        tri = _tri_key(raw_reg)
        if not all(tri):
            continue
        if allowed_cases is not None and tri not in allowed_cases:
            continue
        adm_dt = _naive_dt(raw_reg.get("admission_datetime") or raw_reg.get("admission_time"))
        if adm_dt is None or adm_dt > cutoff:
            # 未来才入院的患者：完全不可见
            continue
        reg = deepcopy(dict(raw_reg))
        raw_dis = reg.get("discharge_datetime") or reg.get("discharge_time")
        dis_dt = _naive_dt(raw_dis)
        if _has_non_empty_value(raw_dis) and (dis_dt is None or dis_dt > cutoff):
            # 尚未到达出院时点（或脏出院时间串 fail-closed）：严格遮蔽未来出院及转归字段，呈现真实在院态
            for mask_col in (
                "discharge_datetime",
                "discharge_time",
                "discharge_dept_name",
                "leaving_hospital_way",
                "discharge_status",
                "discharge_type",
                "death_datetime",
                "death_time",
            ):
                if mask_col in reg:
                    reg[mask_col] = None
            reg["patient_status"] = "在院"
        elif dis_dt is not None:
            discharged_cases.add(tri)
        for mod_col in ("update_time", "last_modified_datetime"):
            mod_dt = _naive_dt(reg.get(mod_col))
            if mod_dt is not None and mod_dt > cutoff:
                reg[mod_col] = adm_dt.isoformat(timespec="seconds")
        visible_cases[tri] = adm_dt
        sliced_regs.append(reg)
    sliced_tables["inpat_registration"] = sliced_regs

    # 2. patient_information：仅保留已入院患者
    if "patient_information" in raw_tables:
        visible_patients = {(tri[0], tri[1]) for tri in visible_cases}
        sliced_tables["patient_information"] = [
            deepcopy(dict(row))
            for row in raw_tables.get("patient_information", ())
            if (
                str(row.get("institute_id") or "").strip(),
                str(row.get("patient_id") or "").strip(),
            )
            in visible_patients
        ]

    # 3. 逐表切片其余所有临床表
    for table_name, rows in raw_tables.items():
        if table_name in _STATIC_CASE_TABLES:
            continue
        out: list[Row] = []
        for raw_row in rows:
            tri = _tri_key(raw_row)
            if tri not in visible_cases:
                continue
            if table_name in _DISCHARGE_ONLY_TABLES:
                if tri not in discharged_cases:
                    continue
                vis_dt = _effective_row_visibility_time(table_name, raw_row)
                if vis_dt is not None and vis_dt > cutoff:
                    continue
                out.append(deepcopy(dict(raw_row)))
                continue
            if table_name in _ORDER_TABLES:
                sliced_order = _slice_order_row(dict(raw_row), cutoff)
                if sliced_order is not None:
                    out.append(sliced_order)
                continue
            if table_name in _ADMISSION_LINKED_DIAG_TABLES:
                diag_type = str(raw_row.get("diagnosis_type") or "").strip()
                if "出院" in diag_type and tri not in discharged_cases:
                    continue
                vis_dt = _effective_row_visibility_time(table_name, raw_row)
                if vis_dt is not None and vis_dt > cutoff:
                    continue
                out.append(deepcopy(dict(raw_row)))
                continue
            if table_name in ("labtest_master", "exam_master", "pathology_exam_master"):
                # 申请单本身按开单/采样时间可见，但其 report_datetime 若晚于 cutoff 则遮蔽（表现待回报告！）
                vis_dt = _effective_row_visibility_time(table_name, raw_row)
                if vis_dt is None or vis_dt > cutoff:
                    continue
                cloned = deepcopy(dict(raw_row))
                for rep_col in ("report_datetime", "report_time"):
                    rep_dt = _naive_dt(cloned.get(rep_col))
                    if rep_dt is not None and rep_dt > cutoff:
                        cloned[rep_col] = None
                out.append(cloned)
                continue

            vis_dt = _effective_row_visibility_time(table_name, raw_row)
            if vis_dt is None or vis_dt > cutoff:
                continue
            out.append(deepcopy(dict(raw_row)))
        sliced_tables[table_name] = out

    return sliced_tables


_CORE_FALLBACK_SCHEMAS: dict[str, tuple[str, ...]] = {
    "surgery_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "surgery_name",
        "surgery_begin_time",
        "surgery_end_time",
        "record_datetime",
        "submit_datetime",
        "record_content",
    ),
    "consultation_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "consultation_time",
        "record_time",
        "submit_datetime",
        "consult_dept_name",
        "record_content",
    ),
    "crisis_value_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "item_name",
        "result",
        "report_time",
        "record_time",
        "submit_datetime",
    ),
    "labtest_item_report": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "test_id",
        "item_name",
        "result",
        "unit",
        "abnormal_indicator",
        "report_time",
        "report_datetime",
        "report_status",
    ),
    "exam_item_report": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "exam_id",
        "exam_item_name",
        "exam_result",
        "report_time",
        "report_datetime",
        "report_status",
    ),
    "pathology_exam_report": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "report_time",
        "report_datetime",
        "pathological_diagnosis",
        "report_content",
    ),
}


def _collect_table_schemas(
    raw_tables: Mapping[str, Sequence[Mapping[str, Any]]],
    sliced_tables: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, list[str]]:
    """保留所有声明表的列结构（即使某表在当前时点切片后为 0 行或内科病区无手术记录，仍创建空表以便准确返回 0 而非缺表 missing）。"""
    schemas: dict[str, list[str]] = {}
    all_names = sorted(set(raw_tables.keys()) | set(sliced_tables.keys()) | set(_CORE_FALLBACK_SCHEMAS.keys()))
    for table_name in all_names:
        if not _SAFE_IDENT_RE.fullmatch(table_name):
            continue
        cols: list[str] = []
        seen: set[str] = set()
        for src in (raw_tables.get(table_name, ()), sliced_tables.get(table_name, ())):
            for row in src:
                for col in row.keys():
                    col_name = str(col).strip()
                    if col_name and col_name not in seen and _SAFE_IDENT_RE.fullmatch(col_name):
                        seen.add(col_name)
                        cols.append(col_name)
        if not cols and table_name in _CORE_FALLBACK_SCHEMAS:
            cols = list(_CORE_FALLBACK_SCHEMAS[table_name])
        if cols:
            schemas[table_name] = cols
    return schemas


def build_readonly_sliced_sqlite_engine(
    raw_tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    demo_now: datetime,
    cache_key: tuple[str, str, str, str] | None = None,
    allowed_cases: set[tuple[str, str, str]] | frozenset[tuple[str, str, str]] | None = None,
) -> Engine:
    """将时点切片后的 CDM 表物化为只读内存 SQLite Engine（带 LRU 缓存）。"""
    if cache_key is not None:
        with _ENGINE_CACHE_LOCK:
            cached = _ENGINE_CACHE.get(cache_key)
            if cached is not None:
                _ENGINE_CACHE.move_to_end(cache_key)
                return cached

    sliced = slice_cdm_tables_at_clock(
        raw_tables,
        demo_now=demo_now,
        allowed_cases=allowed_cases,
    )
    schemas = _collect_table_schemas(raw_tables, sliced)

    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        echo=False,
    )
    with eng.begin() as conn:
        for table_name, cols in schemas.items():
            col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
            conn.execute(text(f'CREATE TABLE "{table_name}" ({col_defs})'))
            rows = sliced.get(table_name, ())
            if rows:
                placeholders = ", ".join(f":{c}" for c in cols)
                col_list = ", ".join(f'"{c}"' for c in cols)
                insert_sql = text(f'INSERT INTO "{table_name}" ({col_list}) VALUES ({placeholders})')
                payload = [
                    {c: (None if row.get(c) is None else str(row.get(c))) for c in cols}
                    for row in rows
                ]
                conn.execute(insert_sql, payload)
        # 写入完毕立即开启只读模式，任何写 SQL 都会被 SQLite 引擎拒绝
        conn.execute(text("PRAGMA query_only = ON"))

    if cache_key is not None:
        with _ENGINE_CACHE_LOCK:
            _ENGINE_CACHE[cache_key] = eng
            _ENGINE_CACHE.move_to_end(cache_key)
            while len(_ENGINE_CACHE) > _MAX_ENGINE_CACHE:
                _old_key, old_eng = _ENGINE_CACHE.popitem(last=False)
                try:
                    old_eng.dispose()
                except Exception:
                    pass
    return eng


def clear_sliced_engine_cache() -> None:
    with _ENGINE_CACHE_LOCK:
        for eng in _ENGINE_CACHE.values():
            try:
                eng.dispose()
            except Exception:
                pass
        _ENGINE_CACHE.clear()
