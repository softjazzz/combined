"""从当前病历同源读取。原出院文书不参与事实提取、版本或模型输入。"""
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from sqlalchemy import column, select, table
from sqlalchemy.exc import ProgrammingError

from .. import case_material_snapshot
from ..bundles import assembly
from ..bundles.current_view import load_current_documents
from ..bundles.discharge_prescriptions import load_current_discharge_prescriptions
from ..clinical_read import filter_pg_readable_columns, is_pg_privilege_or_missing_error
from ..validation_material_source import (
    is_explicitly_invalid_document_status, material_source_schema,
)

Row = dict[str, Any]
BASIC = """name patient_name pat_name sex birthday age age_year age_month admission_datetime discharge_datetime
admission_dept_name discharge_dept_name leaving_hospital_way death_datetime death_time
patient_status discharge_status discharge_type mr_no inpat_no id_card_no contact_name
contact_number contact_telephone currentaddress phone mobile""".split()
_FALLBACK_REG_FIELDS = (
    *BASIC,
    "admission_time",
    "discharge_time",
    "dept_name",
)
DIAGNOSIS = """diagnosis_name diagnosis_code diagnosis_type diagnosis_no diagnosis_main
diagnosis_id diagnosis_source discharge_condition diagnosis_time diagnosis_datetime""".split()
MR_SURGERY = """surgery_id document_id surgery_name surgery_code surgical_level
anesthesia_method surgery_begin_datetime surgery_end_datetime
surgeon first_assistant second_assistant anesthesiologist""".split()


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


def _read(schema, identity, name, fields, limit=1, *, optional=False):
    columns = set(assembly._get_table_columns(schema, name))
    if not columns:
        return []
    if not columns.issuperset(identity):
        if optional:
            return []
        raise HTTPException(409, "临床表缺少完整病例三键，已停止起草")
    wanted = sorted(columns.intersection([*fields, *identity, "is_deleted", "document_status", "documentstatus"]))
    with case_material_snapshot.source_connection(assembly.resolve_source_engine(schema)) as conn:
        readable_wanted = filter_pg_readable_columns(conn, schema, name, wanted)
        if not readable_wanted or not set(readable_wanted).issuperset(identity):
            if optional:
                return []
            readable_wanted = wanted
        source = table(name, *(column(key) for key in readable_wanted), schema=schema)
        query = select(source).where(*(source.c[key] == value for key, value in identity.items()))
        try:
            nested = conn.begin_nested() if hasattr(conn, "begin_nested") else nullcontext()
            with nested:
                rows = conn.execute(query.limit(limit + 1)).mappings().all()
        except ProgrammingError as exc:
            if optional and is_pg_privilege_or_missing_error(exc):
                return []
            raise
    if len(rows) > limit:
        raise HTTPException(409, "病例基础资料不唯一或超出读取范围，请先核实")
    return [dict(row) for row in rows if valid(row)]


def _synthesize_registration(
    identity: dict[str, str],
    adm_rows: list[Row],
    dis_rows: list[Row],
    admission_anchor: str = "",
) -> Row:
    def _pick(rows: list[Row], *keys: str) -> Any:
        for row in rows:
            for key in keys:
                val = row.get(key)
                if val is not None and str(val).strip():
                    return val
        return None

    synth: Row = dict(identity)
    admission_dt = (
        _pick(adm_rows, "admission_datetime", "admission_time")
        or _pick(dis_rows, "admission_datetime", "admission_time")
        or (str(admission_anchor).strip() if str(admission_anchor or "").strip() else None)
    )
    discharge_dt = _pick(dis_rows, "discharge_datetime", "discharge_time")
    adm_dept = (
        _pick(adm_rows, "admission_dept_name", "dept_name")
        or _pick(dis_rows, "admission_dept_name", "dept_name")
    )
    dis_dept = (
        _pick(dis_rows, "discharge_dept_name", "dept_name")
        or _pick(adm_rows, "discharge_dept_name", "dept_name")
    )
    if admission_dt is not None:
        synth["admission_datetime"] = admission_dt
    if discharge_dt is not None:
        synth["discharge_datetime"] = discharge_dt
    if adm_dept is not None:
        synth["admission_dept_name"] = adm_dept
    if dis_dept is not None:
        synth["discharge_dept_name"] = dis_dept
    for key in (
        "name", "patient_name", "pat_name", "sex", "birthday", "age", "age_year", "age_month",
        "mr_no", "inpat_no", "leaving_hospital_way", "discharge_status", "discharge_type",
    ):
        val = _pick(adm_rows, key) or _pick(dis_rows, key)
        if val is not None:
            synth[key] = val
    return synth


