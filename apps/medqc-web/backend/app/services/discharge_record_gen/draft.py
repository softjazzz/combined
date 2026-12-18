"""标准模板装配与审核。自检只作用于本稿，不产生质控结果。"""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import hashlib
import json
import re

from fastapi import HTTPException

from ..discharge_time import select_discharge_time
from ..frontpage_qc_v2.values import DISCHARGE_CONDITION, LEAVING_WAY, normalize_code
from ..frontpage_qc_v2.loader import is_discharge_diagnosis_type
from .facts import (
    PLACEHOLDER, TARGET, choose, collect, effective_documents_fingerprint,
    instant, normalize_offset, stamp,
)
from .sources import Material, valid
from .timeline import build_document_index, compute_hospital_day, evaluate_advice_admission, evaluate_event_timeline
from .verification import admission_candidates, review_material, verify_prescriptions

TITLES = {
    "admission_dx": "入院诊断", "entry": "入院情况", "course": "诊疗经过",
    "discharge_dx": "出院诊断", "condition": "出院情况", "advice": "出院医嘱",
    "medication": "出院带药",
}
NOTICE = "AI 辅助生成，仅供参考，须经主管医师审核确认"
CANCER = re.compile(r"恶性肿瘤|癌|肉瘤|白血病|淋巴瘤|骨髓瘤|C\d{2}", re.I)


def clean(value):
    return str(value or "").strip()


def _dates(reg, page, anchor, warnings, blockers):
    begin = stamp(reg.get("admission_datetime") or page.get("admission_datetime") or anchor)
    stop = select_discharge_time(registration=normalize_offset(reg.get("discharge_datetime")),
                                 frontpage=normalize_offset(page.get("discharge_datetime")))
    end = None if stop.conflict else stop.value
    if not begin:
        blockers.append("入院时间缺失或无效")
    if stop.conflict:
        blockers.append("出院时间无效，请核实登记或首页")
    for key, label in (("admission_datetime", "入院"), ("discharge_datetime", "出院")):
        if reg.get(key) and page.get(key):
            a, b = stamp(reg[key]), stamp(page[key])
            if not a or not b or (a != b if type(a) is type(b) else instant(a).date() != instant(b).date()):
                blockers.append(f"登记与首页{label}时间冲突")
    if begin and end:
        if instant(end, end=True) < instant(begin):
            blockers.append("出院时间早于入院时间")
        elif instant(end, end=True) - instant(begin) < timedelta(days=1):
            raise HTTPException(409, "住院不足 24 小时，请核实并使用专用入出院记录模板")
        elif not all(isinstance(t, datetime) for t in (begin, end)):
            warnings.append("日期缺少时刻，请核实是否适用 24 小时内入出院模板")
    if not end and any(normalize_code(row.get("leaving_hospital_way"), LEAVING_WAY) or re.search(r"已出院|医嘱离院|转院|非医嘱离院", clean(row.get(k)))
                       for row in (reg, page) for k in ("patient_status", "discharge_status", "discharge_type", "leaving_hospital_way")):
        blockers.append("已有离院标记但缺少正式出院时间，请先核实")
    if not end:
        warnings.append("未取得正式出院时间，仅可作为拟出院草稿")
    return begin, end, stop.source


