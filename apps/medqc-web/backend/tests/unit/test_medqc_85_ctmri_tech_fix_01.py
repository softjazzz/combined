"""MEDQC-85-CTMRI-TECH-FIX-01 专项永久回归：
1. 06-01-01（19项 model_invalid_output）：JSON 格式兼容、13类脱敏子因、局部受控修正重试（不重问已通过项）、不可恢复保留技术异常；
2. 06-01-04（2项 model_invalid_output）：JSON 围栏/尾文大括号兼容、细分子因、多事件局部恢复（不重问已通过事件）、截断识别；
3. 429 限流（4项 model_rate_limited）：Retry-After 解析、有界指数退避+抖动、同 logical_call_id 递增 attempt_no、防双层乘算重试、时间预算守卫与不重复扣费。
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from typing import Any

import httpx
import pytest

from app.core import http as http_mod
from app.services import qc_llm_client as qc_llm_client_mod
from app.services.qc_llm_client import SichuanQCLLMClient
from app.services.qc_execution_errors import SafeExecutionError
from app.services.luxian_0609 import native_exam_lab_execution as native
from app.services.luxian_0609.ct_order_course_consistency import (
    CtFactParseError,
    SCHEMA_VERSION as CT_SCHEMA_VERSION,
    decode_ct_fact_payload,
    evaluate_ct_review,
    extract_json_object_from_model_text,
)
from app.services.luxian_0609.exam_lab_fact_extraction import (
    ExamLabFactParseError,
    ExamLabSingleEvent,
    ExamLabTextProjection,
    MULTI_EVENT_SCHEMA_VERSION,
    parse_exam_lab_fact_response,
    parse_exam_lab_fact_response_isolated,
)
from app.services.luxian_0609.execution_time_budget import execution_time_budget
from app.services.luxian_0609.llm_prompt_privacy import wrap_luxian_0609_llm_client
from test_luxian_0609_ct_order_course_consistency import (
    RULE_ID as CT_RULE_ID,
    REPORT_RULE_ID as CT_REPORT_RULE_ID,
    _rows as _ct_rows,
    _session as _ct_session,
)
from test_luxian_0609_guidance_event_execution import _mixed_projection_and_payload


def _multi_order_ct_rows() -> dict[str, list[dict[str, Any]]]:
    rows = _ct_rows()
    rows["inpat_nondrug_order.exam_lab_order"].append(
        {
            "order_id": "ORD-CT-2",
            "order_name": "上腹部CT平扫",
            "order_status": "已执行",
            "prescribed_datetime": "2026-06-02 09:05:00",
        }
    )
    rows["exam_master"].append(
        {
            "exam_id": "EX-CT-2",
            "order_id": "ORD-CT-2",
            "exam_name": "上腹部CT平扫",
            "exam_time": "2026-06-02 10:15:00",
            "exam_status": "已完成",
        }
    )
    rows["exam_item_report"].append(
        {
            "document_id": "RPT-CT-2",
            "exam_id": "EX-CT-2",
            "order_id": "ORD-CT-2",
            "exam_name": "上腹部CT平扫",
            "exam_conclusion": "肝脏未见明显异常",
            "report_time": "2026-06-02 11:30:00",
            "report_status": "已审核",
        }
    )
    rows["daily_course_record"][0]["record_content"] = (
        "2026-06-02 行胸部CT平扫提示双肺未见明显异常；同日行上腹部CT平扫提示肝脏未见明显异常。"
    )
    return rows


class _RecordingCtClient:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []
        self.kwargs_list: list[dict[str, Any]] = []

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        self.kwargs_list.append(dict(kwargs))
        return self.responses.pop(0)


def _msg_resp(content: str, *, finish_reason: str = "stop") -> dict[str, Any]:
    return {
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
    }


# ==================== 1. 06-01-01 JSON 格式兼容与脱敏子因 ====================

@pytest.mark.parametrize(
    "raw_text",
    [
        '```json\n{"schema_version":"ct-order-course-facts-v3","events":[],"unmatched_current_clause_ids":[]}\n```',
        '<think>先核对部位</think>\n以下是核对结果：\n{"schema_version":"ct-order-course-facts-v3","events":[],"unmatched_current_clause_ids":[]}\n核对结束。',
        '\ufeff{"schema_version":"ct-order-course-facts-v3","events":[],"unmatched_current_clause_ids":[]}\n附注：{无}',
    ],
    ids=["markdown-fence", "think-plus-prose", "bom-plus-trailing-brace"],
)
def test_ct_json_extractor_accepts_wrapped_single_object(raw_text: str) -> None:
    payload = decode_ct_fact_payload(_msg_resp(raw_text))
    assert payload["schema_version"] == CT_SCHEMA_VERSION
    assert payload["events"] == []


def test_ct_json_extractor_rejects_conflicting_multiple_schema_objects() -> None:
    ambiguous = (
        '{"schema_version":"ct-order-course-facts-v3","events":[],"unmatched_current_clause_ids":[]}\n'
        '{"schema_version":"ct-order-course-facts-v3","events":[{"a":1}],"unmatched_current_clause_ids":[]}'
    )
    payload, kind = extract_json_object_from_model_text(
        ambiguous, preferred_keys=("schema_version", "events"),
    )
    assert payload is None and kind == "json_decode"


@pytest.mark.parametrize(
    "resp,expected_kind",
    [
        (_msg_resp("   "), "empty_response"),
        (_msg_resp('{"schema_version":"ct-order-course-facts-v3","events":[', finish_reason="length"), "output_truncated"),
        (_msg_resp("本次检查已记录，未见矛盾。"), "not_json"),
        (_msg_resp("{broken json}"), "json_decode"),
    ],
)
def test_decode_ct_fact_payload_subcodes(resp: dict[str, Any], expected_kind: str) -> None:
    with pytest.raises(CtFactParseError) as caught:
        decode_ct_fact_payload(resp)
    assert caught.value.failure_kind == expected_kind


@pytest.mark.asyncio
async def test_ct_060101_markdown_fence_succeeds_first_pass_without_retry() -> None:
    snapshot, materials = _ct_session(_ct_rows())
    good_json = json.dumps(
        {
            "schema_version": CT_SCHEMA_VERSION,
            "events": [
                {
                    "event_position": 1,
                    "order_position": 1,
                    "record_state": "consistent_description",
                    "clause_ids": ["C1"],
                }
            ],
            "unmatched_current_clause_ids": [],
        },
        ensure_ascii=False,
    )
    client = _RecordingCtClient([_msg_resp(f"```json\n{good_json}\n```")])
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(CT_RULE_ID,),
        decision_rule_ids=(CT_RULE_ID,),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=client,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
    )
    decisions = {d.rule_id: d for d in result.decisions}
    assert decisions[CT_RULE_ID].qc_direction.value == "satisfied"
    assert result.llm_call_count == 1
    assert result.model_execution_stats["first_success_rule_count"] == 1
    assert result.model_execution_stats["retried_rule_count"] == 0
    assert result.parse_failure_diagnostics == ()


@pytest.mark.asyncio
async def test_ct_060101_partial_repair_only_retries_failed_order_not_succeeded_order() -> None:
    """两项医嘱中第1项已通过、第2项因 absent 误带 clause_ids 失败：局部补修只重问第2项。"""
    snapshot, materials = _ct_session(_multi_order_ct_rows())
    first_bad = json.dumps(
        {
            "schema_version": CT_SCHEMA_VERSION,
            "events": [
                {
                    "event_position": 1,
                    "order_position": 1,
                    "record_state": "consistent_description",
                    "clause_ids": ["C1"],
                },
                {
                    "event_position": 2,
                    "order_position": 1,
                    "record_state": "absent",
                    "clause_ids": ["C1"],  # 典型模型违约：absent 夹带 clause_ids
                },
            ],
            "unmatched_current_clause_ids": [],
        },
        ensure_ascii=False,
    )
    repair_ok = json.dumps(
        {
            "schema_version": CT_SCHEMA_VERSION,
            "events": [
                {
                    "event_position": 2,
                    "order_position": 1,
                    "record_state": "consistent_description",
                    "clause_ids": ["C1"],
                }
            ],
            "unmatched_current_clause_ids": [],
        },
        ensure_ascii=False,
    )
    client = _RecordingCtClient([_msg_resp(first_bad), _msg_resp(repair_ok)])
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(CT_RULE_ID,),
        decision_rule_ids=(CT_RULE_ID,),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=client,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
    )
    decisions = {d.rule_id: d for d in result.decisions}
    assert decisions[CT_RULE_ID].qc_direction.value == "satisfied"
    assert result.llm_call_count == 2
    assert result.model_execution_stats["retried_rule_count"] == 1
    assert result.model_execution_stats["recovered_rule_count"] == 1
    assert result.model_execution_stats["first_success_rule_count"] == 0
    # 验证局部补修 Prompt 的 events 目录仅包含失败项 event_position=2，绝不重发已通过的 event_position=1
    assert len(client.prompts) == 2
    repair_prompt = client.prompts[1]
    assert "局部格式补修" in repair_prompt
    untrusted_json = repair_prompt.split("<UNTRUSTED_CLINICAL_DATA>\n", 1)[1].rsplit("\n</UNTRUSTED_CLINICAL_DATA>", 1)[0]
    repair_payload_in = json.loads(untrusted_json)
    assert len(repair_payload_in["events"]) == 1
    assert repair_payload_in["events"][0]["event_position"] == 2
    assert len(result.parse_failure_diagnostics) == 1
    diag = result.parse_failure_diagnostics[0]
    assert diag["rule_id"] == CT_RULE_ID
    assert diag["failure_kind"] == "evidence_state_mismatch"
    assert diag["retried"] is True
    assert diag["recovered"] is True
    assert diag["partial_repair"] is True
    assert diag["repaired_pair_count"] == 1


@pytest.mark.asyncio
async def test_ct_060101_unrecoverable_output_stays_technical_error_and_marks_truncated() -> None:
    """不可恢复时禁止伪造结果或降级，且截断场景精确落为 model_output_truncated。"""
    snapshot, materials = _ct_session(_ct_rows())
    truncated = _msg_resp('{"schema_version":"ct-order-course-facts-v3","events":[', finish_reason="length")
    client = _RecordingCtClient([truncated, truncated])
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(CT_RULE_ID,),
        decision_rule_ids=(CT_RULE_ID,),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=client,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
    )
    decisions = {d.rule_id: d for d in result.decisions}
    assert decisions[CT_RULE_ID].evidence_state.value == "technical_error"
    assert decisions[CT_RULE_ID].reason_code == "model_output_truncated"
    assert result.llm_call_count == 2  # 首次 + 最多 1 次补修，不无限循环
    assert result.parse_failure_diagnostics[0]["failure_kind"] == "output_truncated"
    assert result.parse_failure_diagnostics[0]["recovered"] is False


@pytest.mark.asyncio
async def test_ct_060101_invalid_clause_id_still_rejected_after_repair_never_fabricated(caplog) -> None:
    snapshot, materials = _ct_session(_ct_rows())
    bad = json.dumps(
        {
            "schema_version": CT_SCHEMA_VERSION,
            "events": [
                {
                    "event_position": 1,
                    "order_position": 1,
                    "record_state": "consistent_description",
                    "clause_ids": ["C999"],
                }
            ],
            "unmatched_current_clause_ids": [],
        },
        ensure_ascii=False,
    )
    client = _RecordingCtClient([_msg_resp(bad), _msg_resp(bad)])
    result = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(CT_RULE_ID,),
        decision_rule_ids=(CT_RULE_ID,),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=client,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
    )
    decisions = {d.rule_id: d for d in result.decisions}
    assert decisions[CT_RULE_ID].evidence_state.value == "technical_error"
    assert decisions[CT_RULE_ID].reason_code == "model_invalid_output"
    assert result.parse_failure_diagnostics[0]["failure_kind"] == "evidence_ref_invalid"
    assert result.parse_failure_diagnostics[0]["final_failure_kind"] == "evidence_ref_invalid"
    # 脱敏诊断与日志不含病历正文
    serialized = json.dumps(list(result.parse_failure_diagnostics), ensure_ascii=False)
    assert "胸部CT" not in serialized
    assert "胸部CT" not in caplog.text


@pytest.mark.asyncio
async def test_ct_060101_skips_repair_when_execution_budget_exhausted() -> None:
    snapshot, materials = _ct_session(_ct_rows())
    client = _RecordingCtClient([_msg_resp("非JSON输出")])
    with execution_time_budget(1.0):  # 默认 model_timeout_seconds=120 > 1.0 -> follow_up_fits=False
        result = await native.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(CT_RULE_ID,),
            decision_rule_ids=(CT_RULE_ID,),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=client,
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )
    decisions = {d.rule_id: d for d in result.decisions}
    assert decisions[CT_RULE_ID].reason_code == "model_invalid_output"
    assert result.llm_call_count == 1
    assert result.parse_failure_diagnostics[0]["retried"] is False


# ==================== 2. 06-01-04 JSON 兼容、细分子因与局部事件恢复 ====================

def test_exam_lab_060104_json_decoder_handles_trailing_braces_in_prose() -> None:
    projection, payload = _mixed_projection_and_payload()
    raw = (
        "```json\n"
        + json.dumps(payload, ensure_ascii=False)
        + "\n```\n补充说明：{不构成另一份报告}，已完成核对。"
    )
    facts = parse_exam_lab_fact_response(
        response=_msg_resp(raw),
        selected_rule_ids=("LX0609-06-01-04", "LX0609-06-01-05"),
        projection=projection,
    )
    assert len(facts) == len(payload["facts"])


def test_exam_lab_060104_parse_error_exposes_fine_grained_diagnostic_subcodes() -> None:
    projection, payload = _mixed_projection_and_payload()
    # 1. 截断
    with pytest.raises(ExamLabFactParseError) as trunc_exc:
        parse_exam_lab_fact_response(
            response=_msg_resp('{"schema_version":"v4","facts":[', finish_reason="length"),
            selected_rule_ids=("LX0609-06-01-04",),
            projection=projection,
        )
    assert trunc_exc.value.failure_kind == "json_decode"
    assert trunc_exc.value.diagnostic_subcode == "output_truncated"

    # 2. 顶层外壳多字段
    bad_env = {**payload, "extra_field": True}
    with pytest.raises(ExamLabFactParseError) as env_exc:
        parse_exam_lab_fact_response(
            response=_msg_resp(json.dumps(bad_env)),
            selected_rule_ids=("LX0609-06-01-04", "LX0609-06-01-05"),
            projection=projection,
        )
    assert env_exc.value.failure_kind == "schema_version"
    assert env_exc.value.diagnostic_subcode == "schema_envelope"

    # 3. 事件遗漏
    missing = {**payload, "facts": payload["facts"][:-1]}
    with pytest.raises(ExamLabFactParseError) as miss_exc:
        parse_exam_lab_fact_response_isolated(
            response=_msg_resp(json.dumps(missing)),
            selected_rule_ids=("LX0609-06-01-04", "LX0609-06-01-05"),
            projection=projection,
        )
    assert miss_exc.value.failure_kind == "scope"
    assert miss_exc.value.diagnostic_subcode == "missing_rule_event"


def _two_event_060104_projection() -> ExamLabTextProjection:
    t1 = datetime(2026, 6, 2, 10, 0, 0)
    t2 = datetime(2026, 6, 5, 10, 0, 0)
    c1 = "course-doc-1"
    c2 = "course-doc-2"
    ev1 = ExamLabSingleEvent(
        family="exam",
        document_refs=("exam-doc-1",),
        exam_time=t1,
        report_time=t1,
        conflict_roles=frozenset(),
        identity_text="胸部CT平扫",
        result_text_available=True,
        result_texts=("双肺未见明显异常",),
    )
    ev2 = ExamLabSingleEvent(
        family="exam",
        document_refs=("exam-doc-2",),
        exam_time=t2,
        report_time=t2,
        conflict_roles=frozenset(),
        identity_text="头颅CT平扫",
        result_text_available=True,
        result_texts=("颅脑未见明确出血",),
    )
    context = (
        "[EVENT_DOC=exam-doc-1|FAMILY=exam|EVENT_POSITION=1|NAME=胸部CT平扫]\n"
        "[EVENT_DOC=exam-doc-2|FAMILY=exam|EVENT_POSITION=2|NAME=头颅CT平扫]\n"
        f"[COURSE_DOC_POSITION=1|COURSE_DOC={c1}|TIME=2026-06-02 12:00:00] 胸部CT示双肺未见明显异常。\n"
        f"[COURSE_DOC_POSITION=2|COURSE_DOC={c2}|TIME=2026-06-05 12:00:00] 头颅CT示颅脑未见明确出血。"
    )
    return ExamLabTextProjection(
        context=context,
        document_refs=frozenset({"exam-doc-1", "exam-doc-2", c1, c2}),
        course_times={c1: datetime(2026, 6, 2, 12, 0, 0), c2: datetime(2026, 6, 5, 12, 0, 0)},
        imaging_events=(ev1, ev2),
        event_course_refs={("exam", 1): (c1,), ("exam", 2): (c2,)},
        course_texts={c1: "胸部CT示双肺未见明显异常。", c2: "头颅CT示颅脑未见明确出血。"},
        course_scope_complete=True,
    )


@pytest.mark.asyncio
async def test_exam_lab_060104_partial_event_recovery_skips_already_succeeded_event() -> None:
    """多事件 06-01-04 中仅事件2发生 evidence_ref 越界：局部恢复仅重问事件2，不重问已通过的事件1。"""
    projection = _two_event_060104_projection()
    first_bad = {
        "schema_version": MULTI_EVENT_SCHEMA_VERSION,
        "facts": [
            {
                "rule_id": "LX0609-06-01-04",
                "event_position": 1,
                "applicability": "applicable",
                "semantic_state": "present",
                "positive_state": "not_relevant",
                "course_doc_positions": [1],  # 合法
            },
            {
                "rule_id": "LX0609-06-01-04",
                "event_position": 2,
                "applicability": "applicable",
                "semantic_state": "present",
                "positive_state": "not_relevant",
                "course_doc_positions": [1],  # 跨事件误引事件1病程 -> evidence_ref 失败
            },
        ],
    }
    event2_fixed = {
        "schema_version": "lx0609-exam-lab-text-facts-v3",
        "facts": [
            {
                "rule_id": "LX0609-06-01-04",
                "applicability": "applicable",
                "semantic_state": "present",
                "positive_state": "not_relevant",
                "course_doc_positions": [1],  # 单事件投影中事件2的唯一病程编号为1
            }
        ],
    }

    main_prompts: list[str] = []

    class _StubClient:
        async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            if "泸县0609检查检验事实抽取器" not in prompt:
                raise RuntimeError("specialty check stubbed out")
            main_prompts.append(prompt)
            if len(main_prompts) == 1:
                return _msg_resp(json.dumps(first_bad, ensure_ascii=False))
            return _msg_resp(json.dumps(event2_fixed, ensure_ascii=False))

    result = await native._extract_exam_lab_batch(
        projection=projection,
        eligible_rule_ids=("LX0609-06-01-04",),
        llm_client=_StubClient(),
    )
    assert result.facts is not None
    assert len(result.facts) == 2
    assert not result.rule_failures
    # 仅主抽取 1 次 + 局部恢复事件2 1 次 = 2 次（若重问全部事件会是 3 次！）
    assert len(main_prompts) == 2
    assert "exam-doc-2" in main_prompts[1]
    assert "exam-doc-1" not in main_prompts[1]
    assert result.parse_failure_diagnostics[0]["partial_repair"] is True
    assert result.parse_failure_diagnostics[0]["diagnostic_subcode"] == "out_of_scope_evidence_ref"
    assert result.parse_failure_diagnostics[0]["recovered"] is True


# ==================== 3. 429 限流退避重试、attempt_no 与防乘算 ====================

def test_parse_retry_after_seconds_variants() -> None:
    assert http_mod._parse_retry_after_seconds("4") == 4.0
    assert http_mod._parse_retry_after_seconds("120", max_seconds=30.0) == 30.0
    assert http_mod._parse_retry_after_seconds("-5") == 0.0
    assert http_mod._parse_retry_after_seconds("invalid-value") is None
    future = datetime.now(timezone.utc) + timedelta(seconds=10)
    parsed = http_mod._parse_retry_after_seconds(format_datetime(future, usegmt=True))
    assert parsed is not None and 5.0 <= parsed <= 15.0


def test_post_json_preserves_retry_after_on_429() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "3"},
            json={"error": "rate_limited"},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        res = http_mod._post_json(
            client, "https://example.test/v1/chat/completions", {}, {"model": "m"}, 10,
        )
    finally:
        client.close()
    assert res["__error__"] is True
    assert res["__status__"] == 429
    assert res["__retry_after__"] == 3.0


class _RecordingObservability:
    def __init__(self) -> None:
        self.started: list[tuple[str, int]] = []
        self.finished: list[tuple[str, str | None]] = []

    async def start_attempt(self, *, logical_call_id: str, attempt_no: int, **kwargs: Any):
        self.started.append((logical_call_id, attempt_no))
        return f"ev-{attempt_no}", 0.0

    async def finish_attempt(self, *, event_id: str, status: str, safe_error_kind: str | None, **kwargs: Any):
        self.finished.append((status, safe_error_kind))


@pytest.mark.asyncio
async def test_429_direct_backoff_recovers_with_same_logical_call_and_incrementing_attempt_no(monkeypatch) -> None:
    obs = _RecordingObservability()
    client = SichuanQCLLMClient(
        config={
            "api_endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "api_key": "dummy-key",
            "model": "qwen3.8-27b",
            "provider_code": "alibaba",
            "dispatch_mode": "direct",
            "timeout_seconds": 30,
        },
        observability_recorder=obs,  # type: ignore[arg-type]
    )
    responses = [
        {"__status__": 429, "__error__": True, "__retry_after__": 2.5, "body": {}},
        {"__status__": 429, "__error__": True, "body": {}},
        {
            "choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        },
    ]

    async def fake_post(**kwargs: Any) -> dict[str, Any]:
        return responses.pop(0)

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(qc_llm_client_mod, "safe_post_json", fake_post)
    monkeypatch.setattr(qc_llm_client_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(qc_llm_client_mod.random, "uniform", lambda a, b: 0.25)

    result = await client.generate("hello")
    assert result["choices"][0]["message"]["content"] == '{"ok":true}'
    # 同一 logical_call_id，attempt_no 依次递增 1 -> 2 -> 3
    logical_ids = {cid for cid, _ in obs.started}
    assert len(logical_ids) == 1
    assert [ano for _, ano in obs.started] == [1, 2, 3]
    # 第1次遵循 Retry-After=2.5 + 0.25 = 2.75；第2次指数 1.5*2 + 0.25 = 3.25
    assert sleeps == [pytest.approx(2.75), pytest.approx(3.25)]
    # 不重复扣费、不虚增逻辑调用次数
    assert client.stats()["total_calls"] == 1
    assert client.stats()["success_calls"] == 1
    assert result["_usage_breakdown"]["total_tokens"] == 120


@pytest.mark.asyncio
async def test_429_exhausted_does_not_multiply_retries_under_privacy_wrapper(monkeypatch) -> None:
    obs = _RecordingObservability()
    raw_client = SichuanQCLLMClient(
        config={
            "api_endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "api_key": "dummy-key",
            "model": "qwen3.8-27b",
            "provider_code": "alibaba",
            "dispatch_mode": "direct",
            "timeout_seconds": 30,
        },
        observability_recorder=obs,  # type: ignore[arg-type]
    )
    wrapped = wrap_luxian_0609_llm_client(raw_client, identity_values=("张三",))

    async def always_429(**kwargs: Any) -> dict[str, Any]:
        return {"__status__": 429, "__error__": True, "body": {}}

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(qc_llm_client_mod, "safe_post_json", always_429)
    monkeypatch.setattr(qc_llm_client_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(qc_llm_client_mod.random, "uniform", lambda a, b: 0.0)

    with pytest.raises(SafeExecutionError) as caught:
        await wrapped.generate("检查记录正常")
    assert caught.value.reason_code == "model_rate_limited"
    assert caught.value.transport_retry_managed is True
    # 1次首调 + 3次退避重试 = 4次，外层隐私包装器不再乘算为 4×3=12！
    assert len(obs.started) == 4
    assert [ano for _, ano in obs.started] == [1, 2, 3, 4]
    assert sleeps == [pytest.approx(1.5), pytest.approx(3.0), pytest.approx(6.0)]


@pytest.mark.asyncio
async def test_429_respects_execution_time_budget_and_stops_immediately(monkeypatch) -> None:
    obs = _RecordingObservability()
    client = SichuanQCLLMClient(
        config={
            "api_endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "api_key": "dummy-key",
            "model": "qwen3.8-27b",
            "provider_code": "alibaba",
            "dispatch_mode": "direct",
            "timeout_seconds": 60,
        },
        observability_recorder=obs,  # type: ignore[arg-type]
    )

    async def always_429(**kwargs: Any) -> dict[str, Any]:
        return {"__status__": 429, "__error__": True, "body": {}}

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(qc_llm_client_mod, "safe_post_json", always_429)
    monkeypatch.setattr(qc_llm_client_mod.asyncio, "sleep", fake_sleep)

    # 剩余时间仅 5 秒，不足以覆盖 delay + timeout(60s)，必须立即停止不空等
    with execution_time_budget(5.0):
        with pytest.raises(SafeExecutionError) as caught:
            await client.generate("hello")
    assert caught.value.reason_code == "model_rate_limited"
    assert caught.value.transport_retry_managed is True
    assert len(obs.started) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_parse_failure_diagnostic_snapshot_persists_sanitized_subcodes_only() -> None:
    from app.services.sichuan_workspace_batch_worker import _sanitize_trace_value

    rows = _ct_rows()
    rows["daily_course_record"][0]["record_content"] = (
        "患者张三，身份证110101199001011234，2026-06-02 行胸部CT平扫提示双肺未见明显异常。"
    )
    snapshot, materials = _ct_session(rows)
    fake_raw_secret = "患者张三胸部CT原文绝对不能出现在诊断快照中"
    client = _RecordingCtClient([
        _msg_resp(f"非JSON原文：{fake_raw_secret}", finish_reason="length"),
        _msg_resp(f"二次仍非JSON：{fake_raw_secret}", finish_reason="stop"),
    ])
    res = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(CT_RULE_ID,),
        decision_rule_ids=(CT_RULE_ID,),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=client,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
    )
    snap = res.diagnostic_semantic_snapshot
    assert snap is not None
    assert snap["schema_version"] == "exam-lab-parse-diagnostic-v1"
    assert snap["stage"] == "model_output_validation"
    assert "output_truncated" in snap["parse_failure_kinds"]
    assert "not_json" in snap["parse_failure_kinds"]
    assert snap["parse_failure_diagnostics"]
    diag = snap["parse_failure_diagnostics"][-1]
    assert diag["rule_id"] == CT_RULE_ID
    assert diag["diagnostic_subcode"] == "output_truncated"
    assert diag["final_diagnostic_subcode"] == "not_json"
    assert diag["retried"] is True
    assert diag["recovered"] is False
    # 必须不含任何原始模型正文/PHI，且通过落盘脱敏函数零字段剥离
    serialized = json.dumps(snap, ensure_ascii=False)
    assert "张三" not in serialized
    assert "110101199001011234" not in serialized
    assert fake_raw_secret not in serialized
    removed_keys: set[str] = set()
    sanitized = _sanitize_trace_value(snap, removed_keys)
    assert removed_keys == set()
    assert sanitized == snap

    # 无解析异常时 diagnostic_semantic_snapshot 必须保持 None，避免影响正常结果
    clean_client = _RecordingCtClient([
        _msg_resp(
            json.dumps(
                {
                    "schema_version": CT_SCHEMA_VERSION,
                    "events": [
                        {
                            "event_position": 1,
                            "order_position": 1,
                            "record_state": "consistent_description",
                            "clause_ids": ["C1"],
                        }
                    ],
                    "unmatched_current_clause_ids": [],
                },
                ensure_ascii=False,
            )
        )
    ])
    clean_res = await native.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(CT_RULE_ID,),
        decision_rule_ids=(CT_RULE_ID,),
        wrapper_rules=(),
        evidence_payload=None,
        llm_client=clean_client,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
    )
    assert clean_res.diagnostic_semantic_snapshot is None


def test_safe_post_json_429_without_headers_attribute_compat() -> None:
    from app.core.http import _post_json

    class _StubResponseNoHeaders:
        status_code = 429
        text = '{"error":"rate_limit"}'

        def json(self) -> dict[str, Any]:
            return {"error": "rate_limit"}

    class _StubClient:
        def post(self, *args: Any, **kwargs: Any) -> _StubResponseNoHeaders:
            return _StubResponseNoHeaders()

    out = _post_json(_StubClient(), "https://example.invalid/v1/chat/completions", {}, {}, 10.0)
    assert out["__status__"] == 429
    assert out["__error__"] is True
    assert "__retry_after__" not in out
