"""运行中与终末任务使用同一材料解释，异常结束不污染历史读回。"""

import asyncio

import pytest

from app.services.luxian_0609 import LUXIAN_0609_RULE_SET_KEY
from app.services.material_review_poc import material_review_active, reviewing_material
from app.services.sichuan_qc_service import SichuanQCService


@pytest.mark.asyncio
@pytest.mark.parametrize("bundle", [False, True])
async def test_material_case_scope_isolated_at_both_production_entries(bundle):
    service = SichuanQCService()

    class StopBeforeReading(Exception):
        pass

    async def check(enabled):
        def stop():
            assert material_review_active() is enabled
            assert reviewing_material("LX0609-06-04-01") is enabled
            raise StopBeforeReading()

        kwargs = dict(rule_set_key=LUXIAN_0609_RULE_SET_KEY if enabled else "", cancellation_check=stop)
        with pytest.raises(StopBeforeReading):
            if bundle:
                await service.evaluate_running_final_bundle_input({"scene": "final", "visit_id": "V"}, **kwargs)
            else:
                await service._evaluate_rules_orchestrated(
                    document_id="V", content="", document_type="入院记录", rules=[], **kwargs
                )
        assert not material_review_active()

    await asyncio.gather(check(True), check(False))
    assert not material_review_active()


@pytest.mark.parametrize("source, fields", [
    ("crisis_value_record", {"document_status": "已作废", "disposition_time": "2026-06-01 12:00:00"}),
    ("labtest_master", {"sample_datetime": "2026-06-01 09:30:00"}),
    ("exam_item_report", {"exam_no": "R1", "item_id": "I1", "order_id": "O1"}),
    ("labtest_item_report", {"report_status": "撤回", "result_status": "已撤回", "document_status": "已作废"}),
])
def test_capture_keeps_available_identity_and_status_without_business_scope(monkeypatch, source, fields):
    from test_cache_rule_input_adapters import KEYS, install, read

    assert not material_review_active()
    install(monkeypatch, {source: [{**KEYS, "document_id": "D1", **fields}]})
    result = read(source)
    assert len(result.rows) == 1
    assert {k: result.rows[0][k] for k in fields} == fields
