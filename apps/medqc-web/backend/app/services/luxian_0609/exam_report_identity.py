"""检查与检验报告的结构化身份、发布状态和时间。台账与病程投影复用同一口径。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any, Mapping, Sequence
import unicodedata

from .positive_evidence_admission import (
    _EXPLICIT_NOT_INVALID_STATUS_EXACT,
    document_content_integrity_issue,
    document_validity_issue,
)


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
    from .exam_trigger_absence import classify_exam_report_status

    # 与 #253 状态分类器一致：“未作废/未撤销”不视为已作废，但也绝不单独证明已审核；
    # 仅当同记录经 classify_exam_report_status 确认为 formal_active（如兼具已审核/已发布且未作废）时，
    # 放行该否定作废列；仅有“未作废”而无正式终审态时仍保持 release_blocked=True。
    not_void_formal_report = classify_exam_report_status(row) == "formal_active"
    return any(
        state not in FINAL_REPORT_STATES
        and state != "正常"
        and not is_formal_audited_report_status(row, key=key, state=state)
        for key in DOCUMENT_STATUS_FIELDS
        if not (key == "document_status" and report_with_time)
        if (state := clean(row.get(key)).lower())
        if not (
            not_void_formal_report
            and state in _EXPLICIT_NOT_INVALID_STATUS_EXACT
            and key in {"report_status", "exam_result_status", "document_status", "record_status"}
        )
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


def _imaging_modality_set(value: str) -> set[str]:
    normalized = normalized_name(value)
    if not normalized:
        return set()
    modalities: set[str] = set()
    if re.search(r"(?<![A-Za-z])CTA?(?![A-Za-z])|计算机断层", normalized, re.I):
        modalities.add("CT")
    if re.search(r"(?<![A-Za-z])MR[IA]?(?![A-Za-z])|磁共振|核磁", normalized, re.I):
        modalities.add("MRI")
    return modalities


_CANONICAL_IMAGING_REGION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 先匹配脊椎分段，避免“胸椎”被“胸”误归入胸部、“颈椎”被“颈”误归入颈部软组织。
    ("cervical_spine", re.compile(r"颈椎|颈胸椎")),
    ("thoracic_spine", re.compile(r"胸椎|颈胸椎|胸腰椎")),
    ("lumbar_spine", re.compile(r"腰椎|腰骶椎|胸腰椎")),
    ("sacral_spine", re.compile(r"骶尾椎|骶椎|尾椎|腰骶椎")),
    # 胸部与肺部语义等价（#01 B：胸部CT ≡ 肺部CT）。
    ("chest", re.compile(r"胸部|胸廓|胸腔|胸腹|肺部|双肺|两肺|全肺|肺|纵隔|肋骨|心脏|冠脉|冠状动脉|主动脉弓")),
    # 头颅与颅脑语义等价；“头颈”同时覆盖 head 与 neck。
    ("head", re.compile(r"头颅|颅脑|头部|脑部|颅内|头颈|鞍区|垂体|眼眶|鼻窦|副鼻窦|颞骨|内耳|海马|小脑|脑血管|脑")),
    ("neck", re.compile(r"颈部|头颈|甲状腺|咽喉|喉部|鼻咽|颈动脉|颈血管")),
    ("abdomen", re.compile(r"全腹|上腹部|上腹|中腹部|中腹|下腹部|下腹|腹部|胸腹|腹盆|肝胆|肝脏|胆道|胰腺|脾脏|肾脏|双肾|肾上腺|泌尿|胃肠|腹膜后")),
    ("pelvis", re.compile(r"盆腔|骨盆|腹盆|前列腺|子宫|附件|骶髂")),
    ("shoulder", re.compile(r"肩关节|肩部|锁骨|肩胛")),
    ("elbow", re.compile(r"肘关节|肘部")),
    ("wrist_hand", re.compile(r"腕关节|腕部|手部|手指|掌指")),
    ("hip", re.compile(r"髋关节|髋部|股骨头")),
    ("knee", re.compile(r"膝关节|膝部|膝")),
    ("ankle_foot", re.compile(r"踝关节|踝部|足部|跟骨|脚")),
)
_LATERALITY_LEFT = re.compile(r"(?:左|左侧)(?!右)")
_LATERALITY_RIGHT = re.compile(r"(?:右|右侧)(?!左)")
_LATERALITY_BILATERAL = re.compile(r"双侧|双膝|双肩|双髋|双踝|双肘|双腕|双手|双足|两侧|左右")


def _canonical_imaging_regions(value: str) -> set[str]:
    """提取检查名称的规范解剖部位集合，支持医学同义等价与多部位合并报告。"""
    normalized = normalized_name(value)
    if not normalized:
        return set()
    # 去掉干扰性非部位修饰词，避免“胸椎”被误识为“胸”。
    regions: set[str] = set()
    for region, pattern in _CANONICAL_IMAGING_REGION_PATTERNS:
        if pattern.search(normalized):
            regions.add(region)
    return regions


def _imaging_laterality(value: str) -> str:
    normalized = normalized_name(value)
    if not normalized or _LATERALITY_BILATERAL.search(normalized):
        return ""
    has_left = bool(_LATERALITY_LEFT.search(normalized))
    has_right = bool(_LATERALITY_RIGHT.search(normalized))
    if has_left and not has_right:
        return "L"
    if has_right and not has_left:
        return "R"
    return ""


def _regions_conflict(left_text: str, right_text: str) -> bool:
    left_regions = _canonical_imaging_regions(left_text)
    right_regions = _canonical_imaging_regions(right_text)
    if left_regions and right_regions and left_regions.isdisjoint(right_regions):
        return True
    left_lat = _imaging_laterality(left_text)
    right_lat = _imaging_laterality(right_text)
    if left_lat and right_lat and left_lat != right_lat:
        return True
    return False


def imaging_link_conflict(
    masters: Sequence[tuple[str, Mapping[str, Any]]],
    reports: Sequence[tuple[str, Mapping[str, Any]]],
) -> bool:
    # 确定性模态互斥（CT vs MRI）、规范解剖部位互斥（如胸部CT vs 头颅CT/腰椎CT）或执行/报告时刻矛盾；
    # 同义医学部位（胸部CT≡肺部CT、头颅CT≡颅脑CT）及多部位合并报告（胸部+上腹部CT）不误判冲突。
    modalities: set[str] = set()
    for _, row in (*masters, *reports):
        for field in ("modality", "exam_type", "exam_name", "item_name"):
            modalities.update(_imaging_modality_set(clean(row.get(field))))
    if len(modalities) > 1:
        return True
    master_names = [
        name
        for _, row in masters
        if (name := clean(row.get("exam_name") or row.get("item_name")))
    ]
    report_names = [
        name
        for _, row in reports
        if (name := clean(row.get("exam_name") or row.get("item_name")))
    ]
    if any(_regions_conflict(m_name, r_name) for m_name in master_names for r_name in report_names):
        return True
    if any(
        _regions_conflict(report_names[i], report_names[j])
        for i in range(len(report_names))
        for j in range(i + 1, len(report_names))
    ):
        return True
    # 同一检查号出现互斥执行时刻时，不允许一份报告证明多次检查。
    moments = {_event_time_text((item,), ("exam_time", "exam_datetime", "performed_datetime"))
               for item in masters} - {""}
    report_times = {report_time_text((item,)) for item in reports} - {""}
    return len(moments) > 1 or bool(moments and report_times and min(report_times) < max(moments))


def conflicting_order_label(order_name: str, exam_name: str) -> bool:
    """#01 B / DEL-01：基于确定性模态互斥与规范解剖部位集合校验医嘱/检查冲突。

    - 支持医学等价表达（如“胸部CT”≡“肺部CT”、“头颅CT”≡“颅脑CT”）与多部位合并报告（如“胸部CT”⊂“胸部+上腹部CT”）；
    - 保留跨模态（CT vs MRI）与跨解剖大区（如“腰椎CT” vs “胸部CT”、“头颅CT” vs “胸部CT”、左/右肢体互斥）防误关联保护。
    """
    left_modes = _imaging_modality_set(order_name)
    right_modes = _imaging_modality_set(exam_name)
    if left_modes and right_modes and left_modes.isdisjoint(right_modes):
        return True
    return _regions_conflict(order_name, exam_name)
