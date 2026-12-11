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
from sqlalchemy import MetaData, create_engine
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

    # 4. 受限演示账号：裁剪 items 仅剩确定问题，保留授权计数，并在服务端裁去逐规则失败诊断
    demo = {"id": "manager-1", "roles": ["qc_manager"], "is_demo_account": True}
    demo_resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("demo"), job_id="job-a", record_ref=rref_part1, current_user=demo,
    )
    demo_data = demo_resp["data"]
    assert len(demo_data["items"]) == 1
    assert demo_data["result_rule_count"] == 82
    assert demo_data["executable_result_count"] == 51
    assert demo_data["failed_rule_count"] == 1
    assert demo_data["failed_rules"] == []
    assert demo_data["failed_rule_ids"] == []
    assert demo_data["missing_rule_ids"] == []
    assert demo_data["conflicting_rule_ids"] == []

    demo_p2_resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("demo-p2"), job_id="job-a", record_ref=rref_part2, current_user=demo,
    )
    demo_p2_data = demo_p2_resp["data"]
    assert demo_p2_data["items"] == []
    assert demo_p2_data["failed_rule_count"] == 2
    assert demo_p2_data["failed_rules"] == []
    assert demo_p2_data["failed_rule_ids"] == []
    assert demo_p2_data["missing_rule_ids"] == []
    assert demo_p2_data["conflicting_rule_ids"] == []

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


@pytest.mark.asyncio
async def test_batch_job_record_result_customer_text_filter_matches_latest_single_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """新按任务读取接口与既有 latest-result 复用同一 _customer_filtered_saved_text 客户文本过滤。"""
    from app.services import custom_qc_workspace_service as workspace_mod

    engine = create_engine(f"sqlite:///{tmp_path / 'filter_parity.db'}")
    metadata = MetaData()
    jobs_table = workspace_mod._batch_jobs_table(readonly=True).to_metadata(metadata, schema=None)
    envelopes_table = _record_result_envelopes_table().to_metadata(metadata, schema=None)
    metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    monkeypatch.setattr(workspace_mod, "_session", SessionLocal)
    monkeypatch.setattr(workspace_mod, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)

    ref = CaseRef("SYN-HOSP", "P-FILTER-01", "V-FILTER-01")
    rref = keyed_ref("rec", ref.as_key(), hmac_key=SYNTHETIC_KEY)
    rule_id = "LX0609-08-01-05"
    safe_fallback_conclusion = "入院记录一般项目书写规范，未见明确缺项。"
    safe_fallback_suggestion = "继续保持现有病历书写规范。"

    # 主 conclusion 含患者标识（受限文本），备用 summary_text 为安全文案；suggestion 含内部排障词
    filtered_item = _make_rule_item(
        ref=ref, rule_id=rule_id, status="non_compliant", record_ref=rref,
    )
    filtered_item.update(
        {
            "conclusion": f"患者 {ref.patient_id}（{ref.visit_id}）的内部受限描述",
            "findings": f"包含患者号 {ref.patient_id} 的受限 findings",
            "customer_summary": safe_fallback_conclusion,
            "suggestion": f"请核查 patient_id={ref.patient_id} 的内部表字段",
            "customer_recommendation": safe_fallback_suggestion,
        }
    )
    envelope_payload = {
        "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
        "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
        "job_id": "job-filter",
        "root_job_id": "job-filter",
        "visit_id": ref.visit_id,
        "record_id": ref.visit_id,
        "record_ref": rref,
        "items": [
            {k: v for k, v in filtered_item.items() if k not in {"institute_id", "patient_id", "visit_id", "record_id"}}
        ],
    }
    filters = {
        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": RULE_SET_VERSION,
        "rule_ids": [rule_id],
        "scoped_customer_rule_ids": [rule_id],
        "paused_customer_rule_ids": [],
        "gate_only_customer_rule_ids": [],
        "record_refs": [
            {"institute_id": ref.institute_id, "patient_id": ref.patient_id, "visit_id": ref.visit_id}
        ],
    }
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(
            jobs_table.insert().values(
                id="job-filter",
                draft_id="sichuan-rule-library",
                rule_code="LX0609",
                rule_name="合成规则集",
                created_by="manager-1",
                job_kind="rule_set_batch",
                status="completed",
                total_records=1,
                success_count=1,
                failed_count=0,
                record_ids_json=json.dumps([ref.visit_id]),
                filters_json=json.dumps(filters, ensure_ascii=False),
                summary_json=json.dumps({"execution_status": "completed"}, ensure_ascii=False),
                items_json="[]",
                failed_records_json="[]",
                created_at=now,
                finished_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            envelopes_table.insert().values(
                id="env-filter",
                job_id="job-filter",
                root_job_id="job-filter",
                created_by="manager-1",
                record_id=ref.visit_id,
                institute_id=ref.institute_id,
                patient_id=ref.patient_id,
                visit_id=ref.visit_id,
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=RULE_SET_VERSION,
                envelope_json=json.dumps(envelope_payload, ensure_ascii=False),
                result_count=1,
                created_at=now,
                updated_at=now,
            )
        )

    service = CustomQCWorkspaceService.__new__(CustomQCWorkspaceService)
    service._batch_job_table = jobs_table
    service._record_result_envelope_table = envelopes_table
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: service)

    latest_dto = service.build_latest_single_record_result_dto(
        institute_id=ref.institute_id,
        patient_id=ref.patient_id,
        visit_id=ref.visit_id,
        rule_set_key=LUXIAN_0609_RULE_SET_KEY,
        rule_set_version=RULE_SET_VERSION,
        expected_rule_ids=[rule_id],
    )
    job_resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("filter-parity"),
        job_id="job-filter",
        record_ref=rref,
        current_user={"id": "manager-1", "roles": ["qc_manager"], "is_demo_account": False},
    )
    latest_item = latest_dto["items"][0]
    job_item = job_resp["data"]["items"][0]

    for field in ("conclusion", "findings", "suggestion", "source_document", "qc_point"):
        assert job_item.get(field) == latest_item.get(field)
    assert ref.patient_id not in str(job_item.get("conclusion") or "")
    assert ref.patient_id not in str(job_item.get("findings") or "")
    assert ref.patient_id not in str(job_item.get("suggestion") or "")
    assert job_item["conclusion"] == safe_fallback_conclusion
    assert job_item["suggestion"] == safe_fallback_suggestion


