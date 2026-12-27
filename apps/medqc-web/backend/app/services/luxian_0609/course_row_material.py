"""区分候选病程材料和可以计入查房、病程频次的实际文书。"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from .positive_evidence_admission import (
    has_substantive_clinical_content,
    usable_documents,
)


_NON_ROUND_NOTICE_TITLE_MARKERS = (
    "医患沟通",
    "沟通记录",
    "谈话记录",
    "知情告知",
    "告知记录",
    "告知单",
    "费用告知",
    "探视告知",
)
_NON_ROUND_ADMIN_NOTICE_BODY_RE = re.compile(
    r"(?:住院费用|费用清单|陪护制度|探视要求|探视制度|财物保管|押金|医保政策|住院须知)"
)
_NON_ROUND_CLINICAL_BODY_RE = re.compile(
    r"(?:查房|查体|体温|心率|呼吸音|腹软|压痛|切口|引流|复查|血常规|胸片|CT|MRI|抗感染|调整用药|诊疗计划|病情(?:稳定|好转|加重|变化))"
)
_UNPERFORMED_COURSE_ROUND_BODY_RE = re.compile(
    r"(?:"
    r"(?:今日|当日|本次)?(?:未|尚未|暂未|没有|未能)(?:进行)?(?:床旁)?查房"
    r"|(?:今日|当日|本次)?查房(?:未进行|未完成|取消|暂缓|尚未进行)"
    r"|(?:计划|拟|预计|拟请|待请)[^。；;\n\r]{0,12}(?:明日|明天|次日)?查房"
    r")"
)
_AFFIRMATIVE_COURSE_ROUND_BODY_RE = re.compile(
    r"(?<!未)(?<!尚未)(?<!暂未)(?:已查房|查房见|查房指示|查房评估|查体|双肺呼吸音|切口|复查|继续抗感染|继续对症|调整治疗)"
)


def is_non_round_notice_or_unperformed_course(row: Mapping[str, Any]) -> bool:
    """识别非临床查房的费用/探视/沟通告知单及明确未查房说明，避免填补病程频次空档。"""
    title = "".join(
        "".join(str(row.get(field) or "").split())
        for field in ("document_title", "title")
    )
    body = str(
        row.get("record_content")
        or row.get("content")
        or row.get("assembled_text")
        or row.get("raw_text")
        or ""
    ).strip()
    if title and any(marker in title for marker in _NON_ROUND_NOTICE_TITLE_MARKERS):
        # 医患沟通/告知类文书若仅为行政/费用/探视告知（无查房查体临床评估），不得计入查房病程。
        if not body or not _NON_ROUND_CLINICAL_BODY_RE.search(body):
            return True
    if body:
        if _NON_ROUND_ADMIN_NOTICE_BODY_RE.search(body) and not _NON_ROUND_CLINICAL_BODY_RE.search(body):
            return True
        if _UNPERFORMED_COURSE_ROUND_BODY_RE.search(body) and not _AFFIRMATIVE_COURSE_ROUND_BODY_RE.search(body):
            return True
    return False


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
