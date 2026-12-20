"""篇幅统计与句块遍历（MDT-SIMPLIFY-03）。兼容新六部分结构与历史九章节材料。"""

from __future__ import annotations

import re

_LIMITS = {
    "title": (60, 45),
    "summary": (160, 110),
    "course": (140, 95),
    "key_findings": (100, 70),
    "diagnoses": (80, 60),
    "treatment": (100, 70),
    "prior_consults": (120, 85),
    "conflict": (120, 85),
    "evidence": (90, 65),
    "dept_focus": (260, 180),
    "data_alerts": (140, 95),
    "rule_hints": (150, 100),
    "extra_hints": (130, 90),
}
COUNTS = {"summary": 4, "key_findings": 8, "treatment": 4, "prior_consults": 6, "extra_hints": 4}
BASIS_TARGET = 5
_QUANTITY = re.compile(
    r"[<>≤≥+-]?\d+(?:\.\d+)?(?:\s*(?:[a-zA-Zμµ%％]+(?:/[a-zA-Z]+)?|毫克|毫升|克|天|日|次|片|小时))?"
)


def limits(length: str) -> dict:
    return {key: pair[int(length == "brief")] for key, pair in _LIMITS.items()}


def blocks(draft: dict):
    """统一遍历所有可编辑正文的句块，兼容新版六部分结构与历史九章节结构。"""
    if not isinstance(draft, dict):
        return
    for section in _LIMITS:
        if section == "title":
            if isinstance(draft.get("title"), dict):
                yield section, draft["title"]
        elif section in {"conflict", "evidence"}:
            for issue in draft.get("issues") or []:
                if not isinstance(issue, dict):
                    continue
                if section == "conflict":
                    if isinstance(issue.get("conflict"), dict):
                        yield section, issue["conflict"]
                else:
                    for item in issue.get("evidence") or []:
                        if isinstance(item, dict):
                            yield section, item
        elif section == "dept_focus":
            for focus in draft.get("dept_focus") or []:
                if not isinstance(focus, dict):
                    continue
                for item in focus.get("items") or []:
                    if isinstance(item, dict):
                        yield section, item
        else:
            for item in draft.get(section) or []:
                if isinstance(item, dict):
                    yield section, item
    opinion = draft.get("mdt_opinion")
    if isinstance(opinion, dict):
        yield "mdt_opinion", opinion


def block_stats(content: dict) -> dict:
    """仅统计基础句块与医生编辑数，不再输出红黄灯待确认与异常未阅阻断计数。"""
    items = [block for section, block in blocks(content) if section != "mdt_opinion"]
    return {
        "total_blocks": len(items),
        "pending_count": 0,
        "unread_alerts": 0,
        "edited_count": sum(bool(block.get("edited_by_doctor")) for block in items),
        "inferred_count": sum(bool(block.get("inferred")) for block in items),
    }


def overlong(draft: dict, length: str) -> dict[str, int]:
    """保留兼容工具函数，主生成链已取消额外 compress 模型调用。"""
    targets = limits(length)
    result = {}
    for name, block in blocks(draft):
        if name in {"dept_focus", "mdt_opinion"}:
            continue
        if name in targets and 5 * len(block.get("text") or "") > 6 * targets[name]:
            result[block["block_id"]] = targets[name]
    return result


def preserves_quantities(before: str, after: str) -> bool:
    from collections import Counter

    return Counter(_QUANTITY.findall(before)) == Counter(_QUANTITY.findall(after))