@pytest.mark.asyncio
async def test_batch_job_record_result_reads_legacy_material_failure_mixed_batch_without_execution_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """历史混批缺 summary.execution_status（仅有 material_failure）时，完整/部分/取材失败三种病例均可读回。"""
    from app.services import custom_qc_workspace_service as workspace_mod

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy_mixed.db'}")
    metadata = MetaData()
    jobs_table = workspace_mod._batch_jobs_table(readonly=True).to_metadata(metadata, schema=None)
    envelopes_table = _record_result_envelopes_table().to_metadata(metadata, schema=None)
    metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    monkeypatch.setattr(workspace_mod, "_session", SessionLocal)
    monkeypatch.setattr(workspace_mod, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)

    r1 = "LX0609-08-01-05"
    r2 = "LX0609-01-01-02"
    entries = [
        entry
        for entry in load_luxian_0609_phase_scope()
        if entry.catalog_registered and entry.rule_id not in LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS
    ]
    _, paused_tuple = partition_luxian_0609_rule_scope(entry.rule_id for entry in entries)
    r3_paused = paused_tuple[0]
    all_rules = [r1, r2, r3_paused]

    ref_complete = CaseRef("SYN-HOSP", "P-MIX-05", "V-MIX-05")
    ref_partial = CaseRef("SYN-HOSP", "P-MIX-01", "V-MIX-01")
    ref_material = CaseRef("SYN-HOSP", "P-MIX-02", "V-MIX-02")
    rref_complete = keyed_ref("rec", ref_complete.as_key(), hmac_key=SYNTHETIC_KEY)
    rref_partial = keyed_ref("rec", ref_partial.as_key(), hmac_key=SYNTHETIC_KEY)
    rref_material = keyed_ref("rec", ref_material.as_key(), hmac_key=SYNTHETIC_KEY)

    items = [
        _make_rule_item(ref=ref_complete, rule_id=r1, status="non_compliant", record_ref=rref_complete),
        _make_rule_item(ref=ref_complete, rule_id=r2, status="compliant", record_ref=rref_complete),
        _make_rule_item(ref=ref_complete, rule_id=r3_paused, status="not_executed", record_ref=rref_complete),
        _make_rule_item(ref=ref_partial, rule_id=r1, status="non_compliant", record_ref=rref_partial),
        _make_rule_item(ref=ref_partial, rule_id=r3_paused, status="not_executed", record_ref=rref_partial),
    ]
    failures = [
        {
            "institute_id": ref_partial.institute_id,
            "patient_id": ref_partial.patient_id,
            "visit_id": ref_partial.visit_id,
            "record_id": ref_partial.visit_id,
            "rule_id": r2,
            "reason_code": "model_transport_error",
            "error_category": "model_connection",
            "error_phase": "evaluate_document",
            "retryable": True,
        },
        {
            "institute_id": ref_material.institute_id,
            "patient_id": ref_material.patient_id,
            "visit_id": ref_material.visit_id,
            "record_id": ref_material.visit_id,
            "error_phase": "material_capture",
            "material_failure_stage": "capture",
            "reason_code": "material_capture_failed",
        },
    ]
    # 故意不写 execution_status 与 rule_results，严格还原历史混批快照
    legacy_summary = {
        "total_records": 3,
        "processed_records": 3,
        "success_count": 1,
        "failed_count": 2,
        "customer_rule_count": 3,
        "execution_rule_count": 2,
        "failed_rule_count": 1,
        "material_failed_record_count": 1,
        "material_failure": {
            "code": "material_capture_failed",
            "stage": "material_capture",
            "message": "病历材料捕获失败，未开始执行该病历的质控规则。",
        },
    }
    filters = {
        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": RULE_SET_VERSION,
        "rule_ids": [r1, r2],
        "scoped_customer_rule_ids": list(all_rules),
        "paused_customer_rule_ids": [r3_paused],
        "gate_only_customer_rule_ids": [],
        "record_refs": [
            {"institute_id": r.institute_id, "patient_id": r.patient_id, "visit_id": r.visit_id}
            for r in (ref_complete, ref_partial, ref_material)
        ],
    }
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(
            jobs_table.insert().values(
                id="job-legacy-mixed",
                draft_id="sichuan-rule-library",
                rule_code="LX0609",
                rule_name="合成规则集",
                created_by="manager-1",
                job_kind="rule_set_batch",
                status="failed",
                total_records=3,
                success_count=1,
                failed_count=2,
                record_ids_json=json.dumps([r.visit_id for r in (ref_complete, ref_partial, ref_material)]),
                filters_json=json.dumps(filters, ensure_ascii=False),
                summary_json=json.dumps(legacy_summary, ensure_ascii=False),
                items_json=json.dumps(items, ensure_ascii=False),
                failed_records_json=json.dumps(failures, ensure_ascii=False),
                created_at=now,
                finished_at=now,
                updated_at=now,
            )
        )

    service = CustomQCWorkspaceService.__new__(CustomQCWorkspaceService)
    service._batch_job_table = jobs_table
    service._record_result_envelope_table = envelopes_table
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: service)
    manager = {"id": "manager-1", "roles": ["qc_manager"], "is_demo_account": False}

    # 完整病例：不返回 404，is_complete=True，3/3 项可读
    resp_complete = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("mix-complete"), job_id="job-legacy-mixed", record_ref=rref_complete, current_user=manager,
    )
    d_complete = resp_complete["data"]
    assert d_complete["state"] == "ready"
    assert d_complete["data_origin"] == "saved_partial_task"
    assert d_complete["is_complete"] is True
    assert d_complete["result_rule_count"] == len(all_rules)
    assert d_complete["failed_rules"] == []

    # 部分完成病例：2/3 项 + 1 条明确失败规则
    resp_partial = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("mix-partial"), job_id="job-legacy-mixed", record_ref=rref_partial, current_user=manager,
    )
    d_partial = resp_partial["data"]
    assert d_partial["state"] == "ready"
    assert d_partial["data_origin"] == "saved_partial_task"
    assert d_partial["is_complete"] is False
    assert d_partial["result_rule_count"] == 2
    assert d_partial["failed_rule_ids"] == [r2]
    assert d_partial["failed_rule_count"] == 1

    # 取材失败病例：返回结构化 technical_error / material_capture，0 项，非 404
    resp_material = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("mix-material"), job_id="job-legacy-mixed", record_ref=rref_material, current_user=manager,
    )
    d_material = resp_material["data"]
    assert d_material["state"] == "technical_error"
    assert d_material["failure_stage"] == "material_capture"
    assert d_material["reason_code"] == "material_capture_failed"
    assert d_material["is_complete"] is False
    assert d_material["execution_status"] == "failed"
    assert d_material["items"] == []
    assert d_material["result_rule_count"] == 0


