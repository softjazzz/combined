"""任务执行失败分流与检查检验模型计数，不判定临床语义。"""

from functools import lru_cache
import re
from typing import Any, Dict, FrozenSet, Mapping, Optional

from ..qc_execution_errors import safe_failure_projection
from .canonical_result_store import (
    canonical_envelope_items_are_consistent,
    sanitize_canonical_facts,
    validated_customer_explanation,
)

_LUXIAN_EXECUTION_FAILURE_STATUSES = frozenset(
    {"technical_error", "uncertain", "evaluation_unknown", "model_failure"}
)
_DELIVERY_CONTRACT_REASON_CODES = frozenset(
    {"customer_result_contract_violation", "model_invalid_output", "decision_contract_violation"}
)
_ALLOWED_DELIVERY_FAILURE_KINDS = frozenset(
    {
        "display_facts_contract_violation",
        "evidence_location_contract_violation",
        "explanation_contract_unsatisfied",
        "published_contract_violation",
        "finalizer_contract_exception",
    }
)
_ALLOWED_ORIGINAL_STATUSES = frozenset(
    {
        "compliant",
        "non_compliant",
        "not_applicable",
        "data_gap",
        "technical_error",
        "uncertain",
        "not_executed",
        "ai_suggested_non_compliant",
        "ai_suggested_compliant",
        "evaluation_unknown",
    }
)
_SAFE_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?$")
_MAX_DIAGNOSTIC_COUNT = 1000
_MAX_DIAGNOSTIC_EVIDENCE_ITEMS = 32
_MAX_DIAGNOSTIC_POSITIONS = 16


@lru_cache(maxsize=1)
def _allowed_original_reason_codes() -> FrozenSet[str]:
    """复用 LX0609 受控原因码注册表，拒绝任意符合正则格式的伪造标识。"""
    from ..luxian_0609.decision_model import ALLOWED_REASON_CODES_BY_FINAL_STATE

    codes = set(_DELIVERY_CONTRACT_REASON_CODES)
    for group in ALLOWED_REASON_CODES_BY_FINAL_STATE.values():
        for code in group:
            normalized = str(code or "").strip().lower()
            if normalized:
                codes.add(normalized)
    return frozenset(codes)


@lru_cache(maxsize=1)
def _allowed_diagnostic_source_identifiers() -> FrozenSet[str]:
    """复用 LX0609 合法来源键与临床表集合，拒绝伪标识与未知来源名。"""
    from ..luxian_0609 import canonical_result_finalizer, source_evidence_reader, source_registry

    identifiers: set[str] = set()
    for entry in (
        *source_registry._HISTORICAL_SOURCE_ENTRIES,
        *source_registry._INTERNAL_SOURCE_ENTRIES,
    ):
        for key in getattr(entry, "source_keys", ()) or ():
            cleaned = str(key or "").strip().lower()
            if cleaned:
                identifiers.add(cleaned)
        for attr in ("table_name", "physical_table", "source_type"):
            val = getattr(entry, attr, None)
            if val:
                cleaned = str(val).strip().lower()
                if cleaned:
                    identifiers.add(cleaned)
    for key in (
        *source_evidence_reader._SNAPSHOT_SOURCE_FIELDS.keys(),
        *source_evidence_reader._NATIVE_SOURCE_FIELDS.keys(),
        *source_evidence_reader._RUNTIME_CAPTURE_SOURCE_KEYS,
        *canonical_result_finalizer._CUSTOMER_SOURCE_LABELS.keys(),
    ):
        cleaned = str(key or "").strip().lower()
        if cleaned:
            identifiers.add(cleaned)
    return frozenset(identifiers)
_LUXIAN_MODEL_EXECUTION_COUNT_KEYS = (
    "requested_rule_count",
    "first_success_rule_count",
    "retried_rule_count",
    "recovered_rule_count",
    "failed_rule_count",
)


