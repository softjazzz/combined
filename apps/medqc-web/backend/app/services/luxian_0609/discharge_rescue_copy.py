"""出院与抢救记录内容缺项的展示文案，仅消费核验后的逐份事实。"""
from __future__ import annotations

from typing import Any, Mapping

DISCHARGE_FIELD_LABELS = {"treatment": "具体诊疗措施", "evolution": "病情演变", "outcome": "疗效及转归"}
DISCHARGE_EVENT_LABELS = {
    "surgery_record": "实际手术",
    "pathology_exam_report": "病理结果",
    "mr_bloodtrans": "输血",
    "bloodtrans_record": "输血",
    "rescue_record": "抢救",
    "transfer_out_record": "转科",
    "transfer_in_record": "转科",
    "crisis_value_record": "危急值",
}
RESCUE_CONTENT_FIELD_LABELS = {
    "condition_change": "病情变化情况",
    "rescue_time": "抢救时间",
    "rescue_measures": "抢救措施",
    "rescue_outcome": "抢救结果",
    "participant_names": "参加抢救的医务人员姓名",
    "participant_titles": "参加抢救人员的专业技术职称",
}
_COURSE_ACTIONS = {
    "treatment": "实际采取的检查或治疗措施",
    "evolution": "住院期间症状、体征或病情的变化",
    "outcome": "治疗效果及出院时的病情转归",
}
_RESCUE_ACTIONS = {
    "condition_change": "抢救前后的病情变化",
    "rescue_time": "实际抢救时间",
    "rescue_measures": "具体实施的抢救措施",
    "rescue_outcome": "抢救后的病情及结果",
    "participant_names": "实际参加抢救的医务人员姓名",
    "participant_titles": "参加抢救人员对应的专业技术职称",
}


def _title(document: str, labels: list[str]) -> str:
    what = "、".join(labels[:2]) + (f"等{len(labels)}项" if len(labels) > 2 else "")
    return f"{document}未写明{what}"


def _index(raw: Any) -> bool:
    return type(raw) is int and raw > 0