def _diagnoses(rows, discharge, warnings, blockers):
    candidates = [r for r in rows if (is_discharge_diagnosis_type(r.get("diagnosis_type"))
                  if discharge else ("入院" in clean(r.get("diagnosis_type"))
                                     or clean(r.get("diagnosis_type")) == "初步诊断"))]
    if not candidates:
        return "", ""
    table = "mr_diagnosis" if any(r.get("table") == "mr_diagnosis" for r in candidates) else "diagnosis"
    candidates = [r for r in candidates if r.get("table", "diagnosis") == table]

    def order(row):
        value = clean(row.get("diagnosis_no")).rsplit("||", 1)[-1]
        return int(value) if re.fullmatch(r"\d{1,6}", value) else 999999

    if not discharge and any("入院" in clean(r.get("diagnosis_type")) for r in candidates):
        candidates = [r for r in candidates if "入院" in clean(r.get("diagnosis_type"))]
    positions = [order(r) for r in candidates]
    if len(positions) > 1 and (999999 in positions or len(set(positions)) != len(positions)):
        warnings.append(("出院" if discharge else "入院") + "诊断序号不完整或重复，请核实顺序")

    def is_main(row):
        return "主要" in clean(row.get("diagnosis_type")) or clean(row.get("diagnosis_main")) in {"1", "是"}

    candidates.sort(key=lambda r: (order(r), not is_main(r), clean(r.get("diagnosis_id"))))
    if discharge and any(is_main(r) for r in candidates[1:]):
        blockers.append("主要诊断标记与出院诊断序号冲突，请先核实结构化诊断")
    names = [clean(r.get("diagnosis_name")) for r in candidates]
    if not all(names):
        blockers.append("结构化诊断名称不完整，请核实诊断表")
    return "\n".join(filter(None, names)), "首页诊断" if table == "mr_diagnosis" else "结构化诊断"


def _medications(rx, warnings, blockers):
    status = rx.get("availability_status")
    if status in ("empty", "material_missing", "not_retained", None):
        if status != "empty" or rx.get("is_truncated"):
            blockers.append("暂未取得完整处方来源，请重新取材后核对")
        return ""
    if status != "available" or rx.get("is_truncated"):
        blockers.append("出院处方读取不完整或有效性不明，请核实后重新生成")
        return ""
    lines = []
    for group in rx.get("prescriptions", []):
        if not group.get("items"):
            blockers.append("存在缺少明细的出院处方")
        for item in group.get("items", []):
            parts = [clean(item.get(k)) for k in ("drug_name", "single_dose_display", "route", "frequency")]
            if not all(parts) or not clean(item.get("single_dose")) or re.fullmatch(r"[\d.]+", parts[1]):
                blockers.append(f"第 {len(lines) + 1} 项带药缺药名、剂量单位、途径或频次，请核实处方")
            lines.append("，".join(parts))
    if not lines:
        blockers.append("出院处方无可用明细")
    return "\n".join(lines)


