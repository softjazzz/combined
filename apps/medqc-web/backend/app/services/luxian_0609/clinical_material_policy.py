"""当前质控只使用原始临床材料；历史证据解析不受此策略重写。"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from ..validation_material_source import is_explicitly_invalid_document_status

FRONTPAGE_SOURCE_KEYS = frozenset({"mr", "mr_surgery", "mr_diagnosis", "mr_bloodtrans", "mr_cost"})
CLINICAL_MATERIAL_POLICY_VERSION = "primary-clinical-documents-v1"


def _has_parseable_iso_datetime(value: Any) -> bool:
    if isinstance(value, datetime):
        return True
    raw = str(value or "").strip()
    if not raw:
        return False
    try:
        datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _has_valid_admission_record_in_materials(record: Mapping[str, Any]) -> bool:
    for key in ("materials", "content_only_materials"):
        items = record.get(key)
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("kind") or "").strip().lower() != "admission_record":
                continue
            state = str(item.get("state") or "active").strip().lower()
            if state != "active":
                continue
            data = item.get("data")
            if not isinstance(data, Mapping) or not data:
                continue
            if is_explicitly_invalid_document_status(data.get("document_status")):
                continue
            return True
    return False


def has_running_admission_basis(record: Mapping[str, Any]) -> tuple[bool, str]:
    """运行病历质控强制入院准入核验：冻结截面须具备有效入院记录或可靠入院登记时间之一。

    二者皆无时仅作观察并记录原因（missing_admission_basis），严禁进入执行器、模型或评价分母。
    """
    basis = record.get("admission_basis")
    if isinstance(basis, Mapping):
        if basis.get("eligible") is False or str(basis.get("type") or "").strip().lower() == "none":
            return False, "missing_admission_basis"

    has_reliable_time = _has_parseable_iso_datetime(record.get("qc_admission_datetime"))
    if not has_reliable_time and _has_parseable_iso_datetime(record.get("admission_at")):
        precision = str(record.get("admission_precision") or "").strip().lower()
        if precision in {"", "second"}:
            has_reliable_time = True

    has_valid_doc = bool(record.get("has_valid_admission_record") is True) or _has_valid_admission_record_in_materials(record)
    if not has_valid_doc and isinstance(basis, Mapping) and basis.get("eligible") is True:
        sources = basis.get("sources")
        if isinstance(sources, Sequence) and not isinstance(sources, (str, bytes)):
            normalized_sources = {str(s or "").strip().lower() for s in sources}
            if "admission_record" in normalized_sources:
                has_valid_doc = True

    if has_reliable_time or has_valid_doc:
        return True, ""
    return False, "missing_admission_basis"


def is_frontpage_source(source_key: str) -> bool:
    return source_key in FRONTPAGE_SOURCE_KEYS


def clinical_source_keys(source_keys: Iterable[str]) -> tuple[str, ...]:
    """排除策略不采用的来源，不伪造其为空或完整。"""
    return tuple(key for key in source_keys if not is_frontpage_source(key))


def primary_documents_only() -> bool:
    from .. import case_material_snapshot
    context = case_material_snapshot.context()
    return bool(context and context.get("clinical_material_policy") == CLINICAL_MATERIAL_POLICY_VERSION)


def clinical_record_scene(record: Mapping[str, Any]) -> str:
    """新任务的场景不继承列表中的首页出院标记。"""
    if "qc_admission_datetime" not in record:
        return str(record.get("scope") or "unknown").strip().lower()
    return str(record.get("qc_scope") or (
        "final" if record.get("qc_discharge_datetime") or record.get("qc_discharge_horizon_conflict")
        else "running" if record.get("qc_admission_datetime") else "unknown"
    )).strip().lower()


def frozen_clinical_scene(snapshot: Mapping[str, Any] | None) -> str | None:
    """只消费新任务已冻结的场景；旧快照无标识时不改其原读取路径。"""
    if not snapshot or snapshot.get("clinical_material_policy") != CLINICAL_MATERIAL_POLICY_VERSION:
        return None
    scene = snapshot.get("record_scene")
    if scene not in {"running", "final", "unknown"}:
        raise ValueError("invalid frozen clinical record scene")
    return str(scene)


def apply_frozen_clinical_scene(record: Mapping[str, Any], snapshot: Mapping[str, Any] | None) -> dict[str, Any]:
    scene = frozen_clinical_scene(snapshot)
    if scene is not None:
        from ..case_identity import CaseRef
        if CaseRef.from_mapping(record) != CaseRef.from_mapping(snapshot):
            raise ValueError("frozen clinical scene identity mismatch")
    return {**record, "scope": scene} if scene is not None else dict(record)
