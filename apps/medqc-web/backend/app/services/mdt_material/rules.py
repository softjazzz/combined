"""按 MDT 一期方案 S2 提名用药史与问题的配对，适用性留给成稿及人工核对。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from .anomalies import detect

if TYPE_CHECKING:
    from .snapshot import Snapshot
    from .sources import SourceSet


@dataclass(frozen=True)
class _Rule:
    key: str
    name: str
    drugs: str
    problems: str
    departments: str
    window_days: int | None = None


# 仅以设计配套原型的关键词寻找候选，不输出诊断、因果断言或用药处置指令。
_CHECKPOINT = (
    "卡瑞利珠 帕博利珠 纳武利尤 信迪利 替雷利珠 特瑞普利 度伐利尤 阿替利珠 派安普利 斯鲁利 PD-1 PD-L1"
)
_RULES = (
    _Rule(
        "R01",
        "免疫检查点抑制剂与肺部病变",
        _CHECKPOINT,
        "肺炎 呼吸困难 低氧 间质 磨玻璃 氧饱和度下降",
        "呼吸内科 肿瘤科",
    ),
    _Rule(
        "R02",
        "免疫检查点抑制剂与其他免疫相关问题",
        _CHECKPOINT,
        "甲状腺功能异常 转氨酶升高 肝功能异常 腹泻 结肠炎 心肌炎 肌钙蛋白升高 肾损伤 肌酐升高",
        "肿瘤科",
    ),
    _Rule(
        "R03",
        "抗凝治疗与出血或贫血",
        "利伐沙班 华法林 低分子肝素 依诺肝素 那屈肝素 达肝素 达比加群 阿哌沙班 艾多沙班 肝素钠",
        "出血 黑便 便血 咯血 呕血 血红蛋白下降 贫血 血小板减少",
        "血液科 临床药学",
    ),
    _Rule(
        "R04",
        "抗血小板药与有创操作",
        "阿司匹林 氯吡格雷 替格瑞洛 吲哚布芬 西洛他唑",
        "手术 术前 PKP 穿刺 内镜 介入 气管切开 深静脉置管 置管",
        "心血管内科 麻醉科",
        14,
    ),
    _Rule(
        "R05",
        "糖皮质激素与机会性感染",
        "甲泼尼龙 甲强龙 地塞米松 泼尼松 氢化可的松",
        "真菌 G试验 反复发热 肺孢子 巨细胞病毒 结核",
        "感染科 临床药学",
    ),
    _Rule(
        "R06",
        "肾功能与药物剂量",
        "万古霉素 阿米卡星 庆大霉素 依替米星 美罗培南 亚胺培南 哌拉西林 头孢哌酮 伏立康唑 更昔洛韦 阿昔洛韦 造影剂",
        "肾功能不全 急性肾损伤 AKI 肌酐升高 肌酐升至 肾小球滤过率下降",
        "临床药学 肾病内科",
        3,
    ),
    _Rule(
        "R07",
        "肝性脑病与镇静药",
        "右美托咪定 咪达唑仑 地西泮 艾司唑仑 阿普唑仑 劳拉西泮 丙泊酚",
        "肝性脑病 肝硬化失代偿",
        "消化内科 临床药学",
    ),
)
_NEGATIVE = re.compile(
    r"(?:否认|未见|未用|未予|未使用|未服|无(?!法)|(?<![不未能])排除|家族史)[^，。；;\n]{0,10}$"
)
_HISTORY = re.compile(r"(?:既往|曾有|入院前)[^，。；;\n]{0,10}$")
_PLANNED = re.compile(r"(?:拟|计划|准备|择期|预约)[^，。；;\n]{0,16}$")
_DONE = re.compile(r"(?:已行|今日行|麻醉下行|完成)[^，。；;\n]{0,20}$")


def _pattern(words):
    # 长词优先，避免依诺肝素钠重复命中肝素钠。
    return re.compile("|".join(sorted(words.split(), key=len, reverse=True)), re.I)


_PATTERNS = {r.key: (_pattern(r.drugs), _pattern(r.problems)) for r in _RULES}


def _mentions(pattern, text, *, history):
    for hit in pattern.finditer(text):
        prefix = text[max(0, hit.start() - 30) : hit.start()]
        if _NEGATIVE.search(prefix) or (not history and _HISTORY.search(prefix)):
            continue
        if hit[0].upper() in {"PD-1", "PD-L1"} and re.match(
            r"\s*(?:表达|检测|阳性|阴性|[：:])", text[hit.end() :]
        ):
            continue
        yield hit[0].upper(), prefix


def _candidate(rule, records, orders, stopped, snapshot, availability, *, order_stop_info_available: bool = True):
    drug_rx, problem_rx = _PATTERNS[rule.key]
    cutoff = snapshot.cutoff_time
    ids, problems, mentions, active_confirmed, active_unconfirmed, ended = [], set(), {}, set(), set(), {}
    planned = recent = done = False
    for source_id, when, text in records:
        for name, _ in _mentions(drug_rx, text, history=True):
            mentions[name] = max(when, mentions.get(name, when))
            ids.append(source_id)
        for problem, prefix in _mentions(problem_rx, text, history=False):
            problems.add(problem)
            ids.append(source_id)
            if rule.key == "R04":
                planned |= bool(_PLANNED.search(prefix)) and cutoff - when <= timedelta(days=7)
                if _DONE.search(prefix):
                    done = True
                    recent |= cutoff - when <= timedelta(hours=72)
    if not problems:
        return None

    for rows, is_stopped in ((orders, False), (stopped, True)):
        for row in rows:
            when = row["stopped_at"] if is_stopped else row["available_at"]
            if when >= cutoff or row["available_at"] >= cutoff:
                continue
            for drug, _ in _mentions(drug_rx, row["drug_name"], history=True):
                if is_stopped:
                    ended[drug] = max(when, ended.get(drug, when))
                else:
                    if "order_confirmed_active" in row:
                        is_row_active = bool(row["order_confirmed_active"])
                    else:
                        is_row_active = bool(order_stop_info_available)
                    if is_row_active:
                        active_confirmed.add(drug)
                    else:
                        active_unconfirmed.add(drug)
                mentions[drug] = max(when, mentions.get(drug, when))
                ids.append(row["record_id"])
    if not mentions:
        return None
    timeline = []
    for name, when in sorted(mentions.items()):
        status = "unknown"
        if name in active_confirmed:
            status = "active"
        elif name in active_unconfirmed:
            status = "prescribed_unconfirmed"
        elif name in ended and availability != "missing" and when <= ended[name]:
            # 停药后又出现药名可能为重新使用，不能据旧停嘱断定仍处于停用状态。
            status = "stopped"
        timeline.append(
            dict(
                drug=name,
                status=status,
                last_seen=when.isoformat(),
                days_ago=(cutoff - when).total_seconds() / 86400,
            )
        )
    result = dict(
        rule_id=rule.key,
        name=rule.name,
        matched_drugs=sorted(mentions),
        matched_problems=sorted(problems),
        departments=rule.departments.split(),
        timeline=timeline,
        document_ids=list(dict.fromkeys(ids)),
        text=f"{rule.name}，记录涉及{'、'.join(sorted(mentions))}和{'、'.join(sorted(problems))}，适用性待核对。",
    )
    if rule.key == "R04":
        result["procedure_status"] = (
            "planned" if planned else "done_recent" if recent else "done" if done else "unknown"
        )
    # 未见医嘱不等于已停药。原文缺失、任何一项仍在用或状态未知时都保留。
    if (
        rule.window_days
        and not snapshot.warnings
        and not planned
        and not recent
        and all(item["status"] == "stopped" for item in timeline)
        and cutoff - max(mentions.values()) > timedelta(days=rule.window_days)
    ):
        result["excluded_reason"] = f"相关长期医嘱均已停，最后提及距截止超过 {rule.window_days} 天。" + (
            "近 7 天未见拟行操作且近 72 小时未见已行操作。" if rule.key == "R04" else ""
        )
    return result


def nominate(snapshot: Snapshot, sources: SourceSet) -> dict:
    """仅在同一已授权时点投影中查找，保留排除证据供追溯。"""
    cutoff = snapshot.cutoff_time
    docs = sorted(
        (d for d in snapshot.documents if d["dt"] < cutoff), key=lambda d: (d["dt"], d["document_id"])
    )
    records = [(d["document_id"], d["dt"], d["content"]) for d in docs]
    records.extend(
        (e["record_id"], e["available_at"], e["conclusion"])
        for e in sources.exams
        if e["available_at"] < cutoff
    )
    rules, excluded = [], []
    for rule in _RULES:
        candidate = _candidate(
            rule,
            records,
            sources.orders,
            sources.stopped_orders,
            snapshot,
            sources.availability["drug_order"],
            order_stop_info_available=bool(getattr(sources, "order_stop_info_available", True)),
        )
        if candidate:
            (excluded if "excluded_reason" in candidate else rules).append(candidate)
    return {"rules": rules, "rules_excluded": excluded, "anomalies": detect(docs, sources, cutoff)}
