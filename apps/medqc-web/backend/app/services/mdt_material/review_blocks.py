"""医生逐句复核。调用方负责授权、校验版本和快照、记录操作人及审计事件。"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from typing import TYPE_CHECKING

from fastapi import HTTPException

from .draft import attach_sources, clean
from .length import BASIS_TARGET, blocks
from .validation import _references, _suspect, _verify

if TYPE_CHECKING:
    from .context import CaseContext

_CONFIRMABLE = {"citation_unverified", "number_unverified", "wording_unverified"}
_EXTRA_BASIS_NOTE = "讨论依据超过目标条数，保留原文，请医生核对。"


def _review_context(content, evidence, inputs, ctx, target=None):
    # 已阅只表示医生看过异常，不改变本版疑错提名或证据资格。
    errors = {a["alert"] for a in content["data_alerts"] if a["is_error"]}
    disputed = [a for a in evidence.get("anomalies", []) if a["alert_id"] in errors]
    if {a["alert_id"] for a in disputed} != errors:
        raise HTTPException(409, "材料的异常依据不完整，请重新生成")
    # 浏览时只需判断待核对句的疑错来源，编辑时也只定位目标句的引文。
    if target is None:
        if not disputed:
            return {}, []
        needed = {k for _, b in blocks(content) if b["verification_issues"] for k in b["fact_ids"]}
    else:
        needed = set(target["fact_ids"])
    facts = [f for f in evidence["facts"] if f["fact_id"] in needed]
    refs = _references(ctx.snapshot, ctx.sources, facts, inputs["discussion_points"])
    return refs, disputed


def _excluded(block, refs, disputed):
    return {
        key
        for key in block["fact_ids"]
        if refs.get(key)
        and any(a["alert_id"] != block.get("alert") and _suspect(refs[key], a) for a in disputed)
    }


def _deletable_group(content, section, block):
    # 按当前结构判断，不能根据编号推测剩余条数。删除后不重排稳定标识。
    if section == "evidence":
        group = next(issue["evidence"] for issue in content["issues"] if block in issue["evidence"])
        return group if len(group) > 1 else None
    if section in {"summary", "course"}:
        return content[section] if len(content[section]) > 1 else None
    if section in {"key_findings", "treatment", "prior_consults", "extra_hints"}:
        return content[section]
    return None


def _confirmable(block, excluded):
    pending = block["verification_issues"]
    if excluded or "directive_unverified" in pending:
        return []
    return [issue for issue in pending if issue in _CONFIRMABLE]


def block_actions(content: dict, evidence: dict, inputs: dict, ctx: CaseContext) -> dict:
    """返回内容本身允许的操作，角色和版本状态仍由审核服务限制。"""
    refs, disputed = _review_context(content, evidence, inputs, ctx)
    return {
        block["block_id"]: {
            "can_delete": _deletable_group(content, section, block) is not None,
            "confirmable_issues": _confirmable(block, _excluded(block, refs, disputed)),
        }
        for section, block in blocks(content)
    }


def _edit(content, section, block, text, refs, disputed, excluded):
    text = clean(text)
    if not text:
        raise HTTPException(422, "请输入有效的句子")
    block["text"] = text
    # 只复验目标块。二期整稿校验会重置其他句的医生确认，并误将题面当成新句子。
    _verify(block, refs, disputed, block.get("alert"))
    if excluded:
        # 改写后仅在其余引用能独立核实新句时解除疑错关联，不允许先移除再人工确认。
        candidate = {**block, "fact_ids": [k for k in block["fact_ids"] if k not in excluded]}
        _verify(candidate, refs, disputed, block.get("alert"))
        if candidate["fact_ids"] and not candidate["verification_issues"]:
            block.update(candidate)
            attach_sources(content, {k: content.get(k, []) for k in ("labs", "exams", "orders")})
    if section == "evidence" and any(
        block in issue["evidence"][BASIS_TARGET:] for issue in content["issues"]
    ):
        # 与二期篇幅兜底一致，改写同一句不能跳过超额依据核查。
        if "wording_unverified" not in block["verification_issues"]:
            block["verification_issues"].append("wording_unverified")
        block["verification_notes"].append(_EXTRA_BASIS_NOTE)
    if section == "data_alerts" and block["is_error"]:
        for key in ("acknowledged", "acknowledged_at", "acknowledged_by"):
            block.pop(key, None)
    pending = block["verification_issues"]
    block["verification_status"] = pending[0] if pending else "edited_by_doctor"


def _confirm(block, issue, refs, disputed, excluded):
    if issue not in _confirmable(block, excluded):
        raise HTTPException(422, "此问题无法直接确认，请核对后改写或删除")
    # 二期旧稿只保存扁平原因；按同版证据重新分组，不依据提示文案猜测类别。
    grouped = {}
    _verify(block.copy(), refs, disputed, block.get("alert"), notes_by_issue=grouped)
    if "directive_unverified" in grouped:
        raise HTTPException(422, "指令性治疗表述须改写或删除")
    pending = block["verification_issues"]
    pending.remove(issue)
    block["verification_status"] = pending[0] if pending else "confirmed_by_doctor"
    removed = set(grouped.get(issue, []))
    if issue == "wording_unverified":
        removed.add(_EXTRA_BASIS_NOTE)
    block["verification_notes"] = [n for n in block["verification_notes"] if pending and n not in removed]


def apply_block(
    content: dict,
    evidence: dict,
    inputs: dict,
    ctx: CaseContext,
    *,
    block_id: str,
    action: str,
    text: str | None = None,
    issue: str | None = None,
) -> dict:
    result = deepcopy(content)
    matches = [(name, item) for name, item in blocks(result) if item["block_id"] == block_id]
    if len(matches) != 1:
        raise HTTPException(404, "未找到对应句子")
    section, block = matches[0]
    if action == "delete" and text is None and issue is None:
        group = _deletable_group(result, section, block)
        if group is None:
            raise HTTPException(422, "此项必须保留，请修改内容")
        group.remove(block)
        return result

    refs, disputed = _review_context(result, evidence, inputs, ctx, block)
    excluded = _excluded(block, refs, disputed)
    if action == "edit" and issue is None:
        _edit(result, section, block, text, refs, disputed, excluded)
    elif action == "confirm" and text is None:
        _confirm(block, issue, refs, disputed, excluded)
    else:
        raise HTTPException(422, "无效的句子操作")
    return result


def acknowledge(content: dict, alert_id: str) -> dict:
    result = deepcopy(content)
    matches = [a for a in result["data_alerts"] if a["alert"] == alert_id]
    if len(matches) != 1:
        raise HTTPException(404, "未找到对应异常")
    alert = matches[0]
    if alert["is_error"] is not True:
        raise HTTPException(422, "只能对疑错异常标记已阅")
    if alert.get("acknowledged") is True:
        raise HTTPException(409, "该异常已标记为已阅")
    alert["acknowledged"] = True
    return result


def recount(content: dict, stats: dict) -> dict:
    """与生成阶段使用同一句块范围，文书、清单、缓存等生成统计保持原值。"""
    items = [block for _, block in blocks(content)]
    pending = [block["verification_issues"] for block in items if block["verification_issues"]]
    return {
        **stats,
        "total_blocks": len(items),
        "pending_count": len(pending),
        "pending_by_status": dict(Counter(issue for issues in pending for issue in issues)),
        "inferred_count": sum(block["inferred"] for block in items),
        "unread_alerts": sum(
            a["is_error"] and a.get("acknowledged") is not True for a in content["data_alerts"]
        ),
        "alerts_answered": len(content["data_alerts"]),
        "rules_answered": len(content["rule_hints"]),
    }
