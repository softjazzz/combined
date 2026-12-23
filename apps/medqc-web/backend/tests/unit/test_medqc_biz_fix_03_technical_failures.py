"""MEDQC-BIZ-FIX-03 Track-1 永久回归单测：
覆盖 01-02-02 / 08-01-04 / 08-02-02 / 09-01-02 / 10-02-01 五条规则技术错误治理，
以及最小脱敏 model_failure_diagnostics 从执行器 -> Finalizer -> 失败落盘 -> 部分读回 -> 双角色投影的全链路校验。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import (
    automatic_material_scope as auto_scope,
    case_material_snapshot as snapshot_ctx,
    luxian_0609_result_aggregator as aggregator,
)
from app.services.case_identity import CaseRef
from app.services.luxian_0609 import (
    continuity_result_mapping,
    oncology_plan_facts,
    rescue_record_completeness,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    CUSTOMER_RESULT_CONTRACT_VIOLATION,
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.course_quality import rule_077
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document import discharge_approval_extraction
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.native_tumor_pathology_execution import (
    execute_luxian_0609_native_tumor_pathology_rules,
)
from app.services.luxian_0609_result_schema import CANONICAL_RESULT_DELIVERY_MODE
from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
from app.services.material_review import material_review
from app.services.qc_workspace.execution_failure import (
    _build_luxian_execution_failure_record,
    build_model_failure_diagnostics,
    sanitize_model_failure_diagnostics,
)
from app.services.qc_workspace.partial_record_read import read_saved_partial_record
from app.services.qc_workspace.result_role_projection import project_saved_result


_CREATED_AT = "2026-12-10T12:00:00+08:00"
_EVAL_DATE = "2026-12-10"
_REF = CaseRef("SYN-INST", "SYN-PAT-001", "SYN-VIS-001")


def _auto_scope(status: str, row_count: int) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": row_count,
        "publication": "receipt_unverified",
    }


def _make_session(
    rule_ids: tuple[str, ...],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    scopes: Mapping[str, Mapping[str, Any]] | None = None,
):
    scope_map = dict(scopes or {})

    def _read_rows(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        raw_rows = rows_by_source.get(source_key)
        if raw_rows is None and source_key == "inpat_registration.discharge_horizon":
            raw_rows = rows_by_source.get("inpat_registration", ())
        if raw_rows is None and source_key == "evaluation_context.horizon":
            reg_rows = rows_by_source.get("inpat_registration") or ()
            dis_dt = (reg_rows[0].get("discharge_datetime") if reg_rows else None) or f"{_EVAL_DATE} 12:00:00"
            raw_rows = (
                {
                    "evaluation_as_of_date": _EVAL_DATE,
                    "evaluation_horizon_policy": "authoritative_discharge",
                    "evaluation_horizon_datetime": dis_dt,
                    "discharge_datetime": dis_dt,
                    "discharge_date": str(dis_dt)[:10],
                },
            )
        rows = tuple(dict(r) for r in (raw_rows or ()))
        sc = scope_map.get(source_key) or _auto_scope("available" if rows else "empty_unconfirmed", len(rows))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=dict(sc),
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id=_REF.institute_id,
        patient_id=_REF.patient_id,
        visit_id=_REF.visit_id,
        source_schema="cdm",
        created_at=_CREATED_AT,
        evaluation_as_of_date=_EVAL_DATE,
        row_reader=_read_rows,
    )


class _ScriptedCapableClient:
    """模拟真实客户端（可显式切换 strict_json_schema=False 以贴合 qwen3.6-35b-a3b 行为）。"""

    def __init__(
        self,
        replies: Sequence[dict[str, Any] | str],
        *,
        strict_schema: bool = False,
        disable_thinking: bool = False,
        finish_reasons: Sequence[str] | None = None,
    ) -> None:
        self._replies = list(replies)
        self._strict_schema = strict_schema
        self._disable_thinking = disable_thinking
        self._finish_reasons = list(finish_reasons or [])
        self.prompts: list[str] = []
        self.kwargs_list: list[dict[str, Any]] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    def supports_structured_disable_thinking(self) -> bool:
        return self._disable_thinking

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        idx = len(self.prompts)
        self.prompts.append(prompt)
        self.kwargs_list.append(kwargs)
        raw = self._replies[min(idx, len(self._replies) - 1)]
        content = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        finish = (
            self._finish_reasons[min(idx, len(self._finish_reasons) - 1)]
            if self._finish_reasons
            else "stop"
        )
        return {
            "choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 110, "completion_tokens": 45, "total_tokens": 155},
        }


# ===========================================================================
# 1. LX0609-01-02-02（首次病程鉴别诊断相关性）
# ===========================================================================


def _first_course_row_077(body: str | None = None) -> dict[str, Any]:
    text = body or (
        "首次病程记录 主诉：咳嗽咳痰5天。 "
        "病例特点：中年男性，5天前受凉后出现咳嗽、咳黄黏痰伴低热38.1℃，胸部CT示右下肺斑片状渗出影。 "
        "初步诊断：1.社区获得性肺炎 2.原发性高血压。 "
        "诊断依据：急性起病，发热咳嗽及右下肺渗出影。 "
        "鉴别诊断：1.肺结核：多有午后低热盗汗，必要时查痰抗酸杆菌排除；"
        "2.支气管肺癌：可有刺激性咳嗽及占位病变，本例暂不支持。 "
        "诊疗计划：1.完善痰培养；2.予抗感染及祛痰对症治疗。"
    )
    return {
        "document_id": "SYN-FC-077-1",
        "document_title": "首次病程记录",
        "document_status": "Save",
        "record_content": text,
    }


@pytest.mark.unit
def test_010202_single_line_differential_stops_before_treatment_plan() -> None:
    row = _first_course_row_077()
    diff_text = rule_077._differential_text(row)
    assert "肺结核" in diff_text and "支气管肺癌" in diff_text
    assert "诊疗计划" not in diff_text
    assert "完善痰培养" not in diff_text
    # 单行多诊断（1.社区获得性肺炎 2.原发性高血压）必须准确保留第一诊断，绝不丢弃首项编号导致错取第二诊断
    diag_items = rule_077._first_course_row_diagnosis(row)
    assert diag_items[0] == "社区获得性肺炎"
    assert "原发性高血压" in diag_items


@pytest.mark.unit
@pytest.mark.asyncio
async def test_010202_spaced_heading_structured_first_and_conflict_non_concatenation() -> None:
    # 1) 复用 explicit_sections()：支持字间空格标题“鉴 别 诊 断：”及引号/括号/外层冒号嵌套安全
    spaced_body = (
        "首次病程记录 主诉：咳嗽咳痰5天。 "
        "现病史：外院记录“鉴别诊断：急性阑尾炎”，（鉴别诊断：胆囊炎）。"
        "既往参考：鉴别诊断：胃炎。\n"
        "初步诊断：1.社区获得性肺炎。 "
        "鉴 别 诊 断：1.肺结核：午后低热盗汗；2.支气管肺癌：占位性病变。 "
        "诊 疗 计 划：1.完善痰培养；2.抗感染治疗。"
    )
    extracted = rule_077._differential_text({"document_id": "FC-SPACED", "record_content": spaced_body})
    assert "肺结核" in extracted and "支气管肺癌" in extracted
    assert "急性阑尾炎" not in extracted
    assert "胆囊炎" not in extracted
    assert "胃炎" not in extracted
    assert "诊疗计划" not in extracted and "完善痰培养" not in extracted

    # 2) 结构化 differential_diagnosis 与正文显式「鉴别诊断」兼容时优先取结构化且不拼接；实质冲突时严格 fail-closed
    compatible_structured_row = {
        "document_id": "FC-STRUCT-COMPAT",
        "document_title": "首次病程记录",
        "document_status": "Save",
        "differential_diagnosis": "1.肺结核：低热盗汗。",
        "record_content": (
            "首次病程记录 初步诊断：1.社区获得性肺炎。"
            "鉴别诊断：1.肺结核：低热盗汗，必要时查痰抗酸杆菌排除。"
            "诊疗计划：抗感染治疗。"
        ),
    }
    diff_compat, compat_conflict = rule_077._differential_text_with_conflict(compatible_structured_row)
    assert compat_conflict is False
    assert diff_compat == "1.肺结核：低热盗汗。"
    assert "痰找抗酸杆菌" not in diff_compat

    reordered_compat_row = {
        "document_id": "FC-STRUCT-REORDER",
        "document_title": "首次病程记录",
        "document_status": "Save",
        "differential_diagnosis": "肺结核、支气管肺癌",
        "record_content": (
            "首次病程记录 初步诊断：1.社区获得性肺炎。"
            "鉴别诊断：1.支气管肺癌：占位性病变；2.肺结核：低热盗汗。"
            "诊疗计划：抗感染治疗。"
        ),
    }
    assert rule_077._differential_text_with_conflict(reordered_compat_row) == ("肺结核、支气管肺癌", False)

    # 3) 结构化 vs 正文显式「鉴别诊断」冲突、多结构化字段冲突、正文多处冲突栏目：绝不静默拼接或偏好，严格 fail-closed 为 data_gap（0 次模型调用）
    for conflict_row in (
        {
            "document_id": "FC-STRUCT-CONF-CODEX",
            "document_title": "首次病程记录",
            "document_status": "Save",
            "differential_diagnosis": "肺结核",
            "record_content": "初步诊断：1.社区获得性肺炎。鉴别诊断：急性阑尾炎。",
        },
        {
            "document_id": "FC-STRUCT-1",
            "document_title": "首次病程记录",
            "document_status": "Save",
            "differential_diagnosis": "1.肺结核：低热盗汗，痰找抗酸杆菌排除。",
            "record_content": (
                "首次病程记录 初步诊断：1.社区获得性肺炎。"
                "鉴别诊断：1.急性阑尾炎：右下腹转移性疼痛。"
                "诊疗计划：抗感染治疗。"
            ),
        },
        {
            "document_id": "FC-STRUCT-CONF-POLARITY",
            "document_title": "首次病程记录",
            "document_status": "Save",
            "differential_diagnosis": "肺结核",
            "record_content": "初步诊断：1.社区获得性肺炎。鉴别诊断：无需鉴别。",
        },
        {
            "document_id": "FC-STRUCT-CONF-LATERALITY",
            "document_title": "首次病程记录",
            "document_status": "Save",
            "differential_diagnosis": "右肺腺癌",
            "record_content": "初步诊断：1.社区获得性肺炎。鉴别诊断：左肺腺癌。",
        },
        {
            "document_id": "FC-STRUCT-CONF-MODIFIER",
            "document_title": "首次病程记录",
            "document_status": "Save",
            "differential_diagnosis": "急性支气管炎",
            "record_content": "初步诊断：1.社区获得性肺炎。鉴别诊断：急性阑尾炎。",
        },
        {
            "document_id": "FC-CONF-1",
            "document_title": "首次病程记录",
            "document_status": "Save",
            "differential_diagnosis": "1.肺结核：低热盗汗。",
            "differential_diagnoses": "1.急性阑尾炎：右下腹痛。",
            "record_content": "初步诊断：1.社区获得性肺炎。",
        },
        {
            "document_id": "FC-CONF-2",
            "document_title": "首次病程记录",
            "document_status": "Save",
            "record_content": (
                "初步诊断：1.社区获得性肺炎。\n"
                "鉴别诊断：1.肺结核。\n"
                "鉴别诊断：1.急性阑尾炎。\n"
                "诊疗计划：抗感染。"
            ),
        },
    ):
        assert rule_077._differential_text_with_conflict(conflict_row) == ("", True)
        assert rule_077._differential_text(conflict_row) == ""
        session = _make_session(
            ("LX0609-01-02-02",),
            {"first_course_record": [conflict_row], "first_course_record_diagnosis": []},
        )
        client = _ScriptedCapableClient(
            [{"relation_state": "related", "rationale_code": "same_clinical_problem", "medical_analysis": "不应调用", "evidence_id": ""}],
            strict_schema=False,
        )
        with material_review():
            execution = await rule_077.evaluate_rule_077(
                snapshot=session.snapshot,
                materials=session.materials,
                llm_client=client,
            )
        assert execution.llm_call_count == 0
        assert execution.decision.evidence_state is EvidenceState.DATA_GAP
        assert execution.decision.reason_code == "linkage_unresolved"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,rationale,evidence_id,expected_status,expected_reason",
    [
        ("related", "same_clinical_problem", "[p01]", "compliant", "requirement_satisfied"),
        ("related", "same_clinical_problem", "【p01】", "compliant", "requirement_satisfied"),
        ("related", "same_clinical_problem", None, "compliant", "requirement_satisfied"),
        ("unknown", "insufficient_information", None, "data_gap", "semantic_extraction_unresolved"),
        ("unrelated", "no_related_item", "[p01]", "non_compliant", "requirement_violated"),
        ("unrelated", "no_related_item", "【p01】", "non_compliant", "requirement_violated"),
        ("unrelated", "no_related_item", None, "technical_error", "model_invalid_output"),
        ("unrelated", "no_related_item", "[p99]", "technical_error", "model_invalid_output"),
    ],
)
async def test_010202_evidence_id_normalization_and_strict_unrelated_guard(
    state: str,
    rationale: str,
    evidence_id: Any,
    expected_status: str,
    expected_reason: str,
) -> None:
    session = _make_session(
        ("LX0609-01-02-02",),
        {"first_course_record": [_first_course_row_077()], "first_course_record_diagnosis": []},
    )
    client = _ScriptedCapableClient(
        [
            {
                "relation_state": state,
                "rationale_code": rationale,
                "medical_analysis": "鉴别诊断列举的肺结核与支气管肺癌是否围绕第一诊断社区获得性肺炎展开已核对。",
                "evidence_id": evidence_id,
            }
        ],
        strict_schema=False,
    )
    with material_review():
        execution = await rule_077.evaluate_rule_077(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(execution.decision,),
            expected_rule_ids=("LX0609-01-02-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced[0],
            raw_customer_display_facts=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert final["status"] == expected_status
    assert final["reason_code"] == expected_reason
    if expected_status == "technical_error":
        # 不合法 unrelated 经过有界 1 次重试后仍必须 fail-closed，且最多调用 2 次
        assert execution.llm_call_count == 2
        diag = (final.get("metadata") or {}).get("model_failure_diagnostics")
        assert diag is not None
        assert diag["rule_id"] == "LX0609-01-02-02"
        assert diag["error_subtype"] == "model_invalid_output"
        assert diag["model_called"] is True
    else:
        assert execution.llm_call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_010202_context_truncated_on_unrelated_returns_data_gap_source_truncated() -> None:
    long_bg = "一般检查正常，生命体征平稳。" * 1000
    body = (
        f"首次病程记录 主诉：咳嗽5天。 病例特点：{long_bg} "
        "初步诊断：1.社区获得性肺炎。 "
        "鉴别诊断：1.急性阑尾炎：右下腹痛。 "
        "诊疗计划：抗感染治疗。"
    )
    session = _make_session(
        ("LX0609-01-02-02",),
        {"first_course_record": [_first_course_row_077(body)], "first_course_record_diagnosis": []},
    )
    client = _ScriptedCapableClient(
        [
            {
                "relation_state": "unrelated",
                "rationale_code": "no_related_item",
                "medical_analysis": "已写鉴别诊断急性阑尾炎不能解释第一诊断社区获得性肺炎的咳嗽咳痰发热及肺部病变。",
                "evidence_id": "p01",
            }
        ],
        strict_schema=False,
    )
    with material_review():
        execution = await rule_077.evaluate_rule_077(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=client,
        )
    assert execution.decision.evidence_state is EvidenceState.DATA_GAP
    assert execution.decision.reason_code == "source_truncated"
    assert execution.llm_call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_010202_bounded_1_retry_recovery_and_length_truncation_diagnostics() -> None:
    session = _make_session(
        ("LX0609-01-02-02",),
        {"first_course_record": [_first_course_row_077()], "first_course_record_diagnosis": []},
    )
    # 1) 首轮格式坏输出 -> 第 2 轮有界修复恢复成功（即使 strict_schema=False 如 qwen3.6-35b-a3b）
    recover_client = _ScriptedCapableClient(
        [
            "not-valid-json",
            {
                "relation_state": "related",
                "rationale_code": "same_clinical_problem",
                "medical_analysis": "鉴别诊断肺结核与肺癌均围绕社区获得性肺炎的咳嗽发热展开。",
                "evidence_id": "p01",
            },
        ],
        strict_schema=False,
    )
    with material_review():
        exec_ok = await rule_077.evaluate_rule_077(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=recover_client,
        )
    assert exec_ok.llm_call_count == 2
    assert "格式修正提示" in recover_client.prompts[1]
    assert exec_ok.decision.qc_direction is QcDirection.SATISFIED

    # 2) 两轮均因 finish_reason="length" 截断 -> 有界最多 2 次调用，产出 model_output_truncated 诊断
    trunc_client = _ScriptedCapableClient(
        ["{\"relation_state\": \"related\"", "{\"relation_state\": \"related\""],
        strict_schema=False,
        finish_reasons=["length", "length"],
    )
    with material_review():
        exec_trunc = await rule_077.evaluate_rule_077(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=trunc_client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(exec_trunc.decision,),
            expected_rule_ids=("LX0609-01-02-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced[0],
            raw_customer_display_facts=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert exec_trunc.llm_call_count == 2
    assert final["status"] == "technical_error"
    assert final["reason_code"] == "model_output_truncated"
    diag = (final.get("metadata") or {}).get("model_failure_diagnostics")
    assert diag is not None
    assert diag["error_subtype"] == "model_output_truncated"
    assert diag["finish_reason"] == "length"
    assert diag["execution_stage"] == "response_parse"
    assert "json_payload_invalid" in (diag.get("validation_codes") or [])


# ===========================================================================
# 2. LX0609-08-01-04（恶性肿瘤出院治疗/随访计划）
# ===========================================================================


def _oncology_discharge_doc() -> dict[str, Any]:
    advice = (
        "1.出院后注意休息，定期监测血常规及肝肾功能；"
        "2.嘱患者3周后返我院肿瘤科门诊复诊并评估下一周期辅助化疗及复查胸部CT；"
        "3.不适随诊。"
    )
    return {
        "document_id": "SYN-DIS-ONC-01",
        "document_title": "出院记录",
        "document_status": "Save",
        "discharge_datetime": "2026-12-10 10:00:00",
        "record_content": (
            "出院记录 入院诊断：右肺腺癌术后（pT2aN0M0）。\n"
            "诊疗经过：本次住院予第2周期培美曲塞联合顺铂辅助化疗，过程顺利。\n"
            "出院情况：患者一般情况良好，生命体征平稳。\n"
            f"出院医嘱：{advice}"
        ),
        "discharge_order": advice,
    }


@pytest.mark.unit
def test_080104_v3_indexed_and_v2_legacy_quote_parsing_and_strict_rejections() -> None:
    doc = _oncology_discharge_doc()
    sentences = oncology_plan_facts.plan_sentences(doc)
    catalog = oncology_plan_facts.sentence_catalog(sentences)
    target_sid = next(sid for sid, txt in catalog.items() if "3周后" in txt)
    target_sent = catalog[target_sid]

    # v3 编号协议：both / treatment / follow_up / explicit_no_plan / not_documented / unknown / 括号与大写归一化
    for state, raw_sid, expected in [
        ("both", target_sid, "both"),
        ("treatment", f"[{target_sid}]", "treatment"),
        ("follow_up", target_sid.upper(), "follow_up"),
        ("explicit_no_plan", target_sid, "explicit_no_plan"),
        ("not_documented", target_sid, "not_documented"),
        ("unknown", "", "unknown"),
        ("unknown", None, "unknown"),
    ]:
        payload = json.dumps(
            {
                "schema_version": oncology_plan_facts.INDEXED_VERSION,
                "state": state,
                "sentence_id": raw_sid,
            },
            ensure_ascii=False,
        )
        assert oncology_plan_facts.plan_state(payload, sentences, document=doc) == expected

    # v2 兼容协议：精确原文与去句末标点唯一匹配
    for quote in (target_sent, target_sent.rstrip("。；;")):
        v2_payload = json.dumps(
            {
                "schema_version": oncology_plan_facts.VERSION,
                "state": "both",
                "quote": quote,
            },
            ensure_ascii=False,
        )
        assert oncology_plan_facts.plan_state(v2_payload, sentences, document=doc) == "both"

    # 反例：目录外编号、额外字段（含 qwen3.6 曾偶发的 "unknown": ""）、捏造引文均必须抛出 ValueError
    for bad_payload in (
        {
            "schema_version": oncology_plan_facts.INDEXED_VERSION,
            "state": "both",
            "sentence_id": "s99",
        },
        {
            "schema_version": oncology_plan_facts.INDEXED_VERSION,
            "state": "follow_up",
            "sentence_id": target_sid,
            "unknown": "",
        },
        {
            "schema_version": oncology_plan_facts.VERSION,
            "state": "both",
            "quote": "模型自行捏造的随访安排。",
        },
    ):
        with pytest.raises(ValueError):
            oncology_plan_facts.plan_state(
                json.dumps(bad_payload, ensure_ascii=False),
                sentences,
                document=doc,
            )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_080104_e2e_bounded_1_retry_and_sanitized_diagnostics() -> None:
    doc = _oncology_discharge_doc()
    sentences = oncology_plan_facts.plan_sentences(doc)
    catalog = oncology_plan_facts.sentence_catalog(sentences)
    target_sid = next(sid for sid, txt in catalog.items() if "3周后" in txt)

    rows_by_source = {
        "diagnosis": [{"diagnosis_id": "DG-1", "diagnosis_code": "C34.900", "diagnosis_name": "右肺恶性肿瘤", "diagnosis_type": "出院诊断"}],
        "discharge_record_diagnosis": [{"diagnosis_id": "DG-1", "diagnosis_code": "C34.900", "diagnosis_name": "右肺恶性肿瘤", "diagnosis_type": "出院诊断"}],
        "pathology_exam_report": [],
        "inpat_registration": [{"inpat_id": "REG-1", "admission_datetime": "2026-12-01 09:00:00", "discharge_datetime": "2026-12-10 10:00:00"}],
        "discharge_record": [doc],
        "death_record": [],
    }
    rid = "LX0609-08-01-04"
    wrapper = get_luxian_0609_rule(rid)

    # 1) 首轮带非法额外键 "unknown": "" -> 第 2 轮有界修复成功（即使 strict_schema=False）
    session_ok = _make_session((rid,), rows_by_source)
    recover_client = _ScriptedCapableClient(
        [
            {
                "schema_version": oncology_plan_facts.INDEXED_VERSION,
                "state": "both",
                "sentence_id": target_sid,
                "unknown": "",
            },
            {
                "schema_version": oncology_plan_facts.INDEXED_VERSION,
                "state": "both",
                "sentence_id": target_sid,
            },
        ],
        strict_schema=False,
    )
    with material_review():
        exec_ok = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[wrapper],
            evidence_payload={},
            institute_id=_REF.institute_id,
            patient_id=_REF.patient_id,
            visit_id=_REF.visit_id,
            source_schema="cdm",
            llm_client=recover_client,
            evidence_snapshot=session_ok.snapshot,
            evidence_materials=session_ok.materials,
        )
        reduced_ok = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_ok.decisions,
            expected_rule_ids=(rid,),
            snapshot=session_ok.snapshot,
            evidence_materials=session_ok.materials,
        )
    assert exec_ok.llm_call_count == 2
    assert reduced_ok[0].final_state.value == "compliant"

    # 2) 两轮均输出目录外编号 -> 稳定返回 technical_error / model_invalid_output 并携带脱敏诊断
    session_fail = _make_session((rid,), rows_by_source)
    fail_client = _ScriptedCapableClient(
        [
            {
                "schema_version": oncology_plan_facts.INDEXED_VERSION,
                "state": "both",
                "sentence_id": "s99",
            },
            {
                "schema_version": oncology_plan_facts.INDEXED_VERSION,
                "state": "both",
                "sentence_id": "s99",
            },
        ],
        strict_schema=False,
    )
    with material_review():
        exec_fail = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[wrapper],
            evidence_payload={},
            institute_id=_REF.institute_id,
            patient_id=_REF.patient_id,
            visit_id=_REF.visit_id,
            source_schema="cdm",
            llm_client=fail_client,
            evidence_snapshot=session_fail.snapshot,
            evidence_materials=session_fail.materials,
        )
        reduced_fail = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_fail.decisions,
            expected_rule_ids=(rid,),
            snapshot=session_fail.snapshot,
            evidence_materials=session_fail.materials,
        )
        final_fail = finalize_luxian_0609_reduced_customer_result(
            decision=reduced_fail[0],
            raw_customer_display_facts=dict(exec_fail.customer_display_facts).get(rid),
            evidence_snapshot=session_fail.snapshot,
            evidence_materials=session_fail.materials,
        )
    assert exec_fail.llm_call_count == 2
    assert final_fail["status"] == "technical_error"
    assert final_fail["reason_code"] == "model_invalid_output"
    diag = (final_fail.get("metadata") or {}).get("model_failure_diagnostics")
    assert diag is not None
    assert diag["rule_id"] == rid
    assert diag["execution_stage"] == "evidence_validation"
    assert diag["error_subtype"] == "model_invalid_output"
    assert diag["validation_codes"] == ["evidence_invalid"]
    assert diag["model_called"] is True


# ===========================================================================
# 3. LX0609-08-02-02（出院前上级医师同意出院记录）
# ===========================================================================


@pytest.mark.unit
@pytest.mark.parametrize(
    "text,should_match",
    [
        # 明确正向出院处置
        ("主任查房指示：病情平稳，可带药出院。", True),
        ("副主任医师查房：症状明显减轻，拟出院。", True),
        ("主任医师同意病情好转出院。", True),
        ("主任医师查房同意今日出院", True),
        ("副主任医师查房，指示病情好转，准予今日出院", True),
        ("主任查房：病情平稳，可予办理出院", True),
        ("主治医师同意明日办理出院", True),
        ("主任医师向家属交代病情后同意今日出院。", True),
        ("主治医师查房后准予离院。", True),
        ("请示上级医生后办理出院手续。", True),
        ("患者及家属要求出院，经请示上级医师同意今日出院。", True),
        # 出院后嘱咐/医嘱标题
        ("出院医嘱：注意休息，避免劳累。", False),
        ("嘱患者出院后随访复查血常规。", False),
        ("已开具出院带药处方一份。", False),
        # 主体错误（非上级医师同意：含 Codex R2 反例与分句归属变体）
        ("患者要求出院。", False),
        ("家属要求出院。", False),
        ("患者及家属要求出院。", False),
        ("主任医师查房：患者要求今日出院。", False),
        ("主任查房，家属同意今日出院", False),
        ("主任查房，家属同意今日出院。", False),
        ("主任查房：病情平稳，患者同意今日出院。", False),
        ("住院医师拟明日出院。", False),
        ("住院医师：拟明日出院", False),
        ("住院医师：拟明日出院。", False),
        ("住院医师查房：病情平稳，拟明日出院。", False),
        ("规培医师：同意今日出院。", False),
        ("值班医师：拟明日出院。", False),
        ("进修医师：今日出院。", False),
        ("实习医师：拟明日出院。", False),
        ("经治医师：拟明日出院。", False),
        # 否定表述（含 Codex R2 反例与不适合/尚不具备/推迟/延期等变体）
        ("主任医师认为目前不适合今日出院", False),
        ("主任医师认为目前不适合今日出院。", False),
        ("主任医师查房：尚不具备出院条件。", False),
        ("主任医师查房：暂不适合今日出院。", False),
        ("主任医师查房：不可今日出院。", False),
        ("主任医师查房：不能今日出院。", False),
        ("主任医师查房：反对今日出院。", False),
        ("主任医师查房：推迟出院。", False),
        ("主任医师查房：延期出院。", False),
        ("主任医师查房：暂不考虑出院。", False),
        ("主任医师查房：暂缓出院。", False),
        ("主任医师查房：暂不宜出院。", False),
        ("主任医师查房：不同意出院。", False),
        ("主任医师查房：未同意出院。", False),
        ("主任医师查房：不建议出院。", False),
        ("主任医师查房：尚未达到出院指征。", False),
        ("主任医师查房：暂不同意今日出院。", False),
        # 条件/假设表述
        ("主任医师查房：若病情好转可出院。", False),
        ("主任医师查房：如复查正常可考虑出院。", False),
        ("主任医师查房：待病情稳定后可出院。", False),
        ("主任医师查房：必要时可出院。", False),
        ("主任医师查房：视情况决定是否出院。", False),
        # 暂定计划/未来评估与裸“拟”计划
        ("拟明日出院", False),
        ("主任医师查房：拟明日评估是否出院。", False),
        ("主任医师查房：拟择期出院。", False),
        ("主任医师查房：拟近日出院。", False),
        ("主任医师查房：拟评估出院。", False),
        ("主任医师查房：计划出院。", False),
        ("主任医师查房：计划后续评估出院。", False),
    ],
)
def test_080202_disposition_pattern_expansions_and_negative_guards(
    text: str, should_match: bool
) -> None:
    """R4（方案 C 迁移）：删除旧正则裁决函数后，通过正式 extract_discharge_approval 入口验证同义表达与反向保护。"""
    import asyncio
    source_type = "daily_course_record" if (not should_match and text == "拟明日出院") else "senior_course_record"
    doc = discharge_approval_extraction.DischargeApprovalInput("doc_01", source_type, text)
    if should_match:
        reply = {
            "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
            "items": [{"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": "doc_01:1"}],
        }
        ext = asyncio.run(
            discharge_approval_extraction.extract_discharge_approval(
                (doc,), _ScriptedCapableClient([reply], strict_schema=False), numbered_passages=True
            )
        )
        assert ext.state == "ready" and ext.assertions[0].opinion == "approved"
    else:
        reply = {
            "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
            "items": [{
                "local_doc_id": "doc_01",
                "role": "senior" if source_type == "daily_course_record" else "other",
                "opinion": "approved" if source_type == "daily_course_record" else "conditional",
                "passage_id": "doc_01:1",
            }],
        }
        ext = asyncio.run(
            discharge_approval_extraction.extract_discharge_approval(
                (doc,), _ScriptedCapableClient([reply], strict_schema=False), numbered_passages=True
            )
        )
        assert ext.state == "ready"
        assert not (ext.assertions[0].opinion == "approved" and ext.assertions[0].role == "senior")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "counterexample",
    [
        "主任医师认为目前不适合今日出院",
        "主任查房，家属同意今日出院",
        "住院医师：拟明日出院",
        "主任医师查房：患者及家属要求出院。",
        "住院医师拟明日出院。",
        "主任医师查房：不同意出院。",
        "主任医师查房：未同意出院。",
        "主任医师查房：暂不考虑出院。",
        "主任医师查房：若病情好转可出院。",
        "主任医师查房：待病情稳定后可出院。",
        "主任医师查房：拟明日评估是否出院。",
    ],
)
async def test_080202_rejects_false_approved_on_subject_negation_condition_or_tentative(
    counterexample: str,
) -> None:
    """R4（方案 C 迁移）：存在显式矛盾证据时触发单次定向复核并保守降级为 conflicting（绝不放行 approved）。"""
    docs = [
        discharge_approval_extraction.DischargeApprovalInput(
            "doc_01", "senior_course_record", counterexample
        )
    ]
    conflicting_client = _ScriptedCapableClient(
        [
            {
                "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
                "items": [
                    {
                        "local_doc_id": "doc_01",
                        "role": "senior",
                        "opinion": "approved",
                        "passage_id": "doc_01:1",
                        "conflicting_passage_id": "doc_01:1",
                    },
                ],
            },
            {
                "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
                "items": [
                    {
                        "local_doc_id": "doc_01",
                        "role": "senior",
                        "opinion": "approved",
                        "passage_id": "doc_01:1",
                        "conflicting_passage_id": "doc_01:1",
                    },
                ],
            },
        ],
        strict_schema=False,
    )
    extraction = await discharge_approval_extraction.extract_discharge_approval(
        docs, conflicting_client, numbered_passages=True
    )
    assert extraction.state == "ready"
    assert extraction.llm_call_count == 2
    assert extraction.assertions[0].opinion == "conflicting"

    # 端到端 08-02-02 规则执行路径同样必须拒绝假通过
    rid = "LX0609-08-02-02"
    rows = {
        "inpat_registration": [{"inpat_id": "REG-CE", "patient_status": "出院", "admission_datetime": "2026-12-01 09:00:00", "discharge_datetime": "2026-12-09 15:00:00"}],
        "discharge_record": [{"document_id": "DIS-CE", "document_status": "Save", "discharge_datetime": "2026-12-09 15:00:00", "record_content": "出院记录：好转出院。"}],
        "senior_course_record": [{"document_id": "SC-CE", "document_status": "Save", "record_time": "2026-12-08 09:00:00", "record_content": counterexample}],
        "daily_course_record": [],
    }
    session = _make_session((rid,), rows)
    e2e_client = _ScriptedCapableClient(
        [
            {
                "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
                "items": [
                    {
                        "local_doc_id": "doc_01",
                        "role": "senior",
                        "opinion": "approved",
                        "passage_id": "doc_01:1",
                        "conflicting_passage_id": "doc_01:1",
                    },
                ],
            },
            {
                "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
                "items": [
                    {
                        "local_doc_id": "doc_01",
                        "role": "senior",
                        "opinion": "approved",
                        "passage_id": "doc_01:1",
                        "conflicting_passage_id": "doc_01:1",
                    },
                ],
            },
        ],
        strict_schema=False,
    )
    with material_review():
        exec_ext = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=e2e_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_ext.decisions,
            expected_rule_ids=(rid,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert reduced[0].final_state.value == "data_gap"
    assert reduced[0].reason_code == "association_failed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_080202_multi_doc_passage_recovery_within_2_calls_and_invalid_diagnostics() -> None:
    docs = [
        discharge_approval_extraction.DischargeApprovalInput(
            "doc_01",
            "senior_course_record",
            "2026-12-08 09:00 副主任医师查房：患者病情平稳，可带药出院。",
        ),
        discharge_approval_extraction.DischargeApprovalInput(
            "doc_02",
            "daily_course_record",
            "2026-12-09 08:30 日常病程：主任查房指示今日拟出院。",
        ),
    ]
    # 首轮 2 篇文书同时遗漏 passage_id -> 第 2 轮批量定向补核恢复（严格不超过 2 次调用）
    recover_client = _ScriptedCapableClient(
        [
            {
                "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
                "items": [
                    {"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": ""},
                    {"local_doc_id": "doc_02", "role": "senior", "opinion": "approved", "passage_id": ""},
                ],
            },
            {
                "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
                "items": [
                    {"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": "doc_01:1"},
                    {"local_doc_id": "doc_02", "role": "senior", "opinion": "approved", "passage_id": "doc_02:1"},
                ],
            },
        ],
        strict_schema=False,
    )
    ext_ok = await discharge_approval_extraction.extract_discharge_approval(
        docs, recover_client, numbered_passages=True
    )
    assert ext_ok.state == "ready"
    assert ext_ok.llm_call_count == 2
    assert len(ext_ok.assertions) == 2

    # 端到端反例：无法解析的 LLM 输出仍返回 technical_error / model_invalid_output 并经作用域透传脱敏诊断
    rid = "LX0609-08-02-02"
    rows = {
        "inpat_registration": [{"inpat_id": "REG-1", "admission_datetime": "2026-12-01 09:00:00", "discharge_datetime": "2026-12-09 15:00:00"}],
        "discharge_record": [{"document_id": "DIS-1", "document_status": "Save", "discharge_datetime": "2026-12-09 15:00:00", "record_content": "出院记录：好转出院。"}],
        "senior_course_record": [{"document_id": "SC-1", "document_status": "Save", "record_time": "2026-12-08 09:00:00", "record_content": "副主任医师查房：病情平稳，可带药出院。"}],
        "daily_course_record": [],
    }
    session = _make_session((rid,), rows)
    bad_client = _ScriptedCapableClient(["<<NOT-JSON>>"], strict_schema=False)
    with material_review():
        exec_ext = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=bad_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_ext.decisions,
            expected_rule_ids=(rid,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced[0],
            raw_customer_display_facts=dict(exec_ext.customer_display_facts).get(rid),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert final["status"] == "technical_error"
    assert final["reason_code"] == "model_invalid_output"
    diag = (final.get("metadata") or {}).get("model_failure_diagnostics")
    assert diag is not None
    assert diag["rule_id"] == rid
    assert diag["error_subtype"] == "model_invalid_output"
    assert diag["model_called"] is True


# ===========================================================================
# 4. LX0609-09-01-02（抢救记录内容完整性）
# ===========================================================================


def _rescue_doc_fixture() -> tuple[rescue_record_completeness._Document, str, dict[str, str]]:
    body = (
        "患者合成测试甲，男，68岁。2026-12-05 14:20突发意识丧失、呼吸心跳骤停。"
        "立即启动心肺复苏，持续胸外心脏按压，行气管插管接呼吸机辅助呼吸。"
        "静脉推注肾上腺素1mg两次并建立双静脉通道扩容。"
        "经抢救30分钟，14:50恢复自主心律，血压96/60mmHg。"
        "参加抢救人员：张合成、李合成。"
    )
    redacted = rescue_record_completeness.redact_luxian_0609_patient_privacy(body)
    doc = rescue_record_completeness._Document(
        document_ref="ref-rescue-1",
        document_id="SYN-RESCUE-01",
        record_time="2026-12-05 16:00:00",
        body=body,
        scope="complete",
        python_time=None,
    )
    opts = rescue_record_completeness._sentence_options(redacted, 1)
    return doc, redacted, opts


def _rescue_payload(
    *,
    occ_quote: str,
    absent_start: Any = None,
    absent_end: Any = None,
    cond_start: Any = None,
    cond_end: Any = None,
) -> dict[str, Any]:
    return {
        "schema_version": rescue_record_completeness._SCHEMA_VERSION,
        "documents": [
            {
                "document_ref": "ref-rescue-1",
                "rescue_occurred": {"status": "occurred", "quote": occ_quote},
                "fields": {
                    "condition_change": {"state": "present", "start": cond_start, "end": cond_end, "quote": "突发意识丧失、呼吸心跳骤停"},
                    "rescue_time": {"state": "present", "start": None, "end": None, "quote": "2026-12-05 14:20"},
                    "rescue_measures": {"state": "present", "start": None, "end": None, "quote": "启动心肺复苏，持续胸外心脏按压"},
                    "rescue_outcome": {"state": "present", "start": None, "end": None, "quote": "恢复自主心律"},
                    "participant_names": {"state": "present", "start": None, "end": None, "quote": "参加抢救人员：张合成、李合成"},
                    "participant_titles": {"state": "absent", "start": absent_start, "end": absent_end, "quote": None},
                },
            }
        ],
    }


@pytest.mark.unit
def test_090102_sentence_id_expansion_absent_span_and_strict_rejections() -> None:
    doc, redacted, opts = _rescue_doc_fixture()
    sids = list(opts.keys())
    assert len(sids) >= 5

    # 1) 连续相邻多句编号 D1-S2,D1-S3 + 括号 [D1-S2] + absent(null/null 或 0..len(redacted)) + present(null/null 唯一定位)
    for occ_quote, a_start, a_end in [
        (f"{sids[1]},{sids[2]}", None, None),
        (f"[{sids[1]}]", 0, len(redacted)),
        (sids[0], 0, len(doc.body)),
    ]:
        payload = _rescue_payload(occ_quote=occ_quote, absent_start=a_start, absent_end=a_end)
        parsed = rescue_record_completeness._parse(
            {"content": json.dumps(payload, ensure_ascii=False)},
            (doc,),
            prompt_body_by_ref={doc.document_ref: redacted},
        )
        fields = parsed[doc.document_ref]
        assert fields["participant_titles"] == {
            "state": "absent",
            "start": 0,
            "end": len(doc.body),
            "quote": None,
        }
        assert fields["condition_change"]["start"] == doc.body.index("突发意识丧失、呼吸心跳骤停")
        assert fields["condition_change"]["end"] == fields["condition_change"]["start"] + len("突发意识丧失、呼吸心跳骤停")

    # 2) 非连续多句编号 / 越界编号 / absent 局部区间 (0..20) 必须严格拒绝
    for bad_occ, bad_start, bad_end in [
        (f"{sids[0]},{sids[4]}", None, None),
        ("D9-S1", None, None),
        (sids[0], 0, 20),
    ]:
        bad_payload = _rescue_payload(occ_quote=bad_occ, absent_start=bad_start, absent_end=bad_end)
        with pytest.raises(ValueError):
            rescue_record_completeness._parse(
                {"content": json.dumps(bad_payload, ensure_ascii=False)},
                (doc,),
                prompt_body_by_ref={doc.document_ref: redacted},
            )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_090102_e2e_invalid_partial_absent_span_emits_technical_error_and_diagnostics() -> None:
    doc, _, opts = _rescue_doc_fixture()
    first_sid = next(iter(opts))
    session = _make_session(
        ("LX0609-09-01-02",),
        {
            "rescue_record": [
                {
                    "document_id": doc.document_id,
                    "document_status": "Save",
                    "record_time": doc.record_time,
                    "record_content": doc.body,
                }
            ]
        },
    )
    real_ref = session.materials.document_rows("rescue_record", snapshot=session.snapshot)[0][0]
    bad_payload = _rescue_payload(occ_quote=first_sid, absent_start=0, absent_end=20)
    bad_payload["documents"][0]["document_ref"] = real_ref
    client = _ScriptedCapableClient([bad_payload], strict_schema=False)

    with material_review():
        exec_res = await rescue_record_completeness.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-09-01-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced[0],
            raw_customer_display_facts=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert final["status"] == "technical_error"
    assert final["reason_code"] == "model_invalid_output"
    diag = (final.get("metadata") or {}).get("model_failure_diagnostics")
    assert diag is not None
    assert diag["rule_id"] == "LX0609-09-01-02"
    assert diag["execution_stage"] == "response_parse"
    assert diag["error_subtype"] == "model_invalid_output"
    assert diag["model_called"] is True


# ===========================================================================
# 5. LX0609-10-02-01（转科记录多事件 data_gap 与合同不弱化反例）
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_100201_multi_transfer_empty_body_data_gap_and_strict_contract_guard() -> None:
    rid = "LX0609-10-02-01"
    wrapper = get_luxian_0609_rule(rid)

    # 1) 多转科且其中 1 篇 transfer_out_record 正文为空 -> 安全返回 data_gap（零 customer_result_contract_violation）
    rows_gap = {
        "inpat_nondrug_order": [
            {"order_id": "ORD-T1", "order_name": "转科医嘱", "order_status": "执行", "prescribed_datetime": "2026-12-02 10:00:00", "execute_datetime": "2026-12-02 10:00:00"},
            {"order_id": "ORD-T2", "order_name": "转科医嘱", "order_status": "执行", "prescribed_datetime": "2026-12-05 10:00:00", "execute_datetime": "2026-12-05 10:00:00"},
        ],
        "transfer_out_record": [
            {"document_id": "TO-1", "document_status": "Save", "record_time": "2026-12-02 10:30:00", "record_content": "转出记录：患者病情变化转入呼吸内科继续治疗。"},
            {"document_id": "TO-2", "document_status": "Save", "record_time": "2026-12-05 10:30:00", "record_content": ""},
        ],
        "transfer_in_record": [
            {"document_id": "TI-1", "document_status": "Save", "record_time": "2026-12-02 11:00:00", "record_content": "转入记录：患者由普外科转入，查体平稳。"},
            {"document_id": "TI-2", "document_status": "Save", "record_time": "2026-12-05 11:00:00", "record_content": "转入记录：患者由呼吸内科转回。"},
        ],
    }
    session_gap = _make_session((rid,), rows_gap)
    with material_review():
        exec_gap = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[wrapper],
            evidence_payload={},
            llm_client=None,
            evidence_snapshot=session_gap.snapshot,
            evidence_materials=session_gap.materials,
        )
        reduced_gap = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_gap.decisions,
            expected_rule_ids=(rid,),
            snapshot=session_gap.snapshot,
            evidence_materials=session_gap.materials,
        )
        final_gap = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=[wrapper],
            execution_results=list(exec_gap.results),
            reduced_decisions=reduced_gap,
            customer_display_facts=exec_gap.customer_display_facts,
            audit_context={
                "evidence_snapshot": session_gap.snapshot,
                "evidence_materials": session_gap.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]
    assert final_gap["status"] == "data_gap"
    assert final_gap["reason_code"] != CUSTOMER_RESULT_CONTRACT_VIOLATION

    # 2) 多转科且文书完整齐全 -> 正常返回 compliant / non_compliant
    rows_ok = {
        "inpat_registration": [
            {"inpat_id": "REG-T1", "admission_datetime": "2026-12-01 09:00:00", "discharge_datetime": "2026-12-10 10:00:00"},
        ],
        "inpat_nondrug_order": [
            {"order_id": "ORD-T1", "order_name": "转入呼吸内科", "order_status": "执行", "prescribed_datetime": "2026-12-02 10:00:00", "execute_datetime": "2026-12-02 10:00:00"},
            {"order_id": "ORD-T2", "order_name": "转入心内科", "order_status": "执行", "prescribed_datetime": "2026-12-05 10:00:00", "execute_datetime": "2026-12-05 10:00:00"},
        ],
        "transfer_out_record": [
            {"document_id": "TO-1", "document_status": "Save", "record_time": "2026-12-02 09:50:00", "record_content": "转出记录：转往呼吸内科继续治疗。"},
            {"document_id": "TO-2", "document_status": "Save", "record_time": "2026-12-05 09:50:00", "record_content": "转出记录：转往心内科继续治疗。"},
        ],
        "transfer_in_record": [
            {"document_id": "TI-1", "document_status": "Save", "record_time": "2026-12-02 11:00:00", "transferin_department": "呼吸内科", "record_content": "转入记录：患者由普外科转入呼吸内科，查体平稳。"},
            {"document_id": "TI-2", "document_status": "Save", "record_time": "2026-12-05 11:00:00", "transferin_department": "心内科", "record_content": "转入记录：患者由呼吸内科转入心内科，查体平稳。"},
        ],
    }
    session_ok = _make_session((rid,), rows_ok)
    with material_review():
        exec_ok = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[wrapper],
            evidence_payload={},
            llm_client=None,
            evidence_snapshot=session_ok.snapshot,
            evidence_materials=session_ok.materials,
        )
        reduced_ok = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_ok.decisions,
            expected_rule_ids=(rid,),
            snapshot=session_ok.snapshot,
            evidence_materials=session_ok.materials,
        )
        final_ok = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=[wrapper],
            execution_results=list(exec_ok.results),
            reduced_decisions=reduced_ok,
            customer_display_facts=exec_ok.customer_display_facts,
            audit_context={
                "evidence_snapshot": session_ok.snapshot,
                "evidence_materials": session_ok.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]
    assert final_ok["status"] in {"compliant", "non_compliant"}

    # 3) 反例：缺失 base 的多事件 facts 企图冒充 compliant / non_compliant -> 必须被严格拒绝并触发 customer_result_contract_violation
    bad_empty_base_facts = {
        "transfer_order_count": 2,
        "event_checks": [
            {"event_index": 1, "status": "compliant", "reason_code": "requirement_within_threshold"},
            {"event_index": 2, "status": "data_gap", "reason_code": "authoritative_time_missing"},
        ],
    }
    assert continuity_result_mapping.validate_published_continuity_facts(
        rule_id=rid, raw=bad_empty_base_facts, status="compliant"
    ) == (False, None)
    assert continuity_result_mapping.validate_published_continuity_facts(
        rule_id=rid, raw=bad_empty_base_facts, status="non_compliant"
    ) == (False, None)

    doc_refs = tuple(
        dref for dref, _ in session_gap.materials.document_rows("inpat_nondrug_order", snapshot=session_gap.snapshot)
    )
    illegal_decision = RuleDecision(
        rule_id=rid,
        snapshot_hash=session_gap.snapshot.snapshot_hash,
        applicability=ApplicabilityState.APPLICABLE,
        evidence_state=EvidenceState.SUFFICIENT,
        qc_direction=QcDirection.DEFECT,
        reason_code="threshold_exceeded",
        fact_refs=doc_refs,
        positive_document_refs=doc_refs,
        evaluator_version="extended-document-native-v1",
        confidence=1.0,
    )
    with material_review():
        reduced_illegal = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(illegal_decision,),
            expected_rule_ids=(rid,),
            snapshot=session_gap.snapshot,
            evidence_materials=session_gap.materials,
        )
        final_illegal = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=[wrapper],
            execution_results=[],
            reduced_decisions=reduced_illegal,
            customer_display_facts=((rid, bad_empty_base_facts),),
            audit_context={
                "evidence_snapshot": session_gap.snapshot,
                "evidence_materials": session_gap.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]
    assert final_illegal["status"] == "technical_error"
    assert final_illegal["reason_code"] == CUSTOMER_RESULT_CONTRACT_VIOLATION


# ===========================================================================
# 6. 最小脱敏 model_failure_diagnostics 白名单、持久化读回与医生视图剥离
# ===========================================================================


@pytest.mark.unit
def test_sanitized_model_failure_diagnostics_whitelist_roundtrip_and_doctor_isolation() -> None:
    raw_injected = {
        "rule_id": "lx0609-08-01-04",
        "execution_stage": "schema_validation",
        "error_subtype": "model_invalid_output",
        "finish_reason": "length",
        "prompt_tokens": 901,
        "completion_tokens": 768,
        "http_status": 502,
        "validation_codes": ["schema_invalid", "evidence_invalid"],
        "model_called": True,
        # 以下均为严禁持久化的敏感/非白名单字段
        "raw_prompt": "患者张三完整病历原文提示词",
        "raw_reply": '{"secret":"模型原始回复内容"}',
        "clinical_text": "出院记录临床正文",
        "patient_id": "PAT-PHI-999",
        "api_key": "sk-secret-key-must-never-leak",
        "attempts": 2,
    }
    clean = sanitize_model_failure_diagnostics(raw_injected)
    assert clean is not None
    assert set(clean) == {
        "rule_id",
        "execution_stage",
        "error_subtype",
        "finish_reason",
        "prompt_tokens",
        "completion_tokens",
        "http_status",
        "validation_codes",
        "model_called",
    }
    assert clean["rule_id"] == "LX0609-08-01-04"
    serialized = json.dumps(clean, ensure_ascii=False)
    for forbidden in ("张三", "模型原始回复", "出院记录临床正文", "PAT-PHI-999", "sk-secret-key"):
        assert forbidden not in serialized

    # 非法输入与污染载荷安全返回 None / {}，绝不泄露伪标识或回吐半残外壳
    from app.services.qc_workspace import execution_failure as ef_mod

    assert sanitize_model_failure_diagnostics({"execution_stage": "unknown_stage", "error_subtype": "model_timeout", "model_called": True}) is None
    assert sanitize_model_failure_diagnostics({"execution_stage": "model_call", "error_subtype": "含中文自由文本", "model_called": True}) is None
    assert sanitize_model_failure_diagnostics({"execution_stage": "model_call", "error_subtype": "model_timeout", "model_called": "yes"}) is None
    assert sanitize_model_failure_diagnostics({"execution_stage": "model_call", "error_subtype": "model_timeout", "model_called": True, "http_status": 999}) is None
    # Codex R2 P1-5 探针：伪标识 error_subtype / rule_id / validation_codes 必须整体拒绝并安全省略
    codex_tainted = {
        "execution_stage": sorted(ef_mod._ALLOWED_MODEL_DIAG_STAGES)[0],
        "model_called": True,
        "error_subtype": "patient_12345",
        "rule_id": "VISIT_98765",
        "validation_codes": ["secret_123"],
    }
    assert sanitize_model_failure_diagnostics(codex_tainted, expected_rule_id="LX0609-01-02-02") is None
    assert not ef_mod._safe_preserved_model_failure_diagnostics(
        failure_status="technical_error",
        item={"rule_id": "LX0609-01-02-02", "model_failure_diagnostics": codex_tainted},
    )
    # 单项污染也必须整包拒绝（绝不残留 execution_stage + model_called 空壳）
    for tainted_payload in (
        {"execution_stage": "model_call", "model_called": True, "error_subtype": "patient_12345", "rule_id": "LX0609-01-02-02"},
        {"execution_stage": "model_call", "model_called": True, "error_subtype": "model_timeout", "rule_id": "VISIT_98765"},
        {"execution_stage": "model_call", "model_called": True, "error_subtype": "model_timeout", "rule_id": "LX0609-08-01-04"},
        {"execution_stage": "schema_validation", "model_called": True, "error_subtype": "model_invalid_output", "rule_id": "LX0609-01-02-02", "validation_codes": ["evidence_invalid", "secret_123"]},
        {"execution_stage": "model_call", "model_called": True, "error_subtype": "model_timeout", "rule_id": "LX0609-01-02-02", "finish_reason": "patient_secret"},
        {"execution_stage": "model_call", "model_called": True},
    ):
        assert sanitize_model_failure_diagnostics(tainted_payload, expected_rule_id="LX0609-01-02-02") is None
        assert not ef_mod._safe_preserved_model_failure_diagnostics(
            failure_status="technical_error",
            item={"rule_id": "LX0609-01-02-02", "model_failure_diagnostics": tainted_payload},
        )
    # 写入路径与部分读回路径遇到污染载荷均必须安全省略
    tainted_failure_row = _build_luxian_execution_failure_record(
        rule_job_id="rj-tainted",
        rule_id="LX0609-01-02-02",
        rule_code="LX0609-01-02-02",
        rule_name="首次病程鉴别诊断相关性",
        record_id=_REF.visit_id,
        record_key=_REF.as_key(),
        institute_id=_REF.institute_id,
        patient_id=_REF.patient_id,
        visit_id=_REF.visit_id,
        raw_status="technical_error",
        eval_item={"status": "technical_error", "reason_code": "model_invalid_output"},
        metadata={"model_failure_diagnostics": codex_tainted},
    )
    assert "model_failure_diagnostics" not in tainted_failure_row
    tainted_historical_row = {**tainted_failure_row, "model_failure_diagnostics": codex_tainted}
    partial_tainted = read_saved_partial_record(
        summary={
            "execution_status": "failed",
            "completed_rule_count": 0,
            "failed_rule_count": 1,
            "failed_rule_ids": ["LX0609-01-02-02"],
            "rule_results": [
                {"rule_id": "LX0609-01-02-02", "items": [], "failed_records": [tainted_historical_row]},
            ],
        },
        items=[],
        failures=[tainted_historical_row],
        ref=_REF,
        expected_rules=["LX0609-01-02-02"],
        projection_key="test-projection-hmac-key",
        projector=lambda item: dict(item),
    )
    assert len(partial_tainted["failed_rules"]) == 1
    assert "model_failure_diagnostics" not in partial_tainted["failed_rules"][0]
    assert "patient_12345" not in json.dumps(partial_tainted, ensure_ascii=False)
    assert "VISIT_98765" not in json.dumps(partial_tainted, ensure_ascii=False)
    assert "secret_123" not in json.dumps(partial_tainted, ensure_ascii=False)

    # 经过 _build_luxian_execution_failure_record -> read_saved_partial_record -> admin 保留 / doctor 完全剥离
    built_diag = build_model_failure_diagnostics(
        rule_id="LX0609-08-01-04",
        execution_stage="evidence_validation",
        error_subtype="model_invalid_output",
        model_called=True,
        finish_reason="stop",
        prompt_tokens=901,
        completion_tokens=41,
        validation_codes=("evidence_invalid",),
    )
    failure_row = _build_luxian_execution_failure_record(
        rule_job_id="rj-080104",
        rule_id="LX0609-08-01-04",
        rule_code="LX0609-08-01-04",
        rule_name="肿瘤出院计划",
        record_id=_REF.visit_id,
        record_key=_REF.as_key(),
        institute_id=_REF.institute_id,
        patient_id=_REF.patient_id,
        visit_id=_REF.visit_id,
        raw_status="technical_error",
        eval_item={"status": "technical_error", "reason_code": "model_invalid_output"},
        metadata={"model_failure_diagnostics": built_diag, "raw_prompt": "FORBIDDEN-RAW-PROMPT"},
    )
    assert failure_row["model_failure_diagnostics"] == built_diag
    assert "FORBIDDEN-RAW-PROMPT" not in json.dumps(failure_row, ensure_ascii=False)

    partial = read_saved_partial_record(
        summary={
            "execution_status": "failed",
            "completed_rule_count": 0,
            "failed_rule_count": 1,
            "failed_rule_ids": ["LX0609-08-01-04"],
            "rule_results": [
                {"rule_id": "LX0609-08-01-04", "items": [], "failed_records": [failure_row]},
            ],
        },
        items=[],
        failures=[failure_row],
        ref=_REF,
        expected_rules=["LX0609-08-01-04"],
        projection_key="test-projection-hmac-key",
        projector=lambda item: dict(item),
    )
    # 管理视图（partial_record_read 读回）保留脱敏 model_failure_diagnostics
    assert len(partial["failed_rules"]) == 1
    admin_failed = partial["failed_rules"][0]
    assert admin_failed["rule_id"] == "LX0609-08-01-04"
    assert admin_failed["reason_code"] == "model_invalid_output"
    assert admin_failed["model_failure_diagnostics"] == built_diag

    # 医生受限视图（project_saved_result(..., restricted=True)）彻底剥离 failed_rules 与 model_failure_diagnostics
    doctor_view = project_saved_result(
        {
            **partial,
            "failed_records": [failure_row],
            "model_failure_diagnostics": built_diag,
            "summary": {"model_failure_diagnostics": built_diag, "failed_rule_ids": ["LX0609-08-01-04"]},
        },
        restricted=True,
        single_record=True,
    )
    assert doctor_view["failed_rules"] == []
    assert doctor_view["failed_records"] == []
    assert "model_failure_diagnostics" not in json.dumps(doctor_view, ensure_ascii=False)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_model_failure_diagnostics_sqlite_restart_persistence_and_dual_role_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """真实文件型 SQLite 落库 -> 销毁引擎与内存态并重新打开（模拟完整后端重启）-> 管理端完整读回 / 医生端彻底剥离。"""
    from types import SimpleNamespace
    import sqlalchemy as sa
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.routers import qc_sichuan
    from app.services import custom_qc_workspace_service as workspace_mod
    from app.services.qc_workspace import execution_failure as ef_mod
    from app.services.qc_workspace.canonical_result_store import keyed_ref
    from tests.unit import test_pr187_real_db_dual_role_end_to_end as real_db_e2e

    db_name = "medqc_biz_fix_04_diag_restart.db"
    db_path = tmp_path / db_name
    engine1, _, service1, batch_table1, _ = real_db_e2e._build_isolated_workspace(
        monkeypatch, tmp_path, db_name
    )

    # 1) 真实触发 LX0609-01-02-02 截断技术失败，经 Finalizer 消费并构造落盘失败记录
    session = _make_session(
        ("LX0609-01-02-02",),
        {"first_course_record": [_first_course_row_077()], "first_course_record_diagnosis": []},
    )
    trunc_client = _ScriptedCapableClient(
        ['{"relation_state": "related"', '{"relation_state": "related"'],
        strict_schema=False,
        finish_reasons=["length", "length"],
    )
    with material_review():
        exec_trunc = await rule_077.evaluate_rule_077(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=trunc_client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(exec_trunc.decision,),
            expected_rule_ids=("LX0609-01-02-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        final_err = finalize_luxian_0609_reduced_customer_result(
            decision=reduced[0],
            raw_customer_display_facts=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )

    expected_diag = (final_err.get("metadata") or {}).get("model_failure_diagnostics")
    assert expected_diag is not None
    assert expected_diag["rule_id"] == "LX0609-01-02-02"
    assert expected_diag["error_subtype"] == "model_output_truncated"
    assert expected_diag["finish_reason"] == "length"
    assert set(expected_diag) <= {
        "rule_id",
        "execution_stage",
        "error_subtype",
        "finish_reason",
        "prompt_tokens",
        "completion_tokens",
        "http_status",
        "validation_codes",
        "model_called",
    }

    failure_row = _build_luxian_execution_failure_record(
        rule_job_id="rj-restart-010202",
        rule_id="LX0609-01-02-02",
        rule_code="LX0609-01-02-02",
        rule_name="首次病程鉴别诊断相关性",
        record_id=_REF.visit_id,
        record_key=_REF.as_key(),
        institute_id=_REF.institute_id,
        patient_id=_REF.patient_id,
        visit_id=_REF.visit_id,
        raw_status=final_err["status"],
        eval_item=final_err,
        metadata={
            **(final_err.get("metadata") or {}),
            "raw_prompt": "敏感病历原文与Prompt不得落库",
            "raw_reply": '{"secret":"原始模型回复不得落库"}',
        },
    )
    from datetime import datetime, timezone

    job_id = "job-diag-restart-04"
    now = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
    filters = {
        "rule_set_key": workspace_mod.LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": workspace_mod.RULE_SET_VERSION,
        "rule_ids": ["LX0609-01-02-02"],
        "selected_rule_ids": ["LX0609-01-02-02"],
        "scoped_customer_rule_ids": ["LX0609-01-02-02"],
        "customer_rule_ids": ["LX0609-01-02-02"],
        "execution_rule_ids": ["LX0609-01-02-02"],
        "paused_customer_rule_ids": [],
        "gate_only_customer_rule_ids": [],
        "record_refs": [_REF.as_dict()],
    }
    with engine1.begin() as conn:
        conn.execute(
            batch_table1.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                created_by="admin-e2e",
                status="queued",
                rule_code="LX0609",
                rule_name="诊断落库重启验证",
                scope="final",
                total_records=1,
                filters_json=json.dumps(filters, ensure_ascii=False),
                created_at=now,
                updated_at=now,
            )
        )
    claim = service1.mark_batch_job_running(job_id=job_id)
    summary_payload = {
        "execution_status": "failed",
        "total_records": 1,
        "success_count": 0,
        "failed_count": 1,
        "completed_rule_count": 0,
        "failed_rule_count": 1,
        "failed_rule_ids": ["LX0609-01-02-02"],
        "rule_results": [
            {"rule_id": "LX0609-01-02-02", "rule_code": "LX0609-01-02-02", "items": [], "failed_records": [failure_row]}
        ],
    }
    assert service1.complete_batch_job(
        job_id=job_id,
        attempt_filters_json=claim,
        summary=summary_payload,
        items=[],
        failed_records=[failure_row],
    )

    # 2) 销毁旧连接池并清空内存诊断暂存，随后以全新 Engine/Session/Service 重新挂载同一 SQLite 文件（模拟后端重启）
    engine1.dispose()
    with ef_mod._MODEL_FAILURE_DIAG_LOCK:
        ef_mod._MODEL_FAILURE_DIAG_STORE.clear()
    assert db_path.exists() and db_path.stat().st_size > 0

    engine2 = create_engine(f"sqlite:///{db_path}")
    try:
        metadata2 = sa.MetaData()
        batch_table2 = workspace_mod._batch_jobs_table(readonly=True).to_metadata(metadata2, schema=None)
        envelope_table2 = workspace_mod._record_result_envelopes_table().to_metadata(metadata2, schema=None)
        SessionLocal2 = sessionmaker(bind=engine2)
        service2 = workspace_mod.CustomQCWorkspaceService.__new__(workspace_mod.CustomQCWorkspaceService)
        service2._batch_job_table = batch_table2
        service2._record_result_envelope_table = envelope_table2
        service2.collect_records = lambda **kwargs: [
            {**row, "mr_no": f"MR-{row['visit_id']}", "department": "重启验证科"}
            for row in kwargs.get("record_refs") or []
        ]
        monkeypatch.setattr(workspace_mod, "_session", SessionLocal2)
        monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: service2)
        monkeypatch.setattr(
            qc_sichuan,
            "_resolve_shared_sample_pool_latest_job",
            lambda **kwargs: service2.get_batch_job(job_id=kwargs["job_id"]),
        )

        # 验证底层 SQLite 存储内容零泄露原始 Prompt / 回复 / 临床正文
        with engine2.connect() as conn:
            raw_row = conn.execute(sa.select(batch_table2).where(batch_table2.c.id == job_id)).mappings().first()
            assert raw_row is not None
            raw_db_text = str(raw_row["failed_records_json"] or "") + str(raw_row["summary_json"] or "")
            assert "敏感病历原文" not in raw_db_text
            assert "原始模型回复" not in raw_db_text
            assert "社区获得性肺炎" not in raw_db_text

        rref = keyed_ref("rec", _REF.as_key(), hmac_key=real_db_e2e.SYNTHETIC_KEY)
        for role_label, user_dict, doc_scope, is_restricted in real_db_e2e._roles_fixture([_REF]):
            req = SimpleNamespace(
                state=SimpleNamespace(
                    trace_id=f"trace-restart-{role_label}",
                    **({"doctor_case_scope": doc_scope} if doc_scope is not None else {}),
                )
            )
            batch_resp = (
                await qc_sichuan.get_workspace_batch_job(
                    request=req, job_id=job_id, current_user=user_dict
                )
            )["data"]
            rec_resp = (
                await qc_sichuan.get_workspace_batch_job_record_result(
                    request=req, job_id=job_id, record_ref=rref, current_user=user_dict
                )
            )["data"]

            if is_restricted:
                assert batch_resp["failed_records"] == []
                assert rec_resp["failed_rules"] == []
                assert "model_failure_diagnostics" not in json.dumps(batch_resp, ensure_ascii=False)
                assert "model_failure_diagnostics" not in json.dumps(rec_resp, ensure_ascii=False)
            else:
                assert len(batch_resp["failed_records"]) == 1
                assert batch_resp["failed_records"][0]["model_failure_diagnostics"] == expected_diag
                assert len(rec_resp["failed_rules"]) == 1
                assert rec_resp["failed_rules"][0]["model_failure_diagnostics"] == expected_diag

        # 3) 历史库记录若被外部/旧版写入污染 model_failure_diagnostics，重启读回时管理端与受限端均必须彻底省略且零泄露
        tainted_db_diag = {
            "execution_stage": sorted(ef_mod._ALLOWED_MODEL_DIAG_STAGES)[0],
            "model_called": True,
            "error_subtype": "patient_12345",
            "rule_id": "VISIT_98765",
            "validation_codes": ["secret_123"],
        }
        tainted_row = {**failure_row, "model_failure_diagnostics": tainted_db_diag}
        tainted_summary = {
            **summary_payload,
            "rule_results": [
                {"rule_id": "LX0609-01-02-02", "rule_code": "LX0609-01-02-02", "items": [], "failed_records": [tainted_row]}
            ],
        }
        with engine2.begin() as conn:
            conn.execute(
                batch_table2.update()
                .where(batch_table2.c.id == job_id)
                .values(
                    failed_records_json=json.dumps([tainted_row], ensure_ascii=False),
                    summary_json=json.dumps(tainted_summary, ensure_ascii=False),
                )
            )
        for role_label, user_dict, doc_scope, _is_restricted in real_db_e2e._roles_fixture([_REF]):
            req = SimpleNamespace(
                state=SimpleNamespace(
                    trace_id=f"trace-tainted-{role_label}",
                    **({"doctor_case_scope": doc_scope} if doc_scope is not None else {}),
                )
            )
            tainted_batch_resp = (
                await qc_sichuan.get_workspace_batch_job(
                    request=req, job_id=job_id, current_user=user_dict
                )
            )["data"]
            tainted_rec_resp = (
                await qc_sichuan.get_workspace_batch_job_record_result(
                    request=req, job_id=job_id, record_ref=rref, current_user=user_dict
                )
            )["data"]
            combined_dump = json.dumps(tainted_batch_resp, ensure_ascii=False) + json.dumps(tainted_rec_resp, ensure_ascii=False)
            assert "model_failure_diagnostics" not in combined_dump
            assert "patient_12345" not in combined_dump
            assert "VISIT_98765" not in combined_dump
            assert "secret_123" not in combined_dump
    finally:
        engine2.dispose()