@pytest.mark.asyncio
async def test_batch_job_record_result_rejects_duplicate_conflicting_rule_as_incomplete(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """预期规则全齐但同一规则同时存在合规与不合规冲突条目时，绝不能标记为 is_complete=True。"""
    from app.services import custom_qc_workspace_service as workspace_mod

    engine = create_engine(f"sqlite:///{tmp_path / 'dup_conflict.db'}")
    metadata = MetaData()
    jobs_table = workspace_mod._batch_jobs_table(readonly=True).to_metadata(metadata, schema=None)
    envelopes_table = _record_result_envelopes_table().to_metadata(metadata, schema=None)
    metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    monkeypatch.setattr(workspace_mod, "_session", SessionLocal)
    monkeypatch.setattr(workspace_mod, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)

    ref = CaseRef("SYN-HOSP", "P-DUP-01", "V-DUP-01")
    rref = keyed_ref("rec", ref.as_key(), hmac_key=SYNTHETIC_KEY)
    rule_a = "LX0609-08-01-05"
    rule_b = "LX0609-01-01-02"

    # A 同时合规与不合规，B 合规（缺项为 0，但存在重复冲突）
    dup_items = [
        _make_rule_item(ref=ref, rule_id=rule_a, status="compliant", record_ref=rref),
        _make_rule_item(ref=ref, rule_id=rule_a, status="non_compliant", record_ref=rref),
        _make_rule_item(ref=ref, rule_id=rule_b, status="compliant", record_ref=rref),
    ]
    envelope_payload = {
        "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
        "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
        "job_id": "job-dup",
        "root_job_id": "job-dup",
        "visit_id": ref.visit_id,
        "record_id": ref.visit_id,
        "record_ref": rref,
        "items": [
            {k: v for k, v in item.items() if k not in {"institute_id", "patient_id", "visit_id", "record_id"}}
            for item in dup_items
        ],
    }
    filters = {
        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": RULE_SET_VERSION,
        "rule_ids": [rule_a, rule_b],
        "scoped_customer_rule_ids": [rule_a, rule_b],
        "paused_customer_rule_ids": [],
        "gate_only_customer_rule_ids": [],
        "record_refs": [
            {"institute_id": ref.institute_id, "patient_id": ref.patient_id, "visit_id": ref.visit_id}
        ],
    }
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(
            jobs_table.insert().values(
                id="job-dup",
                draft_id="sichuan-rule-library",
                rule_code="LX0609",
                rule_name="合成规则集",
                created_by="manager-1",
                job_kind="rule_set_batch",
                status="completed",
                total_records=1,
                success_count=1,
                failed_count=0,
                record_ids_json=json.dumps([ref.visit_id]),
                filters_json=json.dumps(filters, ensure_ascii=False),
                summary_json=json.dumps({"execution_status": "completed"}, ensure_ascii=False),
                items_json="[]",
                failed_records_json="[]",
                created_at=now,
                finished_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            envelopes_table.insert().values(
                id="env-dup",
                job_id="job-dup",
                root_job_id="job-dup",
                created_by="manager-1",
                record_id=ref.visit_id,
                institute_id=ref.institute_id,
                patient_id=ref.patient_id,
                visit_id=ref.visit_id,
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=RULE_SET_VERSION,
                envelope_json=json.dumps(envelope_payload, ensure_ascii=False),
                result_count=len(dup_items),
                created_at=now,
                updated_at=now,
            )
        )

    service = CustomQCWorkspaceService.__new__(CustomQCWorkspaceService)
    service._batch_job_table = jobs_table
    service._record_result_envelope_table = envelopes_table
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: service)

    resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("dup-conflict"),
        job_id="job-dup",
        record_ref=rref,
        current_user={"id": "manager-1", "roles": ["qc_manager"], "is_demo_account": False},
    )
    data = resp["data"]
    assert data["state"] == "technical_error"
    assert data["reason_code"] == "canonical_result_envelope_invalid"
    assert data["is_complete"] is False
    assert data["items"] == []
    assert data["conflicting_rule_ids"] == [rule_a]


