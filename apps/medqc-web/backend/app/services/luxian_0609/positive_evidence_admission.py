"""LX0609 正向文书证据统一程序准入门控（仅保留确定性结构校验，不做正文事件语义正则）。

职责边界（严格遵循“结构化与确定性归程序、自然语言语义归 LLM”原则）：
1. 文书身份有效性：同次住院唯一业务主键、无已知作废/撤销/删除/无效状态、无明确无效标题或状态-标题冲突。
2. 文书内容完整性与空壳拦截：区分查询截断与单篇文书/原始字段截断；对原始临床字段值判别是否仅为空壳或模板提示。
3. 本模块不再通过正文关键词正则或否定词黑名单判定临床事件是否实际发生；事件语义由对应规则的受控 LLM 协议负责。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping


# ---------------------------------------------------------------------------
# 1. 文书身份与有效性校验（唯一业务主键、状态、标题与状态-标题冲突）
# ---------------------------------------------------------------------------

# 医学质控证据的来源业务身份合同：按业务文书/事件主键判定唯一性，不依赖展示层私有常量，
# 也不将 source_version_key 等版本键当作独立业务文书身份，避免掩盖同文书多版本重复。
SOURCE_BUSINESS_IDENTITY_FIELDS: Mapping[str, tuple[str, ...]] = {
    "admission_record": ("document_id",),
    "first_course_record": ("document_id",),
    "discharge_record": ("document_id",),
    "surgery_record": ("document_id", "surgery_id", "id"),
    "pathology_exam_report": ("pathology_id", "pathology_exam_id", "report_id", "document_id", "id"),
    "bloodtrans_record": ("document_id", "event_id", "id"),
    "rescue_record": ("document_id",),
    "transfer_out_record": ("document_id", "id"),
    "transfer_in_record": ("document_id", "id"),
    "crisis_value_record": ("document_id", "report_id", "event_id", "id"),
    "inpat_nondrug_order": ("order_id", "id"),
}

# 生产可达状态列优先（document_status / report_status / order_status），同时保留防御性兼容列。
# 注意：绝不将现场 "Save" 或未知状态擅自解释为终版或草稿。
_STATUS_FIELDS: tuple[str, ...] = (
    "document_status",
    "documentstatus",
    "result_status",
    "labtest_result_status",
    "order_status",
    "report_status",
    "surgery_status",
    "exam_status",
    "status",
    "status_state",
    "perform_status",
    "execute_status",
)
_NON_OCCURRED_STATUS_EXACT = re.compile(
    r"^(?:"
    r"作废|已作废|取消|已取消|撤销|已撤销|撤回|已撤回|删除|已删除|停用|已停用|退回|已退回|拒收|无效|"
    r"未执行|未实施|未进行|未开展|未完成|待执行|待手术|拟行|计划|暂缓|暂停|"
    r"待报|待回报|待审|待审核|待发|待发布|未报|未出|未出具|尚未出具|草稿|废稿|"
    r"cancelled|canceled|void|voided|revoked|deleted|invalid|pending|planned|unperformed|not_performed|draft"
    r")$",
    re.IGNORECASE,
)
_NON_OCCURRED_STATUS_SUBSTRING = re.compile(
    r"(?:作废|撤销|撤回|取消|删除|退回|拒收|无效|废稿|草稿|未执行|未实施|未进行|待执行|待报|待回报|未出具|尚未出具)",
)
# 显性“未作废/未撤销/未取消/未删除”等否定无效态不得被子串正则误判为已作废/已撤销（与 #253 状态分类器口径一致）；
# 同时绝不借此单独证明已执行或已审核。
_EXPLICIT_NOT_INVALID_STATUS_EXACT = frozenset(
    {
        "未作废",
        "非作废",
        "未被作废",
        "未撤销",
        "未被撤销",
        "未取消",
        "未被取消",
        "未删除",
        "未被删除",
        "not_void",
        "not void",
        "not_cancelled",
        "not cancelled",
        "not_canceled",
        "not canceled",
        "not_deleted",
        "not deleted",
    }
)
# 文书流转状态不适用于医嘱、报告结果或住院登记的业务状态列。
_DOCUMENT_WORKFLOW_ISSUE = re.compile(
    r"暂存|待审|待签|待确认|错误|废除|void|cancel|delete|draft|pending|invalid|reject",
    re.IGNORECASE,
)
# 标题仅用于识别明确的无效/作废/撤销/删除/草稿提示，绝不能反向证明文书有效。
_INVALID_TITLE_CUE = re.compile(
    r"作废|撤销|撤回|取消|删除|无效|废稿|草稿|暂存|退回|错误|废除|测试(?:病历|文书|记录)?|"
    r"\b(?:void|voided|cancel|cancelled|canceled|revoked|delete|deleted|invalid|draft)\b",
    re.IGNORECASE,
)


def business_identity_pairs(source: str, row: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    fields = SOURCE_BUSINESS_IDENTITY_FIELDS.get(source, ())
    return tuple(
        (field, cleaned)
        for field in fields
        if (cleaned := str(row.get(field) or "").strip())
    )


def count_source_business_identities(
    items: Iterable[tuple[str, Mapping[str, Any]]],
) -> dict[tuple[str, str, str], int]:
    counts: dict[tuple[str, str, str], int] = {}
    for source, row in items:
        if source not in SOURCE_BUSINESS_IDENTITY_FIELDS:
            continue
        for field, value in business_identity_pairs(source, row):
            key = (source, field, value)
            counts[key] = counts.get(key, 0) + 1
    return counts


def has_unique_business_identity(
    source: str,
    row: Mapping[str, Any],
    identity_counts: Mapping[tuple[str, str, str], int],
) -> bool:
    pairs = business_identity_pairs(source, row)
    return bool(pairs) and all(
        identity_counts.get((source, field, value)) == 1 for field, value in pairs
    )


def row_has_non_occurred_status(row: Mapping[str, Any]) -> bool:
    for field in _STATUS_FIELDS:
        raw = str(row.get(field) or "").strip()
        if not raw:
            continue
        if raw.lower() in _EXPLICIT_NOT_INVALID_STATUS_EXACT:
            continue
        if field in {"document_status", "documentstatus"} and _DOCUMENT_WORKFLOW_ISSUE.search(raw):
            return True
        if _NON_OCCURRED_STATUS_EXACT.fullmatch(raw) or _NON_OCCURRED_STATUS_SUBSTRING.search(raw):
            return True
    return False


def title_has_invalid_document_cue(row: Mapping[str, Any]) -> bool:
    return any(_INVALID_TITLE_CUE.search(str(row.get(field) or "")) for field in ("document_title", "title"))


def document_validity_issue(row: Mapping[str, Any]) -> str:
    """检查文书或医嘱本身是否存在已知无效/取消/撤销/删除状态、无效标题或状态-标题冲突。

    返回值：
    - "canceled_order": 医嘱带明确取消时间
    - "invalid_status": 状态字段明确表示作废/取消/撤销/删除/未执行/待报/草稿等
    - "status_title_conflict": 状态字段非空且非无效词，但文书标题明确提示已作废/撤销等
    - "invalid_title": 文书标题明确提示已作废/撤销/删除/无效/草稿
    - "": 未发现显式文书有效性问题（注意：不代表已正向证明终版或事件发生）
    """
    if str(row.get("canceled_datetime") or "").strip():
        return "canceled_order"
    if row_has_non_occurred_status(row):
        return "invalid_status"
    if title_has_invalid_document_cue(row):
        has_status = any(str(row.get(field) or "").strip() for field in _STATUS_FIELDS)
        return "status_title_conflict" if has_status else "invalid_title"
    return ""


# ---------------------------------------------------------------------------
# 2. 单篇文书/原始字段内容有效性（截断检测 + 原始字段空壳/模板识别）
# ---------------------------------------------------------------------------

_TRUNCATION_TEXT_MARKERS: tuple[str, ...] = (
    "[截断]",
    "[内容截断]",
    "[正文截断]",
    "[已截断]",
    "[truncated]",
    "[content truncated]",
    "【截断】",
    "【内容截断】",
    "【正文截断】",
    "【已截断】",
)
_ROW_TRUNCATED_FLAGS: tuple[str, ...] = (
    "truncated",
    "content_truncated",
    "record_content_truncated",
)
_ROW_COMPLETE_FLAGS: tuple[str, ...] = (
    "content_complete",
    "record_content_complete",
)


def text_has_truncation_marker(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    lowered = value.lower()
    return any(marker in lowered for marker in _TRUNCATION_TEXT_MARKERS)


def document_content_integrity_issue(
    row: Mapping[str, Any],
    *,
    texts: Iterable[Any] = (),
    uses_full_body: bool = True,
    field_name: str | None = None,
) -> str:
    """检查单篇文书或所消费字段是否截断/完整度未证实；无问题返回空串。

    返回值：
    - "body_truncated": 存在明确截断标记或截断布尔标志
    - "body_scope_unproven": 显式声明正文/字段不完整（complete=False）
    - "": 完整性校验通过
    """
    if row.get("truncated") is True:
        return "body_truncated"
    if field_name:
        if row.get(f"{field_name}_truncated") is True:
            return "body_truncated"
        if row.get(f"{field_name}_complete") is False:
            return "body_scope_unproven"
    if uses_full_body:
        if any(row.get(flag) is True for flag in _ROW_TRUNCATED_FLAGS):
            return "body_truncated"
        if any(row.get(flag) is False for flag in _ROW_COMPLETE_FLAGS):
            return "body_scope_unproven"
        if text_has_truncation_marker(row.get("record_content")):
            return "body_truncated"
    for item in texts:
        if text_has_truncation_marker(item):
            return "body_truncated"
    return ""


_CLAUSE_SPLIT = re.compile(r"[\r\n。；;！!]+")
_LEADING_LABEL = re.compile(
    r"^[ \t]*(?:[（(]?[一二三四五六七八九十\d]+[）)、.．][ \t]*)?"
    r"[【\[]?(?:主诉|现病史|既往史|病例特点|初步诊断|诊断依据|鉴别诊断|诊疗计划|诊疗经过|入院情况|出院情况|出院医嘱|"
    r"阳性辅助检查|病情转归|抢救记录|抢救经过|病情变化(?:情况)?|抢救时间|抢救措施|抢救结果|参加(?:抢救)?(?:医务)?人员(?:姓名)?|"
    r"(?:专业技术)?职称|手术名称|手术经过|手术过程|手术记录|手术开始时间|手术结束时间|"
    r"病理诊断|镜下所见|肉眼所见|病理结果|标本名称|输血记录|输血经过|转出记录|转入记录|危急值记录|"
    r"记录内容|病历内容|正文|备注|说明)[】\]]?[ \t]*[:：][ \t]*"
)
_DIRECTIVE_OR_EDIT_VERB = re.compile(
    r"(?:填写|输入|录入|补充|完善|书写|编辑|描述|提供|添加|粘贴|点击|选择|维护)"
)
_ABSENCE_OR_SHELL_CUE = re.compile(
    r"(?:暂无|尚无|暂未|尚未|未填|待填|待补|待完|待写|待录|空模板|模板|空白|占位|不详|同上|同前|详见|见上|见前|见入院|见首页|无|略|null|none|tbd|todo|n/?a)",
    re.IGNORECASE,
)
_META_TEMPLATE_TOKENS = re.compile(
    r"(?:"
    r"请|可|应|须|需|要|按|按照|根据|依据|在|于|到|向|此|此处|这里|本处|该处|下方|以下|上面|上述|以上|框内|栏内|内|中|"
    r"点击|选择|填写|输入|录入|补充|完善|书写|编辑|记录|描述|提供|添加|粘贴|维护|更新|审核|出具|返回|报告|"
    r"待|未|暂未|尚未|暂无|尚无|无|没有|不|非|为空|空模板|模板|空白|占位|略|同上|同前|不详|详见|见|上文|前文|首页|"
    r"的|相关|具体|详细|完整|对应|实际|当前|本次|本项|此项|特殊|异常|有效|明确|可提供|"
    r"病历|电子病历|临床|医学|住院|入院记录|首次病程记录|首次病程|出院记录|抢救记录|手术记录|输血记录|病理报告|"
    r"现病史|病例特点|诊疗经过|入院情况|出院情况|出院医嘱|病情变化|抢救时间|抢救措施|抢救结果|参加人员|姓名|专业技术职称|职称|手术名称|"
    r"内容|信息|资料|记录|情况|描述|文字|文本|正文|项目|栏目|字段|名称|摘要|"
    r"null|none|tbd|todo|na"
    r")",
    re.IGNORECASE,
)
_DIRECTIVE_EXTRA_TOKENS = re.compile(r"(?:患者|病人|医生|医师|病情|过程|经过)")
_PURE_TIMESTAMP_OR_ID = re.compile(
    r"^(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)?|[A-Za-z0-9_\-/:.]+)$"
)


def usable_documents(
    rows: Iterable[Mapping[str, Any]],
) -> tuple[tuple[Mapping[str, Any], ...], str]:
    """分离可用原行与受损文书，不能将过滤后零行解释为医生没写。"""
    valid = []
    issue = ""
    for row in rows:
        if document_content_integrity_issue(row):
            issue = "source_truncated"
        elif document_validity_issue(row):
            issue = issue or "required_field_missing"
        else:
            valid.append(row)
    return tuple(valid), issue


def _strip_leading_labels(text: str) -> str:
    cur = text.strip()
    while cur:
        nxt = _LEADING_LABEL.sub("", cur).strip()
        if nxt == cur:
            break
        cur = nxt
    return cur


def _clause_is_template_or_non_clinical(clause: str) -> bool:
    """判断原始临床字段的单个分句是否仅为字段标签、模板提示或无临床信息占位句。"""
    text = _strip_leading_labels(clause)
    if not text:
        return True
    if _PURE_TIMESTAMP_OR_ID.fullmatch(text):
        return True
    compact = re.sub(r"[\W_]+", "", text)
    if not compact:
        return True
    if re.fullmatch(r"\d+", compact):
        return True
    has_meta_cue = bool(
        _DIRECTIVE_OR_EDIT_VERB.search(compact) or _ABSENCE_OR_SHELL_CUE.search(compact)
    )
    if has_meta_cue:
        remainder = _META_TEMPLATE_TOKENS.sub("", compact)
        remainder = _DIRECTIVE_EXTRA_TOKENS.sub("", remainder)
        remainder = re.sub(r"[\W\d_]+", "", remainder)
        if len(remainder) < 2:
            return True
    shell_remainder = _META_TEMPLATE_TOKENS.sub("", compact)
    shell_remainder = re.sub(r"[\W\d_]+", "", shell_remainder)
    return len(shell_remainder) < 2


def is_template_or_non_clinical_text(value: Any) -> bool:
    """若原始临床字段值全部由空行、字段标签、模板提示词或占位说明组成，返回 True。

    调用方必须传入原始临床字段值，严禁传入已拼接英文字段名/前缀的格式化展示文本。
    """
    if not isinstance(value, str) or not value.strip():
        return True
    clauses = [part.strip() for part in _CLAUSE_SPLIT.split(value) if part.strip()]
    if not clauses:
        return True
    return all(_clause_is_template_or_non_clinical(clause) for clause in clauses)


def has_substantive_clinical_content(value: Any) -> bool:
    return not is_template_or_non_clinical_text(value)


def row_has_substantive_clinical_fields(
    row: Mapping[str, Any],
    fields: Iterable[str],
) -> bool:
    """对原始临床字段逐项检验，至少存在一项实质临床内容才返回 True。"""
    return any(has_substantive_clinical_content(row.get(field)) for field in fields)


DISCHARGE_COURSE_NARRATIVE_FIELDS: tuple[str, ...] = (
    "treatment_course",
    "record_content",
    "admission_condition",
    "discharge_condition",
    "discharge_sympton_condition",
    "positive_assist_exam",
    "condition_transform",
)


def is_discharge_course_empty_or_template_shell(row: Mapping[str, Any]) -> bool:
    """判断出院记录在诊疗经过核查视角下是否属于空壳或模板提示文书。

    判定基于原始临床字段值，不把程序字段名、document_id、时间戳或仅含出院医嘱当作诊疗经过正文：
    - 若存在 record_content 键且 record_content 与 treatment_course 均无实质临床内容，视为空壳/模板；
    - 若全部诊疗叙述字段均无实质临床内容（即使有出院医嘱、出院时间或文书编号），视为空壳/模板。
    """
    has_primary_body = has_substantive_clinical_content(
        row.get("record_content")
    ) or has_substantive_clinical_content(row.get("treatment_course"))
    if "record_content" in row and not has_primary_body:
        return True
    return not row_has_substantive_clinical_fields(row, DISCHARGE_COURSE_NARRATIVE_FIELDS)
