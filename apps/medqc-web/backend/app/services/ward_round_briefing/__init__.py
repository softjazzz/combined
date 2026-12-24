"""单病例查房前要点：统一内部事实构建（BriefContext），GET 投影展示、POST 直接消费。"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any, Literal

from ..clinical_lab_trends import build_lab_trends
from ..frontpage_qc_v2.loader import is_discharge_diagnosis_type
from ..luxian_0609.basic_timeliness_facts import extract_admission_anchor
from .availability import availability, material_window
from .bedside import observations
from .continuity import continuing_items
from .coverage import build_ward_round_coverage
from .facts import (
    changes,
    deadlines,
    detect_reported_labs_missing_details,
    extract_recent_lab_baselines,
    lab_masters,
    lab_masters_from_rows,
    visible_lab_master_rows,
)
from .model import (
    BriefContext,
    Fact,
    FocusEntry,
    ReviewBundle,
    SourceRef,
    stamp,
    validate_source_times,
)
from .plans import plans
from .render import render_brief
from .sources import (
    BEDSIDE_ONLY,
    COURSES,
    LABELS,
    REPORTS,
    Case,
    Row,
    collect_completed_surgeries,
    collect_events,
    collect_inpatient_diagnoses,
    first,
    hospital_now,
    is_row_inactive,
    load_rows,
    load_rows_with_status,
    parse_time,
    record_event_and_visible_time,
    submitted_round_time,
)
from .topics import build_topics

_DEFAULT_LOAD_ROWS = load_rows

Window = Literal["round", "24", "48", "72"]


class MissingRound(ValueError):
    pass


_NARRATIVE_TABLES = {*COURSES, *BEDSIDE_ONLY, "consultation_record", "nursing_record", "rescue_record"}
_SIG_TAIL = re.compile(r"(?:记录医[师生]|主管医[师生]|主治医[师生]|住院医[师生]|医[师生])?签名[：:\s]*[\u4e00-\u9fff]{0,4}[。.]*$")
_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DISCHARGE_TIME_FIELDS = ("discharge_datetime", "discharge_time", "out_datetime", "discharge_date")


def _parse_date_only(value: Any) -> date | None:
    """仅解析精确到日期的出院字段（YYYY-MM-DD 或 date 对象），与精确时间戳严格区分。"""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    match = _DATE_ONLY_RE.fullmatch(value.strip())
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _norm_body(text: str) -> str:
    cleaned = _SIG_TAIL.sub("", text.strip())
    return re.sub(r"[\s，,。；;：:、（）()\-—]+", "", cleaned)


def _same_body(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b or (min(len(a), len(b)) >= 12 and (a in b or b in a)):
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.72


def _stable_value(obj: Any) -> Any:
    """将内部不可变对象确定性归一化，确保版本号不受集合/时间/Decimal 顺序波动影响。"""
    if isinstance(obj, datetime):
        return stamp(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return format(obj.normalize(), "f")
    if isinstance(obj, (set, frozenset)):
        return sorted(_stable_value(x) for x in obj)
    if isinstance(obj, (list, tuple)):
        return [_stable_value(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _stable_value(v) for k, v in sorted(obj.items())}
    if isinstance(obj, SourceRef):
        return [obj.table, obj.document_id, obj.title, stamp(obj.event_time), stamp(obj.visible_time), obj.role, obj.span]
    if isinstance(obj, (Fact, FocusEntry)):
        # 自动纳入全部业务字段（含 lab_remark / reference_range 等展示与排序字段），避免手写清单遗漏。
        return {k: _stable_value(getattr(obj, k)) for k in sorted(obj.__dataclass_fields__)}
    if hasattr(obj, "__dataclass_fields__"):
        return {k: _stable_value(getattr(obj, k)) for k in sorted(obj.__dataclass_fields__)}
    return obj


def _dx_sort_key(row: Row, idx: int) -> tuple[int, int, int]:
    main_flag = str(row.get("main_diagnosis_flag") or row.get("main_flag") or row.get("is_main") or "").strip().lower()
    is_main = 0 if main_flag in ("1", "true", "y", "yes", "是", "主诊断", "主要诊断") else 1
    no_raw = first(row, "diagnosis_no", "diag_no", "seq_no", "sort_no")
    try:
        seq = int(no_raw) if no_raw else 9999
    except ValueError:
        seq = 9999
    return (is_main, seq, idx)


def _build_visible_diagnoses(
    rows: dict[str, list[Row]],
    *,
    mode: Literal["live", "discharged", "replay"],
    end: datetime,
    replay: bool,
) -> dict[str, Any]:
    """按权限与回放截点提取左侧患者资料栏可见诊断；历史回放严禁提前透出后续出院诊断。"""
    adm_items: list[tuple[tuple[int, int, int], str]] = []
    dis_items: list[tuple[tuple[int, int, int], str]] = []

    for idx, raw_row in enumerate(rows.get("diagnosis", [])):
        row = dict(raw_row)
        if is_row_inactive(row):
            continue
        name = first(row, "diagnosis_name", "diag_name", "disease_name", "diagnosis_desc", "diagnosis")
        if not name:
            continue
        dtype = first(row, "diagnosis_type", "diag_type", "type_name")
        ev_t, vis_t = record_event_and_visible_time(
            row,
            event_fields=("diagnosis_datetime", "diagnosis_time", "record_datetime", "document_time", "create_time"),
            replay=replay,
        )
        if replay:
            if ev_t is None or vis_t is None or ev_t >= end or vis_t >= end:
                continue
        elif vis_t is not None and vis_t > end:
            continue

        if is_discharge_diagnosis_type(dtype):
            if not replay:
                dis_items.append((_dx_sort_key(row, idx), name))
        elif "入院" in dtype or dtype in ("初步诊断", "门急诊诊断", "修正诊断"):
            adm_items.append((_dx_sort_key(row, idx), name))

    adm_list = list(dict.fromkeys(text for _, text in sorted(adm_items, key=lambda x: x[0])))
    dis_list = list(dict.fromkeys(text for _, text in sorted(dis_items, key=lambda x: x[0])))

    if not adm_list:
        for raw_row in rows.get("admission_record", []):
            row = dict(raw_row)
            if is_row_inactive(row):
                continue
            ev_t, vis_t = record_event_and_visible_time(
                row,
                event_fields=("record_datetime", "document_time", "record_time", "admission_datetime"),
                replay=replay,
            )
            if ev_t is None or vis_t is None:
                continue
            if (vis_t >= end or ev_t >= end) if replay else (vis_t > end or ev_t > end):
                continue
            raw_adm = first(row, "admission_diagnosis", "preliminary_diagnosis", "initial_diagnosis")
            if raw_adm:
                adm_list = [seg.strip() for seg in re.split(r"[\r\n；;]+", raw_adm) if seg.strip()]
                break

    return {
        "admission_dx": "\n".join(adm_list),
        "discharge_dx": "" if replay else "\n".join(dis_list),
        "discharge_dx_locked": bool(dis_list) and not replay,
        "admission_dx_count": len(adm_list),
        "discharge_dx_count": 0 if replay else len(dis_list),
        "discharge_dx_hidden_for_replay": replay,
        "mode": mode,
    }


def build_brief_context(
    case: Case,
    window: Window,
    replay_at: str = "",
    *,
    now: datetime | None = None,
) -> BriefContext:
    """GET 与 POST 唯一共享构建函数：产出内部结构化 BriefContext，不做提前展示字典转换。"""
    table_statuses: dict[str, dict[str, Any]] = {}
    source_statuses: dict[str, dict[str, Any]] = {}
    if load_rows is _DEFAULT_LOAD_ROWS:
        rows, gaps, table_statuses = load_rows_with_status(case)
    else:
        rows, gaps = load_rows(case)
        if isinstance(rows, dict):
            raw_ts = rows.get("__table_statuses__")
            if isinstance(raw_ts, dict):
                table_statuses = dict(raw_ts)
            raw_ss = rows.get("__source_statuses__")
            if isinstance(raw_ss, dict):
                source_statuses = dict(raw_ss)
    now = now or hospital_now()
    registrations = rows.get("inpat_registration", [])
    admission = extract_admission_anchor(
        registration_rows=registrations,
        admission_rows=rows.get("admission_record", []),
        discharge_rows=[],
        allow_date_fallback=False,
    ).anchor_time
    reg_discharge = min(
        (t for r in registrations if (t := parse_time(first(r, "discharge_datetime", "discharge_time")))),
        default=None,
    )
    fallback_exact_discharge: datetime | None = None
    fallback_date_only: date | None = None
    if reg_discharge is None:
        exact_candidates = [
            t
            for table_name in ("discharge_record", "mr")
            for r in rows.get(table_name, [])
            for field in _DISCHARGE_TIME_FIELDS
            if (t := parse_time(r.get(field))) is not None and (admission is None or t >= admission)
        ]
        if exact_candidates:
            fallback_exact_discharge = min(exact_candidates)
        else:
            date_candidates = [
                d
                for table_name in ("inpat_registration", "discharge_record", "mr")
                for r in rows.get(table_name, [])
                for field in _DISCHARGE_TIME_FIELDS
                if (d := _parse_date_only(r.get(field))) is not None
                and (admission is None or d >= admission.date())
            ]
            if date_candidates:
                fallback_date_only = min(date_candidates)

    exact_discharge = reg_discharge or fallback_exact_discharge
    if exact_discharge is not None:
        # 无论来自住院登记还是出院记录/病案首页，只要具备精确出院时间戳，一律严格以出院时间封顶
        end = min(exact_discharge, now)
        is_discharged = exact_discharge <= now
    elif fallback_date_only is not None:
        # 仅当所有来源都只精确到日期时，按出院当日结束封顶并显式记录回退语义
        date_only_end = datetime(
            fallback_date_only.year, fallback_date_only.month, fallback_date_only.day, 23, 59, 59
        )
        end = min(date_only_end, now)
        is_discharged = fallback_date_only <= now.date()
        gaps.append("出院时间仅精确到日期，已按出院当日结束封顶")
    else:
        end = now
        is_discharged = False
    replay = bool(replay_at)
    target_ids: set[str] = set()
    target_bodies: dict[str, list[str]] = {}
    replay_conflicts: list[dict[str, str]] = []

    if replay:
        target = parse_time(replay_at)
        targets = [
            e
            for e in collect_events(rows, [], replay=False)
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

    visible_master_rows = visible_lab_master_rows(rows.get("labtest_master", []), end, replay)
    masters = lab_masters_from_rows(visible_master_rows)
    visible_lab_docs: list[Row] = [
        {
            **m,
            "document_type": "labtest_master",
        }
        for m in visible_master_rows
    ]
    for e in events:
        if e.table == "labtest_item_report":
            visible_lab_docs.append(
                {
                    **e.row,
                    "document_type": "labtest_item_report",
                    "report_time": stamp(e.time),
                    "document_id": e.doc_id,
                    "source_title": e.title,
                }
            )
    unified_lab_trends = build_lab_trends(visible_lab_docs, admitted_at=admission, only_abnormal=False)

    bedside_raw, history_raw = observations(events, start, anchor, last)
    bedside_valid = [item for item in bedside_raw if validate_source_times(item, end, replay=replay)]
    history_valid = [item for item in history_raw if validate_source_times(item, end, replay=replay)]

    core = [e for e in events if e.table not in BEDSIDE_ONLY]
    facts_raw = changes(core, start, anchor, masters, gaps, end=end, replay=replay)
    recent_surgeries_valid = [
        item
        for item in collect_completed_surgeries(rows, admission, end, replay=replay)
        if validate_source_times(item, end, replay=replay)
    ]
    active_diagnoses_valid = [
        item
        for item in collect_inpatient_diagnoses(rows, events, admission, end, replay=replay)
        if validate_source_times(item, end, replay=replay)
    ]
    recent_lab_baselines_valid = [
        item
        for item in extract_recent_lab_baselines(core, start, anchor, masters, facts_raw, end=end, replay=replay)
        if validate_source_times(item, end, replay=replay)
    ]
    reported_missing_labs_valid = [
        item
        for item in detect_reported_labs_missing_details(masters, core, start, end, replay=replay)
        if validate_source_times(item, end, replay=replay)
    ]
    if reported_missing_labs_valid:
        gaps.append("检验主表显示部分检验已于截点前回报，但检验明细表缺失对应数值，请在 LIS 核对结果")
    plan_events = core + [e for e in events if e.table == "transfer_in_record"]
    tasks_valid = [
        item
        for item in plans(plan_events, last, end, masters, replay=replay)
        if validate_source_times(item, end, replay=replay)
    ]

    long_window = window == "round" and (not anchor or end - start > timedelta(days=7))
    (
        tagged_facts,
        tagged_bedside,
        specialty,
        stage,
        basis,
        _preferred,
        topics_list,
        checks_list,
    ) = build_topics(
        events,
        last,
        admission,
        end,
        facts_raw,
        bedside_valid,
        tasks_valid,
        start=start,
        anchor=anchor,
        long_window=long_window,
        surgeries=recent_surgeries_valid,
    )

    materials = list(material_window(events, start, anchor, end, long_window))
    continuing_list = [
        item
        for item in continuing_items(materials, last)
        if validate_source_times(item.origin, end, replay=replay)
        and (item.progress is None or validate_source_times(item.progress, end, replay=replay))
    ]
    avail = availability(materials, tagged_facts, tasks_valid, tagged_bedside, topics_list)
    if any(f.background_only for f in tagged_facts):
        gaps.append("窗口较长，超过 72 小时的事件只作背景，仍可在事实区核对")

    alerts = deadlines(events, admission, end, gaps)
    mode: Literal["live", "discharged", "replay"] = (
        "replay" if replay else ("discharged" if is_discharged else "live")
    )
    material_coverage = build_ward_round_coverage(
        rows,
        events,
        gaps=gaps,
        mode=mode,
        start=start,
        end=end,
        replay=replay,
        refreshed_at=now,
        anchor=anchor,
        table_statuses=table_statuses,
        source_statuses=source_statuses,
    )
    visible_diagnoses = _build_visible_diagnoses(rows, mode=mode, end=end, replay=replay)
    review_bundle = ReviewBundle(
        specialty=specialty,
        stage=stage,
        basis=basis,
        topics=tuple(topics_list),
        checks=tuple(checks_list),
        continuing=tuple(continuing_list),
        availability=avail,
    )
    stable_start = stamp(start) if window == "round" and (anchor or admission) else None
    version_material = [
        "ward-round-v9",
        case,
        mode,
        window,
        stable_start,
        replay_at,
        _stable_value(tagged_facts),
        _stable_value(tasks_valid),
        _stable_value(tagged_bedside),
        _stable_value(history_valid),
        _stable_value(review_bundle),
        _stable_value(recent_surgeries_valid),
        _stable_value(active_diagnoses_valid),
        _stable_value(recent_lab_baselines_valid),
        _stable_value(reported_missing_labs_valid),
        replay_conflicts,
    ]
    version = hashlib.sha256(json.dumps(version_material, ensure_ascii=False, sort_keys=True).encode("utf8")).hexdigest()

    return BriefContext(
        case=case,
        mode=mode,
        window=window,
        replay_at=replay_at,
        start=start,
        end=end,
        anchor=label,
        version=version,
        day=(end.date() - admission.date()).days + 1 if admission else None,
        round_times=() if replay else tuple(dict.fromkeys(stamp(e.time) for e in reversed(rounds))),
        facts=tuple(tagged_facts),
        tasks=tuple(tasks_valid),
        bedside=tuple(tagged_bedside),
        history=tuple(history_valid),
        review=review_bundle,
        reminders=tuple(alerts),
        gaps=tuple(dict.fromkeys(gaps)),
        replay_conflicts=tuple(replay_conflicts),
        lab_trends=unified_lab_trends,
        material_coverage=material_coverage,
        diagnoses=visible_diagnoses,
        recent_surgeries=tuple(recent_surgeries_valid),
        active_diagnoses=tuple(active_diagnoses_valid),
        recent_lab_baselines=tuple(recent_lab_baselines_valid),
        reported_labs_missing_details=tuple(reported_missing_labs_valid),
    )


def build_brief(
    case: Case,
    window: Window,
    replay_at: str = "",
    *,
    now: datetime | None = None,
) -> Row:
    """兼容展示入口：内部委托 build_brief_context，仅在出口投影为 RoundBrief 字典。"""
    return render_brief(build_brief_context(case, window, replay_at, now=now))
