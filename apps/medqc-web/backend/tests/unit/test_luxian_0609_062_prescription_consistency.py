"""062 出院记录与正式出院处方药物集合一致性；全部资料为匿名合成输入。"""

import json
from datetime import datetime

import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import Session

import app.services.custom_qc_workspace_service as workspace_module
from app.services.custom_qc_workspace_service import project_customer_safe_result_item
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.extended_document.discharge_medication_extraction import SCHEMA_VERSION
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.qc_workspace.canonical_result_store import (
    CanonicalResultStore,
    envelope_item_from_rule_result,
)
from tests.unit.test_luxian_0609_native_extended_document_execution import (
    _canonical_extended_result,
    _session,
)


RULE = "LX0609-08-01-02"


def _medication(name: str) -> dict:
    return {"drug_name": name, "dose": "每次1片", "route": "口服", "duration": "每日1次"}


def _prescription_rows(*names: str) -> dict:
    return {
        "inpat_prescription": ({
            "prescription_id": "rx-discharge",
            "order_type": "出院带药",
            "order_status": "完成",
        },),
        "inpat_prescription_item": tuple({
            "prescription_id": "rx-discharge",
            "prescription_item_id": f"item-{index}",
            "generic_name": name,
            "drug_apply_method": "口服",
        } for index, name in enumerate(names, start=1)),
    }


async def _evaluate(rows: dict, *, llm_client=None, unavailable_sources=frozenset()) -> tuple[object, dict]:
    snapshot, materials = _session(rows, unavailable_sources=unavailable_sources)
    result = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=(RULE,), decision_rule_ids=(RULE,), evidence_snapshot=snapshot,
        evidence_materials=materials, llm_client=llm_client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions, expected_rule_ids=(RULE,), snapshot=snapshot,
        evidence_materials=materials,
    )
    final = _canonical_extended_result(
        rule_id=RULE, snapshot=snapshot, materials=materials,
        result=result, reduced=reduced,
    )
    return result, final


@pytest.mark.asyncio
async def test_extra_formal_discharge_prescription_drug_is_reported_by_name():
    documented = tuple(f"合成药{index}" for index in range(1, 6))
    missing = "合成药6"
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [
            _medication(name) for name in documented
        ]},),
        **_prescription_rows(*documented, missing),
    }

    result, final = await _evaluate(rows)

    assert final["status"] == "non_compliant"
    assert result.llm_call_count == 0
    assert final["customer_display_facts"] == {
        "verification_kind": "discharge_medication_completeness_check",
        "medication_count": 5,
        "prescription_medication_count": 6,
        "required_fields": ["drug_name", "dose", "route", "duration"],
        "missing_fields": ["drug_name"],
        "missing_drug_names": [missing],
    }
    assert missing in final["findings"]


@pytest.mark.asyncio
async def test_safe_generic_suffix_and_source_brand_match_without_false_omission():
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [
            _medication("合成药甲"), _medication("品牌乙"),
        ]},),
        "inpat_prescription": ({
            "prescription_id": "rx-discharge", "order_type": "出院带药", "order_status": "完成",
        },),
        "inpat_prescription_item": (
            {"prescription_id": "rx-discharge", "prescription_item_id": "i1",
             "generic_name": "合成药甲片", "drug_apply_method": "口服"},
            {"prescription_id": "rx-discharge", "prescription_item_id": "i2",
             "generic_name": "通用药乙胶囊", "brand_name": "品牌乙胶囊", "drug_apply_method": "口服"},
        ),
    }

    _result, final = await _evaluate(rows)

    assert final["status"] == "compliant"
    assert final["customer_display_facts"]["missing_drug_names"] == []
    assert final["customer_display_facts"]["prescription_medication_count"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("documented,prescribed", [
    # 正文照抄处方名带括注（1022 C17）。
    ("(JC)合成药甲片", "(JC)合成药甲片(5mg*14片)"),
    # 正文剂型写法与处方不同（1022 C16）。
    ("合成药乙胶囊", "(国)合成药乙软胶囊(0.1g×24粒)"),
])
async def test_bracketed_or_dosage_form_variant_name_is_not_a_false_omission(documented, prescribed):
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [_medication(documented)]},),
        **_prescription_rows(prescribed),
    }

    _result, final = await _evaluate(rows)

    assert final["status"] == "compliant"
    assert final["customer_display_facts"]["missing_drug_names"] == []


@pytest.mark.asyncio
async def test_exact_two_character_drug_name_matches_without_suffix_expansion():
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [_medication("叶酸")]},),
        **_prescription_rows("叶酸"),
    }

    _result, final = await _evaluate(rows)

    assert final["status"] == "compliant"
    assert final["customer_display_facts"]["prescription_medication_count"] == 1
    assert final["customer_display_facts"]["missing_drug_names"] == []


@pytest.mark.asyncio
async def test_duplicate_formal_rows_for_same_drug_are_one_medication_set_member():
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [_medication("合成药甲")]},),
        "inpat_prescription": (
            {"prescription_id": "rx1", "order_type": "出院带药", "order_status": "完成"},
            {"prescription_id": "rx2", "order_type": "出院带药", "order_status": "完成"},
        ),
        "inpat_prescription_item": (
            {"prescription_id": "rx1", "prescription_item_id": "i1", "generic_name": "合成药甲",
             "drug_apply_method": "口服"},
            {"prescription_id": "rx2", "prescription_item_id": "i2", "generic_name": "合成药甲",
             "drug_apply_method": "口服"},
        ),
    }

    _result, final = await _evaluate(rows)

    assert final["status"] == "compliant"
    assert final["customer_display_facts"]["prescription_medication_count"] == 1
    assert final["customer_display_facts"]["missing_drug_names"] == []


