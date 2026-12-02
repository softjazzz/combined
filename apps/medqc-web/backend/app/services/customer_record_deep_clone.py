"""
整表 CDM 深拷贝 + 精准差量覆盖 (Full-Table CDM Deep-Clone + Surgical Diff Override).

职责：
1. 跨 Schema / 跨引擎整表读取真实源病历（支持 pdfmat_* 授权验证材料副本与 cdm / 独立只读 CDM）。
2. 动态目录发现（source_schema ∩ target_schema 具备 institute_id + patient_id 的表）。
3. 20 类跨表业务主键 + 非坐标主键 + JSON/JSONB/v2_schema 完整重映射。
4. 跨直接 PII 字段与正文文本的一致性脱敏（严格遵守 varchar 长度限制）。
5. 精准差量变更（delete / update / insert），拒绝静默失败或越权篡改坐标。
6. 单事务 jsonb_populate_recordset 批量写入业务库 local_schema() 下的 CUSTOMER_TEST 隔离区。
7. 零残留清理 cleanup_cloned_case() 供测试与回滚使用。
"""

from __future__ import annotations

import copy
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from psycopg2 import sql as pg_sql
from psycopg2.extras import Json as PgJson
from sqlalchemy import text

from ..database import clinical_connection
from ..database.connection import DB_SCHEMA_MODE, engine as business_engine
from .bundles import assembly as bundle_assembly
from .bundles.assembly import (
    _DOMAIN_BUNDLE_TABLE,
    _SCENE_BUNDLE_TABLE,
    default_source_schema,
)
from .clinical_source_policy import fixed_cdm
from .clinical_sources import ordinary_snapshot
from .customer_test_storage import CustomerTestStorageError, local_schema
from .validation_material_source import MATERIAL_SCHEMA, is_material_copy

CUSTOMER_TEST_INSTITUTE_ID = "CUSTOMER_TEST"
CUSTOMER_TEST_VISIT_PREFIX = "CUSTOMER_TEST_"
COORDINATES = ("institute_id", "patient_id", "visit_id")
ALLOWED_CLONE_MODES = frozenset({"deep_clone_diff", "legacy_flat"})

_BEIJING_TZ = timezone(timedelta(hours=8))

# 与 pdf_material_copy.py 对齐的 20 类跨表临床实体关联键
BUSINESS_IDS = frozenset(
    {
        "document_id",
        "order_id",
        "test_id",
        "test_item_id",
        "test_no",
        "report_id",
        "exam_id",
        "application_id",
        "group_id",
        "pathology_exam_id",
        "pathology_id",
        "diagnosis_id",
        "surgery_id",
        "bloodtrans_id",
        "icu_id",
        "bill_item_id",
        "prescription_id",
        "prescription_item_id",
        "medinsur_receipt_id",
        "medinsur_serial_item_id",
    }
)

PII_DIRECT_FIELDS: dict[str, str] = {
    "name": "patient_name",
    "patient_name": "patient_name",
    "contact_name": "contact_name",
    "mr_no": "mr_no",
    "inpat_no": "mr_no",
    "id_card_no": "id_card_no",
    "identity_no": "id_card_no",
    "insurance_no": "insurance_no",
    "patient_insurance_no": "insurance_no",
    "contact_number": "contact_number",
    "contact_telephone": "contact_number",
    "contact_phone": "contact_number",
    "currentaddress_phone": "contact_number",
    "work_unit_phone": "contact_number",
    "work_telephone": "contact_number",
    "telephone": "contact_number",
    "mobile": "contact_number",
    "phone": "contact_number",
    "currentaddress": "address",
    "currentaddress_detail": "address",
    "currentaddress_town": "address",
    "currentaddress_village": "address",
    "contact_address": "address",
    "household_address": "address",
    "home_address": "address",
    "registered_address": "address",
    "registeredaddress": "address",
    "registeredaddress_detail": "address",
    "registeredaddress_town": "address",
    "registeredaddress_village": "address",
    "present_address": "address",
    "workplace": "address",
    "workplace_detail": "address",
    "workplace_town": "address",
    "workplace_village": "address",
    "address": "address",
    "birthplace": "region_address",
    "birthplace_detail": "address",
    "nativeplace": "region_address",
    "nativeplace_detail": "address",
    "work_unit": "work_unit",
    "currentaddress_zip": "zip_code",
    "currentaddress_postcode": "zip_code",
    "household_address_zip": "zip_code",
    "registeredaddress_postcode": "zip_code",
    "work_unit_zip": "zip_code",
    "workplace_postcode": "zip_code",
    "nativeplace_postcode": "zip_code",
    "birthplace_postcode": "zip_code",
}

_ID_CARD_NO_REGEX = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_MOBILE_PHONE_REGEX = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_LANDLINE_PHONE_REGEX = re.compile(r"(?<!\d)0\d{2,3}[\-－]\d{7,8}(?!\d)")
_ALREADY_MASKED_PREFIX = r"(?!\[(?:脱敏|[^\]\n]{1,16}已脱敏)\])"
_FREE_TEXT_VALUE_CHAR = r'(?:(?!\\[\\"/bfnrtu])[^\n\r；;"])'
_LABELLED_ADDRESS_REGEX = re.compile(
    r"(?P<label>(?:现住址|家庭住址|户籍地址|通讯地址|联系地址|联系人地址|"
    r"工作单位地址|详细地址|住址|地址)\s*[:：]\s*)"
    rf"(?P<value>{_ALREADY_MASKED_PREFIX}{_FREE_TEXT_VALUE_CHAR}{{2,160}})"
)
_LABELLED_WORK_UNIT_REGEX = re.compile(
    r"(?P<label>(?:工作单位|单位名称)\s*[:：]\s*)"
    rf"(?P<value>{_ALREADY_MASKED_PREFIX}{_FREE_TEXT_VALUE_CHAR}{{2,120}})"
)

_NUMERIC_DATA_TYPES = frozenset(
    {
        "smallint",
        "integer",
        "bigint",
        "numeric",
        "decimal",
        "real",
        "double precision",
    }
)
_TEMPORAL_DATA_TYPES = frozenset(
    {
        "date",
        "time without time zone",
        "time with time zone",
        "timestamp without time zone",
        "timestamp with time zone",
    }
)
_TEXT_SCRUB_SKIP_TYPES = _NUMERIC_DATA_TYPES | _TEMPORAL_DATA_TYPES | frozenset({"boolean", "bytea", "uuid"})

_TIME_COLUMN_PRECEDENCE = (
    "record_time",
    "record_datetime",
    "report_time",
    "report_datetime",
    "request_datetime",
    "order_datetime",
    "prescribed_datetime",
    "submit_datetime",
)

_SUBMIT_TIME_COLUMN_PRECEDENCE = (
    "submit_datetime",
    "submit_time",
)

_TITLE_COLUMN_FALLBACKS = (
    "document_title",
    "order_name",
    "generic_name",
    "labtest_subject",
    "exam_type",
    "surgery_name",
)

_SUBMITTER_COLUMN_FALLBACKS = (
    "submitter",
    "prescribed_doctor",
    "request_physician",
    "recorder_sign",
    "doctor_name",
)

_LOGICAL_OPTIONAL_INSERT_KEYS = frozenset(
    {"document_title", "submitter", "record_time", "submit_time"}
)

# 与 assembler.py _MULTI_FIELD_RULES / surgery_record / presurg_discussion 对齐：
# 当用户通过 record_content 覆盖正文时，必须清除冲突的结构化正文列及 v2_schema，
# 防止重建 Bundle 时 assemble_document 优先拼装旧结构化列而静默覆盖用户修改。
_STRUCTURED_TEXT_FIELDS_TO_CLEAR_ON_CONTENT_UPDATE: dict[str, tuple[str, ...]] = {
    "admission_record": (
        "chief_complaint",
        "history_of_present_illness",
        "past_history",
        "personal_history",
        "marital_delivery_history",
        "menstrual_history",
        "family_history",
        "checkup",
        "checkup_special",
        "assist_exam",
    ),
    "first_course_record": (
        "case_characteristic",
        "diagnose_based_on",
        "differential_diagnosis",
        "treatment_plan",
    ),
    "discharge_record": (
        "admission_condition",
        "positive_assist_exam",
        "treatment_course",
        "discharge_condition",
        "discharge_order",
    ),
    "death_record": (
        "admission_condition",
        "treatment_course",
        "death_diagnosis",
        "death_reason",
        "rescue_course",
    ),
    "transfer_in_record": (
        "transfer_purpose",
        "admission_condition",
        "chief_complaint",
        "treatment_course",
        "transfer_treatment_plan",
        "current_situation",
        "note",
    ),
    "transfer_out_record": (
        "transfer_purpose",
        "admission_condition",
        "chief_complaint",
        "treatment_course",
        "current_situation",
        "note",
    ),
    "surgery_record": (
        "surgery_process",
        "presurg_summary",
        "other_content",
    ),
    "presurg_discussion": (
        "host_summary",
    ),
}

