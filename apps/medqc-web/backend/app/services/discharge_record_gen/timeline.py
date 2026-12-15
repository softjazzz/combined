"""独立后置质控：专项事件时间线核对、出院医嘱准入与按需文档索引。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
import re
from typing import Any, Mapping, Sequence

from .facts import instant, stamp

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
_REL_DAY_RANGE_RE = re.compile(r"(?:住院|入院)?第\s*(\d{1,3})\s*[-~～至到]\s*(\d{1,3})\s*[天日]")
_REL_DAY_ARABIC_RE = re.compile(r"(?:住院|入院)?第\s*(\d{1,3})\s*[天日]")
_REL_DAY_CN_RE = re.compile(r"(?:住院|入院)?第([一二三四五六七八九十两]{1,3})[天日]")
_REL_DAY_D_RE = re.compile(r"(?<![A-Za-z0-9])[Dd](\d{1,3})(?![A-Za-z0-9])")
_ADMISSION_DAY_RE = re.compile(r"入院当[天日]")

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


def evaluate_advice_admission(facts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """程序级出院医嘱准入：基于末期有效医嘱候选决定是否允许模型输出出院医嘱。"""
    candidates = [dict(f) for f in facts if f.get("section") == "advice"]
    admitted = bool(candidates)
    reason = (
        f"末期检出 {len(candidates)} 条院外医嘱线索，已准入并附原文供核对"
        if admitted
        else "末期未见明确院外医嘱线索，已拦截自动生成，请核对后补录"
    )
    return {
        "admitted": admitted,
        "candidate_count": len(candidates),
        "reason": reason,
        "candidates": candidates,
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
            clauses = []
            # 仅按逗号切分从句，保留顿号（如“第2天、第3天”）在同一分句以识别多日期歧义。
            for clause_raw in re.split(r"[，,]+", sent):
                clause = clause_raw.strip()
                if not clause:
                    continue
                c_days, c_mds = extract_time_tokens(clause, admitted_date)
                clauses.append({
                    "days": c_days,
                    "mds": c_mds,
                    "cats": match_event_categories(clause),
                })
            sentences.append({
                "days": sent_days,
                "mds": sent_mds,
                "cats": sent_cats,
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

        # 1. 优先判定同句（含分句）明确覆盖
        covered_same_sentence = False
        for para in paragraphs:
            for sent in para["sentences"]:
                if cat not in sent["cats"]:
                    continue
                # 若命中类别的分句自身仅携带目标日期，则明确覆盖（即便同句其他分句含别的日期）
                clause_hit = any(
                    cat in c["cats"]
                    and _matches_target(c["days"], c["mds"])
                    and _distinct_count(c["days"], c["mds"]) == 1
                    for c in sent["clauses"]
                )
                if clause_hit or (
                    _matches_target(sent["days"], sent["mds"])
                    and _distinct_count(sent["days"], sent["mds"]) == 1
                ):
                    covered_same_sentence = True
                    break
            if covered_same_sentence:
                break

        if covered_same_sentence:
            status = "covered"
            note = f"诊疗经过同句已覆盖 {day_label} {cat}记录"
        else:
            # 2. 同段无冲突相对日/绝对日覆盖（事件句无自携带日期，且所在段落仅含单一目标日期）
            covered_same_para = False
            for para in paragraphs:
                if not (_matches_target(para["days"], para["mds"]) and _distinct_count(para["days"], para["mds"]) == 1):
                    continue
                if any(
                    cat in sent["cats"] and _distinct_count(sent["days"], sent["mds"]) == 0
                    for sent in para["sentences"]
                ):
                    covered_same_para = True
                    break

            if covered_same_para:
                status = "covered"
                note = f"诊疗经过同段已覆盖 {day_label} {cat}记录"
            else:
                # 3. 归属待确认（多日期歧义 / 提及但缺日期 / 标注日期与原文不一致）
                ambiguous_reason = ""
                for para in paragraphs:
                    for sent in para["sentences"]:
                        if cat not in sent["cats"]:
                            continue
                        s_cnt = _distinct_count(sent["days"], sent["mds"])
                        p_cnt = _distinct_count(para["days"], para["mds"])
                        if s_cnt > 1 and _matches_target(sent["days"], sent["mds"]):
                            ambiguous_reason = f"同句出现多个日期，请核对 {day_label} {cat}的日期归属"
                            break
                        if s_cnt == 0 and p_cnt > 1 and _matches_target(para["days"], para["mds"]):
                            ambiguous_reason = f"同段出现多个日期，请核对 {day_label} {cat}的日期归属"
                            break
                        if s_cnt == 0 and p_cnt == 0:
                            ambiguous_reason = f"诊疗经过已提及{cat}但缺少对应日期，请核对 {day_label} 归属"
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
    }
