"""WP2 AI 今日病程记录与 5 重确定性安全护栏单元测试（service + router + state_store 联调）。"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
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
    MaterialCatalogChangedError,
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
    assert prepared["catalog_version"].startswith("catv1:")
    assert prepared["sources"][0]["source_id"].startswith("diagnosis:")
    assert prepared["sources"][0]["display_index"] == 1
    assert prepared["sources"][0]["display_label"] == "S1"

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
                    "medication_execution_evidence": [],
                    "no_medication_execution_claims": True,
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
            "needs_date_confirmation": False,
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
    prepared = prepare_daily_note(CASE, note_type="senior_round", now=NOW)
    diag_sid = _find_source_id(prepared, "diagnosis")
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
                            "citation_ids": [diag_sid],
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
        selected_source_ids=[diag_sid],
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
    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    diag_sid = _find_source_id(prepared, "diagnosis")
    yesterday_text = rows["daily_course_record"][0]["record_content"]

    async def copycat_llm(prompt: str, **kwargs):
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": yesterday_text,
                            "citation_ids": [diag_sid],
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
        selected_source_ids=[diag_sid],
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
    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    diag_sid = _find_source_id(prepared, "diagnosis")

    async def bad_llm(prompt: str, **kwargs):
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {
                            "text": "患者术后第2天，今日系住院第3天，2026-04-03今晨查房一般情况可。明日复查血常规及肝功能。",
                            "citation_ids": [diag_sid],
                            "needs_verify": False,
                            "verify_reason": "",
                        },
                        {
                            "text": "查体：T 36.5℃，BP 120/80mmHg，P 78次/分，R 18次/分，双肺呼吸音清。",
                            "citation_ids": [diag_sid],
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
        selected_source_ids=[diag_sid],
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
                            "citation_ids": [diag_sid],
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
        selected_source_ids=[diag_sid],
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
    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    diag_sid = _find_source_id(prepared, "diagnosis")

    # 1) 未配置
    monkeypatch.setattr(svc, "_build_default_llm_client", lambda: None)
    with pytest.raises(DailyNoteLlmUnavailableError):
        await generate_daily_note(CASE, selected_source_ids=[diag_sid], now=NOW, llm_caller=None)

    # 2) 非法 JSON
    async def invalid_json_llm(prompt: str, **kwargs):
        return {"content": "这不是合法JSON"}

    with pytest.raises(DailyNoteLlmFailedError):
        await generate_daily_note(CASE, selected_source_ids=[diag_sid], now=NOW, llm_caller=invalid_json_llm)

    # 3) 超时
    async def slow_llm(prompt: str, **kwargs):
        await asyncio.sleep(0.2)
        return {"content": "{}"}

    with pytest.raises(DailyNoteLlmFailedError):
        await generate_daily_note(CASE, selected_source_ids=[diag_sid], now=NOW, llm_caller=slow_llm, timeout_seconds=0.02)

    # 4) 并发槽位满 -> 429
    assert svc._DAILY_NOTE_SLOTS.acquire(blocking=False)
    assert svc._DAILY_NOTE_SLOTS.acquire(blocking=False)
    try:
        with pytest.raises(DailyNoteBusyError):
            await generate_daily_note(CASE, selected_source_ids=[diag_sid], now=NOW, llm_caller=invalid_json_llm)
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
    diag_sid_holder: list[str] = []

    async def stub_generate(prompt: str, **kwargs):
        cid = diag_sid_holder[0]
        if "rewrite-concise" in prompt:
            return {
                "model": "stub-qwen",
                "content": json.dumps(
                    {"paragraphs": [{"text": "精简后第1段。", "citation_ids": [cid], "needs_verify": False, "verify_reason": ""}]},
                    ensure_ascii=False,
                ),
            }
        return {
            "model": "stub-qwen",
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [
                        {"text": "患者术后恢复平稳，昨夜已排气。", "citation_ids": [cid], "needs_verify": False, "verify_reason": ""},
                        {"text": "继续抗感染治疗并复查指标。", "citation_ids": [cid], "needs_verify": False, "verify_reason": ""},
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
    assert prep_data["catalog_version"].startswith("catv1:")
    diag_sid = _find_source_id(prep_data, "diagnosis")
    diag_sid_holder.append(diag_sid)
    catalog_ver = prep_data["catalog_version"]

    # 2) POST /daily-note/generate 上级查房无记录 -> 422 senior_round_fact_required
    resp_block = client.post(
        "/api/v1/ward-assistant/daily-note/generate",
        json={**base_case, "note_type": "senior_round", "selected_source_ids": [diag_sid], "doctor_supplement": ""},
    )
    assert resp_block.status_code == 422
    assert resp_block.json()["detail"]["code"] == "senior_round_fact_required"

    # 3) POST /daily-note/generate 日常病程成功生成并落库 revision=1
    resp_gen = client.post(
        "/api/v1/ward-assistant/daily-note/generate",
        json={
            **base_case,
            "note_type": "daily_course",
            "selected_source_ids": [diag_sid],
            "expected_catalog_version": catalog_ver,
            "doctor_supplement": "昨夜已排气。",
        },
    )
    assert resp_gen.status_code == 200
    gen_data = resp_gen.json()["data"]
    assert gen_data["revision"] == 1
    assert gen_data["draft_id"]
    assert gen_data["catalog_version"] == catalog_ver

    # 4) POST /daily-note/rewrite 局部改写第 0 段，第 1 段原文保留，revision=2
    resp_rw = client.post(
        "/api/v1/ward-assistant/daily-note/rewrite",
        json={
            **base_case,
            "note_type": "daily_course",
            "action": "concise",
            "paragraph_index": 0,
            "expected_revision": 1,
            "expected_catalog_version": catalog_ver,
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
            "selected_source_ids": [diag_sid],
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

    prepared_sr = prepare_daily_note(CASE, note_type="senior_round", now=NOW)
    sr_diag_sid = _find_source_id(prepared_sr, "diagnosis")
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
                            {"text": "上级医师查房意见：继续观察，今日评估拔管。", "citation_ids": [sr_diag_sid], "needs_verify": False, "verify_reason": ""}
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
            "selected_source_ids": [sr_diag_sid],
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
    prepared = prepare_daily_note(CASE, note_type="senior_round", now=NOW)
    diag_sid = _find_source_id(prepared, "diagnosis")

    captured: list[str] = []

    async def fake_llm(prompt: str, **kwargs):
        captured.append(prompt)
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 上级医师查房记录",
                    "paragraphs": [
                        {"text": "患者拟明日办理出院手续，目前恢复平稳。", "citation_ids": [diag_sid], "needs_verify": False, "verify_reason": ""}
                    ],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    await generate_daily_note(
        CASE,
        note_type="senior_round",
        selected_source_ids=[diag_sid],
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
    prepared = prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    diag_sid = _find_source_id(prepared, "diagnosis")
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
                            "citation_ids": [diag_sid],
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
        selected_source_ids=[diag_sid],
        doctor_supplement="今日患者平稳。",
        now=NOW,
        llm_caller=hallucinating_date_llm,
    )

    assert len(captured) == 1
    assert "2026-04-04" in captured[0]
    assert "2026-04-05" in captured[0]

    by_content = {p["content"]: p for p in result["extracted_plans"]}
    assert by_content["明日复查肝功能及电解质"]["suggested_due_date"] == "2026-04-05"
    assert by_content["明日复查肝功能及电解质"]["needs_date_confirmation"] is False
    assert by_content["今日立即复查心电图并请心内科会诊"]["suggested_due_date"] == "2026-04-04"
    assert by_content["今日立即复查心电图并请心内科会诊"]["needs_date_confirmation"] is False
    assert by_content["择期评估拆线"]["suggested_due_date"] is None
    assert by_content["择期评估拆线"]["needs_date_confirmation"] is True
    assert by_content["3日后复查腹部彩超"]["suggested_due_date"] == "2026-04-07"
    assert by_content["3日后复查腹部彩超"]["needs_date_confirmation"] is False


def test_codex_r2_issue4_vitals_numeric_value_and_unit_verification():
    """Codex #4 回归：体征数值与单位必须逐项精确匹配允许来源（36.5℃ -> 39.2℃ 必须拦截，正例正常通过）。"""
    today_nursing = svc.DailyNoteSourceItem(
        "note:nursing_record:n-today:11111111",
        1,
        "note",
        "护理记录",
        "当日护理记录",
        "测体温37.4℃，血压122/76mmHg，心率82次/分，呼吸19次/分，SpO2 98%",
        "测体温37.4℃，血压122/76mmHg，心率82次/分，呼吸19次/分，SpO2 98%",
        "测体温37.4℃",
        "2026-04-04T08:30:00",
        "nursing_record",
        "n-today",
        True,
        False,
        (),
    )
    yest_nursing = svc.DailyNoteSourceItem(
        "note:nursing_record:n-yest:22222222",
        2,
        "note",
        "护理记录",
        "昨日护理记录",
        "昨日测体温37.4℃",
        "昨日测体温37.4℃",
        "昨日测体温37.4℃",
        "2026-04-03T08:30:00",
        "nursing_record",
        "n-yest",
        True,
        False,
        (),
    )

    # 1) 补充 36.5℃，草稿篡改为 39.2℃ -> 必须拦截
    p_bad, _, q_bad = svc.run_five_layer_quality_checks(
        paragraphs=[{"text": "今日体温39.2℃。", "citation_ids": []}],
        allowed_source_ids=[],
        catalog_by_id={},
        yesterday_course_text="",
        doctor_supplement="今日体温36.5℃。",
        note_date=TODAY,
    )
    assert q_bad["passed"] is False
    assert p_bad[0]["needs_verify"] is True
    assert any("体温" in w and "39.2℃" in w for w in q_bad["fabricated_vitals_warnings"])

    # 2) 无体温补充，草稿编造 39.2℃ -> 必须拦截
    p_missing, _, q_missing = svc.run_five_layer_quality_checks(
        paragraphs=[{"text": "今日体温39.2℃。", "citation_ids": []}],
        allowed_source_ids=[],
        catalog_by_id={},
        yesterday_course_text="",
        doctor_supplement="",
        note_date=TODAY,
    )
    assert q_missing["passed"] is False
    assert p_missing[0]["needs_verify"] is True
    assert any("39.2℃" in w for w in q_missing["fabricated_vitals_warnings"])

    # 3) 正例：补充 36.5℃，草稿 36.5℃ -> 正常通过
    p_ok, _, q_ok = svc.run_five_layer_quality_checks(
        paragraphs=[{"text": "今日体温36.5℃。", "citation_ids": []}],
        allowed_source_ids=[],
        catalog_by_id={},
        yesterday_course_text="",
        doctor_supplement="今日体温36.5℃。",
        note_date=TODAY,
    )
    assert q_ok["passed"] is True
    assert p_ok[0]["needs_verify"] is False
    assert q_ok["fabricated_vitals_warnings"] == []

    # 4) 血压/心率/呼吸/血氧数值篡改及单位不匹配 -> 全部拦截
    p_multi, _, q_multi = svc.run_five_layer_quality_checks(
        paragraphs=[
            {
                "text": "查体：T 37.4℉，BP 150/95mmHg，HR 112次/分，RR 28次/分，SpO2 88%。",
                "citation_ids": [today_nursing.source_id],
            }
        ],
        allowed_source_ids=[today_nursing.source_id],
        catalog_by_id={today_nursing.source_id: today_nursing},
        yesterday_course_text="",
        doctor_supplement="",
        note_date=TODAY,
    )
    assert q_multi["passed"] is False
    assert p_multi[0]["needs_verify"] is True
    warns = q_multi["fabricated_vitals_warnings"]
    assert any("37.4℉" in w for w in warns)
    assert any("150/95mmHg" in w for w in warns)
    assert any("112次/分" in w for w in warns)
    assert any("28次/分" in w for w in warns)
    assert any("88%" in w for w in warns)

    # 5) 当日护理记录体征精确匹配 -> 通过；仅昨日护理记录体征 -> 仍拦截
    p_today_ok, _, q_today_ok = svc.run_five_layer_quality_checks(
        paragraphs=[
            {
                "text": "今日测T 37.4°C，BP 122/76 mmHg，HR 82bpm，RR 19/min，SpO2 98%。",
                "citation_ids": [today_nursing.source_id],
            }
        ],
        allowed_source_ids=[today_nursing.source_id],
        catalog_by_id={today_nursing.source_id: today_nursing},
        yesterday_course_text="",
        doctor_supplement="",
        note_date=TODAY,
    )
    assert q_today_ok["passed"] is True
    assert p_today_ok[0]["needs_verify"] is False

    p_yest_bad, _, q_yest_bad = svc.run_five_layer_quality_checks(
        paragraphs=[{"text": "今日测体温37.4℃。", "citation_ids": [yest_nursing.source_id]}],
        allowed_source_ids=[yest_nursing.source_id],
        catalog_by_id={yest_nursing.source_id: yest_nursing},
        yesterday_course_text="",
        doctor_supplement="",
        note_date=TODAY,
    )
    assert q_yest_bad["passed"] is False
    assert p_yest_bad[0]["needs_verify"] is True


