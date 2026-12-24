"""已授权病例的 MDT 时点投影。只消费传入的记录，不查询数据源或模型。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

from ..patient_panorama_service import (
    _classify_category,
    _extract_doc_content,
    _extract_doc_type,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_CLOCK = r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?"
_MDT = re.compile(r"MDT|多学科|联合会诊|全院会诊", re.I)
_ADDENDUM = re.compile(r"(?:修\s*正|补\s*充|出\s*院)\s*诊\s*断")
_ADDENDUM_CLOCK = re.compile(
    rf"[\s：:（(【\[]*(?:(?:书写时间|记录时间|补写时间)[：: ]*)?({_CLOCK})(?![\d:+-])"
)
_PCT = re.compile(r"(?<![a-zA-Z])PCT(?=\s*[:：=]?\s*[<>≤≥]?\s*\d+(?:\.\d+)?\s*[%％])", re.I)
_INTENSIVE = re.compile(
    r"first_course|senior_course|summary_record|operation|procedure|crisis|attention_report|"
    r"首次病程|查房|操作记录|阶段小结|危急值|疑难病例讨论"
)
_RETELLING = re.compile(r"会诊|MDT|多学科讨论|术前讨论|疑难(?:病例)?讨论", re.I)
_CONSULT_INTENT = re.compile(
    r"\s*(?:(?:患者)?(?:新发|突发|自诉|主诉|诉)[\u4e00-\u9fff]{1,20}[。；;\n]\s*)?拟请会诊[。；;]?\s*"
)
_ANSWER_SIGNAL = re.compile(r"意见|建议|结论|讨论|指示|答复|回复|决定|同意|转述|方案|专家|多学科|判断|诊断")
_NON_NARRATIVE = {
    "diagnosis",
    "mr",
    "medical_record_frontpage",
    "inpat_registration",
    "medical_insurance_settlement",
    "medical_insurance_settlement_cost",
    "lab_report",
}
_TIME_GAP = "部分文书缺少可靠的记录或可见时间，未纳入材料。"
_ADDENDUM_GAP = "部分补写内容无法确认当时可见，未纳入材料。"
_MERGED_DIAGNOSES = {
    "admission_record_diagnosis",
    "first_course_record_diagnosis",
    "discharge_record_diagnosis",
}


@dataclass(frozen=True)
class Snapshot:
    anchors: list[dict]
    default_anchor_record_id: str | None
    default_mode: str
    mode: str
    anchor: dict | None
    cutoff_time: datetime
    admission_time: datetime
    discharge_time: datetime | None
    documents: list[dict]
    warnings: list[str]


def parse_time(value: object, *, naive_tz: tzinfo = _SHANGHAI) -> datetime | None:
    """拒绝纯日期、含糊文本和非法时间，保留显式时区所表示的瞬间。"""
    try:
        if isinstance(value, str) and re.fullmatch(_CLOCK, value.strip()):
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=naive_tz)
        return value.astimezone(_SHANGHAI)
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class _Document:
    dt: datetime
    available_at: datetime
    doc_id: str
    kind: str
    title: str
    category: str
    raw: dict


_SURGICAL_DOC_KINDS = frozenset(
    {
        "surgery_record",
        "operation_record",
        "postsurg_firstcourse_record",
    }
)
_POST_DISCHARGE_ARCHIVE_WARNING = (
    "部分截点前已提交的手术/操作记录存在出院后归档修订时间，已按提交时间纳入并过滤晚补内容，请核对原文。"
)


def _is_surgical_doc(kind: str, title: str, category: str) -> bool:
    if kind in _SURGICAL_DOC_KINDS:
        return True
    if any(ex in kind for ex in ("safecheck", "inventory", "anesthesia", "consent", "nursing")):
        return False
    return (
        category == "surgery"
        or any(k in title for k in ("手术记录", "操作记录", "术后首次病程"))
    )


def _first(row: dict, *keys: str) -> object:
    return next((row[key] for key in keys if row.get(key) not in ("", None)), None)


def _anchor_type(kind: str, title: str) -> str | None:
    if kind in ("presurg_discussion", "diffcase_discussion_record", "diffcase_discussion"):
        return kind.removesuffix("_record")
    if kind in ("consultation", "consultation_record"):
        return "consultation"
    if kind == "unknown" or kind == title:
        if "术前讨论" in title:
            return "presurg_discussion"
        if "疑难病例讨论" in title:
            return "diffcase_discussion"
        if "会诊记录" in title:
            return "consultation"
    return None


def _available_at(
    row: dict,
    recorded: datetime | None,
    *,
    discharge: datetime | None = None,
    surgical: bool = False,
    warnings: set[str] | None = None,
) -> datetime | None:
    """区分临床事件发生时间与截止时点可见性；住院期间的晚改仍严守截点，不泄露未来内容。"""
    strict_latest = recorded
    submit_latest: datetime | None = None
    mod_latest: datetime | None = None
    strict_keys = ("available_at", "submit_time", "submit_datetime")
    mod_keys = ("modified_time", "last_modified_time", "last_modified_datetime")
    # current_view 顶层未保留所有时钟，必须同时检查已选中版本的源时间。
    primary = (row.get("primary_material") or {}).get("times") or {}
    for source in (row, primary, row.get("daily_material") or {}):
        for key in strict_keys:
            if source.get(key) not in (None, ""):
                moment = parse_time(source[key])
                if moment is None:
                    return None
                strict_latest = max(strict_latest, moment) if strict_latest else moment
                if key in ("submit_time", "submit_datetime"):
                    submit_latest = max(submit_latest, moment) if submit_latest else moment
        for key in mod_keys:
            if source.get(key) not in (None, ""):
                moment = parse_time(source[key])
                if moment is None:
                    return None
                mod_latest = max(mod_latest, moment) if mod_latest else moment
    # 截点前已正式提交的手术/操作文书在出院后因质控或病案归档更新 last_modified_datetime 时，
    # 不得仅凭出院后归档修改时间把住院期间已存在的手术记录整条丢弃；正文仍经 _visible_text 过滤晚补诊断。
    if (
        surgical
        and recorded is not None
        and submit_latest is not None
        and strict_latest is not None
        and discharge is not None
        and strict_latest <= discharge
        and mod_latest is not None
        and mod_latest > discharge
    ):
        if warnings is not None:
            warnings.add(_POST_DISCHARGE_ARCHIVE_WARNING)
        return strict_latest
    if mod_latest is not None:
        return max(strict_latest, mod_latest) if strict_latest else mod_latest
    return strict_latest


def _inventory(
    documents: list[dict],
    start: datetime,
    end: datetime,
    warnings: set[str],
    *,
    discharge: datetime | None = None,
) -> tuple[list[_Document], list[dict]]:
    rows, anchors = [], []
    for raw in documents:
        kind = str(raw.get("doc_type") or _extract_doc_type(raw))
        if raw.get("material_selected") is False or raw.get("material_rule_usable") is False:
            continue
        uncertain = (raw.get("primary_material_scope") or {}).get("uncertain_fields") or []
        if set(uncertain) & {"record_time", "submit_time", "modified_time", "body"}:
            warnings.add("部分文书正文或时间存在来源冲突，未纳入材料。")
            continue
        if raw.get("group_key") in {"frontpage", "orders", "lab_results", "exam_results"}:
            continue
        # name 在 CDM 原始行中是患者姓名，不能作为文书标题兜底。
        title = str(_first(raw, "document_title", "title", "doc_name", "type_label") or kind).strip()
        category = _classify_category(kind, title)
        # 检验、检查、医嘱由结构化取材按自己的可见时间处理，病案首页不可还原历史。
        if kind in _NON_NARRATIVE or kind.startswith("mr_") or "order" in kind:
            continue
        if category == "exam_lab" and not _INTENSIVE.search(f"{kind} {title}"):
            continue
        # 规范视图会给缺号文书生成用于展示的索引，不能作为证据编号或锚点。
        source_id = _first(raw, "document_id", "source_document_id")
        if "document_id" not in raw:
            source_id = source_id or _first(raw, "id", "doc_id")
        doc_id = str(source_id or "").strip()
        if raw.get("projection_incomplete"):
            warnings.add("部分文书来源未完整返回，请核对原始资料。")
        if not doc_id:
            warnings.add("部分文书缺少可核实的来源编号，未纳入材料。")
            continue
        anchor_type = _anchor_type(kind, title)
        # 视图会将提交、排序时间回填到 record_time，这种记录不能作为锚点；
        # 临床手术叙事与术后首次病程若缺独立 record_time 但具备明确提交时间，可按提交时间作为记录时间；
        # 麻醉单/核查表/清点单等非临床叙事表不扩大 submit_datetime 回退范围。
        clock = _first(raw, "record_time", "record_datetime")
        if raw.get("record_time_source") not in (None, "", "source_record_time"):
            clock = None
        surgical = _is_surgical_doc(kind, title, category)
        if clock is None and not anchor_type:
            if surgical:
                clock = _first(raw, "document_time", "available_at", "submit_datetime", "submit_time")
            else:
                clock = _first(raw, "document_time", "available_at")
        recorded = parse_time(clock)
        available = _available_at(
            raw,
            recorded,
            discharge=discharge,
            surgical=surgical,
            warnings=warnings,
        )
        if recorded is None or available is None:
            warnings.add(_TIME_GAP)
            continue
        if not start <= recorded <= end:
            continue
        if anchor_type:
            dept = str(_first(raw, "department", "consultation_dept_name", "dept_name") or "").strip()
            anchors.append(
                {
                    "anchor_type": anchor_type,
                    "anchor_record_id": doc_id,
                    "record_time": recorded,
                    "department": dept,
                    "is_mdt": bool(_MDT.search(f"{title} {dept} {_extract_doc_content(raw)}")),
                }
            )
        if anchor_type == "consultation":
            category = "consultation"
        rows.append(_Document(recorded, available, doc_id, kind, title, category, raw))
    anchors.sort(key=lambda a: (a["record_time"], a["anchor_record_id"], a["anchor_type"]))
    return sorted(rows, key=lambda row: (row.dt, row.available_at, row.doc_id, row.kind)), anchors


def _selection(
    anchors: list[dict],
    mode: str | None,
    cutoff: datetime | None,
    anchor_type: str | None,
    anchor_id: str | None,
    discharge: datetime | None,
    now: datetime,
    *,
    historical: bool,
) -> tuple[str | None, str, str, dict | None, datetime | None, datetime]:
    consults = [a for a in anchors if a["anchor_type"] == "consultation"]
    default = max(
        consults, key=lambda a: (a["is_mdt"], a["record_time"], a["anchor_record_id"]), default=None
    )
    default_mode = "live" if discharge is None else "replay" if default else "post_discharge"
    default_id = default["anchor_record_id"] if default and discharge else None
    if mode is None:
        mode = default_mode
    has_anchor = anchor_type is not None or anchor_id is not None
    selected = anchor_time = None
    if mode == "live":
        # 已保存的实时稿只按原截止时间重取。新建仍须在院，所有截止时间仍校验住院区间。
        if has_anchor or (discharge is not None and not (historical and cutoff is not None)):
            raise ValueError("实时模式仅适用于在院病例，不能指定回放锚点。")
        cutoff = cutoff or now
    elif mode == "post_discharge":
        if not discharge or has_anchor or (cutoff and cutoff != discharge):
            raise ValueError("出院后复盘仅适用于已出院病例，截止时间固定为出院时间。")
        cutoff = discharge
    elif mode == "replay":
        if discharge is None:
            raise ValueError("回放模式仅适用于已出院病例。")
        if anchor_type == "manual":
            if anchor_id is not None or cutoff is None:
                raise ValueError("手动锚点须指定截止时间且不能指定记录。")
            anchor_time = cutoff
        else:
            if not has_anchor and default_id:
                anchor_type, anchor_id = "consultation", default_id
            matches = [
                a for a in anchors if (a["anchor_type"], a["anchor_record_id"]) == (anchor_type, anchor_id)
            ]
            if len(matches) != 1:
                raise ValueError("无法在本次住院中唯一确定回放锚点，请重新选择。")
            anchor_time = matches[0]["record_time"]
            cutoff = cutoff or anchor_time
            if cutoff > anchor_time:
                raise ValueError("回放截止时间不能晚于锚点时间。")
        selected = {"anchor_type": anchor_type, "anchor_record_id": anchor_id}
    else:
        raise ValueError("不支持的材料生成模式。")
    return default_id, default_mode, mode, selected, anchor_time, cutoff


def _visible_text(text: str, cutoff: datetime, warnings: set[str]) -> str:
    """逐段判断补诊。只认紧跟标题的时间，不借用病史日期或下一个标题的时间。"""
    headings = list(_ADDENDUM.finditer(text))
    if not headings:
        return text
    parts = [text[: headings[0].start()]]
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        match = _ADDENDUM_CLOCK.match(text, heading.end(), end)
        available = parse_time(match.group(1)) if match else None
        if available is None:
            warnings.add(_ADDENDUM_GAP)
        elif available < cutoff:
            parts.append(text[heading.start() : end])
    return "\n".join(parts).strip()


def _project_content(raw: dict, cutoff: datetime, warnings: set[str]) -> str:
    # 有独立分段时间时，不能再经拼装全文把同一段的晚补内容带回来。
    sections = raw.get("sections") or []
    # 展示层会将诊断子表拼在旧正文末尾，子表不能继承父文书时间。
    merged = [
        s
        for s in sections
        if isinstance(s, dict)
        and (s.get("section_key") in _MERGED_DIAGNOSES or s.get("source_field") in _MERGED_DIAGNOSES)
    ]
    flags = raw.get("data_quality_flags") or []
    if merged or any(f"merged:{kind}" in flags for kind in _MERGED_DIAGNOSES):
        warnings.add("文书中合并展示的诊断缺少独立可见时间，已排除。")
        base = str(raw.get("content") or "").strip()
        if not merged:
            return ""
        for section in reversed(merged):
            suffix = str(section.get("text") or "").strip()
            if not suffix or not (base == suffix or base.endswith("\n\n" + suffix)):
                return ""
            base = base[: -len(suffix)].rstrip()
        if not base:
            return ""
        raw = {**raw, "content": base}
        sections = [s for s in sections if s not in merged]
    structured = any(isinstance(s, dict) and ("available_at" in s or "record_time" in s) for s in sections)
    parts = []
    if not structured:
        base = _extract_doc_content({**raw, "text_preview": None, "sections": None})
        if base:
            parts.append(_visible_text(base, cutoff, warnings))
            sections = []
    for section in [*sections, *(raw.get("segments") or [])]:
        if not isinstance(section, dict):
            continue
        heading = str(_first(section, "heading", "title", "section_label") or "")
        text = str(_first(section, "content", "text") or "")
        timed = "available_at" in section or "record_time" in section
        if timed or _ADDENDUM.search(heading):
            available = _available_at(section, parse_time(section.get("record_time")))
            if available is None:
                warnings.add(_ADDENDUM_GAP)
                continue
            if available >= cutoff:
                continue
        body = _visible_text(text, cutoff, warnings)
        if body:
            parts.append(f"{heading}：{body}" if heading else body)
    return _PCT.sub("血小板压积", "\n".join(parts).strip())


def _possible_retelling(title: str, content: str) -> bool:
    if _RETELLING.search(title):
        return True
    if not _RETELLING.search(content):
        return False
    # 仅放行独立的末句意向，前面至多一句简短症状自述。其他上下文仍整篇隔离。
    return (
        _CONSULT_INTENT.fullmatch(content) is None
        or content.count("会诊") != 1
        or _ANSWER_SIGNAL.search(title + content) is not None
    )


def _project_documents(
    rows: list[_Document], cutoff: datetime, anchor_time: datetime | None, warnings: set[str]
) -> list[dict]:
    unique: dict[str, dict] = {}
    for doc in rows:
        if doc.available_at >= cutoff or doc.dt >= cutoff:
            continue
        if (
            anchor_time
            and (
                doc.dt >= anchor_time - timedelta(hours=24)
                or doc.available_at >= anchor_time - timedelta(hours=24)
            )
            and doc.category == "consultation"
        ):
            continue
        if doc.category == "discharge" and anchor_time:
            continue
        content = _project_content(doc.raw, cutoff, warnings)
        if not content:
            continue
        if (
            anchor_time
            and (doc.dt.date() == anchor_time.date() or doc.available_at.date() == anchor_time.date())
            and _possible_retelling(doc.title, content)
        ):
            warnings.add("同日文书可能转述本次会诊意见，已排除，需人工核对。")
            continue
        intensive = (
            doc.dt >= cutoff - timedelta(hours=72)
            or doc.category in {"admission", "consultation", "surgery", "rescue", "transfer", "discharge"}
            or _is_surgical_doc(doc.kind, doc.title, doc.category)
            or _INTENSIVE.search(f"{doc.kind} {doc.title}")
        )
        # 以完整可见正文作为键，避免模板相同、末段不同的记录被合并。
        consult_meta = {}
        if doc.category == "consultation":
            for status_key in ("reply_status", "consult_status"):
                val = str(doc.raw.get(status_key) or "").strip()
                if val:
                    consult_meta[status_key] = val[:32]
        if content in unique:
            kept = unique[content]
            if doc.doc_id != kept["document_id"] and doc.doc_id not in kept["aliases"]:
                kept["aliases"].append(doc.doc_id)
            if intensive:
                kept["tier"] = "intensive"
            for status_key, val in consult_meta.items():
                kept.setdefault(status_key, val)
        else:
            entry = {
                "document_id": doc.doc_id,
                "document_type": doc.kind,
                "title": doc.title,
                "category": doc.category,
                "dt": doc.dt,
                "content": content,
                "tier": "intensive" if intensive else "light",
                "aliases": [],
            }
            entry.update(consult_meta)
            unique[content] = entry
        if doc.raw.get("projection_incomplete"):
            unique[content]["projection_incomplete"] = True
    return list(unique.values())


def _fallback_registration_times(
    documents: list[dict],
    admission: datetime | None,
    end: object,
) -> tuple[datetime | None, object]:
    """当登记表缺少入院/出院时间时，仅从同次住院有效的入/出院记录回退精确时间戳。"""
    if admission is None:
        adm_candidates = []
        for raw in documents:
            if raw.get("material_selected") is False or raw.get("material_rule_usable") is False:
                continue
            kind = str(raw.get("doc_type") or _extract_doc_type(raw))
            if kind != "admission_record":
                continue
            dt = parse_time(_first(raw, "admission_datetime", "admission_time", "admitted_at"))
            if dt is not None:
                adm_candidates.append(dt)
        if adm_candidates:
            admission = min(adm_candidates)
    if end is None:
        dis_candidates = []
        for raw in documents:
            if raw.get("material_selected") is False or raw.get("material_rule_usable") is False:
                continue
            kind = str(raw.get("doc_type") or _extract_doc_type(raw))
            if kind != "discharge_record":
                continue
            raw_dis = _first(raw, "discharge_datetime", "discharge_time", "discharged_at")
            dt = parse_time(raw_dis)
            if dt is not None and (admission is None or dt >= admission):
                dis_candidates.append((dt, raw_dis))
        if dis_candidates:
            end = max(dis_candidates, key=lambda item: item[0])[1]
    return admission, end


def build_snapshot(
    documents: list[dict],
    registration: dict,
    *,
    now: datetime,
    mode: str | None = None,
    cutoff_time: datetime | None = None,
    anchor_type: str | None = None,
    anchor_record_id: str | None = None,
    historical: bool = False,
) -> Snapshot:
    """从已授权的同次住院记录构造不含原始文书引用的可见快照。"""
    clock = parse_time(now)
    admission = parse_time(
        _first(registration, "admission_datetime", "admission_time", "admitted_at", "admission_date")
    )
    end = _first(registration, "discharge_datetime", "discharge_time", "discharged_at", "discharge_date")
    if admission is None or end is None:
        admission, end = _fallback_registration_times(documents, admission, end)
    discharge = parse_time(end)
    cutoff = parse_time(cutoff_time)
    if not clock or not admission or admission > clock:
        raise ValueError("无法确认服务时间或准确入院时间。")
    if end is not None and (not discharge or not admission <= discharge <= clock):
        raise ValueError("出院时间缺失、不准确或不在有效范围内。")
    if cutoff_time is not None and not cutoff:
        raise ValueError("请指定准确的截止时间。")

    warnings: set[str] = set()
    rows, anchors = _inventory(documents, admission, discharge or clock, warnings, discharge=discharge)
    default_id, default_mode, mode, selected, anchor_time, cutoff = _selection(
        anchors, mode, cutoff, anchor_type, anchor_record_id, discharge, clock, historical=historical
    )
    if not admission <= cutoff <= (discharge or clock):
        raise ValueError("截止时间必须在本次住院期间且不能晚于服务时间。")
    projected = _project_documents(rows, cutoff, anchor_time, warnings)
    return Snapshot(
        anchors=anchors,
        default_anchor_record_id=default_id,
        default_mode=default_mode,
        mode=mode,
        anchor=selected,
        cutoff_time=cutoff,
        admission_time=admission,
        discharge_time=discharge,
        documents=projected,
        warnings=sorted(warnings),
    )
