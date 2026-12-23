"""MEDQC-068-ROLE-FIX-01 永久回归套件：068 上级医师同意出院审批语义及角色冲突最小整改。

完整覆盖解析器、extract_discharge_approval、正式取材与冻结、discharge_family 规则判定及最终原因映射：
1. approved + not_found/senior（Codex 确定性反例，验证 1 次调用、0 恢复、审计字段与脱敏日志）
2. approved + not_found/junior
3. approved + not_found/unknown
4. approved + unknown（区分 unknown/unknown 与严禁归一的 unknown/senior）
5. approved + denied
6. approved + 后续真实撤回（单文书与跨文书）及撤回后再批准
7. approved + 后续普通查房
8. approved + 后续院外继续治疗
9. 多篇均 not_found（完整材料 non_compliant、未证 CDM data_gap，绝不误合规）
10. 明确自动出院（单文书与跨文书同事件 + 伴随 not_found/senior）
11. 自动出院手续缺失
12. 自动出院证据跨事件错误拼接
13. 非法主引用
14. 非法冲突引用与 not_found 伴随非空冲突保护
15. 可选字段 null（普通/not_found 安全兼容 vs 自动出院仍严格拒绝 null 证据对象）
16. 引用属于其他文书（主引用与冲突引用）
17. 截断正文（输入超长与输出 finish_reason=length）
18. 纯签名及空模板
19. 文书输入顺序互换
20. 严格与非严格模型输出模式（supports_strict_json_schema True/False）
"""

from __future__ import annotations

import json
import logging
from typing import Any, Sequence

import jsonschema
import pytest

from app.services.luxian_0609.extended_document import discharge_approval_extraction as approval
from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    MAX_TEXT_CHARS,
    PASSAGE_SCHEMA_VERSION,
    DischargeApprovalInput,
    extract_discharge_approval,
)
from test_medqc_747_p0_fix_01_r4_option_c_068 import (
    _r4_payload,
    _run_068_formal_pipeline,
)


class _ConfigurableLLM:
    """支持严格/非严格 JSON Schema 模式与多轮响应记录的合成模型客户端。"""

    def __init__(
        self,
        replies: Sequence[Any],
        *,
        strict_schema: bool = False,
        finish_reason: str = "stop",
    ) -> None:
        self._replies = list(replies)
        self._strict_schema = strict_schema
        self._finish_reason = finish_reason
        self.calls = 0
        self.prompts: list[str] = []
        self.kwargs_history: list[dict[str, Any]] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        idx = self.calls
        self.calls += 1
        self.prompts.append(prompt)
        self.kwargs_history.append(dict(kwargs))
        item = self._replies[min(idx, len(self._replies) - 1)]
        if isinstance(item, Exception):
            raise item
        # 若进入定向恢复调用且响应是完整 items 列表，仅筛选当前 prompt 请求的 local_doc_id。
        if isinstance(item, dict) and isinstance(item.get("items"), list):
            filtered = [
                entry
                for entry in item["items"]
                if isinstance(entry, dict)
                and f'"local_doc_id":"{entry.get("local_doc_id")}"' in prompt
            ]
            if filtered:
                item = {**item, "items": filtered}
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [
                {"message": {"content": content}, "finish_reason": self._finish_reason}
            ],
            "usage": {"prompt_tokens": 110, "completion_tokens": 42, "total_tokens": 152},
            "_api_time": 0.04,
        }


def _auto_ev(consult: str = "", risk: str = "", signed: str = "") -> dict[str, str]:
    return {
        "senior_consulted_passage_id": consult,
        "risk_informed_or_dissuaded_passage_id": risk,
        "form_signed_passage_id": signed,
    }


def _doc_row(doc_id: str, title: str, record_time: str, content: str) -> dict[str, Any]:
    return {
        "document_id": doc_id,
        "document_title": title,
        "record_time": record_time,
        "record_content": content,
    }


