"""Flash C 入站精准脱敏链与分级输出隐私护栏。

自包含实现，不依赖跨工作树模块或本机外部路径；所有拦截仅暴露规则码，不输出患者原文。
"""
from __future__ import annotations

from datetime import date, datetime
import logging
import re
from typing import Any, Mapping, Sequence

from ..luxian_0609.llm_prompt_privacy import (
    PatientPrivacyViolation,
    PrivacyIdentityContextError,
    assert_no_known_identity,
    assert_no_known_identity_in_model_request,
    redact_luxian_0609_patient_privacy,
)
from ..patient_panorama_service import _scrub_known_identifiers, collect_case_identity_values
from .facts import TARGET, instant

logger = logging.getLogger(__name__)

_PATIENT_NAME_KEYS = ("name", "patient_name", "pat_name")
_EXTRA_IDENTITY_KEYS = (
    "mr_no", "inpat_no", "id_card_no", "contact_name", "contact_number",
    "contact_telephone", "contact_address", "currentaddress", "phone", "mobile",
    "hospital_name", "insurance_no", "work_unit",
)
_STAFF_NAME_KEYS = (
    "surgeon", "anesthesiologist", "prescribed_doctor", "reviewer", "reporter",
    "submitter", "last_modifier", "doctor_name", "physician_name", "recorder",
    "chief_physician", "attending_physician", "resident_physician",
)
_GENERIC_CLINICAL_ROLES = frozenset({
    "主治医师", "主任医师", "副主任医师", "住院医师", "上级医师", "经治医师",
    "主管医师", "主管医生", "上级医生", "急诊医生", "会诊医师", "专科主任",
    "值班医师", "值班医生", "手术医师", "麻醉医师", "管床医师", "责任护士",
    "护士长", "医师", "医生", "护士", "教授", "主任", "院长", "术者", "主刀",
})

# 合法临床医院泛称精确匹配（豁免不含专有院名的通用泛称，避免“成都市综合医院”或“星桥安康医院”等具名机构被误放行）。
_GENERIC_HOSPITAL_FULL_RE = re.compile(
    r"^(?:上级|当地|附近|就近|基层|社区|原|转入|转出|外|本|我|该|某|他|相关|对应|有条件|有资质|"
    r"市级|县级|省级|区级|三甲|三级|二级|二甲|一级|合作|县级以上|二级以上|三级以上|二甲以上|三甲以上){0,3}"
    r"(?:综合|专科|定点|康复|基层医疗|社区医疗|医疗)?"
    r"(?:中医院|医院|卫生院|保健院|卫生室|医疗中心|诊所)$"
)

_HOSPITAL_SPAN_RE = re.compile(
    r"(?P<head>(?:(?!中医院|医院|卫生院|保健院|卫生室|医疗中心|诊所)[\u4e00-\u9fff]){0,20})"
    r"(?P<suffix>中医院|医院|卫生院|保健院|卫生室|医疗中心|诊所)"
)
_HOSPITAL_BOUNDARY_RE = re.compile(
    r"中医院|医院|卫生院|保健院|卫生室|医疗中心|诊所|"
    r"如有不适|必要时|不适时|出院后|离院后|入院前|就诊于|复诊于|复查于|转诊至|转诊于|转院至|"
    r"曾在外|曾在|曾于|曾到|转自|转往|转至|前往|来到|回到|返回|送至|送往|入住|住进|位于|来自|在于|"
    r"建议|要求|联系|办理|定期|及时|尽快|随时|既往|此前|上次|本次|目前|今日|昨日|继续|仍需|不适|"
    r"转(?![入出])|于|至|到|在|去|来|由|经|与|及|或|并|被|将|把|向|给|为|从|的|曾|已|拟|待|嘱|称|述|诉|示|见|查|后|前"
)