@pytest.mark.asyncio
async def test_materially_different_drug_identity_is_not_force_matched():
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [
            _medication("合成拉唑"),
        ]},),
        **_prescription_rows("异构合成拉唑镁肠溶胶囊"),
    }

    _result, final = await _evaluate(rows)

    assert final["status"] == "non_compliant"
    assert final["customer_display_facts"]["missing_drug_names"] == ["异构合成拉唑镁肠溶胶囊"]


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["inpatient", "canceled", "deleted_header", "deleted_item", "orphan"])
async def test_ineligible_or_orphan_prescription_item_does_not_create_an_omission(variant):
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [
            _medication("合成药甲"),
        ]},),
        **_prescription_rows("合成药甲", "不应纳入药乙"),
    }
    header = rows["inpat_prescription"][0]
    items = list(rows["inpat_prescription_item"])
    if variant == "inpatient":
        header["order_type"] = "普通医嘱"
    elif variant == "canceled":
        header["order_status"] = "撤销"
    elif variant == "deleted_header":
        header["is_deleted"] = "1"
    elif variant == "deleted_item":
        items[1]["is_deleted"] = "true"
    else:
        items[1]["prescription_id"] = "other-visit-prescription"
    rows["inpat_prescription_item"] = tuple(items)

    _result, final = await _evaluate(rows)

    if variant in {"inpatient", "canceled", "deleted_header"}:
        assert final["status"] == "compliant"
        assert final["customer_display_facts"]["prescription_medication_count"] == 0
    else:
        assert final["status"] == "compliant"
        assert final["customer_display_facts"]["prescription_medication_count"] == 1
    assert final["customer_display_facts"]["missing_drug_names"] == []


@pytest.mark.asyncio
async def test_explicit_refusal_is_not_turned_into_an_omission_by_prescription_only_evidence():
    class Client:
        async def generate(self, prompt, **kwargs):
            return {"choices": [{"message": {"content": json.dumps({
                "schema_version": SCHEMA_VERSION, "state": "no_medications", "items": [],
            }, ensure_ascii=False)}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}

    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_order": "明确拒绝出院带药。"},),
        **_prescription_rows("合成药甲"),
    }

    result, final = await _evaluate(rows, llm_client=Client())

    assert final["status"] == "not_applicable"
    assert result.llm_call_count == 1


@pytest.mark.asyncio
async def test_unnamed_formal_prescription_item_is_data_gap_not_fabricated_omission():
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [
            _medication("合成药甲"),
        ]},),
        "inpat_prescription": ({
            "prescription_id": "rx-discharge", "order_type": "出院带药", "order_status": "完成",
        },),
        "inpat_prescription_item": ({
            "prescription_id": "rx-discharge", "prescription_item_id": "i1",
            "generic_name": "", "brand_name": "", "drug_apply_method": "口服",
        },),
    }

    _result, final = await _evaluate(rows)

    assert final["status"] == "data_gap"
    assert final["customer_display_facts"] == {
        "verification_kind": "discharge_medication_prescription_identity_gap",
        "gap_reason": "identity_missing",
        "affected_prescription_item_count": 1,
    }
    assert "漏写" not in final["findings"]


@pytest.mark.asyncio
async def test_more_than_twenty_unique_formal_drugs_is_bounded_data_gap():
    names = tuple(f"合成药{index:02d}" for index in range(1, 22))
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [_medication(names[0])]},),
        **_prescription_rows(*names),
    }

    _result, final = await _evaluate(rows)

    assert final["status"] == "data_gap"
    assert final["customer_display_facts"] == {
        "verification_kind": "discharge_medication_prescription_identity_gap",
        "gap_reason": "too_many_items",
        "affected_prescription_item_count": 21,
    }


@pytest.mark.asyncio
async def test_confirmed_document_field_gap_wins_without_claiming_unknown_prescription_is_empty():
    incomplete = _medication("合成药甲")
    incomplete["dose"] = "每次1mg"
    incomplete["route"] = ""
    rows = {
        "discharge_record": ({"document_id": "d1", "discharge_medications": [incomplete]},),
        "inpat_prescription": ({
            "prescription_id": "rx-discharge", "order_type": "出院带药", "order_status": "完成",
        },),
        "inpat_prescription_item": ({
            "prescription_id": "rx-discharge", "prescription_item_id": "i1",
            "generic_name": "", "brand_name": "", "drug_apply_method": "口服",
        },),
    }

    _result, final = await _evaluate(rows)

    assert final["status"] == "non_compliant"
    assert final["customer_display_facts"] == {
        "verification_kind": "discharge_medication_completeness_check",
        "medication_count": 1,
        "required_fields": ["drug_name", "dose", "route", "duration"],
        "missing_fields": ["route"],
        "medication_issues": [{"drug_name": "合成药甲", "field": "route", "reason": "missing", "quote": "合成药甲"}],
    }


@pytest.mark.asyncio
async def test_item_source_is_only_required_when_an_eligible_formal_header_exists():
    document = {"discharge_record": ({
        "document_id": "d1", "discharge_medications": [_medication("合成药甲")],
    },)}
    _result, without_header = await _evaluate(
        document, unavailable_sources=frozenset({"inpat_prescription_item"}),
    )
    assert without_header["status"] == "compliant"

    _result, with_header = await _evaluate(
        {
            **document,
            "inpat_prescription": ({
                "prescription_id": "rx-discharge", "order_type": "出院带药", "order_status": "完成",
            },),
        },
        unavailable_sources=frozenset({"inpat_prescription_item"}),
    )
    assert with_header["status"] == "data_gap"
    assert with_header["customer_display_facts"] == {
        "verification_kind": "discharge_medication_prescription_identity_gap",
        "gap_reason": "source_unavailable",
        "affected_prescription_item_count": 0,
    }


