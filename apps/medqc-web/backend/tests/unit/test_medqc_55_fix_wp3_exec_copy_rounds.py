"""MEDQC-55-RULES-BUSINESS-FIX-01 WP3 永久回归测试。

覆盖：
- T12：肿瘤病理执行器 UnboundLocalError 修复 + 单规则/规则族异常隔离（绝不伪装为 data_gap、绝不连带污染同族规则）
- T02 / T06 / T07 / T09：病理编号前缀与既往史边界、化疗途径同义词、提前开立次日给药、作废/草稿病理报告过滤
- C04 / C05：12-01-02 全文相同模板不被粗筛清空、正文首行时间专项表单保留 LLM 保护
- C01 / C02 / C03 / C06：非查房告知单与未查房说明过滤、病重零记录超时、病危变化超时、诊断不可用/截断不抹去主诉超长
- B01 / SC08：02-01-01/02 拟请/否定/仅作者职称不计查房、01-02-01 首程首次有效提交时间优先且拒绝最后重提冒充
- P08 / H05 / H06 / H09 / H10：术前查看否定与计划、术后今日术者语境、术后否定不跳 LLM、上级表 absent 不改缺字段、已撤回手术勾选一致性
- J06 / J08：两次明确变更不共用一对交接文书、病程晚写不覆盖正式班次 shift_time
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any, Mapping
import pytest

from app.services import case_material_snapshot
from app.services.material_review import material_review
from app.services.luxian_0609.basic_timeliness_facts import (
    CourseRoundRole,
    classify_course_round_role_detail,
    resolve_document_completion_time_scheme_b,
)
from app.services.luxian_0609.course_quality.rule_007 import _is_round_record
from app.services.luxian_0609.course_quality.rules_016_017 import (
    _assess_copy,
    _assess_copy_with_special_form_llm,
)
from app.services.luxian_0609.course_row_material import (
    is_non_round_notice_or_unperformed_course,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    EvidenceState,
    QcDirection,
)
from app.services.luxian_0609.engine import (
    FamilyExecutionContext,
    FamilyExecutionSuccess,
    Luxian0609ExecutionEngine,
)
from app.services.luxian_0609.evidence_snapshot import (
    EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
    Luxian0609EvidenceSnapshot,
    SourceCompleteness,
    SourceObservation,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.execution_contract import FamilyExecutionEnvelope
from app.services.luxian_0609.executor_registry import (
    ExecutorRegistration,
    Luxian0609ExecutorRegistry,
)
from app.services.luxian_0609.extended_document.physician_handoff import (
    evaluate_physician_handoff,
)
from app.services.luxian_0609.extended_document.postoperative_family import (
    _body_has_negated_or_planned_round_cue,
    _row_has_surgeon_round_clue,
    execute_postoperative_family,
)
from app.services.luxian_0609.malignancy_fact import build_malignancy_sources
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.native_execution import build_luxian_0609_native_result
from app.services.luxian_0609.native_preop_content_execution import (
    _body_named_surgeon_viewing,
    _has_substantive_preop_viewing_body,
)
from app.services.luxian_0609.native_tumor_pathology_execution import (
    SourceMaterial,
    _chemotherapy_route_matches,
    _find_course_citing_pathology_id_and_conclusion,
    execute_luxian_0609_native_tumor_pathology_rules,
)
from app.services.luxian_0609.rule_contracts import load_luxian_0609_rule_contracts
from app.services.luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY,
    CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY,
    SourceEvidenceUnavailable,
)
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.luxian_0609.source_registry import SOURCE_REGISTRY_VERSION


def _complete_scope(rows: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> dict[str, Any]:
    return {
        "status": "available" if rows else "empty",
        "coverage": "complete",
        "publication": "verified",
        "can_judge_clinical_absence": True,
    }


def _unknown_scope(rows: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> dict[str, Any]:
    return {
        "status": "available" if rows else "empty",
        "coverage": "unknown",
        "publication": "receipt_unverified",
        "can_judge_clinical_absence": False,
    }


class _StaticJsonLLM:
    def __init__(self, payload: Mapping[str, Any]) -> None:
        self.payload = payload
        self.calls: list[str] = []

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls.append(prompt)
        content = json.dumps(self.payload, ensure_ascii=False)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        }


# ---------------------------------------------------------------------------
# 1. T12: UnboundLocalError & 规则族异常隔离
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t12_chemo_empty_sources_no_unbound_local_error_and_sibling_isolation(monkeypatch):
    """T12: 空医嘱/空诊断下 05-02-01 不再触发 UnboundLocalError，且单规则异常不连带污染同族兄弟规则。"""
    rules = (
        "LX0609-05-02-01",
        "LX0609-06-02-01",
        "LX0609-06-02-02",
        "LX0609-06-02-03",
        "LX0609-08-01-04",
    )

    def read(*, source_key: str, **_kwargs: Any):
        rows = [{"discharge_datetime": "2026-12-07 10:00:00"}] if source_key == CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY else []
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=100,
            material_scope=_complete_scope(rows),
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=rules,
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        evaluation_as_of_date="2026-12-10",
        row_reader=read,
    )
    with material_review():
        res = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=rules,
            wrapper_rules=[{"rule_id": r} for r in rules],
            evidence_payload=None,
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            llm_client=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=rules,
        )
    by_rule = {d.rule_id: d for d in res.decisions}
    assert set(by_rule) == set(rules)
    assert all(d.evidence_state is not EvidenceState.TECHNICAL_ERROR for d in by_rule.values())

    # 注入单规则程序异常：仅出错规则返回 technical_error(executor_exception)，不伪装为 data_gap，且不污染兄弟规则
    from app.services.luxian_0609 import native_tumor_pathology_execution as mod

    orig = mod._execute_single_tumor_pathology_rule

    async def _faulty(*args: Any, **kwargs: Any):
        if kwargs.get("rule_id") == "LX0609-05-02-01":
            raise RuntimeError("simulated single-rule crash")
        return await orig(*args, **kwargs)

    monkeypatch.setattr(mod, "_execute_single_tumor_pathology_rule", _faulty)
    with material_review():
        isolated = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=rules,
            wrapper_rules=[{"rule_id": r} for r in rules],
            evidence_payload=None,
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
            llm_client=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=rules,
        )
    iso_by_rule = {d.rule_id: d for d in isolated.decisions}
    assert iso_by_rule["LX0609-05-02-01"].evidence_state is EvidenceState.TECHNICAL_ERROR
    assert iso_by_rule["LX0609-05-02-01"].reason_code == "executor_exception"
    for sibling in rules[1:]:
        assert iso_by_rule[sibling].evidence_state is not EvidenceState.TECHNICAL_ERROR


@pytest.mark.asyncio
async def test_t12_engine_isolates_multi_rule_family_exception_per_rule():
    """T12: engine.py 在多规则族抛未捕获异常时按单规则隔离恢复，避免连带污染健康规则。"""
    snapshot = Luxian0609EvidenceSnapshot.create(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=(
            SourceObservation.create(
                source_key="surgery_record",
                query_state=QueryStatus.AVAILABLE,
                completeness=SourceCompleteness.COMPLETE,
                record_count=1,
                query_version="snapshot-provider-surgery_record-v2",
                snapshot_ref="sha256:" + "a" * 64,
            ),
        ),
        facts=(),
        document_refs=(),
        created_at="2026-12-10T00:00:00+00:00",
    )

    @dataclass
    class _PartialBoomExecutor:
        async def evaluate(self, context: FamilyExecutionContext) -> FamilyExecutionEnvelope:
            if "LX0609-05-02-01" in context.selected_rule_ids:
                raise RuntimeError("boom in 05-02-01 only")
            return FamilyExecutionEnvelope(
                results=tuple(
                    build_luxian_0609_native_result(
                        rule_id=rid,
                        final_state="compliant",
                        finding_kind="ok",
                        reason_code="requirement_satisfied",
                    )
                    for rid in context.selected_rule_ids
                ),
                planned_rule_ids=context.selected_rule_ids,
            )

    selected = ("LX0609-05-02-01", "LX0609-06-02-01")
    contracts = tuple(
        c for c in load_luxian_0609_rule_contracts() if c.rule_id in set(selected)
    )
    registry = Luxian0609ExecutorRegistry(
        (ExecutorRegistration(executor_key="tumor_pathology", executor=_PartialBoomExecutor()),)
    )
    report = await Luxian0609ExecutionEngine(registry=registry).execute(
        executor_batches=(("tumor_pathology", selected),),
        snapshot=snapshot,
        contracts=contracts,
        default_deadline_seconds=2.0,
        max_concurrency=1,
    )
    assert len(report.outcomes) == 1
    assert isinstance(report.outcomes[0], FamilyExecutionSuccess)
    by_rule = {item["rule_id"]: item for item in report.outcomes[0].envelope.results}
    assert by_rule["LX0609-05-02-01"]["status"] == "technical_error"
    assert (by_rule["LX0609-05-02-01"].get("reason_code") or by_rule["LX0609-05-02-01"].get("metadata", {}).get("reason_code")) == "executor_exception"
    assert by_rule["LX0609-06-02-01"]["status"] == "compliant"


# ---------------------------------------------------------------------------
# 2. T02 / T06 / T07 / T09: 病理与化疗同文件 P1 修复
# ---------------------------------------------------------------------------


def test_t02_pathology_id_prefix_and_history_do_not_match():
    report = {
        "pathology_exam_id": "PX123",
        "diagnosis": "慢性胆囊炎",
        "report_status": "已审核",
    }
    prefix_targets = {
        "daily_course_record": SourceMaterial(
            "present",
            ({"document_id": "d1", "record_time": "2026-12-12 12:00:00",
              "record_content": "既往外院病理编号PX1239，诊断慢性胆囊炎。术后恢复好。"},),
        )
    }
    history_targets = {
        "daily_course_record": SourceMaterial(
            "present",
            ({"document_id": "d2", "record_time": "2026-12-12 12:00:00",
              "record_content": "既往外院诊断慢性胆囊炎。本次病理编号PX123，详见报告单。"},),
        )
    }
    exact_targets = {
        "daily_course_record": SourceMaterial(
            "present",
            ({"document_id": "d3", "record_time": "2026-12-12 12:00:00",
              "record_content": "本次病理编号PX123，病理诊断慢性胆囊炎。"},),
        )
    }
    assert _find_course_citing_pathology_id_and_conclusion(report_row=report, targets=prefix_targets) is None
    assert _find_course_citing_pathology_id_and_conclusion(report_row=report, targets=history_targets) is None
    assert _find_course_citing_pathology_id_and_conclusion(report_row=report, targets=exact_targets) is not None


def test_t06_chemotherapy_route_synonyms():
    assert _chemotherapy_route_matches("静滴", "静脉滴注") is True
    assert _chemotherapy_route_matches("静脉滴注", "静滴") is True
    assert _chemotherapy_route_matches("静滴", "ivgtt") is True
    assert _chemotherapy_route_matches("静滴", "口服") is False
    assert _chemotherapy_route_matches("静滴", "静推") is False


@pytest.mark.asyncio
async def test_t07_advance_ordered_chemotherapy_matches_carried_date():
    from chemotherapy_administration_test_support import FrozenChemotherapyAdministrationClient, given

    day = "2026-12-10"
    text = f"{day} 使用奥沙利铂 130mg 静滴。"
    rows_by_source = {
        "diagnosis": [{"diagnosis_code": "C18.9", "diagnosis_name": "结肠恶性肿瘤"}],
        CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY: [{"discharge_datetime": "2026-12-20 15:00:00"}],
        "inpat_drug_order": [{
            "order_id": "demo-chemo",
            "generic_name": "奥沙利铂",
            "single_dose": "130",
            "single_dose_unit": "mg",
            "drug_apply_method": "静滴",
            "drug_type": "抗肿瘤化疗药物",
            "order_status": "执行",
            "prescribed_datetime": "2026-12-09 09:00:00",
            "planned_start_datetime": day + " 10:00:00",
            "carried_datetime": day + " 10:00:00",
        }],
        "daily_course_record": [{"document_id": "c1", "record_content": text, "record_time": day + " 15:00:00"}],
        "discharge_record": [{"document_id": "d1", "record_content": "出院诊断：结肠恶性肿瘤。"}],
    }

    def read(*, source_key: str, **_kwargs: Any):
        rows = rows_by_source.get(source_key, [])
        return SnapshotSourceRows.create(
            source_key=source_key, rows=rows, truncated=False, limit_rows=100,
            material_scope=_complete_scope(rows),
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-05-02-01",),
        institute_id="I", patient_id="P", visit_id="V", source_schema=None,
        created_at="2026-12-24T12:00:00+08:00", evaluation_as_of_date="2026-12-20",
        row_reader=read,
    )
    client = FrozenChemotherapyAdministrationClient({text: [given(day, "130mg", route="静滴")]})
    with material_review():
        res = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-05-02-01",),
            wrapper_rules=[{"rule_id": "LX0609-05-02-01"}],
            evidence_payload=None,
            institute_id="I", patient_id="P", visit_id="V", source_schema=None,
            llm_client=client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=("LX0609-05-02-01",),
        )
    assert res.decisions[0].qc_direction is QcDirection.SATISFIED
    assert dict(res.customer_display_facts)["LX0609-05-02-01"]["field_results"]["time"] == "matched"


def test_t09_cancelled_and_draft_pathology_excluded_from_malignancy_sources():
    benign_diag = [{"diagnosis_name": "慢性胆囊炎", "diagnosis_code": "K81.1"}]
    for bad_status in ("作废", "草稿", "已撤销"):
        sources = build_malignancy_sources(
            diagnosis_state="present",
            diagnosis_rows=benign_diag,
            pathology_state="present",
            pathology_rows=[{"pathology_exam_id": "PX1", "report_status": bad_status, "diagnosis": "胆囊腺癌"}],
        )
        assert [s.source_key for s in sources] == ["diagnosis"]
    published = build_malignancy_sources(
        diagnosis_state="present",
        diagnosis_rows=benign_diag,
        pathology_state="present",
        pathology_rows=[{"pathology_exam_id": "PX1", "report_status": "已审核", "diagnosis": "胆囊腺癌"}],
    )
    assert [s.source_key for s in published] == ["diagnosis", "pathology_exam_report"]


# ---------------------------------------------------------------------------
# 3. C04 & C05: 12-01-02 病历复制
# ---------------------------------------------------------------------------


def test_c04_identical_template_pair_not_evicted_when_unrelated_notes_added():
    template = "患者病情稳定，一般情况良好，生命体征平稳，查体无明显异常，继续当前治疗，观察病情。"
    distinct = [
        "今晨查房患者咳嗽咳痰较前缓解，双肺可闻散在湿性啰音，保持气道通畅。",
        "今晨查房患者夜间出现腹泻多次，今日完善粪便常规与电解质检查，补液支持。",
        "今晨查房患者右膝部活动受限伴疼痛，局部皮温略高，请骨科协助诊治。",
        "今晨查房患者诉入睡困难，早醒后难以再次入眠，建议进行睡眠卫生干预。",
        "今晨查房患者可自行下床行走，活动耐力有所增加，逐步开展康复训练。",
        "今晨查房患者餐后血糖明显上升，已调整胰岛素剂量，密切监测血糖变化。",
        "今晨查房患者无明显发热，切口周围红肿消退，拆除部分缝线并换药处理。",
    ]
    exact = [
        {"document_id": "e1", "document_title": "日常病程记录", "record_time": "2026-01-08 09:00:00", "record_content": template},
        {"document_id": "e2", "document_title": "日常病程记录", "record_time": "2026-01-09 09:00:00", "record_content": template},
    ]
    others = [
        {"document_id": f"o{i}", "document_title": "日常病程记录", "record_time": f"2026-01-0{i} 09:00:00", "record_content": body}
        for i, body in enumerate(distinct, 1)
    ]
    for extra_count in (0, 4, 5, 7):
        outcome = _assess_copy({"daily_course_record": others[:extra_count] + exact, "senior_course_record": []}, source_complete=True)
        assert outcome.status == "non_compliant"
        assert outcome.safe_metadata["maximum_similarity"] == 1.0


@pytest.mark.asyncio
async def test_c05_body_clock_special_form_still_protected_by_llm():
    form = "经鼻置入纤维支气管镜检查，右侧支气管开口通畅，局部充血水肿，予生理盐水灌洗后退出。"
    records_no_col_time = [
        {"document_id": "f1", "document_title": "纤维支气管镜检查记录", "record_content": "2026-01-01 09:00:00\n" + form},
        {"document_id": "f2", "document_title": "纤维支气管镜检查记录", "record_content": "2026-01-02 09:00:00\n" + form},
    ]
    llm = _StaticJsonLLM(
        {"results": [
            {"doc_id": "D1", "form_kind": "special_form_record", "evidence_quote": "纤维支气管镜检查"},
            {"doc_id": "D2", "form_kind": "special_form_record", "evidence_quote": "纤维支气管镜检查"},
        ]}
    )
    outcome = await _assess_copy_with_special_form_llm(
        {"daily_course_record": records_no_col_time, "senior_course_record": []},
        source_complete=True,
        llm_client=llm,
    )
    assert len(llm.calls) == 1
    assert outcome.status == "not_applicable"


# ---------------------------------------------------------------------------
# 4. C01 / C02 / C03 / C06: 病程频次与主诉超长
# ---------------------------------------------------------------------------


def test_c01_notice_and_unperformed_course_excluded_from_rounds():
    notice = {
        "document_title": "医患沟通记录",
        "record_content": "医患沟通记录：已告知家属住院费用、陪护制度、探视要求及财物保管注意事项，家属表示知晓并签字。",
    }
    unperformed = {
        "document_title": "日常病程记录",
        "record_content": "今日未查房，已联系患者家属。",
    }
    normal = {
        "document_title": "日常病程记录",
        "record_content": "查房见患者仍有反复发热，双肺呼吸音粗，继续抗感染治疗。",
    }
    assert is_non_round_notice_or_unperformed_course(notice) is True
    assert is_non_round_notice_or_unperformed_course(unperformed) is True
    assert is_non_round_notice_or_unperformed_course(normal) is False
    assert _is_round_record(notice, source_key="daily_course_record") is False
    assert _is_round_record(unperformed, source_key="daily_course_record") is False
    assert _is_round_record(normal, source_key="daily_course_record") is True


@pytest.mark.asyncio
async def test_c02_and_c03_complete_coverage_detects_missing_and_late_defects():
    # C02: 病重超过 2 天无记录（完整覆盖 -> non_compliant；未证覆盖 -> data_gap）
    for complete, expected_dir, expected_state in (
        (True, QcDirection.DEFECT, EvidenceState.SUFFICIENT),
        (False, QcDirection.UNKNOWN, EvidenceState.DATA_GAP),
    ):
        scope_fn = _complete_scope if complete else _unknown_scope

        def read_008(*, source_key: str, _fn=scope_fn, **_kwargs: Any):
            data = {
                CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY: [
                    {"severity": "serious", "prescribed_datetime": "2026-01-01 08:00:00", "status_state": "effective"}
                ],
                "daily_course_record": [],
                "senior_course_record": [],
            }
            rows = data.get(source_key, [])
            return SnapshotSourceRows.create(
                source_key=source_key, rows=rows, truncated=False, limit_rows=100,
                material_scope=_complete_scope(rows) if source_key == CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY else _fn(rows),
            )

        with material_review():
            session = build_luxian_0609_evidence_read_session(
                selected_rule_ids=("LX0609-02-01-04",),
                institute_id="I", patient_id="P", visit_id="V", source_schema=None,
                created_at="2026-01-10T12:00:00+08:00", evaluation_as_of_date="2026-01-06",
                row_reader=read_008,
                additional_source_keys=(CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY,),
            )
            res = await execute_luxian_0609_native_course_quality_rules(
                rule_ids=("LX0609-02-01-04",),
                decision_rule_ids=("LX0609-02-01-04",),
                wrapper_rules=[{"rule_id": "LX0609-02-01-04"}],
                evidence_payload=None,
                institute_id="I", patient_id="P", visit_id="V", source_schema=None,
                llm_client=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            assert res.decisions[0].evidence_state is expected_state
            assert res.decisions[0].qc_direction is expected_dir

    # C03: 病危明确变化后 24h 无对应病程（完整覆盖 -> non_compliant）
    ordinary = "查房见患者仍有反复发热，伴有咳嗽咳痰，复查双肺呼吸音粗，继续抗感染治疗。"
    daily_rows = [
        {"document_id": f"n{d}", "document_title": "日常病程记录", "record_time": f"2026-01-0{d} 09:00:00", "record_content": ordinary}
        for d in range(1, 7)
    ]

    def read_009(*, source_key: str, **_kwargs: Any):
        data = {
            CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY: [
                {"severity": "critical", "prescribed_datetime": "2026-01-01 08:00:00", "status_state": "effective"}
            ],
            "daily_course_record": daily_rows,
            "senior_course_record": [],
            "exam_item_report": [{"report_time": "2026-01-02 10:00:00", "exam_impression": "复查胸片出现新发左侧气胸。"}],
        }
        rows = data.get(source_key, [])
        return SnapshotSourceRows.create(
            source_key=source_key, rows=rows, truncated=False, limit_rows=100,
            material_scope=_complete_scope(rows),
        )

    llm_009 = _StaticJsonLLM(
        {"events": [{"event_ref": "E01", "change_category": "exam_lab", "is_explicit_change": True, "corresponding_course_ref": ""}]}
    )
    with material_review():
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-02-01-05",),
            institute_id="I", patient_id="P", visit_id="V", source_schema=None,
            created_at="2026-01-10T12:00:00+08:00", evaluation_as_of_date="2026-01-06",
            row_reader=read_009,
            additional_source_keys=(CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY,),
        )
        res = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=("LX0609-02-01-05",),
            decision_rule_ids=("LX0609-02-01-05",),
            wrapper_rules=[{"rule_id": "LX0609-02-01-05"}],
            evidence_payload=None,
            institute_id="I", patient_id="P", visit_id="V", source_schema=None,
            llm_client=llm_009,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        assert res.decisions[0].evidence_state is EvidenceState.SUFFICIENT
        assert res.decisions[0].qc_direction is QcDirection.DEFECT


@pytest.mark.asyncio
async def test_c06_chief_complaint_too_long_survives_diagnosis_unavailable_or_truncated():
    long_cc = "反复胸痛胸闷伴活动后气促三个月加重两日伴夜间阵发性呼吸困难"
    for mode in ("unavailable", "truncated"):
        def read(*, source_key: str, _mode=mode, **_kwargs: Any):
            if source_key == "diagnosis" and _mode == "unavailable":
                raise SourceEvidenceUnavailable()
            rows = (
                [{"document_id": "a1", "chief_complaint": long_cc, "record_content": f"主诉：{long_cc}。"}]
                if source_key == "admission_record"
                else [{"diagnosis_type": "入院诊断", "diagnosis_no": "1", "diagnosis_name": "冠心病"}]
                if source_key == "diagnosis" and _mode == "truncated"
                else []
            )
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=(source_key == "diagnosis" and _mode == "truncated"),
                limit_rows=100,
                material_scope=_complete_scope(rows),
            )

        with material_review():
            session = build_luxian_0609_evidence_read_session(
                selected_rule_ids=("LX0609-01-01-02",),
                institute_id="I", patient_id="P", visit_id="V", source_schema=None,
                created_at="2026-01-10T12:00:00+08:00", evaluation_as_of_date="2026-01-10",
                row_reader=read,
            )
            execution = await execute_luxian_0609_native_course_quality_rules(
                rule_ids=("LX0609-01-01-02",),
                decision_rule_ids=("LX0609-01-01-02",),
                wrapper_rules=[{"rule_id": "LX0609-01-01-02"}],
                evidence_payload=None,
                institute_id="I", patient_id="P", visit_id="V", source_schema=None,
                llm_client=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            reduced, = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=execution.decisions,
                expected_rule_ids=("LX0609-01-01-02",),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            assert reduced.final_state.value == "non_compliant"


# ---------------------------------------------------------------------------
# 5. B01 & SC08: 查房否定/计划/作者职称 & 首程首次有效提交时间
# ---------------------------------------------------------------------------


def test_b01_ordinary_course_planned_negated_or_author_title_only_not_rounds():
    author_only = {
        "document_title": "日常病程记录",
        "author_title": "副主任医师",
        "record_content": "今日电话核对检查报告，患者仍在外院检查，未进行床旁查房。",
    }
    planned = {
        "document_title": "日常病程记录",
        "record_content": "患者咳嗽较前好转，生命体征平稳。拟请副主任医师查房。",
    }
    negated = {
        "document_title": "日常病程记录",
        "record_content": "患者咳嗽较前好转，生命体征平稳。副主任医师今日未查房。",
    }
    attend_planned = {
        "document_title": "日常病程记录",
        "record_content": "患者咳嗽较前好转，生命体征平稳。拟请主治医师查房。",
    }
    done = {
        "document_title": "日常病程记录",
        "record_content": "患者咳嗽较前好转，生命体征平稳。今日副主任医师查房，建议继续观察。",
    }
    for row in (author_only, planned, negated, attend_planned):
        assert classify_course_round_role_detail(row, source_key="daily_course_record").role is CourseRoundRole.NONE
    assert classify_course_round_role_detail(done, source_key="daily_course_record").role is CourseRoundRole.SENIOR


def test_sc08_first_course_prefers_first_valid_submit_time_and_rejects_resubmit():
    dual_late = {
        "record_datetime": "2026-11-22 16:00:00",
        "submit_datetime": "2026-11-22 17:00:00",
        "record_content": "病例特点为咳嗽三天，考虑肺炎。",
    }
    res = resolve_document_completion_time_scheme_b(dual_late, prefer_submit_time=True)
    assert res.issue == ""
    assert res.time_basis == "submit"
    assert res.completion_time == datetime(2026, 11, 22, 17, 0, 0)

    # 修正诊断且 last_modified_datetime == submit_datetime：严禁最后重提冒充首次提交
    revised = {
        "record_datetime": "2026-11-22 16:00:00",
        "submit_datetime": "2026-11-22 17:00:00",
        "last_modified_datetime": "2026-11-22 17:00:00",
        "record_content": "病例特点为咳嗽三天。\n修正诊断：支气管炎。",
    }
    rev_res = resolve_document_completion_time_scheme_b(revised, prefer_submit_time=True)
    assert rev_res.completion_time is None
    assert rev_res.issue == "document_completion_time_missing"


# ---------------------------------------------------------------------------
# 6. P08 / H05 / H06 / H09 / H10: 术前与术后查房
# ---------------------------------------------------------------------------


def test_p08_preop_negated_and_planned_viewing_rejected():
    tokens = frozenset({"江甲"})
    done = "主刀医师江甲术前已床旁查看患者，查体腹软，生命体征平稳。"
    negated = "主刀医师江甲尚未查看患者，患者目前生命体征平稳。"
    planned = "主刀医师江甲拟于明日术前查看患者，目前生命体征平稳。"
    assert _body_named_surgeon_viewing(done, candidate_tokens=tokens) is True
    assert _has_substantive_preop_viewing_body(done) is True
    assert _body_named_surgeon_viewing(negated, candidate_tokens=tokens) is False
    assert _has_substantive_preop_viewing_body(negated) is False
    assert _body_named_surgeon_viewing(planned, candidate_tokens=tokens) is False
    assert _has_substantive_preop_viewing_body(planned) is False


def test_h05_and_h06_postop_surgeon_round_clue_and_post_verb_negation():
    # H05: “今日术者床旁查看患者”不得把“今日”误当另一术者姓名
    row_ctx = {"record_content": "今日术者床旁查看患者，切口干燥。", "author_name": "乙医师乙"}
    assert _row_has_surgeon_round_clue(row_ctx, surgeon_tokens=frozenset({"甲医师甲"})) is True

    # H06: 后置否定“术者查房尚未进行”必须命中否定提示，禁止跳过 LLM
    row_neg = {"record_content": "术者查房尚未进行，患者生命体征平稳。", "author_name": "甲医师甲"}
    assert _body_has_negated_or_planned_round_cue(row_neg) is True


@pytest.mark.asyncio
async def test_h09_and_h10_senior_absent_and_void_surgery_selection_invariance():
    # H10: 已撤回手术无论是否同时勾选 04-05-03，04-05-01/02 结果一致且绝不误扣
    revoked_surgery = [{
        "document_id": "S7",
        "document_title": "手术记录（已撤回）",
        "surgery_code": "01.2400X013",
        "surgery_name": "颅内血肿清除术",
        "surgeon": "甲医师甲",
        "surgery_begin_time": "2026-07-07 14:00:00+08:00",
        "surgery_end_time": "2026-07-07 16:00:00+08:00",
        "record_time": "2026-07-07 17:00:00",
        "record_content": "全身麻醉下行颅内血肿清除术。",
    }]

    def read_void(*, source_key: str, **_kwargs: Any):
        rows = revoked_surgery if source_key == "surgery_record" else []
        return SnapshotSourceRows.create(
            source_key=source_key, rows=rows, truncated=False, limit_rows=50,
            material_scope=_complete_scope(rows),
        )

    outcomes_by_batch: dict[tuple[str, ...], dict[str, EvidenceState]] = {}
    for batch in (
        ("LX0609-04-05-01", "LX0609-04-05-02"),
        ("LX0609-04-05-01", "LX0609-04-05-02", "LX0609-04-05-03"),
    ):
        with material_review():
            session = build_luxian_0609_evidence_read_session(
                selected_rule_ids=batch,
                institute_id="I", patient_id="P", visit_id="V", source_schema=None,
                created_at="2026-07-17T18:00:00+08:00", evaluation_as_of_date="2026-07-17",
                row_reader=read_void,
            )
            res = await execute_postoperative_family(
                rule_ids=batch,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                llm_client=None,
            )
            outcomes_by_batch[batch] = {d.rule_id: d.evidence_state for d in res.decisions}
    assert outcomes_by_batch[("LX0609-04-05-01", "LX0609-04-05-02")]["LX0609-04-05-01"] is EvidenceState.DATA_GAP
    assert outcomes_by_batch[("LX0609-04-05-01", "LX0609-04-05-02")]["LX0609-04-05-02"] is EvidenceState.DATA_GAP
    assert outcomes_by_batch[("LX0609-04-05-01", "LX0609-04-05-02")]["LX0609-04-05-01"] is (
        outcomes_by_batch[("LX0609-04-05-01", "LX0609-04-05-02", "LX0609-04-05-03")]["LX0609-04-05-01"]
    )
    assert outcomes_by_batch[("LX0609-04-05-01", "LX0609-04-05-02")]["LX0609-04-05-02"] is (
        outcomes_by_batch[("LX0609-04-05-01", "LX0609-04-05-02", "LX0609-04-05-03")]["LX0609-04-05-02"]
    )

    # H09: 明确未查房正文放在 senior_course_record 中，模型返回 absent 时不得改写为 required_field_missing
    from test_luxian_0609_periop_restore_5rules import _SeniorRoundMockLLM

    neg_body = "患者生命体征平稳，已请示主任医师，主任医师尚未查房。"
    valid_surg = [{
        "document_id": "S7",
        "surgery_code": "01.2400X013",
        "surgery_name": "颅内血肿清除术",
        "surgeon": "甲医师甲",
        "surgery_begin_time": "2026-07-07 14:00:00+08:00",
        "surgery_end_time": "2026-07-07 16:00:00+08:00",
        "record_time": "2026-07-07 17:00:00",
        "record_content": "全身麻醉下行颅内血肿清除术。",
    }]
    senior_rows = [{
        "document_id": "N8-8",
        "record_time": "2026-07-08 08:00:00",
        "record_content": neg_body,
        "author_name": "乙医师乙",
    }]

    def read_h09(*, source_key: str, **_kwargs: Any):
        rows = (
            valid_surg if source_key == "surgery_record"
            else senior_rows if source_key == "senior_course_record"
            else []
        )
        return SnapshotSourceRows.create(
            source_key=source_key, rows=rows, truncated=False, limit_rows=50,
            material_scope=_complete_scope(rows),
        )

    with material_review():
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-04-05-02",),
            institute_id="I", patient_id="P", visit_id="V", source_schema=None,
            created_at="2026-07-17T18:00:00+08:00", evaluation_as_of_date="2026-07-17",
            row_reader=read_h09,
        )
        res = await execute_postoperative_family(
            rule_ids=("LX0609-04-05-02",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=_SeniorRoundMockLLM({neg_body: ("absent", None)}),
        )
    assert res.decisions[0].evidence_state is EvidenceState.SUFFICIENT
    assert res.decisions[0].qc_direction is QcDirection.DEFECT
    assert res.decisions[0].reason_code == "required_document_missing"


# ---------------------------------------------------------------------------
# 7. J06 & J08: 经治医师交接班
# ---------------------------------------------------------------------------


def test_j06_two_changes_cannot_share_one_handoff_pair():
    shift = "2026-10-03 08:00:00"
    hf = {
        "document_id": "HF", "document_title": "交班记录", "document_status": "Save",
        "record_datetime": "2026-10-03 07:30:00", "shift_time": shift, "handoff_doctor": "甲医师",
        "record_content": "患者经治疗后发热好转，交班后需复查炎症指标。",
    }
    hg = {
        "document_id": "HG", "document_title": "接班记录", "document_status": "Save",
        "record_datetime": "2026-10-03 15:00:00", "shift_time": shift, "handover_doctor": "乙医师",
        "record_content": "已接班，患者神志清楚，继续观察体温并复查血常规。",
    }
    orders = [
        {"order_id": "H1", "order_name": "变更主管医师（甲医师交给乙医师）", "order_status": "执行",
         "prescribed_datetime": shift, "planned_start_datetime": shift},
        {"order_id": "H2", "order_name": "变更主管医师（乙医师交给丙医师）", "order_status": "执行",
         "prescribed_datetime": "2026-10-03 14:00:00", "planned_start_datetime": "2026-10-03 14:00:00"},
    ]
    with material_review():
        out = evaluate_physician_handoff(
            physician_change_rows=(),
            physician_change_error="",
            nondrug_order_rows=orders,
            nondrug_order_error="",
            daily_course_rows=(),
            daily_course_error="",
            handoff_rows=(hf,),
            handoff_error="",
            handover_rows=(hg,),
            handover_error="",
            evaluation_horizon_datetime=datetime(2026, 10, 10, 12, 0, 0),
            handoff_scope_complete=True,
            physician_change_scope_complete=True,
        )
    assert out.final_state == "non_compliant"
    assert out.reason_code == "requirement_violated"


def test_j08_delayed_course_write_time_does_not_override_formal_shift_time():
    shift = "2026-10-03 08:00:00"
    hf = {
        "document_id": "HF", "document_title": "交班记录", "document_status": "Save",
        "record_datetime": "2026-10-03 07:30:00", "shift_time": shift, "handoff_doctor": "甲医师",
        "record_content": "患者经治疗后发热好转，交班后需复查炎症指标。",
    }
    hg = {
        "document_id": "HG", "document_title": "接班记录", "document_status": "Save",
        "record_datetime": "2026-10-03 15:00:00", "shift_time": shift, "handover_doctor": "乙医师",
        "record_content": "已接班，患者神志清楚，继续观察体温并复查血常规。",
    }
    takeover_event = {
        "change_datetime": "2026-10-03 16:00:00",
        "old_physician_name": "甲医师",
        "new_physician_name": "乙医师",
        "document_id": "HD",
        "evidence_quote": "原经治医师甲医师已将患者正式交由乙医师接管，继续治疗。",
        "source_kind": "llm_takeover_semantics",
        "source_table": "daily_course_record",
    }
    with material_review():
        out = evaluate_physician_handoff(
            physician_change_rows=(),
            physician_change_error="",
            nondrug_order_rows=(),
            nondrug_order_error="",
            daily_course_rows=(),
            daily_course_error="",
            handoff_rows=(hf,),
            handoff_error="",
            handover_rows=(hg,),
            handover_error="",
            evaluation_horizon_datetime=datetime(2026, 10, 10, 12, 0, 0),
            llm_takeover_events=(takeover_event,),
            handoff_scope_complete=True,
            physician_change_scope_complete=False,
        )
    assert out.final_state == "compliant"
    assert out.reason_code == "requirement_satisfied"
    assert out.display_facts is not None
    assert out.display_facts.get("change_time") == shift
