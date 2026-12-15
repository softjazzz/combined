"""独立后置质控：专项事件时间线核对、出院医嘱准入与按需文档索引。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
import re
from typing import Any, Mapping, Sequence

from .facts import is_affirmative_advice_quote, instant, stamp

DOC_CATEGORIES: dict[str, str] = {
    "admission_record": "入院",
    "admission_record_diagnosis": "入院诊断",
    "first_course_record": "首次病程",
    "senior_course_record": "查房",
    "daily_course_record": "病程",
    "postsurg_firstcourse_record": "术后",
    "summary_record": "阶段小结",
    "consultation_record": "会诊",
    "exam_item_report": "检查",
    "exam_master": "检查",
    "labtest_item_report": "检验",
    "surgery_record": "手术",
    "rescue_record": "抢救",
    "bloodtrans_record": "输血",
    "transfer_in_record": "转入",
    "transfer_out_record": "转出",
    "crisis_value_record": "危急值",
    "pathology_exam_report": "病理",
}

EVENT_PATTERNS: dict[str, re.Pattern[str]] = {
    "手术": re.compile(
        r"手术|术式|术后|术中|切除术|成形术|固定术|植入术|修补术|重建术|置换术|"
        r"吻合术|造瘘术|取石术|引流术|清创术|活检术|穿刺术|置管术|行[^，。；\n]{1,18}术"
    ),
    "抢救": re.compile(r"抢救|心肺复苏|胸外按压|电除颤|气管插管|呼吸机辅助"),
    "输血": re.compile(
        r"输血|输注.{0,12}(?:血浆|红细胞|血小板|冷沉淀|全血)|"
        r"输.{0,6}(?:悬浮)?红细胞|输.{0,6}(?:新鲜冰冻)?血浆"
    ),
    "转入": re.compile(r"转入|转至|转往|转科|转我科|转来|转回"),
    "转出": re.compile(r"转出|转至|转往|转科|转入他科|转ICU|转重症", re.I),
    "危急值": re.compile(r"危急值|危急报告"),
    "病理": re.compile(r"病理|病检|免疫组化|冰冻切片|石蜡切片|活检结果"),
}

_FULL_DATE_RE = re.compile(
    r"(?<!\d)(?P<y>(?:19|20)\d{2})\s*(?:[-/.年])\s*(?P<m>\d{1,2})\s*(?:[-/.月])\s*(?P<d>\d{1,2})(?:日)?(?!\d)"
)
_MONTH_DAY_CN_RE = re.compile(r"(?<!\d)(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*日")
_MONTH_DAY_DASH_RE = re.compile(
    r"(?<![\d./\-第~～])(?P<m>\d{1,2})-(?P<d>\d{1,2})"
    r"(?![\d./\-年]|(?:个?月|周|天|日|小时|分钟|次|片|粒|支|袋|瓶|滴|mg|ml|g|kg|mm|cm|℃|%|分|级|岁|倍|mmol|μmol|umol|nmol|ng|ug|μg|iu|u/l|×|x|\*|/l|/ml|mmhg|bpm|kpa))",
    re.I,
)
_NON_HOSPITAL_DAY_RE = re.compile(
    r"(?:术后|手术后|化疗后|放疗后|停药后|用药后|输血后|抢救后|转入后|转出后|转科后|"
    r"拔管后|置管后|穿刺后|活检后|发热后|发病后|起病后|伤后|产后|分娩后|复查后|出院后|离院后|"
    r"第\s*(?:\d{1,3}|[一二三四五六七八九十两]{1,3})\s*(?:周期|疗程)|(?:周期|疗程))"
    r"\s*(?:第\s*(?:\d{1,3}(?:\s*[-~～至到]\s*\d{1,3})?|[一二三四五六七八九十两]{1,3})\s*[天日]|(?<![A-Za-z0-9])[Dd]\d{1,3}(?![A-Za-z0-9]))"
)
_REL_DAY_RANGE_RE = re.compile(r"(?:住院|入院)?第\s*(\d{1,3})\s*[-~～至到]\s*(\d{1,3})\s*[天日]")
_REL_DAY_ARABIC_RE = re.compile(r"(?:住院|入院)?第\s*(\d{1,3})\s*[天日]")
_REL_DAY_CN_RE = re.compile(r"(?:住院|入院)?第([一二三四五六七八九十两]{1,3})[天日]")
_REL_DAY_D_RE = re.compile(r"(?<![A-Za-z0-9])[Dd](\d{1,3})(?![A-Za-z0-9])")
_ADMISSION_DAY_RE = re.compile(r"入院当[天日]")

# 排除术后/输血后/抢救后针对并发症或副反应的正常阴性表述，避免误判为事件未发生。
_SAFE_POST_EVENT_NEGATION_RE = re.compile(
    r"(?:术后|术中|抢救后|输血后|转入后|转出后)[^，,。；;\n]{0,4}(?:无|未见|未发生|未再发|未出现)[^，,。；;\n]{0,12}"
    r"|(?:无|未见|未发生|未出现)[^，,。；;\n]{0,6}(?:输血反应|不良反应|并发症|活动性出血|出血|感染|发热|寒战|皮疹|过敏)"
)
_EVENT_PRE_NEGATION_PREFIX = (
    r"(?:未行|未予|未做|未实施|未施行|未进行|未开展|未接受|未能行|未曾行|未曾|未再|未输|"
    r"拒绝|拒行|拒予|放弃|取消|暂缓|推迟|延后|中止|终止|不予|不行|无须|无需|不必|并无|未见|(?<!无痛)无)"
)
_EVENT_PRE_PLAN_PREFIX = (
    r"(?:原拟|拟行|拟于|拟予|拟请|拟做|拟择期|拟|计划行|计划于|计划|准备行|准备|"
    r"打算|考虑行|建议行|待行|择期行|择期|预约|安排行)"
)
_EVENT_POST_CANCEL_RE = re.compile(
    r"(?:已取消|后取消|遂取消|予取消|因[^，,。；;\n]{1,10}取消|取消(?:手术|抢救|输血|转入|转出|转科|病理)?|"
    r"暂缓(?:手术|抢救|输血)?|推迟(?:手术|抢救|输血)?|放弃(?:手术|抢救|输血)?|"
    r"未能实施|未实施|未执行|未进行|未开展|未行|作罢|家属拒绝|患者拒绝)"
)
_EVENT_EXECUTED_CONFIRM_RE = re.compile(
    r"(?:已完成|已行|已实施|已施行|已予|顺利完成|过程顺利|术程顺利|抢救成功|输注完毕|已转入|已转出|已回报|病理回报)"
)
_EVENT_PRE_NEGATION_PATTERNS: dict[str, re.Pattern[str]] = {
    cat: re.compile(rf"{_EVENT_PRE_NEGATION_PREFIX}[^，,。；;\n]{{0,8}}(?:{pat.pattern})", pat.flags)
    for cat, pat in EVENT_PATTERNS.items()
}
_EVENT_PRE_PLAN_PATTERNS: dict[str, re.Pattern[str]] = {
    cat: re.compile(rf"{_EVENT_PRE_PLAN_PREFIX}[^，,。；;\n]{{0,8}}(?:{pat.pattern})", pat.flags)
    for cat, pat in EVENT_PATTERNS.items()
}

_ADVICE_NEGATED_RE = re.compile(
    r"(?:暂不|不予|无需|不需要|不必|取消|未安排|不安排|暂缓|放弃|拒绝|暂无|目前无|无明确)"
    r"[^，,。；;\n]{0,10}(?:出院后|离院后|院外|门诊|返院|定期)?"
    r"(?:复诊|复查|随访|随诊|拆线|换药|康复|治疗|安排|医嘱|指导)"
    r"|(?:出院医嘱|出院指导|复诊|复查|随访|随诊|返院(?:复查|拆线|换药))"
    r"[^，,。；;\n]{0,6}(?:暂不安排|取消|暂缓|无需|不需要|未安排|不予|不必|放弃|拒绝|暂无|无明确)"
)
_ADVICE_TIME_RE = re.compile(
    r"(?<!每)(?<!每日)(?<!每天)(?<!一日)"
    r"(?P<expr>半(?:个)?月|半年|"
    r"(?P<num>\d+(?:\.\d+)?|[一二两三四五六七八九十]{1,3})"
    r"(?:\s*[-~～至到]\s*(?P<num2>\d+(?:\.\d+)?|[一二两三四五六七八九十]{1,3}))?"
    r"\s*(?P<unit>天|日|周|星期|礼拜|个?月|年))"
)
_ADVICE_TOPIC_PATTERNS: dict[str, re.Pattern[str]] = {
    "followup": re.compile(r"复诊|复查|随访|随诊|门诊"),
    "wound": re.compile(r"拆线|换药|切口|伤口|引流管|拔管"),
    "diet": re.compile(r"饮食|低盐|低脂|清淡|忌辛辣|戒烟|戒酒|流质|半流质|低糖|低嘌呤|多饮水|营养"),
    "activity": re.compile(r"休息|剧烈运动|适当活动|避免劳累|锻炼|康复|体位|卧床|负重"),
    "warning": re.compile(r"不适.{0,6}(?:就诊|就医|随诊)|发热|腹痛|胸痛|胸闷|呼吸困难|出血|渗液|红肿|头晕|加重|急诊|及时就诊|立即就诊|随时就诊|不适随诊"),
    "treatment": re.compile(r"化疗|放疗|靶向|免疫|后续治疗|择期手术|进一步治疗"),
    "monitoring": re.compile(r"监测血压|监测血糖|测血压|测血糖|测体温|记录出入量|监测体重"),
    "medication_stop": re.compile(r"停用|停药|停服|禁用|停止(?:服用|用药|口服)|禁止(?:服用|使用)"),
    "medication_adjust": re.compile(r"减量|加量|增量|调量|调整(?:用药|剂量|方案)|换用|改用"),
    "medication_continue": re.compile(
        r"继续(?:服用|用药|口服|带药)|规律(?:服药|用药)|按时(?:服药|用药)|坚持(?:服药|用药)|"
        r"维持(?:用药|原方案)|遵医嘱(?:服药|用药)|口服|外用|注射|服药|用药|药物|带药"
    ),
    "procedure_action": re.compile(r"手术|穿刺|造影|透析|输血|返院治疗|再次住院|入院治疗"),
}
_ADVICE_FRAGMENT_STRIP_RE = re.compile(
    r"^(?:出院后|离院后|院外|术后|出院时|返院后|注意|建议|请|嘱|应|须|需)+$"
)
_ADVICE_SPECIFIC_RE = re.compile(
    r"心内科|心血管内科|普外科|骨科|肿瘤科|神经内科|神经外科|呼吸科|呼吸内科|消化科|消化内科|"
    r"内分泌科|泌尿外科|妇科|产科|儿科|眼科|耳鼻喉科|皮肤科|血液科|肾内科|感染科|胸外科|血管外科|介入科|"
    r"血常规|尿常规|大便常规|肝肾功能|肝功能|肾功能|电解质|血钾|血钠|血糖|糖化血红蛋白|血脂|凝血|"
    r"心电图|心脏彩超|彩超|超声|B超|CT|MRI|磁共振|胸片|X线|胃镜|肠镜|病理|肿瘤标志物|肌钙蛋白|BNP|D-二聚体|降钙素原|C反应蛋白|CRP|血培养",
    re.I,
)

_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_EXCERPT_IDENTITY_LINE_RE = re.compile(
    r"姓名|签名|身份证|病案号|住院号|电话|住址|记录时间|签字|医师[:：]|^【[^】]+】$"
)


def _parse_cn_number(text: str) -> int | None:
    if text == "十":
        return 10
    if "十" in text:
        left, right = text.split("十", 1)
        tens = 1 if not left else _CN_DIGITS.get(left)
        ones = 0 if not right else _CN_DIGITS.get(right)
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if len(text) == 1 and text in _CN_DIGITS:
        return _CN_DIGITS[text]
    return None


def compute_hospital_day(when: Any, admitted: Any) -> int:
    """计算相对住院日（入院当天为 D1）。缺失时返回 0。"""
    when_dt = when if isinstance(when, (date, datetime)) else stamp(when)
    adm_dt = admitted if isinstance(admitted, (date, datetime)) else stamp(admitted)
    if not when_dt or not adm_dt:
        return 0
    return (instant(when_dt).date() - instant(adm_dt).date()).days + 1


def _resolve_month_day(month: int, day: int, admitted_date: date | None) -> date | None:
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    if admitted_date is None:
        return None
    candidates: list[date] = []
    for year in (admitted_date.year, admitted_date.year + 1, admitted_date.year - 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    if not candidates:
        return None
    # 优先选择在入院当日及之后 365 天内的日期，其次取距入院日最近的日期。
    in_stay = [d for d in candidates if 0 <= (d - admitted_date).days <= 365]
    if in_stay:
        return min(in_stay, key=lambda d: (d - admitted_date).days)
    return min(candidates, key=lambda d: abs((d - admitted_date).days))


def extract_time_tokens(text: str, admitted_date: date | None) -> tuple[set[int], set[tuple[int, int]]]:
    """从文本中提取住院相对日集合与 (月, 日) 集合，兼容绝对日期与相对住院日。"""
    days: set[int] = set()
    month_days: set[tuple[int, int]] = set()
    if not text:
        return days, month_days

    def _consume_full(match: re.Match[str]) -> str:
        y, m, d = int(match.group("y")), int(match.group("m")), int(match.group("d"))
        try:
            parsed = date(y, m, d)
        except ValueError:
            return match.group(0)
        month_days.add((m, d))
        if admitted_date is not None:
            days.add((parsed - admitted_date).days + 1)
        return " "

    remaining = _FULL_DATE_RE.sub(_consume_full, text)
    # 剥离“术后第N天”“第N周期第M天”“停药后第N天”等非住院相对日，防止与住院日混淆。
    remaining = _NON_HOSPITAL_DAY_RE.sub(" ", remaining)

    def _consume_rel_range(match: re.Match[str]) -> str:
        start_d, end_d = int(match.group(1)), int(match.group(2))
        if start_d >= 1:
            days.add(start_d)
        if end_d >= 1:
            days.add(end_d)
        return " "

    remaining = _REL_DAY_RANGE_RE.sub(_consume_rel_range, remaining)

    for pattern in (_MONTH_DAY_CN_RE, _MONTH_DAY_DASH_RE):
        for match in pattern.finditer(remaining):
            m, d = int(match.group("m")), int(match.group("d"))
            if not (1 <= m <= 12 and 1 <= d <= 31):
                continue
            month_days.add((m, d))
            resolved = _resolve_month_day(m, d, admitted_date)
            if resolved is not None and admitted_date is not None:
                days.add((resolved - admitted_date).days + 1)

    for match in _REL_DAY_ARABIC_RE.finditer(remaining):
        val = int(match.group(1))
        if val >= 1:
            days.add(val)
    for match in _REL_DAY_CN_RE.finditer(remaining):
        val = _parse_cn_number(match.group(1))
        if val and val >= 1:
            days.add(val)
    for match in _REL_DAY_D_RE.finditer(remaining):
        val = int(match.group(1))
        if val >= 1:
            days.add(val)
    if _ADMISSION_DAY_RE.search(remaining):
        days.add(1)

    return days, month_days


def match_event_categories(text: str) -> set[str]:
    """返回文本中命中的专项事件类别集合。"""
    return {event for event, pattern in EVENT_PATTERNS.items() if pattern.search(text)}


def classify_event_mention(text: str, cat: str) -> str:
    """判定单段/分句中某专项事件的表述极性：none / executed / planned_only / negated_or_cancelled。"""
    pattern = EVENT_PATTERNS.get(cat)
    if not pattern or not text:
        return "none"
    cleaned = _SAFE_POST_EVENT_NEGATION_RE.sub(" ", text)
    if not pattern.search(cleaned):
        return "none"
    if _EVENT_PRE_NEGATION_PATTERNS[cat].search(cleaned):
        return "negated_or_cancelled"
    if _EVENT_POST_CANCEL_RE.search(cleaned) and not _EVENT_EXECUTED_CONFIRM_RE.search(cleaned):
        return "negated_or_cancelled"
    if _EVENT_PRE_PLAN_PATTERNS[cat].search(cleaned) and not _EVENT_EXECUTED_CONFIRM_RE.search(cleaned):
        return "planned_only"
    return "executed"


def _parse_advice_number(token: str) -> float | None:
    if not token:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", token):
        return float(token)
    val = _parse_cn_number(token)
    return float(val) if val is not None else None


def _extract_advice_timeframes(text: str) -> list[tuple[str, float, float]]:
    """提取医嘱中的复查/随访周期，统一换算为天数区间 (原文表达式, 最小天数, 最大天数)。"""
    unit_days = {"天": 1.0, "日": 1.0, "周": 7.0, "星期": 7.0, "礼拜": 7.0, "月": 30.0, "个月": 30.0, "年": 365.0}
    results: list[tuple[str, float, float]] = []
    for match in _ADVICE_TIME_RE.finditer(text or ""):
        expr = match.group("expr").strip()
        if expr in {"半月", "半个月"}:
            results.append((expr, 14.0, 15.0))
            continue
        if expr == "半年":
            results.append((expr, 180.0, 180.0))
            continue
        num1 = _parse_advice_number(match.group("num") or "")
        unit = match.group("unit") or ""
        scale = unit_days.get(unit)
        if num1 is None or scale is None or num1 <= 0:
            continue
        num2 = _parse_advice_number(match.group("num2") or "") if match.group("num2") else num1
        if num2 is None or num2 < num1:
            num2 = num1
        results.append((expr, num1 * scale, num2 * scale))
    return results


def _timeframes_compatible(a: tuple[str, float, float], b: tuple[str, float, float]) -> bool:
    """要求时间点/区间双侧端点均在容差内接近，禁止宽区间（如 1至90天）冒充精确时点（如 1周）。"""
    _, a_lo, a_hi = a
    _, b_lo, b_hi = b
    lo_diff = abs(a_lo - b_lo)
    hi_diff = abs(a_hi - b_hi)
    lo_ok = lo_diff <= 2.0 and (lo_diff / max(a_lo, b_lo, 1.0)) <= 0.15
    hi_ok = hi_diff <= 2.0 and (hi_diff / max(a_hi, b_hi, 1.0)) <= 0.15
    return lo_ok and hi_ok


def _extract_advice_topics(text: str) -> set[str]:
    return {topic for topic, pat in _ADVICE_TOPIC_PATTERNS.items() if pat.search(text or "")}


def _extract_advice_specifics(text: str) -> set[str]:
    return {m.group(0).lower() for m in _ADVICE_SPECIFIC_RE.finditer(text or "")}


def _split_advice_items(advice_text: str) -> list[str]:
    """将出院医嘱正文拆分为独立条目，严格保护小数（如 1.5周）、剂量规格与日期不被误拆为编号。"""
    text = str(advice_text or "").strip()
    if not text:
        return []
    # 仅在句末标点或空白后切分显式编号，且要求点号后不能紧跟数字，避免拆裂“1.5周”“2.5mg”“2026.02.01”。
    expanded = re.sub(
        r"(?<=[。；;！!\s])(?=(?:[（(]\d{1,2}[）)]|\d{1,2}[、）)]|\d{1,2}\.(?!\d)))",
        "\n",
        text,
    )
    items: list[str] = []
    for chunk in re.split(r"[\r\n。；;！!]+", expanded):
        cleaned = re.sub(
            r"^\s*(?:[（(]\d{1,2}[）)]|\d{1,2}[、）)]|\d{1,2}\.(?!\d)|[-•·])\s*",
            "",
            chunk,
        ).strip()
        if cleaned:
            items.append(cleaned)
    return items


def _split_advice_clauses(item_text: str) -> list[str]:
    """按逗号拆分单条医嘱中的独立动作分句，并将复合句中的纯引导前缀（如“出院后，1周复查”）并入下一动作分句。"""
    raw = [c.strip() for c in re.split(r"[，,]+", str(item_text or "")) if c.strip()]
    if len(raw) <= 1:
        return raw
    merged: list[str] = []
    pending_lead = ""
    for clause in raw:
        compact = re.sub(r"[\s，,。；;：:、（）()\-]+", "", clause)
        if _ADVICE_FRAGMENT_STRIP_RE.fullmatch(compact):
            pending_lead = f"{pending_lead}{clause}" if pending_lead else clause
            continue
        if pending_lead:
            merged.append(f"{pending_lead}，{clause}")
            pending_lead = ""
        else:
            merged.append(clause)
    if pending_lead:
        merged.append(pending_lead)
    return merged


def _is_meaningful_advice_clause(
    clause: str,
    *,
    is_standalone: bool = True,
    exact_candidate_texts: set[str] | None = None,
) -> bool:
    """过滤缺少实质执行动作的残片（如单独的“出院后”“注意”），同时保留合法短子句及原文精确短句。"""
    compact = re.sub(r"[\s，,。；;：:、（）()\-]+", "", str(clause or ""))
    if not compact or _ADVICE_FRAGMENT_STRIP_RE.fullmatch(compact):
        return False
    if _extract_advice_topics(compact) or _extract_advice_specifics(compact):
        return True
    if exact_candidate_texts and compact in exact_candidate_texts:
        return True
    return len(compact) >= (4 if is_standalone else 2)


def _has_text_overlap(item: str, candidate_pool: str) -> bool:
    compact_item = re.sub(r"[\s，,。；;：:、（）()\-]+", "", item)
    compact_pool = re.sub(r"[\s，,。；;：:、（）()\-]+", "", candidate_pool)
    if not compact_item or not compact_pool:
        return False
    if compact_item in compact_pool:
        return True
    window = min(4, len(compact_item))
    if window < 2:
        return compact_item in compact_pool
    return any(
        compact_item[i:i + window] in compact_pool
        for i in range(0, len(compact_item) - window + 1)
    )


def _build_advice_candidate_units(candidates: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """将末期医嘱候选原句拆分为原子安排单元，避免不同安排的时间与检查项目被跨条拼接。"""
    units: list[dict[str, Any]] = []
    seen_texts: set[str] = set()

    def _add_unit(raw_text: str) -> None:
        text = str(raw_text or "").strip()
        if not text or text in seen_texts:
            return
        seen_texts.add(text)
        units.append({
            "text": text,
            "lower": text.lower(),
            "times": _extract_advice_timeframes(text),
            "topics": _extract_advice_topics(text),
            "specifics": _extract_advice_specifics(text),
            "has_negation": bool(_ADVICE_NEGATED_RE.search(text)),
        })

    for cand in candidates:
        quote = str(cand.get("quote") or "").strip()
        if not quote:
            continue
        for sent in _split_advice_items(quote):
            clauses = _split_advice_clauses(sent)
            # 若同一句逗号两侧各带独立时间表达（如“1周复查血常规，3个月复查肝功能”），拆成独立原子单元，禁止跨子句混配。
            timed_clauses = [c for c in clauses if _extract_advice_timeframes(c)]
            if len(timed_clauses) >= 2:
                for clause in clauses:
                    _add_unit(clause)
            else:
                _add_unit(sent)
    return units


def _clause_supported_by_unit(
    clause: str,
    c_times: list[tuple[str, float, float]],
    c_topics: set[str],
    c_specifics: set[str],
    c_negated: bool,
    unit: Mapping[str, Any],
) -> bool:
    if c_negated and not unit["has_negation"]:
        return False
    if c_times and not all(any(_timeframes_compatible(t, ut) for ut in unit["times"]) for t in c_times):
        return False
    if c_specifics and not all(s in unit["specifics"] or s in unit["lower"] for s in c_specifics):
        return False
    if c_topics and not c_topics.issubset(unit["topics"]):
        return False
    if not c_times and not c_specifics and not c_topics:
        return _has_text_overlap(clause, unit["text"])
    return True


def _diagnose_clause_failure(
    clause: str,
    c_times: list[tuple[str, float, float]],
    c_topics: set[str],
    c_specifics: set[str],
    c_negated: bool,
    units: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    all_times = [t for u in units for t in u["times"]]
    all_topics = set().union(*(u["topics"] for u in units)) if units else set()
    all_specifics = set().union(*(u["specifics"] for u in units)) if units else set()
    all_lower = "\n".join(u["lower"] for u in units)

    if c_negated and not any(u["has_negation"] for u in units):
        return {
            "text": clause,
            "status": "conflict",
            "reason": f"出院医嘱“{clause}”与末期病程肯定复诊安排矛盾",
        }
    if "medication_stop" in c_topics and "medication_stop" not in all_topics:
        return {
            "text": clause,
            "status": "unsupported_action",
            "reason": f"出院医嘱含末期病程未证实的停药或禁用指令（{clause}）",
        }
    if "medication_adjust" in c_topics and "medication_adjust" not in all_topics:
        return {
            "text": clause,
            "status": "unsupported_action",
            "reason": f"出院医嘱含末期病程未证实的调药或改量指令（{clause}）",
        }
    if "medication_continue" in c_topics and "medication_continue" not in all_topics:
        return {
            "text": clause,
            "status": "unsupported_action",
            "reason": f"出院医嘱含末期病程未证实的用药指令（{clause}）",
        }
    if "procedure_action" in c_topics and "procedure_action" not in all_topics:
        return {
            "text": clause,
            "status": "unsupported_action",
            "reason": f"出院医嘱含末期病程未证实的处置或操作安排（{clause}）",
        }
    time_mismatch = [t for t in c_times if not any(_timeframes_compatible(t, ct) for ct in all_times)]
    if time_mismatch:
        got_expr = "、".join(dict.fromkeys(t[0] for t in time_mismatch))
        if all_times:
            expected_expr = "、".join(dict.fromkeys(ct[0] for ct in all_times))
            reason = f"出院医嘱时间（{got_expr}）与末期病程候选（{expected_expr}）不一致"
        else:
            reason = f"出院医嘱时间（{got_expr}）在末期病程候选中未见依据"
        return {"text": clause, "status": "time_conflict", "reason": reason}

    missing_specifics = [s for s in sorted(c_specifics) if s not in all_specifics and s not in all_lower]
    if missing_specifics:
        return {
            "text": clause,
            "status": "unsupported",
            "reason": f"出院医嘱含末期候选未提及的复查项目或科室（{'、'.join(missing_specifics)}）",
        }

    missing_topics = [t for t in sorted(c_topics) if t not in all_topics]
    if missing_topics:
        return {
            "text": clause,
            "status": "unsupported",
            "reason": f"出院医嘱“{clause}”超出末期候选覆盖范围，缺乏原文依据",
        }

    # 时间与项目分别出现在不同候选单元中，但没有任何单一单元同时支持其组合（跨条错配）
    if c_times and (c_specifics or c_topics):
        got_expr = "、".join(dict.fromkeys(t[0] for t in c_times))
        return {
            "text": clause,
            "status": "combination_conflict",
            "reason": f"出院医嘱“{clause}”将时间（{got_expr}）与不同候选安排错配组合，未在单条末期原句中同时证实",
        }

    return {
        "text": clause,
        "status": "unsupported",
        "reason": f"出院医嘱“{clause}”未在末期单条候选中找到对应依据",
    }


def verify_advice_items(
    advice_text: str,
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """逐项按独立动作分句与单条候选原子单元绑定核对时间、项目/科室、动作与极性。"""
    items = _split_advice_items(advice_text)
    if not items:
        return {"verified_items": [], "unverified_items": [], "conflicts": []}

    units = _build_advice_candidate_units(candidates)
    exact_unit_compacts = {
        re.sub(r"[\s，,。；;：:、（）()\-]+", "", u["text"])
        for u in units
        if u.get("text")
    }
    verified_items: list[str] = []
    unverified_items: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []

    for item in items:
        if not units:
            entry = {
                "text": item,
                "status": "no_candidates",
                "reason": f"末期病程未提取到院外医嘱线索，条目“{item}”缺乏自动依据",
            }
            unverified_items.append(entry)
            continue

        clauses = _split_advice_clauses(item)
        if not clauses:
            continue

        clause_results: list[tuple[str, bool, dict[str, str] | None]] = []
        is_standalone = len(clauses) == 1
        for clause in clauses:
            if not _is_meaningful_advice_clause(
                clause,
                is_standalone=is_standalone,
                exact_candidate_texts=exact_unit_compacts,
            ):
                entry = {
                    "text": clause,
                    "status": "invalid_fragment",
                    "reason": f"出院医嘱片段“{clause}”缺少实质执行动作，不能单独放行",
                }
                clause_results.append((clause, False, entry))
                continue
            c_times = _extract_advice_timeframes(clause)
            c_topics = _extract_advice_topics(clause)
            c_specifics = _extract_advice_specifics(clause)
            c_negated = bool(_ADVICE_NEGATED_RE.search(clause))
            matched = any(
                _clause_supported_by_unit(clause, c_times, c_topics, c_specifics, c_negated, unit)
                for unit in units
            )
            if matched:
                clause_results.append((clause, True, None))
            else:
                entry = _diagnose_clause_failure(clause, c_times, c_topics, c_specifics, c_negated, units)
                clause_results.append((clause, False, entry))

        failed = [err for _, ok, err in clause_results if not ok and err is not None]
        passed = [clause for clause, ok, _ in clause_results if ok]

        if not failed:
            # 所有独立分句均在单条原子候选中获得证实，完整保留本条医嘱。
            verified_items.append(item)
        else:
            for err in failed:
                unverified_items.append(err)
                if err["status"] in {"conflict", "time_conflict", "combination_conflict", "unsupported_action"}:
                    conflicts.append(err)
            # 仅在不存在明确冲突/错配且存在完整独立合法分句时，单独保留合法分句，彻底剥离无依据/高危新增动作。
            has_blocking_mismatch = any(
                err["status"] in {"conflict", "time_conflict", "combination_conflict", "invalid_fragment"}
                for err in failed
            )
            if passed and not has_blocking_mismatch:
                verified_items.extend(passed)

    return {
        "verified_items": verified_items,
        "unverified_items": unverified_items,
        "conflicts": conflicts,
    }


def evaluate_advice_admission(
    facts: Sequence[Mapping[str, Any]],
    generated_advice: str | None = None,
) -> dict[str, Any]:
    """程序级出院医嘱准入：过滤否定/取消候选，并在模型成文时逐项对照候选核验。"""
    candidates = [
        dict(f)
        for f in facts
        if f.get("section") == "advice" and is_affirmative_advice_quote(str(f.get("quote") or ""))
    ]
    admitted = bool(candidates)
    verified_items: list[str] = []
    unverified_items: list[dict[str, str]] = []
    if not admitted:
        reason = "末期未见明确院外医嘱线索，已拦截自动生成，请核对后补录"
    elif generated_advice is not None:
        check = verify_advice_items(generated_advice, candidates)
        verified_items = check["verified_items"]
        unverified_items = check["unverified_items"]
        if unverified_items and verified_items:
            reason = (
                f"末期检出 {len(candidates)} 条院外医嘱线索：已核验放行 {len(verified_items)} 条，"
                f"已拦截 {len(unverified_items)} 条与原文不一致或无依据的模型建议"
            )
        elif unverified_items:
            reason = (
                f"末期检出 {len(candidates)} 条院外医嘱线索，但模型生成医嘱与原文存在时间或内容不一致，"
                "已拦截全部未核验条目，请对照候选原句人工确认"
            )
        else:
            reason = f"末期检出 {len(candidates)} 条院外医嘱线索，逐项核验通过并附原文供核对"
    else:
        reason = f"末期检出 {len(candidates)} 条院外医嘱线索，已准入并附原文供核对"
    return {
        "admitted": admitted,
        "candidate_count": len(candidates),
        "reason": reason,
        "candidates": candidates,
        "verified_items": verified_items,
        "unverified_items": unverified_items,
    }


def _safe_document_excerpt(content: Any) -> str:
    """过滤文书开头的患者身份/审签头行后再生成不超过 120 字的轻量摘要。"""
    parts = [
        line.strip()
        for line in re.split(r"[\r\n]+|(?<=[。！？])", str(content or ""))
        if line.strip() and not _EXCERPT_IDENTITY_LINE_RE.search(line.strip())
    ]
    compact = re.sub(r"\s+", " ", " ".join(parts)).strip()
    return compact[:119] + "…" if len(compact) > 120 else compact


def build_document_index(
    dated_docs: Sequence[tuple[datetime, Any, Mapping[str, Any]]],
    admitted: Any,
) -> list[dict[str, Any]]:
    """基于本次有效取材文书构造轻量按需文档定位索引（单条摘要不超过 120 字）。"""
    items: list[dict[str, Any]] = []
    for clock, when, doc in dated_docs:
        kind = str(doc.get("document_type") or "")
        excerpt = _safe_document_excerpt(doc.get("content"))
        items.append({
            "document_id": str(doc.get("document_id") or ""),
            "document_type": kind,
            "title": str(doc.get("title") or DOC_CATEGORIES.get(kind, kind)),
            "time": str(when),
            "day": compute_hospital_day(clock, admitted),
            "category": DOC_CATEGORIES.get(kind, "其他"),
            "excerpt": excerpt,
        })
    return items


def evaluate_event_timeline(
    facts: Sequence[Mapping[str, Any]],
    admission: Any,
    course_text: str,
) -> list[dict[str, Any]]:
    """按段落/分句核对必录专项事件的类别与日期覆盖情况，不要求逐字照抄原句。"""
    admitted_dt = admission if isinstance(admission, (date, datetime)) else stamp(admission)
    admitted_date = instant(admitted_dt).date() if admitted_dt else None

    event_facts = [f for f in facts if f.get("event")]
    if not event_facts:
        return []

    same_type_days: dict[str, set[int]] = defaultdict(set)
    event_specs: list[tuple[int, Mapping[str, Any], int, tuple[int, int] | None, str]] = []
    for idx, fact in enumerate(event_facts):
        when_dt = stamp(fact.get("time"))
        day = compute_hospital_day(when_dt, admitted_dt)
        md = (instant(when_dt).month, instant(when_dt).day) if when_dt else None
        date_str = str(fact.get("time") or "")[:10]
        if day >= 1:
            same_type_days[str(fact["event"])].add(day)
        event_specs.append((idx, fact, day, md, date_str))

    paragraphs: list[dict[str, Any]] = []
    for para_raw in re.split(r"[\r\n]+", str(course_text or "")):
        para = para_raw.strip()
        if not para:
            continue
        para_days, para_mds = extract_time_tokens(para, admitted_date)
        sentences = []
        for sent_raw in re.split(r"[。！？；;]+", para):
            sent = sent_raw.strip()
            if not sent:
                continue
            sent_days, sent_mds = extract_time_tokens(sent, admitted_date)
            sent_cats = match_event_categories(sent)
            cleaned_sent = _SAFE_POST_EVENT_NEGATION_RE.sub(" ", sent)
            sent_has_cancel = bool(
                _EVENT_POST_CANCEL_RE.search(cleaned_sent)
                and not _EVENT_EXECUTED_CONFIRM_RE.search(cleaned_sent)
            )
            clauses = []
            # 仅按逗号切分从句，保留顿号（如“第2天、第3天”）在同一分句以识别多日期歧义。
            for clause_raw in re.split(r"[，,]+", sent):
                clause = clause_raw.strip()
                if not clause:
                    continue
                c_days, c_mds = extract_time_tokens(clause, admitted_date)
                c_cats = match_event_categories(clause)
                c_states = {
                    cat: classify_event_mention(clause, cat)
                    for cat in c_cats
                }
                c_states = {k: v for k, v in c_states.items() if v != "none"}
                clauses.append({
                    "days": c_days,
                    "mds": c_mds,
                    "cats": set(c_states.keys()),
                    "states": c_states,
                })
            sent_states: dict[str, set[str]] = defaultdict(set)
            for c in clauses:
                for cat, st in c["states"].items():
                    sent_states[cat].add(st)
            # 整句级兜底：处理跨逗号取消（如“原拟手术，后取消”“住院第3天手术，因发热取消”）。
            for cat in sent_cats:
                if cat not in sent_states:
                    st = classify_event_mention(sent, cat)
                    if st != "none":
                        sent_states[cat].add(st)
                if sent_has_cancel and sent_states[cat]:
                    sent_states[cat] = {"negated_or_cancelled"}
                    for c in clauses:
                        if cat in c["states"]:
                            c["states"][cat] = "negated_or_cancelled"
            sentences.append({
                "days": sent_days,
                "mds": sent_mds,
                "cats": set(sent_states.keys()),
                "states": dict(sent_states),
                "clauses": clauses,
            })
        paragraphs.append({
            "days": para_days,
            "mds": para_mds,
            "sentences": sentences,
        })

    timeline: list[dict[str, Any]] = []
    for idx, fact, day, md, date_str in event_specs:
        cat = str(fact["event"])
        day_label = f"{date_str}（住院第{day}天）" if day >= 1 else date_str
        other_days = same_type_days[cat] - ({day} if day >= 1 else set())

        def _matches_target(days_set: set[int], mds_set: set[tuple[int, int]]) -> bool:
            if day >= 1 and admitted_date is not None:
                return day in days_set
            return md is not None and md in mds_set

        def _distinct_count(days_set: set[int], mds_set: set[tuple[int, int]]) -> int:
            if admitted_date is not None:
                return len(days_set)
            return len(mds_set)

        status = "missing"
        note = f"诊疗经过未检出 {day_label} {cat}记录，请核对原文并补充"

        # 先按同日同类事件汇总全文的覆盖与冲突信号：禁止追加正面文字掩盖未修正的矛盾。
        covered_same_sentence = False
        covered_same_para = False
        has_target_conflict = False
        has_unscoped_negation = False
        has_any_executed = False

        for para in paragraphs:
            para_single_target = (
                _matches_target(para["days"], para["mds"])
                and _distinct_count(para["days"], para["mds"]) == 1
            )
            for sent in para["sentences"]:
                states = sent["states"].get(cat, set())
                if not states:
                    continue
                if "executed" in states:
                    has_any_executed = True

                # 1. 收集目标日冲突与无日期全局否定
                if "negated_or_cancelled" in states:
                    clause_neg_target = any(
                        c["states"].get(cat) == "negated_or_cancelled"
                        and _matches_target(c["days"], c["mds"])
                        for c in sent["clauses"]
                    )
                    sent_neg_target = (
                        _matches_target(sent["days"], sent["mds"])
                        or (_distinct_count(sent["days"], sent["mds"]) == 0 and para_single_target)
                    )
                    if clause_neg_target or sent_neg_target:
                        has_target_conflict = True
                    elif _distinct_count(sent["days"], sent["mds"]) == 0 and _distinct_count(para["days"], para["mds"]) == 0:
                        has_unscoped_negation = True

                # 2. 收集同句/同段已执行覆盖
                if "executed" in states:
                    clause_hit = any(
                        c["states"].get(cat) == "executed"
                        and _matches_target(c["days"], c["mds"])
                        and _distinct_count(c["days"], c["mds"]) == 1
                        for c in sent["clauses"]
                    )
                    target_clause_negated = any(
                        c["states"].get(cat) == "negated_or_cancelled"
                        and _matches_target(c["days"], c["mds"])
                        for c in sent["clauses"]
                    )
                    if clause_hit or (
                        not target_clause_negated
                        and _matches_target(sent["days"], sent["mds"])
                        and _distinct_count(sent["days"], sent["mds"]) == 1
                    ):
                        covered_same_sentence = True
                    elif (
                        para_single_target
                        and "negated_or_cancelled" not in states
                        and _distinct_count(sent["days"], sent["mds"]) == 0
                    ):
                        covered_same_para = True

        has_target_executed = covered_same_sentence or covered_same_para

        if has_target_conflict:
            status = "conflict"
            if has_target_executed:
                note = (
                    f"诊疗经过对 {day_label} {cat}同时存在已实施与未行/取消的矛盾表述，"
                    "请删除或修正冲突句后再复检"
                )
            else:
                note = (
                    f"诊疗经过写明 {day_label} 未实施或取消{cat}，与原始{cat}记录冲突，请核实原文并修正"
                )
        elif has_unscoped_negation and not has_any_executed:
            status = "conflict"
            note = (
                f"诊疗经过存在未行/取消{cat}表述且未检出 {day_label} 已实施记录，"
                f"与原始{cat}记录冲突，请核实原文并修正"
            )
        elif has_unscoped_negation and has_target_executed:
            status = "conflict"
            note = (
                f"诊疗经过仍残留未行/取消{cat}的矛盾表述，与 {day_label} {cat}记录冲突，"
                "请删除或修正冲突句后再复检"
            )
        elif covered_same_sentence:
            status = "covered"
            note = f"诊疗经过同句已覆盖 {day_label} {cat}记录"
        elif covered_same_para:
            status = "covered"
            note = f"诊疗经过同段已覆盖 {day_label} {cat}记录"
        else:
            # 归属或执行态待确认（仅计划/拟行 / 多日期歧义 / 提及但缺住院日 / 标注日期与原文不一致）
            ambiguous_reason = ""
            for para in paragraphs:
                for sent in para["sentences"]:
                    states = sent["states"].get(cat, set())
                    if not states:
                        continue
                    s_cnt = _distinct_count(sent["days"], sent["mds"])
                    p_cnt = _distinct_count(para["days"], para["mds"])
                    if "planned_only" in states and "executed" not in states:
                        if (
                            _matches_target(sent["days"], sent["mds"])
                            or (s_cnt == 0 and _matches_target(para["days"], para["mds"]))
                            or (s_cnt == 0 and p_cnt == 0)
                        ):
                            ambiguous_reason = (
                                f"诊疗经过仅提及计划/拟行{cat}，未明确已实施，请核对 {day_label} 实际执行情况"
                            )
                            break
                    if "executed" not in states:
                        continue
                    if s_cnt > 1 and _matches_target(sent["days"], sent["mds"]):
                        ambiguous_reason = f"同句出现多个日期，请核对 {day_label} {cat}的日期归属"
                        break
                    if s_cnt == 0 and p_cnt > 1 and _matches_target(para["days"], para["mds"]):
                        ambiguous_reason = f"同段出现多个日期，请核对 {day_label} {cat}的日期归属"
                        break
                    if s_cnt == 0 and p_cnt == 0:
                        ambiguous_reason = f"诊疗经过已提及{cat}但缺少对应住院日或明确日期，请核对 {day_label} 归属"
                        break
                    candidate_days = sent["days"] if s_cnt > 0 else para["days"]
                    if candidate_days and not _matches_target(candidate_days, sent["mds"] or para["mds"]):
                        if candidate_days - other_days:
                            ambiguous_reason = (
                                f"诊疗经过提及{cat}但标注日期与原文 {day_label} 不一致，请核对归属"
                            )
                            break
                if ambiguous_reason:
                    break

            if ambiguous_reason:
                status = "ambiguous"
                note = ambiguous_reason

        doc_id = str(fact.get("document_id") or "")
        doc_type = str(fact.get("document_type") or "")
        timeline.append({
            "event_key": f"ev_{idx}_{doc_id or doc_type}",
            "event": cat,
            "day": day,
            "date": date_str,
            "time": str(fact.get("time") or ""),
            "title": str(fact.get("title") or cat),
            "document_id": doc_id,
            "document_type": doc_type,
            "quote": str(fact.get("quote") or ""),
            "status": status,
            "note": note,
        })

    return timeline


def summarize_event_timeline(timeline: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """汇总专项事件时间线核对计数。"""
    return {
        "total": len(timeline),
        "covered": sum(1 for item in timeline if item.get("status") == "covered"),
        "ambiguous": sum(1 for item in timeline if item.get("status") == "ambiguous"),
        "missing": sum(1 for item in timeline if item.get("status") == "missing"),
        "conflict": sum(1 for item in timeline if item.get("status") == "conflict"),
    }
