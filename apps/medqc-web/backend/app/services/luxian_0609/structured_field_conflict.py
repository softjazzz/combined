"""七个结构化文书字段与正文栏目之间的冲突检测与防静默拼接保护。

只依赖 ``cache_document_source_adapter.explicit_sections`` 做只读栏目解析，
不修改冻结适配层，也不触碰 12-01-01/12-01-02 复制检查规则。
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence
import unicodedata

from .cache_document_source_adapter import explicit_sections


_WHITESPACE_PATTERN = re.compile(r"\s+")
_CONFLICT_COMPARE_STRIP_PATTERN = re.compile(
    r"[\s\.,;:!?，。；：！？、\(\)（）\[\]【】\"'“”‘’\-—_/\\]+"
)
_TRULY_BLANK_VALUES = frozenset({"", "-", "--", "—", "/", "\\", "空", "空白", "未填", "待填"})

STRUCTURED_DOCUMENT_SECTION_MAP: Mapping[str, Mapping[str, tuple[str, ...]]] = {
    "admission_record": {
        "chief_complaint": ("主诉",),
        "history_of_present_illness": ("现病史",),
        "past_history": ("既往史",),
    },
    "first_course_record": {
        "case_characteristic": ("病例特点",),
        "differential_diagnosis": ("鉴别诊断",),
        "treatment_plan": ("诊疗计划", "治疗计划"),
    },
    "discharge_record": {
        "discharge_order": ("出院医嘱", "出院带药", "出院用药"),
    },
}

# ===========================================================================
# Step 1：子句级否定/处置极性作用域分析（纯结构规则，不含具体病名/药名黑名单）
# ===========================================================================

_CLAUSE_SPLIT_PATTERN = re.compile(r"[。；;！？!?，,\r\n]+")
_ENUM_SPLIT_PATTERN = re.compile(r"[、/]+|(?<=[\u4e00-\u9fff])(?:及|和|与)(?=[\u4e00-\u9fff])")
# 常见非否定临床固定病因短语（如“无明显诱因出现腹痛”中的“无”仅修饰“诱因”，不否定后续主症）。
_NEUTRAL_ETIOLOGY_PATTERN = re.compile(r"无明显诱因|无诱因")
# 结构化否定/停用/禁忌/暂缓标记，按最长优先匹配；排除“失禁”中的“禁”。
_NEGATION_MARKER_PATTERN = re.compile(
    r"不考虑|不适合|未见|未行|否认|无需|暂不|不予|不宜|停用|停止|禁用|禁忌|避免|排除|拒绝|(?<!失)禁|无|未|非|不"
)
# 在同一子句内终止前方否定作用域的转折或新事件动词（保留“否认有/否认患有”仍在否定域内）。
_NEGATION_SCOPE_TERMINATOR_PATTERN = re.compile(
    r"但是|但|却|出现|伴有|伴|并发|合并|仍有|继续|改为|加用"
)
# 剥离通用医学框架词，避免“高血压病史”与“否认糖尿病病史”、“抗感染治疗”与“不予手术治疗”仅因共享框架词误报冲突。
_GENERIC_FRAME_WORD_PATTERN = re.compile(
    r"病史|史|症状|情况|表现|异常|明显|特殊|相关|反应|现象|"
    r"药物|用药|治疗|检查|服用|使用|应用|患者|目前|既往|一般|常规|规律|"
    r"继续|按时|定期|门诊|随访|复查|口服|静脉|注射|每日|每天|每次|一次|二次|三次"
)
_ASCII_CLINICAL_TOKEN_PATTERN = re.compile(r"[a-z]{2,}")
_ASCII_NON_CLINICAL_TOKENS = frozenset(
    {
        "mg", "ug", "mcg", "kg", "ml", "iu", "qd", "bid", "tid", "qid",
        "qod", "qw", "qn", "q6h", "q8h", "q12h", "q24h", "po", "iv", "im",
        "prn", "st", "hr", "min", "mmhg",
    }
)

# ===========================================================================
# Step 2：数值 / 剂量 / 单位 / 频次 / 病程一致性分析
# ===========================================================================

_CALENDAR_DATE_PATTERN = re.compile(
    r"\d{4}\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?)?"
    r"|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
    r"|\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
)
_LIST_INDEX_PATTERN = re.compile(
    r"(?:^|[\s，,。；;\n])(?:\d+(?:[、．)）]|\.(?!\d))|[(（]\d+[)）])"
)
_NUM_EXPR = r"(?:\d+(?:\.\d+)?|半|[一二两三四五六七八九十百]+)"

_FREQ_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"(?:每日|每天|一日|日)\s*({_NUM_EXPR})\s*次"), "per_day"),
    (re.compile(rf"({_NUM_EXPR})\s*次\s*/\s*[日天]"), "per_day"),
    (re.compile(rf"每\s*(\d+(?:\.\d+)?)\s*(?:小时|时|h)\s*(?:{_NUM_EXPR}\s*次)?"), "every_hours"),
    (re.compile(r"\bq(\d+)h\b"), "every_hours"),
    (re.compile(rf"隔日\s*(?:{_NUM_EXPR}\s*次)?|\bqod\b"), "qod"),
    (re.compile(rf"每周\s*({_NUM_EXPR})\s*次"), "per_week"),
    (re.compile(r"\bqw\b"), "qw"),
    (re.compile(rf"(?:每晚|睡前)\s*(?:{_NUM_EXPR}\s*次)?|\bqn\b"), "qn"),
    (re.compile(r"\b(qd|bid|tid|qid)\b"), "latin"),
)
_LATIN_FREQ_MAP = {"qd": 1.0, "bid": 2.0, "tid": 3.0, "qid": 4.0}

_QUANTITY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"({_NUM_EXPR})\s*(ug|μg|mcg|微克|mg|毫克|kg|千克|公斤|g|克)(?![a-z])"), "mass"),
    (re.compile(rf"({_NUM_EXPR})\s*(ml|毫升|l|升)(?![a-z])"), "volume"),
    (re.compile(rf"({_NUM_EXPR})\s*(万)?\s*(iu|u|单位)(?![a-z])"), "iu"),
    (re.compile(rf"({_NUM_EXPR})\s*(片|粒|丸|袋|支|瓶|滴|喷|贴|枚|吸|包|颗)"), "count"),
    (re.compile(rf"({_NUM_EXPR})\s*(分钟|分|min|小时|时|hr|h|天|日|d|周|星期|w|个月|月|余年|年)(?![a-z])"), "duration"),
    (re.compile(r"(\d+(?:\.\d+)?)\s*(?:℃|°c)"), "temp"),
    (re.compile(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*mmhg"), "bp"),
    (re.compile(r"(\d+(?:\.\d+)?)\s*%"), "percent"),
    (re.compile(r"(\d+)\s*(型|级|期)"), "grade"),
)
_MASS_FACTORS = {
    "ug": 0.001, "μg": 0.001, "mcg": 0.001, "微克": 0.001,
    "mg": 1.0, "毫克": 1.0,
    "g": 1000.0, "克": 1000.0,
    "kg": 1_000_000.0, "千克": 1_000_000.0, "公斤": 1_000_000.0,
}
_VOLUME_FACTORS = {"ml": 1.0, "毫升": 1.0, "l": 1000.0, "升": 1000.0}
_DURATION_FACTORS = {
    "分钟": 1.0 / 60.0, "分": 1.0 / 60.0, "min": 1.0 / 60.0,
    "小时": 1.0, "时": 1.0, "hr": 1.0, "h": 1.0,
    "天": 24.0, "日": 24.0, "d": 24.0,
    "周": 168.0, "星期": 168.0, "w": 168.0,
    "个月": 720.0, "月": 720.0,
    "年": 8760.0, "余年": 8760.0,
}
_ENTITY_PREFIX_PATTERN = re.compile(r"([\u4e00-\u9fff]{2,8})[\s（(]*$")
_ENTITY_TAIL_NOISE_PATTERN = re.compile(r"(?:肠溶片|缓释片|控释片|分散片|胶囊|片|口服|静滴|每次|共|约)$")
_BARE_NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _clean_text(value: Any) -> str:
    return _WHITESPACE_PATTERN.sub(" ", str(value or "")).strip()


def _normalize_preserve_clauses(value: Any) -> str:
    """NFKC + 小写归一化，同时保留子句标点与换行以支持否定作用域与数值提取。"""
    raw = unicodedata.normalize("NFKC", str(value or "")).casefold().strip()
    if _CONFLICT_COMPARE_STRIP_PATTERN.sub("", raw) in _TRULY_BLANK_VALUES:
        return ""
    return raw


def _normalize_for_conflict(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", _clean_text(value)).casefold()
    if normalized in _TRULY_BLANK_VALUES:
        return ""
    return _CONFLICT_COMPARE_STRIP_PATTERN.sub("", normalized)


def _raw_body(row: Mapping[str, Any]) -> str:
    for key in ("record_content", "content", "assembled_text", "raw_text"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _parse_number(token: str) -> float | None:
    """解析阿拉伯数字或常见中文临床数字（半/一~九十九/百）。"""
    text = token.strip()
    if not text:
        return None
    if text == "半":
        return 0.5
    try:
        return float(text)
    except ValueError:
        pass
    total = 0
    current = 0
    for ch in text:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
        else:
            return None
    result = total + current
    return float(result) if result > 0 else None


def _split_polarity_spans(text: str) -> tuple[list[str], list[str]]:
    """按子句拆分并追踪否定/停用标记作用域，返回 (肯定片段列表, 否定项列表)。"""
    cleaned = _NEUTRAL_ETIOLOGY_PATTERN.sub("，", text)
    affirmative: list[str] = []
    negated: list[str] = []
    for raw_clause in _CLAUSE_SPLIT_PATTERN.split(cleaned):
        clause = raw_clause.strip()
        if not clause:
            continue
        pos = 0
        while pos < len(clause):
            neg_match = _NEGATION_MARKER_PATTERN.search(clause, pos)
            if neg_match is None:
                tail = clause[pos:].strip()
                if tail:
                    affirmative.append(tail)
                break
            before = clause[pos : neg_match.start()].strip()
            if before:
                affirmative.append(before)
            scope_start = neg_match.end()
            term_match = _NEGATION_SCOPE_TERMINATOR_PATTERN.search(clause, scope_start)
            scope_end = term_match.start() if term_match is not None else len(clause)
            neg_segment = clause[scope_start:scope_end].strip()
            if neg_segment:
                for item in _ENUM_SPLIT_PATTERN.split(neg_segment):
                    item_clean = item.strip()
                    if item_clean:
                        negated.append(item_clean)
            pos = scope_end
            if term_match is not None:
                # 将转折/新事件动词之后留待下一轮继续扫描（可能后续再出现否定）。
                term_end = term_match.end()
                next_neg = _NEGATION_MARKER_PATTERN.search(clause, term_end)
                if next_neg is None:
                    rest = clause[term_end:].strip()
                    if rest:
                        affirmative.append(rest)
                    break
                mid = clause[term_end : next_neg.start()].strip()
                if mid:
                    affirmative.append(mid)
                pos = next_neg.start()
    return affirmative, negated


def _strip_generic_frame(text: str) -> str:
    stripped = _GENERIC_FRAME_WORD_PATTERN.sub(" ", text)
    return _WHITESPACE_PATTERN.sub(" ", stripped).strip()


def _longest_common_contiguous_cjk_run(left: str, right: str) -> int:
    """计算两段文本的最长公共连续汉字长度（不跨越数字/字母/空白拼接）。"""
    if not left or not right:
        return 0
    best = 0
    prev = [0] * (len(right) + 1)
    for ch_l in left:
        curr = [0] * (len(right) + 1)
        if "\u4e00" <= ch_l <= "\u9fff":
            for idx, ch_r in enumerate(right, 1):
                if ch_l == ch_r:
                    val = prev[idx - 1] + 1
                    curr[idx] = val
                    if val > best:
                        best = val
        prev = curr
    return best


def _concepts_overlap(left: str, right: str, *, min_cjk: int = 2) -> bool:
    """判断两段去框架词后的临床短语是否共享核心概念（>=min_cjk 连续汉字或临床缩写词）。"""
    if not left or not right:
        return False
    if _longest_common_contiguous_cjk_run(left, right) >= min_cjk:
        return True
    left_ascii = set(_ASCII_CLINICAL_TOKEN_PATTERN.findall(left)) - _ASCII_NON_CLINICAL_TOKENS
    right_ascii = set(_ASCII_CLINICAL_TOKEN_PATTERN.findall(right)) - _ASCII_NON_CLINICAL_TOKENS
    return bool(left_ascii & right_ascii)


def _has_negation_polarity_conflict(left_raw: str, right_raw: str) -> bool:
    """步骤 1：检测共享临床概念在一侧肯定、另一侧被否定/停用/暂缓的极性矛盾。

    区分：
    - 共享概念被一侧否定（“手术” vs “暂不手术”、“糖尿病” vs “否认糖尿病”、“阿司匹林” vs “停用阿司匹林”）-> True（冲突）；
    - 双侧共同否定（“否认高血压、糖尿病” vs “否认高血压及糖尿病”）-> False（兼容）；
    - 完整正文仅补充无关阴性症状（“右下腹痛3天” vs “右下腹痛3天，无发热寒战”）-> False（兼容）。
    """
    left_aff, left_neg = _split_polarity_spans(left_raw)
    right_aff, right_neg = _split_polarity_spans(right_raw)

    def _side_contradicts(neg_items: Sequence[str], other_aff: Sequence[str], other_neg: Sequence[str]) -> bool:
        if not neg_items or not other_aff:
            return False
        other_aff_cores = [_strip_generic_frame(span) for span in other_aff]
        other_neg_cores = [_strip_generic_frame(span) for span in other_neg]
        for raw_item in neg_items:
            core = _strip_generic_frame(raw_item)
            if len(re.findall(r"[\u4e00-\u9fff]|[a-z]{2,}", core)) >= 2:
                if any(_concepts_overlap(core, aff_core, min_cjk=2) for aff_core in other_aff_cores) and not any(
                    _concepts_overlap(core, neg_core, min_cjk=2) for neg_core in other_neg_cores
                ):
                    return True
                continue
            # 若去框架词后仅余“治疗/带药”等纯处置词，则仅在原项本身即该处置词且对方肯定片段含同词、否定片段不含时判定冲突。
            cleaned_item = _CONFLICT_COMPARE_STRIP_PATTERN.sub("", raw_item)
            if len(cleaned_item) >= 2 and cleaned_item in ("治疗", "带药", "手术"):
                if any(_concepts_overlap(cleaned_item, span, min_cjk=2) for span in other_aff) and not any(
                    _concepts_overlap(cleaned_item, span, min_cjk=2) for span in other_neg
                ):
                    return True
        return False

    return _side_contradicts(left_neg, right_aff, right_neg) or _side_contradicts(
        right_neg, left_aff, left_neg
    )


def _extract_quantities(
    raw_text: str,
) -> tuple[dict[str, set[float]], list[tuple[str, str, float]], str]:
    """提取结构化数值/剂量/单位/频次/病程，返回 (维度值集, 实体挂靠量列表, 剥离量词后的残余文本)。"""
    masked = _CALENDAR_DATE_PATTERN.sub(" ", raw_text)
    masked = _LIST_INDEX_PATTERN.sub(" ", masked)
    dims: dict[str, set[float]] = {}
    entity_quants: list[tuple[str, str, float]] = []

    def _record(dim: str, val: float, start: int) -> None:
        rounded = round(val, 4)
        dims.setdefault(dim, set()).add(rounded)
        prefix_match = _ENTITY_PREFIX_PATTERN.search(masked[:start])
        if prefix_match:
            entity = _ENTITY_TAIL_NOISE_PATTERN.sub("", prefix_match.group(1)).strip()
            if len(entity) >= 2:
                entity_quants.append((entity, dim, rounded))

    def _mask_span(text: str, start: int, end: int) -> str:
        return text[:start] + (" " * (end - start)) + text[end:]

    # 1. 先提取频次并掩码，避免“每日2次/q12h”被误切为病程“日/小时”。
    for pattern, kind in _FREQ_PATTERNS:
        for match in list(pattern.finditer(masked)):
            val: float | None = None
            if kind == "per_day":
                val = _parse_number(match.group(1))
            elif kind == "every_hours":
                hours = _parse_number(match.group(1))
                if hours and hours > 0:
                    val = 24.0 / hours
            elif kind == "qod":
                val = 0.5
            elif kind == "per_week":
                cnt = _parse_number(match.group(1))
                if cnt:
                    val = cnt / 7.0
            elif kind == "qw":
                val = 1.0 / 7.0
            elif kind == "qn":
                val = 1.0
            elif kind == "latin":
                val = _LATIN_FREQ_MAP.get(match.group(1))
            if val is not None:
                _record("freq", val, match.start())
                masked = _mask_span(masked, match.start(), match.end())

    # 2. 提取质量、容积、生物单位、剂型数量、病程、体温、血压、百分比与分型分级。
    for pattern, kind in _QUANTITY_PATTERNS:
        for match in list(pattern.finditer(masked)):
            if kind == "bp":
                sys_v = _parse_number(match.group(1))
                dia_v = _parse_number(match.group(2))
                if sys_v is not None and dia_v is not None:
                    _record("bp_sys", sys_v, match.start())
                    _record("bp_dia", dia_v, match.start())
                    masked = _mask_span(masked, match.start(), match.end())
                continue
            num = _parse_number(match.group(1))
            if num is None:
                continue
            dim = kind
            val = num
            if kind == "mass":
                val = num * _MASS_FACTORS[match.group(2)]
            elif kind == "volume":
                val = num * _VOLUME_FACTORS[match.group(2)]
            elif kind == "iu":
                if match.group(2) == "万":
                    val = num * 10000.0
            elif kind == "count":
                dim = f"count:{match.group(2)}"
            elif kind == "duration":
                unit = match.group(2)
                if unit in ("年", "余年") and num >= 150:
                    continue
                val = num * _DURATION_FACTORS[unit]
            elif kind == "grade":
                dim = f"grade:{match.group(2)}"
            _record(dim, val, match.start())
            masked = _mask_span(masked, match.start(), match.end())

    return dims, entity_quants, masked


def _has_quantity_conflict(left_raw: str, right_raw: str) -> bool:
    """步骤 2：检测双侧数值/剂量/单位/频次/病程矛盾（先于包含关系与汉字重叠运行）。"""
    left_dims, left_entities, left_rem = _extract_quantities(left_raw)
    right_dims, right_entities, right_rem = _extract_quantities(right_raw)

    # 2A：任一共同物理/临床量纲上的数值集合不存在包含关系 -> 数值或单位矛盾。
    for dim in left_dims.keys() & right_dims.keys():
        l_vals = left_dims[dim]
        r_vals = right_dims[dim]
        if not (l_vals <= r_vals or r_vals <= l_vals):
            return True

    # 2B：挂靠于同一前置临床实体的同量纲数值相悖、或互斥计量量纲（质量/容积/单位）相悖 -> 冲突。
    _exclusive_dose_dims = frozenset({"mass", "volume", "iu"})
    for l_ent, l_dim, l_val in left_entities:
        matched_right_vals = {
            r_val
            for r_ent, r_dim, r_val in right_entities
            if r_dim == l_dim and _longest_common_contiguous_cjk_run(l_ent, r_ent) >= 2
        }
        if matched_right_vals and l_val not in matched_right_vals:
            return True
        if l_dim in _exclusive_dose_dims and l_dim not in right_dims:
            for r_ent, r_dim, _r_val in right_entities:
                if (
                    r_dim in _exclusive_dose_dims
                    and r_dim != l_dim
                    and r_dim not in left_dims
                    and _longest_common_contiguous_cjk_run(l_ent, r_ent) >= 2
                ):
                    return True

    # 2C：双侧均无显式单位量词，但骨架一致且裸数字相悖（如“阿司匹林100” vs “阿司匹林200”）。
    if not left_dims and not right_dims:
        l_nums = {round(float(x), 4) for x in _BARE_NUMBER_PATTERN.findall(left_rem)}
        r_nums = {round(float(x), 4) for x in _BARE_NUMBER_PATTERN.findall(right_rem)}
        if l_nums and r_nums and not (l_nums <= r_nums or r_nums <= l_nums):
            l_skel = _CONFLICT_COMPARE_STRIP_PATTERN.sub("", _BARE_NUMBER_PATTERN.sub("", left_rem))
            r_skel = _CONFLICT_COMPARE_STRIP_PATTERN.sub("", _BARE_NUMBER_PATTERN.sub("", right_rem))
            if l_skel and r_skel and (
                l_skel == r_skel or l_skel in r_skel or r_skel in l_skel
                or _longest_common_contiguous_cjk_run(l_skel, r_skel) >= 2
            ):
                return True

    return False


def _is_compact_ordered_subsequence(short_cjk: str, long_cjk: str, *, max_span_ratio: int = 3) -> bool:
    """判断精简摘要汉字是否在完整叙述的紧凑窗口内按序出现（支持“右下腹痛”对应“右下腹持续性隐痛”）。"""
    if not short_cjk or not long_cjk or len(short_cjk) > len(long_cjk):
        return False
    max_span = len(short_cjk) * max_span_ratio
    first = short_cjk[0]
    for start in range(len(long_cjk)):
        if long_cjk[start] != first:
            continue
        idx = 1
        pos = start + 1
        limit = min(len(long_cjk), start + max_span)
        while idx < len(short_cjk) and pos < limit:
            if long_cjk[pos] == short_cjk[idx]:
                idx += 1
            pos += 1
        if idx == len(short_cjk):
            return True
    return False


def _values_compatible(left: str, right: str) -> bool:
    norm_left = _normalize_for_conflict(left)
    norm_right = _normalize_for_conflict(right)
    if not norm_left or not norm_right:
        return True
    left_raw = _normalize_preserve_clauses(left)
    right_raw = _normalize_preserve_clauses(right)
    if left_raw == right_raw:
        return True

    # 步骤 1（最先执行）：否定/停用/暂缓极性冲突检查，避免被子串包含（如“手术” in “暂不手术”）掩盖。
    if _has_negation_polarity_conflict(left_raw, right_raw):
        return False

    # 步骤 2（先于包含与汉字重叠）：数值/剂量/单位/频次/病程一致性检查，避免被共用药名汉字掩盖。
    if _has_quantity_conflict(left_raw, right_raw):
        return False

    # 步骤 3：前两步均无矛盾后，允许包含关系、共享核心词干或精简摘要合理展开。
    if norm_left in norm_right or norm_right in norm_left:
        return True
    if _longest_common_contiguous_cjk_run(norm_left, norm_right) >= 4:
        return True

    _, _, left_rem = _extract_quantities(left_raw)
    _, _, right_rem = _extract_quantities(right_raw)
    left_cjk = "".join(ch for ch in left_rem if "\u4e00" <= ch <= "\u9fff")
    right_cjk = "".join(ch for ch in right_rem if "\u4e00" <= ch <= "\u9fff")
    short_cjk, long_cjk = (left_cjk, right_cjk) if len(left_cjk) <= len(right_cjk) else (right_cjk, left_cjk)
    if (
        len(short_cjk) >= 4
        and _longest_common_contiguous_cjk_run(short_cjk, long_cjk) >= 3
        and _is_compact_ordered_subsequence(short_cjk, long_cjk, max_span_ratio=3)
    ):
        return True

    return False


def extract_narrative_section_texts(
    row: Mapping[str, Any],
    *,
    section_labels: Sequence[str],
) -> tuple[str, ...]:
    """从文书正文提取指定栏目（使用统一 explicit_sections 解析器）的非空正文。"""
    body = _raw_body(row)
    if not body:
        return ()
    label_set = frozenset(section_labels)
    return tuple(
        cleaned
        for label, text in explicit_sections(body)
        if label in label_set
        and (cleaned := _clean_text(text))
        and _normalize_for_conflict(cleaned)
    )


def _strip_leading_section_label(text: str, section_labels: Sequence[str]) -> str:
    """剥离结构化列开头的自身栏目标题前缀（如空槽位“出院带药：”），避免把空标签误判为正文冲突。"""
    cleaned = _clean_text(text)
    if not cleaned or not section_labels:
        return cleaned
    for label in sorted(section_labels, key=len, reverse=True):
        if not label:
            continue
        pattern = re.compile(
            r"^\s*" + r"\s*".join(re.escape(ch) for ch in label) + r"\s*[:：]+\s*"
        )
        matched = pattern.match(cleaned)
        if matched:
            return cleaned[matched.end() :].strip()
    return cleaned


def structured_narrative_conflict(
    row: Mapping[str, Any],
    *,
    field_name: str,
    section_labels: Sequence[str],
    field_aliases: Sequence[str] = (),
    skip_if_source_field: str = "",
    skip_if_source_prefix: str = "record_content:",
) -> bool:
    """判断结构化列与正文显式同名栏目是否存在实质冲突。

    - 仅当结构化列与正文显式栏目均非空，且经极性、数值/剂量/频次与语义兼容性核验存在矛盾时返回 True；
    - 由 ``enrich_discharge_document`` 从正文回填的字段（携带 ``record_content:`` 来源标记）
      不视为双源冲突；
    - 仅含自身栏目标题空槽位（如“出院带药：”）的结构化值视为无实质内容，不判双源冲突；
    - 正文缺少对应显式栏目、或两者一致/合理详略关系时返回 False。
    """
    if skip_if_source_field:
        source_tag = _clean_text(row.get(skip_if_source_field))
        if source_tag.startswith(skip_if_source_prefix):
            return False

    structured = ""
    for key in (field_name, *field_aliases):
        candidate = _strip_leading_section_label(_clean_text(row.get(key)), section_labels)
        if _normalize_for_conflict(candidate):
            structured = candidate
            break
    if not structured:
        return False

    narrative_sections = extract_narrative_section_texts(
        row,
        section_labels=section_labels,
    )
    if not narrative_sections:
        return False

    if any(_values_compatible(structured, section) for section in narrative_sections):
        return False
    if len(narrative_sections) > 1 and _values_compatible(
        structured, "".join(narrative_sections)
    ):
        return False
    return True


def detect_document_structured_conflicts(
    source_key: str,
    row: Mapping[str, Any],
) -> tuple[str, ...]:
    """返回指定文书行中与正文显式栏目实质冲突的结构化字段名元组。"""
    field_map = STRUCTURED_DOCUMENT_SECTION_MAP.get(source_key)
    if not field_map:
        return ()
    conflicts: list[str] = []
    for field_name, labels in field_map.items():
        if structured_narrative_conflict(
            row,
            field_name=field_name,
            section_labels=labels,
            skip_if_source_field=(
                "discharge_order_source" if field_name == "discharge_order" else ""
            ),
        ):
            conflicts.append(field_name)
    return tuple(conflicts)
