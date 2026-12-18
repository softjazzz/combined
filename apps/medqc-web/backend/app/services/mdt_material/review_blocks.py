"""医生逐句复核。调用方负责授权、校验版本和快照、记录操作人及审计事件。"""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

from fastapi import HTTPException

from ..case_material_snapshot import fingerprint
from .draft import attach_sources, clean
from .length import BASIS_TARGET, block_stats, blocks
from .validation import (
    _suspect,
    _verify,
    has_hard_conflicts,
    requires_individual_review,
    resolve_references,
    unverified_state,
)

if TYPE_CHECKING:
    from .context import CaseContext

_CONFIRMABLE = {"citation_unverified", "number_unverified", "wording_unverified"}
_EXTRA_BASIS_NOTE = "讨论依据超过目标条数，保留原文，请医生核对。"
_SECTION_MAP = {
    "1": ("title", "summary"),
    "2": ("course",),
    "3": ("key_findings",),
    "3a": ("data_alerts",),
    "4": ("diagnoses",),
    "5": ("treatment",),
    "6": ("prior_consults",),
    "7": ("conflict", "evidence", "extra_hints"),
    "7a": ("rule_hints",),
    "8": ("dept_focus",),
}


def _confirm_scopes(content: dict) -> list[tuple[str, list[tuple[str, dict]]]]:
    """按可见分组列出全部按节/按题/按科确认范围（R7），防止多题或多科室混为一谈。"""
    scopes: list[tuple[str, list[tuple[str, dict]]]] = []
    for sec_id in ("1", "2", "3", "3a", "4", "5", "6"):
        names = _SECTION_MAP[sec_id]
        scopes.append((sec_id, [(sec, block) for sec, block in blocks(content) if sec in names]))
    for issue in content.get("issues") or []:
        idx = issue.get("point_index")
        if idx is None:
            continue
        items: list[tuple[str, dict]] = []
        if isinstance(issue.get("conflict"), dict):
            items.append(("conflict", issue["conflict"]))
        for ev in issue.get("evidence") or []:
            if isinstance(ev, dict):
                items.append(("evidence", ev))
        scopes.append((f"7:issue:{idx}", items))
    if content.get("extra_hints"):
        scopes.append(("7:extra", [("extra_hints", b) for b in content["extra_hints"] if isinstance(b, dict)]))
    scopes.append(("7a", [(sec, block) for sec, block in blocks(content) if sec == "rule_hints"]))
    for group in content.get("dept_focus") or []:
        dept = str(group.get("dept") or "").strip()
        if not dept:
            continue
        scopes.append(
            (f"8:dept:{dept}", [("dept_focus", b) for b in group.get("items") or [] if isinstance(b, dict)])
        )
    return scopes


def _section_blocks(content: dict, section_id: str) -> list[tuple[str, dict]]:
    if section_id in ("1", "2", "3", "3a", "4", "5", "6", "7a"):
        names = _SECTION_MAP[section_id]
        return [(sec, block) for sec, block in blocks(content) if sec in names]
    if section_id.startswith("7:issue:"):
        raw_idx = section_id.removeprefix("7:issue:")
        if not raw_idx.isdigit():
            raise HTTPException(422, "无效的讨论题编号")
        target_idx = int(raw_idx)
        for issue in content.get("issues") or []:
            if issue.get("point_index") == target_idx:
                items = [("conflict", issue["conflict"])] if isinstance(issue.get("conflict"), dict) else []
                items.extend(("evidence", ev) for ev in issue.get("evidence") or [] if isinstance(ev, dict))
                return items
        raise HTTPException(404, "未找到对应的讨论问题")
    if section_id == "7:extra":
        return [("extra_hints", b) for b in content.get("extra_hints") or [] if isinstance(b, dict)]
    if section_id.startswith("8:dept:"):
        dept = section_id.removeprefix("8:dept:").strip()
        for group in content.get("dept_focus") or []:
            if str(group.get("dept") or "").strip() == dept:
                return [("dept_focus", b) for b in group.get("items") or [] if isinstance(b, dict)]
        raise HTTPException(404, "未找到对应的专科分组")
    if section_id == "7":
        issues = content.get("issues") or []
        extra = content.get("extra_hints") or []
        if len(issues) > 1 or (issues and extra):
            raise HTTPException(422, "第七节包含多个问题或补充提示，请按题分组确认")
        return [(sec, block) for sec, block in blocks(content) if sec in _SECTION_MAP["7"]]
    if section_id == "8":
        groups = [g for g in content.get("dept_focus") or [] if g.get("items")]
        if len(groups) > 1:
            raise HTTPException(422, "第八节包含多个科室，请按科室分组确认")
        return [(sec, block) for sec, block in blocks(content) if sec == "dept_focus"]
    raise HTTPException(422, "无效的章节编号")


