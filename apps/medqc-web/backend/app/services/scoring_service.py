"""PR8报表只读消费子集，来源88e8f864b；不移植写入口与执行链。"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import re
from typing import Any, Iterable, Mapping, Sequence

_CENT = Decimal("0.01")
_COVERAGE_THRESHOLD = Decimal("0.80")
_PCT_QUANT = Decimal("0.1")
_RATIO_QUANT = Decimal("0.0001")

# 内置确定性跨规则同事件防重扣映射（仅在主责规则同病例确诊、实际承担评分责任、
# 且双方具备可验证同事件身份且属同一实际缺陷时生效；
# 严禁将独立临床缺陷如 06-01-01 医嘱与病程矛盾 vs 06-01-04 结果未记录，
# 或死亡记录缺失 04-02-06 vs 7 天死亡讨论缺失 09-02-01 误合并）。
_BUILTIN_DEDUP_GROUPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ct_mri_result_recording", "LX0609-06-01-04", ("LX0609-06-01-05",)),
    ("culture_result_recording", "LX0609-06-03-03", ("LX0609-06-03-04",)),
    ("critical_value_disposition", "LX0609-06-04-02", ("LX0609-06-04-01",)),
    ("death_record_missing", "LX0609-04-02-06", ("LX0609-04-02-08", "LX0609-04-02-09")),
    ("consultation_recommendation_disposition", "LX0609-03-01-04", ("LX0609-03-01-05",)),
    ("transfer_record_missing", "LX0609-10-02-02", ("LX0609-10-02-01",)),
)

_CONSULTATION_DEDUP_RULES: frozenset[str] = frozenset(
    {"LX0609-03-01-04", "LX0609-03-01-05"}
)
_CONSULTATION_HASHED_MEASURE_RE = re.compile(r"^m_[0-9a-fA-F]{6,}$")
_CONSULTATION_TEMPORAL_MODIFIER_RE = re.compile(
    r"(?:明晨|今晨|今日|今天|明天|明日|次日|当日|当天|择期|择日|近期|随时|必要时|定期|动态|及时|尽快|尽早|按时|立即|急查|急行|即刻|早日)"
)
_CONSULTATION_LEADING_VERB_RE = re.compile(
    r"^(?:建议|可|请|考虑|予以|给予|予|加用|使用|应用|口服|静脉|静推|静滴|完善|复查|查|行|做|进行|接受|继续|维持|该|此|上述|相关|进一步|再)+"
)
_CONSULTATION_NON_WORD_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_CONSULTATION_GENERIC_MEASURE_RE = re.compile(r"^(?:检查|治疗|操作|处理|手术治疗)+$")

_DEATH_RECORD_SINGLETON_RULES: frozenset[str] = frozenset(
    {"LX0609-04-02-06", "LX0609-04-02-08", "LX0609-04-02-09"}
)
_DEATH_RECORD_SINGLETON_EVENT_KEY = "same_visit_singleton_death_record"

# 已知独立临床缺陷对：除非双方显式携带完全一致的非空 actual_defect_key，绝不自动合并
_KNOWN_DISTINCT_DEFECT_PAIRS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"LX0609-04-02-06", "LX0609-09-02-01"}),
        frozenset({"LX0609-06-01-01", "LX0609-06-01-04"}),
        frozenset({"LX0609-06-01-01", "LX0609-06-01-05"}),
    }
)
# 兼容历史命名别名
_FORBIDDEN_MERGE_PAIRS = _KNOWN_DISTINCT_DEFECT_PAIRS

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
    return frozenset({rule_a, rule_b}) in _KNOWN_DISTINCT_DEFECT_PAIRS


def _can_merge_as_same_defect(
    rule_a: str,
    meta_a: Mapping[str, Any],
    rule_b: str,
    meta_b: Mapping[str, Any],
) -> bool:
    """校验双方是否确实属于同一个实际缺陷。

    - 若双方均携带显式 defect_key / actual_defect_key / defect_type 且不一致，绝不合并；
    - 若双方属已知独立缺陷对（如 06-01-01 vs 06-01-04、04-02-06 vs 09-02-01），
      除非双方均显式具备完全一致的非空 actual_defect_key，否则绝不自动合并。
    """
    if meta_a.get("independent_defect") or meta_b.get("independent_defect"):
        return False

    actual_a = str(meta_a.get("actual_defect_key") or "").strip()
    actual_b = str(meta_b.get("actual_defect_key") or "").strip()
    if actual_a and actual_b and actual_a != actual_b:
        return False

    dkey_a = str(meta_a.get("defect_key") or "").strip()
    dkey_b = str(meta_b.get("defect_key") or "").strip()
    if dkey_a and dkey_b and dkey_a != dkey_b:
        return False

    dtype_a = str(meta_a.get("defect_type") or "").strip()
    dtype_b = str(meta_b.get("defect_type") or "").strip()
    if dtype_a and dtype_b and dtype_a != dtype_b:
        return False

    if _is_forbidden_merge_pair(rule_a, rule_b):
        return bool(actual_a and actual_b and actual_a == actual_b)

    # B1 转科口径硬边界：10-02-01（时限）已书写但超 24h（threshold_exceeded）绝不被 10-02-02（存在性缺失）免扣。
    if frozenset({rule_a, rule_b}) == {"LX0609-10-02-01", "LX0609-10-02-02"}:
        meta_01 = meta_a if rule_a == "LX0609-10-02-01" else meta_b
        ekey_01 = str(meta_01.get("effective_event_key") or "").strip()
        if ekey_01.endswith(":late"):
            return False
        if (
            str(meta_01.get("reason_code") or "").strip().lower() == "threshold_exceeded"
            and not ekey_01.endswith(":missing")
        ):
            return False

    return True


def _normalize_consultation_dedup_key(rule_id: str, token: str) -> str:
    """Z02 兼容回退：对 03-01-04/03-01-05 带事件前缀的可读措施键剥离纯时间修饰词（如明晨/今日/明天），
    同时严格保留会诊事件前缀与临床措施核心，绝不合并不同会诊或不同建议。
    """
    if rule_id not in _CONSULTATION_DEDUP_RULES or ":" not in token:
        return token
    prefix, measure = token.rsplit(":", 1)
    if not prefix or not measure or _CONSULTATION_HASHED_MEASURE_RE.fullmatch(measure):
        return token
    cleaned = _CONSULTATION_NON_WORD_RE.sub("", measure.strip())
    if not cleaned:
        return token
    stripped = _CONSULTATION_LEADING_VERB_RE.sub("", cleaned)
    stripped = _CONSULTATION_TEMPORAL_MODIFIER_RE.sub("", stripped)
    stripped = _CONSULTATION_LEADING_VERB_RE.sub("", stripped)
    if len(stripped) < 2 or _CONSULTATION_GENERIC_MEASURE_RE.fullmatch(stripped):
        return token
    return f"{prefix}:{stripped.upper()}"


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
        "consultation_defect_key",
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


def _extract_non_compliant_event_result_keys(
    sources: Sequence[Mapping[str, Any]],
    *,
    top_key: str,
) -> tuple[str, ...]:
    """X11 逐事件键回退：当多事件规则未显式提供 dedup_event_keys 时，从 event_results 提取全部实际违规事件键。

    仅在至少存在 2 个事件明细且能取得可靠事件标识（每事件自带可靠键，或顶层已存在可靠事件键证明非未证实身份）时生效，
    绝不为无可靠事件标识的条目伪造槽位键。
    """
    for src in sources:
        event_results = src.get("event_results")
        if not isinstance(event_results, (list, tuple)) or len(event_results) < 2:
            continue
        non_compliant_entries = [
            ev
            for ev in event_results
            if isinstance(ev, Mapping)
            and str(ev.get("event_status") or ev.get("status") or "").strip().lower()
            in {"non_compliant", "failed"}
        ]
        if not non_compliant_entries:
            continue
        derived: list[str] = []
        all_identifiable = True
        for ev in non_compliant_entries:
            ev_key = _extract_reliable_event_key([ev])
            if not ev_key and top_key:
                ev_pos = ev.get("event_position")
                ev_time = _norm_event_token(
                    ev.get("report_time") or ev.get("order_time") or ev.get("transfer_order_time")
                )
                if type(ev_pos) is int and ev_pos >= 1:
                    ev_key = f"event_pos:{ev_pos}|time:{ev_time}" if ev_time else f"event_pos:{ev_pos}"
            if not ev_key:
                all_identifiable = False
                break
            if ev_key not in derived:
                derived.append(ev_key)
        if all_identifiable and derived:
            return tuple(sorted(derived))
    return ()


def _extract_reliable_event_keys(
    sources: Sequence[Mapping[str, Any]],
    *,
    rule_id: str = "",
) -> tuple[str, ...]:
    """提取同规则单条结果承载的多个可靠事件/缺陷槽位键（如 03-01-04/05、06-01-04/05、10-02-01/02 的逐事件键）。"""
    collected: list[str] = []
    for key in ("dedup_event_keys", "event_keys"):
        for src in sources:
            raw_list = src.get(key)
            if isinstance(raw_list, (list, tuple)):
                for raw_val in raw_list:
                    token = _norm_event_token(raw_val)
                    if token:
                        token = _normalize_consultation_dedup_key(rule_id, token)
                        if token not in collected:
                            collected.append(token)
        if collected:
            return tuple(sorted(collected))
    single = _extract_reliable_event_key(sources)
    multi_from_events = _extract_non_compliant_event_result_keys(sources, top_key=single)
    if multi_from_events:
        return multi_from_events
    if single:
        return (_normalize_consultation_dedup_key(rule_id, single),)
    return ()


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
    event_keys = _extract_reliable_event_keys(sources, rule_id=rule_id)
    event_key = event_keys[0] if event_keys else ""
    independent_defect = _first_bool("independent_defect") is True
    effective_event_keys: tuple[str, ...] = event_keys
    if (
        not effective_event_keys
        and not independent_defect
        and rule_id in _DEATH_RECORD_SINGLETON_RULES
    ):
        effective_event_keys = (_DEATH_RECORD_SINGLETON_EVENT_KEY,)
    effective_event_key = effective_event_keys[0] if effective_event_keys else ""

    return {
        "rule_id": rule_id,
        "reason_code": _first_str("reason_code").lower(),
        "dedup_group_key": _first_str("dedup_group_key"),
        "linked_primary_rule_id": _norm_rule_id(
            _first_str("linked_primary_rule_id", "primary_defect_rule_id", "dedup_primary_rule_id")
        ),
        "is_deduction_counted": _first_bool("is_deduction_counted"),
        "linked_defect_note": _first_str("linked_defect_note", "deduction_suppression_note"),
        "event_key": event_key,
        "effective_event_key": effective_event_key,
        "effective_event_keys": effective_event_keys if effective_event_keys else ("",),
        "independent_defect": independent_defect,
        "actual_defect_key": _norm_event_token(_first_str("actual_defect_key")),
        "defect_key": _norm_event_token(_first_str("defect_key")),
        "defect_type": _norm_event_token(_first_str("defect_type")),
    }


def _merge_slot_meta(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    """顺序无关地合并同 (rule_id, effective_event_key) 槽位元数据。"""
    for str_key in (
        "reason_code",
        "dedup_group_key",
        "linked_primary_rule_id",
        "linked_defect_note",
        "event_key",
        "actual_defect_key",
        "defect_key",
        "defect_type",
    ):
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
    groups: Mapping[str, Mapping[str, Any]] | None = None,
    institute_id: str = "",
    department_name: str = "",
) -> dict[str, Any]:
    """确定性、顺序无关的事件级跨规则防重复扣分解析。

    仅在同时满足五重必要条件时允许自动免重复扣分：
      1) 同一次事件身份可靠（双方均具备非空且完全一致的可靠事件标识，含死亡文书同住院唯一特例）；
      2) 确实属于同一个实际缺陷（独立缺陷规则或显式不同 defect_key/defect_type 绝不自动合并）；
      3) 主责违规已经正式确认（is_confirmed_issue is True）；
      4) 若存在评分标准，主责规则启用、已配置且符合本次评分范围；
      5) 若存在评分标准，主责规则未被免扣且实际承担评分责任（deduction > 0 或 is_veto，且所属组 max_deduction 未设为 0）。

    当事件标识单侧或双侧缺失时，绝不静默免扣（即使携带 linked_primary_rule_id 或 is_deduction_counted=False），
    保留各自独立扣分并标注 `dedup_evidence_status="event_identity_unproven"`。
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
        for ekey in meta["effective_event_keys"]:
            slot_key = (rule_id, ekey)
            slot_meta = {**meta, "event_key": ekey if ekey != _DEATH_RECORD_SINGLETON_EVENT_KEY else "", "effective_event_key": ekey}
            if slot_key not in slots:
                slots[slot_key] = slot_meta
            else:
                _merge_slot_meta(slots[slot_key], slot_meta)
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
    norm_inst = str(institute_id or "").strip()
    norm_dept = str(department_name or "").strip()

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

    def _primary_bears_scoring_responsibility(rid: str) -> bool:
        """校验条件 ④ 与 ⑤：当传入评分标准时，主责规则必须启用、在范围内且实际承担扣分或单否责任。"""
        if configured is None:
            return True
        cfg = configured.get(rid)
        if not isinstance(cfg, Mapping):
            return False
        if not cfg.get("enabled", True):
            return False
        try:
            if not _in_scope(cfg, institute_id=norm_inst, department_name=norm_dept):
                return False
        except ScoringScopeContextUnavailable:
            return False
        is_veto = bool(cfg.get("is_veto"))
        try:
            deduction_val = _decimal(cfg.get("deduction", 0))
        except Exception:
            return False
        if not is_veto and deduction_val <= Decimal("0"):
            return False
        if not is_veto and groups is not None:
            group_name = str(cfg.get("group_name") or "")
            grp = groups.get(group_name)
            if isinstance(grp, Mapping) and grp.get("max_deduction") is not None:
                try:
                    if _decimal(grp["max_deduction"]) <= Decimal("0"):
                        return False
                except Exception:
                    return False
        return True

    # 1. 显式 linked_primary_rule_id：仅当主责满足五重条件（含可靠一致 event_key 且主责本身未被免扣）时生效
    # 先收集候选同事件显式边，确保顺序无关：若主责槽位自身亦指向另一个合格主责（将被免扣），
    # 则它不能作为其他规则的免扣主责。
    candidate_explicit_links: dict[tuple[str, str], tuple[tuple[str, str], str]] = {}
    for slot_key in sorted(slots):
        rule_id, ekey = slot_key
        meta = slots[slot_key]
        if meta["independent_defect"] or meta["is_deduction_counted"] is True:
            continue
        primary = meta["linked_primary_rule_id"]
        if not primary or primary == rule_id:
            continue
        primary_ekeys = confirmed_by_rule.get(primary)
        if not primary_ekeys:
            continue
        if not _primary_bears_scoring_responsibility(primary):
            continue
        if ekey:
            primary_slot = (primary, ekey)
            if primary_slot in slots and _can_merge_as_same_defect(
                rule_id, meta, primary, slots[primary_slot]
            ):
                candidate_explicit_links[slot_key] = (primary_slot, primary)
            elif "" in primary_ekeys:
                if _can_merge_as_same_defect(rule_id, meta, primary, slots[(primary, "")]):
                    _record_unproven(
                        slot_key,
                        candidate_primary_rule_id=primary,
                        dedup_group_key=meta["dedup_group_key"] or f"linked:{primary}",
                    )
        else:
            # 无可靠 event_key 时绝不允许凭 linked_primary_rule_id 或 is_deduction_counted=False 自动免扣
            any_compatible = any(
                _can_merge_as_same_defect(rule_id, meta, primary, slots[(primary, pek)])
                for pek in primary_ekeys
            )
            if any_compatible:
                _record_unproven(
                    slot_key,
                    candidate_primary_rule_id=primary,
                    dedup_group_key=meta["dedup_group_key"] or f"linked:{primary}",
                )

    for slot_key in sorted(candidate_explicit_links):
        primary_slot, primary = candidate_explicit_links[slot_key]
        # 若主责槽位本身也会被其它主责免扣，则不满足条件 ⑤（主责自身未被免扣）
        if primary_slot in candidate_explicit_links:
            continue
        rule_id, ekey = slot_key
        meta = slots[slot_key]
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

    # 2. 显式共享 dedup_group_key：仅当双方均具备非空且完全一致的可靠事件标识、属同一实际缺陷、
    #    且主责实际承担评分责任时合并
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
        eligible_primaries = [
            sk for sk in members if _primary_bears_scoring_responsibility(sk[0])
        ]
        if not eligible_primaries:
            continue
        primary_slot = sorted(
            eligible_primaries,
            key=lambda sk: (
                0 if slots[sk]["is_deduction_counted"] is True else 1,
                0 if sk[0] in _BUILTIN_PRIMARY_SET else 1,
                -_deduction_weight(sk[0]),
                sk[0],
            ),
        )[0]
        primary_rule = primary_slot[0]
        primary_meta = slots[primary_slot]
        for sk in members:
            if sk == primary_slot:
                continue
            if slots[sk]["is_deduction_counted"] is True:
                continue
            if not _can_merge_as_same_defect(sk[0], slots[sk], primary_rule, primary_meta):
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
            compatible_others = [
                other_sk
                for other_sk in members
                if other_sk[0] != sk[0]
                and other_sk not in suppressed_events
                and _primary_bears_scoring_responsibility(other_sk[0])
                and _can_merge_as_same_defect(sk[0], slots[sk], other_sk[0], slots[other_sk])
            ]
            if not compatible_others:
                continue
            if sk[1] == "" or any(other_sk[1] == "" for other_sk in compatible_others):
                other_rules = sorted({other_sk[0] for other_sk in compatible_others})
                _record_unproven(
                    sk,
                    candidate_primary_rule_id=other_rules[0],
                    dedup_group_key=gkey,
                )

    # 3. 内置确定性同缺陷因果组兜底防重：仅当双方具备非空且完全一致的可靠事件标识、
    #    无显式缺陷冲突、且主责实际承担评分责任（含死亡记录同住院唯一特例）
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
        primary_ekeys = confirmed_by_rule.get(primary)
        if not primary_ekeys:
            continue
        if not _primary_bears_scoring_responsibility(primary):
            continue

        if ekey and (primary, ekey) in slots and (primary, ekey) not in suppressed_events:
            primary_meta = slots[(primary, ekey)]
            if (
                meta["dedup_group_key"]
                and primary_meta["dedup_group_key"]
                and meta["dedup_group_key"] != primary_meta["dedup_group_key"]
            ):
                continue
            if not _can_merge_as_same_defect(rule_id, meta, primary, primary_meta):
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
            any_compatible = any(
                _can_merge_as_same_defect(rule_id, meta, primary, slots[(primary, pek)])
                for pek in primary_ekeys
                if (not ekey) or pek == ""
            )
            if any_compatible:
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
    """按具体条目 (rule_id, effective_event_keys) 解析 (免扣说明, 未证实事件身份说明)。

    多槽位条目（如同时包含多个会诊/措施缺陷）仅当全部槽位均被主责规则覆盖免扣时才返回免扣说明，
    存在未覆盖独立缺陷时绝不返回整条免扣说明。
    """
    meta = _extract_linkage_meta(item)
    rule_id = meta["rule_id"]
    if not rule_id:
        return "", ""
    slot_keys = [(rule_id, ek) for ek in meta["effective_event_keys"]]
    suppressed = event_resolution.get("suppressed_events") or {}
    if slot_keys and all(sk in suppressed for sk in slot_keys):
        return str(suppressed[slot_keys[0]].get("suppression_note") or ""), ""
    unproven = event_resolution.get("unproven_events") or {}
    for sk in slot_keys:
        if sk not in suppressed and sk in unproven:
            return "", str(unproven[sk].get("dedup_evidence_note") or "")
    return "", ""