def _normalize_luxian_model_execution_stats(value: Any) -> Optional[Dict[str, int]]:
    """只接受检查检验族的计数；任务层统一按病例累加并重算比率。"""

    if not isinstance(value, dict):
        return None
    scope = str(value.get("scope") or "").strip().lower()
    if scope and scope != "exam_lab":
        return None
    normalized: Dict[str, int] = {}
    for key in _LUXIAN_MODEL_EXECUTION_COUNT_KEYS:
        raw = value.get(key)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return None
        normalized[key] = raw
    if (
        normalized["first_success_rule_count"] + normalized["retried_rule_count"] > normalized["requested_rule_count"]
        or normalized["recovered_rule_count"] > normalized["retried_rule_count"]
        or normalized["first_success_rule_count"] + normalized["recovered_rule_count"] + normalized["failed_rule_count"] != normalized["requested_rule_count"]
    ):
        return None
    return normalized


def _merge_luxian_model_execution_stats(
    current: Optional[Dict[str, int]],
    incoming: Optional[Dict[str, int]],
) -> Optional[Dict[str, int]]:
    if incoming is None:
        return current
    merged = dict(current or {key: 0 for key in _LUXIAN_MODEL_EXECUTION_COUNT_KEYS})
    for key in _LUXIAN_MODEL_EXECUTION_COUNT_KEYS:
        merged[key] = int(merged.get(key) or 0) + int(incoming.get(key) or 0)
    return merged


def _extract_luxian_model_execution_stats(value: Any) -> Optional[Dict[str, int]]:
    """读取执行入口已有的统计字段，不从规则结果重复累加。"""

    if not isinstance(value, dict):
        return None
    return _normalize_luxian_model_execution_stats(value.get("model_execution_stats"))


def _is_luxian_execution_failure(
    *,
    raw_status: str,
    eval_item: Dict[str, Any],
    metadata: Dict[str, Any],
) -> bool:
    """将不可交付的正式结果留在失败集合，避免后续层伪装为资料缺口或合规。"""

    status_candidates = {
        str(raw_status or "").strip().lower(),
        str(eval_item.get("status") or "").strip().lower(),
        str(eval_item.get("result_status") or "").strip().lower(),
        str(eval_item.get("display_status") or "").strip().lower(),
    }
    if status_candidates & _LUXIAN_EXECUTION_FAILURE_STATUSES:
        return True
    if metadata.get("technical_error_internal") is True:
        return True
    return metadata.get("result_fallback") == "missing_customer_result"


def _safe_luxian_failure_reason_code(
    eval_item: Dict[str, Any],
    metadata: Dict[str, Any],
) -> str:
    for source in (eval_item, metadata):
        value = str(source.get("reason_code") or "").strip().lower()
        if re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", value) and len(value) <= 64:
            return value
    return "execution_failed"


def _safe_preserved_060103_failure_details(
    *,
    rule_id: str,
    failure_status: str,
    item: Mapping[str, Any],
) -> Dict[str, Any]:
    """为 LX0609-06-01-03 技术错误安全保留已校验脱敏的客户展示事实与读到的报告说明。"""
    normalized_rule_id = str(rule_id or "").strip().upper()
    normalized_status = str(failure_status or "").strip().lower()
    if normalized_rule_id != "LX0609-06-01-03":
        return {}
    if normalized_status and normalized_status != "technical_error":
        return {}
    raw_facts = item.get("customer_display_facts") or item.get("display_facts")
    if not isinstance(raw_facts, Mapping):
        return {}
    from ..luxian_0609.exam_lab_result_mapping import (
        exam_lab_customer_fact_status_is_valid,
    )
    from ..luxian_0609.handbook_exam_lab import safe_handbook_display_facts

    sanitized_facts = sanitize_canonical_facts(dict(raw_facts))
    safe_facts = safe_handbook_display_facts("LX0609-06-01-03", sanitized_facts)
    if safe_facts is None or not exam_lab_customer_fact_status_is_valid(
        rule_id="LX0609-06-01-03",
        status="technical_error",
        safe_facts=safe_facts,
    ):
        return {}
    preserved: Dict[str, Any] = {"customer_display_facts": safe_facts}
    # 技术失败只能公开已校验报告事实对应的受控文案，任意异常文本不能从 findings 绕过。
    from ..luxian_0609.customer_renderer import handbook_customer_message

    rendered = handbook_customer_message(
        rule_id=normalized_rule_id, status="technical_error", facts=safe_facts
    )
    if rendered:
        preserved["findings"] = rendered[0][:2000]
    return preserved


