"""按问题组织查房候选。只合并展示同类证据，不推断诊断或改写源结果。"""
from __future__ import annotations

import re
from collections import defaultdict

from .facts import _ABNORMAL, highlighted
from .sources import Row

# 只对明确的指标名聚合。同一组每项保留原标识、可比前值及对应来源。
_PANELS = {
    "血气": r"pH$|氧分压|二氧化碳分压|碳酸氢根|碱剩余|氧饱和度|pCO2$|pO2$",
    "电解质": r"^(?:血清|血)?(?:钾|钠|氯|钙|镁)(?:测定)?$",
    "炎症指标": r"反应蛋白|^CRP$|降钙素原|^白细胞计数$|中性粒细胞",
    "肾功能": r"^(?:血清|血)?(?:肌酐|尿素氮?|胱抑素C)(?:测定)?$",
    "血常规": r"^(?:血红蛋白(?:测定|浓度)?|HGB|HB|血小板计数|PLT|红细胞计数|RBC|红细胞比容|HCT)$",
    "肝功能": r"转氨酶|氨基转移酶|胆红素|^白蛋白测定$",
    "凝血": r"凝血酶时间|凝血酶原|纤维蛋白原|二聚体",
}


_CORE_PANEL_ITEM = re.compile(
    r"^(?:血红蛋白(?:测定|浓度)?|HGB|HB|血小板计数|PLT|肌酐|血清钾|血钾|钾测定|氧分压|pO2|pH|降钙素原|C?反应蛋白|CRP)$",
    re.I,
)


_PANEL_ORDER = {title: i for i, title in enumerate(_PANELS)}
_CONSUMABLE_ORDER = re.compile(
    r"收费|加收|床位费|空调费|降温费|材料费|护理费|无费用|一次性使用|"
    r"采血器|采血管|真空采血|注射器|输液器|留置针|敷贴|棉签|纱布|引流袋|尿袋|电极片|吸氧管|雾化器|针头|耗材"
)
_BLOOD_PREP = re.compile(r"备血|交叉配血|交叉合血|合血|血型鉴定|血型复查|ABO血型|Rh血型|不规则抗体|输血前")


def _fact_time(fact: Row) -> str:
    return fact["sources"][0]["time"] if fact.get("sources") else ""


def _stable_desc(items: list[Row]) -> list[Row]:
    """截断前按时间倒序、异常/变化优先、规范正文升序稳定排列。"""
    return sorted(
        sorted(items, key=lambda f: (not highlighted(f), not bool(f.get("delta")), f["kind"], f["text"])),
        key=_fact_time,
        reverse=True,
    )
def _panel_item_rank(fact: Row) -> tuple:
    name = fact["text"].split()[0].lstrip("*")
    return (
        not _CORE_PANEL_ITEM.search(name),
        not highlighted(fact),
        not bool(fact.get("delta")),
        fact["text"],
    )
def _panel(fact: Row) -> str:
    name = fact["text"].split()[0].lstrip("*")
    return next((title for title, pattern in _PANELS.items() if re.search(pattern, name, re.I)), "")


def _group(title: str, batch: list[Row]) -> Row:
    if len(batch) == 1:
        return batch[0]
    parts, sources = [], []
    multiple_times = len({f["sources"][0]["time"] for f in batch}) > 1
    for fact in batch:
        current, *previous = fact["sources"]
        sources.append(current)
        line = fact["text"] + " " + fact.get("flag", "")
        if multiple_times:
            line = current["time"][11:16] + " " + line
        if fact.get("previous"):
            line += f"（前值 {fact['previous']}）"
            sources.extend(dict(s, title="前值") for s in previous)
        parts.append(line.strip())
    item = dict(kind="检验", text=title + " · " + "；".join(parts), sources=sources)
    flag = next((f["flag"] for f in batch if f.get("flag") in _ABNORMAL), "")
    if flag:
        item["flag"] = flag
    if any(f.get("notable") for f in batch):
        item["notable"] = True
    return item


