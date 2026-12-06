from __future__ import annotations

import copy
import json

from app.services.qc_workspace.batch_job_payload_compaction import (
    compact_batch_job_storage_payload,
    hydrate_batch_job_storage_payload,
)
from app.services.qc_workspace.partial_record_read import SavedPartialRecordBatch


def _synthetic_input_profile(visit_id: str) -> dict:
    return {
        "schema_version": "luxian_0609_input_profile_v1",
        "visit_id": visit_id,
        "document_count": 42,
        "primary_text_char_count": 32000,
        "source_table_counts": {f"table_{i}": i for i in range(40)},
        "source_table_text_lengths": {f"table_{i}": i * 500 for i in range(40)},
        "family_profiles": {
            f"family_{i}": {"document_count": i, "text_char_count": i * 1000}
            for i in range(8)
        },
    }


def _build_realistic_payload(record_count: int = 3, rule_count: int = 20):
    items = []
    rule_results = []
    perf_results = []
    for r_idx in range(1, rule_count + 1):
        rule_id = f"LX0609-01-01-{r_idx:02d}"
        rr_items = []
        for rec_idx in range(1, record_count + 1):
            visit_id = f"V{rec_idx:03d}"
            input_profile = _synthetic_input_profile(visit_id)
            perf = {
                "schema_version": "luxian_0609_rule_perf_v1",
                "rule_id": rule_id,
                "rule_code": rule_id,
                "record_id": visit_id,
                "visit_id": visit_id,
                "final_status": "compliant",
                "duration_seconds": 0.12,
                "tokens_total": 100,
                "input_profile": copy.deepcopy(input_profile),
            }
            trace = {"source_rule_id": rule_id, "postprocess_reason": "ok"}
            item = {
                "rule_id": rule_id,
                "rule_code": rule_id,
                "rule_name": f"合成规则{r_idx}",
                "institute_id": "INST1",
                "patient_id": f"P{rec_idx:03d}",
                "visit_id": visit_id,
                "record_id": visit_id,
                "status": "compliant",
                "customer_display_facts": {"checked": True},
                "diagnostic_trace": copy.deepcopy(trace),
                "performance_profile": copy.deepcopy(perf),
                "metadata": {
                    "executor_type": "program",
                    "luxian_0609_input_profile": copy.deepcopy(input_profile),
                    "performance_profile": copy.deepcopy(perf),
                    "diagnostic_trace": copy.deepcopy(trace),
                },
            }
            items.append(item)
            rr_items.append(copy.deepcopy(item))
            perf_results.append(copy.deepcopy(perf))
        rule_results.append(
            {
                "id": f"rr-{r_idx}",
                "job_id": "job-1",
                "rule_code": rule_id,
                "rule_name": f"合成规则{r_idx}",
                "status": "completed",
                "items": rr_items,
                "total_records": record_count,
                "success_count": record_count,
                "failed_count": 0,
            }
        )

    summary = {
        "rule_count": rule_count,
        "total_records": record_count,
        "rule_results": rule_results,
        "performance_profile": {
            "schema_version": "luxian_0609_job_perf_v1",
            "tokens_total": record_count * rule_count * 100,
            "input_profile": {
                "schema_version": "luxian_0609_input_perf_summary_v1",
                "record_count": record_count,
            },
            "results": perf_results,
            "slow_results": copy.deepcopy(perf_results[:5]),
        },
        "last_retry_performance_profile": {
            "schema_version": "luxian_0609_job_perf_v1",
            "tokens_total": 500,
            "results": copy.deepcopy(perf_results),
            "slow_results": copy.deepcopy(perf_results[:3]),
        },
    }
    return summary, items