@dataclass
class Draft:
    meta: dict
    direct: dict
    facts: list
    originals: list
    d1_corpus: str = field(default="", repr=False)
    post_d1_docs: list = field(default_factory=list, repr=False)
    has_in_stay_pathology_dx: bool = field(default=True, repr=False)
    has_pathology_submission: bool = field(default=False, repr=False)
    dated_docs: list = field(default_factory=list, repr=False)
    cutoff_dt: datetime | None = field(default=None, repr=False)
    medication_risks: list[str] = field(default_factory=list, repr=False)

    def assemble_fields(self, *, narrative_overrides=None, selection=None, edits=None, advice_admission=None):
        """统一装配七栏正文与本地权威字段，确保模型草稿与本地摘录共享同一诊断/带药/锁定口径。"""
        rewritten = {id(self.facts[i]): text for i, text in (edits or {}).items()}
        selected = choose(self.facts, selection)
        fields = []
        local_sections = []
        for key, title in TITLES.items():
            if narrative_overrides is not None and key in narrative_overrides:
                text = narrative_overrides[key]
                if key == "advice":
                    evidence = (
                        list(advice_admission.get("candidates", []))
                        if advice_admission and advice_admission.get("admitted")
                        else []
                    )
                else:
                    evidence = selected.get(key, [])
                entry = dict(key=key, title=title, text=text, locked=False, source="", evidence=evidence)
                if text:
                    entry["ai_written"] = True
                fields.append(entry)
                continue

            value, source = self.direct.get(key, ("", ""))
            evidence = [] if value else selected.get(key, [])
            if evidence:
                value = "\n".join(
                    (f"{f['time'][:10]} " if key == "course" else "") + rewritten.get(id(f), f["quote"]) for f in evidence
                )
            if key == "discharge_dx" and self.meta["mode"] == "inpatient" and not source:
                # 病程修正诊断仅作依据，不能直接等同主管医师核定的出院诊断。
                value = ""
            if source:
                local_sections.append(title)
            entry = dict(key=key, title=title, text=value, locked=bool(source), source=source, evidence=evidence)
            if any(id(f) in rewritten for f in evidence):
                entry["ai_written"] = True
            fields.append(entry)
        return fields, local_sections

    def render(self, selection=None, edits=None):
        advice_admission = evaluate_advice_admission(self.facts)
        fields, _ = self.assemble_fields(selection=selection, edits=edits, advice_admission=advice_admission)
        initial = {field["key"]: field["text"] for field in fields}
        errors, event_timeline = self.check_with_timeline(initial)
        verification = {
            **self.meta["verification"],
            "advice_admission": advice_admission,
            "event_timeline": event_timeline,
        }
        reminders = [msg for msg in errors if msg not in self.meta["blockers"]]
        return {**self.meta, "verification": verification, "fields": fields, "reminders": reminders}

    def pending_fields(self, values):
        if (self.meta["mode"] == "inpatient" and not self.direct["discharge_dx"][1]
                and not values.get("discharge_dx", "").strip()):
            return ["discharge_dx"]
        return []

    def check_with_timeline(self, values):
        """单次计算专项事件时间线并执行全部规则自检，供起草、预检与审核复用。"""
        errors = list(self.meta["blockers"])
        event_timeline = evaluate_event_timeline(
            self.facts, self.meta.get("admission"), values.get("course", ""),
        )
        if set(values) != set(TITLES):
            return ["请核对全部标准栏目"], event_timeline
        pending = self.pending_fields(values)
        for key, title in TITLES.items():
            text = values[key]
            if key in pending and not text:
                continue
            if not text.strip() or PLACEHOLDER.search(text) or re.search(r"[\x00-\x08\x0b-\x1f]", text):
                errors.append(f"{title}缺失或含占位符")
            original, source = self.direct.get(key, ("", ""))
            if source and original != text:
                errors.append(f"{title}与{source}内容或顺序不符")
        meds = values["medication"].strip()
        if not self.direct["medication"][1] and meds != "无出院带药":
            for line in meds.splitlines():
                parts = re.split("[，,]", line)
                if len(parts) != 4 or not all(x.strip() for x in parts) or not re.search(r"\d\s*[^\d.\s]", parts[1]):
                    errors.append("每项带药请按“药名，剂量及单位，给药途径，频次”单独一行填写")
                    break
        if self.meta["oncology"] or CANCER.search(values["discharge_dx"]):
            advice = values["advice"]
            if not all(re.search(pattern, advice) for pattern in (
                r"治疗|诊疗|化疗|放疗|靶向|免疫|手术", r"随访|复诊|复查", r"[\d一二三四五六七八九十两半]+\s*(?:日|天|周|个?月|年)|\d{4}-\d{1,2}-\d{1,2}",
            )):
                errors.append("请核实肿瘤后续治疗安排、复诊时间及随访要求")
        for item in event_timeline:
            if item["status"] in {"missing", "conflict"}:
                errors.append(item["note"])
        errors.extend(_check_anemia_hb_consistency(values))
        errors.extend(_check_entry_future_leak(values.get("entry", ""), self.d1_corpus, self.post_d1_docs))
        errors.extend(_check_pathology_back_inference(values, self.has_in_stay_pathology_dx))
        errors.extend(
            _check_stale_invasive_device_in_condition(
                values.get("condition", ""), self.dated_docs, self.cutoff_dt
            )
        )
        errors.extend(self.medication_risks)
        for original in self.originals:
            compact = re.sub(r"\s", "", original)
            if len(compact) >= 80 and any(compact in re.sub(r"\s", "", values[k]) for k in ("entry", "course")):
                errors.append("请精简整段复制的入院记录或首次病程")
        return list(dict.fromkeys(errors)), event_timeline

    def check(self, values):
        errors, _ = self.check_with_timeline(values)
        return errors


