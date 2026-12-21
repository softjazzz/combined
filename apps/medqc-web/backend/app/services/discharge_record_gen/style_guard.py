"""出院记录科室名称归一化与写法规范确定性校验。"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping, Sequence

DETAIL_LEVELS: tuple[str, ...] = ("concise", "standard", "detailed")
SECTION_KEYS: tuple[str, ...] = ("entry", "course", "condition", "advice")
SECTION_LABELS: dict[str, str] = {
    "entry": "入院情况",
    "course": "诊疗经过",
    "condition": "出院情况",
    "advice": "出院医嘱",
}
SECTION_LIMITS: dict[str, int] = {
    "entry": 200,
    "course": 350,
    "condition": 200,
    "advice": 200,
}
MAX_FOCUS_KEYWORDS = 30
MIN_KEYWORD_LEN = 2
MAX_KEYWORD_LEN = 20
MAX_ALIASES = 10
MAX_ALIAS_LEN = 40

_DEPT_SEP_RE = re.compile(r"[\s、/\\\-·•,，]+")
_MEASUREMENT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:/\s*\d+(?:\.\d+)?)?\s*"
    r"(?:℃|°c|mmhg|mmol/l|umol/l|μmol/l|mg/l|ng/ml|pg/ml|g/l|u/l|iu/l|次/分|bpm|×10|\*10)",
    re.I,
)
_DRUG_DOSE_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:mg|g|ml|ug|μg|iu)\s*(?:qd|bid|tid|qid|qn|po|iv|ivgtt|im|ih|口服|静滴|静推))|"
    r"(?:每次\s*\d+(?:\.\d+)?\s*(?:片|粒|支|袋|丸|滴|mg|g|ml))",
    re.I,
)
_NEG_PREFIX = (
    r"(?<!不)(?<!不要)(?<!不得)(?<!不能)(?<!不可)(?<!勿)(?<!切勿)(?<!切忌)(?<!避免)(?<!严禁)(?<!禁止)"
)
_ANTI_NORM_RE = re.compile(
    r"(?:无(?:明确)?记录时(?![^，,。；;\n]{0,12}(?:不得|不能|不可|不要|切勿|切忌|严禁|禁止|避免|不|勿))[^，,。；;\n]{0,12}(?:自动)?补齐)|"
    rf"(?:{_NEG_PREFIX}默认(?:写|补|添加|填入).{{0,16}}(?:复查|拆线|带药|宣教|随访))|"
    rf"(?:{_NEG_PREFIX}忽略(?:原|病历|客观)?材料)|"
    rf"(?:{_NEG_PREFIX}直接输出固定(?:带药|医嘱|处方))|"
    rf"(?:{_NEG_PREFIX}仅写(?:好转|治愈)(?:即可)?)|"
    rf"(?:{_NEG_PREFIX}(?:完整|全部|整表)(?:复制|粘贴|抄写).{{0,10}}正常(?:化验|检验|血常规|生化))",
    re.I,
)
_PURE_NUM_OR_PUNCT_RE = re.compile(r"^[\d\s\W_]+$")
_OVERLAP_STRIP_RE = re.compile(r"[\s，,。\.；;：:！!？?、（）()【】\[\]「」『』“”\"'‘’\-—–]+")
_CLAUSE_SPLIT_RE = re.compile(r"[。！？；;\n]+")
_KEYWORD_CLAUSE_PUNCT_RE = re.compile(r"[，,。！？；;\n]")
_MIN_WHOLE_SECTION_OVERLAP_CHARS = 6
_MIN_CLAUSE_OVERLAP_CHARS = 8
_MIN_CONTIGUOUS_OVERLAP_CHARS = 10
_MIN_KEYWORD_OVERLAP_CHARS = 10
_STOP_KEYWORDS = frozenset(
    {
        "患者",
        "病人",
        "入院",
        "出院",
        "治疗",
        "检查",
        "检验",
        "结果",
        "正常",
        "异常",
        "阳性",
        "阴性",
        "记录",
        "病历",
        "情况",
        "医嘱",
        "建议",
        "其他",
    }
)


class StyleValidationError(ValueError):
    """科室写法规范校验失败异常，携带面向操作者的具体错误列表。"""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = [str(e).strip() for e in errors if str(e).strip()]
        super().__init__("；".join(self.errors))


def normalize_department_name(raw: str | None) -> str:
    """统一科室名称全半角、大小写及常见分隔符（保留括号，区分科室标识）。"""
    text = unicodedata.normalize("NFKC", str(raw or "")).strip().lower()
    if not text:
        return ""
    return _DEPT_SEP_RE.sub("", text)


def _clean_text(value: Any) -> str:
    return re.sub(r"[ \t\r\n]+", " ", str(value or "")).strip()


def _check_section_content(key: str, text: str) -> list[str]:
    label = SECTION_LABELS[key]
    errors: list[str] = []
    limit = SECTION_LIMITS[key]
    if len(text) > limit:
        errors.append(f"{label}写法超过上限（{len(text)}/{limit} 字）")
    if _MEASUREMENT_RE.search(text):
        errors.append(f"{label}写法不能包含具体检验/生命体征测量值与单位")
    if _DRUG_DOSE_RE.search(text):
        errors.append(f"{label}写法不能包含具体药物剂量或给药频次")
    if _ANTI_NORM_RE.search(text):
        errors.append(f"{label}写法包含违背国家病历规范或临床真实性的指令")
    return errors


def _validate_keyword(raw: Any) -> tuple[str | None, str | None]:
    word = _clean_text(raw)
    if not word:
        return None, None
    if len(word) < MIN_KEYWORD_LEN or len(word) > MAX_KEYWORD_LEN:
        return None, f"重点关注词「{word[:24]}」长度需在 {MIN_KEYWORD_LEN}–{MAX_KEYWORD_LEN} 字符之间"
    if _PURE_NUM_OR_PUNCT_RE.match(word):
        return None, f"重点关注词「{word}」不能为纯数字或符号"
    if word in _STOP_KEYWORDS:
        return None, f"重点关注词「{word}」过于宽泛，请填写专科具体指标或关键节点"
    if _MEASUREMENT_RE.search(word) or _DRUG_DOSE_RE.search(word):
        return None, f"重点关注词「{word}」不能包含具体病例数值或剂量"
    return word, None


def validate_style_payload(
    *,
    detail_level: str,
    sections: Mapping[str, Any],
    focus_keywords: Sequence[Any],
    aliases: Sequence[Any] = (),
) -> dict[str, Any]:
    """严格校验待保存的写法配置，违规时抛出 StyleValidationError。"""
    errors: list[str] = []
    level = str(detail_level or "").strip()
    if level not in DETAIL_LEVELS:
        errors.append(f"详略偏好不合法，仅支持：{', '.join(DETAIL_LEVELS)}")

    unknown_keys = [k for k in sections.keys() if k not in SECTION_KEYS]
    if unknown_keys:
        errors.append(f"包含不支持的栏目键：{', '.join(sorted(unknown_keys))}")

    cleaned_sections: dict[str, str] = {}
    for key in SECTION_KEYS:
        text = _clean_text(sections.get(key, ""))
        if text:
            errors.extend(_check_section_content(key, text))
        cleaned_sections[key] = text

    cleaned_keywords: list[str] = []
    seen_kw: set[str] = set()
    for raw_kw in focus_keywords:
        word, err = _validate_keyword(raw_kw)
        if err:
            errors.append(err)
            continue
        if word:
            norm = word.lower()
            if norm not in seen_kw:
                seen_kw.add(norm)
                cleaned_keywords.append(word)
    if len(cleaned_keywords) > MAX_FOCUS_KEYWORDS:
        errors.append(f"专科重点关注词最多配置 {MAX_FOCUS_KEYWORDS} 个（当前 {len(cleaned_keywords)} 个）")

    cleaned_aliases: list[str] = []
    seen_alias: set[str] = set()
    for raw_alias in aliases:
        alias = _clean_text(raw_alias)
        if not alias:
            continue
        if len(alias) > MAX_ALIAS_LEN:
            errors.append(f"科室别名「{alias[:20]}…」超过 {MAX_ALIAS_LEN} 字符上限")
            continue
        norm_alias = normalize_department_name(alias)
        if not norm_alias:
            continue
        if norm_alias not in seen_alias:
            seen_alias.add(norm_alias)
            cleaned_aliases.append(alias)
    if len(cleaned_aliases) > MAX_ALIASES:
        errors.append(f"科室别名最多配置 {MAX_ALIASES} 个（当前 {len(cleaned_aliases)} 个）")

    if errors:
        raise StyleValidationError(errors)

    return {
        "detail_level": level,
        "sections": cleaned_sections,
        "focus_keywords": cleaned_keywords,
        "aliases": cleaned_aliases,
    }


def _normalize_overlap_text(text: str) -> str:
    compact = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _OVERLAP_STRIP_RE.sub("", compact)


def _has_contiguous_overlap(candidate_norm: str, source_norms: Sequence[str], min_len: int) -> bool:
    if len(candidate_norm) < min_len:
        return False
    for src in source_norms:
        if len(src) < min_len:
            continue
        for start in range(0, len(candidate_norm) - min_len + 1):
            if candidate_norm[start : start + min_len] in src:
                return True
    return False


def _section_copies_source_example(text: str, source_norms: Sequence[str]) -> bool:
    if not source_norms:
        return False
    full_norm = _normalize_overlap_text(text)
    if len(full_norm) >= _MIN_WHOLE_SECTION_OVERLAP_CHARS and any(
        full_norm in src for src in source_norms
    ):
        return True
    for clause in _CLAUSE_SPLIT_RE.split(text):
        clause_norm = _normalize_overlap_text(clause)
        if len(clause_norm) >= _MIN_CLAUSE_OVERLAP_CHARS and any(
            clause_norm in src for src in source_norms
        ):
            return True
    return _has_contiguous_overlap(full_norm, source_norms, _MIN_CONTIGUOUS_OVERLAP_CHARS)


def _keyword_copies_source_example(word: str, source_norms: Sequence[str]) -> bool:
    if not source_norms:
        return False
    norm = _normalize_overlap_text(word)
    if not norm:
        return False
    if _KEYWORD_CLAUSE_PUNCT_RE.search(word) and len(norm) >= _MIN_WHOLE_SECTION_OVERLAP_CHARS:
        return any(norm in src for src in source_norms)
    if len(norm) >= _MIN_KEYWORD_OVERLAP_CHARS:
        return any(norm in src for src in source_norms)
    return False


def sanitize_extracted_style(
    raw: Mapping[str, Any],
    *,
    source_examples: Sequence[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    """对冷启动 LLM 提炼结果执行确定性清洗，返回 (安全草稿, 裁剪/剔除告警列表)。"""
    warnings: list[str] = []
    source_norms = tuple(
        norm for norm in (_normalize_overlap_text(item) for item in source_examples) if norm
    )

    level = str(raw.get("detail_level") or "").strip()
    if level not in DETAIL_LEVELS:
        warnings.append(f"详略偏好「{level or '空'}」无效，已回退为标准（standard）")
        level = "standard"

    raw_sections = raw.get("sections")
    if not isinstance(raw_sections, Mapping):
        raw_sections = {}
        warnings.append("模型未返回有效四栏写法结构，已置空待人工补充")

    cleaned_sections: dict[str, str] = {}
    for key in SECTION_KEYS:
        label = SECTION_LABELS[key]
        limit = SECTION_LIMITS[key]
        text = _clean_text(raw_sections.get(key, ""))
        if not text:
            cleaned_sections[key] = ""
            continue
        if _section_copies_source_example(text, source_norms):
            warnings.append(f"{label}疑似直接复制样稿原文片段，已自动清空，请改写为通用科室写法")
            cleaned_sections[key] = ""
            continue
        if _MEASUREMENT_RE.search(text):
            warnings.append(f"{label}含具体测量数值与单位，已自动清空")
            cleaned_sections[key] = ""
            continue
        if _DRUG_DOSE_RE.search(text):
            warnings.append(f"{label}含具体药量或给药频次，已自动清空")
            cleaned_sections[key] = ""
            continue
        if _ANTI_NORM_RE.search(text):
            warnings.append(f"{label}含违背国家病历规范的指令，已自动清空")
            cleaned_sections[key] = ""
            continue
        if len(text) > limit:
            text = text[:limit].rstrip("，,、；; ")
            warnings.append(f"{label}超过 {limit} 字上限，已自动截断")
        cleaned_sections[key] = text

    raw_keywords = raw.get("focus_keywords")
    if not isinstance(raw_keywords, Sequence) or isinstance(raw_keywords, (str, bytes)):
        raw_keywords = []

    cleaned_keywords: list[str] = []
    seen_kw: set[str] = set()
    for item in raw_keywords:
        raw_word = _clean_text(item)
        if not raw_word:
            continue
        if _keyword_copies_source_example(raw_word, source_norms):
            warnings.append("已剔除疑似复制样稿原文片段的重点关注词")
            continue
        word, err = _validate_keyword(raw_word)
        if err:
            warnings.append(f"已剔除重点词：{err}")
            continue
        if word:
            norm = word.lower()
            if norm not in seen_kw:
                seen_kw.add(norm)
                cleaned_keywords.append(word)
    if len(cleaned_keywords) > MAX_FOCUS_KEYWORDS:
        dropped = len(cleaned_keywords) - MAX_FOCUS_KEYWORDS
        cleaned_keywords = cleaned_keywords[:MAX_FOCUS_KEYWORDS]
        warnings.append(f"重点关注词超出 {MAX_FOCUS_KEYWORDS} 个上限，已截断尾部 {dropped} 个")

    return (
        {
            "detail_level": level,
            "sections": cleaned_sections,
            "focus_keywords": cleaned_keywords,
        },
        warnings,
    )
