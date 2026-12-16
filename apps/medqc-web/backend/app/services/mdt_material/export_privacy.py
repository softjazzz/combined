"""院外和远程导出的逐字段清洗。只接收已授权的身份集合，不查库、不推断签署人。"""

from __future__ import annotations

import re
from datetime import date, datetime

from ..luxian_0609.llm_prompt_privacy import (
    LUXIAN_0609_REDACTION_PLACEHOLDER,
    _COMMON_SURNAME,
    assert_no_known_identity,
)
from .export_types import ExportBlocked
from .privacy import has_private_marker, redact_unregistered_identifiers, scrub
from .snapshot import parse_time

# 不做整段 NFKC，避免改变 10⁹、SpO₂ 等医学记号。
_TRANSLATION = str.maketrans(
    {
        ord(c): ord(c) - 0xFEE0
        for c in (
            "０１２３４５６７８９－／．ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ"
        )
    }
)
_UNSUPPORTED = re.compile(r"\\[uUx]|&#|%[0-9A-Fa-f]{2}%|[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")
_DATE = re.compile(
    r"(?<![\d.])(?:"
    r"(?P<full>(?:19|20)\d{2}(?:\d{4}|\s*[-./年]\s*\d{1,2}\s*[-./月]\s*\d{1,2}))"
    r"|(?P<short>\d{1,2}\s*[-/月]\s*\d{1,2}))"
    r"(?:(?P<day_mark>\s*[日号])|(?!\d|\.\d))"
    r"(?:[ T]*(?P<clock>\d{1,2}[:：]\d{2}(?:[:：]\d{2}(?:\.\d+)?)?)"
    r"(?P<offset>Z|[+-]\d\d:\d\d)?)?"
)
_PARTIAL_DATE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}\s*(?:年|[-./]\s*\d)|\d+\s*月\s*\d|[〇零一二三四五六七八九]{4}年"
)
_UNIT = re.compile(
    r"\s*(?:(?:[numkμµ]?g|[muμµ]?l|[umμµ]?mol|mmHg|[μmck]?m|IU|U|h|min)(?![a-zA-Z])|"
    r"[%％×/]|片|支|袋|粒|瓶|滴|毫|克|升|次|小时|分钟|天|周|个月|岁|单位|量)",
    re.I,
)
_MEASURE = re.compile(r"\d+(?:\.\d+)?(?=" + _UNIT.pattern + ")", re.I)
_NUMERIC_PAIR = re.compile(r"-?\d+(?:\.\d+)?\s*[-/~～—–]\s*-?\d+(?:\.\d+)?")
_VALUE_BEFORE = re.compile(
    r"(?:肌力|评分|得分|分值|分数|分级|占比|比例|比值|剂量|参考(?:值|范围)?|范围|区间|"
    r"(?<![a-z])(?:VAS|NRS|GCS|MRC|NIHSS|APGAR|MMSE|MoCA))"
    r"\s*(?:为|约|达|(?:升|降|减|恢复|改善)至|[:：=])?\s*$",
    re.I,
)
_VALUE_AFTER = re.compile(r"\s*[分级](?![一-鿿])")
_COMPARISON = re.compile(r"(?:[大小高低多少等]|相当|近似|接近|维持|稳定|保持|波动|处|介|位|固定|停|徘徊|落|处于)于\s*$")
_DURATION_BEFORE = re.compile(
    r"(?:第|术后|术前|入院后?|出院后?|用药后?|停药后?|起病后?|发病后?|疗程|周期|共|约|连续|持续|维持|间隔|每隔?|观察|住院|历时|长达)\s*(?:约|为|达|至|[:：])?\s*$"
)
_DATE_BEFORE = re.compile(r"(?:日期|入院|出院|截至|于|自|\d日?\s*至)\s*[:：]?\s*$")
_DATE_AFTER = re.compile(r"\s*(?:入院|出院|就诊|复核|复查|查房|会诊|分娩)")
_HOSPITAL = re.compile(r"[一-鿿A-Za-z0-9·]{1,48}(?:医院|卫生院|卫生服务中心|医疗中心|诊所)")
_BED = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]?\d{1,4}[A-Za-z]?\s*(?:号床|床位?|床号)")
_PHONE = re.compile(r"(?<!\d)(?:\+?86[ -]?)?1[3-9]\d[ -]?\d{4}[ -]?\d{4}(?!\d)")


def _labels(words: str) -> str:
    """手改内容可能在标签内部换行。"""
    return "(?:" + "|".join(r"\s*".join(word) for word in words.split()) + ")"


