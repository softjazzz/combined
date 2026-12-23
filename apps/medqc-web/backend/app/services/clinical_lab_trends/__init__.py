"""公共检验趋势复用服务：归一化、六维强校验、三层趋势展示与跨模块一致性对照。"""
from __future__ import annotations

from .calculator import (
    build_lab_trends,
    compare_trends_for_modules,
    preserves_negated_trend_semantics,
)
from .formatter import format_trend_insertion
from .normalizer import (
    NormalizedLabItem,
    normalize_lab_item,
    normalize_specimen,
    normalize_unit,
    strip_lab_item_noise,
)

__all__ = [
    "NormalizedLabItem",
    "build_lab_trends",
    "compare_trends_for_modules",
    "format_trend_insertion",
    "normalize_lab_item",
    "normalize_specimen",
    "normalize_unit",
    "preserves_negated_trend_semantics",
    "strip_lab_item_noise",
]
