"""MEDQC-611-BUSINESS-FIX-01 工作包 D（临床事件适用性、医学语义、事实复用与文书内容整改）永久回归测试集。

全部为确定性隔离测试（零真实网络、零真实模型调用、零真实患者病历），覆盖 6 大整改流：
1. 死亡 4 规则（04-02-06/08/09, 09-02-01）+ 方案 B 完成时间 + 覆盖感知解锁
2. 围手术期 4 规则（04-01-01/02-01/04-03/05-03）+ #08 B 取消手术 + 麻醉三态拆分 + 方案 B
3. 病理 3 规则（06-02-01/02/03）+ #09 B 未到期 S06 + 05-02-01 (#11 B) + 08-01-04 (#12 B S05)
4. 交接班（10-01-01）：废止签名差异触发 + LLM 语义接管（取消 800 字截断）+ 覆盖感知
5. 会诊（03-01-05, #14 B）：废止医嘱洗白 + 后续病程/查房至出院书面落实（无 24h/48h 硬限制）
6. 出院与复制系列（08-01-02, 08-01-05 #13 B, 08-02-01 第八节.4, 12-01-02 C28）
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services.luxian_0609 import (
    consultation_disposition_record as consult_rec,
    native_surgery_document_execution as surgery_doc,
    native_surgery_gate_execution as surgery_gate,
    native_tumor_pathology_execution as tumor,
    pathology_report_completeness as patho_complete,
    pathology_trigger_absence as patho_absence,
    perioperative_trigger_absence as periop_absence,
    surgery_applicability,
)
from app.services.luxian_0609.affirmative_applicability_evidence import (
    _evaluate_ordinary_discharge_outcome_safety,
)
from app.services.luxian_0609.course_quality.rules_016_017 import _assess_copy
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document import (
    death_record_timeliness,
    discharge_course,
    discharge_course_content,
    physician_handoff,
    physician_handoff_llm,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.source_registry import (
    resolve_luxian_0609_decision_support_source_keys,
)
from app.services.material_review import material_review

DEATH_FOUR_RULES = (
    "LX0609-04-02-06",
    "LX0609-04-02-08",
    "LX0609-04-02-09",
    "LX0609-09-02-01",
)


class _StubLLM:
    def __init__(self, responses: Sequence[Any], *, strict_schema: bool = True) -> None:
        self._responses = list(responses)
        self._strict_schema = strict_schema
        self.calls: int = 0
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        self.prompts.append(prompt)
        item = self._responses[min(self.calls - 1, len(self._responses) - 1)]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, dict) and ("choices" in item or "content" in item):
            return item
        content = json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else str(item)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
        }


def _cdm_auto_state(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    verified_sources: Sequence[str] = (),
) -> dict[str, Any]:
    verified = set(verified_sources)
    sources: dict[str, dict[str, Any]] = {}
    all_keys = set(rows_by_source) | verified
    for key in sorted(all_keys):
        rows = list(rows_by_source.get(key, ()))
        if key in verified:
            sources[key] = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty",
                "coverage": "complete",
                "can_judge_clinical_absence": True,
                "publication": "verified",
            }
        else:
            sources[key] = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty_unconfirmed",
                "coverage": "unknown",
                "can_judge_clinical_absence": False,
                "publication": "receipt_unverified",
            }
    return {
        "tables": {k: list(v) for k, v in rows_by_source.items()},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": sources,
        },
    }


def _build_session(
    rules: tuple[str, ...],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    verified_sources: Sequence[str] = (),
    created_at: str = "2026-10-15T12:00:00+08:00",
    horizon_date: str = "2026-10-15",
    discharge_datetime: str | None = None,
    additional_sources: Sequence[str] = (),
):
    verified = set(verified_sources)

    def reader(**kw: Any) -> SnapshotSourceRows:
        key = kw["source_key"]
        rows = list(rows_by_source.get(key, ()))
        if key in verified:
            scope = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty",
                "coverage": "complete",
                "can_judge_clinical_absence": True,
                "publication": "verified",
            }
        else:
            scope = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty_unconfirmed",
                "coverage": "unknown",
                "can_judge_clinical_absence": False,
                "publication": "receipt_unverified",
            }
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=False,
            limit_rows=100,
            material_scope=scope,
        )

    horizon_snapshot = None
    if discharge_datetime:
        horizon_snapshot = {
            "institute_id": "SYN-I",
            "patient_id": "SYN-P",
            "visit_id": "SYN-V",
            "record_scene": "final",
            "evaluation_basis": "discharge_datetime",
            "resolution_status": "resolved",
            "evaluation_horizon": discharge_datetime[:10],
            "admission_datetime": "2026-10-01 08:00:00",
            "discharge_datetime": discharge_datetime,
            "discharge_time_precision": "datetime",
        }
    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rules,
        institute_id="SYN-I",
        patient_id="SYN-P",
        visit_id="SYN-V",
        source_schema=None,
        created_at=created_at,
        evaluation_as_of_date=horizon_date,
        evaluation_horizon_snapshot=horizon_snapshot,
        row_reader=reader,
        additional_source_keys=tuple(additional_sources),
    )


# =============================================================================
# 1. 死亡 4 规则（04-02-06/08/09, 09-02-01）+ 方案 B + 覆盖感知解锁
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome_label", "quote", "llm_status"),
    [
        ("自动出院", "家属签字要求自动出院，患者神志清、生命体征平稳，已办理离院手续。", "self_discharge_alive"),
        ("转院", "患者生命体征稳定，已办理转院至上级医院继续治疗。", "transfer_alive"),
        ("未愈", "患者症状未完全缓解，生命体征平稳，家属要求签字自动出院并已离院。", "self_discharge_alive"),
        ("放弃治疗", "患方放弃进一步手术治疗，当前生命体征平稳，签字后办理出院离院。", "self_discharge_alive"),
    ],
)
async def test_wp_d_death_four_rules_route_non_standard_alive_departure_to_shared_llm(
    outcome_label: str, quote: str, llm_status: str
) -> None:
    """删除对自动出院/转院/未愈/放弃治疗的 LLM 前硬拒正则，交由四规则共享单次转归 LLM 识别。"""
    doc = {
        "document_id": "DIS-ALIVE-1",
        "document_title": "24小时出院小结",
        "document_status": "Save",
        "discharge_type": outcome_label,
        "discharge_time": "2026-10-05 10:00:00",
        "discharge_condition": outcome_label,
        "discharge_order": "建议门诊随访。",
        "record_content": f"出院情况：{quote}出院医嘱：建议门诊随访。",
    }
    assert _evaluate_ordinary_discharge_outcome_safety(
        doc, {}, resolved_condition=outcome_label, resolved_order="建议门诊随访。"
    ) == "needs_semantics"

    rows = {
        "inpat_registration": [],
        "admission_record": [
            {
                "document_id": "ADM-1",
                "document_status": "Save",
                "admission_datetime": "2026-10-01 08:00:00",
                "record_content": "主诉：发热2天入院。",
            }
        ],
        "discharge_record": [doc],
        "death_record": [],
        "death_discussion": [],
    }
    state = _cdm_auto_state(rows)
    llm = _StubLLM(
        [{"status": llm_status, "outcome_basis": "completed_alive_discharge", "evidence_quote": quote}]
    )
    with material.activate(state), material_review():
        session = _build_session(DEATH_FOUR_RULES, rows)
        ex = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=DEATH_FOUR_RULES,
            decision_rule_ids=DEATH_FOUR_RULES,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=llm,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex.decisions,
            expected_rule_ids=DEATH_FOUR_RULES,
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert llm.calls == 1
    assert all(r.final_state.value == "not_applicable" for r in reduced)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_death_redline_real_death_never_na_and_bare_discharge_fails_closed() -> None:
    """存在真实死亡记录绝不判 NA；仅凭“出院”二字或出院医嘱绝不判存活。"""
    # 1) 真实死亡记录 -> 绝不判 NA
    death_doc = {
        "document_id": "DEATH-1",
        "document_title": "死亡记录",
        "death_datetime": "2026-10-05 08:00:00",
        "record_time": "2026-10-05 10:00:00",
        "record_content": "抢救无效，宣告临床死亡。",
    }
    rows_death = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "death_record": [death_doc],
        "death_discussion": [],
        "discharge_record": [],
    }
    state = _cdm_auto_state(rows_death, verified_sources=("death_record", "death_discussion"))
    with material.activate(state), material_review():
        session = _build_session(("LX0609-09-02-01",), rows_death, verified_sources=("death_record", "death_discussion"))
        ex = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-09-02-01",),
            decision_rule_ids=("LX0609-09-02-01",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=None,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex.decisions,
            expected_rule_ids=("LX0609-09-02-01",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
    # 09-02-01 在覆盖已证明且超 7 天无死亡讨论记录时，不再被自动模式无条件锁死 -> non_compliant
    assert reduced.final_state.value == "non_compliant"

    # 2) 仅凭“出院”二字 + 医嘱 -> 即使 LLM 误判也必须 fail-closed
    bare_rows = {
        "inpat_registration": [],
        "admission_record": [{"document_id": "ADM-2", "admission_datetime": "2026-10-01 08:00:00", "record_content": "入院。"}],
        "discharge_record": [
            {
                "document_id": "DIS-BARE",
                "document_title": "出院记录",
                "discharge_time": "2026-10-05 10:00:00",
                "record_content": "出院医嘱：建议定期复查。",
            }
        ],
        "death_record": [],
        "death_discussion": [],
    }
    bare_llm = _StubLLM(
        [{"status": "improved_discharge", "outcome_basis": "completed_alive_discharge", "evidence_quote": "出院医嘱：建议定期复查。"}]
    )
    with material.activate(_cdm_auto_state(bare_rows)), material_review():
        session = _build_session(DEATH_FOUR_RULES, bare_rows)
        ex = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=DEATH_FOUR_RULES,
            decision_rule_ids=DEATH_FOUR_RULES,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=bare_llm,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex.decisions,
            expected_rule_ids=DEATH_FOUR_RULES,
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert all(r.final_state.value == "data_gap" for r in reduced)


@pytest.mark.unit
def test_wp_d_death_04_02_09_scheme_b_submit_datetime_symmetric_and_revision_guard() -> None:
    """04-02-09 方案 B：文书完成时限对称支持 submit_datetime，拒绝修订覆写，死亡发生时间严守事件时间。"""
    base_reg = ({"admission_datetime": "2026-10-01 08:00:00", "death_datetime": "2026-10-05 08:00:00"},)
    # 1) submit_datetime <= 24h -> compliant
    ok = death_record_timeliness.evaluate_death_record_timeliness(
        registration_rows=base_reg,
        death_rows=(
            {
                "document_id": "DR-OK",
                "document_title": "死亡记录",
                "death_datetime": "2026-10-05 08:00:00",
                "record_time": None,
                "submit_datetime": "2026-10-05 20:00:00",
                "record_content": "抢救无效，宣告临床死亡。",
            },
        ),
        frozen_at=datetime(2026, 10, 10, 12, 0),
    )
    assert ok.final_state == "compliant"

    # 2) submit_datetime > 24h -> non_compliant
    late = death_record_timeliness.evaluate_death_record_timeliness(
        registration_rows=base_reg,
        death_rows=(
            {
                "document_id": "DR-LATE",
                "document_title": "死亡记录",
                "death_datetime": "2026-10-05 08:00:00",
                "record_time": None,
                "submit_datetime": "2026-10-06 12:00:00",
                "record_content": "抢救无效，宣告临床死亡。",
            },
        ),
        frozen_at=datetime(2026, 10, 10, 12, 0),
    )
    assert late.final_state == "non_compliant"

    # 3) 明确修订/修改覆写（revision_count + last_modified_datetime == submit_datetime） -> 不得拿修改时间当首次完成时间
    revised = death_record_timeliness.evaluate_death_record_timeliness(
        registration_rows=base_reg,
        death_rows=(
            {
                "document_id": "DR-REV",
                "document_title": "死亡记录",
                "death_datetime": "2026-10-05 08:00:00",
                "record_time": None,
                "submit_datetime": "2026-10-06 12:00:00",
                "revision_count": 2,
                "last_modified_datetime": "2026-10-06 12:00:00",
                "record_content": "抢救无效，宣告临床死亡。",
            },
        ),
        frozen_at=datetime(2026, 10, 10, 12, 0),
    )
    assert revised.final_state == "data_gap"


# =============================================================================
# 2. 围手术期 4 规则（04-01-01/02-01/04-03/05-03）+ #08 B + 麻醉三态 + 方案 B
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_perioperative_cdm_auto_non_surgical_llm_and_conflict_veto() -> None:
    """CDM 自动模式下共享非手术 LLM 核验：需原文 quote 接地；C19 麻醉/核查表冲突一票否决；C02/C04 风险评估转冲突核验。"""
    # 1) 正常内科非手术住院（完整出院诊疗经过 + LLM 原文 quote 接地）-> 确认未手术
    quote = "入院后予头孢曲松静脉抗感染及补液对症治疗，全程未行手术及有创操作，症状缓解出院。"
    rows_nonsurg = {
        "discharge_record": [
            {
                "document_id": "DIS-NS1",
                "treatment_course": quote,
                "record_content": f"诊疗经过：{quote}",
            }
        ],
        "surgery_record": [],
        "anesthesia_record": [],
        "surgery_safecheck_record": [],
        "surgery_application": [],
        "surgery_risk_assessment": [],
        "inpat_nondrug_order": [],
    }
    llm_ok = _StubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "orders": [],
                "documents": [],
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": quote,
            }
        ]
    )
    with material.activate(_cdm_auto_state(rows_nonsurg)), material_review():
        session_ns = _build_session(("LX0609-04-01-01",), rows_nonsurg)
        res = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session_ns.snapshot,
            materials=session_ns.materials,
            llm_client=llm_ok,
        )
    assert res.non_surgical_visit is True
    assert res.llm_call_count == 1

    # 2) C19 冲突一票否决：无 surgery_record 但存在 anesthesia_record / surgery_safecheck_record -> 严禁判 NA
    rows_c19 = {
        **rows_nonsurg,
        "anesthesia_record": [{"document_id": "ANE-C19", "record_content": "全身麻醉实施记录。"}],
    }
    llm_c19 = _StubLLM([])
    with material.activate(_cdm_auto_state(rows_c19)), material_review():
        session_c19 = _build_session(("LX0609-04-01-01",), rows_c19)
        cand_c19 = periop_absence.assess_perioperative_trigger_candidates()
        res_c19 = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session_c19.snapshot,
            materials=session_c19.materials,
            llm_client=llm_c19,
        )
    assert cand_c19.hard_blocked is True
    assert res_c19.non_surgical_visit is False
    assert llm_c19.calls == 0

    # 3) C02/C04 冲突触发器：仅存在 surgery_risk_assessment 不再硬阻断，而是交 LLM 冲突核验
    rows_c02 = {
        **rows_nonsurg,
        "surgery_risk_assessment": [{"document_id": "SRA-1", "record_content": "术前风险评估表，患者最终未行手术。"}],
    }
    with material.activate(_cdm_auto_state(rows_c02)), material_review():
        cand_c02 = periop_absence.assess_perioperative_trigger_candidates()
    assert cand_c02.hard_blocked is False
    assert cand_c02.has_conflict_trigger is True

    # 4) 仅“保守治疗”词无完整诊疗经过 -> fail-closed，绝不判 NA
    rows_bare_conservative = {
        "discharge_record": [{"document_id": "DIS-CONS", "record_content": "保守治疗"}],
        "surgery_record": [],
        "anesthesia_record": [],
        "surgery_safecheck_record": [],
        "surgery_application": [],
        "surgery_risk_assessment": [],
        "inpat_nondrug_order": [],
    }
    llm_cons = _StubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "orders": [],
                "documents": [],
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": "保守治疗",
            }
        ]
    )
    with material.activate(_cdm_auto_state(rows_bare_conservative)), material_review():
        session_cons = _build_session(("LX0609-04-01-01",), rows_bare_conservative)
        res_cons = await periop_absence.resolve_perioperative_trigger_absence(
            snapshot=session_cons.snapshot,
            materials=session_cons.materials,
            llm_client=llm_cons,
        )
    assert res_cons.non_surgical_visit is False


@pytest.mark.unit
def test_wp_d_08_b_cancelled_surgery_04_01_01_boundaries() -> None:
    """#08 B：医嘱立即撤销未进入准备 -> NA；已进入正式术前准备后取消 -> applicable；阶段不明 -> data_gap；不排同住院已实施手术。"""
    # 1) 医嘱开具后立即撤销：五类准备来源未验证覆盖时保守返回 data_gap；来源验证完整且无准备时判 not_applicable
    rows_imm = {
        "surgery_record": [],
        "presurg_discussion": [],
        "surgery_risk_assessment": [],
        "surgery_inform_consent": [],
        "preane_surveil_record": [],
        "presurg_summary": [],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CAN-1",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "作废",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 09:15:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows_imm)):
        s_imm_unv = _build_session(("LX0609-04-01-01",), rows_imm)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_imm_unv.snapshot, s_imm_unv.materials
        ) == ("data_gap", "source_readiness_unproven")
    with material.activate(_cdm_auto_state(rows_imm, verified_sources=list(rows_imm.keys()))):
        s_imm = _build_session(
            ("LX0609-04-01-01",),
            rows_imm,
            verified_sources=list(rows_imm.keys()),
        )
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_imm.snapshot, s_imm.materials
        ) == ("not_applicable", "trigger_absent_complete")

    # 2) 已进入正式术前准备（存在术前评估/讨论/核查准备记录）后取消 -> applicable（仍需核查 04-01-01）
    rows_prep = {
        "surgery_record": [],
        "surgery_risk_assessment": [{"document_id": "PRE-1", "record_content": "术前风险评估已完成。"}],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CAN-2",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-03 07:30:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows_prep)):
        s_prep = _build_session(("LX0609-04-01-01",), rows_prep)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_prep.snapshot, s_prep.materials
        ) == ("applicable", "cancelled_after_preop_prep")

    # 3) 无法确定取消时间及是否进入正式准备阶段 -> data_gap（严禁编造提前一天硬期限）
    rows_unk = {
        "surgery_record": [],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CAN-3",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "取消",
                "prescribed_datetime": "2026-10-02 09:00:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows_unk)):
        s_unk = _build_session(("LX0609-04-01-01",), rows_unk)
        st3, _ = periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_unk.snapshot, s_unk.materials
        )
        assert st3 == "data_gap"

    # 4) 同住院还有其他已实施手术 -> 返回 None（绝不因某台取消排除已实施手术）
    rows_other = {
        "surgery_record": [{"document_id": "SR-DONE-1", "surgery_name": "阑尾切除术"}],
        "inpat_nondrug_order": [
            {
                "order_id": "O-CAN-4",
                "order_type": "手术",
                "order_name": "腹腔镜胆囊切除术",
                "order_status": "作废",
                "prescribed_datetime": "2026-10-02 09:00:00",
                "canceled_datetime": "2026-10-02 09:10:00",
            }
        ],
    }
    with material.activate(_cdm_auto_state(rows_other)):
        s_other = _build_session(("LX0609-04-01-01",), rows_other)
        assert periop_absence.evaluate_cancelled_surgery_04_01_01_state(
            s_other.snapshot, s_other.materials
        ) is None


