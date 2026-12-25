"""MEDQC-460-ALTERNATIVE-EVIDENCE-FIX-01 WP-B 永久回归测试。

覆盖 5 大整改模块（全链路纯合成数据 + 脚本化 LLM 替身，零真实外网 LLM 调用）：
1. H06 死亡四条（affirmative_applicability_evidence.py + death_fallback_semantics.py）：
   - 入院时间 <=24h 对称落库容差与 >24h 冲突拦截；
   - 仅 discharge_date 无 discharge_time 进入受控 LLM 存活核验（绝不快路径）；
   - 家族史/既往心肺复苏史/空模板标签降级 needs_semantics，明确本次死亡时间/结构化死亡仍硬拒绝；
   - 超长出院记录（>8,000 字）受控全量重叠分段（100% 字符覆盖，超 MAX_CHUNKS fail-closed）；
   - 真实死亡、濒死自动出院、仅出院带药/门诊随访、拟明日出院、矛盾结局、数字码表一律 verified=False。
2. H06 诊断表缺失时读取出院正文（malignancy_fact.py）：
   - diagnosis 与 discharge_record_diagnosis 均空或仅含病案首页行时，受控回退读取正式「出院诊断」；
   - 严禁以入院疑诊替代正式出院诊断；疑诊待排/病理未明及诊断冲突保留 malignancy_semantics_uncertain；
   - 结构化诊断表有效时优先使用结构化诊断表，error/truncated 不回退正文。
3. 08-01-02 出院带药单行正文断链与 CDM 无带药核验（discharge_family.py）：
   - discharge_order 为空且 inpat_prescription 为空时，完整单行 record_content 仍进入全文抽取（合规 & 真实违规）；
   - CDM 自动模式解除 PDF 样本硬锁，完整出院记录+健康空处方源允许走正向无带药 LLM 核验（合法不适用）；
   - 处方源异常/提及带药/处方漏记仍严格拦截（严禁处方替代医生书写）。
4. H06 01-01-02 主诉与第一诊断（course_quality/rule_018.py）：
   - 消费 WP-A 补投影 diagnosis.main_diag_flag（优先主诊断标志/序号1，严禁多条无序任猜）；
   - 结构化诊断表空或无换行单行正文时安全定位「主诉」（严格逐字保 20 字计数）与「初步诊断」首条。
5. 01-02-02 首次病程鉴别诊断（course_quality/rule_077.py）：
   - 消费 WP-A 补投影 first_course_record.diagnosis_discussion；
   - 多行重复/修订首程无冲突版本去重解除 len(first_course_pairs)==1 死锁，保留真实诊断/鉴别冲突 linkage_unresolved。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_context
from app.services.case_identity import CaseRef
from app.services.luxian_0609.affirmative_applicability_evidence import (
    _evaluate_ordinary_discharge_outcome_safety,
    inspect_ordinary_discharge_refs,
    ordinary_discharge_refs,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.course_quality.rule_018 import (
    _lx018_complaint_text,
    _lx018_effective_complaint_length,
    _lx018_length_criterion_result,
    _lx018_primary_diagnosis_resolution,
)
from app.services.luxian_0609.course_quality.rule_077 import evaluate_rule_077
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import CriterionStatus
from app.services.luxian_0609.decision_reducer import CustomerFinalState
from app.services.luxian_0609.evaluation_horizon import (
    build_record_evaluation_horizon_snapshot,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document.death_fallback_semantics import (
    MAX_CHUNKS,
    MAX_TEXT_CHARS,
    _split_redacted_text_into_chunks,
    verify_ordinary_alive_discharge_semantics,
)
from app.services.luxian_0609.extended_document.discharge_medication_extraction import (
    SCHEMA_VERSION as DISCHARGE_MED_SCHEMA_VERSION,
)
from app.services.luxian_0609.malignancy_fact import (
    SCHEMA_VERSION as MALIGNANCY_SCHEMA_VERSION,
    MalignancyFactResolver,
    build_stage_malignancy_sources,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY,
    SnapshotSourceRows,
)
from app.services.material_review import material_review

DEATH_RULES: tuple[str, ...] = (
    "LX0609-04-02-06",
    "LX0609-04-02-08",
    "LX0609-04-02-09",
    "LX0609-09-02-01",
)

_CDM_COLUMNS: dict[str, tuple[str, ...]] = {
    "inpat_registration": (
        "institute_id",
        "patient_id",
        "visit_id",
        "admission_datetime",
        "discharge_datetime",
        "discharge_status",
        "discharge_type",
        "patient_status",
        "death_datetime",
    ),
    "admission_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "document_title",
        "document_status",
        "admission_datetime",
        "record_datetime",
        "record_content",
    ),
    "discharge_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "document_title",
        "document_status",
        "admission_date",
        "discharge_date",
        "discharge_time",
        "discharge_condition",
        "condition_transform",
        "discharge_order",
        "record_content",
    ),
    "death_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "document_title",
        "document_status",
        "death_datetime",
        "record_time",
        "record_content",
    ),
    "death_discussion": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "document_title",
        "document_status",
        "record_time",
        "record_content",
    ),
    "inpat_prescription": (
        "institute_id",
        "patient_id",
        "visit_id",
        "prescription_id",
        "order_type",
        "order_status",
    ),
    "inpat_prescription_item": (
        "institute_id",
        "patient_id",
        "visit_id",
        "prescription_id",
        "prescription_item_id",
        "generic_name",
    ),
    "first_course_record": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "document_title",
        "record_time",
        "record_content",
        "differential_diagnosis",
        "diagnosis_discussion",
    ),
    "first_course_record_diagnosis": (
        "institute_id",
        "patient_id",
        "visit_id",
        "document_id",
        "diagnosis_type",
        "diagnosis_name",
        "diagnosis_no",
        "diagnosis_main",
        "main_diag_flag",
    ),
}


def _cdm_auto_state(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    scope_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    scope_overrides = scope_overrides or {}
    all_keys = {
        key.split(".")[0]
        for key in (set(_CDM_COLUMNS) | set(rows_by_source) | set(scope_overrides))
        if not key.startswith("evaluation_context.")
    }
    sources: dict[str, dict[str, Any]] = {}
    for key in sorted(all_keys):
        if key in scope_overrides:
            sources[key] = dict(scope_overrides[key])
            continue
        rows = list(rows_by_source.get(key, ()))
        cols = _CDM_COLUMNS.get(key, ("document_id",))
        sources[key] = auto_scope.describe_source(cols, rows, status="structure_ready")
    return {
        "tables": {key: list(rows) for key, rows in rows_by_source.items()},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": sources,
        },
    }


def _make_reader(rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]]):
    def reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        rows = tuple(dict(row) for row in rows_by_source.get(source_key, ()))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=100,
        )

    return reader


def _openai_json(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
        "usage": {"prompt_tokens": 80, "completion_tokens": 25, "total_tokens": 105},
        "_api_time": 0.01,
    }


class _ScriptedLLM:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        return self._handler(prompt, len(self.prompts))


async def _run_extended_rules_cdm(
    *,
    rule_ids: Sequence[str],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    llm_client: Any = None,
    created_at: str = "2026-09-25T10:00:00+08:00",
    horizon_discharge_dt: str | None = "2026-09-17 09:15:00",
    scope_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    ref: CaseRef = CaseRef("INST-WPB", "PAT-WPB-001", "VIS-WPB-001"),
):
    effective_rows = {key: list(rows) for key, rows in rows_by_source.items()}
    horizon_snapshot = None
    if horizon_discharge_dt is not None:
        effective_rows[CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY] = [
            {"discharge_datetime": horizon_discharge_dt}
        ]
        admit_dt = (
            (effective_rows.get("inpat_registration") or [{}])[0].get("admission_datetime")
            or (effective_rows.get("admission_record") or [{}])[0].get("admission_datetime")
            or "2026-09-10 08:30:00"
        )
        horizon_snapshot = build_record_evaluation_horizon_snapshot(
            [
                {
                    "record_id": ref.visit_id,
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "scope": "final",
                    "admission_datetime": admit_dt,
                    "discharge_datetime": horizon_discharge_dt,
                }
            ],
            task_frozen_date=created_at[:10],
        )[0]
    state = _cdm_auto_state(effective_rows, scope_overrides=scope_overrides)
    reader = _make_reader(effective_rows)
    with snapshot_context.activate(state), material_review():
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=tuple(rule_ids),
            institute_id=ref.institute_id,
            patient_id=ref.patient_id,
            visit_id=ref.visit_id,
            source_schema="cdm",
            created_at=created_at,
            evaluation_horizon_snapshot=horizon_snapshot,
            row_reader=reader,
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=tuple(rule_ids),
            decision_rule_ids=tuple(rule_ids),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=llm_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=tuple(rule_ids),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        facts_map = dict(execution.customer_display_facts)
        published = {
            item.rule_id: finalize_luxian_0609_reduced_customer_result(
                decision=item,
                raw_customer_display_facts=facts_map.get(item.rule_id),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            for item in reduced
        }
        decisions = {d.rule_id: d for d in execution.decisions}
    return execution, decisions, published


# ===========================================================================
# 1. H06 死亡四条：三大误拦修复 + 超长受控全量分段 + 红线保护
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_b_death_admission_time_tolerance_within_24h_passes_and_over_24h_blocks():
    ref = CaseRef("INST-WPB", "PAT-WPB-D1", "VIS-WPB-D1")
    common_dis = {
        "institute_id": ref.institute_id,
        "patient_id": ref.patient_id,
        "visit_id": ref.visit_id,
        "document_id": "DIS-ADM-TOL",
        "document_title": "出院记录",
        "condition_transform": "好转",
        "admission_date": "2026-09-10",
        "discharge_date": "2026-09-17",
        "discharge_time": "2026-09-17 09:15:00",
        "discharge_condition": "好转",
        "discharge_order": "门诊随访，注意休息。",
        "record_content": "入院经过顺利，经规范治疗后病情好转出院。出院情况：患者一般情况良好，生命体征平稳。出院医嘱：门诊随访。",
    }
    # 登记表入院时间 08:30:00 vs 入院记录 08:48:12（<=24h 落库容差）-> 四条死亡规则合法不适用
    rows_ok = {
        "inpat_registration": [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "admission_datetime": "2026-09-10 08:30:00",
                "discharge_datetime": "2026-09-17 09:15:00",
                "patient_status": "已出院",
            }
        ],
        "admission_record": [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "document_id": "ADM-TOL-1",
                "document_title": "入院记录",
                "admission_datetime": "2026-09-10 08:48:12",
                "record_content": "患者因急性支气管炎入院。",
            }
        ],
        "discharge_record": [common_dis],
    }
    _, _, pub_ok = await _run_extended_rules_cdm(
        rule_ids=DEATH_RULES, rows_by_source=rows_ok, ref=ref
    )
    for rid in DEATH_RULES:
        assert pub_ok[rid]["status"] == "not_applicable", rid
        assert pub_ok[rid]["reason_code"] == "trigger_absent_complete", rid

    # 差 36h (>24h) -> 明确冲突保护，严禁判不适用
    rows_conflict = {
        **rows_ok,
        "admission_record": [
            {
                **rows_ok["admission_record"][0],
                "admission_datetime": "2026-09-11 21:00:00",
            }
        ],
    }
    _, _, pub_conflict = await _run_extended_rules_cdm(
        rule_ids=DEATH_RULES, rows_by_source=rows_conflict, ref=ref
    )
    for rid in DEATH_RULES:
        assert pub_conflict[rid]["status"] == "data_gap", rid


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_b_death_discharge_date_only_enters_llm_verification_and_never_fast_passes():
    ref = CaseRef("INST-WPB", "PAT-WPB-D2", "VIS-WPB-D2")
    quote = "患者症状完全缓解，神志清，生命体征平稳，好转出院"
    rows = {
        "inpat_registration": [],
        "admission_record": [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "document_id": "ADM-DATEONLY",
                "document_title": "入院记录",
                "admission_datetime": "2026-09-10 08:30:00",
                "record_content": "主诉：发热2天。入院诊断：社区获得性肺炎。",
            }
        ],
        "discharge_record": [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "document_id": "DIS-DATEONLY",
                "document_title": "出院记录",
                "condition_transform": "好转",
                "admission_date": "2026-09-10",
                "discharge_date": "2026-09-17",
                "discharge_time": "",
                "discharge_condition": "好转",
                "discharge_order": "门诊随访复查血常规。",
                "record_content": f"诊疗经过：抗感染治疗后好转。出院情况：{quote}。出院医嘱：门诊随访复查血常规。",
            }
        ],
    }

    # 无 LLM 时纯日期不得走快路径放行 -> 保留 data_gap
    exec_nollm, _, pub_nollm = await _run_extended_rules_cdm(
        rule_ids=DEATH_RULES, rows_by_source=rows, llm_client=None, ref=ref
    )
    assert exec_nollm.llm_call_count == 0
    for rid in DEATH_RULES:
        assert pub_nollm[rid]["status"] == "data_gap", rid

    # 配置受控 LLM 核验存活后 -> 四条死亡规则合法不适用（仅 1 次共享 LLM 调用）
    alive_client = _ScriptedLLM(
        lambda _p, _n: _openai_json(
            {
                "status": "improved_discharge",
                "outcome_basis": "completed_alive_discharge",
                "evidence_quote": quote,
            }
        )
    )
    exec_ok, _, pub_ok = await _run_extended_rules_cdm(
        rule_ids=DEATH_RULES, rows_by_source=rows, llm_client=alive_client, ref=ref
    )
    assert exec_ok.llm_call_count == 1
    for rid in DEATH_RULES:
        assert pub_ok[rid]["status"] == "not_applicable", rid
        assert pub_ok[rid]["reason_code"] == "trigger_absent_complete", rid

    # 反例：discharge_date 早于入院日期 -> 严格拦截（0 次 LLM）
    bad_date_rows = {
        **rows,
        "discharge_record": [{**rows["discharge_record"][0], "discharge_date": "2026-09-09"}],
    }
    exec_bad, _, pub_bad = await _run_extended_rules_cdm(
        rule_ids=DEATH_RULES, rows_by_source=bad_date_rows, llm_client=alive_client, ref=ref
    )
    assert exec_bad.llm_call_count == 0
    for rid in DEATH_RULES:
        assert pub_bad[rid]["status"] == "data_gap", rid


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,body_snippet",
    [
        ("family_history_deceased", "家族史：父亲已病故，母亲已去世。"),
        ("prior_cpr_history", "既往史：3年前院外曾突发心跳呼吸停止，经心肺复苏术后恢复良好。"),
        ("empty_death_template_labels", "死亡时间：   死亡原因：   死亡诊断：   "),
    ],
)
async def test_wp_b_death_high_fp_patterns_downgraded_to_needs_semantics_and_verified(
    case_name: str, body_snippet: str
):
    quote = "患者本次住院经治疗病情好转，生命体征平稳，办理出院"
    doc = {
        "document_id": f"DIS-{case_name}",
        "document_title": "出院记录",
        "condition_transform": "好转",
        "discharge_condition": "好转",
        "discharge_order": "门诊随访",
        "record_content": f"{body_snippet} 出院情况：{quote}。出院医嘱：门诊随访。",
    }
    triage = _evaluate_ordinary_discharge_outcome_safety(
        doc, {}, resolved_condition="好转", resolved_order="门诊随访"
    )
    assert triage == "needs_semantics", case_name

    # 送入四条死亡规则端到端：LLM 区分家族史/既往史/空模板后四条全部合法不适用
    ref = CaseRef("INST-WPB", f"PAT-{case_name}", f"VIS-{case_name}")
    rows = {
        "inpat_registration": [],
        "admission_record": [
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "document_id": f"ADM-{case_name}",
                "document_title": "入院记录",
                "admission_datetime": "2026-09-10 08:30:00",
                "record_content": "入院记录正文。",
            }
        ],
        "discharge_record": [
            {
                **doc,
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "admission_date": "2026-09-10",
                "discharge_date": "2026-09-17",
                "discharge_time": "2026-09-17 09:15:00",
            }
        ],
    }
    client = _ScriptedLLM(
        lambda _p, _n: _openai_json(
            {
                "status": "history_or_family_death_only",
                "outcome_basis": "completed_alive_discharge",
                "evidence_quote": quote,
            }
        )
    )
    execution, _, published = await _run_extended_rules_cdm(
        rule_ids=DEATH_RULES, rows_by_source=rows, llm_client=client, ref=ref
    )
    assert execution.llm_call_count == 1
    for rid in DEATH_RULES:
        assert published[rid]["status"] == "not_applicable", (case_name, rid)


@pytest.mark.unit
@pytest.mark.parametrize(
    "doc,reg",
    [
        ({"discharge_condition": "好转", "record_content": "死亡时间：2026-09-17 14:20，患者临床情况恶化。"}, {}),
        ({"discharge_condition": "好转", "record_content": "经抢救无效宣告临床死亡，行尸体料理。"}, {}),
        ({"discharge_condition": "好转", "death_datetime": "2026-09-17 14:20:00"}, {}),
        ({"condition_transform": "死亡", "record_content": "好转出院。"}, {}),
        ({"discharge_condition": "好转"}, {"discharge_status": "死亡出院"}),
    ],
)
def test_wp_b_death_explicit_death_time_and_structured_death_still_hard_rejected(doc, reg):
    assert (
        _evaluate_ordinary_discharge_outcome_safety(
            doc, reg, resolved_condition=str(doc.get("discharge_condition") or ""), resolved_order="门诊随访"
        )
        == "reject"
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_b_death_fallback_long_text_chunking_covers_tail_and_enforces_redlines():
    # 1) >8,000 字超长出院记录，末端第 11,500 字处才有“出院情况”
    tail_quote = "出院情况：患者一般情况良好，神志清，生命体征平稳，准予好转出院。"
    filler = "住院期间每日监测生命体征及复查生化指标均逐步改善，继续规范抗感染及营养支持治疗。"
    long_body = "入院情况：患者因重症肺炎入院。" + (filler * 270) + tail_quote
    assert len(long_body) > MAX_TEXT_CHARS

    chunks = _split_redacted_text_into_chunks(long_body)
    assert chunks is not None and len(chunks) >= 2
    assert all(len(c) <= MAX_TEXT_CHARS for c in chunks)
    assert tail_quote in chunks[-1]

    def _chunk_handler(prompt: str, _call_no: int) -> dict[str, Any]:
        if tail_quote in prompt:
            return _openai_json(
                {
                    "status": "improved_discharge",
                    "outcome_basis": "completed_alive_discharge",
                    "evidence_quote": tail_quote,
                }
            )
        return _openai_json(
            {
                "status": "unknown",
                "outcome_basis": "unknown_or_conflict",
                "evidence_quote": "",
            }
        )

    client_ok = _ScriptedLLM(_chunk_handler)
    outcome_ok = await verify_ordinary_alive_discharge_semantics(
        discharge_row={"document_title": "出院记录", "record_content": long_body},
        llm_client=client_ok,
    )
    assert outcome_ok.verified is True
    assert outcome_ok.status == "improved_discharge"
    assert outcome_ok.evidence_quote == tail_quote
    assert outcome_ok.llm_call_count == len(chunks)

    # 2) 超长记录前段声称好转、末段出现实际死亡/矛盾 -> 绝不早退，必须扫描全段并 fail-closed
    conflict_body = (
        "出院情况：前期一度好转，生命体征平稳。"
        + (filler * 270)
        + "后续病情突发恶化，经抢救无效临床死亡。"
    )
    assert len(conflict_body) > MAX_TEXT_CHARS

    def _conflict_handler(prompt: str, _call_no: int) -> dict[str, Any]:
        if "经抢救无效临床死亡" in prompt:
            return _openai_json(
                {
                    "status": "actual_death",
                    "outcome_basis": "unknown_or_conflict",
                    "evidence_quote": "经抢救无效临床死亡",
                }
            )
        return _openai_json(
            {
                "status": "improved_discharge",
                "outcome_basis": "completed_alive_discharge",
                "evidence_quote": "前期一度好转，生命体征平稳",
            }
        )

    client_conflict = _ScriptedLLM(_conflict_handler)
    outcome_conflict = await verify_ordinary_alive_discharge_semantics(
        discharge_row={"document_title": "出院记录", "record_content": conflict_body},
        llm_client=client_conflict,
    )
    assert outcome_conflict.verified is False
    assert outcome_conflict.status == "actual_death"
    assert outcome_conflict.llm_call_count >= 2

    # 3) 超出 MAX_CHUNKS 极端超长 -> fail-closed，0 次 LLM 调用
    huge_body = "一般情况平稳。" * (MAX_TEXT_CHARS * (MAX_CHUNKS + 1) // 6)
    client_never = _ScriptedLLM(lambda *_a: (_ for _ in ()).throw(AssertionError("不得调用 LLM")))
    outcome_huge = await verify_ordinary_alive_discharge_semantics(
        discharge_row={"document_title": "出院记录", "record_content": huge_body},
        llm_client=client_never,
    )
    assert outcome_huge.verified is False
    assert outcome_huge.status == "unresolved"
    assert outcome_huge.llm_call_count == 0


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,row,llm_payload",
    [
        (
            "dying_self_discharge_over_eager_llm",
            {"document_title": "出院记录", "record_content": "患者呈濒死状态，家属签字自动出院。"},
            {"status": "self_discharge_alive", "outcome_basis": "completed_alive_discharge", "evidence_quote": "患者呈濒死状态，家属签字自动出院"},
        ),
        (
            "order_and_followup_only",
            {"document_title": "出院记录", "discharge_order": "出院带药阿司匹林，门诊随访复查。", "record_content": "出院医嘱：出院带药阿司匹林，门诊随访复查。"},
            {"status": "improved_discharge", "outcome_basis": "completed_alive_discharge", "evidence_quote": "出院带药阿司匹林，门诊随访复查"},
        ),
        (
            "planned_tomorrow_discharge",
            {"document_title": "出院记录", "record_content": "目前病情尚可，拟明日办理出院手续。"},
            {"status": "improved_discharge", "outcome_basis": "completed_alive_discharge", "evidence_quote": "拟明日办理出院手续"},
        ),
        (
            "conflicting_outcome",
            {"document_title": "出院记录", "record_content": "出院情况：好转；另一段记载病情恶化结局矛盾。"},
            {"status": "conflicting_outcome", "outcome_basis": "unknown_or_conflict", "evidence_quote": "结局矛盾"},
        ),
        (
            "numeric_code_guessing_blocked",
            {"document_title": "出院记录", "discharge_condition": "1", "record_content": "出院情况：1"},
            {"status": "cured_discharge", "outcome_basis": "completed_alive_discharge", "evidence_quote": "出院情况：1"},
        ),
    ],
)
async def test_wp_b_death_fallback_redlines_always_verified_false(case_name, row, llm_payload):
    client = _ScriptedLLM(lambda _p, _n: _openai_json(llm_payload))
    outcome = await verify_ordinary_alive_discharge_semantics(discharge_row=row, llm_client=client)
    assert outcome.verified is False, case_name


# ===========================================================================
# 2. H06 诊断表缺失时读取出院正文（malignancy_fact.py）
# ===========================================================================


def _malignancy_llm(state_by_name: Mapping[str, str]):
    def _handler(prompt: str, _n: int) -> dict[str, Any]:
        raw = prompt.split("输入：", 1)[1]
        items = json.loads(raw)
        results = []
        for item in items:
            name = item["diagnosis_name"]
            st = next((v for k, v in state_by_name.items() if k in name), "explicit_nonmalignant")
            results.append({"ref": item["ref"], "state": st})
        return _openai_json({"schema_version": MALIGNANCY_SCHEMA_VERSION, "results": results})

    return _ScriptedLLM(_handler)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_b_malignancy_falls_back_to_formal_discharge_diagnosis_in_body():
    # 场景 1：diagnosis 仅有病案首页行被过滤、discharge_record_diagnosis 为空 -> 回退读取单行出院正文正式「出院诊断」（忽略入院疑诊）
    single_line_benign_dis = {
        "document_id": "DIS-MAL-1",
        "record_content": "入院诊断：右肺占位待排 出院诊断：1.急性社区获得性肺炎 2.原发性高血压 出院情况：好转出院",
    }
    state = _cdm_auto_state({"discharge_record": [single_line_benign_dis]})
    with snapshot_context.activate(state):
        sources = build_stage_malignancy_sources(
            visit_stage="discharged",
            admission_state="empty",
            admission_rows=(),
            diagnosis_state="available",
            diagnosis_rows=({"diagnosis_source": "病案首页", "diagnosis_name": "肺炎"},),
            discharge_diagnosis_state="empty",
            discharge_diagnosis_rows=(),
            pathology_state="empty",
            pathology_rows=(),
        )
    assert sources[0].source_key == "discharge_record"
    names = [r["diagnosis_name"] for r in sources[0].rows]
    assert names == ["急性社区获得性肺炎", "原发性高血压"]
    assert all("占位" not in n for n in names)

    resolver = MalignancyFactResolver(_malignancy_llm({"肺炎": "explicit_nonmalignant", "高血压": "explicit_nonmalignant"}))
    res = await resolver.resolve(sources)
    assert (res.state, res.reason_code) == ("absent", "malignancy_absent_complete")

    # 场景 2：正式出院诊断为明确恶性肿瘤 -> confirmed
    malignant_sources = build_stage_malignancy_sources(
        visit_stage="discharged",
        admission_state="empty",
        admission_rows=(),
        diagnosis_state="empty",
        diagnosis_rows=(),
        discharge_diagnosis_state="empty",
        discharge_diagnosis_rows=(),
        pathology_state="empty",
        pathology_rows=(),
        discharge_record_state="available",
        discharge_record_rows=(
            {"document_id": "DIS-MAL-2", "record_content": "出院诊断：1.右肺腺癌 2.2型糖尿病\n出院情况：好转"},
        ),
    )
    res_mal = await MalignancyFactResolver(_malignancy_llm({"肺腺癌": "explicit_malignant"})).resolve(malignant_sources)
    assert (res_mal.state, res_mal.reason_code) == ("confirmed", "malignancy_confirmed")

    # 场景 3：正式出院诊断仍为疑诊/待排/病理未明 -> 保留 malignancy_semantics_uncertain（S05 需人工复核）
    uncertain_sources = build_stage_malignancy_sources(
        visit_stage="discharged",
        admission_state="empty",
        admission_rows=(),
        diagnosis_state="empty",
        diagnosis_rows=(),
        discharge_diagnosis_state="empty",
        discharge_diagnosis_rows=(),
        pathology_state="empty",
        pathology_rows=(),
        discharge_record_state="available",
        discharge_record_rows=(
            {"document_id": "DIS-MAL-3", "record_content": "出院诊断：右肺占位性病变待排（病理未明）\n出院情况：好转"},
        ),
    )
    res_unc = await MalignancyFactResolver(_malignancy_llm({"待排": "uncertain"})).resolve(uncertain_sources)
    assert (res_unc.state, res_unc.reason_code) == ("unknown", "malignancy_semantics_uncertain")
    assert len(res_unc.uncertain_rows) == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_b_malignancy_body_fallback_protections_and_structured_priority():
    # 反例 1：出院正文仅有「入院诊断」无正式「出院诊断」-> 严禁以入院疑诊替代，保持 unknown
    only_adm_sources = build_stage_malignancy_sources(
        visit_stage="discharged",
        admission_state="empty",
        admission_rows=(),
        diagnosis_state="empty",
        diagnosis_rows=(),
        discharge_diagnosis_state="empty",
        discharge_diagnosis_rows=(),
        pathology_state="empty",
        pathology_rows=(),
        discharge_record_state="available",
        discharge_record_rows=(
            {"document_id": "DIS-NO-FINAL", "record_content": "入院诊断：胃窦占位待排\n出院情况：好转"},
        ),
    )
    assert only_adm_sources[0].rows == ()
    res_no_final = await MalignancyFactResolver(None).resolve(only_adm_sources)
    assert res_no_final.state == "unknown"

    # 反例 2：同篇出院记录存在冲突的两处「出院诊断」-> 直接保留 malignancy_semantics_uncertain（0 LLM）
    conflict_sources = build_stage_malignancy_sources(
        visit_stage="discharged",
        admission_state="empty",
        admission_rows=(),
        diagnosis_state="empty",
        diagnosis_rows=(),
        discharge_diagnosis_state="empty",
        discharge_diagnosis_rows=(),
        pathology_state="empty",
        pathology_rows=(),
        discharge_record_state="available",
        discharge_record_rows=(
            {"document_id": "DIS-CONF", "record_content": "出院诊断：急性肺炎\n出院诊断：右肺腺癌"},
        ),
    )
    res_conf = await MalignancyFactResolver(None).resolve(conflict_sources)
    assert (res_conf.state, res_conf.reason_code) == ("unknown", "malignancy_semantics_uncertain")

    # 优先级：结构化 diagnosis 有有效非首页行时，优先使用结构化诊断表（不读正文）
    struct_sources = build_stage_malignancy_sources(
        visit_stage="discharged",
        admission_state="empty",
        admission_rows=(),
        diagnosis_state="available",
        diagnosis_rows=({"diagnosis_type": "出院诊断", "diagnosis_name": "急性胆囊炎"},),
        discharge_diagnosis_state="empty",
        discharge_diagnosis_rows=(),
        pathology_state="empty",
        pathology_rows=(),
        discharge_record_state="available",
        discharge_record_rows=(
            {"document_id": "DIS-PRIO", "record_content": "出院诊断：右肺腺癌"},
        ),
    )
    assert struct_sources[0].source_key == "diagnosis"
    assert struct_sources[0].rows[0]["diagnosis_name"] == "急性胆囊炎"


# ===========================================================================
# 3. 08-01-02 出院带药单行正文断链与 CDM 无带药核验（discharge_family.py）
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_b_08_01_02_single_line_body_without_discharge_order_and_empty_rx():
    ref = CaseRef("INST-WPB", "PAT-WPB-M1", "VIS-WPB-M1")
    # 场景 1：单行完整正文含完整四要素带药，结构化 discharge_order="" 且 inpat_prescription=[] -> 正常合规
    single_line_compliant = (
        "入院情况：患者因冠心病入院。诊疗经过：住院期间行规范抗血小板及调脂治疗，病情平稳。"
        "出院情况：一般情况良好，生命体征平稳。"
        "出院带药：阿司匹林肠溶片 100mg 口服 每日1次 连服30天；瑞舒伐他汀钙片 10mg 口服 每晚1次 连服30天。"
    )
    client_compliant = _ScriptedLLM(
        lambda _p, _n: _openai_json(
            {
                "schema_version": DISCHARGE_MED_SCHEMA_VERSION,
                "state": "medications_present",
                "items": [
                    {
                        "drug_name": {"state": "present", "quote": "阿司匹林肠溶片"},
                        "dose": {
                            "judgement": "complete",
                            "quote": "100mg",
                            "evidence_quote": "阿司匹林肠溶片 100mg 口服 每日1次 连服30天",
                        },
                        "route": {"state": "present", "quote": "口服"},
                        "medication_time": {"state": "present", "quote": "每日1次 连服30天"},
                    },
                    {
                        "drug_name": {"state": "present", "quote": "瑞舒伐他汀钙片"},
                        "dose": {
                            "judgement": "complete",
                            "quote": "10mg",
                            "evidence_quote": "瑞舒伐他汀钙片 10mg 口服 每晚1次 连服30天",
                        },
                        "route": {"state": "present", "quote": "口服"},
                        "medication_time": {"state": "present", "quote": "每晚1次 连服30天"},
                    },
                ],
            }
        )
    )
    exec_ok, _, pub_ok = await _run_extended_rules_cdm(
        rule_ids=("LX0609-08-01-02",),
        rows_by_source={
            "discharge_record": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "document_id": "DIS-M-OK",
                    "discharge_order": "",
                    "record_content": single_line_compliant,
                }
            ],
            "inpat_prescription": [],
            "inpat_prescription_item": [],
        },
        llm_client=client_compliant,
        ref=ref,
    )
    assert exec_ok.llm_call_count == 1
    assert pub_ok["LX0609-08-01-02"]["status"] == "compliant"
    assert pub_ok["LX0609-08-01-02"]["reason_code"] == "requirement_satisfied"

    # 场景 2：单行完整正文含带药但缺用药时间（真实违规），discharge_order="" 且 inpat_prescription=[] -> non_compliant
    single_line_defect = (
        "入院情况：患者因高血压入院。诊疗经过：降压治疗后血压平稳。"
        "出院情况：一般情况良好，生命体征平稳。出院带药：氨氯地平片 5mg 口服。"
    )
    client_defect = _ScriptedLLM(
        lambda _p, _n: _openai_json(
            {
                "schema_version": DISCHARGE_MED_SCHEMA_VERSION,
                "state": "medications_present",
                "items": [
                    {
                        "drug_name": {"state": "present", "quote": "氨氯地平片"},
                        "dose": {
                            "judgement": "complete",
                            "quote": "5mg",
                            "evidence_quote": "氨氯地平片 5mg 口服",
                        },
                        "route": {"state": "present", "quote": "口服"},
                        "medication_time": {"state": "missing", "quote": None},
                    }
                ],
            }
        )
    )
    _, _, pub_defect = await _run_extended_rules_cdm(
        rule_ids=("LX0609-08-01-02",),
        rows_by_source={
            "discharge_record": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "document_id": "DIS-M-DEF",
                    "discharge_order": "",
                    "record_content": single_line_defect,
                }
            ],
            "inpat_prescription": [],
            "inpat_prescription_item": [],
        },
        llm_client=client_defect,
        ref=ref,
    )
    assert pub_defect["LX0609-08-01-02"]["status"] == "non_compliant"
    assert pub_defect["LX0609-08-01-02"]["reason_code"] == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_b_08_01_02_cdm_auto_no_medication_llm_verification_and_redlines():
    ref = CaseRef("INST-WPB", "PAT-WPB-M2", "VIS-WPB-M2")
    # 场景 1：CDM 自动模式（非 PDF 样本），完整无换行单行正文无带药 + 空处方表 -> 走正向无带药核验判合法不适用
    single_line_no_med = (
        "入院情况：急性阑尾炎行腹腔镜阑尾切除术。诊疗经过：术后抗感染及换药切口甲级愈合。"
        "出院情况：一般情况良好，无腹痛发热。出院医嘱：注意休息，术后7天门诊拆线复查。"
    )

    def _no_med_handler(prompt: str, _n: int) -> dict[str, Any]:
        if "no_discharge_medication" in prompt:
            return _openai_json(
                {
                    "results": [
                        {
                            "doc_id": "D1",
                            "status": "no_discharge_medication",
                            "evidence_quote": "注意休息，术后7天门诊拆线复查",
                        }
                    ]
                }
            )
        return _openai_json(
            {
                "schema_version": DISCHARGE_MED_SCHEMA_VERSION,
                "state": "no_medications",
                "items": [],
            }
        )

    client_no_med = _ScriptedLLM(_no_med_handler)
    _, decisions_ok, pub_ok = await _run_extended_rules_cdm(
        rule_ids=("LX0609-08-01-02",),
        rows_by_source={
            "discharge_record": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "document_id": "DIS-NOMED-CDM",
                    "discharge_order": "",
                    "record_content": single_line_no_med,
                }
            ],
            "inpat_prescription": [],
            "inpat_prescription_item": [],
        },
        llm_client=client_no_med,
        ref=ref,
    )
    assert decisions_ok["LX0609-08-01-02"].affirmative_applicability is True
    assert pub_ok["LX0609-08-01-02"]["status"] == "not_applicable"
    assert pub_ok["LX0609-08-01-02"]["reason_code"] == "trigger_absent_complete"

    # 反例 1：处方源健康态异常（query_error）时绝不放行不适用
    _, decisions_err, pub_err = await _run_extended_rules_cdm(
        rule_ids=("LX0609-08-01-02",),
        rows_by_source={
            "discharge_record": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "document_id": "DIS-NOMED-ERR",
                    "discharge_order": "1.注意休息；2.门诊随访。",
                    "record_content": single_line_no_med,
                }
            ],
            "inpat_prescription": [],
            "inpat_prescription_item": [],
        },
        scope_overrides={"inpat_prescription": {"status": "query_error"}},
        llm_client=client_no_med,
        ref=ref,
    )
    assert decisions_err["LX0609-08-01-02"].affirmative_applicability is False
    assert pub_err["LX0609-08-01-02"]["status"] == "data_gap"

    # 反例 2：有正式有效出院处方但医生在出院记录中未写带药 -> 严禁以处方替代医生书写，判 non_compliant
    client_absent = _ScriptedLLM(
        lambda _p, _n: _openai_json(
            {
                "schema_version": DISCHARGE_MED_SCHEMA_VERSION,
                "state": "no_medications",
                "items": [],
            }
        )
    )
    _, _, pub_omit = await _run_extended_rules_cdm(
        rule_ids=("LX0609-08-01-02",),
        rows_by_source={
            "discharge_record": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "document_id": "DIS-OMIT-RX",
                    "discharge_order": "",
                    "record_content": single_line_no_med,
                }
            ],
            "inpat_prescription": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "prescription_id": "RX-1",
                    "order_type": "出院带药",
                    "order_status": "执行",
                }
            ],
            "inpat_prescription_item": [
                {
                    "institute_id": ref.institute_id,
                    "patient_id": ref.patient_id,
                    "visit_id": ref.visit_id,
                    "prescription_id": "RX-1",
                    "prescription_item_id": "RXI-1",
                    "generic_name": "头孢呋辛酯片",
                }
            ],
        },
        llm_client=client_absent,
        ref=ref,
    )
    assert pub_omit["LX0609-08-01-02"]["status"] == "non_compliant"
    assert pub_omit["LX0609-08-01-02"]["reason_code"] == "requirement_violated"


# ===========================================================================
# 4. H06 01-01-02 主诉与第一诊断（course_quality/rule_018.py）
# ===========================================================================


@pytest.mark.unit
def test_wp_b_rule_018_consumes_main_diag_flag_and_blocks_unordered_guessing():
    # WP-A 补投影 main_diag_flag 确定第一诊断（无 diagnosis_no）
    docs_main_flag = {
        "diagnosis": [
            {"diagnosis_type": "初步诊断", "diagnosis_name": "原发性高血压", "main_diag_flag": "0"},
            {"diagnosis_type": "初步诊断", "diagnosis_name": "急性单纯性阑尾炎", "main_diag_flag": "1"},
            {"diagnosis_type": "初步诊断", "diagnosis_name": "2型糖尿病", "main_diag_flag": "0"},
        ]
    }
    assert _lx018_primary_diagnosis_resolution(docs_main_flag) == ("available", "急性单纯性阑尾炎")

    # 主诊断标志优先于普通序号
    docs_main_priority = {
        "diagnosis": [
            {"diagnosis_type": "初步诊断", "diagnosis_name": "高血压病", "diagnosis_no": "1", "main_diag_flag": "0"},
            {"diagnosis_type": "初步诊断", "diagnosis_name": "急性心肌梗死", "diagnosis_no": "2", "main_diag_flag": "1"},
        ]
    }
    assert _lx018_primary_diagnosis_resolution(docs_main_priority) == ("available", "急性心肌梗死")

    # 反例 1：多条无序且无主诊断标志 -> 严禁猜测
    docs_unordered = {
        "diagnosis": [
            {"diagnosis_type": "初步诊断", "diagnosis_name": "原发性高血压"},
            {"diagnosis_type": "初步诊断", "diagnosis_name": "急性单纯性阑尾炎"},
        ]
    }
    assert _lx018_primary_diagnosis_resolution(docs_unordered) == ("unknown", "")

    # 反例 2：双主诊断冲突 -> fail-closed
    docs_dual_main = {
        "diagnosis": [
            {"diagnosis_type": "初步诊断", "diagnosis_name": "原发性高血压", "main_diag_flag": "1"},
            {"diagnosis_type": "初步诊断", "diagnosis_name": "急性阑尾炎", "main_diag_flag": "1"},
        ]
    }
    assert _lx018_primary_diagnosis_resolution(docs_dual_main) == ("unknown", "")

    # 反例 3：diagnosis_main 与 main_diag_flag 互相矛盾 -> 不盲认主诊断
    docs_flag_conflict = {
        "diagnosis": [
            {"diagnosis_type": "初步诊断", "diagnosis_name": "原发性高血压", "diagnosis_main": "是", "main_diag_flag": "0"},
            {"diagnosis_type": "初步诊断", "diagnosis_name": "急性阑尾炎"},
        ]
    }
    assert _lx018_primary_diagnosis_resolution(docs_flag_conflict) == ("unknown", "")


@pytest.mark.unit
def test_wp_b_rule_018_single_line_body_complaint_exact_20_char_count_and_first_diagnosis():
    # 无换行单行粘连正文：主诉恰好 20 有效字（合规）+ 初步诊断编号 1
    cc_20 = "反复咳嗽、咳痰、喘息、气促，伴发热10+天，加重2天"
    assert _lx018_effective_complaint_length(cc_20) == 20
    single_line_ok = (
        f"姓名：某性别：男年龄：58岁主诉：{cc_20}现病史：患者10天前受凉后出现咳嗽。"
        "体格检查：双肺呼吸音粗初步诊断：1、社区获得性肺炎 2、原发性高血压医师签名：合成医师"
    )
    docs_ok = {"admission_record": [{"record_content": single_line_ok}]}
    assert _lx018_complaint_text(docs_ok) == cc_20
    length_ok = _lx018_length_criterion_result(docs_ok)
    assert length_ok.status is CriterionStatus.PASSED
    assert length_ok.actual_value == 20
    assert _lx018_primary_diagnosis_resolution(docs_ok) == ("available", "社区获得性肺炎")

    # 无换行单行粘连正文：主诉 21 有效字（真实违规）
    cc_21 = "反复咳嗽、咳痰、喘息、气促，伴发热10+天，再加重2天"
    assert _lx018_effective_complaint_length(cc_21) == 21
    docs_long = {
        "admission_record": [
            {"record_content": f"性别：男主诉：{cc_21}现病史：患者10天前起病。初步诊断：急性支气管炎医师签名：王某"}
        ]
    }
    assert _lx018_complaint_text(docs_long) == cc_21
    length_fail = _lx018_length_criterion_result(docs_long)
    assert length_fail.status is CriterionStatus.FAILED
    assert length_fail.actual_value == 21
    assert _lx018_primary_diagnosis_resolution(docs_long) == ("available", "急性支气管炎")

    # 反例保护：外院摘录/引号内主诉绝不误提；多条无序号初步诊断绝不盲猜
    for bad_body in (
        "外院病历摘录：主诉：右下腹痛3天。现病史：无。",
        '外院记录“主诉：右下腹痛3天。”现病史：无。',
        "主诉：右下腹痛3天现病史：无。主诉：胸痛2天现病史：无。",
    ):
        assert _lx018_complaint_text({"admission_record": [{"record_content": bad_body}]}) == ""

    unordered_body_docs = {
        "admission_record": [
            {"record_content": "性别：男主诉：腹痛2天现病史：2天前腹痛初步诊断：急性阑尾炎；高血压病医师签名：张某"}
        ]
    }
    assert _lx018_primary_diagnosis_resolution(unordered_body_docs) == ("unknown", "")


# ===========================================================================
# 5. 01-02-02 首次病程鉴别诊断（course_quality/rule_077.py）
# ===========================================================================


def _build_077_session(rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]]):
    state = _cdm_auto_state(rows_by_source)
    reader = _make_reader(rows_by_source)
    return state, build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-01-02-02",),
        institute_id="INST-WPB",
        patient_id="PAT-WPB-077",
        visit_id="VIS-WPB-077",
        source_schema="cdm",
        created_at="2026-09-25T10:00:00+08:00",
        row_reader=reader,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_b_rule_077_consumes_diagnosis_discussion_and_detects_conflict():
    # 场景 1：仅 WP-A 补投影的 diagnosis_discussion 有鉴别诊断 -> 正常合规
    rows_ok = {
        "first_course_record": [
            {
                "document_id": "FC-DISC-1",
                "document_title": "首次病程记录",
                "record_time": "2026-09-10 10:00:00",
                "diagnosis_discussion": "1.急性心肌梗死：心电图动态演变及心肌酶升高可鉴别；2.主动脉夹层：行CTA排除。",
                "record_content": "病例特点：老年男性，胸痛3小时。初步诊断：不稳定型心绞痛。",
            }
        ],
        "first_course_record_diagnosis": [
            {
                "document_id": "FC-DISC-1",
                "diagnosis_type": "初步诊断",
                "main_diag_flag": "1",
                "diagnosis_name": "不稳定型心绞痛",
            }
        ],
    }
    state, session = _build_077_session(rows_ok)
    client_related = _ScriptedLLM(
        lambda _p, _n: _openai_json(
            {
                "relation_state": "related",
                "rationale_code": "same_clinical_problem",
                "medical_analysis": "鉴别诊断急性心肌梗死与主动脉夹层均围绕第一诊断不稳定型心绞痛的急性胸痛核心临床问题展开。",
                "evidence_id": "",
            }
        )
    )
    with snapshot_context.activate(state), material_review():
        execution = await evaluate_rule_077(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=client_related,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(execution.decision,),
            expected_rule_ids=("LX0609-01-02-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
    assert execution.llm_call_count == 1
    assert "急性心肌梗死" in client_related.prompts[0]
    assert reduced.final_state is CustomerFinalState.COMPLIANT

    # 场景 2：diagnosis_discussion 中显式「鉴别诊断」栏目与 differential_diagnosis 冲突 -> linkage_unresolved
    rows_conflict = {
        "first_course_record": [
            {
                "document_id": "FC-DISC-CONF",
                "document_title": "首次病程记录",
                "record_time": "2026-09-10 10:00:00",
                "differential_diagnosis": "肺结核",
                "diagnosis_discussion": "鉴别诊断：急性阑尾炎",
                "record_content": "病例特点：咳嗽3天。",
            }
        ],
        "first_course_record_diagnosis": [
            {
                "document_id": "FC-DISC-CONF",
                "diagnosis_type": "初步诊断",
                "diagnosis_main": "是",
                "diagnosis_name": "社区获得性肺炎",
            }
        ],
    }
    state_c, session_c = _build_077_session(rows_conflict)
    client_never = _ScriptedLLM(lambda *_a: (_ for _ in ()).throw(AssertionError("冲突时不得调用 LLM")))
    with snapshot_context.activate(state_c), material_review():
        exec_c = await evaluate_rule_077(
            snapshot=session_c.snapshot,
            materials=session_c.materials,
            llm_client=client_never,
        )
    assert exec_c.llm_call_count == 0
    assert exec_c.decision.reason_code == "linkage_unresolved"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wp_b_rule_077_deduplicates_conflict_free_revisions_and_preserves_real_conflicts():
    # 场景 1：两份无冲突修订首程（不同 document_id，无独立鉴别标题单行正文）-> 去重选最新有效版，解除 len==1 死锁
    rows_revisions = {
        "first_course_record": [
            {
                "document_id": "FC-REV-1",
                "document_title": "首次病程记录",
                "record_time": "2026-09-10 09:00:00",
                "record_content": "病例特点：青年男性，转移性右下腹痛2天。诊断分析：考虑急性阑尾炎。",
            },
            {
                "document_id": "FC-REV-2",
                "document_title": "首次病程记录",
                "record_time": "2026-09-10 10:30:00",
                "record_content": "病例特点：青年男性，转移性右下腹痛2天。诊断分析：考虑急性阑尾炎，需与右侧输尿管结石及急性胃肠炎鉴别，拟行阑尾超声明确。",
            },
        ],
        "first_course_record_diagnosis": [
            {
                "document_id": "FC-REV-1",
                "diagnosis_type": "初步诊断",
                "diagnosis_main": "是",
                "diagnosis_name": "急性阑尾炎",
            },
            {
                "document_id": "FC-REV-2",
                "diagnosis_type": "初步诊断",
                "diagnosis_main": "是",
                "diagnosis_name": "急性阑尾炎",
            },
        ],
    }
    state_r, session_r = _build_077_session(rows_revisions)

    def _rev_handler(prompt: str, _n: int) -> dict[str, Any]:
        if "鉴别诊断" in prompt and "relation_state" not in prompt:
            # llm_section_locator 未定位独立栏目 -> 触发全正文兜底（验证两阶段均已解除 len==1 死锁）
            return _openai_json({"status": "not_found", "start_anchor": "", "end_anchor": ""})
        return _openai_json(
            {
                "relation_state": "related",
                "rationale_code": "same_clinical_problem",
                "medical_analysis": "首次病程正文围绕转移性右下腹痛与右侧输尿管结石、急性胃肠炎进行鉴别，与第一诊断急性阑尾炎临床问题一致。",
                "evidence_id": "",
            }
        )

    client_rev = _ScriptedLLM(_rev_handler)
    with snapshot_context.activate(state_r), material_review():
        exec_r = await evaluate_rule_077(
            snapshot=session_r.snapshot,
            materials=session_r.materials,
            llm_client=client_rev,
        )
        reduced_r = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(exec_r.decision,),
            expected_rule_ids=("LX0609-01-02-02",),
            snapshot=session_r.snapshot,
            evidence_materials=session_r.materials,
        )[0]
    assert reduced_r.final_state is CustomerFinalState.COMPLIANT
    assert any("右侧输尿管结石" in p for p in client_rev.prompts)

    # 场景 2：真实第一诊断冲突（FC-A 急性阑尾炎 vs FC-B 急性胆囊炎）-> 严禁去重遮蔽，保留 linkage_unresolved
    rows_diag_conflict = {
        "first_course_record": [
            {
                "document_id": "FC-CONF-A",
                "document_title": "首次病程记录",
                "record_time": "2026-09-10 09:00:00",
                "differential_diagnosis": "急性胃肠炎",
                "record_content": "病例特点：腹痛2天。",
            },
            {
                "document_id": "FC-CONF-B",
                "document_title": "首次病程记录",
                "record_time": "2026-09-10 10:00:00",
                "differential_diagnosis": "急性胃肠炎",
                "record_content": "病例特点：腹痛2天。",
            },
        ],
        "first_course_record_diagnosis": [
            {"document_id": "FC-CONF-A", "diagnosis_type": "初步诊断", "diagnosis_main": "是", "diagnosis_name": "急性阑尾炎"},
            {"document_id": "FC-CONF-B", "diagnosis_type": "初步诊断", "diagnosis_main": "是", "diagnosis_name": "急性胆囊炎"},
        ],
    }
    state_dc, session_dc = _build_077_session(rows_diag_conflict)
    client_never = _ScriptedLLM(lambda *_a: (_ for _ in ()).throw(AssertionError("真实诊断冲突不得调用 LLM")))
    with snapshot_context.activate(state_dc), material_review():
        exec_dc = await evaluate_rule_077(
            snapshot=session_dc.snapshot,
            materials=session_dc.materials,
            llm_client=client_never,
        )
    assert exec_dc.llm_call_count == 0
    assert exec_dc.decision.reason_code == "linkage_unresolved"

    # 场景 3：真实鉴别诊断冲突（FC-X 肺结核 vs FC-Y 急性阑尾炎）-> 严禁去重遮蔽，保留 linkage_unresolved
    rows_diff_conflict = {
        "first_course_record": [
            {
                "document_id": "FC-DIFF-X",
                "document_title": "首次病程记录",
                "record_time": "2026-09-10 09:00:00",
                "differential_diagnosis": "肺结核",
                "record_content": "病例特点：咳嗽3天。",
            },
            {
                "document_id": "FC-DIFF-Y",
                "document_title": "首次病程记录",
                "record_time": "2026-09-10 10:00:00",
                "differential_diagnosis": "急性阑尾炎",
                "record_content": "病例特点：咳嗽3天。",
            },
        ],
        "first_course_record_diagnosis": [
            {"document_id": "FC-DIFF-X", "diagnosis_type": "初步诊断", "diagnosis_main": "是", "diagnosis_name": "社区获得性肺炎"},
            {"document_id": "FC-DIFF-Y", "diagnosis_type": "初步诊断", "diagnosis_main": "是", "diagnosis_name": "社区获得性肺炎"},
        ],
    }
    state_dfc, session_dfc = _build_077_session(rows_diff_conflict)
    with snapshot_context.activate(state_dfc), material_review():
        exec_dfc = await evaluate_rule_077(
            snapshot=session_dfc.snapshot,
            materials=session_dfc.materials,
            llm_client=client_never,
        )
    assert exec_dfc.llm_call_count == 0
    assert exec_dfc.decision.reason_code == "linkage_unresolved"
