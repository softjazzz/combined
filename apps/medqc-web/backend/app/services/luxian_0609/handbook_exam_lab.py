"""2026 手册检查检验事件台账、报告完整性与安全展示合同。

本模块只消费同一次证据会话。CDM 的 COMPLETE 证明查询未截断，不能证明
上游已全部同步；因此单纯未找到报告/医嘱/病程默认只构成资料缺口。院方口径
（2026-10-10）：已执行培养在出院终末质控时仍无报告判不合规；在院运行中
缺报告或报告仍在培养中属时限未到，暂不评价。既有五条规则继续使用原合同。
"""

from __future__ import annotations

from app.services.material_review_poc import reviewing_material

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any, Mapping, Sequence
import unicodedata

from .evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot, SourceCompleteness
from .exam_order_linkage import resolve_exam_master_order_ids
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
_IMAGING = re.compile(r"(?<![A-Za-z])(?:CT|MRI)(?![A-Za-z])|计算机断层|磁共振|核磁", re.I)
_CT_MODALITY = re.compile(r"(?<![A-Za-z])CT(?![A-Za-z])|计算机断层", re.I)
_MRI_MODALITY = re.compile(r"(?<![A-Za-z])MRI(?![A-Za-z])|磁共振|核磁", re.I)
_SUPPLY = re.compile(r"胶片|光盘|耗材|打印|刻录")
_EXCLUDED = re.compile(r"取消|撤销|作废|未执行|未实施|计划|拟行|待执行|预约|cancelled|canceled|planned", re.I)
_PERFORMED = frozenset({"已执行", "已完成", "完成", "已报告", "已审核", "已发布", "performed", "completed", "final", "finalized", "reported", "released"})
_PLACEHOLDER = re.compile(r"^(?:无|暂无|无结果|待报告|待回报|培养中|未填写|未完成|待审核|未审核|[\s\-—/]+)$")
_PENDING_REPORT_BODY = re.compile(
    r"^(?:(?:初步结果|检查结果|报告结果)\s*[:：]?\s*)?"
    r"(?:培养中|待(?:最终)?(?:报告|回报|审核|确认)|未(?:填写|完成|审核)|无结果)"
    r"(?:[，,;；。\s]*(?:待(?:最终)?(?:报告|回报|审核|确认)))?[。.]?$"
)
_FINAL_REPORT_STATES = frozenset(
    {"已完成", "完成", "已报告", "已审核", "已发布", "completed", "final", "finalized", "reported", "released"}
)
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
_PENDING_REPORT_LABEL = re.compile(r"^初步(?:结果|报告)\s*[:：]", re.I)
_PENDING_REPORT_DECLARATION = re.compile(
    r"培养中|待(?:最终)?(?:报告|回报|审核|确认)|未(?:完成|审核|发布)", re.I
)
_HISTORICAL_CONTEXT = re.compile(r"此前|先前|之前|既往|历史|曾经|曾为|原(?:为|处于)?")
_RESOLVED_CONTEXT = re.compile(
    r"已(?:解除|结束|终止|完成|审核|发布|确认)|不再|现已(?:解除|结束|完成|审核|发布|确认)"
)
_CURRENT_PENDING_CONTEXT = re.compile(
    r"当前|目前|现(?:仍|待|处于|在)|仍(?:然|在)?|尚(?:未|在)?|继续"
)
_REPORT_CLAUSE_BOUNDARY = re.compile(r"[\r\n。；;！？!?]+")
_NAME_FIELDS = ("order_name", "exam_name", "exam_item_name", "item_name", "lab_item_name", "labtest_subject", "exam_type", "modality", "lab_type", "test_type")
_DOCUMENT_STATUS_FIELDS = (
    "document_status",
    "record_status",
    "report_status",
    "exam_result_status",
    "labtest_result_status",
)
_ALL_STATUS_FIELDS = ("order_status", *_DOCUMENT_STATUS_FIELDS)
_REPORT_FIELDS = (
    "exam_result",
    "exam_impression",
    "exam_conclusion",
    "impression",
    "conclusion",
    "exam_findings",
    "findings",
    "description",
    "result",
    "record_content",
)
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


def clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def course_text(row: Mapping[str, Any]) -> str:
    return "\n".join(dict.fromkeys(clean(row.get(field)) for field in _COURSE_FIELDS if clean(row.get(field))))


def _norm(value: Any) -> str:
    return unicodedata.normalize("NFKC", clean(value))


