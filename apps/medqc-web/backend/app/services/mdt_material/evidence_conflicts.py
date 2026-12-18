"""仅比较本句有效引文中的明确短语，不从时间先后、同义词或临床知识推定事实。"""

import re
from collections.abc import Iterable, Iterator

_BOUNDARY = re.compile(r"[。；;，,！!\r\n]")
_UNCERTAIN = re.compile(r"是否|有无|能否|可能|尚未|未能|未确诊|否认|[?？]")
_LEAD = re.compile(r"^(?:查体示?|主诉|复查示?|提示|患者本人|患者|本人)[：:]?")
# 侧别只比较部位和发现。两侧都有同名发现时，数值错配交给原有逐项数值校验。
_SIDE = re.compile(r"([^左右双]*)([左右双])侧?([^左右双\d]{2,})(?:\d.*)?")
_PERSON = re.compile(
    r"(本人|患者|病人|母亲|父亲|父母|兄弟|姐妹|儿子|女儿|家族中?)"
    r"(?:既往|曾)?(?:患有|有|患|对)(\w{2,})$"
)
_FAMILY = re.compile(r"家族史[：:](?:有)?(\w{2,})$")
# 让后置的状态词先匹配完整，避免把「已暂缓」的「已」当作对象的一部分。
_OBJECT = r"(\w{2,40}?)"


def _event(before: str, after: str) -> re.Pattern:
    # 仅比较动词和对象紧邻的两种语序，如「已行某检查」「某检查已完成」。
    return re.compile(rf"(?:{before})[：:]?{_OBJECT}$|^{_OBJECT}(?:{after})$")


_DONE = _event(r"已经?(?:顺利)?(?:完成|施行|实施|进行|行|做)", r"已经?(?:顺利)?(?:完成|实施|施行)")
_PLAN = _event(r"(?:拟|计划|暂缓|推迟|待)(?:进行|实施|行|做)?", r"(?:已)?(?:暂缓|推迟|延期|待行)")
_DIAGNOSED = _event(r"确诊为?|(?:明确|最终|修正)诊断为?|改诊为", r"已?确诊|诊断已明确")
_POSSIBLE = _event(r"考虑|待排(?:诊断)?|疑似|拟诊为?", r"(?:诊断)?(?:待明确|待排|待查)")
_GIVEN = _event(r"已(?:实际)?(?:给予|给药|执行)", r"(?:医嘱)?已(?:实际)?(?:执行|给予|给药)")
_ORDERED = _event(r"开立", r"(?:医嘱)?执行(?:情况)?(?:待查|待核|不明)")
_WHOLE = re.compile(rf"全程(?:行|采用)?{_OBJECT}$")
_SWITCH = re.compile(rf"术中(?:中转|转|改)(?:为|行)?{_OBJECT}$")

