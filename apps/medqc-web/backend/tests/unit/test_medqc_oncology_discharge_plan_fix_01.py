"""MEDQC-ONCOLOGY-DISCHARGE-PLAN-FIX-01 + SUPPLEMENT-01 永久回归测试。

覆盖 LX0609-08-01-04（恶性肿瘤出院治疗计划方案 B）与 LX0609-08-01-05（出院诊疗经过
具体诊疗措施方案 B）的全部核心正反例 S01–S14、08-01-04 专项反例、跨规则共享语义缓存、
七状态投影（S01/S02/S03/S04/S07）及结果合同校验。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
from typing import Any

import pytest

from app.services.luxian_0609 import early_discharge_semantics as eds
from app.services.luxian_0609 import native_tumor_pathology_execution as tumor
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document import discharge_course_stages as stages
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.oncology_plan_facts import INDEXED_VERSION as PLAN_V3
from app.services.luxian_0609.source_evidence_reader import (
    SnapshotSourceRows,
    SourceEvidenceUnavailable,
)
from app.services.luxian_0609.source_registry import resolve_luxian_0609_rule_sources
from app.services.luxian_0609.tumor_pathology_result_mapping import (
    safe_tumor_pathology_customer_display_facts,
    tumor_pathology_customer_fact_status_is_valid,
)
from app.services.material_review import material_review

RULE_04 = "LX0609-08-01-04"
RULE_05 = "LX0609-08-01-05"
CREATED_AT = "2026-12-24T12:00:00Z"


def _wrapper(rule_id: str) -> dict[str, Any]:
    return {"id": rule_id, "rule_id": rule_id, "name": rule_id, "category": "出院记录"}


def _complete_scope(rows: Sequence[Mapping[str, Any]] | tuple[Mapping[str, Any], ...]) -> dict[str, Any]:
    return {
        "status": "available" if rows else "empty",
        "coverage": "complete",
        "can_judge_clinical_absence": True,
        "publication": "verified",
    }


def _build_session(
    *,
    rows_by_source: Mapping[str, tuple[Mapping[str, Any], ...]],
    selected_rule_ids: tuple[str, ...] = (RULE_04, RULE_05),
    unavailable_sources: frozenset[str] = frozenset(),
    truncated_sources: frozenset[str] = frozenset(),
    scope_overrides: Mapping[str, Mapping[str, Any]] | None = None,
):
    from app.services.luxian_0609.source_registry import (
        resolve_luxian_0609_decision_support_source_keys,
    )

    all_keys = set(resolve_luxian_0609_decision_support_source_keys(selected_rule_ids))
    for entries in resolve_luxian_0609_rule_sources(selected_rule_ids).values():
        for entry in entries:
            all_keys.update(entry.source_keys)
    all_keys.update(rows_by_source.keys())
    all_keys.update(unavailable_sources)
    all_keys.update(truncated_sources)

    def reader(*, source_key: str, **_kwargs: Any):
        if source_key in unavailable_sources:
            raise SourceEvidenceUnavailable(f"unavailable:{source_key}")
        rows = tuple(rows_by_source.get(source_key, ()))
        if source_key in truncated_sources and not rows:
            rows = ({"document_id": f"trunc-{source_key}-1", "order_name": "生理盐水"},)
        scope = (
            dict(scope_overrides[source_key])
            if scope_overrides and source_key in scope_overrides
            else _complete_scope(rows)
        )
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=source_key in truncated_sources,
            limit_rows=200,
            material_scope=scope,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=selected_rule_ids,
        institute_id="inst-safe",
        patient_id="pat-safe",
        visit_id="vis-safe",
        source_schema=None,
        created_at=CREATED_AT,
        row_reader=reader,
        additional_source_keys=tuple(sorted(all_keys)),
    )


def _stage_a_payload(
    *,
    treatment: str = "missing",
    evolution: str = "present",
    outcome: str = "present",
) -> dict[str, Any]:
    def _atom(field: str, state: str, span_id: int) -> dict[str, Any]:
        return {
            "state": state,
            "span_id": span_id if state == "present" else None,
            "conflict_span_id": None,
            "conflict_kind": "none",
            "basis": {
                "treatment": "已核对诊疗经过中具体措施表述" if state == "present" else "仅记录检查检验及患者主动出院过程",
                "evolution": "已记录住院期间病情平稳无加重" if state == "present" else "未交代住院期间病情演变过程",
                "outcome": "已记录出院时生命体征平稳" if state == "present" else "未交代出院时疗效及转归情况",
            }[field],
        }

    return {
        "schema_version": stages.VERSION + "-A",
        "discharges": [
            {
                "document_index": 1,
                "fields": {
                    "treatment": _atom("treatment", treatment, 1),
                    "evolution": _atom("evolution", evolution, 2),
                    "outcome": _atom("outcome", outcome, 3),
                },
            }
        ],
    }


def _stage_c_payload(event_state: str = "missing") -> dict[str, Any]:
    return {
        "schema_version": stages.VERSION + "-C",
        "events": [
            {
                "event_id": 1,
                "matches": [
                    {
                        "document_index": 1,
                        "state": event_state,
                        "span_id": 1 if event_state == "present" else None,
                        "conflict_span_id": None,
                        "conflict_kind": "none",
                    }
                ],
            }
        ],
    }


def _early_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": eds.SCHEMA_VERSION,
        "self_discharge_status": "confirmed",
        "self_discharge_actor": "patient",
        "self_discharge_span_id": "D02",
        "self_discharge_quote": "患者因个人原因强烈要求提前自动出院",
        "early_termination_documented": True,
        "treatment_completed": "no",
        "diagnostic_workup_concretely_documented": True,
        "diagnostic_workup_span_id": "D01",
        "diagnostic_workup_quote": "完成心电图、冠脉造影、血常规等检验检查",
        "actual_treatment_status": "diagnostic_only_confirmed",
        "actual_treatment_span_id": "",
        "actual_treatment_quote": "",
        "omitted_important_treatment_in_discharge": False,
        "external_continued_care_advice": "present",
        "external_care_span_id": "D04",
        "external_care_quote": "建议院外继续诊治",
        "contrary_evidence_present": False,
        "contrary_span_id": "",
        "contrary_quote": "",
        "cross_visit_only_evidence": False,
        "basis": "患者主动要求提前出院，住院期间仅完成心电图、造影及血常规检查，未行抗肿瘤及重要治疗，已建议院外继续诊治",
    }
    base.update(overrides)
    return base


class _RouterClient:
    """按提示词协议自动分派响应，精确统计各协议调用次数以验证共享缓存命中。"""

    def __init__(
        self,
        *,
        plan_payload: Mapping[str, Any] | None = None,
        early_payload: Mapping[str, Any] | None = None,
        stage_a: Mapping[str, Any] | None = None,
        stage_c: Mapping[str, Any] | None = None,
    ) -> None:
        self.plan_payload = plan_payload or {
            "schema_version": PLAN_V3,
            "state": "not_documented",
            "sentence_id": "s01",
        }
        self.early_payload = early_payload
        self.stage_a = stage_a or _stage_a_payload()
        self.stage_c = stage_c or _stage_c_payload("missing")
        self.plan_calls = 0
        self.early_calls = 0
        self.stage_a_calls = 0
        self.stage_c_calls = 0
        self.early_prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        usage = {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140}
        if eds.SCHEMA_VERSION in prompt:
            self.early_calls += 1
            self.early_prompts.append(prompt)
            assert self.early_payload is not None
            payload = dict(self.early_payload)
            # 若测试夹具未手工硬编码随字段拼接变动的外部建议/自出院/检查 span_id，
            # 自动匹配 INPUT_JSON 中包含对应逐字 quote 的真实 Dxx/Cxx 片段编号（仍严测造假引文失败）。
            marker = "INPUT_JSON="
            if marker in prompt:
                input_data = json.loads(prompt.split(marker, 1)[1])
                all_items = [*input_data.get("discharge_records", []), *input_data.get("clinical_records", [])]
                for sid_key, q_key in (
                    ("self_discharge_span_id", "self_discharge_quote"),
                    ("diagnostic_workup_span_id", "diagnostic_workup_quote"),
                    ("actual_treatment_span_id", "actual_treatment_quote"),
                    ("external_care_span_id", "external_care_quote"),
                    ("contrary_span_id", "contrary_quote"),
                ):
                    q = str(payload.get(q_key) or "").strip()
                    if q and payload.get(sid_key):
                        for item in all_items:
                            if q in str(item.get("text") or ""):
                                payload[sid_key] = item["id"]
                                break
            return {"content": json.dumps(payload, ensure_ascii=False), "usage": usage}
        if PLAN_V3 in prompt:
            self.plan_calls += 1
            return {"content": json.dumps(self.plan_payload, ensure_ascii=False), "usage": usage}
        if prompt.startswith("阶段A"):
            self.stage_a_calls += 1
            return {"content": json.dumps(self.stage_a, ensure_ascii=False), "usage": usage}
        if prompt.startswith("阶段C"):
            self.stage_c_calls += 1
            return {"content": json.dumps(self.stage_c, ensure_ascii=False), "usage": usage}
        raise AssertionError(f"unexpected prompt: {prompt[:80]}")


async def _run_04(session: Any, client: Any) -> dict[str, Any]:
    with material_review():
        executed = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=(RULE_04,),
            wrapper_rules=[_wrapper(RULE_04)],
            evidence_payload=None,
            institute_id="inst-safe",
            patient_id="pat-safe",
            visit_id="vis-safe",
            source_schema=None,
            llm_client=client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=(RULE_04,),
        )
        (decision,) = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=executed.decisions,
            expected_rule_ids=(RULE_04,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        raw_facts = dict(executed.customer_display_facts).get(RULE_04)
        final = finalize_luxian_0609_reduced_customer_result(
            decision=decision,
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            enforce_contract=True,
        )
        return {"executed": executed, "decision": decision, "final": final}


async def _run_05(session: Any, client: Any) -> dict[str, Any]:
    with material_review():
        executed = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_05,),
            decision_rule_ids=(RULE_05,),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=client,
        )
        (decision,) = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=executed.decisions,
            expected_rule_ids=(RULE_05,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        raw_facts = dict(executed.customer_display_facts).get(RULE_05)
        final = finalize_luxian_0609_reduced_customer_result(
            decision=decision,
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            enforce_contract=True,
        )
        return {"executed": executed, "decision": decision, "final": final}


def _standard_early_discharge_rows(
    *,
    treatment_course: str = (
        "入院后完成心电图、冠脉造影、血常规等检验检查，尚未开展实质性抗肿瘤治疗。"
        "患者因个人原因强烈要求提前自动出院，已充分告知风险并签字确认，提前终止本次住院诊疗。"
        "住院期间一般情况平稳，无胸痛加重及发热，出院时生命体征平稳。"
    ),
    discharge_order: str = "建议院外继续诊治，不适随诊。",
    extra: Mapping[str, tuple[Mapping[str, Any], ...]] | None = None,
) -> dict[str, tuple[Mapping[str, Any], ...]]:
    rows: dict[str, tuple[Mapping[str, Any], ...]] = {
        "diagnosis": ({"diagnosis_code": "C34.900", "diagnosis_name": "肺恶性肿瘤"},),
        "inpat_registration": ({"discharge_datetime": "2026-12-20 15:00:00"},),
        "inpat_registration.discharge_horizon": ({"discharge_datetime": "2026-12-20 15:00:00"},),
        "discharge_record": (
            {
                "document_id": "doc-discharge-1",
                "document_status": "Save",
                "treatment_course": treatment_course,
                "discharge_order": discharge_order,
                "record_content": f"诊疗经过：{treatment_course}\n出院医嘱：{discharge_order}",
            },
        ),
        "inpat_drug_order": (),
        "surgery_record": (),
        "daily_course_record": (
            {
                "document_id": "doc-daily-1",
                "record_time": "2026-12-20 10:00:00",
                "record_content": "患者已完成心电图、冠脉造影及血常规检查，因个人原因要求提前出院，未开展抗肿瘤治疗。",
            },
        ),
        "senior_course_record": (),
        "first_course_record": (),
        "bloodtrans_record": (),
        "rescue_record": (),
        "pathology_exam_report": (),
        "inpat_nondrug_order": (),
        "transfer_out_record": (),
        "transfer_in_record": (),
        "crisis_value_record": (),
        "death_record": (),
        "discharge_record_diagnosis": (),
    }
    if extra:
        rows.update(extra)
    return rows


# ---------------------------------------------------------------------------
# S13 + S01 + S06：同一病例两条规则联合验证（04 不适用、05 合规且共享语义仅调用 1 次）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,course_text,sd_quote",
    [
        (
            "S01_S13",
            "入院后完成心电图、冠脉造影、血常规等检验检查，尚未开展实质性抗肿瘤治疗。"
            "患者因个人原因强烈要求提前自动出院，已充分告知风险并签字确认，提前终止本次住院诊疗。"
            "住院期间一般情况平稳，无胸痛加重及发热，出院时生命体征平稳。",
            "患者因个人原因强烈要求提前自动出院",
        ),
        (
            "S06",
            "入院后完成心电图、冠脉造影、血常规等检验检查，尚未开展抗肿瘤及药物治疗。"
            "患者明确拒绝继续住院治疗，沟通告知病情及风险后办理提前出院。"
            "住院期间症状无恶化，出院时生命体征平稳。",
            "患者明确拒绝继续住院治疗",
        ),
    ],
)
async def test_s01_s06_s13_joint_early_discharge_04_not_applicable_05_compliant_shared_cache(
    case_id: str, course_text: str, sd_quote: str
) -> None:
    session = _build_session(rows_by_source=_standard_early_discharge_rows(treatment_course=course_text))
    client = _RouterClient(
        early_payload=_early_payload(
            self_discharge_quote=sd_quote,
            diagnostic_workup_quote="完成心电图、冠脉造影、血常规等检验检查",
            external_care_span_id="D06",
            external_care_quote="建议院外继续诊治",
        ),
        stage_a=_stage_a_payload(treatment="missing", evolution="present", outcome="present"),
    )

    res04 = await _run_04(session, client)
    res05 = await _run_05(session, client)

    # 1. 08-01-04 必须判 S03 not_applicable（绝不判 compliant），且带受控审计回执与展示事实
    assert res04["final"]["status"] == "not_applicable"
    assert res04["final"]["reason_code"] == "eligibility_not_met"
    assert res04["final"]["business_status_code"] == "S03"
    assert res04["final"]["business_status"] == "not_applicable"
    assert res04["final"]["applicability_receipt"]["affirmative_applicability"] is True
    assert (
        res04["final"]["customer_display_facts"]["verification_kind"]
        == "malignant_discharge_plan_early_discharge_not_applicable"
    )

    # 2. 08-01-05 仅将具体诊疗措施判为 present，其余要素完整 -> S01 compliant（绝不判 not_applicable）
    assert res05["final"]["status"] == "compliant"
    assert res05["final"]["business_status_code"] == "S01"
    checks = {c["field"]: c for c in res05["final"]["customer_display_facts"]["checks"]}
    assert checks["treatment"]["state"] == "present"
    assert "主动提前出院" in checks["treatment"]["basis"]
    assert checks["evolution"]["state"] == "present"
    assert checks["outcome"]["state"] == "present"

    # 3. 共享语义识别仅调用 1 次（05 命中 04 缓存），零重复调用
    assert client.early_calls == 1


# ---------------------------------------------------------------------------
# S02：主动出院但仅写“完善相关检查” -> 不得豁免（即使 Stage A 宽松标 present 也拦截）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("stage_a_treatment", ["missing", "present"])
async def test_s02_vague_exam_phrase_cannot_satisfy_treatment_element(stage_a_treatment: str) -> None:
    course = "入院后完善相关检查，患者要求自动出院。住院期间一般情况平稳。出院时生命体征平稳。"
    session = _build_session(rows_by_source=_standard_early_discharge_rows(treatment_course=course))
    client = _RouterClient(
        early_payload=_early_payload(
            self_discharge_span_id="D01",
            self_discharge_quote="患者要求自动出院",
            diagnostic_workup_concretely_documented=False,
            diagnostic_workup_span_id="",
            diagnostic_workup_quote="",
            external_care_span_id="D04",
        ),
        stage_a=_stage_a_payload(treatment=stage_a_treatment, evolution="present", outcome="present"),
    )

    res05 = await _run_05(session, client)
    assert res05["final"]["status"] == "non_compliant"
    assert res05["final"]["business_status_code"] == "S02"
    checks = {c["field"]: c for c in res05["final"]["customer_display_facts"]["checks"]}
    assert checks["treatment"]["state"] == "missing"


# ---------------------------------------------------------------------------
# S03 / S04 / S05：实际实施重要药物、手术或化疗却未记载 -> 不得通过特殊情形豁免
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_s03_omitted_important_drug_therapy_is_non_compliant() -> None:
    rows = _standard_early_discharge_rows(
        extra={
            "inpat_drug_order": (
                {
                    "document_id": "ord-drug-1",
                    "order_name": "注射用头孢哌酮钠舒巴坦钠",
                    "dose": "3g",
                    "route": "静滴",
                    "order_status": "已执行",
                },
            )
        }
    )
    session = _build_session(rows_by_source=rows)
    client = _RouterClient(
        early_payload=_early_payload(
            actual_treatment_status="non_antitumor_treatment_performed",
            actual_treatment_span_id="C01",
            actual_treatment_quote="注射用头孢哌酮钠舒巴坦钠",
            omitted_important_treatment_in_discharge=True,
            external_care_span_id="D06",
        ),
        stage_a=_stage_a_payload(treatment="present", evolution="present", outcome="present"),
    )

    res05 = await _run_05(session, client)
    assert res05["final"]["status"] == "non_compliant"
    assert res05["final"]["business_status_code"] == "S02"
    checks = {c["field"]: c for c in res05["final"]["customer_display_facts"]["checks"]}
    assert checks["treatment"]["state"] == "missing"


@pytest.mark.asyncio
async def test_s04_omitted_actual_surgery_keeps_major_event_non_compliant() -> None:
    rows = _standard_early_discharge_rows(
        extra={
            "surgery_record": (
                {
                    "document_id": "surg-1",
                    "surgery_name": "胸腔镜肺叶切除术",
                    "surgery_begin_time": "2026-12-19 09:00:00",
                    "surgery_process": "全麻下行胸腔镜右肺上叶切除术，术程顺利。",
                },
            )
        }
    )
    session = _build_session(rows_by_source=rows)
    client = _RouterClient(
        early_payload=_early_payload(
            actual_treatment_status="surgery_performed",
            actual_treatment_span_id="C01",
            actual_treatment_quote="胸腔镜肺叶切除术",
            omitted_important_treatment_in_discharge=True,
            external_care_span_id="D06",
        ),
        stage_a=_stage_a_payload(treatment="missing", evolution="present", outcome="present"),
        stage_c=_stage_c_payload("missing"),
    )

    res04 = await _run_04(session, client)
    res05 = await _run_05(session, client)
    assert res04["final"]["status"] == "non_compliant"
    assert res05["final"]["status"] == "non_compliant"
    assert res05["final"]["business_status_code"] == "S02"


@pytest.mark.asyncio
async def test_s05_omitted_actual_chemotherapy_blocks_both_04_and_05() -> None:
    rows = _standard_early_discharge_rows(
        extra={
            "inpat_drug_order": (
                {
                    "document_id": "ord-chemo-1",
                    "order_name": "紫杉醇注射液",
                    "dose": "210mg",
                    "route": "静脉滴注",
                    "order_status": "已执行",
                },
            )
        }
    )
    session = _build_session(rows_by_source=rows)
    client = _RouterClient(
        early_payload=_early_payload(
            actual_treatment_status="antitumor_performed",
            actual_treatment_span_id="C01",
            actual_treatment_quote="紫杉醇注射液",
            omitted_important_treatment_in_discharge=True,
            external_care_span_id="D06",
        ),
        stage_a=_stage_a_payload(treatment="present", evolution="present", outcome="present"),
    )

    res04 = await _run_04(session, client)
    res05 = await _run_05(session, client)
    assert res04["final"]["status"] == "non_compliant"
    assert res04["final"]["business_status_code"] == "S02"
    assert res05["final"]["status"] == "non_compliant"
    assert res05["final"]["business_status_code"] == "S02"


# ---------------------------------------------------------------------------
# S07 / S08：既往自动出院史、曾提自动出院但撤回继续治疗 -> 不触发特殊情形
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,sd_status,course_text",
    [
        (
            "S07_history_only",
            "history_only",
            "既往1年前曾自动出院。本次入院完善心电图、血常规等检查后正常办理出院。住院期间一般情况平稳。出院时生命体征平稳。",
        ),
        (
            "S08_retracted",
            "retracted",
            "住院期间患者曾提出要求出院，经沟通后撤回出院要求并继续完成本次住院诊疗。住院期间病情平稳。出院时生命体征平稳。",
        ),
    ],
)
async def test_s07_s08_history_or_retracted_self_discharge_never_triggers_scheme_b(
    case_id: str, sd_status: str, course_text: str
) -> None:
    session = _build_session(rows_by_source=_standard_early_discharge_rows(treatment_course=course_text))
    client = _RouterClient(
        early_payload=_early_payload(
            self_discharge_status=sd_status,
            self_discharge_span_id="",
            self_discharge_quote="",
            treatment_completed="yes",
            diagnostic_workup_concretely_documented=False,
            diagnostic_workup_span_id="",
            diagnostic_workup_quote="",
            external_care_span_id="D05",
        ),
        stage_a=_stage_a_payload(treatment="missing", evolution="present", outcome="present"),
    )

    res04 = await _run_04(session, client)
    res05 = await _run_05(session, client)
    assert res04["final"]["status"] == "non_compliant"
    assert res05["final"]["status"] == "non_compliant"


# ---------------------------------------------------------------------------
# S09：关键治疗或病程材料未取得 -> 严禁以材料缺失证明未治疗（fail-closed data_gap）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unavailable,scope_overrides",
    [
        (frozenset({"inpat_drug_order"}), None),
        (frozenset({"daily_course_record", "senior_course_record", "first_course_record"}), None),
        (
            frozenset(),
            {"inpat_drug_order": {"status": "empty_unconfirmed", "coverage": "unknown", "can_judge_clinical_absence": False}},
        ),
    ],
)
async def test_s09_missing_clinical_treatment_material_never_proves_no_treatment(
    unavailable: frozenset[str], scope_overrides: Mapping[str, Mapping[str, Any]] | None
) -> None:
    session = _build_session(
        rows_by_source=_standard_early_discharge_rows(),
        unavailable_sources=unavailable,
        scope_overrides=scope_overrides,
    )
    client = _RouterClient(
        early_payload=_early_payload(
            external_care_span_id="D06",
            actual_treatment_status="diagnostic_only_confirmed",
        ),
        stage_a=_stage_a_payload(treatment="missing", evolution="present", outcome="present"),
    )

    res04 = await _run_04(session, client)
    res05 = await _run_05(session, client)
    assert res04["final"]["status"] == "data_gap"
    assert res04["final"]["business_status_code"] == "S04"
    assert res05["final"]["status"] == "data_gap"
    assert res05["final"]["business_status_code"] == "S04"


# ---------------------------------------------------------------------------
# S10 / S11：具体诊疗措施已满足，但病情演变或疗效转归缺失 -> 05 仍判 S02 不合规
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,evolution,outcome",
    [
        ("S10_evolution_missing", "missing", "present"),
        ("S11_outcome_missing", "present", "missing"),
    ],
)
async def test_s10_s11_other_course_elements_remain_independent_defects(
    case_id: str, evolution: str, outcome: str
) -> None:
    session = _build_session(rows_by_source=_standard_early_discharge_rows())
    client = _RouterClient(
        early_payload=_early_payload(external_care_span_id="D06"),
        stage_a=_stage_a_payload(treatment="missing", evolution=evolution, outcome=outcome),
    )

    res05 = await _run_05(session, client)
    assert res05["final"]["status"] == "non_compliant"
    assert res05["final"]["business_status_code"] == "S02"
    checks = {c["field"]: c for c in res05["final"]["customer_display_facts"]["checks"]}
    assert checks["treatment"]["state"] == "present"
    assert checks["evolution"]["state"] == evolution
    assert checks["outcome"]["state"] == outcome


# ---------------------------------------------------------------------------
# S12：正常完成住院治疗仅写“完善辅查、对症治疗” -> 保留原有严格标准且零额外调用
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_s12_normal_discharge_vague_text_keeps_strict_non_compliant_and_zero_extra_call() -> None:
    rows = _standard_early_discharge_rows(
        treatment_course="入院后完善辅查、对症治疗，症状好转后常规办理出院。住院期间病情平稳。出院时一般情况好。",
        discharge_order="定期门诊复查。",
    )
    session = _build_session(rows_by_source=rows)
    client = _RouterClient(
        stage_a=_stage_a_payload(treatment="missing", evolution="present", outcome="present"),
    )

    res05 = await _run_05(session, client)
    assert res05["final"]["status"] == "non_compliant"
    assert res05["final"]["business_status_code"] == "S02"
    assert client.early_calls == 0


# ---------------------------------------------------------------------------
# S14：相反证据、跨住院引用、正文截断、模型引文造假 -> 全部安全阻断
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,expected_04,expected_05",
    [
        ("contrary_evidence", "non_compliant", "non_compliant"),
        ("cross_visit_only", "non_compliant", "non_compliant"),
        ("truncated_source", "data_gap", "data_gap"),
        ("ungrounded_quote", "technical_error", "technical_error"),
    ],
)
async def test_s14_safety_blocks_contrary_cross_visit_truncated_and_ungrounded(
    mode: str, expected_04: str, expected_05: str
) -> None:
    truncated = frozenset({"inpat_drug_order"}) if mode == "truncated_source" else frozenset()
    session = _build_session(rows_by_source=_standard_early_discharge_rows(), truncated_sources=truncated)

    if mode == "contrary_evidence":
        payload = _early_payload(
            contrary_evidence_present=True,
            contrary_span_id="C01",
            contrary_quote="心电图",
            external_care_span_id="D06",
        )
    elif mode == "cross_visit_only":
        payload = _early_payload(cross_visit_only_evidence=True, external_care_span_id="D06")
    elif mode == "ungrounded_quote":
        payload = _early_payload(
            self_discharge_quote="原文根本不存在的伪造引文句子",
            external_care_span_id="D06",
        )
    else:
        payload = _early_payload(external_care_span_id="D06")

    client = _RouterClient(
        early_payload=payload,
        stage_a=_stage_a_payload(treatment="missing", evolution="present", outcome="present"),
    )
    res04 = await _run_04(session, client)
    res05 = await _run_05(session, client)
    assert res04["final"]["status"] == expected_04
    assert res05["final"]["status"] == expected_05
    assert res04["final"]["status"] != "not_applicable"
    assert res05["final"]["status"] != "compliant"


# ---------------------------------------------------------------------------
# 08-01-04 专项反例：无院外继续诊治建议 / 医师常规安排出院 / 合同禁止判 compliant
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"external_continued_care_advice": "absent", "external_care_span_id": "", "external_care_quote": ""},
        {"self_discharge_actor": "physician", "external_care_span_id": "D06"},
    ],
)
async def test_08_01_04_counterexamples_stay_non_compliant(overrides: Mapping[str, Any]) -> None:
    session = _build_session(rows_by_source=_standard_early_discharge_rows())
    client = _RouterClient(early_payload=_early_payload(**overrides))
    res04 = await _run_04(session, client)
    assert res04["final"]["status"] == "non_compliant"
    assert res04["final"]["business_status_code"] == "S02"


def test_08_01_04_early_discharge_display_facts_contract_forbids_compliant() -> None:
    facts = {
        "verification_kind": "malignant_discharge_plan_early_discharge_not_applicable",
        "malignant_diagnosis_present": True,
        "early_discharge_confirmed": True,
        "antitumor_treatment_performed": False,
        "external_continued_care_advised": True,
    }
    safe = safe_tumor_pathology_customer_display_facts(rule_id=RULE_04, raw=facts)
    assert safe == facts
    assert tumor_pathology_customer_fact_status_is_valid(rule_id=RULE_04, status="not_applicable", safe_facts=safe)
    assert not tumor_pathology_customer_fact_status_is_valid(rule_id=RULE_04, status="compliant", safe_facts=safe)
    assert not tumor_pathology_customer_fact_status_is_valid(rule_id=RULE_04, status="non_compliant", safe_facts=safe)


# ---------------------------------------------------------------------------
# R2 专项永久回归：确定性化疗反证保护 & 长临床正文后段零静默截断/超预算显式阻断
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drug_row",
    [
        {"document_id": "ord-chemo-name", "order_name": "紫杉醇注射液", "dose": "210mg", "route": "静滴", "order_status": "已执行"},
        {"document_id": "ord-chemo-catalog", "order_name": "院内化疗方案药", "drug_type": "化疗药", "order_status": "已执行"},
        {"document_id": "ord-chemo-unconfirmed", "order_name": "抗肿瘤新药", "drug_class": "抗肿瘤", "order_status": "已执行"},
    ],
)
async def test_r2_deterministic_chemo_guard_blocks_false_exemption_even_when_llm_misses(
    drug_row: Mapping[str, Any],
) -> None:
    """即便模型误判 diagnostic_only_confirmed，正式化疗识别器仍必须阻止 04/05 错误豁免。"""
    rows = _standard_early_discharge_rows(extra={"inpat_drug_order": (drug_row,)})
    session = _build_session(rows_by_source=rows)
    client = _RouterClient(
        early_payload=_early_payload(external_care_span_id="D06"),
        stage_a=_stage_a_payload(treatment="missing", evolution="present", outcome="present"),
    )
    res04 = await _run_04(session, client)
    res05 = await _run_05(session, client)
    assert res04["final"]["status"] == "non_compliant"
    assert res04["final"]["business_status_code"] == "S02"
    assert res05["final"]["status"] == "non_compliant"
    assert res05["final"]["business_status_code"] == "S02"


def test_r2_chemo_classifier_exception_is_never_silently_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_rows: Any) -> Any:
        raise RuntimeError("classifier failure")

    monkeypatch.setattr(eds, "classify_chemotherapy_order_eligibility", _boom)
    with pytest.raises(RuntimeError, match="classifier failure"):
        eds._has_deterministic_antitumor_drug_order(
            [{"document_id": "ord-1", "order_name": "生理盐水", "order_status": "已执行"}]
        )


@pytest.mark.asyncio
async def test_r2_long_clinical_text_after_750_chars_is_preserved_and_grounded() -> None:
    """病程正文超过 600/750 字符后段的化疗证据不得被静默截断，须完整送入模型并支持逐字定位阻断豁免。"""
    tail_evidence = "本次住院已实施紫杉醇联合顺铂化疗。"
    long_course = "观察。" * 250 + tail_evidence
    rows = _standard_early_discharge_rows(
        extra={
            "daily_course_record": (
                {
                    "document_id": "doc-daily-long",
                    "record_time": "2026-12-20 10:00:00",
                    "record_content": long_course,
                },
            )
        }
    )
    session = _build_session(rows_by_source=rows)
    client = _RouterClient(
        early_payload=_early_payload(
            actual_treatment_status="antitumor_performed",
            actual_treatment_span_id="C01",
            actual_treatment_quote=tail_evidence,
            omitted_important_treatment_in_discharge=True,
            external_care_span_id="D06",
        ),
        stage_a=_stage_a_payload(treatment="missing", evolution="present", outcome="present"),
    )
    res04 = await _run_04(session, client)
    res05 = await _run_05(session, client)
    assert client.early_calls == 1
    assert tail_evidence in client.early_prompts[0]
    assert res04["final"]["status"] == "non_compliant"
    assert res05["final"]["status"] == "non_compliant"


@pytest.mark.asyncio
async def test_r2_clinical_text_exceeding_total_budget_fails_closed_as_source_truncated() -> None:
    """临床正文确需截断（超过安全总预算）时，必须显式标记 source_truncated 并禁止错误豁免。"""
    huge_course = "常规查房观察无特殊。" * 5200  # > 48000 字符总预算
    rows = _standard_early_discharge_rows(
        extra={
            "daily_course_record": (
                {
                    "document_id": "doc-daily-huge",
                    "record_time": "2026-12-20 10:00:00",
                    "record_content": huge_course,
                },
            )
        }
    )
    session = _build_session(rows_by_source=rows)
    client = _RouterClient(
        early_payload=_early_payload(external_care_span_id="D06"),
        stage_a=_stage_a_payload(treatment="missing", evolution="present", outcome="present"),
    )
    res04 = await _run_04(session, client)
    res05 = await _run_05(session, client)
    assert client.early_calls == 0
    assert res04["final"]["status"] == "data_gap"
    assert res04["final"]["reason_code"] == "source_truncated"
    assert res05["final"]["status"] == "data_gap"
    assert res05["final"]["reason_code"] == "source_truncated"