def target_name(family: str, value: str) -> bool:
    """PCT、ACTH、胶片耗材及普通病毒 PCR 不属于本轮目标。"""
    normalized = _norm(value)
    return bool(_IMAGING.search(normalized) and not _SUPPLY.search(normalized)) if family == "exam" else "培养" in normalized


def _names(row: Mapping[str, Any]) -> str:
    names = " ".join(dict.fromkeys(clean(row.get(field)) for field in _NAME_FIELDS if clean(row.get(field))))
    # 仅缺名称时使用明确模态科室；普通放射科/影像科不能推定 CT/MRI。
    department = _norm(row.get("performed_dept"))
    if not names and re.fullmatch(r"(?:CT|MRI|MR|磁共振|核磁共振)(?:检查)?室", department, re.I):
        return "MRI" if department.upper().startswith("MR") else department
    return names


def _identity_state(family: str, value: str) -> str:
    """复用既有目标/非目标口径，混合身份与未识别身份均不作确定推断。"""
    normalized = _norm(value)
    pattern = _EXPLICIT_NON_TARGET_EXAM_PATTERN if family == "exam" else _EXPLICIT_NON_TARGET_CULTURE_PATTERN
    target = target_name(family, normalized)
    non_target = bool(pattern.search(normalized) or (family == "exam" and _SUPPLY.search(normalized)))
    return "target" if target and not non_target else "non_target" if non_target and not target else "unknown"


def _modality_identity(value: Any) -> str | None:
    """只归一化结构化模态整值；类别和未知值不作检查模态推断。"""
    return {"CT": "CT", "MR": "MRI", "MRI": "MRI", "US": "US", "DR": "DR"}.get(_norm(value).upper())


def _explicit_exam_modalities(value: str, *, field: str) -> set[str]:
    """提取明确影像模态（CT vs MRI），使用与 _IMAGING 同等精确的词界/中文匹配。"""
    normalized = _norm(value)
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


def _has_pending_body_clause(row: Mapping[str, Any]) -> bool:
    for field in _REPORT_FIELDS:
        raw_value = str(row.get(field) or "")
        for part in _REPORT_CLAUSE_BOUNDARY.split(raw_value):
            clause = clean(part)
            if not clause:
                continue
            if _PENDING_REPORT_LABEL.match(clause):
                return True
            if not _PENDING_REPORT_DECLARATION.search(clause):
                continue
            if _CURRENT_PENDING_CONTEXT.search(clause):
                return True
            if _HISTORICAL_CONTEXT.search(clause) and _RESOLVED_CONTEXT.search(clause):
                continue
            return True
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
    display_name: str
    report_result_summary: str
    report_time_text: str


def extract_exam_report_fact(ref: str, row: Mapping[str, Any], *, imaging: bool = False) -> ExamReportFact:
    """统一抽取单行检查/检验记录的作废、待审核、发布、正文、执行、模态与展示摘要。"""
    all_statuses = tuple(
        clean(row.get(field)).lower()
        for field in _ALL_STATUS_FIELDS
        if clean(row.get(field))
    )
    doc_statuses = tuple(
        clean(row.get(field)).lower()
        for field in _DOCUMENT_STATUS_FIELDS
        if clean(row.get(field))
    )
    excluded = bool(_EXCLUDED.search(" ".join(all_statuses)))
    pending = any(s in _PENDING_REPORT_STATES for s in doc_statuses) or _has_pending_body_clause(row)
    has_body = any(
        value
        and not _PLACEHOLDER.fullmatch(value)
        and not _PENDING_REPORT_BODY.fullmatch(value)
        for field in _REPORT_FIELDS
        if (value := clean(row.get(field)))
    )
    if imaging:
        release_states = (clean(row.get(k)).lower() for k in ("report_status", "document_status", "record_status"))
        pending = pending or any(s and s != "正常" and s not in _FINAL_REPORT_STATES for s in release_states)
    released = not pending and (
        any(_time(row.get(field)) for field in ("report_time", "report_datetime"))
        or any(s in _FINAL_REPORT_STATES for s in doc_statuses)
    )
    formal_report = not excluded and released and has_body
    performed = (
        any(s in _PERFORMED for s in all_statuses)
        or any(_time(row.get(field)) for field in ("exam_time", "exam_datetime", "performed_datetime", "specimen_collection_datetime"))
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
        display_name=_display_exam_name(((ref, row),)),
        report_result_summary=_report_result_summary(((ref, row),)),
        report_time_text=_report_time_text(((ref, row),)),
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
                or _PLACEHOLDER.fullmatch(value)
                or _PENDING_REPORT_BODY.fullmatch(value)
            ):
                continue
            sanitized = re.sub(r"[\n\r\x00]+", " ", value).strip()
            if sanitized and sanitized not in parts:
                parts.append(sanitized)
            break
    if not parts:
        return ""
    joined = "；".join(parts)
    if len(joined) > 300:
        return joined[:297].rstrip() + "..."
    return joined


