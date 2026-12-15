"""查房关注主题。匹配文书所述事项，不从症状、用药反推诊断。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .bedside import topic_passages
from .candidates import _labs
from .checks import bedside_checks
from .facts import highlighted, source, stamp
from .sources import COURSES, Event, Row, first

# 名称只描述核对范围；否定描述同样保留原句，不折算为阳性。
_SUBJECTS = {
    "紧急事件": r"危急值|抢救措施|抢救记录",
    "气道与通气": r"气管(?:插管|导管|切开)|呼吸机|无创(?:辅助)?通气|辅助通气|吸氧|拔管|呼吸支持",
    "呼吸症状": r"咳嗽|咯血|血痰|痰中带血|咳血|气促|呼吸困难|喘息",
    "胸部影像": r"肺叶|肺部|肺[上下中]叶|肺.{0,6}(?:肿块|团片|占位|结节)|肺结节|肺炎|胸腔积液|胸水|胸部CT",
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
    "肾功能": r"肾功|肌酐|尿素|透析",
    "电解质": r"电解质|[钾钠氯钙镁]测定|血[钾钠氯钙镁]|低钾|高钾",
    "血糖": r"血糖|糖化血红蛋白|胰岛素",
    "出院安排": r"出院|返院|门诊随访",
}
_PATTERNS = [(name, re.compile(pattern, re.I)) for name, pattern in _SUBJECTS.items()]
_SUBJECT_ORDER = {name: i for i, name in enumerate(_SUBJECTS)}
_SPECIALTIES = {
    "重症": ("气道与通气", "出入量与排尿", "引流与管路", "血气", "出血与凝血", "电解质", "肾功能"),
    "骨科": ("骨折与固定", "创面与切口", "活动与康复", "疼痛与睡眠"),
    "神经": ("神经状态", "颅脑影像", "活动与康复", "气道与通气"),
    "呼吸": ("呼吸症状", "气道与通气", "血气", "胸部影像", "体温与炎症"),
    "心血管": ("心脏与循环", "出血与凝血", "肾功能", "电解质", "血气"),
    "消化": ("腹部症状与查体", "进食与排便", "内镜与病理"),
    "外科": ("创面与切口", "引流与管路", "腹部症状与查体", "进食与排便"),
    "耳鼻喉": ("耳鼻喉症状", "气道与通气", "出血与凝血"),
    "血液": ("血常规与贫血", "出血与凝血", "体温与炎症"),
    "综合": (),
}
_DEPTS = (
    ("神经", "神经|脑外"), ("骨科", "骨科|骨外|脊柱|关节科"), ("耳鼻喉", "耳鼻|头颈"),
    ("呼吸", "呼吸|肺病"), ("心血管", "心血管|心内"), ("消化", "消化"),
    ("血液", "血液"), ("重症", "重症|ICU|监护"), ("外科", "外科"),
)
_STAGES = {
    "术后": ("创面与切口", "引流与管路", "活动与康复", "进食与排便"),
    "术前": ("手术与操作", "出血与凝血", "心脏与循环"),
    "出院准备": ("出院安排", "活动与康复", "进食与排便"),
    "入院初期": ("手术与操作", "病原与定性结果"),
    "在院随访": (),
}


def _profile(events: list[Event], end: datetime, admission: datetime | None,
             last: Event | None) -> tuple[str, str, str]:
    dept = next((first(e.row, "dept_name") for e in reversed(events)
                 if first(e.row, "dept_name")), "")
    specialty = next((name for name, pattern in _DEPTS if re.search(pattern, dept, re.I)), "综合")
    notes = [e for e in reversed(events) if e.table in (*COURSES, "postsurg_firstcourse_record")
             and (e is last or e.time >= end - timedelta(hours=72))]
    # 科室缺失时只标注主题方向，不对患者所属科室或疾病下结论。
    basis = "记录科室" if specialty != "综合" else "病程线索"
    if specialty == "综合":
        context = " ".join(e.body[:500] for e in notes[:3])
        specialty = next((name for name, pattern in (
            ("骨科", "骨折|内固定|患肢|髋|膝|踝|肘关节"), ("神经", "颅脑|脑术后|脑外伤"),
            ("耳鼻喉", "扁桃体|咽痛|喉镜"), ("外科", "切口|创口|术区|术后|伤口"),
            ("重症", "呼吸机|机械通气"), ("消化", "腹痛|胃镜|肠镜"),
            ("呼吸", "主诉[^。]{0,15}咳嗽|反复咯血|反复喘息"),
        ) if re.search(pattern, context)), "综合")
    stage = "入院初期" if admission and not last and end - admission <= timedelta(hours=48) else "在院随访"
    phase_notes = notes + [e for e in events if e.table == "consultation_record"
                           and e.time >= end - timedelta(hours=72)]
    for e in sorted(phase_notes, key=lambda event: event.time, reverse=True):
        if re.search(r"(?:拟|计划|要求|准备|明日|办理)出院", e.body):
            stage = "出院准备"
        elif e.table == "postsurg_firstcourse_record" or re.search(r"术后第|术后.{0,4}天|切口|术区|伤口.{0,5}敷料", e.body):
            stage = "术后"
        elif re.search(r"术前准备|拟.{0,6}行.{1,16}术|术前评估", e.body):
            stage = "术前"
        else:
            continue
        break
    return specialty, stage, basis if specialty != "综合" else "通用核对"


_CHEST_AIR_LEAK = re.compile(
    r"(?:胸管|胸腔(?:闭式)?引流(?:管)?|引流管?|闭式引流|水封瓶)[^，,。；;]{0,10}排气|排气[^，,。；;]{0,6}(?:通畅|气泡|水柱|溢出)"
)
_SKIN_ULCER = re.compile(
    r"(?:皮肤|肢体|下肢|上肢|足部|足底|足跟|脚部|小腿|踝部?|压疮|褥疮|创面|伤口|口腔|角膜|静脉性|糖尿病足|体表|局部)[^，,。；;]{0,6}溃疡"
)
_PATHOLOGY_NOISE = re.compile(r"病理(?:反射|性|征)")


def _matches(text: str):
    for name, pattern in _PATTERNS:
        target = text
        if name == "进食与排便":
            target = _CHEST_AIR_LEAK.sub("", target)
        elif name == "内镜与病理":
            target = _PATHOLOGY_NOISE.sub("", _SKIN_ULCER.sub("", target))
        if pattern.search(target):
            yield name


_CORE_LAB_RE = re.compile(
    r"(?<!平均红细胞)(?<!平均)(?<!糖化)血红蛋白(?!量|含量)|血小板计数|肌酐|(?<![a-z])(?:HGB|PLT|CRP|pH|pO2|pCO2)(?![a-z])|"
    r"降钙素原|反应蛋白|氧分压|二氧化碳分压|血清钾|血钾|钾测定",
    re.I,
)


def _weight(fact: Row) -> int:
    if fact["kind"] in ("危急值", "抢救记录"):
        return 32
    if fact["kind"] == "原文摘录":
        return 31
    if fact.get("notable") and not re.search("血型|Rh血|ABO", fact["text"]):
        return 45
    if fact["kind"] == "检验":
        if highlighted(fact) or (len(fact["sources"]) > 1 and "；" in fact["text"]):
            return 37 if _CORE_LAB_RE.search(fact["text"]) else 35
        if fact.get("previous") and fact.get("delta"):
            return 34
    if fact["kind"] in ("会诊", "病理", "检查", "病程转述", "护理记录"):
        return 30
    if fact["kind"] in ("药品医嘱", "非药品医嘱"):
        return 8
    return 16


def build_topics(events: list[Event], last: Event | None, admission: datetime | None,
                 end: datetime, facts: list[Row], bedside: list[Row], tasks: list[Row],
                 *, start: datetime, anchor: datetime | None, long_window: bool = False) -> Row:
    specialty, stage, basis = _profile(events, end, admission, last)
    preferred = _SPECIALTIES[specialty] + _STAGES[stage]
    cutoff = stamp(end - timedelta(hours=72))
    current, past, follow, orders = {}, {}, {}, {}
    for fact in facts + bedside:
        when = fact["sources"][0]["time"]
        if long_window and when < cutoff:
            fact["background_only"] = True
        if fact.get("superseded"):
            continue
        if fact["kind"] in ("药品医嘱", "非药品医嘱") and re.search(
            r"取消|作废|撤销|停止|材料费|加收|一次性使用|采血器|血气针", fact["text"]
        ):
            continue
        # 医嘱和结果分开保留。检验优先展示同日异常组合，不把申请当作报告。
        for name in _matches(fact["kind"] + " " + fact["text"]):
            if fact.get("background_only"):
                if name not in past or (when, fact["text"]) > (past[name]["sources"][0]["time"], past[name]["text"]):
                    past[name] = fact
                continue
            if fact["kind"] in ("药品医嘱", "非药品医嘱"):
                if name not in orders or (when, fact["text"]) > (orders[name]["sources"][0]["time"], orders[name]["text"]):
                    orders[name] = fact
                continue
            earlier = current.get(name)
            key = (_weight(fact), when, 1 if fact.get("delta") else 0, fact["text"])
            earlier_key = (
                (_weight(earlier), earlier["sources"][0]["time"], 1 if earlier.get("delta") else 0, earlier["text"])
                if earlier else None
            )
            if not earlier or key > earlier_key:
                current[name] = fact

    # 独立检索完整文书。按主题保留最近的原句，不能让截断或前文中的泛化词遮蔽结果。
    # 新摘录留在本地，与下发给模型的事实候选分开。
    for passage in topic_passages(events, start, anchor):
        when = passage["sources"][0]["time"]
        if long_window and when < cutoff:
            break
        matches = list(_matches(passage["text"]))
        # 检验长串及模板段常同时命中多个无关主题，避免用同一段占满清单。
        if len(matches) > 3:
            continue
        for name in matches:
            item = current.get(name)
            if item:
                if item["kind"] in ("危急值", "抢救记录", "检验"):
                    continue
                if item["sources"][0]["time"] > when or passage["text"] in item["text"]:
                    continue
                if item["sources"][0]["time"] == when:
                    continue
            current[name] = passage

    panels = _labs([f for f in facts if f["kind"] == "检验" and highlighted(f)
                    and not f.get("superseded") and not f.get("background_only") and not f.get("notable")])
    for name, item in current.items():
        if item["kind"] == "检验":
            panel = next((p for p in panels if item["sources"][0] in p["sources"]
                          and item["text"] in p["text"]), None)
            if panel and not (name == "出血与凝血" and panel["text"].startswith("血常规 · ")):
                current[name] = panel
    if last:
        for sentence in re.split(r"[。；;\n]", last.body):
            if not 3 <= len(sentence.strip()) <= 240 or re.search(r"签名|身份证|住院号|联系电话", sentence):
                continue
            for name in _matches(sentence):
                if name not in past or past[name]["sources"][0]["time"] < stamp(last.time):
                    past[name] = dict(kind="上次查房", text=sentence.strip(), sources=[source(last)])

    for task in tasks:
        for name in _matches(task["text"]):
            # 关联强度及进展沿用计划模块，只引用原判定和证据，不从同名结果自动销项。
            follow.setdefault(name, task)

    def priority(name: str) -> int:
        if name == "紧急事件" and name in current:
            return 100
        score = _weight(current[name]) if name in current else 8 if name in orders else 0
        return (score + 14 * (name in preferred) + 12 * (name in follow)
                + 9 * (name in past and name in current))

    names = list(dict.fromkeys([*preferred, *current, *follow, *past, *orders]))
    topics = []
    if current or past or follow or orders:
        used = set()
        for name in sorted(names, key=lambda n: (-priority(n), _SUBJECT_ORDER.get(n, 999), n)):
            evidence, history, plan = current.get(name), past.get(name), follow.get(name)
            order = orders.get(name)
            if not (evidence or history or plan or order):
                continue
            # 同一段多次命中时合并，保留各自不同的上次状态或追踪计划。
            identity = (id(evidence), id(history), id(plan), id(order))
            if identity in used:
                continue
            used.add(identity)
            state = "current" if evidence else "pending" if plan or order else "history"
            topics.append(dict(name=name, state=state, evidence=evidence, history=history, plan=plan, order=order))
            if len(topics) == 6:
                break
    checks = bedside_checks(events, start, end, stage, preferred, current, past, follow, orders)
    return dict(specialty=specialty, stage=stage, basis=basis, topics=topics, checks=checks)
