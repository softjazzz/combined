"""单病例查房前要点，独立于正式质控与全病程速读。"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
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
    # 选择器只列时间。回放时不返回目标记录、其他时点列表或未来内容。
    if replay:
        target = parse_time(replay_at)
        if not target or target > end or (admission and target < admission) or not any(
            e.is_round and e.time == target and e.visible <= end
            for e in collect_events(rows, [], replay=False)
        ):
            raise MissingRound
        end = target
    if admission and admission > end:
        admission = None
    if not admission:
        gaps.append("未能确认入院时间")
    events = [
        e for e in collect_events(rows, gaps, replay=replay)
        if (e.visible < end if replay else e.visible <= end)
        and (not admission or e.time >= admission)
    ]
    rounds = [e for e in events if e.is_round]
    last = rounds[-1] if rounds else None
    header = submitted_round_time(rows, admission, end) if replay else None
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
    facts = changes(core, start, anchor, masters, gaps)
    tasks = plans(core, last, end, masters)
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
        ["ward-round-v6", case, mode, window, stamp(start) if window == "round" and (anchor or admission)
         else None, replay_at, facts, tasks, bedside, history, review], ensure_ascii=False, sort_keys=True,
    ).encode()).hexdigest()
    data = dict(
        mode=mode, start=stamp(start), end=stamp(end), anchor=label, version=version,
        day=(end.date() - admission.date()).days + 1 if admission else None,
        round_times=[] if replay else list(dict.fromkeys(stamp(e.time) for e in reversed(rounds))),
        facts=facts, tasks=tasks, bedside=bedside, history=history, review=review,
        reminders=alerts, gaps=list(dict.fromkeys(gaps)),
    )
    # 身份信息只用于出站校验，不序列化进接口。
    return data, registrations + [e.row for e in core]