# =============================================================================
# 1-3: Codex 核心反例（approved + not_found/senior, junior, unknown）及审计留痕
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_role", "expect_normalized"),
    [
        ("senior", True),
        ("junior", True),
        ("other", True),
        ("unknown", False),
    ],
    ids=["not-found-senior", "not-found-junior", "not-found-other", "not-found-unknown"],
)
async def test_068_approved_with_not_found_redundant_role_recovers_in_single_call_with_audit(
    second_role: str,
    expect_normalized: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """核心契约：doc_01 明确批准 + doc_02 明确 not_found 且无冲突时，安全归一冗余角色，1 次调用完成且全程可审计、不泄密。"""
    caplog.set_level(logging.INFO)
    doc1_text = "姓名：李测试；上级医师同意今日出院。"
    doc2_text = "主任医师查房，患者情况平稳。"
    docs = (
        DischargeApprovalInput("doc_01", "senior_course_record", doc1_text, "上级医师查房记录"),
        DischargeApprovalInput("doc_02", "senior_course_record", doc2_text, "主任医师查房记录"),
    )
    payload = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": second_role, "passage_id": ""},
        ],
    }

    # 1) 提取器级验证
    ext_client = _ConfigurableLLM([payload], strict_schema=False)
    extraction = await extract_discharge_approval(docs, ext_client, numbered_passages=True)
    assert extraction.state == "ready"
    assert extraction.reason_code == "discharge_approval_extracted"
    assert extraction.llm_call_count == ext_client.calls == 1
    assert extraction.failed_doc_ids == ()
    a1, a2 = extraction.assertions
    assert (a1.opinion, a1.role, a1.raw_role, a1.role_normalization_reason) == ("approved", "senior", None, "")
    assert (a2.opinion, a2.role, a2.source_span, a2.quote) == ("not_found", "unknown", None, "")
    if expect_normalized:
        assert a2.raw_role == second_role
        assert a2.role_normalization_reason == "not_found_empty_ref_redundant_role"
        assert (
            f"LX0609 discharge_approval_role_normalized local_doc_id=doc_02 raw_role={second_role} "
            "normalized_role=unknown opinion=not_found reason=not_found_empty_ref_redundant_role"
        ) in caplog.text
    else:
        assert a2.raw_role is None
        assert a2.role_normalization_reason == ""
    assert "李测试" not in caplog.text

    # 2) 完整正式规则链路（冻结取材 -> 执行 -> 归约 -> 最终 DTO）
    rows = {
        "senior_course_record": [
            _doc_row("doc-1", "上级医师查房记录", "2026-07-03 08:00:00", "上级医师同意今日出院。"),
            _doc_row("doc-2", "主任医师查房记录", "2026-07-03 09:00:00", doc2_text),
        ]
    }
    pipe_client = _ConfigurableLLM([payload], strict_schema=False)
    canonical, execution = await _run_068_formal_pipeline(rows, pipe_client, mode="pdf_verified")
    assert canonical["status"] == "compliant"
    assert canonical["reason_code"] == "requirement_satisfied"
    assert execution.llm_call_count == pipe_client.calls == 1


# =============================================================================
# 4: approved + unknown（区分合法 unknown 与非法 unknown/senior，禁止把 unknown 转成 not_found）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_unknown_is_never_silently_converted_to_not_found() -> None:
    rows = {
        "senior_course_record": [
            _doc_row("d1", "上级医师查房记录", "2026-07-03 08:00:00", "上级医师同意今日出院。"),
            _doc_row("d2", "主任医师查房记录", "2026-07-03 09:00:00", "主任医师查房：出院事宜表述含糊。"),
        ]
    }
    # 4a) approved + unknown/unknown/"" -> 正向有效批准不受无关 unknown 破坏 -> compliant
    p_valid_unknown = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "unknown", "role": "unknown", "passage_id": ""},
    )
    c_ok, ex_ok = await _run_068_formal_pipeline(rows, _ConfigurableLLM([p_valid_unknown]), mode="pdf_verified")
    assert c_ok["status"] == "compliant" and ex_ok.llm_call_count == 1

    # 4b) approved + unknown/senior/"" -> 绝不得静默归一为 not_found，触发 1 次恢复；仍非法则 technical_error
    p_bad_unknown_role = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "unknown", "role": "senior", "passage_id": ""},
    )
    c_err, ex_err = await _run_068_formal_pipeline(
        rows, _ConfigurableLLM([p_bad_unknown_role, p_bad_unknown_role]), mode="pdf_verified"
    )
    assert c_err["status"] == "technical_error"
    assert c_err["reason_code"] == "model_invalid_output"
    assert ex_err.llm_call_count == 2

    # 4c) not_found/senior/"" + unknown/unknown/"" -> 归一化后仍存在 unknown -> data_gap，绝不误判 non_compliant
    p_nf_and_unk = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "not_found", "role": "senior", "passage_id": ""},
        {"local_doc_id": "doc_02", "opinion": "unknown", "role": "unknown", "passage_id": ""},
    )
    c_gap, ex_gap = await _run_068_formal_pipeline(rows, _ConfigurableLLM([p_nf_and_unk]), mode="pdf_verified")
    assert c_gap["status"] == "data_gap"
    assert c_gap["reason_code"] == "positive_assertion_not_explicit"
    assert ex_gap.llm_call_count == 1