@pytest.mark.asyncio
async def test_batch_job_record_result_enforces_frozen_record_rule_map_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """冻结映射缺本例键或本例只允许 32 项却交付 83 项时，均不得标记结果齐全；完全一致时才为齐全。"""
    from app.services import custom_qc_workspace_service as workspace_mod

    engine = create_engine(f"sqlite:///{tmp_path / 'frozen_scope.db'}")
    metadata = MetaData()
    jobs_table = workspace_mod._batch_jobs_table(readonly=True).to_metadata(metadata, schema=None)
    envelopes_table = _record_result_envelopes_table().to_metadata(metadata, schema=None)
    metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    monkeypatch.setattr(workspace_mod, "_session", SessionLocal)
    monkeypatch.setattr(workspace_mod, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)

    entries = [
        entry
        for entry in load_luxian_0609_phase_scope()
        if entry.catalog_registered and entry.rule_id not in LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS
    ]
    enabled_tuple, paused_tuple = partition_luxian_0609_rule_scope(entry.rule_id for entry in entries)
    enabled_rules = list(enabled_tuple)[:52]
    paused_rules = list(paused_tuple)[:31]
    all_83_rules = [*enabled_rules, *paused_rules]
    allowed_1_enabled = enabled_rules[:1]
    expected_32_rules = [*allowed_1_enabled, *paused_rules]
    assert len(all_83_rules) == 83
    assert len(expected_32_rules) == 32

    ref = CaseRef("SYN-HOSP", "P-SCOPE-01", "V-SCOPE-01")
    rref = keyed_ref("rec", ref.as_key(), hmac_key=SYNTHETIC_KEY)
    other_ref = CaseRef("SYN-HOSP", "P-SCOPE-OTHER", "V-SCOPE-OTHER")

    items_83 = [
        _make_rule_item(ref=ref, rule_id=rid, status="compliant", record_ref=rref)
        for rid in enabled_rules
    ] + [
        _make_rule_item(ref=ref, rule_id=rid, status="not_executed", record_ref=rref)
        for rid in paused_rules
    ]
    items_32 = [
        _make_rule_item(ref=ref, rule_id=rid, status="compliant", record_ref=rref)
        for rid in allowed_1_enabled
    ] + [
        _make_rule_item(ref=ref, rule_id=rid, status="not_executed", record_ref=rref)
        for rid in paused_rules
    ]

    def _insert_case(conn, *, job_id: str, filters: dict, items: list[dict]) -> None:
        now = datetime.now(timezone.utc)
        conn.execute(
            jobs_table.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                rule_code="LX0609",
                rule_name="合成规则集",
                created_by="manager-1",
                job_kind="rule_set_batch",
                status="completed",
                total_records=1,
                success_count=1,
                failed_count=0,
                record_ids_json=json.dumps([ref.visit_id]),
                filters_json=json.dumps(filters, ensure_ascii=False),
                summary_json=json.dumps({"execution_status": "completed"}, ensure_ascii=False),
                items_json="[]",
                failed_records_json="[]",
                created_at=now,
                finished_at=now,
                updated_at=now,
            )
        )
        envelope_payload = {
            "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
            "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
            "job_id": job_id,
            "root_job_id": job_id,
            "visit_id": ref.visit_id,
            "record_id": ref.visit_id,
            "record_ref": rref,
            "items": [
                {k: v for k, v in item.items() if k not in {"institute_id", "patient_id", "visit_id", "record_id"}}
                for item in items
            ],
        }
        conn.execute(
            envelopes_table.insert().values(
                id=f"env-{job_id}",
                job_id=job_id,
                root_job_id=job_id,
                created_by="manager-1",
                record_id=ref.visit_id,
                institute_id=ref.institute_id,
                patient_id=ref.patient_id,
                visit_id=ref.visit_id,
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=RULE_SET_VERSION,
                envelope_json=json.dumps(envelope_payload, ensure_ascii=False),
                result_count=len(items),
                created_at=now,
                updated_at=now,
            )
        )

    base_filters = {
        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": RULE_SET_VERSION,
        "rule_ids": enabled_rules,
        "scoped_customer_rule_ids": all_83_rules,
        "paused_customer_rule_ids": paused_rules,
        "gate_only_customer_rule_ids": [],
        "record_refs": [
            {"institute_id": ref.institute_id, "patient_id": ref.patient_id, "visit_id": ref.visit_id}
        ],
    }
    with engine.begin() as conn:
        # 1. 冻结映射缺本例键（仅含 other_ref）
        _insert_case(
            conn,
            job_id="job-scope-missing-key",
            filters={**base_filters, "record_rule_map": {other_ref.as_key(): allowed_1_enabled}},
            items=items_83,
        )
        # 2. 冻结映射只允许 32 项（1 启用 + 31 暂停），但信封包含 83 项
        _insert_case(
            conn,
            job_id="job-scope-32-vs-83",
            filters={**base_filters, "record_rule_map": {ref.as_key(): allowed_1_enabled}},
            items=items_83,
        )
        # 3. 冻结映射允许 32 项，信封交付严格一致的 32 项
        _insert_case(
            conn,
            job_id="job-scope-32-exact",
            filters={**base_filters, "record_rule_map": {ref.as_key(): allowed_1_enabled}},
            items=items_32,
        )
        # 4. 历史冻结规则清单完全缺失（移除 scoped_customer_rule_ids / rule_ids / paused / gate_only）
        _insert_case(
            conn,
            job_id="job-scope-missing-list",
            filters={
                "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": RULE_SET_VERSION,
                "record_refs": base_filters["record_refs"],
            },
            items=items_83,
        )
        # 5. 顶层冻结规则清单类型非法（rule_ids 为非列表字符串）
        _insert_case(
            conn,
            job_id="job-scope-corrupt-rule-ids",
            filters={
                "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": RULE_SET_VERSION,
                "rule_ids": "LX0609-01-01-01",
                "record_refs": base_filters["record_refs"],
            },
            items=items_83,
        )
        # 6. paused_customer_rule_ids 类型损坏为整数 1（不得抛出 TypeError 500）
        _insert_case(
            conn,
            job_id="job-scope-corrupt-paused-int",
            filters={
                "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": RULE_SET_VERSION,
                "rule_ids": enabled_rules,
                "paused_customer_rule_ids": 1,
                "gate_only_customer_rule_ids": [],
                "record_refs": base_filters["record_refs"],
            },
            items=items_83,
        )
        # 7. gate_only_customer_rule_ids 类型损坏为整数 1（不得抛出 TypeError 500）
        _insert_case(
            conn,
            job_id="job-scope-corrupt-gate-int",
            filters={
                "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": RULE_SET_VERSION,
                "rule_ids": enabled_rules,
                "paused_customer_rule_ids": paused_rules,
                "gate_only_customer_rule_ids": 1,
                "record_refs": base_filters["record_refs"],
            },
            items=items_83,
        )

    service = CustomQCWorkspaceService.__new__(CustomQCWorkspaceService)
    service._batch_job_table = jobs_table
    service._record_result_envelope_table = envelopes_table
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: service)
    manager = {"id": "manager-1", "roles": ["qc_manager"], "is_demo_account": False}

    resp_missing = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("scope-missing"), job_id="job-scope-missing-key", record_ref=rref, current_user=manager,
    )
    d_missing = resp_missing["data"]
    assert d_missing["state"] == "technical_error"
    assert d_missing["reason_code"] == "saved_record_scope_invalid"
    assert d_missing["is_complete"] is False
    assert d_missing["items"] == []

    resp_mismatch = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("scope-mismatch"), job_id="job-scope-32-vs-83", record_ref=rref, current_user=manager,
    )
    d_mismatch = resp_mismatch["data"]
    assert d_mismatch["state"] == "technical_error"
    assert d_mismatch["reason_code"] == "saved_record_scope_mismatch"
    assert d_mismatch["is_complete"] is False
    assert d_mismatch["expected_rule_count"] == 32
    assert d_mismatch["items"] == []
    assert len(d_mismatch["unexpected_rule_ids"]) == 51

    resp_exact = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("scope-exact"), job_id="job-scope-32-exact", record_ref=rref, current_user=manager,
    )
    d_exact = resp_exact["data"]
    assert d_exact["state"] == "ready"
    assert d_exact["is_complete"] is True
    assert d_exact["expected_rule_count"] == 32
    assert d_exact["result_rule_count"] == 32
    assert d_exact["unexpected_rule_ids"] == []

    # 缺失冻结规则清单及 rule_ids / paused / gate_only 非法类型均必须返回受控失败，绝不报 500 或补出 85
    for bad_job_id in (
        "job-scope-missing-list",
        "job-scope-corrupt-rule-ids",
        "job-scope-corrupt-paused-int",
        "job-scope-corrupt-gate-int",
    ):
        resp_bad = await qc_sichuan.get_workspace_batch_job_record_result(
            request=_request(bad_job_id), job_id=bad_job_id, record_ref=rref, current_user=manager,
        )
        d_bad = resp_bad["data"]
        assert d_bad["state"] == "technical_error"
        assert d_bad["reason_code"] == "saved_record_scope_invalid"
        assert d_bad["is_complete"] is False
        assert d_bad["expected_rule_count"] == 0
        assert d_bad["items"] == []


