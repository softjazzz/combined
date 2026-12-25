"""MEDQC-460-ALTERNATIVE-EVIDENCE-FIX-01 WP-C 永久回归测试集。

零外部真实 LLM 调用，全确定性覆盖四大整改项与全部红线反例：
1. H05 查房频次与首次查房（02-01-01/02/03 & 01-02-01）：
   - WP-A 补投影签名线索（attending_physician_sign / senior_physician_sign / seniorphy_sign_datetime）；
   - 严禁凭医师姓名猜副高/主任职称；
   - 48h/72h 提交时间期内辅助与超期保护（绝不单凭 submit_datetime 判查房超时）；
   - 01-02-01 首次病程 8h 对称口径不误伤；
   - 02-01-03 same_day_horizon_candidate 剪枝（到 23:59:59 <= 72h 或同日 discharge_time 补齐）；
   - 02-01-03 查房时间替代优先级及补录/集中批量提交/修订覆盖/跨日矛盾四重防护。
2. H02 经治医师变更与交接班（10-01-01）：
   - 显性交接事实优先（正式交接班文书、日常病程/上级查房实际接管、转科伴随实际接管）；
   - 临时值班/代班/上级查房/临时书写不误判；
   - 既无明确变更事实又缺权威变更日志时保留 S04 并明确标注“缺少经治医师变更依据”（绝不凭签名一致/不同推断）。
3. H03 会诊意见及处置（03-01-05）：
   - CDM 自动模式 C09 解阻（完整有效 consultation_record 不再被 PDF 专属锁误降级）及截断/漏引防护；
   - is_verified_consultation_absence 正向排除放行 not_applicable 与空表/有医嘱拒绝；
   - consultation_record 为空时从日常病程/上级查房可靠还原判 compliant，及“遵会诊意见执行”拒绝、仅见医嘱拒绝、无法还原不判违规、无 24h/48h 硬时限。
4. H10 转入转出记录跨表采信（10-02-01/02）：
   - 优先正式表并支持 planned_start_datetime 备选与 physician_sign_datetime；
   - 专用表为空时采信 daily_course_record 中独立完整规范的转入/转出记录（真实 record_time）；
   - 严禁 submit_datetime 替代真实转科事件时间；严禁出院记录或普通病程简述替代正式转科记录。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as case_material
from app.services.luxian_0609 import (
    basic_timeliness_facts as btf,
    consultation_disposition_record as consult_rec,
    native_consultation_episode_execution as consult_exec,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.course_quality.rule_007 import (
    evaluate_rule_007_typed,
    rule_007_customer_display_facts,
)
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
    physician_handoff,
    physician_handoff_llm,
    transfer_documentation,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY as DISCHARGE_HORIZON,
    CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY as UNSTABLE_ORDER,
)
from app.services.material_review import material_review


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
            "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
        }


def _cdm_auto_state(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    verified_sources: Sequence[str] = (),
) -> dict[str, Any]:
    verified = set(verified_sources)
    sources: dict[str, dict[str, Any]] = {}
    for key in sorted(set(rows_by_source) | verified):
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
    rule_ids: tuple[str, ...],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    verified_sources: Sequence[str] = (),
    created_at: str = "2026-10-20T12:00:00",
    evaluation_as_of_date: str | None = None,
    evaluation_horizon_policy: str | None = None,
    additional_sources: Sequence[str] = (),
):
    def reader(**kw: Any) -> SnapshotSourceRows:
        key = kw["source_key"]
        rows = list(rows_by_source.get(key, ()))
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=False,
            limit_rows=200,
        )

    state = _cdm_auto_state(rows_by_source, verified_sources=verified_sources)
    with case_material.activate(state):
        return build_luxian_0609_evidence_read_session(
            selected_rule_ids=rule_ids,
            institute_id="INST-C",
            patient_id="PAT-C",
            visit_id="VIS-C",
            source_schema=None,
            created_at=created_at,
            evaluation_as_of_date=evaluation_as_of_date,
            evaluation_horizon_policy=evaluation_horizon_policy,
            row_reader=reader,
            additional_source_keys=tuple(additional_sources),
        )


# =============================================================================
# 1. H05 查房频次与首次查房（02-01-01 / 02-01-02 / 02-01-03 / 01-02-01）
# =============================================================================


@pytest.mark.unit
def test_h05_02_01_01_and_02_consume_wpa_sign_columns_without_guessing_senior_title() -> None:
    """WP-A 补投影签名列：attending_physician_sign 佐证 02-01-01；仅 senior_physician_sign 姓名绝不猜副高职称（02-01-02 数据不足）。"""
    # 1) 仅有 attending_physician_sign 佐证主治查房 -> 02-01-01 compliant；02-01-02 无副高依据 -> data_gap
    rows_attending = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "admission_record": [{"document_id": "ADM-1", "admission_datetime": "2026-10-01 08:00:00", "record_time": "2026-10-01 12:00:00", "chief_complaint": "咳嗽咳痰3天"}],
        "discharge_record": [{"document_id": "DIS-1", "discharge_datetime": "2026-10-08 10:00:00", "discharge_date": "2026-10-08"}],
        "daily_course_record": [],
        "senior_course_record": [
            {
                "document_id": "SC-1",
                "document_title": "查房记录",
                "record_time": "2026-10-02 09:00:00",
                "attending_physician_sign": "张建国",
                "record_content": "患者今日精神可，双肺听诊呼吸音粗，继续抗感染及化痰治疗并观察体温变化。",
            }
        ],
    }
    session = _build_session(
        ("LX0609-02-01-01", "LX0609-02-01-02"),
        rows_attending,
        evaluation_as_of_date="2026-10-10",
    )
    with case_material.activate(_cdm_auto_state(rows_attending)), material_review():
        res = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
            decision_rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = {
            item.rule_id: item
            for item in bind_and_reduce_luxian_0609_rule_decisions(
                decisions=res.decisions,
                expected_rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        }
    assert reduced["LX0609-02-01-01"].final_state.value == "compliant"
    assert reduced["LX0609-02-01-02"].final_state.value == "data_gap"

    # 2) 仅有 senior_physician_sign 姓名 + seniorphy_sign_datetime（无显性副高/主任职称词、无 staff_roster）：
    #    严禁仅凭姓名猜副高/主任职称 -> 02-01-02 必须明确返回 data_gap (required_field_missing)！
    rows_senior_name_only = {
        **rows_attending,
        "senior_course_record": [
            {
                "document_id": "SC-2",
                "document_title": "上级医师查房记录",
                "record_time": "2026-10-02 10:00:00",
                "senior_physician_sign": "王明华",
                "seniorphy_sign_datetime": "2026-10-02 11:00:00",
                "record_content": "查房检视患者，目前症状缓解，嘱继续规范治疗并复查炎症指标。",
            }
        ],
    }
    session2 = _build_session(
        ("LX0609-02-01-01", "LX0609-02-01-02"),
        rows_senior_name_only,
        verified_sources=("daily_course_record", "senior_course_record"),
        evaluation_as_of_date="2026-10-10",
    )
    with case_material.activate(
        _cdm_auto_state(rows_senior_name_only, verified_sources=("daily_course_record", "senior_course_record"))
    ), material_review():
        res2 = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
            decision_rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
            evidence_payload=None,
            evidence_snapshot=session2.snapshot,
            evidence_materials=session2.materials,
        )
        reduced2 = {
            item.rule_id: item
            for item in bind_and_reduce_luxian_0609_rule_decisions(
                decisions=res2.decisions,
                expected_rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
                snapshot=session2.snapshot,
                evidence_materials=session2.materials,
            )
        }
    assert reduced2["LX0609-02-01-01"].final_state.value == "compliant"
    assert reduced2["LX0609-02-01-02"].final_state.value == "data_gap"
    assert reduced2["LX0609-02-01-02"].reason_code == "required_field_missing"

    # 3) 有 staff_roster 映射 senior_physician_sign 为副主任医师 -> 准确识别为 SENIOR
    detail = btf.classify_course_round_role_detail(
        rows_senior_name_only["senior_course_record"][0],
        source_key="senior_course_record",
        staff_roster={"王明华": "副主任医师"},
    )
    assert detail.role is btf.CourseRoundRole.SENIOR


@pytest.mark.unit
def test_h05_02_01_01_02_submit_time_within_assists_and_late_submit_never_defects_while_01_02_01_symmetric() -> None:
    """48h/72h 期内有效提交辅助合规，超期提交绝不单凭提交时间判查房超时；01-02-01 首次病程 8h 保持对称口径。"""
    base_rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "admission_record": [{"document_id": "ADM-1", "admission_datetime": "2026-10-01 08:00:00", "record_time": "2026-10-01 12:00:00", "chief_complaint": "发热2天"}],
        "discharge_record": [{"document_id": "DIS-1", "discharge_datetime": "2026-10-08 10:00:00", "discharge_date": "2026-10-08"}],
        "daily_course_record": [],
        "first_course_record": [
            {
                "document_id": "FC-LATE",
                "document_title": "首次病程记录",
                "submit_datetime": "2026-10-01 19:00:00",  # 11h > 8h：首次病程保持对称判超时
                "record_content": "病例特点：中年男性，发热伴咳嗽2天，拟诊社区获得性肺炎，予抗感染治疗。",
            }
        ],
        "senior_course_record": [
            {
                "document_id": "SC-WITHIN",
                "document_title": "主治医师首次查房记录",
                "submit_datetime": "2026-10-02 10:00:00",  # 26h <= 48h：期内有效提交可辅助判合规
                "record_content": "主治医师查房，患者体温略降，双肺湿啰音减少，继续头孢哌酮舒巴坦抗感染治疗。",
            },
            {
                "document_id": "SC-LATE-SUB",
                "document_title": "副主任医师首次查房记录",
                "submit_datetime": "2026-10-05 10:00:00",  # 98h > 72h 且仅有 submit_datetime：绝不判超时！
                "record_content": "副主任医师查房，审阅影像及检验结果，明确肺炎诊断并指导后续降阶梯抗感染方案。",
            },
        ],
    }
    rules = ("LX0609-01-02-01", "LX0609-02-01-01", "LX0609-02-01-02")
    verified = ("first_course_record", "daily_course_record", "senior_course_record")
    session = _build_session(
        rules,
        base_rows,
        verified_sources=verified,
        evaluation_as_of_date="2026-10-10",
    )
    with case_material.activate(_cdm_auto_state(base_rows, verified_sources=verified)), material_review():
        res = execute_luxian_0609_native_basic_timeliness(
            rule_ids=rules,
            decision_rule_ids=rules,
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = {
            item.rule_id: item
            for item in bind_and_reduce_luxian_0609_rule_decisions(
                decisions=res.decisions,
                expected_rule_ids=rules,
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        }
    assert reduced["LX0609-01-02-01"].final_state.value == "non_compliant"
    assert reduced["LX0609-02-01-01"].final_state.value == "compliant"
    assert reduced["LX0609-02-01-02"].final_state.value == "data_gap"
    assert reduced["LX0609-02-01-02"].reason_code == "authoritative_time_missing"


@pytest.mark.unit
def test_h05_02_01_03_same_day_horizon_candidate_pruning_and_discharge_time_supplement() -> None:
    """02-01-03：剔除出院当天记录后至出院日 23:59:59 仍 <=72h 直接 compliant；同日 discharge_time 可无冲突补齐。"""
    # 1) 仅有出院日期 10-05 且存在出院日当天查房记录 10-05 08:30，但前一条 10-04 09:00 到 10-05 23:59:59 仅 39h <= 72h -> compliant
    rows_prune = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 10:00:00"}],
        "admission_record": [],
        DISCHARGE_HORIZON: [],
        UNSTABLE_ORDER: [],
        "inpat_nondrug_order": [{"order_id": "ND-1", "order_name": "二级护理", "order_status": "执行"}],
        "daily_course_record": [
            {"document_id": "DC-1", "document_title": "日常病程记录", "record_time": "2026-10-02 09:00:00", "record_content": "患者病情平稳，继续目前对症治疗。"},
            {"document_id": "DC-2", "document_title": "日常病程记录", "record_time": "2026-10-04 09:00:00", "record_content": "患者症状好转，拟明日评估出院。"},
            {"document_id": "DC-3", "document_title": "日常病程记录", "record_time": "2026-10-05 08:30:00", "record_content": "患者今日办理出院手续，嘱定期复诊。"},
        ],
        "senior_course_record": [],
    }
    session = _build_session(
        ("LX0609-02-01-03",),
        rows_prune,
        evaluation_as_of_date="2026-10-05",
        evaluation_horizon_policy="frozen_task_date",
        additional_sources=("inpat_nondrug_order",),
    )
    with case_material.activate(_cdm_auto_state(rows_prune)), material_review():
        decision = evaluate_rule_007_typed(snapshot=session.snapshot, materials=session.materials)
    assert decision.evidence_state is EvidenceState.SUFFICIENT
    assert decision.qc_direction is QcDirection.SATISFIED
    assert decision.reason_code == "requirement_within_threshold"

    # 2) 尾部到出院日 23:59:59 > 72h（10-02 09:00 -> 10-05 23:59:59 = 87h），但同日 discharge_record.discharge_time=10-05 08:30 无冲突补齐 -> <=72h compliant
    rows_supplement = {
        **rows_prune,
        "discharge_record": [
            {
                "document_id": "DIS-05",
                "document_title": "出院记录",
                "discharge_date": "2026-10-05",
                "discharge_time": "2026-10-05 08:30:00",
                "record_content": "患者好转出院。",
            }
        ],
        "daily_course_record": [
            {"document_id": "DC-1", "document_title": "日常病程记录", "record_time": "2026-10-02 09:00:00", "record_content": "患者病情平稳，继续目前对症治疗。"},
        ],
    }
    session2 = _build_session(
        ("LX0609-02-01-03",),
        rows_supplement,
        evaluation_as_of_date="2026-10-05",
        evaluation_horizon_policy="frozen_task_date",
        additional_sources=("inpat_nondrug_order", "discharge_record"),
    )
    with case_material.activate(_cdm_auto_state(rows_supplement)), material_review():
        decision2 = evaluate_rule_007_typed(snapshot=session2.snapshot, materials=session2.materials)
        facts2 = rule_007_customer_display_facts(materials=session2.materials, decision=decision2)
    assert decision2.evidence_state is EvidenceState.SUFFICIENT
    assert decision2.qc_direction is QcDirection.SATISFIED
    assert facts2 is not None and facts2["failure_kind"] == "course_record_interval_within_72h"

    # 3) 反例：无精确 discharge_time 且 10-02 09:00 到 10-05 23:59:59 超 72h（存在尾部时刻真歧义）-> 仍保守 data_gap
    rows_ambiguous = {
        **rows_prune,
        "daily_course_record": [
            {"document_id": "DC-1", "document_title": "日常病程记录", "record_time": "2026-10-02 09:00:00", "record_content": "患者病情平稳，继续目前对症治疗。"},
            {"document_id": "DC-3", "document_title": "日常病程记录", "record_time": "2026-10-05 08:30:00", "record_content": "患者今日办理出院手续，嘱定期复诊。"},
        ],
    }
    session3 = _build_session(
        ("LX0609-02-01-03",),
        rows_ambiguous,
        evaluation_as_of_date="2026-10-05",
        evaluation_horizon_policy="frozen_task_date",
        additional_sources=("inpat_nondrug_order",),
    )
    with case_material.activate(_cdm_auto_state(rows_ambiguous)), material_review():
        decision3 = evaluate_rule_007_typed(snapshot=session3.snapshot, materials=session3.materials)
    assert decision3.evidence_state is EvidenceState.DATA_GAP
    assert decision3.reason_code == "authoritative_time_missing"


@pytest.mark.unit
def test_h05_02_01_03_time_priority_and_submit_guards_for_backfill_batch_revision_crossday() -> None:
    """02-01-03 时间替代：正文明确时间与合规范提交时间可辅助合规；补录/批量提交/修订覆盖/跨日矛盾均拒绝。"""
    # 正向：正文明确日期时间 + 干净间隔有效 submit_datetime（间隔 48h） -> compliant
    rows_clean = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "admission_record": [],
        DISCHARGE_HORIZON: [{"discharge_datetime": "2026-10-07 09:00:00"}],
        UNSTABLE_ORDER: [],
        "inpat_nondrug_order": [{"order_id": "ND-1", "order_name": "二级护理", "order_status": "执行"}],
        "daily_course_record": [
            {
                "document_id": "DC-BODY",
                "document_title": "日常病程记录",
                "record_content": "查房时间：2026-10-03 09:00 患者精神佳，生命体征平稳，继续治疗。",
            },
            {
                "document_id": "DC-SUB",
                "document_title": "日常病程记录",
                "submit_datetime": "2026-10-05 10:00:00",
                "record_content": "今日查房患者病情稳定，无特殊不适，继续原方案观察。",
            },
        ],
        "senior_course_record": [],
    }
    session_clean = _build_session(
        ("LX0609-02-01-03",),
        rows_clean,
        additional_sources=("inpat_nondrug_order",),
    )
    with case_material.activate(_cdm_auto_state(rows_clean)), material_review():
        dec_clean = evaluate_rule_007_typed(snapshot=session_clean.snapshot, materials=session_clean.materials)
    assert dec_clean.qc_direction is QcDirection.SATISFIED

    # 反例 1：集中批量提交（多条无 record_time 病程在 5 分钟内集中提交）-> 拒绝采信 submit_datetime -> data_gap
    rows_batch = {
        **rows_clean,
        "daily_course_record": [
            {
                "document_id": "DC-B1",
                "document_title": "日常病程记录",
                "submit_datetime": "2026-10-04 09:00:00",
                "record_content": "患者病情稳定，继续当前治疗方案。",
            },
            {
                "document_id": "DC-B2",
                "document_title": "日常病程记录",
                "submit_datetime": "2026-10-04 09:03:00",
                "record_content": "复查指标无明显异常，继续观察。",
            },
        ],
    }
    session_batch = _build_session(
        ("LX0609-02-01-03",),
        rows_batch,
        verified_sources=("daily_course_record", "senior_course_record"),
        additional_sources=("inpat_nondrug_order",),
    )
    with case_material.activate(
        _cdm_auto_state(rows_batch, verified_sources=("daily_course_record", "senior_course_record"))
    ), material_review():
        dec_batch = evaluate_rule_007_typed(snapshot=session_batch.snapshot, materials=session_batch.materials)
    assert dec_batch.evidence_state is EvidenceState.DATA_GAP

    # 反例 2：补录 / 修订覆盖 / 跨日矛盾单行防护
    assert btf.resolve_ward_round_time({
        "document_id": "R1",
        "submit_datetime": "2026-10-04 09:00:00",
        "record_content": "补录查房记录：患者病情稳定，继续治疗。",
    }).event_time is None
    assert btf.resolve_ward_round_time({
        "document_id": "R2",
        "submit_datetime": "2026-10-04 09:00:00",
        "is_revised": True,
        "record_content": "患者病情稳定，继续治疗。",
    }).event_time is None
    assert btf.resolve_ward_round_time({
        "document_id": "R3",
        "submit_datetime": "2026-10-04 09:00:00",
        "create_datetime": "2026-10-02 09:00:00",
        "record_content": "患者病情稳定，继续治疗。",
    }).event_time is None


# =============================================================================
# 2. H02 经治医师变更与交接班（10-01-01）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_h02_10_01_01_explicit_facts_senior_takeover_duty_cover_and_s04_missing_basis() -> None:
    """H02：认可正式交接文书与上级查房/病程接管（含转科接管）；代班不误判；无依据时保留 S04 并标注“缺少经治医师变更依据”。"""
    # 1) 正式交接班文书（带 shift_time）在缺 physician_change_event 时优先直接评价 -> compliant
    formal_outcome = physician_handoff.evaluate_physician_handoff(
        physician_change_rows=(),
        physician_change_error="",
        nondrug_order_rows=(),
        nondrug_order_error="",
        daily_course_rows=(),
        daily_course_error="",
        handoff_rows=(
            {
                "document_id": "HF-1",
                "shift_time": "2026-10-03 08:00:00",
                "record_time": "2026-10-03 07:45:00",
                "handoff_doctor": "张甲",
                "record_content": "交班记录：患者病情平稳，交由李乙医师继续主管诊疗。",
            },
        ),
        handoff_error="",
        handover_rows=(
            {
                "document_id": "HO-1",
                "shift_time": "2026-10-03 08:00:00",
                "record_time": "2026-10-03 11:30:00",
                "handover_doctor": "李乙",
                "record_content": "接班记录：已检视患者并核对医嘱，继续当前诊疗方案。",
            },
        ),
        handover_error="",
        handoff_scope_complete=False,
        physician_change_scope_complete=False,
    )
    assert formal_outcome.final_state == "compliant"
    assert formal_outcome.reason_code == "requirement_satisfied"

    # 2) 上级查房记录中明确记载转科伴随实际接管 vs 临时值班代班 -> LLM 仅抽取实际接管，代班绝不误判！
    transfer_takeover_quote = "患者由呼吸科转入我科，即日起由王丙医师作为新经治医师正式接管主管诊疗。"
    duty_cover_quote = "夜间值班医师赵丁代班查看患者并予临时退热处理。"
    stub = _StubLLM(
        [
            {
                "schema_version": physician_handoff_llm.TAKEOVER_SCHEMA_VERSION,
                "results": [
                    {
                        "doc_id": "C1",
                        "kind": "duty_cover_or_temporary_care",
                        "evidence_quote": duty_cover_quote,
                        "old_physician": "",
                        "new_physician": "",
                    },
                    {
                        "doc_id": "C2",
                        "kind": "attending_change_or_takeover",
                        "evidence_quote": transfer_takeover_quote,
                        "old_physician": "张甲",
                        "new_physician": "王丙",
                    },
                ],
            }
        ]
    )
    extracted = await physician_handoff_llm.extract_physician_takeover_events(
        daily_course_rows=(
            {
                "document_id": "DC-DUTY",
                "document_title": "日常病程记录",
                "record_time": "2026-10-02 22:00:00",
                "record_content": duty_cover_quote,
            },
        ),
        senior_course_rows=(
            {
                "document_id": "SC-TAKEOVER",
                "document_title": "上级医师查房记录",
                "record_time": "2026-10-03 09:00:00",
                "record_content": transfer_takeover_quote,
            },
        ),
        llm_client=stub,
    )
    assert len(extracted.takeover_change_rows) == 1
    assert extracted.takeover_change_rows[0]["new_physician_name"] == "王丙"
    assert extracted.takeover_change_rows[0]["source_table"] == "senior_course_record"

    # 3) 仅有临时值班代班（无实际变更），且缺权威变更日志 -> 不计医生缺陷，保留 S04 并明确标注“缺少经治医师变更依据”
    rows_no_basis = {
        "physician_change_event": [],
        "inpat_nondrug_order": [{"order_id": "O1", "order_name": "二级护理", "order_status": "执行"}],
        "daily_course_record": [
            {"document_id": "D1", "document_title": "日常病程记录", "record_time": "2026-10-01 09:00:00", "physician_sign": "张甲", "record_content": "患者病情平稳。"},
            {"document_id": "D2", "document_title": "日常病程记录", "record_time": "2026-10-02 22:00:00", "physician_sign": "赵丁", "record_content": duty_cover_quote},
        ],
        "handoff_record": [],
        "handover_record": [],
    }
    with material_review():
        no_basis_outcome = physician_handoff.evaluate_physician_handoff(
            physician_change_rows=(),
            physician_change_error="",
            nondrug_order_rows=rows_no_basis["inpat_nondrug_order"],
            nondrug_order_error="",
            daily_course_rows=rows_no_basis["daily_course_record"],
            daily_course_error="",
            handoff_rows=(),
            handoff_error="",
            handover_rows=(),
            handover_error="",
            llm_takeover_events=(),
            handoff_scope_complete=False,
            physician_change_scope_complete=False,
        )
    assert no_basis_outcome.final_state == "data_gap"
    assert no_basis_outcome.detail_note == "缺少经治医师变更依据"
    assert no_basis_outcome.display_facts is not None
    assert no_basis_outcome.display_facts["reason_summary"] == "缺少经治医师变更依据"

    # 端到端通过 native_extended_document_execution + finalizer，确认保留 S04（data_gap）且不触发 technical_error
    stub_cover_only = _StubLLM(
        [
            {
                "schema_version": physician_handoff_llm.TAKEOVER_SCHEMA_VERSION,
                "results": [
                    {"doc_id": "C1", "kind": "routine_care_no_change", "evidence_quote": "", "old_physician": "", "new_physician": ""},
                    {"doc_id": "C2", "kind": "duty_cover_or_temporary_care", "evidence_quote": duty_cover_quote, "old_physician": "", "new_physician": ""},
                ],
            }
        ]
    )
    session = _build_session(
        ("LX0609-10-01-01",),
        rows_no_basis,
        evaluation_as_of_date="2026-10-10",
    )
    with case_material.activate(_cdm_auto_state(rows_no_basis)), material_review():
        exec_res = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-10-01-01",),
            decision_rule_ids=("LX0609-10-01-01",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=stub_cover_only,
        )
        reduced, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-10-01-01",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(exec_res.customer_display_facts).get("LX0609-10-01-01"),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert reduced.final_state.value == "data_gap"
    assert final["status"] == "data_gap"


# =============================================================================
# 3. H03 会诊意见及处置（03-01-05）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_h03_03_01_05_cdm_c09_complete_record_not_downgraded_by_pdf_lock() -> None:
    """H03 C09 解阻：CDM 自动模式下完整有效 consultation_record 缺书面处置（missing_feedback）在后续病程覆盖已证时判 non_compliant，
    未证覆盖时保持 data_gap；而单篇完整记录显性笼统反馈遵循主干 #258 口径直接判 non_compliant。"""
    rows = {
        "consultation_record": [
            {
                "document_id": "CONS-C09-1",
                "document_title": "请会诊执行记录",
                "record_time": "2026-10-02 15:30:00",
                "physician_sign": "李医师",
                "record_content": "请心内科会诊示：建议加用酒石酸美托洛尔片25mg每日两次口服，复查心电图。",
            }
        ],
        "daily_course_record": [],
        "senior_course_record": [],
        "discharge_record": [],
        "inpat_drug_order": [],
        "inpat_nondrug_order": [],
    }
    def _make_stub() -> _StubLLM:
        return _StubLLM(
            [
                {
                    "schema_version": f"{consult_rec.SCHEMA_VERSION}-opinions",
                    "documents": [
                        {
                            "ref": "consultation_record-1",
                            "scope": "ordinary",
                            "suggestion_state": "present",
                            "opinion_quotes": ["建议加用酒石酸美托洛尔片25mg每日两次口服，复查心电图。"],
                            "feedback_quotes": [],
                        }
                    ],
                },
                {
                    "schema_version": consult_rec.SCHEMA_VERSION,
                    "documents": [
                        {
                            "ref": "consultation_record-1",
                            "medications": [
                                {
                                    "action_quote": "建议加用酒石酸美托洛尔片25mg每日两次口服",
                                    "feedback_quote": "",
                                    "feedback_kind": "missing",
                                    "referent_quote": "",
                                    "gap_reason": "会诊后未见书面用药处置记录",
                                }
                            ],
                            "examinations": [
                                {
                                    "action_quote": "复查心电图",
                                    "feedback_quote": "",
                                    "feedback_kind": "missing",
                                    "referent_quote": "",
                                    "gap_reason": "会诊后未见书面检查安排记录",
                                }
                            ],
                            "therapies": [],
                            "other_actions": [],
                        }
                    ],
                },
            ]
        )

    # 1) 后续病程处置来源（daily_course_record / senior_course_record）覆盖完整时：
    #    CDM 自动模式不再被 PDF 专属锁阻断，直接判 non_compliant。
    with case_material.activate(
        _cdm_auto_state(rows, verified_sources=("daily_course_record", "senior_course_record"))
    ), material_review():
        session_proven = _build_session(
            (consult_rec.RULE_ID,),
            rows,
            verified_sources=("daily_course_record", "senior_course_record"),
        )
        exec_res = await consult_exec.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(consult_rec.RULE_ID,),
            decision_rule_ids=(consult_rec.RULE_ID,),
            institute_id="INST-C",
            patient_id="PAT-C",
            visit_id="VIS-C",
            source_schema=None,
            evidence_snapshot=session_proven.snapshot,
            evidence_materials=session_proven.materials,
            llm_client=_make_stub(),
        )
        reduced, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(consult_rec.RULE_ID,),
            snapshot=session_proven.snapshot,
            evidence_materials=session_proven.materials,
        )
    assert reduced.final_state.value == "non_compliant"
    assert reduced.reason_code == "requirement_violated"
    assert len(exec_res.decisions[0].positive_document_refs) == 1

    # 2) 后续病程来源未证明覆盖完整（coverage=unknown）时：
    #    严格遵守 H01 多文书允许型与 H03“合法处置来源完整”红线，不得误判医生漏写，保持 data_gap。
    with case_material.activate(_cdm_auto_state(rows)), material_review():
        session_unproven = _build_session((consult_rec.RULE_ID,), rows)
        exec_unproven = await consult_exec.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(consult_rec.RULE_ID,),
            decision_rule_ids=(consult_rec.RULE_ID,),
            institute_id="INST-C",
            patient_id="PAT-C",
            visit_id="VIS-C",
            source_schema=None,
            evidence_snapshot=session_unproven.snapshot,
            evidence_materials=session_unproven.materials,
            llm_client=_make_stub(),
        )
        reduced_unproven, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_unproven.decisions,
            expected_rule_ids=(consult_rec.RULE_ID,),
            snapshot=session_unproven.snapshot,
            evidence_materials=session_unproven.materials,
        )
    assert reduced_unproven.final_state.value == "data_gap"

    # 3) 主干 #258 优先口径：单篇完整会诊记录明确书写尾部笼统套话（本科室处理：遵会诊意见执行。），
    #    属自身明确缺陷，即使未提供三源覆盖证明也直接判 non_compliant。
    rows_generic = {
        **rows,
        "consultation_record": [
            {
                **rows["consultation_record"][0],
                "record_content": "请心内科会诊示：建议加用酒石酸美托洛尔片25mg每日两次口服，复查心电图。本科室处理：遵会诊意见执行。",
            }
        ],
    }
    stub_generic = _StubLLM(
        [
            {
                "schema_version": f"{consult_rec.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议加用酒石酸美托洛尔片25mg每日两次口服，复查心电图。"],
                        "feedback_quotes": ["遵会诊意见执行。"],
                    }
                ],
            },
            {
                "schema_version": consult_rec.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [
                            {
                                "action_quote": "建议加用酒石酸美托洛尔片25mg每日两次口服",
                                "feedback_quote": "遵会诊意见执行。",
                                "feedback_kind": "generic",
                                "referent_quote": "",
                                "gap_reason": "仅写遵会诊意见执行未写具体用药处置",
                            }
                        ],
                        "examinations": [
                            {
                                "action_quote": "复查心电图",
                                "feedback_quote": "遵会诊意见执行。",
                                "feedback_kind": "generic",
                                "referent_quote": "",
                                "gap_reason": "仅写遵会诊意见执行未写具体检查安排",
                            }
                        ],
                        "therapies": [],
                        "other_actions": [],
                    }
                ],
            },
        ]
    )
    with case_material.activate(_cdm_auto_state(rows_generic)), material_review():
        session_generic = _build_session((consult_rec.RULE_ID,), rows_generic)
        exec_generic = await consult_exec.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(consult_rec.RULE_ID,),
            decision_rule_ids=(consult_rec.RULE_ID,),
            institute_id="INST-C",
            patient_id="PAT-C",
            visit_id="VIS-C",
            source_schema=None,
            evidence_snapshot=session_generic.snapshot,
            evidence_materials=session_generic.materials,
            llm_client=stub_generic,
        )
        reduced_generic, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_generic.decisions,
            expected_rule_ids=(consult_rec.RULE_ID,),
            snapshot=session_generic.snapshot,
            evidence_materials=session_generic.materials,
        )
    assert reduced_generic.final_state.value == "non_compliant"
    assert reduced_generic.reason_code == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_h03_03_01_05_verified_consultation_absence_and_empty_table_rejection() -> None:
    """H03 无会诊正向排除：零会诊医嘱 + 零会诊表 + 非空病程/出院经 LLM 确认放行 not_applicable；空表绝不裸判 NA。"""
    # 1) 正向排除：有效非会诊医嘱 + 非空出院记录 + 受控 LLM 确认无院内会诊 -> not_applicable
    discharge_text = "患者因急性支气管炎住院5天，全程在本呼吸内科予抗感染、止咳化痰对症支持治疗，病情明显好转后出院。"
    rows_absent = {
        "consultation_record": [],
        "inpat_nondrug_order": [{"order_id": "O-1", "order_name": "二级护理", "order_status": "执行"}],
        "inpat_drug_order": [],
        "daily_course_record": [
            {
                "document_id": "DC-1",
                "document_title": "日常病程记录",
                "record_time": "2026-10-04 09:00:00",
                "record_content": "今日查房患者咳嗽明显缓解，体温正常，继续本科室抗感染方案。",
            }
        ],
        "senior_course_record": [],
        "discharge_record": [
            {
                "document_id": "DIS-1",
                "document_title": "出院记录",
                "discharge_time": "2026-10-06 10:00:00",
                "record_content": discharge_text,
            }
        ],
    }
    session_absent = _build_session((consult_rec.RULE_ID,), rows_absent)
    stub_absent = _StubLLM(
        [
            {
                "schema_version": consult_rec.CONSULTATION_ABSENCE_SCHEMA_VERSION,
                "status": "confirmed_no_consultation",
                "source_ref": "course-recon-discharge_record-1",
                "evidence_quote": "全程在本呼吸内科予抗感染、止咳化痰对症支持治疗",
            }
        ]
    )
    with case_material.activate(_cdm_auto_state(rows_absent)), material_review():
        exec_res = await consult_exec.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(consult_rec.RULE_ID,),
            decision_rule_ids=(consult_rec.RULE_ID,),
            institute_id="INST-C",
            patient_id="PAT-C",
            visit_id="VIS-C",
            source_schema=None,
            evidence_snapshot=session_absent.snapshot,
            evidence_materials=session_absent.materials,
            llm_client=stub_absent,
        )
        assert consult_rec.is_verified_consultation_absence(
            snapshot=session_absent.snapshot,
            materials=session_absent.materials,
        ) is True
        reduced, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(consult_rec.RULE_ID,),
            snapshot=session_absent.snapshot,
            evidence_materials=session_absent.materials,
        )
        final_absent = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(exec_res.customer_display_facts).get(consult_rec.RULE_ID),
            evidence_snapshot=session_absent.snapshot,
            evidence_materials=session_absent.materials,
        )
    assert reduced.final_state.value == "not_applicable"
    assert reduced.reason_code == "trigger_absent_complete"
    assert final_absent["status"] == "not_applicable"
    assert final_absent["reason_code"] == "trigger_absent_complete"

    # 2) 空表反例：零会诊表 + 全空病程/出院记录 -> 严禁空表裸判不适用，必须保持 data_gap
    rows_all_empty = {
        "consultation_record": [],
        "inpat_nondrug_order": [{"order_id": "O-1", "order_name": "二级护理", "order_status": "执行"}],
        "inpat_drug_order": [],
        "daily_course_record": [],
        "senior_course_record": [],
        "discharge_record": [],
    }
    session_empty = _build_session((consult_rec.RULE_ID,), rows_all_empty)
    with case_material.activate(_cdm_auto_state(rows_all_empty)), material_review():
        exec_empty = await consult_exec.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(consult_rec.RULE_ID,),
            decision_rule_ids=(consult_rec.RULE_ID,),
            institute_id="INST-C",
            patient_id="PAT-C",
            visit_id="VIS-C",
            source_schema=None,
            evidence_snapshot=session_empty.snapshot,
            evidence_materials=session_empty.materials,
            llm_client=stub_absent,
        )
        assert consult_rec.is_verified_consultation_absence(
            snapshot=session_empty.snapshot,
            materials=session_empty.materials,
        ) is False
        reduced_empty, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_empty.decisions,
            expected_rule_ids=(consult_rec.RULE_ID,),
            snapshot=session_empty.snapshot,
            evidence_materials=session_empty.materials,
        )
    assert reduced_empty.final_state.value == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_h03_03_01_05_course_reconstruction_compliant_and_redlines() -> None:
    """H03 空会诊表病程还原：可靠还原科室+意见+逐项书面落实（无24/48h限制）判 compliant；遵照执行/仅医嘱/无法还原均守红线。"""
    # 1) 可靠还原 + 72h 后上级查房具体书面落实 -> compliant
    opinion_text = "昨日请心内科会诊，会诊意见：考虑阵发性房颤，建议加用胺碘酮0.2g口服每日两次并复查动态心电图。"
    disp_text = "上级医师查房：已按心内科会诊意见加用胺碘酮0.2g每日两次口服控制心室率，并已预约明日行24小时动态心电图检查。"
    rows_recon = {
        "consultation_record": [],
        "inpat_nondrug_order": [{"order_id": "O-C1", "order_name": "请心内科会诊", "order_status": "执行", "prescribed_datetime": "2026-10-02 09:00:00"}],
        "inpat_drug_order": [],
        "daily_course_record": [
            {"document_id": "DC-C1", "document_title": "日常病程记录", "record_time": "2026-10-02 15:00:00", "record_content": opinion_text},
        ],
        "senior_course_record": [
            {"document_id": "SC-C2", "document_title": "上级医师查房记录", "record_time": "2026-10-05 16:00:00", "record_content": disp_text},
        ],
        "discharge_record": [],
    }
    session_recon = _build_session((consult_rec.RULE_ID,), rows_recon)
    stub_recon = _StubLLM(
        [
            {
                "schema_version": consult_rec.COURSE_CONSULTATION_SCHEMA_VERSION,
                "overall_status": "reconstructed_compliant",
                "consultations": [
                    {
                        "department": "心内科",
                        "course_ref": "course-recon-daily_course_record-1",
                        "opinion_quote": "建议加用胺碘酮0.2g口服每日两次并复查动态心电图。",
                        "disposition_ref": "course-recon-senior_course_record-1",
                        "disposition_quote": "已按心内科会诊意见加用胺碘酮0.2g每日两次口服控制心室率，并已预约明日行24小时动态心电图检查。",
                        "disposition_kind": "concrete_documented",
                    }
                ],
                "no_consultation_quote": "",
            }
        ]
    )
    with case_material.activate(_cdm_auto_state(rows_recon)), material_review():
        exec_res = await consult_exec.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(consult_rec.RULE_ID,),
            decision_rule_ids=(consult_rec.RULE_ID,),
            institute_id="INST-C",
            patient_id="PAT-C",
            visit_id="VIS-C",
            source_schema=None,
            evidence_snapshot=session_recon.snapshot,
            evidence_materials=session_recon.materials,
            llm_client=stub_recon,
        )
        reduced, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(consult_rec.RULE_ID,),
            snapshot=session_recon.snapshot,
            evidence_materials=session_recon.materials,
        )
    assert reduced.final_state.value == "compliant"
    assert reduced.reason_code == "requirement_satisfied"

    # 2) 红线反例：仅写“遵会诊意见执行”（即使模型误标 concrete_documented），Python 硬边界绝不放行 compliant！
    stub_generic_bypass = _StubLLM(
        [
            {
                "schema_version": consult_rec.COURSE_CONSULTATION_SCHEMA_VERSION,
                "overall_status": "reconstructed_compliant",
                "consultations": [
                    {
                        "department": "心内科",
                        "course_ref": "C-1",
                        "opinion_quote": "建议加用胺碘酮并复查心电图",
                        "disposition_ref": "C-1",
                        "disposition_quote": "遵会诊意见执行。",
                        "disposition_kind": "concrete_documented",
                    }
                ],
                "no_consultation_quote": "",
            }
        ]
    )
    generic_res = await consult_rec.check_course_reconstructed_consultations(
        course_documents=(
            {
                "ref": "C-1",
                "source": "daily_course_record",
                "time": "2026-10-02 15:00:00",
                "text": "心内科会诊意见：建议加用胺碘酮并复查心电图。遵会诊意见执行。",
            },
        ),
        llm_client=stub_generic_bypass,
    )
    assert generic_res.status != "compliant"
    assert generic_res.status == "data_gap"

    # 3) 红线反例：仅见会诊医嘱、病程无会诊记载 -> 绝不认定已完成会诊，也不判无会诊不适用（保持 data_gap）
    rows_order_only = {
        "consultation_record": [],
        "inpat_nondrug_order": [{"order_id": "O-C2", "order_name": "请神经内科会诊", "order_status": "执行", "prescribed_datetime": "2026-10-02 09:00:00"}],
        "inpat_drug_order": [],
        "daily_course_record": [
            {"document_id": "DC-PLAIN", "document_title": "日常病程记录", "record_time": "2026-10-03 09:00:00", "record_content": "患者今日精神可，继续原有基础治疗。"},
        ],
        "senior_course_record": [],
        "discharge_record": [],
    }
    session_order_only = _build_session((consult_rec.RULE_ID,), rows_order_only)
    with case_material.activate(_cdm_auto_state(rows_order_only)), material_review():
        exec_order_only = await consult_exec.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(consult_rec.RULE_ID,),
            decision_rule_ids=(consult_rec.RULE_ID,),
            institute_id="INST-C",
            patient_id="PAT-C",
            visit_id="VIS-C",
            source_schema=None,
            evidence_snapshot=session_order_only.snapshot,
            evidence_materials=session_order_only.materials,
            llm_client=stub_recon,
        )
        reduced_oo, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_order_only.decisions,
            expected_rule_ids=(consult_rec.RULE_ID,),
            snapshot=session_order_only.snapshot,
            evidence_materials=session_order_only.materials,
        )
    assert reduced_oo.final_state.value == "data_gap"

    # 4) 红线反例：无法可靠还原原始意见 -> 绝不判违规（保持 data_gap）
    stub_unrecon = _StubLLM(
        [
            {
                "schema_version": consult_rec.COURSE_CONSULTATION_SCHEMA_VERSION,
                "overall_status": "opinion_unreconstructable",
                "consultations": [],
                "no_consultation_quote": "",
            }
        ]
    )
    unrecon_res = await consult_rec.check_course_reconstructed_consultations(
        course_documents=(
            {
                "ref": "C-2",
                "source": "daily_course_record",
                "time": "2026-10-02 15:00:00",
                "text": "昨日已请心内科会诊，今日继续调整治疗方案。",
            },
        ),
        llm_client=stub_unrecon,
    )
    assert unrecon_res.status == "data_gap"