# =============================================================================
# 5-8: approved + denied / 真实撤回 / 撤回后再批准 / 后续普通查房 / 后续院外继续治疗
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_approved_with_denied_revocation_reapproval_routine_and_postdischarge_care() -> None:
    # 5) approved + 后续 denied（跨文书） -> 保守 data_gap(association_failed)，绝不误合规
    rows_denied = {
        "senior_course_record": [
            _doc_row("d1", "主任医师查房记录", "2026-07-03 08:00:00", "主任医师查房：同意今日出院。"),
            _doc_row("d2", "主任医师查房记录", "2026-07-03 10:00:00", "主任医师查房：患者突发发热，不同意今日出院，继续住院观察。"),
        ]
    }
    p_denied = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "denied", "role": "senior", "passage_id": "doc_02:1"},
    )
    c_denied, _ = await _run_068_formal_pipeline(rows_denied, _ConfigurableLLM([p_denied]), mode="pdf_verified")
    assert c_denied["status"] == "data_gap" and c_denied["reason_code"] == "association_failed"

    # 6a) 单文书先同意后真实撤回 -> non_compliant（绝不误合规）
    rows_single_revoke = {
        "senior_course_record": [
            _doc_row(
                "d-rev",
                "主任医师查房记录",
                "2026-07-03 09:00:00",
                "上午主任医师同意今日出院。午后高热寒战，主任医师决定撤回出院决定，暂缓出院继续抗感染。",
            )
        ]
    }
    p_single_revoke = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "denied", "role": "senior", "passage_id": "doc_01:2"}
    )
    c_rev, _ = await _run_068_formal_pipeline(rows_single_revoke, _ConfigurableLLM([p_single_revoke]), mode="pdf_verified")
    assert c_rev["status"] == "non_compliant" and c_rev["reason_code"] == "requirement_violated"

    # 6b) 先撤回/拒绝，后由上级医师再次明确批准（跨文书时间更晚） -> compliant
    rows_reapprove = {
        "senior_course_record": [
            _doc_row("d-deny", "主任医师查房记录", "2026-07-02 10:00:00", "主任医师查房：暂不同意出院，先复查血象。"),
            _doc_row("d-reap", "主任医师查房记录", "2026-07-03 09:00:00", "主任医师再次查房：指标正常，明确批准今日办理出院。"),
        ]
    }
    p_reap = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "denied", "role": "senior", "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
    )
    c_reap, _ = await _run_068_formal_pipeline(rows_reapprove, _ConfigurableLLM([p_reap]), mode="pdf_verified")
    assert c_reap["status"] == "compliant" and c_reap["reason_code"] == "requirement_satisfied"

    # 7) approved + 后续普通查房（not_found/senior） -> compliant (1次调用)
    rows_routine = {
        "senior_course_record": [
            _doc_row("d-ap", "副主任医师查房记录", "2026-07-02 16:00:00", "副主任医师查房：病情稳定，同意明日办理出院。"),
            _doc_row("d-rt", "主任医师查房记录", "2026-07-03 08:30:00", "主任医师查房：患者夜间睡眠可，双肺呼吸音清，生命体征平稳。"),
        ]
    }
    p_routine = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": ""},
    )
    c_rt, ex_rt = await _run_068_formal_pipeline(rows_routine, _ConfigurableLLM([p_routine]), mode="pdf_verified")
    assert c_rt["status"] == "compliant" and ex_rt.llm_call_count == 1

    # 8) approved + 后续院外继续治疗/门诊随访（not_found/senior） -> compliant (1次调用)
    rows_post = {
        "senior_course_record": [
            _doc_row("d-ap2", "主任医师查房记录", "2026-07-02 17:00:00", "主任医师查房：准予明日带药出院。"),
            _doc_row("d-out", "主治医师查房记录", "2026-07-03 08:30:00", "主治医师查房：交代出院后院外继续口服药物巩固治疗，两周后专科门诊复查。"),
        ]
    }
    c_post, ex_post = await _run_068_formal_pipeline(rows_post, _ConfigurableLLM([p_routine]), mode="pdf_verified")
    assert c_post["status"] == "compliant" and ex_post.llm_call_count == 1


