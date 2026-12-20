"""MDT 确定性完整性校验（MDT-SIMPLIFY-03）。

职责边界：
1. 只执行纯确定性系统完整性检查：内部编号清洗、引文原位定位、结构化快照一致性、
   引用 ID 真实存在及同病例归属校验。
2. 不再对自然语言正文做否定词、数值区间、单位、日期或药物状态的语义正则猜测，
   不再计算红黄绿灯状态或逐句签署阻断。
3. 保留输入级 `has_directive` 仅用于讨论题面与建议输入边界（避免医生误将医嘱当作讨论问题提交）。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import re

from .length import blocks
from .snapshot import parse_time

_QUOTES = str.maketrans({**dict.fromkeys("“”„「」『』＂", '"'), **dict.fromkeys("‘’＇", "'")})
_INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad\u034f]")
_NEGATIVE_PREFIX = re.compile(
    r"(?:未|无|不|否认|不支持|已排除)(?:再|曾|见|发现|出现|诉|自诉|明显|提示|伴有?|任何|予|使用|服用|接受|记录|有)*$"
)
_COORDINATE_TAG = re.compile(
    r"[\[【（(]\s*(?:规则编号|规则坐标|rule_id|rule_code|rule_key)\s*[:：=]\s*[A-Za-z0-9_.:/-]+\s*[\]】）)]",
    re.I,
)
_QUESTION_BEFORE_CUE = re.compile(r"(?:是否|能否|可否|有无|需否|应否|宜否|需不需要|要不要)[^，,；;。！？?？\n]{0,6}$")
_QUESTION_MID = re.compile(r"是否|能否|可否|有无|需否|应否|宜否|需不需要|要不要")
_EVAL_MID = re.compile(r"评估|讨论|核对|核实|明确|完善检查|复查")
_AFTER_CLAUSE = re.compile(r"(?:后|再|并|然后|随后|即|立即|尽快)")
_DIRECTIVE_CUE = r"(?:建议|应当|应予|请予|(?<![反相适效对回响供])应|务必|必须|需立即|请立即|立即|推荐|宜|可考虑)"
_ACTION_VERB = (
    r"(?:换用|换成|改用|改为|使用|给予|加用|停用|停药|停服|用药|给药|调整|减量|加量|"
    r"口服|静滴|静注|服用|注射|泵入|实施|切除术)"
)
_TOPIC_NOUN = r"(?:抗感染|抗凝|治疗|手术)"
_DIRECTIVE_VERB = rf"(?:{_ACTION_VERB}|{_TOPIC_NOUN})"
_DIRECTIVE = re.compile(
    r"应立即"
    rf"|(?P<cue>{_DIRECTIVE_CUE})[:：,，、\-—]*(?P<mid>[^，,。；;！？?？\n]{{0,20}}?)(?P<verb>{_DIRECTIVE_VERB})"
    rf"|(?P<cue2>{_DIRECTIVE_CUE})[:：,，、\-—]*(?P<mid2>[^，,。；;！？?？\n]{{0,16}}?)行[^，,。；;！？?？\n]{{0,8}}(?:手术|治疗|切除术|穿刺|置管|引流|干预)"
)

_REF_ID = r"(?:LT|XT|PC|DX|[FXLOQ])\d{2,}(?![A-Za-z0-9_]|\.\d)"
_REF_LIST = rf"{_REF_ID}(?:(?:\s*[,，、;；]\s*|\s+){_REF_ID})*"
_REF_LABEL = r"(?:(?:证据|引用|事实)(?:编号|ID)?|fact_ids?)\s*[:：=]?\s*"
_INTERNAL = re.compile(
    rf"(?:{_REF_LABEL})?[\[【（(]\s*(?:{_REF_LABEL})?{_REF_LIST}\s*[\]】）)]"
    rf"|{_REF_LABEL}{_REF_LIST}"
    rf"|(?:引文见|证据见|来源见)\s*{_REF_LIST}[。.]?"
    rf"|(?P<keep>记录见|原文见|文书见|详见|参见)\s*{_REF_LIST}"
)
_CODE_LABEL = re.compile(r"(?:编码|代码|ICD(?:-?\d+)?)\s*[:：=]?\s*$", re.I)
_DIAGNOSIS_BEFORE_CODE = re.compile(r"(?:诊断|确诊|拟诊|疑诊|病名)[^。；;！？\n]*$")
_PAREN_CODE = re.compile(r"[（(]\s*[FXLOQ]\d{2}\s*[）)]")
_NO_RECORD = re.compile(r"^(?:病历未见|未见记录|病历未见相关记录)[。.]?$")

_ROW_FIELDS = {
    "L": ("item_code", "item_name", "value", "unit", "abnormal_indicator", "reference_range"),
    "X": ("exam_name", "conclusion"),
    "O": ("drug_name", "dose", "unit", "frequency", "route"),
}
_TIME_FIELDS = ("report_time", "prescribed_datetime", "available_at")
_ROW_IDENTITY_FIELDS = {
    "L": ("source_table", "item_id", "item_no", "item_code", "item_name"),
    "X": ("source_table", "exam_id", "pathology_id", "exam_name"),
    "O": ("source_table", "drug_name"),
}
_FORGED_FIELDS = (
    "provenance",
    "origin_provenance",
    "review_status",
    "approved_revision",
    "approved_by",
    "verification_status",
    "verification_issues",
    "verification_notes",
)


def _normalized(value: str) -> str:
    return "".join(value.split()).translate(_QUOTES)


def clean_text(text: str) -> str:
    """只清除内部证据编号，不改变临床数字、引号、原文措辞。"""

    def remove_citation(match):
        if keep := match.group("keep"):
            return keep
        prefix = text[max(0, match.start() - 24) : match.start()]
        if _CODE_LABEL.search(prefix) or (
            _PAREN_CODE.fullmatch(match[0])
            and not prefix.rstrip().endswith(("）", ")"))
            and _DIAGNOSIS_BEFORE_CODE.search(prefix)
        ):
            return match[0]
        return ""

    return _INTERNAL.sub(remove_citation, text).strip()


def has_directive(text: str) -> bool:
    """讨论题面与建议输入边界检查，区分直接治疗指令与中性临床提问。"""
    stripped = _INVISIBLE.sub("", text or "")
    compact = _normalized(clean_text(_COORDINATE_TAG.sub("", stripped)))
    for match in _DIRECTIVE.finditer(compact):
        prefix = compact[max(0, match.start() - 12) : match.start()]
        if _QUESTION_BEFORE_CUE.search(prefix):
            continue
        if match[0] == "应立即":
            return True
        mid = match.group("mid") or match.group("mid2") or ""
        if _QUESTION_MID.search(mid):
            continue
        verb = match.group("verb") or ""
        if verb and re.fullmatch(_TOPIC_NOUN, verb) and _EVAL_MID.search(mid) and not _AFTER_CLAUSE.search(mid):
            continue
        return True
    return False


def locate_quote(content: str, quote: str, *, start_at: int = 0) -> tuple[int, int] | None:
    """按整篇原文定位连续引文，返回原文字符的左闭右开区间。不能截去否定或部分数字。"""
    if (
        not content
        or not quote
        or len(quote) > 80
        or type(start_at) is not int
        or not 0 <= start_at < len(content)
    ):
        return None
    target = _normalized(quote)
    if not re.search(r"\w", target) or "…" in target or "..." in target:
        return None
    body = _normalized(content)
    start = body.find(target, len(_normalized(content[:start_at])))
    if start < 0:
        return None
    stop = start + len(target)
    prefix = body[max(0, start - 24) : start]
    suffix = body[stop : stop + 3]
    if _NEGATIVE_PREFIX.search(prefix) or re.search(r"(?:否认|未见|未诉|无)[^。；，\n]{1,16}、$", prefix):
        return None
    if target[0].isdigit() and re.search(r"(?:\d\.?|[<>≤≥+\-])$", prefix):
        return None
    if target[-1].isdigit() and re.match(r"\.?\d", suffix):
        return None
    if target[-1].isdigit() and re.match(r"[%％℃]|[a-zA-Zμµ]", suffix):
        return None
    positions = (i for i, c in enumerate(content) if not c.isspace())
    first = None
    for ordinal, index in enumerate(positions):
        if ordinal == start:
            first = index
        if ordinal == stop - 1:
            return (first, index + 1) if first is not None and index + 1 - first <= 80 else None
    return None


def structured_evidence(sources) -> dict[str, dict]:
    """与成稿提示共享同一索引。同一报告内各行独立，不把整张表作为证据。"""
    return {
        f"{prefix}{i:02d}": row
        for prefix, rows in (("L", sources.labs), ("X", sources.exams), ("O", sources.orders))
        for i, row in enumerate(rows, 1)
    }


def _same_timestamp(saved_val, current_val) -> bool:
    saved_dt = parse_time(saved_val)
    current_dt = parse_time(current_val)
    if saved_dt is not None and current_dt is not None:
        return saved_dt == current_dt
    return str(saved_val).strip() == str(current_val or "").strip()


def _row_consistent(saved_row: dict, current_row: dict, prefix: str) -> bool:
    for field in _ROW_FIELDS.get(prefix, ()):
        if field in saved_row and saved_row.get(field) not in (None, ""):
            if str(saved_row.get(field)).strip() != str(current_row.get(field) or "").strip():
                return False
    for tf in _TIME_FIELDS:
        if tf in saved_row and saved_row.get(tf) not in (None, ""):
            if not _same_timestamp(saved_row.get(tf), current_row.get(tf)):
                return False
    return True


def _match_current_row(saved_row: dict, candidates: list[dict], prefix: str) -> dict | None:
    """按来源、报告号与稳定项目行键唯一解析当前行；缺失关键键、删除或存在重复歧义均返回 None。"""
    if not candidates:
        return None
    identity_fields = _ROW_IDENTITY_FIELDS.get(prefix, ())
    matched = candidates
    for field in identity_fields:
        val = str(saved_row.get(field) or "").strip()
        if val:
            matched = [row for row in matched if str(row.get(field) or "").strip() == val]
    if len(matched) != 1:
        return None
    candidate = matched[0]
    return candidate if _row_consistent(saved_row, candidate, prefix) else None


def _index_current_rows(sources) -> dict[tuple[str, str], list[dict]]:
    grouped: dict[tuple[str, str], list[dict]] = {}
    if sources is None:
        return grouped
    for prefix, rows in (("L", sources.labs), ("X", sources.exams), ("O", sources.orders)):
        for row in rows:
            rid = str(row.get("record_id") or "").strip()
            if rid:
                grouped.setdefault((prefix, rid), []).append(row)
    return grouped


def resolve_structured_evidence(
    sources,
    *,
    saved_structured: dict[str, dict] | None = None,
    saved_tables: dict[str, list[dict]] | None = None,
) -> dict[str, dict | None]:
    """按签署时固化的稳定行键解析结构化引用；历史复核缺少映射或行键失联时不按当前顺序重绑。"""
    current_by_rid = _index_current_rows(sources)
    historical = saved_structured is not None or saved_tables is not None

    if isinstance(saved_structured, dict) and saved_structured:
        resolved: dict[str, dict | None] = {}
        for key, saved_row in saved_structured.items():
            if not isinstance(saved_row, dict) or not key or key[0] not in _ROW_FIELDS:
                resolved[key] = None
                continue
            prefix = key[0]
            if sources is None:
                resolved[key] = saved_row
                continue
            rid = str(saved_row.get("record_id") or "").strip()
            if not rid:
                resolved[key] = None
                continue
            resolved[key] = _match_current_row(saved_row, current_by_rid.get((prefix, rid), []), prefix)
        return resolved

    if isinstance(saved_tables, dict) and any(saved_tables.get(k) for k in ("labs", "exams", "orders")):
        resolved = {}
        for prefix, name in (("L", "labs"), ("X", "exams"), ("O", "orders")):
            for i, saved_row in enumerate(saved_tables.get(name) or [], 1):
                if not isinstance(saved_row, dict):
                    continue
                key = str(saved_row.get("fact_id") or f"{prefix}{i:02d}")
                if sources is None:
                    resolved[key] = saved_row
                    continue
                rid = str(saved_row.get("record_id") or "").strip()
                if not rid:
                    resolved[key] = None
                    continue
                resolved[key] = _match_current_row(saved_row, current_by_rid.get((prefix, rid), []), prefix)
        return resolved

    if historical or sources is None:
        return {}
    return structured_evidence(sources)


@dataclass(frozen=True)
class _Reference:
    original: str
    source_ids: tuple[str, ...] = ()
    row: dict | None = None
    available_at: datetime | None = None
    kind: str = "fact"
    span: tuple[int, int] | None = None
    date: str = ""
    record_date: str = ""
    relative_time: str = ""
    category: str = ""
    fact_id: str = ""


def resolve_references(
    snapshot,
    sources,
    facts,
    discussion_points=None,
    *,
    saved_structured: dict[str, dict] | None = None,
    saved_tables: dict[str, list[dict]] | None = None,
) -> dict[str, _Reference | None]:
    """统一引用解析入口。文书编号冲突或快照行失联时不猜测归属。"""
    docs = {}
    for doc in snapshot.documents:
        for key in (doc["document_id"], *doc.get("aliases", ())):
            docs[key] = None if key in docs else doc
    refs: dict[str, _Reference | None] = {}
    table_kinds = {"L": "labs", "X": "exams", "O": "orders"}
    for key, row in resolve_structured_evidence(
        sources, saved_structured=saved_structured, saved_tables=saved_tables
    ).items():
        if row is None:
            refs[key] = None
            continue
        if key.startswith("L"):
            spec = (
                "来源冲突（待核）"
                if str(row.get("specimen_status") or "").strip().lower() == "conflict"
                else str(row.get("specimen") or "").strip()
            )
            name = row.get("item_name") or row.get("item_code") or ""
            label = f"{name}[{spec}]" if spec and spec not in name else name
            text = f"{label} {row.get('value', '')} {row.get('unit', '')}".strip()
        elif key.startswith("O"):
            text = f"{row.get('drug_name', '')} {row.get('dose', '')} {row.get('unit', '')}".strip()
        else:
            text = str(row.get("conclusion") or "")
        rid = row.get("record_id") or key
        refs[key] = _Reference(
            text,
            (str(rid),),
            row,
            kind=table_kinds.get(key[0], "structured"),
            fact_id=key,
        )
    for i, point in enumerate(discussion_points or [], 1):
        refs[f"Q{i:02d}"] = _Reference(point["text"], kind="question")
    for fact in facts or []:
        key = fact.get("fact_id")
        if not key or key in refs:
            refs[key] = None
            continue
        refs[key] = None
        doc = docs.get(fact.get("document_id"))
        quote = fact.get("quote")
        if not doc or not isinstance(quote, str):
            continue
        span = locate_quote(doc["content"], quote, start_at=fact.get("start", 0))
        if span is None or (fact.get("start", span[0]), fact.get("end", span[1])) != span:
            continue
        refs[key] = _Reference(
            doc["content"][slice(*span)],
            (doc["document_id"], *doc.get("aliases", ())),
            available_at=doc.get("dt"),
            kind="fact",
            span=span,
            date=str(fact.get("date") or ""),
            record_date=str(fact.get("record_date") or ""),
            relative_time=str(fact.get("relative_time") or ""),
            category=str(fact.get("category") or ""),
            fact_id=key,
        )
    return refs


def validate_draft(
    draft: dict,
    *,
    snapshot,
    sources,
    facts,
    nominations=None,
    discussion_points=None,
    structured_block_ids: set[str] | None = None,
) -> dict:
    """确定性系统完整性校验：清洗内部编号、校验引用真实存在与同病例归属，不生成红黄灯或逐句审核状态。"""
    del nominations
    result = deepcopy(draft)
    refs = resolve_references(snapshot, sources, facts, discussion_points)
    invalid_ref_blocks = 0
    missing_ref_blocks = 0

    for section, block in blocks(result):
        if section == "mdt_opinion":
            continue
        for forged in _FORGED_FIELDS:
            block.pop(forged, None)
        text = clean_text(str(block.get("text") or ""))
        block["text"] = text
        raw_ids = [str(k).strip() for k in (block.get("fact_ids") or []) if isinstance(k, str) and str(k).strip()]
        valid_ids = [k for k in raw_ids if refs.get(k) is not None]
        if len(valid_ids) != len(raw_ids):
            invalid_ref_blocks += 1
        elif not valid_ids and not _NO_RECORD.fullmatch(text):
            missing_ref_blocks += 1
        # 仅保留当前病例内已核实存在的原始引用编号，绝不伪造或借用跨病例编号。
        block["fact_ids"] = list(dict.fromkeys(valid_ids))
        # 严禁仅凭 fact_ids 全部指向结构化表且 inferred=False 就将 AI 自由归纳升级为 structured；
        # 只有确实由程序结构化直出模板构造的句块才可标记为 structured。
        all_structured = bool(valid_ids) and all(refs[k].row is not None for k in valid_ids)
        explicitly_projected = (
            (structured_block_ids is not None and block.get("block_id") in structured_block_ids)
            or block.get("provenance") == "structured"
        )
        block["provenance"] = (
            "structured" if (explicitly_projected and all_structured and not block.get("inferred")) else "ai_summary"
        )
        # 新生成材料退出旧逐句审核状态机，不自动写入 approved / pending_review / hard_conflict。
        block["verification_status"] = ""
        block["verification_issues"] = []
        block["verification_notes"] = []

    warnings = list(result.get("warnings") or [])
    if invalid_ref_blocks:
        msg = f"系统完整性提示：有 {invalid_ref_blocks} 处生成引用无法在当前病例原始快照中定位，已剔除无效引用，请结合原始临床资料核对。"
        if msg not in warnings:
            warnings.append(msg)
    if missing_ref_blocks:
        msg = f"系统完整性提示：有 {missing_ref_blocks} 处 AI 归纳未关联原始引用，请结合原始临床资料核对。"
        if msg not in warnings:
            warnings.append(msg)
    result["warnings"] = warnings
    return result
