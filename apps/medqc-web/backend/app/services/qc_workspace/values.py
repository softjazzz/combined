"""工作区历史记录和保存信封共用的值转换。"""
import json
import re
from typing import Any


def _safe_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _safe_json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _safe_json_loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    text = str(value).strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except Exception:
        return default


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def truncate_text(value: Any, limit: int = 360) -> str:
    text_value = re.sub(r"\s+", " ", _safe_text(value)).strip()
    if len(text_value) <= limit:
        return text_value
    return text_value[:limit].rstrip() + "..."