def _labs(facts: list[Row]) -> list[Row]:
    groups = defaultdict(list)
    others = []
    for f in facts:
        title = _panel(f)
        if not title:
            others.append(f)
            continue
        # 同日不同批次保留各自时间，跨日不拼成同一份报告。
        groups[title, f["sources"][0]["time"][:10]].append(f)
    ordered_groups = sorted(
        groups.items(),
        key=lambda kv: (
            max(_fact_time(f) for f in kv[1]),
            -_PANEL_ORDER.get(kv[0][0], 99),
        ),
        reverse=True,
    )
    result, seen = [], set()
    # 每个问题先给最新批次一个名额，最多四项，原始明细仍在事实区。
    for (title, _), batch in ordered_groups:
        if title in seen:
            continue
        seen.add(title)
        # 同一时点先保留不同项目，核心指标（如血红蛋白、血小板、肌酐）优先于伴随指标。
        unique = list({f["text"]: f for f in sorted(batch, key=_fact_time)}.values())
        unique.sort(key=_panel_item_rank)
        result.append(_group(title, unique[:4]))
    return result + _stable_desc(others)[:6]


def _same_source(fact: Row) -> tuple:
    s = fact["sources"][0]
    return s["table"], s["document_id"], s["time"]


def candidates(data: Row) -> list[Row]:
    buckets = defaultdict(list)
    for f in data["facts"]:
        if not f.get("superseded") and not f.get("background_only"):
            buckets[f["kind"]].append(f)

    labs = _stable_desc(buckets["检验"])
    notable = _stable_desc([f for f in labs if f.get("notable") and not _BLOOD_PREP.search(f["text"])])
    abnormal = [f for f in labs if highlighted(f) and not f.get("notable")]
    consults = _stable_desc(buckets["会诊"])[:5]
    records = _stable_desc(buckets["病程转述"] + buckets["护理记录"])
    reports = _stable_desc(buckets["病理"] + buckets["检查"])
    urgent = _stable_desc(buckets["危急值"] + buckets["抢救记录"])
    # 只跟随版本中可见的会诊，防止滚动时间窗移动导致同一缓存编号指向不同证据。
    current_consults = {_same_source(f) for f in buckets["会诊"]}
    tasks = [f for f in data["tasks"] if (
        f["sources"][0]["table"] != "consultation_record"
        or _same_source(f) in current_consults
    )]
    # 耗材保留在事实明细中不占候选；备血/配血类医嘱最多留 1 条且后置，防止占满前三位。
    raw_orders = _stable_desc([
        f for f in buckets["药品医嘱"] + buckets["非药品医嘱"]
        if not _CONSUMABLE_ORDER.search(f["text"])
    ])
    clinical_orders = [f for f in raw_orders if not _BLOOD_PREP.search(f["text"])]
    blood_prep_orders = [f for f in raw_orders if _BLOOD_PREP.search(f["text"])][:1]
    orders = clinical_orders[:11] + blood_prep_orders
    # 从全量事实中召回主题证据，仍只向模型发送原有可选来源。成组检验保留前值。
    review = data.get("review", {})
    leads = [item for t in review.get("topics", []) for item in (t["evidence"], t["order"]) if item]
    panels = _labs(abnormal)
    focused = []
    for lead in leads:
        if lead["kind"] == "原文摘录" or (lead not in data["facts"] and lead not in panels):
            continue
        if _CONSUMABLE_ORDER.search(lead["text"]):
            continue
        panel = next((item for item in panels if lead["sources"][0] in item["sources"]
                      and lead["text"] in item["text"]), None)
        if lead["kind"] == "检验" and not highlighted(lead) and not (lead.get("previous") and lead.get("delta")):
            continue
        focused.append(panel or lead)
    pool = (urgent[:5] + notable[:5] + tasks[:6] + focused + panels + consults
            + reports[:9] + records[:6])
    seen, documents, items = set(), set(), []
    routine = _stable_desc([f for f in labs if not highlighted(f) and not _BLOOD_PREP.search(f["text"])])
    pool.extend(orders[:12])
    pool.extend(routine[:max(0, 8 - len(pool))])
    blood_prep_used = False
    for f in pool:
        key = re.sub(r"\s+", "", f["text"])
        if not key or key in seen:
            continue
        if _BLOOD_PREP.search(f["text"]):
            if blood_prep_used:
                continue
            blood_prep_used = True
        if f["kind"] in ("会诊", "上次交代", "病程转述"):
            doc = _same_source(f)
            if doc[1] and doc in documents:
                continue
            if f["kind"] != "上次交代" or doc[0] == "consultation_record":
                documents.add(doc)
        seen.add(key)
        items.append(f)
        if len(items) == 32:
            break
    return items
