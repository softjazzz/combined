"""查房关注主题（消费统一 Fact / 血常规成员面板，血常规与贫血直接读取 Fact.metric）。"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Sequence

from .bedside import topic_passages
from .checks import bedside_checks
from .model import (
    CBC_ANEMIA_METRICS,
    CORE_LAB_METRICS,
    Fact,
    FocusEntry,
    TopicCard,
    make_stable_id,
    stamp,
)
from .ranker import build_cbc_entries
from .render import render_entry, render_fact_text
from .sources import COURSES, Event, first

_SUBJECTS = {
    "紧急事件": r"危急值|抢救措施|抢救记录",
    "气道与通气": r"气管(?:插管|导管|切开)|呼吸机|无创(?:辅助)?通气|辅助通气|吸氧|拔管|呼吸支持",
    "呼吸症状": r"咳嗽|咯血|血痰|痰中带血|咳血|气促|呼吸困难|喘息",
    "胸部影像": r"肺叶|肺部|肺[上下中]叶|肺.{0,6}(?:肿块|团片|占位|结节)|肺结节|肺炎|胸腔积液|胸水|胸部.{0,4}CT",
    "血气": r"血气|氧分压|碳酸氢根|碱剩余|\bpH\b",
    "出入量与排尿": r"出入量|入量|出量|尿量|排尿|尿潴留|导尿|小便|大小便",
    "引流与管路": r"引流|胸管|胃管|鼻饲|管道",
    "创面与切口": r"切口|创口|伤口|创面|敷料|渗血|拆线|换药|(?:皮肤|肢体|下肢|上肢|足部|足底|足跟|脚部|小腿|踝部?|压疮|褥疮|创面|伤口|静脉性|糖尿病足)[^，,。；;]{0,6}溃疡",
    "活动与康复": r"活动受限|功能锻炼|患肢|负重|肢体活动|下床|活动时|运动障碍|康复训练",
    "骨折与固定": r"骨折|内固定|假体|椎体成形|PKP\b",
    "手术与操作": r"拟.{0,8}(?:手术|术式|镜检|行.{1,8}术)|术前|麻醉评估|活检|支气管镜",
    "腹部症状与查体": r"腹痛|腹部.{0,5}痛|腹胀|腹.{0,6}压痛|胃脘|腹软|腹平|肠鸣音",
    "进食与排便": r"饮食|进食|食欲|排气|排便|大便|鼻饲|便秘|腹泻|呕吐|营养支持",
    "内镜与病理": r"胃镜|肠镜|病理|溃疡|穿孔",
    "神经状态": r"意识|神志|神清|昏睡|昏迷|清醒|嗜睡|瞳孔|肌力|抽动|抽搐|GCS",
    "颅脑影像": r"颅脑|头颅|脑挫|脑梗|脑出血|腔隙",
    "耳鼻喉症状": r"咽痛|扁桃体|听力|耳鸣|声带|耳痛|鼓膜|鼻[粘黏]膜",
    "疼痛与睡眠": r"疼痛|头痛|关节痛|失眠|睡眠|眠可|夜休",
    "出血与凝血": r"出血|黑便|便血|瘀点|瘀斑|淤青|血尿|凝血|二聚体|(?<!平均)血小板(?!比容|压积|分布宽度|平均体积)|血栓|抗凝|DIC\b",
    "血常规与贫血": r"血常规|(?<!平均红细胞)(?<!平均)(?<!糖化)(?<!游离)(?<!高铁)(?<!碳氧)血红蛋白(?!量|含量)|贫血|补铁|糖酐铁|红细胞计数",
    "体温与炎症": r"体温|发热|炎症|感染|反应蛋白|CRP\b|降钙素原|白细胞计数|抗生素",
    "病原与定性结果": r"虫卵|细菌培养|病原|药敏|查见|检出|阳性",
    "心脏与循环": r"心电图|心律|房颤|心房颤动|心衰|肌钙蛋白|BNP|利尿|心率|血压",
    "肝功能与蛋白": r"肝功(?:能)?|肝酶|转氨酶|氨基转移酶|\bALT\b|\bAST\b|总胆红素|直接胆红素|(?<!前)(?<!尿)(?<!微)(?<!尿微量)白蛋白(?!尿|/球|球)|低白蛋白|低蛋白血症",
    "肾功能": r"肾功|肌酐|尿素|透析",
    "电解质": r"电解质|[钾钠氯钙镁]测定|血[钾钠氯钙镁]|低钾|高钾",
    "血糖": r"血糖|糖化血红蛋白|胰岛素",
    "出院安排": r"出院|返院|门诊随访",
}
_PATTERNS = [(name, re.compile(pattern, re.I)) for name, pattern in _SUBJECTS.items()]
_SUBJECT_ORDER = {name: i for i, name in enumerate(_SUBJECTS)}
_SPECIALTIES = {
    "重症": ("气道与通气", "出入量与排尿", "引流与管路", "血气", "出血与凝血", "电解质", "肾功能", "肝功能与蛋白"),
    "骨科": ("骨折与固定", "创面与切口", "活动与康复", "疼痛与睡眠"),
    "神经": ("神经状态", "颅脑影像", "活动与康复", "气道与通气"),
    "呼吸": ("呼吸症状", "气道与通气", "血气", "胸部影像", "体温与炎症"),
    "心血管": ("心脏与循环", "出血与凝血", "肾功能", "电解质", "血气"),
    "消化": ("腹部症状与查体", "进食与排便", "内镜与病理", "肝功能与蛋白"),
    "外科": ("创面与切口", "引流与管路", "腹部症状与查体", "进食与排便"),
    "耳鼻喉": ("耳鼻喉症状", "气道与通气", "出血与凝血"),
    "血液": ("血常规与贫血", "出血与凝血", "体温与炎症"),
    "综合": (),
}
_DEPTS = (
    ("神经", "神经|脑外"),
    ("骨科", "骨科|骨外|脊柱|关节科"),
    ("耳鼻喉", "耳鼻|头颈"),
    ("呼吸", "呼吸|肺病"),
    ("心血管", "心血管|心内"),
    ("消化", "消化"),
    ("血液", "血液"),
    ("重症", "重症|ICU|监护"),
    ("外科", "外科"),
)
_STAGES = {
    "术后": ("创面与切口", "引流与管路", "活动与康复", "进食与排便"),
    "术前": ("手术与操作", "出血与凝血", "心脏与循环"),
    "出院准备": ("出院安排", "活动与康复", "进食与排便"),
    "入院初期": ("手术与操作", "病原与定性结果"),
    "在院随访": (),
}

_CHEST_AIR_LEAK = re.compile(
    r"(?:胸管|胸腔(?:闭式)?引流(?:管)?|引流管?|闭式引流|水封瓶)[^，,。；;]{0,10}排气|排气[^，,。；;]{0,6}(?:通畅|气泡|水柱|溢出)"
)
_SKIN_ULCER = re.compile(
    r"(?:皮肤|肢体|下肢|上肢|足部|足底|足跟|脚部|小腿|踝部?|压疮|褥疮|创面|伤口|口腔|角膜|静脉性|糖尿病足|体表|局部)[^，,。；;]{0,6}溃疡"
)
_PATHOLOGY_NOISE = re.compile(r"病理(?:反射|性|征)")

# 检验规范码直接映射主题，血常规/电解质/肾功等不再靠展示文本反推。
_LAB_METRIC_TOPICS: dict[str, tuple[str, ...]] = {
    "HGB": ("血常规与贫血",),
    "RBC": ("血常规与贫血",),
    "HCT": ("血常规与贫血",),
    "PLT": ("出血与凝血",),
    "WBC": ("体温与炎症",),
    "CRP": ("体温与炎症",),
    "PCT": ("体温与炎症",),
    "CR": ("肾功能",),
    "ALB": ("肝功能与蛋白",),
    "ALT": ("肝功能与蛋白",),
    "AST": ("肝功能与蛋白",),
    "TBIL": ("肝功能与蛋白",),
    "DBIL": ("肝功能与蛋白",),
    "K": ("电解质",),
    "NA": ("电解质",),
    "PO2": ("血气",),
    "PCO2": ("血气",),
    "PH": ("血气",),
    "HBA1C": ("血糖",),
    "MCH": (),
    "MCHC": (),
    "MPV": (),
    "PDW": (),
    "PCT_PLT": (),
}


def _profile(
    events: list[Event],
    end: datetime,
    admission: datetime | None,
    last: Event | None,
    *,
    surgeries: Sequence[Fact] = (),
) -> tuple[str, str, str]:
    dept = next((first(e.row, "dept_name") for e in reversed(events) if first(e.row, "dept_name")), "")
    specialty = next((name for name, pattern in _DEPTS if re.search(pattern, dept, re.I)), "综合")
    notes = [
        e
        for e in reversed(events)
        if e.table in (*COURSES, "postsurg_firstcourse_record") and (e is last or e.time >= end - timedelta(hours=72))
    ]
    basis = "记录科室" if specialty != "综合" else "病程线索"
    if specialty == "综合":
        context = " ".join(e.body[:500] for e in notes[:3])
        specialty = next(
            (
                name
                for name, pattern in (
                    ("骨科", "骨折|内固定|患肢|髋|膝|踝|肘关节"),
                    ("神经", "颅脑|脑术后|脑外伤"),
                    ("耳鼻喉", "扁桃体|咽痛|喉镜"),
                    ("外科", "切口|创口|术区|术后|伤口"),
                    ("重症", "呼吸机|机械通气"),
                    ("消化", "腹痛|胃镜|肠镜"),
                    ("呼吸", "主诉[^。]{0,15}咳嗽|反复咯血|反复喘息"),
                )
                if re.search(pattern, context)
            ),
            "综合",
        )
    stage = "入院初期" if admission and not last and end - admission <= timedelta(hours=48) else "在院随访"
    latest_surgery_time = max((s.event_time for s in surgeries), default=None)
    if latest_surgery_time is None:
        postsurg_times = [e.time for e in events if e.table == "postsurg_firstcourse_record"]
        if postsurg_times:
            latest_surgery_time = max(postsurg_times)
    if latest_surgery_time is not None:
        stage = "术后"

    phase_notes = notes + [e for e in events if e.table == "consultation_record" and e.time >= end - timedelta(hours=72)]
    for e in sorted(phase_notes, key=lambda event: event.time, reverse=True):
        if re.search(r"(?:拟|计划|要求|准备|明日|办理)出院", e.body):
            if latest_surgery_time is None or e.time >= latest_surgery_time:
                stage = "出院准备"
                break
        elif e.table == "postsurg_firstcourse_record" or re.search(r"术后第|术后.{0,4}天|切口|术区|伤口.{0,5}敷料", e.body):
            stage = "术后"
            break
        elif re.search(r"术前准备|拟.{0,6}行.{1,16}术|术前评估", e.body):
            # 已完成手术早于截点时，早于手术时间的术前会诊/术前评估不得覆盖术后阶段
            if latest_surgery_time is not None and e.time <= latest_surgery_time:
                continue
            stage = "术前"
            break
    return specialty, stage, basis if specialty != "综合" else "通用核对"


def _matches_text(text: str):
    for name, pattern in _PATTERNS:
        target = text
        if name == "进食与排便":
            target = _CHEST_AIR_LEAK.sub("", target)
        elif name == "内镜与病理":
            target = _PATHOLOGY_NOISE.sub("", _SKIN_ULCER.sub("", target))
        if pattern.search(target):
            yield name


_STRUCTURED_ONLY_LAB_TOPICS: frozenset[str] = frozenset({"肝功能与蛋白"})


def match_fact_topics(fact: Fact) -> tuple[str, ...]:
    """统一主题归属：检验优先按规范 metric 映射；肝功能与蛋白对结构化检验只认经标本和规范码验证的指标。"""
    if fact.kind == "检验":
        if fact.metric in _LAB_METRIC_TOPICS:
            return _LAB_METRIC_TOPICS[fact.metric]
        return tuple(
            name
            for name in _matches_text(fact.kind + " " + render_fact_text(fact))
            if name not in _STRUCTURED_ONLY_LAB_TOPICS
        )
    return tuple(_matches_text(fact.kind + " " + render_fact_text(fact)))


def _weight(item: Fact | FocusEntry) -> int:
    if isinstance(item, FocusEntry):
        if item.has_critical:
            return 42
        if any(m.metric == "HGB" and (m.is_abnormal or m.is_recovered_from_abnormal) for m in item.members):
            return 39
        if any(m.metric in CORE_LAB_METRICS and m.is_highlighted for m in item.members):
            return 37
        return 35
    if item.is_critical:
        return 42
    if item.kind == "原文摘录":
        return 31
    if item.is_notable and not re.search("血型|Rh血|ABO", item.display_name or item.local_text):
        return 45
    if item.kind == "检验":
        if item.is_highlighted or item.is_recovered_from_abnormal:
            if item.metric == "HGB":
                return 39
            return 37 if item.metric in CORE_LAB_METRICS else 35
        return 16
    if item.kind in ("会诊", "病理", "检查", "病程转述", "护理记录"):
        return 30
    if item.kind in ("药品医嘱", "非药品医嘱"):
        return 8
    return 16


def _item_time(item: Fact | FocusEntry) -> datetime:
    return item.latest_time if isinstance(item, FocusEntry) else item.event_time


def _item_has_change(item: Fact | FocusEntry) -> bool:
    if isinstance(item, FocusEntry):
        return any(m.has_change for m in item.members)
    return item.has_change


def _item_sort_text(item: Fact | FocusEntry) -> str:
    return render_entry(item)["text"] if isinstance(item, FocusEntry) else render_fact_text(item)


def build_topics(
    events: list[Event],
    last: Event | None,
    admission: datetime | None,
    end: datetime,
    facts: Sequence[Fact],
    bedside: Sequence[Fact],
    tasks: Sequence[Fact],
    *,
    start: datetime,
    anchor: datetime | None,
    long_window: bool = False,
    surgeries: Sequence[Fact] = (),
) -> tuple[
    list[Fact],
    list[Fact],
    str,
    str,
    str,
    tuple[str, ...],
    list[TopicCard],
    list,
]:
    """标记超长窗口背景、装配主题卡与床旁追问。"""
    specialty, stage, basis = _profile(events, end, admission, last, surgeries=surgeries)
    preferred = _SPECIALTIES[specialty] + _STAGES[stage]
    cutoff = end - timedelta(hours=72)

    tagged_facts: list[Fact] = []
    for fact in facts:
        bg = bool(long_window and fact.event_time < cutoff)
        topics = frozenset(match_fact_topics(fact))
        tagged_facts.append(replace(fact, background_only=bg or fact.background_only, topics=topics))

    tagged_bedside: list[Fact] = []
    for item in bedside:
        bg = bool(long_window and item.event_time < cutoff)
        topics = frozenset(match_fact_topics(item))
        tagged_bedside.append(replace(item, background_only=bg or item.background_only, topics=topics))

    current: dict[str, Fact | FocusEntry] = {}
    past: dict[str, Fact] = {}
    follow: dict[str, Fact] = {}
    orders: dict[str, Fact] = {}

    for fact in (*tagged_facts, *tagged_bedside):
        if fact.superseded:
            continue
        if fact.kind in ("药品医嘱", "非药品医嘱"):
            if fact.order_category == "consumable" or re.search(r"取消|作废|撤销|停止", fact.order_status):
                continue
        for name in fact.topics:
            if fact.background_only:
                if name not in past or (fact.event_time, render_fact_text(fact)) > (
                    past[name].event_time,
                    render_fact_text(past[name]),
                ):
                    past[name] = fact
                continue
            if fact.kind in ("药品医嘱", "非药品医嘱"):
                if name not in orders or (fact.event_time, render_fact_text(fact)) > (
                    orders[name].event_time,
                    render_fact_text(orders[name]),
                ):
                    orders[name] = fact
                continue
            earlier = current.get(name)
            key = (_weight(fact), fact.event_time, int(fact.has_change), render_fact_text(fact))
            earlier_key = (
                (_weight(earlier), _item_time(earlier), int(_item_has_change(earlier)), _item_sort_text(earlier))
                if earlier is not None
                else (-1, datetime.min, 0, "")
            )
            if earlier is None or key > earlier_key:
                current[name] = fact

    # 血常规可靠批次面板直接挂到“血常规与贫血”，从所有有效批次中选取含贫血核心指标的最佳批次。
    cbc_entries = build_cbc_entries(tagged_facts)
    anemia_cbc = [
        entry for entry in cbc_entries if any(m.metric in CBC_ANEMIA_METRICS for m in entry.members)
    ]
    if anemia_cbc:
        anemia_cbc.sort(
            key=lambda e: (
                _weight(e),
                _item_time(e),
                int(_item_has_change(e)),
                _item_sort_text(e),
            ),
            reverse=True,
        )
        cbc_entry = anemia_cbc[0]
        earlier = current.get("血常规与贫血")
        if earlier is None or _weight(cbc_entry) >= _weight(earlier):
            current["血常规与贫血"] = cbc_entry

    for passage in topic_passages(events, start, anchor):
        if long_window and passage.event_time < cutoff:
            continue
        for name in _matches_text(passage.local_text):
            if name not in current:
                current[name] = passage

    if last:
        for sentence in re.split(r"[。；;\n]", last.body):
            sentence = sentence.strip()
            if not 4 <= len(sentence) <= 180 or re.search(r"签名|住院号|身份证|电话|鉴别诊断|家族史", sentence):
                continue
            for name in _matches_text(sentence):
                if name not in past or past[name].event_time < last.time:
                    past[name] = Fact(
                        fact_id=make_stable_id("past-round", name, sentence, stamp(last.time), last.doc_id),
                        kind="上次查房",
                        event_time=last.time,
                        sources=(last.source_ref("current"),),
                        local_text=sentence,
                    )

    for task in tasks:
        for name in _matches_text(task.local_text):
            follow.setdefault(name, task)

    def priority(name: str) -> int:
        if name == "紧急事件" and name in current:
            return 100
        score = _weight(current[name]) if name in current else 8 if name in orders else 0
        return score + 14 * (name in preferred) + 12 * (name in follow) + 9 * (name in past and name in current)

    names = list(dict.fromkeys([*preferred, *current, *follow, *past, *orders]))
    topics: list[TopicCard] = []
    if current or past or follow or orders:
        used: set[tuple[str, str, str, str]] = set()
        for name in sorted(names, key=lambda n: (-priority(n), _SUBJECT_ORDER.get(n, 999), n)):
            evidence, history_item, plan_item, order_item = (
                current.get(name),
                past.get(name),
                follow.get(name),
                orders.get(name),
            )
            if not (evidence or history_item or plan_item or order_item):
                continue
            ev_id = evidence.entry_id if isinstance(evidence, FocusEntry) else (evidence.fact_id if evidence else "")
            identity = (
                ev_id,
                history_item.fact_id if history_item else "",
                plan_item.fact_id if plan_item else "",
                order_item.fact_id if order_item else "",
            )
            if identity in used:
                continue
            used.add(identity)
            state = "current" if evidence else "pending" if plan_item or order_item else "history"
            topics.append(
                TopicCard(
                    name=name,
                    state=state,
                    evidence=evidence,
                    history=history_item,
                    plan=plan_item,
                    order=order_item,
                )
            )
            if len(topics) == 6:
                break

    checks = bedside_checks(events, start, end, stage, preferred, current, past, follow, orders)
    return (
        tagged_facts,
        tagged_bedside,
        specialty,
        stage,
        basis,
        preferred,
        topics,
        checks,
    )
