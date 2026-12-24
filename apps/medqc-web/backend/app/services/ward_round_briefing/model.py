"""查房前要点统一内部事实模型、单一来源集校验与医嘱入口分类。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Mapping

SourceRole = Literal["current", "previous", "narrative", "followup"]
OrderCategory = Literal["clinical", "blood_prep", "consumable", "routine_care"]
PlanModality = Literal["definite", "conditional", "uncertain"]
EntryKind = Literal["single", "lab_panel", "paired_evidence"]

ABNORMAL_FLAGS: frozenset[str] = frozenset(
    {"高", "低", "H", "L", "HH", "LL", "↑", "↓", "异常", "阳性", "+", "++", "+++"}
)

# 血常规核心指标（首期纵向验证唯一面板，严格排除 MCH / MCHC / HBA1C / MPV / PDW / PCT_PLT）。
CBC_PANEL_METRICS: tuple[str, ...] = ("HGB", "PLT", "WBC", "RBC", "HCT")
CBC_METRIC_RANK: dict[str, int] = {code: idx for idx, code in enumerate(CBC_PANEL_METRICS)}
CBC_ANEMIA_METRICS: frozenset[str] = frozenset({"HGB", "RBC", "HCT"})
CORE_LAB_METRICS: frozenset[str] = frozenset(
    {"HGB", "PLT", "WBC", "CR", "K", "NA", "PO2", "PCO2", "PH", "CRP", "PCT", "ALB", "ALT", "AST", "TBIL"}
)


def stamp(time: datetime) -> str:
    return time.isoformat(timespec="seconds")


@dataclass(frozen=True)
class SourceRef:
    table: str
    document_id: str
    title: str
    event_time: datetime
    visible_time: datetime
    role: SourceRole = "current"
    span: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.table, str) or not self.table.strip():
            raise ValueError("SourceRef.table must be non-empty")


@dataclass(frozen=True)
class Fact:
    fact_id: str
    kind: str
    event_time: datetime
    sources: tuple[SourceRef, ...]
    # 结构化检验字段
    metric: str = ""
    panel_key: str = ""
    display_name: str = ""
    value_raw: str = ""
    value_num: Decimal | None = None
    unit: str = ""
    specimen: str = ""
    reference_range: str = ""
    flag: str = ""
    is_abnormal: bool = False
    is_notable: bool = False
    is_comparable: bool = False
    has_change: bool = False
    prev_was_abnormal: bool = False
    previous_value: str = ""
    delta: str = ""
    delta_num: Decimal | None = None
    same_time_conflict: bool = False
    batch_id: str = ""
    lab_remark: str = ""
    # 结构化医嘱字段
    order_category: OrderCategory | None = None
    order_status: str = ""
    order_prior_count: int = 0
    order_prior_days: int = 0
    order_prior_first_time: datetime | None = None
    order_prior_last_time: datetime | None = None
    order_prior_statuses: tuple[str, ...] = ()
    order_prior_executed_count: int = 0
    order_is_continuation: bool = False
    order_id: str = ""
    # 结构化计划字段
    plan_action: str = ""
    plan_target: str = ""
    plan_site: str = ""
    plan_modality: PlanModality | None = None
    plan_condition: str = ""
    plan_date: date | None = None
    plan_time_of_day: str = ""
    plan_state: str = ""
    # 通用与本地展示字段（local_text 绝不进入模型白名单）
    topics: frozenset[str] = frozenset()
    local_text: str = ""
    superseded: bool = False
    background_only: bool = False
    reference_only: bool = False

    def __post_init__(self) -> None:
        if not self.sources or not all(isinstance(s, SourceRef) for s in self.sources):
            raise ValueError("Fact must have at least one SourceRef")

    @property
    def is_critical(self) -> bool:
        return self.kind in ("危急值", "抢救记录")

    @property
    def is_highlighted(self) -> bool:
        return self.is_abnormal or self.is_notable or self.flag.upper() in ABNORMAL_FLAGS

    @property
    def is_recovered_from_abnormal(self) -> bool:
        return self.kind == "检验" and self.is_comparable and self.has_change and self.prev_was_abnormal and not self.is_abnormal


@dataclass(frozen=True)
class FocusEntry:
    entry_id: str
    entry_kind: EntryKind
    title: str
    members: tuple[Fact, ...]
    context_note: str = ""

    def __post_init__(self) -> None:
        if not self.members or not all(isinstance(m, Fact) for m in self.members):
            raise ValueError("FocusEntry must have at least one Fact member")

    @property
    def primary(self) -> Fact:
        return self.members[0]

    @property
    def has_critical(self) -> bool:
        return any(m.is_critical for m in self.members)

    @property
    def latest_time(self) -> datetime:
        return max(m.event_time for m in self.members)

    @property
    def lab_members(self) -> tuple[Fact, ...]:
        return tuple(m for m in self.members if m.kind == "检验")


@dataclass(frozen=True)
class TopicCard:
    name: str
    state: Literal["current", "history", "pending"]
    evidence: Fact | FocusEntry | None = None
    history: Fact | None = None
    plan: Fact | None = None
    order: Fact | None = None


@dataclass(frozen=True)
class CheckItem:
    name: str
    question: str
    reason: str
    reference: Fact | FocusEntry | None = None


@dataclass(frozen=True)
class ContinuingItem:
    name: str
    origin: Fact
    progress: Fact | None = None


@dataclass(frozen=True)
class ReviewBundle:
    specialty: str
    stage: str
    basis: str
    topics: tuple[TopicCard, ...]
    checks: tuple[CheckItem, ...]
    continuing: tuple[ContinuingItem, ...]
    availability: dict[str, int]


@dataclass(frozen=True)
class BriefContext:
    case: tuple[str, str, str]
    mode: Literal["live", "discharged", "replay"]
    window: Literal["round", "24", "48", "72"]
    replay_at: str
    start: datetime
    end: datetime
    anchor: str
    version: str
    day: int | None
    round_times: tuple[str, ...]
    facts: tuple[Fact, ...]
    tasks: tuple[Fact, ...]
    bedside: tuple[Fact, ...]
    history: tuple[Fact, ...]
    review: ReviewBundle
    reminders: tuple[str, ...]
    gaps: tuple[str, ...]
    replay_conflicts: tuple[dict[str, str], ...] = ()
    lab_trends: Mapping[str, Any] = field(default_factory=dict)
    material_coverage: Mapping[str, Any] = field(default_factory=dict)
    diagnoses: Mapping[str, Any] = field(default_factory=dict)
    recent_surgeries: tuple[Fact, ...] = ()
    active_diagnoses: tuple[Fact, ...] = ()
    recent_lab_baselines: tuple[Fact, ...] = ()
    reported_labs_missing_details: tuple[Fact, ...] = ()


def all_sources(item: Fact | FocusEntry) -> tuple[SourceRef, ...]:
    """统一展平完整来源集合；每个成员自身来源非空已在构造期强制保证。"""
    if isinstance(item, Fact):
        return item.sources
    return tuple(src for member in item.members for src in member.sources)


def validate_source_times(item: Fact | FocusEntry, cutoff: datetime, *, replay: bool) -> bool:
    """单一全成员时间校验：核查每一条来源的 event_time 与 visible_time。"""
    members = (item,) if isinstance(item, Fact) else item.members
    for member in members:
        if not member.sources:
            return False
        for src in member.sources:
            if replay:
                if not (src.event_time < cutoff and src.visible_time < cutoff):
                    return False
            else:
                if not (src.event_time <= cutoff and src.visible_time <= cutoff):
                    return False
    return True


def make_stable_id(prefix: str, *parts: Any) -> str:
    payload = json.dumps(parts, ensure_ascii=False, default=str)
    return f"{prefix}-{hashlib.sha256(payload.encode('utf8')).hexdigest()[:16]}"


_NON_BLOOD_SPECIMEN = re.compile(
    r"尿|粪|大便|便|痰|胸水|胸腔积液|腹水|腹腔积液|脑脊液|穿刺液|引流液|分泌物|拭子|灌洗液|支气管|体液|关节液|心包积液",
    re.I,
)


def canonical_lab_metric(item_code: str, item_name: str, *, specimen: str = "") -> str:
    """按标本、规范名与编码归类检验指标，隔离非血液标本并防止复用编码与近似词误归。"""
    code = str(item_code or "").strip().upper()
    clean = str(item_name or "").lstrip("*").strip()
    if clean in ("备注", "报告备注", "检验备注"):
        return clean
    sample = str(specimen or "").strip()
    if sample and _NON_BLOOD_SPECIMEN.search(sample):
        # 非血液标本（尿液/胸腹水/脑脊液/粪便等）不归入血液/血清规范码，保留原始事实但不串题。
        norm = re.sub(r"测定$", "", clean) if len(clean) >= 4 else clean
        if norm:
            return norm
        return f"{sample}:{code}" if code else ""
    # 明确中文/临床项目名优先于易被复用的短编码（如 item_name='氧分压' 不得被默认 code='HB' 归为 HGB）。
    if re.search(r"平均(?:红细胞)?血红蛋白浓度", clean):
        return "MCHC"
    if re.search(r"平均(?:红细胞)?血红蛋白(?:含)?量", clean):
        return "MCH"
    if "糖化血红蛋白" in clean:
        return "HBA1C"
    if re.fullmatch(r"(?:血)?血红蛋白(?:测定|浓度)?", clean):
        return "HGB"
    if re.search(r"平均血小板体积", clean):
        return "MPV"
    if re.search(r"血小板分布宽度", clean):
        return "PDW"
    if re.search(r"血小板(?:比容|压积)", clean):
        return "PCT_PLT"
    if re.fullmatch(r"血小板(?:计数)?", clean):
        return "PLT"
    if re.fullmatch(r"白细胞(?:计数)?", clean):
        return "WBC"
    if re.fullmatch(r"红细胞(?:计数)?", clean):
        return "RBC"
    if re.fullmatch(r"红细胞(?:压积|比容)", clean):
        return "HCT"
    if re.fullmatch(r"(?:血清|血)?肌酐(?:测定)?", clean):
        return "CR"
    if re.fullmatch(r"(?:血清|血)?钾(?:测定)?", clean):
        return "K"
    if re.fullmatch(r"(?:血清|血)?钠(?:测定)?", clean):
        return "NA"
    if re.fullmatch(r"(?:血清)?白蛋白(?:测定)?", clean):
        return "ALB"
    if re.fullmatch(r"(?:血清)?(?:丙氨酸氨基转移酶|谷丙转氨酶|丙氨酸转氨酶)(?:测定)?", clean):
        return "ALT"
    if re.fullmatch(r"(?:血清)?(?:天门冬氨酸氨基转移酶|门冬氨酸氨基转移酶|谷草转氨酶|天冬氨酸氨基转移酶)(?:测定)?", clean):
        return "AST"
    if re.fullmatch(r"(?:血清)?总胆红素(?:测定)?", clean):
        return "TBIL"
    if re.fullmatch(r"(?:血清)?直接胆红素(?:测定)?", clean):
        return "DBIL"
    if re.search(r"(?:超敏)?C?-?反应蛋白", clean, re.I):
        return "CRP"
    if "降钙素原" in clean:
        return "PCT"
    if re.search(r"氧分压|\bpO2\b", clean, re.I):
        return "PO2"
    if re.search(r"二氧化碳分压|\bpCO2\b", clean, re.I):
        return "PCO2"
    if re.fullmatch(r"pH", clean, re.I):
        return "PH"

    # 若项目名为纯编码/缩写，仅按项目名自身查码表；仅当项目名为空时回退到 item_code，防止 U-ALB 等被复用编码误归类。
    if not clean or re.fullmatch(r"[A-Za-z0-9_.\-]+", clean):
        code_map = {
            "MCHC": "MCHC",
            "MCH": "MCH",
            "HBA1C": "HBA1C",
            "GHB": "HBA1C",
            "HGB": "HGB",
            "HB": "HGB",
            "MPV": "MPV",
            "PDW": "PDW",
            "PLT": "PLT",
            "WBC": "WBC",
            "RBC": "RBC",
            "HCT": "HCT",
            "CR": "CR",
            "CREA": "CR",
            "SCR": "CR",
            "K": "K",
            "NA": "NA",
            "ALB": "ALB",
            "ALT": "ALT",
            "GPT": "ALT",
            "AST": "AST",
            "GOT": "AST",
            "TBIL": "TBIL",
            "DBIL": "DBIL",
            "CRP": "CRP",
            "PCT": "PCT",
            "PO2": "PO2",
            "PCO2": "PCO2",
            "PH": "PH",
        }
        lookup = clean.upper() if clean else code
        if lookup in code_map:
            return code_map[lookup]
    norm = re.sub(r"测定$", "", clean) if len(clean) >= 4 else clean
    if code and not clean:
        return code
    return norm or code


def lab_panel_key(metric: str) -> str:
    """首期纵向验证仅对核心血常规成员聚合为 cbc 面板；其余检验不猜同日组合。"""
    return "cbc" if metric in CBC_METRIC_RANK else ""


_CONSUMABLE_ORDER_TYPES = frozenset(
    {"材料", "耗材", "卫材", "卫生材料", "医用材料", "费用", "收费", "自定义价格", "床位费", "材料费", "杂费"}
)
_CLINICAL_FEE_GUARD = re.compile(
    r"手术|麻醉|抢救|输血|透析|血透|穿刺|置管|插管|切开|引流|活检|病理|培养|内镜|造影|呼吸机|吸氧|监护|除颤|化疗|放疗"
)
_GENERIC_PURE_FEE = re.compile(
    r"(?:租借费|接送|留陪人|陪人|担架接送|冷暖费|管理费|消毒费|洗涤费|空调|取暖|暖气)|"
    r"^[\u4e00-\u9fff0-9A-Za-z（）()\-]+费(?:[（(][^）)]{1,16}[）)])?$"
)
_CONSUMABLE_ORDER = re.compile(
    r"收费|加收|床位费|空调(?:降温)?费|降温费|取暖费|暖气费|材料费|护理费|诊查费|诊疗费|挂号费|病历费|伙食费|膳食费|"
    r"陪护费|陪伴.{0,8}床|无费用|(?:单|双|三|四|五|六|多)人间(?:及以上)?|一次性使用|"
    r"采血器|采血管|真空采血|注射器|输液器|留置针|敷贴|固定装置|固定贴|导管固定|棉签|纱布|引流袋|尿袋|电极片|吸氧管|雾化器|针头|连接管|延长管|肝素帽|耗材"
)
_PRE_TRANSFUSION_TEST = re.compile(
    r"交叉配血|交叉合血|合血|配血|不规则抗体|血型(?:鉴定|复查|初查|检测)|ABO血型|Rh(?:D)?血型|输血前"
)
_TRANSFUSION_ADMIN_ACTION = re.compile(r"(?:静脉)?输注|静脉滴注|静滴|输入")
_BLOOD_PREP_ACTION = re.compile(r"(?:^|[\s(（:：·])(?:申请)?备血|(?:^|[\s(（:：·])(?:申请)?备")
_BLOOD_PRODUCT = re.compile(
    r"(?:(?:AB|A|B|O)\s*型)?\s*(?:Rh(?:D)?\s*(?:阳性|阴性|\+|\-))?\s*"
    r"(?:(?:普通|去白(?:细胞)?|悬浮|洗涤|辐照|冰冻|新鲜|病毒灭活|单采|机采|浓缩|同型)\s*){0,4}"
    r"(?:红细胞(?:悬液)?|红悬|全血|血浆|血小板|冷沉淀)",
    re.I,
)


def classify_order_category(text: str, order_type: str = "") -> OrderCategory:
    """医嘱入口统一分类：优先使用结构化医嘱大类（材料/耗材/费用/自定义价格）过滤，再按词表与通用费用结构兜底。"""
    clean = str(text or "").strip()
    otype = str(order_type or "").strip()
    if otype and otype in _CONSUMABLE_ORDER_TYPES:
        return "consumable"
    if not clean:
        return "routine_care"
    head = clean.split(" · ", 1)[0].strip()
    if _CONSUMABLE_ORDER.search(head):
        return "consumable"
    if _GENERIC_PURE_FEE.search(head) and not _CLINICAL_FEE_GUARD.search(head):
        return "consumable"
    if _PRE_TRANSFUSION_TEST.search(head):
        return "blood_prep"
    if _TRANSFUSION_ADMIN_ACTION.search(head) and not _BLOOD_PREP_ACTION.search(head):
        return "clinical"
    if _BLOOD_PREP_ACTION.search(head) and ("备血" in head or _BLOOD_PRODUCT.search(head)):
        return "blood_prep"
    return "clinical"
