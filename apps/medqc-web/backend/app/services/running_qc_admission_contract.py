"""在院冻结快照与单例读取共用的入院文书及诊断归属校验。"""

from datetime import datetime
from typing import Any, Mapping


class AdmissionEvidenceError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = f"inpatient_roster_{code}"
        self.user_message = message
        super().__init__("invalid frozen material")


def admission_document_id(data: Mapping[str, Any], key: str, guard_revision: Any) -> str:
    # 旧帧可能没有文书号；嵌套诊断是 R3 新增合同，始终要求父文书身份。
    required = (isinstance(guard_revision, int) and guard_revision >= 3) or bool(data.get("diagnoses"))
    raw = data.get("document_id")
    if raw is None and not required:
        return ""
    if not isinstance(raw, str) or not raw.strip():
        raise AdmissionEvidenceError("invalid_document_id", "入院记录缺少合法完整 document_id")
    doc_id = raw.strip()
    if (required or key.startswith("admission_record/")) and key != f"admission_record/{doc_id}":
        raise AdmissionEvidenceError("document_id_mismatch", "入院记录 key 与完整 document_id 不一致")
    return doc_id


def admission_diagnosis_key(dx: Mapping[str, Any], doc_id: str, cutoff: datetime) -> tuple[str, str]:
    """仅消费已绑定父文书、独立证明在截止时可见的两类诊断。"""
    table = dx.get("source_table")
    raw_id = dx.get("diagnosis_id")
    if (
        table not in ("admission_record_diagnosis", "admission_record_tcm_diagnosis")
        or raw_id is None or isinstance(raw_id, bool) or not str(raw_id).strip()
    ):
        raise AdmissionEvidenceError("invalid_diagnoses", "入院诊断来源表或诊断编号无效")
    if not doc_id or (dx.get("document_id") is not None and str(dx["document_id"]).strip() != doc_id):
        raise AdmissionEvidenceError("cross_document_diagnosis", "入院诊断与所属文书编号不一致")

    raw = dx.get("observed_at")
    if not isinstance(raw, str) or not raw.strip():
        raise AdmissionEvidenceError("missing_timestamp", "入院诊断缺少独立观察时间")
    try:
        observed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise AdmissionEvidenceError("invalid_timestamp", "入院诊断观察时间格式非法") from exc
    if observed.tzinfo is None:
        raise AdmissionEvidenceError("naive_timestamp", "入院诊断观察时间缺少时区")
    if observed > cutoff:
        raise AdmissionEvidenceError("future_material", "入院诊断观察时间晚于午夜截止")
    return table, str(raw_id).strip()
