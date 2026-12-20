"""把模型对象收敛成可审核句块。标识、来源、顺序和只读结果由服务端维护。"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
import re

from .extraction import checklist_department
from .length import COUNTS, blocks
from .structured_projection import (
    dx_semantic_key,
    is_consult_request_or_non_opinion,
    is_noise_or_differential_diagnosis,
)
from .validation import _NO_RECORD, clean_text, structured_evidence

_LEADING_INDEX_OR_DX = re.compile(
    r"^(?:(?:既有|初步|入院|出院|修正|补充|主要|其他|待排|拟|临床)?诊断[:：]?|"
    r"(?:已确诊|确诊|拟诊|疑诊|待排|考虑)[:：]?|[（(]?\d+[）).、．]\s*)+"
)
_DOCTOR_TITLE = r"(?:副主任|主任|主治|住院|经治|会诊|值班|管床)医师"
_NON_NAME_PREFIX = (
    "内科|外科|骨科|儿科|妇科|产科|眼科|皮肤|中医|急诊|重症|神经|消化|呼吸|心内|肾内|肿瘤|康复|麻醉|检验|影像|病理|超声|药学|护理|"
    "上级|下级|本科|我科|他科|外院|本院|该院|会诊|管床|值班|经治|主管|主治|临床|专科|相关|协助|邀请|请"
)
_PHYSICIAN_NAME_WITH_TITLE = re.compile(
    rf"(?<![\u4e00-\u9fffA-Za-z0-9])(?!{_NON_NAME_PREFIX})[\u4e00-\u9fff]{{2,3}}?(?<!副)(?={_DOCTOR_TITLE})"
)
_DEPT_PHYSICIAN_NAME_WITH_TITLE = re.compile(
    rf"(?<=[科室部区])(?!{_NON_NAME_PREFIX})[\u4e00-\u9fff]{{2,3}}?(?<!副)(?={_DOCTOR_TITLE})"
)
_DATE_TOKEN = re.compile(r"20\d{2}-\d{2}-\d{2}")


def _join_clauses(parts: list[str]) -> str:
    """合并多个字段为流畅短句，避免前段句号紧跟逗号（如“。，”）。"""
    cleaned = [p.strip() for p in parts if p and p.strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    joined = [p.rstrip("，,；;。.") for p in cleaned[:-1]]
    joined = [p for p in joined if p]
    joined.append(cleaned[-1].lstrip("，,；;。.") or cleaned[-1])
    return "，".join(joined)


def _scrub_physician_name(text: str, staff_names: tuple[str, ...] = ()) -> str:
    """优先按本例已知签名/经治医师精确名单脱敏（兼容复姓/少数民族/无职称写法），再以职称正则兜底未签名提及。"""
    cleaned = text
    if staff_names:
        ordered = sorted({str(n).strip() for n in staff_names if isinstance(n, str) and len(str(n).strip()) >= 2}, key=len, reverse=True)
        for name in ordered:
            if name not in cleaned:
                continue
            esc = re.escape(name)
            # 紧跟职称时仅去姓名保留职称（如“王某副主任医师”→“副主任医师”）；否则替换为“相关医师”。
            cleaned = re.sub(rf"{esc}(?={_DOCTOR_TITLE}|医[师生]|主任|教授|护士)", "", cleaned)
            cleaned = re.sub(rf"({_DOCTOR_TITLE}|医[师生]|主任|教授)\s*{esc}", r"\1", cleaned)
            cleaned = re.sub(rf"{esc}", "相关医师", cleaned)
    cleaned = _DEPT_PHYSICIAN_NAME_WITH_TITLE.sub("", cleaned)
    return _PHYSICIAN_NAME_WITH_TITLE.sub("", cleaned)


def _diagnosis_norm(text: str) -> str:
    compact = "".join(text.split())
    compact = _LEADING_INDEX_OR_DX.sub("", compact)
    compact = compact.strip("。.;；，,、:：（）()\"' ")
    return compact.lower()


_DANGLING_FRAGMENT_RE = re.compile(r"(?:为|是|的|及|与|和|、|：|:|，|,|；|;)$")
_CONNECTIVE_FRAGMENT_RE = re.compile(
    r"^(?:遂以|予以|加以|故以|并以|从而|因此|故拟|遂拟|拟行|拟予|考虑|建议|提示|以及|或者)$"
)
_DX_MULTI_SPLIT_RE = re.compile(r"[；;\n]+|(?<=\S)(?<!\d)\s*(?=\d{1,2}[、.．]\s*[\u4e00-\u9fff])")


def _is_degenerate_fragment(text: str) -> bool:
    stripped = str(text or "").strip().rstrip("。.")
    if len(stripped) < 2:
        return True
    if _DANGLING_FRAGMENT_RE.search(stripped) or _CONNECTIVE_FRAGMENT_RE.fullmatch(stripped):
        return True
    return False


def _split_raw_dx_items(text: str) -> list[str]:
    """先按分号/换行/编号拆分复合诊断子项，清理尾部多余分隔符后再逐项处理。"""
    parts = [p.strip().strip("；;，, ") for p in _DX_MULTI_SPLIT_RE.split(text or "") if p.strip().strip("；;，, ")]
    if len(parts) > 1:
        return parts
    single = str(text or "").strip().strip("；; ")
    return [single] if single else []


def _dx_sub_keys(text: str) -> list[tuple[str, str, str, str]]:
    keys = [dx_semantic_key(p) for p in _split_raw_dx_items(text)]
    return [k for k in keys if len(k[0]) >= 2]


def _dedupe_diagnoses(items: list[dict], facts: list[dict]) -> list[dict]:
    """合并模型重复输出的语义相同诊断，再逐子项补充未覆盖的已抽取诊断。

    统一处理顺序：
    原始诊断事实（不因 fact_id 已使用而整条跳过）→ 拆分具有独立语义的诊断子项 → 逐项过滤无效残片
    → 逐项按语义签名（区分确诊/待排、现病/既往、肯定/否定、不同限定条件与编号）判断是否已覆盖 → 保留未覆盖的有效诊断及原始引用。
    """
    deduped: list[dict] = []
    key_to_idx: dict[tuple[str, str, str, str], int] = {}
    covered_keys: set[tuple[str, str, str, str]] = set()

    for entry in items:
        if _is_degenerate_fragment(entry.get("text", "")) or is_noise_or_differential_diagnosis(entry.get("text", "")):
            continue
        sem_key = dx_semantic_key(entry["text"])
        if len(sem_key[0]) >= 2 and sem_key in key_to_idx:
            target = deduped[key_to_idx[sem_key]]
            target["fact_ids"] = list(dict.fromkeys([*target["fact_ids"], *entry["fact_ids"]]))
            continue
        if len(sem_key[0]) >= 2:
            key_to_idx[sem_key] = len(deduped)
            covered_keys.add(sem_key)
        for sub_key in _dx_sub_keys(entry["text"]):
            covered_keys.add(sub_key)
        deduped.append(entry)

    for fact in facts:
        if fact.get("category") != "诊断" or not fact.get("fact_id"):
            continue
        quote = str(fact.get("quote") or "").strip()
        if not quote or is_noise_or_differential_diagnosis(quote):
            continue
        raw_parts = _split_raw_dx_items(quote)
        if not raw_parts:
            continue
        for part_text in raw_parts:
            if _is_degenerate_fragment(part_text) or is_noise_or_differential_diagnosis(part_text):
                continue
            part_key = dx_semantic_key(part_text)
            if len(part_key[0]) < 2:
                continue
            if part_key in covered_keys:
                continue
            entry = sentence(
                {"text": part_text, "fact_ids": [fact["fact_id"]]},
                f"dx-{len(deduped) + 1}",
            )
            key_to_idx[part_key] = len(deduped)
            covered_keys.add(part_key)
            deduped.append(entry)

    for i, entry in enumerate(deduped, 1):
        entry["block_id"] = f"b-dx-{i}"
    return deduped


def _reconcile_prior_consults(
    items: list[dict],
    facts: list[dict],
    *,
    staff_names: tuple[str, ...] = (),
    doc_depts: dict[str, str] | None = None,
) -> list[dict]:
    """按会诊文书聚合去重、修正日期漂移、剥离医师姓名并补齐遗漏的截止前会诊。"""
    fact_by_id = {f["fact_id"]: f for f in facts if isinstance(f, dict) and f.get("fact_id")}
    consult_facts_by_doc: dict[str, list[dict]] = {}
    for fact in facts:
        if fact.get("category") == "会诊意见" and fact.get("document_id"):
            consult_facts_by_doc.setdefault(fact["document_id"], []).append(fact)

    aggregated: list[dict] = []
    doc_to_idx: dict[str, int] = {}

    for entry in items:
        entry = {**entry, "text": _scrub_physician_name(entry["text"], staff_names)}
        if is_consult_request_or_non_opinion(entry["text"]):
            continue
        ref_facts = [fact_by_id[fid] for fid in entry["fact_ids"] if fid in fact_by_id]
        # 若所引全部事实来自同一天，修正模型写偏的句首日期。
        ref_dates = list(dict.fromkeys(str(f.get("date") or "") for f in ref_facts if f.get("date")))
        if len(ref_dates) == 1:
            m = _DATE_TOKEN.match(entry["text"])
            if m and m.group(0) != ref_dates[0]:
                entry["text"] = ref_dates[0] + entry["text"][m.end() :]
        ref_docs = list(dict.fromkeys(f.get("document_id") for f in ref_facts if f.get("document_id")))
        doc_key = ref_docs[0] if len(ref_docs) == 1 else None
        if doc_key and doc_key in doc_to_idx:
            target = aggregated[doc_to_idx[doc_key]]
            target["fact_ids"] = list(dict.fromkeys([*target["fact_ids"], *entry["fact_ids"]]))
            # 若已有条目不包含新条目的关键短句且合并后不过长，则平滑合并，否则仅合并引用不重复占行。
            new_body = _DATE_TOKEN.sub("", entry["text"]).lstrip("，,：: ")
            if new_body and new_body not in target["text"] and len(target["text"]) + len(new_body) <= 130:
                target["text"] = _join_clauses([target["text"], new_body])
            continue
        if doc_key:
            doc_to_idx[doc_key] = len(aggregated)
        aggregated.append(entry)

    covered_docs = set(doc_to_idx)
    for entry in aggregated:
        for fid in entry["fact_ids"]:
            f = fact_by_id.get(fid)
            if f and f.get("document_id"):
                covered_docs.add(f["document_id"])

    # 补齐完全遗漏的会诊文书（如模型把某份会诊拆多条挤占名额后漏掉神经内科会诊）。
    for doc_id, doc_facts in consult_facts_by_doc.items():
        if doc_id in covered_docs:
            continue
        doc_date = next((str(f.get("date") or "") for f in doc_facts if f.get("date")), "")
        parts: list[str] = []
        used_ids: list[str] = []
        for f in doc_facts:
            q = _scrub_physician_name(clean(f.get("quote")), staff_names)
            if not q or q in parts or is_consult_request_or_non_opinion(q):
                continue
            if parts and sum(len(p) for p in parts) + len(q) > 95:
                break
            parts.append(q)
            used_ids.append(f["fact_id"])
        if not parts:
            continue
        body = _join_clauses(parts)
        dept = (doc_depts or {}).get(doc_id, "") or next(
            (str(f.get("consult_dept") or "").strip() for f in doc_facts if f.get("consult_dept")),
            "",
        )
        prefix_label = f"{dept}会诊意见：" if dept else "会诊意见："
        if dept and (body.startswith(f"{dept}会诊") or f"{dept}会诊" in body[:24]):
            labeled = body
        elif not dept and body.startswith("会诊意见"):
            labeled = body
        else:
            labeled = f"{prefix_label}{body}"
        text = f"{doc_date} {labeled}".strip() if doc_date and not labeled.startswith(doc_date) else labeled
        aggregated.append(
            {
                "block_id": f"b-pc-{len(aggregated) + 1}",
                "text": text,
                "inferred": False,
                "fact_ids": used_ids,
            }
        )

    def _sort_key(item: dict) -> tuple[str, int]:
        m = _DATE_TOKEN.search(item["text"])
        if m:
            return (m.group(0), 0)
        for fid in item["fact_ids"]:
            f = fact_by_id.get(fid)
            if f and f.get("date"):
                return (str(f["date"]), 0)
        return ("9999-99-99", 1)

    aggregated.sort(key=_sort_key)
    limit = COUNTS.get("prior_consults")
    if limit:
        aggregated = aggregated[:limit]
    for i, entry in enumerate(aggregated, 1):
        entry["block_id"] = f"b-pc-{i}"
    return aggregated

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
        (
            "item_code",
            "item_name",
            "specimen",
            "specimen_status",
            "labtest_subject",
            "report_time",
            "value",
            "unit",
            "reference_range",
            "abnormal_indicator",
        ),
    ),
    "O": ("orders", ("drug_name", "dose", "unit", "frequency", "route", "prescribed_datetime")),
    "X": ("exams", ("exam_name", "source_table", "report_time", "conclusion")),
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


def _expand_card_refs(
    refs: list[str],
    card_map: dict[str, dict] | None = None,
    *,
    allowed_refs: set[str] | None = None,
) -> list[str]:
    """将当前病例已登记的候选卡编号（LT/XT/PC/DX）确定性展开为底层原始 fact_ids；未知、越界或跨清单编号一律不展开。"""
    expanded: list[str] = []
    for ref in refs:
        if card_map and ref in card_map:
            card_fids = list(card_map[ref].get("fact_ids") or ())
            if card_fids and (allowed_refs is None or set(card_fids).issubset(allowed_refs)):
                expanded.extend(card_fids)
                continue
        expanded.append(ref)
    return list(dict.fromkeys(expanded))


def sentence(
    row,
    key,
    fields=("text",),
    *,
    card_map: dict[str, dict] | None = None,
    allowed_refs: set[str] | None = None,
) -> dict:
    if isinstance(row, str):
        row = {"text": row}
    if not isinstance(row, dict):
        raise DraftError("invalid_block")
    if "text" not in fields and not any(
        clean(row.get(name)) for name in fields if name not in ("date", "status", "dept", "implemented")
    ):
        fields = ("text",)
    text = _join_clauses([clean(row.get(name)) for name in fields])
    if not text:
        raise DraftError("empty_block")
    refs = row.get("fact_ids", [])
    if not isinstance(refs, list) or any(not isinstance(key, str) for key in refs):
        raise DraftError("invalid_references")
    return {
        "block_id": "b-" + key,
        "text": text,
        "inferred": row.get("inferred") is True,
        "fact_ids": _expand_card_refs(refs, card_map, allowed_refs=allowed_refs),
    }


_POINT_INDEX_STR_RE = re.compile(r"^(?:[Qq#]\s*)?0*(\d+)$")


def _parse_point_index(value: object) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        m = _POINT_INDEX_STR_RE.fullmatch(value.strip())
        if m:
            return int(m.group(1))
    return None


def _merge_single_point_issues(issues: list[dict]) -> dict:
    """单讨论议题被模型拆成顺序多条 issues 时安全归并，先逐条硬校验每条子项均带有效非空 fact_ids 与 evidence。"""
    conflict_texts: list[str] = []
    conflict_refs: list[str] = []
    conflict_inferred = False
    merged_evidence: list[dict] = []
    asked: list[str] = []

    for item in issues:
        raw_conflict = item.get("conflict")
        if isinstance(raw_conflict, str):
            c_text = clean(raw_conflict)
            c_refs = item.get("fact_ids", [])
            c_inf = item.get("inferred") is True
        elif isinstance(raw_conflict, dict):
            c_text = clean(raw_conflict.get("text"))
            c_refs = raw_conflict.get("fact_ids", [])
            c_inf = raw_conflict.get("inferred") is True
        else:
            raise DraftError("discussion_mismatch")
        if (
            not c_text
            or not isinstance(c_refs, list)
            or not c_refs
            or any(not isinstance(r, str) or not r.strip() for r in c_refs)
        ):
            raise DraftError("discussion_mismatch")
        if c_text not in conflict_texts:
            conflict_texts.append(c_text)
        conflict_refs.extend(c_refs)
        conflict_inferred = conflict_inferred or c_inf

        ev = item.get("evidence")
        if not isinstance(ev, list) or not ev or not all(isinstance(row, dict) for row in ev):
            raise DraftError("missing_discussion_evidence")
        merged_evidence.extend(ev)
        raw_asked = item.get("ask_departments")
        if isinstance(raw_asked, list):
            asked.extend(d for d in raw_asked if isinstance(d, str))

    return {
        "point_index": 1,
        "conflict": {
            "text": _join_clauses(conflict_texts),
            "fact_ids": list(dict.fromkeys(conflict_refs)),
            "inferred": conflict_inferred,
        },
        "evidence": merged_evidence,
        "ask_departments": list(dict.fromkeys(asked)),
    }


def _issues(
    raw: dict,
    inputs: dict,
    *,
    card_map: dict[str, dict] | None = None,
    structured_ids_out: set[int] | None = None,
) -> list[dict]:
    count = len(inputs["discussion_points"])
    issues = rows(raw, "issues")
    if 1 <= count <= 5 and issues:
        parsed = [_parse_point_index(item.get("point_index")) for item in issues]
        issues = [
            ({**item, "point_index": idx} if idx is not None else item)
            for item, idx in zip(issues, parsed)
        ]
        if (
            count == 1
            and len(issues) > 1
            and all(type(idx) is int for idx in parsed)
            and sorted(parsed) == list(range(1, len(issues) + 1))
        ):
            issues = [_merge_single_point_issues(issues)]
        elif len(issues) == count:
            raw_indexes = [item.get("point_index") for item in issues]
            if raw_indexes == list(range(0, count)) or (count == 1 and raw_indexes == [None]):
                issues = [{**item, "point_index": i} for i, item in enumerate(issues, 1)]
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
        raw_evidence = rows(issue, "evidence")
        if not raw_evidence:
            raise DraftError("missing_discussion_evidence")
        evidence_blocks = _resolve_section_items(
            raw_evidence,
            f"is-{index}",
            ("text",),
            slice_limit=None,
            card_map=card_map,
            structured_ids_out=structured_ids_out,
        )
        if not evidence_blocks:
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
                "conflict": sentence(conflict, f"is-{index}-conflict", card_map=card_map),
                "evidence": evidence_blocks,
                "ask_departments": [d for d in inputs["departments"] if d in asked],
            }
        )
    return result


def _responses(
    raw: dict,
    candidates: list[dict],
    section: str,
    field: str,
    decision: str,
    *,
    card_map: dict[str, dict] | None = None,
) -> list[dict]:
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
            {
                **sentence(row, f"{field}-{i}", ("text", "reason"), card_map=card_map),
                field: key,
                decision: row[decision],
            }
        )
    return result


def is_placeholder(text: str, check: str | None = None) -> bool:
    plain = text.rstrip("。.")
    return not plain or plain == check or bool(_NO_RECORD.fullmatch(plain))


def add_focus(
    draft: dict,
    raw: dict,
    allowed: dict,
    *,
    missing_refs=None,
    focus_matches=None,
    card_map: dict[str, dict] | None = None,
    structured_block_ids_out: set[str] | None = None,
) -> None:
    """初稿和补写都只能使用命中该清单项的原始证据，不能借用无关事实填充；支持安全选卡直出。"""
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
            valid_set = set(allowed_refs.get((dept, name), ())) if allowed_refs is not None else None
            raw_cid = item.get("card_id") if isinstance(item, dict) else None
            is_card = False
            if isinstance(raw_cid, str) and raw_cid.strip():
                cid = raw_cid.strip()
                if card_map and cid in card_map:
                    card = card_map[cid]
                    block = {
                        "block_id": f"b-df-{prefix}-{len(items) + 1}",
                        "text": card["text"],
                        "inferred": False,
                        "fact_ids": list(card["fact_ids"]),
                    }
                    is_card = True
                elif not clean(item.get("text")):
                    continue
                else:
                    block = sentence(
                        item,
                        f"df-{prefix}-{len(items) + 1}",
                        card_map=card_map,
                        allowed_refs=valid_set,
                    )
            else:
                block = sentence(
                    item,
                    f"df-{prefix}-{len(items) + 1}",
                    card_map=card_map,
                    allowed_refs=valid_set,
                )
            # 占位文字不作为结果，是否有证据由清单匹配决定。
            if is_placeholder(block["text"], name):
                continue
            if allowed_refs is not None:
                valid = allowed_refs.get((dept, name), ())
                if not block["fact_ids"] or not set(block["fact_ids"]).issubset(valid):
                    continue
            if previous:
                bid = previous["block_id"]
                previous.update({**block, "block_id": bid})
                if is_card and structured_block_ids_out is not None:
                    structured_block_ids_out.add(bid)
            else:
                items.append({**block, "check": name})
                if is_card and structured_block_ids_out is not None:
                    structured_block_ids_out.add(block["block_id"])


def _resolve_section_items(
    source: list[dict],
    prefix: str,
    fields: tuple[str, ...],
    *,
    slice_limit: int | None,
    card_map: dict[str, dict] | None = None,
    ref_card_map: dict[str, dict] | None = None,
    structured_ids_out: set[str] | None = None,
) -> list[dict]:
    """将模型输出项解析为标准句块；若命中只读 card_id 则由服务端直接渲染精确文本与 fact_ids。"""
    resolved: list[dict] = []
    seen_cards: set[str] = set()
    expand_map = ref_card_map if ref_card_map is not None else card_map
    for item in source:
        if slice_limit is not None and len(resolved) >= slice_limit:
            break
        raw_cid = item.get("card_id") if isinstance(item, dict) else None
        if isinstance(raw_cid, str) and raw_cid.strip():
            cid = raw_cid.strip()
            if card_map and cid in card_map:
                if cid in seen_cards:
                    continue
                seen_cards.add(cid)
                card = card_map[cid]
                bid = f"b-{prefix}-{len(resolved) + 1}"
                resolved.append(
                    {
                        "block_id": bid,
                        "text": card["text"],
                        "inferred": False,
                        "fact_ids": list(card["fact_ids"]),
                    }
                )
                if structured_ids_out is not None:
                    structured_ids_out.add(id(resolved[-1]))
                continue
            # 未知 card_id 且无正文时忽略，不构造空块。
            if not any(clean(item.get(f)) for f in (*fields, "text")):
                continue
        resolved.append(sentence(item, f"{prefix}-{len(resolved) + 1}", fields, card_map=expand_map))
    return resolved


def assemble(
    raw: dict,
    inputs: dict,
    nominations: dict,
    checklist: dict,
    facts: list[dict],
    *,
    focus_matches=None,
    staff_names: tuple[str, ...] = (),
    doc_depts: dict[str, str] | None = None,
    key_finding_cards: dict[str, dict] | None = None,
    prior_consult_cards: dict[str, dict] | None = None,
    diagnosis_cards: dict[str, dict] | None = None,
    structured_block_ids_out: set[str] | None = None,
) -> dict:
    if not isinstance(raw, dict) or not raw:
        raise DraftError("empty_draft")
    card_obj_ids: set[int] = set()
    all_cards = {
        **(key_finding_cards or {}),
        **(prior_consult_cards or {}),
        **(diagnosis_cards or {}),
    }
    result = {
        "title": sentence(raw.get("title"), "title-1", card_map=all_cards or None),
        "issues": _issues(
            raw,
            inputs,
            card_map=all_cards or None,
            structured_ids_out=card_obj_ids,
        ),
    }
    card_maps = {
        "key_findings": key_finding_cards,
        "prior_consults": prior_consult_cards,
        "diagnoses": diagnosis_cards,
    }
    for section, (prefix, fields) in _SECTIONS.items():
        source = rows(raw, section)
        if not source and section in {"summary", "course"}:
            raise DraftError("missing_key_section")
        if section == "course" and all(
            row.get("date") and isinstance(row.get("date"), str) for row in source
        ):
            source = sorted(source, key=lambda row: row["date"])
        # prior_consults 先完整收集再按文书聚合去重与截断，避免同一份会诊拆多条提前挤掉其他会诊。
        slice_limit = None if section == "prior_consults" else COUNTS.get(section)
        result[section] = _resolve_section_items(
            source,
            prefix,
            fields,
            slice_limit=slice_limit,
            card_map=card_maps.get(section),
            ref_card_map=all_cards or None,
            structured_ids_out=card_obj_ids,
        )
    # 合并重复诊断并补充已抽取的有效诊断（过滤鉴别诊断定义与排除性表述）。
    result["diagnoses"] = _dedupe_diagnoses(result["diagnoses"], facts)
    # 标题未带 fact_ids 时，仅按已装配诊断的精确完整诊断名确定性关联依据（不做模糊关键词补挂；无精确命中仍保持空以交校验拦截）。
    if not result["title"]["fact_ids"]:
        title_norm = _diagnosis_norm(result["title"]["text"])
        matched_title_refs: list[str] = []
        for dx_item in result["diagnoses"]:
            dx_norm = _diagnosis_norm(dx_item["text"])
            if len(dx_norm) >= 2 and dx_norm in title_norm:
                matched_title_refs.extend(dx_item["fact_ids"])
        if matched_title_refs:
            result["title"]["fact_ids"] = list(dict.fromkeys(matched_title_refs))
    result["prior_consults"] = _reconcile_prior_consults(
        result["prior_consults"], facts, staff_names=staff_names, doc_depts=doc_depts
    )
    if not result["treatment"]:
        result["treatment"] = [
            sentence({"text": f["quote"], "fact_ids": [f["fact_id"]]}, f"tx-{i}")
            for i, f in enumerate(
                [f for f in facts if f.get("category") == "治疗用药"][-COUNTS["treatment"] :], 1
            )
        ]
    if nominations.get("anomalies"):
        result["data_alerts"] = _responses(
            raw, nominations["anomalies"], "data_alerts", "alert", "is_error", card_map=all_cards or None
        )
    else:
        result["data_alerts"] = []
    if nominations.get("rules"):
        result["rule_hints"] = _responses(
            raw, nominations["rules"], "rule_hints", "rule", "applicable", card_map=all_cards or None
        )
    else:
        result["rule_hints"] = []
    result["dept_focus"] = [{"dept": d, "items": []} for d in dict.fromkeys(inputs["departments"])]
    add_focus(
        result,
        raw,
        checklist,
        focus_matches=focus_matches,
        card_map=all_cards or None,
        structured_block_ids_out=structured_block_ids_out,
    )
    if staff_names:
        for sec, blk in blocks(result):
            if sec != "diagnoses":
                blk["text"] = _scrub_physician_name(blk["text"], staff_names)
    if structured_block_ids_out is not None and card_obj_ids:
        for _, blk in blocks(result):
            if id(blk) in card_obj_ids:
                structured_block_ids_out.add(blk["block_id"])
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


def raw_clinical_appendix(sources, snapshot, *, facts=None, scrub_fn=None) -> dict:
    """构造第五部分「原始临床资料」的程序直出扩展数据（不发送给 AI 改写）。"""
    from .structured_projection import build_raw_consultations

    stopped = []
    for i, row in enumerate(getattr(sources, "stopped_orders", None) or [], 1):
        entry = {
            "fact_id": f"SO{i:02d}",
            "drug_name": row.get("drug_name") or "",
            "prescribed_datetime": (
                row["prescribed_datetime"].isoformat()
                if isinstance(row.get("prescribed_datetime"), date)
                else str(row.get("prescribed_datetime") or "")
            ),
            "stopped_at": (
                row["stopped_at"].isoformat()
                if isinstance(row.get("stopped_at"), date)
                else str(row.get("stopped_at") or "")
            ),
        }
        stopped.append(entry)
    facts_by_doc: dict[str, list[str]] = defaultdict(list)
    for f in facts or ():
        if isinstance(f, dict) and f.get("document_id") and f.get("fact_id"):
            facts_by_doc[str(f["document_id"])].append(str(f["fact_id"]))
    surgeries = []
    for doc in getattr(snapshot, "documents", None) or []:
        title = str(doc.get("title") or "")
        doc_type = str(doc.get("document_type") or "")
        if any(k in doc_type for k in ("surgery", "operation", "anesthesia", "postsurg")) or any(
            k in title for k in ("手术记录", "操作记录", "麻醉记录", "术后首次病程")
        ):
            full_text = re.sub(r"\s+", " ", str(doc.get("content") or "").strip())
            excerpt = full_text[:220]
            if scrub_fn:
                excerpt = scrub_fn(excerpt)
            dt = doc.get("dt")
            doc_id = str(doc.get("document_id") or "")
            surgeries.append(
                {
                    "document_id": doc_id,
                    "doc_ref": f"D{len(surgeries) + 1:02d}",
                    "title": title or "手术/操作记录",
                    "time": dt.isoformat() if isinstance(dt, date) else str(dt or ""),
                    "excerpt": excerpt,
                    "truncated": len(full_text) > 220,
                    "fact_ids": facts_by_doc.get(doc_id, []),
                }
            )
    raw_consults = build_raw_consultations(
        getattr(snapshot, "documents", None) or [],
        facts=facts,
        scrub_fn=scrub_fn,
    )
    raw_diagnoses = list(getattr(sources, "diagnoses", None) or [])
    return {
        "raw_diagnoses": raw_diagnoses,
        "stopped_orders": stopped,
        "raw_consultations": raw_consults,
        "surgeries": surgeries,
        "source_availability": dict(getattr(sources, "availability", None) or {}),
        "missing_tables": list(getattr(sources, "missing_tables", None) or ()),
    }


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
