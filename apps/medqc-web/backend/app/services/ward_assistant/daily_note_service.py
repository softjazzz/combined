"""AI 今日病程记录起草、局部改写与 5 重确定性安全护栏服务。

核心安全与合规红线：
1. 0 写回 HIS/EMR，仅产出供主管医生审阅与编辑的草稿；
2. 零虚构体征：明确标记 has_structured_vitals=False，后置检测模型是否凭空编造模板体征；
3. 上级医师查房硬门禁：note_type == "senior_round" 且当日 CDM 无真实上级查房记录，
   且医生未提供非空 senior_doctor_name + senior_doctor_opinion 时直接抛 422 业务异常，绝不调用 LLM；
4. 取材物理隔离：仅医生勾选的 selected_source_ids 进入 Prompt，未勾选取材物理隔离且非法引用被强制剔除；
5. 出站隐私硬脱敏：复用 discharge_record_gen/privacy.py 先全文脱敏再截取，并执行出站 fail-closed 隐私校验，
   严禁患者姓名、住院号、身份证、电话、住址进入模型请求或日志；
6. 5 重确定性后置巡检（不信任模型自称）：
   (1) 引用验真；(2) 医嘱≠执行；(3) copy_content_similarity 防机械复制昨日病程；
   (4) 过期相对日期与术后天数巡检；(5) 防编造生命体征巡检。
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import inspect
import json
import logging
import re
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Any, Callable, Literal, Mapping, Sequence

from starlette.concurrency import run_in_threadpool

from .. import ward_round_briefing
from ..copy_content_similarity import compare_text_segments
from ..discharge_record_gen.privacy import (
    _ZERO_WIDTH_RE,
    _has_residual_privacy_risk,
    _mask_specific_hospitals,
    _mask_unstructured_clinician_names,
    _redact_segment,
    assert_safe_model_request,
)
from ..luxian_0609.basic_timeliness_facts import (
    CourseRoundRole,
    classify_course_round_role_detail,
    extract_admission_anchor,
)
from ..luxian_0609.llm_prompt_privacy import (
    PatientPrivacyViolation,
    PrivacyIdentityContextError,
    assert_no_known_identity_in_model_request,
)
from ..luxian_0609.source_evidence_reader import authoritative_document_time_value
from ..luxian_0609.structured_output import unwrap_complete_json_fence
from ..patient_panorama_service import collect_case_identity_values
from ..ward_round_briefing.model import CORE_LAB_METRICS, BriefContext, Fact, stamp
from ..ward_round_briefing.ranker import filter_clinical_orders
from ..ward_round_briefing.render import render_fact_text, render_source
from ..ward_round_briefing.sources import Case, Row, first, hospital_now, parse_time

logger = logging.getLogger(__name__)

DailyNoteType = Literal["daily_course", "senior_round"]
RewriteStyle = Literal["concise", "evolution", "plan_clarity", "custom"]
Window = Literal["round", "24", "48", "72"]

DAILY_NOTE_SCHEMA_VERSION = "ward-daily-note-v1"
DAILY_NOTE_PROMPT_VERSION = "ward-daily-note-prompt-v1"
COPY_SIMILARITY_THRESHOLD = 0.65
DEFAULT_LLM_TIMEOUT_SECONDS = 45.0
MAX_COMPLETION_TOKENS = 2200

_DAILY_NOTE_SLOTS = BoundedSemaphore(2)

_VALID_NOTE_TYPES = frozenset({"daily_course", "senior_round"})
_VALID_REWRITE_STYLES = frozenset({"concise", "evolution", "plan_clarity", "custom"})
_VALID_PLAN_CATEGORIES = frozenset({"review", "pending_report", "consult", "pre_op", "discharge", "memo"})
_INACTIVE_STATUSES = frozenset(
    {"已撤销", "撤销", "作废", "已作废", "取消", "已取消", "草稿", "未审核", "未发布"}
)
_EXECUTION_PROOF_TABLES = frozenset({"nursing_record"})
_LOAD_ROWS_PROXY_LOCK = Lock()
_CAPTURED_LOAD_ROWS_VAR: ContextVar[dict[Case, tuple[dict[str, list[Row]], list[str]]] | None] = ContextVar(
    "ward_daily_note_captured_load_rows",
    default=None,
)
_CANONICAL_SENIOR_TITLES: tuple[str, ...] = (
    "副主任医师",
    "主任医师",
    "主治医师",
    "科室主任",
    "科主任",
    "主治及以上医师",
    "上级医师",
    "教授",
    "医师",
)
_CLINICIAN_SPLIT_RE = re.compile(r"[/\\|、，,;；\s\u3000()（）\[\]【】]+")
_CLINICIAN_TITLE_SUFFIX_RE = re.compile(
    r"(?:副主任医师|主任医师|主治医师|住院医师|科室主任|科主任|上级医师|主管医师|管床医师|经治医师|会诊医师|教授|医师|医生|主任)$"
)
_GENERIC_CLINICIAN_TOKENS = frozenset(
    {
        "上级",
        "主管",
        "管床",
        "经治",
        "值班",
        "主任",
        "副主任",
        "主治",
        "住院",
        "医师",
        "医生",
        "教授",
        "科主任",
        "科室主任",
        "上级医师",
        "主任医师",
        "副主任医师",
        "主治医师",
        "主治及以上医师",
        "查房",
    }
)
_PATIENT_NAME_KEYS = ("name", "patient_name", "pat_name")
_EXTRA_IDENTITY_KEYS = (
    "mr_no",
    "inpat_no",
    "id_card_no",
    "contact_name",
    "contact_number",
    "contact_telephone",
    "contact_address",
    "currentaddress",
    "phone",
    "mobile",
    "hospital_name",
    "insurance_no",
    "work_unit",
)
_STAFF_NAME_KEYS = (
    "surgeon",
    "anesthesiologist",
    "prescribed_doctor",
    "reviewer",
    "reporter",
    "submitter",
    "last_modifier",
    "doctor_name",
    "physician_name",
    "recorder",
    "chief_physician",
    "attending_physician",
    "resident_physician",
    "senior_doctor_name",
    "senior_physician",
)
_QUICK_PHRASES: tuple[str, ...] = (
    "生命体征平稳",
    "切口愈合良好",
    "昨夜已排气",
    "饮食睡眠可",
    "继续当前治疗",
    "明日复查血常规及电解质",
)

# 医嘱≠执行检测正则
_ORDER_EXECUTION_CLAIM_RE = re.compile(
    r"已(?:完成)?(?:静脉)?输注|已(?:完成)?给药|已(?:完成)?静滴(?:完成|完毕)?|已静推|已静脉滴注|"
    r"已完成用药|已执行(?:给药|输注|医嘱|完毕)?|已口服(?:完成)?|已注射|已肌注|已输入|"
    r"输注(?:完成|完毕)|给药(?:完成|完毕)|静滴(?:完成|完毕)|用药(?:完成|完毕)"
)

# 相对日期与术后天数巡检正则
_POST_OP_DAY_RE = re.compile(r"术后(?:第\s*(?P<num>\d+|[一二三四五六七八九十百两]{1,4})\s*[天日]|(?P<same>当日|当天))")
_HOSPITAL_DAY_RE = re.compile(
    r"(?P<prefix>今日(?:系|为)?|目前(?:系|为)?|现(?:系|为)?|患者)?(?:入院|住院)第\s*(?P<num>\d+|[一二三四五六七八九十百两]{1,4})\s*[天日]"
)
_PAST_CONTEXT_RE = re.compile(r"(?:曾|既往|当时|于|前|回忆|追溯)$")
_TOMORROW_ACTION_RE = re.compile(
    r"(?:明日|明晨|明天|次日)\s*(?:拟行|拟于|拟|计划|安排|复查|复测|完善|拔除|评估|会诊|手术|停用|停药)[\u4e00-\u9fffA-Za-z0-9]{1,18}"
)
_EXPLICIT_YMD_RE = re.compile(r"(?<!\d)(?P<y>(?:19|20)\d{2})[-/.年](?P<m>1[0-2]|0?[1-9])[-/.月](?P<d>[12]\d|3[01]|0?[1-9])日?(?!\d)")
_EXPLICIT_MD_RE = re.compile(r"(?<!\d)(?P<m>1[0-2]|0?[1-9])月(?P<d>[12]\d|3[01]|0?[1-9])日")
_CONTRADICTORY_PAST_PLAN_RE = re.compile(r"(?:拟|计划|安排|预计)\s*(?:昨日|昨天|前日|前天)")
_TODAY_PLAN_CUE_RE = re.compile(r"今日|今天|今晚|今晨|今夜|当天|当日|即刻|立即")
_MAX_PLAN_HORIZON_DAYS = 30

# 5 项体征数值检测正则（防无依据编造模板体征）
_VITAL_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "temperature",
        "体温",
        re.compile(
            r"(?:体温|T)\s*[:：]?\s*\d{2}(?:\.\d{1,2})?\s*(?:℃|°C|度)|"
            r"(?<!\d)(?:3[5-9]|4[0-2])(?:\.\d{1,2})?\s*(?:℃|°C)",
            re.IGNORECASE,
        ),
    ),
    (
        "blood_pressure",
        "血压",
        re.compile(
            r"(?:血压|BP)\s*[:：]?\s*\d{2,3}\s*/\s*\d{2,3}\s*(?:mmHg)?|"
            r"(?<!\d)\d{2,3}\s*/\s*\d{2,3}\s*mmHg",
            re.IGNORECASE,
        ),
    ),
    (
        "pulse_hr",
        "脉搏/心率",
        re.compile(
            r"(?:脉搏|心率|HR|P)\s*[:：]?\s*\d{2,3}\s*(?:次/分|次／分|bpm|/min)",
            re.IGNORECASE,
        ),
    ),
    (
        "respiration",
        "呼吸",
        re.compile(
            r"(?:呼吸|RR|R)\s*[:：]?\s*\d{1,2}\s*(?:次/分|次／分|/min)",
            re.IGNORECASE,
        ),
    ),
    (
        "spo2",
        "血氧饱和度",
        re.compile(
            r"(?:血氧(?:饱和度)?|指脉氧|SpO2|SaO2)\s*[:：]?\s*\d{2,3}\s*%",
            re.IGNORECASE,
        ),
    ),
)

_SENIOR_TITLE_RE = re.compile(r"(主任医师|副主任医师|主治医师|科室主任|科主任|主任|上级医师)")
_SENIOR_NAME_BEFORE_TITLE_RE = re.compile(
    r"(?P<name>[\u4e00-\u9fff·]{2,4})(?P<title>副主任医师|主任医师|主治医师|主任)"
)
_REWRITE_STYLE_GUIDES: dict[str, str] = {
    "concise": "精简冗余表述，保留全部核心临床事实、客观数值与原溯源依据，使句式紧凑规范。",
    "evolution": "突出病情动态演变与前后对比（较前改善/持续/加重及客观依据），严禁编造无依据变化。",
    "plan_clarity": "理顺诊疗分析与下一步诊疗计划，分清已执行、待结果、仅开立医嘱及拟行计划，条理清晰。",
    "custom": "按医生自定义改写要求调整表达，严禁编造原取材和补充之外的任何临床事实或体征数值。",
}


class DailyNoteError(Exception):
    """今日病程业务异常基类，携带明确错误码与 HTTP 状态码映射。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "daily_note_error",
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details or {}


class SeniorRoundFactRequiredError(DailyNoteError):
    """上级医师查房缺少当日真实查房事实与医生填报意见（硬门禁 422）。"""

    def __init__(self, message: str = "今日未检索到上级医师查房记录，请先据实填报查房上级医师姓名及核心意见后再生成。") -> None:
        super().__init__(
            message,
            code="senior_round_fact_required",
            status_code=422,
            details={"requires_manual_senior_fact": True},
        )


class DailyNoteValidationError(DailyNoteError):
    """入参校验错误（422）。"""

    def __init__(self, message: str, *, code: str = "daily_note_validation_error") -> None:
        super().__init__(message, code=code, status_code=422)


