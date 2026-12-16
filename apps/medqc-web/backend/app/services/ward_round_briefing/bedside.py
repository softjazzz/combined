"""窗口内床旁观察与上次查房原文分列（统一产出不可变 Fact，仅截取可追溯原句）。"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Iterator

from .model import Fact, make_stable_id, stamp
from .sources import BEDSIDE_ONLY, COURSES, REPORTS, Event, first

_DOCUMENTS = {*BEDSIDE_ONLY, *COURSES, "nursing_record", "consultation_record", "rescue_record"}
_PATTERNS = {
    "术后与管路": r"切口|伤口|术区|敷料|渗[血液]|引流|胸管|闭式引流|导管|胃管|拔管|置管|肢端|患肢|负重|下床|活动受限|无创(?:辅助)?通气|呼吸机|气管插管|高流量吸氧",
    "出入量与排泄": r"出入量|入量|出量|尿量|排尿|小便|大便|排气|排便|尿潴留|导尿|[出入]液量",
    "生命体征": r"(?:体温|血压|心率|脉搏|呼吸频率|血氧|氧饱和度|氧合|SpO2|\bBP|\bHR|\bT)[：:=\s为]*\d|生命体征|℃|\d{2,3}/\d{2,3}\s*mmHg|氧合(?:下降|较前|偏低|差)",
    "症状与查体": r"主诉|患者诉|自诉|查体|体查|疼痛|腹痛|腹胀|压痛|气促|呼吸困难|咳嗽|咯血|血痰|"
    r"咳血|出血|水肿|呕吐|恶心|头痛|发热|抽动|听力|睡眠|眠可|饮食|进食|食欲|神志|意识|昏迷",
}
_MATCH = [(title, re.compile(pat, re.I)) for title, pat in _PATTERNS.items()]
_SKIP = re.compile(r"签[名字]|住院号|身份证|联系电话|家庭住址|鉴别诊断|告知风险|如有|若有|若出现|如出现")
_ACTION = re.compile(r"^(?:[0-9.、\s]*)(?:建议|拟|计划|注意|嘱|需|密切|继续|定期|监测|观察|复查|必要时|预防)")
_CHEST_AIR_LEAK = re.compile(
    r"(?:胸管|胸腔(?:闭式)?引流(?:管)?|引流管?|闭式引流|水封瓶)[^，,。；;]{0,10}排气|排气[^，,。；;]{0,6}(?:通畅|气泡|水柱|溢出)"
)
_SECTION_HEAD = re.compile(
    r"(?:^|[\n。；;])\s*(?P<head>既往史|现病史|入院经过|转科前经过|转出前经过|病史摘要|"
    r"转入情况|入科情况|目前情况|当前情况|入科查体|今日查房|专科检查|"
    r"诊疗计划|转入后计划|下一步计划|处理意见|治疗计划)\s*[：:]"
)
_HISTORY_HEADS = {"既往史", "现病史", "入院经过", "转科前经过", "转出前经过", "病史摘要"}
_CURRENT_HEADS = {"转入情况", "入科情况", "目前情况", "当前情况", "入科查体", "今日查房", "专科检查"}
_PLAN_HEADS = {"诊疗计划", "转入后计划", "下一步计划", "处理意见", "治疗计划"}


def split_clinical_sections(body: str) -> dict[str, list[str]]:
    """按显式段落标题拆分当前情况、历史经过和计划，避免转入记录里的当前氧合/通气被历史埋没。"""
    matches = list(_SECTION_HEAD.finditer(body))
    if not matches:
        return {"current": [body], "history": [], "plan": []}
    sections: dict[str, list[str]] = {"current": [], "history": [], "plan": []}
    lead = body[: matches[0].start()].strip()
    if lead:
        sections["current"].append(lead)
    for i, m in enumerate(matches):
        head = m.group("head")
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        chunk = body[m.end() : end].strip()
        if not chunk:
            continue
        if head in _HISTORY_HEADS:
            sections["history"].append(chunk)
        elif head in _PLAN_HEADS:
            sections["plan"].append(chunk)
        else:
            sections["current"].append(chunk)
    return sections


def _prioritized_bodies(event: Event) -> list[str]:
    parts = [first(event.row, key) for key in ("current_situation", "checkup", "resume_descirption", "case_characteristic")]
    sections = split_clinical_sections(event.body)
    if sections["history"] or sections["plan"]:
        return [*parts, *sections["current"]]
    return [*parts, event.body]


def _excerpts(event: Event) -> Iterator[Fact]:
    for body in _prioritized_bodies(event):
        for sentence in re.split(r"[。；;\n]", body):
            sentence = sentence.strip()
            if not sentence or _SKIP.search(sentence) or _ACTION.match(sentence):
                continue
            if len(sentence) > 200:
                continue
            for kind, pattern in _MATCH:
                target = _CHEST_AIR_LEAK.sub("", sentence) if kind == "出入量与排泄" else sentence
                if pattern.search(target):
                    yield Fact(
                        fact_id=make_stable_id("bed", event.table, kind, stamp(event.time), sentence, event.doc_id),
                        kind=kind,
                        event_time=event.time,
                        sources=(event.source_ref("current"),),
                        local_text=sentence,
                    )
                    break


def observations(
    events: list[Event],
    start: datetime,
    anchor: datetime | None,
    last: Event | None,
) -> tuple[list[Fact], list[Fact]]:
    current: dict[str, Fact] = {}
    history: list[Fact] = []
    for event in reversed(events):
        if event.time < start or (anchor and event.time == start):
            break
        if event.table not in _DOCUMENTS or event is last:
            continue
        for item in _excerpts(event):
            current.setdefault(item.kind, item)
        if len(current) == len(_MATCH):
            break
    if last:
        seen_keys: set[tuple[str, str]] = set()
        for item in _excerpts(last):
            key = (item.kind, item.local_text)
            if key not in seen_keys and sum(h.kind == item.kind for h in history) < 2:
                seen_keys.add(key)
                history.append(item)
            if len(history) == 4:
                break
        if not history:
            history.append(
                Fact(
                    fact_id=make_stable_id("hist-ref", last.table, stamp(last.time), last.doc_id),
                    kind="上次查房",
                    event_time=last.time,
                    sources=(last.source_ref("current"),),
                    local_text="未提取到明确床旁描述，请核对上次查房原文",
                    reference_only=True,
                )
            )
    return list(current.values()), history


def topic_passages(events: list[Event], start: datetime, anchor: datetime | None) -> Iterator[Fact]:
    """在完整可见文书里逐句找证据，不受事实摘要和床旁分类首句限制。仅用于本地核对。"""
    for event in reversed(events):
        if event.time < start or (anchor and event.time == start):
            break
        if event.table in _DOCUMENTS:
            texts = _prioritized_bodies(event)
        elif event.table in REPORTS[1:]:
            texts = [
                first(event.row, k)
                for k in (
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
            continue
        seen: set[str] = set()
        for text in texts:
            for part in re.split(r"[。；;\n]", text):
                part = part.strip()
                if (
                    part in seen
                    or not 3 <= len(part) <= 220
                    or _SKIP.search(part)
                    or _ACTION.match(part)
                    or re.search(
                        r"既往史|既往有|家族史|入院前|鉴别|拟(?:予|行|查)|建议|计划|必要时|医师[：:]|医生[：:]|患者姓名",
                        part,
                    )
                ):
                    continue
                seen.add(part)
                yield Fact(
                    fact_id=make_stable_id("passage", event.table, stamp(event.time), part, event.doc_id),
                    kind="原文摘录",
                    event_time=event.time,
                    sources=(event.source_ref("current"),),
                    local_text=part,
                )
