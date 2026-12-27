"""LX0609 出院规则族执行模块（08-01-01 / 08-01-02 / 08-01-03 / 08-01-05 / 08-02-01 / 08-02-02）。

从 `native_extended_document_execution.py` 拆出，围绕同一出院时间、死亡排他门控、
出院记录/带药/诊疗经过/出院前病程与同意出院规则独立执行，不反向依赖总调度模块。
"""

from __future__ import annotations

from app.services.material_review import (
    material_review_active,
    predischarge_approval_candidates_read,
    submitted_sample_has_sources,
)

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from ...automatic_material_scope import (
    _automatic_material_active,
    bound_scope,
    source_scope,
    source_scope_can_judge_absence_defect,
    source_scope_coverage_sufficient,
    source_scope_query_readable_or_unconfirmed_empty,
)
from ..affirmative_applicability_evidence import (
    is_empty_template_discharge_order,
    AffirmativeDeathExclusionCheck,
    _discharge_row_conflicts_with_death,
    evaluate_affirmative_death_exclusion,
)
from ..positive_evidence_admission import (
    document_content_integrity_issue,
    document_validity_issue,
    is_discharge_course_empty_or_template_shell,
)
from ..course_body_fact_extraction import (
    CourseBodyExtraction,
    extract_course_body_facts,
)
from ..decision_model import RuleDecision
from ..evidence_material import (
    EvidenceMaterialReadCache,
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from ..evidence_snapshot import Luxian0609EvidenceSnapshot, SourceCompleteness
from ..phase_scope import build_luxian_0609_pending_definition_result
from ..structured_field_conflict import structured_narrative_conflict
from .discharge_approval_extraction import (
    DischargeApprovalInput,
    extract_discharge_approval,
)
from .discharge_course import (
    PredischargeCourseOutcome,
    _has_course_body,
    evaluate_predischarge_course_presence,
)
from .discharge_course_content import evaluate_discharge_course_content
from .discharge_documentation import (
    discharge_narrative_issue,
    evaluate_discharge_documentation_timeliness,
)
from .discharge_fallback_semantics import (
    verify_death_discharge_row_consistency,
    verify_discharge_order_no_medications,
)
from .discharge_medication_details import (
    REQUIRED_GROUPS as _DISCHARGE_MEDICATION_REQUIRED_GROUPS,
    medication_assessment,
)
from .discharge_medication_extraction import PROTOCOL_ATTEMPTS, Extraction, extract_discharge_medications, medication_name_mentions
from .discharge_medication_identity import (
    SAFE_MEDICATION_IDENTITY_SUFFIX,
    medication_identity_matches,
    medication_name_without_annotation,
)
from .family_runtime import (
    BLOCKING_DISCHARGE_HORIZON_ERRORS,
    ExtendedDocumentFamilyOutcome,
    build_extended_decision,
    course_body_candidate_inputs,
    death_context,
    discharge_time_with_source,
    fact_refs,
    is_ghost_death_row,
    parse_hospital_datetime,
    resolve_horizon_rows,
    row_text,
    source_rows,
)
from .rule_076 import death_times_from_body
from .shared import (
    _clean,
    _parse_datetime,
    _row_time,
    expected_068_window_dates,
    has_substantive_course_body_068,
    resolve_predischarge_course_evaluation_time_068,
)

DISCHARGE_PENDING_DEFINITION_RULE_IDS = ("LX0609-08-01-03",)
DISCHARGE_RULE_IDS = (
    "LX0609-08-01-01",
    "LX0609-08-01-02",
    "LX0609-08-01-03",
    "LX0609-08-01-05",
    "LX0609-08-02-01",
    "LX0609-08-02-02",
)
_ORDINARY_DISCHARGE_RULE_IDS = frozenset(
    {"LX0609-08-01-01", "LX0609-08-02-01", "LX0609-08-02-02"}
)

_DISCHARGE_MEDICATION_SIGNAL_PATTERN = re.compile(
    r"(?:药品|药物|用药|服药|服用|口服|停药|带药|注射|静滴|静脉滴注|"
    r"外用|外涂|涂抹|吸入|滴眼|滴耳|滴鼻|含服|舌下|肛塞|"
    r"(?<![a-z])(?:po|sc|ih|im|iv|ivgtt)(?![a-z])|"
    r"(?:\d+(?:\.\d+)?|[半一二两三四五六七八九十]+)\s*(?:mg|μg|ug|ml|g|单位|片|粒|袋|支|丸|滴)(?![a-z]))",
    re.IGNORECASE,
)
_DISCHARGE_MEDICATION_HEADING_PREFIX_PATTERN = re.compile(
    r"^(?:\d+[、.．]\s*)?(?:出院(?:带药|用药|医嘱|指导|处方)|带药情况)\s*[:：]\s*"
)
_EXPLICIT_NO_DISCHARGE_MEDICATION_BODY_PATTERN = re.compile(
    r"^(?:\d+[、.．]\s*)?"
    r"(?:患者|家属)?(?:明确|已|暂)?(?:未开(?:具)?|无|不用|无需|不需(?:要)?|拒绝)(?:出院)?(?:带药|用药)$"
)
_EXPLICIT_NO_DISCHARGE_MEDICATION_SHORT_AFTER_HEADING_PATTERN = re.compile(
    r"^(?:无|未开(?:具)?|拒绝|暂无需)$"
)


def _is_explicit_no_discharge_medication_text(text: str) -> bool:
    """识别整句明确的“无出院带药/患者拒绝出院带药”表述；支持段落标题前缀并拒绝双重否定或注意事项句。"""
    clauses = tuple(
        stripped
        for raw in re.split(r"[。；;！!\n，,]", text)
        if (stripped := raw.strip())
    )
    meaningful_clauses: list[tuple[str, bool]] = []
    for clause in clauses:
        heading_match = _DISCHARGE_MEDICATION_HEADING_PREFIX_PATTERN.match(clause)
        if heading_match:
            body = clause[heading_match.end() :].strip()
            if not body:
                continue
            meaningful_clauses.append((body, True))
        elif _DISCHARGE_MEDICATION_SIGNAL_PATTERN.search(clause):
            meaningful_clauses.append((clause, False))
    if not meaningful_clauses:
        return False
    return all(
        bool(_EXPLICIT_NO_DISCHARGE_MEDICATION_BODY_PATTERN.fullmatch(body))
        or (has_heading and bool(_EXPLICIT_NO_DISCHARGE_MEDICATION_SHORT_AFTER_HEADING_PATTERN.fullmatch(body)))
        for body, has_heading in meaningful_clauses
    )
# 院方口径（2026-10-10）：片剂、胶囊、糖浆（及名称已写明口服的制剂）未写给药途径时按剂型
# 默认口服；2026-10-20 用户确认口服颗粒剂沿用该口径，外用、冲洗等用途不推定。
_ORAL_DOSAGE_FORM_PATTERN = re.compile(r"(?:片|胶囊|糖浆|口服液|口服溶液|颗粒)")
_NON_ORAL_TABLET_PATTERN = re.compile(r"(?:舌下片|含片|阴道片|泡腾片|贴片)")
_NON_ORAL_GRANULE_PATTERN = re.compile(
    r"(?:外用|外洗|冲洗|含漱|漱口|灌肠|阴道|直肠|外敷|湿敷)"
)


def _selected_course_document_refs(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    selected_document_ids: Sequence[tuple[str, str]],
) -> tuple[str, ...]:
    """把已参与 067/068 判定的病程行绑定为同快照逐行引用。

    该函数只把执行器已经选择的 ``(source_key, document_id)`` 映射到材料仓的真实
    document ref；不按日期、标题或正文重新选择文书。无法定位时宁可不投影，
    不能回退成整个来源 observation 或把内部 document_id 写进展示事实。
    """

    refs: list[str] = []
    try:
        for source_key, document_id in selected_document_ids:
            if source_key not in {"daily_course_record", "senior_course_record"}:
                return ()
            document_id = _clean(document_id)
            if not document_id:
                return ()
            matched = tuple(
                reference
                for reference, row in materials.document_rows(
                    source_key,
                    snapshot=snapshot,
                )
                if _clean(row.get("document_id") or row.get("id")) == document_id
            )
            # document_id 在同一来源中必须唯一。多个同名 ID 无法证明哪一行是
            # 执行器实际选中的病程，不能把它们全部当作客户证据。
            if len(matched) != 1:
                return ()
            refs.append(matched[0])
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return ()
    return tuple(dict.fromkeys(refs))


def _selected_course_or_consumed_source_refs(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    selected_document_refs: Sequence[str],
    consumed_source_keys: Sequence[str],
) -> tuple[str, ...]:
    """优先精确文书引用；不可定位时只保留已消费的来源快照引用。"""

    if selected_document_refs:
        return tuple(dict.fromkeys(selected_document_refs))
    return fact_refs(snapshot, consumed_source_keys)


def _predischarge_material(
    daily: Sequence[Mapping[str, Any]],
    senior: Sequence[Mapping[str, Any]],
) -> tuple[tuple[Mapping[str, Any], ...], tuple[Mapping[str, Any], ...], str]:
    """保留原行，只去重同文书、同时间、同正文的重复投影。优先保留查房来源。"""
    seen: set[tuple[str, datetime | None, str]] = set()
    error = ""

    def eligible(rows: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
        nonlocal error
        # 同源同号冲突必须先于日期筛选处理，否则窗口外的另一个版本会被静默丢弃。
        # 两类来源的编号不必共用命名空间；跨表仅在编号、时间和正文都一致时去重。
        versions: dict[str, set[tuple[datetime | None, str]]] = {}
        candidates = []
        for row in rows:
            if document_validity_issue(row):
                error = error or "association_failed"
                continue
            if document_content_integrity_issue(row, texts=(), uses_full_body=True):
                error = "source_truncated"
                continue
            identity = _clean(row.get("document_id") or row.get("id"))
            signature = (_row_time(row), _clean(row.get("record_content")))
            if identity:
                versions.setdefault(identity, set()).add(signature)
            candidates.append((identity, signature, row))

        selected = []
        for identity, signature, row in candidates:
            if identity:
                if len(versions[identity]) > 1:
                    error = error or "association_failed"
                    continue
                key = (identity, *signature)
                if key in seen:
                    continue
                seen.add(key)
            selected.append(row)
        return tuple(selected)

    senior_rows = eligible(senior)
    return eligible(daily), senior_rows, error


def _death_exclusion(
    rule_id: str,
    snapshot: Luxian0609EvidenceSnapshot,
    state: str,
    check: AffirmativeDeathExclusionCheck,
    *,
    read_error: str,
    prescription_conflict: bool,
) -> RuleDecision | None:
    """出院族共用同一组互斥事实。冲突、文书无效和来源故障均不能证明不适用。"""
    sources = ["inpat_registration", "death_record"]
    if check.discharge_record_conflict:
        sources.append("discharge_record")
    if prescription_conflict:
        sources.extend(("inpat_prescription", "inpat_prescription_item"))
    if check.outcome_conflict or prescription_conflict:
        reason = "association_failed"
    elif check.time_conflict or state == "conflict":
        reason = "authoritative_time_conflict"
    elif check.invalid_identity:
        reason = "source_readiness_unproven"
    elif read_error:
        reason = read_error
    elif check.proof_refs:
        return build_extended_decision(
            rule_id=rule_id, snapshot=snapshot, source_keys=(),
            final_state="not_applicable",
            reason_code="eligibility_not_met" if rule_id == "LX0609-08-01-05" else "trigger_absent_complete",
            document_refs=check.proof_refs, exact_document_refs=True, affirmative_applicability=True,
        )
    else:
        return None
    return build_extended_decision(
        rule_id=rule_id, snapshot=snapshot, source_keys=sources,
        final_state="data_gap", reason_code=reason,
    )


def _registration_discharge_times(
    registration_rows: Sequence[Mapping[str, Any]],
) -> tuple[datetime, ...]:
    """收集登记来源中的唯一权威出院时间，供061冲突关闭使用。"""

    return tuple(
        sorted(
            {
                parsed
                for row in registration_rows
                if (
                    parsed := _parse_datetime(
                        row.get("discharge_datetime") or row.get("discharge_time")
                    )
                )
                is not None
            }
        )
    )


def _is_empty_body_discharge_row(row: Mapping[str, Any]) -> bool:
    """判断出院记录正文是否缺失（用于 08-01-02 防止对空正文壳行误报漏写带药）。"""

    if row.get("discharge_medications") is not None:
        return False
    if "record_content" in row and not _clean(row.get("record_content")):
        return True
    return not _clean(row.get("record_content")) and is_empty_template_discharge_order(
        row.get("discharge_order")
    )


@dataclass(frozen=True)
class _FormalDischargeMedication:
    display_name: str
    identity_names: tuple[str, ...]
    alias_pairs: tuple[tuple[str, str], ...] = ()
    source_indexes: tuple[tuple[int, int], ...] = ()
    single_doses: tuple[tuple[str, str], ...] = ()


_DOSE_QUANTITY_RE = re.compile(
    r"^(?:每次|单次|一次)?\s*(\d+(?:\.\d+)?)\s*([a-zA-Zμµ\u4e00-\u9fff]+)\s*$"
)
_DOSE_UNIT_ALIASES = {
    "ug": "μg",
    "µg": "μg",
    "mcg": "μg",
    "mg": "mg",
    "g": "g",
    "ml": "ml",
    "l": "l",
    "u": "单位",
    "iu": "iu",
}


def _normalize_single_dose_unit(unit: str) -> str:
    cleaned = re.sub(r"\s+", "", unit).strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    return _DOSE_UNIT_ALIASES.get(lowered, lowered)


def _parse_single_dose_pair(raw_dose: Any, raw_unit: Any = "") -> tuple[float, str] | None:
    dose_text = _clean(raw_dose)
    unit_text = _clean(raw_unit)
    if not dose_text:
        return None
    if unit_text:
        try:
            value = float(dose_text)
        except ValueError:
            return None
        norm_unit = _normalize_single_dose_unit(unit_text)
        return (value, norm_unit) if value > 0 and norm_unit else None
    match = _DOSE_QUANTITY_RE.fullmatch(dose_text)
    if match is None:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    norm_unit = _normalize_single_dose_unit(match.group(2))
    return (value, norm_unit) if value > 0 and norm_unit else None


def _detect_formal_prescription_dose_conflicts(
    medications: Sequence[Mapping[str, Any]],
    prescriptions: Sequence[_FormalDischargeMedication],
) -> list[tuple[str, tuple[tuple[int, int], ...]]]:
    """D14：处方与出院记录药名一致且双方单次剂量格式均完整、单位相同时，识别单次剂量冲突（交人工复核）。"""
    documented = [
        (
            next((_clean(item.get(key)) for key in ("drug_name", "generic_name", "name") if _clean(item.get(key))), ""),
            _parse_single_dose_pair(item.get("dose")),
        )
        for item in medications
    ]
    available = set(range(len(documented)))
    conflicts: list[tuple[str, tuple[tuple[int, int], ...]]] = []
    for prescription in prescriptions:
        matched_index = next(
            (
                index
                for index in available
                if any(
                    medication_identity_matches(documented[index][0], identity_name)
                    for identity_name in prescription.identity_names
                )
            ),
            None,
        )
        if matched_index is None:
            continue
        available.remove(matched_index)
        parsed_rx = tuple(
            dict.fromkeys(
                parsed
                for raw_d, raw_u in prescription.single_doses
                if (parsed := _parse_single_dose_pair(raw_d, raw_u)) is not None
            )
        )
        doc_dose = documented[matched_index][1]
        if len(parsed_rx) != 1 or doc_dose is None:
            continue
        rx_val, rx_unit = parsed_rx[0]
        doc_val, doc_unit = doc_dose
        if rx_unit == doc_unit and abs(rx_val - doc_val) > 1e-6:
            conflicts.append((prescription.display_name, prescription.source_indexes))
    return conflicts


def _oral_dosage_form(name: Any) -> bool:
    text = _clean(name)
    return (
        bool(_ORAL_DOSAGE_FORM_PATTERN.search(text))
        and not _NON_ORAL_TABLET_PATTERN.search(text)
        and not ("颗粒" in text and _NON_ORAL_GRANULE_PATTERN.search(text))
    )


def _medication_has_oral_form(
    item: Mapping[str, Any],
    prescription_names: Sequence[str],
    source_text: str = "",
) -> bool:
    name = _clean(
        " ".join(_clean(item.get(key)) for key in ("drug_name", "generic_name", "name"))
    )
    if _NON_ORAL_GRANULE_PATTERN.search(name) or re.search(
        r"注射|滴眼|滴耳|舌下|含片|贴片|泡腾", name
    ):
        return False
    if _oral_dosage_form(name):
        return True
    # 最短药名引文可能不带紧随其后的“(5mg/片)”规格，仍以同一药名的唯一原文为准。
    if name and source_text.count(name) == 1 and re.search(
        re.escape(name) + r"\s*[（(][^）)；;。\n]{0,35}/片\s*[）)]",
        source_text,
    ):
        return True
    # 原文计量单位明确为片剂时也可应用默认口服；不覆盖外用或特殊给药剂型。
    if re.search(r"\d\s*片", _clean(item.get("dose"))) and not re.search(
        r"外用|外敷|阴道|舌下|含服|含片|贴片|泡腾", name
    ):
        return True
    if len(name) < 3 or re.search(r"注射|外用|滴眼|滴耳|舌下|含片|复方", name):
        return False
    # 仅补剂型缩写：品牌/规格括号去掉后，药物名称及已知剂型后缀须完整对应。
    for prescribed_name in prescription_names:
        normalized = re.sub(r"[（(][^）)]*[）)]", "", prescribed_name).strip()
        if re.fullmatch(re.escape(name) + SAFE_MEDICATION_IDENTITY_SUFFIX, normalized):
            return True
    return False


def _with_dosage_form_oral_route(
    medications: Sequence[Mapping[str, Any]],
    *,
    oral_prescription_names: Sequence[str] = (),
    source_text: str = "",
) -> list[Mapping[str, Any]]:
    result: list[Mapping[str, Any]] = []
    for item in medications:
        if not any(
            _clean(item.get(key)) for key in ("route", "drug_apply_method")
        ) and _medication_has_oral_form(item, oral_prescription_names, source_text):
            result.append({**item, "route": "口服（按剂型推定）"})
        else:
            result.append(item)
    return result


def _is_effective_discharge_prescription(row: Mapping[str, Any]) -> bool:
    return (
        _clean(row.get("order_type")) == "出院带药"
        and not document_validity_issue(row)
        and _clean(row.get("order_status")) in {"新开", "执行", "执行中", "核实", "完成"}
        and _clean(row.get("is_deleted")).lower() not in {"1", "true"}
    )


def _discharge_oral_prescription_names(
    materials: Luxian0609EvidenceMaterialStore,
    *,
    cache: EvidenceMaterialReadCache,
) -> tuple[str, ...]:
    """只读同次就诊正式出院处方，仅用于确定口服剂型，不补剂量或频次。"""

    prescriptions, prescription_error = source_rows(
        materials, "inpat_prescription", cache=cache
    )
    items, item_error = source_rows(materials, "inpat_prescription_item", cache=cache)
    if prescription_error or item_error:
        return ()
    eligible = {
        _clean(row.get("prescription_id"))
        for row in prescriptions
        if _clean(row.get("prescription_id"))
        and _is_effective_discharge_prescription(row)
    }
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        if (
            _clean(item.get("prescription_id")) not in eligible
            or _clean(item.get("is_deleted")).lower() in {"1", "true"}
        ):
            continue
        name = _clean(item.get("generic_name") or item.get("brand_name"))
        grouped.setdefault(name, []).append(item)
    return tuple(
        name
        for name, rows in grouped.items()
        if name
        and _oral_dosage_form(name)
        and all(
            _clean(row.get("drug_apply_method")).lower() in {"口服", "po"}
            for row in rows
        )
    )


def _formal_discharge_prescription_medications(
    materials: Luxian0609EvidenceMaterialStore,
    *,
    cache: EvidenceMaterialReadCache,
) -> tuple[tuple[_FormalDischargeMedication, ...], str, int]:
    """读取同次就诊正式有效出院处方；名称缺失时保守返回资料缺口。"""

    prescriptions, prescription_error = source_rows(
        materials, "inpat_prescription", cache=cache
    )
    if prescription_error:
        return (), "source_unavailable", 0
    # 明细与对应处方的原行号随药品一起保存，后续直接绑定，不按药名二次猜测归属。
    eligible: dict[str, int] = {}
    seen_ids: set[str] = set()
    duplicate_ids: set[str] = set()
    for index, row in enumerate(prescriptions):
        key = _clean(row.get("prescription_id"))
        if key in seen_ids:
            duplicate_ids.add(key)
        seen_ids.add(key)
        if key and _is_effective_discharge_prescription(row):
            eligible[key] = index
    if duplicate_ids.intersection(eligible):
        return (), "identity_missing", len(duplicate_ids.intersection(eligible))
    if not eligible:
        return (), "", 0
    items, item_error = source_rows(materials, "inpat_prescription_item", cache=cache)
    if item_error:
        return (), "source_unavailable", 0
    result: list[_FormalDischargeMedication] = []
    seen_item_ids: set[tuple[str, str]] = set()
    unnamed = 0
    for index, item in enumerate(items):
        parent_id = _clean(item.get("prescription_id"))
        if parent_id not in eligible or _clean(item.get("is_deleted")).lower() in {"1", "true"}:
            continue
        item_id = _clean(item.get("prescription_item_id"))
        key = parent_id, item_id
        if document_validity_issue(item) or (item_id and key in seen_item_ids):
            unnamed += 1
            continue
        seen_item_ids.add(key)
        indexes = ((eligible[parent_id], index),) if item_id else ()
        names = tuple(
            dict.fromkeys(
                name
                for name in (
                    _clean(item.get("generic_name")),
                    _clean(item.get("brand_name")),
                )
                if name
                and len(name) <= 160
                and "\n" not in name
                and "\r" not in name
            )
        )
        if not names:
            unnamed += 1
            continue
        # 只保留同一有效处方明细直接证明的通用名、商品名关系及单次剂量字段（D14）。
        pairs = ((names[0], names[1]),) if len(names) == 2 else ()
        dose_val = _clean(item.get("single_dose"))
        dose_unit = _clean(item.get("single_dose_unit"))
        dose_entries = ((dose_val, dose_unit),) if dose_val and dose_unit else ()
        existing_index = next(
            (
                index
                for index, existing in enumerate(result)
                if set(existing.identity_names) & set(names)
            ),
            None,
        )
        if existing_index is None:
            result.append(_FormalDischargeMedication(names[0], names, pairs, indexes, dose_entries))
        else:
            existing = result[existing_index]
            result[existing_index] = _FormalDischargeMedication(
                existing.display_name,
                tuple(dict.fromkeys((*existing.identity_names, *names))),
                tuple(dict.fromkeys((*existing.alias_pairs, *pairs))),
                (*existing.source_indexes, *indexes),
                tuple(dict.fromkeys((*existing.single_doses, *dose_entries))),
            )
    if unnamed:
        return tuple(result), "identity_missing", unnamed
    if len(result) > 20:
        return (), "too_many_items", len(result)
    return tuple(result), "", 0


_ORDER_SYNC_TIME_FIELDS = (
    "prescribed_datetime",
    "planned_start_datetime",
    "reviewed_datetime",
    "last_modified_datetime",
    "start_time",
    "create_time",
    "order_time",
)
_ORDER_SYNC_TRUNCATION_GAP = timedelta(days=3)
_PREDISCHARGE_COURSE_WINDOW_DAYS = 3


def _optional_no_med_context_rows(
    materials: Luxian0609EvidenceMaterialStore,
    source_key: str,
    *,
    cache: EvidenceMaterialReadCache,
) -> tuple[Mapping[str, Any], ...]:
    """仅用于无出院带药兜底交叉核验：优先读同会话材料仓，未注册时回退读同病例冻结快照。"""
    if materials.has_source(source_key):
        rows, error = source_rows(materials, source_key, cache=cache)
        if not error:
            return rows
    from app.services import case_material_snapshot

    state = case_material_snapshot.current()
    if isinstance(state, Mapping):
        tables = state.get("tables")
        if isinstance(tables, Mapping):
            raw = tables.get(source_key)
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                return tuple(dict(row) for row in raw if isinstance(row, Mapping))
    return ()


def _latest_order_timestamp(rows: Sequence[Mapping[str, Any]]) -> datetime | None:
    latest: datetime | None = None
    for row in rows:
        for field_name in _ORDER_SYNC_TIME_FIELDS:
            parsed = parse_hospital_datetime(row.get(field_name)) or _parse_datetime(row.get(field_name))
            if parsed is not None and (latest is None or parsed > latest):
                latest = parsed
    return latest


def _order_sync_truncated_before_discharge(
    *,
    discharge_time: datetime | None,
    drug_order_rows: Sequence[Mapping[str, Any]],
    nondrug_order_rows: Sequence[Mapping[str, Any]],
    senior_course_rows: Sequence[Mapping[str, Any]],
    daily_course_rows: Sequence[Mapping[str, Any]],
) -> bool:
    """判断药嘱/医嘱同步是否在出院前多日即已截断且后续仍有正常病程/查房记录。"""
    if discharge_time is None or not drug_order_rows:
        return False
    latest_drug = _latest_order_timestamp(drug_order_rows)
    if latest_drug is None:
        return False
    latest_nondrug = _latest_order_timestamp(nondrug_order_rows) if nondrug_order_rows else None
    latest_order = max(latest_drug, latest_nondrug) if latest_nondrug is not None else latest_drug
    if discharge_time - latest_order < _ORDER_SYNC_TRUNCATION_GAP:
        return False
    course_after_cutoff = latest_order + timedelta(days=1)
    course_upper_bound = discharge_time + timedelta(days=1)
    for row in (*senior_course_rows, *daily_course_rows):
        if document_validity_issue(row) or not _clean(row.get("record_content")):
            continue
        recorded = _row_time(row)
        if recorded is not None and course_after_cutoff < recorded <= course_upper_bound:
            return True
    return False


def _predischarge_window_course_rows(
    *,
    discharge_time: datetime | None,
    senior_course_rows: Sequence[Mapping[str, Any]],
    daily_course_rows: Sequence[Mapping[str, Any]],
    window_days: int = _PREDISCHARGE_COURSE_WINDOW_DAYS,
) -> tuple[Mapping[str, Any], ...]:
    """提取出院前窗（默认出院前 3 天至出院次日）有效查房/日常病程，按时间倒序最多 4 篇。"""
    candidates: list[tuple[datetime, int, Mapping[str, Any]]] = []
    lower_date = (discharge_time - timedelta(days=window_days)).date() if discharge_time is not None else None
    upper_date = (discharge_time + timedelta(days=1)).date() if discharge_time is not None else None
    for priority, rows in ((1, senior_course_rows), (0, daily_course_rows)):
        for row in rows:
            if document_validity_issue(row) or not _clean(row.get("record_content")):
                continue
            recorded = _row_time(row)
            if recorded is None:
                continue
            if lower_date is not None and upper_date is not None:
                if not (lower_date <= recorded.date() <= upper_date):
                    continue
            candidates.append((recorded, priority, row))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return tuple(row for _, _, row in candidates[:4])


def _readable_prescription_advice(row):
    """出院医嘱必须有实际内容，有单独处方指引时保留待核。"""
    text = _clean(row.get("discharge_order"))
    body = _clean(row.get("record_content"))
    return bool(
        text and body and _clean(row.get("document_id"))
        and not document_validity_issue(row)
        and not is_discharge_course_empty_or_template_shell(row)
        and not is_empty_template_discharge_order(text)
        and not _is_explicit_no_discharge_medication_text(text)
        and not _DISCHARGE_MEDICATION_SIGNAL_PATTERN.search(text)
        and not any(word in text for word in ("处方", "详见", "另附"))
    )


def _prescription_omission_refs(
    snapshot: Luxian0609EvidenceSnapshot,
    cache: EvidenceMaterialReadCache,
    prescriptions: Sequence[_FormalDischargeMedication],
    missing_names: Sequence[str],
) -> tuple[str, ...]:
    """只绑定已校验归属且确实参与漏列判断的处方及明细。"""
    missing = [rx for rx in prescriptions if rx.display_name in missing_names]
    if len(missing) != len(missing_names) or any(not rx.source_indexes for rx in missing):
        return ()
    selected_parents = {parent for rx in missing for parent, _ in rx.source_indexes}
    selected_items = [item for rx in missing for _, item in rx.source_indexes]
    refs = (
        *cache.document_refs_for_indexes("inpat_prescription", sorted(selected_parents), snapshot=snapshot),
        *cache.document_refs_for_indexes("inpat_prescription_item", selected_items, snapshot=snapshot),
    )
    return refs if len(refs) == len(selected_parents) + len(selected_items) else ()


def _prescribed_medication_spellings(prescriptions: Sequence[_FormalDischargeMedication]) -> dict[str, list[str]]:
    spellings: dict[str, list[str]] = {}
    for rx in prescriptions:
        alternatives = []
        for alias in rx.identity_names:
            name = medication_name_without_annotation(alias)
            if name:
                alternatives.append(name)
                stem = re.sub(SAFE_MEDICATION_IDENTITY_SUFFIX + r"$", "", name)
                if len(stem) >= 3 and stem != name:
                    alternatives.append(stem)
        spellings[rx.display_name] = alternatives
    return spellings


def _reconcile_formal_discharge_medications(
    medications: Sequence[Mapping[str, Any]],
    prescriptions: Sequence[_FormalDischargeMedication],
    advice_texts: Sequence[str],
) -> tuple[list[str], list[str]]:
    """逐项核对正式处方。原文出现药名只阻止报漏，不据此推断剂量或是否继续用药。"""

    documented = [
        next((_clean(item.get(key)) for key in ("drug_name", "generic_name", "name") if _clean(item.get(key))), "")
        for item in medications
    ]
    available_documented = set(range(len(documented)))
    unmatched: list[_FormalDischargeMedication] = []
    for prescription in prescriptions:
        matched_index = next(
            (
                index
                for index in available_documented
                if any(
                    medication_identity_matches(documented[index], identity_name)
                    for identity_name in prescription.identity_names
                )
            ),
            None,
        )
        if matched_index is None:
            unmatched.append(prescription)
        else:
            available_documented.remove(matched_index)
    if not unmatched or not any(advice_texts):
        return [rx.display_name for rx in unmatched], []

    # 同一处原文优先匹配最长的已知药名，避免把复方药名内的一段计作另一个药。
    # 仅在已选出院医嘱中找名称；不搜索药量、单位、病程或处方用法。
    spellings = _prescribed_medication_spellings(prescriptions)
    vocabulary = {medication_name_without_annotation(name) for name in documented}
    for alternatives in spellings.values():
        vocabulary.update(alternatives)
    vocabulary.discard("")
    mentioned = {
        name for text in advice_texts for _, name in medication_name_mentions(text, vocabulary)
    }

    missing, unassessed = [], []
    for rx in unmatched:
        written = next((name for name in spellings[rx.display_name] if name in mentioned), None)
        if written is None:
            missing.append(rx.display_name)
        elif written not in unassessed:
            unassessed.append(written)
    return missing, unassessed


def _with_oral_route_uncertainty_resolved(
    extraction: Any,
    *,
    oral_prescription_names: Sequence[str] = (),
    source_text: str = "",
) -> Any:
    """口服剂型未写途径按院方口径推定口服，模型对途径的“不确定”不再阻断判定。"""

    if extraction.state not in {"unknown", "ready"} or not extraction.field_assertions:
        return extraction
    medications = _with_dosage_form_oral_route(
        extraction.medications,
        oral_prescription_names=oral_prescription_names,
        source_text=source_text,
    )
    assertions = tuple(
        {**fields, "route": "present"} if _clean(medication.get("route")) else fields
        for medication, fields in zip(medications, extraction.field_assertions)
    )
    pending_reasons = tuple(
        {k: v for k, v in reasons.items() if not (k == "route" and _clean(medication.get("route")))}
        for medication, reasons in zip(
            medications,
            extraction.pending_reasons or tuple({} for _ in medications),
        )
    )
    unresolved = any(
        value == "uncertain" for fields in assertions for value in fields.values()
    )
    return replace(
        extraction,
        medications=tuple(medications),
        field_assertions=assertions,
        pending_reasons=pending_reasons,
        state="unknown" if unresolved else "ready",
        reason_code=(
            extraction.reason_code
            if unresolved
            else "discharge_medications_extracted"
        ),
    )


def _discharge_medications_complete(medications: Sequence[Mapping[str, Any]]) -> bool:
    return bool(medications) and all(
        all(
            any(_clean(item.get(key)) for key in group)
            for group in _DISCHARGE_MEDICATION_REQUIRED_GROUPS
        )
        for item in medications
    )


def _structured_discharge_medications(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]] | None, str, tuple[int, ...]]:
    labels = {
        "药品名称": "drug_name",
        "用药剂量": "dose",
        "给药途径": "route",
        "用药时间": "duration",
    }
    label_pattern = re.compile(r"(药品名称|用药剂量|给药途径|用药时间)\s*[:：]")
    medications: list[Mapping[str, Any]] = []
    selected_indexes: list[int] = []
    has_discharge_instruction = False
    has_unresolved_medications = False
    for index, row in enumerate(rows):
        structured = row.get("discharge_medications")
        if structured is not None:
            selected_indexes.append(index)
            has_discharge_instruction = True
            if (
                isinstance(structured, Sequence)
                and not isinstance(structured, (str, bytes))
                and all(isinstance(item, Mapping) for item in structured)
            ):
                medications.extend(structured)
            else:
                has_unresolved_medications = True
            continue
        value = _clean(row.get("discharge_order"))
        if not value:
            continue
        if structured_narrative_conflict(
            row,
            field_name="discharge_order",
            section_labels=("出院医嘱", "出院带药", "出院用药"),
            skip_if_source_field="discharge_order_source",
        ):
            selected_indexes.append(index)
            has_discharge_instruction = True
            has_unresolved_medications = True
            continue
        has_discharge_instruction = True
        if is_empty_template_discharge_order(value) or not _DISCHARGE_MEDICATION_SIGNAL_PATTERN.search(value):
            continue
        selected_indexes.append(index)
        matches = list(label_pattern.finditer(value))
        if not matches:
            has_unresolved_medications = True
            continue
        # 多药固定标签只接受以药名开头的逐药分组；前置字段归属不明时交给受控抽取。
        multiple_names = sum(match.group(1) == "药品名称" for match in matches) > 1
        if multiple_names and matches[0].group(1) != "药品名称":
            has_unresolved_medications = True
            continue
        parsed: dict[str, str] = {}
        row_medications: list[Mapping[str, Any]] = []
        for position, match in enumerate(matches):
            key = labels[match.group(1)]
            if key == "drug_name" and key in parsed:
                row_medications.append(parsed)
                parsed = {}
            if key in parsed:
                has_unresolved_medications = True
                break
            end = (
                matches[position + 1].start()
                if position + 1 < len(matches)
                else len(value)
            )
            parsed[key] = re.split(
                r"[；;\n]", value[match.end() : end].lstrip(), maxsplit=1
            )[0].strip()
        else:
            row_medications.append(parsed)
            medications.extend(row_medications)
    if has_unresolved_medications or not has_discharge_instruction:
        return (
            None,
            "required_field_missing",
            tuple(selected_indexes) or tuple(range(len(rows))),
        )
    return medications, "", tuple(selected_indexes)