@pytest.mark.parametrize("extra_facts", [{}, {"unassessed_drug_names": ["合成药乙"]}])
def test_prescription_consistency_facts_survive_sqlite_roundtrip(extra_facts):
    facts = {
        "verification_kind": "discharge_medication_completeness_check",
        "medication_count": 5,
        "prescription_medication_count": 6,
        "required_fields": ["drug_name", "dose", "route", "duration"],
        "missing_fields": ["drug_name"],
        "missing_drug_names": ["合成药6"],
        **extra_facts,
    }
    item = {
        "record_id": "visit-1", "visit_id": "visit-1",
        "institute_id": "inst-1", "patient_id": "patient-1",
        "schema_version": "lx0609-customer-result-v2", "rule_id": RULE,
        "status": "non_compliant", "result_status": "non_compliant",
        "display_status": "non_compliant", "is_compliant": False,
        "reason_code": "requirement_violated", "customer_display_facts": facts,
        "conclusion": "出院带药与正式处方不一致。",
    }
    table = workspace_module._record_result_envelopes_table().to_metadata(MetaData(), schema=None)
    engine = create_engine("sqlite://")
    table.metadata.create_all(engine)
    store = CanonicalResultStore(table)
    try:
        with Session(engine) as session:
            store.replace_for_job(
                session,
                job_row={
                    "id": "job-062", "created_by": "reviewer-a",
                    "filters_json": json.dumps({
                        "rule_set_key": "luxian_0609_qc_v1", "rule_set_version": "2026-06-09",
                    }),
                },
                items=[item], now=datetime(2026, 10, 20, 10, 0, 0),
                projector=lambda raw: envelope_item_from_rule_result(raw, hmac_key="unit-test-key"),
                projection_key="unit-test-key",
            )
            session.commit()
            loaded = store.load_selected(
                session, root_job_id="job-062", institute_id="inst-1", patient_id="patient-1",
                visit_id="visit-1", rule_set_key="luxian_0609_qc_v1",
                rule_set_version="2026-06-09",
            )
            assert loaded["items"][0]["customer_display_facts"] == facts
            assert project_customer_safe_result_item(
                loaded["items"][0], hmac_key="unit-test-key",
            )["customer_display_facts"] == facts
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_case13_empty_medication_slot_with_formal_prescription_is_non_compliant():
    """#13: 有有效正式出院处方但出院记录带药为空槽位时，不得判不适用，应检出漏写药物。"""
    rows = {
        "discharge_record": ({
            "document_id": "d-case13",
            "record_content": "入院诊断：胆囊结石。诊疗经过：保守治疗好转出院。出院医嘱：低脂饮食，定期复查。出院带药：",
            "discharge_order": "出院带药：",
        },),
        **_prescription_rows("胆舒软胶囊"),
    }
    _result, final = await _evaluate(rows)
    assert final["status"] == "non_compliant"
    assert final["customer_display_facts"] == {
        "verification_kind": "discharge_medication_completeness_check",
        "medication_count": 0,
        "prescription_medication_count": 1,
        "required_fields": ["drug_name", "dose", "route", "duration"],
        "missing_fields": ["drug_name"],
        "missing_drug_names": ["胆舒软胶囊"],
    }
    assert "胆舒软胶囊" in final["findings"]


@pytest.mark.asyncio
async def test_case13_vague_medication_advice_without_explicit_refusal_checks_formal_prescription():
    """#13 变体: 模型对“按时服药”返回无带药但正文无明确拒药/无带药表述时，须核对正式处方。"""
    class Client:
        async def generate(self, prompt, **kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION, "state": "no_medications", "items": [],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({
            "document_id": "d-case13-v2",
            "record_content": "入院诊断：胆囊结石。出院医嘱：低脂饮食，按时服药，不适随诊。",
            "discharge_order": "1.低脂饮食，按时服药，不适随诊；2.出院带药：",
        },),
        **_prescription_rows("胆舒软胶囊"),
    }
    _result, final = await _evaluate(rows, llm_client=Client())
    assert final["status"] == "non_compliant"
    assert final["customer_display_facts"]["missing_drug_names"] == ["胆舒软胶囊"]
    assert final["customer_display_facts"]["missing_fields"] == ["drug_name"]
    assert "胆舒软胶囊" in final["findings"]


@pytest.mark.asyncio
async def test_case13_empty_medication_slot_without_formal_prescription_remains_not_applicable():
    rows = {
        "discharge_record": ({
            "document_id": "d-case13-empty",
            "record_content": "入院诊断：胆囊结石。出院医嘱：低脂饮食。出院带药：",
            "discharge_order": "出院带药：",
        },),
        "inpat_prescription": (),
        "inpat_prescription_item": (),
    }
    _result, final = await _evaluate(rows)
    assert final["status"] == "not_applicable"


@pytest.mark.asyncio
@pytest.mark.parametrize("omit_prescribed_drug", [False, True])
async def test_case14_and_case15_distinguish_missing_drug_missing_dose_unit_missing_and_unit_suspect(
    omit_prescribed_drug,
):
    """#14/#15: 逐药展示漏写处方药、未写剂量、缺单位（0.1）与疑似错写单位（20 mng/20mng），不改写原文单位。"""
    instructions = [
        ("托拉塞米", "托拉塞米 20mg 隔天一次", "complete", "20mg"),
        ("瑞巴派特", "瑞巴派特0.1 一天三次", "unit_missing", "0.1"),
        ("螺内酯", "螺内酯 20 mng 一天一次", "unit_suspect", "20 mng"),
        ("合成药丁", "合成药丁，口服，每日一次", "missing", None),
    ]
    if not omit_prescribed_drug:
        instructions.pop()
    order = "出院带药：" + "；".join(line for _, line, _, _ in instructions) + "。"

    class Client:
        async def generate(self, prompt, **kwargs):
            def assertion(value):
                return {"state": "present", "quote": value} if value else {"state": "missing", "quote": None}
            items = [{
                "drug_name": assertion(name),
                "dose": {"judgement": judgement, "quote": dose, "evidence_quote": line},
                "route": assertion("口服" if "口服" in line else None),
                "medication_time": assertion(
                    next(t for t in ("每日一次", "一天三次", "一天一次", "隔天一次") if t in line)
                ),
            } for name, line, judgement, dose in instructions]
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION, "state": "medications_present", "items": items,
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    extra = ["速效救心丸(40mg*200粒)"] if omit_prescribed_drug else []
    rows = {
        "discharge_record": ({"document_id": "synthetic", "discharge_order": order},),
        **_prescription_rows(*(name for name, _, _, _ in instructions), *extra),
    }
    _, final = await _evaluate(rows, llm_client=Client())
    assert final["status"] == "non_compliant"
    facts = final["customer_display_facts"]
    assert facts["missing_drug_names"] == extra
    doses = {
        i["drug_name"]: (i["reason"], i["quote"])
        for i in facts["medication_issues"]
        if i["field"] == "dose"
    }
    expected = {
        "瑞巴派特": ("unit_missing", "瑞巴派特0.1 一天三次"),
        "螺内酯": ("unit_suspect", "螺内酯 20 mng 一天一次"),
    }
    if omit_prescribed_drug:
        expected["合成药丁"] = ("missing", "合成药丁，口服，每日一次")
    assert doses == expected
    assert facts["medication_count"] == len(instructions)
    for _, quote in doses.values():
        assert quote in order and quote in final["findings"]
    # 原文疑似错误单位必须原样保留，不能被改写为 20mg
    assert "20 mng" in final["findings"]
    assert ("漏写正式出院处方药物：速效救心丸" in final["findings"]) == omit_prescribed_drug
    assert ("未写单次剂量" in final["findings"]) == omit_prescribed_drug
    for label in ("未写单位", "单位疑似写错"):
        assert label in final["findings"]


