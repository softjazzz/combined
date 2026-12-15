"""从单条可见结构化依据中选取具体核对对象（血常规直接读取 Fact.metric，不再靠正则剔除 MCH/MCHC）。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .model import (
    CBC_ANEMIA_METRICS,
    CheckItem,
    Fact,
    FocusEntry,
    make_stable_id,
    stamp,
)
from .render import render_entry, render_fact_text
from .sources import COURSES, Event

_TERMS = {
    "气道与通气": "气管插管|气管导管|气管切开|呼吸机|无创辅助通气|无创通气|辅助通气|高流量吸氧|吸氧|氧气吸入|拔管|呼吸支持",
    "呼吸症状": "咯血|痰中带血|血痰|咳血|咳嗽|咳痰|气促|呼吸困难|喘息|鼻塞|流涕",
    "胸部影像": "胸腔积液|胸水|肺结节|肿块|团片影|肺炎|肺部感染|胸部CT|胸部影像",
    "血气": "血气|氧分压|碳酸氢根|碱剩余|pH",
    "出入量与排尿": "出入量|入量|出量|尿量|尿色|排尿|尿潴留|导尿|小便",
    "引流与管路": "引流管|引流|胸管|胃管|鼻饲|导管|管道",
    "创面与切口": "切口|创口|伤口|创面|敷料|渗血|拆线|换药|创面溃疡|皮肤溃疡|下肢溃疡|足部溃疡|压疮溃疡",
    "活动与康复": "患肢|负重|肢体活动|下床|感觉运动|功能锻炼|活动受限|活动时|运动障碍|康复训练",
    "骨折与固定": "内固定|假体|骨折|椎体成形|PKP",
    "手术与操作": "活检|支气管镜|胃肠镜|麻醉评估|术前|手术|镜检",
    "腹部症状与查体": "腹痛|腹胀|腹部胀痛|腹部不适|胃脘|腹软|腹平|压痛|肠鸣音|腹部体征",
    "进食与排便": "鼻饲|进食|饮食|食欲|排气|排便|大便隐血|大便|便秘|腹泻|呕吐|营养支持",
    "内镜与病理": "胃肠镜|胃镜|肠镜|病理|溃疡|穿孔",
    "神经状态": "意识|神志|神清|昏睡|昏迷|清醒|嗜睡|瞳孔|肌力|抽动|抽搐|GCS",
    "颅脑影像": "颅脑|头颅|脑挫伤|脑梗|脑出血|腔隙",
    "耳鼻喉症状": "咽痛|扁桃体|听力|耳鸣|声带|耳痛|耳疼痛|鼓膜|鼻腔粘膜|鼻腔黏膜|鼻粘膜|鼻黏膜|鼻塞|流涕",
    "疼痛与睡眠": "肩关节疼痛|髋关节疼痛|切口疼痛|肘关节疼痛|疼痛|头痛|关节痛|失眠|睡眠|眠可|夜休",
    "出血与凝血": "出血|黑便|便血|血痰|瘀点|瘀斑|淤青|血尿|凝血|二聚体|血小板|血栓|抗凝|DIC",
    "血常规与贫血": "血常规|血红蛋白|贫血|补铁|糖酐铁|红细胞计数",
    "体温与炎症": "体温|发热|炎症|抗感染|感染|反应蛋白|CRP|降钙素原|白细胞计数|抗生素",
    "病原与定性结果": "虫卵|细菌培养|病原|药敏",
    "心脏与循环": "心电图|心律|房颤|心房颤动|心衰|肌钙蛋白|proBNP|BNP|利尿|心率|血压",
    "肝功能与蛋白": "肝功能|肝功|肝酶|丙氨酸氨基转移酶|天门冬氨酸氨基转移酶|谷丙转氨酶|谷草转氨酶|转氨酶|总胆红素|直接胆红素|胆红素|白蛋白|低白蛋白",
    "肾功能": "肾功能|肾功|肌酐|尿素|透析",
    "电解质": "电解质|血钾|血钠|血氯|血钙|血镁|低钾|高钾|钾测定|钠测定|氯测定|钙测定|镁测定",
    "血糖": "血糖|糖化血红蛋白|胰岛素",
    "出院安排": "出院|返院|门诊随访",
}
_PATTERNS = {name: re.compile(pattern, re.I) for name, pattern in _TERMS.items()}
_TERM_ORDER = {name: i for i, name in enumerate(_TERMS)}
_WORDS = {word.lower(): word for pattern in _TERMS.values() for word in pattern.split("|")}
_WORDS.update(dict.fromkeys(("神清", "昏迷", "昏睡", "嗜睡", "清醒"), "意识状态"))
_WORDS.update(
    {
        "眠可": "睡眠",
        "夜休": "睡眠",
        "腹平": "腹部查体",
        "腹软": "腹部查体",
        "活动时": "活动",
        "活动受限": "活动",
        "反应蛋白": "C反应蛋白",
        "氧气吸入": "吸氧",
    }
)


def _ref_text(reference: Fact | FocusEntry) -> str:
    if isinstance(reference, FocusEntry):
        return render_entry(reference)["text"]
    return render_fact_text(reference)


def _is_lab_ref(reference: Fact | FocusEntry) -> bool:
    if isinstance(reference, FocusEntry):
        return bool(reference.lab_members)
    return reference.kind == "检验"


def _lab_ref_highlighted(reference: Fact | FocusEntry) -> bool:
    if isinstance(reference, FocusEntry):
        return any(m.is_highlighted or m.is_recovered_from_abnormal for m in reference.members)
    return reference.is_highlighted or reference.is_recovered_from_abnormal


def _lab_ref_has_change(reference: Fact | FocusEntry) -> bool:
    if isinstance(reference, FocusEntry):
        return any(m.has_change for m in reference.members)
    return reference.has_change


def _question(name: str, reference: Fact | FocusEntry, reason: str) -> str:
    if name == "紧急事件":
        return "危急事件的处置和复核结果是否已记录？"

    # 血常规检验成员直接从结构化 metric 生成追问，不依赖展示文本正则剥离 MCH/MCHC。
    if name == "血常规与贫血" and _is_lab_ref(reference):
        members = reference.members if isinstance(reference, FocusEntry) else (reference,)
        metrics = {m.metric for m in members if m.kind == "检验"}
        if not (metrics & CBC_ANEMIA_METRICS):
            return ""
        if "HGB" in metrics:
            return "血红蛋白有无复查？与前次结果相比有何变化？"
        return "红细胞计数有无复查？与前次结果相比有何变化？"

    if name == "出血与凝血" and _is_lab_ref(reference):
        members = reference.members if isinstance(reference, FocusEntry) else (reference,)
        if any(m.metric in ("MPV", "PDW", "PCT_PLT") for m in members) and not any(m.metric == "PLT" for m in members):
            return ""

    if name == "肝功能与蛋白" and _is_lab_ref(reference):
        members = reference.members if isinstance(reference, FocusEntry) else (reference,)
        liver_labels = {
            "ALB": "白蛋白",
            "ALT": "丙氨酸氨基转移酶",
            "AST": "天门冬氨酸氨基转移酶",
            "TBIL": "总胆红素",
            "DBIL": "直接胆红素",
        }
        names = list(dict.fromkeys(liver_labels[m.metric] for m in members if m.metric in liver_labels))
        if not names:
            return ""
        return f"{'、'.join(names[:3])}有无复查？与前次结果相比有何变化？"

    pattern = _PATTERNS.get(name)
    text = _ref_text(reference)
    if not pattern or re.search("鉴别诊断|家族史|如出现|若出现|风险告知", text):
        return ""
    if name == "进食与排便":
        text = re.sub(
            r"(?:胸管|胸腔(?:闭式)?引流(?:管)?|引流管?|闭式引流|水封瓶)[^，,。；;]{0,10}排气|排气[^，,。；;]{0,6}(?:通畅|气泡|水柱|溢出)",
            "",
            text,
        )
    if name == "内镜与病理":
        text = re.sub(
            r"病理(?:反射|性|征)|(?:皮肤|肢体|下肢|上肢|足部|足底|足跟|脚部|小腿|踝部?|压疮|褥疮|创面|伤口|口腔|角膜|静脉性|糖尿病足|体表|局部)[^，,。；;]{0,6}溃疡",
            "",
            text,
        )
    if name == "出血与凝血":
        text = re.sub(r"血栓弹力图|血栓防治", "", text)
    if name == "病原与定性结果" and re.search("血型|Rh血", text):
        return ""
    terms = list(dict.fromkeys(_WORDS[m.lower()] for m in pattern.findall(text)))
    if not terms:
        return ""
    terms = [t for t in terms if not any(t != other and t in other for other in terms)]
    if "电解质" in terms and len(terms) > 1:
        terms.remove("电解质")
    if "血气" in terms:
        terms = ["血气"]
    if "CRP" in terms and "C反应蛋白" in terms:
        terms.remove("CRP")
    subject = "、".join(terms[:4])
    if name == "耳鼻喉症状":
        if any(t in terms for t in ("鼓膜", "扁桃体", "鼻黏膜", "鼻粘膜", "鼻腔黏膜", "鼻腔粘膜")):
            return f"{subject}的查体情况有何变化？"
    if name == "出血与凝血" and any(t in terms for t in ("血小板", "凝血", "抗凝")):
        return f"{subject}有何变化？有无出血表现？"
    if name == "体温与炎症" and any(t in terms for t in ("发热", "抗感染", "感染")):
        return "体温有何变化？" + ("抗感染医嘱的执行和反应如何？" if "抗感染" in terms else "相关观察有何变化？")
    if name == "气道与通气" and "吸氧" in subject:
        return "目前吸氧方式、流量及相关观察结果如何？"
    if name == "出院安排":
        return "出院意愿及后续复诊安排是否明确？" if "出院" in terms else "复诊时间和随访安排是否明确？"
    if name == "活动与康复":
        return "患肢活动及负重情况如何？" if "患肢" in terms or "负重" in terms else "活动能力及活动时的不适有何变化？"
    if name == "内镜与病理" and "镜" in subject:
        return f"{subject}的安排或检查结果如何？"
    if name == "颅脑影像":
        return "头颅影像有无复查？与上次报告相比有何变化？"
    if name == "进食与排便" and "鼻饲" in terms:
        return "鼻饲是否仍在进行？耐受情况如何？"
    if name == "引流与管路" and "鼻饲" in terms and "胃管" not in terms:
        return "鼻饲是否仍在进行？耐受情况如何？"
    if name == "出血与凝血" and "血痰" in terms:
        return "有无咯血或痰中带血？与上次记录相比有何变化？"
    if reason == "相关医嘱":
        return f"涉及{subject}的医嘱是否执行？有无后续记录？"
    if reason == "计划追踪":
        return f"计划中提到的{subject}，有无后续记录？"
    if name == "创面与切口" and terms[0] in ("切口", "伤口", "创口", "创面"):
        return f"{terms[0]}处疼痛、渗液及愈合情况如何？"
    if name == "腹部症状与查体":
        if any(t in terms for t in ("腹痛", "腹胀", "腹部胀痛", "胃脘", "腹部不适")):
            return f"{terms[0]}有何变化？腹部查体如何？"
        return f"{subject}与上次查体相比有何变化？"
    if name == "骨折与固定":
        return f"{subject}部位有无复查影像？结果如何？"
    if name == "气道与通气" and "气管" in subject:
        return f"{terms[0]}的当前状态及护理情况如何？"
    if name == "引流与管路":
        return f"{subject}的当前状态及相关护理记录如何？"
    if name in ("胸部影像", "颅脑影像", "血气", "血常规与贫血", "肝功能与蛋白", "肾功能", "电解质", "病原与定性结果"):
        return f"{subject}有无复查？与前次结果相比有何变化？"
    return f"{subject}与上次记录相比有何变化？"


_CONTEXT = {
    "耳鼻喉症状": r"鼓膜|扁桃体|鼻腔?[黏粘]膜|听力",
    "内镜与病理": r"胃镜|肠镜|内镜|病理结果",
    "腹部症状与查体": r"腹痛|腹胀|腹部胀痛",
    "呼吸症状": r"咯血|痰中带血|血痰|气促",
    "创面与切口": r"伤口|切口|敷料",
    "活动与康复": r"负重|患肢活动",
    "进食与排便": r"进食|食欲|排气|排便",
    "引流与管路": r"引流管|引流量|胸管|胃管",
    "神经状态": r"意识|昏睡|昏迷|抽动",
    "骨折与固定": r"内固定|假体",
    "出血与凝血": r"便血|黑便|出血|淤青",
}


def _context(events: list[Event], start: datetime, end: datetime, preferred: tuple[str, ...]) -> dict[str, Fact]:
    signals = [(name, re.compile(_CONTEXT[name])) for name in dict.fromkeys(preferred) if name in _CONTEXT]
    found: dict[str, Fact] = {}
    for event in reversed(events):
        if event.time < end - timedelta(days=7) or len(found) == len(signals):
            break
        if event.time > start or event.table not in (*COURSES, "consultation_record", "nursing_record"):
            continue
        for part in re.split(r"[。；;\n]", event.body):
            part = part.strip()
            if not 3 <= len(part) <= 200 or re.search(
                r"既往史|签名|住院号|身份证|电话|姓名|如有|若有|若出现|如出现|鉴别|家族史|风险|必要时", part
            ):
                continue
            for name, pattern in signals:
                candidate = part
                if name == "进食与排便":
                    candidate = re.sub(
                        r"(?:胸管|胸腔(?:闭式)?引流(?:管)?|引流管?|闭式引流|水封瓶)[^，,。；;]{0,10}排气|排气[^，,。；;]{0,6}(?:通畅|气泡|水柱|溢出)",
                        "",
                        candidate,
                    )
                elif name == "内镜与病理":
                    candidate = re.sub(
                        r"病理(?:反射|性|征)|(?:皮肤|肢体|下肢|上肢|足部|足底|足跟|脚部|小腿|踝部?|压疮|褥疮|创面|伤口|口腔|角膜|静脉性|糖尿病足|体表|局部)[^，,。；;]{0,6}溃疡",
                        "",
                        candidate,
                    )
                if name not in found and pattern.search(candidate):
                    found[name] = Fact(
                        fact_id=make_stable_id("ctx", name, part, stamp(event.time), event.doc_id),
                        kind="历史原句",
                        event_time=event.time,
                        sources=(event.source_ref("current"),),
                        local_text=part,
                    )
    return found


def bedside_checks(
    events: list[Event],
    start: datetime,
    end: datetime,
    stage: str,
    preferred: tuple[str, ...],
    current: dict[str, Fact | FocusEntry],
    past: dict[str, Fact],
    follow: dict[str, Fact],
    orders: dict[str, Fact],
) -> list[CheckItem]:
    context = _context(events, start, end, preferred)
    names = list(dict.fromkeys([*preferred, *follow, *past, *current, *orders]))

    def priority(name: str) -> int:
        score = 5 * (name in preferred) + 4 * (name in follow) + 4 * (name in past)
        if name in context:
            score += 4
        if stage == "术后" and name in ("创面与切口", "活动与康复", "引流与管路"):
            score += 2
        if name in current:
            score += 1 if _is_lab_ref(current[name]) else 3
        if name in orders:
            score += 2
        if name == "紧急事件" and name in current:
            score += 20
        return score

    checks: list[CheckItem] = []
    seen: set[str] = set()
    order_used = False
    pref_order = {name: i for i, name in enumerate(dict.fromkeys(preferred))}
    for name in sorted(names, key=lambda n: (-priority(n), pref_order.get(n, 999), _TERM_ORDER.get(n, 999), n)):
        for reason, group in (
            ("计划追踪", follow),
            ("近期记录", current),
            ("历史线索", context),
            ("历史线索", past),
            ("相关医嘱", orders),
        ):
            reference = group.get(name)
            if name == "耳鼻喉症状" and group is current and name in context:
                if not re.search(_CONTEXT[name], _ref_text(reference) if reference else ""):
                    continue
            if not reference or (group is orders and order_used):
                continue
            if len(checks) == 3 and name not in follow and name not in preferred and name not in context:
                continue
            if _is_lab_ref(reference) and not _lab_ref_highlighted(reference) and not (
                name in follow and _lab_ref_has_change(reference)
            ):
                continue
            if group is past and name not in preferred and name not in current and name not in follow:
                if not re.search(r"较前|加重|缓解|异常|复查|随诊|随访|待查|监测", _ref_text(reference)):
                    continue
            question = _question(name, reference, reason)
            if not question or question in seen:
                continue
            seen.add(question)
            order_used |= group is orders
            checks.append(CheckItem(name=name, question=question, reason=reason, reference=reference))
            break
        if len(checks) == 4:
            break
    return checks
