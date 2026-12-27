"""MEDQC-7-RULES-RESTORE-01 回归测试：
- LX0609-03-01-01：已执行会诊医嘱无对应请会诊执行记录（医嘱触发、1对1匹配、禁借用、禁数量配对、到期与覆盖证明保护）
- LX0609-03-01-04：会诊建议落实情况（[-72h, +24h] 窗口、继续原治疗更早医嘱、禁自证会诊医嘱、禁词面绕过 LLM、权威时间锚、合理不采纳+其余项逐项核对）
- LX0609-03-01-04 vs LX0609-03-01-05 四象限独立展示 + 同住院同会诊同建议/措施单次扣分 + 跨会诊/跨措施/部分重叠绝不误合并
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services.luxian_0609 import (
    consultation_disposition_record as consult_rec,
    native_consultation_episode_execution as episode,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
    validate_luxian_0609_published_customer_display_facts,
)
from app.services.luxian_0609.consultation_measure_check import (
    SCHEMA_VERSION as MEASURE_SCHEMA_VERSION,
    check_consultation_measures,
)
from app.services.luxian_0609.consultation_order_scope import (
    build_consultation_defect_dedup_key,
    consultation_event_dedup_token,
    order_in_verification_window,
)
from app.services.luxian_0609.customer_renderer import (
    customer_finding_from_controlled_facts,
    project_seven_state_status,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.material_review import material_review
from app.services.scoring_service import (
    resolve_event_level_deduplication,
    resolve_item_dedup_note,
    score_result,
)

RULE_01 = "LX0609-03-01-01"
RULE_04 = "LX0609-03-01-04"
RULE_05 = "LX0609-03-01-05"

BANDS = [
    {"name": "甲", "min_score": 90, "max_score": 100},
    {"name": "乙", "min_score": 75, "max_score": 90},
    {"name": "丙", "min_score": 0, "max_score": 75},
]


class _StubLLM:
    def __init__(self, *responses: Any) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return False

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        content = json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else str(item)
        return {
            "content": content,
            "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
        }


def _build_env(
    rule_ids: Sequence[str],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    verified_sources: Sequence[str] = (),
    visit_id: str = "SYN-RESTORE-VIS",
    horizon_date: str = "2026-10-15",
    admission_datetime: str = "2026-10-01 08:00:00",
    discharge_datetime: str | None = "2026-10-15 10:00:00",
):
    verified = set(verified_sources)
    base_rows: dict[str, list[Mapping[str, Any]]] = {
        "evaluation_context.horizon": [{"horizon_date": horizon_date}],
        "inpat_registration": [
            {
                "admission_datetime": admission_datetime,
                **({"discharge_datetime": discharge_datetime} if discharge_datetime else {}),
            }
        ],
        "inpat_registration.discharge_horizon": (
            [{"discharge_datetime": discharge_datetime}] if discharge_datetime else []
        ),
    }
    for k, v in rows_by_source.items():
        base_rows[k] = list(v)

    all_keys = (
        set(base_rows)
        | verified
        | {
            "consultation_record",
            "inpat_nondrug_order",
            "inpat_drug_order",
            "daily_course_record",
            "senior_course_record",
            "discharge_record",
            "exam_master",
            "exam_item_report",
            "labtest_master",
            "labtest_item_report",
            "surgery_record",
            "transfer_out_record",
            "transfer_in_record",
            "postsurg_firstcourse_record",
        }
    )
    sources_scope: dict[str, dict[str, Any]] = {}
    for key in sorted(all_keys):
        rows = list(base_rows.get(key, ()))
        if key in verified or key in {"evaluation_context.horizon", "inpat_registration", "inpat_registration.discharge_horizon"}:
            sources_scope[key] = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty",
                "coverage": "complete",
                "can_judge_clinical_absence": True,
                "publication": "verified",
            }
        else:
            sources_scope[key] = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty_unconfirmed",
                "coverage": "unknown",
                "can_judge_clinical_absence": False,
                "publication": "receipt_unverified",
            }

    state = {
        "tables": {k: list(base_rows.get(k, ())) for k in sorted(all_keys)},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": sources_scope,
        },
    }

    def reader(**kw: Any) -> SnapshotSourceRows:
        key = kw["source_key"]
        return SnapshotSourceRows.create(
            source_key=key,
            rows=list(base_rows.get(key, ())),
            truncated=False,
            limit_rows=48,
            material_scope=sources_scope[key],
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=tuple(rule_ids),
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id=visit_id,
        source_schema="cdm",
        created_at="2026-10-15T12:00:00+08:00",
        evaluation_as_of_date=horizon_date[:10],
        row_reader=reader,
    )
    return state, session


def _scoring_standard() -> dict[str, Any]:
    return {
        "id": "std-consult-restore",
        "name": "终末评分标准",
        "scene": "final",
        "status": "active",
        "base_score": 100.0,
        "grade_bands": BANDS,
        "veto_grade": "丙",
        "updated_at": "2026-12-26T00:00:00",
        "groups": [
            {"group_name": "会诊记录", "max_deduction": None, "sort_order": 1},
        ],
        "items": [
            {"group_name": "会诊记录", "rule_id": RULE_01, "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "会诊记录", "rule_id": RULE_04, "deduction": 4.0, "is_veto": False, "enabled": True},
            {"group_name": "会诊记录", "rule_id": RULE_05, "deduction": 2.0, "is_veto": False, "enabled": True},
        ],
    }


# ===========================================================================
# 1. LX0609-03-01-01：已执行会诊医嘱无对应请会诊执行记录
# ===========================================================================


@pytest.mark.asyncio
async def test_030101_executed_order_with_zero_consultation_records_proven_coverage_is_non_compliant() -> None:
    """已执行会诊医嘱 + 0 条 consultation_record + 覆盖已证实 + 已到期 -> non_compliant（绝不短路为不适用）。"""
    rows = {
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-C1",
                "order_name": "请心内科会诊",
                "order_type": "会诊",
                "order_status": "已执行",
                "prescribed_datetime": "2026-10-10 09:00:00",
                "carried_datetime": "2026-10-10 10:00:00",
            }
        ],
        "consultation_record": [],
    }
    state, session = _build_env(
        (RULE_01,),
        rows,
        verified_sources=("inpat_nondrug_order", "consultation_record"),
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,),
            decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=_StubLLM(),
        )
        assert exec_res.decisions[0].reason_code == "required_document_missing"
        assert exec_res.decisions[0].qc_direction.value == "defect"
        facts = dict(exec_res.customer_display_facts)[RULE_01]
        assert facts["verification_kind"] == "consultation_order_execution_record_check"
        assert facts["executed_order_count"] == 1
        assert facts["missing_order_count"] == 1
        validated = validate_luxian_0609_published_customer_display_facts(
            rule_id=RULE_01, raw=facts, status="non_compliant", reason_code="required_document_missing",
        )
        assert validated is not None
        rendered = customer_finding_from_controlled_facts(
            rule_id=RULE_01, facts=validated, status="non_compliant",
        )
        assert "1条未见对应请会诊执行记录" in rendered


@pytest.mark.asyncio
async def test_030101_executed_order_with_unproven_consultation_record_coverage_is_data_gap() -> None:
    """已执行会诊医嘱 + 0 条 consultation_record 但覆盖未证实 -> data_gap，绝不误判医生违规。"""
    rows = {
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-C1",
                "order_name": "请心内科会诊",
                "order_status": "已执行",
                "carried_datetime": "2026-10-10 10:00:00",
            }
        ],
        "consultation_record": [],
    }
    state, session = _build_env(
        (RULE_01,),
        rows,
        verified_sources=("inpat_nondrug_order",),  # consultation_record NOT verified!
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,),
            decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=_StubLLM(),
        )
        assert exec_res.decisions[0].evidence_state.value == "data_gap"
        assert exec_res.decisions[0].reason_code == "source_readiness_unproven"


@pytest.mark.asyncio
async def test_030101_cancelled_and_unexecuted_orders_only_with_proven_coverage_is_not_applicable() -> None:
    """仅作废/撤销/未执行会诊医嘱 + 医嘱来源覆盖已证实 -> not_applicable。"""
    rows = {
        "inpat_nondrug_order": [
            {"order_id": "ORD-1", "order_name": "请心内科会诊", "order_status": "作废", "canceled_datetime": "2026-10-10 09:05:00"},
            {"order_id": "ORD-2", "order_name": "请呼吸科会诊", "order_status": "已撤销"},
            {"order_id": "ORD-3", "order_name": "请消化科会诊", "order_status": "未执行"},
            {"order_id": "ORD-4", "order_name": "请肾内科会诊", "order_status": "新开"},
            {"order_id": "ORD-5", "order_name": "心电图", "order_status": "已执行", "carried_datetime": "2026-10-10 11:00:00"},
        ],
        "consultation_record": [],
    }
    state, session = _build_env(
        (RULE_01,),
        rows,
        verified_sources=("inpat_nondrug_order", "consultation_record"),
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,),
            decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=_StubLLM(),
        )
        assert exec_res.decisions[0].applicability.value == "not_applicable"
        assert exec_res.decisions[0].reason_code == "trigger_absent_complete"


@pytest.mark.asyncio
async def test_030101_unproven_empty_nondrug_order_never_returns_not_applicable() -> None:
    """医嘱空表且未证实覆盖 -> data_gap，绝不误判 not_applicable。"""
    state, session = _build_env(
        (RULE_01,),
        {"inpat_nondrug_order": [], "consultation_record": []},
        verified_sources=(),
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,),
            decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=_StubLLM(),
        )
        assert exec_res.decisions[0].evidence_state.value == "data_gap"
        assert exec_res.decisions[0].reason_code == "source_readiness_unproven"


@pytest.mark.asyncio
async def test_030101_not_yet_due_projects_to_s06() -> None:
    """在院患者已执行普通会诊医嘱尚未满 24 小时 -> data_gap + evaluation_window_not_mature（S06 暂未到评价时点）。"""
    rows = {
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-C1",
                "order_name": "请心内科会诊",
                "order_status": "已执行",
                "carried_datetime": "2026-10-15 08:00:00",
            }
        ],
        "consultation_record": [],
    }
    state, session = _build_env(
        (RULE_01,),
        rows,
        verified_sources=("inpat_nondrug_order", "consultation_record"),
        horizon_date="2026-10-15 14:00:00",
        discharge_datetime=None,
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,),
            decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=_StubLLM(),
        )
        assert exec_res.decisions[0].evidence_state.value == "data_gap"
        assert exec_res.decisions[0].reason_code == "evaluation_window_not_mature"
        proj = project_seven_state_status({
            "rule_id": RULE_01,
            "status": "data_gap",
            "reason_code": exec_res.decisions[0].reason_code,
        })
        assert proj["business_status_code"] == "S06"


@pytest.mark.asyncio
async def test_030101_multi_consultation_no_borrowing_and_no_count_only_pairing() -> None:
    """2 条已执行会诊医嘱（心内科 + 神经内科）对 2 份记录（心内科 + 骨科）：严禁按数量配对、严禁跨会诊借用 -> non_compliant。"""
    rows = {
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-CARD",
                "order_name": "请心内科会诊",
                "order_status": "已执行",
                "carried_datetime": "2026-10-10 09:00:00",
            },
            {
                "order_id": "ORD-NEURO",
                "order_name": "请神经内科会诊",
                "order_status": "已执行",
                "carried_datetime": "2026-10-11 09:00:00",
            },
        ],
        "consultation_record": [
            {
                "document_id": "DOC-CARD",
                "record_time": "2026-10-10 15:00:00",
                "record_content": "心内科会诊意见：考虑心功能不全，建议加用呋塞米利尿。",
            },
            {
                "document_id": "DOC-ORTHO",
                "record_time": "2026-10-11 16:00:00",
                "record_content": "骨科会诊意见：右膝退行性变，建议局部制动及理疗。",
            },
        ],
    }
    client = _StubLLM({
        "schema_version": "consultation-order-record-link-v2",
        "links": [
            {
                "order_ref": "inpat_nondrug_order-1",
                "status": "matched",
                "record_ref": "consultation_record-1",
                "record_nature": "execution_record",
                "department_match": "matched",
                "evidence_quote": "心内科会诊意见：考虑心功能不全",
                "confidence": "high",
            },
            {
                "order_ref": "inpat_nondrug_order-2",
                "status": "unmatched",
                "record_ref": "",
                "record_nature": "irrelevant",
                "department_match": "mismatch",
                "evidence_quote": "",
                "confidence": "high",
            },
        ],
    })
    state, session = _build_env(
        (RULE_01,),
        rows,
        verified_sources=("inpat_nondrug_order", "consultation_record"),
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,),
            decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=client,
        )
        assert exec_res.decisions[0].qc_direction.value == "defect"
        facts = dict(exec_res.customer_display_facts)[RULE_01]
        assert facts["executed_order_count"] == 2
        assert facts["matched_order_count"] == 1
        assert facts["missing_order_count"] == 1


@pytest.mark.asyncio
async def test_030101_llm_cross_consultation_borrowing_blocked_to_data_gap() -> None:
    """LLM 试图把同一份 consultation_record-1 重复分配给两条不同会诊医嘱 -> Python 强制拦截借用并降为 data_gap。"""
    rows = {
        "inpat_nondrug_order": [
            {"order_id": "ORD-1", "order_name": "请心内科会诊", "order_status": "已执行", "carried_datetime": "2026-10-10 09:00:00"},
            {"order_id": "ORD-2", "order_name": "请心内科再次会诊", "order_status": "已执行", "carried_datetime": "2026-10-12 09:00:00"},
        ],
        "consultation_record": [
            {"document_id": "DOC-1", "record_time": "2026-10-10 15:00:00", "record_content": "心内科会诊意见：建议加用呋塞米。"},
        ],
    }
    client = _StubLLM({
        "schema_version": "consultation-order-record-link-v2",
        "links": [
            {
                "order_ref": "inpat_nondrug_order-1",
                "status": "matched",
                "record_ref": "consultation_record-1",
                "record_nature": "execution_record",
                "department_match": "matched",
                "evidence_quote": "心内科会诊意见：建议加用呋塞米",
                "confidence": "high",
            },
            {
                "order_ref": "inpat_nondrug_order-2",
                "status": "matched",
                "record_ref": "consultation_record-1",
                "record_nature": "execution_record",
                "department_match": "matched",
                "evidence_quote": "心内科会诊意见：建议加用呋塞米",
                "confidence": "high",
            },
        ],
    })
    state, session = _build_env(
        (RULE_01,),
        rows,
        verified_sources=("inpat_nondrug_order", "consultation_record"),
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,),
            decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=client,
        )
        assert exec_res.decisions[0].evidence_state.value == "data_gap"
        assert exec_res.decisions[0].reason_code == "linkage_unresolved"


@pytest.mark.asyncio
async def test_030101_reliable_key_matching_1to1_with_semantic_nature_verification() -> None:
    """可靠业务键优先（向 LLM 透传 key_matched_record_ref），经语义核验确为执行记录且科室一致 -> compliant。"""
    rows = {
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-1",
                "consultation_id": "CID-1",
                "application_id": "APP-1",
                "order_name": "请心内科会诊",
                "order_status": "已执行",
                "carried_datetime": "2026-10-10 09:00:00",
            },
            {
                "order_id": "ORD-2",
                "consultation_id": "CID-2",
                "application_id": "APP-2",
                "order_name": "请骨科会诊",
                "order_status": "已执行",
                "carried_datetime": "2026-10-11 09:00:00",
            },
        ],
        "consultation_record": [
            {
                "document_id": "DOC-1",
                "consultation_id": "CID-1",
                "application_id": "APP-1",
                "record_time": "2026-10-10 14:00:00",
                "record_content": "心内科会诊意见：予呋塞米利尿治疗。",
            },
            {
                "document_id": "DOC-2",
                "consultation_id": "CID-2",
                "application_id": "APP-2",
                "record_time": "2026-10-11 14:00:00",
                "record_content": "骨科会诊意见：建议局部制动及理疗。",
            },
        ],
    }
    client = _StubLLM({
        "schema_version": "consultation-order-record-link-v2",
        "links": [
            {
                "order_ref": "inpat_nondrug_order-1",
                "status": "matched",
                "record_ref": "consultation_record-1",
                "record_nature": "execution_record",
                "department_match": "matched",
                "evidence_quote": "心内科会诊意见：予呋塞米利尿治疗",
                "confidence": "high",
            },
            {
                "order_ref": "inpat_nondrug_order-2",
                "status": "matched",
                "record_ref": "consultation_record-2",
                "record_nature": "execution_record",
                "department_match": "matched",
                "evidence_quote": "骨科会诊意见：建议局部制动及理疗",
                "confidence": "high",
            },
        ],
    })
    state, session = _build_env(
        (RULE_01,),
        rows,
        verified_sources=("inpat_nondrug_order", "consultation_record"),
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,),
            decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(RULE_01,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        finalized = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(exec_res.customer_display_facts).get(RULE_01),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        assert reduced.final_state.value == "compliant"
        assert finalized["status"] == "compliant"
        assert exec_res.llm_call_count == 1
        assert '"key_matched_record_ref":"consultation_record-1"' in client.prompts[0]
        assert '"key_matched_record_ref":"consultation_record-2"' in client.prompts[0]
        facts = dict(exec_res.customer_display_facts)[RULE_01]
        assert facts["matched_order_count"] == 2
        assert facts["missing_order_count"] == 0


@pytest.mark.asyncio
async def test_r2_030101_codex_counterexamples_multikey_conflict_and_pure_application() -> None:
    """MEDQC-7-RULES-RESTORE-01-R2 Codex 独立反例回归（经正式执行器 + Reducer + Finalizer 全链路）：
    1. 会诊号一致、申请号一致、正常执行记录 -> compliant；
    2. 会诊号一致，但申请号冲突且正文科室不一致 -> 不得判合规，按证据冲突退 data_gap (linkage_unresolved)；
    3. 会诊号一致，但正文仅为“会诊申请：请心内科会诊。” -> 不得判合规，按文书性质不足退 data_gap (linkage_unresolved)。
    """
    # 反例 1：会诊号一致、申请号一致、正常执行记录 -> compliant
    rows_ok = {
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-R2-1",
                "consultation_id": "CID-R2-1",
                "application_id": "APP-R2-1",
                "order_name": "请心内科普通会诊",
                "order_status": "已执行",
                "carried_datetime": "2026-10-10 09:00:00",
            }
        ],
        "consultation_record": [
            {
                "document_id": "DOC-R2-1",
                "consultation_id": "CID-R2-1",
                "application_id": "APP-R2-1",
                "record_time": "2026-10-10 15:00:00",
                "record_content": "心内科会诊医师查房意见：考虑阵发性房颤，建议完善心脏彩超并加用美托洛尔。",
            }
        ],
    }
    llm_ok = _StubLLM({
        "schema_version": "consultation-order-record-link-v2",
        "links": [
            {
                "order_ref": "inpat_nondrug_order-1",
                "status": "matched",
                "record_ref": "consultation_record-1",
                "record_nature": "execution_record",
                "department_match": "matched",
                "evidence_quote": "心内科会诊医师查房意见：考虑阵发性房颤",
                "confidence": "high",
            }
        ],
    })
    state_ok, session_ok = _build_env(
        (RULE_01,), rows_ok, verified_sources=("inpat_nondrug_order", "consultation_record"),
    )
    with material.activate(state_ok), material_review():
        res_ok = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,), decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST", patient_id="SYN-PAT", visit_id="SYN-R2-1",
            source_schema="cdm", evidence_materials=session_ok.materials,
            evidence_snapshot=session_ok.snapshot, llm_client=llm_ok,
        )
        red_ok = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res_ok.decisions, expected_rule_ids=(RULE_01,),
            snapshot=session_ok.snapshot, evidence_materials=session_ok.materials,
        )[0]
        fin_ok = finalize_luxian_0609_reduced_customer_result(
            decision=red_ok,
            raw_customer_display_facts=dict(res_ok.customer_display_facts).get(RULE_01),
            evidence_snapshot=session_ok.snapshot, evidence_materials=session_ok.materials,
        )
        assert red_ok.final_state.value == "compliant"
        assert fin_ok["status"] == "compliant"

    # 反例 2：会诊号一致，但申请号冲突且正文科室不一致 -> 严禁放行合规，归 data_gap (linkage_unresolved)
    rows_conflict = {
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-R2-2",
                "consultation_id": "CID-R2-2",
                "application_id": "APP-CARD-01",
                "order_name": "请心内科普通会诊",
                "order_status": "已执行",
                "carried_datetime": "2026-10-10 09:00:00",
            }
        ],
        "consultation_record": [
            {
                "document_id": "DOC-R2-2",
                "consultation_id": "CID-R2-2",
                "application_id": "APP-NEURO-99",
                "record_time": "2026-10-10 15:00:00",
                "record_content": "神经内科会诊意见：考虑脑供血不足，建议完善头颅MRI检查。",
            }
        ],
    }
    state_cf, session_cf = _build_env(
        (RULE_01,), rows_conflict, verified_sources=("inpat_nondrug_order", "consultation_record"),
    )
    with material.activate(state_cf), material_review():
        res_cf = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,), decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST", patient_id="SYN-PAT", visit_id="SYN-R2-2",
            source_schema="cdm", evidence_materials=session_cf.materials,
            evidence_snapshot=session_cf.snapshot, llm_client=_StubLLM(),
        )
        red_cf = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res_cf.decisions, expected_rule_ids=(RULE_01,),
            snapshot=session_cf.snapshot, evidence_materials=session_cf.materials,
        )[0]
        fin_cf = finalize_luxian_0609_reduced_customer_result(
            decision=red_cf,
            raw_customer_display_facts=dict(res_cf.customer_display_facts).get(RULE_01),
            evidence_snapshot=session_cf.snapshot, evidence_materials=session_cf.materials,
        )
        assert red_cf.final_state.value == "data_gap"
        assert red_cf.reason_code == "linkage_unresolved"
        assert fin_cf["status"] == "data_gap"

    # 反例 3：会诊号一致，但正文仅为“会诊申请：请心内科会诊。” -> 不得判合规，归 data_gap (linkage_unresolved)
    rows_app_only = {
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-R2-3",
                "consultation_id": "CID-R2-3",
                "application_id": "APP-R2-3",
                "order_name": "请心内科普通会诊",
                "order_status": "已执行",
                "carried_datetime": "2026-10-10 09:00:00",
            }
        ],
        "consultation_record": [
            {
                "document_id": "DOC-R2-3",
                "consultation_id": "CID-R2-3",
                "application_id": "APP-R2-3",
                "record_time": "2026-10-10 09:05:00",
                "record_content": "会诊申请：请心内科会诊。",
            }
        ],
    }
    # 即使模型给出 application_only，或尝试返回 unmatched，程序均按七状态归 data_gap（绝不误放行合规，也不简单改判违规）
    llm_app_only = _StubLLM({
        "schema_version": "consultation-order-record-link-v2",
        "links": [
            {
                "order_ref": "inpat_nondrug_order-1",
                "status": "ambiguous",
                "record_ref": "",
                "record_nature": "application_only",
                "department_match": "matched",
                "evidence_quote": "",
                "confidence": "high",
            }
        ],
    })
    state_ap, session_ap = _build_env(
        (RULE_01,), rows_app_only, verified_sources=("inpat_nondrug_order", "consultation_record"),
    )
    with material.activate(state_ap), material_review():
        res_ap = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,), decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST", patient_id="SYN-PAT", visit_id="SYN-R2-3",
            source_schema="cdm", evidence_materials=session_ap.materials,
            evidence_snapshot=session_ap.snapshot, llm_client=llm_app_only,
        )
        red_ap = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res_ap.decisions, expected_rule_ids=(RULE_01,),
            snapshot=session_ap.snapshot, evidence_materials=session_ap.materials,
        )[0]
        fin_ap = finalize_luxian_0609_reduced_customer_result(
            decision=red_ap,
            raw_customer_display_facts=dict(res_ap.customer_display_facts).get(RULE_01),
            evidence_snapshot=session_ap.snapshot, evidence_materials=session_ap.materials,
        )
        assert red_ap.final_state.value == "data_gap"
        assert red_ap.reason_code == "linkage_unresolved"
        assert fin_ap["status"] == "data_gap"
        assert res_ap.llm_call_count == 1

    # 额外硬护栏验证：即使模型错误输出 status=matched 但 record_nature=application_only，程序硬裁决仍拦阻为 data_gap
    llm_app_only_guard = _StubLLM({
        "schema_version": "consultation-order-record-link-v2",
        "links": [
            {
                "order_ref": "inpat_nondrug_order-1",
                "status": "matched",
                "record_ref": "consultation_record-1",
                "record_nature": "application_only",
                "department_match": "matched",
                "evidence_quote": "会诊申请：请心内科会诊。",
                "confidence": "high",
            }
        ],
    })
    with material.activate(state_ap), material_review():
        res_ap2 = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_01,), decision_rule_ids=(RULE_01,),
            institute_id="SYN-INST", patient_id="SYN-PAT", visit_id="SYN-R2-3",
            source_schema="cdm", evidence_materials=session_ap.materials,
            evidence_snapshot=session_ap.snapshot, llm_client=llm_app_only_guard,
        )
        red_ap2 = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res_ap2.decisions, expected_rule_ids=(RULE_01,),
            snapshot=session_ap.snapshot, evidence_materials=session_ap.materials,
        )[0]
        assert red_ap2.final_state.value == "data_gap"
        assert red_ap2.reason_code == "linkage_unresolved"


# ===========================================================================
# 2. LX0609-03-01-04：[-72h, +24h] 窗口、自排除会诊医嘱、禁词面作弊、时间锚与合理不采纳
# ===========================================================================


@pytest.mark.parametrize(
    ("order_dt", "continuation", "expected"),
    [
        (datetime(2026, 10, 11, 9, 0), False, True),   # +23h -> PASS
        (datetime(2026, 10, 11, 10, 0), False, True),  # +24h -> PASS
        (datetime(2026, 10, 11, 11, 0), False, False), # +25h -> REJECT
        (datetime(2026, 10, 7, 11, 0), False, True),   # -71h -> PASS
        (datetime(2026, 10, 7, 10, 0), False, True),   # -72h -> PASS
        (datetime(2026, 10, 7, 9, 0), False, False),   # -73h -> REJECT
        (datetime(2026, 10, 5, 10, 0), True, True),    # continuation earlier (-120h) -> PASS
        (datetime(2026, 10, 11, 11, 0), True, False),  # continuation > +24h -> REJECT
    ],
)
def test_030104_order_window_exact_minus_72h_to_plus_24h_and_continuation(
    order_dt: datetime, continuation: bool, expected: bool,
) -> None:
    opinion_dt = datetime(2026, 10, 10, 10, 0)
    assert order_in_verification_window(
        order_dt, opinion_dt, order_precise=True, opinion_precise=True, continuation=continuation,
    ) is expected


def test_030104_consultation_request_order_never_treated_as_implementation_candidate() -> None:
    """请××科会诊 / 院内会诊 / 急会诊 医嘱绝不能进入普通会诊建议的执行候选。"""
    opinion_dt = datetime(2026, 10, 10, 10, 0)
    rec = episode._Recommendation(
        "consultation_record-1#r1", "test", "建议完善心脏彩超检查", "完善心脏彩超", "consultation_record-1",
    )
    completed = (
        episode._CompletedRecommendation(
            "consultation_record-1", rec, episode._ObservedTime(opinion_dt, True),
        ),
    )
    candidates = (
        episode._CandidateDocument(
            "inpat_nondrug_order-1",
            "inpat_nondrug_order",
            episode._ObservedTime(datetime(2026, 10, 10, 9, 30), True),
            "请心内科会诊；会诊",
            is_consultation_request_order=True,
        ),
        episode._CandidateDocument(
            "inpat_nondrug_order-2",
            "inpat_nondrug_order",
            episode._ObservedTime(datetime(2026, 10, 10, 9, 40), True),
            "院内急会诊",
        ),
        episode._CandidateDocument(
            "inpat_nondrug_order-3",
            "inpat_nondrug_order",
            episode._ObservedTime(datetime(2026, 10, 11, 9, 0), True),  # +23h
            "心脏彩超检查；检查",
        ),
    )
    _, allowed = episode._execution_prompt(completed=completed, candidates=candidates)
    assert allowed["consultation_record-1#r1"] == frozenset({"inpat_nondrug_order-3"})


def test_030104_lexical_match_guard_never_bypasses_llm_semantic_verification() -> None:
    """禁词面作弊：_apply_lexical_order_matches 绝不绕过 LLM 语义核对将 absent 自动升级为 linked_specific。"""
    rec = episode._Recommendation(
        "r1", "medication", "加用注射用头孢曲松钠抗感染", "注射用头孢曲松钠", "consultation_record-1",
    )
    completed = (
        episode._CompletedRecommendation(
            "consultation_record-1", rec, episode._ObservedTime(datetime(2026, 10, 10, 10, 0), True),
        ),
    )
    candidates = (
        episode._CandidateDocument(
            "inpat_drug_order-1",
            "inpat_drug_order",
            episode._ObservedTime(datetime(2026, 10, 10, 11, 0), True),
            "注射用头孢哌酮舒巴坦钠；抗感染",
        ),
        episode._CandidateDocument(
            "inpat_nondrug_order-1",
            "inpat_nondrug_order",
            episode._ObservedTime(datetime(2026, 10, 10, 10, 30), True),
            "请感染科会诊",
            is_consultation_request_order=True,
        ),
    )
    absent = episode._ExecutionAssessment("r1", "absent", (), "high", ())
    [after] = episode._apply_lexical_order_matches(
        (absent,), completed=completed, candidates=candidates,
    )
    assert after.execution_state == "absent"
    assert after.execution_refs == ()


@pytest.mark.asyncio
async def test_030104_missing_consultation_time_anchor_degrades_to_data_gap() -> None:
    """缺乏可靠会诊时间锚（仅同步 update_time 或空）-> 绝不猜测时间，安全降级 data_gap（linkage_unresolved）。"""
    rows = {
        "consultation_record": [
            {
                "document_id": "DOC-NO-TIME",
                "record_time": None,
                "submit_time": None,
                "consultation_time": None,
                "update_time": "2026-10-10 12:00:00",
                "record_content": "心内科会诊意见：建议加用呋塞米20mg静推利尿。",
            }
        ],
        "inpat_drug_order": [],
        "inpat_nondrug_order": [],
    }
    stage1 = {
        "episodes": [
            {
                "episode_ref": "consultation_record-1",
                "member_refs": ["consultation_record-1"],
                "application_refs": [],
                "opinion_refs": ["consultation_record-1"],
                "application_state": "absent",
                "opinion_state": "clear",
                "confidence": "high",
                "recommendations": [
                    {
                        "recommendation_ref": "consultation_record-1#r1",
                        "opinion_ref": "consultation_record-1",
                        "source_quote": "建议加用呋塞米20mg静推利尿",
                        "normalized_action": "加用呋塞米20mg静推利尿",
                        "action_type": "medication",
                        "execution_scope": "in_stay",
                        "scope_quote": "",
                        "continues_current_treatment": False,
                        "has_conditional_measures": False,
                        "decline_state": "none",
                        "declined_measures": [],
                        "decline_quote": "",
                    }
                ],
            }
        ],
        "non_target_refs": [],
        "unresolved_refs": [],
    }
    state, session = _build_env(
        (RULE_04,),
        rows,
        verified_sources=("consultation_record", "inpat_drug_order", "inpat_nondrug_order"),
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_04,),
            decision_rule_ids=(RULE_04,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=_StubLLM(stage1),
        )
        assert exec_res.decisions[0].evidence_state.value == "data_gap"
        assert exec_res.decisions[0].reason_code == "linkage_unresolved"


@pytest.mark.asyncio
async def test_030104_consultation_time_fallback_and_plus_23h_order_passes() -> None:
    """record_time/submit_time 缺失但 CDM 存在 consultation_time，且 +23h 有效医嘱落实 -> compliant。"""
    rows = {
        "consultation_record": [
            {
                "document_id": "DOC-CTIME",
                "record_time": None,
                "submit_time": None,
                "consultation_time": "2026-10-10 10:00:00",
                "record_content": "心内科会诊意见：建议加用呋塞米20mg静推利尿。",
            }
        ],
        "inpat_drug_order": [
            {
                "order_id": "DRUG-1",
                "generic_name": "呋塞米注射液",
                "order_time": "2026-10-11 09:00:00",  # +23h inside [-72h, +24h]
                "order_status": "已执行",
            }
        ],
        "inpat_nondrug_order": [],
    }
    stage1 = {
        "episodes": [
            {
                "episode_ref": "consultation_record-1",
                "member_refs": ["consultation_record-1"],
                "application_refs": [],
                "opinion_refs": ["consultation_record-1"],
                "application_state": "absent",
                "opinion_state": "clear",
                "confidence": "high",
                "recommendations": [
                    {
                        "recommendation_ref": "consultation_record-1#r1",
                        "opinion_ref": "consultation_record-1",
                        "source_quote": "建议加用呋塞米20mg静推利尿",
                        "normalized_action": "加用呋塞米20mg静推利尿",
                        "action_type": "medication",
                        "execution_scope": "in_stay",
                        "scope_quote": "",
                        "continues_current_treatment": False,
                        "has_conditional_measures": False,
                        "decline_state": "none",
                        "declined_measures": [],
                        "decline_quote": "",
                    }
                ],
            }
        ],
        "non_target_refs": [],
        "unresolved_refs": [],
    }
    stage2 = {
        "executions": [
            {
                "recommendation_ref": "consultation_record-1#r1",
                "execution_record_state": "no_trace",
                "trace_refs": [],
                "execution_state": "linked_specific",
                "structured_action_refs": ["c1"],
                "execution_quotes": ["呋塞米注射液"],
                "confidence": "high",
                "recommendation_coverage_state": "no_trace",
                "coverage_confidence": "high",
                "uncovered_source_quotes": [],
            }
        ]
    }
    measure = {
        "schema_version": MEASURE_SCHEMA_VERSION,
        "generic": [],
        "measures": [
            {
                "recommendation_ref": "consultation_record-1#r1",
                "measure": "呋塞米20mg静推利尿",
                "evidence_ref": "c1",
                "quote": "呋塞米注射液",
                "executed_action": "呋塞米注射液",
                "action_relation": "matched",
                "conditional": False,
            }
        ],
    }
    state, session = _build_env(
        (RULE_04,),
        rows,
        verified_sources=("consultation_record", "inpat_drug_order", "inpat_nondrug_order"),
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_04,),
            decision_rule_ids=(RULE_04,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id="SYN-RESTORE-VIS",
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=_StubLLM(stage1, stage2, measure),
        )
        assert exec_res.decisions[0].qc_direction.value == "satisfied"


@pytest.mark.asyncio
async def test_030104_reasoned_refusal_exempts_declined_item_while_checking_remaining_item() -> None:
    """合理理由不采纳某项检查被接受，但同一次会诊的另一项建议仍逐项核查 -> 另一项未落实仍判 non_compliant。"""
    completed = (
        episode._CompletedRecommendation(
            "consultation_record-1",
            episode._Recommendation(
                "consultation_record-1#r1",
                "test",
                "完善血气分析、痰培养",
                "完善血气分析、痰培养",
                "consultation_record-1",
            ),
            episode._ObservedTime(datetime(2026, 10, 10, 10, 0), True),
        ),
    )
    candidates = (
        episode._CandidateDocument(
            "daily_course_record-1",
            "daily_course_record",
            episode._ObservedTime(datetime(2026, 10, 10, 16, 0), True),
            "患者目前无明显气紧及发绀，暂不考虑血气分析。",
        ),
    )
    _, allowed = episode._execution_prompt(completed=completed, candidates=candidates)
    aliases = episode._prompt_alias_by_ref(candidates, allowed)
    client = _StubLLM({
        "schema_version": MEASURE_SCHEMA_VERSION,
        "generic": [],
        "measures": [
            {
                "recommendation_ref": "consultation_record-1#r1",
                "measure": "血气分析",
                "evidence_ref": aliases["daily_course_record-1"],
                "quote": "患者目前无明显气紧及发绀，暂不考虑血气分析",
                "executed_action": "血气分析",
                "action_relation": "reasoned_non_execution",
                "non_execution_reason": "患者目前无明显气紧及发绀",
                "conditional": False,
            },
            {
                "recommendation_ref": "consultation_record-1#r1",
                "measure": "痰培养",
                "evidence_ref": "",
                "quote": "",
                "executed_action": "",
                "action_relation": "not_found",
                "conditional": False,
            },
        ],
    })
    outcome = await check_consultation_measures(
        completed=completed,
        candidates=candidates,
        allowed_refs=allowed,
        alias_by_ref=aliases,
        llm_client=client,
    )
    assert outcome.state == "ready"
    assert outcome.missing_measures == {"consultation_record-1#r1": ("痰培养",)}


def test_030104_renderer_uses_updated_minus_3d_to_plus_24h_window_wording() -> None:
    facts = {
        "verification_kind": "consultation_execution_quality_check",
        "completed_opinion_episode_count": 1,
        "recommendation_count": 1,
        "specific_execution_count": 0,
        "generic_execution_count": 0,
        "missing_execution_count": 1,
        "relation_state": "execution_missing_or_generic",
        "recommendation_evidence": [
            {
                "episode_index": 1,
                "recommendation_index": 1,
                "recommendation_text": "加用呋塞米20mg静推",
                "execution_state": "missing",
                "opinion_time": "2026-10-10 10:00:00",
                "window_start_date": "2026-10-07",
                "opinion_evidence": [],
                "execution_evidence": [],
            }
        ],
    }
    rendered = customer_finding_from_controlled_facts(
        rule_id=RULE_04, facts=facts, status="non_compliant",
    )
    assert "会诊前3天至会诊后24小时内" in rendered
    assert "次日起开立的不算" not in rendered


# ===========================================================================
# 3. 03-01-04 vs 03-01-05 四象限独立性 + 同事件同措施单次扣分 + 严禁误合并
# ===========================================================================


def _scored_item(
    rule_id: str,
    status: str,
    *,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "status": status,
        "result_status": status,
        "is_compliant": True if status == "compliant" else False if status == "non_compliant" else None,
        "is_confirmed_issue": status == "non_compliant",
        "reason_code": "requirement_violated" if status == "non_compliant" else "requirement_satisfied",
        **({"customer_display_facts": facts} if facts is not None else {}),
    }


def test_030104_vs_030105_four_quadrants_and_exact_single_deduction_overlap() -> None:
    """四象限完整验证 + 同住院同会诊同建议/措施重叠仅扣一次分 + finalizer 校验通过。"""
    doc = {"document_id": "DOC-C1", "record_time": "2026-10-10 10:00:00", "text": "心内科会诊意见：建议加用呋塞米20mg静推利尿。"}
    event_tok = consultation_event_dedup_token(doc)
    slot_04 = build_consultation_defect_dedup_key(event_token=event_tok, measure_text="建议加用呋塞米20mg静推利尿")
    slot_05 = build_consultation_defect_dedup_key(event_token=event_tok, measure_text="加用呋塞米20mg静推利尿")
    assert slot_04 and slot_04 == slot_05

    std = _scoring_standard()

    # 象限 1：医嘱已落实 + 仅写“遵嘱执行” -> 03-01-04 合规，03-01-05 不合规（仅扣 03-01-05 的 2.0 分）
    q1 = score_result(
        [
            _scored_item(RULE_04, "compliant"),
            _scored_item(RULE_05, "non_compliant", facts={"dedup_event_keys": [slot_05]}),
        ],
        std,
        included_rule_ids=[RULE_04, RULE_05],
    )
    assert q1["score"] == 98.0
    assert [d["rule_id"] for d in q1["deductions"]] == [RULE_05]
    assert q1["suppressed_deductions"] == []

    # 象限 2：书面有明确处置计划 + 实际未落实 -> 03-01-04 不合规，03-01-05 合规（仅扣 03-01-04 的 4.0 分）
    q2 = score_result(
        [
            _scored_item(RULE_04, "non_compliant", facts={"dedup_event_keys": [slot_04]}),
            _scored_item(RULE_05, "compliant"),
        ],
        std,
        included_rule_ids=[RULE_04, RULE_05],
    )
    assert q2["score"] == 96.0
    assert [d["rule_id"] for d in q2["deductions"]] == [RULE_04]
    assert q2["suppressed_deductions"] == []

    # 象限 3：既未落实也未明确书面处置（同住院 + 同会诊 + 同建议）-> 各自独立展示，扣分仅扣一次（主责 03-01-04 扣 4.0，03-01-05 免重复扣分）
    facts_04 = {
        "verification_kind": "consultation_execution_quality_check",
        "completed_opinion_episode_count": 1,
        "recommendation_count": 1,
        "specific_execution_count": 0,
        "generic_execution_count": 0,
        "missing_execution_count": 1,
        "relation_state": "execution_missing_or_generic",
        "dedup_group_key": "consultation_recommendation_disposition",
        "dedup_event_key": slot_04,
        "dedup_event_keys": [slot_04],
    }
    facts_05 = {
        "failure_kind": "consultation_disposition_unspecific",
        "unspecific_document_count": 1,
        "dedup_group_key": "consultation_recommendation_disposition",
        "linked_primary_rule_id": RULE_04,
        "dedup_event_key": slot_05,
        "dedup_event_keys": [slot_05],
    }
    # finalizer 均放行联动防重字段
    assert validate_luxian_0609_published_customer_display_facts(
        rule_id=RULE_04, raw=facts_04, status="non_compliant", reason_code="requirement_violated",
    )["dedup_event_keys"] == [slot_04]
    assert validate_luxian_0609_published_customer_display_facts(
        rule_id=RULE_05, raw=facts_05, status="non_compliant", reason_code="requirement_violated",
    )["dedup_event_keys"] == [slot_05]

    q3_items = [
        _scored_item(RULE_04, "non_compliant", facts=facts_04),
        _scored_item(RULE_05, "non_compliant", facts=facts_05),
    ]
    q3 = score_result(q3_items, std, included_rule_ids=[RULE_04, RULE_05])
    assert q3["score"] == 96.0
    assert [d["rule_id"] for d in q3["deductions"]] == [RULE_04]
    assert [s["rule_id"] for s in q3["suppressed_deductions"]] == [RULE_05]
    # 顺序无关
    assert score_result(list(reversed(q3_items)), std, included_rule_ids=[RULE_04, RULE_05]) == q3

    # 象限 4：均落实且有具体书面处置 -> 均合规，不扣分
    q4 = score_result(
        [_scored_item(RULE_04, "compliant"), _scored_item(RULE_05, "compliant")],
        std,
        included_rule_ids=[RULE_04, RULE_05],
    )
    assert q4["score"] == 100.0
    assert q4["deductions"] == []


def test_030104_vs_030105_multi_defect_and_distinct_events_never_falsely_merge() -> None:
    """不同会诊、同会诊不同建议、部分重叠含独立缺陷、缺失事件键四类边界均绝不误合并。"""
    std = _scoring_standard()
    tok_c1 = consultation_event_dedup_token({"document_id": "DOC-C1"})
    tok_c2 = consultation_event_dedup_token({"document_id": "DOC-C2"})
    slot_c1_a = build_consultation_defect_dedup_key(event_token=tok_c1, measure_text="呋塞米20mg静推")
    slot_c1_b = build_consultation_defect_dedup_key(event_token=tok_c1, measure_text="心脏彩超检查")
    slot_c2_a = build_consultation_defect_dedup_key(event_token=tok_c2, measure_text="呋塞米20mg静推")

    # 1. 不同会诊事件 -> 不合并，共扣 4 + 2 = 6 分
    diff_consult = score_result(
        [
            _scored_item(RULE_04, "non_compliant", facts={"dedup_event_keys": [slot_c1_a]}),
            _scored_item(RULE_05, "non_compliant", facts={"dedup_event_keys": [slot_c2_a]}),
        ],
        std,
        included_rule_ids=[RULE_04, RULE_05],
    )
    assert diff_consult["score"] == 94.0
    assert {d["rule_id"] for d in diff_consult["deductions"]} == {RULE_04, RULE_05}
    assert diff_consult["suppressed_deductions"] == []

    # 2. 同一次会诊、不同建议/措施 -> 不合并，共扣 4 + 2 = 6 分
    diff_measure = score_result(
        [
            _scored_item(RULE_04, "non_compliant", facts={"dedup_event_keys": [slot_c1_a]}),
            _scored_item(RULE_05, "non_compliant", facts={"dedup_event_keys": [slot_c1_b]}),
        ],
        std,
        included_rule_ids=[RULE_04, RULE_05],
    )
    assert diff_measure["score"] == 94.0
    assert {d["rule_id"] for d in diff_measure["deductions"]} == {RULE_04, RULE_05}
    assert diff_measure["suppressed_deductions"] == []

    # 3. 部分重叠：03-01-04 仅缺 A，03-01-05 同时缺 A 与 B -> A 重叠免扣，但 B 为独立缺陷，03-01-05 必须保留扣分！
    partial_items = [
        _scored_item(RULE_04, "non_compliant", facts={"dedup_event_keys": [slot_c1_a]}),
        _scored_item(RULE_05, "non_compliant", facts={"dedup_event_keys": [slot_c1_a, slot_c1_b]}),
    ]
    partial = score_result(partial_items, std, included_rule_ids=[RULE_04, RULE_05])
    assert partial["score"] == 94.0
    assert {d["rule_id"] for d in partial["deductions"]} == {RULE_04, RULE_05}
    assert len(partial["suppressed_deductions"]) == 1
    assert partial["suppressed_deductions"][0]["event_key"] == slot_c1_a
    # resolve_item_dedup_note 绝不把含独立缺陷 B 的整条 03-01-05 标为完全免扣
    ev_res = resolve_event_level_deduplication(partial_items)
    supp_note, _ = resolve_item_dedup_note(partial_items[1], ev_res)
    assert supp_note == ""

    # 4. 缺可靠槽位键 -> 绝不静默合并，均保留扣分并标 event_identity_unproven
    unproven = score_result(
        [
            _scored_item(RULE_04, "non_compliant", facts={}),
            _scored_item(RULE_05, "non_compliant", facts={}),
        ],
        std,
        included_rule_ids=[RULE_04, RULE_05],
    )
    assert unproven["score"] == 94.0
    assert {d["rule_id"] for d in unproven["deductions"]} == {RULE_04, RULE_05}
    assert RULE_05 in unproven["dedup_evidence_notes"]
    assert unproven["dedup_evidence_notes"][RULE_05]["dedup_evidence_status"] == "event_identity_unproven"


@pytest.mark.asyncio
async def test_typed_04_and_05_mixed_declined_and_missing_emit_identical_single_dedup_slot() -> None:
    """带 typed snapshot (src_... 引用) 且含“1项合理不采纳 + 1项未落实/未具体书写”时：
    - 03-01-04 仅对真正未落实的建议产出 1 个去重槽位键（合理不采纳项不得计入缺项）；
    - 03-01-05 通过内部 ref / document_index 产出与 03-01-04 完全一致的 1 个槽位键；
    - score_result 合并重叠缺陷仅扣一次主规则分（4.0）。
    """
    rows = {
        "consultation_record": [
            {
                "document_id": "CON-MIX-1",
                "document_title": "请会诊执行记录",
                "record_time": "2026-10-04 10:00:00",
                "record_content": (
                    "心内科会诊意见：1. 建议加用阿托伐他汀钙片；2. 建议复查血清电解质。"
                    "申请科室反馈：因患者肝功能ALT明显升高，暂不采纳加用阿托伐他汀钙片。"
                ),
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-REQ-MIX",
                "order_name": "请心内科普通会诊",
                "order_type": "会诊",
                "order_status": "已执行",
                "prescribed_datetime": "2026-10-04 08:30:00",
            }
        ],
        "inpat_drug_order": [],
        "daily_course_record": [
            {
                "document_id": "DC-MIX-1",
                "document_title": "日常病程记录",
                "record_time": "2026-10-04 17:00:00",
                "record_content": "因患者肝功能ALT明显升高，暂不采纳加用阿托伐他汀钙片。",
            }
        ],
    }
    _state, session = _build_env(
        (RULE_04, RULE_05),
        rows,
        verified_sources=(
            "consultation_record",
            "inpat_drug_order",
            "inpat_nondrug_order",
            "daily_course_record",
            "senior_course_record",
            "discharge_record",
        ),
    )

    class _MixedStubLLM:
        def supports_strict_json_schema(self) -> bool:
            return False

        async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
            if f"{consult_rec.SCHEMA_VERSION}-opinions" in prompt:
                payload = {
                    "schema_version": f"{consult_rec.SCHEMA_VERSION}-opinions",
                    "documents": [
                        {
                            "ref": "consultation_record-1",
                            "scope": "ordinary",
                            "suggestion_state": "present",
                            "opinion_quotes": ["建议加用阿托伐他汀钙片；2. 建议复查血清电解质。"],
                            "feedback_quotes": ["因患者肝功能ALT明显升高，暂不采纳加用阿托伐他汀钙片。"],
                        }
                    ],
                }
            elif consult_rec.FOLLOWUP_REFUSAL_SCHEMA_VERSION in prompt:
                payload = {
                    "schema_version": consult_rec.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
                    "items": [
                        {
                            "ref": "consultation_record-1",
                            "action_index": 1,
                            "resolution": "unresolved",
                            "consultation_comm_quote": "",
                            "followup_ref": "",
                            "refusal_quote": "",
                        }
                    ],
                }
            elif consult_rec.SCHEMA_VERSION in prompt:
                payload = {
                    "schema_version": consult_rec.SCHEMA_VERSION,
                    "documents": [
                        {
                            "ref": "consultation_record-1",
                            "medications": [
                                {
                                    "action_quote": "建议加用阿托伐他汀钙片",
                                    "feedback_quote": "因患者肝功能ALT明显升高，暂不采纳加用阿托伐他汀钙片。",
                                    "feedback_kind": "declined",
                                    "referent_quote": "",
                                }
                            ],
                            "examinations": [
                                {
                                    "action_quote": "建议复查血清电解质",
                                    "feedback_quote": "",
                                    "feedback_kind": "missing",
                                    "referent_quote": "",
                                    "gap_reason": "未说明是否安排复查血清电解质",
                                }
                            ],
                            "therapies": [],
                            "other_actions": [],
                        }
                    ],
                }
            elif "lx0609-consultation-measure-check-v5" in prompt:
                import re as _re
                m_alias = _re.search(r'"(c\d+)"[^}]*因患者肝功能ALT明显升高', prompt)
                ev_alias = m_alias.group(1) if m_alias else "c1"
                payload = {
                    "schema_version": MEASURE_SCHEMA_VERSION,
                    "measures": [
                        {
                            "recommendation_ref": "consultation_record-1#r1",
                            "measure": "加用阿托伐他汀钙片",
                            "evidence_ref": ev_alias,
                            "quote": "因患者肝功能ALT明显升高，暂不采纳加用阿托伐他汀钙片",
                            "executed_action": "加用阿托伐他汀钙片",
                            "action_relation": "reasoned_non_execution",
                            "non_execution_reason": "肝功能ALT明显升高",
                            "conditional": False,
                        },
                        {
                            "recommendation_ref": "consultation_record-1#r2",
                            "measure": "复查血清电解质",
                            "evidence_ref": "",
                            "quote": "",
                            "executed_action": "",
                            "action_relation": "not_found",
                            "conditional": False,
                        },
                    ],
                    "generic": [],
                }
            elif "episodes" in prompt and "application_state" in prompt:
                payload = {
                    "episodes": [
                        {
                            "episode_ref": "consultation_record-1",
                            "member_refs": ["consultation_record-1"],
                            "application_refs": ["consultation_record-1"],
                            "opinion_refs": ["consultation_record-1"],
                            "application_state": "clear",
                            "opinion_state": "clear",
                            "confidence": "high",
                            "recommendations": [
                                {
                                    "recommendation_ref": "consultation_record-1#r1",
                                    "opinion_ref": "consultation_record-1",
                                    "source_quote": "建议加用阿托伐他汀钙片",
                                    "normalized_action": "加用阿托伐他汀钙片",
                                    "action_type": "medication",
                                },
                                {
                                    "recommendation_ref": "consultation_record-1#r2",
                                    "opinion_ref": "consultation_record-1",
                                    "source_quote": "建议复查血清电解质",
                                    "normalized_action": "复查血清电解质",
                                    "action_type": "test",
                                },
                            ],
                        }
                    ],
                    "non_target_refs": [],
                    "unresolved_refs": [],
                }
            else:
                payload = {
                    "executions": [
                        {
                            "recommendation_ref": "consultation_record-1#r1",
                            "execution_state": "absent",
                            "execution_record_state": "no_trace",
                            "execution_refs": [],
                            "trace_refs": [],
                            "structured_action_refs": [],
                            "execution_quotes": [],
                            "confidence": "high",
                        },
                        {
                            "recommendation_ref": "consultation_record-1#r2",
                            "execution_state": "absent",
                            "execution_record_state": "no_trace",
                            "execution_refs": [],
                            "trace_refs": [],
                            "structured_action_refs": [],
                            "execution_quotes": [],
                            "confidence": "high",
                        },
                    ]
                }
            return {
                "content": json.dumps(payload, ensure_ascii=False),
                "usage": {"prompt_tokens": 50, "completion_tokens": 30, "total_tokens": 80},
            }

    res = await episode.execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=(RULE_04, RULE_05),
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-RESTORE-VIS",
        source_schema="cdm",
        llm_client=_MixedStubLLM(),
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=(RULE_04, RULE_05),
    )
    facts_by_rule = dict(res.customer_display_facts)
    keys_04 = facts_by_rule[RULE_04].get("dedup_event_keys") or []
    keys_05 = facts_by_rule[RULE_05].get("dedup_event_keys") or []
    assert len(keys_04) == 1
    assert keys_04 == keys_05

    scored = score_result(
        [
            _scored_item(RULE_04, "non_compliant", facts=dict(facts_by_rule[RULE_04])),
            _scored_item(RULE_05, "non_compliant", facts=dict(facts_by_rule[RULE_05])),
        ],
        _scoring_standard(),
        included_rule_ids=[RULE_04, RULE_05],
    )
    assert scored["score"] == 96.0
    assert [d["rule_id"] for d in scored["deductions"]] == [RULE_04]
    assert len(scored["suppressed_deductions"]) == 1
    assert scored["suppressed_deductions"][0]["rule_id"] == RULE_05


# ===========================================================================
# 5. Red-Team P1/P2 回归防线：部分重叠防误免扣、document_index 不错位、无 ID 哈希一致、在院缺时间 fail-closed
# ===========================================================================


def test_030105_partial_overlap_with_unmapped_missing_feedback_doc_never_falsely_suppresses_030105() -> None:
    """Red-Team P1-1a：03-01-05 有 2 份缺陷文书，文书1与 03-01-04 重叠，文书2为 missing_feedback 且无
    unspecific_suggestions。03-01-05 必须补发非冲突哨兵槽位键，确保文书1重叠被识别但不把 03-01-05
    整条吞进 fully_suppressed_rules（文书2独立缺陷仍须扣分），且通过 canonical_result_finalizer 校验。
    """
    from app.services.luxian_0609.canonical_result_finalizer import (
        _extract_safe_dedup_linkage_facts,
    )
    from app.services.luxian_0609.consultation_disposition_record import (
        DispositionRecordOutcome,
    )
    from app.services.scoring_service import resolve_event_level_deduplication

    row1 = {
        "document_id": "CON-PARTIAL-1",
        "document_title": "呼吸科会诊记录",
        "record_time": "2026-10-04 10:00:00",
        "record_content": "呼吸科会诊意见：建议完善胸部CT。",
    }
    row2 = {
        "document_id": "CON-PARTIAL-2",
        "document_title": "心内科会诊记录",
        "record_time": "2026-10-05 14:00:00",
        "record_content": "心内科会诊意见：建议调整抗心律失常方案，无申请科室反馈。",
    }
    documents = episode._documents([row1, row2])
    rows_by_doc_ref = {"consultation_record-1": row1, "consultation_record-2": row2}

    outcome = DispositionRecordOutcome(
        status="non_compliant",
        reason="requirement_violated",
        fact_refs=("consultation_record-1", "consultation_record-2"),
        document_issues=(
            {
                "ref": "consultation_record-1",
                "issue_kind": "generic_feedback",
                "unspecific_suggestions": ("完善胸部CT",),
            },
            {
                "ref": "consultation_record-2",
                "issue_kind": "missing_feedback",
                "unspecific_suggestions": (),
            },
        ),
    )
    keys_05 = episode._consultation_024_dedup_event_keys(
        outcome=outcome,
        documents=documents,
        rows_by_doc_ref=rows_by_doc_ref,
        internal_defect_refs=("consultation_record-1", "consultation_record-2"),
        raw_document_issues=outcome.document_issues,
    )
    tok1 = consultation_event_dedup_token(row1)
    tok2 = consultation_event_dedup_token(row2)
    overlap_slot = build_consultation_defect_dedup_key(
        event_token=tok1, measure_text="完善胸部CT",
    )
    assert overlap_slot in keys_05
    assert any(k == f"consult:{tok2}:disposition_only_2" for k in keys_05)

    # 校验哨兵槽位键通过 canonical_result_finalizer 白名单
    _remaining, safe_linkage = _extract_safe_dedup_linkage_facts(
        {
            "dedup_group_key": "consultation_recommendation_disposition",
            "linked_primary_rule_id": RULE_04,
            "dedup_event_keys": list(keys_05),
        }
    )
    assert safe_linkage["dedup_event_keys"] == list(keys_05)

    # 03-01-04 仅覆盖文书1的 overlap_slot：文书1槽位被免扣，但 03-01-05 不得进入 fully_suppressed_rules
    item_04 = _scored_item(
        RULE_04,
        "non_compliant",
        facts={
            "dedup_group_key": "consultation_recommendation_disposition",
            "dedup_event_keys": [overlap_slot],
            "dedup_event_key": overlap_slot,
        },
    )
    item_05 = _scored_item(
        RULE_05,
        "non_compliant",
        facts={
            "dedup_group_key": "consultation_recommendation_disposition",
            "linked_primary_rule_id": RULE_04,
            "dedup_event_keys": list(keys_05),
        },
    )
    event_dedup = resolve_event_level_deduplication([item_04, item_05])
    assert (RULE_05, overlap_slot) in event_dedup["suppressed_events"]
    assert RULE_05 not in event_dedup["fully_suppressed_rules"]

    scored = score_result(
        [item_04, item_05],
        _scoring_standard(),
        included_rule_ids=[RULE_04, RULE_05],
    )
    assert scored["score"] == 94.0
    assert {d["rule_id"] for d in scored["deductions"]} == {RULE_04, RULE_05}
    assert len(scored["suppressed_deductions"]) == 1
    assert scored["suppressed_deductions"][0]["rule_id"] == RULE_05
    assert scored["suppressed_deductions"][0]["event_key"] == overlap_slot


def test_030105_with_earlier_compliant_doc_hashes_defective_doc_not_compliant_doc() -> None:
    """Red-Team P1-1b：病历中有 [doc1_compliant, doc2_defective] 且 doc2 有超过 4 条未具体建议时：
    - 必须用 doc2_defective 的真实 event_token（绝不因 document_index=1 错哈希到 doc1_compliant）；
    - 必须覆盖全部 5 条未截断建议（绝不被展示层 [:4] 截断）。
    """
    from app.services.luxian_0609.consultation_disposition_record import (
        DispositionRecordOutcome,
    )

    row_compliant = {
        "document_id": "CON-COMPLIANT-1",
        "document_title": "感染科会诊记录",
        "record_time": "2026-10-03 09:00:00",
        "record_content": "感染科会诊意见：维持原抗感染治疗。申请科室已详细记录调整方案。",
    }
    row_defective = {
        "document_id": "CON-DEFECT-2",
        "document_title": "心内科会诊记录",
        "record_time": "2026-10-05 11:00:00",
        "record_content": "心内科会诊意见：1.完善心脏彩超；2.复查肌钙蛋白；3.加用美托洛尔；4.复查心电图；5.监测血压。",
    }
    documents = episode._documents([row_compliant, row_defective])
    rows_by_doc_ref = {
        "consultation_record-1": row_compliant,
        "consultation_record-2": row_defective,
    }
    five_suggestions = (
        "完善心脏彩超",
        "复查肌钙蛋白",
        "加用美托洛尔",
        "复查心电图",
        "监测血压",
    )
    outcome = DispositionRecordOutcome(
        status="non_compliant",
        reason="requirement_violated",
        fact_refs=("consultation_record-2",),
        document_issues=(
            {
                "ref": "consultation_record-2",
                "issue_kind": "generic_feedback",
                "unspecific_suggestions": five_suggestions,
            },
        ),
    )
    keys_05 = episode._consultation_024_dedup_event_keys(
        outcome=outcome,
        documents=documents,
        rows_by_doc_ref=rows_by_doc_ref,
        internal_defect_refs=("consultation_record-2",),
        raw_document_issues=outcome.document_issues,
    )

    tok_compliant = consultation_event_dedup_token(row_compliant)
    tok_defective = consultation_event_dedup_token(row_defective)
    assert tok_compliant != tok_defective
    assert len(keys_05) == 5
    assert all(tok_defective in k for k in keys_05)
    assert all(tok_compliant not in k for k in keys_05)
    expected_fifth = build_consultation_defect_dedup_key(
        event_token=tok_defective, measure_text="监测血压",
    )
    assert expected_fifth in keys_05


def test_consultation_event_dedup_token_matches_between_projected_doc_and_raw_row_without_ids() -> None:
    """Red-Team P2-2：缺少 consultation_id/application_id/document_id 且存在 document_title 时，
    03-01-04 侧的 _documents 投影（text=title；body）与 03-01-05 侧原始行（record_content=body）
    必须算出完全一致的事件哈希。
    """
    raw_row = {
        "document_title": "请会诊执行记录",
        "record_time": "2026-10-04 10:00:00",
        "record_content": "心内科会诊意见：建议复查血清电解质。",
    }
    projected_doc = episode._documents([raw_row])[0]
    assert projected_doc["text"].startswith("请会诊执行记录；")
    tok_from_doc = consultation_event_dedup_token(projected_doc)
    tok_from_row = consultation_event_dedup_token(raw_row)
    assert tok_from_doc != ""
    assert tok_from_doc == tok_from_row


@pytest.mark.asyncio
async def test_030101_active_inhospital_executed_order_with_missing_anchor_time_is_data_gap_not_non_compliant() -> None:
    """Red-Team P1-2：在院患者（无出院记录）存在已执行会诊医嘱但缺少 carried_datetime/start_time/order_time，
    不得误判为已到期 non_compliant，必须 fail-closed 返回 data_gap（linkage_unresolved）。
    """
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "discharge_record": [],
        "inpat_nondrug_order": [
            {
                "order_id": "ORD-NOTIME-1",
                "order_name": "请呼吸科会诊",
                "order_type": "会诊",
                "order_status": "已执行",
                # 缺失 carried_datetime / start_time / order_time / prescribed_datetime
            }
        ],
        "consultation_record": [],
    }
    _state, session = _build_env(
        (RULE_01,),
        rows,
        verified_sources=("inpat_nondrug_order", "consultation_record"),
        visit_id="SYN-ACTIVE-NOTIME",
        horizon_date="2026-10-06",
        discharge_datetime=None,
    )
    res = await episode.execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=(RULE_01,),
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-ACTIVE-NOTIME",
        source_schema="cdm",
        llm_client=_StubLLM(),
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=(RULE_01,),
    )
    decision = res.decisions[0]
    assert decision.qc_direction.value == "unknown"
    assert decision.reason_code == "linkage_unresolved"
    facts = dict(res.customer_display_facts)[RULE_01]
    assert facts["verification_kind"] == "consultation_order_execution_record_check"
    assert facts["missing_order_count"] == 0
    assert facts["unresolved_order_count"] == 1
    assert facts["relation_state"] == "association_unresolved"

    # 对照：已出院患者（discharge_time 已发生）即使医嘱时间字段缺失，仍正常判到期并检出缺失
    discharged_rows = {
        **rows,
        "discharge_record": [{"discharge_datetime": "2026-10-05 10:00:00"}],
    }
    _state2, session2 = _build_env(
        (RULE_01,),
        discharged_rows,
        verified_sources=("inpat_nondrug_order", "consultation_record"),
        visit_id="SYN-DISCH-NOTIME",
        horizon_date="2026-10-06",
        discharge_datetime="2026-10-05 10:00:00",
    )
    res2 = await episode.execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=(RULE_01,),
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-DISCH-NOTIME",
        source_schema="cdm",
        llm_client=_StubLLM(),
        evidence_materials=session2.materials,
        evidence_snapshot=session2.snapshot,
        decision_rule_ids=(RULE_01,),
    )
    assert res2.decisions[0].qc_direction.value == "defect"
    assert res2.decisions[0].reason_code == "required_document_missing"
