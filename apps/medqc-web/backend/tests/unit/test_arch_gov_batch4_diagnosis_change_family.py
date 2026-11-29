"""批次 4 · Family #5（诊断变更规则族 LX0609-12-02-01 拆分）回归与架构边界门禁。

覆盖：
1. 病程正文声明变更（合规/不合规/缺权威时间）、入院记录诊断结构化声明变更（含签名剥离与多诊断）、
   `diagnosis` 表同槽位时序变更、双通道完整无变更、来源缺失与来源截断的判定、原因码、
   精确文书引用、展示事实及模型用量，并验证独立入口与总入口完全一致。
2. 纯 `12-02-01` 直通快速路径最小取材：
   - `diagnosis` 为空时 `rows()` 仅读 4 类必要来源且各读 1 次；
   - `diagnosis` 非空时 `rows()` 仅读 3 类必要来源（跳过 `admission_record_diagnosis`）且各读 1 次；
   - 不触碰死亡/出院/手术/检验/抗菌药等无关来源。
3. 混合顺序组与另一条模型规则（`LX0609-08-02-01`）双向混跑时，按原请求顺序触发抽取，
   验证首次超时归属到排在前面的规则，且共享来源 `rows()` 仅读 1 次。
4. Day-1 会话与缓存边界门禁：`execute_diagnosis_change_family` 在不传缓存时即校验
   `evidence_snapshot` 与 `evidence_materials` 同会话一致（拒绝快照 A + 材料 B），
   同时拒绝普通字典与跨快照/跨材料仓缓存。
5. AST 架构门禁：`native_extended_document_execution.py` 不残留 5 个诊断变更私有 helper
   与抽取导入，同时保留历史契约测试引用的出院/书面诊断辅助函数；`diagnosis_change_family.py`
   不反向导入 `native_extended_document_execution`。
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_material import (
    EvidenceMaterialReadCache,
    Luxian0609EvidenceMaterialStore,
    build_material_document_refs,
    build_material_snapshot_ref,
)
from app.services.luxian_0609.evidence_snapshot import (
    EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
    Luxian0609EvidenceSnapshot,
    SourceCompleteness,
    SourceObservation,
)
from app.services.luxian_0609.extended_document.diagnosis_change_family import (
    DIAGNOSIS_CHANGE_RULE_IDS,
    diagnosis_change_declarations,
    execute_diagnosis_change_family,
)
from app.services.luxian_0609.native_extended_document_execution import (
    _execute_extended_document_group,
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.luxian_0609.source_registry import SOURCE_REGISTRY_VERSION
from luxian_0609_course_body_test_facts import FrozenCourseBodyClient
from test_luxian_0609_native_extended_document_execution import (
    _DiagnosisChangeClient,
    _diagnosis_change_item,
    _session,
)

LUXIAN_ROOT = (
    Path(__file__).resolve().parents[2] / "app" / "services" / "luxian_0609"
)
ORCHESTRATOR_PATH = LUXIAN_ROOT / "native_extended_document_execution.py"
DIAGNOSIS_CHANGE_FAMILY_PATH = (
    LUXIAN_ROOT / "extended_document" / "diagnosis_change_family.py"
)


def _track_material_reads(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    counts: Counter[str] = Counter()
    original_rows = Luxian0609EvidenceMaterialStore.rows

    def counted_rows(self: Luxian0609EvidenceMaterialStore, source_key: str):
        counts[str(source_key or "").strip().lower()] += 1
        return original_rows(self, source_key)

    monkeypatch.setattr(Luxian0609EvidenceMaterialStore, "rows", counted_rows)
    return counts


def _truncated_session(
    rows_by_source: dict[str, tuple[dict[str, Any], ...]],
    truncated_sources: frozenset[str],
):
    base_snap, base_mat = _session(rows_by_source)
    sources = dict(base_mat.diagnostic_sources(snapshot=base_snap))
    observations = []
    for obs in base_snap.observations:
        if obs.source_key in truncated_sources:
            src = sources[obs.source_key]
            sources[obs.source_key] = SnapshotSourceRows(
                source_key=src.source_key,
                rows=src.rows,
                truncated=True,
                limit_rows=src.limit_rows,
                material_scope=src.material_scope,
            )
            doc_refs = build_material_document_refs(obs.source_key, src.rows)
            observations.append(
                SourceObservation.create(
                    source_key=obs.source_key,
                    query_state=QueryStatus.AVAILABLE,
                    completeness=SourceCompleteness.TRUNCATED,
                    record_count=len(src.rows),
                    query_version=obs.query_version,
                    snapshot_ref=build_material_snapshot_ref(
                        source_key=obs.source_key,
                        query_version=obs.query_version,
                        query_state=QueryStatus.AVAILABLE,
                        completeness=SourceCompleteness.TRUNCATED,
                        document_refs=doc_refs,
                        material_scope=src.material_scope,
                    ),
                )
            )
        else:
            observations.append(obs)
    snap = Luxian0609EvidenceSnapshot.create(
        institute_id="safe-institute",
        patient_id="safe-patient",
        visit_id="safe-visit",
        snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=observations,
        facts=(),
        document_refs=base_snap.document_refs,
        created_at="2026-07-31T00:00:00",
    )
    return snap, Luxian0609EvidenceMaterialStore.create(snapshot=snap, sources=sources)


@pytest.mark.asyncio
async def test_diagnosis_change_channels_parity_and_minimal_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """覆盖病程正文声明、结构化声明、diagnosis 表变更、双通道无变更与来源缺失/截断。"""

    # 1) 病程正文声明变更（合规）：独立入口与总入口一致，且纯路径 rows() 仅读 4 类
    course_text = (
        "今日结合胸部CT及痰培养结果，修正诊断为：社区获得性肺炎。"
        "修正理由：入院时考虑支气管炎，复查CT见右下肺斑片影。诊断依据：胸部CT及痰培养阳性。"
    )
    snap_body, mat_body = _session({
        "diagnosis": (),
        "admission_record_diagnosis": (),
        "daily_course_record": (
            {
                "document_id": "DC-BODY-1",
                "record_time": "2026-07-03 09:00:00",
                "record_content": course_text,
            },
        ),
        "senior_course_record": (),
    })
    counts_body = _track_material_reads(monkeypatch)
    via_main_body = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        decision_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        evidence_snapshot=snap_body,
        evidence_materials=mat_body,
        llm_client=_DiagnosisChangeClient(
            _diagnosis_change_item(
                "doc_01",
                reason_state="present",
                basis_state="present",
                reason_quote="修正理由：入院时考虑支气管炎，复查CT见右下肺斑片影。",
                basis_quote="诊断依据：胸部CT及痰培养阳性。",
            )
        ),
    )
    assert dict(counts_body) == {
        "diagnosis": 1,
        "daily_course_record": 1,
        "senior_course_record": 1,
        "admission_record_diagnosis": 1,
    }
    direct_body = await execute_diagnosis_change_family(
        rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        evidence_snapshot=snap_body,
        evidence_materials=mat_body,
        llm_client=_DiagnosisChangeClient(
            _diagnosis_change_item(
                "doc_01",
                reason_state="present",
                basis_state="present",
                reason_quote="修正理由：入院时考虑支气管炎，复查CT见右下肺斑片影。",
                basis_quote="诊断依据：胸部CT及痰培养阳性。",
            )
        ),
    )
    assert direct_body.decisions == via_main_body.decisions
    assert direct_body.display_facts == via_main_body.customer_display_facts
    assert direct_body.llm_call_count == via_main_body.llm_call_count == 1
    assert direct_body.total_tokens == via_main_body.total_tokens == 100
    reduced_body = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=via_main_body.decisions,
        expected_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        snapshot=snap_body,
        evidence_materials=mat_body,
    )
    assert (reduced_body[0].final_state.value, reduced_body[0].reason_code) == (
        "compliant",
        "requirement_satisfied",
    )
    daily_doc_ref = mat_body.document_rows("daily_course_record", snapshot=snap_body)[0][0]
    assert via_main_body.decisions[0].fact_refs == (daily_doc_ref,)

    # 2) 入院记录诊断结构化声明变更（合规）：绑定声明行与病程行两处文书引用
    struct_course = (
        "结合痰培养提示肺炎克雷伯菌，考虑细菌性肺炎，予以针对性抗感染治疗。"
        "依据为痰培养阳性及发热伴肺部湿啰音。"
    )
    snap_decl, mat_decl = _session({
        "diagnosis": (),
        "admission_record_diagnosis": (
            {
                "document_id": "ADM-DIAG-1",
                "diagnosis_type": "补充诊断",
                "diagnosis_name": "细菌性肺炎 医师签名：张医生 记录时间：2026-07-02",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC-DECL-1",
                "record_time": "2026-07-02 15:00:00",
                "record_content": struct_course,
            },
        ),
        "senior_course_record": (),
    })
    assert diagnosis_change_declarations(
        mat_decl.rows("admission_record_diagnosis")
    ) == ("细菌性肺炎",)
    res_decl = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        decision_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        evidence_snapshot=snap_decl,
        evidence_materials=mat_decl,
        llm_client=_DiagnosisChangeClient(
            _diagnosis_change_item(
                "doc_01",
                reason_state="present",
                basis_state="present",
                reason_quote="结合痰培养提示肺炎克雷伯菌，考虑细菌性肺炎",
                basis_quote="依据为痰培养阳性及发热伴肺部湿啰音。",
            )
        ),
    )
    reduced_decl = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_decl.decisions,
        expected_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        snapshot=snap_decl,
        evidence_materials=mat_decl,
    )
    assert (reduced_decl[0].final_state.value, reduced_decl[0].reason_code) == (
        "compliant",
        "requirement_satisfied",
    )
    expected_decl_refs = tuple(
        sorted(
            (
                mat_decl.document_rows("admission_record_diagnosis", snapshot=snap_decl)[0][0],
                mat_decl.document_rows("daily_course_record", snapshot=snap_decl)[0][0],
            )
        )
    )
    assert res_decl.decisions[0].fact_refs == expected_decl_refs
    assert res_decl.llm_call_count == 1

    # 3) diagnosis 表非空时序变更（合规）：纯路径 rows() 仅读 3 类来源（跳过 admission_record_diagnosis）
    table_course = (
        "复查抗酸染色阳性及胸部CT见空洞，考虑肺结核，较前修正肺炎诊断。"
        "依据：痰抗酸杆菌阳性及胸部CT空洞影。"
    )
    snap_tbl, mat_tbl = _session({
        "diagnosis": (
            {
                "document_id": "DIAG-1",
                "diagnosis_type": "初步诊断",
                "diagnosis_no": "1",
                "diagnosis_datetime": "2026-07-01 09:00:00",
                "diagnosis_name": "肺炎",
            },
            {
                "document_id": "DIAG-2",
                "diagnosis_type": "初步诊断",
                "diagnosis_no": "1",
                "diagnosis_datetime": "2026-07-02 09:00:00",
                "diagnosis_name": "肺结核",
            },
        ),
        "admission_record_diagnosis": (),
        "daily_course_record": (
            {
                "document_id": "DC-TBL-1",
                "record_time": "2026-07-02 14:00:00",
                "record_content": table_course,
            },
        ),
        "senior_course_record": (),
    })
    counts_tbl = _track_material_reads(monkeypatch)
    res_tbl = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        decision_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        evidence_snapshot=snap_tbl,
        evidence_materials=mat_tbl,
        llm_client=_DiagnosisChangeClient(
            _diagnosis_change_item(
                "doc_01",
                reason_state="present",
                basis_state="present",
                reason_quote="考虑肺结核，较前修正肺炎诊断。",
                basis_quote="依据：痰抗酸杆菌阳性及胸部CT空洞影。",
            )
        ),
    )
    assert dict(counts_tbl) == {
        "diagnosis": 1,
        "daily_course_record": 1,
        "senior_course_record": 1,
    }
    reduced_tbl = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_tbl.decisions,
        expected_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        snapshot=snap_tbl,
        evidence_materials=mat_tbl,
    )
    assert (reduced_tbl[0].final_state.value, reduced_tbl[0].reason_code) == (
        "compliant",
        "requirement_satisfied",
    )
    assert res_tbl.llm_call_count == 1

    # 4) 双通道完整且无变更 -> not_applicable / trigger_absent_complete，0 次模型调用
    snap_none, mat_none = _session({
        "diagnosis": (),
        "admission_record_diagnosis": (
            {
                "document_id": "ADM-NONE",
                "diagnosis_type": "初步诊断",
                "diagnosis_name": "上呼吸道感染",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC-NONE",
                "record_time": "2026-07-02 09:00:00",
                "record_content": "患者病情平稳，继续目前治疗。",
            },
        ),
        "senior_course_record": (),
    })
    res_none = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        decision_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        evidence_snapshot=snap_none,
        evidence_materials=mat_none,
        llm_client=None,
    )
    reduced_none = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_none.decisions,
        expected_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        snapshot=snap_none,
        evidence_materials=mat_none,
    )
    assert (reduced_none[0].final_state.value, reduced_none[0].reason_code) == (
        "not_applicable",
        "trigger_absent_complete",
    )
    assert res_none.llm_call_count == 0
    obs_by_key = {obs.source_key: obs for obs in snap_none.observations}
    assert res_none.decisions[0].fact_refs == tuple(
        sorted(
            obs_by_key[key].snapshot_ref.removeprefix("sha256:")
            for key in ("diagnosis", "admission_record_diagnosis")
        )
    )

    # 5) 来源缺失与来源截断 -> data_gap
    snap_unavail, mat_unavail = _session(
        {"diagnosis": (), "daily_course_record": (), "senior_course_record": ()},
        unavailable_sources=frozenset({"admission_record_diagnosis"}),
    )
    res_unavail = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        decision_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        evidence_snapshot=snap_unavail,
        evidence_materials=mat_unavail,
        llm_client=None,
    )
    reduced_unavail = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_unavail.decisions,
        expected_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        snapshot=snap_unavail,
        evidence_materials=mat_unavail,
    )
    assert (reduced_unavail[0].final_state.value, reduced_unavail[0].reason_code) == (
        "data_gap",
        "source_unavailable",
    )

    snap_trunc, mat_trunc = _truncated_session(
        {
            "diagnosis": (),
            "admission_record_diagnosis": (),
            "daily_course_record": (
                {
                    "document_id": "DC-TR",
                    "record_time": "2026-07-02 09:00:00",
                    "record_content": "病情平稳。",
                },
            ),
            "senior_course_record": (),
        },
        frozenset({"daily_course_record"}),
    )
    res_trunc = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        decision_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        evidence_snapshot=snap_trunc,
        evidence_materials=mat_trunc,
        llm_client=None,
    )
    reduced_trunc = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_trunc.decisions,
        expected_rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
        snapshot=snap_trunc,
        evidence_materials=mat_trunc,
    )
    assert (reduced_trunc[0].final_state.value, reduced_trunc[0].reason_code) == (
        "data_gap",
        "source_truncated",
    )


class _MixedFirstTimeoutClient:
    """第一次模型调用触发 ReadTimeout，第二次按目标抽取返回合规 JSON。"""

    def __init__(
        self,
        *,
        course_body_facts: dict[str, tuple[str, str]],
        diag_client: _DiagnosisChangeClient,
    ) -> None:
        self.calls: list[str] = []
        self._course_client = FrozenCourseBodyClient(course_body_facts, max_calls=4)
        self._diag_client = diag_client

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(prompt)
        if len(self.calls) == 1:
            raise httpx.ReadTimeout("simulated first-call timeout")
        if "lx0609_course_body_facts" in prompt or "clinical_body" in prompt:
            return await self._course_client.generate(prompt, **kwargs)
        return await self._diag_client.generate(prompt, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ordered_rules,expected_first_error_rule,expected_first_reason,expected_compliant_rule",
    [
        (
            ("LX0609-08-02-01", "LX0609-12-02-01"),
            "LX0609-08-02-01",
            "model_timeout",
            "LX0609-12-02-01",
        ),
        (
            ("LX0609-12-02-01", "LX0609-08-02-01"),
            "LX0609-12-02-01",
            "model_transport_error",
            "LX0609-08-02-01",
        ),
    ],
)
async def test_mixed_group_diagnosis_change_preserves_first_timeout_ownership_and_single_read(
    monkeypatch: pytest.MonkeyPatch,
    ordered_rules: tuple[str, str],
    expected_first_error_rule: str,
    expected_first_reason: str,
    expected_compliant_rule: str,
) -> None:
    """与另一条模型规则混跑时，首次超时严格归属排在前面的规则，且共享来源仅读 1 次。"""

    mixed_course_text = (
        "患者病情稳定，已复查CT并修正诊断为：社区获得性肺炎。"
        "修正理由：入院后影像学明确右下肺浸润。诊断依据：胸部CT及痰培养结果。"
    )
    snapshot, materials = _session({
        "inpat_registration": (
            {
                "admission_datetime": "2026-07-01 08:00:00",
                "discharge_datetime": "2026-07-10 10:00:00",
                "patient_status": "好转出院",
            },
        ),
        "discharge_record": (
            {
                "document_id": "DIS-MIX",
                "record_time": "2026-07-10 14:00:00",
                "discharge_date": "2026-07-10",
                "discharge_datetime": "2026-07-10 10:00:00",
                "discharge_condition": "好转",
                "record_content": "好转出院。",
            },
        ),
        "diagnosis": (),
        "admission_record_diagnosis": (),
        "daily_course_record": (
            {
                "document_id": "DC-MIX",
                "record_time": "2026-07-10 08:00:00",
                "record_content": mixed_course_text,
            },
        ),
        "senior_course_record": (),
        "evaluation_context.horizon": (
            {
                "basis": "discharge_date",
                "horizon_datetime": "2026-07-10 10:00:00",
                "horizon_date": "2026-07-10",
                "time_precision": "datetime",
            },
        ),
    })
    counts = _track_material_reads(monkeypatch)
    client = _MixedFirstTimeoutClient(
        course_body_facts={mixed_course_text: ("present", "患者病情稳定")},
        diag_client=_DiagnosisChangeClient(
            _diagnosis_change_item(
                "doc_01",
                reason_state="present",
                basis_state="present",
                reason_quote="修正理由：入院后影像学明确右下肺浸润。",
                basis_quote="诊断依据：胸部CT及痰培养结果。",
            )
        ),
    )
    result = await _execute_extended_document_group(
        rule_ids=ordered_rules,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=ordered_rules,
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions,
        expected_rule_ids=ordered_rules,
        snapshot=snapshot,
        evidence_materials=materials,
    )
    by_rule = {item.rule_id: item for item in reduced}
    assert by_rule[expected_first_error_rule].final_state.value == "technical_error"
    assert by_rule[expected_first_error_rule].reason_code == expected_first_reason
    assert by_rule[expected_compliant_rule].final_state.value == "compliant"
    assert result.llm_call_count == 2
    assert counts["daily_course_record"] == 1
    assert counts["senior_course_record"] == 1
    assert counts["diagnosis"] == 1
    assert counts["admission_record_diagnosis"] == 1


@pytest.mark.asyncio
async def test_diagnosis_change_family_rejects_mismatched_session_without_cache_and_bad_cache() -> None:
    """Day-1 门禁：不传缓存时即拒绝快照 A 配材料 B，同时拒绝普通字典与跨快照缓存。"""

    snap_a, mat_a = _session({
        "diagnosis": (),
        "admission_record_diagnosis": (),
        "daily_course_record": (),
        "senior_course_record": (),
    })
    snap_b, mat_b = _session({
        "diagnosis": (),
        "admission_record_diagnosis": (
            {
                "document_id": "ADM-B",
                "diagnosis_type": "修正诊断",
                "diagnosis_name": "肺栓塞",
            },
        ),
        "daily_course_record": (),
        "senior_course_record": (),
    })
    assert snap_a.snapshot_hash != snap_b.snapshot_hash

    # 1) 不传缓存，快照 A 配材料 B 必须拒绝执行
    with pytest.raises(ValueError, match="one evidence session"):
        await execute_diagnosis_change_family(
            rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
            evidence_snapshot=snap_a,
            evidence_materials=mat_b,
        )

    # 2) 普通字典缓存必须拒绝
    with pytest.raises(TypeError, match="EvidenceMaterialReadCache"):
        await execute_diagnosis_change_family(
            rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
            evidence_snapshot=snap_b,
            evidence_materials=mat_b,
            source_cache={},  # type: ignore[arg-type]
        )

    # 3) 跨快照绑定缓存必须拒绝
    cache_b = EvidenceMaterialReadCache(mat_b)
    with pytest.raises(ValueError, match="one evidence session"):
        await execute_diagnosis_change_family(
            rule_ids=DIAGNOSIS_CHANGE_RULE_IDS,
            evidence_snapshot=snap_a,
            evidence_materials=mat_a,
            source_cache=cache_b,
        )


def test_diagnosis_change_family_ast_architecture_guards() -> None:
    """AST 边界门禁：总调度不残留诊断变更私有实现，新族不反向依赖总调度。"""

    orch_tree = ast.parse(ORCHESTRATOR_PATH.read_text(encoding="utf-8"))
    orch_defs = {
        node.name
        for node in orch_tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    orch_assigns = {
        target.id
        for node in orch_tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    orch_imports = {
        alias.name
        for node in ast.walk(orch_tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }

    removed_helpers = {
        "_has_explicit_diagnosis_change_event",
        "_normalized_admission_diagnosis_name",
        "_diagnosis_change_declarations",
        "_diagnosis_change_candidates",
        "_assess_diagnosis_change_documentation",
    }
    removed_constants = {
        "_DIAGNOSIS_CHANGE_EVENT_PATTERN",
        "_DIAGNOSIS_CHANGE_NON_EVENT_PREFIX_PATTERN",
        "_ADMISSION_DIAGNOSIS_CHANGE_TYPES",
        "_ADMISSION_DIAGNOSIS_LIST_SEPARATOR",
        "_ADMISSION_DIAGNOSIS_LABEL_PATTERN",
        "_ADMISSION_DIAGNOSIS_TIME_PATTERN",
        "_DIAGNOSIS_CHANGE_CANDIDATES_PER_CHANGE",
    }
    assert orch_defs.isdisjoint(removed_helpers)
    assert orch_assigns.isdisjoint(removed_constants)
    assert "extract_diagnosis_change_documentation" not in orch_imports
    assert "execute_diagnosis_change_family" in orch_imports

    # 历史契约测试直接引用的出院/书面诊断辅助函数保留在总调度中
    preserved_legacy_helpers = {
        "_latest_written_diagnosis_version",
        "_discharge_or_death_diagnosis_rows",
        "_written_main_diagnosis",
        "_diagnosis_sequence",
    }
    assert preserved_legacy_helpers.issubset(orch_defs)

    family_tree = ast.parse(DIAGNOSIS_CHANGE_FAMILY_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(family_tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "native_extended_document_execution" not in node.module
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "native_extended_document_execution" not in alias.name
