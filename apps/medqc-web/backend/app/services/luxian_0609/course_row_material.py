"""区分候选病程材料和可以计入查房、病程频次的实际文书。"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .positive_evidence_admission import (
    has_substantive_clinical_content,
    usable_documents,
)


# 身份、提交人、修改时间和文书编号只是来源元数据，不证明存在病程内容。
# 保守保留标题、独立签名及JSON：这些行仍可能是同步内容不完整。
_MATERIAL_FIELDS = (
    "record_content", "content", "assembled_text", "raw_text", "content_preview",
    "text_preview", "document_title", "documenttitle", "recordcontent", "v2_schema",
    "physician_sign", "physician_sign_datetime", "recorder_sign", "signatures",
    "senior_physician_sign", "seniorphy_sign_time", "attending_physician_sign",
)


def course_row_has_material(row: Mapping[str, Any]) -> bool:
    """不把有正文/签名/JSON而缺时间的文书静默排除，也不推测其临床时间。"""
    return any(
        bool(str(value).strip())
        for field in _MATERIAL_FIELDS
        if (value := row.get(field)) is not None
    )


def usable_course_records(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[tuple[Mapping[str, Any], ...], str]:
    """查房级别可以由标题确定，但空模板不能证明有病程，同号冲突版本不能跨天计次。"""
    valid, issue = usable_documents(rows)
    seen: dict[str, Mapping[str, Any]] = {}
    conflicts: set[str] = set()
    for row in valid:
        key = str(row.get("document_id") or "").strip()
        if key and seen.setdefault(key, row) != row:
            conflicts.add(key)
    if conflicts:
        issue = issue or "linkage_unresolved"
    accepted = []
    for row in valid:
        if str(row.get("document_id") or "").strip() in conflicts:
            continue
        body = row.get("record_content") or row.get("content") or row.get("assembled_text") or row.get("raw_text")
        # 标题和重复的文书标签只说明类别，不作为正文的临床信息。
        if isinstance(body, str):
            title = str(row.get("document_title") or row.get("title") or "").strip()
            body = body.strip()
            for label in ("查房记录", title, title.removesuffix("记录")):
                if label:
                    body = body.removeprefix(label).lstrip(" ：:，,")
        if not has_substantive_clinical_content(body):
            issue = issue or "required_field_missing"
            continue
        accepted.append(row)
    return tuple(accepted), issue