_ANEMIA_BEFORE_HB = re.compile(
    r"(极重度|重度|中度|轻度)贫血[^，,。；;\n]{0,12}?(?:Hb|HGB|血红蛋白)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*(?:g/[lL])",
    re.I,
)
_HB_BEFORE_ANEMIA = re.compile(
    r"(?:Hb|HGB|血红蛋白)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*(?:g/[lL])[^，,。；;\n]{0,12}?(极重度|重度|中度|轻度)贫血",
    re.I,
)


def _expected_anemia_grade(hb: float) -> str | None:
    if hb < 30:
        return "极重度"
    if hb < 60:
        return "重度"
    if hb < 90:
        return "中度"
    if hb <= 120:
        return "轻度"
    return None


def _check_anemia_hb_consistency(values: dict[str, str]) -> list[str]:
    """核查正文中贫血严重程度分级与紧邻实测血红蛋白（Hb）数值是否明显矛盾。"""
    issues: list[str] = []
    for key in ("entry", "course", "condition"):
        text = str(values.get(key) or "")
        if not text or "贫血" not in text:
            continue
        pairs: list[tuple[str, str]] = [
            (m.group(1), m.group(2)) for m in _ANEMIA_BEFORE_HB.finditer(text)
        ] + [
            (m.group(2), m.group(1)) for m in _HB_BEFORE_ANEMIA.finditer(text)
        ]
        for grade, hb_raw in pairs:
            try:
                hb = float(hb_raw)
            except ValueError:
                continue
            expected = _expected_anemia_grade(hb)
            if expected and expected != grade:
                issues.append(
                    f"检测到贫血分级与血红蛋白数值不符（Hb {hb_raw}g/L 标注为{grade}贫血，按客观标准应为{expected}贫血），请核改"
                )
    return list(dict.fromkeys(issues))


_LATE_FINDING_RE = re.compile(
    r"压力性损伤|压疮|褥疮|骶尾部|尾骶部|脓毒症|败血症|感染性休克|肺栓塞|"
    r"深静脉血栓|下肢静脉血栓|PICC|中心静脉导管|中心静脉置管|无创呼吸机|BiPAP|气管插管|气管切开|"
    r"切口感染|切口裂开|院内感染|术后感染|急性肾损伤|消化道出血|心肺复苏|电除颤|拔管|双J管",
    re.I,
)
_ENTRY_FINDING_CUE_RE = re.compile(
    r"(?:可见|查见|出现|并发|新发|留置)([^，,。；;\n]{2,12})"
)
_ENTRY_FINDING_STRIP_RE = re.compile(
    r"^(?:双侧|左侧|右侧|局部|明显|散在|少量|中量|大量|[ⅠⅡⅢⅣ1234一二三四]期|轻度|中度|重度)+"
)
_ENTRY_ALIAS_EQUIV: tuple[tuple[str, ...], ...] = (
    ("压力性损伤", "压疮", "褥疮"),
    ("骶尾部", "尾骶部", "骶尾"),
    ("PICC", "中心静脉导管", "中心静脉置管"),
    ("无创呼吸机", "BiPAP", "无创通气"),
)


def _norm_leak_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def _in_corpus(term: str, norm_corpus: str) -> bool:
    low = term.lower()
    if low in norm_corpus:
        return True
    for group in _ENTRY_ALIAS_EQUIV:
        if any(g.lower() == low for g in group):
            if any(g.lower() in norm_corpus for g in group):
                return True
    return False


