"""查房只读取材。沿用工作台的来源选择、病例隔离、生命周期过滤和投影。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import re
from typing import Any

from ..bundles import assembly
from ..validation_material_source import material_source_schema
from ..luxian_0609.basic_timeliness_facts import parse_authoritative_datetime as parse_time
from ..luxian_0609.source_evidence_reader import authoritative_document_time_value
from ..luxian_0609.course_quality.rule_007 import _is_round_record
from .model import Fact, SourceRef, SourceRole, make_stable_id, stamp, validate_source_times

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
    "admission_record_diagnosis": "入院诊断", "first_course_record_diagnosis": "首次病程诊断",
    "diagnosis": "住院诊断", "surgery_record": "手术记录",
    "discharge_record": "出院记录", "mr": "病案首页",
    "senior_course_record": "上级查房", "daily_course_record": "日常病程",
    "consultation_record": "会诊", "nursing_record": "护理记录",
    "crisis_value_record": "危急值", "rescue_record": "抢救记录",
    "labtest_item_report": "检验", "exam_item_report": "检查",
    "pathology_exam_report": "病理", "labtest_master": "检验申请",
    "inpat_drug_order": "药品医嘱", "inpat_nondrug_order": "非药品医嘱",
}
LIMITS = {key: 500 for key in LABELS}
LIMITS.update(inpat_registration=2, discharge_record=4, mr=2, labtest_item_report=5000, exam_item_report=2000,
              inpat_drug_order=5000, inpat_nondrug_order=5000, surgery_record=50,
              admission_record_diagnosis=100, first_course_record_diagnosis=100, diagnosis=200)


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
        raw = first(self.row, "record_content", "content")
        if raw:
            return raw
        if self.table == "transfer_in_record":
            parts: list[str] = []
            from_dept = first(self.row, "transferout_department")
            to_dept = first(self.row, "transferin_department")
            if from_dept or to_dept:
                parts.append(f"转科：{from_dept or '原科室'}转入{to_dept or '本科'}")
            for field, prefix in (
                ("current_situation", "转入情况："),
                ("transfer_treatment_plan", "诊疗计划："),
                ("treatment_course", "诊疗经过："),
            ):
                val = first(self.row, field)
                if val:
                    parts.append(f"{prefix}{val}")
            return "。".join(parts)
        if self.table == "surgery_record":
            parts = []
            sname = first(self.row, "surgery_name")
            if sname:
                parts.append(f"手术名称：{sname}")
            for field, prefix in (
                ("postoperative_diagnosis", "术后诊断："),
                ("intraoperative_diagnosis", "术中诊断："),
                ("anesthesia_method", "麻醉方式："),
                ("surgery_process", "手术经过："),
            ):
                val = first(self.row, field)
                if val:
                    parts.append(f"{prefix}{val}")
            return "。".join(parts)
        return ""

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


_NON_EVENT_TABLES = frozenset({
    "inpat_registration",
    "admission_record",
    "admission_record_diagnosis",
    "first_course_record_diagnosis",
    "diagnosis",
    "surgery_record",
    "discharge_record",
    "mr",
    "labtest_master",
})


def collect_events(rows: dict[str, list[Row]], gaps: list[str], *, replay: bool) -> list[Event]:
    events = []
    for table, items in rows.items():
        if table not in LABELS or table in _NON_EVENT_TABLES:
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
            elif table == "postsurg_firstcourse_record":
                raw = authoritative_document_time_value(row) or first(
                    row, "submit_datetime", "submit_time", "physician_sign_datetime"
                )
            elif table == "transfer_in_record":
                raw = authoritative_document_time_value(row) or first(
                    row, "submit_datetime", "submit_time", "physician_sign_datetime", "transfer_date"
                )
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


def _before_cutoff(dt: datetime, end: datetime, *, replay: bool) -> bool:
    return dt < end if replay else dt <= end


def collect_completed_surgeries(
    rows: dict[str, list[Row]],
    admission: datetime | None,
    end: datetime,
    *,
    replay: bool,
) -> list[Fact]:
    """提取严格早于截点的已完成手术结构化事实，区分手术发生时间与晚到的归档/修改时间。

    - 回放模式下严格要求手术实际发生时间与初始提交/记录时间均 < end，绝不泄露未来手术；
    - 若手术记录发生与提交均 < end 但 last_modified_datetime / update_time 晚于截点（如出院后归档），
      仅保留不可变的结构化手术事实（手术日期、术式、麻醉方式），不输出可能被后续修改的正文段落。
    """
    surgeries: list[Fact] = []
    seen: set[tuple[str, str]] = set()

    for row in rows.get("surgery_record", []):
        if any(first(row, k) in _INACTIVE for k in ("document_status", "report_status", "exam_result_status")):
            continue
        begin_dt = parse_time(row.get("surgery_begin_time"))
        end_dt = parse_time(row.get("surgery_end_time"))
        rec_dt = parse_time(authoritative_document_time_value(row))
        sub_dt = parse_time(first(row, "submit_datetime", "submit_time", "physician_sign_datetime"))
        event_dt = end_dt or begin_dt or rec_dt or sub_dt
        if not event_dt or not _before_cutoff(event_dt, end, replay=replay):
            continue
        if begin_dt and not _before_cutoff(begin_dt, end, replay=replay):
            continue
        if admission and event_dt < admission:
            continue
        # 必须具备早于截点的发生/提交/记录依据；若提交时间或创建时间晚于截点则严禁泄露。
        if sub_dt and not _before_cutoff(sub_dt, end, replay=replay):
            continue
        create_dt = parse_time(row.get("create_time"))
        if replay and create_dt and not _before_cutoff(create_dt, end, replay=replay):
            continue
        if replay and not (begin_dt or end_dt or rec_dt or sub_dt):
            continue
        mod_times = [
            parse_time(row.get(k))
            for k in ("last_modified_datetime", "update_time", "create_time", "review_datetime", "available_at")
            if row.get(k)
        ]
        fully_visible = all(dt is not None and _before_cutoff(dt, end, replay=replay) for dt in mod_times)
        visible_dt = max(
            [event_dt] + [dt for dt in (sub_dt, rec_dt) if dt is not None and _before_cutoff(dt, end, replay=replay)]
        )
        if fully_visible and mod_times:
            visible_dt = max(visible_dt, *(dt for dt in mod_times if dt is not None))

        doc_id = first(row, "document_id", "order_id")
        surgery_name = first(row, "surgery_name")
        anesthesia = first(row, "anesthesia_method")
        if not surgery_name and fully_visible:
            surgery_name = first(row, "document_title") or "已完成手术"
        if not surgery_name:
            surgery_name = "已完成手术"

        parts = [f"{event_dt:%Y-%m-%d} 行{surgery_name}"]
        if anesthesia:
            parts.append(f"麻醉方式：{anesthesia}")
        if fully_visible:
            post_dx = first(row, "postoperative_diagnosis", "intraoperative_diagnosis")
            if post_dx:
                parts.append(f"术中/术后诊断：{post_dx[:120]}")
        text = "；".join(parts)[:240]
        dedup_key = (event_dt.date().isoformat(), re.sub(r"\s+", "", surgery_name))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        fact = Fact(
            fact_id=make_stable_id("surg", doc_id, stamp(event_dt), surgery_name),
            kind="手术记录",
            event_time=event_dt,
            sources=(
                SourceRef(
                    table="surgery_record",
                    document_id=doc_id,
                    title=first(row, "document_title") or "手术记录",
                    event_time=event_dt,
                    visible_time=visible_dt,
                    role="current",
                ),
            ),
            display_name=surgery_name[:120],
            local_text=text,
        )
        if validate_source_times(fact, end, replay=replay):
            surgeries.append(fact)

    for row in rows.get("postsurg_firstcourse_record", []):
        if any(first(row, k) in _INACTIVE for k in ("document_status", "report_status", "exam_result_status")):
            continue
        rec_dt = parse_time(
            authoritative_document_time_value(row)
            or first(row, "submit_datetime", "submit_time", "physician_sign_datetime")
        )
        if not rec_dt or not _before_cutoff(rec_dt, end, replay=replay):
            continue
        if admission and rec_dt < admission:
            continue
        sub_dt = parse_time(first(row, "submit_datetime", "submit_time", "physician_sign_datetime"))
        if sub_dt and not _before_cutoff(sub_dt, end, replay=replay):
            continue
        mod_times = [
            parse_time(row.get(k))
            for k in ("last_modified_datetime", "update_time", "create_time", "review_datetime", "available_at")
            if row.get(k)
        ]
        fully_visible = bool(mod_times) and all(
            dt is not None and _before_cutoff(dt, end, replay=replay) for dt in mod_times
        )
        if replay and not fully_visible and not (sub_dt and _before_cutoff(sub_dt, end, replay=replay)):
            continue
        visible_dt = max(
            [rec_dt] + [dt for dt in (sub_dt,) if dt is not None and _before_cutoff(dt, end, replay=replay)]
        )
        if fully_visible:
            visible_dt = max(visible_dt, *(dt for dt in mod_times if dt is not None))
        # 若同日已有结构化 surgery_record，不重复添加泛化条目
        if any(s.event_time.date() == rec_dt.date() for s in surgeries):
            continue
        doc_id = first(row, "document_id")
        title = first(row, "document_title") or "术后首次病程"
        snippet = first(row, "record_content", "content")[:180] if fully_visible else ""
        text = f"{rec_dt:%Y-%m-%d} 术后首次病程" + (f"：{snippet}" if snippet else "（已完成手术）")
        fact = Fact(
            fact_id=make_stable_id("postsurg", doc_id, stamp(rec_dt)),
            kind="术后首次病程",
            event_time=rec_dt,
            sources=(
                SourceRef(
                    table="postsurg_firstcourse_record",
                    document_id=doc_id,
                    title=title,
                    event_time=rec_dt,
                    visible_time=visible_dt,
                    role="current",
                ),
            ),
            display_name=title[:80],
            local_text=text[:240],
        )
        if validate_source_times(fact, end, replay=replay):
            surgeries.append(fact)

    surgeries.sort(key=lambda f: f.event_time, reverse=True)
    return surgeries


_DIAG_EXCLUDE_TYPES = ("出院", "死亡", "尸检", "病理")
_DIAG_PREFIX_NOISE = re.compile(r"^[0-9０-９]+[、.．)）]\s*")


def _clean_diag_name(name: str) -> str:
    return _DIAG_PREFIX_NOISE.sub("", " ".join(str(name or "").split())).strip()


def _extract_doc_diagnosis_lines(row: Row) -> list[str]:
    out: list[str] = []
    for field in (
        "confirmed_diagnosis",
        "preliminary_diagnosis",
        "admission_diagnosis",
        "primary_diagnosis",
        "diagnosis",
    ):
        val = first(row, field)
        if val:
            for part in re.split(r"[\n；;]", val):
                cleaned = _clean_diag_name(part)
                if 2 <= len(cleaned) <= 80:
                    out.append(cleaned)
    return out


def collect_inpatient_diagnoses(
    rows: dict[str, list[Row]],
    events: list[Event],
    admission: datetime | None,
    end: datetime,
    *,
    replay: bool,
) -> list[Fact]:
    """提取截点前合法可见的在院诊断背景（严格排除出院诊断与晚于截点的修改版本）。"""
    diagnoses: list[Fact] = []
    seen_names: set[str] = set()

    def _add(name: str, *, table: str, doc_id: str, title: str, event_dt: datetime, visible_dt: datetime) -> None:
        cleaned = _clean_diag_name(name)
        if not 2 <= len(cleaned) <= 100:
            return
        norm = re.sub(r"[\s，,。；;：:（）()\-—]+", "", cleaned).lower()
        if not norm or norm in seen_names:
            return
        fact = Fact(
            fact_id=make_stable_id("diag", table, doc_id, norm),
            kind="在院诊断",
            event_time=event_dt,
            sources=(
                SourceRef(
                    table=table,
                    document_id=doc_id,
                    title=title,
                    event_time=event_dt,
                    visible_time=visible_dt,
                    role="current",
                ),
            ),
            display_name=cleaned,
            local_text=cleaned,
        )
        if validate_source_times(fact, end, replay=replay):
            seen_names.add(norm)
            diagnoses.append(fact)

    # 1) 结构化在院诊断表（仅入院/首次病程/非出院诊断，严守回放可见时间）
    for table in ("first_course_record_diagnosis", "admission_record_diagnosis", "diagnosis"):
        for row in rows.get(table, []):
            dtype = first(row, "diagnosis_type")
            if any(tok in dtype for tok in _DIAG_EXCLUDE_TYPES):
                continue
            dname = first(row, "diagnosis_name", "diag_name", "name")
            if not dname or dname == first(row, "patient_name"):
                continue
            # 防止 diagnosis.name 字段误作患者姓名（仅认 diagnosis_name/diag_name）
            if not first(row, "diagnosis_name", "diag_name"):
                continue
            event_dt = parse_time(
                first(row, "diagnosis_datetime", "record_time", "record_datetime", "submit_datetime", "create_time")
            )
            if not event_dt:
                if table in ("admission_record_diagnosis", "first_course_record_diagnosis") and admission and not replay:
                    event_dt = admission
                else:
                    continue
            if not _before_cutoff(event_dt, end, replay=replay):
                continue
            if admission and event_dt < admission - timedelta(hours=24):
                continue
            vis_fields = ["submit_datetime", "submit_time", "available_at"]
            if replay:
                vis_fields.extend(("diagnosis_updatetime", "last_modified_datetime", "update_time", "create_time"))
            vis_times = [parse_time(row.get(k)) for k in vis_fields if row.get(k)]
            if replay and (None in vis_times or not vis_times):
                continue
            visible_dt = max([event_dt] + [dt for dt in vis_times if dt is not None])
            if not _before_cutoff(visible_dt, end, replay=replay):
                continue
            doc_id = first(row, "document_id", "diagnosis_id")
            _add(
                dname,
                table=table,
                doc_id=doc_id,
                title=LABELS.get(table, "住院诊断"),
                event_dt=event_dt,
                visible_dt=visible_dt,
            )

    # 2) 可见的入院记录 / 首次病程结构化诊断字段
    for table in ("first_course_record", "admission_record"):
        for row in rows.get(table, []):
            if any(first(row, k) in _INACTIVE for k in ("document_status", "report_status")):
                continue
            event_dt = parse_time(authoritative_document_time_value(row))
            if not event_dt or not _before_cutoff(event_dt, end, replay=replay):
                continue
            vis_fields = ["submit_datetime", "submit_time", "physician_sign_datetime", "available_at"]
            if replay:
                vis_fields.extend(("last_modified_datetime", "update_time", "create_time"))
            vis_times = [parse_time(row.get(k)) for k in vis_fields if row.get(k)]
            if replay and (None in vis_times or not vis_times):
                continue
            visible_dt = max([event_dt] + [dt for dt in vis_times if dt is not None])
            if not _before_cutoff(visible_dt, end, replay=replay):
                continue
            doc_id = first(row, "document_id")
            for dline in _extract_doc_diagnosis_lines(row):
                _add(
                    dline,
                    table=table,
                    doc_id=doc_id,
                    title=LABELS.get(table, table),
                    event_dt=event_dt,
                    visible_dt=visible_dt,
                )

    # 3) 截点前 7 天内已可见专科会诊核心意见（补齐因晚提交上次查房被排空时的多学科住院主诊线索，如普外会诊）
    consult_cutoff = end - timedelta(days=7)
    for event in reversed(events):
        if event.table != "consultation_record" or event.time < consult_cutoff:
            continue
        body = event.body.strip()
        if not body:
            continue
        snippet = body[:200]
        _add(
            f"会诊背景（{event.time:%m-%d %H:%M}）：{snippet}",
            table=event.table,
            doc_id=event.doc_id,
            title=event.title,
            event_dt=event.time,
            visible_dt=event.visible,
        )
        if len(diagnoses) >= 12:
            break

    return diagnoses[:12]