@pytest.mark.asyncio
async def test_batch_job_record_result_validates_resume_scope_and_reads_aggregate_child_jobs(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """验证合法续跑保留前序病例、非法 result_record_refs 不扩大范围，以及同父任务下两个已完成子任务隔离读回。"""
    from app.services import custom_qc_workspace_service as workspace_mod
    from app.services.qc_workspace import batch_record_identity

    engine = create_engine(f"sqlite:///{tmp_path / 'child_and_resume.db'}")
    metadata = MetaData()
    jobs_table = workspace_mod._batch_jobs_table(readonly=True).to_metadata(metadata, schema=None)
    envelopes_table = _record_result_envelopes_table().to_metadata(metadata, schema=None)
    metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    monkeypatch.setattr(workspace_mod, "_session", SessionLocal)
    monkeypatch.setattr(workspace_mod, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(batch_record_identity, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)

    rule_ok = "LX0609-01-01-02"
    ref_c1 = CaseRef("SYN-HOSP", "P-C1", "V-C1")
    ref_c2 = CaseRef("SYN-HOSP", "P-C2", "V-C2")
    ref_out = CaseRef("SYN-HOSP", "P-OUT", "V-OUT")
    rref_c1 = keyed_ref("rec", ref_c1.as_key(), hmac_key=SYNTHETIC_KEY)
    rref_c2 = keyed_ref("rec", ref_c2.as_key(), hmac_key=SYNTHETIC_KEY)
    rref_out = keyed_ref("rec", ref_out.as_key(), hmac_key=SYNTHETIC_KEY)

    def _ref_dict(r: CaseRef) -> dict:
        return {"institute_id": r.institute_id, "patient_id": r.patient_id, "visit_id": r.visit_id}

    def _env_payload(*, job_id: str, root_job_id: str, ref: CaseRef, rref: str) -> dict:
        item = _make_rule_item(ref=ref, rule_id=rule_ok, status="compliant", record_ref=rref)
        return {
            "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
            "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
            "job_id": job_id,
            "root_job_id": root_job_id,
            "visit_id": ref.visit_id,
            "record_id": ref.visit_id,
            "record_ref": rref,
            "items": [
                {k: v for k, v in item.items() if k not in {"institute_id", "patient_id", "visit_id", "record_id"}}
            ],
        }

    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        # 1. 同父任务 parent-1 下的两个已完成子任务 child-1（P-C1）与 child-2（P-C2）
        for child_id, ref, rref in (("child-1", ref_c1, rref_c1), ("child-2", ref_c2, rref_c2)):
            conn.execute(
                jobs_table.insert().values(
                    id=child_id,
                    parent_job_id="parent-1",
                    draft_id="sichuan-rule-library",
                    rule_code="LX0609",
                    rule_name="合成子任务",
                    created_by="manager-1",
                    job_kind="leaf",
                    status="completed",
                    total_records=1,
                    success_count=1,
                    failed_count=0,
                    record_ids_json=json.dumps([ref.visit_id]),
                    filters_json=json.dumps(
                        {
                            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                            "rule_set_version": RULE_SET_VERSION,
                            "rule_ids": [rule_ok],
                            "scoped_customer_rule_ids": [rule_ok],
                            "paused_customer_rule_ids": [],
                            "gate_only_customer_rule_ids": [],
                            "record_refs": [_ref_dict(ref)],
                        },
                        ensure_ascii=False,
                    ),
                    summary_json=json.dumps({"execution_status": "completed"}, ensure_ascii=False),
                    items_json="[]",
                    failed_records_json="[]",
                    created_at=now,
                    finished_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                envelopes_table.insert().values(
                    id=f"env-{child_id}",
                    job_id=child_id,
                    root_job_id="parent-1",
                    created_by="manager-1",
                    record_id=ref.visit_id,
                    institute_id=ref.institute_id,
                    patient_id=ref.patient_id,
                    visit_id=ref.visit_id,
                    rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                    rule_set_version=RULE_SET_VERSION,
                    envelope_json=json.dumps(
                        _env_payload(job_id=child_id, root_job_id="parent-1", ref=ref, rref=rref),
                        ensure_ascii=False,
                    ),
                    result_count=1,
                    created_at=now,
                    updated_at=now,
                )
            )

        # 2. 父子归属错配的子任务：信封写入了 wrong-parent，按 child-bad (parent=parent-1) 读取必须拒绝
        conn.execute(
            jobs_table.insert().values(
                id="child-bad-parent",
                parent_job_id="parent-1",
                draft_id="sichuan-rule-library",
                rule_code="LX0609",
                rule_name="父子归属错配子任务",
                created_by="manager-1",
                job_kind="leaf",
                status="completed",
                total_records=1,
                success_count=1,
                failed_count=0,
                record_ids_json=json.dumps([ref_c1.visit_id]),
                filters_json=json.dumps(
                    {
                        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                        "rule_set_version": RULE_SET_VERSION,
                        "selected_rule_ids": [rule_ok],
                        "record_refs": [_ref_dict(ref_c1)],
                    },
                    ensure_ascii=False,
                ),
                summary_json=json.dumps({"execution_status": "completed"}, ensure_ascii=False),
                items_json="[]",
                failed_records_json="[]",
                created_at=now,
                finished_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            envelopes_table.insert().values(
                id="env-child-bad",
                job_id="child-bad-parent",
                root_job_id="wrong-parent",
                created_by="manager-1",
                record_id=ref_c1.visit_id,
                institute_id=ref_c1.institute_id,
                patient_id=ref_c1.patient_id,
                visit_id=ref_c1.visit_id,
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=RULE_SET_VERSION,
                envelope_json=json.dumps(
                    _env_payload(job_id="child-bad-parent", root_job_id="wrong-parent", ref=ref_c1, rref=rref_c1),
                    ensure_ascii=False,
                ),
                result_count=1,
                created_at=now,
                updated_at=now,
            )
        )

        # 3. 无有效续跑合同却塞入 result_record_refs=[P-C1, P-OUT] 的普通任务
        conn.execute(
            jobs_table.insert().values(
                id="job-spoofed-result-refs",
                draft_id="sichuan-rule-library",
                rule_code="LX0609",
                rule_name="非法扩展范围任务",
                created_by="manager-1",
                job_kind="rule_set_batch",
                status="completed",
                total_records=1,
                success_count=1,
                failed_count=0,
                record_ids_json=json.dumps([ref_c1.visit_id]),
                filters_json=json.dumps(
                    {
                        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                        "rule_set_version": RULE_SET_VERSION,
                        "selected_rule_ids": [rule_ok],
                        "record_refs": [_ref_dict(ref_c1)],
                        "result_record_refs": [_ref_dict(ref_c1), _ref_dict(ref_out)],
                    },
                    ensure_ascii=False,
                ),
                summary_json=json.dumps({"execution_status": "completed"}, ensure_ascii=False),
                items_json="[]",
                failed_records_json="[]",
                created_at=now,
                finished_at=now,
                updated_at=now,
            )
        )

    service = CustomQCWorkspaceService.__new__(CustomQCWorkspaceService)
    service._batch_job_table = jobs_table
    service._record_result_envelope_table = envelopes_table
    service.collect_records = lambda **kwargs: [
        {**row, "mr_no": f"MR-{row['visit_id']}", "department": "合成科"}
        for row in kwargs.get("record_refs") or []
    ]
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: service)
    manager = {"id": "manager-1", "roles": ["qc_manager"], "is_demo_account": False}

    # 按页面真实打开顺序：先读已完成聚合子任务的批任务详情返回 200（不再 409），再点开单病例
    c1_detail = await qc_sichuan.get_workspace_batch_job(
        request=_request("child-1-detail"), job_id="child-1", current_user=manager,
    )
    assert c1_detail["success"] is True
    assert c1_detail["data"]["id"] == "child-1"
    assert c1_detail["data"]["status"] == "completed"

    c2_detail = await qc_sichuan.get_workspace_batch_job(
        request=_request("child-2-detail"), job_id="child-2", current_user=manager,
    )
    assert c2_detail["success"] is True
    assert c2_detail["data"]["id"] == "child-2"

    # 父子归属错配的子任务在批详情入口同样被拒绝（409），避免越界展示
    with pytest.raises(HTTPException) as bad_parent_detail:
        await qc_sichuan.get_workspace_batch_job(
            request=_request("child-bad-detail"), job_id="child-bad-parent", current_user=manager,
        )
    assert bad_parent_detail.value.status_code == 409

    # 同一父任务下两个子任务分别读回各自病例
    c1_resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("child-1"), job_id="child-1", record_ref=rref_c1, current_user=manager,
    )
    assert c1_resp["data"]["state"] == "ready"
    assert c1_resp["data"]["job_id"] == "child-1"
    assert c1_resp["data"]["is_complete"] is True

    c2_resp = await qc_sichuan.get_workspace_batch_job_record_result(
        request=_request("child-2"), job_id="child-2", record_ref=rref_c2, current_user=manager,
    )
    assert c2_resp["data"]["state"] == "ready"
    assert c2_resp["data"]["job_id"] == "child-2"
    assert c2_resp["data"]["is_complete"] is True

    # child-1 不能越界读 child-2 的病例
    with pytest.raises(HTTPException) as cross_child:
        await qc_sichuan.get_workspace_batch_job_record_result(
            request=_request("cross-child"), job_id="child-1", record_ref=rref_c2, current_user=manager,
        )
    assert cross_child.value.status_code == 404

    # 父子归属不一致（root_job_id != parent_job_id）不能读回
    with pytest.raises(HTTPException) as wrong_parent:
        await qc_sichuan.get_workspace_batch_job_record_result(
            request=_request("wrong-parent"), job_id="child-bad-parent", record_ref=rref_c1, current_user=manager,
        )
    assert wrong_parent.value.status_code == 404

    # 无有效续跑合同的 result_record_refs 既不出现在 record-identities，也不能经由按任务读回访问
    spoof_ids = await qc_sichuan.get_workspace_batch_job_record_identities(
        request=_request("spoof-ids"), job_id="job-spoofed-result-refs", current_user=manager,
    )
    assert [row["record_ref"] for row in spoof_ids["data"]["items"]] == [rref_c1]
    with pytest.raises(HTTPException) as spoof_read:
        await qc_sichuan.get_workspace_batch_job_record_result(
            request=_request("spoof-read"), job_id="job-spoofed-result-refs", record_ref=rref_out, current_user=manager,
        )
    assert spoof_read.value.status_code == 404
