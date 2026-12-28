"""受控文书分类与逐句取证。保留完整语句，不重写数值、否定词或治疗意图。"""
from datetime import date, datetime, time, timedelta
import re

from fastapi import HTTPException

from ..discharge_time import HOSPITAL_TIMEZONE, hospital_business_time
from ..patient_panorama_service import _normalize_documents
from .sources import Material, valid

EVENTS = {
    "surgery_record": "手术", "mr_surgery": "手术", "rescue_record": "抢救", "bloodtrans_record": "输血",
    "transfer_in_record": "转入", "transfer_out_record": "转出",
    "crisis_value_record": "危急值", "pathology_exam_report": "病理",
}
_INVASIVE_MR_SURGERY = re.compile(
    r"术|置管|穿刺|活检|引流|支架|造影|内镜|插管|切开|清创|缝合|止血|消融|取石|透析|PICC|CVC",
    re.I,
)
_TRANSFER_DOCS = frozenset({"transfer_in_record", "transfer_out_record"})
EVENT_PATTERNS = {
    "手术": re.compile(
        r"手术|术式|术后|术中|切除术|成形术|固定术|植入术|修补术|重建术|置换术|"
        r"吻合术|造瘘术|取石术|引流术|清创术|活检术|穿刺术|置管术|中心静脉置管|PICC|行[^，。；\n]{1,18}术",
        re.I,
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
COURSES = {"daily_course_record", "senior_course_record", "postsurg_firstcourse_record",
           "summary_record", "consultation_record", "first_course_record"}
REPORTS = {"exam_item_report", "labtest_item_report", "exam_master"}
ADMISSION = {"admission_record", "first_course_record", "admission_record_diagnosis"}
TARGET = re.compile(r"discharge[_ -]?(?:record|summary)|出院(?:记录|小结|总结)|入出院记录", re.I)
PLACEHOLDER = re.compile(r"待补|待填|待确认|待核对|未填写|请选择|请填写|详见病历|_{2,}|[×X]{3,}")
# 只剥离独立的文书办理短语，不能放行引用、粘贴的出院记录或其后续段落。
_DOCUMENT_TASK = re.compile(
    r"(?:^|(?<=[。；\n]))\s*(?:今日|已)?(?:完善|书写|完成|打印)出院(?:记录|小结|总结)(?:[，,；。]|$)"
)
PLAN = re.compile(r"出院医嘱|出院后|离院后|出院指导|复诊|随访|随诊|复查时间|门诊复查|定期复查|"
                  r"返院(?:复查|拆线|换药)|院外(?:继续|康复|用药)|不适.{0,8}(?:就诊|就医)")
_HISTORY = re.compile(r"既往|上次|上回|此前出院|入院前|出院后.{0,25}(?:再次入院|再次住院|复发入院)")
_NEGATED_ADVICE_CLAUSE = re.compile(
    r"(?:暂不|不予|无需|不需要|不必|取消|未安排|不安排|暂缓|放弃|拒绝|暂无|目前无|无明确)"
    r"[^，,。；;\n]{0,10}(?:出院后|离院后|院外|门诊|返院|定期)?"
    r"(?:复诊|复查|随访|随诊|拆线|换药|康复|治疗|安排|医嘱|指导)"
    r"|(?:出院医嘱|出院指导|出院后[^，,。；;\n]{0,8}|离院后[^，,。；;\n]{0,8}|复诊|复查|随访|随诊|返院(?:复查|拆线|换药))"
    r"[^，,。；;\n]{0,6}(?:暂不安排|取消|暂缓|无需|不需要|未安排|不予|不必|放弃|拒绝|暂无|无明确)"
)
_ADMISSION_EFFECTIVE_FIELDS: tuple[tuple[str, str], ...] = (
    ("主诉", "chief_complaint"),
    ("现病史", "history_of_present_illness"),
    ("既往史", "past_history"),
    ("过敏史", "allergy_history"),
    ("查体", "checkup"),
    ("专科检查", "specialist_examination"),
    ("辅助检查", "assist_exam"),
)
_REPORT_EFFECTIVE_FIELDS: dict[str, tuple[str, ...]] = {
    "labtest_item_report": ("item_name", "result", "unit", "abnormal_indicator"),
    "exam_item_report": (
        "exam_name", "exam_item_name", "item_name", "exam_result",
        "exam_impression", "exam_conclusion", "exam_findings",
        "findings", "impression", "conclusion", "diagnosis",
        "description", "summary_text", "record_content",
    ),
    "exam_master": (
        "exam_name", "exam_item_name", "item_name", "exam_result",
        "exam_impression", "exam_conclusion", "exam_findings",
        "findings", "impression", "conclusion", "diagnosis",
        "description", "summary_text", "record_content",
    ),
    "pathology_exam_report": (
        "specimen_name", "eye_findings", "microscope_findings", "diagnosis", "record_content",
    ),
}
_PROGRESS = {"senior_course_record", "daily_course_record", "postsurg_firstcourse_record", "summary_record"}
STATE = re.compile(r"查体|症状|一般情况|平稳|好转|缓解|无不适|未愈|带管|自动出院|自行出院|体温|血压|病情")
ACTION = re.compile(r"给予|予以|治疗|调整|术后|施行|予|行.+术|好转|恶化|缓解|转归|病情|改善|复查|提示|确诊")
DISPOSITION = re.compile(r"出院(?!医嘱|后|指导|宣教|记录|诊断|前)|离院(?!后)|请示上级")
LIMITS = {"entry": 3, "course": 10, "condition": 2, "advice": 4,
          "admission_dx": 3, "discharge_dx": 1}


def is_affirmative_advice_quote(quote: str) -> bool:
    """判断句中是否包含明确的肯定型本次院外医嘱安排，排除既往史与否定/取消/暂缓表述。"""
    text = str(quote or "").strip()
    if not text or not PLAN.search(text) or _HISTORY.search(text):
        return False
    clauses = [c.strip() for c in re.split(r"[，,；;。！？\n]+", text) if c.strip()]
    plan_clauses = [c for c in clauses if PLAN.search(c)]
    if not plan_clauses:
        return not _NEGATED_ADVICE_CLAUSE.search(text)
    return any(not _HISTORY.search(c) and not _NEGATED_ADVICE_CLAUSE.search(c) for c in plan_clauses)


def extract_effective_document_text(doc) -> str:
    """提取模型起草与版本指纹共同消费的单份有效文书正文（含结构化入院/报告字段）。"""
    kind = str(doc.get("document_type") or "")
    raw = doc.get("raw") if isinstance(doc.get("raw"), dict) else {}
    content = str(doc.get("content") or "").strip()

    if kind == "admission_record":
        parts = [
            f"{label}：{str(raw.get(col)).strip()}"
            for label, col in _ADMISSION_EFFECTIVE_FIELDS
            if str(raw.get(col) or "").strip()
        ]
        if parts and (
            str(raw.get("history_of_present_illness") or "").strip()
            or str(raw.get("chief_complaint") or "").strip()
        ):
            return "。".join(parts)
        return content

    if kind in _REPORT_EFFECTIVE_FIELDS:
        pieces = list(dict.fromkeys(
            str(raw.get(col)).strip()
            for col in _REPORT_EFFECTIVE_FIELDS[kind]
            if str(raw.get(col) or "").strip()
        ))
        return " ".join(pieces) if pieces else content

    return content


def effective_documents_fingerprint(dated_docs) -> list[dict]:
    """为所有实际进入起草、自检与核对的有效在窗非目标文书生成稳定指纹列表。"""
    rows = []
    for clock, when, doc in dated_docs:
        raw = doc.get("raw") if isinstance(doc.get("raw"), dict) else {}
        rows.append({
            "document_type": str(doc.get("document_type") or ""),
            "document_id": str(doc.get("document_id") or ""),
            "title": str(doc.get("title") or ""),
            "time": str(when),
            "clock": clock.isoformat(),
            "content": str(doc.get("content") or ""),
            "effective_text": extract_effective_document_text(doc),
            "submit_datetime": str(raw.get("submit_datetime") or ""),
            "last_modified_datetime": str(raw.get("last_modified_datetime") or ""),
            "projection_incomplete": bool(raw.get("projection_incomplete")),
        })
    rows.sort(key=lambda item: (item["clock"], item["document_type"], item["document_id"], item["title"]))
    return rows


def normalize_offset(value):
    # PostgreSQL 文本时区可简写为 +08，Python 3.10 的 fromisoformat 要求补齐分钟。
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d(?:\.\d+)?)?[+-]\d\d", value.strip()):
        return value.strip() + ":00"
    return value


def stamp(value):
    try:
        return hospital_business_time(normalize_offset(value))
    except (ValueError, TypeError, OverflowError):
        return None


def instant(value: date, *, end=False) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, time.max if end else time.min)