def test_codex_r2_issue5_nursing_same_drug_execution_and_empty_or_invalid_citations():
    """Codex #5 回归：给药已执行表述无引用/非法引用/仅医嘱/无关护理记录/不同药护理记录均拦截，同药护理执行正例通过。"""
    def _src(sid: str, table: str, text: str, is_order: bool = False) -> svc.DailyNoteSourceItem:
        return svc.DailyNoteSourceItem(
            sid,
            1,
            "order" if is_order else "nursing",
            "医嘱" if is_order else "护理记录",
            "医嘱" if is_order else "护理记录",
            text,
            text,
            text,
            "2026-04-04T09:00:00",
            table,
            sid,
            True,
            is_order,
            (),
        )

    order_a = _src("order:inpat_drug_order:o1:aaaa1111", "inpat_drug_order", "药物A，静滴医嘱", is_order=True)
    nursing_turn = _src("nursing:nursing_record:n1:bbbb2222", "nursing_record", "协助患者翻身，皮肤完整。")
    nursing_drug_b = _src("nursing:nursing_record:n2:cccc3333", "nursing_record", "已遵医嘱静脉滴注药物B完成。")
    nursing_drug_a = _src("nursing:nursing_record:n3:dddd4444", "nursing_record", "已遵医嘱静脉滴注药物A完成。")
    all_sources = [order_a, nursing_turn, nursing_drug_b, nursing_drug_a]
    catalog = {s.source_id: s for s in all_sources}
    allowed = [s.source_id for s in all_sources]

    # 4 类反例 + 不同药物反例：必须全部告警并置 needs_verify=True, passed=False
    for cids in (
        [order_a.source_id],
        [order_a.source_id, nursing_turn.source_id],
        ["S999"],
        [],
        [order_a.source_id, nursing_drug_b.source_id],
    ):
        paras, _, checks = svc.run_five_layer_quality_checks(
            paragraphs=[{"text": "药物A已静滴完成。", "citation_ids": cids}],
            allowed_source_ids=allowed,
            catalog_by_id=catalog,
            yesterday_course_text="",
            doctor_supplement="",
            note_date=TODAY,
        )
        assert checks["passed"] is False, f"应拦截 citation_ids={cids}"
        assert paras[0]["needs_verify"] is True, f"应标待核实 citation_ids={cids}"
        assert len(checks["order_execution_warnings"]) == 1
        if cids == ["S999"]:
            assert checks["invalid_citations_removed"] == ["S999"]

    # 正例：护理记录明确包含同药物给药执行证据 -> 正常通过
    paras_ok, _, checks_ok = svc.run_five_layer_quality_checks(
        paragraphs=[{"text": "药物A已静滴完成。", "citation_ids": [order_a.source_id, nursing_drug_a.source_id]}],
        allowed_source_ids=allowed,
        catalog_by_id=catalog,
        yesterday_course_text="",
        doctor_supplement="",
        note_date=TODAY,
    )
    assert checks_ok["passed"] is True
    assert paras_ok[0]["needs_verify"] is False
    assert checks_ok["order_execution_warnings"] == []


@pytest.mark.asyncio
async def test_codex_r2_issue6_stable_source_identity_and_409_material_catalog_changed(monkeypatch):
    """Codex #6 回归：稳定 source_id 不受插入上级查房影响，传旧顺序号 'S4' 或过期 catalog_version 必报 409 严禁静默替换。"""
    # 1) 在 24h 窗口下插入当日上级查房（06:30 早于 07:00 检验）：原检验报告展示角标变化，但稳定 source_id 完全不变并精准命中
    rows_24h = _make_sample_rows(include_today_senior=False)
    _patch_rows(monkeypatch, rows_24h)
    before_24h = prepare_daily_note(CASE, note_type="daily_course", window="24", now=NOW)
    lab_item_before = next(s for s in before_24h["sources"] if s["category"] == "lab")
    lab_sid = lab_item_before["source_id"]
    assert lab_sid.startswith("lab:labtest_item_report:")
    assert lab_item_before["display_label"].startswith("S")

    rows_24h["senior_course_record"].append(
        {
            "document_id": "sr-today-shift",
            "document_title": "陈明主任医师查房记录",
            "physician_name": "陈明",
            "physician_title": "主任医师",
            "round_datetime": "2026-04-04T08:40:00",
            "record_datetime": "2026-04-04T08:40:00",
            "submit_datetime": "2026-04-04T08:45:00",
            "update_time": "2026-04-04T08:45:00",
            "record_content": "陈明主任医师查房查看患者后指示：病情趋稳，继续当前治疗方案并动态观察。",
        }
    )
    after_24h = prepare_daily_note(CASE, note_type="daily_course", window="24", now=NOW)
    assert after_24h["catalog_version"] != before_24h["catalog_version"]
    lab_item_after = next(s for s in after_24h["sources"] if s["source_id"] == lab_sid)
    assert lab_item_after["category"] == "lab"
    assert lab_item_after["display_index"] == lab_item_before["display_index"] + 1
    assert lab_item_after["display_label"] == f"S{lab_item_after['display_index']}"

    # 验证含 patient_id 的 document_id 会自动哈希脱敏，避免经 source_id 泄露至出站 Prompt
    rows_pii_doc = _make_sample_rows(include_today_senior=False)
    rows_pii_doc["labtest_item_report"][1]["document_id"] = f"{CASE[1]}-lab-doc-99"
    _patch_rows(monkeypatch, rows_pii_doc)
    prep_pii = prepare_daily_note(CASE, note_type="daily_course", window="24", now=NOW)
    for src_item in prep_pii["sources"]:
        assert CASE[1] not in src_item["source_id"]
    _patch_rows(monkeypatch, rows_24h)

    async def hit_lab_llm(prompt: str, **kwargs):
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [{"text": "今晨检验指标回落。", "citation_ids": [lab_sid]}],
                    "extracted_plans": [],
                },
                ensure_ascii=False,
            )
        }

    # 传原稳定 lab_sid（使用最新 catalog_version）精确命中检验报告
    gen_ok = await generate_daily_note(
        CASE,
        note_type="daily_course",
        window="24",
        selected_source_ids=[lab_sid],
        expected_catalog_version=after_24h["catalog_version"],
        now=NOW,
        llm_caller=hit_lab_llm,
    )
    assert [(c["source_id"], c["category"]) for c in gen_ok["citations"]] == [(lab_sid, "lab")]

    # 传过期 expected_catalog_version -> 必须抛 MaterialCatalogChangedError (409)
    with pytest.raises(MaterialCatalogChangedError) as ver_exc:
        await generate_daily_note(
            CASE,
            note_type="daily_course",
            window="24",
            selected_source_ids=[lab_sid],
            expected_catalog_version=before_24h["catalog_version"],
            now=NOW,
            llm_caller=hit_lab_llm,
        )
    assert ver_exc.value.status_code == 409
    assert ver_exc.value.code == "material_catalog_changed"
    assert ver_exc.value.details["catalog_version"] == after_24h["catalog_version"]
    assert ver_exc.value.details["sources"]

    # 2) Codex repro.py 精确反例（window="round" 插入 08:40 上级查房）：传旧顺序号 'S4' 绝不静默替换成 yesterday_course
    rows_round = _make_sample_rows(include_today_senior=False)
    _patch_rows(monkeypatch, rows_round)
    prep_a = prepare_daily_note(CASE, note_type="daily_course", window="round", now=NOW)
    lab_round_sid = _find_source_id(prep_a, "lab")
    rows_round.update(_make_sample_rows(include_today_senior=True))
    prep_b = prepare_daily_note(CASE, note_type="daily_course", window="round", now=NOW, existing_draft={"selected_source_ids": [lab_round_sid, "S4"]})
    assert prep_b["draft_catalog_stale"] is True
    assert set(prep_b["draft_missing_source_ids"]) == {lab_round_sid, "S4"}

    for stale_id in ("S4", lab_round_sid):
        with pytest.raises(MaterialCatalogChangedError) as stale_exc:
            await generate_daily_note(
                CASE,
                note_type="daily_course",
                window="round",
                selected_source_ids=[stale_id],
                now=NOW,
                llm_caller=hit_lab_llm,
            )
        assert stale_exc.value.status_code == 409
        assert stale_exc.value.code == "material_catalog_changed"
        assert stale_id in stale_exc.value.details["missing_source_ids"]

    # 3) 路由层验证 generate & rewrite 均正确映射 HTTP 409 material_catalog_changed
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

    app = FastAPI()
    app.include_router(daily_note_router_mod.router)
    app.dependency_overrides[get_current_user] = lambda: {
        "id": "doc-cat-1",
        "role": "admin",
        "roles": ["admin"],
        "institute_id": CASE[0],
    }
    client = TestClient(app)
    base_req = {
        "institute_id": CASE[0],
        "patient_id": CASE[1],
        "visit_id": CASE[2],
        "note_type": "daily_course",
        "note_date": TODAY.isoformat(),
        "clinical_source_id": "independent_cdm",
    }
    resp_gen_409 = client.post(
        "/api/v1/ward-assistant/daily-note/generate",
        json={**base_req, "selected_source_ids": ["S4"]},
    )
    assert resp_gen_409.status_code == 409
    assert resp_gen_409.json()["detail"]["code"] == "material_catalog_changed"
    assert "S4" in resp_gen_409.json()["detail"]["missing_source_ids"]
    assert resp_gen_409.json()["detail"]["sources"]

    resp_rw_409 = client.post(
        "/api/v1/ward-assistant/daily-note/rewrite",
        json={
            **base_req,
            "action": "concise",
            "draft_text": "测试改写段落。",
            "selected_source_ids": ["S4"],
        },
    )
    assert resp_rw_409.status_code == 409
    assert resp_rw_409.json()["detail"]["code"] == "material_catalog_changed"


