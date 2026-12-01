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
from ..database.connection import engine as business_engine
from .bundles import assembly as bundle_assembly
from .bundles.assembly import (
    _DOMAIN_BUNDLE_TABLE,
    _SCENE_BUNDLE_TABLE,
    default_source_schema,
    refresh_domain_bundles_for_rows,
    refresh_scene_bundles_for_rows,
)
from .clinical_sources import legacy_snapshot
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
    "contact_number": "contact_number",
    "contact_telephone": "contact_number",
    "phone": "contact_number",
    "currentaddress": "address",
    "address": "address",
    "present_address": "address",
}

_ID_CARD_NO_REGEX = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_MOBILE_PHONE_REGEX = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")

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
    "order_datetime",
    "prescribed_datetime",
    "submit_datetime",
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


def _normalized_key(key: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()


def _new_uuid5(namespace: uuid.UUID, kind: str, value: str) -> str:
    return str(uuid.uuid5(namespace, f"{kind}:{value}"))


def _truncate_to_max_len(value: str, max_len: int | None) -> str:
    if max_len is not None and len(value) > max_len:
        return value[:max_len]
    return value


def resolve_source_schema(conn, identity: CaseIdentity) -> str:
    """解析源病历所在的真实 schema（pdfmat_* 授权材料副本或 cdm / 本地 schema）。"""
    if is_material_copy(identity.patient_id, identity.visit_id):
        row = conn.execute(
            text(
                "SELECT b.storage_schema FROM qc.validation_material_copies c "
                "JOIN qc.validation_material_batches b ON b.id = c.batch_id "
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
    return default_source_schema()


def resolve_source_engine(source_schema: str):
    """
    解析源病历读取引擎：
    - pdfmat_* 材料副本始终存储在业务库（business_engine）。
    - 普通 cdm 病历在 clinical_connection.configured() 时优先走独立只读 CDM 引擎；
      若未显式选中 independent_cdm 且独立 CDM 处于禁用/未配置状态，则回退至业务库。
    """
    if MATERIAL_SCHEMA.fullmatch(source_schema):
        resolved = business_engine
    else:
        try:
            resolved = bundle_assembly.resolve_source_engine(source_schema)
        except Exception as exc:
            selection = clinical_connection.current_selection()
            if selection is not None and selection.get("id") == "independent_cdm":
                raise
            if type(exc).__name__ in {"PipelineError", "ClinicalSourceConfigurationError"}:
                resolved = business_engine
            else:
                raise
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
    for table, records in source_rows.items():
        cols = (catalog.get(table) or {}).get("columns") or {}
        for row in records:
            for k, v in row.items():
                if (
                    k in id_fields
                    and _is_remappable_id_column(cols.get(k))
                    and v is not None
                    and str(v).strip()
                ):
                    entity_values.add(str(v))

    scope_prefix = f"{source_identity.institute_id}:{source_identity.patient_id}:{source_identity.visit_id}"
    entities = {
        val: _new_uuid5(clone_uuid, "entity", f"{scope_prefix}:{val}")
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
    return out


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
    - 自由文本正文统一替换为 LX0609 规范占位符（``[患者姓名已脱敏]`` 等），与身份主表
      直接列完全正交，确保发送前隐私护栏 ``_check_identity_residue`` 零自撞拦截。
    """
    masked_patient_name = "脱敏患者"
    pii_masked: dict[str, str] = {
        "patient_name": masked_patient_name,
        "contact_name": "脱敏患者家属",
        "mr_no": str(mapping["visit_id"]),
        "id_card_no": "******************",
        "contact_number": "***********",
        "address": "[脱敏住址]",
    }
    text_mask_for_kind: dict[str, str] = {
        "patient_name": "[患者姓名已脱敏]",
        "contact_name": "[联系人姓名已脱敏]",
        "mr_no": "[就诊标识已脱敏]",
        "id_card_no": "[身份证号已脱敏]",
        "contact_number": "[电话号码已脱敏]",
        "address": "[地址已脱敏]",
    }

    raw_pairs: list[tuple[str, str]] = []
    seen_raw: set[str] = set()

    def _add_raw(kind: str, raw_val: Any) -> None:
        if isinstance(raw_val, (list, tuple, set)):
            for item in raw_val:
                _add_raw(kind, item)
            return
        cleaned = str(raw_val or "").strip()
        if len(cleaned) < 2 or cleaned in seen_raw:
            return
        masked = text_mask_for_kind.get(kind)
        if not masked or cleaned == masked:
            return
        seen_raw.add(cleaned)
        raw_pairs.append((cleaned, masked))

    if pii_values:
        for kind, val in pii_values.items():
            canonical_kind = PII_DIRECT_FIELDS.get(kind, kind)
            if canonical_kind in text_mask_for_kind:
                _add_raw(canonical_kind, val)

    # 自动从源表身份主表提取真实 PII，避免前端未携带身份证/电话/住址时发生漏脱敏
    for table_name in ("patient_information", "mr", "inpat_registration"):
        for row in source_rows.get(table_name) or ():
            for col_name, kind in PII_DIRECT_FIELDS.items():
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
) -> dict[str, list[dict[str, Any]]]:
    """执行整表深拷贝、坐标与跨表外键重映射，以及可选的一致性脱敏。"""
    src_map = source_identity.as_dict()
    id_field_set = set(mapping["id_fields"])
    entities = mapping["entities"]

    pii_masked: dict[str, str] = {}
    text_replacements: list[tuple[str, str]] = []
    if desensitize:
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
                    serialized = json.dumps(remapped, ensure_ascii=False)
                    row[k] = _truncate_to_max_len(serialized, max_len)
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


def apply_diff_ops(
    cloned_rows: dict[str, list[dict[str, Any]]],
    *,
    catalog: Mapping[str, Mapping[str, Any]],
    mapping: Mapping[str, Any],
    diff_ops: Sequence[Mapping[str, Any]],
    text_replacements: Sequence[tuple[str, str]] = (),
    desensitize: bool = False,
) -> list[dict[str, Any]]:
    """
    在深拷贝结果上执行精准差量变更（delete / update / insert）。
    严格校验：未知表、非法操作、越权坐标修改、未命中 source_document_id 一律抛出 ValueError。
    """
    entities = mapping["entities"]
    receipt: list[dict[str, Any]] = []
    now_iso = datetime.now(_BEIJING_TZ).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    common_defaults = _extract_common_defaults_from_cloned(cloned_rows)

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

            resolved_title = str(
                op_spec.get("document_title")
                or table_rows[matched_indices[0]].get("document_title")
                or ""
            ).strip()

            if op == "delete":
                for mi in reversed(matched_indices):
                    table_rows.pop(mi)
                if not table_rows and table in cloned_rows:
                    del cloned_rows[table]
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
                    if col == "record_time":
                        time_cols = _resolve_time_columns(allowed_cols)
                        if not time_cols:
                            raise ValueError(
                                f"diff[{idx}]: table '{table}' has no time column for 'record_time'"
                            )
                        for tcol in time_cols:
                            resolved_patch[tcol] = _coerce_time_value_for_column(
                                raw_val, allowed_cols[tcol]
                            )
                    else:
                        if col not in allowed_cols:
                            raise ValueError(f"diff[{idx}]: unknown column {table}.{col}")
                        col_info = allowed_cols[col]
                        col_type = str(col_info.get("type") or "").lower()
                        if "timestamp" in col_type or col_type == "date":
                            resolved_patch[col] = _coerce_time_value_for_column(raw_val, col_info)
                        elif desensitize and isinstance(raw_val, str) and col_type not in _TEXT_SCRUB_SKIP_TYPES:
                            resolved_patch[col] = _apply_text_desensitization(raw_val, text_replacements)
                        else:
                            resolved_patch[col] = raw_val

                for mi in matched_indices:
                    for col, new_val in resolved_patch.items():
                        table_rows[mi][col] = new_val
                    if "update_time" in allowed_cols:
                        table_rows[mi]["update_time"] = _coerce_time_value_for_column(
                            now_iso, allowed_cols["update_time"]
                        )

                if "document_title" in resolved_patch and resolved_patch["document_title"]:
                    resolved_title = str(resolved_patch["document_title"]).strip()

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

            # 复制用户传入的合法字段
            for col, raw_val in raw_row.items():
                if col in COORDINATES:
                    continue
                if col == "record_time":
                    time_cols = _resolve_time_columns(allowed_cols)
                    for tcol in time_cols:
                        new_row[tcol] = _coerce_time_value_for_column(raw_val, allowed_cols[tcol])
                    continue
                if col not in allowed_cols:
                    continue
                col_info = allowed_cols[col]
                col_type = str(col_info.get("type") or "").lower()
                if "timestamp" in col_type or col_type == "date":
                    new_row[col] = _coerce_time_value_for_column(raw_val, col_info)
                elif desensitize and isinstance(raw_val, str) and col_type not in _TEXT_SCRUB_SKIP_TYPES:
                    new_row[col] = _apply_text_desensitization(raw_val, text_replacements)
                else:
                    new_row[col] = raw_val

            # 强制写入目标隔离坐标
            for coord in COORDINATES:
                if coord in allowed_cols:
                    new_row[coord] = mapping[coord]

            # 自动生成文档 ID / 表特有 ID / 非坐标主键
            generated_id = str(uuid.uuid4())
            if "document_id" in allowed_cols and not str(new_row.get("document_id") or "").strip():
                new_row["document_id"] = generated_id

            specific_id_col = _TABLE_SPECIFIC_ID_COLUMNS.get(table)
            if (
                specific_id_col
                and specific_id_col in allowed_cols
                and not str(new_row.get(specific_id_col) or "").strip()
            ):
                new_row[specific_id_col] = generated_id

            for pk_col in table_info.get("primary_key") or ():
                if pk_col in COORDINATES or pk_col not in allowed_cols:
                    continue
                if new_row.get(pk_col) is None or (isinstance(new_row.get(pk_col), str) and not new_row[pk_col].strip()):
                    if _is_remappable_id_column(allowed_cols[pk_col]):
                        new_row[pk_col] = str(uuid.uuid4())
                    else:
                        new_row[pk_col] = _default_for_required_column(pk_col, allowed_cols[pk_col], now_iso)

            # 补齐常规审计/状态默认值
            if "document_status" in allowed_cols and not str(new_row.get("document_status") or "").strip():
                new_row["document_status"] = "已提交"
            if "submit_datetime" in allowed_cols and new_row.get("submit_datetime") is None:
                fallback_time = raw_row.get("record_time") or now_iso
                new_row["submit_datetime"] = _coerce_time_value_for_column(
                    fallback_time, allowed_cols["submit_datetime"]
                )
            for audit_col in ("update_time", "last_modified_datetime"):
                if audit_col in allowed_cols and new_row.get(audit_col) is None:
                    new_row[audit_col] = _coerce_time_value_for_column(now_iso, allowed_cols[audit_col])

            # 补齐目标表所有非空、非生成、无默认值的必选字段
            target_cols = table_info.get("target_columns") or allowed_cols
            for col_name, col_info in target_cols.items():
                if (
                    col_name in allowed_cols
                    and not col_info.get("nullable", True)
                    and not col_info.get("generated", False)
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
            receipt.append(
                {
                    "op": "insert",
                    "table": table,
                    "affected_rows": 1,
                    "target_document_id": target_doc_id,
                    "document_title": str(
                        new_row.get("document_title") or raw_row.get("document_title") or ""
                    ).strip(),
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
            if not info.get("generated", False)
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


def rebuild_cloned_case_bundles(
    *,
    identity: CaseIdentity,
    target_schema: str | None = None,
    policy_version: str = "customer_test_deep_clone_diff",
) -> None:
    """在 legacy_snapshot() 业务上下文下重建 running/final scene bundles 与 6 个 domain bundles。"""
    resolved_schema = target_schema or local_schema()
    bundle_rows = [identity.as_dict()]
    with clinical_connection.selected(legacy_snapshot()):
        refresh_scene_bundles_for_rows(
            scene="running",
            rows=bundle_rows,
            policy_version=policy_version,
            source_schema=resolved_schema,
            continue_on_error=False,
        )
        refresh_scene_bundles_for_rows(
            scene="final",
            rows=bundle_rows,
            policy_version=policy_version,
            source_schema=resolved_schema,
            continue_on_error=False,
        )
        refresh_domain_bundles_for_rows(
            rows=bundle_rows,
            policy_version=policy_version,
            source_schema=resolved_schema,
            continue_on_error=False,
        )


def deep_clone_case_with_diff(
    *,
    source_identity: CaseIdentity,
    target_identity: CaseIdentity | None = None,
    diff_ops: Sequence[Mapping[str, Any]] = (),
    desensitize: bool = True,
    pii_values: Mapping[str, Any] | None = None,
    rebuild_bundles: bool = False,
    policy_version: str = "customer_test_deep_clone_diff",
) -> tuple[CloneResult, dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """
    执行端到端深拷贝 + 差量覆盖：
    - 从真实源引擎（支持独立只读 CDM 或业务库 pdfmat_*）整表读取。
    - 执行 20 类业务主键 + JSON/v2_schema 重映射与一致性脱敏。
    - 执行严格校验的 surgical apply_diff_ops。
    - 在单一事务内通过 jsonb_populate_recordset 写入业务库 local_schema() 下的 CUSTOMER_TEST。
    - 可选重建 running/final scene bundles 与 6 个 domain bundles。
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

    same_engine = source_engine is business_engine
    if same_engine:
        raw_conn = business_engine.raw_connection()
        try:
            with raw_conn.cursor() as cur:
                t_cat = time.perf_counter()
                catalog = fetch_common_cdm_catalog(
                    cur, source_schema=source_schema, target_schema=target_schema
                )
                timings["catalog_ms"] = round((time.perf_counter() - t_cat) * 1000, 1)

                t_read = time.perf_counter()
                source_rows = read_source_case_rows(
                    cur, source_schema=source_schema, catalog=catalog, identity=source_identity
                )
                timings["read_source_ms"] = round((time.perf_counter() - t_read) * 1000, 1)
                if not source_rows:
                    raise ValueError(f"Source case has no rows in {source_schema}: {source_identity}")

                t_map = time.perf_counter()
                id_map = build_clone_identity_map(
                    clone_uuid=clone_uuid,
                    source_identity=source_identity,
                    target_identity=target_identity,
                    source_rows=source_rows,
                    catalog=catalog,
                )
                _, text_replacements = (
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
                )
                diff_receipt = apply_diff_ops(
                    cloned_rows,
                    catalog=catalog,
                    mapping=id_map,
                    diff_ops=diff_ops,
                    text_replacements=text_replacements,
                    desensitize=desensitize,
                )
                timings["remap_and_diff_ms"] = round((time.perf_counter() - t_map) * 1000, 1)

                t_write = time.perf_counter()
                inserted = write_cloned_case_rows(
                    cur, target_schema=target_schema, catalog=catalog, rows_by_table=cloned_rows
                )
                raw_conn.commit()
                timings["write_db_ms"] = round((time.perf_counter() - t_write) * 1000, 1)
        except Exception:
            raw_conn.rollback()
            raise
        finally:
            raw_conn.close()
    else:
        # 独立只读 CDM -> 业务库：先从只读源引擎读取，再在业务库单事务写入
        src_conn = source_engine.raw_connection()
        tgt_conn = business_engine.raw_connection()
        try:
            with src_conn.cursor() as src_cur, tgt_conn.cursor() as tgt_cur:
                t_cat = time.perf_counter()
                catalog = fetch_common_cdm_catalog(
                    src_cur,
                    source_schema=source_schema,
                    target_schema=target_schema,
                    target_cur=tgt_cur,
                )
                timings["catalog_ms"] = round((time.perf_counter() - t_cat) * 1000, 1)

                t_read = time.perf_counter()
                source_rows = read_source_case_rows(
                    src_cur, source_schema=source_schema, catalog=catalog, identity=source_identity
                )
                timings["read_source_ms"] = round((time.perf_counter() - t_read) * 1000, 1)
            # 读完立即释放只读连接
            src_conn.close()
            src_conn = None

            if not source_rows:
                raise ValueError(f"Source case has no rows in {source_schema}: {source_identity}")

            t_map = time.perf_counter()
            id_map = build_clone_identity_map(
                clone_uuid=clone_uuid,
                source_identity=source_identity,
                target_identity=target_identity,
                source_rows=source_rows,
                catalog=catalog,
            )
            _, text_replacements = (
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
            )
            diff_receipt = apply_diff_ops(
                cloned_rows,
                catalog=catalog,
                mapping=id_map,
                diff_ops=diff_ops,
                text_replacements=text_replacements,
                desensitize=desensitize,
            )
            timings["remap_and_diff_ms"] = round((time.perf_counter() - t_map) * 1000, 1)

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
            if src_conn is not None:
                src_conn.close()
            tgt_conn.close()

    if rebuild_bundles:
        t_bundle = time.perf_counter()
        rebuild_cloned_case_bundles(
            identity=target_identity,
            target_schema=target_schema,
            policy_version=policy_version,
        )
        timings["rebuild_bundles_ms"] = round((time.perf_counter() - t_bundle) * 1000, 1)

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
    )
    return result, catalog, cloned_rows