# =============================================================================
# 9: 多篇均 not_found（完整材料 non_compliant、未证 CDM data_gap，绝不误合规）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_status", "expected_reason"),
    [
        ("pdf_verified", "non_compliant", "requirement_violated"),
        ("cdm_verified", "non_compliant", "requirement_violated"),
        ("cdm_unproven", "data_gap", "source_readiness_unproven"),
    ],
)
async def test_068_all_docs_not_found_with_redundant_roles_never_compliant(
    mode: str, expected_status: str, expected_reason: str
) -> None:
    rows = {
        "senior_course_record": [
            _doc_row("nf-1", "主任医师查房记录", "2026-07-02 09:00:00", "主任医师查房：继续观察病情变化。"),
            _doc_row("nf-2", "副主任医师查房记录", "2026-07-03 09:00:00", "副主任医师查房：神清，查体稳定，出院后院外继续规律服药。"),
        ],
        "daily_course_record": [
            _doc_row("nf-3", "日常病程记录", "2026-07-03 10:00:00", "住院医师记录：一般情况可，生命体征平稳。"),
        ],
    }
    payload = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "not_found", "role": "junior", "passage_id": ""},
        {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": ""},
        {"local_doc_id": "doc_03", "opinion": "not_found", "role": "senior", "passage_id": ""},
    )
    canonical, ex = await _run_068_formal_pipeline(rows, _ConfigurableLLM([payload]), mode=mode)
    assert canonical["status"] == expected_status
    assert canonical["reason_code"] == expected_reason
    assert ex.llm_call_count == 1


# =============================================================================
# 10-12: 自动出院（三项齐全、手续缺失、跨事件错误拼接）+ 伴随 not_found/senior
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_auto_discharge_complete_missing_and_cross_event_stitch_guards() -> None:
    # 10) 明确自动出院（三项齐全）+ 同窗另一篇普通查房 not_found/senior -> compliant (1次调用)
    rows_auto_ok = {
        "daily_course_record": [
            _doc_row(
                "auto-ok",
                "日常病程记录",
                "2026-07-03 08:30:00",
                "家属坚决要求自动出院，已反复劝阻并告知离院猝死风险，已请示主任医师，家属签署《自动出院书》后离院。",
            ),
        ],
        "senior_course_record": [
            _doc_row("sen-nf", "主任医师查房记录", "2026-07-02 15:00:00", "主任医师查房：病情危重，继续抢救治疗。"),
        ],
    }
    p_auto_ok = _r4_payload(
        {
            "local_doc_id": "doc_01",
            "discharge_context": "automatic",
            "opinion": "automatic_discharge",
            "role": "senior",
            "passage_id": "doc_01:1",
            "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", "doc_01:1"),
            "automatic_discharge_event_id": "auto_evt_1",
            "automatic_discharge_event_status": "active",
        },
        {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": ""},
    )
    c_ok, ex_ok = await _run_068_formal_pipeline(rows_auto_ok, _ConfigurableLLM([p_auto_ok]), mode="pdf_verified")
    assert c_ok["status"] == "compliant"
    assert c_ok["customer_display_facts"]["approval_path"] == "automatic_discharge"
    assert ex_ok.llm_call_count == 1

    # 11) 自动出院手续缺失（缺风险告知）+ 另一篇 not_found/senior -> non_compliant，绝不误放行
    p_auto_miss = _r4_payload(
        {
            "local_doc_id": "doc_01",
            "discharge_context": "automatic",
            "opinion": "automatic_discharge",
            "role": "senior",
            "passage_id": "doc_01:1",
            "automatic_discharge_evidence": _auto_ev("doc_01:1", "", "doc_01:1"),
            "automatic_discharge_event_id": "auto_evt_1",
            "automatic_discharge_event_status": "active",
        },
        {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": ""},
    )
    c_miss, _ = await _run_068_formal_pipeline(rows_auto_ok, _ConfigurableLLM([p_auto_miss]), mode="pdf_verified")
    assert c_miss["status"] == "non_compliant" and c_miss["reason_code"] == "requirement_violated"

    # 12) 自动出院证据跨事件错误拼接（事件1已撤回 + 事件2仅签字） -> 严禁拼接为合规 -> non_compliant
    rows_stitch = {
        "daily_course_record": [
            _doc_row("st-1", "日常病程记录", "2026-07-02 15:00:00", "第一次自动出院申请：已请示主任医师并劝阻告知风险，后家属撤回。"),
            _doc_row("st-2", "日常病程记录", "2026-07-03 09:00:00", "第二次自动出院申请：家属签署《自动出院书》。"),
        ]
    }
    p_stitch = _r4_payload(
        {
            "local_doc_id": "doc_01",
            "discharge_context": "automatic",
            "opinion": "denied",
            "role": "other",
            "passage_id": "doc_01:1",
            "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", ""),
            "automatic_discharge_event_id": "evt_1",
            "automatic_discharge_event_status": "revoked",
        },
        {
            "local_doc_id": "doc_02",
            "discharge_context": "automatic",
            "opinion": "patient_request",
            "role": "other",
            "passage_id": "doc_02:1",
            "automatic_discharge_evidence": _auto_ev("", "", "doc_02:1"),
            "automatic_discharge_event_id": "evt_2",
            "automatic_discharge_event_status": "active",
        },
    )
    c_st, _ = await _run_068_formal_pipeline(rows_stitch, _ConfigurableLLM([p_stitch]), mode="pdf_verified")
    assert c_st["status"] == "non_compliant" and c_st["reason_code"] == "requirement_violated"