_CLINICIAN_TITLE_PAT = (
    r"副主任医师|主任医师|主治医师|住院医师|主任护师|副主任护师|主管护师|护士长|"
    r"执业医师|责任医师|会诊医师|管床医师|经治医师|手术医师|麻醉医师|教授|医师|医生|主任|护士"
)
_CLINICIAN_TITLE_RE = re.compile(_CLINICIAN_TITLE_PAT)
_CLINICIAN_HEAD_BEFORE_RE = re.compile(r"[\u4e00-\u9fff·]{2,14}\Z")
_CLINICIAN_BOUNDARY_RE = re.compile(
    r"[\u4e00-\u9fff]{1,6}(?:内科|外科|妇科|产科|儿科|骨科|眼科|耳鼻喉科|口腔科|皮肤科|"
    r"急诊科|重症医学科|肿瘤科|神经科|康复科|麻醉科|病理科|放射科|影像科|检验科|超声科|"
    r"药剂科|护理部|门诊部|急诊部|医务科|病区|科室|中心)"
    r"|为接手患者的|接手患者的|住院期间|入院当日|出院当日|入院前|入院后|出院前|出院后|"
    r"患者的|病人的|家属的|患者或|病人或|立即请|急请|特邀|并请|已请|拟请|待请|查房时|"
    r"现病史|既往史|过敏史|个人史|家族史|辅助检查|专科检查|入院情况|诊疗经过|出院情况|出院医嘱|"
    r"术前|术后|今日|昨日|今晨|夜间|上午|下午|晚间|凌晨|目前|当前|随即|随后|立即|立刻|主诉|查体|"
    r"请示|汇报|报告|通知|联系|告知|协同|联合|带领|指导|陪同|协助|转告|交班|接班|接手|"
    r"经|由|请|向|同|与|和|及|或|并|跟|随|陪|在|于|给|为|供|被|将|把|对|让|叫|使|令|"
    r"的|地|得|之|系|是|无|未|不|已|拟|待|可|应|须|需|要|嘱|后|前|中|现"
)
_NON_PERSON_ROLE_PREFIXES = frozenset({
    "上级", "主管", "管床", "经治", "值班", "一线", "二线", "三线", "总值班",
    "会诊", "急诊", "门诊", "住院", "手术", "主刀", "麻醉", "责任", "专科",
    "本科", "本院", "外院", "院内", "当地", "基层", "社区", "家庭", "私人",
    "临床", "相关", "各位", "全体", "多名", "数名", "一名", "一位", "两名",
    "两位", "三位", "其他", "其余", "另一", "另外", "上述", "专家", "团队",
    "患者", "病人", "家属", "本人", "亲属", "父亲", "母亲", "子女", "配偶",
    "查房", "讨论", "签字", "签名", "审核", "核对", "确认", "评估", "同意",
    "批准", "建议", "考虑", "诊断", "治疗", "处理", "观察", "随访", "复查",
    "复诊", "入院", "出院", "转科", "记录", "接诊", "首诊", "主诊", "分管",
    "代管", "当班", "备班", "轮转", "规培", "实习", "进修", "带教", "科室",
    "医疗", "护理", "病房", "病区", "医院", "我院", "该院", "原院", "特需",
})
_NON_PERSON_SUFFIX_CHARS = frozenset("科室部院区组队会厅局班级")
_CLINICIAN_ACTION_WORDS = frozenset({
    "查房", "建议", "告知", "考虑", "同意", "批准", "查看", "评估", "诊治",
    "指示", "认为", "讨论", "会诊", "手术", "操作", "值班", "记录", "签字",
    "签名", "审核", "复查", "随访", "确认", "交班", "接班", "处理", "核对",
    "填写", "补充", "修改", "执行", "医嘱", "意见", "要求", "汇报", "请示",
})

_FULL_DATE_WITH_OPT_TIME_RE = re.compile(
    r"(?<!\d)(?P<y>(?:19|20)\d{2})\s*[-/.年]\s*(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})日?"
    r"(?:[ T]+\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)?(?!\d)"
)
_YEAR_MONTH_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}(?:月)?(?!\d)")
_MONTH_DAY_CN_RE = re.compile(r"(?<!\d)(?P<m>1[0-2]|0?[1-9])月(?P<d>[12]\d|3[01]|0?[1-9])日")
_CLOCK_HMS_RE = re.compile(r"(?<!\d)\d{1,2}[:：]\d{2}[:：]\d{2}(?!\d)")
_CLOCK_PREFIXED_RE = re.compile(
    r"(?:记录时间|报告时间|出院时间|入院时间|手术时间|签字时间|审核时间|时间)\s*[:：]\s*\d{1,2}[:：]\d{2}(?:[:：]\d{2})?"
)
_CLOCK_AT_RE = re.compile(r"(?<=[于在至约])\s*\d{1,2}[:：]\d{2}(?!\d)")

