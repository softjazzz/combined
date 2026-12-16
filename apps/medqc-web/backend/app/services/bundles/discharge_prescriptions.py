"""只读出院带药处方读取与分组装配，仅用于临床核对展示。"""

from __future__ import annotations

from datetime import date, datetime
import logging
import re
from typing import Any, Mapping, Sequence

from fastapi import HTTPException
from sqlalchemy import text

from ...database import clinical_connection
from .. import case_material_snapshot as case_material
from ..luxian_0609.extended_document.discharge_family import (
    _is_effective_discharge_prescription,
)
from ..luxian_0609.extended_document.shared import _clean
from ..validation_material_source import (
    is_material_copy,
    material_document_sql_filter,
    material_source_schema,
)
from . import assembly

logger = logging.getLogger(__name__)

HISTORICAL_PRESCRIPTION_NOT_RETAINED_MESSAGE = "本次质控未保存可查看的处方明细"
EMPTY_DISCHARGE_PRESCRIPTION_MESSAGE = "未见出院带药处方"
ITEMS_MISSING_DISCHARGE_PRESCRIPTION_MESSAGE = "存在有效出院带药处方表头，但未查到可用处方明细"
INCOMPLETE_DISCHARGE_PRESCRIPTION_MESSAGE = "出院带药处方记录超出单次读取上限，当前展示可能不完整"
VALIDITY_UNVERIFIABLE_DISCHARGE_PRESCRIPTION_MESSAGE = "无法核实处方有效性"
MISSING_DISCHARGE_PRESCRIPTION_MATERIAL_MESSAGE = "当前病历材料缺少出院带药处方数据"
HISTORICAL_PARTIAL_COLUMNS_NOTICE = "该历史快照仅保留当时质控采集的处方基础字段（如药名、给药途径），未采集字段显示为“未提供”。"

VIEW_ROW_LIMIT = 5000

_HEADER_REQUIRED_VALIDITY_FIELDS: tuple[str, ...] = ("prescription_id", "order_type", "order_status")
_HEADER_CONDITIONAL_VALIDITY_FIELDS: tuple[str, ...] = ("is_deleted",)
_ITEM_REQUIRED_VALIDITY_FIELDS: tuple[str, ...] = ("prescription_id",)
_ITEM_CONDITIONAL_VALIDITY_FIELDS: tuple[str, ...] = ("is_deleted",)

_ASCII_LETTER_START = re.compile(r"^[A-Za-z%μµ]")
_DIGIT_END = re.compile(r"\d$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_]+$")

# 浏览专用字段与原质控必需字段（_NATIVE_SOURCE_FIELDS）解耦：
# 不写入 assembler._SPECIAL_SELECT_FIELDS，避免扩大质控取材与预检权限要求。
_HEADER_BASE_FIELDS: tuple[str, ...] = (
    "institute_id",
    "patient_id",
    "visit_id",
    "prescription_id",
    "order_type",
    "order_status",
    "is_deleted",
)
_HEADER_OPTIONAL_VIEW_FIELDS: tuple[str, ...] = (
    "prescribed_datetime",
    "order_time",
    "prescribe_time",
    "prescribed_doctor",
    "doctor_name",
    "dept_name",
    "department_name",
    "create_time",
)
_ITEM_BASE_FIELDS: tuple[str, ...] = (
    "institute_id",
    "patient_id",
    "visit_id",
    "prescription_id",
    "prescription_item_id",
    "generic_name",
    "brand_name",
    "drug_apply_method",
    "dose_form",
    "is_deleted",
)
_ITEM_OPTIONAL_VIEW_FIELDS: tuple[str, ...] = (
    "item_id",
    "drug_specification",
    "specification",
    "spec",
    "single_dose",
    "single_dose_unit",
    "dose",
    "dosage",
    "dose_unit",
    "route",
    "administration_route",
    "drug_frequency",
    "frequency",
)

_VIEWER_ITEM_DETAIL_FIELDS = frozenset(
    {
        "generic_name",
        "brand_name",
        "drug_specification",
        "specification",
        "spec",
        "single_dose",
        "single_dose_unit",
        "dose",
        "dosage",
        "dose_unit",
        "drug_apply_method",
        "route",
        "administration_route",
        "drug_frequency",
        "frequency",
    }
)
_FROZEN_QUERY_NAMES: tuple[str, ...] = (
    "read_luxian_0609_snapshot_source_rows",
    "read_luxian_0609_native_source_rows",
)


