"""出院记录科室写法目录存储、乐观锁与运行时解析回退链。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from threading import RLock
from typing import Any, Literal, Mapping, Sequence

from ..config_registry import get_config, set_config
from .style_guard import (
    DETAIL_LEVELS,
    SECTION_KEYS,
    StyleValidationError,
    normalize_department_name,
    validate_style_payload,
)

logger = logging.getLogger(__name__)

STYLE_CONFIG_NAMESPACE = "discharge_style_profiles"
STYLE_CONFIG_KEY = "catalog"

BUILTIN_DEFAULT_SECTIONS: dict[str, str] = {
    "entry": "入院情况用一段，开头直接写本次主要症状与时长，选择相关入院表现和检查，略去空泛套话。",
    "course": "诊疗经过一般以入院后起笔，依次交代关键检查、实际处置、重要转折和反应，保留手术、抢救、转科、病理、输血与危急值；长短按证据密度调整，不逐日摘抄。",
    "condition": "出院情况简写患者最近症状、残留问题及客观体征。",
    "advice": "医嘱简洁逐项，绝不仿照常规补齐不存在的结果、复查时点、出院许可、常规宣教或用药。",
}

_CATALOG_LOCK = RLock()


class RevisionConflictError(RuntimeError):
    """乐观锁版本冲突异常。"""


@dataclass(frozen=True)
class ResolvedDischargeStyle:
    source: Literal["department", "default", "builtin"]
    profile_key: str
    display_name: str
    detail_level: str
    sections: dict[str, str]
    focus_keywords: tuple[str, ...]


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


def _empty_catalog() -> dict[str, Any]:
    return {
        "revision": 0,
        "updated_at": None,
        "default_profile": None,
        "departments": {},
    }


def _builtin_resolved() -> ResolvedDischargeStyle:
    return ResolvedDischargeStyle(
        source="builtin",
        profile_key="builtin",
        display_name="全院默认（内置）",
        detail_level="standard",
        sections=dict(BUILTIN_DEFAULT_SECTIONS),
        focus_keywords=(),
    )


def _normalize_loaded_catalog(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return _empty_catalog()
    revision = raw.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        revision = 0
    default_profile = raw.get("default_profile")
    if not isinstance(default_profile, Mapping):
        default_profile = None
    else:
        default_profile = deepcopy(dict(default_profile))
    raw_depts = raw.get("departments")
    departments: dict[str, dict[str, Any]] = {}
    if isinstance(raw_depts, Mapping):
        for k, v in raw_depts.items():
            if isinstance(k, str) and k.strip() and isinstance(v, Mapping):
                departments[k.strip()] = deepcopy(dict(v))
    return {
        "revision": revision,
        "updated_at": raw.get("updated_at"),
        "default_profile": default_profile,
        "departments": departments,
    }


def _load_catalog_raw() -> dict[str, Any]:
    raw = get_config(STYLE_CONFIG_NAMESPACE, STYLE_CONFIG_KEY)
    return _normalize_loaded_catalog(raw)


def _persist_catalog(catalog: dict[str, Any], *, updated_by: str, reason: str) -> None:
    ok = set_config(
        STYLE_CONFIG_NAMESPACE,
        STYLE_CONFIG_KEY,
        catalog,
        updated_by=updated_by or "system",
        source="discharge_style_store",
        change_reason=reason,
    )
    if not ok:
        raise RuntimeError("保存出院记录科室写法目录失败")


def _check_revision(catalog: Mapping[str, Any], expected_revision: int | None) -> None:
    if expected_revision is not None and catalog["revision"] != expected_revision:
        raise RevisionConflictError(
            f"配置版本已变更为 {catalog['revision']}，请刷新后重试"
        )


def _public_catalog_view(catalog: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "revision": catalog["revision"],
        "updated_at": catalog["updated_at"],
        "default_profile": deepcopy(catalog["default_profile"]),
        "departments": deepcopy(catalog["departments"]),
        "builtin_default": {
            "detail_level": "standard",
            "sections": dict(BUILTIN_DEFAULT_SECTIONS),
            "focus_keywords": [],
        },
    }


def get_style_catalog() -> dict[str, Any]:
    """读取完整科室写法配置目录（附带内置默认定义）。"""
    with _CATALOG_LOCK:
        catalog = _load_catalog_raw()
        return _public_catalog_view(catalog)


def save_default_profile(
    *,
    detail_level: str,
    sections: Mapping[str, Any],
    focus_keywords: Sequence[Any],
    expected_revision: int | None,
    updated_by: str,
) -> dict[str, Any]:
    """保存全院默认写法配置。"""
    cleaned = validate_style_payload(
        detail_level=detail_level,
        sections=sections,
        focus_keywords=focus_keywords,
    )
    with _CATALOG_LOCK:
        catalog = _load_catalog_raw()
        _check_revision(catalog, expected_revision)
        now = _now_iso()
        catalog["default_profile"] = {
            "detail_level": cleaned["detail_level"],
            "sections": cleaned["sections"],
            "focus_keywords": cleaned["focus_keywords"],
            "updated_at": now,
        }
        catalog["revision"] += 1
        catalog["updated_at"] = now
        _persist_catalog(catalog, updated_by=updated_by, reason="update_default_profile")
        return _public_catalog_view(catalog)


def _department_identity_tokens(profile_key: str, display_name: str, aliases: Sequence[str]) -> set[str]:
    tokens = {
        normalize_department_name(profile_key),
        normalize_department_name(display_name),
        *(normalize_department_name(a) for a in aliases),
    }
    return {t for t in tokens if t}


def upsert_department_profile(
    *,
    profile_key: str,
    display_name: str,
    aliases: Sequence[Any],
    enabled: bool,
    detail_level: str,
    sections: Mapping[str, Any],
    focus_keywords: Sequence[Any],
    expected_revision: int | None,
    updated_by: str,
) -> dict[str, Any]:
    """新增或更新指定科室写法配置，强制校验跨科室名称与别名唯一性。"""
    key = str(profile_key or "").strip()
    name = str(display_name or key).strip()
    if not key or len(key) > 64:
        raise StyleValidationError(["科室标识不能为空且不能超过 64 字符"])
    if not name or len(name) > 64:
        raise StyleValidationError(["科室名称不能为空且不能超过 64 字符"])
    if key.lower() in {"default", "builtin", "extract"}:
        raise StyleValidationError(["科室标识不能使用保留字（default/builtin/extract）"])

    cleaned = validate_style_payload(
        detail_level=detail_level,
        sections=sections,
        focus_keywords=focus_keywords,
        aliases=aliases,
    )
    new_tokens = _department_identity_tokens(key, name, cleaned["aliases"])
    if not new_tokens:
        raise StyleValidationError(["科室名称归一化后为空，请填写有效名称"])

    with _CATALOG_LOCK:
        catalog = _load_catalog_raw()
        _check_revision(catalog, expected_revision)

        for existing_key, existing_cfg in catalog["departments"].items():
            if existing_key == key:
                continue
            existing_tokens = _department_identity_tokens(
                existing_key,
                str(existing_cfg.get("display_name") or existing_key),
                existing_cfg.get("aliases") or (),
            )
            overlap = new_tokens.intersection(existing_tokens)
            if overlap:
                other_name = str(existing_cfg.get("display_name") or existing_key)
                raise StyleValidationError(
                    [f"科室名称或别名与现有科室「{other_name}」存在规范化冲突，请调整后再保存"]
                )

        now = _now_iso()
        catalog["departments"][key] = {
            "profile_key": key,
            "display_name": name,
            "aliases": cleaned["aliases"],
            "enabled": bool(enabled),
            "detail_level": cleaned["detail_level"],
            "sections": cleaned["sections"],
            "focus_keywords": cleaned["focus_keywords"],
            "updated_at": now,
        }
        catalog["revision"] += 1
        catalog["updated_at"] = now
        _persist_catalog(catalog, updated_by=updated_by, reason=f"upsert_dept:{key}")
        return _public_catalog_view(catalog)


def delete_department_profile(
    *,
    profile_key: str,
    expected_revision: int | None,
    updated_by: str,
) -> dict[str, Any]:
    """删除指定科室配置。"""
    key = str(profile_key or "").strip()
    with _CATALOG_LOCK:
        catalog = _load_catalog_raw()
        _check_revision(catalog, expected_revision)
        if key not in catalog["departments"]:
            raise KeyError(key)
        del catalog["departments"][key]
        catalog["revision"] += 1
        catalog["updated_at"] = _now_iso()
        _persist_catalog(catalog, updated_by=updated_by, reason=f"delete_dept:{key}")
        return _public_catalog_view(catalog)


def _merge_keywords(*lists: Sequence[Any]) -> tuple[str, ...]:
    merged: list[str] = []
    seen: set[str] = set()
    for seq in lists:
        if not isinstance(seq, Sequence) or isinstance(seq, (str, bytes)):
            continue
        for item in seq:
            word = str(item or "").strip()
            if not word:
                continue
            norm = word.lower()
            if norm not in seen:
                seen.add(norm)
                merged.append(word)
    return tuple(merged)


def _safe_sequence(value: Any) -> Sequence[Any]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return value
    return ()


def _resolve_sections(
    dept_sections: Any,
    default_sections: Any,
) -> dict[str, str]:
    dept_map = dept_sections if isinstance(dept_sections, Mapping) else {}
    default_map = default_sections if isinstance(default_sections, Mapping) else {}
    resolved: dict[str, str] = {}
    for key in SECTION_KEYS:
        d_val = str(dept_map.get(key) or "").strip()
        f_val = str(default_map.get(key) or "").strip()
        resolved[key] = d_val or f_val or BUILTIN_DEFAULT_SECTIONS[key]
    return resolved


def resolve_department_style(
    department: str | None,
    *,
    profile_key: str | None = None,
) -> ResolvedDischargeStyle:
    """按显式 profile_key 或病例科室解析生效写法；任何读取异常或数据损坏均安全回退内置默认。"""
    try:
        raw = get_config(STYLE_CONFIG_NAMESPACE, STYLE_CONFIG_KEY)
        if raw is None:
            return _builtin_resolved()
        if not isinstance(raw, Mapping):
            logger.warning("discharge_style_catalog_corrupt")
            return _builtin_resolved()
        catalog = _normalize_loaded_catalog(raw)

        default_cfg = catalog.get("default_profile")
        default_sections = (
            default_cfg.get("sections") if isinstance(default_cfg, Mapping) else None
        )
        default_level = (
            str(default_cfg.get("detail_level") or "standard").strip()
            if isinstance(default_cfg, Mapping)
            else "standard"
        )
        if default_level not in DETAIL_LEVELS:
            default_level = "standard"
        default_keywords = (
            _safe_sequence(default_cfg.get("focus_keywords"))
            if isinstance(default_cfg, Mapping)
            else ()
        )

        requested_key = str(profile_key or "").strip()
        if requested_key == "default":
            if isinstance(default_cfg, Mapping):
                return ResolvedDischargeStyle(
                    source="default",
                    profile_key="default",
                    display_name="全院默认",
                    detail_level=default_level,
                    sections=_resolve_sections(None, default_sections),
                    focus_keywords=_merge_keywords(default_keywords),
                )
            return _builtin_resolved()

        matched: Mapping[str, Any] | None = None
        if requested_key:
            norm_req = normalize_department_name(requested_key)
            for key, cfg in catalog["departments"].items():
                if not cfg.get("enabled", True):
                    continue
                if key == requested_key or (norm_req and normalize_department_name(key) == norm_req):
                    matched = cfg
                    break

        norm_dept = normalize_department_name(department)
        if matched is None and norm_dept:
            # 优先精确匹配 profile_key / display_name，再匹配 aliases
            for key, cfg in catalog["departments"].items():
                if not cfg.get("enabled", True):
                    continue
                direct = {
                    normalize_department_name(key),
                    normalize_department_name(cfg.get("display_name")),
                }
                if norm_dept in direct:
                    matched = cfg
                    break
            if matched is None:
                for cfg in catalog["departments"].values():
                    if not cfg.get("enabled", True):
                        continue
                    alias_tokens = {
                        normalize_department_name(a)
                        for a in _safe_sequence(cfg.get("aliases"))
                    }
                    if norm_dept in alias_tokens:
                        matched = cfg
                        break

        if matched is not None:
            level = str(matched.get("detail_level") or default_level).strip()
            if level not in DETAIL_LEVELS:
                level = default_level
            return ResolvedDischargeStyle(
                source="department",
                profile_key=str(matched.get("profile_key") or ""),
                display_name=str(
                    matched.get("display_name") or matched.get("profile_key") or ""
                ),
                detail_level=level,
                sections=_resolve_sections(matched.get("sections"), default_sections),
                focus_keywords=_merge_keywords(
                    default_keywords, _safe_sequence(matched.get("focus_keywords"))
                ),
            )

        if isinstance(default_cfg, Mapping):
            return ResolvedDischargeStyle(
                source="default",
                profile_key="default",
                display_name="全院默认",
                detail_level=default_level,
                sections=_resolve_sections(None, default_sections),
                focus_keywords=_merge_keywords(default_keywords),
            )

        return _builtin_resolved()
    except Exception:
        logger.warning("discharge_style_resolve_failed", exc_info=False)
        return _builtin_resolved()