_ID = _labels(
    "身份证号码 身份证号 身份证 病案号码 病案号 病案编号 病案流水号 住院流水号 住院号码 住院号 住院编号 病历号 就诊号 "
    "门诊流水号 门诊编号 门诊号 医保号 社保号 患者编号 患者ID 病人ID 机构编号 机构代码 床号 床位号 床位 "
    "patient_id visit_id institute_id mr_no"
)
_ID_SEG = r"[A-Za-z0-9_-]+(?:[./-][A-Za-z0-9_-]+)*"
_ID_CONT = (
    rf"(?:[ \t]+(?:(?=[A-Za-z0-9_-]*\d){_ID_SEG}"
    r"|(?-i:[A-Z]{1,4})(?=[ \t\r\n]+[A-Za-z0-9_-]*\d)"
    r"|(?-i:[A-Z]{1,4})(?=$|[\s，,。；;！？、|]))"
    rf"|\r?\n[ \t]*(?=[A-Za-z0-9_-]*\d){_ID_SEG})*"
)
_IDENTIFIER = re.compile(
    rf"(?:(?:{_ID}|病\s*案\s*(?:No\.?|ID|编?号|流水号))\s*[:：=#]?\s*|床\s*[:：=]\s*)"
    rf"(?:[+＋#加]?{_ID_SEG}{_ID_CONT}(?:号?床)?|\[[^\]\n]{{0,16}}已脱敏\])",
    re.I,
)
_PLACE = _labels(
    "现住址 家庭住址 户籍地址 住址 住地 住处 地址 现居住地 家庭地址 工作单位 医疗机构 医院名称 机构名称 机构 医院"
)
_RESIDENCE = re.compile(
    r"(?:家住|住于|住在|居住于?|现居(?:住于?)?|现住(?:于)?)\s*[:：=]?\s*(?![\s，,。；;|])[^，,。；;|]+"
)
_PERSON = _labels(
    "主治医师 主任医师 主管医师 会诊医师 会诊医生 医师 医生 主刀 术者 护士 审核人 导出人 签名 记录者"
)
_VALUE = r"(?:\s*[:：=]\s*|\s+)(?![\s，,。；;|])[^，,。；;|]+"
_TITLE = r"(?:(?:副?主任|主治|主管|会诊|住院)?医[生师]|主任|教授|护士)"
_NAMED_ROLE = re.compile(
    rf"(?:(?<![一-鿿])|(?<=[请由见同随经科]))(?!{_TITLE})"
    rf"{_COMMON_SURNAME}[一-鿿]{{0,2}}?(?P<role>{_TITLE})"
)
_ROLE_NAME = re.compile(
    rf"(?P<role>{_TITLE})\s*(?!查房|查体|查阅|指导|分析|提示|治疗|记录|建议|{_TITLE})"
    rf"{_COMMON_SURNAME}[一-鿿]{{1,2}}?(?=曾?建议|认为|记录|查房|会诊|[，,。；;\s]|$)"
)
_ADDRESS = re.compile(rf"{_PLACE}{_VALUE}")
_STAFF = re.compile(
    rf"(?P<role>{_PERSON})(?:\s*(?:签名|姓名))?(?:\s*[:：=]\s*|\s+)"
    r"(?!建议|查房|记录|认为|会诊|复查)(?:[一-鿿·]{1,12}?|[A-Za-z][A-Za-z .'-]{1,48})"
    r"(?=建议|认为|记录|查房|会诊|复查|[，,。；;\s|]|$)"
)
_PATIENT = re.compile(
    rf"{_labels('患者姓名 病人姓名 姓名 联系人姓名 手机号码 手机号 手机 联系电话 电话')}{_VALUE}"
)
_RESIDUE = re.compile(
    rf"{_ID}|(?:{_PLACE}|{_PERSON}|姓名|电话|手机|床)\s*[:：=]|住址|家庭地址|户籍地址|"
    r"(?<!\d)(?:\d[\s-]*){10,}\d|[一-鿿]{2,}(?:路|街|巷)\d+号",
    re.I,
)


def _is_short_date(match: re.Match[str], month: int, day: int) -> bool:
    """只按本次数对的紧邻语境判别；有冲突或无法区分日期与分值时禁止外发。"""
    if "月" in match["short"]:
        return True
    prefix = match.string[max(0, match.start() - 32) : match.start()]
    suffix = match.string[match.end() : match.end() + 32]
    if re.match(r"\s*[/\-]\s*\d", suffix):
        raise ExportBlocked()
    # “术后1-2日”“第 1-2 日”“疗程5-7日”是相对日序或疗程范围，不能换算成日历日期。
    if (
        "-" in match["short"]
        and month <= day
        and _DURATION_BEFORE.search(prefix)
        and ((match["day_mark"] or "").strip() == "日" or suffix.lstrip().startswith("天"))
    ):
        return False
    # “肌力相当于”中的“于”不是日期引导词。去掉比较词后仍须核对前面的项目。
    prefix = _COMPARISON.sub("", prefix)
    dated = match["day_mark"] or match["clock"] or _DATE_BEFORE.search(prefix) or _DATE_AFTER.match(suffix)
    measured = _VALUE_BEFORE.search(prefix) or _UNIT.match(suffix) or _VALUE_AFTER.match(suffix)
    if dated and measured:
        raise ExportBlocked()
    if dated:
        return True
    if measured or not (1 <= month <= 12 and 1 <= day <= 31):
        return False
    # 保留既有带前导零的 MM-DD 短日期格式。裸 1/2、10-12 等也可能是分数或区间。
    if re.fullmatch(r"0\d-\d\d|\d\d-0\d", match["short"]):
        return True
    raise ExportBlocked()