# =============================================================================
# 13, 14, 16: 非法主引用、非法冲突引用、not_found 伴随冲突/自动事实保护、跨文书错误引用
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "doc2_item", "expected_calls"),
    [
        (
            "invalid-primary-ref-on-not-found",
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": "doc_02:99"},
            1,
        ),
        (
            "cross-doc-primary-ref-on-not-found",
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": "doc_01:1"},
            1,
        ),
        (
            "invalid-conflict-ref-on-not-found-unknown",
            {
                "local_doc_id": "doc_02",
                "opinion": "not_found",
                "role": "unknown",
                "passage_id": "",
                "conflicting_passage_id": "doc_02:99",
            },
            1,
        ),
        (
            "cross-doc-conflict-ref-on-not-found-unknown",
            {
                "local_doc_id": "doc_02",
                "opinion": "not_found",
                "role": "unknown",
                "passage_id": "",
                "conflicting_passage_id": "doc_01:1",
            },
            1,
        ),
        (
            "non-empty-conflict-ref-blocks-not-found-role-normalization",
            {
                "local_doc_id": "doc_02",
                "opinion": "not_found",
                "role": "senior",
                "passage_id": "",
                "conflicting_passage_id": "doc_02:1",
            },
            2,
        ),
        (
            "automatic-context-blocks-not-found-role-normalization",
            {
                "local_doc_id": "doc_02",
                "discharge_context": "automatic",
                "opinion": "not_found",
                "role": "senior",
                "passage_id": "",
                "automatic_discharge_evidence": _auto_ev(),
            },
            2,
        ),
        (
            "non-empty-auto-ev-blocks-not-found-role-normalization",
            {
                "local_doc_id": "doc_02",
                "opinion": "not_found",
                "role": "senior",
                "passage_id": "",
                "automatic_discharge_evidence": _auto_ev(consult="doc_02:1"),
            },
            2,
        ),
        (
            "non-empty-event-id-blocks-not-found-role-normalization",
            {
                "local_doc_id": "doc_02",
                "opinion": "not_found",
                "role": "senior",
                "passage_id": "",
                "automatic_discharge_event_id": "evt_1",
            },
            2,
        ),
        (
            "active-event-status-blocks-not-found-role-normalization",
            {
                "local_doc_id": "doc_02",
                "opinion": "not_found",
                "role": "senior",
                "passage_id": "",
                "automatic_discharge_event_status": "active",
            },
            2,
        ),
    ],
)
async def test_068_invalid_refs_cross_doc_refs_and_conflict_facts_are_strictly_rejected(
    case_id: str, doc2_item: dict[str, Any], expected_calls: int
) -> None:
    rows = {
        "senior_course_record": [
            _doc_row("g1", "上级医师查房记录", "2026-07-03 08:00:00", "上级医师同意今日出院。"),
            _doc_row("g2", "主任医师查房记录", "2026-07-03 09:00:00", "主任医师查房，患者情况平稳。"),
        ]
    }
    payload = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
            doc2_item,
        ],
    }
    canonical, ex = await _run_068_formal_pipeline(
        rows, _ConfigurableLLM([payload, payload]), mode="pdf_verified"
    )
    assert canonical["status"] == "technical_error", f"{case_id} unexpectedly got {canonical}"
    assert canonical["reason_code"] == "model_invalid_output"
    assert ex.llm_call_count == expected_calls


