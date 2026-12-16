"""单一逐病例核账模型：统一单病例交付判定、逐规则计数与批次汇总。

职责边界：
- 本模块只回答“本病例本轮交付了什么、这些结果如何按规则和批次汇总”；
- 账号授权、临床来源和跨轮次访问控制继续由访问控制层负责；
- 补跑尝试的自身执行元数据（如 failed_rule_retry_material_failure）保持独立，
  同一病例允许同时处于“已有部分结果可读”和“本次补跑取材失败”，病例数始终按三键去重只计一份。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..case_identity import CaseRef
from .canonical_result_store import canonical_envelope_items_are_consistent


# Worker 也曾以 material_capture 保存装配失败，装配专属码不属于取材失败。
MATERIAL_PREPARATION_FAILURE_CODES = frozenset({
    "material_capture_failed",
    "material_source_contract_incomplete",
    "material_source_contract_unavailable",
    "material_source_unavailable",
    "original_task_material_not_retained",
    "material_retry_lineage_invalid",
    "material_integrity_failed",
    "material_reference_corrupt",
    "material_object_unavailable",
    "material_identity_or_source_mismatch",
    "material_publication_identity_conflict",
    "material_publication_version_conflict",
    "cdm_publication_window_unconfirmed",
})
MATERIAL_PREPARATION_FAILURE_STAGES = frozenset({"material_capture", "material_preparation"})
_LEGACY_PREPARATION_CODES = frozenset({
    "material_source_contract_incomplete",
    "material_identity_or_source_mismatch",
})
EXPLICIT_COMPLIANT_STATUSES = frozenset({"compliant"})
_SAVED_PARTIAL_ITEM_SCHEMAS = frozenset({"lx0609-customer-result-v2", "customer-qc-result-v1"})


def case_key_from_mapping(entry: Mapping[str, Any]) -> str:
    """优先使用完整三键，缺失时按 record_key / record_id / record_ref 稳定退化。"""

    ref = CaseRef.from_mapping(entry)
    if all(ref):
        return ref.as_key()
    for field in ("record_key", "record_id", "record_ref"):
        value = str(entry.get(field) or "").strip()
        if value:
            return value
    return ""


def rule_id_from_mapping(entry: Mapping[str, Any]) -> str:
    return str(entry.get("rule_id") or entry.get("rule_code") or "").strip().upper()


def normalized_item_status(entry: Mapping[str, Any]) -> str:
    return str(
        entry.get("status")
        or entry.get("result_status")
        or entry.get("display_status")
        or ""
    ).strip().lower()


RECORD_EXECUTION_COUNTS = ("execution_rule_count", "executable_result_count", "paused_placeholder_count")


def saved_record_counts(
    items: Sequence[Mapping[str, Any]], *, scope: Sequence[str], filters: Mapping[str, Any],
) -> dict[str, int]:
    """按冻结病例范围、原始交付项计数，角色裁剪与当前目录均不参与。旧任务缺范围时不猜分母。"""
    from ..sample_validation_rule_sets import LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS

    expected = set(scope) - LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS
    statuses = {rule_id_from_mapping(item): normalized_item_status(item) for item in items}
    if len(statuses) != len(items) or "" in statuses or (expected and not statuses.keys() <= expected):
        return {}
    placeholders = {key for key, status in statuses.items() if status == "not_executed"}
    returned = {key for key, status in statuses.items() if status and status not in {"not_executed", "technical_error"}}
    result = {"executable_result_count": len(returned), "paused_placeholder_count": len(placeholders)}
    if not expected:
        return result
    paused = set()
    for field in ("paused_customer_rule_ids", "gate_only_customer_rule_ids"):
        values = filters.get(field)
        if values is None:
            continue
        if not isinstance(values, (tuple, list)) or any(not isinstance(value, str) for value in values):
            return result
        paused.update(value.strip().upper() for value in values)
    if paused:
        if returned & paused or not placeholders <= paused:
            return result
        result["execution_rule_count"] = len(expected - paused)
    elif statuses.keys() == expected:
        result["execution_rule_count"] = len(expected - placeholders)
    elif not placeholders:
        # 历史部分任务没有暂停清单时，只认该轮明确列出的执行范围。
        raw = filters.get("execution_rule_ids") or filters.get("rule_ids")
        if isinstance(raw, (list, tuple)) and all(isinstance(key, str) for key in raw):
            if expected <= {key.strip().upper() for key in raw}:
                result["execution_rule_count"] = len(expected)
    return result


def is_material_capture_failure_row(entry: Any) -> bool:
    """是否为无规则身份的病例级取材/资料准备失败记录。"""

    return bool(
        isinstance(entry, Mapping)
        and entry.get("error_phase") == "material_capture"
        and not entry.get("rule_id")
        and not entry.get("rule_code")
    )


def is_valid_material_preparation_failure_row(entry: Any) -> bool:
    """严格核验病例级资料准备失败码与子阶段，供只读恢复 fail-closed 判定。"""

    if not is_material_capture_failure_row(entry):
        return False
    reason = entry.get("reason_code", entry.get("error"))
    stage = entry.get("material_failure_stage")
    return bool(
        isinstance(reason, str)
        and reason in MATERIAL_PREPARATION_FAILURE_CODES
        and stage in (None, "capture")
    )


def is_rule_failure_row(entry: Any) -> bool:
    """是否为规则级执行失败记录（排除病例级 material_capture）。"""

    return bool(
        isinstance(entry, Mapping)
        and (entry.get("rule_id") or entry.get("rule_code"))
        and entry.get("error_phase") != "material_capture"
    )


def has_exact_case_identity(entry: Mapping[str, Any]) -> bool:
    """校验病例三坐标均非空且无前后空白，且 record_id 若存在必等于 visit_id。"""

    return all(
        isinstance(entry.get(key), str) and entry[key] and entry[key] == entry[key].strip()
        for key in CaseRef._fields
    ) and entry.get("record_id", entry["visit_id"]) == entry["visit_id"]


def record_material_preparation_failure(
    items: Sequence[Mapping[str, Any]],
    failures: Sequence[Mapping[str, Any]],
    ref: CaseRef,
) -> dict[str, str]:
    """只认 Worker 保存的同病例、无规则身份且零项的资料准备失败。"""

    if not all(ref) or items or len(failures) != 1:
        return {}
    failure = failures[0]
    if not is_valid_material_preparation_failure_row(failure):
        return {}
    if CaseRef.from_mapping(failure) != ref:
        return {}
    if failure.get("record_key", ref.as_key()) != ref.as_key():
        return {}
    reason = str(failure.get("reason_code", failure.get("error")))
    stage = failure.get("material_failure_stage")
    # 旧任务没有子阶段，部分原因也可能在装配阶段产生。
    failure_stage = (
        "material_preparation"
        if stage is None and reason in _LEGACY_PREPARATION_CODES
        else "material_capture"
    )
    return {"reason_code": reason, "failure_stage": failure_stage}


@dataclass(frozen=True)
class CaseScopeReconciliation:
    """单一病例按冻结规则清单核账后的确定性结论。"""

    status: str  # "complete" | "partial_failed" | "failed" | "material_failed"
    delivered_rule_ids: tuple[str, ...]
    failed_rule_ids: tuple[str, ...]
    material_failure: Mapping[str, str]


def reconcile_case_scope(
    *,
    items: Sequence[dict[str, Any]],
    failures: Sequence[Mapping[str, Any]],
    ref: CaseRef,
    expected_rules: Sequence[str],
    allow_complete_without_failures: bool = False,
    preparation_identities_valid: bool = True,
) -> CaseScopeReconciliation:
    """按冻结规则清单逐条核平单病例已存结果与失败项；结果归属不符或证据冲突时 fail-closed 抛错。"""

    if not all(ref):
        raise ValueError("saved_partial_result_invalid")
    for item in items:
        if not isinstance(item, Mapping) or CaseRef.from_mapping(item) != ref:
            raise ValueError("saved_partial_result_invalid")
    for failure in failures:
        if not isinstance(failure, Mapping) or CaseRef.from_mapping(failure) != ref:
            raise ValueError("saved_partial_failure_invalid")

    if preparation_identities_valid:
        material_failure = record_material_preparation_failure(items, failures, ref)
        if material_failure:
            return CaseScopeReconciliation(
                status="material_failed",
                delivered_rule_ids=(),
                failed_rule_ids=(),
                material_failure=material_failure,
            )

    expected_set = set(expected_rules)
    delivered_list: list[str] = []
    for item in items:
        rule_id = rule_id_from_mapping(item)
        if not rule_id or rule_id not in expected_set:
            raise ValueError("saved_partial_result_invalid")
        if item.get("schema_version") not in _SAVED_PARTIAL_ITEM_SCHEMAS:
            raise ValueError("saved_partial_result_invalid")
        delivered_list.append(rule_id)
    if not canonical_envelope_items_are_consistent(list(items)):
        raise ValueError("saved_partial_result_invalid")

    failed_rules: list[str] = []
    for failure in failures:
        rule_id = rule_id_from_mapping(failure)
        if rule_id not in expected_set or rule_id in failed_rules:
            raise ValueError("saved_partial_failure_invalid")
        failed_rules.append(rule_id)

    delivered_set = set(delivered_list)
    failed_set = set(failed_rules)
    if (
        allow_complete_without_failures
        and not failed_rules
        and delivered_set == expected_set
    ):
        return CaseScopeReconciliation(
            status="complete",
            delivered_rule_ids=tuple(delivered_list),
            failed_rule_ids=(),
            material_failure={},
        )
    if (
        not failed_rules
        or (delivered_set & failed_set)
        or (delivered_set | failed_set) != expected_set
    ):
        raise ValueError("saved_partial_scope_invalid")

    return CaseScopeReconciliation(
        status="partial_failed" if items else "failed",
        delivered_rule_ids=tuple(delivered_list),
        failed_rule_ids=tuple(failed_rules),
        material_failure={},
    )


@dataclass(frozen=True)
class RuleAccountingLedger:
    """单条规则的统一核账计数。"""

    total_records: int
    success_count: int
    failed_count: int
    material_blocked_records: int
    issue_records: int
    uncertain_records: int
    data_quality_gap_records: int
    rejected_by_system_records: int
    not_applicable_records: int
    not_executed_records: int
    compliant_records: int


def _default_is_confirmed_defect(item: Mapping[str, Any]) -> bool:
    display_status = str(item.get("display_status") or "").strip().lower()
    if display_status in {"rejected_by_system", "data_quality_gap", "needs_review"}:
        return False
    if display_status == "confirmed_defect":
        return True
    return normalized_item_status(item) == "non_compliant"


def _default_needs_review(item: Mapping[str, Any]) -> bool:
    display_status = str(item.get("display_status") or "").strip().lower()
    if display_status in {"rejected_by_system", "data_quality_gap"}:
        return False
    return (
        normalized_item_status(item) in {"uncertain", "ai_suggested_non_compliant", "ai_suggested_compliant"}
        or display_status == "needs_review"
    )


def _default_is_data_gap(item: Mapping[str, Any]) -> bool:
    return (
        normalized_item_status(item) == "data_gap"
        or str(item.get("display_status") or "").strip().lower() == "data_quality_gap"
    )


def _default_is_rejected(item: Mapping[str, Any]) -> bool:
    return str(item.get("display_status") or "").strip().lower() == "rejected_by_system"


def _default_is_explicit_compliant(item: Mapping[str, Any]) -> bool:
    return normalized_item_status(item) in EXPLICIT_COMPLIANT_STATUSES


def reconcile_rule_counts(
    *,
    rule_items: Sequence[Mapping[str, Any]],
    rule_failures: Sequence[Mapping[str, Any]],
    total_records: int,
    full_item_mode: bool,
    material_blocked_record_keys: Sequence[str] = (),
    key_fn: Callable[[Mapping[str, Any]], str] = case_key_from_mapping,
    is_confirmed_defect: Callable[[Mapping[str, Any]], bool] = _default_is_confirmed_defect,
    is_needs_review: Callable[[Mapping[str, Any]], bool] = _default_needs_review,
    is_data_gap: Callable[[Mapping[str, Any]], bool] = _default_is_data_gap,
    is_rejected: Callable[[Mapping[str, Any]], bool] = _default_is_rejected,
    is_explicit_compliant: Callable[[Mapping[str, Any]], bool] = _default_is_explicit_compliant,
) -> RuleAccountingLedger:
    """统一逐规则核账：

    - ``full_item_mode=True``（LX0609 全量保存模式）：
      成功数严格按实际保存的病例数计，合规数严格按显式 ``compliant`` 条目计，不通过减法补出合规；
      取材失败（零结果）病例对成功和合规的贡献均为 0，单列 ``material_blocked_records``。
    - ``full_item_mode=False``（普通自定义规则仅保存问题与状态项、省略合规明细）：
      成功数按实际执行病例数扣除规则失败与取材阻断计，合规数扣除已保存的非合规/中性状态项。
    """

    effective_total = max(0, int(total_records))
    failed_keys = {
        key for row in rule_failures if isinstance(row, Mapping) and (key := key_fn(row))
    }
    saved_keys = {
        key for item in rule_items if isinstance(item, Mapping) and (key := key_fn(item))
    } - failed_keys
    normalized_blocked = {
        str(key or "").strip()
        for key in material_blocked_record_keys
        if str(key or "").strip()
    }
    blocked_keys = normalized_blocked - saved_keys - failed_keys

    confirmed_keys = {
        key
        for item in rule_items
        if isinstance(item, Mapping) and (key := key_fn(item)) and is_confirmed_defect(item)
    }
    uncertain_keys = {
        key
        for item in rule_items
        if isinstance(item, Mapping) and (key := key_fn(item)) and is_needs_review(item)
    }
    data_gap_keys = {
        key
        for item in rule_items
        if isinstance(item, Mapping) and (key := key_fn(item)) and is_data_gap(item)
    }
    rejected_keys = {
        key
        for item in rule_items
        if isinstance(item, Mapping) and (key := key_fn(item)) and is_rejected(item)
    }
    not_applicable_keys = {
        key
        for item in rule_items
        if isinstance(item, Mapping)
        and (key := key_fn(item))
        and normalized_item_status(item) == "not_applicable"
    }
    not_applicable_keys.difference_update(
        confirmed_keys, uncertain_keys, data_gap_keys, rejected_keys, failed_keys,
    )
    not_executed_keys = {
        key
        for item in rule_items
        if isinstance(item, Mapping)
        and (key := key_fn(item))
        and normalized_item_status(item) == "not_executed"
    }
    not_executed_keys.difference_update(
        confirmed_keys,
        uncertain_keys,
        data_gap_keys,
        rejected_keys,
        not_applicable_keys,
        failed_keys,
    )

    if full_item_mode:
        success_count = len(saved_keys)
        explicit_compliant_keys = {
            key
            for item in rule_items
            if isinstance(item, Mapping)
            and (key := key_fn(item))
            and key in saved_keys
            and is_explicit_compliant(item)
        }
        explicit_compliant_keys.difference_update(
            confirmed_keys,
            uncertain_keys,
            data_gap_keys,
            rejected_keys,
            not_applicable_keys,
            not_executed_keys,
            failed_keys,
        )
        compliant_count = len(explicit_compliant_keys)
    else:
        success_count = max(0, effective_total - len(rule_failures) - len(blocked_keys))
        compliant_count = max(
            0,
            success_count
            - len(confirmed_keys)
            - len(uncertain_keys)
            - len(data_gap_keys)
            - len(rejected_keys)
            - len(not_applicable_keys)
            - len(not_executed_keys),
        )

    return RuleAccountingLedger(
        total_records=effective_total,
        success_count=success_count,
        failed_count=len(rule_failures),
        material_blocked_records=len(blocked_keys),
        issue_records=len(confirmed_keys),
        uncertain_records=len(uncertain_keys),
        data_quality_gap_records=len(data_gap_keys),
        rejected_by_system_records=len(rejected_keys),
        not_applicable_records=len(not_applicable_keys),
        not_executed_records=len(not_executed_keys),
        compliant_records=compliant_count,
    )


@dataclass(frozen=True)
class BatchAccountingLedger:
    """整批任务的逐病例与逐条目统一汇总。"""

    complete_record_count: int
    partial_record_count: int
    material_failed_record_count: int
    executable_result_count: int
    confirmed_issue_count: int
    failed_rule_count: int
    completed_rule_count: int
    execution_rule_count: int
    customer_rule_count: int
    complete_record_keys: frozenset[str]
    partial_record_keys: frozenset[str]
    material_failed_record_keys: frozenset[str]
    unreconciled_record_keys: frozenset[str] = frozenset()

    def as_summary_counts(self) -> dict[str, int]:
        return {
            "complete_record_count": self.complete_record_count,
            "partial_record_count": self.partial_record_count,
            "material_failed_record_count": self.material_failed_record_count,
            "executable_result_count": self.executable_result_count,
            "confirmed_issue_count": self.confirmed_issue_count,
            "failed_rule_count": self.failed_rule_count,
            "completed_rule_count": self.completed_rule_count,
            "execution_rule_count": self.execution_rule_count,
            "customer_rule_count": self.customer_rule_count,
        }

    def customer_counts(
        self, saved: Mapping[str, Any], *, has_items: bool, has_frozen_scope: bool,
        duplicate_records: bool, failed_job: bool, total_records: int, success_count: int,
    ) -> dict[str, int]:
        """客户摘要优先保留落盘计数。旧任务缺项才由完整账本回填，不能按角色过滤后的条目计数。"""
        result: dict[str, int] = {}
        has_material_error = isinstance(saved.get("material_failure"), dict)
        has_execution = saved.get("execution_status") in ("completed", "partial_failed", "failed")
        progress = has_material_error or has_execution
        statuses = saved.get("status_counts")
        rows = has_items or (isinstance(statuses, dict) and bool(statuses))

        def count(key: str, fallback: int, *, include: bool = False, trust_saved: bool = True) -> int:
            value = saved.get(key)
            if trust_saved and type(value) is int:
                result[key] = max(0, value)
            elif include or fallback > 0:
                result[key] = max(0, fallback)
            return result.get(key, 0)

        count("completed_rule_count", self.completed_rule_count, include=rows or progress)
        count("executable_result_count", self.executable_result_count, include=rows)
        count("confirmed_issue_count", self.confirmed_issue_count, include=rows)
        failed = count("failed_rule_count", self.failed_rule_count, include=progress, trust_saved=progress)
        material_failed = count("material_failed_record_count", self.material_failed_record_count,
                                include=has_material_error)
        if not has_material_error and not material_failed:
            result.pop("material_failed_record_count", None)
        partial = self.partial_record_count
        if not partial and not has_items and failed_job and failed:
            # 旧版紧凑列表只记录已完成和取材失败的病例，余下才是部分完成。
            partial = max(0, total_records - success_count - material_failed)
        partial = count("partial_record_count", partial, include=material_failed > 0)
        validated = has_frozen_scope or duplicate_records
        complete = self.complete_record_count if validated else 0
        if not validated and (material_failed or partial):
            complete = success_count
        count("complete_record_count", complete, include=validated or bool(material_failed or partial),
              trust_saved=not duplicate_records)
        return result


def _normalize_expected_rule_set(raw_rules: Sequence[str] | None) -> frozenset[str]:
    if not raw_rules:
        return frozenset()
    return frozenset(
        str(rule_id or "").strip().upper()
        for rule_id in raw_rules
        if str(rule_id or "").strip()
    )


def reconcile_batch_accounting(
    *,
    batch_items: Sequence[Mapping[str, Any]],
    batch_failures: Sequence[Mapping[str, Any]],
    extra_material_failures: Sequence[Mapping[str, Any]] = (),
    execution_rule_count: int = 0,
    customer_rule_count: int = 0,
    expected_rules: Sequence[str] = (),
    expected_rules_by_case: Mapping[str, Sequence[str]] | None = None,
    strict_per_case: bool = False,
    invalid_record_keys: Sequence[str] = (),
    status_counts_fallback: Mapping[str, Any] | None = None,
    item_key_fn: Callable[[Mapping[str, Any]], str] = case_key_from_mapping,
    failure_key_fn: Callable[[Mapping[str, Any]], str] = case_key_from_mapping,
) -> BatchAccountingLedger:
    """按病例三键汇总整批交付情况，供 Worker 落盘与客户响应投影共用。

    当提供 ``expected_rules`` 或 ``expected_rules_by_case``（LX0609 全量保存模式）时，
    批次层的“完整”结论与 ``reconcile_case_scope`` 严格一致：只有本病例已存规则与冻结清单逐条吻合且无重复、无缺漏，
    才计入 ``complete_record_count``；残缺且无失败记录的病例归入 ``unreconciled_record_keys``，不计完整。
    未提供冻结规则清单时（普通自定义规则合规明细可省略模式），保留按“有条目且无失败”统计。
    """

    item_record_keys: set[str] = set()
    delivered_rules_by_case: dict[str, list[str]] = {}
    executable_result_count = 0
    confirmed_issue_count = 0
    valid_item_count = 0
    for item in batch_items:
        if not isinstance(item, Mapping):
            continue
        valid_item_count += 1
        key = item_key_fn(item)
        if key:
            item_record_keys.add(key)
            rule_id = rule_id_from_mapping(item)
            delivered_rules_by_case.setdefault(key, []).append(rule_id)
        status = normalized_item_status(item)
        if status and status != "not_executed":
            executable_result_count += 1
        if status == "non_compliant":
            confirmed_issue_count += 1

    completed_rule_count = valid_item_count
    if valid_item_count == 0 and isinstance(status_counts_fallback, Mapping) and status_counts_fallback:
        completed_rule_count = 0
        executable_result_count = 0
        confirmed_issue_count = 0
        for raw_status, raw_val in status_counts_fallback.items():
            try:
                count = max(0, int(raw_val))
            except (TypeError, ValueError):
                continue
            status = str(raw_status or "").strip().lower()
            completed_rule_count += count
            if status and status != "not_executed":
                executable_result_count += count
            if status == "non_compliant":
                confirmed_issue_count += count

    rule_failed_record_keys: set[str] = set()
    material_failed_record_keys: set[str] = set()
    keyless_material_failures = 0
    rule_failure_count = 0
    for row in batch_failures:
        if not isinstance(row, Mapping):
            continue
        key = failure_key_fn(row)
        if is_material_capture_failure_row(row):
            if key:
                material_failed_record_keys.add(key)
            else:
                keyless_material_failures += 1
        elif is_rule_failure_row(row):
            rule_failure_count += 1
            if key:
                rule_failed_record_keys.add(key)
        elif key:
            rule_failed_record_keys.add(key)

    for row in extra_material_failures:
        if not is_material_capture_failure_row(row):
            continue
        key = failure_key_fn(row)
        if key:
            material_failed_record_keys.add(key)
        else:
            keyless_material_failures += 1

    failed_any_keys = rule_failed_record_keys | material_failed_record_keys
    default_expected_set = _normalize_expected_rule_set(expected_rules)
    per_case_expected: dict[str, frozenset[str]] = {}
    if isinstance(expected_rules_by_case, Mapping):
        for case_key, rules in expected_rules_by_case.items():
            normalized_key = str(case_key or "").strip()
            if normalized_key:
                per_case_expected[normalized_key] = _normalize_expected_rule_set(rules)

    invalid_keys = {
        str(key or "").strip()
        for key in invalid_record_keys
        if str(key or "").strip()
    }
    candidate_complete_keys = item_record_keys - failed_any_keys
    complete_keys_set: set[str] = set()
    unreconciled_keys_set: set[str] = set()
    for key in candidate_complete_keys:
        if key in invalid_keys:
            unreconciled_keys_set.add(key)
            continue
        if strict_per_case:
            case_expected = per_case_expected.get(key, frozenset())
            if not case_expected:
                unreconciled_keys_set.add(key)
                continue
        elif key in per_case_expected:
            case_expected = per_case_expected[key]
            if not case_expected:
                unreconciled_keys_set.add(key)
                continue
        else:
            case_expected = default_expected_set
            if not case_expected:
                complete_keys_set.add(key)
                continue
        delivered_rules = delivered_rules_by_case.get(key, ())
        if (
            all(delivered_rules)
            and len(delivered_rules) == len(set(delivered_rules))
            and set(delivered_rules) == case_expected
        ):
            complete_keys_set.add(key)
        else:
            unreconciled_keys_set.add(key)

    complete_keys = frozenset(complete_keys_set)
    partial_keys = frozenset(item_record_keys & rule_failed_record_keys)
    return BatchAccountingLedger(
        complete_record_count=len(complete_keys),
        partial_record_count=len(partial_keys),
        material_failed_record_count=len(material_failed_record_keys) + keyless_material_failures,
        executable_result_count=executable_result_count,
        confirmed_issue_count=confirmed_issue_count,
        failed_rule_count=rule_failure_count,
        completed_rule_count=completed_rule_count,
        execution_rule_count=max(0, int(execution_rule_count)),
        customer_rule_count=max(0, int(customer_rule_count)),
        complete_record_keys=complete_keys,
        partial_record_keys=partial_keys,
        material_failed_record_keys=frozenset(material_failed_record_keys),
        unreconciled_record_keys=frozenset(unreconciled_keys_set),
    )


# 病历级统计的统一合同（批处理 Worker 与客户 DTO 共用）：
# 有问题状态的病历不算合规；只有中性状态的病历不算合规，其中全部不适用归“不适用”，
# 含暂停未执行（全部暂停或暂停与不适用混合）归“未执行”（用户口径 2026-11-08）；其余为合规。
# 单条规则的原始状态保持不变，这里只做病历级分类。
RECORD_PROBLEM_STATUSES = frozenset({
    "non_compliant", "ai_suggested_non_compliant", "ai_suggested_compliant", "uncertain", "data_gap", "technical_error",
})
RECORD_NEUTRAL_STATUSES = frozenset({"not_applicable", "not_executed"})


def classify_record_statuses(statuses: Mapping[str, set[str]]) -> tuple[set[str], set[str], set[str]]:
    """按同一份状态索引区分全部不适用、含暂停的中性病历和合规病历。"""
    na, paused, compliant = set(), set(), set()
    for ref, values in statuses.items():
        if values and values <= RECORD_NEUTRAL_STATUSES:
            (paused if "not_executed" in values else na).add(ref)
        elif values and not values & RECORD_PROBLEM_STATUSES:
            compliant.add(ref)
    return na, paused, compliant


def _build_record_status_counts(
    *,
    total_records: int,
    issue_record_ids: set[str],
    uncertain_record_ids: set[str],
    data_gap_record_ids: set[str],
    failed_record_ids: set[str],
    not_applicable_record_ids: set[str] | None = None,
    not_executed_record_ids: set[str] | None = None,
) -> dict[str, int]:
    # 按优先级互斥归类，同一病历只计入最高优先级。
    claimed: set[str] = set()
    counts = dict.fromkeys((
        "non_compliant", "uncertain", "data_gap", "not_applicable", "not_executed", "failed", "compliant",
    ), 0)
    for status, refs in (
        ("failed", failed_record_ids), ("non_compliant", issue_record_ids),
        ("uncertain", uncertain_record_ids), ("data_gap", data_gap_record_ids),
        ("not_executed", not_executed_record_ids), ("not_applicable", not_applicable_record_ids),
    ):
        before = len(claimed)
        claimed.update(ref for item in refs or () if (ref := str(item or "").strip()))
        counts[status] = len(claimed) - before
    counts["compliant"] = max(0, int(total_records or 0) - len(claimed))
    return counts


def _index_item_statuses(items: list[dict[str, Any]], *, final: bool, postprocessed=False):
    status_keys = [
        "non_compliant",
        "ai_suggested_non_compliant",
        "ai_suggested_compliant",
        "compliant",
        "not_applicable",
        "data_gap",
        "uncertain",
        "not_executed",
        "technical_error",
        "failed",
    ]
    counts = {key: 0 for key in status_keys}
    by_record: dict[str, set[str]] = {}
    display = {key: set() for key in ("data_quality_gap", "technical_error_internal", "rejected_by_system")}
    for item in items:
        raw = str(item.get("status") or "")
        shown = str(item.get("display_status") or "")
        status, display_status = raw.strip().lower(), shown.strip().lower()
        key = str(item.get("record_key") or item.get("record_id") or "")
        ref = str(item.get("record_key") or "").strip() or str(item.get("record_id") or "").strip()
        if ref:
            # 旧正式 SC 保留原子状态供审计，病例计数只采纳后处理已确认的缺陷。
            record_status = status
            if postprocessed:
                if display_status == "confirmed_defect" or item.get("can_show_as_defect") is True:
                    record_status = "non_compliant"
                elif display_status == "data_quality_gap":
                    record_status = "data_gap"
                elif status in RECORD_PROBLEM_STATUSES:
                    record_status = "not_executed"
            by_record.setdefault(ref, set()).add(record_status)
        # 进度只统计规则状态，终态另计历史结果中的展示分类。
        if (final or postprocessed) and key:
            if shown in display:
                display[shown].add(key)
            if raw == "data_gap":
                display["data_quality_gap"].add(key)
        elif not final and status == "data_gap" and key.strip():
            display["data_quality_gap"].add(key.strip())
        if status in counts:
            counts[status] += 1
        elif display_status == "data_quality_gap":
            counts["data_gap"] += 1
        elif display_status == "technical_error_internal":
            counts["technical_error"] += 1
        elif display_status in {"unsupported", "not_run", "not_executed"}:
            counts["not_executed"] += 1
        elif display_status == "rejected_by_system":
            counts["not_applicable"] += 1
    return counts, by_record, display


def batch_status_summary(items, failures, total_records, *, final=True, postprocessed=False):
    """执行进度、终态和补跑共用状态统计，不重算单项结论。"""
    counts, by_record, display = _index_item_statuses(items, final=final, postprocessed=postprocessed)
    neutral_na, neutral_paused, _ = classify_record_statuses(by_record)
    issues = {k for k, statuses in by_record.items() if "non_compliant" in statuses}
    uncertain = {k for k, statuses in by_record.items() if statuses & {"uncertain", "ai_suggested_non_compliant", "ai_suggested_compliant"}}
    failed = {str(r.get("record_key") or r.get("record_id") or "").strip() for r in failures}
    records = _build_record_status_counts(
        total_records=total_records, issue_record_ids=issues, uncertain_record_ids=uncertain,
        failed_record_ids=failed, data_gap_record_ids=display["data_quality_gap"],
        not_applicable_record_ids=neutral_na, not_executed_record_ids=neutral_paused,
    )
    return {
        "issue_records": len(issues), "uncertain_records": len(uncertain),
        "compliant_records": records["compliant"], "not_applicable_records": records["not_applicable"],
        "not_executed_records": records["not_executed"], "data_quality_gap_records": len(display["data_quality_gap"]),
        "technical_error_records": len(display["technical_error_internal"]),
        "rejected_by_system_records": len(display["rejected_by_system"]),
        "record_status_breakdown": records, "status_breakdown": counts,
    }