_NON_CLONABLE_TABLES = frozenset(
    {
        "ai_frontpage_draft",
        "qc_result",
        "hospitalization_status_projection",
        "visit_index",
    }
)

_NON_CLONABLE_TABLE_PREFIXES = (
    "qc_",
    "sync_",
    "manual_problem_",
    "validation_material_",
    "defect_rectification",
    "alembic_",
)

_CLONABLE_CDM_TABLES = frozenset(
    {
        "patient_information",
        "inpat_registration",
        "mr",
        "mr_surgery",
        "mr_cost",
        "diagnosis",
        "admission_record",
        "discharge_record",
        "first_course_record",
        "daily_course_record",
        "senior_course_record",
        "postsurg_firstcourse_record",
        "consultation_record",
        "rescue_record",
        "transfer_in_record",
        "transfer_out_record",
        "surgery_record",
        "labtest_item_report",
        "exam_master",
        "exam_item_report",
        "diffcase_discussion_record",
        "death_discussion",
        "death_record",
        "handoff_record",
        "handover_record",
        "summary_record",
        "presurg_summary",
        "presurg_discussion",
        "surgery_safecheck_record",
        "surgery_risk_assessment",
        "anesthesia_record",
        "newborn_record",
        "bloodtrans_record",
        "nursing_record",
        "medical_insurance_settlement",
        "medical_insurance_settlement_cost",
        "inpat_drug_order",
        "inpat_nondrug_order",
        "inpat_bill_item",
        "labtest_master",
        "labtest_item",
        "mr_bloodtrans",
        "mr_icu",
        "mr_customize",
        "medinsur_receipt",
        "pathology_exam_master",
        "pathology_exam_report",
        "epidemic_record",
        "outpat_record",
        "surgery_application",
        "docpat_commu_record",
        "daily_admission_record",
        "daily_death_record",
        "preane_surveil_record",
        "postane_surveil_record",
        "surgery_inform_consent",
        "crisis_value_record",
        "blood_application",
        "surgery_inventory_record",
        "inpat_prescription",
        "inpat_prescription_item",
        "discharge_prescription",
        "vital_signs",
        "nursing_assessment",
        "allergy_record",
        "stage_summary",
        "postsurg_record",
    }
)

_TABLE_SPECIFIC_ID_COLUMNS: dict[str, str] = {
    "inpat_nondrug_order": "order_id",
    "inpat_drug_order": "order_id",
    "blood_application": "application_id",
    "surgery_application": "application_id",
    "diagnosis": "diagnosis_id",
    "exam_master": "exam_id",
    "labtest_master": "test_id",
    "pathology_exam_master": "pathology_exam_id",
    "inpat_prescription": "prescription_id",
    "inpat_prescription_item": "prescription_item_id",
    "mr_cost": "bill_item_id",
}

_DOC_ID_MATCH_CANDIDATES = (
    "document_id",
    "order_id",
    "application_id",
    "report_id",
    "exam_id",
    "test_id",
    "test_no",
    "diagnosis_id",
    "surgery_id",
    "prescription_id",
    "pathology_id",
    "pathology_exam_id",
    "bloodtrans_id",
    "icu_id",
)

_COMMON_INHERITABLE_FIELDS = (
    "visit_type",
    "inpat_no",
    "mr_no",
    "name",
    "sex",
    "age_year",
    "age_month",
    "age",
    "dept_name",
    "ward_name",
)


@dataclass(frozen=True)
class CaseIdentity:
    institute_id: str
    patient_id: str
    visit_id: str

    def as_dict(self) -> dict[str, str]:
        return {
            "institute_id": self.institute_id,
            "patient_id": self.patient_id,
            "visit_id": self.visit_id,
        }


@dataclass
class CloneResult:
    target_identity: CaseIdentity
    source_schema: str
    target_schema: str
    tables_copied: dict[str, int]
    total_rows_copied: int
    entity_map_count: int
    diff_receipt: list[dict[str, Any]]
    timings_ms: dict[str, float]
    text_replacements: tuple[tuple[str, str], ...] = ()