def _discharge(facts: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    if facts.get("verification_kind") != "discharge_course_content":
        return None
    documents = facts.get("documents")
    checks, events = facts.get("checks"), facts.get("events")
    if not all(isinstance(v, list) for v in (documents, checks, events)):
        return None
    sources = {
        doc["document_index"]: doc["source"] for doc in documents
        if isinstance(doc, Mapping) and _index(doc.get("document_index")) and isinstance(doc.get("source"), str)
    }
    # 按出院记录分组。住院事件本身的文书编号不能当成漏记该事件的出院记录编号。
    states: dict[int, dict[str, str]] = {i: {} for i, src in sources.items() if src == "discharge_record"}
    omitted: dict[int, list[str]] = {i: [] for i in states}
    uncertain = False
    for check in checks:
        if not isinstance(check, Mapping):
            return None
        index, field, state = check.get("document_index"), check.get("field"), check.get("state")
        if (not _index(index) or index not in states or not isinstance(field, str)
                or field not in DISCHARGE_FIELD_LABELS or field in states[index]
                or state not in ("present", "missing", "uncertain")):
            return None
        states[index][field] = state
        uncertain |= state == "uncertain"
    for event in events:
        if not isinstance(event, Mapping) or not isinstance(event.get("matches"), list):
            return None
        source = event.get("document_index")
        if not _index(source) or source not in sources or source in states:
            return None
        # 结构化事件中的非药医嘱仅来自已核验的转科医嘱（见 discharge_course_content.EVENT_SOURCES）。
        label = ("转科" if sources[source] == "inpat_nondrug_order"
                 else DISCHARGE_EVENT_LABELS.get(sources[source], "重要住院事件"))
        for match in event["matches"]:
            if not isinstance(match, Mapping):
                return None
            target = match.get("document_index")
            if not _index(target) or target not in states:
                return None
            if match.get("state") == "missing" and label not in omitted[target]:
                omitted[target].append(label)
            uncertain |= match.get("state") == "uncertain"

    lines: list[str] = []
    missing_fields: set[str] = set()
    missed_events: list[str] = []
    for index, fields in states.items():
        missing = [key for key in DISCHARGE_FIELD_LABELS if fields.get(key) == "missing"]
        if not missing and not omitted[index]:
            continue
        missing_fields.update(missing)
        present = [label for key, label in DISCHARGE_FIELD_LABELS.items() if fields.get(key) == "present"]
        doc = f"第{index}份出院记录"
        if present:
            lines.append((doc if len(states) > 1 else "") + "已记录" + "、".join(present))
        if missing:
            lines.append(f"未明确记录：{doc}的" + "、".join(DISCHARGE_FIELD_LABELS[key] for key in missing))
        if omitted[index]:
            missed_events.extend(omitted[index])
            lines.append(f"{doc}未提及住院期间的" + "、".join(omitted[index]))
    if not lines:
        return None

    # 管理端保留局部待核提示，医生端仅接收其角色允许的已确认事实。
    if uncertain:
        lines.append("另有内容关联尚不能可靠确认，需人工复核")
    review = facts.get("review")
    if isinstance(review, Mapping):
        stages = review.get("stages")
        if isinstance(stages, Mapping) and "failed" in stages.values():
            lines.append("部分抽取或概述核对未完成，已确认的问题保留，其余内容尚不能判定")
        if review.get("unresolved_events"):
            lines.append("另有事件的重要性依据尚不能确认，未作为确定缺项")

    labels = [v for k, v in DISCHARGE_FIELD_LABELS.items() if k in missing_fields]
    details = [v for k, v in _COURSE_ACTIONS.items() if k in missing_fields]
    if missed_events:
        events_missing = list(dict.fromkeys(missed_events))
        labels.extend(events_missing)
        details.append("、".join(events_missing) + "的相关经过")
    return (
        _title("诊疗经过", labels),
        "。".join(lines) + "。",
        "逐份核对出院记录的诊疗经过，并与本次住院的重要事件对照。",
        "请核对本次住院资料，在对应出院记录的诊疗经过中据实补充" + "、".join(details) + "。",
    )


def _rescue(facts: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    events, missing = facts.get("rescue_content_events"), facts.get("missing_fields")
    if facts.get("content_state") != "non_compliant" or not isinstance(events, list) or not isinstance(missing, list):
        return None
    labels = RESCUE_CONTENT_FIELD_LABELS
    lines: list[str] = []
    confirmed: set[str] = set()
    for event in events:
        if not isinstance(event, Mapping) or not _index(event.get("event_index")):
            return None
        fields, absent = event.get("field_facts"), event.get("missing_fields")
        if not isinstance(fields, Mapping) or not isinstance(absent, list):
            return None
        if not absent:
            continue
        states = {key: atom.get("state") for key, atom in fields.items() if isinstance(atom, Mapping)}
        if any(not isinstance(k, str) or k not in labels or states.get(k) != "absent" for k in absent):
            return None
        confirmed.update(absent)
        present = [v for k, v in labels.items() if states.get(k) == "present"]
        noted = "已记录" + "、".join(present) + "，但" if present else ""
        needed = "、".join(v for k, v in labels.items() if k in absent)
        lines.append(f"第{event['event_index']}份抢救记录{noted}未写明{needed}")
    if not confirmed or not all(isinstance(k, str) for k in missing) or confirmed != set(missing):
        return None
    details = "、".join(v for k, v in _RESCUE_ACTIONS.items() if k in confirmed)
    return (
        _title("抢救记录", [v for k, v in labels.items() if k in confirmed]),
        "。".join(lines) + "。",
        "逐份核对抢救记录，各次抢救的记录分别判断。",
        f"请核对该次抢救的原始资料，按实际情况补充{details}。",
    )


def discharge_rescue_message(
    *, rule_id: str, facts: Mapping[str, Any] | None,
) -> tuple[str, str, str, str] | None:
    """只为确认缺项的记录生成标题、结论、依据和整改建议。"""
    if isinstance(facts, Mapping):
        if rule_id == "LX0609-08-01-05":
            return _discharge(facts)
        if rule_id == "LX0609-09-01-02":
            return _rescue(facts)
    return None