# =============================================================================
# 4. H10 转入转出记录跨表采信（10-02-01 / 10-02-02）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_h10_10_02_formal_planned_start_and_physician_sign_datetime() -> None:
    """H10 正式表优先：支持医嘱 planned_start_datetime 备选与已投影 physician_sign_datetime / treatment_course。"""
    rows = {
        "inpat_nondrug_order": [
            {
                "document_id": "ORD-T1",
                "order_id": "ORD-T1",
                "order_name": "转入心内科",
                "order_status": "执行",
                "planned_start_datetime": "2026-10-03 10:00:00",
            }
        ],
        "transfer_out_record": [
            {
                "document_id": "TO-1",
                "transferout_department": "呼吸内科",
                "transferin_department": "心内科",
                "physician_sign_datetime": "2026-10-03 09:30:00",
                "treatment_course": "入院后予抗感染及氧疗，因合并快速房颤转心内科专科诊治。",
            }
        ],
        "transfer_in_record": [
            {
                "document_id": "TI-1",
                "transferout_department": "呼吸内科",
                "transferin_department": "心内科",
                "physician_sign_datetime": "2026-10-03 14:00:00",
                "current_situation": "患者转入心内科时心率112次/分，血压平稳，转入计划继续控心率抗凝评估。",
            }
        ],
    }
    session = _build_session(
        ("LX0609-10-02-01", "LX0609-10-02-02"),
        rows,
        evaluation_as_of_date="2026-10-10",
    )
    with case_material.activate(_cdm_auto_state(rows)), material_review():
        exec_res = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-10-02-01", "LX0609-10-02-02"),
            decision_rule_ids=("LX0609-10-02-01", "LX0609-10-02-02"),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = {
            item.rule_id: item
            for item in bind_and_reduce_luxian_0609_rule_decisions(
                decisions=exec_res.decisions,
                expected_rule_ids=("LX0609-10-02-01", "LX0609-10-02-02"),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        }
    assert reduced["LX0609-10-02-01"].final_state.value == "compliant"
    assert reduced["LX0609-10-02-02"].final_state.value == "compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_h10_10_02_daily_course_standalone_transfer_accepted_and_submit_or_discharge_rejected() -> None:
    """H10 跨表采信：专用表为空时采信 daily_course_record 独立规范转科记录；严禁 submit_datetime 替代真实时间与出院简述替代。"""
    order_row = {
        "document_id": "ORD-T2",
        "order_id": "ORD-T2",
        "order_name": "转入心内科",
        "order_status": "执行",
        "prescribed_datetime": "2026-10-03 10:00:00",
    }
    daily_transfer_out = {
        "document_id": "DC-TO-1",
        "document_title": "转出记录",
        "record_time": "2026-10-03 09:40:00",
        "record_content": (
            "转出科室：呼吸内科。转入科室：心内科。"
            "诊疗经过：患者因咳嗽伴胸闷入院，予抗感染治疗后肺部症状缓解。"
            "转科原因：住院期间反复发作快速型心房颤动，需心内科专科治疗。"
            "目前情况：神志清，心率118次/分，血压125/78mmHg，注意事项：转运途中持续心电监护。"
        ),
    }
    daily_transfer_in = {
        "document_id": "DC-TI-1",
        "document_title": "转入记录",
        "record_time": "2026-10-03 13:20:00",
        "record_content": (
            "转出科室：呼吸内科。转入科室：心内科。"
            "诊疗经过：因肺炎合并阵发性房颤由呼吸内科转入我科。"
            "目前情况：查体神志清，心律绝对不齐，转入诊断：阵发性心房颤动。"
            "转入诊疗计划：完善动态心电图及心脏彩超，予胺碘酮控制心室率并评估抗凝方案。"
        ),
    }

    # 1) 正向：专用表为空，daily_course_record 含独立完整规范转出/转入记录（带真实 record_time）-> 10-02-01/02 均 compliant
    rows_daily_ok = {
        "inpat_nondrug_order": [order_row],
        "transfer_in_record": [],
        "transfer_out_record": [],
        "daily_course_record": [daily_transfer_out, daily_transfer_in],
    }
    session_ok = _build_session(
        ("LX0609-10-02-01", "LX0609-10-02-02"),
        rows_daily_ok,
        evaluation_as_of_date="2026-10-10",
        additional_sources=("daily_course_record",),
    )
    with case_material.activate(_cdm_auto_state(rows_daily_ok)), material_review():
        exec_ok = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-10-02-01", "LX0609-10-02-02"),
            decision_rule_ids=("LX0609-10-02-01", "LX0609-10-02-02"),
            evidence_snapshot=session_ok.snapshot,
            evidence_materials=session_ok.materials,
        )
        reduced_ok = {
            item.rule_id: item
            for item in bind_and_reduce_luxian_0609_rule_decisions(
                decisions=exec_ok.decisions,
                expected_rule_ids=("LX0609-10-02-01", "LX0609-10-02-02"),
                snapshot=session_ok.snapshot,
                evidence_materials=session_ok.materials,
            )
        }
    assert reduced_ok["LX0609-10-02-01"].final_state.value == "compliant"
    assert reduced_ok["LX0609-10-02-02"].final_state.value == "compliant"

    # 2) 红线反例：daily_course_record 仅有 submit_datetime、缺 record_time/record_datetime -> 严禁拿 submit_datetime 替代真实时间！
    submit_only_in = {
        **{k: v for k, v in daily_transfer_in.items() if k != "record_time"},
        "submit_datetime": "2026-10-03 13:20:00",
    }
    with material_review():
        submit_outcome = transfer_documentation.evaluate_transfer_documentation(
            rule_id="LX0609-10-02-01",
            nondrug_order_error="",
            transfer_in_error="",
            transfer_out_error="",
            nondrug_order_rows=(order_row,),
            transfer_in_rows=(),
            transfer_out_rows=(),
            daily_course_rows=(daily_transfer_out, submit_only_in),
            evaluation_horizon_datetime=datetime(2026, 10, 10, 12, 0, 0),
        )
    assert submit_outcome.final_state == "data_gap"
    assert submit_outcome.reason_code == "authoritative_time_missing"

    # 3) 红线反例：出院记录简述或普通日常病程顺口提及曾经转科 -> 严禁替代正式转入/转出记录！
    discharge_brief = {
        "document_id": "DIS-BRIEF",
        "document_title": "出院记录",
        "record_time": "2026-10-03 13:00:00",
        "record_content": "转出科室：呼吸内科，转入科室：心内科。诊疗经过：住院期间曾转入心内科治疗后好转出院。转科原因：房颤。目前情况：平稳。转入诊疗计划：出院随访。",
    }
    ordinary_brief = {
        "document_id": "DC-BRIEF",
        "document_title": "日常病程记录",
        "record_time": "2026-10-03 13:00:00",
        "record_content": "患者今日已由呼吸内科转入心内科，病情平稳，继续观察。",
    }
    assert transfer_documentation.extract_daily_course_transfer_records(
        (discharge_brief, ordinary_brief),
        kind="transfer_in",
    ) == ()
    assert transfer_documentation.extract_daily_course_transfer_records(
        (discharge_brief, ordinary_brief),
        kind="transfer_out",
    ) == ()
    with material_review():
        brief_outcome = transfer_documentation.evaluate_transfer_documentation(
            rule_id="LX0609-10-02-02",
            nondrug_order_error="",
            transfer_in_error="",
            transfer_out_error="",
            nondrug_order_rows=(order_row,),
            transfer_in_rows=(),
            transfer_out_rows=(),
            daily_course_rows=(discharge_brief, ordinary_brief),
            source_coverage_complete=True,
        )
    assert brief_outcome.final_state == "non_compliant"
    assert brief_outcome.reason_code == "required_document_missing"
