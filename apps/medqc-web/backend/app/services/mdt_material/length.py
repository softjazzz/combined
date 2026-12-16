"""篇幅限制只处理可编辑的文字。诊断、经过、讨论依据和全部提名不得按数量裁尾。"""

from __future__ import annotations

import re
from collections import Counter

# 标准 / 精简长度是提示目标。科室目标是全科合计，每个清单项可用字数按实际条数分配。
_LIMITS = {
    "title": (40, 32),
    "summary": (70, 45),
    "course": (80, 55),
    "key_findings": (60, 40),
    "diagnoses": (65, 45),
    "treatment": (70, 45),
    "prior_consults": (90, 56),
    "conflict": (80, 50),
    "evidence": (60, 40),
    "dept_focus": (220, 150),
    "data_alerts": (130, 85),
    "rule_hints": (140, 90),
    "extra_hints": (110, 70),
}
COUNTS = {"summary": 4, "key_findings": 8, "treatment": 4, "prior_consults": 6, "extra_hints": 3}
BASIS_TARGET = 5
_QUANTITY = re.compile(
    r"[<>≤≥+-]?\d+(?:\.\d+)?(?:\s*(?:[a-zA-Zμµ%％]+(?:/[a-zA-Z]+)?|毫克|毫升|克|天|日|次|片|小时))?"
)


def limits(length: str) -> dict:
    return {key: pair[int(length == "brief")] for key, pair in _LIMITS.items()}


def blocks(draft: dict):
    """统一遍历所有需核对的成稿句块，避免将医生输入及程序直出表重复计入。"""
    for section in _LIMITS:
        if section == "title":
            yield section, draft[section]
        elif section in {"conflict", "evidence"}:
            for issue in draft["issues"]:
                for item in [issue["conflict"]] if section == "conflict" else issue["evidence"]:
                    yield section, item
        elif section == "dept_focus":
            for focus in draft[section]:
                for item in focus["items"]:
                    yield section, item
        else:
            for item in draft[section]:
                yield section, item


def block_stats(content: dict) -> dict:
    """生成和医生审核均按句块计数，保留原始来源与审阅状态分布，防止微调覆盖 AI 归纳审阅分母。"""
    items = [block for _, block in blocks(content)]
    pending = [block["verification_issues"] for block in items if block["verification_issues"]]
    ai_origin_blocks = [b for b in items if b.get("origin_provenance") == "ai_summary"]
    return {
        "total_blocks": len(items),
        "pending_count": len(pending),
        "pending_by_status": dict(Counter(issue for issues in pending for issue in issues)),
        "inferred_count": sum(bool(block.get("inferred")) for block in items),
        "unread_alerts": sum(
            a["is_error"] and a.get("acknowledged") is not True for a in content["data_alerts"]
        ),
        "alerts_answered": len(content["data_alerts"]),
        "rules_answered": len(content["rule_hints"]),
        "provenance_counts": dict(Counter(b.get("provenance") for b in items if b.get("provenance"))),
        "origin_provenance_counts": dict(
            Counter(b.get("origin_provenance") for b in items if b.get("origin_provenance"))
        ),
        "review_status_counts": dict(Counter(b.get("review_status") for b in items if b.get("review_status"))),
        "ai_summary_total": len(ai_origin_blocks),
        "ai_summary_reviewed": sum(b.get("review_status") == "approved" for b in ai_origin_blocks),
    }


def overlong(draft: dict, length: str) -> dict[str, int]:
    targets = limits(length)
    result = {}
    for name, block in blocks(draft):
        if name != "dept_focus" and 5 * len(block["text"]) > 6 * targets[name]:
            result[block["block_id"]] = targets[name]
    for dept in draft["dept_focus"]:
        items = dept["items"]
        if 5 * sum(len(item["text"]) for item in items) > 6 * targets["dept_focus"]:
            limit = max(1, targets["dept_focus"] // len(items))
            result.update({item["block_id"]: limit for item in items if len(item["text"]) > limit})
    return result


def preserves_quantities(before: str, after: str) -> bool:
    return Counter(_QUANTITY.findall(before)) == Counter(_QUANTITY.findall(after))