def test_compaction_cuts_storage_bloat_and_hydrates_losslessly() -> None:
    orig_summary, orig_items = _build_realistic_payload(record_count=3, rule_count=20)
    snapshot_summary = copy.deepcopy(orig_summary)
    snapshot_items = copy.deepcopy(orig_items)

    raw_bytes = len(json.dumps(orig_summary, ensure_ascii=False)) + len(
        json.dumps(orig_items, ensure_ascii=False)
    )
    compact_summary, compact_items = compact_batch_job_storage_payload(
        summary=orig_summary,
        items=orig_items,
        fallback_rule_code="CUSTOMER-RULE-LIBRARY",
    )

    # Non-mutating guarantee
    assert orig_summary == snapshot_summary
    assert orig_items == snapshot_items

    compact_summary_json = json.dumps(compact_summary, ensure_ascii=False)
    compact_items_json = json.dumps(compact_items, ensure_ascii=False)
    compact_bytes = len(compact_summary_json) + len(compact_items_json)

    assert compact_bytes < raw_bytes * 0.25
    assert all("items" not in rr for rr in compact_summary["rule_results"])
    assert "results" not in compact_summary["performance_profile"]
    assert "results" not in compact_summary["last_retry_performance_profile"]
    assert all(
        "input_profile" not in entry
        for entry in compact_summary["performance_profile"]["slow_results"]
    )
    assert all(
        "luxian_0609_input_profile" not in it["metadata"]
        and "performance_profile" not in it["metadata"]
        and "diagnostic_trace" not in it["metadata"]
        and "input_profile" not in it["performance_profile"]
        for it in compact_items
    )

    # Read-time hydration restores rule_results[*]["items"] & performance_profile["results"]
    hydrated = hydrate_batch_job_storage_payload(
        summary=json.loads(compact_summary_json),
        normalized_items=json.loads(compact_items_json),
        include_items=True,
        fallback_rule_code="CUSTOMER-RULE-LIBRARY",
    )
    assert "_storage_compaction" not in hydrated
    assert len(hydrated["rule_results"]) == 20
    assert all(len(rr["items"]) == 3 for rr in hydrated["rule_results"])
    assert all("_items_omitted" not in rr for rr in hydrated["rule_results"])
    assert len(hydrated["performance_profile"]["results"]) == 60
    assert "_results_omitted" not in hydrated["performance_profile"]
    assert hydrated["performance_profile"]["input_profile"]["record_count"] == 3

    # include_items=False keeps summary lightweight without re-attaching items
    hydrated_light = hydrate_batch_job_storage_payload(
        summary=json.loads(compact_summary_json),
        normalized_items=[],
        include_items=False,
        fallback_rule_code="CUSTOMER-RULE-LIBRARY",
    )
    assert all(rr["items"] == [] for rr in hydrated_light["rule_results"])
    assert "results" not in hydrated_light["performance_profile"]


def test_compaction_keeps_rule_results_items_when_top_level_items_do_not_cover_them() -> None:
    summary = {
        "rule_results": [
            {
                "rule_code": "LX0609-01-01-01",
                "items": [{"rule_code": "LX0609-01-01-01", "visit_id": "V1", "status": "compliant"}],
            }
        ]
    }
    compact_summary, _ = compact_batch_job_storage_payload(summary=summary, items=[])
    assert len(compact_summary["rule_results"][0]["items"]) == 1


def test_partial_record_read_remains_compatible_with_compacted_row() -> None:
    orig_summary, orig_items = _build_realistic_payload(record_count=1, rule_count=2)
    compact_summary, compact_items = compact_batch_job_storage_payload(
        summary=orig_summary,
        items=orig_items,
    )
    batch = SavedPartialRecordBatch.from_row(
        {
            "summary_json": json.dumps(compact_summary, ensure_ascii=False),
            "items_json": json.dumps(compact_items, ensure_ascii=False),
            "failed_records_json": "[]",
        }
    )
    assert batch.has_rule_results is True
    assert sum(len(v) for v in batch.items.values()) == 2


