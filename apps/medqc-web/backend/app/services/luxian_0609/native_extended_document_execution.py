"""第一阶段新增的确定性文书规则。

本执行器只消费同一个 Evidence Snapshot/Material Store，不调用旧四川规则，
也不从自由文本结论反推状态。
"""

from __future__ import annotations

from ..automatic_material_scope import source_scope
from ..llm_token_budget import budget_guarded_executor

import asyncio
from collections import Counter

import logging
import re
import sys
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from app.core.execution_timing import measure_stage, timing_labels
from .evaluation_horizon import after_frozen_horizon, frozen_window_is_mature
from .phase_scope import build_luxian_0609_pending_definition_result

from .decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from .continuity_evidence_selection import (
    bind_consumed_continuity_document_rows,
    bind_consultation_evidence,
    bind_handoff_evidence,
    bind_transfer_evidence,
)
from .evidence_material import (
    EvidenceMaterialReadCache,
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot, SourceCompleteness
from .extended_document.diagnosis_scope_extraction import extract_diagnosis_scope
from .extended_document.discharge_diagnosis_equivalence import (
    extract_discharge_diagnosis_equivalence,
    map_equivalent_diagnoses as _map_equivalent_diagnoses,
    split_numbered_diagnoses,
)
from .extended_document.invasive_procedure_record import (
    RECORD_WINDOW_DAYS as INVASIVE_RECORD_WINDOW_DAYS,
    candidate_order_rows as _invasive_candidate_order_rows,
    check_invasive_procedure_records,
    map_orders_to_invasive_catalog,
    merge_triggers as _merge_invasive_triggers,
    order_triggers as _invasive_order_triggers,
    trigger_key as _invasive_trigger_key,
)
from .extended_document.death_discussion import (
    evaluate_death_discussion_timeliness,
)
from .extended_document.consultation_timeliness import (
    evaluate_consultation_timeliness,
)
from .extended_document.diagnosis_change_extraction import (
    DiagnosisChangeDocumentInput,
    extract_diagnosis_change_documentation,
)
from .extended_document.antimicrobial_action_extraction import (
    antimicrobial_names_in as _antimicrobial_names_in,
)
from .extended_document.transfusion_performance_extraction import extract_transfusion_performance
from .transfusion_course_presence import classify_transfusion_course_records, select_transfusion_course_candidates
from .extended_document.physician_handoff import evaluate_physician_handoff
from .extended_document.rule_076 import death_time_from_body, evaluate_rule_076
from .extended_document.shared import _clean, _parse_datetime, _row_time, row_time_upper_bound
from .extended_document.transfer_documentation import (
    evaluate_transfer_documentation,
)
from .extended_document_critical_value import CRITICAL_VALUE_RULE_IDS
from .extended_document.antimicrobial_family import (
    ANTIMICROBIAL_RULE_IDS,
    execute_antimicrobial_family,
)
from .extended_document.critical_value_family import (
    execute_critical_value_family,
)
from .extended_document.discharge_family import (
    DISCHARGE_RULE_IDS,
    execute_discharge_family,
)
from .extended_document.postoperative_family import (
    POSTOPERATIVE_RULE_IDS,
    execute_postoperative_family,
)
from .extended_document.family_runtime import (
    ALIVE_DISCHARGE_MARKERS as _ALIVE_DISCHARGE_MARKERS,
    DEATH_MARKERS as _DEATH_MARKERS,
    EXPLICIT_ALIVE_DISCHARGE_MARKERS as _EXPLICIT_ALIVE_DISCHARGE_MARKERS,
    GHOST_DEATH_RECORD_SUBSTANTIVE_FIELDS as _GHOST_DEATH_RECORD_SUBSTANTIVE_FIELDS,
    SourceRowsCache,
    build_extended_decision as _decision,
    death_context as _death_context,
    discharge_time as _discharge_time,
    discharge_time_with_source as _discharge_time_with_source,
    fact_refs as _fact_refs,
    has_any_text as _has_any_text,
    is_ghost_death_row as _is_ghost_death_row,
    material_text as _material_text,
    parse_hospital_datetime as _parse_lx0609_058_datetime,
    precise_datetime as _precise_datetime,
    registration_status as _registration_status,
    resolve_evaluation_horizon as _critical_value_evaluation_horizon,
    resolve_horizon_rows,
    row_text as _row_text,
    source_rows as _source_rows,
)
from .source_evidence_reader import (
    authoritative_document_time_value,
    trusted_performed_surgery_times,
)
from .native_transfusion_execution import (
    evaluate_pretransfusion_nine_items,
    resolve_pretransfusion_admission_time,
    resolve_pretransfusion_required_item,
)

logger = logging.getLogger(__name__)

EXECUTOR_KEY = "extended_document"
EXTENDED_DOCUMENT_RULE_IDS = (
    "LX0609-10-04-01",
    "LX0609-03-02-01",
    "LX0609-09-02-01",
    "LX0609-06-04-01",
    "LX0609-06-04-02",
    "LX0609-05-01-02",
    "LX0609-05-01-03",
    "LX0609-05-01-04",
    "LX0609-05-01-05",
    "LX0609-05-01-06",
    "LX0609-05-03-01",
    "LX0609-04-02-06",
    "LX0609-08-01-01",
    "LX0609-08-01-02",
    "LX0609-08-01-03",
    "LX0609-04-05-01",
    "LX0609-04-05-02",
    "LX0609-04-05-03",
    "LX0609-08-02-01",
    "LX0609-08-02-02",
    "LX0609-04-02-07",
    "LX0609-07-01-03",
    "LX0609-10-01-01",
    "LX0609-10-02-01",
    "LX0609-10-02-02",
    "LX0609-12-02-01",
    "LX0609-10-03-01",
    "LX0609-04-02-08",
    "LX0609-04-02-09",
    "LX0609-08-01-05",
)

EXTENDED_DOCUMENT_SOURCE_KEYS = (
    "inpat_registration",
    "admission_record",
    "death_record",
    "death_discussion",
    "discharge_record",
    "daily_course_record",
    "senior_course_record",
    "postsurg_firstcourse_record",
    "surgery_record",
    "anesthesia_record",
    "consultation_record",
    "handoff_record",
    "handover_record",
    "physician_change_event",
    "transfer_in_record",
    "transfer_out_record",
    "inpat_nondrug_order",
    "diagnosis",
    "diffcase_discussion_record",
    "crisis_value_record",
    "labtest_item_report",
    "labtest_master",
    "inpat_drug_order",
    "discharge_record_diagnosis",
    "bloodtrans_record",
)

_DISCHARGE_DIAGNOSIS_TYPES = frozenset(("出院诊断", "死亡诊断"))
_UNCERTAIN_DIAGNOSIS_MARKERS = ("诊断仍不明确", "诊断不明确")
_LOCAL_DIAGNOSIS_UNCERTAINTY_MARKERS = ("原因待查", "性质待定")
# “修正诊断为：X”与“修正诊断为X”“修正诊断：X”同为已落地的变更表述。
_DIAGNOSIS_CHANGE_EVENT_PATTERN = re.compile(
    r"(?:修正诊断|补充诊断)\s*(?:为\s*[:：]?|[:：])\s*"
    r"[^\s，,。；;：:！？!?][^，,。；;\r\n]*"
)
_DIAGNOSIS_CHANGE_NON_EVENT_PREFIX_PATTERN = re.compile(
    r"(?:暂不|无需|不需|不必|不予|未予|未作|若需|如需|是否|应记录|应当记录).{0,8}$"
)
_ADMISSION_DIAGNOSIS_CHANGE_TYPES = frozenset({"修正诊断", "补充诊断"})
# 诊断栏列表分隔：分号或“1.”“2、”等序号（不拆“1.5cm”“2型”）。
_ADMISSION_DIAGNOSIS_LIST_SEPARATOR = re.compile(r"[；;\n]|(?<![\d.])\d{1,2}[.、．](?!\d)")
# 客户入院记录诊断把签名与记录时间拼在诊断名尾部；解析“变更后诊断名”时
# 必须剥离，否则同条关联判据永远匹配不上病程正文。
_ADMISSION_DIAGNOSIS_LABEL_PATTERN = re.compile(
    r"(?:医师签名|医生签名|签名|记录时间|记录日期|记录者|签名日期|日期|时间)\s*[:：]"
)
_ADMISSION_DIAGNOSIS_TIME_PATTERN = re.compile(
    r"\d{4}[-/年]\d{1,2}(?:[-/月]\d{1,2}日?)?"
    r"(?:[ T]?\d{1,2}[:：]\d{1,2}(?:[:：]\d{1,2})?)?"
)
# 074 每次诊断变更最多送检的候选病程数：理由与依据通常记在变更后最先的几份病程里，
# 限定数量使长住院中反复提及同名诊断的病程不会无界送模。
_DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE = 3
_DEATH_RECORD_METADATA_FIELDS = (
    "record_time",
    "submit_datetime",
    "last_modified_datetime",
    "update_time",
    "document_status",
    "death_datetime",
    "death_time",
    "treatment_course",
)
_LX0609_HOSPITAL_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _has_source_observation(
    snapshot: Luxian0609EvidenceSnapshot,
    source_key: str,
) -> bool:
    normalized = str(source_key or "").strip().lower()
    return any(observation.source_key == normalized for observation in snapshot.observations)


def _latest_written_diagnosis_version(
    written_rows: Sequence[Mapping[str, Any]],
    discharge_rows: Sequence[Mapping[str, Any]],
) -> tuple[tuple[Mapping[str, Any], ...], str | None]:
    """多版本出院记录（初写、补录、修订）只取最后一份权威版本的诊断，不合并比对。

    诊断行以 ``document_id`` 归属出院记录。只有一份出院记录时沿用其诊断行
    （兼容未带文书编号的旧快照），但两边编号都有而不一致时返回冲突。多份出院记录时：
    - 出院记录或诊断行缺文书编号、诊断行归属不到任何出院记录，均无法确认
      诊断属于哪一版，返回 ``version_conflict``，不借旧版判定；
    - 各版在判定字段（序号、名称、主诊断标记、类型）上完全相同时取任一版本；
    - 否则凭出院记录时间唯一确定最后版本，取该版诊断（可为空，由后续给出
      诊断缺失）；无法唯一确定时返回 ``version_conflict``。
    """
    from .basic_timeliness_facts import parse_authoritative_datetime

    rows = tuple(written_rows)
    ids = [_clean(row.get("document_id")) for row in rows]
    parent_ids = [_clean(row.get("document_id")) for row in discharge_rows]
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for doc_id, row in zip(ids, rows):
        groups.setdefault(doc_id, []).append(row)
    distinct_parents = set(parent_ids)
    if len(discharge_rows) <= 1 or (all(parent_ids) and len(distinct_parents) == 1):
        # 单一出院记录：缺编号的旧快照沿用其诊断行；两边都有编号而明确不一致，
        # 或多组诊断行时，无法确认诊断属于该出院记录。
        known_parents = {doc_id for doc_id in distinct_parents if doc_id}
        known_children = {doc_id for doc_id in groups if doc_id}
        if known_parents and known_children and not known_children <= known_parents:
            return (), "version_conflict"
        if len(groups) <= 1:
            return rows, None
        if all(ids) and set(groups) <= distinct_parents:
            return rows, None
        return (), "version_conflict"
    if not all(parent_ids) or not all(ids) or not set(groups) <= distinct_parents:
        return (), "version_conflict"

    def signature(group):
        return tuple(sorted(
            (
                _clean(row.get("diagnosis_no")),
                _clean(row.get("diagnosis_name") or row.get("diagnosis")),
                _clean(row.get("diagnosis_main")),
                _clean(row.get("diagnosis_type")),
            )
            for row in group
        ))

    if set(groups) == distinct_parents and len({signature(group) for group in groups.values()}) == 1:
        return tuple(next(iter(groups.values()))), None
    times: dict[str, Any] = {}
    for row in discharge_rows:
        doc_id = _clean(row.get("document_id"))
        moment = parse_authoritative_datetime(authoritative_document_time_value(row))
        if moment is None or (doc_id in times and times[doc_id] != moment):
            return (), "version_conflict"
        times[doc_id] = moment
    latest = max(times.values())
    latest_ids = [doc_id for doc_id, moment in times.items() if moment == latest]
    if len(latest_ids) != 1:
        return (), "version_conflict"
    return tuple(groups.get(latest_ids[0], ())), None


def _discharge_or_death_diagnosis_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    allow_untyped_legacy_rows: bool = False,
    diagnosis_scope: str | None = None,
) -> tuple[Mapping[str, Any], ...]:
    """只保留首页/出院记录中的出院或死亡诊断。

    旧 ``diagnosis`` 兼容快照可能没有诊断类型字段；仅当整组行都未提供
    类型时允许沿用该来源的既有语义。只要出现类型，就严格按出院/死亡类型
    过滤，避免把入院、门诊或病理诊断混入比较。
    """

    accepted_types = (
        frozenset(("死亡诊断",)) if diagnosis_scope == "death"
        else frozenset(("出院诊断",)) if diagnosis_scope == "discharge"
        else _DISCHARGE_DIAGNOSIS_TYPES
    )
    selected = tuple(
        row
        for row in rows
        if _clean(row.get("diagnosis_type")) in accepted_types
    )
    if not selected and diagnosis_scope == "death":
        # 用户决定（2026-10-20）：死亡病例病案首页与出院记录常把诊断标为“出院诊断”，
        # 没有“死亡诊断”类型时以“出院诊断”作为该病例的出院/死亡诊断比对。
        selected = tuple(row for row in rows if _clean(row.get("diagnosis_type")) == "出院诊断")
    if selected or not allow_untyped_legacy_rows:
        return selected
    if rows and all(not _clean(row.get("diagnosis_type")) for row in rows):
        return tuple(rows)
    return ()


