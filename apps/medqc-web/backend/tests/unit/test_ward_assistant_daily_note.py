"""WP2 AI 今日病程记录与 5 重确定性安全护栏单元测试（service + router + state_store 联调）。"""
from __future__ import annotations

import asyncio
from datetime import date, datetime
import json
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import get_current_user
from app.database.models.ward_assistant import create_ward_assistant_tables
from app.routers import ward_assistant_daily_note as daily_note_router_mod
from app.services import ward_round_briefing as ward_mod
from app.services.ward_assistant import daily_note_service as svc
from app.services.ward_assistant import state_store as state_store_mod
from app.services.ward_assistant.daily_note_service import (
    DailyNoteBusyError,
    DailyNoteLlmFailedError,
    DailyNoteLlmUnavailableError,
    DailyNoteValidationError,
    SeniorRoundFactRequiredError,
    generate_daily_note,
    prepare_daily_note,
    rewrite_daily_note,
)

CASE = ("ORG-WARD-01", "P-10086", "V-2026040101")
NOW = datetime(2026, 4, 4, 9, 30, 0)
TODAY = date(2026, 4, 4)


def _make_sample_rows(*, include_today_senior: bool = False, senior_in_daily_table: bool = False) -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, list[dict[str, Any]]] = {
        "inpat_registration": [
            {
                "institute_id": CASE[0],
                "patient_id": CASE[1],
                "visit_id": CASE[2],
                "name": "林致远",
                "mr_no": "MR2026120199",
                "inpat_no": "ZY202600881",
                "id_card_no": "510101197506154321",
                "phone": "13981234567",
                "currentaddress": "成都市锦江区红星路88号",
                "admission_datetime": "2026-04-01T08:00:00",
                "admission_diagnosis": "急性胆囊炎伴胆囊结石",
            }
        ],
        "admission_record": [
            {
                "document_id": "adm-1",
                "admission_diagnosis": "急性胆囊炎伴胆囊结石",
                "admission_datetime": "2026-04-01T08:00:00",
                "record_datetime": "2026-04-01T09:00:00",
                "submit_datetime": "2026-04-01T09:10:00",
                "update_time": "2026-04-01T09:10:00",
            }
        ],
        "surgery_record": [
            {
                "document_id": "surg-1",
                "surgery_name": "腹腔镜胆囊切除术",
                "surgery_end_datetime": "2026-04-01T14:30:00",
                "submit_datetime": "2026-04-01T15:00:00",
                "update_time": "2026-04-01T15:00:00",
            }
        ],
        "daily_course_record": [
            {
                "document_id": "daily-yest",
                "document_title": "日常病程记录",
                "record_datetime": "2026-04-03T08:30:00",
                "submit_datetime": "2026-04-03T08:35:00",
                "update_time": "2026-04-03T08:35:00",
                "record_content": (
                    "患者术后第2天，诉右上腹切口轻微牵拉痛，尚未排气，夜间睡眠尚可。"
                    "查体见腹部切口敷料干燥无渗血，引流管在位通畅。"
                    "明日复查血常规及肝功能，评估引流管拔除指征。"
                ),
            }
        ],
        "senior_course_record": [],
        "labtest_item_report": [
            {
                "document_id": "lab-wbc-0",
                "test_id": "T-PREV",
                "item_name": "白细胞计数",
                "item_code": "WBC",
                "result": "13.2",
                "unit": "10^9/L",
                "specimen": "全血",
                "abnormal_indicator": "H",
                "reference_range": "3.5-9.5",
                "report_time": "2026-04-03T07:00:00",
                "submit_datetime": "2026-04-03T07:05:00",
                "update_time": "2026-04-03T07:05:00",
            },
            {
                "document_id": "lab-wbc-1",
                "test_id": "T-NOW",
                "item_name": "白细胞计数",
                "item_code": "WBC",
                "result": "8.4",
                "unit": "10^9/L",
                "specimen": "全血",
                "abnormal_indicator": "",
                "reference_range": "3.5-9.5",
                "report_time": "2026-04-04T07:00:00",
                "submit_datetime": "2026-04-04T07:05:00",
                "update_time": "2026-04-04T07:05:00",
            },
            {
                "document_id": "lab-crp-1",
                "test_id": "T-NOW",
                "item_name": "C-反应蛋白",
                "item_code": "CRP",
                "result": "26.5",
                "unit": "mg/L",
                "specimen": "血清",
                "abnormal_indicator": "H",
                "reference_range": "0-10",
                "report_time": "2026-04-04T07:00:00",
                "submit_datetime": "2026-04-04T07:05:00",
                "update_time": "2026-04-04T07:05:00",
            },
        ],
        "consultation_record": [
            {
                "document_id": "con-1",
                "document_title": "消化内科会诊记录",
                "consultation_time": "2026-04-04T08:00:00",
                "submit_datetime": "2026-04-04T08:10:00",
                "update_time": "2026-04-04T08:10:00",
                "record_content": "消化内科会诊意见：患者林致远胆道炎症指标趋于下降，建议继续当前抗感染治疗并动态复查肝功。",
            }
        ],
        "inpat_drug_order": [
            {
                "order_id": "ord-abx-1",
                "order_name": "注射用头孢哌酮钠舒巴坦钠",
                "order_status": "新开",
                "prescribed_datetime": "2026-04-04T08:20:00",
                "submit_datetime": "2026-04-04T08:21:00",
                "update_time": "2026-04-04T08:21:00",
            }
        ],
    }
    if include_today_senior:
        senior_row = {
            "document_id": "sr-today-1",
            "document_title": "陈明主任医师查房记录",
            "physician_name": "陈明",
            "physician_title": "主任医师",
            "round_datetime": "2026-04-04T08:40:00",
            "record_datetime": "2026-04-04T08:40:00",
            "submit_datetime": "2026-04-04T08:45:00",
            "update_time": "2026-04-04T08:45:00",
            "record_content": "陈明主任医师查房查看患者后指示：感染指标明显回落，可今日拔除腹腔引流管，继续过渡流质饮食。",
        }
        if senior_in_daily_table:
            rows["daily_course_record"].append(senior_row)
        else:
            rows["senior_course_record"].append(senior_row)
    return rows


