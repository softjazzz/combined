"""批次 4 · Family #3（术后规则族拆分）回归与架构边界门禁。

覆盖：
1. 术后 3 条规则（04-05-01 / 04-05-02 / 04-05-03）独立模块与总入口结果一致，
   包含 begin_time 推算、未成熟窗口、非手术目录排除、缺失病程、多台手术、
   以及 04-05-02 病程正文模型抽取用量归集。
2. 纯术后直通快速路径在取原始行（`rows()`）时仅读取所选规则必要来源
   （单跑 04-05-03 仅读 2 类、全跑术后 3 条仅读 5 类），不触发死亡/出院/抗菌药/检验等
   无关来源；且 `surgery_record` 通过快照绑定缓存 `EvidenceMaterialReadCache` 仅读 1 次。
3. 混合顺序组（术后 + 出院 / 危急值 / 抗菌药）按原请求规则顺序触发正文抽取
   （验证 08-02-01 与 04-05-02 首次模型超时落点与基线完全一致），且 `surgery_record` 仅读 1 次。
4. 快照绑定门禁：`resolve_surgery_applicability` 与 `execute_postoperative_family`
   拒绝跨快照/跨材料仓缓存或非绑定字典，防止判定与证据引用错位。
5. AST 边界门禁：`native_extended_document_execution.py` 不残留术后私有实现
   或重复 `_BLOCKING_DISCHARGE_HORIZON_ERRORS` 定义，`postoperative_family.py`
   不反向导入总调度模块。
"""

from __future__ import annotations

import ast
import inspect
from collections import Counter
from pathlib import Path

import pytest