def test_codex_r2_issue10_plan_relative_date_parsing_contradiction_and_manual_confirmation():
    """Codex #10 前半回归：中文相对日期完整解析、文本与模型日期矛盾纠偏、不可靠日期留空待医生自选。"""
    plans = svc._normalize_extracted_plans(
        [
            {"content": "今日复查电解质"},
            {"content": "今晨抽血查凝血"},
            {"content": "明日复查血钾", "suggested_due_date": "2026-04-04"},  # 与文本“明日”矛盾，必纠偏为 2026-04-05
            {"content": "后天复查血常规"},
            {"content": "大后天拔除引流管"},
            {"content": "三天后复查血常规"},
            {"content": "十四天后门诊拆线"},
            {"content": "一周后复查腹部CT", "suggested_due_date": "2026-04-05"},  # 与文本“一周后”矛盾，必纠偏为 2026-04-11
            {"content": "两周后随访肝功能"},
            {"content": "择期评估出院"},  # 无时间词且无模型日期 -> None + needs_date_confirmation=True
            {"content": "动态复查肝功", "suggested_due_date": "2029-01-01"},  # 模型日期越界 -> None + needs_date_confirmation=True
        ],
        note_date=TODAY,
    )
    by_content = {p["content"]: p for p in plans}
    assert by_content["今日复查电解质"]["suggested_due_date"] == "2026-04-04"
    assert by_content["今日复查电解质"]["needs_date_confirmation"] is False
    assert by_content["今晨抽血查凝血"]["suggested_due_date"] == "2026-04-04"
    assert by_content["明日复查血钾"]["suggested_due_date"] == "2026-04-05"
    assert by_content["明日复查血钾"]["needs_date_confirmation"] is False
    assert by_content["后天复查血常规"]["suggested_due_date"] == "2026-04-06"
    assert by_content["大后天拔除引流管"]["suggested_due_date"] == "2026-04-07"
    assert by_content["三天后复查血常规"]["suggested_due_date"] == "2026-04-07"
    assert by_content["十四天后门诊拆线"]["suggested_due_date"] == "2026-04-18"
    assert by_content["一周后复查腹部CT"]["suggested_due_date"] == "2026-04-11"
    assert by_content["两周后随访肝功能"]["suggested_due_date"] == "2026-04-18"
    assert by_content["择期评估出院"]["suggested_due_date"] is None
    assert by_content["择期评估出院"]["needs_date_confirmation"] is True
    assert by_content["动态复查肝功"]["suggested_due_date"] is None
    assert by_content["动态复查肝功"]["needs_date_confirmation"] is True


@pytest.mark.asyncio
async def test_prepare_and_generate_across_elapsed_seconds_keep_stable_catalog_version(monkeypatch):
    """浏览器实测回归：医生停顿 95 秒填补充后再点生成，S1 诊断背景不得因秒级 now 漂移误报 409。"""
    rows = _make_sample_rows()
    _patch_rows(monkeypatch, rows)
    prep = svc.prepare_daily_note(CASE, note_type="daily_course", now=NOW)
    later = NOW + timedelta(seconds=95)
    prep_later = svc.prepare_daily_note(CASE, note_type="daily_course", now=later)
    assert prep_later["catalog_version"] == prep["catalog_version"]
    assert [s["source_id"] for s in prep_later["sources"]] == [s["source_id"] for s in prep["sources"]]

    first_sid = prep["default_selected_source_ids"][0]

    async def _ok_llm(prompt: str, **_kw):
        return {
            "content": json.dumps(
                {
                    "title": "日常病程记录",
                    "paragraphs": [{"text": "患者已排气，腹软无压痛，切口干燥。", "citation_ids": [first_sid]}],
                    "extracted_plans": [{"content": "三天后复查血常规", "category": "review"}],
                },
                ensure_ascii=False,
            )
        }

    res = await svc.generate_daily_note(
        CASE,
        note_type="daily_course",
        selected_source_ids=prep["default_selected_source_ids"],
        expected_catalog_version=prep["catalog_version"],
        doctor_supplement="患者已排气，腹软无压痛，切口干燥。",
        now=later,
        llm_caller=_ok_llm,
    )
    assert res["catalog_version"] == prep["catalog_version"]
    assert res["extracted_plans"][0]["suggested_due_date"] == "2026-04-07"


def test_codex_r3_issue1_same_nursing_record_multi_drug_event_isolation():
    """Codex R3 #1 回归：同一份完整护理记录含多药物/否定/暂缓/中断时，必须按同一给药事件核验，严禁他药代证。"""

    def _src(
        sid: str,
        table: str,
        text: str,
        *,
        is_order: bool = False,
        event_time: str = "2026-04-04T09:00:00",
    ) -> svc.DailyNoteSourceItem:
        return svc.DailyNoteSourceItem(
            sid,
            1,
            "order" if is_order else "nursing",
            "医嘱" if is_order else "护理记录",
            "医嘱" if is_order else "护理记录",
            text[:80],
            text,
            text[:80],
            event_time,
            table,
            sid,
            True,
            is_order,
            (),
        )

    order_a = _src("order:inpat_drug_order:oa:11111111", "inpat_drug_order", "药物A，静滴医嘱", is_order=True)

    # 1) 5 类必须拦截的反例（含同份完整护理文本中 A 未给药/暂缓但 B 已静滴完成、A 静滴中暂停等）
    negative_nursing_texts = [
        "08:30 巡视病房，患者神志清。药物A未给药。09:10 药物B已静滴完成，穿刺点无渗液。",
        "08:40 医嘱核对：药物A暂缓使用，已遵医嘱静脉滴注药物B完成，患者无不适。",
        "08:50 药物A未给药。",
        "09:00 药物A拟静滴，暂未执行。",
        "09:15 已遵医嘱予药物A静滴，过程中患者出现皮肤瘙痒不适，已暂停。",
    ]
    for idx, n_text in enumerate(negative_nursing_texts):
        n_item = _src(f"nursing:nursing_record:neg-{idx}:2222222{idx}", "nursing_record", n_text)
        paras, _, checks = svc.run_five_layer_quality_checks(
            paragraphs=[{"text": "药物A已静滴完成。", "citation_ids": [order_a.source_id, n_item.source_id]}],
            allowed_source_ids=[order_a.source_id, n_item.source_id],
            catalog_by_id={order_a.source_id: order_a, n_item.source_id: n_item},
            yesterday_course_text="",
            doctor_supplement="",
            note_date=TODAY,
        )
        assert checks["passed"] is False, f"应拦截护理文本: {n_text}"
        assert paras[0]["needs_verify"] is True, f"应标待核实: {n_text}"
        assert len(checks["order_execution_warnings"]) == 1

    # 2) 时间不匹配反例：草稿写“今日药物A已静滴完成”，但护理记录是昨日事件 -> 必须拦截
    n_yesterday = _src(
        "nursing:nursing_record:yest:33333333",
        "nursing_record",
        "已遵医嘱静脉滴注药物A完成。",
        event_time="2026-04-03T09:00:00",
    )
    p_yest, _, q_yest = svc.run_five_layer_quality_checks(
        paragraphs=[{"text": "今日药物A已静滴完成。", "citation_ids": [order_a.source_id, n_yesterday.source_id]}],
        allowed_source_ids=[order_a.source_id, n_yesterday.source_id],
        catalog_by_id={order_a.source_id: order_a, n_yesterday.source_id: n_yesterday},
        yesterday_course_text="",
        doctor_supplement="",
        note_date=TODAY,
    )
    assert q_yest["passed"] is False
    assert p_yest[0]["needs_verify"] is True

    # 3) 正例：同事件同药已执行（含长护理正文与紧邻续接分句）-> 正常通过
    positive_nursing_texts = [
        "08:30 巡视病房，生命体征平稳。09:00 已遵医嘱静脉滴注药物A完成，患者耐受良好，无不良反应。",
        "09:00 予药物A 1.5g 静滴，09:45 输注完毕，局部无红肿。",
    ]
    for idx, n_text in enumerate(positive_nursing_texts):
        n_item = _src(f"nursing:nursing_record:pos-{idx}:4444444{idx}", "nursing_record", n_text)
        paras, _, checks = svc.run_five_layer_quality_checks(
            paragraphs=[{"text": "今日药物A已静滴完成。", "citation_ids": [order_a.source_id, n_item.source_id]}],
            allowed_source_ids=[order_a.source_id, n_item.source_id],
            catalog_by_id={order_a.source_id: order_a, n_item.source_id: n_item},
            yesterday_course_text="",
            doctor_supplement="",
            note_date=TODAY,
        )
        assert checks["passed"] is True, f"正例不应误拦截: {n_text}"
        assert paras[0]["needs_verify"] is False
        assert checks["order_execution_warnings"] == []


