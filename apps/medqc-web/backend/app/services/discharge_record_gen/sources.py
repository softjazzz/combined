"""从当前病历同源读取。原出院文书不参与事实提取、版本或模型输入。"""
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from sqlalchemy import column, select, table

from .. import case_material_snapshot
from ..bundles import assembly
from ..bundles.current_view import load_current_documents
from ..bundles.discharge_prescriptions import load_current_discharge_prescriptions
from ..validation_material_source import (
    is_explicitly_invalid_document_status, material_source_schema,
)

Row = dict[str, Any]
BASIC = """name patient_name pat_name sex age age_year admission_datetime discharge_datetime
admission_dept_name discharge_dept_name leaving_hospital_way death_datetime death_time
patient_status discharge_status discharge_type mr_no inpat_no id_card_no contact_name
contact_number contact_telephone currentaddress phone mobile""".split()
DIAGNOSIS = """diagnosis_name diagnosis_code diagnosis_type diagnosis_no diagnosis_main
diagnosis_id diagnosis_source discharge_condition diagnosis_time diagnosis_datetime""".split()


@dataclass
class Material:
    identity: dict[str, str]
    registration: Row
    frontpage: Row
    diagnoses: list[Row]
    documents: list[Row]
    prescriptions: Row
    admission_anchor: str = ""
    binding: str = ""
    admission_sources: list[Row] = field(default_factory=list)


def valid(row: Row) -> bool:
    return not (
        row.get("material_selected") is False or row.get("material_rule_usable") is False
        or str(row.get("is_deleted")).lower() in {"1", "true", "是"}
        or is_explicitly_invalid_document_status(row.get("document_status") or row.get("documentstatus"))
    )


def _read(schema, identity, name, fields, limit=1):
    columns = set(assembly._get_table_columns(schema, name))
    if not columns:
        return []
    if not columns.issuperset(identity):
        raise HTTPException(409, "临床表缺少完整病例三键，已停止起草")
    wanted = columns.intersection([*fields, *identity, "is_deleted", "document_status", "documentstatus"])
    source = table(name, *(column(key) for key in sorted(wanted)), schema=schema)
    query = select(source).where(*(source.c[key] == value for key, value in identity.items()))
    with case_material_snapshot.source_connection(assembly.resolve_source_engine(schema)) as conn:
        rows = conn.execute(query.limit(limit + 1)).mappings().all()
    if len(rows) > limit:
        raise HTTPException(409, "病例基础资料不唯一或超出读取范围，请先核实")
    return [dict(row) for row in rows if valid(row)]


def load_material(identity: dict[str, str]) -> Material:
    schema = material_source_schema(
        strict=assembly.clinical_connection.configured(),
        default_schema=assembly.default_source_schema(), **identity,
    )
    registration = _read(schema, identity, "inpat_registration", BASIC)
    frontpage = _read(schema, identity, "mr", BASIC)
    if not registration and not frontpage:
        raise HTTPException(404, "未找到匹配的住院登记或首页")
    diagnoses = []
    for name in ("mr_diagnosis", "diagnosis"):
        if name == "mr_diagnosis" and schema == "cdm" and assembly.clinical_connection.configured():
            continue
        rows = _read(schema, identity, name, DIAGNOSIS, 1000)
        diagnoses.extend({**row, "table": name} for row in rows)
    admission_sources = []
    for name in ("admission_record", "first_course_record"):
        rows = _read(schema, identity, name + "_diagnosis", [*DIAGNOSIS, "document_id"], 1000)
        admission_sources.extend({**row, "document_type": name} for row in rows)
    current = load_current_documents(**identity)
    documents = list(current["documents"])
    # 特殊记录并非所有文书目录都会返回，单独查存在性，不读正文。
    for name in ("daily_death_record", "daily_admission_record", "death_record"):
        documents.extend({"doc_type": name} for _ in _read(schema, identity, name, [], 100))
    for name in ("inpat_prescription", "inpat_prescription_item"):
        columns = set(assembly._get_table_columns(schema, name))
        if columns and not columns.issuperset(identity):
            raise HTTPException(409, "处方表缺少完整病例三键，已停止起草")
    try:
        prescriptions = load_current_discharge_prescriptions(**identity, for_draft=True)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        prescriptions = {"availability_status": "unavailable"}
    return Material(
        identity, next(iter(registration), {}), next(iter(frontpage), {}), diagnoses,
        documents, prescriptions, (current.get("current_record") or {}).get("admission_time", ""),
        case_material_snapshot.source_binding(tuple(identity[k] for k in ("institute_id", "patient_id", "visit_id"))),
        admission_sources,
    )