def _event_time_text(rows: Sequence[tuple[str, Mapping[str, Any]]], fields: Sequence[str]) -> str:
    for _, row in rows:
        for field in fields:
            raw = clean(row.get(field))
            if not raw:
                continue
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                from datetime import timedelta, timezone
                parsed = parsed.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
    return ""


def _report_time_text(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    return _event_time_text(rows, ("report_time", "report_datetime"))


def _imaging_link_conflict(
    masters: Sequence[tuple[str, Mapping[str, Any]]],
    reports: Sequence[tuple[str, Mapping[str, Any]]],
) -> bool:
    # 同一检查号出现互斥执行时刻时，不允许一份报告证明多次检查。
    moments = {_event_time_text((item,), ("exam_time", "exam_datetime", "performed_datetime"))
               for item in masters} - {""}
    report_times = {_report_time_text((item,)) for item in reports} - {""}
    return len(moments) > 1 or bool(moments and report_times and min(report_times) < max(moments))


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

    @property
    def refs(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(ref for ref, _ in (*self.rows, *self.orders, *self.reports)))


@dataclass(frozen=True, repr=False)
class HandbookLedger:
    sources: Mapping[str, SourceRows]
    events: Mapping[str, tuple[HandbookEvent, ...]]
    overflow: frozenset[str]

    def _required_sources(self, rule_id: str) -> tuple[str, ...]:
        family = REPORT_RULES[rule_id]
        # 影像报告完整性优先以 PACS 检查主表与报告为依据；主表缺失时仅在
        # 报告表与检查医嘱表均完整、能列全已执行目标事件时，才不强制要求主表。
        required = FAMILY_SOURCES[family] if family == "exam" else RULE_SOURCES[rule_id]
        if (
            family == "exam"
            and self.sources["exam_master"].unavailable
            and not self.sources["exam_master"].truncated
            and self.sources["exam_item_report"].complete
            and self.sources[ORDER_SOURCE].complete
            and any(
                target_name("exam", _names(row))
                for _, row in self.sources["exam_item_report"].rows
            )
        ):
            required = ("exam_item_report", ORDER_SOURCE)
        return required

    def complete(self, rule_id: str) -> bool:
        family = REPORT_RULES[rule_id]
        required = self._required_sources(rule_id)
        return family not in self.overflow and all(self.sources[key].complete for key in required)

    def incomplete_reason(self, rule_id: str) -> str:
        family = REPORT_RULES[rule_id]
        required = self._required_sources(rule_id)
        if family in self.overflow or any(self.sources[key].truncated for key in required):
            return "source_truncated"
        if any(self.sources[key].unavailable for key in required):
            return "source_unavailable"
        return "source_readiness_unproven"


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
            materials.permits_absence(key),
            query_complete=True,
        )
    except EvidenceMaterialTruncated:
        return SourceRows((), False, truncated=True)
    except (EvidenceMaterialUnavailable, ValueError):
        return SourceRows((), False, unavailable=True)


