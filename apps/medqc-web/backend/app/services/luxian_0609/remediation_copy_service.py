"""LX0609 质控结果修改建议与一键复制确定性载荷装配服务。

硬边界：
- 纯只读、确定性、零 LLM 调用、零数据库写入；
- 绝不改写质控判定、原因码、证据绑定、任务状态、历史结果或默认启用规则范围；
- 状态优先于规则白名单：data_gap / compliant / not_applicable / not_executed / technical_error / evaluation_unknown 一律 can_copy=False；
- 严格遵循 52 条默认启用规则的 A/B/C/D 分组与单规则安全边界。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any

from .remediation_copy_materials import (
    clean_text,
    extract_admission_facts,
    extract_antimicrobial_facts,
    extract_authoritative_death_times,
    extract_chemotherapy_facts,
    extract_consultation_opinions,
    extract_course_records,
    extract_critical_value_facts,
    extract_culture_reports,
    extract_discharge_prescription_items,
    extract_imaging_reports,
    extract_invasive_procedure_facts,
    extract_pathology_reports,
    extract_pathology_sampling_facts,
    extract_surgery_records,
    extract_transfer_facts,
    first_text,
    normalize_timestamp,
    row_source_ref,
    table_rows,
)
from .remediation_copy_registry import (
    CLIPBOARD_NOTICE,
    RemediationCopyRuleSpec,
    get_remediation_copy_rule_spec,
)

SCHEMA_VERSION = "lx0609-remediation-copy-v1"

_STATUS_ALIASES = {
    "confirmed_defect": "non_compliant",
    "ai_suggested_non_compliant": "non_compliant",
    "data_quality_gap": "data_gap",
    "failed": "technical_error",
    "technical_error_internal": "technical_error",
    "rejected_by_system": "technical_error",
}

_NON_COPY_TERMINAL_STATUSES = frozenset(
    {
        "compliant",
        "not_applicable",
        "not_executed",
        "technical_error",
        "evaluation_unknown",
        "uncertain",
    }
)

_GENERIC_DATA_GAP_REASON_CODES = frozenset(
    {
        "",
        "source_readiness_unproven",
        "source_unavailable",
        "source_empty",
        "source_truncated",
        "required_field_missing",
        "association_failed",
        "linkage_unresolved",
        "authoritative_time_missing",
        "authoritative_report_time_missing",
        "authoritative_time_conflict",
        "target_report_missing",
        "applicability_source_gap",
        "semantic_extraction_unresolved",
        "candidate_scope_incomplete",
        "positive_assertion_not_explicit",
        "evaluation_window_not_mature",
        "data_gap",
    }
)

_DURATION_TOKEN = (
    r"(?:(?:\d+(?:\.\d+)?\s*[+＋余多]*|半|数)\s*(?:个?月|余?天|余?日|余?周|余?年|余?小时|分钟|min|h))"
)
_SYMPTOM_DURATION_RE = re.compile(
    rf"([^，。；;\n]{{1,20}}?{_DURATION_TOKEN})",
    re.IGNORECASE,
)
_HPI_TIME_RE = re.compile(rf"({_DURATION_TOKEN})", re.IGNORECASE)
_CC_SPLIT_RE = re.compile(r"[、，,。；;及和与伴并\s]+")
_CC_LEADING_MODIFIER_RE = re.compile(
    r"^(?:反复|阵发性|间断性?|持续性?|发作性?|突发|渐进性?|活动后|劳累后|餐后|夜间|自觉|因|出现)+"
)
_HPI_CLAUSE_SPLIT_RE = re.compile(r"[。；;\n，,]+")
_HPI_PROGRESSION_START_RE = re.compile(
    r"^(?:此次|本次|近|近期)?(?:加重|再发|复发|加剧|明显加重|缓解|好转|伴|伴有|伴随|并|继而|后出现)"
)
_HPI_PAST_PREFIX_RE = re.compile(r"^(?:既往|平素|素有|有.{0,6}病史|确诊|诊断为)")
_SUPERIOR_TITLE_RE = re.compile(r"(?:主任医师|副主任医师|主治医师|上级医师|教授|科主任|医疗组长)")
_DISCHARGE_APPROVAL_RE = re.compile(r"(?:同意出院|准予出院|可予出院|今日出院|办理出院|拟明日出院)")


def _extract_cc_symptom_tokens(cc: str) -> list[str]:
    cleaned_cc = re.sub(r"[\s。；;，,！!？?.]+$", "", cc).strip()
    if not cleaned_cc:
        return []
    tokens: list[str] = []
    for raw_part in _CC_SPLIT_RE.split(cleaned_cc):
        part = raw_part.strip()
        if not part:
            continue
        stripped = _CC_LEADING_MODIFIER_RE.sub("", part).strip()
        for candidate in (stripped, part):
            if len(candidate) >= 2 and candidate not in tokens:
                tokens.append(candidate)
    if len(cleaned_cc) >= 2 and cleaned_cc not in tokens:
        tokens.append(cleaned_cc)
    if not tokens:
        tokens.append(cleaned_cc)
    return tokens


def _extract_bound_hpi_duration(cc: str, hpi: str) -> tuple[str, bool]:
    """仅提取能明确绑定到原主诉症状的单一病程时长，避免串用既往史/其他病症时长。

    返回值: (bound_duration, has_any_hpi_duration)
    """
    if not hpi:
        return "", False
    cc_tokens = _extract_cc_symptom_tokens(cc)
    if not cc_tokens:
        return "", bool(_HPI_TIME_RE.search(hpi))

    clauses = [clause.strip() for clause in _HPI_CLAUSE_SPLIT_RE.split(hpi) if clause.strip()]
    bound_durations: list[str] = []
    bound_indices: list[int] = []
    unbound_clauses: list[tuple[int, str]] = []
    has_any_duration = False

    for idx, clause in enumerate(clauses):
        matches = [m.group(1).strip() for m in _HPI_TIME_RE.finditer(clause)]
        if not matches:
            continue
        has_any_duration = True
        if any(token in clause for token in cc_tokens):
            if len(matches) != 1:
                return "", True
            bound_durations.append(matches[0])
            bound_indices.append(idx)
        else:
            unbound_clauses.append((idx, clause))

    if not bound_durations or len(set(bound_durations)) != 1:
        return "", has_any_duration
    first_bound = bound_indices[0]
    if any(
        u_idx > first_bound and _HPI_PROGRESSION_START_RE.search(u_clause)
        for u_idx, u_clause in unbound_clauses
    ):
        return "", has_any_duration
    return bound_durations[0], has_any_duration


def _extract_unambiguous_hpi_symptom_duration(hpi: str) -> str:
    """原主诉为空时，仅在现病史存在唯一非既往史症状+时长分句时提取。"""
    if not hpi:
        return ""
    clauses = [clause.strip() for clause in _HPI_CLAUSE_SPLIT_RE.split(hpi) if clause.strip()]
    matches: list[tuple[int, str]] = []
    for idx, clause in enumerate(clauses):
        if _HPI_PAST_PREFIX_RE.search(clause):
            continue
        found = list(_SYMPTOM_DURATION_RE.finditer(clause))
        if len(found) > 1:
            return ""
        if len(found) == 1:
            matches.append((idx, found[0].group(1).strip("，,。；;")))
    if len(matches) != 1:
        return ""
    return matches[0][1]


def _normalize_status(item: Mapping[str, Any]) -> str:
    raw = clean_text(
        item.get("status")
        or item.get("result_status")
        or item.get("display_status")
    ).lower()
    return _STATUS_ALIASES.get(raw, raw)


def _base_payload(
    *,
    enabled: bool,
    available: bool,
    reason: str = "",
    rule_id: str = "",
    rule_group: str = "",
    status: str = "",
    reason_code: str = "",
    mode: str = "none",
    can_copy: bool = False,
    copy_button_label: str = "",
    copy_blocked_reason: str = "",
    target_location: str = "",
    guidance: str = "",
    guidance_action_label: str = "",
    evidence_links: list[dict[str, Any]] | None = None,
    verified_facts: list[dict[str, Any]] | None = None,
    candidates: list[dict[str, Any]] | None = None,
    selection_mode: str = "none",
    comparison_rows: list[dict[str, Any]] | None = None,
    confirm_fields: list[dict[str, Any]] | None = None,
    copy_template: dict[str, Any] | None = None,
    data_gap_guidance: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    snippet_only_notice: str = "",
    clipboard_notice: str = "",
    material_source: str = "none",
    job_id: str = "",
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "enabled": enabled,
        "available": available,
        "reason": reason,
        "rule_id": rule_id,
        "rule_group": rule_group,
        "status": status,
        "reason_code": reason_code,
        "mode": mode,
        "can_copy": bool(can_copy),
        "copy_button_label": copy_button_label if can_copy else "",
        "copy_blocked_reason": copy_blocked_reason,
        "target_location": target_location,
        "guidance": guidance,
        "guidance_action_label": guidance_action_label,
        "evidence_links": evidence_links or [],
        "verified_facts": verified_facts or [],
        "candidates": candidates or [],
        "selection_mode": selection_mode,
        "comparison_rows": comparison_rows or [],
        "confirm_fields": confirm_fields or [],
        "copy_template": copy_template if can_copy else None,
        "data_gap_guidance": data_gap_guidance,
        "warnings": list(dict.fromkeys(w for w in (warnings or []) if clean_text(w))),
        "snippet_only_notice": snippet_only_notice,
        "clipboard_notice": clipboard_notice,
        "material_source": material_source,
        "job_id": job_id,
    }


def build_disabled_remediation_copy_payload(rule_id: str = "") -> dict[str, Any]:
    """当全局开关关闭时，立即短路返回禁用载荷，不读取临床材料。"""
    return _base_payload(
        enabled=False,
        available=False,
        reason="feature_disabled",
        rule_id=clean_text(rule_id).upper(),
        material_source="none",
    )


def _extract_evidence_links(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_evidence = item.get("customer_evidence")
    if not isinstance(raw_evidence, Sequence) or isinstance(raw_evidence, (str, bytes)):
        raw_evidence = item.get("evidence")
    if not isinstance(raw_evidence, Sequence) or isinstance(raw_evidence, (str, bytes)):
        return []
    links: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in raw_evidence:
        if not isinstance(entry, Mapping):
            continue
        source_ref = clean_text(entry.get("source_ref") or entry.get("source_document_id"))
        source_type = clean_text(entry.get("source_type"))
        source_label = clean_text(entry.get("source_label") or entry.get("document_title") or source_type)
        record_time = normalize_timestamp(entry.get("record_time"))
        field_path = clean_text(entry.get("field_path"))
        excerpt = clean_text(entry.get("evidence_excerpt") or entry.get("excerpt"))[:260]
        if not (source_ref or source_label or excerpt):
            continue
        key = (source_ref, source_label, excerpt[:60])
        if key in seen:
            continue
        seen.add(key)
        links.append(
            {
                "source_ref": source_ref,
                "source_type": source_type,
                "source_label": source_label or "关联文书",
                "record_time": record_time,
                "field_path": field_path,
                "excerpt": excerpt,
            }
        )
    return links


def _fact_item(
    *,
    key: str,
    label: str,
    value: str,
    source_ref: str = "",
    source_label: str = "",
    record_time: str = "",
    doubtful: bool = False,
    doubt_reason: str = "",
) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "value": clean_text(value),
        "source_ref": source_ref,
        "source_label": source_label,
        "record_time": record_time,
        "doubtful": bool(doubtful),
        "doubt_reason": clean_text(doubt_reason),
    }


def _candidate_item(
    *,
    cand_id: str,
    label: str,
    summary: str,
    copy_fragment: str,
    selected_by_default: bool = False,
    source_ref: str = "",
    source_label: str = "",
    record_time: str = "",
    fields: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": cand_id,
        "label": label,
        "summary": summary,
        "copy_fragment": copy_fragment,
        "selected_by_default": bool(selected_by_default),
        "source_ref": source_ref,
        "source_label": source_label,
        "record_time": record_time,
        "fields": fields or [],
        "warnings": list(dict.fromkeys(w for w in (warnings or []) if clean_text(w))),
    }


def _comparison_row(
    *,
    field_label: str,
    left_label: str,
    left_value: str,
    right_label: str,
    right_value: str,
    third_label: str = "",
    third_value: str = "",
    conflict: bool = False,
) -> dict[str, Any]:
    return {
        "field_label": field_label,
        "left_label": left_label,
        "left_value": clean_text(left_value) or "未记载",
        "right_label": right_label,
        "right_value": clean_text(right_value) or "未记载",
        "third_label": third_label,
        "third_value": clean_text(third_value),
        "conflict": bool(conflict),
    }


def _confirm_field(
    *,
    key: str,
    label: str,
    kind: str = "text",
    required: bool = True,
    placeholder: str = "",
    default_value: str = "",
    options: list[dict[str, str]] | None = None,
    reason_required_when: str = "",
    reason_placeholder: str = "",
    source_text: str = "",
    source_ref: str = "",
) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "kind": kind,
        "required": bool(required),
        "placeholder": placeholder,
        "default_value": default_value,
        "options": options or [],
        "reason_required_when": reason_required_when,
        "reason_placeholder": reason_placeholder,
        "source_text": clean_text(source_text),
        "source_ref": source_ref,
    }


def _build_data_gap_payload(
    *,
    spec: RemediationCopyRuleSpec,
    item: Mapping[str, Any],
    evidence_links: list[dict[str, Any]],
    material_source: str,
    job_id: str,
) -> dict[str, Any]:
    reason_code = clean_text(item.get("reason_code")).lower()
    facts = item.get("customer_display_facts") if isinstance(item.get("customer_display_facts"), Mapping) else {}
    gap_details = item.get("data_gap_details") if isinstance(item.get("data_gap_details"), Mapping) else {}
    findings = clean_text(item.get("findings") or item.get("conclusion"))

    proved_facts: list[str] = []
    missing_items: list[str] = []
    verify_locations: list[str] = []

    if evidence_links:
        labels = list(dict.fromkeys(link["source_label"] for link in evidence_links if link.get("source_label")))
        if labels:
            proved_facts.append(f"本次已读取并定位到相关文书：{'、'.join(labels[:6])}")
    if findings:
        proved_facts.append(findings)

    # 从 facts 提取可证明的已有字段与窗口
    if facts:
        for key, label in (
            ("discharge_date", "出院日期"),
            ("death_time", "死亡时间"),
            ("admission_time", "入院时间"),
            ("checked_dates", "核查日期窗口"),
            ("record_count", "已读取记录份数"),
            ("missing_time_count", "缺权威时间文书份数"),
            ("missing_body_count", "缺有效正文文书份数"),
        ):
            val = facts.get(key)
            if val not in (None, "", []):
                val_text = "、".join(str(v) for v in val) if isinstance(val, list) else str(val)
                proved_facts.append(f"{label}：{val_text}")

    # 缺失项提取
    for key in ("missing_sources", "missing_fields", "missing_items"):
        raw_missing = gap_details.get(key) or facts.get(key)
        if isinstance(raw_missing, Sequence) and not isinstance(raw_missing, (str, bytes)):
            for entry in raw_missing:
                text = clean_text(entry)
                if text:
                    missing_items.append(text)
    if not missing_items:
        missing_items.append(f"{spec.target_location}所需的关键文书、权威时间或事件关联字段尚未完整确认")

    verify_locations.append(f"核对原电子病历系统中的「{spec.target_location}」及对应同步文书/结构化字段")
    if evidence_links:
        verify_locations.append("点击「查看依据」逐份核对已定位文书的正文与记录时间")

    has_specific_detail = bool(
        gap_details
        or (facts and any(k not in {"failure_kind", "verification_kind"} for k in facts))
    )
    if reason_code in _GENERIC_DATA_GAP_REASON_CODES and not has_specific_detail:
        coverage_notice = (
            "当前已保存结果仅记录通用资料缺口原因码，尚无法证明相关文书或同步覆盖是否完整；"
            "请先核实数据源同步与文书归档情况，不可据此断定病历缺失或要求补写。"
        )
    else:
        coverage_notice = (
            "当前状态为资料待核实，现有资料尚不足以形成确定缺陷结论；"
            "系统不提供补写草稿或复制模板，请先核实上述缺失资料后再评估。"
        )

    guidance = (
        f"当前质控状态为资料待核实，仅提示核查方向，不提供复制补写。{coverage_notice}"
    )

    return _base_payload(
        enabled=True,
        available=True,
        rule_id=spec.rule_id,
        rule_group=spec.group,
        status="data_gap",
        reason_code=reason_code,
        mode="data_gap_verify",
        can_copy=False,
        copy_button_label="",
        copy_blocked_reason="status_data_gap",
        target_location=spec.target_location,
        guidance=guidance,
        guidance_action_label=spec.guidance_action_label or "查看依据",
        evidence_links=evidence_links,
        data_gap_guidance={
            "proved_facts": list(dict.fromkeys(proved_facts)),
            "missing_items": list(dict.fromkeys(missing_items)),
            "verify_locations": list(dict.fromkeys(verify_locations)),
            "coverage_unproven_notice": coverage_notice,
        },
        warnings=[coverage_notice],
        clipboard_notice="",
        material_source=material_source,
        job_id=job_id,
    )


def _build_non_actionable_status_payload(
    *,
    spec: RemediationCopyRuleSpec,
    status: str,
    reason_code: str,
    evidence_links: list[dict[str, Any]],
    material_source: str,
    job_id: str,
) -> dict[str, Any]:
    guidance_map = {
        "compliant": "本项质控已符合要求，无需修改或复制补写。",
        "not_applicable": "本次就诊不适用该质控点，无需修改或复制补写。",
        "not_executed": "本质控点未执行，不提供修改建议或复制补写。",
        "technical_error": "本次质控执行遇到技术异常，未形成临床结论，不代表病历存在缺陷；请待技术排查恢复后重新执行，不提供复制补写。",
        "evaluation_unknown": "现有受控证据存在冲突或不确定性，暂未形成确定结论，请人工核对原始文书，不提供复制补写。",
        "uncertain": "现有受控证据存在冲突或不确定性，暂未形成确定结论，请人工核对原始文书，不提供复制补写。",
    }
    warnings = []
    if status == "technical_error":
        warnings.append("技术异常不代表病历存在缺陷，不应据此补写临床记录。")
    elif status in {"evaluation_unknown", "uncertain"}:
        warnings.append("当前结论尚不确定，不得将其当作确定问题并按建议倒推补写。")
    return _base_payload(
        enabled=True,
        available=True,
        rule_id=spec.rule_id,
        rule_group=spec.group,
        status=status,
        reason_code=reason_code,
        mode="none",
        can_copy=False,
        copy_button_label="",
        copy_blocked_reason=f"status_{status}",
        target_location=spec.target_location,
        guidance=guidance_map.get(status, "当前状态不提供整改复制。"),
        guidance_action_label=spec.guidance_action_label if evidence_links else "",
        evidence_links=evidence_links,
        warnings=warnings,
        material_source=material_source,
        job_id=job_id,
    )


def _snapshot_missing_reason(material_source: str) -> str:
    if material_source != "frozen_job_snapshot":
        return "historical_material_snapshot_missing"
    return "insufficient_verified_evidence"


def _build_critical_value_timeline(
    frozen_material: Mapping[str, Any] | None,
    facts: Mapping[str, Any],
    evidence_links: list[dict[str, Any]],
) -> dict[str, Any]:
    """06-04-01 与 06-04-02 共享的危急值报告与处置时间线核心抽取。"""
    cv_data = extract_critical_value_facts(frozen_material)
    events: list[dict[str, Any]] = []

    raw_fact_events = facts.get("event_results")
    if not (isinstance(raw_fact_events, Sequence) and not isinstance(raw_fact_events, (str, bytes)) and raw_fact_events):
        raw_fact_events = facts.get("events")
    if isinstance(raw_fact_events, Sequence) and not isinstance(raw_fact_events, (str, bytes)):
        for entry in raw_fact_events:
            if not isinstance(entry, Mapping):
                continue
            names = entry.get("critical_item_names") or []
            flags = entry.get("critical_flags") or []
            name_parts = [
                f"{n}（{f}）" if f else str(n)
                for n, f in zip(names, flags if len(flags) == len(names) else [""] * len(names))
            ]
            events.append(
                {
                    "item": "、".join(name_parts) or "危急值项目",
                    "value": clean_text(entry.get("value") or entry.get("result_value")),
                    "report_time": normalize_timestamp(entry.get("report_time")),
                    "disposition_time": normalize_timestamp(entry.get("disposition_time")),
                    "disposition_text": clean_text(entry.get("disposition")),
                    "recheck_result": clean_text(entry.get("recheck_result")),
                    "interval_hours": entry.get("interval_hours"),
                    "outcome": clean_text(entry.get("outcome")),
                    "source_ref": "",
                    "source_label": "危急值质控事实",
                }
            )

    if cv_data["reports"]:
        # 用冻结快照中的具体数值与报告补齐或构建时间线
        dispositions = cv_data["dispositions"]
        if not events:
            for idx, rpt in enumerate(cv_data["reports"], start=1):
                item_name = first_text(rpt, "item_name", "test_name", "critical_item_name") or f"危急值项{idx}"
                flag = first_text(rpt, "critical_flag", "abnormal_flag")
                val = first_text(rpt, "result_value", "value", "result")
                unit = first_text(rpt, "unit", "result_unit")
                val_str = f"{val}{unit}".strip()
                report_time = normalize_timestamp(first_text(rpt, "report_datetime", "report_time"))
                matched_disp = dispositions[idx - 1] if idx - 1 < len(dispositions) else (dispositions[0] if len(dispositions) == 1 else {})
                events.append(
                    {
                        "item": f"{item_name}（{flag}）" if flag else item_name,
                        "value": val_str,
                        "report_time": report_time,
                        "disposition_time": normalize_timestamp(
                            first_text(matched_disp, "execution_time", "disposition_time", "record_time")
                        )
                        if isinstance(matched_disp, Mapping)
                        else "",
                        "disposition_text": first_text(
                            matched_disp, "disposition_content", "action", "order_name", "record_content"
                        )
                        if isinstance(matched_disp, Mapping)
                        else "",
                        "recheck_result": first_text(matched_disp, "recheck_result", "follow_up_result")
                        if isinstance(matched_disp, Mapping)
                        else "",
                        "interval_hours": None,
                        "outcome": "",
                        "source_ref": row_source_ref(rpt),
                        "source_label": "危急值报告",
                    }
                )
        else:
            for idx, ev in enumerate(events):
                if idx < len(cv_data["reports"]):
                    rpt = cv_data["reports"][idx]
                    val = first_text(rpt, "result_value", "value", "result")
                    unit = first_text(rpt, "unit", "result_unit")
                    if val and not ev["value"]:
                        ev["value"] = f"{val}{unit}".strip()
                    if not ev["source_ref"]:
                        ev["source_ref"] = row_source_ref(rpt)
                if idx < len(dispositions):
                    disp = dispositions[idx]
                    if not ev["disposition_text"]:
                        ev["disposition_text"] = first_text(
                            disp, "disposition_content", "action", "order_name", "record_content"
                        )
                    if not ev["disposition_time"]:
                        ev["disposition_time"] = normalize_timestamp(
                            first_text(disp, "execution_time", "disposition_time", "record_time")
                        )
                    if not ev["recheck_result"]:
                        ev["recheck_result"] = first_text(disp, "recheck_result", "follow_up_result")

    verified_facts: list[dict[str, Any]] = []
    timeline_lines: list[str] = []
    has_overdue = False
    has_verified_disposition = False
    for idx, ev in enumerate(events, start=1):
        val_part = f"数值 {ev['value']}" if ev["value"] else ""
        time_part = f"报告时间 {ev['report_time']}" if ev["report_time"] else ""
        head = "，".join(p for p in (ev["item"], val_part, time_part) if p)
        verified_facts.append(
            _fact_item(
                key=f"critical_value_{idx}",
                label=f"危急值报告{idx}",
                value=head,
                source_ref=ev["source_ref"],
                source_label=ev["source_label"],
                record_time=ev["report_time"],
            )
        )
        line_parts = [head]
        if ev["disposition_text"] or ev["disposition_time"]:
            has_verified_disposition = True
            disp_desc = "，".join(
                p
                for p in (
                    f"已核实处置时间 {ev['disposition_time']}" if ev["disposition_time"] else "",
                    f"已核实处置：{ev['disposition_text']}" if ev["disposition_text"] else "",
                    f"复查结果：{ev['recheck_result']}" if ev["recheck_result"] else "",
                )
                if p
            )
            verified_facts.append(
                _fact_item(
                    key=f"critical_disp_{idx}",
                    label=f"危急值已核实处置{idx}",
                    value=disp_desc,
                    source_label="危急值处置/执行记录",
                    record_time=ev["disposition_time"],
                )
            )
            line_parts.append(disp_desc)
        if ev["outcome"] == "overdue" or (
            isinstance(ev["interval_hours"], (int, float)) and ev["interval_hours"] > 6
        ):
            has_overdue = True
            interval_desc = (
                f"原记录距报告间隔 {ev['interval_hours']} 小时（已超6小时时限，须保留原超时事实）"
                if ev["interval_hours"] is not None
                else "存在原超时处置事实（须保留原超时记录，不得倒签）"
            )
            verified_facts.append(
                _fact_item(
                    key=f"critical_overdue_{idx}",
                    label=f"原超时事实{idx}",
                    value=interval_desc,
                    source_label="危急值时限核对",
                )
            )
            line_parts.append(interval_desc)
        timeline_lines.append("；".join(line_parts))

    if not events and evidence_links:
        for idx, link in enumerate(evidence_links[:4], start=1):
            if link.get("excerpt"):
                verified_facts.append(
                    _fact_item(
                        key=f"critical_ev_{idx}",
                        label=link["source_label"],
                        value=link["excerpt"],
                        source_ref=link["source_ref"],
                        source_label=link["source_label"],
                        record_time=link["record_time"],
                    )
                )

    return {
        "events": events,
        "verified_facts": verified_facts,
        "timeline_lines": timeline_lines,
        "has_overdue": has_overdue,
        "has_verified_disposition": has_verified_disposition,
    }


# ---------------------------------------------------------------------------
# Group A (7 rules, copy_supplement)
# ---------------------------------------------------------------------------


def _build_group_a(
    *,
    spec: RemediationCopyRuleSpec,
    item: Mapping[str, Any],
    facts: Mapping[str, Any],
    evidence_links: list[dict[str, Any]],
    frozen_material: Mapping[str, Any] | None,
    material_source: str,
    job_id: str,
) -> dict[str, Any]:
    rule_id = spec.rule_id
    reason_code = clean_text(item.get("reason_code")).lower()
    verified_facts: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    comparison_rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    selection_mode = "none"
    can_copy = False
    copy_blocked_reason = ""
    copy_template: dict[str, Any] | None = None

    if rule_id == "LX0609-01-01-02":
        adm = extract_admission_facts(frozen_material)
        cc = adm.get("chief_complaint") or ""
        hpi = adm.get("present_illness") or ""
        first_diag = adm.get("first_diagnosis") or clean_text(facts.get("first_diagnosis"))
        sref = adm.get("source_ref") or ""
        rtime = adm.get("record_time") or ""
        if cc:
            verified_facts.append(
                _fact_item(key="chief_complaint", label="原主诉", value=cc, source_ref=sref, source_label="入院记录", record_time=rtime)
            )
        if hpi:
            verified_facts.append(
                _fact_item(key="hpi_excerpt", label="现病史摘要", value=hpi[:220], source_ref=sref, source_label="入院记录", record_time=rtime)
            )
        if first_diag:
            verified_facts.append(
                _fact_item(key="first_diagnosis", label="入院第一诊断", value=first_diag, source_ref=sref, source_label="入院记录诊断", record_time=rtime)
            )

        # 仅从原主诉与现病史中提取已有症状与明确归属该症状的时长，绝不编造时长、
        # 绝不把既往史/其他病症时长串用到当前主诉，也不为匹配第一诊断虚构症状；
        # 若原主诉本身已含时长、多病症归属不清或现病史无明确可绑定时长，降级为核对指引。
        cc_has_duration = bool(_HPI_TIME_RE.search(cc))
        bound_duration, hpi_has_any_duration = _extract_bound_hpi_duration(cc, hpi)
        unambiguous_hpi_phrase = "" if cc else _extract_unambiguous_hpi_symptom_duration(hpi)
        synthesized = ""
        if cc and not cc_has_duration and bound_duration:
            synthesized = f"{cc.rstrip('。；;，,')}{bound_duration}。"
        elif not cc and unambiguous_hpi_phrase:
            synthesized = f"{unambiguous_hpi_phrase}。"
        elif cc and cc_has_duration:
            warnings.append(
                "原主诉已包含持续时间；若因主诉超长或与第一诊断线索不符触发质控，系统不会自动删改症状或原样复制不合格主诉，请医师结合现病史与第一诊断亲自精简或调整书写。"
            )
        elif cc and hpi_has_any_duration:
            warnings.append(
                "现病史中存在多段病程或时长归属不够明确，系统不会自动拼接以免串用其他疾病时长，请医师核对后手动补充主诉持续时间。"
            )
        elif cc:
            warnings.append("原主诉与现病史均未明确记载持续时间，系统绝不编造病程时长，请医师据实核对补充。")

        if first_diag:
            warnings.append(
                f"当前第一诊断为「{first_diag}」；系统不会为凑合第一诊断而虚构症状，如诊断方向与主诉线索需调整，请医师临床核实后再确认书写。"
            )
        norm_cc = re.sub(r"[\s。；;，,！!？?.]+$", "", cc)
        norm_syn = re.sub(r"[\s。；;，,！!？?.]+$", "", synthesized)
        if synthesized and norm_syn != norm_cc:
            can_copy = True
            copy_template = {
                "kind": "static",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": synthesized,
                "template": "",
            }
        elif cc:
            can_copy = False
            copy_blocked_reason = "chief_complaint_requires_clinical_rewrite"
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)
            warnings.append("未读取到可核实的原主诉或现病史原文，无法整合补写文字。")

    elif rule_id == "LX0609-04-02-08":
        death_info = extract_authoritative_death_times(frozen_material, facts)
        for idx, cand in enumerate(death_info["candidates"], start=1):
            verified_facts.append(
                _fact_item(
                    key=f"death_time_{idx}",
                    label=f"权威死亡时间来源{idx}（{cand['source_label']}）",
                    value=cand["raw_value"],
                    source_ref=cand["source_ref"],
                    source_label=cand["source_label"],
                    record_time=cand["normalized"],
                    doubtful=death_info["has_conflict"],
                    doubt_reason="多来源权威死亡时间存在冲突，请医师核实真实死亡时间" if death_info["has_conflict"] else "",
                )
            )
        if death_info["has_conflict"]:
            can_copy = False
            copy_blocked_reason = "conflicting_death_time"
            cands = death_info["candidates"]
            if len(cands) >= 2:
                comparison_rows.append(
                    _comparison_row(
                        field_label="死亡时间",
                        left_label=cands[0]["source_label"],
                        left_value=cands[0]["raw_value"],
                        right_label=cands[1]["source_label"],
                        right_value=cands[1]["raw_value"],
                        third_label=cands[2]["source_label"] if len(cands) >= 3 else "",
                        third_value=cands[2]["raw_value"] if len(cands) >= 3 else "",
                        conflict=True,
                    )
                )
            warnings.append("本次住院多处权威死亡时间存在冲突，已禁止一键复制；请核对各来源时间后以真实临床死亡时间为准手工填写。")
        elif death_info["authoritative_time"]:
            can_copy = True
            auth_time = death_info["authoritative_time"]
            warnings.append("已严格排除记录时间、提交时间与签名时间，仅引用本次住院无冲突权威死亡时间。")
            copy_template = {
                "kind": "static",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": f"临床死亡时间：{auth_time}。",
                "template": "",
            }
        else:
            can_copy = False
            copy_blocked_reason = "authoritative_death_time_missing"
            warnings.append("未找到本次住院可核验的权威死亡时间；严禁使用记录时间、提交时间或签名时间替代。")

    elif rule_id == "LX0609-06-01-04":
        reports = extract_imaging_reports(frozen_material)
        for idx, rpt in enumerate(reports, start=1):
            parts = [
                f"{rpt['report_time']}" if rpt["report_time"] else "",
                f"{rpt['item_name']}" if rpt["item_name"] else "CT/MRI检查",
                f"（{rpt['site']}）" if rpt["site"] else "",
                f"正式报告结论：{rpt['conclusion']}" if rpt["conclusion"] else "",
            ]
            frag = "".join(parts[:3]).strip()
            if parts[3]:
                frag = f"{frag}，{parts[3]}" if frag else parts[3]
            verified_facts.append(
                _fact_item(
                    key=f"exam_rpt_{idx}",
                    label=f"正式检查报告{idx}",
                    value=frag,
                    source_ref=rpt["source_ref"],
                    source_label=rpt["source_label"],
                    record_time=rpt["report_time"],
                )
            )
            candidates.append(
                _candidate_item(
                    cand_id=rpt["id"],
                    label=f"{rpt['item_name'] or '检查报告'}{(' ' + rpt['site']) if rpt['site'] else ''}",
                    summary=frag,
                    copy_fragment=frag,
                    selected_by_default=(len(reports) == 1),
                    source_ref=rpt["source_ref"],
                    source_label=rpt["source_label"],
                    record_time=rpt["report_time"],
                )
            )
        warnings.append("补充检查结果记录时须保留原有超时记录事实，不得倒签病程时间。")
        if candidates:
            can_copy = True
            selection_mode = "multiple" if len(candidates) > 1 else "none"
            if len(candidates) == 1:
                copy_template = {
                    "kind": "static",
                    "prefix": "",
                    "suffix": "",
                    "separator": "；",
                    "base_text": f"补记检查结果：{candidates[0]['copy_fragment']}。",
                    "template": "",
                }
            else:
                copy_template = {
                    "kind": "candidate_join",
                    "prefix": "补记检查结果：",
                    "suffix": "。",
                    "separator": "；",
                    "base_text": "",
                    "template": "",
                }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)
            warnings.append("未从原任务冻结快照读取到对应正式 CT/MRI 报告，无法生成补写文字。")

    elif rule_id == "LX0609-06-02-02":
        samples = extract_pathology_sampling_facts(frozen_material)
        stage_verb = {
            "拟取材": "拟行病理取材",
            "已取材": "已行病理取材",
            "已送检": "已取材并送检病理",
        }
        valid_samples = [s for s in samples if s["stage"] in stage_verb]
        for idx, smp in enumerate(samples, start=1):
            desc = "，".join(
                p
                for p in (
                    f"时间 {smp['record_time']}" if smp["record_time"] else "",
                    f"部位：{smp['site']}" if smp["site"] else "",
                    f"标本：{smp['specimen']}" if smp["specimen"] else "",
                    f"核实状态：{smp['stage']}",
                )
                if p
            )
            verified_facts.append(
                _fact_item(
                    key=f"path_sample_{idx}",
                    label=f"病理取材/送检记录{idx}",
                    value=desc,
                    source_ref=smp["source_ref"],
                    source_label=smp["source_label"],
                    record_time=smp["record_time"],
                    doubtful=(smp["stage"] not in stage_verb),
                    doubt_reason="记录未明确区分拟取材、已取材或已送检，请核实原文" if smp["stage"] not in stage_verb else "",
                )
            )
            if smp["stage"] in stage_verb:
                frag = "，".join(
                    p
                    for p in (
                        f"{smp['record_time']}" if smp["record_time"] else "",
                        f"部位：{smp['site']}" if smp["site"] else "",
                        f"标本：{smp['specimen']}" if smp["specimen"] else "",
                        stage_verb[smp["stage"]],
                    )
                    if p
                )
                candidates.append(
                    _candidate_item(
                        cand_id=smp["id"],
                        label=f"{smp['site'] or smp['specimen'] or '病理标本'}（{smp['stage']}）",
                        summary=desc,
                        copy_fragment=frag,
                        selected_by_default=(len(valid_samples) == 1),
                        source_ref=smp["source_ref"],
                        source_label=smp["source_label"],
                        record_time=smp["record_time"],
                    )
                )
        warnings.append("文案严格区分「拟取材」「已取材」「已送检」，绝不将计划取材改写为已取材或已送检。")
        if candidates:
            can_copy = True
            selection_mode = "multiple" if len(candidates) > 1 else "none"
            if len(candidates) == 1:
                copy_template = {
                    "kind": "static",
                    "prefix": "",
                    "suffix": "",
                    "separator": "；",
                    "base_text": f"病理取材记录：{candidates[0]['copy_fragment']}。",
                    "template": "",
                }
            else:
                copy_template = {
                    "kind": "candidate_join",
                    "prefix": "病理取材记录：",
                    "suffix": "。",
                    "separator": "；",
                    "base_text": "",
                    "template": "",
                }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)
            warnings.append("未找到可明确区分取材或送检状态的病理记录，请核对原始文书后手工填写。")

    elif rule_id == "LX0609-06-02-03":
        reports = extract_pathology_reports(frozen_material)
        for idx, rpt in enumerate(reports, start=1):
            frag = "，".join(
                p
                for p in (
                    f"病理报告日期 {rpt['report_date']}" if rpt["report_date"] else "",
                    f"标本部位：{rpt['site']}" if rpt["site"] else "",
                    f"病理诊断：{rpt['diagnosis']}",
                )
                if p
            )
            verified_facts.append(
                _fact_item(
                    key=f"path_rpt_{idx}",
                    label=f"正式病理报告{idx}",
                    value=frag,
                    source_ref=rpt["source_ref"],
                    source_label=rpt["source_label"],
                    record_time=rpt["report_date"],
                )
            )
            candidates.append(
                _candidate_item(
                    cand_id=rpt["id"],
                    label=f"{rpt['site']}（{rpt['report_date'] or '日期未注明'}）",
                    summary=frag,
                    copy_fragment=frag,
                    # 多份病理报告时必须由医师显式勾选对应标本，绝不猜测默认项
                    selected_by_default=(len(reports) == 1),
                    source_ref=rpt["source_ref"],
                    source_label=rpt["source_label"],
                    record_time=rpt["report_date"],
                )
            )
        if len(candidates) > 1:
            can_copy = True
            selection_mode = "single"
            warnings.append("检测到多份正式病理报告，请医师明确选择对应的标本报告后再复制，系统不自动猜测。")
            copy_template = {
                "kind": "candidate_join",
                "prefix": "病理结果：",
                "suffix": "。",
                "separator": "；",
                "base_text": "",
                "template": "",
            }
        elif len(candidates) == 1:
            can_copy = True
            selection_mode = "none"
            copy_template = {
                "kind": "static",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": f"病理结果：{candidates[0]['copy_fragment']}。",
                "template": "",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)
            warnings.append("未读取到正式病理报告内容，无法生成病理结果补写文字。")

    elif rule_id == "LX0609-06-03-03":
        reports = extract_culture_reports(frozen_material)
        for idx, rpt in enumerate(reports, start=1):
            parts = [
                f"报告/送检日期 {rpt['report_date']}" if rpt["report_date"] else "",
                f"标本：{rpt['specimen']}" if rpt["specimen"] else "",
                f"培养结果：{rpt['result']}" if rpt["result"] else "",
            ]
            # 仅在报告明确列出药敏时附带药敏
            if rpt["susceptibility"]:
                parts.append(f"药敏结果：{rpt['susceptibility']}")
            frag = "，".join(p for p in parts if p)
            verified_facts.append(
                _fact_item(
                    key=f"culture_rpt_{idx}",
                    label=f"细菌培养报告{idx}",
                    value=frag,
                    source_ref=rpt["source_ref"],
                    source_label=rpt["source_label"],
                    record_time=rpt["report_date"],
                )
            )
            candidates.append(
                _candidate_item(
                    cand_id=rpt["id"],
                    label=f"{rpt['specimen'] or '培养报告'}（{rpt['report_date'] or '日期未注明'}）",
                    summary=frag,
                    copy_fragment=frag,
                    selected_by_default=(len(reports) == 1),
                    source_ref=rpt["source_ref"],
                    source_label=rpt["source_label"],
                    record_time=rpt["report_date"],
                )
            )
        if candidates:
            can_copy = True
            selection_mode = "multiple" if len(candidates) > 1 else "none"
            if len(candidates) == 1:
                copy_template = {
                    "kind": "static",
                    "prefix": "",
                    "suffix": "",
                    "separator": "；",
                    "base_text": f"细菌培养结果：{candidates[0]['copy_fragment']}。",
                    "template": "",
                }
            else:
                copy_template = {
                    "kind": "candidate_join",
                    "prefix": "细菌培养结果：",
                    "suffix": "。",
                    "separator": "；",
                    "base_text": "",
                    "template": "",
                }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)
            warnings.append("未读取到正式细菌培养报告，无法生成补写文字。")

    elif rule_id == "LX0609-08-01-02":
        rx_items = extract_discharge_prescription_items(frozen_material)
        has_any_doubt = False
        for idx, med in enumerate(rx_items, start=1):
            # 绝不跨行借用相邻药品字段；疑似包装规格/单位疑点绝不自动换算或把规格塞进剂量
            dose_display = (
                f"{med['dose']}{med['dose_unit']}".strip()
                if med["dose"] and not med["doubtful"]
                else (
                    f"{med['dose']}{med['dose_unit']}（剂量/单位待核对）".strip()
                    if med["dose"]
                    else "剂量未提供（待核对）"
                )
            )
            # 供复制的剂量文本：存在疑点时用核对占位，不把包装规格写进剂量
            copy_dose = (
                f"{med['dose']}{med['dose_unit']}".strip()
                if med["dose"] and not med["doubtful"]
                else "[剂量/单位请医师核对]"
            )
            route_display = med["route"] or "[给药途径请核对]"
            time_parts = [p for p in (med["frequency"], med["duration"]) if p]
            duration_display = "，".join(time_parts) if time_parts else "[用药时间请核对]"
            copy_fragment = f"{med['drug_name']}，每次 {copy_dose}，{route_display}，{duration_display}"
            summary = f"{med['drug_name']} | 剂量：{dose_display} | 途径：{med['route'] or '未提供'} | 用药时间：{'，'.join(time_parts) or '未提供'}"
            med_warnings: list[str] = []
            if med["doubtful"]:
                has_any_doubt = True
                med_warnings.append(med["doubt_reason"])
            if not med["route"]:
                med_warnings.append("给药途径未提供，请核对原出院带药处方")
            if not time_parts:
                med_warnings.append("用药时间/频次未提供，请核对原出院带药处方")
            fields = [
                {"key": "drug_name", "label": "药品名称", "value": med["drug_name"], "doubtful": False},
                {
                    "key": "dose",
                    "label": "剂量",
                    "value": dose_display,
                    "doubtful": med["doubtful"],
                    "doubt_reason": med["doubt_reason"],
                },
                {"key": "route", "label": "给药途径", "value": med["route"] or "未提供", "doubtful": not bool(med["route"])},
                {
                    "key": "duration",
                    "label": "用药时间",
                    "value": "，".join(time_parts) or "未提供",
                    "doubtful": not bool(time_parts),
                },
            ]
            if med["specification"]:
                fields.append(
                    {
                        "key": "specification",
                        "label": "包装规格（仅供参考，不作为剂量）",
                        "value": med["specification"],
                        "doubtful": False,
                    }
                )
            verified_facts.append(
                _fact_item(
                    key=f"discharge_med_{idx}",
                    label=f"出院带药{idx}：{med['drug_name']}",
                    value=summary,
                    source_ref=med["source_ref"],
                    source_label=med["source_label"],
                    record_time=med["record_time"],
                    doubtful=med["doubtful"],
                    doubt_reason=med["doubt_reason"],
                )
            )
            candidates.append(
                _candidate_item(
                    cand_id=med["id"],
                    label=med["drug_name"],
                    summary=summary,
                    copy_fragment=copy_fragment,
                    # 仅复制医师勾选的药品，不默认全选
                    selected_by_default=False,
                    source_ref=med["source_ref"],
                    source_label=med["source_label"],
                    record_time=med["record_time"],
                    fields=fields,
                    warnings=med_warnings,
                )
            )
        if has_any_doubt:
            warnings.append("部分药品的剂量或单位存在疑点（如疑似包装规格或缺少单位），系统已标注待核对且不自动换算，请医师逐项核对原处方。")
        if candidates:
            can_copy = True
            selection_mode = "multiple"
            warnings.append("请仅勾选本次需要补写的出院带药条目；各药品字段严格独立提取，不混用相邻药品信息。")
            copy_template = {
                "kind": "candidate_join",
                "prefix": "出院带药：",
                "suffix": "。",
                "separator": "；",
                "base_text": "",
                "template": "",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)
            warnings.append("未从原任务冻结快照读取到正式出院带药处方明细，无法生成出院带药补写文字。")

    return _base_payload(
        enabled=True,
        available=True,
        rule_id=spec.rule_id,
        rule_group=spec.group,
        status="non_compliant",
        reason_code=reason_code,
        mode=spec.mode,
        can_copy=can_copy,
        copy_button_label=spec.copy_button_label,
        copy_blocked_reason=copy_blocked_reason,
        target_location=spec.target_location,
        guidance=spec.default_guidance,
        guidance_action_label=spec.guidance_action_label,
        evidence_links=evidence_links,
        verified_facts=verified_facts,
        candidates=candidates,
        selection_mode=selection_mode,
        comparison_rows=comparison_rows,
        confirm_fields=[],
        copy_template=copy_template,
        warnings=warnings,
        clipboard_notice=CLIPBOARD_NOTICE if can_copy else "",
        material_source=material_source,
        job_id=job_id,
    )


# ---------------------------------------------------------------------------
# Group B (12 rules, verify_then_copy)
# ---------------------------------------------------------------------------


def _build_group_b(
    *,
    spec: RemediationCopyRuleSpec,
    item: Mapping[str, Any],
    facts: Mapping[str, Any],
    evidence_links: list[dict[str, Any]],
    frozen_material: Mapping[str, Any] | None,
    material_source: str,
    job_id: str,
) -> dict[str, Any]:
    rule_id = spec.rule_id
    reason_code = clean_text(item.get("reason_code")).lower()
    verified_facts: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    comparison_rows: list[dict[str, Any]] = []
    confirm_fields: list[dict[str, Any]] = []
    warnings: list[str] = []
    selection_mode = "none"
    can_copy = False
    copy_blocked_reason = ""
    copy_template: dict[str, Any] | None = None
    data_gap_guidance: dict[str, Any] | None = None

    if rule_id == "LX0609-01-02-02":
        adm = extract_admission_facts(frozen_material)
        courses = extract_course_records(frozen_material)
        first_course = next((c for c in courses if c["source_table"] == "first_course_record"), courses[0] if courses else {})
        first_diag = first_course.get("first_diagnosis") or adm.get("first_diagnosis") or clean_text(facts.get("first_diagnosis"))
        diff_diag = first_course.get("differential_diagnosis") or clean_text(facts.get("differential_diagnosis"))
        finding_text = adm.get("auxiliary_exam") or adm.get("physical_exam") or adm.get("chief_complaint") or ""
        if first_diag:
            verified_facts.append(_fact_item(key="first_diagnosis", label="已记载第一诊断", value=first_diag, source_ref=first_course.get("source_ref") or adm.get("source_ref", ""), source_label="首次病程/入院记录"))
        if diff_diag:
            verified_facts.append(_fact_item(key="differential_diagnosis", label="已记载鉴别诊断", value=diff_diag, source_ref=first_course.get("source_ref", ""), source_label="首次病程记录"))
        if finding_text:
            verified_facts.append(_fact_item(key="related_findings", label="相关临床及检查线索", value=finding_text[:200], source_ref=adm.get("source_ref", ""), source_label="入院记录"))
        if verified_facts or evidence_links:
            can_copy = True
            confirm_fields = [
                _confirm_field(
                    key="target_differential",
                    label="核对后拟保留或调整的鉴别诊断",
                    kind="text",
                    required=True,
                    default_value=diff_diag,
                    placeholder="请填写与第一诊断相关的鉴别诊断名称",
                ),
                _confirm_field(
                    key="supporting_basis",
                    label="支持依据（由医师填写）",
                    kind="text",
                    required=True,
                    placeholder="请填写支持该诊断的症状、体征或检查依据",
                ),
                _confirm_field(
                    key="excluding_basis",
                    label="不支持或鉴别要点（由医师填写）",
                    kind="text",
                    required=True,
                    placeholder="请填写不支持该鉴别诊断的依据及进一步排查计划",
                ),
            ]
            diag_head = f"第一诊断考虑{first_diag}，" if first_diag else ""
            copy_template = {
                "kind": "field_assembly",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "",
                "template": f"{diag_head}鉴别诊断考虑{{target_differential}}。支持依据：{{supporting_basis}}；不支持及鉴别依据：{{excluding_basis}}。",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-03-01-05":
        opinions = extract_consultation_opinions(frozen_material, facts, evidence_links)
        for op in opinions:
            idx = op["index"]
            verified_facts.append(
                _fact_item(
                    key=f"consultation_opinion_{idx}",
                    label=f"第{idx}条会诊意见",
                    value=op["text"],
                    source_ref=op["source_ref"],
                    source_label=op["source_label"],
                    record_time=op["record_time"],
                )
            )
            confirm_fields.append(
                _confirm_field(
                    key=f"opinion_{idx}",
                    label=f"第{idx}条会诊意见处置状态",
                    kind="opinion_status",
                    required=True,
                    default_value="",
                    options=[
                        {"value": "executed", "label": "已执行"},
                        {"value": "scheduled", "label": "已安排"},
                        {"value": "not_adopted", "label": "未采纳及原因"},
                    ],
                    reason_required_when="not_adopted",
                    reason_placeholder="请填写未采纳或暂缓执行的具体临床原因",
                    source_text=op["text"],
                    source_ref=op["source_ref"],
                )
            )
        warnings.append("请逐条核对并明确选择每条会诊意见的实际落实状态，严禁将会诊建议直接表述为已执行。")
        if confirm_fields:
            can_copy = True
            copy_template = {
                "kind": "opinion_list",
                "prefix": "会诊意见逐条落实情况：",
                "suffix": "。",
                "separator": "；",
                "base_text": "",
                "template": "",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)
            warnings.append("未提取到逐条会诊意见原文，请核对会诊记录后手工书写。")

    elif rule_id == "LX0609-05-01-03":
        abx = extract_antimicrobial_facts(frozen_material)
        drug_names: list[str] = []
        for idx, row in enumerate(abx["orders"], start=1):
            name = first_text(row, "order_name", "generic_name", "drug_name")
            start_t = normalize_timestamp(first_text(row, "start_time", "order_time", "prescribed_datetime"))
            dose = first_text(row, "dose", "single_dose", "dosage")
            route = first_text(row, "route", "drug_apply_method")
            if name:
                drug_names.append(name)
                verified_facts.append(
                    _fact_item(
                        key=f"abx_order_{idx}",
                        label=f"抗菌药物医嘱{idx}",
                        value="，".join(p for p in (name, dose, route, f"起始 {start_t}" if start_t else "") if p),
                        source_ref=row_source_ref(row),
                        source_label="抗菌药物医嘱",
                        record_time=start_t,
                    )
                )
        if not drug_names and isinstance(facts.get("antimicrobials"), list):
            for idx, name in enumerate(facts["antimicrobials"], start=1):
                clean_name = clean_text(name)
                if clean_name:
                    drug_names.append(clean_name)
                    verified_facts.append(_fact_item(key=f"abx_fact_{idx}", label=f"抗菌药物{idx}", value=clean_name, source_label="质控事实"))
        for idx, v in enumerate(abx["vitals"][:4], start=1):
            temp = first_text(v, "temperature", "temp", "value")
            vtime = normalize_timestamp(first_text(v, "measure_time", "record_time"))
            if temp:
                verified_facts.append(_fact_item(key=f"temp_{idx}", label=f"体温记录{idx}", value=f"{vtime} 体温 {temp}".strip(), source_ref=row_source_ref(v), source_label="生命体征", record_time=vtime))
        for idx, lab in enumerate(abx["infection_labs"][:4], start=1):
            lname = first_text(lab, "item_name", "test_name")
            lval = first_text(lab, "result_value", "value", "result")
            ltime = normalize_timestamp(first_text(lab, "report_datetime", "report_time"))
            if lname and lval:
                verified_facts.append(_fact_item(key=f"inf_lab_{idx}", label=f"感染指标{idx}", value=f"{ltime} {lname} {lval}".strip(), source_ref=row_source_ref(lab), source_label="检验报告", record_time=ltime))

        if drug_names or verified_facts:
            can_copy = True
            abx_summary = "、".join(dict.fromkeys(drug_names)) or "当前抗菌药物"
            confirm_fields = [
                _confirm_field(
                    key="clinical_trend",
                    label="用药前后体温、症状及检验指标变化核对",
                    kind="text",
                    required=True,
                    placeholder="请结合上述已核实指标填写体温、症状及炎症指标变化",
                ),
                _confirm_field(
                    key="efficacy_evaluation",
                    label="48至72小时疗效与安全性评价（由医师填写）",
                    kind="text",
                    required=True,
                    placeholder="请填写抗感染疗效判断、不良反应观察及后续用药方案",
                ),
            ]
            copy_template = {
                "kind": "field_assembly",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "",
                "template": f"抗菌药物（{abx_summary}）使用48至72小时评价：用药前后变化为{{clinical_trend}}；疗效与安全性评估及后续方案：{{efficacy_evaluation}}。",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-05-02-01":
        chemo = extract_chemotherapy_facts(frozen_material)
        order_text = "；".join(
            " ".join(
                p
                for p in (
                    first_text(r, "order_name", "generic_name", "drug_name"),
                    first_text(r, "dose", "single_dose", "dosage"),
                    first_text(r, "route", "drug_apply_method"),
                    normalize_timestamp(first_text(r, "order_time", "start_time")),
                )
                if p
            )
            for r in chemo["orders"][:4]
        )
        exec_text = "；".join(
            " ".join(
                p
                for p in (
                    first_text(r, "drug_name", "order_name"),
                    first_text(r, "actual_dose", "dose"),
                    normalize_timestamp(first_text(r, "execution_time", "executed_datetime")),
                )
                if p
            )
            for r in chemo["executions"][:4]
        )
        course_text = "；".join(
            f"{c['record_time']} {c['content'][:120]}".strip() for c in chemo["courses"][:2]
        )
        if order_text or exec_text or course_text:
            comparison_rows.append(
                _comparison_row(
                    field_label="化疗方案与用药记录",
                    left_label="病程记录",
                    left_value=course_text or "病程未完整记载",
                    right_label="化疗医嘱",
                    right_value=order_text or "未读取到化疗医嘱",
                    third_label="执行记录",
                    third_value=exec_text or "无执行记录",
                    conflict=True,
                )
            )
            if order_text:
                verified_facts.append(_fact_item(key="chemo_orders", label="化疗医嘱", value=order_text, source_label="住院医嘱"))
            if exec_text:
                verified_facts.append(_fact_item(key="chemo_exec", label="化疗执行记录", value=exec_text, source_label="执行记录"))
            if course_text:
                verified_facts.append(_fact_item(key="chemo_course", label="病程记载", value=course_text, source_label="病程记录"))
            can_copy = True
            confirm_fields = [
                _confirm_field(
                    key="confirmed_regimen",
                    label="医师核对确认的化疗方案明细",
                    kind="text",
                    required=True,
                    placeholder="请核对药物名称、剂量、给药途径及时间后填写",
                )
            ]
            if chemo["has_execution_proof"]:
                copy_template = {
                    "kind": "field_assembly",
                    "prefix": "",
                    "suffix": "",
                    "separator": "；",
                    "base_text": "",
                    "template": "经核对化疗医嘱与执行记录，实际化疗方案为：{confirmed_regimen}。",
                }
            else:
                warnings.append("当前仅有化疗医嘱而无实际执行记录证明，生成文案仅允许表述为「医嘱为……」，严禁写为已执行。")
                copy_template = {
                    "kind": "field_assembly",
                    "prefix": "",
                    "suffix": "",
                    "separator": "；",
                    "base_text": "",
                    "template": "医嘱为：{confirmed_regimen}（仅见医嘱，实际执行情况请以护理执行记录为准）。",
                }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-06-01-01":
        exam_orders = [
            row
            for row in table_rows(frozen_material, "inpat_nondrug_order", "exam_master")
            if any(kw in first_text(row, "order_name", "exam_item_name", "exam_name") for kw in ("CT", "MRI", "磁共振", "核磁", "平扫", "增强"))
        ]
        reports = extract_imaging_reports(frozen_material)
        courses = extract_course_records(frozen_material)
        order_val = "；".join(
            f"{first_text(r, 'order_name', 'exam_item_name')} {first_text(r, 'exam_part', 'site')}".strip()
            for r in exam_orders[:3]
        )
        report_val = "；".join(
            f"{r['item_name']} {r['site']} {r['conclusion'][:80]}".strip() for r in reports[:3]
        )
        course_val = next(
            (f"{c['record_time']} {c['content'][:120]}".strip() for c in courses if any(kw in c["content"] for kw in ("CT", "MRI", "磁共振", "检查"))),
            "",
        )
        if order_val or report_val or course_val or evidence_links:
            comparison_rows.append(
                _comparison_row(
                    field_label="检查项目与部位核对",
                    left_label="检查医嘱",
                    left_value=order_val or "未读取到医嘱",
                    right_label="正式检查报告",
                    right_value=report_val or "未读取到正式报告",
                    third_label="病程记录",
                    third_value=course_val or "见依据定位",
                    conflict=True,
                )
            )
            if order_val:
                verified_facts.append(_fact_item(key="exam_order", label="检查医嘱", value=order_val, source_label="检查医嘱"))
            if report_val:
                verified_facts.append(_fact_item(key="exam_report", label="正式检查报告", value=report_val, source_label="检查报告"))
            can_copy = True
            confirm_fields = [
                _confirm_field(
                    key="verified_exam_fact",
                    label="经核对医嘱与正式报告确认的检查项目、部位及事实",
                    kind="text",
                    required=True,
                    placeholder="请确认实际执行的检查项目、检查部位及报告事实",
                )
            ]
            copy_template = {
                "kind": "field_assembly",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "",
                "template": "经核对检查医嘱与正式报告，确认检查事实为：{verified_exam_fact}。",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-06-01-02":
        # 严格只从申请单或检查前病程提取明确检查原因，绝不从检查结果倒推检查前目的
        exam_masters = table_rows(frozen_material, "exam_master", "exam_application", "inpat_nondrug_order")
        explicit_reason = ""
        exam_item = ""
        exam_time = ""
        reason_source_label = ""
        reason_source_ref = ""
        for row in exam_masters:
            item_name = first_text(row, "exam_item_name", "order_name", "exam_name")
            if item_name and not exam_item:
                exam_item = item_name
                exam_time = normalize_timestamp(first_text(row, "order_time", "request_datetime", "exam_datetime"))
            reason = first_text(row, "exam_reason", "apply_reason", "reason", "indication", "clinical_purpose")
            if reason and not explicit_reason:
                explicit_reason = reason
                reason_source_label = "检查申请单"
                reason_source_ref = row_source_ref(row)

        if not explicit_reason:
            for c in extract_course_records(frozen_material):
                if exam_time and c["record_time"] and c["record_time"] > exam_time:
                    continue
                match = re.search(r"(?:为明确|因|拟行|进一步了解)[^，。；;\n]{2,40}", c["content"])
                if match:
                    explicit_reason = match.group(0)
                    reason_source_label = c["title"]
                    reason_source_ref = c["source_ref"]
                    break

        if exam_item:
            verified_facts.append(_fact_item(key="exam_item", label="检查项目", value=f"{exam_item}（{exam_time or '时间见医嘱'}）", source_label="检查医嘱/申请"))
        if explicit_reason:
            verified_facts.append(_fact_item(key="explicit_reason", label="原始记载检查原因", value=explicit_reason, source_ref=reason_source_ref, source_label=reason_source_label))
        else:
            warnings.append("申请单及检查前病程中未发现明确检查原因，须由医师据实填写；系统严禁根据检查结果倒推检查前目的。")
        warnings.append("检查结论仅作事后结果，绝不用于反推检查前申请目的。")

        if exam_item or verified_facts or evidence_links:
            can_copy = True
            confirm_fields = [
                _confirm_field(
                    key="exam_reason",
                    label="检查前明确原因与目的（核对或由医师填写）",
                    kind="text",
                    required=True,
                    default_value=explicit_reason,
                    placeholder="请填写检查前基于当时病情提出的明确检查原因",
                )
            ]
            item_label = exam_item or "本次CT/MRI检查"
            copy_template = {
                "kind": "field_assembly",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "",
                "template": f"拟行{item_label}，检查原因及目的：{{exam_reason}}。",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-06-01-05":
        reports = extract_imaging_reports(frozen_material)
        pos_reports = [r for r in reports if r["is_positive"]] or reports
        for idx, rpt in enumerate(pos_reports[:3], start=1):
            desc = f"{rpt['report_time']} {rpt['item_name']} {rpt['site']}：{rpt['conclusion']}".strip()
            verified_facts.append(
                _fact_item(
                    key=f"pos_img_{idx}",
                    label=f"阳性影像所见{idx}",
                    value=desc,
                    source_ref=rpt["source_ref"],
                    source_label=rpt["source_label"],
                    record_time=rpt["report_time"],
                )
            )
        if not verified_facts and evidence_links:
            for idx, link in enumerate(evidence_links[:2], start=1):
                if link.get("excerpt"):
                    verified_facts.append(_fact_item(key=f"pos_img_ev_{idx}", label=link["source_label"], value=link["excerpt"], source_ref=link["source_ref"], source_label=link["source_label"], record_time=link["record_time"]))
        if verified_facts:
            can_copy = True
            finding_lead = verified_facts[0]["value"].rstrip("。；;")
            confirm_fields = [
                _confirm_field(
                    key="clinical_significance",
                    label="临床意义分析（由医师填写）",
                    kind="text",
                    required=True,
                    placeholder="请结合症状体征说明该阳性影像所见的临床意义",
                ),
                _confirm_field(
                    key="disposition_plan",
                    label="处置措施及后续计划（由医师填写）",
                    kind="text",
                    required=True,
                    placeholder="请填写针对该阳性结果采取的处置措施与复查/随访计划",
                ),
            ]
            copy_template = {
                "kind": "field_assembly",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "",
                "template": f"影像检查示：{finding_lead}。临床意义分析：{{clinical_significance}}；处置措施及后续计划：{{disposition_plan}}。",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-06-03-04":
        reports = extract_culture_reports(frozen_material)
        for idx, rpt in enumerate(reports[:3], start=1):
            parts = [
                f"标本：{rpt['specimen']}" if rpt["specimen"] else "",
                f"检出结果：{rpt['result']}" if rpt["result"] else "",
                f"药敏：{rpt['susceptibility']}" if rpt["susceptibility"] else "",
            ]
            verified_facts.append(
                _fact_item(
                    key=f"pos_culture_{idx}",
                    label=f"阳性培养事实{idx}",
                    value="，".join(p for p in parts if p),
                    source_ref=rpt["source_ref"],
                    source_label=rpt["source_label"],
                    record_time=rpt["report_date"],
                )
            )
        if not verified_facts and evidence_links:
            for idx, link in enumerate(evidence_links[:2], start=1):
                if link.get("excerpt"):
                    verified_facts.append(_fact_item(key=f"pos_culture_ev_{idx}", label=link["source_label"], value=link["excerpt"], source_ref=link["source_ref"], source_label=link["source_label"], record_time=link["record_time"]))
        if verified_facts:
            can_copy = True
            culture_lead = verified_facts[0]["value"].rstrip("。；;")
            confirm_fields = [
                _confirm_field(
                    key="clinical_judgment",
                    label="临床判断（感染/定植分析，由医师填写）",
                    kind="text",
                    required=True,
                    placeholder="请填写该检出菌与当前感染的临床相关性判断",
                ),
                _confirm_field(
                    key="treatment_plan",
                    label="抗感染治疗计划（由医师填写）",
                    kind="text",
                    required=True,
                    placeholder="请填写抗菌药物调整方案、疗程及复查计划",
                ),
            ]
            copy_template = {
                "kind": "field_assembly",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "",
                "template": f"微生物培养结果：{culture_lead}。临床判断：{{clinical_judgment}}；抗感染治疗计划：{{treatment_plan}}。",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-06-04-02":
        timeline = _build_critical_value_timeline(frozen_material, facts, evidence_links)
        verified_facts.extend(timeline["verified_facts"])
        if timeline["events"] or verified_facts:
            can_copy = True
            first_ev = timeline["events"][0] if timeline["events"] else {}
            cv_head = timeline["timeline_lines"][0] if timeline["timeline_lines"] else verified_facts[0]["value"]
            confirm_fields = [
                _confirm_field(
                    key="disposition_action",
                    label="危急值处置措施（核实执行证据或由医师确认）",
                    kind="text",
                    required=True,
                    default_value=clean_text(first_ev.get("disposition_text")),
                    placeholder="请确认或填写针对该危急值的评估与具体处置措施",
                ),
                _confirm_field(
                    key="execution_time",
                    label="处置执行时间（来自执行证据或医师确认）",
                    kind="text",
                    required=True,
                    default_value=clean_text(first_ev.get("disposition_time")),
                    placeholder="请填写实际处置时间（不得倒签）",
                ),
                _confirm_field(
                    key="recheck_result",
                    label="复查结果或复查安排",
                    kind="text",
                    required=True,
                    default_value=clean_text(first_ev.get("recheck_result")),
                    placeholder="请填写已核实复查结果或计划复查安排",
                ),
            ]
            copy_template = {
                "kind": "field_assembly",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "",
                "template": f"危急值记录：{cv_head}。处置时间：{{execution_time}}；处置措施：{{disposition_action}}；复查情况：{{recheck_result}}。",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-08-01-04":
        specialty_texts: list[tuple[str, str, str]] = []
        for row in table_rows(frozen_material, "consultation_record", "mdt_record", "presurg_discussion"):
            txt = first_text(row, "consultation_opinion", "conclusion", "host_summary", "record_content")
            if txt:
                specialty_texts.append((txt[:200], row_source_ref(row), first_text(row, "document_title") or "专科/多学科意见"))
        for c in extract_course_records(frozen_material):
            if any(kw in c["content"] for kw in ("随访", "复诊", "化疗", "放疗", "靶向", "肿瘤科", "后续治疗")):
                specialty_texts.append((c["content"][:200], c["source_ref"], c["title"]))
        for idx, (txt, sref, slabel) in enumerate(specialty_texts[:3], start=1):
            verified_facts.append(_fact_item(key=f"oncology_plan_{idx}", label=f"已记载专科意见/计划{idx}", value=txt, source_ref=sref, source_label=slabel))
        if not specialty_texts:
            warnings.append("现有病历中尚未见明确的肿瘤专科后续诊疗或随访计划，请由医师据实拟定并填写。")
        can_copy = True
        confirm_fields = [
            _confirm_field(
                key="treatment_plan",
                label="后续治疗方案与安排（核对或由医师填写）",
                kind="text",
                required=True,
                default_value=specialty_texts[0][0] if specialty_texts else "",
                placeholder="请填写后续抗肿瘤治疗、专科会诊或转诊安排",
            ),
            _confirm_field(
                key="followup_schedule",
                label="复诊时间及随访要求（由医师填写）",
                kind="text",
                required=True,
                placeholder="请填写明确复诊时间、复查项目及注意事项",
            ),
        ]
        copy_template = {
            "kind": "field_assembly",
            "prefix": "",
            "suffix": "",
            "separator": "；",
            "base_text": "",
            "template": "恶性肿瘤后续诊疗计划：{treatment_plan}；复诊及随访要求：{followup_schedule}。",
        }

    elif rule_id == "LX0609-08-02-02":
        # 仅当核查窗口内存在明确可核验上级医师意见时允许复制归属摘要；否则严禁生成“上级医师同意出院”
        discharge_date = clean_text(facts.get("discharge_date"))
        checked_dates = facts.get("checked_dates") if isinstance(facts.get("checked_dates"), list) else []
        if not discharge_date:
            dis_rows = table_rows(frozen_material, "discharge_record", "inpat_registration")
            if dis_rows:
                raw_dt = normalize_timestamp(first_text(dis_rows[0], "discharge_datetime", "discharge_time", "discharge_date"))
                discharge_date = raw_dt[:10] if len(raw_dt) >= 10 else ""
        window_dates = {clean_text(d)[:10] for d in checked_dates if clean_text(d)}
        if not window_dates and discharge_date:
            window_dates.add(discharge_date)

        matched_opinions: list[dict[str, Any]] = []
        for c in extract_course_records(frozen_material):
            c_date = c["record_time"][:10] if len(c["record_time"]) >= 10 else ""
            if window_dates and c_date and c_date not in window_dates:
                continue
            is_senior = (
                c["source_table"] == "senior_course_record"
                or bool(_SUPERIOR_TITLE_RE.search(f"{c['title']} {c['doctor_title']} {c['content']}"))
            )
            has_opinion = bool(_DISCHARGE_APPROVAL_RE.search(c["content"]))
            if is_senior and has_opinion:
                matched_opinions.append(c)

        if matched_opinions:
            op = matched_opinions[0]
            attr = " ".join(p for p in (op["doctor_title"], op["doctor"]) if p).strip() or "上级医师"
            verified_facts.append(
                _fact_item(
                    key="senior_opinion",
                    label=f"窗口内可核验上级医师意见（{attr}）",
                    value=f"{op['record_time']} {op['content'][:200]}".strip(),
                    source_ref=op["source_ref"],
                    source_label=op["title"],
                    record_time=op["record_time"],
                )
            )
            can_copy = True
            confirm_fields = [
                _confirm_field(
                    key="confirmed_summary",
                    label="核对归属摘要（核实医师姓名、时间及原文）",
                    kind="text",
                    required=True,
                    default_value=f"{op['record_time']} {attr}查房意见：{op['content'][:160]}".strip(),
                    placeholder="请核对上级医师姓名、查房时间及实际出院意见",
                )
            ]
            copy_template = {
                "kind": "field_assembly",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "",
                "template": "{confirmed_summary}",
            }
        else:
            can_copy = False
            copy_blocked_reason = "no_verifiable_senior_opinion_in_window"
            window_str = "、".join(sorted(window_dates)) if window_dates else "出院前一天或出院当天"
            missing_notice = f"核查窗口（{window_str}）内未找到可核验的上级医师出院意见原文，系统严禁代为生成「上级医师同意出院」。"
            warnings.append(missing_notice)
            data_gap_guidance = {
                "proved_facts": [f"已核查窗口：{window_str}"],
                "missing_items": ["核查窗口内可核验的上级医师出院意见（或自动出院请示与风险告知记录）"],
                "verify_locations": ["请核对电子病历系统中的上级医师查房病程、日常病程及出院前签名记录"],
                "coverage_unproven_notice": missing_notice,
            }

    elif rule_id == "LX0609-12-01-01":
        adm = extract_admission_facts(frozen_material)
        if adm.get("chief_complaint"):
            frag = f"主诉：{adm['chief_complaint']}"
            candidates.append(
                _candidate_item(
                    cand_id="feat_cc",
                    label="病史主诉",
                    summary=frag,
                    copy_fragment=frag,
                    selected_by_default=False,
                    source_ref=adm.get("source_ref", ""),
                    source_label="入院记录主诉",
                    record_time=adm.get("record_time", ""),
                )
            )
        if adm.get("present_illness"):
            frag = f"病史要点：{adm['present_illness'][:160]}"
            candidates.append(
                _candidate_item(
                    cand_id="feat_hpi",
                    label="现病史要点",
                    summary=frag,
                    copy_fragment=frag,
                    selected_by_default=False,
                    source_ref=adm.get("source_ref", ""),
                    source_label="入院记录现病史",
                    record_time=adm.get("record_time", ""),
                )
            )
        if adm.get("physical_exam"):
            frag = f"阳性体征：{adm['physical_exam'][:160]}"
            candidates.append(
                _candidate_item(
                    cand_id="feat_pe",
                    label="阳性体征",
                    summary=frag,
                    copy_fragment=frag,
                    selected_by_default=False,
                    source_ref=adm.get("source_ref", ""),
                    source_label="入院记录体格检查",
                    record_time=adm.get("record_time", ""),
                )
            )
        if adm.get("auxiliary_exam"):
            frag = f"辅助检查：{adm['auxiliary_exam'][:160]}"
            candidates.append(
                _candidate_item(
                    cand_id="feat_aux",
                    label="入院辅助检查",
                    summary=frag,
                    copy_fragment=frag,
                    selected_by_default=False,
                    source_ref=adm.get("source_ref", ""),
                    source_label="入院记录辅助检查",
                    record_time=adm.get("record_time", ""),
                )
            )
        for idx, rpt in enumerate(extract_imaging_reports(frozen_material)[:3], start=1):
            frag = f"关键检查（{rpt['item_name'] or '检查'}）：{rpt['conclusion'][:120]}"
            candidates.append(
                _candidate_item(
                    cand_id=f"feat_img_{idx}",
                    label=f"关键检查{idx}：{rpt['item_name'] or '影像报告'}",
                    summary=frag,
                    copy_fragment=frag,
                    selected_by_default=False,
                    source_ref=rpt["source_ref"],
                    source_label=rpt["source_label"],
                    record_time=rpt["report_time"],
                )
            )
        for idx, cand in enumerate(candidates, start=1):
            verified_facts.append(
                _fact_item(
                    key=f"feature_{idx}",
                    label=cand["label"],
                    value=cand["summary"],
                    source_ref=cand["source_ref"],
                    source_label=cand["source_label"],
                    record_time=cand["record_time"],
                )
            )
        if candidates:
            can_copy = True
            selection_mode = "multiple"
            warnings.append("每条病例特点均溯源至原记录，请医师勾选所需条目并结合本次独立临床分析归纳书写，避免机械整段复制。")
            copy_template = {
                "kind": "candidate_join",
                "prefix": "病例特点（请结合独立临床分析完善）：",
                "suffix": "。",
                "separator": "；",
                "base_text": "",
                "template": "",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    return _base_payload(
        enabled=True,
        available=True,
        rule_id=spec.rule_id,
        rule_group=spec.group,
        status="non_compliant",
        reason_code=reason_code,
        mode=spec.mode,
        can_copy=can_copy,
        copy_button_label=spec.copy_button_label,
        copy_blocked_reason=copy_blocked_reason,
        target_location=spec.target_location,
        guidance=spec.default_guidance,
        guidance_action_label=spec.guidance_action_label,
        evidence_links=evidence_links,
        verified_facts=verified_facts,
        candidates=candidates,
        selection_mode=selection_mode,
        comparison_rows=comparison_rows,
        confirm_fields=confirm_fields,
        copy_template=copy_template,
        data_gap_guidance=data_gap_guidance,
        warnings=warnings,
        clipboard_notice=CLIPBOARD_NOTICE if can_copy else "",
        material_source=material_source,
        job_id=job_id,
    )


# ---------------------------------------------------------------------------
# Group C (7 rules, copy_verified_facts)
# ---------------------------------------------------------------------------


def _build_group_c(
    *,
    spec: RemediationCopyRuleSpec,
    item: Mapping[str, Any],
    facts: Mapping[str, Any],
    evidence_links: list[dict[str, Any]],
    frozen_material: Mapping[str, Any] | None,
    material_source: str,
    job_id: str,
) -> dict[str, Any]:
    rule_id = spec.rule_id
    reason_code = clean_text(item.get("reason_code")).lower()
    verified_facts: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    comparison_rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    selection_mode = "none"
    can_copy = False
    copy_blocked_reason = ""
    copy_template: dict[str, Any] | None = None

    if rule_id == "LX0609-04-01-01":
        surgeries = extract_surgery_records(frozen_material)
        adm = extract_admission_facts(frozen_material)
        reports = extract_imaging_reports(frozen_material)
        preop_diag = (surgeries[0]["preop_diagnosis"] if surgeries else "") or adm.get("first_diagnosis") or ""
        planned_surg = surgeries[0]["surgery_name"] if surgeries else ""
        snippet_parts: list[str] = []
        if preop_diag:
            verified_facts.append(_fact_item(key="preop_diag", label="术前诊断", value=preop_diag, source_label="手术/入院资料"))
            snippet_parts.append(f"术前诊断：{preop_diag}")
        if planned_surg:
            verified_facts.append(_fact_item(key="planned_surg", label="拟施手术", value=planned_surg, source_ref=surgeries[0]["source_ref"], source_label="手术资料"))
            snippet_parts.append(f"拟施手术：{planned_surg}")
        for idx, rpt in enumerate(reports[:3], start=1):
            summary = f"{rpt['report_time']} {rpt['item_name']}：{rpt['conclusion'][:100]}".strip()
            verified_facts.append(_fact_item(key=f"preop_exam_{idx}", label=f"已完成检查{idx}", value=summary, source_ref=rpt["source_ref"], source_label=rpt["source_label"], record_time=rpt["report_time"]))
            snippet_parts.append(f"已完成检查：{summary}")
        warnings.append("手术指征、术前风险评估与手术方案须由责任医师亲自确认书写，系统不代写。")
        if snippet_parts:
            can_copy = True
            copy_template = {
                "kind": "static",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "；".join(snippet_parts) + "。（手术指征、风险评估及注意事项由责任医师补充确认）",
                "template": "",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-04-05-03":
        surgeries = extract_surgery_records(frozen_material)
        if surgeries:
            s = surgeries[0]
            parts: list[str] = []
            if s["surgery_name"]:
                verified_facts.append(_fact_item(key="surg_name", label="已实施手术名称", value=s["surgery_name"], source_ref=s["source_ref"], source_label="手术记录"))
                parts.append(f"手术名称：{s['surgery_name']}")
            time_range = " 至 ".join(p for p in (s["begin_time"], s["end_time"]) if p)
            if time_range:
                verified_facts.append(_fact_item(key="surg_time", label="手术时间", value=time_range, source_ref=s["source_ref"], source_label="手术记录"))
                parts.append(f"手术时间：{time_range}")
            if s["process"]:
                verified_facts.append(_fact_item(key="intraop_facts", label="术中事实摘要", value=s["process"][:180], source_ref=s["source_ref"], source_label="手术记录"))
                parts.append(f"术中事实：{s['process'][:160]}")
            warnings.append("术后体格检查、生命体征及当前病情状态须由记录医师据实观察后填写。")
            if parts:
                can_copy = True
                copy_template = {
                    "kind": "static",
                    "prefix": "",
                    "suffix": "",
                    "separator": "；",
                    "base_text": "；".join(parts) + "。（术后查体、病情状态及术后处理计划由记录医师补充）",
                    "template": "",
                }
        if not can_copy:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-04-02-06":
        death_info = extract_authoritative_death_times(frozen_material, facts)
        courses = extract_course_records(frozen_material)
        rescues = table_rows(frozen_material, "rescue_record")
        if death_info["has_conflict"]:
            can_copy = False
            copy_blocked_reason = "conflicting_death_time"
            cands = death_info["candidates"]
            if len(cands) >= 2:
                comparison_rows.append(
                    _comparison_row(
                        field_label="权威死亡时间",
                        left_label=cands[0]["source_label"],
                        left_value=cands[0]["raw_value"],
                        right_label=cands[1]["source_label"],
                        right_value=cands[1]["raw_value"],
                        conflict=True,
                    )
                )
            warnings.append("检测到多来源死亡时间冲突，已禁止复制死亡记录资料片段；请先核实唯一真实临床死亡时间。")
        else:
            sections: list[str] = []
            if courses:
                course_summary = "；".join(f"{c['record_time']} {c['content'][:90]}".strip() for c in courses[-2:])
                verified_facts.append(_fact_item(key="clinical_course", label="诊疗经过参考", value=course_summary, source_label="病程记录"))
                sections.append(f"【诊疗经过参考】{course_summary}")
            if rescues:
                r = rescues[-1]
                r_txt = first_text(r, "rescue_process", "record_content", "result")
                r_time = normalize_timestamp(first_text(r, "rescue_end_time", "rescue_begin_time", "record_time"))
                if r_txt or r_time:
                    rescue_desc = f"{r_time} {r_txt[:140]}".strip()
                    verified_facts.append(_fact_item(key="rescue_facts", label="抢救记录参考", value=rescue_desc, source_ref=row_source_ref(r), source_label="抢救记录", record_time=r_time))
                    sections.append(f"【抢救记录参考】{rescue_desc}")
            if death_info["authoritative_time"]:
                verified_facts.append(_fact_item(key="death_time", label="无冲突权威死亡时间", value=death_info["authoritative_time"], source_label="权威死亡时间来源"))
                sections.append(f"【权威死亡时间】{death_info['authoritative_time']}")
            if sections:
                can_copy = True
                copy_template = {
                    "kind": "static",
                    "prefix": "",
                    "suffix": "",
                    "separator": "\n",
                    "base_text": "\n".join(sections),
                    "template": "",
                }
            else:
                copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-10-02-02":
        transfer = extract_transfer_facts(frozen_material)
        if transfer["has_actual_proof"]:
            parts: list[str] = []
            for label, rows in (("转出记录", transfer["out_records"]), ("转入记录", transfer["in_records"]), ("转科执行记录", transfer["exec_records"])):
                if not rows:
                    continue
                r = rows[0]
                t_time = normalize_timestamp(first_text(r, "transfer_datetime", "transfer_time", "transfer_date", "record_time"))
                from_dept = first_text(r, "from_dept_name", "out_dept_name", "source_dept")
                to_dept = first_text(r, "to_dept_name", "in_dept_name", "target_dept")
                handoff = first_text(r, "transfer_reason", "transfer_treatment_plan", "record_content")[:140]
                desc = "，".join(
                    p
                    for p in (
                        f"转科时间 {t_time}" if t_time else "",
                        f"{from_dept}转入{to_dept}" if (from_dept and to_dept) else (from_dept or to_dept),
                        f"既有交接事实：{handoff}" if handoff else "",
                    )
                    if p
                )
                if desc:
                    verified_facts.append(_fact_item(key=f"transfer_{label}", label=label, value=desc, source_ref=row_source_ref(r), source_label=label, record_time=t_time))
                    parts.append(f"{label}（{desc}）")
            if parts:
                can_copy = True
                copy_template = {
                    "kind": "static",
                    "prefix": "",
                    "suffix": "",
                    "separator": "；",
                    "base_text": "已核实转科资料：" + "；".join(parts) + "。",
                    "template": "",
                }
        elif transfer["orders"]:
            # 仅有转科医嘱时，仅允许引用医嘱信息
            order = transfer["orders"][0]
            o_name = first_text(order, "order_name", "order_content") or "转科医嘱"
            o_time = normalize_timestamp(first_text(order, "order_time", "start_time", "prescribed_datetime"))
            desc = f"转科医嘱：{o_name}" + (f"（医嘱时间 {o_time}）" if o_time else "")
            verified_facts.append(_fact_item(key="transfer_order_only", label="转科医嘱（尚无实际转科证明）", value=desc, source_ref=row_source_ref(order), source_label="转科医嘱", record_time=o_time))
            warnings.append("当前仅有转科医嘱而无实际转科完成证明，复制片段仅引用医嘱信息，请核实是否已实际转科。")
            can_copy = True
            copy_template = {
                "kind": "static",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": f"仅见{desc}，实际转科执行及交接情况请医师核实后据实书写。",
                "template": "",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-10-03-01":
        proc = extract_invasive_procedure_facts(frozen_material)
        if proc["has_execution_proof"]:
            r = proc["execution_records"][0]
            item_name = first_text(r, "procedure_name", "operation_name", "order_name", "item_name") or "有创操作"
            exec_time = normalize_timestamp(first_text(r, "execution_time", "executed_datetime", "performed_time", "procedure_time", "record_time"))
            operator = first_text(r, "operator_name", "executor_name", "physician_name", "doctor_name")
            parts = [
                f"操作项目：{item_name}",
                f"执行时间：{exec_time}" if exec_time else "",
                f"已记载操作者：{operator}" if operator else "",
            ]
            desc = "，".join(p for p in parts if p)
            verified_facts.append(_fact_item(key="proc_exec", label="已核实有创操作执行要素", value=desc, source_ref=row_source_ref(r), source_label="操作执行记录", record_time=exec_time))
            warnings.append("仅提供操作项目、时间与已记载操作者；操作步骤、患者反应及注意事项须由操作医师亲自书写。")
            can_copy = True
            copy_template = {
                "kind": "static",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": f"{desc}。（具体操作经过、患者耐受情况及术后注意事项由操作医师补充）",
                "template": "",
            }
        elif proc["orders"]:
            # 仅有医嘱时严禁生成操作过程或可复制操作文案
            order = proc["orders"][0]
            o_name = first_text(order, "order_name", "order_content") or "有创操作医嘱"
            o_time = normalize_timestamp(first_text(order, "order_time", "start_time"))
            verified_facts.append(_fact_item(key="proc_order_only", label="操作医嘱（无执行证明）", value=f"{o_name}（医嘱时间 {o_time or '未提供'}）", source_ref=row_source_ref(order), source_label="住院医嘱", record_time=o_time))
            can_copy = False
            copy_blocked_reason = "order_only_no_execution_proof"
            warnings.append("当前仅有操作医嘱而无实际执行证明，严禁生成操作过程或操作记录文本；请先核实该有创操作是否已实际实施。")
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-06-04-01":
        timeline = _build_critical_value_timeline(frozen_material, facts, evidence_links)
        verified_facts.extend(timeline["verified_facts"])
        warnings.append("复制的危急值时间线保留原有超时记录事实，不得倒签或掩盖原时限。")
        if timeline["timeline_lines"]:
            can_copy = True
            copy_template = {
                "kind": "static",
                "prefix": "",
                "suffix": "",
                "separator": "；",
                "base_text": "已核实危急值时间线：" + "；".join(timeline["timeline_lines"]) + "。",
                "template": "",
            }
        else:
            copy_blocked_reason = _snapshot_missing_reason(material_source)

    elif rule_id == "LX0609-12-01-02":
        # 并排比较两份高相似病程；优先按 facts/evidence 指定对匹配，否则选取文本重叠度最高的相邻病程对
        courses = [c for c in extract_course_records(frozen_material) if c["source_table"] in {"daily_course_record", "senior_course_record"}]
        earlier = None
        later = None
        if len(courses) >= 2:
            ev_times = {link["record_time"] for link in evidence_links if link.get("record_time")}
            matched_ev = [c for c in courses if c["record_time"] and c["record_time"] in ev_times]
            if len(matched_ev) >= 2:
                earlier, later = matched_ev[0], matched_ev[1]
            else:
                # 在所有相邻对中优先选择同源且字符重叠度最高的一对
                best_pair = (courses[-2], courses[-1])
                best_score = -1.0
                for i in range(len(courses) - 1):
                    c1, c2 = courses[i], courses[i + 1]
                    s1, s2 = set(c1["content"]), set(c2["content"])
                    overlap = len(s1 & s2) / max(len(s1 | s2), 1)
                    same_table_bonus = 0.25 if c1["source_table"] == c2["source_table"] else 0.0
                    score = overlap + same_table_bonus
                    if score > best_score:
                        best_score = score
                        best_pair = (c1, c2)
                earlier, later = best_pair
        if earlier and later:
            comparison_rows.append(
                _comparison_row(
                    field_label="高相似病程正文对比",
                    left_label=f"前次病程（{earlier['record_time'] or earlier['title']}）",
                    left_value=earlier["content"][:220],
                    right_label=f"本次病程（{later['record_time'] or later['title']}）",
                    right_value=later["content"][:220],
                    conflict=True,
                )
            )
            verified_facts.append(_fact_item(key="course_earlier", label="前次病程", value=f"{earlier['record_time']} {earlier['title']}", source_ref=earlier["source_ref"], source_label=earlier["title"], record_time=earlier["record_time"]))
            verified_facts.append(_fact_item(key="course_later", label="本次病程", value=f"{later['record_time']} {later['title']}", source_ref=later["source_ref"], source_label=later["title"], record_time=later["record_time"]))

        t_start = earlier["record_time"] if earlier else ""
        t_end = later["record_time"] if later else ""
        # 查找两份病程之间或之后新增的客观检查/检验/生命体征变化
        new_changes: list[dict[str, Any]] = []
        for idx, rpt in enumerate(extract_imaging_reports(frozen_material), start=1):
            if rpt["report_time"] and t_start and rpt["report_time"] > t_start and (not t_end or rpt["report_time"] <= t_end):
                new_changes.append(
                    {
                        "id": f"new_img_{idx}",
                        "label": f"新增检查报告：{rpt['item_name'] or '检查'}",
                        "frag": f"{rpt['report_time']} 新增检查（{rpt['item_name'] or '检查'}）：{rpt['conclusion'][:120]}",
                        "source_ref": rpt["source_ref"],
                        "source_label": rpt["source_label"],
                        "record_time": rpt["report_time"],
                    }
                )
        for idx, lab in enumerate(table_rows(frozen_material, "labtest_item_report"), start=1):
            ltime = normalize_timestamp(first_text(lab, "report_datetime", "report_time"))
            lname = first_text(lab, "item_name", "test_name")
            lval = first_text(lab, "result_value", "value", "result")
            if ltime and lname and lval and t_start and ltime > t_start and (not t_end or ltime <= t_end):
                new_changes.append(
                    {
                        "id": f"new_lab_{idx}",
                        "label": f"新增检验结果：{lname}",
                        "frag": f"{ltime} 新增检验 {lname}：{lval}",
                        "source_ref": row_source_ref(lab),
                        "source_label": "检验报告",
                        "record_time": ltime,
                    }
                )
        for idx, v in enumerate(table_rows(frozen_material, "vital_signs", "temperature_record"), start=1):
            vtime = normalize_timestamp(first_text(v, "measure_time", "record_time"))
            temp = first_text(v, "temperature", "temp", "value")
            if vtime and temp and t_start and vtime > t_start and (not t_end or vtime <= t_end):
                new_changes.append(
                    {
                        "id": f"new_vital_{idx}",
                        "label": "新增生命体征",
                        "frag": f"{vtime} 体温 {temp}",
                        "source_ref": row_source_ref(v),
                        "source_label": "生命体征",
                        "record_time": vtime,
                    }
                )

        if new_changes:
            can_copy = True
            selection_mode = "multiple"
            for change in new_changes[:6]:
                candidates.append(
                    _candidate_item(
                        cand_id=change["id"],
                        label=change["label"],
                        summary=change["frag"],
                        copy_fragment=change["frag"],
                        selected_by_default=False,
                        source_ref=change["source_ref"],
                        source_label=change["source_label"],
                        record_time=change["record_time"],
                    )
                )
            warnings.append("仅允许复制两份病程之间有明确证据支撑的新增客观变化，禁止自动改写或降重。")
            copy_template = {
                "kind": "candidate_join",
                "prefix": "新增客观病情/检查变化：",
                "suffix": "。（请医师结合当日查房重新评估并独立书写）",
                "separator": "；",
                "base_text": "",
                "template": "",
            }
        else:
            can_copy = False
            copy_blocked_reason = "no_new_evidence_backed_changes"
            warnings.append("两份病程期间未检出有证据支撑的新增检查或体征变化；系统严禁自动改写或降重，请医师重新评估患者后独立书写病程。")

    return _base_payload(
        enabled=True,
        available=True,
        rule_id=spec.rule_id,
        rule_group=spec.group,
        status="non_compliant",
        reason_code=reason_code,
        mode=spec.mode,
        can_copy=can_copy,
        copy_button_label=spec.copy_button_label,
        copy_blocked_reason=copy_blocked_reason,
        target_location=spec.target_location,
        guidance=spec.default_guidance,
        guidance_action_label=spec.guidance_action_label,
        evidence_links=evidence_links,
        verified_facts=verified_facts,
        candidates=candidates,
        selection_mode=selection_mode,
        comparison_rows=comparison_rows,
        confirm_fields=[],
        copy_template=copy_template,
        warnings=warnings,
        snippet_only_notice=spec.snippet_only_notice,
        clipboard_notice=CLIPBOARD_NOTICE if can_copy else "",
        material_source=material_source,
        job_id=job_id,
    )


# ---------------------------------------------------------------------------
# Group D (16 rules, guidance_only, NO copy button)
# ---------------------------------------------------------------------------


def _build_group_d(
    *,
    spec: RemediationCopyRuleSpec,
    item: Mapping[str, Any],
    facts: Mapping[str, Any],
    evidence_links: list[dict[str, Any]],
    frozen_material: Mapping[str, Any] | None,
    material_source: str,
    job_id: str,
) -> dict[str, Any]:
    rule_id = spec.rule_id
    reason_code = clean_text(item.get("reason_code")).lower()
    verified_facts: list[dict[str, Any]] = []
    warnings: list[str] = []

    if spec.subcategory == "timeliness":
        # 6 timeliness rules: anchor time, completion time, actual interval, source
        for key, label in (
            ("admission_time", "锚点时间（入院时间）"),
            ("surgery_end_time", "锚点时间（手术结束时间）"),
            ("rescue_end_time", "锚点时间（抢救结束时间）"),
            ("discharge_time", "锚点时间（出院时间）"),
            ("death_time", "锚点时间（死亡时间）"),
            ("death_datetime", "锚点时间（死亡时间）"),
            ("anchor_time", "锚点时间"),
            ("record_time", "文书完成时间"),
            ("completion_time", "文书完成时间"),
            ("document_time", "文书完成时间"),
            ("actual_interval_hours", "实际时间间隔（小时）"),
            ("interval_hours", "实际时间间隔（小时）"),
            ("elapsed_seconds", "实际时间间隔（秒）"),
            ("threshold_hours", "规则时限要求（小时）"),
            ("anchor_time_source", "锚点时间来源"),
            ("completion_time_source", "完成时间来源"),
        ):
            val = facts.get(key)
            if val not in (None, "", []):
                verified_facts.append(_fact_item(key=key, label=label, value=str(val), source_label="时限核对事实"))
        warnings.append("本规则属于时限核查类，仅提供时间依据核对指引，不提供代写复制，严禁倒签时间。")

    elif spec.subcategory == "rounds":
        # 5 rounds rules: missing gap dates & found documents
        for key, label in (
            ("missing_dates", "查房缺失日期"),
            ("gap_dates", "缺失日期"),
            ("interval_start_time", "超限间隔起始时间"),
            ("interval_end_time", "超限间隔截止时间"),
            ("interval_hours", "实际间隔（小时）"),
            ("recorded_dates", "已检出病程日期"),
            ("record_count", "已检出病程份数"),
        ):
            val = facts.get(key)
            if val not in (None, "", []):
                text = "、".join(str(v) for v in val) if isinstance(val, list) else str(val)
                verified_facts.append(_fact_item(key=key, label=label, value=text, source_label="查房核对事实"))
        if not verified_facts and frozen_material is not None:
            courses = extract_course_records(frozen_material)
            if courses:
                dates = list(dict.fromkeys(c["record_time"][:10] for c in courses if c["record_time"]))
                verified_facts.append(_fact_item(key="found_course_dates", label="已检出病程文书日期", value="、".join(dates[:12]) or f"共 {len(courses)} 份", source_label="病程记录"))
        warnings.append("本规则属于查房频次与连续性核查，仅展示缺失时段与已有文书，不提供查房记录代写复制。")

    elif spec.subcategory == "doc_window_timeliness":
        # 5 doc/window timeliness rules: missing doc, time window, existing records
        for key, label in (
            ("death_time", "死亡时间"),
            ("deadline_time", "时限截止时间"),
            ("discharge_date", "出院日期"),
            ("checked_dates", "核查日期窗口"),
            ("change_time", "经治医师变更时间"),
            ("transfer_order_time", "转科医嘱时间"),
            ("transfer_out_time", "转出记录时间"),
            ("transfer_in_time", "转入记录时间"),
            ("threshold_hours", "窗口时限（小时）"),
            ("stay_days", "住院天数"),
            ("missing_cycles", "缺失周期"),
            ("discussion_count", "已检出讨论记录份数"),
            ("transfer_out_count", "已检出转出记录份数"),
            ("transfer_in_count", "已检出转入记录份数"),
        ):
            val = facts.get(key)
            if val not in (None, "", []):
                text = "、".join(str(v) for v in val) if isinstance(val, list) else str(val)
                verified_facts.append(_fact_item(key=key, label=label, value=text, source_label="文书窗口核对事实"))
        if rule_id == "LX0609-10-02-01":
            warnings.append("本规则仅核对转科24小时完成时限，不提供复制按钮；转科已核实资料片段请前往 LX0609-10-02-02 查看。")
        else:
            warnings.append("本规则仅提供缺失文书、时间窗口及既有记录核对指引，不提供代写复制。")

    elif spec.subcategory == "antimicrobial_prerequisite":
        # 2 antimicrobial prerequisite rules: entry to exam/submission or specialist consultation proof
        for key, label in (
            ("antimicrobials", "触发抗菌药物"),
            ("key_antimicrobials", "重点抗菌药物"),
            ("special_antimicrobials", "特殊级抗菌药物"),
            ("start_time", "抗菌药物启用时间"),
            ("first_order_time", "首次用药时间"),
        ):
            val = facts.get(key)
            if val not in (None, "", []):
                text = "、".join(str(v) for v in val) if isinstance(val, list) else str(val)
                verified_facts.append(_fact_item(key=key, label=label, value=text, source_label="抗菌药物前置核对"))
        if rule_id == "LX0609-05-01-04":
            verified_facts.append(
                _fact_item(
                    key="prereq_entry",
                    label="原始证明核查入口",
                    value="请通过「查看依据」核对重点抗菌药物使用前的病原学培养/药敏送检申请单及检验报告记录",
                    source_label="病原学送检核查",
                )
            )
        else:
            verified_facts.append(
                _fact_item(
                    key="prereq_entry",
                    label="原始证明核查入口",
                    value="请通过「查看依据」核对特殊级抗菌药物使用前的专家会诊记录或高级职称查房原始证明",
                    source_label="专家会诊/查房核查",
                )
            )
        warnings.append("本规则属于用药前前置证明核查，不提供补写复制文案，请直接核对原始检验或会诊证明。")

    elif spec.subcategory == "report_completeness":
        for key, label in (
            ("panel", "检验项目类别"),
            ("stay_hours", "住院时长（小时）"),
            ("missing_items", "缺失项目"),
            ("missing_reports", "缺失报告"),
            ("missing_events", "缺失报告事件"),
        ):
            val = facts.get(key)
            if val not in (None, "", []):
                text = "、".join(str(v) for v in val) if isinstance(val, list) else str(val)
                verified_facts.append(_fact_item(key=key, label=label, value=text, source_label="报告完整性核对"))
        warnings.append("本规则属于检查检验报告完整性核查，仅提供原始报告归档核对指引，不提供代写复制。")

    elif spec.subcategory == "document_content_completeness":
        for key, label in (
            ("source_label", "目标文书"),
            ("missing_fields", "缺失要素"),
            ("unknown_fields", "待核实要素"),
        ):
            val = facts.get(key)
            if val not in (None, "", []):
                text = "、".join(str(v) for v in val) if isinstance(val, list) else str(val)
                verified_facts.append(_fact_item(key=key, label=label, value=text, source_label="文书内容完整性核对"))
        checks = facts.get("checks")
        if isinstance(checks, list):
            missing_check_fields = list(
                dict.fromkeys(
                    str(c.get("field"))
                    for c in checks
                    if isinstance(c, Mapping) and c.get("state") == "missing" and c.get("field")
                )
            )
            if missing_check_fields:
                verified_facts.append(
                    _fact_item(
                        key="missing_course_fields",
                        label="诊疗经过缺失项",
                        value="、".join(missing_check_fields),
                        source_label="出院记录诊疗经过",
                    )
                )
        events = facts.get("events")
        if isinstance(events, list):
            missing_event_kinds = list(
                dict.fromkeys(
                    str(e.get("kind"))
                    for e in events
                    if isinstance(e, Mapping)
                    and any(
                        isinstance(m, Mapping) and m.get("state") == "missing"
                        for m in (e.get("matches") or [])
                    )
                    and e.get("kind")
                )
            )
            if missing_event_kinds:
                verified_facts.append(
                    _fact_item(
                        key="missing_major_events",
                        label="未体现的重要住院事件类别",
                        value="、".join(missing_event_kinds),
                        source_label="住院事件核对",
                    )
                )
        warnings.append("本规则属于文书内容完整性核查，仅展示缺失要素指引，请按实际临床事实补充，不提供代写复制。")

    elif spec.subcategory == "surgery_document_presence":
        failure_labels = {
            "surgery_document_missing": "缺少对应手术安全核查表",
            "surgery_document_blank": "手术安全核查表正文为空",
            "anesthesia_record_missing": "缺少对应麻醉记录单",
            "preop_discussion_missing": "缺少对应术前讨论记录",
            "surgeon_not_in_preop_discussion": "术前讨论记录未见术者参加",
        }
        target_labels = {
            "surgery_safecheck_record": "手术安全核查表",
            "anesthesia_record": "麻醉记录单",
            "presurg_discussion": "术前讨论记录",
        }
        failure_kind = clean_text(facts.get("failure_kind"))
        if failure_kind in failure_labels:
            verified_facts.append(
                _fact_item(
                    key="failure_kind",
                    label="核查发现",
                    value=failure_labels[failure_kind],
                    source_label="手术文书核查",
                )
            )
        target_doc = clean_text(facts.get("target_document"))
        if target_doc in target_labels:
            verified_facts.append(
                _fact_item(
                    key="target_document",
                    label="核查目标文书",
                    value=target_labels[target_doc],
                    source_label="手术文书核查",
                )
            )
        checked_sources = facts.get("checked_sources")
        if isinstance(checked_sources, list):
            source_labels = [target_labels[s] for s in checked_sources if isinstance(s, str) and s in target_labels]
            if source_labels:
                verified_facts.append(
                    _fact_item(
                        key="checked_sources",
                        label="已核对文书来源",
                        value="、".join(dict.fromkeys(source_labels)),
                        source_label="手术文书核查",
                    )
                )
        if facts.get("discussion_state") == "present" and facts.get("surgeon_participation_state") == "absent":
            verified_facts.append(
                _fact_item(
                    key="surgeon_participation_state",
                    label="术者参会核对",
                    value="已检出术前讨论记录，但参会人员或主持人中未见术者",
                    source_label="术前讨论核查",
                )
            )
        warnings.append("本规则属于手术及麻醉核心文书存在性与参会核查，仅提供归档与核对指引，不提供代写复制。")

    if not verified_facts and evidence_links:
        for idx, link in enumerate(evidence_links[:4], start=1):
            verified_facts.append(
                _fact_item(
                    key=f"ev_fact_{idx}",
                    label=link["source_label"],
                    value=link["excerpt"] or link["record_time"] or "见关联文书",
                    source_ref=link["source_ref"],
                    source_label=link["source_label"],
                    record_time=link["record_time"],
                )
            )

    return _base_payload(
        enabled=True,
        available=True,
        rule_id=spec.rule_id,
        rule_group=spec.group,
        status="non_compliant",
        reason_code=reason_code,
        mode="guidance_only",
        can_copy=False,
        copy_button_label="",
        copy_blocked_reason="guidance_only_rule",
        target_location=spec.target_location,
        guidance=spec.default_guidance,
        guidance_action_label=spec.guidance_action_label,
        evidence_links=evidence_links,
        verified_facts=verified_facts,
        candidates=[],
        selection_mode="none",
        comparison_rows=[],
        confirm_fields=[],
        copy_template=None,
        warnings=warnings,
        clipboard_notice="",
        material_source=material_source,
        job_id=job_id,
    )


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


def build_remediation_copy_payload(
    *,
    item: Mapping[str, Any],
    frozen_material: Mapping[str, Any] | None = None,
    material_source: str = "saved_result_only",
    job_id: str = "",
    can_read_underlying_material: bool = True,
) -> dict[str, Any]:
    """按状态优先与52条规则白名单构造只读修改建议与一键复制载荷。"""

    rule_id = clean_text(item.get("rule_id") or item.get("rule_code")).upper()
    status = _normalize_status(item)
    reason_code = clean_text(item.get("reason_code")).lower()
    spec = get_remediation_copy_rule_spec(rule_id)

    if spec is None:
        return _base_payload(
            enabled=True,
            available=False,
            reason="rule_not_supported",
            rule_id=rule_id,
            status=status,
            reason_code=reason_code,
            mode="none",
            can_copy=False,
            material_source="none",
            job_id=clean_text(job_id),
        )

    evidence_links = _extract_evidence_links(item) if can_read_underlying_material else []

    # 1. 状态优先于规则白名单
    if status == "data_gap":
        return _build_data_gap_payload(
            spec=spec,
            item=item,
            evidence_links=evidence_links,
            material_source=material_source,
            job_id=clean_text(job_id),
        )

    if status in _NON_COPY_TERMINAL_STATUSES or status != "non_compliant":
        return _build_non_actionable_status_payload(
            spec=spec,
            status=status or "unknown",
            reason_code=reason_code,
            evidence_links=evidence_links,
            material_source=material_source,
            job_id=clean_text(job_id),
        )

    # 2. 底层材料读权限降级保护：无权读底层材料时绝不泄露原始正文，降级为依据型指引
    if not can_read_underlying_material:
        return _base_payload(
            enabled=True,
            available=True,
            rule_id=spec.rule_id,
            rule_group=spec.group,
            status="non_compliant",
            reason_code=reason_code,
            mode="guidance_only",
            can_copy=False,
            copy_button_label="",
            copy_blocked_reason="material_read_unauthorized",
            target_location=spec.target_location,
            guidance=spec.default_guidance,
            guidance_action_label=spec.guidance_action_label,
            evidence_links=[],
            verified_facts=[],
            warnings=["当前账号无权读取该病历底层材料，已降级为修改建议指引，不提供病历内容复制。"],
            material_source="none",
            job_id=clean_text(job_id),
        )

    facts = item.get("customer_display_facts")
    safe_facts: Mapping[str, Any] = facts if isinstance(facts, Mapping) else {}

    # 3. 按 A / B / C / D 分组生成受控载荷
    if spec.group == "A":
        return _build_group_a(
            spec=spec,
            item=item,
            facts=safe_facts,
            evidence_links=evidence_links,
            frozen_material=frozen_material,
            material_source=material_source,
            job_id=clean_text(job_id),
        )
    if spec.group == "B":
        return _build_group_b(
            spec=spec,
            item=item,
            facts=safe_facts,
            evidence_links=evidence_links,
            frozen_material=frozen_material,
            material_source=material_source,
            job_id=clean_text(job_id),
        )
    if spec.group == "C":
        return _build_group_c(
            spec=spec,
            item=item,
            facts=safe_facts,
            evidence_links=evidence_links,
            frozen_material=frozen_material,
            material_source=material_source,
            job_id=clean_text(job_id),
        )
    return _build_group_d(
        spec=spec,
        item=item,
        facts=safe_facts,
        evidence_links=evidence_links,
        frozen_material=frozen_material,
        material_source=material_source,
        job_id=clean_text(job_id),
    )