@pytest.mark.parametrize(("dose", "unit", "expected"), [
    ("0.1", "g", None),
    ("0.1", "", "unit_missing"),
    ("每次 0.1", "", "unit_missing"),
    ("20mng", "", "unit_suspect"),
    ("20 mng", "", "unit_suspect"),
    ("0.1", "mng", "unit_suspect"),
    ("每次半片", "", None),
    ("", "", "missing"),
])
def test_structured_dose_details_judge_only_entry_fields_without_scanning_order_text(dose, unit, expected):
    """结构化路径仅依据本条目自身字段判定，即使传入含邻药单位的正文也不借用。"""
    from app.services.luxian_0609.extended_document.discharge_medication_details import medication_gaps

    item = {**_medication("合成药甲"), "dose": dose, "dose_unit": unit}
    # 故意传入含他药单位的正文，验证不再向后扫描 order_text 改判
    missing, issues = medication_gaps(
        [item],
        order_text="合成药甲 0.1；合成药乙 每次0.1g，口服，每日一次。",
    )
    assert missing == (["dose"] if expected else [])
    assert [i["reason"] for i in issues] == ([expected] if expected else [])


@pytest.mark.parametrize("bad", [
    {"field": "route", "reason": "unit_missing"},
    {"reason": "other"},
    {"quote": "药甲\n无关段落"},
    {"extra": "unexpected"},
])
def test_medication_issue_contract_rejects_invalid_details(bad):
    from app.services.luxian_0609.discharge_result_mapping import (
        safe_discharge_customer_display_facts,
        validate_published_discharge_facts,
    )

    issue = {"drug_name": "药甲", "field": "dose", "reason": "unit_missing", "quote": "药甲0.1", **bad}
    facts = {
        "verification_kind": "discharge_medication_completeness_check",
        "medication_count": 1,
        "required_fields": ["drug_name", "dose", "route", "duration"],
        "missing_fields": ["dose", "route"],
        "medication_issues": [issue],
    }
    for validate in (safe_discharge_customer_display_facts, validate_published_discharge_facts):
        assert validate(rule_id=RULE, raw=facts) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order_text",
    [
        "出院带药：无特殊禁忌，按时服药。",
        "患者未拒绝出院带药。",
        "出院带药：患者未拒绝出院带药。",
    ],
)
async def test_non_affirmative_or_double_negation_does_not_bypass_formal_prescription(order_text):
    """复审 #1: '出院带药：无特殊禁忌' 与双重否定 '患者未拒绝出院带药' 不可触发无带药豁免。"""
    class Client:
        async def generate(self, prompt, **kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION, "state": "no_medications", "items": [],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({
            "document_id": "d-neg-trap",
            "record_content": "入院诊断：胆囊结石。诊疗经过：好转。" + order_text,
            "discharge_order": order_text,
        },),
        **_prescription_rows("胆舒软胶囊"),
    }
    _result, final = await _evaluate(rows, llm_client=Client())
    assert final["status"] == "non_compliant"
    assert final["customer_display_facts"]["missing_drug_names"] == ["胆舒软胶囊"]
    assert final["customer_display_facts"]["missing_fields"] == ["drug_name"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order_text",
    [
        "患者拒绝出院带药。",
        "出院带药：患者拒绝出院带药。",
        "出院带药：\n患者拒绝出院带药。",
        "出院医嘱：无出院带药。",
    ],
)
async def test_titled_explicit_refusal_of_discharge_medications_still_not_applicable(order_text):
    """复审 A1: 带段落标题的明确拒药（如“出院带药：患者拒绝出院带药。”）仍应判不适用。"""
    class Client:
        async def generate(self, prompt, **kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION, "state": "no_medications", "items": [],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({
            "document_id": "d-refuse-titled",
            "record_content": "入院诊断：胆囊结石。诊疗经过：好转。" + order_text,
            "discharge_order": order_text,
        },),
        **_prescription_rows("胆舒软胶囊"),
    }
    _result, final = await _evaluate(rows, llm_client=Client())
    assert final["status"] == "not_applicable"


@pytest.mark.asyncio
@pytest.mark.parametrize("swap_order", [False, True])
async def test_acceptance_01_cross_drug_unit_missing_in_both_orders(swap_order):
    """验收 1: 甲药 0.1 + 乙药每次 0.1g，交换两药顺序后均只报甲药“写了 0.1，缺单位”，引文指向甲药。"""
    clause_a = "甲药 0.1，口服，每日一次"
    clause_b = "乙药每次 0.1g，口服，每日一次"
    order = f"出院带药：{clause_b}；{clause_a}。" if swap_order else f"出院带药：{clause_a}；{clause_b}。"
    item_a = {
        "drug_name": {"state": "present", "quote": "甲药"},
        "dose": {"judgement": "unit_missing", "quote": "0.1", "evidence_quote": clause_a},
        "route": {"state": "present", "quote": "口服"},
        "medication_time": {"state": "present", "quote": "每日一次"},
    }
    item_b = {
        "drug_name": {"state": "present", "quote": "乙药"},
        "dose": {"judgement": "complete", "quote": "每次 0.1g", "evidence_quote": clause_b},
        "route": {"state": "present", "quote": "口服"},
        "medication_time": {"state": "present", "quote": "每日一次"},
    }

    class Client:
        def __init__(self):
            self.calls = 0

        async def generate(self, *_args, **_kwargs):
            self.calls += 1
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION,
                    "state": "medications_present",
                    "items": [item_b, item_a] if swap_order else [item_a, item_b],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    client = Client()
    rows = {
        "discharge_record": ({"document_id": "d-acc-1", "discharge_order": order},),
        **_prescription_rows("甲药", "乙药"),
    }
    result, final = await _evaluate(rows, llm_client=client)
    assert client.calls == result.llm_call_count == 1
    assert final["status"] == "non_compliant"
    facts = final["customer_display_facts"]
    assert facts["missing_fields"] == ["dose"]
    issue, = facts["medication_issues"]
    assert issue == {
        "drug_name": "甲药",
        "field": "dose",
        "reason": "unit_missing",
        "quote": clause_a,
        "dose_quote": "0.1",
    }
    assert "甲药" in final["findings"] and "0.1" in final["findings"] and "未写单位" in final["findings"]
    assert "乙药" not in final["findings"]


