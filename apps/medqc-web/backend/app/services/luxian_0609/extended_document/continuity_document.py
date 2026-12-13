"""交接、转科与阶段小结实际消费的文书证据。"""

from typing import Any, Mapping

from ..basic_timeliness_facts import parse_authoritative_datetime
from ..positive_evidence_admission import has_substantive_clinical_content


def continuity_document_issue(
    row: Mapping[str, Any], *, timing: bool = True, event_clock: str = "",
) -> str:
    """识别空文书及不足以判断时限的时间；不将提交时刻视作业务完成时刻。"""
    if not str(row.get("document_id") or "").strip():
        return "required_field_missing"
    if not any(has_substantive_clinical_content(row.get(field))
               for field in ("record_content", "transfer_purpose", "transfer_treatment_plan")):
        return "required_field_missing"
    if not timing:
        return ""
    if event_clock and str(row.get(event_clock) or "").strip():
        return "" if parse_authoritative_datetime(row[event_clock]) else "authoritative_time_missing"
    clocks = {parse_authoritative_datetime(row[key]) for key in ("record_time", "record_datetime")
              if row.get(key) is not None and str(row[key]).strip()}
    if not clocks or None in clocks:
        return "authoritative_time_missing"
    return "authoritative_time_conflict" if len(clocks) > 1 else ""