class DailyNotePrivacyBlockedError(DailyNoteError):
    """出站隐私门禁拦截（409）。"""

    def __init__(self, message: str = "出站隐私保护校验未通过，已阻止模型调用。") -> None:
        super().__init__(message, code="daily_note_privacy_blocked", status_code=409)


class DailyNoteBusyError(DailyNoteError):
    """模型并发槽位满（429）。"""

    def __init__(self, message: str = "AI 病程起草繁忙，请稍后重试。") -> None:
        super().__init__(message, code="daily_note_llm_busy", status_code=429)


class DailyNoteLlmUnavailableError(DailyNoteError):
    """院内模型未配置或不可用（503）。"""

    def __init__(self, message: str = "院内 AI 模型尚未配置或暂不可用，无法生成病程草稿。") -> None:
        super().__init__(message, code="daily_note_llm_unavailable", status_code=503)


class DailyNoteLlmFailedError(DailyNoteError):
    """模型超时、调用异常或返回非法结构（502，绝不伪造草稿）。"""

    def __init__(self, message: str = "AI 模型调用失败或返回格式异常，请重试。") -> None:
        super().__init__(message, code="daily_note_llm_failed", status_code=502)


@dataclass(frozen=True)
class DailyNoteSourceItem:
    """单条确定性取材目录项。"""

    source_id: str
    citation_index: int
    category: str
    category_label: str
    title: str
    summary: str
    raw_text: str
    excerpt: str
    event_time: str
    table: str
    document_id: str
    selected_by_default: bool
    is_order_only: bool
    sources: tuple[Row, ...]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "citation_index": self.citation_index,
            "index": self.citation_index,
            "category": self.category,
            "category_label": self.category_label,
            "title": self.title,
            "summary": self.summary,
            "snippet": self.excerpt,
            "excerpt": self.excerpt,
            "time": self.event_time,
            "event_time": self.event_time,
            "table": self.table,
            "document_id": self.document_id,
            "selected_by_default": self.selected_by_default,
            "default_selected": self.selected_by_default,
            "is_order_only": self.is_order_only,
            "sources": [dict(s) for s in self.sources],
        }


@dataclass(frozen=True)
class _PreparedContextBundle:
    case: Case
    note_type: DailyNoteType
    note_date: date
    now_dt: datetime
    ctx: BriefContext
    rows: Mapping[str, Sequence[Row]]
    admission_dt: datetime | None
    post_op_days: int | None
    catalog_items: tuple[DailyNoteSourceItem, ...]
    catalog_by_id: Mapping[str, DailyNoteSourceItem]
    senior_round_availability: dict[str, Any]
    yesterday_course_text: str
    patient_names: tuple[str, ...]
    identities: tuple[str, ...]
    staff_names: tuple[str, ...]


def _parse_cn_or_arabic_int(token: str) -> int | None:
    clean = str(token or "").strip()
    if not clean:
        return None
    if clean.isdigit():
        return int(clean)
    digits = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if clean in digits:
        return digits[clean]
    if "十" in clean:
        parts = clean.split("十", 1)
        tens = 1 if parts[0] == "" else digits.get(parts[0])
        ones = 0 if parts[1] == "" else digits.get(parts[1])
        if tens is not None and ones is not None:
            return tens * 10 + ones
    if "百" in clean:
        parts = clean.split("百", 1)
        hundreds = digits.get(parts[0])
        rest = 0 if not parts[1] else _parse_cn_or_arabic_int(parts[1].lstrip("零"))
        if hundreds is not None and rest is not None:
            return hundreds * 100 + rest
    return None


def _is_inactive_row(row: Mapping[str, Any]) -> bool:
    for field in ("document_status", "report_status", "exam_result_status", "status"):
        if str(row.get(field) or "").strip() in _INACTIVE_STATUSES:
            return True
    return False


def _extract_admission_dt(rows: Mapping[str, Sequence[Row]], ctx: BriefContext) -> datetime | None:
    if rows:
        anchor = extract_admission_anchor(
            registration_rows=rows.get("inpat_registration", ()),
            admission_rows=rows.get("admission_record", ()),
            discharge_rows=[],
            allow_date_fallback=False,
        ).anchor_time
        if anchor is not None:
            return anchor
    if ctx.day is not None and ctx.day >= 1:
        return ctx.end - timedelta(days=ctx.day - 1)
    return None


def _extract_post_op_days(ctx: BriefContext) -> int | None:
    cockpit = getattr(ctx, "cockpit", None)
    if cockpit is None:
        return None
    for timer in getattr(cockpit, "clinical_timers", ()) or ():
        if isinstance(timer, Mapping) and timer.get("key") == "post_op_days":
            days = timer.get("days")
            if isinstance(days, int) and days >= 0:
                return days
    return None


def _extract_diagnosis_background(rows: Mapping[str, Sequence[Row]], ctx: BriefContext) -> tuple[str, str, list[Row]]:
    """构造诊断与住院阶段背景文本（确定性，0 LLM）。"""
    parts: list[str] = []
    sources: list[Row] = []

    diag_texts: list[str] = []
    for table_name in ("admission_record", "inpat_registration", "mr", "first_course_record"):
        for row in rows.get(table_name, ()):
            for field in (
                "admission_diagnosis",
                "main_diagnosis",
                "primary_diagnosis",
                "preliminary_diagnosis",
                "diagnosis",
                "inpat_diagnosis",
                "diagnosis_name",
            ):
                val = str(row.get(field) or "").strip()
                if val and val not in diag_texts:
                    diag_texts.append(val)
            if diag_texts and not sources:
                sources.append(
                    {
                        "table": table_name,
                        "document_id": first(row, "document_id", "id"),
                        "title": "入院诊断/病历背景",
                        "time": stamp(ctx.end),
                        "role": "current",
                    }
                )

    if diag_texts:
        parts.append(f"主要诊断：{'；'.join(diag_texts[:3])}")
    if ctx.review.specialty and ctx.review.specialty != "综合":
        parts.append(f"专科背景：{ctx.review.specialty}")
    if ctx.review.stage:
        parts.append(f"当前阶段：{ctx.review.stage}")
    if ctx.day is not None:
        parts.append(f"住院第{ctx.day}天")
    post_op_days = _extract_post_op_days(ctx)
    if post_op_days is not None:
        parts.append("术后当日" if post_op_days == 0 else f"术后第{post_op_days}天")

    if not parts:
        return "", "", []

    full_text = "；".join(parts)
    if not sources:
        sources.append(
            {
                "table": "inpat_registration",
                "document_id": "",
                "title": "住院阶段背景",
                "time": stamp(ctx.end),
                "role": "current",
            }
        )
    return "诊断与住院阶段背景", full_text, sources


def _extract_physician_from_row(row: Mapping[str, Any], body: str, title: str) -> tuple[str, str]:
    name = first(
        dict(row),
        "senior_doctor_name",
        "senior_physician",
        "chief_physician",
        "attending_physician",
        "physician_name",
        "doctor_name",
        "round_physician",
        "recorder",
    )
    role_title = first(dict(row), "physician_title", "doctor_title", "senior_title")
    if not role_title:
        m = _SENIOR_TITLE_RE.search(title) or _SENIOR_TITLE_RE.search(body[:80])
        if m:
            role_title = m.group(1)
    if not name:
        m = _SENIOR_NAME_BEFORE_TITLE_RE.search(title) or _SENIOR_NAME_BEFORE_TITLE_RE.search(body[:80])
        if m:
            cand = m.group("name")
            if cand not in {"上级", "主管", "经治", "管床", "值班", "今日", "本科", "患者"}:
                name = cand
                if not role_title:
                    role_title = m.group("title")
    return name, role_title


def detect_today_senior_round(
    rows: Mapping[str, Sequence[Row]],
    ctx: BriefContext,
    *,
    target_date: date,
    now_dt: datetime,
) -> dict[str, Any]:
    """确定性探测今日是否已有真实上级医师查房记录（senior_course_record 或已识别为上级查房的 daily_course_record）。"""
    candidates: list[tuple[datetime, int, dict[str, Any]]] = []

    for table_name, table_priority in (("senior_course_record", 2), ("daily_course_record", 1)):
        for row in rows.get(table_name, ()):
            if _is_inactive_row(row):
                continue
            raw_time = row.get("round_datetime") or authoritative_document_time_value(row) or row.get("record_datetime")
            rec_dt = parse_time(raw_time)
            if rec_dt is None:
                continue
            if rec_dt.date() != target_date or rec_dt > now_dt:
                continue
            body = first(dict(row), "record_content", "content")
            title = first(dict(row), "document_title", "title") or (
                "上级医师查房记录" if table_name == "senior_course_record" else "日常病程记录"
            )
            if len(body.strip()) < 4:
                continue
            role_detail = classify_course_round_role_detail(row, source_key=table_name)
            if role_detail.role not in (CourseRoundRole.SENIOR, CourseRoundRole.ATTENDING_OR_ABOVE):
                continue
            physician_name, physician_title = _extract_physician_from_row(row, body, title)
            if not physician_title:
                physician_title = "上级医师" if role_detail.role == CourseRoundRole.SENIOR else "主治及以上医师"
            candidates.append(
                (
                    rec_dt,
                    table_priority,
                    {
                        "found": True,
                        "source": "cdm",
                        "source_table": table_name,
                        "document_id": first(dict(row), "document_id", "id"),
                        "physician_name": physician_name,
                        "physician_title": physician_title,
                        "record_time": stamp(rec_dt),
                        "title": title,
                        "excerpt": " ".join(body.split())[:240],
                        "full_body": body,
                        "requires_manual_fact": False,
                    },
                )
            )

    # 若未传 rows（如纯 BriefContext 单测），回退从 ctx.facts / ctx.bedside 中探测当日上级查房事实
    if not candidates and not rows:
        for fact in (*ctx.facts, *ctx.bedside):
            if fact.event_time.date() != target_date or fact.event_time > now_dt:
                continue
            for src in fact.sources:
                if src.table not in ("senior_course_record", "daily_course_record"):
                    continue
                synthetic_row = {
                    "document_id": src.document_id,
                    "document_title": src.title,
                    "record_content": fact.local_text,
                }
                role_detail = classify_course_round_role_detail(synthetic_row, source_key=src.table)
                if role_detail.role not in (CourseRoundRole.SENIOR, CourseRoundRole.ATTENDING_OR_ABOVE):
                    continue
                physician_name, physician_title = _extract_physician_from_row(synthetic_row, fact.local_text, src.title)
                candidates.append(
                    (
                        fact.event_time,
                        2 if src.table == "senior_course_record" else 1,
                        {
                            "found": True,
                            "source": "cdm",
                            "source_table": src.table,
                            "document_id": src.document_id,
                            "physician_name": physician_name,
                            "physician_title": physician_title or "上级医师",
                            "record_time": stamp(fact.event_time),
                            "title": src.title,
                            "excerpt": " ".join(fact.local_text.split())[:240],
                            "full_body": fact.local_text,
                            "requires_manual_fact": False,
                        },
                    )
                )

    if not candidates:
        return {
            "found": False,
            "source": "none",
            "source_table": "",
            "document_id": "",
            "physician_name": "",
            "physician_title": "",
            "record_time": "",
            "title": "",
            "excerpt": "",
            "requires_manual_fact": True,
        }

    candidates.sort(key=lambda item: (item[0], item[1]))
    best = dict(candidates[-1][2])
    return best


