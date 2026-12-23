"""MEDQC-611-BUSINESS-FIX-01 工作包 C（检查检验、危急值、抗菌药与化疗）永久回归测试。

覆盖全部已确认口径（#01 B、#02 B、#03 B、#04 B、#05 B、#10 B、#11 B、U1、DEL-02/03）：
1. CT/MRI 五条规则（06-01-01..05）：语义等价、无字面ID实质矛盾与外号隔离、无病程判 NA 交 04 评价、
   02 锚定 prescribed_datetime 并取消 48h 限制且不依赖 exam_master/报告时间、03 解除缺 exam_master
   硬阻断与合并报告解锁、04/05 出院后报告判 NA / <24h 出院记录兜底 / 04-05 防重扣 / DEL-03 去后置否决 /
   取消专项核对粗暴覆写主 LLM；
2. 细菌培养与常规检验（06-03-02/03/04/05/06）：02 24h(86400s)候选搜索与硬边界、03/04 出院后判 NA 与
   阴性空病程不误报 source_empty 及防重扣、05/06 去除血常规/尿常规字面预过滤与覆盖感知放行；
3. 危急值（06-04-01/02）：6h00m00s vs 6h00m01s 边界、无处置由 02 主责判违规且 01 关联免重扣、
   覆盖未证报 candidate_scope_incomplete、缺 record_time 但有 submit_datetime 病程保留；
4. 抗菌药与化疗（05-01-03、05-01-06、05-02-01）：05-01-03 实质效果评价与窗内最小充分病程恢复 absent->违规、
   05-01-06 解除自动模式死锁、05-02-01 官方化疗目录/方案准入与靶向免疫内分泌/辅助用药边界。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_UNIT_DIR = str(Path(__file__).resolve().parent / "unit")
if _UNIT_DIR not in sys.path:
    sys.path.insert(0, _UNIT_DIR)

from app.services import case_material_snapshot as automatic_material
from app.services.material_review import material_review
from app.services.luxian_0609 import native_exam_lab_execution as exam_lab
from app.services.luxian_0609.chemotherapy_administration_facts import (
    ChemotherapyCatalogPolicy,
    classify_chemotherapy_order_eligibility,
)
from app.services.luxian_0609.ct_order_course_consistency import (
    CourseClause,
    CtReviewInput,
    SCHEMA_VERSION as CT_SCHEMA_VERSION,
    evaluate_ct_review,
    validate_ct_display_facts,
)
from app.services.luxian_0609.culture_order_linkage import (
    CULTURE_TIME_LINK_MAX_SECONDS,
    apply_culture_linkage_result,
    build_culture_linkage_plan,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.exam_finding_analysis import (
    SCHEMA_VERSION as ANALYSIS_SCHEMA_VERSION,
    check_exam_finding_analysis,
)
from app.services.luxian_0609.exam_finding_relevance import apply_relevance_hints
from app.services.luxian_0609.exam_lab_fact_extraction import (
    ExamLabEventFact,
    build_exam_lab_text_projection,
    exam_reason_window,
)
from app.services.luxian_0609.exam_lab_window import (
    EvaluationWindowState,
    is_short_pre_discharge_window,
    resolve_evaluation_window_state,
)
from app.services.luxian_0609.exam_report_identity import conflicting_order_label
from app.services.luxian_0609.exam_result_record_check import (
    ResultRecordOutcome,
    apply_result_record,
)
from app.services.luxian_0609.extended_document.critical_value_family import (
    _extract_doc_stamp,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.handbook_exam_lab import (
    HandbookEvent,
    build_handbook_ledger,
    evaluate_report_completeness,
)
from app.services.luxian_0609.routine_lab_presence import (
    build_routine_transcription_plan,
    evaluate_routine_lab_presence,
)
ORDER_KEY = "inpat_nondrug_order.exam_lab_order"
from app.services.luxian_0609_result_aggregator import aggregate_luxian_0609_results


class _StubLlmClient:
    def __init__(self, outputs: list[Any]):
        self.outputs = list(outputs)
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        if not self.outputs:
            raise RuntimeError("no scripted output")
        item = self.outputs.pop(0)
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        }


def _verified_scope(status: str = "available", row_count: int = 1) -> dict[str, Any]:
    return {
        "protocol": "cdm-auto-v1",
        "status": status,
        "coverage": "complete",
        "can_judge_clinical_absence": True,
        "publication": "verified",
        "publication_metadata_status": "metadata_available",
        "row_count": row_count,
    }


def _unproven_scope(status: str = "available", row_count: int = 1) -> dict[str, Any]:
    return {
        "protocol": "cdm-auto-v1",
        "status": status,
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "publication": "receipt_unverified",
        "row_count": row_count,
    }


def _session(
    rule_ids: tuple[str, ...],
    rows_by_source: dict[str, tuple[dict[str, Any], ...]],
    *,
    unavailable: frozenset[str] = frozenset(),
    scopes: dict[str, dict[str, Any]] | None = None,
    as_of_date: str = "2026-08-20",
):
    from app.services.luxian_0609.evidence_snapshot_provider import SourceEvidenceUnavailable

    def reader(**kwargs: Any):
        source_key = kwargs["source_key"]
        if source_key in unavailable:
            raise SourceEvidenceUnavailable(source_key)
        rows = rows_by_source.get(source_key, ())
        scope = (scopes or {}).get(source_key)
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=scope,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id="INST-WPC",
        patient_id="PAT-WPC",
        visit_id="VIS-WPC",
        source_schema="cdm",
        evaluation_as_of_date=as_of_date,
        created_at=f"{as_of_date}T12:00:00+08:00",
        row_reader=reader,
    )
    return session.snapshot, session.materials


@contextmanager
def _cdm_auto_context(
    rows_by_source: dict[str, tuple[dict[str, Any], ...]],
    scopes: dict[str, dict[str, Any]],
):
    with material_review():
        with automatic_material.activate(
            {
                "tables": {k.split(".")[0]: list(v) for k, v in rows_by_source.items()},
                "automatic_material": {
                    "protocol": "cdm-auto-v1",
                    "publication": {"status": "metadata_available", "rows": {}},
                    "sources": scopes,
                },
            }
        ):
            yield


def _ct_event(
    exam_id: str = "EXAM-1",
    order_id: str = "ORDER-1",
    order_name: str = "胸部CT平扫",
    report_time: str = "2026-08-10 12:00:00",
) -> HandbookEvent:
    return HandbookEvent(
        family="exam",
        key=exam_id,
        name=order_name,
        rows=(("master:1", {"exam_id": exam_id, "order_id": order_id, "exam_name": order_name}),),
        orders=(("order:1", {"order_id": order_id, "order_name": order_name, "order_status": "执行"}),),
        reports=(("report:1", {"exam_id": exam_id, "report_time": report_time, "exam_conclusion": "右肺感染。"}),),
        performed=True,
        formal_report_present=True,
        excluded=False,
        association_resolved=True,
    )


# =============================================================================
# 1. CT/MRI 五条规则（06-01-01..05）
# =============================================================================


def test_06_01_01_semantic_equivalence_contradiction_without_id_and_absent_na():
    # 胸部CT ≡ 肺部CT：conflicting_order_label 不再按字面部位子串否决
    assert not conflicting_order_label("胸部CT平扫", "肺部CT平扫")
    # 跨模态（CT vs MRI）确定性硬边界仍保留
    assert conflicting_order_label("胸部CT平扫", "胸部MRI平扫")

    ev = _ct_event("EXAM-1", "ORDER-1", "左膝CT平扫")
    # 无字面 order_id/exam_id 的单检查实质矛盾 -> non_compliant
    c_conflict = CourseClause("C1", "d1", "已完成右膝CT检查。", 1, "daily_course_record", "2026-08-10 15:00:00", "record_content", 0, 9)
    res_conflict = evaluate_ct_review(
        CtReviewInput((ev,), (1,), (c_conflict,), {}, True),
        {"schema_version": CT_SCHEMA_VERSION, "events": [
            {"event_position": 1, "order_position": 1, "record_state": "contradictory_description", "clause_ids": ["C1"]},
        ], "unmatched_current_clause_ids": []},
    )
    assert res_conflict.status == "non_compliant"

    # 显式点名另一检查号（EXAM-999）-> 仍 fail-closed 保留 data_gap
    c_foreign = CourseClause("C1", "d1", "EXAM-999已完成右膝CT。", 1, "daily_course_record", "2026-08-10 15:00:00", "record_content", 0, 16)
    res_foreign = evaluate_ct_review(
        CtReviewInput((ev,), (1,), (c_foreign,), {}, True),
        {"schema_version": CT_SCHEMA_VERSION, "events": [
            {"event_position": 1, "order_position": 1, "record_state": "contradictory_description", "clause_ids": ["C1"]},
        ], "unmatched_current_clause_ids": []},
    )
    assert res_foreign.status == "data_gap"

    # #01 B：确认完全无相应病程记录 -> not_applicable（eligibility_not_met）+ WP-E 联动免重扣
    c_other = CourseClause("C1", "d1", "患者一般情况平稳，生命体征稳定。", 1, "daily_course_record", "2026-08-10 15:00:00", "record_content", 0, 16)
    res_absent = evaluate_ct_review(
        CtReviewInput((ev,), (1,), (c_other,), {}, True),
        {"schema_version": CT_SCHEMA_VERSION, "events": [
            {"event_position": 1, "order_position": 1, "record_state": "absent", "clause_ids": []},
        ], "unmatched_current_clause_ids": []},
    )
    assert (res_absent.status, res_absent.reason_code) == ("not_applicable", "eligibility_not_met")
    assert res_absent.display_facts["linked_primary_rule_id"] == "LX0609-06-01-04"
    assert res_absent.display_facts["is_deduction_counted"] is False
    assert validate_ct_display_facts(res_absent.display_facts) == res_absent.display_facts

    # 材料覆盖未证 -> 保持 data_gap
    res_unproven = evaluate_ct_review(
        CtReviewInput((ev,), (1,), (c_other,), {}, False),
        {"schema_version": CT_SCHEMA_VERSION, "events": [
            {"event_position": 1, "order_position": 1, "record_state": "absent", "clause_ids": []},
        ], "unmatched_current_clause_ids": []},
    )
    assert res_unproven.status == "data_gap"


@pytest.mark.asyncio
async def test_06_01_02_prescribed_anchor_no_48h_cap_order_only_and_excluded_orders():
    # 1) 72h 前病程（超旧 48h 限制但在本次住院内）+ 无 exam_master/报告 -> 正常可评为 compliant
    rows_order_only = {
        "inpat_registration": ({"admission_datetime": "2026-08-01 08:00:00"},),
        ORDER_KEY: (
            {
                "order_id": "ORD-1",
                "order_name": "头颅CT平扫",
                "order_status": "执行",
                "prescribed_datetime": "2026-08-05 10:00:00",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "C-72H",
                "record_time": "2026-08-02 09:00:00",
                "record_content": "患者突发剧烈头痛伴呕吐，拟排查颅内出血或占位病变。",
            },
        ),
        "admission_record": (
            {
                "document_id": "ADM-1",
                "record_time": "2026-08-01 09:00:00",
                "record_content": "主诉头痛。",
            },
        ),
    }
    proj = build_exam_lab_text_projection(rows_by_source=rows_order_only)
    assert len(proj.imaging_events) == 1
    ev = proj.imaging_events[0]
    assert ev.order_only is True
    win = exam_reason_window(ev)
    assert win == (datetime(2026, 8, 1, 8, 0, 0), datetime(2026, 8, 5, 10, 0, 0))
    # 严禁入院记录混入候选病程
    assert all(src != "admission_record" for src, _ in (proj.source_document_refs or {}).values())

    # 2) 缺 prescribed_datetime（仅有 carried_datetime）-> data_gap (required_field_missing)，严禁回退 carried_datetime
    rows_no_prescribed = {
        "inpat_registration": ({"admission_datetime": "2026-08-01 08:00:00"},),
        ORDER_KEY: (
            {
                "order_id": "ORD-NO-TIME",
                "order_name": "头颅CT平扫",
                "order_status": "执行",
                "carried_datetime": "2026-08-05 11:00:00",
            },
        ),
    }
    snap, mat = _session(("LX0609-06-01-02",), rows_no_prescribed)
    res_gap = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=("LX0609-06-01-02",),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=_StubLlmClient([]),
        evidence_snapshot=snap,
        evidence_materials=mat,
        decision_rule_ids=("LX0609-06-01-02",),
    )
    red_gap = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_gap.decisions, expected_rule_ids=("LX0609-06-01-02",),
        snapshot=snap, evidence_materials=mat,
    )[0]
    assert (red_gap.final_state.value, red_gap.reason_code) == ("data_gap", "required_field_missing")

    # 3) canceled_datetime / 已取消 / 未执行医嘱 -> 排除（not_applicable）
    rows_cancelled = {
        ORDER_KEY: (
            {
                "order_id": "ORD-C1",
                "order_name": "胸部CT平扫",
                "order_status": "新开",
                "prescribed_datetime": "2026-08-05 10:00:00",
                "canceled_datetime": "2026-08-05 10:15:00",
            },
            {
                "order_id": "ORD-C2",
                "order_name": "头颅MRI平扫",
                "order_status": "未执行",
                "prescribed_datetime": "2026-08-05 11:00:00",
            },
        ),
    }
    snap_c, mat_c = _session(("LX0609-06-01-02",), rows_cancelled)
    res_c = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=("LX0609-06-01-02",),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=_StubLlmClient([]),
        evidence_snapshot=snap_c,
        evidence_materials=mat_c,
        decision_rule_ids=("LX0609-06-01-02",),
    )
    red_c = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_c.decisions, expected_rule_ids=("LX0609-06-01-02",),
        snapshot=snap_c, evidence_materials=mat_c,
    )[0]
    assert red_c.final_state.value == "not_applicable"


def test_06_01_03_missing_exam_master_merged_orders_and_order_only_protection():
    # 1) 缺 exam_master + 2 条医嘱合并 1 份正式报告（含 material_review_active）-> compliant
    rows_merged = {
        ORDER_KEY: (
            {"order_id": "O1", "order_name": "胸部CT平扫", "order_status": "已完成", "performed_datetime": "2026-08-05 09:00:00"},
            {"order_id": "O2", "order_name": "上腹部CT平扫", "order_status": "已完成", "performed_datetime": "2026-08-05 09:00:00"},
        ),
        "exam_item_report": (
            {
                "document_id": "R1",
                "exam_id": "EX-MERGED",
                "order_id": "O1+O2",
                "exam_name": "胸部+上腹部CT平扫",
                "exam_type": "CT",
                "report_time": "2026-08-05 11:00:00",
                "exam_conclusion": "双肺未见实变；肝胆胰脾未见异常。",
            },
        ),
    }
    scopes_merged = {
        ORDER_KEY: _verified_scope("available", 2),
        "exam_item_report": _verified_scope("available", 1),
    }
    snap, mat = _session(("LX0609-06-01-03",), rows_merged, unavailable=frozenset({"exam_master"}), scopes=scopes_merged)
    with _cdm_auto_context(rows_merged, scopes_merged):
        ledger = build_handbook_ledger(rule_ids=("LX0609-06-01-03",), snapshot=snap, materials=mat)
        ev = evaluate_report_completeness("LX0609-06-01-03", ledger)
    assert (ev.status, ev.reason_code) == ("compliant", "requirement_satisfied")

    # 2) 仅有效医嘱、无正式报告且无 exam_master -> data_gap（不得仅凭医嘱认定已实施/合规）
    rows_no_rep = {
        ORDER_KEY: (
            {"order_id": "O1", "order_name": "胸部CT平扫", "order_status": "新开", "prescribed_datetime": "2026-08-05 09:00:00"},
        ),
        "exam_item_report": (),
    }
    snap2, mat2 = _session(("LX0609-06-01-03",), rows_no_rep, unavailable=frozenset({"exam_master"}))
    ev2 = evaluate_report_completeness(
        "LX0609-06-01-03",
        build_handbook_ledger(rule_ids=("LX0609-06-01-03",), snapshot=snap2, materials=mat2),
    )
    assert ev2.status == "data_gap"


@pytest.mark.asyncio
async def test_06_01_04_and_05_post_discharge_na_short_discharge_supplement_dedup_and_del03():
    # 1) 出院后才正式出具的报告 -> POST_DISCHARGE_NA（修复 exam_lab_window 误判 CONFLICT）
    proj_post = build_exam_lab_text_projection(
        rows_by_source={
            "exam_master": ({"exam_id": "E1", "exam_name": "胸部CT", "report_time": "2026-08-12 10:00:00", "exam_conclusion": "右肺结节。"},),
            "evaluation_context.horizon": ({"basis": "discharge_date", "horizon_date": "2026-08-10", "horizon_datetime": "2026-08-10 16:00:00"},),
        }
    )
    assert resolve_evaluation_window_state(
        projection=proj_post, event_time=datetime(2026, 8, 12, 10, 0, 0)
    ) is EvaluationWindowState.POST_DISCHARGE_NA

    # 2) 报告出具后 <24h 出院 -> 允许出院记录补充证明
    proj_short = build_exam_lab_text_projection(
        rows_by_source={
            "exam_master": ({"exam_id": "E1", "exam_name": "胸部CT", "report_time": "2026-08-10 10:00:00", "exam_conclusion": "右肺栓塞。"},),
            "discharge_record": ({"document_id": "DIS-1", "record_time": "2026-08-10 16:00:00", "record_content": "胸部CT示右肺栓塞，予低分子肝素抗凝，门诊随访。"},),
            "evaluation_context.horizon": ({"basis": "discharge_date", "horizon_date": "2026-08-10", "horizon_datetime": "2026-08-10 18:00:00"},),
        }
    )
    assert is_short_pre_discharge_window(projection=proj_short, event_time=datetime(2026, 8, 10, 10, 0, 0))
    assert len(proj_short.discharge_record_refs) == 1

    # 3) DEL-03：简短明确分析（“胸部CT示肺栓塞，予抗凝”）不被 MIN_OWN_CHARS=6 误否决；单纯摘录被拒
    proj_concise = apply_relevance_hints(
        build_exam_lab_text_projection(
            rows_by_source={
                "exam_master": ({"exam_id": "E1", "exam_name": "胸部CT", "report_time": "2026-08-10 10:00:00", "exam_conclusion": "右肺动脉栓塞。"},),
                "daily_course_record": ({"record_time": "2026-08-10 12:00:00", "record_content": "胸部CT示右肺动脉栓塞，予抗凝。"},),
            }
        ),
        {1: "positive"},
    )
    [c_ref] = list(proj_concise.course_times)
    client_concise = _StubLlmClient([{
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "docs": [{
            "event_position": 1,
            "course_doc_ref": c_ref,
            "quote_type": "management_linked",
            "course_fragment_ids": [f"{c_ref}:C1", f"{c_ref}:C2"],
            "basis_fragment_ids": [f"{c_ref}:C1"],
            "basis_relation": "same_finding",
            "report_fragment_id": "E1:R1",
        }],
    }])
    out_concise = await check_exam_finding_analysis(proj_concise, client_concise)
    assert out_concise.state == "ready" and out_concise.analysed_refs == {1: (c_ref,)}

    # 4) R2 P0-01：专项核验失败时不得无条件采信未经核实的主 LLM present 结论，恢复 specialty_unverified
    main_fact = ExamLabEventFact("LX0609-06-01-04", "applicable", "present", "not_relevant", ("D1",), ("R1", "D1"), 1)
    kept = apply_result_record((main_fact,), ResultRecordOutcome("failed", {}))
    assert kept[0].semantic_state == "specialty_unverified" and kept[0].course_doc_refs == ("D1",)


# =============================================================================
# 2. 细菌培养与常规检验（06-03-02/03/04/05/06）
# =============================================================================


def test_06_03_02_24h_candidate_window_and_hard_boundaries():
    assert CULTURE_TIME_LINK_MAX_SECONDS == 86400

    def _run_link(prescribed: str, sample_dt: str | None, report_dt: str):
        master: dict[str, Any] = {
            "test_id": "T1",
            "labtest_subject": "微生物实验室",
            "specimen": "痰",
            "report_datetime": report_dt,
        }
        if sample_dt is not None:
            master["specimen_collection_datetime"] = sample_dt
        rows = {
            ORDER_KEY: ({"order_id": "O1", "order_name": "痰一般细菌培养", "order_status": "新开", "prescribed_datetime": prescribed},),
            "labtest_master": (master,),
            "labtest_item_report": ({"test_id": "T1", "item_name": "*痰一般细菌培养及鉴定", "report_time": report_dt, "result": "无致病菌"},),
        }
        snap, mat = _session(("LX0609-06-03-02",), rows)
        ledger = build_handbook_ledger(rule_ids=("LX0609-06-03-02",), snapshot=snap, materials=mat)
        plan = build_culture_linkage_plan(ledger)
        updated = apply_culture_linkage_result(
            ledger, plan, {"surcharge_order_ids": [], "matches": [{"order_id": "O1", "report_id": "R1"}]}
        )
        return evaluate_report_completeness("LX0609-06-03-02", updated, horizon_basis="discharge")

    # 20 小时内（<=24h 候选搜索范围）唯一匹配 -> compliant
    assert _run_link("2026-08-01 08:00:00", "2026-08-02 04:00:00", "2026-08-04 10:00:00").status == "compliant"
    # 超过 24 小时（25h）-> fail-closed data_gap
    assert _run_link("2026-08-01 08:00:00", "2026-08-02 09:00:00", "2026-08-04 10:00:00").status == "data_gap"
    # 缺采样/申请时间（仅有 report_time）-> 严禁用 report_time 替代，保持 data_gap
    assert _run_link("2026-08-01 08:00:00", None, "2026-08-01 12:00:00").status == "data_gap"


@pytest.mark.asyncio
async def test_06_03_04_negative_culture_empty_course_not_source_empty():
    """修复 native_exam_lab_execution.py:4434-4442 未先判阴阳性即返回 source_empty 的倒置逻辑。"""
    rows = {
        "labtest_master": ({"test_id": "T1", "labtest_subject": "血培养", "report_datetime": "2026-08-10 10:00:00"},),
        "labtest_item_report": ({"test_id": "T1", "item_name": "血培养", "report_time": "2026-08-10 10:00:00", "result": "培养5天无细菌生长"},),
        "daily_course_record": (),
        "senior_course_record": (),
        "inpat_registration.discharge_horizon": ({"discharge_datetime": "2026-08-15 10:00:00"},),
    }
    scopes = {
        "labtest_master": _verified_scope("available", 1),
        "labtest_item_report": _verified_scope("available", 1),
        "daily_course_record": _unproven_scope("empty", 0),
        "senior_course_record": _unproven_scope("empty", 0),
    }
    snap, mat = _session(("LX0609-06-03-04",), rows, scopes=scopes)
    client = _StubLlmClient([{
        "schema_version": "lx0609-exam-lab-text-facts-v3",
        "facts": [{
            "rule_id": "LX0609-06-03-04",
            "applicability": "not_applicable",
            "semantic_state": "absent",
            "positive_state": "negative",
            "course_doc_positions": [],
        }],
    }])
    with _cdm_auto_context(rows, scopes):
        result = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=("LX0609-06-03-04",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=client,
            evidence_snapshot=snap,
            evidence_materials=mat,
            decision_rule_ids=("LX0609-06-03-04",),
        )
    red = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions, expected_rule_ids=("LX0609-06-03-04",),
        snapshot=snap, evidence_materials=mat,
    )[0]
    assert red.final_state.value == "not_applicable"
    assert red.reason_code != "source_empty"


def test_06_03_05_06_routine_lab_broad_signals_truncation_and_coverage_aware_auto_mode():
    # 1) 不含字面“血常规/尿常规”但写“血细胞分析 / 尿液分析”的门急诊转抄进入计划
    sources_signal = {
        "inpat_registration": (("REG-1", {"admission_datetime": "2026-08-01 08:00:00"}),),
        "evaluation_context.horizon": (("H-1", {"basis": "discharge_date", "horizon_date": "2026-08-10", "horizon_datetime": "2026-08-10 10:00:00"}),),
        "admission_record": (
            ("ADM-1", {"document_id": "ADM-1", "record_time": "2026-08-01 10:00:00", "record_content": "外院血细胞分析：WBC 6.5×10^9/L，Hb 132g/L；尿液分析：PRO(-)，BLD(-)。"}),
        ),
        "labtest_master": (),
        "labtest_item_report": (),
        "inpat_nondrug_order": (),
    }
    plan_blood = build_routine_transcription_plan(rule_id="LX0609-06-03-05", sources=sources_signal)
    plan_urine = build_routine_transcription_plan(rule_id="LX0609-06-03-06", sources=sources_signal)
    assert plan_blood is not None and len(plan_blood.candidates) == 1 and not plan_blood.truncated
    assert plan_urine is not None and len(plan_urine.candidates) == 1 and not plan_urine.truncated

    # 2) 自动模式下覆盖已证且同步了其他住院检验（非空表）但缺血常规 -> 放行 non_compliant；空检验表保持 data_gap 保护
    sources_other_lab = {
        "inpat_registration": (("REG-1", {"admission_datetime": "2026-08-01 08:00:00"}),),
        "evaluation_context.horizon": (("H-1", {"basis": "discharge_date", "horizon_date": "2026-08-10", "horizon_datetime": "2026-08-10 10:00:00"}),),
        "labtest_master": (("M-1", {"test_id": "T-BIO", "labtest_subject": "生化全项", "report_datetime": "2026-08-02 10:00:00"}),),
        "labtest_item_report.routine_panel": (("R-1", {"test_id": "T-BIO", "item_code": "ALT", "item_name": "谷丙转氨酶", "result": "25 U/L", "report_time": "2026-08-02 10:00:00"}),),
        "inpat_nondrug_order": (),
        "admission_record": (),
        "first_course_record": (),
        "daily_course_record": (),
        "senior_course_record": (),
    }
    scopes_ok = {
        "labtest_master": _verified_scope("available", 1),
        "labtest_item_report": _verified_scope("available", 1),
    }
    with _cdm_auto_context({"labtest_master": ({"test_id": "T-BIO"},)}, scopes_ok):
        ev_non = evaluate_routine_lab_presence(
            rule_id="LX0609-06-03-05", sources=sources_other_lab, lab_coverage_complete=True
        )
    assert ev_non.status == "non_compliant"

    sources_empty_lab = {
        **sources_other_lab,
        "labtest_master": (),
        "labtest_item_report.routine_panel": (),
    }
    with _cdm_auto_context({"labtest_master": ()}, {"labtest_master": _unproven_scope("empty", 0)}):
        ev_emp = evaluate_routine_lab_presence(
            rule_id="LX0609-06-03-05", sources=sources_empty_lab, lab_coverage_complete=False
        )
    assert ev_emp.status == "data_gap"


# =============================================================================
# 3. 危急值（#05 B：06-04-01 / 06-04-02）
# =============================================================================


@pytest.mark.asyncio
async def test_06_04_01_and_02_6h_boundary_unhandled_dedup_and_submit_time_fallback():
    # 1) 缺 record_time 但有有效 submit_datetime 的病程不再被静默丢弃
    stamp = _extract_doc_stamp({"submit_datetime": "2026-08-10 12:30:00"})
    assert stamp == datetime(2026, 8, 10, 12, 30, 0)

    # 2) 6h00m00s 合规 vs 6h00m01s 超时（01 违规，02 合规）
    def _cv_rows(disp_time: str | None):
        rows: dict[str, tuple[dict[str, Any], ...]] = {
            "labtest_item_report": ({
                "document_id": "LAB-K",
                "report_id": "REP-K",
                "item_name": "血钾",
                "result": "6.8",
                "abnormal_indicator": "PH",
                "report_time": "2026-08-10 10:00:00",
            },),
            "crisis_value_record": (
                ({
                    "document_id": "CV-1",
                    "report_id": "REP-K",
                    "crisis_value_item": "血钾",
                    "report_time": "2026-08-10 10:00:00",
                    "first_disposition_time": disp_time,
                    "disposition_time": disp_time,
                    "handle_measure": "予葡萄糖酸钙静推降钾治疗。",
                },)
                if disp_time is not None
                else ()
            ),
            "daily_course_record": (),
            "senior_course_record": (),
            "evaluation_context.horizon": ({"basis": "discharge_date", "horizon_date": "2026-08-12", "horizon_datetime": "2026-08-12 10:00:00"},),
        }
        return rows

    for disp_t, exp_01, exp_02 in (
        ("2026-08-10 16:00:00", "compliant", "compliant"),       # 6h00m00s
        ("2026-08-10 16:00:01", "non_compliant", "compliant"),   # 6h00m01s
    ):
        rows_b = _cv_rows(disp_t)
        snap_b, mat_b = _session(("LX0609-06-04-01", "LX0609-06-04-02"), rows_b)
        res_b = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            wrapper_rules=(),
            evidence_snapshot=snap_b,
            evidence_materials=mat_b,
            llm_client=None,
            decision_rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
        )
        reduced_b = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res_b.decisions,
            expected_rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            snapshot=snap_b,
            evidence_materials=mat_b,
        )
        statuses = {d.rule_id: d.final_state.value for d in reduced_b}
        assert statuses == {"LX0609-06-04-01": exp_01, "LX0609-06-04-02": exp_02}

    # 3) 覆盖已证确认完全无处置记录 -> 06-04-02 主责判违规，06-04-01 关联免重扣（not_applicable）
    rows_unhandled = _cv_rows(None)
    snap_u, mat_u = _session(("LX0609-06-04-01", "LX0609-06-04-02"), rows_unhandled)
    res_u = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
        wrapper_rules=(),
        evidence_snapshot=snap_u,
        evidence_materials=mat_u,
        llm_client=None,
        decision_rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
    )
    reduced_u = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_u.decisions,
        expected_rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
        snapshot=snap_u,
        evidence_materials=mat_u,
    )
    by_rule_u = {d.rule_id: d for d in reduced_u}
    facts_u = dict(res_u.customer_display_facts)
    assert by_rule_u["LX0609-06-04-02"].final_state.value == "non_compliant"
    assert by_rule_u["LX0609-06-04-01"].final_state.value == "not_applicable"
    assert facts_u["LX0609-06-04-01"]["linked_primary_rule_id"] == "LX0609-06-04-02"
    assert facts_u["LX0609-06-04-01"]["is_deduction_counted"] is False
    assert facts_u["LX0609-06-04-02"]["is_deduction_counted"] is True

    # 4) 覆盖未证 + 已成熟未处置 -> candidate_scope_incomplete（不再错报 source_empty）
    scopes_unproven = {
        "labtest_item_report": _verified_scope("available", 1),
        "crisis_value_record": _unproven_scope("empty", 0),
        "daily_course_record": _unproven_scope("empty", 0),
        "senior_course_record": _unproven_scope("empty", 0),
    }
    snap_p, mat_p = _session(("LX0609-06-04-01", "LX0609-06-04-02"), rows_unhandled, scopes=scopes_unproven)
    with _cdm_auto_context(rows_unhandled, scopes_unproven):
        res_p = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            wrapper_rules=(),
            evidence_snapshot=snap_p,
            evidence_materials=mat_p,
            llm_client=None,
            decision_rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
        )
    reduced_p = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_p.decisions,
        expected_rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
        snapshot=snap_p,
        evidence_materials=mat_p,
    )
    for d in reduced_p:
        assert d.final_state.value == "data_gap"
        assert d.reason_code == "candidate_scope_incomplete"


# =============================================================================
# 4. 抗菌药与化疗（#10 B：05-01-03、05-01-06；#11 B：05-02-01）
# =============================================================================


@pytest.mark.asyncio
async def test_05_01_03_cdm_auto_absent_restores_non_compliant_and_keeps_unknown_gap():
    base_rows = {
        "inpat_drug_order": ({
            "order_id": "ABX-1",
            "order_name": "注射用美罗培南",
            "drug_name": "注射用美罗培南",
            "generic_name": "美罗培南",
            "repeat_indicator": "长期",
            "order_type": "长期",
            "order_status": "执行",
            "prescribed_datetime": "2026-08-01 08:00:00",
            "plan_begin_datetime": "2026-08-01 08:00:00",
            "plan_end_datetime": "2026-08-05 08:00:00",
        },),
        "daily_course_record": ({
            "document_id": "DAY-3",
            "record_time": "2026-08-03 18:00:00",  # 用药后 58h（48-72h 窗内）
            "record_content": "今日查房患者一般情况可，继续抗感染治疗。",
        },),
        "senior_course_record": (),
        "evaluation_context.horizon": ({"basis": "discharge_date", "horizon_date": "2026-08-06", "horizon_datetime": "2026-08-06 10:00:00"},),
    }
    scopes_unproven = {
        "inpat_drug_order": _verified_scope("available", 1),
        "daily_course_record": _unproven_scope("available", 1),
        "senior_course_record": _unproven_scope("empty", 0),
    }
    scopes_proven = {
        "inpat_drug_order": _verified_scope("available", 1),
        "daily_course_record": _verified_scope("available", 1),
        "senior_course_record": _verified_scope("empty", 0),
    }
    snap_unproven, mat_unproven = _session(("LX0609-05-01-03",), base_rows, scopes=scopes_unproven)
    snap_proven, mat_proven = _session(("LX0609-05-01-03",), base_rows, scopes=scopes_proven)

    # 1a) R2 P0-03：覆盖未证时仅凭窗内 1 份无评价病程不得推定整窗无评价判违规 -> 严格 fail-closed data_gap
    client_absent_unproven = _StubLlmClient([{
        "schema_version": "lx0609-antimicrobial-effect-safety-facts-v2",
        "assertions": [{
            "row_index": 0,
            "target_index": 0,
            "effect_state": "absent",
            "safety_state": "absent",
            "quote": "",
            "target_quote": "",
        }],
    }])
    with _cdm_auto_context(base_rows, scopes_unproven):
        res_unproven = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-05-01-03",),
            wrapper_rules=(),
            evidence_snapshot=snap_unproven,
            evidence_materials=mat_unproven,
            llm_client=client_absent_unproven,
            decision_rule_ids=("LX0609-05-01-03",),
        )
    red_unproven = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_unproven.decisions, expected_rule_ids=("LX0609-05-01-03",),
        snapshot=snap_unproven, evidence_materials=mat_unproven,
    )[0]
    assert red_unproven.final_state.value == "data_gap"
    assert red_unproven.reason_code == "source_readiness_unproven"

    # 1b) R2 P0-03：全部病程来源覆盖已证明且 LLM 明确判 absent（仅写“继续抗感染治疗”）-> non_compliant
    client_absent_proven = _StubLlmClient([{
        "schema_version": "lx0609-antimicrobial-effect-safety-facts-v2",
        "assertions": [{
            "row_index": 0,
            "target_index": 0,
            "effect_state": "absent",
            "safety_state": "absent",
            "quote": "",
            "target_quote": "",
        }],
    }])
    with _cdm_auto_context(base_rows, scopes_proven):
        res_abs = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-05-01-03",),
            wrapper_rules=(),
            evidence_snapshot=snap_proven,
            evidence_materials=mat_proven,
            llm_client=client_absent_proven,
            decision_rule_ids=("LX0609-05-01-03",),
        )
    red_abs = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_abs.decisions, expected_rule_ids=("LX0609-05-01-03",),
        snapshot=snap_proven, evidence_materials=mat_proven,
    )[0]
    assert red_abs.final_state.value == "non_compliant"

    # 2) LLM 判 unknown（拆分 unknown vs absent）-> 即使覆盖已证仍保持 data_gap
    client_unk = _StubLlmClient([{
        "schema_version": "lx0609-antimicrobial-effect-safety-facts-v2",
        "assertions": [{
            "row_index": 0,
            "target_index": 0,
            "effect_state": "unknown",
            "safety_state": "unknown",
            "quote": "",
            "target_quote": "",
        }],
    }])
    with _cdm_auto_context(base_rows, scopes_proven):
        res_unk = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-05-01-03",),
            wrapper_rules=(),
            evidence_snapshot=snap_proven,
            evidence_materials=mat_proven,
            llm_client=client_unk,
            decision_rule_ids=("LX0609-05-01-03",),
        )
    red_unk = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_unk.decisions, expected_rule_ids=("LX0609-05-01-03",),
        snapshot=snap_proven, evidence_materials=mat_proven,
    )[0]
    assert red_unk.final_state.value == "data_gap"


@pytest.mark.asyncio
async def test_05_01_06_unlocks_auto_mode_when_coverage_proven_and_protects_when_unproven():
    rows = {
        "inpat_drug_order": ({
            "order_id": "SPEC-1",
            "order_name": "注射用美罗培南",
            "drug_name": "注射用美罗培南",
            "antibiotic_grade": "特殊使用级",
            "order_status": "执行",
            "prescribed_datetime": "2026-08-01 08:00:00",
            "plan_begin_datetime": "2026-08-01 08:00:00",
        },),
        "consultation_record": (),
        "daily_course_record": (),
        "senior_course_record": (),
        "evaluation_context.horizon": ({"basis": "discharge_date", "horizon_date": "2026-08-06", "horizon_datetime": "2026-08-06 10:00:00"},),
    }
    # 1) 覆盖已证 -> 自动模式解除死锁，放行 non_compliant
    scopes_proven = {
        "inpat_drug_order": _verified_scope("available", 1),
        "consultation_record": _verified_scope("empty", 0),
        "daily_course_record": _verified_scope("empty", 0),
        "senior_course_record": _verified_scope("empty", 0),
    }
    snap_ok, mat_ok = _session(("LX0609-05-01-06",), rows, scopes=scopes_proven)
    with _cdm_auto_context(rows, scopes_proven):
        res_ok = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-05-01-06",),
            wrapper_rules=(),
            evidence_snapshot=snap_ok,
            evidence_materials=mat_ok,
            llm_client=None,
            decision_rule_ids=("LX0609-05-01-06",),
        )
    red_ok = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_ok.decisions, expected_rule_ids=("LX0609-05-01-06",),
        snapshot=snap_ok, evidence_materials=mat_ok,
    )[0]
    assert red_ok.final_state.value == "non_compliant"

    # 2) 覆盖未证 -> 保留 data_gap 保护
    scopes_unproven = {
        "inpat_drug_order": _verified_scope("available", 1),
        "consultation_record": _unproven_scope("empty", 0),
        "daily_course_record": _unproven_scope("empty", 0),
        "senior_course_record": _unproven_scope("empty", 0),
    }
    snap_gap, mat_gap = _session(("LX0609-05-01-06",), rows, scopes=scopes_unproven)
    with _cdm_auto_context(rows, scopes_unproven):
        res_gap = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-05-01-06",),
            wrapper_rules=(),
            evidence_snapshot=snap_gap,
            evidence_materials=mat_gap,
            llm_client=None,
            decision_rule_ids=("LX0609-05-01-06",),
        )
    red_gap = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_gap.decisions, expected_rule_ids=("LX0609-05-01-06",),
        snapshot=snap_gap, evidence_materials=mat_gap,
    )[0]
    assert red_gap.final_state.value == "data_gap"


def test_05_02_01_chemotherapy_official_catalog_policy_and_boundaries():
    # 1) 院方正式化疗药品目录/化疗方案命中 -> applicable
    policy = ChemotherapyCatalogPolicy(
        official_drug_names=frozenset({"顺铂注射液", "紫杉醇注射液"}),
        include_targeted=False,
        include_immune=False,
        include_endocrine=False,
        targeted_drug_names=frozenset({"奥希替尼片"}),
    )
    r_official = classify_chemotherapy_order_eligibility(
        [{"order_id": "C1", "drug_name": "顺铂注射液", "order_category": "化疗用药"}],
        hospital_catalog=policy,
    )
    assert r_official.state == "applicable" and len(r_official.eligible_orders) == 1

    r_regimen = classify_chemotherapy_order_eligibility(
        [{"order_id": "C2", "drug_name": "奥沙利铂注射液", "chemotherapy_regimen": "FOLFOX方案"}],
        hospital_catalog=policy,
    )
    assert r_regimen.state == "applicable" and len(r_regimen.eligible_orders) == 1

    # 2) 普通抗肿瘤辅助用药（止吐/升白/辅助中成药）-> 排除
    r_adj = classify_chemotherapy_order_eligibility(
        [{"order_id": "A1", "drug_name": "盐酸昂丹司琼注射液", "drug_class": "抗肿瘤辅助用药"}],
        hospital_catalog=policy,
    )
    assert r_adj.state == "not_applicable" and len(r_adj.excluded_adjuvant_orders) == 1

    # 3) 靶向/免疫/内分泌默认不纳入，仅在院方政策明确纳入时核对
    targeted_orders = [{"order_id": "T1", "drug_name": "奥希替尼片", "therapy_type": "靶向治疗"}]
    r_targ_off = classify_chemotherapy_order_eligibility(targeted_orders, hospital_catalog=policy)
    assert r_targ_off.state == "not_applicable" and len(r_targ_off.excluded_optional_class_orders) == 1
    r_targ_on = classify_chemotherapy_order_eligibility(
        targeted_orders, hospital_catalog=policy, include_targeted=True
    )
    assert r_targ_on.state == "applicable" and len(r_targ_on.eligible_orders) == 1

    # 4) 仅写泛化“抗肿瘤”但无院方正式目录/化疗方案依据 -> applicability_evidence_insufficient（严禁靠关键词自行扩大）
    r_insuff = classify_chemotherapy_order_eligibility(
        [{"order_id": "U1", "drug_name": "某新型抗肿瘤药物", "drug_class": "抗肿瘤药"}],
        hospital_catalog=policy,
    )
    assert r_insuff.state == "applicability_evidence_insufficient" and len(r_insuff.unconfirmed_catalog_orders) == 1

    # 5) 普通非抗肿瘤药物 -> not_applicable
    assert classify_chemotherapy_order_eligibility(
        [{"order_id": "N1", "drug_name": "氯化钠注射液"}], hospital_catalog=policy
    ).state == "not_applicable"


@pytest.mark.asyncio
async def test_long_stay_five_rules_isolate_reason_window_and_paginate_without_truncation():
    """#91 P1 回归防线：长住院病例（>32 篇开单前病程 + 多事件）不得触发 source_truncated。

    1. 45 篇开单前病程（超 32 篇单批上限），真实检查原因写在第 3 篇（较早批，验证绝不静默丢文书）；
    2. 同一次调用同时评估 06-01-02 / 06-01-04 / 06-01-05 / 06-03-03 / 06-03-04：
       - 06-01-02 在独立无裁剪全局投影上按倒序分 2 批安全查完并命中第 3 篇原因 -> compliant；
       - 06-01-04/05 与 06-03-03/04 以 include_reason_window=False 隔离 06-01-02 全住院病程，
         仅消费各自报告后 24h 病程 -> 全部 compliant，0 项 source_truncated；
    3. 反例：单篇病程本身即超过 32000 字时仍 fail-closed 返回 data_gap / source_truncated（零静默截断）。
    """
    from datetime import timedelta

    adm = datetime(2026, 8, 1, 8, 0, 0)
    pre_courses: list[dict[str, Any]] = []
    for idx in range(45):
        stamp = adm + timedelta(hours=6 + idx * 12)
        body = (
            "患者反复咳嗽咳痰伴发热加重，拟完善胸部CT平扫明确肺部感染范围及病变性质。"
            if idx == 2
            else f"日常查房第{idx + 1}次：生命体征平稳，继续常规对症支持治疗。"
        )
        pre_courses.append(
            {
                "document_id": f"C-PRE-{idx + 1:02d}",
                "record_time": stamp.strftime("%Y-%m-%d %H:%M:%S"),
                "record_content": body,
            }
        )
    # 培养（第 20 天）及其 24h 内结果记录与分析病程
    culture_report_dt = adm + timedelta(days=19, hours=8)
    culture_course = {
        "document_id": "C-CUL-POST",
        "record_time": (culture_report_dt + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
        "record_content": "血培养回报检出大肠埃希菌阳性，结合发热及炎症指标升高考虑血流感染，予美罗培南抗感染治疗。",
    }
    # CT（第 25 天，晚于全部 45 篇开单前病程）及其 24h 内结果记录与分析病程
    ct_order_dt = adm + timedelta(days=24, hours=10)
    ct_report_dt = adm + timedelta(days=24, hours=12)
    ct_course = {
        "document_id": "C-CT-POST",
        "record_time": (ct_report_dt + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
        "record_content": "胸部CT示右肺下叶大片实变伴胸腔积液，结合发热及白细胞升高考虑社区获得性肺炎合并胸腔积液，予调整抗感染方案并动态复查。",
    }
    rows_long_stay: dict[str, tuple[dict[str, Any], ...]] = {
        "inpat_registration": ({"admission_datetime": adm.strftime("%Y-%m-%d %H:%M:%S")},),
        "evaluation_context.horizon": (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-08-30",
                "horizon_datetime": "2026-08-30 10:00:00",
            },
        ),
        ORDER_KEY: (
            {
                "order_id": "ORD-CT-LONG",
                "order_name": "胸部CT平扫",
                "order_status": "已完成",
                "prescribed_datetime": ct_order_dt.strftime("%Y-%m-%d %H:%M:%S"),
            },
            {
                "order_id": "ORD-CUL-LONG",
                "order_name": "血培养",
                "order_status": "已完成",
                "prescribed_datetime": (culture_report_dt - timedelta(hours=4)).strftime("%Y-%m-%d %H:%M:%S"),
            },
        ),
        "exam_master": (
            {
                "exam_id": "EX-CT-LONG",
                "order_id": "ORD-CT-LONG",
                "exam_type": "CT",
                "exam_name": "胸部CT平扫",
                "exam_time": (ct_order_dt + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
                "report_time": ct_report_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "exam_conclusion": "右肺下叶大片实变伴胸腔积液。",
            },
        ),
        "exam_item_report": (
            {
                "document_id": "R-CT-LONG",
                "exam_id": "EX-CT-LONG",
                "order_id": "ORD-CT-LONG",
                "exam_type": "CT",
                "exam_name": "胸部CT平扫",
                "report_time": ct_report_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "exam_conclusion": "右肺下叶大片实变伴胸腔积液。",
            },
        ),
        "labtest_master": (
            {
                "test_id": "LAB-CUL-LONG",
                "order_id": "ORD-CUL-LONG",
                "test_type": "血培养",
                "specimen_collection_datetime": (culture_report_dt - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
                "report_time": culture_report_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "result": "血培养阳性：检出大肠埃希菌。",
            },
        ),
        "labtest_item_report": (
            {
                "document_id": "R-CUL-LONG",
                "test_id": "LAB-CUL-LONG",
                "item_name": "血培养",
                "report_time": culture_report_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "result": "血培养阳性：检出大肠埃希菌。",
            },
        ),
        "daily_course_record": tuple([*pre_courses, culture_course, ct_course]),
    }

    class _LongStayClient:
        def __init__(self) -> None:
            self.reason_batches_seen = 0
            self.seen_course_markers: set[str] = set()

        async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
            # 1) 06-01-05 阳性临床相关性前置分类
            if "lx0609-exam-finding-relevance-v1" in prompt:
                return {
                    "choices": [{
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({
                            "schema_version": "lx0609-exam-finding-relevance-v1",
                            "events": [{"event_position": 1, "relevance": "related_abnormal"}],
                        }, ensure_ascii=False)},
                    }],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            # 2) 06-01-02 专项原因核对 / 06-01-04 专项结果核对 / 06-01-05 专项分析核对
            if "EVENTS_JSON=" in prompt:
                if "lx0609-exam-reason-check-v1" in prompt:
                    raw = prompt.split("EVENTS_JSON=", 1)[1].split("\n", 1)[0]
                    payload = json.loads(raw)
                    docs_out = []
                    for ev in payload["events"]:
                        for doc in ev["course_docs"]:
                            txt = doc["text"]
                            if "明确肺部感染范围及病变性质" in txt:
                                docs_out.append({
                                    "event_position": ev["event_position"],
                                    "course_doc_ref": doc["course_doc_ref"],
                                    "quote_type": "reason_stated",
                                    "quote": "拟完善胸部CT平扫明确肺部感染范围及病变性质",
                                })
                            else:
                                docs_out.append({
                                    "event_position": ev["event_position"],
                                    "course_doc_ref": doc["course_doc_ref"],
                                    "quote_type": "none",
                                    "quote": "",
                                })
                    return {
                        "choices": [{
                            "finish_reason": "stop",
                            "message": {"content": json.dumps({
                                "schema_version": "lx0609-exam-reason-check-v1",
                                "docs": docs_out,
                            }, ensure_ascii=False)},
                        }],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }
                if "lx0609-exam-result-record-v1" in prompt:
                    raw = prompt.split("EVENTS_JSON=", 1)[1].split("\n", 1)[0]
                    payload = json.loads(raw)
                    docs_out = []
                    for ev in payload["events"]:
                        for doc in ev["course_docs"]:
                            has_ct = "右肺下叶大片实变伴胸腔积液" in doc["text"]
                            docs_out.append({
                                "event_position": ev["event_position"],
                                "course_doc_ref": doc["course_doc_ref"],
                                "quote_type": "result_recorded" if has_ct else "none",
                                "quote": "胸部CT示右肺下叶大片实变伴胸腔积液" if has_ct else "",
                                "report_span": "右肺下叶大片实变伴胸腔积液" if has_ct else "",
                            })
                    return {
                        "choices": [{
                            "finish_reason": "stop",
                            "message": {"content": json.dumps({
                                "schema_version": "lx0609-exam-result-record-v1",
                                "docs": docs_out,
                            }, ensure_ascii=False)},
                        }],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }
                if "lx0609-exam-finding-analysis-v1" in prompt:
                    raw = prompt.split("EVENTS_JSON=", 1)[1].split("\n", 1)[0]
                    payload = json.loads(raw)
                    docs_out = []
                    for ev in payload["events"]:
                        for doc in ev["course_docs"]:
                            has_ana = "考虑社区获得性肺炎合并胸腔积液" in doc["text"]
                            docs_out.append({
                                "event_position": ev["event_position"],
                                "course_doc_ref": doc["course_doc_ref"],
                                "quote_type": "management_linked" if has_ana else "none",
                                "quote": "胸部CT示右肺下叶大片实变伴胸腔积液，结合发热及白细胞升高考虑社区获得性肺炎合并胸腔积液，予调整抗感染方案并动态复查。" if has_ana else "",
                                "report_span": "右肺下叶大片实变伴胸腔积液" if has_ana else "",
                            })
                    return {
                        "choices": [{
                            "finish_reason": "stop",
                            "message": {"content": json.dumps({
                                "schema_version": "lx0609-exam-finding-analysis-v1",
                                "docs": docs_out,
                            }, ensure_ascii=False)},
                        }],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }

            # 3) 主抽取调用
            template = json.loads(prompt.splitlines()[-1])
            course_lines = [
                line for line in prompt.splitlines() if line.startswith("[COURSE_DOC_POSITION=")
            ]
            pos_by_marker: dict[str, int] = {}
            for line in course_lines:
                pos_str = line.split("COURSE_DOC_POSITION=", 1)[1].split("|", 1)[0]
                pos = int(pos_str)
                if "明确肺部感染范围及病变性质" in line:
                    pos_by_marker["ct_reason"] = pos
                if "右肺下叶大片实变伴胸腔积液" in line:
                    pos_by_marker["ct_post"] = pos
                if "检出大肠埃希菌阳性" in line:
                    pos_by_marker["cul_post"] = pos
                if "日常查房第" in line:
                    self.seen_course_markers.add(line.split("日常查房第", 1)[1].split("次", 1)[0])
            for fact in template["facts"]:
                rid = fact["rule_id"]
                if rid == "LX0609-06-01-02":
                    self.reason_batches_seen += 1
                    if "ct_reason" in pos_by_marker:
                        fact.update(
                            applicability="applicable",
                            semantic_state="present",
                            positive_state="not_relevant",
                            course_doc_positions=[pos_by_marker["ct_reason"]],
                        )
                    else:
                        fact.update(
                            applicability="applicable",
                            semantic_state="absent",
                            positive_state="not_relevant",
                            course_doc_positions=[],
                        )
                elif rid == "LX0609-06-01-04":
                    fact.update(
                        applicability="applicable",
                        semantic_state="present",
                        positive_state="not_relevant",
                        course_doc_positions=[pos_by_marker["ct_post"]],
                    )
                elif rid == "LX0609-06-01-05":
                    fact.update(
                        applicability="applicable",
                        semantic_state="present",
                        positive_state="positive",
                        course_doc_positions=[pos_by_marker["ct_post"]],
                    )
                elif rid == "LX0609-06-03-03":
                    fact.update(
                        applicability="applicable",
                        semantic_state="present",
                        positive_state="not_relevant",
                        course_doc_positions=[pos_by_marker["cul_post"]],
                    )
                elif rid == "LX0609-06-03-04":
                    fact.update(
                        applicability="applicable",
                        semantic_state="present",
                        positive_state="positive",
                        course_doc_positions=[pos_by_marker["cul_post"]],
                    )
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": json.dumps(template, ensure_ascii=False)},
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            }

    rule_ids = (
        "LX0609-06-01-02",
        "LX0609-06-01-04",
        "LX0609-06-01-05",
        "LX0609-06-03-03",
        "LX0609-06-03-04",
    )
    snap, mat = _session(rule_ids, rows_long_stay, as_of_date="2026-08-30")
    client = _LongStayClient()
    result = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=rule_ids,
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=client,
        evidence_snapshot=snap,
        evidence_materials=mat,
        decision_rule_ids=rule_ids,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions,
        expected_rule_ids=rule_ids,
        snapshot=snap,
        evidence_materials=mat,
    )
    canonical = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": rid} for rid in rule_ids],
        execution_results=[],
        reduced_decisions=reduced,
        customer_display_facts=result.customer_display_facts,
        audit_context={"evidence_snapshot": snap, "evidence_materials": mat},
    )
    by_rule = {item["rule_id"]: item for item in canonical}
    for rid in rule_ids:
        assert by_rule[rid]["status"] == "compliant", f"{rid} -> {by_rule[rid]}"
        assert by_rule[rid]["reason_code"] != "source_truncated"
    # 06-01-02 实际走完第 1 批（最近 32 篇）并翻页到第 2 批（含第 3 篇原因），证明绝无静默截断。
    assert client.reason_batches_seen == 2

    # 反例：单篇病程本身即超过 32000 字上限 -> 仍严格 fail-closed 为 data_gap / source_truncated
    oversized_rows = {
        **rows_long_stay,
        "daily_course_record": (
            {
                "document_id": "C-GIANT",
                "record_time": (adm + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
                "record_content": "长病程正文。" + "甲" * 35000,
            },
        ),
    }
    snap_ov, mat_ov = _session(("LX0609-06-01-02",), oversized_rows, as_of_date="2026-08-30")
    res_ov = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=("LX0609-06-01-02",),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=_LongStayClient(),
        evidence_snapshot=snap_ov,
        evidence_materials=mat_ov,
        decision_rule_ids=("LX0609-06-01-02",),
    )
    red_ov = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_ov.decisions,
        expected_rule_ids=("LX0609-06-01-02",),
        snapshot=snap_ov,
        evidence_materials=mat_ov,
    )[0]
    assert (red_ov.final_state.value, red_ov.reason_code) == ("data_gap", "source_truncated")