def load_material(identity: dict[str, str]) -> Material:
    schema = material_source_schema(
        strict=assembly.clinical_connection.configured(),
        default_schema=assembly.default_source_schema(), **identity,
    )
    registration = _read(schema, identity, "inpat_registration", BASIC)
    frontpage = _read(schema, identity, "mr", BASIC, optional=True)
    current = None
    if not registration and not frontpage:
        adm_rows = _read(schema, identity, "admission_record", _FALLBACK_REG_FIELDS, 20, optional=True)
        dis_rows = _read(schema, identity, "discharge_record", _FALLBACK_REG_FIELDS, 20, optional=True)
        current = load_current_documents(**identity)
        current_docs = list((current or {}).get("documents") or [])
        if not current_docs and not adm_rows and not dis_rows:
            raise HTTPException(404, "未找到匹配的住院登记或首页")
        registration = [
            _synthesize_registration(
                identity,
                adm_rows,
                dis_rows,
                (current.get("current_record") or {}).get("admission_time", ""),
            )
        ]
    diagnoses = []
    for name in ("mr_diagnosis", "diagnosis"):
        if name == "mr_diagnosis" and schema == "cdm" and assembly.clinical_connection.configured():
            continue
        rows = _read(schema, identity, name, DIAGNOSIS, 1000, optional=(name == "mr_diagnosis"))
        diagnoses.extend({**row, "table": name} for row in rows)
    admission_sources = []
    for name in ("admission_record", "first_course_record"):
        rows = _read(schema, identity, name + "_diagnosis", [*DIAGNOSIS, "document_id"], 1000, optional=True)
        admission_sources.extend({**row, "document_type": name} for row in rows)
    if current is None:
        current = load_current_documents(**identity)
    documents = list(current["documents"])
    # 补充病案首页结构化手术/操作明细（部分病例无 surgery_record 但含 PICC 置管/无创通气等关键操作）。
    mr_surgeries = _read(schema, identity, "mr_surgery", MR_SURGERY, 50, optional=True)
    if mr_surgeries:
        # 移除空壳 mr_surgery 占位，避免空正文干扰，用带业务时间与术式名的结构化条目替代。
        documents = [
            d for d in documents
            if str(d.get("doc_type") or d.get("document_type") or "") != "mr_surgery"
            or str(d.get("content") or "").strip()
        ]
        for idx, row in enumerate(mr_surgeries, 1):
            surg_name = str(row.get("surgery_name") or "").strip()
            surg_time = row.get("surgery_begin_datetime") or row.get("surgery_end_datetime")
            if not surg_name or not surg_time:
                continue
            anesthesia = str(row.get("anesthesia_method") or "").strip()
            detail = f"实施{surg_name}"
            if anesthesia and anesthesia not in {"-", "无", "不适用"}:
                detail += f"（麻醉方式：{anesthesia}）"
            documents.append({
                "doc_type": "mr_surgery",
                "document_type": "mr_surgery",
                "document_id": str(row.get("surgery_id") or row.get("document_id") or f"mr_surgery_{idx}"),
                "title": f"手术/操作：{surg_name}",
                "record_time": surg_time,
                "content": detail + "。",
                "surgery_name": surg_name,
                "surgeon": row.get("surgeon"),
                "first_assistant": row.get("first_assistant"),
                "second_assistant": row.get("second_assistant"),
                "anesthesiologist": row.get("anesthesiologist"),
            })
    # 特殊记录并非所有文书目录都会返回，单独查存在性，不读正文。
    for name in ("daily_death_record", "daily_admission_record", "death_record"):
        documents.extend({"doc_type": name} for _ in _read(schema, identity, name, [], 100, optional=True))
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