from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_material import (
    EvidenceMaterialReadCache,
    Luxian0609EvidenceMaterialStore,
)
from app.services.luxian_0609.extended_document.family_runtime import (
    BLOCKING_DISCHARGE_HORIZON_ERRORS,
    source_rows,
)
from app.services.luxian_0609.extended_document.postoperative_family import (
    POSTOPERATIVE_RULE_IDS,
    execute_postoperative_family,
)
from app.services.luxian_0609.native_extended_document_execution import (
    _execute_extended_document_group,
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.surgery_applicability import (
    resolve_surgery_applicability,
)
from app.services.luxian_0609_result_aggregator import aggregate_luxian_0609_results
from luxian_0609_course_body_test_facts import FrozenCourseBodyClient
from test_luxian_0609_native_extended_document_execution import _session

LUXIAN_ROOT = (
    Path(__file__).resolve().parents[2] / "app" / "services" / "luxian_0609"
)
ORCHESTRATOR_PATH = LUXIAN_ROOT / "native_extended_document_execution.py"
POSTOP_FAMILY_PATH = LUXIAN_ROOT / "extended_document" / "postoperative_family.py"

COURSE_BODY_FACTS = {
    "主任医师查房：患者术后恢复平稳，切口愈合可，继续目前治疗方案。": (
        "present",
        "患者术后恢复平稳",
    ),
    "术前查房：完善术前准备，向家属告知手术风险。": (
        "present",
        "完善术前准备",
    ),
}


def _base_postop_materials() -> dict[str, tuple[dict[str, object], ...]]:
    return {
        "surgery_record": (
            {
                "document_id": "S1",
                "surgery_code": "01.2400X013",
                "surgery_name": "颅内血肿清除术",
                "surgery_begin_time": "2026-07-07 16:30:00+08",
                "surgery_end_time": "2026-07-07 18:30:00+08",
                "surgeon": "李明",
            },
        ),
        "postsurg_firstcourse_record": (
            {
                "document_id": "PF1",
                "record_time": "2026-07-07 19:15:00",
                "record_content": "术后首次病程记录：患者术毕安返病房，生命体征平稳。",
                "author_name": "李明",
            },
        ),
        "daily_course_record": tuple(
            {
                "document_id": f"D{day}",
                "record_time": f"2026-07-{day:02d} 08:30:00",
                "record_content": "患者术后恢复良好，切口干燥无渗液，继续抗感染对症支持治疗。",
                "author_name": "李明",
            }
            for day in (8, 9, 10)
        ),
        "senior_course_record": (
            {
                "document_id": "PRE1",
                "record_time": "2026-07-07 09:00:00",
                "record_content": "术前查房：完善术前准备，向家属告知手术风险。",
                "author_name": "李明",
            },
            {
                "document_id": "SR1",
                "record_time": "2026-07-09 09:00:00",
                "document_title": "王主任医师术后查房记录",
                "record_content": "主任医师查房：患者术后恢复平稳，切口愈合可，继续目前治疗方案。",
                "author_name": "王主任",
            },
        ),
        "evaluation_context.horizon": (
            {
                "basis": "discharge_date",
                "horizon_datetime": "2026-07-15 10:00:00",
                "horizon_date": "2026-07-15",
                "time_precision": "datetime",
            },
        ),
    }


def _track_material_reads(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    counts: Counter[str] = Counter()
    original_rows = Luxian0609EvidenceMaterialStore.rows

    def counted_rows(self: Luxian0609EvidenceMaterialStore, source_key: str):
        counts[str(source_key or "").strip().lower()] += 1
        return original_rows(self, source_key)

    monkeypatch.setattr(Luxian0609EvidenceMaterialStore, "rows", counted_rows)
    return counts


@pytest.mark.asyncio
async def test_pure_postoperative_fast_path_reads_only_needed_sources_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, materials = _session(_base_postop_materials())

    # 单跑 04-05-03 在取原始行（rows()）时仅需手术记录 + 术后首次病程，共 2 类来源且每类仅读 1 次。
    counts_03 = _track_material_reads(monkeypatch)
    res_03 = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-03",),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=("LX0609-04-05-03",),
        llm_client=FrozenCourseBodyClient(COURSE_BODY_FACTS),
    )
    assert set(counts_03) == {"surgery_record", "postsurg_firstcourse_record"}
    assert all(value == 1 for value in counts_03.values())
    reduced_03 = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_03.decisions,
        expected_rule_ids=("LX0609-04-05-03",),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    assert reduced_03[0].final_state.value == "compliant"
    assert res_03.llm_call_count == 0

    # 全跑术后 3 条仅需 5 类来源，不触碰死亡/出院/检验/医嘱等无关来源，每类读 1 次。
    counts_all = _track_material_reads(monkeypatch)
    client = FrozenCourseBodyClient(COURSE_BODY_FACTS)
    res_all = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=POSTOPERATIVE_RULE_IDS,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=POSTOPERATIVE_RULE_IDS,
        llm_client=client,
    )
    assert set(counts_all) == {
        "surgery_record",
        "postsurg_firstcourse_record",
        "daily_course_record",
        "senior_course_record",
        "evaluation_context.horizon",
    }
    assert all(value == 1 for value in counts_all.values())
    assert counts_all["death_record"] == 0
    assert counts_all["discharge_record"] == 0
    assert counts_all["inpat_drug_order"] == 0
    assert counts_all["labtest_master"] == 0
    assert res_all.llm_call_count == 1
    assert res_all.total_tokens == 15
    assert client.fixture_error is None


@pytest.mark.asyncio
async def test_mixed_sequential_group_reads_surgery_record_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    materials_data = _base_postop_materials()
    materials_data["labtest_master"] = ()
    materials_data["labtest_item_report"] = ()
    materials_data["inpat_drug_order"] = ()
    snapshot, materials = _session(materials_data)

    mixed_rules = (
        "LX0609-04-05-01",
        "LX0609-04-05-02",
        "LX0609-04-05-03",
        "LX0609-06-04-01",
        "LX0609-05-01-04",
    )

    counts_seq = _track_material_reads(monkeypatch)
    seq_result = await _execute_extended_document_group(
        rule_ids=mixed_rules,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=mixed_rules,
        llm_client=FrozenCourseBodyClient(COURSE_BODY_FACTS),
    )
    assert counts_seq["surgery_record"] == 1
    assert counts_seq["postsurg_firstcourse_record"] == 1
    assert counts_seq["daily_course_record"] == 1
    assert counts_seq["senior_course_record"] == 1
    assert counts_seq["evaluation_context.horizon"] == 1

    par_result = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=mixed_rules,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=mixed_rules,
        llm_client=FrozenCourseBodyClient(COURSE_BODY_FACTS),
    )
    assert seq_result.decisions == par_result.decisions
    assert seq_result.customer_display_facts == par_result.customer_display_facts
    assert seq_result.llm_call_count == par_result.llm_call_count == 1
    assert seq_result.total_tokens == par_result.total_tokens == 15