def _extract_yesterday_course(
    rows: Mapping[str, Sequence[Row]],
    ctx: BriefContext,
    *,
    target_date: date,
) -> tuple[str, dict[str, Any] | None]:
    """提取最近一次早于今日（昨日/上次）的病程全文，供防机械复制巡检与可选取材使用。"""
    prior_courses: list[tuple[datetime, str, Row, str, str]] = []
    for table_name in ("daily_course_record", "senior_course_record"):
        for row in rows.get(table_name, ()):
            if _is_inactive_row(row):
                continue
            raw_time = row.get("round_datetime") or authoritative_document_time_value(row) or row.get("record_datetime")
            rec_dt = parse_time(raw_time)
            if rec_dt is None or rec_dt.date() >= target_date:
                continue
            body = first(dict(row), "record_content", "content")
            if not body:
                continue
            title = first(dict(row), "document_title", "title") or (
                "昨日上级查房记录" if table_name == "senior_course_record" else "昨日日常病程记录"
            )
            prior_courses.append((rec_dt, table_name, row, title, body))

    if prior_courses:
        prior_courses.sort(key=lambda item: item[0])
        rec_dt, table_name, row, title, body = prior_courses[-1]
        doc_id = first(dict(row), "document_id", "id")
        return body, {
            "table": table_name,
            "document_id": doc_id,
            "title": title,
            "time": stamp(rec_dt),
            "body": body,
        }

    # 回退从 ctx.history 提取
    for item in ctx.history:
        if item.local_text.strip():
            src = item.sources[0]
            return item.local_text.strip(), {
                "table": src.table,
                "document_id": src.document_id,
                "title": src.title or "上次病程摘要",
                "time": stamp(item.event_time),
                "body": item.local_text.strip(),
            }
    return "", None


def _collect_case_identities(
    case: Case,
    rows: Mapping[str, Sequence[Row]],
    *,
    extra_identities: Sequence[str] = (),
    extra_patient_names: Sequence[str] = (),
    extra_staff_names: Sequence[str] = (),
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """收集患者姓名、全量身份值与医护姓名，供全文本脱敏与出站隐私门禁使用。"""
    iid, pid, vid = case
    all_rows: list[Mapping[str, Any]] = []
    for table_rows in rows.values():
        for row in table_rows:
            if isinstance(row, Mapping):
                all_rows.append(row)

    patient_names: set[str] = {str(n).strip() for n in extra_patient_names if str(n or "").strip()}
    identities: set[str] = {
        v for v in (iid, pid, vid, *(str(x).strip() for x in extra_identities)) if v and len(v) >= 2
    }
    staff_names: set[str] = {str(s).strip() for s in extra_staff_names if str(s or "").strip()}

    for row in all_rows:
        for key in _PATIENT_NAME_KEYS:
            val = str(row.get(key) or "").strip()
            if len(val) >= 2:
                patient_names.add(val)
                identities.add(val)
        for key in _EXTRA_IDENTITY_KEYS:
            val = str(row.get(key) or "").strip()
            if len(val) >= 2 and not (val.isdigit() and len(val) < 5):
                identities.add(val)
        for key, raw_val in row.items():
            val = str(raw_val or "").strip()
            if len(val) < 2:
                continue
            if key in _STAFF_NAME_KEYS or key.endswith("_sign") or key.endswith("_doctor"):
                staff_names.add(val)

    collected = collect_case_identity_values(patient_id=pid, visit_id=vid, documents=all_rows)
    for val in collected:
        clean = str(val or "").strip()
        if len(clean) >= 2 and not (clean.isdigit() and len(clean) < 5):
            identities.add(clean)

    sorted_patient_names = tuple(sorted(patient_names, key=len, reverse=True))
    sorted_identities = tuple(sorted(identities | patient_names, key=len, reverse=True))
    sorted_staff = tuple(
        sorted(
            {s for s in staff_names if s not in patient_names and re.fullmatch(r"[\u4e00-\u9fff·]{2,6}", s)},
            key=len,
            reverse=True,
        )
    )
    return sorted_patient_names, sorted_identities, sorted_staff


def _build_deterministic_catalog(
    ctx: BriefContext,
    rows: Mapping[str, Sequence[Row]],
    *,
    note_type: DailyNoteType,
    senior_info: Mapping[str, Any],
    yesterday_meta: Mapping[str, Any] | None,
) -> tuple[DailyNoteSourceItem, ...]:
    """从 BriefContext 与只读 CDM 行构造稳定取材目录（S1, S2, ...）。"""
    items: list[DailyNoteSourceItem] = []

    def _append(
        *,
        category: str,
        category_label: str,
        title: str,
        summary: str,
        raw_text: str,
        event_time: str,
        table: str,
        document_id: str,
        selected_by_default: bool,
        is_order_only: bool,
        sources: Sequence[Row],
    ) -> None:
        clean_raw = str(raw_text or "").strip()
        clean_summary = " ".join(str(summary or clean_raw).split()).strip()
        if not clean_raw and not clean_summary:
            return
        idx = len(items) + 1
        sid = f"S{idx}"
        items.append(
            DailyNoteSourceItem(
                source_id=sid,
                citation_index=idx,
                category=category,
                category_label=category_label,
                title=title.strip()[:80] or category_label,
                summary=clean_summary[:180],
                raw_text=clean_raw or clean_summary,
                excerpt=clean_summary[:300],
                event_time=event_time,
                table=table,
                document_id=document_id,
                selected_by_default=selected_by_default,
                is_order_only=is_order_only,
                sources=tuple(dict(s) for s in sources),
            )
        )

    # 1) 诊断与住院阶段背景
    diag_title, diag_text, diag_sources = _extract_diagnosis_background(rows, ctx)
    if diag_text:
        _append(
            category="diagnosis",
            category_label="诊断与背景",
            title=diag_title,
            summary=diag_text,
            raw_text=diag_text,
            event_time=stamp(ctx.end),
            table=diag_sources[0]["table"],
            document_id=diag_sources[0]["document_id"],
            selected_by_default=True,
            is_order_only=False,
            sources=diag_sources,
        )

    # 2) 今日已核验上级医师查房记录（若有）
    if senior_info.get("found"):
        s_body = str(senior_info.get("full_body") or senior_info.get("excerpt") or "").strip()
        s_title = str(senior_info.get("title") or "今日上级医师查房记录")
        s_time = str(senior_info.get("record_time") or stamp(ctx.end))
        s_table = str(senior_info.get("source_table") or "senior_course_record")
        s_doc = str(senior_info.get("document_id") or "")
        _append(
            category="senior_round",
            category_label="今日上级查房记录",
            title=s_title,
            summary=s_body[:180],
            raw_text=s_body,
            event_time=s_time,
            table=s_table,
            document_id=s_doc,
            selected_by_default=(note_type == "senior_round"),
            is_order_only=False,
            sources=[{"table": s_table, "document_id": s_doc, "title": s_title, "time": s_time, "role": "current"}],
        )

    # 3) 危急值 / 抢救事件
    crit_count = 0
    for fact in ctx.facts:
        if fact.is_critical and not fact.superseded and not fact.background_only:
            crit_count += 1
            if crit_count > 6:
                break
            raw_text = fact.local_text.strip() or render_fact_text(fact)
            primary = fact.sources[0]
            _append(
                category="critical",
                category_label="危急值/抢救",
                title=fact.display_name or primary.title or fact.kind,
                summary=raw_text[:180],
                raw_text=raw_text,
                event_time=stamp(fact.event_time),
                table=primary.table,
                document_id=primary.document_id,
                selected_by_default=True,
                is_order_only=False,
                sources=[render_source(s) for s in fact.sources],
            )

    # 4) 昨日计划与落实追踪
    for task in ctx.tasks[:8]:
        raw_text = task.local_text.strip()
        if not raw_text:
            continue
        state = (task.plan_state or "暂未找到记录").strip()
        summary = f"{raw_text}（追踪状态：{state}）"
        primary = task.sources[0]
        _append(
            category="plan",
            category_label="昨日计划与落实",
            title=task.plan_target or "昨日诊疗计划",
            summary=summary,
            raw_text=summary,
            event_time=stamp(task.event_time),
            table=primary.table,
            document_id=primary.document_id,
            selected_by_default=True,
            is_order_only=False,
            sources=[render_source(s) for s in task.sources],
        )

    # 5) 新增 / 异常 / 显著变化检验
    labs = [
        fact
        for fact in ctx.facts
        if fact.kind == "检验"
        and not fact.superseded
        and not fact.background_only
        and (fact.is_abnormal or fact.is_notable or fact.is_recovered_from_abnormal or fact.has_change)
    ]
    labs.sort(
        key=lambda f: (
            not f.is_notable,
            f.metric not in CORE_LAB_METRICS,
            not f.has_change,
            -f.event_time.timestamp(),
            f.display_name,
            f.fact_id,
        )
    )
    for fact in labs[:16]:
        rendered = render_fact_text(fact)
        detail = rendered
        if fact.flag:
            detail = f"{detail}（{fact.flag}）"
        if fact.is_comparable and fact.previous_value:
            detail = f"{detail}，前值 {fact.previous_value} {fact.unit}".strip()
            if fact.delta:
                detail = f"{detail}（变化 {fact.delta}）"
        if fact.reference_range:
            detail = f"{detail}，参考范围 {fact.reference_range}"
        primary = fact.sources[0]
        _append(
            category="lab",
            category_label="新增检验",
            title=f"检验·{fact.display_name}" if fact.display_name else "检验结果",
            summary=detail,
            raw_text=detail,
            event_time=stamp(fact.event_time),
            table=primary.table,
            document_id=primary.document_id,
            selected_by_default=True,
            is_order_only=False,
            sources=[render_source(s) for s in fact.sources],
        )

    # 6) 检查与病理报告
    exam_count = 0
    for fact in ctx.facts:
        if fact.kind in ("检查", "病理") and not fact.superseded and not fact.background_only:
            raw_text = fact.local_text.strip() or render_fact_text(fact)
            if not raw_text:
                continue
            exam_count += 1
            if exam_count > 6:
                break
            primary = fact.sources[0]
            _append(
                category="exam",
                category_label="新增检查/病理",
                title=fact.display_name or primary.title or fact.kind,
                summary=raw_text[:180],
                raw_text=raw_text,
                event_time=stamp(fact.event_time),
                table=primary.table,
                document_id=primary.document_id,
                selected_by_default=True,
                is_order_only=False,
                sources=[render_source(s) for s in fact.sources],
            )

    # 7) 会诊、护理与床旁摘录
    seen_note_ids: set[str] = set()
    note_count = 0
    for fact in (*ctx.facts, *ctx.bedside):
        if fact.fact_id in seen_note_ids or fact.superseded or fact.background_only:
            continue
        if fact.kind not in ("会诊", "病程转述", "护理记录") and fact not in ctx.bedside:
            continue
        raw_text = fact.local_text.strip()
        if not raw_text:
            continue
        seen_note_ids.add(fact.fact_id)
        note_count += 1
        if note_count > 6:
            break
        primary = fact.sources[0]
        is_consult = fact.kind == "会诊" or primary.table == "consultation_record"
        _append(
            category="consultation" if is_consult else "note",
            category_label="会诊意见" if is_consult else "临床记录摘要",
            title=primary.title or fact.kind,
            summary=raw_text[:180],
            raw_text=raw_text,
            event_time=stamp(fact.event_time),
            table=primary.table,
            document_id=primary.document_id,
            selected_by_default=True,
            is_order_only=False,
            sources=[render_source(s) for s in fact.sources],
        )

    # 8) 新增临床医嘱（明确标记 is_order_only=True，未证明已执行）
    for order in filter_clinical_orders(ctx.facts)[:10]:
        name = order.display_name.strip() or order.local_text.strip()
        if not name:
            continue
        status_note = f"状态：{order.order_status}" if order.order_status else "已开立"
        raw_text = f"开立医嘱：{name}（{status_note}；仅见医嘱开立记录，实际执行以护理记录为准）"
        primary = order.sources[0]
        _append(
            category="order",
            category_label="新增医嘱",
            title=f"医嘱·{name[:36]}",
            summary=raw_text,
            raw_text=raw_text,
            event_time=stamp(order.event_time),
            table=primary.table,
            document_id=primary.document_id,
            selected_by_default=True,
            is_order_only=True,
            sources=[render_source(s) for s in order.sources],
        )

    # 9) 昨日/上次病程摘要
    if yesterday_meta and str(yesterday_meta.get("body") or "").strip():
        y_body = str(yesterday_meta["body"]).strip()
        y_title = str(yesterday_meta.get("title") or "昨日病程摘要")
        y_time = str(yesterday_meta.get("time") or stamp(ctx.start))
        y_table = str(yesterday_meta.get("table") or "daily_course_record")
        y_doc = str(yesterday_meta.get("document_id") or "")
        _append(
            category="yesterday_course",
            category_label="昨日病程摘要",
            title=y_title,
            summary=y_body[:180],
            raw_text=y_body,
            event_time=y_time,
            table=y_table,
            document_id=y_doc,
            selected_by_default=True,
            is_order_only=False,
            sources=[{"table": y_table, "document_id": y_doc, "title": y_title, "time": y_time, "role": "previous"}],
        )

    return tuple(items)


def _ensure_load_rows_capture_proxy() -> None:
    """线程安全地为 ward_round_briefing.load_rows 挂载一次性上下文捕获代理，避免单次请求重复读库两次。"""
    current = ward_round_briefing.load_rows
    if getattr(current, "_is_daily_note_capture_proxy", False):
        return
    with _LOAD_ROWS_PROXY_LOCK:
        current = ward_round_briefing.load_rows
        if getattr(current, "_is_daily_note_capture_proxy", False):
            return
        underlying = current

        def _proxy(case: Case) -> tuple[dict[str, list[Row]], list[str]]:
            bucket = _CAPTURED_LOAD_ROWS_VAR.get()
            if bucket is None:
                return underlying(case)
            cached = bucket.get(case)
            if cached is not None:
                return cached
            loaded = underlying(case)
            bucket[case] = loaded
            return loaded

        setattr(_proxy, "_is_daily_note_capture_proxy", True)
        ward_round_briefing.load_rows = _proxy


def _load_ctx_and_rows_once(
    case: Case,
    *,
    window: Window,
    now_dt: datetime,
    ctx: BriefContext | None,
    rows: Mapping[str, Sequence[Row]] | None,
) -> tuple[BriefContext, Mapping[str, Sequence[Row]]]:
    """确保单次 prepare/generate/rewrite 最多调用一次 load_rows(case)。"""
    if ctx is not None:
        return ctx, (rows if rows is not None else {})

    _ensure_load_rows_capture_proxy()
    bucket: dict[Case, tuple[dict[str, list[Row]], list[str]]] = {}
    if rows is not None:
        normalized_rows: dict[str, list[Row]] = {k: [dict(r) for r in v] for k, v in rows.items()}
        bucket[case] = (normalized_rows, [])
    token = _CAPTURED_LOAD_ROWS_VAR.set(bucket)
    try:
        built_ctx = ward_round_briefing.build_brief_context(case, window, "", now=now_dt)
        captured = bucket.get(case)
        if captured is not None:
            loaded_rows: Mapping[str, Sequence[Row]] = captured[0]
        elif rows is not None:
            loaded_rows = rows
        else:
            loaded_rows = {}
        return built_ctx, loaded_rows
    finally:
        _CAPTURED_LOAD_ROWS_VAR.reset(token)


def _prepare_bundle(
    case: Case,
    *,
    note_type: DailyNoteType = "daily_course",
    note_date: date | None = None,
    window: Window = "round",
    ctx: BriefContext | None = None,
    rows: Mapping[str, Sequence[Row]] | None = None,
    now: datetime | None = None,
    extra_identities: Sequence[str] = (),
    extra_patient_names: Sequence[str] = (),
    extra_staff_names: Sequence[str] = (),
) -> _PreparedContextBundle:
    if note_type not in _VALID_NOTE_TYPES:
        raise DailyNoteValidationError(f"不支持的病程类型：{note_type}")

    now_dt = now or (ctx.end if ctx is not None else hospital_now())
    target_date = note_date or now_dt.date()

    ctx, loaded_rows = _load_ctx_and_rows_once(
        case,
        window=window,
        now_dt=now_dt,
        ctx=ctx,
        rows=rows,
    )

    admission_dt = _extract_admission_dt(loaded_rows, ctx)
    post_op_days = _extract_post_op_days(ctx)
    senior_info = detect_today_senior_round(loaded_rows, ctx, target_date=target_date, now_dt=now_dt)
    yesterday_text, yesterday_meta = _extract_yesterday_course(loaded_rows, ctx, target_date=target_date)
    catalog_items = _build_deterministic_catalog(
        ctx,
        loaded_rows,
        note_type=note_type,
        senior_info=senior_info,
        yesterday_meta=yesterday_meta,
    )
    catalog_by_id = {item.source_id: item for item in catalog_items}
    patient_names, identities, staff_names = _collect_case_identities(
        case,
        loaded_rows,
        extra_identities=extra_identities,
        extra_patient_names=extra_patient_names,
        extra_staff_names=extra_staff_names,
    )
    return _PreparedContextBundle(
        case=case,
        note_type=note_type,
        note_date=target_date,
        now_dt=now_dt,
        ctx=ctx,
        rows=loaded_rows,
        admission_dt=admission_dt,
        post_op_days=post_op_days,
        catalog_items=catalog_items,
        catalog_by_id=catalog_by_id,
        senior_round_availability=senior_info,
        yesterday_course_text=yesterday_text,
        patient_names=patient_names,
        identities=identities,
        staff_names=staff_names,
    )


def prepare_daily_note(
    case: Case,
    *,
    note_type: DailyNoteType = "daily_course",
    note_date: date | None = None,
    window: Window = "round",
    ctx: BriefContext | None = None,
    rows: Mapping[str, Sequence[Row]] | None = None,
    existing_draft: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    extra_identities: Sequence[str] = (),
    extra_patient_names: Sequence[str] = (),
    extra_staff_names: Sequence[str] = (),
) -> dict[str, Any]:
    """步骤 1（0 LLM）：构造确定性取材目录、探测今日上级医师查房事实，并明确标记无结构化体温单。"""
    bundle = _prepare_bundle(
        case,
        note_type=note_type,
        note_date=note_date,
        window=window,
        ctx=ctx,
        rows=rows,
        now=now,
        extra_identities=extra_identities,
        extra_patient_names=extra_patient_names,
        extra_staff_names=extra_staff_names,
    )
    public_senior = {k: v for k, v in bundle.senior_round_availability.items() if k != "full_body"}
    sources = [item.to_public_dict() for item in bundle.catalog_items]
    case_ref = {
        "institute_id": case[0],
        "patient_id": case[1],
        "visit_id": case[2],
    }
    yesterday_plan_summary: list[dict[str, str]] = []
    cockpit = getattr(bundle.ctx, "cockpit", None)
    if cockpit is not None and isinstance(getattr(cockpit, "plan_tracking", None), Mapping):
        for plan_item in cockpit.plan_tracking.get("today_followup", ()) or ():
            if isinstance(plan_item, Mapping):
                yesterday_plan_summary.append(
                    {
                        "text": str(plan_item.get("text") or ""),
                        "status": str(plan_item.get("status") or "unmatched_so_far"),
                        "status_label": str(plan_item.get("status_label") or "暂未找到记录"),
                    }
                )
    draft_dict = dict(existing_draft) if isinstance(existing_draft, Mapping) else None
    return {
        "schema_version": DAILY_NOTE_SCHEMA_VERSION,
        "case": case_ref,
        "case_ref": case_ref,
        "note_type": bundle.note_type,
        "note_date": bundle.note_date.isoformat(),
        "hospital_day": bundle.ctx.day,
        "post_op_days": bundle.post_op_days,
        "has_structured_vitals": False,
        "vitals_notice": "当前临床数据源无独立体温单或结构化生命体征，请在医生补充中据实录入查体与体征，AI 绝不编造。",
        "sources": sources,
        "default_selected_source_ids": [item["source_id"] for item in sources if item["selected_by_default"]],
        "senior_round_availability": public_senior,
        "yesterday_course_available": bool(bundle.yesterday_course_text.strip()),
        "yesterday_plan_summary": yesterday_plan_summary,
        "quick_phrases": list(_QUICK_PHRASES),
        "draft": draft_dict,
        "existing_draft": draft_dict,
        "context_version": bundle.ctx.version,
        "gaps": list(bundle.ctx.gaps),
    }


def _extract_person_names_from_clinician_input(*raw_values: str) -> tuple[str, ...]:
    """从单框复合医师输入（如“王建国/主任医师”“王建国 副主任医师”“赵敏”）中提取真实人名用于出站脱敏。"""
    extracted: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        text = _ZERO_WIDTH_RE.sub("", str(raw or "")).strip()
        if not text:
            continue
        for chunk in _CLINICIAN_SPLIT_RE.split(text):
            token = chunk.strip()
            if not token or token in _GENERIC_CLINICIAN_TOKENS:
                continue
            stripped = _CLINICIAN_TITLE_SUFFIX_RE.sub("", token).strip()
            for candidate in (token, stripped):
                if (
                    candidate
                    and candidate not in _GENERIC_CLINICIAN_TOKENS
                    and candidate not in seen
                    and re.fullmatch(r"[\u4e00-\u9fff·]{2,6}", candidate)
                ):
                    seen.add(candidate)
                    extracted.append(candidate)
    return tuple(extracted)


def _sanitize_outbound_physician_title(
    raw_title: str,
    *,
    admission_dt: datetime | None,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str],
) -> str:
    """出站医师职称严格白名单+脱敏，绝不允许人名经 senior_doctor_title 直入模型 Prompt。"""
    clean = _ZERO_WIDTH_RE.sub("", str(raw_title or "")).strip()
    if not clean:
        return "上级医师"
    for canonical in _CANONICAL_SENIOR_TITLES:
        if canonical in clean:
            return canonical
    redacted = _redact_full_then_truncate(
        clean,
        max_chars=24,
        admission_dt=admission_dt,
        identities=identities,
        patient_names=patient_names,
        staff_names=staff_names,
    )
    for canonical in _CANONICAL_SENIOR_TITLES:
        if canonical in redacted:
            return canonical
    return "上级医师"


