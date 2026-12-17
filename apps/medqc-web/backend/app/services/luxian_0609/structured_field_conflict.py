"""七个结构化文书字段与正文栏目之间的冲突检测与防静默拼接保护。

只依赖 ``cache_document_source_adapter.explicit_sections`` 做只读栏目解析，
不修改冻结适配层，也不触碰 12-01-01/12-01-02 复制检查规则。
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence
import unicodedata

from .cache_document_source_adapter import explicit_sections


_WHITESPACE_PATTERN = re.compile(r"\s+")
_CONFLICT_COMPARE_STRIP_PATTERN = re.compile(
    r"[\s\.,;:!?，。；：！？、\(\)（）\[\]【】\"'“”‘’\-—_/\\]+"
)
_TRULY_BLANK_VALUES = frozenset({"", "-", "--", "—", "/", "\\", "空", "空白", "未填", "待填"})

STRUCTURED_DOCUMENT_SECTION_MAP: Mapping[str, Mapping[str, tuple[str, ...]]] = {
    "admission_record": {
        "chief_complaint": ("主诉",),
        "history_of_present_illness": ("现病史",),
        "past_history": ("既往史",),
    },
    "first_course_record": {
        "case_characteristic": ("病例特点",),
        "differential_diagnosis": ("鉴别诊断",),
        "treatment_plan": ("诊疗计划", "治疗计划"),
    },
    "discharge_record": {
        "discharge_order": ("出院医嘱", "出院带药", "出院用药"),
    },
}


def _clean_text(value: Any) -> str:
    return _WHITESPACE_PATTERN.sub(" ", str(value or "")).strip()


def _normalize_for_conflict(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", _clean_text(value)).casefold()
    if normalized in _TRULY_BLANK_VALUES:
        return ""
    return _CONFLICT_COMPARE_STRIP_PATTERN.sub("", normalized)


def _raw_body(row: Mapping[str, Any]) -> str:
    for key in ("record_content", "content", "assembled_text", "raw_text"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


_NEGATION_POLARITY_PATTERN = re.compile(r"否认|无需|暂不|不予|未行|不手术|无带药|未带药|无特殊")


def _longest_common_cjk_run(left: str, right: str) -> int:
    """计算两段临床短语的最长公共连续汉字长度，用于区分“精简摘要 vs 完整叙述”与“实质矛盾”。"""
    left_cjk = "".join(ch for ch in left if "\u4e00" <= ch <= "\u9fff")
    right_cjk = "".join(ch for ch in right if "\u4e00" <= ch <= "\u9fff")
    if not left_cjk or not right_cjk:
        return 0
    best = 0
    prev = [0] * (len(right_cjk) + 1)
    for ch_l in left_cjk:
        curr = [0] * (len(right_cjk) + 1)
        for idx, ch_r in enumerate(right_cjk, 1):
            if ch_l == ch_r:
                val = prev[idx - 1] + 1
                curr[idx] = val
                if val > best:
                    best = val
        prev = curr
    return best


def _values_compatible(left: str, right: str) -> bool:
    norm_left = _normalize_for_conflict(left)
    norm_right = _normalize_for_conflict(right)
    if not norm_left or not norm_right:
        return True
    if norm_left == norm_right or norm_left in norm_right or norm_right in norm_left:
        return True
    # 存在肯定/否定极性反转（如“否认糖尿病”vs“糖尿病史15年”、“无需带药”vs“带药明细”、“暂不手术”vs“拟行手术”）
    # 时视为实质冲突，不因共享病名或“手术”字样判为兼容。
    left_neg = bool(_NEGATION_POLARITY_PATTERN.search(norm_left))
    right_neg = bool(_NEGATION_POLARITY_PATTERN.search(norm_right))
    if left_neg != right_neg:
        return False
    return _longest_common_cjk_run(norm_left, norm_right) >= 4


def extract_narrative_section_texts(
    row: Mapping[str, Any],
    *,
    section_labels: Sequence[str],
) -> tuple[str, ...]:
    """从文书正文提取指定栏目（使用统一 explicit_sections 解析器）的非空正文。"""
    body = _raw_body(row)
    if not body:
        return ()
    label_set = frozenset(section_labels)
    return tuple(
        cleaned
        for label, text in explicit_sections(body)
        if label in label_set
        and (cleaned := _clean_text(text))
        and _normalize_for_conflict(cleaned)
    )


def structured_narrative_conflict(
    row: Mapping[str, Any],
    *,
    field_name: str,
    section_labels: Sequence[str],
    field_aliases: Sequence[str] = (),
    skip_if_source_field: str = "",
    skip_if_source_prefix: str = "record_content:",
) -> bool:
    """判断结构化列与正文显式同名栏目是否存在实质冲突。

    - 仅当结构化列与正文显式栏目均非空，且归一化后互不包含时返回 True；
    - 由 ``enrich_discharge_document`` 从正文回填的字段（携带 ``record_content:`` 来源标记）
      不视为双源冲突；
    - 正文缺少对应显式栏目、或两者一致/包含关系时返回 False。
    """
    if skip_if_source_field:
        source_tag = _clean_text(row.get(skip_if_source_field))
        if source_tag.startswith(skip_if_source_prefix):
            return False

    structured = ""
    for key in (field_name, *field_aliases):
        candidate = _clean_text(row.get(key))
        if _normalize_for_conflict(candidate):
            structured = candidate
            break
    if not structured:
        return False

    narrative_sections = extract_narrative_section_texts(
        row,
        section_labels=section_labels,
    )
    if not narrative_sections:
        return False

    if any(_values_compatible(structured, section) for section in narrative_sections):
        return False
    if len(narrative_sections) > 1 and _values_compatible(
        structured, "".join(narrative_sections)
    ):
        return False
    return True


def detect_document_structured_conflicts(
    source_key: str,
    row: Mapping[str, Any],
) -> tuple[str, ...]:
    """返回指定文书行中与正文显式栏目实质冲突的结构化字段名元组。"""
    field_map = STRUCTURED_DOCUMENT_SECTION_MAP.get(source_key)
    if not field_map:
        return ()
    conflicts: list[str] = []
    for field_name, labels in field_map.items():
        if structured_narrative_conflict(
            row,
            field_name=field_name,
            section_labels=labels,
            skip_if_source_field=(
                "discharge_order_source" if field_name == "discharge_order" else ""
            ),
        ):
            conflicts.append(field_name)
    return tuple(conflicts)
