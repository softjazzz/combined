"""计划抽取与后续证据关联。相似文本只提供核实线索，不自动销项。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .facts import source
from .sources import COURSES, ORDERS, REPORTS, Event, Row, first, parse_time


_PLAN = re.compile(
    r"复查|复测|复评|观察|随访|监测|完善|待.{1,16}回报|申请.{1,12}会诊|追踪|评估|拟行|拟于|"
    r"建议(?:行|完善|复查|留置)|继续(?:予以|口服|使用|留置)"
)
_NEGATIVE = re.compile(
    r"无需|不必|暂不|不建议|取消|未行|已完成|已复查|已完善|我科愿随访|"
    r"复查[^，,。；]{0,24}(?:见|示|结果|回报|回示|较前|正常|仍[偏高低])"
)
_SPLIT = re.compile(r"[。；;\n]|[，,](?=(?:建议|拟行|继续|动态|定期|密切|注意|明日|择期|监测))")
_GENERIC = re.compile(
    r"(?:注意|继续|定期|动态|密切|及时|加强|嘱)*(?:复查|随访|复评|观察|监测|评估|"
    r"(?:观察|监测)(?:患者|病人)?病情(?:变化)?(?:[，,](?:及时处理|遵嘱执行|余治疗同前))?)"
)


def _normalize(text: str) -> str:
    return re.sub(r"[\s*（）()\-—]", "", text).upper()


def _mentions(sentence: str, name: str) -> bool:
    label = _normalize(name)
    if len(label) < 2 or label in {"检查", "检验", "会诊", "治疗", "护理", "监测", "评估", "备注"}:
        return False
    text = _normalize(sentence)
    return label in text or (label.endswith("测定") and len(label) >= 4 and label[:-2] in text)


def _lab_receipt(sentence: str, origin: Event, events: list[Event], masters: dict) -> tuple[str, list[Row]] | None:
    """先按申请号串联检验申请和报告。计划原句只作相关性提示，不据此确认执行。"""
    requests = []
    for key, master in masters.items():
        subject = first(master, "labtest_subject")
        time = parse_time(master.get("request_datetime"))
        if _mentions(sentence, subject) and time and time > origin.time:
            requests.append((key, master))
    if not requests:
        return None
    if len(requests) != 1:
        return f"同名检验申请 {len(requests)} 条，关联待核实", []
    key, master = requests[0]
    order_id = first(master, "order_id")
    orders = [e for e in events if e.table == "inpat_nondrug_order" and order_id
              and e.doc_id == order_id and e.time > origin.time]
    reports = [e for e in events if e.table == "labtest_item_report"
               and first(e.row, "test_id") == key and e.time >= parse_time(master["request_datetime"])]
    links = [source(e) for e in orders[:1] + reports[-1:]]
    links.append(dict(document_id="", table="labtest_master", title="检验申请",
                      time=parse_time(master["request_datetime"]).isoformat(timespec="seconds")))
    if reports:
        return "同名申请已有报告，评估情况待核实", links
    return "已见同名申请，暂未匹配到报告", links


_TOPICS = re.compile(
    r"血常规|血气(?:分析)?|肝功(?:能)?|肾功(?:能)?|电解质|血糖|血压|体温|血氧|尿量|出入量|"
    r"血钾|血钠|肌酐|血红蛋白|白蛋白|感染指标|炎症指标|凝血功能|心电图|胃镜|肠镜|胃管|鼻饲|导尿管|"
    r"[\u4e00-\u9fa5]{1,4}科会诊|胸部CT|头颅CT|腹部CT|胸片|腹部彩超|下肢静脉彩超"
)
_PROGRESS = re.compile(r"已行|已查|回报|回示|提示|结果|已完成|已予|示[:：]|会诊意见|测得|复查[^，,。；]{1,16}见")


def _matches_event(sentence: str, event: Event) -> bool:
    for field in ("order_name", "order_item_name", "exam_item_name", "exam_name", "item_name",
                  "generic_name", "brand_name", "drug_name"):
        name = first(event.row, field)
        if not name:
            continue
        if event.table == "inpat_drug_order":
            name = re.sub(r"^(?:[（(][^()（）]{1,10}[)）])+", "", name)
            name = re.split(r"[（(]", name)[0]
        if _mentions(sentence, name):
            return True
    return False


def _follow_up(sentence: str, later: list[Event], end: datetime) -> tuple[str, list[Row]]:
    matches = [e for e in later if e.table in (*ORDERS, *REPORTS) and _matches_event(sentence, e)]
    if len(matches) > 1:
        return f"同名记录 {len(matches)} 条，关联待核实", [source(e) for e in matches[-3:]]
    if matches:
        match = matches[0]
        if match.table in REPORTS:
            return "已见同名报告，关联待核实", [source(match)]
        status = first(match.row, "order_status", "status")
        canceled = parse_time(match.row.get("canceled_datetime"))
        carried = parse_time(match.row.get("carried_datetime"))
        if canceled and match.time <= canceled < end:
            return "同名医嘱有取消记录，需核实后续安排", [source(match)]
        if carried and match.time <= carried < end:
            return "同名医嘱有执行时间，关联及效果待核实", [source(match)]
        suffix = f"（{status}）" if status else ""
        return f"已见同名医嘱{suffix}，执行待核实", [source(match)]
    topics = set(_TOPICS.findall(sentence))
    if topics:
        for e in reversed(later):
            if e.table not in (*COURSES, "consultation_record", "nursing_record"):
                continue
            for phrase in re.split(r"[。；;\n]", e.body):
                if not topics.intersection(_TOPICS.findall(phrase)):
                    continue
                if _PROGRESS.search(phrase):
                    return "后续记录提及同一事项，进展待核实", [source(e)]
                if e.table == "consultation_record" and "建议" in phrase:
                    return "后续会诊对同一事项有建议，关联待核实", [source(e)]
    if re.search("观察|监测|随访", sentence):
        return "持续观察或随访，需核实进展", []
    return "暂未匹配到后续记录", []


def plans(events: list[Event], last_round: Event | None, end: datetime, masters: dict) -> list[Row]:
    origins = [e for e in events if e is last_round or (
        e.table == "consultation_record" and e.time >= end - timedelta(hours=72)
    )]
    result, seen = [], set()
    for origin in reversed(origins):
        later = [e for e in events if origin.time < e.time < end]
        for sentence in _SPLIT.split(origin.body):
            sentence = sentence.strip()
            # 长段只截取计划附近的完整分句，避免前面的检验清单被误当成待复查项。
            if len(sentence) > 160 and (verb := _PLAN.search(sentence)):
                cut = max(sentence.rfind(sep, 0, verb.start()) for sep in "，,。；")
                sentence = sentence[cut + 1:].strip()
            key = _normalize(sentence)
            if key in seen or not _PLAN.search(sentence) or _NEGATIVE.search(sentence):
                continue
            if _GENERIC.fullmatch(key):
                continue
            seen.add(key)
            state, evidence = (_lab_receipt(sentence, origin, events, masters)
                               or _follow_up(sentence, later, end))
            result.append(dict(kind="上次交代", text=sentence[:160], state=state,
                               sources=[source(origin), *evidence]))
    return result
