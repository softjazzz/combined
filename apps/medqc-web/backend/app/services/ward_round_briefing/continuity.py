"""本次住院的跨查房线索（统一产出 ContinuingItem + Fact）。"""
from __future__ import annotations

import re
from collections.abc import Iterator

from .model import ContinuingItem, Fact, make_stable_id, stamp
from .plans import _NEGATIVE, _SPLIT, _TOPICS
from .sources import BEDSIDE_ONLY, COURSES, REPORTS, Event, first

_NOTES = {*COURSES, *BEDSIDE_ONLY, "consultation_record", "nursing_record", "rescue_record"}
_SIGNALS = {
    "下肢静脉血栓": r"(?:下肢|小腿|腘|股|肌间|肌肉|胫后)[^，,。；;]{0,14}静脉血栓(?!弹力|预防|风险|防治)",
    "颅脑影像": r"脑挫[裂伤]|(?:颅内|硬膜[下外]|蛛网膜下腔|脑实质|脑室|脑叶|基底节区)[^，,。；;]{0,10}(?:出血|血肿)|脑出血",
    "肺部病灶": r"肺[^，,。；;]{0,10}(?:肿块|占位|团片影|结节)",
    "肝脏病灶": r"肝[^，,。；;]{0,8}(?:占位|肿块)",
    "胸腔引流": r"胸(?:腔|水)[^，,。；;]{0,8}引流|胸管",
    "气管导管": r"气管(?:插管|导管|切开套管)",
    "胃管": r"胃管|鼻饲管",
    "病理随访": r"病理(?:检查|报告|结果)?(?:待回|未回)|待[^，,。；;]{0,8}病理(?:回报|结果|报告)",
}
_PATTERNS = [(name, re.compile(pattern)) for name, pattern in _SIGNALS.items()]
_FOLLOW = {
    "下肢静脉血栓": r"下肢静脉(?:彩超|超声)",
    "颅脑影像": r"头颅|颅脑",
    "肺部病灶": r"胸部CT|胸部螺旋",
    "肝脏病灶": r"肝脏(?:超声|CT|磁共振)",
    "病理随访": r"病理(?:结果|报告|回报|示)",
}
_SKIP = re.compile(r"签[名字]|住院号|身份证|联系电话|家庭住址|患者姓名|家族史|既往史|鉴别诊断|风险评估|告知风险")
_NEGATED = re.compile(r"否认|不支持|不考虑|排除|未见|未发现|无明显|未提示|无$|预防|警惕|若|如果|如有|疑似|拟|可行|是否|待定|考虑行|建议行|必要时")
_REMOVED = re.compile(r"(?:已|予|行)?拔[除出]|已撤除|已移除|脱出")
_RECHECK = {"血常规", "血气", "血气分析", "肝功能", "肾功能", "电解质", "肌酐", "凝血功能", "胃镜", "肠镜", "胸部CT", "头颅CT"}
_TUBES = {"胸腔引流", "气管导管", "胃管"}


def _sentences(event: Event) -> Iterator[str]:
    if event.table in _NOTES:
        texts = [event.body, first(event.row, "current_situation"), first(event.row, "checkup")]
    elif event.table in REPORTS[1:]:
        texts = [
            first(event.row, key)
            for key in (
                "exam_conclusion",
                "conclusion",
                "exam_impression",
                "impression",
                "diagnosis",
                "exam_result",
                "summary_text",
                "record_content",
            )
        ]
    else:
        return
    for text in dict.fromkeys(texts):
        for part in re.split(r"[。；;\n]", text):
            part = part.strip()
            if 3 <= len(part) <= 240 and not _SKIP.search(part):
                yield part


def _recheck_plan(clause: str, term: str) -> bool:
    if _NEGATIVE.search(clause) or re.search(r"不再|昨日|昨晚|已于|必要时|如有|若有", clause):
        return False
    action = re.search(rf"(?:复查|复测|复评|追踪)[^,，]{{0,10}}?{term}", clause)
    if not action:
        return False
    lead = clause[: action.start()]
    if lead.strip() and not re.search(
        r"(?:计划|拟|建议|嘱|需|动态|定期|择期|明日|明晨|明天|后天|下周|出院后|\d+[天周月]后)[^,，]{0,12}$",
        lead,
    ):
        return False
    return not re.search(r"[:：]|[0-9]+[.％%]|已|结果|偏[高低]|升高|下降|正常|异常|提示|回报", clause[action.end() :])


