"""查房前要点第二层：统一本地资格判定、血常规可靠批次面板、单项级新旧配对与确定性分层排序（零模型）。"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Sequence

from .model import (
    CBC_METRIC_RANK,
    CORE_LAB_METRICS,
    Fact,
    FocusEntry,
    make_stable_id,
    stamp,
)

# 旧文书转述涉及血常规核心指标的严谨识别（排除否定、计划复查与非本例主体）。
_CBC_NARRATIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("HGB", re.compile(r"(?<!平均红细胞)(?<!平均)(?<!糖化)(?<!游离)(?<!高铁)(?<!碳氧)血红蛋白(?!量|含量)|\bHGB\b", re.I)),
    ("PLT", re.compile(r"(?<!平均)血小板(?!比容|压积|分布宽度|平均体积)|\bPLT\b", re.I)),
    ("WBC", re.compile(r"白细胞计数|\bWBC\b", re.I)),
    ("RBC", re.compile(r"红细胞计数|\bRBC\b", re.I)),
)
_NARRATIVE_NEGATED = re.compile(r"未见|无明显|否认|排除|未提示|正常范围")
_NARRATIVE_PLAN_ONLY = re.compile(r"(?:明日|明晨|择期|拟|建议|计划|必要时|嘱|需)[^，,。；;]{0,8}(?:复查|复测|完善)")
_OTHER_SUBJECT = re.compile(r"家属|供血者|献血者|对照组|母体|胎儿")

_NARRATIVE_KINDS = frozenset({"会诊", "病程转述", "护理记录"})
_CLINICAL_REPORT_KINDS = frozenset({"检查", "病理"})


@dataclass(frozen=True)
class LocalRanking:
    """零模型版本 B 的完整本地排序结果，同时作为可选重排 C 的硬边界输入。"""

    all_eligible: tuple[FocusEntry, ...]
    tiers: tuple[int, ...]
    selected: tuple[FocusEntry, ...]
    total_eligible: int
    remaining_count: int
    remaining_critical_count: int


def _lab_member_eligible(fact: Fact) -> bool:
    """严格区分可比较、有变化与异常：连续相同正常检验不自动进入重点。"""
    if fact.kind != "检验" or fact.superseded or fact.background_only:
        return False
    if fact.is_abnormal or fact.is_notable:
        return True
    # 明确规则：当前恢复正常但前值异常且数值有变化，允许进入重点核对。
    if fact.is_recovered_from_abnormal:
        return True
    return False


def build_cbc_entries(facts: Sequence[Fact]) -> list[FocusEntry]:
    """按可靠报告批次（batch_id）装配血常规核心面板，不按“同日”盲拼，完整保留每个成员。"""
    batches: dict[str, list[Fact]] = defaultdict(list)
    for fact in facts:
        if fact.kind != "检验" or fact.panel_key != "cbc":
            continue
        if not _lab_member_eligible(fact):
            continue
        batches[fact.batch_id or f"single:{fact.fact_id}"].append(fact)

    if not batches:
        return []

    ordered_batches = sorted(
        batches.items(),
        key=lambda kv: (
            max(f.event_time for f in kv[1]),
            any(f.metric == "HGB" for f in kv[1]),
            any(f.is_abnormal for f in kv[1]),
            kv[0],
        ),
        reverse=True,
    )

    # 按可靠批次分别组装：不同批次各自保留有效未替代成员，不因存在另一批检验而静默丢弃。
    entries: list[FocusEntry] = []
    for batch_id, raw_members in ordered_batches:
        deduped: list[Fact] = []
        seen_sig: set[tuple[str, str, str, str, str]] = set()
        for member in sorted(
            raw_members,
            key=lambda f: (
                CBC_METRIC_RANK.get(f.metric, 99),
                not f.is_abnormal,
                not f.has_change,
                -f.event_time.timestamp(),
                f.value_raw,
                f.fact_id,
            ),
        ):
            sig = (member.metric, member.value_raw, member.unit, member.flag, stamp(member.event_time))
            if sig in seen_sig:
                continue
            seen_sig.add(sig)
            deduped.append(member)
        if not deduped:
            continue
        if len(deduped) == 1:
            only = deduped[0]
            entries.append(FocusEntry(entry_id=only.fact_id, entry_kind="single", title="", members=(only,)))
        else:
            members = tuple(deduped)
            entries.append(
                FocusEntry(
                    entry_id=make_stable_id("panel-cbc", batch_id, [m.fact_id for m in members]),
                    entry_kind="lab_panel",
                    title="血常规",
                    members=members,
                )
            )
    return entries


def _mentioned_cbc_metrics(fact: Fact) -> list[str]:
    """检查旧文书是否包含针对本例患者的明确血常规指标临床描述（排除否定/计划复查/其他主体）。"""
    if fact.kind not in _NARRATIVE_KINDS:
        return []
    text = fact.local_text
    if not text or _OTHER_SUBJECT.search(text):
        return []
    found: list[str] = []
    for clause in re.split(r"[。；;\n]", text):
        clause = clause.strip()
        if not clause or _NARRATIVE_NEGATED.search(clause) or _NARRATIVE_PLAN_ONLY.search(clause):
            continue
        for metric, pattern in _CBC_NARRATIVE_PATTERNS:
            if metric not in found and pattern.search(clause):
                found.append(metric)
    return found


def _build_paired_and_cbc_entries(
    facts: Sequence[Fact],
) -> tuple[list[FocusEntry], set[str], set[str]]:
    """先在单项级建立新旧血常规配对，再组装剩余血常规面板，避免面板与配对重复占席。"""
    cbc_entries = build_cbc_entries(facts)
    # 全部窗口内活跃且合格的血常规单项（按指标找最新可靠检验）
    eligible_cbc_by_metric: dict[str, list[Fact]] = defaultdict(list)
    for fact in facts:
        if fact.kind == "检验" and fact.panel_key == "cbc" and _lab_member_eligible(fact):
            eligible_cbc_by_metric[fact.metric].append(fact)
    for metric in eligible_cbc_by_metric:
        eligible_cbc_by_metric[metric].sort(
            key=lambda f: (f.event_time, f.is_abnormal, f.has_change, f.fact_id),
            reverse=True,
        )

    narratives = [
        f
        for f in facts
        if f.kind in _NARRATIVE_KINDS and not f.superseded and not f.background_only
    ]
    narratives.sort(key=lambda f: (f.event_time, f.fact_id), reverse=True)

    paired_entries: list[FocusEntry] = []
    consumed_lab_ids: set[str] = set()
    consumed_narrative_ids: set[str] = set()

    for narrative in narratives:
        metrics = _mentioned_cbc_metrics(narrative)
        if not metrics:
            continue
        matched_labs: list[Fact] = []
        for metric in metrics:
            candidates = [
                lab
                for lab in eligible_cbc_by_metric.get(metric, ())
                if lab.event_time > narrative.event_time
                and not lab.same_time_conflict
                and lab.fact_id not in consumed_lab_ids
            ]
            if candidates:
                matched_labs.append(candidates[0])
        if not matched_labs:
            continue
        consumed_narrative_ids.add(narrative.fact_id)
        origin_title = narrative.sources[0].title or narrative.kind
        for lab in matched_labs:
            consumed_lab_ids.add(lab.fact_id)
            note = f"较早{origin_title}（{stamp(narrative.event_time)[5:16].replace('T', ' ')}）曾描述相关变化，两处时点不同，请结合最新检验核对。"
            paired_entries.append(
                FocusEntry(
                    entry_id=make_stable_id("paired", lab.fact_id, narrative.fact_id),
                    entry_kind="paired_evidence",
                    title="",
                    members=(lab, narrative),
                    context_note=note,
                )
            )

    # 剩余未被配对消耗的血常规面板成员保留（例如旧文书仅提 HGB 时，同批异常 PLT 不丢失）。
    remaining_cbc_entries: list[FocusEntry] = []
    for entry in cbc_entries:
        leftover = tuple(m for m in entry.members if m.fact_id not in consumed_lab_ids)
        if not leftover:
            continue
        if len(leftover) == 1:
            only = leftover[0]
            remaining_cbc_entries.append(FocusEntry(entry_id=only.fact_id, entry_kind="single", title="", members=(only,)))
        else:
            remaining_cbc_entries.append(
                FocusEntry(
                    entry_id=make_stable_id("panel-cbc-rem", [m.fact_id for m in leftover]),
                    entry_kind="lab_panel",
                    title="血常规",
                    members=leftover,
                )
            )
    return paired_entries + remaining_cbc_entries, consumed_lab_ids, consumed_narrative_ids


def _entry_tier(entry: FocusEntry) -> int | None:
    """统一本地分层：0=危急硬锁，1=高优临床变化，2=明确计划/次级异常，None=不入重点合格集。"""
    if entry.has_critical:
        return 0
    if entry.entry_kind in ("paired_evidence", "lab_panel"):
        return 1
    primary = entry.primary
    if primary.superseded or primary.background_only:
        return None
    if primary.kind == "检验":
        if not _lab_member_eligible(primary):
            return None
        if primary.metric in CORE_LAB_METRICS or primary.is_notable or primary.is_recovered_from_abnormal:
            return 1
        return 2
    if primary.kind in _CLINICAL_REPORT_KINDS or primary.kind in _NARRATIVE_KINDS:
        return 1 if len(primary.local_text.strip()) >= 4 else None
    if primary.kind == "上次交代":
        if len(primary.local_text.strip()) < 4:
            return None
        if primary.plan_modality == "definite":
            return 2
        # 条件性或不确定计划保留在任务区，不升级为高优确定重点。
        return None
    # 医嘱（含耗材与备血）留在事实区与主题卡，不自动填充重点核实区。
    return None


def _entry_sort_key(entry: FocusEntry, tier: int, preferred_topics: frozenset[str]) -> tuple:
    has_change = any(m.has_change or m.is_recovered_from_abnormal for m in entry.members)
    hits_pref = any(bool(m.topics & preferred_topics) for m in entry.members)
    kind_order = {
        "paired_evidence": 0,
        "lab_panel": 1,
        "single": 2,
    }[entry.entry_kind]
    metrics = tuple(m.metric for m in entry.members if m.metric)
    primary = entry.primary
    return (
        tier,
        not has_change,
        not hits_pref,
        kind_order,
        -entry.latest_time.timestamp(),
        primary.kind,
        metrics,
        primary.display_name,
        primary.local_text,
        entry.entry_id,
    )


def rank_local_focus(
    facts: Sequence[Fact],
    tasks: Sequence[Fact],
    *,
    preferred_topics: Sequence[str] = (),
    limit: int = 3,
) -> LocalRanking:
    """零模型版本 B 唯一本地排序入口：先过滤与同题归并，再危急硬锁位与确定性分层。"""
    pref_set = frozenset(preferred_topics)
    cbc_and_paired, consumed_lab_ids, consumed_narrative_ids = _build_paired_and_cbc_entries(facts)

    raw_entries: list[FocusEntry] = list(cbc_and_paired)
    seen_fact_ids: set[str] = set(consumed_lab_ids) | set(consumed_narrative_ids)
    for entry in cbc_and_paired:
        for member in entry.members:
            seen_fact_ids.add(member.fact_id)

    for fact in facts:
        if fact.fact_id in seen_fact_ids or fact.superseded or fact.background_only:
            continue
        if fact.kind == "检验" and fact.panel_key == "cbc":
            # 血常规均已由 build_cbc_entries 处理，不再重复进入单条候选。
            continue
        if fact.kind in ("药品医嘱", "非药品医嘱") and fact.order_category == "consumable":
            continue
        raw_entries.append(FocusEntry(entry_id=fact.fact_id, entry_kind="single", title="", members=(fact,)))
        seen_fact_ids.add(fact.fact_id)

    # 上次交代（确定性未闭环计划）
    seen_consult_docs = {
        (f.sources[0].table, f.sources[0].document_id, stamp(f.event_time))
        for f in facts
        if f.kind == "会诊" and not f.superseded and not f.background_only
    }
    for task in tasks:
        if task.fact_id in seen_fact_ids or task.superseded or task.background_only:
            continue
        origin = task.sources[0]
        if origin.table == "consultation_record" and (origin.table, origin.document_id, stamp(origin.event_time)) not in seen_consult_docs:
            continue
        raw_entries.append(FocusEntry(entry_id=task.fact_id, entry_kind="single", title="", members=(task,)))
        seen_fact_ids.add(task.fact_id)

    # 资格判定、事件去重与备血全局限额 ≤ 1
    eligible_pairs: list[tuple[int, FocusEntry]] = []
    seen_keys: set[str] = set()
    blood_prep_used = False
    for entry in raw_entries:
        tier = _entry_tier(entry)
        if tier is None:
            continue
        if any(m.order_category == "blood_prep" for m in entry.members):
            if blood_prep_used:
                continue
            blood_prep_used = True
        if entry.has_critical:
            # 危急与抢救按独立事件身份去重（表 + 文档号 + 事件时间），避免相同模板正文的不同事件被误合并；
            # 同一文档同时间的重复导入仍只计一次。
            src = entry.primary.sources[0]
            if src.document_id:
                dedup_key = f"critical|{src.table}|{src.document_id}|{stamp(src.event_time)}"
            else:
                compact_text = re.sub(r"\s+", "", entry.primary.local_text)
                dedup_key = f"critical|{src.table}|{stamp(src.event_time)}|{compact_text}"
        else:
            dedup_parts = []
            for m in entry.members:
                compact_text = re.sub(r"\s+", "", m.local_text)
                dedup_parts.append(f"{m.kind}:{m.metric}:{m.display_name}:{m.value_raw}:{compact_text}")
            dedup_key = f"{entry.entry_kind}|{entry.title}|" + "|".join(dedup_parts)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        eligible_pairs.append((tier, entry))

    eligible_pairs.sort(key=lambda pair: _entry_sort_key(pair[1], pair[0], pref_set))
    all_eligible = tuple(entry for _, entry in eligible_pairs)
    tiers = tuple(tier for tier, _ in eligible_pairs)
    selected = all_eligible[:limit]
    total_critical = sum(1 for entry in all_eligible if entry.has_critical)
    selected_critical = sum(1 for entry in selected if entry.has_critical)
    return LocalRanking(
        all_eligible=all_eligible,
        tiers=tiers,
        selected=selected,
        total_eligible=len(all_eligible),
        remaining_count=max(0, len(all_eligible) - len(selected)),
        remaining_critical_count=max(0, total_critical - selected_critical),
    )


def filter_clinical_orders(facts: Sequence[Fact]) -> list[Fact]:
    """统一医嘱过滤（供主题与候选共用）：剔除耗材，备血全局限额 ≤ 1 且置于普通临床医嘱之后。"""
    clinical: list[Fact] = []
    blood_prep: list[Fact] = []
    for fact in facts:
        if fact.kind not in ("药品医嘱", "非药品医嘱") or fact.superseded or fact.background_only:
            continue
        if fact.order_category == "consumable":
            continue
        if fact.order_category == "blood_prep":
            blood_prep.append(fact)
        else:
            clinical.append(fact)
    clinical.sort(key=lambda f: (-f.event_time.timestamp(), f.display_name, f.fact_id))
    blood_prep.sort(key=lambda f: (-f.event_time.timestamp(), f.display_name, f.fact_id))
    return clinical + blood_prep[:1]
