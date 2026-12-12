"""LX0609 出院规则族执行模块（08-01-01 / 08-01-02 / 08-01-03 / 08-01-05 / 08-02-01 / 08-02-02）。

从 `native_extended_document_execution.py` 拆出，围绕同一出院时间、死亡排他门控、
出院记录/带药/诊疗经过/出院前病程与同意出院规则独立执行，不反向依赖总调度模块。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Sequence

from ...automatic_material_scope import source_scope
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
from ..source_evidence_reader import authoritative_document_time_value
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
from .discharge_documentation import evaluate_discharge_documentation_timeliness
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
    DEATH_MARKERS,
    EXPLICIT_ALIVE_DISCHARGE_MARKERS,
    ExtendedDocumentFamilyOutcome,
    build_extended_decision,
    course_body_candidate_inputs,
    death_context,
    discharge_time as resolve_discharge_time,
    discharge_time_with_source,
    fact_refs,
    is_ghost_death_row,
    resolve_horizon_rows,
    row_text,
    source_rows,
)
from .rule_076 import death_times_from_body
from .shared import _clean, _parse_datetime, _row_time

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
_DEATH_EXCLUSION_RULE_IDS = frozenset(
    {
        "LX0609-08-01-01",
        "LX0609-08-01-02",
        "LX0609-08-01-05",
        "LX0609-08-02-01",
        "LX0609-08-02-02",
    }
)
_VOID_DEATH_STATUS_PATTERN = re.compile(
    r"作废|撤销|取消|已删除|void|cancel|deleted",
    re.IGNORECASE,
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
_EMPTY_DISCHARGE_ORDER_TEMPLATE_PATTERN = re.compile(
    r"(?:随访方式|随访周期|随访日期|出院医嘱|出院带药|注意事项)\s*[:：]?"
)
_AUTOMATIC_DISCHARGE_PATTERN = re.compile(r"自动出院")
_SENIOR_PHYSICIAN_CONSULTED_PATTERN = re.compile(
    r"(?:请示|报请|报告).{0,12}"
    r"(?:上级医师|上级医生|主治医师|副主任医师|主任医师|[\u4e00-\u9fff]{1,4}(?:主任|主治))"
)
_AUTOMATIC_DISCHARGE_SIGNED_PATTERN = re.compile(
    r"(?:签署|签订|签字|签)[《\"“]?自动出院(?:书|协议|知情同意书|告知书)[》\"”]?"
)
_AUTOMATIC_DISCHARGE_UNSIGNED_PATTERN = re.compile(
    r"(?:未|未予|尚未|拒绝|拒不).{0,8}"
    r"(?:签署|签订|签字|签)[《\"“]?自动出院(?:书|协议|知情同意书|告知书)"
)
# 院方口径（2026-10-10）：片剂、胶囊、糖浆（及名称已写明口服的制剂）未写给药途径时按剂型
# 默认口服；2026-10-20 用户确认口服颗粒剂沿用该口径，外用、冲洗等用途不推定。
_ORAL_DOSAGE_FORM_PATTERN = re.compile(r"(?:片|胶囊|糖浆|口服液|口服溶液|颗粒)")
_NON_ORAL_TABLET_PATTERN = re.compile(r"(?:舌下片|含片|阴道片|泡腾片|贴片)")
_NON_ORAL_GRANULE_PATTERN = re.compile(
    r"(?:外用|外洗|冲洗|含漱|漱口|灌肠|阴道|直肠|外敷|湿敷)"
)


def _discharge_approval_path(
    row: Mapping[str, Any],
    *,
    source_key: str,
) -> str | None:
    text = row_text(row)
    if not text:
        return None

    if (
        _AUTOMATIC_DISCHARGE_PATTERN.search(text)
        and _affirmative_discharge_clause(text, _SENIOR_PHYSICIAN_CONSULTED_PATTERN)
        and _affirmative_discharge_clause(text, _AUTOMATIC_DISCHARGE_SIGNED_PATTERN)
        and not _AUTOMATIC_DISCHARGE_UNSIGNED_PATTERN.search(text)
    ):
        return "automatic_discharge"

    # 上级同意出院一律交模型抽取，不再由正则直接认定（用户口径 2026-10-22）。
    return None


def _affirmative_discharge_clause(text: str, pattern: re.Pattern[str]) -> bool:
    """只接受同分句已发生事实，否定、计划及既往叙述不能证明本次已完成。"""
    # 比较局部情态的先后，允许“已”后有方式修饰，后续否定/计划仍覆盖肯定。
    pending_action = re.compile(r"未|无|不|拒绝|拟|计划|准备|待|取消|撤销")
    # “现”只接受动作前的现行表达，不将发现/出现等复合词尾字视为时态。
    completed_action = re.compile(r"已经?|(?<![发出体实呈表再显])现(?:行)?\s*$")
    history = re.compile(r"既往|此前|曾经|曾")
    current_scope = re.compile(r"本次|此次|今日|目前|现在|现")
    for clause in re.split(r"[，,。；;\n]|但是|但|然而|不过", text):
        for match in pattern.finditer(clause):
            prefix = clause[: match.start()]
            pending = tuple(pending_action.finditer(prefix))
            completed = tuple(completed_action.finditer(prefix))
            if pending and (not completed or pending[-1].start() > completed[-1].start()):
                continue
            histories = tuple(history.finditer(prefix))
            currents = tuple(current_scope.finditer(prefix))
            if histories and (not currents or currents[-1].start() < histories[-1].start()):
                continue
            return True
    return False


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


def _affirmative_death_record_refs(
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    registration_rows: Sequence[Mapping[str, Any]],
) -> tuple[tuple[str, ...], bool]:
    """返回明确死亡证据及日期/时刻是否矛盾。"""
    from ..basic_timeliness_facts import (
        parse_authoritative_date,
        parse_authoritative_datetime,
    )

    try:
        records = materials.document_rows("death_record", snapshot=snapshot)
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return (), False
    dates: set[date] = set()
    times: set[datetime] = set()
    proof: list[str] = []
    unparseable = False
    invalid_identity = False
    seen_death_docs: dict[str, dict[str, Any]] = {}
    for ref, row in (*records, *(("", row) for row in registration_rows)):
        if ref:
            if row.get("validation_material_state") in {"held", "version_review"}:
                invalid_identity = True
                continue
            status_text = _clean(row.get("document_status"))
            if status_text and _VOID_DEATH_STATUS_PATTERN.search(status_text):
                invalid_identity = True
                continue
            doc_id = _clean(row.get("document_id") or row.get("id"))
            if doc_id:
                normalized_row = dict(row)
                previous = seen_death_docs.get(doc_id)
                if previous is not None and previous != normalized_row:
                    return (), True
                seen_death_docs[doc_id] = normalized_row
        row_times: list[datetime] = []
        row_dates: list[date] = []
        for field in ("death_datetime", "death_time"):
            value = row.get(field)
            if not _clean(value):
                continue
            if (moment := parse_authoritative_datetime(value)) is not None:
                row_times.append(moment)
            elif (day := parse_authoritative_date(value)) is not None:
                row_dates.append(day)
            else:
                unparseable = True
        if ref:
            row_times.extend(
                moment
                for value in death_times_from_body(row)
                if (moment := parse_authoritative_datetime(value)) is not None
            )
        times.update(row_times)
        dates.update((*row_dates, *(moment.date() for moment in row_times)))
        if ref and (row_times or row_dates):
            proof.append(ref)
    conflict = len(dates) > 1 or len(times) > 1
    return (
        () if conflict or unparseable or invalid_identity or len(proof) > 128 else tuple(proof)
    ), conflict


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


def _is_empty_template_discharge_order(value: Any) -> bool:
    cleaned = _clean(value)
    if not cleaned:
        return True
    stripped = _EMPTY_DISCHARGE_ORDER_TEMPLATE_PATTERN.sub("", cleaned)
    stripped = re.sub(r"[\s:：。，,;；、\-_/]+", "", stripped)
    return not stripped


def _is_empty_discharge_shell_for_course(row: Mapping[str, Any]) -> bool:
    """判断出院记录是否为无诊疗正文的空壳行（避免 08-01-05 对空壳误判不合规）。"""

    narrative_fields = (
        "record_content",
        "treatment_course",
        "admission_condition",
        "discharge_condition",
        "discharge_sympton_condition",
        "positive_assist_exam",
        "condition_transform",
    )
    if not any(_clean(row.get(field)) for field in narrative_fields):
        return _is_empty_template_discharge_order(row.get("discharge_order"))
    if (
        "record_content" in row
        and not _clean(row.get("record_content"))
        and not _clean(row.get("treatment_course"))
    ):
        return True
    return False


def _is_empty_body_discharge_row(row: Mapping[str, Any]) -> bool:
    """判断出院记录正文是否缺失（用于 08-01-02 防止对空正文壳行误报漏写带药）。"""

    if row.get("discharge_medications") is not None:
        return False
    if "record_content" in row and not _clean(row.get("record_content")):
        return True
    return not _clean(row.get("record_content")) and _is_empty_template_discharge_order(
        row.get("discharge_order")
    )


@dataclass(frozen=True)
class _FormalDischargeMedication:
    display_name: str
    identity_names: tuple[str, ...]
    alias_pairs: tuple[tuple[str, str], ...] = ()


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
    eligible = {
        _clean(row.get("prescription_id"))
        for row in prescriptions
        if _clean(row.get("prescription_id"))
        and _is_effective_discharge_prescription(row)
    }
    if not eligible:
        return (), "", 0
    items, item_error = source_rows(materials, "inpat_prescription_item", cache=cache)
    if item_error:
        return (), "source_unavailable", 0
    result: list[_FormalDischargeMedication] = []
    seen_item_ids: set[str] = set()
    unnamed = 0
    for item in items:
        if (
            _clean(item.get("prescription_id")) not in eligible
            or _clean(item.get("is_deleted")).lower() in {"1", "true"}
        ):
            continue
        item_id = _clean(item.get("prescription_item_id"))
        if item_id and item_id in seen_item_ids:
            continue
        if item_id:
            seen_item_ids.add(item_id)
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
        # 只保留同一有效处方明细直接证明的通用名、商品名关系。
        pairs = ((names[0], names[1]),) if len(names) == 2 else ()
        existing_index = next(
            (
                index
                for index, existing in enumerate(result)
                if set(existing.identity_names) & set(names)
            ),
            None,
        )
        if existing_index is None:
            result.append(_FormalDischargeMedication(names[0], names, pairs))
        else:
            existing = result[existing_index]
            result[existing_index] = _FormalDischargeMedication(
                existing.display_name,
                tuple(dict.fromkeys((*existing.identity_names, *names))),
                tuple(dict.fromkeys((*existing.alias_pairs, *pairs))),
            )
    if unnamed:
        return tuple(result), "identity_missing", unnamed
    if len(result) > 20:
        return (), "too_many_items", len(result)
    return tuple(result), "", 0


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
        has_discharge_instruction = True
        if _is_empty_template_discharge_order(value) or not _DISCHARGE_MEDICATION_SIGNAL_PATTERN.search(value):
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
        items, error, indexes = _structured_discharge_medications((row,))
        text = _clean(row.get("discharge_order"))
        has_structure = row.get("discharge_medications") is not None
        if not (text or has_structure):
            continue
        has_advice = True
        # 正式药名也可单独出现在医嘱中，这份医嘱须进入逐药核对范围。
        named_in_text = not indexes and bool(prescriptions) and bool(
            _reconcile_formal_discharge_medications((), prescriptions, (text,))[1]
        )
        if not (indexes or named_in_text):
            continue
        selected.append(index)
        if has_structure and error:
            invalid_structured = True
        elif error or named_in_text:
            raw_texts[index] = text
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

    needs_courses = bool({"LX0609-08-02-01", "LX0609-08-02-02"}.intersection(executable_set))
    daily_rows, daily_error = (
        source_rows(evidence_materials, "daily_course_record", cache=cache)
        if needs_courses
        else ((), "")
    )
    daily_scope_complete = (
        evidence_materials.permits_absence("daily_course_record")
        if needs_courses
        else True
    )
    senior_rows, senior_error = (
        source_rows(evidence_materials, "senior_course_record", cache=cache)
        if needs_courses
        else ((), "")
    )

    death_state, _death_time = death_context(
        registration_rows=registration_rows,
        death_rows=death_rows,
        discharge_rows=discharge_rows,
    )
    death_discharge_exclusion_refs: tuple[str, ...] = ()
    conflicting_death_time = False
    conflicting_discharge_outcome = False
    conflicting_discharge_condition = False
    if _DEATH_EXCLUSION_RULE_IDS.intersection(executable_set) and death_state == "present":
        death_discharge_exclusion_refs, conflicting_death_time = (
            _affirmative_death_record_refs(
                evidence_snapshot, evidence_materials, registration_rows
            )
        )
        conflicting_discharge_outcome = bool(death_discharge_exclusion_refs) and any(
            any(
                marker in _clean(row.get(field))
                for marker in EXPLICIT_ALIVE_DISCHARGE_MARKERS
            )
            and not any(marker in _clean(row.get(field)) for marker in DEATH_MARKERS)
            for row in registration_rows
            for field in ("patient_status", "discharge_status", "discharge_type")
        )
        conflicting_discharge_condition = bool(death_discharge_exclusion_refs) and any(
            _clean(row.get("discharge_condition")) in {"治愈", "好转", "未愈", "存活"}
            for row in discharge_rows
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

    for rule_id in selected:
        if rule_id == "LX0609-08-01-03":
            pending_results.append(build_luxian_0609_pending_definition_result(rule_id))
            continue

        if rule_id == "LX0609-08-01-05":
            outcome_conflict = (
                conflicting_discharge_outcome or conflicting_discharge_condition
            )
            if outcome_conflict or conflicting_death_time or death_state == "conflict":
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(
                            "inpat_registration",
                            "death_record",
                            *(
                                ("discharge_record",)
                                if conflicting_discharge_condition
                                else ()
                            ),
                        ),
                        final_state="data_gap",
                        reason_code=(
                            "association_failed"
                            if outcome_conflict
                            else "authoritative_time_conflict"
                        ),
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
            if death_error == "source_truncated" and not discharge_rows:
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=("death_record",),
                        final_state="data_gap",
                        reason_code="source_truncated",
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
            if (
                death_discharge_exclusion_refs
                and not (death_error or registration_error or discharge_error)
                and (source_scope("inpat_registration") or {}).get("status")
                not in {"table_missing", "columns_missing"}
                and (source_scope("discharge_record") or {}).get("status")
                not in {"table_missing", "columns_missing"}
            ):
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(),
                        final_state="not_applicable",
                        reason_code="eligibility_not_met",
                        document_refs=death_discharge_exclusion_refs,
                        exact_document_refs=True,
                        affirmative_applicability=True,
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
            if death_state == "present" and not (
                death_error or registration_error or discharge_error
            ):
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
                    _is_empty_discharge_shell_for_course(row) for row in discharge_rows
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
                    document_refs=course_content_extraction.refs,
                    exact_document_refs=bool(course_content_extraction.refs),
                )
            )
            display.append((rule_id, course_content_extraction.facts))
            continue

        if rule_id in _ORDINARY_DISCHARGE_RULE_IDS:
            outcome_conflict = (
                conflicting_discharge_outcome or conflicting_discharge_condition
            )
            if outcome_conflict or conflicting_death_time or death_state == "conflict":
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(
                            "inpat_registration",
                            "death_record",
                            *(
                                ("discharge_record",)
                                if conflicting_discharge_condition
                                else ()
                            ),
                        ),
                        final_state="data_gap",
                        reason_code=(
                            "association_failed"
                            if outcome_conflict
                            else "authoritative_time_conflict"
                        ),
                    )
                )
                continue
            if (
                death_discharge_exclusion_refs
                and not (death_error or registration_error or discharge_error)
                and (source_scope("inpat_registration") or {}).get("status")
                not in {"table_missing", "columns_missing"}
            ):
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(),
                        final_state="not_applicable",
                        reason_code="trigger_absent_complete",
                        document_refs=death_discharge_exclusion_refs,
                        exact_document_refs=True,
                        affirmative_applicability=True,
                    )
                )
                continue

        if rule_id == "LX0609-08-01-01":
            discharge_horizon_error = (
                horizon_error
                if horizon_error in BLOCKING_DISCHARGE_HORIZON_ERRORS
                else ""
            )
            registration_discharge_times = _registration_discharge_times(
                registration_rows
            )
            registration_time_conflicts = (
                registration_discharge_times
                if len(registration_discharge_times) > 1
                else ()
            )
            discharge_time, discharge_time_source = discharge_time_with_source(
                registration_rows,
                discharge_rows,
                horizon_rows,
                discharge_horizon_error,
            )
            if discharge_time_source == "evaluation_context.horizon":
                registration_time_conflicts = ()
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
            has_explicit_late_document = (
                outcome.reason_code == "threshold_exceeded"
                and outcome.display_facts is not None
                and any(
                    _clean(row.get("record_content") or row.get("content"))
                    and (
                        completion := _parse_datetime(
                            authoritative_document_time_value(row)
                        )
                    )
                    is not None
                    and completion.isoformat(sep=" ")
                    == outcome.display_facts["record_time"]
                    for row in discharge_rows
                )
            )
            if (
                (outcome.final_state == "compliant" or has_explicit_late_document)
                and discharge_document_refs
                and discharge_time_source
                in {
                    "evaluation_context.horizon",
                    "discharge_record.discharge_datetime",
                    "discharge_record.discharge_time",
                }
                and (source_scope("inpat_registration") or {}).get("status")
                == "empty_unconfirmed"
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
            conflicting_discharge_prescription = bool(
                death_discharge_exclusion_refs and formal_prescription_medications
            )
            outcome_conflict = (
                conflicting_discharge_outcome
                or conflicting_discharge_condition
                or conflicting_discharge_prescription
            )
            if outcome_conflict or conflicting_death_time or death_state == "conflict":
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(
                            "inpat_registration",
                            "death_record",
                            *(
                                ("discharge_record",)
                                if conflicting_discharge_condition
                                else ()
                            ),
                            *(
                                ("inpat_prescription", "inpat_prescription_item")
                                if conflicting_discharge_prescription
                                else ()
                            ),
                        ),
                        final_state="data_gap",
                        reason_code=(
                            "association_failed"
                            if outcome_conflict
                            else "authoritative_time_conflict"
                        ),
                    )
                )
                continue
            if death_error == "source_truncated" and not discharge_rows:
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=("death_record",),
                        final_state="data_gap",
                        reason_code="source_truncated",
                    )
                )
                continue
            if (
                death_discharge_exclusion_refs
                and not (death_error or registration_error or discharge_error)
                and formal_prescription_error != "source_truncated"
                and (source_scope("inpat_registration") or {}).get("status")
                not in {"table_missing", "columns_missing"}
                and (source_scope("discharge_record") or {}).get("status")
                not in {"table_missing", "columns_missing"}
            ):
                decisions.append(
                    build_extended_decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(),
                        final_state="not_applicable",
                        reason_code="trigger_absent_complete",
                        document_refs=death_discharge_exclusion_refs,
                        exact_document_refs=True,
                        affirmative_applicability=True,
                    )
                )
                continue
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
            body_only_medication_scope = (
                any(
                    _clean(row.get("discharge_order_source")).startswith(
                        "record_content:"
                    )
                    for row in discharge_rows
                )
                and not formal_prescription_medications
                and formal_prescription_error == "source_unavailable"
                and all(
                    observation.query_state.value in {"unavailable", "empty"}
                    for observation in evidence_snapshot.observations
                    if observation.source_key in prescription_source_keys
                )
            )
            normal_empty_prescriptions = all(
                (source_scope(source) or {}).get("status") == "empty_unconfirmed"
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
            missing_drug_names: list[str] = []
            unassessed_names: list[str] = []
            if not medication_error and not formal_prescription_error:
                missing_drug_names, unassessed_names = _reconcile_formal_discharge_medications(
                    medications, formal_prescription_medications, advice_texts,
                )
                if not all_names_assessed:
                    missing_drug_names = []
                if missing_drug_names:
                    missing_fields.add("drug_name")
                    positive_body_defect = False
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
                        _is_empty_template_discharge_order(row.get("discharge_order"))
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
                        (source_scope(source) or {}).get("status")
                        not in {"table_missing", "columns_missing"}
                        for source in prescription_source_keys
                    )
                )
            exact_body_evidence = bool(selected_discharge_document_refs) and (
                affirmative_no_medications
                or (positive_body_defect and final_state == "non_compliant")
                or (body_only_medication_scope and final_state == "compliant")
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
                        else selected_discharge_document_refs
                    ),
                    exact_document_refs=exact_body_evidence,
                    positive_document_refs=(
                        tuple(
                            ref for index, ref in zip(
                                selected_discharge_row_indexes, selected_discharge_document_refs
                            ) if index in defective_document_indexes
                        )
                        if positive_body_defect and final_state == "non_compliant"
                        else ()
                    ),
                    affirmative_applicability=affirmative_no_medications,
                )
            )
            continue

        if rule_id == "LX0609-08-02-01":
            discharge_horizon_error = (
                horizon_error
                if horizon_error in BLOCKING_DISCHARGE_HORIZON_ERRORS
                else ""
            )
            course_discharge_time = resolve_discharge_time(
                registration_rows,
                discharge_rows,
                horizon_rows,
                discharge_horizon_error,
            )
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
                    or daily_error
                    or senior_error
                )
                and course_discharge_time is not None
            ):
                valid_dates = {
                    course_discharge_time.date(),
                    (course_discharge_time - timedelta(days=1)).date(),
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
            outcome = evaluate_predischarge_course_presence(
                death_state=death_state,
                death_error=death_error,
                registration_error=(registration_error or discharge_horizon_error),
                discharge_error=discharge_error,
                discharge_time=resolve_discharge_time(
                    registration_rows,
                    discharge_rows,
                    horizon_rows,
                    discharge_horizon_error,
                ),
                daily_error=daily_error,
                senior_error=senior_error,
                daily_rows=daily_rows,
                senior_rows=senior_rows,
                clinical_body_states=body_states,
                daily_scope_complete=daily_scope_complete,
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
            discharge_horizon_error = (
                horizon_error
                if horizon_error in BLOCKING_DISCHARGE_HORIZON_ERRORS
                else ""
            )
            source_error = (
                discharge_horizon_error or registration_error or discharge_error
            )
            discharge_time = resolve_discharge_time(
                registration_rows,
                discharge_rows,
                horizon_rows,
                discharge_horizon_error,
            )
            approval_match: tuple[str, str, Mapping[str, Any]] | None = None
            selected_course_document_ids = ()
            passage_facts: dict[str, Any] = {}
            render_display = False
            if source_error:
                final_state, reason_code = "data_gap", source_error
            elif discharge_time is None:
                final_state, reason_code = "not_applicable", "trigger_absent_complete"
            else:
                valid_dates = {
                    discharge_time.date(),
                    (discharge_time - timedelta(days=1)).date(),
                }
                approval_match = next(
                    (
                        (source_key, approval_path, row)
                        for source_key, rows in (
                            ("daily_course_record", daily_rows),
                            ("senior_course_record", senior_rows),
                        )
                        for row in rows
                        if _row_time(row) is not None
                        and _row_time(row).date() in valid_dates
                        if (
                            approval_path := _discharge_approval_path(
                                row,
                                source_key=source_key,
                            )
                        )
                    ),
                    None,
                )
                present = approval_match is not None
                # 已识别的同意出院意见若缺时间，只能说明无法确认窗口，不能说未读到意见。
                undated_approvals = (
                    tuple(
                        (source_key, row)
                        for source_key, rows in (
                            ("daily_course_record", daily_rows),
                            ("senior_course_record", senior_rows),
                        )
                        for row in rows
                        if _row_time(row) is None
                        and _discharge_approval_path(row, source_key=source_key)
                    )
                    if not present
                    else ()
                )
                approval_resolution_blocked = False
                if approval_match is None and (daily_error or senior_error):
                    final_state, reason_code = (
                        "data_gap",
                        daily_error or senior_error,
                    )
                    approval_resolution_blocked = True
                elif not present and not undated_approvals and llm_client is not None:
                    semantic_candidates = tuple(
                        (source_key, row, _row_time(row), text)
                        for source_key, rows in (
                            ("daily_course_record", daily_rows),
                            ("senior_course_record", senior_rows),
                        )
                        for row in rows
                        if (
                            _row_time(row) is None
                            or _row_time(row).date() in valid_dates
                        )
                        if isinstance(text := row.get("record_content"), str)
                        and text.strip()
                        and _has_course_body(row)
                    )
                    if semantic_candidates:
                        discharge_approval_extraction = (
                            await extract_discharge_approval(
                                tuple(
                                    DischargeApprovalInput(
                                        f"doc_{index:02d}", source_key, text
                                    )
                                    for index, (source_key, _row, _time, text) in enumerate(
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
                                (source_key, row, row_time, assertion)
                                for index, (source_key, row, row_time, _text) in enumerate(
                                    semantic_candidates, start=1
                                )
                                if (assertion := assertions_by_id.get(f"doc_{index:02d}")) is not None
                            )
                            passage_spans = tuple(
                                (source_key, version, *assertion.source_span)
                                for source_key, row, _, assertion in extracted_candidates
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
                            semantic_match = next(
                                (
                                    (source_key, "senior_approval", row)
                                    for source_key, row, row_time, assertion in extracted_candidates
                                    if row_time is not None
                                    and assertion.role == "senior"
                                    and assertion.opinion == "approved"
                                ),
                                None,
                            )
                            semantic_undated = tuple(
                                (source_key, row)
                                for source_key, row, row_time, assertion in extracted_candidates
                                if row_time is None
                                and assertion.role == "senior"
                                and assertion.opinion == "approved"
                            )
                            if semantic_match is not None:
                                approval_match = semantic_match
                                present = True
                            elif semantic_undated:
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
                            # 08-02-02 规则合同（luxian_0609_rule_master_v1 / engine_judgment_v1）
                            # 仅定义窗口内文书完整核验后的合规/不合规口径，未授权在同批存在补核失败文书
                            # （failed_doc_ids 非空）时仅凭其他已核验断言（assertions）自行推定合规；
                            # 因此保留 technical_error 待复核/重跑，新口径须按规则总表要求单独确认验收。
                            final_state = "technical_error"
                            reason_code = discharge_approval_extraction.reason_code
                            approval_resolution_blocked = True
                        else:
                            final_state = "data_gap"
                            reason_code = discharge_approval_extraction.reason_code
                            approval_resolution_blocked = True
                if approval_resolution_blocked:
                    pass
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
                                "discharge_date": discharge_time.date().isoformat(),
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
                        for rows in (daily_rows, senior_rows)
                        for row in rows
                        if _row_time(row) is not None
                        and _row_time(row).date() in valid_dates
                    )
                    window_course_count = len(window_rows)
                    missing_body_count = sum(1 for row in window_rows if not _has_course_body(row))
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
                                    "discharge_date": discharge_time.date().isoformat(),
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
                                    "discharge_date": discharge_time.date().isoformat(),
                                    "checked_dates": checked_window,
                                    "window_course_count": window_course_count,
                                },
                            )
                        )
                    elif window_course_count and not daily_scope_complete:
                        final_state, reason_code = "data_gap", "source_readiness_unproven"
                        display.append(
                            (
                                rule_id,
                                {
                                    "failure_kind": "predischarge_approval_coverage_unproven",
                                    "discharge_date": discharge_time.date().isoformat(),
                                    "checked_dates": checked_window,
                                    "window_course_count": window_course_count,
                                },
                            )
                        )
                    elif window_course_count:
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
                            if _row_time(row) is not None
                            and _row_time(row).date() in valid_dates
                            and (
                                document_id := _clean(
                                    row.get("document_id") or row.get("id")
                                )
                            )
                        )
                        render_display = True
                    else:
                        final_state, reason_code = "data_gap", "source_empty"
                        display.append(
                            (
                                rule_id,
                                {
                                    "failure_kind": "predischarge_approval_window_course_missing",
                                    "discharge_date": discharge_time.date().isoformat(),
                                    "checked_dates": checked_window,
                                    "window_course_count": 0,
                                },
                            )
                        )
                if render_display:
                    approval_facts: dict[str, Any] = {}
                    if approval_match is not None:
                        approval_facts["approval_path"] = approval_match[1]
                        document_id = _clean(
                            approval_match[2].get("document_id")
                            or approval_match[2].get("id")
                        )
                        if document_id:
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
                                "discharge_date": discharge_time.date().isoformat(),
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