def continuing_items(materials: list[tuple[str, Event]], last: Event | None) -> list[ContinuingItem]:
    """只把历史原句列为线索。新提及单独显示，不将同名检查或医嘱自动判作已处理。"""
    tracked: dict[str, ContinuingItem] = {}
    for group, event in materials:
        if group != "history" and not tracked:
            break
        if event.table == REPORTS[0]:
            test = first(event.row, "item_name", "item_abbreviation").lstrip("*").removesuffix("测定")
            result = first(event.row, "result")
            unit = first(event.row, "unit")
            key = test + "复查"
            if result and key in tracked and tracked[key].origin.event_time < event.time:
                progress = Fact(
                    fact_id=make_stable_id("cont-lab", key, result, unit, stamp(event.time), event.doc_id),
                    kind="检验",
                    event_time=event.time,
                    sources=(event.source_ref("followup"),),
                    display_name=test,
                    value_raw=result,
                    unit=unit,
                )
                tracked[key] = ContinuingItem(name=key, origin=tracked[key].origin, progress=progress)
            continue
        for part in _sentences(event):
            for clause in _SPLIT.split(part):
                for term in dict.fromkeys(_TOPICS.findall(clause)):
                    if term not in _RECHECK:
                        continue
                    key = term + "复查"
                    if key in tracked and tracked[key].origin.event_time < event.time:
                        if re.search(rf"(?:取消|无需|不再|已完成|已)复查{term}|{term}(?:已完成复查|已复查|无需复查)", clause):
                            tracked.pop(key)
                            continue
                        prog = Fact(
                            fact_id=make_stable_id("cont-prog", key, clause, stamp(event.time), event.doc_id),
                            kind="原文摘录",
                            event_time=event.time,
                            sources=(event.source_ref("followup"),),
                            local_text=clause,
                        )
                        tracked[key] = ContinuingItem(name=key, origin=tracked[key].origin, progress=prog)
                    if (
                        event.is_round
                        and group == "history"
                        and event is not last
                        and key not in tracked
                        and _recheck_plan(clause, term)
                    ):
                        origin = Fact(
                            fact_id=make_stable_id("cont-orig", key, clause, stamp(event.time), event.doc_id),
                            kind="较早计划",
                            event_time=event.time,
                            sources=(event.source_ref("current"),),
                            local_text=clause,
                        )
                        tracked[key] = ContinuingItem(name=key, origin=origin, progress=None)
            for name, pattern in _PATTERNS:
                match = pattern.search(part)
                if not match and not (name in tracked and name in _FOLLOW and re.search(_FOLLOW[name], part)):
                    continue
                item = Fact(
                    fact_id=make_stable_id("cont-sig", name, part, stamp(event.time), event.doc_id),
                    kind="原文摘录",
                    event_time=event.time,
                    sources=(event.source_ref("current"),),
                    local_text=part,
                )
                if name in tracked and tracked[name].origin.event_time < item.event_time:
                    tracked[name] = ContinuingItem(name=name, origin=tracked[name].origin, progress=item)
                if not match:
                    continue
                prefix = re.split(r"[,，]", part[: match.start()])[-1]
                suffix = re.split(r"[,，]", part[match.end() :])[0]
                if _NEGATED.search(prefix) or _NEGATED.search(match[0]) or re.search(
                    r"已排除|已消失|已吸收|可能性小|未形成|风险|预防", suffix[:9]
                ):
                    continue
                if name == "肺部病灶" and "结节" in match[0] and not re.search(
                    r"随[诊访]|复查|增大|建议|待查|可疑|占位|肿块|RADS", part, re.I
                ):
                    continue
                if name in _TUBES and re.search(r"待行|计划|建议|准备|必要时|考虑|尚未|暂不|可能|同意后", prefix):
                    continue
                if name in _TUBES and _REMOVED.search(prefix + suffix):
                    if (
                        (re.search(r"已(?:予)?(?:拔除|撤除|移除)$", prefix) or re.match(r"^已(?:予)?(?:拔除|撤除|移除)", suffix))
                        and not re.search(r"拟|计划|建议|未拔|重新|再次", prefix + suffix)
                        and name in tracked
                        and tracked[name].origin.event_time < event.time
                    ):
                        tracked.pop(name, None)
                    continue
                if group == "history" and name not in tracked:
                    tracked[name] = ContinuingItem(name=name, origin=item, progress=None)
    return sorted(tracked.values(), key=lambda t: t.origin.event_time, reverse=True)
