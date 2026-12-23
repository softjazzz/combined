"""草稿态 L1+L2 质控引擎（PRD V1.1 §4.4 & AC-10）。

核心约束：
1. L1 强阻断绝不降级：preflight_result["issues"] 与 ["pending"] 全部无损归入 must_fix；
2. L2 真实消费医生当前正在编辑的 values 内存态草稿，绝不读旧冻结 discharge_record，绝不写回正式质控任务表；
3. 同问题合并展示且保留较严级别（must_fix 绝不被降为 targeted_check）；
4. 未到评估时点（not_at_eval_point）、证据不足（evidence_insufficient）、执行失败（execution_failed）、
   暂停规则（paused）、不适用（not_applicable）严格分流展示，绝不计入 passed_rules，且 can_ai_fix 必为 False。
"""
from __future__ import annotations

from datetime import timedelta
import hashlib
import inspect
import json
import re
from typing import Any, Mapping, Sequence

from ..luxian_0609.extended_document.discharge_course import _has_course_body
from ..luxian_0609.extended_document.discharge_family import (
    medication_identity_matches,
    medication_name_without_annotation,
)
from ..luxian_0609.extended_document.discharge_medication_details import (
    medication_assessment,
)
from ..frontpage_qc_v2.loader import is_discharge_diagnosis_type
from .coverage import build_material_coverage
from .draft import CANCER, Draft, TITLES, clean
from .facts import PLACEHOLDER, TARGET, instant, stamp
from .sources import Material, valid
from .timeline import evaluate_event_timeline
from .verification import medication_issues

_TITLE_TO_FIELD: dict[str, str] = {title: key for key, title in TITLES.items()}

# 诊疗经过叙事三要素（与 luxian_0609/extended_document/discharge_course_stages.py FIELDS 对齐）
_COURSE_TREATMENT_RE = re.compile(
    r"给予|予以|予|治疗|抗感染|抗菌|抗炎|补液|对症|支持|止痛|镇痛|降压|降糖|降脂|抗凝|"
    r"扩容|利尿|雾化|吸氧|手术|切除|置管|穿刺|活检|化疗|放疗|靶向|免疫|输血|输注|抢救|"
    r"调整|换药|清创|引流|口服|静滴|静脉|行.{1,16}术"
)
_COURSE_EVOLUTION_RE = re.compile(
    r"体温|症状|疼痛|咳嗽|发热|呼吸|血压|心率|复查|查体|指标|数值|检验|检查|提示|较前|"
    r"逐渐|波动|加重|减轻|缓解|消退|下降|升高|改善|好转|变化|稳定|平稳|恢复|未见|恶化|进展|术后"
)
_COURSE_OUTCOME_RE = re.compile(
    r"好转|治愈|痊愈|缓解|改善|平稳|稳定|恢复良好|顺利|达出院标准|可出院|准予出院|"
    r"病情稳定|未愈|自动出院|转院|控制|正常|消退|有效|明显减轻|体温正常|症状消失"
)

# 肿瘤后续计划确定性核查（与 draft.py & oncology_plan_facts.py 口径一致）
_ONCOLOGY_TREATMENT_RE = re.compile(
    r"治疗|诊疗|化疗|放疗|靶向|免疫|内分泌|手术|肿瘤(?:科|门诊|专科)|血液(?:科|门诊)|胸外"
)
_ONCOLOGY_FOLLOWUP_RE = re.compile(r"随访|复诊|复查|随诊|返院|监测")
_ONCOLOGY_TIMEPOINT_RE = re.compile(
    r"[\d一二三四五六七八九十两半]+\s*(?:日|天|周|个?月|年)|\d{4}-\d{1,2}-\d{1,2}|定期|每[周月季年]"
)
_ONCOLOGY_VAGUE_ONLY_RE = re.compile(
    r"^(?:[\d一二三四五六七八九十]+[、.．]\s*)?(?:注意休息|避免劳累|加强营养|清淡饮食|不适随诊|不适就诊|门诊随诊|建议外院继续治疗|建议院外继续治疗)[。；;，,\s]*$"
)

# 上级医师同意出院 / 自动出院参考线索（仅用于 replay 参考提示，不替代终末质控）
_SENIOR_APPROVAL_RE = re.compile(
    r"(?:上级医师|主任医师|副主任医师|主治医师|查房).{0,24}(?:同意|准予|可|予以)出院"
    r"|(?:同意|准予|可办理)出院"
)
_AUTO_DISCHARGE_SIGNED_RE = re.compile(
    r"自动出院.*(?:签署|签字|签订)|(?:签署|签字|签订).*自动出院"
)

_FIELD_LABEL_CN = {
    "drug_name": "药名",
    "dose": "剂量及单位",
    "route": "给药途径",
    "duration": "频次/疗程",
}
_REASON_LABEL_CN = {
    "missing": "缺失",
    "unit_missing": "缺少单位",
    "unit_suspect": "单位疑似错拼",
}


