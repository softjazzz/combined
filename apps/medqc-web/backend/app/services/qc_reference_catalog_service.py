"""质控资料目录配置统一服务（内置基线 + 院区增量覆盖 + ContextVar 任务级冻结）。

支持一期 4 份高频业务目录：
1. ``surgery_procedure`` — 手术/操作分级目录（含四级手术与非手术操作排除）
2. ``special_antimicrobial`` — 特殊使用级抗菌药物目录（LX0609-05-01-06）
3. ``key_antimicrobial`` — 重点抗菌药物目录（LX0609-05-01-04）
4. ``invasive_procedure`` — 有创操作目录（LX0609-10-03-01）

设计约束：
- 按 ``(institute_id, catalog_key)`` 仅持久化增量覆盖（``upserts`` 与 ``disabled``），
  不复制全量 6,513 条基线，保证未来国家目录升级时院区自定义条目不丢失；
- 严禁用户输入任意正则表达式，别名与排除词统一使用字面安全匹配（杜绝 ReDoS）；
- 质控任务创建时冻结本院目录增量与 SHA-256 哈希，执行与历史结果回读均通过
  ``ContextVar`` 激活原任务冻结快照，改目录只影响新发起任务。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import re
from typing import Any
import unicodedata

from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

LX0609_REFERENCE_CATALOGS_FILTER_KEY = "lx0609_reference_catalogs"
CATALOG_REGISTRY_NAMESPACE = "qc_reference_catalogs"
CATALOG_OVERLAY_SCHEMA_VERSION = 1
CATALOG_SNAPSHOT_SCHEMA_VERSION = 1

CATALOG_KEY_SURGERY = "surgery_procedure"
CATALOG_KEY_SPECIAL_ANTIMICROBIAL = "special_antimicrobial"
CATALOG_KEY_KEY_ANTIMICROBIAL = "key_antimicrobial"
CATALOG_KEY_INVASIVE = "invasive_procedure"

CATALOG_KEYS: tuple[str, ...] = (
    CATALOG_KEY_SURGERY,
    CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
    CATALOG_KEY_KEY_ANTIMICROBIAL,
    CATALOG_KEY_INVASIVE,
)

SURGERY_CATEGORY = "手术"
INTERVENTIONAL_CATEGORY = "介入治疗"
OPERATION_CATEGORIES = frozenset({"治疗性操作", "诊断性操作", INTERVENTIONAL_CATEGORY})
SURGERY_CATEGORIES: tuple[str, ...] = ("手术", "治疗性操作", "诊断性操作", "介入治疗")
SURGERY_TRIGGER_CATEGORIES = frozenset({SURGERY_CATEGORY, INTERVENTIONAL_CATEGORY})
SURGERY_LEVELS: tuple[str, ...] = ("", "一级", "二级", "三级", "四级")
DISABLED_SURGERY_CATEGORY = "停用不触发"

SPECIAL_ANTIMICROBIAL_BASELINE_VERSION = "luxian-special-antimicrobial-2025-v1"
KEY_ANTIMICROBIAL_BASELINE_VERSION = "luxian-key-antimicrobial-2026-v1"

_MAX_CSV_BYTES = 2 * 1024 * 1024
_MAX_CSV_ROWS = 2000
_MAX_ALIASES = 20
_MAX_EXCLUDES = 20
_ALIAS_SPLIT_RE = re.compile(r"[|｜;；,，、\n]+")


class CatalogError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details


class CatalogConflictError(CatalogError):
    def __init__(self, message: str, *, current_revision: int) -> None:
        super().__init__(
            "catalog_revision_conflict",
            message,
            status_code=409,
            details={"current_revision": current_revision},
        )


class CatalogValidationError(CatalogError):
    def __init__(self, message: str, *, errors: Sequence[Mapping[str, Any]] = ()) -> None:
        super().__init__(
            "catalog_validation_error",
            message,
            status_code=422,
            details={"errors": list(errors)} if errors else None,
        )


CATALOG_META: dict[str, dict[str, Any]] = {
    CATALOG_KEY_SURGERY: {
        "key": CATALOG_KEY_SURGERY,
        "title": "手术分级目录",
        "short_title": "手术分级",
        "description": "区分手术、介入治疗与非手术操作，并定义一至四级手术级别（含四级手术 MDT 与操作排除）。",
        "affected_rules": ["LX0609-04-01-03", "全部 18 条手术类质控规则"],
        "policy": (
            "院区覆盖条目优先于内置基线与默认操作排除；四级手术触发术前 MDT 多学科讨论；"
            "改为治疗性/诊断性操作或停用后均不触发手术类规则。"
        ),
        "max_overrides": 2000,
        "csv_columns": ["code", "name", "category", "effective_level", "status", "note"],
        "csv_headers_zh": ["编码(code)", "名称(name)", "分类(category)", "手术级别(effective_level)", "状态(status)", "备注(note)"],
        "sample_rows": [
            ["36.1501", "冠状动脉旁路移植术", "手术", "四级", "active", "本院四级手术"],
            ["86.5901", "皮肤裂伤清创缝合术", "治疗性操作", "", "active", "床旁操作不触发手术规则"],
        ],
    },
    CATALOG_KEY_SPECIAL_ANTIMICROBIAL: {
        "key": CATALOG_KEY_SPECIAL_ANTIMICROBIAL,
        "title": "特殊使用级抗菌药物",
        "short_title": "特殊级抗菌药",
        "description": "定义本院特殊使用级抗菌药物清单及别名/排除词，用于核对用药前或24小时内专家查房/会诊。",
        "affected_rules": ["LX0609-05-01-06"],
        "policy": (
            "停用基线药品仅移出特殊级专家会诊核对，不影响通用抗菌药规则；"
            "新增自定义药品与别名同时作用于医嘱触发与会诊支持文书匹配。"
        ),
        "max_overrides": 500,
        "csv_columns": ["name", "aliases", "exclude_terms", "status", "note"],
        "csv_headers_zh": ["通用名(name)", "别名(aliases,竖线分隔)", "排除词(exclude_terms,竖线分隔)", "状态(status)", "备注(note)"],
        "sample_rows": [
            ["替加环素", "注射用替加环素|泰阁", "", "active", "本院2026版特殊级"],
            ["头孢吡肟", "", "", "disabled", "本院降级为限制使用级"],
        ],
    },
    CATALOG_KEY_KEY_ANTIMICROBIAL: {
        "key": CATALOG_KEY_KEY_ANTIMICROBIAL,
        "title": "重点抗菌药物",
        "short_title": "重点抗菌药物",
        "description": "定义联用两个及以上需在使用前留取病原学标本的重点抗菌药物分类清单。",
        "affected_rules": ["LX0609-05-01-04"],
        "policy": (
            "按药品通用名与别名识别，自动排除已取消/作废医嘱；"
            "可使用排除词避免近似药名误匹配（如“万古霉素”排除“去甲万古霉素”）。"
        ),
        "max_overrides": 500,
        "csv_columns": ["name", "category", "aliases", "exclude_terms", "status", "note"],
        "csv_headers_zh": ["通用名(name)", "类别(category)", "别名(aliases,竖线分隔)", "排除词(exclude_terms,竖线分隔)", "状态(status)", "备注(note)"],
        "sample_rows": [
            ["美罗培南", "碳青霉烯类", "美平", "", "active", ""],
            ["万古霉素", "糖肽类", "稳可信", "去甲万古霉素", "active", "排除去甲万古霉素"],
        ],
    },
    CATALOG_KEY_INVASIVE: {
        "key": CATALOG_KEY_INVASIVE,
        "title": "有创操作目录",
        "short_title": "有创操作",
        "description": "定义开立非药医嘱后须在操作当日起3天内书写操作记录的有创操作项目清单。",
        "affected_rules": ["LX0609-10-03-01"],
        "policy": (
            "运行与终末质控均以本目录为准校验医嘱归类与操作记录完整性；"
            "历史任务结果回读自动沿用原任务冻结目录。"
        ),
        "max_overrides": 500,
        "csv_columns": ["code", "name", "status", "note"],
        "csv_headers_zh": ["编码(code)", "操作名称(name)", "状态(status)", "备注(note)"],
        "sample_rows": [
            ["38.9301", "中心静脉置管术", "active", "本院重点有创操作"],
            ["34.9100", "胸腔穿刺术", "active", ""],
        ],
    },
}


def normalize_code_key(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).upper()


def normalize_name_key(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).strip()


def normalize_display_text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def _normalize_terms(raw: Any, *, field_label: str, limit: int) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        tokens = _ALIAS_SPLIT_RE.split(raw)
    elif isinstance(raw, (list, tuple)):
        tokens = [str(item or "") for item in raw]
    else:
        raise CatalogValidationError(f"{field_label}格式非法")
    cleaned: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        text_val = normalize_display_text(token)
        if not text_val:
            continue
        if len(text_val) > 80 or "\r" in text_val or "\n" in text_val:
            raise CatalogValidationError(f"{field_label}单项长度不可超过 80 字符且不可换行")
        fold = text_val.casefold()
        if fold not in seen:
            seen.add(fold)
            cleaned.append(text_val)
    if len(cleaned) > limit:
        raise CatalogValidationError(f"{field_label}最多配置 {limit} 项")
    return cleaned


def _validate_catalog_key(catalog_key: str) -> str:
    normalized = str(catalog_key or "").strip().lower()
    if normalized not in CATALOG_META:
        raise CatalogValidationError(f"不支持的目录类型: {catalog_key}")
    return normalized


def _validate_institute_id(institute_id: Any) -> str:
    value = str(institute_id or "").strip()
    if not value or len(value) > 128 or value != str(institute_id):
        raise CatalogValidationError("缺少合法的院区标识（institute_id）")
    return value


def _baseline_version(catalog_key: str) -> str:
    if catalog_key == CATALOG_KEY_SURGERY:
        from .luxian_0609.surgery_procedure_catalog import CATALOG_VERSION

        return CATALOG_VERSION
    if catalog_key == CATALOG_KEY_SPECIAL_ANTIMICROBIAL:
        return SPECIAL_ANTIMICROBIAL_BASELINE_VERSION
    if catalog_key == CATALOG_KEY_KEY_ANTIMICROBIAL:
        return KEY_ANTIMICROBIAL_BASELINE_VERSION
    if catalog_key == CATALOG_KEY_INVASIVE:
        from .luxian_0609.extended_document.invasive_procedure_record import CATALOG_VERSION

        return CATALOG_VERSION
    raise CatalogValidationError(f"不支持的目录类型: {catalog_key}")


def _baseline_entries(catalog_key: str) -> dict[str, dict[str, Any]]:
    """返回内置默认基线字典（键为归一化主键，值为标准条目 dict）。"""
    if catalog_key == CATALOG_KEY_SURGERY:
        from .luxian_0609.surgery_procedure_catalog import _baseline_catalog_indexes

        by_code, _ = _baseline_catalog_indexes()
        return {
            code: {
                "key": code,
                "code": item.code,
                "name": item.name,
                "category": item.category,
                "effective_level": item.effective_level,
                "raw_level": item.raw_level,
                "baseline_source": item.source,
                "note": "",
            }
            for code, item in by_code.items()
        }
    if catalog_key == CATALOG_KEY_SPECIAL_ANTIMICROBIAL:
        from .luxian_0609.extended_document.antimicrobial_action_extraction import (
            SPECIAL_ANTIMICROBIALS,
        )

        return {
            normalize_name_key(name): {
                "key": normalize_name_key(name),
                "name": name,
                "aliases": [],
                "exclude_terms": [],
                "note": "",
            }
            for name in SPECIAL_ANTIMICROBIALS
        }
    if catalog_key == CATALOG_KEY_KEY_ANTIMICROBIAL:
        from .luxian_0609.key_antimicrobial_catalog import KEY_ANTIMICROBIALS

        return {
            normalize_name_key(name): {
                "key": normalize_name_key(name),
                "name": name,
                "category": category,
                "aliases": [],
                "exclude_terms": ["去甲万古霉素"] if name == "万古霉素" else [],
                "note": "",
            }
            for name, category, _pattern in KEY_ANTIMICROBIALS
        }
    if catalog_key == CATALOG_KEY_INVASIVE:
        from .luxian_0609.extended_document.invasive_procedure_record import (
            _baseline_invasive_procedure_catalog,
        )

        return {
            item.code: {
                "key": item.code,
                "code": item.code,
                "name": item.name,
                "note": "",
            }
            for item in _baseline_invasive_procedure_catalog()
        }
    raise CatalogValidationError(f"不支持的目录类型: {catalog_key}")


def _validate_and_normalize_entry(
    catalog_key: str,
    raw_entry: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    if not isinstance(raw_entry, Mapping):
        raise CatalogValidationError("条目内容必须是对象")
    note = normalize_display_text(raw_entry.get("note"))
    if len(note) > 200:
        raise CatalogValidationError("备注长度不可超过 200 字符")

    if catalog_key == CATALOG_KEY_SURGERY:
        code = normalize_code_key(raw_entry.get("code"))
        name = normalize_display_text(raw_entry.get("name"))
        category = normalize_display_text(raw_entry.get("category"))
        effective_level = normalize_display_text(raw_entry.get("effective_level"))
        if not code or len(code) > 40:
            raise CatalogValidationError("手术/操作编码不能为空且长度不超过 40 字符")
        if not name or len(name) > 160:
            raise CatalogValidationError("手术/操作名称不能为空且长度不超过 160 字符")
        if category not in SURGERY_CATEGORIES:
            raise CatalogValidationError(
                f"分类必须是 {' / '.join(SURGERY_CATEGORIES)} 之一"
            )
        if effective_level not in SURGERY_LEVELS:
            raise CatalogValidationError("手术级别必须是 空 / 一级 / 二级 / 三级 / 四级")
        if category in {"治疗性操作", "诊断性操作"} and effective_level:
            # 非手术操作不赋予手术分级，避免前端误导或四级歧义。
            effective_level = ""
        return code, {
            "code": code,
            "name": name,
            "category": category,
            "effective_level": effective_level,
            "note": note,
        }

    if catalog_key == CATALOG_KEY_SPECIAL_ANTIMICROBIAL:
        name = normalize_display_text(raw_entry.get("name"))
        key = normalize_name_key(name)
        if not key or len(name) > 80:
            raise CatalogValidationError("药品通用名不能为空且长度不超过 80 字符")
        aliases = _normalize_terms(raw_entry.get("aliases"), field_label="别名", limit=_MAX_ALIASES)
        exclude_terms = _normalize_terms(
            raw_entry.get("exclude_terms"), field_label="排除词", limit=_MAX_EXCLUDES
        )
        return key, {
            "name": name,
            "aliases": [a for a in aliases if a.casefold() != name.casefold()],
            "exclude_terms": exclude_terms,
            "note": note,
        }

    if catalog_key == CATALOG_KEY_KEY_ANTIMICROBIAL:
        name = normalize_display_text(raw_entry.get("name"))
        key = normalize_name_key(name)
        category = normalize_display_text(raw_entry.get("category"))
        if not key or len(name) > 80:
            raise CatalogValidationError("药品通用名不能为空且长度不超过 80 字符")
        if not category or len(category) > 60:
            raise CatalogValidationError("药品类别不能为空且长度不超过 60 字符")
        aliases = _normalize_terms(raw_entry.get("aliases"), field_label="别名", limit=_MAX_ALIASES)
        exclude_terms = _normalize_terms(
            raw_entry.get("exclude_terms"), field_label="排除词", limit=_MAX_EXCLUDES
        )
        return key, {
            "name": name,
            "category": category,
            "aliases": [a for a in aliases if a.casefold() != name.casefold()],
            "exclude_terms": exclude_terms,
            "note": note,
        }

    if catalog_key == CATALOG_KEY_INVASIVE:
        code = normalize_code_key(raw_entry.get("code"))
        name = normalize_display_text(raw_entry.get("name"))
        if not code or len(code) > 40:
            raise CatalogValidationError("有创操作编码不能为空且长度不超过 40 字符")
        if not name or len(name) > 160:
            raise CatalogValidationError("有创操作名称不能为空且长度不超过 160 字符")
        return code, {
            "code": code,
            "name": name,
            "note": note,
        }

    raise CatalogValidationError(f"不支持的目录类型: {catalog_key}")


def compute_catalog_version_hash(
    catalog_key: str,
    upserts: Mapping[str, Any],
    disabled: Sequence[str],
) -> str:
    canonical = {
        "catalog_key": catalog_key,
        "baseline_version": _baseline_version(catalog_key),
        "upserts": {k: upserts[k] for k in sorted(upserts)},
        "disabled": sorted(set(disabled)),
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _empty_overlay(institute_id: str, catalog_key: str) -> dict[str, Any]:
    return {
        "schema_version": CATALOG_OVERLAY_SCHEMA_VERSION,
        "catalog_key": catalog_key,
        "institute_id": institute_id,
        "revision": 0,
        "updated_at": None,
        "updated_by": "",
        "updated_by_name": "",
        "change_reason": "",
        "upserts": {},
        "disabled": [],
    }


def _normalize_overlay_payload(
    raw: Any,
    *,
    institute_id: str,
    catalog_key: str,
) -> dict[str, Any]:
    base = _empty_overlay(institute_id, catalog_key)
    if not isinstance(raw, Mapping):
        return base
    upserts_raw = raw.get("upserts")
    upserts: dict[str, dict[str, Any]] = {}
    if isinstance(upserts_raw, Mapping):
        for _k, entry in upserts_raw.items():
            try:
                norm_key, norm_entry = _validate_and_normalize_entry(catalog_key, entry)
            except CatalogValidationError:
                continue
            upserts[norm_key] = norm_entry
    disabled_raw = raw.get("disabled")
    disabled: list[str] = []
    if isinstance(disabled_raw, (list, tuple)):
        seen: set[str] = set()
        for item in disabled_raw:
            key = (
                normalize_code_key(item)
                if catalog_key in {CATALOG_KEY_SURGERY, CATALOG_KEY_INVASIVE}
                else normalize_name_key(item)
            )
            if key and key not in seen and key not in upserts:
                seen.add(key)
                disabled.append(key)
    disabled.sort()
    revision = raw.get("revision")
    return {
        "schema_version": CATALOG_OVERLAY_SCHEMA_VERSION,
        "catalog_key": catalog_key,
        "institute_id": institute_id,
        "revision": int(revision) if isinstance(revision, int) and revision >= 0 else 0,
        "updated_at": str(raw.get("updated_at") or "") or None,
        "updated_by": str(raw.get("updated_by") or ""),
        "updated_by_name": str(raw.get("updated_by_name") or ""),
        "change_reason": str(raw.get("change_reason") or ""),
        "upserts": upserts,
        "disabled": disabled,
    }


# ---------------------------------------------------------------------------
# 持久化层（复用 sync_config_registry，兼容 PG qc.sync_config_registry 与 SQLite）
# ---------------------------------------------------------------------------

def _session_factory(session_factory=None):
    if session_factory is not None:
        return session_factory
    from ..database import connection as db_connection

    factory = getattr(db_connection, "SessionLocal", None)
    if factory is not None:
        return factory
    eng = getattr(db_connection, "engine", None)
    if eng is not None:
        return lambda: Session(eng)
    return None


def _resolve_registry_table(session: Session) -> str | None:
    bind = session.get_bind()
    if bind is None:
        return None
    inspector = sa_inspect(bind)
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name == "postgresql":
        if inspector.has_table("sync_config_registry", schema="qc"):
            return "qc.sync_config_registry"
        if inspector.has_table("sync_config_registry"):
            return "sync_config_registry"
        return None
    if inspector.has_table("sync_config_registry", schema="qc"):
        return "qc.sync_config_registry"
    if inspector.has_table("sync_config_registry"):
        return "sync_config_registry"
    return None


def _registry_table_columns(session: Session, table_ref: str) -> set[str]:
    bind = session.get_bind()
    inspector = sa_inspect(bind)
    if "." in table_ref:
        schema_name, table_name = table_ref.split(".", 1)
    else:
        schema_name, table_name = None, table_ref
    return {col["name"] for col in inspector.get_columns(table_name, schema=schema_name)}


def _read_overlay_from_session(
    session: Session,
    table_ref: str,
    institute_id: str,
    catalog_key: str,
) -> dict[str, Any]:
    cfg_key = f"{institute_id}:{catalog_key}"
    row = session.execute(
        text(
            f"SELECT payload_json FROM {table_ref} "
            "WHERE namespace = :ns AND config_key = :ck LIMIT 1"
        ),
        {"ns": CATALOG_REGISTRY_NAMESPACE, "ck": cfg_key},
    ).mappings().first()
    if not row or not str(row.get("payload_json") or "").strip():
        return _empty_overlay(institute_id, catalog_key)
    try:
        parsed = json.loads(str(row["payload_json"]))
    except ValueError:
        logger.warning("qc_reference_catalog_payload_invalid key=%s", cfg_key)
        return _empty_overlay(institute_id, catalog_key)
    return _normalize_overlay_payload(parsed, institute_id=institute_id, catalog_key=catalog_key)


def _write_overlay_to_session(
    session: Session,
    table_ref: str,
    overlay: Mapping[str, Any],
    *,
    updated_by: str,
    change_reason: str,
) -> None:
    cfg_key = f"{overlay['institute_id']}:{overlay['catalog_key']}"
    payload_json = json.dumps(overlay, ensure_ascii=False, sort_keys=True)
    cols = _registry_table_columns(session, table_ref)
    existing = session.execute(
        text(
            f"SELECT 1 FROM {table_ref} WHERE namespace = :ns AND config_key = :ck LIMIT 1"
        ),
        {"ns": CATALOG_REGISTRY_NAMESPACE, "ck": cfg_key},
    ).first()
    if existing:
        set_parts = ["payload_json = :payload_json"]
        params: dict[str, Any] = {
            "ns": CATALOG_REGISTRY_NAMESPACE,
            "ck": cfg_key,
            "payload_json": payload_json,
        }
        if "updated_by" in cols:
            set_parts.append("updated_by = :updated_by")
            params["updated_by"] = updated_by
        if "source" in cols:
            set_parts.append("source = :source")
            params["source"] = "qc_reference_catalog_ui"
        if "change_reason" in cols:
            set_parts.append("change_reason = :change_reason")
            params["change_reason"] = change_reason
        if "version" in cols:
            set_parts.append("version = COALESCE(version, 0) + 1")
        if "updated_at" in cols:
            set_parts.append("updated_at = CURRENT_TIMESTAMP")
        session.execute(
            text(
                f"UPDATE {table_ref} SET {', '.join(set_parts)} "
                "WHERE namespace = :ns AND config_key = :ck"
            ),
            params,
        )
    else:
        insert_cols = ["namespace", "config_key", "payload_json"]
        params = {
            "ns": CATALOG_REGISTRY_NAMESPACE,
            "ck": cfg_key,
            "payload_json": payload_json,
        }
        values_expr = [":ns", ":ck", ":payload_json"]
        if "version" in cols:
            insert_cols.append("version")
            values_expr.append("1")
        if "updated_by" in cols:
            insert_cols.append("updated_by")
            values_expr.append(":updated_by")
            params["updated_by"] = updated_by
        if "source" in cols:
            insert_cols.append("source")
            values_expr.append(":source")
            params["source"] = "qc_reference_catalog_ui"
        if "change_reason" in cols:
            insert_cols.append("change_reason")
            values_expr.append(":change_reason")
            params["change_reason"] = change_reason
        session.execute(
            text(
                f"INSERT INTO {table_ref} ({', '.join(insert_cols)}) "
                f"VALUES ({', '.join(values_expr)})"
            ),
            params,
        )


def load_catalog_overlay(
    institute_id: str | None,
    catalog_key: str,
    *,
    session_factory=None,
) -> dict[str, Any]:
    key = _validate_catalog_key(catalog_key)
    inst = str(institute_id or "").strip()
    if not inst:
        return _empty_overlay("", key)
    factory = _session_factory(session_factory)
    if factory is None:
        return _empty_overlay(inst, key)
    try:
        with factory() as session:
            table_ref = _resolve_registry_table(session)
            if not table_ref:
                return _empty_overlay(inst, key)
            return _read_overlay_from_session(session, table_ref, inst, key)
    except Exception:
        logger.warning(
            "qc_reference_catalog_read_failed institute=%s catalog=%s",
            inst,
            key,
            exc_info=False,
        )
        return _empty_overlay(inst, key)


def _check_surgery_name_uniqueness(
    baseline: Mapping[str, Mapping[str, Any]],
    upserts: Mapping[str, Mapping[str, Any]],
    disabled: set[str],
) -> None:
    """保证所有启用中的手术/操作条目归一化名称唯一（与 _catalog_indexes 1:1 契约一致）。"""
    owner_by_name: dict[str, str] = {}
    for code, entry in baseline.items():
        if code in disabled or code in upserts:
            continue
        norm_name = normalize_name_key(entry["name"])
        if norm_name:
            owner_by_name[norm_name] = code
    for code, entry in upserts.items():
        norm_name = normalize_name_key(entry["name"])
        if not norm_name:
            continue
        existing_code = owner_by_name.get(norm_name)
        if existing_code is not None and existing_code != code:
            raise CatalogValidationError(
                f"名称“{entry['name']}”与现有启用条目编码 {existing_code} 冲突，请先修改或停用冲突条目"
            )
        owner_by_name[norm_name] = code


def _check_invasive_name_uniqueness(
    baseline: Mapping[str, Mapping[str, Any]],
    upserts: Mapping[str, Mapping[str, Any]],
    disabled: set[str],
) -> None:
    owner_by_name: dict[str, str] = {}
    for code, entry in baseline.items():
        if code in disabled or code in upserts:
            continue
        norm_name = normalize_name_key(entry["name"])
        if norm_name:
            owner_by_name[norm_name] = code
    for code, entry in upserts.items():
        norm_name = normalize_name_key(entry["name"])
        if not norm_name:
            continue
        existing_code = owner_by_name.get(norm_name)
        if existing_code is not None and existing_code != code:
            raise CatalogValidationError(
                f"有创操作名称“{entry['name']}”与现有启用条目编码 {existing_code} 冲突"
            )
        owner_by_name[norm_name] = code


def _validate_overlay_limits_and_uniqueness(
    catalog_key: str,
    baseline: Mapping[str, Mapping[str, Any]],
    upserts: Mapping[str, Mapping[str, Any]],
    disabled: set[str],
) -> None:
    max_overrides = int(CATALOG_META[catalog_key]["max_overrides"])
    if len(upserts) > max_overrides:
        raise CatalogValidationError(
            f"单院区自定义/覆盖条目数不可超过 {max_overrides} 条"
        )
    if catalog_key == CATALOG_KEY_SURGERY:
        _check_surgery_name_uniqueness(baseline, upserts, disabled)
    elif catalog_key == CATALOG_KEY_INVASIVE:
        _check_invasive_name_uniqueness(baseline, upserts, disabled)


# ---------------------------------------------------------------------------
# 编译运行时目录 & ContextVar 激活
# ---------------------------------------------------------------------------

_CLAUSE_SPLIT_RE = re.compile(r"[\r\n。；;]+")


@dataclass(frozen=True)
class DrugTextMatcher:
    """安全字面/内置正则药品匹配器（支持别名与排除词，无用户输入正则）。

    排除词自动区分两类临床常见写法：
    - 复合药名排除（如排除词本身包含通用名/别名，如「去甲万古霉素」排除「万古霉素」）：
      先剥离复合词再检测正文，避免误杀同句里的另一种药；
    - 剂型/途径修饰排除（如「皮试」「滴眼液」「外用」）：
      按单句/单行作用域排除，同一条医嘱或同一分句命中排除词则跳过，不误杀同文书其他有效给药句。
    """

    name: str
    category: str
    aliases: tuple[str, ...]
    exclude_terms: tuple[str, ...]
    _positive_pattern: re.Pattern[str]
    _compound_exclude_pattern: re.Pattern[str] | None = None
    _modifier_exclude_pattern: re.Pattern[str] | None = None

    def matches(self, text_value: str) -> bool:
        if not text_value:
            return False
        if self._compound_exclude_pattern is None and self._modifier_exclude_pattern is None:
            return bool(self._positive_pattern.search(text_value))
        for raw_clause in _CLAUSE_SPLIT_RE.split(text_value):
            clause = raw_clause.strip()
            if not clause:
                continue
            if self._modifier_exclude_pattern is not None and self._modifier_exclude_pattern.search(clause):
                continue
            candidate = (
                self._compound_exclude_pattern.sub(" ", clause)
                if self._compound_exclude_pattern is not None
                else clause
            )
            if self._positive_pattern.search(candidate):
                return True
        return False


def _compile_literal_drug_matcher(
    *,
    name: str,
    category: str = "",
    aliases: Sequence[str] = (),
    exclude_terms: Sequence[str] = (),
    builtin_pattern: re.Pattern[str] | None = None,
) -> DrugTextMatcher:
    norm_aliases = tuple(a for a in aliases if a and a.casefold() != name.casefold())
    norm_excludes = tuple(ex for ex in exclude_terms if ex)
    if builtin_pattern is not None and not norm_aliases and not norm_excludes:
        return DrugTextMatcher(
            name=name,
            category=category,
            aliases=(),
            exclude_terms=(),
            _positive_pattern=builtin_pattern,
            _compound_exclude_pattern=None,
            _modifier_exclude_pattern=None,
        )
    positive_parts = [re.escape(name), *(re.escape(alias) for alias in norm_aliases)]
    # 长词优先匹配，避免子串遮蔽
    positive_parts.sort(key=len, reverse=True)
    positive_pattern = re.compile("|".join(positive_parts), re.IGNORECASE)
    compound_excludes = [ex for ex in norm_excludes if positive_pattern.search(ex)]
    modifier_excludes = [ex for ex in norm_excludes if not positive_pattern.search(ex)]
    compound_pattern = (
        re.compile("|".join(sorted((re.escape(ex) for ex in compound_excludes), key=len, reverse=True)), re.IGNORECASE)
        if compound_excludes
        else None
    )
    modifier_pattern = (
        re.compile("|".join(sorted((re.escape(ex) for ex in modifier_excludes), key=len, reverse=True)), re.IGNORECASE)
        if modifier_excludes
        else None
    )
    return DrugTextMatcher(
        name=name,
        category=category,
        aliases=norm_aliases,
        exclude_terms=norm_excludes,
        _positive_pattern=positive_pattern,
        _compound_exclude_pattern=compound_pattern,
        _modifier_exclude_pattern=modifier_pattern,
    )


@dataclass(frozen=True)
class CompiledSurgeryCatalog:
    by_code: Mapping[str, Any]
    by_name: Mapping[str, Any]
    explicit_override_codes: frozenset[str]
    disabled_codes: frozenset[str]
    disabled_names: frozenset[str]
    revision: int
    version_hash: str


@dataclass(frozen=True)
class CompiledSpecialAntimicrobialCatalog:
    matchers: tuple[DrugTextMatcher, ...]
    by_name: Mapping[str, DrugTextMatcher]
    custom_names: frozenset[str]
    revision: int
    version_hash: str


@dataclass(frozen=True)
class CompiledKeyAntimicrobialCatalog:
    matchers: tuple[DrugTextMatcher, ...]
    revision: int
    version_hash: str


@dataclass(frozen=True)
class CompiledInvasiveProcedureCatalog:
    items: tuple[Any, ...]
    names: frozenset[str]
    revision: int
    version_hash: str


@dataclass(frozen=True)
class QcReferenceCatalogBundle:
    institute_id: str
    surgery: CompiledSurgeryCatalog
    special_antimicrobial: CompiledSpecialAntimicrobialCatalog
    key_antimicrobial: CompiledKeyAntimicrobialCatalog
    invasive: CompiledInvasiveProcedureCatalog


_ACTIVE_CATALOG_BUNDLE: ContextVar[QcReferenceCatalogBundle | None] = ContextVar(
    "qc_reference_catalog_bundle", default=None
)


def current_qc_reference_catalog_bundle() -> QcReferenceCatalogBundle | None:
    return _ACTIVE_CATALOG_BUNDLE.get()


@contextmanager
def activate_qc_reference_catalogs(bundle: QcReferenceCatalogBundle | None):
    token = _ACTIVE_CATALOG_BUNDLE.set(bundle)
    try:
        yield bundle
    finally:
        _ACTIVE_CATALOG_BUNDLE.reset(token)


def _compile_surgery_catalog(overlay: Mapping[str, Any]) -> CompiledSurgeryCatalog:
    from .luxian_0609.surgery_procedure_catalog import (
        SurgeryProcedureClassification,
        _baseline_catalog_indexes,
    )

    base_by_code, _ = _baseline_catalog_indexes()
    upserts = overlay.get("upserts") or {}
    disabled_codes = frozenset(overlay.get("disabled") or ())
    by_code: dict[str, SurgeryProcedureClassification] = {}
    by_name: dict[str, SurgeryProcedureClassification] = {}
    disabled_names: set[str] = set()
    explicit_overrides: set[str] = set()

    for code, item in base_by_code.items():
        if code in disabled_codes:
            disabled_names.add(normalize_name_key(item.name))
            continue
        if code in upserts:
            continue
        by_code[code] = item
        by_name[normalize_name_key(item.name)] = item

    for code, entry in upserts.items():
        is_baseline = code in base_by_code
        item = SurgeryProcedureClassification(
            code=entry["code"],
            name=entry["name"],
            category=entry["category"],
            effective_level=entry["effective_level"],
            raw_level=entry["effective_level"],
            source="hospital_override" if is_baseline else "hospital_custom",
            match_mode="",
        )
        by_code[code] = item
        by_name[normalize_name_key(item.name)] = item
        explicit_overrides.add(code)

    return CompiledSurgeryCatalog(
        by_code=by_code,
        by_name=by_name,
        explicit_override_codes=frozenset(explicit_overrides),
        disabled_codes=disabled_codes,
        disabled_names=frozenset(disabled_names),
        revision=int(overlay.get("revision") or 0),
        version_hash=compute_catalog_version_hash(
            CATALOG_KEY_SURGERY, upserts, list(disabled_codes)
        ),
    )


def _compile_special_antimicrobial_catalog(
    overlay: Mapping[str, Any],
) -> CompiledSpecialAntimicrobialCatalog:
    from .luxian_0609.extended_document.antimicrobial_action_extraction import (
        SPECIAL_ANTIMICROBIALS,
    )

    baseline_keys = {normalize_name_key(name): name for name in SPECIAL_ANTIMICROBIALS}
    upserts = overlay.get("upserts") or {}
    disabled = set(overlay.get("disabled") or ())

    matchers: list[DrugTextMatcher] = []
    custom_names: set[str] = set()

    for key, name in baseline_keys.items():
        if key in disabled:
            continue
        if key in upserts:
            entry = upserts[key]
            matchers.append(
                _compile_literal_drug_matcher(
                    name=entry["name"],
                    aliases=entry.get("aliases") or (),
                    exclude_terms=entry.get("exclude_terms") or (),
                )
            )
            custom_names.add(entry["name"])
            custom_names.update(entry.get("aliases") or ())
        else:
            matchers.append(_compile_literal_drug_matcher(name=name))

    for key in sorted(upserts):
        if key in baseline_keys:
            continue
        entry = upserts[key]
        matchers.append(
            _compile_literal_drug_matcher(
                name=entry["name"],
                aliases=entry.get("aliases") or (),
                exclude_terms=entry.get("exclude_terms") or (),
            )
        )
        custom_names.add(entry["name"])
        custom_names.update(entry.get("aliases") or ())

    by_name = {m.name: m for m in matchers}
    return CompiledSpecialAntimicrobialCatalog(
        matchers=tuple(matchers),
        by_name=by_name,
        custom_names=frozenset(custom_names),
        revision=int(overlay.get("revision") or 0),
        version_hash=compute_catalog_version_hash(
            CATALOG_KEY_SPECIAL_ANTIMICROBIAL, upserts, list(disabled)
        ),
    )


def _compile_key_antimicrobial_catalog(
    overlay: Mapping[str, Any],
) -> CompiledKeyAntimicrobialCatalog:
    from .luxian_0609.key_antimicrobial_catalog import KEY_ANTIMICROBIALS

    baseline_by_key = {
        normalize_name_key(name): (name, category, pattern)
        for name, category, pattern in KEY_ANTIMICROBIALS
    }
    upserts = overlay.get("upserts") or {}
    disabled = set(overlay.get("disabled") or ())
    matchers: list[DrugTextMatcher] = []

    for key, (name, category, pattern) in baseline_by_key.items():
        if key in disabled:
            continue
        if key in upserts:
            entry = upserts[key]
            matchers.append(
                _compile_literal_drug_matcher(
                    name=entry["name"],
                    category=entry["category"],
                    aliases=entry.get("aliases") or (),
                    exclude_terms=entry.get("exclude_terms") or (),
                )
            )
        else:
            matchers.append(
                _compile_literal_drug_matcher(
                    name=name,
                    category=category,
                    builtin_pattern=pattern,
                )
            )

    for key in sorted(upserts):
        if key in baseline_by_key:
            continue
        entry = upserts[key]
        matchers.append(
            _compile_literal_drug_matcher(
                name=entry["name"],
                category=entry["category"],
                aliases=entry.get("aliases") or (),
                exclude_terms=entry.get("exclude_terms") or (),
            )
        )

    return CompiledKeyAntimicrobialCatalog(
        matchers=tuple(matchers),
        revision=int(overlay.get("revision") or 0),
        version_hash=compute_catalog_version_hash(
            CATALOG_KEY_KEY_ANTIMICROBIAL, upserts, list(disabled)
        ),
    )


def _compile_invasive_procedure_catalog(
    overlay: Mapping[str, Any],
) -> CompiledInvasiveProcedureCatalog:
    from .luxian_0609.extended_document.invasive_procedure_record import (
        InvasiveProcedure,
        _baseline_invasive_procedure_catalog,
    )

    base_items = _baseline_invasive_procedure_catalog()
    base_by_code = {item.code: item for item in base_items}
    upserts = overlay.get("upserts") or {}
    disabled = set(overlay.get("disabled") or ())

    items: list[InvasiveProcedure] = []
    for item in base_items:
        if item.code in disabled:
            continue
        if item.code in upserts:
            entry = upserts[item.code]
            items.append(InvasiveProcedure(entry["code"], entry["name"]))
        else:
            items.append(item)

    for code in sorted(upserts):
        if code in base_by_code:
            continue
        entry = upserts[code]
        items.append(InvasiveProcedure(entry["code"], entry["name"]))

    result_items = tuple(items)
    return CompiledInvasiveProcedureCatalog(
        items=result_items,
        names=frozenset(item.name for item in result_items),
        revision=int(overlay.get("revision") or 0),
        version_hash=compute_catalog_version_hash(
            CATALOG_KEY_INVASIVE, upserts, list(disabled)
        ),
    )


def compile_catalog_bundle(
    institute_id: str,
    overlays_by_key: Mapping[str, Mapping[str, Any]],
) -> QcReferenceCatalogBundle:
    normalized = {
        key: _normalize_overlay_payload(
            overlays_by_key.get(key), institute_id=institute_id, catalog_key=key
        )
        for key in CATALOG_KEYS
    }
    return QcReferenceCatalogBundle(
        institute_id=institute_id,
        surgery=_compile_surgery_catalog(normalized[CATALOG_KEY_SURGERY]),
        special_antimicrobial=_compile_special_antimicrobial_catalog(
            normalized[CATALOG_KEY_SPECIAL_ANTIMICROBIAL]
        ),
        key_antimicrobial=_compile_key_antimicrobial_catalog(
            normalized[CATALOG_KEY_KEY_ANTIMICROBIAL]
        ),
        invasive=_compile_invasive_procedure_catalog(normalized[CATALOG_KEY_INVASIVE]),
    )


def load_live_institute_catalog_bundle(
    institute_id: str | None,
    *,
    session_factory=None,
) -> QcReferenceCatalogBundle | None:
    inst = str(institute_id or "").strip()
    if not inst:
        return None
    overlays = {
        key: load_catalog_overlay(inst, key, session_factory=session_factory)
        for key in CATALOG_KEYS
    }
    if all(not ov["upserts"] and not ov["disabled"] for ov in overlays.values()):
        # 未配置任何院区覆盖时返回 None，保持零开销默认基线。
        return None
    return compile_catalog_bundle(inst, overlays)


@contextmanager
def activate_live_institute_catalogs(
    institute_id: str | None,
    *,
    session_factory=None,
):
    bundle = load_live_institute_catalog_bundle(institute_id, session_factory=session_factory)
    with activate_qc_reference_catalogs(bundle):
        yield bundle


def capture_catalog_snapshots_for_institutes(
    institute_ids: Iterable[str | None],
    *,
    session_factory=None,
) -> dict[str, Any]:
    """创建 LX0609 任务时冻结涉及院区的 4 份目录增量与版本哈希。"""
    unique_institutes = sorted(
        {str(inst or "").strip() for inst in institute_ids if str(inst or "").strip()}
    )
    institutes_payload: dict[str, Any] = {}
    for inst in unique_institutes:
        catalogs_payload: dict[str, Any] = {}
        for key in CATALOG_KEYS:
            overlay = load_catalog_overlay(inst, key, session_factory=session_factory)
            catalogs_payload[key] = {
                "baseline_version": _baseline_version(key),
                "revision": overlay["revision"],
                "sha256": compute_catalog_version_hash(
                    key, overlay["upserts"], overlay["disabled"]
                ),
                "upserts": overlay["upserts"],
                "disabled": overlay["disabled"],
            }
        institutes_payload[inst] = catalogs_payload
    return {
        "schema_version": CATALOG_SNAPSHOT_SCHEMA_VERSION,
        "institutes": institutes_payload,
    }


def bundle_from_task_snapshot(
    filters_or_snapshot: Mapping[str, Any] | None,
    institute_id: str | None,
) -> QcReferenceCatalogBundle | None:
    """从任务 filters_json（或直接传入的冻结快照）还原指定院区的编译目录。"""
    if not isinstance(filters_or_snapshot, Mapping):
        return None
    snapshot = (
        filters_or_snapshot.get(LX0609_REFERENCE_CATALOGS_FILTER_KEY)
        if LX0609_REFERENCE_CATALOGS_FILTER_KEY in filters_or_snapshot
        else filters_or_snapshot
    )
    if not isinstance(snapshot, Mapping):
        return None
    institutes_map = snapshot.get("institutes")
    if not isinstance(institutes_map, Mapping):
        return None
    inst = str(institute_id or "").strip()
    entry = institutes_map.get(inst)
    if not isinstance(entry, Mapping):
        return None
    if all(
        not (entry.get(key) or {}).get("upserts")
        and not (entry.get(key) or {}).get("disabled")
        for key in CATALOG_KEYS
    ):
        return None
    return compile_catalog_bundle(inst, entry)


@contextmanager
def activate_task_reference_catalogs(
    filters_or_snapshot: Mapping[str, Any] | None,
    institute_id: str | None,
):
    bundle = bundle_from_task_snapshot(filters_or_snapshot, institute_id)
    with activate_qc_reference_catalogs(bundle):
        yield bundle


# ---------------------------------------------------------------------------
# 查询、编辑、状态切换、CSV 批量导入与恢复默认
# ---------------------------------------------------------------------------

def _build_merged_view_items(
    catalog_key: str,
    overlay: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    baseline = _baseline_entries(catalog_key)
    upserts = overlay.get("upserts") or {}
    disabled = set(overlay.get("disabled") or ())

    merged: list[dict[str, Any]] = []
    counts = {
        "total": 0,
        "active": 0,
        "baseline": 0,
        "overridden": 0,
        "custom": 0,
        "disabled": 0,
        "surgery": 0,
        "operation": 0,
        "level_four_surgery": 0,
    }

    def _record_stats(item: Mapping[str, Any]) -> None:
        counts["total"] += 1
        src = item["override_status"]
        counts[src] = counts.get(src, 0) + 1
        if src != "disabled":
            counts["active"] += 1
            if catalog_key == CATALOG_KEY_SURGERY:
                if item.get("category") == SURGERY_CATEGORY:
                    counts["surgery"] += 1
                    if item.get("effective_level") == "四级":
                        counts["level_four_surgery"] += 1
                else:
                    counts["operation"] += 1

    for key, base_entry in baseline.items():
        if key in disabled:
            item = {
                **base_entry,
                "key": key,
                "override_status": "disabled",
                "is_baseline": True,
                "active": False,
            }
        elif key in upserts:
            item = {
                **base_entry,
                **upserts[key],
                "key": key,
                "override_status": "overridden",
                "is_baseline": True,
                "active": True,
            }
        else:
            item = {
                **base_entry,
                "key": key,
                "override_status": "baseline",
                "is_baseline": True,
                "active": True,
            }
        merged.append(item)
        _record_stats(item)

    for key in sorted(upserts):
        if key in baseline:
            continue
        item = {
            **upserts[key],
            "key": key,
            "override_status": "custom",
            "is_baseline": False,
            "active": True,
        }
        if catalog_key == CATALOG_KEY_SURGERY:
            item.setdefault("raw_level", item.get("effective_level", ""))
            item.setdefault("baseline_source", "hospital_custom")
        merged.append(item)
        _record_stats(item)

    return merged, counts


def list_catalog_summaries(
    institute_id: str | None,
    *,
    can_edit: bool,
    available_institutes: Sequence[str] = (),
    session_factory=None,
) -> dict[str, Any]:
    inst = str(institute_id or "").strip()
    summaries: list[dict[str, Any]] = []
    for key in CATALOG_KEYS:
        meta = CATALOG_META[key]
        overlay = load_catalog_overlay(inst, key, session_factory=session_factory)
        _, counts = _build_merged_view_items(key, overlay)
        version_hash = compute_catalog_version_hash(
            key, overlay["upserts"], overlay["disabled"]
        )
        summaries.append(
            {
                "key": key,
                "title": meta["title"],
                "short_title": meta["short_title"],
                "description": meta["description"],
                "affected_rules": list(meta["affected_rules"]),
                "policy": meta["policy"],
                "baseline_version": _baseline_version(key),
                "revision": overlay["revision"],
                "version_hash": version_hash,
                "short_hash": version_hash[:12],
                "updated_at": overlay["updated_at"],
                "updated_by_name": overlay["updated_by_name"],
                "change_reason": overlay["change_reason"],
                "summary": counts,
                "override_count": counts["overridden"] + counts["custom"] + counts["disabled"],
            }
        )
    return {
        "institute_id": inst,
        "can_edit": bool(can_edit and inst),
        "can_edit_role": bool(can_edit),
        "available_institutes": list(available_institutes),
        "catalogs": summaries,
    }


def query_catalog_items(
    institute_id: str | None,
    catalog_key: str,
    *,
    keyword: str = "",
    category: str = "",
    effective_level: str = "",
    source_filter: str = "",
    page: int = 1,
    page_size: int = 20,
    session_factory=None,
) -> dict[str, Any]:
    key = _validate_catalog_key(catalog_key)
    inst = str(institute_id or "").strip()
    overlay = load_catalog_overlay(inst, key, session_factory=session_factory)
    merged, counts = _build_merged_view_items(key, overlay)
    version_hash = compute_catalog_version_hash(
        key, overlay["upserts"], overlay["disabled"]
    )

    kw = str(keyword or "").strip().casefold()
    norm_cat = str(category or "").strip()
    norm_level = str(effective_level or "").strip()
    norm_source = str(source_filter or "").strip().lower()

    def _matches(item: Mapping[str, Any]) -> bool:
        if norm_source and norm_source != "all":
            if norm_source == "modified":
                if item["override_status"] not in {"overridden", "custom", "disabled"}:
                    return False
            elif item["override_status"] != norm_source:
                return False
        if norm_cat:
            if key == CATALOG_KEY_SURGERY and norm_cat == "operation":
                if item.get("category") not in OPERATION_CATEGORIES:
                    return False
            elif item.get("category") != norm_cat:
                return False
        if norm_level and item.get("effective_level") != norm_level:
            return False
        if kw:
            haystacks = [
                str(item.get("code") or ""),
                str(item.get("name") or ""),
                str(item.get("category") or ""),
                str(item.get("note") or ""),
                " ".join(item.get("aliases") or ()),
                " ".join(item.get("exclude_terms") or ()),
            ]
            if not any(kw in h.casefold() for h in haystacks):
                return False
        return True

    filtered = [item for item in merged if _matches(item)]

    status_rank = {"custom": 0, "overridden": 1, "disabled": 2, "baseline": 3}
    level_rank = {"四级": 4, "三级": 3, "二级": 2, "一级": 1}
    if key == CATALOG_KEY_SURGERY:
        filtered.sort(
            key=lambda item: (
                status_rank.get(item["override_status"], 9),
                item.get("category") != SURGERY_CATEGORY,
                -level_rank.get(str(item.get("effective_level") or ""), 0),
                str(item.get("code") or ""),
            )
        )
    else:
        filtered.sort(
            key=lambda item: (
                status_rank.get(item["override_status"], 9),
                str(item.get("category") or ""),
                str(item.get("code") or item.get("name") or ""),
            )
        )

    total_filtered = len(filtered)
    start = (page - 1) * page_size
    page_items = filtered[start : start + page_size]

    categories_available: list[str] = []
    if key == CATALOG_KEY_SURGERY:
        categories_available = list(SURGERY_CATEGORIES)
    elif key == CATALOG_KEY_KEY_ANTIMICROBIAL:
        categories_available = sorted(
            {str(item.get("category") or "") for item in merged if item.get("category")}
        )

    meta = CATALOG_META[key]
    total_pages = (total_filtered + page_size - 1) // page_size if total_filtered else 0
    return {
        "institute_id": inst,
        "catalog_key": key,
        "title": meta["title"],
        "description": meta["description"],
        "affected_rules": list(meta["affected_rules"]),
        "policy": meta["policy"],
        "baseline_version": _baseline_version(key),
        "revision": overlay["revision"],
        "version_hash": version_hash,
        "short_hash": version_hash[:12],
        "updated_at": overlay["updated_at"],
        "updated_by_name": overlay["updated_by_name"],
        "change_reason": overlay["change_reason"],
        "summary": counts,
        "filter_options": {
            "categories": categories_available,
            "levels": ["四级", "三级", "二级", "一级"] if key == CATALOG_KEY_SURGERY else [],
            "sources": [
                {"value": "modified", "label": "仅本院变更"},
                {"value": "baseline", "label": "内置基线"},
                {"value": "overridden", "label": "本院覆盖"},
                {"value": "custom", "label": "本院新增"},
                {"value": "disabled", "label": "已停用"},
            ],
        },
        "items": page_items,
        "total": total_filtered,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total": total_filtered,
            "total_pages": total_pages,
        },
    }


def _mutate_overlay(
    institute_id: str,
    catalog_key: str,
    mutator,
    *,
    actor_id: str,
    actor_name: str,
    expected_revision: int | None,
    change_reason: str,
    session_factory=None,
) -> dict[str, Any]:
    inst = _validate_institute_id(institute_id)
    key = _validate_catalog_key(catalog_key)
    factory = _session_factory(session_factory)
    if factory is None:
        raise CatalogError("catalog_storage_unavailable", "配置存储暂不可用", status_code=503)

    baseline = _baseline_entries(key)
    with factory() as session:
        table_ref = _resolve_registry_table(session)
        if not table_ref:
            raise CatalogError("catalog_storage_unavailable", "配置注册表不存在", status_code=503)
        current = _read_overlay_from_session(session, table_ref, inst, key)
        if expected_revision is not None and current["revision"] != expected_revision:
            raise CatalogConflictError(
                f"目录已被其他管理员更新（当前版本 v{current['revision']}），请刷新后重试",
                current_revision=current["revision"],
            )
        upserts = {k: dict(v) for k, v in current["upserts"].items()}
        disabled = set(current["disabled"])
        extra_result = mutator(baseline, upserts, disabled)
        _validate_overlay_limits_and_uniqueness(key, baseline, upserts, disabled)

        updated = {
            "schema_version": CATALOG_OVERLAY_SCHEMA_VERSION,
            "catalog_key": key,
            "institute_id": inst,
            "revision": current["revision"] + 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "updated_by": str(actor_id or ""),
            "updated_by_name": str(actor_name or actor_id or ""),
            "change_reason": normalize_display_text(change_reason)[:200],
            "upserts": upserts,
            "disabled": sorted(disabled),
        }
        _write_overlay_to_session(
            session,
            table_ref,
            updated,
            updated_by=str(actor_id or "system"),
            change_reason=updated["change_reason"],
        )
        session.commit()

    version_hash = compute_catalog_version_hash(key, updated["upserts"], updated["disabled"])
    return {
        "institute_id": inst,
        "catalog_key": key,
        "revision": updated["revision"],
        "version_hash": version_hash,
        "short_hash": version_hash[:12],
        "updated_at": updated["updated_at"],
        "updated_by_name": updated["updated_by_name"],
        **(extra_result or {}),
    }


def upsert_catalog_item(
    institute_id: str,
    catalog_key: str,
    item_payload: Mapping[str, Any],
    *,
    actor_id: str,
    actor_name: str = "",
    expected_revision: int | None = None,
    change_reason: str = "",
    session_factory=None,
) -> dict[str, Any]:
    key = _validate_catalog_key(catalog_key)
    norm_key, norm_entry = _validate_and_normalize_entry(key, item_payload)

    def _apply(baseline, upserts, disabled):
        disabled.discard(norm_key)
        upserts[norm_key] = norm_entry
        return {
            "item_key": norm_key,
            "override_status": "overridden" if norm_key in baseline else "custom",
            "item": norm_entry,
        }

    return _mutate_overlay(
        institute_id,
        key,
        _apply,
        actor_id=actor_id,
        actor_name=actor_name,
        expected_revision=expected_revision,
        change_reason=change_reason or f"更新目录条目 {norm_key}",
        session_factory=session_factory,
    )


def update_catalog_item_status(
    institute_id: str,
    catalog_key: str,
    raw_key: str,
    action: str,
    *,
    actor_id: str,
    actor_name: str = "",
    expected_revision: int | None = None,
    change_reason: str = "",
    session_factory=None,
) -> dict[str, Any]:
    key = _validate_catalog_key(catalog_key)
    norm_key = (
        normalize_code_key(raw_key)
        if key in {CATALOG_KEY_SURGERY, CATALOG_KEY_INVASIVE}
        else normalize_name_key(raw_key)
    )
    if not norm_key:
        raise CatalogValidationError("条目标识不能为空")
    norm_action = str(action or "").strip().lower()
    if norm_action not in {"disable", "restore", "delete_custom"}:
        raise CatalogValidationError("不支持的状态操作，仅允许 disable / restore / delete_custom")

    def _apply(baseline, upserts, disabled):
        in_baseline = norm_key in baseline
        if norm_action == "disable":
            if not in_baseline:
                raise CatalogValidationError("自定义条目请使用删除操作，仅内置基线条目支持停用")
            upserts.pop(norm_key, None)
            disabled.add(norm_key)
            return {"item_key": norm_key, "override_status": "disabled"}
        if norm_action == "restore":
            if not in_baseline:
                raise CatalogValidationError("仅内置基线条目支持还原默认")
            upserts.pop(norm_key, None)
            disabled.discard(norm_key)
            return {"item_key": norm_key, "override_status": "baseline"}
        # delete_custom
        if in_baseline:
            raise CatalogValidationError("内置基线条目不可删除，请使用停用或还原默认")
        if norm_key not in upserts:
            raise CatalogError("catalog_item_not_found", "未找到该自定义条目", status_code=404)
        upserts.pop(norm_key, None)
        return {"item_key": norm_key, "override_status": "deleted"}

    return _mutate_overlay(
        institute_id,
        key,
        _apply,
        actor_id=actor_id,
        actor_name=actor_name,
        expected_revision=expected_revision,
        change_reason=change_reason or f"{norm_action} {norm_key}",
        session_factory=session_factory,
    )


def reset_catalog_to_baseline(
    institute_id: str,
    catalog_key: str,
    *,
    actor_id: str,
    actor_name: str = "",
    expected_revision: int | None = None,
    change_reason: str = "",
    session_factory=None,
) -> dict[str, Any]:
    key = _validate_catalog_key(catalog_key)

    def _apply(_baseline, upserts, disabled):
        cleared = len(upserts) + len(disabled)
        upserts.clear()
        disabled.clear()
        return {"cleared_overrides": cleared}

    return _mutate_overlay(
        institute_id,
        key,
        _apply,
        actor_id=actor_id,
        actor_name=actor_name,
        expected_revision=expected_revision,
        change_reason=change_reason or "恢复内置默认基线",
        session_factory=session_factory,
    )


def _decode_csv_bytes(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw.lstrip("\ufeff")
    if len(raw) > _MAX_CSV_BYTES:
        raise CatalogValidationError("CSV 文件大小不可超过 2MB")
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CatalogValidationError("无法识别 CSV 文件编码，请使用 UTF-8 或 GBK 编码保存")


_HEADER_ALIASES = {
    "编码": "code",
    "编码(code)": "code",
    "手术编码": "code",
    "操作编码": "code",
    "名称": "name",
    "名称(name)": "name",
    "通用名": "name",
    "通用名(name)": "name",
    "操作名称": "name",
    "操作名称(name)": "name",
    "分类": "category",
    "分类(category)": "category",
    "类别": "category",
    "类别(category)": "category",
    "药物分类": "category",
    "药物类别": "category",
    "手术级别": "effective_level",
    "手术级别(effective_level)": "effective_level",
    "级别": "effective_level",
    "别名": "aliases",
    "别名(aliases,竖线分隔)": "aliases",
    "排除词": "exclude_terms",
    "排除词(exclude_terms,竖线分隔)": "exclude_terms",
    "状态": "status",
    "状态(status)": "status",
    "备注": "note",
    "备注(note)": "note",
}


def _normalize_csv_header(name: str) -> str:
    cleaned = normalize_display_text(name).lower()
    return _HEADER_ALIASES.get(cleaned, cleaned)


def import_catalog_csv(
    institute_id: str,
    catalog_key: str,
    raw_content: bytes | str,
    *,
    mode: str = "merge",
    actor_id: str,
    actor_name: str = "",
    expected_revision: int | None = None,
    change_reason: str = "",
    session_factory=None,
) -> dict[str, Any]:
    key = _validate_catalog_key(catalog_key)
    norm_mode = str(mode or "merge").strip().lower()
    if norm_mode not in {"merge", "replace_overrides"}:
        raise CatalogValidationError("导入模式仅支持 merge 或 replace_overrides")

    csv_text = _decode_csv_bytes(raw_content)
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise CatalogValidationError("CSV 缺少表头行")
    mapped_headers = [_normalize_csv_header(h or "") for h in reader.fieldnames]
    required_cols = (
        {"code", "name", "category"}
        if key == CATALOG_KEY_SURGERY
        else {"name"}
        if key == CATALOG_KEY_SPECIAL_ANTIMICROBIAL
        else {"name", "category"}
        if key == CATALOG_KEY_KEY_ANTIMICROBIAL
        else {"code", "name"}
    )
    missing_cols = sorted(required_cols - set(mapped_headers))
    if missing_cols:
        raise CatalogValidationError(f"CSV 缺少必填列: {', '.join(missing_cols)}")

    baseline = _baseline_entries(key)
    parsed_ops: list[tuple[int, str, str, dict[str, Any] | None]] = []
    errors: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for row_index, raw_row in enumerate(reader, start=2):
        if row_index - 1 > _MAX_CSV_ROWS:
            raise CatalogValidationError(f"单次导入最多支持 {_MAX_CSV_ROWS} 行数据")
        row = {
            _normalize_csv_header(k or ""): normalize_display_text(v)
            for k, v in raw_row.items()
            if k is not None
        }
        if not any(row.values()):
            continue
        status_raw = str(row.get("status") or "active").strip().lower()
        if status_raw in {"active", "enabled", "启用", "1", "true", ""}:
            status_val = "active"
        elif status_raw in {"disabled", "停用", "0", "false"}:
            status_val = "disabled"
        else:
            errors.append({"row": row_index, "message": f"状态列非法: {row.get('status')}"})
            continue

        if status_val == "disabled":
            item_key = (
                normalize_code_key(row.get("code"))
                if key in {CATALOG_KEY_SURGERY, CATALOG_KEY_INVASIVE}
                else normalize_name_key(row.get("name"))
            )
            if not item_key:
                errors.append({"row": row_index, "message": "停用行缺少主键（编码或通用名）"})
                continue
            if item_key not in baseline:
                errors.append({"row": row_index, "message": f"条目 {item_key} 不在内置基线中，无法停用"})
                continue
            if item_key in seen_keys:
                errors.append({"row": row_index, "message": f"CSV 内存在重复主键: {item_key}"})
                continue
            seen_keys.add(item_key)
            parsed_ops.append((row_index, "disabled", item_key, None))
            continue

        try:
            item_key, norm_entry = _validate_and_normalize_entry(key, row)
        except CatalogValidationError as exc:
            errors.append({"row": row_index, "message": exc.message})
            continue
        if item_key in seen_keys:
            errors.append({"row": row_index, "message": f"CSV 内存在重复主键: {item_key}"})
            continue
        seen_keys.add(item_key)
        parsed_ops.append((row_index, "active", item_key, norm_entry))

    if errors:
        raise CatalogValidationError(
            f"CSV 校验失败，共 {len(errors)} 行存在错误，未写入任何变更",
            errors=errors[:50],
        )
    if not parsed_ops:
        raise CatalogValidationError("CSV 中没有可导入的有效数据行")

    def _apply(base_map, upserts, disabled):
        if norm_mode == "replace_overrides":
            upserts.clear()
            disabled.clear()
        added = 0
        updated_cnt = 0
        disabled_cnt = 0
        for _row_idx, status_val, item_key, entry in parsed_ops:
            if status_val == "disabled":
                upserts.pop(item_key, None)
                disabled.add(item_key)
                disabled_cnt += 1
            else:
                was_present = item_key in upserts or item_key in base_map
                disabled.discard(item_key)
                upserts[item_key] = entry
                if was_present:
                    updated_cnt += 1
                else:
                    added += 1
        return {
            "imported_rows": len(parsed_ops),
            "added": added,
            "updated": updated_cnt,
            "disabled": disabled_cnt,
            "mode": norm_mode,
        }

    return _mutate_overlay(
        institute_id,
        key,
        _apply,
        actor_id=actor_id,
        actor_name=actor_name,
        expected_revision=expected_revision,
        change_reason=change_reason or f"CSV批量导入({norm_mode}, {len(parsed_ops)}行)",
        session_factory=session_factory,
    )


def build_catalog_csv_template(catalog_key: str) -> tuple[str, bytes]:
    key = _validate_catalog_key(catalog_key)
    meta = CATALOG_META[key]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(meta["csv_columns"])
    for sample in meta["sample_rows"]:
        writer.writerow(sample)
    filename = f"{key}_import_template.csv"
    return filename, ("\ufeff" + buf.getvalue()).encode("utf-8")