@pytest.mark.asyncio
async def test_acceptance_02_spec_unit_does_not_fill_missing_single_dose_unit():
    """验收 2: 甲药规格 0.1g/片，每次 0.1 -> 缺单位，证据包含“每次 0.1”。"""
    order = "出院带药：甲药规格 0.1g/片，每次 0.1，口服，每日一次。"

    class Client:
        async def generate(self, *_args, **_kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION,
                    "state": "medications_present",
                    "items": [{
                        "drug_name": {"state": "present", "quote": "甲药"},
                        "dose": {
                            "judgement": "unit_missing",
                            "quote": "每次 0.1",
                            "evidence_quote": "甲药规格 0.1g/片，每次 0.1",
                        },
                        "route": {"state": "present", "quote": "口服"},
                        "medication_time": {"state": "present", "quote": "每日一次"},
                    }],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({"document_id": "d-acc-2", "discharge_order": order},),
        **_prescription_rows("甲药"),
    }
    _result, final = await _evaluate(rows, llm_client=Client())
    assert final["status"] == "non_compliant"
    issue, = final["customer_display_facts"]["medication_issues"]
    assert issue["reason"] == "unit_missing"
    assert "每次 0.1" in issue["quote"] and issue["quote"] in order
    assert "每次 0.1" in final["findings"] and "未写单位" in final["findings"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order", "judgement", "dose_quote", "expected_status"),
    [
        ("出院带药：甲药规格 10mg/片，每次半片，口服，每日一次。", "complete", "每次半片", "compliant"),
        ("出院带药：甲药规格 10mg/片，口服，每日一次。", "missing", None, "non_compliant"),
    ],
)
async def test_acceptance_03_spec_with_half_tablet_vs_spec_and_frequency_only(
    order, judgement, dose_quote, expected_status,
):
    """验收 3: 规格 10mg/片 + 每次半片 -> 完整；仅有规格和频次 -> 未写单次剂量。"""
    class Client:
        async def generate(self, *_args, **_kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION,
                    "state": "medications_present",
                    "items": [{
                        "drug_name": {"state": "present", "quote": "甲药"},
                        "dose": {
                            "judgement": judgement,
                            "quote": dose_quote,
                            "evidence_quote": order.removeprefix("出院带药：").removesuffix("。"),
                        },
                        "route": {"state": "present", "quote": "口服"},
                        "medication_time": {"state": "present", "quote": "每日一次"},
                    }],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({"document_id": "d-acc-3", "discharge_order": order},),
        **_prescription_rows("甲药"),
    }
    _result, final = await _evaluate(rows, llm_client=Client())
    assert final["status"] == expected_status
    if expected_status == "non_compliant":
        issue, = final["customer_display_facts"]["medication_issues"]
        assert issue["reason"] == "missing"
        assert "未写单次剂量" in final["findings"]


@pytest.mark.asyncio
async def test_acceptance_04_unit_suspect_preserves_verbatim_mng_while_valid_mg_passes():
    """验收 4: 甲药 20 mng；乙药 20 mg -> 甲药“单位疑似写错”且原样展示 mng，乙药完整。"""
    order = "出院带药：甲药 20 mng，口服，每日一次；乙药 20 mg，口服，每日一次。"

    class Client:
        async def generate(self, *_args, **_kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION,
                    "state": "medications_present",
                    "items": [
                        {
                            "drug_name": {"state": "present", "quote": "甲药"},
                            "dose": {"judgement": "unit_suspect", "quote": "20 mng", "evidence_quote": "甲药 20 mng，口服，每日一次"},
                            "route": {"state": "present", "quote": "口服"},
                            "medication_time": {"state": "present", "quote": "每日一次"},
                        },
                        {
                            "drug_name": {"state": "present", "quote": "乙药"},
                            "dose": {"judgement": "complete", "quote": "20 mg", "evidence_quote": "乙药 20 mg，口服，每日一次"},
                            "route": {"state": "present", "quote": "口服"},
                            "medication_time": {"state": "present", "quote": "每日一次"},
                        },
                    ],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({"document_id": "d-acc-4", "discharge_order": order},),
        **_prescription_rows("甲药", "乙药"),
    }
    _result, final = await _evaluate(rows, llm_client=Client())
    assert final["status"] == "non_compliant"
    issue, = final["customer_display_facts"]["medication_issues"]
    assert issue["drug_name"] == "甲药"
    assert issue["reason"] == "unit_suspect"
    assert issue["dose_quote"] == "20 mng"
    assert "20 mng" in final["findings"] and "单位疑似写错" in final["findings"]
    assert "乙药" not in final["findings"]


