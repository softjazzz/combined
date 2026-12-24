"""LX0609-06-01-02 检查主记录与检查医嘱的显式业务键关联。"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


_SCOPE_COORDINATE_FIELDS = ("institute_id", "patient_id", "visit_id")


def split_composite_ids(value: Any, *, separator: str) -> tuple[str, ...]:
    """拆分复合业务编号，去空白、丢弃空项并按出现顺序去重。"""
    cleaned = _clean(value)
    if not cleaned:
        return ()
    return tuple(
        dict.fromkeys(
            token for part in cleaned.split(separator) if (token := _clean(part))
        )
    )


def normalize_composite_exam_id(value: Any) -> str:
    """规范化以 ``^`` 分隔的复合检查号；单值检查号仅作空白清理。"""
    parts = split_composite_ids(value, separator="^")
    return "^".join(parts)


def scope_coordinates_conflict(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
) -> bool:
    """若两行都声明了同一就诊坐标列（院区/患者/就诊号）且值不等，则拒绝跨病例关联。"""
    for field in _SCOPE_COORDINATE_FIELDS:
        left_val = _clean(left.get(field))
        right_val = _clean(right.get(field))
        if left_val and right_val and left_val != right_val:
            return True
    return False


def resolve_exam_master_order_ids(
    exam_row: Mapping[str, Any],
    *,
    known_order_ids: Sequence[str],
    expected_scope: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """返回检查主记录或报告显式声明的同次就诊医嘱号。

    常规记录使用单值 ``order_id``；东华复合医嘱号以 ``+`` 分隔（自动去空白、
    去空项、去重），复合检查号以 ``^`` 分隔。

    1. 若调用方提供 ``expected_scope``（含 ``institute_id``/``patient_id``/``visit_id``）
       且记录行自带对应列，任意一列不匹配立即拒绝，杜绝跨病例/跨就诊误关联。
    2. 东华合并检查若在 ``exam_id`` 中以 ``^`` 枚举各分项医嘱号、而 ``order_id`` 仅重复
       其中一个分项（如 ``O1+O1``），要求 ``order_id`` 的全部组件都属于当前就诊医嘱集合
       且属于 ``exam_id``；``exam_id`` 中额外夹带的同次住院附加计费项（如“薄层扫描(加收)”）
       仅在与已关联医嘱同属一个住院号前缀（``住院号||序号``）时忽略，前缀冲突或无法判断时
       保持失败关闭。
    3. 若 PACS 复合检查号（如 ``EX1^EX2``）与 HIS 复合医嘱号（如 ``ORD1+ORD2``）属于不同
       命名空间，要求 ``order_id`` 拆分后的全部非空去重组件均属于当前就诊医嘱集合、共享一致
       住院号前缀（若有），且 ``exam_id`` 不含与其他住院号冲突的 ``||`` 前缀。
    """

    if expected_scope is not None and scope_coordinates_conflict(exam_row, expected_scope):
        return ()

    known = {_clean(item) for item in known_order_ids if _clean(item)}
    raw_exam_id = _clean(exam_row.get("exam_id"))
    raw_order_id = _clean(exam_row.get("order_id"))
    if not raw_order_id or not known:
        return ()

    exam_parts = split_composite_ids(raw_exam_id, separator="^") if raw_exam_id else ()
    order_parts = split_composite_ids(raw_order_id, separator="+")
    if not order_parts:
        return ()

    # 若 order_id 拆分后存在任何不属于当前就诊目标检查医嘱集合的项，立即失败关闭。
    if any(item not in known for item in order_parts):
        return ()

    # 带住院号前缀（住院号||序号）的复合医嘱号不得跨住院号混拼。
    order_prefixes = {_visit_prefix(item) for item in order_parts if _visit_prefix(item)}
    if len(order_prefixes) > 1:
        return ()
    visit_prefix = next(iter(order_prefixes)) if len(order_prefixes) == 1 else ""

    if not exam_parts:
        # 缺 exam_id 的正式报告若自带合法同次就诊单值/复合 order_id，仍允许显式关联。
        return order_parts if "+" in raw_order_id else (order_parts[0],)

    if len(exam_parts) > 1:
        # 保留原有复合 exam_id 的精确重复项校验：仅当原始按 ^ 拆分不含重复组件或无空段，
        # 且 order_parts 与 exam_parts 处于同一 HIS 医嘱号命名空间时，按 exam_parts 展开。
        raw_exam_tokens = tuple(_clean(item) for item in raw_exam_id.split("^"))
        overlaps_exam_parts = any(item in exam_parts for item in order_parts)
        if overlaps_exam_parts:
            if any(not item for item in raw_exam_tokens) or len(raw_exam_tokens) != len(set(raw_exam_tokens)):
                return ()
            if any(item not in exam_parts for item in order_parts):
                return ()
            if any(
                item not in known and (not visit_prefix or _visit_prefix(item) != visit_prefix)
                for item in exam_parts
            ):
                return ()
            return tuple(item for item in exam_parts if item in known)

        # PACS 复合检查号与 HIS 复合医嘱号命名空间独立：仍禁止 exam_id 携带异次住院前缀。
        exam_prefixes = {_visit_prefix(item) for item in exam_parts if _visit_prefix(item)}
        if visit_prefix and any(prefix != visit_prefix for prefix in exam_prefixes):
            return ()
        if len(exam_prefixes) > 1:
            return ()
        return order_parts

    # 单值 exam_id：同时支持单值 order_id 与 "+" 复合 order_id。
    if "+" in raw_order_id:
        return order_parts
    return (order_parts[0],) if order_parts[0] in known else ()


def _visit_prefix(order_id: str) -> str:
    """``住院号||序号`` 形式医嘱号的住院号部分；不符合该形式时返回空串。"""
    prefix, separator, sequence = order_id.rpartition("||")
    return prefix if separator and prefix and sequence else ""


def sample_exam_groups(
    masters: Sequence[Mapping[str, Any]], known_order_ids: Sequence[str],
) -> dict[tuple[str, str], tuple[str, ...]]:
    """副本把组合号作为一个实体脱敏。只在冻结映射内分解，返回值只含副本键。"""
    from .. import case_material_snapshot as material
    from ..material_review import submitted_sample_has_sources

    if not masters or not known_order_ids or not submitted_sample_has_sources(
        "exam_master", "exam_item_report", "inpat_nondrug_order",
    ):
        return {}
    mapping = material.current()["validation_material"].get("identity_map")
    entities = mapping.get("entities") if isinstance(mapping, dict) else None
    if not isinstance(entities, dict) or not entities:
        return {}
    inverse = {v: k for k, v in entities.items() if isinstance(k, str) and isinstance(v, str) and v}
    if len(inverse) != len(entities):
        return {}
    known = set(known_order_ids)
    fees = None
    groups = {}
    for row in masters:
        key = _clean(row.get("exam_id")), _clean(row.get("order_id"))
        exam, order = (inverse.get(value, "") for value in key)
        if "^" not in exam:
            continue
        parts = exam.split("^")
        # 仅处理院方明确列举的同一次住院分项，绝不以时间接近或项目名推断。
        if not _visit_prefix(parts[0]) or any(_visit_prefix(x) != _visit_prefix(parts[0]) for x in parts):
            continue
        if len(order.split("+")) != len(parts):
            continue
        resolved = resolve_exam_master_order_ids(
            {"exam_id": exam, "order_id": order}, known_order_ids=parts,
        )
        masked = tuple(entities.get(part) for part in resolved)
        if len(masked) != len(parts) or not any(item in known for item in masked):
            continue
        if not all(item in known for item in masked):
            # 旧副本的检查专用投影不含计费项。仅排除同住院中可唯一确认的薄层扫描加收行。
            if fees is None:
                from ..material_review import sample_named_orders
                names: dict[str, list[str]] = {}
                for order_row in sample_named_orders():
                    names.setdefault(_clean(order_row.get("order_id")), []).append(_clean(order_row.get("order_name")))
                fees = {oid for oid, labels in names.items() if len(labels) == 1
                        and re.fullmatch(r"薄层扫描[（(]加收[)）]", labels[0])}
            if any(item not in known and item not in fees for item in masked):
                continue
            if any(entities.get(part) not in known for part in order.split("+")):
                continue
        groups[key] = tuple(item for item in masked if item in known)
    return groups