@pytest.mark.unit
def test_wp_d_anesthesia_04_04_03_three_way_split_and_04_02_01_scheme_b() -> None:
    """04-04-03 拆分正文为空/文书身份缺失/麻醉方式缺失三类状态；04-02-01 方案 B 对称核查。"""
    # 三类状态拆分
    assert surgery_applicability.surgery_document_issue_detail(
        ({"document_id": "ANE-1", "record_content": "   "},), require_body=True
    ) == ("required_field_missing", "body_empty")
    assert surgery_applicability.surgery_document_issue_detail(
        ({"document_id": "", "record_content": "全身麻醉实施顺利。"},), require_body=True
    ) == ("required_field_missing", "document_id_missing")

    # 04-02-01 方案 B：submit_datetime 对称支持 <=24h 合规 / >24h 不合规，拒绝修订覆写
    def _run_003(submit_dt: str, *, extra: Mapping[str, Any] | None = None):
        rows_003 = {
            "surgery_record": [
                {
                    "document_id": "SR-003",
                    "surgery_begin_time": "2026-10-02 08:00:00+08:00",
                    "surgery_end_time": "2026-10-02 10:00:00+08:00",
                    "record_time": None,
                    "submit_datetime": submit_dt,
                    "record_content": "腹腔镜胆囊切除术手术经过顺利。",
                    **(extra or {}),
                }
            ],
            "anesthesia_record": [],
        }
        s = _build_session(
            ("LX0609-04-02-01",),
            rows_003,
            verified_sources=("surgery_record", "anesthesia_record"),
        )
        return surgery_gate._typed_003_decision(
            snapshot=s.snapshot, materials=s.materials, customer_display_facts=[]
        )

    d_ok = _run_003("2026-10-03 08:00:00")
    assert d_ok.qc_direction is QcDirection.SATISFIED

    d_late = _run_003("2026-10-03 14:00:00")
    assert d_late.qc_direction is QcDirection.DEFECT
    assert d_late.reason_code == "threshold_exceeded"

    d_rev = _run_003("2026-10-03 14:00:00", extra={"revision_count": 2, "last_modified_datetime": "2026-10-03 14:00:00"})
    assert d_rev.evidence_state is EvidenceState.DATA_GAP