def _build_family_events(family: str, sources: Mapping[str, SourceRows]) -> tuple[HandbookEvent, ...]:
    master_key, report_key = FAMILY_SOURCES[family]
    business_key = "exam_id" if family == "exam" else "test_id"
    orders: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for ref, row in sources[ORDER_SOURCE].rows:
        if target_name(family, _names(row)):
            orders.setdefault(clean(row.get("order_id")) or f"missing:{ref}", []).append((ref, row))
    masters: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    reports: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for destination, source in ((masters, master_key), (reports, report_key)):
        for ref, row in sources[source].rows:
            destination.setdefault(clean(row.get(business_key)) or f"missing:{ref}", []).append((ref, row))
    used_orders: set[str] = set()
    order_event_keys: dict[str, set[str]] = {}
    events: list[HandbookEvent] = []
    imaging = family == "exam" and reviewing_material("LX0609-06-01-03")
    for key in sorted(set(masters) | set(reports)):
        master_rows = tuple(masters.get(key, ()))
        report_rows = tuple(reports.get(key, ()))
        facts_by_ref: dict[str, ExamReportFact] = {
            ref: extract_exam_report_fact(ref, row, imaging=imaging)
            for ref, row in (*master_rows, *report_rows)
        }
        active_masters = tuple((ref, row) for ref, row in master_rows if not facts_by_ref[ref].excluded)
        valid_reports = tuple((ref, row) for ref, row in report_rows if not facts_by_ref[ref].excluded)
        linked_ids: set[str] = set()
        unresolved = False
        linkage_rows = (
            (*active_masters, *valid_reports) if family == "exam" else active_masters
        )
        for _, row in linkage_rows:
            if family == "exam":
                ids = resolve_exam_master_order_ids(row, known_order_ids=tuple(orders))
            else:
                order_id = clean(row.get("order_id"))
                ids = (order_id,) if order_id and order_id in orders else ()
            linked_ids.update(ids)
            if family != "exam" and clean(row.get("order_id")) and not ids:
                unresolved = True
        linked = tuple(item for order_id in sorted(linked_ids) for item in orders[order_id])
        for ref, row in linked:
            facts_by_ref.setdefault(ref, extract_exam_report_fact(ref, row))
        has_active_records = bool(active_masters or valid_reports)
        effective_rows = (
            (*active_masters, *valid_reports, *linked)
            if has_active_records
            else (*master_rows, *report_rows, *linked)
        )
        names = tuple(_names(row) for _, row in effective_rows)
        if not any(target_name(family, name) for name in names):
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
        # 一个业务键可以有多条明细和重复导入；不同检查仍由业务键分开。
        # 多个不相同的原始医嘱号不能被静默合并，显式 ^ 合并键由既有函数验证。
        raw_order_ids = {clean(row.get("order_id")) for _, row in active_masters if clean(row.get("order_id"))}
        if family != "exam" and len(raw_order_ids) > 1 and "^" not in key:
            unresolved = True
        raw_exam_order_ids = {clean(row.get("order_id")) for _, row in linkage_rows if clean(row.get("order_id"))}
        if family == "exam" and "^" not in key and (
            len(linked_ids) > 1 or (bool(linked_ids) and len(raw_exam_order_ids) > 1)
        ):
            unresolved = True
        if any(len({_names(row) for _, row in orders[oid]}) > 1 for oid in linked_ids):
            unresolved = True
        if imaging and _imaging_link_conflict(active_masters, valid_reports):
            unresolved = True
        release_blocked = any(
            facts_by_ref[ref].pending for ref, _ in (*active_masters, *valid_reports)
        )
        formal_report_present = not release_blocked and any(
            facts_by_ref[ref].formal_report for ref, _ in valid_reports
        )
        performed = (
            any(facts_by_ref[ref].performed for ref, _ in (*active_masters, *linked))
            or formal_report_present
        )
        excluded = (
            (bool(linked) and all(facts_by_ref[ref].excluded for ref, _ in linked))
            or (not has_active_records and not linked)
        ) and not performed
        events.append(HandbookEvent(
            family, key, next((name for name in names if target_name(family, name)), "")[:200],
            active_masters, linked, valid_reports, performed, formal_report_present, excluded,
            not key.startswith("missing:") and not unresolved,
        ))
    if family == "exam":
        ambiguous_order_ids = {oid for oid, keys in order_event_keys.items() if len(keys) > 1}
        if ambiguous_order_ids:
            events = [
                HandbookEvent(
                    ev.family, ev.key, ev.name, ev.rows, ev.orders, ev.reports,
                    ev.performed, ev.formal_report_present, ev.excluded,
                    False if any(clean(row.get("order_id")) in ambiguous_order_ids for _, row in ev.orders) else ev.association_resolved,
                )
                for ev in events
            ]
    # 仅冻结循环前已由目标主表/报告生成的事件，不凭模态/名称猜配或跳过无可信关联键的医嘱。
    target_record_events = tuple(events)
    has_unlinked_exam_record = family == "exam" and any(
        not ev.orders and not ev.excluded for ev in target_record_events
    )
    for order_id in sorted(set(orders) - used_orders):
        rows = tuple(orders[order_id])
        order_facts = {ref: extract_exam_report_fact(ref, row) for ref, row in rows}
        performed = any(order_facts[ref].performed for ref, _ in rows)
        excluded = all(order_facts[ref].excluded for ref, _ in rows) and not performed
        ambiguous_against_unlinked_record = family == "exam" and performed and has_unlinked_exam_record
        events.append(HandbookEvent(
            family, f"order:{order_id}", _names(rows[0][1])[:200], (), rows, (),
            performed, False, excluded,
            not order_id.startswith("missing:")
            and not ambiguous_against_unlinked_record
            and len({_names(row) for _, row in rows}) == 1
            and not _identity_conflicts(family, rows, facts_by_ref=order_facts),
        ))
    return tuple(events)


