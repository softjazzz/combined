"""指定历史批量任务的单病历只读结果接口回归（GET /workspace/batch-jobs/{job_id}/records/{record_ref}/result）。

验证：
1. 83 项完整病例（零确定问题，52 正式启用 + 31 暂停占位）按 Envelope 读回完整结果与权威计数；
2. 82 项缺 1 条、81 项缺 2 条部分完成病例按本轮 saved_partial_task 读回已保存项与失败规则及受控原因；
3. 同一患者出现更新任务 B 后，读任务 A 仍严格返回 A 的结果，绝不静默切换为 B；
4. 越权账号、非本轮病例返回 404；受限演示账号裁剪 items 同时保留权威计数。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.routers import qc_sichuan
from app.services.case_identity import CaseRef
from app.services.custom_qc_workspace_service import (
    LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS,
    LUXIAN_0609_RULE_SET_KEY,
    RULE_SET_VERSION,
    CustomQCWorkspaceService,
    _record_result_envelopes_table,
)
from app.services.luxian_0609_result_schema import CUSTOMER_SCHEMA_VERSION
from app.services.luxian_0609.phase_scope import (
    build_luxian_0609_pending_definition_result,
    load_luxian_0609_phase_scope,
    partition_luxian_0609_rule_scope,
)
from app.services.qc_workspace.canonical_result_store import (
    CANONICAL_RESULT_DELIVERY_MODE,
    RECORD_RESULT_ENVELOPE_SCHEMA,
    keyed_ref,
)


SYNTHETIC_KEY = "synthetic-job-record-result-key"


def _request(trace: str) -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(trace_id=trace))


def _make_rule_item(
    *,
    ref: CaseRef,
    rule_id: str,
    status: str,
    record_ref: str,
) -> dict:
    if status == "not_executed":
        base = dict(
            build_luxian_0609_pending_definition_result(
                rule_id,
                pending_reason_code="event_quality_control_paused_current_release",
                allow_missing_frozen_reason=True,
            )
        )
        base.update(
            {
                "institute_id": ref.institute_id,
                "patient_id": ref.patient_id,
                "visit_id": ref.visit_id,
                "record_id": ref.visit_id,
                "record_ref": record_ref,
                "canonical_status": "not_executed",
                "is_confirmed_issue": False,
                "conclusion": base.get("findings") or "规则暂未启用",
            }
        )
        return base
    conclusion = "发现明确质控问题" if status == "non_compliant" else "未发现明确质控问题"
    return {
        "schema_version": CUSTOMER_SCHEMA_VERSION,
        "rule_id": rule_id,
        "rule_code": rule_id,
        "rule_name": f"合成规则-{rule_id}",
        "institute_id": ref.institute_id,
        "patient_id": ref.patient_id,
        "visit_id": ref.visit_id,
        "record_id": ref.visit_id,
        "record_ref": record_ref,
        "status": status,
        "result_status": status,
        "canonical_status": status,
        "is_compliant": status == "compliant",
        "is_confirmed_issue": status == "non_compliant",
        "conclusion": conclusion,
        "findings": conclusion,
        "suggestion": "请核对病历记录" if status == "non_compliant" else "无需处理。",
        "reason_code": "requirement_violated" if status == "non_compliant" else "requirement_satisfied",
        "criterion_results": (
            [
                {
                    "criterion_id": "course_evolution",
                    "kind": "completeness",
                    "status": "failed",
                    "reason_code": "requirement_violated",
                }
            ]
            if status == "non_compliant"
            else []
        ),
        "evidence": (
            [{"source_ref": "src_000000000000000000000001", "source_type": "discharge_record", "quote": "合成摘录"}]
            if status == "non_compliant"
            else []
        ),
    }


def _setup_workspace(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'job_record_result.db'}")
    envelope_table = _record_result_envelopes_table()
    envelope_table.create(engine, checkfirst=True)
    SessionLocal = sessionmaker(bind=engine)

    entries = [
        entry
        for entry in load_luxian_0609_phase_scope()
        if entry.catalog_registered and entry.rule_id not in LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS
    ]
    enabled_tuple, paused_tuple = partition_luxian_0609_rule_scope(entry.rule_id for entry in entries)
    # 冻结成与现场一致的 83 项客户可见规则（52 正式启用 + 31 暂停占位）
    enabled_rules = list(enabled_tuple)[:52]
    paused_rules = list(paused_tuple)[:31]
    all_rules = [*enabled_rules, *paused_rules]
    assert len(enabled_rules) == 52
    assert len(paused_rules) == 31
    assert len(all_rules) == 83

    ref_full = CaseRef("SYN-HOSP", "P-FULL", "V-FULL")
    ref_part1 = CaseRef("SYN-HOSP", "P-PART1", "V-PART1")
    ref_part2 = CaseRef("SYN-HOSP", "P-PART2", "V-PART2")
    ref_other = CaseRef("SYN-HOSP", "P-OUTSIDE", "V-OUTSIDE")

    rref_full = keyed_ref("rec", ref_full.as_key(), hmac_key=SYNTHETIC_KEY)
    rref_part1 = keyed_ref("rec", ref_part1.as_key(), hmac_key=SYNTHETIC_KEY)
    rref_part2 = keyed_ref("rec", ref_part2.as_key(), hmac_key=SYNTHETIC_KEY)
    rref_other = keyed_ref("rec", ref_other.as_key(), hmac_key=SYNTHETIC_KEY)

    fail_rule_1 = enabled_rules[0]
    fail_rule_2 = enabled_rules[1]
    confirmed_issue_rule = "LX0609-08-01-05" if "LX0609-08-01-05" in enabled_rules else enabled_rules[2]

    # 83 项完整病例（零确定问题）写入 Canonical Envelope
    full_items = [
        _make_rule_item(ref=ref_full, rule_id=rid, status="compliant", record_ref=rref_full)
        for rid in enabled_rules
    ] + [
        _make_rule_item(ref=ref_full, rule_id=rid, status="not_executed", record_ref=rref_full)
        for rid in paused_rules
    ]
    envelope_payload = {
        "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
        "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
        "job_id": "job-a",
        "root_job_id": "job-a",
        "visit_id": ref_full.visit_id,
        "record_id": ref_full.visit_id,
        "record_ref": rref_full,
        "items": [
            {k: v for k, v in item.items() if k not in {"institute_id", "patient_id", "visit_id", "record_id"}}
            for item in full_items
        ],
    }
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(
            envelope_table.insert().values(
                id="env-full-a",
                job_id="job-a",
                root_job_id="job-a",
                created_by="manager-1",
                record_id=ref_full.visit_id,
                institute_id=ref_full.institute_id,
                patient_id=ref_full.patient_id,
                visit_id=ref_full.visit_id,
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=RULE_SET_VERSION,
                envelope_json=json.dumps(envelope_payload, ensure_ascii=False),
                result_count=len(full_items),
                created_at=now,
                updated_at=now,
            )
        )
        # 同患者更新轮次 job-b 的 Envelope（带 1 条确定问题，用于验证读 job-a 不会静默切到 job-b）
        newer_items = [dict(item) for item in envelope_payload["items"]]
        newer_items[0]["status"] = "non_compliant"
        newer_items[0]["result_status"] = "non_compliant"
        newer_items[0]["canonical_status"] = "non_compliant"
        newer_items[0]["is_confirmed_issue"] = True
        conn.execute(
            envelope_table.insert().values(
                id="env-full-b",
                job_id="job-b",
                root_job_id="job-b",
                created_by="manager-1",
                record_id=ref_full.visit_id,
                institute_id=ref_full.institute_id,
                patient_id=ref_full.patient_id,
                visit_id=ref_full.visit_id,
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=RULE_SET_VERSION,
                envelope_json=json.dumps(
                    {**envelope_payload, "job_id": "job-b", "root_job_id": "job-b", "items": newer_items},
                    ensure_ascii=False,
                ),
                result_count=len(newer_items),
                created_at=now,
                updated_at=now,
            )
        )

    # 82 项缺 1 条（含 1 条确定问题）、81 项缺 2 条（零确定问题）保存在 job-a 顶层 items/failed_records
    part1_items = [
        _make_rule_item(
            ref=ref_part1,
            rule_id=rid,
            status="non_compliant" if rid == confirmed_issue_rule else "compliant",
            record_ref=rref_part1,
        )
        for rid in enabled_rules
        if rid != fail_rule_1
    ] + [
        _make_rule_item(ref=ref_part1, rule_id=rid, status="not_executed", record_ref=rref_part1)
        for rid in paused_rules
    ]
    part2_items = [
        _make_rule_item(ref=ref_part2, rule_id=rid, status="compliant", record_ref=rref_part2)
        for rid in enabled_rules
        if rid not in {fail_rule_1, fail_rule_2}
    ] + [
        _make_rule_item(ref=ref_part2, rule_id=rid, status="not_executed", record_ref=rref_part2)
        for rid in paused_rules
    ]

    job_a = {
        "id": "job-a",
        "draft_id": "sichuan-rule-library",
        "created_by": "manager-1",
        "job_kind": "rule_set_batch",
        "status": "failed",
        "filters": {
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": RULE_SET_VERSION,
            "rule_ids": enabled_rules,
            "selected_rule_ids": all_rules,
            "customer_rule_ids": all_rules,
            "execution_rule_ids": enabled_rules,
            "paused_customer_rule_ids": paused_rules,
            "customer_rule_count": 83,
            "execution_rule_count": 52,
            "record_refs": [ref_full.as_dict(), ref_part1.as_dict(), ref_part2.as_dict()],
        },
        "summary": {
            "execution_status": "partial_failed",
            "rule_results": [],
            "execution_rule_count": 52,
        },
        "items": [*part1_items, *part2_items],
        "failed_records": [
            {
                **ref_part1.as_dict(),
                "rule_id": fail_rule_1,
                "reason_code": "model_invalid_output",
                "error_category": "model_output",
                "error_phase": "evaluate_document",
                "retryable": False,
            },
            {
                **ref_part2.as_dict(),
                "rule_id": fail_rule_1,
                "reason_code": "model_invalid_output",
                "error_category": "model_output",
                "error_phase": "evaluate_document",
                "retryable": False,
            },
            {
                **ref_part2.as_dict(),
                "rule_id": fail_rule_2,
                "reason_code": "model_transport_error",
                "error_category": "model_connection",
                "error_phase": "evaluate_document",
                "retryable": True,
            },
        ],
    }

    service = object.__new__(CustomQCWorkspaceService)
    service._record_result_envelope_table = envelope_table

    def fake_get_batch_job(*, job_id: str, created_by=None):
        if job_id != "job-a":
            return None
        if created_by is not None and created_by != "manager-1":
            return None
        return job_a

    def fake_list_case_refs(*, job_id: str, limit: int = 500):
        # 仅返回已有 Envelope 的完整病例，复现 74+20 场景
        return [ref_full] if job_id == "job-a" else []

    def fake_collect_records(**kwargs):
        return [
            {**row, "mr_no": f"MR-{row['visit_id']}", "department": "合成科"}
            for row in kwargs.get("record_refs") or []
        ]

    service.get_batch_job = fake_get_batch_job
    service.list_record_result_case_refs = fake_list_case_refs
    service.collect_records = fake_collect_records

    orig_method = CustomQCWorkspaceService.get_batch_job_luxian_0609_record_result

    def bound_get_record_result(*, job, ref, projection_key=None):
        return orig_method(
            service,
            job=job,
            ref=ref,
            projection_key=projection_key,
            session_factory=SessionLocal,
        )

    service.get_batch_job_luxian_0609_record_result = bound_get_record_result
    return SimpleNamespace(
        service=service,
        refs=(rref_full, rref_part1, rref_part2, rref_other),
        failed_rule_ids=(fail_rule_1, fail_rule_2),
    )


@pytest.mark.asyncio
async def test_batch_job_record_result_reads_83_82_81_cases_and_isolates_job_and_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    env = _setup_workspace(tmp_path)
    rref_full, rref_part1, rref_part2, rref_other = env.refs
    fail_rule_1, fail_rule_2 = env.failed_rule_ids

    from app.services.qc_workspace import batch_record_identity

    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: env.service)
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(batch_record_identity, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)

    manager = {"id": "manager-1", "roles": ["qc_manager"], "is_demo_account": False}

    # 0. record-identities 必须合并 Envelope 与冻结范围，返回全部 3 份（不丢 2 份部分完成病例）
    id_resp = await qc_sichuan.get_workspace_batch_job_record_identities(
        request=_request("identities"), job_id="job-a", current_user=manager,
    )
    assert [row["record_ref"] for row in id_resp["data"]["items"]] == [rref_full, rref_part1, rref_part2]

    # 1. 83 项完整病例（零确定问题），且即使存在 job-b 仍只读 job-a
    full_resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("full"), job_id="job-a", record_ref=rref_full, current_user=manager,
    )
    full_data = full_resp["data"]
    assert full_data["job_id"] == "job-a"
    assert full_data["record_ref"] == rref_full
    assert full_data["is_complete"] is True
    assert full_data["expected_rule_count"] == 83
    assert full_data["execution_rule_count"] == 52
    assert full_data["result_rule_count"] == 83
    assert full_data["executable_result_count"] == 52
    assert full_data["paused_placeholder_count"] == 31
    assert full_data["confirmed_issue_count"] == 0
    assert full_data["failed_rule_count"] == 0
    assert len(full_data["items"]) == 83

    # 2. 82 项缺 1 条的部分完成病例
    p1_resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("p1"), job_id="job-a", record_ref=rref_part1, current_user=manager,
    )
    p1_data = p1_resp["data"]
    assert p1_data["job_id"] == "job-a"
    assert p1_data["is_complete"] is False
    assert p1_data["result_rule_count"] == 82
    assert p1_data["executable_result_count"] == 51
    assert p1_data["paused_placeholder_count"] == 31
    assert p1_data["confirmed_issue_count"] == 1
    assert p1_data["failed_rule_count"] == 1
    assert p1_data["failed_rules"][0]["rule_id"] == fail_rule_1
    assert p1_data["failed_rules"][0]["reason_code"] == "model_invalid_output"
    assert p1_data["failed_rules"][0]["error_category"] == "model_output"

    # 3. 81 项缺 2 条的部分完成病例
    p2_resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("p2"), job_id="job-a", record_ref=rref_part2, current_user=manager,
    )
    p2_data = p2_resp["data"]
    assert p2_data["job_id"] == "job-a"
    assert p2_data["is_complete"] is False
    assert p2_data["result_rule_count"] == 81
    assert p2_data["executable_result_count"] == 50
    assert p2_data["paused_placeholder_count"] == 31
    assert p2_data["confirmed_issue_count"] == 0
    assert p2_data["failed_rule_count"] == 2
    assert {row["rule_id"] for row in p2_data["failed_rules"]} == {fail_rule_1, fail_rule_2}

    # 4. 受限演示账号：裁剪 items 仅剩确定问题，同时保留权威计数与失败规则受控原因
    demo = {"id": "manager-1", "roles": ["qc_manager"], "is_demo_account": True}
    demo_resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("demo"), job_id="job-a", record_ref=rref_part1, current_user=demo,
    )
    demo_data = demo_resp["data"]
    assert len(demo_data["items"]) == 1
    assert demo_data["result_rule_count"] == 82
    assert demo_data["executable_result_count"] == 51
    assert demo_data["failed_rule_count"] == 1

    # 5. 非本轮病例或越权用户 -> 404
    with pytest.raises(HTTPException) as missing_ref:
        await qc_sichuan.get_workspace_batch_job_record_result(
            request=_request("missing"), job_id="job-a", record_ref=rref_other, current_user=manager,
        )
    assert missing_ref.value.status_code == 404

    monkeypatch.setattr(qc_sichuan, "_resolve_shared_sample_pool_latest_job", lambda **kwargs: None)
    with pytest.raises(HTTPException) as denied_user:
        await qc_sichuan.get_workspace_batch_job_record_result(
            request=_request("denied"), job_id="job-a", record_ref=rref_full,
            current_user={"id": "intruder", "roles": ["qc_manager"]},
        )
    assert denied_user.value.status_code == 404
