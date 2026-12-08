"""核对缺引文补核对 068 最终判定、医生文案及证据的影响。"""

import pytest

from tests.unit.test_discharge_approval_passages import RULE, PassageClient
from tests.unit.test_luxian_0609_native_extended_document_execution import (
    _canonical_extended_result, _evaluate_selected,
)


def _item(doc, opinion="unknown", role="unknown", passage=""):
    return dict(local_doc_id=doc, opinion=opinion, role=role, passage_id=passage)


UNKNOWN = _item("doc_01")
MISSING = _item("doc_01", "approved", "senior")
SIBLING = _item("doc_02", "approved", "senior", "doc_02:1")
FIRST_TEXT = "主任医师查看后今日可办理出院。"
SIBLING_TEXT = "上级医师评估后同意今日出院。"


class ScriptedClient(PassageClient):
    def __init__(self, replies):
        super().__init__(replies[0])
        self.replies = replies

    async def generate(self, prompt, **options):
        self.reply = self.replies[len(self.calls)]
        return await super().generate(prompt, **options)


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second", "status", "reason"), [
    ([MISSING], [UNKNOWN], "data_gap", "semantic_extraction_unresolved"),
    ([MISSING, SIBLING], [UNKNOWN], "compliant", "requirement_satisfied"),
    ([MISSING, SIBLING], [_item("doc_01", "approved", "senior", "doc_02:1")],
     "technical_error", "model_invalid_output"),
    ([UNKNOWN], None, "non_compliant", "requirement_violated"),
], ids=["unresolved", "independent-approval", "foreign-reference", "initial-unknown"])
async def test_missing_reference_decision_and_physician_output(first, second, status, reason):
    first_text = FIRST_TEXT if second else "病情平稳，继续观察。"
    rows = [{"document_id": "course-1", "source_version_key": "version-1",
             "record_time": "2026-07-03 08:00:00", "record_content": first_text}]
    if len(first) == 2:
        rows.append({"document_id": "course-2", "source_version_key": "version-2",
                     "record_time": "2026-07-03 09:00:00", "record_content": SIBLING_TEXT})
    replies = [first, second] if second else [first]
    client = ScriptedClient(replies)
    snapshot, materials, result, reduced = await _evaluate_selected(
        (RULE,), {"inpat_registration": ({"patient_status": "出院",
                                          "discharge_datetime": "2026-07-03 12:00:00"},),
                  "daily_course_record": tuple(rows)}, llm_client=client)
    assert reduced[0].final_state.value == status
    assert reduced[0].reason_code == reason
    assert result.llm_call_count == len(client.calls) == len(replies)
    assert result.total_tokens == 10 * len(replies)
    canonical = _canonical_extended_result(rule_id=RULE, snapshot=snapshot, materials=materials,
                                            result=result, reduced=reduced)
    assert canonical["status"] == status
    assert canonical["reason_code"] == reason
    if status == "data_gap":
        assert canonical["is_compliant"] is None
        assert canonical["data_gap_details"]["reason_label"] == "上级医师出院意见待核实"
        assert canonical["missing_fields"] == canonical["missing_sources"] == []
        assert "原文" in canonical["customer_message"]
        display = " ".join(str(canonical.get(key, "")) for key in (
            "findings", "customer_message", "data_gap_details", "suggestion", "customer_display_facts"))
        for unsafe in ("漏写", "合规", "senior_discharge_approval_missing", "doc_01"):
            assert unsafe not in display
        assert all(row.get("evidence_excerpt") != FIRST_TEXT for row in canonical.get("customer_evidence", []))
    elif status == "compliant":
        evidence, = canonical["customer_evidence"]
        assert evidence["source_document_id"] == "version-2"
        assert evidence["evidence_excerpt"] == SIBLING_TEXT