@pytest.mark.asyncio
async def test_acceptance_05_cross_sentence_ambiguous_half_tablet_stays_pending_with_both_sentences():
    """验收 5: 跨句“半片”归属不清 -> 保留“半片”线索并标待核，引文覆盖两句，不报缺失也不强行分配。"""
    order = "甲药和乙药继续使用。每晚服半片的那种药未指明。"

    class Client:
        def __init__(self):
            self.calls = 0

        async def generate(self, *_args, **_kwargs):
            self.calls += 1
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION,
                    "state": "medications_present",
                    "items": [
                        {
                            "drug_name": {"state": "present", "quote": "甲药"},
                            "dose": {"judgement": "ambiguous", "quote": "半片", "evidence_quote": order},
                            "route": {"state": "present", "quote": "服"},
                            "medication_time": {"state": "present", "quote": "每晚"},
                        },
                        {
                            "drug_name": {"state": "present", "quote": "乙药"},
                            "dose": {"judgement": "ambiguous", "quote": "半片", "evidence_quote": order},
                            "route": {"state": "present", "quote": "服"},
                            "medication_time": {"state": "present", "quote": "每晚"},
                        },
                    ],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    client = Client()
    rows = {
        "discharge_record": ({"document_id": "d-acc-5", "discharge_order": order},),
        **_prescription_rows("甲药", "乙药"),
    }
    result, final = await _evaluate(rows, llm_client=client)
    # 已有逐字线索的跨句歧义不额外触发第二轮模型调用
    assert client.calls == result.llm_call_count == 1
    assert final["status"] == "data_gap"
    assert final["reason_code"] == "semantic_extraction_unresolved"
    facts = final["customer_display_facts"]
    assert facts["verification_kind"] == "discharge_medication_extraction_pending"
    assert len(facts["pending_medications"]) == 2
    for pending_item, drug in zip(facts["pending_medications"], ("甲药", "乙药")):
        assert pending_item == {
            "drug_name": drug,
            "field": "dose",
            "reason": "ambiguous",
            "quote": order,
            "dose_clue": "半片",
        }
    assert "半片" in final["findings"]
    assert "无法确定属于哪种药" in final["findings"]
    assert order in final["findings"]
    assert "未写单次剂量" not in final["findings"]


@pytest.mark.asyncio
async def test_acceptance_06_shared_explicit_half_tablet_for_both_drugs_is_compliant():
    """验收 6: “甲药和乙药均口服，每种每次半片。” -> 两药均可引用共同说明，剂量完整。"""
    order = "甲药和乙药均口服，每种每次半片，每日一次。"

    class Client:
        async def generate(self, *_args, **_kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION,
                    "state": "medications_present",
                    "items": [
                        {
                            "drug_name": {"state": "present", "quote": "甲药"},
                            "dose": {"judgement": "complete", "quote": "每次半片", "evidence_quote": "甲药和乙药均口服，每种每次半片"},
                            "route": {"state": "present", "quote": "口服"},
                            "medication_time": {"state": "present", "quote": "每日一次"},
                        },
                        {
                            "drug_name": {"state": "present", "quote": "乙药"},
                            "dose": {"judgement": "complete", "quote": "每次半片", "evidence_quote": "甲药和乙药均口服，每种每次半片"},
                            "route": {"state": "present", "quote": "口服"},
                            "medication_time": {"state": "present", "quote": "每日一次"},
                        },
                    ],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({"document_id": "d-acc-6", "discharge_order": order},),
        **_prescription_rows("甲药", "乙药"),
    }
    _result, final = await _evaluate(rows, llm_client=Client())
    assert final["status"] == "compliant"
    assert final["customer_display_facts"]["missing_fields"] == []


@pytest.mark.asyncio
async def test_acceptance_07_omitted_prescription_drug_coexists_with_ambiguous_dose_pending():
    """验收 7: 正式处方有丙药，出院记录只写甲、乙且甲乙剂量归属不清 -> 同时展示“漏写丙药”和甲乙待核原因。"""
    order = "甲药和乙药继续使用。每晚服半片的那种药未指明。"

    class Client:
        async def generate(self, *_args, **_kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION,
                    "state": "medications_present",
                    "items": [
                        {
                            "drug_name": {"state": "present", "quote": "甲药"},
                            "dose": {"judgement": "ambiguous", "quote": "半片", "evidence_quote": order},
                            "route": {"state": "present", "quote": "服"},
                            "medication_time": {"state": "present", "quote": "每晚"},
                        },
                        {
                            "drug_name": {"state": "present", "quote": "乙药"},
                            "dose": {"judgement": "ambiguous", "quote": "半片", "evidence_quote": order},
                            "route": {"state": "present", "quote": "服"},
                            "medication_time": {"state": "present", "quote": "每晚"},
                        },
                    ],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({"document_id": "d-acc-7", "discharge_order": order},),
        **_prescription_rows("甲药", "乙药", "丙药"),
    }
    _result, final = await _evaluate(rows, llm_client=Client())
    assert final["status"] == "non_compliant"
    facts = final["customer_display_facts"]
    assert facts["missing_fields"] == ["drug_name"]
    assert facts["missing_drug_names"] == ["丙药"]
    assert len(facts["pending_medications"]) == 2
    assert "漏写正式出院处方药物：丙药" in final["findings"]
    assert "另有待核对项" in final["findings"]
    assert "甲药" in final["findings"] and "乙药" in final["findings"] and "半片" in final["findings"]