def _070_document_refs(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    consumed_bloodtrans_rows: Sequence[Mapping[str, Any]] | None = None,
    include_pretransfusion_materials: bool = True,
) -> tuple[str, ...]:
    """只返回 070 判定实际消费的、同一快照验证过的逐行引用。"""

    bloodtrans_record_rows = []
    for key in ("bloodtrans_record", "daily_course_record", "senior_course_record"):
        try:
            rows = materials.document_rows(key, snapshot=snapshot)
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            # 未消费的辅助源不可用，不得清空已核验的专用文书引用。
            continue
        bloodtrans_record_rows.extend(
            (reference, row) for reference, row in rows
            if consumed_bloodtrans_rows is None or row in consumed_bloodtrans_rows
        )
    if consumed_bloodtrans_rows is not None and any(
        not any(row == selected for _, row in bloodtrans_record_rows)
        for selected in consumed_bloodtrans_rows
    ):
        return ()
    if not include_pretransfusion_materials:
        return tuple(dict.fromkeys(reference for reference, _ in bloodtrans_record_rows))
    try:
        registration_rows = materials.document_rows("inpat_registration", snapshot=snapshot)
        if not any(resolve_pretransfusion_admission_time(row) is not None for _, row in registration_rows):
            registration_rows = materials.document_rows("admission_record", snapshot=snapshot)
        lab_rows = materials.document_rows("labtest_item_report", snapshot=snapshot)
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return ()

    registration_refs = (
        reference
        for reference, row in registration_rows
        if resolve_pretransfusion_admission_time(row) is not None
    )
    lab_refs = (
        reference
        for reference, row in lab_rows
        if resolve_pretransfusion_required_item(row) is not None
    )
    refs = (
        *registration_refs,
        *(reference for reference, row in bloodtrans_record_rows
          if consumed_bloodtrans_rows is None or row in consumed_bloodtrans_rows),
        *lab_refs,
    )
    return tuple(dict.fromkeys(refs))


def _death_document_refs(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    selected_document_refs: Sequence[Mapping[str, Any]],
) -> tuple[str, ...]:
    """将 051 已选文书和 060 死亡记录映射为同一快照内的逐行事实引用。

    ``selected_document_refs`` 仅在执行器内部用于选择事实，绝不进入客户展示
    facts。后续客户证据由 Binding 的 ``fact_refs`` 经公共投影统一生成。
    """

    selected_ids_by_source: dict[str, set[str]] = {}
    for item in selected_document_refs:
        source_key = _clean(item.get("source_type"))
        document_id = _clean(item.get("source_document_id"))
        if source_key in {"death_record", "death_discussion"} and document_id:
            selected_ids_by_source.setdefault(source_key, set()).add(document_id)
    if not selected_ids_by_source:
        return ()
    refs: list[str] = []
    try:
        for source_key, selected_ids in selected_ids_by_source.items():
            for reference, row in materials.document_rows(source_key, snapshot=snapshot):
                document_id = _clean(row.get("document_id") or row.get("id"))
                if document_id in selected_ids:
                    refs.append(reference)
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return ()
    return tuple(dict.fromkeys(refs))


def _has_explicit_diagnosis_change_event(text: str) -> bool:
    """只接受已落地的诊断修正/补充表达，排除否定、条件和泛指。"""

    for match in _DIAGNOSIS_CHANGE_EVENT_PATTERN.finditer(text):
        clause_start = max(
            text.rfind(separator, 0, match.start())
            for separator in ("。", "！", "!", "？", "?", "；", ";", "\n", "\r")
        )
        prefix = text[clause_start + 1:match.start()].strip()
        if _DIAGNOSIS_CHANGE_NON_EVENT_PREFIX_PATTERN.search(prefix) is None:
            return True
    return False


def _normalized_admission_diagnosis_name(raw_name: Any) -> str:
    """剥离入院记录诊断名尾部的签名/记录时间，只保留变更后诊断名。"""

    text = _clean(raw_name)
    if not text:
        return ""
    cleaned_parts: list[str] = []
    for line in text.splitlines():
        head = _ADMISSION_DIAGNOSIS_LABEL_PATTERN.split(line, maxsplit=1)[0]
        cleaned_parts.append(_ADMISSION_DIAGNOSIS_TIME_PATTERN.sub(" ", head))
    normalized = " ".join(" ".join(cleaned_parts).split())
    return normalized.strip(" \t\r\n;；,，。.")