def _review_context(content, evidence, inputs, ctx, target=None):
    # 已阅只表示医生看过异常，不改变本版疑错提名或证据资格。
    errors = {a["alert"] for a in content["data_alerts"] if a["is_error"]}
    disputed = [a for a in evidence.get("anomalies", []) if a["alert_id"] in errors]
    if {a["alert_id"] for a in disputed} != errors:
        raise HTTPException(409, "材料的异常依据不完整，请重新生成")
    # R5：预览和提交均解析全稿所有句块引文，杜绝混合章节中“已核句块未加载引文”导致预览通过而提交 422。
    if target is None:
        needed = {k for _, b in blocks(content) for k in b.get("fact_ids") or ()}
        if not needed:
            return {}, disputed
    else:
        needed = set(target["fact_ids"])
    facts = [f for f in evidence.get("facts") or [] if f["fact_id"] in needed]
    saved_structured = evidence.get("structured")
    refs = resolve_references(
        ctx.snapshot,
        ctx.sources,
        facts,
        inputs["discussion_points"],
        saved_structured=saved_structured if isinstance(saved_structured, dict) else {},
        saved_tables=content,
    )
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


def _confirmable(block, refs, excluded, disputed=(), *, section: str = ""):
    pending = block["verification_issues"]
    if (
        not pending
        or excluded
        or "directive_unverified" in pending
        or unverified_state(block, refs)
        or has_hard_conflicts(
            block,
            refs,
            disputed,
            block.get("alert") if section == "data_alerts" else None,
            section=section,
        )
    ):
        return []
    return [issue for issue in pending if issue in _CONFIRMABLE]


def block_actions(content: dict, evidence: dict, inputs: dict, ctx: CaseContext) -> dict:
    """返回内容本身允许的操作，角色和版本状态仍由审核服务限制。"""
    refs, disputed = _review_context(content, evidence, inputs, ctx)
    return {
        block["block_id"]: {
            "can_delete": _deletable_group(content, section, block) is not None,
            "confirmable_issues": _confirmable(
                block, refs, _excluded(block, refs, disputed), disputed, section=section
            ),
        }
        for section, block in blocks(content)
    }


def _evaluate_scope(
    content: dict, section_id: str, sec_blocks: list[tuple[str, dict]], refs: dict, disputed: list[dict]
) -> tuple[list[tuple[str, dict]], list[str], str]:
    """预览（section_actions）与提交（confirm_section）共用的单一判定函数：硬冲突与专项待审均不可混入批量确认。"""
    pending = [(sec, b) for sec, b in sec_blocks if b.get("verification_issues")]
    pending_ids = [b["block_id"] for _, b in pending]
    blocked_reason = ""
    if section_id == "3a" and any(
        a.get("is_error") is True and a.get("acknowledged") is not True for a in content.get("data_alerts") or []
    ):
        blocked_reason = "本节存在未阅疑错异常，请先逐条核阅。"
    elif any(
        _excluded(b, refs, disputed)
        or "directive_unverified" in (b.get("verification_issues") or ())
        or has_hard_conflicts(b, refs, disputed, b.get("alert") if sec == "data_alerts" else None, section=sec)
        for sec, b in sec_blocks
    ):
        blocked_reason = "本节含明确冲突、证据失效或指令表述，不可按节确认，请逐条修改或删除。"
    elif any(requires_individual_review(b) for _, b in pending):
        blocked_reason = "本节含专项核实提醒，请先逐条对照原文单独确认或改写，不可混入批量确认。"
    return pending, pending_ids, blocked_reason


def section_actions(content: dict, evidence: dict, inputs: dict, ctx: CaseContext) -> dict:
    """按可见章节/题/科室分组计算是否允许按节一键审阅确认（与 confirm_section 共享同一完整证据和判定）。"""
    refs, disputed = _review_context(content, evidence, inputs, ctx)
    result = {}
    for scope_id, sec_blocks in _confirm_scopes(content):
        _, pending_ids, blocked_reason = _evaluate_scope(content, scope_id, sec_blocks, refs, disputed)
        result[scope_id] = {
            "can_confirm": bool(pending_ids) and not blocked_reason,
            "pending_block_ids": pending_ids,
            "blocked_reason": blocked_reason,
        }
    return result