def _draft_values_fingerprint(values: Mapping[str, str]) -> str:
    canonical = {key: str(values.get(key) or "") for key in TITLES}
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _merge_evidence_refs(
    existing: list[dict[str, Any]],
    extra: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    seen = {
        json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
        for item in existing
    }
    merged = list(existing)
    for ref in extra:
        item = dict(ref)
        sig = json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
        if sig not in seen:
            seen.add(sig)
            merged.append(item)
    return merged


class _QcCollector:
    """合并 L1 与 L2 检出项，严格保留较严级别（must_fix 永不降级为 targeted_check）。"""

    def __init__(self) -> None:
        self.must_fix: list[dict[str, Any]] = []
        self.targeted_check: list[dict[str, Any]] = []
        self.notice_or_unassessed: list[dict[str, Any]] = []
        self.passed_rules: list[dict[str, Any]] = []
        self._must_by_key: dict[str, dict[str, Any]] = {}
        self._target_by_key: dict[str, dict[str, Any]] = {}
        self._notice_keys: set[tuple[str, str]] = set()
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    def add_must_fix(
        self,
        *,
        rule_id: str,
        field_key: str,
        message: str,
        source: str,
        evidence_refs: Sequence[Mapping[str, Any]] = (),
        can_ai_fix: bool = False,
        dedup_key: str | None = None,
        item_id: str | None = None,
    ) -> None:
        key = dedup_key or f"msg:{rule_id}:{field_key}:{message}"
        # 若同问题此前在 targeted_check 中，立刻升级移除，保留较严级别 must_fix
        if key in self._target_by_key:
            promoted = self._target_by_key.pop(key)
            self.targeted_check = [t for t in self.targeted_check if t is not promoted]
            evidence_refs = _merge_evidence_refs(list(promoted.get("evidence_refs") or []), evidence_refs)

        if key in self._must_by_key:
            existing = self._must_by_key[key]
            if source not in existing["source"].split("+"):
                existing["source"] = f"{existing['source']}+{source}"
            existing["evidence_refs"] = _merge_evidence_refs(existing["evidence_refs"], evidence_refs)
            existing["can_ai_fix"] = bool(existing["can_ai_fix"] and can_ai_fix)
            if message and message not in existing["message"] and len(message) > len(existing["message"]):
                existing["message"] = message
            return

        entry = {
            "id": item_id or self._next_id("mf"),
            "rule_id": rule_id,
            "field_key": field_key,
            "message": message,
            "source": source,
            "evidence_refs": [dict(r) for r in evidence_refs],
            "can_ai_fix": bool(can_ai_fix),
        }
        self._must_by_key[key] = entry
        self.must_fix.append(entry)

    def add_targeted_check(
        self,
        *,
        task_key: str,
        rule_id: str,
        field_key: str,
        message: str,
        evidence_refs: Sequence[Mapping[str, Any]] = (),
        can_ai_fix: bool = False,
        dedup_key: str | None = None,
        item_id: str | None = None,
    ) -> None:
        key = dedup_key or f"task:{task_key}"
        # 若同问题已在 must_fix，严禁降级为 targeted_check，仅合并依据！
        if key in self._must_by_key:
            existing = self._must_by_key[key]
            existing["evidence_refs"] = _merge_evidence_refs(existing["evidence_refs"], evidence_refs)
            return

        if key in self._target_by_key:
            existing = self._target_by_key[key]
            existing["evidence_refs"] = _merge_evidence_refs(existing["evidence_refs"], evidence_refs)
            return

        entry = {
            "id": item_id or self._next_id("tc"),
            "task_key": task_key,
            "rule_id": rule_id,
            "field_key": field_key,
            "message": message,
            "evidence_refs": [dict(r) for r in evidence_refs],
            "can_ai_fix": bool(can_ai_fix),
        }
        self._target_by_key[key] = entry
        self.targeted_check.append(entry)

    def add_notice(
        self,
        *,
        rule_id: str,
        sub_status: str,
        field_key: str,
        message: str,
        next_step: str,
        item_id: str | None = None,
    ) -> None:
        key = (rule_id, sub_status)
        if key in self._notice_keys:
            return
        self._notice_keys.add(key)
        self.notice_or_unassessed.append({
            "id": item_id or self._next_id("nu"),
            "rule_id": rule_id,
            "sub_status": sub_status,
            "field_key": field_key,
            "message": message,
            "next_step": next_step,
            "can_ai_fix": False,
        })

    def add_passed(self, *, rule_id: str, field_key: str, label: str, message: str) -> None:
        if any(p["rule_id"] == rule_id for p in self.passed_rules):
            return
        self.passed_rules.append({
            "rule_id": rule_id,
            "field_key": field_key,
            "label": label,
            "message": message,
        })

    def has_blocking_or_pending_for_rule(self, rule_id: str) -> bool:
        return any(item["rule_id"] == rule_id for item in self.must_fix) or any(
            item["rule_id"] == rule_id for item in self.targeted_check
        ) or any(item["rule_id"] == rule_id for item in self.notice_or_unassessed)


def _classify_l1_issue(
    message: str,
    values: Mapping[str, str],
    event_by_note: Mapping[str, Mapping[str, Any]],
) -> tuple[str, str, list[dict[str, Any]], bool, str | None]:
    """将 L1 preflight issues 映射为 (rule_id, field_key, evidence_refs, can_ai_fix, dedup_key)。"""
    if message in event_by_note:
        ev = event_by_note[message]
        return (
            "LX0609-08-01-05",
            "course",
            [{
                "document_id": ev.get("document_id", ""),
                "document_type": ev.get("document_type", ""),
                "title": ev.get("title", ""),
                "time": ev.get("time", ""),
                "quote": ev.get("quote", ""),
            }],
            True,
            f"event:{ev.get('event_key', '')}",
        )

    if "贫血分级与血红蛋白数值不符" in message:
        for fk in ("entry", "course", "condition"):
            if "贫血" in str(values.get(fk) or ""):
                return ("L1-ANEMIA-HB", fk, [], True, f"l1:anemia_hb:{message}")
        return ("L1-ANEMIA-HB", "course", [], True, f"l1:anemia_hb:{message}")

    if "疑似后期信息倒灌" in message:
        return ("L1-ENTRY-FUTURE-LEAK", "entry", [], True, f"l1:entry_leak:{message}")

    if "疑似根据出院诊断倒推" in message:
        return ("L1-PATHOLOGY-BACK-INFERENCE", "course", [], True, "l1:pathology_back_inference")

    if "肿瘤后续治疗安排" in message:
        return ("LX0609-08-01-04", "advice", [], False, "rule:LX0609-08-01-04")

    if "每项带药请按" in message:
        return ("LX0609-08-01-02", "medication", [], False, "rx:format")

    if "请核对当前有效处方的药名" in message:
        return ("LX0609-08-01-02", "medication", [], False, "rx:verify_decision")

    if "暂未取得可核验处方" in message or "暂未取得完整" in message or "出院处方" in message or "处方" in message:
        if "内容或顺序不符" in message:
            return ("LX0609-08-01-02", "medication", [], False, "rx:locked_mismatch")
        if "确无带药" in message:
            return ("LX0609-08-01-02", "medication", [], False, "rx:none_confirm")
        if "有有效处方但医嘱写明无带药" in message:
            return ("LX0609-08-01-02", "advice", [], False, "rx:active_conflict")
        return ("LX0609-08-01-02", "medication", [], False, f"rx:source:{message}")

    if "医嘱涉及拒药" in message:
        return ("LX0609-08-01-02", "advice", [], False, "rx:refusal")

    if "与无带药决定不一致" in message:
        return ("LX0609-08-01-02", "advice", [], False, "rx:none_conflict")

    if "请精简整段复制" in message:
        return ("L1-COPY-PASTE", "entry", [], True, "l1:copy_paste")

    for title, field_key in _TITLE_TO_FIELD.items():
        if message.startswith(title) and "缺失或含占位符" in message:
            return ("L1-MISSING-OR-PLACEHOLDER", field_key, [], False, f"l1:missing:{field_key}")
        if message.startswith(title) and "内容或顺序不符" in message:
            rule_id = "LX0609-08-01-02" if field_key == "medication" else "L1-LOCKED-SOURCE-MISMATCH"
            dedup = "rx:locked_mismatch" if field_key == "medication" else f"l1:locked:{field_key}"
            return (rule_id, field_key, [], False, dedup)

    if "诊断" in message:
        return ("L1-DIAGNOSIS-BLOCKER", "discharge_dx", [], False, f"l1:dx:{message}")

    return ("L1-BLOCKER", "global", [], False, f"l1:other:{message}")


def _ingest_l1_preflight(
    collector: _QcCollector,
    draft: Draft,
    values: Mapping[str, str],
    preflight_result: Mapping[str, Any],
    live_timeline: Sequence[Mapping[str, Any]],
) -> None:
    """将 L1 preflight 的全部 issues、pending、tasks 无损导入对应分层。"""
    combined_timeline = list(preflight_result.get("event_timeline") or ()) + list(live_timeline)
    event_by_note: dict[str, Mapping[str, Any]] = {}
    for item in combined_timeline:
        note = clean(item.get("note"))
        if note and note not in event_by_note:
            event_by_note[note] = item

    # 1. L1 issues -> 全部无损入 must_fix
    for idx, issue in enumerate(preflight_result.get("issues") or ()):
        msg = clean(issue)
        if not msg:
            continue
        rule_id, field_key, evidence_refs, can_ai_fix, dedup_key = _classify_l1_issue(
            msg, values, event_by_note,
        )
        collector.add_must_fix(
            rule_id=rule_id,
            field_key=field_key,
            message=msg,
            source="L1",
            evidence_refs=evidence_refs,
            can_ai_fix=can_ai_fix,
            dedup_key=dedup_key,
            item_id=f"l1_issue_{idx}",
        )

    # 2. L1 pending -> 全部无损入 must_fix
    for field_key in preflight_result.get("pending") or ():
        fk = clean(field_key)
        if not fk:
            continue
        title = TITLES.get(fk, fk)
        collector.add_must_fix(
            rule_id="L1-PENDING-FIELD",
            field_key=fk,
            message=f"请先核定{title}（当前尚未取得结构化{title}）",
            source="L1",
            evidence_refs=[],
            can_ai_fix=False,
            dedup_key=f"l1:pending:{fk}",
            item_id=f"l1_pending_{fk}",
        )

    # 3. L1 tasks -> targeted_check
    verification = draft.meta.get("verification") or {}
    preflight_timeline = list(preflight_result.get("event_timeline") or live_timeline)
    tasks = preflight_result.get("tasks") or {}
    for task_key, task_msg in tasks.items():
        tk = clean(task_key)
        msg = clean(task_msg)
        if not tk or not msg:
            continue
        if tk == "approval":
            refs = [
                {
                    "document_id": o.get("document_id", ""),
                    "document_type": o.get("document_type", ""),
                    "title": o.get("title", ""),
                    "time": o.get("time", ""),
                    "quote": o.get("quote", ""),
                }
                for o in (verification.get("opinions") or ())[:3]
            ]
            collector.add_targeted_check(
                task_key=tk,
                rule_id="L1-APPROVAL-CHECK",
                field_key="condition",
                message=msg,
                evidence_refs=refs,
                can_ai_fix=False,
                dedup_key="task:approval",
            )
        elif tk == "diagnosis":
            refs = [
                {"title": d.get("title", ""), "document_id": d.get("document_id", ""), "quote": d.get("text", "")}
                for d in (verification.get("diagnoses") or ())[:4]
            ]
            collector.add_targeted_check(
                task_key=tk,
                rule_id="L1-DIAGNOSIS-CHECK",
                field_key="admission_dx",
                message=msg,
                evidence_refs=refs,
                can_ai_fix=False,
                dedup_key="task:diagnosis",
            )
        elif tk == "prior_rx" or tk.startswith("rx_"):
            collector.add_targeted_check(
                task_key=tk,
                rule_id="LX0609-08-01-02",
                field_key="medication" if tk == "prior_rx" else "advice",
                message=msg,
                evidence_refs=[],
                can_ai_fix=False,
                dedup_key=f"task:{tk}",
            )
        elif tk.startswith("advice_"):
            cands = ((verification.get("advice_admission") or {}).get("candidates") or ())[:4]
            refs = [
                {
                    "document_id": c.get("document_id", ""),
                    "document_type": c.get("document_type", ""),
                    "title": c.get("title", ""),
                    "time": c.get("time", ""),
                    "quote": c.get("quote", ""),
                }
                for c in cands
            ]
            collector.add_targeted_check(
                task_key=tk,
                rule_id="L1-ADVICE-VERIFY",
                field_key="advice",
                message=msg,
                evidence_refs=refs,
                can_ai_fix=False,
                dedup_key=f"task:{tk}",
            )
        elif tk.startswith("event_"):
            ev_refs: list[dict[str, Any]] = []
            dedup = f"task:{tk}"
            try:
                ev_idx = int(tk.split("_", 1)[1])
                if 0 <= ev_idx < len(preflight_timeline):
                    ev = preflight_timeline[ev_idx]
                    ev_refs.append({
                        "document_id": ev.get("document_id", ""),
                        "document_type": ev.get("document_type", ""),
                        "title": ev.get("title", ""),
                        "time": ev.get("time", ""),
                        "quote": ev.get("quote", ""),
                    })
                    if ev.get("event_key"):
                        dedup = f"event_amb:{ev['event_key']}"
            except ValueError:
                pass
            collector.add_targeted_check(
                task_key=tk,
                rule_id="LX0609-08-01-05",
                field_key="course",
                message=msg,
                evidence_refs=ev_refs,
                can_ai_fix=True,
                dedup_key=dedup,
            )
        else:
            collector.add_targeted_check(
                task_key=tk,
                rule_id="L1-TASK",
                field_key="global",
                message=msg,
                evidence_refs=[],
                can_ai_fix=False,
                dedup_key=f"task:{tk}",
            )


def _extract_active_rx_items(material: Material) -> list[dict[str, Any]]:
    rx = material.prescriptions if isinstance(material.prescriptions, Mapping) else {}
    items: list[dict[str, Any]] = []
    for group in rx.get("prescriptions") or ():
        if not isinstance(group, Mapping):
            continue
        for item in group.get("items") or ():
            if not isinstance(item, Mapping):
                continue
            drug_name = clean(item.get("drug_name") or item.get("generic_name") or item.get("brand_name"))
            if not drug_name:
                continue
            aliases = list(dict.fromkeys(
                n for n in (
                    clean(item.get("drug_name")),
                    clean(item.get("generic_name")),
                    clean(item.get("brand_name")),
                ) if n
            ))
            items.append({
                "drug_name": drug_name,
                "aliases": aliases,
                "single_dose_display": clean(item.get("single_dose_display")),
                "route": clean(item.get("route")),
                "frequency": clean(item.get("frequency")),
            })
    return items


def _parse_draft_medication_lines(med_text: str) -> tuple[list[dict[str, str]], list[str]]:
    """解析当前草稿 values['medication'] 逐行带药明细。"""
    parsed: list[dict[str, str]] = []
    malformed: list[str] = []
    for raw_line in str(med_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in re.split(r"[，,]", line)]
        if len(parts) < 4:
            malformed.append(line)
            parsed.append({
                "drug_name": parts[0] if len(parts) > 0 else "",
                "dose": parts[1] if len(parts) > 1 else "",
                "route": parts[2] if len(parts) > 2 else "",
                "frequency": parts[3] if len(parts) > 3 else "",
            })
        else:
            parsed.append({
                "drug_name": parts[0],
                "dose": parts[1],
                "route": parts[2],
                "frequency": "，".join(parts[3:]),
            })
    return parsed, malformed


def _evaluate_rule_08_01_02(
    collector: _QcCollector,
    material: Material,
    draft: Draft,
    values: Mapping[str, str],
) -> None:
    """LX0609-08-01-02（出院带药详细程度，直检当前草稿 values['medication'] + values['advice']）。"""
    rule_id = "LX0609-08-01-02"
    rx_status = clean(draft.meta.get("verification", {}).get("prescription"))
    med_text = clean(values.get("medication"))
    advice_text = clean(values.get("advice"))

    if rx_status not in {"available", "empty"}:
        collector.add_notice(
            rule_id=rule_id,
            sub_status="evidence_insufficient",
            field_key="medication",
            message="出院带药处方来源查询失败或不完整，暂无法完成带药详细程度直检，严禁直接按无带药放行",
            next_step="请核实院内处方系统后重新读取资料",
        )
        return

    if rx_status == "empty":
        if med_text == "无出院带药":
            errors, questions = medication_issues(advice_text, "", True)
            for err in errors:
                dedup = "rx:refusal" if "拒药" in err else "rx:none_conflict"
                collector.add_must_fix(
                    rule_id=rule_id,
                    field_key="advice",
                    message=err,
                    source="L2",
                    can_ai_fix=False,
                    dedup_key=dedup,
                )
            for idx, q in enumerate(questions):
                collector.add_targeted_check(
                    task_key=f"l2_rx_{idx}",
                    rule_id=rule_id,
                    field_key="advice",
                    message=q,
                    can_ai_fix=False,
                    dedup_key=f"rx_q:{q}",
                )
            if not collector.has_blocking_or_pending_for_rule(rule_id):
                collector.add_passed(
                    rule_id=rule_id,
                    field_key="medication",
                    label="出院带药详细程度",
                    message="处方确认为空且草稿已按无出院带药核实，医嘱无冲突",
                )
            return

        if not med_text or PLACEHOLDER.search(med_text):
            collector.add_must_fix(
                rule_id=rule_id,
                field_key="medication",
                message="处方核验为空但草稿出院带药栏目为空或含占位符，请确认无出院带药或补全规范带药明细",
                source="L2",
                can_ai_fix=False,
                dedup_key="l1:missing:medication",
            )
            return

        # 处方为空但医生手工录入了带药：逐行校验四要素并提醒与处方来源核对
        parsed, malformed = _parse_draft_medication_lines(med_text)
        _missing, med_issues, _pending = medication_assessment(parsed)
        if malformed or med_issues:
            detail = "；".join(
                f"{row['drug_name'] or '未命名药品'}缺{_FIELD_LABEL_CN.get(row['field'], row['field'])}"
                f"（{_REASON_LABEL_CN.get(row['reason'], row['reason'])}）"
                for row in med_issues
            )
            collector.add_must_fix(
                rule_id=rule_id,
                field_key="medication",
                message=f"当前草稿出院带药明细不完整：{detail or '请按“药名，剂量及单位，途径，频次”填写'}",
                source="L2",
                can_ai_fix=False,
                dedup_key="rx:format",
            )
        collector.add_targeted_check(
            task_key="l2_rx_empty_mismatch",
            rule_id=rule_id,
            field_key="medication",
            message="当前草稿录入了出院带药，但 CDM 未查到有效出院带药处方，请核实处方是否尚未开立或同步",
            can_ai_fix=False,
            dedup_key="rx:empty_but_written",
        )
        return

    # rx_status == "available"：必须逐药比对当前草稿 values["medication"] 与有效处方
    active_rx = _extract_active_rx_items(material)
    if not med_text or med_text == "无出院带药" or PLACEHOLDER.search(med_text):
        rx_names = "、".join(item["drug_name"] for item in active_rx[:5])
        collector.add_must_fix(
            rule_id=rule_id,
            field_key="medication",
            message=f"存在有效出院带药处方（{rx_names}），但当前编辑草稿出院带药栏目为空、含占位符或写明无带药，请核补处方明细",
            source="L2",
            can_ai_fix=False,
            dedup_key="rx:locked_mismatch",
        )
        return

    parsed, malformed = _parse_draft_medication_lines(med_text)
    draft_names = [row["drug_name"] for row in parsed if row.get("drug_name")]

    # 1. 检出漏写有效处方药
    omitted_drugs: list[str] = []
    for rx_item in active_rx:
        matched = any(
            medication_identity_matches(doc_name, alias)
            or medication_name_without_annotation(doc_name) == medication_name_without_annotation(alias)
            for doc_name in draft_names
            for alias in rx_item["aliases"]
        )
        if not matched:
            omitted_drugs.append(rx_item["drug_name"])

    if omitted_drugs:
        collector.add_must_fix(
            rule_id=rule_id,
            field_key="medication",
            message=f"当前编辑草稿漏写有效出院处方药：{'、'.join(omitted_drugs)}，请对照出院带药处方补齐",
            source="L2",
            evidence_refs=[{"drug_name": name, "source": "inpat_prescription"} for name in omitted_drugs],
            can_ai_fix=False,
            dedup_key="rx:omitted_drugs",
        )

    # 2. 复用 luxian_0609 medication_assessment 检查当前草稿逐药四要素（药名、剂量及单位、途径、频次）
    _missing, med_issues, _pending = medication_assessment(parsed)
    if malformed or med_issues:
        details = [
            f"{row['drug_name'] or '未命名药品'}{_FIELD_LABEL_CN.get(row['field'], row['field'])}"
            f"{_REASON_LABEL_CN.get(row['reason'], row['reason'])}"
            for row in med_issues
        ]
        collector.add_must_fix(
            rule_id=rule_id,
            field_key="medication",
            message=(
                f"当前编辑草稿带药明细存在缺项：{'；'.join(details)}"
                if details
                else "当前编辑草稿带药格式不规范，每项带药须含“药名，剂量及单位，给药途径，频次”"
            ),
            source="L2",
            can_ai_fix=False,
            dedup_key="rx:format",
        )

    # 3. 核查当前草稿 values["advice"] 与带药是否存在硬冲突或剂量/途径/频次歧义
    errors, questions = medication_issues(advice_text, med_text, False)
    for err in errors:
        dedup = "rx:refusal" if "拒药" in err else "rx:active_conflict"
        collector.add_must_fix(
            rule_id=rule_id,
            field_key="advice",
            message=err,
            source="L2",
            can_ai_fix=False,
            dedup_key=dedup,
        )
    existing_tc_msgs = {item["message"] for item in collector.targeted_check}
    for idx, q in enumerate(questions):
        if q in existing_tc_msgs:
            continue
        collector.add_targeted_check(
            task_key=f"l2_rx_{idx}",
            rule_id=rule_id,
            field_key="advice",
            message=q,
            can_ai_fix=False,
            dedup_key=f"rx_q:{q}",
        )

    if not collector.has_blocking_or_pending_for_rule(rule_id):
        collector.add_passed(
            rule_id=rule_id,
            field_key="medication",
            label="出院带药详细程度",
            message=f"当前编辑草稿已完整覆盖全部 {len(active_rx)} 项有效处方药，药名、剂量及单位、途径与频次齐全",
        )


def _invoke_l2_model_runner(
    runner: Any,
    *,
    rule_id: str,
    material: Material,
    draft: Draft,
    values: Mapping[str, str],
    confirmed_supplements: Sequence[Mapping[str, Any]],
) -> Any:
    """安全调用可选的 l2_model_runner（支持函数或带 evaluate/run 方法的对象）。"""
    fn = runner
    if not callable(fn):
        for attr in ("evaluate", "run", "__call__"):
            candidate = getattr(runner, attr, None)
            if callable(candidate):
                fn = candidate
                break
    payload = {
        "rule_id": rule_id,
        "values": dict(values),
        "draft_meta": dict(draft.meta),
        "confirmed_supplements": list(confirmed_supplements),
    }
    args: tuple[Any, ...] = ()
    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(fn)
    except (ValueError, TypeError):
        args = (rule_id, values)
    else:
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs = {
                "rule_id": rule_id,
                "values": values,
                "draft": draft,
                "material": material,
                "confirmed_supplements": confirmed_supplements,
            }
        else:
            available = {
                "rule_id": rule_id,
                "values": values,
                "draft": draft,
                "material": material,
                "payload": payload,
                "confirmed_supplements": confirmed_supplements,
            }
            matched = {name: available[name] for name in params if name in available}
            if matched:
                kwargs = matched
            elif len(params) == 1:
                args = (payload,)
            elif len(params) == 2:
                args = (rule_id, values)
            else:
                args = (rule_id, values, draft)
        # 仅在签名绑定阶段做适配回退；绝不在函数体抛出 TypeError/ValueError 后重调，保留真实失败原因。
        try:
            sig.bind(*args, **kwargs)
        except TypeError:
            try:
                sig.bind(rule_id, values)
                args, kwargs = (rule_id, values), {}
            except TypeError:
                pass
    return fn(*args, **kwargs)


def _has_substantive_oncology_plan(advice_text: str) -> bool:
    text = clean(advice_text)
    if not text or PLACEHOLDER.search(text):
        return False
    clauses = [c.strip() for c in re.split(r"[。！？；;\n]+", text) if c.strip()]
    non_vague = [c for c in clauses if not _ONCOLOGY_VAGUE_ONLY_RE.fullmatch(c)]
    if not non_vague:
        return False
    joined = "。".join(non_vague)
    return bool(
        _ONCOLOGY_TREATMENT_RE.search(joined)
        and _ONCOLOGY_FOLLOWUP_RE.search(joined)
        and _ONCOLOGY_TIMEPOINT_RE.search(joined)
    )


def _evaluate_rule_08_01_04(
    collector: _QcCollector,
    material: Material,
    draft: Draft,
    values: Mapping[str, str],
    confirmed_supplements: Sequence[Mapping[str, Any]],
    l2_model_runner: Any,
) -> None:
    """LX0609-08-01-04（恶性肿瘤后续治疗计划，直检当前草稿 discharge_dx + advice + course）。"""
    rule_id = "LX0609-08-01-04"
    discharge_dx = clean(values.get("discharge_dx"))
    advice_text = clean(values.get("advice"))
    course_text = clean(values.get("course"))

    is_oncology = bool(draft.meta.get("oncology")) or bool(CANCER.search(discharge_dx))
    if not is_oncology:
        for row in material.diagnoses:
            if valid(row) and not TARGET.search(clean(row.get("diagnosis_source"))):
                if CANCER.search(clean(row.get("diagnosis_code")) + clean(row.get("diagnosis_name"))):
                    is_oncology = True
                    break

    if not is_oncology:
        has_structured_discharge_dx = any(
            valid(row)
            and not TARGET.search(clean(row.get("diagnosis_source")))
            and is_discharge_diagnosis_type(row.get("diagnosis_type"))
            and clean(row.get("diagnosis_name"))
            for row in material.diagnoses
        )
        if not discharge_dx and not has_structured_discharge_dx:
            collector.add_notice(
                rule_id=rule_id,
                sub_status="evidence_insufficient",
                field_key="discharge_dx",
                message="当前未取得出院诊断（待医生补充），暂无法排除恶性肿瘤或判定肿瘤后续治疗计划规则是否适用",
                next_step="请先核实并补齐出院诊断，再重新运行质控判定恶性肿瘤后续治疗计划适用性",
            )
            return
        collector.add_notice(
            rule_id=rule_id,
            sub_status="not_applicable",
            field_key="advice",
            message="当前病例未见恶性肿瘤诊断，恶性肿瘤后续治疗计划规则不适用",
            next_step="无需填写肿瘤专项后续治疗计划",
        )
        return

    # 可选模型语义复核：若传入且抛异常/超时，必须标 execution_failed 且绝不计入 passed_rules！
    if l2_model_runner is not None:
        try:
            outcome = _invoke_l2_model_runner(
                l2_model_runner,
                rule_id=rule_id,
                material=material,
                draft=draft,
                values=values,
                confirmed_supplements=confirmed_supplements,
            )
        except Exception as exc:
            err_kind = "超时" if isinstance(exc, TimeoutError) else type(exc).__name__
            collector.add_notice(
                rule_id=rule_id,
                sub_status="execution_failed",
                field_key="advice",
                message=f"恶性肿瘤后续治疗计划 L2 语义校验执行失败（{err_kind}），未判定为通过，请人工核对出院医嘱",
                next_step="请人工核对当前草稿出院医嘱中的后续治疗方向、复诊时间及随访要求，或稍后重试",
            )
            return

        if isinstance(outcome, Mapping):
            state = clean(outcome.get("state") or outcome.get("status")).lower()
            reason = clean(outcome.get("reason") or outcome.get("message"))
            if state in {"execution_failed", "error", "timeout", "technical_error"} or outcome.get("error"):
                collector.add_notice(
                    rule_id=rule_id,
                    sub_status="execution_failed",
                    field_key="advice",
                    message=reason or "恶性肿瘤后续治疗计划 L2 语义校验执行失败，未判定为通过，请人工核对",
                    next_step="请人工核对出院医嘱肿瘤后续治疗及随访计划，或稍后重试",
                )
                return
            if state in {"not_documented", "explicit_no_plan", "missing", "non_compliant", "fail", "must_fix"} or outcome.get("passed") is False:
                collector.add_must_fix(
                    rule_id=rule_id,
                    field_key="advice",
                    message=reason or "当前编辑草稿出院医嘱缺少明确的恶性肿瘤后续治疗安排、复诊时间或随访要求",
                    source="L2",
                    can_ai_fix=False,
                    dedup_key="rule:LX0609-08-01-04",
                )
                return
            if state in {"unknown", "ambiguous", "uncertain", "targeted_check"}:
                collector.add_targeted_check(
                    task_key="l2_oncology_plan",
                    rule_id=rule_id,
                    field_key="advice",
                    message=reason or "恶性肿瘤后续治疗计划表述存在歧义，请医生人工确认出院医嘱",
                    can_ai_fix=False,
                    dedup_key="rule:LX0609-08-01-04",
                )
                return
            if state in {"treatment", "follow_up", "both", "compliant", "passed", "pass"} or outcome.get("passed") is True:
                # 若确定性核查已发现明显缺失或 L1 已阻断，仍不得放行
                if _has_substantive_oncology_plan(advice_text) and not collector.has_blocking_or_pending_for_rule(rule_id):
                    collector.add_passed(
                        rule_id=rule_id,
                        field_key="advice",
                        label="恶性肿瘤后续治疗计划",
                        message="当前编辑草稿已明确恶性肿瘤后续治疗方向、随访复查要求及时间节点",
                    )
                    return
                if not _has_substantive_oncology_plan(advice_text):
                    collector.add_must_fix(
                        rule_id=rule_id,
                        field_key="advice",
                        message="当前编辑草稿出院医嘱缺少明确的恶性肿瘤后续治疗安排、复诊时间或随访要求",
                        source="L2",
                        can_ai_fix=False,
                        dedup_key="rule:LX0609-08-01-04",
                    )
                    return
                return

        # 无法解析的模型返回：fail-closed 标 execution_failed，绝不误判为通过
        collector.add_notice(
            rule_id=rule_id,
            sub_status="execution_failed",
            field_key="advice",
            message="恶性肿瘤后续治疗计划 L2 语义校验返回格式不可解析，未判定为通过，请人工核对",
            next_step="请人工核对出院医嘱中的肿瘤后续治疗与随访计划",
        )
        return

    # 确定性直检路径：直接消费当前草稿 values["advice"]（及提示 values["course"] 中的未同步线索）
    if _has_substantive_oncology_plan(advice_text):
        if not collector.has_blocking_or_pending_for_rule(rule_id):
            collector.add_passed(
                rule_id=rule_id,
                field_key="advice",
                label="恶性肿瘤后续治疗计划",
                message="当前编辑草稿出院医嘱已明确肿瘤后续治疗安排、随访复诊及时间节点",
            )
        return

    missing_parts: list[str] = []
    if not _ONCOLOGY_TREATMENT_RE.search(advice_text):
        missing_parts.append("后续治疗/专科诊疗安排")
    if not _ONCOLOGY_FOLLOWUP_RE.search(advice_text):
        missing_parts.append("复诊/随访要求")
    if not _ONCOLOGY_TIMEPOINT_RE.search(advice_text):
        missing_parts.append("明确时间节点")
    hint = ""
    if course_text and _ONCOLOGY_TREATMENT_RE.search(course_text) and _ONCOLOGY_FOLLOWUP_RE.search(course_text):
        hint = "（诊疗经过中存在相关随访/治疗线索，尚未落实到出院医嘱）"
    collector.add_must_fix(
        rule_id=rule_id,
        field_key="advice",
        message=(
            f"当前编辑草稿出院医嘱缺少恶性肿瘤{'、'.join(missing_parts) or '实质性后续治疗及随访计划'}，"
            f"请核实并补齐{hint}"
        ),
        source="L2",
        can_ai_fix=False,
        dedup_key="rule:LX0609-08-01-04",
    )


def _evaluate_rule_08_01_05(
    collector: _QcCollector,
    material: Material,
    draft: Draft,
    values: Mapping[str, str],
    live_timeline: Sequence[Mapping[str, Any]],
    coverage_by_key: Mapping[str, Mapping[str, Any]],
    confirmed_supplements: Sequence[Mapping[str, Any]] = (),
    l2_model_runner: Any = None,
) -> None:
    """LX0609-08-01-05（诊疗经过完整性，直检当前草稿 values['course'] + 结构化事件 + 医学语义要素）。"""
    rule_id = "LX0609-08-01-05"
    course_text = clean(values.get("course"))
    condition_text = clean(values.get("condition"))

    # 1. 结构化事件覆盖（确定性核验，直接基于当前编辑草稿 values["course"] 重算结果）
    for idx, ev in enumerate(live_timeline):
        status = ev.get("status")
        ref = {
            "document_id": ev.get("document_id", ""),
            "document_type": ev.get("document_type", ""),
            "title": ev.get("title", ""),
            "time": ev.get("time", ""),
            "quote": ev.get("quote", ""),
        }
        if status in {"missing", "conflict"}:
            collector.add_must_fix(
                rule_id=rule_id,
                field_key="course",
                message=str(ev.get("note") or f"诊疗经过遗漏或冲突：{ev.get('event')}"),
                source="L2",
                evidence_refs=[ref],
                can_ai_fix=True,
                dedup_key=f"event:{ev.get('event_key', idx)}",
            )
        elif status == "ambiguous":
            day_text = f"（住院第{ev['day']}天）" if int(ev.get("day") or 0) >= 1 else ""
            collector.add_targeted_check(
                task_key=f"event_{idx}",
                rule_id=rule_id,
                field_key="course",
                message=f"已核对 {ev.get('date', '')}{day_text} {ev.get('event', '')}事件：{ev.get('note', '')}",
                evidence_refs=[ref],
                can_ai_fix=True,
                dedup_key=f"event_amb:{ev.get('event_key', idx)}",
            )

    # 2. 若病程源表覆盖未知且无已检出的事件缺陷，标 evidence_insufficient（不报临床缺陷）
    course_cov = (coverage_by_key.get("course_records") or {}).get("status")
    if course_cov in {"unknown_coverage", "query_failed", "unauthorized", "not_integrated"}:
        collector.add_notice(
            rule_id=rule_id,
            sub_status="evidence_insufficient",
            field_key="course",
            message="病程记录源表覆盖未知或未同步，暂无法判定诊疗经过是否遗漏住院过程（不报临床缺陷）",
            next_step="请核实院内病程同步状态后重新读取资料",
        )
        return

    # 3. 诊疗经过正文空缺/占位符（确定性核验）
    if not course_text or PLACEHOLDER.search(course_text):
        collector.add_must_fix(
            rule_id=rule_id,
            field_key="course",
            message="当前编辑草稿诊疗经过为空或含占位符，请补齐住院诊疗措施、病情演变与疗效转归",
            source="L2",
            can_ai_fix=False,
            dedup_key="l1:missing:course",
        )
        return

    # 4. 医学语义要素判断（诊疗措施、病情演变、疗效转归）：优先交由 l2_model_runner (LLM) 判定
    if l2_model_runner is not None:
        try:
            outcome = _invoke_l2_model_runner(
                l2_model_runner,
                rule_id=rule_id,
                material=material,
                draft=draft,
                values=values,
                confirmed_supplements=confirmed_supplements,
            )
        except Exception as exc:
            err_kind = "超时" if isinstance(exc, TimeoutError) else type(exc).__name__
            collector.add_notice(
                rule_id=rule_id,
                sub_status="execution_failed",
                field_key="course",
                message=f"诊疗经过完整性 L2 语义校验执行失败（{err_kind}），未判定为通过，请人工核对诊疗经过",
                next_step="请人工核对诊疗措施、病情演变与疗效转归是否完整，或稍后重试",
            )
            return

        if isinstance(outcome, Mapping):
            state = clean(outcome.get("state") or outcome.get("status")).lower()
            reason = clean(outcome.get("reason") or outcome.get("message"))
            missing_list = [
                clean(x) for x in (outcome.get("missing_elements") or ()) if clean(x)
            ]
            if state in {"execution_failed", "error", "timeout", "technical_error"} or outcome.get("error"):
                collector.add_notice(
                    rule_id=rule_id,
                    sub_status="execution_failed",
                    field_key="course",
                    message=reason or "诊疗经过完整性 L2 语义校验执行失败，未判定为通过，请人工核对",
                    next_step="请人工核对诊疗措施、病情演变与疗效转归，或稍后重试",
                )
                return
            if state in {"missing", "non_compliant", "fail", "must_fix"} or outcome.get("passed") is False:
                detail = f"（缺少{'、'.join(missing_list)}）" if missing_list else ""
                collector.add_must_fix(
                    rule_id=rule_id,
                    field_key="course",
                    message=reason or f"当前编辑草稿诊疗经过关键语义要素不足{detail}，请补齐",
                    source="L2",
                    can_ai_fix=True,
                    dedup_key="l2:course_elements",
                )
                return
            if state in {"incomplete", "ambiguous", "uncertain", "unknown", "targeted_check"} or missing_list:
                detail = f"可能缺少{'、'.join(missing_list)}交代" if missing_list else "要素交代可能不够充分"
                collector.add_targeted_check(
                    task_key="l2_course_elements",
                    rule_id=rule_id,
                    field_key="course",
                    message=reason or f"当前编辑草稿诊疗经过{detail}，请核对病程记录并完善",
                    can_ai_fix=True,
                    dedup_key="l2:course_elements",
                )
                return
            if state in {"complete", "compliant", "passed", "pass"} or outcome.get("passed") is True:
                if not collector.has_blocking_or_pending_for_rule(rule_id):
                    ev_note = f"且已覆盖全部 {len(live_timeline)} 项结构化重要事件" if live_timeline else "且核心诊疗语义要素完整"
                    collector.add_passed(
                        rule_id=rule_id,
                        field_key="course",
                        label="诊疗经过完整性",
                        message=f"当前编辑草稿经语义核验诊疗措施、病情演变、疗效转归齐全，{ev_note}",
                    )
                return

        collector.add_notice(
            rule_id=rule_id,
            sub_status="execution_failed",
            field_key="course",
            message="诊疗经过完整性 L2 语义校验返回格式不可解析，未判定为通过，请人工核对",
            next_step="请人工核对诊疗措施、病情演变与疗效转归",
        )
        return

    # 确定性回退路径（仅当未启用 LLM 模型时作为保守提示，不扩充关键词规则库）
    missing_elements: list[str] = []
    if not _COURSE_TREATMENT_RE.search(course_text):
        missing_elements.append("诊疗措施")
    if not _COURSE_EVOLUTION_RE.search(course_text):
        missing_elements.append("病情演变")
    outcome_corpus = f"{course_text}\n{condition_text}"
    if not _COURSE_OUTCOME_RE.search(outcome_corpus):
        missing_elements.append("疗效转归")

    if missing_elements:
        collector.add_targeted_check(
            task_key="l2_course_elements",
            rule_id=rule_id,
            field_key="course",
            message=f"当前编辑草稿诊疗经过可能缺少{'、'.join(missing_elements)}交代，请核对病程记录并完善",
            can_ai_fix=True,
            dedup_key="l2:course_elements",
        )

    if not collector.has_blocking_or_pending_for_rule(rule_id):
        ev_note = f"且已覆盖全部 {len(live_timeline)} 项结构化重要事件" if live_timeline else "且核心诊疗要素完整"
        collector.add_passed(
            rule_id=rule_id,
            field_key="course",
            label="诊疗经过完整性",
            message=f"当前编辑草稿诊疗措施、病情演变、疗效转归齐全，{ev_note}",
        )


def _evaluate_predischarge_reference_rules(
    collector: _QcCollector,
    material: Material,
    draft: Draft,
) -> None:
    """LX0609-08-02-01（067 出院前病程）与 LX0609-08-02-02（068 上级医师同意出院），仅参考提示。"""
    mode = draft.meta.get("mode")
    discharge_dt = stamp(draft.meta.get("discharge"))

    # 在院拟出院模式：绝不得用拟出院日期替代实际出院时间！必须标 not_at_eval_point
    if mode == "inpatient" or discharge_dt is None:
        collector.add_notice(
            rule_id="LX0609-08-02-01",
            sub_status="not_at_eval_point",
            field_key="course",
            message="当前为在院拟出院阶段，尚未取得实际出院时间（严禁以拟出院日期替代），出院前病程暂不判定",
            next_step="待正式出院时间确定后，按出院日及前一日病程记录核验",
        )
        collector.add_notice(
            rule_id="LX0609-08-02-02",
            sub_status="not_at_eval_point",
            field_key="condition",
            message="当前为在院拟出院阶段，尚未取得实际出院时间（严禁以拟出院日期替代），上级医师同意出院暂不判定",
            next_step="请在正式出院前核实上级医师查房同意出院意见或自动出院签署记录",
        )
        return

    # 已出院回放模式：仅作参考提示，缺证据标 evidence_insufficient 且 can_ai_fix 必为 False
    discharge_date = instant(discharge_dt).date()
    valid_dates = {discharge_date, discharge_date - timedelta(days=1)}

    predischarge_docs: list[Mapping[str, Any]] = []
    for raw in material.documents:
        if not isinstance(raw, Mapping) or not valid(raw):
            continue
        kind = clean(raw.get("doc_type") or raw.get("document_type") or raw.get("type"))
        if kind not in {"daily_course_record", "senior_course_record"}:
            continue
        inner = raw.get("raw") if isinstance(raw.get("raw"), Mapping) else {}
        ts = None
        for container in (raw, inner):
            for key in ("record_time", "document_time", "event_time", "sort_time"):
                parsed = stamp(container.get(key))
                if parsed is not None:
                    ts = instant(parsed)
                    break
            if ts is not None:
                break
        if ts is None or ts.date() not in valid_dates:
            continue
        body_row = {"record_content": clean(raw.get("content") or raw.get("record_content") or inner.get("record_content"))}
        if _has_course_body(body_row):
            predischarge_docs.append(raw)

    if predischarge_docs:
        collector.add_passed(
            rule_id="LX0609-08-02-01",
            field_key="course",
            label="出院前病程（参考提示）",
            message=f"已出院回放在出院日及前一日检索到 {len(predischarge_docs)} 份有效日常/上级查房病程（仅供参考）",
        )
    else:
        collector.add_notice(
            rule_id="LX0609-08-02-01",
            sub_status="evidence_insufficient",
            field_key="course",
            message="已出院回放中未在出院日及前一日检索到有效日常/上级医师病程证据（仅参考提示，严禁 AI 自动补造）",
            next_step="请点击查看原始病程记录来源，核实出院前病程是否已书写或同步",
        )

    # 068 上级医师同意出院参考提示
    opinions = list((draft.meta.get("verification") or {}).get("opinions") or ())
    has_senior_approval = any(
        o.get("timing") == "within"
        and (
            (o.get("document_type") == "senior_course_record" and _SENIOR_APPROVAL_RE.search(clean(o.get("quote"))))
            or _AUTO_DISCHARGE_SIGNED_RE.search(clean(o.get("quote")))
        )
        for o in opinions
    )
    if not has_senior_approval:
        # 兼容部分测试/病历中上级查房记录未携带 submit_datetime 导致 timing=="unknown" 时，仍需严格区分：
        # 仅当明确存在上级医师同意出院句且记录在有效窗口内才算参考线索齐全，否则归入 evidence_insufficient。
        has_clear_senior_doc = any(
            clean(doc.get("doc_type") or doc.get("document_type")) == "senior_course_record"
            and _SENIOR_APPROVAL_RE.search(clean(doc.get("content") or doc.get("record_content")))
            for doc in predischarge_docs
        )
        if has_clear_senior_doc and not any(o.get("timing") == "late" for o in opinions):
            has_senior_approval = True

    if has_senior_approval:
        collector.add_passed(
            rule_id="LX0609-08-02-02",
            field_key="condition",
            label="上级医师同意出院（参考提示）",
            message="已出院回放中检索到上级医师同意出院或自动出院签署线索（仅供参考，仍须医生核对原句）",
        )
    else:
        collector.add_notice(
            rule_id="LX0609-08-02-02",
            sub_status="evidence_insufficient",
            field_key="condition",
            message="已出院回放中未定位到明确的上级医师同意出院或自动出院签署证据（仅参考提示，严禁 AI 自动补造）",
            next_step="请点击查看原始上级查房及病程记录来源，核实出院同意记录",
        )


def _evaluate_deferred_and_paused_rules(collector: _QcCollector, draft: Draft) -> None:
    """LX0609-08-01-01（24h 时限）与 LX0609-08-01-03（诊断错漏序）。"""
    deadline = clean(draft.meta.get("deadline"))
    if deadline:
        msg = f"出院记录 24 小时完成时限（参考截止时间：{deadline}）尚未到最终提交评估时点，暂不判定"
        next_step = f"请在 {deadline} 前完成正式出院记录审核与提交"
    else:
        msg = "在院拟出院阶段尚未取得正式出院时间，出院后 24 小时完成时限暂不判定"
        next_step = "待正式出院时间确定后，在出院后 24 小时内完成正式提交"

    collector.add_notice(
        rule_id="LX0609-08-01-01",
        sub_status="not_at_eval_point",
        field_key="global",
        message=msg,
        next_step=next_step,
    )

    collector.add_notice(
        rule_id="LX0609-08-01-03",
        sub_status="paused",
        field_key="discharge_dx",
        message="出院诊断错漏序终末比对规则因 frontpage_comparison_policy_pending 保持暂停；草稿阶段诊断核验由 L1 强门禁承担",
        next_step="请按结构化诊断核对区与 L1 提示核对入院及出院诊断",
    )


class L2ModelInitError(RuntimeError):
    """已启用 L2 语义模型，但初始化或脱敏前提不满足时的显式失败异常（严禁静默降级）。"""

    def __init__(self, message: str, *, code: str = "client_init_failed"):
        self.code = code
        super().__init__(message)


def is_l2_llm_enabled() -> bool:
    """判断当前环境是否显式启用了出院记录 L2 语义 LLM 检查。"""
    import os

    if os.getenv("MEDQC_DISCHARGE_PROVIDER", "").strip().lower() != "alibaba":
        return False
    if os.getenv("MEDQC_DISCHARGE_DRAFT_QC_LLM", "1").strip().lower() in {"0", "false", "off"}:
        return False
    return True


def make_failed_l2_model_runner(reason: str, *, code: str = "client_init_failed") -> Any:
    """构造显式 fail-closed 的 L2 语义失败执行器：保留草稿、标 execution_failed 并阻断审核输出。"""

    def _failed_runner(**_kwargs: Any) -> dict[str, Any]:
        return {
            "state": "execution_failed",
            "error": code,
            "reason": reason,
        }

    setattr(_failed_runner, "_is_failed_l2_runner", True)
    setattr(_failed_runner, "_failure_code", code)
    return _failed_runner


def build_default_l2_model_runner(
    material: Material,
    draft: Draft,
    *,
    model: str | None = None,
) -> Any | None:
    """构造默认 L2 医学语义 LLM 执行器。

    严格区分：
    1) 明确关闭/未配置模型 -> 返回 None（允许走既定确定性检查）；
    2) 已启用模型但缺少必要患者脱敏上下文 -> 抛 L2ModelInitError(code="missing_privacy_identity")；
    3) 已启用模型但客户端初始化失败 -> 抛 L2ModelInitError(code="client_init_failed")；
    严禁将已启用模型的运行故障或脱敏缺失静默降级为 deterministic_fallback。
    """
    import asyncio
    import concurrent.futures
    import json
    import os

    if not is_l2_llm_enabled():
        return None

    from ..luxian_0609.llm_prompt_privacy import assert_no_known_identity
    from ..luxian_0609.privacy_request_scope import luxian_0609_case_identity_scope
    from ..luxian_0609.structured_output import unwrap_complete_json_fence
    from .privacy import assert_safe_model_request, collect_discharge_identities, redact_for_flash_c
    from .qwen import _client

    target_model = (model or os.getenv("MEDQC_DISCHARGE_DRAFT_QC_MODEL", "qwen3.8-flash")).strip()
    if target_model not in {"qwen3.8-flash", "qwen4-35b-a3b"}:
        target_model = "qwen3.8-flash"

    patient_names, identities, staff_names = collect_discharge_identities(material)
    if not patient_names:
        raise L2ModelInitError(
            "缺少必要患者身份脱敏上下文，已禁止调用 L2 语义模型，请核实住院登记或病案首页身份信息后重试",
            code="missing_privacy_identity",
        )
    try:
        client = _client(target_model)  # type: ignore[arg-type]
    except Exception as exc:
        raise L2ModelInitError(
            f"L2 语义模型客户端初始化失败（{type(exc).__name__}），已保留当前草稿并阻断审核输出，请检查模型配置或稍后重试",
            code="client_init_failed",
        ) from exc

    ids = material.identity
    coords = (ids["institute_id"], ids["patient_id"], ids["visit_id"])
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "state": {
                "type": "string",
                "enum": ["compliant", "incomplete", "non_compliant", "ambiguous"],
            },
            "reason": {"type": "string"},
            "missing_elements": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["state", "reason", "missing_elements"],
    }
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "draft_qc_l2_semantic", "strict": True, "schema": schema},
    }

    def _run_sync(
        *,
        rule_id: str,
        values: Mapping[str, str],
        draft: Draft,
        material: Material,
        confirmed_supplements: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        admission_dt = stamp(((getattr(draft, "meta", None) or {})).get("admission"))
        scrub = lambda txt: redact_for_flash_c(
            str(txt or ""),
            admission=admission_dt,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )
        if rule_id == "LX0609-08-01-04":
            prompt_payload = {
                "规则": "LX0609-08-01-04 恶性肿瘤患者出院记录是否有明确的出院后肿瘤相关治疗或专科随访计划（含治疗/复查方向及时间节点）",
                "出院诊断": scrub(values.get("discharge_dx", "")),
                "出院医嘱": scrub(values.get("advice", "")),
                "诊疗经过": scrub(values.get("course", ""))[:1200],
            }
            instruction = (
                "请仅基于脱敏草稿客观判断恶性肿瘤患者出院医嘱中是否明确交代了出院后肿瘤相关治疗/专科随访计划及时间节点。"
                "仅返回 JSON：{state: compliant|non_compliant|ambiguous, reason, missing_elements}。"
                "若只有“不适随诊/定期复查”等泛化空话无具体肿瘤随访或治疗安排，判 non_compliant。"
            )
        else:
            prompt_payload = {
                "规则": "LX0609-08-01-05 出院记录诊疗经过是否完整交代诊疗措施、病情演变及疗效转归",
                "诊疗经过": scrub(values.get("course", ""))[:2400],
                "出院情况": scrub(values.get("condition", ""))[:800],
            }
            instruction = (
                "请仅基于脱敏草稿客观判断诊疗经过与出院情况是否完整交代了“诊疗措施”“病情演变”“疗效转归”三项医学语义要素。"
                "仅返回 JSON：{state: compliant|incomplete|non_compliant|ambiguous, reason, missing_elements}。"
                "严禁虚构不存在的内容；若明显缺失某项要素，在 missing_elements 中列出缺失要素名并判 incomplete 或 non_compliant。"
            )

        prompt = f"{instruction}\n材料：{json.dumps(prompt_payload, ensure_ascii=False)}"
        request_snapshot = {
            "model": target_model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": response_format,
        }

        async def _call_async() -> dict[str, Any]:
            with luxian_0609_case_identity_scope(case_coordinates=coords, identity_provider=lambda: identities):
                assert_no_known_identity(prompt, identities)
                assert_safe_model_request(request_snapshot, identities, staff_names=staff_names)
                resp = await asyncio.wait_for(
                    client.generate(
                        prompt,
                        enable_thinking=False,
                        temperature=0.0,
                        max_completion_tokens=512,
                        response_format=response_format,
                        allow_length_retry=False,
                    ),
                    timeout=25,
                )
            choice = resp["choices"][0]
            content = choice["message"]["content"]
            return json.loads(unwrap_complete_json_fence(content))

        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, _call_async()).result(timeout=30)
        except RuntimeError:
            return asyncio.run(_call_async())

    return _run_sync