def _diagnosis_change_declarations(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[str, ...]:
    """客户入院记录诊断中显式声明的“修正/补充诊断”名称（去重保序）。

    该来源所有类型行都没有诊断序号与诊断时间，只能作为“变更已经发生”的
    触发信号：不能挂成 diagnosis_rows，也不能据此做时间序校验。
    """

    declarations: list[str] = []
    for row in rows:
        if _clean(row.get("diagnosis_type")) not in _ADMISSION_DIAGNOSIS_CHANGE_TYPES:
            continue
        name = _normalized_admission_diagnosis_name(row.get("diagnosis_name"))
        # 一栏常以“1.甲；2.乙”列出多个变更诊断，逐个作为独立变更与病程关联。
        for part in _ADMISSION_DIAGNOSIS_LIST_SEPARATOR.split(name):
            part = part.strip(" \t\r\n;；,，。.")
            if part and part not in declarations:
                declarations.append(part)
    return tuple(declarations)


def _diagnosis_change_candidates(
    rows_by_source: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    *,
    diagnosis_name: str,
    not_before: datetime | None = None,
) -> tuple[tuple[datetime | None, str, str, Mapping[str, Any]], ...]:
    """提及变更后诊断名的病程候选（按记录时间排序，未计时排后）。

    是否记录了理由与依据由受控语义抽取判断，这里只做名称与时序上的候选收集。
    """

    candidates = [
        (_row_time(row), _row_text(row), source_key, row)
        for source_key, source_rows in rows_by_source
        for row in source_rows
        if diagnosis_name and diagnosis_name in _row_text(row)
    ]
    if not_before is not None:
        candidates = [
            item for item in candidates if item[0] is None or item[0] >= not_before
        ]
    return tuple(sorted(candidates, key=lambda item: (item[0] is None, item[0] or datetime.min)))


async def _assess_diagnosis_change_documentation(
    pairs: Sequence[tuple[str, Mapping[str, Any], str, str]],
    change_names: Sequence[str],
    llm_client: Any,
    *, incomplete_names: frozenset[str] = frozenset(),
) -> tuple[str, str, dict[str, Any] | None, Any]:
    """对 (来源, 病程行, 正文, 变更诊断名) 候选做一次受控抽取并按诊断汇总。

    同一变更诊断的理由与依据可分记于不同病程；任一诊断确定未记录→不合规，
    仅因语义未知而无法确认→不确定。
    """

    from ..llm_token_budget import budget_rule_scope
    budget_errors = []
    with budget_rule_scope(budget_errors.append):
        extraction = await extract_diagnosis_change_documentation(
            tuple(
                DiagnosisChangeDocumentInput(
                    local_doc_id=f"doc_{index:02d}",
                    source_type=source_key,
                    text=text,
                    changed_diagnosis=name,
                )
                for index, (source_key, _row, text, name) in enumerate(pairs, 1)
            ),
            llm_client,
        )
    if budget_errors:
        error = budget_errors[0]
        extraction = replace(extraction, state="technical_error", reason_code=error.code,
            llm_call_count=max(0, extraction.llm_call_count - int(not getattr(error, "request_started", False))))
        return "technical_error", error.code, None, extraction
    if extraction.state != "ready":
        return extraction.state, extraction.reason_code, None, extraction
    reason = {name: False for name in change_names}
    basis = {name: False for name in change_names}
    unknown = {name: False for name in change_names}
    for (_source_key, _row, _text, name), assertion in zip(pairs, extraction.assertions):
        reason[name] = reason[name] or assertion.reason_state == "present"
        basis[name] = basis[name] or assertion.basis_state == "present"
        unknown[name] = unknown[name] or "unknown" in (assertion.reason_state, assertion.basis_state)
    unsatisfied = [name for name in change_names if not (reason[name] and basis[name])]
    if not unsatisfied:
        final_state, reason_code = "compliant", "requirement_satisfied"
    elif any(not unknown[name] and name not in incomplete_names for name in unsatisfied):
        final_state, reason_code = "non_compliant", "requirement_violated"
    elif any(name in incomplete_names for name in unsatisfied):
        return "data_gap", "candidate_scope_incomplete", None, extraction
    else:
        return "uncertain", "semantic_low_confidence", None, extraction
    return final_state, reason_code, {
        "verification_kind": "diagnosis_change_documentation_check",
        "diagnosis_change_count": len(change_names),
        "reason_recorded": all(reason.values()),
        "basis_recorded": all(basis.values()),
    }, extraction


def _is_metadata_bare_untimed_death_duplicate(row: Mapping[str, Any]) -> bool:
    """识别 PDF 补录的无时间/无状态纯正文重复行（visit_type='I' 或无 document_id 且所有元数据时间与状态列均为空）。"""

    if any(_clean(row.get(field)) for field in _DEATH_RECORD_METADATA_FIELDS):
        return False
    visit_type = _clean(row.get("visit_type")).upper()
    doc_id = _clean(row.get("document_id"))
    return visit_type == "I" or not doc_id


def _filter_death_rows_for_timeliness(
    death_rows: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    """当已存在权威计时的死亡记录时，过滤无时间无状态的重复 PDF 补录行，但保留时间冲突。"""

    if len(death_rows) <= 1:
        return tuple(death_rows)
    timed_rows = tuple(
        row for row in death_rows
        if not _is_metadata_bare_untimed_death_duplicate(row)
        and _parse_datetime(authoritative_document_time_value(row)) is not None
    )
    if not timed_rows:
        return tuple(death_rows)
    from .basic_timeliness_facts import parse_authoritative_datetime

    timed_death_clocks = {
        parsed
        for row in timed_rows
        for raw in (row.get("death_datetime") or row.get("death_time") or death_time_from_body(row),)
        if raw and (parsed := parse_authoritative_datetime(raw)) is not None
    }
    kept: list[Mapping[str, Any]] = []
    for row in death_rows:
        if _is_metadata_bare_untimed_death_duplicate(row):
            body_death = death_time_from_body(row)
            body_clock = parse_authoritative_datetime(body_death) if body_death else None
            # 仅当无时间补录行的正文死亡时刻与权威行不冲突时才安全去重。
            if body_clock is None or not timed_death_clocks or body_clock in timed_death_clocks:
                continue
        kept.append(row)
    return tuple(kept) or tuple(death_rows)


def _resolve_death_discussion_horizon_rows(
    *,
    horizon_rows: Sequence[Mapping[str, Any]],
    horizon_error: str,
    death_time: datetime | None,
    snapshot: Luxian0609EvidenceSnapshot,
    registration_rows: Sequence[Mapping[str, Any]],
    death_rows: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    """终末场景下 09-02-01 不能把评价时点钉死在死亡时刻（导致恒定尚余168h）。

    仅在终末出院口径（basis='discharge_date'）、非在院运行态且未显式冻结
    task_frozen_date 时，回退至不早于死亡时刻的快照冻结时间或病历归档修改时间；
    在院运行态（evaluation_as_of / running）与显式 task_frozen_date 保持原合同不变。
    """

    if horizon_error or death_time is None or len(horizon_rows) != 1:
        return tuple(horizon_rows)
    row = horizon_rows[0]
    if (
        _clean(row.get("basis")) != "discharge_date"
        or _clean(row.get("record_scene")).lower() == "running"
        or _clean(row.get("task_frozen_date"))
    ):
        return tuple(horizon_rows)
    candidates: list[datetime] = []
    snapshot_dt = _parse_lx0609_058_datetime(snapshot.created_at)
    if snapshot_dt is not None and snapshot_dt >= death_time:
        candidates.append(snapshot_dt)
    for source_row in (*registration_rows, *death_rows):
        for field in ("last_modified_datetime", "update_time"):
            modified_dt = _parse_lx0609_058_datetime(source_row.get(field))
            if modified_dt is not None and modified_dt >= death_time:
                candidates.append(modified_dt)
    if not candidates:
        return tuple(horizon_rows)
    effective_dt = max(candidates)
    current_dt = _parse_datetime(row.get("horizon_datetime"))
    if current_dt is not None and effective_dt <= current_dt:
        return tuple(horizon_rows)
    return (
        {
            **row,
            "horizon_datetime": effective_dt.isoformat(sep=" "),
            "horizon_date": effective_dt.date().isoformat(),
        },
    )


_MAIN_DIAGNOSIS_FLAGS = frozenset({"是", "1", "Y", "y", "true", "True"})


def _written_main_diagnosis(rows: Sequence[Mapping[str, Any]]) -> str | None:
    """唯一标记为主诊断且未罗列多条诊断的书写诊断名称；否则无法核对返回 None。"""

    flagged = [
        _clean(row.get("diagnosis_name") or row.get("diagnosis"))
        for row in rows
        if _clean(row.get("diagnosis_main")) in _MAIN_DIAGNOSIS_FLAGS
    ]
    if len(flagged) != 1 or not flagged[0]:
        return None
    if len(split_numbered_diagnoses(flagged)) != 1:
        return None
    return flagged[0]


def _diagnosis_sequence(rows: Sequence[Mapping[str, Any]]) -> tuple[tuple[str, ...], str | None]:
    """名称完整后才比较内容；多行仅以唯一合法序号建立顺序。"""
    if not rows:
        return (), "diagnoses_missing"
    names = tuple(_clean(row.get("diagnosis_name") or row.get("diagnosis")) for row in rows)
    if not all(names):
        return names, "name_missing"
    # 单条诊断不存在相对顺序问题；不能因为源表未填写冗余序号而丢掉
    # 已经可以确定的名称一致性结论。
    if len(rows) == 1:
        return names, None
    positions: list[int] = []
    missing = False
    invalid = False
    for row in rows:
        value = row.get("diagnosis_no")
        if value is None or (isinstance(value, str) and not value.strip()):
            missing = True
            continue
        if type(value) is int:
            position = value
        elif isinstance(value, str):
            normalized = value.strip()
            if re.fullmatch(r"[0-9]{1,9}", normalized):
                position = int(normalized)
            else:
                composite = re.fullmatch(
                    r"[^|\r\n]+\|\|([0-9]{1,9})", normalized
                )
                if composite is None or not normalized.rsplit("||", 1)[0].strip():
                    invalid = True
                    continue
                position = int(composite.group(1))
        else:
            invalid = True
            continue
        if position <= 0:
            invalid = True
        positions.append(position)
    if invalid or len(positions) != len(set(positions)):
        return names, "order_invalid"
    if missing:
        return names, "order_missing"
    return tuple(name for _, name in sorted(zip(positions, names))), None


@dataclass(frozen=True)
class NativeExtendedDocumentExecutionResult:
    results: tuple[dict[str, Any], ...]
    planned_rule_ids: tuple[str, ...]
    decisions: tuple[RuleDecision, ...]
    customer_display_facts: tuple[tuple[str, Mapping[str, Any]], ...] = ()
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0


@budget_guarded_executor
async def execute_luxian_0609_native_extended_document_rules(
    *,
    rule_ids: Sequence[str],
    evidence_snapshot: Luxian0609EvidenceSnapshot,
    evidence_materials: Luxian0609EvidenceMaterialStore,
    decision_rule_ids: Sequence[str] = (),
    llm_client: Any = None,
    **kwargs: Any,
) -> NativeExtendedDocumentExecutionResult:
    """仅并行两个独立事实组；不拆抗菌药共享缓存，不改变临床内核。"""
    requested = tuple(
        dict.fromkeys(
            str(item or "").strip().upper()
            for item in rule_ids
            if str(item or "").strip()
        )
    )
    selected = tuple(
        rule_id for rule_id in requested if rule_id in EXTENDED_DOCUMENT_RULE_IDS
    )
    if not selected:
        return NativeExtendedDocumentExecutionResult((), (), ())
    if (not isinstance(evidence_snapshot, Luxian0609EvidenceSnapshot)
            or not isinstance(evidence_materials, Luxian0609EvidenceMaterialStore)
            or evidence_materials.snapshot_hash != evidence_snapshot.snapshot_hash):
        raise ValueError("extended document rules require one evidence session")
    if set(decision_rule_ids) != set(selected):
        raise ValueError("extended document rules require typed decisions")

    # 暂停的首页对照规则仅交付政策待定结果，不进入临床决策或模型执行。
    pending_results = tuple(
        build_luxian_0609_pending_definition_result(rule_id)
        for rule_id in selected if rule_id == "LX0609-08-01-03"
    )
    executable = tuple(rule_id for rule_id in selected if rule_id != "LX0609-08-01-03")
    if not executable:
        return NativeExtendedDocumentExecutionResult(pending_results, selected, ())

    # 054/057 共用一次理由抽取，055/056/058 也留在同组；其余文书不消费
    # 这些局部缓存。两组只读同一不可变材料仓，HTTP 仍走既有共享预算。
    antimicrobial = frozenset(ANTIMICROBIAL_RULE_IDS)
    groups = tuple((label, rules) for label, rules in (
        ("antimicrobial", tuple(rule for rule in executable if rule in antimicrobial)),
        ("documents", tuple(rule for rule in executable if rule not in antimicrobial)),
    ) if rules)

    async def run_group(label, rules):
        with timing_labels(unit=label), measure_stage("extended_group"):
            return await _execute_extended_document_group(
                rule_ids=rules, decision_rule_ids=rules,
                evidence_snapshot=evidence_snapshot, evidence_materials=evidence_materials,
                llm_client=llm_client, **kwargs,
            )

    if len(groups) == 1:
        part = await run_group(*groups[0])
        if not pending_results:
            return part
        return replace(
            part, results=tuple(sorted((*part.results, *pending_results),
                                       key=lambda item: selected.index(item["rule_id"]))),
            planned_rule_ids=selected,
        )
    tasks = [asyncio.create_task(run_group(*group)) for group in groups]
    try:
        parts = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    order = {rule_id: index for index, rule_id in enumerate(selected)}
    return NativeExtendedDocumentExecutionResult(
        results=tuple(sorted((*pending_results, *(item for part in parts for item in part.results)),
                             key=lambda item: order[item["rule_id"]])),
        planned_rule_ids=selected,
        decisions=tuple(sorted((item for part in parts for item in part.decisions),
                               key=lambda item: order[item.rule_id])),
        customer_display_facts=tuple(sorted(
            (item for part in parts for item in part.customer_display_facts),
            key=lambda item: order[item[0]],
        )),
        **{key: sum(getattr(part, key) for part in parts) for key in (
            "llm_call_count", "prompt_tokens", "completion_tokens", "total_tokens", "api_time",
        )},
    )


async def _execute_extended_document_group(
    *,
    rule_ids: Sequence[str],
    evidence_snapshot: Luxian0609EvidenceSnapshot,
    evidence_materials: Luxian0609EvidenceMaterialStore,
    decision_rule_ids: Sequence[str] = (),
    llm_client: Any = None,
    **_: Any,
) -> NativeExtendedDocumentExecutionResult:
    diagnosis_change_extraction = None
    diagnosis_scope_extraction = None
    diagnosis_equivalence_extraction = None
    invasive_extractions: list[Any] = []
    transfusion_performance_extraction = None
    transfusion_course_extraction = None
    requested = tuple(
        dict.fromkeys(
            str(item or "").strip().upper()
            for item in rule_ids
            if str(item or "").strip()
        )
    )
    selected = tuple(
        rule_id for rule_id in requested if rule_id in EXTENDED_DOCUMENT_RULE_IDS
    )
    if not selected:
        return NativeExtendedDocumentExecutionResult((), (), ())
    if (
        not isinstance(evidence_snapshot, Luxian0609EvidenceSnapshot)
        or not isinstance(evidence_materials, Luxian0609EvidenceMaterialStore)
        or evidence_materials.snapshot_hash != evidence_snapshot.snapshot_hash
    ):
        raise ValueError("extended document rules require one evidence session")
    if set(decision_rule_ids) != set(selected):
        raise ValueError("extended document rules require typed decisions")

    group_source_cache: SourceRowsCache = EvidenceMaterialReadCache(evidence_materials)
    if set(selected).issubset(ANTIMICROBIAL_RULE_IDS):
        antimicrobial_only = await execute_antimicrobial_family(
            rule_ids=selected,
            evidence_snapshot=evidence_snapshot,
            evidence_materials=evidence_materials,
            llm_client=llm_client,
            source_cache=group_source_cache,
        )
        return NativeExtendedDocumentExecutionResult(
            results=(),
            planned_rule_ids=selected,
            decisions=antimicrobial_only.decisions,
            customer_display_facts=antimicrobial_only.display_facts,
            llm_call_count=antimicrobial_only.llm_call_count,
            prompt_tokens=antimicrobial_only.prompt_tokens,
            completion_tokens=antimicrobial_only.completion_tokens,
            total_tokens=antimicrobial_only.total_tokens,
            api_time=antimicrobial_only.api_time,
        )
    if set(selected).issubset(POSTOPERATIVE_RULE_IDS):
        postoperative_only = await execute_postoperative_family(
            rule_ids=selected,
            evidence_snapshot=evidence_snapshot,
            evidence_materials=evidence_materials,
            llm_client=llm_client,
            source_cache=group_source_cache,
        )
        return NativeExtendedDocumentExecutionResult(
            results=(),
            planned_rule_ids=selected,
            decisions=postoperative_only.decisions,
            customer_display_facts=postoperative_only.display_facts,
            llm_call_count=postoperative_only.llm_call_count,
            prompt_tokens=postoperative_only.prompt_tokens,
            completion_tokens=postoperative_only.completion_tokens,
            total_tokens=postoperative_only.total_tokens,
            api_time=postoperative_only.api_time,
        )
    if set(selected).issubset(DISCHARGE_RULE_IDS):
        discharge_only = await execute_discharge_family(
            rule_ids=selected,
            evidence_snapshot=evidence_snapshot,
            evidence_materials=evidence_materials,
            llm_client=llm_client,
            source_cache=group_source_cache,
        )
        return NativeExtendedDocumentExecutionResult(
            results=discharge_only.pending_results,
            planned_rule_ids=selected,
            decisions=discharge_only.decisions,
            customer_display_facts=discharge_only.display_facts,
            llm_call_count=discharge_only.llm_call_count,
            prompt_tokens=discharge_only.prompt_tokens,
            completion_tokens=discharge_only.completion_tokens,
            total_tokens=discharge_only.total_tokens,
            api_time=discharge_only.api_time,
        )

    registration_rows, registration_error = _source_rows(
        evidence_materials, "inpat_registration", cache=group_source_cache
    )
    admission_rows, admission_error = _source_rows(
        evidence_materials, "admission_record", cache=group_source_cache
    )
    death_rows, death_error = _source_rows(
        evidence_materials, "death_record", cache=group_source_cache
    )
    death_rows = tuple(row for row in death_rows if not _is_ghost_death_row(row))
    discussion_rows, discussion_error = _source_rows(
        evidence_materials, "death_discussion", cache=group_source_cache
    )
    horizon_rows, horizon_error = (
        resolve_horizon_rows(
            evidence_snapshot, evidence_materials, cache=group_source_cache
        )
        if {
            "LX0609-09-02-01",
            "LX0609-06-04-01",
            "LX0609-05-01-03",
            "LX0609-05-01-02", "LX0609-05-01-05", "LX0609-05-01-06",
            "LX0609-10-01-01", "LX0609-10-03-01",
            "LX0609-08-01-01",
            "LX0609-08-01-03",
            "LX0609-04-05-01",
            "LX0609-04-05-02",
            "LX0609-08-02-01",
            "LX0609-08-02-02",
            "LX0609-10-02-01",
            "LX0609-10-04-01",
        }.intersection(selected)
        else ((), "")
    )
    (
        antimicrobial_horizon_date,
        antimicrobial_horizon_datetime,
        antimicrobial_horizon_error,
    ) = (
        _critical_value_evaluation_horizon(horizon_rows, horizon_error)
        if {"LX0609-10-01-01", "LX0609-10-03-01"}.intersection(selected)
        else (None, None, None)
    )
    antimicrobial_evaluation_horizon = antimicrobial_horizon_datetime or antimicrobial_horizon_date
    (
        transfer_horizon_date,
        transfer_horizon_datetime,
        transfer_horizon_error,
    ) = (
        _critical_value_evaluation_horizon(horizon_rows, horizon_error)
        if "LX0609-10-02-01" in selected
        else (None, None, None)
    )
    discharge_rows, discharge_error = _source_rows(
        evidence_materials, "discharge_record", cache=group_source_cache
    )
    daily_rows, daily_error = _source_rows(
        evidence_materials, "daily_course_record", cache=group_source_cache
    )
    daily_scope_complete = evidence_materials.permits_absence("daily_course_record")
    senior_rows, senior_error = _source_rows(
        evidence_materials, "senior_course_record", cache=group_source_cache
    )
    postop_first_rows, postop_first_error = _source_rows(
        evidence_materials, "postsurg_firstcourse_record", cache=group_source_cache
    )
    surgery_record_rows, surgery_record_error = _source_rows(
        evidence_materials, "surgery_record", cache=group_source_cache
    )
    consultation_rows, consultation_error = _source_rows(
        evidence_materials, "consultation_record", cache=group_source_cache
    )
    handoff_rows, handoff_error = _source_rows(
        evidence_materials, "handoff_record", cache=group_source_cache
    )
    handover_rows, handover_error = _source_rows(
        evidence_materials, "handover_record", cache=group_source_cache
    )
    physician_change_rows, physician_change_error = _source_rows(
        evidence_materials, "physician_change_event", cache=group_source_cache
    )
    transfer_in_rows, transfer_in_error = _source_rows(
        evidence_materials, "transfer_in_record", cache=group_source_cache
    )
    transfer_out_rows, transfer_out_error = _source_rows(
        evidence_materials, "transfer_out_record", cache=group_source_cache
    )
    nondrug_order_rows, nondrug_order_error = _source_rows(
        evidence_materials, "inpat_nondrug_order", cache=group_source_cache
    )
    first_course_rows, first_course_error = (
        _source_rows(evidence_materials, "first_course_record", cache=group_source_cache)
        if "LX0609-10-03-01" in selected
        else ((), "")
    )
    diagnosis_rows, diagnosis_error = _source_rows(
        evidence_materials, "diagnosis", cache=group_source_cache
    )
    # 074 的结构化变更声明只作为触发信号：该来源缺少诊断序号与诊断时间，
    # 绝不能挂成 diagnosis_rows。
    (
        admission_diagnosis_rows,
        admission_diagnosis_error,
    ) = (
        _source_rows(evidence_materials, "admission_record_diagnosis", cache=group_source_cache)
        if "LX0609-12-02-01" in selected
        else ((), "")
    )
    diffcase_rows, diffcase_error = _source_rows(
        evidence_materials, "diffcase_discussion_record", cache=group_source_cache
    )
    lab_item_rows, lab_item_error = _source_rows(
        evidence_materials, "labtest_item_report", cache=group_source_cache
    )
    lab_master_rows, lab_master_error = _source_rows(
        evidence_materials, "labtest_master", cache=group_source_cache
    )
    drug_order_rows, drug_order_error = _source_rows(
        evidence_materials, "inpat_drug_order", cache=group_source_cache
    )
    discharge_diagnosis_rows, discharge_diagnosis_error = _source_rows(
        evidence_materials, "discharge_record_diagnosis", cache=group_source_cache
    )
    bloodtrans_record_rows, bloodtrans_record_error = _source_rows(
        evidence_materials, "bloodtrans_record", cache=group_source_cache
    )
    death_state, death_time = _death_context(
        registration_rows=registration_rows,
        death_rows=death_rows,
        discharge_rows=discharge_rows,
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
    critical_value_rules = tuple(
        rule_id for rule_id in selected if rule_id in CRITICAL_VALUE_RULE_IDS
    )
    critical_value_family_outcome = (
        execute_critical_value_family(
            rule_ids=critical_value_rules,
            evidence_snapshot=evidence_snapshot,
            evidence_materials=evidence_materials,
            horizon_rows=horizon_rows,
            horizon_error=horizon_error,
            source_cache=group_source_cache,
        )
        if critical_value_rules
        else None
    )
    critical_value_decisions_by_rule = (
        {item.rule_id: item for item in critical_value_family_outcome.decisions}
        if critical_value_family_outcome is not None
        else {}
    )
    critical_value_display_by_rule = (
        dict(critical_value_family_outcome.display_facts)
        if critical_value_family_outcome is not None
        else {}
    )

    antimicrobial_rules = tuple(
        rule_id for rule_id in selected if rule_id in ANTIMICROBIAL_RULE_IDS
    )
    antimicrobial_family_outcome = (
        await execute_antimicrobial_family(
            rule_ids=antimicrobial_rules,
            evidence_snapshot=evidence_snapshot,
            evidence_materials=evidence_materials,
            llm_client=llm_client,
            source_cache=group_source_cache,
        )
        if antimicrobial_rules
        else None
    )
    antimicrobial_decisions_by_rule = (
        {item.rule_id: item for item in antimicrobial_family_outcome.decisions}
        if antimicrobial_family_outcome is not None
        else {}
    )
    antimicrobial_display_by_rule = (
        dict(antimicrobial_family_outcome.display_facts)
        if antimicrobial_family_outcome is not None
        else {}
    )

    postoperative_outcomes: list[Any] = []
    discharge_outcomes: list[Any] = []

    for rule_id in selected:
        if rule_id in DISCHARGE_RULE_IDS:
            discharge_outcome = await execute_discharge_family(
                rule_ids=(rule_id,),
                evidence_snapshot=evidence_snapshot,
                evidence_materials=evidence_materials,
                llm_client=llm_client,
                source_cache=group_source_cache,
            )
            discharge_outcomes.append(discharge_outcome)
            pending_results.extend(discharge_outcome.pending_results)
            display.extend(discharge_outcome.display_facts)
            decisions.extend(discharge_outcome.decisions)
            continue

        if rule_id == "LX0609-03-02-01":
            source_error = (
                (registration_error and admission_error)
                or daily_error
                or diffcase_error
            )
            admission_time = next(
                (
                    _parse_datetime(row.get("admission_datetime") or row.get("admission_time"))
                    for row in (*registration_rows, *admission_rows)
                    if _parse_datetime(row.get("admission_datetime") or row.get("admission_time"))
                    is not None
                ),
                None,
            )
            strong_candidates = []
            local_candidates = []
            unknown_candidates = []
            scope_resolution = "ready"
            extraction_error = None
            if not source_error and admission_time is not None:
                # 权威时间已排除的早期病程不进入语义调用；缺时保留，不能静默排除。
                # 无权威时间的病程以最后修改时间为上限：上限早于第7天的必然是早期病程（用户口径 2026-10-20）。
                scope_rows = tuple(
                    row for row in daily_rows
                    if ((value := _row_time(row)) is not None and value >= admission_time + timedelta(days=7))
                    or (value is None and not (
                        (bound := row_time_upper_bound(row)) is not None
                        and bound < admission_time + timedelta(days=7)))
                )
                diagnosis_scope_extraction = await extract_diagnosis_scope(
                    scope_rows, llm_client, max_prompt_bytes=65536, max_completion_tokens=16384,
                )
                if diagnosis_scope_extraction.state != "ready":
                    extraction_error = (diagnosis_scope_extraction.state, diagnosis_scope_extraction.reason_code)
                    scope_resolution = (
                        "capacity_exceeded" if diagnosis_scope_extraction.reason_code == "candidate_scope_incomplete"
                        else "unavailable" if diagnosis_scope_extraction.state == "data_gap" else "invalid"
                    )
                else:
                    for document in diagnosis_scope_extraction.documents:
                        row = scope_rows[document.row_index]
                        # 2026-10-20按用户要求核对国家核心制度：某一诊断明确不能
                        # 抵消另一当前诊疗疑难。局部问题范围不明仍按既有合同交付
                        # 资料不足，不据主诊断明确豁免，也不强行认定已触发。
                        if document.coverage == "unknown":
                            unknown_candidates.append(row)
                        for assertion in document.assertions:
                            if assertion.temporal_scope in {"historical", "future_conditional"}:
                                continue
                            if "unknown" in (assertion.polarity, assertion.temporal_scope,
                                             assertion.diagnosis_state, assertion.scope):
                                unknown_candidates.append(row)
                                continue
                            # 否定“明确”与肯定“未明确”均表示当前未解决；未知不能当成不存在。
                            is_unresolved = (
                                assertion.polarity == "affirmed"
                                and assertion.diagnosis_state in {"unresolved", "undetermined"}
                            ) or (assertion.polarity == "negated" and assertion.diagnosis_state == "explicit")
                            if is_unresolved and assertion.temporal_scope == "current":
                                if assertion.scope in {"diagnosis", "treatment_plan"}:
                                    if row not in strong_candidates:
                                        strong_candidates.append(row)
                                elif assertion.scope == "local_problem":
                                    if row not in local_candidates:
                                        local_candidates.append(row)
                                else:
                                    unknown_candidates.append(row)
            strong_candidate_rows = tuple(strong_candidates)
            local_candidate_rows = tuple(local_candidates)
            unknown_scope_rows = tuple(row for row in unknown_candidates
                if _row_time(row) is None or (admission_time is not None and _row_time(row) >= admission_time + timedelta(days=7)))
            candidate_time_gap_rows = tuple(
                row for row in daily_rows
                if (row in strong_candidate_rows or row in local_candidate_rows)
                and _row_time(row) is None
            )
            strong_uncertain_rows = tuple(
                row for row in strong_candidate_rows
                if admission_time is not None
                and (row_time := _row_time(row)) is not None
                and row_time >= admission_time + timedelta(days=7)
            )
            local_uncertain_rows = tuple(
                row for row in local_candidate_rows
                if admission_time is not None and (row_time := _row_time(row)) is not None
                and row_time >= admission_time + timedelta(days=7)
            )
            uncertain_rows = strong_uncertain_rows or local_uncertain_rows
            if source_error:
                final_state, reason_code = "data_gap", source_error
            elif extraction_error is not None:
                final_state, reason_code = extraction_error
            elif admission_time is None:
                final_state, reason_code = "data_gap", "authoritative_time_missing"
            elif not strong_uncertain_rows and candidate_time_gap_rows:
                # 缺时只表示候选无法定位；不能据此确认七天触发或完整未触发。
                final_state, reason_code = "data_gap", "authoritative_time_missing"
            elif not strong_uncertain_rows and unknown_scope_rows:
                # 院方口径（2026-10-10）：诊断范围无法确认按资料不足交付，不交付 uncertain。
                final_state, reason_code = "data_gap", "diagnosis_scope_uncertain"
                scope_resolution = "unknown"
            elif not uncertain_rows and not daily_scope_complete:
                final_state, reason_code = "data_gap", "source_unavailable"
            elif not uncertain_rows:
                final_state, reason_code = "not_applicable", "trigger_absent_complete"
            elif not strong_uncertain_rows:
                final_state, reason_code = "data_gap", "diagnosis_scope_uncertain"
            elif diffcase_rows and not any(
                isinstance(row.get("record_content"), str) and row["record_content"].strip()
                for row in diffcase_rows
            ):
                # 已定位资料行不能代替可读取正文；不借标题或非字符串补造正文。
                final_state, reason_code = "data_gap", "required_field_missing"
            elif diffcase_rows:
                final_state, reason_code = "compliant", "requirement_satisfied"
            else:
                final_state, reason_code = "non_compliant", "required_document_missing"
            scope_uncertain = reason_code == "diagnosis_scope_uncertain"
            body_gap_only = reason_code == "required_field_missing" and final_state == "data_gap" and extraction_error is None
            time_gap_only = bool(candidate_time_gap_rows) and reason_code == "authoritative_time_missing"
            selected_time_gap_refs: list[str] = []
            if admission_time is not None and not source_error:
                facts = {
                    "verification_kind": (
                        "uncertain_diagnosis_discussion_body_gap" if body_gap_only
                        else "uncertain_diagnosis_course_time_gap" if time_gap_only
                        else "uncertain_diagnosis_scope_unverified" if scope_uncertain
                        else "uncertain_diagnosis_discussion_check"
                    ),
                    "admission_time": admission_time.isoformat(sep=" "),
                    "uncertain_record_times": [
                        value.isoformat(sep=" ")
                        for row in (local_uncertain_rows if scope_uncertain else strong_uncertain_rows)
                        if (value := _row_time(row)) is not None
                    ],
                    "discussion_count": len(diffcase_rows),
                }
                if scope_resolution != "ready":
                    facts["diagnosis_scope_resolution"] = scope_resolution
                if body_gap_only:
                    facts["discussion_body_gap_count"] = len(diffcase_rows)
                if candidate_time_gap_rows:
                    facts["candidate_course_time_gap_count"] = len(candidate_time_gap_rows)
                if candidate_time_gap_rows or body_gap_only:
                    # 只给本次实际使用的病程和讨论附加精确文书引用。
                    # 无ID或重复ID仍保留既有来源快照锚，不能制造定位坐标。
                    consumed_courses = (*strong_uncertain_rows, *candidate_time_gap_rows)
                    for source_key, consumed_rows in (
                        ("daily_course_record", consumed_courses),
                        ("diffcase_discussion_record", diffcase_rows),
                    ):
                        document_rows = evidence_materials.document_rows(source_key, snapshot=evidence_snapshot)
                        for reference, row in document_rows:
                            document_id = _clean(row.get("document_id") or row.get("id"))
                            if (document_id and row in consumed_rows and sum(
                                _clean(other.get("document_id") or other.get("id")) == document_id
                                for _, other in document_rows
                            ) == 1):
                                selected_time_gap_refs.append(reference)
                display.append((rule_id, facts))
            decisions.append(_decision(
                rule_id=rule_id, snapshot=evidence_snapshot,
                source_keys=(
                    "inpat_registration",
                    "admission_record",
                    "daily_course_record",
                    "diffcase_discussion_record",
                ),
                final_state=final_state, reason_code=reason_code,
                document_refs=selected_time_gap_refs,
            ))
            continue

        if rule_id in CRITICAL_VALUE_RULE_IDS:
            if rule_id in critical_value_display_by_rule:
                display.append((rule_id, critical_value_display_by_rule[rule_id]))
            decisions.append(critical_value_decisions_by_rule[rule_id])
            continue

        if rule_id in ANTIMICROBIAL_RULE_IDS:
            if rule_id in antimicrobial_display_by_rule:
                display.append((rule_id, antimicrobial_display_by_rule[rule_id]))
            decisions.append(antimicrobial_decisions_by_rule[rule_id])
            continue

        if rule_id == "LX0609-07-01-03":
            source_keys = (
                "inpat_registration", "admission_record", "bloodtrans_record", "labtest_item_report",
                "daily_course_record", "senior_course_record", "inpat_nondrug_order", "inpat_drug_order",
            )
            performance_rows = tuple(bloodtrans_record_rows)
            dedicated_performance_source = bool(performance_rows)
            if not performance_rows:
                performance_rows = select_transfusion_course_candidates((*daily_rows, *senior_rows))
                if performance_rows:
                    transfusion_course_extraction = await classify_transfusion_course_records(performance_rows, llm_client)
                    if transfusion_course_extraction.state in {"absent", "present"}:
                        valid_ids = set(transfusion_course_extraction.valid_document_ids)
                        performance_rows = tuple(row for row in performance_rows
                                                 if str(row.get("document_id", row.get("id"))) in valid_ids)
            pending_order = any(
                re.search(r"输血|输(?:注|入)?(?:红细胞|悬浮红|去白|血浆|血小板|冷沉淀|全血)",
                          _clean(row.get("order_name") or row.get("generic_name")))
                for row in (*nondrug_order_rows, *drug_order_rows)
                if not any(word in _clean(row.get("order_status")) for word in ("取消", "作废", "撤销", "未执行"))
            )
            transfusion_source_error = bloodtrans_record_error
            # 无专用输血记录时实施事实靠病程兜底：病程读取失败不能当作“没有输血”或“全部已核”。
            course_fallback_error = "" if dedicated_performance_source else (daily_error or senior_error)
            order_source_error = nondrug_order_error or drug_order_error
            actual_transfusion_rows: tuple[Mapping[str, Any], ...] = ()
            consumed_bloodtrans_rows: list[Mapping[str, Any]] = []
            unconfirmed_record_count = 0
            extraction_reason = ""
            performed_time_missing = False
            if transfusion_source_error:
                final_state, reason_code = "data_gap", transfusion_source_error
            elif transfusion_course_extraction is not None and transfusion_course_extraction.state == "technical_error":
                final_state, reason_code = "technical_error", transfusion_course_extraction.reason_code or "model_invalid_output"
            elif transfusion_course_extraction is not None and transfusion_course_extraction.state == "data_gap":
                final_state, reason_code = "data_gap", "semantic_extraction_unresolved"
            elif not performance_rows:
                final_state, reason_code = (
                    ("data_gap", course_fallback_error) if course_fallback_error
                    else ("data_gap", "positive_assertion_not_explicit") if pending_order
                    else ("data_gap", order_source_error) if order_source_error
                    else ("not_applicable", "trigger_absent_complete")
                )
            else:
                transfusion_performance_extraction = await extract_transfusion_performance(
                    [{**row, "record_time": _row_time(row)} for row in performance_rows], llm_client,
                )
                extraction_reason = transfusion_performance_extraction.reason_code
                # 全部专用行均用于事实抽取或范围门控；否定资料不计入实施事件。
                consumed_bloodtrans_rows = list(performance_rows)
                confirmed_records = []
                for row, state, event_time in zip(
                    performance_rows,
                    transfusion_performance_extraction.states,
                    transfusion_performance_extraction.event_times,
                ):
                    if state == "performed" and (
                        event_time is not None or (dedicated_performance_source and _row_time(row) is not None)
                    ):
                        # 正文写明实际开始时刻时按开始时刻核对“输血前”；否则沿用记录时间合同。
                        confirmed_records.append(
                            {**row, "transfution_datetime": event_time.isoformat(sep=" ")}
                            if event_time is not None else {**row, "record_time": _row_time(row)}
                        )
                    elif state in {"performed", "unknown"}:
                        unconfirmed_record_count += 1
                        performed_time_missing = performed_time_missing or state == "performed"
                actual_transfusion_rows = tuple(confirmed_records)
                extraction_failed = transfusion_performance_extraction.technical_failure
                if extraction_failed:
                    # 实施抽取的模型调用失败不代表病历资料缺失，不能要求医院补写实施事实。
                    final_state, reason_code = "technical_error", extraction_reason
                elif not actual_transfusion_rows:
                    final_state = "data_gap"
                    reason_code = (
                        "authoritative_time_missing" if performed_time_missing
                        else extraction_reason or "positive_assertion_not_explicit"
                    )
                elif registration_error:
                    final_state, reason_code = "data_gap", registration_error
                elif lab_item_error:
                    final_state, reason_code = "data_gap", lab_item_error
                else:
                    final_state, detail_reason, facts = evaluate_pretransfusion_nine_items(
                        {
                            "inpat_registration": list(registration_rows) if any(
                                resolve_pretransfusion_admission_time(row) is not None for row in registration_rows
                            ) else list(admission_rows),
                            "performed_transfusion_events": list(actual_transfusion_rows),
                            "labtest_item_report": list(lab_item_rows),
                            "blood_application": [],
                            "__logical_source_states__": {
                                "labtest_item_report": "available" if lab_item_rows else "empty",
                            },
                        },
                        require_current_stay=True,
                    )
                    reason_code = {
                        "pretransfusion_items_complete": "requirement_satisfied",
                        "pretransfusion_items_incomplete": "requirement_violated",
                        "pretransfusion_tests_after_transfusion": "requirement_violated",
                        "pretransfusion_test_time_missing": "authoritative_time_missing",
                        "authoritative_time_missing": "authoritative_time_missing",
                        "transfusion_time_unavailable": "authoritative_time_missing",
                        "admission_time_unavailable": "authoritative_time_missing",
                        "pretransfusion_item_contract_unavailable": "source_unavailable",
                        "pretransfusion_lab_results_absent": "source_unavailable",
                        "pretransfusion_tests_outside_current_stay": "requirement_violated",
                        "source_query_error": "source_query_error",
                    }.get(detail_reason, "required_field_missing")
                    if final_state == "compliant" and unconfirmed_record_count and extraction_failed:
                        # 结构化输注已可核对，但其余记录因模型失败未核实实施，不能确认合规；
                        # 不合规结论只依赖已确认事件，照常保留。
                        final_state, reason_code, facts = "technical_error", extraction_reason, None
                    elif final_state == "compliant" and unconfirmed_record_count:
                        final_state = "data_gap"
                        reason_code = "authoritative_time_missing" if performed_time_missing else extraction_reason or "positive_assertion_not_explicit"
                        facts = None
                    elif final_state == "non_compliant" and unconfirmed_record_count and facts is not None:
                        facts = {**facts, "unconfirmed_record_count": unconfirmed_record_count}
                    if final_state == "compliant" and course_fallback_error:
                        # 读取失败的病程里可能还有未核对的输血事件，不能确认合规。
                        final_state, reason_code, facts = "data_gap", course_fallback_error, None
                    if facts is not None:
                        display.append((rule_id, dict(facts)))
            decisions.append(_decision(
                rule_id=rule_id, snapshot=evidence_snapshot,
                source_keys=source_keys,
                final_state=final_state, reason_code=reason_code,
                exact_document_refs=bool(consumed_bloodtrans_rows) and not transfusion_source_error,
                document_refs=(
                    _070_document_refs(snapshot=evidence_snapshot, materials=evidence_materials,
                        consumed_bloodtrans_rows=consumed_bloodtrans_rows,
                        include_pretransfusion_materials=bool(actual_transfusion_rows))
                    if (actual_transfusion_rows or consumed_bloodtrans_rows) and not transfusion_source_error
                    else ()
                ),
            ))
            continue

        if rule_id == "LX0609-10-03-01":
            # 院方口径（2026-10-11）：有创操作目录为院方目录中的治疗性操作与介入治疗
            # 共 92 项。运行病历只看医嘱（模型把不规范的医嘱名称归入目录）；终末质控
            # 以原始医嘱及文书记载核对；不以首页编码触发。
            final_state, reason_code = "", ""
            invasive_document_refs: tuple[str, ...] = ()
            affirmative_invasive_window = False
            triggers: tuple[Any, ...] = ()
            order_rows = _invasive_candidate_order_rows(nondrug_order_rows)
            if nondrug_order_error:
                final_state, reason_code = "data_gap", nondrug_order_error
            else:
                mapping = await map_orders_to_invasive_catalog(
                    [row.get("order_name") for row in order_rows], llm_client,
                )
                invasive_extractions.append(mapping)
                if mapping.state == "technical_error":
                    final_state, reason_code = "technical_error", mapping.reason_code
                elif mapping.state == "unresolved":
                    final_state, reason_code = "data_gap", mapping.reason_code
                else:
                    triggers = _merge_invasive_triggers((
                        *_invasive_order_triggers(order_rows, mapping.mapped),
                    ))
                    if not triggers:
                        final_state, reason_code = "not_applicable", "trigger_absent_complete"
                    elif any(trigger.anchor_date is None for trigger in triggers):
                        final_state, reason_code = "data_gap", "authoritative_time_missing"
                    elif (
                        first_course_error or daily_error or senior_error
                        or postop_first_error or surgery_record_error
                    ):
                        final_state, reason_code = "data_gap", (
                            first_course_error or daily_error or senior_error
                            or postop_first_error or surgery_record_error
                        )
            if not final_state:
                # 0910 源库日常病程为空、病程多记于查房记录，操作记录须同时核对
                # 首次病程、日常病程、查房记录、术后首次病程与手术记录。
                candidate_records = tuple(
                    (source, row)
                    for source, rows in (
                        ("first_course_record", first_course_rows),
                        ("daily_course_record", daily_rows),
                        ("senior_course_record", senior_rows),
                        ("postsurg_firstcourse_record", postop_first_rows),
                        ("surgery_record", surgery_record_rows),
                    )
                    for row in rows
                )
                documentation = await check_invasive_procedure_records(
                    triggers, tuple(row for _source, row in candidate_records), llm_client,
                )
                invasive_extractions.append(documentation)
                states = dict(documentation.states)
                # 逐次（目录项+操作日）核对；客户事实沿用按目录项去重的名称形状。
                names = list(dict.fromkeys(trigger.procedure.name for trigger in triggers))
                missing_triggers = [
                    trigger for trigger in triggers
                    if states.get(_invasive_trigger_key(trigger)) == "not_documented"
                ]
                missing = [trigger.procedure.name for trigger in missing_triggers]
                mature_missing = list(dict.fromkeys(
                    trigger.procedure.name for trigger in missing_triggers
                    if not antimicrobial_horizon_error and antimicrobial_evaluation_horizon is not None
                    and frozen_window_is_mature(antimicrobial_evaluation_horizon, datetime.combine(
                        trigger.anchor_date + timedelta(days=INVASIVE_RECORD_WINDOW_DAYS), datetime.min.time()))
                ))
                if documentation.state == "technical_error":
                    final_state, reason_code = "technical_error", documentation.reason_code
                elif documentation.state == "unresolved":
                    final_state, reason_code = "data_gap", documentation.reason_code
                elif missing and (antimicrobial_horizon_error or antimicrobial_evaluation_horizon is None):
                    final_state, reason_code = "data_gap", antimicrobial_horizon_error or "authoritative_time_missing"
                elif missing and not mature_missing:
                    if any(state == "uncertain" for state in states.values()):
                        final_state, reason_code = "data_gap", "semantic_extraction_unresolved"
                    elif any(
                        after_frozen_horizon(
                            datetime.combine(trigger.anchor_date, datetime.min.time()),
                            antimicrobial_evaluation_horizon,
                        )
                        for trigger in triggers
                    ):
                        final_state, reason_code = "data_gap", "authoritative_time_conflict"
                    else:
                        final_state, reason_code = "not_applicable", "evaluation_window_not_mature"
                elif missing and not all(evidence_materials.permits_absence(source) for source in (
                    "first_course_record", "daily_course_record", "senior_course_record",
                    "postsurg_firstcourse_record", "surgery_record",
                )):
                    final_state, reason_code = "data_gap", "source_unavailable"
                elif missing:
                    final_state, reason_code = "non_compliant", "required_document_missing"
                    display.append((rule_id, {
                        "failure_kind": "invasive_procedure_record_missing",
                        "procedures": names,
                        "procedure_count": len(names),
                        "missing_procedures": mature_missing,
                    }))
                elif any(state == "uncertain" for state in states.values()):
                    final_state, reason_code = "data_gap", "semantic_extraction_unresolved"
                else:
                    final_state, reason_code = "compliant", "requirement_satisfied"
                    display.append((rule_id, {
                        "verification_kind": "invasive_procedure_record_complete",
                        "procedures": names,
                        "procedure_count": len(names),
                    }))
                if final_state == "compliant" or reason_code == "evaluation_window_not_mature":
                    invasive_binding = bind_consumed_continuity_document_rows(
                        snapshot=evidence_snapshot,
                        materials=evidence_materials,
                        consumed_rows=(
                            *(("inpat_nondrug_order", row) for trigger in triggers for row in trigger.orders),
                            *(candidate_records[index] for index in documentation.selected_record_indexes),
                        ),
                    )
                    if invasive_binding.binding_failed or not invasive_binding.document_refs:
                        final_state, reason_code = "technical_error", "snapshot_mismatch"
                    else:
                        invasive_document_refs = invasive_binding.document_refs
                        if reason_code == "evaluation_window_not_mature":
                            horizon_refs = _fact_refs(evidence_snapshot, ("evaluation_context.horizon",))
                            affirmative_invasive_window = bool(horizon_refs)
                            invasive_document_refs += horizon_refs
            decisions.append(_decision(
                rule_id=rule_id, snapshot=evidence_snapshot,
                source_keys=(
                    "inpat_nondrug_order", "first_course_record", "daily_course_record",
                    "senior_course_record", "postsurg_firstcourse_record", "surgery_record",
                    "evaluation_context.horizon",
                ),
                final_state=final_state, reason_code=reason_code,
                document_refs=invasive_document_refs,
                exact_document_refs=bool(invasive_document_refs),
                affirmative_applicability=affirmative_invasive_window,
            ))
            continue

        if rule_id == "LX0609-10-04-01":
            from .extended_document.stage_summary_timeliness import evaluate_stage_summary_timeliness

            source_keys = ("summary_record", "handoff_record", "handover_record", "transfer_in_record", "transfer_out_record")
            all_sources = (*source_keys, "inpat_registration", "admission_record", "evaluation_context.horizon")
            try:
                documents = {source: _source_rows(evidence_materials, source) for source in source_keys}
                source_error = registration_error or admission_error or horizon_error or next(
                    (error for _, error in documents.values() if error), "",
                )
                outcome = evaluate_stage_summary_timeliness(
                    registration_rows=registration_rows, admission_rows=admission_rows,
                    document_rows={source: rows for source, (rows, _) in documents.items()},
                    horizon_rows=horizon_rows, source_error=source_error,
                )
                binding = bind_consumed_continuity_document_rows(
                    snapshot=evidence_snapshot, materials=evidence_materials,
                    consumed_rows=outcome.consumed_rows,
                )
                selected_refs = binding.document_refs
                if binding.binding_failed:
                    raise EvidenceMaterialUnavailable("selected_stage_document_unavailable")
            except Exception:
                decisions.append(_decision(rule_id=rule_id, snapshot=evidence_snapshot, source_keys=all_sources,
                    final_state="technical_error", reason_code="native_stage_summary_failure"))
                continue
            if outcome.display_facts is not None:
                display.append((rule_id, outcome.display_facts))
            decisions.append(_decision(rule_id=rule_id, snapshot=evidence_snapshot, source_keys=all_sources,
                final_state=outcome.final_state, reason_code=outcome.reason_code,
                document_refs=selected_refs, exact_document_refs=bool(selected_refs)))
            continue

        if rule_id == "LX0609-04-02-09":
            from .extended_document.death_record_timeliness import evaluate_death_record_timeliness

            try:
                effective_death_rows = _filter_death_rows_for_timeliness(death_rows)
                source_error = registration_error or death_error or discharge_error
                outcome = evaluate_death_record_timeliness(
                    death_rows=effective_death_rows, discharge_rows=discharge_rows,
                    registration_rows=registration_rows,
                    source_error=source_error,
                    frozen_at=evidence_snapshot.created_at,
                )
                # 活人出院病例（含无 document_title 的可见普通出院记录）与 04-02-06/04-02-08 保持一致判 not_applicable；
                # 若出院记录全为被冻结截断的未来死亡文书（无可见普通出院记录），仍保持 data_gap(source_empty)。
                from .basic_timeliness_facts import parse_authoritative_datetime as _parse_auth_dt

                frozen_cutoff = _parse_auth_dt(evidence_snapshot.created_at) if evidence_snapshot.created_at else None
                has_visible_ordinary_discharge = False
                for _drow in discharge_rows:
                    _dtitle = _clean(_drow.get("document_title"))
                    if "死亡" in _dtitle:
                        continue
                    _dclock_raw = authoritative_document_time_value(_drow) or _drow.get("discharge_time") or _drow.get("discharge_datetime")
                    _dclock = _parse_auth_dt(_dclock_raw) if _dclock_raw else None
                    if frozen_cutoff is not None and _dclock is not None and _dclock > frozen_cutoff:
                        continue
                    has_visible_ordinary_discharge = True
                    break
                if (
                    not source_error
                    and outcome.final_state == "data_gap"
                    and outcome.reason_code == "source_empty"
                    and death_state == "absent"
                    and has_visible_ordinary_discharge
                ):
                    decisions.append(_decision(
                        rule_id=rule_id, snapshot=evidence_snapshot,
                        source_keys=("inpat_registration", "death_record", "discharge_record"),
                        final_state="not_applicable", reason_code="trigger_absent_complete",
                    ))
                    continue
                # 只绑定执行器实际消费的原始行，避免同ID未来版本重新混入证据。
                binding = bind_consumed_continuity_document_rows(
                    snapshot=evidence_snapshot, materials=evidence_materials,
                    consumed_rows=outcome.consumed_rows,
                )
                selected_refs = binding.document_refs
                if binding.binding_failed:
                    raise EvidenceMaterialUnavailable("selected_death_document_unavailable")
            except Exception:
                # 新规则意外故障只影响自身，不重新裁定相邻死亡/出院规则。
                decisions.append(_decision(
                    rule_id=rule_id, snapshot=evidence_snapshot,
                    source_keys=("death_record", "discharge_record", "inpat_registration"),
                    final_state="technical_error", reason_code="native_death_timeliness_failure",
                ))
                continue
            if outcome.display_facts is not None:
                display.append((rule_id, outcome.display_facts))
            decisions.append(_decision(
                rule_id=rule_id, snapshot=evidence_snapshot,
                source_keys=("death_record", "discharge_record", "inpat_registration"),
                final_state=outcome.final_state, reason_code=outcome.reason_code,
                # 空集合也是执行器的明确选择，不能退回整个来源重新带入未来文书。
                document_refs=selected_refs, exact_document_refs=True,
            ))
            continue

        if rule_id in {"LX0609-09-02-01", "LX0609-04-02-06", "LX0609-04-02-08"}:
            source_error = registration_error or death_error or discharge_error
            if source_error and death_state == "unknown":
                decisions.append(
                    _decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(
                            "inpat_registration",
                            "death_record",
                            "discharge_record",
                        ),
                        final_state="data_gap",
                        reason_code=source_error,
                    )
                )
                continue
            if death_state == "absent":
                decisions.append(
                    _decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(
                            "inpat_registration",
                            "death_record",
                            "discharge_record",
                        ),
                        final_state="not_applicable",
                        reason_code="trigger_absent_complete",
                    )
                )
                continue
            if death_state != "present":
                decisions.append(
                    _decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(
                            "inpat_registration",
                            "death_record",
                            "discharge_record",
                        ),
                        final_state="data_gap",
                        reason_code=(
                            "authoritative_time_conflict"
                            if death_state == "conflict"
                            else "applicability_source_gap"
                        ),
                    )
                )
                continue

        if rule_id == "LX0609-04-02-08":
            try:
                death_document_rows = tuple(
                    (ref, row)
                    for ref, row in evidence_materials.document_rows(
                        "death_record", snapshot=evidence_snapshot
                    )
                    if not _is_ghost_death_row(row)
                )
            except EvidenceMaterialTruncated:
                death_document_rows = ()
                death_rule_error = "source_truncated"
            except EvidenceMaterialUnavailable:
                death_document_rows = ()
                death_rule_error = "source_unavailable"
            else:
                death_rule_error = death_error
            outcome = evaluate_rule_076(
                death_state=death_state,
                death_rows=death_document_rows,
                source_error=death_rule_error,
            )
            decisions.append(
                _decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        "inpat_registration",
                        "death_record",
                        "discharge_record",
                    ),
                    final_state=outcome.status,
                    reason_code=outcome.reason_code,
                    document_refs=outcome.document_refs,
                    criterion_results=outcome.criterion_results,
                    exact_document_refs=bool(outcome.document_refs),
                    positive_document_refs=(
                        outcome.document_refs if outcome.status == "non_compliant" else ()
                    ),
                )
            )
            continue

        if rule_id == "LX0609-04-02-06" and death_error:
            decisions.append(_decision(rule_id=rule_id, snapshot=evidence_snapshot, source_keys=("death_record",), final_state="data_gap", reason_code=death_error))
            continue

        if rule_id == "LX0609-04-02-06":
            final_state = "compliant" if death_rows else "non_compliant"
            death_document_refs = _death_document_refs(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                selected_document_refs=tuple(
                    {
                        "source_type": "death_record",
                        "source_document_id": _clean(
                            row.get("document_id") or row.get("id")
                        ),
                    }
                    for row in death_rows
                    if _clean(row.get("document_id") or row.get("id"))
                ),
            )
            display.append((rule_id, {
                "verification_kind": "death_record_presence_check",
                "death_confirmed": True,
                "death_time": death_time.isoformat(sep=" ") if death_time else None,
                "death_record_count": len(death_rows),
            }))
            decisions.append(
                _decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=("inpat_registration", "death_record"),
                    final_state=final_state,
                    reason_code=(
                        "requirement_satisfied"
                        if death_rows
                        else "required_document_missing"
                    ),
                    document_refs=death_document_refs,
                    # 无可定位文书 ID 时仍保留原来源级事实引用，让 Binding
                    # 维持既有临床结论；公共投影会因没有真实 ID 而不展示证据。
                    exact_document_refs=bool(death_document_refs),
                )
            )
            continue

        if rule_id == "LX0609-09-02-01":
            effective_horizon_rows = _resolve_death_discussion_horizon_rows(
                horizon_rows=horizon_rows,
                horizon_error=horizon_error,
                death_time=death_time,
                snapshot=evidence_snapshot,
                registration_rows=registration_rows,
                death_rows=death_rows,
            )
            outcome = evaluate_death_discussion_timeliness(
                death_time=death_time,
                death_rows=death_rows,
                discussion_rows=discussion_rows,
                discussion_error=discussion_error,
                horizon_rows=effective_horizon_rows,
                horizon_error=horizon_error,
            )
            if (
                outcome.final_state == "non_compliant"
                and outcome.reason_code == "required_document_missing"
                and not discussion_rows
                and not evidence_materials.permits_absence("death_discussion")
            ):
                # 死亡讨论表未确认全量同步（empty_unconfirmed）时，窗口届满仍降级为资料不足。
                outcome = replace(
                    outcome,
                    final_state="data_gap",
                    reason_code="source_unavailable",
                    display_facts=None,
                )
            if outcome.display_facts is not None:
                display.append((rule_id, outcome.display_facts))
            raw_selected_document_refs = (
                outcome.display_facts.get("source_document_refs")
                if isinstance(outcome.display_facts, Mapping)
                else ()
            )
            selected_document_refs = (
                tuple(item for item in raw_selected_document_refs if isinstance(item, Mapping))
                if isinstance(raw_selected_document_refs, (list, tuple))
                else ()
            )
            death_document_refs = _death_document_refs(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                selected_document_refs=selected_document_refs,
            )
            decisions.append(
                _decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        "death_record",
                        "death_discussion",
                        "evaluation_context.horizon",
                    ),
                    final_state=outcome.final_state,
                    reason_code=outcome.reason_code,
                    document_refs=death_document_refs,
                    # 没有真实文书 ID 时不能把正常资料缺失升级成技术错误；仅在
                    # 已选择到同快照文书时收紧为逐行引用。
                    exact_document_refs=bool(death_document_refs),
                )
            )
            continue

        if rule_id in POSTOPERATIVE_RULE_IDS:
            postoperative_outcome = await execute_postoperative_family(
                rule_ids=(rule_id,),
                evidence_snapshot=evidence_snapshot,
                evidence_materials=evidence_materials,
                llm_client=llm_client,
                source_cache=group_source_cache,
            )
            postoperative_outcomes.append(postoperative_outcome)
            display.extend(postoperative_outcome.display_facts)
            decisions.extend(postoperative_outcome.decisions)
            continue

        if rule_id == "LX0609-04-02-07":
            outcome = evaluate_consultation_timeliness(
                consultation_rows=consultation_rows,
                consultation_error=consultation_error,
            )
            if outcome.display_facts is not None:
                display.append((rule_id, outcome.display_facts))
            consultation_binding = bind_consultation_evidence(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                consultation_rows=consultation_rows,
                display_facts=outcome.display_facts,
                consumed_document_rows=outcome.consumed_document_rows,
            )
            decisions.append(
                _decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        ()
                        if consultation_binding.document_refs
                        else ("consultation_record",)
                    ),
                    document_refs=consultation_binding.document_refs,
                    exact_document_refs=bool(consultation_binding.document_refs),
                    final_state=(
                        "technical_error"
                        if consultation_binding.binding_failed
                        else outcome.final_state
                    ),
                    reason_code=(
                        "snapshot_mismatch"
                        if consultation_binding.binding_failed
                        else outcome.reason_code
                    ),
                )
            )
            continue

        if rule_id == "LX0609-10-01-01":
            outcome = evaluate_physician_handoff(
                physician_change_rows=physician_change_rows,
                physician_change_error=physician_change_error,
                nondrug_order_rows=nondrug_order_rows,
                nondrug_order_error=nondrug_order_error,
                daily_course_rows=daily_rows,
                daily_course_error=daily_error,
                daily_scope_complete=daily_scope_complete,
                handoff_rows=handoff_rows,
                handoff_error=handoff_error,
                handover_rows=handover_rows,
                handover_error=handover_error,
                evaluation_horizon_datetime=antimicrobial_evaluation_horizon,
                evaluation_horizon_error=antimicrobial_horizon_error or "",
            )
            if outcome.display_facts is not None:
                display.append((rule_id, outcome.display_facts))
            handoff_binding = bind_handoff_evidence(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                handoff_rows=handoff_rows,
                handover_rows=handover_rows,
                display_facts=outcome.display_facts,
                daily_course_rows=daily_rows,
            )
            pending_handoff_refs: tuple[str, ...] = ()
            if outcome.pending_change_rows and outcome.pending_binding_facts:
                pending_facts = outcome.pending_binding_facts
                event_facts = pending_facts.get("events")
                needed_record_count = (
                    sum(bool(event.get(field)) for event in event_facts for field in ("handoff_time", "handover_time"))
                    if event_facts is not None
                    else len(pending_facts.get("handoff_times", ())) + len(pending_facts.get("handover_times", ()))
                )
                selections = tuple(
                    (reference["source_type"], reference["source_document_id"])
                    for reference in pending_facts.get("source_document_refs", ())
                )
                selected_handoff_rows = tuple(
                    (source, row)
                    for source, rows in (("handoff_record", handoff_rows), ("handover_record", handover_rows))
                    for row in rows
                    if (source, _clean(row.get("document_id") or row.get("id"))) in selections
                )
                if (
                    len(selected_handoff_rows) == len(selections) == needed_record_count
                    and any(source == "handoff_record" for source, _row in selected_handoff_rows)
                ):
                    pending_binding = bind_consumed_continuity_document_rows(
                        snapshot=evidence_snapshot,
                        materials=evidence_materials,
                        consumed_rows=(
                            *((outcome.change_source_key, row) for row in outcome.pending_change_rows),
                            *selected_handoff_rows,
                        ),
                    )
                    horizon_refs = _fact_refs(evidence_snapshot, ("evaluation_context.horizon",))
                    if pending_binding.document_refs and horizon_refs:
                        pending_handoff_refs = (*pending_binding.document_refs, *horizon_refs)
            decisions.append(
                _decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        (outcome.change_source_key, "evaluation_context.horizon")
                    ),
                    document_refs=pending_handoff_refs or handoff_binding.document_refs,
                    # physician_change_event 尚未纳入客户文书投影白名单。保留它的
                    # snapshot 判定锚点，并只让已匹配的交/接班文书进入公共证据；
                    # 兼容字段待后续结构提交统一删除。
                    exact_document_refs=bool(pending_handoff_refs),
                    affirmative_applicability=bool(pending_handoff_refs),
                    final_state=(
                        "technical_error"
                        if handoff_binding.binding_failed
                        else outcome.final_state
                    ),
                    reason_code=(
                        "snapshot_mismatch"
                        if handoff_binding.binding_failed
                        else outcome.reason_code
                    ),
                )
            )
            continue

        if rule_id in {"LX0609-10-02-01", "LX0609-10-02-02"}:
            transfer_visibility_date = None
            transfer_visibility_error = None
            if rule_id == "LX0609-10-02-01" and len(horizon_rows) == 1 and horizon_rows[0].get("basis") == "discharge_date":
                try:
                    transfer_visibility_date = date.fromisoformat(str(horizon_rows[0].get("task_frozen_date") or ""))
                except ValueError:
                    transfer_visibility_error = "authoritative_time_missing"
            outcome = evaluate_transfer_documentation(
                rule_id=rule_id,
                nondrug_order_error=nondrug_order_error,
                transfer_in_error=transfer_in_error,
                transfer_out_error=transfer_out_error,
                nondrug_order_rows=nondrug_order_rows,
                transfer_in_rows=transfer_in_rows,
                transfer_out_rows=transfer_out_rows,
                evaluation_horizon_date=transfer_horizon_date,
                evaluation_horizon_datetime=transfer_horizon_datetime,
                evaluation_horizon_error=transfer_horizon_error or transfer_visibility_error,
                evaluation_visibility_date=transfer_visibility_date,
            )
            final_state, reason_code = outcome.final_state, outcome.reason_code
            if outcome.display_facts is not None:
                display.append((rule_id, outcome.display_facts))
            transfer_binding = bind_transfer_evidence(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                nondrug_order_rows=nondrug_order_rows,
                transfer_in_rows=transfer_in_rows,
                transfer_out_rows=transfer_out_rows,
                display_facts=outcome.display_facts,
                consumed_rows=outcome.consumed_rows,
            )
            decisions.append(
                _decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        () if transfer_binding.document_refs else ("inpat_nondrug_order",)
                    ),
                    document_refs=transfer_binding.document_refs,
                    exact_document_refs=bool(transfer_binding.document_refs),
                    final_state=(
                        "technical_error"
                        if transfer_binding.binding_failed
                        else final_state
                    ),
                    reason_code=(
                        "snapshot_mismatch"
                        if transfer_binding.binding_failed
                        else reason_code
                    ),
                )
            )
            continue

        if rule_id == "LX0609-12-02-01":
            if not diagnosis_rows:
                course_event_rows = tuple(
                    (_row_text(row), source_key, row)
                    for source_key, source_rows in (
                        ("daily_course_record", daily_rows),
                        ("senior_course_record", senior_rows),
                    )
                    for row in source_rows
                    if _has_explicit_diagnosis_change_event(_row_text(row))
                )
                # 触发条件不成立时，判定引用的来源快照就是两条完整可读的
                # 声明通道；病程事件驱动的分支自行绑定逐行文书引用，其余
                # 资料缺口分支维持空的来源引用集合。
                decision_source_keys: tuple[str, ...] = ()
                if diagnosis_error:
                    final_state, reason_code = "data_gap", diagnosis_error
                elif daily_error or senior_error:
                    final_state, reason_code = (
                        "data_gap",
                        daily_error or senior_error,
                    )
                elif admission_diagnosis_error:
                    # 结构化变更声明的来源不可读或截断时不能断言“未发生变更”。
                    final_state, reason_code = (
                        "data_gap",
                        admission_diagnosis_error,
                    )
                elif not course_event_rows:
                    # 入院记录诊断显式声明了修正/补充诊断时，变更已经发生；
                    # 后续只按同一理由/依据门禁判断是否记录了事由。
                    declared_diagnosis_names = _diagnosis_change_declarations(
                        admission_diagnosis_rows
                    )
                    if not declared_diagnosis_names and not daily_scope_complete:
                        final_state, reason_code = "data_gap", "source_unavailable"
                    elif not declared_diagnosis_names:
                        # 074 的触发条件只能由“观察到”修正/补充诊断的显式声明
                        # 成立，它有两条并列且都完整可读的声明通道：病程正文
                        # 变更表述（上面的 course_event_rows）与入院记录诊断的
                        # 结构化变更声明栏。两条通道都无声明即为完整输入上的
                        # 确定性否定，触发条件不成立，而不是资料缺口；来源
                        # 不可读/截断已在上方 admission_diagnosis_error 分支
                        # fail-closed 保持 data_gap。
                        final_state, reason_code = (
                            "not_applicable",
                            "trigger_absent_complete",
                        )
                        # 两条通道的读取证据：diagnosis 表与入院记录诊断声明栏
                        # 均已完整读取且无声明。绑定为最终判定的 fact_refs 是
                        # 公共绑定层对 not_applicable 的既有合同要求（见
                        # decision_binding._requires_evidence_ref）；它们不是
                        # 文书坐标，客户证据投影对 trigger_absent_complete 保持
                        # 空定位。
                        decision_source_keys = (
                            "diagnosis",
                            "admission_record_diagnosis",
                        )
                    else:
                        declaration_rows = tuple(
                            row
                            for row in admission_diagnosis_rows
                            if _clean(row.get("diagnosis_type"))
                            in _ADMISSION_DIAGNOSIS_CHANGE_TYPES
                            and _normalized_admission_diagnosis_name(
                                row.get("diagnosis_name")
                            )
                            and _clean(row.get("document_id") or row.get("id"))
                        )
                        course_sources = (
                            ("daily_course_record", daily_rows),
                            ("senior_course_record", senior_rows),
                        )
                        declared_candidates = {
                            name: _diagnosis_change_candidates(
                                course_sources, diagnosis_name=name,
                            )
                            for name in declared_diagnosis_names
                        }
                        structured_pairs = tuple(
                            (source_key, row, text, name)
                            for name, candidates in declared_candidates.items()
                            for _time, text, source_key, row in candidates[:_DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE]
                        )
                        if not all(declared_candidates.values()) and not daily_scope_complete:
                            final_state, reason_code = "data_gap", "source_unavailable"
                            structured_facts = None
                        elif not all(declared_candidates.values()):
                            # 有声明的变更诊断在病程中从未提及：确定未记录理由与依据。
                            final_state, reason_code = (
                                "non_compliant",
                                "requirement_violated",
                            )
                            structured_facts = {
                                "verification_kind": "diagnosis_change_documentation_check",
                                "diagnosis_change_count": len(declared_diagnosis_names),
                                "reason_recorded": False,
                                "basis_recorded": False,
                            }
                        else:
                            (
                                final_state,
                                reason_code,
                                structured_facts,
                                diagnosis_change_extraction,
                            ) = await _assess_diagnosis_change_documentation(
                                structured_pairs, declared_diagnosis_names, llm_client,
                                incomplete_names=frozenset(name for name, candidates in declared_candidates.items() if len(candidates) > _DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE or not daily_scope_complete),
                            )
                        if structured_facts is not None:
                            display.append((rule_id, structured_facts))
                        consumed_course_rows: list[tuple[str, Mapping[str, Any]]] = []
                        for source_key, row, _text, _name in structured_pairs:
                            if not any(row is seen for _key, seen in consumed_course_rows):
                                consumed_course_rows.append((source_key, row))
                        structured_binding = bind_consumed_continuity_document_rows(
                            snapshot=evidence_snapshot,
                            materials=evidence_materials,
                            consumed_rows=tuple(
                                ("admission_record_diagnosis", row)
                                for row in declaration_rows
                            )
                            + tuple(consumed_course_rows),
                        )
                        decisions.append(
                            _decision(
                                rule_id=rule_id,
                                snapshot=evidence_snapshot,
                                source_keys=(
                                    ()
                                    if structured_binding.document_refs
                                    else ("admission_record_diagnosis",)
                                ),
                                document_refs=structured_binding.document_refs,
                                exact_document_refs=bool(
                                    structured_binding.document_refs
                                ),
                                final_state=(
                                    "technical_error"
                                    if structured_binding.binding_failed
                                    else final_state
                                ),
                                reason_code=(
                                    "snapshot_mismatch"
                                    if structured_binding.binding_failed
                                    else reason_code
                                ),
                            )
                        )
                        continue
                else:
                    event_times = tuple(
                        _parse_datetime(authoritative_document_time_value(row))
                        for _text, _source_key, row in course_event_rows
                    )
                    if any(value is None for value in event_times):
                        final_state, reason_code = (
                            "data_gap",
                            "authoritative_time_missing",
                        )
                        display.append((rule_id, {
                            "failure_kind": "diagnosis_change_documentation_time_missing",
                            "diagnosis_change_count": len(course_event_rows),
                            "untimed_document_count": sum(
                                value is None for value in event_times
                            ),
                            "issue": "candidate_document_time_missing",
                        }))
                    else:
                        diagnosis_change_extraction = (
                            await extract_diagnosis_change_documentation(
                                tuple(
                                    DiagnosisChangeDocumentInput(
                                        local_doc_id=f"doc_{index:02d}",
                                        source_type=source_key,
                                        text=text,
                                    )
                                    for index, (text, source_key, _row) in enumerate(
                                        course_event_rows, 1
                                    )
                                ),
                                llm_client,
                                freeze_scope=evidence_snapshot.visit_ref if evidence_snapshot is not None else None,
                            )
                        )
                        if diagnosis_change_extraction.state != "ready":
                            final_state = diagnosis_change_extraction.state
                            reason_code = diagnosis_change_extraction.reason_code
                        else:
                            assertion_states = tuple(
                                state
                                for assertion in diagnosis_change_extraction.assertions
                                for state in (
                                    assertion.reason_state,
                                    assertion.basis_state,
                                )
                            )
                            if "missing" in assertion_states and not daily_scope_complete:
                                final_state, reason_code = "data_gap", "source_unavailable"
                            elif "missing" in assertion_states:
                                final_state, reason_code = (
                                    "non_compliant",
                                    "requirement_violated",
                                )
                            elif "unknown" in assertion_states:
                                final_state, reason_code = (
                                    "uncertain",
                                    "semantic_low_confidence",
                                )
                            else:
                                final_state, reason_code = (
                                    "compliant",
                                    "requirement_satisfied",
                                )
                            if final_state in {"compliant", "non_compliant"}:
                                display.append((rule_id, {
                                    "verification_kind": "diagnosis_change_documentation_check",
                                    "diagnosis_change_count": len(course_event_rows),
                                    "reason_recorded": all(
                                        item.reason_state == "present"
                                        for item in diagnosis_change_extraction.assertions
                                    ),
                                    "basis_recorded": all(
                                        item.basis_state == "present"
                                        for item in diagnosis_change_extraction.assertions
                                    ),
                                }))
                course_binding = bind_consumed_continuity_document_rows(
                    snapshot=evidence_snapshot,
                    materials=evidence_materials,
                    consumed_rows=tuple(
                        (source_key, row)
                        for _text, source_key, row in course_event_rows
                    ),
                )
                decisions.append(
                    _decision(
                        rule_id=rule_id,
                        snapshot=evidence_snapshot,
                        source_keys=(
                            decision_source_keys
                            if final_state == "not_applicable"
                            else ()
                        ),
                        document_refs=course_binding.document_refs,
                        exact_document_refs=bool(course_event_rows),
                        final_state=(
                            "technical_error"
                            if course_binding.binding_failed
                            else final_state
                        ),
                        reason_code=(
                            "snapshot_mismatch"
                            if course_binding.binding_failed
                            else reason_code
                        ),
                    )
                )
                continue
            change_events: list[tuple[datetime, str, Mapping[str, Any]]] = []
            candidate_rows: tuple[
                tuple[datetime | None, str, str, Mapping[str, Any]], ...
            ] = ()
            if diagnosis_error or daily_error or senior_error:
                final_state, reason_code = (
                    "data_gap",
                    diagnosis_error or daily_error or senior_error,
                )
            else:
                diagnoses_by_slot: dict[
                    tuple[str, str], list[tuple[datetime, str, Mapping[str, Any]]]
                ] = {}
                invalid_reason: str | None = None
                association_issue: str | None = None
                for row in diagnosis_rows:
                    diagnosis_time = _parse_datetime(row.get("diagnosis_datetime"))
                    diagnosis_name = _clean(row.get("diagnosis_name"))
                    diagnosis_type = _clean(row.get("diagnosis_type")).casefold()
                    diagnosis_no = _clean(row.get("diagnosis_no")).casefold()
                    if diagnosis_time is None or not diagnosis_name:
                        invalid_reason = "authoritative_time_missing"
                        break
                    if not diagnosis_type or not diagnosis_no:
                        invalid_reason = "association_failed"
                        association_issue = "slot_missing"
                        break
                    diagnoses_by_slot.setdefault(
                        (diagnosis_type, diagnosis_no), []
                    ).append((diagnosis_time, diagnosis_name, row))

                if invalid_reason is None:
                    for slot_diagnoses in diagnoses_by_slot.values():
                        names_by_time: dict[datetime, set[str]] = {}
                        for diagnosis_time, diagnosis_name, _row in slot_diagnoses:
                            names_by_time.setdefault(diagnosis_time, set()).add(diagnosis_name)
                        if any(len(names) > 1 for names in names_by_time.values()):
                            invalid_reason = "association_failed"
                            association_issue = "same_time_conflict"
                            break
                        ordered_diagnoses = sorted(
                            (
                                (
                                    diagnosis_time,
                                    next(iter(names)),
                                    next(
                                        row
                                        for candidate_time, candidate_name, row
                                        in slot_diagnoses
                                        if candidate_time == diagnosis_time
                                        and candidate_name in names
                                    ),
                                )
                                for diagnosis_time, names in names_by_time.items()
                            ),
                            key=lambda item: item[0],
                        )
                        change_events.extend(
                            (current_time, current_name, current_row)
                            for (_, previous_name, _), (current_time, current_name, current_row) in zip(
                                ordered_diagnoses, ordered_diagnoses[1:]
                            )
                            if current_name != previous_name
                        )

                if invalid_reason is not None:
                    final_state, reason_code = "data_gap", invalid_reason
                    if invalid_reason == "association_failed":
                        display.append((rule_id, {
                            "failure_kind": "diagnosis_change_association_failed",
                            "diagnosis_record_count": len(diagnosis_rows),
                            "diagnosis_change_count": len(change_events),
                            "association_issue": association_issue,
                        }))
                elif not change_events:
                    final_state, reason_code = (
                        "not_applicable",
                        "trigger_absent_complete",
                    )
                else:
                    course_sources = (
                        ("daily_course_record", daily_rows),
                        ("senior_course_record", senior_rows),
                    )
                    change_names = tuple(dict.fromkeys(name for _time, name, _row in change_events))
                    selected_candidates: list[tuple[datetime | None, str, str, Mapping[str, Any]]] = []
                    table_pairs: list[tuple[str, Mapping[str, Any], str, str]] = []
                    untimed_only = False
                    incomplete_names: set[str] = set()
                    unmentioned = False
                    for change_time, diagnosis_name, _change_row in change_events:
                        mentions = _diagnosis_change_candidates(
                            course_sources, diagnosis_name=diagnosis_name,
                        )
                        candidates = tuple(
                            item for item in mentions if item[0] is None or item[0] >= change_time
                        )
                        # 名称、理由与依据必须属于变更之后的同一条病程，不借用其他诊断的时间。
                        timed = tuple(item for item in candidates if item[0] is not None)
                        if len(timed) > _DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE or len(timed) < len(candidates):
                            incomplete_names.add(diagnosis_name)
                        timed = timed[:_DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE]
                        if timed:
                            table_pairs.extend(
                                (source_key, row, text, diagnosis_name)
                                for _time, text, source_key, row in timed
                            )
                            selected_candidates.extend(
                                item for item in timed
                                if not any(item[3] is seen[3] for seen in selected_candidates)
                            )
                        elif candidates:
                            untimed_only = True
                            selected_candidates.extend(candidates)
                        else:
                            unmentioned = True
                            # 仅有变更之前的提及：不能证明本次变更的理由，作为不合规证据展示。
                            selected_candidates.extend(mentions)
                    candidate_rows = tuple(selected_candidates)
                    if unmentioned and not daily_scope_complete:
                        final_state, reason_code = "data_gap", "source_unavailable"
                    elif unmentioned:
                        # 变更后诊断在变更之后的病程中从未提及：确定未记录理由与依据。
                        final_state, reason_code = (
                            "non_compliant",
                            "requirement_violated",
                        )
                        display.append((rule_id, {
                            "verification_kind": "diagnosis_change_documentation_check",
                            "diagnosis_change_count": len(change_events),
                            "reason_recorded": False,
                            "basis_recorded": False,
                        }))
                    elif untimed_only:
                        final_state, reason_code = (
                            "data_gap",
                            "authoritative_time_missing",
                        )
                        display.append((rule_id, {
                            "failure_kind": "diagnosis_change_documentation_time_missing",
                            "diagnosis_change_count": len(change_events),
                            "untimed_document_count": sum(item[0] is None for item in candidate_rows),
                            "issue": "candidate_document_time_missing",
                        }))
                    else:
                        (
                            final_state,
                            reason_code,
                            table_facts,
                            diagnosis_change_extraction,
                        ) = await _assess_diagnosis_change_documentation(
                            table_pairs, change_names, llm_client, incomplete_names=frozenset(incomplete_names if daily_scope_complete else change_names),
                        )
                        if table_facts is not None:
                            display.append((rule_id, table_facts))
            diagnosis_binding = bind_consumed_continuity_document_rows(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                consumed_rows=tuple(
                    ("diagnosis", row) for _time, _name, row in change_events
                )
                + tuple(
                    (source_key, row)
                    for _time, _text, source_key, row in candidate_rows
                ),
            )
            decisions.append(
                _decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        ()
                        if diagnosis_binding.document_refs
                        else ("diagnosis",)
                    ),
                    document_refs=diagnosis_binding.document_refs,
                    exact_document_refs=bool(diagnosis_binding.document_refs),
                    final_state=(
                        "technical_error"
                        if diagnosis_binding.binding_failed
                        else final_state
                    ),
                    reason_code=(
                        "snapshot_mismatch"
                        if diagnosis_binding.binding_failed
                        else reason_code
                    ),
                )
            )
            continue

        decisions.append(
            _decision(
                rule_id=rule_id,
                snapshot=evidence_snapshot,
                source_keys=EXTENDED_DOCUMENT_SOURCE_KEYS,
                final_state="data_gap",
                reason_code="source_readiness_unproven",
            )
        )

    return NativeExtendedDocumentExecutionResult(
        results=tuple(pending_results),
        planned_rule_ids=selected,
        decisions=tuple(decisions),
        customer_display_facts=tuple(display),
        llm_call_count=sum(
            item.llm_call_count
            for item in (
                antimicrobial_family_outcome,
                *postoperative_outcomes,
                *discharge_outcomes,
                diagnosis_scope_extraction,
                diagnosis_equivalence_extraction,
                diagnosis_change_extraction,
                transfusion_performance_extraction,
                transfusion_course_extraction,
                *invasive_extractions,
            )
            if item is not None
        ),
        prompt_tokens=sum(
            item.prompt_tokens
            for item in (
                antimicrobial_family_outcome,
                *postoperative_outcomes,
                *discharge_outcomes,
                diagnosis_scope_extraction,
                diagnosis_equivalence_extraction,
                diagnosis_change_extraction,
                transfusion_performance_extraction,
                transfusion_course_extraction,
                *invasive_extractions,
            )
            if item is not None
        ),
        completion_tokens=sum(
            item.completion_tokens
            for item in (
                antimicrobial_family_outcome,
                *postoperative_outcomes,
                *discharge_outcomes,
                diagnosis_scope_extraction,
                diagnosis_equivalence_extraction,
                diagnosis_change_extraction,
                transfusion_performance_extraction,
                transfusion_course_extraction,
                *invasive_extractions,
            )
            if item is not None
        ),
        total_tokens=sum(
            item.total_tokens
            for item in (
                antimicrobial_family_outcome,
                *postoperative_outcomes,
                *discharge_outcomes,
                diagnosis_scope_extraction,
                diagnosis_equivalence_extraction,
                diagnosis_change_extraction,
                transfusion_performance_extraction,
                transfusion_course_extraction,
                *invasive_extractions,
            )
            if item is not None
        ),
        api_time=sum(
            item.api_time
            for item in (
                antimicrobial_family_outcome,
                *postoperative_outcomes,
                *discharge_outcomes,
                diagnosis_scope_extraction,
                diagnosis_equivalence_extraction,
                diagnosis_change_extraction,
                transfusion_performance_extraction,
                transfusion_course_extraction,
                *invasive_extractions,
            )
            if item is not None
        ),
    )
