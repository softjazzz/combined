"""确定性结构化结果符号规范化与专项待审触发标记。

不再使用正则推断自然语言病历的主谓宾、侧别、亲属归属、事件完成状态或复杂药物状态。
仅保留：
1. 结构化检验/检查阴阳性符号标准化（result_value），供 A 类结构化行确定性比对；
2. 最小状态/极性词存在性标记，用于将涉及用药状态或阴阳性/否定改写的非逐字 AI 归纳标为“专项待审”
   （要求医生逐条对照原文核实，不得混入普通章节批量确认）。
"""

import re

_SIGNS = str.maketrans("＋－−﹢﹣", "+--+-")
_SYMBOL = r"(?:\+{1,4}|-|±|\+/-|\+-)"
_RESULT_WORD = rf"(?:弱阳性|阳性|阴性|[（(]{_SYMBOL}[）)])"

_POLARITY_RE = re.compile(rf"{_RESULT_WORD}|(?<=[：:为一-鿿]){_SYMBOL}(?=$|[，,；;。！？、])")
_STOPPED_RE = re.compile(r"(?:已经?)?(?:停用|停药|停服|停止(?:使用|服用|服药|口服|静滴|静注|注射|泵入|给药))|已(?:停|撤销|取消)")
_DRUG_STATUS_RE = re.compile(
    r"(?:停用|停药|停服|已停|已撤销|已取消|在用|服用中|续用|正在(?:使用|服用|服药|口服|静滴|静注|注射|泵入)|"
    r"(?:持续|继续|长期|规律|目前|当前|仍在?)(?:使用|服用|服药|口服|静滴|静注|注射|泵入|在用|用|服))"
)
_NEGATION_MARKER_RE = re.compile(r"否认|已排除|不伴有?|不支持|不考虑|无|未")


def result_value(text: str) -> str | None:
    """将结构化检验/检查结果中的标准阴阳性词或符号规范化，不把多个加号折算成普通阳性。"""
    token = "".join(str(text or "").split()).translate(_SIGNS)
    if not re.fullmatch(rf"{_RESULT_WORD}|{_SYMBOL}", token):
        return None
    token = token.strip("（）()")
    return {"+": "阳性", "-": "阴性", "±": "弱阳性", "+/-": "弱阳性", "+-": "弱阳性"}.get(token, token)


def extract_polarity_tokens(text: str) -> list[str]:
    """提取文本中显式出现的标准化阴阳性结果词。"""
    compact = "".join(str(text or "").split()).translate(_SIGNS)
    found: list[str] = []
    for match in _POLARITY_RE.finditer(compact):
        val = result_value(match.group(0))
        if val:
            found.append(val)
    return found


def mentions_stopped(text: str) -> bool:
    return bool(_STOPPED_RE.search("".join(str(text or "").split())))


def mentions_drug_status(text: str) -> bool:
    return bool(_DRUG_STATUS_RE.search("".join(str(text or "").split())))


def mentions_polarity(text: str) -> bool:
    return bool(_POLARITY_RE.search("".join(str(text or "").split()).translate(_SIGNS)))


def mentions_negation(text: str) -> bool:
    return bool(_NEGATION_MARKER_RE.search("".join(str(text or "").split())))


def mentions_state(text: str) -> bool:
    return mentions_drug_status(text) or mentions_polarity(text)
