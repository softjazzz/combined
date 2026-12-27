"""查房驾驶舱确定性汇总：自动临床计时、昨日计划四态追踪与窗口新增异常清单（0 LLM）。

临床与合规原则：
1. 全部基于已有权威 CDM 记录确定性计算，无可靠时间戳时不输出猜测天数；
2. 计时与待办仅展示中性经过时长，不自行设定统一临床超期红线；
3. 昨日计划严格区分「已见匹配报告/执行证据」「已开单，待结果」「暂未找到记录」三类系统态，
   绝不因出现无关新病程即自动核销；第 4 态「医生已核实」由医生在会话内主动确认。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Mapping, Sequence

from ..luxian_0609.key_antimicrobial_catalog import key_antimicrobials_in_order
from .model import Fact, make_stable_id, stamp
from .render import render_source
from .sources import Event, Row, first, parse_time, visible_order_status

_SHANGHAI_TZ = timezone(timedelta(hours=8))
_INACTIVE_STATUSES = frozenset(
    {"已撤销", "撤销", "作废", "已作废", "取消", "已取消", "草稿", "未审核", "未发布"}
)
_ORDER_STOPPED_RE = re.compile(r"停止|已停止|停用|已停用|终止|已终止|取消|已取消|撤销|已撤销|作废|已作废")
_TEMP_ORDER_RE = re.compile(r"临|临时|临时医嘱|stat|once", re.IGNORECASE)
_MICRO_RE = re.compile(r"培养|药敏|细菌|真菌|微生物|病原|革兰|球菌|杆菌")
_STRICT_NEGATIVE_MICRO_RE = re.compile(
    r"无细菌生长|未见细菌生长|未见致病菌|未检出致病菌|未检出细菌|无菌生长|未培养出细菌|未培养出|培养阴性|正常菌群"
)
_PATHOGEN_ORGANISM_RE = re.compile(
    r"球菌|杆菌|念珠菌|曲霉|真菌|埃希|克雷伯|假单胞|不动杆菌|葡萄球菌|链球菌|肠球菌|变形杆菌|嗜血杆菌|鲍曼|肺炎|金葡|大肠"
)
_NORMAL_CLAUSE_RE = re.compile(
    r"^(?:[\u4e00-\u9fa5A-Za-z0-9·、及与和/（）()]{0,16})?(?:均)?(?:未见明显异常|未见异常|大致正常|无明显异常|未见明确异常|未见确切异常|正常范围|正常心电图|正常|窦性心律)$"
)
_POSITIVE_EXAM_CUE_RE = re.compile(
    r"实变|积液|结节|肿块|占位|梗死|出血|骨折|狭窄|扩张|增厚|渗出|感染|炎症|水肿|囊肿|结石|积水|血栓|栓塞|转移|肿瘤|癌|瘤|缺血|病变|阴影|高密度|低密度|混浊|气胸|胸腔|心包"
)
_PLAN_CANCELED_OR_STOPPED_RE = re.compile(r"取消|撤销|作废|停止|停用|终止")
_CRITICAL_FLAGS = frozenset({"HH", "LL", "PL", "PH", "CRIT", "危急", "危急值"})

_SURGERY_TIME_FIELDS = (
    "surgery_end_time",
    "surgery_end_datetime",
    "operation_end_time",
    "operation_end_datetime",
    "surgery_begin_time",
    "surgery_begin_datetime",
    "surgery_start_time",
    "operation_begin_time",
    "operation_start_time",
    "surgery_start_datetime",
    "operation_start_datetime",
    "surgery_datetime",
    "operation_datetime",
    "surgery_time",
    "operation_time",
)
_ANESTHESIA_TIME_FIELDS = (
    "surgery_end_datetime",
    "anesthesia_end_datetime",
    "surgery_begin_datetime",
    "anesthesia_begin_datetime",
    "leave_operateroom_datetime",
    "anesthesia_end_time",
    "anesthesia_start_time",
    "anesthesia_start_datetime",
    "anesthesia_datetime",
)
_SURGERY_NAME_FIELDS = ("surgery_name", "operation_name", "procedure_name", "document_title")
_ORDER_START_FIELDS = ("planned_start_datetime", "start_datetime", "prescribed_datetime")
_ORDER_ACTUAL_STOP_FIELDS = ("stop_datetime", "end_datetime", "canceled_datetime", "cancel_datetime")
_ORDER_PLANNED_END_FIELDS = ("planned_end_datetime",)


def _as_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(_SHANGHAI_TZ).replace(tzinfo=None)
    return dt


def _opt_naive(dt: datetime | None) -> datetime | None:
    return _as_naive(dt) if dt is not None else None


def _desc_time_sort_key(dt: datetime) -> tuple[int, int]:
    """跨平台（含 Windows 1970 年前脏时间戳安全）的降序时间排序键。"""
    naive = _as_naive(dt)
    return (-naive.toordinal(), -(naive.hour * 3600 + naive.minute * 60 + naive.second))


@dataclass(frozen=True)
class CockpitBundle:
    clinical_timers: tuple[Row, ...]
    plan_tracking: Row
    new_abnormal_alerts: tuple[Row, ...]
    data_updated_at: str


def _row_is_inactive(row: Mapping[str, Any]) -> bool:
    for field in ("document_status", "report_status", "exam_result_status", "surgery_status", "status", "order_status"):
        val = first(dict(row), field)
        if val in _INACTIVE_STATUSES:
            return True
    return False


def _row_visible_before(row: Mapping[str, Any], end: datetime, *, replay: bool) -> bool:
    end_naive = _as_naive(end)
    fields = (
        "submit_datetime",
        "submit_time",
        "physician_sign_datetime",
        "available_at",
        *(("last_modified_datetime", "update_time", "create_time") if replay else ()),
    )
    for field in fields:
        raw = row.get(field)
        if not raw:
            continue
        dt = parse_time(raw)
        if dt is None:
            continue
        dt = _as_naive(dt)
        if (dt >= end_naive) if replay else (dt > end_naive):
            return False
    return True


def _format_elapsed_days(days: int, *, zero_label: str, unit_prefix: str) -> str:
    if days <= 0:
        return zero_label
    return f"{unit_prefix}第 {days} 天"


def _latest_surgery_anchor(
    rows: Mapping[str, Sequence[Row]],
    admission: datetime | None,
    end: datetime,
    *,
    replay: bool,
) -> tuple[datetime, str, str, str] | None:
    """跨手术记录与麻醉记录提取最新有效手术时间戳；无可靠时间返回 None。"""
    end_naive = _as_naive(end)
    admit_naive = _opt_naive(admission)
    candidates: list[tuple[datetime, int, str, str, str]] = []
    for table, table_pref, fields in (
        ("surgery_record", 1, _SURGERY_TIME_FIELDS),
        ("anesthesia_record", 0, _ANESTHESIA_TIME_FIELDS),
    ):
        for row in rows.get(table, ()):
            if _row_is_inactive(row) or not _row_visible_before(row, end_naive, replay=replay):
                continue
            dt: datetime | None = None
            for field in fields:
                parsed = parse_time(row.get(field))
                if parsed is not None:
                    dt = _as_naive(parsed)
                    break
            if dt is None:
                continue
            if (dt >= end_naive) if replay else (dt > end_naive):
                continue
            if admit_naive is not None and dt < admit_naive:
                continue
            doc_id = first(row, "document_id", "surgery_id", "anesthesia_id", "id")
            name = first(row, *_SURGERY_NAME_FIELDS) or ("手术记录" if table == "surgery_record" else "麻醉记录")
            candidates.append((dt, table_pref, table, doc_id, name))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    dt, _pref, table, doc_id, name = candidates[-1]
    return dt, table, doc_id, name


def _is_temporary_order(row: Mapping[str, Any]) -> bool:
    indicator = first(dict(row), "repeat_indicator", "order_type", "order_class")
    if not indicator:
        return False
    if indicator == "0":
        return True
    return bool(_TEMP_ORDER_RE.search(indicator))


def _active_key_antimicrobial_anchor(
    rows: Mapping[str, Sequence[Row]],
    admission: datetime | None,
    end: datetime,
    *,
    replay: bool,
) -> tuple[datetime, str, str] | None:
    """提取持续在用重点抗菌药物的最早起用时间：(start_dt, drug_name, order_id)。"""
    end_naive = _as_naive(end)
    admit_naive = _opt_naive(admission)
    active_starts: list[tuple[datetime, str, str]] = []
    for row in rows.get("inpat_drug_order", ()):
        if not _row_visible_before(row, end_naive, replay=replay):
            continue
        if _is_temporary_order(row):
            continue
        matched_drugs = key_antimicrobials_in_order(row)
        if not matched_drugs:
            continue
        status = visible_order_status(dict(row), end_naive, replay=replay)
        if status and _ORDER_STOPPED_RE.search(status):
            continue
        if replay:
            prescribed_dt = parse_time(row.get("prescribed_datetime"))
            if prescribed_dt is not None and _as_naive(prescribed_dt) >= end_naive:
                continue
        start_dt = next(
            (_as_naive(parsed) for f in _ORDER_START_FIELDS if (parsed := parse_time(row.get(f))) is not None),
            None,
        )
        if start_dt is None:
            continue
        if (start_dt >= end_naive) if replay else (start_dt > end_naive):
            continue
        if admit_naive is not None and start_dt < admit_naive:
            continue
        actual_stop = next(
            (_as_naive(parsed) for f in _ORDER_ACTUAL_STOP_FIELDS if (parsed := parse_time(row.get(f))) is not None),
            None,
        )
        if actual_stop is not None and actual_stop <= end_naive:
            continue
        planned_end = next(
            (_as_naive(parsed) for f in _ORDER_PLANNED_END_FIELDS if (parsed := parse_time(row.get(f))) is not None),
            None,
        )
        if planned_end is not None and planned_end <= end_naive:
            continue
        order_id = first(row, "order_id", "document_id", "id")
        active_starts.append((start_dt, matched_drugs[0], order_id))
    if not active_starts:
        return None
    active_starts.sort(key=lambda item: item[0])
    return active_starts[0]


def build_clinical_timers(
    *,
    admission: datetime | None,
    end: datetime,
    rows: Mapping[str, Sequence[Row]],
    events: Sequence[Event],
    replay: bool = False,
) -> tuple[Row, ...]:
    """生成中性自动临床计时项；无可靠权威时间戳绝不臆造。"""
    end_naive = _as_naive(end)
    admit_naive = _opt_naive(admission)
    day_word = "当日" if replay else "今日"
    timers: list[Row] = []

    if admit_naive is not None:
        days = max(1, (end_naive.date() - admit_naive.date()).days + 1)
        timers.append(
            {
                "key": "admission_days",
                "label": "住院天数",
                "value_text": f"住院第 {days} 天",
                "days": days,
                "hours": max(0, int((end_naive - admit_naive).total_seconds() // 3600)),
                "anchor_time": stamp(admit_naive),
                "detail": f"入院 {admit_naive.strftime('%Y-%m-%d %H:%M')}",
                "source_table": "inpat_registration",
                "source_document_id": "",
                "tone": "neutral",
            }
        )

    surgery = _latest_surgery_anchor(rows, admit_naive, end_naive, replay=replay)
    if surgery is not None:
        op_dt, op_table, op_doc_id, op_name = surgery
        op_days = max(0, (end_naive.date() - op_dt.date()).days)
        timers.append(
            {
                "key": "post_op_days",
                "label": "术后天数",
                "value_text": _format_elapsed_days(op_days, zero_label="术后当日", unit_prefix="术后"),
                "days": op_days,
                "hours": max(0, int((end_naive - op_dt).total_seconds() // 3600)),
                "anchor_time": stamp(op_dt),
                "detail": f"{op_name} · {op_dt.strftime('%Y-%m-%d %H:%M')}",
                "source_table": op_table,
                "source_document_id": op_doc_id,
                "tone": "info",
            }
        )

    senior_rounds = [
        e
        for e in events
        if e.table == "senior_course_record"
        or (
            e.table == "daily_course_record"
            and any(k in (e.title or "") for k in ("上级", "主任", "副主任", "主治"))
        )
    ]
    if senior_rounds:
        last_senior = senior_rounds[-1]
        last_senior_time = _as_naive(last_senior.time)
        elapsed_days = max(0, (end_naive.date() - last_senior_time.date()).days)
        elapsed_hours = max(0, int((end_naive - last_senior_time).total_seconds() // 3600))
        val_text = f"{day_word}已有上级查房" if elapsed_days == 0 else f"距上次上级查房 {elapsed_days} 天"
        timers.append(
            {
                "key": "since_senior_round",
                "label": "上级查房",
                "value_text": val_text,
                "days": elapsed_days,
                "hours": elapsed_hours,
                "anchor_time": stamp(last_senior_time),
                "detail": f"{last_senior.title} · {last_senior_time.strftime('%Y-%m-%d %H:%M')}",
                "source_table": last_senior.table,
                "source_document_id": last_senior.doc_id,
                "tone": "neutral",
            }
        )

    abx = _active_key_antimicrobial_anchor(rows, admit_naive, end_naive, replay=replay)
    if abx is not None:
        abx_dt, drug_name, order_id = abx
        abx_days = max(1, (end_naive.date() - abx_dt.date()).days + 1)
        timers.append(
            {
                "key": "key_antimicrobial_days",
                "label": "重点抗菌药",
                "value_text": f"{drug_name} 第 {abx_days} 天",
                "days": abx_days,
                "hours": max(0, int((end_naive - abx_dt).total_seconds() // 3600)),
                "anchor_time": stamp(abx_dt),
                "detail": f"在用重点抗菌药 · 起始 {abx_dt.strftime('%Y-%m-%d %H:%M')}",
                "source_table": "inpat_drug_order",
                "source_document_id": order_id,
                "tone": "info",
            }
        )

    consults = [e for e in events if e.table == "consultation_record"]
    if consults:
        last_consult = consults[-1]
        last_consult_time = _as_naive(last_consult.time)
        c_days = max(0, (end_naive.date() - last_consult_time.date()).days)
        c_hours = max(0, int((end_naive - last_consult_time).total_seconds() // 3600))
        timers.append(
            {
                "key": "since_consultation",
                "label": "最近会诊",
                "value_text": f"{day_word}有会诊记录" if c_days == 0 else f"距上次会诊 {c_days} 天",
                "days": c_days,
                "hours": c_hours,
                "anchor_time": stamp(last_consult_time),
                "detail": f"{last_consult.title} · {last_consult_time.strftime('%Y-%m-%d %H:%M')}",
                "source_table": last_consult.table,
                "source_document_id": last_consult.doc_id,
                "tone": "neutral",
            }
        )

    return tuple(timers)


def _is_order_followup_inactive(
    ref_table: str,
    ref_doc_id: str,
    ref_time: datetime,
    order_events_by_key: Mapping[tuple[str, str], Sequence[Event]],
    end_naive: datetime,
    *,
    replay: bool,
) -> bool:
    candidates = order_events_by_key.get((ref_table, ref_doc_id), ())
    if not candidates:
        return False
    matched_ev = next(
        (ev for ev in candidates if _as_naive(ev.time) == _as_naive(ref_time)),
        candidates[0],
    )
    status = visible_order_status(matched_ev.row, end_naive, replay=replay)
    if status and _ORDER_STOPPED_RE.search(status):
        return True
    canceled = parse_time(matched_ev.row.get("canceled_datetime"))
    if canceled is not None and _as_naive(canceled) <= end_naive:
        return True
    return False


def _classify_plan_tracking_status(
    task: Fact,
    *,
    order_events_by_key: Mapping[tuple[str, str], Sequence[Event]] | None = None,
    end_naive: datetime | None = None,
    replay: bool = False,
) -> tuple[str, str]:
    """严格区分 3 种系统诚实状态（第 4 态「医生已核实」由会话内交互确认）。

    防误闭环守卫：
    - 取消/撤销/作废/停止/停用/终止医嘱（含多条全取消/停止同名医嘱）绝不判为「已开单，待结果」；
    - 计划提出之前的历史报告（如查房前24h回溯）绝不判为「已见匹配报告/执行证据」；
    - 后续会诊仅提及“建议/暂缓”非会诊计划时，绝不判为「已见匹配报告/执行证据」。
    """
    state = (task.plan_state or "").strip()
    if not state:
        return "unmatched_so_far", "暂未找到记录"
    if _PLAN_CANCELED_OR_STOPPED_RE.search(state):
        return "unmatched_so_far", "暂未找到记录"
    if "查房前" in state:
        return "unmatched_so_far", "暂未找到记录"

    task_time = _as_naive(task.event_time)
    post_plan_followups = [
        s
        for s in task.sources
        if s.role == "followup" and _as_naive(s.event_time) > task_time
    ]
    is_consult_plan = "会诊" in f"{task.plan_action}{task.plan_target}{task.local_text}"
    has_post_report_followup = any(
        s.table in {"labtest_item_report", "exam_item_report", "pathology_exam_report"}
        for s in post_plan_followups
    )
    has_post_consult_execution = (
        is_consult_plan
        and "对同一事项有建议" not in state
        and any(s.table == "consultation_record" for s in post_plan_followups)
    )
    order_followups = [
        s
        for s in post_plan_followups
        if s.table in {"inpat_nondrug_order", "inpat_drug_order", "labtest_master"}
    ]
    if order_followups and order_events_by_key is not None and end_naive is not None:
        active_order_followups = [
            s
            for s in order_followups
            if s.table == "labtest_master"
            or not _is_order_followup_inactive(
                s.table, s.document_id, s.event_time, order_events_by_key, end_naive, replay=replay
            )
        ]
    else:
        active_order_followups = order_followups
    has_post_order_followup = bool(active_order_followups)

    if has_post_report_followup or has_post_consult_execution or (
        "对同一事项有建议" not in state
        and any(kw in state for kw in ("已见同名报告", "已见相关培养/病理报告", "报告已回", "已见结果"))
    ):
        return "evidence_matched", "已见匹配报告/执行证据"
    if has_post_order_followup or (
        not order_followups
        and any(
            kw in state for kw in ("已见同名申请", "已开单", "已申请", "暂未匹配到报告", "已见同名医嘱", "已见医嘱")
        )
    ):
        return "ordered_pending_result", "已开单，待结果"
    return "unmatched_so_far", "暂未找到记录"


def build_plan_tracking(
    *,
    tasks: Sequence[Fact],
    end: datetime,
    events: Sequence[Event] = (),
    replay: bool = False,
) -> Row:
    """将 plans.py 产出的结构化计划转为「今日待跟进 / 明日计划」四态追踪视图。"""
    end_naive = _as_naive(end)
    today_followup: list[Row] = []
    tomorrow_plan: list[Row] = []
    end_date = end_naive.date()
    order_events_by_key: dict[tuple[str, str], list[Event]] = {}
    for ev in events:
        if ev.table in {"inpat_nondrug_order", "inpat_drug_order"}:
            order_events_by_key.setdefault((ev.table, ev.doc_id), []).append(ev)

    for task in tasks:
        status, status_label = _classify_plan_tracking_status(
            task,
            order_events_by_key=order_events_by_key if order_events_by_key else None,
            end_naive=end_naive,
            replay=replay,
        )
        origin_src = next((s for s in task.sources if s.role != "followup"), task.sources[0])
        followup_srcs = [render_source(s) for s in task.sources if s.role == "followup"]
        all_rendered = [render_source(s) for s in task.sources]
        elapsed_hours = max(0, int((end_naive - _as_naive(task.event_time)).total_seconds() // 3600))
        entry: Row = {
            "item_id": task.fact_id,
            "text": task.local_text,
            "action": task.plan_action,
            "target": task.plan_target,
            "site": task.plan_site,
            "modality": task.plan_modality or "uncertain",
            "condition": task.plan_condition,
            "target_date": task.plan_date.isoformat() if task.plan_date else "",
            "time_of_day": task.plan_time_of_day,
            "status": status,
            "status_label": status_label,
            "status_detail": task.plan_state or "未见对应医嘱或报告记录（可能存在同步延迟，请以院内系统为准）",
            "origin_time": stamp(origin_src.event_time),
            "origin_title": origin_src.title,
            "elapsed_hours": elapsed_hours,
            "sources": all_rendered,
            "followup_sources": followup_srcs,
        }
        if task.plan_date is not None and task.plan_date > end_date:
            tomorrow_plan.append(entry)
        else:
            today_followup.append(entry)

    # 今日待跟进优先展示已有新报告待核实、再展示待结果、最后暂未找到记录
    rank = {"evidence_matched": 0, "ordered_pending_result": 1, "unmatched_so_far": 2}
    today_followup.sort(key=lambda item: (rank.get(item["status"], 9), item["origin_time"]))
    tomorrow_plan.sort(key=lambda item: (item["target_date"], item["origin_time"]))

    return {
        "today_followup": today_followup,
        "tomorrow_plan": tomorrow_plan,
        "data_updated_at": stamp(end_naive),
    }


def _is_purely_normal_exam_conclusion(text: str, display_name: str = "") -> bool:
    """仅当整段检查结论逐句均属正常描述且无任何阳性/病变提示词时返回 True；杜绝吞掉局部阴性+局部阳性的报告。"""
    body = " ".join((text or "").split()).strip()
    if not body:
        return False
    if display_name and body.startswith(display_name):
        body = body[len(display_name) :].lstrip(" ：:，,。")
    if not body:
        return False
    # 含任意常见阳性/病变关键词一律保留，绝不过滤
    if _POSITIVE_EXAM_CUE_RE.search(body):
        return False
    clauses = [c.strip() for c in re.split(r"[。；;\n，,]+", body) if c.strip()]
    if not clauses:
        return False
    return all(bool(_NORMAL_CLAUSE_RE.match(c)) for c in clauses)


def _is_strictly_negative_micro_culture(fact: Fact) -> bool:
    """仅当明确为全阴性培养且不含检出菌名（排除 ESBL阴性/MRSA阴性 等耐药阴性修饰词）时返回 True。"""
    if fact.is_highlighted:
        return False
    val_blob = " ".join(f"{fact.value_raw} {fact.local_text}".split())
    if _PATHOGEN_ORGANISM_RE.search(val_blob):
        return False
    return bool(_STRICT_NEGATIVE_MICRO_RE.search(val_blob))


def _alert_category(fact: Fact) -> tuple[str, str, int] | None:
    if fact.kind in ("危急值", "抢救记录") or fact.flag.upper() in _CRITICAL_FLAGS:
        return "critical_value", "危急值/抢救", 0
    if fact.kind == "病理" or any(s.table == "pathology_exam_report" for s in fact.sources):
        return "pathology", "病理报告", 1
    if fact.kind == "检验" and (_MICRO_RE.search(fact.display_name) or _MICRO_RE.search(fact.local_text)):
        if _is_strictly_negative_micro_culture(fact):
            return None
        return "micro_culture", "细菌培养/药敏", 2
    if fact.kind == "会诊" or any(s.table == "consultation_record" for s in fact.sources):
        return "consultation_opinion", "会诊意见", 3
    if fact.kind == "检查" or any(s.table == "exam_item_report" for s in fact.sources):
        if not fact.is_highlighted and _is_purely_normal_exam_conclusion(fact.local_text, fact.display_name):
            return None
        return "positive_exam", "检查报告", 4
    if fact.kind == "检验" and fact.is_highlighted and not fact.superseded:
        return "abnormal_lab", "异常检验", 5
    return None


def build_new_abnormal_alerts(
    *,
    facts: Sequence[Fact],
    events: Sequence[Event],
    start: datetime,
    end: datetime,
    limit: int = 12,
) -> tuple[Row, ...]:
    """归纳当前查房窗口内新返回的异常检验、检查、培养、病理、危急值与会诊意见。"""
    start_naive = _as_naive(start)
    end_naive = _as_naive(end)
    alerts: list[tuple[int, datetime, Row]] = []
    seen_keys: set[tuple[str, str]] = set()
    seen_consult_signatures: set[tuple[str, str]] = set()

    for fact in facts:
        if fact.background_only or fact.reference_only:
            continue
        cat = _alert_category(fact)
        if cat is None:
            continue
        cat_code, cat_label, priority = cat
        primary_src = fact.sources[0]
        # 检验类（含危急值与培养药敏）严禁按 document_id 合并，防止同一报告单内多项异常/危急值漏报
        if fact.kind == "检验":
            dedup_key = (cat_code, fact.fact_id)
        else:
            dedup_key = (cat_code, primary_src.document_id or fact.fact_id)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        fact_time = _as_naive(fact.event_time)
        if cat_code == "consultation_opinion":
            if primary_src.document_id:
                seen_consult_signatures.add(("doc", primary_src.document_id))
            seen_consult_signatures.add(("ts", f"{stamp(fact_time)}|{primary_src.title}"))
        summary = (
            f"{fact.display_name} {fact.value_raw} {fact.unit}".strip()
            if fact.kind == "检验" and fact.display_name
            else fact.local_text
        )
        if fact.kind == "检验" and fact.is_comparable and fact.previous_value:
            summary = f"{summary}（前值 {fact.previous_value}）"
        alerts.append(
            (
                priority,
                fact_time,
                {
                    "alert_id": make_stable_id("alert", cat_code, fact.fact_id),
                    "category": cat_code,
                    "category_label": cat_label,
                    "title": fact.display_name or primary_src.title or cat_label,
                    "summary": summary[:160],
                    "event_time": stamp(fact_time),
                    "elapsed_hours": max(0, int((end_naive - fact_time).total_seconds() // 3600)),
                    "data_updated_at": stamp(end_naive),
                    "sources": [render_source(s) for s in fact.sources],
                },
            )
        )

    # 补充窗口内新增会诊记录（若 facts 中尚未收录）
    for event in events:
        event_time = _as_naive(event.time)
        if event.table != "consultation_record" or event_time <= start_naive or event_time > end_naive:
            continue
        ts_sig = ("ts", f"{stamp(event_time)}|{event.title}")
        if (event.doc_id and ("doc", event.doc_id) in seen_consult_signatures) or ts_sig in seen_consult_signatures:
            continue
        if event.doc_id:
            seen_consult_signatures.add(("doc", event.doc_id))
        seen_consult_signatures.add(ts_sig)
        snippet = " ".join((event.body or event.title).split())[:120]
        ref = event.source_ref("current")
        alerts.append(
            (
                3,
                event_time,
                {
                    "alert_id": make_stable_id("alert", "consultation_opinion", event.doc_id, stamp(event_time)),
                    "category": "consultation_opinion",
                    "category_label": "会诊意见",
                    "title": event.title or "会诊记录",
                    "summary": snippet,
                    "event_time": stamp(event_time),
                    "elapsed_hours": max(0, int((end_naive - event_time).total_seconds() // 3600)),
                    "data_updated_at": stamp(end_naive),
                    "sources": [render_source(ref)],
                },
            )
        )

    alerts.sort(key=lambda item: (item[0], _desc_time_sort_key(item[1])))
    return tuple(item[2] for item in alerts[:limit])


def build_cockpit_bundle(
    *,
    admission: datetime | None,
    start: datetime,
    end: datetime,
    rows: Mapping[str, Sequence[Row]],
    events: Sequence[Event],
    facts: Sequence[Fact],
    tasks: Sequence[Fact],
    replay: bool = False,
) -> CockpitBundle:
    """一次性产出查房驾驶舱三组纯确定性数据（0 LLM）。"""
    end_naive = _as_naive(end)
    return CockpitBundle(
        clinical_timers=build_clinical_timers(
            admission=admission,
            end=end_naive,
            rows=rows,
            events=events,
            replay=replay,
        ),
        plan_tracking=build_plan_tracking(tasks=tasks, end=end_naive, events=events, replay=replay),
        new_abnormal_alerts=build_new_abnormal_alerts(
            facts=facts,
            events=events,
            start=start,
            end=end_naive,
        ),
        data_updated_at=stamp(end_naive),
    )
