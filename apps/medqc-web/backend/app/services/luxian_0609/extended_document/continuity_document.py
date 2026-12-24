"""交接、转科与阶段小结实际消费的文书证据。"""

from typing import Any, Mapping

from ..basic_timeliness_facts import (
    parse_authoritative_datetime,
    resolve_document_completion_time_scheme_b,
)
from ..positive_evidence_admission import has_substantive_clinical_content
from .shared import has_substantive_course_body_068


def continuity_document_issue(
    row: Mapping[str, Any],
    *,
    timing: bool = True,
    event_clock: str = "",
    allow_submit_completion_time: bool = False,
) -> str:
    """识别空文书、纯签名模板及不足以判断时限的时间。

    仅当调用方显式启用 allow_submit_completion_time=True（文书完成类规则方案 B，如转科记录完成时限）时，
    允许在 record_time/record_datetime 缺失且排除修订覆写/撤回重提/错误版本的前提下采信有效 submit_datetime。
    """
    if not str(row.get("document_id") or "").strip():
        return "required_field_missing"
    has_substantive_field = any(
        has_substantive_clinical_content(row.get(field))
        for field in ("record_content", "transfer_purpose", "transfer_treatment_plan")
    )
    if not has_substantive_field:
        return "required_field_missing"
    if str(row.get("record_content") or "").strip() and not (
        has_substantive_course_body_068(row)
        or any(
            has_substantive_clinical_content(row.get(field))
            for field in ("transfer_purpose", "transfer_treatment_plan")
        )
    ):
        return "required_field_missing"
    if not timing:
        return ""
    if event_clock and str(row.get(event_clock) or "").strip():
        return "" if parse_authoritative_datetime(row[event_clock]) else "authoritative_time_missing"
    if allow_submit_completion_time:
        resolution = resolve_document_completion_time_scheme_b(row)
        return resolution.issue
    clocks = {parse_authoritative_datetime(row[key]) for key in ("record_time", "record_datetime")
              if row.get(key) is not None and str(row[key]).strip()}
    if not clocks or None in clocks:
        return "authoritative_time_missing"
    return "authoritative_time_conflict" if len(clocks) > 1 else ""
