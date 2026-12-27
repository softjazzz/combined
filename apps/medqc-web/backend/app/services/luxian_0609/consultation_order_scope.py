"""LX0609-03-01-04 医嘱核对范围：核对窗口、会诊记录内写明拒绝/暂缓的措施及同事件防重扣槽位键。

口径（MEDQC-7-RULES-RESTORE-01）：
- 医嘱核对窗口为会诊前 3 天至会诊后 24 小时（[-72h, +24h]）；
  “继续/维持”原有治疗的建议允许更早开立的本次住院有效医嘱（<= 会诊后 24 小时）。
- 会诊记录或后续病程写明患者/家属拒绝（或本科室有合理临床理由暂缓、不采纳）某项措施时，
  只免该项，同一建议中的其余措施仍逐项核对。
- 同次住院同一会诊事件同一建议/措施在 03-01-04 与 03-01-05 同时命中时，通过确定性脱敏槽位键
  供 scoring_service 合并扣分一次，绝不产出粗粒度病历级键导致跨会诊或跨建议误合并。

本模块只做确定性的文本、哈希与时间窗判断，不调用模型，不决定规则状态。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
import hashlib
import re
from typing import Any

ORDER_WINDOW_LOOKBACK_DAYS = 3
ORDER_WINDOW_LOOKBACK_HOURS = 72
ORDER_WINDOW_LOOKAHEAD_HOURS = 24
ORDER_WINDOW_LOOKAHEAD_DAYS = 1

_NORMALIZE_PATTERN = re.compile(r"[^一-鿿A-Za-z0-9]+")
# 仅剥离引导动作词与纯执行时机修饰副词（如“明晨”“今日”“尽快”等），
# 绝不剥离具有临床项目区分度的限定词（如“空腹”“餐后”“术前”“术后”“左”“右”“停用”等）。
_OBJECT_LEADING_PATTERN = re.compile(
    r"^(?:建议|可|请|考虑|予以|给予|予|加用|使用|应用|口服|静脉|静推|静滴|完善|复查|查|行|做|进行|接受|继续|维持|该|此|上述|相关|进一步|再|"
    r"今日|今晨|今早|今晚|今天|明晨|明早|明日|明天|次日|次晨|立即|即刻|尽快|尽早|及时|择期|择日|适时|目前|现)+"
)
_STOPPED_ORDER_STATUSES = frozenset({
    "停止",
    "已停止",
    "停嘱",
    "已停嘱",
    "停用",
    "已停用",
    "stopped",
    "discontinued",
})
_GENERIC_MEASURE_PATTERN = re.compile(r"(?:检查|治疗|操作|处理|手术治疗)+")
# 同一措施的常见异名；只收录在真实会诊记录中出现过的写法。
_MEASURE_ALIASES = (
    (re.compile(r"纤维支气管镜|纤支镜|支纤镜|支气管镜|气管镜"), "支气管镜"),
    (re.compile(r"核磁共振|磁共振|核磁"), "MRI"),
    (re.compile(r"中药敷贴"), "中药贴敷"),
)
_MIN_CORE_CHARS = 2


def normalize_measure_text(text: str) -> str:
    value = _NORMALIZE_PATTERN.sub("", text or "")
    for pattern, alias in _MEASURE_ALIASES:
        value = pattern.sub(alias, value)
    return value.upper()


def _measure_core(text: str) -> str:
    value = normalize_measure_text(_OBJECT_LEADING_PATTERN.sub("", (text or "").strip()))
    if _GENERIC_MEASURE_PATTERN.fullmatch(value):
        return ""
    # 只在已有明确检查/操作身份后折叠摘取边界，不能把器官名当作操作身份。
    # “肝脏检查/肝脏治疗”及“支气管镜检查/支气管镜治疗”仍不同。
    if re.fullmatch(r"(?:.*(?:CT|MRI|超声|彩超|B超|心电图|X线)|.+(?:镜|活检))检查", value):
        value = value[:-2]
    elif value.endswith(("穿刺活检术", "穿刺术")):
        value = value[:-1]
    for _, alias in _MEASURE_ALIASES:
        if value == f"{alias.upper()}检查":
            value = alias.upper()
            break
    return value if len(value) >= _MIN_CORE_CHARS else ""


def measure_is_declined(measure: str, declined_objects: Sequence[str]) -> bool:
    """逐项核对返回的缺失措施是否正是会诊记录写明不执行的那一项。"""

    # 公共子串不能证明是同一措施：左右肾穿刺、肝/肾活检和不同部位CT高度相似。
    # 只折叠明确异名及引导语，其余完整核心必须相同；一侧缺部位/侧别也不扩大拒绝范围。
    core = _measure_core(measure)
    return bool(core) and any(core == _measure_core(item) for item in declined_objects)


def order_window_start(opinion_day: date) -> date:
    """医嘱核对窗口日期起点：会诊日期前 3 天。"""

    return opinion_day - timedelta(days=ORDER_WINDOW_LOOKBACK_DAYS)


def order_window_bounds(
    opinion_time: datetime,
    *,
    precise: bool = True,
) -> tuple[datetime, datetime]:
    """返回会诊医嘱核对时间窗 [start, end]：会诊前 72 小时至会诊后 24 小时。"""

    if precise:
        return (
            opinion_time - timedelta(hours=ORDER_WINDOW_LOOKBACK_HOURS),
            opinion_time + timedelta(hours=ORDER_WINDOW_LOOKAHEAD_HOURS),
        )
    start_day = order_window_start(opinion_time.date())
    end_day = opinion_time.date() + timedelta(days=ORDER_WINDOW_LOOKAHEAD_DAYS)
    return (
        datetime.combine(start_day, datetime.min.time()),
        datetime.combine(end_day, datetime.max.time()),
    )


def order_status_is_stopped(order_status: str | None) -> bool:
    """判断医嘱状态是否明确为已停止/已停用。"""
    return str(order_status or "").strip().lower() in _STOPPED_ORDER_STATUSES


def order_in_verification_window(
    order_time: datetime,
    opinion_time: datetime,
    *,
    order_precise: bool = True,
    opinion_precise: bool = True,
    continuation: bool = False,
    window_start_day: date | None = None,
    order_stopped: bool = False,
    stop_time: datetime | None = None,
    stop_precise: bool = True,
) -> bool:
    """判断住院医嘱是否落入 LX0609-03-01-04 核对窗口（会诊前 3 天至会诊后 24 小时）。

    - 双方均为精确时间时按严格 [-72h, +24h] 计算；
    - 任一侧仅有自然日时按 [opinion_day - 3d, opinion_day + 1d] 计算；
    - continuation=True（建议明确要求继续/维持原治疗）允许窗口起点之前的在院有效医嘱，
      但仍要求不晚于会诊后 24 小时上限，且该旧医嘱在会诊时必须仍处于有效执行状态
      （Z03：会诊前已停用/已停止的旧医嘱绝不得证明继续治疗）。
    """

    if order_precise and opinion_precise:
        lower = opinion_time - timedelta(hours=ORDER_WINDOW_LOOKBACK_HOURS)
        upper = opinion_time + timedelta(hours=ORDER_WINDOW_LOOKAHEAD_HOURS)
        if order_time > upper:
            return False
        within_standard_window = order_time >= lower
        if not (continuation or within_standard_window):
            return False
        if continuation:
            if stop_time is not None:
                stopped_before_opinion = (
                    stop_time < opinion_time
                    if stop_precise
                    else stop_time.date() < opinion_time.date()
                )
                if stopped_before_opinion:
                    return False
            elif order_stopped and order_time < opinion_time:
                return False
        return True

    upper_day = opinion_time.date() + timedelta(days=ORDER_WINDOW_LOOKAHEAD_DAYS)
    if order_time.date() > upper_day:
        return False
    lower_day = window_start_day or order_window_start(opinion_time.date())
    within_standard_window = order_time.date() >= lower_day
    if not (continuation or within_standard_window):
        return False
    if continuation:
        if stop_time is not None:
            if stop_time.date() < opinion_time.date():
                return False
        elif order_stopped and order_time.date() < opinion_time.date():
            return False
    return True


def consultation_event_dedup_token(doc_or_row: Mapping[str, Any]) -> str:
    """为单次会诊事件生成脱敏、稳定、确定性的哈希标识（不含原始 ID 或隐私文本）。

    优先级：consultation_id > application_id > document_id > (time + 正文前缀)。
    缺少可区分单次会诊的身份时返回空字符串，绝不退化为病历级粗键。
    """

    def _tok(key: str) -> str:
        return " ".join(str(doc_or_row.get(key) or "").split())

    raw_identity = ""
    for prefix, field in (
        ("cid", "consultation_id"),
        ("aid", "application_id"),
        ("doc", "document_id"),
    ):
        val = _tok(field)
        if val:
            raw_identity = f"{prefix}:{val}"
            break
    if not raw_identity:
        time_val = (
            _tok("time")
            or _tok("record_time")
            or _tok("submit_time")
            or _tok("consultation_time")
        )
        # 03-01-04 侧传 _documents 投影（含 document_title + "；" + record_content 组成的 text），
        # 03-01-05 侧传原始行（含 record_content 与 document_title）。统一还原裸正文 record_content，
        # 确保缺少业务 ID 时两侧算出完全一致的事件哈希。
        body_raw = _tok("record_content")
        if not body_raw:
            body_raw = _tok("text")
            title_val = _tok("document_title")
            if title_val and body_raw.startswith(f"{title_val}；"):
                body_raw = body_raw[len(title_val) + 1:].strip()
            elif title_val and body_raw == title_val:
                body_raw = ""
        body_norm = normalize_measure_text(body_raw)[:120]
        if time_val and body_norm:
            raw_identity = f"sig:{time_val}|{body_norm}"
    if not raw_identity:
        return ""
    digest = hashlib.sha256(raw_identity.encode("utf-8")).hexdigest()[:12]
    return f"ce_{digest}"


def build_consultation_defect_dedup_key(
    *,
    event_token: str,
    measure_text: str,
) -> str:
    """构造 03-01-04 / 03-01-05 同事件同建议/措施的脱敏防重扣槽位键。

    仅当会诊事件标识与归一化措施核心均非空时返回形如 ``consult:ce_xxx:m_yyy`` 的安全键；
    否则返回空字符串，防止误合并不同会诊或不同措施。
    """

    clean_event = str(event_token or "").strip()
    core = _measure_core(measure_text)
    if not clean_event or not core:
        return ""
    measure_digest = hashlib.sha256(core.encode("utf-8")).hexdigest()[:12]
    return f"consult:{clean_event}:m_{measure_digest}"