def _patch_rows(monkeypatch, rows: dict[str, list[dict[str, Any]]]) -> None:
    monkeypatch.setattr(ward_mod, "load_rows", lambda case: (rows, []))


def _find_source_id(prepared: dict[str, Any], category: str) -> str:
    for item in prepared["sources"]:
        if item["category"] == category:
            return item["source_id"]
    raise AssertionError(f"未找到分类为 {category} 的取材项")


@pytest.mark.asyncio
async def test_daily_course_prepare_and_generate_success(monkeypatch):
    """日常病程正常准备（0 LLM）与生成：明确标记无结构化体温单，输出带有效引用、明日计划且 5 重巡检通过。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)

    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    assert prepared["has_structured_vitals"] is False
    assert prepared["hospital_day"] == 4
    assert prepared["post_op_days"] == 3
    assert prepared["senior_round_availability"]["found"] is False
    assert prepared["sources"][0]["source_id"] == "S1"

    diag_sid = _find_source_id(prepared, "diagnosis")
    lab_sid = _find_source_id(prepared, "lab")
    order_sid = _find_source_id(prepared, "order")
    selected = [diag_sid, lab_sid, order_sid]

    async def fake_llm(prompt: str, **kwargs):
        return {
            "model": "qwen-test",
            "usage": {"prompt_tokens": 320, "completion_tokens": 180, "total_tokens": 500},
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": "患者目前术后第3天，昨夜已排气，切口敷料干燥无渗液。",
                            "citation_ids": [diag_sid],
                            "needs_verify": False,
                            "verify_reason": "",
                        },
                        {
                            "text": "今晨复查白细胞恢复正常，C-反应蛋白仍偏高，已开立注射用头孢哌酮钠舒巴坦钠医嘱继续抗感染。",
                            "citation_ids": [lab_sid, order_sid],
                            "needs_verify": False,
                            "verify_reason": "",
                        },
                    ],
                    "extracted_plans": [
                        {
                            "content": "复查肝功能及炎症指标评估停用抗菌药时机",
                            "category": "review",
                            "suggested_due_date": "2026-04-05",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        }

    result = await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=selected,
        doctor_supplement="昨夜已排气，切口敷料干燥无渗液，饮食睡眠可。",
        now=NOW,
        llm_caller=fake_llm,
    )

    assert result["has_structured_vitals"] is False
    assert result["title"] == "2026-04-04 日常病程记录"
    assert len(result["paragraphs"]) == 2
    assert result["paragraphs"][0]["citation_ids"] == [diag_sid]
    assert result["paragraphs"][1]["citation_ids"] == [lab_sid, order_sid]
    assert len(result["citations"]) == 3
    assert result["extracted_plans"] == [
        {
            "content": "复查肝功能及炎症指标评估停用抗菌药时机",
            "category": "review",
            "suggested_due_date": "2026-04-05",
        }
    ]
    checks = result["quality_checks"]
    assert checks["passed"] is True
    assert checks["invalid_citations_removed"] == []
    assert checks["order_execution_warnings"] == []
    assert checks["copy_warning"] is False
    assert checks["relative_date_warnings"] == []
    assert checks["fabricated_vitals_warnings"] == []
    assert result["model_info"]["total_tokens"] == 500


@pytest.mark.asyncio
async def test_senior_round_blocked_with_422_without_calling_llm_when_no_fact(monkeypatch):
    """上级查房当日无 CDM 记录且未手填医师姓名与意见 -> 422 senior_round_fact_required，绝不调用 LLM。"""
    rows = _make_sample_rows(include_today_senior=False)
    # 即使存在“拟请上级查房”的计划性描述，也绝不能误判为已完成上级查房
    rows["daily_course_record"].append(
        {
            "document_id": "daily-plan-senior",
            "document_title": "日常病程记录",
            "record_datetime": "2026-04-04T08:00:00",
            "submit_datetime": "2026-04-04T08:05:00",
            "update_time": "2026-04-04T08:05:00",
            "record_content": "拟请上级医师查房评估后续方案，目前尚未查房。",
        }
    )
    _patch_rows(monkeypatch, rows)

    llm_calls = 0

    async def should_not_be_called(prompt: str, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        return {"content": "{}"}

    with pytest.raises(SeniorRoundFactRequiredError) as exc_info:
        await generate_daily_note(
            CASE,
            note_type="senior_round",
            selected_source_ids=["S1"],
            doctor_supplement="今日患者平稳",
            senior_doctor_name="",
            senior_doctor_opinion="",
            now=NOW,
            llm_caller=should_not_be_called,
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "senior_round_fact_required"
    assert llm_calls == 0

    # 仅填姓名不填意见同样必须拦截
    with pytest.raises(SeniorRoundFactRequiredError):
        await generate_daily_note(
            CASE,
            note_type="senior_round",
            selected_source_ids=["S1"],
            senior_doctor_name="周明",
            senior_doctor_opinion="   ",
            now=NOW,
            llm_caller=should_not_be_called,
        )
    assert llm_calls == 0


@pytest.mark.asyncio
async def test_senior_round_passes_after_manual_fact_and_hides_clinician_name_from_prompt(monkeypatch):
    """上级查房当日无 CDM 记录，医生据实手填姓名+意见后放行，且真实医师姓名脱敏不进模型 Prompt。"""
    rows = _make_sample_rows(include_today_senior=False)
    _patch_rows(monkeypatch, rows)
    captured_prompts: list[str] = []

    async def fake_llm(prompt: str, **kwargs):
        captured_prompts.append(prompt)
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 副主任医师查房记录",
                    "paragraphs": [
                        {
                            "text": "上级医师查房指出患者恢复良好，今日可评估拔除引流管并过渡流质饮食。",
                            "citation_ids": ["S1"],
                            "needs_verify": False,
                            "verify_reason": "",
                        }
                    ],
                    "extracted_plans": [
                        {"content": "评估拔除腹腔引流管", "category": "review", "suggested_due_date": "2026-04-05"}
                    ],
                },
                ensure_ascii=False,
            )
        }

    result = await generate_daily_note(
        CASE,
        note_type="senior_round",
        selected_source_ids=["S1"],
        senior_doctor_name="周明",
        senior_doctor_title="副主任医师",
        senior_doctor_opinion="同意继续观察，今日评估拔除腹腔引流管。",
        now=NOW,
        llm_caller=fake_llm,
    )

    assert len(captured_prompts) == 1
    assert "周明" not in captured_prompts[0]
    assert "副主任医师" in captured_prompts[0]
    assert result["senior_round_fact"]["source"] == "doctor_confirmed"
    assert result["senior_round_fact"]["physician_name"] == "周明"


@pytest.mark.asyncio
@pytest.mark.parametrize("senior_in_daily_table", [False, True])
async def test_senior_round_passes_directly_when_today_cdm_record_exists(monkeypatch, senior_in_daily_table: bool):
    """当日 CDM 已有真实上级医师查房（senior_course_record 或已识别上级查房的 daily_course_record）时无需手填直接放行。"""
    rows = _make_sample_rows(include_today_senior=True, senior_in_daily_table=senior_in_daily_table)
    _patch_rows(monkeypatch, rows)

    prepared = prepare_daily_note(CASE, note_type="senior_round", now=NOW)
    avail = prepared["senior_round_availability"]
    assert avail["found"] is True
    assert avail["requires_manual_fact"] is False
    assert avail["physician_name"] == "陈明"

    senior_sid = _find_source_id(prepared, "senior_round")

    async def fake_llm(prompt: str, **kwargs):
        assert "陈明" not in prompt
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 主任医师查房记录",
                    "paragraphs": [
                        {
                            "text": "主任医师查房指示感染指标回落，可今日拔除腹腔引流管并过渡流质饮食。",
                            "citation_ids": [senior_sid],
                            "needs_verify": False,
                            "verify_reason": "",
                        }
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    result = await generate_daily_note(
        CASE,
        note_type="senior_round",
        selected_source_ids=[senior_sid],
        now=NOW,
        llm_caller=fake_llm,
    )
    assert result["senior_round_fact"]["source"] == "cdm"
    assert result["paragraphs"][0]["citation_ids"] == [senior_sid]


@pytest.mark.asyncio
async def test_unchecked_sources_physically_excluded_from_prompt_and_invalid_citations_stripped(monkeypatch):
    """未勾选取材物理不得进入 Prompt；模型编造或引用未勾选取材 ID 会被程序强制剔除。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)

    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    diag_sid = _find_source_id(prepared, "diagnosis")
    consult_sid = _find_source_id(prepared, "consultation")
    assert consult_sid != diag_sid

    captured: list[str] = []

    async def fake_llm(prompt: str, **kwargs):
        captured.append(prompt)
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": "患者目前恢复平稳，继续观察。",
                            "citation_ids": [diag_sid, consult_sid, "S999"],
                            "needs_verify": False,
                            "verify_reason": "",
                        }
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    result = await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=[diag_sid],  # 明确不勾选会诊记录 consult_sid
        doctor_supplement="今日状态平稳。",
        now=NOW,
        llm_caller=fake_llm,
    )

    assert len(captured) == 1
    assert "消化内科会诊" not in captured[0]
    assert "胆道炎症指标趋于下降" not in captured[0]
    assert result["paragraphs"][0]["citation_ids"] == [diag_sid]
    assert set(result["quality_checks"]["invalid_citations_removed"]) == {consult_sid, "S999"}
    assert [c["source_id"] for c in result["citations"]] == [diag_sid]


