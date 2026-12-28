"""术前文书内容缺项的患者无关展示。只使用已核验的字段名，不解释病历正文。"""
from __future__ import annotations

from typing import Any, Mapping


_SUMMARY = "LX0609-04-01-04"
_DISCUSSION = "LX0609-04-01-05"
_DOCUMENT = {_SUMMARY: "术前小结", _DISCUSSION: "术前讨论记录"}
_FIELDS = {
    _SUMMARY: {
        "brief_condition": "简要病情", "preop_diagnosis": "术前诊断",
        "surgical_indication": "手术指征", "planned_procedure": "拟施手术名称和方式",
        "planned_anesthesia": "拟施麻醉方式", "precautions": "注意事项",
        "surgeon_preop_visit": "术者术前查看患者情况",
    },
    _DISCUSSION: {
        "preop_preparation": "术前准备", "surgical_indication": "手术指征",
        "surgical_plan": "手术方案", "risk_and_prevention": "风险及防范",
        "participants_with_titles": "参加人员及职称", "specific_opinions": "具体讨论意见",
        "chair_summary": "主持人小结", "discussion_date": "讨论日期", "recorder_signature": "记录者签名",
    },
}
PREOP_FIELD_LABELS = {**_FIELDS[_SUMMARY], **_FIELDS[_DISCUSSION]}


def _fields(rule_id: str, raw: Any) -> list[str]:
    labels = _FIELDS.get(rule_id, {})
    if not isinstance(raw, list) or any(not isinstance(key, str) or key not in labels for key in raw):
        return []
    return [key for key in labels if key in raw]


def _names(fields: list[str]) -> str:
    return "、".join(PREOP_FIELD_LABELS[key] for key in fields)


def _confirmed(rule_id: str, facts: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(facts, Mapping) or facts.get("verification_kind") != "preop_content_incomplete":
        return []
    return _fields(rule_id, facts.get("missing_fields"))


def preop_incomplete_title(*, rule_id: str, facts: Mapping[str, Any] | None) -> str | None:
    missing = _confirmed(rule_id, facts)
    if not missing:
        return None
    if missing == ["specific_opinions"]:
        return "术前讨论记录未体现参会人员的具体讨论意见"
    what = _names(missing[:2]) + (f"等{len(missing)}项" if len(missing) > 2 else "")
    return f"{_DOCUMENT[rule_id]}缺少{what}"


def preop_incomplete_message(
    *, rule_id: str, facts: Mapping[str, Any] | None,
) -> tuple[str, str, str] | None:
    """仅供 non_compliant 使用。缺项按最终汇总展示，绝不从检查清单反推已记录。"""
    missing = _confirmed(rule_id, facts)
    if not missing or not facts:
        return None
    documents = facts.get("documents")
    multiple = isinstance(documents, list) and len(documents) > 1
    pending = _fields(rule_id, facts.get("pending_fields"))
    uncertain = _fields(rule_id, facts.get("uncertain_fields"))
    present: list[str] = []
    if isinstance(documents, list) and len(documents) == 1 and isinstance(documents[0], Mapping):
        doc = documents[0]
        if doc.get("association_state") in {"matched", "not_required"}:
            present = _fields(rule_id, doc.get("present_fields"))
            if set(present).intersection(missing + pending + uncertain):
                present = []
    if missing == ["specific_opinions"]:
        scope = "在有缺项的术前讨论记录中，" if multiple else ""
        relevant = [field for field in ("participants_with_titles", "chair_summary") if field in present]
        noted = f"已记录{_names(relevant)}，但" if relevant else ""
        findings = scope + noted + "未见参会人员对手术方案、风险防范等的具体意见或集体讨论意见。"
    elif present:
        findings = f"已记录{_names(present)}，但未见{_names(missing)}。"
    else:
        scope = "本次汇总" if multiple else "本次核查"
        findings = f"{scope}确认缺少：{_names(missing)}。"
    if pending:
        findings += f"{_names(pending)}待确认。"
    if uncertain:
        findings += f"另有{_names(uncertain)}的内容无法确认，不计入确认缺项。"

    if rule_id == _DISCUSSION:
        if "specific_opinions" in missing:
            evidence = "人员名单说明谁参加了讨论，主持人小结概括讨论结论。请核对原文中是否还记载了参会人员的意见或集体讨论意见。"
        else:
            evidence = "按每份术前讨论记录分别核查，其他场次的记录不能代替本次内容。"
        instructions = {
            "specific_opinions": "参会人员提出的具体意见或集体讨论形成的意见",
            "participants_with_titles": "参加讨论者的姓名及职称",
            "risk_and_prevention": "可能发生的风险及对应防范措施",
            "chair_summary": "主持人小结意见",
        }
        details = "、".join(instructions.get(field, PREOP_FIELD_LABELS[field]) for field in missing)
        suggestion = f"请根据实际讨论情况，在对应术前讨论记录中补充{details}。"
    else:
        evidence = "本次仅核对术前小结及能确认属于同台手术的关联材料。"
        suggestion = f"请核对对应手术的原始记录，按实际诊疗情况在术前小结中补充{_names(missing)}。"
    if multiple:
        evidence += "以上为多份文书的缺项汇总，请逐份核对。"
    if pending:
        evidence += f"另有术前小结记载了{_names(pending)}，但与本次手术的对应关系待核实，不计入确认缺项。"
    return findings, evidence, suggestion
