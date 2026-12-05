"""泸县 0609 资料待核实专项：正反合成对照与最终客户结果可解释性回归测试。"""

from __future__ import annotations

import json
import pytest

from app.services import case_material_snapshot as material
from app.services.automatic_material_scope import describe_source
from app.services.custom_qc_workspace_service import project_customer_safe_result_item
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
    luxian_0609_customer_result_contract_holds,
)
from app.services.luxian_0609.course_quality.rule_007 import (
    evaluate_rule_007_typed,
    rule_007_customer_display_facts,
)
from app.services.luxian_0609.course_quality.rules_008_009 import _rule_008_009_decision
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.evidence_material import build_material_document_refs
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY,
    CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY,
    EVALUATION_HORIZON_SOURCE_KEY,
    SourceEvidenceQueryError,
    SourceEvidenceUnavailable,
)


def _auto_sources(rows: dict, *, complete_sources: tuple[str, ...] = ()) -> dict:
    sources = {
        key: describe_source((), value)
        for key, value in rows.items()
        if "." not in key
    }
    for key in complete_sources:
        sources.setdefault(key, describe_source((), []))
        sources[key].update(
            status="available" if rows.get(key) else "empty",
            coverage="complete",
            can_judge_clinical_absence=True,
        )
    return {
        "automatic_material": {
            "protocol": "cdm-auto-v1",
            "sources": sources,
            "publication": {"status": "metadata_permission_unconfirmed"},
        }
    }


def _make_reader(
    rows: dict,
    *,
    horizon: dict | None = None,
    failures: dict | None = None,
    truncated_sources: frozenset[str] = frozenset(),
):
    failures = failures or {}

    def reader(**kwargs):
        source_key = kwargs["source_key"]
        if source_key in failures:
            raise failures[source_key]
        if source_key == EVALUATION_HORIZON_SOURCE_KEY and horizon is not None:
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=[horizon],
                truncated=False,
                limit_rows=50,
            )
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows.get(source_key, []),
            truncated=source_key in truncated_sources,
            limit_rows=50,
        )

    return reader


class _MockApprovalLLM:
    def __init__(self, *, opinion: str, role: str = "senior", passage_id: str | None = None):
        self.opinion = opinion
        self.role = role
        self.passage_id = passage_id if passage_id is not None else ("doc_01:1" if opinion != "unknown" else "")
        self.call_count = 0
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **kwargs):
        self.call_count += 1
        self.prompts.append(prompt)
        payload = {
            "schema_version": "lx0609_discharge_approval_passages_v1",
            "items": [
                {
                    "local_doc_id": "doc_01",
                    "role": self.role,
                    "opinion": self.opinion,
                    "passage_id": self.passage_id,
                }
            ],
        }
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps(payload, ensure_ascii=False)},
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
        }


