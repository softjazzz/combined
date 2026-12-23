"""定向复核。候选只供医生比对，缺项和矛盾由服务端重新计算。"""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
import hmac
import json
import re
from typing import Any
import unicodedata

from ...core.settings import get_settings
from ..discharge_time import HOSPITAL_TIMEZONE
from ..luxian_0609.extended_document.discharge_family import (
    _is_effective_discharge_prescription, medication_name_mentions, medication_name_without_annotation,
)
from .facts import PLACEHOLDER, TARGET, instant, stamp
from .sources import valid
from .supplements import (
    classify_and_validate_supplements,
    is_clause_confirmed_by_supplement,
    supplements_fingerprint,
    verify_supplements_against_output,
)
from .timeline import verify_advice_items


def verify_prescriptions(material, begin, end, blockers):
    rx = material.prescriptions
    headers, items = rx.get("_draft_rows", ([], []))
    status = rx.get("availability_status")

    def reject(reason):
        blockers.append(reason + "，请核实来源并重新生成")
        return "unavailable"

    if rx.get("is_truncated") or status not in ("available", "empty"):
        return reject("暂未取得完整有效的出院处方资料")
    if status == "empty":
        if "_draft_rows" not in rx or headers or items or rx.get("prescriptions"):
            return reject("处方有记录但有效性或关联关系待查")
        return "empty"
    if not rx.get("prescriptions"):
        return reject("出院处方明细缺失")
    if "_draft_rows" not in rx:
        # 预装配材料仅在存在已校验来源时进入正式审核。
        return reject("缺少原始处方核验信息")
    if any(any(str(row.get(k)) != v for k, v in material.identity.items()) for row in headers + items):
        return reject("处方与本次就诊不一致")
    active = [row for row in headers if _is_effective_discharge_prescription(row)]
    keys = {str(row.get("prescription_id") or "") for row in active}
    if not keys or "" in keys or len(keys) != len(active):
        return reject("处方编号缺失或重复")
    cutoff = instant(end, end=True) if end else datetime.now(HOSPITAL_TIMEZONE).replace(tzinfo=None)
    for row in active:
        if row.get("canceled_time") or row.get("canceled_datetime"):
            return reject("处方状态与撤销时间冲突")
        start = stamp(row.get("prescribed_time") or row.get("prescribed_datetime") or row.get("order_time")
                      or row.get("prescribe_time"))
        reviewed = stamp(row.get("reviewed_time") or row.get("reviewed_datetime"))
        if not isinstance(start, datetime) or not isinstance(reviewed, datetime) or reviewed < start:
            return reject("处方开立或审核时刻无法核验")
        if reviewed > cutoff or (begin and start < instant(begin)):
            return reject("处方不在本次取材时段内")
    known = {str(row.get("prescription_id")) for row in headers}
    seen = set()
    for item in items:
        if not valid(item):
            continue
        parent = str(item.get("prescription_id") or "")
        if parent not in known:
            return reject("明细缺少对应处方")
        if parent in keys:
            line = (parent, str(item.get("prescription_item_id") or item.get("item_id") or ""))
            if not line[1] or line in seen:
                return reject("处方明细编号缺失或重复")
            seen.add(line)
    if {p for p, _ in seen} != keys or len(seen) != sum(len(g.get("items", [])) for g in rx["prescriptions"]):
        return reject("处方明细数量或归属不一致")
    return "available"


def _terms(text):
    return [re.sub(r"^\d{1,2}[、.](?!\d)", "", unicodedata.normalize("NFKC", line).strip())
            for line in text.splitlines() if line.strip()]


def admission_candidates(material, evidence, warnings):
    """按文书分组，同一份文书优先取入院诊断。不同来源不合并。"""
    groups = defaultdict(list)
    for row in material.admission_sources:
        source = (row["document_type"], str(row.get("document_id") or ""))
        name = str(row.get("diagnosis_name") or "").strip()
        if (source in evidence["documents"] and row.get("diagnosis_type") in {"入院诊断", "初步诊断"}
                and valid(row) and name and not TARGET.search(str(row.get("diagnosis_source") or "") + name)
                and not PLACEHOLDER.search(name)):
            order = str(row.get("diagnosis_no") or "").split("||")[-1]
            groups[source, row["diagnosis_type"]].append((
                int(order) if re.fullmatch(r"\d{1,6}", order) else 999999,
                str(row.get("diagnosis_id") or ""), name,
            ))
    result = []
    def priority(item):
        ((kind, key), label), _ = item
        return kind != "admission_record", label != "入院诊断", key

    for ((kind, key), label), rows in sorted(groups.items(), key=priority):
        positions = [r[0] for r in rows]
        if 999999 in positions or len(set(positions)) != len(positions):
            warnings.append("入院诊断序号不完整或重复，请核实顺序")
        title = "入院记录" if kind == "admission_record" else "首次病程"
        result.append(dict(title=f"{title} · {label}", document_id=key,
                           text="\n".join(name for _, _, name in sorted(rows))))
    return result


