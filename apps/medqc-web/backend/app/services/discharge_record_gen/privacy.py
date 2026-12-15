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

# 合法临床医院泛称精确匹配（修复 S13 误杀，同时避免“成都市综合医院”等具名机构被后缀误豁免）。
_GENERIC_HOSPITAL_FULL_RE = re.compile(
    r"^(?:上级|当地|附近|基层|社区|原|转入|转出|外|本|我|该|某|他|"
    r"市级|县级|省级|三甲|三级|二级|二甲|一级|合作|县级以上|二级以上|三级以上){0,2}"
    r"(?:综合|专科|定点|康复|基层医疗|社区医疗)?"
    r"(?:医院|卫生院|诊所|医疗中心)$"
)

# 具名医疗机构识别：仅匹配含真实行政区划、大学/医学院或专有院名特征的机构名称，
# 显式排除“社区/县级/市级/省级/区级”及“上级医院/当地医院/外院/基层医院/本院/我院/附近医院/综合医院/专科医院”等合法临床泛称。
_NAME_CHAR = r"[\u4e00-\u9fff]"
_NON_PREP_CHAR = r"(?![于至到在去来回返转往由经与及或和])[\u4e00-\u9fff]"
_SPECIFIC_HOSPITAL_RE = re.compile(
    rf"(?:(?:{_NON_PREP_CHAR}){{1,8}}(?:[省市县](?!级)|(?<!社)区(?!级)|镇(?!静|痛|咳)|[乡州盟])(?:{_NAME_CHAR}){{0,10}}"
    rf"|(?:{_NON_PREP_CHAR}){{0,8}}(?:大学|医学院)(?:{_NAME_CHAR}){{0,8}}"
    rf"|(?:{_NON_PREP_CHAR}){{0,6}}(?:人民|第一|第二|第三|第四|第五|附属|妇幼保健|中西医结合|中心|华西|协和|仁济|湘雅|齐鲁|解放军|武警|红十字)(?:{_NAME_CHAR}){{0,6}})"
    r"(?:中医院|医院|卫生院|保健院|卫生室|医疗中心|诊所)"
)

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
    r"(?P<name>[\u4e00-\u9fff·]{2,6})"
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
    for doc in material.documents:
        raw = doc.get("raw") if isinstance(doc, Mapping) else None
        if isinstance(raw, Mapping):
            rows.append(raw)
        elif isinstance(doc, Mapping):
            rows.append(doc)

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


def _is_generic_hospital_phrase(word: str) -> bool:
    return bool(_GENERIC_HOSPITAL_FULL_RE.fullmatch(word))


def _mask_specific_hospitals(text: str) -> str:
    return _SPECIFIC_HOSPITAL_RE.sub(
        lambda m: m.group(0) if _is_generic_hospital_phrase(m.group(0)) else "[医疗机构]",
        text,
    )


def _has_specific_hospital(text: str) -> bool:
    return any(not _is_generic_hospital_phrase(m.group(0)) for m in _SPECIFIC_HOSPITAL_RE.finditer(text))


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
    cleaned = _STAFF_LABEL_RE.sub(
        lambda m: m.group(0) if m.group("name") in _GENERIC_CLINICAL_ROLES else f"{m.group('label')}[医务人员已脱敏]",
        cleaned,
    )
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
    kept_sentences: list[str] = []
    for raw_sent in re.split(r"[\r\n]+|(?<=。)", text):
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
        try:
            assert_no_known_identity(redacted, identities)
            kept_sentences.append(redacted)
        except (PatientPrivacyViolation, PrivacyIdentityContextError):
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
                try:
                    assert_no_known_identity(redacted_clause, identities)
                    safe_clauses.append(redacted_clause)
                except (PatientPrivacyViolation, PrivacyIdentityContextError):
                    continue
            if safe_clauses:
                kept_sentences.append("".join(safe_clauses))
    return " ".join(kept_sentences).strip()


def inspect_model_output_privacy(
    parsed_doc: Mapping[str, Any],
    *,
    identities: Sequence[str],
    staff_names: Sequence[str] = (),
) -> list[str]:
    """分级检查模型输出隐私风险，返回命中的安全规则码列表（绝不记录原文）。

    修复 S13 误杀：豁免“上级医院/当地医院/外院/基层医院/社区医院/本院/我院/附近医院/
    综合医院/专科医院”以及无具体人名的“家属签名/患者签名/签字确认/签署知情同意书”，
    同时严格拦截已知身份、具名机构、具名医护签名、绝对日期、证件/电话/邮箱与带标签标识。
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
    if _STAFF_LABEL_RE.search(combined):
        for m in _STAFF_LABEL_RE.finditer(combined):
            if m.group("name") not in _GENERIC_CLINICAL_ROLES:
                violations.append("clinician_signature")
                break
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


def assert_safe_model_request(request_payload: Mapping[str, Any], identities: Sequence[str]) -> None:
    """出站请求级隐私门禁包装，供 Flash C 请求发包前统一核查。"""
    assert_no_known_identity_in_model_request(request_payload, identities)
