from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping

import pytest

from app.services.case_identity import CaseRef
from app.services.luxian_0609.affirmative_applicability_evidence import (
    _evaluate_ordinary_discharge_outcome_safety,
    inspect_ordinary_discharge_refs,
)
from app.services.luxian_0609.evidence_material import Luxian0609EvidenceMaterialStore
from app.services.luxian_0609.evidence_snapshot import (
    Luxian0609EvidenceSnapshot,
    QueryStatus,
    SourceCompleteness,
    SourceObservation,
)
from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    DischargeApprovalInput,
    PASSAGE_SCHEMA_VERSION,
    _passages,
    extract_discharge_approval,
)
from app.services.luxian_0609.extended_document.discharge_family import execute_discharge_family
from app.services.luxian_0609.llm_prompt_privacy import redact_luxian_0609_patient_privacy
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.qc_workspace.canonical_result_store import validated_customer_explanation
from tests.unit.test_medqc_biz_fix_03_death_applicability import (
    DEATH_RULES,
    _base_admission,
    _base_alive_discharge,
    _run_death_family_under_cdm_auto,
)
from tests.unit.test_medqc_biz_fix_03_technical_failures import _make_session


class _StaticPassageLLM:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items
        self.calls = 0

    async def generate(
        self,
        prompt: str,
        *,
        max_completion_tokens: int,
        allow_length_retry: bool,
        response_format: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls += 1
        payload = {"schema_version": PASSAGE_SCHEMA_VERSION, "items": self._items}
        return {
            "choices": [
                {"message": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
        }


class _AliveDischargeFallbackLLM:
    def __init__(self, *, outcome: str = "alive_discharge", quote: str = "") -> None:
        self._outcome = outcome
        self._quote = quote
        self.calls = 0

    async def generate(
        self,
        prompt: str,
        *,
        max_completion_tokens: int = 512,
        allow_length_retry: bool = False,
        response_format: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls += 1
        payload = {
            "status": self._outcome,
            "evidence_quote": self._quote,
        }
        return {
            "content": json.dumps(payload, ensure_ascii=False),
            "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130},
            "finish_reason": "stop",
        }


def _build_discharge_approval_snapshot(
    *,
    senior_rows: list[dict[str, Any]] | None = None,
    daily_rows: list[dict[str, Any]] | None = None,
) -> tuple[Luxian0609EvidenceSnapshot, Luxian0609EvidenceMaterialStore]:
    session = _make_session(
        ("LX0609-08-02-02",),
        {
            "discharge_record": [
                {
                    "document_id": "dis-01",
                    "document_title": "出院记录",
                    "admission_time": "2026-09-01 09:00:00",
                    "discharge_time": "2026-09-08 10:00:00",
                    "discharge_condition": "病情好转，一般情况可。",
                    "discharge_order": "按时服药，门诊随诊。",
                    "record_content": "出院情况：病情好转。出院医嘱：按时服药，门诊随诊。",
                    "record_status": "signed",
                }
            ],
            "senior_course_record": list(senior_rows or ()),
            "daily_course_record": list(daily_rows or ()),
        },
    )
    return session.snapshot, session.materials


def _build_death_snapshot(
    *,
    discharge_doc: dict[str, Any],
    reg_row: dict[str, Any] | None = None,
    death_rows: list[dict[str, Any]] | None = None,
    death_discuss_rows: list[dict[str, Any]] | None = None,
) -> tuple[Luxian0609EvidenceSnapshot, Luxian0609EvidenceMaterialStore]:
    admission = {
        "document_id": "adm-01",
        "document_title": "入院记录",
        "admission_time": "2026-09-01 09:00:00",
        "record_content": "主诉：咳嗽3天。现病史：患者3天前无明显诱因出现咳嗽。",
        "record_status": "signed",
    }
    regs = [reg_row] if reg_row is not None else [
        {
            "admission_datetime": "2026-09-01 09:00:00",
            "discharge_datetime": "2026-09-08 10:00:00",
            "patient_status": "已出院",
        }
    ]
    deaths = death_rows or []
    discusses = death_discuss_rows or []
    observations = (
        SourceObservation("admission_record", QueryStatus.AVAILABLE, SourceCompleteness.COMPLETE, 1),
        SourceObservation("discharge_record", QueryStatus.AVAILABLE, SourceCompleteness.COMPLETE, 1),
        SourceObservation(
            "inpat_registration",
            QueryStatus.AVAILABLE if regs else QueryStatus.EMPTY,
            SourceCompleteness.COMPLETE,
            len(regs),
        ),
        SourceObservation(
            "death_record",
            QueryStatus.AVAILABLE if deaths else QueryStatus.EMPTY,
            SourceCompleteness.COMPLETE,
            len(deaths),
        ),
        SourceObservation(
            "death_discussion_record",
            QueryStatus.AVAILABLE if discusses else QueryStatus.EMPTY,
            SourceCompleteness.COMPLETE,
            len(discusses),
        ),
    )
    snapshot = Luxian0609EvidenceSnapshot(
        snapshot_hash="snap-reg-final-02-death",
        created_at="2026-09-10T08:00:00+08:00",
        observations=observations,
    )
    materials = Luxian0609EvidenceMaterialStore(
        sources={
            "admission_record": (admission,),
            "discharge_record": (discharge_doc,),
            "inpat_registration": tuple(regs),
            "death_record": tuple(deaths),
            "death_discussion_record": tuple(discusses),
        },
        source_scopes={
            "admission_record": {"status": "available"},
            "discharge_record": {"status": "available"},
            "inpat_registration": {"status": "available"},
            "death_record": {"status": "available"},
            "death_discussion_record": {"status": "available"},
        },
    )
    return snapshot, materials


# =====================================================================
# P0: LX0609-08-02-02 上级医师同意出院回归（含 C16 / C18 脱敏等价结构）
# =====================================================================


@pytest.mark.parametrize(
    "text",
    [
        "主任医师查房后指出：患者拟明日带药出院。",
        "主任医师查房后指出：拟明日带药出院。",
        "副主任医师：予以办理出院，如有不适随诊。",
        "副主任医师：予以办理出院。",
        # C18 脱敏等价：列举词“……等处理”与现症缓解后的“予以办理出院”
        "某副主任医师查房：入院后予抗感染、止咳、补液等处理，现患者诉症状稍缓解，予以办理出院。",
        "副主任医师查房记录：经吸氧、雾化等对症支持，目前症状明显缓解，予以办理出院。",
    ],
)
def test_p0_080202_positive_affirmative_dispositions_allowed(text: str) -> None:
    """R4（方案 C）迁移：经正式 extract_discharge_approval 入口单次调用通过（无正则误拦）。"""
    doc = DischargeApprovalInput("doc_01", "senior_course_record", text)
    llm = _StaticPassageLLM([{"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": "doc_01:1"}])
    res = asyncio.run(extract_discharge_approval((doc,), llm, numbered_passages=True))
    assert res.state == "ready" and llm.calls == 1
    assert res.assertions[0].opinion == "approved" and res.assertions[0].role == "senior"


@pytest.mark.parametrize(
    ("text", "opinion", "role"),
    [
        ("主任医师认为目前不适合今日出院。", "denied", "senior"),
        ("主任查房，家属同意今日出院。", "patient_request", "other"),
        ("住院医师：拟明日出院。", "conditional", "junior"),
        ("主任医师查房：病情平稳，等复查结果回报后再出院。", "conditional", "senior"),
        ("主任医师查房：需等拆线后可办理出院。", "conditional", "senior"),
        ("副主任医师查房：先等明日复查血常规后再出院。", "conditional", "senior"),
        ("副主任医师查房：等到体温正常后再予以办理出院。", "conditional", "senior"),
        ("主任医师查房：待病理结果回报后可安排出院。", "conditional", "senior"),
        ("主任医师查房：若病情好转可考虑出院。", "conditional", "senior"),
        ("主任医师查房：患者及家属强烈要求明日出院。", "patient_request", "other"),
        ("主任医师查房：患者本人决定明日出院。", "patient_request", "other"),
        ("查房见一般情况可，拟明日带药出院。", "approved", "senior"),
    ],
)
def test_p0_080202_negative_guards_remain_strictly_blocked(text: str, opinion: str, role: str) -> None:
    """R4（方案 C）迁移：经正式入口验证上述场景绝不会产生有效 senior+approved。"""
    source_type = "daily_course_record" if "查房见一般情况可" in text else "senior_course_record"
    doc = DischargeApprovalInput("doc_01", source_type, text)
    llm = _StaticPassageLLM([{"local_doc_id": "doc_01", "role": role, "opinion": opinion, "passage_id": "doc_01:1"}])
    res = asyncio.run(extract_discharge_approval((doc,), llm, numbered_passages=True))
    assert res.state == "ready"
    assert not (res.assertions[0].opinion == "approved" and res.assertions[0].role == "senior")


def test_p0_080202_c16_deidentified_multi_passage_senior_round_e2e() -> None:
    """C16 脱敏等价端到端：上级查房记录前段确立主任医师身份，后段独立句子写“拟明日带药出院”。"""
    body = (
        "某主任医师查房：查看患者，诉咳嗽咳痰较前明显减轻，无发热胸闷。"
        "查体双肺呼吸音清，未闻及明显干湿啰音。"
        "目前感染指标基本恢复正常，继续口服药物巩固治疗，拟明日带药出院。"
    )
    doc = DischargeApprovalInput("doc_01", "senior_course_record", body)
    safe = DischargeApprovalInput("doc_01", "senior_course_record", redact_luxian_0609_patient_privacy(body))
    passages = _passages(doc, safe)
    target_passage = next(p for p in passages if "拟明日带药出院" in p.safe_text)

    llm = _StaticPassageLLM(
        [{"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": target_passage.reference}]
    )
    extraction = asyncio.run(extract_discharge_approval((doc,), llm, numbered_passages=True))
    assert extraction.state == "ready"
    assert llm.calls == 1
    assert extraction.assertions[0].role == "senior"
    assert extraction.assertions[0].opinion == "approved"

    # 走真实规则执行入口与最终客户交付解释合同校验
    snapshot, materials = _build_discharge_approval_snapshot(
        senior_rows=[
            {
                "document_id": "sen-c16-01",
                "document_title": "主任医师查房记录",
                "record_time": "2026-09-07 09:30:00",
                "record_content": body,
                "record_status": "signed",
            }
        ]
    )
    family_llm = _StaticPassageLLM(
        [{"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": target_passage.reference}]
    )
    outcome = asyncio.run(
        execute_discharge_family(
            rule_ids=("LX0609-08-02-02",),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=family_llm,
        )
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=("LX0609-08-02-02",),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    canonical = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": "LX0609-08-02-02", "name": "LX0609-08-02-02"}],
        execution_results=[],
        reduced_decisions=reduced,
        delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        customer_display_facts=outcome.display_facts,
        audit_context={"evidence_snapshot": snapshot, "evidence_materials": materials},
    )
    item = canonical[0]
    assert item["status"] == "compliant"
    assert item["reason_code"] == "requirement_satisfied"
    validated_customer_explanation(item, rule_id="LX0609-08-02-02", status="compliant")


def test_p0_080202_c18_deidentified_enumeration_deng_chuli_e2e() -> None:
    """C18 脱敏等价端到端：上级查房记录含“……等处理，现患者诉症状稍缓解，予以办理出院”。"""
    body = (
        "某副主任医师查房记录：患者目前神志清楚，精神一般。"
        "副主任医师查房指出：入院后予抗感染、抑酸护胃、补液等处理，现患者诉症状稍缓解，予以办理出院。"
        "出院后注意休息，定期复查。"
    )
    doc = DischargeApprovalInput("doc_01", "senior_course_record", body)
    safe = DischargeApprovalInput("doc_01", "senior_course_record", redact_luxian_0609_patient_privacy(body))
    passages = _passages(doc, safe)
    target_passage = next(p for p in passages if "予以办理出院" in p.safe_text)

    snapshot, materials = _build_discharge_approval_snapshot(
        senior_rows=[
            {
                "document_id": "sen-c18-01",
                "document_title": "副主任医师查房记录",
                "record_time": "2026-09-07 15:00:00",
                "record_content": body,
                "record_status": "signed",
            }
        ]
    )
    family_llm = _StaticPassageLLM(
        [{"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": target_passage.reference}]
    )
    outcome = asyncio.run(
        execute_discharge_family(
            rule_ids=("LX0609-08-02-02",),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=family_llm,
        )
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=("LX0609-08-02-02",),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    canonical = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": "LX0609-08-02-02", "name": "LX0609-08-02-02"}],
        execution_results=[],
        reduced_decisions=reduced,
        delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        customer_display_facts=outcome.display_facts,
        audit_context={"evidence_snapshot": snapshot, "evidence_materials": materials},
    )
    item = canonical[0]
    assert item["status"] == "compliant"
    assert item["reason_code"] == "requirement_satisfied"
    assert family_llm.calls == 1
    validated_customer_explanation(item, rule_id="LX0609-08-02-02", status="compliant")


def test_p0_080202_junior_intervening_or_daily_note_still_rejected_e2e() -> None:
    """跨段上下文守卫安全边界：普通日常病程或被住院医师覆盖的跨段裸“拟”仍不得放行上级同意。"""
    # 1) daily_course_record 不得跨段继承上级上下文（解析层自动降级 role 为 unknown，绝不放行 senior approved）
    daily_body = "昨日主任医师查房见病情平稳。今日查房一般情况可，拟明日带药出院。"
    doc_daily = DischargeApprovalInput("doc_01", "daily_course_record", daily_body)
    safe_daily = DischargeApprovalInput("doc_01", "daily_course_record", redact_luxian_0609_patient_privacy(daily_body))
    p_daily = next(p for p in _passages(doc_daily, safe_daily) if "拟明日带药出院" in p.safe_text)
    llm_daily = _StaticPassageLLM(
        [{"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": p_daily.reference}]
    )
    ext_daily = asyncio.run(extract_discharge_approval((doc_daily,), llm_daily, numbered_passages=True))
    assert not any(a.role == "senior" and a.opinion == "approved" for a in ext_daily.assertions)

    # 2) senior_course_record 中间被住院医师覆盖后，按方案 C 由 LLM 返回 junior 或冲突段落，不得产生有效 senior+approved
    intervened_body = "主任医师查房见病情稳定。住院医师补充记录：目前复查结果待回报。继续观察，拟明日带药出院。"
    doc_int = DischargeApprovalInput("doc_01", "senior_course_record", intervened_body)
    safe_int = DischargeApprovalInput("doc_01", "senior_course_record", redact_luxian_0609_patient_privacy(intervened_body))
    p_int = next(p for p in _passages(doc_int, safe_int) if "拟明日带药出院" in p.safe_text)
    llm_int = _StaticPassageLLM(
        [{"local_doc_id": "doc_01", "role": "junior", "opinion": "conditional", "passage_id": p_int.reference}]
    )
    ext_int = asyncio.run(extract_discharge_approval((doc_int,), llm_int, numbered_passages=True))
    assert ext_int.state == "ready"
    assert not any(a.role == "senior" and a.opinion == "approved" for a in ext_int.assertions)

    # 3) senior_course_record 中本句为“住院医师：拟明日出院”，返回 junior 或显式冲突时均拦截（不放行 approved）
    junior_sent_body = "主任医师查房见病情平稳。住院医师：拟明日出院。"
    doc_jun = DischargeApprovalInput("doc_01", "senior_course_record", junior_sent_body)
    safe_jun = DischargeApprovalInput("doc_01", "senior_course_record", redact_luxian_0609_patient_privacy(junior_sent_body))
    p_jun = next(p for p in _passages(doc_jun, safe_jun) if "住院医师" in p.safe_text)
    llm_jun = _StaticPassageLLM(
        [
            {
                "local_doc_id": "doc_01",
                "role": "senior",
                "opinion": "approved",
                "passage_id": p_jun.reference,
                "conflicting_passage_id": p_jun.reference,
            }
        ]
    )
    ext_jun = asyncio.run(extract_discharge_approval((doc_jun,), llm_jun, numbered_passages=True))
    assert ext_jun.state == "ready"
    assert ext_jun.assertions[0].opinion == "conflicting"
    assert not any(a.role == "senior" and a.opinion == "approved" for a in ext_jun.assertions)


# =====================================================================
# P1: 死亡4条规则自由文本“其他”误拦修复与非正常离院严格保护
# =====================================================================


def test_p1_death_codex_three_order_scenarios() -> None:
    """Codex 复现的 3 组核心场景：普通医嘱/含“其他不适随诊”放行，“转归：其他”继续拒绝。"""
    doc_base = {"discharge_condition": "好转", "record_content": "出院情况：好转。"}
    assert (
        _evaluate_ordinary_discharge_outcome_safety(
            doc_base, {}, resolved_condition="好转", resolved_order="按时服药"
        )
        == "fast_pass"
    )
    assert (
        _evaluate_ordinary_discharge_outcome_safety(
            doc_base, {}, resolved_condition="好转", resolved_order="按时服药，其他不适随诊"
        )
        == "fast_pass"
    )
    assert (
        _evaluate_ordinary_discharge_outcome_safety(
            doc_base, {}, resolved_condition="好转", resolved_order="转归：其他"
        )
        == "reject"
    )
    # 自由文本中正常好转后提及“要求出院”不得被新增叙事正则误拦（与 07b03f8ce 保持一致，进入受控语义核验）
    doc_c22 = {
        "discharge_condition": "患者病情好转，一般情况可。",
        "record_content": "诊疗经过：经对症治疗后病情好转，患者及家属要求出院，予办理出院。出院情况：病情好转。",
    }
    assert (
        _evaluate_ordinary_discharge_outcome_safety(
            doc_c22,
            {},
            resolved_condition=doc_c22["discharge_condition"],
            resolved_order="按时服药，门诊随诊。",
        )
        == "needs_semantics"
    )
    # 自由文本出院情况（非权威结构化词表）进入受控语义核验，不被普通词“其他”硬拒绝
    doc_narr = {
        "discharge_condition": "患者一般情况好转，无发热咳嗽，无其他明显不适。",
        "record_content": "出院情况：患者一般情况好转，无其他明显不适。出院医嘱：按时服药，其他不适随诊。",
    }
    assert (
        _evaluate_ordinary_discharge_outcome_safety(
            doc_narr,
            {},
            resolved_condition=doc_narr["discharge_condition"],
            resolved_order="按时服药，其他不适随诊",
        )
        == "needs_semantics"
    )


@pytest.mark.parametrize(
    "doc,reg",
    [
        # 明确结构化/标签化转归不明
        ({"condition_transform": "其他", "discharge_condition": "好转"}, {}),
        ({"discharge_outcome": "不详", "discharge_condition": "好转"}, {}),
        ({"discharge_condition": "其他"}, {}),
        ({"discharge_condition": "出院情况：不详"}, {}),
        ({"discharge_condition": "好转", "discharge_order": "出院方式：其他"}, {}),
        ({"discharge_condition": "好转"}, {"discharge_outcome": "其他"}),
        # 5 类受保护非正常离院/恶化（对应 C05/C07/C08/C10/C12；无恶化/放弃治疗的普通自动出院交由受控 LLM 语义核验，绝不走快路径）
        ({"discharge_condition": "危重", "record_content": "家属要求放弃治疗并签字离院。"}, {}),
        ({"discharge_condition": "一般", "record_content": "患者及家属拒绝继续治疗，办理离院。"}, {}),
        ({"discharge_condition": "恶化", "record_content": "建议转上级医院进一步治疗，办理转院。"}, {}),
        ({"discharge_condition": "未愈", "record_content": "病情未见好转。"}, {}),
        # 真实死亡与证据冲突
        ({"discharge_condition": "好转", "death_datetime": "2026-09-08 09:00:00"}, {}),
        ({"discharge_condition": "好转", "record_content": "经抢救无效，宣告临床死亡。"}, {}),
        ({"condition_transform": "好转", "record_content": "患者于今日自动出院。"}, {}),
    ],
)
def test_p1_death_safety_protections_remain_rejected(
    doc: dict[str, Any], reg: dict[str, Any]
) -> None:
    rc = str(doc.get("discharge_condition") or "好转")
    ro = str(doc.get("discharge_order") or "按时服药")
    assert (
        _evaluate_ordinary_discharge_outcome_safety(doc, reg, resolved_condition=rc, resolved_order=ro)
        == "reject"
    )


@pytest.mark.asyncio
async def test_p1_death_patient_auto_discharge_request_restored_protection() -> None:
    """恢复原回归保护输入：{"discharge_condition":"一般","record_content":"患方要求自动出院。"}。
    允许进入受控 LLM 核验（绝不走 fast_pass），但仅凭请求表述即使模型误判存活离院也不得判四条死亡规则不适用。
    """
    from app.services.luxian_0609.extended_document.death_fallback_semantics import (
        verify_ordinary_alive_discharge_semantics,
    )

    doc = {"discharge_condition": "一般", "record_content": "患方要求自动出院。"}
    triage = _evaluate_ordinary_discharge_outcome_safety(
        doc, {}, resolved_condition="一般", resolved_order="按时服药"
    )
    assert triage in {"needs_semantics", "reject"}
    assert triage != "fast_pass"

    class _OverEagerLLM:
        async def generate(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "status": "self_discharge_alive",
                                    "outcome_basis": "completed_alive_discharge",
                                    "evidence_quote": "患方要求自动出院。",
                                },
                                ensure_ascii=False,
                            )
                        },
                        "finish_reason": "stop",
                    }
                ]
            }

    outcome = await verify_ordinary_alive_discharge_semantics(
        discharge_row=doc,
        llm_client=_OverEagerLLM(),
    )
    assert outcome.verified is False


