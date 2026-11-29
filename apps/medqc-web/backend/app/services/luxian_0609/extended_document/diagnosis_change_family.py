"""LX0609 扩展文书：诊断变更规则族执行器（LX0609-12-02-01）。

从 `native_extended_document_execution.py` 拆出的独立规则族模块（批次 4 · Family #5）：
- 负责 `LX0609-12-02-01`（诊断修正/补充变更说明理由与依据）完整执行：
  1. `diagnosis` 结构化同槽位时序变更识别与变更后病程候选筛选；
  2. `diagnosis` 为空时的双通道声明检查：病程正文显式变更事件与 `admission_record_diagnosis`
     结构化变更声明；
  3. 受控语义抽取与用量汇总、逐行文书精确证据坐标绑定。
- 独立入口前置校验 `evidence_snapshot` 与 `evidence_materials` 同会话一致，
  禁止未传缓存或传普通字典/跨快照缓存绕过会话隔离。
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from typing import Any, Mapping, Sequence

from ...llm_token_budget import budget_rule_scope
from ..continuity_evidence_selection import bind_consumed_continuity_document_rows
from ..decision_model import RuleDecision
from ..evidence_material import (
    EvidenceMaterialReadCache,
    Luxian0609EvidenceMaterialStore,
)
from ..evidence_snapshot import Luxian0609EvidenceSnapshot
from ..source_evidence_reader import authoritative_document_time_value
from .diagnosis_change_extraction import (
    DiagnosisChangeDocumentInput,
    extract_diagnosis_change_documentation,
)
from .family_runtime import (
    ExtendedDocumentFamilyOutcome,
    build_extended_decision,
    row_text,
    source_rows,
)
from .shared import _clean, _parse_datetime, _row_time

DIAGNOSIS_CHANGE_RULE_IDS: tuple[str, ...] = ("LX0609-12-02-01",)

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
_ADMISSION_DIAGNOSIS_LIST_SEPARATOR = re.compile(
    r"[；;\n]|(?<![\d.])\d{1,2}[.、．](?!\d)"
)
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


def has_explicit_diagnosis_change_event(text: str) -> bool:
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


def normalized_admission_diagnosis_name(raw_name: Any) -> str:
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


def diagnosis_change_declarations(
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
        name = normalized_admission_diagnosis_name(row.get("diagnosis_name"))
        # 一栏常以“1.甲；2.乙”列出多个变更诊断，逐个作为独立变更与病程关联。
        for part in _ADMISSION_DIAGNOSIS_LIST_SEPARATOR.split(name):
            part = part.strip(" \t\r\n;；,，。.")
            if part and part not in declarations:
                declarations.append(part)
    return tuple(declarations)


def diagnosis_change_candidates(
    rows_by_source: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    *,
    diagnosis_name: str,
    not_before: datetime | None = None,
) -> tuple[tuple[datetime | None, str, str, Mapping[str, Any]], ...]:
    """提及变更后诊断名的病程候选（按记录时间排序，未计时排后）。

    是否记录了理由与依据由受控语义抽取判断，这里只做名称与时序上的候选收集。
    """

    candidates = [
        (_row_time(row), row_text(row), source_key, row)
        for source_key, candidate_source_rows in rows_by_source
        for row in candidate_source_rows
        if diagnosis_name and diagnosis_name in row_text(row)
    ]
    if not_before is not None:
        candidates = [
            item for item in candidates if item[0] is None or item[0] >= not_before
        ]
    return tuple(
        sorted(candidates, key=lambda item: (item[0] is None, item[0] or datetime.min))
    )


async def assess_diagnosis_change_documentation(
    pairs: Sequence[tuple[str, Mapping[str, Any], str, str]],
    change_names: Sequence[str],
    llm_client: Any,
    *,
    incomplete_names: frozenset[str] = frozenset(),
) -> tuple[str, str, dict[str, Any] | None, Any]:
    """对 (来源, 病程行, 正文, 变更诊断名) 候选做一次受控抽取并按诊断汇总。

    同一变更诊断的理由与依据可分记于不同病程；任一诊断确定未记录→不合规，
    仅因语义未知而无法确认→不确定。
    """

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
        extraction = replace(
            extraction,
            state="technical_error",
            reason_code=error.code,
            llm_call_count=max(
                0,
                extraction.llm_call_count
                - int(not getattr(error, "request_started", False)),
            ),
        )
        return "technical_error", error.code, None, extraction
    if extraction.state != "ready":
        return extraction.state, extraction.reason_code, None, extraction
    reason = {name: False for name in change_names}
    basis = {name: False for name in change_names}
    unknown = {name: False for name in change_names}
    for (_source_key, _row, _text, name), assertion in zip(pairs, extraction.assertions):
        reason[name] = reason[name] or assertion.reason_state == "present"
        basis[name] = basis[name] or assertion.basis_state == "present"
        unknown[name] = unknown[name] or "unknown" in (
            assertion.reason_state,
            assertion.basis_state,
        )
    unsatisfied = [name for name in change_names if not (reason[name] and basis[name])]
    if not unsatisfied:
        final_state, reason_code = "compliant", "requirement_satisfied"
    elif any(not unknown[name] and name not in incomplete_names for name in unsatisfied):
        final_state, reason_code = "non_compliant", "requirement_violated"
    elif any(name in incomplete_names for name in unsatisfied):
        return "data_gap", "candidate_scope_incomplete", None, extraction
    else:
        return "uncertain", "semantic_low_confidence", None, extraction
    return (
        final_state,
        reason_code,
        {
            "verification_kind": "diagnosis_change_documentation_check",
            "diagnosis_change_count": len(change_names),
            "reason_recorded": all(reason.values()),
            "basis_recorded": all(basis.values()),
        },
        extraction,
    )


async def execute_diagnosis_change_family(
    *,
    rule_ids: Sequence[str],
    evidence_snapshot: Luxian0609EvidenceSnapshot,
    evidence_materials: Luxian0609EvidenceMaterialStore,
    llm_client: Any = None,
    source_cache: EvidenceMaterialReadCache | None = None,
) -> ExtendedDocumentFamilyOutcome:
    """执行已选中的诊断变更规则（LX0609-12-02-01）。"""

    selected = tuple(
        dict.fromkeys(
            rule_id for rule_id in rule_ids if rule_id in DIAGNOSIS_CHANGE_RULE_IDS
        )
    )
    if not selected:
        return ExtendedDocumentFamilyOutcome(decisions=())
    if (
        not isinstance(evidence_snapshot, Luxian0609EvidenceSnapshot)
        or not isinstance(evidence_materials, Luxian0609EvidenceMaterialStore)
        or evidence_materials.snapshot_hash != evidence_snapshot.snapshot_hash
    ):
        raise ValueError("diagnosis change family requires one evidence session")

    if source_cache is None:
        cache = EvidenceMaterialReadCache(evidence_materials)
    elif not isinstance(source_cache, EvidenceMaterialReadCache):
        raise TypeError("source_cache must be EvidenceMaterialReadCache")
    elif (
        source_cache.materials is not evidence_materials
        or source_cache.snapshot_hash != evidence_snapshot.snapshot_hash
    ):
        raise ValueError("diagnosis change family requires one evidence session")
    else:
        cache = source_cache

    diagnosis_rows, diagnosis_error = source_rows(
        evidence_materials, "diagnosis", cache=cache
    )
    daily_rows, daily_error = source_rows(
        evidence_materials, "daily_course_record", cache=cache
    )
    daily_scope_complete = evidence_materials.permits_absence("daily_course_record")
    senior_rows, senior_error = source_rows(
        evidence_materials, "senior_course_record", cache=cache
    )

    decisions: list[RuleDecision] = []
    display: list[tuple[str, Mapping[str, Any]]] = []
    diagnosis_change_extraction = None

    for rule_id in selected:
        if not diagnosis_rows:
            # 074 的结构化变更声明只作为触发信号：该来源缺少诊断序号与诊断时间，
            # 绝不能挂成 diagnosis_rows。
            (
                admission_diagnosis_rows,
                admission_diagnosis_error,
            ) = source_rows(
                evidence_materials, "admission_record_diagnosis", cache=cache
            )
            course_event_rows = tuple(
                (row_text(row), source_key, row)
                for source_key, candidate_rows in (
                    ("daily_course_record", daily_rows),
                    ("senior_course_record", senior_rows),
                )
                for row in candidate_rows
                if has_explicit_diagnosis_change_event(row_text(row))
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
                declared_diagnosis_names = diagnosis_change_declarations(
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
                        and normalized_admission_diagnosis_name(
                            row.get("diagnosis_name")
                        )
                        and _clean(row.get("document_id") or row.get("id"))
                    )
                    course_sources = (
                        ("daily_course_record", daily_rows),
                        ("senior_course_record", senior_rows),
                    )
                    declared_candidates = {
                        name: diagnosis_change_candidates(
                            course_sources,
                            diagnosis_name=name,
                        )
                        for name in declared_diagnosis_names
                    }
                    structured_pairs = tuple(
                        (source_key, row, text, name)
                        for name, candidates in declared_candidates.items()
                        for _time, text, source_key, row in candidates[
                            :_DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE
                        ]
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
                        ) = await assess_diagnosis_change_documentation(
                            structured_pairs,
                            declared_diagnosis_names,
                            llm_client,
                            incomplete_names=frozenset(
                                name
                                for name, candidates in declared_candidates.items()
                                if len(candidates) > _DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE
                                or not daily_scope_complete
                            ),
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
                        build_extended_decision(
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
                    display.append(
                        (
                            rule_id,
                            {
                                "failure_kind": "diagnosis_change_documentation_time_missing",
                                "diagnosis_change_count": len(course_event_rows),
                                "untimed_document_count": sum(
                                    value is None for value in event_times
                                ),
                                "issue": "candidate_document_time_missing",
                            },
                        )
                    )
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
                            freeze_scope=(
                                evidence_snapshot.visit_ref
                                if evidence_snapshot is not None
                                else None
                            ),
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
                            display.append(
                                (
                                    rule_id,
                                    {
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
                                    },
                                )
                            )
            course_binding = bind_consumed_continuity_document_rows(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                consumed_rows=tuple(
                    (source_key, row)
                    for _text, source_key, row in course_event_rows
                ),
            )
            decisions.append(
                build_extended_decision(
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
                        names_by_time.setdefault(diagnosis_time, set()).add(
                            diagnosis_name
                        )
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
                        for (_, previous_name, _), (
                            current_time,
                            current_name,
                            current_row,
                        ) in zip(ordered_diagnoses, ordered_diagnoses[1:])
                        if current_name != previous_name
                    )

            if invalid_reason is not None:
                final_state, reason_code = "data_gap", invalid_reason
                if invalid_reason == "association_failed":
                    display.append(
                        (
                            rule_id,
                            {
                                "failure_kind": "diagnosis_change_association_failed",
                                "diagnosis_record_count": len(diagnosis_rows),
                                "diagnosis_change_count": len(change_events),
                                "association_issue": association_issue,
                            },
                        )
                    )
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
                change_names = tuple(
                    dict.fromkeys(name for _time, name, _row in change_events)
                )
                selected_candidates: list[
                    tuple[datetime | None, str, str, Mapping[str, Any]]
                ] = []
                table_pairs: list[tuple[str, Mapping[str, Any], str, str]] = []
                untimed_only = False
                incomplete_names: set[str] = set()
                unmentioned = False
                for change_time, diagnosis_name, _change_row in change_events:
                    mentions = diagnosis_change_candidates(
                        course_sources,
                        diagnosis_name=diagnosis_name,
                    )
                    candidates = tuple(
                        item
                        for item in mentions
                        if item[0] is None or item[0] >= change_time
                    )
                    # 名称、理由与依据必须属于变更之后的同一条病程，不借用其他诊断的时间。
                    timed = tuple(item for item in candidates if item[0] is not None)
                    if (
                        len(timed) > _DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE
                        or len(timed) < len(candidates)
                    ):
                        incomplete_names.add(diagnosis_name)
                    timed = timed[:_DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE]
                    if timed:
                        table_pairs.extend(
                            (source_key, row, text, diagnosis_name)
                            for _time, text, source_key, row in timed
                        )
                        selected_candidates.extend(
                            item
                            for item in timed
                            if not any(
                                item[3] is seen[3] for seen in selected_candidates
                            )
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
                    display.append(
                        (
                            rule_id,
                            {
                                "verification_kind": "diagnosis_change_documentation_check",
                                "diagnosis_change_count": len(change_events),
                                "reason_recorded": False,
                                "basis_recorded": False,
                            },
                        )
                    )
                elif untimed_only:
                    final_state, reason_code = (
                        "data_gap",
                        "authoritative_time_missing",
                    )
                    display.append(
                        (
                            rule_id,
                            {
                                "failure_kind": "diagnosis_change_documentation_time_missing",
                                "diagnosis_change_count": len(change_events),
                                "untimed_document_count": sum(
                                    item[0] is None for item in candidate_rows
                                ),
                                "issue": "candidate_document_time_missing",
                            },
                        )
                    )
                else:
                    (
                        final_state,
                        reason_code,
                        table_facts,
                        diagnosis_change_extraction,
                    ) = await assess_diagnosis_change_documentation(
                        table_pairs,
                        change_names,
                        llm_client,
                        incomplete_names=frozenset(
                            incomplete_names if daily_scope_complete else change_names
                        ),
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
            build_extended_decision(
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

    return ExtendedDocumentFamilyOutcome(
        decisions=tuple(decisions),
        display_facts=tuple(display),
        llm_call_count=(
            diagnosis_change_extraction.llm_call_count
            if diagnosis_change_extraction is not None
            else 0
        ),
        prompt_tokens=(
            diagnosis_change_extraction.prompt_tokens
            if diagnosis_change_extraction is not None
            else 0
        ),
        completion_tokens=(
            diagnosis_change_extraction.completion_tokens
            if diagnosis_change_extraction is not None
            else 0
        ),
        total_tokens=(
            diagnosis_change_extraction.total_tokens
            if diagnosis_change_extraction is not None
            else 0
        ),
        api_time=(
            diagnosis_change_extraction.api_time
            if diagnosis_change_extraction is not None
            else 0.0
        ),
    )
