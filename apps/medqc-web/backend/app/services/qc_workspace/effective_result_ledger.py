"""唯一权威的同源补跑资格核验、有效结果合并与收敛账本（067 零迁移）。

职责边界：
- 仅作为全系统唯一权威的同源补跑资格核验、有效结果合并与有效状态统计入口；
- 强制核验同一 root_job_id、同一 created_by、同一病例三坐标、同一规则集与版本、
  同一 scene、同一冻结材料身份（material_job_id + record_evaluation_snapshot 哈希 +
  临床来源快照 + 病例材料指纹），以及补跑规则属于原根任务冻结范围；
- 任何身份或材料冲突均显式拒绝并记录安全诊断日志，绝不静默混拼；
- 已确认成功的有效规则永不被后续失败、迟到旧轮或重复投递覆盖；
- 不修改历史尝试行（J0/J1 原状留痕），每条合并有效项保留原产出 origin_job_id 溯源。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

import sqlalchemy as sa
from sqlalchemy import Table, and_, or_, select
from sqlalchemy.orm import Session

from ..case_identity import CaseRef, normalize_case_refs
from ..luxian_0609.phase_scope import frozen_luxian_0609_delivery_scope
from ..luxian_0609_result_schema import CANONICAL_RESULT_STATUSES, RULE_SET_VERSION
from ..luxian_0609_rule_catalog import LUXIAN_0609_RULE_SET_KEY
from .canonical_result_store import (
    _CANONICAL_UNDELIVERABLE_STATUSES,
    canonical_envelope_items_are_consistent,
)
from .case_ledger import (
    is_material_capture_failure_row,
    reconcile_case_scope,
    rule_id_from_mapping,
)
from .values import _safe_json_loads, _safe_text, _to_int

logger = logging.getLogger(__name__)

EFFECTIVE_LINEAGE_SCHEMA_VERSION = "effective-lineage-v1"
EFFECTIVE_RESULT_SCOPE_SCHEMA_VERSION = "effective-result-scope-v1"
_MAX_LINEAGE_DEPTH = 64


class EffectiveLineageConflictError(ValueError):
    """同源补跑合并资格或材料身份冲突的显式拒绝异常。"""

    def __init__(
        self,
        reason_code: str,
        detail: str = "",
        *,
        diagnostic: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.reason_code = _safe_text(reason_code) or "effective_lineage_conflict"
        self.diagnostic = dict(diagnostic or {})
        message = f"{self.reason_code}: {detail}" if detail else self.reason_code
        super().__init__(message)


def _reject_conflict(
    reason_code: str,
    detail: str,
    *,
    diagnostic: Optional[Mapping[str, Any]] = None,
) -> None:
    safe_diag = dict(diagnostic or {})
    logger.warning(
        "拒绝同源补跑结果合并: reason_code=%s detail=%s diagnostic=%s",
        reason_code,
        detail,
        safe_diag,
    )
    raise EffectiveLineageConflictError(reason_code, detail, diagnostic=safe_diag)


def _ordered_unique_upper(values: Sequence[Any]) -> List[str]:
    result: List[str] = []
    seen: set[str] = set()
    for raw in values:
        value = _safe_text(raw).upper()
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _canonical_snapshot_entry_sort_key(entry: Any) -> Tuple[str, str, str, str, str]:
    if not isinstance(entry, Mapping):
        return ("", "", "", "", json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str))
    return (
        _safe_text(entry.get("institute_id")),
        _safe_text(entry.get("patient_id")),
        _safe_text(entry.get("visit_id")),
        _safe_text(entry.get("record_key")),
        _safe_text(entry.get("record_id")),
    )


def compute_evaluation_snapshot_hash(filters: Mapping[str, Any]) -> str:
    """计算冻结 record_evaluation_snapshot 的稳定 SHA-256 哈希；缺失时返回空串。"""

    if not isinstance(filters, Mapping):
        return ""
    snapshot = filters.get("record_evaluation_snapshot")
    if snapshot is None:
        return ""
    if isinstance(snapshot, list):
        if not snapshot:
            return ""
        normalized: Any = sorted(snapshot, key=_canonical_snapshot_entry_sort_key)
    elif isinstance(snapshot, Mapping):
        if not snapshot:
            return ""
        normalized = dict(snapshot)
    else:
        normalized = snapshot
    canonical = json.dumps(
        normalized,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_case_refs(raw_refs: Any) -> List[CaseRef]:
    """空列表安全返回 []；非空列表沿用 normalize_case_refs 严格校验三坐标。"""
    if not isinstance(raw_refs, (list, tuple)) or not raw_refs:
        return []
    return list(normalize_case_refs(raw_refs))


def capture_root_retry_scope(
    *,
    filters: Mapping[str, Any],
    scene: str,
    previous_lineage: Optional[Mapping[str, Any]] = None,
    unprocessed_scope: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """在派生补跑尝试时冻结或延续根任务原始交付范围，不改变执行子集。"""

    previous = previous_lineage if isinstance(previous_lineage, Mapping) else {}
    has_previous_root = (
        isinstance(previous.get("original_record_refs"), list)
        and bool(previous.get("original_record_refs"))
        and isinstance(previous.get("original_scoped_customer_rule_ids"), list)
        and bool(previous.get("original_scoped_customer_rule_ids"))
    )
    if has_previous_root:
        original_record_refs = [
            ref.as_dict()
            for ref in _safe_case_refs(previous.get("original_record_refs"))
        ]
        original_rule_ids = _ordered_unique_upper(previous.get("original_rule_ids") or [])
        original_scoped = _ordered_unique_upper(
            previous.get("original_scoped_customer_rule_ids") or []
        )
        original_paused = _ordered_unique_upper(
            previous.get("original_paused_customer_rule_ids") or []
        )
        original_gate_only = _ordered_unique_upper(
            previous.get("original_gate_only_customer_rule_ids") or []
        )
        raw_map = previous.get("original_record_rule_map")
        original_record_rule_map = (
            {
                str(key): _ordered_unique_upper(vals)
                for key, vals in raw_map.items()
                if isinstance(vals, (list, tuple))
            }
            if isinstance(raw_map, Mapping)
            else {}
        )
        original_rule_set_version = (
            _safe_text(previous.get("original_rule_set_version"))
            or _safe_text(filters.get("rule_set_version"), RULE_SET_VERSION)
        )
        original_scene = _safe_text(previous.get("original_scene")) or _safe_text(scene)
        original_snapshot_hash = (
            str(previous.get("original_evaluation_snapshot_hash"))
            if "original_evaluation_snapshot_hash" in previous
            and isinstance(previous.get("original_evaluation_snapshot_hash"), str)
            else compute_evaluation_snapshot_hash(filters)
        )
    else:
        raw_refs = (
            unprocessed_scope.get("original_record_refs")
            if isinstance(unprocessed_scope, Mapping)
            and isinstance(unprocessed_scope.get("original_record_refs"), list)
            and unprocessed_scope.get("original_record_refs")
            else filters.get("record_refs") or []
        )
        original_record_refs = [ref.as_dict() for ref in _safe_case_refs(raw_refs)]
        original_rule_ids = _ordered_unique_upper(filters.get("rule_ids") or [])
        original_scoped = _ordered_unique_upper(
            filters.get("scoped_customer_rule_ids")
            or frozen_luxian_0609_delivery_scope(filters)
            or original_rule_ids
        )
        original_paused = _ordered_unique_upper(filters.get("paused_customer_rule_ids") or [])
        original_gate_only = _ordered_unique_upper(
            filters.get("gate_only_customer_rule_ids") or []
        )
        raw_map = filters.get("record_rule_map")
        original_record_rule_map = (
            {
                str(key): _ordered_unique_upper(vals)
                for key, vals in raw_map.items()
                if isinstance(vals, (list, tuple))
            }
            if isinstance(raw_map, Mapping)
            else {}
        )
        original_rule_set_version = _safe_text(
            filters.get("rule_set_version"), RULE_SET_VERSION
        )
        original_scene = _safe_text(scene)
        original_snapshot_hash = compute_evaluation_snapshot_hash(filters)

    return {
        "original_record_refs": original_record_refs,
        "original_rule_ids": original_rule_ids,
        "original_scoped_customer_rule_ids": original_scoped,
        "original_paused_customer_rule_ids": original_paused,
        "original_gate_only_customer_rule_ids": original_gate_only,
        "original_record_rule_map": original_record_rule_map,
        "original_rule_set_version": original_rule_set_version,
        "original_scene": original_scene,
        "original_evaluation_snapshot_hash": original_snapshot_hash,
    }


def extract_root_scope_filters(
    filters: Mapping[str, Any],
    *,
    root_filters: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """还原根任务原始交付范围对应的 filters 视图（供范围核验与收敛信封校验使用）。"""

    if isinstance(root_filters, Mapping) and root_filters:
        base = dict(root_filters)
        if not base.get("scoped_customer_rule_ids"):
            try:
                base["scoped_customer_rule_ids"] = frozen_luxian_0609_delivery_scope(base)
            except ValueError:
                pass
        return base

    lineage = filters.get("retry_lineage")
    if isinstance(lineage, Mapping) and lineage.get("original_scoped_customer_rule_ids"):
        rebuilt: Dict[str, Any] = {
            **dict(filters),
            "rule_set_version": _safe_text(
                lineage.get("original_rule_set_version") or filters.get("rule_set_version"),
                RULE_SET_VERSION,
            ),
            "record_refs": list(lineage.get("original_record_refs") or filters.get("record_refs") or []),
            "rule_ids": list(lineage.get("original_rule_ids") or []),
            "scoped_customer_rule_ids": list(lineage.get("original_scoped_customer_rule_ids") or []),
            "paused_customer_rule_ids": list(lineage.get("original_paused_customer_rule_ids") or []),
            "gate_only_customer_rule_ids": list(
                lineage.get("original_gate_only_customer_rule_ids") or []
            ),
        }
        original_map = lineage.get("original_record_rule_map")
        if isinstance(original_map, Mapping) and original_map:
            rebuilt["record_rule_map"] = dict(original_map)
        else:
            rebuilt.pop("record_rule_map", None)
        return rebuilt

    return dict(filters)


def resolve_case_expected_rules(
    root_scope_filters: Mapping[str, Any],
    ref: CaseRef,
) -> List[str]:
    """按根任务原始冻结范围解析单个病例应交付的规则顺序列表。"""

    scope = _ordered_unique_upper(
        [
            *list(root_scope_filters.get("scoped_customer_rule_ids") or root_scope_filters.get("rule_ids") or []),
            *list(root_scope_filters.get("gate_only_customer_rule_ids") or []),
            *list(root_scope_filters.get("paused_customer_rule_ids") or []),
        ]
    )
    if not scope:
        scope = frozen_luxian_0609_delivery_scope(root_scope_filters)
    mapping = root_scope_filters.get("record_rule_map")
    if not isinstance(mapping, Mapping) or not mapping:
        return scope
    values = mapping.get(ref.as_key(), mapping.get(ref.visit_id))
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError("saved_record_scope_invalid")
    extra_scope_ids = _ordered_unique_upper(
        [
            *list(root_scope_filters.get("paused_customer_rule_ids") or []),
            *list(root_scope_filters.get("gate_only_customer_rule_ids") or []),
        ]
    )
    scoped = _ordered_unique_upper([*values, *extra_scope_ids])
    if not scoped or not set(scoped) <= set(scope):
        raise ValueError("saved_record_scope_invalid")
    return scoped


def build_effective_result_rule_scope(
    *,
    root_scope_filters: Mapping[str, Any],
    converged_refs: Sequence[CaseRef],
) -> Dict[str, Any]:
    """生成写入收敛补跑任务 filters 的 effective_result_rule_scope 契约。"""

    full_rules = _ordered_unique_upper(
        [
            *list(
                root_scope_filters.get("scoped_customer_rule_ids")
                or root_scope_filters.get("rule_ids")
                or []
            ),
            *list(root_scope_filters.get("gate_only_customer_rule_ids") or []),
            *list(root_scope_filters.get("paused_customer_rule_ids") or []),
        ]
    )
    scoped_ids = _ordered_unique_upper(
        root_scope_filters.get("scoped_customer_rule_ids") or full_rules
    )
    paused_ids = _ordered_unique_upper(
        root_scope_filters.get("paused_customer_rule_ids") or []
    )
    gate_only_ids = _ordered_unique_upper(
        root_scope_filters.get("gate_only_customer_rule_ids") or []
    )
    per_case_map: Dict[str, List[str]] = {}
    has_original_map = isinstance(root_scope_filters.get("record_rule_map"), Mapping) and bool(
        root_scope_filters.get("record_rule_map")
    )
    if has_original_map:
        for ref in converged_refs:
            if all(ref):
                per_case_map[ref.as_key()] = resolve_case_expected_rules(root_scope_filters, ref)
    payload: Dict[str, Any] = {
        "schema_version": EFFECTIVE_RESULT_SCOPE_SCHEMA_VERSION,
        "scope_kind": "full",
        "rule_ids": full_rules,
        "scoped_customer_rule_ids": scoped_ids,
        "paused_customer_rule_ids": paused_ids,
        "gate_only_customer_rule_ids": gate_only_ids,
    }
    if per_case_map:
        payload["record_rule_map"] = per_case_map
    return payload


def effective_record_rule_scope(
    filters: Mapping[str, Any],
    ref: CaseRef,
    *,
    allow_lineage_original: bool = False,
) -> Optional[List[str]]:
    """从 filters 解析收敛有效规则范围；无收敛范围时返回 None 以沿用既有逻辑。"""

    if not isinstance(filters, Mapping):
        return None
    effective_scope = filters.get("effective_result_rule_scope")
    if isinstance(effective_scope, Mapping) and (
        _safe_text(effective_scope.get("schema_version")) == EFFECTIVE_RESULT_SCOPE_SCHEMA_VERSION
    ):
        raw_rules = effective_scope.get("rule_ids")
        if not isinstance(raw_rules, list) or not raw_rules or any(
            not isinstance(item, str) or not item.strip() for item in raw_rules
        ):
            raise ValueError("saved_record_scope_invalid")
        full_rules = _ordered_unique_upper(raw_rules)
        per_case = effective_scope.get("record_rule_map")
        if isinstance(per_case, Mapping) and per_case:
            values = per_case.get(ref.as_key(), per_case.get(ref.visit_id))
            if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
                raise ValueError("saved_record_scope_invalid")
            scoped = _ordered_unique_upper(values)
            if not scoped or not set(scoped) <= set(full_rules):
                raise ValueError("saved_record_scope_invalid")
            return scoped
        return full_rules

    if allow_lineage_original:
        lineage = filters.get("retry_lineage")
        if isinstance(lineage, Mapping) and lineage.get("original_scoped_customer_rule_ids"):
            root_scope_filters = extract_root_scope_filters(filters)
            return resolve_case_expected_rules(root_scope_filters, ref)

    return None


def _item_material_fingerprint(item: Mapping[str, Any]) -> str:
    receipt = item.get("applicability_receipt")
    if isinstance(receipt, Mapping):
        fp = _safe_text(receipt.get("material_fingerprint"))
        if fp:
            return fp
    meta = item.get("metadata")
    if isinstance(meta, Mapping):
        fp = _safe_text(meta.get("material_fingerprint"))
        if fp:
            return fp
    return _safe_text(item.get("material_fingerprint"))


def _is_valid_deliverable_item(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    rule_id = rule_id_from_mapping(item)
    if not rule_id:
        return False
    status = _safe_text(item.get("status") or item.get("result_status")).lower()
    if status not in CANONICAL_RESULT_STATUSES or status in _CANONICAL_UNDELIVERABLE_STATUSES:
        return False
    return canonical_envelope_items_are_consistent([dict(item)])


def _is_incremental_retry_filters(filters: Mapping[str, Any]) -> bool:
    return bool(
        isinstance(filters.get("failed_rule_retry"), Mapping)
        or isinstance(filters.get("unprocessed_record_retry"), Mapping)
    )


def _clinical_source_signature(filters: Mapping[str, Any]) -> Any:
    """读取冻结临床来源快照签名；无配置或未携带时不伪造来源。"""

    from ..clinical_sources import saved_snapshot
    from ...database.clinical_connection import ClinicalSourceConfigurationError

    try:
        return saved_snapshot(dict(filters))
    except (ValueError, ClinicalSourceConfigurationError) as exc:
        _reject_conflict(
            "effective_lineage_clinical_source_invalid",
            str(exc),
        )


def _parse_job_filters(row: Mapping[str, Any]) -> Dict[str, Any]:
    if isinstance(row.get("filters"), Mapping):
        return dict(row["filters"])
    raw = _safe_json_loads(row.get("filters_json"), {})
    return dict(raw) if isinstance(raw, Mapping) else {}


def _parse_job_items(row: Mapping[str, Any]) -> List[Dict[str, Any]]:
    if isinstance(row.get("items"), list):
        return [dict(item) for item in row["items"] if isinstance(item, Mapping)]
    raw = _safe_json_loads(row.get("items_json"), [])
    return [dict(item) for item in raw if isinstance(item, Mapping)] if isinstance(raw, list) else []


def _parse_job_failures(row: Mapping[str, Any]) -> List[Dict[str, Any]]:
    if isinstance(row.get("failed_records"), list):
        return [dict(item) for item in row["failed_records"] if isinstance(item, Mapping)]
    raw = _safe_json_loads(row.get("failed_records_json"), [])
    return [dict(item) for item in raw if isinstance(item, Mapping)] if isinstance(raw, list) else []


def _parse_job_summary(row: Mapping[str, Any]) -> Dict[str, Any]:
    if isinstance(row.get("summary"), Mapping):
        return dict(row["summary"])
    raw = _safe_json_loads(row.get("summary_json"), {})
    return dict(raw) if isinstance(raw, Mapping) else {}


def _attempt_number(row: Mapping[str, Any], filters: Mapping[str, Any]) -> int:
    lineage = filters.get("retry_lineage")
    if isinstance(lineage, Mapping):
        if lineage.get("attempt") is not None:
            return max(0, _to_int(lineage.get("attempt")))
        if lineage.get("attempt_number") is not None:
            return max(0, _to_int(lineage.get("attempt_number")))
    return 0


def _created_at_sort_value(row: Mapping[str, Any]) -> str:
    value = row.get("created_at")
    if isinstance(value, datetime):
        return value.isoformat()
    return _safe_text(value)


def _expected_root_material_job_id(root_row: Mapping[str, Any], root_filters: Mapping[str, Any]) -> str:
    explicit = _safe_text(root_filters.get("material_job_id"))
    if explicit:
        return explicit
    lineage = root_filters.get("retry_lineage")
    if isinstance(lineage, Mapping) and _safe_text(lineage.get("material_job_id")):
        return _safe_text(lineage.get("material_job_id"))
    parent_id = _safe_text(root_row.get("parent_job_id") or root_filters.get("parent_job_id"))
    return parent_id or _safe_text(root_row.get("id"))


def verify_attempt_eligibility(
    *,
    root_row: Mapping[str, Any],
    root_filters: Mapping[str, Any],
    attempt_row: Mapping[str, Any],
    attempt_filters: Mapping[str, Any],
    expected_root_job_id: str,
    root_record_refs: set[CaseRef],
    expected_rules_by_case: Mapping[CaseRef, Sequence[str]],
    rows_by_id: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> None:
    """硬约束核验单次补跑尝试是否具备与根任务合并结果的资格。"""

    attempt_id = _safe_text(attempt_row.get("id"))
    root_id = _safe_text(root_row.get("id"))
    diag_base = {
        "root_job_id": expected_root_job_id,
        "attempt_job_id": attempt_id,
    }

    # 1. created_by 一致
    root_owner = _safe_text(root_row.get("created_by"))
    attempt_owner = _safe_text(attempt_row.get("created_by"))
    if not root_owner or attempt_owner != root_owner:
        _reject_conflict(
            "effective_lineage_owner_mismatch",
            "补跑尝试创建者与根任务不一致",
            diagnostic=diag_base,
        )

    # 2. rule_set_key 与 rule_set_version 一致
    root_rule_set_key = _safe_text(root_filters.get("rule_set_key"))
    attempt_rule_set_key = _safe_text(attempt_filters.get("rule_set_key"))
    if not root_rule_set_key or attempt_rule_set_key != root_rule_set_key:
        _reject_conflict(
            "effective_lineage_rule_set_mismatch",
            "补跑尝试规则集与根任务不一致",
            diagnostic=diag_base,
        )

    root_version = _safe_text(root_filters.get("rule_set_version"), RULE_SET_VERSION)
    attempt_version = _safe_text(attempt_filters.get("rule_set_version"), RULE_SET_VERSION)
    if attempt_version != root_version:
        _reject_conflict(
            "effective_lineage_rule_set_version_mismatch",
            "补跑尝试规则集版本与根任务不一致",
            diagnostic={
                **diag_base,
                "root_version": root_version,
                "attempt_version": attempt_version,
            },
        )

    # 3. scene 一致（单边缺失同样拒绝，防止跨场景混拼）
    root_scene = _safe_text(root_row.get("scene"))
    attempt_scene = _safe_text(attempt_row.get("scene"))
    if (root_scene or attempt_scene) and attempt_scene != root_scene:
        _reject_conflict(
            "effective_lineage_scene_mismatch",
            "补跑尝试质控场景与根任务不一致",
            diagnostic={
                **diag_base,
                "root_scene": root_scene,
                "attempt_scene": attempt_scene,
            },
        )

    # 4. retry_lineage 身份与材料身份一致（非根尝试必须核验）
    if attempt_id != root_id:
        lineage = attempt_filters.get("retry_lineage")
        if not isinstance(lineage, Mapping):
            _reject_conflict(
                "effective_lineage_missing",
                "补跑尝试缺少 retry_lineage",
                diagnostic=diag_base,
            )
        if _safe_text(lineage.get("root_job_id")) != expected_root_job_id:
            _reject_conflict(
                "effective_lineage_root_mismatch",
                "补跑尝试 root_job_id 与根任务不一致",
                diagnostic={
                    **diag_base,
                    "lineage_root_job_id": _safe_text(lineage.get("root_job_id")),
                },
            )
        if lineage.get("original_scene") and _safe_text(lineage.get("original_scene")) != root_scene:
            _reject_conflict(
                "effective_lineage_scene_mismatch",
                "retry_lineage.original_scene 与根任务 scene 不一致",
                diagnostic=diag_base,
            )
        if (
            lineage.get("original_rule_set_version")
            and _safe_text(lineage.get("original_rule_set_version")) != root_version
        ):
            _reject_conflict(
                "effective_lineage_rule_set_version_mismatch",
                "retry_lineage.original_rule_set_version 与根任务版本不一致",
                diagnostic=diag_base,
            )

        expected_material_id = _expected_root_material_job_id(root_row, root_filters)
        explicit_attempt_material_id = _safe_text(attempt_filters.get("material_job_id"))
        explicit_root_material_id = _safe_text(root_filters.get("material_job_id"))
        if (
            (explicit_attempt_material_id or explicit_root_material_id)
            and explicit_attempt_material_id != explicit_root_material_id
        ):
            _reject_conflict(
                "effective_lineage_material_job_mismatch",
                "补跑尝试 filters.material_job_id 与根任务冻结材料身份不一致",
                diagnostic={
                    **diag_base,
                    "expected_material_job_id": explicit_root_material_id,
                    "attempt_material_job_id": explicit_attempt_material_id,
                },
            )
        attempt_material_id = _safe_text(lineage.get("material_job_id")) or explicit_attempt_material_id
        if not attempt_material_id or attempt_material_id != expected_material_id:
            _reject_conflict(
                "effective_lineage_material_job_mismatch",
                "补跑尝试 material_job_id 与根任务冻结材料身份不一致",
                diagnostic={
                    **diag_base,
                    "expected_material_job_id": expected_material_id,
                    "attempt_material_job_id": attempt_material_id,
                },
            )

    # 5. 冻结评估快照哈希与临床来源快照一致
    root_snap_hash = compute_evaluation_snapshot_hash(root_filters)
    attempt_snap_hash = compute_evaluation_snapshot_hash(attempt_filters)
    if attempt_snap_hash != root_snap_hash:
        _reject_conflict(
            "effective_lineage_evaluation_snapshot_mismatch",
            "补跑尝试冻结评估快照与根任务不一致",
            diagnostic={
                **diag_base,
                "root_snapshot_hash": root_snap_hash,
                "attempt_snapshot_hash": attempt_snap_hash,
            },
        )
    if attempt_id != root_id:
        lineage = attempt_filters.get("retry_lineage") or {}
        if (
            "original_evaluation_snapshot_hash" in lineage
            and isinstance(lineage.get("original_evaluation_snapshot_hash"), str)
            and lineage.get("original_evaluation_snapshot_hash") != root_snap_hash
        ):
            _reject_conflict(
                "effective_lineage_evaluation_snapshot_mismatch",
                "retry_lineage.original_evaluation_snapshot_hash 与根任务快照不一致",
                diagnostic=diag_base,
            )

    if _clinical_source_signature(attempt_filters) != _clinical_source_signature(root_filters):
        _reject_conflict(
            "effective_lineage_clinical_source_mismatch",
            "补跑尝试临床来源快照与根任务不一致",
            diagnostic=diag_base,
        )

    # 6. 病例三坐标必须属于根任务冻结病例集合
    attempt_refs = _safe_case_refs(attempt_filters.get("record_refs"))
    if not attempt_refs:
        _reject_conflict(
            "effective_lineage_case_identity_missing",
            "补跑尝试缺少有效病例三坐标",
            diagnostic=diag_base,
        )
    if root_record_refs and not set(attempt_refs).issubset(root_record_refs):
        _reject_conflict(
            "effective_lineage_case_out_of_scope",
            "补跑尝试包含根任务范围外病例",
            diagnostic=diag_base,
        )

    # 7. 补跑规则必须属于原根任务冻结交付范围
    attempt_rules = _ordered_unique_upper(
        [
            *list(attempt_filters.get("rule_ids") or []),
            *list(attempt_filters.get("scoped_customer_rule_ids") or []),
        ]
    )
    attempt_rule_map = attempt_filters.get("record_rule_map")
    for ref in attempt_refs:
        expected_for_case = set(expected_rules_by_case.get(ref) or ())
        if not expected_for_case:
            _reject_conflict(
                "effective_lineage_case_scope_missing",
                "根任务缺少该病例的冻结规则范围",
                diagnostic=diag_base,
            )
        if isinstance(attempt_rule_map, Mapping) and attempt_rule_map:
            case_rules_raw = attempt_rule_map.get(ref.as_key(), attempt_rule_map.get(ref.visit_id))
            case_rules = (
                _ordered_unique_upper(case_rules_raw)
                if isinstance(case_rules_raw, (list, tuple))
                else attempt_rules
            )
        else:
            case_rules = attempt_rules
        if not set(case_rules).issubset(expected_for_case):
            _reject_conflict(
                "effective_lineage_rule_out_of_scope",
                "补跑规则超出原根任务冻结范围",
                diagnostic={
                    **diag_base,
                    "unexpected_rules": sorted(set(case_rules) - expected_for_case),
                },
            )


@dataclass(frozen=True)
class CaseEffectiveResult:
    """单个病例在同源补跑血缘中的权威有效收敛视图。"""

    ref: CaseRef
    expected_rule_ids: Tuple[str, ...]
    effective_items: Tuple[Dict[str, Any], ...]
    remaining_failures: Tuple[Dict[str, Any], ...]
    remaining_failed_rule_ids: Tuple[str, ...]
    missing_rule_ids: Tuple[str, ...]
    origin_job_by_rule: Dict[str, str]
    is_converged: bool
    converged_job_id: str

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "expected_rule_count": len(self.expected_rule_ids),
            "effective_completed_rule_count": len(self.effective_items),
            "remaining_failed_rule_count": len(self.remaining_failed_rule_ids),
            "missing_rule_count": len(self.missing_rule_ids),
            "effective_rule_ids": [
                rule_id_from_mapping(item) for item in self.effective_items
            ],
            "remaining_failed_rule_ids": list(self.remaining_failed_rule_ids),
            "missing_rule_ids": list(self.missing_rule_ids),
            "converged": self.is_converged,
            "converged_job_id": self.converged_job_id,
            "origin_job_by_rule": dict(self.origin_job_by_rule),
        }


@dataclass(frozen=True)
class EffectiveLineageLedger:
    """整条同源补跑血缘的有效结果合并与收敛账本。"""

    root_job_id: str
    anchor_job_id: str
    current_job_id: str
    latest_job_id: str
    attempt_count: int
    root_scope_filters: Dict[str, Any]
    original_record_refs: Tuple[CaseRef, ...]
    cases: Dict[CaseRef, CaseEffectiveResult]
    material_job_id: str = ""
    evaluation_snapshot_hash: str = ""

    @property
    def converged_record_count(self) -> int:
        return sum(1 for case in self.cases.values() if case.is_converged)

    @property
    def partial_record_count(self) -> int:
        return sum(
            1
            for case in self.cases.values()
            if not case.is_converged and bool(case.effective_items)
        )

    @property
    def failed_record_count(self) -> int:
        return sum(
            1
            for case in self.cases.values()
            if not case.is_converged and not case.effective_items
        )

    @property
    def total_expected_rule_count(self) -> int:
        return sum(len(case.expected_rule_ids) for case in self.cases.values())

    @property
    def effective_completed_rule_count(self) -> int:
        return sum(len(case.effective_items) for case in self.cases.values())

    @property
    def remaining_failed_rule_count(self) -> int:
        return sum(len(case.remaining_failed_rule_ids) for case in self.cases.values())

    @property
    def is_fully_converged(self) -> bool:
        return bool(self.cases) and all(case.is_converged for case in self.cases.values())

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": EFFECTIVE_LINEAGE_SCHEMA_VERSION,
            "root_job_id": self.root_job_id,
            "anchor_job_id": self.anchor_job_id,
            "current_job_id": self.current_job_id,
            "latest_job_id": self.latest_job_id,
            "attempt_count": self.attempt_count,
            "total_records": len(self.original_record_refs),
            "converged_record_count": self.converged_record_count,
            "partial_record_count": self.partial_record_count,
            "failed_record_count": self.failed_record_count,
            "total_expected_rule_count": self.total_expected_rule_count,
            "effective_completed_rule_count": self.effective_completed_rule_count,
            "remaining_failed_rule_count": self.remaining_failed_rule_count,
            "is_fully_converged": self.is_fully_converged,
            "cases": {
                ref.as_key(): case.to_summary_dict()
                for ref, case in self.cases.items()
            },
        }

    def to_effective_result_summary(self) -> Dict[str, Any]:
        """脱敏汇总（不含患者/就诊明文坐标），供批任务摘要与客户投影安全展示。"""

        return {
            "schema_version": EFFECTIVE_LINEAGE_SCHEMA_VERSION,
            "root_job_id": self.root_job_id,
            "latest_job_id": self.latest_job_id,
            "attempt_count": self.attempt_count,
            "total_records": len(self.original_record_refs),
            "converged_record_count": self.converged_record_count,
            "partial_record_count": self.partial_record_count,
            "failed_record_count": self.failed_record_count,
            "total_expected_rule_count": self.total_expected_rule_count,
            "effective_completed_rule_count": self.effective_completed_rule_count,
            "remaining_failed_rule_count": self.remaining_failed_rule_count,
            "is_fully_converged": self.is_fully_converged,
        }

    def converged_envelope_items_for_refs(
        self,
        refs: Sequence[CaseRef],
    ) -> Tuple[List[Dict[str, Any]], List[CaseRef]]:
        """仅返回指定病例子集中已达到根任务完整范围的收敛结果项与病例清单。"""

        selected_items: List[Dict[str, Any]] = []
        selected_refs: List[CaseRef] = []
        seen: set[CaseRef] = set()
        for ref in refs:
            if ref in seen:
                continue
            seen.add(ref)
            case = self.cases.get(ref)
            if case is None or not case.is_converged:
                continue
            selected_refs.append(ref)
            selected_items.extend(dict(item) for item in case.effective_items)
        return selected_items, selected_refs

    def effective_items_and_failures_for_refs(
        self,
        refs: Sequence[CaseRef],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """返回指定病例子集的合并有效结果与剩余失败项（严格按病例/规则冻结顺序）。"""

        merged_items: List[Dict[str, Any]] = []
        merged_failures: List[Dict[str, Any]] = []
        seen: set[CaseRef] = set()
        for ref in refs:
            if ref in seen:
                continue
            seen.add(ref)
            case = self.cases.get(ref)
            if case is None:
                continue
            merged_items.extend(dict(item) for item in case.effective_items)
            merged_failures.extend(dict(failure) for failure in case.remaining_failures)
        return merged_items, merged_failures


def load_lineage_rows(
    session: Session,
    batch_job_table: Table,
    *,
    root_job_id: str,
    created_by: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """按 root_job_id 加载同血缘的所有任务行，按 (attempt, created_at, id) 升序排列。"""

    normalized_root = _safe_text(root_job_id)
    if not normalized_root:
        return []
    clauses = [
        or_(
            batch_job_table.c.id == normalized_root,
            batch_job_table.c.filters_json.contains(normalized_root),
        )
    ]
    if created_by:
        clauses.append(batch_job_table.c.created_by == created_by)
    raw_rows = (
        session.execute(select(batch_job_table).where(and_(*clauses)))
        .mappings()
        .all()
    )
    matched: List[Tuple[int, str, str, Dict[str, Any]]] = []
    for raw in raw_rows:
        row = dict(raw)
        jid = _safe_text(row.get("id"))
        filters = _parse_job_filters(row)
        lineage = filters.get("retry_lineage")
        if jid == normalized_root:
            attempt = _attempt_number(row, filters)
            matched.append((attempt, _created_at_sort_value(row), jid, row))
        elif isinstance(lineage, Mapping) and _safe_text(lineage.get("root_job_id")) == normalized_root:
            attempt = _attempt_number(row, filters)
            matched.append((attempt, _created_at_sort_value(row), jid, row))
    matched.sort(key=lambda item: (item[0], item[1], item[2]))
    return [row for _, _, _, row in matched]


def _resolve_ancestor_chain(
    rows_by_id: Mapping[str, Mapping[str, Any]],
    *,
    target_job_id: str,
    expected_root_job_id: str,
) -> List[Dict[str, Any]]:
    """从 target_job_id 沿 source_job_id 回溯到根任务，防环并保证精确血缘链路。"""

    chain: List[Dict[str, Any]] = []
    seen: set[str] = set()
    cursor_id = _safe_text(target_job_id)
    while cursor_id:
        if cursor_id in seen or len(seen) >= _MAX_LINEAGE_DEPTH:
            _reject_conflict(
                "effective_lineage_cycle_or_depth_invalid",
                "补跑血缘存在环路或深度超限",
                diagnostic={"root_job_id": expected_root_job_id, "job_id": cursor_id},
            )
        row = rows_by_id.get(cursor_id)
        if row is None:
            _reject_conflict(
                "effective_lineage_source_unavailable",
                "补跑血缘中的前序任务不存在或不可读",
                diagnostic={"root_job_id": expected_root_job_id, "missing_job_id": cursor_id},
            )
        seen.add(cursor_id)
        chain.append(dict(row))
        if cursor_id == expected_root_job_id:
            break
        filters = _parse_job_filters(row)
        lineage = filters.get("retry_lineage")
        if not isinstance(lineage, Mapping):
            _reject_conflict(
                "effective_lineage_broken_chain",
                "补跑任务缺少前序血缘链接",
                diagnostic={"root_job_id": expected_root_job_id, "job_id": cursor_id},
            )
        cursor_id = _safe_text(lineage.get("source_job_id"))
    chain.reverse()
    if not chain or _safe_text(chain[0].get("id")) != expected_root_job_id:
        _reject_conflict(
            "effective_lineage_root_unreachable",
            "补跑血缘无法回溯到指定根任务",
            diagnostic={"root_job_id": expected_root_job_id, "target_job_id": target_job_id},
        )
    return chain


def _select_anchor_segment(chain: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """若链中存在手动全量重跑尝试，以最近一次全量重跑作为合并锚点。"""

    anchor_idx = 0
    for idx, row in enumerate(chain):
        if idx == 0:
            continue
        filters = _parse_job_filters(row)
        if not _is_incremental_retry_filters(filters):
            anchor_idx = idx
    return list(chain[anchor_idx:])


def compute_effective_lineage(
    *,
    lineage_rows: Sequence[Mapping[str, Any]],
    root_job_id: str,
    target_job_id: Optional[str] = None,
    current_attempt_override: Optional[Mapping[str, Any]] = None,
    all_rows_by_id: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> EffectiveLineageLedger:
    """核心合并引擎：校验同源资格，按时间序合并有效成功项并统计每病例收敛进度。

    - 若指定 ``target_job_id``：仅沿 ``root -> ... -> target_job_id`` 血缘链路计算截至该尝试的状态；
    - 否则：在整条 ``root_job_id`` 血缘的所有已终结（completed/failed）尝试上计算最新收敛态；
    - ``current_attempt_override`` 用于 ``complete_batch_job`` 事务提交前注入当前正在落盘的尝试产物。
    """

    rows_by_id: Dict[str, Dict[str, Any]] = {
        _safe_text(row.get("id")): dict(row)
        for row in lineage_rows
        if _safe_text(row.get("id"))
    }
    if current_attempt_override is not None:
        override_id = _safe_text(current_attempt_override.get("id"))
        if override_id:
            rows_by_id[override_id] = dict(current_attempt_override)

    verification_lookup: Dict[str, Mapping[str, Any]] = {}
    if all_rows_by_id is not None:
        verification_lookup.update(all_rows_by_id)
    verification_lookup.update(rows_by_id)

    normalized_root_id = _safe_text(root_job_id)
    if normalized_root_id not in rows_by_id:
        _reject_conflict(
            "effective_lineage_root_not_found",
            "根任务不存在，无法合并同源补跑结果",
            diagnostic={"root_job_id": normalized_root_id},
        )

    if target_job_id:
        raw_chain = _resolve_ancestor_chain(
            rows_by_id,
            target_job_id=_safe_text(target_job_id),
            expected_root_job_id=normalized_root_id,
        )
        chain = _select_anchor_segment(raw_chain)
    else:
        ordered = sorted(
            rows_by_id.values(),
            key=lambda row: (
                _attempt_number(row, _parse_job_filters(row)),
                _created_at_sort_value(row),
                _safe_text(row.get("id")),
            ),
        )
        # 仅保留已终结（completed / failed）或根任务参与全链汇总
        terminal_chain = [
            row
            for row in ordered
            if _safe_text(row.get("id")) == normalized_root_id
            or _safe_text(row.get("status")).lower() in {"completed", "failed"}
        ]
        chain = _select_anchor_segment(terminal_chain)

    anchor_row = chain[0]
    anchor_id = _safe_text(anchor_row.get("id"))
    anchor_filters = _parse_job_filters(anchor_row)
    root_row = rows_by_id[normalized_root_id]
    root_filters = _parse_job_filters(root_row)
    root_scope_filters = extract_root_scope_filters(anchor_filters, root_filters=root_filters)

    original_refs = tuple(_safe_case_refs(root_scope_filters.get("record_refs")))
    if not original_refs:
        _reject_conflict(
            "effective_lineage_root_records_missing",
            "根任务缺少冻结病例三坐标",
            diagnostic={"root_job_id": normalized_root_id},
        )
    original_ref_set = set(original_refs)
    expected_rules_by_case: Dict[CaseRef, Tuple[str, ...]] = {}
    for ref in original_refs:
        try:
            expected_rules_by_case[ref] = tuple(resolve_case_expected_rules(root_scope_filters, ref))
        except ValueError:
            _reject_conflict(
                "effective_lineage_root_scope_invalid",
                "根任务冻结规则范围无效",
                diagnostic={"root_job_id": normalized_root_id},
            )

    confirmed_items: Dict[CaseRef, Dict[str, Dict[str, Any]]] = {ref: {} for ref in original_refs}
    origin_job_by_case_rule: Dict[CaseRef, Dict[str, str]] = {ref: {} for ref in original_refs}
    latest_failures: Dict[CaseRef, Dict[str, Dict[str, Any]]] = {ref: {} for ref in original_refs}
    material_failures_by_case: Dict[CaseRef, Dict[str, Any]] = {}
    case_material_fingerprint: Dict[CaseRef, str] = {}
    converged_job_id_by_case: Dict[CaseRef, str] = {}

    latest_job_id = anchor_id
    attempt_count = 0

    for attempt_row in chain:
        attempt_id = _safe_text(attempt_row.get("id"))
        attempt_status = _safe_text(attempt_row.get("status")).lower()
        is_override = (
            current_attempt_override is not None
            and attempt_id == _safe_text(current_attempt_override.get("id"))
        )
        if not is_override and attempt_status not in {"completed", "failed"}:
            # 未完成的尝试（queued/running/canceled）绝不污染已确认有效结果
            continue

        attempt_filters = _parse_job_filters(attempt_row)
        verify_attempt_eligibility(
            root_row=root_row,
            root_filters=root_filters,
            attempt_row=attempt_row,
            attempt_filters=attempt_filters,
            expected_root_job_id=normalized_root_id,
            root_record_refs=original_ref_set,
            expected_rules_by_case=expected_rules_by_case,
            rows_by_id=verification_lookup,
        )
        attempt_count += 1
        latest_job_id = attempt_id

        attempt_items = _parse_job_items(attempt_row)
        attempt_failures = _parse_job_failures(attempt_row)

        for raw_item in attempt_items:
            ref = CaseRef.from_mapping(raw_item)
            if not all(ref) or ref not in original_ref_set:
                _reject_conflict(
                    "effective_lineage_item_case_out_of_scope",
                    "补跑结果项病例不在根任务冻结范围内",
                    diagnostic={"root_job_id": normalized_root_id, "attempt_job_id": attempt_id},
                )
            rule_id = rule_id_from_mapping(raw_item)
            expected_set = set(expected_rules_by_case[ref])
            if not rule_id or rule_id not in expected_set:
                _reject_conflict(
                    "effective_lineage_item_rule_out_of_scope",
                    "补跑结果项规则不在根任务冻结范围内",
                    diagnostic={
                        "root_job_id": normalized_root_id,
                        "attempt_job_id": attempt_id,
                        "rule_id": rule_id,
                    },
                )
            if not _is_valid_deliverable_item(raw_item):
                continue

            item_fp = _item_material_fingerprint(raw_item)
            if item_fp:
                prev_fp = case_material_fingerprint.get(ref)
                if prev_fp and prev_fp != item_fp:
                    _reject_conflict(
                        "effective_lineage_material_fingerprint_conflict",
                        "同一病例跨轮次材料指纹不一致，拒绝混拼结果",
                        diagnostic={
                            "root_job_id": normalized_root_id,
                            "attempt_job_id": attempt_id,
                            "rule_id": rule_id,
                        },
                    )
                case_material_fingerprint[ref] = item_fp

            # 核心不变量：已确认成功的有效规则永不被后续失败、迟到旧轮或重复投递覆盖！
            if rule_id in confirmed_items[ref]:
                continue

            origin_id = _safe_text(raw_item.get("origin_job_id")) or attempt_id
            stamped_item = {
                **dict(raw_item),
                "origin_job_id": origin_id,
            }
            confirmed_items[ref][rule_id] = stamped_item
            origin_job_by_case_rule[ref][rule_id] = origin_id
            latest_failures[ref].pop(rule_id, None)
            material_failures_by_case.pop(ref, None)

            if (
                ref not in converged_job_id_by_case
                and expected_set
                and set(confirmed_items[ref]) == expected_set
            ):
                converged_job_id_by_case[ref] = attempt_id

        for raw_failure in attempt_failures:
            ref = CaseRef.from_mapping(raw_failure)
            if not all(ref) or ref not in original_ref_set:
                _reject_conflict(
                    "effective_lineage_failure_case_out_of_scope",
                    "补跑失败项病例不在根任务冻结范围内",
                    diagnostic={"root_job_id": normalized_root_id, "attempt_job_id": attempt_id},
                )
            if is_material_capture_failure_row(raw_failure):
                if not confirmed_items[ref]:
                    material_failures_by_case[ref] = dict(raw_failure)
                continue
            rule_id = rule_id_from_mapping(raw_failure)
            expected_set = set(expected_rules_by_case[ref])
            if not rule_id or rule_id not in expected_set:
                _reject_conflict(
                    "effective_lineage_failure_rule_out_of_scope",
                    "补跑失败项规则不在根任务冻结范围内",
                    diagnostic={
                        "root_job_id": normalized_root_id,
                        "attempt_job_id": attempt_id,
                        "rule_id": rule_id,
                    },
                )
            # 核心不变量：已确认成功的有效规则永不被后续失败覆盖！
            if rule_id in confirmed_items[ref]:
                continue
            latest_failures[ref][rule_id] = dict(raw_failure)

    cases: Dict[CaseRef, CaseEffectiveResult] = {}
    for ref in original_refs:
        expected = expected_rules_by_case[ref]
        case_confirmed = confirmed_items[ref]
        case_failures_map = latest_failures[ref]
        ordered_items = tuple(
            case_confirmed[rule_id] for rule_id in expected if rule_id in case_confirmed
        )
        ordered_failures: List[Dict[str, Any]] = [
            case_failures_map[rule_id] for rule_id in expected if rule_id in case_failures_map
        ]
        if not ordered_items and not ordered_failures and ref in material_failures_by_case:
            ordered_failures.append(material_failures_by_case[ref])
        remaining_failed_rule_ids = tuple(
            rule_id for rule_id in expected if rule_id in case_failures_map
        )
        missing_rule_ids = tuple(
            rule_id for rule_id in expected if rule_id not in case_confirmed
        )
        is_converged = (
            bool(expected)
            and not missing_rule_ids
            and not remaining_failed_rule_ids
            and ref not in material_failures_by_case
        )
        cases[ref] = CaseEffectiveResult(
            ref=ref,
            expected_rule_ids=expected,
            effective_items=ordered_items,
            remaining_failures=tuple(ordered_failures),
            remaining_failed_rule_ids=remaining_failed_rule_ids,
            missing_rule_ids=missing_rule_ids,
            origin_job_by_rule=dict(origin_job_by_case_rule[ref]),
            is_converged=is_converged,
            converged_job_id=converged_job_id_by_case.get(ref, "") if is_converged else "",
        )

    current_id = _safe_text(target_job_id) or latest_job_id
    return EffectiveLineageLedger(
        root_job_id=normalized_root_id,
        anchor_job_id=anchor_id,
        current_job_id=current_id,
        latest_job_id=latest_job_id,
        attempt_count=attempt_count,
        root_scope_filters=root_scope_filters,
        original_record_refs=original_refs,
        cases=cases,
        material_job_id=_expected_root_material_job_id(root_row, root_filters),
        evaluation_snapshot_hash=compute_evaluation_snapshot_hash(root_filters),
    )


def compute_effective_lineage_for_completion(
    session: Session,
    *,
    batch_job_table: Table,
    current_row: Mapping[str, Any],
    current_filters: Mapping[str, Any],
    current_summary: Mapping[str, Any],
    current_items: Sequence[Mapping[str, Any]],
    current_failed_records: Sequence[Mapping[str, Any]],
    final_status: str,
) -> EffectiveLineageLedger:
    """在 complete_batch_job 事务内计算当前尝试落盘后的同源有效收敛账本。"""

    job_id = _safe_text(current_row.get("id"))
    created_by = _safe_text(current_row.get("created_by"))
    lineage = current_filters.get("retry_lineage")
    root_job_id = (
        _safe_text(lineage.get("root_job_id"))
        if isinstance(lineage, Mapping) and _safe_text(lineage.get("root_job_id"))
        else job_id
    )
    override_row = {
        **dict(current_row),
        "id": job_id,
        "status": final_status,
        "filters": dict(current_filters),
        "summary": dict(current_summary),
        "items": [dict(item) for item in current_items],
        "failed_records": [dict(row) for row in current_failed_records],
    }
    if root_job_id == job_id:
        # 根任务首轮落盘：零额外数据库读，直接在内存构建同口径有效账本。
        return compute_effective_lineage(
            lineage_rows=[override_row],
            root_job_id=root_job_id,
            target_job_id=job_id,
            current_attempt_override=override_row,
        )

    lineage_rows = load_lineage_rows(
        session,
        batch_job_table,
        root_job_id=root_job_id,
        created_by=created_by or None,
    )
    all_rows_by_id: Dict[str, Mapping[str, Any]] = {
        _safe_text(r.get("id")): r for r in lineage_rows if _safe_text(r.get("id"))
    }
    # 若根任务是某父任务的 child，resolve_material_job_id 需要能查到父任务行。
    root_row = all_rows_by_id.get(root_job_id)
    if root_row is not None:
        parent_id = _safe_text(root_row.get("parent_job_id"))
        if parent_id and parent_id not in all_rows_by_id:
            parent_row = (
                session.execute(
                    select(batch_job_table).where(batch_job_table.c.id == parent_id)
                )
                .mappings()
                .first()
            )
            if parent_row is not None:
                all_rows_by_id[parent_id] = dict(parent_row)

    return compute_effective_lineage(
        lineage_rows=lineage_rows,
        root_job_id=root_job_id,
        target_job_id=job_id,
        current_attempt_override=override_row,
        all_rows_by_id=all_rows_by_id,
    )


def load_effective_lineage_for_job(
    session: Session,
    *,
    batch_job_table: Table,
    job: Mapping[str, Any],
    whole_lineage: bool = False,
) -> Optional[EffectiveLineageLedger]:
    """只读加载指定任务或其整条同源血缘的有效收敛账本。"""

    job_id = _safe_text(job.get("id"))
    if not job_id:
        return None
    filters = _parse_job_filters(job)
    if _safe_text(filters.get("rule_set_key")) != LUXIAN_0609_RULE_SET_KEY:
        return None
    lineage = filters.get("retry_lineage")
    root_job_id = (
        _safe_text(lineage.get("root_job_id"))
        if isinstance(lineage, Mapping) and _safe_text(lineage.get("root_job_id"))
        else job_id
    )
    created_by = _safe_text(job.get("created_by")) or None
    rows = load_lineage_rows(
        session,
        batch_job_table,
        root_job_id=root_job_id,
        created_by=created_by,
    )
    if not rows:
        return None
    if not whole_lineage and root_job_id == job_id and len(rows) == 1:
        return None
    all_rows_by_id: Dict[str, Mapping[str, Any]] = {
        _safe_text(r.get("id")): r for r in rows if _safe_text(r.get("id"))
    }
    root_row = all_rows_by_id.get(root_job_id)
    if root_row is not None:
        parent_id = _safe_text(root_row.get("parent_job_id"))
        if parent_id and parent_id not in all_rows_by_id:
            parent_row = (
                session.execute(
                    select(batch_job_table).where(batch_job_table.c.id == parent_id)
                )
                .mappings()
                .first()
            )
            if parent_row is not None:
                all_rows_by_id[parent_id] = dict(parent_row)
    return compute_effective_lineage(
        lineage_rows=rows,
        root_job_id=root_job_id,
        target_job_id=None if whole_lineage else job_id,
        all_rows_by_id=all_rows_by_id,
    )


def read_effective_partial_record(
    session: Session,
    *,
    batch_job_table: Table,
    job_id: str,
    ref: CaseRef,
    projection_key: str,
    projector: Callable[[Dict[str, Any]], Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """通过 effective_result_ledger 为中间补跑轮次（如 J1 2/3）构造统一单病例读回结果。"""

    from .canonical_result_store import keyed_ref, validated_customer_explanation

    row = (
        session.execute(select(batch_job_table).where(batch_job_table.c.id == job_id))
        .mappings()
        .first()
    )
    if row is None:
        return None
    job_dict = dict(row)
    filters = _parse_job_filters(job_dict)
    lineage = filters.get("retry_lineage")
    if not isinstance(lineage, Mapping) or not _safe_text(lineage.get("root_job_id")):
        return None

    ledger = load_effective_lineage_for_job(
        session,
        batch_job_table=batch_job_table,
        job=job_dict,
        whole_lineage=False,
    )
    if ledger is None:
        return None
    case = ledger.cases.get(ref)
    if case is None:
        return None

    items = [dict(item) for item in case.effective_items]
    failures = [dict(failure) for failure in case.remaining_failures]
    expected_rules = list(case.expected_rule_ids)

    reconciled = reconcile_case_scope(
        items=items,
        failures=failures,
        ref=ref,
        expected_rules=expected_rules,
        allow_complete_without_failures=case.is_converged,
        preparation_identities_valid=True,
    )
    if reconciled.status == "material_failed":
        return {**dict(reconciled.material_failure), "items": []}

    failed_rules = list(reconciled.failed_rule_ids)
    safe_failures = [{"rule_id": rule_id} for rule_id in failed_rules]
    record_ref = keyed_ref("rec", ref.as_key(), hmac_key=projection_key)
    projected: List[Dict[str, Any]] = []
    for item in items:
        try:
            validated_customer_explanation(
                item,
                rule_id=rule_id_from_mapping(item),
                status=_safe_text(item.get("status")),
            )
            public = projector(item)
        except (KeyError, ValueError):
            raise ValueError("saved_partial_result_invalid") from None
        public["record_ref"] = record_ref
        projected.append(public)

    return {
        "record_ref": record_ref,
        "items": projected,
        "execution_status": "completed" if reconciled.status == "complete" else reconciled.status,
        "failed_rule_ids": failed_rules,
        "failed_rule_count": len(failed_rules),
        "failed_rules": safe_failures,
        "completed_rule_count": len(projected),
        "raw_failures": failures,
        "expected_rule_ids": expected_rules,
    }


def merge_legacy_retry_attempt_items(
    *,
    base_items: Sequence[Mapping[str, Any]],
    base_failures: Sequence[Mapping[str, Any]],
    retry_items: Sequence[Mapping[str, Any]],
    retry_failures: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """旧同 ID 重试路径（无 source_job_id）复用的确定性合并逻辑。

    保证：
    1. 只允许补跑结果替换原待补跑失败对；
    2. 已确认成功的 base_items 永不被后续失败或重复条目覆盖；
    3. 范围外或冲突条目显式抛出 ValueError 拒绝。
    """

    def _result_key(value: Mapping[str, Any]) -> Tuple[str, str, str, str]:
        case_ref = CaseRef.from_mapping(value)
        return (*case_ref, rule_id_from_mapping(value))

    pending = {_result_key(value): dict(value) for value in base_failures}
    if any(not all(key) for key in pending):
        raise ValueError("失败规则补跑合并缺少完整病例三坐标或规则号")

    confirmed_keys: set[Tuple[str, str, str, str]] = set()
    merged_items: List[Dict[str, Any]] = []
    for raw_base in base_items:
        item = dict(raw_base)
        key = _result_key(item)
        if all(key):
            confirmed_keys.add(key)
        merged_items.append(item)

    retried_items: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    retried_failures: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for raw_item in retry_items:
        item = dict(raw_item)
        key = _result_key(item)
        if key not in pending:
            raise ValueError("失败规则补跑返回了范围外的临床结果")
        if key in retried_items:
            raise ValueError("失败规则补跑对同一病例规则返回了重复结果")
        if key in confirmed_keys:
            continue
        retried_items[key] = item
    for raw_failure in retry_failures:
        failure = dict(raw_failure)
        key = _result_key(failure)
        if key not in pending:
            raise ValueError("失败规则补跑返回了范围外的失败项")
        if key in retried_failures:
            raise ValueError("失败规则补跑对同一病例规则返回了重复失败项")
        if key in confirmed_keys:
            continue
        retried_failures[key] = failure
    if set(retried_items) & set(retried_failures):
        raise ValueError("失败规则补跑对同一病例规则同时返回结果和失败")

    merged_items.extend(retried_items.values())
    merged_failures = [
        retried_failures.get(key, original)
        for key, original in pending.items()
        if key not in retried_items and key not in confirmed_keys
    ]
    return merged_items, merged_failures


def project_safe_effective_result_summary(raw_summary: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """把有效收敛账本摘要投影为不含明文病历坐标的客户安全统计。"""

    raw = raw_summary.get("effective_result_summary")
    if not isinstance(raw, Mapping) and isinstance(raw_summary.get("effective_lineage"), Mapping):
        raw = raw_summary.get("effective_lineage")
    if not isinstance(raw, Mapping) or not _safe_text(raw.get("root_job_id")):
        return None
    return {
        "schema_version": _safe_text(raw.get("schema_version"), EFFECTIVE_LINEAGE_SCHEMA_VERSION),
        "root_job_id": _safe_text(raw.get("root_job_id")),
        "latest_job_id": _safe_text(raw.get("latest_job_id") or raw.get("current_job_id")),
        "attempt_count": max(0, _to_int(raw.get("attempt_count"))),
        "total_records": max(0, _to_int(raw.get("total_records"))),
        "converged_record_count": max(0, _to_int(raw.get("converged_record_count"))),
        "partial_record_count": max(0, _to_int(raw.get("partial_record_count"))),
        "failed_record_count": max(0, _to_int(raw.get("failed_record_count"))),
        "total_expected_rule_count": max(0, _to_int(raw.get("total_expected_rule_count"))),
        "effective_completed_rule_count": max(0, _to_int(raw.get("effective_completed_rule_count"))),
        "remaining_failed_rule_count": max(0, _to_int(raw.get("remaining_failed_rule_count"))),
        "is_fully_converged": bool(raw.get("is_fully_converged")),
    }


def overlay_effective_retry_view(
    session: Session,
    *,
    batch_job_table: Table,
    job: Dict[str, Any],
    include_items: bool = True,
) -> Dict[str, Any]:
    """只读叠加同源补跑有效账本视图：历史尝试 J0 保留原状并补充收敛摘要，补跑尝试 J1/J2 统一给出有效结果。"""

    from .failed_rule_retry import FAILED_RULE_RETRY_FILTER_KEY
    from .unprocessed_record_retry import UNPROCESSED_RECORD_RETRY_FILTER_KEY

    status = _safe_text(job.get("status")).lower()
    if status not in {"completed", "failed"}:
        return job
    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    if _safe_text(filters.get("rule_set_key")) != LUXIAN_0609_RULE_SET_KEY:
        return job

    lineage = filters.get("retry_lineage")
    is_retry_attempt = isinstance(lineage, Mapping) and bool(_safe_text(lineage.get("root_job_id")))
    is_unprocessed_retry = isinstance(filters.get(UNPROCESSED_RECORD_RETRY_FILTER_KEY), Mapping)
    is_incremental_retry = (
        is_retry_attempt
        and not is_unprocessed_retry
        and isinstance(filters.get(FAILED_RULE_RETRY_FILTER_KEY), Mapping)
    )
    summary = dict(job.get("summary") or {}) if isinstance(job.get("summary"), dict) else {}

    if not is_retry_attempt:
        if status != "failed" and "effective_result_summary" not in summary:
            return job
        try:
            whole_ledger = load_effective_lineage_for_job(
                session, batch_job_table=batch_job_table, job=job, whole_lineage=True
            )
        except EffectiveLineageConflictError:
            logger.warning(
                "根任务 %s 同源补跑血缘冲突，跳过有效收敛摘要叠加",
                _safe_text(job.get("id")),
                exc_info=True,
            )
            return job
        if whole_ledger is None or whole_ledger.attempt_count <= 1:
            return job
        return {
            **job,
            "summary": {
                **summary,
                "effective_result_summary": whole_ledger.to_effective_result_summary(),
            },
        }

    if not is_incremental_retry:
        return job
    if (
        status == "failed"
        and _safe_text(summary.get("execution_status")).lower() != "partial_failed"
        and not job.get("items")
    ):
        return job

    try:
        ledger = load_effective_lineage_for_job(
            session, batch_job_table=batch_job_table, job=job, whole_lineage=False
        )
    except EffectiveLineageConflictError as exc:
        logger.warning(
            "补跑任务 %s 同源合并资格冲突，拒绝混拼: reason_code=%s",
            _safe_text(job.get("id")),
            exc.reason_code,
        )
        return {
            **job,
            "summary": {
                **summary,
                "effective_lineage_conflict": {
                    "reason_code": exc.reason_code,
                    "diagnostic": exc.diagnostic,
                },
            },
        }
    if ledger is None:
        return job

    next_summary = {
        **summary,
        "effective_lineage": ledger.to_summary_dict(),
        "effective_result_summary": ledger.to_effective_result_summary(),
    }
    if not include_items:
        return {**job, "summary": next_summary}

    current_refs = _safe_case_refs(filters.get("record_refs"))
    target_refs = current_refs or list(ledger.original_record_refs)
    merged_items, merged_failures = ledger.effective_items_and_failures_for_refs(target_refs)
    status_counts: Dict[str, int] = {}
    issue_record_keys: set[str] = set()
    paused_count = 0
    for item in merged_items:
        item_status = _safe_text(item.get("status") or item.get("result_status")).lower()
        if item_status:
            status_counts[item_status] = status_counts.get(item_status, 0) + 1
        if item_status == "not_executed":
            paused_count += 1
        if item_status == "non_compliant":
            ref_key = CaseRef.from_mapping(item).as_key()
            if ref_key:
                issue_record_keys.add(ref_key)
    confirmed_issue_count = status_counts.get("non_compliant", 0)
    next_summary["completed_rule_count"] = len(merged_items)
    next_summary["result_count"] = len(merged_items)
    next_summary["executable_result_count"] = max(0, len(merged_items) - paused_count)
    next_summary["paused_placeholder_count"] = paused_count
    next_summary["confirmed_issue_count"] = confirmed_issue_count
    next_summary["issue_records"] = len(issue_record_keys)
    next_summary["data_quality_gap_count"] = status_counts.get("data_gap", 0)
    next_summary["status_counts"] = status_counts
    next_summary["result_status_counts"] = dict(status_counts)
    next_summary["failed_rule_count"] = len(merged_failures)
    next_summary["failed_rule_ids"] = sorted(
        {
            _safe_text(row.get("rule_id") or row.get("rule_code")).upper()
            for row in merged_failures
            if _safe_text(row.get("rule_id") or row.get("rule_code"))
        }
    )
    expected_rule_ids_union: set[str] = set()
    for target_ref in target_refs:
        if target_ref in ledger.cases:
            expected_rule_ids_union.update(ledger.cases[target_ref].expected_rule_ids)
    if expected_rule_ids_union:
        expected_total = len(expected_rule_ids_union)
        next_summary["rule_count"] = expected_total
        next_summary["customer_rule_count"] = expected_total
        next_summary["execution_rule_count"] = max(0, expected_total - paused_count)
    if status == "failed":
        next_summary["execution_status"] = "partial_failed" if merged_items else "failed"
    return {
        **job,
        "items": merged_items,
        "failed_records": merged_failures,
        "summary": next_summary,
    }


@dataclass(frozen=True)
class CompletionConvergencePlan:
    """complete_batch_job 使用的有效结果收敛落盘计划。"""

    is_incremental_retry: bool
    ledger: Optional[EffectiveLineageLedger]
    effective_scope: Optional[Dict[str, Any]]
    converged_items: Tuple[Dict[str, Any], ...]
    converged_refs: Tuple[CaseRef, ...]


def resolve_completion_convergence(
    session: Session,
    *,
    batch_job_table: Table,
    row: Mapping[str, Any],
    filters: Mapping[str, Any],
    summary: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    failed_records: Sequence[Mapping[str, Any]],
    final_status: str,
    execution_failed: bool,
    parent_job_id: str,
    recovery_baseline: Any,
    merged_record_refs: Optional[Sequence[CaseRef]],
) -> CompletionConvergencePlan:
    """统一解析 complete_batch_job 的同源资格校验、有效合并与收敛信封范围。"""

    from .failed_rule_retry import FAILED_RULE_RETRY_FILTER_KEY
    from .unprocessed_record_retry import UNPROCESSED_RECORD_RETRY_FILTER_KEY

    if _safe_text(filters.get("rule_set_key")) != LUXIAN_0609_RULE_SET_KEY or recovery_baseline is not None:
        return CompletionConvergencePlan(False, None, None, (), ())

    retry_lineage_meta = filters.get("retry_lineage")
    is_unprocessed_retry = isinstance(filters.get(UNPROCESSED_RECORD_RETRY_FILTER_KEY), Mapping)
    has_retry_lineage_root = (
        isinstance(retry_lineage_meta, Mapping)
        and bool(_safe_text(retry_lineage_meta.get("root_job_id")))
        and not is_unprocessed_retry
    )
    if has_retry_lineage_root:
        orig_rules = {
            _safe_text(r).upper()
            for r in (
                retry_lineage_meta.get("original_scoped_customer_rule_ids")
                or retry_lineage_meta.get("original_rule_ids")
                or ()
            )
            if _safe_text(r)
        }
        curr_rules = {
            _safe_text(r).upper()
            for r in (filters.get("scoped_customer_rule_ids") or filters.get("rule_ids") or ())
            if _safe_text(r)
        }
        is_incremental = isinstance(filters.get(FAILED_RULE_RETRY_FILTER_KEY), Mapping) or (
            bool(orig_rules) and bool(curr_rules) and curr_rules < orig_rules
        )
        ledger = compute_effective_lineage_for_completion(
            session,
            batch_job_table=batch_job_table,
            current_row=row,
            current_filters=filters,
            current_summary=summary,
            current_items=items,
            current_failed_records=failed_records,
            final_status=final_status,
        )
        if not is_incremental:
            return CompletionConvergencePlan(False, ledger, None, (), ())
        target_refs = (
            list(merged_record_refs)
            if merged_record_refs is not None
            else _safe_case_refs(filters.get("record_refs"))
        )
        converged_items, converged_refs = ledger.converged_envelope_items_for_refs(target_refs)
        effective_scope = (
            build_effective_result_rule_scope(
                root_scope_filters=ledger.root_scope_filters,
                converged_refs=converged_refs,
            )
            if converged_refs
            else None
        )
        return CompletionConvergencePlan(
            True,
            ledger,
            effective_scope,
            tuple(converged_items),
            tuple(converged_refs),
        )

    if execution_failed and not parent_job_id and _safe_case_refs(filters.get("record_refs")):
        try:
            ledger = compute_effective_lineage_for_completion(
                session,
                batch_job_table=batch_job_table,
                current_row=row,
                current_filters=filters,
                current_summary=summary,
                current_items=items,
                current_failed_records=failed_records,
                final_status=final_status,
            )
        except EffectiveLineageConflictError:
            ledger = None
        return CompletionConvergencePlan(False, ledger, None, (), ())

    return CompletionConvergencePlan(False, None, None, (), ())


def is_converged_partial_retry_envelope(
    *,
    filters: Mapping[str, Any],
    case_ref: CaseRef,
    envelope_result_count: int,
) -> bool:
    """判断失败/部分失败补跑任务上某病例的 Canonical Envelope 是否已按根任务原始范围完整收敛。"""
    if envelope_result_count <= 0 or not isinstance(filters, Mapping):
        return False
    retry_lineage_meta = filters.get("retry_lineage")
    if not (
        isinstance(retry_lineage_meta, Mapping)
        and retry_lineage_meta.get("original_scoped_customer_rule_ids")
    ):
        return False
    from .partial_record_read import saved_record_rule_scope

    try:
        orig_scope = saved_record_rule_scope(filters, case_ref, allow_lineage_original=True)
    except (ValueError, TypeError):
        return False
    return bool(orig_scope and envelope_result_count >= len(orig_scope))


@dataclass(frozen=True)
class RecordResultCandidateScope:
    """单病例读回与病历池摘要共用的候选任务范围与收敛态解析结果。"""

    skip: bool
    result_rule_scope: List[str]
    result_scope_kind: str
    converged_envelope: bool = False


def resolve_record_result_candidate_scope(
    *,
    filters: Mapping[str, Any],
    case_ref: CaseRef,
    saved_partial_attempt: bool,
    envelope_result_count: int,
    converged_lineage_roots: set[str],
    load_attempt_state: Callable[[], Optional[Mapping[str, Any]]],
    allow_empty_scope_on_error: bool = False,
) -> RecordResultCandidateScope:
    """统一计算单病例读回与病历池摘要的候选规则范围、scope_kind 与血缘抢占隔离。"""
    from .failed_rule_retry import FAILED_RULE_RETRY_FILTER_KEY
    from .partial_record_read import saved_record_rule_scope

    effective_scope_meta = filters.get("effective_result_rule_scope")
    has_effective_scope = (
        isinstance(effective_scope_meta, Mapping)
        and _safe_text(effective_scope_meta.get("schema_version")) == "effective-result-scope-v1"
    )
    retry_lineage_meta = filters.get("retry_lineage")
    retry_root_id = (
        _safe_text(retry_lineage_meta.get("root_job_id"))
        if isinstance(retry_lineage_meta, Mapping)
        else ""
    )
    is_retry_with_original_scope = bool(
        isinstance(retry_lineage_meta, Mapping)
        and retry_lineage_meta.get("original_scoped_customer_rule_ids")
        and isinstance(filters.get(FAILED_RULE_RETRY_FILTER_KEY), Mapping)
    )
    allow_lineage_original = False
    converged_partial_envelope = False
    if not saved_partial_attempt and not has_effective_scope:
        if is_converged_partial_retry_envelope(
            filters=filters,
            case_ref=case_ref,
            envelope_result_count=envelope_result_count,
        ):
            allow_lineage_original = True
            converged_partial_envelope = True
    elif saved_partial_attempt and is_retry_with_original_scope:
        # 同血缘已有收敛完成的 Canonical Envelope 时，迟到或中断的失败轮次不可提升范围覆盖它。
        if retry_root_id and retry_root_id in converged_lineage_roots:
            return RecordResultCandidateScope(True, [], "unknown", False)
        attempt_state = load_attempt_state()
        attempt_items = (
            _safe_json_loads(attempt_state.get("items_json"), [])
            if isinstance(attempt_state, Mapping)
            else []
        )
        attempt_summary = (
            _safe_json_loads(attempt_state.get("summary_json"), {})
            if isinstance(attempt_state, Mapping)
            else {}
        )
        if (
            isinstance(attempt_summary, dict)
            and _safe_text(attempt_summary.get("execution_status")).lower() == "partial_failed"
            and isinstance(attempt_items, list)
            and bool(attempt_items)
        ):
            allow_lineage_original = True
    elif saved_partial_attempt and retry_root_id and retry_root_id in converged_lineage_roots:
        # 仅拦截已收敛血缘上的子集/迟到失败补跑尝试；用户显式发起的新一轮全量重跑保留其正常部分失败读回。
        orig_rules = {
            _safe_text(r).upper()
            for r in (
                (retry_lineage_meta or {}).get("original_scoped_customer_rule_ids")
                or (retry_lineage_meta or {}).get("original_rule_ids")
                or ()
            )
            if _safe_text(r)
        }
        curr_rules = {
            _safe_text(r).upper()
            for r in (filters.get("scoped_customer_rule_ids") or filters.get("rule_ids") or ())
            if _safe_text(r)
        }
        if (
            isinstance(filters.get(FAILED_RULE_RETRY_FILTER_KEY), Mapping)
            or (orig_rules and curr_rules and curr_rules < orig_rules)
        ):
            return RecordResultCandidateScope(True, [], "unknown", False)
    try:
        rule_scope = saved_record_rule_scope(
            filters,
            case_ref,
            allow_lineage_original=allow_lineage_original,
        )
    except (ValueError, TypeError):
        if allow_empty_scope_on_error:
            rule_scope = []
        else:
            return RecordResultCandidateScope(True, [], "unknown", False)
    if has_effective_scope or converged_partial_envelope:
        scope_kind = "full"
    elif filters.get("selected_rule_ids") or filters.get("record_rule_map"):
        scope_kind = "targeted"
    elif "selected_rule_ids" in filters:
        scope_kind = "full"
    else:
        scope_kind = "unknown"
    return RecordResultCandidateScope(
        skip=False,
        result_rule_scope=rule_scope,
        result_scope_kind=scope_kind,
        converged_envelope=bool(has_effective_scope or converged_partial_envelope),
    )