_STAFF_LABEL_RE = re.compile(
    r"(?P<label>(?:主治医师|副主任医师|主任医师|住院医师|会诊医师|记录医师|经治医师|"
    r"手术医师|麻醉医师|主管医师|审核人|记录者|医师签名|医生签名|医生签字|医师签字|签字人|"
    r"术者|主刀|医师|医生|护士长|护士|签名)[ \t]*[:：][ \t]*)"
    r"(?P<name>[\u4e00-\u9fff·]{2,6})(?![:：])"
)
_STAFF_SPACE_LABEL_RE = re.compile(
    r"(?P<label>(?:主治医师|副主任医师|主任医师|住院医师|会诊医师|记录医师|经治医师|"
    r"手术医师|麻醉医师|主管医师|审核人|记录者|医师签名|医生签名|医生签字|医师签字|签字人|"
    r"审签|签字|签名|术者|主刀|医师|医生|护士长|护士)[ \t\u3000\r\n]+)"
    r"(?:(?P<name_act>[\u4e00-\u9fff·]{2,3})(?=(?:查房|记录|审核|审签|签字|签名|核对|确认|报告|会诊|手术|操作|值班|评估|同意|指示|阅))"
    r"|(?P<name>[\u4e00-\u9fff·]{2,4})(?![\u4e00-\u9fff:：]))"
)
_BED_WARD_RE = re.compile(
    r"(?:病区|床号|床位)\s*[:：]\s*[^\s，,。；;\n]{1,24}|(?<!\d)\d{1,3}\s*床(?![上旁])"
)
_URL_RE = re.compile(r"https?://[^\s，,。；;\n]+", re.I)
_EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9._%+-])")
_ID_CARD_RE = re.compile(r"(?<![0-9A-Za-z])(?:\d{17}[0-9Xx]|\d{15})(?![0-9A-Za-z])")
_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_LANDLINE_RE = re.compile(r"(?<!\d)0\d{2,3}[\-－]\d{7,8}(?!\d)")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\ufeff]")
_LABELLED_IDENTITY_RE = re.compile(
    r"(?:住院号|病案号|病历号|就诊号|门诊号|医保号|社保号|身份证号?|手机号?|联系电话|"
    r"患者姓名|病人姓名|姓名|现住址|家庭住址|户籍地址|联系地址|工作单位|工号|"
    r"医师签名|医生签名|医师签字|医生签字|审核人|记录者|签字人)\s*[:：]\s*"
    r"(?!\[[^\]]+已脱敏\])[^\s，,。；;\n]{1,40}"
)
# 独立 8 位及以上纯数字标识，排除小数与高值检验单位（血小板/病毒载量等）。
_LONG_ID_NUMBER_RE = re.compile(
    r"(?<![\d.A-Za-z])\d{8,}(?!\.\d|\s*(?:IU|iu|copies|拷贝|/L|/ml|/mL|×10|x10|\*10))"
)
_RESIDUAL_ADDRESS_RE = re.compile(
    r"(?:现住|家住|户籍(?:地|位于)?|籍贯)\s*[:：]?\s*[\u4e00-\u9fff0-9\-－]{2,36}"
)
_REDACTION_PLACEHOLDER_RE = re.compile(
    r"\[[^\]\r\n]{0,24}(?:已脱敏|脱敏|隐去|医疗机构)[^\]\r\n]{0,24}\]"
)


def _clean_str(value: Any) -> str:
    return str(value or "").strip()


def _is_usable_identity(value: str) -> bool:
    if len(value) < 2:
        return False
    if value.isdigit() and len(value) < 5:
        return False
    if value in _GENERIC_CLINICAL_ROLES:
        return False
    return True