# 括号、明确的结果分隔符或独立的报告值才能确定符号含义，避免误读 K+ 和负数。
_SIGNS = str.maketrans("＋－−﹢﹣", "+--+-")
_SYMBOL = r"(?:\+{1,4}|-|±|\+/-)"
_RESULT_WORD = rf"(?:(?<!革兰)弱阳性|(?<!革兰)阳性|(?<!革兰)阴性|[（(]{_SYMBOL}[）)])"
_ADMINISTRATION = r"(?:使用|服用|服药|应用|用药|口服|静脉滴注|静滴|静注|注射|泵入|给予|予以|给药)"
# 只抽取明确的状态词，不把「开立」「曾给予」解释成当前在用。中文项目名后紧跟的独立符号也视为阴阳性，避开 K+/Ca2+ 等英文离子写法。
_STATE = re.compile(
    rf"(?P<result>{_RESULT_WORD}|(?:(?<=[：:为])|(?<=[一-鿿])){_SYMBOL}(?=$|[，,；;。！？、（）()]))"
    rf"|(?P<active>(?:目前|当前|现)?仍?(?:(?:正?在|继续|持续|长期|规律|维持)(?:{_ADMINISTRATION}|用|服)"
    rf"|{_ADMINISTRATION}中)|(?:目前|当前|现|仍)(?:{_ADMINISTRATION}|用|服)|续用"
    rf"|(?<![未不])(?:继续|持续)(?!(?:加强|予以|给予|行|开展|完善|调整|观察|监测|抗感染|抗凝|治疗))(?=[\u4e00-\u9fff]{{2,14}}(?:抗感染|抗凝|抗血小板|利尿|降压|抑酸|护胃|止痛|对症|治疗)))"
    rf"|(?P<stopped>(?:已经?)?(?:停用|停药|停服|停止{_ADMINISTRATION})|已(?:停|撤销|取消))"
)
_DOSE_SUFFIX = re.compile(
    r"(?:[（(]?自(?:起)?[）)]?|\d+(?:\.\d+)?\s*(?:mg|g|ml|u|iu|μg|ug|毫克|克|毫升|片|支|粒|单位)(?:/[A-Za-z0-9μµ]+)?|"
    r"(?:q\d+h|qd|bid|tid|qid|qn|prn|st)|"
    r"(?:口服|静脉滴注|静滴|静注|皮下注射|皮下|肌注|泵入|起))+$",
    re.I,
)
_STATE_PREFIX_CONTEXT = re.compile(
    r"^(?:(?:入院后?|出院前|术前|术后|昨日|今日|目前|当前|既往|现|原|后|并|且|遂|故|曾|"
    r"落实情况[:：]?|因[^，,。；;]{1,12}|经[^，,。；;]{1,12}后?|于|起)+)$"
)
_STATE_AFTER_PREFIX = re.compile(r"^(?:医嘱为|医嘱|长期|规律|继续|持续|口服|静脉滴注|静滴|静注|注射|泵入)+")
_STATE_BEFORE_TRIM = re.compile(
    r"^(?:(?:病历中?|临床|目前|当前|同期|同时|合并|伴有?|存在|提示|显示|见|经验性|原拟|予|给予|改用|改为|换用|续用|继续)+)|(?:后于|后|于)$"
)
_STATE_TRAILING_NOUN = re.compile(r"^(?:记录|医嘱|情况|状态|证据|提示|史|于[\u4e00-\u9fff]{2,12})$")
_STATE_AFTER_TRAIL = re.compile(r"(?:之间|相关|有关|合用|联用)的[\u4e00-\u9fff]{1,12}$|(?:抗感染|抗凝|降压|止痛|护胃|对症|治疗)$")
_RESULT_PAREN_REF = re.compile(r"[（(]\s*(?:参考(?:值|范围)?|正常(?:值|范围)?)[：:]?[^）)]*[）)]")
_RESULT_GRADE_SUFFIX = re.compile(r"^(?:[ⅠⅡⅢⅣI1234]{1,2}级|\d+:\d+)(?:[（(][^）)]{1,20}[）)])?$")


def mentions_state(text: str) -> bool:
    return bool(_STATE.search("".join(text.split()).translate(_SIGNS)))


def result_value(text: str) -> str | None:
    token = "".join(text.split()).translate(_SIGNS)
    if not re.fullmatch(rf"{_RESULT_WORD}|{_SYMBOL}", token):
        return None
    token = token.strip("（）()")
    # 不把多个加号或不确定结果折算成普通阳性。
    return {"+": "阳性", "-": "阴性"}.get(token, token)


_ENDS_WITH_RESULT = re.compile(rf"(?:{_RESULT_WORD}|(?:(?<=[：:为])|(?<=[一-鿿])){_SYMBOL})$")
_RESULT_LEAD_CONTEXT = re.compile(
    r"^(?:建议|请|需|核对|复核|确认|评估|讨论|关注|结合|病历中?|同期|同时|目前|当前|现|合并|伴有?|存在|查见|可见|提示|显示|仍有|伴发|并发)+"
)
_RESULT_AFTER_CONJUNCTION = re.compile(r"^(?:及|和|与|并|、|考虑|提示|示|疑)")


def state_clauses(text: str) -> Iterator[str]:
    """共用一个状态词的并列项目保留整组，不能只核对顿号后的最后一项。"""
    for group in _BOUNDARY.split(text):
        parts = group.split("、")
        if len(parts) > 1 and all(mentions_state(part) for part in parts):
            yield from parts
        elif len(parts) > 1 and any(
            _ENDS_WITH_RESULT.search("".join(part.split()).translate(_SIGNS)) for part in parts[:-1]
        ):
            for part in parts:
                if mentions_state(part):
                    yield part
        else:
            yield group