def review_material(evidence, diagnoses, comparisons, admission, end, warnings):
    for row in comparisons:
        row["differs"] = _terms(row["text"]) != _terms(admission)
    opinions = sorted(evidence["opinions"], key=lambda x: (x["time"], str(x["document_id"])), reverse=True)
    if not opinions:
        warnings.append("未定位到本次出院决定，请核实上级意见或自动出院手续")
    elif any(x["timing"] != "within" for x in opinions):
        warnings.append("部分病程版本时点不明或晚于截止时间，请对照原始材料")
    late = False
    if end:
        for row in diagnoses:
            when = stamp(row.get("diagnosis_time") or row.get("diagnosis_datetime"))
            if when and instant(when) > instant(end, end=True):
                late = True
                warnings.append("存在晚于出院时点的诊断，仅供回放，请核对历史版本")
                break
    return {"opinions": opinions, "diagnoses": comparisons, "late_diagnosis": late}


_REFUSAL = re.compile(r"拒绝(?:领取|接受|开具|携带)?(?:出院)?(?:带药|领药|取药|用药|服药)|拒领|带药[：:]?(?:患者|家属)?拒绝")
_NONE = re.compile(r"(?:无|未开|未予|不予|不需|无需|没有|取消|暂缓|暂不)(?:开具)?(?:出院)?带药|带药[:：]?无")
_DRUG = re.compile(r"口服|外用|服药|用药|服用|注射|[0-9.]+(?:mg|ml|片|粒|袋|支)|继续带药|带药出院", re.I)
_DOSE = re.compile(r"(\d+(?:\.\d+)?)\s*(mg|ml|g|μg|毫克|毫升|克|微克|片|袋|支|粒|单位)(?![a-z])", re.I)
_ROUTE = re.compile(r"口服|外用|静脉滴注|肌肉注射|皮下注射|滴眼|舌下含服")
_FREQ = re.compile(r"(?:每日|一天|每天|一日)[一二两三四1234]次|\b(?:qd|bid|tid|qid)\b", re.I)


def _measure(match):
    num, unit = match.groups()
    return Decimal(num), {"毫克": "mg", "微克": "μg", "克": "g", "毫升": "ml"}.get(unit, unit.lower())


def _differences(part, dose, route, frequency):
    explicit = re.findall(r"(?:每次|单次(?:剂量)?|一次)(?:口服|服用|服)?[:：]?(" + _DOSE.pattern + ")", part, re.I)
    doses = [_DOSE.fullmatch(x[0]) for x in explicit] if explicit else list(_DOSE.finditer(part))
    locked = _DOSE.fullmatch(dose)
    if doses:
        if (len(doses) != 1 or not locked or (not explicit and re.search(r"规格|共|每片|[×*/]|总量|盒", part))):
            yield "单次剂量与规格或总量需区分"
        elif _measure(doses[0]) != _measure(locked):
            yield "单次剂量或单位需核对"
    if any(x != route for x in _ROUTE.findall(part)):
        yield "给药途径需核对"
    if any(x.lower() != frequency.lower() for x in _FREQ.findall(part)):
        yield "频次需核对"


def medication_issues(advice, medication, none):
    text = re.sub(r"\s+", "", advice)
    errors, tasks = [], []
    if _REFUSAL.search(text):
        errors.append("医嘱涉及拒药，请核实最终领药决定并更新处方或医嘱，拒药不能直接确认为无带药")
    if none:
        if re.search(r"(?:开具|领取|配发|发放|继续|携带)(?:出院)?带药|带药出院|出院带药[:：](?!无|未开|不需|无需)[^。；，]", text):
            errors.append("医嘱含明确带药安排，与无带药决定不一致，请核对最终医嘱")
        elif _DRUG.search(text) or re.search("停药|停服|带药[:：](?!无)", text):
            tasks.append("医嘱涉及用药，请核实院外既有用药与本次无带药结论")
        return errors, tasks
    if _NONE.search(text):
        errors.append("有有效处方但医嘱写明无带药或未开药，请核实最终医嘱与处方")
    names = defaultdict(list)
    for line in medication.splitlines():
        pieces = line.split("，")
        if len(pieces) == 4:
            names[medication_name_without_annotation(pieces[0])].append(pieces[1:])
    for sentence in re.split(r"[。；;\n]", advice):
        phrase = re.sub(r"\s+", "", sentence)
        hits = list(medication_name_mentions(phrase, set(names))) if names else []
        if re.search("停药|停用|停服|禁用", phrase) and (hits or "停药" in phrase or "带药" in phrase):
            tasks.append("请区分已停药、条件性停药及禁止自行停药")
        for j, (pos, name) in enumerate(hits):
            part = phrase[pos + len(name):hits[j+1][0] if j+1 < len(hits) else None]
            if len(names[name]) != 1:
                tasks.append(f"{name}有多项处方，请逐项核对")
            else:
                tasks.extend(f"{name} · {issue}" for issue in _differences(part, *names[name][0]))
    return errors, list(dict.fromkeys(tasks))