def test_p1_death_four_rules_e2e_ordinary_order_with_qita_vs_ama_and_death() -> None:
    """真实死亡4规则端到端：普通存活出院（医嘱含“其他不适随诊”）恢复 not_applicable；自动出院、明确转归不明与真实死亡继续保护。"""
    # 场景1：普通存活出院（自由文本出院情况 + 出院医嘱含“若有其他不适及时随诊”，无结构化转归列）
    ref_ord = CaseRef("INST-REG02", "PAT-REG02-01", "VIS-REG02-01")
    ord_dis = _base_alive_discharge(
        ref_ord,
        condition_transform="",
        discharge_condition="患者症状明显缓解，一般情况良好，准予出院。",
        discharge_order="1.按时服药；2.定期门诊复查；3.若有其他不适及时随诊。",
        record_content=(
            "出院情况：患者症状明显缓解，一般情况良好，准予出院。"
            "出院医嘱：1.按时服药；2.定期门诊复查；3.若有其他不适及时随诊。"
        ),
    )
    llm_alive = _AliveDischargeFallbackLLM(
        outcome="alive_discharge", quote="患者症状明显缓解，一般情况良好，准予出院。"
    )
    out_ord = asyncio.run(
        _run_death_family_under_cdm_auto(
            ref=ref_ord,
            rows_by_source={
                "admission_record": [_base_admission(ref_ord)],
                "discharge_record": [ord_dis],
            },
            llm_client=llm_alive,
        )
    )
    for rid in DEATH_RULES:
        assert out_ord["canonical"][rid]["status"] == "not_applicable", rid
        assert out_ord["envelope"][rid]["status"] == "not_applicable", rid

    # 场景2：自动出院/放弃治疗（对应 C01/C05/C07/C08/C10/C12）绝不放行
    ref_ama = CaseRef("INST-REG02", "PAT-REG02-02", "VIS-REG02-02")
    ama_dis = _base_alive_discharge(
        ref_ama,
        condition_transform="",
        discharge_condition="家属要求放弃治疗并办理自动出院。",
        discharge_order="若有其他不适及时随诊。",
        record_content="出院情况：家属要求放弃治疗并办理自动出院。出院医嘱：若有其他不适及时随诊。",
    )
    out_ama = asyncio.run(
        _run_death_family_under_cdm_auto(
            ref=ref_ama,
            rows_by_source={
                "admission_record": [_base_admission(ref_ama)],
                "discharge_record": [ama_dis],
            },
            llm_client=llm_alive,
        )
    )
    for rid in DEATH_RULES:
        assert out_ama["canonical"][rid]["status"] == "data_gap", rid

    # 场景3：明确“转归：其他”仍必须拦截为 data_gap
    ref_unk = CaseRef("INST-REG02", "PAT-REG02-03", "VIS-REG02-03")
    unk_dis = _base_alive_discharge(
        ref_unk,
        condition_transform="",
        discharge_condition="好转",
        discharge_order="转归：其他",
        record_content="出院情况：好转。出院医嘱：转归：其他。",
    )
    out_unk = asyncio.run(
        _run_death_family_under_cdm_auto(
            ref=ref_unk,
            rows_by_source={
                "admission_record": [_base_admission(ref_unk)],
                "discharge_record": [unk_dis],
            },
            llm_client=llm_alive,
        )
    )
    for rid in DEATH_RULES:
        assert out_unk["canonical"][rid]["status"] == "data_gap", rid

    # 场景4：仅无死亡记录、出院情况空缺时不得推定不适用
    ref_emp = CaseRef("INST-REG02", "PAT-REG02-04", "VIS-REG02-04")
    emp_dis = _base_alive_discharge(
        ref_emp,
        condition_transform="",
        discharge_condition="",
        discharge_order="按时服药。",
        record_content="出院医嘱：按时服药。",
    )
    out_emp = asyncio.run(
        _run_death_family_under_cdm_auto(
            ref=ref_emp,
            rows_by_source={
                "admission_record": [_base_admission(ref_emp)],
                "discharge_record": [emp_dis],
            },
            llm_client=llm_alive,
        )
    )
    for rid in DEATH_RULES:
        assert out_emp["canonical"][rid]["status"] == "data_gap", rid