# =============================================================================
# 15: 可选字段 null（非自动出院场景安全兼容 vs 自动出院场景严格拒绝）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_optional_fields_null_allowed_on_ordinary_but_rejected_on_automatic() -> None:
    rows = {
        "senior_course_record": [
            _doc_row("n1", "上级医师查房记录", "2026-07-03 08:00:00", "上级医师同意今日出院。"),
            _doc_row("n2", "主任医师查房记录", "2026-07-03 09:00:00", "主任医师查房：病情平稳。"),
        ]
    }
    # 15a) 普通/not_found 场景下可选字段显式为 null（含非自动出院空证据槽为 null） -> 安全兼容，1次调用合规
    payload_nulls = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {
                "local_doc_id": "doc_01",
                "opinion": "approved",
                "role": "senior",
                "passage_id": "doc_01:1",
                "discharge_context": None,
                "conflicting_passage_id": None,
                "automatic_discharge_evidence": None,
                "automatic_discharge_event_id": None,
                "automatic_discharge_event_status": None,
            },
            {
                "local_doc_id": "doc_02",
                "opinion": "not_found",
                "role": "senior",
                "passage_id": "",
                "discharge_context": None,
                "conflicting_passage_id": None,
                "automatic_discharge_evidence": {
                    "senior_consulted_passage_id": None,
                    "risk_informed_or_dissuaded_passage_id": None,
                    "form_signed_passage_id": None,
                },
                "automatic_discharge_event_id": None,
                "automatic_discharge_event_status": None,
            },
        ],
    }
    c_ok, ex_ok = await _run_068_formal_pipeline(rows, _ConfigurableLLM([payload_nulls]), mode="pdf_verified")
    assert c_ok["status"] == "compliant" and ex_ok.llm_call_count == 1

    # 15b) 自动出院场景下 automatic_discharge_evidence 为 null -> 仍严格拒绝（保护 P0-1）
    payload_auto_null = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {
                "local_doc_id": "doc_01",
                "discharge_context": "automatic",
                "opinion": "automatic_discharge",
                "role": "senior",
                "passage_id": "doc_01:1",
                "automatic_discharge_evidence": None,
            },
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "unknown", "passage_id": ""},
        ],
    }
    c_bad, ex_bad = await _run_068_formal_pipeline(rows, _ConfigurableLLM([payload_auto_null]), mode="pdf_verified")
    assert c_bad["status"] == "technical_error" and c_bad["reason_code"] == "model_invalid_output"
    assert ex_bad.llm_call_count == 1

    # 15c) 必需字段 passage_id 为 null -> 严格拒绝
    payload_pid_null = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": None},
        ],
    }
    c_pid, ex_pid = await _run_068_formal_pipeline(rows, _ConfigurableLLM([payload_pid_null]), mode="pdf_verified")
    assert c_pid["status"] == "technical_error" and c_pid["reason_code"] == "model_invalid_output"
    assert ex_pid.llm_call_count == 1