def resolve_cross_rule_deduplication(
    items: Iterable[Mapping[str, Any]],
    *,
    configured: Mapping[str, Mapping[str, Any]] | None = None,
    groups: Mapping[str, Mapping[str, Any]] | None = None,
    institute_id: str = "",
    department_name: str = "",
) -> dict[str, dict[str, Any]]:
    """确定性、顺序无关的跨规则同事件防重复扣分解析（规则级兼容摘要）。

    返回全部确诊事件均被免除重复扣分的关联规则映射：
    `secondary_rule_id -> {linked_primary_rule_id, dedup_group_key, suppression_note, ...}`。
    同一缺陷仅在满足五重条件时由主责规则扣分一次；
    独立临床缺陷（如 06-01-01 vs 06-01-04、04-02-06 vs 09-02-01）与缺失事件标识的候选项绝不误合并。
    """
    return resolve_event_level_deduplication(
        items,
        configured=configured,
        groups=groups,
        institute_id=institute_id,
        department_name=department_name,
    )["fully_suppressed_rules"]


def _format_score_number(score: Decimal | float) -> str:
    dec = _decimal(score)
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec.normalize(), "f")


@lru_cache(maxsize=1)
def _luxian_0609_non_formal_rule_sets() -> tuple[frozenset[str], frozenset[str]]:
    """从总表读取 LX0609 暂停规则集合与仅验收规则集合（用于 SC02 分母净化）。"""
    from .luxian_0609.phase_scope import (
        get_luxian_0609_acceptance_only_rule_ids,
        load_luxian_0609_phase_scope,
    )

    paused_phase_rules = frozenset(
        entry.rule_id
        for entry in load_luxian_0609_phase_scope()
        if entry.phase_status != "phase_1_target"
    )
    acceptance_only_rules = get_luxian_0609_acceptance_only_rule_ids()
    return paused_phase_rules, acceptance_only_rules