def sanitize_delivery_contract_diagnostics(raw: Any) -> Optional[Dict[str, Any]]:
    """严格白名单校验交付合同失败诊断摘要，不透传原文、患者标识、原始坐标或自由文本。"""

    if not isinstance(raw, Mapping):
        return None
    failure_kind = raw.get("failure_kind")
    if not isinstance(failure_kind, str) or failure_kind.strip() not in _ALLOWED_DELIVERY_FAILURE_KINDS:
        return None
    original_status = raw.get("original_status")
    if not isinstance(original_status, str) or original_status.strip().lower() not in _ALLOWED_ORIGINAL_STATUSES:
        return None
    original_reason_code = raw.get("original_reason_code", "")
    if not isinstance(original_reason_code, str):
        return None
    normalized_reason = original_reason_code.strip().lower()
    if normalized_reason and normalized_reason not in _allowed_original_reason_codes():
        return None
    evidence_count = raw.get("original_evidence_count")
    if type(evidence_count) is not int or not (0 <= evidence_count <= _MAX_DIAGNOSTIC_COUNT):
        return None
    fact_ref_count = raw.get("original_fact_ref_count")
    if type(fact_ref_count) is not int or not (0 <= fact_ref_count <= _MAX_DIAGNOSTIC_COUNT):
        return None
    raw_evidence = raw.get("original_evidence")
    if not isinstance(raw_evidence, list) or len(raw_evidence) > _MAX_DIAGNOSTIC_EVIDENCE_ITEMS:
        return None

    allowed_sources = _allowed_diagnostic_source_identifiers()
    safe_evidence: list[Dict[str, Any]] = []
    for entry in raw_evidence:
        if not isinstance(entry, Mapping):
            return None
        descriptor: Dict[str, Any] = {}
        for field_name in ("source_type", "source_table", "source_key"):
            if field_name in entry and entry[field_name] is not None:
                val = entry[field_name]
                if not isinstance(val, str):
                    return None
                cleaned = val.strip().lower()
                if not cleaned or cleaned not in allowed_sources:
                    return None
                descriptor[field_name] = cleaned
        if "record_time" in entry and entry["record_time"] is not None:
            rt = entry["record_time"]
            if not isinstance(rt, str):
                return None
            cleaned_rt = rt.strip()
            if cleaned_rt:
                if not _SAFE_TIME_RE.fullmatch(cleaned_rt):
                    return None
                descriptor["record_time"] = cleaned_rt
        if "decision_reference_positions" in entry and entry["decision_reference_positions"] is not None:
            positions = entry["decision_reference_positions"]
            if not isinstance(positions, list) or len(positions) > _MAX_DIAGNOSTIC_POSITIONS:
                return None
            if any(type(pos) is not int or not (0 <= pos <= 10000) for pos in positions):
                return None
            if positions:
                descriptor["decision_reference_positions"] = list(positions)
        if descriptor:
            safe_evidence.append(descriptor)
    if evidence_count < len(safe_evidence):
        return None

    return {
        "failure_kind": failure_kind.strip(),
        "original_status": original_status.strip().lower(),
        "original_reason_code": normalized_reason,
        "original_evidence_count": evidence_count,
        "original_evidence": safe_evidence,
        "original_fact_ref_count": fact_ref_count,
    }


