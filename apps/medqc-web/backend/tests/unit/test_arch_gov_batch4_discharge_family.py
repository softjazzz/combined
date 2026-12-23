"""批次 4 · Family #4（出院规则族拆分）回归与架构边界门禁。

覆盖：
1. 出院 6 条规则（08-01-01/02/03/05、08-02-01/02）独立模块与总入口完全一致，
   包含 08-01-03 提前返回“口径待定”、死亡排他、死亡/存活冲突、空壳出院降级、
   08-01-02 处方与带药一致性、08-02-01/02 病程正文与同意出院模型抽取用量归集。
2. 纯出院直通快速路径在取原始行（`rows()`）时仅读所选出院规则必要来源：
   - 单跑 08-01-03：0 次 `rows()` 读取；
   - 单跑 08-01-01：仅读 4 类来源（登记/死亡/出院/评价终点），不触碰手术/检验/抗菌药等；
   - 单跑 08-01-02：`discharge_record`、`inpat_prescription`、`inpat_prescription_item` 各仅读 1 次
     （消除既有 2-3 次重复读取），同时保留重复出院行的精确引用区分。
3. 混合顺序组按原请求规则顺序原位调用出院族，验证 `08-02-01 + 04-05-02` 双向首次超时落点一致，
   且出院/登记/病程来源均仅读 1 次。
4. 缓存边界门禁：`execute_discharge_family` 仅接受 `EvidenceMaterialReadCache | None`，
   拒绝普通字典、跨快照/跨材料仓缓存。
5. AST 架构门禁：`native_extended_document_execution.py` 不残留出院私有 helper，
   `discharge_family.py` 不反向导入 `native_extended_document_execution`。
"""

from __future__ import annotations

import ast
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
from app.services.luxian_0609.extended_document.discharge_family import (
    DISCHARGE_PENDING_DEFINITION_RULE_IDS,
    DISCHARGE_RULE_IDS,
    execute_discharge_family,
)
from app.services.luxian_0609.native_extended_document_execution import (
    _execute_extended_document_group,
    execute_luxian_0609_native_extended_document_rules,
)
from luxian_0609_course_body_test_facts import FrozenCourseBodyClient
from test_luxian_0609_native_extended_document_execution import _session

LUXIAN_ROOT = (
    Path(__file__).resolve().parents[2] / "app" / "services" / "luxian_0609"
)
ORCHESTRATOR_PATH = LUXIAN_ROOT / "native_extended_document_execution.py"
DISCHARGE_FAMILY_PATH = LUXIAN_ROOT / "extended_document" / "discharge_family.py"

COURSE_BODY_FACTS = {
    "患者病情稳定，已请示上级医师，并已签署自动出院书，要求自动出院。": (
        "present",
        "患者病情稳定",
    ),
    "主任医师查房：患者术后恢复平稳，切口愈合可，继续目前治疗方案。": (
        "present",
        "患者术后恢复平稳",
    ),
}