def state_pair(clause: str) -> tuple[str, str] | None:
    """按短句提取一个完整对象和状态。空对象表示归属不清，不能用作佐证。"""
    clause = _RESULT_PAREN_REF.sub("", _LEAD.sub("", "".join(clause.split()).translate(_SIGNS)))
    match = _STATE.search(clause)
    # 不按句首「不」「未」等字样跳过整句，它们可能是项目名称的一部分。
    if not match:
        return None
    raw_before = clause[: match.start()]
    raw_after = clause[match.end() :]
    before = raw_before.strip("：:（）()")
    after = raw_after.strip("：:（）()")
    if match["result"]:
        name = re.sub(r"(?:结果|提示|显示|为|呈|[：:])+$", "", before)
        name = _RESULT_LEAD_CONTEXT.sub("", name)
        value = result_value(match["result"])
        after_clean = _RESULT_PAREN_REF.sub("", raw_after).strip("：:（）() ")
        after_ok = (
            not after_clean
            or bool(_RESULT_GRADE_SUFFIX.fullmatch(after_clean))
            or (bool(_RESULT_AFTER_CONJUNCTION.match(after_clean)) and not mentions_state(after_clean))
        )
        return (name if after_ok else "", value) if value else None
    if "：" in raw_before or ":" in raw_before:
        before = re.split(r"[：:]", raw_before)[-1].strip("（）()")
    before = _DOSE_SUFFIX.sub("", before)
    after = _DOSE_SUFFIX.sub("", after)
    after = _STATE_AFTER_PREFIX.sub("", after)
    after = _DOSE_SUFFIX.sub("", after)
    if before and after:
        if _STATE_PREFIX_CONTEXT.fullmatch(before) or before.endswith(("与", "和", "及")):
            name = _STATE_AFTER_TRAIL.sub("", after)
        elif _STATE_TRAILING_NOUN.fullmatch(after):
            trimmed = _STATE_BEFORE_TRIM.sub("", before)
            name = trimmed or before
        else:
            name = ""
    elif before:
        trimmed = _STATE_BEFORE_TRIM.sub("", before)
        name = trimmed or before
    else:
        name = _STATE_AFTER_TRAIL.sub("", after) or after
    return name.removesuffix("医嘱"), "active" if match["active"] else "stopped"


def _clauses(text: str) -> Iterator[str]:
    for part in _BOUNDARY.split(text):
        part = "".join(part.split())
        if part and not _UNCERTAIN.search(part):
            yield part


def _person(part: str) -> tuple[str, bool] | None:
    # 以明确陈述病史的主语为准。「母亲代诉患者有…」的陈述对象仍是患者。
    if match := _PERSON.search(part):
        return match[2], match[1] in ("患者", "本人", "病人")
    if match := _FAMILY.search(part):
        return match[1], False
    return None


def _objects(pattern: re.Pattern, parts: list[str]) -> set[str]:
    objects = set()
    for part in parts:
        if match := pattern.search(_LEAD.sub("", part)):
            value = match[1] or match[2]
            if pattern in (_GIVEN, _ORDERED):
                value = value.removesuffix("医嘱")
            if value:
                objects.add(value)
    return objects


def evidence_conflicts(text: str, originals: Iterable[str], ordered: Iterable[str]) -> Iterator[str]:
    """同一对象另有相符引文时，不根据单条不同的记载裁定冲突。提示不复制病历原文。"""
    claims = list(_clauses(text))
    sources = [part for original in originals for part in _clauses(original)]
    sides = [m.groups() for part in sources if (m := _SIDE.fullmatch(_LEAD.sub("", part)))]
    histories = {pair for part in sources if (pair := _person(part))}
    for part in claims:
        if match := _SIDE.fullmatch(_LEAD.sub("", part)):
            site, side, finding = match.groups()
            opposite = "右" if side == "左" else "左"
            supported = any(a == site and b in (side, "双") and c.startswith(finding) for a, b, c in sides)
            if side != "双" and not supported and (site, opposite, finding) in sides:
                yield "相同描述的侧别与引文不同，请核对部位及侧别"
        if pair := _person(part):
            history, personal = pair
            if pair not in histories and (history, not personal) in histories:
                yield "同一病史的陈述对象不同，请核对本人和亲属的病史归属"

    for asserted, tentative, note in (
        (_DONE, _PLAN, "引文涉及计划或暂缓，请核对是否已有实施记录"),
        (_DIAGNOSED, _POSSIBLE, "引文中的诊断尚有待明确的表述，请核对确诊或改诊依据"),
        (_GIVEN, _ORDERED, "开立记录或执行待查不能证明已经给药，请核对执行依据"),
    ):
        asserted_objects = _objects(asserted, claims)
        if not asserted_objects:
            continue
        tentative_objects = _objects(tentative, sources)
        if asserted is _GIVEN:
            tentative_objects.update("".join(name.split()) for name in ordered)
        if (asserted_objects & tentative_objects) - _objects(asserted, sources):
            yield note

    # 仅在有同名计划、术中明确转换且动作末尾相同的情况下提醒，避免把麻醉方式等变化混入。
    for part in claims:
        if match := _WHOLE.search(part):
            operation = match[1]
            if operation not in _objects(_PLAN, sources) or any(
                (whole := _WHOLE.search(src)) and whole[1] == operation for src in sources
            ):
                continue
            if any(
                (change := _SWITCH.search(src))
                and change[1] != operation
                and change[1].endswith(operation[-2:])
                for src in sources
            ):
                yield "引文提到术中转换，请核对是否全程采用同一术式"
