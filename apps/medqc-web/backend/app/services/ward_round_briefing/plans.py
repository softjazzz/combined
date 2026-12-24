"""结构化计划抽取、语义去重与后续证据关联（统一产出 Fact，区分 definite/conditional/uncertain）。"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, datetime, timedelta

from .bedside import split_clinical_sections
from .model import (
    Fact,
    PlanModality,
    SourceRef,
    make_stable_id,
    stamp,
    validate_source_times,
)
from .sources import COURSES, ORDERS, REPORTS, Event, Row, first, parse_time, visible_order_status

_PLAN = re.compile(
    r"复查|复测|复评|观察|随访|监测|完善|待.{1,16}回报|申请.{1,12}会诊|追踪|评估|拟行|拟于|"
    r"建议(?:行|完善|复查|留置)|继续(?:予以|口服|使用|留置)"
)
_NEGATIVE = re.compile(
    r"无需|不必|暂不|不建议|取消|未行|已完成|已复查|已完善|我科愿随访|"
    r"复查[^，,。；]{0,24}(?:见|示|结果|回报|回示|较前|正常|仍[偏高低])"
)
_SPLIT = re.compile(r"[。；;\n]|[，,](?=(?:建议|拟行|继续|动态|定期|密切|注意|明日|择期|监测))")
_GENERIC = re.compile(
    r"(?:注意|继续|定期|动态|密切|及时|加强|嘱)*(?:复查|随访|复评|观察|监测|评估|"
    r"(?:观察|监测)(?:患者|病人)?病情(?:变化)?(?:[，,](?:及时处理|遵嘱执行|余治疗同前))?)"
)

_CONDITIONAL_RE = re.compile(r"(必要时|如出现[^，,。；]{0,12}|若有[^，,。；]{0,12}|若[^，,。；]{0,12}|如有[^，,。；]{0,12}|视情况|酌情|待[^，,。；]{1,12}后|根据[^，,。；]{1,12}结果)")
_UNCERTAIN_RE = re.compile(r"待定|可考虑|考虑行?|可能|是否|拟可|或行")
_DEFINITE_CUE_RE = re.compile(
    r"明日|明晨|明晚|明天|今日|今晨|今晚|今夜|当日|今天|次日|后日|后天|择期|拟于|拟行|计划|已约|预约|"
    r"申请.{1,12}会诊|建议(?:行|完善|复查|留置)|继续(?:予以|口服|使用|留置)|复查|复测|完善|嘱|需|动态|定期|密切"
)

_ACTION_RE = re.compile(r"(复查|复测|复评|完善|会诊|评估|观察|监测|随访|留置|拟行|继续|追踪)")
_SITE_RE = re.compile(r"(双下肢|左下肢|右下肢|下肢|右上肢|左上肢|上肢|胸部|头颅|颅脑|腹部|腰椎|胸椎|颈椎|肺部?|肝脏?|肾脏?|膝关节|髋关节|踝关节|切口|创面)")
_TOPICS = re.compile(
    r"血常规|血气(?:分析)?|肝功(?:能)?|肾功(?:能)?|电解质|血糖|血压|体温|血氧|尿量|出入量|"
    r"血钾|血钠|肌酐|血红蛋白|白蛋白|感染指标|炎症指标|凝血功能|动态心电图|心脏彩超|心电图|胃镜|肠镜|胃管|鼻饲|导尿管|"
    r"[\u4e00-\u9fa5]{1,4}科会诊|胸部CT|头颅CT|腹部CT|胸片|腹部彩超|下肢静脉彩超|无创(?:辅助)?通气|脱机"
)
_COMPOUND_ITEM_SEP_RE = re.compile(r"[、和及与]")
_PROGRESS = re.compile(r"已行|已查|回报|回示|提示|结果|已完成|已予|示[:：]|会诊意见|测得|复查[^，,。；]{1,16}见")
_TIME_OF_DAY_PATTERNS = (
    ("am", re.compile(r"今晨|明晨|晨起|早晨|上午|早间")),
    ("pm", re.compile(r"中午|下午|午后")),
    ("night", re.compile(r"今晚|今夜|明晚|夜间|睡前|晚上")),
)
_MONTH_DAY_RE = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])月(0?[1-9]|[12]\d|3[01])[日号]")


def _normalize(text: str) -> str:
    return re.sub(r"[\s*（）()\-—]", "", text).upper()


def _parse_plan_semantics(
    sentence: str,
    origin_date: date,
) -> tuple[str, str, str, PlanModality, str, date | None, str]:
    """解析动作、对象、部位、确定性模态、条件文本、目标日历日与时段。"""
    action_m = _ACTION_RE.search(sentence)
    action = action_m.group(1) if action_m else ""
    if action in ("复测", "复评"):
        action = "复查"
    target_m = _TOPICS.search(sentence)
    target = target_m.group(0) if target_m else ""
    if target == "血气分析":
        target = "血气"
    elif target == "肝功能":
        target = "肝功"
    elif target == "肾功能":
        target = "肾功"
    site_m = _SITE_RE.search(sentence)
    site = site_m.group(1) if site_m else ""

    cond_m = _CONDITIONAL_RE.search(sentence)
    if cond_m:
        modality: PlanModality = "conditional"
        condition = cond_m.group(1)
    elif _UNCERTAIN_RE.search(sentence):
        modality = "uncertain"
        condition = ""
    elif _DEFINITE_CUE_RE.search(sentence) and target:
        modality = "definite"
        condition = ""
    else:
        # 未识别到明确条件或明确确定安排时归 uncertain，不自动升级为确定待办。
        modality = "uncertain"
        condition = ""

    time_of_day = next((code for code, pat in _TIME_OF_DAY_PATTERNS if pat.search(sentence)), "")

    target_date: date | None = None
    if re.search(r"今日|今晨|今晚|今夜|当日|今天", sentence):
        target_date = origin_date
    elif re.search(r"明日|明晨|明晚|次日|明天", sentence):
        target_date = origin_date + timedelta(days=1)
    elif re.search(r"后日|后天", sentence):
        target_date = origin_date + timedelta(days=2)
    elif md := _MONTH_DAY_RE.search(sentence):
        month, day = int(md.group(1)), int(md.group(2))
        year = origin_date.year
        if month < origin_date.month and origin_date.month == 12 and month == 1:
            year += 1
        try:
            target_date = date(year, month, day)
        except ValueError:
            target_date = None

    return action, target, site, modality, condition, target_date, time_of_day


def plan_merge_key(sentence: str, origin_date: date | None = None) -> tuple:
    """严格计划合并键：保留动作、对象、部位、目标日、时段与条件；时间不明或对象不明不跨日误并。"""
    base_date = origin_date or date(2000, 1, 1)
    action, target, site, modality, condition, target_date, time_of_day = _parse_plan_semantics(sentence, base_date)
    if target and target_date is not None:
        return ("dated", action, target, site, target_date.isoformat(), time_of_day, modality, condition)
    # 缺少明确对象或目标日期不明：绑定 origin_date 与规范原文，禁止跨日误并。
    return (
        "undated",
        base_date.isoformat(),
        action,
        target,
        site,
        time_of_day,
        modality,
        condition,
        _normalize(sentence),
    )


def _source_key(item: SourceRef) -> tuple[str, str, str, str]:
    return (item.table, item.document_id, stamp(item.event_time), item.role)


def _topic_set(text: str) -> set[str]:
    return {_normalize(m.group(0)) for m in _TOPICS.finditer(text or "") if len(_normalize(m.group(0))) >= 2}


def _match_level(sentence: str, name: str) -> str:
    """返回计划句与项目名的匹配级别：'exact'（名称精确命中）、'candidate'（同主题候选）或 ''（不匹配）。

    原则：
    - 若计划与医嘱/报告各自匹配到互不交叠的明确临床主题（如“心电图”与“24小时动态心电图”），
      严禁因字符串子串包含而归为同一项目；
    - 仅当名称完整出现在计划中时记为 exact；若名称带额外修饰词而仅共享同一明确主题（如“完善动态心电图”
      与“24小时动态心电图”），只作为 candidate 候选提示，绝不宣称同名医嘱。
    """
    label = _normalize(name)
    if len(label) < 2 or label in {"检查", "检验", "会诊", "治疗", "护理", "监测", "评估", "备注"}:
        return ""
    text = _normalize(sentence)
    sent_topics = _topic_set(sentence)
    name_topics = _topic_set(name)
    if sent_topics and name_topics and not (sent_topics & name_topics):
        return ""
    if label in text or (label.endswith("测定") and len(label) >= 4 and label[:-2] in text):
        return "exact"
    shared = sent_topics & name_topics
    if any(len(topic) >= 3 for topic in shared):
        return "candidate"
    return ""


def _mentions(sentence: str, name: str) -> bool:
    return _match_level(sentence, name) == "exact"


def _lab_receipt(
    sentence: str,
    origin: Event,
    events: list[Event],
    masters: dict[str, Row],
    end: datetime,
    *,
    replay: bool,
) -> tuple[str, list[SourceRef]] | None:
    """先按申请号串联检验申请和报告。计划原句只作相关性提示，不据此确认执行。"""
    requests = []
    for key, master in masters.items():
        subject = first(master, "labtest_subject")
        req_time = parse_time(master.get("request_datetime"))
        if _mentions(sentence, subject) and req_time and req_time > origin.time:
            if (req_time < end) if replay else (req_time <= end):
                requests.append((key, master, req_time))
    if not requests:
        return None
    if len(requests) != 1:
        return f"同名检验申请 {len(requests)} 条，关联待核实", []
    key, master, req_time = requests[0]
    order_id = first(master, "order_id")
    orders = [
        e
        for e in events
        if e.table == "inpat_nondrug_order" and order_id and e.doc_id == order_id and e.time > origin.time
    ]
    reports = [
        e
        for e in events
        if e.table == "labtest_item_report" and first(e.row, "test_id") == key and e.time >= req_time
    ]
    links = [e.source_ref("followup") for e in orders[:1] + reports[-1:]]
    master_visible = parse_time(master.get("update_time")) or req_time
    if (master_visible < end) if replay else (master_visible <= end):
        links.append(
            SourceRef(
                table="labtest_master",
                document_id="",
                title="检验申请",
                event_time=req_time,
                visible_time=master_visible,
                role="followup",
            )
        )
    if reports:
        return "同名申请已有报告，评估情况待核实", links
    return "已见同名申请，暂未匹配到报告", links


def _event_match_level(sentence: str, event: Event) -> str:
    best = ""
    for field in (
        "order_name",
        "order_item_name",
        "exam_item_name",
        "exam_name",
        "item_name",
        "generic_name",
        "brand_name",
        "drug_name",
    ):
        name = first(event.row, field)
        if not name:
            continue
        if event.table == "inpat_drug_order":
            name = re.sub(r"^(?:[（(][^()（）]{1,10}[)）])+", "", name)
            name = re.split(r"[（(]", name)[0]
        level = _match_level(sentence, name)
        if level == "exact":
            return "exact"
        if level == "candidate":
            best = "candidate"
    return best


def _matches_event(sentence: str, event: Event) -> bool:
    return bool(_event_match_level(sentence, event))


_DELAYED_PLAN_RE = re.compile(r"血培养|痰培养|尿培养|分泌物培养|细菌培养|真菌培养|微生物培养|培养|药敏|病理|病检")
_CULTURE_ITEM_RE = re.compile(r"培养|药敏|细菌|真菌|微生物|病原")
_DELAYED_PLAN_LOOKBACK = timedelta(hours=24)


def _matches_delayed_report(sentence: str, event: Event, masters: dict[str, Row]) -> bool:
    """匹配计划中等待的培养/病理报告，支持血培养↔(外周血 + 细菌培养及鉴定)跨字段识别。"""
    if event.table == "pathology_exam_report":
        return bool(re.search(r"病理|病检|活检", sentence))
    if event.table != "labtest_item_report":
        return False
    value = first(event.row, "result")
    if not value:
        return False
    item = first(event.row, "item_name", "item_abbreviation", "item_code")
    master = masters.get(first(event.row, "test_id"), {})
    subject = first(master, "labtest_subject")
    specimen = first(event.row, "specimen") or first(master, "specimen")
    if not (_CULTURE_ITEM_RE.search(item) or _CULTURE_ITEM_RE.search(subject)):
        return False
    if "血培养" in sentence:
        return "血" in specimen or "血" in item
    if "尿培养" in sentence:
        return "尿" in specimen or "尿" in item
    if "痰培养" in sentence:
        return "痰" in specimen or "痰" in item
    return "培养" in sentence or "药敏" in sentence


def _follow_up(
    sentence: str,
    later: list[Event],
    end: datetime,
    *,
    replay: bool = False,
    recent_reports: list[Event] | None = None,
    masters: dict[str, Row] | None = None,
) -> tuple[str, list[SourceRef]]:
    exact_matches = []
    candidate_matches = []
    for e in later:
        if e.table not in (*ORDERS, *REPORTS):
            continue
        level = _event_match_level(sentence, e)
        if level == "exact":
            exact_matches.append(e)
        elif level == "candidate":
            candidate_matches.append(e)
    matches = exact_matches
    if not matches and not candidate_matches and masters is not None and _DELAYED_PLAN_RE.search(sentence):
        # 优先匹配查房后的延迟培养/病理报告，其次回溯查房前 24h 内刚回报的同类报告。
        later_delayed = [e for e in later if e.table in REPORTS and _matches_delayed_report(sentence, e, masters)]
        if later_delayed:
            if len(later_delayed) > 1:
                return f"已见相关培养/病理报告 {len(later_delayed)} 条，评估情况待核实", [e.source_ref("followup") for e in later_delayed[-3:]]
            return "已见相关培养/病理报告，评估情况待核实", [later_delayed[0].source_ref("followup")]
        if recent_reports:
            pre_delayed = [e for e in recent_reports if e.table in REPORTS and _matches_delayed_report(sentence, e, masters)]
            if pre_delayed:
                if len(pre_delayed) > 1:
                    return f"查房前24小时内已有相关培养/病理报告 {len(pre_delayed)} 条，请核对结果", [e.source_ref("followup") for e in pre_delayed[-3:]]
                return "查房前24小时内已有相关培养/病理报告，请核对结果", [pre_delayed[0].source_ref("followup")]
    if len(matches) > 1:
        return f"同名记录 {len(matches)} 条，关联待核实", [e.source_ref("followup") for e in matches[-3:]]
    if matches:
        match = matches[0]
        if match.table in REPORTS:
            return "已见同名报告，关联待核实", [match.source_ref("followup")]
        status = visible_order_status(match.row, end, replay=replay)
        canceled = parse_time(match.row.get("canceled_datetime"))
        carried = parse_time(match.row.get("carried_datetime"))
        if canceled and match.time <= canceled < end:
            return "同名医嘱有取消记录，需核实后续安排", [match.source_ref("followup")]
        if carried and match.time <= carried < end:
            return "同名医嘱有执行时间，关联及效果待核实", [match.source_ref("followup")]
        suffix = f"（{status}）" if status else ""
        return f"已见同名医嘱{suffix}，执行待核实", [match.source_ref("followup")]
    if candidate_matches:
        if len(candidate_matches) > 1:
            return (
                f"已见相关候选记录 {len(candidate_matches)} 条，非严格同名，请核实是否对应",
                [e.source_ref("followup") for e in candidate_matches[-3:]],
            )
        cand = candidate_matches[0]
        if cand.table in REPORTS:
            return "已见相关候选报告，非严格同名，请核实是否对应", [cand.source_ref("followup")]
        status = visible_order_status(cand.row, end, replay=replay)
        suffix = f"（{status}）" if status else ""
        return f"已见相关候选医嘱{suffix}，非严格同名，请核实是否对应", [cand.source_ref("followup")]
    topics = set(_TOPICS.findall(sentence))
    if topics:
        for e in reversed(later):
            if e.table not in (*COURSES, "consultation_record", "nursing_record"):
                continue
            for phrase in re.split(r"[。；;\n]", e.body):
                if not topics.intersection(_TOPICS.findall(phrase)):
                    continue
                if _PROGRESS.search(phrase):
                    return "后续记录提及同一事项，进展待核实", [e.source_ref("followup")]
                if e.table == "consultation_record" and "建议" in phrase:
                    return "后续会诊对同一事项有建议，关联待核实", [e.source_ref("followup")]
    if re.search("观察|监测|随访", sentence):
        return "持续观察或随访，需核实进展", []
    return "暂未匹配到后续记录", []


def _split_compound_topic_sentence(sentence: str) -> list[str]:
    """当单句计划并列多个独立检查/检验项目（如“完善动态心电图和心脏彩超”）时，按项目拆分独立跟踪。"""
    matches = list(_TOPICS.finditer(sentence))
    unique_topics = list(dict.fromkeys(m.group(0) for m in matches))
    if len(unique_topics) < 2 or len(unique_topics) > 4:
        return [sentence]
    first_m, last_m = matches[0], matches[-1]
    prefix = sentence[: first_m.start()].strip()
    suffix = sentence[last_m.end() :].strip()
    if not _PLAN.search(prefix) and not _PLAN.search(suffix):
        return [sentence]
    # 仅当相邻主题之间仅为简单并列连词/顿号时拆分，不破坏条件句或复杂从句语义。
    for prev_m, next_m in zip(matches, matches[1:]):
        gap = sentence[prev_m.end() : next_m.start()].strip()
        if not gap or not _COMPOUND_ITEM_SEP_RE.fullmatch(gap):
            return [sentence]
    return [f"{prefix}{topic}{suffix}".strip() for topic in unique_topics]


def plans(
    events: list[Event],
    last_round: Event | None,
    end: datetime,
    masters: dict[str, Row],
    *,
    replay: bool = False,
) -> list[Fact]:
    origins = [
        e
        for e in events
        if e is last_round
        or (e.table in ("consultation_record", "transfer_in_record") and e.time >= end - timedelta(hours=72))
    ]
    result: list[Fact] = []
    by_key: dict[tuple, int] = {}

    for origin in reversed(origins):
        later = [e for e in events if origin.time < e.time < end]
        recent_reports = [
            e
            for e in events
            if e.table in REPORTS and origin.time - _DELAYED_PLAN_LOOKBACK <= e.time <= origin.time
        ]
        sections = split_clinical_sections(origin.body)
        if origin.table == "transfer_in_record":
            body_chunks = sections["plan"] or sections["current"]
        elif sections["plan"] or sections["history"]:
            body_chunks = [*sections["plan"], *sections["current"]]
        else:
            body_chunks = [origin.body]

        for chunk in body_chunks:
            for raw_sentence in _SPLIT.split(chunk):
                raw_sentence = raw_sentence.strip()
                if len(raw_sentence) > 160 and (verb := _PLAN.search(raw_sentence)):
                    cut = max(raw_sentence.rfind(sep, 0, verb.start()) for sep in "，,。；")
                    raw_sentence = raw_sentence[cut + 1 :].strip()
                if not _PLAN.search(raw_sentence) or _NEGATIVE.search(raw_sentence):
                    continue
                for sentence in _split_compound_topic_sentence(raw_sentence):
                    norm_key = _normalize(sentence)
                    if not _PLAN.search(sentence) or _NEGATIVE.search(sentence):
                        continue
                    if _GENERIC.fullmatch(norm_key):
                        continue

                    action, target, site, modality, condition, target_date, time_of_day = _parse_plan_semantics(
                        sentence, origin.time.date()
                    )
                    merge_key = plan_merge_key(sentence, origin.time.date())
                    state, evidence_refs = _lab_receipt(
                        sentence, origin, events, masters, end, replay=replay
                    ) or _follow_up(
                        sentence,
                        later,
                        end,
                        replay=replay,
                        recent_reports=recent_reports,
                        masters=masters,
                    )
                    if modality == "conditional" and state == "暂未匹配到后续记录":
                        state = "条件性安排，请按条件核实"
                    new_sources = [origin.source_ref("current"), *evidence_refs]
                    valid_sources = tuple(
                        s
                        for s in new_sources
                        if ((s.event_time < end and s.visible_time < end) if replay else (s.event_time <= end and s.visible_time <= end))
                    )
                    if not valid_sources:
                        continue

                    if merge_key in by_key:
                        idx = by_key[merge_key]
                        existing = result[idx]
                        known = {_source_key(s) for s in existing.sources}
                        merged_sources = list(existing.sources)
                        for src in valid_sources:
                            if _source_key(src) not in known:
                                merged_sources.append(src)
                                known.add(_source_key(src))
                        merged_state = (
                            state
                            if existing.plan_state == "暂未匹配到后续记录" and state != "暂未匹配到后续记录"
                            else existing.plan_state
                        )
                        result[idx] = replace(
                            existing,
                            sources=tuple(merged_sources),
                            plan_state=merged_state,
                        )
                        continue

                    entry = Fact(
                        fact_id=make_stable_id("plan", merge_key, sentence[:160], stamp(origin.time)),
                        kind="上次交代",
                        event_time=origin.time,
                        sources=valid_sources,
                        plan_action=action,
                        plan_target=target,
                        plan_site=site,
                        plan_modality=modality,
                        plan_condition=condition,
                        plan_date=target_date,
                        plan_time_of_day=time_of_day,
                        plan_state=state,
                        local_text=sentence[:160],
                    )
                    if validate_source_times(entry, end, replay=replay):
                        by_key[merge_key] = len(result)
                        result.append(entry)
    return result