def _calendar(match: re.Match[str], admission: date) -> str:
    if full := match["full"]:
        digits = re.findall(r"\d+", full)
        day = (
            date(int(full[:4]), int(full[4:6]), int(full[6:]))
            if len(digits) == 1
            else date(*map(int, digits))
        )
    else:
        short = match["short"]
        month, number = map(int, re.split("[-/月]", short))
        if not _is_short_date(match, month, number):
            return match[0]
        # 年末入院的次年短日期、年初入院的既往短日期，按距入院最近的年份还原。
        year = admission.year + (admission.month - month > 6) - (month - admission.month > 6)
        day = date(year, month, number)
    time = ""
    if clock := match["clock"]:
        clock = clock.replace("：", ":")
        if clock[1] == ":":
            clock = "0" + clock
        local = parse_time(f"{day.isoformat()}T{clock}{match['offset'] or ''}")
        if local is None:
            raise ExportBlocked()
        day = local.date()
        time = " " + local.time().isoformat(timespec="seconds" if clock.count(":") == 2 else "minutes")
    delta = (day - admission).days
    return (f"入院第 {delta + 1} 天" if delta >= 0 else f"入院前 {-delta} 天") + time


def _known(values: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(values, tuple) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ExportBlocked()
    # 就诊次数等短数字只有带身份标签才清洗，避免抹去化验值、剂量或相对天数。
    return tuple(v.strip().translate(_TRANSLATION) for v in values if not re.fullmatch(r"\d{1,3}", v.strip()))


def _pattern(values: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = []
    for value in sorted(set(values), key=len, reverse=True):
        token = r"\s*".join(re.escape(c) for c in value if not c.isspace())
        if value.isascii():
            token = rf"(?<![a-zA-Z0-9]){token}(?![a-zA-Z0-9])"
        alternatives.append(token)
    return re.compile("|".join(alternatives) or r"(?!)", re.I)


def redact_external(
    value: str,
    *,
    admission_time: datetime,
    patient_ids: tuple[str, ...],
    staff_names: tuple[str, ...],
    numeric_cell: bool = False,
) -> str:
    """所有导出格式共用；不可识别的编码、残留标识或不完整日期均阻断整个文件。"""
    try:
        admission = parse_time(admission_time)
        patients, staff = _known(patient_ids), _known(staff_names)
        if not patients or not admission or not isinstance(value, str) or _UNSUPPORTED.search(value):
            raise ExportBlocked()
        patient_pattern, staff_pattern = _pattern(patients), _pattern(staff)
        text = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", value.translate(_TRANSLATION))
        text = re.sub(r"\\+[nrt]", "\n", text)
        measures = _MEASURE.findall(text)
        text = _STAFF.sub(r"\g<role>", text)
        text = _PATIENT.sub("[已脱敏]", text)
        text = redact_unregistered_identifiers(text)
        text = _RESIDENCE.sub("[已脱敏]", text)
        text = _ADDRESS.sub("[已脱敏]", text)
        text = _IDENTIFIER.sub("[已脱敏]", text)
        text = _BED.sub("[已脱敏]", text)
        text = _PHONE.sub("[已脱敏]", text)
        text = _HOSPITAL.sub("[医疗机构]", text)
        text = staff_pattern.sub("医师", text)
        text = _NAMED_ROLE.sub(r"\g<role>", text)
        text = _ROLE_NAME.sub(r"\g<role>", text)
        text = re.sub(rf"医师(?={_TITLE})", "", text)
        text = patient_pattern.sub("[已脱敏]", text)
        text = LUXIAN_0609_REDACTION_PLACEHOLDER.sub("[已脱敏]", scrub(text, patients))
        if _MEASURE.findall(text) != measures:
            raise ExportBlocked()
        # 数值列的单位另占一格，不能将半片 1/2 或检验区间 10-12 改写成入院日。
        if not (numeric_cell and _NUMERIC_PAIR.fullmatch(text)):
            text = _DATE.sub(lambda match: _calendar(match, admission.date()), text)
        if any(pattern.search(text) for pattern in (_PARTIAL_DATE, _RESIDUE, patient_pattern, staff_pattern)):
            raise ExportBlocked()
        if has_private_marker(text, allow_redaction_tags=True):
            raise ExportBlocked()
        assert_no_known_identity(text, (*patients, *staff))
        return text
    except Exception:
        raise ExportBlocked() from None
