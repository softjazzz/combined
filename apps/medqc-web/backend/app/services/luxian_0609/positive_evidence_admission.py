"""LX0609 正向文书证据统一准入门控。

用于在规则输出 `positive_document_refs` 穿透 `cdm-auto-v1` 覆盖门控之前，
统一核验单篇文书/字段的完整性、实质临床内容、来源业务身份唯一性及对应业务事件是否可靠成立，
避免以空壳、模板提示、正文截断、已取消/未发生/待报记录或重复版本作为确定问题依据。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping


# 明确的单篇文书/字段截断标记（大小写不敏感匹配）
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

# 明确无效/取消/未执行/待报状态词
_STATUS_FIELDS: tuple[str, ...] = (
    "document_status",
    "order_status",
    "surgery_status",
    "exam_status",
    "report_status",
    "status",
    "status_state",
    "perform_status",
    "execute_status",
)
_NON_OCCURRED_STATUS_PATTERN = re.compile(
    r"^(?:"
    r"作废|已作废|取消|已取消|撤销|已撤销|删除|已删除|停用|已停用|退回|已退回|拒收|"
    r"未执行|未实施|未进行|未开展|未完成|待执行|待手术|拟行|计划|暂缓|暂停|"
    r"待报|待回报|未报|未出|未出具|尚未出具|草稿|"
    r"cancelled|canceled|void|voided|revoked|deleted|pending|planned|unperformed|not_performed|draft"
    r")$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# 1. 单篇文书/字段完整性校验（区分查询完整 vs 单篇正文/字段完整）
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 2. 组合语法型模板/占位/非临床正文识别（不依赖枚举零散字符串）
# ---------------------------------------------------------------------------

_CLAUSE_SPLIT = re.compile(r"[\r\n。；;！!]+")
_LEADING_LABEL = re.compile(
    r"^[ \t]*(?:[（(]?[一二三四五六七八九十\d]+[）)、.．][ \t]*)?"
    r"[【\[]?(?:主诉|现病史|既往史|病例特点|初步诊断|诊断依据|鉴别诊断|诊疗计划|诊疗经过|出院情况|出院医嘱|"
    r"抢救记录|抢救经过|病情变化(?:情况)?|抢救时间|抢救措施|抢救结果|参加(?:抢救)?(?:医务)?人员(?:姓名)?|"
    r"(?:专业技术)?职称|手术名称|手术经过|手术过程|手术记录|手术开始时间|手术结束时间|"
    r"病理诊断|镜下所见|病理结果|标本名称|输血记录|输血经过|转出记录|转入记录|危急值记录|"
    r"记录内容|病历内容|正文|备注|说明)[】\]]?[ \t]*[:：][ \t]*"
)
_DIRECTIVE_OR_EDIT_VERB = re.compile(
    r"(?:填写|输入|录入|补充|完善|书写|编辑|描述|提供|添加|粘贴|点击|选择|维护)"
)
_ABSENCE_OR_SHELL_CUE = re.compile(
    r"(?:暂无|尚无|暂未|尚未|未填|待填|待补|待完|空模板|模板|空白|占位|不详|同上|同前|详见|见上|见前|见入院|见首页|无|略|null|none|n/?a)",
    re.IGNORECASE,
)
_META_TEMPLATE_TOKENS = re.compile(
    r"(?:"
    r"请|可|应|须|需|要|按|按照|根据|依据|在|于|到|向|此|此处|这里|本处|该处|下方|以下|上面|上述|以上|框内|栏内|内|中|"
    r"点击|选择|填写|输入|录入|补充|完善|书写|编辑|记录|描述|提供|添加|粘贴|维护|更新|审核|出具|返回|报告|"
    r"待|未|暂未|尚未|暂无|尚无|无|没有|不|非|为空|空模板|模板|空白|占位|略|同上|同前|不详|详见|见|上文|前文|首页|"
    r"的|相关|具体|详细|完整|对应|实际|当前|本次|本项|此项|特殊|异常|有效|明确|可提供|"
    r"病历|电子病历|临床|医学|住院|入院记录|首次病程记录|首次病程|出院记录|抢救记录|手术记录|输血记录|病理报告|"
    r"现病史|病例特点|诊疗经过|病情变化|抢救时间|抢救措施|抢救结果|参加人员|姓名|专业技术职称|职称|手术名称|"
    r"内容|信息|资料|记录|情况|描述|文字|文本|正文|项目|栏目|字段|名称|摘要|"
    r"null|none|na"
    r")",
    re.IGNORECASE,
)


_DIRECTIVE_EXTRA_TOKENS = re.compile(r"(?:患者|病人|医生|医师|病情|过程|经过)")


def _clause_is_template_or_non_clinical(clause: str) -> bool:
    """判断单个分句是否仅为字段标签、模板填写提示或无临床信息占位句。"""
    text = clause.strip()
    while text:
        stripped = _LEADING_LABEL.sub("", text).strip()
        if stripped == text:
            break
        text = stripped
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
    # 即使未显式出现动词，若整句完全由模板壳/标签词组成（无任何临床实词）也视为非临床正文
    shell_remainder = _META_TEMPLATE_TOKENS.sub("", compact)
    shell_remainder = re.sub(r"[\W\d_]+", "", shell_remainder)
    return len(shell_remainder) < 2


def is_template_or_non_clinical_text(value: Any) -> bool:
    """若整段文本全部由空行、字段标签、模板提示词或占位说明组成，返回 True。"""
    if not isinstance(value, str) or not value.strip():
        return True
    clauses = [part.strip() for part in _CLAUSE_SPLIT.split(value) if part.strip()]
    if not clauses:
        return True
    return all(_clause_is_template_or_non_clinical(clause) for clause in clauses)


def has_substantive_clinical_content(value: Any) -> bool:
    return not is_template_or_non_clinical_text(value)


# ---------------------------------------------------------------------------
# 3. 来源业务身份唯一性合同（不依赖展示层私有常量，不以版本键掩盖业务主键重复）
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 4. 临床事件可靠成立与非取消/非否定/非待报校验（按来源精准匹配事件语义）
# ---------------------------------------------------------------------------


def row_has_non_occurred_status(row: Mapping[str, Any]) -> bool:
    for field in _STATUS_FIELDS:
        raw = str(row.get(field) or "").strip()
        if raw and _NON_OCCURRED_STATUS_PATTERN.fullmatch(raw):
            return True
    return False


_SOURCE_NON_OCCURRED_TEXT_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "surgery_record": re.compile(
        r"(?:"
        r"(?:本次|该次|原定|拟行)?手术(?:已|被|予)?(?:取消|撤销|作废|暂停|暂缓|终止|放弃|停止)"
        r"|(?:取消|撤销|作废|暂停|暂缓|放弃|拒绝)(?:本次|该次)?手术"
        r"|(?<!既往)(?:未|没有|并未|尚未|暂未|无需|不需)(?:行|进行|实施|开展|做|接受)?(?:本次|该次|任何)?手术(?!史)"
        r"|(?<!既往)无手术(?:记录|经过)?(?!史)|(?<!既往)未手术(?!史)"
        r"|(?:手术|术)(?:待定|未定|计划中|预约中)"
        r"|^(?:拟|计划|预约|准备|待)(?:行|进行|实施|开展)?[^。；;\n]{0,24}(?:手术|术)$"
        r")"
    ),
    "rescue_record": re.compile(
        r"(?:"
        r"(?<!既往)(?:未|没有|并未|尚未|暂未|无需|不需)(?:行|进行|实施|开展|启动|发生)?(?:本次|任何)?抢救(?!史)"
        r"|(?:取消|撤销|作废|拒绝|否认)(?:本次)?抢救"
        r"|(?:本次)?抢救(?:已|被)?(?:取消|撤销|作废)"
        r"|(?<!既往)无抢救(?:记录|经过)?(?!史)"
        r")"
    ),
    "bloodtrans_record": re.compile(
        r"(?:"
        r"(?<!既往)(?:未|没有|并未|尚未|暂未|无需|不需)(?:行|进行|实施|予|给予|接受)?(?:本次|任何)?输血(?!史)"
        r"|(?:取消|撤销|作废|暂停|暂缓|拒绝)(?:本次)?输血"
        r"|(?:本次)?输血(?:已|被)?(?:取消|撤销|作废|暂停)"
        r"|备血未输|(?<!既往)无输血(?:记录|经过)?(?!史)"
        r")"
    ),
    "pathology_exam_report": re.compile(
        r"(?:"
        r"(?:病理|检查|检验)?(?:报告|结果|诊断)?(?:尚|暂|仍)?(?:未|没有)(?:出|出具|回报|回示|返回|发出|发布|完成|审核|报出)"
        r"|(?:报告|结果|诊断)(?:待出|待报|待发|待审|待回报)"
        r"|(?:等待|待)[^。；;\n]{0,16}(?:报告|结果|回报|出具|审核|出报告|发报告)"
        r"|(?:标本|病理)(?:已)?(?:退回|拒收|取消|作废|撤销)"
        r"|(?:取消|撤销|作废)(?:病理)?(?:送检|检查|报告)"
        r")"
    ),
    "transfer_out_record": re.compile(
        r"(?:(?:未|没有|取消|撤销|暂缓|暂停|拒绝|作废)(?:本次)?(?:转科|转出)|(?:转科|转出)(?:已|被)?(?:取消|撤销|暂缓|作废))"
    ),
    "transfer_in_record": re.compile(
        r"(?:(?:未|没有|取消|撤销|暂缓|暂停|拒绝|作废)(?:本次)?(?:转科|转入)|(?:转科|转入)(?:已|被)?(?:取消|撤销|暂缓|作废))"
    ),
    "inpat_nondrug_order": re.compile(
        r"(?:(?:未|取消|撤销|暂缓|暂停|作废)(?:本次)?转科|转科(?:已|被)?(?:取消|撤销|作废))"
    ),
    "crisis_value_record": re.compile(
        r"(?:(?:取消|撤销|作废|撤回)(?:本次)?危急值|危急值(?:已)?(?:取消|撤销|撤回|误报)|误报危急值|非危急值|无危急值)"
    ),
}


def _strip_leading_labels(text: str) -> str:
    cur = text.strip()
    while cur:
        nxt = _LEADING_LABEL.sub("", cur).strip()
        if nxt == cur:
            break
        cur = nxt
    return cur


def _event_texts_for_source(source: str, row: Mapping[str, Any]) -> tuple[str, ...]:
    field_map = {
        "surgery_record": ("surgery_name", "surgery_process", "record_content"),
        "pathology_exam_report": ("diagnosis", "microscope_findings", "record_content"),
        "bloodtrans_record": ("record_content",),
        "rescue_record": ("record_content",),
        "crisis_value_record": ("record_content",),
        "inpat_nondrug_order": ("order_name",),
        "transfer_out_record": (
            "transferout_department",
            "transferin_department",
            "transfer_purpose",
            "record_content",
        ),
        "transfer_in_record": (
            "transferout_department",
            "transferin_department",
            "transfer_purpose",
            "record_content",
        ),
    }
    fields = field_map.get(source, ())
    return tuple(str(row.get(k) or "").strip() for k in fields if str(row.get(k) or "").strip())


def verify_positive_clinical_event(source: str, row: Mapping[str, Any]) -> bool:
    """确认事件记录可靠代表一项实际发生的临床事件，拒绝已取消、否定、计划/待执行、待报告与空壳记录。"""
    if row_has_non_occurred_status(row):
        return False
    texts = _event_texts_for_source(source, row)
    if document_content_integrity_issue(row, texts=texts, uses_full_body=True):
        return False
    if source in {"transfer_out_record", "transfer_in_record"}:
        has_substantive = any(has_substantive_clinical_content(t) for t in texts)
        if not has_substantive:
            title = str(row.get("document_title") or "").strip()
            has_time = any(str(row.get(k) or "").strip() for k in ("transfer_date", "submit_datetime"))
            if not (title and has_time and not _NON_OCCURRED_STATUS_PATTERN.fullmatch(title)):
                return False
            # 转科文书标题允许如“转出记录/转入记录”配时间戳，但不得含取消/否定词
            check_texts = (title, *texts)
        else:
            check_texts = texts
    else:
        if not any(has_substantive_clinical_content(t) for t in texts):
            return False
        check_texts = texts

    neg_pattern = _SOURCE_NON_OCCURRED_TEXT_PATTERNS.get(source)
    if neg_pattern is not None:
        for text in check_texts:
            for raw_clause in _CLAUSE_SPLIT.split(text):
                clause = _strip_leading_labels(raw_clause)
                if not clause:
                    continue
                if neg_pattern.search(clause):
                    return False
    return True