@pytest.mark.asyncio
async def test_privacy_full_redaction_before_truncation_zero_pii_leakage(monkeypatch):
    """患者姓名/住院号/病案号/身份证/电话/住址先全文脱敏再截取，在长文本边界与医生补充中均实现零泄露。"""
    rows = _make_sample_rows()
    # 构造超过 480 字符边界的会诊原文，并在边界位置埋入患者姓名、住院号、手机号、身份证号
    padding = "目前腹部症状逐步缓解，无明显反跳痛及肌紧张。" * 24
    rows["consultation_record"][0]["record_content"] = (
        f"{padding} 患者林致远，病案号MR2026120199，住院号ZY202600881，"
        "联系电话13981234567，身份证号510101197506154321，现住成都市锦江区红星路88号。"
    )
    _patch_rows(monkeypatch, rows)

    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    consult_sid = _find_source_id(prepared, "consultation")
    captured: list[str] = []

    async def fake_llm(prompt: str, **kwargs):
        captured.append(prompt)
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {"text": "患者目前腹部症状缓解，继续当前方案。", "citation_ids": [consult_sid], "needs_verify": False, "verify_reason": ""}
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=[consult_sid],
        doctor_supplement="患者林致远今晨诉腹痛明显减轻，住院号ZY202600881，家属电话13981234567。",
        now=NOW,
        llm_caller=fake_llm,
    )

    assert len(captured) == 1
    sent_prompt = captured[0]
    for secret in ("林致远", "MR2026120199", "ZY202600881", "510101197506154321", "13981234567", "红星路88号", CASE[1], CASE[2]):
        assert secret not in sent_prompt


@pytest.mark.asyncio
async def test_senior_round_yesterday_record_does_not_bypass_today_gate(monkeypatch):
    """昨日的上级查房记录绝不能放行今日上级查房，仍须 422 阻断且不调 LLM。"""
    rows = _make_sample_rows(include_today_senior=False)
    rows["senior_course_record"].append(
        {
            "document_id": "sr-yest-1",
            "document_title": "陈明主任医师查房记录",
            "physician_name": "陈明",
            "physician_title": "主任医师",
            "round_datetime": "2026-04-03T08:40:00",
            "record_datetime": "2026-04-03T08:40:00",
            "submit_datetime": "2026-04-03T08:45:00",
            "update_time": "2026-04-03T08:45:00",
            "record_content": "昨日主任查房意见：继续观察。",
        }
    )
    _patch_rows(monkeypatch, rows)

    prepared = prepare_daily_note(CASE, note_type="senior_round", now=NOW)
    assert prepared["senior_round_availability"]["found"] is False

    called = 0

    async def fail_if_called(prompt: str, **kwargs):
        nonlocal called
        called += 1
        return {"content": "{}"}

    with pytest.raises(SeniorRoundFactRequiredError):
        await generate_daily_note(
            CASE,
            note_type="senior_round",
            selected_source_ids=["S1"],
            now=NOW,
            llm_caller=fail_if_called,
        )
    assert called == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", ["已输注", "已给药", "已静滴完成", "已执行"])