# =============================================================================
# 17-18: 截断正文、纯签名及空模板保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_truncated_text_and_empty_signature_template_guards() -> None:
    # 17a) 输出截断 finish_reason=length -> technical_error(model_output_truncated)，不触发无意义重试
    rows_ok = {
        "senior_course_record": [
            _doc_row("t1", "主任医师查房记录", "2026-07-03 08:00:00", "主任医师查房：同意今日出院。"),
        ]
    }
    trunc_client = _ConfigurableLLM(['{"schema_version":'], finish_reason="length")
    c_trunc, ex_trunc = await _run_068_formal_pipeline(rows_ok, trunc_client, mode="pdf_verified")
    assert c_trunc["status"] == "technical_error"
    assert c_trunc["reason_code"] == "model_output_truncated"
    assert ex_trunc.llm_call_count == 1

    # 17b) 输入超长 > MAX_TEXT_CHARS -> data_gap(source_truncated)，0 次调用
    rows_huge = {
        "senior_course_record": [
            _doc_row("t2", "主任医师查房记录", "2026-07-03 08:00:00", "病程正文。" * (MAX_TEXT_CHARS // 4 + 10)),
        ]
    }
    huge_client = _ConfigurableLLM([])
    c_huge, ex_huge = await _run_068_formal_pipeline(rows_huge, huge_client, mode="pdf_verified")
    assert c_huge["status"] == "data_gap"
    assert c_huge["reason_code"] == "source_truncated"
    assert ex_huge.llm_call_count == 0

    # 18a) 纯签名/空模板病程 -> data_gap(required_field_missing)，0 次调用
    rows_shell = {
        "senior_course_record": [
            _doc_row("s1", "主任医师查房记录", "2026-07-03 08:00:00", "主任医师签名：   "),
        ]
    }
    c_shell, ex_shell = await _run_068_formal_pipeline(rows_shell, _ConfigurableLLM([]), mode="pdf_verified")
    assert c_shell["status"] == "data_gap"
    assert c_shell["reason_code"] == "required_field_missing"
    assert ex_shell.llm_call_count == 0

    # 18b) 仅含出院医嘱模板段落被模型误判 approved -> 定向复核转 not_found/senior -> 正常归一并检出 non_compliant
    rows_tpl = {
        "senior_course_record": [
            _doc_row("s2", "副主任医师查房记录", "2026-07-03 08:00:00", "副主任医师查房：生命体征平稳。出院医嘱：清淡饮食，门诊随访。"),
        ]
    }
    p_first = _r4_payload({"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:2"})
    p_recheck = _r4_payload({"local_doc_id": "doc_01", "opinion": "not_found", "role": "senior", "passage_id": ""})
    c_tpl, ex_tpl = await _run_068_formal_pipeline(
        rows_tpl, _ConfigurableLLM([p_first, p_recheck]), mode="pdf_verified"
    )
    assert c_tpl["status"] == "non_compliant" and c_tpl["reason_code"] == "requirement_violated"
    assert ex_tpl.llm_call_count == 2


# =============================================================================
# 19: 文书输入顺序互换（approved 与 not_found/senior 互换；approved 与 denied 互换保持时序语义）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_document_input_order_invariance() -> None:
    doc_approved = _doc_row("ord-ap", "上级医师查房记录", "2026-07-03 08:00:00", "上级医师同意今日出院。")
    doc_routine = _doc_row("ord-nf", "主任医师查房记录", "2026-07-03 09:00:00", "主任医师查房，患者情况平稳。")

    # 正序：[approved, not_found/senior]
    p_ab = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": ""},
    )
    c_ab, ex_ab = await _run_068_formal_pipeline(
        {"senior_course_record": [doc_approved, doc_routine]},
        _ConfigurableLLM([p_ab]),
        mode="pdf_verified",
    )

    # 逆序：[not_found/senior, approved]
    p_ba = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "not_found", "role": "senior", "passage_id": ""},
        {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
    )
    c_ba, ex_ba = await _run_068_formal_pipeline(
        {"senior_course_record": [doc_routine, doc_approved]},
        _ConfigurableLLM([p_ba]),
        mode="pdf_verified",
    )

    assert (c_ab["status"], c_ab["reason_code"], ex_ab.llm_call_count) == ("compliant", "requirement_satisfied", 1)
    assert (c_ba["status"], c_ba["reason_code"], ex_ba.llm_call_count) == ("compliant", "requirement_satisfied", 1)

    # 跨文书 approved(08:00) + denied(10:00) 即使输入列表倒序排列，按权威时间戳仍识别后续撤回冲突 -> data_gap
    doc_later_denied = _doc_row("ord-dn", "主任医师查房记录", "2026-07-03 10:00:00", "主任医师查房：发热暂缓出院，不同意今日出院。")
    p_dn_first = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "denied", "role": "senior", "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
    )
    c_dn, _ = await _run_068_formal_pipeline(
        {"senior_course_record": [doc_later_denied, doc_approved]},
        _ConfigurableLLM([p_dn_first]),
        mode="pdf_verified",
    )
    assert c_dn["status"] == "data_gap" and c_dn["reason_code"] == "association_failed"