@dataclass(frozen=True)
class _DischargeMedicationDocument:
    index: int
    medications: Sequence[Mapping[str, Any]]
    extraction: Extraction | None = None


async def _resolve_discharge_medication_documents(
    rows: Sequence[Mapping[str, Any]],
    llm_client: Any,
    extractions: list[Any],
    oral_prescription_names: Sequence[str],
    prescriptions: Sequence[_FormalDischargeMedication],
) -> tuple[list[_DischargeMedicationDocument], str, tuple[int, ...]]:
    """同一文书先取结构化明细；不同文书各自保留逐药核验和原文范围。"""
    documents: list[_DischargeMedicationDocument] = []
    raw_texts: dict[int, str] = {}
    selected: list[int] = []
    has_advice = False
    invalid_structured = False
    for index, row in enumerate(rows):
        if structured_narrative_conflict(
            row,
            field_name="discharge_order",
            section_labels=("出院医嘱", "出院带药", "出院用药"),
            skip_if_source_field="discharge_order_source",
        ):
            selected.append(index)
            invalid_structured = True
            has_advice = True
            continue
        items, error, indexes = _structured_discharge_medications((row,))
        text = _clean(row.get("discharge_order"))
        full_body_fallback = _clean(row.get("record_content")) or _clean(row.get("treatment_course"))
        has_structure = row.get("discharge_medications") is not None
        if not (text or has_structure):
            # 08-01-02 整改：完整出院记录且配置了 LLM 时，即使结构化 discharge_order 为空且 inpat_prescription 为空
            # （如无换行单行正文未切出独立出院医嘱栏），仍允许将完整出院正文送 LLM 核查带药明细。
            if llm_client is not None and full_body_fallback and not discharge_narrative_issue((row,)):
                has_advice = True
                selected.append(index)
                raw_texts[index] = full_body_fallback
            continue
        has_advice = True
        # 正式药名也可单独出现在医嘱中，这份医嘱须进入逐药核对范围。
        named_in_text = not indexes and bool(prescriptions) and bool(
            _reconcile_formal_discharge_medications((), prescriptions, (text,))[1]
        )
        # 存在有效处方且出院记录完整（且配置了 LLM）时，删除对 _DISCHARGE_MEDICATION_SIGNAL_PATTERN 的僵硬预过滤，
        # 直接送 LLM 核查出院医嘱/出院正文是否写全带药明细；结构化医嘱仅为空模板但正文完整时亦回退全文抽取。
        empty_template_body_fallback = (
            llm_client is not None
            and not indexes
            and not has_structure
            and is_empty_template_discharge_order(text)
            and bool(full_body_fallback)
            and not is_empty_template_discharge_order(full_body_fallback)
            and not discharge_narrative_issue((row,))
        )
        direct_llm_with_prescriptions = (
            llm_client is not None
            and not indexes
            and not named_in_text
            and bool(prescriptions)
            and bool(text or full_body_fallback)
            and not is_empty_template_discharge_order(text or full_body_fallback)
            and not discharge_narrative_issue((row,))
        )
        if not (indexes or named_in_text or direct_llm_with_prescriptions or empty_template_body_fallback):
            continue
        selected.append(index)
        if has_structure and error:
            invalid_structured = True
        elif error or named_in_text or direct_llm_with_prescriptions or empty_template_body_fallback:
            raw_texts[index] = text if (text and not is_empty_template_discharge_order(text)) else (full_body_fallback or text)
        else:
            documents.append(_DischargeMedicationDocument(
                index, _with_dosage_form_oral_route(
                    items or (), oral_prescription_names=oral_prescription_names,
                ),
            ))

    # 只有重复的正文而没有独立明细时，沿用原有的资料不足保护。
    repeated_only = len(raw_texts) > 1 and len(set(raw_texts.values())) == 1
    if (
        invalid_structured or not has_advice
        or (repeated_only and not any(doc.medications for doc in documents))
        or (llm_client is None and len(raw_texts) > 1 and not documents)
    ):
        return [], "required_field_missing", tuple(selected or range(len(rows)))
    # 仅传处方药名供抽取层在本地核验引文，不传处方剂量或用法。
    prescription_names = tuple(dict.fromkeys(
        name for spellings in _prescribed_medication_spellings(prescriptions).values()
        for name in spellings
    ))
    extracted_by_text: dict[str, Extraction] = {}
    generics_by_brand: dict[str, set[str]] = {}
    for prescription in prescriptions:
        for generic, brand in prescription.alias_pairs:
            generics_by_brand.setdefault(brand, set()).add(generic)
    alias_pairs = {(next(iter(generics)), brand) for brand, generics in generics_by_brand.items() if len(generics) == 1}
    remaining_calls = PROTOCOL_ATTEMPTS
    distinct_texts = len(set(raw_texts.values()))
    for index, text in raw_texts.items():
        if text not in extracted_by_text:
            if remaining_calls:
                # 给其他不同正文预留首读机会；相同正文沿用已有抽取。
                unread_after = distinct_texts - len(extracted_by_text) - 1
                extraction = _with_oral_route_uncertainty_resolved(
                    await extract_discharge_medications(
                        text, llm_client, prescription_names=prescription_names, alias_pairs=alias_pairs,
                        attempt_limit=max(1, remaining_calls - unread_after),
                    ),
                    oral_prescription_names=oral_prescription_names, source_text=text,
                )
                remaining_calls -= extraction.llm_call_count
            else:
                extraction = Extraction("unknown", "semantic_extraction_unresolved")
            extracted_by_text[text] = extraction
            extractions.append(extraction)
        extraction = extracted_by_text[text]
        documents.append(_DischargeMedicationDocument(index, extraction.medications, extraction))

    if any(doc.medications for doc in documents):
        # 已有具体带药明细时，模型确认没有具体药物的笼统医嘱不参与证据绑定。
        documents = [
            doc for doc in documents
            if doc.extraction is None or doc.medications
            or doc.extraction.state not in {"absent", "unknown"}
            or doc.extraction.reason_code == "semantic_extraction_unresolved"
            or _reconcile_formal_discharge_medications(
                (), prescriptions, (raw_texts[doc.index],)
            )[1]
        ]
    documents.sort(key=lambda doc: doc.index)
    return documents, "", tuple(doc.index for doc in documents)


