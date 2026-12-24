"""LX0609 手术规则族共用的已实施手术适用性解析器。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

from .positive_evidence_admission import (
    document_content_integrity_issue,
    document_validity_issue,
    row_has_substantive_clinical_fields,
)
from .evidence_material import (
    EvidenceMaterialReadCache,
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot, SourceCompleteness
from .fact_schema import Assertion, EventStatus
from .source_evidence_reader import (
    has_qualified_traditional_surgery_row,
    has_trusted_performed_surgery,
    parse_strict_performed_time,
)
from .source_manifest import QueryStatus
from .surgery_procedure_catalog import (
    SurgeryProcedureClassification,
    classify_surgery_row,
    effective_surgery_level,
)


@dataclass(frozen=True)
class SurgeryApplicability:
    state: str
    reason_code: str
    procedure_kind: str
    effective_level: str = ""
    level_source: str = ""
    procedure_code: str = ""
    procedure_name: str = ""
    evidence_refs: tuple[str, ...] = ()

    @property
    def is_performed_surgery(self) -> bool:
        return self.state == "applicable" and self.procedure_kind == "surgery"


def _rows(
    materials: Luxian0609EvidenceMaterialStore | None,
    source_key: str,
) -> tuple[Mapping[str, object], ...] | None:
    if materials is None:
        return None
    try:
        return tuple(materials.rows(source_key))
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return None


def _best_classification(
    rows: Sequence[Mapping[str, object]],
) -> SurgeryProcedureClassification | None:
    matched = [item for row in rows if (item := classify_surgery_row(row)) is not None]
    if not matched:
        return None
    levels = {"一级": 1, "二级": 2, "三级": 3, "四级": 4}
    return max(
        matched,
        key=lambda item: (
            item.is_surgery,
            levels.get(item.effective_level, 0),
            item.source == "hospital_performance",
        ),
    )


def surgery_document_issues(
    rows: Sequence[Mapping[str, object]], *, require_body: bool = False,
) -> tuple[str, ...]:
    """保留逐篇的身份和有效性问题，避免一份作废文书抹去另一台手术的确定缺陷。"""
    ids = tuple(str(row.get("document_id") or "").strip() for row in rows)
    counts = Counter(ids)

    def issue(row: Mapping[str, object], document_id: str) -> str:
        if not document_id:
            return "required_field_missing"
        if counts[document_id] > 1:
            return "association_failed"
        if document_validity_issue(row):
            return "positive_assertion_not_explicit"
        if require_body:
            if document_content_integrity_issue(row):
                return "source_truncated"
            if not row_has_substantive_clinical_fields(row, ("record_content",)):
                return "required_field_missing"
        return ""

    return tuple(issue(row, document_id) for row, document_id in zip(rows, ids))


def surgery_document_issue_detail(
    rows: Sequence[Mapping[str, object]], *, require_body: bool = False,
) -> tuple[str, str]:
    """拆分文书身份缺失、正文为空与其他有效性问题，返回 (reason_code, detail_kind)。"""
    if not rows:
        return "source_empty", "source_empty"
    ids = tuple(str(row.get("document_id") or "").strip() for row in rows)
    counts = Counter(ids)
    for row, document_id in zip(rows, ids):
        if not document_id:
            return "required_field_missing", "document_id_missing"
        if counts[document_id] > 1:
            return "association_failed", "duplicate_document_id"
        if document_validity_issue(row):
            return "positive_assertion_not_explicit", "document_invalid"
        if require_body:
            if document_content_integrity_issue(row):
                return "source_truncated", "body_truncated"
            if not row_has_substantive_clinical_fields(row, ("record_content",)):
                return "required_field_missing", "body_empty"
    return "", ""


def surgery_document_issue(rows: Sequence[Mapping[str, object]], *, require_body: bool = False) -> str:
    return surgery_document_issue_detail(rows, require_body=require_body)[0]


def conflicting_surgery_keys(reference: Mapping[str, object], candidate: Mapping[str, object]) -> bool:
    """不同文书的 document_id 无须相等，已有同名的台次键冲突则不能按时间强配。"""
    for key in ("surgery_id", "application_id", "anesthesia_id"):
        left, right = (str(item.get(key) or "").strip() for item in (reference, candidate))
        if left and right and left != right:
            return True
    return False


def surgery_performance_issue(row: Mapping[str, object]) -> str:
    """只在实际手术记录上解析实施时点，医嘱、等级、麻醉方法单独均不证明已实施。"""
    classification = classify_surgery_row(row)
    if classification is not None and not classification.is_surgery:
        return "applicability_source_gap"
    boundaries = []
    for boundary in ("begin", "end"):
        times = {
            parse_strict_performed_time(value)
            for key in (f"surgery_{boundary}_time", f"surgery_{boundary}_datetime")
            if (value := row.get(key)) is not None and str(value).strip()
        }
        if None in times:
            return "authoritative_time_missing"
        if len(times) > 1:
            return "authoritative_time_conflict"
        boundaries.append(next(iter(times), None))
    begin, end = boundaries
    if begin is None and end is None:
        return "authoritative_time_missing"
    if begin is not None and end is not None and begin > end:
        return "authoritative_time_conflict"
    return ""


def _performed_rows(
    *, source_key: str, rows: Sequence[Mapping[str, object]]
) -> tuple[Mapping[str, object], ...]:
    result: list[Mapping[str, object]] = []
    for row in rows:
        performed = has_trusted_performed_surgery(source_key=source_key, row=row)
        if source_key == "mr_surgery" and not performed:
            performed = any(
                isinstance(value, str)
                and bool(value.strip())
                and _is_iso_datetime(value)
                for value in (
                    row.get("surgery_begin_datetime"),
                    row.get("surgery_end_datetime"),
                )
            )
        if not performed:
            continue
        if source_key == "mr_surgery" and not has_qualified_traditional_surgery_row(row):
            continue
        if source_key == "surgery_record":
            classification = classify_surgery_row(row)
            if classification is not None and not classification.is_surgery:
                continue
        result.append(row)
    return tuple(result)


def performed_surgery_rows(
    *, source_key: str, rows: Sequence[Mapping[str, object]]
) -> tuple[Mapping[str, object], ...]:
    """返回本解析器认定为已实施手术的行，供执行器定位触发文书。"""

    return _performed_rows(source_key=source_key, rows=rows)


def _is_iso_datetime(value: str) -> bool:
    try:
        datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def resolve_surgery_applicability(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore | None = None,
    source_keys: tuple[str, ...] = ("surgery_record",),
    material_cache: EvidenceMaterialReadCache | None = None,
    observed_material: bool = False,
) -> SurgeryApplicability:
    """统一判断当前就诊是否存在已实施手术。

    肯定事实可以由一个可信来源独立证明；否定结论必须建立在来源完整且
    没有已实施手术的基础上。非手术操作即使有四级原始等级也不会触发。
    """

    if not isinstance(snapshot, Luxian0609EvidenceSnapshot):
        raise TypeError("snapshot must be Luxian0609EvidenceSnapshot")
    if materials is not None and materials.snapshot_hash != snapshot.snapshot_hash:
        raise ValueError("surgery applicability requires one evidence session")
    if material_cache is not None:
        if not isinstance(material_cache, EvidenceMaterialReadCache):
            raise TypeError("material_cache must be EvidenceMaterialReadCache")
        if material_cache.snapshot_hash != snapshot.snapshot_hash:
            raise ValueError("surgery applicability requires one evidence session")
        if materials is not None and material_cache.materials is not materials:
            raise ValueError("surgery applicability requires one evidence session")

    if (
        not source_keys
        or len(source_keys) != len(set(source_keys))
        or not set(source_keys).issubset({"surgery_record"})
    ):
        raise ValueError("unsupported surgery applicability source scope")
    observations = {
        item.source_key: item
        for item in snapshot.observations
        if item.source_key in source_keys
    }
    refs = tuple(
        sorted(item.snapshot_ref.removeprefix("sha256:") for item in observations.values())
    )

    def _source_rows_for(key: str) -> tuple[Mapping[str, object], ...] | None:
        if material_cache is not None:
            cached_rows, cached_error = material_cache.rows_with_error(key)
            return None if cached_error else cached_rows
        return _rows(materials, key)

    rows_by_source = {key: _source_rows_for(key) for key in source_keys}

    if observed_material and materials is not None:
        # 快照聚合实施事实仅表明来源含时间，不能覆盖原始行的身份和时点冲突。
        rows = rows_by_source["surgery_record"]
        if rows is None:
            observation = observations.get("surgery_record")
            if observation and observation.query_state is QueryStatus.ERROR:
                return SurgeryApplicability("technical_error", "source_query_error", "unknown", evidence_refs=refs)
            truncated = observation and observation.completeness is SourceCompleteness.TRUNCATED
            return SurgeryApplicability(
                "data_gap", "source_truncated" if truncated else "source_unavailable", "unknown", evidence_refs=refs
            )
        from .perioperative_trigger_absence import is_verified_non_surgical_visit
        issue = "" if not rows and is_verified_non_surgical_visit(snapshot, materials) else surgery_document_issue(rows)
        if not issue:
            issue = next((reason for row in rows if (reason := surgery_performance_issue(row))), "")
        if issue:
            return SurgeryApplicability("data_gap", issue, "unknown", evidence_refs=refs)

    performed_rows: list[Mapping[str, object]] = []
    for source_key, rows in rows_by_source.items():
        if rows is not None:
            performed_rows.extend(_performed_rows(source_key=source_key, rows=rows))

    # 原始记录的严格时间可产生通用实施事实；若同一文书已被院内目录
    # 明确认定为非手术操作，该事实不能反过来绕过原行的目录分类。
    non_surgical_documents = {
        (source_key, str(row["document_id"]))
        for source_key, rows in rows_by_source.items()
        for row in (rows or ())
        if row.get("document_id")
        and (classification := classify_surgery_row(row)) is not None
        and not classification.is_surgery
    }
    non_surgical_source_hashes = {
        (source_key, observations[source_key].snapshot_ref.removeprefix("sha256:"))
        for source_key, rows in rows_by_source.items()
        if rows and source_key in observations
        and observations[source_key].query_state is QueryStatus.AVAILABLE
        and observations[source_key].completeness is SourceCompleteness.COMPLETE
        and all(
            (classification := classify_surgery_row(row)) is not None
            and not classification.is_surgery
            for row in rows
        )
    }
    performed_facts = tuple(
        fact
        for fact in snapshot.facts
        if fact.fact_type == "current_visit_surgery_confirmed"
        and fact.assertion is Assertion.AFFIRMED
        and fact.event_status is EventStatus.PERFORMED
        and fact.source_key in source_keys
        and (fact.source_key, fact.source_document_id) not in non_surgical_documents
        and not (
            not fact.source_document_id
            and fact.extractor_version == "snapshot-provider-surgery-record-v1"
            and (fact.source_key, fact.source_snapshot_hash) in non_surgical_source_hashes
        )
    )
    if performed_rows or performed_facts:
        classification = _best_classification(performed_rows)
        fallback_level = max(
            (effective_surgery_level(row) for row in performed_rows),
            key=lambda value: {"一级": 1, "二级": 2, "三级": 3, "四级": 4}.get(
                value, 0
            ),
            default="",
        )
        return SurgeryApplicability(
            state="applicable",
            reason_code="performed_surgery_confirmed",
            procedure_kind="surgery",
            effective_level=(
                classification.effective_level
                if classification and classification.effective_level
                else fallback_level
            ),
            level_source=(
                classification.source
                if classification and classification.effective_level
                else "structured_field"
                if fallback_level
                else ""
            ),
            procedure_code=classification.code if classification else "",
            procedure_name=classification.name if classification else "",
            evidence_refs=tuple(sorted({*refs, *(fact.fact_id for fact in performed_facts)})),
        )

    if any(item.query_state is QueryStatus.ERROR for item in observations.values()):
        return SurgeryApplicability(
            "technical_error", "source_query_error", "unknown", evidence_refs=refs
        )
    if set(observations) != set(source_keys):
        return SurgeryApplicability(
            "data_gap", "applicability_source_gap", "unknown", evidence_refs=refs
        )
    if any(
        item.query_state is QueryStatus.UNAVAILABLE
        or item.completeness is SourceCompleteness.UNPROVEN
        for item in observations.values()
    ):
        return SurgeryApplicability(
            "data_gap", "source_unavailable", "unknown", evidence_refs=refs
        )
    if any(item.completeness is SourceCompleteness.TRUNCATED for item in observations.values()):
        return SurgeryApplicability(
            "data_gap", "source_truncated", "unknown", evidence_refs=refs
        )

    all_rows = tuple(row for rows in rows_by_source.values() for row in (rows or ()))
    classifications = tuple(
        item for row in all_rows if (item := classify_surgery_row(row)) is not None
    )
    if classifications and all(not item.is_surgery for item in classifications):
        return SurgeryApplicability(
            "not_applicable",
            "performed_event_absent",
            "non_surgical_operation",
            evidence_refs=refs,
        )
    if all(item.query_state is QueryStatus.EMPTY for item in observations.values()):
        return SurgeryApplicability(
            "not_applicable", "performed_event_absent", "none", evidence_refs=refs
        )
    if all(rows is not None for rows in rows_by_source.values()) and not all_rows:
        return SurgeryApplicability(
            "not_applicable", "performed_event_absent", "none", evidence_refs=refs
        )
    return SurgeryApplicability(
        "data_gap", "authoritative_time_missing", "unknown", evidence_refs=refs
    )


__all__ = [
    "SurgeryApplicability",
    "performed_surgery_rows",
    "resolve_surgery_applicability",
]
