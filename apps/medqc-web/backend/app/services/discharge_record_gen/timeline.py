"""独立后置质控：专项事件时间线核对、出院医嘱原句对齐准入与按需文档索引。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
import re
from typing import Any, Mapping, Sequence
import unicodedata

from .facts import EVENT_PATTERNS, is_affirmative_advice_quote, instant, stamp
from .privacy import _CLINICIAN_TITLE_PAT, _mask_unstructured_clinician_names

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
    "mr_surgery": "手术/操作",
    "rescue_record": "抢救",
    "bloodtrans_record": "输血",
    "transfer_in_record": "转入",
    "transfer_out_record": "转出",
    "crisis_value_record": "危急值",
    "pathology_exam_report": "病理",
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
_EVENT_NON_EXEC_RE = re.compile(
    r"知情同意书|同意书|术前谈话|签字|签署|告知风险|风险告知|术前讨论|病例讨论|术前评估|评估是否"
)
# 白名单执行证据：只有明确体现事件已实施/已完成/已发生，才判 executed；否则进入人工核对。
_EVENT_EXECUTED_PATTERNS: dict[str, re.Pattern[str]] = {
    "手术": re.compile(
        r"(?:已行|施行|实施|行|完成|接受)[^，,。；;\n]{0,18}(?:手术|术式|切除术|成形术|固定术|植入术|修补术|重建术|置换术|"
        r"吻合术|造瘘术|取石术|引流术|清创术|活检术|穿刺术|置管术|中心静脉置管|PICC|术)"
        r"|手术(?:顺利|完成|成功|名称|经过|过程)|术程顺利|术中|术后|全麻下|局麻下|硬膜外麻醉下|腰麻下",
        re.I,
    ),
    "抢救": re.compile(
        r"(?:已行|施行|实施|行|予|给予|进行|开展|启动|经)[^，,。；;\n]{0,12}(?:抢救|心肺复苏|胸外按压|电除颤|气管插管|呼吸机辅助)"
        r"|按抢救流程(?:处理|处置|施救|执行)|抢救(?:成功|顺利|有效|过程|经过|记录)|心肺复苏|胸外按压|电除颤|气管插管|呼吸机辅助"
    ),
    "输血": re.compile(
        r"(?:已行|施行|实施|行|予|给予|输注|输)[^，,。；;\n]{0,14}(?:输血|血浆|红细胞|血小板|冷沉淀|全血)"
        r"|输血(?:记录|过程|顺利|完毕|治疗)"
    ),
    "转入": re.compile(r"转入|转我科|转来|转回|(?:由|从)[^，,。；;\n]{1,10}(?:转至|转往|转科)"),
    "转出": re.compile(r"转出|转入他科|转ICU|转重症|转至[^，,。；;\n]{1,12}科|转往[^，,。；;\n]{1,12}科|转科至", re.I),
    "危急值": re.compile(r"危急值|危急报告"),
    "病理": re.compile(r"病理(?:诊断|回报|结果|提示|示|报告)|病检(?:结果|示|提示)|免疫组化|冰冻切片|石蜡切片|活检结果"),
}
_EVENT_PRE_NEGATION_PATTERNS: dict[str, re.Pattern[str]] = {
    cat: re.compile(rf"{_EVENT_PRE_NEGATION_PREFIX}[^，,。；;\n]{{0,8}}(?:{pat.pattern})", pat.flags)
    for cat, pat in EVENT_PATTERNS.items()
}
_EVENT_PRE_PLAN_PATTERNS: dict[str, re.Pattern[str]] = {
    cat: re.compile(rf"{_EVENT_PRE_PLAN_PREFIX}[^，,。；;\n]{{0,8}}(?:{pat.pattern})", pat.flags)
    for cat, pat in EVENT_PATTERNS.items()
}

# 医嘱来源对齐相关最小确定性正则（不再使用宽泛语义主题桶或逗号半句放行）。
_ADVICE_NEGATED_RE = re.compile(
    r"(?:暂不|不予|无需|不需要|不必|取消|未安排|不安排|暂缓|放弃|拒绝|暂无|目前无|无明确)"
    r"[^，,。；;\n]{0,10}(?:出院后|离院后|院外|门诊|返院|定期)?"
    r"(?:复诊|复查|随访|随诊|拆线|换药|康复|治疗|安排|医嘱|指导)"
    r"|(?:出院医嘱|出院指导|复诊|复查|随访|随诊|返院(?:复查|拆线|换药))"
    r"[^，,。；;\n]{0,6}(?:暂不安排|取消|暂缓|无需|不需要|未安排|不予|不必|放弃|拒绝|暂无|无明确)"
)
_ADVICE_CONDITION_RE = re.compile(
    r"(?:如|若|如果|一旦|遇有?|如有|若有|如出现|若出现|如发生|若发生|必要时|除非|否则|当出现)"
)
_ADVICE_TIME_RE = re.compile(
    r"(?<!每)(?<!每日)(?<!每天)(?<!一日)"
    r"(?P<expr>半(?:个)?月|半年|"
    r"(?P<num>\d+(?:\.\d+)?|[一二两三四五六七八九十]{1,3})"
    r"(?:\s*[-~～至到]\s*(?P<num2>\d+(?:\.\d+)?|[一二两三四五六七八九十]{1,3}))?"
    r"\s*(?P<unit>天|日|周|星期|礼拜|个?月|年))"
)
_ADVICE_FRAGMENT_STRIP_RE = re.compile(
    r"^(?:出院后|离院后|院外|术后|出院时|返院后|注意|建议|请|嘱|应|须|需)+$"
)
_REDACTED_STAFF_TOKEN = "[医务人员已脱敏]"
_REDACTED_STAFF_WITH_TITLE_RE = re.compile(
    rf"{re.escape(_REDACTED_STAFF_TOKEN)}\s*(?:{_CLINICIAN_TITLE_PAT})?"
)
_REDACTED_STAFF_CLINIC_RE = re.compile(
    rf"{re.escape(_REDACTED_STAFF_TOKEN)}\s*(?:{_CLINICIAN_TITLE_PAT})?\s*门诊"
)
_EMPTY_PARENS_RE = re.compile(r"[（(]\s*[，,、；;：:\s]*\s*[）)]")
_LEADING_PAREN_SEP_RE = re.compile(r"([（(])\s*[，,、；;：:]+\s*")
_TRAILING_PAREN_SEP_RE = re.compile(r"\s*[，,、；;：:]+\s*([）)])")


def _cleanup_redacted_advice_variant(text: str) -> str:
    """清理仅因去掉医护姓名/紧邻职称而残留的空括号与边缘分隔符，严禁删除括号内随访时间、地点、剂量或条件。"""
    cleaned = _LEADING_PAREN_SEP_RE.sub(r"\1", text)
    cleaned = _TRAILING_PAREN_SEP_RE.sub(r"\1", cleaned)
    cleaned = _EMPTY_PARENS_RE.sub("", cleaned)
    cleaned = re.sub(r"[，,]{2,}", "，", cleaned)
    return cleaned.strip()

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
    if not (1 <= month <= 12 and 1 <= day <= 31) or admitted_date is None:
        return None
    candidates: list[date] = []
    for year in (admitted_date.year, admitted_date.year + 1, admitted_date.year - 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    if not candidates:
        return None
    in_stay = [d for d in candidates if 0 <= (d - admitted_date).days <= 365]
    if in_stay:
        return min(in_stay, key=lambda d: (d - admitted_date).days)
    return min(candidates, key=lambda d: abs((d - admitted_date).days))


def extract_time_tokens(text: str, admitted_date: date | None) -> tuple[set[int], set[tuple[int, int]]]:
    """从文本中提取住院相对日集合与 (月, 日) 集合，排除术后日、周期等非住院相对日。"""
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


_EVENT_DONE_OVERRIDE_RE = re.compile(
    r"已完成|已实施|已施行|顺利完成|过程顺利|术程顺利|抢救成功|输注完毕"
)


def classify_event_mention(text: str, cat: str) -> str:
    """判定单个分句中某专项事件的表述极性：
    none / executed / planned_only / non_exec_mention / bare_mention / negated_or_cancelled。
    """
    pattern = EVENT_PATTERNS.get(cat)
    if not pattern or not text:
        return "none"
    cleaned = _SAFE_POST_EVENT_NEGATION_RE.sub(" ", text)
    if not pattern.search(cleaned):
        return "none"
    if _EVENT_PRE_NEGATION_PATTERNS[cat].search(cleaned):
        return "negated_or_cancelled"
    has_done = bool(_EVENT_DONE_OVERRIDE_RE.search(cleaned))
    if _EVENT_PRE_PLAN_PATTERNS[cat].search(cleaned) and not has_done:
        return "planned_only"
    exec_re = _EVENT_EXECUTED_PATTERNS[cat]
    has_exec = bool(exec_re.search(cleaned))
    if _EVENT_POST_CANCEL_RE.search(cleaned) and not has_done:
        return "negated_or_cancelled"
    if _EVENT_NON_EXEC_RE.search(cleaned) and not has_done:
        return "non_exec_mention"
    if has_exec:
        return "executed"
    return "bare_mention"


def _split_advice_items(advice_text: str) -> list[str]:
    """将出院医嘱正文拆分为完整独立条目，严格保护小数（如 1.5周）、剂量规格与日期不被误拆为编号。"""
    text = str(advice_text or "").strip()
    if not text:
        return []
    expanded = re.sub(
        r"(?<=[。；;！!\s:：])(?=(?:[（(]\d{1,2}[）)]|\d{1,2}[、）)]|\d{1,2}\.(?!\d)))",
        "\n",
        text,
    )
    items: list[str] = []
    for chunk in re.split(r"[\r\n。；;！!]+", expanded):
        cleaned = re.sub(r"^\s*(?:出院医嘱|出院指导|医嘱|嘱)\s*[:：]\s*", "", chunk)
        cleaned = re.sub(
            r"^\s*(?:[（(]\d{1,2}[）)]|\d{1,2}[、）)]|\d{1,2}\.(?!\d)|[-•·])\s*",
            "",
            cleaned,
        ).strip()
        if cleaned:
            items.append(cleaned)
    return items


def _normalize_advice_text(text: str) -> str:
    """无损规范化：全半角统一、去空白标点与句首冗余引导词，不改变药名、方向、条件、时点或极性。"""
    norm = unicodedata.normalize("NFKC", str(text or ""))
    norm = re.sub(r"[\s，,。；;：:、（）()\-！!？?]+", "", norm)
    norm = re.sub(r"^(?:出院医嘱|出院指导|出院后|离院后|院外|医嘱|嘱)+", "", norm)
    norm = re.sub(r"给予|予以", "予", norm)
    return norm.lower()


def _extract_advice_time_labels(text: str) -> list[str]:
    return list(dict.fromkeys(m.group("expr").strip() for m in _ADVICE_TIME_RE.finditer(text or "")))


def _split_top_level_commas(text: str) -> list[str]:
    """仅按括号外的顶层逗号切分并列医嘱分句，保护括号内剂量/频次/疗程（如“（4粒 po tid，连服1周）”）不被拆断。"""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch in "（(":
            depth += 1
            buf.append(ch)
        elif ch in "）)":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch in "，," and depth == 0:
            chunk = "".join(buf).strip()
            if chunk:
                parts.append(chunk)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _build_advice_candidate_units(
    candidates: Sequence[Mapping[str, Any]],
    *,
    staff_names: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """从末期有效医嘱原句构造肯定型原子安排单元：
    1. 剔除否定/取消分句（如“无需复查肝功能”绝不进入肯定候选）；
    2. 含条件词的复合句保持完整原子性，绝不拆出无条件后果动作；
    3. 非条件并列肯定句同时保留整句与独立肯定分句，允许模型合法分条编号。
    """
    units: list[dict[str, Any]] = []
    seen_norms: set[str] = set()

    def _add(raw_text: str) -> None:
        text = str(raw_text or "").strip()
        norm = _normalize_advice_text(text)
        if not norm or _ADVICE_FRAGMENT_STRIP_RE.fullmatch(norm) or norm in seen_norms:
            return
        seen_norms.add(norm)
        units.append({
            "text": text,
            "norm": norm,
            "times": _extract_advice_time_labels(text),
        })
        # 若原句含被入站脱敏门禁屏蔽的医护姓名（模型严禁输出该姓名或脱敏占位符），
        # 仅允许替换医护姓名本身（或紧邻职称），严禁删除整段括号及其中的随访时间、地点、剂量或条件。
        masked = text
        for staff in staff_names:
            clean_staff = str(staff or "").strip()
            if clean_staff and clean_staff in masked:
                masked = masked.replace(clean_staff, _REDACTED_STAFF_TOKEN)
        masked = _mask_unstructured_clinician_names(masked)
        if masked != text and _REDACTED_STAFF_TOKEN in masked:
            variants = [
                _cleanup_redacted_advice_variant(masked.replace(_REDACTED_STAFF_TOKEN, "")),
                _cleanup_redacted_advice_variant(_REDACTED_STAFF_WITH_TITLE_RE.sub("", masked)),
            ]
            if _REDACTED_STAFF_CLINIC_RE.search(masked) and re.search(r"复查|复诊|随访|随诊", masked):
                for replacement in ("门诊复查", "门诊复诊", "门诊随访"):
                    variants.append(
                        _cleanup_redacted_advice_variant(_REDACTED_STAFF_CLINIC_RE.sub(replacement, masked))
                    )
            for v_clean in variants:
                v_norm = _normalize_advice_text(v_clean)
                if v_norm and not _ADVICE_FRAGMENT_STRIP_RE.fullmatch(v_norm) and v_norm not in seen_norms:
                    seen_norms.add(v_norm)
                    units.append({
                        "text": v_clean,
                        "norm": v_norm,
                        "times": _extract_advice_time_labels(v_clean),
                    })

    for cand in candidates:
        quote = str(cand.get("quote") or "").strip()
        if not quote:
            continue
        for sent in _split_advice_items(quote):
            clauses = _split_top_level_commas(sent)
            has_condition = bool(_ADVICE_CONDITION_RE.search(sent))
            has_negated_clause = any(_ADVICE_NEGATED_RE.search(c) for c in clauses)

            if has_condition:
                # 条件句不可拆分：只有整句无否定复诊时才整体作为唯一原子候选。
                if not _ADVICE_NEGATED_RE.search(sent):
                    _add(sent)
                continue

            if has_negated_clause:
                # 剔除否定分句（如“出院后无需复查肝功能”），仅保留剩余肯定安排。
                affirmative_clauses = [
                    c for c in clauses
                    if not _ADVICE_NEGATED_RE.search(c)
                    and not _ADVICE_FRAGMENT_STRIP_RE.fullmatch(_normalize_advice_text(c))
                ]
                for c in affirmative_clauses:
                    _add(c)
                if len(affirmative_clauses) >= 2:
                    _add("，".join(affirmative_clauses))
                continue

            _add(sent)
            # 合并纯前导引导词（如“出院后，1周门诊复查”）后再拆非条件独立并列项。
            merged_clauses: list[str] = []
            pending_lead = ""
            for c in clauses:
                cn = _normalize_advice_text(c)
                if not cn:
                    pending_lead = f"{pending_lead}{c}" if pending_lead else c
                    continue
                merged_clauses.append(f"{pending_lead}，{c}" if pending_lead else c)
                pending_lead = ""
            if len(merged_clauses) >= 2:
                for c in merged_clauses:
                    _add(c)
                # 允许非条件并列肯定句按相邻连续子句合法组合（如“注意休息，低脂饮食”），仍严格限定于同一原句内。
                for start_i in range(len(merged_clauses)):
                    for end_i in range(start_i + 2, len(merged_clauses) + 1):
                        _add("，".join(merged_clauses[start_i:end_i]))
    return units


def verify_advice_items(
    advice_text: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    staff_names: Sequence[str] = (),
) -> dict[str, Any]:
    """按单条来源原句严格对齐核验出院医嘱：禁止拆句放行半句、禁止跨条拼接、禁止改药名/方向/条件。"""
    items = _split_advice_items(advice_text)
    if not items:
        return {"verified_items": [], "unverified_items": [], "conflicts": []}

    units = _build_advice_candidate_units(candidates, staff_names=staff_names)
    unit_norms = {u["norm"] for u in units}
    all_cand_times = list(dict.fromkeys(t for u in units for t in u["times"]))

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

        norm_item = _normalize_advice_text(item)
        if not norm_item or _ADVICE_FRAGMENT_STRIP_RE.fullmatch(norm_item):
            entry = {
                "text": item,
                "status": "invalid_fragment",
                "reason": f"出院医嘱片段“{item}”缺少实质执行动作，不能单独放行",
            }
            unverified_items.append(entry)
            conflicts.append(entry)
            continue

        if norm_item in unit_norms:
            verified_items.append(item)
            continue

        # 未与任何单条肯定型候选原句等价：整条拦截并给出清晰差异说明，绝不拆逗号放行半句。
        item_times = _extract_advice_time_labels(item)
        mismatched_times = [t for t in item_times if t not in all_cand_times]
        if mismatched_times:
            got_expr = "、".join(mismatched_times)
            if all_cand_times:
                expected_expr = "、".join(all_cand_times)
                reason = f"出院医嘱时间（{got_expr}）与末期病程候选（{expected_expr}）不一致，请对照原句核实"
            else:
                reason = f"出院医嘱时间（{got_expr}）在末期病程候选中未见依据，请对照原句核实"
            entry = {"text": item, "status": "time_conflict", "reason": reason}
            unverified_items.append(entry)
            conflicts.append(entry)
        else:
            entry = {
                "text": item,
                "status": "unverified_rewrite",
                "reason": f"出院医嘱“{item}”与末期病程单条候选原句不一致（可能存在对象、方向、条件或跨条组合变更），请对照原句核实",
            }
            unverified_items.append(entry)
            conflicts.append(entry)

    return {
        "verified_items": verified_items,
        "unverified_items": unverified_items,
        "conflicts": conflicts,
    }


def evaluate_advice_admission(
    facts: Sequence[Mapping[str, Any]],
    generated_advice: str | None = None,
    *,
    staff_names: Sequence[str] = (),
) -> dict[str, Any]:
    """程序级出院医嘱准入：过滤否定/取消候选，并在模型成文时按单条原句严格对齐核验。"""
    candidates = [
        dict(f)
        for f in facts
        if f.get("section") == "advice"
        and (
            is_affirmative_advice_quote(str(f.get("quote") or ""))
            or (
                bool(f.get("advice_block_inherited"))
                and bool(str(f.get("quote") or "").strip())
                and not _ADVICE_NEGATED_RE.search(str(f.get("quote") or ""))
            )
        )
    ]
    admitted = bool(candidates)
    verified_items: list[str] = []
    unverified_items: list[dict[str, str]] = []
    if not admitted:
        reason = "末期未见明确院外医嘱线索，已拦截自动生成，请核对后补录"
    elif generated_advice is not None:
        if not str(generated_advice).strip():
            reason = f"末期检出 {len(candidates)} 条院外医嘱线索，模型未生成出院医嘱，请对照原句补录"
        else:
            check = verify_advice_items(generated_advice, candidates, staff_names=staff_names)
            verified_items = check["verified_items"]
            unverified_items = check["unverified_items"]
            if unverified_items and verified_items:
                reason = (
                    f"末期检出 {len(candidates)} 条院外医嘱线索：已原句核验放行 {len(verified_items)} 条，"
                    f"已拦截 {len(unverified_items)} 条未与单条候选一致的模型建议"
                )
            elif unverified_items:
                reason = (
                    f"末期检出 {len(candidates)} 条院外医嘱线索，但模型生成医嘱与单条候选原句不一致，"
                    "已拦截全部未核验条目，请对照候选原句人工确认"
                )
            else:
                reason = f"末期检出 {len(candidates)} 条院外医嘱线索，逐条原句对齐通过并附原文供核对"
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
    """按分句局部绑定日期、执行证据与取消极性，核对必录专项事件覆盖与矛盾。"""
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

    def _distinct_count(days_set: set[int], mds_set: set[tuple[int, int]]) -> int:
        return len(days_set) if admitted_date is not None else len(mds_set)

    # 逐段/逐句/逐分句解析，并严格把日期、执行态、取消态绑定到对应分句，避免跨处置、跨日串扰。
    mentions: list[dict[str, Any]] = []
    for para_raw in re.split(r"[\r\n]+", str(course_text or "")):
        para = para_raw.strip()
        if not para:
            continue
        para_days, para_mds = extract_time_tokens(para, admitted_date)
        para_cnt = _distinct_count(para_days, para_mds)

        for sent_raw in re.split(r"[。！？；;]+", para):
            sent = sent_raw.strip()
            if not sent:
                continue
            clauses: list[dict[str, Any]] = []
            # 仅按逗号切分从句，保留顿号（如“第2天、第3天”）在同一分句以识别多日期歧义。
            for clause_raw in re.split(r"[，,]+", sent):
                clause = clause_raw.strip()
                if not clause:
                    continue
                c_days, c_mds = extract_time_tokens(clause, admitted_date)
                c_cats = match_event_categories(clause)
                c_states = {
                    cat: st
                    for cat in c_cats
                    if (st := classify_event_mention(clause, cat)) != "none"
                }
                cleaned_clause = _SAFE_POST_EVENT_NEGATION_RE.sub(" ", clause)
                clauses.append({
                    "text": clause,
                    "days": c_days,
                    "mds": c_mds,
                    "states": c_states,
                    "has_cancel": bool(_EVENT_POST_CANCEL_RE.search(cleaned_clause)),
                })

            # 跨分句局部承接：仅当后续分句既无新事件类别也无新日期且明确表达取消（如“因发热取消”“后取消”），
            # 才向紧邻前一个带事件的分句传播取消；“已予退热”“取消输血”等绝不跨事件串扰。
            for ci, c in enumerate(clauses):
                if c["has_cancel"] and not c["states"] and _distinct_count(c["days"], c["mds"]) == 0:
                    for pj in range(ci - 1, -1, -1):
                        if clauses[pj]["states"]:
                            for cat, prev_state in list(clauses[pj]["states"].items()):
                                if prev_state in {"bare_mention", "planned_only", "executed"}:
                                    clauses[pj]["states"][cat] = "negated_or_cancelled"
                            break

            # 为每个带事件的分句绑定有效日期：优先分句自身日期，其次紧邻前驱无冲突日期，再次同段日期。
            last_days: set[int] = set()
            last_mds: set[tuple[int, int]] = set()
            for c in clauses:
                c_cnt = _distinct_count(c["days"], c["mds"])
                if c_cnt > 0:
                    eff_days, eff_mds, scope = c["days"], c["mds"], "clause"
                    last_days, last_mds = c["days"], c["mds"]
                elif _distinct_count(last_days, last_mds) > 0:
                    eff_days, eff_mds, scope = last_days, last_mds, "clause"
                elif para_cnt > 0:
                    eff_days, eff_mds, scope = para_days, para_mds, "para"
                else:
                    eff_days, eff_mds, scope = set(), set(), "none"

                for cat, state in c["states"].items():
                    mentions.append({
                        "cat": cat,
                        "state": state,
                        "days": eff_days,
                        "mds": eff_mds,
                        "cnt": _distinct_count(eff_days, eff_mds),
                        "scope": scope,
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

        cat_mentions = [m for m in mentions if m["cat"] == cat]
        has_any_executed = any(m["state"] == "executed" for m in cat_mentions)

        covered_clause = any(
            m["state"] == "executed" and m["scope"] == "clause" and m["cnt"] == 1 and _matches_target(m["days"], m["mds"])
            for m in cat_mentions
        )
        covered_para = any(
            m["state"] == "executed" and m["scope"] == "para" and m["cnt"] == 1 and _matches_target(m["days"], m["mds"])
            for m in cat_mentions
        )
        has_target_conflict = any(
            m["state"] == "negated_or_cancelled" and m["cnt"] >= 1 and _matches_target(m["days"], m["mds"])
            for m in cat_mentions
        )
        has_unscoped_negation = any(
            m["state"] == "negated_or_cancelled" and m["cnt"] == 0
            for m in cat_mentions
        )
        has_target_executed = covered_clause or covered_para

        status = "missing"
        note = f"诊疗经过未检出 {day_label} {cat}记录，请核对原文并补充"

        if has_target_conflict:
            status = "conflict"
            if has_target_executed:
                note = (
                    f"诊疗经过对 {day_label} {cat}同时存在已实施与未行/取消的矛盾表述，"
                    "请删除或修正冲突句后再复检"
                )
            else:
                note = f"诊疗经过写明 {day_label} 未实施或取消{cat}，与原始{cat}记录冲突，请核实原文并修正"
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
        elif covered_clause:
            status = "covered"
            note = f"诊疗经过同句已覆盖 {day_label} {cat}记录"
        elif covered_para:
            status = "covered"
            note = f"诊疗经过同段已覆盖 {day_label} {cat}记录"
        else:
            ambiguous_reason = ""
            for m in cat_mentions:
                st = m["state"]
                matches = _matches_target(m["days"], m["mds"])
                if st == "planned_only" and (matches or m["cnt"] == 0):
                    ambiguous_reason = f"诊疗经过仅提及计划/拟行{cat}，未明确已实施，请核对 {day_label} 实际执行情况"
                    break
                if st in {"non_exec_mention", "bare_mention"} and (matches or m["cnt"] == 0):
                    ambiguous_reason = f"诊疗经过仅提及{cat}相关文书或筹备，未明确已实施，请核对 {day_label} 实际执行情况"
                    break
                if st == "executed":
                    if m["cnt"] > 1 and matches:
                        ambiguous_reason = f"同句或同段出现多个日期，请核对 {day_label} {cat}的日期归属"
                        break
                    if m["cnt"] == 0:
                        ambiguous_reason = f"诊疗经过已提及{cat}但缺少对应住院日或明确日期，请核对 {day_label} 归属"
                        break
                    if m["days"] and not matches and (m["days"] - other_days):
                        ambiguous_reason = f"诊疗经过提及{cat}但标注日期与原文 {day_label} 不一致，请核对归属"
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