async def execute_discharge_family(
    *,
    rule_ids: Sequence[str],
    evidence_snapshot: Luxian0609EvidenceSnapshot,
    evidence_materials: Luxian0609EvidenceMaterialStore,
    llm_client: Any = None,
    source_cache: EvidenceMaterialReadCache | None = None,
) -> ExtendedDocumentFamilyOutcome:
    """执行已选中的出院规则（08-01-01/02/03/05、08-02-01/02）。"""

    selected = tuple(
        dict.fromkeys(
            rule_id for rule_id in rule_ids if rule_id in DISCHARGE_RULE_IDS
        )
    )
    if not selected:
        return ExtendedDocumentFamilyOutcome(decisions=())
    if (
        not isinstance(evidence_snapshot, Luxian0609EvidenceSnapshot)
        or not isinstance(evidence_materials, Luxian0609EvidenceMaterialStore)
        or evidence_materials.snapshot_hash != evidence_snapshot.snapshot_hash
    ):
        raise ValueError("discharge family requires one evidence session")

    if source_cache is None:
        cache = EvidenceMaterialReadCache(evidence_materials)
    elif not isinstance(source_cache, EvidenceMaterialReadCache):
        raise TypeError("source_cache must be EvidenceMaterialReadCache")
    elif (
        source_cache.materials is not evidence_materials
        or source_cache.snapshot_hash != evidence_snapshot.snapshot_hash
    ):
        raise ValueError("discharge family requires one evidence session")
    else:
        cache = source_cache

    executable_set = {
        rule_id
        for rule_id in selected
        if rule_id not in DISCHARGE_PENDING_DEFINITION_RULE_IDS
    }
    if not executable_set:
        return ExtendedDocumentFamilyOutcome(
            decisions=(),
            pending_results=tuple(
                build_luxian_0609_pending_definition_result(rule_id)
                for rule_id in selected
            ),
        )

    registration_rows, registration_error = source_rows(
        evidence_materials, "inpat_registration", cache=cache
    )
    raw_death_rows, death_error = source_rows(
        evidence_materials, "death_record", cache=cache
    )
    death_rows = tuple(row for row in raw_death_rows if not is_ghost_death_row(row))
    discharge_rows, discharge_error = source_rows(
        evidence_materials, "discharge_record", cache=cache
    )

    needs_horizon = bool(_ORDINARY_DISCHARGE_RULE_IDS.intersection(executable_set))
    horizon_rows, horizon_error = (
        resolve_horizon_rows(evidence_snapshot, evidence_materials, cache=cache)
        if needs_horizon
        else ((), "")
    )

    # 出院时限与两个出院前病程规则使用同一出院锚点，日期精度只适合按自然日核对。
    discharge_horizon_error = horizon_error if horizon_error in BLOCKING_DISCHARGE_HORIZON_ERRORS else ""
    discharge_time, discharge_time_source = discharge_time_with_source(
        registration_rows, discharge_rows, horizon_rows, discharge_horizon_error,
    )
    registration_times = _registration_discharge_times(registration_rows)
    registration_time_conflicts = (
        registration_times if len(registration_times) > 1 and discharge_time_source != "evaluation_context.horizon" else ()
    )

    needs_courses = bool({"LX0609-08-02-01", "LX0609-08-02-02"}.intersection(executable_set))
    daily_rows, daily_error = (
        source_rows(evidence_materials, "daily_course_record", cache=cache)
        if needs_courses
        else ((), "")
    )
    senior_rows, senior_error = (
        source_rows(evidence_materials, "senior_course_record", cache=cache)
        if needs_courses
        else ((), "")
    )

    observed = material_review_active() or evidence_materials.scope("discharge_record") is not None
    course_issue = ""
    if needs_courses and observed:
        daily_rows, senior_rows, course_issue = _predischarge_material(daily_rows, senior_rows)
    course_error = daily_error or senior_error or course_issue
    death_state, _death_time = death_context(
        registration_rows=registration_rows,
        death_rows=death_rows,
        discharge_rows=discharge_rows,
    )
    death_check = (
        evaluate_affirmative_death_exclusion(
            snapshot=evidence_snapshot,
            materials=evidence_materials,
            registration_rows=registration_rows,
            discharge_rows=discharge_rows,
            death_times_from_body=death_times_from_body,
            is_ghost_death_row=is_ghost_death_row,
        ) if death_state == "present" else AffirmativeDeathExclusionCheck((), False, False, False)
    )
    if (
        death_state == "unknown"
        and registration_rows
        and not (registration_error or death_error or discharge_error)
    ):
        # 本次住院存在，死亡/出院三类权威来源均已完整读取且无死亡事实。
        death_state = "absent"

    decisions: list[RuleDecision] = []
    display: list[tuple[str, Mapping[str, Any]]] = []
    pending_results: list[Mapping[str, Any]] = []
    extractions: list[Any] = []

    if (
        death_state == "present"
        and death_check.discharge_record_conflict
        and not death_check.registration_conflict
        and not death_check.time_conflict
        and not death_check.invalid_identity
        and death_check.candidate_proof_refs
        and llm_client is not None
    ):
        conflicting_discharge_rows = tuple(
            row for row in discharge_rows if _discharge_row_conflicts_with_death(row)
        )
        if conflicting_discharge_rows and not any(
            document_validity_issue(row) for row in conflicting_discharge_rows
        ):
            death_consistency = await verify_death_discharge_row_consistency(
                conflicting_discharge_rows=conflicting_discharge_rows,
                death_rows=death_rows,
                llm_client=llm_client,
            )
            extractions.append(death_consistency)
            if death_consistency.verified:
                death_check = AffirmativeDeathExclusionCheck(
                    proof_refs=death_check.candidate_proof_refs,
                    time_conflict=False,
                    outcome_conflict=False,
                    discharge_record_conflict=False,
                    invalid_identity=False,
                    registration_conflict=False,
                    candidate_proof_refs=death_check.candidate_proof_refs,
                )

    for rule_id in selected:
        if rule_id == "LX0609-08-01-03":
            pending_results.append(build_luxian_0609_pending_definition_result(rule_id))
            continue

        if death_state in {"present", "conflict"} or (death_error == "source_truncated" and not discharge_rows):
            prescription_conflict = False
            if rule_id == "LX0609-08-01-02" and death_check.proof_refs:
                prescriptions, _ = source_rows(evidence_materials, "inpat_prescription", cache=cache)
                prescription_conflict = any(_is_effective_discharge_prescription(row) for row in prescriptions)
            read_error = death_error or registration_error or discharge_error
            if not read_error and any(
                (source_scope(key) or {}).get("status") in {"table_missing", "columns_missing"}
                for key in ("inpat_registration", "discharge_record")
            ):
                read_error = "source_unavailable"
            exclusion = _death_exclusion(
                rule_id, evidence_snapshot, death_state, death_check,
                read_error=read_error, prescription_conflict=prescription_conflict,
            )
            if exclusion is not None:
                decisions.append(exclusion)
                if rule_id == "LX0609-08-01-05":
                    display.append((rule_id, {
                        "verification_kind": "discharge_course_pending",
                        "state": "not_applicable" if exclusion.affirmative_applicability else "data_gap",
                    }))
                continue

        if observed and any(document_validity_issue(row) for row in discharge_rows):
            decisions.append(build_extended_decision(
                rule_id=rule_id, snapshot=evidence_snapshot, source_keys=("discharge_record",),
                final_state="data_gap", reason_code="association_failed",
            ))
            continue

        if material_review_active() and death_state != "present":
            from ...material_review import source_coverage_proven

            issue = ""
            if rule_id.startswith("LX0609-08-01-") and not discharge_rows:
                # D11：08-01-01 在出院记录来源已具备完整覆盖证明且有权威出院时间时，放行至时限到期核查，不再一律锁死为 source_empty。
                if not (
                    rule_id == "LX0609-08-01-01"
                    and not discharge_error
                    and discharge_time is not None
                    and not registration_time_conflicts
                    and source_coverage_proven(evidence_materials, "discharge_record")
                ):
                    issue = discharge_error or "source_empty"
            elif rule_id in {"LX0609-08-01-01", "LX0609-08-02-01", "LX0609-08-02-02"}:
                if registration_time_conflicts and rule_id != "LX0609-08-01-01":
                    issue = "authoritative_time_conflict"
                elif not registration_time_conflicts and discharge_time is None:
                    issue = discharge_horizon_error or registration_error or discharge_error or (
                        "authoritative_time_missing" if discharge_rows else "source_empty"
                    )
            if issue:
                decisions.append(build_extended_decision(
                    rule_id=rule_id, snapshot=evidence_snapshot, source_keys=("discharge_record", "inpat_registration"),
                    final_state="data_gap", reason_code=issue,
                ))
                continue

        if rule_id == "LX0609-08-01-05":
            if death_state == "present" and not (death_error or registration_error):
                # 死亡病例（含有效死亡记录）不适用出院记录诊疗经过核对，与 08-01-01/02 口径一致。
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=("discharge_record",),
                        final_state="not_applicable",
                        reason_code="eligibility_not_met",
                    )
                )
                display.append(
                    (
                        rule_id,
                        {
                            "verification_kind": "discharge_course_pending",
                            "state": "not_applicable",
                        },
                    )
                )
                continue
            if (
                not discharge_error
                and discharge_rows
                and all(
                    is_discharge_course_empty_or_template_shell(row) for row in discharge_rows
                )
            ):
                # 空壳出院记录缺少诊疗经过正文，不得判定不合规，应降级 data_gap。
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=("discharge_record",),
                        final_state="data_gap",
                        reason_code="source_readiness_unproven",
                    )
                )
                display.append(
                    (
                        rule_id,
                        {
                            "verification_kind": "discharge_course_pending",
                            "state": "data_gap",
                        },
                    )
                )
                continue
            course_content_extraction = await evaluate_discharge_course_content(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                llm_client=llm_client,
            )
            extractions.append(course_content_extraction)
            decisions.append(
                build_extended_decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=("discharge_record",),
                    final_state=course_content_extraction.state,
                    reason_code=course_content_extraction.reason,
                    document_refs=course_content_extraction.positive_refs or course_content_extraction.refs,
                    positive_document_refs=course_content_extraction.positive_refs,
                    exact_document_refs=bool(course_content_extraction.refs),
                )
            )
            display.append((rule_id, course_content_extraction.facts))
            continue

        if rule_id == "LX0609-08-01-01":
            from ...material_review import source_coverage_proven

            discharge_coverage_proven_080101 = source_coverage_proven(
                evidence_materials, "discharge_record"
            )
            horizon_date_080101 = None
            horizon_time_080101 = None
            if len(horizon_rows) == 1:
                raw_h_date = horizon_rows[0].get("horizon_date")
                raw_h_time = horizon_rows[0].get("horizon_datetime")
                try:
                    if raw_h_date is not None and str(raw_h_date).strip():
                        horizon_date_080101 = datetime.fromisoformat(str(raw_h_date).strip()).date()
                    if raw_h_time is not None and str(raw_h_time).strip():
                        parsed_ht = datetime.fromisoformat(str(raw_h_time).strip().replace("Z", "+00:00"))
                        horizon_time_080101 = parsed_ht.replace(tzinfo=None)
                except ValueError:
                    horizon_date_080101, horizon_time_080101 = None, None
            outcome = evaluate_discharge_documentation_timeliness(
                death_state=death_state,
                death_error=death_error,
                registration_error=(
                    registration_error
                    or discharge_horizon_error
                    or (
                        "authoritative_time_missing"
                        if discharge_time_source.endswith(
                            ("date_only", "horizon_date_only")
                        )
                        else ""
                    )
                ),
                discharge_error=discharge_error,
                discharge_time=(
                    None if registration_time_conflicts else discharge_time
                ),
                discharge_time_source=(
                    "" if registration_time_conflicts else discharge_time_source
                ),
                discharge_rows=discharge_rows,
                registration_time_conflicts=registration_time_conflicts,
                observed=material_review_active(),
                discharge_coverage_proven=discharge_coverage_proven_080101,
                evaluation_horizon_date=horizon_date_080101,
                evaluation_horizon_time=horizon_time_080101,
            )
            if outcome.display_facts is not None:
                display.append((rule_id, outcome.display_facts))
            source_keys = (
                ("inpat_registration", "death_record")
                if death_state == "present" or (death_state == "unknown" and death_error)
                else ("inpat_registration", "discharge_record")
            )
            discharge_document_refs: tuple[str, ...] = ()
            discharge_rows_were_consumed = (
                death_state != "present"
                and not (death_state == "unknown" and death_error)
                and not registration_error
                and not discharge_error
                and not registration_time_conflicts
                and discharge_time is not None
            )
            if discharge_rows_were_consumed:
                try:
                    discharge_document_refs = tuple(
                        reference
                        for reference, _row in evidence_materials.document_rows(
                            "discharge_record", snapshot=evidence_snapshot
                        )
                    )
                except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
                    discharge_document_refs = ()
            if (
                outcome.final_state in {"compliant", "non_compliant"}
                and discharge_document_refs
                and discharge_time_source
                in {
                    "evaluation_context.horizon",
                    "discharge_record.discharge_datetime",
                    "discharge_record.discharge_time",
                }
                and (source_scope("inpat_registration") or {}).get("status") in {"empty", "empty_unconfirmed"}
                and any(
                    item.source_key == "inpat_registration"
                    and item.query_state.value == "empty"
                    and item.completeness is SourceCompleteness.COMPLETE
                    for item in evidence_snapshot.observations
                )
            ):
                # 备用登记正常零行时，采用实际锚点及已核对的出院记录版本。
                source_keys = (
                    ("discharge_record", "evaluation_context.horizon")
                    if discharge_time_source == "evaluation_context.horizon"
                    else ("discharge_record",)
                )
            decisions.append(
                build_extended_decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=source_keys,
                    final_state=outcome.final_state,
                    reason_code=outcome.reason_code,
                    document_refs=discharge_document_refs,
                )
            )
            continue

        if rule_id == "LX0609-08-01-02":
            prescription_source_keys = ("inpat_prescription", "inpat_prescription_item")
            oral_prescription_names = _discharge_oral_prescription_names(
                evidence_materials, cache=cache
            )
            (
                formal_prescription_medications,
                formal_prescription_error,
                affected_prescription_item_count,
            ) = _formal_discharge_prescription_medications(
                evidence_materials, cache=cache
            )
            if death_state == "present" and not (
                death_error or registration_error or discharge_error
            ):
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=("inpat_registration", "discharge_record"),
                        final_state="not_applicable",
                        reason_code="trigger_absent_complete",
                    )
                )
                continue
            if discharge_error:
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=("discharge_record",),
                        final_state="data_gap",
                        reason_code=discharge_error,
                    )
                )
                continue
            if not discharge_rows:
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=("discharge_record",),
                        final_state="not_applicable",
                        reason_code="trigger_absent_complete",
                    )
                )
                continue
            if observed and any(document_content_integrity_issue(
                row, texts=(row.get("discharge_order"),), uses_full_body=True, field_name="discharge_order",
            ) for row in discharge_rows):
                decisions.append(build_extended_decision(
                    rule_id=rule_id, snapshot=evidence_snapshot, source_keys=("discharge_record",),
                    final_state="data_gap", reason_code="source_truncated",
                ))
                continue
            body_only_medication_scope = (
                # 结构化出院医嘱和同篇正文提取的医嘱等价。只缺可选处方表时仍核对已见带药。
                (any(_clean(row.get("discharge_order_source")).startswith("record_content:")
                     for row in discharge_rows)
                 or (observed and len(discharge_rows) == 1
                     and (
                         _clean(discharge_rows[0].get("discharge_order"))
                         or (
                             llm_client is not None
                             and _clean(discharge_rows[0].get("record_content"))
                             and not discharge_narrative_issue((discharge_rows[0],))
                         )
                     )
                     and all((source_scope(key) or {}).get("status") == "table_missing"
                             for key in prescription_source_keys)))
                and not formal_prescription_medications
                and formal_prescription_error == "source_unavailable"
                and all(
                    observation.query_state.value in {"unavailable", "empty"}
                    for observation in evidence_snapshot.observations
                    if observation.source_key in prescription_source_keys
                )
            )
            normal_empty_prescriptions = all(
                (source_scope(source) or {}).get("status") in {"empty_unconfirmed", "empty"}
                and any(
                    observation.source_key == source
                    and observation.query_state.value == "empty"
                    and observation.completeness is SourceCompleteness.COMPLETE
                    for observation in evidence_snapshot.observations
                )
                for source in prescription_source_keys
            )
            body_only_medication_scope = (
                body_only_medication_scope or normal_empty_prescriptions
            )
            if body_only_medication_scope:
                # 只核对实际出院文书的带药内容，不把未知处方范围报成“处方0项”。
                formal_prescription_error = ""
            documents, medication_error, selected_discharge_row_indexes = (
                await _resolve_discharge_medication_documents(
                    discharge_rows, llm_client, extractions, oral_prescription_names,
                    formal_prescription_medications,
                )
            )
            # 有正式处方但出院医嘱未触发带药抽取时，也要保留该医嘱参加逐药比对（支持登记副本及 CDM 完整出院记录）。
            from ...material_review import single_document_deficiency_evaluable

            complete_single_discharge = (
                len(discharge_rows) == 1
                and (
                    submitted_sample_has_sources("discharge_record", *prescription_source_keys)
                    or single_document_deficiency_evaluable(
                        discharge_rows[0],
                        source_key="discharge_record",
                        materials=evidence_materials,
                        body_fields=("record_content", "treatment_course", "discharge_order"),
                    )
                )
            )
            compare_advice = (
                observed and bool(formal_prescription_medications) and not formal_prescription_error
                and not medication_error and not documents and complete_single_discharge
                and (
                    _readable_prescription_advice(discharge_rows[0])
                    or not discharge_narrative_issue((discharge_rows[0],))
                )
            )
            if compare_advice:
                selected_discharge_row_indexes = (0,)
            selected_discharge_document_refs = cache.document_refs_for_indexes(
                "discharge_record", selected_discharge_row_indexes, snapshot=evidence_snapshot,
            )
            failed_extraction = next((
                doc.extraction for doc in documents if doc.extraction is not None
                and doc.extraction.state in {"technical_error", "data_gap"}
            ), None)
            if failed_extraction is not None:
                display.append((rule_id, {
                    "verification_kind": "discharge_medication_extraction_pending",
                    "extraction_state": failed_extraction.state,
                }))
                decisions.append(build_extended_decision(
                    rule_id=rule_id, snapshot=evidence_snapshot, source_keys=("discharge_record",),
                    final_state=failed_extraction.state, reason_code=failed_extraction.reason_code,
                    document_refs=selected_discharge_document_refs,
                ))
                continue

            medications = [item for doc in documents for item in doc.medications]
            advice_texts = tuple(
                _clean(discharge_rows[index].get("discharge_order"))
                for index in selected_discharge_row_indexes
            )
            if compare_advice:
                # 正文其他段落也有同药时不报漏列，亦不把提及视为带药信息完整。
                advice_texts += (_clean(discharge_rows[0].get("record_content")),)
            # 拒药仅覆盖本份医嘱；其他选入文书也须明确无带药，才能整例豁免。
            grounded_no_medications = bool(documents) and not medications and all(
                doc.extraction is not None and doc.extraction.state == "absent"
                and _is_explicit_no_discharge_medication_text(
                    _clean(discharge_rows[doc.index].get("discharge_order"))
                )
                for doc in documents
            )
            missing_fields: set[str] = set()
            issues: list[dict[str, str]] = []
            pending: list[dict[str, str]] = []
            medication_count = 0
            unknown = False
            all_names_assessed = True
            defective_document_indexes: set[int] = set()
            for doc in documents:
                extraction = doc.extraction
                fields, doc_issues, doc_pending = medication_assessment(
                    doc.medications,
                    assertions=extraction.field_assertions if extraction else (),
                    dose_details=extraction.dose_details if extraction else (),
                    pending_reasons=extraction.pending_reasons if extraction else (),
                )
                missing_fields.update(fields)
                issues.extend(doc_issues)
                pending.extend(doc_pending)
                if fields and (doc_issues or any(
                    _clean(item.get("drug_name")) and not _discharge_medications_complete((item,))
                    for item in doc.medications
                )):
                    defective_document_indexes.add(doc.index)
                if extraction and extraction.state == "unknown":
                    unknown = True
                    verified = sum(
                        item.get("drug_name") == "present" for item in extraction.field_assertions
                    )
                    if not verified or verified < len(doc.medications):
                        all_names_assessed = False
                    medication_count += verified
                else:
                    medication_count += len(doc.medications)

            positive_body_defect = bool(defective_document_indexes)
            prescription_refs: tuple[str, ...] = ()
            missing_drug_names: list[str] = []
            unassessed_names: list[str] = []
            if not medication_error and not formal_prescription_error:
                missing_drug_names, unassessed_names = _reconcile_formal_discharge_medications(
                    medications, formal_prescription_medications, advice_texts,
                )
                if not all_names_assessed:
                    missing_drug_names = []
                if missing_drug_names and observed:
                    # 只有一份可定位、完整的带药记录才能单凭本篇与处方作差集；
                    # 完整单篇出院记录经 LLM 核验确未书写带药（extraction.state=="absent"）且无显式拒药/无带药声明时，
                    # 亦直接与正式有效处方作差集判定 non_compliant。
                    confirmed_absent_on_complete = (
                        complete_single_discharge
                        and bool(documents)
                        and all(
                            doc.extraction is not None and doc.extraction.state == "absent"
                            for doc in documents
                        )
                    )
                    if (
                        len(discharge_rows) == len(selected_discharge_document_refs) == 1
                        and _clean(discharge_rows[0].get("document_id"))
                        and (medications or compare_advice or confirmed_absent_on_complete)
                        and not grounded_no_medications
                    ):
                        prescription_refs = _prescription_omission_refs(
                            evidence_snapshot, cache, formal_prescription_medications, missing_drug_names,
                        )
                    if not prescription_refs:
                        unassessed_names.extend(missing_drug_names)
                        missing_drug_names = []
                if missing_drug_names:
                    missing_fields.add("drug_name")
                    positive_body_defect = bool(prescription_refs)
            pending_facts = {
                **({"pending_medications": pending} if pending else {}),
                **({"unassessed_drug_names": unassessed_names} if unassessed_names else {}),
            }
            if medication_error:
                final_state, reason_code = "data_gap", medication_error
            elif (
                not medications and not grounded_no_medications
                and all(_is_empty_body_discharge_row(row) for row in discharge_rows)
                and (
                    bool(formal_prescription_medications)
                    or all(
                        is_empty_template_discharge_order(row.get("discharge_order"))
                        for row in discharge_rows
                    )
                )
            ):
                final_state, reason_code = "data_gap", "required_field_missing"
            elif (unknown or unassessed_names) and not missing_fields:
                final_state, reason_code = "data_gap", "semantic_extraction_unresolved"
                display.append((rule_id, {
                    "verification_kind": "discharge_medication_extraction_pending",
                    "extraction_state": "unknown",
                    **({"medication_count": medication_count} if len(pending) > 60 else {}),
                    **pending_facts,
                }))
            elif not medications and (
                grounded_no_medications
                or (not formal_prescription_medications and not formal_prescription_error)
            ):
                final_state, reason_code = "not_applicable", "trigger_absent_complete"
            elif not missing_fields and formal_prescription_error:
                final_state, reason_code = "data_gap", "required_field_missing"
                display.append((rule_id, {
                    "verification_kind": "discharge_medication_prescription_identity_gap",
                    "gap_reason": formal_prescription_error,
                    "affected_prescription_item_count": affected_prescription_item_count,
                }))
            elif (
                not missing_fields
                and formal_prescription_medications
                and not formal_prescription_error
                and (dose_conflicts := _detect_formal_prescription_dose_conflicts(
                    medications, formal_prescription_medications
                ))
            ):
                # D14：处方与出院记录药名一致但单次剂量明确冲突，交人工复核（S05），不自动扣分亦不误判合规。
                final_state, reason_code = "uncertain", "evidence_conflict"
                conflict_names = [name for name, _ in dose_conflicts]
                prescription_refs = _prescription_omission_refs(
                    evidence_snapshot, cache, formal_prescription_medications, conflict_names,
                )
            else:
                final_state = "non_compliant" if missing_fields else "compliant"
                reason_code = "requirement_violated" if missing_fields else "requirement_satisfied"
                display.append((rule_id, {
                    "verification_kind": "discharge_medication_completeness_check",
                    "medication_count": medication_count,
                    **({
                        "prescription_medication_count": len(formal_prescription_medications),
                        "missing_drug_names": list(missing_drug_names),
                    } if (all_names_assessed or unassessed_names) and not formal_prescription_error
                    and not body_only_medication_scope else {}),
                    "required_fields": ["drug_name", "dose", "route", "duration"],
                    "missing_fields": sorted(missing_fields),
                    **({"medication_issues": issues} if issues else {}),
                    **pending_facts,
                }))
            affirmative_no_medications = False
            if grounded_no_medications and selected_discharge_document_refs:
                prescription_rows, prescription_read_error = source_rows(
                    evidence_materials, "inpat_prescription", cache=cache
                )
                items, item_read_error = source_rows(
                    evidence_materials, "inpat_prescription_item", cache=cache
                )
                auto_active = _automatic_material_active()

                def _rx_scope_allows_absence(source_key: str) -> bool:
                    scope = bound_scope(source_key, evidence_materials)
                    if scope is None:
                        return not auto_active
                    return source_scope_query_readable_or_unconfirmed_empty(scope)

                affirmative_no_medications = (
                    not (
                        prescription_read_error
                        or item_read_error
                        or formal_prescription_error
                    )
                    and not any(
                        _is_effective_discharge_prescription(row)
                        for row in prescription_rows
                    )
                    and (bool(prescription_rows) or not items)
                    and all(
                        _rx_scope_allows_absence(source)
                        for source in prescription_source_keys
                    )
                )
            elif (
                final_state == "not_applicable"
                and reason_code == "trigger_absent_complete"
                and not grounded_no_medications
                and material_review_active()
                and llm_client is not None
                and not medication_error
                and not formal_prescription_medications
                and not formal_prescription_error
                and discharge_rows
                and all(
                    _clean(row.get("document_id"))
                    and _clean(row.get("record_content"))
                    and not document_validity_issue(row)
                    and not document_content_integrity_issue(
                        row,
                        texts=(row.get("record_content"), row.get("discharge_order")),
                    )
                    and not is_discharge_course_empty_or_template_shell(row)
                    and (
                        (
                            bool(_clean(row.get("discharge_order")))
                            and not is_empty_template_discharge_order(row.get("discharge_order"))
                        )
                        or not discharge_narrative_issue((row,))
                    )
                    for row in discharge_rows
                )
            ):
                from ...automatic_material_scope import source_scope_query_healthy
                from ..applicability_receipt import AFFIRMATIVE_SCOPE_STATES

                prescription_rows, prescription_read_error = source_rows(
                    evidence_materials, "inpat_prescription", cache=cache
                )
                items, item_read_error = source_rows(
                    evidence_materials, "inpat_prescription_item", cache=cache
                )
                all_discharge_refs = cache.document_refs_for_indexes(
                    "discharge_record",
                    tuple(range(len(discharge_rows))),
                    snapshot=evidence_snapshot,
                )
                auto_active = _automatic_material_active()
                submitted_ok_080102 = submitted_sample_has_sources(
                    "discharge_record", *prescription_source_keys
                )
                dis_scope_080102 = bound_scope("discharge_record", evidence_materials)
                discharge_scope_ready = submitted_ok_080102 or (
                    auto_active
                    and dis_scope_080102 is not None
                    and source_scope_query_healthy(dis_scope_080102)
                    and dis_scope_080102.get("status") in AFFIRMATIVE_SCOPE_STATES
                )
                rx_obs_healthy = all(
                    observation.query_state.value not in {"error", "unavailable"}
                    and observation.completeness is not SourceCompleteness.TRUNCATED
                    for observation in evidence_snapshot.observations
                    if observation.source_key in prescription_source_keys
                )

                def _rx_scope_allows_no_med_fallback(source_key: str) -> bool:
                    scope = bound_scope(source_key, evidence_materials)
                    if scope is None:
                        return not auto_active
                    return source_scope_query_readable_or_unconfirmed_empty(scope)

                if (
                    discharge_scope_ready
                    and rx_obs_healthy
                    and not (prescription_read_error or item_read_error)
                    and not any(
                        _is_effective_discharge_prescription(row)
                        for row in prescription_rows
                    )
                    and (bool(prescription_rows) or not items)
                    and all(
                        _rx_scope_allows_no_med_fallback(source)
                        for source in prescription_source_keys
                    )
                    and len(all_discharge_refs) == len(discharge_rows)
                ):
                    ctx_drug_orders = _optional_no_med_context_rows(
                        evidence_materials, "inpat_drug_order", cache=cache
                    )
                    ctx_nondrug_orders = _optional_no_med_context_rows(
                        evidence_materials, "inpat_nondrug_order", cache=cache
                    )
                    ctx_senior_courses = (
                        senior_rows
                        if needs_courses
                        else _optional_no_med_context_rows(
                            evidence_materials, "senior_course_record", cache=cache
                        )
                    )
                    ctx_daily_courses = (
                        daily_rows
                        if needs_courses
                        else _optional_no_med_context_rows(
                            evidence_materials, "daily_course_record", cache=cache
                        )
                    )
                    if _order_sync_truncated_before_discharge(
                        discharge_time=discharge_time,
                        drug_order_rows=ctx_drug_orders,
                        nondrug_order_rows=ctx_nondrug_orders,
                        senior_course_rows=ctx_senior_courses,
                        daily_course_rows=ctx_daily_courses,
                    ):
                        final_state, reason_code = "data_gap", "source_readiness_unproven"
                    else:
                        predischarge_courses = _predischarge_window_course_rows(
                            discharge_time=discharge_time,
                            senior_course_rows=ctx_senior_courses,
                            daily_course_rows=ctx_daily_courses,
                        )
                        no_med_discharge_rows = tuple(
                            row
                            if (
                                _clean(row.get("discharge_order"))
                                and not is_empty_template_discharge_order(row.get("discharge_order"))
                            )
                            else {**dict(row), "discharge_order": _clean(row.get("record_content"))}
                            for row in discharge_rows
                        )
                        no_med_check = await verify_discharge_order_no_medications(
                            discharge_rows=no_med_discharge_rows,
                            llm_client=llm_client,
                            predischarge_course_rows=predischarge_courses,
                        )
                        extractions.append(no_med_check)
                        if no_med_check.verified:
                            selected_discharge_document_refs = all_discharge_refs
                            affirmative_no_medications = True
                        elif no_med_check.status == "rejected":
                            final_state, reason_code = "data_gap", "semantic_extraction_unresolved"
            exact_body_evidence = bool(selected_discharge_document_refs) and (
                affirmative_no_medications
                or (positive_body_defect and final_state == "non_compliant")
                or (body_only_medication_scope and final_state == "compliant")
            )
            positive_refs = ()
            if positive_body_defect and final_state == "non_compliant":
                if prescription_refs:
                    positive_refs = (*selected_discharge_document_refs, *prescription_refs)
                else:
                    positive_refs = tuple(
                        ref for index, ref in zip(
                            selected_discharge_row_indexes, selected_discharge_document_refs
                        ) if index in defective_document_indexes
                    )
            decisions.append(
                build_extended_decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        ("discharge_record",)
                        if reason_code == "trigger_absent_complete"
                        or body_only_medication_scope
                        or (reason_code == "semantic_extraction_unresolved" and not unassessed_names)
                        else ("discharge_record", *prescription_source_keys)
                    ),
                    final_state=final_state,
                    reason_code=reason_code,
                    document_refs=(
                        ()
                        if reason_code == "trigger_absent_complete"
                        and not affirmative_no_medications
                        else (*selected_discharge_document_refs, *prescription_refs)
                    ),
                    exact_document_refs=exact_body_evidence,
                    positive_document_refs=positive_refs,
                    affirmative_applicability=affirmative_no_medications,
                )
            )
            continue

        if rule_id == "LX0609-08-02-01":
            body_states: dict[tuple[str, int], str] = {}
            body_issue = ""
            qualified_body_refs: tuple[str, ...] = ()
            extraction: CourseBodyExtraction | None = None
            if (
                death_state != "present"
                and not (death_state == "unknown" and death_error)
                and not (
                    registration_error
                    or discharge_horizon_error
                    or discharge_error
                )
                and discharge_time is not None
            ):
                valid_dates = {
                    discharge_time.date(),
                    (discharge_time - timedelta(days=1)).date(),
                }
                dated_candidates = tuple(
                    (source, ordinal, row)
                    for source, rows in (
                        ("daily_course_record", daily_rows),
                        ("senior_course_record", senior_rows),
                    )
                    for ordinal, row in enumerate(rows)
                    if (value := _row_time(row)) is not None
                    and value.date() in valid_dates
                )
                if dated_candidates:
                    candidates = (
                        *dated_candidates,
                        *(
                            (source, ordinal, row)
                            for source, rows in (
                                ("daily_course_record", daily_rows),
                                ("senior_course_record", senior_rows),
                            )
                            for ordinal, row in enumerate(rows)
                            if _row_time(row) is None
                        ),
                    )
                    try:
                        body_documents, body_refs = course_body_candidate_inputs(
                            snapshot=evidence_snapshot,
                            materials=evidence_materials,
                            candidates=candidates,
                        )
                    except (ValueError, EvidenceMaterialUnavailable):
                        extraction = CourseBodyExtraction(
                            "data_gap", "source_readiness_unproven"
                        )
                    else:
                        extraction = await extract_course_body_facts(
                            body_documents, llm_client
                        )
                        body_states = {
                            key: extraction.states.get(ref, "unknown")
                            for key, ref in body_refs.items()
                        }
                        qualified_body_refs = tuple(
                            body_refs[(source, ordinal)]
                            for source, ordinal, row in dated_candidates
                            if body_states[(source, ordinal)] == "present"
                            and not _clean(row.get("document_id") or row.get("id"))
                        )[:8]
                    extractions.append(extraction)
                    body_issue = (
                        extraction.reason_code if extraction.state != "ready" else ""
                    )
            from ...material_review import source_coverage_proven

            predischarge_scope_complete = (not observed) or source_coverage_proven(
                evidence_materials, "daily_course_record", "senior_course_record"
            )
            outcome = evaluate_predischarge_course_presence(
                death_state=death_state,
                death_error=death_error,
                registration_error=(registration_error or discharge_horizon_error),
                discharge_error=discharge_error,
                discharge_time=discharge_time,
                daily_error=daily_error or course_issue,
                senior_error=senior_error,
                daily_rows=daily_rows,
                senior_rows=senior_rows,
                clinical_body_states=body_states,
                daily_scope_complete=predischarge_scope_complete,
            )
            if body_issue:
                assert extraction is not None
                outcome = PredischargeCourseOutcome(
                    "technical_error"
                    if extraction.state == "technical_error"
                    else "data_gap",
                    body_issue,
                )
            selected_course_document_ids: tuple[tuple[str, str], ...] = ()
            if outcome.display_facts is not None:
                display_facts = dict(outcome.display_facts)
                raw_selected_refs = display_facts.pop("source_document_refs", ())
                if isinstance(raw_selected_refs, (list, tuple)):
                    selected_course_document_ids = tuple(
                        (
                            _clean(item.get("source_type")),
                            _clean(item.get("source_document_id")),
                        )
                        for item in raw_selected_refs
                        if isinstance(item, Mapping)
                    )
                display.append((rule_id, display_facts))
            selected_document_refs = _selected_course_document_refs(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                selected_document_ids=selected_course_document_ids,
            )
            if outcome.final_state == "compliant":
                selected_document_refs = (
                    *selected_document_refs,
                    *qualified_body_refs,
                )[:8]
                consumed_source_keys = (
                    "daily_course_record",
                    "senior_course_record",
                )
            elif outcome.final_state == "not_applicable" and death_state == "present":
                consumed_source_keys = ("inpat_registration",)
            elif outcome.final_state == "not_applicable":
                consumed_source_keys = ("inpat_registration", "discharge_record")
            elif outcome.final_state == "non_compliant":
                consumed_source_keys = (
                    "inpat_registration",
                    "discharge_record",
                    "daily_course_record",
                    "senior_course_record",
                )
            else:
                consumed_source_keys = ()
            decisions.append(
                build_extended_decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        "inpat_registration",
                        "discharge_record",
                        "daily_course_record",
                        "senior_course_record",
                    ),
                    final_state=outcome.final_state,
                    reason_code=outcome.reason_code,
                    document_refs=_selected_course_or_consumed_source_refs(
                        snapshot=evidence_snapshot,
                        selected_document_refs=selected_document_refs,
                        consumed_source_keys=consumed_source_keys,
                    ),
                    exact_document_refs=True,
                )
            )
            continue

        if rule_id == "LX0609-08-02-02":
            if death_state == "present":
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=("inpat_registration", "death_record"),
                        final_state="not_applicable",
                        reason_code="trigger_absent_complete",
                        document_refs=fact_refs(
                            evidence_snapshot,
                            ("inpat_registration",),
                        ),
                        exact_document_refs=True,
                    )
                )
                continue
            if death_state == "unknown" and death_error:
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=("inpat_registration", "death_record"),
                        final_state="data_gap",
                        reason_code=death_error,
                        exact_document_refs=True,
                    )
                )
                continue
            source_error = discharge_horizon_error or registration_error or discharge_error
            approval_match: tuple[str, str, Mapping[str, Any], str] | None = None
            selected_course_document_ids = ()
            passage_facts: dict[str, Any] = {}
            render_display = False
            if source_error:
                final_state, reason_code = "data_gap", source_error
            elif discharge_time is None:
                if observed:
                    final_state = "data_gap"
                    reason_code = "authoritative_time_missing" if discharge_rows else "source_empty"
                else:
                    final_state, reason_code = "not_applicable", "trigger_absent_complete"
            else:
                expected_window = expected_068_window_dates(discharge_time)
                valid_dates = (
                    {datetime.fromisoformat(item).date() for item in expected_window}
                    if expected_window
                    else {
                        discharge_time.date(),
                        (discharge_time - timedelta(days=1)).date(),
                    }
                )
                discharge_date_iso = (
                    expected_window[1]
                    if expected_window
                    else discharge_time.date().isoformat()
                )
                # R4（方案 C）：删除旧 2 项自动出院正则旁路，所有出院前授权病程统一进入 LLM 语义抽取，
                # 按负责人 B1/B2/B3 口径核实上级同意、自动出院三项独立手续（支持同窗跨文书组合）与冲突。
                approval_match = None
                present = False
                undated_approvals: tuple[tuple[str, Mapping[str, Any]], ...] = ()
                approval_resolution_blocked = False
                in_window_assertions: tuple[Any, ...] = ()
                extra_selected_course_document_ids: tuple[tuple[str, str], ...] = ()
                if llm_client is not None:
                    semantic_candidates = tuple(
                        (source_key, row, row_time, time_basis, text)
                        for source_key, rows in (
                            ("daily_course_record", daily_rows),
                            ("senior_course_record", senior_rows),
                        )
                        for row in rows
                        for row_time, time_basis in (
                            resolve_predischarge_course_evaluation_time_068(
                                source_key, row
                            ),
                        )
                        if (
                            row_time is None
                            or row_time.date() in valid_dates
                        )
                        if isinstance(text := row.get("record_content"), str)
                        and text.strip()
                        and _has_course_body(row)
                        and has_substantive_course_body_068(row)
                    )
                    if semantic_candidates:
                        discharge_approval_extraction = (
                            await extract_discharge_approval(
                                tuple(
                                    DischargeApprovalInput(
                                        f"doc_{index:02d}",
                                        source_key,
                                        text,
                                        document_title=_clean(
                                            row.get("document_title") or row.get("title")
                                        ),
                                    )
                                    for index, (source_key, row, _time, _time_basis, text) in enumerate(
                                        semantic_candidates, start=1
                                    )
                                ),
                                llm_client,
                                numbered_passages=True,
                            )
                        )
                        extractions.append(discharge_approval_extraction)
                        if discharge_approval_extraction.state == "ready":
                            assertions_by_id = {
                                assertion.local_doc_id: assertion
                                for assertion in discharge_approval_extraction.assertions
                            }
                            extracted_candidates = tuple(
                                (source_key, row, row_time, time_basis, assertion)
                                for index, (source_key, row, row_time, time_basis, _text) in enumerate(
                                    semantic_candidates, start=1
                                )
                                if (assertion := assertions_by_id.get(f"doc_{index:02d}")) is not None
                            )
                            in_window_assertions = tuple(
                                assertion
                                for _, _, row_time, _, assertion in extracted_candidates
                                if row_time is not None
                            )
                            passage_spans = tuple(
                                (source_key, version, *assertion.source_span)
                                for source_key, row, _, _, assertion in extracted_candidates
                                if assertion.source_span
                                and (
                                    version := _clean(
                                        row.get("source_version_key")
                                        or row.get("document_id")
                                        or row.get("id")
                                    )
                                )
                            )
                            if passage_spans:
                                passage_facts["_approval_passages"] = passage_spans
                            # D02：先跨篇汇总已撤回/未决的自动出院事件编号，禁止单篇 active 绕过同事件撤回冲突。
                            revoked_event_ids = {
                                a.automatic_discharge_event_id
                                for _, _, _, _, a in extracted_candidates
                                if a.automatic_discharge_event_id
                                and (
                                    a.automatic_discharge_event_status == "revoked"
                                    or a.opinion == "denied"
                                )
                            }
                            uncertain_event_ids = {
                                a.automatic_discharge_event_id
                                for _, _, _, _, a in extracted_candidates
                                if a.automatic_discharge_event_id
                                and (
                                    a.automatic_discharge_event_status == "uncertain"
                                    or a.opinion == "conflicting"
                                )
                            }
                            auto_event_status_conflict = any(
                                a.automatic_discharge_event_id
                                and a.automatic_discharge_event_status == "active"
                                and a.automatic_discharge_event_id in (revoked_event_ids | uncertain_event_ids)
                                for _, _, _, _, a in extracted_candidates
                            )
                            # 1. 普通上级同意或单文书已集齐三项独立证据且未撤回/无冲突的自动出院（P0-1 纵深防御）
                            approvals = [
                                (row_time, time_basis, source_key, row, assertion.opinion)
                                for source_key, row, row_time, time_basis, assertion in extracted_candidates
                                if row_time is not None
                                and (
                                    (
                                        assertion.role == "senior"
                                        and assertion.opinion == "approved"
                                        and assertion.discharge_context not in {"automatic", "transfer"}
                                    )
                                    or (
                                        assertion.opinion == "automatic_discharge"
                                        and assertion.automatic_discharge_evidence is not None
                                        and assertion.automatic_discharge_evidence.is_complete
                                        and assertion.automatic_discharge_event_status
                                        not in {"revoked", "uncertain"}
                                        and (
                                            not assertion.automatic_discharge_event_id
                                            or assertion.automatic_discharge_event_id
                                            not in (revoked_event_ids | uncertain_event_ids)
                                        )
                                    )
                                )
                            ]
                            # 2. P0-2 跨文书同事件自动出院三项手续组合：
                            #    须同患者、同住院、同授权出院前窗、全部三项原文编号可核实，且显式具备一致的非空
                            #    automatic_discharge_event_id 与 active 状态（无撤回/冲突/未决）。
                            #    严禁仅凭同窗口直接拼接不同或未确认归属的自动出院事件。
                            auto_window_candidates = [
                                (row_time, time_basis, source_key, row, assertion)
                                for source_key, row, row_time, time_basis, assertion in extracted_candidates
                                if row_time is not None
                                and assertion.discharge_context == "automatic"
                                and assertion.automatic_discharge_evidence is not None
                                and assertion.automatic_discharge_evidence.has_any
                            ]
                            cross_doc_auto_unconfirmed = auto_event_status_conflict
                            if not approvals and auto_window_candidates:
                                active_by_event: dict[str, list[tuple[Any, str, str, Mapping[str, Any], Any]]] = {}
                                for cand in auto_window_candidates:
                                    _, _, _, _, a = cand
                                    eid = a.automatic_discharge_event_id
                                    if (
                                        eid
                                        and eid not in revoked_event_ids
                                        and eid not in uncertain_event_ids
                                        and a.automatic_discharge_event_status == "active"
                                    ):
                                        active_by_event.setdefault(eid, []).append(cand)
                                matched_event_group = None
                                for grp in active_by_event.values():
                                    has_consult = any(
                                        a.automatic_discharge_evidence.senior_consulted_passage_id
                                        for _, _, _, _, a in grp
                                        if a.automatic_discharge_evidence is not None
                                    )
                                    has_risk = any(
                                        a.automatic_discharge_evidence.risk_informed_or_dissuaded_passage_id
                                        for _, _, _, _, a in grp
                                        if a.automatic_discharge_evidence is not None
                                    )
                                    has_signed = any(
                                        a.automatic_discharge_evidence.form_signed_passage_id
                                        for _, _, _, _, a in grp
                                        if a.automatic_discharge_evidence is not None
                                    )
                                    if has_consult and has_risk and has_signed:
                                        matched_event_group = grp
                                        break
                                if matched_event_group is not None:
                                    latest_auto = max(matched_event_group, key=lambda item: item[0])
                                    group_time_basis = (
                                        "submit_time_proxy"
                                        if any(
                                            item[1] == "submit_time_proxy"
                                            for item in matched_event_group
                                        )
                                        else "business_time"
                                    )
                                    approvals.append(
                                        (
                                            latest_auto[0],
                                            group_time_basis,
                                            latest_auto[2],
                                            latest_auto[3],
                                            "automatic_discharge",
                                        )
                                    )
                                    extra_selected_course_document_ids = tuple(
                                        (sk, doc_id)
                                        for _, _, sk, r, _ in matched_event_group
                                        if (doc_id := _clean(r.get("document_id") or r.get("id")))
                                    )
                                else:
                                    # 若跨文书分散存在三项槽位但缺乏明确的同事件/不同事件归属证明（或存在 uncertain 事件），
                                    # 不得错误拼接为合规，亦不得仅凭未确认关联误判不合规，保守停在 data_gap(association_failed)。
                                    non_revoked_auto = [
                                        cand for cand in auto_window_candidates
                                        if cand[4].automatic_discharge_event_status != "revoked"
                                        and (
                                            not cand[4].automatic_discharge_event_id
                                            or cand[4].automatic_discharge_event_id not in revoked_event_ids
                                        )
                                    ]
                                    union_consult = any(
                                        a.automatic_discharge_evidence.senior_consulted_passage_id
                                        for _, _, _, _, a in non_revoked_auto
                                        if a.automatic_discharge_evidence is not None
                                    )
                                    union_risk = any(
                                        a.automatic_discharge_evidence.risk_informed_or_dissuaded_passage_id
                                        for _, _, _, _, a in non_revoked_auto
                                        if a.automatic_discharge_evidence is not None
                                    )
                                    union_signed = any(
                                        a.automatic_discharge_evidence.form_signed_passage_id
                                        for _, _, _, _, a in non_revoked_auto
                                        if a.automatic_discharge_evidence is not None
                                    )
                                    has_uncertain_status = any(
                                        a.automatic_discharge_event_status == "uncertain"
                                        for _, _, _, _, a in auto_window_candidates
                                    )
                                    has_missing_event_link = any(
                                        not a.automatic_discharge_event_id
                                        for _, _, _, _, a in non_revoked_auto
                                    )
                                    if has_uncertain_status or (
                                        len(non_revoked_auto) >= 2
                                        and union_consult
                                        and union_risk
                                        and union_signed
                                        and has_missing_event_link
                                    ):
                                        cross_doc_auto_unconfirmed = True

                            semantic_match = None
                            if approvals:
                                latest, approval_time_basis, source, approved_row, opinion = max(
                                    approvals,
                                    key=lambda item: (item[0], item[1] == "business_time"),
                                )
                                # D02：早先批准不得越过后篇上级改为附条件（conditional）或否决（denied）的决定。
                                conflict = any(
                                    (
                                        assertion.opinion == "conflicting"
                                        or (
                                            assertion.role == "senior"
                                            and assertion.opinion in {"denied", "conditional"}
                                            and row is not approved_row
                                        )
                                    )
                                    and (row_time is None or row_time >= latest)
                                    for _, row, row_time, _, assertion in extracted_candidates
                                )
                                if conflict:
                                    final_state, reason_code = "data_gap", "association_failed"
                                    approval_resolution_blocked = True
                                else:
                                    path = "automatic_discharge" if opinion == "automatic_discharge" else "senior_approval"
                                    semantic_match = (source, path, approved_row, approval_time_basis)
                            elif cross_doc_auto_unconfirmed or any(a.opinion == "conflicting" for a in in_window_assertions):
                                final_state, reason_code = "data_gap", "association_failed"
                                approval_resolution_blocked = True

                            semantic_undated = tuple(
                                (source_key, row)
                                for source_key, row, row_time, _, assertion in extracted_candidates
                                if row_time is None
                                and (
                                    (
                                        assertion.role == "senior"
                                        and assertion.opinion == "approved"
                                        and assertion.discharge_context not in {"automatic", "transfer"}
                                    )
                                    or (
                                        assertion.opinion == "automatic_discharge"
                                        and assertion.automatic_discharge_evidence is not None
                                        and assertion.automatic_discharge_evidence.is_complete
                                        and assertion.automatic_discharge_event_status
                                        not in {"revoked", "uncertain"}
                                    )
                                )
                            )
                            if semantic_match is not None:
                                approval_match = semantic_match
                                present = True
                            elif semantic_undated and not approval_resolution_blocked:
                                undated_approvals = (
                                    *undated_approvals,
                                    *(
                                        candidate
                                        for candidate in semantic_undated
                                        if all(
                                            candidate[1] is not existing[1]
                                            for existing in undated_approvals
                                        )
                                    ),
                                )
                        elif discharge_approval_extraction.state == "technical_error":
                            final_state = "technical_error"
                            reason_code = discharge_approval_extraction.reason_code
                            approval_resolution_blocked = True
                        else:
                            final_state = "data_gap"
                            reason_code = discharge_approval_extraction.reason_code
                            approval_resolution_blocked = True
                if approval_resolution_blocked:
                    pass
                elif approval_match is None and course_error:
                    final_state, reason_code = "data_gap", course_error
                elif approval_match is None and undated_approvals:
                    final_state, reason_code = "data_gap", "authoritative_time_missing"
                    selected_course_document_ids = tuple(
                        (source_key, document_id)
                        for source_key, row in undated_approvals
                        if (
                            document_id := _clean(row.get("document_id") or row.get("id"))
                        )
                    )
                    display.append(
                        (
                            rule_id,
                            {
                                "failure_kind": "senior_discharge_approval_time_missing",
                                "discharge_date": discharge_date_iso,
                                "checked_dates": tuple(
                                    sorted(item.isoformat() for item in valid_dates)
                                ),
                                "missing_time_count": len(undated_approvals),
                                **passage_facts,
                            },
                        )
                    )
                else:
                    window_rows = tuple(
                        row
                        for source_key, rows in (
                            ("daily_course_record", daily_rows),
                            ("senior_course_record", senior_rows),
                        )
                        for row in rows
                        if (rt := resolve_predischarge_course_evaluation_time_068(source_key, row)[0])
                        is not None
                        and rt.date() in valid_dates
                    )
                    window_course_count = len(window_rows)
                    missing_body_count = sum(
                        1
                        for row in window_rows
                        if not (_has_course_body(row) and has_substantive_course_body_068(row))
                    )
                    undated_substantive_rows = tuple(
                        (source_key, row)
                        for source_key, rows in (
                            ("daily_course_record", daily_rows),
                            ("senior_course_record", senior_rows),
                        )
                        for row in rows
                        if resolve_predischarge_course_evaluation_time_068(source_key, row)[0] is None
                        and _has_course_body(row)
                        and has_substantive_course_body_068(row)
                    )
                    checked_window = tuple(sorted(item.isoformat() for item in valid_dates))
                    if present:
                        final_state, reason_code = "compliant", "requirement_satisfied"
                        render_display = True
                    elif missing_body_count:
                        final_state, reason_code = "data_gap", "required_field_missing"
                        display.append(
                            (
                                rule_id,
                                {
                                    "failure_kind": "predischarge_approval_course_body_missing",
                                    "discharge_date": discharge_date_iso,
                                    "checked_dates": checked_window,
                                    "window_course_count": window_course_count,
                                    "missing_body_count": missing_body_count,
                                },
                            )
                        )
                    elif window_course_count and llm_client is None:
                        final_state, reason_code = (
                            "data_gap",
                            "semantic_extraction_unresolved",
                        )
                        display.append(
                            (
                                rule_id,
                                {
                                    "failure_kind": "predischarge_approval_semantic_not_run",
                                    "discharge_date": discharge_date_iso,
                                    "checked_dates": checked_window,
                                    "window_course_count": window_course_count,
                                },
                            )
                        )
                    elif window_course_count:
                        # P0-3 语义未决状态保护：
                        # 仅当全部相关窗内候选材料均已获得确定性语义判断（无漏返回、无空断言、无任何 unknown）
                        # 且材料覆盖完整性已获正向证明时，才允许判定缺失不合规（non_compliant）；
                        # 只要窗内存在任意未决 unknown（含 unknown+not_found、not_found+unknown、unknown+conditional 等）
                        # 或断言数量覆盖不足，必须保守待核，绝不得据此证明缺失。
                        dated_semantic_count = sum(1 for item in semantic_candidates if item[2] is not None)
                        assertions_incomplete = (
                            not in_window_assertions
                            or len(in_window_assertions) < dated_semantic_count
                        )
                        any_unknown = any(
                            assertion.opinion == "unknown" for assertion in in_window_assertions
                        )
                        has_unresolved_absence = assertions_incomplete or any_unknown
                        if has_unresolved_absence and material_review_active():
                            final_state, reason_code = "data_gap", "positive_assertion_not_explicit"
                        elif material_review_active():
                            coverage_complete, incomplete_reason = predischarge_approval_candidates_read(
                                evidence_materials
                            )
                            if coverage_complete:
                                final_state, reason_code = "non_compliant", "requirement_violated"
                                selected_course_document_ids = tuple(
                                    (source_key, document_id)
                                    for source_key, rows in (
                                        ("daily_course_record", daily_rows),
                                        ("senior_course_record", senior_rows),
                                    )
                                    for row in rows
                                    if (rt := resolve_predischarge_course_evaluation_time_068(source_key, row)[0])
                                    is not None
                                    and rt.date() in valid_dates
                                    and (
                                        document_id := _clean(
                                            row.get("document_id") or row.get("id")
                                        )
                                    )
                                )
                                render_display = True
                            else:
                                final_state, reason_code = "data_gap", incomplete_reason
                                if incomplete_reason == "source_readiness_unproven":
                                    display.append((rule_id, {
                                        "failure_kind": "predischarge_approval_coverage_unproven",
                                        "discharge_date": discharge_date_iso,
                                        "checked_dates": checked_window,
                                        "window_course_count": window_course_count,
                                    }))
                        elif observed:
                            daily_scope = bound_scope("daily_course_record", evidence_materials)
                            senior_scope = bound_scope("senior_course_record", evidence_materials)
                            if has_unresolved_absence:
                                final_state, reason_code = "data_gap", "positive_assertion_not_explicit"
                            elif undated_substantive_rows:
                                final_state, reason_code = "data_gap", "authoritative_time_missing"
                                display.append((rule_id, {
                                    "failure_kind": "senior_discharge_approval_time_missing",
                                    "discharge_date": discharge_date_iso,
                                    "checked_dates": checked_window,
                                    "missing_time_count": len(undated_substantive_rows),
                                }))
                            elif (
                                source_scope_can_judge_absence_defect(daily_scope)
                                and source_scope_can_judge_absence_defect(senior_scope)
                            ):
                                final_state, reason_code = "non_compliant", "requirement_violated"
                                selected_course_document_ids = tuple(
                                    (source_key, document_id)
                                    for source_key, rows in (
                                        ("daily_course_record", daily_rows),
                                        ("senior_course_record", senior_rows),
                                    )
                                    for row in rows
                                    if (rt := resolve_predischarge_course_evaluation_time_068(source_key, row)[0])
                                    is not None
                                    and rt.date() in valid_dates
                                    and (
                                        document_id := _clean(
                                            row.get("document_id") or row.get("id")
                                        )
                                    )
                                )
                                render_display = True
                            else:
                                final_state, reason_code = "data_gap", "source_readiness_unproven"
                                display.append((rule_id, {
                                    "failure_kind": "predischarge_approval_coverage_unproven",
                                    "discharge_date": discharge_date_iso,
                                    "checked_dates": checked_window,
                                    "window_course_count": window_course_count,
                                }))
                        elif assertions_incomplete or (
                            any_unknown
                            and any(a.opinion == "not_found" for a in in_window_assertions)
                        ):
                            final_state, reason_code = "data_gap", "positive_assertion_not_explicit"
                        elif undated_substantive_rows:
                            final_state, reason_code = "data_gap", "authoritative_time_missing"
                            display.append((rule_id, {
                                "failure_kind": "senior_discharge_approval_time_missing",
                                "discharge_date": discharge_date_iso,
                                "checked_dates": checked_window,
                                "missing_time_count": len(undated_substantive_rows),
                            }))
                        else:
                            final_state, reason_code = (
                                "non_compliant",
                                "requirement_violated",
                            )
                            selected_course_document_ids = tuple(
                                (source_key, document_id)
                                for source_key, rows in (
                                    ("daily_course_record", daily_rows),
                                    ("senior_course_record", senior_rows),
                                )
                                for row in rows
                                if (rt := resolve_predischarge_course_evaluation_time_068(source_key, row)[0])
                                is not None
                                and rt.date() in valid_dates
                                and (
                                    document_id := _clean(
                                        row.get("document_id") or row.get("id")
                                    )
                                )
                            )
                            render_display = True
                    elif undated_substantive_rows:
                        final_state, reason_code = "data_gap", "authoritative_time_missing"
                        selected_course_document_ids = tuple(
                            (source_key, document_id)
                            for source_key, row in undated_substantive_rows
                            if (
                                document_id := _clean(
                                    row.get("document_id") or row.get("id")
                                )
                            )
                        )
                        display.append(
                            (
                                rule_id,
                                {
                                    "failure_kind": "senior_discharge_approval_time_missing",
                                    "discharge_date": discharge_date_iso,
                                    "checked_dates": checked_window,
                                    "missing_time_count": len(undated_substantive_rows),
                                },
                            )
                        )
                    else:
                        final_state, reason_code = "data_gap", "source_empty"
                        display.append(
                            (
                                rule_id,
                                {
                                    "failure_kind": "predischarge_approval_window_course_missing",
                                    "discharge_date": discharge_date_iso,
                                    "checked_dates": checked_window,
                                    "window_course_count": 0,
                                },
                            )
                        )
                if render_display:
                    approval_facts: dict[str, Any] = {}
                    if approval_match is not None:
                        approval_facts["approval_path"] = approval_match[1]
                        if approval_match[3] == "submit_time_proxy":
                            approval_facts["approval_time_basis"] = "submit_time_proxy"
                        document_id = _clean(
                            approval_match[2].get("document_id")
                            or approval_match[2].get("id")
                        )
                        if extra_selected_course_document_ids:
                            selected_course_document_ids = extra_selected_course_document_ids
                        elif document_id:
                            selected_course_document_ids = (
                                (approval_match[0], document_id),
                            )
                    display.append(
                        (
                            rule_id,
                            {
                                (
                                    "verification_kind"
                                    if present
                                    else "failure_kind"
                                ): (
                                    "senior_discharge_approval_present"
                                    if present
                                    else "senior_discharge_approval_missing"
                                ),
                                "discharge_date": discharge_date_iso,
                                "checked_dates": tuple(
                                    sorted(item.isoformat() for item in valid_dates)
                                ),
                                "checked_source": (
                                    approval_match[0]
                                    if approval_match is not None
                                    else "daily_course_record,senior_course_record"
                                ),
                                "approval_present": present,
                                **approval_facts,
                                **passage_facts,
                                **(
                                    {"window_course_count": window_course_count}
                                    if not present and window_course_count
                                    else {}
                                ),
                            },
                        )
                    )
            selected_document_refs = _selected_course_document_refs(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                selected_document_ids=selected_course_document_ids,
            )
            if final_state == "compliant" and approval_match is not None:
                consumed_source_keys = (approval_match[0],)
            elif final_state == "not_applicable":
                consumed_source_keys = ("inpat_registration", "discharge_record")
            elif final_state == "non_compliant":
                consumed_source_keys = ("daily_course_record", "senior_course_record")
            else:
                consumed_source_keys = ()
            decisions.append(
                build_extended_decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        "inpat_registration",
                        "discharge_record",
                        "daily_course_record",
                        "senior_course_record",
                    ),
                    final_state=final_state,
                    reason_code=reason_code,
                    document_refs=_selected_course_or_consumed_source_refs(
                        snapshot=evidence_snapshot,
                        selected_document_refs=selected_document_refs,
                        consumed_source_keys=consumed_source_keys,
                    ),
                    exact_document_refs=True,
                )
            )
            continue

    return ExtendedDocumentFamilyOutcome(
        decisions=tuple(decisions),
        display_facts=tuple(display),
        pending_results=tuple(pending_results),
        llm_call_count=sum(item.llm_call_count for item in extractions),
        prompt_tokens=sum(item.prompt_tokens for item in extractions),
        completion_tokens=sum(item.completion_tokens for item in extractions),
        total_tokens=sum(item.total_tokens for item in extractions),
        api_time=sum(item.api_time for item in extractions),
    )


__all__ = [
    "DISCHARGE_PENDING_DEFINITION_RULE_IDS",
    "DISCHARGE_RULE_IDS",
    "execute_discharge_family",
]
