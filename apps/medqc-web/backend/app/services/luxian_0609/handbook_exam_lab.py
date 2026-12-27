"""2026 手册检查检验事件台账、报告完整性与安全展示合同。

本模块只消费同一次证据会话。CDM 的 COMPLETE 证明查询未截断，不能证明
上游已全部同步；因此单纯未找到报告/医嘱/病程默认只构成资料缺口。院方口径
（2026-10-10）：已执行培养在出院终末质控时仍无报告判不合规；在院运行中
缺报告或报告仍在培养中属时限未到，暂不评价。既有五条规则继续使用原合同。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Callable, Mapping, Sequence

from app.services.material_review import material_review_active, reviewing_material
from .llm_prompt_privacy import redact_luxian_0609_patient_privacy

from .evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot, SourceCompleteness
from .exam_order_linkage import (
    normalize_composite_exam_id,
    resolve_exam_master_order_ids,
    sample_exam_groups,
    scope_coordinates_conflict,
)
from .structured_field_conflict import detect_document_structured_conflicts
from .exam_trigger_absence import (
    has_cancel_before_prescribed_conflict,
    has_valid_cancel_datetime,
    has_valid_order_exec_datetime,
)
from .exam_report_identity import (
    DOCUMENT_STATUS_FIELDS, FINAL_REPORT_STATES, IMAGING_PATTERN,
    clean, conflicting_order_label, imaging_link_conflict, is_formal_audited_report_status,
    is_imaging_supply, normalized_name,
    REPORT_FIELDS, has_pending_body_clause, substantive_report_value,
    report_groups, report_status_blocks_release, report_time_text,
)
from .exam_lab_fact_extraction import (
    _EXPLICIT_NON_TARGET_EXAM_PATTERN,
    _EXPLICIT_NON_TARGET_CULTURE_PATTERN,
)


ORDER_SOURCE = "inpat_nondrug_order.exam_lab_order"
REPORT_RULES = {"LX0609-06-01-03": "exam", "LX0609-06-03-02": "culture"}
FAMILY_SOURCES = {"exam": ("exam_master", "exam_item_report"), "culture": ("labtest_master", "labtest_item_report")}
RULE_SOURCES = {
    rule: (ORDER_SOURCE, *FAMILY_SOURCES[family])
    for rule, family in REPORT_RULES.items()
}
MAX_EVENTS = 128
FINAL_STATES = frozenset({"compliant", "non_compliant", "not_applicable", "data_gap"})
ISSUE_KINDS = frozenset({
    "report_present", "report_missing", "report_content_unavailable", "execution_unconfirmed",
    "association_unresolved", "source_scope_incomplete", "no_performed_event",
    "report_not_yet_due",
})
HORIZON_SOURCE = "evaluation_context.horizon"
_CT_MODALITY = re.compile(r"(?<![A-Za-z])CTA?(?![A-Za-z])|计算机断层", re.I)
_MRI_MODALITY = re.compile(r"(?<![A-Za-z])MR[IA]?(?![A-Za-z])|磁共振|核磁", re.I)
_EXCLUDED = re.compile(r"取消|撤销|作废|未执行|未实施|计划|拟行|待执行|预约|cancelled|canceled|planned", re.I)
_EXACT_EXCLUDED_STATUSES = frozenset(
    {
        "取消",
        "已取消",
        "撤销",
        "已撤销",
        "作废",
        "已作废",
        "撤回",
        "已撤回",
        "删除",
        "已删除",
        "废稿",
        "废除",
        "已废除",
        "未执行",
        "未实施",
        "计划",
        "拟行",
        "待执行",
        "预约",
        "cancelled",
        "canceled",
        "revoked",
        "void",
        "voided",
        "deleted",
        "planned",
    }
)
_EXACT_NOT_EXCLUDED_GUARD_STATUSES = frozenset(
    {
        "未撤销",
        "未取消",
        "未作废",
        "未删除",
        "未撤回",
        "执行",
        "已执行",
        "执行完成",
        "已完成",
        "完成",
        "执行中",
        "已发布",
        "已审核",
        "已报告",
        "not_cancelled",
        "not_canceled",
        "not_revoked",
        "not_void",
        "not_deleted",
        "execute",
        "executed",
        "performed",
        "performing",
        "completed",
        "final",
        "finalized",
        "reported",
        "released",
    }
)
_PERFORMED = frozenset({"已执行", "已完成", "完成", "已报告", "已审核", "已发布", "performed", "completed", "final", "finalized", "reported", "released"})
_PENDING_REPORT_STATES = frozenset(
    {
        "待报告",
        "待回报",
        "待审核",
        "待最终审核",
        "待确认",
        "待最终确认",
        "未完成",
        "未审核",
        "培养中",
        "初步结果",
        "初步报告",
        "pending",
        "preliminary",
        "in_progress",
        "in progress",
    }
)
_NAME_FIELDS = ("order_name", "exam_name", "exam_item_name", "item_name", "lab_item_name", "labtest_subject", "exam_type", "modality", "lab_type", "test_type")
_ALL_STATUS_FIELDS = ("order_status", *DOCUMENT_STATUS_FIELDS)
_REPORT_RESULT_PRIORITY_FIELDS = (
    "exam_impression",
    "exam_conclusion",
    "impression",
    "conclusion",
    "exam_result",
    "result",
    "exam_findings",
    "findings",
    "description",
    "record_content",
)
_COURSE_FIELDS = ("case_characteristic", "diagnose_based_on", "differential_diagnosis", "treatment_plan", "record_content", "content")
MAX_NON_TARGET_REPORTS = 32
_SCOPE_GAP_KINDS = frozenset({
    "exam_master_missing",
    "exam_master_unconfirmed",
    "exam_master_truncated",
    "exam_master_query_error",
    "report_source_unavailable",
    "report_source_truncated",
    "report_source_query_error",
    "order_source_unavailable",
    "order_source_truncated",
    "order_source_query_error",
})
_NON_TARGET_REPORT_STATUSES = frozenset({"formal_report", "pending_or_unavailable"})
_REPORT_MISSING_ATTRIBUTIONS = frozenset({"report_issuance_or_archiving_gap"})


def course_text(row: Mapping[str, Any]) -> str:
    # 结构化栏目与正文显式同名栏目实质冲突时拒绝静默拼接，交由调用方按缺口处理。
    if detect_document_structured_conflicts("first_course_record", row):
        return ""
    return "\n".join(dict.fromkeys(clean(row.get(field)) for field in _COURSE_FIELDS if clean(row.get(field))))


def target_name(family: str, value: str) -> bool:
    """PCT、ACTH、胶片耗材及普通病毒 PCR 不属于本轮目标。"""
    normalized = normalized_name(value)
    return bool(IMAGING_PATTERN.search(normalized) and not is_imaging_supply(normalized)) if family == "exam" else "培养" in normalized


def _names(row: Mapping[str, Any]) -> str:
    names = " ".join(dict.fromkeys(clean(row.get(field)) for field in _NAME_FIELDS if clean(row.get(field))))
    # 仅缺名称时使用明确模态科室；普通放射科/影像科不能推定 CT/MRI。
    department = normalized_name(row.get("performed_dept"))
    if not names and re.fullmatch(r"(?:CT|MRI|MR|磁共振|核磁共振)(?:检查)?室", department, re.I):
        return "MRI" if department.upper().startswith("MR") else department
    return names


def _identity_state(family: str, value: str) -> str:
    """复用既有目标/非目标口径，混合身份与未识别身份均不作确定推断。"""
    normalized = normalized_name(value)
    pattern = _EXPLICIT_NON_TARGET_EXAM_PATTERN if family == "exam" else _EXPLICIT_NON_TARGET_CULTURE_PATTERN
    target = target_name(family, normalized)
    non_target = bool(pattern.search(normalized) or (family == "exam" and is_imaging_supply(normalized)))
    return "target" if target and not non_target else "non_target" if non_target and not target else "unknown"


def _modality_identity(value: Any) -> str | None:
    """只归一化结构化模态整值；类别和未知值不作检查模态推断。"""
    return {"CT": "CT", "MR": "MRI", "MRI": "MRI", "US": "US", "DR": "DR"}.get(normalized_name(value).upper())


def _explicit_exam_modalities(value: str, *, field: str) -> set[str]:
    """提取明确影像模态（CT vs MRI），使用与 IMAGING_PATTERN 同等精确的词界/中文匹配。"""
    normalized = normalized_name(value)
    if not normalized:
        return set()
    if field in {"modality", "exam_type"}:
        exact = _modality_identity(normalized)
        if exact in {"CT", "MRI"}:
            return {exact}
        if exact is not None:
            return set()
    if field == "performed_dept":
        if re.fullmatch(r"(?:MRI|MR|磁共振|核磁共振)(?:检查)?室", normalized, re.I):
            return {"MRI"}
        if re.fullmatch(r"CT(?:检查)?室", normalized, re.I):
            return {"CT"}
    modalities: set[str] = set()
    if _CT_MODALITY.search(normalized):
        modalities.add("CT")
    if _MRI_MODALITY.search(normalized):
        modalities.add("MRI")
    return modalities


def _identity_conflicts(
    family: str, rows: Sequence[tuple[str, Mapping[str, Any]]], *,
    report_refs: frozenset[str] = frozenset(),
    modality_check_refs: frozenset[str] | None = None,
    facts_by_ref: Mapping[str, ExamReportFact] | None = None,
) -> bool:
    """同键目标事件出现明确反证或混合身份时，保留为关联缺口。

    模态代码按结构化整值归一化，类别如“介入/其他”不否定CT/MRI。
    CT 与 MRI 出现在同一检查事件下也视为混合模态冲突（显式 ``^`` 合并的多医嘱除外）。
    培养报告的菌种鉴定/药敏明细名称不是整个检验身份，不能充当反证；
    主项名称仍保留既有身份来源。正文不参与身份核查。
    """
    fields = (
        ("modality", "exam_type", "order_name", "exam_name", "exam_item_name", "item_name")
        if family == "exam" else
        ("lab_type", "test_type", "order_name", "labtest_subject", "lab_item_name", "item_name")
    )
    exam_modalities: set[str] = set()
    for ref, row in rows:
        row_fields = tuple(
            field for field in fields
            if not (family == "culture" and ref in report_refs and field in {"lab_item_name", "item_name"})
        )
        values = tuple((field, clean(row.get(field))) for field in row_fields if clean(row.get(field)))
        if not values and family == "exam":
            dept = clean(row.get("performed_dept"))
            values = (("performed_dept", dept),) if dept else ()
        for field, value in values:
            modality = _modality_identity(value) if family == "exam" and field in {"modality", "exam_type"} else None
            state = (
                "target" if modality in {"CT", "MRI"} else "non_target" if modality is not None
                else _identity_state(family, value)
            )
            if state == "non_target" or (state == "unknown" and target_name(family, value)):
                return True
        if family == "exam":
            fact = facts_by_ref.get(ref) if facts_by_ref is not None else None
            row_modalities = fact.modalities if fact is not None else extract_exam_report_fact(ref, row).modalities
            if len(row_modalities) > 1:
                return True
            if modality_check_refs is None or ref in modality_check_refs:
                exam_modalities.update(row_modalities)
                if len(exam_modalities) > 1:
                    return True
    return False


def _time(value: Any) -> bool:
    if not clean(value):
        return False
    try:
        datetime.fromisoformat(clean(value).replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class ExamReportFact:
    """第二层单一权威检查/检验记录状态与展示摘要提取结构。"""

    ref: str
    excluded: bool
    pending: bool
    released: bool
    has_body: bool
    formal_report: bool
    performed: bool
    modalities: frozenset[str]
    release_blocked: bool = False


def extract_exam_report_fact(
    ref: str, row: Mapping[str, Any], *, imaging: bool = False, culture: bool = False,
) -> ExamReportFact:
    """一次读取单行的作废、待审核、发布、正文、执行与模态；结果摘要仅在展示时提取。"""
    all_statuses = tuple(
        clean(row.get(field)).lower()
        for field in _ALL_STATUS_FIELDS
        if clean(row.get(field))
    )
    doc_statuses = tuple(
        clean(row.get(field)).lower()
        for field in DOCUMENT_STATUS_FIELDS
        if clean(row.get(field))
    )
    if imaging:
        has_cancel_time = has_valid_cancel_datetime(row)
        has_exec_time = has_valid_order_exec_datetime(row)
        has_cancel_order_conflict = has_cancel_before_prescribed_conflict(row)
        has_excluded_status = any(s in _EXACT_EXCLUDED_STATUSES for s in all_statuses)
        has_conflict_non_excluded = (
            has_exec_time
            or has_cancel_order_conflict
            or any(s in _EXACT_NOT_EXCLUDED_GUARD_STATUSES for s in all_statuses)
        )
        excluded = (has_excluded_status or has_cancel_time) and not has_conflict_non_excluded
    else:
        # 培养检验及直调台账路径同样严格区分“未撤销/未作废/未取消/未删除”与真实撤销/作废，
        # 并且对“已执行 + canceled_datetime”等明确状态冲突不静默排除。
        non_guard_statuses = tuple(
            s for s in all_statuses if s not in _EXACT_NOT_EXCLUDED_GUARD_STATUSES
        )
        has_guard_status = any(s in _EXACT_NOT_EXCLUDED_GUARD_STATUSES for s in all_statuses)
        excluded = (
            bool(_EXCLUDED.search(" ".join(non_guard_statuses)))
            or bool(clean(row.get("canceled_datetime")))
        ) and not has_guard_status
    pending = any(s in _PENDING_REPORT_STATES for s in doc_statuses) or has_pending_body_clause(row)
    has_body = any(
        substantive_report_value(value)
        for field in REPORT_FIELDS
        if (value := clean(row.get(field)))
    )
    release_blocked = (imaging or material_review_active()) and report_status_blocks_release(
        row, imaging_report=imaging and material_review_active(),
    )
    released = not release_blocked and not pending and (
        any(_time(row.get(field)) for field in ("report_time", "report_datetime"))
        or any(s in FINAL_REPORT_STATES for s in doc_statuses)
        or any(
            is_formal_audited_report_status(row, key=field)
            for field in DOCUMENT_STATUS_FIELDS
        )
    )
    formal_report = not excluded and released and has_body
    # H08（06-03-02）：培养支持读取 labtest_master.sample_datetime/received_datetime/test_datetime
    # 及培养医嘱 carried_datetime 辅助确认执行（绝不用 report_time 替代采样时间）；
    # H04（06-01-03）：CT/MRI 严禁把 carried_datetime 当实际检查完成时间。
    performed_time_fields = (
        ("exam_time", "exam_datetime", "performed_datetime", "specimen_collection_datetime", "sample_datetime", "received_datetime", "test_datetime", "carried_datetime")
        if culture
        else ("exam_time", "exam_datetime", "performed_datetime", "specimen_collection_datetime")
    )
    performed = not excluded and (
        any(s in _PERFORMED for s in all_statuses)
        or any(_time(row.get(field)) for field in performed_time_fields)
    )
    name_values = tuple(
        (field, clean(row.get(field)))
        for field in ("modality", "exam_type", "order_name", "exam_name", "exam_item_name", "item_name")
        if clean(row.get(field))
    )
    if not name_values:
        dept = clean(row.get("performed_dept"))
        name_values = (("performed_dept", dept),) if dept else ()
    modalities: set[str] = set()
    for field, value in name_values:
        modalities.update(_explicit_exam_modalities(value, field=field))
    return ExamReportFact(
        ref=ref,
        excluded=excluded,
        pending=pending,
        released=released,
        has_body=has_body,
        formal_report=formal_report,
        performed=performed,
        modalities=frozenset(modalities),
        release_blocked=release_blocked,
    )


def _display_exam_name(rows: Sequence[tuple[str, Mapping[str, Any]]], *, fallback: str = "") -> str:
    """提取干净的检查名称用于医生/管理员展示，避免拼接冗余 modality 后缀（如 '胸部CT CT'）。"""
    for field in ("exam_name", "order_name", "exam_item_name", "item_name"):
        for _, row in rows:
            value = clean(row.get(field))
            if value:
                return re.sub(r"[\n\r\x00]+", " ", value).strip()[:200]
    for _, row in rows:
        value = clean(_names(row))
        if value:
            return re.sub(r"[\n\r\x00]+", " ", value).strip()[:200]
    return fallback


def _report_result_summary(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    """提取报告的核心结论/描述短文本，剥离控制字符并限制长度。"""
    parts: list[str] = []
    for _, row in rows:
        for field in _REPORT_RESULT_PRIORITY_FIELDS:
            value = clean(row.get(field))
            if (
                not value
                or not substantive_report_value(value)
            ):
                continue
            sanitized = re.sub(r"[\n\r\x00]+", " ", redact_luxian_0609_patient_privacy(value)).strip()
            if sanitized and sanitized not in parts:
                parts.append(sanitized)
            break
    if not parts:
        return ""
    joined = "；".join(parts)
    if len(joined) > 300:
        return joined[:297].rstrip() + "..."
    return joined


def _event_order_status(event: "HandbookEvent") -> str:
    statuses = list(
        dict.fromkeys(
            clean(row.get("order_status"))
            for _, row in event.orders
            if clean(row.get("order_status"))
        )
    )
    if not statuses:
        return ""
    text = re.sub(r"[\n\r\x00]+", " ", "/".join(statuses)).strip()
    return text[:40]


@dataclass(frozen=True, repr=False)
class SourceRows:
    rows: tuple[tuple[str, Mapping[str, Any]], ...]
    complete: bool
    truncated: bool = False
    unavailable: bool = False
    error: bool = False
    query_complete: bool = False
    _absence_checker: Callable[[], bool] | None = None

    @property
    def absence_proven(self) -> bool:
        return bool(self._absence_checker()) if self._absence_checker is not None else False


@dataclass(frozen=True, repr=False)
class HandbookEvent:
    family: str
    key: str
    name: str
    rows: tuple[tuple[str, Mapping[str, Any]], ...]
    orders: tuple[tuple[str, Mapping[str, Any]], ...]
    reports: tuple[tuple[str, Mapping[str, Any]], ...]
    performed: bool
    formal_report_present: bool
    excluded: bool
    association_resolved: bool
    pending: bool = False
    has_excluded_report: bool = False

    @property
    def refs(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(ref for ref, _ in (*self.rows, *self.orders, *self.reports)))


@dataclass(frozen=True, repr=False)
class HandbookLedger:
    sources: Mapping[str, SourceRows]
    events: Mapping[str, tuple[HandbookEvent, ...]]
    overflow: frozenset[str]

    other_reports: tuple[tuple[Mapping[str, str], tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class HandbookFinding:
    status: str
    issue: str
    refs: tuple[str, ...] = ()
    name: str = ""
    report_result: str = ""
    report_time: str = ""
    order_status: str = ""


@dataclass(frozen=True)
class HandbookEvaluation:
    rule_id: str
    status: str
    reason_code: str
    refs: tuple[str, ...]
    display_facts: Mapping[str, Any] | None
    positive_document_refs: tuple[str, ...] = ()


def _read_source(snapshot: Luxian0609EvidenceSnapshot, materials: Luxian0609EvidenceMaterialStore, key: str) -> SourceRows:
    observation = next((item for item in snapshot.observations if item.source_key == key), None)
    if observation is None:
        return SourceRows((), False, unavailable=True)
    if observation.query_state.value == "error":
        return SourceRows((), False, unavailable=True, error=True)
    if observation.query_state.value not in {"available", "empty"}:
        return SourceRows((), False, unavailable=True)
    if observation.completeness is SourceCompleteness.TRUNCATED:
        return SourceRows((), False, truncated=True)
    if observation.completeness is not SourceCompleteness.COMPLETE:
        return SourceRows((), False)
    try:
        return SourceRows(
            materials.document_rows(key, snapshot=snapshot),
            # 逐次核对报告只使用实际读取状态。旧培养规则与评估截止来源保留原合同。
            (key == HORIZON_SOURCE or not material_review_active()) and materials.permits_absence(key),
            query_complete=True,
            _absence_checker=lambda: materials.permits_absence(key),
        )
    except EvidenceMaterialTruncated:
        return SourceRows((), False, truncated=True)
    except (EvidenceMaterialUnavailable, ValueError):
        return SourceRows((), False, unavailable=True)


def _retain_other_reports(
    destination: list[tuple[Mapping[str, str], tuple[str, ...]]],
    rows: Sequence[tuple[str, Mapping[str, Any]]],
    facts: Mapping[str, ExamReportFact],
) -> None:
    """非目标报告单独存放，不参与 CT/MRI 计数和正文组合。"""
    for group in report_groups(rows):
        if len(destination) >= MAX_NON_TARGET_REPORTS:
            break
        released = any(facts[ref].formal_report for ref, _ in group) and not any(
            facts[ref].pending or facts[ref].release_blocked for ref, _ in group
        )
        item = {
            "exam_name": _display_exam_name(group, fallback="非CT/MRI检查"),
            "report_status": "formal_report" if released else "pending_or_unavailable",
        }
        if summary := _report_result_summary(group):
            item["report_result"] = summary
        if moment := report_time_text(group):
            item["report_time"] = moment
        refs = tuple(
            ref for ref, row in group
            if any(clean(row.get(field)) for field in ("document_id", "exam_id", "order_id", "id"))
        )
        destination.append((item, refs))


def _build_family_events(
    family: str,
    sources: Mapping[str, SourceRows],
    *,
    other_reports: list[tuple[Mapping[str, str], tuple[str, ...]]],
) -> tuple[HandbookEvent, ...]:
    master_key, report_key = FAMILY_SOURCES[family]
    business_key = "exam_id" if family == "exam" else "test_id"
    orders: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for ref, row in sources[ORDER_SOURCE].rows:
        if target_name(family, _names(row)):
            orders.setdefault(clean(row.get("order_id")) or f"missing:{ref}", []).append((ref, row))
    masters: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    reports: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    if family == "culture":
        # 培养主表与明细严格分命名空间管理：test_id（tid:）与 test_no（tno:）绝不因字符串碰巧相等而跨字段合并。
        # 仅当明细缺 test_id、且其非空 test_no 在主表 test_no 映射中存在唯一同字段归属时允许回退；
        # 多个主表共享同一 test_no 时单独落入 ambiguous: 分组保持待核，不任意选边也不污染其他独立报告。
        master_test_no_to_keys: dict[str, set[str]] = {}
        for ref, row in sources[master_key].rows:
            tid = clean(row.get("test_id"))
            tno = clean(row.get("test_no"))
            key = f"tid:{tid}" if tid else f"tno:{tno}" if tno else f"missing:{ref}"
            masters.setdefault(key, []).append((ref, row))
            if tno:
                master_test_no_to_keys.setdefault(tno, set()).add(key)
        for ref, row in sources[report_key].rows:
            tid = clean(row.get("test_id"))
            tno = clean(row.get("test_no"))
            if tid:
                key = f"tid:{tid}"
            elif tno:
                matched_masters = master_test_no_to_keys.get(tno)
                if matched_masters and len(matched_masters) == 1:
                    key = next(iter(matched_masters))
                elif matched_masters and len(matched_masters) > 1:
                    key = f"ambiguous:tno:{tno}"
                else:
                    key = f"tno:{tno}"
            else:
                key = f"missing:{ref}"
            reports.setdefault(key, []).append((ref, row))
    else:
        for destination, source in ((masters, master_key), (reports, report_key)):
            for ref, row in sources[source].rows:
                raw_key = normalize_composite_exam_id(row.get(business_key)) if family == "exam" else clean(row.get(business_key))
                destination.setdefault(raw_key or f"missing:{ref}", []).append((ref, row))
    used_orders: set[str] = set()
    order_event_keys: dict[str, set[str]] = {}
    events: list[HandbookEvent] = []
    imaging = family == "exam" and reviewing_material("LX0609-06-01-03")
    sample_groups = sample_exam_groups(
        [row for group in masters.values() for _, row in group], tuple(orders),
    ) if imaging else {}
    facts_by_ref = {
        ref: extract_exam_report_fact(ref, row, imaging=imaging, culture=(family == "culture"))
        for by_key in (orders, masters, reports)
        for rows in by_key.values()
        for ref, row in rows
    }
    for key in sorted(set(masters) | set(reports)):
        master_rows = tuple(masters.get(key, ()))
        report_rows = tuple(reports.get(key, ()))
        active_masters = tuple((ref, row) for ref, row in master_rows if not facts_by_ref[ref].excluded)
        valid_reports = tuple((ref, row) for ref, row in report_rows if not facts_by_ref[ref].excluded)
        linked_ids: set[str] = set()
        unresolved = False
        if imaging:
            foreign = tuple(
                (ref, row) for ref, row in valid_reports
                if _identity_state("exam", _names(row)) == "non_target"
                or _modality_identity(row.get("modality")) in {"US", "DR"}
            )
            if foreign:
                _retain_other_reports(other_reports, foreign, facts_by_ref)
                foreign_refs = {ref for ref, _ in foreign}
                valid_reports = tuple(item for item in valid_reports if item[0] not in foreign_refs)
                if not valid_reports and not any(target_name("exam", _names(row)) for _, row in active_masters):
                    continue
                unresolved = True
        linkage_rows = (
            (*active_masters, *valid_reports) if family == "exam" else active_masters
        )
        for _, row in linkage_rows:
            if family == "exam":
                ids = resolve_exam_master_order_ids(row, known_order_ids=tuple(orders))
                safe_ids: list[str] = []
                for oid in ids:
                    if any(scope_coordinates_conflict(row, order_row) for _, order_row in orders[oid]):
                        unresolved = True
                    else:
                        safe_ids.append(oid)
                ids = tuple(safe_ids)
            else:
                order_id = clean(row.get("order_id"))
                ids = (order_id,) if order_id and order_id in orders else ()
            linked_ids.update(ids)
            if family != "exam" and clean(row.get("order_id")) and not ids:
                unresolved = True
        # 登记副本中由同一主记录明确列举的分项共享一次检查，不按医嘱条数复制报告。
        sample_group = ()
        if sample_groups and len(master_rows) == len(active_masters) == 1 and not linked_ids:
            anchor = clean(active_masters[0][1].get("order_id"))
            members = sample_groups.get((key, anchor), ())
            if members and all(
                not clean(r.get("order_id")) or clean(r.get("order_id")) == anchor for _, r in valid_reports
            ) and all(
                len(orders[oid]) == 1 and not facts_by_ref[orders[oid][0][0]].excluded for oid in members
            ):
                sample_group = members
                linked_ids.update(sample_group)
        # U1（06-01-03）：支持多张同次住院医嘱合并对应一份正式报告（解除 material_review_active 下
        # 对 len(linked_ids) > 1 的硬锁）；仍保留跨模态（CT vs MRI）与跨就诊范围冲突保护。
        if imaging and linked_ids:
            anchors = active_masters or valid_reports
            for oid in tuple(linked_ids):
                if any(
                    conflicting_order_label(clean(order.get("order_name")), clean(record.get("exam_name")))
                    or len(facts_by_ref[oref].modalities | facts_by_ref[rref].modalities) > 1
                    for oref, order in orders[oid] for rref, record in anchors
                ):
                    linked_ids.remove(oid)
                    unresolved = True
        linked = tuple(item for order_id in sorted(linked_ids) for item in orders[order_id])
        has_active_records = bool(active_masters or valid_reports)
        effective_rows = (
            (*active_masters, *valid_reports, *linked)
            if has_active_records
            else (*master_rows, *report_rows, *linked)
        )
        names = tuple(_names(row) for _, row in effective_rows)
        release_blocked = any(
            facts_by_ref[ref].pending or facts_by_ref[ref].release_blocked
            for ref, _ in (*active_masters, *valid_reports)
        )
        formal_report_present = not release_blocked and any(
            facts_by_ref[ref].formal_report for ref, _ in valid_reports
        )
        if not any(target_name(family, name) for name in names):
            if family == "exam":
                _retain_other_reports(other_reports, valid_reports, facts_by_ref)
            continue
        # 先过滤作废/撤销行，再仅对有效记录校验身份与模态冲突，避免作废行污染有效报告。
        # 保留全部有效事件引用，由共用台账消费者在语义调用前交付关联缺口。
        if has_active_records:
            unresolved = unresolved or _identity_conflicts(
                family,
                effective_rows,
                report_refs=frozenset(ref for ref, _ in valid_reports),
                modality_check_refs=(
                    frozenset(ref for ref, _ in (*active_masters, *valid_reports))
                    if family == "exam" and "^" in key
                    else None
                ),
                facts_by_ref=facts_by_ref,
            )
        used_orders.update(linked_ids)
        for oid in linked_ids:
            order_event_keys.setdefault(oid, set()).add(key)
        # 同组培养记录若出现多个互异的非空 test_id 或 test_no，属明确业务键矛盾，不得自动关联；
        # 仅凭 test_no 回退却无匹配主表的孤立明细同样保留关联未解。
        if family == "culture" and has_active_records:
            active_culture_rows = (*active_masters, *valid_reports)
            culture_tids = {clean(row.get("test_id")) for _, row in active_culture_rows if clean(row.get("test_id"))}
            culture_tnos = {clean(row.get("test_no")) for _, row in active_culture_rows if clean(row.get("test_no"))}
            if len(culture_tids) > 1 or len(culture_tnos) > 1:
                unresolved = True
            if key.startswith("tno:") and not active_masters:
                unresolved = True
        # 一个业务键可以有多条明细和重复导入；不同检查仍由业务键分开。
        # 培养仍禁止静默合并多个互异 order_id；CT/MRI 按 U1 允许多医嘱合并一份正式报告覆盖相应项目和部位。
        raw_order_ids = {clean(row.get("order_id")) for _, row in active_masters if clean(row.get("order_id"))}
        if family != "exam" and len(raw_order_ids) > 1 and "^" not in key:
            unresolved = True
        if any(len({_names(row) for _, row in orders[oid]}) > 1 for oid in linked_ids):
            unresolved = True
        if imaging and imaging_link_conflict(active_masters, valid_reports):
            unresolved = True
        performed = (
            any(facts_by_ref[ref].performed for ref, _ in (active_masters if imaging else (*active_masters, *linked)))
            or formal_report_present
        )
        excluded = (
            (bool(linked) and all(facts_by_ref[ref].excluded for ref, _ in linked))
            or (not has_active_records and not linked)
        ) and not performed
        if imaging and len(groups := report_groups(valid_reports)) > 1:
            # 一个检查号对应多份独立报告。保留各自的归属和结果，不能拼接为一份后判齐全。
            for index, group in enumerate(groups):
                formal = any(facts_by_ref[ref].formal_report for ref, _ in group)
                events.append(HandbookEvent(
                    family, f"{key}:report:{index}", _display_exam_name(group),
                    active_masters, linked, group, performed, formal, excluded, False,
                ))
            continue
        event_key = key[4:] if family == "culture" and key.startswith("tid:") else key
        events.append(HandbookEvent(
            family, event_key, next((name for name in names if target_name(family, name)), "")[:200],
            active_masters, linked, valid_reports, performed, formal_report_present, excluded,
            not key.startswith(("missing:", "ambiguous:")) and not unresolved,
            pending=any(facts_by_ref[ref].pending for ref, _ in (*active_masters, *valid_reports)),
            has_excluded_report=bool(report_rows) and not valid_reports,
        ))
    if family == "exam":
        ambiguous_order_ids = {oid for oid, keys in order_event_keys.items() if len(keys) > 1}
        if ambiguous_order_ids:
            events = [
                replace(ev, association_resolved=False)
                if any(clean(row.get("order_id")) in ambiguous_order_ids for _, row in ev.orders) else ev
                for ev in events
            ]
    # 仅冻结循环前已由目标主表/报告生成的事件，不凭模态/名称猜配或跳过无可信关联键的医嘱。
    target_record_events = tuple(events)
    has_unlinked_exam_record = family == "exam" and any(
        not ev.orders and not ev.excluded for ev in target_record_events
    )
    for order_id in sorted(set(orders) - used_orders):
        rows = tuple(orders[order_id])
        # 医嘱系统的执行状态不能独自证明设备已经完成扫描。
        performed = not imaging and any(facts_by_ref[ref].performed for ref, _ in rows)
        excluded = all(facts_by_ref[ref].excluded for ref, _ in rows) and not performed
        ambiguous_against_unlinked_record = family == "exam" and performed and has_unlinked_exam_record
        events.append(HandbookEvent(
            family, f"order:{order_id}", _names(rows[0][1])[:200], (), rows, (),
            performed, False, excluded,
            not order_id.startswith("missing:")
            and not ambiguous_against_unlinked_record
            and len({_names(row) for _, row in rows}) == 1
            and not _identity_conflicts(family, rows, facts_by_ref=facts_by_ref),
        ))
    return tuple(events)


def build_handbook_ledger(*, rule_ids: Sequence[str], snapshot: Luxian0609EvidenceSnapshot, materials: Luxian0609EvidenceMaterialStore) -> HandbookLedger:
    keys = tuple(dict.fromkeys(key for rule in rule_ids for key in RULE_SOURCES[rule]))
    sources = {key: _read_source(snapshot, materials, key) for key in keys}
    other_reports: list[tuple[Mapping[str, str], tuple[str, ...]]] = []
    events = {
        family: _build_family_events(family, sources, other_reports=other_reports)
        for family in dict.fromkeys(REPORT_RULES[rule] for rule in rule_ids)
    }
    overflow = frozenset(family for family, items in events.items() if len(items) > MAX_EVENTS)
    ledger = HandbookLedger(
        sources, {family: items[:MAX_EVENTS] for family, items in events.items()}, overflow, tuple(other_reports)
    )
    if "exam" in ledger.events and "exam" not in ledger.overflow:
        from .exam_unique_event_matching import match_unlinked_exam_events

        ledger = match_unlinked_exam_events(ledger)
    return ledger


def evaluation_horizon(
    snapshot: Luxian0609EvidenceSnapshot, materials: Luxian0609EvidenceMaterialStore,
) -> tuple[str, datetime | None]:
    """返回（"discharge"|"running"|""，评价截止时刻）；仅有日期时按当日零点。"""
    rows = _read_source(snapshot, materials, HORIZON_SOURCE)
    if not rows.complete or len(rows.rows) != 1:
        return "", None
    row = rows.rows[0][1]
    moment = None
    for value in (row.get("horizon_datetime"), row.get("horizon_date")):
        if clean(value):
            try:
                moment = datetime.fromisoformat(clean(value).replace("Z", "+00:00"))
                break
            except ValueError:
                return "", None
    if moment is None:
        return "", None
    basis = {"discharge_date": "discharge", "evaluation_as_of": "running"}.get(clean(row.get("basis")), "")
    return (basis, moment) if basis else ("", None)


def finish_evaluation(
    rule_id: str,
    findings: Sequence[HandbookFinding],
    *,
    complete: bool,
    incomplete_reason: str = "source_truncated",
    scope_gap_kind: str = "",
    non_target_reports: Sequence[Mapping[str, str]] = (),
    extra_refs: Sequence[str] = (),
    time_conflict: bool = False,
) -> HandbookEvaluation:
    findings = tuple(findings)
    # 范围问题只保存在 review_scope_complete / scope_gap_kind，不能虚增一次临床事件。
    status = (
        "non_compliant" if any(item.status == "non_compliant" for item in findings)
        else "data_gap" if not complete or any(item.status == "data_gap" for item in findings)
        else "compliant" if any(item.status == "compliant" for item in findings)
        else "not_applicable"
    )
    issue = next((item.issue for item in findings if item.status == status), "no_performed_event")
    if rule_id == "LX0609-06-01-03" and status == "data_gap":
        if not complete:
            if incomplete_reason == "source_truncated":
                gap_reason = "source_truncated"
            elif any(item.issue == "association_unresolved" for item in findings):
                gap_reason = "association_failed"
            elif any(item.issue == "report_missing" for item in findings):
                gap_reason = "target_report_missing"
            else:
                gap_reason = incomplete_reason or "source_readiness_unproven"
        else:
            gap_reason = (
                "association_failed" if issue == "association_unresolved"
                else "target_report_missing" if issue in {"report_missing", "report_content_unavailable"}
                else "required_field_missing"
            )
    else:
        gap_reason = (
            (incomplete_reason or "source_readiness_unproven") if not complete
            else "association_failed" if issue == "association_unresolved"
            else "authoritative_time_conflict" if time_conflict and issue == "source_scope_incomplete"
            else "target_report_missing" if issue in {"report_missing", "report_content_unavailable"}
            else "source_readiness_unproven" if issue in {"course_without_order", "executed_order_without_course"}
            else "required_field_missing"
        )
    reason = {
        "compliant": "requirement_satisfied", "non_compliant": "requirement_violated",
        "not_applicable": (
            "evaluation_window_not_mature"
            if any(item.issue == "report_not_yet_due" for item in findings)
            else "performed_event_absent"
        ), "data_gap": gap_reason,
    }[status]
    family = REPORT_RULES[rule_id]
    event_results = []
    for index, item in enumerate(findings, 1):
        event_dict: dict[str, Any] = {
            "event_position": index,
            "event_status": item.status,
            "issue_kind": item.issue,
        }
        if item.name:
            event_dict["event_name"] = item.name
        if rule_id == "LX0609-06-01-03":
            if item.report_result:
                event_dict["report_result"] = item.report_result
            if item.report_time:
                event_dict["report_time"] = item.report_time
            if item.order_status:
                event_dict["order_status"] = item.order_status
        event_results.append(event_dict)
    display: dict[str, Any] = {
        "verification_kind": "handbook_exam_lab_review",
        "subject": "ct_mri" if family == "exam" else "microbiology_culture",
        "requirement": "report_completeness",
        "checked_sources": ["exam_lab_order", FAMILY_SOURCES[family][0], "exam_lab_report"],
        "event_count": len(findings),
        "event_results": event_results,
        "review_scope_complete": complete,
    }
    if rule_id == "LX0609-06-01-03":
        if scope_gap_kind and not complete:
            display["scope_gap_kind"] = scope_gap_kind
        if non_target_reports:
            display["non_target_reports"] = [dict(item) for item in non_target_reports[:MAX_NON_TARGET_REPORTS]]
    if status == "non_compliant" and any(
        item.status == "non_compliant" and item.issue == "report_missing" for item in findings
    ):
        # 用户确认口径 B3：明确标注报告出具/归档完整性缺件属性，绝不直接认定临床医生未分析。
        display["report_missing_attribution"] = "report_issuance_or_archiving_gap"
    ref_sources = [ref for item in findings for ref in item.refs]
    if rule_id == "LX0609-06-01-03" and status != "not_applicable":
        ref_sources.extend(extra_refs)
    refs = tuple(dict.fromkeys(ref_sources))[:128]
    return HandbookEvaluation(rule_id, status, reason, refs, display)


def _parse_iso_naive(value: Any) -> datetime | None:
    text = clean(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
    return parsed


def _event_performed_moment(event: HandbookEvent) -> datetime | None:
    moments = [
        parsed
        for _, row in event.rows
        for field in ("exam_time", "exam_datetime", "performed_datetime")
        if (parsed := _parse_iso_naive(row.get(field))) is not None
    ]
    return max(moments) if moments else None


_CT_MRI_REPORT_TURNAROUND_HOURS = 48
_CULTURE_REPORT_TURNAROUND_HOURS = 48


def _normalize_naive_moment(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    if moment.tzinfo is not None:
        return moment.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
    return moment


def _culture_performed_moment(event: HandbookEvent) -> datetime | None:
    """提取微生物培养实际采样/检验执行时刻；无可靠采样/检验时间时返回 None（绝不猜测到期）。"""
    for field_group in (
        ("sample_datetime", "specimen_collection_datetime"),
        ("received_datetime", "test_datetime", "performed_datetime"),
    ):
        moments = [
            parsed
            for _, row in event.rows
            for field in field_group
            if (parsed := _parse_iso_naive(row.get(field))) is not None
        ]
        if moments:
            return max(moments)
    return None


def _evaluate_ct_mri_report_completeness(
    rule_id: str,
    ledger: HandbookLedger,
    *,
    horizon_basis: str = "",
    snapshot_created_at: datetime | None = None,
) -> HandbookEvaluation:
    """LX0609-06-01-03 证据优先口径与确认口径 B3：有材料即直接读取并逐项展示；

    仅当 1) 检查确已执行（含 exam_master）且事件唯一；2) 规定评价时限已到（出院终末或已超 48h 报告时限）；
    3) 报告来源完整证明已具备且无孤立错键报告；4) 应有正式报告确实缺失 四项均满足时判报告完整性缺陷（S02）。
    在院未到期判 evaluation_window_not_mature；来源或关联未证保持 S04 保护。
    """
    exam_events = ledger.events["exam"]
    master_src = ledger.sources["exam_master"]
    report_src = ledger.sources["exam_item_report"]
    order_src = ledger.sources[ORDER_SOURCE]
    orphan_formal_report = any(
        not ev.rows and ev.reports and ev.formal_report_present and not ev.excluded
        for ev in exam_events
    )
    report_scope_ready_for_absence = (
        report_src.absence_proven
        and master_src.query_complete
        and report_src.query_complete
        and "exam" not in ledger.overflow
        and not report_src.truncated
        and not master_src.truncated
        and not orphan_formal_report
    )
    eval_clock = (
        snapshot_created_at.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        if snapshot_created_at is not None and snapshot_created_at.tzinfo is not None
        else snapshot_created_at
    )

    pacs_complete_and_matched = (
        master_src.query_complete
        and report_src.query_complete
        and "exam" not in ledger.overflow
        and bool(exam_events)
        and all(
            ev.excluded or (
                bool(ev.rows) and bool(ev.reports) and ev.formal_report_present and ev.association_resolved
            )
            for ev in exam_events
        )
    )
    # U1 / CHG-A01：解除缺 exam_master 时直接忽略已有正式有效 exam_item_report 的硬阻断；
    # 仍严守“不得仅凭医嘱认定已实施”保护（存在无正式报告的有效未撤销医嘱时 formal_reports_sufficient 为 False）。
    formal_reports_sufficient = (
        report_src.query_complete
        and "exam" not in ledger.overflow
        and bool(exam_events)
        and any(ev.reports and ev.formal_report_present and not ev.excluded for ev in exam_events)
        and all(
            ev.excluded or (
                bool(ev.reports) and ev.formal_report_present and ev.association_resolved
            )
            for ev in exam_events
        )
    )

    findings: list[HandbookFinding] = []
    for event in exam_events:
        report_result = ""
        report_time = ""
        order_status = _event_order_status(event)
        performed_at = _event_performed_moment(event) if bool(event.rows) else None
        event_mature = horizon_basis == "discharge" or (
            horizon_basis == ""
            and eval_clock is not None
            and performed_at is not None
            and eval_clock - performed_at >= timedelta(hours=_CT_MRI_REPORT_TURNAROUND_HOURS)
        )
        event_not_yet_due = horizon_basis == "running"
        if event.excluded:
            status, issue = "not_applicable", "no_performed_event"
        elif not event.association_resolved:
            status, issue = "data_gap", "association_unresolved"
            if event.reports:
                report_result = _report_result_summary(event.reports)
                report_time = report_time_text(event.reports)
        elif not event.performed:
            status, issue = "data_gap", "execution_unconfirmed"
        elif event.reports and event.formal_report_present:
            status, issue = "compliant", "report_present"
            report_result = _report_result_summary(event.reports)
            report_time = report_time_text(event.reports)
        elif event.reports:
            status, issue = (
                ("not_applicable", "report_not_yet_due")
                if bool(event.rows) and event.pending and horizon_basis == "running"
                else ("data_gap", "report_content_unavailable")
            )
            report_time = report_time_text(event.reports)
        elif bool(event.rows) and report_scope_ready_for_absence and event_mature and not event.has_excluded_report:
            status, issue = "non_compliant", "report_missing"
        elif bool(event.rows) and event_not_yet_due and not event.has_excluded_report and (horizon_basis == "running" or report_scope_ready_for_absence):
            status, issue = "not_applicable", "report_not_yet_due"
        else:
            status, issue = "data_gap", "report_missing"
        findings.append(
            HandbookFinding(
                status,
                issue,
                event.refs,
                _display_exam_name((*event.reports, *event.rows, *event.orders), fallback=event.name),
                report_result=report_result,
                report_time=report_time,
                order_status=order_status,
            )
        )

    non_target_reports = tuple(item for item, _ in ledger.other_reports)
    non_target_refs = tuple(ref for _, refs in ledger.other_reports for ref in refs)
    query_error_kind = (
        "report_source_query_error" if report_src.error
        else "exam_master_query_error" if master_src.error
        else "order_source_query_error" if (order_src.error and not pacs_complete_and_matched)
        else ""
    )
    if query_error_kind:
        evaluation = finish_evaluation(
            rule_id,
            findings,
            complete=False,
            incomplete_reason="source_readiness_unproven",
            scope_gap_kind=query_error_kind,
            non_target_reports=non_target_reports,
            extra_refs=non_target_refs,
        )
        return HandbookEvaluation(
            rule_id,
            "technical_error",
            "source_query_error",
            evaluation.refs,
            evaluation.display_facts,
        )

    orphan_formal_report = any(
        not ev.rows and ev.reports and ev.formal_report_present and not ev.excluded
        for ev in exam_events
    )
    if "exam" in ledger.overflow or report_src.truncated:
        complete, incomplete_reason, scope_gap_kind = False, "source_truncated", "report_source_truncated"
    elif master_src.truncated:
        complete, incomplete_reason, scope_gap_kind = False, "source_truncated", "exam_master_truncated"
    elif report_src.unavailable:
        complete, incomplete_reason, scope_gap_kind = False, "source_unavailable", "report_source_unavailable"
    elif formal_reports_sufficient and order_src.query_complete and bool(order_src.rows):
        # 已有正式有效 exam_item_report 完整覆盖所有实际实施检查且存在可核对医嘱清单，不因 exam_master 缺失/为空阻断 06-01-03。
        complete, incomplete_reason, scope_gap_kind = True, "", ""
    elif master_src.unavailable:
        if order_src.truncated:
            complete, incomplete_reason, scope_gap_kind = False, "source_truncated", "order_source_truncated"
        elif (
            order_src.query_complete
            and report_src.query_complete
            and any(ev.reports and ev.formal_report_present and not ev.excluded for ev in exam_events)
            and any(ev.orders and not ev.reports and not ev.excluded for ev in exam_events)
        ):
            # 现场模式 A：已有正式 CT/MRI 报告及有效 CT/MRI 医嘱但缺 exam_master 与 report.order_id 外键，
            # 严禁按数量配对或猜配，明确标注 association_failed 保留待核。
            complete, incomplete_reason, scope_gap_kind = False, "association_failed", "exam_master_missing"
        else:
            complete, incomplete_reason, scope_gap_kind = False, "source_unavailable", "exam_master_missing"
    elif orphan_formal_report:
        complete, incomplete_reason, scope_gap_kind = False, "source_readiness_unproven", "exam_master_unconfirmed"
    elif not pacs_complete_and_matched and (order_src.truncated or order_src.unavailable):
        if order_src.truncated:
            complete, incomplete_reason, scope_gap_kind = False, "source_truncated", "order_source_truncated"
        else:
            complete, incomplete_reason, scope_gap_kind = False, "source_unavailable", "order_source_unavailable"
    else:
        complete = master_src.query_complete and report_src.query_complete and (order_src.query_complete or pacs_complete_and_matched)
        incomplete_reason = "" if complete else "source_readiness_unproven"
        scope_gap_kind = "" if complete else "exam_master_unconfirmed"

    return finish_evaluation(
        rule_id,
        findings,
        complete=complete,
        incomplete_reason=incomplete_reason,
        scope_gap_kind=scope_gap_kind,
        non_target_reports=non_target_reports,
        extra_refs=non_target_refs,
    )


def evaluate_report_completeness(
    rule_id: str,
    ledger: HandbookLedger,
    *,
    horizon_basis: str = "",
    horizon_moment: datetime | None = None,
    culture_absence_verified: bool = False,
    snapshot_created_at: datetime | None = None,
) -> HandbookEvaluation:
    """horizon_basis：discharge=出院终末，running=在院运行中（口径 B3 对 CT/MRI 与培养统一生效）。"""
    if rule_id == "LX0609-06-01-03":
        return _evaluate_ct_mri_report_completeness(
            rule_id, ledger, horizon_basis=horizon_basis, snapshot_created_at=snapshot_created_at,
        )
    culture = REPORT_RULES[rule_id] == "culture"
    culture_events = ledger.events[REPORT_RULES[rule_id]]
    master_src = ledger.sources["labtest_master"]
    report_src = ledger.sources["labtest_item_report"]
    # R2 保护 1：存在任何未关联主表的目标培养报告（含缺 test_id 的孤立明细，不论正式或待出），
    # 严禁将无匹配报告的培养主表判为报告缺失（避免“关联未解+报告缺失”自相矛盾与误扣）。
    has_unlinked_culture_report = culture and any(
        not ev.rows and ev.reports and not ev.excluded for ev in culture_events
    )
    horizon_clock = _normalize_naive_moment(horizon_moment)
    can_confirm_missing_report = (
        culture
        and horizon_basis == "discharge"
        and horizon_clock is not None
        and report_src.absence_proven
        and master_src.query_complete
        and report_src.query_complete
        and "culture" not in ledger.overflow
        and not report_src.truncated
        and not master_src.truncated
        and not has_unlinked_culture_report
    )
    findings: list[HandbookFinding] = []
    has_time_conflict = False
    for event in culture_events:
        if event.excluded:
            status, issue = "not_applicable", "no_performed_event"
        elif not event.association_resolved:
            status, issue = "data_gap", "association_unresolved"
        elif not event.performed:
            status, issue = "data_gap", "execution_unconfirmed"
        elif event.reports and event.formal_report_present:
            status, issue = "compliant", "report_present"
        elif event.reports:
            status, issue = (
                ("not_applicable", "report_not_yet_due")
                if culture and event.pending and horizon_basis == "running"
                else ("data_gap", "report_content_unavailable")
            )
        elif has_unlinked_culture_report:
            status, issue = "data_gap", "association_unresolved"
        elif culture and horizon_basis == "discharge":
            # R2 保护 2（口径 B3）：不得仅凭“已出院”直接推定培养报告已到期。
            # 必须核实实际采样/检验时刻与出院评价截止时刻：
            # 1) 缺可靠采样时刻或出院截止时刻 -> data_gap（不可归责）；
            # 2) 采样时刻晚于出院时刻 -> 时间冲突 data_gap / authoritative_time_conflict；
            # 3) 采样距出院不足 48 小时 -> 未到期 not_applicable / report_not_yet_due（投 S06）；
            # 4) 采样距出院 >= 48 小时且来源完整证明已具备 -> 确证报告完整性缺陷 non_compliant。
            performed_at = _culture_performed_moment(event) if bool(event.rows) else None
            if performed_at is None or horizon_clock is None:
                status, issue = "data_gap", "report_missing"
            elif horizon_clock < performed_at:
                status, issue = "data_gap", "source_scope_incomplete"
                has_time_conflict = True
            elif horizon_clock - performed_at < timedelta(hours=_CULTURE_REPORT_TURNAROUND_HOURS):
                status, issue = "not_applicable", "report_not_yet_due"
            elif bool(event.rows) and can_confirm_missing_report:
                status, issue = "non_compliant", "report_missing"
            else:
                status, issue = "data_gap", "report_missing"
        elif culture and horizon_basis == "running":
            performed_at = _culture_performed_moment(event) if bool(event.rows) else None
            # running 模式下 evaluation_as_of 往往仅精确到日期（00:00:00），同日采样属于在院未到期，
            # 仅当采样日期严格晚于评价日期时才判定时间冲突。
            if (
                horizon_clock is not None
                and performed_at is not None
                and performed_at.date() > horizon_clock.date()
            ):
                status, issue = "data_gap", "source_scope_incomplete"
                has_time_conflict = True
            else:
                status, issue = "not_applicable", "report_not_yet_due"
        else:
            # 无评价截止依据时不能区分同步缺口与临床漏报告。
            status, issue = "data_gap", "report_missing"
        findings.append(HandbookFinding(status, issue, event.refs, event.name))
    # 主表和明细逐次配齐即可核对已见培养，空结果不构成临床缺陷。
    sources = tuple(ledger.sources[key] for key in RULE_SOURCES[rule_id])
    if "culture" in ledger.overflow or any(src.truncated for src in sources):
        missing = "source_truncated"
    elif any(src.unavailable for src in sources):
        missing = "source_unavailable"
    elif material_review_active():
        if not any(src.rows for src in sources):
            missing = "" if (culture and not findings and culture_absence_verified) else "source_empty"
        elif not all(src.query_complete for src in sources):
            missing = "source_unavailable"
        elif has_unlinked_culture_report:
            missing = "association_failed"
        else:
            missing = ""
    else:
        missing = (
            "association_failed"
            if has_unlinked_culture_report
            else ("" if all(src.complete for src in sources) else "source_readiness_unproven")
        )
    evaluation = finish_evaluation(
        rule_id,
        findings,
        complete=not missing,
        incomplete_reason=missing,
        time_conflict=has_time_conflict,
    )
    if material_review_active() and any(src.error for src in sources):
        return replace(evaluation, status="technical_error", reason_code="source_query_error")
    return evaluation


def _safe_single_line_text(value: Any, *, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    if not value.strip() or len(value) > max_len or any(char in value for char in "\n\r\x00"):
        return None
    return value


def safe_handbook_display_facts(rule_id: str, raw: Any) -> dict[str, Any] | None:
    if rule_id not in REPORT_RULES or not isinstance(raw, Mapping):
        return None
    family = REPORT_RULES[rule_id]
    required_keys = {"verification_kind", "subject", "requirement", "checked_sources", "event_count", "event_results", "review_scope_complete"}
    optional_top_keys = (
        {"scope_gap_kind", "non_target_reports", "report_missing_attribution"}
        if rule_id == "LX0609-06-01-03"
        else {"report_missing_attribution"}
    )
    raw_keys = set(raw)
    if not required_keys.issubset(raw_keys) or raw_keys - required_keys - optional_top_keys:
        return None
    if raw.get("verification_kind") != "handbook_exam_lab_review":
        return None
    if raw.get("subject") != ("ct_mri" if family == "exam" else "microbiology_culture"):
        return None
    if raw.get("requirement") != "report_completeness":
        return None
    expected_sources = ["exam_lab_order", FAMILY_SOURCES[family][0], "exam_lab_report"]
    count = raw.get("event_count")
    items = raw.get("event_results")
    if raw.get("checked_sources") != expected_sources or type(raw.get("review_scope_complete")) is not bool:
        return None
    if type(count) is not int or not 0 <= count <= MAX_EVENTS or not isinstance(items, list) or len(items) != count:
        return None
    allowed_item_keys = (
        {"event_position", "event_status", "issue_kind", "event_name", "report_result", "report_time", "order_status"}
        if rule_id == "LX0609-06-01-03"
        else {"event_position", "event_status", "issue_kind", "event_name"}
    )
    required_item_keys = {"event_position", "event_status", "issue_kind"}
    safe_items = []
    for position, item in enumerate(items, 1):
        if not isinstance(item, Mapping):
            return None
        item_keys = set(item)
        if not required_item_keys.issubset(item_keys) or item_keys - allowed_item_keys:
            return None
        if type(item.get("event_position")) is not int or item["event_position"] != position or item.get("event_status") not in FINAL_STATES or item.get("issue_kind") not in ISSUE_KINDS:
            return None
        if "event_name" in item and _safe_single_line_text(item["event_name"], max_len=200) is None:
            return None
        if "report_result" in item and _safe_single_line_text(item["report_result"], max_len=300) is None:
            return None
        if "report_time" in item and _safe_single_line_text(item["report_time"], max_len=40) is None:
            return None
        if "order_status" in item and _safe_single_line_text(item["order_status"], max_len=40) is None:
            return None
        safe_items.append(dict(item))
    result: dict[str, Any] = {
        "verification_kind": raw["verification_kind"],
        "subject": raw["subject"],
        "requirement": raw["requirement"],
        "checked_sources": list(expected_sources),
        "event_count": count,
        "event_results": safe_items,
        "review_scope_complete": raw["review_scope_complete"],
    }
    if "scope_gap_kind" in raw:
        scope_gap = raw.get("scope_gap_kind")
        if scope_gap not in _SCOPE_GAP_KINDS:
            return None
        result["scope_gap_kind"] = scope_gap
    if "non_target_reports" in raw:
        raw_non_targets = raw.get("non_target_reports")
        if not isinstance(raw_non_targets, list) or len(raw_non_targets) > MAX_NON_TARGET_REPORTS:
            return None
        safe_non_targets = []
        for nt in raw_non_targets:
            if not isinstance(nt, Mapping):
                return None
            nt_keys = set(nt)
            if not {"exam_name", "report_status"}.issubset(nt_keys) or nt_keys - {"exam_name", "report_status", "report_result", "report_time"}:
                return None
            if _safe_single_line_text(nt.get("exam_name"), max_len=200) is None:
                return None
            if nt.get("report_status") not in _NON_TARGET_REPORT_STATUSES:
                return None
            if "report_result" in nt and _safe_single_line_text(nt.get("report_result"), max_len=300) is None:
                return None
            if "report_time" in nt and _safe_single_line_text(nt.get("report_time"), max_len=40) is None:
                return None
            safe_non_targets.append(dict(nt))
        result["non_target_reports"] = safe_non_targets
    if "report_missing_attribution" in raw:
        attribution = raw.get("report_missing_attribution")
        if attribution not in _REPORT_MISSING_ATTRIBUTIONS:
            return None
        result["report_missing_attribution"] = attribution
    return result