def eligible(material: Material):
    docs = []
    for raw in material.documents:
        if not valid(raw):
            continue
        aliases = " ".join(str(raw.get(k) or "") for k in (
            "doc_type", "type", "document_type", "__document_type", "source_table",
            "document_title", "title", "doc_name", "label", "source_document_type",
        ))
        if re.search(r"death_record|death_discussion|死亡记录|死亡病例讨论", aliases, re.I):
            raise HTTPException(409, "存在死亡记录或死亡讨论，请使用死亡记录模板")
        if re.search(r"daily_admission_record|入出院记录", aliases, re.I):
            raise HTTPException(409, "请使用 24 小时内入出院记录模板")
        if TARGET.search(aliases) or raw.get("group_key") == "terminal":
            continue
        kind = raw.get("doc_type") or raw.get("document_type") or raw.get("type") or raw.get("source_table")
        if kind in COURSES | REPORTS | ADMISSION | EVENTS.keys():
            docs.append({**raw, "document_type": kind})
    result = []
    for doc in _normalize_documents(docs):
        if doc["document_type"] in _PROGRESS:
            doc["content"] = _DOCUMENT_TASK.sub("", doc["content"])
        if not TARGET.search(doc["content"]):
            result.append(doc)
    return result


def collect_dated_documents(material, admitted, discharged):
    """按住院时间窗筛选并排序本次有效取材文书，排除目标出院记录与时间不明/超时文书。"""
    from ..clinical_demo_ward.clock import effective_hospital_now_naive

    now = effective_hospital_now_naive()
    cutoff = instant(discharged, end=True) if discharged else now
    missing_time = False
    late_advice = False
    dated = []
    for doc in eligible(material):
        raw, kind = doc["raw"], doc["document_type"]
        when = stamp(raw.get("record_time") or raw.get("report_time") or raw.get("document_time")
                     or raw.get("event_time") or raw.get("sort_time") or raw.get("display_time"))
        # 正式手术记录若携带精确非零点 surgery_begin_time 且落在住院时间窗内，优先以实际手术发生时间为准。
        if kind == "surgery_record":
            surg_begin = stamp(raw.get("surgery_begin_time") or raw.get("surgery_begin_datetime"))
            if (
                isinstance(surg_begin, datetime)
                and (surg_begin.hour, surg_begin.minute, surg_begin.second) != (0, 0, 0)
                and (not admitted or surg_begin.date() >= instant(admitted).date())
                and surg_begin <= cutoff
            ):
                when = surg_begin
        time_source = raw.get("record_time_source")
        # 常规病程仍严禁使用 source_submit_time；转入/转出文书在源表普遍缺业务时间时，仅允许落在住院区间内的 submit_datetime。
        if when is None or time_source == "fallback_display_time" or (
            time_source == "source_submit_time" and kind not in _TRANSFER_DOCS
        ):
            missing_time = True
            continue
        clock = instant(when)
        if clock > cutoff or (admitted and clock.date() < instant(admitted).date()):
            if (discharged and clock > cutoff and clock.date() == cutoff.date()
                    and kind in COURSES and PLAN.search(doc["content"])):
                late_advice = True
            continue
        dated.append((clock, when, doc))
    # 若同一份手术记录存在多版本行（document_id 同前缀且术式相同，其中一行无手术经过），保留实质版本避免重复计次。
    substantive_surgeries: set[tuple[str, str]] = set()
    for _, _, doc in dated:
        if doc["document_type"] != "surgery_record":
            continue
        raw = doc.get("raw") or {}
        proc = str(raw.get("surgery_process") or raw.get("record_content") or "").strip()
        base_id = str(doc.get("document_id") or "").split("||", 1)[0]
        sname = str(raw.get("surgery_name") or "").strip()
        if base_id and sname and len(proc) >= 20:
            substantive_surgeries.add((base_id, sname))
    if substantive_surgeries:
        dated = [
            item for item in dated
            if not (
                item[2]["document_type"] == "surgery_record"
                and (
                    str(item[2].get("document_id") or "").split("||", 1)[0],
                    str((item[2].get("raw") or {}).get("surgery_name") or "").strip(),
                ) in substantive_surgeries
                and len(str((item[2].get("raw") or {}).get("surgery_process") or (item[2].get("raw") or {}).get("record_content") or "").strip()) < 20
            )
        ]
    # 若同日已存在正式 surgery_record，避免 mr_surgery 与正式手术记录重复。
    formal_surgery_days = {
        clock.date() for clock, _, doc in dated if doc["document_type"] == "surgery_record"
    }
    if formal_surgery_days:
        dated = [
            item for item in dated
            if not (item[2]["document_type"] == "mr_surgery" and item[0].date() in formal_surgery_days)
        ]
    dated.sort(key=lambda item: item[0])
    return dated, cutoff, missing_time, late_advice


