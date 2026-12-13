"""抗菌药单条补跑和组合执行的来源依赖及证据归属。"""

import pytest

from app.services.luxian_0609.extended_document import antimicrobial_family as family
from tests.unit.test_arch_gov_batch4_antimicrobial_family import _ForbidLLMClient, _session
from tests.unit.test_luxian_0609_05_01_04_key_catalog_trigger import (
    _linezolid_caspofungin_orders,
    _pre_drug_culture_rows,
)


_SUPPORT = {"inpat_drug_order", "consultation_record", "senior_course_record"}
_EFFECT = _SUPPORT | {"daily_course_record"}
_LABS = {"labtest_master", "labtest_item_report"}
_SPECIMEN = _LABS | {"inpat_drug_order", "inpat_nondrug_order"}
_REASON = _EFFECT | _LABS | {
    "first_course_record", "transfer_in_record", "inpat_registration",
    "surgery_record", "anesthesia_record",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("suffixes", "expected"), [
    (("02",), _REASON),
    (("03",), _EFFECT),
    (("04",), _SPECIMEN),
    (("05",), _REASON),
    (("06",), _SUPPORT),
    (("06", "04"), _SUPPORT | _SPECIMEN),
    (("02", "03", "04", "05", "06"), _REASON | _SPECIMEN),
])
async def test_selected_drug_rules_read_only_their_sources_once(
    suffixes: tuple[str, ...], expected: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot, materials = _session({
        "inpat_drug_order": _linezolid_caspofungin_orders(),
        "labtest_master": _pre_drug_culture_rows(),
        "evaluation_context.horizon": ({"horizon_date": "2026-06-04"},),
    })
    original = family._source_rows
    seen: list[str] = []

    def read(store, key, *, cache):
        assert key in expected, f"读取无关来源 {key}"
        seen.append(key)
        return original(store, key, cache=cache)

    monkeypatch.setattr(family, "_source_rows", read)
    rules = tuple(f"LX0609-05-01-{suffix}" for suffix in suffixes)

    async def execute(selected):
        return await family.execute_antimicrobial_family(
            rule_ids=selected, evidence_snapshot=snapshot, evidence_materials=materials,
            llm_client=_ForbidLLMClient(),
        )

    outcome = await execute(rules)
    assert sorted(seen) == sorted(expected)
    assert tuple(d.rule_id for d in outcome.decisions) == rules
    if "04" in suffixes:
        decision = outcome.decisions[suffixes.index("04")]
        assert decision.qc_direction.value == "satisfied"
        assert decision.fact_refs
    if len(rules) > 1:
        # 合跑不能改变单独执行的结论、证据引用或展示事实。
        singles = [await execute((rule,)) for rule in rules]
        assert outcome.decisions == tuple(result.decisions[0] for result in singles)
        assert outcome.display_facts == tuple(item for result in singles for item in result.display_facts)
