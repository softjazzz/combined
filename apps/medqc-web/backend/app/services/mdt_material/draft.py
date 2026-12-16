"""把模型对象收敛成可审核句块。标识、来源、顺序和只读结果由服务端维护。"""

from __future__ import annotations

from datetime import date

from .extraction import checklist_department
from .length import COUNTS, blocks
from .validation import _NO_RECORD, clean_text, structured_evidence

# 不允许模型自由写入证据编号、校验状态、导出权限等系统字段。
_SECTIONS = {
    "summary": ("summary", ("text",)),
    "course": ("course", ("date", "event", "result")),
    "key_findings": ("kf", ("text",)),
    "diagnoses": ("dx", ("status", "name", "basis")),
    "treatment": ("tx", ("text",)),
    "prior_consults": ("pc", ("date", "dept", "advice", "implemented")),
    "extra_hints": ("eh", ("text", "reason")),
}
_DIRECT = {
    "L": (
        "labs",
        ("item_code", "item_name", "report_time", "value", "unit", "reference_range", "abnormal_indicator"),
    ),
    "O": ("orders", ("drug_name", "dose", "unit", "frequency", "route", "prescribed_datetime")),
    "X": ("exams", ("exam_name", "report_time", "conclusion")),
}


class DraftError(ValueError):
    """只允许固定错误码离开成稿层。"""


def clean(text: object) -> str:
    if not isinstance(text, str):
        return ""
    return clean_text(text)


def rows(raw: dict, key: str) -> list[dict]:
    result = raw.get(key, [])
    if not isinstance(result, list) or not all(isinstance(row, dict) for row in result):
        raise DraftError("invalid_section")
    return result


def sentence(row, key, fields=("text",)) -> dict:
    if isinstance(row, str):
        row = {"text": row}
    if not isinstance(row, dict):
        raise DraftError("invalid_block")
    if "text" not in fields and not any(
        clean(row.get(name)) for name in fields if name not in ("date", "status", "dept", "implemented")
    ):
        fields = ("text",)
    text = "，".join(filter(None, (clean(row.get(name)) for name in fields)))
    if not text:
        raise DraftError("empty_block")
    refs = row.get("fact_ids", [])
    if not isinstance(refs, list) or any(not isinstance(key, str) for key in refs):
        raise DraftError("invalid_references")
    return {
        "block_id": "b-" + key,
        "text": text,
        "inferred": row.get("inferred") is True,
        "fact_ids": list(dict.fromkeys(refs)),
    }


def _issues(raw: dict, inputs: dict) -> list[dict]:
    count = len(inputs["discussion_points"])
    issues = rows(raw, "issues")
    indexes = [item.get("point_index") for item in issues]
    if (
        not 1 <= count <= 5
        or not all(type(i) is int for i in indexes)
        or sorted(indexes) != list(range(1, count + 1))
    ):
        raise DraftError("discussion_mismatch")
    result = []
    for issue in sorted(issues, key=lambda i: i["point_index"]):
        index = issue["point_index"]
        evidence = rows(issue, "evidence")
        if not evidence:
            raise DraftError("missing_discussion_evidence")
        conflict = issue.get("conflict")
        if isinstance(conflict, str):
            conflict = {**issue, "text": conflict}
        asked = issue.get("ask_departments", [])
        if not isinstance(asked, list):
            raise DraftError("invalid_departments")
        result.append(
            {
                "point_index": index,
                "conflict": sentence(conflict, f"is-{index}-conflict"),
                "evidence": [sentence(row, f"is-{index}-{i}") for i, row in enumerate(evidence, 1)],
                "ask_departments": [d for d in inputs["departments"] if d in asked],
            }
        )
    return result


def _responses(raw: dict, candidates: list[dict], section: str, field: str, decision: str) -> list[dict]:
    items = rows(raw, section)
    expected = [r[field + "_id"] for r in candidates]
    if len(items) != len(expected) or any(i.get(field) not in expected for i in items):
        raise DraftError("nomination_mismatch")
    by_id = {r[field]: r for r in items}
    if len(by_id) != len(expected):
        raise DraftError("duplicate_nomination")
    result = []
    for i, key in enumerate(expected, 1):
        row = by_id[key]
        if type(row.get(decision)) is not bool or not clean(row.get("reason")) or not clean(row.get("text")):
            raise DraftError("unanswered_nomination")
        result.append(
            {**sentence(row, f"{field}-{i}", ("text", "reason")), field: key, decision: row[decision]}
        )
    return result


def is_placeholder(text: str, check: str | None = None) -> bool:
    plain = text.rstrip("。.")
    return not plain or plain == check or bool(_NO_RECORD.fullmatch(plain))