def compute_check_id(
    actor: str,
    payload: Any,
    tasks: dict[str, str],
    *,
    validated_supplements: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    extra_fingerprint: dict[str, Any] | None = None,
) -> str:
    """基于审核主体、材料版本、七字段正文、带药决策、核对任务与可选草稿/L2指纹计算防篡改 check_id。"""
    values = payload.values
    decision = payload.medication_decision
    draft_revision = getattr(payload, "draft_revision", None)
    fingerprint: list[Any] = [actor, payload.version, values, decision, payload.none_reason, tasks]
    has_revision = isinstance(draft_revision, int) and not isinstance(draft_revision, bool) and draft_revision > 0
    if validated_supplements or has_revision or extra_fingerprint:
        ext: dict[str, Any] = {
            "draft_revision": int(draft_revision or 0),
            "supplements_fp": supplements_fingerprint(validated_supplements),
        }
        if extra_fingerprint:
            ext["extra"] = extra_fingerprint
        fingerprint.append(ext)
    data = json.dumps(fingerprint, sort_keys=True, ensure_ascii=False).encode()
    return hmac.new(get_settings().JWT_SECRET.encode(), b"discharge-check-v1\0" + data, "sha256").hexdigest()


def preflight(draft, payload, actor):
    """预检和最终审核共用。任何正文、材料、决策或医生变化都会使旧核对单失效。"""
    values = payload.values
    pending = draft.pending_fields(values)
    issues, event_timeline = draft.check_with_timeline(values)
    details = draft.meta["verification"]
    tasks = {}
    decision = payload.medication_decision
    none = decision == "none"
    if details["prescription"] == "available":
        if decision != "verify":
            issues.append("请核对当前有效处方的药名、剂量及单位、途径和频次")
    elif details["prescription"] != "empty":
        issues.append("暂未取得可核验处方，不能确认无带药")
    elif (not none or values.get("medication") != "无出院带药"
          or not payload.none_reason.strip() or PLACEHOLDER.search(payload.none_reason)):
        issues.append("请先查证处方，确无带药时须明确选择并填写核实依据")
    if details["opinions"]:
        tasks["approval"] = "已核实本次出院决定的原句、医师身份与时间，或自动出院请示、告知及签署过程"
    else:
        tasks["approval"] = "未提取到出院决定，已查阅原始病程核实出院意见或自动出院手续"
    if details["late_diagnosis"] or any(
        _terms(d["text"]) != _terms(values.get("admission_dx", "")) for d in details["diagnoses"]
    ):
        tasks["diagnosis"] = "已比对诊断来源、时间和顺序，确认当前诊断口径"
    advice = values.get("advice", "")
    errors, questions = medication_issues(advice, draft.direct["medication"][0], none)
    if any(_REFUSAL.search(o["quote"]) or _NONE.search(o["quote"]) for o in details["opinions"]):
        tasks["prior_rx"] = "病程中存在拒药或无带药表述，已对照当前处方与最终领药决定"
    issues.extend(errors)
    for index, label in enumerate(questions):
        tasks[f"rx_{index}"] = label
    advice_candidates = (details.get("advice_admission") or {}).get("candidates", [])
    raw_supplements = getattr(payload, "confirmed_supplements", None) or []
    draft_revision = getattr(payload, "draft_revision", None)
    validated_supplements = (
        classify_and_validate_supplements(
            raw_supplements,
            actor_id=str(actor or ""),
            tri_key=(
                getattr(payload, "institute_id", ""),
                getattr(payload, "patient_id", ""),
                getattr(payload, "visit_id", ""),
            ),
            draft_revision=int(draft_revision or 0),
        )
        if raw_supplements
        else []
    )
    sup_check = None
    if validated_supplements:
        sup_check = verify_supplements_against_output(
            advice,
            validated_supplements,
            original_text="",
            advice_candidates=advice_candidates,
        )
        for rej_idx, rej in enumerate(sup_check["rejected_unconfirmed_expansions"]):
            if rej.get("code") in {"system_record_claim", "pending_intent_promoted"}:
                issues.append(rej["reason"])
            else:
                tasks[f"supplement_expansion_{rej_idx}"] = f"已核实补充扩写差异：{rej['reason']}"
    advice_check = verify_advice_items(
        advice,
        advice_candidates,
        staff_names=getattr(draft, "staff_names", ()),
    )
    advice_task_idx = 0
    for item in advice_check["unverified_items"]:
        if validated_supplements and is_clause_confirmed_by_supplement(item["text"], validated_supplements):
            continue
        tasks[f"advice_{advice_task_idx}"] = f"已对照原始病历核实出院医嘱差异：{item['reason']}"
        advice_task_idx += 1
    for index, item in enumerate(event_timeline):
        if item["status"] == "ambiguous":
            day_text = f"（住院第{item['day']}天）" if item["day"] >= 1 else ""
            tasks[f"event_{index}"] = f"已核对 {item['date']}{day_text} {item['event']}事件：{item['note']}"
    token = compute_check_id(
        actor,
        payload,
        tasks,
        validated_supplements=validated_supplements,
    )
    result = dict(
        issues=list(dict.fromkeys(issues)),
        pending=pending,
        tasks=tasks,
        check_id=token,
        event_timeline=event_timeline,
    )
    if sup_check is not None:
        result["supplements_verification"] = sup_check
    return result
