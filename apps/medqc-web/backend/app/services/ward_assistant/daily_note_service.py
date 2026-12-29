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
import hashlib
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
    r"已(?:完成)?(?:静脉)?输注(?:完成|完毕)?|已(?:完成)?给药(?:完成|完毕)?|已(?:完成)?静滴(?:完成|完毕)?|"
    r"已静推(?:完成|完毕)?|已静脉滴注(?:完成|完毕)?|"
    r"已完成用药|已执行(?:给药|输注|医嘱|完毕|完成)?|已口服(?:完成|完毕)?|已注射(?:完成|完毕)?|"
    r"已肌注(?:完成|完毕)?|已输入(?:完成|完毕)?|"
    r"输注(?:完成|完毕)|给药(?:完成|完毕)|静滴(?:完成|完毕)|用药(?:完成|完毕)"
)
_NURSING_EXECUTION_NEGATION_RE = re.compile(r"(?:未|尚未|暂未|拟|计划|准备|待|暂停|拒绝)\s*$")
_NURSING_DRUG_NEGATION_RE = re.compile(
    r"(?:未给药|未执行|未用|未使用|未输注|未静滴|未滴注|未注射|未口服|未完成|未毕|"
    r"尚未|暂未|暂缓|暂停|停用|停药|停止|中止|中断|拒绝|拒用|取消|作废|"
    r"拟(?:予|用|行|静滴|滴注|输注|给药|注射|口服)|计划(?:予|用|行|静滴|输注|给药)|"
    r"准备(?:予|用|行|静滴|输注|给药)|待(?:用|给药|执行|静滴|输注))"
)
_NURSING_INTERRUPTION_RE = re.compile(r"(?:暂停|中止|中断|停止|未完成|未毕|拔针停止|改用他药)")
_NURSING_COMPLETION_CUE_RE = re.compile(r"(?:完成|完毕|结束|输毕|滴毕|静滴毕|输注毕|用完|用毕|输完|滴完)")
_NURSING_CONTINUATION_NOISE_RE = re.compile(
    r"(?:已遵医嘱|遵医嘱|按医嘱|静脉滴注|静脉输注|静脉推注|静滴|静推|滴注|输注|输液|推注|"
    r"给药|用药|口服|肌注|皮下注射|注射|泵入|输入|执行|已经|已|完成|完毕|结束|输毕|滴毕|"
    r"静滴毕|输注毕|顺利|正常|无明显不适|无不适|无不良反应|未见不良反应|患者|病人|耐受良好|"
    r"穿刺点无渗液|局部无红肿|按时|继续|予|给予|行|毕|后|时|的)"
)
_NURSING_ROUTE_CUE_RE = re.compile(
    r"(?:静脉滴注|静脉输注|静脉推注|静滴|静推|滴注|输注|输液|推注|给药|用药|口服|肌注|皮下注射|注射|泵入|输入|予|给予)"
)
_VALID_MED_EXECUTION_STATUSES = frozenset(
    {"ordered", "started", "in_progress", "paused", "interrupted", "not_executed", "completed"}
)
_NURSING_EXECUTION_EVIDENCE_RE = re.compile(
    r"已(?:遵医嘱|按医嘱)?(?:完成)?(?:予|给予|行)?(?:静脉)?(?:滴注|输注|输液|静滴|静推|推注|给药|用药|口服|注射|肌注|皮下注射|泵入|输入|执行)|"
    r"(?:静脉滴注|静脉输注|静滴|静推|输注|给药|用药|口服|肌注|注射|泵入)[^。；;\n]{0,36}(?:完成|完毕|结束|已执行)|"
    r"(?:给药执行|执行给药|输液完毕|输注完毕|静滴完毕|给药完毕|用药完毕)"
)
_DRUG_STOP_WORDS_RE = re.compile(
    r"(?:患者|病人|今日|今晨|今早|上午|下午|中午|傍晚|夜间|晚间|晨间|凌晨|昨晚|昨夜|目前|当前|现|遵医嘱|按医嘱|医嘱|已|已经|开始|完成|完毕|结束|"
    r"继续|按时|顺利|正常|耐受良好|无明显不适|无不适|无不良反应|未见不良反应|观察|治疗|用药|给药|"
    r"静脉滴注|静脉输注|静脉推注|静滴|静推|输注|输液|口服|注射|肌注|皮下注射|泵入|输入|执行|"
    r"开立|新开|予|给予|行|经|后|时|中|的|及|并|与|等)"
)
_DRUG_FORM_PREFIX_RE = re.compile(r"^(?:注射用|静滴用|口服|复方|医用)")
_DRUG_FORM_SUFFIX_RE = re.compile(r"(?:氯化钠注射液|葡萄糖注射液|注射液|粉针剂|粉针|分散片|缓释片|肠溶片|胶囊|颗粒|片)$")
_COLLECTIVE_CLAIM_CUE_RE = re.compile(r"(?:均|皆|都|全部|一并|分别|共同|两种|两药|上述|前述)")
_PURE_TIME_LEAD_IN_STOP_RE = re.compile(
    r"(?:患者|病人|今日|今天|今晨|今早|上午|下午|中午|傍晚|夜间|晚间|晨间|凌晨|昨晚|昨夜|当日|当天|目前|当前|现|于|约|大约|在)"
)
_NON_MEDICATION_CLAUSE_RE = re.compile(
    r"(?:体温|血压|心率|脉搏|呼吸|血氧|SpO2|生命体征|神志|神清|精神|查体|查房|主诉|自觉|症状|"
    r"无明显不适|无不适|无不良反应|未见不良反应|耐受良好|状态|平稳|稳定|好转|缓解|减轻|改善|尚可|无特殊|未见异常|正常|"
    r"切口|伤口|引流|排气|排便|二便|饮食|食欲|睡眠|腹痛|腹胀|发热|咳嗽|咳痰|胸闷|气促|疼痛|恶心|呕吐|"
    r"一般情况|病情|复查|检验|检查|化验|CT|MRI|彩超|超声|心电图|病理|会诊|手术|术后|拆线|换药|出院|转科)"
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
_PLAN_RELATIVE_DATE_RE = re.compile(
    r"(?P<weeks>\d+|[一二两三四五六七八九十]{1,3})\s*(?:个)?(?:周|星期|礼拜)(?:后|之后|以后)|"
    r"(?P<days>\d+|[一二两三四五六七八九十]{1,3})\s*[天日](?:后|之后|以后)|"
    r"(?P<d3>大后天|大后日)|"
    r"(?P<d2>后天|后日)|"
    r"(?P<d1>明日|明天|明晨|明早|次日)|"
    r"(?P<d0>今日|今天|今晚|今晨|今夜|当天|当日|即刻|立即)"
)
_MAX_PLAN_HORIZON_DAYS = 30

# 5 项体征数值与单位结构化检测正则（防无依据编造或篡改体征数值）
_VITAL_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "temperature",
        "体温",
        re.compile(
            r"体温\s*[:：=]?\s*(?P<val1>\d{2}(?:\.\d{1,2})?)\s*(?P<unit1>℃|°C|度|℉|°F)?|"
            r"(?<![A-Za-z])T\s*[:：=]?\s*(?P<val2>\d{2}(?:\.\d{1,2})?)\s*(?P<unit2>℃|°C|度|℉|°F)|"
            r"(?<!\d)(?P<val3>(?:3[5-9]|4[0-2])(?:\.\d{1,2})?)\s*(?P<unit3>℃|°C|℉|°F)",
            re.IGNORECASE,
        ),
    ),
    (
        "blood_pressure",
        "血压",
        re.compile(
            r"(?:血压|(?<![A-Za-z])BP)\s*[:：=]?\s*(?P<sys1>\d{2,3}(?:\.\d{1,2})?)\s*/\s*(?P<dia1>\d{2,3}(?:\.\d{1,2})?)\s*(?P<unit1>mmHg|kPa)?|"
            r"(?<!\d)(?P<sys2>\d{2,3}(?:\.\d{1,2})?)\s*/\s*(?P<dia2>\d{2,3}(?:\.\d{1,2})?)\s*(?P<unit2>mmHg|kPa)",
            re.IGNORECASE,
        ),
    ),
    (
        "pulse_hr",
        "脉搏/心率",
        re.compile(
            r"(?:脉搏|心率|(?<![A-Za-z])(?:HR|P))\s*[:：=]?\s*(?P<val>\d{2,3})\s*(?P<unit>次/分|次／分|bpm|/min)",
            re.IGNORECASE,
        ),
    ),
    (
        "respiration",
        "呼吸",
        re.compile(
            r"(?:呼吸|(?<![A-Za-z])(?:RR|R))\s*[:：=]?\s*(?P<val>\d{1,2})\s*(?P<unit>次/分|次／分|/min)",
            re.IGNORECASE,
        ),
    ),
    (
        "spo2",
        "血氧饱和度",
        re.compile(
            r"(?:血氧(?:饱和度)?|指脉氧|(?<![A-Za-z])(?:SpO2|SaO2))\s*[:：=]?\s*(?P<val>\d{2,3}(?:\.\d{1,2})?)\s*(?P<unit>%)",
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


class MaterialCatalogChangedError(DailyNoteError):
    """已选取材身份失效或病历材料目录版本已变更（HTTP 409，禁止静默映射/替换）。"""

    def __init__(
        self,
        message: str = "病历材料已更新，原勾选取材已变化或失效，请重新核对勾选取材后再生成。",
        *,
        catalog_version: str,
        expected_catalog_version: str | None = None,
        missing_source_ids: Sequence[str] = (),
        sources: Sequence[Mapping[str, Any]] = (),
        default_selected_source_ids: Sequence[str] = (),
    ) -> None:
        super().__init__(
            message,
            code="material_catalog_changed",
            status_code=409,
            details={
                "catalog_version": catalog_version,
                "expected_catalog_version": expected_catalog_version,
                "missing_source_ids": list(missing_source_ids),
                "sources": [dict(s) for s in sources],
                "default_selected_source_ids": list(default_selected_source_ids),
            },
        )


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
    display_index: int | None = None
    display_label: str = ""
    content_hash: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        resolved_display_index = self.display_index if self.display_index is not None else self.citation_index
        resolved_display_label = self.display_label or f"S{resolved_display_index}"
        return {
            "source_id": self.source_id,
            "citation_index": self.citation_index,
            "index": self.citation_index,
            "display_index": resolved_display_index,
            "display_label": resolved_display_label,
            "content_hash": self.content_hash,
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
    catalog_version: str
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
        return ctx.end.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=ctx.day - 1)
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

    admitted = _extract_admission_dt(rows, ctx)
    stable_diag_time = stamp(admitted) if admitted is not None else ctx.end.date().isoformat()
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
                        "time": first(row, "admission_datetime", "record_datetime") or stable_diag_time,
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
                "time": stable_diag_time,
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


def _sanitize_source_id_token(raw: str, *, fallback: str = "na", max_len: int = 40) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "").strip()).strip("_")
    if not clean:
        return fallback
    return clean[:max_len]


def _safe_record_id_token(raw_doc_id: str, *, identities: Sequence[str] = ()) -> str:
    raw = str(raw_doc_id or "").strip()
    if not raw:
        return "none"
    contains_identity = any(ident and len(ident) >= 2 and ident in raw for ident in identities)
    has_long_digits = bool(re.search(r"\d{7,}", raw))
    if contains_identity or has_long_digits:
        return f"rec_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:10]}"
    return _sanitize_source_id_token(raw, fallback="none", max_len=40)