def build_handbook_ledger(*, rule_ids: Sequence[str], snapshot: Luxian0609EvidenceSnapshot, materials: Luxian0609EvidenceMaterialStore) -> HandbookLedger:
    keys = tuple(dict.fromkeys(key for rule in rule_ids for key in RULE_SOURCES[rule]))
    sources = {key: _read_source(snapshot, materials, key) for key in keys}
    events = {family: _build_family_events(family, sources) for family in dict.fromkeys(REPORT_RULES[rule] for rule in rule_ids)}
    overflow = frozenset(family for family, items in events.items() if len(items) > MAX_EVENTS)
    return HandbookLedger(sources, {family: items[:MAX_EVENTS] for family, items in events.items()}, overflow)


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


def _collect_non_target_exam_reports(
    sources: Mapping[str, SourceRows],
) -> tuple[list[dict[str, str]], tuple[str, ...]]:
    """收集检查报告表中的非CT/MRI正式或待出报告（如彩超、DR），绝不与目标医嘱配对。"""
    orders: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for ref, row in sources[ORDER_SOURCE].rows:
        if target_name("exam", _names(row)):
            orders.setdefault(clean(row.get("order_id")) or f"missing:{ref}", []).append((ref, row))
    masters: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    reports: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for destination, source in ((masters, "exam_master"), (reports, "exam_item_report")):
        for ref, row in sources[source].rows:
            destination.setdefault(clean(row.get("exam_id")) or f"missing:{ref}", []).append((ref, row))

    items: list[dict[str, str]] = []
    extra_refs: list[str] = []
    for key in sorted(set(masters) | set(reports)):
        master_rows = tuple(masters.get(key, ()))
        report_rows = tuple(reports.get(key, ()))
        if not report_rows:
            continue
        linked_ids: set[str] = set()
        for _, row in (*master_rows, *report_rows):
            linked_ids.update(resolve_exam_master_order_ids(row, known_order_ids=tuple(orders)))
        linked = tuple(item for order_id in sorted(linked_ids) for item in orders[order_id])
        all_rows = (*master_rows, *report_rows, *linked)
        if any(target_name("exam", _names(row)) for _, row in all_rows):
            continue
        row_facts = {ref: extract_exam_report_fact(ref, row) for ref, row in (*master_rows, *report_rows)}
        active_masters = tuple((ref, row) for ref, row in master_rows if not row_facts[ref].excluded)
        valid_reports = tuple((ref, row) for ref, row in report_rows if not row_facts[ref].excluded)
        if not valid_reports:
            continue
        exam_name = _display_exam_name((*valid_reports, *active_masters), fallback="非CT/MRI检查")
        release_blocked = any(row_facts[ref].pending for ref, _ in (*active_masters, *valid_reports))
        formal_present = not release_blocked and any(row_facts[ref].formal_report for ref, _ in valid_reports)
        entry: dict[str, str] = {
            "exam_name": exam_name,
            "report_status": "formal_report" if formal_present else "pending_or_unavailable",
        }
        report_result = _report_result_summary(valid_reports)
        if report_result:
            entry["report_result"] = report_result
        report_time = _report_time_text(valid_reports)
        if report_time:
            entry["report_time"] = report_time
        items.append(entry)
        for ref, row in valid_reports:
            if any(clean(row.get(field)) for field in ("document_id", "exam_id", "order_id", "id")):
                extra_refs.append(ref)
        if len(items) >= MAX_NON_TARGET_REPORTS:
            break
    return items, tuple(dict.fromkeys(extra_refs))


