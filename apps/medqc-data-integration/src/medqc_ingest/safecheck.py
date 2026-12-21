"""仅手术安全核查增量投影，不参与历史字段恢复。"""

from medqc_ingest.domain import ErrorKind, IngestError
from medqc_ingest.supply_versions import _clock

NAME = "web.surgery_safecheck_record"
REVISION = "final04+safecheck-v1"
FIELDS = (
    "surgery_method",
    "surgeon",
    "surgery_nurse",
    "anesthesiologist",
    "surgeon_statement",
    "anesthesiologist_statement",
    "surg_nurse_statement",
)


def validate(payload):
    if any(payload[k] is not None and not isinstance(payload[k], str) for k in FIELDS):
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "safecheck_text")
    # 不推断签署、审核资格。拒绝显式失效标记，不解释未确认的数字状态。
    status = payload.get("document_status")
    if status is not None and (
        not isinstance(status, str)
        or status.strip().lower()
        in {
            "删除",
            "撤销",
            "作废",
            "取消",
            "无效",
            "已删除",
            "已撤销",
            "已作废",
            "已取消",
            "deleted",
            "revoked",
            "invalid",
            "cancelled",
            "canceled",
            "void",
        }
    ):
        raise IngestError(ErrorKind.KEY, "safecheck_status")


def check_update(old, new):
    validate(old)
    before, after = (_clock(r, "last_modified_datetime") for r in (old, new))
    if not before or not after:
        raise IngestError(ErrorKind.KEY, "safecheck_clock")
    if after <= before:
        reason = "safecheck_older" if after < before else "safecheck_same_clock"
        raise IngestError(ErrorKind.KEY, reason)
    if any((old[k] or "").strip() and not (new[k] or "").strip() for k in FIELDS):
        raise IngestError(ErrorKind.KEY, "safecheck_empty")