def _base_discharge_materials() -> dict[str, tuple[dict[str, object], ...]]:
    return {
        "inpat_registration": (
            {
                "admission_datetime": "2026-07-01 08:00:00",
                "discharge_datetime": "2026-07-10 10:00:00",
                "patient_status": "好转出院",
            },
        ),
        "discharge_record": (
            {
                "document_id": "DIS1",
                "record_time": "2026-07-10 14:00:00",
                "discharge_date": "2026-07-10",
                "discharge_datetime": "2026-07-10 10:00:00",
                "discharge_condition": "好转",
                "record_content": "入院后予抗感染及对症支持治疗，复查炎症指标好转，准予出院。",
                "treatment_course": "入院后抗感染治疗有效，病情好转。",
                "discharge_order": "药品名称：阿莫西林胶囊；用药剂量：0.5g；给药途径：口服；用药时间：每日3次共7天。",
            },
        ),
        "inpat_prescription": (
            {
                "prescription_id": "P1",
                "order_type": "出院带药",
                "order_status": "完成",
                "is_deleted": "0",
            },
        ),
        "inpat_prescription_item": (
            {
                "prescription_id": "P1",
                "prescription_item_id": "PI1",
                "generic_name": "阿莫西林胶囊",
                "drug_apply_method": "口服",
                "is_deleted": "0",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "D1",
                "record_time": "2026-07-10 08:00:00",
                "record_content": "患者病情稳定，已请示上级医师，并已签署自动出院书，要求自动出院。",
                "author_name": "张医生",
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
async def test_pure_discharge_fast_path_minimal_rows_and_single_prescription_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, materials = _session(_base_discharge_materials())

    # 1) 单跑 08-01-03 提前返回“口径待定”，0 次 rows() 读取、0 次模型调用。
    counts_03 = _track_material_reads(monkeypatch)
    res_03 = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-08-01-03",),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=("LX0609-08-01-03",),
    )
    assert dict(counts_03) == {}
    assert res_03.decisions == ()
    assert [item["rule_id"] for item in res_03.results] == ["LX0609-08-01-03"]
    assert res_03.llm_call_count == 0

    # 2) 单跑 08-01-01 取原始行（rows()）仅读 4 类来源且各读 1 次。
    counts_01 = _track_material_reads(monkeypatch)
    res_01 = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-08-01-01",),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=("LX0609-08-01-01",),
    )
    assert set(counts_01) == {
        "inpat_registration",
        "death_record",
        "discharge_record",
        "evaluation_context.horizon",
    }
    assert all(value == 1 for value in counts_01.values())
    assert counts_01["surgery_record"] == 0
    assert counts_01["labtest_master"] == 0
    assert counts_01["inpat_drug_order"] == 0
    assert res_01.decisions[0].reason_code == "requirement_within_threshold"

    # 3) 单跑 08-01-02：discharge_record / inpat_prescription / inpat_prescription_item 各仅读 1 次。
    counts_02 = _track_material_reads(monkeypatch)
    res_02 = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-08-01-02",),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=("LX0609-08-01-02",),
    )
    assert counts_02["discharge_record"] == 1
    assert counts_02["inpat_prescription"] == 1
    assert counts_02["inpat_prescription_item"] == 1
    assert counts_02["daily_course_record"] == 0
    assert counts_02["surgery_record"] == 0
    reduced_02 = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=res_02.decisions,
        expected_rule_ids=("LX0609-08-01-02",),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    assert reduced_02[0].final_state.value == "compliant"


@pytest.mark.asyncio
async def test_discharge_family_direct_matches_main_entry_and_duplicate_rows_preserve_ref() -> None:
    # 两份内容完全一致的重复出院记录，验证 document_refs_for_indexes 按行对象区分 occurrence
    base = _base_discharge_materials()
    dup_row = dict(base["discharge_record"][0])
    base["discharge_record"] = (dup_row, dict(dup_row))
    snapshot, materials = _session(base)

    rules = (
        "LX0609-08-01-01",
        "LX0609-08-01-02",
        "LX0609-08-01-03",
        "LX0609-08-02-01",
        "LX0609-08-02-02",
    )
    class _DischargeFamilyRoutedClient:
        def __init__(self) -> None:
            self._course = FrozenCourseBodyClient(COURSE_BODY_FACTS)

        async def generate(self, prompt: str, **kwargs):
            if "出院的医学语义事实" in prompt or "出院的意见事实" in prompt:
                import json

                payload = {
                    "schema_version": "lx0609_discharge_approval_passages_v1",
                    "items": [
                        {
                            "local_doc_id": "doc_01",
                            "discharge_context": "automatic",
                            "opinion": "automatic_discharge",
                            "role": "senior",
                            "passage_id": "doc_01:1",
                            "conflicting_passage_id": "",
                            "automatic_discharge_evidence": {
                                "senior_consulted_passage_id": "doc_01:1",
                                "risk_informed_or_dissuaded_passage_id": "doc_01:1",
                                "form_signed_passage_id": "doc_01:1",
                            },
                            "automatic_discharge_event_id": "auto_event_1",
                            "automatic_discharge_event_status": "active",
                        }
                    ],
                }
                return {
                    "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            return await self._course.generate(prompt, **kwargs)

    via_main = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=rules,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=rules,
        llm_client=_DischargeFamilyRoutedClient(),
    )
    direct = await execute_discharge_family(
        rule_ids=rules,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        llm_client=_DischargeFamilyRoutedClient(),
    )
    assert direct.decisions == via_main.decisions
    assert direct.display_facts == via_main.customer_display_facts
    assert direct.pending_results == via_main.results
    assert direct.llm_call_count == via_main.llm_call_count == 2
    assert direct.total_tokens == via_main.total_tokens == 30

    # 08-01-02 精确选中两条重复行各自独立的 document_ref（不因内容相同而失配）
    dec_02 = next(d for d in direct.decisions if d.rule_id == "LX0609-08-01-02")
    doc_refs = {ref for ref, _ in materials.document_rows("discharge_record", snapshot=snapshot)}
    assert len(doc_refs) == 2
    assert doc_refs.issubset(set(dec_02.fact_refs))