async def test_guardrail_order_not_executed_triggers_warning(monkeypatch, phrase: str):
    """巡检 2：仅引用医嘱类取材却声称“已输注/已给药/已静滴完成/已执行” -> 自动标 needs_verify=True 与 order_execution_warnings。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)

    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    order_sid = _find_source_id(prepared, "order")

    async def fake_llm(prompt: str, **kwargs):
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": f"患者注射用头孢哌酮钠舒巴坦钠{phrase}，耐受良好。",
                            "citation_ids": [order_sid],
                            "needs_verify": False,
                            "verify_reason": "",
                        }
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    result = await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=[order_sid],
        now=NOW,
        llm_caller=fake_llm,
    )

    assert result["paragraphs"][0]["needs_verify"] is True
    assert phrase in result["paragraphs"][0]["verify_reason"]
    warnings = result["quality_checks"]["order_execution_warnings"]
    assert len(warnings) == 1
    assert phrase in warnings[0]
    assert result["quality_checks"]["passed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("style", ["evolution", "plan_clarity", "custom"])
async def test_full_draft_rewrite_supports_all_styles(monkeypatch, style: str):
    """整篇受控改写支持 evolution / plan_clarity / custom 并执行 5 重安全巡检。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)
    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    diag_sid = _find_source_id(prepared, "diagnosis")
    lab_sid = _find_source_id(prepared, "lab")

    async def rewrite_llm(prompt: str, **kwargs):
        assert f"rewrite-{style}" in prompt
        return {
            "content": json.dumps(
                {
                    "paragraphs": [
                        {"text": f"按 {style} 风格改写：术后第3天感染指标回落，继续观察。", "citation_ids": [diag_sid, lab_sid], "needs_verify": False, "verify_reason": ""}
                    ]
                },
                ensure_ascii=False,
            )
        }

    rewritten = await rewrite_daily_note(
        CASE,
        paragraphs=[{"text": "原草稿段落。", "citation_ids": [diag_sid], "needs_verify": False, "verify_reason": ""}],
        rewrite_style=style,
        paragraph_index=None,
        custom_instruction="突出检验趋势并控制字数" if style == "custom" else "",
        selected_source_ids=[diag_sid, lab_sid],
        now=NOW,
        llm_caller=rewrite_llm,
    )
    assert rewritten["rewrite_meta"] == {"style": style, "paragraph_index": None}
    assert rewritten["paragraphs"][0]["citation_ids"] == [diag_sid, lab_sid]
    assert rewritten["quality_checks"]["passed"] is True


@pytest.mark.asyncio
async def test_guardrail_copy_yesterday_course_triggers_copy_warning(monkeypatch):
    """巡检 3：机械复制昨日病程 -> copy_similarity_ratio / copy_sentence_coverage 超 0.65，触发 copy_warning=True。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)
    yesterday_text = rows["daily_course_record"][0]["record_content"]

    async def copycat_llm(prompt: str, **kwargs):
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": yesterday_text,
                            "citation_ids": ["S1"],
                            "needs_verify": False,
                            "verify_reason": "",
                        }
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    result = await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=["S1"],
        now=NOW,
        llm_caller=copycat_llm,
    )

    checks = result["quality_checks"]
    assert checks["copy_warning"] is True
    assert checks["copy_similarity_ratio"] >= 0.65
    assert checks["copy_sentence_coverage"] >= 0.65
    assert checks["passed"] is False


@pytest.mark.asyncio
async def test_guardrail_stale_relative_dates_and_fabricated_vitals_trigger_warnings(monkeypatch):
    """巡检 4 & 5：错误术后天数/沿用昨日相对日期触发 relative_date_warnings；无依据模板体征触发 fabricated_vitals_warnings。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)

    async def bad_llm(prompt: str, **kwargs):
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": "患者术后第2天，今日系住院第3天，2026-04-03今晨查房一般情况可。明日复查血常规及肝功能。",
                            "citation_ids": ["S1"],
                            "needs_verify": False,
                            "verify_reason": "",
                        },
                        {
                            "text": "查体：T 36.5℃，BP 120/80mmHg，P 78次/分，R 18次/分，双肺呼吸音清。",
                            "citation_ids": ["S1"],
                            "needs_verify": False,
                            "verify_reason": "",
                        },
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    result = await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=["S1"],
        doctor_supplement="今日患者精神可，已排气，无发热感。",  # 明确无任何体征数值
        now=NOW,
        llm_caller=bad_llm,
    )

    checks = result["quality_checks"]
    assert checks["passed"] is False
    assert any("术后第2天" in w for w in checks["relative_date_warnings"])
    assert any("明日复查血常规及肝功能" in w for w in checks["relative_date_warnings"])
    assert any("2026-04-03" in w for w in checks["relative_date_warnings"])
    assert result["paragraphs"][0]["needs_verify"] is True

    vitals_warns = checks["fabricated_vitals_warnings"]
    assert any("36.5℃" in w for w in vitals_warns)
    assert any("120/80mmHg" in w for w in vitals_warns)
    assert any("78次/分" in w for w in vitals_warns)
    assert any("18次/分" in w for w in vitals_warns)
    assert result["paragraphs"][1]["needs_verify"] is True

    # 对照验证：当医生在补充中明确提供体温和血压数值时，不应误报该两项体征编造
    async def faithful_vitals_llm(prompt: str, **kwargs):
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": "患者术后第3天，测体温36.8℃，血压126/78mmHg，恢复平稳。",
                            "citation_ids": ["S1"],
                            "needs_verify": False,
                            "verify_reason": "",
                        }
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    ok_result = await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=["S1"],
        doctor_supplement="今日体温36.8℃，血压126/78mmHg，切口干燥。",
        now=NOW,
        llm_caller=faithful_vitals_llm,
    )
    assert ok_result["quality_checks"]["fabricated_vitals_warnings"] == []
    assert ok_result["quality_checks"]["relative_date_warnings"] == []