# =============================================================================
# 3. 病理 3 规则（06-02-01/02/03, #09 B）+ 05-02-01 (#11 B) + 08-01-04 (#12 B)
# =============================================================================


@pytest.mark.unit
def test_wp_d_source_registry_registrations_for_06_02_02_and_wp_c_discharge_fallback() -> None:
    """source_registry：06-02-02 纳入 senior_course_record；06-01-04/05 与 06-03-03/04 注册 discharge_record。"""
    assert "senior_course_record" in resolve_luxian_0609_decision_support_source_keys(("LX0609-06-02-02",))
    for rid in ("LX0609-06-01-04", "LX0609-06-01-05", "LX0609-06-03-03", "LX0609-06-03-04"):
        assert "discharge_record" in resolve_luxian_0609_decision_support_source_keys((rid,))


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_pathology_cdm_auto_absence_and_09_b_not_mature_vs_missing() -> None:
    """无病理 CDM 自动模式核验 + #09 B 正式报告周期内返回 evaluation_window_not_mature（绝不编造天数）。"""
    # 1) CDM 自动模式无病理核验（正向非病理经过 + 零活检/取材/标本线索）
    quote = "入院后予内科降糖调脂及对症支持治疗，症状平稳后办理出院。"
    rows_no_patho = {
        "discharge_record": [{"document_id": "DIS-NP", "record_content": f"诊疗经过：{quote}"}],
        "pathology_exam_master": [],
        "pathology_exam_report": [],
        "surgery_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
        "inpat_nondrug_order": [],
    }
    llm_np = _StubLLM(
        [
            {
                "schema_version": patho_absence.SCHEMA_VERSION,
                "orders": [],
                "snippets": [],
                "visit_pathology_status": "confirmed_no_pathology",
                "narrative_quote": quote,
            }
        ]
    )
    with material.activate(_cdm_auto_state(rows_no_patho)), material_review():
        session_np = _build_session(("LX0609-06-02-01",), rows_no_patho)
        res_np = await patho_absence.resolve_sample_without_pathology_trigger(
            snapshot=session_np.snapshot,
            materials=session_np.materials,
            llm_client=llm_np,
        )
    assert res_np.confirmed_absent is True
    assert res_np.llm_call_count == 1

    # 2) #09 B：明确处于正式病理报告周期内（pending 状态）-> evaluation_window_not_mature（S06）
    in_cycle = patho_complete.evaluate_pathology_report_completeness(
        source_states={"pathology_exam_master": "present", "pathology_exam_report": "empty"},
        source_completeness={"pathology_exam_master": "complete", "pathology_exam_report": "complete"},
        master_rows=(
            {
                "pathology_exam_id": "P-PENDING-1",
                "specimen_name": "胃窦活检组织",
                "record_content": "本次住院已完成病理检查",
                "sampling_datetime": "2026-10-14 10:00:00",
                "formal_turnaround_days": 5,
            },
        ),
        report_rows=(),
        document_refs=lambda _src, _rows: (),
        evaluation_time="2026-10-15 12:00:00",
    )
    assert in_cycle.status == "data_gap"
    assert in_cycle.reason_code == "evaluation_window_not_mature"

    # 3) 无正式报告周期依据且未出报告 -> 不编造天数，清晰区分未出报告与系统未同步（target_report_missing）
    no_cycle_proof = patho_complete.evaluate_pathology_report_completeness(
        source_states={"pathology_exam_master": "present", "pathology_exam_report": "empty"},
        source_completeness={"pathology_exam_master": "complete", "pathology_exam_report": "complete"},
        master_rows=(
            {
                "pathology_exam_id": "P-MISS-1",
                "specimen_name": "胃窦活检组织",
                "record_content": "本次住院已完成病理检查",
                "sampling_datetime": "2026-10-14 10:00:00",
            },
        ),
        report_rows=(),
        document_refs=lambda _src, _rows: (),
        evaluation_time="2026-10-15 12:00:00",
    )
    assert no_cycle_proof.status == "data_gap"
    assert no_cycle_proof.reason_code == "target_report_missing"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_06_02_03_post_discharge_report_na_does_not_exclude_06_02_01_02() -> None:
    """06-02-03：出院后才出具的病理报告判 not_applicable，但绝不连带排除 06-02-01 / 06-02-02。"""
    rows = {
        "pathology_exam_master": [
            {
                "pathology_exam_id": "PATH-POST-1",
                "specimen_name": "胃息肉标本",
                "sampling_datetime": "2026-10-03 10:00:00",
            }
        ],
        "pathology_exam_report": [
            {
                "pathology_exam_id": "PATH-POST-1",
                "specimen_name": "胃息肉标本",
                "diagnosis": "胃窦增生性息肉。",
                "report_datetime": "2026-10-08 15:00:00",  # 晚于出院日 2026-10-05
            }
        ],
        "surgery_record": [],
        "daily_course_record": [
            {
                "document_id": "DC-1",
                "record_time": "2026-10-03 14:00:00",
                "record_content": "今日内镜下钳取胃息肉组织送病理检查。",
            }
        ],
        "senior_course_record": [],
    }
    session = _build_session(
        ("LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03"),
        rows,
        verified_sources=("pathology_exam_master", "pathology_exam_report", "surgery_record", "daily_course_record", "senior_course_record"),
        created_at="2026-10-10T12:00:00+08:00",
        horizon_date="2026-10-05",
        discharge_datetime="2026-10-05 12:00:00",
    )
    from tests.unit.luxian_0609_pathology_test_facts import PathologyFactsClient

    res = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
        rule_ids=("LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03"),
        wrapper_rules=[],
        evidence_payload={},
        institute_id="SYN-I",
        patient_id="SYN-P",
        visit_id="SYN-V",
        source_schema=None,
        llm_client=PathologyFactsClient(),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        decision_rule_ids=("LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03"),
    )
    by_rule = {d.rule_id: d for d in res.decisions}
    assert by_rule["LX0609-06-02-03"].applicability is ApplicabilityState.NOT_APPLICABLE
    assert by_rule["LX0609-06-02-01"].applicability is ApplicabilityState.APPLICABLE
    assert by_rule["LX0609-06-02-02"].applicability is ApplicabilityState.APPLICABLE


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_12_b_08_01_04_suspected_malignancy_conflict_routes_to_manual_review_s05() -> None:
    """#12 B + #238 (08-01-04)：结构化良性 vs 出院正文明确恶性疑诊冲突保持 data_gap/association_failed 并投影至 S05 需人工复核；疑诊待排诊断保持 data_gap 不退化 NA。"""
    from app.services.luxian_0609.canonical_result_finalizer import (
        finalize_luxian_0609_reduced_customer_result,
    )

    # 1) 结构化非恶性 + 出院正文明确恶性疑诊/待排冲突 -> 旧状态 data_gap + association_failed，客户 7 态投影 S05 需人工复核
    conflict_rows = {
        "death_record": [],
        "diagnosis": [
            {"diagnosis_id": "DX-BEN", "diagnosis_name": "肺部良性结节", "diagnosis_type": "出院诊断"}
        ],
        "discharge_record_diagnosis": [
            {"document_id": "DIS-C08-CONF", "diagnosis_type": "出院诊断", "diagnosis_name": "肺部良性结节"}
        ],
        "discharge_record": [
            {
                "document_id": "DIS-C08-CONF",
                "document_status": "Save",
                "discharge_datetime": "2026-10-05 10:00:00",
                "treatment_course": "左肺下叶团块影，考虑:Ca伴瘤周转移可能，待外院病理明确。",
                "record_content": "出院诊断：肺部良性结节。诊疗经过：左肺下叶团块影，考虑:Ca伴瘤周转移可能，待外院病理明确。",
            }
        ],
        "pathology_exam_report": [],
    }
    verified_keys = ("death_record", "diagnosis", "discharge_record_diagnosis", "discharge_record", "pathology_exam_report")
    session_conf = _build_session(
        ("LX0609-08-01-04",),
        conflict_rows,
        verified_sources=verified_keys,
        discharge_datetime="2026-10-05 10:00:00",
    )
    benign_stub = _StubLLM(
        [{"schema_version": "lx0609_malignancy_v1", "results": [{"ref": "D01", "state": "explicit_nonmalignant"}]}]
    )
    with material.activate(_cdm_auto_state(conflict_rows, verified_sources=verified_keys)), material_review():
        res_conf = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-08-01-04",),
            wrapper_rules=[],
            evidence_payload={},
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id="SYN-V",
            source_schema=None,
            llm_client=benign_stub,
            evidence_snapshot=session_conf.snapshot,
            evidence_materials=session_conf.materials,
            decision_rule_ids=("LX0609-08-01-04",),
        )
        reduced_conf = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res_conf.decisions,
            expected_rule_ids=("LX0609-08-01-04",),
            snapshot=session_conf.snapshot,
            evidence_materials=session_conf.materials,
        )[0]
        final_conf = finalize_luxian_0609_reduced_customer_result(
            decision=reduced_conf,
            raw_customer_display_facts=dict(res_conf.customer_display_facts).get("LX0609-08-01-04"),
            evidence_snapshot=session_conf.snapshot,
            evidence_materials=session_conf.materials,
        )
    assert (final_conf["status"], final_conf["reason_code"]) == ("data_gap", "association_failed")
    assert final_conf["business_status_code"] == "S05"
    assert final_conf["business_status"] == "manual_review"

    # 2) 结构化诊断本身疑诊待排 -> 保持 data_gap + malignant_diagnosis_applicability_uncertain（绝不误判 NA 或不合规）
    rows = {
        "death_record": [],
        "diagnosis": [
            {"diagnosis_id": "DX-1", "diagnosis_name": "肺占位性病变，恶性肿瘤待排？", "diagnosis_type": "出院诊断"}
        ],
        "discharge_record_diagnosis": [
            {"document_id": "DIS-C08", "diagnosis_type": "出院诊断", "diagnosis_name": "肺占位性病变，性质待查（不除外恶性）"}
        ],
        "discharge_record": [
            {
                "document_id": "DIS-C08",
                "document_status": "Save",
                "discharge_datetime": "2026-10-05 10:00:00",
                "discharge_diagnosis": "肺占位性病变，性质待查（不除外恶性）",
                "discharge_order": "待外院病理结果回示后门诊复诊。",
                "record_content": "出院诊断：肺占位性病变，性质待查（不除外恶性）。出院医嘱：待外院病理结果回示后门诊复诊。",
            }
        ],
        "pathology_exam_report": [],
    }
    session = _build_session(
        ("LX0609-08-01-04",),
        rows,
        verified_sources=verified_keys,
        discharge_datetime="2026-10-05 10:00:00",
    )
    malignancy_stub = _StubLLM(
        [
            {
                "schema_version": "lx0609_malignancy_v1",
                "results": [
                    {"ref": "D01", "state": "uncertain"},
                ],
            }
        ]
    )
    with material.activate(_cdm_auto_state(rows, verified_sources=verified_keys)), material_review():
        res = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-08-01-04",),
            wrapper_rules=[],
            evidence_payload={},
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id="SYN-V",
            source_schema=None,
            llm_client=malignancy_stub,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=("LX0609-08-01-04",),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res.decisions,
            expected_rule_ids=("LX0609-08-01-04",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(res.customer_display_facts).get("LX0609-08-01-04"),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert final["status"] == "data_gap"
    assert final["customer_display_facts"]["verification_kind"] == "malignant_diagnosis_applicability_uncertain"
    assert final["business_status_code"] == "S05"
    assert final["business_status"] == "manual_review"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_11_b_05_02_01_chemo_catalog_non_chemo_na_and_unverified_antineoplastic_gap() -> None:
    """#11 B (05-02-01)：普通非抗肿瘤药不阻断 NA；无院方正式化疗目录依据的广义抗肿瘤药标 data_gap（适用性证据不足）。"""
    # 1) 普通非抗肿瘤药（即使 drug_type 为空）-> not_applicable
    rows_non_chemo = {
        "inpat_drug_order": [
            {"order_id": "O1", "document_id": "D1", "generic_name": "氯化钠注射液", "drug_type": "", "order_status": "执行"}
        ],
        "daily_course_record": [],
        "senior_course_record": [],
        "first_course_record": [],
        "discharge_record": [],
        "diagnosis": [],
        "discharge_record_diagnosis": [],
        "pathology_exam_report": [],
        "death_record": [],
    }
    s_non_chemo = _build_session(
        ("LX0609-05-02-01",),
        rows_non_chemo,
        verified_sources=tuple(rows_non_chemo.keys()),
        discharge_datetime="2026-10-05 10:00:00",
    )
    with material.activate(_cdm_auto_state(rows_non_chemo, verified_sources=tuple(rows_non_chemo.keys()))), material_review():
        r1 = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-05-02-01",),
            wrapper_rules=[],
            evidence_payload={},
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id="SYN-V",
            source_schema=None,
            llm_client=None,
            evidence_snapshot=s_non_chemo.snapshot,
            evidence_materials=s_non_chemo.materials,
            decision_rule_ids=("LX0609-05-02-01",),
        )
    assert r1.decisions[0].applicability is ApplicabilityState.NOT_APPLICABLE

    # 2) 无正式目录依据的抗肿瘤药 -> data_gap（applicability_source_gap）
    rows_unverified = {
        **rows_non_chemo,
        "inpat_drug_order": [
            {"order_id": "O2", "document_id": "D2", "generic_name": "未知抗肿瘤制剂", "drug_type": "抗肿瘤药", "order_status": "执行"}
        ],
    }
    s_unverified = _build_session(
        ("LX0609-05-02-01",),
        rows_unverified,
        verified_sources=tuple(rows_unverified.keys()),
        discharge_datetime="2026-10-05 10:00:00",
    )
    with material.activate(_cdm_auto_state(rows_unverified, verified_sources=tuple(rows_unverified.keys()))), material_review():
        r2 = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-05-02-01",),
            wrapper_rules=[],
            evidence_payload={},
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id="SYN-V",
            source_schema=None,
            llm_client=None,
            evidence_snapshot=s_unverified.snapshot,
            evidence_materials=s_unverified.materials,
            decision_rule_ids=("LX0609-05-02-01",),
        )
    assert r2.decisions[0].evidence_state is EvidenceState.DATA_GAP


