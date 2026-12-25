"""MEDQC-460-ALTERNATIVE-EVIDENCE-FIX-01-R2 永久回归测试：
锁定 P0-1 不同检查部位/大范围与局部器官阻断、P0-2 不同/复合/未知 MRI 序列保护、
P1-3 复用 #253 正式状态分类器与未撤销/未作废状态一致性（全部通过正式规则执行链路验证）。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as case_material
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_snapshot_provider import build_luxian_0609_evidence_read_session
from app.services.luxian_0609.exam_trigger_absence import (
    classify_exam_order_status,
    classify_exam_report_status,
)
from app.services.luxian_0609.exam_unique_event_matching import resolve_unlinked_exam_events_with_llm
from app.services.luxian_0609.handbook_exam_lab import (
    build_handbook_ledger,
    evaluate_report_completeness,
)
from app.services.luxian_0609.native_exam_lab_execution import execute_luxian_0609_native_exam_lab_rules
from app.services.luxian_0609.canonical_result_finalizer import finalize_luxian_0609_reduced_customer_result
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
from app.services.material_review import material_review


class _StubLLM:
    def __init__(self, payload: Mapping[str, Any]):
        self._payload = payload
        self.calls: int = 0
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        self.prompts.append(prompt)
        return {
            "choices": [
                {
                    "message": {"content": json.dumps(self._payload, ensure_ascii=False)},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130},
        }


def _build_060103_rows(
    order_name: str,
    report_name: str,
    *,
    order_status: str = "已执行",
    report_status: str = "已审核",
    report_datetime: str | None = "2026-10-10 11:00:00",
    exam_datetime: str | None = "2026-10-10 10:00:00",
    canceled_datetime: str | None = None,
    order_id: str = "ORD-R2-1",
    exam_id: str = "EX-R2-1",
    report_order_id: str | None = None,
    document_status: str | None = None,
    report_body: str = "影像所见：检查部位形态结构正常，未见明显异常密度或信号影。诊断意见：未见明显异常。",
) -> dict[str, list[dict[str, Any]]]:
    ord_row: dict[str, Any] = {
        "institute_id": "INST-R2",
        "patient_id": "PAT-R2",
        "visit_id": "VIS-R2",
        "order_id": order_id,
        "order_name": order_name,
        "order_status": order_status,
        "prescribed_datetime": "2026-10-10 09:00:00",
    }
    if canceled_datetime is not None:
        ord_row["canceled_datetime"] = canceled_datetime

    master_row: dict[str, Any] = {
        "institute_id": "INST-R2",
        "patient_id": "PAT-R2",
        "visit_id": "VIS-R2",
        "exam_id": exam_id,
        "exam_name": report_name,
        "report_status": report_status,
    }
    report_row: dict[str, Any] = {
        "institute_id": "INST-R2",
        "patient_id": "PAT-R2",
        "visit_id": "VIS-R2",
        "exam_id": exam_id,
        "exam_name": report_name,
        "report_status": report_status,
        "description": report_body,
        "impression": "未见明显异常。",
    }
    if exam_datetime is not None:
        master_row["exam_datetime"] = exam_datetime
        report_row["exam_datetime"] = exam_datetime
    if report_datetime is not None:
        master_row["report_datetime"] = report_datetime
        report_row["report_datetime"] = report_datetime
    if report_order_id is not None:
        master_row["order_id"] = report_order_id
        report_row["order_id"] = report_order_id
    if document_status is not None:
        master_row["document_status"] = document_status
        report_row["document_status"] = document_status

    return {
        "inpat_nondrug_order.exam_lab_order": [ord_row],
        "exam_master": [master_row],
        "exam_item_report": [report_row],
        "admission_record": [],
        "discharge_record": [],
        "first_course_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
    }


def _eval_handbook_060103(rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]]):
    def reader(**kw: Any) -> SnapshotSourceRows:
        sk = kw["source_key"]
        return SnapshotSourceRows.create(
            source_key=sk,
            rows=rows_by_source.get(sk, ()),
            truncated=False,
            limit_rows=300,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-06-01-03",),
        institute_id="INST-R2",
        patient_id="PAT-R2",
        visit_id="VIS-R2",
        source_schema="cdm",
        created_at="2026-10-12T10:00:00+08:00",
        evaluation_as_of_date="2026-10-12",
        row_reader=reader,
    )
    ledger = build_handbook_ledger(
        rule_ids=("LX0609-06-01-03",),
        snapshot=session.snapshot,
        materials=session.materials,
    )
    evaluation = evaluate_report_completeness(
        "LX0609-06-01-03",
        ledger,
        horizon_basis="discharge_datetime",
    )
    return session, ledger, evaluation


async def _eval_full_native_060103(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    llm_client: Any = None,
):
    sources = {
        k: auto_scope.describe_source(
            tuple(rows[0].keys()) if rows else ("institute_id", "patient_id", "visit_id"),
            rows,
            status="structure_ready",
        )
        for k, rows in rows_by_source.items()
    }
    state = {
        "tables": {k: list(v) for k, v in rows_by_source.items()},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": sources,
            "publication": {"status": "metadata_unavailable", "rows": {}},
        },
    }

    def reader(**kw: Any) -> SnapshotSourceRows:
        sk = kw["source_key"]
        return SnapshotSourceRows.create(
            source_key=sk,
            rows=rows_by_source.get(sk, ()),
            truncated=False,
            limit_rows=300,
        )

    with case_material.activate(state), material_review():
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-06-01-03",),
            institute_id="INST-R2",
            patient_id="PAT-R2",
            visit_id="VIS-R2",
            source_schema="cdm",
            created_at="2026-10-12T10:00:00+08:00",
            evaluation_as_of_date="2026-10-12",
            row_reader=reader,
        )
        exec_res = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=("LX0609-06-01-03",),
            decision_rule_ids=("LX0609-06-01-03",),
            wrapper_rules=(),
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=llm_client,
        )
        reduced, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-06-01-03",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(exec_res.customer_display_facts).get("LX0609-06-01-03"),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    return exec_res, reduced, final


# =============================================================================
# 1. Codex 7 项独立反例（CE01-CE07）+ 2 项正向对照（正式台账 + 完整原生执行双验证）
# =============================================================================


@pytest.mark.unit
@pytest.mark.parametrize(
    ("code", "order_name", "report_name", "ost", "rst", "doc_st", "expected_handbook_status", "expected_events", "expected_material_review_status"),
    [
        ("CE01", "肝脏CT平扫", "脾脏CT平扫", "已执行", "已审核", None, "data_gap", 2, "data_gap"),
        ("CE02", "肝脏CT平扫", "胆囊CT平扫", "已执行", "已审核", None, "data_gap", 2, "data_gap"),
        ("CE03", "上腹部CT平扫", "胆囊CT平扫", "已执行", "已审核", None, "data_gap", 2, "data_gap"),
        ("POS01", "胸部CT平扫", "胸部CT平扫", "已执行", "已审核", None, "compliant", 1, "compliant"),
        ("CE04", "头颅MRI DWI", "头颅MRI SWI", "已执行", "已审核", None, "data_gap", 2, "data_gap"),
        ("CE05", "头颅MRI DWI", "头颅MRI PWI", "已执行", "已审核", None, "data_gap", 2, "data_gap"),
        ("POS02", "头颅MRI DWI", "头颅MRI DWI", "已执行", "已审核", None, "compliant", 1, "compliant"),
        ("CE06", "胸部CT平扫", "胸部CT平扫", "未撤销", "已审核", None, "compliant", 1, "compliant"),
        ("CE07", "胸部CT平扫", "胸部CT平扫", "已执行", "未作废", None, "compliant", 1, "data_gap"),
        ("CE07-audited", "胸部CT平扫", "胸部CT平扫", "已执行", "未作废", "已审核", "compliant", 1, "compliant"),
    ],
)
@pytest.mark.asyncio
async def test_codex_seven_counterexamples_and_positive_controls(
    code: str,
    order_name: str,
    report_name: str,
    ost: str,
    rst: str,
    doc_st: str | None,
    expected_handbook_status: str,
    expected_events: int,
    expected_material_review_status: str,
) -> None:
    rows = _build_060103_rows(
        order_name, report_name, order_status=ost, report_status=rst, document_status=doc_st
    )
    _, ledger, evaluation = _eval_handbook_060103(rows)
    assert len(ledger.events["exam"]) == expected_events, code
    assert evaluation.status == expected_handbook_status, code

    # 同步验证完整原生执行链路（含 material_review + finalizer，与 #253 CE-R2-03/04 语义一致）
    _, reduced, final = await _eval_full_native_060103(rows, llm_client=None)
    assert reduced.final_state.value == expected_material_review_status, code
    assert final["status"] == expected_material_review_status, code


# =============================================================================
# 2. P0-1 部位分层：同器官 / 不同器官 / 大范围与局部 / 侧别 / 复合部位 + 受控 LLM 保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.parametrize(
    ("order_name", "report_name", "expected_status"),
    [
        # 同器官与明确医学同义 -> 正常无编号关联
        ("肝脏CT平扫", "肝脏CT平扫", "compliant"),
        ("头颅MRI平扫", "颅脑MRI平扫", "compliant"),
        ("肝胆胰脾CT平扫", "肝胆胰脾CT平扫", "compliant"),
        ("左膝关节MRI平扫", "左膝MRI平扫", "compliant"),
        ("双肺CT平扫", "双肺CT平扫", "compliant"),
        # 不同器官（跨大区内部同样严格阻断）
        ("肾脏CT平扫", "膀胱CT平扫", "data_gap"),
        ("肾脏CT平扫", "肾上腺CT平扫", "data_gap"),
        ("甲状腺CT平扫", "喉部CT平扫", "data_gap"),
        ("子宫MRI平扫", "直肠MRI平扫", "data_gap"),
        ("垂体MRI平扫", "脑干MRI平扫", "data_gap"),
        ("腮腺CT平扫", "下颌CT平扫", "data_gap"),
        # 大范围医嘱 vs 局部器官报告 -> 范围不足，硬阻断
        ("上腹部CT平扫", "肝脏CT平扫", "data_gap"),
        ("泌尿系CT平扫", "肾脏CT平扫", "data_gap"),
        ("盆腔MRI平扫", "前列腺MRI平扫", "data_gap"),
        ("全腹部CT平扫", "上腹部CT平扫", "data_gap"),
        # 局部器官医嘱 vs 包含大范围报告 -> 绝不直接等价（无 LLM 时保留 data_gap）
        ("肝脏CT平扫", "上腹部CT平扫", "data_gap"),
        # 侧别与复合部位保护
        ("左膝关节MRI平扫", "右膝关节MRI平扫", "data_gap"),
        ("左肺CT平扫", "双肺CT平扫", "data_gap"),
        ("胸部+上腹部CT平扫", "胸部CT平扫", "data_gap"),
        ("肝胆胰脾CT平扫", "肝脏CT平扫", "data_gap"),
    ],
)
def test_p0_1_anatomical_region_and_organ_protection_matrix(
    order_name: str,
    report_name: str,
    expected_status: str,
) -> None:
    rows = _build_060103_rows(order_name, report_name)
    _, _, evaluation = _eval_handbook_060103(rows)
    assert evaluation.status == expected_status


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p0_1_llm_cannot_override_hard_organ_conflict_but_can_verify_macro_inclusion() -> None:
    # 1) 明确不同器官（CE01）及大范围对局部器官（CE03）：即使 LLM 返回 equivalent=true 也绝不调用且不得放行
    for order_name, report_name in (("肝脏CT平扫", "脾脏CT平扫"), ("上腹部CT平扫", "胆囊CT平扫")):
        rows = _build_060103_rows(order_name, report_name)
        stub = _StubLLM({"results": [{"pair_id": "P1", "equivalent": True}]})
        _, reduced, final = await _eval_full_native_060103(rows, llm_client=stub)
        assert stub.calls == 0
        assert reduced.final_state.value == "data_gap"
        assert final["status"] == "data_gap"

    # 2) 局部器官医嘱 vs 包含大范围报告（肝脏CT平扫 vs 上腹部CT平扫）：
    #    无 LLM 时不直接关联；受控 LLM 确认覆盖后才放行 compliant
    rows_inc = _build_060103_rows(
        "肝脏CT平扫",
        "上腹部CT平扫",
        report_body="影像所见：肝脏形态大小正常，实质密度均匀，胆囊胰腺脾脏未见异常。",
    )
    stub_ok = _StubLLM({"results": [{"pair_id": "P1", "equivalent": True}]})
    _, reduced_ok, final_ok = await _eval_full_native_060103(rows_inc, llm_client=stub_ok)
    assert stub_ok.calls == 1
    assert reduced_ok.final_state.value == "compliant"
    assert final_ok["status"] == "compliant"

    stub_no = _StubLLM({"results": [{"pair_id": "P1", "equivalent": False}]})
    _, reduced_no, _ = await _eval_full_native_060103(rows_inc, llm_client=stub_no)
    assert stub_no.calls == 1
    assert reduced_no.final_state.value == "data_gap"


# =============================================================================
# 3. P0-2 MRI 序列与检查方式：同序列 / 不同序列 / 复合序列 / 未知序列 / 既有方式保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.parametrize(
    ("order_name", "report_name", "report_body", "expected_status"),
    [
        # 同序列
        ("头颅MRI DWI", "头颅MRI DWI", "DWI示双侧大脑半球未见明显高信号影。", "compliant"),
        ("头颅MRI SWI", "头颅MRI SWI", "SWI未见微出血灶。", "compliant"),
        ("头颅MRI MRS", "头颅MRI MRS", "MRS波谱分析未见异常峰。", "compliant"),
        # 不同 MRI 序列严格阻断
        ("头颅MRI DWI", "头颅MRI SWI", "SWI未见微出血灶。", "data_gap"),
        ("头颅MRI DWI", "头颅MRI PWI", "PWI灌注对称。", "data_gap"),
        ("头颅MRI DWI", "头颅MRI MRS", "MRS波谱分析正常。", "data_gap"),
        ("头颅MRI DWI", "头颅MRI DTI", "DTI白质纤维束走行正常。", "data_gap"),
        ("头颅MRI SWI", "头颅MRI FLAIR", "FLAIR序列未见异常高信号。", "data_gap"),
        # 未知 MRI 序列绝不归为同一 special
        ("头颅MRI QSM", "头颅MRI DWI", "DWI未见弥散受限。", "data_gap"),
        ("头颅MRI QSM", "头颅MRI QSM", "QSM定量磁化率成像未见异常。", "compliant"),
        # 复合检查序列：报告明确包含且有证据时放行；反之报告缺医嘱序列严格阻断
        ("头颅MRI DWI", "头颅MRI平扫+DWI", "平扫及DWI序列示脑实质未见弥散受限高信号。", "compliant"),
        ("头颅MRI DWI", "头颅MRI DWI+SWI", "DWI未见弥散受限，SWI未见微出血。", "compliant"),
        ("头颅MRI DWI+SWI", "头颅MRI DWI", "DWI未见弥散受限。", "data_gap"),
        # 保留既有平扫/增强/平扫+增强/CTA/MRA/MRV/MRCP 保护
        ("胸部CT平扫", "胸部CT增强", "增强扫描未见异常强化。", "data_gap"),
        ("胸部CT平扫", "胸部CT平扫+增强", "平扫及增强未见异常。", "data_gap"),
        ("头颅MRA", "头颅MRV", "MRV静脉窦显影良好。", "data_gap"),
        ("上腹部MRI MRCP", "上腹部MRI平扫", "平扫未见异常。", "data_gap"),
        ("冠脉CTA", "胸部CT平扫", "平扫未见异常。", "data_gap"),
    ],
)
def test_p0_2_mri_sequence_and_protocol_protection_matrix(
    order_name: str,
    report_name: str,
    report_body: str,
    expected_status: str,
) -> None:
    rows = _build_060103_rows(order_name, report_name, report_body=report_body)
    _, _, evaluation = _eval_handbook_060103(rows)
    assert evaluation.status == expected_status


# =============================================================================
# 4. P1-3 状态一致性：复用 #253 正式状态分类器 & 严格区分未撤销/未作废边界
# =============================================================================


@pytest.mark.unit
@pytest.mark.parametrize(
    ("ost", "rst", "doc_st", "report_dt", "cancel_dt", "expected_status", "expected_events"),
    [
        # 未撤销/未作废不误判为撤销/作废（兼具正式审核态时正常关联）
        ("未撤销", "已审核", None, "2026-10-10 11:00:00", None, "compliant", 1),
        ("未取消", "已审核", None, "2026-10-10 11:00:00", None, "compliant", 1),
        ("已执行", "未作废", "已审核", "2026-10-10 11:00:00", None, "compliant", 1),
        ("已执行", "未删除", "已发布", "2026-10-10 11:00:00", None, "compliant", 1),
        # “未作废”绝不能单独证明报告已审核：缺少 report_datetime 时不得放行合规
        ("已执行", "未作废", None, None, None, "data_gap", 2),
        # 真实作废/草稿/未知报告状态必须阻断关联
        ("已执行", "已作废", None, "2026-10-10 11:00:00", None, "data_gap", 2),
        ("已执行", "已删除", None, "2026-10-10 11:00:00", None, "data_gap", 2),
        ("已执行", "草稿", None, "2026-10-10 11:00:00", None, "data_gap", 2),
        ("已执行", "待审核", None, "2026-10-10 11:00:00", None, "data_gap", 2),
        ("已执行", "自定义未知态", None, "2026-10-10 11:00:00", None, "data_gap", 2),
        # 医嘱状态冲突（如已执行 + 有效取消时间）必须阻断无编号自动关联
        ("已执行", "已审核", None, "2026-10-10 11:00:00", "2026-10-10 09:30:00", "data_gap", 2),
        # 未知医嘱状态不得自动关联
        ("未知医嘱状态", "已审核", None, "2026-10-10 11:00:00", None, "data_gap", 2),
    ],
)
def test_p1_3_status_classification_reuses_253_semantics_consistently(
    ost: str,
    rst: str,
    doc_st: str | None,
    report_dt: str | None,
    cancel_dt: str | None,
    expected_status: str,
    expected_events: int,
) -> None:
    # 先校验 #253 状态分类器基线语义与新模块 _row_has_cancel_or_execution_conflict 一致性
    from app.services.luxian_0609.exam_unique_event_matching import _row_has_cancel_or_execution_conflict

    assert classify_exam_order_status({"order_status": "未撤销"}) == "not_cancelled"
    assert classify_exam_order_status({"order_status": "已撤销"}) == "cancelled"
    assert classify_exam_report_status({"report_status": "未作废"}) == "not_void"
    assert classify_exam_report_status({"report_status": "已作废"}) == "void"
    assert _row_has_cancel_or_execution_conflict({"order_status": "未撤销"}, is_report=False) is False
    assert _row_has_cancel_or_execution_conflict({"report_status": "未作废"}, is_report=True) is False
    assert _row_has_cancel_or_execution_conflict({"order_status": "已撤销"}, is_report=False) is True
    assert _row_has_cancel_or_execution_conflict({"report_status": "已作废"}, is_report=True) is True

    rows = _build_060103_rows(
        "胸部CT平扫",
        "胸部CT平扫",
        order_status=ost,
        report_status=rst,
        document_status=doc_st,
        report_datetime=report_dt,
        canceled_datetime=cancel_dt,
    )
    _, ledger, evaluation = _eval_handbook_060103(rows)
    assert len(ledger.events["exam"]) == expected_events
    assert evaluation.status == expected_status


@pytest.mark.unit
def test_p1_3_not_cancelled_order_alone_does_not_prove_executed() -> None:
    """“未撤销”不能单独证明医嘱已执行（缺报告且无执行证据时不按已执行缺报误罚）。"""
    rows = {
        "inpat_nondrug_order.exam_lab_order": [
            {
                "institute_id": "INST-R2",
                "patient_id": "PAT-R2",
                "visit_id": "VIS-R2",
                "order_id": "ORD-NC-ONLY",
                "order_name": "胸部CT平扫",
                "order_status": "未撤销",
                "prescribed_datetime": "2026-10-10 09:00:00",
            }
        ],
        "exam_master": [],
        "exam_item_report": [],
        "admission_record": [],
        "discharge_record": [],
        "first_course_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    _, ledger, evaluation = _eval_handbook_060103(rows)
    assert len(ledger.events["exam"]) == 1
    assert ledger.events["exam"][0].excluded is False
    assert ledger.events["exam"][0].performed is False
    assert evaluation.status != "non_compliant"
