"""审核按需取证。普通引用只查截止快照，回放对照单独读取，绝不回填快照。"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime

from ..bundles.current_view import load_current_documents
from ..case_material_snapshot import source_binding
from ..clinical_source_contract import KEYS
from . import anomalies, rules
from .context import CaseContext, selection_token, source_outdated
from .length import blocks
from .snapshot import _inventory, parse_time
from .sources import read_scope
from .validation import locate_quote, structured_evidence


def _is_legacy_row(row: Mapping) -> bool:
    content = row.get("content_json")
    return not isinstance(content, Mapping) or content.get("schema_version") != "mdt-v3"


def same_scope(row, ctx):
    snap = ctx.snapshot
    inputs = row.get("inputs_json")
    anchor = dict(anchor_type=row.get("anchor_type"), anchor_record_id=row.get("anchor_record_id"))
    selected = anchor if any(anchor.values()) else None
    return (
        isinstance(inputs, dict)
        and all(row.get(k) and row[k] == inputs.get(k) for k in KEYS)
        and row.get("source_binding") == ctx.sources.binding_key
        and row.get("source_content_hash") == inputs.get("source_content_hash")
        and not source_outdated(ctx, row.get("source_content_hash"), legacy_ok=_is_legacy_row(row))
        and selection_token(row.get("source_id"), ctx.sources.binding_key, inputs)
        == inputs.get("source_token")
        == ctx.prepared.source_token
        and row.get("mode") == snap.mode == inputs.get("mode")
        and parse_time(row.get("cutoff_time")) == snap.cutoff_time == parse_time(inputs.get("cutoff_time"))
        and selected == snap.anchor == inputs.get("anchor")
    )


def _source_key(scope_salt: str, kind: str, ident: str) -> str:
    if not ident:
        return ""
    digest = hashlib.sha256(f"{scope_salt}\x00{kind}\x00{ident}".encode("utf-8")).hexdigest()[:16]
    return f"{kind}:{digest}"


def _item(key, source="", time=None, quote="", before="", after="", *, source_key: str = ""):
    available = bool(quote)
    payload = dict(
        fact_id=key,
        available=available,
        source=source,
        time=time.isoformat() if time else "",
        quote=quote,
        before=before,
        after=after,
    )
    if available and source_key:
        payload["source_key"] = source_key
    return payload


def _snippet(key, doc, span, *, scope_salt: str = ""):
    text = doc["content"]
    start, end = span
    title = doc.get("title") or ""
    source = title if re.search(r"[\u4e00-\u9fff]", title) else "病历文书"
    doc_ident = str(doc.get("document_id") or "").strip()
    return _item(
        key,
        source,
        doc["dt"],
        text[start:end],
        text[max(0, start - 60) : start],
        text[end : end + 60],
        source_key=_source_key(scope_salt, "doc", doc_ident),
    )


def _fact_doc_date_valid(fact: Mapping, doc: Mapping) -> bool:
    """校验事实记录日期与文书快照一致：允许合法回顾/相对时间事实，同时阻断篡改。"""
    doc_dt = doc.get("dt")
    if not isinstance(doc_dt, datetime):
        return False
    doc_day = doc_dt.date()
    doc_iso = doc_day.isoformat()

    raw_record_date = fact.get("record_date")
    if raw_record_date is not None and not isinstance(raw_record_date, str):
        return False
    record_date = str(raw_record_date or "").strip()

    raw_date = fact.get("date")
    if raw_date is not None and not isinstance(raw_date, str):
        return False

    if record_date:
        if record_date != doc_iso:
            return False
        event_date = str(raw_date or "").strip()
        if not event_date:
            return True
        try:
            parsed = date.fromisoformat(event_date)
        except ValueError:
            return False
        return parsed <= doc_day

    if raw_date is None:
        return True
    return raw_date.strip() == doc_iso


def _fact(key, fact, doc, *, scope_salt: str = ""):
    text = doc["content"]
    start, end, quote = fact.get("start"), fact.get("end"), fact.get("quote")
    if type(start) is not int or type(end) is not int or not isinstance(quote, str):
        return _item(key)
    span = locate_quote(text, quote, start_at=start)
    if span != (start, end) or not _fact_doc_date_valid(fact, doc):
        return _item(key)
    return _snippet(key, doc, span, scope_salt=scope_salt)


def _structured(key, ref, row, *, scope_salt: str = ""):
    if ref.startswith("L"):
        name = row.get("item_name") or row.get("item_code") or ""
        if str(row.get("specimen_status") or "").strip().lower() == "conflict":
            name = f"{name}[来源冲突（待核）]"
        else:
            specimen = str(row.get("specimen") or "").strip()
            if specimen and specimen not in name:
                name = f"{name}[{specimen}]"
            elif not specimen and re.search(r"培养|细菌|真菌|涂片|药敏|微生物", name):
                name = f"{name}[标本未注明]"
        fields = [name, row["value"], row.get("unit"), row.get("abnormal_indicator")]
        if row.get("reference_range"):
            fields.append("参考范围 " + row["reference_range"])
        source = "检验报告"
    elif ref.startswith("X"):
        fields = [row.get("exam_name"), row["conclusion"]]
        source = "检查报告"
    else:
        fields = [row.get(k) for k in ("drug_name", "dose", "unit", "frequency", "route")]
        source = "已停长期医嘱" if row.get("stopped_at") else "长期医嘱"
    stamp = row.get("stopped_at") or row.get("prescribed_datetime") or row.get("report_time")
    row_ident = f"{ref}:{row.get('record_id') or ''}:{row.get('item_id') or row.get('exam_id') or ''}"
    return _item(
        key,
        source,
        stamp,
        " ".join(v for v in fields if v),
        source_key=_source_key(scope_salt, "row", row_ident),
    )


def _rule_spans(key, text):
    # 与提名共用阴性、既往史、检测等排除条件，不把同篇里否认的词标亮。
    for pattern, history in zip(rules._PATTERNS[key], (True, False)):
        found = dict(rules._mentions(pattern, text, history=history))
        for hit in pattern.finditer(text):
            name = hit[0].upper()
            if found.get(name) == text[max(0, hit.start() - 30) : hit.start()]:
                yield hit.span()
                del found[name]


def _alert_spans(alert, doc):
    text = doc["content"]
    label, values = alert["item"], alert["values"]
    if values:
        index = list(anomalies._LABELS).index(label)
        for hit in anomalies._NOTE_VALUE.finditer(text):
            if hit[f"i{index}"] and hit["value"] in values:
                yield hit.span()
    elif label in anomalies._STATES:
        patterns = [(level, re.compile(rx)) for level, rx in anomalies._STATES[label]]
        state = anomalies._state(doc, patterns)
        if isinstance(state, tuple):
            for hit in re.finditer(re.escape(state[1]), text):
                yield hit.span()
    else:
        for hit in anomalies._QUAL.finditer(text):
            if hit[1].strip("（）()日") == label:
                yield hit.span()


def _matches_row(key, candidate, ref, row):
    if key.startswith("R"):
        text = row.get("drug_name") or row.get("conclusion")
        return text and any(_rule_spans(key, text))
    name = row.get("item_name") or row.get("item_code") or row.get("exam_name")
    if candidate["values"]:
        return (
            ref.startswith("L")
            and row["value"] in candidate["values"]
            and re.fullmatch(anomalies._LABELS[candidate["item"]], name, re.I)
        )
    return name == candidate["item"] and re.fullmatch(
        anomalies._RESULT, row.get("value") or row.get("conclusion") or ""
    )


def _candidate_items(key, candidate, docs, rows, *, scope_salt: str = ""):
    for ident in candidate["document_ids"]:
        documents = docs.get(ident, ())
        matches = [(ref, row) for ref, row in rows.get(ident, ()) if _matches_row(key, candidate, ref, row)]
        if len(documents) + len(matches) != 1:
            yield _item(key)
        elif matches:
            yield _structured(key, *matches[0], scope_salt=scope_salt)
        else:
            doc = documents[0]
            spans = list(
                _rule_spans(key, doc["content"]) if key.startswith("R") else _alert_spans(candidate, doc)
            )
            if not spans or (key.startswith("A") and len(spans) != 1):
                yield _item(key)
            else:
                for span in spans:
                    yield _snippet(key, doc, span, scope_salt=scope_salt)
    for context in candidate.get("context", []):
        records = docs.get(context["document_id"], ())
        if len(records) == 1 and records[0]["dt"].isoformat() == context["time"]:
            span = locate_quote(records[0]["content"], context["text"])
            if span:
                yield _snippet(key, records[0], span, scope_salt=scope_salt)
                continue
        yield _item(key)


def _visible_doc_refs(content) -> dict[str, str]:
    """收集当前材料中明确展示的手术/会诊原始文书引用（Dxx/Cxx -> document_id）。"""
    mapping: dict[str, str] = {}
    for key in ("surgeries", "raw_consultations"):
        for item in content.get(key) or ():
            if isinstance(item, Mapping):
                doc_ref = str(item.get("doc_ref") or "").strip()
                doc_id = str(item.get("document_id") or "").strip()
                if doc_ref and doc_id and doc_ref.startswith(("D", "C")):
                    mapping[doc_ref] = doc_id
    return mapping


def _visible_ids(content):
    # 删除句块后，旧的抽取结果仍留在证据表，不能靠枚举编号读取；
    # 同时纳入当前页面合法展示的原始会诊卡与手术/操作记录所绑定引用。
    refs = set()
    for section, block in blocks(content):
        refs.update(ref for ref in block.get("fact_ids", []) if ref.startswith(("F", "L", "X", "O", "Q")))
        if section == "data_alerts":
            refs.add(block["alert"])
        elif section == "rule_hints":
            refs.add(block["rule"])
    for table in ("labs", "exams", "orders"):
        refs.update(record["fact_id"] for record in content[table])
    for list_key in ("raw_consultations", "surgeries"):
        for item in content.get(list_key) or ():
            if isinstance(item, Mapping):
                refs.update(
                    ref
                    for ref in (item.get("fact_ids") or ())
                    if isinstance(ref, str) and ref.startswith(("F", "L", "X", "O", "Q"))
                )
    refs.update(_visible_doc_refs(content).keys())
    return refs


def rule_details(row):
    """审核附栏只显示当时的用药时间线与排除理由，不传原始提名和来源编号。"""
    saved = row["evidence_json"]
    keys = {block["rule"] for block in row["content_json"]["rule_hints"]}
    result = []
    for group in ("rules", "rules_excluded"):
        for item in saved.get(group, []):
            if group == "rules" and item["rule_id"] not in keys:
                continue
            result.append(
                {
                    "rule_id": item["rule_id"],
                    "name": item["name"],
                    "excluded_reason": item.get("excluded_reason", ""),
                    "timeline": [
                        {key: step[key] for key in ("drug", "status", "last_seen")}
                        for step in item["timeline"]
                    ],
                }
            )
    return result


def resolve_evidence(row: Mapping, ctx: CaseContext, fact_ids: list[str]) -> list[dict]:
    """编号只在本版证据内有效。异常、用药规则按原始提名展开，不依赖模型是否完整引述。"""
    saved = row.get("evidence_json")
    if not same_scope(row, ctx) or not isinstance(saved, dict):
        return [_item(key) for key in fact_ids]
    try:
        visible = _visible_ids(row["content_json"])
        excluded = {item["rule_id"] for item in rule_details(row) if item["excluded_reason"]}
        visible.update(excluded)
    except (KeyError, AttributeError, TypeError):
        return [_item(key) for key in fact_ids]
    docs, rows, facts = defaultdict(list), defaultdict(list), defaultdict(list)
    cutoff = ctx.snapshot.cutoff_time
    for doc in ctx.snapshot.documents:
        if doc["dt"] < cutoff:
            for ident in (doc["document_id"], *doc.get("aliases", ())):
                docs[ident].append(doc)
    extracted = saved.get("facts")
    for fact in extracted if isinstance(extracted, list) else []:
        if isinstance(fact, dict) and isinstance(fact.get("fact_id"), str):
            facts[fact["fact_id"]].append(fact)
    structured = {}
    original = saved.get("structured")
    is_legacy = _is_legacy_row(row)
    _OPTIONAL_STRUCTURED_META = ("specimen", "specimen_status", "labtest_subject")
    for ref, record in structured_evidence(ctx.sources).items():
        encoded = {k: v.isoformat() if isinstance(v, datetime) else v for k, v in record.items()}
        saved_rec = original.get(ref) if isinstance(original, dict) else None
        matched = encoded == saved_rec
        if not matched and is_legacy and isinstance(saved_rec, dict):
            # 兼容升级前旧材料：旧快照的 structured 检验行尚未包含 specimen 等新增字段时按原有字段比对。
            stripped_live = {k: v for k, v in encoded.items() if k in saved_rec or k not in _OPTIONAL_STRUCTURED_META}
            matched = stripped_live == saved_rec
        if record["available_at"] < cutoff and matched:
            structured[ref] = record
            rows[record["record_id"]].append((ref, record))
    for record in ctx.sources.stopped_orders:
        if record["available_at"] < cutoff and record["stopped_at"] < cutoff:
            rows[record["record_id"]].append(("O", record))
    doc_refs = _visible_doc_refs(row["content_json"])
    questions = {
        f"Q{i:02d}": p["text"] for i, p in enumerate(row["inputs_json"].get("discussion_points", []), 1)
    }
    scope_salt = f"{row.get('material_id') or ''}:{row.get('source_content_hash') or ''}"
    result = []
    for key in fact_ids:
        if key not in visible:
            result.append(_item(key))
        elif key in structured:
            result.append(_structured(key, key, structured[key], scope_salt=scope_salt))
        elif key in doc_refs:
            matches = docs.get(doc_refs[key], ())
            if len(matches) == 1:
                doc = matches[0]
                title = doc.get("title") or ""
                source_title = title if re.search(r"[\u4e00-\u9fff]", title) else "原始病历文书"
                result.append(
                    _item(
                        key,
                        source_title,
                        doc["dt"],
                        quote=str(doc.get("content") or ""),
                        source_key=_source_key(scope_salt, "doc", str(doc.get("document_id") or "")),
                    )
                )
            else:
                result.append(_item(key))
        elif key in questions:
            result.append(
                _item(
                    key,
                    "医生确认的讨论点",
                    quote=questions[key],
                    source_key=_source_key(scope_salt, "q", key),
                )
            )
        elif key.startswith("F") and len(facts[key]) == 1:
            fact = facts[key][0]
            ident = fact.get("document_id")
            matches = docs.get(ident, ()) if isinstance(ident, str) else ()
            result.append(
                _fact(key, fact, matches[0], scope_salt=scope_salt) if len(matches) == 1 else _item(key)
            )
        elif key.startswith(("R", "A")):
            group, field = ("rules", "rule_id") if key.startswith("R") else ("anomalies", "alert_id")
            if key in excluded:
                group = "rules_excluded"
            matches = [c for c in ctx.nominations.get(group, []) if c[field] == key]
            if (
                len(matches) == 1
                and isinstance(saved.get(group), list)
                and saved[group].count(matches[0]) == 1
            ):
                result.extend(_candidate_items(key, matches[0], docs, rows, scope_salt=scope_salt))
            else:
                result.append(_item(key))
        else:
            result.append(_item(key))
    return result


def _anchor(row, ctx):
    if row.get("mode") != "replay" or row.get("anchor_type") != "consultation" or not same_scope(row, ctx):
        return None
    matches = [a for a in ctx.snapshot.anchors if a["anchor_record_id"] == row["anchor_record_id"]]
    if len(matches) == 1 and matches[0]["anchor_type"] == "consultation":
        return matches[0]
    return None


def can_replay_comparison(row: Mapping, ctx: CaseContext) -> bool:
    """详情仅返回可尝试加载的标识，此处不读取或解析原始意见。"""
    return _anchor(row, ctx) is not None


_OPINION = re.compile(r"会诊(?:医师|医生)?(?:意见|建议)\s*[:：]")
_END = re.compile(
    r"(?:会诊(?:意见)?(?:执行|落实)(?:情况|记录)?|执行情况|处理情况|本科处理|会诊医[师生]|签名|记录时间|会诊时间|会诊目的|申请目的)\s*[:：]"
)


def _opinion(raw):
    # 仅接受独立意见字段，或有明确标题的单个意见段。正文、申请和执行情况不能兜底。
    sections = [
        s
        for s in raw.get("sections") or []
        if isinstance(s, dict)
        and (
            s.get("section_label") in ("会诊意见", "会诊建议", "会诊医师意见")
            or s.get("source_field")
            in ("consultation_opinion", "consultation_suggestion", "consultation_advice")
        )
    ]
    body = raw.get("content") or ""
    if not isinstance(body, str):
        return ""
    headings = list(_OPINION.finditer(body))
    if len(sections) > 1 or len(headings) > 1:
        return ""
    if headings:
        heading = headings[0]
        if heading.start() and body[heading.start() - 1] not in "。；;!?！？ \t\n\r":
            return ""
        text = body[heading.end() :]
        parts = _END.split(text, maxsplit=1)
        opinion = parts[0].strip()
        # 无独立分段或结束栏时，不把后续无标题的多句记录一并当成会诊意见。
        if not sections and len(parts) == 1 and re.search(r"[。！？!?]\s*\S", opinion):
            return ""
    else:
        opinion = ""
    if sections:
        text = sections[0].get("text")
        if not isinstance(text, str) or (headings and opinion != text.strip()):
            return ""
        opinion = text.strip()
        if _END.search(opinion):
            return ""
    # 未识别的分栏、多段混排或再次出现意见标题时拒绝拼接。
    if re.search(r"[\r\n]|[^\d][:：]|我科(?:已|拟)|已遵|本科室|出院诊断|会诊执行|执行情况|会诊申请", opinion):
        return ""
    return opinion


def replay_comparison(row: Mapping, ctx: CaseContext) -> dict:
    """只按原会诊锚点定向返回对照，不按截止时间、申请编号或最近一次会诊猜测。"""
    anchor = _anchor(row, ctx)
    if not anchor:
        return {}
    case = {k: row[k] for k in KEYS}
    identity = tuple(case.values())
    if source_binding(identity) != row["source_binding"]:
        return {}
    with read_scope(identity):
        documents = load_current_documents(**case, require_case_keys=True)["documents"]
    if source_binding(identity) != row["source_binding"]:
        return {}
    snap = ctx.snapshot
    records, anchors = _inventory(documents, snap.admission_time, snap.discharge_time, set())
    matches = [doc for doc in records if doc.doc_id == anchor["anchor_record_id"]]
    if len(matches) != 1 or anchor not in anchors:
        return {}
    doc = matches[0]
    if doc.kind not in ("consultation", "consultation_record") or doc.raw.get("projection_incomplete"):
        return {}
    if any(k in doc.raw and doc.raw[k] != value for k, value in case.items()):
        return {}
    text = _opinion(doc.raw)
    if not text:
        return {}
    return {
        "source": anchor.get("department") or "会诊记录",
        "time": anchor["record_time"].isoformat(),
        "text": text,
    }
