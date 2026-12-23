"""PR8报表只读消费子集，来源88e8f864b；不移植写入口与执行链。"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Sequence

_CENT = Decimal("0.01")
_COVERAGE_THRESHOLD = Decimal("0.80")
_PCT_QUANT = Decimal("0.1")
_RATIO_QUANT = Decimal("0.0001")

# 内置确定性跨规则同事件防重扣映射（仅在主责规则同病例确诊且未显式标为独立事件时生效；
# 严禁将独立临床缺陷如死亡记录缺失 04-02-06 与 7 天死亡讨论缺失 09-02-01 误合并）。
_BUILTIN_DEDUP_GROUPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ct_mri_result_recording", "LX0609-06-01-04", ("LX0609-06-01-01", "LX0609-06-01-05")),
    ("culture_result_recording", "LX0609-06-03-03", ("LX0609-06-03-04",)),
    ("critical_value_disposition", "LX0609-06-04-02", ("LX0609-06-04-01",)),
    ("death_record_missing", "LX0609-04-02-06", ("LX0609-04-02-08", "LX0609-04-02-09")),
)

_BUILTIN_PRIMARY_BY_SECONDARY: dict[str, tuple[str, str]] = {
    secondary: (group_key, primary)
    for group_key, primary, secondaries in _BUILTIN_DEDUP_GROUPS
    for secondary in secondaries
}
_BUILTIN_PRIMARY_SET: frozenset[str] = frozenset(
    primary for _, primary, _ in _BUILTIN_DEDUP_GROUPS
)


def _norm_rule_id(value: Any) -> str:
    return str(value or "").strip().upper()


def _extract_linkage_meta(item: Mapping[str, Any]) -> dict[str, Any]:
    """从顶层、customer_display_facts、decision_facts 或 metadata 提取联动防重字段。"""
    sources: list[Mapping[str, Any]] = [item]
    for container_key in ("customer_display_facts", "decision_facts", "metadata"):
        nested = item.get(container_key)
        if isinstance(nested, Mapping):
            sources.append(nested)

    def _first_str(*keys: str) -> str:
        for src in sources:
            for key in keys:
                val = src.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return ""

    def _first_bool(*keys: str) -> bool | None:
        for src in sources:
            for key in keys:
                val = src.get(key)
                if type(val) is bool:
                    return val
        return None

    return {
        "dedup_group_key": _first_str("dedup_group_key"),
        "linked_primary_rule_id": _norm_rule_id(
            _first_str("linked_primary_rule_id", "primary_defect_rule_id", "dedup_primary_rule_id")
        ),
        "is_deduction_counted": _first_bool("is_deduction_counted"),
        "linked_defect_note": _first_str("linked_defect_note", "deduction_suppression_note"),
        "event_key": _first_str("dedup_event_key", "event_key"),
        "independent_defect": _first_bool("independent_defect") is True,
    }


def _default_suppression_note(primary_rule_id: str, custom_note: str = "") -> str:
    if custom_note:
        return custom_note
    return f"已由主责规则 {primary_rule_id} 扣分，不重复扣分"


def resolve_cross_rule_deduplication(
    items: Iterable[Mapping[str, Any]],
    *,
    configured: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """确定性、顺序无关的跨规则同事件防重复扣分解析。

    返回被免除重复扣分的关联规则映射：
    `secondary_rule_id -> {linked_primary_rule_id, dedup_group_key, suppression_note}`。
    同一缺陷仅主责规则扣分一次；独立临床缺陷（如 04-02-06 vs 09-02-01）绝不误合并。
    """
    confirmed_meta: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if item.get("is_confirmed_issue") is not True:
            continue
        rule_id = _norm_rule_id(item.get("rule_id") or item.get("rule_code"))
        if not rule_id:
            continue
        meta = _extract_linkage_meta(item)
        if rule_id not in confirmed_meta:
            confirmed_meta[rule_id] = meta
        else:
            existing = confirmed_meta[rule_id]
            for key, val in meta.items():
                if val and not existing.get(key):
                    existing[key] = val

    if not confirmed_meta:
        return {}

    suppressed: dict[str, dict[str, Any]] = {}

    # 1. 显式 linked_primary_rule_id / is_deduction_counted=False
    for rule_id in sorted(confirmed_meta):
        meta = confirmed_meta[rule_id]
        primary = meta["linked_primary_rule_id"]
        if (
            primary
            and primary != rule_id
            and (primary in confirmed_meta or meta["is_deduction_counted"] is False)
        ):
            suppressed[rule_id] = {
                "linked_primary_rule_id": primary,
                "dedup_group_key": meta["dedup_group_key"] or f"linked:{primary}",
                "suppression_note": _default_suppression_note(primary, meta["linked_defect_note"]),
            }

    # 2. 显式共享 dedup_group_key 的多条确诊规则（按主责标记 > 内置主责 > 扣分高 > 规则号字典序确定主责）
    by_group: dict[str, list[str]] = {}
    for rule_id in sorted(confirmed_meta):
        if rule_id in suppressed:
            continue
        gkey = confirmed_meta[rule_id]["dedup_group_key"]
        if gkey:
            by_group.setdefault(gkey, []).append(rule_id)

    def _deduction_weight(rid: str) -> Decimal:
        if configured and rid in configured:
            try:
                return _decimal(configured[rid].get("deduction", 0))
            except Exception:
                return Decimal("0")
        return Decimal("0")

    for gkey, members in sorted(by_group.items()):
        if len(members) < 2:
            continue
        primary = sorted(
            members,
            key=lambda rid: (
                0 if confirmed_meta[rid]["is_deduction_counted"] is True else 1,
                0 if rid in _BUILTIN_PRIMARY_SET else 1,
                -_deduction_weight(rid),
                rid,
            ),
        )[0]
        for rid in members:
            if rid == primary:
                continue
            suppressed[rid] = {
                "linked_primary_rule_id": primary,
                "dedup_group_key": gkey,
                "suppression_note": _default_suppression_note(
                    primary, confirmed_meta[rid]["linked_defect_note"]
                ),
            }

    # 3. 内置确定性规则组兜底防重（未携带冲突独立事件键时生效）
    for rule_id in sorted(confirmed_meta):
        if rule_id in suppressed:
            continue
        meta = confirmed_meta[rule_id]
        if meta["independent_defect"]:
            continue
        builtin = _BUILTIN_PRIMARY_BY_SECONDARY.get(rule_id)
        if builtin is None:
            continue
        group_key, primary = builtin
        if primary not in confirmed_meta or primary in suppressed:
            continue
        primary_meta = confirmed_meta[primary]
        # 若双方携带了不同的显式事件键或不同的显式防重分组键，说明属不同事件，绝不误合并
        if (
            meta["event_key"]
            and primary_meta["event_key"]
            and meta["event_key"] != primary_meta["event_key"]
        ):
            continue
        if (
            meta["dedup_group_key"]
            and primary_meta["dedup_group_key"]
            and meta["dedup_group_key"] != primary_meta["dedup_group_key"]
        ):
            continue
        suppressed[rule_id] = {
            "linked_primary_rule_id": primary,
            "dedup_group_key": meta["dedup_group_key"] or primary_meta["dedup_group_key"] or group_key,
            "suppression_note": _default_suppression_note(primary, meta["linked_defect_note"]),
        }

    return suppressed


def _format_score_number(score: Decimal | float) -> str:
    dec = _decimal(score)
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec.normalize(), "f")


def evaluate_coverage_and_grade_protection(
    items: Iterable[Mapping[str, Any]],
    standard: Mapping[str, Any] | None = None,
    *,
    institute_id: str = "",
    department_name: str = "",
) -> dict[str, Any]:
    """按 #15 B 计算可评价覆盖率及暂不出具最终等级保护条件。

    覆盖率公式：
        evaluable_coverage = (compliant_count + non_compliant_count)
                             / (total_included - confirmed_not_applicable_count)
    分母为 0 时绝对不得输出 100% 覆盖率或正式等级（输出 0.0 / 暂未评级）。
    满足以下任一条件即 grade_withheld=True：
      1) evaluable_coverage < 0.80（或分母为 0）
      2) 存在现有正式配置的关键/否决规则未完成明确评价（不自行发明关键规则名单）
      3) 存在任意 technical_failure > 0
    """
    from .luxian_0609.customer_renderer import project_seven_state_status

    # 同一规则去重（若同 rule_id 重复出现，按更保守优先级合并，保证顺序无关）
    state_priority = {
        "S07": 70,
        "S02": 60,
        "S05": 50,
        "S04": 40,
        "S06": 30,
        "S01": 20,
        "S03": 10,
        None: 0,
    }
    by_rule: dict[str, dict[str, Any]] = {}
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        rule_id = _norm_rule_id(raw.get("rule_id") or raw.get("rule_code") or raw.get("qc_point_id"))
        if not rule_id:
            continue
        projected = project_seven_state_status(raw)
        existing = by_rule.get(rule_id)
        if existing is None or state_priority.get(projected["business_status_code"], 0) > state_priority.get(
            existing["business_status_code"], 0
        ):
            by_rule[rule_id] = projected

    seven_state_counts: dict[str, int] = {
        "S01": 0,
        "S02": 0,
        "S03": 0,
        "S04": 0,
        "S05": 0,
        "S06": 0,
        "S07": 0,
    }
    not_executed_excluded = 0
    for proj in by_rule.values():
        code = proj["business_status_code"]
        if code in seven_state_counts:
            seven_state_counts[code] += 1
        else:
            not_executed_excluded += 1

    total_included = sum(seven_state_counts.values())
    compliant_count = seven_state_counts["S01"]
    non_compliant_count = seven_state_counts["S02"]
    confirmed_not_applicable_count = seven_state_counts["S03"]
    insufficient_data_count = seven_state_counts["S04"]
    manual_review_count = seven_state_counts["S05"]
    evaluation_pending_count = seven_state_counts["S06"]
    technical_failure_count = seven_state_counts["S07"]

    evaluable_numerator = compliant_count + non_compliant_count
    evaluable_denominator = total_included - confirmed_not_applicable_count

    withheld_reasons: list[str] = []
    if evaluable_denominator <= 0:
        coverage_dec = Decimal("0")
        coverage_pct_dec = Decimal("0.0")
        withheld_reasons.append("coverage_denominator_zero")
    else:
        coverage_dec = Decimal(evaluable_numerator) / Decimal(evaluable_denominator)
        coverage_pct_dec = (coverage_dec * Decimal("100")).quantize(_PCT_QUANT, rounding=ROUND_HALF_UP)
        if coverage_dec < _COVERAGE_THRESHOLD:
            withheld_reasons.append("low_evaluable_coverage")

    # 仅读取现有正式评分标准中配置的关键/否决规则（is_veto / is_critical），绝不自行发明名单
    formal_critical_rules: list[str] = []
    if isinstance(standard, Mapping):
        for cfg in standard.get("items") or []:
            if not isinstance(cfg, Mapping) or not cfg.get("enabled", True):
                continue
            if not (cfg.get("is_veto") is True or cfg.get("is_critical") is True):
                continue
            rid = _norm_rule_id(cfg.get("rule_id"))
            if not rid:
                continue
            try:
                in_scope = _in_scope(
                    cfg,
                    institute_id=str(institute_id or "").strip(),
                    department_name=str(department_name or "").strip(),
                )
            except ScoringScopeContextUnavailable:
                in_scope = True
            if in_scope and rid not in formal_critical_rules:
                formal_critical_rules.append(rid)

    formal_critical_rules.sort()
    unevaluated_critical_rule_ids: list[str] = []
    if formal_critical_rules:
        critical_rule_config_status = "configured"
        critical_rule_config_gap = None
        for rid in formal_critical_rules:
            proj = by_rule.get(rid)
            if proj is None or proj["business_status_code"] not in {"S01", "S02", "S03"}:
                unevaluated_critical_rule_ids.append(rid)
        if unevaluated_critical_rule_ids:
            withheld_reasons.append("critical_rule_not_evaluated")
    else:
        critical_rule_config_status = "not_configured"
        critical_rule_config_gap = (
            "当前评分标准未配置正式关键规则或否决规则，系统未自行补造关键规则名单"
        )

    if technical_failure_count > 0:
        withheld_reasons.append("technical_failure_present")

    grade_withheld = bool(withheld_reasons)
    evaluable_coverage = float(coverage_dec.quantize(_RATIO_QUANT, rounding=ROUND_HALF_UP))
    evaluable_coverage_pct = float(coverage_pct_dec)

    summary_parts = [f"可评价覆盖率{evaluable_coverage_pct:.1f}%"]
    if evaluable_denominator <= 0:
        summary_parts[0] = "可评价覆盖率0.0%（无可评价规则）"
    if insufficient_data_count > 0:
        summary_parts.append(f"{insufficient_data_count}项数据不足")
    if manual_review_count > 0:
        summary_parts.append(f"{manual_review_count}项需人工复核")
    if evaluation_pending_count > 0:
        summary_parts.append(f"{evaluation_pending_count}项暂未到评价时点")
    if technical_failure_count > 0:
        summary_parts.append(f"{technical_failure_count}项技术异常")
    if unevaluated_critical_rule_ids:
        summary_parts.append(f"{len(unevaluated_critical_rule_ids)}项关键/否决规则未完成评价")
    coverage_summary = "，".join(summary_parts)

    return {
        "total_included": total_included,
        "not_executed_excluded": not_executed_excluded,
        "compliant_count": compliant_count,
        "non_compliant_count": non_compliant_count,
        "confirmed_not_applicable_count": confirmed_not_applicable_count,
        "insufficient_data_count": insufficient_data_count,
        "manual_review_count": manual_review_count,
        "evaluation_pending_count": evaluation_pending_count,
        "technical_failure_count": technical_failure_count,
        "seven_state_counts": seven_state_counts,
        "evaluable_numerator": evaluable_numerator,
        "evaluable_denominator": evaluable_denominator,
        "evaluable_coverage": evaluable_coverage,
        "evaluable_coverage_pct": evaluable_coverage_pct,
        "grade_withheld": grade_withheld,
        "grade_withheld_reasons": withheld_reasons,
        "coverage_summary": coverage_summary,
        "critical_rule_config_status": critical_rule_config_status,
        "critical_rule_config_gap": critical_rule_config_gap,
        "unevaluated_critical_rule_ids": unevaluated_critical_rule_ids,
    }


class ScoringScopeContextUnavailable(RuntimeError):
    """评分条目选择了范围，但病例缺少可信适用上下文。"""


def standard_needs_department(standard: Mapping[str, Any]) -> bool:
    return any(
        isinstance(item, Mapping)
        and item.get("enabled", True)
        and item.get("department_scope_mode", "all") == "selected"
        for item in standard.get("items") or []
    )


def item_applies_to_department(
    config: Mapping[str, Any],
    *,
    institute_id: str,
    department_name: str,
) -> bool:
    department_mode = config.get("department_scope_mode", "all")
    refs = config.get("department_refs", [])
    if not isinstance(refs, list):
        raise ScoringScopeContextUnavailable("评分科室范围不可用")
    if department_mode == "selected":
        if not institute_id or not department_name:
            raise ScoringScopeContextUnavailable("病例缺少可信科室上下文")
        normalized_refs = []
        for ref in refs:
            if (
                not isinstance(ref, Mapping)
                or not isinstance(ref.get("institute_id"), str)
                or not isinstance(ref.get("department_name"), str)
                or not ref["institute_id"].strip()
                or not ref["department_name"].strip()
            ):
                raise ScoringScopeContextUnavailable("评分科室范围不可用")
            normalized_refs.append(
                (ref["institute_id"].strip(), ref["department_name"].strip())
            )
        if not normalized_refs:
            raise ScoringScopeContextUnavailable("评分科室范围不可用")
        if (institute_id, department_name) not in set(normalized_refs):
            return False
    elif department_mode != "all":
        raise ScoringScopeContextUnavailable("评分科室范围不可用")
    elif refs:
        raise ScoringScopeContextUnavailable("全科室模式包含非法科室引用")
    return True


_in_scope = item_applies_to_department


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(_CENT)


def _float(value: Decimal) -> float:
    return float(value.quantize(_CENT))


def grade_for(score: Decimal, bands: Sequence[Mapping[str, Any]]) -> str | None:
    """按档位定级：区间左闭右开 [min, max)，最高档（第一档）右闭 [min, max]。"""
    for index, band in enumerate(bands):
        low = _decimal(band["min_score"])
        high = _decimal(band["max_score"])
        if low <= score < high or (index == 0 and score == high):
            return str(band["name"])
    return None


def score_result(
    items: Iterable[Mapping[str, Any]],
    standard: Mapping[str, Any],
    *,
    institute_id: str = "",
    department_name: str = "",
) -> dict[str, Any]:
    """纯函数计分。同一条目集合配同一标准，结果恒定（与条目顺序无关）。

    返回 {score, grade, veto_hit, deductions, group_deductions, unscored_rule_ids, base_score,
    standard_id, standard_updated_at}。扣分与未配置规则按 rule_id 去重。
    """
    item_list = list(items)
    configured = {
        str(item["rule_id"]).strip().upper(): item
        for item in standard.get("items") or []
    }
    groups = {str(group["group_name"]): group for group in standard.get("groups") or []}
    confirmed = sorted(
        {
            str(item.get("rule_id") or "").strip().upper()
            for item in item_list
            if isinstance(item, Mapping)
            and item.get("is_confirmed_issue") is True
            and str(item.get("rule_id") or "").strip()
        }
    )

    dedup_links = resolve_cross_rule_deduplication(item_list, configured=configured)
    deductions: list[dict[str, Any]] = []
    suppressed_deductions: list[dict[str, Any]] = []
    unscored: list[str] = []
    raw_by_group: dict[str, Decimal] = {}
    veto_hit = False
    for rule_id in confirmed:
        config = configured.get(rule_id)
        if rule_id in dedup_links:
            link = dedup_links[rule_id]
            original_amount = (
                _float(_decimal(config["deduction"]))
                if config is not None and config.get("enabled", True)
                else 0.0
            )
            suppressed_deductions.append(
                {
                    "rule_id": rule_id,
                    "group_name": str(config["group_name"]) if config is not None else "",
                    "linked_primary_rule_id": link["linked_primary_rule_id"],
                    "dedup_group_key": link["dedup_group_key"],
                    "original_deduction": original_amount,
                    "applied_deduction": 0.0,
                    "deduction_suppressed": True,
                    "suppression_note": link["suppression_note"],
                }
            )
            continue
        if config is None:
            unscored.append(rule_id)
            continue
        if not config.get("enabled", True):
            continue
        if not _in_scope(
            config,
            institute_id=str(institute_id or "").strip(),
            department_name=str(department_name or "").strip(),
        ):
            continue
        amount = _decimal(config["deduction"])
        group_name = str(config["group_name"])
        is_veto = bool(config.get("is_veto"))
        veto_hit = veto_hit or is_veto
        raw_by_group[group_name] = raw_by_group.get(group_name, Decimal("0")) + amount
        deductions.append(
            {
                "rule_id": rule_id,
                "group_name": group_name,
                "deduction": _float(amount),
                "is_veto": is_veto,
            }
        )

    def group_order(name: str) -> tuple[int, str]:
        group = groups.get(name) or {}
        return (int(group.get("sort_order") or 0), name)

    group_deductions = []
    total = Decimal("0")
    for name in sorted(raw_by_group, key=group_order):
        raw = raw_by_group[name]
        cap = (groups.get(name) or {}).get("max_deduction")
        applied = raw if cap is None else min(raw, _decimal(cap))
        total += applied
        group_deductions.append(
            {
                "group_name": name,
                "raw_deduction": _float(raw),
                "applied_deduction": _float(applied),
                "max_deduction": None if cap is None else _float(_decimal(cap)),
            }
        )
    deductions.sort(key=lambda item: (group_order(item["group_name"]), item["rule_id"]))

    base = _decimal(standard["base_score"])
    score = max(Decimal("0"), base - total)
    calculated_grade = (
        standard["veto_grade"]
        if veto_hit
        else grade_for(score, standard.get("grade_bands") or [])
    )
    coverage = evaluate_coverage_and_grade_protection(
        item_list,
        standard,
        institute_id=institute_id,
        department_name=department_name,
    )
    grade_withheld = coverage["grade_withheld"]
    final_grade = None if grade_withheld else calculated_grade
    grade_display = "暂未评级" if grade_withheld else (calculated_grade or "未分级")
    score_text = _format_score_number(score)
    score_display = (
        f"暂计{score_text}分｜暂未评级"
        if grade_withheld
        else f"{score_text}分｜{grade_display}"
    )
    return {
        "score": _float(score),
        "grade": final_grade,
        "provisional_grade": calculated_grade,
        "grade_withheld": grade_withheld,
        "grade_withheld_reasons": coverage["grade_withheld_reasons"],
        "grade_display": grade_display,
        "score_display": score_display,
        "evaluable_coverage": coverage["evaluable_coverage"],
        "evaluable_coverage_pct": coverage["evaluable_coverage_pct"],
        "evaluable_numerator": coverage["evaluable_numerator"],
        "evaluable_denominator": coverage["evaluable_denominator"],
        "coverage_summary": coverage["coverage_summary"],
        "seven_state_counts": coverage["seven_state_counts"],
        "critical_rule_config_status": coverage["critical_rule_config_status"],
        "critical_rule_config_gap": coverage["critical_rule_config_gap"],
        "unevaluated_critical_rule_ids": coverage["unevaluated_critical_rule_ids"],
        "veto_hit": veto_hit,
        "base_score": _float(base),
        "deductions": deductions,
        "suppressed_deductions": suppressed_deductions,
        "dedup_links": dedup_links,
        "group_deductions": group_deductions,
        "unscored_rule_ids": unscored,
        "standard_id": standard.get("id"),
        "standard_updated_at": standard.get("updated_at"),
    }


def project_customer_items(
    raw_items: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """把 Canonical 原始条目投影为客户可见条目；is_confirmed_issue 的唯一 owner 为投影函数。"""
    from .custom_qc_workspace_service import project_customer_safe_result_item
    from .qc_workspace.canonical_result_store import customer_safe_projection_key

    hmac_key = customer_safe_projection_key()
    return [
        project_customer_safe_result_item(dict(item), hmac_key=hmac_key)
        for item in raw_items
    ]