@pytest.mark.asyncio
async def test_codex_r4_1_nursing_medication_execution_llm_semantics_and_program_truth_gate(monkeypatch):
    """Codex R4 #1 永久回归：区分开始/执行中/暂停/他药完成与同药输注完毕；复核 LLM 语义复用、单次批量复核、防自证与失败闭合。"""

    def _src(sid: str, table: str, text: str, *, is_order: bool = False) -> svc.DailyNoteSourceItem:
        return svc.DailyNoteSourceItem(
            sid,
            1,
            "order" if is_order else "nursing",
            "医嘱" if is_order else "护理记录",
            "医嘱" if is_order else "护理记录",
            text[:80],
            text,
            text[:80],
            "2026-04-04T09:00:00",
            table,
            sid,
            True,
            is_order,
            (),
        )

    order_ceft = _src("order:inpat_drug_order:ceft:11111111", "inpat_drug_order", "头孢曲松，静滴医嘱", is_order=True)

    # 1) Codex R3 repro.py 全部 4 组反例必须拦截 + 1 组同药输注完毕正例通过
    r3_negatives = [
        "09:00 予头孢曲松静滴，09:45 静滴左氧氟沙星完成。",
        "09:00 头孢曲松已静滴，因皮疹暂停。",
        "09:00 予头孢曲松静滴。",
        "09:00 头孢曲松已静滴，已暂停。",
    ]
    for idx, n_text in enumerate(r3_negatives):
        n_item = _src(f"nursing:nursing_record:r4neg-{idx}:aaaa000{idx}", "nursing_record", n_text)
        paras, _, checks = svc.run_five_layer_quality_checks(
            paragraphs=[{"text": "头孢曲松已静滴完成。", "citation_ids": [order_ceft.source_id, n_item.source_id]}],
            allowed_source_ids=[order_ceft.source_id, n_item.source_id],
            catalog_by_id={order_ceft.source_id: order_ceft, n_item.source_id: n_item},
            yesterday_course_text="",
            doctor_supplement="",
            note_date=TODAY,
        )
        assert checks["passed"] is False, f"应拦截: {n_text}"
        assert paras[0]["needs_verify"] is True
        assert len(checks["order_execution_warnings"]) == 1

    n_ok = _src("nursing:nursing_record:r4pos:bbbb0001", "nursing_record", "09:00 予头孢曲松静滴，09:45 输注完毕。")
    for ok_claim in ("头孢曲松已静滴完成。", "今晨09:00予头孢曲松静滴，于09:45输注完毕。"):
        p_ok, _, q_ok = svc.run_five_layer_quality_checks(
            paragraphs=[{"text": ok_claim, "citation_ids": [order_ceft.source_id, n_ok.source_id]}],
            allowed_source_ids=[order_ceft.source_id, n_ok.source_id],
            catalog_by_id={order_ceft.source_id: order_ceft, n_ok.source_id: n_ok},
            yesterday_course_text="",
            doctor_supplement="",
            note_date=TODAY,
        )
        assert q_ok["passed"] is True, f"正例不应误拦截: {ok_claim}"
        assert p_ok[0]["needs_verify"] is False

    # 2) 程序防自证：即便 LLM 声称 completed，但引文不存在于护理原文或指向暂停文本 -> 程序必须拦截
    n_paused = _src("nursing:nursing_record:r4pause:cccc0001", "nursing_record", "09:00 头孢曲松已静滴，因皮疹暂停。")
    p_fake, _, q_fake = svc.run_five_layer_quality_checks(
        paragraphs=[{"text": "头孢曲松已静滴完成。", "citation_ids": [order_ceft.source_id, n_paused.source_id]}],
        allowed_source_ids=[order_ceft.source_id, n_paused.source_id],
        catalog_by_id={order_ceft.source_id: order_ceft, n_paused.source_id: n_paused},
        yesterday_course_text="",
        doctor_supplement="",
        note_date=TODAY,
        medication_execution_evidence=[
            {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": n_paused.source_id,
                "evidence_quote": "09:00 头孢曲松已静滴完成",  # 伪造引文，原文中不存在
                "evidence_status": "completed",
                "same_drug_event": True,
                "supports_claim": True,
            }
        ],
    )
    assert q_fake["passed"] is False
    assert p_fake[0]["needs_verify"] is True

    # 3) 端到端 generate_daily_note：主 LLM 已给出结构化语义证据时复用（仅 1 次调用，不重复调模型）；
    #    若主 LLM 未提供且护理记录有歧义，则触发至多 1 次批量语义复核，复核超时/异常必须 fail-closed
    rows = _make_sample_rows()
    rows["nursing_record"] = [
        {
            "document_id": "nr-r4-1",
            "document_title": "护理执行记录",
            "record_datetime": "2026-04-04T09:15:00",
            "record_content": "09:00 头孢曲松已静滴，因皮疹暂停。",
        }
    ]
    _patch_rows(monkeypatch, rows)
    prep = svc.prepare_daily_note(CASE, note_type="daily_course", window="24", now=NOW)
    nursing_sid = next(s["source_id"] for s in prep["sources"] if s["table"] == "nursing_record")

    # 3a) 主 LLM 复用返回 evidence_status="paused" -> 仅 1 次 LLM 调用，直接拦截标待核实
    calls_reuse: list[str] = []

    async def llm_reuse(prompt: str, **kwargs):
        calls_reuse.append(prompt)
        return {
            "content": json.dumps(
                {
                    "title": "2026-04-04 日常病程记录",
                    "paragraphs": [{"text": "头孢曲松已静滴完成。", "citation_ids": [nursing_sid]}],
                    "extracted_plans": [],
                    "medication_execution_evidence": [
                        {
                            "paragraph_index": 0,
                            "drug_name": "头孢曲松",
                            "claim_status": "completed",
                            "source_id": nursing_sid,
                            "evidence_quote": "09:00 头孢曲松已静滴，因皮疹暂停。",
                            "evidence_status": "paused",
                            "evidence_time": "09:00",
                        }
                    ],
                },
                ensure_ascii=False,
            )
        }

    res_reuse = await svc.generate_daily_note(
        CASE,
        note_type="daily_course",
        window="24",
        selected_source_ids=[nursing_sid],
        expected_catalog_version=prep["catalog_version"],
        now=NOW,
        llm_caller=llm_reuse,
    )
    assert len(calls_reuse) == 1
    assert res_reuse["quality_checks"]["passed"] is False
    assert res_reuse["paragraphs"][0]["needs_verify"] is True
    assert "已暂停" in res_reuse["quality_checks"]["order_execution_warnings"][0]

    # 3b) 主 LLM 遗漏语义字段且复核调用失败 -> 至多 1 次复核调用（总计 2 次），fail-closed 标待核实
    calls_fail: list[str] = []

    async def llm_verify_fail(prompt: str, **kwargs):
        calls_fail.append(prompt)
        if len(calls_fail) == 1:
            return {
                "content": json.dumps(
                    {
                        "title": "2026-04-04 日常病程记录",
                        "paragraphs": [{"text": "头孢曲松已静滴完成。", "citation_ids": [nursing_sid]}],
                        "extracted_plans": [],
                    },
                    ensure_ascii=False,
                )
            }
        raise RuntimeError("verify_timeout")

    res_fail = await svc.generate_daily_note(
        CASE,
        note_type="daily_course",
        window="24",
        selected_source_ids=[nursing_sid],
        expected_catalog_version=prep["catalog_version"],
        now=NOW,
        llm_caller=llm_verify_fail,
    )
    assert len(calls_fail) == 2
    assert res_fail["quality_checks"]["passed"] is False
    assert res_fail["paragraphs"][0]["needs_verify"] is True