def _compute_source_content_hash(
    *,
    category: str,
    table: str,
    document_id: str,
    title: str,
    event_time: str,
    raw_text: str,
) -> str:
    canonical = json.dumps(
        [category, table, document_id, title.strip(), event_time.strip(), raw_text.strip()],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_catalog_version(items: Sequence[DailyNoteSourceItem]) -> str:
    payload = [
        {
            "source_id": item.source_id,
            "content_hash": item.content_hash,
            "category": item.category,
            "table": item.table,
            "document_id": item.document_id,
            "event_time": item.event_time,
        }
        for item in items
    ]
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"catv1:{digest[:16]}"


def _build_deterministic_catalog(
    ctx: BriefContext,
    rows: Mapping[str, Sequence[Row]],
    *,
    note_type: DailyNoteType,
    senior_info: Mapping[str, Any],
    yesterday_meta: Mapping[str, Any] | None,
    identities: Sequence[str] = (),
) -> tuple[DailyNoteSourceItem, ...]:
    """从 BriefContext 与只读 CDM 行构造与顺序无关的稳定证据取材目录（同时保留 display_index/display_label 供角标展示）。"""
    items: list[DailyNoteSourceItem] = []
    used_source_ids: dict[str, int] = {}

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
        final_title = title.strip()[:80] or category_label
        final_raw = clean_raw or clean_summary
        full_hash = _compute_source_content_hash(
            category=category,
            table=table,
            document_id=document_id,
            title=final_title,
            event_time=event_time,
            raw_text=final_raw,
        )
        safe_cat = _sanitize_source_id_token(category, fallback="src", max_len=24)
        safe_table = _sanitize_source_id_token(table, fallback="unknown", max_len=32)
        safe_rec = _safe_record_id_token(document_id, identities=identities)
        base_sid = f"{safe_cat}:{safe_table}:{safe_rec}:{full_hash[:8]}"
        dup_count = used_source_ids.get(base_sid, 0) + 1
        used_source_ids[base_sid] = dup_count
        sid = base_sid if dup_count == 1 else f"{base_sid}:{dup_count}"
        items.append(
            DailyNoteSourceItem(
                source_id=sid,
                citation_index=idx,
                category=category,
                category_label=category_label,
                title=final_title,
                summary=clean_summary[:180],
                raw_text=final_raw,
                excerpt=clean_summary[:300],
                event_time=event_time,
                table=table,
                document_id=document_id,
                selected_by_default=selected_by_default,
                is_order_only=is_order_only,
                sources=tuple(dict(s) for s in sources),
                display_index=idx,
                display_label=f"S{idx}",
                content_hash=full_hash[:16],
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
            event_time=str(diag_sources[0].get("time") or ctx.end.date().isoformat()),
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
        s_time = str(senior_info.get("record_time") or ctx.end.date().isoformat())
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
    included_nursing_doc_ids: set[str] = set()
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
        if primary.table == "nursing_record" and primary.document_id:
            included_nursing_doc_ids.add(str(primary.document_id).strip())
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

    # 7b) 窗口内未被床旁症状正则捕获的护理执行记录（确保纯给药/输注护理记录完整进入取材目录供语义核验）
    nursing_extra = 0
    for nrow in rows.get("nursing_record") or ():
        if not isinstance(nrow, Mapping):
            continue
        st_txt = str(nrow.get("document_status") or nrow.get("status") or "").strip()
        if st_txt in _INACTIVE_STATUSES:
            continue
        doc_id = str(nrow.get("document_id") or nrow.get("record_id") or "").strip()
        if doc_id and doc_id in included_nursing_doc_ids:
            continue
        n_dt = next(
            (
                parse_time(nrow.get(c))
                for c in ("record_datetime", "nursing_datetime", "nurse_sign_datetime", "submit_datetime", "update_time")
                if parse_time(nrow.get(c)) is not None
            ),
            None,
        )
        if n_dt is None or n_dt < ctx.start or n_dt > ctx.end:
            continue
        n_body = str(
            nrow.get("record_content") or nrow.get("nursing_content") or nrow.get("content") or ""
        ).strip()
        if not n_body:
            continue
        n_title = str(nrow.get("document_title") or nrow.get("record_title") or "护理记录").strip()
        if doc_id:
            included_nursing_doc_ids.add(doc_id)
        nursing_extra += 1
        if nursing_extra > 4:
            break
        n_time_str = stamp(n_dt)
        _append(
            category="note",
            category_label="护理执行记录",
            title=n_title,
            summary=n_body[:180],
            raw_text=n_body,
            event_time=n_time_str,
            table="nursing_record",
            document_id=doc_id,
            selected_by_default=True,
            is_order_only=False,
            sources=[{"table": "nursing_record", "document_id": doc_id, "title": n_title, "time": n_time_str, "role": "nursing"}],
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
    patient_names, identities, staff_names = _collect_case_identities(
        case,
        loaded_rows,
        extra_identities=extra_identities,
        extra_patient_names=extra_patient_names,
        extra_staff_names=extra_staff_names,
    )
    catalog_items = _build_deterministic_catalog(
        ctx,
        loaded_rows,
        note_type=note_type,
        senior_info=senior_info,
        yesterday_meta=yesterday_meta,
        identities=identities,
    )
    catalog_by_id = {item.source_id: item for item in catalog_items}
    catalog_version = _compute_catalog_version(catalog_items)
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
        catalog_version=catalog_version,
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
    draft_missing_source_ids: list[str] = []
    if draft_dict is not None and isinstance(draft_dict.get("selected_source_ids"), list):
        draft_missing_source_ids = [
            str(sid).strip()
            for sid in draft_dict["selected_source_ids"]
            if str(sid or "").strip() and str(sid).strip() not in bundle.catalog_by_id
        ]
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
        "catalog_version": bundle.catalog_version,
        "sources": sources,
        "default_selected_source_ids": [item["source_id"] for item in sources if item["selected_by_default"]],
        "senior_round_availability": public_senior,
        "yesterday_course_available": bool(bundle.yesterday_course_text.strip()),
        "yesterday_plan_summary": yesterday_plan_summary,
        "quick_phrases": list(_QUICK_PHRASES),
        "draft": draft_dict,
        "existing_draft": draft_dict,
        "draft_catalog_stale": bool(draft_missing_source_ids),
        "draft_missing_source_ids": draft_missing_source_ids,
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


_SAFE_AT_CLOCK_RE = re.compile(r"(?<=[于在至约])\s*(\d{1,2}[:：]\d{2})(?!\d)")


def _redact_segment_preserving_safe_clock(
    segment: str,
    *,
    admission: datetime | None,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str],
) -> str:
    """调用共享脱敏链的同时保留不含日期/PII 的临床时刻（如“于09:00”），避免隐私正则误删给药时钟导致核验失真。"""
    saved_clocks: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        idx = len(saved_clocks)
        saved_clocks.append(match.group(1))
        return f"«CLK{idx}»"

    protected = _SAFE_AT_CLOCK_RE.sub(_stash, segment)
    redacted = _redact_segment(
        protected,
        admission=admission,
        identities=identities,
        patient_names=patient_names,
        staff_names=staff_names,
    )
    for idx, clk in enumerate(saved_clocks):
        redacted = redacted.replace(f"«CLK{idx}»", clk)
    return redacted


def _redact_daily_note_text(
    text: str,
    *,
    admission_dt: datetime | None,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str],
) -> str:
    """复用 discharge_record_gen.privacy 脱敏链执行病程全文脱敏，保留含“出院记录”的合法住院计划语句与安全给药时钟。"""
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
        redacted = _redact_segment_preserving_safe_clock(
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
            redacted_clause = _redact_segment_preserving_safe_clock(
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

    has_nursing_source = any(item.table in _EXECUTION_PROOF_TABLES for item in selected_items)
    has_order_source = any(item.is_order_only for item in selected_items)
    med_exec_rule, med_exec_schema = _build_medication_execution_prompt_contract(
        has_nursing_source=has_nursing_source,
        has_order_source=has_order_source,
    )

    note_label = "上级医师查房记录" if bundle.note_type == "senior_round" else "日常病程记录"
    header = (
        f"[{DAILY_NOTE_SCHEMA_VERSION}|{DAILY_NOTE_PROMPT_VERSION}]\n"
        f"你是一名临床住院病程起草助手。今日日期为 {bundle.note_date.isoformat()}，明日日期为 {tomorrow_str}。"
        f"请严格依据下方已脱敏的勾选取材与医生今日补充，起草一份中文「{note_label}」草稿。\n\n"
        "必须严格遵守以下临床与合规红线：\n"
        "1. 仅允许使用 selected_sources 与 doctor_supplement 中出现的客观事实；严禁编造未出现的症状、查体或生命体征数值（has_structured_vitals=false，取材与补充无体温/血压/脉搏/呼吸数值时严禁出现 T 36.5℃、BP 120/80mmHg 等模板套话）。\n"
        "2. 每个段落必须标明 citation_ids，且只能使用 selected_sources 中存在的 source_id；若某段仅基于医生补充，可返回空数组 []。\n"
        f"{med_exec_rule}"
        "4. 防机械复制：请围绕今日新变化、新检验检查与当前诊疗评估重新组织病程，严禁照抄昨日病程原句，严禁沿用昨日的“明日/昨日/错误术后天数”等过期相对日期。\n"
        "5. 若为上级医师查房记录，必须严格忠实于 verified_senior_round_fact 中的上级意见，不得擅自扩写或捏造诊断及手术指示。\n"
        f"6. 请同步提取明确的今日或明日/后续诊疗计划写入 extracted_plans，category 仅限 review|pending_report|consult|pre_op|discharge|memo；suggested_due_date 必须基于今日 {bundle.note_date.isoformat()} 与明日 {tomorrow_str} 填写合法 YYYY-MM-DD（今日事项填 {bundle.note_date.isoformat()}，明日事项填 {tomorrow_str}，严禁填写过往年份）。\n"
        "7. 仅输出合法 JSON，不要输出额外解释或 Markdown 围栏。\n\n"
        "输出 JSON 格式：\n"
        "{\n"
        f'  "title": "{bundle.note_date.isoformat()} {note_label}",\n'
        '  "paragraphs": [\n'
        '    {"text": "自然段正文", "citation_ids": ["<selected_sources中的source_id>"], "needs_verify": false, "verify_reason": ""}\n'
        "  ],\n"
        '  "extracted_plans": [\n'
        f'    {{"content": "明日复查血常规及电解质", "category": "review", "suggested_due_date": "{tomorrow_str}"}}\n'
        "  ]"
        f"{med_exec_schema}"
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
    has_nursing_source = any(item.table in _EXECUTION_PROOF_TABLES for item in selected_items)
    has_order_source = any(item.is_order_only for item in selected_items)
    med_exec_rule, med_exec_schema = _build_medication_execution_prompt_contract(
        has_nursing_source=has_nursing_source,
        has_order_source=has_order_source,
    )
    header = (
        f"[{DAILY_NOTE_SCHEMA_VERSION}|rewrite-{rewrite_style}]\n"
        f"你是一名临床病程改写助手。{scope_note}\n"
        f"改写目标：{style_guide}\n"
        "严格遵守：严禁新增未在 selected_sources 或 doctor_supplement 中出现的体征数值或临床事实；"
        "仅使用 selected_sources 中存在的 citation_ids；\n"
        f"{med_exec_rule}"
        "仅返回严格 JSON：\n"
        "{\n"
        '  "paragraphs": [{"text": "改写后正文", "citation_ids": ["<selected_sources中的source_id>"], "needs_verify": false, "verify_reason": ""}]'
        f"{med_exec_schema}"
        "}\n\n"
        "脱敏输入材料：\n"
    )
    prompt = header + json.dumps(pack, ensure_ascii=False, separators=(",", ":"))
    _verify_outbound_privacy(prompt, identities=identities, staff_names=staff_names)
    return prompt


def _build_medication_execution_prompt_contract(
    *,
    has_nursing_source: bool,
    has_order_source: bool = False,
) -> tuple[str, str]:
    """生成与改写共用的用药执行语义契约（单一权威定义，覆盖护理执行与仅医嘱两类取材）。"""
    if not has_nursing_source and not has_order_source:
        return (
            "3. 医嘱≠执行：若某条取材 is_order_only=true，仅可写“已开立/拟予/医嘱予……”，严禁写成“已输注/已给药/已静滴完成/已执行/已输毕”。\n",
            "\n",
        )
    rule = (
        "3. 医嘱≠执行与护理用药语义核验：若某条取材 is_order_only=true，仅可写“已开立/拟予/医嘱予……”，严禁写成已执行/已完成/已输毕。"
        "涉及医嘱或护理给药记录时，必须基于完整医学语义理解所有给药表述（含“已输毕/已滴注完毕/已用完/已静滴完成”等同义表达及中文时钟如“9时/9点/九点”），"
        "严格区分七种状态：ordered(已开立)、started(开始执行)、in_progress(执行中)、paused(暂停)、interrupted(中断)、not_executed(未执行)、completed(执行完成)，"
        "并严格区分给药开始时间与执行完成时间（如“09:00开始静滴，10:00输注完毕”中 09:00 为开始时间、10:00 为完成时间，严禁将开始时间写成完成时间）；"
        "严禁以其他药物或不同时点记录证明当前药物已完成，严禁将开始输注、执行中或暂停/中断写成已完成；"
        "并在输出 JSON 的 medication_execution_evidence 数组中逐项列出每条给药主张（同句多次给药按时点分条）的 paragraph_index、claim_text（草稿原句）、药物名、claim_status、claim_time（归一化 HH:MM）、"
        "取材 source_id、逐字原文 evidence_quote、evidence_status 与 evidence_time（归一化 HH:MM）；若仅表述开立医嘱或完全无给药执行主张，可置 no_medication_execution_claims=true。\n"
    )
    schema = (
        ',\n  "medication_execution_evidence": [\n'
        '    {"paragraph_index": 0, "claim_text": "草稿中对应给药原句", "drug_name": "药物名", "claim_status": "completed", "claim_time": "09:45", '
        '"source_id": "<护理或医嘱取材source_id>", "evidence_quote": "取材原文逐字摘录", '
        '"evidence_status": "completed", "evidence_time": "09:45"}\n'
        '  ],\n  "no_medication_execution_claims": false\n'
    )
    return rule, schema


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


def _parse_plan_dates_from_text(
    content: str,
    *,
    note_date: date,
    max_horizon_days: int = _MAX_PLAN_HORIZON_DAYS,
) -> tuple[date | None, bool]:
    """从计划文本确定性解析明确日期或中文相对日期。

    返回 (parsed_date, has_ambiguous_or_conflicting_dates)：
    - 若解析出唯一合法日期 -> (date, False)
    - 若文本出现多个互相冲突的日期 -> (None, True)
    - 若文本无明确日期线索 -> (None, False)
    """
    max_allowed_date = note_date + timedelta(days=max_horizon_days)
    found_dates: set[date] = set()
    has_out_of_range_text_date = False

    # 1) 显式 YYYY-MM-DD / YYYY年M月D日
    for dm in _EXPLICIT_YMD_RE.finditer(content):
        try:
            d = date(int(dm.group("y")), int(dm.group("m")), int(dm.group("d")))
        except ValueError:
            continue
        if note_date <= d <= max_allowed_date:
            found_dates.add(d)
        else:
            has_out_of_range_text_date = True

    # 2) 显式 M月D日（仅在无 YYYY 年份匹配时解析）
    if not found_dates and not has_out_of_range_text_date:
        for dm in _EXPLICIT_MD_RE.finditer(content):
            m, d_num = int(dm.group("m")), int(dm.group("d"))
            cand: date | None = None
            for yr in (note_date.year, note_date.year + 1):
                try:
                    trial = date(yr, m, d_num)
                except ValueError:
                    continue
                if trial >= note_date:
                    cand = trial
                    break
            if cand is not None:
                if cand <= max_allowed_date:
                    found_dates.add(cand)
                else:
                    has_out_of_range_text_date = True

    # 3) 中文相对日期（N周后 / N天后 / 大后天 / 后天 / 明日 / 今日）
    for rm in _PLAN_RELATIVE_DATE_RE.finditer(content):
        offset_days: int | None = None
        if rm.group("weeks"):
            num = _parse_cn_or_arabic_int(rm.group("weeks"))
            if num is not None and num > 0:
                offset_days = num * 7
        elif rm.group("days"):
            num = _parse_cn_or_arabic_int(rm.group("days"))
            if num is not None and num > 0:
                offset_days = num
        elif rm.group("d3"):
            offset_days = 3
        elif rm.group("d2"):
            offset_days = 2
        elif rm.group("d1"):
            offset_days = 1
        elif rm.group("d0"):
            offset_days = 0
        if offset_days is None:
            continue
        if 0 <= offset_days <= max_horizon_days:
            found_dates.add(note_date + timedelta(days=offset_days))
        else:
            has_out_of_range_text_date = True

    if len(found_dates) == 1 and not has_out_of_range_text_date:
        return next(iter(found_dates)), False
    if len(found_dates) > 1 or has_out_of_range_text_date:
        return None, True
    return None, False


def _normalize_extracted_plans(
    raw_plans: Any,
    *,
    note_date: date,
    max_horizon_days: int = _MAX_PLAN_HORIZON_DAYS,
) -> list[dict[str, Any]]:
    if not isinstance(raw_plans, list):
        return []
    max_allowed_date = note_date + timedelta(days=max_horizon_days)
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

        text_date, text_ambiguous = _parse_plan_dates_from_text(
            content,
            note_date=note_date,
            max_horizon_days=max_horizon_days,
        )

        raw_due = str(item.get("suggested_due_date") or item.get("suggested_due") or "").strip()
        model_date: date | None = None
        if raw_due:
            try:
                parsed_due = date.fromisoformat(raw_due[:10])
                if note_date <= parsed_due <= max_allowed_date:
                    model_date = parsed_due
            except ValueError:
                model_date = None

        resolved_due: date | None = None
        needs_date_confirmation = False
        if text_date is not None:
            # 文本具备确定性日期语义时，强制以文本为准，纠正模型返回的矛盾日期（如“明日复查血钾”却返回当天）
            resolved_due = text_date
        elif text_ambiguous:
            resolved_due = None
            needs_date_confirmation = True
        elif model_date is not None:
            resolved_due = model_date
        else:
            # 文本无明确时间词且模型未提供可靠日期时，不盲目默认明天，交由医生自选
            resolved_due = None
            needs_date_confirmation = True

        plans.append(
            {
                "content": content[:500],
                "category": category,
                "suggested_due_date": resolved_due.isoformat() if resolved_due is not None else None,
                "needs_date_confirmation": needs_date_confirmation,
            }
        )
    return plans[:12]


def _extract_vital_observations(text: str) -> list[tuple[str, str, tuple[Any, ...], str, str]]:
    """从文本中提取结构化体征数值与单位。

    每条返回 (vital_key, vital_label, canonical_key, raw_matched_str, formatted_value_str)。
    """
    observations: list[tuple[str, str, tuple[Any, ...], str, str]] = []
    if not text:
        return observations
    for vital_key, vital_label, pattern in _VITAL_PATTERNS:
        for vm in pattern.finditer(text):
            raw_match = vm.group(0).strip()
            if vital_key == "temperature":
                val_str = vm.group("val1") or vm.group("val2") or vm.group("val3")
                raw_unit = (vm.group("unit1") or vm.group("unit2") or vm.group("unit3") or "℃").strip()
                norm_unit = "℉" if raw_unit.upper() in {"℉", "°F"} else "℃"
                num_val = round(float(val_str), 2)
                canonical_key: tuple[Any, ...] = (num_val, norm_unit)
                formatted = f"{num_val:g}{norm_unit}"
            elif vital_key == "blood_pressure":
                sys_str = vm.group("sys1") or vm.group("sys2")
                dia_str = vm.group("dia1") or vm.group("dia2")
                raw_unit = (vm.group("unit1") or vm.group("unit2") or "mmHg").strip()
                norm_unit = "kPa" if raw_unit.lower() == "kpa" else "mmHg"
                sys_val = round(float(sys_str), 2)
                dia_val = round(float(dia_str), 2)
                canonical_key = (sys_val, dia_val, norm_unit)
                formatted = f"{sys_val:g}/{dia_val:g}{norm_unit}"
            elif vital_key in ("pulse_hr", "respiration"):
                num_val = int(vm.group("val"))
                canonical_key = (num_val, "次/分")
                formatted = f"{num_val}次/分"
            else:  # spo2
                num_val = round(float(vm.group("val")), 2)
                canonical_key = (num_val, "%")
                formatted = f"{num_val:g}%"
            observations.append((vital_key, vital_label, canonical_key, raw_match, formatted))
    return observations


def _normalize_drug_token(raw: str) -> tuple[str, ...]:
    """提取单个药物/治疗核心关键词（保留原名、去剂型前后缀名及有机药常见盐基核心名，不误伤氯化钾/氯化钠等无机盐）。"""
    cleaned = re.sub(r"[（）()\[\]【】《》“”\"'：:；;，,。、\s]+", "", str(raw or "")).strip()
    if len(cleaned) < 2:
        return ()
    variants: list[str] = [cleaned]
    no_prefix = _DRUG_FORM_PREFIX_RE.sub("", cleaned)
    if len(no_prefix) >= 2 and no_prefix not in variants:
        variants.append(no_prefix)
    no_suffix = _DRUG_FORM_SUFFIX_RE.sub("", no_prefix)
    if len(no_suffix) >= 2 and no_suffix not in variants:
        variants.append(no_suffix)
    core = variants[-1]
    if (
        len(core) >= 5
        and core[-1] in "钠钾钙镁"
        and not core[:-1].endswith(("氯化", "硫酸", "碳酸", "碳酸氢", "磷酸", "葡萄糖酸"))
    ):
        no_salt = core[:-1]
        if no_salt not in variants:
            variants.append(no_salt)
    return tuple(variants)


def _extract_drug_groups_for_claim(
    *,
    clause: str,
    full_sentence: str,
    claim_match: re.Match[str],
    cited_order_items: Sequence[DailyNoteSourceItem],
) -> list[tuple[str, ...]]:
    """从包含给药已执行表述的草稿分句/整句与所引医嘱中按单个药物分组提取关键词，严禁将多药扁平合并导致任意单药误放行。"""
    groups: list[tuple[str, ...]] = []
    seen_stems: set[str] = set()

    def _collect_from_segment(seg: str) -> None:
        stripped = _ORDER_EXECUTION_CLAIM_RE.sub(" ", seg)
        stripped = re.sub(r"于?\s*\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?", " ", stripped)
        stripped = re.sub(r"于?\s*\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?", " ", stripped)
        stripped = re.sub(r"于?\s*\d{1,2}\s*[时点分]", " ", stripped)
        stripped = _DRUG_STOP_WORDS_RE.sub(" ", stripped)
        for token in re.split(r"[\s，,；;。！？、：:()（）\[\]【】]+", stripped):
            tok = re.sub(r"[均都皆]+$", "", token.strip())
            if len(tok) < 2:
                continue
            if re.fullmatch(r"于?\d+(?:\.\d+)?(?:mg|g|ml|ug|u|iu|次|天|日|时|点|分)?", tok, re.IGNORECASE):
                continue
            variants = _normalize_drug_token(tok)
            if not variants:
                continue
            stem = variants[-1].lower()
            if stem in seen_stems:
                continue
            seen_stems.add(stem)
            groups.append(variants)

    _collect_from_segment(clause)
    if not groups and full_sentence != clause:
        _collect_from_segment(full_sentence)

    if not groups:
        for order_item in cited_order_items:
            raw_title = re.sub(r"^医嘱[·:：\s]*", "", str(order_item.title or ""))
            _collect_from_segment(raw_title)
            raw_order = re.sub(r"^开立医嘱[：:\s]*", "", str(order_item.raw_text or ""))
            raw_order = re.split(r"[（(，,；;。]", raw_order, maxsplit=1)[0]
            _collect_from_segment(raw_order)

    return groups


def _expand_medication_claim_units(
    drug_groups: Sequence[tuple[str, ...]],
    claim_times: Sequence[str],
) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    """将单个给药事件语义单元拆分为原子核验单位 (单药物组, 单时钟点)，确保多药联合与多时点均须逐项独立核验。"""
    groups = list(drug_groups) if drug_groups else [()]
    time_slots: list[tuple[str, ...]] = [(t,) for t in claim_times] if claim_times else [()]
    return [(group, t_slot) for group in groups for t_slot in time_slots]


def _collect_known_drug_tokens_from_sources(
    sources: Sequence[DailyNoteSourceItem],
) -> tuple[str, ...]:
    """从已勾选的护理记录与医嘱中提取已知药物词根，用于识别跨逗号前置药名修饰语而不依赖标点硬编码。"""
    tokens: list[str] = []
    seen: set[str] = set()

    def _add_from_text(raw: str) -> None:
        cleaned = _ORDER_EXECUTION_CLAIM_RE.sub(" ", str(raw or ""))
        cleaned = _NURSING_COMPLETION_CUE_RE.sub(" ", cleaned)
        cleaned = _NURSING_DRUG_NEGATION_RE.sub(" ", cleaned)
        cleaned = _NURSING_INTERRUPTION_RE.sub(" ", cleaned)
        cleaned = re.sub(r"(?:因|由于)[^\s，,；;。！？]{1,12}", " ", cleaned)
        cleaned = re.sub(r"于?\s*\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?", " ", cleaned)
        cleaned = re.sub(r"于?\s*\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?", " ", cleaned)
        cleaned = re.sub(r"于?\s*\d{1,2}\s*[时点分]", " ", cleaned)
        cleaned = _DRUG_STOP_WORDS_RE.sub(" ", cleaned)
        for piece in re.split(r"[\s，,；;。！？、：:()（）\[\]【】]+", cleaned):
            tok = re.sub(r"[均都皆]+$", "", piece.strip())
            if len(tok) < 2 or _NON_MEDICATION_CLAUSE_RE.search(tok):
                continue
            if re.fullmatch(r"于?\d+(?:\.\d+)?(?:mg|g|ml|ug|u|iu|次|天|日|时|点|分)?", tok, re.IGNORECASE):
                continue
            for v in _normalize_drug_token(tok):
                low = v.lower()
                if len(v) >= 2 and low not in seen:
                    seen.add(low)
                    tokens.append(v)

    for src in sources:
        if src.is_order_only:
            _add_from_text(re.sub(r"^医嘱[·:：\s]*", "", str(src.title or "")))
            raw_order = re.sub(r"^开立医嘱[：:\s]*", "", str(src.raw_text or ""))
            _add_from_text(re.split(r"[（(，,；;。]", raw_order, maxsplit=1)[0])
        elif src.table in _EXECUTION_PROOF_TABLES:
            _add_from_text(src.raw_text)
    return tuple(tokens)


def _is_bare_lead_in_modifier(
    seg: str,
    *,
    claim_seg: str,
    claim_has_drugs: bool,
    claim_has_times: bool,
    known_drug_tokens: Sequence[str],
) -> bool:
    """判断位于执行主张分句之前、且无独立谓语的分句是否属于同一给药事件的药名/时间前置修饰成分。

    严格边界：
    - 前序分句本身是执行主张、包含否定/暂停/中断或属于非用药临床状态句（体温/查房/症状等）-> 绝对不合并；
    - 前序分句为独立给药途径句且当前主张已自带独立药名与不同时点且无联合量词（均/都/皆）-> 绝对不合并；
    - 前序分句为纯时间状语（如“09:00”、“今日09:00”）、前置并列药名（如“左氧氟沙星”、“左氧氟沙星、头孢曲松”）
      或紧邻给药起始分句（如“今晨09:00予头孢曲松静滴”接“于09:45输注完毕”）-> 归并至同一完整给药语义单元。
    """
    clean = str(seg or "").strip()
    if not clean:
        return False
    prev_exec = _ORDER_EXECUTION_CLAIM_RE.search(clean)
    if prev_exec:
        prev_prefix = clean[max(0, prev_exec.start() - 6) : prev_exec.start()]
        if not _NURSING_EXECUTION_NEGATION_RE.search(prev_prefix):
            return False
    if _NURSING_DRUG_NEGATION_RE.search(clean) or _NURSING_INTERRUPTION_RE.search(clean):
        return False

    has_collective = bool(_COLLECTIVE_CLAIM_CUE_RE.search(claim_seg))
    seg_times = _extract_clock_times(clean)
    mentions_known_drug = bool(known_drug_tokens) and _segment_mentions_any_drug(clean, known_drug_tokens)

    # 若前序分句命中非用药临床状态（如生命体征、查房、无明显不适、状态平稳等）且未提及已知药物，停止向前合并
    if _NON_MEDICATION_CLAUSE_RE.search(clean) and not mentions_known_drug:
        return False

    # 1) 纯时间/日期前置状语（如“09:00”、“今日09:00”、“患者于09:00”、“09:00、10:00”）：
    #    仅剥离日期、时钟与最小时间引导词（绝不使用包含“无明显不适/正常”的 _DRUG_STOP_WORDS_RE），
    #    且仅当当前主张缺少时钟或存在联合量词（均/都/皆）时向前归并
    time_stripped = re.sub(r"于?\s*\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?", " ", clean)
    time_stripped = re.sub(r"于?\s*\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?", " ", time_stripped)
    time_stripped = re.sub(r"于?\s*\d{1,2}\s*[时点]\s*(?:半|\d{1,2}\s*分?)?", " ", time_stripped)
    time_stripped = re.sub(
        r"于?\s*(?:二十[一二三]?|十[一二三四五六七八九]?|[零〇一二两三四五六七八九])\s*[时点](?:\s*(?:半|[一二三四五]?十?[一二三四五六七八九]?分?))?",
        " ",
        time_stripped,
    )
    time_stripped = _PURE_TIME_LEAD_IN_STOP_RE.sub(" ", time_stripped)
    pure_time_leftover = [
        tok.strip()
        for tok in re.split(r"[\s，,；;。！？、：:()（）\[\]【】]+", time_stripped)
        if tok.strip()
    ]
    if seg_times and not pure_time_leftover and (not claim_has_times or has_collective):
        return True

    # 2) 包含已知药物或紧邻给药起始分句（如“左氧氟沙星”、“今晨09:00予头孢曲松静滴”接“09:45 输注完毕”）
    seg_has_route = bool(_NURSING_ROUTE_CUE_RE.search(clean))
    if mentions_known_drug:
        if seg_has_route and claim_has_drugs and claim_has_times and seg_times and not has_collective:
            return False
        return True

    # 3) 未在护理/医嘱中出现的短药名并列主语（防止幻觉药物借逗号前置逃逸，如“美罗培南，头孢曲松均已静滴完成”或“美罗培南，已静滴完成”）：
    #    仅在当前主张含联合量词（均/都/皆等）或当前主张本身缺少药名时启用，绝不误合并普通病情描述分句
    if (has_collective or not claim_has_drugs) and not (seg_times and claim_has_times and not has_collective):
        stripped = _DRUG_STOP_WORDS_RE.sub(" ", time_stripped)
        leftover_tokens = [
            tok.strip()
            for tok in re.split(r"[\s，,；;。！？、：:()（）\[\]【】]+", stripped)
            if tok.strip()
            and not re.fullmatch(r"于?\d+(?:\.\d+)?(?:mg|g|ml|ug|u|iu|次|天|日|时|点|分)?", tok.strip(), re.IGNORECASE)
        ]
        if leftover_tokens and len(leftover_tokens) <= 3 and all(len(t) <= 14 for t in leftover_tokens):
            if seg_has_route and claim_has_drugs and claim_has_times and seg_times and not has_collective:
                return False
            return True

    return False


def _iter_medication_claim_spans(
    text: str,
    *,
    cited_order_items: Sequence[DailyNoteSourceItem],
    cited_nursing_items: Sequence[DailyNoteSourceItem],
) -> list[dict[str, Any]]:
    """按完整句级语义识别所有给药执行主张单元（生成复核与确定性 5 重巡检共用，严禁按逗号切句丢失药名或时点）。"""
    known_drug_tokens = _collect_known_drug_tokens_from_sources(
        [*cited_order_items, *cited_nursing_items]
    )
    results: list[dict[str, Any]] = []

    for full_sent in re.split(r"[。；;！？\n]+", str(text or "")):
        sent = full_sent.strip()
        if not sent:
            continue
        clauses = [c.strip() for c in re.split(r"[，,]+", sent) if c.strip()]
        if not clauses:
            continue

        for idx, sub in enumerate(clauses):
            exec_match = _ORDER_EXECUTION_CLAIM_RE.search(sub)
            if not exec_match:
                continue
            prefix = sub[max(0, exec_match.start() - 6) : exec_match.start()]
            if _NURSING_EXECUTION_NEGATION_RE.search(prefix):
                continue

            sub_drugs = _extract_drug_groups_for_claim(
                clause=sub,
                full_sentence=sub,
                claim_match=exec_match,
                cited_order_items=(),
            )
            sub_times = _extract_clock_times(sub)
            start_idx = idx
            cur_has_drugs = bool(sub_drugs)
            cur_has_times = bool(sub_times)
            while start_idx > 0:
                prev_seg = clauses[start_idx - 1]
                if not _is_bare_lead_in_modifier(
                    prev_seg,
                    claim_seg=sub,
                    claim_has_drugs=cur_has_drugs,
                    claim_has_times=cur_has_times,
                    known_drug_tokens=known_drug_tokens,
                ):
                    break
                start_idx -= 1
                if _extract_clock_times(prev_seg):
                    cur_has_times = True
                if known_drug_tokens and _segment_mentions_any_drug(prev_seg, known_drug_tokens):
                    cur_has_drugs = True

            claim_span = "，".join(clauses[start_idx : idx + 1])
            drug_groups = _extract_drug_groups_for_claim(
                clause=claim_span,
                full_sentence=sent,
                claim_match=exec_match,
                cited_order_items=cited_order_items,
            )
            claim_times = _extract_clock_times(claim_span)
            requires_completion = bool(_NURSING_COMPLETION_CUE_RE.search(claim_span))
            claim_mentions_today = bool(
                re.search(r"(?:今日|今天|今晨|今早|当日|当天)", claim_span)
            )
            results.append(
                {
                    "sentence": sent,
                    "claim_span": claim_span,
                    "phrase": exec_match.group(0),
                    "drug_groups": drug_groups,
                    "claim_times": claim_times,
                    "requires_completion": requires_completion,
                    "claim_mentions_today": claim_mentions_today,
                }
            )
    return results


def _has_affirmative_nursing_exec(segment: str) -> bool:
    """判断单个分句内是否存在肯定性的给药/输注执行动作（排除未/暂未/拟/暂停等否定前置词）。"""
    for m in _NURSING_EXECUTION_EVIDENCE_RE.finditer(segment):
        prefix = segment[max(0, m.start() - 6) : m.start()]
        if _NURSING_EXECUTION_NEGATION_RE.search(prefix):
            continue
        return True
    return False


def _has_affirmative_completion(segment: str) -> bool:
    """判断单个分句内是否存在肯定性的完成/完毕表述（严格区分开始/执行中与执行完成）。"""
    for m in _NURSING_COMPLETION_CUE_RE.finditer(segment):
        prefix = segment[max(0, m.start() - 6) : m.start()]
        if _NURSING_EXECUTION_NEGATION_RE.search(prefix):
            continue
        return True
    return False


def _segment_mentions_any_drug(segment: str, drug_keywords: Sequence[str]) -> bool:
    compact = re.sub(r"\s+", "", segment).lower()
    return any(kw.lower() in compact for kw in drug_keywords)


def _extract_continuation_leftover_tokens(clause: str) -> list[str]:
    """仅剥离时间与固定给药/完成动作词（绝不使用通配跨段正则），保留分句内可能出现的其他药物或主语。"""
    cleaned = re.sub(r"\b\d{1,2}[:：]\d{2}\b", " ", clause)
    cleaned = re.sub(r"\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?", " ", cleaned)
    cleaned = _NURSING_CONTINUATION_NOISE_RE.sub(" ", cleaned)
    tokens: list[str] = []
    for tok in re.split(r"[\s，,；;。！？、：:()（）\[\]【】]+", cleaned):
        t = tok.strip()
        if not t:
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?(?:mg|g|ml|ug|u|iu|次|天|日|分|时|小时|滴/分)?", t, re.IGNORECASE):
            continue
        tokens.append(t.lower())
    return tokens


def _continuation_mentions_foreign_subject(clause: str, drug_keywords: Sequence[str]) -> bool:
    """判断紧邻续接分句是否引入了与目标药物不同的药物或主体（如“09:45 静滴左氧氟沙星完成”中的“左氧氟沙星”）。"""
    if not drug_keywords:
        return False
    target_lowers = [kw.lower() for kw in drug_keywords]
    for tok in _extract_continuation_leftover_tokens(clause):
        if any(kw in tok or tok in kw for kw in target_lowers):
            continue
        return True
    return False


def _clause_explicit_dates(segment: str, default_year: int) -> list[date]:
    found: list[date] = []
    for dm in _EXPLICIT_YMD_RE.finditer(segment):
        try:
            found.append(date(int(dm.group("y")), int(dm.group("m")), int(dm.group("d"))))
        except ValueError:
            continue
    if not found:
        for dm in _EXPLICIT_MD_RE.finditer(segment):
            try:
                found.append(date(default_year, int(dm.group("m")), int(dm.group("d"))))
            except ValueError:
                continue
    return found


def _normalize_medication_execution_evidence(
    raw_items: Any,
    *,
    from_verifier: bool = False,
    num_paragraphs: int | None = None,
) -> list[dict[str, Any]]:
    """归一化主 LLM 或独立语义复核返回的结构化用药执行证据（严格类型校验；内部核验标记仅由调用方赋值）。"""
    if not isinstance(raw_items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        schema_errors: list[str] = []
        source_id = str(item.get("source_id") or "").strip()
        drug_name = str(item.get("drug_name") or "").strip()
        evidence_quote = str(item.get("evidence_quote") or "").strip()
        claim_status = str(item.get("claim_status") or "").strip().lower()
        evidence_status = str(item.get("evidence_status") or "").strip().lower()
        if evidence_status not in _VALID_MED_EXECUTION_STATUSES:
            evidence_status = ""
        if claim_status not in _VALID_MED_EXECUTION_STATUSES:
            claim_status = ""

        para_idx_raw = item.get("paragraph_index")
        if isinstance(para_idx_raw, int) and not isinstance(para_idx_raw, bool):
            if num_paragraphs is not None and not (0 <= para_idx_raw < num_paragraphs):
                para_idx = None
                schema_errors.append(f"段落编号越界（paragraph_index={para_idx_raw}）")
            else:
                para_idx = para_idx_raw
        else:
            para_idx = None
            schema_errors.append("缺少合法整数段落编号（paragraph_index）")

        raw_same = item.get("same_drug_event")
        raw_supports = item.get("supports_claim")
        same_drug_event: bool | None = None
        supports_claim: bool | None = None
        if raw_same is not None:
            if isinstance(raw_same, bool):
                same_drug_event = raw_same
            else:
                schema_errors.append("same_drug_event 字段类型非法（须为布尔值）")
        elif from_verifier:
            schema_errors.append("独立语义复核缺少布尔字段 same_drug_event")

        if raw_supports is not None:
            if isinstance(raw_supports, bool):
                supports_claim = raw_supports
            else:
                schema_errors.append("supports_claim 字段类型非法（须为布尔值）")
        elif from_verifier:
            schema_errors.append("独立语义复核缺少布尔字段 supports_claim")

        out.append(
            {
                "paragraph_index": para_idx,
                "claim_text": str(item.get("claim_text") or "").strip(),
                "drug_name": drug_name,
                "claim_status": claim_status,
                "claim_time": str(item.get("claim_time") or "").strip(),
                "claim_time_role": str(item.get("claim_time_role") or "").strip().lower(),
                "source_id": source_id,
                "evidence_quote": evidence_quote,
                "evidence_status": evidence_status,
                "evidence_time": str(item.get("evidence_time") or "").strip(),
                "evidence_time_role": str(item.get("evidence_time_role") or "").strip().lower(),
                "same_drug_event": same_drug_event,
                "supports_claim": supports_claim,
                "reason": str(item.get("reason") or "").strip(),
                # 内部核验与失败标记严格由调用方控制，绝不采信模型 JSON 自带字段
                "from_verifier": bool(from_verifier),
                "failure_entry": False,
                "schema_error": "；".join(schema_errors),
            }
        )
    return out


_CLOCK_TIME_FORMAT_RE = re.compile(
    r"(?<!\d)(?P<ch>\d{1,2})\s*[:：]\s*(?P<cm>\d{2})(?!\d)|"
    r"(?<!\d)(?<!小)(?P<ah>\d{1,2})\s*[时点]\s*(?:(?P<ahalf>半)|(?P<am>\d{1,2})\s*分|(?P<am_bare>\d{2})(?!\d))|"
    r"(?<!\d)(?<!小)(?P<ah_only>\d{1,2})\s*(?:时(?!\s*(?:内|后|前|左右|余|许|间))|点(?!\s*(?:滴|分|片|ml|mg|次)))|"
    r"(?:(?P<cn_period>上午|今晨|今早|凌晨|中午|下午|傍晚|晚间|夜间)|(?<=于)|(?<=约)|(?<=在)|(?<=今日)|(?<=今天)|(?<=^)|(?<=[，,。；;]))\s*"
    r"(?P<cnh>二十[一二三]?|十[一二三四五六七八九]?|[零〇一二两三四五六七八九])\s*[时点]"
    r"(?:\s*(?:(?P<cnhalf>半)|(?P<cnm>\d{1,2}|[一二三四五]?十[一二三四五六七八九]?|[零〇一二三四五六七八九]{1,2})\s*分))?",
    re.IGNORECASE,
)


def _extract_clock_times(segment: str) -> tuple[str, ...]:
    """时间格式标准化（纯格式解析，不承担医学语义）：将阿拉伯/全角/中文时钟表达统一归一化为 HH:MM。"""
    times: list[str] = []
    text = str(segment or "")
    for m in _CLOCK_TIME_FORMAT_RE.finditer(text):
        hh: int | None = None
        mm: int = 0
        if m.group("ch") is not None:
            hh = int(m.group("ch"))
            mm = int(m.group("cm"))
        elif m.group("ah") is not None:
            hh = int(m.group("ah"))
            if m.group("ahalf"):
                mm = 30
            elif m.group("am") is not None:
                mm = int(m.group("am"))
            elif m.group("am_bare") is not None:
                mm = int(m.group("am_bare"))
        elif m.group("ah_only") is not None:
            hh = int(m.group("ah_only"))
            mm = 0
        elif m.group("cnh") is not None:
            cn_h_raw = m.group("cnh")
            hh = 0 if cn_h_raw in {"零", "〇"} else _parse_cn_or_arabic_int(cn_h_raw)
            period = str(m.group("cn_period") or "")
            if hh is not None and period in {"下午", "傍晚", "晚间", "夜间"} and 1 <= hh <= 11:
                hh += 12
            if m.group("cnhalf"):
                mm = 30
            elif m.group("cnm"):
                raw_m = m.group("cnm")
                parsed_m = int(raw_m) if raw_m.isdigit() else _parse_cn_or_arabic_int(raw_m.lstrip("零〇") or "0")
                mm = parsed_m if parsed_m is not None else 0
        if hh is not None and 0 <= hh <= 23 and 0 <= mm <= 59:
            norm = f"{hh:02d}:{mm:02d}"
            if norm not in times:
                times.append(norm)
    return tuple(times)


def _drug_matches_group(drug_name: str, drug_group: Sequence[str]) -> bool:
    """严格单药核对：仅允许归一化单药变体精确相等，严禁宽松子串匹配使单药证据命中多药联合表述（如“头孢曲松和左氧氟沙星”）。"""
    clean_drug = str(drug_name or "").strip()
    if not clean_drug or not drug_group:
        return False
    drug_variants = {v.lower() for v in _normalize_drug_token(clean_drug)}
    group_variants = {
        v.lower()
        for kw in drug_group
        for v in _normalize_drug_token(str(kw or "").strip())
    }
    if not drug_variants or not group_variants:
        return False
    return bool(drug_variants.intersection(group_variants))


def _locate_quote_event_units(quote: str, nursing_item: DailyNoteSourceItem) -> list[str]:
    """在护理记录原文中定位包含 evidence_quote 的最小给药事件单元（保留原文标点与完整分句上下文，严禁回退为丢弃时钟的短引文）。"""
    clean_quote = re.sub(r"\s+", "", str(quote or ""))
    if len(clean_quote) < 4:
        return []
    raw_text = str(nursing_item.raw_text or "").strip()
    if not raw_text:
        return []
    compact_raw = re.sub(r"\s+", "", raw_text)
    if clean_quote not in compact_raw:
        return []

    # 保留句末原始标点切分，避免“头孢曲松已静滴完成。”因句号被剥离而定位失败、丢弃原文中的时钟信息
    raw_sentences = [
        m.group(0).strip()
        for m in re.finditer(r"[^。；;！？\n]+[。；;！？\n]*", raw_text)
        if m.group(0).strip()
    ]
    units: list[str] = []
    for raw_sent in raw_sentences:
        if clean_quote not in re.sub(r"\s+", "", raw_sent):
            continue
        clauses_raw = [
            m.group(0).strip()
            for m in re.finditer(r"[^，,]+[，,]*", raw_sent)
            if m.group(0).strip()
        ]
        clauses = [re.sub(r"[，,。；;！？\n]+$", "", c).strip() for c in clauses_raw]
        valid_pairs = [(cr, c) for cr, c in zip(clauses_raw, clauses) if c]
        if not valid_pairs:
            continue
        clauses_raw = [cr for cr, _ in valid_pairs]
        clauses = [c for _, c in valid_pairs]

        # 1) 引文完整落入单个逗号分句内（含句末标点）：锁定该完整分句，保留前置时钟与药名，绝不跨时点借用
        matched_single = False
        for k, clause_raw in enumerate(clauses_raw):
            if clean_quote not in re.sub(r"\s+", "", clause_raw):
                continue
            matched_single = True
            clause = clauses[k]
            start_idx = k
            if (
                k > 0
                and not _extract_continuation_leftover_tokens(clause)
                and _has_affirmative_completion(clause)
                and not _NURSING_DRUG_NEGATION_RE.search(clauses[k - 1])
                and not _NURSING_INTERRUPTION_RE.search(clauses[k - 1])
                and _NURSING_ROUTE_CUE_RE.search(clauses[k - 1])
            ):
                start_idx = k - 1
            end_idx = k
            for nxt in range(k + 1, len(clauses)):
                if _extract_clock_times(clauses[nxt]):
                    break
                end_idx = nxt
            units.append("，".join(clauses[start_idx : end_idx + 1]))

        if matched_single:
            continue

        # 2) 引文自身跨越同句相邻逗号分句：仅截取覆盖该引文的最小连续分句切片，不外扩到同句其他时点事件
        found_slice = False
        for start_idx in range(len(clauses_raw)):
            for end_idx in range(start_idx + 1, len(clauses_raw)):
                candidate_raw = "".join(clauses_raw[start_idx : end_idx + 1])
                if clean_quote in re.sub(r"\s+", "", candidate_raw):
                    tail_idx = end_idx
                    for nxt in range(end_idx + 1, len(clauses)):
                        if _extract_clock_times(clauses[nxt]):
                            break
                        tail_idx = nxt
                    units.append("，".join(clauses[start_idx : tail_idx + 1]))
                    found_slice = True
                    break
            if found_slice:
                break
        if not found_slice:
            units.append("，".join(clauses))

    if units:
        return units

    # 3) 跨句引文：仅在保留原始标点的相邻句最小窗口中定位；若仍无法定位则失败闭合返回空列表，绝不回退为裸短引文
    for win_len in (2, 3):
        for i in range(len(raw_sentences) - win_len + 1):
            window = "".join(raw_sentences[i : i + win_len])
            if clean_quote in re.sub(r"\s+", "", window):
                return [window]
    return []


def _nursing_text_proves_drug_execution(
    field_text: str,
    drug_keywords: Sequence[str],
    *,
    requires_completion: bool = True,
    claim_mentions_today: bool = False,
    claim_times: Sequence[str] = (),
    fallback_event_times: Sequence[str] = (),
    note_date: date | None = None,
) -> bool:
    """程序侧单事件安全底线核验：分句级绑定药名、执行时点与执行状态，草稿声称明确时点时必须存在匹配的护理原文或记录时间证据。"""
    if not field_text:
        return False
    fallback_times = tuple(fallback_event_times)
    for raw_sent in re.split(r"[。；;！？\n]+", field_text):
        sent = raw_sent.strip()
        if not sent:
            continue
        if claim_mentions_today and note_date is not None:
            sent_dates = _clause_explicit_dates(sent, note_date.year)
            if sent_dates and note_date not in sent_dates:
                continue

        clauses = [c.strip() for c in re.split(r"[，,]+", sent) if c.strip()]
        if not clauses:
            continue

        # 预先按从左到右计算每个分句的有效时钟（本分句显式时钟优先，否则继承最近前序时钟）
        clause_effective_times: list[tuple[str, ...]] = []
        active_time: tuple[str, ...] = ()
        for clause in clauses:
            c_times = _extract_clock_times(clause)
            if c_times:
                active_time = c_times
            clause_effective_times.append(c_times or active_time)

        # 1) 同分句直接同现：同分句含目标药名 + 匹配时钟 + 与主张匹配的肯定动作（若主张已完成，必须有明确完成词），
        #    且该分句及同句后续分句不得出现暂停/中断/未完成
        for idx, clause in enumerate(clauses):
            if _NURSING_DRUG_NEGATION_RE.search(clause) or _NURSING_INTERRUPTION_RE.search(clause):
                continue
            if claim_times:
                eff_times = clause_effective_times[idx] or fallback_times
                if not eff_times or not set(claim_times).intersection(eff_times):
                    continue
            if drug_keywords and not _segment_mentions_any_drug(clause, drug_keywords):
                continue
            has_action = (
                _has_affirmative_completion(clause) and bool(_NURSING_ROUTE_CUE_RE.search(clause) or _has_affirmative_nursing_exec(clause))
                if requires_completion
                else _has_affirmative_nursing_exec(clause)
            )
            if not has_action:
                continue
            # 同一句子后续若出现任何暂停/中断/停止/未完成，采取安全闭合（fail-closed）不判已完成
            if any(_NURSING_INTERRUPTION_RE.search(later) for later in clauses[idx + 1 :]):
                continue
            return True

        # 2) 同句紧邻续接（如“09:00 予头孢曲松静滴，09:45 输注完毕”）：
        #    前分句含目标药名+给药途径且无否定/中断；后分句含肯定完成词、无否定/中断、且剥离时间与固定动作词后不得残留其他药名/主语；
        #    双分句时钟须与主张时钟兼容且同句后续分句不得出现暂停/中断
        if drug_keywords and len(clauses) >= 2:
            for idx in range(len(clauses) - 1):
                c1 = clauses[idx]
                c2 = clauses[idx + 1]
                if (
                    _NURSING_DRUG_NEGATION_RE.search(c1)
                    or _NURSING_INTERRUPTION_RE.search(c1)
                    or _NURSING_DRUG_NEGATION_RE.search(c2)
                    or _NURSING_INTERRUPTION_RE.search(c2)
                ):
                    continue
                if claim_times:
                    pair_times = _extract_clock_times(f"{c1} {c2}") or clause_effective_times[idx] or fallback_times
                    if not pair_times or not set(claim_times).intersection(pair_times):
                        continue
                if not (_segment_mentions_any_drug(c1, drug_keywords) and _NURSING_ROUTE_CUE_RE.search(c1)):
                    continue
                if requires_completion:
                    if not _has_affirmative_completion(c2):
                        continue
                elif not _has_affirmative_nursing_exec(c2):
                    continue
                if _continuation_mentions_foreign_subject(c2, drug_keywords):
                    continue
                if any(_NURSING_INTERRUPTION_RE.search(later) for later in clauses[idx + 2 :]):
                    continue
                return True

    return False


def _nursing_item_proves_drug_execution(
    nursing_item: DailyNoteSourceItem,
    drug_keywords: Sequence[str],
    *,
    requires_completion: bool = True,
    claim_mentions_today: bool = False,
    claim_times: Sequence[str] = (),
    note_date: date | None = None,
) -> bool:
    """按单个给药事件核验护理记录：药名、执行时点与肯定执行状态须归属同一事件，排除开始/暂停/中断/他药替代证明。"""
    if claim_mentions_today and note_date is not None:
        ev_dt = parse_time(nursing_item.event_time)
        if ev_dt is not None and ev_dt.date() != note_date:
            return False

    # 优先以完整 raw_text 逐句核验；仅当 raw_text 为空时回退 summary
    primary_text = str(nursing_item.raw_text or "").strip() or str(nursing_item.summary or "").strip()
    fallback_event_times = (
        ()
        if _extract_clock_times(primary_text)
        else _extract_clock_times(str(nursing_item.event_time or ""))
    )
    return _nursing_text_proves_drug_execution(
        primary_text,
        drug_keywords,
        requires_completion=requires_completion,
        claim_mentions_today=claim_mentions_today,
        claim_times=claim_times,
        fallback_event_times=fallback_event_times,
        note_date=note_date,
    )


def _match_evidence_entries_for_claim(
    *,
    para_idx: int,
    clause: str,
    drug_keywords: Sequence[str],
    claim_times: Sequence[str],
    medication_execution_evidence: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """严格按单个给药主张（段落 + 单个药物组 + 结构化时点）筛选对应证据，严禁跨分句/跨药/空药名误配，也不把 evidence_quote 中其他时钟混入已有 evidence_time。"""
    compact_clause = re.sub(r"\s+", "", str(clause or "")).lower()
    matched: list[Mapping[str, Any]] = []
    for entry in medication_execution_evidence:
        ep_idx = entry.get("paragraph_index")
        if ep_idx is not None and ep_idx != para_idx:
            continue
        if entry.get("failure_entry"):
            matched.append(entry)
            continue
        e_drug = str(entry.get("drug_name") or "").strip()
        if drug_keywords:
            if not e_drug or not _drug_matches_group(e_drug, drug_keywords):
                continue
        elif e_drug:
            if not any(v.lower() in compact_clause for v in _normalize_drug_token(e_drug)):
                continue

        if claim_times:
            # 优先使用模型显式标注的 claim_time 或 evidence_time；仅当二者均为空时才看引文时钟，严禁用引文中开始时间掩盖 evidence_time 冲突
            model_claim_times = _extract_clock_times(str(entry.get("claim_time") or ""))
            model_ev_times = _extract_clock_times(str(entry.get("evidence_time") or ""))
            ref_times = model_claim_times or model_ev_times or _extract_clock_times(str(entry.get("evidence_quote") or ""))
            if ref_times and not set(claim_times).intersection(ref_times):
                continue
        matched.append(entry)
    return matched


_MED_STATUS_LABELS: Mapping[str, str] = {
    "ordered": "仅已开立",
    "started": "仅开始执行",
    "in_progress": "执行中",
    "paused": "已暂停",
    "interrupted": "已中断",
    "not_executed": "未执行",
}


def _verify_single_evidence_entry_grounding(
    entry: Mapping[str, Any],
    *,
    cited_nursing_by_id: Mapping[str, DailyNoteSourceItem],
    cited_order_by_id: Mapping[str, DailyNoteSourceItem] = {},
    note_date: date,
    paragraph_text: str = "",
    drug_keywords: Sequence[str] = (),
    claim_times: Sequence[str] = (),
    requires_completion: bool | None = None,
    claim_mentions_today: bool = False,
) -> tuple[bool, str, bool]:
    """纯确定性证据验真（绝不用关键词重判独立复核 LLM 已确认的医学语义）：
    返回 (is_valid, failure_reason, needs_independent_verifier)。
    确定性程序核验：Schema/类型合法性、失败闭合条目、模型明确否定结论、状态枚举兼容性、source_id 白名单、
    claim_text 与最终草稿正文及时间对齐、逐字原文引文定位、药物身份归属、结构化日期/时间一致性与多时点先后顺序。
    """
    schema_error = str(entry.get("schema_error") or "").strip()
    if schema_error:
        return False, f"模型返回用药核验结构非法（{schema_error}），请医师人工核实", False

    reason = str(entry.get("reason") or "").strip()
    if entry.get("failure_entry"):
        return False, reason or "用药执行语义核验未完成，请医师对照护理执行单人工核实", False

    same_event = entry.get("same_drug_event")
    supports = entry.get("supports_claim")
    if same_event is False or supports is False:
        return False, reason or "语义复核提示护理记录不支持该药物已执行完成", False

    e_claim_status = str(entry.get("claim_status") or "").strip().lower()
    ev_status = str(entry.get("evidence_status") or "").strip().lower()

    # 若草稿如实陈述“未执行/暂停/中断/仅已开立”（并非声称已执行或已完成），与取材状态一致且引文真实时应放行
    non_exec_claim_statuses = {"ordered", "not_executed", "paused", "interrupted"}
    is_non_exec_claim = (requires_completion is None or requires_completion is False) and (
        e_claim_status in non_exec_claim_statuses
    )

    need_complete = (
        requires_completion
        if requires_completion is not None
        else (e_claim_status == "completed" or not e_claim_status)
    )
    if is_non_exec_claim:
        if ev_status not in _VALID_MED_EXECUTION_STATUSES:
            return False, "缺少有效的执行状态（evidence_status），请医师人工核实", False
        same_group = (
            e_claim_status == ev_status
            or (e_claim_status in {"paused", "interrupted"} and ev_status in {"paused", "interrupted"})
        )
        if not same_group:
            return (
                False,
                f"取材语义状态为「{_MED_STATUS_LABELS.get(ev_status, ev_status)}」，与草稿陈述状态不符",
                False,
            )
    elif need_complete and ev_status != "completed":
        if ev_status:
            return (
                False,
                f"护理记录语义状态为「{_MED_STATUS_LABELS.get(ev_status, ev_status)}」，不可表述为已完成",
                False,
            )
        return False, "缺少有效的护理执行状态（evidence_status），请医师人工核实", False
    elif not need_complete and ev_status in non_exec_claim_statuses:
        return (
            False,
            f"护理记录语义状态为「{_MED_STATUS_LABELS.get(ev_status, ev_status)}」，不支持已执行表述",
            False,
        )
    elif not need_complete and ev_status not in {"started", "in_progress", "completed"}:
        return False, "缺少有效的护理执行状态（evidence_status），请医师人工核实", False

    sid = str(entry.get("source_id") or "").strip()
    nursing_item = cited_nursing_by_id.get(sid)
    if nursing_item is None:
        if is_non_exec_claim and e_claim_status == "ordered" and sid in cited_order_by_id:
            nursing_item = cited_order_by_id[sid]
        else:
            return False, "所引护理记录不在已勾选有效取材范围内（医嘱不能证明已执行）", False

    if claim_mentions_today and note_date is not None:
        ev_dt = parse_time(nursing_item.event_time)
        if ev_dt is not None and ev_dt.date() != note_date:
            return False, "所引护理记录日期与今日不符", False

    # 校验 claim_text 与最终呈现草稿正文及 claim_time 的一致性（严禁模型填假 claim_time 掩盖草稿中的真实错误时钟）
    raw_claim_text = str(entry.get("claim_text") or "").strip()
    claim_text_times: tuple[str, ...] = ()
    if raw_claim_text:
        if paragraph_text:
            compact_para = re.sub(r"\s+", "", paragraph_text)
            compact_ct = re.sub(r"\s+", "", raw_claim_text)
            if len(compact_ct) >= 4 and compact_ct not in compact_para:
                return False, "模型返回 claim_text 与最终展示草稿正文不一致", False
        claim_text_times = _extract_clock_times(raw_claim_text)

    model_claim_times = _extract_clock_times(str(entry.get("claim_time") or ""))
    if claim_text_times and model_claim_times and not set(claim_text_times).intersection(model_claim_times):
        return False, "模型标注的 claim_time 与草稿原句中的给药时钟不一致", False

    from_verifier = bool(entry.get("from_verifier"))
    verifier_confirmed_completed = bool(
        from_verifier and supports is True and same_event is True and ev_status == "completed"
    )

    quote = str(entry.get("evidence_quote") or "").strip()
    # 反自证冲突核验：仅对未经独立复核确认的起草模型自证条目检查原文暂停/中断/否定字面冲突；
    # 对已由独立语义复核 LLM 明确确认无中断/已完成的条目（如“输注全程无中断，顺利完成”），不再以“中断”子串覆盖模型语义
    if (
        not is_non_exec_claim
        and not verifier_confirmed_completed
        and (_NURSING_DRUG_NEGATION_RE.search(quote) or _NURSING_INTERRUPTION_RE.search(quote))
    ):
        return False, "所引护理原文包含否定、暂停或中断表述，不可证明已完成", False

    event_units = _locate_quote_event_units(quote, nursing_item)
    if not event_units:
        return False, "模型引文未在所引护理记录原文中逐字命中", False

    e_drug = str(entry.get("drug_name") or "").strip()
    verify_keywords = _normalize_drug_token(e_drug) if e_drug else tuple(drug_keywords)
    model_ev_times = _extract_clock_times(str(entry.get("evidence_time") or ""))
    # 同句多个时点可共享草稿原句，但每条结构化主张只能绑定本次事件，不能借用同句其他时钟。
    if len(set(model_claim_times)) > 1 or len(set(model_ev_times)) > 1:
        return False, "单条给药证据包含多个时点，请逐次核实", False
    if claim_times and model_claim_times and not set(claim_times).intersection(model_claim_times):
        return False, "模型标注的给药时点与当前核验事件不符", False
    effective_claim_times = model_claim_times or tuple(claim_times) or claim_text_times

    # 结构化时间直接冲突：草稿/主张时钟与模型给出的 evidence_time 不一致
    if effective_claim_times and model_ev_times and not set(effective_claim_times).intersection(model_ev_times):
        return False, "护理记录执行时点（evidence_time）与草稿声称时点不符", False

    raw_has_clock_times = bool(_extract_clock_times(str(nursing_item.raw_text or "")))
    fallback_event_times = (
        () if raw_has_clock_times else _extract_clock_times(str(nursing_item.event_time or ""))
    )

    ev_time_role = str(entry.get("evidence_time_role") or "").strip().lower()
    needs_escalation = False
    last_reason = "对应给药事件原文未证实该药物在对应时点已完成执行"

    for ev_unit in event_units:
        # 1) 未经独立复核确认时，若完整事件句含否定/暂停/中断则禁止自证放行
        if (
            not is_non_exec_claim
            and not verifier_confirmed_completed
            and (_NURSING_DRUG_NEGATION_RE.search(ev_unit) or _NURSING_INTERRUPTION_RE.search(ev_unit))
        ):
            last_reason = "所引护理原文完整事件句包含否定、暂停或中断表述，与已完成结论冲突"
            continue
        # 2) 日期一致性
        if claim_mentions_today and note_date is not None:
            sent_dates = _clause_explicit_dates(ev_unit, note_date.year)
            if sent_dates and note_date not in sent_dates:
                last_reason = "所引护理原文日期与今日不符"
                continue
        # 3) 药物身份归属核验（防止跨药错引）
        if verify_keywords and not _segment_mentions_any_drug(ev_unit, verify_keywords):
            last_reason = "所引护理原文事件句未包含对应目标药物"
            continue
        # 4) 格式标准化时钟核验与多时点先后顺序护栏
        ev_unit_times = _extract_clock_times(ev_unit) or fallback_event_times
        if model_ev_times and ev_unit_times and not set(model_ev_times).intersection(ev_unit_times):
            last_reason = "模型标注的 evidence_time 与护理原文完整事件句时钟不符"
            continue
        if effective_claim_times:
            if not ev_unit_times or not set(effective_claim_times).intersection(ev_unit_times):
                last_reason = "所引护理原文缺少与草稿声称时点一致的时间证据"
                continue
            if need_complete and len(ev_unit_times) >= 2:
                # 同一护理事件含多个有序时钟（如“09:00 开始静滴，10:00 输注完毕”）：
                # 缺失 evidence_time 或草稿将较早时钟声称为完成时点，须由独立复核确认，未确认前严禁自动放行
                if not model_ev_times:
                    last_reason = "所引护理事件含多个时点但缺少明确完成时间标注，请核实开始与完成时间"
                    needs_escalation = True
                    continue
                latest_unit_time = max(ev_unit_times)
                if all(ct < latest_unit_time for ct in effective_claim_times):
                    if not (from_verifier and supports is True and ev_time_role == "completion"):
                        last_reason = "草稿声称完成时间早于同一护理事件的最终完成时间，请核实开始时间与完成时间"
                        needs_escalation = True
                        continue
        return True, "", False

    return False, last_reason, needs_escalation


def _find_uncovered_drug_sentence_events(
    text: str,
    *,
    known_drugs: Sequence[str],
    cited_nursing_by_id: Mapping[str, DailyNoteSourceItem],
    entries: Sequence[Mapping[str, Any]],
) -> list[tuple[str, tuple[str, ...], str]]:
    """按句/分句级核对最终草稿中每一处已知药物提及是否均被结构化证据逐事件覆盖（防止同药多次给药仅核验一次就全段放行）。

    纯结构化覆盖核验：
    - 仅以取材中提取的已知药名及证据中已出现药名为追踪对象，不依赖同义词表；
    - 显式暂停/否定分句不强制要求 completed 证据；
    - 若证据携带 claim_text，则仅覆盖与 claim_text 重叠的句/分句；分句中的每个时钟均须有独立依据，重复条目不能补足缺失时点。
    """
    tracked: list[str] = []
    seen_low: set[str] = set()
    for raw_d in (*known_drugs, *(str(e.get("drug_name") or "").strip() for e in entries)):
        d = str(raw_d or "").strip()
        if len(d) < 2:
            continue
        low = d.lower()
        if low not in seen_low:
            seen_low.add(low)
            tracked.append(d)
    if not tracked:
        return []

    valid_entries = [
        e for e in entries if not e.get("failure_entry") and not e.get("schema_error")
    ]
    uncovered: list[tuple[str, tuple[str, ...], str]] = []

    for raw_sent in re.split(r"[。；;！？\n]+", str(text or "")):
        sent = raw_sent.strip()
        if not sent:
            continue
        compact_sent = re.sub(r"\s+", "", sent)
        clauses = [c.strip() for c in re.split(r"[，,]+", sent) if c.strip()]
        if not clauses:
            continue

        for c_idx, clause in enumerate(clauses):
            # 跳过明确陈述暂停/否定/中断的分句（避免如实陈述“09:00头孢曲松因皮疹暂停，10:00头孢曲松已静滴完成”误报漏覆盖）
            if _NURSING_DRUG_NEGATION_RE.search(clause) or _NURSING_INTERRUPTION_RE.search(clause):
                continue
            seg_times = _extract_clock_times(clause)
            if not seg_times and c_idx > 0:
                # 兼容纯时间前置逗号分句（如“09:00，头孢曲松已输毕”）
                prev_c = clauses[c_idx - 1]
                prev_times = _extract_clock_times(prev_c)
                if prev_times:
                    t_strip = re.sub(r"于?\s*\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?", " ", prev_c)
                    t_strip = re.sub(r"于?\s*\d{1,2}\s*[时点]\s*(?:半|\d{1,2}\s*分?)?", " ", t_strip)
                    t_strip = _PURE_TIME_LEAD_IN_STOP_RE.sub(" ", t_strip)
                    if not re.sub(r"[\s，,；;。！？、：:()（）\[\]【】]+", "", t_strip):
                        seg_times = prev_times

            compact_clause = re.sub(r"\s+", "", clause)
            for drug in tracked:
                drug_variants = _normalize_drug_token(drug)
                if not drug_variants or not _segment_mentions_any_drug(clause, drug_variants):
                    continue

                missing_times = set(seg_times)
                covered = False
                for e in valid_entries:
                    e_drug = str(e.get("drug_name") or "").strip()
                    if not e_drug or not _drug_matches_group(e_drug, drug_variants):
                        continue
                    e_ct = re.sub(r"\s+", "", str(e.get("claim_text") or ""))
                    if e_ct:
                        # 证据明确标注 claim_text 时，只允许覆盖与该原句实际重叠的句/分句
                        ct_clean = re.sub(r"[。；;！？，,]+$", "", e_ct)
                        if (
                            compact_clause not in e_ct
                            and ct_clean not in compact_sent
                            and compact_sent not in e_ct
                        ):
                            continue
                    if seg_times:
                        e_times = (
                            _extract_clock_times(str(e.get("claim_time") or ""))
                            or _extract_clock_times(str(e.get("evidence_time") or ""))
                            or _extract_clock_times(str(e.get("evidence_quote") or ""))
                        )
                        if not e_times:
                            # 短引文可能省略时钟。仅从所引护理记录命中的原文恢复，不从草稿自证。
                            source = cited_nursing_by_id.get(str(e.get("source_id") or ""))
                            if source is not None:
                                units = _locate_quote_event_units(str(e.get("evidence_quote") or ""), source)
                                e_times = _extract_clock_times("；".join(units))
                        # 一条证据至多覆盖一个明确时点，含多个时钟的整段引文不能包办全部事件。
                        if len(set(e_times)) != 1:
                            continue
                        missing_times.discard(e_times[0])
                        if missing_times:
                            continue
                    covered = True
                    break
                if not covered:
                    uncovered.append((drug, tuple(t for t in seg_times if t in missing_times), clause))
    return uncovered


def _effective_unit_requires_completion(
    *,
    requires_completion: bool,
    unit_times: Sequence[str],
    all_claim_times: Sequence[str],
    matched_entries: Sequence[Mapping[str, Any]],
) -> bool:
    """当同一给药句同时包含较早开始时点与较晚完成时点（如“09:00开始静滴，10:00输注完毕”），
    且 LLM 已明确将该较早时点标注为 started/in_progress 时，尊重 LLM 对开始时点的语义划分，不强行按“完毕”要求较早时点为 completed。
    """
    if not requires_completion:
        return False
    if len(all_claim_times) >= 2 and unit_times and matched_entries:
        latest_claim_time = max(all_claim_times)
        if all(t < latest_claim_time for t in unit_times):
            explicit_statuses = {
                str(e.get("claim_status") or "").strip().lower()
                for e in matched_entries
                if not e.get("failure_entry")
            }
            if explicit_statuses and explicit_statuses.issubset({"started", "in_progress"}):
                return False
    return True


def _evaluate_llm_medication_evidence_for_claim(
    *,
    para_idx: int,
    clause: str,
    drug_keywords: Sequence[str],
    claim_times: Sequence[str],
    all_claim_times: Sequence[str] = (),
    requires_completion: bool,
    claim_mentions_today: bool,
    note_date: date,
    cited_nursing_by_id: Mapping[str, DailyNoteSourceItem],
    medication_execution_evidence: Sequence[Mapping[str, Any]],
) -> tuple[bool | None, str]:
    """按单个给药事件顺序无关地汇总所有匹配证据，调用纯确定性验真函数核实：
    - 严禁遇首条肯定证据提前返回成功，结果完全与 LLM 返回顺序无关；
    - 任一匹配证据指示否定/暂停/中断/非同药/冲突/验真失败 -> 必拦截标待核实；
    - 仅当所有匹配证据无冲突且至少存在 1 条通过确定性验真的肯定证据时返回 (True, '')；
    - 无匹配条目时返回 (None, '')。
    """
    if not medication_execution_evidence:
        return None, ""

    matched_entries = _match_evidence_entries_for_claim(
        para_idx=para_idx,
        clause=clause,
        drug_keywords=drug_keywords,
        claim_times=claim_times,
        medication_execution_evidence=medication_execution_evidence,
    )
    if not matched_entries:
        return None, ""

    effective_requires_completion = _effective_unit_requires_completion(
        requires_completion=requires_completion,
        unit_times=claim_times,
        all_claim_times=all_claim_times or claim_times,
        matched_entries=matched_entries,
    )

    negative_reasons: list[str] = []
    valid_positive_count = 0

    for entry in matched_entries:
        ok, fail_reason, _needs_esc = _verify_single_evidence_entry_grounding(
            entry,
            cited_nursing_by_id=cited_nursing_by_id,
            note_date=note_date,
            drug_keywords=drug_keywords,
            claim_times=claim_times,
            requires_completion=effective_requires_completion,
            claim_mentions_today=claim_mentions_today,
        )
        if ok:
            valid_positive_count += 1
        else:
            negative_reasons.append(fail_reason)

    if negative_reasons:
        return False, negative_reasons[0]
    if valid_positive_count > 0:
        return True, ""
    return False, "所引护理记录缺少与草稿一致的同药原文执行证据"


async def _verify_ambiguous_medication_executions_with_llm(
    *,
    paragraphs: Sequence[Mapping[str, Any]],
    allowed_source_ids: Sequence[str],
    catalog_by_id: Mapping[str, DailyNoteSourceItem],
    existing_evidence: Sequence[Mapping[str, Any]],
    bundle: _PreparedContextBundle,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str],
    llm_caller: Callable[..., Any] | Any | None,
    timeout_seconds: float,
    primary_no_med_claims: bool = False,
    target_paragraph_index: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, set[int]]:
    """整篇病程批量用药执行语义核验（严格遵循 AGENTS.md 医学语义原则）：
    - 统一覆盖引用护理执行类或医嘱类取材的段落（零正则预筛跳过，绝不漏放“已输毕”等同义词）；
    - 完整保留安全给药时钟且提高核验正文长度上限至 4,000 字；若脱敏或长度截断丢失关键信息则严格失败闭合；
    - 按句/分句级核对已知药物与时点覆盖，防止同药多次给药仅核验一次即放行；
    - 严格校验段号与布尔类型，缺 verdicts / 空 verdicts / 缺段号 / 类型非法一律失败闭合。
    """
    allowed_set = set(allowed_source_ids)
    batch_items: list[dict[str, Any]] = []
    batch_para_indices: set[int] = set()
    para_had_primary_claims: dict[int, bool] = {}
    pre_failed_entries: list[dict[str, Any]] = []

    def _fail_closed_para(para_idx: int, reason: str) -> dict[str, Any]:
        return {
            "paragraph_index": para_idx,
            "claim_text": "",
            "drug_name": "",
            "claim_status": "completed",
            "claim_time": "",
            "claim_time_role": "",
            "source_id": "",
            "evidence_quote": "",
            "evidence_status": "",
            "evidence_time": "",
            "evidence_time_role": "",
            "same_drug_event": False,
            "supports_claim": False,
            "reason": reason,
            "from_verifier": True,
            "failure_entry": True,
            "schema_error": "",
        }

    max_verify_para_chars = 4000
    max_verify_source_chars = 2400

    for idx, raw_para in enumerate(paragraphs):
        if target_paragraph_index is not None and idx != target_paragraph_index:
            continue
        text = str(raw_para.get("text") or "").strip()
        if not text:
            continue
        valid_cids = [
            str(cid).strip()
            for cid in (raw_para.get("citation_ids") or ())
            if str(cid or "").strip() in allowed_set and str(cid or "").strip() in catalog_by_id
        ]
        cited_items = [catalog_by_id[cid] for cid in valid_cids]
        cited_nursing = [item for item in cited_items if item.table in _EXECUTION_PROOF_TABLES]
        cited_orders = [item for item in cited_items if item.is_order_only]
        if not cited_nursing and not cited_orders:
            continue

        cited_nursing_by_id = {n.source_id: n for n in cited_nursing}
        cited_order_by_id = {o.source_id: o for o in cited_orders}
        cited_nursing_ids = set(cited_nursing_by_id.keys())

        # 严格按明确 paragraph_index == idx 匹配主模型证据（绝不把缺段号证据广播到其他段落）
        para_existing = [
            e
            for e in existing_evidence
            if e.get("paragraph_index") == idx and not e.get("failure_entry")
        ]
        para_had_primary_claims[idx] = bool(para_existing)

        spans = _iter_medication_claim_spans(
            text,
            cited_order_items=cited_orders,
            cited_nursing_items=cited_nursing,
        )

        # 仅引用医嘱类取材（无护理执行记录）：
        # - 若已命中显式执行表述（如“已静滴完成”），Step 2B 即可确定性拦截，无需额外调模型；
        # - 若主模型已显式声明 no_medication_execution_claims=true 或全部证据均为 ordered 状态，复用 1 次调用；
        # - 否则（如“已输毕”未命中正则且主模型未声明无执行主张）必须送入独立批量语义核验 LLM，严禁静默放行！
        if not cited_nursing:
            if spans:
                continue
            if para_existing:
                continue
            if primary_no_med_claims:
                continue
            need_verify_para = True
            escalation_notes = ["仅引用医嘱取材且主模型未声明无给药执行主张，须经独立语义核验确认未误写已执行"]
        else:
            need_verify_para = False
            escalation_notes = []

            if not para_existing:
                # 零正则预筛：主模型未给出该护理引用段的结构化用药证据时，无条件送入 LLM 批量语义核验
                need_verify_para = True
                escalation_notes.append("主模型未返回该护理引用段落的结构化用药执行证据，需完整语义核验")
            else:
                has_grounding_failure = False
                for claim in spans:
                    claim_span = claim["claim_span"]
                    drug_groups = claim["drug_groups"]
                    claim_times = claim["claim_times"]
                    requires_completion = claim["requires_completion"]
                    claim_mentions_today = claim["claim_mentions_today"]
                    for unit_drug_group, unit_times in _expand_medication_claim_units(drug_groups, claim_times):
                        matched_existing = _match_evidence_entries_for_claim(
                            para_idx=idx,
                            clause=claim_span,
                            drug_keywords=unit_drug_group,
                            claim_times=unit_times,
                            medication_execution_evidence=para_existing,
                        )
                        covered_entries = [
                            e
                            for e in matched_existing
                            if bool(e.get("evidence_status"))
                            and not e.get("schema_error")
                            and str(e.get("source_id") or "").strip() in cited_nursing_ids
                        ]
                        if not covered_entries:
                            need_verify_para = True
                            escalation_notes.append(
                                f"主模型证据未覆盖原子主张（药物={unit_drug_group[0] if unit_drug_group else '未明'}, 时点={list(unit_times)}）"
                            )
                            continue
                        unit_req_comp = _effective_unit_requires_completion(
                            requires_completion=requires_completion,
                            unit_times=unit_times,
                            all_claim_times=claim_times,
                            matched_entries=covered_entries,
                        )
                        for ce in covered_entries:
                            grounded, _reason, needs_esc = _verify_single_evidence_entry_grounding(
                                ce,
                                cited_nursing_by_id=cited_nursing_by_id,
                                cited_order_by_id=cited_order_by_id,
                                note_date=bundle.note_date,
                                paragraph_text=text,
                                drug_keywords=unit_drug_group,
                                claim_times=unit_times,
                                requires_completion=unit_req_comp,
                                claim_mentions_today=claim_mentions_today,
                            )
                            if needs_esc:
                                need_verify_para = True
                                escalation_notes.append(_reason)
                            elif not grounded:
                                has_grounding_failure = True

                # 句/分句级防漏覆盖：即使草稿使用同义表述（如“09:00 头孢曲松已输毕。10:00 头孢曲松已输毕。”），
                # 逐句核查每处已知药物与时点是否均已被主模型证据覆盖
                known_drugs = _collect_known_drug_tokens_from_sources([*cited_orders, *cited_nursing])
                uncovered_events = _find_uncovered_drug_sentence_events(
                    text,
                    known_drugs=known_drugs,
                    cited_nursing_by_id=cited_nursing_by_id,
                    entries=para_existing,
                )
                # 已有无法通过原文验真的证据时，最终核验仍会拦截，勿仅为补齐时钟重复请求。
                if uncovered_events and not has_grounding_failure:
                    need_verify_para = True
                    first_d, first_ts, _ = uncovered_events[0]
                    escalation_notes.append(
                        f"草稿存在未被主模型逐事件覆盖的药物陈述（药物={first_d}, 时点={list(first_ts)}）"
                    )

                if not spans:
                    para_times = _extract_clock_times(text)
                    for ce in para_existing:
                        ce_claim_times = _extract_clock_times(str(ce.get("claim_time") or ""))
                        check_times = ce_claim_times or (para_times if len(para_times) == 1 else ())
                        _ok, _reason, needs_esc = _verify_single_evidence_entry_grounding(
                            ce,
                            cited_nursing_by_id=cited_nursing_by_id,
                            cited_order_by_id=cited_order_by_id,
                            note_date=bundle.note_date,
                            paragraph_text=text,
                            claim_times=check_times,
                        )
                        if needs_esc:
                            need_verify_para = True
                            escalation_notes.append(_reason)

        if not need_verify_para:
            continue

        # 完整脱敏后再核验：绝不静默截断草稿尾部或丢失安全时钟；若确因超长截断或时钟丢失 -> 失败闭合标待核实
        redacted_full = _redact_daily_note_text(
            text,
            admission_dt=bundle.admission_dt,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )
        if len(redacted_full) > max_verify_para_chars:
            pre_failed_entries.append(
                _fail_closed_para(idx, "该段落超过语义核验安全长度上限，未能完整送入模型核验，请医师人工核实")
            )
            continue
        orig_clocks = set(_extract_clock_times(text))
        sent_clocks = set(_extract_clock_times(redacted_full))
        if orig_clocks - sent_clocks:
            pre_failed_entries.append(
                _fail_closed_para(idx, "脱敏过程丢失段落关键给药时钟，未能完整核验，请医师人工核实")
            )
            continue

        batch_para_indices.add(idx)
        batch_items.append(
            {
                "paragraph_index": idx,
                "paragraph_text": redacted_full,
                "primary_evidence": [
                    {
                        "claim_text": _redact_full_then_truncate(
                            str(e.get("claim_text") or ""),
                            max_chars=400,
                            admission_dt=bundle.admission_dt,
                            identities=identities,
                            patient_names=patient_names,
                            staff_names=staff_names,
                        ),
                        "drug_name": str(e.get("drug_name") or ""),
                        "claim_status": str(e.get("claim_status") or ""),
                        "claim_time": str(e.get("claim_time") or ""),
                        "source_id": str(e.get("source_id") or ""),
                        "evidence_quote": _redact_full_then_truncate(
                            str(e.get("evidence_quote") or ""),
                            max_chars=400,
                            admission_dt=bundle.admission_dt,
                            identities=identities,
                            patient_names=patient_names,
                            staff_names=staff_names,
                        ),
                        "evidence_status": str(e.get("evidence_status") or ""),
                        "evidence_time": str(e.get("evidence_time") or ""),
                    }
                    for e in para_existing
                ],
                "escalation_notes": escalation_notes[:4],
                "nursing_sources": [
                    {
                        "source_id": n.source_id,
                        "event_time": n.event_time,
                        "text": _redact_full_then_truncate(
                            n.raw_text,
                            max_chars=max_verify_source_chars,
                            admission_dt=bundle.admission_dt,
                            identities=identities,
                            patient_names=patient_names,
                            staff_names=staff_names,
                        ),
                    }
                    for n in cited_nursing
                ],
                "order_sources": [
                    {
                        "source_id": o.source_id,
                        "event_time": o.event_time,
                        "is_order_only": True,
                        "text": _redact_full_then_truncate(
                            o.raw_text,
                            max_chars=max_verify_source_chars,
                            admission_dt=bundle.admission_dt,
                            identities=identities,
                            patient_names=patient_names,
                            staff_names=staff_names,
                        ),
                    }
                    for o in cited_orders
                ],
            }
        )

    if not batch_items:
        return [*existing_evidence, *pre_failed_entries], None, set()

    verify_prompt = (
        f"[{DAILY_NOTE_SCHEMA_VERSION}|med-exec-semantic-verify-v2]\n"
        "你是临床用药执行语义核验专家。请通读每段完整病程正文（paragraph_text）与对应取材（nursing_sources、order_sources），"
        "基于医学语义逐句识别草稿中所有涉及给药执行的主张（包括“已输毕/已滴注完毕/已用完/已静滴完成/已执行/已给药”等全部同义表达及“9时/9点/九点/09:00”等全部时间表达），"
        "并逐事件判断护理记录原文是否真实支持目标药物、目标动作及对应时点的执行状态。\n"
        "严格遵守：\n"
        "1. evidence_status 仅限七种状态：ordered(已开立)|started(开始执行)|in_progress(执行中)|paused(暂停)|interrupted(中断)|not_executed(未执行)|completed(执行完成)。\n"
        "2. 若 nursing_sources 为空（仅见 order_sources），开立医嘱绝不能证明已执行或已完成，凡草稿声称已执行/已输毕/已完成者 supports_claim 必须为 false。\n"
        "3. 严格区分给药开始时间与完成时间：如原文“09:00 开始静滴头孢曲松，10:00 输注完毕”，09:00 为 start、10:00 为 completion；草稿将 09:00 写成已完成/已输毕时 supports_claim 必须为 false。\n"
        "4. 同一种药在同段出现多次给药主张时（包括同一句中列出多次给药时点），必须逐时点分别输出 verdict（每条标明准确的 paragraph_index、claim_text、claim_time），严禁仅核验第一条而省略后续主张。\n"
        "5. 严禁以其他药物或不同给药时点的执行完成证明目标主张已完成（same_drug_event 必须为 false）。\n"
        "6. 严禁将仅开始输注、执行中、因不良反应暂停或中断判定为 completed；但原文明确表述“无中断，顺利完成”时应正确理解为 completed。\n"
        "7. evidence_quote 必须从对应 nursing_sources 的 text 中逐字摘录，禁止改写或凭草稿自证。\n"
        "8. 若整批段落确无任何给药执行主张（如仅描述睡眠/切口或仅表述“已开立医嘱”），请仅在确认无给药执行主张时返回 "
        '"no_medication_execution_claims": true 且 verdicts 为空数组；凡存在任何给药执行主张，必须逐项输出 verdicts，且 same_drug_event、supports_claim 必须为严格 JSON 布尔值 true/false。\n'
        "仅输出严格 JSON：\n"
        '{"verdicts":[{"paragraph_index":0,"claim_text":"草稿原句","drug_name":"药物名","claim_status":"completed","claim_time":"09:00",'
        '"source_id":"<source_id>","evidence_quote":"原文逐字摘录","evidence_status":"completed","evidence_time":"10:00",'
        '"evidence_time_role":"completion","same_drug_event":true,"supports_claim":true,"reason":"简短理由"}],'
        '"no_medication_execution_claims":false}\n\n'
        "待核验段落与护理记录：\n"
        + json.dumps({"items": batch_items}, ensure_ascii=False, separators=(",", ":"))
    )
    _verify_outbound_privacy(verify_prompt, identities=identities, staff_names=staff_names)

    try:
        parsed_verify, verify_meta = await _invoke_llm_json(
            verify_prompt,
            llm_caller=llm_caller,
            timeout_seconds=min(timeout_seconds, 25.0),
        )
    except DailyNoteError:
        failed_entries = [
            _fail_closed_para(pidx, "用药执行语义复核调用失败或超时，请医师对照护理执行单人工核实")
            for pidx in sorted(batch_para_indices)
        ]
        return [*existing_evidence, *pre_failed_entries, *failed_entries], None, set()

    verdicts_raw = parsed_verify.get("verdicts")
    no_claims_flag = parsed_verify.get("no_medication_execution_claims", False)
    # 先校验原始数组，避免归一化丢弃无效行后，误将其视为“无执行主张”或完整通过。
    if (
        not isinstance(verdicts_raw, list)
        or any(not isinstance(item, Mapping) for item in verdicts_raw)
        or not isinstance(no_claims_flag, bool)
        or (no_claims_flag and verdicts_raw)
    ):
        failed_entries = [
            _fail_closed_para(pidx, "用药执行语义复核结果格式异常或相互矛盾，请医师人工核实")
            for pidx in sorted(batch_para_indices)
        ]
        return [*existing_evidence, *pre_failed_entries, *failed_entries], verify_meta, set()

    normalized_verdicts = _normalize_medication_execution_evidence(
        verdicts_raw,
        from_verifier=True,
        num_paragraphs=len(paragraphs),
    )

    if not normalized_verdicts:
        if no_claims_flag:
            verified_no_claim: set[int] = set()
            failed_entries = []
            for pidx in sorted(batch_para_indices):
                if para_had_primary_claims.get(pidx):
                    failed_entries.append(
                        _fail_closed_para(pidx, "语义复核返回空 verdicts 与主模型已提取的用药证据冲突，请医师人工核实")
                    )
                else:
                    verified_no_claim.add(pidx)
            return [*existing_evidence, *pre_failed_entries, *failed_entries], verify_meta, verified_no_claim
        failed_entries = [
            _fail_closed_para(pidx, "语义复核返回空 verdicts 且未明确确认无用药执行主张，请医师人工核实")
            for pidx in sorted(batch_para_indices)
        ]
        return [*existing_evidence, *pre_failed_entries, *failed_entries], verify_meta, set()

    # 严格按合法 paragraph_index 核对每段覆盖：缺段号或非法段号的 verdict 绝不能豁免任何段落
    covered_by_verdicts = {
        int(v["paragraph_index"])
        for v in normalized_verdicts
        if isinstance(v.get("paragraph_index"), int) and not v.get("schema_error")
    }
    missing_entries: list[dict[str, Any]] = []
    for pidx in sorted(batch_para_indices):
        if pidx not in covered_by_verdicts:
            missing_entries.append(
                _fail_closed_para(pidx, "语义复核未返回该段落合法的给药执行核验结论（缺少或非法 paragraph_index），请医师人工核实")
            )
    return [*existing_evidence, *pre_failed_entries, *normalized_verdicts, *missing_entries], verify_meta, set()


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
    medication_execution_evidence: Sequence[Mapping[str, Any]] = (),
    from_llm_pipeline: bool = False,
    verified_no_med_claim_paragraphs: Sequence[int] | set[int] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """5 重确定性后置安全巡检（程序强校验，绝不信任模型自称）：

    1. 引用验真：剔除不在医生勾选集合内的非法 citation_ids；
    2. 医嘱≠执行：凡出现给药/输注已执行表述，无论是否引用医嘱，无有效护理执行记录（空引用/非法引用剔除后为空/仅引医嘱或检验/仅引无关护理记录或不同药物护理记录）均自动标 needs_verify=True 与 order_execution_warnings；
    3. 防机械复制：调用 copy_content_similarity.compare_text_segments(yesterday_course_text, draft_text)，
       full >= 0.65 或 coverage >= 0.65 时标 copy_warning=True；
    4. 过期相对日期与术后天数巡检：检测错误术后天数、错误住院天数、沿用昨日“明日/术后第K天”及日期矛盾，填入 relative_date_warnings；
    5. 防编造/篡改体征巡检：从允许来源（医生补充、上级意见与严格 event_time.date()==note_date 的当日非历史取材）提取具体体征数值与单位集合，
       草稿中每处体征数值必须在允许来源的具体数值集合中存在精确匹配，否则写入 fabricated_vitals_warnings 并标 needs_verify=True。
    """
    allowed_set = set(allowed_source_ids)
    checked_paragraphs: list[dict[str, Any]] = []
    invalid_citations_removed: list[str] = []
    order_execution_warnings: list[str] = []
    relative_date_warnings: list[str] = []
    fabricated_vitals_warnings: list[str] = []

    # 构造当日允许来源的具体体征数值集合（严格排除昨日病程、计划摘录、诊断背景与一切早于 note_date 或日期不明的历史取材）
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
    allowed_vitals_by_type: dict[str, dict[tuple[Any, ...], str]] = {
        vital_key: {} for vital_key, _label, _pattern in _VITAL_PATTERNS
    }
    for vital_key, _label, canonical_key, _raw_match, formatted in _extract_vital_observations(evidence_corpus):
        allowed_vitals_by_type[vital_key].setdefault(canonical_key, formatted)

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

        # --- 巡检 2：医嘱≠执行 + LLM 语义结论一等验真（不依赖正则预筛） + 句级事件完整覆盖护栏 ---
        cited_items = [catalog_by_id[cid] for cid in valid_cids]
        cited_nursing_items = [item for item in cited_items if item.table in _EXECUTION_PROOF_TABLES]
        cited_order_items = [item for item in cited_items if item.is_order_only]
        cited_nursing_by_id = {n_item.source_id: n_item for n_item in cited_nursing_items}
        cited_order_by_id = {o_item.source_id: o_item for o_item in cited_order_items}
        para_flagged_med_warning = False

        # 2A) 一等核验全部明确归属本段（paragraph_index == idx）的用药证据；缺段号/非法段号条目绝不充当肯定证据
        para_med_entries = [
            e
            for e in medication_execution_evidence
            if e.get("paragraph_index") == idx
        ]
        unindexed_bad_entries = [
            e
            for e in medication_execution_evidence
            if e.get("paragraph_index") is None and (cited_nursing_items or cited_order_items)
        ]
        if unindexed_bad_entries and not para_flagged_med_warning:
            bad_reason = str(unindexed_bad_entries[0].get("schema_error") or "缺少合法段落编号（paragraph_index）")
            msg = (
                f"第 {idx + 1} 段用药执行语义核验未通过：模型返回结构异常（{bad_reason}），请医师对照护理执行记录人工核实。"
            )
            order_execution_warnings.append(msg)
            _append_verify_reason(para, f"用药执行核验结构异常（{bad_reason}），请核实护理执行记录")
            para_flagged_med_warning = True

        if para_med_entries:
            para_mentions_today = bool(re.search(r"(?:今日|今天|今晨|今早|当日|当天)", text))
            for entry in para_med_entries:
                ok, fail_reason, _needs_esc = _verify_single_evidence_entry_grounding(
                    entry,
                    cited_nursing_by_id=cited_nursing_by_id,
                    cited_order_by_id=cited_order_by_id,
                    note_date=note_date,
                    paragraph_text=text,
                    claim_mentions_today=para_mentions_today,
                )
                if not ok:
                    e_drug = str(entry.get("drug_name") or "").strip()
                    drug_hint = f"对应药物（{e_drug}）的" if e_drug else ""
                    detail_suffix = f"（{fail_reason}）" if fail_reason else ""
                    msg = (
                        f"第 {idx + 1} 段用药执行语义核验未通过：护理记录缺少{drug_hint}有效同药给药执行依据"
                        f"{detail_suffix}，请医师对照护理执行记录人工核实。"
                    )
                    if not para_flagged_med_warning:
                        order_execution_warnings.append(msg)
                        _append_verify_reason(
                            para,
                            f"用药执行核验未通过{detail_suffix}，请核实护理执行记录",
                        )
                        para_flagged_med_warning = True

        # 2B) 句/事件级完整覆盖核对（防止同药多次给药仅核验第一条即放行）+ 来源完整性护栏
        verified_no_claim_set = set(verified_no_med_claim_paragraphs)
        if (
            not para_flagged_med_warning
            and from_llm_pipeline
            and cited_nursing_items
            and idx not in verified_no_claim_set
        ):
            known_drugs = _collect_known_drug_tokens_from_sources([*cited_order_items, *cited_nursing_items])
            uncovered_events = _find_uncovered_drug_sentence_events(
                text,
                known_drugs=known_drugs,
                cited_nursing_by_id=cited_nursing_by_id,
                entries=para_med_entries,
            )
            if uncovered_events:
                u_drug, u_times, _u_clause = uncovered_events[0]
                t_hint = f"（{u_times[0]}）" if u_times else ""
                msg = (
                    f"第 {idx + 1} 段提及药物（{u_drug}）{t_hint}，但用药语义核验未完整覆盖该次给药事件，"
                    "同药多次给药须逐次核验，请医师对照护理执行记录人工核实。"
                )
                order_execution_warnings.append(msg)
                _append_verify_reason(para, f"药物（{u_drug}）{t_hint}缺少逐次核验依据，请核实护理执行记录")
                para_flagged_med_warning = True

        para_verifier_entries = [
            e
            for e in para_med_entries
            if e.get("from_verifier") and not e.get("failure_entry") and not e.get("schema_error")
        ]
        if (
            not para_flagged_med_warning
            and idx not in verified_no_claim_set
            and not (from_llm_pipeline and cited_nursing_items and para_verifier_entries)
        ):
            for claim in _iter_medication_claim_spans(
                text,
                cited_order_items=cited_order_items,
                cited_nursing_items=cited_nursing_items,
            ):
                claim_span = claim["claim_span"]
                phrase = claim["phrase"]
                if not valid_cids:
                    msg = (
                        f"第 {idx + 1} 段出现“{phrase}”，但缺少有效护理执行记录引用（无有效引用依据），"
                        "实际给药执行请以护理执行记录为准。"
                    )
                    order_execution_warnings.append(msg)
                    _append_verify_reason(para, f"出现“{phrase}”但缺少有效护理执行引用，请核实护理执行记录")
                elif not cited_nursing_items:
                    msg = (
                        f"第 {idx + 1} 段仅见医嘱/非执行类取材（无护理执行记录）却出现“{phrase}”，"
                        "开立医嘱不代表已执行，实际给药以护理执行记录为准。"
                    )
                    order_execution_warnings.append(msg)
                    _append_verify_reason(para, f"仅见开立医嘱或非执行类取材却出现“{phrase}”，请核实护理执行记录")
                else:
                    drug_groups = claim["drug_groups"]
                    requires_completion = claim["requires_completion"]
                    claim_mentions_today = claim["claim_mentions_today"]
                    claim_times = claim["claim_times"]
                    claim_units = _expand_medication_claim_units(drug_groups, claim_times)
                    failed_units: list[tuple[tuple[str, ...], tuple[str, ...], str]] = []
                    for unit_drug_group, unit_times in claim_units:
                        llm_verdict, llm_reason = _evaluate_llm_medication_evidence_for_claim(
                            para_idx=idx,
                            clause=claim_span,
                            drug_keywords=unit_drug_group,
                            claim_times=unit_times,
                            all_claim_times=claim_times,
                            requires_completion=requires_completion,
                            claim_mentions_today=claim_mentions_today,
                            note_date=note_date,
                            cited_nursing_by_id=cited_nursing_by_id,
                            medication_execution_evidence=medication_execution_evidence,
                        )
                        if llm_verdict is True:
                            unit_ok = True
                        elif llm_verdict is False:
                            unit_ok = False
                        elif from_llm_pipeline:
                            # LLM 主链中严禁对未被语义证据覆盖的给药主张回退到正则放行
                            unit_ok = False
                            llm_reason = "该给药事件缺少完整的模型语义核验证据，请医师人工核实"
                        else:
                            unit_ok = any(
                                _nursing_item_proves_drug_execution(
                                    n_item,
                                    unit_drug_group,
                                    requires_completion=requires_completion,
                                    claim_mentions_today=claim_mentions_today,
                                    claim_times=unit_times,
                                    note_date=note_date,
                                )
                                for n_item in cited_nursing_items
                            )
                        if not unit_ok:
                            failed_units.append((unit_drug_group, unit_times, llm_reason))
                    if failed_units:
                        first_group, first_times, first_reason = failed_units[0]
                        drug_hint = f"对应药物（{first_group[0]}）的" if first_group else ""
                        time_hint = f"（{first_times[0]}）" if first_times else ""
                        detail_suffix = f"（{first_reason}）" if first_reason else ""
                        msg = (
                            f"第 {idx + 1} 段出现“{phrase}”，所引用的护理记录未包含{drug_hint}{time_hint}有效同药给药执行完成证据"
                            f"{detail_suffix}，多药联合须逐药实证，开始输注、中途暂停或不同时点/他药记录不可作为已完成依据，请核实护理执行记录。"
                        )
                        order_execution_warnings.append(msg)
                        _append_verify_reason(
                            para,
                            f"出现“{phrase}”但护理记录缺少{drug_hint}{time_hint}同药给药执行依据{detail_suffix}，请核实",
                        )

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

        # --- 巡检 5：防编造/篡改生命体征（按具体数值与单位逐项核验）---
        for vital_key, vital_label, canonical_key, matched_vital, formatted_val in _extract_vital_observations(text):
            allowed_values = allowed_vitals_by_type.get(vital_key) or {}
            if canonical_key in allowed_values:
                continue
            if allowed_values:
                expected_preview = "、".join(allowed_values.values())
                msg = (
                    f"第 {idx + 1} 段出现{vital_label}数值“{matched_vital}”（{formatted_val}），"
                    f"与允许来源记录的{vital_label}（{expected_preview}）不匹配，疑似篡改或编造体征，请核实。"
                )
                _append_verify_reason(
                    para,
                    f"{vital_label}数值（{formatted_val}）与允许来源（{expected_preview}）不符，请核实",
                )
            else:
                msg = (
                    f"第 {idx + 1} 段出现{vital_label}数值“{matched_vital}”（{formatted_val}），"
                    f"但勾选取材与医生补充中均未提供{vital_label}记录，疑似编造模板体征，请核实或删除。"
                )
                _append_verify_reason(para, f"疑似无依据编造{vital_label}（{matched_vital}），请核实")
            fabricated_vitals_warnings.append(msg)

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


def _resolve_selected_sources(
    bundle: _PreparedContextBundle,
    *,
    selected_source_ids: Sequence[str] | None,
    expected_catalog_version: str | None = None,
) -> tuple[list[str], list[DailyNoteSourceItem]]:
    """按稳定证据身份与目录版本解析勾选取材，严禁静默映射或替换失效编号。"""
    clean_expected_version = str(expected_catalog_version or "").strip()
    if selected_source_ids is None:
        requested_ids = [item.source_id for item in bundle.catalog_items if item.selected_by_default]
        missing_ids: list[str] = []
    else:
        requested_ids = list(
            dict.fromkeys(str(sid).strip() for sid in selected_source_ids if str(sid or "").strip())
        )
        missing_ids = [sid for sid in requested_ids if sid not in bundle.catalog_by_id]

    version_mismatch = bool(clean_expected_version and clean_expected_version != bundle.catalog_version)
    if missing_ids or version_mismatch:
        public_sources = [item.to_public_dict() for item in bundle.catalog_items]
        default_ids = [item["source_id"] for item in public_sources if item["selected_by_default"]]
        if missing_ids:
            message = "病历材料已更新，部分已勾选取材已变化或失效，请重新核对取材后再继续。"
        else:
            message = "病历材料目录版本已更新，请重新核对最新取材列表后再继续。"
        raise MaterialCatalogChangedError(
            message,
            catalog_version=bundle.catalog_version,
            expected_catalog_version=clean_expected_version or None,
            missing_source_ids=missing_ids,
            sources=public_sources,
            default_selected_source_ids=default_ids,
        )

    effective_ids = [sid for sid in requested_ids if sid in bundle.catalog_by_id]
    selected_items = [bundle.catalog_by_id[sid] for sid in effective_ids]
    return effective_ids, selected_items


async def _run_medication_verify_and_quality_checks(
    *,
    paragraphs: Sequence[Mapping[str, Any]],
    parsed_med_evidence: Any,
    primary_no_med_claims: bool = False,
    target_paragraph_index: int | None = None,
    effective_ids: Sequence[str],
    bundle: _PreparedContextBundle,
    doctor_supplement: str,
    senior_opinion: str,
    outbound_staff: Sequence[str],
    llm_caller: Callable[..., Any] | Any | None,
    timeout_seconds: float,
    model_info: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """生成与改写共用的单给药事件语义复核 + 5 重确定性后置巡检。"""
    med_exec_evidence = _normalize_medication_execution_evidence(
        parsed_med_evidence,
        from_verifier=False,
        num_paragraphs=len(paragraphs),
    )
    med_exec_evidence, verify_model_info, verified_no_med_claim_paragraphs = (
        await _verify_ambiguous_medication_executions_with_llm(
            paragraphs=paragraphs,
            allowed_source_ids=effective_ids,
            catalog_by_id=bundle.catalog_by_id,
            existing_evidence=med_exec_evidence,
            bundle=bundle,
            identities=bundle.identities,
            patient_names=bundle.patient_names,
            staff_names=outbound_staff,
            llm_caller=llm_caller,
            timeout_seconds=timeout_seconds,
            primary_no_med_claims=primary_no_med_claims,
            target_paragraph_index=target_paragraph_index,
        )
    )
    merged_model_info = dict(model_info)
    if verify_model_info:
        merged_model_info["prompt_tokens"] = int(merged_model_info.get("prompt_tokens") or 0) + int(
            verify_model_info.get("prompt_tokens") or 0
        )
        merged_model_info["completion_tokens"] = int(merged_model_info.get("completion_tokens") or 0) + int(
            verify_model_info.get("completion_tokens") or 0
        )
        merged_model_info["total_tokens"] = int(merged_model_info.get("total_tokens") or 0) + int(
            verify_model_info.get("total_tokens") or 0
        )
    checked_paragraphs, citations, quality_checks = run_five_layer_quality_checks(
        paragraphs=paragraphs,
        allowed_source_ids=effective_ids,
        catalog_by_id=bundle.catalog_by_id,
        yesterday_course_text=bundle.yesterday_course_text,
        doctor_supplement=doctor_supplement,
        senior_opinion=senior_opinion,
        note_date=bundle.note_date,
        hospital_day=bundle.ctx.day,
        post_op_days=bundle.post_op_days,
        medication_execution_evidence=med_exec_evidence,
        from_llm_pipeline=True,
        verified_no_med_claim_paragraphs=verified_no_med_claim_paragraphs,
    )
    return checked_paragraphs, citations, quality_checks, merged_model_info


async def generate_daily_note(
    case: Case,
    *,
    note_type: DailyNoteType = "daily_course",
    selected_source_ids: Sequence[str] | None = None,
    expected_catalog_version: str | None = None,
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
    """步骤 2：前置硬门禁 + 稳定取材版本校验与物理隔离 + 隐私脱敏 + LLM 起草 + 5 重确定性巡检。"""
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

    # 2) 取材身份与目录版本强校验 + 物理隔离（严禁静默映射失效编号）
    effective_ids, selected_items = _resolve_selected_sources(
        bundle,
        selected_source_ids=selected_source_ids,
        expected_catalog_version=expected_catalog_version,
    )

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

    # 5) 单给药事件语义复核 + 5 重确定性后置巡检
    checked_paragraphs, citations, quality_checks, model_info = await _run_medication_verify_and_quality_checks(
        paragraphs=raw_paragraphs,
        parsed_med_evidence=parsed.get("medication_execution_evidence"),
        primary_no_med_claims=parsed.get("no_medication_execution_claims") is True,
        effective_ids=effective_ids,
        bundle=bundle,
        doctor_supplement=clean_supplement,
        senior_opinion=str(verified_senior_fact.get("opinion") or "") if verified_senior_fact else "",
        outbound_staff=outbound_staff,
        llm_caller=llm_caller,
        timeout_seconds=timeout_seconds,
        model_info=model_info,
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
        "catalog_version": bundle.catalog_version,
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
    expected_catalog_version: str | None = None,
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

    effective_ids, selected_items = _resolve_selected_sources(
        bundle,
        selected_source_ids=selected_source_ids,
        expected_catalog_version=expected_catalog_version,
    )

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
    checked_paragraphs, citations, quality_checks, model_info = await _run_medication_verify_and_quality_checks(
        paragraphs=merged_paragraphs,
        parsed_med_evidence=parsed.get("medication_execution_evidence"),
        primary_no_med_claims=parsed.get("no_medication_execution_claims") is True,
        target_paragraph_index=paragraph_index,
        effective_ids=effective_ids,
        bundle=bundle,
        doctor_supplement=clean_supplement,
        senior_opinion=effective_senior_opinion,
        outbound_staff=outbound_staff,
        llm_caller=llm_caller,
        timeout_seconds=timeout_seconds,
        model_info=model_info,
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
        "catalog_version": bundle.catalog_version,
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