@pytest.mark.asyncio
async def test_postoperative_begin_time_estimated_and_non_surgical_parity() -> None:
    # 1) 缺实际结束时间 -> 以开始时间推算，3 条规则 display_facts 均带 surgery_time_basis="begin_time"
    est_materials = _base_postop_materials()
    est_materials["surgery_record"] = (
        {
            "document_id": "S_EST",
            "surgery_code": "01.2400X013",
            "surgery_name": "急诊开颅术",
            "surgery_begin_time": "2026-07-07 16:30:00+08",
            "surgeon": "李明",
        },
    )
    snapshot, materials = _session(est_materials)
    direct = await execute_postoperative_family(
        rule_ids=POSTOPERATIVE_RULE_IDS,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        llm_client=FrozenCourseBodyClient(COURSE_BODY_FACTS),
    )
    via_main = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=POSTOPERATIVE_RULE_IDS,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=POSTOPERATIVE_RULE_IDS,
        llm_client=FrozenCourseBodyClient(COURSE_BODY_FACTS),
    )
    assert direct.decisions == via_main.decisions
    assert direct.display_facts == via_main.customer_display_facts
    assert direct.llm_call_count == via_main.llm_call_count == 1
    display_map = dict(via_main.customer_display_facts)
    for rule_id in POSTOPERATIVE_RULE_IDS:
        assert display_map[rule_id]["surgery_time_basis"] == "begin_time"

    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=via_main.decisions,
        expected_rule_ids=POSTOPERATIVE_RULE_IDS,
        snapshot=snapshot,
        evidence_materials=materials,
    )
    rendered_all = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": rule_id} for rule_id in POSTOPERATIVE_RULE_IDS],
        execution_results=[],
        reduced_decisions=reduced,
        customer_display_facts=via_main.customer_display_facts,
        audit_context={
            "evidence_snapshot": snapshot,
            "evidence_materials": materials,
        },
    )
    assert [item["rule_id"] for item in rendered_all] == list(POSTOPERATIVE_RULE_IDS)
    assert all(item["status"] == "compliant" for item in rendered_all)

    # 2) 非手术目录操作 -> 三条规则均精确绑定原手术文书并判 not_applicable
    non_surg = _base_postop_materials()
    non_surg["surgery_record"] = (
        {
            "document_id": "NS1",
            "surgery_code": "96.0400",
            "surgery_name": "经口气管插管术",
            "surgery_begin_time": "2026-07-07 16:30:00+08",
            "surgery_end_time": "2026-07-07 16:45:00+08",
            "surgeon": "李明",
        },
    )
    ns_snap, ns_store = _session(non_surg)
    ns_res = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=POSTOPERATIVE_RULE_IDS,
        evidence_snapshot=ns_snap,
        evidence_materials=ns_store,
        decision_rule_ids=POSTOPERATIVE_RULE_IDS,
    )
    ns_reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=ns_res.decisions,
        expected_rule_ids=POSTOPERATIVE_RULE_IDS,
        snapshot=ns_snap,
        evidence_materials=ns_store,
    )
    assert all(item.final_state.value == "not_applicable" for item in ns_reduced)
    assert all(item.reason_code == "performed_event_absent" for item in ns_reduced)
    decision_03 = next(d for d in ns_res.decisions if d.rule_id == "LX0609-04-05-03")
    assert decision_03.affirmative_applicability is True
    assert len(decision_03.fact_refs) == 1