# ---------------------------------------------------------------------------
# Item 2: 02-01-03 稳定患者病程间隔（①可信稳定组达标 / ②适用性未知 / ③病危病重不适用）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case_kind", "nondrug_rows", "nondrug_complete", "unstable_present", "expected_status", "expected_reason"),
    [
        ("trusted_empty_nondrug", [], True, False, "compliant", "requirement_within_threshold"),
        ("trusted_ordinary_nondrug", [{"order_id": "O1", "order_name": "二级护理"}], True, False, "compliant", "requirement_within_threshold"),
        ("unknown_empty_nondrug", [], False, False, "data_gap", "source_readiness_unproven"),
        ("unknown_ordinary_nondrug", [{"order_id": "O1", "order_name": "二级护理"}], False, False, "data_gap", "source_readiness_unproven"),
        ("explicit_unstable_order", [{"order_id": "O2", "order_name": "病重"}], False, True, "not_applicable", "eligibility_not_met"),
    ],
    ids=(
        "trusted_empty_nondrug_compliant",
        "trusted_ordinary_nondrug_compliant",
        "unknown_empty_nondrug_applicability_gap",
        "unknown_ordinary_nondrug_applicability_gap",
        "explicit_unstable_order_not_applicable",
    ),
)
def test_item2_020103_stable_applicability_three_way_control(
    case_kind, nondrug_rows, nondrug_complete, unstable_present, expected_status, expected_reason
):
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-07-15 08:00:00"}],
        "admission_record": [],
        "daily_course_record": [
            {
                "document_id": "ROUND-1",
                "document_title": "查房记录",
                "record_time": "2026-07-17 08:00:00",
                "record_content": "今日查房：患者病情平稳。",
            }
        ],
        "senior_course_record": [],
        "inpat_nondrug_order": nondrug_rows,
        CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: ([{"present": True}] if unstable_present else []),
    }
    complete = ("inpat_nondrug_order",) if nondrug_complete else ()
    horizon = {"horizon_date": "2026-07-18", "horizon_datetime": "2026-07-18 08:00:00", "basis": "discharge_datetime"}
    with material.activate(_auto_sources(rows, complete_sources=complete)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-02-01-03",),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-07-18T08:00:00+08:00",
            evaluation_as_of_date="2026-07-18",
            row_reader=_make_reader(rows, horizon=horizon),
        )
        decision = evaluate_rule_007_typed(snapshot=session.snapshot, materials=session.materials)
        raw_facts = rule_007_customer_display_facts(materials=session.materials, decision=decision)
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=("LX0609-02-01-03",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert final["status"] == expected_status
    assert final["reason_code"] == expected_reason
    assert luxian_0609_customer_result_contract_holds(final)
    if expected_status == "compliant":
        assert final.get("customer_evidence")
        assert set(decision.fact_refs).issuperset(
            set(build_material_document_refs("daily_course_record", rows["daily_course_record"]))
        )
    elif expected_status == "data_gap":
        assert final["data_gap_details"]["reason_label"] == "稳定组适用性待核实"
        assert "适用病情稳定患者" in final["customer_message"]
        assert final["data_gap_details"]["coverage_confirmed"] is False


@pytest.mark.unit
@pytest.mark.parametrize(
    ("unavailable", "expected_reason"),
    [(False, "source_readiness_unproven"), (True, "source_unavailable")],
    ids=("readable_coverage_unproven", "genuinely_unavailable"),
)
def test_item2_020103_distinguishes_unproven_course_coverage_from_source_unavailable(
    unavailable, expected_reason
):
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-07-10 08:00:00"}],
        "admission_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
        "inpat_nondrug_order": [],
        CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
    }
    failures = {"daily_course_record": SourceEvidenceUnavailable()} if unavailable else {}
    horizon = {"horizon_date": "2026-07-18", "horizon_datetime": "2026-07-18 08:00:00", "basis": "discharge_datetime"}
    with material.activate(_auto_sources(rows, complete_sources=("inpat_nondrug_order",))):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-02-01-03",),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-07-18T08:00:00+08:00",
            evaluation_as_of_date="2026-07-18",
            row_reader=_make_reader(rows, horizon=horizon, failures=failures),
        )
        decision = evaluate_rule_007_typed(snapshot=session.snapshot, materials=session.materials)
        raw_facts = rule_007_customer_display_facts(materials=session.materials, decision=decision)
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=("LX0609-02-01-03",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert final["status"] == "data_gap"
    assert final["reason_code"] == expected_reason


# ---------------------------------------------------------------------------
# Item 3: 02-01-01 / 02-01-02 首次上级医师查房（正向组合稳定 + 覆盖未知不再误报不可用）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rule_id", "title"),
    [
        ("LX0609-02-01-01", "主治医师首次查房记录"),
        ("LX0609-02-01-02", "副主任医师首次查房记录"),
    ],
)
@pytest.mark.parametrize("anchor_source", ("inpat_registration", "admission_record"))
@pytest.mark.parametrize("round_source", ("senior_course_record", "daily_course_record"))
def test_item3_first_round_positive_combinations_stay_compliant(
    rule_id, title, anchor_source, round_source
):
    rows = {
        "inpat_registration": [],
        "admission_record": [],
        "discharge_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    rows[anchor_source] = [{"document_id": "ANCHOR-1", "admission_datetime": "2026-07-15 08:00:00"}]
    rows[round_source] = [
        {
            "document_id": "ROUND-1",
            "document_title": title,
            "record_time": "2026-07-16 08:00:00",
            "record_content": "今日查房：诊疗方案明确。",
        }
    ]
    with material.activate(_auto_sources(rows)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-07-18T08:00:00+08:00",
            evaluation_as_of_date="2026-07-18",
            row_reader=_make_reader(rows),
        )
        execution = execute_luxian_0609_native_basic_timeliness(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(rule_id),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert final["status"] == "compliant"
    assert final["reason_code"] == "requirement_within_threshold"
    assert set(execution.decisions[0].fact_refs).issuperset(
        set(build_material_document_refs(round_source, rows[round_source]))
    )
    assert luxian_0609_customer_result_contract_holds(final)


@pytest.mark.unit
@pytest.mark.parametrize("rule_id", ("LX0609-02-01-01", "LX0609-02-01-02"))
@pytest.mark.parametrize(
    ("failure", "expected_status", "expected_reason"),
    [
        (None, "data_gap", "source_readiness_unproven"),
        (SourceEvidenceUnavailable(), "data_gap", "source_unavailable"),
        (SourceEvidenceQueryError(), "technical_error", "source_query_error"),
    ],
    ids=("readable_coverage_unproven", "source_unavailable", "source_query_error"),
)
def test_item3_first_round_distinguishes_unproven_coverage_from_read_failures(
    rule_id, failure, expected_status, expected_reason
):
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-07-10 08:00:00"}],
        "admission_record": [],
        "discharge_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    failures = {"daily_course_record": failure} if failure is not None else {}
    with material.activate(_auto_sources(rows)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-07-20T08:00:00+08:00",
            evaluation_as_of_date="2026-07-20",
            row_reader=_make_reader(rows, failures=failures),
        )
        execution = execute_luxian_0609_native_basic_timeliness(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(rule_id),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert final["status"] == expected_status
    assert final["reason_code"] == expected_reason


# ---------------------------------------------------------------------------
# Item 4: 08-02-02 出院前上级医师同意出院意见（区分五类待核 + 普通日常病程正向证据）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_item4_080202_distinguishes_all_gap_modes_and_preserves_positive_daily_approval():
    base_rows = {
        "inpat_registration": [{"discharge_datetime": "2026-11-23 07:58:18"}],
        "discharge_record": [{"document_id": "DIS-1", "discharge_datetime": "2026-11-23 07:58:18"}],
        "death_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
    }

    async def evaluate(rows, *, llm_client=None, failures=None):
        with material.activate(_auto_sources(rows)):
            session = build_luxian_0609_evidence_read_session(
                selected_rule_ids=("LX0609-08-02-02",),
                institute_id="I",
                patient_id="P",
                visit_id="V",
                source_schema=None,
                created_at="2026-11-26T08:00:00+08:00",
                evaluation_as_of_date="2026-11-26",
                row_reader=_make_reader(rows, failures=failures),
            )
            execution = await execute_luxian_0609_native_extended_document_rules(
                rule_ids=("LX0609-08-02-02",),
                decision_rule_ids=("LX0609-08-02-02",),
                evidence_payload=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                llm_client=llm_client,
            )
            reduced = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=execution.decisions,
                expected_rule_ids=("LX0609-08-02-02",),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )[0]
            final = finalize_luxian_0609_reduced_customer_result(
                decision=reduced,
                raw_customer_display_facts=dict(execution.customer_display_facts).get("LX0609-08-02-02"),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            return session, execution, reduced, final

    # 1. 病例 03 同型：窗内无可定位文书（仅有出院后 11-25 病程，且不扩展到出院后一天）
    _, _, _, zero_window = await evaluate(
        {
            **base_rows,
            "daily_course_record": [
                {"document_id": "C-AFTER", "record_time": "2026-11-24 09:00:00", "record_content": "主任医师同意出院。"},
                {"document_id": "C-1125", "record_time": "2026-11-25 10:00:00", "record_content": "普通病程记录。"},
            ],
        },
        llm_client=_MockApprovalLLM(opinion="approved"),
    )
    assert zero_window["status"] == "data_gap"
    assert zero_window["reason_code"] == "source_readiness_unproven"
    assert "已同步资料中未找到可确认属于出院前一天或当天的病程记录" in zero_window["customer_message"]
    assert zero_window["data_gap_details"]["trigger_reason_code"] == "source_empty"
    assert zero_window["data_gap_details"]["evaluation_window"] == ["2026-11-22", "2026-11-23"]
    assert zero_window["data_gap_details"]["window_available_count"] == 0
    assert zero_window["data_gap_details"]["coverage_confirmed"] is False
    assert luxian_0609_customer_result_contract_holds(zero_window)

    # 2. 窗内有文书但正文为空
    _, _, _, empty_body = await evaluate(
        {
            **base_rows,
            "daily_course_record": [
                {"document_id": "C-EMPTY", "record_time": "2026-11-23 07:00:00", "record_content": ""},
            ],
        },
    )
    assert empty_body["status"] == "data_gap"
    assert empty_body["reason_code"] == "source_readiness_unproven"
    assert "正文为空" in empty_body["customer_message"]
    assert empty_body["data_gap_details"]["trigger_reason_code"] == "required_field_missing"
    assert empty_body["data_gap_details"]["window_available_count"] == 1
    assert luxian_0609_customer_result_contract_holds(empty_body)

    # 3. 窗内有正文但未运行语义提取（不能写成“已检查正文未见同意意见”或“疑似有同意意见”）
    _, _, _, no_llm = await evaluate(
        {
            **base_rows,
            "daily_course_record": [
                {"document_id": "C-NO-LLM", "record_time": "2026-11-22 10:00:00", "record_content": "今日查房，病情平稳。"},
            ],
        },
        llm_client=None,
    )
    assert no_llm["status"] == "data_gap"
    assert no_llm["reason_code"] == "semantic_extraction_unresolved"
    assert "未运行语义提取" in no_llm["customer_message"]
    assert "未见同意意见" not in no_llm["customer_message"]
    assert "疑似" not in no_llm["customer_message"]
    assert luxian_0609_customer_result_contract_holds(no_llm)

    # 4. 窗内有正文、模型确认未见同意意见，但来源覆盖未经确认（不再误报 source_unavailable）
    _, _, _, coverage_gap = await evaluate(
        {
            **base_rows,
            "daily_course_record": [
                {"document_id": "C-UNCONF", "record_time": "2026-11-22 10:00:00", "record_content": "今日查房，继续观察。"},
            ],
        },
        llm_client=_MockApprovalLLM(opinion="unknown", role="unknown", passage_id=""),
    )
    assert coverage_gap["status"] == "data_gap"
    assert coverage_gap["reason_code"] == "source_readiness_unproven"
    assert "同步覆盖尚未确认" in coverage_gap["customer_message"]
    assert coverage_gap["data_gap_details"]["window_available_count"] == 1
    assert coverage_gap["data_gap_details"]["coverage_confirmed"] is False
    assert luxian_0609_customer_result_contract_holds(coverage_gap)

    # 5. 有候选意见但时间不能定位
    _, _, _, undated = await evaluate(
        {
            **base_rows,
            "daily_course_record": [
                {"document_id": "C-UNDATED", "record_time": None, "record_content": "主任医师查房同意今日出院。"},
            ],
        },
        llm_client=_MockApprovalLLM(opinion="approved"),
    )
    assert undated["status"] == "data_gap"
    assert undated["reason_code"] == "authoritative_time_missing"
    assert "缺少有效记录时间" in undated["customer_message"]
    assert luxian_0609_customer_result_contract_holds(undated)

    # 6. 实际读取失败仍保持 source_unavailable
    _, _, _, read_fail = await evaluate(
        base_rows, failures={"daily_course_record": SourceEvidenceUnavailable()},
    )
    assert read_fail["status"] == "data_gap"
    assert read_fail["reason_code"] == "source_unavailable"

    # 7. 窗内普通日常病程中存在可归属上级医师的明确同意意见 -> 合规且绑定实际文书
    daily_approval_row = {
        "document_id": "C-APPROVED",
        "record_time": "2026-11-22 10:00:00",
        "record_content": "今日主任医师查房，患者恢复良好，同意办理出院。",
    }
    session_ok, exec_ok, _, compliant_ok = await evaluate(
        {**base_rows, "daily_course_record": [daily_approval_row]},
        llm_client=_MockApprovalLLM(opinion="approved"),
    )
    assert compliant_ok["status"] == "compliant"
    assert compliant_ok["reason_code"] == "requirement_satisfied"
    assert set(exec_ok.decisions[0].fact_refs) == set(
        build_material_document_refs("daily_course_record", (daily_approval_row,))
    )
    assert luxian_0609_customer_result_contract_holds(compliant_ok)


# ---------------------------------------------------------------------------
# Item 5: 10-03-01 有创操作医嘱与记录（合规 / 覆盖未确认 / 实际不可读 / 无医嘱覆盖未知）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_item5_100301_distinguishes_compliant_unproven_coverage_and_source_unavailable():
    from test_luxian_0609_native_extended_document_execution import (
        FrozenInvasiveProcedureClient,
        _075_ORDER,
    )

    matched_record = {
        "document_id": "INV-DOC-1",
        "record_time": "2026-06-01 15:00:00",
        "record_content": "今日胃镜下行胃窦息肉圈套切除，创面钛夹夹闭。",
    }
    base_rows = {
        "inpat_nondrug_order": [_075_ORDER],
        "first_course_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
        "postsurg_firstcourse_record": [],
        "surgery_record": [],
    }

    async def evaluate(rows, *, client=None, failures=None):
        with material.activate(_auto_sources(rows)):
            session = build_luxian_0609_evidence_read_session(
                selected_rule_ids=("LX0609-10-03-01",),
                institute_id="I",
                patient_id="P",
                visit_id="V",
                source_schema=None,
                created_at="2026-06-10T08:00:00+08:00",
                evaluation_as_of_date="2026-06-10",
                row_reader=_make_reader(rows, failures=failures),
            )
            execution = await execute_luxian_0609_native_extended_document_rules(
                rule_ids=("LX0609-10-03-01",),
                decision_rule_ids=("LX0609-10-03-01",),
                evidence_payload=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                llm_client=client,
            )
            reduced = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=execution.decisions,
                expected_rule_ids=("LX0609-10-03-01",),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )[0]
            final = finalize_luxian_0609_reduced_customer_result(
                decision=reduced,
                raw_customer_display_facts=dict(execution.customer_display_facts).get("LX0609-10-03-01"),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            return execution, final

    # ① 有明确操作医嘱 + 匹配记录 -> 合规并绑定实际医嘱与文书
    ok_client = FrozenInvasiveProcedureClient(
        mapping={"经胃镜特殊治疗(息肉肿物切除)": "内镜下胃息肉切除术"},
        records={"内镜下胃息肉切除术": ("documented", "胃镜下行胃窦息肉圈套切除")},
    )
    exec_ok, final_ok = await evaluate(
        {**base_rows, "senior_course_record": [matched_record]}, client=ok_client,
    )
    assert final_ok["status"] == "compliant"
    assert final_ok["reason_code"] == "requirement_satisfied"
    assert set(exec_ok.decisions[0].fact_refs) == set(
        build_material_document_refs("inpat_nondrug_order", (_075_ORDER,))
        + build_material_document_refs("senior_course_record", (matched_record,))
    )

    # ② 有明确操作医嘱，未找到匹配记录，表可读但覆盖未确认 -> source_readiness_unproven（不再报 source_unavailable）
    missing_client = FrozenInvasiveProcedureClient(
        mapping={"经胃镜特殊治疗(息肉肿物切除)": "内镜下胃息肉切除术"},
        records={"内镜下胃息肉切除术": ("not_documented", "")},
    )
    _, final_unproven = await evaluate(base_rows, client=missing_client)
    assert final_unproven["status"] == "data_gap"
    assert final_unproven["reason_code"] == "source_readiness_unproven"
    assert final_unproven["data_gap_details"]["coverage_confirmed"] is False

    # ③ 相关文书来源确实不可读 -> source_unavailable
    _, final_unavail = await evaluate(
        base_rows, client=missing_client, failures={"daily_course_record": SourceEvidenceUnavailable()},
    )
    assert final_unavail["status"] == "data_gap"
    assert final_unavail["reason_code"] == "source_unavailable"

    # 无操作医嘱且医嘱覆盖未知 -> 仍保留待核，不得判不适用
    _, final_no_order = await evaluate({**base_rows, "inpat_nondrug_order": []}, client=missing_client)
    assert final_no_order["status"] == "data_gap"
    assert final_no_order["reason_code"] == "source_readiness_unproven"


# ---------------------------------------------------------------------------
# Item 6: 横向核查（02-01-04 / 02-01-05 permits_absence=False 不再误报 source_unavailable）
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rule_id", "severity"),
    [("LX0609-02-01-04", "serious"), ("LX0609-02-01-05", "critical")],
)
def test_item6_severity_rules_emit_source_readiness_unproven_when_course_readable(rule_id, severity):
    rows = {
        CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY: [
            {"severity": severity, "prescribed_datetime": "2026-01-01 08:00:00"}
        ],
        "inpat_registration": [{"admission_datetime": "2026-01-01 08:00:00"}],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    with material.activate(_auto_sources(rows)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-01-05T08:00:00+08:00",
            evaluation_as_of_date="2026-01-05",
            row_reader=_make_reader(rows),
        )
        decision = _rule_008_009_decision(
            rule_id=rule_id, snapshot=session.snapshot, materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
    assert decision.reason_code == "source_readiness_unproven"
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "source_readiness_unproven"


# ---------------------------------------------------------------------------
# Item 8: 降级结果清除缺陷文案 + 保留安全首次触发原因 + 旧记录不补造原因
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_item8_downgraded_defect_clears_defect_wording_and_keeps_safe_trigger_context():
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-07-10 08:00:00"}],
        "admission_record": [],
        "first_course_record": [],
    }
    with material.activate(_auto_sources(rows)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-01-02-01",),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-07-15T08:00:00+08:00",
            evaluation_as_of_date="2026-07-15",
            row_reader=_make_reader(rows),
        )
        obs_refs = tuple(
            obs.snapshot_ref.removeprefix("sha256:")
            for obs in session.snapshot.observations
        )
        raw_defect = RuleDecision(
            rule_id="LX0609-01-02-01",
            snapshot_hash=session.snapshot.snapshot_hash,
            applicability=ApplicabilityState.APPLICABLE,
            evidence_state=EvidenceState.SUFFICIENT,
            qc_direction=QcDirection.DEFECT,
            reason_code="required_document_missing",
            fact_refs=obs_refs,
            evaluator_version="basic-timeliness-authoritative-v1",
            confidence=1.0,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(raw_defect,),
            expected_rule_ids=("LX0609-01-02-01",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts={
                "failure_kind": "timeliness_document_missing",
                "target_document": "first_course_record",
                "source_label": "首次病程记录",
                "timeliness_state": "missing",
                "threshold_hours": 8,
                "anchor_time": "2026-07-10 08:00:00",
            },
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert final["status"] == "data_gap"
    assert final["reason_code"] == "source_readiness_unproven"
    assert "customer_display_facts" not in final
    assert "发现质控问题" not in final["findings"]
    assert final["data_gap_details"]["trigger_reason_code"] == "required_document_missing"
    assert "首次病程记录" in final["data_gap_details"]["required_document_types"]
    assert final["data_gap_details"]["coverage_confirmed"] is False


@pytest.mark.unit
def test_item8_legacy_saved_data_gap_without_new_fields_is_not_fabricated():
    legacy_saved = {
        "schema_version": "lx0609-customer-result-v2",
        "rule_id": "LX0609-08-02-02",
        "rule_name": "出院前病程记录：无上级医师同意出院的意见",
        "status": "data_gap",
        "result_status": "data_gap",
        "is_compliant": None,
        "reason_code": "source_readiness_unproven",
        "findings": "本项质控所需资料的同步状态尚未确认，暂时无法判断资料是否完整。",
        "customer_message": "本项质控所需资料的同步状态尚未确认，暂时无法判断资料是否完整。",
        "suggestion": "请确认相关资料完整后重新评估。",
    }
    projected = project_customer_safe_result_item(legacy_saved, hmac_key="test-hmac")
    assert projected["status"] == "data_gap"
    assert projected["reason_code"] == "source_readiness_unproven"
    assert projected["conclusion"] == legacy_saved["findings"]
    assert "data_gap_details" not in projected
    assert "customer_display_facts" not in projected


# ---------------------------------------------------------------------------
# Independent Review P1/P2 Regressions
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "record_content",
    ["", "   \n ", "医师签名：张某", "日常病程记录：\n医师签名：张某 住院医师"],
    ids=("blank_body", "whitespace_body", "signature_only", "title_and_signature_only"),
)
@pytest.mark.asyncio
async def test_review_p1_080202_window_note_with_title_only_or_signature_only_body_is_body_missing(
    record_content,
):
    rows = {
        "inpat_registration": [{"discharge_datetime": "2026-11-23 07:58:18"}],
        "discharge_record": [],
        "death_record": [],
        "death_discussion_record": [],
        "daily_course_record": [
            {
                "document_id": "COURSE-EMPTY-1",
                "document_title": "日常病程记录",
                "record_time": "2026-11-22 10:00:00",
                "record_content": record_content,
            }
        ],
        "senior_course_record": [],
    }
    llm = _MockApprovalLLM(opinion="unknown", role="unknown", passage_id="")
    with material.activate(_auto_sources(rows)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-08-02-02",),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-11-24T08:00:00+08:00",
            evaluation_as_of_date="2026-11-24",
            row_reader=_make_reader(rows),
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-08-02-02",),
            decision_rule_ids=("LX0609-08-02-02",),
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=llm,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-08-02-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get("LX0609-08-02-02"),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert llm.call_count == 0
    assert execution.llm_call_count == 0
    assert final["status"] == "data_gap"
    assert final["reason_code"] == "source_readiness_unproven"
    assert "正文为空" in final["customer_message"]
    assert final["data_gap_details"]["trigger_reason_code"] == "required_field_missing"
    assert final["data_gap_details"]["window_available_count"] == 1
    assert luxian_0609_customer_result_contract_holds(final)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_codex_req2_080202_same_window_with_signature_only_and_valid_body_evaluates_normally():
    valid_row = {
        "document_id": "COURSE-VALID-1",
        "document_title": "日常病程记录",
        "record_time": "2026-11-23 07:00:00",
        "record_content": "今日主任医师查房，患者恢复良好，同意办理出院。",
    }
    rows = {
        "inpat_registration": [{"discharge_datetime": "2026-11-23 07:58:18"}],
        "discharge_record": [],
        "death_record": [],
        "death_discussion_record": [],
        "daily_course_record": [
            {
                "document_id": "COURSE-SIG-ONLY",
                "document_title": "日常病程记录",
                "record_time": "2026-11-22 10:00:00",
                "record_content": "医师签名：张某",
            },
            valid_row,
        ],
        "senior_course_record": [],
    }
    llm = _MockApprovalLLM(opinion="approved", role="senior", passage_id="doc_01:1")
    with material.activate(_auto_sources(rows)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-08-02-02",),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-11-24T08:00:00+08:00",
            evaluation_as_of_date="2026-11-24",
            row_reader=_make_reader(rows),
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-08-02-02",),
            decision_rule_ids=("LX0609-08-02-02",),
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=llm,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-08-02-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get("LX0609-08-02-02"),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert llm.call_count == 1
    assert execution.llm_call_count == 1
    assert "医师签名：张某" not in llm.prompts[0]
    assert final["status"] == "compliant"
    assert final["reason_code"] == "requirement_satisfied"
    assert luxian_0609_customer_result_contract_holds(final)


@pytest.mark.unit
@pytest.mark.parametrize("failing_source", ("daily_course_record", "inpat_registration"))
def test_codex_req1_020103_preserves_required_source_query_error_over_unproven_nondrug_scope(
    failing_source,
):
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-07-15 08:00:00"}],
        "admission_record": [],
        "daily_course_record": [
            {
                "document_id": "ROUND-1",
                "document_title": "查房记录",
                "record_time": "2026-07-17 08:00:00",
                "record_content": "今日查房：患者病情平稳。",
            }
        ],
        "senior_course_record": [],
        "inpat_nondrug_order": [],
        CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
    }
    horizon = {"horizon_date": "2026-07-18", "horizon_datetime": "2026-07-18 08:00:00", "basis": "discharge_datetime"}
    with material.activate(_auto_sources(rows)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-02-01-03",),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-07-18T08:00:00+08:00",
            evaluation_as_of_date="2026-07-18",
            row_reader=_make_reader(
                rows,
                horizon=horizon,
                failures={failing_source: SourceEvidenceQueryError("db query failed")},
            ),
        )
        decision = evaluate_rule_007_typed(snapshot=session.snapshot, materials=session.materials)
        raw_facts = rule_007_customer_display_facts(materials=session.materials, decision=decision)
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=("LX0609-02-01-03",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert decision.evidence_state == EvidenceState.TECHNICAL_ERROR
    assert decision.reason_code == "source_query_error"
    assert raw_facts is None
    assert final["status"] == "technical_error"
    assert final["reason_code"] == "source_query_error"


@pytest.mark.unit
def test_review_p1_020103_interval_over_72h_with_unconfirmed_daily_course_is_data_gap_not_non_compliant():
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-07-15 08:00:00"}],
        "admission_record": [],
        "daily_course_record": [
            {
                "document_id": "ROUND-1",
                "document_title": "查房记录",
                "record_time": "2026-07-15 10:00:00",
                "record_content": "今日查房：患者病情平稳。",
            }
        ],
        "senior_course_record": [],
        "inpat_nondrug_order": [],
        CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
    }
    horizon = {"horizon_date": "2026-07-20", "horizon_datetime": "2026-07-20 08:00:00", "basis": "discharge_datetime"}
    with material.activate(_auto_sources(rows, complete_sources=("inpat_nondrug_order",))):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-02-01-03",),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-07-20T08:00:00+08:00",
            evaluation_as_of_date="2026-07-20",
            row_reader=_make_reader(rows, horizon=horizon),
        )
        decision = evaluate_rule_007_typed(snapshot=session.snapshot, materials=session.materials)
        raw_facts = rule_007_customer_display_facts(materials=session.materials, decision=decision)
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=("LX0609-02-01-03",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert decision.evidence_state == EvidenceState.DATA_GAP
    assert decision.reason_code == "source_readiness_unproven"
    assert final["status"] == "data_gap"
    assert final["reason_code"] == "source_readiness_unproven"
    assert "日常病程记录" in final["data_gap_details"]["required_document_types"]
    assert final["data_gap_details"]["coverage_confirmed"] is False
    assert luxian_0609_customer_result_contract_holds(final)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_review_p2_080201_unconfirmed_daily_course_scope_is_readiness_unproven():
    rows = {
        "inpat_registration": [{"discharge_datetime": "2026-11-23 07:58:18"}],
        "discharge_record": [],
        "death_record": [],
        "death_discussion_record": [],
        "daily_course_record": [
            {
                "document_id": "COURSE-EARLY-1",
                "document_title": "日常病程记录",
                "record_time": "2026-11-18 10:00:00",
                "record_content": "患者病情稳定，继续观察。",
            }
        ],
        "senior_course_record": [],
    }
    with material.activate(_auto_sources(rows)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-08-02-01",),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-11-24T08:00:00+08:00",
            evaluation_as_of_date="2026-11-24",
            row_reader=_make_reader(rows),
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-08-02-01",),
            decision_rule_ids=("LX0609-08-02-01",),
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    decision = execution.decisions[0]
    assert decision.evidence_state == EvidenceState.DATA_GAP
    assert decision.reason_code == "source_readiness_unproven"


@pytest.mark.unit
def test_review_p2_decision_model_rejects_self_referential_guard_origin():
    with pytest.raises(ValueError, match="guard_origin_reason_code"):
        RuleDecision(
            rule_id="LX0609-08-02-02",
            snapshot_hash="a" * 64,
            applicability=ApplicabilityState.APPLICABLE,
            evidence_state=EvidenceState.DATA_GAP,
            qc_direction=QcDirection.UNKNOWN,
            reason_code="source_readiness_unproven",
            fact_refs=(),
            evaluator_version="test-v1",
            confidence=0.0,
            guard_origin_reason_code="source_readiness_unproven",
        )


# ---------------------------------------------------------------------------
# DSH a591c959 Site-Evidence Regressions (06-01-02 three-way toggle & 06-03-03/04 missing_fields)
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("truncated", "time_incomplete", "scope_complete", "expected_final_reason"),
    [
        (True, False, True, "source_truncated"),
        (False, True, True, "document_completion_time_missing"),
        (False, False, False, "source_readiness_unproven"),
    ],
    ids=("true_projection_truncation", "course_time_incomplete", "course_scope_unproven"),
)
def test_codex_req3_060102_incomplete_course_reason_end_to_end_final_display_reason(
    truncated, time_incomplete, scope_complete, expected_final_reason
):
    from datetime import datetime

    from app.services.luxian_0609.exam_lab_fact_extraction import (
        ExamLabEventFact,
        ExamLabSingleEvent,
        ExamLabTextProjection,
    )
    from app.services.luxian_0609.exam_lab_result_mapping import (
        build_exam_lab_rule_decision,
    )
    from app.services.luxian_0609.native_exam_lab_execution import _single_text_fact_outcome

    rule_id = "LX0609-06-01-02"
    rows = {
        "exam_item_report": [
            {
                "document_id": "EXAM-CT-1",
                "item_name": "胸部CT平扫",
                "exam_time": "2026-11-20 10:00:00",
                "report_time": "2026-11-20 12:00:00",
                "report_conclusion": "双肺未见明显异常。",
            }
        ],
        "daily_course_record": [
            {
                "document_id": "COURSE-1",
                "record_time": "2026-11-19 09:00:00",
                "record_content": "患者一般情况可，继续观察。",
            }
        ],
    }
    complete = ("exam_item_report", "exam_master", "inpat_nondrug_order", "daily_course_record", "first_course_record", "senior_course_record", "rescue_record") if scope_complete else ()
    with material.activate(_auto_sources(rows, complete_sources=complete)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-11-22T08:00:00+08:00",
            evaluation_as_of_date="2026-11-22",
            row_reader=_make_reader(rows),
        )
        exam_ref = build_material_document_refs("exam_item_report", rows["exam_item_report"])[0]
        course_ref = build_material_document_refs("daily_course_record", rows["daily_course_record"])[0]
        event = ExamLabSingleEvent(
            family="exam",
            document_refs=(exam_ref,),
            exam_time=datetime(2026, 11, 20, 10, 0, 0),
            report_time=datetime(2026, 11, 20, 12, 0, 0),
            conflict_roles=frozenset(),
            target_confirmed=True,
            readable_text=True,
            result_text_available=True,
            order_time=datetime(2026, 11, 20, 9, 0, 0),
            within_admission_window=False,
        )
        projection = ExamLabTextProjection(
            context="胸部CT平扫",
            document_refs=frozenset({exam_ref, course_ref}),
            course_times={course_ref: datetime(2026, 11, 19, 9, 0, 0)},
            imaging_event=event,
            imaging_events=(event,),
            course_time_incomplete=time_incomplete,
            course_projection_truncated=truncated,
            course_scope_complete=scope_complete,
        )
        fact = ExamLabEventFact(
            rule_id=rule_id,
            event_position=1,
            applicability="applicable",
            positive_state="unknown",
            semantic_state="absent",
            evidence_refs=(exam_ref,),
            course_doc_refs=(),
        )
        outcome = _single_text_fact_outcome(
            rule_id=rule_id,
            fact=fact,
            projection=projection,
        )
        allowed_keys = tuple(obs.source_key for obs in session.snapshot.observations)
        decision = build_exam_lab_rule_decision(
            outcome=outcome,
            snapshot=session.snapshot,
            allowed_source_keys=allowed_keys,
            evaluator_version="exam-lab-authoritative-v1",
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert final["status"] == "data_gap"
    assert final["reason_code"] == expected_final_reason
    assert final["data_gap_details"]["reason_code"] == expected_final_reason
    assert luxian_0609_customer_result_contract_holds(final)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("truncated", "time_incomplete", "scope_complete", "expected_final_reason"),
    [
        (True, False, True, "source_truncated"),
        (False, True, True, "document_completion_time_missing"),
        (False, False, False, "source_readiness_unproven"),
    ],
    ids=("present_out_of_window_truncated", "present_out_of_window_time_incomplete", "present_out_of_window_scope_unproven"),
)
def test_codex_060102_out_of_window_present_fact_uses_common_incomplete_course_reason(
    truncated, time_incomplete, scope_complete, expected_final_reason
):
    """06-01-02 找到窗外检查理由且病程覆盖未知（无物理截断）时，不得误报 source_truncated。"""
    from datetime import datetime

    from app.services.luxian_0609.exam_lab_fact_extraction import (
        ExamLabEventFact,
        ExamLabSingleEvent,
        ExamLabTextProjection,
    )
    from app.services.luxian_0609.exam_lab_result_mapping import (
        build_exam_lab_rule_decision,
    )
    from app.services.luxian_0609.native_exam_lab_execution import _single_text_fact_outcome

    rule_id = "LX0609-06-01-02"
    rows = {
        "exam_item_report": [
            {
                "document_id": "EXAM-CT-2",
                "item_name": "胸部CT平扫",
                "exam_time": "2026-11-20 10:00:00",
                "report_time": "2026-11-20 12:00:00",
                "report_conclusion": "双肺未见明显异常。",
            }
        ],
        "daily_course_record": [
            {
                "document_id": "COURSE-OUT",
                "record_time": "2026-11-21 15:00:00",
                "record_content": "昨日因咳嗽行胸部CT平扫。",
            }
        ],
    }
    complete = ("exam_item_report", "exam_master", "inpat_nondrug_order", "daily_course_record", "first_course_record", "senior_course_record", "rescue_record") if scope_complete else ()
    with material.activate(_auto_sources(rows, complete_sources=complete)):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,),
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            created_at="2026-11-22T08:00:00+08:00",
            evaluation_as_of_date="2026-11-22",
            row_reader=_make_reader(rows),
        )
        exam_ref = build_material_document_refs("exam_item_report", rows["exam_item_report"])[0]
        course_ref = build_material_document_refs("daily_course_record", rows["daily_course_record"])[0]
        event = ExamLabSingleEvent(
            family="exam",
            document_refs=(exam_ref,),
            exam_time=datetime(2026, 11, 20, 10, 0, 0),
            report_time=datetime(2026, 11, 20, 12, 0, 0),
            conflict_roles=frozenset(),
            target_confirmed=True,
            readable_text=True,
            result_text_available=True,
            order_time=datetime(2026, 11, 20, 9, 0, 0),
            within_admission_window=False,
        )
        projection = ExamLabTextProjection(
            context="胸部CT平扫",
            document_refs=frozenset({exam_ref, course_ref}),
            course_times={course_ref: datetime(2026, 11, 21, 15, 0, 0)},
            imaging_event=event,
            imaging_events=(event,),
            course_time_incomplete=time_incomplete,
            course_projection_truncated=truncated,
            course_scope_complete=scope_complete,
        )
        fact = ExamLabEventFact(
            rule_id=rule_id,
            event_position=1,
            applicability="applicable",
            positive_state="unknown",
            semantic_state="present",
            evidence_refs=(exam_ref,),
            course_doc_refs=(course_ref,),
        )
        outcome = _single_text_fact_outcome(
            rule_id=rule_id,
            fact=fact,
            projection=projection,
        )
        allowed_keys = tuple(obs.source_key for obs in session.snapshot.observations)
        decision = build_exam_lab_rule_decision(
            outcome=outcome,
            snapshot=session.snapshot,
            allowed_source_keys=allowed_keys,
            evaluator_version="exam-lab-authoritative-v1",
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    assert final["status"] == "data_gap"
    assert final["reason_code"] == expected_final_reason
    assert final["data_gap_details"]["reason_code"] == expected_final_reason
    assert luxian_0609_customer_result_contract_holds(final)


@pytest.mark.unit
@pytest.mark.parametrize("rule_id", ("LX0609-06-03-03", "LX0609-06-03-04"))
def test_codex_req4_060303_and_060304_association_failed_clears_blank_missing_fields_without_fabricating(
    rule_id,
):
    from app.services.luxian_0609.canonical_result_finalizer import (
        finalize_luxian_0609_canonical_result,
    )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(rule_id,),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-12-02T08:00:00+08:00",
        evaluation_as_of_date="2026-12-02",
        row_reader=_make_reader({}),
    )
    raw = RuleDecision(
        rule_id=rule_id,
        snapshot_hash=session.snapshot.snapshot_hash,
        applicability=ApplicabilityState.UNKNOWN,
        evidence_state=EvidenceState.DATA_GAP,
        qc_direction=QcDirection.UNKNOWN,
        reason_code="association_failed",
        fact_refs=(),
        evaluator_version="exam-lab-authoritative-v1",
        confidence=0.0,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=(raw,),
        expected_rule_ids=(rule_id,),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    final = finalize_luxian_0609_reduced_customer_result(
        decision=reduced,
        raw_customer_display_facts=None,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )

    assert final["status"] == "data_gap"
    assert final["reason_code"] == "association_failed"
    assert final["missing_fields"] == []
    assert final["data_gap_details"]["missing_fields"] == []
    assert luxian_0609_customer_result_contract_holds(final)

    # 上游若误带 [""] 占位串，定型后必须清空为 []；有真实缺项时原样保留。
    cleaned_blank = finalize_luxian_0609_canonical_result(
        {
            "rule_id": rule_id,
            "status": "data_gap",
            "reason_code": "association_failed",
            "missing_fields": [""],
            "data_gap_details": {"missing_fields": [""]},
        }
    )
    assert cleaned_blank["reason_code"] == "association_failed"
    assert cleaned_blank["missing_fields"] == []
    assert cleaned_blank["data_gap_details"]["missing_fields"] == []

    preserved_known = finalize_luxian_0609_canonical_result(
        {
            "rule_id": rule_id,
            "status": "data_gap",
            "reason_code": "association_failed",
            "missing_fields": ["", "培养报告时间"],
        }
    )
    assert preserved_known["missing_fields"] == ["培养报告时间"]
    assert preserved_known["data_gap_details"]["missing_fields"] == ["培养报告时间"]


# ---------------------------------------------------------------------------
# 1026-PDF27 Convergence Regressions (empty child diagnosis & CT clause cap)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_pdf27_existing_empty_discharge_diagnosis_with_empty_parent_is_not_unavailable(
    monkeypatch,
):
    from app.services.luxian_0609 import source_evidence_reader as reader

    def _fake_read(*, source_key, **kwargs):
        assert source_key == "discharge_record"
        return SnapshotSourceRows.create(
            source_key="discharge_record", rows=[], truncated=False, limit_rows=50,
        )

    monkeypatch.setattr(reader, "read_luxian_0609_snapshot_source_rows", _fake_read)
    result = reader._read_cache_diagnosis_source(
        source_key="discharge_record_diagnosis",
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        allow_empty_parent=True,
    )
    assert result.source_key == "discharge_record_diagnosis"
    assert result.rows == ()
    assert result.truncated is False

    with pytest.raises(SourceEvidenceUnavailable):
        reader._read_cache_diagnosis_source(
            source_key="discharge_record_diagnosis",
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            allow_empty_parent=False,
        )

    def _fake_truncated(*, source_key, **kwargs):
        return SnapshotSourceRows.create(
            source_key="discharge_record", rows=[{"document_id": "D1"}], truncated=True, limit_rows=50,
        )

    monkeypatch.setattr(reader, "read_luxian_0609_snapshot_source_rows", _fake_truncated)
    with pytest.raises(SourceEvidenceUnavailable):
        reader._read_cache_diagnosis_source(
            source_key="discharge_record_diagnosis",
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            allow_empty_parent=True,
        )


@pytest.mark.unit
def test_pdf27_ct_consistency_allows_long_stay_over_1024_clauses_within_char_budget():
    from app.services.luxian_0609.ct_order_course_consistency import (
        MAX_CLAUSES,
        REPORT_RULE_ID,
        build_ct_review_input,
    )
    from app.services.luxian_0609.handbook_exam_lab import build_handbook_ledger

    assert MAX_CLAUSES == 2048
    # 1100 short clauses (~13.2k chars, well inside 64k char budget) should NOT truncate.
    body_1100 = "。".join(f"查房记录第{i}条平稳" for i in range(1, 1101)) + "。"
    rows = {
        "inpat_nondrug_order.exam_lab_order": [],
        "exam_master": [],
        "exam_item_report": [],
        "first_course_record": [],
        "daily_course_record": [
            {
                "document_id": "LONG-STAY-1",
                "record_time": "2026-10-01 09:00:00",
                "record_content": body_1100,
            }
        ],
        "senior_course_record": [],
        "rescue_record": [],
    }
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-06-01-01", "LX0609-06-01-03"),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-10-20T08:00:00+08:00",
        evaluation_as_of_date="2026-10-20",
        row_reader=_make_reader(rows),
    )
    ledger = build_handbook_ledger(
        rule_ids=(REPORT_RULE_ID,),
        snapshot=session.snapshot,
        materials=session.materials,
    )
    review = build_ct_review_input(
        ledger=ledger,
        snapshot=session.snapshot,
        materials=session.materials,
    )
    assert review.complete is True
    assert review.truncated_source_refs == ()
    assert len(review.clauses) == 1100

    # Exceeding MAX_CLAUSES still triggers genuine truncation protection.
    body_over = "。".join(f"句{i}" for i in range(1, MAX_CLAUSES + 15)) + "。"
    rows_over = {
        **rows,
        "daily_course_record": [
            {
                "document_id": "LONG-STAY-OVER",
                "record_time": "2026-10-01 09:00:00",
                "record_content": body_over,
            }
        ],
    }
    session_over = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-06-01-01", "LX0609-06-01-03"),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-10-20T08:00:00+08:00",
        evaluation_as_of_date="2026-10-20",
        row_reader=_make_reader(rows_over),
    )
    ledger_over = build_handbook_ledger(
        rule_ids=(REPORT_RULE_ID,),
        snapshot=session_over.snapshot,
        materials=session_over.materials,
    )
    review_over = build_ct_review_input(
        ledger=ledger_over,
        snapshot=session_over.snapshot,
        materials=session_over.materials,
    )
    assert review_over.complete is False
    assert len(review_over.truncated_source_refs) == 1