def _check_entry_future_leak(
    entry_text: str,
    d1_corpus: str,
    post_d1_docs: list[tuple[int, str]],
) -> list[str]:
    """动态 D1 vs D2+ 语料差集检测：若入院情况提及某临床发现/装置在 D1 文书全集未见却首次出现于 D2+ 病程，发出倒灌警告。"""
    if not entry_text or not d1_corpus or not post_d1_docs:
        return []
    norm_d1 = _norm_leak_text(d1_corpus)
    candidates: list[str] = []
    for m in _LATE_FINDING_RE.finditer(entry_text):
        candidates.append(m.group(0))
    for m in _ENTRY_FINDING_CUE_RE.finditer(entry_text):
        phrase = _ENTRY_FINDING_STRIP_RE.sub("", m.group(1).strip("（）() "))
        # 仅取明确名词核心短语（排除泛称如“无异常”“正常”“良好”等）
        if 3 <= len(phrase) <= 10 and not re.search(r"无明显|未见|正常|良好|尚可|平稳|清|软|规则", phrase):
            candidates.append(phrase)

    issues: list[str] = []
    seen_terms: set[str] = set()
    for term in candidates:
        low = term.lower()
        if low in seen_terms:
            continue
        seen_terms.add(low)
        if _in_corpus(term, norm_d1):
            continue
        first_day = next(
            (day for day, norm_body in post_d1_docs if _in_corpus(term, norm_body)),
            None,
        )
        if first_day is not None:
            issues.append(
                f"入院情况提及「{term}」，但入院当日（D1）文书未见记载、首次出现于住院第{first_day}天病程，疑似后期信息倒灌，请核删或移至诊疗经过/出院情况"
            )
    return list(dict.fromkeys(issues))


_PATHOLOGY_PENDING_RE = re.compile(r"未见|尚未|待回报|待出|未回报|未回|未出|送检(?:病理|病检)?待")
_PATHOLOGY_SUBMISSION_RE = re.compile(
    r"送检病理|送病理|送病检|行(?:多点|组织|穿刺|内镜下)?活检|病理活检|冰冻切片|石蜡切片|术后病检|标本[^，,。；;\n]{0,8}送病理"
)
_IN_STAY_PATHOLOGY_DX_RE = re.compile(
    r"(?:病理|病检)(?:诊断|回报|结果|提示|示|证实|考虑)(?:为|示|提示|[：:])?[^，,。；;\n]{0,16}"
    r"(?:癌|瘤|肉瘤|恶性|良性|增生|炎症|结核|病变|阳性|阴性|腺|鳞|分化|浸润|转移)"
)
_EMBEDDED_HISTOPATHOLOGY_MARKER_RE = re.compile(
    r"(?:切缘|脉管侵犯|脉管内癌栓|脉管癌栓|神经侵犯|胸膜侵犯|气腔播散|免疫组化|肿瘤分级|(?:肺叶|肿瘤|组织|活检)切除标本)"
)
_HISTOPATHOLOGY_TUMOR_DX_RE = re.compile(
    r"(?:浸润性[^，,。；;\n]{0,6}癌|原位癌|腺癌|鳞癌|小细胞癌|神经内分泌癌|肉瘤|淋巴瘤|癌转移)"
)
_CLAIM_PATHOLOGY_CONFIRMED_RE = re.compile(
    r"(?:病理|病检|活检病理)(?:回报|结果|诊断|证实)[^，,。；;\n]{0,14}(?:确诊|证实|明确诊断|提示为|示为|诊断为)"
)
_INVASIVE_DEVICE_ACTIVE_RE = re.compile(
    r"(?P<device>(?:两根|双侧|单侧|右侧|左侧)?(?:胸腔闭式引流管|胸腔引流管|腹腔引流管|盆腔引流管|T管|引流管|"
    r"气管插管|气管切开套管|导尿管|留置尿管|胃管|鼻胃管|中心静脉导管|PICC|深静脉置管))"
    r"[^，,。；;\n]{0,10}(?:在位|通畅|留置|引流出|水柱波动|固定良好)"
)
_INVASIVE_DEVICE_REMOVED_RE = re.compile(r"拔除|已拔|拔管|撤除|停止留置")
_ORAL_SOLID_MED_RE = re.compile(r"片|粒|胶囊|丸|缓释|控释|肠溶|分散片")
_STAT_FREQ_RE = re.compile(r"^(?:st|stat|立即|顿服|即刻)$", re.I)


