"""PR8报表只读消费子集，来源88e8f864b；不移植写入口与执行链。"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Sequence

_CENT = Decimal("0.01")
_COVERAGE_THRESHOLD = Decimal("0.80")
_PCT_QUANT = Decimal("0.1")
_RATIO_QUANT = Decimal("0.0001")

# 内置确定性跨规则同事件防重扣映射（仅在主责规则同病例确诊、且双方具备可验证同事件身份时生效；
# 严禁将独立临床缺陷如死亡记录缺失 04-02-06 与 7 天死亡讨论缺失 09-02-01 误合并）。
_BUILTIN_DEDUP_GROUPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ct_mri_result_recording", "LX0609-06-01-04", ("LX0609-06-01-01", "LX0609-06-01-05")),
    ("culture_result_recording", "LX0609-06-03-03", ("LX0609-06-03-04",)),
    ("critical_value_disposition", "LX0609-06-04-02", ("LX0609-06-04-01",)),
    ("death_record_missing", "LX0609-04-02-06", ("LX0609-04-02-08", "LX0609-04-02-09")),
)

_DEATH_RECORD_SINGLETON_RULES: frozenset[str] = frozenset(
    {"LX0609-04-02-06", "LX0609-04-02-08", "LX0609-04-02-09"}
)
_DEATH_RECORD_SINGLETON_EVENT_KEY = "same_visit_singleton_death_record"

# 独立临床缺陷禁合并对（任何路径均绝不允许互免扣分）
_FORBIDDEN_MERGE_PAIRS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"LX0609-04-02-06", "LX0609-09-02-01"}),
    }
)

_EVENT_IDENTITY_UNPROVEN_STATUS = "event_identity_unproven"
_EVENT_IDENTITY_UNPROVEN_NOTE = (
    "缺少同事件唯一标识，无法确认是否同一医疗事件，暂不自动免重复扣分"
)
_PLACEHOLDER_EVENT_KEYS: frozenset[str] = frozenset(
    {"", "none", "null", "unknown", "n/a", "na", "-"}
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


def _is_forbidden_merge_pair(rule_a: str, rule_b: str) -> bool:
    return frozenset({rule_a, rule_b}) in _FORBIDDEN_MERGE_PAIRS


def _norm_event_token(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        text = str(value).strip()
    elif isinstance(value, str):
        text = value.strip()
    else:
        return ""
    if text.lower() in _PLACEHOLDER_EVENT_KEYS:
        return ""
    return text


def _extract_reliable_event_key(sources: Sequence[Mapping[str, Any]]) -> str:
    """提取可靠医疗事件唯一标识（绝不把不同病程文书的 document_id/source_ref 当作事件标识）。"""
    for key in (
        "dedup_event_key",
        "event_key",
        "event_ref",
        "medical_event_key",
        "medical_event_id",
        "event_id",
    ):
        for src in sources:
            val = _norm_event_token(src.get(key))
            if val:
                return val

    typed_groups: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("exam", ("exam_id", "exam_no", "exam_event_id", "study_id")),
        ("lab", ("lab_id", "lab_no", "culture_id", "lab_event_id", "specimen_id")),
        ("cv", ("critical_value_id", "crisis_value_id", "cv_id", "critical_event_id")),
        ("death", ("death_event_id",)),
    )
    for prefix, keys in typed_groups:
        for key in keys:
            for src in sources:
                val = _norm_event_token(src.get(key))
                if val:
                    return f"{prefix}:{val}"
    return ""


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

    rule_id = _norm_rule_id(item.get("rule_id") or item.get("rule_code"))
    event_key = _extract_reliable_event_key(sources)
    independent_defect = _first_bool("independent_defect") is True
    effective_event_key = event_key
    if (
        not effective_event_key
        and not independent_defect
        and rule_id in _DEATH_RECORD_SINGLETON_RULES
    ):
        effective_event_key = _DEATH_RECORD_SINGLETON_EVENT_KEY

    return {
        "rule_id": rule_id,
        "dedup_group_key": _first_str("dedup_group_key"),
        "linked_primary_rule_id": _norm_rule_id(
            _first_str("linked_primary_rule_id", "primary_defect_rule_id", "dedup_primary_rule_id")
        ),
        "is_deduction_counted": _first_bool("is_deduction_counted"),
        "linked_defect_note": _first_str("linked_defect_note", "deduction_suppression_note"),
        "event_key": event_key,
        "effective_event_key": effective_event_key,
        "independent_defect": independent_defect,
    }


def _merge_slot_meta(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    """顺序无关地合并同 (rule_id, effective_event_key) 槽位元数据。"""
    for str_key in ("dedup_group_key", "linked_primary_rule_id", "linked_defect_note", "event_key"):
        a = existing.get(str_key) or ""
        b = incoming.get(str_key) or ""
        if b and (not a or b < a):
            existing[str_key] = b
    # is_deduction_counted: True 优先于 False 优先于 None（保守不轻易免扣）
    cur_bool = existing.get("is_deduction_counted")
    inc_bool = incoming.get("is_deduction_counted")
    if cur_bool is True or inc_bool is True:
        existing["is_deduction_counted"] = True
    elif cur_bool is False or inc_bool is False:
        existing["is_deduction_counted"] = False
    existing["independent_defect"] = bool(existing.get("independent_defect")) or bool(
        incoming.get("independent_defect")
    )


def _default_suppression_note(primary_rule_id: str, custom_note: str = "") -> str:
    if custom_note:
        return custom_note
    return f"已由主责规则 {primary_rule_id} 扣分，不重复扣分"


def resolve_event_level_deduplication(
    items: Iterable[Mapping[str, Any]],
    *,
    configured: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """确定性、顺序无关的事件级跨规则防重复扣分解析。

    仅在可靠证据证明属于同一医疗事件与同一缺陷时允许免重复扣分；
    当事件标识单侧或双侧缺失时，绝不静默免扣，保留各自独立扣分并标注
    `dedup_evidence_status="event_identity_unproven"`。
    """
    slots: dict[tuple[str, str], dict[str, Any]] = {}
    confirmed_by_rule: dict[str, set[str]] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if item.get("is_confirmed_issue") is not True:
            continue
        meta = _extract_linkage_meta(item)
        rule_id = meta["rule_id"]
        if not rule_id:
            continue
        ekey = meta["effective_event_key"]
        slot_key = (rule_id, ekey)
        if slot_key not in slots:
            slots[slot_key] = dict(meta)
        else:
            _merge_slot_meta(slots[slot_key], meta)
        confirmed_by_rule.setdefault(rule_id, set()).add(ekey)

    if not slots:
        return {
            "suppressed_events": {},
            "unproven_events": {},
            "fully_suppressed_rules": {},
            "active_rules": [],
            "rule_evidence_notes": {},
        }

    suppressed_events: dict[tuple[str, str], dict[str, Any]] = {}
    unproven_events: dict[tuple[str, str], dict[str, Any]] = {}

    def _record_unproven(
        slot_key: tuple[str, str],
        *,
        candidate_primary_rule_id: str = "",
        dedup_group_key: str = "",
    ) -> None:
        if slot_key in suppressed_events:
            return
        existing = unproven_events.get(slot_key)
        if existing is None:
            unproven_events[slot_key] = {
                "rule_id": slot_key[0],
                "event_key": slot_key[1],
                "dedup_evidence_status": _EVENT_IDENTITY_UNPROVEN_STATUS,
                "dedup_evidence_note": _EVENT_IDENTITY_UNPROVEN_NOTE,
                "candidate_primary_rule_id": candidate_primary_rule_id,
                "dedup_group_key": dedup_group_key,
            }
        else:
            if candidate_primary_rule_id and (
                not existing["candidate_primary_rule_id"]
                or candidate_primary_rule_id < existing["candidate_primary_rule_id"]
            ):
                existing["candidate_primary_rule_id"] = candidate_primary_rule_id
            if dedup_group_key and (
                not existing["dedup_group_key"]
                or dedup_group_key < existing["dedup_group_key"]
            ):
                existing["dedup_group_key"] = dedup_group_key

    def _deduction_weight(rid: str) -> Decimal:
        if configured and rid in configured:
            try:
                return _decimal(configured[rid].get("deduction", 0))
            except Exception:
                return Decimal("0")
        return Decimal("0")

    # 1. 显式 linked_primary_rule_id：仅当主责规则确实形成有效违规且无事件身份冲突/单侧缺失时生效
    for slot_key in sorted(slots):
        rule_id, ekey = slot_key
        meta = slots[slot_key]
        if meta["independent_defect"] or meta["is_deduction_counted"] is True:
            continue
        primary = meta["linked_primary_rule_id"]
        if not primary or primary == rule_id:
            continue
        if _is_forbidden_merge_pair(rule_id, primary):
            continue
        primary_ekeys = confirmed_by_rule.get(primary)
        if not primary_ekeys:
            # 主责规则未形成有效违规，严禁关联规则凭空免扣
            continue

        if ekey:
            if (primary, ekey) in slots and (primary, ekey) not in suppressed_events:
                suppressed_events[slot_key] = {
                    "rule_id": rule_id,
                    "event_key": ekey,
                    "linked_primary_rule_id": primary,
                    "dedup_group_key": meta["dedup_group_key"] or f"linked:{primary}",
                    "suppression_note": _default_suppression_note(
                        primary, meta["linked_defect_note"]
                    ),
                    "dedup_evidence_status": "same_event_verified",
                }
            elif "" in primary_ekeys:
                _record_unproven(
                    slot_key,
                    candidate_primary_rule_id=primary,
                    dedup_group_key=meta["dedup_group_key"] or f"linked:{primary}",
                )
        else:
            # 双方均无 event_key 时，仅在显式 is_deduction_counted=False 且主责槽位亦无冲突 event_key 时生效
            if meta["is_deduction_counted"] is False and (primary, "") in slots:
                if (primary, "") not in suppressed_events:
                    suppressed_events[slot_key] = {
                        "rule_id": rule_id,
                        "event_key": "",
                        "linked_primary_rule_id": primary,
                        "dedup_group_key": meta["dedup_group_key"] or f"linked:{primary}",
                        "suppression_note": _default_suppression_note(
                            primary, meta["linked_defect_note"]
                        ),
                        "dedup_evidence_status": "explicit_primary_link_verified",
                    }
            else:
                _record_unproven(
                    slot_key,
                    candidate_primary_rule_id=primary,
                    dedup_group_key=meta["dedup_group_key"] or f"linked:{primary}",
                )

    # 2. 显式共享 dedup_group_key：仅当双方均具备非空且完全一致的可靠事件标识时合并
    by_group_and_event: dict[tuple[str, str], list[tuple[str, str]]] = {}
    by_group_all: dict[str, list[tuple[str, str]]] = {}
    for slot_key in sorted(slots):
        if slot_key in suppressed_events:
            continue
        rule_id, ekey = slot_key
        meta = slots[slot_key]
        if meta["independent_defect"]:
            continue
        gkey = meta["dedup_group_key"]
        if not gkey:
            continue
        by_group_all.setdefault(gkey, []).append(slot_key)
        if ekey:
            by_group_and_event.setdefault((gkey, ekey), []).append(slot_key)

    for (gkey, ekey), members in sorted(by_group_and_event.items()):
        if len(members) < 2:
            continue
        primary_slot = sorted(
            members,
            key=lambda sk: (
                0 if slots[sk]["is_deduction_counted"] is True else 1,
                0 if sk[0] in _BUILTIN_PRIMARY_SET else 1,
                -_deduction_weight(sk[0]),
                sk[0],
            ),
        )[0]
        primary_rule = primary_slot[0]
        for sk in members:
            if sk == primary_slot:
                continue
            if _is_forbidden_merge_pair(sk[0], primary_rule):
                continue
            suppressed_events[sk] = {
                "rule_id": sk[0],
                "event_key": ekey,
                "linked_primary_rule_id": primary_rule,
                "dedup_group_key": gkey,
                "suppression_note": _default_suppression_note(
                    primary_rule, slots[sk]["linked_defect_note"]
                ),
                "dedup_evidence_status": "same_event_verified",
            }

    # 共享同一 dedup_group_key 但存在空 event_key 的跨规则候选项：不合并，标注事件身份未证实
    for gkey, members in sorted(by_group_all.items()):
        distinct_rules = {sk[0] for sk in members}
        if len(distinct_rules) < 2:
            continue
        has_missing_ekey = any(sk[1] == "" and sk not in suppressed_events for sk in members)
        if not has_missing_ekey:
            continue
        for sk in members:
            if sk in suppressed_events:
                continue
            other_rules = sorted(
                r for r in distinct_rules if r != sk[0] and not _is_forbidden_merge_pair(sk[0], r)
            )
            if not other_rules:
                continue
            if sk[1] == "" or any(
                other_sk[0] != sk[0]
                and other_sk[1] == ""
                and other_sk not in suppressed_events
                and not _is_forbidden_merge_pair(sk[0], other_sk[0])
                for other_sk in members
            ):
                _record_unproven(
                    sk,
                    candidate_primary_rule_id=other_rules[0],
                    dedup_group_key=gkey,
                )

    # 3. 内置确定性规则组兜底防重：仅当双方具备非空且完全一致的可靠事件标识（含死亡记录同住院唯一特例）
    for slot_key in sorted(slots):
        if slot_key in suppressed_events:
            continue
        rule_id, ekey = slot_key
        meta = slots[slot_key]
        if meta["independent_defect"] or meta["is_deduction_counted"] is True:
            continue
        builtin = _BUILTIN_PRIMARY_BY_SECONDARY.get(rule_id)
        if builtin is None:
            continue
        group_key, primary = builtin
        if _is_forbidden_merge_pair(rule_id, primary):
            continue
        primary_ekeys = confirmed_by_rule.get(primary)
        if not primary_ekeys:
            continue

        if ekey and (primary, ekey) in slots and (primary, ekey) not in suppressed_events:
            primary_meta = slots[(primary, ekey)]
            if (
                meta["dedup_group_key"]
                and primary_meta["dedup_group_key"]
                and meta["dedup_group_key"] != primary_meta["dedup_group_key"]
            ):
                continue
            suppressed_events[slot_key] = {
                "rule_id": rule_id,
                "event_key": ekey,
                "linked_primary_rule_id": primary,
                "dedup_group_key": (
                    meta["dedup_group_key"] or primary_meta["dedup_group_key"] or group_key
                ),
                "suppression_note": _default_suppression_note(
                    primary, meta["linked_defect_note"]
                ),
                "dedup_evidence_status": "same_event_verified",
            }
        elif not ekey or "" in primary_ekeys:
            # 单侧或双侧缺失可靠 event_key：绝不静默免扣，保留各自扣分并标注事件身份未证实
            _record_unproven(
                slot_key,
                candidate_primary_rule_id=primary,
                dedup_group_key=meta["dedup_group_key"] or group_key,
            )

    fully_suppressed_rules: dict[str, dict[str, Any]] = {}
    active_rules: list[str] = []
    rule_evidence_notes: dict[str, dict[str, Any]] = {}

    for rule_id in sorted(confirmed_by_rule):
        rule_slots = [(rule_id, ek) for ek in sorted(confirmed_by_rule[rule_id])]
        unsuppressed_slots = [sk for sk in rule_slots if sk not in suppressed_events]
        if not unsuppressed_slots:
            # 该规则的全部确诊事件均已被主责规则覆盖免扣
            first_link = suppressed_events[rule_slots[0]]
            fully_suppressed_rules[rule_id] = {
                "linked_primary_rule_id": first_link["linked_primary_rule_id"],
                "dedup_group_key": first_link["dedup_group_key"],
                "suppression_note": first_link["suppression_note"],
                "event_key": first_link["event_key"],
                "dedup_evidence_status": first_link["dedup_evidence_status"],
            }
        else:
            active_rules.append(rule_id)
            for sk in unsuppressed_slots:
                if sk in unproven_events:
                    rule_evidence_notes[rule_id] = dict(unproven_events[sk])
                    break

    return {
        "suppressed_events": suppressed_events,
        "unproven_events": unproven_events,
        "fully_suppressed_rules": fully_suppressed_rules,
        "active_rules": active_rules,
        "rule_evidence_notes": rule_evidence_notes,
    }


def resolve_item_dedup_note(
    item: Mapping[str, Any],
    event_resolution: Mapping[str, Any],
) -> tuple[str, str]:
    """按具体条目 (rule_id, effective_event_key) 解析 (免扣说明, 未证实事件身份说明)。"""
    meta = _extract_linkage_meta(item)
    rule_id = meta["rule_id"]
    if not rule_id:
        return "", ""
    slot_key = (rule_id, meta["effective_event_key"])
    suppressed = event_resolution.get("suppressed_events") or {}
    if slot_key in suppressed:
        return str(suppressed[slot_key].get("suppression_note") or ""), ""
    unproven = event_resolution.get("unproven_events") or {}
    if slot_key in unproven:
        return "", str(unproven[slot_key].get("dedup_evidence_note") or "")
    return "", ""


def resolve_cross_rule_deduplication(
    items: Iterable[Mapping[str, Any]],
    *,
    configured: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """确定性、顺序无关的跨规则同事件防重复扣分解析（规则级兼容摘要）。

    返回全部确诊事件均被免除重复扣分的关联规则映射：
    `secondary_rule_id -> {linked_primary_rule_id, dedup_group_key, suppression_note, ...}`。
    同一缺陷仅在具备可靠同事件标识时由主责规则扣分一次；
    独立临床缺陷（如 04-02-06 vs 09-02-01）与缺失事件标识的候选项绝不误合并。
    """
    return resolve_event_level_deduplication(items, configured=configured)[
        "fully_suppressed_rules"
    ]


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
    rule_all_codes: dict[str, set[str | None]] = {}
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        rule_id = _norm_rule_id(raw.get("rule_id") or raw.get("rule_code") or raw.get("qc_point_id"))
        if not rule_id:
            continue
        projected = project_seven_state_status(raw)
        rule_all_codes.setdefault(rule_id, set()).add(projected["business_status_code"])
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
    coverage_pct_text = "0.0%"
    if evaluable_denominator <= 0:
        coverage_dec = Decimal("0")
        coverage_pct_dec = Decimal("0.0")
        withheld_reasons.append("coverage_denominator_zero")
    else:
        coverage_dec = Decimal(evaluable_numerator) / Decimal(evaluable_denominator)
        coverage_pct_dec = (coverage_dec * Decimal("100")).quantize(_PCT_QUANT, rounding=ROUND_HALF_UP)
        if coverage_dec < _COVERAGE_THRESHOLD:
            withheld_reasons.append("low_evaluable_coverage")
            # 防止 79.99% 等低于 80% 边界值因 1 位小数四舍五入显示成 80.0%
            if coverage_pct_dec >= Decimal("80.0"):
                coverage_pct_dec = (coverage_dec * Decimal("100")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                if coverage_pct_dec >= Decimal("80.00"):
                    coverage_pct_dec = Decimal("79.99")
                coverage_pct_text = f"{coverage_pct_dec:.2f}%"
            else:
                coverage_pct_text = f"{coverage_pct_dec:.1f}%"
        else:
            coverage_pct_text = f"{coverage_pct_dec:.1f}%"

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
            all_codes = rule_all_codes.get(rid) or set()
            if (
                proj is None
                or proj["business_status_code"] not in {"S01", "S02", "S03"}
                or any(code not in {"S01", "S02", "S03"} for code in all_codes)
            ):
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

    summary_parts = [f"可评价覆盖率{coverage_pct_text}"]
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

    event_dedup = resolve_event_level_deduplication(item_list, configured=configured)
    dedup_links = event_dedup["fully_suppressed_rules"]
    suppressed_events = event_dedup["suppressed_events"]
    rule_evidence_notes = event_dedup["rule_evidence_notes"]
    deductions: list[dict[str, Any]] = []
    suppressed_deductions: list[dict[str, Any]] = []
    unscored: list[str] = []
    raw_by_group: dict[str, Decimal] = {}
    veto_hit = False

    for (rule_id, ekey), link in sorted(suppressed_events.items()):
        config = configured.get(rule_id)
        original_amount = (
            _float(_decimal(config["deduction"]))
            if config is not None and config.get("enabled", True)
            else 0.0
        )
        suppressed_deductions.append(
            {
                "rule_id": rule_id,
                "event_key": ekey,
                "group_name": str(config["group_name"]) if config is not None else "",
                "linked_primary_rule_id": link["linked_primary_rule_id"],
                "dedup_group_key": link["dedup_group_key"],
                "original_deduction": original_amount,
                "applied_deduction": 0.0,
                "deduction_suppressed": True,
                "suppression_note": link["suppression_note"],
                "dedup_evidence_status": link["dedup_evidence_status"],
            }
        )

    for rule_id in event_dedup["active_rules"]:
        config = configured.get(rule_id)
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
        deduction_entry: dict[str, Any] = {
            "rule_id": rule_id,
            "group_name": group_name,
            "deduction": _float(amount),
            "is_veto": is_veto,
        }
        evidence_info = rule_evidence_notes.get(rule_id)
        if evidence_info:
            deduction_entry["dedup_evidence_status"] = evidence_info["dedup_evidence_status"]
            deduction_entry["dedup_evidence_note"] = evidence_info["dedup_evidence_note"]
        deductions.append(deduction_entry)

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
        "dedup_evidence_notes": rule_evidence_notes,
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