@pytest.mark.asyncio
async def test_codex_r5_single_event_binding_and_order_independent_verdict(monkeypatch):
    """Codex R4 阻断项永久回归：按单给药事件（药名 + 时点 + 状态 + 原文事件句）独立核验，裁决结果严格与 LLM 证据排列顺序无关。"""

    async def _probe(raw: str, body: str, evidence_keys: str, *, expect_needs_verify: bool, expect_calls: int) -> None:
        rows = _make_sample_rows()
        rows["nursing_record"] = [
            {
                "document_id": "nr-r5",
                "document_title": "护理执行记录",
                "record_datetime": "2026-04-04T10:05:00",
                "record_content": raw,
            }
        ]
        _patch_rows(monkeypatch, rows)
        kw = dict(note_type="daily_course", window="24", now=NOW.replace(hour=11, minute=30))
        prep = svc.prepare_daily_note(CASE, **kw)
        sid = next(s["source_id"] for s in prep["sources"] if s["table"] == "nursing_record")
        entries = {
            "A": {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "09:00 头孢曲松已静滴完成。",
                "evidence_status": "completed",
                "evidence_time": "09:00",
            },
            "B": {
                "paragraph_index": 0,
                "drug_name": "左氧氟沙星",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "10:00 左氧氟沙星因皮疹暂停。",
                "evidence_status": "paused",
                "evidence_time": "10:00",
            },
            "T": {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "10:00 头孢曲松因皮疹暂停。",
                "evidence_status": "completed",
                "evidence_time": "10:00",
            },
            "P": {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "10:00 头孢曲松因皮疹暂停。",
                "evidence_status": "paused",
                "evidence_time": "10:00",
            },
        }
        calls: list[int] = []

        async def _stub(prompt: str, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                out = {
                    "title": "日常病程记录",
                    "paragraphs": [{"text": body, "citation_ids": [sid]}],
                    "extracted_plans": [],
                    "medication_execution_evidence": [entries[k] for k in evidence_keys],
                }
            else:
                out = {"verdicts": []}
            return {"content": json.dumps(out, ensure_ascii=False)}

        res = await svc.generate_daily_note(
            CASE,
            **kw,
            selected_source_ids=[sid],
            expected_catalog_version=prep["catalog_version"],
            llm_caller=_stub,
        )
        assert len(calls) == expect_calls, f"calls mismatch for {evidence_keys}: {len(calls)} != {expect_calls}"
        assert res["paragraphs"][0]["needs_verify"] is expect_needs_verify
        assert res["quality_checks"]["passed"] is (not expect_needs_verify)

    raw_two_drugs = "09:00 头孢曲松已静滴完成。10:00 左氧氟沙星因皮疹暂停。"
    raw_same_drug = "09:00 头孢曲松已静滴完成。10:00 头孢曲松因皮疹暂停。"
    body_two_drugs = "头孢曲松已静滴完成，左氧氟沙星已静滴完成。"

    # 1. 同句两药：AB / BA 顺序完全无关，均仅 1 次调用且必拦截；仅给 A 时必须对左氧触发复核且失败闭合
    await _probe(raw_two_drugs, body_two_drugs, "AB", expect_needs_verify=True, expect_calls=1)
    await _probe(raw_two_drugs, body_two_drugs, "BA", expect_needs_verify=True, expect_calls=1)
    await _probe(raw_two_drugs, body_two_drugs, "A", expect_needs_verify=True, expect_calls=2)

    # 2. 同药不同时点：09:00 完成、10:00 暂停，草稿声称 10:00 完成（不论传 T 还是空 verdicts=[]）均必拦截
    await _probe(raw_same_drug, "10:00 头孢曲松已静滴完成。", "T", expect_needs_verify=True, expect_calls=1)
    await _probe(raw_same_drug, "10:00 头孢曲松已静滴完成。", "", expect_needs_verify=True, expect_calls=2)

    # 3. 同药未指定时点但同时存在完成与暂停冲突证据：AP 与 PA 排列顺序均拦截，绝不因先遇到 A 提前放行
    await _probe(raw_same_drug, "头孢曲松已静滴完成。", "AP", expect_needs_verify=True, expect_calls=1)
    await _probe(raw_same_drug, "头孢曲松已静滴完成。", "PA", expect_needs_verify=True, expect_calls=1)

    # 4. 阳性对照：同药正确时点与正确完成证据正常放行（仅 1 次主模型调用）
    await _probe(raw_two_drugs, "09:00 头孢曲松已静滴完成。", "A", expect_needs_verify=False, expect_calls=1)


@pytest.mark.asyncio
async def test_codex_r6_multi_drug_compound_and_comma_same_drug_time_binding(monkeypatch):
    """Codex R5 阻断项永久回归：多药联合表述须逐药实证、无法可靠拆分的复杂表述保守标待核实、同药逗号分隔多时点严格按分句时钟绑定。"""

    async def _probe(
        raw: str,
        body: str,
        evidence_keys: Sequence[str],
        *,
        expect_needs_verify: bool,
        expect_calls: int | None = None,
    ) -> None:
        rows = _make_sample_rows()
        rows["nursing_record"] = [
            {
                "document_id": "nr-r6",
                "document_title": "护理执行记录",
                "record_datetime": "2026-04-04T10:05:00",
                "record_content": raw,
            }
        ]
        _patch_rows(monkeypatch, rows)
        kw = dict(note_type="daily_course", window="24", now=NOW.replace(hour=11, minute=30))
        prep = svc.prepare_daily_note(CASE, **kw)
        sid = next(s["source_id"] for s in prep["sources"] if s["table"] == "nursing_record")
        entries = {
            "A": {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "09:00 头孢曲松已静滴完成。",
                "evidence_status": "completed",
                "evidence_time": "09:00",
            },
            "B_PAUSED": {
                "paragraph_index": 0,
                "drug_name": "左氧氟沙星",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "10:00 左氧氟沙星因皮疹暂停。",
                "evidence_status": "paused",
                "evidence_time": "10:00",
            },
            "B_DONE": {
                "paragraph_index": 0,
                "drug_name": "左氧氟沙星",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "10:00 左氧氟沙星已静滴完成。",
                "evidence_status": "completed",
                "evidence_time": "10:00",
            },
            "T_PAUSE_MISLABELED": {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "09:00 头孢曲松因皮疹暂停",
                "evidence_status": "completed",
                "evidence_time": "09:00",
            },
            "U_10_DONE": {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "10:00 头孢曲松已静滴完成",
                "evidence_status": "completed",
                "evidence_time": "10:00",
            },
            "SNEAKY_NO_TIME": {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "头孢曲松已静滴完成",
                "evidence_status": "completed",
                "evidence_time": "",
            },
            "EMPTY_DRUG": {
                "paragraph_index": 0,
                "drug_name": "",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "09:00 头孢曲松已静滴完成。",
                "evidence_status": "completed",
                "evidence_time": "09:00",
            },
        }
        calls: list[int] = []

        async def _stub(prompt: str, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                out = {
                    "title": "日常病程记录",
                    "paragraphs": [{"text": body, "citation_ids": [sid]}],
                    "extracted_plans": [],
                    "medication_execution_evidence": [entries[k] for k in evidence_keys],
                }
            else:
                out = {"verdicts": []}
            return {"content": json.dumps(out, ensure_ascii=False)}

        res = await svc.generate_daily_note(
            CASE,
            **kw,
            selected_source_ids=[sid],
            expected_catalog_version=prep["catalog_version"],
            llm_caller=_stub,
        )
        if expect_calls is not None:
            assert len(calls) == expect_calls, f"calls mismatch for {body} / {evidence_keys}: {len(calls)} != {expect_calls}"
        assert res["paragraphs"][0]["needs_verify"] is expect_needs_verify, f"mismatch for {body} / {evidence_keys}"
        assert res["quality_checks"]["passed"] is (not expect_needs_verify)

    raw_mix = "09:00 头孢曲松已静滴完成。10:00 左氧氟沙星因皮疹暂停。"
    raw_both_done = "09:00 头孢曲松已静滴完成。10:00 左氧氟沙星已静滴完成。"

    # 1. Codex R5 场景一：多药联合表述（顿号 / “和” / “联合” / “+”），仅头孢证据均须拦截；两药均实证完成才放行
    await _probe(raw_mix, "头孢曲松、左氧氟沙星均已静滴完成。", ("A", "B_PAUSED"), expect_needs_verify=True, expect_calls=1)
    await _probe(raw_mix, "头孢曲松、左氧氟沙星均已静滴完成。", ("B_PAUSED", "A"), expect_needs_verify=True, expect_calls=1)
    await _probe(raw_mix, "头孢曲松、左氧氟沙星均已静滴完成。", ("A",), expect_needs_verify=True, expect_calls=2)
    await _probe(raw_mix, "头孢曲松和左氧氟沙星均已静滴完成。", ("A",), expect_needs_verify=True, expect_calls=2)
    await _probe(raw_mix, "头孢曲松联合左氧氟沙星均已静滴完成。", ("A",), expect_needs_verify=True, expect_calls=2)
    await _probe(raw_mix, "头孢曲松已静滴完成。", ("A",), expect_needs_verify=False, expect_calls=1)
    await _probe(raw_both_done, "头孢曲松、左氧氟沙星均已静滴完成。", ("A", "B_DONE"), expect_needs_verify=False, expect_calls=1)

    # 2. Codex R5 场景二：同药不同时间（句号与逗号分隔均须严格绑定对应分句时钟）
    for sep in ("。", "，"):
        events = f"09:00 头孢曲松因皮疹暂停{sep}10:00 头孢曲松已静滴完成。"
        await _probe(events, "09:00 头孢曲松已静滴完成。", ("T_PAUSE_MISLABELED",), expect_needs_verify=True, expect_calls=1)
        await _probe(events, "10:00 头孢曲松已静滴完成。", ("U_10_DONE",), expect_needs_verify=False, expect_calls=1)

    # 3. 扩展对抗：同药逗号分隔时省略引文时钟企图借用 10:00、单分句声明双时点、空 drug_name、无机盐不互串
    events_comma = "09:00 头孢曲松因皮疹暂停，10:00 头孢曲松已静滴完成。"
    await _probe(events_comma, "09:00 头孢曲松已静滴完成。", ("SNEAKY_NO_TIME",), expect_needs_verify=True, expect_calls=1)
    await _probe(events_comma, "09:00、10:00 头孢曲松均已静滴完成。", ("U_10_DONE",), expect_needs_verify=True, expect_calls=2)
    await _probe(raw_mix, "头孢曲松已静滴完成，左氧氟沙星已静滴完成。", ("A", "EMPTY_DRUG"), expect_needs_verify=True, expect_calls=2)

    assert svc._drug_matches_group("氯化钾", svc._normalize_drug_token("氯化钠")) is False
    assert svc._drug_matches_group("头孢曲松", svc._normalize_drug_token("注射用头孢曲松钠")) is True
    assert svc._drug_matches_group("头孢曲松", svc._normalize_drug_token("头孢曲松和左氧氟沙星")) is False


@pytest.mark.asyncio
async def test_codex_r7_full_sentence_semantic_medication_event_and_rewrite_parity(monkeypatch):
    """Codex R6/R7 永久回归：按完整句级语义保留跨逗号药名与时间修饰约束，不误合并非用药状态句，且生成与改写共用核验链路。"""

    async def _run_case(
        raw: str,
        body: str,
        evidence_keys: Sequence[str],
        *,
        expect_needs_verify: bool,
        expect_calls: int | None = None,
        via_rewrite: bool = False,
    ) -> None:
        rows = _make_sample_rows()
        rows["nursing_record"] = [
            {
                "document_id": "nr-r7",
                "document_title": "护理执行记录",
                "record_datetime": "2026-04-04T10:05:00",
                "record_content": raw,
            }
        ]
        _patch_rows(monkeypatch, rows)
        kw = dict(note_type="daily_course", window="24", now=NOW.replace(hour=11, minute=30))
        prep = svc.prepare_daily_note(CASE, **kw)
        sid = next(s["source_id"] for s in prep["sources"] if s["table"] == "nursing_record")
        entries = {
            "A": {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "09:00 头孢曲松已静滴完成。",
                "evidence_status": "completed",
                "evidence_time": "09:00",
            },
            "B_PAUSED": {
                "paragraph_index": 0,
                "drug_name": "左氧氟沙星",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "10:00 左氧氟沙星因皮疹暂停。",
                "evidence_status": "paused",
                "evidence_time": "10:00",
            },
            "U": {
                "paragraph_index": 0,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "source_id": sid,
                "evidence_quote": "10:00 头孢曲松已静滴完成",
                "evidence_status": "completed",
                "evidence_time": "10:00",
            },
        }
        calls: list[str] = []

        async def _stub(prompt: str, **kwargs):
            calls.append(prompt)
            if len(calls) == 1:
                out = {
                    "title": "日常病程记录",
                    "paragraphs": [{"text": body, "citation_ids": [sid]}],
                    "extracted_plans": [],
                    "medication_execution_evidence": [entries[k] for k in evidence_keys],
                }
            else:
                out = {"verdicts": []}
            return {"content": json.dumps(out, ensure_ascii=False)}

        if via_rewrite:
            res = await svc.rewrite_daily_note(
                CASE,
                **kw,
                paragraphs=[{"text": "原草稿占位。", "citation_ids": [sid]}],
                rewrite_style="concise",
                selected_source_ids=[sid],
                expected_catalog_version=prep["catalog_version"],
                llm_caller=_stub,
            )
        else:
            res = await svc.generate_daily_note(
                CASE,
                **kw,
                selected_source_ids=[sid],
                expected_catalog_version=prep["catalog_version"],
                llm_caller=_stub,
            )
        if expect_calls is not None:
            assert len(calls) == expect_calls, f"calls mismatch for {body}: {len(calls)} != {expect_calls}"
        assert res["paragraphs"][0]["needs_verify"] is expect_needs_verify, f"mismatch for {body}"
        assert res["quality_checks"]["passed"] is (not expect_needs_verify)
        if len(calls) >= 2:
            assert "paragraph_text" in calls[1]

    raw_joint = "09:00 头孢曲松已静滴完成。10:00 左氧氟沙星因皮疹暂停。"
    raw_time = "09:00 头孢曲松因皮疹暂停，10:00 头孢曲松已静滴完成。"

    # 1. Codex R6 全部 5 项联合用药反例（含原失败项“左氧氟沙星，头孢曲松均已静滴完成。”）及扩展变体
    for joint_body in (
        "左氧氟沙星，头孢曲松均已静滴完成。",
        "左氧氟沙星、头孢曲松均已静滴完成。",
        "头孢曲松、左氧氟沙星均已静滴完成。",
        "左氧氟沙星及头孢曲松均已静滴完成。",
        "左氧氟沙星、头孢曲松，均已静滴完成。",
        "左氧氟沙星，头孢曲松已静滴完成。",
        "美罗培南，头孢曲松均已静滴完成。",
    ):
        await _run_case(raw_joint, joint_body, ("A",), expect_needs_verify=True, expect_calls=2)

    # 2. Codex R6 全部 4 项时点用例（含原失败项“09:00，头孢曲松已静滴完成。”与正向对照）及扩展变体
    for time_body, expect_nv, expect_n in (
        ("09:00 头孢曲松已静滴完成。", True, 2),
        ("09:00、10:00 头孢曲松均已静滴完成。", True, 2),
        ("09:00，头孢曲松已静滴完成。", True, 2),
        ("今日09:00，头孢曲松已静滴完成。", True, 2),
        ("09:00，10:00，头孢曲松均已静滴完成。", True, 2),
        ("10:00 头孢曲松已静滴完成。", False, 1),
    ):
        await _run_case(raw_time, time_body, ("U",), expect_needs_verify=expect_nv, expect_calls=expect_n)

    # 3. 正向隔离对照：非用药临床状态/查房前置句、前序暂停句均不污染合法已完成事件（仅 1 次主模型调用，不误报）
    await _run_case(raw_time, "09:00 查房，患者生命体征平稳，10:00 头孢曲松已静滴完成。", ("U",), expect_needs_verify=False, expect_calls=1)
    await _run_case(raw_time, "09:00 头孢曲松因皮疹暂停，10:00 头孢曲松已静滴完成。", ("U",), expect_needs_verify=False, expect_calls=1)
    await _run_case(raw_joint, "患者一般情况可，09:00 头孢曲松已静滴完成。", ("A",), expect_needs_verify=False, expect_calls=1)

    # 4. 改写链路（rewrite_daily_note）与生成共用核验逻辑，两项 R6 反例同等拦截、正例同等放行
    await _run_case(raw_joint, "左氧氟沙星，头孢曲松均已静滴完成。", ("A",), expect_needs_verify=True, expect_calls=2, via_rewrite=True)
    await _run_case(raw_time, "09:00，头孢曲松已静滴完成。", ("U",), expect_needs_verify=True, expect_calls=2, via_rewrite=True)
    await _run_case(raw_time, "10:00 头孢曲松已静滴完成。", ("U",), expect_needs_verify=False, expect_calls=1, via_rewrite=True)


@pytest.mark.asyncio
async def test_codex_r8_short_quote_time_preservation_and_clinical_prefix_isolation(monkeypatch):
    """Codex R7/R8 永久回归：
    1) P1：带句号短引文必须还原护理原文完整分句时钟，缺失对应时间证据时严禁放行（生成与改写双链路）；
    2) P2：前置普通病情描述（如“09:00 无明显不适，”“患者状态平稳，”）不得被误合并为给药事件。
    """

    async def _probe_r8(
        raw: str,
        body: str,
        quote: str,
        evidence_time: str,
        *,
        expect_needs_verify: bool,
        expect_calls: int | None = None,
        record_datetime: str = "2026-04-04T10:05:00",
        via_rewrite: bool = False,
    ) -> None:
        rows = _make_sample_rows()
        rows["nursing_record"] = [
            {
                "document_id": "nr-r8",
                "document_title": "护理执行记录",
                "record_datetime": record_datetime,
                "record_content": raw,
            }
        ]
        _patch_rows(monkeypatch, rows)
        kw = dict(note_type="daily_course", window="24", now=NOW.replace(hour=11, minute=30))
        prep = svc.prepare_daily_note(CASE, **kw)
        sid = next(s["source_id"] for s in prep["sources"] if s["table"] == "nursing_record")
        entry = {
            "paragraph_index": 0,
            "drug_name": "头孢曲松",
            "claim_status": "completed",
            "source_id": sid,
            "evidence_quote": quote,
            "evidence_status": "completed",
            "evidence_time": evidence_time,
        }
        calls: list[int] = []

        async def _stub(prompt: str, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                out = {
                    "title": "日常病程记录",
                    "paragraphs": [{"text": body, "citation_ids": [sid]}],
                    "extracted_plans": [],
                    "medication_execution_evidence": [entry],
                }
            else:
                out = {"verdicts": []}
            return {"content": json.dumps(out, ensure_ascii=False)}

        if via_rewrite:
            res = await svc.rewrite_daily_note(
                CASE,
                **kw,
                paragraphs=[{"text": "原草稿。", "citation_ids": [sid]}],
                rewrite_style="concise",
                selected_source_ids=[sid],
                expected_catalog_version=prep["catalog_version"],
                llm_caller=_stub,
            )
        else:
            res = await svc.generate_daily_note(
                CASE,
                **kw,
                selected_source_ids=[sid],
                expected_catalog_version=prep["catalog_version"],
                llm_caller=_stub,
            )

        assert res["paragraphs"][0]["needs_verify"] is expect_needs_verify, (
            f"mode={'rewrite' if via_rewrite else 'generate'} body={body!r} quote={quote!r} time={evidence_time!r}"
        )
        assert res["quality_checks"]["passed"] is (not expect_needs_verify)
        if expect_calls is not None:
            assert len(calls) == expect_calls, f"calls mismatch for {body!r}: {len(calls)} != {expect_calls}"

    raw = "09:00 头孢曲松因皮疹暂停，10:00 头孢曲松已静滴完成。"
    wrong = "09:00，头孢曲松已静滴完成。"
    valid = "10:00 头孢曲松已静滴完成。"
    short = "头孢曲松已静滴完成"

    # Codex R7 全部 7 场景 × (generate + rewrite) = 14 项全量覆盖
    for via_rewrite in (False, True):
        # P1：带句号短引文（无 evidence_time / 伪造 evidence_time='09:00'）均必须拦截
        await _probe_r8(raw, wrong, short + "。", "", expect_needs_verify=True, via_rewrite=via_rewrite)
        await _probe_r8(raw, wrong, short + "。", "09:00", expect_needs_verify=True, via_rewrite=via_rewrite)
        # 对照：无句号短引文、完整引文、正向有效草稿
        await _probe_r8(raw, wrong, short, "", expect_needs_verify=True, via_rewrite=via_rewrite)
        await _probe_r8(raw, wrong, valid, "10:00", expect_needs_verify=True, via_rewrite=via_rewrite)
        await _probe_r8(raw, valid, valid, "10:00", expect_needs_verify=False, expect_calls=1, via_rewrite=via_rewrite)
        # P2：前置普通病情描述（含带时钟与不带时钟）不得被误合并为给药事件，且不触发多余复核调用
        await _probe_r8(
            raw,
            "09:00 无明显不适，" + valid,
            valid,
            "10:00",
            expect_needs_verify=False,
            expect_calls=1,
            via_rewrite=via_rewrite,
        )
        await _probe_r8(
            raw,
            "患者状态平稳，" + valid,
            valid,
            "10:00",
            expect_needs_verify=False,
            expect_calls=1,
            via_rewrite=via_rewrite,
        )

    # P1 补充边界：护理原文完全不含时钟且记录时间(10:05)不匹配草稿声称的 09:00 -> 必须待核实；记录时间确为 09:00 -> 正常放行
    await _probe_r8(
        "头孢曲松已静滴完成。",
        wrong,
        "头孢曲松已静滴完成。",
        "09:00",
        record_datetime="2026-04-04T10:05:00",
        expect_needs_verify=True,
    )
    await _probe_r8(
        "头孢曲松已静滴完成。",
        wrong,
        "头孢曲松已静滴完成。",
        "09:00",
        record_datetime="2026-04-04T09:00:00",
        expect_needs_verify=False,
        expect_calls=1,
    )


@pytest.mark.asyncio
async def test_codex_r9_semantic_architecture_zero_regex_bypass_and_strict_fail_closed(monkeypatch):
    """Codex R9 架构永久回归（严格对齐 apps/medqc-web/AGENTS.md 医学语义原则）：
    1. 零正则预筛跳过：同义表述（已输毕/已滴注完毕/已用完）无主证据时必须进入批量语义复核 LLM，且生成与改写合同一致；
    2. 严格失败闭合：复核缺少 verdicts 键、空 verdicts（未声明 no_medication_execution_claims=true）均必须标待核实；
    3. 明确无给药主张确认：护理记录仅记录一般状态、复核显式返回 no_medication_execution_claims=true 时正常放行；
    4. 如实记录暂停/否定：草稿如实陈述暂停且与护理原文一致时，程序不得用关键词误拦模型语义；
    5. 开始时间与完成时间区分、中文时钟格式归一化（9时/9点/09时00分/上午九点）及第二药物同义词逃逸拦截。
    """

    async def _run_r9(
        *,
        raw: str,
        body: str,
        primary_evidence: list[dict[str, Any]] | None,
        verifier_response: dict[str, Any] | None,
        expect_needs_verify: bool,
        expect_calls: int,
        via_rewrite: bool = False,
    ) -> None:
        rows = _make_sample_rows()
        rows["nursing_record"] = [
            {
                "document_id": "nr-r9",
                "document_title": "护理执行记录",
                "record_datetime": "2026-04-04T10:05:00",
                "record_content": raw,
            }
        ]
        _patch_rows(monkeypatch, rows)
        kw = dict(note_type="daily_course", window="24", now=NOW.replace(hour=11, minute=30))
        prep = svc.prepare_daily_note(CASE, **kw)
        sid = next(s["source_id"] for s in prep["sources"] if s["table"] == "nursing_record")

        def _bind_sid(items: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
            if items is None:
                return None
            return [{**it, "source_id": sid if it.get("source_id") == "__SID__" else it.get("source_id", "")} for it in items]

        bound_primary = _bind_sid(primary_evidence)
        bound_verifier: dict[str, Any] | None = None
        if verifier_response is not None:
            bound_verifier = dict(verifier_response)
            if isinstance(bound_verifier.get("verdicts"), list):
                bound_verifier["verdicts"] = _bind_sid(bound_verifier["verdicts"])

        calls: list[str] = []

        async def _stub(prompt: str, **kwargs):
            calls.append(prompt)
            if len(calls) == 1:
                out: dict[str, Any] = {
                    "title": "日常病程记录",
                    "paragraphs": [{"text": body, "citation_ids": [sid]}],
                    "extracted_plans": [],
                }
                if bound_primary is not None:
                    out["medication_execution_evidence"] = bound_primary
                return {"content": json.dumps(out, ensure_ascii=False)}
            assert bound_verifier is not None
            return {"content": json.dumps(bound_verifier, ensure_ascii=False)}

        if via_rewrite:
            res = await svc.rewrite_daily_note(
                CASE,
                **kw,
                paragraphs=[{"text": "原草稿。", "citation_ids": [sid]}],
                rewrite_style="concise",
                selected_source_ids=[sid],
                expected_catalog_version=prep["catalog_version"],
                llm_caller=_stub,
            )
        else:
            res = await svc.generate_daily_note(
                CASE,
                **kw,
                selected_source_ids=[sid],
                expected_catalog_version=prep["catalog_version"],
                llm_caller=_stub,
            )

        assert len(calls) == expect_calls, f"calls mismatch for {body!r}: {len(calls)} != {expect_calls}"
        assert res["paragraphs"][0]["needs_verify"] is expect_needs_verify, f"nv mismatch for {body!r}"
        assert res["quality_checks"]["passed"] is (not expect_needs_verify)
        # 核验生成与改写双入口 Prompt 均统一包含 medication_execution_evidence 契约
        assert "medication_execution_evidence" in calls[0]

    pair = "09:00 开始静滴头孢曲松，10:00 输注完毕。"
    one = "09:00 开始静滴头孢曲松于10:00输注完毕。"
    paused = "09:00 头孢曲松因皮疹暂停。"
    raw_mix = "09:00 头孢曲松已静滴完成。10:00 左氧氟沙星因皮疹暂停。"

    for via_rewrite in (False, True):
        # 1. 同义表达零正则跳过：主模型未给证据 -> 强制进入批量语义复核并采信否定结论
        for syn_body in ("头孢曲松已输毕。", "头孢曲松已滴注完毕。", "头孢曲松已用完。"):
            await _run_r9(
                raw=paused,
                body=syn_body,
                primary_evidence=None,
                verifier_response={
                    "verdicts": [
                        {
                            "paragraph_index": 0,
                            "drug_name": "头孢曲松",
                            "claim_status": "completed",
                            "source_id": "__SID__",
                            "evidence_quote": paused,
                            "evidence_status": "paused",
                            "evidence_time": "09:00",
                            "same_drug_event": True,
                            "supports_claim": False,
                            "reason": "原文为因皮疹暂停，不可写成已完成",
                        }
                    ]
                },
                expect_needs_verify=True,
                expect_calls=2,
                via_rewrite=via_rewrite,
            )

        # 2. 复核异常输出严格失败闭合：缺少 verdicts 键 / 空 verdicts 未显式声明无给药主张 -> 均标待核实
        await _run_r9(
            raw=pair,
            body="头孢曲松于09:00已静滴完成。",
            primary_evidence=None,
            verifier_response={},
            expect_needs_verify=True,
            expect_calls=2,
            via_rewrite=via_rewrite,
        )
        await _run_r9(
            raw=pair,
            body="头孢曲松于09:00已静滴完成。",
            primary_evidence=None,
            verifier_response={"verdicts": []},
            expect_needs_verify=True,
            expect_calls=2,
            via_rewrite=via_rewrite,
        )

        # 3. 非用药护理段落：批量复核显式确认 no_medication_execution_claims=true -> 正常放行
        await _run_r9(
            raw="08:30 巡视病房，患者夜间睡眠可，切口敷料干燥。",
            body="患者昨夜睡眠可，切口敷料干燥无渗液。",
            primary_evidence=None,
            verifier_response={"verdicts": [], "no_medication_execution_claims": True},
            expect_needs_verify=False,
            expect_calls=2,
            via_rewrite=via_rewrite,
        )

        # 4. 开始时间 vs 完成时间区分（含单句与分句、空白 evidence_time、错误 evidence_time）
        for src_text in (pair, one):
            await _run_r9(
                raw=src_text,
                body="头孢曲松于09:00已静滴完成。",
                primary_evidence=[
                    {
                        "paragraph_index": 0,
                        "drug_name": "头孢曲松",
                        "claim_status": "completed",
                        "source_id": "__SID__",
                        "evidence_quote": src_text,
                        "evidence_status": "completed",
                        "evidence_time": "09:00",
                    }
                ],
                verifier_response={
                    "verdicts": [
                        {
                            "paragraph_index": 0,
                            "drug_name": "头孢曲松",
                            "claim_status": "completed",
                            "claim_time": "09:00",
                            "source_id": "__SID__",
                            "evidence_quote": src_text,
                            "evidence_status": "completed",
                            "evidence_time": "10:00",
                            "evidence_time_role": "completion",
                            "same_drug_event": True,
                            "supports_claim": False,
                            "reason": "09:00为开始静滴时间，10:00方输注完毕",
                        }
                    ]
                },
                expect_needs_verify=True,
                expect_calls=2,
                via_rewrite=via_rewrite,
            )
            await _run_r9(
                raw=src_text,
                body="头孢曲松于10:00已静滴完成。",
                primary_evidence=[
                    {
                        "paragraph_index": 0,
                        "drug_name": "头孢曲松",
                        "claim_status": "completed",
                        "source_id": "__SID__",
                        "evidence_quote": src_text,
                        "evidence_status": "completed",
                        "evidence_time": "10:00",
                    }
                ],
                verifier_response=None,
                expect_needs_verify=False,
                expect_calls=1,
                via_rewrite=via_rewrite,
            )

        # 5. 正向同义词护理原文（不含传统“静脉滴注/静滴”关键词）+ LLM 判定已完成 -> 程序只验真不靠关键词重判，正常放行
        await _run_r9(
            raw="10:00 头孢曲松已用完，患者无不适。",
            body="头孢曲松已于10点用完。",
            primary_evidence=[
                {
                    "paragraph_index": 0,
                    "drug_name": "头孢曲松",
                    "claim_status": "completed",
                    "claim_time": "10:00",
                    "source_id": "__SID__",
                    "evidence_quote": "10:00 头孢曲松已用完，患者无不适。",
                    "evidence_status": "completed",
                    "evidence_time": "10:00",
                }
            ],
            verifier_response=None,
            expect_needs_verify=False,
            expect_calls=1,
            via_rewrite=via_rewrite,
        )

        # 6. 如实记录暂停（非声称已完成）与如实双时点（09:00 started + 10:00 completed）-> 程序不误拦
        await _run_r9(
            raw=paused,
            body="今晨09:00头孢曲松因皮疹暂停使用。",
            primary_evidence=[
                {
                    "paragraph_index": 0,
                    "drug_name": "头孢曲松",
                    "claim_status": "paused",
                    "claim_time": "09:00",
                    "source_id": "__SID__",
                    "evidence_quote": paused,
                    "evidence_status": "paused",
                    "evidence_time": "09:00",
                    "same_drug_event": True,
                    "supports_claim": True,
                }
            ],
            verifier_response=None,
            expect_needs_verify=False,
            expect_calls=1,
            via_rewrite=via_rewrite,
        )
        await _run_r9(
            raw=pair,
            body="晨间予头孢曲松静滴，09:00开始静滴，10:00输注完毕。",
            primary_evidence=[
                {
                    "paragraph_index": 0,
                    "drug_name": "头孢曲松",
                    "claim_status": "started",
                    "claim_time": "09:00",
                    "source_id": "__SID__",
                    "evidence_quote": pair,
                    "evidence_status": "started",
                    "evidence_time": "09:00",
                },
                {
                    "paragraph_index": 0,
                    "drug_name": "头孢曲松",
                    "claim_status": "completed",
                    "claim_time": "10:00",
                    "source_id": "__SID__",
                    "evidence_quote": pair,
                    "evidence_status": "completed",
                    "evidence_time": "10:00",
                },
            ],
            verifier_response=None,
            expect_needs_verify=False,
            expect_calls=1,
            via_rewrite=via_rewrite,
        )

        # 7. 第二药物采用同义词（主模型漏覆盖左氧氟沙星）-> 自动升级批量语义复核并拦截
        await _run_r9(
            raw=raw_mix,
            body="头孢曲松已静滴完成，左氧氟沙星已输毕。",
            primary_evidence=[
                {
                    "paragraph_index": 0,
                    "drug_name": "头孢曲松",
                    "claim_status": "completed",
                    "source_id": "__SID__",
                    "evidence_quote": "09:00 头孢曲松已静滴完成。",
                    "evidence_status": "completed",
                    "evidence_time": "09:00",
                }
            ],
            verifier_response={
                "verdicts": [
                    {
                        "paragraph_index": 0,
                        "drug_name": "左氧氟沙星",
                        "claim_status": "completed",
                        "source_id": "__SID__",
                        "evidence_quote": "10:00 左氧氟沙星因皮疹暂停。",
                        "evidence_status": "paused",
                        "evidence_time": "10:00",
                        "same_drug_event": True,
                        "supports_claim": False,
                        "reason": "左氧氟沙星因皮疹暂停，未完成",
                    }
                ]
            },
            expect_needs_verify=True,
            expect_calls=2,
            via_rewrite=via_rewrite,
        )

    # 8. 中文时钟格式标准化覆盖（9时/9点/09时00分/上午九点/下午两点半，且不误伤“一点不适”“24小时内”）
    assert svc._extract_clock_times("头孢曲松于9时已静滴完成") == ("09:00",)
    assert svc._extract_clock_times("头孢曲松于9点已静滴完成") == ("09:00",)
    assert svc._extract_clock_times("09时00分，头孢曲松已静滴完成") == ("09:00",)
    assert svc._extract_clock_times("上午九点半给药，下午两点复查") == ("09:30", "14:00")
    assert svc._extract_clock_times("患者无一点不适，24小时内复查血常规") == ()


@pytest.mark.asyncio
async def test_codex_r10_redaction_clock_full_coverage_schema_and_order_only_parity(monkeypatch):
    """Codex 护理用药永久回归（generate/rewrite 双链路）：
    1. 脱敏保真安全时钟（于09:00）与 660 字长段不截断（超限截断严格 fail-closed）；
    2. claim_text 与最终草稿正文及 claim_time 一致性校验（拦截 wrong-main-time / lost-review-time）；
    3. 同药多次给药句/分句级完整覆盖（拦截 partial-main / partial-verifier）；
    4. 严格 paragraph_index 与布尔类型校验（拦截 missing-index / invalid-bools）；
    5. 仅引用医嘱同义词“已输毕”统一语义核验拦截（order-only-1 / order-only-2）；
    6. 独立复核明确确认“无中断，顺利完成”不被“中断”子串误拦（negated-interruption）。
    """
    base = "09:00 头孢曲松静滴完成。"
    source = base + "10:00 头孢曲松因皮疹暂停。"
    first = "09:00 头孢曲松已输毕。"
    second = "10:00 头孢曲松已输毕。"
    normal = "09:00 头孢曲松输注全程无中断，顺利完成。"
    pair = "09:00 开始静滴头孢曲松，10:00 输注完毕。"
    wrong = "头孢曲松于09:00已输毕。"
    joint = "09:00及10:00 头孢曲松均已输毕。"
    later = "10:00 头孢曲松静滴完成。"

    scenarios = [
        ("short-clock", "09:00 头孢曲松因皮疹暂停，10:00 头孢曲松静滴完成。", ["10时00分头孢曲松已静滴完成。"], True),
        ("joint-primary", source, [joint], False),
        ("joint-review", source, [joint], False),
        ("joint-duplicate", source, [joint], False),
        ("joint-borrowed-clock", source, [joint], False),
        ("joint-complete", base + later, [joint], True),
        ("joint-complete-reverse", base + later, [joint], True),
        ("null-verdict", base, [first], False),
        ("mixed-verdicts", base, [first], False),
        ("contradictory-verdicts", base, [first], False),
        ("no-claims", "患者安睡。", ["患者安睡。"], True),
        ("tail-omission", source, ["患者诉一般情况平稳，饮食睡眠尚可。" * 38 + second], False),
        ("wrong-main-time", pair, [wrong], False),
        ("lost-review-time", pair, [wrong], False),
        ("control", base, [first], True),
        ("partial-main", source, [first + second], False),
        ("partial-verifier", source, [first + second], False),
        ("two-paragraphs", source, [first, second], False),
        ("missing-index", source, [first, second], False),
        ("invalid-bools", base, [first], False),
        ("negated-interruption", normal, [first], True),
        ("order-only-1", base, ["注射用头孢哌酮钠舒巴坦钠已静滴完成。"], False),
        ("order-only-2", base, ["注射用头孢哌酮钠舒巴坦钠已输毕。"], False),
    ]

    for mode in ("generate", "rewrite"):
        for label, raw, bodies, expected_passed in scenarios:
            rows = _make_sample_rows()
            rows["nursing_record"] = [
                {
                    "document_id": "nr-r10",
                    "document_title": "护理执行记录",
                    "record_datetime": "2026-04-04T10:05:00",
                    "record_content": raw,
                }
            ]
            _patch_rows(monkeypatch, rows)
            kw = dict(note_type="daily_course", window="24", now=NOW.replace(hour=11, minute=30))
            prep = svc.prepare_daily_note(CASE, **kw)
            sid = (
                _find_source_id(prep, "order")
                if label.startswith("order-only")
                else next(s["source_id"] for s in prep["sources"] if s["table"] == "nursing_record")
            )
            proof = {
                "paragraph_index": 0,
                "claim_text": first,
                "drug_name": "头孢曲松",
                "claim_status": "completed",
                "claim_time": "09:00",
                "source_id": sid,
                "evidence_quote": normal if raw == normal else base,
                "evidence_status": "completed",
                "evidence_time": "09:00",
                "evidence_time_role": "completion",
            }
            if label == "short-clock":
                proof.update(claim_text="", claim_time="", evidence_time="", evidence_quote="头孢曲松静滴完成。")
            if bodies == [joint]:
                proof.update(claim_text=joint)
            if raw == pair:
                proof.update(claim_text=wrong, claim_time="10:00", evidence_time="10:00", evidence_quote=pair)

            calls: list[int] = []

            async def _stub(prompt: str, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    out: dict[str, Any] = {
                        "title": "日常病程记录",
                        "paragraphs": [{"text": line, "citation_ids": [sid]} for line in bodies],
                        "extracted_plans": [],
                    }
                    if label in ("partial-main", "wrong-main-time", "joint-primary", "short-clock"):
                        out["medication_execution_evidence"] = [proof]
                    return {"content": json.dumps(out, ensure_ascii=False)}

                ev = {**proof, "same_drug_event": True, "supports_claim": True, "reason": "第一条有逐字依据"}
                if label == "lost-review-time":
                    review = json.loads(prompt.split("待核验段落与护理记录：\n")[-1])["items"][0]
                    seen = review["paragraph_text"]
                    assert "09:00" in seen
                    ev.update(claim_time="", claim_text=seen)
                if label == "missing-index":
                    del ev["paragraph_index"]
                if label == "invalid-bools":
                    ev.update(same_drug_event="false", supports_claim="false")
                out = {"verdicts": [ev], "no_medication_execution_claims": False}
                if label.startswith("joint-") and label not in ("joint-primary", "joint-review"):
                    other = dict(ev)
                    if label != "joint-duplicate":
                        other.update(claim_time="10:00")
                    if label.startswith("joint-complete"):
                        other.update(evidence_quote=later, evidence_time="10:00")
                    out["verdicts"] = [other, ev] if label.endswith("-reverse") else [ev, other]
                if label in ("no-claims", "null-verdict"):
                    out = {"verdicts": [] if label == "no-claims" else [None], "no_medication_execution_claims": True}
                if label == "mixed-verdicts":
                    out["verdicts"] = [ev, None]
                if label == "contradictory-verdicts":
                    out["no_medication_execution_claims"] = True
                if label == "tail-omission":
                    seen = json.loads(prompt.split("待核验段落与护理记录：\n")[-1])["items"][0]["paragraph_text"]
                    assert "已输毕" in seen
                    ev.update(supports_claim=False)
                return {"content": json.dumps(out, ensure_ascii=False)}

            if mode == "rewrite":
                res = await svc.rewrite_daily_note(
                    CASE,
                    **kw,
                    paragraphs=[{"text": "原草稿。", "citation_ids": [sid]}],
                    rewrite_style="concise",
                    selected_source_ids=[sid],
                    expected_catalog_version=prep["catalog_version"],
                    llm_caller=_stub,
                )
            else:
                res = await svc.generate_daily_note(
                    CASE,
                    **kw,
                    selected_source_ids=[sid],
                    expected_catalog_version=prep["catalog_version"],
                    llm_caller=_stub,
                )

            q = res["quality_checks"]
            if label == "short-clock":
                assert len(calls) == 1
            if label.startswith("joint-"):
                assert len(calls) == 2, f"{mode}/{label} 同批复核须覆盖全部时点"
            assert q["passed"] is expected_passed, f"failed {mode}/{label}: {q['order_execution_warnings']}"
            if expected_passed:
                assert all(not p["needs_verify"] for p in res["paragraphs"])
            else:
                assert res["paragraphs"][-1]["needs_verify"] is True
                assert bool(q["order_execution_warnings"])



