"""LX0609 术后规则族执行模块（04-05-01 / 04-05-02 / 04-05-03）。

从 `native_extended_document_execution.py` 拆出，围绕同一已实施手术适用性门控、
逐台次事件投影、逐文书绑定与病程正文语义抽取独立执行，不反向依赖总调度模块。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Sequence

from app.services.document_assembly.signatures import course_physician_signatures

from ..course_body_fact_extraction import (
    CourseBodyDocument,
    CourseBodyExtraction,
    extract_senior_round_facts,
    extract_surgeon_round_facts,
)
from ..decision_model import RuleDecision
from ..evidence_material import (
    EvidenceMaterialReadCache,
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from ..evidence_snapshot import Luxian0609EvidenceSnapshot
from ..source_evidence_reader import parse_strict_performed_time
from ..source_manifest import QueryStatus
from ...material_review import material_review_active, source_coverage_proven
from ..surgery_applicability import (
    conflicting_surgery_keys,
    surgery_document_issue,
    SurgeryApplicability,
    resolve_surgery_applicability,
)
from ..surgery_procedure_catalog import catalog_surgery_state
from .family_runtime import (
    ExtendedDocumentFamilyOutcome,
    build_extended_decision,
    course_body_candidate_inputs,
    resolve_horizon_rows,
    source_rows,
)
from .shared import _clean, _parse_datetime, _row_time, has_substantive_course_body_068

POSTOPERATIVE_RULE_IDS = (
    "LX0609-04-05-01",
    "LX0609-04-05-02",
    "LX0609-04-05-03",
)

# 064 院方口径：术者须亲自在术前24小时内、术后24小时内查房。
_SURGEON_ROUND_WINDOW_HOURS = 24
_PHYSICIAN_TITLE_SUFFIXES = (
    "副主任医师",
    "主任医师",
    "主治医师",
    "住院医师",
    "医师",
)
_TITLE_ROUND_MARKER_PATTERN = re.compile(r"(?:查房|巡诊)")
_TITLE_ROUND_ROLE_DESCRIPTION_PATTERN = re.compile(
    r"(?:术者\s*[:：]|手术由[^，,；;。]*完成)"
)
_MASKED_PHYSICIAN_IDENTITY_PATTERN = re.compile(r"(?:某|匿名|脱敏|[*＊×])")
_PHYSICIAN_TITLE_ALTERNATION = "副主任医师|主任医师|主治医师|住院医师|医师"
_LABEL_SURGERY_NAME_RE = re.compile(r"(?:手术名称|手术方式)\s*[:：]\s*([^\r\n；;]+)")
_LABEL_SURGERY_CODE_RE = re.compile(r"手术编码\s*[:：]\s*([^\r\n；;]+)")
_LABEL_SURGERY_BEGIN_RE = re.compile(r"(?:手术开始时间|手术时间)\s*[:：]\s*([^\r\n；;]+)")
_LABEL_SURGERY_END_RE = re.compile(r"手术结束时间\s*[:：]\s*([^\r\n；;]+)")
# 宽召回线索：日常病程仅在标题/作者/正文出现上级医师称谓线索时才作为 04-05-02 候选交给模型做语义核验。
_DAILY_SENIOR_ROUND_CLUE_RE = re.compile(
    r"(?:主任|副主任|主治|上级|教授|科主任|医疗组长|带组)"
)


def _daily_row_has_senior_round_clue(row: Mapping[str, Any]) -> bool:
    if not isinstance(row.get("record_content"), str) or not row["record_content"].strip():
        return False
    combined = " ".join(
        _clean(row.get(key))
        for key in (
            "document_title",
            "title",
            "author_name",
            "author_title",
            "author_signature",
            "doctor_signature",
            "record_content",
        )
        if _clean(row.get(key))
    )
    return bool(combined and _DAILY_SENIOR_ROUND_CLUE_RE.search(combined))


_SURGEON_ROUND_ACTION_CLUE_RE = re.compile(
    r"(?:查房|查看|查视|巡诊|看望|探视|访视|床旁|查体|指示|指导|评估|意见|嘱|随访)"
)


_NEGATED_OR_PLANNED_SURGEON_ROUND_RE = re.compile(
    r"(?:"
    r"(?:未|尚未|暂未|没有|未见|无|不曾|未曾|未能|未亲自|未到场)[^。；;\n]{0,12}(?:查房|查看|看望|探视)"
    r"|(?:查房|查看|看望|探视|床旁查看)[^。；;\n]{0,10}(?:未进行|未完成|尚未进行|暂未进行|未|尚未|暂未|没有|未见|未能|取消|暂缓|待行|待进行|拟于|计划|明日|明天|次日|推迟|延迟|不予|无法)"
    r"|(?:拟请|拟于|拟明日|拟明天|拟择期|拟行|计划请|计划明日|计划明天|计划|建议请|建议明日|建议|待|准备请|预计请|择期请)[^。；;\n]{0,18}(?:查房|查看|看望|探视)"
    r"|(?:明日|明天|次日|稍后|随后|择期|日后)[^。；;\n]{0,8}(?:查房|查看|看望|探视)"
    r")"
)
_NON_SURGEON_NAME_PREFIXES = frozenset(
    {
        "今日", "今晨", "今晚", "今早", "上午", "下午", "夜间", "晚间", "清晨", "午后",
        "当日", "当天", "次日", "昨日", "昨天", "术后", "术前", "本台", "本次", "此次",
        "患者", "病人", "拟请", "已请", "请示", "通知", "联系", "陪同", "跟随", "协助",
        "已经", "现由", "今由", "已由", "由该", "查房", "床旁", "首次", "再次", "复查",
        "继续", "汇报", "经该", "该台", "原", "现", "今", "请", "由",
    }
)


_BARE_SENIOR_ROUND_PLACEHOLDER_RE = re.compile(
    r"^(?:[\u4e00-\u9fff·]{2,4})?(?:术后|术前)?(?:上级|主任|副主任|主治|科主任)?(?:医师|医生)?"
    r"(?:术后|术前)?(?:上级)?(?:首次)?(?:查房|病程)(?:记录)?[。.:：]?$"
)
_SENIOR_SHELL_STAMP_RE = re.compile(
    r"\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s*\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)?"
)
_SENIOR_SHELL_SIG_RE = re.compile(
    r"(?:主治|主任|副主任|上级|住院|管床)?(?:医师|医生)签名\s*[:：][^\n。；;]*"
)
_SENIOR_SHELL_HEADING_RE = re.compile(
    r"(?:[\u4e00-\u9fff·]{2,4})?(?:术后|术前)?(?:上级|主任|副主任|主治|科主任)?(?:医师|医生)?"
    r"(?:术后|术前)?(?:上级)?(?:首次)?(?:查房|病程)记录\s*[:：]?"
)


def _senior_row_has_substantive_narrative(row: Mapping[str, Any]) -> bool:
    """区分含实质临床正文的上级病程与仅含标题/时间/签名/短占位的空壳记录。"""
    if not _course_row_has_body(row) or not has_substantive_course_body_068(row):
        return False
    raw = str(row.get("record_content") or row.get("content") or "")
    stripped = _SENIOR_SHELL_STAMP_RE.sub("", raw)
    stripped = _SENIOR_SHELL_SIG_RE.sub("", stripped)
    stripped = _SENIOR_SHELL_HEADING_RE.sub("", stripped)
    cleaned = re.sub(r"[\s：:。.;；，,]+", "", stripped)
    if not cleaned or _BARE_SENIOR_ROUND_PLACEHOLDER_RE.fullmatch(cleaned):
        return False
    return True


def _body_has_negated_or_planned_round_cue(row: Mapping[str, Any]) -> bool:
    """正文出现否定、计划或拟邀请查房表述时，禁止任何确定性快速放行，必须交 LLM 语义核验。"""

    text = _clean(row.get("record_content"))
    if not text:
        return False
    return bool(_NEGATED_OR_PLANNED_SURGEON_ROUND_RE.search(text))


def _row_has_surgeon_round_clue(
    row: Mapping[str, Any],
    *,
    surgeon_tokens: frozenset[str],
    other_surgeon_tokens: frozenset[str] = frozenset(),
    window_kind: str = "postop",
) -> bool:
    """04-05-01 可选模型语义复核的宽召回过滤：仅对正文含目标术者姓名或未指名术者/主刀且有查房/查看动词的行调用模型。

    纯标题边界、仅提及“手术由××完成”而无查房/查看叙述、已明确归属其他姓名主刀（如“张伟主刀医师”）、
    另一台手术术者本人书写且未提及本台术者的匿名“术者查房”、以及仅写“术前”却落入另一台术后窗口的记录
    均由确定性路径排除，不触发额外模型调用。
    """

    content = row.get("record_content")
    if not isinstance(content, str) or not content.strip():
        return False
    body_compact = re.sub(r"\s+", "", _clean(content)).lower()
    if not body_compact or not _SURGEON_ROUND_ACTION_CLUE_RE.search(body_compact):
        return False
    if any(token in body_compact for token in surgeon_tokens if token):
        return True
    if surgeon_tokens.intersection(
        _course_record_physician_tokens(row)
        | _title_round_physician_tokens(row, candidate_tokens=surgeon_tokens)
    ):
        return True
    if "术者" not in body_compact and "主刀" not in body_compact:
        return False
    if other_surgeon_tokens and other_surgeon_tokens.intersection(
        _course_record_physician_tokens(row)
    ):
        return False
    if window_kind == "postop" and "术前" in body_compact and "术后" not in body_compact:
        return False
    # 仅在明确指名另一医师姓名（如“张伟主刀医师”）时排除，绝不将“今日术者”“术后术者”等语境词误当另一术者。
    explicit_other_named = False
    has_unattributed_role = False
    for match in re.finditer(r"([\u4e00-\u9fff]{0,4})(术者|主刀)", body_compact):
        prefix = match.group(1) or ""
        if not prefix:
            has_unattributed_role = True
            continue
        if any(prefix.endswith(ctx) for ctx in _NON_SURGEON_NAME_PREFIXES):
            has_unattributed_role = True
            continue
        if any(token and prefix.endswith(token) for token in other_surgeon_tokens):
            explicit_other_named = True
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]{2,4}", prefix) and re.match(
            r"(?:医师|医生)", body_compact[match.end() :]
        ):
            explicit_other_named = True
            continue
        has_unattributed_role = True
    if explicit_other_named and not has_unattributed_role:
        return False
    return True


def _enrich_course_body_documents(
    body_documents: Sequence[CourseBodyDocument],
    body_refs: Mapping[tuple[str, int], str],
    candidates: Sequence[tuple[str, int, Mapping[str, Any]]],
) -> tuple[CourseBodyDocument, ...]:
    row_by_ref = {
        body_refs[(source, ordinal)]: row
        for source, ordinal, row in candidates
        if (source, ordinal) in body_refs
    }
    enriched: list[CourseBodyDocument] = []
    for doc in body_documents:
        row = row_by_ref.get(doc.document_ref, {})
        enriched.append(
            CourseBodyDocument(
                document_ref=doc.document_ref,
                source_type=doc.source_type,
                body=doc.body,
                document_title=_clean(row.get("document_title") or row.get("title")),
                author_name=_clean(
                    row.get("author_name")
                    or row.get("author_signature")
                    or row.get("doctor_signature")
                ),
            )
        )
    return tuple(enriched)


def _extract_labelled_field(row: Mapping[str, Any], fields: Sequence[str], pattern: re.Pattern[str]) -> str:
    for key in fields:
        value = _clean(row.get(key))
        if value:
            return value
    content = str(row.get("record_content") or "")
    if content and (match := pattern.search(content)):
        return _clean(match.group(1))
    return ""


def _parse_anesthesia_or_safecheck_time(raw: str) -> datetime | None:
    parsed = _parse_datetime(raw)
    if parsed is not None:
        return parsed
    match = re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})(?::(\d{2}))?", raw)
    if match:
        y, mo, d, h, mi, s = match.groups()
        try:
            return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0))
        except ValueError:
            return None
    return None


def _normalized_procedure_label(value: str) -> str:
    return re.sub(r"[\s，,。；;：:（）()\[\]【】]+", "", _clean(value)).lower()


def _deterministic_single_surgery_without_record(
    *,
    evidence_materials: Luxian0609EvidenceMaterialStore,
    cache: EvidenceMaterialReadCache,
    postop_first_rows: Sequence[Mapping[str, Any]],
) -> _PostoperativeSurgeryEvent | None:
    """缺 surgery_record 时的多源确定性唯一单台手术正向合规硬边界（04-05-03）。

    仅在同时满足全部确定性条件时返回单台事件；多台手术、缺术后首程或任一来源冲突均返回 None
    保持 fail-closed data_gap：
    1. postsurg_firstcourse_record 至少 1 份且全部通过身份、有效性、完整性与正文校验；
    2. anesthesia_record 恰有 1 份有效完整记录，具明确手术名称及有效开始/结束时间，且非目录排除项；
    3. surgery_safecheck_record 恰有 1 份有效记录，与麻醉记录台次键无冲突且手术名称/时间一致；
    4. 若材料快照中存在 surgery_application，则其全部申请行均指向同一日期同一术式；
    5. 全部术后首次病程记录时间均不早于手术结束时间且术式/台次键不冲突。
    """
    if not postop_first_rows:
        return None
    if surgery_document_issue(postop_first_rows, require_body=True):
        return None

    anesthesia_rows, anesthesia_error = source_rows(
        evidence_materials, "anesthesia_record", cache=cache
    )
    safecheck_rows, safecheck_error = source_rows(
        evidence_materials, "surgery_safecheck_record", cache=cache
    )
    if anesthesia_error or len(anesthesia_rows) != 1:
        return None
    if safecheck_error or len(safecheck_rows) != 1:
        return None

    anesthesia_row = anesthesia_rows[0]
    safecheck_row = safecheck_rows[0]
    if surgery_document_issue(anesthesia_rows, require_body=True):
        return None
    if surgery_document_issue(safecheck_rows, require_body=False):
        return None
    if conflicting_surgery_keys(anesthesia_row, safecheck_row):
        return None

    surgery_name = _extract_labelled_field(
        anesthesia_row, ("surgery_name", "operation_name", "procedure_name"), _LABEL_SURGERY_NAME_RE
    )
    surgery_code = _extract_labelled_field(
        anesthesia_row, ("surgery_code", "operation_code"), _LABEL_SURGERY_CODE_RE
    )
    begin_raw = _extract_labelled_field(
        anesthesia_row, ("surgery_begin_time", "surgery_begin_datetime"), _LABEL_SURGERY_BEGIN_RE
    )
    end_raw = _extract_labelled_field(
        anesthesia_row, ("surgery_end_time", "surgery_end_datetime"), _LABEL_SURGERY_END_RE
    )
    begin_time = _parse_anesthesia_or_safecheck_time(begin_raw)
    end_time = _parse_anesthesia_or_safecheck_time(end_raw)
    if not surgery_name or begin_time is None or end_time is None or begin_time > end_time:
        return None
    if catalog_surgery_state({"surgery_name": surgery_name, "surgery_code": surgery_code}) is False:
        return None

    norm_name = _normalized_procedure_label(surgery_name)
    sc_name = _extract_labelled_field(
        safecheck_row, ("surgery_name", "operation_name", "procedure_name"), _LABEL_SURGERY_NAME_RE
    )
    sc_time_raw = _extract_labelled_field(
        safecheck_row, ("surgery_begin_time", "surgery_begin_datetime"), _LABEL_SURGERY_BEGIN_RE
    )
    sc_time = _parse_anesthesia_or_safecheck_time(sc_time_raw)
    if sc_name and _normalized_procedure_label(sc_name) != norm_name:
        return None
    if sc_time is not None and sc_time.date() != begin_time.date():
        return None
    same_id = any(
        _clean(anesthesia_row.get(k)) and _clean(anesthesia_row.get(k)) == _clean(safecheck_row.get(k))
        for k in ("document_id", "surgery_id", "application_id")
    )
    same_name_and_date = bool(sc_name) and sc_time is not None and sc_time.date() == begin_time.date()
    if not (same_id or same_name_and_date):
        return None

    from ... import case_material_snapshot as material

    state = material.current()
    if state:
        app_rows = (state.get("tables") or {}).get("surgery_application") or ()
        for app_row in app_rows:
            if not isinstance(app_row, Mapping):
                return None
            app_name = _clean(app_row.get("surgery_name") or app_row.get("operation_name"))
            app_code = _clean(app_row.get("surgery_code") or app_row.get("operation_code"))
            if app_name and _normalized_procedure_label(app_name) != norm_name:
                return None
            if app_code and surgery_code and app_code != surgery_code:
                return None
            req_time = _parse_datetime(app_row.get("request_surgery_datetime"))
            if req_time is not None and req_time.date() != begin_time.date():
                return None

    for post_row in postop_first_rows:
        rec_time = _row_time(post_row)
        if rec_time is None or rec_time < end_time:
            return None
        if conflicting_surgery_keys(anesthesia_row, post_row):
            return None
        if _clean(signature := post_row.get("physician_sign_datetime")):
            signed_at = _parse_datetime(signature)
            if signed_at is None or signed_at < end_time:
                return None
        post_name = _extract_labelled_field(
            post_row, ("surgery_name", "operation_name", "procedure_name"), _LABEL_SURGERY_NAME_RE
        )
        if post_name and _normalized_procedure_label(post_name) != norm_name:
            return None

    return _PostoperativeSurgeryEvent(
        source_key="anesthesia_record",
        row=anesthesia_row,
        member_rows=(anesthesia_row, safecheck_row),
        document_id=_clean(anesthesia_row.get("document_id") or anesthesia_row.get("id"))
        or "anesthesia_record:1",
        surgery_name=surgery_name,
        surgery_end_time=end_time,
        surgeon_names=_surgery_event_surgeon_names(anesthesia_row),
        surgeon_tokens=_surgery_event_surgeon_tokens(anesthesia_row),
        surgery_begin_time=begin_time,
        surgery_time_estimated=False,
        surgery_time_date_only=False,
    )


def _course_dates(
    rows: Sequence[Mapping[str, Any]],
) -> set:
    return {
        parsed.date()
        for row in rows
        if (parsed := _row_time(row)) is not None
    }


def _course_row_has_body(row: Mapping[str, Any]) -> bool:
    """正文列明确为空时，不把日期本身当作有效病程记录。"""

    # Evidence Snapshot 的病程投影固定保留 record_content。对旧的最小测试
    # 夹具保留“未提供该列”的兼容语义，但一旦来源明确给出空列，必须按资料
    # 不完整处理，不能仅凭 record_time/标题或作者计入覆盖日期。
    if "record_content" not in row:
        return True
    return bool(_clean(row.get("record_content")))


def _qualified_surgery_rows(
    surgery_record_rows: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    return tuple(
        row for row in surgery_record_rows if catalog_surgery_state(row) is not False
    )


def _surgery_applicability_outcome(
    applicability: SurgeryApplicability,
) -> tuple[str, str] | None:
    """将规则族共用门控投影为扩展文书执行器的受控状态。"""

    if applicability.state == "applicable":
        return None
    if applicability.state == "not_applicable":
        return "not_applicable", "performed_event_absent"
    if applicability.state == "technical_error":
        return "technical_error", applicability.reason_code
    return "data_gap", applicability.reason_code


@dataclass(frozen=True)
class _PostoperativeSurgeryEvent:
    """064–066 的手术台次投影，保留组成台次的原始行以绑定证据。"""

    source_key: str
    row: Mapping[str, Any]
    document_id: str
    surgery_name: str
    surgery_end_time: datetime | None
    surgeon_names: tuple[str, ...]
    surgeon_tokens: frozenset[str]
    surgery_begin_time: datetime | None = None
    # 院方口径（2026-10-10）：源库缺实际结束时间时以开始时间推算术后起点。
    surgery_time_estimated: bool = False
    member_rows: tuple[Mapping[str, Any], ...] = ()
    # 缺手术记录、仅首页手术日期（0点）时，手术时刻未知（C23、C25 源库缺手术记录单据）。
    surgery_time_date_only: bool = False


def _body_surgeon_round_tokens(
    row: Mapping[str, Any],
    *,
    candidate_tokens: frozenset[str],
) -> frozenset[str]:
    """历史辅助函数保留以兼容模块边界检查；正文查房语义改由 LLM 核验，且对否定/计划表述恒返回空集。"""

    text = _clean(row.get("record_content"))
    if not text or _body_has_negated_or_planned_round_cue(row):
        return frozenset()
    found = set()
    for token in candidate_tokens:
        name = re.escape(token)
        title = rf"(?:{_PHYSICIAN_TITLE_ALTERNATION})?"
        role = r"(?:术者|主刀(?:医师|医生)?)"
        if re.search(
            rf"(?:{role}[：:]?\s*{name}{title}|{name}{title}[（(]?{role}[）)]?)"
            rf"[^。；;\n]{{0,12}}(?:查看|查房|看望|探视)",
            text,
        ):
            found.add(token)
    return frozenset(found)


def _normalized_physician_token(value: Any) -> str:
    token = re.sub(r"\s+", "", _clean(value)).lower()
    for suffix in _PHYSICIAN_TITLE_SUFFIXES:
        if token.endswith(suffix):
            token = token[: -len(suffix)]
            break
    return token


def _physician_identity_is_masked(value: Any) -> bool:
    """脱敏姓名不能用于证明或否定术者与查房医师是同一人。"""

    return bool(_MASKED_PHYSICIAN_IDENTITY_PATTERN.search(_clean(value)))


def _surgery_event_surgeon_tokens(row: Mapping[str, Any]) -> frozenset[str]:
    """正式手术事件只接受术者专属字段，不能把文书作者当作术者。"""

    return frozenset(
        token
        for key in (
            "surgeon",
            "surgeon_sign",
            "main_surgery_sign",
        )
        if (token := _normalized_physician_token(row.get(key)))
    )


def _surgery_event_surgeon_names(row: Mapping[str, Any]) -> tuple[str, ...]:
    """保留术者专属字段中的客户可读姓名，不展示标准化匹配 token。"""

    names: list[str] = []
    for key in ("surgeon", "surgeon_sign", "main_surgery_sign"):
        name = _clean(row.get(key))
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _course_record_physician_tokens(row: Mapping[str, Any]) -> frozenset[str]:
    """从受控作者字段或明确正文签名读取医师；提交人不替代签名。"""

    return frozenset(
        token
        for value in (
            row.get("author_name"),
            row.get("author_signature"),
            row.get("doctor_signature"),
            *course_physician_signatures(row),
        )
        if (token := _normalized_physician_token(value))
    )


def _title_round_physician_tokens(
    row: Mapping[str, Any],
    *,
    candidate_tokens: frozenset[str],
) -> frozenset[str]:
    """仅确认查房标题中、查房标记前明确列出的当前术者。"""

    title = _clean(row.get("document_title"))
    marker = _TITLE_ROUND_MARKER_PATTERN.search(title)
    if marker is None:
        return frozenset()
    title_header = title[: marker.start()]
    # 标题中的角色说明（如“手术由…完成”）不构成查房医师名单；
    # 不从正文、科室或查房标记后的附注反向推断术者。
    if _TITLE_ROUND_ROLE_DESCRIPTION_PATTERN.search(title_header):
        return frozenset()
    # 0910 源库的上级医师病程标题会将当前术者写成“姓名+主刀医师”，
    # “主刀”是角色而非姓名的一部分。只在标题开头、联合查房或明确标点边界后
    # 接受完整候选姓名，避免把较长姓名的尾部误认作当前术者。
    explicit_primary_surgeons = {
        candidate
        for candidate in candidate_tokens
        if re.search(
            rf"(?:^|联合|[，,、；;（）()]){re.escape(candidate)}主刀医师",
            title_header,
            flags=re.IGNORECASE,
        )
    }
    # 按职称分段提取完整姓名，不能用术者姓名去匹配另一姓名的后缀。
    identities = set()
    for match in re.finditer(
        r"([^，,、；;：:（）()]+?)(?:副主任医师|主任医师|主治医师|住院医师|医师)",
        title_header,
    ):
        identity = match.group(1).strip()
        # 仅剥离有明确边界的联合查房/科室前缀；其余整段保留，不能猜姓名。
        # “联合”后紧跟的“××科/××中心”是会诊科室（C25“联合胸外科某某副主任医师”），
        # 不在固定名单内也剥离；无“联合”边界时不拆（“王科李明”不能拆出“李明”）。
        identity = re.sub(
            r"^联合[\u4e00-\u9fff]{1,8}?(?:科|中心)(?=[\u4e00-\u9fff]{2,4}$)",
            "",
            identity,
        )
        identity = re.sub(r"^联合", "", identity)
        identity = re.sub(
            r"^(?:联合)?(?:神经疾病中心|神经外科|神经内科|心胸外科|"
            r"普通外科|普外科|骨科|眼科|耳鼻喉科|妇产科|儿科|泌尿外科)",
            "",
            identity,
        )
        identities.add(_normalized_physician_token(identity))
    return frozenset(
        identities.intersection(candidate_tokens) | explicit_primary_surgeons
    )


def _actual_surgery_begin_time(
    *, source_key: str, row: Mapping[str, Any]
) -> datetime | None:
    """术前查房时限只读取实际开始字段；不得回退到申请或文书时间。"""

    for field in ("surgery_begin_time", "surgery_begin_datetime"):
        value = row.get(field)
        if source_key == "surgery_record":
            if (parsed := parse_strict_performed_time(value)) is not None:
                return parsed
    return None


def _actual_surgery_end_time(
    *, source_key: str, row: Mapping[str, Any]
) -> datetime | None:
    """术后规则只能读取实际结束字段；不得回退到申请或文书时间。"""

    for field in ("surgery_end_time", "surgery_end_datetime"):
        value = row.get(field)
        if source_key == "surgery_record":
            if (parsed := parse_strict_performed_time(value)) is not None:
                return parsed
    return None


def _postoperative_surgery_events(
    *,
    surgery_record_rows: Sequence[Mapping[str, Any]],
    running: bool = False,
) -> tuple[_PostoperativeSurgeryEvent, ...]:
    """按原始手术记录逐文书建事件，首页不提供台次、术者或时间回退。"""

    events = []
    for index, row in enumerate(_qualified_surgery_rows(surgery_record_rows), start=1):
        end_time = _actual_surgery_end_time(source_key="surgery_record", row=row)
        begin_time = _actual_surgery_begin_time(source_key="surgery_record", row=row)
        # 运行病历可能仍在手术中，不能凭开始时间推算术后窗口。
        if running and end_time is not None and (begin_time is None or end_time < begin_time):
            end_time = None
        estimated = not running and end_time is None and begin_time is not None
        events.append(
            _PostoperativeSurgeryEvent(
                source_key="surgery_record",
                row=row,
                member_rows=(row,),
                document_id=_clean(row.get("document_id") or row.get("id"))
                or f"surgery_record:{index}",
                surgery_name=_clean(
                    row.get("surgery_name")
                    or row.get("operation_name")
                    or row.get("procedure_name")
                ),
                surgery_end_time=begin_time if estimated else end_time,
                surgeon_names=_surgery_event_surgeon_names(row),
                surgeon_tokens=_surgery_event_surgeon_tokens(row),
                surgery_begin_time=begin_time,
                surgery_time_estimated=estimated,
                surgery_time_date_only=False,
            )
        )
    return tuple(events)


def _postoperative_document_refs(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    selected_rows: Sequence[Mapping[str, Any]],
) -> tuple[str, ...]:
    """把064/065/066实际消费的事件或病程唯一绑定为逐文书证据。"""

    allowed_sources = (
        "surgery_record",
        "anesthesia_record",
        "surgery_safecheck_record",
        "daily_course_record",
        "senior_course_record",
        "postsurg_firstcourse_record",
    )
    refs: list[str] = []
    for selected_row in selected_rows:
        matches: list[str] = []
        for source_key in allowed_sources:
            try:
                document_rows = materials.document_rows(source_key, snapshot=snapshot)
            except (
                EvidenceMaterialUnavailable,
                EvidenceMaterialTruncated,
                TypeError,
                ValueError,
            ):
                continue
            matches.extend(
                reference
                for reference, material_row in document_rows
                if material_row == selected_row
            )
        if len(matches) != 1:
            return ()
        refs.append(matches[0])
    return tuple(dict.fromkeys(refs))


def _link_postoperative_first_course_records(
    *,
    surgery_events: Sequence[_PostoperativeSurgeryEvent],
    postoperative_rows: Sequence[Mapping[str, Any]],
) -> tuple[
    tuple[tuple[_PostoperativeSurgeryEvent, tuple[Mapping[str, Any], ...]], ...], str
]:
    """按最近一台已结束的正式手术，将术后首次病程唯一归属到单个事件。

    仅使用实际手术结束时间和文书权威记录时间；结束时间相同或任一待核对文书
    缺时间时无法做安全归属，保持数据不足而不猜测。
    """

    if any(event.surgery_end_time is None for event in surgery_events):
        return (), "authoritative_time_missing"
    ordered_events = tuple(sorted(surgery_events, key=lambda item: item.surgery_end_time))
    if len({item.surgery_end_time for item in ordered_events}) != len(ordered_events):
        return (), "association_failed"

    # 事件身份按本次有序事件序号保存，不能用展示用 document_id 作字典键：
    # 上游允许不同正式记录行复用同一个 document_id。
    linked_rows: list[list[Mapping[str, Any]]] = [[] for _event in ordered_events]
    for row in postoperative_rows:
        record_time = _row_time(row)
        if record_time is None:
            return (), "authoritative_time_missing"
        eligible_event_indexes = tuple(
            index
            for index, event in enumerate(ordered_events)
            if event.surgery_end_time is not None and event.surgery_end_time <= record_time
        )
        if not eligible_event_indexes:
            continue
        # 归属最近一台已经结束的手术，一份术后首次病程不会复用到更早手术。
        linked_index = eligible_event_indexes[-1]
        if material_review_active():
            event = ordered_events[linked_index]
            if conflicting_surgery_keys(event.row, row):
                return (), "association_failed"
            # 补交时间可能跨台，不能把早于本台结束签署的文书归给本台。
            if _clean(signature := row.get("physician_sign_datetime")):
                signed_at = _parse_datetime(signature)
                if signed_at is None:
                    return (), "authoritative_time_missing"
                if event.surgery_end_time is not None and signed_at < event.surgery_end_time:
                    return (), "association_failed"
        linked_rows[linked_index].append(row)

    return (
        tuple(
            (event, tuple(rows))
            for event, rows in zip(ordered_events, linked_rows)
        ),
        "",
    )


def _event_display_base(event: _PostoperativeSurgeryEvent) -> dict[str, Any]:
    return {
        "document_id": event.document_id,
        "surgery_name": event.surgery_name,
        "surgeon_names": list(event.surgeon_names),
        "surgery_end_time": (
            event.surgery_end_time.isoformat(sep=" ")
            if event.surgery_end_time is not None
            else None
        ),
    }


_RUNNING_POSTOP_FIRSTCOURSE_ARCHIVE_GRACE = timedelta(hours=6)


def _running_precise_horizon_datetime(
    horizon_rows: Sequence[Mapping[str, Any]],
    horizon_error: str,
) -> datetime | None:
    """仅在 running 场景且存在精确 horizon_datetime 时返回截断时刻，不影响 final 行为。"""

    if horizon_error or len(horizon_rows) != 1:
        return None
    row = horizon_rows[0]
    if _clean(row.get("record_scene")).lower() != "running":
        return None
    horizon_time = _parse_datetime(row.get("horizon_datetime"))
    if horizon_time is None:
        return None
    raw_date = _clean(row.get("horizon_date"))
    if raw_date:
        try:
            if date.fromisoformat(raw_date) != horizon_time.date():
                return None
        except ValueError:
            return None
    return horizon_time


def _running_matured_postop_dates(
    surgery_end_time: datetime,
    horizon_time: datetime,
) -> tuple[set[date], bool]:
    """按精确 horizon_datetime 分段判定第 1/2/3 天已届满术后自然日（不退化为当日 23:59）。

    返回 ``(matured_dates, all_three_days_matured)``：
    某术后自然日 ``Dk`` 仅在 ``horizon_time >= datetime(Dk + 1日 00:00:00)`` 时才算届满；
    ``horizon_time`` 落在 ``Dk`` 当天任意时刻（如 16:00）均不得把 ``Dk`` 提前判为缺失。
    """

    required_dates = tuple(
        (surgery_end_time + timedelta(days=offset)).date() for offset in (1, 2, 3)
    )
    matured = {
        day
        for day in required_dates
        if horizon_time >= datetime.combine(day + timedelta(days=1), datetime.min.time())
    }
    return matured, len(matured) == 3


def _postoperative_window_gate(
    *,
    surgery_events: Sequence[_PostoperativeSurgeryEvent],
    horizon_rows: Sequence[Mapping[str, Any]],
    horizon_error: str,
) -> tuple[str, str, Mapping[str, Any]] | None:
    """在逐台核对前确认至少有一台术后三日观察窗口已经成熟。

    评价终点必须来自同一冻结 Evidence Session。只有日期时按保守口径，
    评价日期严格晚于对应手术结束日后的第三个自然日，避免在窗口当天提前
    把尚未发生的病程判为缺失。
    """

    def unavailable(issue: str) -> tuple[str, str, Mapping[str, Any]]:
        return (
            "data_gap",
            issue,
            {
                "verification_kind": "postoperative_three_day_window_unavailable",
                "issue": issue,
            },
        )

    if horizon_error:
        return unavailable(horizon_error)
    if len(horizon_rows) != 1:
        return unavailable("authoritative_time_missing")

    row = horizon_rows[0]
    horizon_time = _parse_datetime(row.get("horizon_datetime"))
    raw_date = _clean(row.get("horizon_date"))
    horizon_date: date | None = None
    if raw_date:
        try:
            horizon_date = date.fromisoformat(raw_date)
        except ValueError:
            return unavailable("authoritative_time_missing")
    if horizon_time is None and horizon_date is None:
        return unavailable("authoritative_time_missing")
    if (
        horizon_time is not None
        and horizon_date is not None
        and horizon_time.date() != horizon_date
    ):
        return unavailable("authoritative_time_conflict")

    deadlines = tuple(
        event.surgery_end_time.date() + timedelta(days=3)
        for event in surgery_events
        if event.surgery_end_time is not None
    )
    if len(deadlines) != len(surgery_events):
        return unavailable("authoritative_time_missing")
    if any(
        (horizon_time is not None and horizon_time < event.surgery_end_time)
        or (horizon_time is None and horizon_date < event.surgery_end_time.date())
        for event in surgery_events
        if event.surgery_end_time is not None
    ):
        return unavailable("authoritative_time_conflict")

    running_horizon_time = _running_precise_horizon_datetime(horizon_rows, horizon_error)
    if running_horizon_time is not None:
        # running 场景支持按第 1/2/3 天分段判定：只要任一台手术已届满术后第 1 天或术后 24h 术者查房窗，
        # 即可进入分段核查；完全未届满时返回 S06（evaluation_window_not_mature），绝不退化为 23:59。
        mature = any(
            bool(_running_matured_postop_dates(event.surgery_end_time, running_horizon_time)[0])
            or running_horizon_time >= event.surgery_end_time + timedelta(hours=_SURGEON_ROUND_WINDOW_HOURS)
            for event in surgery_events
            if event.surgery_end_time is not None
        )
    else:
        mature = (
            any(horizon_time.date() > deadline for deadline in deadlines)
            if horizon_time is not None
            else any(horizon_date > deadline for deadline in deadlines)
        )
    if mature:
        return None

    facts: dict[str, Any] = {
        "verification_kind": "postoperative_three_day_window_not_mature",
        "surgery_times": [
            event.surgery_end_time.isoformat(sep=" ")
            for event in surgery_events
            if event.surgery_end_time is not None
        ],
        "deadline_dates": [deadline.isoformat() for deadline in deadlines],
    }
    if running_horizon_time is not None:
        facts["record_scene"] = "running"
    if horizon_time is not None:
        facts["evaluation_time"] = horizon_time.isoformat(sep=" ")
    else:
        facts["evaluation_date"] = horizon_date.isoformat()
    return "not_applicable", "evaluation_window_not_mature", facts


def _postoperative_senior_round_evaluation_horizon(
    *,
    surgery_events: Sequence[_PostoperativeSurgeryEvent],
    horizon_rows: Sequence[Mapping[str, Any]],
    horizon_error: str,
) -> tuple[datetime | None, date | None, str]:
    """返回065逐台72小时核对可用的冻结评价终点。"""

    if horizon_error:
        return None, None, horizon_error
    if len(horizon_rows) != 1:
        return None, None, "authoritative_time_missing"

    row = horizon_rows[0]
    horizon_time = _parse_datetime(row.get("horizon_datetime"))
    raw_date = _clean(row.get("horizon_date"))
    horizon_date: date | None = None
    if raw_date:
        try:
            horizon_date = date.fromisoformat(raw_date)
        except ValueError:
            return None, None, "authoritative_time_missing"
    if horizon_time is None and horizon_date is None:
        return None, None, "authoritative_time_missing"
    if (
        horizon_time is not None
        and horizon_date is not None
        and horizon_time.date() != horizon_date
    ):
        return None, None, "authoritative_time_conflict"

    for event in surgery_events:
        assert event.surgery_end_time is not None
        try:
            before_surgery = (
                horizon_time < event.surgery_end_time
                if horizon_time is not None
                else horizon_date < event.surgery_end_time.date()
            )
        except TypeError:
            return None, None, "authoritative_time_conflict"
        if before_surgery:
            return None, None, "authoritative_time_conflict"
    return horizon_time, horizon_date, ""


async def execute_postoperative_family(
    *,
    rule_ids: Sequence[str],
    evidence_snapshot: Luxian0609EvidenceSnapshot,
    evidence_materials: Luxian0609EvidenceMaterialStore,
    llm_client: Any = None,
    source_cache: EvidenceMaterialReadCache | None = None,
) -> ExtendedDocumentFamilyOutcome:
    """执行已选中的术后规则（04-05-01 / 04-05-02 / 04-05-03）。"""

    selected = tuple(
        dict.fromkeys(
            rule_id for rule_id in rule_ids if rule_id in POSTOPERATIVE_RULE_IDS
        )
    )
    if not selected:
        return ExtendedDocumentFamilyOutcome(decisions=())

    if source_cache is None:
        cache = EvidenceMaterialReadCache(evidence_materials)
    elif not isinstance(source_cache, EvidenceMaterialReadCache):
        raise TypeError("source_cache must be EvidenceMaterialReadCache")
    elif (
        source_cache.materials is not evidence_materials
        or source_cache.snapshot_hash != evidence_snapshot.snapshot_hash
    ):
        raise ValueError("postoperative family requires one evidence session")
    else:
        cache = source_cache
    selected_set = set(selected)

    surgery_record_rows, surgery_record_error = source_rows(
        evidence_materials, "surgery_record", cache=cache
    )
    absence_calls = absence_prompt = absence_completion = absence_total = 0
    absence_api_time = 0.0
    absence_privacy_blocked = False
    if (
        material_review_active()
        and "LX0609-04-05-03" in selected_set
        and not surgery_record_rows
        and not surgery_record_error
    ):
        from ..perioperative_trigger_absence import resolve_perioperative_trigger_absence
        absence = await resolve_perioperative_trigger_absence(
            snapshot=evidence_snapshot,
            materials=evidence_materials,
            llm_client=llm_client,
        )
        absence_privacy_blocked = absence.privacy_blocked
        absence_calls = absence.llm_call_count
        absence_prompt = absence.prompt_tokens
        absence_completion = absence.completion_tokens
        absence_total = absence.total_tokens
        absence_api_time = absence.api_time
    surgery_applicability = resolve_surgery_applicability(
        snapshot=evidence_snapshot,
        materials=evidence_materials,
        material_cache=cache,
        observed_material=material_review_active(),
    )

    postop_first_rows, postop_first_error = (
        source_rows(evidence_materials, "postsurg_firstcourse_record", cache=cache)
        if {"LX0609-04-05-01", "LX0609-04-05-03"}.intersection(selected_set)
        else ((), "")
    )
    daily_rows, daily_error = (
        source_rows(evidence_materials, "daily_course_record", cache=cache)
        if {"LX0609-04-05-01", "LX0609-04-05-02"}.intersection(selected_set)
        else ((), "")
    )
    postop_01_scope_complete = (
        evidence_materials.permits_absence("daily_course_record")
        and evidence_materials.permits_absence("senior_course_record")
        and evidence_materials.permits_absence("postsurg_firstcourse_record")
        if "LX0609-04-05-01" in selected_set
        else True
    )
    postop_02_scope_complete = (
        evidence_materials.permits_absence("senior_course_record")
        and evidence_materials.permits_absence("daily_course_record")
        if "LX0609-04-05-02" in selected_set
        else True
    )
    senior_rows, senior_error = (
        source_rows(evidence_materials, "senior_course_record", cache=cache)
        if {"LX0609-04-05-01", "LX0609-04-05-02"}.intersection(selected_set)
        else ((), "")
    )
    horizon_rows, horizon_error = (
        resolve_horizon_rows(evidence_snapshot, evidence_materials, cache=cache)
        if {"LX0609-04-05-01", "LX0609-04-05-02"}.intersection(selected_set)
        else ((), "")
    )
    running_horizon_time = _running_precise_horizon_datetime(horizon_rows, horizon_error)

    # 单跑术后首程时可能无需读取评价终点。使用运行读取器绑定的来源范围，
    # 不能为了辨别场景额外拉取时间表，也不能在无结束时间时改用开始时间。
    surgery_scope = evidence_materials.scope("surgery_record") or {}
    running = surgery_scope.get("record_scene") == "running" or any(
        _clean(row.get("record_scene")).lower() == "running" for row in horizon_rows
    )
    decisions: list[RuleDecision] = []
    display: list[tuple[str, Mapping[str, Any]]] = []
    course_body_extractions: list[CourseBodyExtraction] = []
    postoperative_time_estimated_rules: set[str] = set()

    for rule_id in selected:
        if rule_id == "LX0609-04-05-03":
            gate_outcome = _surgery_applicability_outcome(surgery_applicability)
            surgery_events: tuple[_PostoperativeSurgeryEvent, ...] = ()
            linked_events: tuple[
                tuple[_PostoperativeSurgeryEvent, tuple[Mapping[str, Any], ...]], ...
            ] = ()
            linkage_error = ""
            if material_review_active() and postop_first_error and any(
                item.source_key == "postsurg_firstcourse_record" and item.query_state is QueryStatus.ERROR
                for item in evidence_snapshot.observations
            ):
                gate_outcome = ("technical_error", "source_query_error")
            if (
                gate_outcome == ("data_gap", "source_empty")
                and not surgery_record_rows
                and not surgery_record_error
                and not postop_first_error
                and postop_first_rows
            ):
                fallback_event = _deterministic_single_surgery_without_record(
                    evidence_materials=evidence_materials,
                    cache=cache,
                    postop_first_rows=postop_first_rows,
                )
                if fallback_event is not None:
                    gate_outcome = None
                    surgery_events = (fallback_event,)
            if absence_privacy_blocked and gate_outcome == ("data_gap", "source_empty"):
                gate_outcome = ("technical_error", "privacy_guard_blocked")
            if gate_outcome is not None:
                final_state, reason_code = gate_outcome
            else:
                if not surgery_events:
                    surgery_events = _postoperative_surgery_events(
                        surgery_record_rows=surgery_record_rows, running=running,
                    )
                if any(event.surgery_time_estimated for event in surgery_events):
                    postoperative_time_estimated_rules.add(rule_id)
                linkage_error = postop_first_error or (
                    "authoritative_time_missing" if not surgery_events else ""
                )
                if not linkage_error and material_review_active():
                    if any(event.surgery_time_estimated for event in surgery_events):
                        linkage_error = "authoritative_time_missing"
                    else:
                        doc_issue = surgery_document_issue(postop_first_rows, require_body=True)
                        if doc_issue and not (
                            doc_issue == "source_empty"
                            and not postop_first_rows
                            and source_coverage_proven(evidence_materials, "postsurg_firstcourse_record")
                        ):
                            linkage_error = doc_issue
                if not linkage_error:
                    linked_events, linkage_error = _link_postoperative_first_course_records(
                        surgery_events=surgery_events,
                        postoperative_rows=postop_first_rows,
                    )
                if linkage_error:
                    final_state, reason_code = "data_gap", linkage_error
                else:
                    unmet_events = [
                        event.document_id
                        for event, linked_rows in linked_events
                        if not linked_rows
                    ]
                    running_040503_horizon: datetime | None = None
                    if unmet_events:
                        if running_horizon_time is not None:
                            running_040503_horizon = running_horizon_time
                        elif any(
                            item.source_key == "evaluation_context.horizon"
                            for item in evidence_snapshot.observations
                        ):
                            hz_rows, hz_err = resolve_horizon_rows(
                                evidence_snapshot, evidence_materials, cache=cache
                            )
                            running_040503_horizon = _running_precise_horizon_datetime(
                                hz_rows, hz_err
                            )
                    if not unmet_events:
                        final_state, reason_code = "compliant", "requirement_satisfied"
                    elif running_040503_horizon is not None and all(
                        event.surgery_end_time is not None
                        and running_040503_horizon
                        < event.surgery_end_time + _RUNNING_POSTOP_FIRSTCOURSE_ARCHIVE_GRACE
                        for event, linked_rows in linked_events
                        if not linked_rows
                    ):
                        # running 场景刚结束手术仍在归档缓冲窗内，归为 S06 暂未到评价时点，避免误报。
                        final_state, reason_code = (
                            "not_applicable",
                            "evaluation_window_not_mature",
                        )
                    elif material_review_active() and not source_coverage_proven(
                        evidence_materials, "postsurg_firstcourse_record"
                    ):
                        final_state, reason_code = "data_gap", "association_failed"
                    elif evidence_materials.permits_absence("postsurg_firstcourse_record"):
                        final_state, reason_code = "non_compliant", "required_document_missing"
                    else:
                        final_state, reason_code = "data_gap", "source_readiness_unproven"
            if gate_outcome is None:
                display.append(
                    (
                        rule_id,
                        {
                            "verification_kind": "postoperative_first_course_presence_check",
                            "performed_surgery_count": len(surgery_events),
                            "postoperative_first_course_count": len(postop_first_rows),
                            "surgery_events": [
                                {
                                    **_event_display_base(event),
                                    "postoperative_first_course_document_ids": [
                                        _clean(row.get("document_id") or row.get("id"))
                                        for row in linked_rows
                                    ],
                                }
                                for event, linked_rows in linked_events
                            ],
                            "unmet_surgery_events": (
                                [
                                    event.document_id
                                    for event, linked_rows in linked_events
                                    if not linked_rows
                                ]
                                if not linkage_error
                                else []
                            ),
                        },
                    )
                )
            selected_postoperative_rows: list[Mapping[str, Any]] = []
            affirmative_non_surgical_operation = False
            if (
                gate_outcome == ("not_applicable", "performed_event_absent")
                and surgery_applicability.procedure_kind == "non_surgical_operation"
            ):
                selected_postoperative_rows.extend(
                    row
                    for row in surgery_record_rows
                    if catalog_surgery_state(row) is False
                )
                affirmative_non_surgical_operation = (
                    bool(selected_postoperative_rows)
                    and len(selected_postoperative_rows) == len(surgery_record_rows)
                    and evidence_materials.permits_absence("surgery_record")
                )
                if not affirmative_non_surgical_operation:
                    final_state, reason_code = "data_gap", "source_readiness_unproven"
            if surgery_events:
                if linkage_error:
                    selected_postoperative_rows.extend(
                        row for event in surgery_events for row in event.member_rows
                    )
                elif final_state == "non_compliant":
                    # 缺失首次病程时，客户证据只指向缺失的手术事件；已满足
                    # 事件的病程不应被这条缺陷结论顺带投影。
                    selected_postoperative_rows.extend(
                        row
                        for event, linked_rows in linked_events
                        if not linked_rows
                        for row in event.member_rows
                    )
                else:
                    selected_postoperative_rows.extend(
                        row
                        for event, _linked_rows in linked_events
                        for row in event.member_rows
                    )
                    selected_postoperative_rows.extend(
                        row
                        for _event, linked_rows in linked_events
                        for row in linked_rows
                    )
            postoperative_document_refs = _postoperative_document_refs(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                selected_rows=selected_postoperative_rows,
            )
            decisions.append(
                build_extended_decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        () if selected_postoperative_rows else ("surgery_record",)
                    ),
                    document_refs=postoperative_document_refs,
                    exact_document_refs=bool(selected_postoperative_rows),
                    final_state=final_state,
                    reason_code=reason_code,
                    affirmative_applicability=(
                        affirmative_non_surgical_operation
                        and bool(postoperative_document_refs)
                    ),
                )
            )
            continue

        if rule_id in {"LX0609-04-05-01", "LX0609-04-05-02"}:
            gate_outcome = _surgery_applicability_outcome(surgery_applicability)
            surgery_events = _postoperative_surgery_events(
                surgery_record_rows=surgery_record_rows, running=running,
            )
            if any(event.surgery_time_estimated for event in surgery_events):
                postoperative_time_estimated_rules.add(rule_id)
            selected_postoperative_rows = []
            if (
                gate_outcome == ("not_applicable", "performed_event_absent")
                and surgery_applicability.procedure_kind == "non_surgical_operation"
            ):
                selected_postoperative_rows.extend(
                    row
                    for row in surgery_record_rows
                    if catalog_surgery_state(row) is False
                )
            if gate_outcome is not None:
                final_state, reason_code = gate_outcome
            elif not surgery_events:
                final_state, reason_code = "data_gap", "authoritative_time_missing"
            elif any(event.surgery_end_time is None for event in surgery_events):
                final_state, reason_code = "data_gap", "authoritative_time_missing"
                display.append(
                    (
                        rule_id,
                        {
                            "verification_kind": "postoperative_surgery_event_time_check",
                            "performed_surgery_count": len(surgery_events),
                            "surgery_events": [
                                _event_display_base(event) for event in surgery_events
                            ],
                            "missing_surgery_end_events": [
                                event.document_id
                                for event in surgery_events
                                if event.surgery_end_time is None
                            ],
                        },
                    )
                )
            elif rule_id == "LX0609-04-05-01" and (
                window_gate := _postoperative_window_gate(
                    surgery_events=surgery_events,
                    horizon_rows=horizon_rows,
                    horizon_error=horizon_error,
                )
            ) is not None:
                final_state, reason_code, window_facts = window_gate
                display.append((rule_id, window_facts))
            elif rule_id == "LX0609-04-05-02" and (
                senior_round_horizon := _postoperative_senior_round_evaluation_horizon(
                    surgery_events=surgery_events,
                    horizon_rows=horizon_rows,
                    horizon_error=horizon_error,
                )
            )[2]:
                final_state, reason_code = "data_gap", senior_round_horizon[2]
                display.append(
                    (
                        rule_id,
                        {
                            "verification_kind": "postoperative_senior_round_window_unavailable",
                            "issue": reason_code,
                        },
                    )
                )
            elif (
                (daily_error or senior_error or postop_first_error)
                if rule_id == "LX0609-04-05-01"
                else (senior_error or daily_error)
            ):
                final_state, reason_code = "data_gap", (
                    daily_error or senior_error or postop_first_error
                    if rule_id == "LX0609-04-05-01"
                    else (senior_error or daily_error)
                )
            elif rule_id == "LX0609-04-05-01" and any(
                event.surgeon_names
                and all(
                    _physician_identity_is_masked(name)
                    for name in event.surgeon_names
                )
                and _postoperative_window_gate(
                    surgery_events=(event,),
                    horizon_rows=horizon_rows,
                    horizon_error=horizon_error,
                )
                is None
                for event in surgery_events
            ):
                final_state, reason_code = "data_gap", "association_failed"
            else:
                if rule_id == "LX0609-04-05-02":
                    evaluation_time, evaluation_date, _ = (
                        _postoperative_senior_round_evaluation_horizon(
                            surgery_events=surgery_events,
                            horizon_rows=horizon_rows,
                            horizon_error=horizon_error,
                        )
                    )
                    event_facts: list[dict[str, Any]] = []
                    unmet_events: list[dict[str, Any]] = []
                    not_mature_events: list[dict[str, Any]] = []
                    mature_events = tuple(
                        event
                        for event in surgery_events
                        if event.surgery_end_time is not None
                        and (
                            evaluation_time >= event.surgery_end_time + timedelta(hours=72)
                            if evaluation_time is not None
                            else evaluation_date
                            > (event.surgery_end_time + timedelta(hours=72)).date()
                        )
                    )
                    dated_senior_candidates = tuple(
                        ("senior_course_record", ordinal, row)
                        for ordinal, row in enumerate(senior_rows)
                        if (value := _row_time(row)) is not None
                        and any(
                            event.surgery_end_time
                            <= value
                            <= event.surgery_end_time + timedelta(hours=72)
                            for event in mature_events
                        )
                    )
                    dated_daily_candidates = tuple(
                        ("daily_course_record", ordinal, row)
                        for ordinal, row in enumerate(daily_rows)
                        if (value := _row_time(row)) is not None
                        and _daily_row_has_senior_round_clue(row)
                        and any(
                            event.surgery_end_time
                            <= value
                            <= event.surgery_end_time + timedelta(hours=72)
                            for event in mature_events
                        )
                    )
                    dated_candidates = (*dated_senior_candidates, *dated_daily_candidates)
                    undated_senior_rows = tuple(
                        row
                        for row in senior_rows
                        if _row_time(row) is None
                        and isinstance(row.get("record_content"), str)
                        and row["record_content"].strip()
                    ) + tuple(
                        row
                        for row in daily_rows
                        if _row_time(row) is None
                        and _daily_row_has_senior_round_clue(row)
                    )
                    body_states: dict[tuple[str, int], str] = {}
                    body_issue = ""
                    extraction: CourseBodyExtraction | None = None
                    if dated_candidates:
                        candidates = (
                            *dated_candidates,
                            *(
                                ("senior_course_record", ordinal, row)
                                for ordinal, row in enumerate(senior_rows)
                                if _row_time(row) is None
                            ),
                        )
                        try:
                            body_documents, body_refs = course_body_candidate_inputs(
                                snapshot=evidence_snapshot,
                                materials=evidence_materials,
                                candidates=candidates,
                            )
                        except (ValueError, EvidenceMaterialUnavailable):
                            extraction = CourseBodyExtraction(
                                "data_gap", "source_readiness_unproven"
                            )
                        else:
                            enriched_docs = _enrich_course_body_documents(
                                body_documents, body_refs, candidates
                            )
                            extraction = await extract_senior_round_facts(
                                enriched_docs, llm_client
                            )
                            body_states = {
                                key: extraction.states.get(ref, "unknown")
                                for key, ref in body_refs.items()
                            }
                        course_body_extractions.append(extraction)
                        body_issue = (
                            extraction.reason_code if extraction.state != "ready" else ""
                        )
                    unresolved_senior_semantics = False
                    unresolved_senior_time = False
                    unresolved_senior_body = False
                    for event in surgery_events:
                        assert event.surgery_end_time is not None
                        selected_postoperative_rows.extend(event.member_rows)
                        deadline = event.surgery_end_time + timedelta(hours=72)
                        window_mature = (
                            evaluation_time >= deadline
                            if evaluation_time is not None
                            else evaluation_date > deadline.date()
                        )
                        dated_senior_rows = tuple(
                            row
                            for row in senior_rows
                            if (value := _row_time(row)) is not None
                            and event.surgery_end_time <= value <= deadline
                        )
                        dated_daily_senior_rows = tuple(
                            row
                            for row in daily_rows
                            if (value := _row_time(row)) is not None
                            and event.surgery_end_time <= value <= deadline
                            and _daily_row_has_senior_round_clue(row)
                        )
                        matched_senior_rows = tuple(
                            row
                            for ordinal, row in enumerate(senior_rows)
                            if any(row is candidate for candidate in dated_senior_rows)
                            and body_states.get(("senior_course_record", ordinal))
                            == "present"
                        ) + tuple(
                            row
                            for ordinal, row in enumerate(daily_rows)
                            if any(
                                row is candidate
                                for candidate in dated_daily_senior_rows
                            )
                            and body_states.get(("daily_course_record", ordinal))
                            == "present"
                        )
                        selected_postoperative_rows.extend(
                            matched_senior_rows or dated_senior_rows
                        )
                        senior_round_times = sorted(
                            value.isoformat(sep=" ")
                            for row in matched_senior_rows
                            if (value := _row_time(row)) is not None
                        )
                        event_fact = {
                            **_event_display_base(event),
                            "deadline": deadline.isoformat(sep=" "),
                            "senior_round_times": senior_round_times,
                            "window_state": (
                                "mature"
                                if window_mature
                                else "evaluation_window_not_mature"
                            ),
                        }
                        event_facts.append(event_fact)
                        if not window_mature:
                            not_mature_events.append(
                                {
                                    "document_id": event.document_id,
                                    "deadline": deadline.isoformat(sep=" "),
                                }
                            )
                        elif not senior_round_times and undated_senior_rows:
                            # 已有查房但无法定位日期，不能据此宣称72小时内缺少查房。
                            unresolved_senior_time = True
                            selected_postoperative_rows.extend(undated_senior_rows)
                        elif not senior_round_times and (
                            any(
                                body_states.get(("senior_course_record", ordinal))
                                == "unknown"
                                for ordinal, row in enumerate(senior_rows)
                                if any(
                                    row is candidate for candidate in dated_senior_rows
                                )
                            )
                            or any(
                                body_states.get(("daily_course_record", ordinal))
                                == "unknown"
                                for ordinal, row in enumerate(daily_rows)
                                if any(
                                    row is candidate
                                    for candidate in dated_daily_senior_rows
                                )
                            )
                        ):
                            unresolved_senior_semantics = True
                        elif not senior_round_times and body_issue and (
                            dated_senior_rows or dated_daily_senior_rows
                        ):
                            # 窗口内存在待核验候选（上级查房或含上级称谓的日常病程），但抽取阶段因
                            # 资料缺口或模型异常未完成核验，不得落入 unmet_events 误判不合规。
                            pass
                        elif not senior_round_times and dated_senior_rows and any(
                            body_states.get(("senior_course_record", ordinal)) != "absent"
                            or not _senior_row_has_substantive_narrative(row)
                            or (
                                not material_review_active()
                                and not _body_has_negated_or_planned_round_cue(row)
                            )
                            for ordinal, row in enumerate(senior_rows)
                            if any(row is candidate for candidate in dated_senior_rows)
                        ):
                            unresolved_senior_body = True
                        elif not senior_round_times:
                            unmet_events.append(
                                {
                                    "document_id": event.document_id,
                                    "senior_round_times": [],
                                }
                            )
                    if unmet_events:
                        # 缺失判定前须确认上级查房和日常病程来源均允许缺项判定，
                        # 避免同步未证明完整时误报临床缺陷。
                        if not postop_02_scope_complete:
                            final_state, reason_code = (
                                "data_gap",
                                "source_readiness_unproven",
                            )
                        else:
                            final_state, reason_code = (
                                "non_compliant",
                                "required_document_missing",
                            )
                    elif body_issue:
                        assert extraction is not None
                        final_state, reason_code = (
                            (
                                "technical_error"
                                if extraction.state == "technical_error"
                                else "data_gap"
                            ),
                            body_issue,
                        )
                    elif unresolved_senior_semantics:
                        final_state, reason_code = (
                            "data_gap",
                            "semantic_extraction_unresolved",
                        )
                    elif unresolved_senior_time:
                        final_state, reason_code = (
                            "data_gap",
                            "authoritative_time_missing",
                        )
                    elif unresolved_senior_body:
                        final_state, reason_code = (
                            "data_gap",
                            "required_field_missing",
                        )
                    elif not_mature_events:
                        final_state, reason_code = (
                            "not_applicable",
                            "evaluation_window_not_mature",
                        )
                    else:
                        final_state, reason_code = "compliant", "requirement_satisfied"
                    senior_round_delivery_values = sorted(
                        {
                            value
                            for item in event_facts
                            for value in item["senior_round_times"]
                        }
                    )
                    if unmet_events:
                        senior_round_delivery_values = [
                            f"共{len(event_facts)}台手术中，{len(unmet_events)}台手术结束后72小时内"
                            "未查到上级医师查房",
                            *senior_round_delivery_values,
                        ]
                    legacy_summary_facts = {
                        "surgery_time": "；".join(
                            str(item["surgery_end_time"])
                            for item in event_facts
                            if item.get("surgery_end_time")
                        ),
                        "senior_round_times": senior_round_delivery_values,
                    }
                    if unmet_events or (
                        not body_issue
                        and not unresolved_senior_semantics
                        and (not unresolved_senior_body or unresolved_senior_time)
                    ):
                        display.append(
                            (
                                rule_id,
                                {
                                    "verification_kind": "postoperative_senior_round_window_unavailable",
                                    "issue": "authoritative_time_missing",
                                }
                                if unresolved_senior_time
                                else {
                                    "verification_kind": "postoperative_senior_round_check",
                                    "threshold_hours": 72,
                                    "performed_surgery_count": len(surgery_events),
                                    "surgery_events": event_facts,
                                    "unmet_surgery_events": unmet_events,
                                    "not_mature_surgery_events": not_mature_events,
                                    **(
                                        {
                                            "evaluation_time": evaluation_time.isoformat(
                                                sep=" "
                                            )
                                        }
                                        if evaluation_time is not None
                                        else {
                                            "evaluation_date": evaluation_date.isoformat()
                                        }
                                    ),
                                    **legacy_summary_facts,
                                },
                            )
                        )
                else:
                    event_facts = []
                    unmet_events = []
                    pending_window_events = []
                    missing_surgeon_events = []
                    definite_missing_events: list[str] = []
                    empty_body_events = []
                    unresolved_time_events = []
                    unresolved_surgeon_semantics = False
                    surgeon_llm_failure: tuple[str, str] | None = None
                    # 术后首次病程记录（如深夜手术次日零点后书写）一并纳入 D+1..D+3 病程覆盖。
                    all_postop_course_rows = (*daily_rows, *senior_rows, *postop_first_rows)
                    undated_course_rows = tuple(
                        row
                        for row in all_postop_course_rows
                        if _row_time(row) is None and _course_row_has_body(row)
                    )
                    source_labeled_postop_rows = (
                        *(("daily_course_record", idx, row) for idx, row in enumerate(daily_rows)),
                        *(("senior_course_record", idx, row) for idx, row in enumerate(senior_rows)),
                        *(
                            ("postsurg_firstcourse_record", idx, row)
                            for idx, row in enumerate(postop_first_rows)
                        ),
                    )
                    source_labeled_preop_rows = (
                        *(("daily_course_record", idx, row) for idx, row in enumerate(daily_rows)),
                        *(("senior_course_record", idx, row) for idx, row in enumerate(senior_rows)),
                    )
                    # 预扫全部已成熟台次的术者查房确定性结果（仅结构化作者/签名或明确查房标题，
                    # 且正文不含否定/计划/拟邀请表述；正文中的术者查房表述一律不凭姓名+关键词跳过 LLM，
                    # 统一合批为至多 1 次受控模型语义核验，严格遵守 max_llm_calls_per_rule=1）。
                    def _det_surgeon_round_in(
                        target_event: _PostoperativeSurgeryEvent,
                        window_start: datetime,
                        window_end: datetime,
                        candidate_rows: Sequence[Mapping[str, Any]],
                    ) -> Mapping[str, Any] | None:
                        return next(
                            (
                                row
                                for row in sorted(
                                    candidate_rows,
                                    key=lambda item: _row_time(item)
                                    or datetime.max,
                                )
                                if (record_time := _row_time(row)) is not None
                                and window_start <= record_time <= window_end
                                and _course_row_has_body(row)
                                and not _body_has_negated_or_planned_round_cue(row)
                                and target_event.surgeon_tokens
                                and target_event.surgeon_tokens.intersection(
                                    _course_record_physician_tokens(row)
                                    | _title_round_physician_tokens(
                                        row,
                                        candidate_tokens=target_event.surgeon_tokens,
                                    )
                                )
                            ),
                            None,
                        )

                    event_round_plan: list[dict[str, Any]] = []
                    batched_unique_rows: list[tuple[str, int, Mapping[str, Any]]] = []
                    batched_unique_keys: set[tuple[str, int]] = set()
                    batched_event_doc_specs: list[
                        tuple[int, str, int, Mapping[str, Any], tuple[str, ...]]
                    ] = []
                    batched_seen_event_doc_keys: set[tuple[int, str, int]] = set()

                    for event_idx, event in enumerate(surgery_events):
                        assert event.surgery_end_time is not None
                        event_window = _postoperative_window_gate(
                            surgery_events=(event,),
                            horizon_rows=horizon_rows,
                            horizon_error=horizon_error,
                        )
                        if event_window is not None:
                            event_round_plan.append(
                                {
                                    "mature": False,
                                    "surgeon_round_row": None,
                                    "preop_round_row": None,
                                    "postop_llm_candidates": (),
                                    "preop_llm_candidates": (),
                                }
                            )
                            continue
                        date_only = event.surgery_time_date_only
                        postop_win_start = event.surgery_end_time
                        postop_win_end = event.surgery_end_time + (
                            timedelta(days=2) - timedelta(microseconds=1)
                            if date_only
                            else timedelta(hours=_SURGEON_ROUND_WINDOW_HOURS)
                        )
                        surgeon_round_row = _det_surgeon_round_in(
                            event,
                            postop_win_start,
                            postop_win_end,
                            all_postop_course_rows,
                        )
                        preop_win_start = (
                            event.surgery_begin_time
                            - timedelta(hours=_SURGEON_ROUND_WINDOW_HOURS)
                            if event.surgery_begin_time is not None
                            else None
                        )
                        preop_win_end = (
                            event.surgery_begin_time
                            + (
                                timedelta(days=1) - timedelta(microseconds=1)
                                if date_only
                                else timedelta()
                            )
                            if event.surgery_begin_time is not None
                            else None
                        )
                        preop_round_row = (
                            _det_surgeon_round_in(
                                event,
                                preop_win_start,
                                preop_win_end,
                                (*daily_rows, *senior_rows),
                            )
                            if preop_win_start is not None and preop_win_end is not None
                            else None
                        )
                        other_event_surgeons = frozenset().union(
                            *(
                                other.surgeon_tokens
                                for other_idx, other in enumerate(surgery_events)
                                if other_idx != event_idx
                            )
                        ) - event.surgeon_tokens
                        postop_llm_candidates = (
                            tuple(
                                (src, idx, row)
                                for src, idx, row in source_labeled_postop_rows
                                if (rt := _row_time(row)) is not None
                                and postop_win_start <= rt <= postop_win_end
                                and _row_has_surgeon_round_clue(
                                    row,
                                    surgeon_tokens=event.surgeon_tokens,
                                    other_surgeon_tokens=other_event_surgeons,
                                    window_kind="postop",
                                )
                            )
                            if event.surgeon_names and surgeon_round_row is None
                            else ()
                        )
                        preop_llm_candidates = (
                            tuple(
                                (src, idx, row)
                                for src, idx, row in source_labeled_preop_rows
                                if (rt := _row_time(row)) is not None
                                and preop_win_start is not None
                                and preop_win_end is not None
                                and preop_win_start <= rt <= preop_win_end
                                and _row_has_surgeon_round_clue(
                                    row,
                                    surgeon_tokens=event.surgeon_tokens,
                                    other_surgeon_tokens=other_event_surgeons,
                                    window_kind="preop",
                                )
                            )
                            if event.surgeon_names
                            and preop_round_row is None
                            and preop_win_start is not None
                            and preop_win_end is not None
                            else ()
                        )
                        for src, idx, row in (*postop_llm_candidates, *preop_llm_candidates):
                            if (src, idx) not in batched_unique_keys:
                                batched_unique_keys.add((src, idx))
                                batched_unique_rows.append((src, idx, row))
                            ev_key = (event_idx, src, idx)
                            if ev_key not in batched_seen_event_doc_keys:
                                batched_seen_event_doc_keys.add(ev_key)
                                batched_event_doc_specs.append(
                                    (event_idx, src, idx, row, event.surgeon_names)
                                )
                        event_round_plan.append(
                            {
                                "mature": True,
                                "surgeon_round_row": surgeon_round_row,
                                "preop_round_row": preop_round_row,
                                "postop_llm_candidates": postop_llm_candidates,
                                "preop_llm_candidates": preop_llm_candidates,
                            }
                        )

                    batched_sr_states: dict[tuple[int, str, int], str] = {}
                    if batched_event_doc_specs:
                        try:
                            base_body_docs, base_body_refs = course_body_candidate_inputs(
                                snapshot=evidence_snapshot,
                                materials=evidence_materials,
                                candidates=batched_unique_rows,
                            )
                        except (ValueError, EvidenceMaterialUnavailable):
                            sr_extraction = CourseBodyExtraction(
                                "data_gap", "source_readiness_unproven"
                            )
                        else:
                            base_doc_by_ref = {
                                doc.document_ref: doc for doc in base_body_docs
                            }
                            batched_docs: list[CourseBodyDocument] = []
                            spec_ref_by_key: dict[tuple[int, str, int], str] = {}
                            for (
                                event_idx,
                                src,
                                idx,
                                row,
                                target_surgeons,
                            ) in batched_event_doc_specs:
                                raw_ref = base_body_refs[(src, idx)]
                                base_doc = base_doc_by_ref[raw_ref]
                                composite_ref = f"e{event_idx}:{raw_ref}"
                                spec_ref_by_key[(event_idx, src, idx)] = composite_ref
                                batched_docs.append(
                                    CourseBodyDocument(
                                        document_ref=composite_ref,
                                        source_type=base_doc.source_type,
                                        body=base_doc.body,
                                        document_title=_clean(
                                            row.get("document_title") or row.get("title")
                                        ),
                                        author_name=_clean(
                                            row.get("author_name")
                                            or row.get("author_signature")
                                            or row.get("doctor_signature")
                                        ),
                                        target_surgeons=target_surgeons,
                                    )
                                )
                            all_target_surgeons = tuple(
                                dict.fromkeys(
                                    name
                                    for _, _, _, _, names in batched_event_doc_specs
                                    for name in names
                                )
                            )
                            sr_extraction = await extract_surgeon_round_facts(
                                batched_docs,
                                surgeon_names=all_target_surgeons,
                                llm_client=llm_client,
                            )
                            if sr_extraction.state == "ready":
                                batched_sr_states = {
                                    key: sr_extraction.states.get(comp_ref, "unknown")
                                    for key, comp_ref in spec_ref_by_key.items()
                                }
                        course_body_extractions.append(sr_extraction)
                        if sr_extraction.state != "ready":
                            surgeon_llm_failure = (
                                (
                                    "technical_error"
                                    if sr_extraction.state == "technical_error"
                                    else "data_gap"
                                ),
                                sr_extraction.reason_code,
                            )

                    for event_idx, event in enumerate(surgery_events):
                        assert event.surgery_end_time is not None
                        selected_postoperative_rows.extend(event.member_rows)
                        required_dates = {
                            (event.surgery_end_time + timedelta(days=offset)).date()
                            for offset in (1, 2, 3)
                        }
                        if running_horizon_time is not None:
                            matured_dates, all_three_matured = _running_matured_postop_dates(
                                event.surgery_end_time, running_horizon_time
                            )
                            postop_surgeon_window_matured = (
                                running_horizon_time
                                >= event.surgery_end_time + timedelta(hours=_SURGEON_ROUND_WINDOW_HOURS)
                            )
                            eval_required_dates = matured_dates
                        else:
                            all_three_matured = True
                            postop_surgeon_window_matured = True
                            eval_required_dates = required_dates
                        plan = event_round_plan[event_idx]
                        if not plan["mature"]:
                            pending_window_events.append(event.document_id)
                            event_facts.append(
                                {
                                    **_event_display_base(event),
                                    "required_postop_dates": sorted(
                                        value.isoformat() for value in required_dates
                                    ),
                                    "covered_postop_dates": [],
                                    "surgeon_round_present": None,
                                    "preop_surgeon_round_present": None,
                                    "window_state": "evaluation_window_not_mature",
                                }
                            )
                            continue
                        dated_postop_rows = tuple(
                            row
                            for row in all_postop_course_rows
                            if (record_time := _row_time(row)) is not None
                            and record_time.date() in eval_required_dates
                        )
                        empty_body_dates = {
                            record_time.date()
                            for row in dated_postop_rows
                            if not _course_row_has_body(row)
                            for record_time in (_row_time(row),)
                            if record_time is not None
                        }
                        postop_rows = tuple(
                            row
                            for row in dated_postop_rows
                            if _course_row_has_body(row)
                        )
                        covered_dates = _course_dates(postop_rows)
                        for required_date in eval_required_dates.intersection(covered_dates):
                            # 每日覆盖只需一份实际有效病程；选择权威时间最早的一份
                            # 作为该日期的客户证据，不投影同日的全部候选病程。
                            selected_postoperative_rows.append(
                                min(
                                    (
                                        row
                                        for row in postop_rows
                                        if _row_time(row) is not None
                                        and _row_time(row).date() == required_date
                                    ),
                                    key=lambda row: _row_time(row) or datetime.max,
                                )
                            )
                        unresolved_empty_body_dates = empty_body_dates.difference(
                            covered_dates
                        )
                        for empty_date in unresolved_empty_body_dates:
                            selected_postoperative_rows.append(
                                min(
                                    (
                                        row
                                        for row in dated_postop_rows
                                        if _row_time(row) is not None
                                        and _row_time(row).date() == empty_date
                                        and not _course_row_has_body(row)
                                    ),
                                    key=lambda row: _row_time(row) or datetime.max,
                                )
                            )

                        surgeon_round_row = plan["surgeon_round_row"]
                        preop_round_row = plan["preop_round_row"]
                        postop_llm_candidates = plan["postop_llm_candidates"]
                        preop_llm_candidates = plan["preop_llm_candidates"]
                        if surgeon_llm_failure is None:
                            if surgeon_round_row is None and postop_llm_candidates:
                                matched_postop = [
                                    row
                                    for src, idx, row in sorted(
                                        postop_llm_candidates,
                                        key=lambda item: _row_time(item[2])
                                        or datetime.max,
                                    )
                                    if batched_sr_states.get((event_idx, src, idx))
                                    == "present"
                                ]
                                if matched_postop:
                                    surgeon_round_row = matched_postop[0]
                                elif any(
                                    batched_sr_states.get((event_idx, src, idx))
                                    == "unknown"
                                    for src, idx, _row in postop_llm_candidates
                                ):
                                    unresolved_surgeon_semantics = True
                            if preop_round_row is None and preop_llm_candidates:
                                matched_preop = [
                                    row
                                    for src, idx, row in sorted(
                                        preop_llm_candidates,
                                        key=lambda item: _row_time(item[2])
                                        or datetime.max,
                                    )
                                    if batched_sr_states.get((event_idx, src, idx))
                                    == "present"
                                ]
                                if matched_preop:
                                    preop_round_row = matched_preop[0]
                                elif any(
                                    batched_sr_states.get((event_idx, src, idx))
                                    == "unknown"
                                    for src, idx, _row in preop_llm_candidates
                                ):
                                    unresolved_surgeon_semantics = True
                        for round_row in (preop_round_row, surgeon_round_row):
                            if round_row is not None:
                                selected_postoperative_rows.append(round_row)
                        surgeon_round = surgeon_round_row is not None
                        preop_surgeon_round = preop_round_row is not None
                        missing_dates = sorted(
                            item.isoformat()
                            for item in eval_required_dates.difference(covered_dates)
                        )
                        if running_horizon_time is not None and not all_three_matured:
                            pending_window_events.append(event.document_id)
                        event_facts.append(
                            {
                                **_event_display_base(event),
                                "required_postop_dates": sorted(
                                    item.isoformat() for item in required_dates
                                ),
                                "covered_postop_dates": sorted(
                                    item.isoformat() for item in covered_dates
                                ),
                                "surgeon_round_present": surgeon_round,
                                "preop_surgeon_round_present": preop_surgeon_round,
                            }
                        )
                        if not event.surgeon_tokens:
                            missing_surgeon_events.append(event.document_id)
                        if unresolved_empty_body_dates:
                            empty_body_events.append(event.document_id)
                        if event.surgery_begin_time is None and not preop_surgeon_round:
                            # 无手术开始时间时无法核对术前24小时术者查房，不能判缺失。
                            unresolved_time_events.append(event.document_id)
                            event_facts[-1]["course_time_unresolved"] = True
                        elif (
                            missing_dates
                            or (postop_surgeon_window_matured and not surgeon_round)
                            or not preop_surgeon_round
                        ):
                            if undated_course_rows:
                                # 候选不能定日时，既不能补齐，也不能确认该手术缺项。
                                unresolved_time_events.append(event.document_id)
                                event_facts[-1]["course_time_unresolved"] = True
                                selected_postoperative_rows.extend(undated_course_rows)
                            else:
                                # 空正文日仅为未决，不算确定缺失日。
                                if set(missing_dates).difference(
                                    item.isoformat()
                                    for item in unresolved_empty_body_dates
                                ):
                                    definite_missing_events.append(event.document_id)
                                unmet_events.append(
                                    {
                                        "document_id": event.document_id,
                                        "missing_postop_dates": missing_dates,
                                        "surgeon_round_present": surgeon_round,
                                        "preop_surgeon_round_present": preop_surgeon_round,
                                    }
                                )
                    if (
                        (definite_missing_events or unmet_events)
                        and rule_id == "LX0609-04-05-01"
                        and not postop_01_scope_complete
                    ):
                        final_state, reason_code = "data_gap", "source_unavailable"
                    elif definite_missing_events:
                        # 已确定某个术后日完全没有病程记录，属确定缺陷，不被术者身份等
                        # 其他资料缺口遮蔽。
                        final_state, reason_code = (
                            "non_compliant",
                            "requirement_violated",
                        )
                    elif surgeon_llm_failure is not None:
                        final_state, reason_code = surgeon_llm_failure
                    elif unresolved_surgeon_semantics:
                        final_state, reason_code = (
                            "data_gap",
                            "semantic_extraction_unresolved",
                        )
                    elif (
                        missing_surgeon_events
                        or empty_body_events
                        or unresolved_time_events
                    ):
                        final_state, reason_code = (
                            "data_gap",
                            "required_field_missing",
                        )
                    elif not unmet_events and pending_window_events:
                        final_state, reason_code = (
                            "not_applicable",
                            "evaluation_window_not_mature",
                        )
                    else:
                        final_state = (
                            "compliant" if not unmet_events else "non_compliant"
                        )
                        reason_code = (
                            "requirement_satisfied"
                            if not unmet_events
                            else "requirement_violated"
                        )
                    legacy_summary_facts = {
                        "surgery_time": "；".join(
                            str(item["surgery_end_time"])
                            for item in event_facts
                            if item.get("surgery_end_time")
                        ),
                        "required_postop_dates": sorted(
                            {
                                value
                                for item in event_facts
                                for value in item["required_postop_dates"]
                            }
                        ),
                        "covered_postop_dates": sorted(
                            {
                                value
                                for item in event_facts
                                for value in item["covered_postop_dates"]
                            }
                        ),
                        "surgeon_round_present": all(
                            item["surgeon_round_present"] is True
                            for item in event_facts
                        ),
                        "preop_surgeon_round_present": all(
                            item["preop_surgeon_round_present"] is True
                            for item in event_facts
                        ),
                    }
                    # 当术者查房语义复核因模型故障或语义未决终止时（与 04-05-02 对齐），
                    # 不附带含 unmet_surgery_events 的三日覆盖展示事实，避免客户界面误导为缺查房。
                    if (
                        final_state == "not_applicable"
                        and reason_code == "evaluation_window_not_mature"
                        and running_horizon_time is not None
                    ):
                        display.append(
                            (
                                rule_id,
                                {
                                    "verification_kind": "postoperative_three_day_window_not_mature",
                                    "record_scene": "running",
                                    "surgery_times": [
                                        event.surgery_end_time.isoformat(sep=" ")
                                        for event in surgery_events
                                        if event.surgery_end_time is not None
                                    ],
                                    "deadline_dates": [
                                        (event.surgery_end_time.date() + timedelta(days=3)).isoformat()
                                        for event in surgery_events
                                        if event.surgery_end_time is not None
                                    ],
                                    "evaluation_time": running_horizon_time.isoformat(sep=" "),
                                },
                            )
                        )
                    elif definite_missing_events or (
                        surgeon_llm_failure is None
                        and not unresolved_surgeon_semantics
                    ):
                        display.append(
                            (
                                rule_id,
                                {
                                    "verification_kind": "postoperative_three_day_coverage_check",
                                    "performed_surgery_count": len(surgery_events),
                                    "surgery_events": event_facts,
                                    "unmet_surgery_events": unmet_events,
                                    "missing_surgeon_events": missing_surgeon_events,
                                    "unresolved_course_time_events": unresolved_time_events,
                                    **legacy_summary_facts,
                                },
                            )
                        )
            postoperative_document_refs = _postoperative_document_refs(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                selected_rows=selected_postoperative_rows,
            )
            decisions.append(
                build_extended_decision(
                    rule_id=rule_id,
                    snapshot=evidence_snapshot,
                    source_keys=(
                        () if selected_postoperative_rows else ("surgery_record",)
                    ),
                    document_refs=postoperative_document_refs,
                    exact_document_refs=bool(selected_postoperative_rows),
                    final_state=final_state,
                    reason_code=reason_code,
                )
            )
            continue

    if postoperative_time_estimated_rules:
        display = [
            (rule_id, {**facts, "surgery_time_basis": "begin_time"})
            if rule_id in postoperative_time_estimated_rules
            and isinstance(facts, Mapping)
            else (rule_id, facts)
            for rule_id, facts in display
        ]

    return ExtendedDocumentFamilyOutcome(
        decisions=tuple(decisions),
        display_facts=tuple(display),
        llm_call_count=absence_calls + sum(item.llm_call_count for item in course_body_extractions),
        prompt_tokens=absence_prompt + sum(item.prompt_tokens for item in course_body_extractions),
        completion_tokens=absence_completion + sum(
            item.completion_tokens for item in course_body_extractions
        ),
        total_tokens=absence_total + sum(item.total_tokens for item in course_body_extractions),
        api_time=absence_api_time + sum(item.api_time for item in course_body_extractions),
    )


__all__ = [
    "POSTOPERATIVE_RULE_IDS",
    "execute_postoperative_family",
]