@pytest.mark.asyncio
async def test_acceptance_08_structured_zero_calls_unverified_quote_pending_and_legacy_compat():
    """验收 8: 结构化零调用；正文引文无法核实 -> 受控待核；历史旧格式结果仍可正常校验与渲染。"""
    from app.services.luxian_0609.customer_renderer import render_luxian_0609_customer_result
    from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
    from app.services.luxian_0609.discharge_result_mapping import (
        discharge_customer_fact_status_is_valid,
        safe_discharge_customer_display_facts,
        validate_published_discharge_facts,
    )

    # 8a: 有结构化明细 -> 零模型调用
    class NeverCalledClient:
        def __init__(self):
            self.calls = 0

        async def generate(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("structured path must not call model")

    never_client = NeverCalledClient()
    structured_rows = {
        "discharge_record": ({
            "document_id": "d-acc-8a",
            "discharge_medications": [
                {"drug_name": "甲药", "dose": "0.1", "route": "口服", "duration": "每日一次"},
                {"drug_name": "乙药", "dose": "0.1g", "route": "口服", "duration": "每日一次"},
            ],
        },),
        **_prescription_rows("甲药", "乙药"),
    }
    res_8a, final_8a = await _evaluate(structured_rows, llm_client=never_client)
    assert never_client.calls == res_8a.llm_call_count == 0
    assert final_8a["status"] == "non_compliant"
    assert final_8a["customer_display_facts"]["medication_issues"][0]["reason"] == "unit_missing"

    # 8b: 正文引文无法核实（模型返回伪造引文或不含药名的引文）-> 受控待核，不回显伪造原文
    class BadQuoteClient:
        async def generate(self, *_args, **_kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION,
                    "state": "medications_present",
                    "items": [{
                        "drug_name": {"state": "present", "quote": "甲药"},
                        "dose": {
                            "judgement": "unit_missing",
                            "quote": "伪造剂量0.5",
                            "evidence_quote": "伪造上下文：甲药 伪造剂量0.5",
                        },
                        "route": {"state": "present", "quote": "口服"},
                        "medication_time": {"state": "present", "quote": "每日一次"},
                    }],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    order_8b = "出院带药：甲药 0.1g，口服，每日一次。"
    rows_8b = {
        "discharge_record": ({"document_id": "d-acc-8b", "discharge_order": order_8b},),
        **_prescription_rows("甲药"),
    }
    _res_8b, final_8b = await _evaluate(rows_8b, llm_client=BadQuoteClient())
    assert final_8b["status"] == "data_gap"
    assert final_8b["reason_code"] == "semantic_extraction_unresolved"
    facts_8b = final_8b["customer_display_facts"]
    assert facts_8b == {
        "verification_kind": "discharge_medication_extraction_pending",
        "extraction_state": "unknown",
        "pending_medications": [{
            "drug_name": "甲药",
            "field": "dose",
            "reason": "unverified",
            "quote": "甲药",
        }],
    }
    assert "伪造" not in final_8b["findings"]
    assert "无法核实" in final_8b["findings"]

    # 8c: 历史旧格式结果（无 medication_issues / 无 dose_quote / 无 pending_medications）均可正常读取与渲染
    legacy_payloads = [
        (
            "non_compliant",
            {
                "verification_kind": "discharge_medication_completeness_check",
                "medication_count": 2,
                "required_fields": ["drug_name", "dose", "route", "duration"],
                "missing_fields": ["dose"],
            },
        ),
        (
            "non_compliant",
            {
                "verification_kind": "discharge_medication_completeness_check",
                "medication_count": 1,
                "required_fields": ["drug_name", "dose", "route", "duration"],
                "missing_fields": ["dose"],
                "medication_issues": [{
                    "drug_name": "甲药",
                    "field": "dose",
                    "reason": "unit_missing",
                    "quote": "甲药 0.1",
                }],
            },
        ),
        (
            "data_gap",
            {
                "verification_kind": "discharge_medication_extraction_pending",
                "extraction_state": "unknown",
            },
        ),
    ]
    from app.services.luxian_0609.canonical_result_finalizer import finalize_luxian_0609_executor_customer_display_facts
    from app.services.qc_workspace.canonical_result_store import validated_customer_explanation
    for status, legacy_facts in legacy_payloads:
        safe = safe_discharge_customer_display_facts(rule_id=RULE, raw=legacy_facts)
        assert safe == legacy_facts
        assert validate_published_discharge_facts(rule_id=RULE, raw=legacy_facts) == legacy_facts
        assert discharge_customer_fact_status_is_valid(rule_id=RULE, status=status, safe_facts=safe)
        finalized, handled = finalize_luxian_0609_executor_customer_display_facts(
            result={
                "rule_id": RULE,
                "status": status,
                "reason_code": "requirement_violated" if status == "non_compliant" else "semantic_extraction_unresolved",
            },
            raw_facts=safe,
        )
        assert handled is True
        assert finalized["status"] == status
        assert finalized["customer_display_facts"] == safe
        validated_facts, _ = validated_customer_explanation(finalized, rule_id=RULE, status=status)
        assert validated_facts == safe
        projected = project_customer_safe_result_item(finalized, hmac_key="unit-test-key")
        assert projected["status"] == status
        assert projected["customer_display_facts"] == safe
        assert projected["findings"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("drug_name", "dose", "expected_status", "expected_reason"),
    [
        ("螺内酯", "20 mng", "non_compliant", "unit_suspect"),
        ("瑞巴派特", "0.1", "non_compliant", "unit_missing"),
        ("螺内酯", "20 mg", "compliant", None),
    ],
)
async def test_route_before_dose_still_classifies_unit_missing_and_unit_suspect(
    drug_name, dose, expected_status, expected_reason,
):
    """复审 #2: 字段顺序为 药名 -> 给药途径 -> 用药剂量 时，20 mng 与 0.1 仍须检出并保留引文。"""
    order = f"药品名称：{drug_name}；给药途径：口服；用药剂量：{dose}；用药时间：每日一次"
    rows = {
        "discharge_record": ({"document_id": "d-order", "discharge_order": order},),
        **_prescription_rows(drug_name),
    }
    _result, final = await _evaluate(rows)
    assert final["status"] == expected_status
    facts = final["customer_display_facts"]
    if expected_reason is None:
        assert facts["missing_fields"] == []
        assert "medication_issues" not in facts
    else:
        assert facts["missing_fields"] == ["dose"]
        issue, = facts["medication_issues"]
        assert issue["drug_name"] == drug_name
        assert issue["field"] == "dose"
        assert issue["reason"] == expected_reason
        assert dose in issue["quote"]
        assert issue["quote"] in order


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order_text",
    [
        "患者拒绝出院带药。",
        "出院带药：患者拒绝出院带药。",
        "无出院带药。",
    ],
)
async def test_review_r3_explicit_no_medications_preserves_affirmative_applicability(order_text):
    """复审 R3 P2: 明确拒药/无带药文本在处方表为空时仍须保留 affirmative_applicability 证据标志。"""
    from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions

    class Client:
        async def generate(self, *_args, **_kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION, "state": "no_medications", "items": [],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({
            "document_id": "d-affirm-refuse",
            "record_content": "出院情况：好转。" + order_text,
            "discharge_order": order_text,
        },),
        "outpat_presc": (),
        "inpat_drug_order": (),
    }
    snapshot, materials = _session(rows)
    outcome = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=(RULE,),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=(RULE,),
        llm_client=Client(),
    )
    reduced, = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=(RULE,),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    assert reduced.final_state.value == "not_applicable"
    assert outcome.decisions[0].affirmative_applicability is True