@pytest.mark.asyncio
async def test_partial_rewrite_only_modifies_target_paragraph_and_preserves_other_citations(monkeypatch):
    """局部改写（paragraph_index=1）：仅改目标段，其余段原文与溯源 100% 保留，且走隐私脱敏 + 5 重巡检。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)
    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    diag_sid = _find_source_id(prepared, "diagnosis")
    lab_sid = _find_source_id(prepared, "lab")
    order_sid = _find_source_id(prepared, "order")

    original_paragraphs = [
        {"text": "患者术后第3天，昨夜已排气，切口干燥。", "citation_ids": [diag_sid], "needs_verify": False, "verify_reason": ""},
        {"text": "今晨复查白细胞较前明显回落至正常范围，C-反应蛋白仍偏高，整体感染趋势较前向好。", "citation_ids": [lab_sid], "needs_verify": False, "verify_reason": ""},
        {"text": "已开立抗感染医嘱，继续动态观察切口与肝功能。", "citation_ids": [order_sid], "needs_verify": False, "verify_reason": ""},
    ]
    captured_prompts: list[str] = []

    async def rewrite_llm(prompt: str, **kwargs):
        captured_prompts.append(prompt)
        return {
            "content": json.dumps(
                {
                    "paragraphs": [
                        {
                            "text": "今晨复查WBC恢复正常、CRP仍偏高，感染呈好转趋势。",
                            "citation_ids": [lab_sid, "S999"],  # 非法引用仍会被巡检剔除
                            "needs_verify": False,
                            "verify_reason": "",
                        }
                    ]
                },
                ensure_ascii=False,
            )
        }

    rewritten = await rewrite_daily_note(
        CASE,
        note_type="daily_course",
        paragraphs=original_paragraphs,
        rewrite_style="concise",
        paragraph_index=1,
        selected_source_ids=[diag_sid, lab_sid, order_sid],
        doctor_supplement="林致远今晨已排气。",
        now=NOW,
        llm_caller=rewrite_llm,
    )

    assert len(captured_prompts) == 1
    assert "林致远" not in captured_prompts[0]
    assert len(rewritten["paragraphs"]) == 3
    # 第 0 段与第 2 段原文与溯源完全保持不变
    assert rewritten["paragraphs"][0]["text"] == original_paragraphs[0]["text"]
    assert rewritten["paragraphs"][0]["citation_ids"] == [diag_sid]
    assert rewritten["paragraphs"][2]["text"] == original_paragraphs[2]["text"]
    assert rewritten["paragraphs"][2]["citation_ids"] == [order_sid]
    # 仅第 1 段被精简改写，且非法引用 S999 被剥离
    assert rewritten["paragraphs"][1]["text"] == "今晨复查WBC恢复正常、CRP仍偏高，感染呈好转趋势。"
    assert rewritten["paragraphs"][1]["citation_ids"] == [lab_sid]
    assert rewritten["quality_checks"]["invalid_citations_removed"] == ["S999"]

    # custom 无指令 / 越界段落索引 -> 422 校验错误
    with pytest.raises(DailyNoteValidationError):
        await rewrite_daily_note(
            CASE,
            paragraphs=original_paragraphs,
            rewrite_style="custom",
            custom_instruction="",
            now=NOW,
            llm_caller=rewrite_llm,
        )
    with pytest.raises(DailyNoteValidationError):
        await rewrite_daily_note(
            CASE,
            paragraphs=original_paragraphs,
            rewrite_style="concise",
            paragraph_index=9,
            now=NOW,
            llm_caller=rewrite_llm,
        )


@pytest.mark.asyncio
async def test_llm_errors_return_explicit_errors_never_fake_draft(monkeypatch):
    """模型未配置/超时/非法 JSON/并发满时返回明确可控异常，绝不伪造草稿。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)

    # 1) 未配置
    monkeypatch.setattr(svc, "_build_default_llm_client", lambda: None)
    with pytest.raises(DailyNoteLlmUnavailableError):
        await generate_daily_note(CASE, selected_source_ids=["S1"], now=NOW, llm_caller=None)

    # 2) 非法 JSON
    async def invalid_json_llm(prompt: str, **kwargs):
        return {"content": "这不是合法JSON"}

    with pytest.raises(DailyNoteLlmFailedError):
        await generate_daily_note(CASE, selected_source_ids=["S1"], now=NOW, llm_caller=invalid_json_llm)

    # 3) 超时
    async def slow_llm(prompt: str, **kwargs):
        await asyncio.sleep(0.2)
        return {"content": "{}"}

    with pytest.raises(DailyNoteLlmFailedError):
        await generate_daily_note(CASE, selected_source_ids=["S1"], now=NOW, llm_caller=slow_llm, timeout_seconds=0.02)

    # 4) 并发槽位满 -> 429
    assert svc._DAILY_NOTE_SLOTS.acquire(blocking=False)
    assert svc._DAILY_NOTE_SLOTS.acquire(blocking=False)
    try:
        with pytest.raises(DailyNoteBusyError):
            await generate_daily_note(CASE, selected_source_ids=["S1"], now=NOW, llm_caller=invalid_json_llm)
    finally:
        svc._DAILY_NOTE_SLOTS.release()
        svc._DAILY_NOTE_SLOTS.release()


