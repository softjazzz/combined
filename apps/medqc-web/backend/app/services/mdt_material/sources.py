"""从已授权病例的同一临床源读取登记、报告与医嘱，不使用速读摘要。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import re
from typing import Any

from fastapi import HTTPException
from sqlalchemy import bindparam, column, inspect, select, table, text

from .. import case_material_snapshot as material
from .. import primary_material_projection as primary
from ..bundles import assembly
from ..clinical_source_contract import KEYS
from ..validation_material_source import (
    capture_validation_material,
    is_explicitly_invalid_document_status,
    is_material_copy,
    material_document_sql_filter,
    material_source_schema,
)
from .snapshot import parse_time


@dataclass(frozen=True)
class SourceSet:
    availability: dict[str, str]
    labs: list[dict]
    exams: list[dict]
    orders: list[dict]
    binding_key: str
    missing_tables: tuple[str, ...] = ()
    stopped_orders: list[dict] = field(default_factory=list)
    diagnoses: list[dict] = field(default_factory=list)
    missing_optional_tables: tuple[str, ...] = ()
    order_stop_info_available: bool = True
    drug_order_source_connected: bool = True
    unconfirmed_order_count: int = 0
    confirmed_active_order_count: int = 0


_REG = "inpat_registration"
_ADM = "admission_record"
_DIS = "discharge_record"
_IDENTIFIERS = (
    "name",
    "patient_name",
    "mr_no",
    "inpat_no",
    "id_card_no",
    "telephone",
    "address",
    "contact_name",
    "contact_telephone",
)
_LAB = "labtest_item_report"
_LAB_MASTER = "labtest_master"
_EXAM = "exam_item_report"
_PATH = "pathology_exam_report"
_ORDER = "inpat_drug_order"
_DIAG = "diagnosis"
_DIAG_ADM = "admission_record_diagnosis"
_DIAG_FC = "first_course_record_diagnosis"
_DIAG_DIS = "discharge_record_diagnosis"
_DIAG_MR = "mr_diagnosis"
_DIAG_TABLES = (_DIAG, _DIAG_ADM, _DIAG_FC, _DIAG_DIS, _DIAG_MR)
_DIAG_FIELDS = (
    "document_id",
    "diagnosis_id",
    "diagnosis_type",
    "diagnosis_no",
    "diagnosis_name",
    "diagnosis_code",
    "diagnosis_source",
    "diagnosis_main",
    "main_diag_flag",
    "diagnosis_time",
    "diagnosis_datetime",
    "record_time",
    "last_modified_time",
    "last_modified_datetime",
    "record_status",
    "document_status",
    "is_deleted",
)
_REPORT_TIMES = ("report_time", "report_datetime")
_REPORT_EDITS = ("review_datetime", "submit_datetime", "last_modified_datetime", "available_at")
_REPORT_STATUS = ("report_status", "document_status", "documentstatus")
_REPORT = (*_REPORT_TIMES, *_REPORT_EDITS, *_REPORT_STATUS, "document_id")
_ACTIVE_ORDER_STATUSES = frozenset({"执行", "已执行", "在执行", "执行中", "进行中", "在用", "active"})
_STOPS = ("stop_datetime", "stop_time", "order_stop_datetime", "end_datetime", "planned_end_datetime")
_FIELDS = {
    _REG: (
        "admission_datetime",
        "discharge_datetime",
        "admission_dept_name",
        "discharge_dept_name",
        "sex",
        "age_year",
        "age_month",
        "age",
    ),
    _ADM: (
        "admission_datetime",
        "dept_name",
        "document_status",
        "documentstatus",
        "record_time",
        "record_datetime",
        "submit_datetime",
    ),
    _DIS: (
        "discharge_datetime",
        "discharge_time",
        "dept_name",
        "document_status",
        "documentstatus",
        "record_time",
        "submit_datetime",
    ),
    _LAB: (
        *_REPORT,
        "test_id",
        "report_id",
        "item_id",
        "item_no",
        "item_code",
        "item_name",
        "item_abbreviation",
        "result",
        "unit",
        "abnormal_indicator",
        "reference_range",
        "referencevalue_min",
        "referencevalue_max",
        "specimen",
        "specimen_name",
        "sample_type",
    ),
    _LAB_MASTER: (
        "test_id",
        "order_id",
        "specimen",
        "specimen_name",
        "sample_type",
        "labtest_subject",
        "labtest_cause",
        "report_datetime",
    ),
    _DIAG: _DIAG_FIELDS,
    _DIAG_ADM: _DIAG_FIELDS,
    _DIAG_FC: _DIAG_FIELDS,
    _DIAG_DIS: _DIAG_FIELDS,
    _DIAG_MR: _DIAG_FIELDS,
    _EXAM: (
        *_REPORT,
        "exam_id",
        "exam_name",
        "exam_item_name",
        "item_name",
        "document_title",
        "exam_type",
        "exam_conclusion",
        "conclusion",
        "exam_impression",
        "impression",
        "diagnosis",
        "exam_result",
    ),
    _PATH: (*_REPORT, "pathology_exam_id", "pathology_id", "specimen_name", "diagnosis"),
    _ORDER: (
        "order_id",
        "prescribed_datetime",
        "planned_start_datetime",
        "start_time",
        "carried_datetime",
        *_STOPS,
        "available_at",
        "last_modified_datetime",
        "canceled_datetime",
        "order_status",
        "repeat_indicator",
        "drug_code",
        "generic_name",
        "brand_name",
        "drug_name",
        "single_dose",
        "single_dose_unit",
        "drug_frequency",
        "drug_apply_method",
    ),
}


@contextmanager
def _connection(schema: str):
    if material.current() is not None:
        yield None
        return
    engine = assembly.resolve_source_engine(schema)
    with material.source_connection(engine) as conn:
        # 有捕获上下文时沿用其只读事务，不重开连接。
        if material.context() is not None:
            yield conn
            return
        conn = conn.execution_options(isolation_level="REPEATABLE READ")
        with conn.begin():
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            conn.exec_driver_sql("SET LOCAL statement_timeout=10000")
            yield conn


@contextmanager
def read_scope(identity: tuple[str, str, str]):
    """复用权威投影的只读事务。未启用投影的来源也用同一连接读取登记、文书和报告。"""
    with primary.live_context(identity):
        if material.context() is not None:
            material.identity_check(material.context(), identity)
            yield
            return
        schema = material_source_schema(
            default_schema=assembly.default_source_schema(), **dict(zip(KEYS, identity))
        )
        with _connection(schema) as conn:
            state = {
                "identity": list(identity),
                "binding": material.source_binding(identity),
                "schema": schema,
                "engine": conn.engine,
                "connection": conn,
                "columns": {},
                "tables": {},
                "queries": {},
            }
            if is_material_copy(identity[1], identity[2]):
                captured = capture_validation_material(conn, identity)
                state["validation_material"] = captured
                state["schema"] = captured["schema"]
            with material.recording(state):
                yield


def _check_keys(columns):
    if not set(KEYS).issubset(columns):
        raise PermissionError


def _read_live(conn, inspector, schema, name, case, for_model=False):
    # 仅模型出站和院外导出的身份门禁需要直接标识。普通准备和展示不读取这些字段。
    if not inspector.has_table(name, schema=schema):
        return None
    columns = {col["name"] for col in inspector.get_columns(name, schema=schema)}
    _check_keys(columns)
    extra_keys = _IDENTIFIERS if for_model and name in (_REG, _ADM, _DIS) else ()
    selected = [key for key in (*KEYS, *_FIELDS[name], *extra_keys) if key in columns]
    source = table(name, *(column(key) for key in selected), schema=schema)
    query = select(source).where(*(source.c[key] == bindparam(key) for key in KEYS))
    extra, params = material_document_sql_filter(
        source_schema=schema,
        source_table=name,
        source_columns=columns,
        **case,
    )
    if extra:
        query = query.where(text("TRUE" + extra))
    return conn.execute(query, {**case, **params}).mappings().all()


def _read_frozen(schema, name, identity):
    columns = material.frozen_columns(schema, name)
    rows = material.frozen_rows(schema, name, identity, limit=None)
    if not columns and not rows:
        return None
    _check_keys(columns)
    status = material.current().get("automatic_material", {}).get("sources", {}).get(name, {})
    if status.get("status") == "columns_missing":
        return None
    return rows


def _read(
    identity: tuple[str, str, str],
    names: tuple[str, ...],
    *,
    for_model=False,
    optional: tuple[str, ...] = (),
):
    try:
        if not all(isinstance(value, str) and value.strip() for value in identity):
            raise PermissionError
        case = dict(zip(KEYS, identity))
        binding = material.source_binding(identity)
        context = material.context()
        if context is not None:
            material.identity_check(context, identity)
        schema = material_source_schema(default_schema=assembly.default_source_schema(), **case)
        if context is not None and schema != context["schema"]:
            raise PermissionError
        tables = {}
        with _connection(schema) as conn:
            inspector = inspect(conn) if conn is not None else None
            for name in names:
                rows = (
                    _read_frozen(schema, name, identity)
                    if conn is None
                    else _read_live(conn, inspector, schema, name, case, for_model)
                )
                if rows is not None:
                    material.validate_table_identity(name, KEYS, identity, rows)
                tables[name] = rows
            for name in optional:
                rows = (
                    _read_optional_frozen(schema, name, identity)
                    if conn is None
                    else _read_live(conn, inspector, schema, name, case, False)
                )
                if rows is not None:
                    material.validate_table_identity(name, KEYS, identity, rows)
                tables[name] = rows
        if binding != material.source_binding(identity):
            raise PermissionError
        return binding, tables
    except Exception as exc:
        original = getattr(exc, "orig", exc)
        denied = (
            isinstance(exc, PermissionError)
            or getattr(original, "pgcode", None) == "42501"
            or getattr(original, "sqlstate", None) == "42501"
            or isinstance(exc, HTTPException)
            and exc.status_code in (401, 403)
            or isinstance(exc, material.MaterialSnapshotError)
            and str(exc) in {"material_identity_or_source_mismatch", "material_schema_mismatch"}
        )
        if denied:
            raise HTTPException(403, "无权访问该病例资料") from None
        raise HTTPException(503, "病例资料读取失败") from None


def _valid_doc_rows(rows) -> list[dict]:
    valid = []
    for row in rows or ():
        if any(is_explicitly_invalid_document_status(_value(row, key)) for key in ("document_status", "documentstatus")):
            continue
        valid.append(row)
    return valid


def _read_optional_frozen(schema, name, identity):
    captured = material.current()
    if captured is None or name not in (captured.get("tables") or {}):
        return None
    return _read_frozen(schema, name, identity)


def _fill_registration_fallbacks(
    result: dict,
    *,
    identity: tuple[str, str, str],
    for_model: bool,
) -> dict:
    need_adm = (
        parse_time(result.get("admission_datetime")) is None
        or not str(result.get("admission_dept_name") or "").strip()
        or (for_model and not any(str(result.get(k) or "").strip() for k in ("name", "patient_name", "mr_no", "inpat_no")))
    )
    need_dis = parse_time(result.get("discharge_datetime")) is None
    extra_names = tuple(
        name for name, needed in ((_ADM, need_adm), (_DIS, need_dis or need_adm)) if needed
    )
    if not extra_names:
        return result
    if material.current() is not None:
        captured = material.current()
        schema = captured.get("schema", "")
        tables = {name: _read_optional_frozen(schema, name, identity) for name in extra_names}
        for name, rows in tables.items():
            if rows is not None:
                material.validate_table_identity(name, KEYS, identity, rows)
    else:
        _, tables = _read(identity, extra_names, for_model=for_model)

    adm_rows = _valid_doc_rows(tables.get(_ADM))
    dis_rows = _valid_doc_rows(tables.get(_DIS))

    if parse_time(result.get("admission_datetime")) is None:
        dated = [
            (dt, row["admission_datetime"])
            for row in adm_rows
            if (dt := parse_time(row.get("admission_datetime"))) is not None
        ]
        if dated:
            result["admission_datetime"] = min(dated, key=lambda item: item[0])[1]

    if not str(result.get("admission_dept_name") or "").strip():
        for row in (*adm_rows, *dis_rows):
            if dept := _value(row, "dept_name"):
                result["admission_dept_name"] = dept
                break

    if parse_time(result.get("discharge_datetime")) is None:
        adm_dt = parse_time(result.get("admission_datetime"))
        candidates = []
        for row in dis_rows:
            for key in ("discharge_datetime", "discharge_time"):
                raw_val = row.get(key)
                dt = parse_time(raw_val)
                if dt is not None and (adm_dt is None or dt >= adm_dt):
                    candidates.append((dt, raw_val))
                    break
        if candidates:
            result["discharge_datetime"] = max(candidates, key=lambda item: item[0])[1]

    if for_model:
        for row in (*adm_rows, *dis_rows):
            for key in _IDENTIFIERS:
                if not str(result.get(key) or "").strip() and row.get(key) not in (None, ""):
                    val = str(row.get(key)).strip()
                    if val:
                        result[key] = val
    return result


_REG_CORE_FIELDS = ("admission_datetime", "discharge_datetime", "admission_dept_name")
_REG_DEMOGRAPHIC_FIELDS = ("discharge_dept_name", "sex", "age_year", "age_month", "age")


def load_registration(*, institute_id: str, patient_id: str, visit_id: str, for_model: bool = False) -> dict:
    identity = (institute_id, patient_id, visit_id)
    _, data = _read(identity, (_REG,), for_model=for_model)
    rows = data[_REG]
    if rows is not None and not rows:
        raise HTTPException(404, "未找到住院登记")
    if rows is None or len(rows) != 1:
        raise HTTPException(503, "无法确定住院登记")
    fields = (*KEYS, *_REG_CORE_FIELDS, *(_IDENTIFIERS if for_model else ()))
    result = {key: rows[0].get(key) for key in fields}
    for key in _REG_DEMOGRAPHIC_FIELDS:
        val = rows[0].get(key)
        if val not in (None, ""):
            result[key] = val
    return _fill_registration_fallbacks(result, identity=identity, for_model=for_model)


def _value(row, *fields) -> str:
    for key in fields:
        raw = row.get(key)
        if raw is not None and (value := str(raw).strip()):
            return value
    return ""


def _report_times(row) -> tuple[datetime, datetime] | None:
    # 不能用采样、申请、同步时间证明当时已出报告；显式的晚审、晚改也必须考虑。
    for key in _REPORT_STATUS:
        status = _value(row, key)
        if is_explicitly_invalid_document_status(status) or status in {
            "草稿",
            "待报告",
            "待审核",
            "审核中",
            "未完成",
            "未发布",
            "待发布",
        }:
            return None
    reported = parse_time(_value(row, *_REPORT_TIMES))
    if reported is None:
        return None
    available = reported
    for key in (*_REPORT_TIMES, *_REPORT_EDITS):
        if _value(row, key):
            when = parse_time(row[key])
            if when is None:
                return None
            available = max(available, when)
    return reported, available


_LAB_RANGE_TEXT = re.compile(r"\d\s*[-~～–—至]\s*\d")


def _build_master_specimen_index(
    master_rows: list | None,
    *,
    identity: tuple[str, str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """按同机构、同患者、同就诊、同 test_id 确定性聚合主表标本集合（与行顺序完全无关）。"""
    index: dict[str, dict[str, set[str]]] = {}
    for mrow in master_rows or ():
        if not isinstance(mrow, Mapping):
            continue
        if identity is not None:
            row_inst = _value(mrow, "institute_id")
            row_pat = _value(mrow, "patient_id")
            row_vis = _value(mrow, "visit_id")
            if (
                (row_inst and row_inst != identity[0])
                or (row_pat and row_pat != identity[1])
                or (row_vis and row_vis != identity[2])
            ):
                continue
        tid = _value(mrow, "test_id")
        if not tid:
            continue
        bucket = index.setdefault(tid, {"specimens": set(), "subjects": set()})
        spec = _value(mrow, "specimen", "specimen_name", "sample_type")
        if spec:
            bucket["specimens"].add(spec)
        subj = _value(mrow, "labtest_subject")
        if subj:
            bucket["subjects"].add(subj)
    return index


def _lab(row, master_by_test_id: dict[str, dict] | None = None) -> dict:
    ref = _value(row, "reference_range")
    low, high = _value(row, "referencevalue_min"), _value(row, "referencevalue_max")
    if not ref and (low or high):
        if not low and _LAB_RANGE_TEXT.search(high):
            ref = high
        elif not high and _LAB_RANGE_TEXT.search(low):
            ref = low
        else:
            ref = f"{low or '—'}-{high or '—'}"
    test_id = _value(row, "test_id")
    # 严格按同一病例同命名空间 test_id 关联检验主表获取真实标本类型；
    # 仅在主表存在唯一明确标本时补充，多条冲突绝不按输入顺序任取一条，主从矛盾绝不静默覆盖。
    master_info = (master_by_test_id or {}).get(test_id) if test_id else None
    master_specs: set[str] = set()
    labtest_subject = ""
    if isinstance(master_info, Mapping):
        if "specimens" in master_info:
            master_specs = set(master_info.get("specimens") or ())
            subjects = sorted(master_info.get("subjects") or ())
            labtest_subject = subjects[0] if len(subjects) == 1 else ""
        else:
            single_spec = _value(master_info, "specimen", "specimen_name", "sample_type")
            if single_spec:
                master_specs.add(single_spec)
            labtest_subject = _value(master_info, "labtest_subject")
    detail_specimen = _value(row, "specimen", "specimen_name", "sample_type")
    specimen = ""
    specimen_status = ""
    if detail_specimen:
        specimen = detail_specimen
        if len(master_specs) > 1 or (len(master_specs) == 1 and detail_specimen not in master_specs):
            specimen_status = "conflict"
    else:
        if len(master_specs) == 1:
            specimen = next(iter(master_specs))
        elif len(master_specs) > 1:
            specimen_status = "conflict"
    item = {
        "record_id": _value(row, "document_id", "report_id", "test_id"),
        "item_code": _value(row, "item_code"),
        "item_name": _value(row, "item_name", "item_abbreviation"),
        "item_id": _value(row, "item_id"),
        "item_no": _value(row, "item_no"),
        "value": _value(row, "result"),
        "unit": _value(row, "unit"),
        "abnormal_indicator": _value(row, "abnormal_indicator"),
        "reference_range": ref,
    }
    if specimen:
        item["specimen"] = specimen
    if specimen_status:
        item["specimen_status"] = specimen_status
    if labtest_subject:
        item["labtest_subject"] = labtest_subject
    return item


def _exam(name, row) -> dict:
    if name == _PATH:
        return {
            "record_id": _value(row, "pathology_exam_id", "document_id", "pathology_id"),
            "exam_id": _value(row, "pathology_exam_id"),
            "pathology_id": _value(row, "pathology_id"),
            "exam_name": _value(row, "specimen_name") or "病理检查",
            "conclusion": _value(row, "diagnosis"),
        }
    return {
        "record_id": _value(row, "document_id", "exam_id"),
        "exam_id": _value(row, "exam_id"),
        "exam_name": _value(row, "exam_name", "exam_item_name", "item_name", "document_title", "exam_type")
        or "检查报告",
        "conclusion": _value(
            row, "exam_conclusion", "conclusion", "exam_impression", "impression", "diagnosis", "exam_result"
        ),
    }


def _reports(name, rows, cutoff, *, master_by_test_id: dict[str, dict] | None = None):
    for row in rows:
        times = _report_times(row)
        if times is None or times[1] >= cutoff:
            continue
        if name == _LAB:
            item = _lab(row, master_by_test_id=master_by_test_id)
            if not item["value"] or not (item["item_code"] or item["item_name"]):
                continue
        else:
            item = _exam(name, row)
            if not item["conclusion"]:
                continue
        if item["record_id"]:
            yield {**item, "source_table": name, "report_time": times[0], "available_at": times[1]}


def _order(row, cutoff):
    opened = parse_time(row.get("prescribed_datetime"))
    if opened is None or opened >= cutoff or _value(row, "repeat_indicator") not in {"1", "长期"}:
        return None
    available = opened
    for key in ("planned_start_datetime", "start_time", "available_at"):
        if _value(row, key):
            start = parse_time(row[key])
            if start is None or start >= cutoff:
                return None
            available = max(available, start)
    endings = set()
    stopped_at = None
    for key in (*_STOPS, "canceled_datetime"):
        if _value(row, key):
            end = parse_time(row[key])
            if end is None or end < opened:
                return None
            if end < cutoff:
                if key == "canceled_datetime":
                    return None
                if key != "planned_end_datetime":
                    if stopped_at is not None and stopped_at != end:
                        return None
                    stopped_at = end
            if key != "planned_end_datetime":
                endings.add(end)
    if _value(row, "last_modified_datetime"):
        changed = parse_time(row["last_modified_datetime"])
        if changed is None:
            return None
        if changed not in endings:
            if changed >= cutoff:
                return None
            available = max(available, changed)
    # 终态本身没有历史时点。明确的撤销/停止发生在截止之后，不能据其否定当时有效的医嘱。
    status = _value(row, "order_status")
    if is_explicitly_invalid_document_status(status) and not _value(row, "canceled_datetime"):
        return None
    if status in {"已停", "停止", "已停止", "停嘱", "已停嘱", "已结束"} and not _value(row, *_STOPS):
        return None
    drug = _value(row, "generic_name", "brand_name", "drug_name")
    if not drug or not _value(row, "order_id"):
        return None
    if stopped_at is not None:
        if stopped_at < opened or any(
            parse_time(row.get(k)) and parse_time(row[k]) > stopped_at
            for k in ("planned_start_datetime", "start_time")
        ):
            return None
        return {
            "record_id": _value(row, "order_id"),
            "source_table": _ORDER,
            "available_at": max(available, stopped_at),
            "stopped_at": stopped_at,
            "prescribed_datetime": opened,
            "drug_name": drug,
        }
    planned_end = parse_time(row.get("planned_end_datetime"))
    if planned_end is not None and planned_end < cutoff:
        return None
    carried_raw = _value(row, "carried_datetime")
    carried_at = parse_time(carried_raw) if carried_raw else None
    # 若存在明确执行时间戳，严格受 cutoff 限制：未来执行时刻（>= cutoff）严禁被当前状态“已执行”倒灌为在用。
    if carried_raw:
        order_confirmed_active = carried_at is not None and opened <= carried_at < cutoff
    else:
        order_confirmed_active = status.lower() in _ACTIVE_ORDER_STATUSES or status in _ACTIVE_ORDER_STATUSES
    return {
        "record_id": _value(row, "order_id"),
        "source_table": _ORDER,
        "available_at": available,
        "prescribed_datetime": opened,
        "drug_code": _value(row, "drug_code"),
        "drug_name": drug,
        "dose": _value(row, "single_dose"),
        "unit": _value(row, "single_dose_unit"),
        "frequency": _value(row, "drug_frequency"),
        "route": _value(row, "drug_apply_method"),
        "order_confirmed_active": order_confirmed_active,
        "evidence_status": "已证实执行" if order_confirmed_active else "已开立，执行与停用待核实",
    }


def _sort_key(row: dict[str, Any]):
    # 同时点同报告可能有多个项目，稳定顺序保证重新选择锚点时指纹一致。
    clock = row["prescribed_datetime"] if row["source_table"] == _ORDER else row["report_time"]
    return clock, row["source_table"], row["record_id"], tuple(row.values())


_DIAG_SOURCE_LABELS = {
    _DIAG: "临床诊断表",
    _DIAG_ADM: "入院记录",
    _DIAG_FC: "首次病程",
    _DIAG_DIS: "出院记录",
    _DIAG_MR: "病案首页",
}
_DIAG_MULTI_SPLIT = re.compile(r"[；;\n]+|(?<=\S)(?<!\d)\s*(?=\d{1,2}[、.．]\s*[\u4e00-\u9fff])")
_DIAG_LEADING_NUM = re.compile(r"^[（(]?\d{1,2}[）)、.．]\s*")


def _extract_structured_diagnoses(
    tables: dict[str, list | None],
    *,
    cutoff_time: datetime,
    discharge_time: datetime | None = None,
    allowed_doc_ids: set[str] | None = None,
) -> list[dict]:
    """从结构化诊断表严格按截止时点读取原始诊断（绝不泄露截止后出院/首页诊断）。"""
    post_discharge_ok = discharge_time is not None and cutoff_time >= discharge_time
    results: list[dict] = []
    seen: set[tuple[str, str, str]] = set()

    for table_name in (_DIAG_ADM, _DIAG_FC, _DIAG, _DIAG_DIS, _DIAG_MR):
        rows = tables.get(table_name) or []
        if not rows:
            continue
        if table_name in (_DIAG_DIS, _DIAG_MR) and not post_discharge_ok:
            continue
        for row in rows:
            deleted = str(row.get("is_deleted") or "").strip().lower()
            if deleted in {"1", "true", "t", "yes"}:
                continue
            if any(
                is_explicitly_invalid_document_status(_value(row, k))
                for k in ("record_status", "document_status")
            ):
                continue
            raw_name = _value(row, "diagnosis_name")
            if not raw_name:
                continue
            diag_type = _value(row, "diagnosis_type") or (
                "入院诊断"
                if table_name == _DIAG_ADM
                else "出院诊断"
                if table_name == _DIAG_DIS
                else "首次病程诊断"
                if table_name == _DIAG_FC
                else "病案首页诊断"
                if table_name == _DIAG_MR
                else "临床诊断"
            )
            if "出院" in diag_type and not post_discharge_ok:
                continue
            doc_id = _value(row, "document_id")
            diag_dt = (
                parse_time(row.get("diagnosis_time"))
                or parse_time(row.get("diagnosis_datetime"))
                or parse_time(row.get("record_time"))
            )
            # 严格先校验已知越界时间：同快照文书归属绝不可覆盖晚于截止时点的诊断记录。
            if diag_dt is not None and diag_dt >= cutoff_time:
                continue
            if diag_dt is None and table_name != _DIAG_MR:
                if allowed_doc_ids is not None and not (doc_id and doc_id in allowed_doc_ids):
                    continue

            diag_source = _value(row, "diagnosis_source") or _DIAG_SOURCE_LABELS.get(table_name, table_name)
            diag_code = _value(row, "diagnosis_code")
            main_raw = _value(row, "diagnosis_main", "main_diag_flag").lower()
            is_main = main_raw in {"是", "1", "true", "y", "yes", "主诊断", "主要诊断"}
            parts = [p.strip() for p in _DIAG_MULTI_SPLIT.split(raw_name) if p.strip()]
            for part in parts:
                clean_name = _DIAG_LEADING_NUM.sub("", part).strip().lstrip(".。、，,;；:： ").rstrip("；;。")
                if len(clean_name) < 2:
                    continue
                dedup_key = (diag_type, diag_source, "".join(clean_name.split()).lower())
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                results.append(
                    {
                        "diagnosis_name": clean_name,
                        "diagnosis_type": diag_type,
                        "diagnosis_source": diag_source,
                        "diagnosis_code": diag_code,
                        "is_main": is_main,
                        "diagnosis_time": diag_dt.isoformat() if diag_dt else "",
                        "document_id": doc_id,
                        "source_table": table_name,
                    }
                )
    return results


def load_sources(
    *,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    cutoff_time: datetime,
    admission_time: datetime | None = None,
    discharge_time: datetime | None = None,
    allowed_doc_ids: set[str] | None = None,
) -> SourceSet:
    if cutoff_time.utcoffset() is None:
        raise ValueError("截止时间缺少时区")
    identity = (institute_id, patient_id, visit_id)
    core_names = (_LAB, _EXAM, _PATH, _ORDER)
    binding, tables = _read(identity, core_names, optional=(_LAB_MASTER, *_DIAG_TABLES))
    master_by_test_id = _build_master_specimen_index(tables.get(_LAB_MASTER), identity=identity)
    labs = sorted(
        _reports(_LAB, tables[_LAB] or [], cutoff_time, master_by_test_id=master_by_test_id),
        key=_sort_key,
    )
    exams = sorted(
        (item for name in (_EXAM, _PATH) for item in _reports(name, tables[name] or [], cutoff_time)),
        key=_sort_key,
    )
    if admission_time is not None:
        labs = [row for row in labs if row["report_time"] >= admission_time]
        exams = [row for row in exams if row["report_time"] >= admission_time]
    latest = {}
    stopped = []
    raw_order_rows = tables[_ORDER] or []
    for row in raw_order_rows:
        item = _order(row, cutoff_time)
        if item is not None and "stopped_at" in item:
            stopped.append(item)
        elif item is not None:
            key = ("code", item["drug_code"]) if item["drug_code"] else ("name", item["drug_name"])
            if key not in latest or _sort_key(item) > _sort_key(latest[key]):
                latest[key] = item
    orders = sorted(latest.values(), key=_sort_key)
    # 严格区分“长期医嘱来源是否接入”与“具体单条医嘱是否具备执行/停嘱证据”：
    # 每条医嘱状态只由其自身截点前结构化证据决定；部分条目缺执行/停嘱证据不代表整张源表未同步。
    confirmed_active_order_count = sum(1 for item in orders if bool(item.get("order_confirmed_active")))
    unconfirmed_order_count = len(orders) - confirmed_active_order_count
    order_stop_info_available = (not orders) or (unconfirmed_order_count == 0)
    diagnoses = _extract_structured_diagnoses(
        tables,
        cutoff_time=cutoff_time,
        discharge_time=discharge_time,
        allowed_doc_ids=allowed_doc_ids,
    )
    missing = tuple(name for name in core_names if tables.get(name) is None)
    missing_optional = tuple(name for name in (_LAB_MASTER, *_DIAG_TABLES) if tables.get(name) is None)
    drug_order_source_connected = _ORDER not in missing
    availability = {
        key: "available" if rows else "missing" if name in missing else "empty"
        for key, name, rows in (("lab", _LAB, labs), ("exam", _EXAM, exams), ("drug_order", _ORDER, orders))
    }
    return SourceSet(
        availability,
        labs,
        exams,
        orders,
        binding,
        missing,
        sorted(stopped, key=_sort_key),
        diagnoses,
        missing_optional,
        order_stop_info_available,
        drug_order_source_connected,
        unconfirmed_order_count,
        confirmed_active_order_count,
    )