class _FirstCallTimeoutCourseBodyClient(FrozenCourseBodyClient):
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
async def test_mixed_group_discharge_preserves_rule_order_and_single_read(
    monkeypatch: pytest.MonkeyPatch,
    ordered_rules: tuple[str, str],
    expected_timeout_rule: str,
    expected_compliant_rule: str,
) -> None:
    materials_data = _base_discharge_materials()
    materials_data["surgery_record"] = (
        {
            "document_id": "S1",
            "surgery_code": "01.2400X013",
            "surgery_name": "颅内血肿清除术",
            "surgery_begin_time": "2026-07-02 16:30:00+08",
            "surgery_end_time": "2026-07-02 18:30:00+08",
            "surgeon": "李明",
        },
    )
    materials_data["senior_course_record"] = (
        {
            "document_id": "SR1",
            "record_time": "2026-07-04 09:00:00",
            "document_title": "王主任医师术后查房记录",
            "record_content": "主任医师查房：患者术后恢复平稳，切口愈合可，继续目前治疗方案。",
            "author_name": "王主任",
        },
    )
    snapshot, materials = _session(materials_data)
    counts = _track_material_reads(monkeypatch)
    client = _FirstCallTimeoutCourseBodyClient(COURSE_BODY_FACTS, max_calls=4)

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
    assert by_rule[expected_timeout_rule].final_state.value == "technical_error"
    assert by_rule[expected_timeout_rule].reason_code == "model_timeout"
    assert by_rule[expected_compliant_rule].final_state.value == "compliant"
    assert counts["discharge_record"] == 1
    assert counts["inpat_registration"] == 1
    assert counts["surgery_record"] == 1
    assert counts["daily_course_record"] == 1
    assert counts["senior_course_record"] == 1
    assert client.fixture_error is None


@pytest.mark.asyncio
async def test_discharge_family_cache_rejects_plain_dict_and_cross_snapshot() -> None:
    snap_a, mat_a = _session(
        {
            "discharge_record": (
                {
                    "document_id": "SHELL_A",
                    "record_time": "2026-07-10 14:00:00",
                    "record_content": "",
                    "treatment_course": "",
                    "discharge_order": "出院医嘱：",
                },
            ),
        }
    )
    snap_b, mat_b = _session(
        {
            **_base_discharge_materials(),
            "death_record": (
                {
                    "document_id": "DEATH_B",
                    "death_datetime": "2026-07-05 14:00:00",
                    "record_time": "2026-07-05 16:00:00",
                    "record_content": "患者抢救无效临床死亡。",
                },
            ),
        }
    )
    assert snap_a.snapshot_hash != snap_b.snapshot_hash

    cache_b = EvidenceMaterialReadCache(mat_b)

    # 1) 不传缓存时，快照 A + 材料 B 也必须立即拒绝（覆盖 08-01-05 与 08-01-03）。
    with pytest.raises(ValueError, match="one evidence session"):
        await execute_discharge_family(
            rule_ids=("LX0609-08-01-05",),
            evidence_snapshot=snap_a,
            evidence_materials=mat_b,
        )
    with pytest.raises(ValueError, match="one evidence session"):
        await execute_discharge_family(
            rule_ids=("LX0609-08-01-03",),
            evidence_snapshot=snap_a,
            evidence_materials=mat_b,
        )

    # 2) 普通字典与跨快照缓存均拒绝。
    with pytest.raises(TypeError, match="EvidenceMaterialReadCache"):
        await execute_discharge_family(
            rule_ids=("LX0609-08-01-01",),
            evidence_snapshot=snap_b,
            evidence_materials=mat_b,
            source_cache={},  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="one evidence session"):
        await execute_discharge_family(
            rule_ids=DISCHARGE_RULE_IDS,
            evidence_snapshot=snap_a,
            evidence_materials=mat_a,
            source_cache=cache_b,
        )
    with pytest.raises(ValueError, match="snapshot mismatch"):
        cache_b.document_refs_for_indexes("discharge_record", (0,), snapshot=snap_a)


