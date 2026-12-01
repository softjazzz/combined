"""从结构化带药明细或模型逐药核验结果生成客户可核对的逐药缺项与待核项。

本模块严禁从药名向后扫描正文猜数字/单位，也不得借用包装规格、邻药单位或处方剂量补全出院记录。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .discharge_medication_extraction import DoseAssessment, is_packaging_only
from .shared import _clean


REQUIRED_GROUPS = (
    ("drug_name", "generic_name", "name"),
    ("dose", "single_dose"),
    ("route", "drug_apply_method"),
    ("duration", "usage_time", "frequency"),
)

# 结构化字段中的纯数值缺单位与可识别单位错拼判定（仅看该条目自身字段，不扫正文）。
_NUMBER = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_TYPO = r"(?:mng|mmg|mgg)"
_BAD_AMOUNT = re.compile(
    rf"(?:每次|单次|一次|(?:用药)?剂量[：:]?|用量[：:]?)?\s*{_NUMBER}\s*(?P<typo>{_TYPO})?",
    re.I,
)


def _display_quote(text: str | None, *, fallback: str, maximum: int = 240) -> str:
    candidate = (text or "").strip()
    if candidate:
        candidate = re.sub(r"[\r\n]+", " ", candidate).strip()
    if not candidate:
        candidate = re.sub(r"[\r\n]+", " ", fallback).strip()
    return candidate[:maximum].rstrip()


def _structured_dose_detail(
    name: str,
    dose: str,
    separate_unit: str,
) -> tuple[str, str, str]:
    """仅依据结构化条目自身的剂量与单位字段分类，返回 (reason, quote, dose_quote)。"""
    if not dose:
        return "missing", name, ""
    written = f"{dose} {separate_unit}" if separate_unit else dose
    if is_packaging_only(dose) or (separate_unit and is_packaging_only(written)):
        return "missing", f"{name} {written}".strip(), ""
    raw = _BAD_AMOUNT.fullmatch(dose)
    if raw is None:
        return "", dose, ""
    if raw.group("typo"):
        return "unit_suspect", dose, dose
    if separate_unit:
        if re.fullmatch(_TYPO, separate_unit, re.I):
            return "unit_suspect", separate_unit, separate_unit
        return "", f"{dose} {separate_unit}".strip(), ""
    return "unit_missing", dose, dose


def medication_assessment(
    medications: Sequence[Mapping[str, Any]],
    *,
    assertions: Sequence[Mapping[str, str]] = (),
    dose_details: Sequence[DoseAssessment] = (),
    pending_reasons: Sequence[Mapping[str, str]] = (),
) -> tuple[list[str], list[dict[str, str]], list[dict[str, str]]]:
    """返回 (confirmed_missing_fields, medication_issues, pending_medications)。"""
    missing: set[str] = set()
    issues: list[dict[str, str]] = []
    pending: list[dict[str, str]] = []

    use_llm_details = bool(dose_details) and len(dose_details) == len(medications)

    for index, item in enumerate(medications):
        values = {}
        for field, *aliases in REQUIRED_GROUPS:
            values[field] = next(
                (v for k in (field, *aliases) if (v := _clean(item.get(k)))),
                "",
            )
        name = values["drug_name"]
        safe_name = re.sub(r"[\r\n]+", " ", name).strip()
        if assertions:
            states = assertions[index]
            if states.get("drug_name") != "present":
                continue

        can_emit_detail = bool(safe_name) and len(safe_name) <= 160
        item_pending_reasons = pending_reasons[index] if index < len(pending_reasons) else {}
        fields: set[str] = set()
        item_issues: list[dict[str, str]] = []
        item_pending: list[dict[str, str]] = []
        context_quote = safe_name if can_emit_detail else ""

        if not assertions and not safe_name:
            fields.add("drug_name")

        if use_llm_details:
            assessment = dose_details[index]
            if can_emit_detail and assessment.judgement != "unverified" and assessment.evidence_quote:
                context_quote = _display_quote(assessment.evidence_quote, fallback=safe_name)
            if assessment.judgement == "complete":
                pass
            elif assessment.judgement == "missing":
                fields.add("dose")
                if can_emit_detail:
                    item_issues.append(
                        {
                            "drug_name": safe_name,
                            "field": "dose",
                            "reason": "missing",
                            "quote": _display_quote(assessment.evidence_quote, fallback=safe_name),
                        }
                    )
            elif assessment.judgement in {"unit_missing", "unit_suspect"}:
                fields.add("dose")
                if can_emit_detail:
                    issue_row: dict[str, str] = {
                        "drug_name": safe_name,
                        "field": "dose",
                        "reason": assessment.judgement,
                        "quote": _display_quote(
                            assessment.evidence_quote or assessment.quote,
                            fallback=safe_name,
                        ),
                    }
                    if assessment.quote:
                        safe_dose_quote = _display_quote(assessment.quote, fallback="", maximum=80)
                        if safe_dose_quote:
                            issue_row["dose_quote"] = safe_dose_quote
                    item_issues.append(issue_row)
            elif assessment.judgement == "ambiguous":
                if can_emit_detail:
                    pending_row: dict[str, str] = {
                        "drug_name": safe_name,
                        "field": "dose",
                        "reason": "ambiguous",
                        "quote": _display_quote(assessment.evidence_quote, fallback=safe_name),
                    }
                    if assessment.quote:
                        safe_clue = _display_quote(assessment.quote, fallback="", maximum=80)
                        if safe_clue:
                            pending_row["dose_clue"] = safe_clue
                    item_pending.append(pending_row)
            else:  # unverified
                if can_emit_detail:
                    item_pending.append(
                        {
                            "drug_name": safe_name,
                            "field": "dose",
                            "reason": "unverified",
                            "quote": safe_name,
                        }
                    )

            states = assertions[index] if index < len(assertions) else {}
            for key in ("duration", "route"):
                state = states.get(key)
                if state == "missing":
                    fields.add(key)
                    if can_emit_detail:
                        item_issues.append(
                            {
                                "drug_name": safe_name,
                                "field": key,
                                "reason": "missing",
                                "quote": context_quote,
                            }
                        )
                elif state == "uncertain" and can_emit_detail:
                    reason = item_pending_reasons.get(key, "ambiguous")
                    if reason not in {"ambiguous", "unverified"}:
                        reason = "ambiguous"
                    item_pending.append(
                        {
                            "drug_name": safe_name,
                            "field": key,
                            "reason": reason,
                            "quote": safe_name if reason == "unverified" else context_quote,
                        }
                    )
        else:
            # 结构化路径：直接读取该条目自身字段，不做正文二次前向推断。
            separate_unit = _clean(item.get("single_dose_unit") or item.get("dose_unit"))
            dose_reason, dose_quote_text, raw_dose_quote = _structured_dose_detail(
                safe_name, values["dose"], separate_unit
            )
            if assertions:
                states = assertions[index]
                if states.get("dose") == "uncertain":
                    if can_emit_detail:
                        reason = item_pending_reasons.get("dose", "ambiguous")
                        if reason not in {"ambiguous", "unverified"}:
                            reason = "ambiguous"
                        item_pending.append(
                            {
                                "drug_name": safe_name,
                                "field": "dose",
                                "reason": reason,
                                "quote": safe_name,
                            }
                        )
                elif states.get("dose") == "missing" or dose_reason:
                    fields.add("dose")
                    if can_emit_detail:
                        issue_row = {
                            "drug_name": safe_name,
                            "field": "dose",
                            "reason": dose_reason or "missing",
                            "quote": _display_quote(dose_quote_text, fallback=safe_name),
                        }
                        if raw_dose_quote and dose_reason in {"unit_missing", "unit_suspect"}:
                            issue_row["dose_quote"] = _display_quote(raw_dose_quote, fallback="", maximum=80)
                        item_issues.append(issue_row)
                for key in ("duration", "route"):
                    if states.get(key) == "missing":
                        fields.add(key)
                        if can_emit_detail:
                            item_issues.append(
                                {
                                    "drug_name": safe_name,
                                    "field": key,
                                    "reason": "missing",
                                    "quote": safe_name,
                                }
                            )
                    elif states.get(key) == "uncertain" and can_emit_detail:
                        reason = item_pending_reasons.get(key, "ambiguous")
                        if reason not in {"ambiguous", "unverified"}:
                            reason = "ambiguous"
                        item_pending.append(
                            {
                                "drug_name": safe_name,
                                "field": key,
                                "reason": reason,
                                "quote": safe_name,
                            }
                        )
            else:
                if dose_reason:
                    fields.add("dose")
                    if can_emit_detail:
                        issue_row = {
                            "drug_name": safe_name,
                            "field": "dose",
                            "reason": dose_reason,
                            "quote": _display_quote(dose_quote_text, fallback=safe_name),
                        }
                        if raw_dose_quote and dose_reason in {"unit_missing", "unit_suspect"}:
                            issue_row["dose_quote"] = _display_quote(raw_dose_quote, fallback="", maximum=80)
                        item_issues.append(issue_row)
                for key in ("duration", "route"):
                    if not values[key]:
                        fields.add(key)
                        if can_emit_detail:
                            item_issues.append(
                                {
                                    "drug_name": safe_name,
                                    "field": key,
                                    "reason": "missing",
                                    "quote": safe_name,
                                }
                            )

        missing.update(fields)
        if can_emit_detail:
            issues.extend(sorted(item_issues, key=lambda row: row["field"]))
            pending.extend(item_pending)

    return sorted(missing), issues, pending


def medication_gaps(
    medications: Sequence[Mapping[str, Any]],
    *,
    order_text: str = "",  # 保留形参兼容旧调用方，但严禁再扫描 order_text 做二次推断
    assertions: Sequence[Mapping[str, str]] = (),
    dose_details: Sequence[DoseAssessment] = (),
) -> tuple[list[str], list[dict[str, str]]]:
    del order_text
    missing, issues, _pending = medication_assessment(
        medications,
        assertions=assertions,
        dose_details=dose_details,
    )
    return missing, issues