def test_daily_note_router_end_to_end_with_access_and_optimistic_lock(monkeypatch):
    """路由层集成测试：4 端点权限拦截(dept_qc 403)、上级查房 422 阻断、生成/改写落库与 PUT /draft 乐观锁 409。"""
    rows = _make_sample_rows(include_today_senior=False)
    _patch_rows(monkeypatch, rows)

    # 独立内存 SQLite 绑定至 state_store.SessionLocal
    mem_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"qc": None}},
    )
    create_ward_assistant_tables(mem_engine)
    TestSessionLocal = sessionmaker(bind=mem_engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(state_store_mod, "SessionLocal", TestSessionLocal)

    # Mock LLM 客户端供路由层 generate / rewrite 使用
    async def stub_generate(prompt: str, **kwargs):
        if "rewrite-concise" in prompt:
            return {
                "model": "stub-qwen",
                "content": json.dumps(
                    {"paragraphs": [{"text": "精简后第1段。", "citation_ids": ["S1"], "needs_verify": False, "verify_reason": ""}]},
                    ensure_ascii=False,
                ),
            }
        return {
            "model": "stub-qwen",
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {"text": "患者术后恢复平稳，昨夜已排气。", "citation_ids": ["S1"], "needs_verify": False, "verify_reason": ""},
                        {"text": "继续抗感染治疗并复查指标。", "citation_ids": ["S1"], "needs_verify": False, "verify_reason": ""},
                    ],
                    "extracted_plans": [{"content": "明日复查肝功", "category": "review", "suggested_due_date": "2026-04-05"}],
                },
                ensure_ascii=False,
            ),
        }

    class _StubClient:
        model = "stub-qwen"

        async def generate(self, prompt: str, **kwargs):
            return await stub_generate(prompt, **kwargs)

    monkeypatch.setattr(svc, "_build_default_llm_client", lambda: _StubClient())
    monkeypatch.setattr(svc, "hospital_now", lambda: NOW)

    active_user: dict[str, Any] = {
        "id": "doc-admin-1",
        "role": "admin",
        "roles": ["admin"],
        "institute_id": CASE[0],
    }

    app = FastAPI()
    app.include_router(daily_note_router_mod.router)
    app.dependency_overrides[get_current_user] = lambda: active_user
    client = TestClient(app)

    base_case = {
        "institute_id": CASE[0],
        "patient_id": CASE[1],
        "visit_id": CASE[2],
        "clinical_source_id": "independent_cdm",
        "note_date": TODAY.isoformat(),
    }

    # 1) POST /daily-note/prepare
    resp_prep = client.post("/api/v1/ward-assistant/daily-note/prepare", json={**base_case, "note_type": "daily_course"})
    assert resp_prep.status_code == 200
    prep_data = resp_prep.json()["data"]
    assert prep_data["has_structured_vitals"] is False
    assert prep_data["draft"] is None

    # 2) POST /daily-note/generate 上级查房无记录 -> 422 senior_round_fact_required
    resp_block = client.post(
        "/api/v1/ward-assistant/daily-note/generate",
        json={**base_case, "note_type": "senior_round", "selected_source_ids": ["S1"], "doctor_supplement": ""},
    )
    assert resp_block.status_code == 422
    assert resp_block.json()["detail"]["code"] == "senior_round_fact_required"

    # 3) POST /daily-note/generate 日常病程成功生成并落库 revision=1
    resp_gen = client.post(
        "/api/v1/ward-assistant/daily-note/generate",
        json={**base_case, "note_type": "daily_course", "selected_source_ids": ["S1"], "doctor_supplement": "昨夜已排气。"},
    )
    assert resp_gen.status_code == 200
    gen_data = resp_gen.json()["data"]
    assert gen_data["revision"] == 1
    assert gen_data["draft_id"]

    # 4) POST /daily-note/rewrite 局部改写第 0 段，第 1 段原文保留，revision=2
    resp_rw = client.post(
        "/api/v1/ward-assistant/daily-note/rewrite",
        json={
            **base_case,
            "note_type": "daily_course",
            "action": "concise",
            "paragraph_index": 0,
            "expected_revision": 1,
        },
    )
    assert resp_rw.status_code == 200
    rw_data = resp_rw.json()["data"]
    assert rw_data["revision"] == 2
    assert rw_data["paragraphs"][0]["text"] == "精简后第1段。"
    assert rw_data["paragraphs"][1]["text"] == "继续抗感染治疗并复查指标。"

    # 5) PUT /daily-note/draft 正常保存 revision=3
    resp_save = client.put(
        "/api/v1/ward-assistant/daily-note/draft",
        json={
            **base_case,
            "note_type": "daily_course",
            "expected_revision": 2,
            "draft_title": "2026-04-04 日常病程记录",
            "draft_text": "医生手动修订正文。",
            "selected_source_ids": ["S1"],
            "doctor_supplement": "手动补充",
        },
    )
    assert resp_save.status_code == 200
    assert resp_save.json()["data"]["revision"] == 3

    # 6) PUT /daily-note/draft 过期 expected_revision=2 -> HTTP 409 冲突
    resp_conflict = client.put(
        "/api/v1/ward-assistant/daily-note/draft",
        json={
            **base_case,
            "note_type": "daily_course",
            "expected_revision": 2,
            "draft_text": "旧标签页覆盖尝试",
        },
    )
    assert resp_conflict.status_code == 409
    assert resp_conflict.json()["detail"]["code"] == "ward_draft_revision_conflict"
    assert resp_conflict.json()["detail"]["current_revision"] == 3

    # 7) RBAC 红线：dept_qc 禁止写操作（generate / draft 返回 403）
    active_user.clear()
    active_user.update({"id": "dept-qc-1", "role": "dept_qc", "roles": ["dept_qc"], "institute_id": CASE[0]})
    resp_forbidden = client.put(
        "/api/v1/ward-assistant/daily-note/draft",
        json={**base_case, "note_type": "daily_course", "draft_text": "越权写入"},
    )
    assert resp_forbidden.status_code == 403