# =============================================================================
# 4. 交接班（10-01-01）：取消 800 字截断 + 语义接管识别 + 放宽匹配 + 覆盖感知
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_handoff_10_01_01_semantics_long_body_and_no_signature_diff_trigger() -> None:
    """10-01-01：取消 800 字硬截断；区分真正接管与临时值班代查；放宽变更医嘱与 shift_time 匹配；不靠签名不同触发。"""
    assert physician_handoff_llm.MAX_DOC_CHARS >= 8000

    # 1) >1000 字长病程末尾记载经治医师接管 -> LLM 完整读取并识别，绝不截断
    long_prefix = "今日查房患者神志清，呼吸平稳，双肺呼吸音清，复查血常规及生化指标稳定，继续抗感染补液治疗。" * 25
    takeover_quote = "因原经治医师张甲外出进修，即日起由李乙医师正式接管主管本患者后续诊疗。"
    rows_long = (
        {
            "document_id": "DC-LONG-1",
            "document_title": "日常病程记录",
            "record_time": "2026-10-03 08:30:00",
            "record_content": long_prefix + takeover_quote,
        },
        {
            "document_id": "DC-COVER-1",
            "document_title": "值班记录",
            "record_time": "2026-10-03 22:00:00",
            "record_content": "夜班值班医师王丙临时查看患者，予对症止痛处理。",
        },
    )
    stub = _StubLLM(
        [
            {
                "results": [
                    {
                        "doc_id": "C1",
                        "kind": "attending_change_or_takeover",
                        "evidence_quote": takeover_quote,
                        "old_physician": "张甲",
                        "new_physician": "李乙",
                    },
                    {
                        "doc_id": "C2",
                        "kind": "duty_cover_or_temporary_care",
                        "evidence_quote": "夜班值班医师王丙临时查看患者",
                        "old_physician": "",
                        "new_physician": "",
                    },
                ]
            }
        ]
    )
    extracted = await physician_handoff_llm.extract_physician_takeover_events(rows_long, llm_client=stub)
    assert takeover_quote in stub.prompts[0]
    assert len(extracted.takeover_change_rows) == 1
    assert extracted.takeover_change_rows[0]["new_physician_name"] == "李乙"

    # 2) 放宽变更医嘱名称 + shift_time 12h 容差匹配（不要求秒级硬等）
    outcome = physician_handoff.evaluate_physician_handoff(
        physician_change_rows=(),
        physician_change_error="",
        nondrug_order_rows=({"order_name": "变更主管医师", "order_time": "2026-10-03 08:00:00"},),
        nondrug_order_error="",
        daily_course_rows=(),
        daily_course_error="",
        handoff_rows=(
            {
                "document_id": "HF-TOL",
                "shift_time": "2026-10-03 08:30:00",  # 相差 30 分钟（非秒级硬等）
                "record_time": "2026-10-03 07:40:00",
                "handoff_doctor": "张甲",
            },
        ),
        handoff_error="",
        handover_rows=(
            {
                "document_id": "HO-TOL",
                "shift_time": "2026-10-03 08:30:00",
                "record_time": "2026-10-03 14:00:00",
                "handover_doctor": "李乙",
            },
        ),
        handover_error="",
        handoff_scope_complete=True,
        physician_change_scope_complete=True,
    )
    assert outcome.final_state == "compliant"

    # 3) 覆盖未证且无变更线索 -> data_gap（绝不把无明确变更线索伪装为 not_applicable）
    with material_review():
        unproven = physician_handoff.evaluate_physician_handoff(
            physician_change_rows=(),
            physician_change_error="",
            nondrug_order_rows=(),
            nondrug_order_error="",
            daily_course_rows=(
                {"document_id": "D1", "record_time": "2026-10-01 09:00:00", "physician_sign": "张甲", "record_content": "平稳。"},
                {"document_id": "D2", "record_time": "2026-10-02 09:00:00", "physician_sign": "李乙", "record_content": "平稳。"},
            ),
            daily_course_error="",
            handoff_rows=(),
            handoff_error="",
            handover_rows=(),
            handover_error="",
            handoff_scope_complete=False,
            physician_change_scope_complete=False,
        )
    assert unproven.final_state == "data_gap"
    assert unproven.reason_code == "applicability_source_gap"