def _scrub_spaced_names(text: str, names: Sequence[str], replacement: str) -> str:
    """替换包含字间空格/全角空格/零宽字符的姓名（防“李 明”绕过脱敏）。"""
    cleaned = text
    for name in names:
        compact = re.sub(r"[\s\u3000\u200b-\u200f\ufeff]+", "", str(name or ""))
        if len(compact) < 2:
            continue
        pattern = r"[\s\u3000\u200b-\u200f\ufeff]*".join(re.escape(ch) for ch in compact)
        cleaned = re.sub(pattern, replacement, cleaned)
    return cleaned


def _redact_daily_note_text(
    text: str,
    *,
    admission_dt: datetime | None,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str],
) -> str:
    """复用 discharge_record_gen.privacy 脱敏链执行病程全文脱敏，保留含“出院记录”的合法住院计划语句。"""
    if not text or not text.strip():
        return ""
    precleaned = _ZERO_WIDTH_RE.sub("", text)
    precleaned = _scrub_spaced_names(precleaned, patient_names, "[患者姓名已脱敏]")
    precleaned = _scrub_spaced_names(precleaned, staff_names, "[医务人员已脱敏]")
    precleaned = _mask_unstructured_clinician_names(precleaned)
    precleaned = _mask_specific_hospitals(precleaned)

    kept_sentences: list[str] = []
    for raw_sent in re.split(r"[\r\n]+|(?<=。)", precleaned):
        sent = raw_sent.strip()
        if not sent:
            continue
        redacted = _redact_segment(
            sent,
            admission=admission_dt,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )
        redacted = _scrub_spaced_names(redacted, patient_names, "[患者姓名已脱敏]")
        redacted = _scrub_spaced_names(redacted, staff_names, "[医务人员已脱敏]")
        if not redacted:
            continue
        if not _has_residual_privacy_risk(redacted, identities=identities, staff_names=staff_names):
            kept_sentences.append(redacted)
            continue
        safe_clauses: list[str] = []
        for raw_clause in re.split(r"(?<=[，,；;。！？])|\s{2,}", sent):
            clause = raw_clause.strip()
            if not clause:
                continue
            redacted_clause = _redact_segment(
                clause,
                admission=admission_dt,
                identities=identities,
                patient_names=patient_names,
                staff_names=staff_names,
            )
            redacted_clause = _scrub_spaced_names(redacted_clause, patient_names, "[患者姓名已脱敏]")
            redacted_clause = _scrub_spaced_names(redacted_clause, staff_names, "[医务人员已脱敏]")
            if not redacted_clause:
                continue
            if not _has_residual_privacy_risk(
                redacted_clause, identities=identities, staff_names=staff_names
            ):
                safe_clauses.append(redacted_clause)
        if safe_clauses:
            kept_sentences.append("".join(safe_clauses))

    joined = " ".join(kept_sentences).strip()
    if joined and _has_residual_privacy_risk(joined, identities=identities, staff_names=staff_names):
        joined = _scrub_spaced_names(joined, patient_names, "[患者姓名已脱敏]")
        joined = _scrub_spaced_names(joined, staff_names, "[医务人员已脱敏]")
        joined = _mask_unstructured_clinician_names(joined)
        joined = _mask_specific_hospitals(joined)
    return joined