@pytest.mark.asyncio
async def test_redteam_p0_rewrite_enforces_senior_round_422_gate_and_uses_existing_fact(monkeypatch):
    """红队 P0 #3 回归：rewrite_daily_note 与 POST /rewrite 对 senior_round 执行同等 422 硬门禁，且回填已有草稿事实并脱敏姓名。"""
    rows = _make_sample_rows(include_today_senior=False)
    _patch_rows(monkeypatch, rows)

    llm_calls = 0

    async def fail_llm(prompt: str, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        return {"content": "{}"}

    # 1) Service 层无当日 CDM 事实、无入参事实、无已核验草稿 -> 422 阻断，0 LLM
    with pytest.raises(SeniorRoundFactRequiredError):
        await rewrite_daily_note(
            CASE,
            note_type="senior_round",
            paragraphs=[{"text": "伪造上级查房草稿", "citation_ids": ["S1"]}],
            rewrite_style="custom",
            custom_instruction="扩写查房意见",
            now=NOW,
            llm_caller=fail_llm,
        )
    assert llm_calls == 0

    # 2) Router 层同样 422 阻断且不落库；已有已核验 senior_round 草稿时放行并隐去医师姓名、带入意见
    mem_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"qc": None}},
    )
    create_ward_assistant_tables(mem_engine)
    TestSessionLocal = sessionmaker(bind=mem_engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(state_store_mod, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(svc, "hospital_now", lambda: NOW)

    captured_prompts: list[str] = []

    class _StubClient:
        model = "stub-qwen"

        async def generate(self, prompt: str, **kwargs):
            captured_prompts.append(prompt)
            return {
                "model": "stub-qwen",
                "content": json.dumps(
                    {
                        "title": "2026-04-04 主任医师查房记录",
                        "paragraphs": [
                            {"text": "上级医师查房意见：继续观察，今日评估拔管。", "citation_ids": ["S1"], "needs_verify": False, "verify_reason": ""}
                        ],
                        "extracted_plans": [],
                    },
                    ensure_ascii=False,
                ),
            }

    monkeypatch.setattr(svc, "_build_default_llm_client", lambda: _StubClient())

    app = FastAPI()
    app.include_router(daily_note_router_mod.router)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "doc-sr-1",
        "role": "admin",
        "roles": ["admin"],
        "institute_id": CASE[0],
    }
    client = TestClient(app)
    base_sr = {
        "institute_id": CASE[0],
        "patient_id": CASE[1],
        "visit_id": CASE[2],
        "note_type": "senior_round",
        "note_date": TODAY.isoformat(),
        "clinical_source_id": "independent_cdm",
    }

    # 直接 POST /rewrite 无事实时必须 422
    resp_rw_blocked = client.post(
        "/api/v1/ward-assistant/daily-note/rewrite",
        json={**base_sr, "action": "custom", "custom_instruction": "润色", "draft_text": "伪造查房"},
    )
    assert resp_rw_blocked.status_code == 422
    assert resp_rw_blocked.json()["detail"]["code"] == "senior_round_fact_required"
    assert len(captured_prompts) == 0

    # 先通过合法 generate 建立已核验 senior_round 草稿（含医师“周明”与查房意见）
    resp_gen = client.post(
        "/api/v1/ward-assistant/daily-note/generate",
        json={
            **base_sr,
            "selected_source_ids": ["S1"],
            "senior_doctor_name": "周明",
            "senior_doctor_title": "主任医师",
            "senior_doctor_opinion": "周明查房同意今日拔除腹腔引流管。",
        },
    )
    assert resp_gen.status_code == 200

    # 再调 POST /rewrite（不重传 senior 字段），应从 existing_draft.senior_round_fact 放行，且意见入参、姓名脱敏
    resp_rw_ok = client.post(
        "/api/v1/ward-assistant/daily-note/rewrite",
        json={**base_sr, "action": "concise", "expected_revision": 1},
    )
    assert resp_rw_ok.status_code == 200
    assert resp_rw_ok.json()["data"]["senior_round_fact"]["physician_name"] == "周明"
    assert len(captured_prompts) == 2
    assert "拔除腹腔引流管" in captured_prompts[1]
    assert "周明" not in captured_prompts[1]


@pytest.mark.asyncio
async def test_redteam_p1_guardrails_lab_cannot_exempt_order_and_yesterday_cannot_exempt_vitals(monkeypatch):
    """红队 P1 #6 回归：(a) [lab, order] 混引仍拦医嘱误写已执行；(b) 昨日病程含体征不得豁免今日编造体征。"""
    rows = _make_sample_rows()
    rows["daily_course_record"][0]["record_content"] = (
        "患者术后第2天，昨日测体温36.5℃，血压120/80mmHg，切口敷料干燥。"
    )
    _patch_rows(monkeypatch, rows)

    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    lab_sid = _find_source_id(prepared, "lab")
    order_sid = _find_source_id(prepared, "order")
    yest_sid = _find_source_id(prepared, "yesterday_course")

    async def bad_llm(prompt: str, **kwargs):
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": "今晨复查白细胞回落，注射用头孢哌酮钠舒巴坦钠已输注完成。",
                            "citation_ids": [lab_sid, order_sid],
                            "needs_verify": False,
                            "verify_reason": "",
                        },
                        {
                            "text": "今日查体体温36.5℃，血压120/80mmHg，恢复良好。",
                            "citation_ids": [yest_sid],
                            "needs_verify": False,
                            "verify_reason": "",
                        },
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    result = await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=[lab_sid, order_sid, yest_sid],
        doctor_supplement="今日患者已排气，切口干燥。",  # 今日未给任何体征数值
        now=NOW,
        llm_caller=bad_llm,
    )

    checks = result["quality_checks"]
    assert checks["passed"] is False
    assert len(checks["order_execution_warnings"]) == 1
    assert result["paragraphs"][0]["needs_verify"] is True
    assert any("36.5℃" in w for w in checks["fabricated_vitals_warnings"])
    assert any("120/80mmHg" in w for w in checks["fabricated_vitals_warnings"])
    assert result["paragraphs"][1]["needs_verify"] is True