def _detect_pathology_submission(dated_docs, oncology: bool) -> bool:
    """判断本次住院是否实际涉及肿瘤或送检病理/活检，避免在无病理内科病历中误注入病理提示。"""
    if oncology:
        return True
    for _, _, doc in dated_docs:
        if str(doc.get("document_type") or "") == "pathology_exam_report":
            return True
        body = str(doc.get("content") or "")
        if body and _PATHOLOGY_SUBMISSION_RE.search(body):
            return True
    return False


def _check_stale_invasive_device_in_condition(
    condition_text: str,
    dated_docs,
    cutoff_dt: datetime | None,
) -> list[str]:
    """若出院情况将距出院超过 24 小时的侵袭性引流管/导管直接表述为目前在位通畅，发出防“带管出院”高危提醒。"""
    if not condition_text or not dated_docs or cutoff_dt is None:
        return []
    issues: list[str] = []
    seen_devices: set[str] = set()
    for match in _INVASIVE_DEVICE_ACTIVE_RE.finditer(condition_text):
        raw_device = match.group("device")
        core = re.sub(r"^(?:两根|双侧|单侧|右侧|左侧)+", "", raw_device)
        if core in seen_devices:
            continue
        seen_devices.add(core)
        latest_mention: datetime | None = None
        for clock, _, doc in dated_docs:
            kind = str(doc.get("document_type") or "")
            if kind not in {"daily_course_record", "senior_course_record", "postsurg_firstcourse_record", "summary_record"}:
                continue
            body = str(doc.get("content") or "")
            if core in body or (core.endswith("引流管") and "引流管" in body) or (core == "胸腔闭式引流管" and "胸管" in body):
                if latest_mention is None or clock > latest_mention:
                    latest_mention = clock
        if latest_mention is not None and (cutoff_dt - latest_mention) > timedelta(hours=24):
            hours = int((cutoff_dt - latest_mention).total_seconds() // 3600)
            issues.append(
                f"出院情况提及「{raw_device}」在位/留置，但最近一次病程记载距出院已约 {hours} 小时（出院前 24 小时内未见带管确认或拔管记录），请核实是否已拔管，严防误写带管出院"
            )
    return issues


def _check_discharge_medication_frequency_risk(rx: dict) -> list[str]:
    """核查出院带药处方中口服固体制剂误标为 St（顿服）的高危频次异常，仅生成安全提醒不篡改锁定处方。"""
    if not isinstance(rx, dict) or rx.get("availability_status") != "available":
        return []
    risks: list[str] = []
    seen: set[str] = set()
    for group in rx.get("prescriptions", []):
        for item in group.get("items", []):
            drug = clean(item.get("drug_name"))
            route = clean(item.get("route"))
            freq = clean(item.get("frequency"))
            if not drug or not freq:
                continue
            if _STAT_FREQ_RE.fullmatch(freq) and ("口服" in route or _ORAL_SOLID_MED_RE.search(drug)):
                short_name = re.sub(r"^(?:[（(][^）)]{1,12}[）)])+", "", drug)
                short_name = re.sub(r"[（(][^）)]{1,24}[）)]$", "", short_name).strip() or drug
                if short_name in seen:
                    continue
                seen.add(short_name)
                risks.append(
                    f"出院带药「{short_name}」处方频次为 {freq}（单次顿服），请主管医师核实是否为长期口服频次误录"
                )
    return risks


def _detect_in_stay_pathology_dx(dated_docs) -> bool:
    """判断本次住院有效在窗材料中是否实际存在正式病理诊断或镜下结论（排除仅肉眼所见/空诊断）。"""
    for _, _, doc in dated_docs:
        kind = str(doc.get("document_type") or "")
        raw = doc.get("raw") if isinstance(doc.get("raw"), dict) else {}
        if kind == "pathology_exam_report":
            dx = str(raw.get("diagnosis") or "").strip()
            micro = str(raw.get("microscope_findings") or "").strip()
            if (dx and not _PATHOLOGY_PENDING_RE.search(dx)) or (micro and not _PATHOLOGY_PENDING_RE.search(micro)):
                return True
            continue
        body = str(doc.get("content") or "")
        if not body:
            continue
        if "病理" in body or "病检" in body:
            for sent in re.split(r"[。！？；;\n]+", body):
                if _IN_STAY_PATHOLOGY_DX_RE.search(sent) and not _PATHOLOGY_PENDING_RE.search(sent):
                    return True
        if _EMBEDDED_HISTOPATHOLOGY_MARKER_RE.search(body) and _HISTOPATHOLOGY_TUMOR_DX_RE.search(body):
            return True
    return False


def _check_pathology_back_inference(values: dict[str, str], has_in_stay_pathology_dx: bool) -> list[str]:
    """住院期内未见正式病理诊断回报时，拦截模型根据晚发出院诊断倒推的“病理回报确诊”表述。"""
    if has_in_stay_pathology_dx:
        return []
    issues: list[str] = []
    for key in ("course", "condition"):
        text = str(values.get(key) or "")
        if not text:
            continue
        for sent in re.split(r"[。！？；;\n]+", text):
            if _CLAIM_PATHOLOGY_CONFIRMED_RE.search(sent) and not _PATHOLOGY_PENDING_RE.search(sent):
                issues.append(
                    "诊疗经过或出院情况提及病理回报确诊，但本次住院期内未见正式病理诊断回报，疑似根据出院诊断倒推，请核对病理回报时间"
                )
                break
    return list(dict.fromkeys(issues))


def prepare(material: Material) -> Draft:
    reg, page = material.registration, material.frontpage
    diagnoses = [r for r in material.diagnoses if valid(r)]
    if any(
        row.get("death_datetime") or row.get("death_time")
        or normalize_code(row.get("leaving_hospital_way"), LEAVING_WAY) == "5"
        or clean(row.get("leaving_hospital_way")) == "05"
        or normalize_code(row.get("discharge_condition"), DISCHARGE_CONDITION) == "4"
        or any(re.search(r"死亡|病故", clean(row.get(k))) for k in (
            "patient_status", "discharge_status", "discharge_type", "leaving_hospital_way",
            "diagnosis_type", "discharge_condition",
        )) for row in [reg, page, *diagnoses]
    ):
        raise HTTPException(409, "存在死亡标记，请核实并使用死亡记录模板")
    diagnoses = [r for r in diagnoses if not TARGET.search(clean(r.get("diagnosis_source")))]
    warnings, blockers = [], []
    begin, end, source = _dates(reg, page, material.admission_anchor, warnings, blockers)
    evidence = {"documents": set(), "opinions": [], "dated_docs": []}
    facts, originals = collect(material, begin, end, warnings, evidence)
    direct = {}
    candidates = admission_candidates(material, evidence, warnings)
    fallback, source = _diagnoses(diagnoses, False, warnings, [] if candidates else blockers)
    if candidates:
        if fallback:
            candidates.append(dict(title=source, document_id="", text=fallback))
        first = candidates[0]
        direct["admission_dx"] = (first["text"], first["title"])
    else:
        direct["admission_dx"] = (fallback, source)
    direct["discharge_dx"] = _diagnoses(diagnoses, True, warnings, blockers)
    for key in ("admission_dx", "discharge_dx"):
        if not direct[key][0]:
            warnings.append(f"未取得结构化{TITLES[key]}，请核对文书摘录或手动补录")
    rx_info = verify_prescriptions(material, begin, end, blockers)
    meds = _medications(material.prescriptions, warnings, blockers) if rx_info != "unavailable" else ""
    if not meds and rx_info == "available":
        rx_info = "unavailable"
    review = review_material(evidence, diagnoses, candidates, direct["admission_dx"][0], end, warnings)
    if any(row["differs"] for row in candidates):
        # 来源冲突时保留首选值，允许医生在对照区裁决。最终必须确认核对任务。
        direct["admission_dx"] = (direct["admission_dx"][0], "")
    direct["medication"] = meds, "有效出院带药处方" if meds else ""
    document_index = build_document_index(evidence.get("dated_docs", ()), begin)
    advice_admission = evaluate_advice_admission(facts)
    meta = dict(
        verification={
            **review,
            "prescription": rx_info,
            "advice_admission": advice_admission,
            "event_timeline": [],
            "document_index": document_index,
        },
        mode="replay" if end else "inpatient", admission=str(begin or ""), discharge=str(end or ""),
        deadline=str(end + timedelta(hours=24)) if isinstance(end, datetime) else "",
        discharge_source={"inpat_registration.discharge_datetime": "住院登记",
                          "mr.discharge_datetime": "病案首页"}.get(source, ""),
        department=clean(reg.get("discharge_dept_name") or page.get("discharge_dept_name")
                         or reg.get("admission_dept_name") or page.get("admission_dept_name")),
        oncology=any(CANCER.search(clean(r.get("diagnosis_code")) + clean(r.get("diagnosis_name")))
                     for r in diagnoses),
        warnings=list(dict.fromkeys(warnings)), blockers=list(dict.fromkeys(blockers)), notice=NOTICE,
    )
    d1_parts: list[str] = [*originals]
    if direct.get("admission_dx") and direct["admission_dx"][0]:
        d1_parts.append(str(direct["admission_dx"][0]))
    post_d1_docs: list[tuple[int, str]] = []
    for clock, _, doc in evidence.get("dated_docs", ()):
        day = max(1, compute_hospital_day(clock, begin)) if begin else 1
        kind = str(doc.get("document_type") or "")
        body = str(doc.get("content") or "")
        if not body:
            continue
        if day <= 1 or kind in {"admission_record", "first_course_record"}:
            d1_parts.append(body)
        else:
            post_d1_docs.append((day, _norm_leak_text(body)))
    post_d1_docs.sort(key=lambda pair: pair[0])
    has_in_stay_pathology_dx = _detect_in_stay_pathology_dx(evidence.get("dated_docs", ()))
    has_pathology_submission = _detect_pathology_submission(evidence.get("dated_docs", ()), meta["oncology"])
    cutoff_dt = instant(end, end=True) if end else None
    medication_risks = _check_discharge_medication_frequency_risk(material.prescriptions) if rx_info == "available" else []
    draft = Draft(
        meta,
        direct,
        facts,
        originals,
        d1_corpus="\n".join(d1_parts),
        post_d1_docs=post_d1_docs,
        has_in_stay_pathology_dx=has_in_stay_pathology_dx,
        has_pathology_submission=has_pathology_submission,
        dated_docs=list(evidence.get("dated_docs", ())),
        cutoff_dt=cutoff_dt,
        medication_risks=medication_risks,
    )
    # 绑定所有实际参与起草、自检和审核的有效在窗非目标文书、结构化列与处方/诊断来源，
    # 排除目标出院记录及作废/超窗文书，确保任意有效输入变更都会使旧版本与审核失效。
    def canonical(rows):
        return sorted(json.dumps(row, sort_keys=True, ensure_ascii=False, default=str) for row in rows)

    effective_docs = effective_documents_fingerprint(evidence.get("dated_docs", ()))
    valid_admission_sources = [
        r for r in material.admission_sources
        if valid(r) and not TARGET.search(clean(r.get("diagnosis_source")) + clean(r.get("diagnosis_name")))
    ]
    rx_rows = [canonical(rows) for rows in material.prescriptions.get("_draft_rows", ())]
    encoded = json.dumps(
        [
            material.identity,
            material.binding,
            {"meta": draft.meta, "direct": draft.direct, "facts": draft.facts, "originals": draft.originals},
            effective_docs,
            canonical(valid_admission_sources),
            rx_rows,
            canonical(diagnoses),
        ],
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    meta["version"] = hashlib.sha256(encoded.encode()).hexdigest()
    return draft