def _redact_full_then_truncate(
    text: str,
    *,
    max_chars: int,
    admission_dt: datetime | None,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str],
) -> str:
    """#278 增强版脱敏红线：必须先对全文执行完整脱敏，再按上限截取，严禁先截断后脱敏。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    redacted = _redact_daily_note_text(
        raw,
        admission_dt=admission_dt,
        identities=identities,
        patient_names=patient_names,
        staff_names=staff_names,
    )
    if len(redacted) <= max_chars:
        return redacted
    return redacted[: max(1, max_chars - 1)].rstrip() + "…"


def _verify_outbound_privacy(
    prompt: str,
    *,
    identities: Sequence[str],
    staff_names: Sequence[str],
) -> None:
    """出站请求级 fail-closed 隐私校验；拦截时仅记规则码，严禁输出正文。"""
    payload = {"prompt": prompt}
    try:
        assert_no_known_identity_in_model_request(payload, identities)
        assert_safe_model_request(payload, identities, staff_names=staff_names)
    except (PatientPrivacyViolation, PrivacyIdentityContextError) as exc:
        logger.warning("daily_note_outbound_privacy_blocked error_type=%s", type(exc).__name__)
        raise DailyNotePrivacyBlockedError() from None


def _build_generate_prompt(
    *,
    bundle: _PreparedContextBundle,
    selected_items: Sequence[DailyNoteSourceItem],
    doctor_supplement: str,
    verified_senior_fact: Mapping[str, Any] | None,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str],
) -> str:
    """仅打包医生勾选的 selected_items（先全文脱敏再截取），构造严格 JSON 输出 Prompt。"""
    redacted_sources: list[dict[str, Any]] = []
    for item in selected_items:
        redacted_text = _redact_full_then_truncate(
            item.raw_text,
            max_chars=480,
            admission_dt=bundle.admission_dt,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )
        if not redacted_text:
            continue
        redacted_sources.append(
            {
                "source_id": item.source_id,
                "category": item.category,
                "category_label": item.category_label,
                "is_order_only": item.is_order_only,
                "text": redacted_text,
            }
        )

    redacted_supplement = _redact_full_then_truncate(
        doctor_supplement,
        max_chars=1200,
        admission_dt=bundle.admission_dt,
        identities=identities,
        patient_names=patient_names,
        staff_names=staff_names,
    )

    senior_payload: dict[str, Any] | None = None
    if bundle.note_type == "senior_round" and verified_senior_fact is not None:
        # 出站只传白名单/脱敏后的通用职称与脱敏后的查房意见，绝不向模型发送真实医师姓名
        redacted_opinion = _redact_full_then_truncate(
            str(verified_senior_fact.get("opinion") or ""),
            max_chars=1000,
            admission_dt=bundle.admission_dt,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )
        safe_title = _sanitize_outbound_physician_title(
            str(verified_senior_fact.get("physician_title") or ""),
            admission_dt=bundle.admission_dt,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )
        senior_payload = {
            "source": verified_senior_fact.get("source", "doctor_confirmed"),
            "physician_title": safe_title,
            "opinion": redacted_opinion,
        }

    tomorrow_str = (bundle.note_date + timedelta(days=1)).isoformat()
    pack: dict[str, Any] = {
        "note_type": bundle.note_type,
        "note_date": bundle.note_date.isoformat(),
        "tomorrow_date": tomorrow_str,
        "hospital_day": bundle.ctx.day,
        "post_op_days": bundle.post_op_days,
        "has_structured_vitals": False,
        "selected_sources": redacted_sources,
        "doctor_supplement": redacted_supplement,
    }
    if senior_payload is not None:
        pack["verified_senior_round_fact"] = senior_payload

    note_label = "上级医师查房记录" if bundle.note_type == "senior_round" else "日常病程记录"
    header = (
        f"[{DAILY_NOTE_SCHEMA_VERSION}|{DAILY_NOTE_PROMPT_VERSION}]\n"
        f"你是一名临床住院病程起草助手。今日日期为 {bundle.note_date.isoformat()}，明日日期为 {tomorrow_str}。"
        f"请严格依据下方已脱敏的勾选取材与医生今日补充，起草一份中文「{note_label}」草稿。\n\n"
        "必须严格遵守以下临床与合规红线：\n"
        "1. 仅允许使用 selected_sources 与 doctor_supplement 中出现的客观事实；严禁编造未出现的症状、查体或生命体征数值（has_structured_vitals=false，取材与补充无体温/血压/脉搏/呼吸数值时严禁出现 T 36.5℃、BP 120/80mmHg 等模板套话）。\n"
        "2. 每个段落必须标明 citation_ids，且只能使用 selected_sources 中存在的 source_id；若某段仅基于医生补充，可返回空数组 []。\n"
        "3. 医嘱≠执行：若某条取材 is_order_only=true，仅可写“已开立/拟予/医嘱予……”，严禁写成“已输注/已给药/已静滴完成/已执行”。\n"
        "4. 防机械复制：请围绕今日新变化、新检验检查与当前诊疗评估重新组织病程，严禁照抄昨日病程原句，严禁沿用昨日的“明日/昨日/错误术后天数”等过期相对日期。\n"
        "5. 若为上级医师查房记录，必须严格忠实于 verified_senior_round_fact 中的上级意见，不得擅自扩写或捏造诊断及手术指示。\n"
        f"6. 请同步提取明确的今日或明日/后续诊疗计划写入 extracted_plans，category 仅限 review|pending_report|consult|pre_op|discharge|memo；suggested_due_date 必须基于今日 {bundle.note_date.isoformat()} 与明日 {tomorrow_str} 填写合法 YYYY-MM-DD（今日事项填 {bundle.note_date.isoformat()}，明日事项填 {tomorrow_str}，严禁填写过往年份）。\n"
        "7. 仅输出合法 JSON，不要输出额外解释或 Markdown 围栏。\n\n"
        "输出 JSON 格式：\n"
        "{\n"
        f'  "title": "{bundle.note_date.isoformat()} {note_label}",\n'
        '  "paragraphs": [\n'
        '    {"text": "自然段正文", "citation_ids": ["S1"], "needs_verify": false, "verify_reason": ""}\n'
        "  ],\n"
        '  "extracted_plans": [\n'
        f'    {{"content": "明日复查血常规及电解质", "category": "review", "suggested_due_date": "{tomorrow_str}"}}\n'
        "  ]\n"
        "}\n\n"
        "脱敏输入材料：\n"
    )
    prompt = header + json.dumps(pack, ensure_ascii=False, separators=(",", ":"))
    _verify_outbound_privacy(prompt, identities=identities, staff_names=staff_names)
    return prompt


def _build_rewrite_prompt(
    *,
    bundle: _PreparedContextBundle,
    selected_items: Sequence[DailyNoteSourceItem],
    paragraphs: Sequence[Mapping[str, Any]],
    rewrite_style: RewriteStyle,
    paragraph_index: int | None,
    custom_instruction: str,
    doctor_supplement: str,
    verified_senior_fact: Mapping[str, Any] | None,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str],
) -> str:
    redacted_sources = [
        {
            "source_id": item.source_id,
            "category": item.category,
            "is_order_only": item.is_order_only,
            "text": _redact_full_then_truncate(
                item.raw_text,
                max_chars=420,
                admission_dt=bundle.admission_dt,
                identities=identities,
                patient_names=patient_names,
                staff_names=staff_names,
            ),
        }
        for item in selected_items
    ]
    redacted_paragraphs = [
        {
            "index": idx,
            "text": _redact_full_then_truncate(
                str(p.get("text") or ""),
                max_chars=1200,
                admission_dt=bundle.admission_dt,
                identities=identities,
                patient_names=patient_names,
                staff_names=staff_names,
            ),
            "citation_ids": list(p.get("citation_ids") or ()),
        }
        for idx, p in enumerate(paragraphs)
    ]
    redacted_supp = _redact_full_then_truncate(
        doctor_supplement,
        max_chars=800,
        admission_dt=bundle.admission_dt,
        identities=identities,
        patient_names=patient_names,
        staff_names=staff_names,
    )
    redacted_custom = _redact_full_then_truncate(
        custom_instruction,
        max_chars=300,
        admission_dt=bundle.admission_dt,
        identities=identities,
        patient_names=patient_names,
        staff_names=staff_names,
    )

    senior_payload: dict[str, Any] | None = None
    if bundle.note_type == "senior_round" and verified_senior_fact is not None:
        redacted_opinion = _redact_full_then_truncate(
            str(verified_senior_fact.get("opinion") or ""),
            max_chars=1000,
            admission_dt=bundle.admission_dt,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )
        safe_title = _sanitize_outbound_physician_title(
            str(verified_senior_fact.get("physician_title") or ""),
            admission_dt=bundle.admission_dt,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )
        senior_payload = {
            "source": verified_senior_fact.get("source", "doctor_confirmed"),
            "physician_title": safe_title,
            "opinion": redacted_opinion,
        }

    style_guide = _REWRITE_STYLE_GUIDES[rewrite_style]
    if paragraph_index is not None:
        scope_note = (
            f"本次仅改写第 {paragraph_index} 段（0-based index={paragraph_index}），"
            "仅返回包含该单段的 paragraphs 数组（长度必须为 1），保留其真实 citation_ids，不得编造新事实或体征数值。"
        )
        target_payload: dict[str, Any] = {
            "target_paragraph_index": paragraph_index,
            "target_paragraph": redacted_paragraphs[paragraph_index],
            "surrounding_paragraphs_readonly": [p for p in redacted_paragraphs if p["index"] != paragraph_index],
        }
    else:
        scope_note = "本次执行整篇受控改写，返回完整 paragraphs 数组，保留真实 citation_ids，不得编造新事实或体征数值。"
        target_payload = {"paragraphs": redacted_paragraphs}

    tomorrow_str = (bundle.note_date + timedelta(days=1)).isoformat()
    pack: dict[str, Any] = {
        "note_type": bundle.note_type,
        "note_date": bundle.note_date.isoformat(),
        "tomorrow_date": tomorrow_str,
        "rewrite_style": rewrite_style,
        "style_guide": style_guide,
        "custom_instruction": redacted_custom,
        "hospital_day": bundle.ctx.day,
        "post_op_days": bundle.post_op_days,
        "has_structured_vitals": False,
        "selected_sources": redacted_sources,
        "doctor_supplement": redacted_supp,
        **target_payload,
    }
    if senior_payload is not None:
        pack["verified_senior_round_fact"] = senior_payload
    header = (
        f"[{DAILY_NOTE_SCHEMA_VERSION}|rewrite-{rewrite_style}]\n"
        f"你是一名临床病程改写助手。{scope_note}\n"
        f"改写目标：{style_guide}\n"
        "严格遵守：严禁新增未在 selected_sources 或 doctor_supplement 中出现的体征数值或临床事实；"
        "仅见医嘱不得改写成已输注/已给药/已执行；仅使用 selected_sources 中存在的 citation_ids；仅返回严格 JSON：\n"
        '{"paragraphs": [{"text": "改写后正文", "citation_ids": ["S1"], "needs_verify": false, "verify_reason": ""}]}\n\n'
        "脱敏输入材料：\n"
    )
    prompt = header + json.dumps(pack, ensure_ascii=False, separators=(",", ":"))
    _verify_outbound_privacy(prompt, identities=identities, staff_names=staff_names)
    return prompt


def _build_default_llm_client() -> Any | None:
    try:
        from ..qc_llm_client import SichuanQCLLMClient

        client = SichuanQCLLMClient()
        if not getattr(client, "api_endpoint", None) or not getattr(client, "api_key", None):
            return None
        return client
    except Exception:
        return None


def _extract_llm_response_text(result: Any) -> str:
    if isinstance(result, str):
        return result.strip()
    if not isinstance(result, Mapping):
        return ""
    for key in ("content", "text"):
        if isinstance(result.get(key), str) and result[key].strip():
            return result[key].strip()
    choices = result.get("choices")
    if isinstance(choices, list) and choices:
        first_choice = choices[0]
        if isinstance(first_choice, Mapping):
            msg = first_choice.get("message")
            if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                return msg["content"].strip()
    return ""


async def _invoke_llm_json(
    prompt: str,
    *,
    llm_caller: Callable[..., Any] | Any | None = None,
    timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """受控调用院内模型或注入的 llm_caller，并解析严格 JSON；失败/超时/未配置一律抛明确异常。"""
    if not _DAILY_NOTE_SLOTS.acquire(blocking=False):
        raise DailyNoteBusyError()

    start_ts = monotonic()
    try:
        is_injected = llm_caller is not None
        if llm_caller is None:
            client = await run_in_threadpool(_build_default_llm_client)
            if client is None:
                raise DailyNoteLlmUnavailableError()
            caller = client.generate
            model_name = str(getattr(client, "model", "") or "")
        elif callable(llm_caller):
            caller = llm_caller
            model_name = str(getattr(llm_caller, "model", "injected-llm") or "injected-llm")
        elif hasattr(llm_caller, "generate") and callable(llm_caller.generate):
            caller = llm_caller.generate
            model_name = str(getattr(llm_caller, "model", "injected-client") or "injected-client")
        else:
            raise DailyNoteLlmUnavailableError()

        call_kwargs: dict[str, Any] = {
            "temperature": 0.1,
            "max_completion_tokens": MAX_COMPLETION_TOKENS,
        }
        if not is_injected:
            call_kwargs["enable_thinking"] = False
            call_kwargs["allow_length_retry"] = False
            checker = getattr(caller, "__self__", None)
            if checker is not None and callable(getattr(checker, "supports_strict_json_schema", None)):
                try:
                    if checker.supports_strict_json_schema():
                        call_kwargs["response_format"] = {"type": "json_object"}
                except Exception:
                    pass

        try:
            if inspect.iscoroutinefunction(caller):
                raw_resp = await asyncio.wait_for(caller(prompt, **call_kwargs), timeout=timeout_seconds)
            else:
                maybe_awaitable = await asyncio.wait_for(
                    run_in_threadpool(caller, prompt, **call_kwargs),
                    timeout=timeout_seconds,
                )
                if inspect.isawaitable(maybe_awaitable):
                    raw_resp = await asyncio.wait_for(maybe_awaitable, timeout=timeout_seconds)
                else:
                    raw_resp = maybe_awaitable
        except asyncio.TimeoutError:
            logger.warning("daily_note_llm_timeout timeout_s=%s", timeout_seconds)
            raise DailyNoteLlmFailedError("AI 模型响应超时，请稍后重试。") from None
        except DailyNoteError:
            raise
        except Exception as exc:
            logger.warning("daily_note_llm_call_failed error_type=%s", type(exc).__name__)
            raise DailyNoteLlmFailedError("AI 模型调用失败，请稍后重试。") from None

        if not is_injected and isinstance(raw_resp, Mapping) and raw_resp.get("_mock"):
            raise DailyNoteLlmUnavailableError("院内 AI 模型未配置，已拒绝返回模拟草稿。")

        raw_text = _extract_llm_response_text(raw_resp)
        if not raw_text:
            raise DailyNoteLlmFailedError("AI 模型返回为空，未生成草稿。")

        try:
            parsed = json.loads(unwrap_complete_json_fence(raw_text))
        except Exception:
            logger.warning("daily_note_llm_invalid_json")
            raise DailyNoteLlmFailedError("AI 模型返回非合法 JSON，未生成草稿。") from None

        if not isinstance(parsed, Mapping):
            raise DailyNoteLlmFailedError("AI 模型返回结构异常，未生成草稿。")

        elapsed_ms = round((monotonic() - start_ts) * 1000)
        resolved_model = (
            str(raw_resp.get("model") or model_name)
            if isinstance(raw_resp, Mapping)
            else model_name
        )
        usage = raw_resp.get("usage") if isinstance(raw_resp, Mapping) and isinstance(raw_resp.get("usage"), Mapping) else {}
        model_info: dict[str, Any] = {
            "model": resolved_model,
            "elapsed_ms": elapsed_ms,
            "prompt_version": DAILY_NOTE_PROMPT_VERSION,
            "schema_version": DAILY_NOTE_SCHEMA_VERSION,
        }
        for tok_key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(usage.get(tok_key), int):
                model_info[tok_key] = usage[tok_key]
        return dict(parsed), model_info
    finally:
        _DAILY_NOTE_SLOTS.release()


def _append_verify_reason(paragraph: dict[str, Any], reason: str) -> None:
    paragraph["needs_verify"] = True
    existing = str(paragraph.get("verify_reason") or "").strip()
    if not existing:
        paragraph["verify_reason"] = reason
    elif reason not in existing:
        paragraph["verify_reason"] = f"{existing}；{reason}"


def _normalize_raw_paragraphs(raw_paragraphs: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_paragraphs, list) or not raw_paragraphs:
        raise DailyNoteLlmFailedError("AI 模型未返回有效病程段落。")
    normalized: list[dict[str, Any]] = []
    for item in raw_paragraphs:
        if not isinstance(item, Mapping):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        raw_cids = item.get("citation_ids")
        cids: list[str] = []
        if isinstance(raw_cids, list):
            cids = [str(c).strip() for c in raw_cids if str(c or "").strip()]
        normalized.append(
            {
                "text": text,
                "citation_ids": cids,
                "needs_verify": bool(item.get("needs_verify", False)),
                "verify_reason": str(item.get("verify_reason") or "").strip(),
            }
        )
    if not normalized:
        raise DailyNoteLlmFailedError("AI 模型返回段落内容为空。")
    return normalized


def _normalize_extracted_plans(
    raw_plans: Any,
    *,
    note_date: date,
    max_horizon_days: int = _MAX_PLAN_HORIZON_DAYS,
) -> list[dict[str, Any]]:
    if not isinstance(raw_plans, list):
        return []
    max_allowed_date = note_date + timedelta(days=max_horizon_days)
    tomorrow_date = note_date + timedelta(days=1)
    plans: list[dict[str, Any]] = []
    seen_norm: set[str] = set()
    for item in raw_plans:
        if not isinstance(item, Mapping):
            continue
        content = " ".join(str(item.get("content") or item.get("text") or "").split()).strip()
        if not content:
            continue
        norm_key = re.sub(r"[\s，,。；;：:]+", "", content)
        if norm_key in seen_norm:
            continue
        seen_norm.add(norm_key)
        category = str(item.get("category") or "review").strip().lower()
        if category not in _VALID_PLAN_CATEGORIES:
            category = "review"
        fallback_due = note_date if _TODAY_PLAN_CUE_RE.search(content) else tomorrow_date
        raw_due = str(item.get("suggested_due_date") or item.get("suggested_due") or "").strip()
        due_date = fallback_due
        if raw_due:
            try:
                parsed_due = date.fromisoformat(raw_due[:10])
                if note_date <= parsed_due <= max_allowed_date:
                    due_date = parsed_due
            except ValueError:
                due_date = fallback_due
        plans.append(
            {
                "content": content[:500],
                "category": category,
                "suggested_due_date": due_date.isoformat(),
            }
        )
    return plans[:12]


def run_five_layer_quality_checks(
    *,
    paragraphs: Sequence[Mapping[str, Any]],
    allowed_source_ids: Sequence[str],
    catalog_by_id: Mapping[str, DailyNoteSourceItem],
    yesterday_course_text: str,
    doctor_supplement: str,
    senior_opinion: str = "",
    note_date: date,
    hospital_day: int | None = None,
    post_op_days: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """5 重确定性后置安全巡检（程序强校验，绝不信任模型自称）：

    1. 引用验真：剔除不在医生勾选集合内的非法 citation_ids；
    2. 医嘱≠执行：仅引用医嘱类取材却出现“已输注/已给药/已静滴完成/已执行”等字样，自动标 needs_verify=True 与 order_execution_warnings；
    3. 防机械复制：调用 copy_content_similarity.compare_text_segments(yesterday_course_text, draft_text)，
       full >= 0.65 或 coverage >= 0.65 时标 copy_warning=True；
    4. 过期相对日期与术后天数巡检：检测错误术后天数、错误住院天数、沿用昨日“明日/术后第K天”及日期矛盾，填入 relative_date_warnings；
    5. 防编造体征巡检：若取材与医生补充均无体温/血压/脉搏/呼吸/血氧数值，草稿却出现模板体征数值，填入 fabricated_vitals_warnings 并标黄。
    """
    allowed_set = set(allowed_source_ids)
    checked_paragraphs: list[dict[str, Any]] = []
    invalid_citations_removed: list[str] = []
    order_execution_warnings: list[str] = []
    relative_date_warnings: list[str] = []
    fabricated_vitals_warnings: list[str] = []

    # 构造当日已勾选证据语料（用于防编造体征核对：严格排除昨日病程、计划摘录、诊断背景与一切早于 note_date 或日期不明的历史取材）
    _NON_TODAY_VITAL_CATEGORIES = frozenset({"yesterday_course", "plan", "diagnosis"})
    evidence_chunks = [str(doctor_supplement or ""), str(senior_opinion or "")]
    for sid in allowed_source_ids:
        item = catalog_by_id.get(sid)
        if item is None or item.category in _NON_TODAY_VITAL_CATEGORIES:
            continue
        ev_dt = parse_time(item.event_time)
        if ev_dt is None or ev_dt.date() != note_date:
            continue
        evidence_chunks.append(item.raw_text)
        evidence_chunks.append(item.summary)
    evidence_corpus = "\n".join(evidence_chunks)
    evidence_has_vital: dict[str, bool] = {
        vital_key: bool(pattern.search(evidence_corpus))
        for vital_key, _label, pattern in _VITAL_PATTERNS
    }

    # 从昨日病程提取历史“明日…”与“术后第N天”用于过期相对日期巡检
    yesterday_tomorrow_phrases = {
        re.sub(r"\s+", "", m.group(0))
        for m in _TOMORROW_ACTION_RE.finditer(yesterday_course_text or "")
    }
    yesterday_post_op_days: set[int] = set()
    for m in _POST_OP_DAY_RE.finditer(yesterday_course_text or ""):
        if m.group("same"):
            yesterday_post_op_days.add(0)
        else:
            parsed_num = _parse_cn_or_arabic_int(m.group("num") or "")
            if parsed_num is not None:
                yesterday_post_op_days.add(parsed_num)
    supplement_norm = re.sub(r"\s+", "", f"{doctor_supplement or ''} {senior_opinion or ''}")
    yesterday_date = note_date - timedelta(days=1)

    cited_source_ids_ordered: list[str] = []

    for idx, raw_para in enumerate(paragraphs):
        para = {
            "text": str(raw_para.get("text") or "").strip(),
            "citation_ids": [],
            "needs_verify": bool(raw_para.get("needs_verify", False)),
            "verify_reason": str(raw_para.get("verify_reason") or "").strip(),
        }

        # --- 巡检 1：引用验真（剔除未勾选或不存在的非法 citation_ids）---
        valid_cids: list[str] = []
        for cid in raw_para.get("citation_ids") or ():
            clean_cid = str(cid or "").strip()
            if not clean_cid:
                continue
            if clean_cid in allowed_set and clean_cid in catalog_by_id:
                if clean_cid not in valid_cids:
                    valid_cids.append(clean_cid)
                if clean_cid not in cited_source_ids_ordered:
                    cited_source_ids_ordered.append(clean_cid)
            else:
                if clean_cid not in invalid_citations_removed:
                    invalid_citations_removed.append(clean_cid)
        para["citation_ids"] = valid_cids

        text = para["text"]

        # --- 巡检 2：医嘱≠执行（仅护理/执行记录可作为给药执行证明，检验/检查/危急值/会诊均不可豁免）---
        if valid_cids:
            has_order = any(catalog_by_id[cid].is_order_only for cid in valid_cids)
            has_execution_proof = any(
                catalog_by_id[cid].table in _EXECUTION_PROOF_TABLES
                for cid in valid_cids
            )
            if has_order and not has_execution_proof:
                exec_match = _ORDER_EXECUTION_CLAIM_RE.search(text)
                if exec_match:
                    phrase = exec_match.group(0)
                    msg = f"第 {idx + 1} 段仅见医嘱开立（无护理执行记录）却出现“{phrase}”，开立医嘱不代表已执行，实际给药以护理执行记录为准。"
                    order_execution_warnings.append(msg)
                    _append_verify_reason(para, f"仅见开立医嘱却出现“{phrase}”，请核实护理执行记录")

        # --- 巡检 4：过期相对日期与术后天数巡检 ---
        # 4a) 术后天数核对
        for m in _POST_OP_DAY_RE.finditer(text):
            matched_str = m.group(0)
            mentioned_op = 0 if m.group("same") else _parse_cn_or_arabic_int(m.group("num") or "")
            if mentioned_op is None:
                continue
            if post_op_days is not None and mentioned_op != post_op_days:
                expected_label = "术后当日" if post_op_days == 0 else f"术后第{post_op_days}天"
                msg = f"第 {idx + 1} 段提及“{matched_str}”，与系统计算当前“{expected_label}”不符，请核实是否沿用昨日表述。"
                relative_date_warnings.append(msg)
                _append_verify_reason(para, f"术后天数与当前{expected_label}不符，请核实")
            elif post_op_days is None and mentioned_op in yesterday_post_op_days and matched_str not in supplement_norm:
                msg = f"第 {idx + 1} 段沿用昨日病程中的“{matched_str}”，请核对今日实际术后天数。"
                relative_date_warnings.append(msg)
                _append_verify_reason(para, f"疑似沿用昨日“{matched_str}”，请核对今日术后天数")

        # 4b) 住院天数核对
        if hospital_day is not None:
            for m in _HOSPITAL_DAY_RE.finditer(text):
                prefix_window = text[max(0, m.start() - 6) : m.start()]
                if _PAST_CONTEXT_RE.search(prefix_window):
                    continue
                mentioned_day = _parse_cn_or_arabic_int(m.group("num") or "")
                if mentioned_day is not None and mentioned_day != hospital_day:
                    if m.group("prefix") or mentioned_day == hospital_day - 1:
                        matched_str = m.group(0)
                        msg = f"第 {idx + 1} 段提及“{matched_str}”，与当前住院第{hospital_day}天不符，请核对。"
                        relative_date_warnings.append(msg)
                        _append_verify_reason(para, f"住院天数与当前住院第{hospital_day}天不符")

        # 4c) 沿用昨日病程中的“明日…”计划表述
        if yesterday_tomorrow_phrases:
            for m in _TOMORROW_ACTION_RE.finditer(text):
                compact_phrase = re.sub(r"\s+", "", m.group(0))
                if compact_phrase in yesterday_tomorrow_phrases and compact_phrase not in supplement_norm:
                    msg = f"第 {idx + 1} 段疑似沿用昨日病程的相对日期表述“{m.group(0)}”，请确认是否为今日应执行事项。"
                    relative_date_warnings.append(msg)
                    _append_verify_reason(para, f"疑似沿用昨日相对日期“{m.group(0)}”，请核对")

        # 4d) 显式日期与“今日/昨日”冲突或“拟昨日…”矛盾
        if bad_past := _CONTRADICTORY_PAST_PLAN_RE.search(text):
            msg = f"第 {idx + 1} 段出现冲突相对日期表述“{bad_past.group(0)}”，请核对时间词。"
            relative_date_warnings.append(msg)
            _append_verify_reason(para, f"存在冲突相对日期“{bad_past.group(0)}”")

        for sent in re.split(r"[。；;\n]+", text):
            if not sent.strip():
                continue
            mentioned_dates: list[date] = []
            for dm in _EXPLICIT_YMD_RE.finditer(sent):
                try:
                    mentioned_dates.append(date(int(dm.group("y")), int(dm.group("m")), int(dm.group("d"))))
                except ValueError:
                    continue
            if not mentioned_dates:
                for dm in _EXPLICIT_MD_RE.finditer(sent):
                    try:
                        mentioned_dates.append(date(note_date.year, int(dm.group("m")), int(dm.group("d"))))
                    except ValueError:
                        continue
            for md in mentioned_dates:
                if md == yesterday_date and re.search(r"今日|今天|今晨", sent) and not re.search(r"昨日|昨天", sent):
                    msg = f"第 {idx + 1} 段同句出现昨日日期 {md.isoformat()} 与“今日/今晨”，疑似相对日期冲突。"
                    relative_date_warnings.append(msg)
                    _append_verify_reason(para, f"日期 {md.isoformat()} 与“今日”冲突")
                elif md == note_date and re.search(r"昨日|昨天", sent) and not re.search(r"今日|今天", sent):
                    msg = f"第 {idx + 1} 段同句出现今日日期 {md.isoformat()} 与“昨日”，疑似相对日期冲突。"
                    relative_date_warnings.append(msg)
                    _append_verify_reason(para, f"日期 {md.isoformat()} 与“昨日”冲突")

        # --- 巡检 5：防编造生命体征 ---
        for vital_key, vital_label, vital_re in _VITAL_PATTERNS:
            if evidence_has_vital.get(vital_key, False):
                continue
            for vm in vital_re.finditer(text):
                matched_vital = vm.group(0).strip()
                msg = f"第 {idx + 1} 段出现{vital_label}数值“{matched_vital}”，但勾选取材与医生补充中均未提供{vital_label}记录，疑似编造模板体征，请核实或删除。"
                fabricated_vitals_warnings.append(msg)
                _append_verify_reason(para, f"疑似无依据编造{vital_label}（{matched_vital}），请核实")

        checked_paragraphs.append(para)

    # --- 巡检 3：防机械复制昨日病程 ---
    draft_text = "\n".join(p["text"] for p in checked_paragraphs)
    if (yesterday_course_text or "").strip() and draft_text.strip():
        sim = compare_text_segments(yesterday_course_text, draft_text)
        copy_similarity_ratio = sim.full_similarity_ratio
        copy_sentence_coverage = max(
            sim.source_to_target_sentence_coverage,
            sim.target_to_source_sentence_coverage,
        )
        copy_warning = (
            copy_similarity_ratio >= COPY_SIMILARITY_THRESHOLD
            or copy_sentence_coverage >= COPY_SIMILARITY_THRESHOLD
        )
    else:
        copy_similarity_ratio = 0.0
        copy_sentence_coverage = 0.0
        copy_warning = False

    citations: list[dict[str, Any]] = []
    for sid in cited_source_ids_ordered:
        item = catalog_by_id.get(sid)
        if item is not None:
            citations.append(item.to_public_dict())

    quality_checks: dict[str, Any] = {
        "passed": (
            not copy_warning
            and not order_execution_warnings
            and not relative_date_warnings
            and not fabricated_vitals_warnings
        ),
        "invalid_citations_removed": invalid_citations_removed,
        "order_execution_warnings": order_execution_warnings,
        "copy_similarity_ratio": copy_similarity_ratio,
        "copy_sentence_coverage": copy_sentence_coverage,
        "copy_warning": copy_warning,
        "copy_threshold": COPY_SIMILARITY_THRESHOLD,
        "relative_date_warnings": relative_date_warnings,
        "fabricated_vitals_warnings": fabricated_vitals_warnings,
    }
    return checked_paragraphs, citations, quality_checks


def _default_draft_title(note_date: date, note_type: DailyNoteType, verified_senior_fact: Mapping[str, Any] | None) -> str:
    if note_type == "senior_round":
        title_role = ""
        if verified_senior_fact:
            title_role = str(verified_senior_fact.get("physician_title") or "").strip()
        label = f"{title_role}查房记录" if title_role and "查房" not in title_role else "上级医师查房记录"
        return f"{note_date.isoformat()} {label}"
    return f"{note_date.isoformat()} 日常病程记录"


def _resolve_verified_senior_fact(
    bundle: _PreparedContextBundle,
    *,
    senior_doctor_name: str = "",
    senior_doctor_title: str = "",
    senior_doctor_opinion: str = "",
    existing_senior_round_fact: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """统一上级医师查房前置硬门禁（generate 与 rewrite 共用），缺失真实事实时抛 422 绝不调用 LLM。"""
    if bundle.note_type != "senior_round":
        return None

    clean_senior_name = str(senior_doctor_name or "").strip()
    clean_senior_title = str(senior_doctor_title or "").strip()
    clean_senior_opinion = str(senior_doctor_opinion or "").strip()

    if bundle.senior_round_availability.get("found"):
        return {
            "source": "cdm",
            "source_table": bundle.senior_round_availability.get("source_table", ""),
            "document_id": bundle.senior_round_availability.get("document_id", ""),
            "physician_name": bundle.senior_round_availability.get("physician_name") or clean_senior_name,
            "physician_title": bundle.senior_round_availability.get("physician_title") or clean_senior_title or "上级医师",
            "opinion": clean_senior_opinion
            or str(
                bundle.senior_round_availability.get("full_body")
                or bundle.senior_round_availability.get("excerpt")
                or ""
            ),
            "record_time": bundle.senior_round_availability.get("record_time", ""),
        }

    if clean_senior_name and clean_senior_opinion:
        return {
            "source": "doctor_confirmed",
            "physician_name": clean_senior_name,
            "physician_title": clean_senior_title or "上级医师",
            "opinion": clean_senior_opinion,
            "record_time": stamp(bundle.now_dt),
        }

    if isinstance(existing_senior_round_fact, Mapping):
        ex_name = clean_senior_name or str(existing_senior_round_fact.get("physician_name") or "").strip()
        ex_opinion = clean_senior_opinion or str(existing_senior_round_fact.get("opinion") or "").strip()
        ex_title = clean_senior_title or str(existing_senior_round_fact.get("physician_title") or "").strip() or "上级医师"
        ex_source = str(existing_senior_round_fact.get("source") or "doctor_confirmed").strip()
        if ex_name and ex_opinion and ex_source in {"cdm", "doctor_confirmed"}:
            return {
                "source": ex_source,
                "physician_name": ex_name,
                "physician_title": ex_title,
                "opinion": ex_opinion,
                "record_time": str(existing_senior_round_fact.get("record_time") or stamp(bundle.now_dt)),
            }

    raise SeniorRoundFactRequiredError()


def _collect_outbound_staff_names(
    bundle: _PreparedContextBundle,
    *,
    senior_doctor_name: str = "",
    senior_doctor_title: str = "",
    verified_senior_fact: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    extra_names = _extract_person_names_from_clinician_input(
        senior_doctor_name,
        senior_doctor_title,
        str(verified_senior_fact.get("physician_name") or "") if verified_senior_fact else "",
        str(verified_senior_fact.get("physician_title") or "") if verified_senior_fact else "",
    )
    return tuple(dict.fromkeys((*bundle.staff_names, *extra_names)))


async def generate_daily_note(
    case: Case,
    *,
    note_type: DailyNoteType = "daily_course",
    selected_source_ids: Sequence[str] | None = None,
    doctor_supplement: str = "",
    senior_doctor_name: str = "",
    senior_doctor_title: str = "",
    senior_doctor_opinion: str = "",
    note_date: date | None = None,
    window: Window = "round",
    ctx: BriefContext | None = None,
    rows: Mapping[str, Sequence[Row]] | None = None,
    now: datetime | None = None,
    llm_caller: Callable[..., Any] | Any | None = None,
    timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
    extra_identities: Sequence[str] = (),
    extra_patient_names: Sequence[str] = (),
    extra_staff_names: Sequence[str] = (),
) -> dict[str, Any]:
    """步骤 2：前置硬门禁 + 勾选取材物理隔离 + 隐私脱敏 + LLM 起草 + 5 重确定性巡检。"""
    bundle = _prepare_bundle(
        case,
        note_type=note_type,
        note_date=note_date,
        window=window,
        ctx=ctx,
        rows=rows,
        now=now,
        extra_identities=extra_identities,
        extra_patient_names=extra_patient_names,
        extra_staff_names=extra_staff_names,
    )

    # 1) 上级医师查房前置硬门禁（未过门禁绝不调用 LLM）
    verified_senior_fact = _resolve_verified_senior_fact(
        bundle,
        senior_doctor_name=senior_doctor_name,
        senior_doctor_title=senior_doctor_title,
        senior_doctor_opinion=senior_doctor_opinion,
    )

    # 2) 取材物理隔离：仅保留医生勾选的 selected_source_ids
    if selected_source_ids is None:
        effective_ids = [item.source_id for item in bundle.catalog_items if item.selected_by_default]
    else:
        effective_ids = list(
            dict.fromkeys(
                str(sid).strip()
                for sid in selected_source_ids
                if str(sid or "").strip() in bundle.catalog_by_id
            )
        )
    selected_items = [bundle.catalog_by_id[sid] for sid in effective_ids]

    clean_supplement = str(doctor_supplement or "").strip()
    if not selected_items and not clean_supplement and verified_senior_fact is None:
        raise DailyNoteValidationError("请至少勾选 1 条病历取材或填写今日医生补充后再生成。")

    # 将本次填报或核验到的上级医师姓名/复合职称拆出人名加入出站医护脱敏列表，避免真实医师姓名外泄到模型请求
    outbound_staff = _collect_outbound_staff_names(
        bundle,
        senior_doctor_name=senior_doctor_name,
        senior_doctor_title=senior_doctor_title,
        verified_senior_fact=verified_senior_fact,
    )

    # 3) 先全文脱敏再截取 + 出站隐私硬门禁
    prompt = _build_generate_prompt(
        bundle=bundle,
        selected_items=selected_items,
        doctor_supplement=clean_supplement,
        verified_senior_fact=verified_senior_fact,
        identities=bundle.identities,
        patient_names=bundle.patient_names,
        staff_names=outbound_staff,
    )

    # 4) 受控调用 LLM + 严格 JSON 解析
    parsed, model_info = await _invoke_llm_json(
        prompt,
        llm_caller=llm_caller,
        timeout_seconds=timeout_seconds,
    )
    raw_paragraphs = _normalize_raw_paragraphs(parsed.get("paragraphs"))
    extracted_plans = _normalize_extracted_plans(
        parsed.get("extracted_plans"),
        note_date=bundle.note_date,
    )

    # 5) 5 重确定性后置巡检
    checked_paragraphs, citations, quality_checks = run_five_layer_quality_checks(
        paragraphs=raw_paragraphs,
        allowed_source_ids=effective_ids,
        catalog_by_id=bundle.catalog_by_id,
        yesterday_course_text=bundle.yesterday_course_text,
        doctor_supplement=clean_supplement,
        senior_opinion=str(verified_senior_fact.get("opinion") or "") if verified_senior_fact else "",
        note_date=bundle.note_date,
        hospital_day=bundle.ctx.day,
        post_op_days=bundle.post_op_days,
    )

    raw_title = str(parsed.get("title") or "").strip()
    title = raw_title[:100] if raw_title else _default_draft_title(bundle.note_date, bundle.note_type, verified_senior_fact)
    draft_text = "\n".join(p["text"] for p in checked_paragraphs)

    return {
        "schema_version": DAILY_NOTE_SCHEMA_VERSION,
        "case": {
            "institute_id": case[0],
            "patient_id": case[1],
            "visit_id": case[2],
        },
        "note_type": bundle.note_type,
        "note_date": bundle.note_date.isoformat(),
        "title": title,
        "draft_title": title,
        "draft_text": draft_text,
        "doctor_supplement": clean_supplement,
        "paragraphs": checked_paragraphs,
        "citations": citations,
        "selected_source_ids": effective_ids,
        "extracted_plans": extracted_plans,
        "quality_checks": quality_checks,
        "senior_round_fact": (
            {k: v for k, v in verified_senior_fact.items() if k != "full_body"}
            if verified_senior_fact is not None
            else None
        ),
        "has_structured_vitals": False,
        "model_info": model_info,
        "generated_at": stamp(bundle.now_dt),
    }


async def rewrite_daily_note(
    case: Case,
    *,
    note_type: DailyNoteType = "daily_course",
    paragraphs: Sequence[Mapping[str, Any]],
    rewrite_style: RewriteStyle = "concise",
    paragraph_index: int | None = None,
    custom_instruction: str = "",
    selected_source_ids: Sequence[str] | None = None,
    doctor_supplement: str = "",
    senior_doctor_name: str = "",
    senior_doctor_title: str = "",
    senior_doctor_opinion: str = "",
    existing_senior_round_fact: Mapping[str, Any] | None = None,
    title: str = "",
    extracted_plans: Sequence[Mapping[str, Any]] = (),
    note_date: date | None = None,
    window: Window = "round",
    ctx: BriefContext | None = None,
    rows: Mapping[str, Sequence[Row]] | None = None,
    now: datetime | None = None,
    llm_caller: Callable[..., Any] | Any | None = None,
    timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
    extra_identities: Sequence[str] = (),
    extra_patient_names: Sequence[str] = (),
    extra_staff_names: Sequence[str] = (),
) -> dict[str, Any]:
    """受控局部（按 paragraph_index）或整篇改写：执行与 generate 同等的上级查房门禁、隐私脱敏与 5 重巡检。"""
    if rewrite_style not in _VALID_REWRITE_STYLES:
        raise DailyNoteValidationError(f"不支持的改写类型：{rewrite_style}")
    clean_custom = str(custom_instruction or "").strip()
    if rewrite_style == "custom" and not clean_custom:
        raise DailyNoteValidationError("自定义改写必须提供改写指令。")

    normalized_input: list[dict[str, Any]] = [
        {
            "text": str(p.get("text") or "").strip(),
            "citation_ids": [str(c).strip() for c in (p.get("citation_ids") or ()) if str(c or "").strip()],
            "needs_verify": bool(p.get("needs_verify", False)),
            "verify_reason": str(p.get("verify_reason") or "").strip(),
        }
        for p in paragraphs
        if isinstance(p, Mapping) and str(p.get("text") or "").strip()
    ]
    if not normalized_input:
        raise DailyNoteValidationError("当前草稿无可改写段落。")

    if paragraph_index is not None and not (0 <= paragraph_index < len(normalized_input)):
        raise DailyNoteValidationError(f"目标段落索引越界：{paragraph_index}")

    bundle = _prepare_bundle(
        case,
        note_type=note_type,
        note_date=note_date,
        window=window,
        ctx=ctx,
        rows=rows,
        now=now,
        extra_identities=extra_identities,
        extra_patient_names=extra_patient_names,
        extra_staff_names=extra_staff_names,
    )

    # 上级医师查房同等前置硬门禁（严禁借 rewrite 绕过 422）
    verified_senior_fact = _resolve_verified_senior_fact(
        bundle,
        senior_doctor_name=senior_doctor_name,
        senior_doctor_title=senior_doctor_title,
        senior_doctor_opinion=senior_doctor_opinion,
        existing_senior_round_fact=existing_senior_round_fact,
    )

    if selected_source_ids is None:
        effective_ids = [item.source_id for item in bundle.catalog_items if item.selected_by_default]
    else:
        effective_ids = list(
            dict.fromkeys(
                str(sid).strip()
                for sid in selected_source_ids
                if str(sid or "").strip() in bundle.catalog_by_id
            )
        )
    selected_items = [bundle.catalog_by_id[sid] for sid in effective_ids]

    clean_supplement = str(doctor_supplement or "").strip()
    outbound_staff = _collect_outbound_staff_names(
        bundle,
        senior_doctor_name=senior_doctor_name,
        senior_doctor_title=senior_doctor_title,
        verified_senior_fact=verified_senior_fact,
    )
    prompt = _build_rewrite_prompt(
        bundle=bundle,
        selected_items=selected_items,
        paragraphs=normalized_input,
        rewrite_style=rewrite_style,
        paragraph_index=paragraph_index,
        custom_instruction=clean_custom,
        doctor_supplement=clean_supplement,
        verified_senior_fact=verified_senior_fact,
        identities=bundle.identities,
        patient_names=bundle.patient_names,
        staff_names=outbound_staff,
    )

    parsed, model_info = await _invoke_llm_json(
        prompt,
        llm_caller=llm_caller,
        timeout_seconds=timeout_seconds,
    )
    rewritten_raw = _normalize_raw_paragraphs(parsed.get("paragraphs"))

    # 局部改写：严格只替换目标段落，其余段落原文与溯源 100% 保留
    if paragraph_index is not None:
        merged_paragraphs = [dict(p) for p in normalized_input]
        target_new = rewritten_raw[0]
        if not target_new["citation_ids"]:
            target_new["citation_ids"] = [
                cid for cid in normalized_input[paragraph_index]["citation_ids"] if cid in set(effective_ids)
            ]
        merged_paragraphs[paragraph_index] = target_new
    else:
        merged_paragraphs = rewritten_raw

    effective_senior_opinion = (
        str(verified_senior_fact.get("opinion") or "").strip()
        if verified_senior_fact is not None
        else str(senior_doctor_opinion or "").strip()
    )
    checked_paragraphs, citations, quality_checks = run_five_layer_quality_checks(
        paragraphs=merged_paragraphs,
        allowed_source_ids=effective_ids,
        catalog_by_id=bundle.catalog_by_id,
        yesterday_course_text=bundle.yesterday_course_text,
        doctor_supplement=clean_supplement,
        senior_opinion=effective_senior_opinion,
        note_date=bundle.note_date,
        hospital_day=bundle.ctx.day,
        post_op_days=bundle.post_op_days,
    )

    if paragraph_index is not None:
        for idx, orig in enumerate(normalized_input):
            if idx != paragraph_index:
                checked_paragraphs[idx]["text"] = orig["text"]

    resolved_title = str(title or "").strip() or _default_draft_title(bundle.note_date, bundle.note_type, verified_senior_fact)
    draft_text = "\n".join(p["text"] for p in checked_paragraphs)
    normalized_plans = (
        _normalize_extracted_plans(parsed.get("extracted_plans"), note_date=bundle.note_date)
        if isinstance(parsed.get("extracted_plans"), list)
        else _normalize_extracted_plans(list(extracted_plans), note_date=bundle.note_date)
    )

    return {
        "schema_version": DAILY_NOTE_SCHEMA_VERSION,
        "case": {
            "institute_id": case[0],
            "patient_id": case[1],
            "visit_id": case[2],
        },
        "note_type": bundle.note_type,
        "note_date": bundle.note_date.isoformat(),
        "title": resolved_title,
        "draft_title": resolved_title,
        "draft_text": draft_text,
        "doctor_supplement": clean_supplement,
        "paragraphs": checked_paragraphs,
        "citations": citations,
        "selected_source_ids": effective_ids,
        "extracted_plans": normalized_plans,
        "quality_checks": quality_checks,
        "senior_round_fact": (
            {k: v for k, v in verified_senior_fact.items() if k != "full_body"}
            if verified_senior_fact is not None
            else None
        ),
        "rewrite_meta": {
            "style": rewrite_style,
            "paragraph_index": paragraph_index,
        },
        "has_structured_vitals": False,
        "model_info": {**model_info, "rewritten": True, "mode": rewrite_style},
        "generated_at": stamp(bundle.now_dt),
    }