# =============================================================================
# 20: 严格与非严格模型输出模式 + Prompt / 恢复 Prompt 契约核验
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_068_strict_and_non_strict_output_modes_and_prompt_contract() -> None:
    docs = (
        DischargeApprovalInput("doc_01", "senior_course_record", "上级医师同意今日出院。", "上级医师查房记录"),
        DischargeApprovalInput("doc_02", "senior_course_record", "主任医师查房，患者情况平稳。", "主任医师查房记录"),
    )
    canonical_payload = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "unknown", "passage_id": ""},
        ],
    }
    redundant_role_payload = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": ""},
        ],
    }

    # 20a) 严格模式：下发 strict json_schema，规范返回通过 Schema 校验；冗余角色在 Schema 侧仍引导输出 canonical unknown
    strict_client = _ConfigurableLLM([canonical_payload], strict_schema=True)
    res_strict = await extract_discharge_approval(docs, strict_client, numbered_passages=True)
    assert res_strict.state == "ready" and strict_client.calls == 1
    rf = strict_client.kwargs_history[0].get("response_format")
    assert isinstance(rf, dict) and rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True
    schema = rf["json_schema"]["schema"]
    validator = jsonschema.Draft202012Validator(schema)
    assert validator.is_valid(canonical_payload) is True
    assert validator.is_valid(redundant_role_payload) is False

    # 20b) 非严格模式：不下发 json_schema，解析器通过安全契约兼容处理冗余角色且留痕
    nonstrict_client = _ConfigurableLLM([redundant_role_payload], strict_schema=False)
    res_nonstrict = await extract_discharge_approval(docs, nonstrict_client, numbered_passages=True)
    assert res_nonstrict.state == "ready" and nonstrict_client.calls == 1
    assert "response_format" not in nonstrict_client.kwargs_history[0]
    assert res_nonstrict.assertions[1].role == "unknown"
    assert res_nonstrict.assertions[1].raw_role == "senior"
    assert res_nonstrict.assertions[1].role_normalization_reason == "not_found_empty_ref_redundant_role"

    # 20c) 首次 Prompt 清晰区分出院意见表达者身份与普通查房医师身份
    first_prompt = nonstrict_client.prompts[0]
    assert "出院审批/离院意见表达者" in first_prompt
    assert "不要按查房医师身份填senior或junior" in first_prompt

    # 20d) 恢复 Prompt 明确区分 not_found 与 unknown（当确实触发 passage_reference_missing 时）
    bad_approved_empty = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": ""},
            {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": ""},
        ],
    }
    repaired_doc1 = {
        "schema_version": PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
        ],
    }
    rec_client = _ConfigurableLLM([bad_approved_empty, repaired_doc1], strict_schema=False)
    res_rec = await extract_discharge_approval(docs, rec_client, numbered_passages=True)
    assert res_rec.state == "ready" and rec_client.calls == 2
    assert 'opinion="not_found"' in rec_client.prompts[1]
    assert 'opinion="unknown"' in rec_client.prompts[1]
    # doc_02 首轮已安全归一，不应被卷入 doc_01 的恢复请求中
    assert '"local_doc_id":"doc_01"' in rec_client.prompts[1]
    assert '"local_doc_id":"doc_02"' not in rec_client.prompts[1]
    assert res_rec.assertions[1].raw_role == "senior"
    assert res_rec.assertions[1].role_normalization_reason == "not_found_empty_ref_redundant_role"


# =============================================================================
# 附加：其他安全保护边界（下级医师建议、患者要求、附条件批准均不得误放行）
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "source_type", "text", "opinion", "role"),
    [
        ("junior-cannot-impersonate-senior", "daily_course_record", "住院医师建议明日办理出院。", "approved", "junior"),
        ("patient-request-cannot-replace-approval", "daily_course_record", "患者及家属坚决要求今日出院。", "patient_request", "other"),
        ("conditional-not-compliant", "senior_course_record", "主任医师查房：若复查血常规正常可予出院。", "conditional", "senior"),
    ],
)
async def test_068_non_senior_patient_and_conditional_guards_preserved_with_not_found_peer(
    case_id: str, source_type: str, text: str, opinion: str, role: str
) -> None:
    rows = {
        source_type: [_doc_row(case_id, "病程记录", "2026-07-03 08:00:00", text)],
        "senior_course_record": [
            _doc_row("peer-nf", "主任医师查房记录", "2026-07-03 09:00:00", "主任医师查房：生命体征平稳。"),
        ],
    }
    if source_type == "senior_course_record":
        rows = {
            "senior_course_record": [
                _doc_row(case_id, "主任医师查房记录", "2026-07-03 08:00:00", text),
                _doc_row("peer-nf", "副主任医师查房记录", "2026-07-03 09:00:00", "副主任医师查房：生命体征平稳。"),
            ]
        }
    payload = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": opinion, "role": role, "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "not_found", "role": "senior", "passage_id": ""},
    )
    canonical, ex = await _run_068_formal_pipeline(rows, _ConfigurableLLM([payload]), mode="pdf_verified")
    assert canonical["status"] == "non_compliant", f"{case_id} got {canonical}"
    assert canonical["reason_code"] == "requirement_violated"
    assert ex.llm_call_count == 1