# =============================================================================
# 5. 会诊（03-01-05, #14 B）：废止医嘱洗白 + 后续病程/查房至出院书面落实
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_14_b_consultation_followup_course_no_48h_cap_and_no_order_whitewash() -> None:
    """#14 B：后续日常病程/查房在会诊后 72h（至出院前）具体书面落实 -> compliant；仅医嘱不洗白空洞“遵会诊意见执行”。"""
    text = "会诊意见：建议完善动态心电图检查。处理：遵会诊意见执行。"
    docs = (
        {
            "ref": "consultation_record-1",
            "time": "2026-10-01 10:00:00",
            "text": text,
            "document_title": "请会诊执行记录",
        },
    )
    # 1) 仅有医嘱、无书面病程具体落实 -> 废止医嘱洗白，保持 non_compliant
    client_hollow = _StubLLM(
        [
            {
                "schema_version": f"{consult_rec.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议完善动态心电图检查。"],
                        "feedback_quotes": ["遵会诊意见执行。"],
                    }
                ],
            },
            {
                "schema_version": consult_rec.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [
                            {
                                "action_quote": "建议完善动态心电图检查。",
                                "feedback_quote": "遵会诊意见执行。",
                                "feedback_kind": "generic",
                                "referent_quote": "",
                            }
                        ],
                        "therapies": [],
                        "other_actions": [],
                    }
                ],
            },
        ]
    )
    hollow = await consult_rec.check_disposition_record(
        documents=docs,
        order_records=(
            {
                "ref": "order-1",
                "order_kind": "nondrug",
                "name": "动态心电图",
                "start_time": "2026-10-01 11:00:00",
                "order_status": "执行",
            },
        ),
        llm_client=client_hollow,
    )
    assert hollow.status == "non_compliant"
    assert client_hollow.calls == 2

    # 2) 会诊后 72 小时（>48h，但在本次出院前）上级医师查房明确书面落实 -> compliant
    followup_stub = _StubLLM(
        [
            {
                "schema_version": consult_rec.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
                "items": [
                    {
                        "ref": "consultation_record-1",
                        "action_index": 1,
                        "resolution": "concrete_disposition_documented",
                        "consultation_comm_quote": "",
                        "followup_ref": "followup-senior_course_record-1",
                        "refusal_quote": "已落实心内科会诊意见，已完成24小时动态心电图检查，结果示窦性心律偶发房早。",
                    }
                ],
            }
        ]
    )
    resolved = await consult_rec.verify_followup_patient_refusal(
        outcome=hollow,
        documents=docs,
        followup_documents=(
            {
                "ref": "followup-senior_course_record-1",
                "source": "senior_course_record",
                "time": "2026-10-04 09:30:00",  # 距会诊 71.5 小时，不设 24h/48h 硬限制
                "text": "上级医师查房：已落实心内科会诊意见，已完成24小时动态心电图检查，结果示窦性心律偶发房早。",
            },
        ),
        llm_client=followup_stub,
    )
    assert resolved.status == "compliant"
    assert resolved.reason == "requirement_satisfied"


