"""H08（LX0609-06-03-02/03/04）：零细菌培养事件受控方案 B 正向排除。

参照受控方案 B 范式（与 pathology_trigger_absence / perioperative_trigger_absence 对齐）：
1. 严格前提（全部满足方可进入 LLM 正向确认，严禁空表直接判不适用）：
   - 零有效培养医嘱（排除取消/撤销/作废医嘱；存在有效培养医嘱立即硬阻断）；
   - 零有效培养主表/培养报告（存在有效培养检验主表或报告立即硬阻断）；
   - 必要来源健康（无读取错误/不可用/截断/版本冲突/冻结/正文损坏）；
   - 至少具备 1 份非空、有效、未截断的住院中后期病程或出院记录
     （discharge_record / daily_course_record / senior_course_record；仅有首程不足以证明全住院未开展培养）；
   - 100% 字符受控分段（带 150 字重叠，严禁静默截断或丢弃文档），由 LLM 逐段正向确认本次住院
     未开展细菌/微生物培养，且返回逐字命中原文的支撑引文；
   - 无冲突线索（任一批次发现本次住院已送检/已开展培养反证立即早停；任何 unknown_or_conflict、
     引文失配、超限、模型失败均 fail-closed）。
2. 适用范围硬红线：
   - 仅放行 LX0609-06-03-02 / LX0609-06-03-03 / LX0609-06-03-04 的 not_applicable；
   - 严禁用于 LX0609-05-01-04（重点抗菌药物使用前病原学送检义务不得因未开展培养判不适用！）。
3. 严格冻结快照隔离缓存与并发在途去重，严禁缓存失败/截断/无效输出。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, replace
import hashlib
import json
import logging
import re
from time import perf_counter
from typing import Any, Mapping, Sequence
import unicodedata

from ..llm_token_budget import BudgetError, budget_rule_scope, client_probe, is_budget_error
from .clinical_fact_reuse_telemetry import (
    record_actual_llm_calls,
    record_consumed,
    record_generated,
    record_logical_request,
    record_reuse_hit,
)
from .evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot, SourceCompleteness
from .llm_prompt_privacy import (
    LUXIAN_0609_REDACTION_PLACEHOLDER,
    is_luxian_0609_privacy_block,
    locate_luxian_0609_redacted_quote,
    redact_luxian_0609_patient_privacy,
)
from .model_io import model_usage as _model_usage
from .positive_evidence_admission import (
    document_content_integrity_issue,
    document_validity_issue,
)
from .source_evidence_reader import _severity_order_state
from .source_manifest import QueryStatus
from .structured_output import structured_output_kwargs, supports_strict_json_schema


logger = logging.getLogger(__name__)

SCHEMA_VERSION = "lx0609-culture-trigger-absence-v1"
TELEMETRY_DOMAIN = "culture_trigger_absence"

# 严格仅允许细菌培养 3 条规则，绝对禁止包含 LX0609-05-01-04！
ALLOWED_CULTURE_ABSENCE_RULE_IDS = frozenset(
    {
        "LX0609-06-03-02",
        "LX0609-06-03-03",
        "LX0609-06-03-04",
    }
)

_CULTURE_TRIGGER_RE = re.compile(r"(?:细菌|真菌|血|痰|尿|大便|粪|分泌物|胸水|腹水|脑脊液|灌洗液|脓液|咽拭子|结核)?培养|药敏")
_CANCELLED_STATUS_RE = re.compile(
    r"取消|撤销|作废|未执行|未实施|计划|拟行|待执行|预约|cancelled|canceled|void|revoked",
    re.I,
)
_VOID_DOCUMENT_STATUSES = frozenset(
    {
        "作废",
        "已作废",
        "删除",
        "已删除",
        "撤回",
        "已撤回",
        "撤销",
        "已撤销",
        "取消",
        "已取消",
        "void",
        "voided",
        "deleted",
        "revoked",
        "cancelled",
        "canceled",
    }
)
_UNAVAILABLE_SCOPE_STATUSES = frozenset({"table_missing", "columns_missing", "unavailable", "truncated"})
_ERROR_SCOPE_STATUSES = frozenset({"error", "query_error", "permission_denied", "timeout"})
_UNHEALTHY_SCOPE_COVERAGES = frozenset({"truncated", "failed", "error", "incomplete", "partial"})
_UNHEALTHY_VERSION_STATUSES = frozenset({"conflict", "mismatch", "invalid", "unverified", "error"})
_UNHEALTHY_MATERIAL_STATES = frozenset({"held", "version_review", "conflict", "invalid"})
_UNHEALTHY_PUBLICATION_STATUSES = frozenset(
    {
        "failed",
        "error",
        "held",
        "conflict",
        "truncated",
        "version_review",
        "invalid",
        "timeout",
        "permission_denied",
        "unauthorized",
        "forbidden",
    }
)

# 住院中后期病程或出院记录（至少须具备 1 份非空合法文书才允许正向排除）
_MID_LATE_NARRATIVE_TABLES = (
    ("discharge_record", ("treatment_course", "record_content", "discharge_order")),
    ("daily_course_record", ("record_content",)),
    ("senior_course_record", ("record_content",)),
)
_AUX_NARRATIVE_TABLES = (
    ("first_course_record", ("case_characteristic", "treatment_plan", "record_content")),
    ("consultation_record", ("record_content",)),
)
_ALL_NARRATIVE_TABLES = (*_MID_LATE_NARRATIVE_TABLES, *_AUX_NARRATIVE_TABLES)
_MID_LATE_TABLE_NAMES = frozenset(name for name, _ in _MID_LATE_NARRATIVE_TABLES)
_ALL_NARRATIVE_TABLE_NAMES = frozenset(name for name, _ in _ALL_NARRATIVE_TABLES)
_REQUIRED_HEALTH_TABLES = (
    "labtest_master",
    "labtest_item_report",
    "inpat_nondrug_order",
    "inpat_nondrug_order.exam_lab_order",
    "discharge_record",
    "daily_course_record",
    "senior_course_record",
    "first_course_record",
    "consultation_record",
)
_ORDER_SOURCE_KEYS = ("inpat_nondrug_order.exam_lab_order", "inpat_nondrug_order")
_LAB_MASTER_FIELDS = ("labtest_subject", "lab_type", "test_type", "item_name", "lab_item_name", "order_name")
_LAB_REPORT_FIELDS = ("labtest_subject", "lab_type", "test_type", "item_name", "lab_item_name")

_SAFE_NARRATIVE_BATCH_CHARS = 18000
_CHUNK_OVERLAP_CHARS = 150
_MAX_CONTROLLED_CHUNKS = 12
_MAX_COMPLETION_TOKENS = 1024
_MAX_CACHE_ENTRIES = 256
_NATURAL_BOUNDARY_CHARS = ("\n", "。", "；", "！", "？", ";", "!", "?", "，", ",")
_VERDICT_STATUSES = frozenset(
    {
        "confirmed_no_culture",
        "culture_performed_or_sent",
        "unknown_or_conflict",
    }
)
_BARE_UNINFORMATIVE_QUOTE_RE = re.compile(r"^[，,。；;、\s]*(?:无|暂无|正常|一般情况可|生命体征平稳)[，,。；;、\s]*$")

_SNAPSHOT_CACHE: OrderedDict[tuple[Any, ...], CultureTriggerAbsenceResolution] = OrderedDict()
_INFLIGHT: dict[
    tuple[int, tuple[Any, ...]],
    asyncio.Future[tuple[CultureTriggerAbsenceResolution, bool]],
] = {}


@dataclass(frozen=True)
class CultureNarrativeDoc:
    slot_id: str
    source_table: str
    document_title: str
    excerpt: str
    is_mid_late: bool


@dataclass(frozen=True)
class _CultureNarrativeSegment:
    doc_index: int
    slot_id: str
    source_table: str
    document_title: str
    redacted_text: str
    raw_text: str
    raw_covered_chars: int
    is_last_segment_of_doc: bool


@dataclass(frozen=True)
class CultureTriggerCandidates:
    hard_blocked: bool
    block_reason: str = ""
    narrative_docs: tuple[CultureNarrativeDoc, ...] = ()
    has_mid_late_narrative: bool = False
    integrity_risk_sources: tuple[str, ...] = ()
    integrity_risk_reasons: tuple[str, ...] = ()
    has_truncated_narrative: bool = False


@dataclass(frozen=True)
class CultureTriggerAbsenceResolution:
    confirmed_absent: bool
    used_llm: bool = False
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    candidate_doc_count: int = 0
    processed_doc_count: int = 0
    raw_total_chars: int = 0
    sent_total_chars: int = 0
    chunk_count: int = 0
    uncovered_doc_count: int = 0
    uncovered_chars: int = 0
    narrative_quote: str = ""
    narrative_source_table: str = ""
    narrative_quote_verified: bool = False
    from_cache: bool = False
    cache_stored: bool = False
    hard_blocked: bool = False
    block_reason: str = ""
    integrity_risk_sources: tuple[str, ...] = ()
    integrity_risk_reasons: tuple[str, ...] = ()
    has_truncated_narrative: bool = False


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _preserve_paragraph_text(value: Any) -> str:
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t\f\v]+", " ", line).strip() for line in raw.split("\n")]
    return "\n".join(line for line in lines if line).strip()


def _normalize_quote(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("－", "-")


def _quote_grounded_in_segment(quote: str, *, sent_text: str, raw_text: str) -> bool:
    norm_quote = _normalize_quote(quote)
    if len(norm_quote) < 6 or _BARE_UNINFORMATIVE_QUOTE_RE.fullmatch(quote.strip()):
        return False
    if norm_quote not in _normalize_quote(sent_text):
        return False
    if norm_quote in _normalize_quote(raw_text):
        return True
    if LUXIAN_0609_REDACTION_PLACEHOLDER.search(quote):
        return locate_luxian_0609_redacted_quote(quote, raw_text) is not None
    return False


def _extract_publication_status(raw_pub: Any) -> str:
    if isinstance(raw_pub, Mapping):
        return _clean_text(raw_pub.get("status")).lower()
    return _clean_text(raw_pub).lower()


def _scope_risk_reason(scope: Mapping[str, Any]) -> tuple[str, bool]:
    status = _clean_text(scope.get("status")).lower()
    coverage = _clean_text(scope.get("coverage")).lower()
    if (
        status in _ERROR_SCOPE_STATUSES
        or bool(scope.get("query_error"))
        or bool(scope.get("error"))
        or scope.get("timeout") is True
        or scope.get("permission_denied") is True
    ):
        return "source_query_error", False
    if (
        status == "truncated"
        or coverage == "truncated"
        or scope.get("truncated") is True
        or scope.get("pagination_incomplete") is True
        or scope.get("has_more") is True
    ):
        return "source_truncated", True
    if status in _UNAVAILABLE_SCOPE_STATUSES or coverage in _UNHEALTHY_SCOPE_COVERAGES:
        return "source_unavailable", False
    ver = _clean_text(scope.get("version_status") or scope.get("source_version_status")).lower()
    if ver in _UNHEALTHY_VERSION_STATUSES or scope.get("version_conflict") is True:
        return "version_conflict", False
    mat = _clean_text(scope.get("validation_material_state")).lower()
    if mat in _UNHEALTHY_MATERIAL_STATES or scope.get("known_integrity_gap") is True or scope.get("excluded_or_held_present") is True:
        return "source_integrity_gap", False
    if "publication" in scope and scope.get("publication") is not None:
        pub = _extract_publication_status(scope.get("publication"))
        if pub == "truncated":
            return "source_truncated", True
        if pub in _UNHEALTHY_PUBLICATION_STATUSES:
            return "source_publication_unhealthy", False
    return "", False


def _row_has_version_or_material_conflict(row: Mapping[str, Any]) -> str:
    ver = _clean_text(row.get("version_status") or row.get("source_version_status")).lower()
    if ver in _UNHEALTHY_VERSION_STATUSES or row.get("version_conflict") is True:
        return "version_conflict"
    mat = _clean_text(row.get("validation_material_state")).lower()
    if mat in _UNHEALTHY_MATERIAL_STATES:
        return "material_state_conflict"
    return ""


def _row_is_void_or_deleted(row: Mapping[str, Any]) -> bool:
    if _row_has_version_or_material_conflict(row):
        return False
    for field in ("document_status", "documentstatus", "status"):
        if _clean_text(row.get(field)).lower() in _VOID_DOCUMENT_STATUSES:
            return True
    return False


def _row_is_cancelled_culture(row: Mapping[str, Any]) -> bool:
    if _clean_text(row.get("canceled_datetime") or row.get("cancel_datetime") or row.get("revoke_time")):
        return True
    for field in ("order_status", "document_status", "report_status", "labtest_result_status", "status"):
        val = _clean_text(row.get(field))
        if val and _CANCELLED_STATUS_RE.search(val):
            return True
    return False


def _row_is_culture_record(row: Mapping[str, Any], fields: Sequence[str]) -> bool:
    text = " ".join(_clean_text(row.get(f)) for f in fields if _clean_text(row.get(f)))
    return bool(text and _CULTURE_TRIGGER_RE.search(text))


def _read_table_rows(
    *,
    table_key: str,
    materials: Luxian0609EvidenceMaterialStore | None,
    state_tables: Mapping[str, Any],
) -> tuple[tuple[Mapping[str, Any], ...], str, bool]:
    """返回 (rows, risk_reason, is_truncated)。优先读取冻结会话材料，回退至当前快照表。"""
    if materials is not None and materials.has_source(table_key):
        try:
            rows = tuple(r for r in materials.rows(table_key) if isinstance(r, Mapping))
            return rows, "", False
        except EvidenceMaterialTruncated:
            return (), "source_truncated", True
        except EvidenceMaterialUnavailable:
            return (), "source_unavailable", False
    raw = state_tables.get(table_key)
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return tuple(r for r in raw if isinstance(r, Mapping)), "", False
    return (), "", False


def assess_culture_trigger_candidates(
    *,
    snapshot: Luxian0609EvidenceSnapshot | None = None,
    materials: Luxian0609EvidenceMaterialStore | None = None,
) -> CultureTriggerCandidates:
    """核查零有效培养医嘱、零有效培养报告、来源健康及中后期病程/出院记录存在性。"""
    from .. import case_material_snapshot as material

    state = material.current() or {}
    state_tables = state.get("tables") if isinstance(state.get("tables"), Mapping) else {}
    auto_sources = (
        (state.get("automatic_material") or {}).get("sources")
        if isinstance(state.get("automatic_material"), Mapping)
        else {}
    )

    risk_sources: list[str] = []
    risk_reasons: list[str] = []
    has_truncated_narrative = False

    def _add_risk(source: str, reason: str, *, truncated_narrative: bool = False) -> None:
        nonlocal has_truncated_narrative
        if source and source not in risk_sources:
            risk_sources.append(source)
        if reason and reason not in risk_reasons:
            risk_reasons.append(reason)
        if truncated_narrative:
            has_truncated_narrative = True

    # 1. 来源健康检查（快照观察 + 自动取材作用域 + 材料绑定作用域）
    if snapshot is not None:
        req_set = set(_REQUIRED_HEALTH_TABLES)
        for obs in snapshot.observations:
            if obs.source_key not in req_set:
                continue
            if obs.query_state is QueryStatus.ERROR:
                _add_risk(obs.source_key, "source_query_error")
            elif obs.completeness is SourceCompleteness.TRUNCATED:
                _add_risk(
                    obs.source_key,
                    "source_truncated",
                    truncated_narrative=obs.source_key in _ALL_NARRATIVE_TABLE_NAMES,
                )
            elif obs.query_state is QueryStatus.UNAVAILABLE:
                _add_risk(obs.source_key, "source_unavailable")

    for table_name in _REQUIRED_HEALTH_TABLES:
        scope = None
        if materials is not None and hasattr(materials, "scope"):
            scope = materials.scope(table_name)
        if scope is None and isinstance(auto_sources, Mapping):
            scope = auto_sources.get(table_name)
        if isinstance(scope, Mapping):
            reason, is_trunc = _scope_risk_reason(scope)
            if reason:
                _add_risk(
                    table_name,
                    reason,
                    truncated_narrative=is_trunc and table_name in _ALL_NARRATIVE_TABLE_NAMES,
                )

    # 2. 检查零有效培养医嘱（任一有效培养医嘱立即硬阻断）
    for order_key in _ORDER_SOURCE_KEYS:
        order_rows, risk, is_trunc = _read_table_rows(
            table_key=order_key, materials=materials, state_tables=state_tables,
        )
        if risk:
            _add_risk(order_key, risk)
            continue
        for row in order_rows:
            if not _row_is_culture_record(row, ("order_name", "item_name", "lab_item_name")):
                continue
            if _row_is_cancelled_culture(row) or _severity_order_state(row) == "excluded":
                continue
            return CultureTriggerCandidates(
                hard_blocked=True,
                block_reason="active_culture_order_present",
                integrity_risk_sources=tuple(risk_sources),
                integrity_risk_reasons=tuple(risk_reasons),
                has_truncated_narrative=has_truncated_narrative,
            )

    # 3. 检查零有效培养主表/报告（任一有效培养检验记录立即硬阻断）
    for lab_key, fields in (("labtest_master", _LAB_MASTER_FIELDS), ("labtest_item_report", _LAB_REPORT_FIELDS)):
        lab_rows, risk, _ = _read_table_rows(
            table_key=lab_key, materials=materials, state_tables=state_tables,
        )
        if risk:
            _add_risk(lab_key, risk)
            continue
        for row in lab_rows:
            if not _row_is_culture_record(row, fields):
                continue
            if _row_is_cancelled_culture(row):
                continue
            return CultureTriggerCandidates(
                hard_blocked=True,
                block_reason="active_culture_report_present",
                integrity_risk_sources=tuple(risk_sources),
                integrity_risk_reasons=tuple(risk_reasons),
                has_truncated_narrative=has_truncated_narrative,
            )

    # 4. 完整审计叙事文书，强制至少具备 1 份非空住院中后期病程或出院记录
    narratives: list[CultureNarrativeDoc] = []
    has_mid_late = False
    for table_name, fields in _ALL_NARRATIVE_TABLES:
        rows, risk, is_trunc = _read_table_rows(
            table_key=table_name, materials=materials, state_tables=state_tables,
        )
        if risk:
            _add_risk(table_name, risk, truncated_narrative=is_trunc)
            continue
        for row in rows:
            ver_issue = _row_has_version_or_material_conflict(row)
            if ver_issue:
                _add_risk(table_name, ver_issue)
                continue
            if _row_is_void_or_deleted(row):
                continue
            field_texts = tuple(row.get(f) for f in fields if row.get(f) is not None)
            if (
                row.get("truncated") is True
                or row.get("is_truncated") is True
                or row.get("content_truncated") is True
                or document_content_integrity_issue(row, texts=field_texts, uses_full_body=True)
            ):
                _add_risk(table_name, "body_truncated", truncated_narrative=True)
                continue
            if document_validity_issue(row):
                _add_risk(table_name, "untrusted_document_status")
                continue
            parts: list[str] = []
            for f in fields:
                txt = _preserve_paragraph_text(row.get(f))
                if txt and txt not in parts:
                    parts.append(txt)
            combined = "\n".join(parts).strip()
            if not combined:
                continue
            is_mid_late = table_name in _MID_LATE_TABLE_NAMES
            if is_mid_late:
                has_mid_late = True
            narratives.append(
                CultureNarrativeDoc(
                    slot_id=f"N{len(narratives) + 1}",
                    source_table=table_name,
                    document_title=_clean_text(row.get("document_title") or table_name),
                    excerpt=combined,
                    is_mid_late=is_mid_late,
                )
            )

    if risk_sources or has_truncated_narrative:
        return CultureTriggerCandidates(
            hard_blocked=True,
            block_reason="source_integrity_risk",
            narrative_docs=tuple(narratives),
            has_mid_late_narrative=has_mid_late,
            integrity_risk_sources=tuple(risk_sources),
            integrity_risk_reasons=tuple(risk_reasons),
            has_truncated_narrative=has_truncated_narrative,
        )

    if not has_mid_late or not narratives:
        return CultureTriggerCandidates(
            hard_blocked=True,
            block_reason="mid_late_narrative_missing",
            narrative_docs=tuple(narratives),
            has_mid_late_narrative=False,
        )

    return CultureTriggerCandidates(
        hard_blocked=False,
        narrative_docs=tuple(narratives),
        has_mid_late_narrative=True,
    )


def _split_doc_into_segments(
    *,
    doc_index: int,
    doc: CultureNarrativeDoc,
    max_segment_chars: int,
    overlap_chars: int,
) -> list[_CultureNarrativeSegment]:
    raw_text = doc.excerpt
    redacted_text = redact_luxian_0609_patient_privacy(raw_text)
    title = redact_luxian_0609_patient_privacy(doc.document_title)[:80]
    if len(redacted_text) <= max_segment_chars:
        return [
            _CultureNarrativeSegment(
                doc_index=doc_index,
                slot_id=doc.slot_id,
                source_table=doc.source_table,
                document_title=title,
                redacted_text=redacted_text,
                raw_text=raw_text,
                raw_covered_chars=len(raw_text),
                is_last_segment_of_doc=True,
            )
        ]

    safe_overlap = min(max(0, overlap_chars), max(1, max_segment_chars // 4))
    segments: list[_CultureNarrativeSegment] = []
    pos = 0
    prev_end = 0
    seg_idx = 0
    total_redacted = len(redacted_text)
    raw_len = len(raw_text)
    assigned_raw = 0
    while pos < total_redacted:
        seg_idx += 1
        target_end = min(total_redacted, pos + max_segment_chars)
        end = target_end
        if target_end < total_redacted:
            search_lo = max(pos + safe_overlap + 1, target_end - min(800, max_segment_chars // 3))
            best = -1
            for boundary in _NATURAL_BOUNDARY_CHARS:
                idx = redacted_text.rfind(boundary, search_lo, target_end)
                if idx > best:
                    best = idx + len(boundary)
            if best > pos + safe_overlap:
                end = best
            open_b = redacted_text.rfind("[", pos, end)
            close_b = redacted_text.rfind("]", pos, end)
            if open_b > close_b and open_b > pos + safe_overlap:
                end = open_b

        is_last = end >= total_redacted
        new_span = max(0, end - prev_end)
        if is_last:
            seg_raw_chars = max(0, raw_len - assigned_raw)
        else:
            seg_raw_chars = min(int(round(raw_len * (new_span / max(1, total_redacted)))), max(0, raw_len - assigned_raw))
        assigned_raw += seg_raw_chars
        segments.append(
            _CultureNarrativeSegment(
                doc_index=doc_index,
                slot_id=f"{doc.slot_id}_P{seg_idx}",
                source_table=doc.source_table,
                document_title=title,
                redacted_text=redacted_text[pos:end],
                raw_text=raw_text,
                raw_covered_chars=seg_raw_chars,
                is_last_segment_of_doc=is_last,
            )
        )
        if is_last:
            break
        prev_end = end
        pos = max(pos + 1, end - safe_overlap)
    return segments


def _build_batches(
    docs: Sequence[CultureNarrativeDoc],
    *,
    max_batch_chars: int = _SAFE_NARRATIVE_BATCH_CHARS,
    overlap_chars: int = _CHUNK_OVERLAP_CHARS,
) -> list[list[_CultureNarrativeSegment]]:
    batches: list[list[_CultureNarrativeSegment]] = []
    current: list[_CultureNarrativeSegment] = []
    current_chars = 0
    for doc_index, doc in enumerate(docs):
        for seg in _split_doc_into_segments(
            doc_index=doc_index,
            doc=doc,
            max_segment_chars=max_batch_chars,
            overlap_chars=overlap_chars,
        ):
            seg_len = len(seg.redacted_text)
            if current and current_chars + seg_len > max_batch_chars:
                batches.append(current)
                current = []
                current_chars = 0
            current.append(seg)
            current_chars += seg_len
    if current:
        batches.append(current)
    return batches


def _build_prompt(
    segments: Sequence[_CultureNarrativeSegment],
    *,
    chunk_index: int,
    chunk_total: int,
) -> str:
    payload = [
        {
            "doc_id": seg.slot_id,
            "source_table": seg.source_table,
            "title": seg.document_title,
            "content": seg.redacted_text,
        }
        for seg in segments
    ]
    return (
        f"你是医院病历质控语义核对助手（第 {chunk_index}/{chunk_total} 批）。"
        "当前病例检验表中未见细菌/微生物培养医嘱与培养报告。请逐字核查下方全部病历文书片段，"
        "判断本次住院是否确实未开展细菌/微生物培养（如血培养、痰培养、尿培养、分泌物培养、脑脊液/胸腹水培养、真菌培养等）。\n"
        "严格判定标准：\n"
        "1. confirmed_no_culture：正文清楚呈现本次住院诊疗经过，且未提及本次住院开展/送检任何细菌或微生物培养"
        "（既往史、外院既往培养或“未行培养/无需培养”属于未开展）。\n"
        "2. culture_performed_or_sent：正文任意位置提及本次住院已行/已送/留取细菌/真菌/血/痰/尿/分泌物培养、药敏、微生物回报、培养阳性/阴性/无菌生长等。\n"
        "3. unknown_or_conflict：正文信息残缺、表述矛盾或无法确定本次住院是否送检培养。\n"
        "4. evidence_quote 必须是从对应 doc_id 的 content 中原样连续截取的支撑原文片段（不少于6个字）。\n\n"
        f"病历正文：\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n\n"
        f'请只返回严格 JSON：{{"schema_version":"{SCHEMA_VERSION}","status":"confirmed_no_culture|culture_performed_or_sent|unknown_or_conflict","doc_id":"N1","evidence_quote":"原文连续片段"}}'
    )


def _response_format(slot_ids: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "lx0609_culture_trigger_absence",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["schema_version", "status", "doc_id", "evidence_quote"],
                "properties": {
                    "schema_version": {"type": "string", "enum": [SCHEMA_VERSION]},
                    "status": {"type": "string", "enum": sorted(_VERDICT_STATUSES)},
                    "doc_id": {"type": "string", "enum": ["", *slot_ids]},
                    "evidence_quote": {"type": "string", "maxLength": 400},
                },
            },
        },
    }


def _extract_response_text(response: Any) -> str | None:
    if isinstance(response, str):
        return response
    if not isinstance(response, Mapping):
        return None
    choices = response.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            if first.get("finish_reason") not in {None, "stop"}:
                return None
            msg = first.get("message")
            if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                return msg["content"]
            if isinstance(first.get("text"), str):
                return first["text"]
    for key in ("content", "text", "output_text", "response"):
        if isinstance(response.get(key), str):
            return response[key]
    return None


def _parse_json_object(raw_text: str) -> dict[str, Any] | None:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.I | re.S).strip()
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            parsed = json.loads(text[start : end + 1])
        except (TypeError, ValueError):
            return None
    return parsed if isinstance(parsed, dict) else None


def _build_cache_key(
    *,
    snapshot: Luxian0609EvidenceSnapshot | None,
    candidates: CultureTriggerCandidates,
) -> tuple[Any, ...] | None:
    if snapshot is None or not snapshot.snapshot_hash:
        return None
    fp = hashlib.sha256(
        json.dumps(
            {
                "hard_blocked": candidates.hard_blocked,
                "block_reason": candidates.block_reason,
                "has_mid_late": candidates.has_mid_late_narrative,
                "risks": [list(candidates.integrity_risk_sources), list(candidates.integrity_risk_reasons)],
                "docs": [(d.slot_id, d.source_table, d.document_title, d.excerpt) for d in candidates.narrative_docs],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return (
        str(getattr(snapshot, "institute_id", "") or ""),
        str(getattr(snapshot, "patient_id", "") or ""),
        str(getattr(snapshot, "visit_id", "") or ""),
        str(snapshot.snapshot_hash),
        fp,
    )


def _store_cache(cache_key: tuple[Any, ...], res: CultureTriggerAbsenceResolution) -> None:
    _SNAPSHOT_CACHE[cache_key] = res
    _SNAPSHOT_CACHE.move_to_end(cache_key)
    while len(_SNAPSHOT_CACHE) > _MAX_CACHE_ENTRIES:
        _SNAPSHOT_CACHE.popitem(last=False)


def is_verified_culture_absence(
    *,
    snapshot: Luxian0609EvidenceSnapshot | None,
    materials: Luxian0609EvidenceMaterialStore | None,
) -> bool:
    """同步护栏查询（供 automatic_material_scope.py 与 native_exam_lab_execution.py 调用）。

    严禁空表直接判不适用：仅当本次冻结快照已完成受控方案 B 核验并确认无培养且无完整性风险时返回 True。
    """
    if snapshot is None or materials is None:
        return False
    if materials.snapshot_hash != snapshot.snapshot_hash:
        return False
    candidates = assess_culture_trigger_candidates(snapshot=snapshot, materials=materials)
    if candidates.hard_blocked or candidates.integrity_risk_sources or candidates.has_truncated_narrative:
        return False
    cache_key = _build_cache_key(snapshot=snapshot, candidates=candidates)
    if cache_key is None:
        return False
    cached = _SNAPSHOT_CACHE.get(cache_key)
    if cached is not None:
        _SNAPSHOT_CACHE.move_to_end(cache_key)
        return bool(cached.confirmed_absent)
    return False


async def _execute_uncached(
    *,
    candidates: CultureTriggerCandidates,
    llm_client: Any,
) -> tuple[CultureTriggerAbsenceResolution, bool]:
    doc_count = len(candidates.narrative_docs)
    raw_total_chars = sum(len(d.excerpt) for d in candidates.narrative_docs)
    meta: dict[str, Any] = {
        "hard_blocked": candidates.hard_blocked,
        "block_reason": candidates.block_reason,
        "integrity_risk_sources": candidates.integrity_risk_sources,
        "integrity_risk_reasons": candidates.integrity_risk_reasons,
        "has_truncated_narrative": candidates.has_truncated_narrative,
    }
    if candidates.hard_blocked:
        has_risk = bool(candidates.integrity_risk_sources or candidates.has_truncated_narrative)
        return (
            CultureTriggerAbsenceResolution(
                confirmed_absent=False,
                candidate_doc_count=doc_count,
                raw_total_chars=raw_total_chars,
                uncovered_doc_count=doc_count,
                uncovered_chars=raw_total_chars,
                **meta,
            ),
            not has_risk,
        )
    if llm_client is None or not callable(getattr(llm_client, "generate", None)):
        return (
            CultureTriggerAbsenceResolution(
                confirmed_absent=False,
                candidate_doc_count=doc_count,
                raw_total_chars=raw_total_chars,
                uncovered_doc_count=doc_count,
                uncovered_chars=raw_total_chars,
                **meta,
            ),
            False,
        )

    batches = _build_batches(candidates.narrative_docs)
    chunk_total = len(batches)
    if not batches or chunk_total > _MAX_CONTROLLED_CHUNKS:
        return (
            CultureTriggerAbsenceResolution(
                confirmed_absent=False,
                candidate_doc_count=doc_count,
                raw_total_chars=raw_total_chars,
                chunk_count=chunk_total,
                uncovered_doc_count=doc_count,
                uncovered_chars=raw_total_chars,
                **meta,
            ),
            False,
        )

    llm_calls = p_tok = c_tok = t_tok = 0
    api_t = 0.0
    sent_chars = 0
    covered_raw_chars = 0
    completed_docs: set[int] = set()
    first_quote = ""
    first_table = ""
    any_verified_quote = False

    for idx, batch in enumerate(batches, start=1):
        prompt = _build_prompt(batch, chunk_index=idx, chunk_total=chunk_total)
        options = structured_output_kwargs(llm_client)
        if supports_strict_json_schema(llm_client):
            options["response_format"] = _response_format([seg.slot_id for seg in batch])

        probe_verdict = client_probe(
            llm_client,
            prompt,
            max_completion_tokens=_MAX_COMPLETION_TOKENS,
            **options,
        )
        if probe_verdict is not None and probe_verdict.status != "ACCEPT":
            if probe_verdict.status == "OVER_BUDGET":
                return (
                    CultureTriggerAbsenceResolution(
                        confirmed_absent=False,
                        used_llm=llm_calls > 0,
                        llm_call_count=llm_calls,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=t_tok,
                        api_time=api_t,
                        candidate_doc_count=doc_count,
                        processed_doc_count=len(completed_docs),
                        raw_total_chars=raw_total_chars,
                        sent_total_chars=sent_chars,
                        chunk_count=chunk_total,
                        uncovered_doc_count=max(0, doc_count - len(completed_docs)),
                        uncovered_chars=max(0, raw_total_chars - covered_raw_chars),
                        **meta,
                    ),
                    False,
                )
            raise BudgetError(probe_verdict)

        started = perf_counter()
        budget_errors: list[Any] = []
        response: Any = None
        call_failed = False
        with budget_rule_scope(budget_errors.append):
            try:
                response = await llm_client.generate(
                    prompt,
                    max_completion_tokens=_MAX_COMPLETION_TOKENS,
                    allow_length_retry=False,
                    **options,
                )
            except Exception as error:  # noqa: BLE001
                if is_luxian_0609_privacy_block(error) or is_budget_error(error):
                    raise
                logger.warning("culture_trigger_absence llm chunk %d/%d failed", idx, chunk_total)
                call_failed = True

        elapsed = perf_counter() - started
        if budget_errors or call_failed:
            if not budget_errors or getattr(budget_errors[0], "request_started", False):
                llm_calls += 1
            api_t += elapsed
            return (
                CultureTriggerAbsenceResolution(
                    confirmed_absent=False,
                    used_llm=True,
                    llm_call_count=llm_calls,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=t_tok,
                    api_time=api_t,
                    candidate_doc_count=doc_count,
                    processed_doc_count=len(completed_docs),
                    raw_total_chars=raw_total_chars,
                    sent_total_chars=sent_chars,
                    chunk_count=chunk_total,
                    uncovered_doc_count=max(0, doc_count - len(completed_docs)),
                    uncovered_chars=max(0, raw_total_chars - covered_raw_chars),
                    **meta,
                ),
                False,
            )

        llm_calls += 1
        if isinstance(response, Mapping):
            try:
                up, uc, ut, rt = _model_usage(response)
                p_tok += up
                c_tok += uc
                t_tok += ut
                api_t += rt if rt else elapsed
            except Exception:
                api_t += elapsed
        else:
            api_t += elapsed

        raw_text = _extract_response_text(response)
        payload = _parse_json_object(raw_text) if isinstance(raw_text, str) else None
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            return (
                CultureTriggerAbsenceResolution(
                    confirmed_absent=False,
                    used_llm=True,
                    llm_call_count=llm_calls,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=t_tok,
                    api_time=api_t,
                    candidate_doc_count=doc_count,
                    processed_doc_count=len(completed_docs),
                    raw_total_chars=raw_total_chars,
                    sent_total_chars=sent_chars,
                    chunk_count=chunk_total,
                    uncovered_doc_count=max(0, doc_count - len(completed_docs)),
                    uncovered_chars=max(0, raw_total_chars - covered_raw_chars),
                    **meta,
                ),
                False,
            )

        status = payload.get("status")
        doc_id = payload.get("doc_id")
        quote = payload.get("evidence_quote")
        seg_by_slot = {seg.slot_id: seg for seg in batch}
        if status not in _VERDICT_STATUSES:
            return (
                CultureTriggerAbsenceResolution(
                    confirmed_absent=False,
                    used_llm=True,
                    llm_call_count=llm_calls,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=t_tok,
                    api_time=api_t,
                    candidate_doc_count=doc_count,
                    processed_doc_count=len(completed_docs),
                    raw_total_chars=raw_total_chars,
                    sent_total_chars=sent_chars,
                    chunk_count=chunk_total,
                    uncovered_doc_count=max(0, doc_count - len(completed_docs)),
                    uncovered_chars=max(0, raw_total_chars - covered_raw_chars),
                    **meta,
                ),
                False,
            )

        sent_chars += sum(len(seg.redacted_text) for seg in batch)
        covered_raw_chars = min(raw_total_chars, covered_raw_chars + sum(seg.raw_covered_chars for seg in batch))
        for seg in batch:
            if seg.is_last_segment_of_doc:
                completed_docs.add(seg.doc_index)

        if status == "culture_performed_or_sent":
            # 发现本次住院培养反证：立即早停，禁止判不适用（可安全缓存该确定性反证）
            return (
                CultureTriggerAbsenceResolution(
                    confirmed_absent=False,
                    used_llm=True,
                    llm_call_count=llm_calls,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=t_tok,
                    api_time=api_t,
                    candidate_doc_count=doc_count,
                    processed_doc_count=len(completed_docs),
                    raw_total_chars=raw_total_chars,
                    sent_total_chars=sent_chars,
                    chunk_count=chunk_total,
                    uncovered_doc_count=max(0, doc_count - len(completed_docs)),
                    uncovered_chars=max(0, raw_total_chars - covered_raw_chars),
                    **meta,
                ),
                True,
            )

        if status == "unknown_or_conflict":
            return (
                CultureTriggerAbsenceResolution(
                    confirmed_absent=False,
                    used_llm=True,
                    llm_call_count=llm_calls,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=t_tok,
                    api_time=api_t,
                    candidate_doc_count=doc_count,
                    processed_doc_count=len(completed_docs),
                    raw_total_chars=raw_total_chars,
                    sent_total_chars=sent_chars,
                    chunk_count=chunk_total,
                    uncovered_doc_count=max(0, doc_count - len(completed_docs)),
                    uncovered_chars=max(0, raw_total_chars - covered_raw_chars),
                    **meta,
                ),
                False,
            )

        # status == "confirmed_no_culture": 必须提供逐字命中的原文支撑引文
        seg = seg_by_slot.get(doc_id) if isinstance(doc_id, str) else None
        if seg is None or not isinstance(quote, str) or not _quote_grounded_in_segment(
            quote, sent_text=seg.redacted_text, raw_text=seg.raw_text
        ):
            return (
                CultureTriggerAbsenceResolution(
                    confirmed_absent=False,
                    used_llm=True,
                    llm_call_count=llm_calls,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=t_tok,
                    api_time=api_t,
                    candidate_doc_count=doc_count,
                    processed_doc_count=len(completed_docs),
                    raw_total_chars=raw_total_chars,
                    sent_total_chars=sent_chars,
                    chunk_count=chunk_total,
                    uncovered_doc_count=max(0, doc_count - len(completed_docs)),
                    uncovered_chars=max(0, raw_total_chars - covered_raw_chars),
                    **meta,
                ),
                False,
            )

        if not any_verified_quote:
            first_quote = quote
            first_table = seg.source_table
            any_verified_quote = True

    uncovered_docs = max(0, doc_count - len(completed_docs))
    uncovered_chars = max(0, raw_total_chars - covered_raw_chars)
    if uncovered_docs > 0 or uncovered_chars > 0 or not any_verified_quote:
        return (
            CultureTriggerAbsenceResolution(
                confirmed_absent=False,
                used_llm=True,
                llm_call_count=llm_calls,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=t_tok,
                api_time=api_t,
                candidate_doc_count=doc_count,
                processed_doc_count=len(completed_docs),
                raw_total_chars=raw_total_chars,
                sent_total_chars=sent_chars,
                chunk_count=chunk_total,
                uncovered_doc_count=uncovered_docs,
                uncovered_chars=uncovered_chars,
                narrative_quote=first_quote,
                narrative_source_table=first_table,
                narrative_quote_verified=any_verified_quote,
                **meta,
            ),
            False,
        )

    return (
        CultureTriggerAbsenceResolution(
            confirmed_absent=True,
            used_llm=True,
            llm_call_count=llm_calls,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            api_time=api_t,
            candidate_doc_count=doc_count,
            processed_doc_count=len(completed_docs),
            raw_total_chars=raw_total_chars,
            sent_total_chars=sent_chars,
            chunk_count=chunk_total,
            uncovered_doc_count=0,
            uncovered_chars=0,
            narrative_quote=first_quote,
            narrative_source_table=first_table,
            narrative_quote_verified=True,
            **meta,
        ),
        True,
    )


def _cached_reuse_copy(
    res: CultureTriggerAbsenceResolution, *, cache_stored: bool = True,
) -> CultureTriggerAbsenceResolution:
    return replace(
        res,
        llm_call_count=0,
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        api_time=0.0,
        from_cache=True,
        cache_stored=cache_stored,
    )


async def resolve_culture_trigger_absence(
    *,
    snapshot: Luxian0609EvidenceSnapshot | None,
    materials: Luxian0609EvidenceMaterialStore | None,
    llm_client: Any,
    rule_id: str | None = None,
) -> CultureTriggerAbsenceResolution:
    """异步执行零培养正向排除（仅限 06-03-02/03/04；同快照并发去重共享，绝不放行 05-01-04）。"""
    if rule_id is not None and rule_id not in ALLOWED_CULTURE_ABSENCE_RULE_IDS:
        return CultureTriggerAbsenceResolution(
            confirmed_absent=False,
            hard_blocked=True,
            block_reason="rule_not_allowed_for_culture_absence",
        )

    candidates = assess_culture_trigger_candidates(snapshot=snapshot, materials=materials)
    cache_key = (
        _build_cache_key(snapshot=snapshot, candidates=candidates)
        if snapshot is not None and materials is not None and materials.snapshot_hash == snapshot.snapshot_hash
        else None
    )

    if cache_key is not None:
        cached = _SNAPSHOT_CACHE.get(cache_key)
        if cached is not None:
            _SNAPSHOT_CACHE.move_to_end(cache_key)
            record_logical_request(TELEMETRY_DOMAIN)
            record_consumed(TELEMETRY_DOMAIN)
            record_reuse_hit(TELEMETRY_DOMAIN)
            return _cached_reuse_copy(cached)

        loop_key = (id(asyncio.get_running_loop()), cache_key)
        inflight = _INFLIGHT.get(loop_key)
        if inflight is not None:
            res, cacheable = await asyncio.shield(inflight)
            record_logical_request(TELEMETRY_DOMAIN)
            if cacheable:
                record_consumed(TELEMETRY_DOMAIN)
                record_reuse_hit(TELEMETRY_DOMAIN)
            return _cached_reuse_copy(res, cache_stored=cacheable)

        fut: asyncio.Future[tuple[CultureTriggerAbsenceResolution, bool]] = (
            asyncio.get_running_loop().create_future()
        )
        _INFLIGHT[loop_key] = fut
        try:
            res, cacheable = await _execute_uncached(candidates=candidates, llm_client=llm_client)
            record_logical_request(TELEMETRY_DOMAIN)
            if res.llm_call_count > 0:
                record_actual_llm_calls(TELEMETRY_DOMAIN, res.llm_call_count)
            if cacheable:
                res = replace(res, cache_stored=True)
                _store_cache(cache_key, res)
                record_generated(TELEMETRY_DOMAIN)
                record_consumed(TELEMETRY_DOMAIN)
            if not fut.done():
                fut.set_result((res, cacheable))
            return res
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()
            raise
        finally:
            if _INFLIGHT.get(loop_key) is fut:
                _INFLIGHT.pop(loop_key, None)

    res, _ = await _execute_uncached(candidates=candidates, llm_client=llm_client)
    return res


def collect_culture_affirmative_refs(
    snapshot: Luxian0609EvidenceSnapshot | None,
    materials: Luxian0609EvidenceMaterialStore | None,
    *,
    rule_id: str | None = None,
) -> tuple[str, ...]:
    """收集当前规则允许来源内合法的非空住院中后期病程/出院记录引用，供零培养不适用回执绑定。"""
    if snapshot is None or materials is None or materials.snapshot_hash != snapshot.snapshot_hash:
        return ()
    allowed: frozenset[str] | None = None
    if rule_id:
        from . import source_registry
        allowed = source_registry.allowed_source_keys(rule_id)
    obs_by_key = {item.source_key: item for item in snapshot.observations}
    doc_ref_set = frozenset(snapshot.document_refs)
    collected: list[str] = []
    for table_name, fields in _MID_LATE_NARRATIVE_TABLES:
        if allowed is not None and table_name not in allowed:
            continue
        obs = obs_by_key.get(table_name)
        if (
            obs is None
            or obs.query_state is not QueryStatus.AVAILABLE
            or obs.completeness is not SourceCompleteness.COMPLETE
            or not obs.record_count
            or not materials.has_source(table_name)
        ):
            continue
        scope = materials.scope(table_name) if hasattr(materials, "scope") else None
        if isinstance(scope, Mapping) and scope.get("status") not in {"available", "body_empty"}:
            continue
        try:
            doc_rows = materials.document_rows(table_name, snapshot=snapshot)
        except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError, ValueError):
            continue
        for ref, row in doc_rows:
            if ref not in doc_ref_set or ref in collected:
                continue
            if document_validity_issue(row) or document_content_integrity_issue(row):
                continue
            if not any(_clean_text(row.get(f)) for f in fields):
                continue
            collected.append(ref)
            if len(collected) >= 16:
                return tuple(collected)
        if collected:
            break
    return tuple(collected)
