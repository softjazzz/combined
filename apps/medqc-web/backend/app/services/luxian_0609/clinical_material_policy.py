"""当前质控只使用原始临床材料；历史证据解析不受此策略重写。"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ..validation_material_source import is_explicitly_invalid_document_status

FRONTPAGE_SOURCE_KEYS = frozenset({"mr", "mr_surgery", "mr_diagnosis", "mr_bloodtrans", "mr_cost"})
CLINICAL_MATERIAL_POLICY_VERSION = "primary-clinical-documents-v1"
_HOSPITAL_TZ = ZoneInfo("Asia/Shanghai")
_NON_EXECUTABLE_ROSTER_STATUSES = frozenset({"NEW", "POSSIBLE", "OUT", "LEAVING", "CONFLICT", "UNKNOWN", "OBSERVATION_ONLY"})
ADMISSION_R3_SECTION_FIELDS = (
    "chief_complaint",
    "history_of_present_illness",
    "past_history",
    "personal_history",
    "marital_delivery_history",
    "menstrual_history",
    "family_history",
    "allergy_history",
    "drug_allergy_history",
    "food_allergy_history",
    "vaccination_history",
    "checkup",
    "checkup_special",
    "assist_exam",
)
_ADMISSION_RECORD_CONTENT_FIELDS = (
    "record_content",
    *ADMISSION_R3_SECTION_FIELDS,
    "physical_exam",
    "admission_condition",
    "initial_diagnosis",
    "first_diagnosis",
    "primary_diagnosis",
    "content",
)


def _read_attr_or_key(obj: Any, field: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(field)
    return getattr(obj, field, None)


def is_valid_admission_record_content(record_or_data: Any) -> bool:
    """判定单条入院记录是否构成有效且非空的 A 类入院文书依据。

    - 明确删除/撤销/作废/取消或非文本异常状态直接拒绝（同时核验 document_status / documentstatus / record_status）；
    - Save / NULL 仅保留原始状态，不视为已审核或已签署；
    - 支持 R3 结构化 data.sections（14 项任意非空临床章节即可构成非空临床内容，不因部分章节缺失拒绝整例）；
    - 严禁以 data.diagnoses 构造入院依据；空白正文且无任何非空临床章节直接拒绝。
    """
    if record_or_data is None:
        return False
    for status_field in ("document_status", "documentstatus", "record_status"):
        status_val = _read_attr_or_key(record_or_data, status_field)
        if status_val is not None:
            if not isinstance(status_val, str) or is_explicitly_invalid_document_status(status_val):
                return False
    for field in _ADMISSION_RECORD_CONTENT_FIELDS:
        val = _read_attr_or_key(record_or_data, field)
        if isinstance(val, str) and val.strip():
            return True
    sections = _read_attr_or_key(record_or_data, "sections")
    if isinstance(sections, Mapping):
        for sec_key in ADMISSION_R3_SECTION_FIELDS:
            sec_val = sections.get(sec_key)
            if isinstance(sec_val, str) and sec_val.strip():
                return True
    return False


def _parse_utc_instant(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=_HOSPITAL_TZ)
        return dt.astimezone(timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_HOSPITAL_TZ)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _has_parseable_iso_datetime(value: Any) -> bool:
    return _parse_utc_instant(value) is not None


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
            if not is_valid_admission_record_content(data):
                continue
            return True
    return False


def has_running_admission_basis(
    record: Mapping[str, Any],
    *,
    evaluation_cutoff: str | datetime | None = None,
) -> tuple[bool, str]:
    """运行病历质控统一强制准入核验（供定时选人、分片及执行前共用）：

    1. 拒绝非可执行在院状态（NEW/POSSIBLE/OUT/LEAVING/CONFLICT 等）；
    2. 指定冻结截止时刻（如午夜 00:00）时，严禁纳入截止时刻之后入院或之后才核验的病例；
    3. 须具备有效且非空的入院记录（A）或可靠可信入院登记时间（B）之一；二者皆无仅作观察（missing_admission_basis），
       严禁进入执行器、模型或评价分母。
    """
    raw_status = str(record.get("roster_status") or record.get("status") or "").strip().upper()
    if raw_status in _NON_EXECUTABLE_ROSTER_STATUSES:
        return False, f"roster_status_not_executable:{raw_status}"

    cutoff_utc = _parse_utc_instant(evaluation_cutoff)
    admit_utc = _parse_utc_instant(record.get("qc_admission_datetime"))
    if admit_utc is None:
        precision = str(record.get("admission_precision") or "").strip().lower()
        if precision in {"", "second", "microsecond"}:
            admit_utc = _parse_utc_instant(record.get("admission_at"))

    if cutoff_utc is not None:
        if admit_utc is not None and admit_utc > cutoff_utc:
            return False, "future_admission_after_cutoff"
        verified_utc = _parse_utc_instant(record.get("qc_scene_verified_at") or record.get("checked_at"))
        if verified_utc is not None and verified_utc > cutoff_utc:
            return False, "future_verification_after_cutoff"

    basis = record.get("admission_basis")
    has_explicit_basis = isinstance(basis, Mapping)
    if has_explicit_basis:
        if basis.get("eligible") is False or str(basis.get("type") or "").strip().lower() == "none":
            return False, "missing_admission_basis"

    basis_time_trusted = (
        basis.get("time_trusted") is not False if has_explicit_basis else True
    )
    time_eligible = (
        admit_utc is not None
        and basis_time_trusted
        and record.get("time_eligible") is not False
    )

    has_material_arrays = "materials" in record or "content_only_materials" in record
    explicit_doc_flag = record.get("has_valid_admission_record")
    if has_material_arrays:
        has_valid_doc = _has_valid_admission_record_in_materials(record)
    else:
        has_valid_doc = bool(explicit_doc_flag is True)
    if has_explicit_basis:
        raw_sources = basis.get("sources")
        declared_sources = (
            {str(s or "").strip().lower() for s in raw_sources}
            if isinstance(raw_sources, Sequence) and not isinstance(raw_sources, (str, bytes))
            else set()
        )
        if (
            not has_material_arrays
            and explicit_doc_flag is not False
            and "admission_record" in declared_sources
            and basis.get("eligible") is True
        ):
            has_valid_doc = True
        has_valid_reg = bool("inpat_registration" in declared_sources and time_eligible)
        if has_valid_doc or has_valid_reg:
            return True, ""
        return False, "missing_admission_basis"

    if time_eligible or has_valid_doc:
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
