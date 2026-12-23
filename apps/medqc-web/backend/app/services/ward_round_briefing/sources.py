"""查房只读取材。沿用工作台的来源选择、病例隔离、生命周期过滤和投影。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any

from ..bundles import assembly
from ..validation_material_source import material_source_schema
from ..luxian_0609.basic_timeliness_facts import parse_authoritative_datetime as parse_time
from ..luxian_0609.source_evidence_reader import authoritative_document_time_value
from ..luxian_0609.course_quality.rule_007 import _is_round_record
from .model import SourceRef, SourceRole

Case = tuple[str, str, str]
Row = dict[str, Any]

COURSES = ("senior_course_record", "daily_course_record")
REPORTS = ("labtest_item_report", "exam_item_report", "pathology_exam_report")
ORDERS = ("inpat_drug_order", "inpat_nondrug_order")
# 新增床旁来源只做本地原句核对，不把整份文书加入模型候选。
BEDSIDE_ONLY = {
    "first_course_record": "首次病程", "postsurg_firstcourse_record": "术后首次病程",
    "postane_surveil_record": "麻醉后访视", "handover_record": "交班记录",
    "handoff_record": "接班记录", "transfer_in_record": "转入记录",
}
LABELS = {
    **BEDSIDE_ONLY,
    "inpat_registration": "住院登记", "admission_record": "入院记录",
    "discharge_record": "出院记录", "mr": "病案首页", "diagnosis": "诊断记录",
    "senior_course_record": "上级查房", "daily_course_record": "日常病程",
    "consultation_record": "会诊", "nursing_record": "护理记录",
    "crisis_value_record": "危急值", "rescue_record": "抢救记录",
    "labtest_item_report": "检验", "exam_item_report": "检查",
    "pathology_exam_report": "病理", "labtest_master": "检验申请",
    "inpat_drug_order": "药品医嘱", "inpat_nondrug_order": "非药品医嘱",
}
LIMITS = {key: 500 for key in LABELS}
LIMITS.update(inpat_registration=2, discharge_record=4, mr=2, labtest_item_report=5000, exam_item_report=2000,
              inpat_drug_order=5000, inpat_nondrug_order=5000)


def hospital_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None, microsecond=0)


def load_rows_with_status(case: Case) -> tuple[dict[str, list[Row]], list[str], dict[str, dict[str, Any]]]:
    """读取单病例多源表并输出结构化源表状态（供 coverage 直接消费，禁止反向解析中文文案）。"""
    coordinates = dict(zip(("institute_id", "patient_id", "visit_id"), case))
    schema = material_source_schema(default_schema=assembly._default_source_schema(), **coordinates)
    snapshot = assembly._build_material_snapshot(
        **coordinates, source_schema=schema, table_limits={k: n + 1 for k, n in LIMITS.items()},
    )
    rows, gaps, table_statuses = {}, [], {}
    for key, limit in LIMITS.items():
        raw = snapshot.rows_by_table.get(key, [])
        err = snapshot.errors_by_table.get(key)
        coord_mismatch = any(
            any(str(row.get(field) or "").strip() != value for field, value in coordinates.items())
            for row in raw
        )
        if err is not None or coord_mismatch:
            gaps.append(f"{LABELS[key]}读取受限")
            err_text = str(err or "").lower()
            if err is not None and any(tok in err_text for tok in ("permission", "unauthorized", "forbidden", "privilege")):
                table_statuses[key] = {"status": "unauthorized", "reason": "permission_denied"}
            elif err is not None and any(tok in err_text for tok in ("undefinedtable", "does not exist", "no such table")):
                table_statuses[key] = {"status": "not_integrated", "reason": "table_unavailable"}
            else:
                table_statuses[key] = {
                    "status": "query_failed",
                    "reason": "coordinate_mismatch" if coord_mismatch else "query_error",
                }
            continue
        if len(raw) > limit:
            gaps.append(f"{LABELS[key]}仅读取部分记录")
        rows[key] = raw[:limit]
        table_statuses[key] = {"status": "ok", "count": len(rows[key])}
    return rows, gaps, table_statuses


def load_rows(case: Case) -> tuple[dict[str, list[Row]], list[str]]:
    rows, gaps, _ = load_rows_with_status(case)
    return rows, gaps


def first(row: Row, *fields: str) -> str:
    return next((str(row[k]).strip() for k in fields
                 if row.get(k) is not None and str(row[k]).strip()), "")


@dataclass(frozen=True)
class Event:
    table: str
    row: Row
    time: datetime
    visible: datetime
    is_round: bool

    @property
    def doc_id(self) -> str:
        return first(self.row, "document_id", "order_id", "pathology_id")

    @property
    def title(self) -> str:
        return first(self.row, "document_title") or LABELS[self.table]

    @property
    def body(self) -> str:
        return first(self.row, "record_content", "content")

    def source_ref(self, role: SourceRole = "current", span: tuple[int, int] | None = None) -> SourceRef:
        return SourceRef(
            table=self.table,
            document_id=self.doc_id,
            title=self.title,
            event_time=self.time,
            visible_time=self.visible,
            role=role,
            span=span,
        )


_INACTIVE = {
    "已撤销", "撤销", "作废", "已作废", "作废报告", "作废重发", "取消", "已取消",
    "草稿", "未审核", "待审核", "未发布", "未复核", "退回", "已退回",
    "删除", "已删除", "无效", "旧版", "已替代",
    "invalid", "void", "cancelled", "canceled", "draft", "unaudited",
    "unverified", "deleted", "revoked", "superseded",
}
_TRUE_STRINGS = frozenset({"1", "true", "yes", "y", "是"})
_VISIBILITY_BASE_FIELDS = (
    "submit_datetime", "submit_time", "physician_sign_datetime",
    "nurse_sign_datetime", "seniorphy_sign_datetime", "review_datetime", "available_at",
)
_REPLAY_VISIBILITY_REQUIRED_FIELDS = (
    "available_at", "submit_datetime", "submit_time", "review_datetime",
    "update_time", "last_modified_datetime", "physician_sign_datetime",
    "nurse_sign_datetime", "seniorphy_sign_datetime",
)


def is_row_inactive(row: Row) -> bool:
    """统一排除已删除、作废、被替代、未审核或无效记录。"""
    if row.get("is_valid") is False or row.get("valid") is False:
        return True
    if row.get("material_selected") is False or row.get("material_rule_usable") is False:
        return True
    for flag_key in ("is_deleted", "deleted", "is_superseded", "superseded", "is_void"):
        val = row.get(flag_key)
        if val is True or str(val or "").strip().lower() in _TRUE_STRINGS:
            return True
    for field in ("report_status", "exam_result_status", "document_status", "audit_status", "review_status", "status"):
        val = first(row, field)
        if val and (val in _INACTIVE or val.lower() in _INACTIVE):
            return True
    return False


def record_event_and_visible_time(
    row: Row,
    *,
    event_fields: tuple[str, ...],
    replay: bool,
) -> tuple[datetime | None, datetime | None]:
    """区分记录/事件时间与提交/审核/修订可见时间，回放严格要求存在可靠可见时间。"""
    event_time = parse_time(first(row, *event_fields))
    vis_fields = list(_VISIBILITY_BASE_FIELDS)
    if replay:
        vis_fields.extend(("last_modified_datetime", "update_time", "create_time"))
    parsed_vis: list[datetime | None] = [parse_time(row[k]) for k in vis_fields if row.get(k)]
    if replay:
        if None in parsed_vis or not any(row.get(k) for k in _REPLAY_VISIBILITY_REQUIRED_FIELDS):
            return None, None
    valid_vis = [dt for dt in parsed_vis if dt is not None]
    candidates = ([event_time] if event_time is not None else []) + valid_vis
    if not candidates:
        return None, None
    visible = max(candidates)
    return event_time or visible, visible
_POST_ORDER_STATUS = {
    "执行", "已执行", "执行中", "完成", "已完成",
    "停止", "已停止", "停用", "已停用", "终止", "已终止",
    "取消", "已取消", "撤销", "已撤销", "作废", "已作废",
}
_FUTURE_ORDER_TIME_FIELDS = (
    "carried_datetime", "execute_datetime", "exec_datetime", "executed_at",
    "stop_datetime", "end_datetime", "canceled_datetime", "cancel_datetime",
)


def visible_order_status(row: Row, end: datetime | None, *, replay: bool = False) -> str:
    """保留截点前已知的开立事实；执行/停用/取消时间不早于截点时屏蔽对应后续状态。"""
    status = first(row, "order_status", "status")
    if not status or end is None:
        return status
    is_post = status in _POST_ORDER_STATUS or any(
        token in status for token in ("执行", "停止", "停用", "终止", "取消", "撤销", "作废", "完成")
    )
    if not is_post:
        return status
    for field in _FUTURE_ORDER_TIME_FIELDS:
        raw = row.get(field)
        if not raw:
            continue
        dt = parse_time(raw)
        if dt is None:
            if replay:
                return ""
            continue
        if (dt >= end) if replay else (dt > end):
            return ""
    return status


def _event_sort_key(event: Event) -> tuple:
    """同刻同表按临床内容稳定排序，不依赖无业务意义的记录编号或输入行序。"""
    row = event.row
    content = (
        first(row, "item_code", "item_name", "item_abbreviation", "exam_item_name", "exam_name",
              "order_name", "order_item_name", "generic_name", "brand_name", "drug_name"),
        first(row, "result", "exam_conclusion", "conclusion", "exam_impression", "impression",
              "diagnosis", "exam_result", "summary_text"),
        first(row, "unit", "abnormal_indicator", "order_status", "status"),
        event.title,
        event.body[:120],
    )
    return (event.time, event.table, content, event.doc_id)


def collect_events(rows: dict[str, list[Row]], gaps: list[str], *, replay: bool) -> list[Event]:
    events = []
    for table, items in rows.items():
        if table not in LABELS or table in ("inpat_registration", "admission_record", "discharge_record", "mr", "diagnosis", "labtest_master"):
            continue
        for row in items:
            if is_row_inactive(row):
                continue
            if table in REPORTS:
                raw = first(row, "report_time", "report_datetime")
            elif table in ORDERS:
                raw = row.get("prescribed_datetime")
            elif table == "consultation_record":
                raw = first(row, "consultation_time", "record_time", "submit_datetime")
            elif table == "nursing_record":
                raw = authoritative_document_time_value(row) or row.get("nurse_sign_datetime")
            else:
                raw = row.get("round_datetime") or authoritative_document_time_value(row)
            time = parse_time(raw)
            if not time:
                gaps.append(f"{LABELS[table]}有记录缺少可靠时间，已略过")
                continue
            # 事件时间用于排列，提交/签署时间用于限制可见性。回放不能把更新后的版本带回过去。
            fields = ["submit_datetime", "submit_time", "physician_sign_datetime",
                      "nurse_sign_datetime", "seniorphy_sign_datetime", "review_datetime", "available_at"]
            if replay:
                fields.extend(("last_modified_datetime", "update_time", "create_time"))
            times = [parse_time(row[k]) for k in fields if row.get(k)]
            if replay and (None in times or not any(row.get(k) for k in (
                "available_at", "submit_datetime", "submit_time", "review_datetime",
                "update_time", "last_modified_datetime", "physician_sign_datetime", "nurse_sign_datetime",
            ))):
                gaps.append("历史版本可见时间不明的资料已排除")
                continue
            visible = max([time] + [dt for dt in times if dt])
            is_round = table in COURSES and (
                table == "senior_course_record" or bool(first(row, "document_title", "title"))
            ) and _is_round_record(row, source_key=table)
            events.append(Event(table, row, time, visible, is_round))
    return sorted(events, key=_event_sort_key)


def submitted_round_time(
    rows: dict[str, list[Row]],
    admission: datetime | None,
    end: datetime,
    *,
    excluded_ids: set[str] | None = None,
) -> datetime | None:
    """只用已提交且最后修改在截止前的查房元数据定位，绝不恢复晚同步的正文。"""
    times = []
    blocked = excluded_ids or set()
    for table, row in ((key, item) for key in COURSES for item in rows.get(key, [])):
        if blocked and first(row, "document_id", "order_id", "pathology_id") in blocked:
            continue
        submitted = parse_time(first(row, "submit_datetime", "submit_time"))
        modified = parse_time(row.get("last_modified_datetime"))
        synced = parse_time(row.get("update_time"))
        recorded = parse_time(row.get("round_datetime") or authoritative_document_time_value(row))
        if not (recorded and submitted and modified and synced and recorded <= submitted < end <= synced
                and modified < end and (not admission or recorded >= admission)):
            continue
        if any(row.get(k) and not ((dt := parse_time(row[k])) and dt < end) for k in (
            "available_at", "create_time", "review_datetime", "physician_sign_datetime",
            "seniorphy_sign_datetime", "submit_datetime", "submit_time",
        )):
            continue
        if any(first(row, k) in _INACTIVE for k in ("document_status", "report_status", "exam_result_status")):
            continue
        title = first(row, "document_title", "title")
        # 日常病程标题不足以证明查房。仅在提交和最后修改均早于截点时，
        # 复用既有查房识别规则，迟同步的记录只贡献时间，不进入取材或模型。
        if title and _is_round_record(row, source_key=table):
            times.append(recorded)
    return max(times, default=None)
