"""查房驾驶舱确定性汇总：自动临床计时、昨日计划四态追踪与窗口新增异常清单（0 LLM）。

临床与合规原则：
1. 全部基于已有权威 CDM 记录确定性计算，无可靠时间戳时不输出猜测天数；
2. 计时与待办仅展示中性经过时长，不自行设定统一临床超期红线；
3. 昨日计划严格区分「已见匹配报告/执行证据」「已开单，待结果」「暂未找到记录」三类系统态，
   绝不因出现无关新病程即自动核销；第 4 态「医生已核实」由医生在会话内主动确认。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any, Mapping, Sequence

from ..luxian_0609.key_antimicrobial_catalog import key_antimicrobials_in_order
from .model import Fact, SourceRef, make_stable_id, stamp
from .render import render_source
from .sources import Event, Row, first, parse_time

_INACTIVE_STATUSES = frozenset(
    {"已撤销", "撤销", "作废", "已作废", "取消", "已取消", "草稿", "未审核", "未发布"}
)
_ORDER_STOPPED_RE = re.compile(r"停止|已停止|停用|已停用|终止|已终止|取消|已取消|撤销|已撤销|作废|已作废")
_MICRO_RE = re.compile(r"培养|药敏|细菌|真菌|微生物|病原|革兰|球菌|杆菌")
_CRITICAL_FLAGS = frozenset({"HH", "LL", "PL", "PH", "CRIT", "危急", "危急值"})

_SURGERY_TIME_FIELDS = (
    "surgery_end_time",
    "operation_end_time",
    "surgery_end_datetime",
    "operation_end_datetime",
    "surgery_start_time",
    "operation_start_time",
    "surgery_start_datetime",
    "operation_start_datetime",
    "surgery_datetime",
    "operation_datetime",
    "surgery_time",
    "operation_time",
)
_ANESTHESIA_TIME_FIELDS = (
    "anesthesia_end_time",
    "anesthesia_end_datetime",
    "anesthesia_start_time",
    "anesthesia_start_datetime",
    "anesthesia_datetime",
)
_SURGERY_NAME_FIELDS = ("surgery_name", "operation_name", "procedure_name", "document_title")
_ORDER_START_FIELDS = ("planned_start_datetime", "start_datetime", "prescribed_datetime")
_ORDER_STOP_FIELDS = ("stop_datetime", "end_datetime", "planned_end_datetime", "canceled_datetime", "cancel_datetime")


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
    for field in ("submit_datetime", "submit_time", "physician_sign_datetime", "available_at"):
        raw = row.get(field)
        if not raw:
            continue
        dt = parse_time(raw)
        if dt is None:
            continue
        if (dt >= end) if replay else (dt > end):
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
    """提取最新有效手术时间戳：(dt, source_table, doc_id, surgery_name)。无可靠时间返回 None。"""
    candidates: list[tuple[datetime, str, str, str]] = []
    for table, fields in (("surgery_record", _SURGERY_TIME_FIELDS), ("anesthesia_record", _ANESTHESIA_TIME_FIELDS)):
        for row in rows.get(table, ()):
            if _row_is_inactive(row) or not _row_visible_before(row, end, replay=replay):
                continue
            dt: datetime | None = None
            for field in fields:
                parsed = parse_time(row.get(field))
                if parsed is not None:
                    dt = parsed
                    break
            if dt is None:
                continue
            if (dt >= end) if replay else (dt > end):
                continue
            if admission is not None and dt < admission:
                continue
            doc_id = first(row, "document_id", "surgery_id", "anesthesia_id", "id")
            name = first(row, *_SURGERY_NAME_FIELDS) or ("手术记录" if table == "surgery_record" else "麻醉记录")
            candidates.append((dt, table, doc_id, name))
        if candidates:
            break
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[-1]


def _active_key_antimicrobial_anchor(
    rows: Mapping[str, Sequence[Row]],
    admission: datetime | None,
    end: datetime,
    *,
    replay: bool,
) -> tuple[datetime, str, str] | None:
    """提取在用重点抗菌药物的最早连续起用时间：(start_dt, drug_name, order_id)。"""
    active_starts: list[tuple[datetime, str, str]] = []
    for row in rows.get("inpat_drug_order", ()):
        matched_drugs = key_antimicrobials_in_order(row)
        if not matched_drugs:
            continue
        status = first(row, "order_status", "status")
        if status and any(token in status for token in ("取消", "撤销", "作废")):
            continue
        start_dt = next((parse_time(row.get(f)) for f in _ORDER_START_FIELDS if parse_time(row.get(f)) is not None), None)
        if start_dt is None:
            continue
        if (start_dt >= end) if replay else (start_dt > end):
            continue
        if admission is not None and start_dt < admission:
            continue
        stop_dt = next((parse_time(row.get(f)) for f in _ORDER_STOP_FIELDS if parse_time(row.get(f)) is not None), None)
        if stop_dt is not None and stop_dt <= end:
            continue
        if stop_dt is None and status and _ORDER_STOPPED_RE.search(status):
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
    timers: list[Row] = []

    if admission is not None:
        days = max(1, (end.date() - admission.date()).days + 1)
        timers.append(
            {
                "key": "admission_days",
                "label": "住院天数",
                "value_text": f"住院第 {days} 天",
                "days": days,
                "hours": max(0, int((end - admission).total_seconds() // 3600)),
                "anchor_time": stamp(admission),
                "detail": f"入院 {admission.strftime('%Y-%m-%d %H:%M')}",
                "source_table": "inpat_registration",
                "source_document_id": "",
                "tone": "neutral",
            }
        )

    surgery = _latest_surgery_anchor(rows, admission, end, replay=replay)
    if surgery is not None:
        op_dt, op_table, op_doc_id, op_name = surgery
        op_days = max(0, (end.date() - op_dt.date()).days)
        timers.append(
            {
                "key": "post_op_days",
                "label": "术后天数",
                "value_text": _format_elapsed_days(op_days, zero_label="术后当日", unit_prefix="术后"),
                "days": op_days,
                "hours": max(0, int((end - op_dt).total_seconds() // 3600)),
                "anchor_time": stamp(op_dt),
                "detail": f"{op_name} · {op_dt.strftime('%Y-%m-%d %H:%M')}",
                "source_table": op_table,
                "source_document_id": op_doc_id,
                "tone": "info",
            }
        )

    senior_rounds = [e for e in events if e.table == "senior_course_record"]
    if senior_rounds:
        last_senior = senior_rounds[-1]
        elapsed_days = max(0, (end.date() - last_senior.time.date()).days)
        elapsed_hours = max(0, int((end - last_senior.time).total_seconds() // 3600))
        if elapsed_days == 0:
            val_text = "今日已有上级查房" if elapsed_hours < 24 else f"距上级查房 {elapsed_hours} 小时"
        else:
            val_text = f"距上次上级查房 {elapsed_days} 天"
        timers.append(
            {
                "key": "since_senior_round",
                "label": "上级查房",
                "value_text": val_text,
                "days": elapsed_days,
                "hours": elapsed_hours,
                "anchor_time": stamp(last_senior.time),
                "detail": f"{last_senior.title} · {last_senior.time.strftime('%Y-%m-%d %H:%M')}",
                "source_table": last_senior.table,
                "source_document_id": last_senior.doc_id,
                "tone": "neutral",
            }
        )

    abx = _active_key_antimicrobial_anchor(rows, admission, end, replay=replay)
    if abx is not None:
        abx_dt, drug_name, order_id = abx
        abx_days = max(1, (end.date() - abx_dt.date()).days + 1)
        timers.append(
            {
                "key": "key_antimicrobial_days",
                "label": "重点抗菌药",
                "value_text": f"{drug_name} 第 {abx_days} 天",
                "days": abx_days,
                "hours": max(0, int((end - abx_dt).total_seconds() // 3600)),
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
        c_days = max(0, (end.date() - last_consult.time.date()).days)
        c_hours = max(0, int((end - last_consult.time).total_seconds() // 3600))
        timers.append(
            {
                "key": "since_consultation",
                "label": "最近会诊",
                "value_text": "今日有会诊记录" if c_days == 0 else f"距上次会诊 {c_days} 天",
                "days": c_days,
                "hours": c_hours,
                "anchor_time": stamp(last_consult.time),
                "detail": f"{last_consult.title} · {last_consult.time.strftime('%Y-%m-%d %H:%M')}",
                "source_table": last_consult.table,
                "source_document_id": last_consult.doc_id,
                "tone": "neutral",
            }
        )

    return tuple(timers)


def _classify_plan_tracking_status(task: Fact) -> tuple[str, str]:
    """严格区分 3 种系统诚实状态（第 4 态「医生已核实」由会话内交互确认）。"""
    state = (task.plan_state or "").strip()
    followup_refs = [s for s in task.sources if s.role == "followup"]
    has_report_or_consult_followup = any(
        s.table in {"labtest_item_report", "exam_item_report", "pathology_exam_report", "consultation_record"}
        for s in followup_refs
    )
    has_order_or_master_followup = any(
        s.table in {"inpat_nondrug_order", "inpat_drug_order", "labtest_master"}
        for s in followup_refs
    )

    if state:
        if has_report_or_consult_followup or any(
            kw in state for kw in ("已有报告", "已见报告", "报告已回", "已见结果", "会诊意见")
        ):
            return "evidence_matched", "已见匹配报告/执行证据"
        if has_order_or_master_followup or any(
            kw in state for kw in ("已见同名申请", "已开单", "已申请", "暂未匹配到报告", "已见医嘱")
        ):
            return "ordered_pending_result", "已开单，待结果"
    return "unmatched_so_far", "暂未找到记录"


def build_plan_tracking(
    *,
    tasks: Sequence[Fact],
    end: datetime,
) -> Row:
    """将 plans.py 产出的结构化计划转为「今日待跟进 / 明日计划」四态追踪视图。"""
    today_followup: list[Row] = []
    tomorrow_plan: list[Row] = []
    end_date = end.date()

    for task in tasks:
        status, status_label = _classify_plan_tracking_status(task)
        origin_src = next((s for s in task.sources if s.role != "followup"), task.sources[0])
        followup_srcs = [render_source(s) for s in task.sources if s.role == "followup"]
        all_rendered = [render_source(s) for s in task.sources]
        elapsed_hours = max(0, int((end - task.event_time).total_seconds() // 3600))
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
        "data_updated_at": stamp(end),
    }


def _alert_category(fact: Fact) -> tuple[str, str, int] | None:
    if fact.kind in ("危急值", "抢救记录") or fact.flag.upper() in _CRITICAL_FLAGS:
        return "critical_value", "危急值/抢救", 0
    if fact.kind == "病理" or any(s.table == "pathology_exam_report" for s in fact.sources):
        return "pathology", "病理报告", 1
    if fact.kind == "检验" and (_MICRO_RE.search(fact.display_name) or _MICRO_RE.search(fact.local_text)):
        return "micro_culture", "细菌培养/药敏", 2
    if fact.kind == "会诊" or any(s.table == "consultation_record" for s in fact.sources):
        return "consultation_opinion", "会诊意见", 3
    if fact.kind == "检查" or any(s.table == "exam_item_report" for s in fact.sources):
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
    alerts: list[tuple[int, datetime, Row]] = []
    seen_keys: set[tuple[str, str]] = set()

    for fact in facts:
        if fact.background_only or fact.reference_only:
            continue
        cat = _alert_category(fact)
        if cat is None:
            continue
        cat_code, cat_label, priority = cat
        primary_src = fact.sources[0]
        dedup_key = (cat_code, primary_src.document_id or fact.fact_id)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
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
                fact.event_time,
                {
                    "alert_id": make_stable_id("alert", cat_code, fact.fact_id),
                    "category": cat_code,
                    "category_label": cat_label,
                    "title": fact.display_name or primary_src.title or cat_label,
                    "summary": summary[:160],
                    "event_time": stamp(fact.event_time),
                    "elapsed_hours": max(0, int((end - fact.event_time).total_seconds() // 3600)),
                    "data_updated_at": stamp(end),
                    "sources": [render_source(s) for s in fact.sources],
                },
            )
        )

    # 补充窗口内新增会诊记录（若 facts 中尚未收录）
    for event in events:
        if event.table != "consultation_record" or event.time <= start or event.time > end:
            continue
        dedup_key = ("consultation_opinion", event.doc_id or stamp(event.time))
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        snippet = " ".join((event.body or event.title).split())[:120]
        ref = event.source_ref("current")
        alerts.append(
            (
                3,
                event.time,
                {
                    "alert_id": make_stable_id("alert", "consultation_opinion", event.doc_id, stamp(event.time)),
                    "category": "consultation_opinion",
                    "category_label": "会诊意见",
                    "title": event.title or "会诊记录",
                    "summary": snippet,
                    "event_time": stamp(event.time),
                    "elapsed_hours": max(0, int((end - event.time).total_seconds() // 3600)),
                    "data_updated_at": stamp(end),
                    "sources": [render_source(ref)],
                },
            )
        )

    alerts.sort(key=lambda item: (item[0], -item[1].timestamp()))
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
    return CockpitBundle(
        clinical_timers=build_clinical_timers(
            admission=admission,
            end=end,
            rows=rows,
            events=events,
            replay=replay,
        ),
        plan_tracking=build_plan_tracking(tasks=tasks, end=end),
        new_abnormal_alerts=build_new_abnormal_alerts(
            facts=facts,
            events=events,
            start=start,
            end=end,
        ),
        data_updated_at=stamp(end),
    )
