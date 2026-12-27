"""LX0609-10-02-01、LX0609-10-02-02 转科文书按单次转科事件关联的确定性判定。"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Sequence

from ...automatic_material_scope import source_scope, source_scope_can_judge_absence_defect
from ...material_review import material_review_active, submitted_sample_has_sources
from .continuity_document import continuity_document_issue
from ..positive_evidence_admission import (
    document_validity_issue,
    has_substantive_clinical_content,
    usable_documents,
)
from ..basic_timeliness_facts import (
    parse_authoritative_date,
    parse_authoritative_datetime,
    resolve_document_completion_time_scheme_b,
)
from ..source_evidence_reader import authoritative_document_time_value
from .shared import _clean, has_substantive_course_body_068
from .transfer_llm_association import TransferAssociationPlan


@dataclass(frozen=True)
class TransferDocumentationOutcome:
    final_state: str
    reason_code: str
    display_facts: Mapping[str, Any] | None = None
    consumed_rows: tuple[tuple[str, Mapping[str, Any]], ...] = ()


@dataclass(frozen=True)
class _TransferRecordCandidate:
    state: str
    record_time: datetime | None = None
    row: Mapping[str, Any] | None = None


_TRANSFER_IN_DESTINATION_PATTERN = re.compile(
    r"(?:转入|转至|转往)(?:ICU|[\u4e00-\u9fffA-Za-z0-9]+科)",
    re.IGNORECASE,
)
# 东华也会把“转某科”作为独立的结构化医嘱名称。只对已执行、完整命名的医嘱使用。
_TRANSFER_DESTINATION_ORDER = re.compile(r"转(?!诊|往|出|至|入|科)(ICU|[\u4e00-\u9fffA-Za-z0-9]{1,16}科)", re.I)
_DEDUP_LINKAGE_KEYS = frozenset(
    {
        "dedup_group_key",
        "linked_primary_rule_id",
        "is_deduction_counted",
        "linked_defect_note",
        "dedup_event_key",
        "dedup_event_keys",
    }
)
_NON_CLINICAL_TRANSFER_MARKERS = ("药品", "病案")
_NON_CURRENT_TRANSFER_PREFIX = re.compile(
    r"拟|计划|准备|考虑|建议|暂不|暂缓|不予|无需|未予|取消|拒绝|"
    r"(?:待|等|若|如|如果).*(?:再|后)|(?:稳定|好转)后再"
)
# 多次转科且转出记录未填科室字段时，医师常在提交转科医嘱前数分钟至2小时内先写转出记录；
# 仅当距离上一转科已超24小时（不与上一次24小时窗口冲突）时，允许归属到紧随其后的本次转科事件。
_MULTI_EVENT_UNLABELLED_EARLY_OUT_TOLERANCE = timedelta(hours=2)


def _has_current_transfer_clause(text: str) -> bool:
    """逐分句识别正式转科；计划或否定不得遮蔽另一句已发生转科。"""
    for clause in re.split(r"[，,。；;\n]", text):
        normalized = re.sub(r"\s+", "", clause).strip("：:")
        match = re.search(r"转科", normalized)
        if match is None:
            match = _TRANSFER_IN_DESTINATION_PATTERN.fullmatch(normalized)
        if match is not None and not _NON_CURRENT_TRANSFER_PREFIX.search(
            normalized[:match.start()]
        ):
            return True
    return False


def select_transfer_order_rows(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    """选择已正式下达且指向临床科室的转科医嘱。"""

    selected = []
    for row in rows:
        text = _clean(row.get("order_name") or row.get("record_content"))
        short_name = (
            material_review_active() and _clean(row.get("order_id"))
            and _clean(row.get("order_status")) in {"执行", "执行中", "已执行", "核实"}
            and not _clean(row.get("canceled_datetime"))
            and _TRANSFER_DESTINATION_ORDER.fullmatch(_clean(row.get("order_name")))
        )
        if not short_name and not _has_current_transfer_clause(text):
            continue
        if any(marker in text for marker in _NON_CLINICAL_TRANSFER_MARKERS):
            continue
        if document_validity_issue(row):
            continue
        selected.append(row)
    return tuple(selected)


def _precise_datetime(value: Any) -> datetime | None:
    """只接受带时分秒的值；日期不能被伪造成午夜的转科时间。"""

    return parse_authoritative_datetime(value)


def _date_value(value: Any) -> date | None:
    moment = _precise_datetime(value)
    return moment.date() if moment is not None else parse_authoritative_date(value)


_NON_CURRENT_TRANSFER_STATES = frozenset({"historical", "other_event"})
_DAILY_TRANSFER_DISALLOWED_TITLE_MARKERS = (
    "出院记录",
    "出院小结",
    "死亡记录",
    "死亡讨论",
    "阶段小结",
    "交班记录",
    "接班记录",
    "会诊记录",
    "手术记录",
    "麻醉记录",
    "抢救记录",
    "首次病程",
    "入院记录",
)
_DAILY_TRANSFER_OUT_TITLE_RE = re.compile(r"(?:转出记录|转科转出记录|科间转出记录|转出小结)")
_DAILY_TRANSFER_IN_TITLE_RE = re.compile(r"(?:转入记录|转科转入记录|科间转入记录)")
_DAILY_TRANSFER_GENERIC_TITLES = frozenset({"", "病程记录", "日常病程记录", "转科记录", "转科病程记录"})
_DAILY_TRANSFER_OUT_HEADING_RE = re.compile(
    r"^[\s【\[\(（]*(?:转出记录|转科转出记录|科间转出记录|转出小结)(?:[\s】\]\)）:：\-]|$)"
)
_DAILY_TRANSFER_IN_HEADING_RE = re.compile(
    r"^[\s【\[\(（]*(?:转入记录|转科转入记录|科间转入记录)(?:[\s】\]\)）:：\-]|$)"
)
_DAILY_TRANSFER_OUT_DEPT_PATTERNS = (
    re.compile(r"(?:转出科室|原科室|原所在科室)\s*[:：]\s*([^\n\r，,。；;]{2,24})"),
    re.compile(r"(?:由|自|从)\s*([\u4e00-\u9fffA-Za-z0-9（）()]{2,20}?(?:科|ICU|病区))\s*(?:转出|转入|转往|转至)"),
)
_DAILY_TRANSFER_IN_DEPT_PATTERNS = (
    re.compile(r"(?:转入科室|目的科室|拟转入科室|目标科室)\s*[:：]\s*([^\n\r，,。；;]{2,24})"),
    re.compile(r"(?:拟?转入|转往|转至|转科至|转科到)\s*[:：]?\s*([\u4e00-\u9fffA-Za-z0-9（）()]{2,20}?(?:科|ICU|病区))"),
)
_DAILY_TRANSFER_COURSE_ELEMENT_RE = re.compile(
    r"(?:诊疗经过|诊治经过|入院情况|入院经过|住院经过|住院期间|病史摘要|入院后|经[^，,。；;\n]{2,30}治疗)"
)
_DAILY_TRANSFER_REASON_ELEMENT_RE = re.compile(
    r"(?:转科原因|转出原因|转入原因|转科目的|转出目的|因[^，,。；;\n]{2,30}(?:转科|转出|转入|转往|转至))"
)
_DAILY_TRANSFER_STATUS_ELEMENT_RE = re.compile(
    r"(?:目前情况|当前病情|目前病情|转出情况|转入情况|查体|目前诊断|转出诊断|转入诊断|初步诊断|生命体征|注意事项)"
)
_DAILY_TRANSFER_PLAN_ELEMENT_RE = re.compile(
    r"(?:转入(?:诊疗|治疗)?计划|诊疗计划|治疗计划|下一步(?:诊疗|治疗|处理)|处理计划|转入后(?:诊疗|治疗|拟)|拟行[^，,。；;\n]{2,24}|继续予[^，,。；;\n]{2,24})"
)
_MIN_DAILY_TRANSFER_BODY_CHARS = 25


def _transfer_record_time_value(row: Mapping[str, Any]) -> Any:
    """正式转科表优先读 record_time/record_datetime/submit_time/submit_datetime，缺失时支持 WP-A 投影的 physician_sign_datetime；
    日常病程跨表替代文书严格只读真实记录时间 record_time/record_datetime（严禁使用 submit_datetime）。
    """
    if row.get("_daily_course_transfer_fallback"):
        for field in ("record_time", "record_datetime"):
            value = row.get(field)
            if value is not None and str(value).strip():
                return value
        return None
    primary = authoritative_document_time_value(row)
    if primary is not None and str(primary).strip():
        return primary
    sign_dt = row.get("physician_sign_datetime")
    if sign_dt is not None and str(sign_dt).strip():
        return sign_dt
    return None


def _daily_transfer_real_record_time(row: Mapping[str, Any]) -> tuple[datetime | None, bool]:
    """日常病程转科替代文书严格仅采信 record_time/record_datetime，绝不以 submit_datetime 替代。"""
    raw_values = [
        row[field]
        for field in ("record_time", "record_datetime")
        if row.get(field) is not None and str(row[field]).strip()
    ]
    if not raw_values:
        return None, False
    parsed = {_precise_datetime(val) for val in raw_values}
    if None in parsed:
        return None, False
    if len(parsed) > 1:
        return None, True
    return parsed.pop(), False


def _extract_department_from_body(body: str, patterns: Sequence[re.Pattern[str]]) -> str:
    for pattern in patterns:
        match = pattern.search(body)
        if match:
            candidate = _clean(match.group(1)).strip("：:，,。；; ")
            if candidate:
                return candidate
    return ""


def _daily_transfer_elements_complete(body: str, *, kind: str) -> bool:
    """核实日常病程中独立转入/转出记录是否具备完整规范要素，绝不放行一句话简述。"""
    compact = re.sub(r"\s+", "", body)
    if len(compact) < _MIN_DAILY_TRANSFER_BODY_CHARS:
        return False
    has_course = bool(_DAILY_TRANSFER_COURSE_ELEMENT_RE.search(body))
    has_status = bool(_DAILY_TRANSFER_STATUS_ELEMENT_RE.search(body))
    if kind == "transfer_out":
        has_reason = bool(_DAILY_TRANSFER_REASON_ELEMENT_RE.search(body))
        return has_course and has_reason and has_status
    has_plan = bool(_DAILY_TRANSFER_PLAN_ELEMENT_RE.search(body))
    has_course_or_reason = has_course or bool(_DAILY_TRANSFER_REASON_ELEMENT_RE.search(body))
    return has_course_or_reason and has_status and has_plan


def extract_daily_course_transfer_records(
    daily_course_rows: Sequence[Mapping[str, Any]],
    *,
    kind: str,
) -> tuple[tuple[Mapping[str, Any], Mapping[str, Any]], ...]:
    """H10：当专用转科表为空时，从 daily_course_record 识别独立、完整、规范的转入/转出记录。

    返回 ``((adapted_row, original_row), ...)``；绝不采信出院记录简述，绝不以 submit_datetime 替代真实记录时间。
    """
    if kind not in {"transfer_in", "transfer_out"} or not daily_course_rows:
        return ()
    usable_rows, _ = usable_documents(daily_course_rows)
    title_re = _DAILY_TRANSFER_OUT_TITLE_RE if kind == "transfer_out" else _DAILY_TRANSFER_IN_TITLE_RE
    opposite_re = _DAILY_TRANSFER_IN_TITLE_RE if kind == "transfer_out" else _DAILY_TRANSFER_OUT_TITLE_RE
    heading_re = _DAILY_TRANSFER_OUT_HEADING_RE if kind == "transfer_out" else _DAILY_TRANSFER_IN_HEADING_RE

    matched: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    for row in usable_rows:
        if not _clean(row.get("document_id") or row.get("id")):
            continue
        title = re.sub(r"\s+", "", _clean(row.get("document_title") or row.get("title")))
        if any(marker in title for marker in _DAILY_TRANSFER_DISALLOWED_TITLE_MARKERS):
            continue
        body = str(row.get("record_content") or row.get("content") or "").strip()
        if not body or not has_substantive_clinical_content(body) or not has_substantive_course_body_068(row):
            continue
        first_line = body.splitlines()[0].strip() if body.splitlines() else ""
        if title_re.search(title):
            if opposite_re.search(title) and not heading_re.search(first_line):
                continue
        elif title in _DAILY_TRANSFER_GENERIC_TITLES and heading_re.search(first_line):
            pass
        else:
            continue

        out_dept = _clean(row.get("transferout_department")) or _extract_department_from_body(
            body, _DAILY_TRANSFER_OUT_DEPT_PATTERNS
        )
        in_dept = _clean(row.get("transferin_department")) or _extract_department_from_body(
            body, _DAILY_TRANSFER_IN_DEPT_PATTERNS
        )
        if not out_dept or not in_dept:
            continue
        if not _daily_transfer_elements_complete(body, kind=kind):
            continue

        # 剥离 submit_time/submit_datetime，彻底杜绝以提交时间替代真实转科记录时间。
        adapted = {
            k: v
            for k, v in row.items()
            if k not in {"submit_time", "submit_datetime", "physician_sign_datetime"}
        }
        adapted["transferout_department"] = out_dept
        adapted["transferin_department"] = in_dept
        adapted["_daily_course_transfer_fallback"] = True
        matched.append((adapted, row))
    return tuple(matched)


def _transfer_continuity_issue(
    row: Mapping[str, Any],
    *,
    timing: bool,
) -> str:
    """核验转科文书实质内容与完成时间：
    - 专用表支持 WP-A 投影字段 treatment_course/current_situation 及 physician_sign_datetime 备选；
    - 日常病程替代文书严守真实记录时间 record_time/record_datetime，严禁 submit_datetime 替代。
    """
    if row.get("_daily_course_transfer_fallback"):
        issue = continuity_document_issue(
            row,
            timing=timing,
            allow_submit_completion_time=False,
        )
        return issue

    if not str(row.get("document_id") or "").strip():
        return "required_field_missing"
    has_substantive_field = any(
        has_substantive_clinical_content(row.get(field))
        for field in (
            "record_content",
            "transfer_purpose",
            "transfer_treatment_plan",
            "treatment_course",
            "current_situation",
        )
    )
    if not has_substantive_field:
        return "required_field_missing"
    if str(row.get("record_content") or "").strip() and not (
        has_substantive_course_body_068(row)
        or any(
            has_substantive_clinical_content(row.get(field))
            for field in (
                "transfer_purpose",
                "transfer_treatment_plan",
                "treatment_course",
                "current_situation",
            )
        )
    ):
        return "required_field_missing"
    if not timing:
        return ""
    resolution = resolve_document_completion_time_scheme_b(row)
    if not resolution.issue:
        return ""
    if (
        resolution.issue == "authoritative_time_missing"
        and parse_authoritative_datetime(row.get("physician_sign_datetime")) is not None
        and not document_validity_issue(row)
    ):
        return ""
    return resolution.issue


def _candidate_for_order(
    row: Mapping[str, Any], *, order_time: datetime
) -> _TransferRecordCandidate:
    # transfer_date 描述转科事件发生日期，用于排除既往或超出24小时窗口的其他转科事件：
    # 允许跨午夜转科（如 27日 23:55 医嘱、28日 00:10 书写且 transfer_date=28日），
    # 但排除早于 transfer_date 当日书写的未来事件记录（如 27日 09:30/10:01 书写而 transfer_date=28日）
    # 以及缺书写时间且 transfer_date 晚于医嘱日期的记录。
    transfer_date_value = row.get("transfer_date")
    transfer_date = _date_value(transfer_date_value)
    if transfer_date is not None:
        if transfer_date < order_time.date():
            return _TransferRecordCandidate("historical", row=row)
        if transfer_date > (order_time + timedelta(hours=24)).date():
            return _TransferRecordCandidate("other_event", row=row)

    document_value = _transfer_record_time_value(row)
    document_time = _precise_datetime(document_value)
    if document_time is not None:
        if transfer_date is not None and document_time.date() < transfer_date:
            return _TransferRecordCandidate("other_event", row=row)
        return _TransferRecordCandidate(
            "historical" if document_time < order_time else "current",
            document_time,
            row,
        )
    if document_value is not None and str(document_value).strip():
        if transfer_date is not None and transfer_date > order_time.date():
            return _TransferRecordCandidate("other_event", row=row)
        return _TransferRecordCandidate("time_unknown", row=row)

    # transfer_date 是兼容字段。仅日期不能证明同日先后及24小时边界；
    # 无书写时间时，显式标注晚于医嘱日期的纯日期 transfer_date 视为其他事件。
    transfer_date_time = _precise_datetime(transfer_date_value)
    if transfer_date_time is not None:
        return _TransferRecordCandidate(
            "historical" if transfer_date_time < order_time else "current",
            transfer_date_time,
            row,
        )
    if transfer_date is not None and transfer_date > order_time.date():
        return _TransferRecordCandidate("other_event", row=row)
    return _TransferRecordCandidate("time_unknown", row=row)


def _record_state(
    *,
    records: Sequence[Mapping[str, Any]],
    order_time: datetime,
    early_out_order: Mapping[str, Any] | None = None,
    order: Mapping[str, Any] | None = None,
    skip_department_conflict: bool = False,
) -> tuple[str, datetime | None, tuple[Mapping[str, Any], ...]]:
    """返回单类文书与唯一转科医嘱的关联状态及唯一时间。"""

    if not records:
        return "missing", None, ()
    candidates = tuple(_candidate_for_order(row, order_time=order_time) for row in records)
    current = tuple(item for item in candidates if item.state == "current")
    if (
        not skip_department_conflict
        and order is not None
        and any(_departments_conflict(item.row, order) for item in current)
    ):
        return "multiple", None, tuple(item.row for item in current)
    has_unknown = any(item.state == "time_unknown" for item in candidates)
    # 主控代定口径（2026-10-18，待客户复核），基线072/073：
    # 提前不超过24小时的转出须科室对应且为唯一候选，不能只凭时间接受。
    early = tuple((row, moment) for row in records
                  if (moment := _precise_datetime(_transfer_record_time_value(row))) is not None
                  and order_time - timedelta(hours=24) <= moment < order_time
                  and (_date_value(row.get("transfer_date")) is None
                       or _date_value(row.get("transfer_date")) == order_time.date()))
    if current and early_out_order is not None and not skip_department_conflict:
        # 已有当前记录时，不把科室不对应的历史文书新增为本次候选。
        early = tuple(item for item in early if _departments_correspond(item[0], early_out_order))
    if early_out_order is not None and early:
        if (
            current
            or len(early) > 1
            or (not skip_department_conflict and not _departments_compatible(early[0][0], early_out_order))
        ):
            return "multiple", None, tuple(records)
        if has_unknown:
            return "time_unknown", None, tuple(records)
        return "matched", early[0][1], (early[0][0],)
    if len(current) > 1:
        formal_current = tuple(
            item for item in current if not (item.row or {}).get("_daily_course_transfer_fallback")
        )
        if formal_current and len(formal_current) < len(current):
            current = formal_current
    if len(current) > 1:
        return "multiple", None, tuple(item.row for item in current)
    if current and has_unknown:
        return "time_unknown", None, tuple(
            item.row for item in candidates if item.state not in _NON_CURRENT_TRANSFER_STATES
        )
    if current:
        return "matched", current[0].record_time, (current[0].row,)
    if has_unknown:
        return "time_unknown", None, tuple(item.row for item in candidates if item.state == "time_unknown")
    if any(item.state == "historical" for item in candidates):
        return "historical", None, ()
    return "other_event", None, ()


def _unique_order_time(row: Mapping[str, Any]) -> tuple[datetime | None, bool]:
    """同一医嘱的多个正式时间必须一致，不能按字段顺序静默择一；主时间全缺时支持 planned_start_datetime 备选。"""

    raw_values = tuple(row[field] for field in ("start_time", "order_time", "prescribed_datetime")
                       if row.get(field) is not None and str(row[field]).strip())
    if not raw_values and row.get("planned_start_datetime") is not None and str(row["planned_start_datetime"]).strip():
        raw_values = (row["planned_start_datetime"],)
    values = tuple(_precise_datetime(value) for value in raw_values)
    if any(value is None for value in values):
        return None, False
    unique_values = tuple(dict.fromkeys(values))
    if len(unique_values) > 1:
        return None, True
    return (unique_values[0] if unique_values else None), False


def _target_department(order: Mapping[str, Any]) -> str:
    value = order.get("transferin_department") or order.get("target_department")
    if value:
        return re.sub(r"\s+", "", _clean(value)).upper()
    text = re.sub(r"\s+", "", _clean(order.get("order_name") or order.get("record_content")))
    match = re.search(r"(?:转科至|转科到|转入|转往|转至)[:：]?([\u4e00-\u9fffA-Za-z0-9]+?科|ICU)(?=$|[，,。；;（(])", text, re.IGNORECASE)
    if not match and material_review_active():
        match = _TRANSFER_DESTINATION_ORDER.fullmatch(_clean(order.get("order_name")))
    return match.group(1).upper() if match else ""


def _department_tokens(value: Any) -> frozenset[str]:
    """纯结构化科室规范化：统一全半角括号，拆分“全称(简称)”形式的显式括号别名。"""
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", _clean(value))).upper()
    if not normalized:
        return frozenset()
    tokens = {normalized}
    if "(" in normalized and ")" in normalized:
        outer = re.sub(r"\([^()]*\)", "", normalized).strip()
        if outer:
            tokens.add(outer)
        for inner in re.findall(r"\(([^()]+)\)", normalized):
            cleaned_inner = inner.strip()
            if cleaned_inner:
                tokens.add(cleaned_inner)
    return frozenset(tokens)


def _departments_equal(left: Any, right: Any) -> bool:
    left_tokens = _department_tokens(left)
    right_tokens = _department_tokens(right)
    return bool(left_tokens and right_tokens and not left_tokens.isdisjoint(right_tokens))


def _departments_correspond(record: Mapping[str, Any], order: Mapping[str, Any]) -> bool:
    if _departments_conflict(record, order):
        return False
    target = _target_department(order)
    record_target = record.get("transferin_department")
    current = order.get("current_department") or order.get("transferout_department")
    record_source = record.get("transferout_department")
    return _departments_equal(target, record_target) or _departments_equal(current, record_source)


def _departments_conflict(record: Mapping[str, Any], order: Mapping[str, Any]) -> bool:
    """已提供的科室身份必须一致，不能以时间接近或另一端匹配掩盖冲突。"""
    pairs = (
        (_target_department(order), record.get("transferin_department")),
        (order.get("current_department") or order.get("transferout_department"),
         record.get("transferout_department")),
    )
    return any(
        _department_tokens(left)
        and _department_tokens(right)
        and _department_tokens(left).isdisjoint(_department_tokens(right))
        for left, right in pairs
    )


def _departments_compatible(record: Mapping[str, Any], order: Mapping[str, Any]) -> bool:
    """单次转科、唯一提前转出记录时的科室核对：科室对应，或记录未填任何科室字段。

    Claude 代定口径（2026-10-22，用户授权，C03/C09）：转出记录比转科医嘱早几分钟书写且未填科室，
    科室无从矛盾；住院内仅一次转科医嘱、仅此一份提前转出记录时关联唯一，按时间接受。
    记录填了科室但与医嘱不对应时仍不接受。
    """
    if _departments_correspond(record, order):
        return True
    return not any(_clean(record.get(field)) for field in ("transferin_department", "transferout_department"))


def _group_transfer_orders(
    ordered: Sequence[tuple[datetime, Mapping[str, Any]]],
    transfer_in_rows: Sequence[Mapping[str, Any]],
) -> tuple[tuple[datetime, Mapping[str, Any]], ...]:
    """主控代定口径（2026-10-18，待客户复核），基线072/073：相邻同目标合并。"""
    groups = []
    previous_time = None
    previous_target = ""
    in_times = tuple(_precise_datetime(_transfer_record_time_value(row)) for row in transfer_in_rows)
    for moment, order in ordered:
        target = _target_department(order)
        merge = (previous_time is not None and target and target == previous_target
                 and moment - previous_time <= timedelta(hours=24)
                 and all(value is not None and not previous_time <= value <= moment for value in in_times))
        if not merge:
            groups.append((moment, order))
        previous_time, previous_target = moment, target
    return tuple(groups)


def _transfer_event_dedup_token(order: Mapping[str, Any], order_time: datetime) -> str:
    """B1/SC01：为单次转科事件构造脱敏、稳定、确定性的事件键（不含原始患者/病历敏感信息）。"""
    signature = "|".join(
        (
            _clean(order.get("order_id")),
            order_time.strftime("%Y%m%d%H%M%S"),
            _target_department(order),
        )
    )
    digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:12]
    return f"tr_{digest}"


def _attach_transfer_dedup_facts(
    facts: dict[str, Any],
    *,
    rule_id: str,
    dedup_keys: Sequence[str],
) -> dict[str, Any]:
    """按 B1 口径挂载 (转科事件, 方向, 缺件/超时) 精确去重键。

    - 仅当存在缺失键（:missing）时，10-02-02 标记主责分组；
    - 10-02-01 仅在全部违规键均为 :missing（无独立 :late 超时）时才关联主责 10-02-02，
      若存在任何 :late 键则保留为独立时限扣分键（由评分层逐槽位判定，绝不整组免扣）。
    """
    unique_keys = sorted({key for key in dedup_keys if key})
    if not unique_keys:
        return facts
    updated = dict(facts)
    updated["dedup_event_keys"] = unique_keys
    updated["dedup_event_key"] = unique_keys[0]
    if rule_id == "LX0609-10-02-02":
        updated["dedup_group_key"] = "transfer_record_missing"
    elif rule_id == "LX0609-10-02-01":
        if all(key.endswith(":missing") for key in unique_keys):
            updated["dedup_group_key"] = "transfer_record_missing"
            updated["linked_primary_rule_id"] = "LX0609-10-02-02"
    return updated


def _strip_dedup_linkage_keys(facts: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(facts, Mapping):
        return {}
    return {k: v for k, v in facts.items() if k not in _DEDUP_LINKAGE_KEYS}


def _merge_daily_course_transfer_rows(
    formal_rows: Sequence[Mapping[str, Any]],
    daily_course_rows: Sequence[Mapping[str, Any]],
    *,
    kind: str,
    daily_origin_by_id: dict[int, Mapping[str, Any]] | None = None,
) -> tuple[Mapping[str, Any], ...]:
    """J03：两次或多次转科分别存于专表与日常病程时，保留专表同时补入不重复的日常病程转科文书。"""
    base = tuple(formal_rows)
    if not daily_course_rows:
        return base
    daily_pairs = extract_daily_course_transfer_records(daily_course_rows, kind=kind)
    if not daily_pairs:
        return base
    if not base:
        if daily_origin_by_id is not None:
            for adapted, orig in daily_pairs:
                daily_origin_by_id[id(adapted)] = orig
        return tuple(adapted for adapted, _orig in daily_pairs)

    formal_doc_ids = {
        _clean(row.get("document_id") or row.get("id"))
        for row in base
        if _clean(row.get("document_id") or row.get("id"))
    }
    formal_signatures = {
        (
            _precise_datetime(_transfer_record_time_value(row)),
            _department_tokens(row.get("transferout_department")),
            _department_tokens(row.get("transferin_department")),
        )
        for row in base
        if _precise_datetime(_transfer_record_time_value(row)) is not None
    }
    merged = list(base)
    for adapted, orig in daily_pairs:
        doc_id = _clean(adapted.get("document_id") or adapted.get("id"))
        if doc_id and doc_id in formal_doc_ids:
            continue
        sig = (
            _precise_datetime(_transfer_record_time_value(adapted)),
            _department_tokens(adapted.get("transferout_department")),
            _department_tokens(adapted.get("transferin_department")),
        )
        if sig[0] is not None and sig in formal_signatures:
            continue
        if daily_origin_by_id is not None:
            daily_origin_by_id[id(adapted)] = orig
        merged.append(adapted)
    return tuple(merged)


def _display_facts(
    *,
    rule_id: str,
    order_time: datetime | None,
    transfer_in_state: str,
    transfer_in_time: datetime | None,
    transfer_out_state: str,
    transfer_out_time: datetime | None,
) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "verification_kind": (
            "transfer_record_timeliness_check"
            if rule_id == "LX0609-10-02-01"
            else "transfer_record_presence_check"
        ),
        "transfer_order_time": order_time.isoformat(sep=" ") if order_time else None,
        "transfer_in_time": (
            transfer_in_time.isoformat(sep=" ") if transfer_in_time else None
        ),
        "transfer_out_time": (
            transfer_out_time.isoformat(sep=" ") if transfer_out_time else None
        ),
    }
    if rule_id == "LX0609-10-02-01" and order_time is not None:
        facts["threshold_hours"] = 24
        facts["transfer_in_interval_hours"] = (
            round((transfer_in_time - order_time).total_seconds() / 3600, 2)
            if transfer_in_time is not None
            else None
        )
        facts["transfer_out_interval_hours"] = (
            round((transfer_out_time - order_time).total_seconds() / 3600, 2)
            if transfer_out_time is not None
            else None
        )
    if rule_id == "LX0609-10-02-02":
        facts["transfer_in_associated"] = (
            True if transfer_in_state == "matched"
            else False if transfer_in_state in {"missing", *_NON_CURRENT_TRANSFER_STATES}
            else None
        )
        facts["transfer_out_associated"] = (
            True if transfer_out_state == "matched"
            else False if transfer_out_state in {"missing", *_NON_CURRENT_TRANSFER_STATES}
            else None
        )
    return facts


def _transfer_window_state(
    *,
    order_time: datetime,
    evaluation_horizon_date: date | None,
    evaluation_horizon_datetime: datetime | None,
    evaluation_horizon_error: str | None,
) -> tuple[bool | None, str | None]:
    """判断转科后 24 小时观察窗是否成熟，不用快照创建时间替代评价终点。"""

    if evaluation_horizon_error:
        return None, evaluation_horizon_error
    if evaluation_horizon_datetime is not None:
        if evaluation_horizon_datetime < order_time:
            return None, "authoritative_time_conflict"
        return evaluation_horizon_datetime >= order_time + timedelta(hours=24), None
    if evaluation_horizon_date is None:
        return None, "authoritative_time_missing"
    if evaluation_horizon_date < order_time.date():
        return None, "authoritative_time_conflict"
    # 仅日期不能证明已越过当日的 24 小时时点，按保守口径继续等待。
    return evaluation_horizon_date > (order_time + timedelta(hours=24)).date(), None


_VERIFIED_TRANSFER_COVERAGE = frozenset({"complete", "registered_materials_complete"})
_VERIFIED_TRANSFER_PUBLICATION = frozenset({"verified", "receipt_verified"})


def _transfer_missing_sources_coverage_proven(
    missing_sources: Sequence[str],
    explicit_override: bool | None = None,
) -> bool:
    if explicit_override is not None:
        return bool(explicit_override)
    if not material_review_active():
        return True
    if not missing_sources:
        return False
    if submitted_sample_has_sources(*missing_sources):
        return True
    for key in missing_sources:
        scope = source_scope(key)
        if not isinstance(scope, Mapping):
            return False
        cov = str(scope.get("coverage") or "").strip().lower()
        pub = str(scope.get("publication") or "").strip().lower()
        if (
            not source_scope_can_judge_absence_defect(scope)
            or cov not in _VERIFIED_TRANSFER_COVERAGE
            or scope.get("can_judge_clinical_absence") is not True
            or pub not in _VERIFIED_TRANSFER_PUBLICATION
        ):
            return False
    return True


def _transfer_doc_completion_time(row: Mapping[str, Any]) -> datetime | None:
    """转科文书完成时间（方案 B）：优先 record_time/record_datetime，缺失时用合法有效 submit_datetime。"""
    if material_review_active():
        resolution = resolve_document_completion_time_scheme_b(row)
        return resolution.completion_time
    return _precise_datetime(authoritative_document_time_value(row))


def evaluate_transfer_documentation(
    *,
    rule_id: str,
    nondrug_order_error: str,
    transfer_in_error: str,
    transfer_out_error: str,
    nondrug_order_rows: Sequence[Mapping[str, Any]],
    transfer_in_rows: Sequence[Mapping[str, Any]],
    transfer_out_rows: Sequence[Mapping[str, Any]],
    daily_course_rows: Sequence[Mapping[str, Any]] = (),
    evaluation_horizon_date: date | None = None,
    evaluation_horizon_datetime: datetime | None = None,
    evaluation_horizon_error: str | None = None,
    evaluation_visibility_date: date | None = None,
    skip_department_conflict: bool = False,
    source_coverage_complete: bool | None = None,
) -> TransferDocumentationOutcome:
    """逐次关联转科记录；不同事件不能复用同一份文书。

    H10：优先读取正式 transfer_in_record / transfer_out_record；当专用表为空时，允许识别
    daily_course_record 中独立、完整、规范且带真实 record_time/record_datetime 的转入/转出记录。
    """

    consumed: list[tuple[str, Mapping[str, Any]]] = []
    daily_origin_by_id: dict[int, Mapping[str, Any]] = {}

    def record_consumed(default_source: str, row: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
        if id(row) in daily_origin_by_id:
            return ("daily_course_record", daily_origin_by_id[id(row)])
        return (default_source, row)

    def outcome(state, reason, facts=None):
        return TransferDocumentationOutcome(state, reason, facts, tuple(consumed))

    source_error = nondrug_order_error or transfer_in_error or transfer_out_error
    if source_error:
        return outcome("data_gap", source_error)
    orders = select_transfer_order_rows(nondrug_order_rows)
    if not orders:
        if material_review_active():
            if transfer_in_rows or transfer_out_rows:
                return outcome("data_gap", "association_failed")
            if not nondrug_order_rows:
                return outcome("data_gap", "source_empty")
        return outcome("not_applicable", "trigger_absent_complete")
    consumed.extend(("inpat_nondrug_order", row) for row in orders)
    transfer_in_rows = _merge_daily_course_transfer_rows(
        transfer_in_rows,
        daily_course_rows,
        kind="transfer_in",
        daily_origin_by_id=daily_origin_by_id,
    )
    transfer_out_rows = _merge_daily_course_transfer_rows(
        transfer_out_rows,
        daily_course_rows,
        kind="transfer_out",
        daily_origin_by_id=daily_origin_by_id,
    )
    if rule_id == "LX0609-10-02-01":
        def visible(row):
            if evaluation_horizon_error or (evaluation_horizon_date is None and evaluation_horizon_datetime is None):
                return True
            clock = _precise_datetime(_transfer_record_time_value(row))
            if clock is None and not _clean(_transfer_record_time_value(row)):
                clock = _precise_datetime(row.get("transfer_date"))
            if clock is None:
                return True
            if evaluation_visibility_date is not None:
                # 终末病例的出院是观察终点，补写文书按既有任务冻结日判断可见性。
                return clock.date() <= evaluation_visibility_date
            return (clock <= evaluation_horizon_datetime if evaluation_horizon_datetime is not None
                    else clock.date() <= evaluation_horizon_date)

        transfer_in_rows = tuple(row for row in transfer_in_rows if visible(row))
        transfer_out_rows = tuple(row for row in transfer_out_rows if visible(row))
    transfer_in_rows, in_issue = usable_documents(transfer_in_rows)
    transfer_out_rows, out_issue = usable_documents(transfer_out_rows)
    if in_issue or out_issue:
        return outcome("data_gap", in_issue or out_issue)
    # 日常病程替代文书若同时存在 record_time 与 record_datetime 且不一致，直接报权威时间冲突。
    for row in (*transfer_in_rows, *transfer_out_rows):
        if row.get("_daily_course_transfer_fallback"):
            _, daily_conflict = _daily_transfer_real_record_time(row)
            if daily_conflict:
                return outcome("data_gap", "authoritative_time_conflict")
    if len(orders) != 1:
        times = [_unique_order_time(order) for order in orders]
        if any(conflict for _, conflict in times):
            return outcome("data_gap", "authoritative_time_conflict")
        if any(value is None for value, _ in times):
            return outcome("data_gap", "authoritative_time_missing")
        ordered = sorted(zip((value for value, _ in times), orders), key=lambda item: item[0])
        grouped = _group_transfer_orders(ordered, transfer_in_rows)
        if len(grouped) == 1:
            merged_outcome = evaluate_transfer_documentation(
                rule_id=rule_id, nondrug_order_error="", transfer_in_error="", transfer_out_error="",
                nondrug_order_rows=(grouped[0][1],), transfer_in_rows=transfer_in_rows,
                transfer_out_rows=transfer_out_rows, evaluation_horizon_date=evaluation_horizon_date,
                evaluation_horizon_datetime=evaluation_horizon_datetime,
                evaluation_horizon_error=evaluation_horizon_error,
                evaluation_visibility_date=evaluation_visibility_date,
                source_coverage_complete=source_coverage_complete,
            )
            consumed.extend(
                record_consumed(src, r) for src, r in merged_outcome.consumed_rows
            )
            return outcome(merged_outcome.final_state, merged_outcome.reason_code, merged_outcome.display_facts)
        # 不同目标或有中间转入记录均保留多次转科；支持时间严格递增且各文书可唯一归属的多转科（含两入一出）配对。
        all_records_timed = all(
            _precise_datetime(_transfer_record_time_value(row)) is not None
            for row in (*transfer_in_rows, *transfer_out_rows)
        )
        department_ownership = (
            all(_target_department(order) for _, order in grouped)
            and all_records_timed
            and all(sum(_departments_correspond(row, order) for _, order in grouped) == 1
                    for row in (*transfer_in_rows, *transfer_out_rows))
        )
        # 两入一出等多次转科场景：即使两次转科间隔 <= 24h，只要存在至少与事件数相等的转入记录、
        # 转科医嘱间隔 >= 1h（排除数分钟内改签/作废替代医嘱交 LLM 语义关联）、全部文书带精确时间，
        # 且每份转入文书均有唯一时段归属且不与目标科室冲突，才允许确定性逐次事件配对。
        chronological_separable = (
            len(transfer_in_rows) >= len(grouped)
            and all_records_timed
            and all(
                later[0] >= earlier[0] + timedelta(hours=1)
                for earlier, later in zip(grouped, grouped[1:])
            )
            and all(
                sum(
                    1
                    for idx, (start, ord_row) in enumerate(grouped)
                    if not _departments_conflict(row, ord_row)
                    and start <= _precise_datetime(_transfer_record_time_value(row))
                    and (
                        idx + 1 == len(grouped)
                        or _precise_datetime(_transfer_record_time_value(row)) < grouped[idx + 1][0]
                    )
                ) == 1
                for row in transfer_in_rows
            )
        )
        if len({value for value, _ in grouped}) == len(grouped) and (
            all(later[0] > earlier[0] + timedelta(hours=24)
                for earlier, later in zip(grouped, grouped[1:]))
            or department_ownership
            or chronological_separable
        ):
            outcomes = []
            out_records_by_event: list[list[Mapping[str, Any]]] = [[] for _ in grouped]
            for row in transfer_out_rows:
                if department_ownership:
                    owner = next(index for index, (_start, order) in enumerate(grouped)
                                 if _departments_correspond(row, order))
                    out_records_by_event[owner].append(row)
                    continue
                moment = _precise_datetime(_transfer_record_time_value(row))
                if moment is None:
                    for selected_rows in out_records_by_event:
                        selected_rows.append(row)
                    continue
                row_transfer_date = _date_value(row.get("transfer_date"))
                normal = next((index for index in reversed(range(len(grouped)))
                               if _candidate_for_order(row, order_time=grouped[index][0]).state == "current"), None)
                early_indexes = [index for index, (start, order) in enumerate(grouped)
                                 if start - timedelta(hours=24) <= moment < start
                                 and _departments_correspond(row, order)
                                 and (row_transfer_date is None or row_transfer_date == start.date())]
                if len(early_indexes) > 1 or (early_indexes and normal is not None
                        and _departments_correspond(row, grouped[normal][1])):
                    return outcome("data_gap", "association_failed", {
                        "failure_kind": "transfer_event_association_gap", "transfer_order_count": len(orders),
                        "transfer_in_count": len(transfer_in_rows), "transfer_out_count": len(transfer_out_rows),
                    })
                owner = early_indexes[0] if early_indexes else normal
                if (
                    not early_indexes
                    and not any(_clean(row.get(field)) for field in ("transferin_department", "transferout_department"))
                    and (normal is None or moment > grouped[normal][0] + timedelta(hours=24))
                ):
                    near_early_indexes = [
                        index
                        for index, (start, _order) in enumerate(grouped)
                        if start - _MULTI_EVENT_UNLABELLED_EARLY_OUT_TOLERANCE <= moment < start
                        and (row_transfer_date is None or row_transfer_date == start.date())
                    ]
                    if len(near_early_indexes) == 1:
                        owner = near_early_indexes[0]
                if (
                    owner is None
                    and grouped[0][0] - timedelta(hours=24) <= moment < grouped[0][0]
                    and (row_transfer_date is None or row_transfer_date == grouped[0][0].date())
                ):
                    owner = 0
                if owner is not None:
                    out_records_by_event[owner].append(row)
            for index, (start, order) in enumerate(grouped):
                end = grouped[index + 1][0] if index + 1 < len(grouped) else None

                def event_records(rows: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
                    if department_ownership:
                        return tuple(row for row in rows if _departments_correspond(row, order))
                    selected = []
                    for row in rows:
                        candidate = _candidate_for_order(row, order_time=start)
                        if candidate.state == "time_unknown" or (
                            candidate.state == "current"
                            and (end is None or candidate.record_time < end)
                        ):
                            selected.append(row)
                    return tuple(selected)

                outcomes.append(evaluate_transfer_documentation(
                    rule_id=rule_id, nondrug_order_error="", transfer_in_error="", transfer_out_error="",
                    nondrug_order_rows=(order,),
                    transfer_in_rows=event_records(transfer_in_rows),
                    transfer_out_rows=tuple(out_records_by_event[index]),
                    evaluation_horizon_date=evaluation_horizon_date,
                    evaluation_horizon_datetime=evaluation_horizon_datetime,
                    evaluation_horizon_error=evaluation_horizon_error,
                    evaluation_visibility_date=evaluation_visibility_date,
                    source_coverage_complete=source_coverage_complete,
                ))
            for event_outcome in outcomes:
                consumed.extend(
                    record_consumed(src, r) for src, r in event_outcome.consumed_rows
                )
            # 已明确的一次缺文书/超时足以证明不合规；其余事件仍逐项保留。
            priority = {"non_compliant": 0, "data_gap": 1, "not_applicable": 2, "compliant": 3}
            selected = min(outcomes, key=lambda item: priority[item.final_state])
            aggregated_dedup_keys: list[str] = []
            for ev_outcome in outcomes:
                if ev_outcome.final_state != "non_compliant" or not isinstance(ev_outcome.display_facts, Mapping):
                    continue
                for raw_key in ev_outcome.display_facts.get("dedup_event_keys") or ():
                    if isinstance(raw_key, str) and raw_key and raw_key not in aggregated_dedup_keys:
                        aggregated_dedup_keys.append(raw_key)
            multi_facts = {
                **_strip_dedup_linkage_keys(selected.display_facts),
                "transfer_order_count": len(orders),
                "event_checks": [
                    {
                        "status": item.final_state,
                        "reason_code": item.reason_code,
                        **_strip_dedup_linkage_keys(item.display_facts),
                    }
                    for item in outcomes
                ],
            }
            if selected.final_state == "non_compliant" and aggregated_dedup_keys:
                multi_facts = _attach_transfer_dedup_facts(
                    multi_facts, rule_id=rule_id, dedup_keys=aggregated_dedup_keys
                )
            return outcome(selected.final_state, selected.reason_code, multi_facts)
        consumed.extend(record_consumed("transfer_in_record", row) for row in transfer_in_rows)
        consumed.extend(record_consumed("transfer_out_record", row) for row in transfer_out_rows)
        return outcome(
            "data_gap",
            "association_failed",
            {
                "failure_kind": "transfer_event_association_gap",
                "transfer_order_count": len(orders),
                "transfer_in_count": len(transfer_in_rows),
                "transfer_out_count": len(transfer_out_rows),
            },
        )

    order_time, order_time_conflict = _unique_order_time(orders[0])
    if order_time_conflict:
        return outcome("data_gap", "authoritative_time_conflict")
    if order_time is None:
        return outcome("data_gap", "authoritative_time_missing")

    transfer_in_state, transfer_in_time, selected_in = _record_state(
        records=transfer_in_rows,
        order_time=order_time,
        order=orders[0],
        skip_department_conflict=skip_department_conflict,
    )
    transfer_out_state, transfer_out_time, selected_out = _record_state(
        records=transfer_out_rows,
        order_time=order_time,
        early_out_order=orders[0],
        order=orders[0],
        skip_department_conflict=skip_department_conflict,
    )
    consumed.extend(record_consumed("transfer_in_record", row) for row in selected_in)
    consumed.extend(record_consumed("transfer_out_record", row) for row in selected_out)
    if material_review_active():
        for row in (*selected_in, *selected_out):
            if issue := _transfer_continuity_issue(
                row,
                timing=rule_id == "LX0609-10-02-01",
            ):
                return outcome("data_gap", issue)
    facts = _display_facts(
        rule_id=rule_id,
        order_time=order_time,
        transfer_in_state=transfer_in_state,
        transfer_in_time=transfer_in_time,
        transfer_out_state=transfer_out_state,
        transfer_out_time=transfer_out_time,
    )

    states = (transfer_in_state, transfer_out_state)
    event_token = _transfer_event_dedup_token(orders[0], order_time)
    if "multiple" in states:
        return outcome("data_gap", "association_failed", facts)

    # J05 + B1：对时限规则 10-02-01，若任一已唯一关联侧已独立超过 24 小时，
    # 即使另一侧覆盖不明或缺失，已证实的超时违规不得失效，并按方向分别打标 :late / :missing。
    in_late = (
        transfer_in_state == "matched"
        and transfer_in_time is not None
        and not (0 <= (transfer_in_time - order_time).total_seconds() / 3600 <= 24)
    )
    out_late = (
        transfer_out_state == "matched"
        and transfer_out_time is not None
        and not (-24 <= (transfer_out_time - order_time).total_seconds() / 3600 <= 24)
    )
    if (
        rule_id == "LX0609-10-02-01"
        and (in_late or out_late)
        and not evaluation_horizon_error
        and (evaluation_horizon_date is not None or evaluation_horizon_datetime is not None)
    ):
        late_dedup_keys: list[str] = []
        if in_late:
            late_dedup_keys.append(f"transfer:{event_token}:transfer_in:late")
        if out_late:
            late_dedup_keys.append(f"transfer:{event_token}:transfer_out:late")
        missing_side_pairs = tuple(
            (side, src_key)
            for side, src_key, st in (
                ("transfer_in", "transfer_in_record", transfer_in_state),
                ("transfer_out", "transfer_out_record", transfer_out_state),
            )
            if st in {"missing", *_NON_CURRENT_TRANSFER_STATES}
        )
        if missing_side_pairs:
            window_mature, window_error = _transfer_window_state(
                order_time=order_time,
                evaluation_horizon_date=evaluation_horizon_date,
                evaluation_horizon_datetime=evaluation_horizon_datetime,
                evaluation_horizon_error=evaluation_horizon_error,
            )
            if (
                not window_error
                and window_mature
                and _transfer_missing_sources_coverage_proven(
                    tuple(src_key for _side, src_key in missing_side_pairs),
                    explicit_override=source_coverage_complete,
                )
            ):
                for side, _src_key in missing_side_pairs:
                    late_dedup_keys.append(f"transfer:{event_token}:{side}:missing")
        return outcome(
            "non_compliant",
            "threshold_exceeded",
            _attach_transfer_dedup_facts(facts, rule_id=rule_id, dedup_keys=late_dedup_keys),
        )

    if any(state in {"missing", *_NON_CURRENT_TRANSFER_STATES} for state in states):
        if rule_id == "LX0609-10-02-01":
            window_mature, window_error = _transfer_window_state(
                order_time=order_time,
                evaluation_horizon_date=evaluation_horizon_date,
                evaluation_horizon_datetime=evaluation_horizon_datetime,
                evaluation_horizon_error=evaluation_horizon_error,
            )
            if window_error:
                return outcome("data_gap", window_error, facts)
            if not window_mature:
                return outcome(
                    "not_applicable", "evaluation_window_not_mature", facts
                )
        missing_side_pairs = tuple(
            (side, src_key)
            for side, src_key, st in (
                ("transfer_in", "transfer_in_record", transfer_in_state),
                ("transfer_out", "transfer_out_record", transfer_out_state),
            )
            if st in {"missing", *_NON_CURRENT_TRANSFER_STATES}
        )
        missing_sources = tuple(src_key for _side, src_key in missing_side_pairs)
        if not _transfer_missing_sources_coverage_proven(
            missing_sources,
            explicit_override=source_coverage_complete,
        ):
            return outcome("data_gap", "candidate_scope_incomplete", facts)
        missing_dedup_keys = [
            f"transfer:{event_token}:{side}:missing"
            for side, _src_key in missing_side_pairs
        ]
        return outcome(
            "non_compliant",
            "required_document_missing",
            _attach_transfer_dedup_facts(facts, rule_id=rule_id, dedup_keys=missing_dedup_keys),
        )
    if "time_unknown" in states:
        return outcome(
            "data_gap", "authoritative_time_missing", facts
        )
    if rule_id == "LX0609-10-02-01" and (
        evaluation_horizon_error or (evaluation_horizon_date is None and evaluation_horizon_datetime is None)
    ):
        return outcome("data_gap", evaluation_horizon_error or "authoritative_time_missing", facts)
    if rule_id == "LX0609-10-02-02":
        return outcome("compliant", "requirement_satisfied", facts)

    intervals = (
        (transfer_in_time - order_time).total_seconds() / 3600,
        (transfer_out_time - order_time).total_seconds() / 3600,
    )
    compliant = 0 <= intervals[0] <= 24 and -24 <= intervals[1] <= 24
    if compliant:
        return outcome("compliant", "requirement_within_threshold", facts)
    late_keys: list[str] = []
    if not (0 <= intervals[0] <= 24):
        late_keys.append(f"transfer:{event_token}:transfer_in:late")
    if not (-24 <= intervals[1] <= 24):
        late_keys.append(f"transfer:{event_token}:transfer_out:late")
    return outcome(
        "non_compliant",
        "threshold_exceeded",
        _attach_transfer_dedup_facts(facts, rule_id=rule_id, dedup_keys=late_keys),
    )


def prepare_transfer_llm_association_inputs(
    *,
    rule_id: str,
    nondrug_order_error: str,
    transfer_in_error: str,
    transfer_out_error: str,
    nondrug_order_rows: Sequence[Mapping[str, Any]],
    transfer_in_rows: Sequence[Mapping[str, Any]],
    transfer_out_rows: Sequence[Mapping[str, Any]],
    daily_course_rows: Sequence[Mapping[str, Any]] = (),
    evaluation_horizon_date: date | None = None,
    evaluation_horizon_datetime: datetime | None = None,
    evaluation_horizon_error: str | None = None,
    evaluation_visibility_date: date | None = None,
) -> tuple[
    tuple[tuple[datetime, str, Mapping[str, Any]], ...],
    tuple[Mapping[str, Any], ...],
    tuple[Mapping[str, Any], ...],
] | None:
    """复用确定性筛选与可见性边界，准备兜底 LLM 语义关联的受控候选。"""
    if nondrug_order_error or transfer_in_error or transfer_out_error:
        return None
    orders = select_transfer_order_rows(nondrug_order_rows)
    if not orders:
        return None
    transfer_in_rows = _merge_daily_course_transfer_rows(
        transfer_in_rows, daily_course_rows, kind="transfer_in"
    )
    transfer_out_rows = _merge_daily_course_transfer_rows(
        transfer_out_rows, daily_course_rows, kind="transfer_out"
    )
    if rule_id == "LX0609-10-02-01":
        def visible(row: Mapping[str, Any]) -> bool:
            if evaluation_horizon_error or (evaluation_horizon_date is None and evaluation_horizon_datetime is None):
                return True
            clock = _precise_datetime(_transfer_record_time_value(row))
            if clock is None and not _clean(_transfer_record_time_value(row)):
                clock = _precise_datetime(row.get("transfer_date"))
            if clock is None:
                return True
            if evaluation_visibility_date is not None:
                return clock.date() <= evaluation_visibility_date
            return (
                clock <= evaluation_horizon_datetime
                if evaluation_horizon_datetime is not None
                else clock.date() <= evaluation_horizon_date
            )

        transfer_in_rows = tuple(row for row in transfer_in_rows if visible(row))
        transfer_out_rows = tuple(row for row in transfer_out_rows if visible(row))
    transfer_in_rows, in_issue = usable_documents(transfer_in_rows)
    transfer_out_rows, out_issue = usable_documents(transfer_out_rows)
    if in_issue or out_issue:
        return None
    times = [_unique_order_time(order) for order in orders]
    if any(conflict or value is None for value, conflict in times):
        return None
    ordered_orders = tuple(
        sorted(
            (
                (value, _target_department(order), order)
                for (value, _conflict), order in zip(times, orders)
                if value is not None
            ),
            key=lambda item: item[0],
        )
    )
    return ordered_orders, tuple(transfer_in_rows), tuple(transfer_out_rows)


def evaluate_transfer_documentation_with_plan(
    *,
    rule_id: str,
    plan: TransferAssociationPlan,
    all_transfer_orders: Sequence[Mapping[str, Any]],
    evaluation_horizon_date: date | None = None,
    evaluation_horizon_datetime: datetime | None = None,
    evaluation_horizon_error: str | None = None,
    evaluation_visibility_date: date | None = None,
) -> TransferDocumentationOutcome:
    """基于经 Python 硬边界校验通过的 LLM 转科事件关联计划执行逐次时限/完整度判定。"""
    consumed: list[tuple[str, Mapping[str, Any]]] = [
        ("inpat_nondrug_order", row) for row in all_transfer_orders
    ]
    outcomes: list[TransferDocumentationOutcome] = []
    for event in plan.events:
        event_outcome = evaluate_transfer_documentation(
            rule_id=rule_id,
            nondrug_order_error="",
            transfer_in_error="",
            transfer_out_error="",
            nondrug_order_rows=(event.order.row,),
            transfer_in_rows=(event.transfer_in.row,) if event.transfer_in is not None else (),
            transfer_out_rows=(event.transfer_out.row,) if event.transfer_out is not None else (),
            evaluation_horizon_date=evaluation_horizon_date,
            evaluation_horizon_datetime=evaluation_horizon_datetime,
            evaluation_horizon_error=evaluation_horizon_error,
            evaluation_visibility_date=evaluation_visibility_date,
            skip_department_conflict=True,
        )
        outcomes.append(event_outcome)
        for pair in event_outcome.consumed_rows:
            if pair not in consumed:
                consumed.append(pair)

    if len(outcomes) == 1:
        single = outcomes[0]
        return TransferDocumentationOutcome(
            single.final_state,
            single.reason_code,
            single.display_facts,
            tuple(consumed),
        )

    priority = {"non_compliant": 0, "data_gap": 1, "not_applicable": 2, "compliant": 3}
    selected = min(outcomes, key=lambda item: priority[item.final_state])
    aggregated_dedup_keys: list[str] = []
    for item in outcomes:
        if item.final_state != "non_compliant" or not isinstance(item.display_facts, Mapping):
            continue
        for raw_key in item.display_facts.get("dedup_event_keys") or ():
            if isinstance(raw_key, str) and raw_key and raw_key not in aggregated_dedup_keys:
                aggregated_dedup_keys.append(raw_key)
    multi_facts = {
        **_strip_dedup_linkage_keys(selected.display_facts),
        "transfer_order_count": len(all_transfer_orders),
        "event_checks": [
            {
                "status": item.final_state,
                "reason_code": item.reason_code,
                **_strip_dedup_linkage_keys(item.display_facts),
            }
            for item in outcomes
        ],
    }
    if selected.final_state == "non_compliant" and aggregated_dedup_keys:
        multi_facts = _attach_transfer_dedup_facts(
            multi_facts, rule_id=rule_id, dedup_keys=aggregated_dedup_keys
        )
    return TransferDocumentationOutcome(
        selected.final_state,
        selected.reason_code,
        multi_facts,
        tuple(consumed),
    )