def _normalized_key(key: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()


def _new_uuid5(namespace: uuid.UUID, kind: str, value: str) -> str:
    return str(uuid.uuid5(namespace, f"{kind}:{value}"))


def _new_uuid5_for_length(
    namespace: uuid.UUID,
    kind: str,
    value: str,
    *,
    max_len: int | None,
    used: set[str],
) -> str:
    if max_len is None or max_len >= 36:
        candidate = str(uuid.uuid5(namespace, f"{kind}:{value}"))
        used.add(candidate)
        return candidate
    if max_len <= 0:
        raise ValueError(f"Invalid target ID column length: {max_len}")
    salt = 0
    while True:
        seed = f"{kind}:{value}" if salt == 0 else f"{kind}:{value}#{salt}"
        raw_hex = uuid.uuid5(namespace, seed).hex
        candidate = raw_hex if max_len >= 32 else raw_hex[:max_len]
        if candidate not in used:
            used.add(candidate)
            return candidate
        salt += 1


def _new_uuid4_for_column(col_info: Mapping[str, Any] | None) -> str:
    max_len = (col_info or {}).get("length")
    if max_len is None or max_len >= 36:
        return str(uuid.uuid4())
    raw_hex = uuid.uuid4().hex
    return raw_hex if max_len >= 32 else raw_hex[:max_len]


def _is_clonable_cdm_table(table_name: str, schema_name: str) -> bool:
    normalized = str(table_name or "").strip().lower()
    if not normalized:
        return False
    if normalized in _NON_CLONABLE_TABLES:
        return False
    if any(normalized.startswith(prefix) for prefix in _NON_CLONABLE_TABLE_PREFIXES):
        return False
    if str(schema_name or "").strip().lower() == "public":
        return normalized in _CLONABLE_CDM_TABLES
    return True


def _is_auto_increment_column(col_info: Mapping[str, Any] | None) -> bool:
    if not col_info:
        return False
    if col_info.get("generated", False):
        return True
    default_expr = str(col_info.get("default") or "").strip().lower()
    return "nextval(" in default_expr


def _truncate_to_max_len(value: str, max_len: int | None) -> str:
    if max_len is not None and len(value) > max_len:
        return value[:max_len]
    return value


def resolve_source_schema(conn, identity: CaseIdentity) -> str:
    """解析源病历所在的真实 schema（pdfmat_* 授权材料副本或 cdm / 本地 schema）。"""
    if is_material_copy(identity.patient_id, identity.visit_id):
        dialect_name = getattr(getattr(conn, "dialect", None), "name", "")
        use_qc_prefix = DB_SCHEMA_MODE == "split" and dialect_name != "sqlite"
        copies_table = "qc.validation_material_copies" if use_qc_prefix else "validation_material_copies"
        batches_table = "qc.validation_material_batches" if use_qc_prefix else "validation_material_batches"
        row = conn.execute(
            text(
                f"SELECT b.storage_schema FROM {copies_table} c "
                f"JOIN {batches_table} b ON b.id = c.batch_id "
                "WHERE c.institute_id = :i AND c.patient_id = :p AND c.visit_id = :v "
                "AND b.state IN ('material_ready', 'ready') LIMIT 1"
            ),
            {"i": identity.institute_id, "p": identity.patient_id, "v": identity.visit_id},
        ).first()
        if not row or not row[0]:
            raise ValueError(f"PDF material copy not registered: {identity}")
        schema = str(row[0]).strip()
        if not MATERIAL_SCHEMA.fullmatch(schema):
            raise ValueError(f"Invalid PDF material schema: {schema!r}")
        return schema
    if fixed_cdm():
        return "cdm"
    return default_source_schema()


def resolve_source_engine(source_schema: str):
    """
    解析源病历读取引擎：
    - pdfmat_* 已登记 PDF 材料副本始终存储在业务库（business_engine）。
    - 普通 cdm 病历在 fixed_cdm() 模式下显式切入 ordinary_snapshot() 解析独立只读 CDM，
      不受管理路由全局绑定的 legacy_snapshot() 影响；任何来源配置解析失败直接中止复制，
      严禁静默回退业务库（防止误复制业务库同三键旧数据）。
    """
    if MATERIAL_SCHEMA.fullmatch(source_schema):
        resolved = business_engine
    elif fixed_cdm():
        with clinical_connection.selected(ordinary_snapshot()):
            resolved = bundle_assembly.resolve_source_engine(source_schema)
    else:
        resolved = bundle_assembly.resolve_source_engine(source_schema)
    if resolved is None:
        raise CustomerTestStorageError("deep_clone_source_engine_unavailable")
    return resolved


def load_schema_catalog(raw_cur, schema_name: str) -> dict[str, dict[str, Any]]:
    """从指定 PostgreSQL 连接动态加载 schema 下所有包含 (institute_id, patient_id) 的表元数据。"""
    raw_cur.execute(
        """
        SELECT table_name, column_name, data_type, is_nullable,
               character_maximum_length, is_generated, column_default
        FROM information_schema.columns
        WHERE table_schema = %s
        ORDER BY table_name, ordinal_position
        """,
        (schema_name,),
    )
    cat: dict[str, dict[str, Any]] = {}
    for table, col, dtype, nullable, max_len, generated, col_default in raw_cur.fetchall():
        cat.setdefault(table, {"columns": {}, "primary_key": []})["columns"][col] = {
            "type": str(dtype or "").lower(),
            "nullable": nullable == "YES",
            "length": max_len,
            "generated": generated != "NEVER",
            "default": col_default,
        }
    cat = {
        t: info
        for t, info in cat.items()
        if {"institute_id", "patient_id"} <= info["columns"].keys()
        and _is_clonable_cdm_table(t, schema_name)
    }
    raw_cur.execute(
        """
        SELECT t.relname, a.attname
        FROM pg_index i
        JOIN pg_class t ON t.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(i.indkey)
        WHERE i.indisprimary AND n.nspname = %s
        """,
        (schema_name,),
    )
    for table, col in raw_cur.fetchall():
        if table in cat:
            cat[table]["primary_key"].append(col)
    return cat


def fetch_common_cdm_catalog(
    source_cur,
    *,
    source_schema: str,
    target_schema: str = "cdm",
    target_cur=None,
) -> dict[str, dict[str, Any]]:
    """
    动态获取 source_schema ∩ target_schema 中所有具备 (institute_id, patient_id) 的 CDM 表元数据。
    支持源库与目标库为不同 PostgreSQL 实例（分别传入 source_cur 与 target_cur）。
    """
    src_cat = load_schema_catalog(source_cur, source_schema)
    tgt_cat = load_schema_catalog(target_cur if target_cur is not None else source_cur, target_schema)
    return _intersect_schema_catalogs(src_cat, tgt_cat)


def read_source_case_rows(
    raw_cur,
    *,
    source_schema: str,
    catalog: Mapping[str, Mapping[str, Any]],
    identity: CaseIdentity,
) -> dict[str, list[dict[str, Any]]]:
    """整表读取单个就诊在 source_schema 下所有 CDM 表的完整行（保留原生 JSONB 类型表达）。"""
    case_map = identity.as_dict()
    rows_by_table: dict[str, list[dict[str, Any]]] = {}
    for table, info in catalog.items():
        cols = info["columns"]
        keys = [k for k in COORDINATES if k in cols]
        where = pg_sql.SQL(" AND ").join(
            pg_sql.SQL("{} = %s").format(pg_sql.Identifier(k)) for k in keys
        )
        raw_cur.execute(
            pg_sql.SQL("SELECT to_jsonb(t) FROM {}.{} t WHERE ").format(
                pg_sql.Identifier(source_schema), pg_sql.Identifier(table)
            )
            + where,
            tuple(case_map[k] for k in keys),
        )
        fetched = [r[0] for r in raw_cur.fetchall()]
        if fetched:
            rows_by_table[table] = fetched
    return rows_by_table


def _is_remappable_id_column(col_info: Mapping[str, Any] | None) -> bool:
    if not col_info:
        return True
    col_type = str(col_info.get("type") or "").lower()
    return col_type not in _NUMERIC_DATA_TYPES and col_type not in _TEMPORAL_DATA_TYPES and col_type != "boolean"


def build_clone_identity_map(
    *,
    clone_uuid: uuid.UUID,
    source_identity: CaseIdentity,
    target_identity: CaseIdentity,
    source_rows: Mapping[str, list[dict[str, Any]]],
    catalog: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """为所有跨表业务 ID 与非坐标字符串主键生成一一映射（保持同源引用完整性）。"""
    id_fields = set(BUSINESS_IDS)
    for table, records in source_rows.items():
        if records and table in catalog:
            cols = catalog[table]["columns"]
            for pk_col in catalog[table].get("primary_key") or ():
                if pk_col not in COORDINATES and _is_remappable_id_column(cols.get(pk_col)):
                    id_fields.add(pk_col)

    entity_values: set[str] = set()
    min_len_by_val: dict[str, int] = {}
    for table, records in source_rows.items():
        cols = (catalog.get(table) or {}).get("columns") or {}
        for row in records:
            for k, v in row.items():
                col_info = cols.get(k)
                if (
                    k in id_fields
                    and _is_remappable_id_column(col_info)
                    and v is not None
                    and str(v).strip()
                ):
                    raw_val = str(v)
                    entity_values.add(raw_val)
                    col_len = (col_info or {}).get("length")
                    if isinstance(col_len, int) and col_len > 0:
                        prev = min_len_by_val.get(raw_val)
                        if prev is None or col_len < prev:
                            min_len_by_val[raw_val] = col_len

    scope_prefix = f"{source_identity.institute_id}:{source_identity.patient_id}:{source_identity.visit_id}"
    used_mapped_ids: set[str] = set()
    entities = {
        val: _new_uuid5_for_length(
            clone_uuid,
            "entity",
            f"{scope_prefix}:{val}",
            max_len=min_len_by_val.get(val),
            used=used_mapped_ids,
        )
        for val in sorted(entity_values)
    }
    return {
        "institute_id": target_identity.institute_id,
        "patient_id": target_identity.patient_id,
        "visit_id": target_identity.visit_id,
        "id_fields": sorted(id_fields),
        "entities": entities,
    }


def _apply_text_desensitization(
    text_val: str,
    replacements: Sequence[tuple[str, str]],
    *,
    scrub_patterns: bool = True,
) -> str:
    out = text_val
    for raw, masked in replacements:
        if raw and len(raw) >= 2 and raw != masked:
            out = out.replace(raw, masked)
    if scrub_patterns:
        out = _ID_CARD_NO_REGEX.sub("[身份证号已脱敏]", out)
        out = _MOBILE_PHONE_REGEX.sub("[电话号码已脱敏]", out)
        out = _LANDLINE_PHONE_REGEX.sub("[电话号码已脱敏]", out)
        out = _LABELLED_ADDRESS_REGEX.sub(lambda m: f"{m.group('label')}[地址已脱敏]", out)
        out = _LABELLED_WORK_UNIT_REGEX.sub(lambda m: f"{m.group('label')}[工作单位已脱敏]", out)
    return out


_PII_TEXT_MIN_LEN: dict[str, int] = {
    "patient_name": 2,
    "contact_name": 2,
    "mr_no": 2,
    "id_card_no": 4,
    "insurance_no": 4,
    "contact_number": 4,
    "address": 3,
    "region_address": 4,
    "work_unit": 3,
}

# 仅含省/自治区/市/区/县简称（不含具体路、街、镇、村、号、栋、室等定位词）时不加入全文替换，
# 防止把“四川省”“泸州市”“四川省泸县”误替换为占位符破坏“四川省人民医院”等机构名称。
_GENERIC_ADMIN_REGION_ONLY_REGEX = re.compile(
    r"^(?:[\u4e00-\u9fff]{2,6}(?:省|自治区|市|州|盟|地区|县|区)){1,3}$"
)

_ALL_TABLE_EXTRA_PII_COLS = frozenset(
    {
        "contact_name",
        "insurance_no",
        "patient_insurance_no",
        "contact_address",
        "currentaddress",
        "currentaddress_detail",
        "currentaddress_town",
        "currentaddress_village",
        "household_address",
        "home_address",
        "registered_address",
        "registeredaddress",
        "registeredaddress_detail",
        "registeredaddress_town",
        "registeredaddress_village",
        "present_address",
        "workplace",
        "workplace_detail",
        "workplace_town",
        "workplace_village",
        "birthplace_detail",
        "nativeplace_detail",
        "work_unit",
        "work_unit_phone",
        "work_telephone",
        "currentaddress_phone",
        "contact_telephone",
        "contact_phone",
        "contact_number",
        "id_card_no",
        "identity_no",
    }
)


def _build_desensitization_plan(
    *,
    source_rows: Mapping[str, list[dict[str, Any]]],
    mapping: Mapping[str, Any],
    pii_values: Mapping[str, Any] | None = None,
) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """合并源表直接提取的 PII 与调用方传入的 PII，生成一致的脱敏映射与正文替换表。

    注意：
    - 身份主表直接列使用纯汉字 ``脱敏患者`` / ``脱敏患者家属``（匹配 LX0609 隐私守卫的
      ``_KNOWN_CJK_NAME``，避免触发 ``reject_ambiguous_cause_intro`` 误拦正常病程）。
    - 自由文本正文统一替换为 LX0609 规范占位符（``[患者姓名已脱敏]``、``[地址已脱敏]``、
      ``[工作单位已脱敏]`` 等），与身份主表直接列完全正交，确保发送前隐私护栏零自撞拦截。
    """
    masked_patient_name = "脱敏患者"
    pii_masked: dict[str, str] = {
        "patient_name": masked_patient_name,
        "contact_name": "脱敏患者家属",
        "mr_no": str(mapping["visit_id"]),
        "id_card_no": "******************",
        "insurance_no": "************",
        "contact_number": "***********",
        "address": "[脱敏住址]",
        "region_address": "[脱敏住址]",
        "work_unit": "[脱敏单位]",
        "zip_code": "******",
    }
    text_mask_for_kind: dict[str, str] = {
        "patient_name": "[患者姓名已脱敏]",
        "contact_name": "[联系人姓名已脱敏]",
        "mr_no": "[就诊标识已脱敏]",
        "id_card_no": "[身份证号已脱敏]",
        "insurance_no": "[就诊标识已脱敏]",
        "contact_number": "[电话号码已脱敏]",
        "address": "[地址已脱敏]",
        "region_address": "[地址已脱敏]",
        "work_unit": "[工作单位已脱敏]",
    }

    raw_pairs: list[tuple[str, str]] = []
    seen_raw: set[str] = set()

    def _add_raw(kind: str, raw_val: Any) -> None:
        if isinstance(raw_val, (list, tuple, set)):
            for item in raw_val:
                _add_raw(kind, item)
            return
        cleaned = str(raw_val or "").strip()
        min_len = _PII_TEXT_MIN_LEN.get(kind, 2)
        if len(cleaned) < min_len or cleaned in seen_raw:
            return
        if kind in {"address", "region_address"} and _GENERIC_ADMIN_REGION_ONLY_REGEX.fullmatch(cleaned):
            return
        masked = text_mask_for_kind.get(kind)
        if not masked or cleaned == masked or cleaned == pii_masked.get(kind):
            return
        seen_raw.add(cleaned)
        raw_pairs.append((cleaned, masked))

    if pii_values:
        for kind, val in pii_values.items():
            canonical_kind = PII_DIRECT_FIELDS.get(kind, kind)
            if canonical_kind in text_mask_for_kind:
                _add_raw(canonical_kind, val)

    # 自动从源表身份主表及各类文书的联系地址/单位/电话列提取真实 PII，避免漏脱敏
    identity_tables = {"patient_information", "mr", "inpat_registration", "admission_record"}
    for table_name, rows in source_rows.items():
        if not rows:
            continue
        is_identity_table = table_name in identity_tables
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            for col_name, kind in PII_DIRECT_FIELDS.items():
                if not is_identity_table and col_name not in _ALL_TABLE_EXTRA_PII_COLS:
                    continue
                if col_name in row and row[col_name] is not None:
                    _add_raw(kind, row[col_name])

    # 按长度降序替换，防止短词先命中破坏长词
    raw_pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pii_masked, raw_pairs


def _remap_json_value(
    value: Any,
    *,
    mapping: Mapping[str, Any],
    source_identity: CaseIdentity,
    key: str = "",
    text_replacements: Sequence[tuple[str, str]] = (),
    desensitize: bool = False,
) -> Any:
    if isinstance(value, dict):
        entities = mapping["entities"]
        mapped = {}
        for ck, cv in value.items():
            out_k = entities.get(ck, ck) if len(ck) >= 8 else ck
            mapped[out_k] = _remap_json_value(
                cv,
                mapping=mapping,
                source_identity=source_identity,
                key=ck,
                text_replacements=text_replacements,
                desensitize=desensitize,
            )
        return mapped
    if isinstance(value, list):
        return [
            _remap_json_value(
                item,
                mapping=mapping,
                source_identity=source_identity,
                key=key,
                text_replacements=text_replacements,
                desensitize=desensitize,
            )
            for item in value
        ]
    norm = _normalized_key(key)
    norm_singular = norm[:-1] if norm.endswith("_ids") else norm
    src_map = source_identity.as_dict()
    if norm_singular in ("patient_id", "visit_id") and value is not None:
        if str(value) == str(src_map[norm_singular]):
            return mapping[norm_singular]
        return value
    if norm_singular == "institute_id" and value is not None:
        if str(value) == str(src_map["institute_id"]):
            return mapping["institute_id"]
        return value
    if value is not None and str(value).strip():
        str_val = str(value)
        if norm_singular in mapping["id_fields"]:
            return mapping["entities"].get(str_val, value)
        if str_val in mapping["entities"] and any(
            norm_singular.endswith(f"_{field}") for field in mapping["id_fields"]
        ):
            return mapping["entities"][str_val]
    if desensitize and isinstance(value, str) and value.strip():
        return _apply_text_desensitization(value, text_replacements)
    return value


def clone_and_remap_rows(
    source_rows: Mapping[str, list[dict[str, Any]]],
    *,
    source_identity: CaseIdentity,
    mapping: Mapping[str, Any],
    catalog: Mapping[str, Mapping[str, Any]],
    desensitize: bool = True,
    pii_values: Mapping[str, Any] | None = None,
    _desensitization_plan: tuple[dict[str, str], list[tuple[str, str]]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """执行整表深拷贝、坐标与跨表外键重映射，以及可选的一致性脱敏。"""
    src_map = source_identity.as_dict()
    id_field_set = set(mapping["id_fields"])
    entities = mapping["entities"]

    pii_masked: dict[str, str] = {}
    text_replacements: list[tuple[str, str]] = []
    if desensitize:
        if _desensitization_plan is not None:
            pii_masked, text_replacements = _desensitization_plan
        else:
            pii_masked, text_replacements = _build_desensitization_plan(
                source_rows=source_rows,
                mapping=mapping,
                pii_values=pii_values,
            )

    cloned: dict[str, list[dict[str, Any]]] = {}
    for table, records in source_rows.items():
        if table not in catalog:
            continue
        cols = catalog[table]["columns"]
        out_records: list[dict[str, Any]] = []
        for original in records:
            row: dict[str, Any] = {}
            for k, col_info in cols.items():
                if k not in original:
                    continue
                v = copy.deepcopy(original[k])
                col_type = str(col_info.get("type") or "").lower()
                max_len = col_info.get("length")

                if k in COORDINATES:
                    if v is not None and str(v) != str(src_map[k]):
                        raise ValueError(f"Coordinate mismatch in {table}.{k}: {v} != {src_map[k]}")
                    row[k] = mapping[k]
                elif k in id_field_set and _is_remappable_id_column(col_info) and v is not None and str(v).strip():
                    row[k] = entities[str(v)]
                elif col_type in ("json", "jsonb"):
                    row[k] = _remap_json_value(
                        v,
                        mapping=mapping,
                        source_identity=source_identity,
                        text_replacements=text_replacements,
                        desensitize=desensitize,
                    )
                elif k == "v2_schema" and isinstance(v, str) and v.strip():
                    try:
                        parsed = json.loads(v)
                    except ValueError:
                        raise ValueError(f"Invalid JSON in {table}.v2_schema") from None
                    remapped = _remap_json_value(
                        parsed,
                        mapping=mapping,
                        source_identity=source_identity,
                        text_replacements=text_replacements,
                        desensitize=desensitize,
                    )
                    serialized = json.dumps(remapped, ensure_ascii=False, separators=(",", ":"))
                    if max_len is not None and len(serialized) > max_len:
                        raise ValueError(
                            f"v2_schema length overflow in {table}.{k}: {len(serialized)} > {max_len}"
                        )
                    row[k] = serialized
                else:
                    row[k] = v

                # 一致性脱敏（遵循 varchar 长度限制）
                if desensitize and pii_masked:
                    if k in PII_DIRECT_FIELDS and row[k] is not None and str(row[k]).strip():
                        pii_kind = PII_DIRECT_FIELDS[k]
                        row[k] = _truncate_to_max_len(pii_masked[pii_kind], max_len)
                    elif (
                        isinstance(row[k], str)
                        and k not in id_field_set
                        and k not in COORDINATES
                        and k != "v2_schema"
                        and col_type not in _TEXT_SCRUB_SKIP_TYPES
                    ):
                        scrubbed = _apply_text_desensitization(row[k], text_replacements)
                        row[k] = _truncate_to_max_len(scrubbed, max_len)

            out_records.append(row)
        if out_records:
            cloned[table] = out_records
    return cloned


def _parse_flexible_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("empty datetime string")
    iso_candidate = raw.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(iso_candidate)
    except ValueError:
        pass
    normalized = raw.replace("/", "-").replace(".", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(normalized[:19], fmt)
        except ValueError:
            continue
    raise ValueError(f"invalid datetime value: {value!r}")


def _coerce_time_value_for_column(value: Any, col_info: Mapping[str, Any]) -> Any:
    """将 diff 中的 record_time 统一转换为目标列兼容格式（同时支持 text/varchar 与 timestamp/timestamptz/date）。"""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None

    col_type = str(col_info.get("type") or "").lower()
    max_len = col_info.get("length")

    if "timestamp" in col_type or col_type == "date":
        dt = _parse_flexible_datetime(value)
        if col_type == "date":
            return dt.date().isoformat()
        if "with time zone" in col_type:
            if dt.tzinfo is None:
                return dt.strftime("%Y-%m-%dT%H:%M:%S+08:00")
            return dt.isoformat()
        # timestamp without time zone：保留北京时间本地语义
        if dt.tzinfo is not None:
            dt = dt.astimezone(_BEIJING_TZ).replace(tzinfo=None)
        return dt.strftime("%Y-%m-%dT%H:%M:%S")

    # 文本/varchar 类型时间列：标准化为易解析的 "YYYY-MM-DD HH:MM:SS"
    if isinstance(value, datetime):
        text_val = value.strftime("%Y-%m-%d %H:%M:%S")
    elif isinstance(value, date):
        text_val = value.isoformat()
    else:
        raw_str = str(value).strip()
        try:
            dt = _parse_flexible_datetime(raw_str)
            if dt.tzinfo is not None:
                dt = dt.astimezone(_BEIJING_TZ).replace(tzinfo=None)
            text_val = dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            text_val = raw_str
    return _truncate_to_max_len(text_val, max_len)


def _resolve_time_columns(allowed_cols: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """解析表的权威记录时间列；若同时存在 record_time 与 record_datetime 则同步更新。"""
    if "record_time" in allowed_cols and "record_datetime" in allowed_cols:
        return ["record_time", "record_datetime"]
    for col in _TIME_COLUMN_PRECEDENCE:
        if col in allowed_cols:
            return [col]
    return []


def _match_rows_by_doc_id(
    table_rows: Sequence[Mapping[str, Any]],
    *,
    target_doc_id: str,
    table_info: Mapping[str, Any],
) -> list[int]:
    cols = table_info.get("columns") or {}
    # 优先匹配 document_id
    if "document_id" in cols:
        direct = [
            i for i, r in enumerate(table_rows) if str(r.get("document_id") or "") == target_doc_id
        ]
        if direct:
            return direct
    # 其次匹配表特有实体 ID 与非坐标主键
    candidate_cols: list[str] = []
    for col in _DOC_ID_MATCH_CANDIDATES:
        if col != "document_id" and col in cols:
            candidate_cols.append(col)
    for pk in table_info.get("primary_key") or ():
        if pk not in COORDINATES and pk not in candidate_cols and pk in cols:
            candidate_cols.append(pk)
    for col in candidate_cols:
        matched = [i for i, r in enumerate(table_rows) if str(r.get(col) or "") == target_doc_id]
        if matched:
            return matched
    return []


def _extract_common_defaults_from_cloned(
    cloned_rows: Mapping[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    defaults: dict[str, Any] = {}
    for table_name in ("inpat_registration", "mr", "patient_information"):
        rows = cloned_rows.get(table_name) or []
        if not rows:
            continue
        sample = rows[0]
        for field in _COMMON_INHERITABLE_FIELDS:
            if field not in defaults and sample.get(field) is not None and str(sample.get(field)).strip():
                defaults[field] = sample[field]
    return defaults


def _default_for_required_column(col_name: str, col_info: Mapping[str, Any], now_iso: str) -> Any:
    col_type = str(col_info.get("type") or "").lower()
    if col_name == "document_status":
        return "已提交"
    if col_type in _NUMERIC_DATA_TYPES:
        return 0
    if col_type == "boolean":
        return False
    if "timestamp" in col_type:
        return _coerce_time_value_for_column(now_iso, col_info)
    if col_type == "date":
        return now_iso[:10]
    if col_type in ("json", "jsonb"):
        return {}
    if col_type == "uuid":
        return str(uuid.uuid4())
    return ""


def _scrub_diff_value(
    value: Any,
    *,
    col_name: str,
    col_info: Mapping[str, Any],
    pii_masked: Mapping[str, str],
    text_replacements: Sequence[tuple[str, str]],
) -> Any:
    col_type = str(col_info.get("type") or "").lower()
    max_len = col_info.get("length")
    if col_name in PII_DIRECT_FIELDS and pii_masked and value is not None and str(value).strip():
        pii_kind = PII_DIRECT_FIELDS[col_name]
        if pii_kind in pii_masked:
            return _truncate_to_max_len(pii_masked[pii_kind], max_len)
    if isinstance(value, dict):
        return {
            k: _scrub_diff_value(
                v,
                col_name=str(k),
                col_info={"type": "text", "length": None},
                pii_masked=pii_masked,
                text_replacements=text_replacements,
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            _scrub_diff_value(
                item,
                col_name="",
                col_info={"type": "text", "length": None},
                pii_masked=pii_masked,
                text_replacements=text_replacements,
            )
            for item in value
        ]
    if isinstance(value, str) and col_type not in _TEXT_SCRUB_SKIP_TYPES:
        scrubbed = _apply_text_desensitization(value, text_replacements)
        return _truncate_to_max_len(scrubbed, max_len)
    return value


def _resolve_submit_time_columns(allowed_cols: Mapping[str, Any]) -> list[str]:
    return [col for col in _SUBMIT_TIME_COLUMN_PRECEDENCE if col in allowed_cols]


def _resolve_logical_target_columns(col: str, allowed_cols: Mapping[str, Any]) -> list[str]:
    if col == "record_time":
        return _resolve_time_columns(allowed_cols)
    if col == "submit_time":
        return _resolve_submit_time_columns(allowed_cols)
    if col == "document_title":
        for candidate in _TITLE_COLUMN_FALLBACKS:
            if candidate in allowed_cols:
                return [candidate]
        return []
    if col == "submitter":
        for candidate in _SUBMITTER_COLUMN_FALLBACKS:
            if candidate in allowed_cols:
                return [candidate]
        return []
    return [col] if col in allowed_cols else []


def _coerce_diff_field_value(
    raw_val: Any,
    *,
    col_name: str,
    col_info: Mapping[str, Any],
    desensitize: bool,
    pii_masked: Mapping[str, str],
    text_replacements: Sequence[tuple[str, str]],
    is_logical_time: bool = False,
) -> Any:
    col_type = str(col_info.get("type") or "").lower()
    if is_logical_time or "timestamp" in col_type or col_type == "date":
        return _coerce_time_value_for_column(raw_val, col_info)
    if desensitize:
        return _scrub_diff_value(
            raw_val,
            col_name=col_name,
            col_info=col_info,
            pii_masked=pii_masked,
            text_replacements=text_replacements,
        )
    return raw_val


def _cascade_delete_orphan_masters(
    cloned_rows: dict[str, list[dict[str, Any]]],
    *,
    deleted_table: str,
    deleted_rows: Sequence[Mapping[str, Any]],
) -> int:
    """删除检验/检查明细报告后，同步清理已无关联明细的 labtest_master / exam_master 孤儿头表行。"""
    cascade_specs: dict[str, tuple[str, tuple[str, ...]]] = {
        "labtest_item_report": ("labtest_master", ("test_id", "test_no")),
        "exam_item_report": ("exam_master", ("exam_id", "exam_no")),
    }
    spec = cascade_specs.get(deleted_table)
    if not spec or not deleted_rows:
        return 0
    master_table, join_cols = spec
    master_rows = cloned_rows.get(master_table)
    if not master_rows:
        return 0

    remaining_detail_rows = cloned_rows.get(deleted_table) or ()
    orphan_values_by_col: dict[str, set[str]] = {}
    for join_col in join_cols:
        deleted_vals = {
            str(row.get(join_col)).strip()
            for row in deleted_rows
            if row.get(join_col) is not None and str(row.get(join_col)).strip()
        }
        if not deleted_vals:
            continue
        remaining_vals = {
            str(row.get(join_col)).strip()
            for row in remaining_detail_rows
            if row.get(join_col) is not None and str(row.get(join_col)).strip()
        }
        orphans = deleted_vals - remaining_vals
        if orphans:
            orphan_values_by_col[join_col] = orphans

    if not orphan_values_by_col:
        return 0

    kept_masters: list[dict[str, Any]] = []
    removed_count = 0
    for mrow in master_rows:
        matched_orphan = False
        for join_col, orphans in orphan_values_by_col.items():
            raw_val = mrow.get(join_col)
            if raw_val is not None and str(raw_val).strip() in orphans:
                matched_orphan = True
                break
        if matched_orphan:
            removed_count += 1
        else:
            kept_masters.append(mrow)

    if removed_count:
        if kept_masters:
            cloned_rows[master_table] = kept_masters
        else:
            del cloned_rows[master_table]
    return removed_count


def apply_diff_ops(
    cloned_rows: dict[str, list[dict[str, Any]]],
    *,
    catalog: Mapping[str, Mapping[str, Any]],
    mapping: Mapping[str, Any],
    diff_ops: Sequence[Mapping[str, Any]],
    text_replacements: Sequence[tuple[str, str]] = (),
    desensitize: bool = False,
    pii_masked: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """
    在深拷贝结果上执行精准差量变更（delete / update / insert）。
    严格校验：未知表、非法操作、越权坐标修改、未命中 source_document_id 一律抛出 ValueError。
    """
    entities = mapping["entities"]
    effective_pii_masked = pii_masked or {}
    receipt: list[dict[str, Any]] = []
    now_iso = datetime.now(_BEIJING_TZ).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    common_defaults = _extract_common_defaults_from_cloned(cloned_rows)

    def _scrub_receipt_title(raw_title: str) -> str:
        clean = str(raw_title or "").strip()
        if desensitize and clean:
            return _apply_text_desensitization(clean, text_replacements).strip()
        return clean

    for idx, op_spec in enumerate(diff_ops):
        if not isinstance(op_spec, Mapping):
            raise ValueError(f"diff[{idx}]: operation must be a mapping")
        op = str(op_spec.get("op") or "").strip().lower()
        table = str(op_spec.get("table") or "").strip()
        if not table or table not in catalog:
            raise ValueError(f"diff[{idx}]: unknown CDM table '{table}'")

        table_info = catalog[table]
        allowed_cols = table_info["columns"]

        if op in ("delete", "update"):
            src_doc_id = str(op_spec.get("source_document_id") or "").strip()
            target_doc_id = str(op_spec.get("target_document_id") or "").strip()
            if src_doc_id:
                mapped_doc_id = entities.get(src_doc_id)
                if not mapped_doc_id:
                    raise ValueError(
                        f"diff[{idx}]: source_document_id '{src_doc_id}' not found in identity map"
                    )
                target_doc_id = mapped_doc_id

            table_rows = cloned_rows.get(table, [])
            if target_doc_id:
                matched_indices = _match_rows_by_doc_id(
                    table_rows, target_doc_id=target_doc_id, table_info=table_info
                )
            elif op_spec.get("match_all"):
                matched_indices = list(range(len(table_rows)))
            else:
                raise ValueError(
                    f"diff[{idx}]: {op} requires source_document_id, target_document_id, or match_all"
                )

            if not matched_indices:
                raise ValueError(
                    f"diff[{idx}]: no row matched in {table} (source_document_id={src_doc_id!r}, target_doc_id={target_doc_id!r})"
                )

            resolved_title = _scrub_receipt_title(
                str(
                    op_spec.get("document_title")
                    or table_rows[matched_indices[0]].get("document_title")
                    or ""
                )
            )

            if op == "delete":
                deleted_rows: list[dict[str, Any]] = []
                for mi in reversed(matched_indices):
                    deleted_rows.append(table_rows.pop(mi))
                if not table_rows and table in cloned_rows:
                    del cloned_rows[table]
                _cascade_delete_orphan_masters(
                    cloned_rows,
                    deleted_table=table,
                    deleted_rows=deleted_rows,
                )
                receipt.append(
                    {
                        "op": "delete",
                        "table": table,
                        "affected_rows": len(matched_indices),
                        "source_document_id": src_doc_id,
                        "target_document_id": target_doc_id,
                        "document_title": resolved_title,
                    }
                )
            else:
                patch = op_spec.get("patch")
                if not isinstance(patch, Mapping) or not patch:
                    raise ValueError(f"diff[{idx}]: update requires non-empty 'patch'")

                resolved_patch: dict[str, Any] = {}
                for col, raw_val in patch.items():
                    if col in COORDINATES:
                        raise ValueError(f"diff[{idx}]: patching coordinate '{col}' is forbidden")
                    target_cols = _resolve_logical_target_columns(col, allowed_cols)
                    if not target_cols:
                        if col == "record_time":
                            raise ValueError(
                                f"diff[{idx}]: table '{table}' has no time column for 'record_time'"
                            )
                        if col == "submit_time":
                            raise ValueError(
                                f"diff[{idx}]: table '{table}' has no submit time column for 'submit_time'"
                            )
                        raise ValueError(f"diff[{idx}]: unknown column {table}.{col}")
                    for tcol in target_cols:
                        resolved_patch[tcol] = _coerce_diff_field_value(
                            raw_val,
                            col_name=tcol,
                            col_info=allowed_cols[tcol],
                            desensitize=desensitize,
                            pii_masked=effective_pii_masked,
                            text_replacements=text_replacements,
                            is_logical_time=(col in ("record_time", "submit_time")),
                        )

                # 当更新 record_content 覆盖正文时，清除冲突的结构化正文列及 v2_schema，
                # 确保 assemble_document 重建 Bundle 时严格使用修改后的正文（不混入用户回执 patched_fields）。
                cleared_cols: list[str] = []
                if "record_content" in resolved_patch:
                    cols_to_clear = list(
                        _STRUCTURED_TEXT_FIELDS_TO_CLEAR_ON_CONTENT_UPDATE.get(table, ())
                    )
                    if "v2_schema" in allowed_cols:
                        cols_to_clear.append("v2_schema")
                    for clear_col in cols_to_clear:
                        if (
                            clear_col in allowed_cols
                            and clear_col not in resolved_patch
                            and allowed_cols[clear_col].get("nullable", True)
                        ):
                            cleared_cols.append(clear_col)

                for mi in matched_indices:
                    for col, new_val in resolved_patch.items():
                        table_rows[mi][col] = new_val
                    for clear_col in cleared_cols:
                        table_rows[mi][clear_col] = None
                    if "update_time" in allowed_cols:
                        table_rows[mi]["update_time"] = _coerce_time_value_for_column(
                            now_iso, allowed_cols["update_time"]
                        )

                for title_col in _TITLE_COLUMN_FALLBACKS:
                    if title_col in resolved_patch and resolved_patch[title_col]:
                        resolved_title = _scrub_receipt_title(str(resolved_patch[title_col]))
                        break

                receipt.append(
                    {
                        "op": "update",
                        "table": table,
                        "affected_rows": len(matched_indices),
                        "source_document_id": src_doc_id,
                        "target_document_id": target_doc_id,
                        "document_title": resolved_title,
                        "patched_fields": sorted(resolved_patch.keys()),
                    }
                )

        elif op == "insert":
            raw_row = op_spec.get("row")
            if not isinstance(raw_row, Mapping):
                raise ValueError(f"diff[{idx}]: insert requires 'row' mapping")

            for coord in COORDINATES:
                if coord in raw_row and raw_row[coord] is not None:
                    raw_coord = str(raw_row[coord]).strip()
                    if raw_coord and raw_coord != str(mapping[coord]):
                        raise ValueError(f"diff[{idx}]: setting foreign coordinate '{coord}' is forbidden")

            new_row: dict[str, Any] = {}
            # 继承当前病例的公共患者/就诊脱敏信息
            for field, val in common_defaults.items():
                if field in allowed_cols:
                    new_row[field] = val

            # 复制用户传入的合法字段（支持逻辑别名映射，非逻辑未知列严格报错）
            for col, raw_val in raw_row.items():
                if col in COORDINATES:
                    continue
                target_cols = _resolve_logical_target_columns(col, allowed_cols)
                if not target_cols:
                    if col in _LOGICAL_OPTIONAL_INSERT_KEYS:
                        continue
                    raise ValueError(f"diff[{idx}]: unknown column {table}.{col}")
                for tcol in target_cols:
                    new_row[tcol] = _coerce_diff_field_value(
                        raw_val,
                        col_name=tcol,
                        col_info=allowed_cols[tcol],
                        desensitize=desensitize,
                        pii_masked=effective_pii_masked,
                        text_replacements=text_replacements,
                        is_logical_time=(col in ("record_time", "submit_time")),
                    )

            # 强制写入目标隔离坐标
            for coord in COORDINATES:
                if coord in allowed_cols:
                    new_row[coord] = mapping[coord]

            # 自动生成文档 ID / 表特有 ID / 非坐标主键（按目标列长度自适应）
            doc_id_col_info = allowed_cols.get("document_id")
            generated_id = _new_uuid4_for_column(doc_id_col_info)
            if "document_id" in allowed_cols and not str(new_row.get("document_id") or "").strip():
                new_row["document_id"] = generated_id

            specific_id_col = _TABLE_SPECIFIC_ID_COLUMNS.get(table)
            if (
                specific_id_col
                and specific_id_col in allowed_cols
                and not str(new_row.get(specific_id_col) or "").strip()
            ):
                new_row[specific_id_col] = _new_uuid4_for_column(allowed_cols[specific_id_col])

            for pk_col in table_info.get("primary_key") or ():
                if pk_col in COORDINATES or pk_col not in allowed_cols:
                    continue
                if _is_auto_increment_column(allowed_cols[pk_col]):
                    continue
                if new_row.get(pk_col) is None or (isinstance(new_row.get(pk_col), str) and not new_row[pk_col].strip()):
                    if _is_remappable_id_column(allowed_cols[pk_col]):
                        new_row[pk_col] = _new_uuid4_for_column(allowed_cols[pk_col])
                    else:
                        new_row[pk_col] = _default_for_required_column(pk_col, allowed_cols[pk_col], now_iso)

            # 补齐常规审计/状态默认值
            if "document_status" in allowed_cols and not str(new_row.get("document_status") or "").strip():
                new_row["document_status"] = "已提交"
            if "submit_datetime" in allowed_cols and new_row.get("submit_datetime") is None:
                fallback_time = raw_row.get("submit_time") or raw_row.get("record_time") or now_iso
                new_row["submit_datetime"] = _coerce_time_value_for_column(
                    fallback_time, allowed_cols["submit_datetime"]
                )
            for audit_col in ("update_time", "last_modified_datetime"):
                if audit_col in allowed_cols and new_row.get(audit_col) is None:
                    new_row[audit_col] = _coerce_time_value_for_column(now_iso, allowed_cols[audit_col])

            # 补齐目标表所有非空、非生成、无默认值的必选字段
            target_cols_map = table_info.get("target_columns") or allowed_cols
            for col_name, col_info in target_cols_map.items():
                if (
                    col_name in allowed_cols
                    and not col_info.get("nullable", True)
                    and not _is_auto_increment_column(col_info)
                    and col_info.get("default") is None
                    and new_row.get(col_name) is None
                ):
                    new_row[col_name] = _default_for_required_column(col_name, col_info, now_iso)

            cloned_rows.setdefault(table, []).append(new_row)
            target_doc_id = str(
                new_row.get("document_id")
                or (new_row.get(specific_id_col) if specific_id_col else "")
                or generated_id
            )
            insert_title = ""
            for title_col in _TITLE_COLUMN_FALLBACKS:
                if new_row.get(title_col):
                    insert_title = str(new_row[title_col])
                    break
            if not insert_title:
                insert_title = str(raw_row.get("document_title") or "")
            receipt.append(
                {
                    "op": "insert",
                    "table": table,
                    "affected_rows": 1,
                    "target_document_id": target_doc_id,
                    "document_title": _scrub_receipt_title(insert_title),
                }
            )
        else:
            raise ValueError(f"diff[{idx}]: unsupported op '{op}'")

    return receipt


def validate_column_lengths(
    rows_by_table: Mapping[str, list[dict[str, Any]]],
    catalog: Mapping[str, Mapping[str, Any]],
) -> None:
    """在交给 jsonb_populate_recordset 前校验所有 varchar 长度，防止 PostgreSQL 隐式截断。"""
    for table, records in rows_by_table.items():
        if table not in catalog:
            continue
        cols = catalog[table]["columns"]
        for row in records:
            for col, val in row.items():
                if val is None or col not in cols:
                    continue
                max_len = cols[col].get("length")
                if max_len is not None and len(str(val)) > max_len:
                    raise ValueError(
                        f"Column length exceeded: {table}.{col} len={len(str(val))} > {max_len} "
                        f"(val={str(val)[:40]!r})"
                    )


def write_cloned_case_rows(
    raw_cur,
    *,
    target_schema: str,
    catalog: Mapping[str, Mapping[str, Any]],
    rows_by_table: Mapping[str, list[dict[str, Any]]],
) -> dict[str, int]:
    """通过 jsonb_populate_recordset 在当前事务内批量高效写入所有 CDM 表。"""
    validate_column_lengths(rows_by_table, catalog)
    inserted: dict[str, int] = {}
    for table, records in rows_by_table.items():
        if not records or table not in catalog:
            continue
        cols = [
            col
            for col, info in catalog[table]["columns"].items()
            if not _is_auto_increment_column(info)
        ]
        if not cols:
            continue
        col_idents = pg_sql.SQL(", ").join(pg_sql.Identifier(c) for c in cols)
        stmt = pg_sql.SQL(
            "INSERT INTO {}.{} ({}) "
            "SELECT {} FROM jsonb_populate_recordset(NULL::{}.{}, %s::jsonb)"
        ).format(
            pg_sql.Identifier(target_schema),
            pg_sql.Identifier(table),
            col_idents,
            col_idents,
            pg_sql.Identifier(target_schema),
            pg_sql.Identifier(table),
        )
        for offset in range(0, len(records), 500):
            raw_cur.execute(stmt, (PgJson(records[offset : offset + 500]),))
        inserted[table] = len(records)
    return inserted


def cleanup_cloned_case(
    *,
    identity: CaseIdentity,
    target_schema: str | None = None,
    catalog: Mapping[str, Mapping[str, Any]] | None = None,
    target_engine=None,
) -> dict[str, int]:
    """零残留清理：删除 CUSTOMER_TEST 下指定病例的所有 CDM 表行与 Scene/Domain Bundle 行。"""
    if identity.institute_id != CUSTOMER_TEST_INSTITUTE_ID:
        raise ValueError("Refusing to clean up non-CUSTOMER_TEST identity!")
    resolved_engine = target_engine or business_engine
    if resolved_engine is None:
        raise CustomerTestStorageError("deep_clone_target_engine_unavailable")
    resolved_schema = target_schema or local_schema()

    deleted_counts: dict[str, int] = {}
    raw_conn = resolved_engine.raw_connection()
    try:
        with raw_conn.cursor() as cur:
            active_catalog = (
                catalog
                if catalog is not None
                else load_schema_catalog(cur, resolved_schema)
            )
            case_map = identity.as_dict()
            for table, info in active_catalog.items():
                cols = info["columns"]
                keys = [k for k in COORDINATES if k in cols]
                if not keys:
                    continue
                where = pg_sql.SQL(" AND ").join(
                    pg_sql.SQL("{} = %s").format(pg_sql.Identifier(k)) for k in keys
                )
                cur.execute(
                    pg_sql.SQL("DELETE FROM {}.{} WHERE ").format(
                        pg_sql.Identifier(resolved_schema), pg_sql.Identifier(table)
                    )
                    + where,
                    tuple(case_map[k] for k in keys),
                )
                if cur.rowcount:
                    deleted_counts[f"{resolved_schema}.{table}"] = cur.rowcount

            bundle_tables = list(_SCENE_BUNDLE_TABLE.values()) + list(_DOMAIN_BUNDLE_TABLE.values())
            for btbl in bundle_tables:
                cur.execute(
                    pg_sql.SQL(
                        "DELETE FROM public.{} WHERE institute_id = %s AND patient_id = %s AND visit_id = %s"
                    ).format(pg_sql.Identifier(btbl)),
                    (identity.institute_id, identity.patient_id, identity.visit_id),
                )
                if cur.rowcount:
                    deleted_counts[f"public.{btbl}"] = cur.rowcount
        raw_conn.commit()
    except Exception:
        raw_conn.rollback()
        raise
    finally:
        raw_conn.close()
    return deleted_counts


def _intersect_schema_catalogs(
    src_cat: Mapping[str, Mapping[str, Any]],
    tgt_cat: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    common: dict[str, dict[str, Any]] = {}
    for table, tgt_info in tgt_cat.items():
        if table not in src_cat:
            continue
        shared_cols = {
            col: tgt_info["columns"][col]
            for col in tgt_info["columns"]
            if col in src_cat[table]["columns"]
        }
        if {"institute_id", "patient_id"} <= shared_cols.keys():
            common[table] = {
                "columns": shared_cols,
                "target_columns": tgt_info["columns"],
                "primary_key": list(tgt_info["primary_key"]),
            }
    return common


def _read_source_case_in_repeatable_read_snapshot(
    *,
    source_engine,
    source_schema: str,
    target_catalog: Mapping[str, Mapping[str, Any]],
    source_identity: CaseIdentity,
    timings: dict[str, float],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """在显式 REPEATABLE READ READ ONLY 事务快照内完成整表读取，确保多表头/明细来自同一时点。"""
    src_conn = source_engine.raw_connection()
    try:
        if getattr(src_conn, "autocommit", False):
            raise CustomerTestStorageError("deep_clone_source_autocommit_unsupported")
        with src_conn.cursor() as src_cur:
            # 必须在任何 SELECT 之前执行，确保 PostgreSQL 将所有逐表查询固定在同一 MVCC 快照。
            src_cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            t_cat = time.perf_counter()
            src_cat = load_schema_catalog(src_cur, source_schema)
            catalog = _intersect_schema_catalogs(src_cat, target_catalog)
            timings["catalog_ms"] = round((time.perf_counter() - t_cat) * 1000, 1)

            t_read = time.perf_counter()
            source_rows = read_source_case_rows(
                src_cur, source_schema=source_schema, catalog=catalog, identity=source_identity
            )
            timings["read_source_ms"] = round((time.perf_counter() - t_read) * 1000, 1)
        src_conn.rollback()
        return catalog, source_rows
    except Exception:
        try:
            src_conn.rollback()
        except Exception:
            pass
        raise
    finally:
        src_conn.close()


def deep_clone_case_with_diff(
    *,
    source_identity: CaseIdentity,
    target_identity: CaseIdentity | None = None,
    diff_ops: Sequence[Mapping[str, Any]] = (),
    desensitize: bool = True,
    pii_values: Mapping[str, Any] | None = None,
) -> tuple[CloneResult, dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """
    执行端到端深拷贝 + 差量覆盖：
    - 从真实源引擎（支持独立只读 CDM 或业务库 pdfmat_*）在 REPEATABLE READ READ ONLY 快照内整表读取。
    - 执行 20 类业务主键 + JSON/v2_schema 重映射与一致性脱敏。
    - 执行严格校验的 surgical apply_diff_ops。
    - 在单一事务内通过 jsonb_populate_recordset 写入业务库 local_schema() 下的 CUSTOMER_TEST 隔离区。
    """
    if business_engine is None:
        raise CustomerTestStorageError("deep_clone_target_engine_unavailable")

    timings: dict[str, float] = {}
    t0 = time.perf_counter()

    with business_engine.connect() as conn:
        source_schema = resolve_source_schema(conn, source_identity)
    source_engine = resolve_source_engine(source_schema)
    target_schema = local_schema()

    clone_uuid = uuid.uuid4()
    if target_identity is None:
        seq = datetime.now().strftime("%Y%m%d%H%M%S") + clone_uuid.hex[:6].upper()
        target_identity = CaseIdentity(
            institute_id=CUSTOMER_TEST_INSTITUTE_ID,
            patient_id=f"CUSTOMER_PATIENT_{seq}",
            visit_id=f"{CUSTOMER_TEST_VISIT_PREFIX}{seq}",
        )
    elif target_identity.institute_id != CUSTOMER_TEST_INSTITUTE_ID:
        raise ValueError("Target identity must belong to CUSTOMER_TEST")

    # 1. 先读取业务库目标 schema 元数据并立即结束短事务，避免与源库只读快照互相阻塞
    meta_conn = business_engine.raw_connection()
    try:
        with meta_conn.cursor() as meta_cur:
            target_catalog = load_schema_catalog(meta_cur, target_schema)
        meta_conn.rollback()
    except Exception:
        try:
            meta_conn.rollback()
        except Exception:
            pass
        raise
    finally:
        meta_conn.close()

    # 2. 无论源/目标是否同引擎，均在独立的 REPEATABLE READ READ ONLY 快照事务内完成整表读取
    catalog, source_rows = _read_source_case_in_repeatable_read_snapshot(
        source_engine=source_engine,
        source_schema=source_schema,
        target_catalog=target_catalog,
        source_identity=source_identity,
        timings=timings,
    )
    if not source_rows:
        raise ValueError(f"Source case has no rows in {source_schema}: {source_identity}")

    # 3. 内存内完成跨表主键重映射、一致性脱敏与差量变更（不占用数据库连接/事务锁）
    t_map = time.perf_counter()
    id_map = build_clone_identity_map(
        clone_uuid=clone_uuid,
        source_identity=source_identity,
        target_identity=target_identity,
        source_rows=source_rows,
        catalog=catalog,
    )
    pii_masked, text_replacements = (
        _build_desensitization_plan(
            source_rows=source_rows, mapping=id_map, pii_values=pii_values
        )
        if desensitize
        else ({}, [])
    )
    cloned_rows = clone_and_remap_rows(
        source_rows,
        source_identity=source_identity,
        mapping=id_map,
        catalog=catalog,
        desensitize=desensitize,
        pii_values=pii_values,
        _desensitization_plan=(pii_masked, text_replacements) if desensitize else None,
    )
    diff_receipt = apply_diff_ops(
        cloned_rows,
        catalog=catalog,
        mapping=id_map,
        diff_ops=diff_ops,
        text_replacements=text_replacements,
        desensitize=desensitize,
        pii_masked=pii_masked,
    )
    timings["remap_and_diff_ms"] = round((time.perf_counter() - t_map) * 1000, 1)

    # 4. 在业务库单事务内原子写入 CUSTOMER_TEST 隔离副本
    tgt_conn = business_engine.raw_connection()
    try:
        with tgt_conn.cursor() as tgt_cur:
            t_write = time.perf_counter()
            inserted = write_cloned_case_rows(
                tgt_cur, target_schema=target_schema, catalog=catalog, rows_by_table=cloned_rows
            )
            tgt_conn.commit()
            timings["write_db_ms"] = round((time.perf_counter() - t_write) * 1000, 1)
    except Exception:
        tgt_conn.rollback()
        raise
    finally:
        tgt_conn.close()

    timings["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    result = CloneResult(
        target_identity=target_identity,
        source_schema=source_schema,
        target_schema=target_schema,
        tables_copied=inserted,
        total_rows_copied=sum(inserted.values()),
        entity_map_count=len(id_map["entities"]),
        diff_receipt=diff_receipt,
        timings_ms=timings,
        text_replacements=tuple(text_replacements),
    )
    return result, catalog, cloned_rows
