"""显式逐记录生命周期合同：完整保留HOLD版本，不改变旧strict合同。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from medqc_ingest.clinical_daily import require
from medqc_ingest.domain import canonical_json
from medqc_ingest.primary_metadata import MetadataContract, real_contracts

MODE = "record-hold-v1"
REVISION = "clinical-primary-record-lifecycle-v1"
DAILY_COURSE_DELETE_APPROVAL = "hospital-confirmed-daily-course-delete-20261123"


@dataclass(frozen=True)
class RecordLifecycleContract(MetadataContract):
    lifecycle_mode: str = MODE

    def __post_init__(self) -> None:
        super().__post_init__()
        require(self.lifecycle_mode == MODE, "clinical_record_lifecycle_mode")

    def lifecycle_admission(self, original: dict[str, Any]) -> dict[str, Any]:
        require(
            original.get("columns") == list(self.columns)
            or original.get("columns") == self.columns,
            "clinical_record_status_evidence_missing",
        )
        require(
            isinstance(original.get("values"), list)
            and len(original["values"]) == len(self.columns),
            "clinical_record_status_evidence_missing",
        )
        native = dict(zip(self.columns, original["values"], strict=True))
        value, status = native["is_deleted"], native["record_status"]
        if (
            self.schema == "public"
            and self.table == "daily_course_record"
            and (value, status) == ("1", "删除")
        ):
            # 只登记医院确认的完整组合；保存原记录，沿用 HOLD 排除展示和质控取材。
            return {
                "mode": MODE,
                "field": "is_deleted",
                "raw_value": value,
                "record_status": status,
                "action": "HOLD",
                "evidence": DAILY_COURSE_DELETE_APPROVAL,
                "reasons": ["IS_DELETED_APPROVED_HOLD"],
            }
        matched = [
            (action, proof)
            for field, encoded, action, proof in self.lifecycle_approvals
            if field == "is_deleted" and type(value) is str and encoded == canonical_json(value)
        ]
        reasons = []
        if status is not None:
            # 包括删除、撤回、空串及未知值；仅作保守HOLD，不推断源端临床含义。
            reasons.append("RECORD_STATUS_NON_NULL_HELD")
        if type(value) is not str or value not in {"0", "1"}:
            reasons.append("IS_DELETED_NATIVE_TYPE_UNCONFIRMED")
        elif not matched:
            reasons.append("IS_DELETED_SEMANTICS_UNCONFIRMED")
        elif matched[0][0] == "HOLD":
            reasons.append("IS_DELETED_APPROVED_HOLD")
        return {
            "mode": MODE,
            "field": "is_deleted",
            "raw_value": value,
            "record_status": status,
            "action": "HOLD" if reasons else "USABLE",
            "evidence": matched[0][1] if matched else None,
            "reasons": reasons,
        }

    def material_metadata(self, native: dict[str, Any]) -> dict[str, Any]:
        return {**super().material_metadata(native), "source_lifecycle_revision": REVISION}


def record_contracts() -> dict[str, RecordLifecycleContract]:
    return {kind: RecordLifecycleContract(**asdict(c)) for kind, c in real_contracts().items()}