def collect_discharge_identities(material: Any) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """收集患者姓名、全量身份值与医护姓名，用于入站字段级脱敏和出站 Fail-Closed 校验。"""
    ids = material.identity
    coords = (ids["institute_id"], ids["patient_id"], ids["visit_id"])
    rows: list[Mapping[str, Any]] = [material.registration, material.frontpage]
    patient_info = getattr(material, "patient_info", None)
    if isinstance(patient_info, Mapping) and patient_info:
        rows.append(patient_info)
    for doc in material.documents:
        raw = doc.get("raw") if isinstance(doc, Mapping) else None
        if isinstance(raw, Mapping):
            rows.append(raw)
        elif isinstance(doc, Mapping):
            rows.append(doc)
    for row in getattr(material, "diagnoses", ()) or ():
        if isinstance(row, Mapping):
            rows.append(row)
    for row in getattr(material, "admission_sources", ()) or ():
        if isinstance(row, Mapping):
            rows.append(row)
    rx = getattr(material, "prescriptions", None)
    if isinstance(rx, Mapping):
        for group in rx.get("_draft_rows", ()) or ():
            if isinstance(group, Sequence) and not isinstance(group, (str, bytes)):
                for row in group:
                    if isinstance(row, Mapping):
                        rows.append(row)
        for group in rx.get("prescriptions", ()) or ():
            if isinstance(group, Mapping):
                rows.append(group)
                for item in group.get("items", ()) or ():
                    if isinstance(item, Mapping):
                        rows.append(item)

    patient_names: set[str] = set()
    extra_identities: set[str] = {coords[0], coords[1], coords[2]}
    staff_names: set[str] = set()

    for row in rows:
        for key in _PATIENT_NAME_KEYS:
            val = _clean_str(row.get(key))
            if val and _is_usable_identity(val):
                patient_names.add(val)
        for key in _EXTRA_IDENTITY_KEYS:
            val = _clean_str(row.get(key))
            if val and _is_usable_identity(val):
                extra_identities.add(val)
        for key, raw_val in row.items():
            val = _clean_str(raw_val)
            if not val or not _is_usable_identity(val):
                continue
            if key in _STAFF_NAME_KEYS or key.endswith("_sign") or key.endswith("_doctor"):
                staff_names.add(val)

    collected = collect_case_identity_values(
        patient_id=coords[1], visit_id=coords[2], documents=rows,
    )
    all_identities = sorted(
        {v for v in (*patient_names, *extra_identities, *collected) if _is_usable_identity(v)},
        key=len,
        reverse=True,
    )
    clean_staff = sorted(
        {v for v in staff_names if v not in patient_names and re.fullmatch(r"[\u4e00-\u9fff·]{2,6}", v)},
        key=len,
        reverse=True,
    )
    return tuple(sorted(patient_names, key=len, reverse=True)), tuple(all_identities), tuple(clean_staff)