def _edit(content, section, block, text, refs, disputed, excluded, *, actor_id: str = "", revision: int | None = None):
    text = clean(text)
    if not text:
        raise HTTPException(422, "请输入有效的句子")
    # 约束 2：永久保留初始生成来源 origin_provenance，不因医生微调标点而覆盖 ai_summary 来源。
    if not block.get("origin_provenance"):
        block["origin_provenance"] = block.get("provenance") or ("ai_summary" if block.get("inferred") else "excerpt")
    block["text"] = text
    # 只复验目标块。二期整稿校验会重置其他句的医生确认，并误将题面当成新句子。
    _verify(
        block,
        refs,
        disputed,
        block.get("alert") if section == "data_alerts" else None,
        section=section,
        doctor_edited=True,
    )
    if excluded:
        # 改写后仅在其余引用能独立核实新句时解除疑错关联，不允许先移除再人工确认。
        candidate = {**block, "fact_ids": [k for k in block["fact_ids"] if k not in excluded]}
        _verify(
            candidate,
            refs,
            disputed,
            block.get("alert") if section == "data_alerts" else None,
            section=section,
            doctor_edited=True,
        )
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
        if block.get("review_status") == "approved":
            block["review_status"] = "pending_review"
    if section == "data_alerts" and block["is_error"]:
        for key in ("acknowledged", "acknowledged_at", "acknowledged_by"):
            block.pop(key, None)
    pending = block["verification_issues"]
    block["verification_status"] = pending[0] if pending else "edited_by_doctor"
    if not pending:
        block["review_status"] = "approved"
        if actor_id:
            block["approved_by"] = actor_id
        if revision is not None:
            block["approved_revision"] = revision
    else:
        block.pop("approved_by", None)
        block.pop("approved_revision", None)


def _confirm(
    block,
    issue,
    refs,
    disputed,
    excluded,
    *,
    section: str = "",
    actor_id: str = "",
    revision: int | None = None,
):
    if issue not in _confirmable(block, refs, excluded, disputed, section=section):
        raise HTTPException(422, "此问题无法直接确认，请核对后改写或删除")
    # 二期旧稿只保存扁平原因；按同版证据重新分组，不依据提示文案猜测类别。
    grouped = {}
    hard: set[str] = set()
    stale: list[bool] = []
    _verify(
        block.copy(),
        refs,
        disputed,
        block.get("alert") if section == "data_alerts" else None,
        section=section,
        notes_by_issue=grouped,
        hard_issues_out=hard,
        stale_out=stale,
    )
    if hard or any(stale) or "directive_unverified" in grouped:
        raise HTTPException(422, "明确事实冲突、证据失效或指令表述不可直接确认，请核对后改写或删除")
    pending = block["verification_issues"]
    pending.remove(issue)
    block["verification_status"] = pending[0] if pending else "confirmed_by_doctor"
    if not pending:
        block["review_status"] = "approved"
        if actor_id:
            block["approved_by"] = actor_id
        if revision is not None:
            block["approved_revision"] = revision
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
    actor_id: str = "",
    revision: int | None = None,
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
        _edit(result, section, block, text, refs, disputed, excluded, actor_id=actor_id, revision=revision)
    elif action == "confirm" and text is None:
        _confirm(
            block,
            issue,
            refs,
            disputed,
            excluded,
            section=section,
            actor_id=actor_id,
            revision=revision,
        )
    else:
        raise HTTPException(422, "无效的句子操作")
    return result


def confirm_section(
    content: dict,
    evidence: dict,
    inputs: dict,
    ctx: CaseContext,
    *,
    section_id: str,
    expected_block_ids: list[str] | None = None,
    actor_id: str = "",
    revision: int | None = None,
) -> tuple[dict, list[str]]:
    """按节/按题/按科一键审阅确认：要求显式非空 block_ids，共享完整证据复核，遇硬冲突或未阅异常整组拒绝。"""
    if not expected_block_ids or len(expected_block_ids) != len(set(expected_block_ids)):
        raise HTTPException(422, "请提交明确的待审句块列表")
    result = deepcopy(content)
    sec_blocks = _section_blocks(result, section_id)
    refs, disputed = _review_context(result, evidence, inputs, ctx)
    pending, pending_ids, blocked_reason = _evaluate_scope(result, section_id, sec_blocks, refs, disputed)
    if blocked_reason:
        raise HTTPException(422, blocked_reason)
    if not pending_ids or set(expected_block_ids) != set(pending_ids):
        raise HTTPException(409, "mdt_revision_conflict")
    for _, block in pending:
        block["verification_issues"] = []
        block["verification_notes"] = []
        block["verification_status"] = "confirmed_by_doctor"
        block["review_status"] = "approved"
        if actor_id:
            block["approved_by"] = actor_id
        if revision is not None:
            block["approved_revision"] = revision
    return result, pending_ids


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


def recount(content: dict, stats: dict, *, revision: int | None = None) -> dict:
    """与生成阶段使用同一句块范围，文书、清单、缓存等生成统计保持原值；正文变更后标明旧影子审校未重审。"""
    merged = {**stats, **block_stats(content)}
    shadow = stats.get("critic_shadow")
    if isinstance(shadow, dict):
        current_hash = fingerprint(content)
        stale = bool(
            (shadow.get("content_hash") and shadow.get("content_hash") != current_hash)
            or (revision is not None and shadow.get("generated_revision") is not None and revision != shadow.get("generated_revision"))
        )
        updated_shadow = dict(shadow, stale=stale, current_content_hash=current_hash)
        if revision is not None:
            updated_shadow["current_revision"] = revision
        if stale:
            updated_shadow["status"] = "stale_after_edit"
        merged["critic_shadow"] = updated_shadow
    return merged