def finish_evaluation(
    rule_id: str,
    findings: Sequence[HandbookFinding],
    *,
    complete: bool,
    incomplete_reason: str = "source_truncated",
    scope_gap_kind: str = "",
    non_target_reports: Sequence[Mapping[str, str]] = (),
    extra_refs: Sequence[str] = (),
) -> HandbookEvaluation:
    findings = tuple(findings)
    if not complete and len(findings) < MAX_EVENTS:
        findings += (HandbookFinding("data_gap", "source_scope_incomplete"),)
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
            (incomplete_reason or "source_readiness_unproven") if not complete else "association_failed" if issue == "association_unresolved"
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
    ref_sources = [ref for item in findings for ref in item.refs]
    if rule_id == "LX0609-06-01-03" and status != "not_applicable":
        ref_sources.extend(extra_refs)
    refs = tuple(dict.fromkeys(ref_sources))[:128]
    return HandbookEvaluation(rule_id, status, reason, refs, display)


def _evaluate_ct_mri_report_completeness(
    rule_id: str, ledger: HandbookLedger,
) -> HandbookEvaluation:
    """LX0609-06-01-03 证据优先口径：有材料即直接读取并逐项展示，不因 coverage='unknown' 阻断。"""
    exam_events = ledger.events["exam"]
    master_src = ledger.sources["exam_master"]
    report_src = ledger.sources["exam_item_report"]
    order_src = ledger.sources[ORDER_SOURCE]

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

    findings: list[HandbookFinding] = []
    for event in exam_events:
        report_result = ""
        report_time = ""
        order_status = _event_order_status(event)
        if event.excluded:
            status, issue = "not_applicable", "no_performed_event"
        elif not event.association_resolved:
            status, issue = "data_gap", "association_unresolved"
            if event.reports:
                report_result = _report_result_summary(event.reports)
                report_time = _report_time_text(event.reports)
        elif not event.performed:
            status, issue = "data_gap", "execution_unconfirmed"
        elif event.reports and event.formal_report_present:
            status, issue = "compliant", "report_present"
            report_result = _report_result_summary(event.reports)
            report_time = _report_time_text(event.reports)
        elif event.reports:
            status, issue = "data_gap", "report_content_unavailable"
            report_time = _report_time_text(event.reports)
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

    non_target_reports, non_target_refs = _collect_non_target_exam_reports(ledger.sources)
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
    elif master_src.unavailable:
        if order_src.truncated:
            complete, incomplete_reason, scope_gap_kind = False, "source_truncated", "order_source_truncated"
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
    rule_id: str, ledger: HandbookLedger, *, horizon_basis: str = "",
) -> HandbookEvaluation:
    """horizon_basis 仅对培养生效：discharge=出院终末，running=在院运行中。"""
    if rule_id == "LX0609-06-01-03":
        return _evaluate_ct_mri_report_completeness(rule_id, ledger)
    culture = REPORT_RULES[rule_id] == "culture"
    findings: list[HandbookFinding] = []
    for event in ledger.events[REPORT_RULES[rule_id]]:
        if event.excluded:
            status, issue = "not_applicable", "no_performed_event"
        elif not event.association_resolved:
            status, issue = "data_gap", "association_unresolved"
        elif not event.performed:
            status, issue = "data_gap", "execution_unconfirmed"
        elif event.reports and event.formal_report_present:
            status, issue = "compliant", "report_present"
        elif event.reports:
            pending = any(extract_exam_report_fact(ref, row).pending for ref, row in (*event.rows, *event.reports))
            status, issue = (
                ("not_applicable", "report_not_yet_due")
                if culture and pending and horizon_basis == "running"
                else ("data_gap", "report_content_unavailable")
            )
        elif culture and horizon_basis == "discharge":
            # 完整性仅证明本地读取完成，出院不证明源系统确认缺报告。
            # 当前合同没有可区分同步/关联缺口的权威否定凭据。
            status, issue = "data_gap", "report_missing"
        elif culture and horizon_basis == "running":
            status, issue = "not_applicable", "report_not_yet_due"
        else:
            # 无评价截止依据时不能区分同步缺口与临床漏报告。
            status, issue = "data_gap", "report_missing"
        findings.append(HandbookFinding(status, issue, event.refs, event.name))
    complete = ledger.complete(rule_id)
    return finish_evaluation(
        rule_id,
        findings,
        complete=complete,
        incomplete_reason="" if complete else ledger.incomplete_reason(rule_id),
    )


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
    optional_top_keys = {"scope_gap_kind", "non_target_reports"} if rule_id == "LX0609-06-01-03" else set()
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
    return result