def test_parent_summary_compacts_child_performance_profiles() -> None:
    parent_summary = {
        "performance_profile": {
            "children": [
                {
                    "job_id": "child-1",
                    "performance_profile": {
                        "tokens_total": 120,
                        "results": [{"rule_id": "R1", "input_profile": {"x": 1}}],
                        "slow_results": [{"rule_id": "R1", "input_profile": {"x": 1}}],
                    },
                }
            ]
        }
    }
    compact_summary, _ = compact_batch_job_storage_payload(summary=parent_summary, items=None)
    child_perf = compact_summary["performance_profile"]["children"][0]["performance_profile"]
    assert "results" not in child_perf
    assert "input_profile" not in child_perf["slow_results"][0]
    assert child_perf["tokens_total"] == 120


def test_performance_results_dropped_even_when_paused_items_lack_per_item_profile() -> None:
    summary, items = _build_realistic_payload(record_count=2, rule_count=3)
    # Simulate paused / native-stripped items without item["performance_profile"]
    items[0].pop("performance_profile", None)
    compact_summary, compact_items = compact_batch_job_storage_payload(
        summary=summary, items=items
    )
    assert "results" not in compact_summary["performance_profile"]
    assert compact_summary["performance_profile"]["_results_omitted"] is True
    hydrated = hydrate_batch_job_storage_payload(
        summary=compact_summary,
        normalized_items=compact_items,
        include_items=True,
    )
    assert len(hydrated["performance_profile"]["results"]) == len(items) - 1


def test_h3_row_to_batch_job_include_items_false_preserves_list_summaries_and_rule_items() -> None:
    """Codex H3: compacted rows read with include_items=False must retain exact rule_results[*].items parity."""
    import json
    from app.routers.qc_sichuan import _compact_workspace_summary
    from app.services.custom_qc_workspace_service import _row_to_batch_job

    summary, items = _build_realistic_payload(record_count=2, rule_count=2)
    items[0]["status"] = "non_compliant"
    items[0]["findings"] = "缺少关键检查记录"
    summary["rule_results"][0]["items"][0]["status"] = "non_compliant"
    summary["rule_results"][0]["items"][0]["findings"] = "缺少关键检查记录"

    compact_summary, compact_items = compact_batch_job_storage_payload(
        summary=summary, items=items, fallback_rule_code="CUSTOMER-RULE-LIBRARY"
    )
    base_row = {
        "id": "job-h3",
        "draft_id": "sichuan-rule-library",
        "rule_code": "CUSTOMER-RULE-LIBRARY",
        "rule_name": "测试任务",
        "scene": "final",
        "scope": "final",
        "status": "completed",
        "filters_json": json.dumps({"rule_set_key": "generic_qc_v1"}),
        "record_ids_json": json.dumps(["V0000", "V0001"]),
        "total_records": 2,
        "success_count": 2,
        "failed_count": 0,
    }
    uncompacted_job = _row_to_batch_job(
        {**base_row, "summary_json": json.dumps(summary), "items_json": json.dumps(items)},
        include_items=False,
    )
    compacted_job = _row_to_batch_job(
        {
            **base_row,
            "summary_json": json.dumps(compact_summary),
            "items_json": json.dumps(compact_items),
        },
        include_items=False,
    )

    assert uncompacted_job["items"] == []
    assert compacted_job["items"] == []
    assert [len(rr["items"]) for rr in compacted_job["rule_results"]] == [
        len(rr["items"]) for rr in uncompacted_job["rule_results"]
    ]
    uncompacted_list_summary = _compact_workspace_summary(
        uncompacted_job["summary"], uncompacted_job["rule_results"]
    )
    compacted_list_summary = _compact_workspace_summary(
        compacted_job["summary"], compacted_job["rule_results"]
    )
    assert compacted_list_summary["history_issue_summaries"] == uncompacted_list_summary["history_issue_summaries"]
    assert len(compacted_list_summary["history_issue_summaries"]) >= 1
