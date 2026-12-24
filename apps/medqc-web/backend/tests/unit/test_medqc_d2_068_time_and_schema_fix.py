"""MEDQC-D2-068-TECH-FIX-01 永久回归套件：068 上级查房时间代理（方案 B）与 C26 Schema 恢复最小整改。

覆盖：
1. P0-1（068 专用方案 B 时间口径）：
   - 真实业务时间优先（real in / submit out -> in；real out / submit in -> out）
   - 无真实业务时间 + senior_course_record.submit_datetime/submit_time 落在 D-1/D0 -> compliant 且标注 approval_time_basis="submit_time_proxy"
   - 无真实业务时间 + submit_datetime 落在窗口外 -> 不误判合规，返回 source_empty
   - 真实业务时间与 submit_datetime 均缺失（含仅存在 last_modified_datetime/update_time）且有实质病程正文 -> authoritative_time_missing（非 source_empty）
   - 真正空来源 -> source_empty
   - 窗口边界（D-1 00:00、D0 23:59、D-2 23:59、D+1 00:00 及 UTC -> Asia/Shanghai 时区转换）
   - 非法/畸形真实时间（纯日期无时分、非法字符串）不静默回退 submit_datetime
   - 显式同意 vs 真实撤回（同文书与跨文书）vs 语义冲突；下级医师意见与患者要求拦截；自动出院完整 vs 缺项
   - 未证来源覆盖：正向审批 compliant（不被 automatic_material_scope 误降级）vs 阴性保持 data_gap（绝不伪造完整性判 non_compliant）
   - daily_course_record 严禁使用 submit_datetime 代理
   - 其他规则（LX0609-01-02-01 首次病程、LX0609-08-02-01 067）及严格时间辅助函数完全不受影响
2. P0-3（C26 068 受控 schema_version 修复恢复）：
   - 首次返回 5 篇（含 not_found+senior/junior、approved+senior 及 1 篇触发定向恢复）-> 第 2 轮返回错 schema_version（lx0509_...）-> 第 3 轮恢复正确 schema -> 完整合并 5 篇并保留第 1 轮已验证 approved
   - 首次 5 篇中 1 篇触发定向语义复核 -> 第 2 轮错 schema -> 第 3 轮正确 schema -> 完整合并 5 篇
   - 首轮错 schema -> 第 2 轮正确 schema -> 2 次调用恢复成功
   - 第 1/2 轮均错 schema、第 2/3 轮均错 schema -> 严格失败 technical_error/model_invalid_output（schema_mismatch, retry_triggered=True），绝不放行错 schema
   - 第 2 轮 finish_reason=length -> 不触发第 3 轮，直接 model_output_truncated
   - #245 空引文冗余角色归一仍在 1 次调用内完成，零回归
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Mapping, Sequence

import pytest

from app.services.luxian_0609.discharge_result_mapping import (
    discharge_customer_fact_status_is_valid,
    safe_discharge_customer_display_facts,
    validate_published_discharge_facts,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    PASSAGE_SCHEMA_VERSION,
    DischargeApprovalInput,
    extract_discharge_approval,
)
from app.services.luxian_0609.extended_document.shared import (
    resolve_predischarge_course_business_time_068,
    resolve_predischarge_course_evaluation_time_068,
    resolve_senior_round_event_time_strict,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from test_medqc_747_p0_fix_01_r4_option_c_068 import (
    _r4_payload,
    _run_068_formal_pipeline,
)


class _SequencedLLM:
    """按序回放每轮响应（支持按轮定制 finish_reason），并记录全部 prompt。"""

    def __init__(
        self,
        replies: Sequence[Any],
        *,
        finish_reasons: Sequence[str] | None = None,
        strict_schema: bool = False,
    ) -> None:
        self._replies = list(replies)
        self._finish_reasons = list(finish_reasons) if finish_reasons is not None else []
        self._strict_schema = strict_schema
        self.calls = 0
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        idx = self.calls
        self.calls += 1
        self.prompts.append(prompt)
        item = self._replies[min(idx, len(self._replies) - 1)]
        if isinstance(item, Exception):
            raise item
        finish_reason = (
            self._finish_reasons[idx]
            if idx < len(self._finish_reasons)
            else "stop"
        )
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 110, "completion_tokens": 42, "total_tokens": 152},
            "_api_time": 0.03,
        }


def _approved_payload(local_doc_id: str = "doc_01", passage_id: str = "doc_01:1") -> dict[str, Any]:
    return _r4_payload(
        {
            "local_doc_id": local_doc_id,
            "discharge_context": "ordinary",
            "opinion": "approved",
            "role": "senior",
            "passage_id": passage_id,
        }
    )


def _not_found_payload(local_doc_id: str = "doc_01", role: str = "unknown") -> dict[str, Any]:
    return _r4_payload(
        {
            "local_doc_id": local_doc_id,
            "discharge_context": "ordinary",
            "opinion": "not_found",
            "role": role,
            "passage_id": "",
        }
    )


# =============================================================================
# Part 1: P0-1 068 专用评估时间解析器（shared.py）单元测试
# =============================================================================


@pytest.mark.unit
def test_068_evaluation_time_helper_contract_and_strict_isolation() -> None:
    # 1) 真实业务时间优先，即使存在 submit_datetime
    row_both = {
        "record_time": "2026-07-02 09:00:00",
        "submit_datetime": "2026-07-05 18:00:00",
    }
    assert resolve_predischarge_course_evaluation_time_068("senior_course_record", row_both) == (
        datetime(2026, 7, 2, 9, 0, 0),
        "business_time",
    )

    # 2) senior_course_record 无真实业务时间时，回退 submit_datetime（次选 submit_time）
    row_sub_dt = {
        "record_time": None,
        "record_datetime": "",
        "submit_datetime": "2026-07-03 08:30:00",
    }
    assert resolve_predischarge_course_evaluation_time_068("senior_course_record", row_sub_dt) == (
        datetime(2026, 7, 3, 8, 30, 0),
        "submit_time_proxy",
    )
    row_sub_time = {
        "record_time": None,
        "submit_datetime": "   ",
        "submit_time": "2026-07-02 23:59:00",
    }
    assert resolve_predischarge_course_evaluation_time_068("senior_course_record", row_sub_time) == (
        datetime(2026, 7, 2, 23, 59, 0),
        "submit_time_proxy",
    )

    # 3) 既有严格函数绝不接受 submit_datetime（确保不污染其他规则与 completeness 校验）
    assert resolve_senior_round_event_time_strict(row_sub_dt) is None
    assert resolve_predischarge_course_business_time_068("senior_course_record", row_sub_dt) is None

    # 4) 严禁使用 last_modified_datetime / update_time
    row_only_mod = {
        "record_time": None,
        "submit_datetime": None,
        "last_modified_datetime": "2026-07-03 09:00:00",
        "update_time": "2026-07-03 09:00:00",
    }
    assert resolve_predischarge_course_evaluation_time_068("senior_course_record", row_only_mod) == (
        None,
        "missing",
    )

    # 5) daily_course_record 严禁使用 submit_datetime 代理
    assert resolve_predischarge_course_evaluation_time_068("daily_course_record", row_sub_dt) == (
        None,
        "missing",
    )

    # 6) 真实业务时间字段非空但畸形/纯日期无时分 -> 严禁静默回退 submit_datetime
    for bad_real in ("2026-07-03", "not-a-datetime", "2026-99-99 10:00:00", 12345):
        row_bad = {
            "record_time": bad_real,
            "submit_datetime": "2026-07-03 08:30:00",
        }
        assert resolve_predischarge_course_evaluation_time_068("senior_course_record", row_bad) == (
            None,
            "missing",
        )


@pytest.mark.unit
def test_068_display_facts_whitelist_distinguishes_time_basis() -> None:
    base = {
        "verification_kind": "senior_discharge_approval_present",
        "discharge_date": "2026-07-03",
        "checked_dates": ["2026-07-02", "2026-07-03"],
        "checked_source": "senior_course_record",
        "approval_present": True,
        "approval_path": "senior_approval",
    }
    for basis in ("business_time", "submit_time_proxy"):
        raw = {**base, "approval_time_basis": basis}
        safe = safe_discharge_customer_display_facts(rule_id="LX0609-08-02-02", raw=raw)
        assert safe == raw
        assert validate_published_discharge_facts(rule_id="LX0609-08-02-02", raw=safe) == safe
        assert discharge_customer_fact_status_is_valid(
            rule_id="LX0609-08-02-02", status="compliant", safe_facts=safe
        )

    # 非法 basis 值拒绝
    assert safe_discharge_customer_display_facts(
        rule_id="LX0609-08-02-02", raw={**base, "approval_time_basis": "last_modified"}
    ) is None
    # daily_course_record 普通审批不允许标注 submit_time_proxy
    assert safe_discharge_customer_display_facts(
        rule_id="LX0609-08-02-02",
        raw={**base, "checked_source": "daily_course_record", "approval_time_basis": "submit_time_proxy"},
    ) is None


# =============================================================================
# Part 2: P0-1 端到端 068 正式执行链路测试
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_real_time_preferred_and_cross_day_precedence_both_directions() -> None:
    # 1) real in D-1/D0, submit outside (D+2) -> 以真实业务时间为准 -> compliant，不标注 submit_time_proxy
    rows_real_in_submit_out = {
        "senior_course_record": [
            {
                "document_id": "S-REAL-IN",
                "document_title": "主任医师查房记录",
                "record_time": "2026-07-02 16:00:00",
                "submit_datetime": "2026-07-05 10:00:00",
                "record_content": "主任医师查房：患者恢复良好，同意明日出院。",
            }
        ]
    }
    c1, ex1 = await _run_068_formal_pipeline(
        rows_real_in_submit_out, _SequencedLLM([_approved_payload()]), mode="cdm_unproven"
    )
    assert (c1["status"], c1["reason_code"], ex1.llm_call_count) == (
        "compliant",
        "requirement_satisfied",
        1,
    )
    assert "approval_time_basis" not in c1["customer_display_facts"]

    # 2) real outside (D-2), submit inside (D0) -> 严禁被 submit_datetime 覆盖 -> source_empty，0 次模型调用
    rows_real_out_submit_in = {
        "senior_course_record": [
            {
                "document_id": "S-REAL-OUT",
                "document_title": "主任医师查房记录",
                "record_time": "2026-07-01 16:00:00",
                "submit_datetime": "2026-07-03 09:00:00",
                "record_content": "主任医师查房：同意择期出院。",
            }
        ]
    }
    c2, ex2 = await _run_068_formal_pipeline(
        rows_real_out_submit_in, _SequencedLLM([]), mode="cdm_unproven"
    )
    assert (c2["status"], c2["reason_code"], ex2.llm_call_count) == (
        "data_gap",
        "source_empty",
        0,
    )


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("submit_value", "expected_status", "expected_reason", "expected_calls"),
    [
        ("2026-07-02 00:00:00", "compliant", "requirement_satisfied", 1),
        ("2026-07-03 23:59:00", "compliant", "requirement_satisfied", 1),
        ("2026-07-01T16:00:00Z", "compliant", "requirement_satisfied", 1),  # UTC -> 2026-07-02 00:00+08
        ("2026-07-01 23:59:00", "data_gap", "source_empty", 0),
        ("2026-07-04 00:00:00", "data_gap", "source_empty", 0),
        ("2026-07-03T16:00:00Z", "data_gap", "source_empty", 0),  # UTC -> 2026-07-04 00:00+08
    ],
    ids=[
        "d-1-00:00-in",
        "d0-23:59-in",
        "utc-d-1-00:00-shanghai-in",
        "d-2-23:59-out",
        "d+1-00:00-out",
        "utc-d+1-00:00-shanghai-out",
    ],
)
async def test_068_submit_datetime_proxy_window_boundaries(
    submit_value: str,
    expected_status: str,
    expected_reason: str,
    expected_calls: int,
) -> None:
    rows = {
        "senior_course_record": [
            {
                "document_id": "S-BND",
                "document_title": "主任医师查房记录",
                "record_time": None,
                "submit_datetime": submit_value,
                "record_content": "主任医师查房：病情平稳，同意今日办理出院。",
            }
        ]
    }
    canonical, ex = await _run_068_formal_pipeline(
        rows, _SequencedLLM([_approved_payload()]), mode="cdm_unproven"
    )
    assert canonical["status"] == expected_status
    assert canonical["reason_code"] == expected_reason
    assert ex.llm_call_count == expected_calls
    if expected_status == "compliant":
        assert canonical["customer_display_facts"]["approval_time_basis"] == "submit_time_proxy"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_malformed_real_time_does_not_fallback_to_submit_datetime() -> None:
    rows = {
        "senior_course_record": [
            {
                "document_id": "S-BAD-REAL",
                "document_title": "主任医师查房记录",
                "record_time": "2026-07-03",  # 纯日期无时分 -> 非法真实时间
                "submit_datetime": "2026-07-03 08:30:00",
                "record_content": "主任医师查房：同意今日出院。",
            }
        ]
    }
    canonical, ex = await _run_068_formal_pipeline(
        rows, _SequencedLLM([_approved_payload()]), mode="cdm_unproven"
    )
    assert (canonical["status"], canonical["reason_code"], ex.llm_call_count) == (
        "data_gap",
        "authoritative_time_missing",
        1,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_undated_substantive_vs_truly_empty_sources() -> None:
    # 1) 实质上级查房无任何评估时间（即使有 last_modified_datetime），模型判 not_found -> authoritative_time_missing（非 source_empty！）
    rows_undated_nf = {
        "senior_course_record": [
            {
                "document_id": "S-NO-TIME",
                "document_title": "主任医师查房记录",
                "record_time": None,
                "submit_datetime": None,
                "last_modified_datetime": "2026-07-03 09:00:00",
                "record_content": "主任医师查房：一般情况可，继续观察。",
            }
        ]
    }
    c_undated, ex_undated = await _run_068_formal_pipeline(
        rows_undated_nf, _SequencedLLM([_not_found_payload()]), mode="cdm_unproven"
    )
    assert (c_undated["status"], c_undated["reason_code"], ex_undated.llm_call_count) == (
        "data_gap",
        "authoritative_time_missing",
        1,
    )
    assert c_undated["customer_display_facts"]["failure_kind"] == "senior_discharge_approval_time_missing"
    assert c_undated["customer_display_facts"]["missing_time_count"] == 1

    # 2) 真正空来源 -> source_empty，0 次模型调用
    c_empty, ex_empty = await _run_068_formal_pipeline({}, _SequencedLLM([]), mode="cdm_unproven")
    assert (c_empty["status"], c_empty["reason_code"], ex_empty.llm_call_count) == (
        "data_gap",
        "source_empty",
        0,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_daily_course_never_uses_submit_datetime_proxy() -> None:
    rows = {
        "daily_course_record": [
            {
                "document_id": "D-SUB-ONLY",
                "document_title": "日常病程记录",
                "record_time": None,
                "submit_datetime": "2026-07-03 08:30:00",
                "record_content": "经请示主任医师同意，今日办理出院。",
            }
        ]
    }
    canonical, ex = await _run_068_formal_pipeline(
        rows, _SequencedLLM([_approved_payload()]), mode="cdm_unproven"
    )
    assert (canonical["status"], canonical["reason_code"], ex.llm_call_count) == (
        "data_gap",
        "authoritative_time_missing",
        1,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_unproven_coverage_positive_compliant_vs_negative_never_forged_non_compliant() -> None:
    # 1) 未证来源覆盖（甚至 daily_course_record 缺表），但 senior submit_time_proxy 明确批准 -> compliant
    rows_pos = {
        "senior_course_record": [
            {
                "document_id": "S-POS-CDM",
                "document_title": "副主任医师查房记录",
                "record_time": None,
                "submit_datetime": "2026-07-03 08:30:00",
                "record_content": "副主任医师查房：病情稳定，准予今日办理出院。",
            }
        ]
    }
    c_pos, _ = await _run_068_formal_pipeline(
        rows_pos,
        _SequencedLLM([_approved_payload()]),
        mode="cdm_unproven",
        unavailable=("daily_course_record",),
    )
    assert (c_pos["status"], c_pos["reason_code"]) == ("compliant", "requirement_satisfied")
    assert c_pos["customer_display_facts"]["approval_time_basis"] == "submit_time_proxy"

    # 2) 未证来源覆盖 + 阴性（无审批） -> data_gap(source_readiness_unproven)，绝不判 non_compliant
    c_neg_cdm, _ = await _run_068_formal_pipeline(
        rows_pos, _SequencedLLM([_not_found_payload()]), mode="cdm_unproven"
    )
    assert (c_neg_cdm["status"], c_neg_cdm["reason_code"]) == (
        "data_gap",
        "source_readiness_unproven",
    )

    # 3) 即使在 pdf_verified / cdm_verified 模式下，仅靠 submit_time_proxy 绝不得伪造完整性证明判 non_compliant！
    for verified_mode in ("pdf_verified", "cdm_verified"):
        c_no_forge, _ = await _run_068_formal_pipeline(
            rows_pos, _SequencedLLM([_not_found_payload()]), mode=verified_mode
        )
        assert (c_no_forge["status"], c_no_forge["reason_code"]) == (
            "data_gap",
            "source_readiness_unproven",
        )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_withdrawal_conflict_junior_patient_and_auto_discharge_with_submit_proxy() -> None:
    # 1) submit_time_proxy 批准 + 后续真实撤回/拒绝 -> data_gap(association_failed)
    rows_withdraw = {
        "senior_course_record": [
            {
                "document_id": "S-APP",
                "document_title": "主任医师查房记录",
                "record_time": None,
                "submit_datetime": "2026-07-03 08:00:00",
                "record_content": "主任医师查房：同意今日出院。",
            },
            {
                "document_id": "S-DENY",
                "document_title": "主任医师查房记录",
                "record_time": "2026-07-03 10:00:00",
                "record_content": "主任医师查房：突发高热，撤回出院决定，继续住院。",
            },
        ]
    }
    p_withdraw = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "denied", "role": "senior", "passage_id": "doc_02:1"},
    )
    c_wd, _ = await _run_068_formal_pipeline(rows_withdraw, _SequencedLLM([p_withdraw]), mode="cdm_unproven")
    assert (c_wd["status"], c_wd["reason_code"]) == ("data_gap", "association_failed")

    # 2) submit_time_proxy 批准 + 同窗语义冲突 -> data_gap(association_failed)
    p_conflict = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
        {
            "local_doc_id": "doc_02",
            "opinion": "conflicting",
            "role": "senior",
            "passage_id": "doc_02:1",
            "conflicting_passage_id": "doc_02:1",
        },
    )
    c_cf, _ = await _run_068_formal_pipeline(rows_withdraw, _SequencedLLM([p_conflict]), mode="cdm_unproven")
    assert (c_cf["status"], c_cf["reason_code"]) == ("data_gap", "association_failed")

    # 3) 下级医师意见与患者要求 -> 完整材料下 non_compliant，绝不误判 compliant
    rows_jun_pat = {
        "daily_course_record": [
            {
                "document_id": "D-JUN",
                "document_title": "日常病程记录",
                "record_time": "2026-07-03 08:30:00",
                "record_content": "住院医师建议明日出院，患者及家属亦要求今日出院。",
            }
        ]
    }
    for opinion, role in (("conditional", "junior"), ("patient_request", "other")):
        p_jp = _r4_payload(
            {"local_doc_id": "doc_01", "opinion": opinion, "role": role, "passage_id": "doc_01:1"}
        )
        c_jp, _ = await _run_068_formal_pipeline(rows_jun_pat, _SequencedLLM([p_jp]), mode="pdf_verified")
        assert (c_jp["status"], c_jp["reason_code"]) == ("non_compliant", "requirement_violated")

    # 4) 自动出院完整三项（senior 使用 submit_time_proxy）-> compliant + approval_time_basis="submit_time_proxy"
    rows_auto_sub = {
        "senior_course_record": [
            {
                "document_id": "S-AUTO",
                "document_title": "主任医师查房记录",
                "record_time": None,
                "submit_datetime": "2026-07-03 09:00:00",
                "record_content": "家属坚决要求自动出院，已请示主任医师并反复劝阻告知猝死风险，家属签署《自动出院书》。",
            }
        ]
    }
    p_auto_full = _r4_payload(
        {
            "local_doc_id": "doc_01",
            "discharge_context": "automatic",
            "opinion": "automatic_discharge",
            "role": "senior",
            "passage_id": "doc_01:1",
            "automatic_discharge_evidence": {
                "senior_consulted_passage_id": "doc_01:1",
                "risk_informed_or_dissuaded_passage_id": "doc_01:1",
                "form_signed_passage_id": "doc_01:1",
            },
            "automatic_discharge_event_id": "evt_1",
            "automatic_discharge_event_status": "active",
        }
    )
    c_af, _ = await _run_068_formal_pipeline(rows_auto_sub, _SequencedLLM([p_auto_full]), mode="cdm_unproven")
    assert c_af["status"] == "compliant"
    assert c_af["customer_display_facts"]["approval_path"] == "automatic_discharge"
    assert c_af["customer_display_facts"]["approval_time_basis"] == "submit_time_proxy"

    # 5) 自动出院缺项（缺风险告知） -> 绝不判 compliant
    p_auto_inc = _r4_payload(
        {
            "local_doc_id": "doc_01",
            "discharge_context": "automatic",
            "opinion": "automatic_discharge",
            "role": "senior",
            "passage_id": "doc_01:1",
            "automatic_discharge_evidence": {
                "senior_consulted_passage_id": "doc_01:1",
                "risk_informed_or_dissuaded_passage_id": "",
                "form_signed_passage_id": "doc_01:1",
            },
            "automatic_discharge_event_id": "evt_1",
            "automatic_discharge_event_status": "active",
        }
    )
    c_ai, _ = await _run_068_formal_pipeline(rows_auto_sub, _SequencedLLM([p_auto_inc]), mode="cdm_unproven")
    assert c_ai["status"] != "compliant"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_other_rules_01_02_01_and_067_never_use_submit_time_proxy() -> None:
    """严防外溢：其他规则（LX0609-01-02-01 首次病程、LX0609-02-01-01 上级首查、LX0609-08-02-01 067）均不受 068 代理时间影响。"""
    # 1) LX0609-01-02-01（首次病程8小时保持自身原口径：record_time 非法纯日期不静默采用 submit_datetime）
    rows_002 = {
        "inpat_registration": [{"admission_datetime": "2026-07-01 08:00:00", "patient_status": "出院"}],
        "admission_record": [{"document_id": "A1", "admission_datetime": "2026-07-01 08:00:00"}],
        "first_course_record": [
            {
                "document_id": "FC1",
                "record_time": "2026-07-01",
                "submit_datetime": "2026-07-01 10:00:00",
                "record_content": "首次病程记录：患者因腹痛入院，予完善检查。",
            }
        ],
    }

    def reader_002(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        return SnapshotSourceRows.create(source_key=key, rows=rows_002.get(key, ()), truncated=False, limit_rows=50)

    session_002 = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-01-02-01",),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-07-05T10:00:00+08:00",
        row_reader=reader_002,
    )
    res_002 = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-02-01",),
        evidence_payload=None,
        decision_rule_ids=("LX0609-01-02-01",),
        evidence_snapshot=session_002.snapshot,
        evidence_materials=session_002.materials,
    )
    assert res_002.decisions[0].evidence_state.value == "data_gap"
    assert res_002.decisions[0].reason_code == "required_field_missing"

    # 2) LX0609-02-01-01（48h 上级首查：senior_course_record 仅有 submit_datetime 无 record_time -> 不得采用 068 代理时间）
    rows_0201 = {
        "inpat_registration": [{"admission_datetime": "2026-07-01 08:00:00", "patient_status": "出院", "discharge_datetime": "2026-07-05 12:00:00"}],
        "admission_record": [{"document_id": "A2", "admission_datetime": "2026-07-01 08:00:00"}],
        "senior_course_record": [
            {
                "document_id": "S-0201",
                "document_title": "主治医师首次查房记录",
                "record_time": None,
                "submit_datetime": "2026-07-01 12:00:00",
                "record_content": "主治医师首次查房：神清，生命体征平稳，完善相关检查。",
            }
        ],
        "daily_course_record": [],
        "first_course_record": [],
    }

    def reader_0201(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        return SnapshotSourceRows.create(source_key=key, rows=rows_0201.get(key, ()), truncated=False, limit_rows=50)

    session_0201 = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-02-01-01",),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-07-06T10:00:00+08:00",
        row_reader=reader_0201,
    )
    res_0201 = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-02-01-01",),
        evidence_payload=None,
        decision_rule_ids=("LX0609-02-01-01",),
        evidence_snapshot=session_0201.snapshot,
        evidence_materials=session_0201.materials,
    )
    assert res_0201.decisions[0].evidence_state.value == "data_gap"
    assert res_0201.decisions[0].reason_code == "authoritative_time_missing"

    # 3) LX0609-08-02-01（067 沿用既有 _row_time 逻辑，不受 068 专用评估时间函数影响）
    rows_067 = {
        "inpat_registration": [{"patient_status": "出院", "discharge_datetime": "2026-07-03 12:00:00"}],
        "discharge_record": [{"document_id": "D1", "discharge_datetime": "2026-07-03 12:00:00"}],
        "senior_course_record": [
            {
                "document_id": "S-067",
                "record_time": None,
                "record_content": "主任医师查房：病情平稳，同意今日出院。",
            }
        ],
        "daily_course_record": [],
        "death_record": [],
    }

    def reader_067(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        return SnapshotSourceRows.create(source_key=key, rows=rows_067.get(key, ()), truncated=False, limit_rows=50)

    session_067 = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-08-02-01",),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-07-05T10:00:00+08:00",
        row_reader=reader_067,
    )
    res_067 = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-08-02-01",),
        decision_rule_ids=("LX0609-08-02-01",),
        evidence_snapshot=session_067.snapshot,
        evidence_materials=session_067.materials,
        llm_client=None,
    )
    assert res_067.decisions[0].evidence_state.value == "data_gap"
    assert res_067.decisions[0].reason_code == "authoritative_time_missing"


# =============================================================================
# Part 3: P0-3 C26 068 受控 schema_version 修复恢复
# =============================================================================


def _five_c26_docs(*, doc5_text: str = "主治医师查房：出院事宜待进一步评估。") -> tuple[DischargeApprovalInput, ...]:
    return (
        DischargeApprovalInput("doc_01", "senior_course_record", "主任医师查房：患者今日病情平稳。", "主任医师查房记录"),
        DischargeApprovalInput("doc_02", "daily_course_record", "住院医师记录：一般情况可，无特殊不适。", "日常病程记录"),
        DischargeApprovalInput("doc_03", "senior_course_record", "副主任医师查房：恢复良好，同意今日办理出院。", "副主任医师查房记录"),
        DischargeApprovalInput("doc_04", "senior_course_record", "主任医师查房：查体平稳，无发热。", "主任医师查房记录"),
        DischargeApprovalInput("doc_05", "senior_course_record", doc5_text, "主治医师查房记录"),
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_c26_partial_recovery_call2_schema_typo_recovers_on_call3_and_preserves_call1_approved() -> None:
    """C26 核心路径 1：第 1 轮 4 篇有效（含 #245 冗余角色与 approved）+ 1 篇缺 passage_id ->
    第 2 轮返回 lx0509_... -> 第 3 轮修复 schema_version -> 完整合并 5 篇且保留第 1 轮 approved。
    """
    docs = _five_c26_docs()
    call1 = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "junior", "passage_id": ""},
            {"local_doc_id": "doc_03", "opinion": "approved", "role": "senior", "passage_id": "doc_03:1"},
            {"local_doc_id": "doc_04", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_05", "opinion": "unknown", "role": "senior", "passage_id": ""},
        ],
    }
    call2_typo = {
        "schema_version": "lx0509_discharge_approval_passages_v1",
        "items": [
            {"local_doc_id": "doc_05", "opinion": "unknown", "role": "unknown", "passage_id": ""},
        ],
    }
    call3_valid = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_05", "opinion": "unknown", "role": "unknown", "passage_id": ""},
        ],
    }
    client = _SequencedLLM([call1, call2_typo, call3_valid])
    res = await extract_discharge_approval(docs, client, numbered_passages=True)
    assert res.state == "ready"
    assert res.reason_code == "discharge_approval_extracted"
    assert res.llm_call_count == client.calls == 3
    assert res.failed_doc_ids == ()
    assert len(res.assertions) == 5
    by_id = {a.local_doc_id: a for a in res.assertions}
    assert (by_id["doc_03"].opinion, by_id["doc_03"].role) == ("approved", "senior")
    assert (by_id["doc_01"].opinion, by_id["doc_01"].role, by_id["doc_01"].raw_role) == ("not_found", "unknown", "senior")
    assert (by_id["doc_02"].opinion, by_id["doc_02"].role, by_id["doc_02"].raw_role) == ("not_found", "unknown", "junior")
    assert (by_id["doc_05"].opinion, by_id["doc_05"].role) == ("unknown", "unknown")
    # 第 3 轮 prompt 明确指明所需 schema_version 且仅针对 doc_05
    assert PASSAGE_SCHEMA_VERSION in client.prompts[2]
    assert "schema_version 修复要求" in client.prompts[2]
    assert '"local_doc_id":"doc_05"' in client.prompts[2]
    assert '"local_doc_id":"doc_03"' not in client.prompts[2]

    # 同步验证端到端 068 正式链路：在 CDM 未证覆盖下仍准确输出 compliant（且结合 submit_time_proxy）
    rows = {
        "daily_course_record": [
            {"document_id": "d-2", "document_title": "日常病程记录", "record_time": "2026-07-03 08:00:00", "record_content": docs[1].text},
        ],
        "senior_course_record": [
            {"document_id": "s-1", "document_title": "主任医师查房记录", "record_time": None, "submit_datetime": "2026-07-02 10:00:00", "record_content": docs[0].text},
            {"document_id": "s-3", "document_title": "副主任医师查房记录", "record_time": None, "submit_datetime": "2026-07-03 08:30:00", "record_content": docs[2].text},
            {"document_id": "s-4", "document_title": "主任医师查房记录", "record_time": None, "submit_datetime": "2026-07-03 09:00:00", "record_content": docs[3].text},
            {"document_id": "s-5", "document_title": "主治医师查房记录", "record_time": None, "submit_datetime": "2026-07-03 09:30:00", "record_content": docs[4].text},
        ],
    }
    # 注意 semantic_candidates 先 daily 后 senior，因此 doc_01=daily, doc_02..05=senior(s-1,s-3,s-4,s-5)
    pipe_call1 = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "not_found", "role": "junior", "passage_id": ""},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_03", "opinion": "approved", "role": "senior", "passage_id": "doc_03:1"},
            {"local_doc_id": "doc_04", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_05", "opinion": "conditional", "role": "senior", "passage_id": ""},
        ],
    }
    canonical, ex = await _run_068_formal_pipeline(
        rows, _SequencedLLM([pipe_call1, call2_typo, call3_valid]), mode="cdm_unproven"
    )
    assert (canonical["status"], canonical["reason_code"], ex.llm_call_count) == (
        "compliant",
        "requirement_satisfied",
        3,
    )
    assert canonical["customer_display_facts"]["approval_time_basis"] == "submit_time_proxy"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_c26_semantic_recheck_call2_schema_typo_recovers_on_call3_and_preserves_call1() -> None:
    """C26 核心路径 2：第 1 轮 5 篇均合法，但 doc_05 触发语义复核 -> 第 2 轮错 schema -> 第 3 轮恢复并保留第 1 轮 approved。"""
    docs = _five_c26_docs(doc5_text="主治医师查房：生命体征平稳。出院医嘱：清淡饮食，门诊随访。")
    call1 = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "junior", "passage_id": ""},
            {"local_doc_id": "doc_03", "opinion": "approved", "role": "senior", "passage_id": "doc_03:1"},
            {"local_doc_id": "doc_04", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_05", "opinion": "approved", "role": "senior", "passage_id": "doc_05:2"},
        ],
    }
    call2_typo = {
        "schema_version": "lx0509_discharge_approval_passages_v1",
        "items": [{"local_doc_id": "doc_05", "opinion": "not_found", "role": "unknown", "passage_id": ""}],
    }
    call3_valid = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [{"local_doc_id": "doc_05", "opinion": "not_found", "role": "senior", "passage_id": ""}],
    }
    client = _SequencedLLM([call1, call2_typo, call3_valid])
    res = await extract_discharge_approval(docs, client, numbered_passages=True)
    assert res.state == "ready"
    assert res.llm_call_count == client.calls == 3
    assert len(res.assertions) == 5
    by_id = {a.local_doc_id: a for a in res.assertions}
    assert (by_id["doc_03"].opinion, by_id["doc_03"].role) == ("approved", "senior")
    assert (by_id["doc_05"].opinion, by_id["doc_05"].role) == ("not_found", "unknown")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_c26_call1_schema_typo_recovers_on_call2_and_repeated_typo_strictly_fails() -> None:
    doc = (DischargeApprovalInput("doc_01", "senior_course_record", "副主任医师查房：同意今日出院。", "副主任医师查房记录"),)
    typo = {
        "schema_version": "lx0509_discharge_approval_passages_v1",
        "items": [{"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"}],
    }
    valid = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [{"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"}],
    }

    # 1) 首轮错 schema -> 第 2 轮正确 -> ready (2 calls)
    c_ok = _SequencedLLM([typo, valid])
    r_ok = await extract_discharge_approval(doc, c_ok, numbered_passages=True)
    assert r_ok.state == "ready"
    assert r_ok.llm_call_count == c_ok.calls == 2
    assert (r_ok.assertions[0].opinion, r_ok.assertions[0].role) == ("approved", "senior")
    assert "schema_version 修复要求" in c_ok.prompts[1]

    # 2) 首轮与第 2 轮均错 schema -> 严格失败，绝不静默接受错 schema (2 calls)
    c_fail = _SequencedLLM([typo, typo, valid])
    r_fail = await extract_discharge_approval(doc, c_fail, numbered_passages=True)
    assert r_fail.state == "technical_error"
    assert r_fail.reason_code == "model_invalid_output"
    assert r_fail.llm_call_count == c_fail.calls == 2
    assert r_fail.assertions == ()
    assert r_fail.model_failure_diagnostics is not None
    assert r_fail.model_failure_diagnostics["validation_codes"] == ["schema_mismatch"]
    assert r_fail.model_failure_diagnostics["retry_triggered"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_c26_call2_and_call3_both_wrong_schema_strictly_fail_closed() -> None:
    """第 2 轮与第 3 轮均返回错 schema_version 时，无论局部恢复还是语义复核均严格返回 technical_error/schema_mismatch。"""
    docs_rec = _five_c26_docs()
    call1_rec = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "junior", "passage_id": ""},
            {"local_doc_id": "doc_03", "opinion": "approved", "role": "senior", "passage_id": "doc_03:1"},
            {"local_doc_id": "doc_04", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_05", "opinion": "unknown", "role": "senior", "passage_id": ""},
        ],
    }
    typo_doc5 = {
        "schema_version": "lx0509_discharge_approval_passages_v1",
        "items": [{"local_doc_id": "doc_05", "opinion": "unknown", "role": "unknown", "passage_id": ""}],
    }
    c1 = _SequencedLLM([call1_rec, typo_doc5, typo_doc5])
    r1 = await extract_discharge_approval(docs_rec, c1, numbered_passages=True)
    assert (r1.state, r1.reason_code, r1.llm_call_count, c1.calls) == (
        "technical_error",
        "model_invalid_output",
        3,
        3,
    )
    assert r1.assertions == ()
    assert r1.model_failure_diagnostics is not None
    assert r1.model_failure_diagnostics["validation_codes"] == ["schema_mismatch"]
    assert r1.model_failure_diagnostics["retry_triggered"] is True

    # 语义复核第 2/3 轮均错 schema -> 同样严格失败 (3 calls)
    docs_sem = _five_c26_docs(doc5_text="主治医师查房：生命体征平稳。出院医嘱：清淡饮食，门诊随访。")
    call1_sem = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "junior", "passage_id": ""},
            {"local_doc_id": "doc_03", "opinion": "approved", "role": "senior", "passage_id": "doc_03:1"},
            {"local_doc_id": "doc_04", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_05", "opinion": "approved", "role": "senior", "passage_id": "doc_05:2"},
        ],
    }
    c2 = _SequencedLLM([call1_sem, typo_doc5, typo_doc5])
    r2 = await extract_discharge_approval(docs_sem, c2, numbered_passages=True)
    assert (r2.state, r2.reason_code, r2.llm_call_count, c2.calls) == (
        "technical_error",
        "model_invalid_output",
        3,
        3,
    )
    assert r2.model_failure_diagnostics is not None
    assert r2.model_failure_diagnostics["validation_codes"] == ["schema_mismatch"]
    assert r2.model_failure_diagnostics["retry_triggered"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_c26_call2_truncated_does_not_trigger_call3_and_245_stays_single_call() -> None:
    # 1) 第 2 轮 finish_reason=length -> 不触发第 3 轮，直接 model_output_truncated
    docs = _five_c26_docs()
    call1_rec = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "junior", "passage_id": ""},
            {"local_doc_id": "doc_03", "opinion": "approved", "role": "senior", "passage_id": "doc_03:1"},
            {"local_doc_id": "doc_04", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_05", "opinion": "unknown", "role": "senior", "passage_id": ""},
        ],
    }
    c_trunc = _SequencedLLM([call1_rec, '{"schema_version":"lx0509_'], finish_reasons=["stop", "length"])
    r_trunc = await extract_discharge_approval(docs, c_trunc, numbered_passages=True)
    assert (r_trunc.state, r_trunc.reason_code, r_trunc.llm_call_count, c_trunc.calls) == (
        "technical_error",
        "model_output_truncated",
        2,
        2,
    )

    # 2) #245 空引文冗余角色（not_found + senior/junior + ""）仍在 1 次调用内完成，零额外开销
    call1_clean = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "junior", "passage_id": ""},
            {"local_doc_id": "doc_03", "opinion": "approved", "role": "senior", "passage_id": "doc_03:1"},
            {"local_doc_id": "doc_04", "opinion": "not_found", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_05", "opinion": "not_found", "role": "senior", "passage_id": ""},
        ],
    }
    c_245 = _SequencedLLM([call1_clean])
    r_245 = await extract_discharge_approval(docs, c_245, numbered_passages=True)
    assert r_245.state == "ready"
    assert r_245.llm_call_count == c_245.calls == 1
    assert r_245.assertions[0].role == "unknown" and r_245.assertions[0].raw_role == "senior"
    assert r_245.assertions[1].role == "unknown" and r_245.assertions[1].raw_role == "junior"
    assert r_245.assertions[2].opinion == "approved" and r_245.assertions[2].role == "senior"