def _raw_text(value: Any) -> str:
    """原样提取字段文本（不补单位、不纠错、不改写内容）。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def _is_deleted_flag(value: Any) -> bool:
    """复用 08-01-02 原规则 _clean 口径判定逻辑删除（含 bool True / 1 / 'true'）。"""
    return _clean(value).lower() in {"1", "true"}


def _first_raw(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        if key not in row:
            continue
        value = _raw_text(row.get(key))
        if value:
            return value
    return ""


def _row_matches_identity(
    row: Mapping[str, Any],
    identity: tuple[str, str, str],
) -> bool:
    for key, expected in zip(("institute_id", "patient_id", "visit_id"), identity):
        if key not in row:
            continue
        actual = _raw_text(row.get(key))
        if actual and actual != expected:
            return False
    return True


def _format_single_dose_display(single_dose: str, single_dose_unit: str) -> str:
    """仅拼接原始单次剂量与原始单位；无单位时不补猜单位。"""
    if not single_dose and not single_dose_unit:
        return ""
    if not single_dose:
        return single_dose_unit
    if not single_dose_unit:
        return single_dose
    if single_dose.lower().endswith(single_dose_unit.lower()):
        return single_dose
    if _DIGIT_END.search(single_dose) and _ASCII_LETTER_START.match(single_dose_unit):
        return f"{single_dose} {single_dose_unit}"
    return f"{single_dose}{single_dose_unit}"


def _quote_ident(name: str) -> str:
    if not name or not _IDENTIFIER_RE.fullmatch(name):
        raise ValueError(f"invalid_sql_identifier:{name}")
    return f'"{name}"'


def _qualified_table(schema: str, table: str) -> str:
    if schema:
        return f"{_quote_ident(schema)}.{_quote_ident(table)}"
    return _quote_ident(table)


def _filter_pg_readable_columns(
    connection: Any,
    *,
    schema: str,
    table: str,
    candidate_columns: Sequence[str],
) -> tuple[list[str], bool]:
    """在 PostgreSQL 上仅选取当前账号具备 SELECT 权限的列，避免可选展示列触发权限报错。"""
    if getattr(getattr(connection, "dialect", None), "name", "") != "postgresql":
        return list(candidate_columns), False
    try:
        with connection.begin_nested():
            meta = connection.execute(
                text(
                    """
                    SELECT c.oid, has_table_privilege(current_user, c.oid, 'SELECT') AS readable
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = :schema AND c.relname = :table
                    """
                ),
                {"schema": schema, "table": table},
            ).mappings().one_or_none()
            if meta is None:
                return [], False
            if meta.get("readable"):
                return list(candidate_columns), False
            readable: list[str] = []
            dropped = False
            for col in candidate_columns:
                allowed = connection.execute(
                    text("SELECT has_column_privilege(current_user, :oid, :column, 'SELECT')"),
                    {"oid": meta["oid"], "column": col},
                ).scalar_one()
                if allowed:
                    readable.append(col)
                else:
                    dropped = True
            return readable, dropped
    except Exception:
        return list(candidate_columns), False


def _execute_prescription_select(
    connection: Any,
    *,
    schema: str,
    table: str,
    selected_columns: Sequence[str],
    available_columns: set[str],
    identity: tuple[str, str, str],
    limit: int,
) -> list[dict[str, Any]]:
    institute_id, patient_id, visit_id = identity
    if {"institute_id", "patient_id", "visit_id"}.issubset(available_columns):
        where_sql = (
            f"{_quote_ident('institute_id')} = :institute_id "
            f"AND {_quote_ident('patient_id')} = :patient_id "
            f"AND {_quote_ident('visit_id')} = :visit_id"
        )
        params: dict[str, Any] = {
            "institute_id": institute_id,
            "patient_id": patient_id,
            "visit_id": visit_id,
            "limit_rows": max(1, int(limit)) + 1,
        }
    elif "visit_id" in available_columns:
        if clinical_connection.configured() and schema == "cdm":
            raise ValueError("independent_cdm_visit_keys_missing")
        where_sql = f"{_quote_ident('visit_id')} = :visit_id"
        params = {"visit_id": visit_id, "limit_rows": max(1, int(limit)) + 1}
    else:
        return []

    document_filter, document_params = material_document_sql_filter(
        source_schema=schema,
        source_table=table,
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=visit_id,
        source_columns=available_columns,
    )
    params.update(document_params)
    order_col = next((col for col in assembly._ORDER_COLUMNS_PRIORITY if col in selected_columns), None)
    order_sql = f" ORDER BY {_quote_ident(order_col)} DESC NULLS LAST" if order_col else ""
    select_sql = ", ".join(_quote_ident(col) for col in selected_columns)
    sql = (
        f"SELECT {select_sql} "
        f"FROM {_qualified_table(schema, table)} "
        f"WHERE {where_sql}{document_filter}{order_sql} LIMIT :limit_rows"
    )
    with connection.begin_nested():
        rows = connection.execute(text(sql), params).mappings().all()
    return [dict(row) for row in rows]


def _required_validity_columns(
    available: set[str],
    required_fields: Sequence[str],
    conditional_fields: Sequence[str],
) -> set[str]:
    return set(required_fields) | (set(conditional_fields) & available)


def _select_prescription_view_rows(
    connection: Any,
    *,
    schema: str,
    table: str,
    available_columns: Sequence[str],
    identity: tuple[str, str, str],
    base_fields: Sequence[str],
    optional_fields: Sequence[str],
    required_validity_fields: Sequence[str],
    conditional_validity_fields: Sequence[str],
    limit: int = VIEW_ROW_LIMIT,
) -> tuple[list[dict[str, Any]], bool, bool, bool]:
    """按浏览字段查询处方表，权限不足时区分“有效性不可核验”与“展示列降级”，并检测读取上限。

    返回: (rows, truncated, partial_columns, validity_unverifiable)
    """
    available = set(available_columns)
    if not available:
        return [], False, False, False
    if is_material_copy(identity[1], identity[2]):
        case_material.validate_table_identity(table, available, identity, ())

    validity_needed = _required_validity_columns(
        available, required_validity_fields, conditional_validity_fields
    )
    if not validity_needed.issubset(available):
        return [], False, False, True

    desired_base = [col for col in base_fields if col in available]
    desired_optional = [col for col in optional_fields if col in available and col not in desired_base]
    candidate_columns = desired_base + desired_optional
    if not candidate_columns or not validity_needed.issubset(candidate_columns):
        return [], False, False, True

    selected_columns, partial_columns = _filter_pg_readable_columns(
        connection,
        schema=schema,
        table=table,
        candidate_columns=candidate_columns,
    )
    # 若处方状态或删除标记等有效性字段无权读取，严禁把未读字段当“未删除”或“空处方”继续判定。
    if not validity_needed.issubset(selected_columns):
        return [], False, True, True

    rows: list[dict[str, Any]]
    try:
        rows = _execute_prescription_select(
            connection,
            schema=schema,
            table=table,
            selected_columns=selected_columns,
            available_columns=available,
            identity=identity,
            limit=limit,
        )
    except Exception as first_exc:
        # 若可选浏览列在只读库无列权限（含离线权限模拟），在 savepoint 内保留全部有效性字段降级重查。
        fallback_columns = [col for col in desired_base if col in selected_columns]
        if (
            not fallback_columns
            or fallback_columns == selected_columns
            or not validity_needed.issubset(fallback_columns)
        ):
            if isinstance(first_exc, PermissionError):
                return [], False, True, True
            raise
        try:
            rows = _execute_prescription_select(
                connection,
                schema=schema,
                table=table,
                selected_columns=fallback_columns,
                available_columns=available,
                identity=identity,
                limit=limit,
            )
        except PermissionError:
            return [], False, True, True
        partial_columns = True

    truncated = len(rows) > limit
    bounded_rows = rows[:limit]
    if is_material_copy(identity[1], identity[2]):
        case_material.validate_table_identity(table, available, identity, bounded_rows)
    return bounded_rows, truncated, partial_columns, False


def capture_optional_discharge_prescriptions(
    *,
    connection: Any,
    schema: str,
    identity: tuple[str, str, str],
    table_columns: Mapping[str, Sequence[str]],
    limit: int = VIEW_ROW_LIMIT,
) -> dict[str, Any] | None:
    """在质控取材事务内尽力捕获处方展示列；任何可选列权限或查询异常绝不阻断质控取材。"""
    rx_cols = tuple(table_columns.get("inpat_prescription") or ())
    item_cols = tuple(table_columns.get("inpat_prescription_item") or ())
    if not rx_cols or not item_cols:
        return None
    if "prescription_id" not in rx_cols or "prescription_id" not in item_cols:
        return None
    try:
        rx_rows, rx_truncated, rx_partial, rx_unverifiable = _select_prescription_view_rows(
            connection,
            schema=schema,
            table="inpat_prescription",
            available_columns=rx_cols,
            identity=identity,
            base_fields=_HEADER_BASE_FIELDS,
            optional_fields=_HEADER_OPTIONAL_VIEW_FIELDS,
            required_validity_fields=_HEADER_REQUIRED_VALIDITY_FIELDS,
            conditional_validity_fields=_HEADER_CONDITIONAL_VALIDITY_FIELDS,
            limit=limit,
        )
        item_rows, item_truncated, item_partial, item_unverifiable = _select_prescription_view_rows(
            connection,
            schema=schema,
            table="inpat_prescription_item",
            available_columns=item_cols,
            identity=identity,
            base_fields=_ITEM_BASE_FIELDS,
            optional_fields=_ITEM_OPTIONAL_VIEW_FIELDS,
            required_validity_fields=_ITEM_REQUIRED_VALIDITY_FIELDS,
            conditional_validity_fields=_ITEM_CONDITIONAL_VALIDITY_FIELDS,
            limit=limit,
        )
    except Exception as exc:
        logger.warning(
            "optional_discharge_prescription_capture_skipped error_type=%s",
            type(exc).__name__,
        )
        return None

    if rx_unverifiable or item_unverifiable:
        return None

    return {
        "prescriptions": rx_rows,
        "items": item_rows,
        "truncated": rx_truncated or item_truncated,
        "prescription_truncated": rx_truncated,
        "item_truncated": item_truncated,
        "partial_columns": rx_partial or item_partial,
    }


def build_discharge_prescriptions_payload(
    *,
    identity: tuple[str, str, str],
    prescription_rows: Sequence[Mapping[str, Any]],
    item_rows: Sequence[Mapping[str, Any]],
    material_source: str,
    is_truncated: bool = False,
    partial_columns_note: str = "",
) -> dict[str, Any]:
    """按 08-01-02 同口径筛选有效出院带药处方并按正式处方号分组。"""
    eligible_headers: dict[str, Mapping[str, Any]] = {}
    for row in prescription_rows:
        if not isinstance(row, Mapping):
            continue
        if not _row_matches_identity(row, identity):
            continue
        prescription_id = _first_raw(row, ("prescription_id",))
        if not prescription_id:
            continue
        if not _is_effective_discharge_prescription(row):
            continue
        eligible_headers.setdefault(prescription_id, row)

    if not eligible_headers:
        if is_truncated:
            return {
                "availability_status": "incomplete",
                "material_source": material_source,
                "is_truncated": True,
                "message": INCOMPLETE_DISCHARGE_PRESCRIPTION_MESSAGE,
                "prescriptions": [],
                "total_prescriptions": 0,
                "total_items": 0,
            }
        return {
            "availability_status": "empty",
            "material_source": material_source,
            "is_truncated": False,
            "message": EMPTY_DISCHARGE_PRESCRIPTION_MESSAGE,
            "prescriptions": [],
            "total_prescriptions": 0,
            "total_items": 0,
        }

    grouped_items: dict[str, list[dict[str, Any]]] = {}
    seen_item_keys: set[tuple[str, str]] = set()
    for index, item in enumerate(item_rows):
        if not isinstance(item, Mapping):
            continue
        if not _row_matches_identity(item, identity):
            continue
        prescription_id = _first_raw(item, ("prescription_id",))
        if not prescription_id or prescription_id not in eligible_headers:
            continue
        if _is_deleted_flag(item.get("is_deleted")):
            continue
        item_id = _first_raw(item, ("prescription_item_id", "item_id"))
        if item_id:
            dedupe_key = (prescription_id, item_id)
            if dedupe_key in seen_item_keys:
                continue
            seen_item_keys.add(dedupe_key)

        generic_name = _first_raw(item, ("generic_name",))
        brand_name = _first_raw(item, ("brand_name",))
        drug_name = generic_name or brand_name
        specification = _first_raw(item, ("drug_specification", "specification", "spec"))
        single_dose = _first_raw(item, ("single_dose", "dose", "dosage"))
        single_dose_unit = _first_raw(item, ("single_dose_unit", "dose_unit"))
        single_dose_display = _format_single_dose_display(single_dose, single_dose_unit)
        route = _first_raw(item, ("drug_apply_method", "route", "administration_route"))
        frequency = _first_raw(item, ("drug_frequency", "frequency"))

        grouped_items.setdefault(prescription_id, []).append(
            {
                "item_key": f"{prescription_id}::{item_id or f'row-{index + 1}'}",
                "prescription_id": prescription_id,
                "prescription_item_id": item_id,
                "drug_name": drug_name,
                "generic_name": generic_name,
                "brand_name": brand_name,
                "specification": specification,
                "single_dose": single_dose,
                "single_dose_unit": single_dose_unit,
                "single_dose_display": single_dose_display,
                "route": route,
                "frequency": frequency,
            }
        )

    all_header_groups: list[dict[str, Any]] = []
    for prescription_id, header in eligible_headers.items():
        items = grouped_items.get(prescription_id) or []
        group = {
            "prescription_id": prescription_id,
            "order_type": _first_raw(header, ("order_type",)),
            "order_status": _first_raw(header, ("order_status",)),
            "prescribed_datetime": _first_raw(
                header,
                ("prescribed_datetime", "order_time", "prescribe_time", "create_time"),
            ),
            "prescribed_doctor": _first_raw(
                header,
                ("prescribed_doctor", "doctor_name", "submitter", "recorder"),
            ),
            "dept_name": _first_raw(header, ("dept_name", "department_name")),
            "items_missing": len(items) == 0,
            "items": items,
        }
        all_header_groups.append(group)

    all_header_groups.sort(
        key=lambda group: (group.get("prescribed_datetime") or "", group["prescription_id"])
    )
    total_items = sum(len(group["items"]) for group in all_header_groups)

    if total_items == 0:
        if is_truncated:
            return {
                "availability_status": "incomplete",
                "material_source": material_source,
                "is_truncated": True,
                "message": INCOMPLETE_DISCHARGE_PRESCRIPTION_MESSAGE,
                "prescriptions": all_header_groups,
                "total_prescriptions": len(all_header_groups),
                "total_items": 0,
            }
        return {
            "availability_status": "items_missing",
            "material_source": material_source,
            "is_truncated": False,
            "message": ITEMS_MISSING_DISCHARGE_PRESCRIPTION_MESSAGE,
            "prescriptions": all_header_groups,
            "total_prescriptions": len(all_header_groups),
            "total_items": 0,
        }

    if is_truncated:
        return {
            "availability_status": "incomplete",
            "material_source": material_source,
            "is_truncated": True,
            "message": INCOMPLETE_DISCHARGE_PRESCRIPTION_MESSAGE,
            "prescriptions": all_header_groups,
            "total_prescriptions": len(all_header_groups),
            "total_items": total_items,
        }

    return {
        "availability_status": "available",
        "material_source": material_source,
        "is_truncated": False,
        "message": partial_columns_note,
        "prescriptions": all_header_groups,
        "total_prescriptions": len(all_header_groups),
        "total_items": total_items,
    }


def _extract_optional_view_from_frozen(
    frozen: Mapping[str, Any],
) -> tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]], bool, str, bool] | None:
    optional_views = frozen.get("optional_views")
    if not isinstance(optional_views, Mapping):
        return None
    captured = optional_views.get("discharge_prescriptions")
    if not isinstance(captured, Mapping):
        return None
    rx_rows = captured.get("prescriptions")
    item_rows = captured.get("items")
    if (
        not isinstance(rx_rows, Sequence)
        or isinstance(rx_rows, (str, bytes))
        or not isinstance(item_rows, Sequence)
        or isinstance(item_rows, (str, bytes))
    ):
        return None
    is_truncated = bool(
        captured.get("truncated")
        or captured.get("prescription_truncated")
        or captured.get("item_truncated")
    )
    is_partial = bool(captured.get("partial_columns"))
    note = HISTORICAL_PARTIAL_COLUMNS_NOTICE if is_partial else ""
    return rx_rows, item_rows, is_truncated, note, is_partial


def _extract_source_rows_payload(
    entry: Any,
    *,
    allow_row_list: bool = False,
) -> tuple[list[Mapping[str, Any]], bool] | None:
    if not isinstance(entry, Mapping) or "error" in entry or "value" not in entry:
        return None
    decoded = case_material.decode(entry["value"])
    if hasattr(decoded, "rows"):
        raw_rows = getattr(decoded, "rows")
        truncated = bool(getattr(decoded, "truncated", False))
        if isinstance(raw_rows, Sequence) and not isinstance(raw_rows, (str, bytes)):
            return [row for row in raw_rows if isinstance(row, Mapping)], truncated
    if isinstance(decoded, Mapping) and "rows" in decoded:
        raw_rows = decoded.get("rows")
        truncated = bool(decoded.get("truncated", False))
        if isinstance(raw_rows, Sequence) and not isinstance(raw_rows, (str, bytes)):
            return [row for row in raw_rows if isinstance(row, Mapping)], truncated
    # 精确命中的 read_luxian_0609_native_source_rows 冻结契约为 list[dict]。
    if (
        allow_row_list
        and isinstance(decoded, Sequence)
        and not isinstance(decoded, (str, bytes))
        and all(isinstance(row, Mapping) for row in decoded)
    ):
        return [dict(row) for row in decoded], False
    return None


def _extract_all_frozen_queries_from_snapshot(
    frozen: Mapping[str, Any],
    identity: tuple[str, str, str],
) -> list[tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]], bool, str]]:
    """兼容既有旧快照：从 queries 中读取已冻结的 snapshot 或 native 处方查询结果。"""
    queries = frozen.get("queries")
    schema = str(frozen.get("schema") or "").strip()
    if not isinstance(queries, Mapping) or not schema:
        return []

    base_args = {
        "institute_id": identity[0],
        "patient_id": identity[1],
        "visit_id": identity[2],
        "source_schema": schema,
    }
    found: list[tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]], bool, str]] = []
    for fn_name in _FROZEN_QUERY_NAMES:
        is_native = fn_name == "read_luxian_0609_native_source_rows"
        rx_key = case_material.query_key(
            fn_name,
            {**base_args, "source_key": "inpat_prescription"},
            schema,
        )
        item_key = case_material.query_key(
            fn_name,
            {**base_args, "source_key": "inpat_prescription_item"},
            schema,
        )
        rx_extracted = _extract_source_rows_payload(queries.get(rx_key), allow_row_list=is_native)
        item_extracted = _extract_source_rows_payload(
            queries.get(item_key), allow_row_list=is_native
        )
        if not is_native and (rx_extracted is None or item_extracted is None):
            for q_key, q_entry in queries.items():
                if not isinstance(q_key, str) or not q_key.startswith(f"{fn_name}:"):
                    continue
                if not isinstance(q_entry, Mapping) or "error" in q_entry or "value" not in q_entry:
                    continue
                decoded = case_material.decode(q_entry["value"])
                src_key = getattr(decoded, "source_key", None) or (
                    decoded.get("source_key") if isinstance(decoded, Mapping) else None
                )
                if src_key == "inpat_prescription" and rx_extracted is None:
                    rx_extracted = _extract_source_rows_payload(q_entry)
                elif src_key == "inpat_prescription_item" and item_extracted is None:
                    item_extracted = _extract_source_rows_payload(q_entry)
        if rx_extracted is None or item_extracted is None:
            continue
        rx_rows, rx_truncated = rx_extracted
        item_rows, item_truncated = item_extracted
        has_rich_cols = any(
            any(col in row for col in ("drug_specification", "single_dose", "drug_frequency"))
            for row in item_rows
        )
        note = "" if (not item_rows or has_rich_cols) else HISTORICAL_PARTIAL_COLUMNS_NOTICE
        found.append((rx_rows, item_rows, (rx_truncated or item_truncated), note))
    return found


def _extract_frozen_queries_from_snapshot(
    frozen: Mapping[str, Any],
    identity: tuple[str, str, str],
) -> tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]], bool, str] | None:
    results = _extract_all_frozen_queries_from_snapshot(frozen, identity)
    return results[0] if results else None


def _has_retained_tables_in_frozen(frozen: Mapping[str, Any]) -> bool:
    """判断历史快照 tables 中是否实际保留了可供展示的出院带药处方表头与明细。"""
    tables = frozen.get("tables")
    columns = frozen.get("columns")
    if not isinstance(tables, Mapping) or not isinstance(columns, Mapping):
        return False
    if "inpat_prescription" not in tables or "inpat_prescription_item" not in tables:
        return False

    read_contract = frozen.get("read_contract")
    explicitly_retained = (
        isinstance(read_contract, Mapping)
        and read_contract.get("discharge_prescription_retained") is True
    )
    rx_columns = set(columns.get("inpat_prescription") or ())
    item_columns = set(columns.get("inpat_prescription_item") or ())
    rx_rows = tables.get("inpat_prescription")
    item_rows = tables.get("inpat_prescription_item")
    if not isinstance(rx_rows, Sequence) or isinstance(rx_rows, (str, bytes)):
        return False
    if not isinstance(item_rows, Sequence) or isinstance(item_rows, (str, bytes)):
        return False

    if "prescription_id" not in rx_columns or "prescription_id" not in item_columns:
        return False

    if explicitly_retained:
        return True

    if not rx_rows and not item_rows:
        return False
    if any(
        isinstance(row, Mapping)
        and (
            not _raw_text(row.get("prescription_id"))
            or ("order_type" in rx_columns and "order_type" not in row)
        )
        for row in rx_rows
    ):
        return False
    expected_item_cols = item_columns & _VIEWER_ITEM_DETAIL_FIELDS
    if item_rows and not expected_item_cols:
        return False
    if any(
        isinstance(row, Mapping)
        and any(col not in row for col in (expected_item_cols | {"prescription_id"}))
        for row in item_rows
    ):
        return False
    return True


def has_retained_discharge_prescriptions(
    frozen: Mapping[str, Any],
    identity: tuple[str, str, str] | None = None,
) -> bool:
    """判断历史快照是否保留了可查看的处方数据（含 optional_views、tables 或已冻结 queries）。"""
    if _extract_optional_view_from_frozen(frozen) is not None:
        return True
    if _has_retained_tables_in_frozen(frozen):
        return True
    resolved_identity = identity
    if resolved_identity is None:
        raw_identity = frozen.get("identity")
        if isinstance(raw_identity, Sequence) and not isinstance(raw_identity, (str, bytes)) and len(raw_identity) == 3:
            resolved_identity = (
                str(raw_identity[0]),
                str(raw_identity[1]),
                str(raw_identity[2]),
            )
    if resolved_identity is not None and _extract_frozen_queries_from_snapshot(frozen, resolved_identity) is not None:
        return True
    return False


def not_retained_discharge_prescriptions_payload() -> dict[str, Any]:
    return {
        "availability_status": "not_retained",
        "material_source": "historical_snapshot",
        "is_truncated": False,
        "message": HISTORICAL_PRESCRIPTION_NOT_RETAINED_MESSAGE,
        "prescriptions": [],
        "total_prescriptions": 0,
        "total_items": 0,
    }


def validity_unverifiable_discharge_prescriptions_payload(
    material_source: str,
) -> dict[str, Any]:
    return {
        "availability_status": "validity_unverifiable",
        "material_source": material_source,
        "is_truncated": False,
        "message": VALIDITY_UNVERIFIABLE_DISCHARGE_PRESCRIPTION_MESSAGE,
        "prescriptions": [],
        "total_prescriptions": 0,
        "total_items": 0,
    }


def _frozen_rows_validity_verifiable(
    *,
    rx_rows: Sequence[Mapping[str, Any]],
    item_rows: Sequence[Mapping[str, Any]],
    rx_meta_cols: set[str],
    item_meta_cols: set[str],
    require_meta_columns_when_empty: bool = False,
    is_partial_columns: bool = False,
) -> bool:
    """校验历史快照中提取出的处方表头与明细是否具备完整有效性字段（防止缺列或残缺空表头误判）。"""
    header_required = set(_HEADER_REQUIRED_VALIDITY_FIELDS) | (
        set(_HEADER_CONDITIONAL_VALIDITY_FIELDS) & rx_meta_cols
    )
    item_required = set(_ITEM_REQUIRED_VALIDITY_FIELDS) | (
        set(_ITEM_CONDITIONAL_VALIDITY_FIELDS) & item_meta_cols
    )

    if not rx_rows:
        # 标记仅部分列可读、或表头为空却存在孤立明细行时，无法证明“确实无处方”。
        if is_partial_columns or bool(item_rows):
            return False
        if require_meta_columns_when_empty and rx_meta_cols and not header_required.issubset(rx_meta_cols):
            return False

    for row in rx_rows:
        if not isinstance(row, Mapping):
            continue
        if not header_required.issubset(row.keys()):
            return False
    for row in item_rows:
        if not isinstance(row, Mapping):
            continue
        if not item_required.issubset(row.keys()):
            return False
    return True


def load_frozen_discharge_prescriptions(
    frozen: Mapping[str, Any],
    identity: tuple[str, str, str],
) -> dict[str, Any]:
    """仅从已冻结的任务快照读取历史出院带药处方；绝不回查当前库。"""
    case_material.identity_check(frozen, identity)

    columns = frozen.get("columns") if isinstance(frozen.get("columns"), Mapping) else {}
    rx_meta_cols = set(columns.get("inpat_prescription") or ())
    item_meta_cols = set(columns.get("inpat_prescription_item") or ())

    candidates: list[
        tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]], bool, str, bool, bool]
    ] = []

    optional_view = _extract_optional_view_from_frozen(frozen)
    if optional_view is not None:
        rx_rows, item_rows, is_truncated, note, is_partial = optional_view
        candidates.append((rx_rows, item_rows, is_truncated, note, False, is_partial))

    if _has_retained_tables_in_frozen(frozen):
        tables = frozen["tables"]
        candidates.append(
            (tables["inpat_prescription"], tables["inpat_prescription_item"], False, "", True, False)
        )

    for rx_rows, item_rows, is_truncated, note in _extract_all_frozen_queries_from_snapshot(
        frozen, identity
    ):
        candidates.append((rx_rows, item_rows, is_truncated, note, False, False))

    saw_unverifiable = False
    for rx_rows, item_rows, is_truncated, note, require_meta_empty, is_partial in candidates:
        if not _frozen_rows_validity_verifiable(
            rx_rows=rx_rows,
            item_rows=item_rows,
            rx_meta_cols=rx_meta_cols,
            item_meta_cols=item_meta_cols,
            require_meta_columns_when_empty=require_meta_empty,
            is_partial_columns=is_partial,
        ):
            saw_unverifiable = True
            continue
        return build_discharge_prescriptions_payload(
            identity=identity,
            prescription_rows=rx_rows,
            item_rows=item_rows,
            material_source="historical_snapshot",
            is_truncated=is_truncated,
            partial_columns_note=note,
        )

    if saw_unverifiable:
        return validity_unverifiable_discharge_prescriptions_payload("historical_snapshot")

    return not_retained_discharge_prescriptions_payload()


def load_current_discharge_prescriptions(
    *,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    for_draft: bool = False,
) -> dict[str, Any]:
    """从当前业务只读源或客户样本材料副本读取正式出院带药处方。"""
    identity = (
        str(institute_id or "").strip(),
        str(patient_id or "").strip(),
        str(visit_id or "").strip(),
    )
    if not all(identity):
        raise HTTPException(422, "clinical_material_identity_unavailable")

    material_copy = is_material_copy(identity[1], identity[2])
    material_source = "material_copy" if material_copy else "current"
    try:
        schema = material_source_schema(
            strict=clinical_connection.configured(),
            default_schema=assembly.default_source_schema(),
            institute_id=identity[0],
            patient_id=identity[1],
            visit_id=identity[2],
        )
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "clinical_material_identity_unavailable") from None

    read_engine = assembly.resolve_source_engine(schema)
    if read_engine is None:
        raise HTTPException(503, "clinical_source_read_unavailable")

    rx_columns = assembly._get_table_columns(schema, "inpat_prescription")
    item_columns = assembly._get_table_columns(schema, "inpat_prescription_item")
    if not rx_columns or not item_columns:
        return {
            "availability_status": "material_missing",
            "material_source": material_source,
            "is_truncated": False,
            "message": MISSING_DISCHARGE_PRESCRIPTION_MATERIAL_MESSAGE,
            "prescriptions": [],
            "total_prescriptions": 0,
            "total_items": 0,
        }

    with case_material.source_connection(read_engine) as conn:
        prescription_rows, rx_truncated, rx_partial, rx_unverifiable = _select_prescription_view_rows(
            conn,
            schema=schema,
            table="inpat_prescription",
            available_columns=rx_columns,
            identity=identity,
            base_fields=_HEADER_BASE_FIELDS,
            optional_fields=(_HEADER_OPTIONAL_VIEW_FIELDS + (
                "prescribed_time", "reviewed_time", "reviewed_datetime", "canceled_time", "canceled_datetime",
            ) if for_draft else _HEADER_OPTIONAL_VIEW_FIELDS),
            required_validity_fields=_HEADER_REQUIRED_VALIDITY_FIELDS,
            conditional_validity_fields=_HEADER_CONDITIONAL_VALIDITY_FIELDS,
            limit=VIEW_ROW_LIMIT,
        )
        if rx_unverifiable:
            return {
                "availability_status": "validity_unverifiable",
                "material_source": material_source,
                "is_truncated": False,
                "message": VALIDITY_UNVERIFIABLE_DISCHARGE_PRESCRIPTION_MESSAGE,
                "prescriptions": [],
                "total_prescriptions": 0,
                "total_items": 0,
            }
        item_rows, item_truncated, item_partial, item_unverifiable = _select_prescription_view_rows(
            conn,
            schema=schema,
            table="inpat_prescription_item",
            available_columns=item_columns,
            identity=identity,
            base_fields=_ITEM_BASE_FIELDS,
            optional_fields=_ITEM_OPTIONAL_VIEW_FIELDS,
            required_validity_fields=_ITEM_REQUIRED_VALIDITY_FIELDS,
            conditional_validity_fields=_ITEM_CONDITIONAL_VALIDITY_FIELDS,
            limit=VIEW_ROW_LIMIT,
        )
        if item_unverifiable:
            return {
                "availability_status": "validity_unverifiable",
                "material_source": material_source,
                "is_truncated": False,
                "message": VALIDITY_UNVERIFIABLE_DISCHARGE_PRESCRIPTION_MESSAGE,
                "prescriptions": [],
                "total_prescriptions": 0,
                "total_items": 0,
            }

    partial_note = (
        "部分处方扩展字段受当前只读账号列权限限制，未读取字段显示为“未提供”。"
        if (rx_partial or item_partial)
        else ""
    )
    result = build_discharge_prescriptions_payload(
        identity=identity,
        prescription_rows=prescription_rows,
        item_rows=item_rows,
        material_source=material_source,
        is_truncated=rx_truncated or item_truncated,
        partial_columns_note=partial_note,
    )
    if for_draft:
        # 只供起草服务校验，浏览与历史快照不改变返回结构。
        result["_draft_rows"] = (prescription_rows, item_rows)
    return result
