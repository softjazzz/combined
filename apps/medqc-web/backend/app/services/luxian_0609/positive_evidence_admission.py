"""LX0609 正向文书证据统一准入门控。

围绕四个必要条件统一核验规则放行 `positive_document_refs` 所需的正向证据：
1. 文书身份有效性：同次住院唯一业务主键、无已知作废/撤销/删除/无效状态、无明确无效标题或状态-标题冲突。
2. 文书内容有效性：对原始临床字段值（拼接字段标签/展示前缀之前）判别实质临床内容，区分查询截断与单篇文书/字段截断。
3. 业务事件有效性：逐来源按生产可达字段定义事件实际发生的正向证明，拒绝取消/否定/计划/待执行/待报及无正向执行依据的记录。
4. 具体缺陷有效性：由各规则结合上述三层门控核验缺陷与最终绑定证据逐项一致。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterable, Literal, Mapping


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
    r"作废|已作废|取消|已取消|撤销|已撤销|删除|已删除|停用|已停用|退回|已退回|拒收|无效|"
    r"未执行|未实施|未进行|未开展|未完成|待执行|待手术|拟行|计划|暂缓|暂停|"
    r"待报|待回报|待审|待审核|待发|待发布|未报|未出|未出具|尚未出具|草稿|废稿|"
    r"cancelled|canceled|void|voided|revoked|deleted|invalid|pending|planned|unperformed|not_performed|draft"
    r")$",
    re.IGNORECASE,
)
_NON_OCCURRED_STATUS_SUBSTRING = re.compile(
    r"(?:作废|撤销|取消|删除|退回|拒收|无效|废稿|草稿|未执行|未实施|未进行|待执行|待报|待回报|未出具|尚未出具)",
)
# 标题仅用于识别明确的无效/作废/撤销/删除/草稿提示，绝不能反向证明文书有效。
_INVALID_TITLE_CUE = re.compile(
    r"(?:已?作废|已?撤销|已?取消|已?删除|无效(?:版本|病历|文书|记录)?|废稿|草稿|测试(?:病历|文书|记录)?|"
    r"\b(?:void|voided|cancelled|canceled|revoked|deleted|invalid|draft)\b)",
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
        if _NON_OCCURRED_STATUS_EXACT.fullmatch(raw) or _NON_OCCURRED_STATUS_SUBSTRING.search(raw):
            return True
    return False


def title_has_invalid_document_cue(row: Mapping[str, Any]) -> bool:
    title = str(row.get("document_title") or "").strip()
    return bool(title and _INVALID_TITLE_CUE.search(title))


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
# 2. 单篇文书/原始字段内容有效性（截断检测 + 原始字段实质临床内容识别）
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
_SUBCLAUSE_SPLIT = re.compile(r"[，,、]+")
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


# ---------------------------------------------------------------------------
# 3. 业务事件有效性：逐来源事件实际发生的正向证明合同
# ---------------------------------------------------------------------------

EventState = Literal["occurred", "not_occurred", "unproven"]


@dataclass(frozen=True)
class EventAdmissionResult:
    state: EventState
    reason: str


# 通用语义模态识别（排除既往史，区分已取消/拒绝/未执行、计划/待定/待报与实际已发生）
_HISTORICAL_PREFIX = re.compile(r"(?:既往|曾于|曾经|多年前|数年前|幼时|外院曾)")
_CURRENT_SCOPE_SHIFT = re.compile(r"(?:本次|今日|入院后|住院期间|此次|现|术中|术后)")
_CANCEL_OR_REFUSE_MODALITY = re.compile(
    r"(?:取消|撤销|作废|放弃|终止|暂停|暂缓|拒绝|否认|退回|拒收|撤回|误报)"
)
_UNPERFORMED_MODALITY = re.compile(
    r"(?:未行|未进行|未实施|未开展|未采取|未开始|尚未开始|未予|不予|无需|不需|并未|暂未|尚未|未做|未接受|没有进行|没有实施|没有开展|没有采取|无)"
)
_PLANNED_OR_PENDING_MODALITY = re.compile(
    r"(?:拟行|拟于|拟明日|拟择期|拟定|拟做|拟予|拟|计划|预约|准备|择期|备行|"
    r"(?:建议|考虑|评估)(?:择期|进一步|明日|后续|再)?(?:在?(?:全麻|局麻|腰麻|硬膜外|联合麻醉|神经阻滞|麻醉)下)?(?:行|进行|实施|开展|手术|输血|抢救|转科)|"
    r"必要时|酌情|若需|如需|如果|倘若|如无禁忌|如病情允许|"
    r"待签字|待家属签字|待手术|待定|待报|待出|待回报|待审核|待发|待结果|尚未出具|暂未出具|未出具|未报出|备血未输|配血备|等待)"
)

_DATETIME_VALUE = re.compile(
    r"^\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:[ T]\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)?$"
)
_PRECISE_DATETIME_VALUE = re.compile(
    r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?[ T](\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?$"
)


def _iter_current_clauses(texts: Iterable[str]) -> list[str]:
    """拆分分句并剥离前缀标签，跳过纯既往史分句。"""
    result: list[str] = []
    for raw_text in texts:
        for raw_clause in _CLAUSE_SPLIT.split(raw_text):
            clause = _strip_leading_labels(raw_clause)
            if not clause:
                continue
            hist = _HISTORICAL_PREFIX.search(clause)
            curr = _CURRENT_SCOPE_SHIFT.search(clause)
            if hist and (not curr or curr.start() < hist.start()):
                continue
            result.append(clause)
    return result


def _subclauses(clause: str) -> list[str]:
    return [part.strip() for part in _SUBCLAUSE_SPLIT.split(clause) if part.strip()]


def _has_valid_timestamp(value: Any) -> bool:
    text = str(value or "").strip()
    return bool(text and _DATETIME_VALUE.fullmatch(text))


def _parse_precise_timestamp(value: Any) -> tuple[int, int, int, int, int, int] | None:
    text = str(value or "").strip()
    match = _PRECISE_DATETIME_VALUE.fullmatch(text)
    if not match:
        return None
    year, month, day, hour, minute, second = (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        int(match.group(4)),
        int(match.group(5)),
        int(match.group(6) or 0),
    )
    if not (1 <= month <= 12 and 1 <= day <= 31 and 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    return (year, month, day, hour, minute, second)


# --- 3.1 surgery_record ---
_SURGERY_OTHER_EVENT_SUBCLAUSE = re.compile(
    r"(?:术中|术后)?(?:未|无)(?:输血|抢救|转科|并发症|明显出血|特殊不适|异常)"
)
_SURGERY_SUBJECT = re.compile(
    r"(?:手术|(?:切开|切除|探查|吻合|修补|造口|引流|置管|清创|固定|取石|移植|穿刺|活检|成形|复位)术?)"
)
_SURGERY_POSITIVE_EXECUTION = re.compile(
    r"(?:"
    r"(?:全麻|局麻|腰麻|硬膜外|联合麻醉|神经阻滞|麻醉(?:生效|满意)?后?)下?(?:行|实施|开展)[^。；;\n]{1,36}(?:术|切除|修补|吻合|探查|引流|置管|清创|固定|取石|造口|移植|穿刺|活检|成形|复位)"
    r"|(?:已行|完成|顺利完成)[^。；;\n]{0,24}(?:手术|术)"
    r"|术中见|术中出血|常规消毒铺巾|消毒铺巾|逐层切开|逐层关腹|切口缝合|止血彻底|关腹|术毕|手术顺利|术程顺利|术后安返|安返病房|安返ICU"
    r")"
)


def _assess_surgery_record(row: Mapping[str, Any]) -> EventAdmissionResult:
    surgery_name = str(row.get("surgery_name") or "").strip()
    surgery_process = str(row.get("surgery_process") or "").strip()
    record_content = str(row.get("record_content") or "").strip()
    texts = tuple(t for t in (surgery_name, surgery_process, record_content) if t)
    if not texts:
        return EventAdmissionResult("unproven", "surgery_text_missing")

    # 1) 逐句检查取消/拒绝/未实施/计划待执行（忽略既往史与术中未输血等其他事件）
    body_texts = tuple(t for t in (surgery_process, record_content) if t)
    for clause in _iter_current_clauses(texts):
        for sub in _subclauses(clause):
            if _SURGERY_OTHER_EVENT_SUBCLAUSE.search(sub):
                continue
            if _CANCEL_OR_REFUSE_MODALITY.search(sub):
                return EventAdmissionResult("not_occurred", "surgery_cancelled_or_refused")
            if _UNPERFORMED_MODALITY.search(sub) and (
                _SURGERY_SUBJECT.search(sub) or len(sub) <= 12
            ):
                if not re.search(r"既往.*手术史", sub):
                    return EventAdmissionResult("not_occurred", "surgery_unperformed")
            if _PLANNED_OR_PENDING_MODALITY.search(sub) and (
                _SURGERY_SUBJECT.search(sub) or re.search(r"(?:待签字|待家属|待定|择期|预约|计划)", sub)
            ):
                return EventAdmissionResult("not_occurred", "surgery_planned_or_pending")

    # 2) 正向证明：实际手术经过/术中术后完成叙述，或结构化起止时间+实质手术名称（且正文无冲突）
    for clause in _iter_current_clauses(body_texts):
        if has_substantive_clinical_content(clause) and _SURGERY_POSITIVE_EXECUTION.search(clause):
            return EventAdmissionResult("occurred", "surgery_execution_narrative_confirmed")

    begin_ts = _parse_precise_timestamp(row.get("surgery_begin_time") or row.get("surgery_begin_datetime"))
    end_ts = _parse_precise_timestamp(row.get("surgery_end_time") or row.get("surgery_end_datetime"))
    if has_substantive_clinical_content(surgery_name) and begin_ts is not None and end_ts is not None and begin_ts <= end_ts:
        if not body_texts or any(has_substantive_clinical_content(t) for t in body_texts):
            return EventAdmissionResult("occurred", "surgery_structured_times_confirmed")

    return EventAdmissionResult("unproven", "surgery_execution_unproven")


# --- 3.2 rescue_record（08-01-05 与 09-01-02 统一共用合同） ---
_RESCUE_WHOLE_EVENT_NON_OCCURRED = re.compile(
    r"(?:"
    r"(?:本次|该次)?抢救(?:已|被)?(?:取消|撤销|作废|暂停|暂缓|终止|放弃)"
    r"|(?:取消|撤销|作废|拒绝|否认)(?:本次|该次)?抢救"
    r"|(?:未|没有|并未|尚未|暂未|无需|不需)(?:行|进行|实施|开展|启动|采取|发生)(?:本次|任何)?(?:抢救|抢救措施)"
    r"|无抢救(?:记录|经过)"
    r"|家属拒绝(?:心肺复苏|抢救|复苏)"
    r")"
)
_RESCUE_SUBJECT = re.compile(r"(?:抢救|心肺复苏|CPR|急救|复苏|除颤|插管|按压|措施)", re.IGNORECASE)
_RESCUE_POSITIVE_PROOF = re.compile(
    r"(?:"
    r"立即(?:给予|予|行|进行|启动)|即刻(?:给予|予|行|进行)|急行|急予|予(?:高流量)?吸氧|给予(?:高流量)?吸氧"
    r"|胸外(?:心脏)?按压|心肺复苏|CPR|电除颤|除颤|气管插管|呼吸机|球囊辅助通气|心电监护|建立静脉通路"
    r"|静脉推注|静推|静滴|微量泵|泵入|肾上腺素|阿托品|去甲肾上腺素|多巴胺|胺碘酮|利多卡因|甲强龙|地塞米松|硝酸甘油"
    r"|抢救措施\s*[:：]\s*\S|抢救经过\s*[:：]\s*\S|经(?:积极)?抢救|抢救成功|抢救无效|宣布临床死亡"
    r"|恢复自主心律|恢复窦性心律|呼吸困难改善|生命体征(?:稳定|平稳|趋稳)|症状(?:缓解|好转)"
    r"|抢救(?:开始|结束)?时间\s*[:：]\s*\d"
    r"|病情变化(?:情况)?\s*[:：]\s*[^。；;\n]*(?:突发|骤停|休克|室颤|意识丧失|呼之不应|呼吸困难|血氧|血压|发绀|抽搐|昏迷|大出血|危重)"
    r")",
    re.IGNORECASE,
)


def _assess_rescue_record(row: Mapping[str, Any]) -> EventAdmissionResult:
    body = str(row.get("record_content") or "").strip()
    if not has_substantive_clinical_content(body):
        return EventAdmissionResult("unproven", "rescue_body_non_clinical")

    clauses = _iter_current_clauses((body,))
    has_non_actual_rescue_clause = False
    has_positive_rescue_clause = False

    for clause in clauses:
        # 1) 明确针对整次抢救事件的取消/拒绝/未实施，直接拒绝（不因其他文本放行）
        if _RESCUE_WHOLE_EVENT_NON_OCCURRED.search(clause):
            return EventAdmissionResult("not_occurred", "rescue_cancelled_or_unperformed")

        # 2) 单分句内若表达某项具体抢救/时间属于取消、否定或计划，该分句不可作为正向成立依据
        clause_is_non_actual = False
        for sub in _subclauses(clause):
            if re.search(r"(?:无|未见)(?:明显)?(?:改善|缓解|好转|恢复|自主呼吸|自主心律|反应)", sub):
                continue
            if _CANCEL_OR_REFUSE_MODALITY.search(sub) and (
                _RESCUE_SUBJECT.search(sub) or len(sub) <= 16
            ):
                clause_is_non_actual = True
                break
            if (_UNPERFORMED_MODALITY.search(sub) or _PLANNED_OR_PENDING_MODALITY.search(sub)) and (
                _RESCUE_SUBJECT.search(sub)
            ):
                clause_is_non_actual = True
                break
        if clause_is_non_actual:
            has_non_actual_rescue_clause = True
            continue

        # 3) 仅从非既往、非取消、非否定、非计划的分句中核验实际抢救成立的正向临床证据
        if _RESCUE_POSITIVE_PROOF.search(clause):
            has_positive_rescue_clause = True

    if has_positive_rescue_clause:
        return EventAdmissionResult("occurred", "rescue_episode_confirmed")
    if has_non_actual_rescue_clause:
        return EventAdmissionResult("not_occurred", "rescue_non_actual_only")
    return EventAdmissionResult("unproven", "rescue_occurrence_unproven")


# --- 3.3 bloodtrans_record ---
_BLOODTRANS_SUBJECT = re.compile(r"(?:输血|红细胞|血浆|血小板|冷沉淀|全血|自体血|备血|配血|输注)")
_BLOODTRANS_POSITIVE_PROOF = re.compile(
    r"(?:"
    r"(?:静脉)?输注[^。；;\n]{0,24}(?:红细胞|血浆|血小板|冷沉淀|全血|自体血)"
    r"|(?:已输|完成输血|输血完毕|输血结束|输血顺利|输血过程顺利|输血后|给予[^。；;\n]{0,12}输血|予[^。；;\n]{0,12}输血)"
    r"|(?:去白细胞)?(?:悬浮)?红细胞\s*\d+(?:\.\d+)?\s*(?:U|u|单位|袋|ml|mL|毫升)[^。；;\n]*(?:输注|已输|完毕|顺利|无.*反应|未见.*反应)"
    r"|(?:新鲜冰冻)?血浆\s*\d+(?:\.\d+)?\s*(?:ml|mL|毫升|袋)[^。；;\n]*(?:输注|已输|完毕|顺利|无.*反应|未见.*反应)"
    r"|血小板\s*\d+(?:\.\d+)?\s*(?:个?治疗量|U|u|单位|袋|ml|mL)[^。；;\n]*(?:输注|已输|完毕|顺利|无.*反应|未见.*反应)"
    r"|无(?:明显)?输血(?:不良)?反应|未见(?:明显)?输血(?:不良)?反应"
    r")"
)


def _assess_bloodtrans_record(row: Mapping[str, Any]) -> EventAdmissionResult:
    body = str(row.get("record_content") or "").strip()
    if not has_substantive_clinical_content(body):
        return EventAdmissionResult("unproven", "bloodtrans_body_non_clinical")

    clauses = _iter_current_clauses((body,))
    for clause in clauses:
        for sub in _subclauses(clause):
            if re.search(r"(?:无|未见)(?:明显)?(?:输血)?(?:不良)?反应", sub):
                continue
            if _CANCEL_OR_REFUSE_MODALITY.search(sub):
                return EventAdmissionResult("not_occurred", "bloodtrans_cancelled_or_refused")
            if _UNPERFORMED_MODALITY.search(sub) and (
                _BLOODTRANS_SUBJECT.search(sub) or re.search(r"开始|执行|进行", sub)
            ):
                return EventAdmissionResult("not_occurred", "bloodtrans_unperformed")
            if _PLANNED_OR_PENDING_MODALITY.search(sub) and (
                _BLOODTRANS_SUBJECT.search(sub) or re.search(r"开始|输注|备血|配血", sub)
            ):
                return EventAdmissionResult("not_occurred", "bloodtrans_planned_or_pending")

    for clause in clauses:
        if _BLOODTRANS_POSITIVE_PROOF.search(clause):
            return EventAdmissionResult("occurred", "bloodtrans_administration_confirmed")

    return EventAdmissionResult("unproven", "bloodtrans_execution_unproven")


# --- 3.4 pathology_exam_report ---
_PATHOLOGY_PENDING_OR_INVALID = re.compile(
    r"(?:"
    r"(?:病理|检查|检验|免疫组化)?(?:报告|结果|诊断)?(?:尚|暂|仍)?(?:未|没有)(?:出|出具|回报|回示|返回|发出|发布|完成|审核|报出)"
    r"|(?:病理|报告|结果|诊断)(?:待定|待出|待报|待发|待审|待回报|待补|待进一步|待免疫组化)"
    r"|(?:等待|待)[^。；;\n]{0,16}(?:报告|结果|回报|出具|审核|免疫组化|出报告|发报告)"
    r"|(?:标本|病理)(?:已)?(?:退回|拒收|取消|作废|撤销)"
    r"|(?:取消|撤销|作废)(?:病理)?(?:送检|检查|报告)"
    r"|(?:标本)?已(?:送检|收样|接收|取材|包埋|制片)(?:[，,]?正在(?:制片|染色|检测))?$"
    r")"
)
_PATHOLOGY_POSITIVE_FINDING = re.compile(
    r"(?:病理诊断|镜下所见|肉眼所见|免疫组化|病理示|病理提示|病理考虑|符合|见[^。；;\n]{0,12}(?:细胞|腺体|组织|浸润|增生)|"
    r"癌|瘤|息肉|增生|炎症|炎性|慢性炎|急性炎|胆囊炎|胃炎|肠炎|坏死|纤维化|黏膜|间质|异型|上皮|淋巴结|肉芽肿|囊肿|结节)"
)


def _assess_pathology_exam_report(row: Mapping[str, Any]) -> EventAdmissionResult:
    diagnosis = str(row.get("diagnosis") or "").strip()
    microscope = str(row.get("microscope_findings") or "").strip()
    record_content = str(row.get("record_content") or "").strip()
    texts = tuple(t for t in (diagnosis, microscope, record_content) if t)
    if not texts:
        return EventAdmissionResult("unproven", "pathology_result_empty")

    for clause in _iter_current_clauses(texts):
        if _PATHOLOGY_PENDING_OR_INVALID.search(clause):
            return EventAdmissionResult("not_occurred", "pathology_report_pending_or_invalid")

    if has_substantive_clinical_content(diagnosis) or has_substantive_clinical_content(microscope):
        return EventAdmissionResult("occurred", "pathology_structured_diagnosis_confirmed")

    for clause in _iter_current_clauses((record_content,)):
        if has_substantive_clinical_content(clause) and _PATHOLOGY_POSITIVE_FINDING.search(clause):
            return EventAdmissionResult("occurred", "pathology_body_finding_confirmed")

    return EventAdmissionResult("unproven", "pathology_result_unproven")


# --- 3.5 transfer_out_record / transfer_in_record ---
_TRANSFER_SUBJECT = re.compile(r"(?:转科|转出|转入|转至|ICU)", re.IGNORECASE)
_TRANSFER_POSITIVE_NARRATIVE = re.compile(
    r"(?:已转入|已转出|转入[^。；;\n]{1,16}(?:科|ICU|病房|病区)|转出至[^。；;\n]{1,16}(?:科|ICU|病房|病区)|"
    r"由[^。；;\n]{1,16}(?:科|ICU|病房|病区)转入|转至[^。；;\n]{1,16}(?:科|ICU|病房|病区)|转科经过)",
    re.IGNORECASE,
)


def _assess_transfer_document_record(row: Mapping[str, Any]) -> EventAdmissionResult:
    out_dept = str(row.get("transferout_department") or "").strip()
    in_dept = str(row.get("transferin_department") or "").strip()
    purpose = str(row.get("transfer_purpose") or "").strip()
    body = str(row.get("record_content") or "").strip()
    texts = tuple(t for t in (out_dept, in_dept, purpose, body) if t)

    # 绝不凭文书标题 + 时间戳放行
    if not texts:
        return EventAdmissionResult("unproven", "transfer_title_time_only")

    for clause in _iter_current_clauses(texts):
        for sub in _subclauses(clause):
            if _CANCEL_OR_REFUSE_MODALITY.search(sub) and _TRANSFER_SUBJECT.search(sub):
                return EventAdmissionResult("not_occurred", "transfer_cancelled_or_refused")
            if _UNPERFORMED_MODALITY.search(sub) and _TRANSFER_SUBJECT.search(sub):
                return EventAdmissionResult("not_occurred", "transfer_unperformed")
            if _PLANNED_OR_PENDING_MODALITY.search(sub) and _TRANSFER_SUBJECT.search(sub):
                return EventAdmissionResult("not_occurred", "transfer_planned_or_pending")

    has_out = has_substantive_clinical_content(out_dept)
    has_in = has_substantive_clinical_content(in_dept)
    if has_out and has_in:
        return EventAdmissionResult("occurred", "transfer_departments_confirmed")
    if (has_out or has_in) and has_substantive_clinical_content(purpose) and (
        _has_valid_timestamp(row.get("transfer_date")) or _has_valid_timestamp(row.get("submit_datetime"))
    ):
        return EventAdmissionResult("occurred", "transfer_department_and_purpose_confirmed")

    for clause in _iter_current_clauses((body,)):
        if has_substantive_clinical_content(clause) and _TRANSFER_POSITIVE_NARRATIVE.search(clause):
            return EventAdmissionResult("occurred", "transfer_narrative_confirmed")

    return EventAdmissionResult("unproven", "transfer_occurrence_unproven")


# --- 3.6 inpat_nondrug_order（仅用于 08-01-05 转科医嘱） ---
_TRANSFER_ORDER_COMPLETED_STATUSES = frozenset({"已完成", "已执行", "执行完成", "completed"})
_TRANSFER_ORDER_DESTINATION = re.compile(
    r"(?:转科|转入(?:ICU|[\u4e00-\u9fffA-Za-z0-9]+科))",
    re.IGNORECASE,
)


def _assess_transfer_order_record(row: Mapping[str, Any]) -> EventAdmissionResult:
    order_name = str(row.get("order_name") or "").strip()
    body = str(row.get("record_content") or "").strip()
    texts = tuple(t for t in (order_name, body) if t)
    if not texts:
        return EventAdmissionResult("unproven", "transfer_order_name_missing")

    for clause in _iter_current_clauses(texts):
        for sub in _subclauses(clause):
            if _CANCEL_OR_REFUSE_MODALITY.search(sub) or _UNPERFORMED_MODALITY.search(sub) or _PLANNED_OR_PENDING_MODALITY.search(sub):
                if _TRANSFER_SUBJECT.search(sub):
                    return EventAdmissionResult("not_occurred", "transfer_order_non_occurred_text")

    if not any(_TRANSFER_ORDER_DESTINATION.search(t) for t in texts):
        return EventAdmissionResult("unproven", "transfer_order_destination_unproven")

    # 裸“新开”/“核实”/“执行”或空状态仅代表开立或医嘱流转，不足以单独证明患者实际完成转科；
    # 仅在医嘱具备明确完成态时才可正向放行，其余保留 data_gap。
    status = str(row.get("order_status") or "").strip()
    if status.lower() in _TRANSFER_ORDER_COMPLETED_STATUSES or status in _TRANSFER_ORDER_COMPLETED_STATUSES:
        return EventAdmissionResult("occurred", "transfer_order_completed_status_confirmed")

    return EventAdmissionResult("unproven", "transfer_order_completion_unproven")


# --- 3.7 crisis_value_record ---
_CRISIS_POSITIVE_PROOF = re.compile(
    r"(?:"
    r"(?:血钾|血钠|血钙|血糖|血红蛋白|Hb|血小板|PLT|白细胞|WBC|肌钙蛋白|cTnI|BNP|肌酐|尿素|乳酸|氧分压|PaO2|二氧化碳分压|pH|INR|APTT|PT|D-二聚体|淀粉酶|胆红素)"
    r"[^。；;\n]{0,12}\d+(?:\.\d+)?"
    r"|危急值[^。；;\n]{0,20}(?:\d+(?:\.\d+)?|回报|复测|处理|复查|通知医师|已处理|已予)"
    r")",
    re.IGNORECASE,
)


def _assess_crisis_value_record(row: Mapping[str, Any]) -> EventAdmissionResult:
    body = str(row.get("record_content") or "").strip()
    if not has_substantive_clinical_content(body):
        return EventAdmissionResult("unproven", "crisis_body_non_clinical")

    clauses = _iter_current_clauses((body,))
    for clause in clauses:
        for sub in _subclauses(clause):
            if _CANCEL_OR_REFUSE_MODALITY.search(sub):
                return EventAdmissionResult("not_occurred", "crisis_cancelled_or_false_alarm")
            if re.search(r"(?:非危急值|无危急值|排除危急值)", sub):
                return EventAdmissionResult("not_occurred", "crisis_negated")

    for clause in clauses:
        if _CRISIS_POSITIVE_PROOF.search(clause):
            return EventAdmissionResult("occurred", "crisis_value_finding_confirmed")

    return EventAdmissionResult("unproven", "crisis_value_unproven")


def _event_texts_for_integrity(source: str, row: Mapping[str, Any]) -> tuple[str, ...]:
    field_map = {
        "surgery_record": ("surgery_name", "surgery_process", "record_content"),
        "pathology_exam_report": ("diagnosis", "microscope_findings", "record_content"),
        "bloodtrans_record": ("record_content",),
        "rescue_record": ("record_content",),
        "crisis_value_record": ("record_content",),
        "inpat_nondrug_order": ("order_name", "record_content"),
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


def assess_positive_clinical_event(source: str, row: Mapping[str, Any]) -> EventAdmissionResult:
    """逐来源判定临床事件是否具备实际发生的可靠正向证据。

    严格区分：
    - occurred：文书有效、内容完整、无取消/否定/计划冲突，且具备该来源的正向成立证据；
    - not_occurred：存在明确作废/取消/拒绝/未执行/计划中/待报证据；
    - unproven：缺乏足以证明实际发生的正向依据（默认保留 data_gap）。
    """
    validity_issue = document_validity_issue(row)
    if validity_issue:
        return EventAdmissionResult("not_occurred", validity_issue)

    texts = _event_texts_for_integrity(source, row)
    integrity_issue = document_content_integrity_issue(row, texts=texts, uses_full_body=True)
    if integrity_issue:
        return EventAdmissionResult("unproven", integrity_issue)

    if source == "surgery_record":
        return _assess_surgery_record(row)
    if source == "rescue_record":
        return _assess_rescue_record(row)
    if source == "bloodtrans_record":
        return _assess_bloodtrans_record(row)
    if source == "pathology_exam_report":
        return _assess_pathology_exam_report(row)
    if source in {"transfer_out_record", "transfer_in_record"}:
        return _assess_transfer_document_record(row)
    if source == "inpat_nondrug_order":
        return _assess_transfer_order_record(row)
    if source == "crisis_value_record":
        return _assess_crisis_value_record(row)
    return EventAdmissionResult("unproven", "unsupported_event_source")


def verify_positive_clinical_event(source: str, row: Mapping[str, Any]) -> bool:
    """仅当来源事件被正向证明实际发生（occurred）时返回 True。"""
    return assess_positive_clinical_event(source, row).state == "occurred"