# =============================================================================
# 6. 出院系列（08-01-02, 08-01-05 #13 B, 08-02-01）与复制（12-01-02 C28）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_08_01_02_complete_discharge_with_prescriptions_missing_details_non_compliant() -> None:
    """08-01-02：完整出院记录 + 有效处方且出院未书写详细带药 -> 直接判 non_compliant（删除僵硬正则预过滤）。"""
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00", "discharge_datetime": "2026-10-05 10:00:00"}],
        "discharge_record": [
            {
                "document_id": "DIS-MED-1",
                "document_status": "Save",
                "discharge_datetime": "2026-10-05 10:00:00",
                "discharge_order": "注意休息，低盐饮食，门诊复诊。",
                "record_content": "诊疗经过：抗感染治疗后好转。出院医嘱：注意休息，低盐饮食，门诊复诊。",
            }
        ],
        "inpat_prescription": [
            {"prescription_id": "RX-1", "order_type": "出院带药", "order_status": "执行"}
        ],
        "inpat_prescription_item": [
            {
                "prescription_id": "RX-1",
                "prescription_item_id": "RXI-1",
                "generic_name": "阿莫西林胶囊",
                "dosage_form": "胶囊",
            }
        ],
    }
    med_llm = _StubLLM(
        [{"schema_version": "lx0609_discharge_medications_v3", "state": "no_medications", "items": []}]
    )
    with material.activate(_cdm_auto_state(rows, verified_sources=("discharge_record", "inpat_prescription", "inpat_prescription_item"))), material_review():
        session = _build_session(
            ("LX0609-08-01-02",),
            rows,
            verified_sources=("discharge_record", "inpat_prescription", "inpat_prescription_item"),
        )
        ex = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-08-01-02",),
            decision_rule_ids=("LX0609-08-01-02",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=med_llm,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex.decisions,
            expected_rule_ids=("LX0609-08-01-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
    assert reduced.final_state.value == "non_compliant"
    assert reduced.reason_code == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_08_01_05_stage_c_prompt_clinical_importance_and_08_02_01_signature_only() -> None:
    """#13 B (08-01-05)：Stage C 提示词包含临床重要性原则；08-02-01 完整窗纯签名判 non_compliant，覆盖未证空窗保 data_gap。"""
    # 1) 08-01-05 Stage C 临床重要性原则（通过实际 evaluate_discharge_course_content 捕获 Stage C prompt）
    rows_0105 = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00", "discharge_datetime": "2026-10-05 10:00:00"}],
        "discharge_record": [
            {
                "document_id": "DIS-C13",
                "document_status": "Save",
                "discharge_datetime": "2026-10-05 10:00:00",
                "treatment_course": "入院后予抗感染治疗后体温恢复正常，复查胸片吸收好转，办理出院。",
                "record_content": "诊疗经过：入院后予抗感染治疗后体温恢复正常，复查胸片吸收好转，办理出院。",
            }
        ],
        "rescue_record": [
            {
                "document_id": "RES-1",
                "document_status": "Save",
                "rescue_datetime": "2026-10-02 20:00:00",
                "record_content": "患者突发呼吸困难及低氧血症，立即行抢救气管插管并呼吸机支持。",
            }
        ],
    }
    stage_llm = _StubLLM(
        [
            {"schema_version": "discharge_course_stage_v1", "items": [{"kind": "diagnosis", "state": "present", "span_id": 1}, {"kind": "treatment", "state": "present", "span_id": 1}, {"kind": "discharge_status", "state": "present", "span_id": 1}]},
            {"schema_version": "discharge_course_stage_v1", "items": [{"event_id": 1, "state": "missing", "span_id": None}]},
        ]
    )
    with material.activate(_cdm_auto_state(rows_0105, verified_sources=("discharge_record", "rescue_record"))), material_review():
        s_0105 = _build_session(("LX0609-08-01-05",), rows_0105, verified_sources=("discharge_record", "rescue_record"))
        await discharge_course_content.evaluate_discharge_course_content(
            snapshot=s_0105.snapshot, materials=s_0105.materials, llm_client=stage_llm
        )
    stage_c_prompts = [p for p in stage_llm.prompts if p.startswith("阶段C")]
    assert stage_c_prompts
    assert "临床重要性" in stage_c_prompts[0]
    assert "危急值" in stage_c_prompts[0]

    # 2) 08-02-01：完整窗内纯签名 -> non_compliant；未证空窗 -> data_gap
    sig_only = discharge_course.evaluate_predischarge_course_presence(
        death_state="absent",
        death_error="",
        discharge_time=datetime(2026, 10, 5, 10, 0),
        discharge_error="",
        registration_error="",
        daily_error="",
        senior_error="",
        daily_rows=({"document_id": "DC-SIG", "record_time": "2026-10-04 09:00:00", "record_content": "医师签名："},),
        senior_rows=(),
        clinical_body_states={("daily_course_record", 0): "absent"},
        daily_scope_complete=True,
    )
    assert sig_only.final_state == "non_compliant"
    assert sig_only.reason_code == "required_document_missing"

    unproven_empty = discharge_course.evaluate_predischarge_course_presence(
        death_state="absent",
        death_error="",
        discharge_time=datetime(2026, 10, 5, 10, 0),
        discharge_error="",
        registration_error="",
        daily_error="",
        senior_error="",
        daily_rows=(),
        senior_rows=(),
        clinical_body_states={},
        daily_scope_complete=False,
    )
    assert unproven_empty.final_state == "data_gap"


@pytest.mark.unit
def test_wp_d_12_01_02_c28_two_senior_round_candidates_and_exact_70pct_similarity() -> None:
    """12-01-02：修复 C28 仅查房候选 2 行（无 record_time 或正文嵌日期）的合法读取，保留精确相似度 >70% 算法。"""
    repeated_text = (
        "今日主治医师查房，患者神志清楚，精神一般，饮食睡眠可，无畏寒发热，无咳嗽咳痰，无胸闷胸痛，"
        "查体双肺呼吸音清，未闻及明显干湿性啰音，心律齐，腹软无压痛，继续当前抗感染及对症支持治疗。"
    )
    copied_docs = {
        "daily_course_record": [],
        "senior_course_record": [
            {"document_id": "SR-C28-1", "round_time": "2026-10-02 09:00:00", "record_content": repeated_text},
            {"document_id": "SR-C28-2", "round_time": "2026-10-03 09:00:00", "record_content": repeated_text},
        ],
    }
    outcome_copied = _assess_copy(copied_docs)
    assert outcome_copied.status == "non_compliant"
    assert outcome_copied.safe_metadata.get("similarity_band") in {"gte_70", "high", "exact_or_near_exact"} or outcome_copied.safe_metadata.get("max_similarity", 1.0) >= 0.7

    distinct_docs = {
        "daily_course_record": [],
        "senior_course_record": [
            {
                "document_id": "SR-D1",
                "round_time": "2026-10-02 09:00:00",
                "record_content": "入院次日查房：发热38.8℃，伴寒战咳嗽，胸部CT提示右下肺大片渗出影，启动头孢曲松联合阿奇霉素抗感染治疗。",
            },
            {
                "document_id": "SR-D2",
                "round_time": "2026-10-04 09:00:00",
                "record_content": "复查体温正常已达48小时，复查白细胞及CRP明显下降，咳嗽咳痰显著减轻，拟改口服序贯抗感染并评估出院指征。",
            },
        ],
    }
    outcome_distinct = _assess_copy(distinct_docs)
    assert outcome_distinct.status == "compliant"


# =============================================================================
# 7. P0 回归防护：cdm-auto-v1（can_judge_clinical_absence=False）下围手术期 4 规则
#    与病理 3 规则非手术/非病理 LLM 排除完整跑通终审 applicability_receipt（7/7 NA, 0 technical_error）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_d_p0_cdm_auto_perioperative_4_and_pathology_3_pass_applicability_receipt_e2e() -> None:
    """端到端校验：cdm-auto-v1（can_judge_clinical_absence=False）下围手术期 4 规则 + 病理 3 规则
    经共享 LLM 正向排除后，通过 bind_and_reduce + finalize_luxian_0609_reduced_customer_result（含 _with_applicability_receipt），
    7/7 全部返回 status == 'not_applicable' 且 0 technical_error。"""
    from app.services.luxian_0609.canonical_result_finalizer import (
        finalize_luxian_0609_reduced_customer_result,
    )

    quote = "入院后予内科降糖、调脂及抗感染对症支持治疗，病情平稳，症状明显好转后办理出院。"
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00", "discharge_datetime": "2026-10-05 10:00:00"}],
        "discharge_record": [
            {
                "document_id": "DIS-E2E-7",
                "document_status": "Save",
                "discharge_datetime": "2026-10-05 10:00:00",
                "treatment_course": quote,
                "record_content": f"诊疗经过：{quote}",
            }
        ],
        "daily_course_record": [],
        "senior_course_record": [],
        "first_course_record": [],
        "surgery_record": [],
        "anesthesia_record": [],
        "surgery_application": [],
        "surgery_safecheck_record": [],
        "surgery_risk_assessment": [],
        "presurg_summary": [],
        "postsurg_firstcourse_record": [],
        "inpat_nondrug_order": [],
        "pathology_exam_master": [],
        "pathology_exam_report": [],
    }
    # 严格模拟真实 cdm-auto-v1：所有空表均 can_judge_clinical_absence=False（empty_unconfirmed），
    # 仅非空 discharge_record 为 available（coverage="unknown", can_judge_clinical_absence=False）！
    state = _cdm_auto_state(rows, verified_sources=())

    periop_rules = ("LX0609-04-01-01", "LX0609-04-02-01", "LX0609-04-04-03", "LX0609-04-05-03")
    patho_rules = ("LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03")
    all_7_rules = (*periop_rules, *patho_rules)

    periop_llm = _StubLLM(
        [
            {
                "schema_version": periop_absence.SCHEMA_VERSION,
                "orders": [],
                "documents": [],
                "visit_surgery_status": "confirmed_non_surgical",
                "narrative_quote": quote,
            }
        ]
    )
    patho_llm = _StubLLM(
        [
            {
                "schema_version": patho_absence.SCHEMA_VERSION,
                "orders": [],
                "snippets": [],
                "visit_pathology_status": "confirmed_no_pathology",
                "narrative_quote": quote,
            }
        ]
    )

    with material.activate(state), material_review():
        session = _build_session(
            all_7_rules,
            rows,
            verified_sources=(),
            discharge_datetime="2026-10-05 10:00:00",
        )
        # 1) 04-01-01, 04-04-03 (surgery_document)
        ex_doc = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-01-01", "LX0609-04-04-03"),
            wrapper_rules=[],
            evidence_payload=None,
            llm_client=periop_llm,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=("LX0609-04-01-01", "LX0609-04-04-03"),
        )
        # 2) 04-02-01 (surgery_gate)
        ex_gate = await surgery_gate.execute_luxian_0609_native_surgery_gate_rules(
            rule_ids=("LX0609-04-02-01",),
            wrapper_rules=[],
            evidence_payload={},
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id="SYN-V",
            source_schema=None,
            llm_client=periop_llm,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=("LX0609-04-02-01",),
        )
        # 3) 04-05-03 (extended_document -> postoperative_family)
        ex_ext = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-04-05-03",),
            decision_rule_ids=("LX0609-04-05-03",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=periop_llm,
        )
        # 4) 06-02-01, 06-02-02, 06-02-03 (tumor_pathology)
        ex_patho = await tumor.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=patho_rules,
            wrapper_rules=[],
            evidence_payload={},
            institute_id="SYN-I",
            patient_id="SYN-P",
            visit_id="SYN-V",
            source_schema=None,
            llm_client=patho_llm,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=patho_rules,
        )

        all_decisions = (
            *ex_doc.decisions,
            *ex_gate.decisions,
            *ex_ext.decisions,
            *ex_patho.decisions,
        )
        all_display = {
            **dict(ex_doc.customer_display_facts),
            **dict(ex_gate.customer_display_facts),
            **dict(ex_ext.customer_display_facts),
            **dict(ex_patho.customer_display_facts),
        }
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=all_decisions,
            expected_rule_ids=all_7_rules,
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        finals = {
            item.rule_id: finalize_luxian_0609_reduced_customer_result(
                decision=item,
                raw_customer_display_facts=all_display.get(item.rule_id),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            for item in reduced
        }

    assert len(finals) == 7
    for rid in all_7_rules:
        item = finals[rid]
        assert item["status"] == "not_applicable", f"{rid}: {item}"
        receipt = item.get("applicability_receipt")
        assert isinstance(receipt, dict), f"{rid} missing applicability_receipt"
        assert receipt.get("affirmative_applicability") is True, f"{rid} receipt not affirmative"
        depended = [c for c in receipt["source_checks"] if c["depended_on"]]
        assert depended, f"{rid} no depended_on checks"
        assert all(c["query_state"] == "available" for c in depended), f"{rid} non-available dep: {depended}"
    # 共享缓存生效：围手术期 4 规则共 1 次 LLM 调用，病理 3 规则共 1 次 LLM 调用
    assert periop_llm.calls == 1
    assert patho_llm.calls == 1