def test_bound_cache_index_refs_stay_pinned_when_raw_nested_lists_are_swapped() -> None:
    """两份同号出院记录分别带药 A、B：首次冻结后即使原行嵌套列表被交换，下标 0 仍绑定药 A 引用。"""

    meds_a = [{"drug_name": "药A片", "dose": "1片", "route": "口服", "duration": "7天"}]
    meds_b = [{"drug_name": "药B片", "dose": "2片", "route": "口服", "duration": "14天"}]
    row_a = {
        "document_id": "DIS-SAME",
        "record_time": "2026-07-10 14:00:00",
        "discharge_medications": meds_a,
    }
    row_b = {
        "document_id": "DIS-SAME",
        "record_time": "2026-07-10 14:00:00",
        "discharge_medications": meds_b,
    }
    snapshot, materials = _session({"discharge_record": (row_a, row_b)})
    initial_doc_rows = materials.document_rows("discharge_record", snapshot=snapshot)
    expected_ref_a = next(ref for ref, row in initial_doc_rows if row is row_a)
    expected_ref_b = next(ref for ref, row in initial_doc_rows if row is row_b)
    assert expected_ref_a != expected_ref_b

    cache = EvidenceMaterialReadCache(materials)
    cached_rows, error = cache.rows_with_error("discharge_record")
    assert error == ""
    assert cached_rows[0]["discharge_medications"][0]["drug_name"] == "药A片"

    # 模拟外部在缓存读取后原地交换两份原始行里的带药列表
    row_a["discharge_medications"], row_b["discharge_medications"] = meds_b, meds_a

    # 缓存第 0 行仍为药 A，按下标取回的文书引用也保持首次冻结时的药 A 引用（不漂移到药 B）
    assert cached_rows[0]["discharge_medications"][0]["drug_name"] == "药A片"
    assert cache.document_refs_for_indexes("discharge_record", (0,), snapshot=snapshot) == (
        expected_ref_a,
    )
    assert cache.document_refs_for_indexes("discharge_record", (1,), snapshot=snapshot) == (
        expected_ref_b,
    )


def test_discharge_family_ast_architecture_guards() -> None:
    orchestrator_tree = ast.parse(ORCHESTRATOR_PATH.read_text(encoding="utf-8"))
    family_tree = ast.parse(DISCHARGE_FAMILY_PATH.read_text(encoding="utf-8"))

    orchestrator_defs = {
        node.name
        for node in ast.walk(orchestrator_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    forbidden_defs = {
        "_discharge_approval_path",
        "_affirmative_discharge_clause",
        "_selected_course_document_refs",
        "_selected_course_or_consumed_source_refs",
        "_affirmative_death_record_refs",
        "_registration_discharge_times",
        "_is_empty_template_discharge_order",
        "_is_empty_discharge_shell_for_course",
        "_is_empty_body_discharge_row",
        "_FormalDischargeMedication",
        "_with_dosage_form_oral_route",
        "_medication_has_oral_form",
        "_is_effective_discharge_prescription",
        "_discharge_oral_prescription_names",
        "_formal_discharge_prescription_medications",
        "_medication_identity_matches",
        "_unmatched_formal_discharge_medication_names",
        "_oral_dosage_form",
        "_with_oral_route_uncertainty_resolved",
        "_discharge_medications_complete",
        "_structured_discharge_medications",
        "_resolve_multi_record_discharge_medications",
    }
    assert orchestrator_defs.isdisjoint(forbidden_defs)
    assert DISCHARGE_PENDING_DEFINITION_RULE_IDS == ("LX0609-08-01-03",)

    for node in ast.walk(family_tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "native_extended_document_execution" not in node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "native_extended_document_execution" not in alias.name
