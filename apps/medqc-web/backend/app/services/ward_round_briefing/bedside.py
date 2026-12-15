"""窗口内床旁观察与上次查房原文分列。仅截取可追溯的原句，不推断当前状态。"""
from __future__ import annotations

import re
from datetime import datetime

from .facts import source
from .sources import BEDSIDE_ONLY, COURSES, REPORTS, Event, Row, first

_DOCUMENTS = {*BEDSIDE_ONLY, *COURSES, "nursing_record", "consultation_record", "rescue_record"}
_PATTERNS = {
    "术后与管路": r"切口|伤口|术区|敷料|渗[血液]|引流|导管|胃管|拔管|置管|肢端|患肢|负重|下床|活动受限",
    "出入量与排泄": r"出入量|入量|出量|尿量|排尿|小便|大便|排气|排便|尿潴留|导尿|[出入]液量",
    "生命体征": r"(?:体温|血压|心率|脉搏|呼吸频率|血氧|氧饱和度|SpO2|\bBP|\bHR|\bT)[：:=\s为]*\d|生命体征|℃|\d{2,3}/\d{2,3}\s*mmHg",
    "症状与查体": r"主诉|患者诉|自诉|查体|体查|疼痛|腹痛|腹胀|压痛|气促|呼吸困难|咳嗽|咯血|血痰|"
               r"咳血|出血|水肿|呕吐|恶心|头痛|发热|抽动|听力|睡眠|眠可|饮食|进食|食欲|神志|意识|昏迷",
}
_MATCH = [(title, re.compile(pat, re.I)) for title, pat in _PATTERNS.items()]
_SKIP = re.compile(r"签[名字]|住院号|身份证|联系电话|家庭住址|鉴别诊断|告知风险|如有|若有|若出现|如出现")
_ACTION = re.compile(r"^(?:[0-9.、\s]*)(?:建议|拟|计划|注意|嘱|需|密切|继续|定期|监测|观察|复查|必要时|预防)")


def _excerpts(event: Event):
    # 结构化查体优先，病程正文可补充未进入结构化字段的术后观察和出入量。
    parts = [first(event.row, key) for key in ("current_situation", "checkup", "resume_descirption", "case_characteristic")]
    for body in [*parts, event.body]:
        for sentence in re.split(r"[。；;\n]", body):
            sentence = sentence.strip()
            if not sentence or _SKIP.search(sentence) or _ACTION.match(sentence):
                continue
            # 保留完整否定和比较语境，过长的段落交由原文入口核对。
            if len(sentence) > 200:
                continue
            for kind, pattern in _MATCH:
                if pattern.search(sentence):
                    yield dict(kind=kind, text=sentence, sources=[source(event)])
                    break


def observations(events: list[Event], start: datetime, anchor: datetime | None,
                 last: Event | None) -> tuple[list[Row], list[Row]]:
    current, history = {}, []
    for event in reversed(events):
        if event.time < start or (anchor and event.time == start):
            break
        if event.table not in _DOCUMENTS or event is last:
            continue
        for item in _excerpts(event):
            current.setdefault(item["kind"], item)
        if len(current) == len(_MATCH):
            break
    if last:
        # 同一问题允许保留第二句体查或管路状态；不追溯更早查房填空。
        for item in _excerpts(last):
            if item not in history and sum(h["kind"] == item["kind"] for h in history) < 2:
                history.append(item)
            if len(history) == 4:
                break
        if not history:
            history.append(dict(kind="上次查房", text="未提取到明确床旁描述，请核对上次查房原文",
                                sources=[source(last)], reference_only=True))
    return list(current.values()), history


def topic_passages(events: list[Event], start: datetime, anchor: datetime | None):
    """在完整可见文书里逐句找证据，不受事实摘要和床旁分类首句限制。仅用于本地核对。"""
    for event in reversed(events):
        if event.time < start or (anchor and event.time == start):
            break
        if event.table in _DOCUMENTS:
            keys = ("current_situation", "checkup", "resume_descirption", "case_characteristic")
            texts = [first(event.row, k) for k in keys] + [event.body]
        elif event.table in REPORTS[1:]:
            texts = [first(event.row, k) for k in (
                "exam_conclusion", "conclusion", "exam_impression", "impression",
                "diagnosis", "exam_result", "summary_text", "record_content",
            )]
        else:
            continue
        seen = set()
        for text in texts:
            for part in re.split(r"[。；;\n]", text):
                part = part.strip()
                if (part in seen or not 3 <= len(part) <= 220 or _SKIP.search(part)
                        or _ACTION.match(part) or re.search(
                            r"既往史|既往有|家族史|入院前|鉴别|拟(?:予|行|查)|建议|计划|必要时|医师[：:]|医生[：:]|患者姓名", part
                        )):
                    continue
                seen.add(part)
                yield dict(kind="原文摘录", text=part, sources=[source(event)])
