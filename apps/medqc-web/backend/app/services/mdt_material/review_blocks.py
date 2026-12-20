"""医生正文编辑与 MDT 讨论意见保存（MDT-SIMPLIFY-03）。

已取消逐句确认、逐节确认与编辑后语义正则重验：
- 医生可直接编辑或删除可删句块，保存后不再触发红黄灯或正则校验。
- 支持自由编辑第六部分「MDT 讨论意见」（block_id = b-opinion-1，允许留空清除）。
- 历史未签署草稿可继续编辑与整篇签署，绝不向旧句块静默写入 approved。
"""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

from fastapi import HTTPException

from .draft import clean
from .length import block_stats, blocks

if TYPE_CHECKING:
    from .context import CaseContext

MDT_OPINION_BLOCK_ID = "b-opinion-1"


def _deletable_group(content: dict, section: str, block: dict):
    if section == "evidence":
        group = next(
            (issue["evidence"] for issue in content.get("issues") or [] if block in (issue.get("evidence") or [])),
            None,
        )
        return group if group and len(group) > 1 else None
    if section in {"summary", "course"}:
        group = content.get(section)
        return group if isinstance(group, list) and len(group) > 1 else None
    if section in {"key_findings", "treatment", "prior_consults", "extra_hints"}:
        group = content.get(section)
        return group if isinstance(group, list) else None
    return None


def block_actions(content: dict, evidence: dict | None = None, inputs: dict | None = None, ctx: CaseContext | None = None) -> dict:
    """仅返回结构上是否可删除，不再计算逐句 confirmable_issues。"""
    del evidence, inputs, ctx
    return {
        block["block_id"]: {
            "can_delete": _deletable_group(content, section, block) is not None,
            "confirmable_issues": [],
        }
        for section, block in blocks(content)
        if isinstance(block, dict) and block.get("block_id")
    }


def apply_block(
    content: dict,
    evidence: dict | None = None,
    inputs: dict | None = None,
    ctx: CaseContext | None = None,
    *,
    block_id: str,
    action: str,
    text: str | None = None,
    issue: str | None = None,
    actor_id: str = "",
    revision: int | None = None,
) -> dict:
    del evidence, inputs, ctx, actor_id, revision
    if action == "confirm":
        raise HTTPException(410, "逐句审核已取消，请直接编辑正文并整篇签署")
    result = deepcopy(content)

    # 第六部分「MDT 讨论意见」支持医生在任意草稿（含历史草稿）上直接新建、编辑或清空。
    if block_id == MDT_OPINION_BLOCK_ID:
        if action != "edit" or issue is not None or text is None:
            raise HTTPException(422, "MDT 讨论意见仅支持编辑保存")
        cleaned = clean(text)
        result["mdt_opinion"] = {
            "block_id": MDT_OPINION_BLOCK_ID,
            "text": cleaned,
            "inferred": False,
            "fact_ids": [],
            "provenance": "doctor",
            "edited_by_doctor": bool(cleaned),
            "verification_status": "",
            "verification_issues": [],
            "verification_notes": [],
        }
        return result

    matches = [(name, item) for name, item in blocks(result) if item.get("block_id") == block_id]
    if len(matches) != 1:
        raise HTTPException(404, "未找到对应句子")
    section, block = matches[0]
    if action == "delete" and text is None and issue is None:
        group = _deletable_group(result, section, block)
        if group is None:
            raise HTTPException(422, "此项必须保留，请修改内容")
        group.remove(block)
        return result
    if action == "edit" and issue is None and text is not None:
        cleaned = clean(text)
        if not cleaned:
            raise HTTPException(422, "请输入有效的句子")
        block["text"] = cleaned
        block["provenance"] = "doctor"
        block["edited_by_doctor"] = True
        # 医生修改后不再运行语义正则校验，也不伪造旧审核通过字段。
        block["verification_status"] = ""
        block["verification_issues"] = []
        block["verification_notes"] = []
        block.pop("review_status", None)
        return result
    raise HTTPException(422, "无效的句子操作")


def acknowledge(content: dict, alert_id: str) -> dict:
    """保留兼容入口，标记已阅不再构成签署前置条件。"""
    result = deepcopy(content)
    matches = [a for a in result.get("data_alerts") or [] if a.get("alert") == alert_id]
    if len(matches) != 1:
        raise HTTPException(404, "未找到对应异常")
    alert = matches[0]
    if alert.get("is_error") is not True:
        raise HTTPException(422, "只能对疑错异常标记已阅")
    if alert.get("acknowledged") is True:
        raise HTTPException(409, "该异常已标记为已阅")
    alert["acknowledged"] = True
    return result


def recount(content: dict, stats: dict, *, revision: int | None = None) -> dict:
    """更新基础统计，不保留已取消的红黄灯待确认阻断计数与影子审校状态。"""
    del revision
    base = {
        k: v
        for k, v in (stats or {}).items()
        if k not in {"critic_shadow", "pending_by_status", "review_status_counts", "ai_summary_reviewed"}
    }
    return {**base, **block_stats(content)}