def evaluate_identity_readiness(
    material: Any,
    *,
    patient_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """准备阶段与生成阶段共用的患者身份可用性门禁判定（绝不降级脱敏保护）。"""
    if patient_names is None:
        patient_names, _, _ = collect_discharge_identities(material)
    ready = bool(patient_names)
    return {
        "ready": ready,
        "code": "ok" if ready else "missing_patient_identity",
        "missing_fields": [] if ready else ["patient_name"],
        "blocking_reason": "" if ready else "患者身份上下文不完整，未调用模型",
    }


def _is_generic_hospital_phrase(word: str) -> bool:
    return bool(_GENERIC_HOSPITAL_FULL_RE.fullmatch(word))


def _split_hospital_lead(head: str, suffix: str = "医院") -> tuple[str, str]:
    """按最靠右的非机构边界词切分，返回 (保留前导, 机构核心前缀)。"""
    if not head or _GENERIC_HOSPITAL_FULL_RE.fullmatch(head + suffix):
        return "", head
    split_pos = 0
    for match in _HOSPITAL_BOUNDARY_RE.finditer(head):
        # 避免切破“转入医院/转出医院”等泛称前缀本身。
        tail = head[match.start():]
        if _GENERIC_HOSPITAL_FULL_RE.fullmatch(tail + suffix):
            split_pos = match.start()
            break
        split_pos = match.end()
    return head[:split_pos], head[split_pos:]


def _is_cjk_name_char(ch: str) -> bool:
    return ("\u4e00" <= ch <= "\u9fff") or ch == "·"


_CLINICAL_VALUE_LABEL_RE = re.compile(
    r"(?:主诉|现病史|既往史|过敏史|查体|专科检查|辅助检查|入院诊断|出院诊断|初步诊断|修正诊断|"
    r"补充诊断|临床诊断|病理诊断|诊断|印象|结论|提示|结果|所见|症状|病情|体征|处方|医嘱|用药)[:：]$"
)


def _compact_cjk_whitespace_view(text: str) -> tuple[str, list[int]]:
    """折叠中文姓名/职称/机构间的普通/全角空白及无标点换行，保留原文索引映射与临床数值空格。"""
    chars: list[str] = []
    index_map: list[int] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch.isspace() or ch == "\u3000":
            j = i
            has_newline = False
            while j < n and (text[j].isspace() or text[j] == "\u3000"):
                if text[j] in "\r\n":
                    has_newline = True
                j += 1
            prev_cjk = bool(chars) and _is_cjk_name_char(chars[-1])
            next_cjk = j < n and _is_cjk_name_char(text[j])
            should_fold = prev_cjk and next_cjk
            if should_fold:
                # 保护“诊断：肺炎 主任医师查房”等临床字段标签值，避免跨空白误拼到后续职称上。
                k = i - 1
                while k >= 0 and _is_cjk_name_char(text[k]):
                    k -= 1
                if k >= 0 and text[k] in ":：" and _CLINICAL_VALUE_LABEL_RE.search(text[:k + 1]):
                    should_fold = False
            if should_fold and has_newline:
                # 仅在换行后紧接职称词且上一行不含冒号字段标签时跨行连接。
                line_start = text.rfind("\n", 0, i) + 1
                prev_line = text[line_start:i]
                should_fold = (
                    ":" not in prev_line
                    and "：" not in prev_line
                    and bool(_CLINICIAN_TITLE_RE.match(text, j))
                )
            if should_fold:
                i = j
                continue
            for k in range(i, j):
                chars.append(text[k])
                index_map.append(k)
            i = j
            continue
        chars.append(ch)
        index_map.append(i)
        i += 1
    return "".join(chars), index_map


def _iter_specific_hospital_spans(text: str) -> list[tuple[int, int]]:
    """在中文空白折叠视图上识别具名医疗机构，并映射回原文起止区间。"""
    compact, index_map = _compact_cjk_whitespace_view(text)
    spans: list[tuple[int, int]] = []
    for match in _HOSPITAL_SPAN_RE.finditer(compact):
        suffix = match.group("suffix")
        kept, core = _split_hospital_lead(match.group("head"), suffix)
        candidate = core + suffix
        if len(core) < 2 or _is_generic_hospital_phrase(candidate):
            continue
        c_start = match.start() + len(kept)
        c_end = match.end() - 1
        if 0 <= c_start <= c_end < len(index_map):
            spans.append((index_map[c_start], index_map[c_end] + 1))
    return spans


def _mask_specific_hospitals(text: str) -> str:
    spans = _iter_specific_hospital_spans(text)
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        if start < cursor:
            continue
        parts.append(text[cursor:start])
        parts.append("[医疗机构]")
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _has_specific_hospital(text: str) -> bool:
    return bool(_iter_specific_hospital_spans(text))


def _split_clinician_lead(head: str) -> tuple[str, str]:
    """按最靠右的时间/动词/科室边界词切分，返回 (保留前导, 疑似姓名候选)。"""
    if not head:
        return "", ""
    split_pos = 0
    for match in _CLINICIAN_BOUNDARY_RE.finditer(head):
        split_pos = match.end()
    return head[:split_pos], head[split_pos:]


def _is_likely_clinician_name(candidate: str, title: str = "") -> bool:
    if not candidate:
        return False
    plain = candidate.replace("·", "")
    if not (2 <= len(plain) <= 4):
        return False
    if candidate in _GENERIC_CLINICAL_ROLES or candidate in _NON_PERSON_ROLE_PREFIXES:
        return False
    if title and (candidate + title) in _GENERIC_CLINICAL_ROLES:
        return False
    if title and any(
        candidate.endswith(prefix) and (prefix + title) in _GENERIC_CLINICAL_ROLES
        for prefix in _NON_PERSON_ROLE_PREFIXES
    ):
        return False
    if candidate[-1] in _NON_PERSON_SUFFIX_CHARS:
        return False
    return True


def _iter_name_before_role_spans(text: str):
    """按最长职称优先在中文空白折叠视图上定位“姓名+职称”，并映射回原文姓名区间。"""
    compact, index_map = _compact_cjk_whitespace_view(text)
    spans: list[tuple[int, int, str]] = []
    for title_match in _CLINICIAN_TITLE_RE.finditer(compact):
        title_start = title_match.start()
        title = title_match.group(0)
        head_match = _CLINICIAN_HEAD_BEFORE_RE.search(compact, 0, title_start)
        if not head_match:
            continue
        head = head_match.group(0)
        kept, candidate = _split_clinician_lead(head)
        if not _is_likely_clinician_name(candidate, title):
            continue
        c_start = head_match.start() + len(kept)
        c_end = title_start - 1
        if 0 <= c_start <= c_end < len(index_map):
            spans.append((index_map[c_start], index_map[c_end] + 1, title))
    return spans


def _mask_unstructured_clinician_names(text: str) -> str:
    cleaned = _STAFF_LABEL_RE.sub(
        lambda m: (
            m.group(0)
            if m.group("name") in _GENERIC_CLINICAL_ROLES or m.group("name") in _CLINICIAN_ACTION_WORDS
            else f"{m.group('label')}[医务人员已脱敏]"
        ),
        text,
    )

    def _replace_space_label(match: re.Match[str]) -> str:
        name = match.group("name_act") or match.group("name") or ""
        if (
            not name
            or name in _GENERIC_CLINICAL_ROLES
            or name in _NON_PERSON_ROLE_PREFIXES
            or name in _CLINICIAN_ACTION_WORDS
        ):
            return match.group(0)
        return f"{match.group('label')}[医务人员已脱敏]"

    cleaned = _STAFF_SPACE_LABEL_RE.sub(_replace_space_label, cleaned)

    spans = _iter_name_before_role_spans(cleaned)
    if not spans:
        return cleaned
    parts: list[str] = []
    cursor = 0
    for name_start, name_end, _ in spans:
        if name_start < cursor:
            continue
        parts.append(cleaned[cursor:name_start])
        parts.append("[医务人员已脱敏]")
        cursor = name_end
    parts.append(cleaned[cursor:])
    return "".join(parts)


def _has_unstructured_clinician_name(text: str) -> bool:
    for match in _STAFF_LABEL_RE.finditer(text):
        name = match.group("name")
        if name not in _GENERIC_CLINICAL_ROLES and name not in _CLINICIAN_ACTION_WORDS:
            return True
    for match in _STAFF_SPACE_LABEL_RE.finditer(text):
        name = match.group("name_act") or match.group("name") or ""
        if (
            name
            and name not in _GENERIC_CLINICAL_ROLES
            and name not in _NON_PERSON_ROLE_PREFIXES
            and name not in _CLINICIAN_ACTION_WORDS
        ):
            return True
    return bool(_iter_name_before_role_spans(text))


def _has_residual_privacy_risk(
    text: str,
    *,
    identities: Sequence[str],
    staff_names: Sequence[str] = (),
) -> list[str]:
    """检查待发送文本中是否仍残留未脱敏身份、具名机构、非结构化医护姓名或强标识。"""
    sanitized = _ZERO_WIDTH_RE.sub("", text)
    reasons: list[str] = []
    try:
        assert_no_known_identity(sanitized, identities)
    except (PatientPrivacyViolation, PrivacyIdentityContextError):
        reasons.append("known_identity")
    if staff_names and any(name in sanitized for name in staff_names):
        reasons.append("known_staff_name")
    if _has_unstructured_clinician_name(sanitized):
        reasons.append("clinician_name")
    if _has_specific_hospital(sanitized):
        reasons.append("specific_hospital_name")
    if _EMAIL_RE.search(sanitized):
        reasons.append("email")
    if _ID_CARD_RE.search(sanitized):
        reasons.append("id_card")
    if _MOBILE_RE.search(sanitized) or _LANDLINE_RE.search(sanitized):
        reasons.append("phone_number")
    return list(dict.fromkeys(reasons))


def _resolve_month_day_for_redaction(month: int, day: int, admitted_date: date | None) -> str:
    if admitted_date is None:
        return "[日期已脱敏]"
    candidates: list[date] = []
    for year in (admitted_date.year, admitted_date.year + 1, admitted_date.year - 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    if not candidates:
        return "[日期已脱敏]"
    best = min(candidates, key=lambda d: abs((d - admitted_date).days))
    delta = (best - admitted_date).days
    if 0 <= delta <= 365:
        return f"住院第{delta + 1}天"
    if -30 <= delta < 0:
        return f"入院前{-delta}天"
    return "[日期已脱敏]"


def redact_relative_dates(text: str, admission: date | datetime | None) -> str:
    """将绝对日期转换为相对住院日，同时完整保护肌力 4/5、评分 3/10、剂量 1/2、区间 10-12、第1-2日、ICD Q21.0/L20。"""
    admitted_date = instant(admission).date() if admission is not None else None

    def _replace_full(match: re.Match[str]) -> str:
        y, m, d = int(match.group("y")), int(match.group("m")), int(match.group("d"))
        try:
            parsed = date(y, m, d)
        except ValueError:
            return "[日期已脱敏]"
        if admitted_date is not None:
            delta = (parsed - admitted_date).days
            if 0 <= delta <= 365:
                return f"住院第{delta + 1}天"
            if -30 <= delta < 0:
                return f"入院前{-delta}天"
        return "[日期已脱敏]"

    cleaned = _FULL_DATE_WITH_OPT_TIME_RE.sub(_replace_full, text)
    cleaned = _YEAR_MONTH_RE.sub("[日期已脱敏]", cleaned)
    cleaned = _MONTH_DAY_CN_RE.sub(
        lambda m: _resolve_month_day_for_redaction(int(m.group("m")), int(m.group("d")), admitted_date),
        cleaned,
    )
    cleaned = _CLOCK_PREFIXED_RE.sub("", cleaned)
    cleaned = _CLOCK_HMS_RE.sub("", cleaned)
    cleaned = _CLOCK_AT_RE.sub("", cleaned)
    return cleaned


def _redact_segment(
    text: str,
    *,
    admission: date | datetime | None,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str],
) -> str:
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    cleaned = redact_relative_dates(cleaned, admission)
    cleaned = redact_luxian_0609_patient_privacy(cleaned, identity_values=identities)
    cleaned = _scrub_known_identifiers(cleaned, identities)
    for name in patient_names:
        cleaned = cleaned.replace(name, "[患者姓名已脱敏]")
    for staff in staff_names:
        cleaned = cleaned.replace(staff, "[医务人员已脱敏]")
    for identity in identities:
        if identity in patient_names or identity in staff_names:
            continue
        if identity.isascii():
            if len(identity) >= 4:
                cleaned = re.sub(
                    rf"(?<![0-9A-Za-z_.+\-]){re.escape(identity)}(?![0-9A-Za-z_.+\-])",
                    "[就诊标识已脱敏]",
                    cleaned,
                )
        elif len(identity) >= 2:
            cleaned = cleaned.replace(identity, "[已脱敏]")
    cleaned = _mask_unstructured_clinician_names(cleaned)
    cleaned = _mask_specific_hospitals(cleaned)
    cleaned = _BED_WARD_RE.sub("[床位已脱敏]", cleaned)
    cleaned = _RESIDUAL_ADDRESS_RE.sub("[地址已脱敏]", cleaned)
    cleaned = _URL_RE.sub("[链接已脱敏]", cleaned)
    cleaned = _EMAIL_RE.sub("[电子邮箱已脱敏]", cleaned)
    cleaned = _ID_CARD_RE.sub("[身份证号已脱敏]", cleaned)
    cleaned = _MOBILE_RE.sub("[手机号已脱敏]", cleaned)
    cleaned = _LANDLINE_RE.sub("[座机号码已脱敏]", cleaned)
    cleaned = _LABELLED_IDENTITY_RE.sub("[就诊标识已脱敏]", cleaned)
    cleaned = _LONG_ID_NUMBER_RE.sub("[编号已脱敏]", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned


def redact_for_flash_c(
    text: str,
    *,
    admission: date | datetime | None,
    identities: Sequence[str],
    patient_names: Sequence[str],
    staff_names: Sequence[str] = (),
) -> str:
    """字段级精准脱敏：完整保留临床语义、计量单位与临床数值，残留风险按分句降级剥离。"""
    if not text or not text.strip():
        return ""
    # 先对整段处理跨行“姓名\n职称”与具名机构，避免按换行拆句后丢失跨行上下文。
    precleaned = _ZERO_WIDTH_RE.sub("", text)
    precleaned = _mask_unstructured_clinician_names(precleaned)
    precleaned = _mask_specific_hospitals(precleaned)
    kept_sentences: list[str] = []
    for raw_sent in re.split(r"[\r\n]+|(?<=。)", precleaned):
        sent = raw_sent.strip()
        if not sent or TARGET.search(sent):
            continue
        redacted = _redact_segment(
            sent,
            admission=admission,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )
        if not redacted or TARGET.search(redacted):
            continue
        if not _has_residual_privacy_risk(redacted, identities=identities, staff_names=staff_names):
            kept_sentences.append(redacted)
            continue
        safe_clauses: list[str] = []
        for raw_clause in re.split(r"(?<=[，,；;。！？])|\s{2,}", sent):
            clause = raw_clause.strip()
            if not clause or TARGET.search(clause):
                continue
            redacted_clause = _redact_segment(
                clause,
                admission=admission,
                identities=identities,
                patient_names=patient_names,
                staff_names=staff_names,
            )
            if not redacted_clause or TARGET.search(redacted_clause):
                continue
            if not _has_residual_privacy_risk(
                redacted_clause, identities=identities, staff_names=staff_names,
            ):
                safe_clauses.append(redacted_clause)
        if safe_clauses:
            kept_sentences.append("".join(safe_clauses))
    joined = " ".join(kept_sentences).strip()
    if joined and _has_residual_privacy_risk(joined, identities=identities, staff_names=staff_names):
        joined = _mask_unstructured_clinician_names(joined)
        joined = _mask_specific_hospitals(joined)
    return joined


def inspect_model_output_privacy(
    parsed_doc: Mapping[str, Any],
    *,
    identities: Sequence[str],
    staff_names: Sequence[str] = (),
) -> list[str]:
    """分级检查模型输出隐私风险，返回命中的安全规则码列表（绝不记录原文）。

    豁免“上级医院/当地医院/外院/基层医院/社区医院/本院/我院/附近医院/综合医院/专科医院”
    以及无具体人名的“家属签名/患者签名/签字确认/签署知情同意书”，
    同时严格拦截已知身份、具名机构、非结构化医护姓名与签名、绝对日期、证件/电话/邮箱与带标签标识。
    """
    violations: list[str] = []
    sanitized_doc = {k: _ZERO_WIDTH_RE.sub("", str(v or "")) for k, v in parsed_doc.items()}
    try:
        assert_no_known_identity(sanitized_doc, identities)
    except (PatientPrivacyViolation, PrivacyIdentityContextError):
        violations.append("known_identity")

    combined = "\n".join(sanitized_doc.values())
    if staff_names and any(name in combined for name in staff_names):
        violations.append("known_staff_name")
    if _REDACTION_PLACEHOLDER_RE.search(combined):
        violations.append("redaction_placeholder")
    if _EMAIL_RE.search(combined):
        violations.append("email")
    if _ID_CARD_RE.search(combined):
        violations.append("id_card")
    if _MOBILE_RE.search(combined) or _LANDLINE_RE.search(combined):
        violations.append("phone_number")
    if _LABELLED_IDENTITY_RE.search(combined):
        violations.append("labelled_identity")
    if _has_unstructured_clinician_name(combined):
        violations.append("clinician_signature")
    if (
        _FULL_DATE_WITH_OPT_TIME_RE.search(combined)
        or _YEAR_MONTH_RE.search(combined)
        or _MONTH_DAY_CN_RE.search(combined)
    ):
        violations.append("absolute_date")
    if _CLOCK_PREFIXED_RE.search(combined):
        violations.append("labelled_clock_time")
    if _has_specific_hospital(combined):
        violations.append("specific_hospital_name")
    if _LONG_ID_NUMBER_RE.search(combined):
        violations.append("long_identifier")
    if _URL_RE.search(combined):
        violations.append("url")
    return list(dict.fromkeys(violations))


def assert_safe_model_output(
    parsed_doc: Mapping[str, Any],
    *,
    identities: Sequence[str],
    staff_names: Sequence[str] = (),
) -> None:
    """模型输出隐私门禁：命中任意硬规则即 fail-closed 拦截，绝不静默向正文插入 [隐去]。"""
    violations = inspect_model_output_privacy(
        parsed_doc, identities=identities, staff_names=staff_names,
    )
    if violations:
        logger.warning(
            "出院记录模型输出命中隐私保护规则: rules=%s",
            ",".join(violations),
        )
        raise PatientPrivacyViolation(f"output_privacy_blocked:{','.join(violations)}")


def _iter_payload_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_payload_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_payload_strings(item)


def assert_safe_model_request(
    request_payload: Mapping[str, Any],
    identities: Sequence[str],
    *,
    staff_names: Sequence[str] = (),
) -> None:
    """出站请求级隐私门禁：同时核查已知身份与非结构化医护姓名/具名机构/强标识。"""
    assert_no_known_identity_in_model_request(request_payload, identities)
    violations: list[str] = []
    for text in _iter_payload_strings(request_payload):
        if not text:
            continue
        sanitized = _ZERO_WIDTH_RE.sub("", text)
        if staff_names and any(name in sanitized for name in staff_names):
            violations.append("known_staff_name")
        if _has_unstructured_clinician_name(sanitized):
            violations.append("clinician_name")
        if _has_specific_hospital(sanitized):
            violations.append("specific_hospital_name")
        if _EMAIL_RE.search(sanitized):
            violations.append("email")
        if _ID_CARD_RE.search(sanitized):
            violations.append("id_card")
        if _MOBILE_RE.search(sanitized) or _LANDLINE_RE.search(sanitized):
            violations.append("phone_number")
    if violations:
        unique = list(dict.fromkeys(violations))
        logger.warning("出院记录模型出站请求命中隐私保护规则: rules=%s", ",".join(unique))
        raise PatientPrivacyViolation(f"request_privacy_blocked:{','.join(unique)}")