@pytest.mark.asyncio
async def test_independent_review_p0_empty_or_overlong_drug_name_never_false_compliant():
    """复审 P0: 结构化药名为空或超长（>160字）时仍须记录 missing_fields，不得误判合规。"""
    empty_name_rows = {
        "discharge_record": ({
            "document_id": "d-p0-empty",
            "discharge_medications": [{"drug_name": "", "dose": "10mg", "route": "口服", "duration": "每日一次"}],
        },),
    }
    _res1, final1 = await _evaluate(empty_name_rows)
    assert final1["status"] == "non_compliant"
    assert "drug_name" in final1["customer_display_facts"]["missing_fields"]

    long_name = "超长合成药名" * 30  # 180 chars > 160
    overlong_rows = {
        "discharge_record": ({
            "document_id": "d-p0-long",
            "discharge_medications": [{"drug_name": long_name, "dose": "", "route": "口服", "duration": "每日一次"}],
        },),
    }
    _res2, final2 = await _evaluate(overlong_rows)
    assert final2["status"] == "non_compliant"
    assert final2["customer_display_facts"]["missing_fields"] == ["dose"]
    assert "medication_issues" not in final2["customer_display_facts"]


@pytest.mark.asyncio
async def test_independent_review_p1_dose_quote_never_stitches_spec_unit_across_gap():
    """复审 P1: 模型把“每次0.1(10mg/片)”幻觉拼成“每次0.1mg”时，不得通过间隔还原放行，须降级待核。"""
    order = "出院带药：药物甲 每次0.1(10mg/片)，每日一次，口服。"

    class HallucinatingClient:
        async def generate(self, *_args, **_kwargs):
            return {
                "choices": [{"message": {"content": json.dumps({
                    "schema_version": SCHEMA_VERSION,
                    "state": "medications_present",
                    "items": [{
                        "drug_name": {"state": "present", "quote": "药物甲"},
                        "dose": {
                            "judgement": "complete",
                            "quote": "每次0.1mg",
                            "evidence_quote": "药物甲 每次0.1(10mg/片)，每日一次，口服",
                        },
                        "route": {"state": "present", "quote": "口服"},
                        "medication_time": {"state": "present", "quote": "每日一次"},
                    }],
                }, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    rows = {
        "discharge_record": ({"document_id": "d-p1-stitch", "discharge_order": order},),
        **_prescription_rows("药物甲"),
    }
    _res, final = await _evaluate(rows, llm_client=HallucinatingClient())
    assert final["status"] == "data_gap"
    assert final["reason_code"] == "semantic_extraction_unresolved"
    assert final["customer_display_facts"]["pending_medications"] == [{
        "drug_name": "药物甲",
        "field": "dose",
        "reason": "unverified",
        "quote": "药物甲",
    }]
    assert "每次0.1mg" not in final["findings"]


def test_independent_review_p2_structured_typo_not_masked_by_separate_unit():
    """复审 P2: 结构化剂量本身含错拼单位（20 mmg）时，即使另有 dose_unit=mg 也不得放行。"""
    from app.services.luxian_0609.extended_document.discharge_medication_details import medication_gaps

    missing, issues = medication_gaps([
        {"drug_name": "药A", "dose": "20 mmg", "dose_unit": "mg", "route": "口服", "duration": "每日一次"},
    ])
    assert missing == ["dose"]
    assert issues[0]["reason"] == "unit_suspect"
    assert issues[0]["dose_quote"] == "20 mmg"


@pytest.mark.asyncio
@pytest.mark.parametrize("dose,judgement,additional_prescriptions", [
    ("0.1", "unit_missing", ()), ("0.1", "unit_missing", ("丙药",)), ("1片", "complete", ()),
])
async def test_written_but_unextracted_drug_is_pending_while_absent_drug_is_reported(
    dose, judgement, additional_prescriptions,
):
    order = f"甲药 {dose}，口服，每日一次；乙药每次0.1g，口服，每日一次。"

    class IncompleteInventory:
        async def generate(self, *_args, **_kwargs):
            payload = {
                "schema_version": SCHEMA_VERSION, "state": "medications_present",
                "items": [{
                    "drug_name": {"state": "present", "quote": "甲药"},
                    "dose": {"judgement": judgement, "quote": dose, "evidence_quote": f"甲药 {dose}"},
                    "route": {"state": "present", "quote": "口服"},
                    "medication_time": {"state": "present", "quote": "每日一次"},
                }],
            }
            return {
                "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }

    _, final = await _evaluate({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},),
        **_prescription_rows("甲药", "乙药", *additional_prescriptions),
    }, llm_client=IncompleteInventory())

    facts = final["customer_display_facts"]
    assert facts["unassessed_drug_names"] == ["乙药"]
    assert "乙药" in final["findings"]
    if judgement == "complete":
        assert final["status"] == "data_gap"
        assert facts["verification_kind"] == "discharge_medication_extraction_pending"
    else:
        assert final["status"] == "non_compliant"
        assert facts["missing_drug_names"] == list(additional_prescriptions)
        assert [(issue["drug_name"], issue["reason"]) for issue in facts["medication_issues"]] == [
            ("甲药", "unit_missing")
        ]


def test_unextracted_rx_uses_actual_alias_and_ignores_name_inside_another_known_drug():
    from app.services.luxian_0609.extended_document.discharge_family import (
        _FormalDischargeMedication, _reconcile_formal_discharge_medications,
    )

    prescriptions = (
        _FormalDischargeMedication("复方合成药片", ("复方合成药片",)),
        _FormalDischargeMedication("合成药片", ("合成药片",)),
        _FormalDischargeMedication("通用名称肠溶片(20mg)", ("通用名称肠溶片(20mg)", "商品名称片")),
    )
    missing, unassessed = _reconcile_formal_discharge_medications(
        [_medication("复方合成药片")], prescriptions, ["出院带药：复方合成药片、商品名称片。"],
    )
    assert list(missing) == ["合成药片"]
    assert list(unassessed) == ["商品名称片"]