@pytest.mark.asyncio
async def test_redteam_p1_privacy_edges_title_compound_name_spaced_name_and_discharge_plan(monkeypatch):
    """红队 P1 #7 回归：senior_doctor_title 脱敏、单框“王建国/主任医师”拆名脱敏、“李 明”空格名脱敏、含“出院记录”补充不误删。"""
    rows = _make_sample_rows(include_today_senior=False)
    rows["inpat_registration"][0]["name"] = "李明"
    _patch_rows(monkeypatch, rows)

    captured: list[str] = []

    async def fake_llm(prompt: str, **kwargs):
        captured.append(prompt)
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 上级医师查房记录",
                    "paragraphs": [
                        {"text": "患者拟明日办理出院手续，目前恢复平稳。", "citation_ids": ["S1"], "needs_verify": False, "verify_reason": ""}
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    await generate_daily_note(
        CASE,
        note_type="senior_round",
        selected_source_ids=["S1"],
        doctor_supplement="患者李 明恢复良好，拟明日完善出院记录并办理出院。",
        senior_doctor_name="王建国/主任医师",
        senior_doctor_title="赵敏",
        senior_doctor_opinion="王建国查房同意明日出院。",
        now=NOW,
        llm_caller=fake_llm,
    )

    assert len(captured) == 1
    sent = captured[0]
    assert "赵敏" not in sent
    assert "王建国" not in sent
    assert "李 明" not in sent
    assert "李明" not in sent
    # 合法的“拟明日完善出院记录并办理出院”不得被出院记录专用 TARGET 过滤器误删
    assert "拟明日完善出院记录并办理出院" in sent


def test_redteam_p2_prepare_loads_rows_only_once_per_request(monkeypatch):
    """红队 P2 回归：单次 prepare_daily_note 仅调用 load_rows(case) 一次，无重复读库。"""
    rows = _make_sample_rows()
    calls = 0

    def counting_load_rows(case):
        nonlocal calls
        calls += 1
        return rows, []

    monkeypatch.setattr(ward_mod, "load_rows", counting_load_rows)
    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    assert prepared["sources"]
    assert calls == 1


@pytest.mark.asyncio
async def test_redteam_round2_default_selected_sources_do_not_exempt_fabricated_vitals_via_plan_or_prior_records(
    monkeypatch,
):
    """红队 Round-2 P1 回归：使用 prepare_daily_note 默认勾选 default_selected_source_ids（含昨日病程派生 plan 及非当日记录）时，今日编造体征仍必须 100% 触发告警。"""
    rows = _make_sample_rows()
    # 昨日病程中含体温/血压且被提取为昨日计划（category="plan", event_time=2026-04-03）
    rows["daily_course_record"][0]["record_content"] = (
        "昨日体温38.5℃，血压142/88mmHg，建议明日继续监测体温38.5℃变化及复查血常规、抗感染观察。"
    )
    # 昨日历史会诊记录含脉搏/血氧
    rows["consultation_record"].append(
        {
            "document_id": "con-yest",
            "document_title": "昨日急诊会诊",
            "consultation_time": "2026-04-03T18:00:00",
            "submit_datetime": "2026-04-03T18:05:00",
            "update_time": "2026-04-03T18:05:00",
            "record_content": "昨日会诊时心率88次/分，SpO2 98%，嘱动态观察。",
        }
    )
    _patch_rows(monkeypatch, rows)

    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    default_ids = prepared["default_selected_source_ids"]
    assert any(s["category"] == "plan" and s["source_id"] in default_ids for s in prepared["sources"])

    async def fabricated_llm(prompt: str, **kwargs):
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": "今晨查体：体温36.5℃，血压120/80mmHg，心率76次/分，SpO2 99%，一般情况平稳。",
                            "citation_ids": [default_ids[0]],
                            "needs_verify": False,
                            "verify_reason": "",
                        }
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    result = await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=default_ids,
        doctor_supplement="今日患者诉精神可，切口敷料干燥。",
        now=NOW,
        llm_caller=fabricated_llm,
    )

    vitals_warnings = result["quality_checks"]["fabricated_vitals_warnings"]
    assert result["quality_checks"]["passed"] is False
    assert result["paragraphs"][0]["needs_verify"] is True
    assert any("36.5℃" in w for w in vitals_warnings)
    assert any("120/80mmHg" in w for w in vitals_warnings)
    assert any("76次/分" in w for w in vitals_warnings)
    assert any("99%" in w for w in vitals_warnings)


@pytest.mark.asyncio
async def test_extracted_plans_hallucinated_stale_or_out_of_range_due_dates_are_corrected(monkeypatch):
    """真实模型实测回归：模型返回过时年份（如 2024-05-28）或超 30 天日期时，按今日/明日语义确定性纠偏，且 Prompt 显式提供今日与明日日期。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)
    captured: list[str] = []

    async def hallucinating_date_llm(prompt: str, **kwargs):
        captured.append(prompt)
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": "患者目前术后第3天，恢复平稳。",
                            "citation_ids": ["S1"],
                            "needs_verify": False,
                            "verify_reason": "",
                        }
                    ],
                    "extracted_plans": [
                        {
                            "content": "明日复查肝功能及电解质",
                            "category": "review",
                            "suggested_due_date": "2024-05-28",
                        },
                        {
                            "content": "今日立即复查心电图并请心内科会诊",
                            "category": "consult",
                            "suggested_due_date": "2024-05-22",
                        },
                        {
                            "content": "择期评估拆线",
                            "category": "review",
                            "suggested_due_date": "2028-01-01",
                        },
                        {
                            "content": "3日后复查腹部彩超",
                            "category": "review",
                            "suggested_due_date": "2026-04-07",
                        },
                    ],
                },
                ensure_ascii=False,
            )
        }

    result = await generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=["S1"],
        doctor_supplement="今日患者平稳。",
        now=NOW,
        llm_caller=hallucinating_date_llm,
    )

    assert len(captured) == 1
    assert "2026-04-04" in captured[0]
    assert "2026-04-05" in captured[0]

    by_content = {p["content"]: p["suggested_due_date"] for p in result["extracted_plans"]}
    assert by_content["明日复查肝功能及电解质"] == "2026-04-05"
    assert by_content["今日立即复查心电图并请心内科会诊"] == "2026-04-04"
    assert by_content["择期评估拆线"] == "2026-04-05"
    assert by_content["3日后复查腹部彩超"] == "2026-04-07"
