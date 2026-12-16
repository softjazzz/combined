"""检查与检验报告的结构化身份、发布状态和时间。台账与病程投影复用同一口径。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any, Mapping, Sequence
import unicodedata

from .positive_evidence_admission import document_content_integrity_issue, document_validity_issue


IMAGING_PATTERN = re.compile(r"(?<![A-Za-z])(?:CTA?|MR[IA]?)(?![A-Za-z])|计算机断层|磁共振|核磁", re.I)
_SUPPLY = re.compile(r"胶片|光盘|耗材|打印|刻录")
FINAL_REPORT_STATES = frozenset(
    {"已完成", "完成", "已报告", "已审核", "已发布", "completed", "final", "finalized", "reported", "released"}
)
DOCUMENT_STATUS_FIELDS = (
    "document_status",
    "record_status",
    "report_status",
    "exam_result_status",
    "labtest_result_status",
)


def clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalized_name(value: Any) -> str:
    return unicodedata.normalize("NFKC", clean(value))


def is_imaging_supply(name: str) -> bool:
    # 检查名称附注“含胶片”不是单独的胶片耗材医嘱。
    return bool(_SUPPLY.search(re.sub(r"\(含胶片\)", "", normalized_name(name))))


_PLACEHOLDER = re.compile(r"^(?:无|暂无|无结果|待报告|待回报|培养中|未填写|未完成|待审核|未审核|[\s\-—/]+)$")
_PENDING_REPORT_BODY = re.compile(
    r"^(?:(?:初步结果|检查结果|报告结果)\s*[:：]?\s*)?"
    r"(?:培养中|待(?:最终)?(?:报告|回报|审核|确认)|未(?:填写|完成|审核)|无结果)"
    r"(?:[，,;；。\s]*(?:待(?:最终)?(?:报告|回报|审核|确认)))?[。.]?$"
)
_PENDING_REPORT_LABEL = re.compile(r"^初步(?:结果|报告)\s*[:：]", re.I)
_PENDING_REPORT_DECLARATION = re.compile(
    r"培养中|待(?:最终)?(?:报告|回报|审核|确认)|未(?:完成|审核|发布)", re.I
)
_HISTORICAL_CONTEXT = re.compile(r"此前|先前|之前|既往|历史|曾经|曾为|原(?:为|处于)?")
_RESOLVED_CONTEXT = re.compile(
    r"已(?:解除|结束|终止|完成|审核|发布|确认)|不再|现已(?:解除|结束|完成|审核|发布|确认)"
)
_CURRENT_PENDING_CONTEXT = re.compile(
    r"当前|目前|现(?:仍|待|处于|在)|仍(?:然|在)?|尚(?:未|在)?|继续"
)
_REPORT_CLAUSE_BOUNDARY = re.compile(r"[\r\n。；;！？!?]+")
REPORT_FIELDS = (
    "exam_result",
    "exam_impression",
    "exam_conclusion",
    "impression",
    "conclusion",
    "exam_findings",
    "findings",
    "description",
    "result",
    "record_content",
)


def substantive_report_value(value: str) -> bool:
    return bool(value and not _PLACEHOLDER.fullmatch(value) and not _PENDING_REPORT_BODY.fullmatch(value))


def has_pending_body_clause(row: Mapping[str, Any]) -> bool:
    for field in REPORT_FIELDS:
        raw_value = str(row.get(field) or "")
        for part in _REPORT_CLAUSE_BOUNDARY.split(raw_value):
            clause = clean(part)
            if not clause:
                continue
            if _PENDING_REPORT_LABEL.match(clause):
                return True
            if not _PENDING_REPORT_DECLARATION.search(clause):
                continue
            if _CURRENT_PENDING_CONTEXT.search(clause):
                return True
            if _HISTORICAL_CONTEXT.search(clause) and _RESOLVED_CONTEXT.search(clause):
                continue
            return True
    return False


_AUDITED_REPORT_STATUS_FIELDS = frozenset({"report_status", "labtest_result_status", "result_status"})


def is_formal_audited_report_status(
    row: Mapping[str, Any], *, key: str, state: str | None = None,
) -> bool:
    """受控识别东华 LIS/病理的正式“审核”发布态（严格区别于待审核/未审核/审核中）。

    仅在状态精确为“审核”、存在可解析的报告/审核时间且无作废/截断/待报正文冲突时放行，
    否则一律 fail-closed。
    """
    if key not in _AUDITED_REPORT_STATUS_FIELDS:
        return False
    normalized = clean(state if state is not None else row.get(key)).lower()
    if normalized != "审核":
        return False
    if document_validity_issue(row) or document_content_integrity_issue(row) or has_pending_body_clause(row):
        return False
    return bool(_event_time_text((("", row),), ("report_time", "report_datetime", "review_datetime")))


def report_status_blocks_release(row: Mapping[str, Any], *, imaging_report: bool = False) -> bool:
    """正式状态不能覆盖同一行中的冲突状态。状态缺失时继续由事实层检查时间和内容。"""
    if document_validity_issue(row) or document_content_integrity_issue(row):
        return True
    # 东华的 Save 是文书保存状态。它不证明已发布，也不否认同份检查已有报告时间和实质结果。
    # 此例外不适用于 report_status、检验或病理，仍由调用方核对正文和待报信息。
    report_with_time = (
        imaging_report
        and clean(row.get("document_status")).lower() == "save"
        and clean(row.get("exam_id") or row.get("exam_no"))
        and report_time_text((("", row),))
        and not has_pending_body_clause(row)
        and any(substantive_report_value(clean(row.get(key)))
                for key in ("exam_conclusion", "exam_impression", "exam_result", "exam_findings"))
    )
    return any(
        state not in FINAL_REPORT_STATES
        and state != "正常"
        and not is_formal_audited_report_status(row, key=key, state=state)
        for key in DOCUMENT_STATUS_FIELDS
        if not (key == "document_status" and report_with_time)
        if (state := clean(row.get(key)).lower())
    )


def _event_time_text(rows: Sequence[tuple[str, Mapping[str, Any]]], fields: Sequence[str]) -> str:
    for _, row in rows:
        for field in fields:
            raw = clean(row.get(field))
            if not raw:
                continue
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                    parsed = parsed.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
    return ""


def report_time_text(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    return _event_time_text(rows, ("report_time", "report_datetime"))


def report_groups(
    reports: Sequence[tuple[str, Mapping[str, Any]]],
) -> tuple[tuple[tuple[str, Mapping[str, Any]], ...], ...]:
    """检查实例号下再区分报告，只有同一报告的项目明细可以共同展示。"""
    groups: dict[tuple[str, ...], list[tuple[str, Mapping[str, Any]]]] = {}
    for ref, row in reports:
        number = clean(row.get("exam_no"))
        name = normalized_name(row.get("exam_name"))
        # 只有明细编号不同并不代表多份报告。无编号、无项目键时，不拼接独立文书。
        item = clean(row.get("item_id") or row.get("item_code"))
        document = "" if number or item else clean(row.get("document_id"))
        identity = number, name, report_time_text(((ref, row),)), document
        group = groups.setdefault(identity, [])
        # 相同明细键而内容不同，无法决定哪一版生效。分别保留候选，不把两版正文相拼。
        if any(
            clean(previous.get("item_id") or previous.get("item_code")) == item and previous != row
            for _, previous in group
        ):
            groups.setdefault((*identity, ref), []).append((ref, row))
        else:
            group.append((ref, row))
    return tuple(tuple(groups[key]) for key in sorted(groups))


def imaging_link_conflict(
    masters: Sequence[tuple[str, Mapping[str, Any]]],
    reports: Sequence[tuple[str, Mapping[str, Any]]],
) -> bool:
    # 只用明确检查名冲突否决错误关联；名称相同不能替代业务键。
    names = {normalized_name(row.get("exam_name")).casefold() for _, row in (*masters, *reports)} - {""}
    if len(names) > 1:
        return True
    # 同一检查号出现互斥执行时刻时，不允许一份报告证明多次检查。
    moments = {_event_time_text((item,), ("exam_time", "exam_datetime", "performed_datetime"))
               for item in masters} - {""}
    report_times = {report_time_text((item,)) for item in reports} - {""}
    return len(moments) > 1 or bool(moments and report_times and min(report_times) < max(moments))


def conflicting_order_label(order_name: str, exam_name: str) -> bool:
    """编号已命中时，明确相斥的项目标签只能否决关联，不能以标签新建关联。"""
    labels = []
    for name in (order_name, exam_name):
        parts = IMAGING_PATTERN.split(normalized_name(name), maxsplit=1)
        if len(parts) != 2:
            return False
        # 项目标签可能位于模态之前（胸部CT）或之后（CT胸部平扫）。
        # 编号决定候选关系，项目不相容时保留双方供复核，不猜测实际检查部位。
        before, after = ("".join(part.split()).casefold() for part in parts)
        labels.append(before or after)
    left, right = labels
    return bool(left and right and left not in right and right not in left)