def _safe_preserved_delivery_contract_diagnostics(
    *,
    failure_status: str,
    reason_code: str,
    item: Mapping[str, Any],
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """仅对交付合同技术失败保留经白名单校验的诊断摘要，其余或损坏记录安全省略。"""

    normalized_status = str(failure_status or "").strip().lower()
    if normalized_status and normalized_status != "technical_error":
        return {}
    normalized_reason = str(reason_code or "").strip().lower()
    if normalized_reason not in _DELIVERY_CONTRACT_REASON_CODES:
        return {}
    candidate = item.get("delivery_contract_diagnostics")
    if candidate is None and isinstance(metadata, Mapping):
        candidate = metadata.get("delivery_contract_diagnostics")
    if candidate is None and isinstance(item.get("metadata"), Mapping):
        candidate = item["metadata"].get("delivery_contract_diagnostics")
    safe_diag = sanitize_delivery_contract_diagnostics(candidate)
    if safe_diag is None:
        return {}
    return {"delivery_contract_diagnostics": safe_diag}


def _build_luxian_execution_failure_record(
    *,
    rule_job_id: str,
    rule_id: str,
    rule_code: str,
    rule_name: str,
    record_id: str,
    record_key: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    raw_status: str,
    eval_item: Dict[str, Any],
    metadata: Dict[str, Any],
) -> Dict[str, Any]:
    normalized_rule_id = str(rule_id or "").strip().upper()
    failure_status = (
        str(raw_status or eval_item.get("status") or "execution_failed")
        .strip()
        .lower()
    )
    reason_code = _safe_luxian_failure_reason_code(eval_item, metadata)
    record: Dict[str, Any] = {
        "rule_job_id": rule_job_id,
        "rule_id": normalized_rule_id,
        "rule_code": str(rule_code or rule_id or "").strip().upper(),
        "rule_name": str(rule_name or rule_id or "").strip(),
        "record_id": record_id,
        "record_key": record_key,
        "institute_id": institute_id,
        "patient_id": patient_id,
        "visit_id": visit_id,
        "error_phase": "result_status",
        "failure_status": failure_status,
        **safe_failure_projection({
            "reason_code": reason_code,
            "retryable": eval_item.get("retryable", metadata.get("retryable")),
        }),
    }
    record.update(
        _safe_preserved_060103_failure_details(
            rule_id=normalized_rule_id,
            failure_status=failure_status,
            item=eval_item,
        )
    )
    record.update(
        _safe_preserved_delivery_contract_diagnostics(
            failure_status=failure_status,
            reason_code=reason_code,
            item=eval_item,
            metadata=metadata,
        )
    )
    return record


def _build_luxian_model_execution_summary(
    totals: Optional[Dict[str, int]],
) -> Optional[Dict[str, Any]]:
    if totals is None:
        return None
    requested = int(totals.get("requested_rule_count") or 0)
    retried = int(totals.get("retried_rule_count") or 0)
    return {
        "scope": "exam_lab",
        **{key: int(totals.get(key) or 0) for key in _LUXIAN_MODEL_EXECUTION_COUNT_KEYS},
        "first_answer_success_rate": (
            int(totals.get("first_success_rule_count") or 0) / requested
            if requested
            else None
        ),
        "recovery_success_rate": (
            int(totals.get("recovered_rule_count") or 0) / retried
            if retried
            else None
        ),
        "model_failure_rate": (
            int(totals.get("failed_rule_count") or 0) / requested
            if requested
            else None
        ),
    }


def validate_failed_task_items(summary: dict, items: list, failures: list) -> None:
    """失败任务只保存已形成合法结论的条目，不能借失败分支绕过交付校验。"""
    if not failures or any(not isinstance(row, dict) for row in failures):
        raise ValueError("执行失败任务必须保留失败清单")
    if summary.get("execution_status") != ("partial_failed" if items else "failed"):
        raise ValueError("执行失败任务状态与有效条目不一致")
    if summary.get("completed_rule_count") != len(items):
        raise ValueError("执行失败任务计数与条目不一致")
    material_failures = [
        row
        for row in failures
        if row.get("error_phase") == "material_capture" and not row.get("rule_id")
    ]
    if material_failures:
        rule_failure_count = len(failures) - len(material_failures)
        if (
            summary.get("failed_rule_count") != rule_failure_count
            or summary.get("material_failed_record_count") != len(material_failures)
        ):
            raise ValueError("执行失败任务计数与条目不一致")
    elif summary.get("failed_rule_count") != len(failures):
        raise ValueError("执行失败任务计数与条目不一致")
    grouped: dict[tuple, list] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("执行失败任务含非法结果项")
        key = tuple(str(item.get(field) or "").strip() for field in ("institute_id", "patient_id", "visit_id"))
        if not all(key):
            raise ValueError("执行失败任务的有效结果缺少病例身份")
        grouped.setdefault(key, []).append(item)
    for rows in grouped.values():
        if not canonical_envelope_items_are_consistent(rows):
            raise ValueError("执行失败任务含不可交付的临床条目")
        for item in rows:
            validated_customer_explanation(item, rule_id=str(item.get("rule_id") or item.get("rule_code")), status=item["status"])