def collect(material, admitted, discharged, warnings, review):
    dated, cutoff, missing_time, late_advice = collect_dated_documents(material, admitted, discharged)
    if late_advice:
        warnings.append("出院当日截止时点后另有病程含随访线索，未自动纳入，请核对时间及最终医嘱")
    if isinstance(review, dict):
        review["dated_docs"] = dated
    facts, seen, admission_texts = [], set(), []
    incomplete = False
    progress_ids = [doc["document_id"] for _, _, doc in dated if doc["document_type"] in _PROGRESS
                    and not doc["raw"].get("projection_incomplete")]
    last_two = set(progress_ids[-2:])
    for clock, when, doc in dated:
        raw, kind = doc["raw"], doc["document_type"]
        recent = clock >= cutoff - timedelta(hours=48)
        advice_window = clock >= cutoff - timedelta(hours=72)
        if discharged and not advice_window and doc["document_id"] in last_two and PLAN.search(doc["content"]):
            warnings.append("末两份病程含超过 72 小时的随访线索，请核对安排是否仍有效")
        if kind in ADMISSION and doc["document_id"] and not raw.get("projection_incomplete"):
            review["documents"].add((kind, str(doc["document_id"])))
        if (kind in _PROGRESS
                and (cutoff.date() - clock.date()).days <= 1):
            versions = [stamp(raw.get(k)) for k in ("submit_datetime", "last_modified_datetime")]
            timing = ("late" if any(t and instant(t) > cutoff for t in versions)
                      else "unknown" if not all(versions) else "within")
            for sentence in re.split(r"(?<=[。！？])|[\r\n]+", doc["content"]):
                sentence = sentence.strip()
                if (not DISPOSITION.search(sentence) or TARGET.search(sentence)
                        or PLACEHOLDER.search(sentence) or raw.get("projection_incomplete")):
                    continue
                review["opinions"].append(dict(
                    document_id=doc["document_id"], document_type=kind, title=doc["title"],
                    time=str(when), quote=sentence, timing=timing, event="",
                ))
        incomplete |= bool(raw.get("projection_incomplete"))
        if kind in COURSES and re.search(r"宣告(?:临床)?死亡|抢救无效.{0,12}死亡|患者已死亡", doc["content"]):
            raise HTTPException(409, "病程存在死亡提示，请先核实是否应使用死亡记录模板")
        if kind in ADMISSION:
            admission_texts.append(doc["content"])
        event = EVENTS.get(kind, "")
        # 非有创支持类首页操作（如无创呼吸机通气）进入病历材料供诊疗经过交代，但不强行归为必录“手术”事件。
        if kind == "mr_surgery" and not _INVASIVE_MR_SURGERY.search(doc["content"]):
            event = ""
        found_event = False
        fallback_event_quote = ""
        event_primary_re = EVENT_PATTERNS.get(event) if event else None
        for part in re.split(r"(?<=[。！？])|[\r\n]+", doc["content"]):
            quote = part.strip()
            if not (4 <= len(quote) <= 260) or PLACEHOLDER.search(quote) or TARGET.search(quote):
                continue
            if re.search(r"姓名|签名|身份证|病案号|住院号|电话|住址|记录时间|签字|医师：|^【[^】]+】$", quote):
                continue
            if re.fullmatch(r"(?:【.*】|.*记录|.*[:：])", quote) or quote in {"术前诊断", "术后诊断", "病理诊断"}:
                continue
            section = ""
            if event:
                if found_event:
                    continue
                if event_primary_re and event_primary_re.search(quote):
                    section, found_event = "course", True
                else:
                    if not fallback_event_quote and re.search(
                        r"手术|术式|术中|抢救|输血|红细胞|血浆|转入|转出|转科|危急|病理|诊断|所见|结果",
                        quote,
                    ):
                        fallback_event_quote = quote
                    continue
            elif kind in ADMISSION and re.search(r"入院诊断|初步诊断|初步印象|^(?:第一诊断|其他诊断)[:：]", quote):
                section = "admission_dx"
            elif kind in ADMISSION and re.search(r"主诉|入院|现病史|查体|阳性|辅助检查|因.{1,50}天", quote):
                section = "entry"
            elif kind in COURSES:
                if recent and re.search(r"出院诊断|修正诊断|补充诊断|目前诊断", quote):
                    section = "discharge_dx"
                elif advice_window and is_affirmative_advice_quote(quote):
                    section = "advice"
                elif recent and STATE.search(quote):
                    section = "condition"
                elif ACTION.search(quote) and not PLAN.search(quote):
                    section = "course"
            elif kind in REPORTS and re.search(r"结论|提示|异常|危急|[↑↓]", quote):
                section = "course"
            if not section:
                continue
            key = (section, quote, str(when) if event else "")
            if key in seen:
                continue
            seen.add(key)
            facts.append(dict(section=section, quote=quote, time=str(when), event=event,
                              title=doc["title"], document_id=doc["document_id"],
                              document_type=kind))
        if event and not found_event and fallback_event_quote:
            # 严禁向 quote 拼接系统标签（如“转出记录：”），保留真实原文片段供时间线诚实核对与前端回查。
            key = ("course", fallback_event_quote, str(when))
            if key not in seen:
                seen.add(key)
                facts.append(dict(section="course", quote=fallback_event_quote, time=str(when), event=event,
                                  title=doc["title"], document_id=doc["document_id"],
                                  document_type=kind))
                found_event = True
        if event and not found_event:
            warnings.append(f"{when} 有{event}文书，未提取到明确短句，请核对原文")
    facts.sort(key=lambda fact: fact["time"])
    if missing_time:
        warnings.append("已排除时间不明的文书，请核对是否缺少重要事件")
    if incomplete:
        warnings.append("部分文书显示不完整，请对照原始病历")
    return facts, admission_texts


def choose(facts, selection=None):
    """整句选取。长病程按时间均匀取样，专项事件不能被模型或预算删掉。"""
    result = {}
    for section, limit in LIMITS.items():
        candidates = [i for i, f in enumerate(facts) if f["section"] == section and not f["event"]]
        selected = [i for i in candidates if selection is not None and i in selection]
        if not selected:
            if section == "course" and len(candidates) > limit:
                selected = [candidates[round(i * (len(candidates) - 1) / (limit - 1))] for i in range(limit)]
            elif section in {"condition", "advice", "discharge_dx"}:
                selected = candidates[-limit:]
            else:
                selected = candidates[:limit]
        result[section] = [f for i, f in enumerate(facts)
                           if f["section"] == section and (f["event"] or i in selected)]
    return result