def _is_frozen_paused_placeholder_item(
    raw: Mapping[str, Any],
    rule_id: str,
    paused_phase_rules: frozenset[str],
    explicit_paused_rules: frozenset[str] = frozenset(),
) -> bool:
    """识别默认交付中冻结的暂停占位条目（绝不把正式启用规则的真实 not_executed 当作暂停占位）。"""
    raw_status = str(raw.get("status") or raw.get("result_status") or "").strip().lower()
    reason_code = str(raw.get("reason_code") or "").strip().lower()
    if raw_status != "not_executed" or reason_code != "policy_definition_pending":
        return False
    meta = raw.get("metadata")
    exec_source = (
        str(meta.get("execution_source") or "").strip().lower()
        if isinstance(meta, Mapping)
        else ""
    )
    return (
        rule_id in paused_phase_rules
        or rule_id in explicit_paused_rules
        or exec_source == "lx0609_phase_gate"
    )


def evaluate_coverage_and_grade_protection(
    items: Iterable[Mapping[str, Any]],
    standard: Mapping[str, Any] | None = None,
    *,
    institute_id: str = "",
    department_name: str = "",
    included_rule_ids: Iterable[str] | None = None,
    paused_rule_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """按 #15 B、R3-04 与 SC02 计算可评价覆盖率及暂不出具最终等级保护条件。

    覆盖率公式（严禁静默从分母剔除正式启用规则的缺失结果或真实 not_executed；
    同时冻结暂停占位规则与仅验收规则绝不得进入正式评级分母）：
        evaluable_denominator = len(formal_included_rules) - confirmed_not_applicable_count
        evaluable_coverage = (compliant_count + non_compliant_count) / evaluable_denominator
    仅已确认不适用（S03）从分母扣除；S04/S05/S06/S07/未返回结果/正式规则 not_executed 全部保留在分母。
    分母为 0 时绝对不得输出 100% 覆盖率或正式等级（输出 0.0 / 暂未评级）。
    满足以下任一条件即 grade_withheld=True：
      1) evaluable_coverage < 0.80（或分母为 0）
      2) 存在正式纳入评价规则未返回结果（missing_included_results）
      3) 无法可靠确定正式评价范围（evaluation_scope_unknown）
      4) 存在正式纳入范围内的关键/否决规则未完成明确评价（S01/S02/S03）
      5) 存在任意 technical_failure > 0
    """
    from .luxian_0609.customer_renderer import project_seven_state_status

    norm_inst = str(institute_id or "").strip()
    norm_dept = str(department_name or "").strip()
    paused_phase_rules, acceptance_only_rules = _luxian_0609_non_formal_rule_sets()
    explicit_paused_rules = frozenset(
        _norm_rule_id(rid) for rid in (paused_rule_ids or ()) if _norm_rule_id(rid)
    )

    # 同一规则去重（若同 rule_id 重复出现，按更保守优先级合并，保证顺序无关；
    # not_executed (None) 优先级高于 S01/S03，避免未完成项被局部合规掩盖）
    state_priority = {
        "S07": 70,
        "S02": 60,
        "S05": 50,
        "S04": 40,
        "S06": 30,
        None: 25,
        "S01": 20,
        "S03": 10,
    }
    by_rule: dict[str, dict[str, Any]] = {}
    rule_all_codes: dict[str, set[str | None]] = {}
    rule_all_paused_placeholders: dict[str, bool] = {}
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        rule_id = _norm_rule_id(raw.get("rule_id") or raw.get("rule_code") or raw.get("qc_point_id"))
        if not rule_id:
            continue
        is_placeholder = _is_frozen_paused_placeholder_item(
            raw, rule_id, paused_phase_rules, explicit_paused_rules
        )
        if rule_id not in rule_all_paused_placeholders:
            rule_all_paused_placeholders[rule_id] = is_placeholder
        else:
            rule_all_paused_placeholders[rule_id] = (
                rule_all_paused_placeholders[rule_id] and is_placeholder
            )
        projected = project_seven_state_status(raw)
        rule_all_codes.setdefault(rule_id, set()).add(projected["business_status_code"])
        existing = by_rule.get(rule_id)
        if existing is None or state_priority.get(projected["business_status_code"], 0) > state_priority.get(
            existing["business_status_code"], 0
        ):
            by_rule[rule_id] = projected

    # 仅在条目确实全部为冻结暂停占位时排除；若历史任务真实执行了该规则（非占位）则原样保留。
    paused_placeholder_rules: set[str] = {
        rid for rid, all_placeholder in rule_all_paused_placeholders.items() if all_placeholder
    }
    for rid in explicit_paused_rules:
        if rid not in by_rule or rule_all_paused_placeholders.get(rid, False):
            paused_placeholder_rules.add(rid)

    configured_by_rule: dict[str, Mapping[str, Any]] = {}
    has_standard_items = False
    if isinstance(standard, Mapping):
        raw_std_items = standard.get("items")
        if isinstance(raw_std_items, Sequence) and not isinstance(raw_std_items, (str, bytes)):
            for cfg in raw_std_items:
                if not isinstance(cfg, Mapping):
                    continue
                rid = _norm_rule_id(cfg.get("rule_id"))
                if rid:
                    configured_by_rule[rid] = cfg
                    has_standard_items = True

    def _is_excluded_by_standard(rid: str) -> bool:
        cfg = configured_by_rule.get(rid)
        if cfg is None:
            return False
        if not cfg.get("enabled", True):
            return True
        try:
            return not _in_scope(cfg, institute_id=norm_inst, department_name=norm_dept)
        except ScoringScopeContextUnavailable:
            return False

    explicit_included: set[str] = set()
    if included_rule_ids is not None:
        for raw_rid in included_rule_ids:
            rid = _norm_rule_id(raw_rid)
            if rid:
                explicit_included.add(rid)

    # 三重优先级确定正式纳入评价唯一规则集合 formal_included_rules
    if explicit_included:
        evaluation_scope_status = "explicit_included"
        formal_included_rules: set[str] = {
            rid for rid in explicit_included if not _is_excluded_by_standard(rid)
        }
    elif has_standard_items:
        evaluation_scope_status = "standard_configured"
        formal_included_rules = {
            rid for rid in configured_by_rule if not _is_excluded_by_standard(rid)
        }
        for rid in by_rule:
            if not _is_excluded_by_standard(rid):
                formal_included_rules.add(rid)
    else:
        evaluation_scope_status = "unknown"
        formal_included_rules = set(by_rule.keys())

    # SC02：冻结暂停规则占位与仅验收规则绝不得进入正式评级分母或关键规则未评清单
    formal_included_rules -= paused_placeholder_rules
    formal_included_rules -= acceptance_only_rules

    seven_state_counts: dict[str, int] = {
        "S01": 0,
        "S02": 0,
        "S03": 0,
        "S04": 0,
        "S05": 0,
        "S06": 0,
        "S07": 0,
    }
    missing_result_rule_ids: list[str] = []
    not_executed_count = 0
    for rid in sorted(formal_included_rules):
        proj = by_rule.get(rid)
        if proj is None:
            missing_result_rule_ids.append(rid)
            continue
        code = proj["business_status_code"]
        if code in seven_state_counts:
            seven_state_counts[code] += 1
        else:
            not_executed_count += 1

    formal_included_count = len(formal_included_rules)
    missing_result_count = len(missing_result_rule_ids)
    total_included = formal_included_count
    not_executed_excluded = 0
    compliant_count = seven_state_counts["S01"]
    non_compliant_count = seven_state_counts["S02"]
    confirmed_not_applicable_count = seven_state_counts["S03"]
    insufficient_data_count = seven_state_counts["S04"]
    manual_review_count = seven_state_counts["S05"]
    evaluation_pending_count = seven_state_counts["S06"]
    technical_failure_count = seven_state_counts["S07"]

    evaluable_numerator = compliant_count + non_compliant_count
    evaluable_denominator = formal_included_count - confirmed_not_applicable_count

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

    if missing_result_count > 0:
        withheld_reasons.append("missing_included_results")

    if evaluation_scope_status == "unknown":
        withheld_reasons.append("evaluation_scope_unknown")

    # 仅读取现有正式评分标准中配置且属于本次正式纳入范围的关键/否决规则（is_veto / is_critical），
    # 绝不自行发明名单
    formal_critical_rules: list[str] = []
    has_any_configured_critical = False
    for rid, cfg in configured_by_rule.items():
        if not cfg.get("enabled", True):
            continue
        if not (cfg.get("is_veto") is True or cfg.get("is_critical") is True):
            continue
        has_any_configured_critical = True
        if rid in formal_included_rules and rid not in formal_critical_rules:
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
    elif has_any_configured_critical:
        critical_rule_config_status = "configured"
        critical_rule_config_gap = None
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
    if missing_result_count > 0:
        summary_parts.append(f"{missing_result_count}项规则结果缺失")
    if not_executed_count > 0:
        summary_parts.append(f"{not_executed_count}项未执行")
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
    if evaluation_scope_status == "unknown":
        summary_parts.append("正式纳入评价范围未知")
    coverage_summary = "，".join(summary_parts)

    return {
        "total_included": total_included,
        "formal_included_count": formal_included_count,
        "missing_result_count": missing_result_count,
        "missing_result_rule_ids": missing_result_rule_ids,
        "not_executed_count": not_executed_count,
        "not_executed_excluded": not_executed_excluded,
        "evaluation_scope_status": evaluation_scope_status,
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
    included_rule_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """纯函数计分。同一条目集合配同一标准，结果恒定（与条目顺序无关）。

    返回 {score, grade, veto_hit, deductions, group_deductions, unscored_rule_ids, base_score,
    standard_id, standard_updated_at, ...}。扣分与未配置规则按 rule_id 去重。
    """
    item_list = list(items)
    configured = {
        str(item["rule_id"]).strip().upper(): item
        for item in standard.get("items") or []
    }
    groups = {str(group["group_name"]): group for group in standard.get("groups") or []}

    event_dedup = resolve_event_level_deduplication(
        item_list,
        configured=configured,
        groups=groups,
        institute_id=institute_id,
        department_name=department_name,
    )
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
        included_rule_ids=included_rule_ids,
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
        "formal_included_count": coverage["formal_included_count"],
        "missing_result_count": coverage["missing_result_count"],
        "missing_result_rule_ids": coverage["missing_result_rule_ids"],
        "not_executed_count": coverage["not_executed_count"],
        "evaluation_scope_status": coverage["evaluation_scope_status"],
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
