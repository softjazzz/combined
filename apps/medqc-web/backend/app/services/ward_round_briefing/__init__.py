"""单病例查房前要点，独立于正式质控与全病程速读。"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Literal

from ..luxian_0609.basic_timeliness_facts import extract_admission_anchor
from .availability import availability, material_window
from .bedside import observations
from .continuity import continuing_items
from .facts import changes, deadlines, lab_masters, stamp
from .plans import plans
from .sources import (
    BEDSIDE_ONLY, COURSES, LABELS, REPORTS, Case, Row, collect_events, first, hospital_now, load_rows, parse_time,
    submitted_round_time,
)
from .topics import build_topics

Window = Literal["round", "24", "48", "72"]


class MissingRound(ValueError):
    pass


_NARRATIVE_TABLES = {*COURSES, *BEDSIDE_ONLY, "consultation_record", "nursing_record", "rescue_record"}
_SIG_TAIL = re.compile(r"(?:记录医[师生]|主管医[师生]|主治医[师生]|住院医[师生]|医[师生])?签名[：:\s]*[\u4e00-\u9fff]{0,4}[。.]*$")


def _norm_body(text: str) -> str:
    cleaned = _SIG_TAIL.sub("", text.strip())
    return re.sub(r"[\s，,。；;：:、（）()\-—]+", "", cleaned)


def _same_body(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b or (min(len(a), len(b)) >= 12 and (a in b or b in a)):
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.72


def build_brief(case: Case, window: Window, replay_at: str = "",
                *, now: datetime | None = None) -> tuple[Row, list[Row]]:
    rows, gaps = load_rows(case)
    now = now or hospital_now()
    registrations = rows.get("inpat_registration", [])
    admission = extract_admission_anchor(
        registration_rows=registrations, admission_rows=rows.get("admission_record", []),
        discharge_rows=[], allow_date_fallback=False,
    ).anchor_time
    discharge = min((t for r in registrations if (
        t := parse_time(first(r, "discharge_datetime", "discharge_time"))
    )), default=None)
    end = min(discharge, now) if discharge else now
    replay = bool(replay_at)
    target_ids: set[str] = set()
    target_bodies: dict[str, list[str]] = {}
    replay_conflicts: list[Row] = []
    # 选择器只列时间。回放时不返回目标记录、跨表同号副本、其他时点列表或未来内容。
    if replay:
        target = parse_time(replay_at)
        targets = [
            e for e in collect_events(rows, [], replay=False)
            if e.is_round and target and e.time == target and e.visible <= end
        ]
        if not target or target > end or (admission and target < admission) or not targets:
            raise MissingRound
        for item in targets:
            if item.doc_id:
                target_ids.add(item.doc_id)
                target_bodies.setdefault(item.doc_id, []).append(_norm_body(item.body))
        end = target
    if admission and admission > end:
        admission = None
    if not admission:
        gaps.append("未能确认入院时间")
    events = []
    for e in collect_events(rows, gaps, replay=replay):
        if not (e.visible < end if replay else e.visible <= end):
            continue
        if admission and e.time < admission:
            continue
        if replay and target_ids and e.table in _NARRATIVE_TABLES and e.doc_id in target_ids:
            cand_norm = _norm_body(e.body)
            if any(_same_body(cand_norm, tb) for tb in target_bodies.get(e.doc_id, ())):
                gaps.append("已隔离与回放目标同号的跨表重复病程")
            else:
                gaps.append("检测到与回放目标同号但正文不一致的记录，已隔离，不纳入本次回放")
                replay_conflicts.append(
                    dict(document_id=e.doc_id, table=e.table, time=stamp(e.time), reason="same_id_different_body")
                )
            continue
        events.append(e)
    rounds = [e for e in events if e.is_round]
    last = rounds[-1] if rounds else None
    header = submitted_round_time(rows, admission, end, excluded_ids=target_ids) if replay else None
    if header and (not last or header > last.time):
        last = None
        gaps.append("上次查房已提交，仅采用记录时间，历史正文版本无法核实")
    anchor = (last.time if last else header) if window == "round" else None
    if anchor:
        start, label = anchor, last.title if last else "上次查房（仅时间）"
    elif window == "round" and admission:
        start, label = admission, "入院以来"
        gaps.append("未定位到上次查房，已从入院时间起算")
    else:
        hours = 24 if window == "round" else int(window)
        start, label = end - timedelta(hours=hours), f"近 {hours} 小时"
        if admission and admission > start:
            start, label = admission, "入院以来"
        if window == "round":
            gaps.append("查房与入院时间不明，已使用近 24 小时")

    for key in (*REPORTS, "crisis_value_record", "nursing_record", "inpat_nondrug_order", "inpat_drug_order"):
        if key in rows and not any(e.table == key for e in events):
            gaps.append(f"未取得{LABELS[key]}数据")
    masters = lab_masters(rows.get("labtest_master", []), end, replay)
    bedside, history = observations(events, start, anchor, last)
    core = [e for e in events if e.table not in BEDSIDE_ONLY]
    facts = changes(core, start, anchor, masters, gaps, end=end, replay=replay)
    plan_events = core + [e for e in events if e.table == "transfer_in_record"]
    tasks = plans(plan_events, last, end, masters, replay=replay)
    # 回退出发点过早或查房间隔超过一周时，保留完整明细，近期重点只取 72 小时。
    long_window = window == "round" and (not anchor or end - start > timedelta(days=7))
    review = build_topics(events, last, admission, end, facts, bedside, tasks,
                          start=start, anchor=anchor, long_window=long_window)
    materials = list(material_window(events, start, anchor, end, long_window))
    review["continuing"] = continuing_items(materials, last)
    review["availability"] = availability(materials, facts, tasks, bedside, review)
    if any(f.get("background_only") for f in facts):
        gaps.append("窗口较长，超过 72 小时的事件只作背景，仍可在事实区核对")
    alerts = deadlines(events, admission, end, gaps)
    mode = "replay" if replay else ("discharged" if discharge and discharge <= now else "live")
    # 滚动窗口以实际纳入的事实决定缓存失效，不因每秒移动而重调模型。
    version = hashlib.sha256(json.dumps(
        ["ward-round-v7", case, mode, window, stamp(start) if window == "round" and (anchor or admission)
         else None, replay_at, facts, tasks, bedside, history, review, replay_conflicts],
        ensure_ascii=False, sort_keys=True,
    ).encode()).hexdigest()
    data = dict(
        mode=mode, start=stamp(start), end=stamp(end), anchor=label, version=version,
        day=(end.date() - admission.date()).days + 1 if admission else None,
        round_times=[] if replay else list(dict.fromkeys(stamp(e.time) for e in reversed(rounds))),
        facts=facts, tasks=tasks, bedside=bedside, history=history, review=review,
        reminders=alerts, gaps=list(dict.fromkeys(gaps)),
    )
    if replay_conflicts:
        data["replay_conflicts"] = replay_conflicts
    # 身份信息只用于出站校验，不序列化进接口。
    return data, registrations + [e.row for e in core]