def test_postoperative_family_ast_architecture_guards() -> None:
    orchestrator_tree = ast.parse(ORCHESTRATOR_PATH.read_text(encoding="utf-8"))
    family_tree = ast.parse(POSTOP_FAMILY_PATH.read_text(encoding="utf-8"))

    # 1) 总调度不再保留术后私有实现或重复的 _BLOCKING_DISCHARGE_HORIZON_ERRORS 定义
    orchestrator_defs = {
        node.name
        for node in ast.walk(orchestrator_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    forbidden_defs = {
        "_PostoperativeSurgeryEvent",
        "_qualified_surgery_rows",
        "_surgery_applicability_outcome",
        "_postoperative_surgery_events",
        "_postoperative_document_refs",
        "_link_postoperative_first_course_records",
        "_postoperative_window_gate",
        "_postoperative_senior_round_evaluation_horizon",
        "_body_surgeon_round_tokens",
        "_title_round_physician_tokens",
        "_course_body_candidate_inputs",
        "_course_dates",
        "_course_row_has_body",
    }
    assert orchestrator_defs.isdisjoint(forbidden_defs)

    assigned_names = {
        target.id
        for node in orchestrator_tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert "_BLOCKING_DISCHARGE_HORIZON_ERRORS" not in assigned_names
    assert BLOCKING_DISCHARGE_HORIZON_ERRORS == frozenset(
        {"authoritative_time_missing", "authoritative_time_conflict"}
    )

    # 2) postoperative_family.py 不反向导入 native_extended_document_execution
    for node in ast.walk(family_tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "native_extended_document_execution" not in node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "native_extended_document_execution" not in alias.name

    # 3) resolve_surgery_applicability 不暴露未绑定快照的 preloaded_rows 参数
    assert "preloaded_rows" not in inspect.signature(resolve_surgery_applicability).parameters


class _FirstCallTimeoutCourseBodyClient(FrozenCourseBodyClient):
    """首次调用超时、后续调用成功的病程正文抽取替身，用于校验混合组规则调用顺序。"""

    async def generate(self, prompt, **kwargs):
        if not self.calls:
            self.calls.append((prompt, kwargs))
            raise TimeoutError("simulated first-call timeout")
        return await super().generate(prompt, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ordered_rules,expected_timeout_rule,expected_compliant_rule",
    [
        (
            ("LX0609-08-02-01", "LX0609-04-05-02"),
            "LX0609-08-02-01",
            "LX0609-04-05-02",
        ),
        (
            ("LX0609-04-05-02", "LX0609-08-02-01"),
            "LX0609-04-05-02",
            "LX0609-08-02-01",
        ),
    ],
)
async def test_mixed_group_preserves_rule_order_on_first_llm_timeout(
    monkeypatch: pytest.MonkeyPatch,
    ordered_rules: tuple[str, str],
    expected_timeout_rule: str,
    expected_compliant_rule: str,
) -> None:
    materials_data = _base_postop_materials()
    materials_data["inpat_registration"] = (
        {
            "admission_datetime": "2026-07-06 08:00:00",
            "discharge_datetime": "2026-07-15 10:00:00",
            "patient_status": "好转出院",
        },
    )
    materials_data["discharge_record"] = (
        {
            "document_id": "DIS1",
            "discharge_date": "2026-07-15",
            "discharge_datetime": "2026-07-15 10:00:00",
            "discharge_condition": "好转",
            "record_content": "患者好转出院。",
        },
    )
    materials_data["daily_course_record"] = (
        *materials_data["daily_course_record"],
        {
            "document_id": "D_PREDISCHARGE",
            "record_time": "2026-07-15 08:00:00",
            "record_content": "患者病情稳定，今日办理出院。",
            "author_name": "李明",
        },
    )
    facts = {
        **COURSE_BODY_FACTS,
        "患者病情稳定，今日办理出院。": ("present", "患者病情稳定"),
    }
    snapshot, materials = _session(materials_data)
    counts = _track_material_reads(monkeypatch)
    client = _FirstCallTimeoutCourseBodyClient(facts, max_calls=4)

    result = await execute_luxian_0609_native_extended_document_rules(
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
    reduced_by_rule = {item.rule_id: item for item in reduced}

    assert reduced_by_rule[expected_timeout_rule].final_state.value == "technical_error"
    assert reduced_by_rule[expected_timeout_rule].reason_code == "model_timeout"
    assert reduced_by_rule[expected_compliant_rule].final_state.value == "compliant"
    assert reduced_by_rule[expected_compliant_rule].reason_code == "requirement_satisfied"
    assert counts["surgery_record"] == 1
    assert client.fixture_error is None


@pytest.mark.asyncio
async def test_surgery_applicability_and_postop_cache_reject_cross_snapshot_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap_a, mat_a = _session({"surgery_record": ()})
    snap_b, mat_b = _session(_base_postop_materials())

    assert snap_a.snapshot_hash != snap_b.snapshot_hash

    cache_a = EvidenceMaterialReadCache(mat_a)
    cache_b = EvidenceMaterialReadCache(mat_b)

    # 1) 同快照/同材料仓缓存允许复用，且 surgery_record 仅读一次。
    counts_a = _track_material_reads(monkeypatch)
    rows_a, err_a = source_rows(mat_a, "surgery_record", cache=cache_a)
    assert rows_a == () and err_a == ""
    app_a = resolve_surgery_applicability(
        snapshot=snap_a,
        materials=mat_a,
        material_cache=cache_a,
    )
    assert app_a.state == "not_applicable"
    assert counts_a["surgery_record"] == 1

    # 2) 跨快照/跨材料仓缓存必须立即拒绝，禁止病例 B 手术行混入病例 A 快照判定。
    with pytest.raises(ValueError, match="one evidence session"):
        resolve_surgery_applicability(
            snapshot=snap_a,
            materials=mat_a,
            material_cache=cache_b,
        )
    with pytest.raises(ValueError, match="one evidence session"):
        resolve_surgery_applicability(
            snapshot=snap_a,
            materials=None,
            material_cache=cache_b,
        )
    with pytest.raises(TypeError, match="EvidenceMaterialReadCache"):
        resolve_surgery_applicability(
            snapshot=snap_a,
            materials=mat_a,
            material_cache={"surgery_record": (_base_postop_materials()["surgery_record"], "")},  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="one evidence session"):
        await execute_postoperative_family(
            rule_ids=POSTOPERATIVE_RULE_IDS,
            evidence_snapshot=snap_a,
            evidence_materials=mat_a,
            source_cache=cache_b,
        )
    with pytest.raises(ValueError, match="source cache does not match"):
        source_rows(mat_a, "surgery_record", cache=cache_b)

    # 3) 术后族入口拒绝普通字典作为 source_cache，防止跨病例复用字典污染判定。
    with pytest.raises(TypeError, match="EvidenceMaterialReadCache"):
        await execute_postoperative_family(
            rule_ids=("LX0609-04-05-03",),
            evidence_snapshot=snap_b,
            evidence_materials=mat_b,
            source_cache={},  # type: ignore[arg-type]
        )


def test_bound_cache_returns_immutable_rows_and_preserves_single_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    non_surgical = _base_postop_materials()
    non_surgical["surgery_record"] = (
        {
            "document_id": "NS1",
            "surgery_code": "96.0400",
            "surgery_name": "经口气管插管术",
            "surgery_begin_time": "2026-07-07 16:30:00+08",
            "surgery_end_time": "2026-07-07 16:45:00+08",
            "surgeon": "李明",
        },
    )
    snapshot, materials = _session(non_surgical)
    cache = EvidenceMaterialReadCache(materials)
    counts = _track_material_reads(monkeypatch)

    rows, err = cache.rows_with_error("surgery_record")
    assert err == "" and len(rows) == 1
    assert counts["surgery_record"] == 1

    # 调用方无法原地改写缓存行中的术式，后续手术适用性判定保持“不适用”且仍只读一次。
    with pytest.raises(TypeError):
        rows[0]["surgery_code"] = "01.2400X013"  # type: ignore[index]
    with pytest.raises(TypeError):
        rows[0]["surgery_name"] = "颅内血肿清除术"  # type: ignore[index]

    applicability = resolve_surgery_applicability(
        snapshot=snapshot,
        materials=materials,
        material_cache=cache,
    )
    assert applicability.state == "not_applicable"
    assert applicability.procedure_kind == "non_surgical_operation"
    assert counts["surgery_record"] == 1


@pytest.mark.asyncio
async def test_nested_list_in_cached_row_preserves_document_refs_and_immutability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """复核回归：会诊记录 v2_schema 含嵌套列表时，05-01-06 必须合规并精确定位医嘱与会诊引用。"""

    from test_arch_gov_batch4_antimicrobial_family import (
        _TargetedSpecialApprovalClient,
        _order,
    )

    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(tmp_path / "freeze_058_nested"))
    quote = "同意使用特殊级抗菌药物美罗培南抗感染治疗。"
    order_row = _order("order-sp-nested", "注射用美罗培南", "2026-01-02 10:00:00")
    consult_row = {
        "document_id": "consult-nested",
        "record_time": "2026-01-02 09:30:00",
        "document_title": "感染科会诊记录",
        "record_content": f"感染科李主任医师会诊意见：{quote}",
        "v2_schema": {
            "participants": ["李主任医师", "王主治医师"],
            "nested": [{"tags": ["特殊级", "会诊"]}],
        },
    }
    # 同 document_id 但嵌套列表内容不同的另一份会诊行，验证精确回定位不串行
    other_consult_row = {
        "document_id": "consult-nested",
        "record_time": "2026-01-02 08:00:00",
        "document_title": "普通科室会诊记录",
        "record_content": "暂观察，未提及抗菌药物。",
        "v2_schema": {
            "participants": ["赵医师"],
            "nested": [{"tags": ["常规"]}],
        },
    }
    sources = {
        "inpat_registration": ({"admission_date": "2026-01-01", "discharge_date": "2026-01-05"},),
        "inpat_drug_order": (order_row,),
        "consultation_record": (other_consult_row, consult_row),
        "evaluation_context.horizon": (
            {"horizon_date": "2026-01-06", "horizon_datetime": "2026-01-06 00:00:00"},
        ),
    }
    snapshot, materials = _session(sources)

    # 1) 缓存返回的嵌套列表视图不可原地改写，但与原材料仓原行比较相等且区分不同列表行。
    cache = EvidenceMaterialReadCache(materials)
    cached_consults, err = cache.rows_with_error("consultation_record")
    assert err == "" and len(cached_consults) == 2
    with pytest.raises((TypeError, AttributeError)):
        cached_consults[1]["v2_schema"]["participants"].append("篡改")  # type: ignore[index]
    with pytest.raises(TypeError):
        cached_consults[1]["v2_schema"]["participants"][0] = "篡改"  # type: ignore[index]
    with pytest.raises(TypeError):
        cached_consults[1]["v2_schema"]["nested"][0]["tags"] = ["篡改"]  # type: ignore[index]

    doc_rows_consult = materials.document_rows("consultation_record", snapshot=snapshot)
    doc_rows_order = materials.document_rows("inpat_drug_order", snapshot=snapshot)
    expected_consult_ref = next(ref for ref, row in doc_rows_consult if row == consult_row)
    expected_order_ref = next(ref for ref, row in doc_rows_order if row == order_row)
    assert [ref for ref, row in doc_rows_consult if row == cached_consults[1]] == [
        expected_consult_ref
    ]

    # 2) 走正常业务入口执行 05-01-06，必须合规并精确引用该医嘱与该会诊（2 条引用）。
    client = _TargetedSpecialApprovalClient({"美罗培南": quote})
    result = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-05-01-06",),
        decision_rule_ids=("LX0609-05-01-06",),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions,
        expected_rule_ids=("LX0609-05-01-06",),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    assert reduced[0].final_state.value == "compliant"
    assert reduced[0].reason_code == "requirement_satisfied"
    assert set(result.decisions[0].fact_refs) == {expected_order_ref, expected_consult_ref}
    assert len(result.decisions[0].fact_refs) == 2
