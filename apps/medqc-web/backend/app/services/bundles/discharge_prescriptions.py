"""只读出院带药处方读取与分组装配，仅用于临床核对展示。"""

from __future__ import annotations

from datetime import date, datetime
import re
from typing import Any, Mapping, Sequence

from fastapi import HTTPException

from ...database import clinical_connection
from .. import case_material_snapshot as case_material
from ..luxian_0609.extended_document.discharge_family import (
    _is_effective_discharge_prescription,
)
from ..validation_material_source import is_material_copy, material_source_schema
from . import assembly

HISTORICAL_PRESCRIPTION_NOT_RETAINED_MESSAGE = "本次质控未保存可查看的处方明细"
EMPTY_DISCHARGE_PRESCRIPTION_MESSAGE = "未见出院带药处方"
MISSING_DISCHARGE_PRESCRIPTION_MATERIAL_MESSAGE = "当前病历材料缺少出院带药处方数据"

_ASCII_LETTER_START = re.compile(r"^[A-Za-z%μµ]")
_DIGIT_END = re.compile(r"\d$")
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
    text = str(value).strip()
    return text


def _first_raw(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        if key not in row:
            continue
        text = _raw_text(row.get(key))
        if text:
            return text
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


def build_discharge_prescriptions_payload(
    *,
    identity: tuple[str, str, str],
    prescription_rows: Sequence[Mapping[str, Any]],
    item_rows: Sequence[Mapping[str, Any]],
    material_source: str,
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
        return {
            "availability_status": "empty",
            "material_source": material_source,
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
        if _raw_text(item.get("is_deleted")).lower() in {"1", "true"}:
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

    prescriptions: list[dict[str, Any]] = []
    for prescription_id, header in eligible_headers.items():
        items = grouped_items.get(prescription_id) or []
        if not items:
            continue
        prescriptions.append(
            {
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
                "items": items,
            }
        )

    prescriptions.sort(
        key=lambda group: (group.get("prescribed_datetime") or "", group["prescription_id"])
    )
    total_items = sum(len(group["items"]) for group in prescriptions)
    if total_items == 0:
        return {
            "availability_status": "empty",
            "material_source": material_source,
            "message": EMPTY_DISCHARGE_PRESCRIPTION_MESSAGE,
            "prescriptions": [],
            "total_prescriptions": 0,
            "total_items": 0,
        }

    return {
        "availability_status": "available",
        "material_source": material_source,
        "message": "",
        "prescriptions": prescriptions,
        "total_prescriptions": len(prescriptions),
        "total_items": total_items,
    }


def has_retained_discharge_prescriptions(frozen: Mapping[str, Any]) -> bool:
    """判断历史快照是否实际保留了可供展示的出院带药处方表头与明细。"""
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

    # 兼容未带标记的完整快照测试/导出格式：仅当实际捕获行保留了展示列时放行；
    # 无标记且 0 行表无法区分“本就零张处方”与“旧快照未捕获”，保守返回未保留。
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


def not_retained_discharge_prescriptions_payload() -> dict[str, Any]:
    return {
        "availability_status": "not_retained",
        "material_source": "historical_snapshot",
        "message": HISTORICAL_PRESCRIPTION_NOT_RETAINED_MESSAGE,
        "prescriptions": [],
        "total_prescriptions": 0,
        "total_items": 0,
    }


def load_frozen_discharge_prescriptions(
    frozen: Mapping[str, Any],
    identity: tuple[str, str, str],
) -> dict[str, Any]:
    """仅从已冻结的任务快照读取历史出院带药处方；绝不回查当前库。"""
    case_material.identity_check(frozen, identity)
    if not has_retained_discharge_prescriptions(frozen):
        return not_retained_discharge_prescriptions_payload()

    tables = frozen["tables"]
    return build_discharge_prescriptions_payload(
        identity=identity,
        prescription_rows=tables["inpat_prescription"],
        item_rows=tables["inpat_prescription_item"],
        material_source="historical_snapshot",
    )


def load_current_discharge_prescriptions(
    *,
    institute_id: str,
    patient_id: str,
    visit_id: str,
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
            "message": MISSING_DISCHARGE_PRESCRIPTION_MATERIAL_MESSAGE,
            "prescriptions": [],
            "total_prescriptions": 0,
            "total_items": 0,
        }

    prescription_rows = assembly.select_capture_records(
        schema=schema,
        table="inpat_prescription",
        institute_id=identity[0],
        patient_id=identity[1],
        visit_id=identity[2],
        limit=5000,
    )
    item_rows = assembly.select_capture_records(
        schema=schema,
        table="inpat_prescription_item",
        institute_id=identity[0],
        patient_id=identity[1],
        visit_id=identity[2],
        limit=5000,
    )
    return build_discharge_prescriptions_payload(
        identity=identity,
        prescription_rows=prescription_rows,
        item_rows=item_rows,
        material_source=material_source,
    )
