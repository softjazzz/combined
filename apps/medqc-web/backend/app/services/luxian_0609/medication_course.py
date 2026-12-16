"""用药病程取材。只折叠同一次住院内、同编号同时间同正文的病程副本。"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .positive_evidence_admission import document_content_integrity_issue, document_validity_issue


def medication_course_rows(
    daily: Sequence[Mapping[str, Any]],
    senior: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    """保留实际原行，后续按所属来源绑定。不同内容或缺编号不得仅凭同日合并。"""
    seen: set[tuple[str, ...]] = set()
    selected = []
    for row in (*daily, *senior):
        body = str(row.get("record_content") or row.get("content") or row.get("assembled_text") or "").strip()
        if document_validity_issue(row) or document_content_integrity_issue(row, texts=(body,)):
            continue
        document_id = str(row.get("document_id") or "").strip()
        instant = str(row.get("record_time") or row.get("record_datetime") or "").strip()
        if document_id and body and instant:
            association = tuple(str(row.get(name) or "").strip()
                                for name in ("related_order_id", "source_order_id", "order_id"))
            key = (document_id, instant, body, *association)
            if key in seen:
                continue
            seen.add(key)
        selected.append(row)
    return tuple(selected)