def evaluate_draft_qc(
    material: Material,
    draft: Draft,
    values: Mapping[str, str],
    preflight_result: Mapping[str, Any],
    *,
    confirmed_supplements: Sequence[Mapping[str, Any]] = (),
    scope_fields: Sequence[str] | None = None,
    l2_model_runner: Any = None,
) -> dict[str, Any]:
    """执行草稿态 L1+L2 综合质控，严格消费当前编辑草稿 values，绝不写回正式质控表。"""
    norm_values = {key: str(values.get(key) or "") for key in TITLES}
    fingerprint = _draft_values_fingerprint(norm_values)

    # 始终直接针对当前编辑草稿 values["course"] 重算结构化事件时间线（防止读取陈旧结果）
    live_timeline = evaluate_event_timeline(
        draft.facts,
        draft.meta.get("admission"),
        norm_values["course"],
    )

    coverage = build_material_coverage(material, draft)
    coverage_by_key = {item["source_key"]: item for item in coverage["sources"]}

    collector = _QcCollector()

    # 1. 无损导入全部 L1 强阻断（issues + pending -> must_fix）与定向核对任务（tasks -> targeted_check）
    _ingest_l1_preflight(collector, draft, norm_values, preflight_result, live_timeline)

    allowed_fields = set(scope_fields) if scope_fields is not None else None

    def _in_scope(*fields: str) -> bool:
        if allowed_fields is None:
            return True
        return bool(allowed_fields.intersection(fields))

    # 2. L2 直检规则（真实消费当前内存态草稿 values，绝不读冻结 discharge_record）
    if _in_scope("medication", "advice"):
        _evaluate_rule_08_01_02(collector, material, draft, norm_values)

    if _in_scope("discharge_dx", "advice", "course"):
        _evaluate_rule_08_01_04(
            collector, material, draft, norm_values, confirmed_supplements, l2_model_runner,
        )

    if _in_scope("course", "condition"):
        _evaluate_rule_08_01_05(
            collector,
            material,
            draft,
            norm_values,
            live_timeline,
            coverage_by_key,
            confirmed_supplements=confirmed_supplements,
            l2_model_runner=l2_model_runner,
        )

    # 3. 067/068 参考提示 + 24h 时限 + 暂停规则
    if _in_scope("course", "condition"):
        _evaluate_predischarge_reference_rules(collector, material, draft)

    if allowed_fields is None or _in_scope("global", "discharge_dx"):
        _evaluate_deferred_and_paused_rules(collector, draft)

    # 4. 终极不变量防护：任何存在于 must_fix / targeted_check / notice_or_unassessed 的规则绝不可出现在 passed_rules
    blocked_rule_ids = {
        *(item["rule_id"] for item in collector.must_fix),
        *(item["rule_id"] for item in collector.targeted_check),
        *(item["rule_id"] for item in collector.notice_or_unassessed),
    }
    passed_rules = [
        item for item in collector.passed_rules
        if item["rule_id"] not in blocked_rule_ids
    ]

    # 确保所有 notice_or_unassessed 项的 can_ai_fix 恒为 False
    for notice in collector.notice_or_unassessed:
        notice["can_ai_fix"] = False

    stats = {
        "must_fix": len(collector.must_fix),
        "targeted_check": len(collector.targeted_check),
        "evidence_insufficient": sum(
            1 for item in collector.notice_or_unassessed if item["sub_status"] == "evidence_insufficient"
        ),
        "not_at_eval_point": sum(
            1 for item in collector.notice_or_unassessed if item["sub_status"] == "not_at_eval_point"
        ),
        "execution_failed": sum(
            1 for item in collector.notice_or_unassessed if item["sub_status"] == "execution_failed"
        ),
        "passed": len(passed_rules),
    }

    if l2_model_runner is None:
        semantic_engine = "deterministic_fallback"
    elif getattr(l2_model_runner, "_is_failed_l2_runner", False) or stats["execution_failed"] > 0:
        semantic_engine = "llm_failed"
    else:
        semantic_engine = "llm"

    return {
        "must_fix": collector.must_fix,
        "targeted_check": collector.targeted_check,
        "notice_or_unassessed": collector.notice_or_unassessed,
        "passed_rules": passed_rules,
        "stats": stats,
        "draft_consumed_fingerprint": fingerprint,
        "semantic_engine": semantic_engine,
    }