def add_focus(draft: dict, raw: dict, allowed: dict, *, missing_refs=None, focus_matches=None) -> None:
    """初稿和补写都只能使用命中该清单项的原始证据，不能借用无关事实填充。"""
    sections = {group["dept"]: group for group in draft["dept_focus"]}
    allowed_refs = missing_refs if missing_refs is not None else focus_matches
    for entry in rows(raw, "dept_focus"):
        dept = entry.get("dept")
        if not isinstance(dept, str):
            continue
        if dept not in sections:
            canonical = checklist_department(dept)
            matches = [d for d in sections if checklist_department(d) == canonical]
            if len(matches) != 1:
                continue
            dept = matches[0]
        section = sections[dept]
        items = section["items"]
        prefix = list(sections).index(dept) + 1
        for item in rows(entry, "items"):
            name = item.get("check")
            if name not in allowed.get(dept, []):
                continue
            previous = next((i for i in items if i["check"] == name), None)
            if previous and missing_refs is None:
                continue
            block = sentence(item, f"df-{prefix}-{len(items) + 1}")
            # 占位文字不作为结果，是否有证据由清单匹配决定。
            if is_placeholder(block["text"], name):
                continue
            if allowed_refs is not None:
                valid = allowed_refs.get((dept, name), ())
                if not block["fact_ids"] or not set(block["fact_ids"]).issubset(valid):
                    continue
            if previous:
                previous.update({**block, "block_id": previous["block_id"]})
            else:
                items.append({**block, "check": name})


def assemble(
    raw: dict, inputs: dict, nominations: dict, checklist: dict, facts: list[dict], *, focus_matches=None
) -> dict:
    if not isinstance(raw, dict) or not raw:
        raise DraftError("empty_draft")
    result = {"title": sentence(raw.get("title"), "title-1"), "issues": _issues(raw, inputs)}
    for section, (prefix, fields) in _SECTIONS.items():
        source = rows(raw, section)
        if not source and section in {"summary", "course", "diagnoses"}:
            raise DraftError("missing_key_section")
        if section == "course" and all(
            row.get("date") and isinstance(row.get("date"), str) for row in source
        ):
            source = sorted(source, key=lambda row: row["date"])
        result[section] = [
            sentence(item, f"{prefix}-{i}", fields) for i, item in enumerate(source[: COUNTS.get(section)], 1)
        ]
    # 不让成稿遗漏已经抽取的诊断。只沿用可核对的原句，不能推定为确诊。
    diagnosed = {ref for entry in result["diagnoses"] for ref in entry["fact_ids"]}
    for fact in facts:
        if fact.get("category") == "诊断" and fact["fact_id"] not in diagnosed:
            result["diagnoses"].append(
                sentence(
                    {"text": fact["quote"], "fact_ids": [fact["fact_id"]]},
                    f"dx-{len(result['diagnoses']) + 1}",
                )
            )
    if not result["treatment"]:
        result["treatment"] = [
            sentence({"text": f["quote"], "fact_ids": [f["fact_id"]]}, f"tx-{i}")
            for i, f in enumerate(
                [f for f in facts if f.get("category") == "治疗用药"][-COUNTS["treatment"] :], 1
            )
        ]
    result["data_alerts"] = _responses(raw, nominations["anomalies"], "data_alerts", "alert", "is_error")
    result["rule_hints"] = _responses(raw, nominations["rules"], "rule_hints", "rule", "applicable")
    result["dept_focus"] = [{"dept": d, "items": []} for d in dict.fromkeys(inputs["departments"])]
    add_focus(result, raw, checklist, focus_matches=focus_matches)
    return result


def direct_tables(sources) -> dict:
    tables = {name: [] for name, _ in _DIRECT.values()}
    for ref, row in structured_evidence(sources).items():
        section, fields = _DIRECT[ref[0]]
        data = {"fact_id": ref}
        for key in (*fields, "available_at"):
            value = row.get(key)
            if value is not None:
                data[key] = value.isoformat() if isinstance(value, date) else value
        tables[section].append(data)
    return tables


def attach_sources(draft: dict, tables: dict) -> None:
    structured = {row["fact_id"] for rows in tables.values() for row in rows}
    for section, block in blocks(draft):
        ids = block["fact_ids"]
        if section in ("key_findings", "treatment"):
            labels = []
            for prefix, name in (("X", "检查报告"), ("L", "检验报告"), ("O", "在用长期医嘱")):
                if any(ref.startswith(prefix) and ref in structured for ref in ids):
                    labels.append(name)
            if any(ref.startswith("F") for ref in ids):
                labels.append("病程转述")
            if any(ref.startswith("Q") for ref in ids):
                labels.append("医生陈述")
            block["source"] = "、".join(labels) or ("病历未见" if block["text"] == "病历未见" else "来源待核")
