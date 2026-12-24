"""AI 查房前要点（院内私有模型目标层）确定性打包、程序验真、缓存与降级单元测试。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services import ward_round_briefing as ward
from app.services.patient_panorama_cache import PatientPanoramaCache, build_panorama_cache_key
from app.services.ward_round_briefing import ai_briefing as ai_briefing_mod
from app.services.ward_round_briefing.ai_briefing import (
    AI_BRIEFING_CACHE_VERSION,
    AI_BRIEFING_PROMPT_VERSION,
    AI_BRIEFING_SCHEMA_VERSION,
    SourceCatalogEntry,
    _SECTION_SAFETY_LIMIT,
    _match_legacy_bedside_questions,
    build_ai_briefing_prompt,
    build_ai_source_pack,
    extract_lab_trends,
    generate_ai_briefing,
    select_ai_thinking_mode,
    verify_ai_briefing,
)

CASE = ("ORG-AI", "P-ai", "V-ai")
NOW = datetime(2026, 4, 3, 8, 0, 0)


def _record(day: int, text: str, **extra):
    when = f"2026-04-0{day}T07:00:00"
    return {
        "document_id": f"doc-{day}",
        "record_content": text,
        "record_datetime": when,
        "submit_datetime": when,
        "update_time": when,
        "document_title": "主治医师查房记录",
        **extra,
    }


def _lab(day: int, value: str, **extra):
    when = f"2026-04-0{day}T06:00:00"
    return {
        "document_id": f"lab-{day}",
        "item_name": "血红蛋白",
        "item_code": "HGB",
        "unit": "g/L",
        "report_time": when,
        "result": value,
        "specimen": "全血",
        "abnormal_indicator": "L",
        "update_time": f"2026-04-0{day}T06:01:00",
        **extra,
    }


@pytest.fixture
def ai_case_rows(monkeypatch):
    data = {
        "inpat_registration": [{"admission_datetime": "2026-04-01T02:30:00", "name": "合成甲号"}],
        "senior_course_record": [_record(2, "重症医学科查房。明日复查血常规及肝功能。", dept_name="重症医学科")],
        "daily_course_record": [],
        "labtest_item_report": [
            _lab(2, "64", document_id="hb-0", test_id="T0"),
            _lab(3, "71", document_id="hb-1", test_id="T1"),
            _lab(2, "139", document_id="ast-0", item_name="天门冬氨酸氨基转移酶测定", item_code="AST", unit="U/L", specimen="血清", abnormal_indicator="H", test_id="T0"),
            _lab(3, "148", document_id="ast-1", item_name="天门冬氨酸氨基转移酶测定", item_code="AST", unit="U/L", specimen="血清", abnormal_indicator="H", test_id="T1"),
        ],
        "consultation_record": [
            _record(
                2,
                "血管外科会诊：评估出血风险高，暂禁抗凝，动态观察血红蛋白变化。",
                document_id="con-1",
                consultation_time="2026-04-02T20:00:00",
                submit_datetime="2026-04-02T20:05:00",
                update_time="2026-04-02T20:05:00",
                document_title="血管外科会诊",
            )
        ],
        "inpat_nondrug_order": [
            dict(
                order_id="ord-1",
                order_name="组织活检冰冻切片",
                order_status="新开",
                prescribed_datetime="2026-04-03T06:10:00",
                submit_datetime="2026-04-03T06:11:00",
                update_time="2026-04-03T06:11:00",
            )
        ],
    }
    monkeypatch.setattr(ward, "load_rows", lambda case: (data, []))
    return data


def _ctx(window: str = "round", target: str = ""):
    return ward.build_brief_context(CASE, window, target, now=NOW)


def test_source_pack_prioritizes_core_labs_above_secondary_overflow(ai_case_rows):
    """多检验重症场景（>32 项异常）：核心脏器指标（AST/ALB/HGB）必须优先进入输入包，不得被次级检验挤出。"""
    extra_secondary = [
        _lab(
            3,
            str(10 + i),
            document_id=f"sec-{i}",
            item_name=f"次级项目{i:02d}",
            item_code=f"SEC{i:02d}",
            unit="U/L",
            specimen="血清",
            abnormal_indicator="H",
            report_time="2026-04-03T07:30:00",
            update_time="2026-04-03T07:31:00",
            test_id="T2",
        )
        for i in range(36)
    ]
    ai_case_rows["labtest_item_report"].extend(extra_secondary)
    ai_case_rows["labtest_item_report"].append(
        _lab(
            3,
            "22.9",
            document_id="alb-1",
            item_name="白蛋白测定",
            item_code="ALB",
            unit="g/L",
            specimen="血清",
            abnormal_indicator="L",
            report_time="2026-04-03T05:00:00",
            update_time="2026-04-03T05:01:00",
            test_id="T0",
        )
    )
    pack, catalog = build_ai_source_pack(_ctx())
    lab_items = [item["item"] for item in pack["lab_changes_and_abnormals"]]
    assert len(lab_items) == 32
    assert "血红蛋白" in lab_items
    assert "天门冬氨酸氨基转移酶测定" in lab_items
    assert "白蛋白测定" in lab_items
    assert any(sid.startswith("N") for sid in catalog)
    assert any(sid.startswith("O") for sid in catalog)
    prompt = build_ai_briefing_prompt(pack)
    assert AI_BRIEFING_SCHEMA_VERSION in prompt


def test_verifier_drops_hallucinated_sources_downgrades_order_only_and_pins_criticals(ai_case_rows):
    """验真硬边界：剔除编造 source_id、纯医嘱计划强制降级、未引用危急事件强制置顶。"""
    ai_case_rows["crisis_value_record"] = [
        _record(
            3,
            "危急值：血清钾 6.8 mmol/L，已电话通知值班医师。",
            document_id="crit-k",
            record_datetime="2026-04-03T06:50:00",
            submit_datetime="2026-04-03T06:51:00",
            update_time="2026-04-03T06:51:00",
            document_title="危急值记录",
        )
    ]
    pack, catalog = build_ai_source_pack(_ctx())
    l_id = next(sid for sid in catalog if sid.startswith("L"))
    o_id = next(sid for sid in catalog if sid.startswith("O"))
    c_id = next(sid for sid in catalog if sid.startswith("C"))
    n_id = next(sid for sid in catalog if sid.startswith("N"))
    p_id = next(sid for sid in catalog if sid.startswith("P"))

    raw = {
        "clinical_changes": [
            {"summary": "有效变化：血红蛋白回升", "source_ids": [l_id, "L999"]},
            {"summary": "编造变化：无有效出处", "source_ids": ["NO_SUCH_ID"]},
        ],
        "plan_followup": [
            {"plan": "组织活检冰冻切片", "status": "已见落实线索", "detail": "已新开医嘱", "source_ids": [o_id]},
            {"plan": "复查血常规", "status": "已见落实线索", "detail": "已有最新结果", "source_ids": [p_id, l_id]},
        ],
        "unresolved_issues": [
            {"issue": "暂禁抗凝需结合出血征象复评", "source_ids": [n_id]},
        ],
        "round_focus": [
            # 故意漏掉危急值 c_id，验证程序强置顶
            {"title": "贫血与抗凝平衡", "reason": "会诊暂禁抗凝", "source_ids": [n_id, l_id]},
        ],
        "bedside_questions": [
            {"question": "检查有无牙龈或穿刺点渗血？", "target": "评估出血风险", "source_ids": [n_id]},
        ],
    }

    verified, stats = verify_ai_briefing(raw, catalog)
    assert stats["dropped_invalid_source"] == 1
    assert stats["order_status_downgraded"] == 1
    assert stats["pinned_critical_count"] == 1

    # 1) 编造 source_id 被过滤，无出处条目被丢弃，存活条目自动解析出真实可点击 sources
    assert len(verified["clinical_changes"]) == 1
    assert verified["clinical_changes"][0]["source_ids"] == [l_id]
    assert verified["clinical_changes"][0]["sources"][0]["document_id"]

    # 2) 纯医嘱计划强制降级，有检验佐证的计划保留“已见落实线索”
    by_plan = {item["plan"]: item for item in verified["plan_followup"]}
    assert by_plan["组织活检冰冻切片"]["status"] == "仅见开立医嘱，待核实执行"
    assert by_plan["复查血常规"]["status"] == "已见落实线索"

    # 3) 危急事件强制置顶于 round_focus 第 1 位
    assert verified["round_focus"][0]["pinned_critical"] is True
    assert verified["round_focus"][0]["source_ids"] == [c_id]
    assert verified["round_focus"][0]["sources"][0]["document_id"] == "crit-k"


@pytest.mark.asyncio
async def test_generate_ai_briefing_single_flight_cache_and_graceful_degradation(ai_case_rows, tmp_path):
    """单飞并发防重、命中缓存、force_refresh 强制重跑，以及未配置/异常时安全降级不写缓存。"""
    ctx = _ctx()
    cache = PatientPanoramaCache(cache_dir=tmp_path)

    # 1) 未配置模型 -> unavailable，不写缓存
    unavail = await generate_ai_briefing(ctx, cache, None)
    assert unavail["status"] == "unavailable" and not list(tmp_path.glob("*.json"))

    # 2) 非法 JSON -> failed，不写缓存
    async def broken(*args, **kwargs):
        return {"content": "not json at all"}

    failed = await generate_ai_briefing(ctx, cache, lambda: SimpleNamespace(generate=broken, model="stub-local"))
    assert failed["status"] == "failed" and not list(tmp_path.glob("*.json"))

    # 3) 正常单飞并发只调用 1 次，后续命中缓存，force_refresh 再调 1 次
    calls = 0

    async def ok_generate(prompt: str, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        payload = {
            "clinical_changes": [{"summary": "血红蛋白较前回升", "source_ids": ["L1"]}],
            "plan_followup": [],
            "unresolved_issues": [],
            "round_focus": [{"title": "出血与抗凝评估", "reason": "会诊暂禁抗凝", "source_ids": ["N1", "L1"]}],
            "bedside_questions": [{"question": "核查穿刺点及大便颜色有无出血征象？", "target": "核实出血风险", "source_ids": ["N1"]}],
        }
        return {"model": "intranet-qwen", "content": json.dumps(payload, ensure_ascii=False)}

    one, two = await asyncio.gather(
        generate_ai_briefing(ctx, cache, lambda: SimpleNamespace(generate=ok_generate, model="intranet-qwen")),
        generate_ai_briefing(ctx, cache, lambda: SimpleNamespace(generate=ok_generate, model="intranet-qwen")),
    )
    assert calls == 1
    assert one["status"] == two["status"] == "ready"
    assert one["round_focus"][0]["sources"]

    cached = await generate_ai_briefing(ctx, cache, lambda: pytest.fail("命中缓存不应再调用模型"))
    assert cached["status"] == "ready" and cached["cache_hit"] is True

    refreshed = await generate_ai_briefing(
        ctx,
        cache,
        lambda: SimpleNamespace(generate=ok_generate, model="intranet-qwen"),
        force_refresh=True,
    )
    assert calls == 2 and refreshed["status"] == "ready" and refreshed["cache_hit"] is False


@pytest.mark.asyncio
async def test_replay_mode_excludes_future_and_target_records_from_ai_pack(ai_case_rows, tmp_path):
    """回放模式下 AI 输入包严禁包含截点之后或目标查房本身。"""
    ai_case_rows["senior_course_record"].append(
        _record(3, "目标查房记录：患者今日拔管顺利。", document_id="target-doc")
    )
    ctx = _ctx(target="2026-04-03T07:00:00")
    pack, catalog = build_ai_source_pack(ctx)
    raw_pack = json.dumps(pack, ensure_ascii=False)
    assert "拔管顺利" not in raw_pack
    for entry in catalog.values():
        for src in entry.rendered_sources:
            assert src["time"] < "2026-04-03T07:00:00"
            assert src["document_id"] != "target-doc"


def test_auto_thinking_tiering_rules_and_readable_source_labels(ai_case_rows):
    """自动分级开关：重症/危急/多源>=25 自动深度思考，常规轻量病例走快速模式，来源附带简明标签。"""
    # 1) 重症专科 -> deep
    icu_ctx = _ctx()
    icu_pack, icu_cat = build_ai_source_pack(icu_ctx)
    en, budget, max_tok, mode, reason = select_ai_thinking_mode(icu_ctx, icu_pack, icu_cat, requested_mode="auto")
    assert (en, mode, reason) == (True, "deep", "重症专科")
    assert budget and max_tok >= 4000

    # 检查来源芯片可读标签与安全提示词边界
    lab_entry = next(e for e in icu_cat.values() if e.category == "lab")
    assert any(s.get("label", "").startswith("检验·") for s in lab_entry.rendered_sources)
    order_entry = next(e for e in icu_cat.values() if e.category == "order")
    assert order_entry.rendered_sources[0]["label"].startswith("医嘱·")
    prompt = build_ai_briefing_prompt(icu_pack)
    assert "严谨推断边界" in prompt and "追问安全边界" in prompt

    # 2) 非重症轻量病例 -> fast；手动模式可覆盖
    ai_case_rows["senior_course_record"] = [_record(2, "普通内科查房。明日复查血常规。", dept_name="普通内科")]
    routine_ctx = _ctx()
    routine_pack, routine_cat = build_ai_source_pack(routine_ctx)
    en, budget, _, mode, reason = select_ai_thinking_mode(routine_ctx, routine_pack, routine_cat, requested_mode="auto")
    assert (en, budget, mode, reason) == (False, None, "fast", "常规快速模式")
    en_d, budget_d, _, mode_d, reason_d = select_ai_thinking_mode(
        routine_ctx, routine_pack, routine_cat, requested_mode="deep"
    )
    assert (en_d, mode_d, reason_d) == (True, "deep", "手动深度分析") and budget_d is not None

    # 3) 常规病例出现危急事件 -> 自动升级 deep
    ai_case_rows["crisis_value_record"] = [
        _record(
            3,
            "危急值：血清钾 6.8 mmol/L。",
            document_id="crit-tier",
            record_datetime="2026-04-03T06:50:00",
            submit_datetime="2026-04-03T06:51:00",
            update_time="2026-04-03T06:51:00",
            document_title="危急值记录",
        )
    ]
    crit_ctx = _ctx()
    crit_pack, crit_cat = build_ai_source_pack(crit_ctx)
    en_c, _, _, mode_c, reason_c = select_ai_thinking_mode(crit_ctx, crit_pack, crit_cat, requested_mode="auto")
    assert (en_c, mode_c, reason_c) == (True, "deep", "含危急事件")

    # 4) 无危急的非重症病例，当入包材料 >= 25 条 -> 自动升级 deep
    ai_case_rows.pop("crisis_value_record")
    ai_case_rows["labtest_item_report"].extend(
        _lab(
            3,
            str(10 + i),
            document_id=f"many-{i}",
            item_name=f"异常检验{i:02d}",
            item_code=f"AB{i:02d}",
            unit="U/L",
            specimen="血清",
            abnormal_indicator="H",
            report_time="2026-04-03T07:10:00",
            update_time="2026-04-03T07:11:00",
            test_id="T9",
        )
        for i in range(25)
    )
    dense_ctx = _ctx()
    dense_pack, dense_cat = build_ai_source_pack(dense_ctx)
    assert len(dense_cat) >= 25
    en_m, _, _, mode_m, reason_m = select_ai_thinking_mode(dense_ctx, dense_pack, dense_cat, requested_mode="auto")
    assert (en_m, mode_m, reason_m) == (True, "deep", "多源复杂材料")


@pytest.mark.asyncio
async def test_deep_mode_failure_auto_falls_back_to_fast_without_polluting_deep_cache(ai_case_rows, tmp_path):
    """深度思考遇 JSON 异常时自动回退快速模式成功返回，且不将降级结果写入深度缓存。"""
    ctx = _ctx()
    cache = PatientPanoramaCache(cache_dir=tmp_path)
    calls: list[dict] = []
    good_payload = {
        "clinical_changes": [{"summary": "血红蛋白较前回升", "source_ids": ["L1"]}],
        "plan_followup": [],
        "unresolved_issues": [],
        "round_focus": [{"title": "出血与抗凝评估", "reason": "会诊暂禁抗凝", "source_ids": ["N1", "L1"]}],
        "bedside_questions": [{"question": "核查穿刺点及大便颜色有无出血征象？", "target": "核实出血风险", "source_ids": ["N1"]}],
    }

    async def flaky_deep(prompt: str, **kwargs):
        calls.append(kwargs)
        if kwargs.get("enable_thinking"):
            return {"model": "intranet-qwen", "content": "{invalid json"}
        return {"model": "intranet-qwen", "content": json.dumps(good_payload, ensure_ascii=False)}

    first = await generate_ai_briefing(
        ctx,
        cache,
        lambda: SimpleNamespace(
            generate=flaky_deep,
            model="intranet-qwen",
            supports_strict_json_schema=lambda: True,
        ),
    )
    assert first["status"] == "ready"
    assert first["thinking_mode"] == "fast"
    assert first["fallback_from_deep"] is True
    assert len(calls) == 2
    assert calls[0]["enable_thinking"] is True
    assert calls[0]["thinking_budget"] > 0
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert calls[1]["enable_thinking"] is False
    # 降级结果不写入 deep 缓存，后续深度正常恢复时可直接命中真实深度思考
    assert not list(tmp_path.glob("*.json"))

    async def healthy_deep(prompt: str, **kwargs):
        calls.append(kwargs)
        return {"model": "intranet-qwen", "content": json.dumps(good_payload, ensure_ascii=False)}

    second = await generate_ai_briefing(
        ctx,
        cache,
        lambda: SimpleNamespace(generate=healthy_deep, model="intranet-qwen"),
    )
    assert second["status"] == "ready"
    assert second["thinking_mode"] == "deep"
    assert second["fallback_from_deep"] is False
    assert second["cache_hit"] is False
    assert len(calls) == 3 and calls[2]["enable_thinking"] is True


def test_discharged_fallback_exact_timestamp_caps_strictly_and_excludes_post_discharge(ai_case_rows):
    """P1-2 修复：登记表缺出院时间但出院记录具备精确出院时间戳时，严格以该时间封顶，不得扩展至 23:59 纳入出院后资料。"""
    ai_case_rows["discharge_record"] = [
        {
            "document_id": "dis-1",
            "discharge_datetime": "2026-04-03T08:53:00",
            "discharge_date": "2026-04-03",
            "submit_datetime": "2026-04-03T09:00:00",
        }
    ]
    ai_case_rows["senior_course_record"].extend(
        [
            _record(
                3,
                "出院前查房：一般情况可，准备今日办理出院。",
                document_id="doc-pre-dis",
                record_datetime="2026-04-03T08:00:00",
                submit_datetime="2026-04-03T08:05:00",
                update_time="2026-04-03T08:05:00",
            ),
            _record(
                3,
                "出院后补记随访记录：不应纳入住院期查房窗。",
                document_id="doc-post-dis",
                record_datetime="2026-04-03T14:00:00",
                submit_datetime="2026-04-03T14:05:00",
                update_time="2026-04-03T14:05:00",
            ),
        ]
    )
    ai_case_rows["labtest_item_report"].append(
        _lab(
            3,
            "180",
            document_id="lab-post-dis",
            item_name="C反应蛋白",
            item_code="CRP",
            unit="mg/L",
            specimen="血清",
            abnormal_indicator="H",
            report_time="2026-04-03T14:00:00",
            update_time="2026-04-03T14:01:00",
            test_id="T-post",
        )
    )
    far_future_now = datetime(2026, 12, 16, 15, 0, 0)
    ctx = ward.build_brief_context(CASE, "round", "", now=far_future_now)
    assert ctx.mode == "discharged"
    assert ctx.day == 3
    assert ctx.end == datetime(2026, 4, 3, 8, 53, 0)
    assert "2026-04-03T08:00:00" in ctx.round_times
    assert "2026-04-03T14:00:00" not in ctx.round_times
    assert all(s.document_id != "lab-post-dis" for f in ctx.facts for s in f.sources)
    assert all("仅精确到日期" not in g for g in ctx.gaps)


def test_discharged_fallback_date_only_caps_day_end_and_marks_gap(ai_case_rows):
    """P1-2 修复：所有出院字段仅精确到日期时按当日结束封顶，显式标注回退语义，且排除次日记录。"""
    ai_case_rows["discharge_record"] = [
        {
            "document_id": "dis-date-only",
            "discharge_date": "2026-04-03",
        }
    ]
    ai_case_rows["labtest_item_report"].append(
        _lab(
            4,
            "210",
            document_id="lab-next-day",
            item_name="C反应蛋白",
            item_code="CRP",
            unit="mg/L",
            specimen="血清",
            abnormal_indicator="H",
            report_time="2026-04-04T08:00:00",
            update_time="2026-04-04T08:01:00",
            test_id="T-next",
        )
    )
    far_future_now = datetime(2026, 12, 16, 15, 0, 0)
    ctx = ward.build_brief_context(CASE, "round", "", now=far_future_now)
    assert ctx.mode == "discharged"
    assert ctx.day == 3
    assert ctx.end == datetime(2026, 4, 3, 23, 59, 59)
    assert any("出院时间仅精确到日期" in g for g in ctx.gaps)
    assert all(s.document_id != "lab-next-day" for f in ctx.facts for s in f.sources)


@pytest.mark.asyncio
async def test_pomr_clinical_problems_citations_snippet_and_lab_trends(ai_case_rows, tmp_path):
    """POMR 临床问题聚合、论文式 [1] 引用目录与原文摘录 snippet、确定性检验趋势表及危急置顶。"""
    ctx = _ctx()
    cache = PatientPanoramaCache(cache_dir=tmp_path)

    async def pomr_generate(prompt: str, **kwargs):
        payload = {
            "clinical_problems": [
                {
                    "title": "贫血与抗凝风险平衡",
                    "status": "持续",
                    "current_situation": "血红蛋白 71 g/L（前值 64），血管外科暂禁抗凝",
                    "change_summary": "Hb 较前 +7 g/L",
                    "bedside_check": "检查牙龈及穿刺点有无渗血，复核大便颜色",
                    "check_type": "查体",
                    "evidence_quote": "暂禁抗凝，动态观察血红蛋白变化",
                    "source_ids": ["N1", "L1"],
                }
            ],
            "clinical_changes": [{"summary": "血红蛋白较前小幅回升", "trend": "改善", "source_ids": ["L1"]}],
            "plan_followup": [
                {"plan": "组织活检冰冻切片", "status": "已见落实线索", "detail": "已新开医嘱", "source_ids": ["O1"]}
            ],
            "unresolved_issues": [],
        }
        return {"model": "intranet-qwen", "content": json.dumps(payload, ensure_ascii=False)}

    res = await generate_ai_briefing(
        ctx,
        cache,
        lambda: SimpleNamespace(generate=pomr_generate, model="intranet-qwen"),
    )
    assert res["status"] == "ready"
    assert res["generated_at"]
    assert res["requested_mode"] == "auto"
    assert len(res["clinical_problems"]) == 1
    prob = res["clinical_problems"][0]
    assert prob["status"] == "持续"
    assert prob["check_type"] == "查体"
    assert prob["citation_indices"]
    # 自动兼容投影 round_focus / bedside_questions
    assert res["round_focus"][0]["title"] == "贫血与抗凝风险平衡"
    assert res["bedside_questions"][0]["question"].startswith("检查牙龈")
    # 论文式 citations 含原文摘录 snippet
    assert res["citations"] and res["citations"][0]["index"] == 1
    assert any("暂禁抗凝" in c["snippet"] for c in res["citations"])
    # 确定性 lab_trends 包含前后可比血红蛋白 / AST
    assert any("血红蛋白" in row["name"] for row in res["lab_trends"])
    # 纯医嘱计划仍被程序强制降级
    assert res["plan_followup"][0]["status"] == "仅见开立医嘱，待核实执行"


def test_no_regex_text_rewriting_preserves_model_text_and_structured_lab_authority(ai_case_rows):
    """WARD-ROUND-FINAL-01 Issue 1：彻底取消正则语义改写；模型文本原样保留，结构化检验权威与 lab_trends 完好。"""
    deleted_symbols = (
        "_NUMERIC_PAIR_RE",
        "_CLAUSE_SPLIT_RE",
        "_DOUBLING_TOKEN_RE",
        "_ASCII_METRIC_RE",
        "_IGNORED_UNIT_TOKENS",
        "_METRIC_ALIASES",
        "_METRIC_FAMILY_EXPANSION",
        "_PREFIX_DELIMITERS",
        "_match_exact_alias_metric",
        "_extract_metrics_from_text",
        "_trailing_numeric_pair",
        "_trailing_claim_metric",
        "_expand_metric_targets",
        "_extract_attributed_pairs",
        "_objective_change_phrase",
        "_match_structured_for_single_metric",
        "_resolve_metric_pairs",
        "_guard_doubling_claim",
    )
    for sym in deleted_symbols:
        assert not hasattr(ai_briefing_mod, sym), f"{sym} should be deleted"
    assert not hasattr(ai_briefing_mod, "_SECTION_CAPS")

    ctx = _ctx()
    _, catalog = build_ai_source_pack(ctx)
    lab_entries = [e for e in catalog.values() if e.category == "lab"]
    assert lab_entries
    assert all(e.metric and e.display_name and e.current_num is not None for e in lab_entries)
    trends = extract_lab_trends(ctx)
    assert any(row["previous"] == "64" and row["current"] == "71" for row in trends)

    l_id = next(sid for sid in catalog if sid.startswith("L"))
    raw = {
        "clinical_problems": [
            {
                "title": "感染指标进展（CRP翻倍）",
                "status": "加重",
                "current_situation": "CRP 由 52.9 升至 91.6 mg/L，未达翻倍",
                "change_summary": "CRP 52.9→91.6 翻倍",
                "bedside_check": "核查体温与感染灶",
                "check_type": "查体",
                "source_ids": [l_id],
            },
            {
                "title": "转氨酶翻倍",
                "status": "加重",
                "current_situation": "ALT 40→95 U/L",
                "change_summary": "",
                "bedside_check": "复查肝功",
                "check_type": "核对",
                "source_ids": [l_id],
            },
        ],
        "clinical_changes": [
            {"summary": "CRP较前升高，未达翻倍", "trend": "加重", "source_ids": [l_id]},
        ],
        "round_focus": [
            {"title": "核查炎症指标（未翻倍）", "reason": "动态复查未见翻倍趋势", "source_ids": [l_id]},
        ],
    }
    verified, _ = verify_ai_briefing(raw, catalog)
    p0, p1 = verified["clinical_problems"]
    assert p0["title"] == "感染指标进展（CRP翻倍）"
    assert p0["current_situation"] == "CRP 由 52.9 升至 91.6 mg/L，未达翻倍"
    assert p0["change_summary"] == "CRP 52.9→91.6 翻倍"
    assert p1["title"] == "转氨酶翻倍"
    assert verified["clinical_changes"][0]["summary"] == "CRP较前升高，未达翻倍"
    assert verified["round_focus"][0]["title"] == "核查炎症指标（未翻倍）"
    assert verified["round_focus"][0]["reason"] == "动态复查未见翻倍趋势"
    assert "变化（数值待核对）" not in json.dumps(verified, ensure_ascii=False)


def test_same_report_same_time_different_lab_items_keep_distinct_citations_and_snippets(ai_case_rows):
    """P1-3 回归：同报告、同时间、不同检验项目必须分配独立引用编号与各自摘录，不得串用首个项目的 snippet。"""
    ai_case_rows["labtest_item_report"] = [
        _lab(
            3,
            "91.6",
            document_id="lab-shared-A",
            item_name="C反应蛋白",
            item_code="CRP",
            unit="mg/L",
            specimen="血清",
            abnormal_indicator="H",
            report_time="2026-04-03T06:00:00",
            update_time="2026-04-03T06:01:00",
            test_id="T-shared",
        ),
        _lab(
            3,
            "71",
            document_id="lab-shared-A",
            item_name="血红蛋白",
            item_code="HGB",
            unit="g/L",
            specimen="全血",
            abnormal_indicator="L",
            report_time="2026-04-03T06:00:00",
            update_time="2026-04-03T06:01:00",
            test_id="T-shared",
        ),
    ]
    _, catalog = build_ai_source_pack(_ctx())
    crp_sid = next(sid for sid, e in catalog.items() if e.category == "lab" and "C反应蛋白" in e.display_name)
    hgb_sid = next(sid for sid, e in catalog.items() if e.category == "lab" and "血红蛋白" in e.display_name)
    raw = {
        "clinical_problems": [
            {
                "title": "感染指标升高",
                "status": "加重",
                "current_situation": "CRP 91.6 mg/L",
                "bedside_check": "核查体温",
                "source_ids": [crp_sid],
            },
            {
                "title": "贫血待核实",
                "status": "持续",
                "current_situation": "血红蛋白 71 g/L",
                "bedside_check": "观察出血征象",
                "source_ids": [hgb_sid],
            },
            {
                "title": "合并评估",
                "status": "待核实",
                "current_situation": "同报告两项均异常",
                "bedside_check": "综合复核",
                "source_ids": [crp_sid, hgb_sid],
            },
        ],
    }
    verified, _ = verify_ai_briefing(raw, catalog)
    p_crp, p_hgb, p_both = verified["clinical_problems"]
    assert p_crp["citation_indices"] != p_hgb["citation_indices"]
    assert len(p_both["sources"]) == 2
    assert len(p_both["citation_indices"]) == 2

    cite_by_idx = {c["index"]: c for c in verified["citations"]}
    c_crp = cite_by_idx[p_crp["citation_indices"][0]]
    c_hgb = cite_by_idx[p_hgb["citation_indices"][0]]
    assert c_crp["source_id"] == crp_sid and "C反应蛋白" in c_crp["snippet"]
    assert c_hgb["source_id"] == hgb_sid and "血红蛋白" in c_hgb["snippet"]
    assert "血红蛋白" not in c_crp["snippet"] and "C反应蛋白" not in c_hgb["snippet"]


def test_legacy_round_focus_and_bedside_questions_never_pair_by_index(ai_case_rows):
    """P1-4 回归：旧版 round_focus 与 bedside_questions 顺序不一致或无法唯一关联时，严禁按数组下标错配。"""
    _, catalog = build_ai_source_pack(_ctx())
    lab_sids = [sid for sid, e in catalog.items() if e.category == "lab"]
    n_sid = next(sid for sid in catalog if sid.startswith("N"))
    o_sid = next(sid for sid in catalog if sid.startswith("O"))
    assert len(lab_sids) >= 2
    l_hb, l_ast = lab_sids[0], lab_sids[1]

    # 1) 顺序颠倒但各自唯一关联 source_ids -> 正确交叉配对而非按 idx 错配
    raw_reversed = {
        "round_focus": [
            {"title": "问题甲（肝酶）", "reason": "AST 升高", "source_ids": [l_ast]},
            {"title": "问题乙（贫血）", "reason": "HGB 偏低", "source_ids": [l_hb]},
        ],
        "bedside_questions": [
            {"question": "询问有无黑便与头晕？", "target": "排查贫血失血", "source_ids": [l_hb]},
            {"question": "核查肝毒性用药史？", "target": "排查肝酶升高", "source_ids": [l_ast]},
        ],
    }
    v_rev, _ = verify_ai_briefing(raw_reversed, catalog)
    by_title = {p["title"]: p for p in v_rev["clinical_problems"]}
    assert by_title["问题甲（肝酶）"]["bedside_check"] == "核查肝毒性用药史？"
    assert by_title["问题乙（贫血）"]["bedside_check"] == "询问有无黑便与头晕？"

    # 2) 无法可靠对应（跨来源或共享来源歧义）-> 不强行塞入问题卡，独立保留在 bedside_questions
    raw_unmatched = {
        "round_focus": [
            {"title": "问题甲", "reason": "依据会诊与肝酶", "source_ids": [n_sid, l_ast]},
            {"title": "问题乙", "reason": "依据会诊与贫血", "source_ids": [n_sid, l_hb]},
        ],
        "bedside_questions": [
            {"question": "共享会诊歧义追问？", "target": "会诊核对", "source_ids": [n_sid]},
            {"question": "独立医嘱追问？", "target": "核查冰冻切片安排", "source_ids": [o_sid]},
        ],
    }
    v_un, _ = verify_ai_briefing(raw_unmatched, catalog)
    assert all(p["bedside_check"] == "" for p in v_un["clinical_problems"])
    assert len(v_un["bedside_questions"]) == 2
    assert {q["question"] for q in v_un["bedside_questions"]} == {"共享会诊歧义追问？", "独立医嘱追问？"}


def test_verifier_never_rewrites_multi_metric_or_non_lab_claims_and_never_injects_lab_values():
    """WARD-ROUND-FINAL-01 回归：多指标与非检验表述均原样保留，绝不跨指标注入检验数值或改写语义。"""
    crp_195 = SourceCatalogEntry(
        "L_CRP",
        "lab",
        "C反应蛋白 195",
        ({"table": "labtest_item_report", "document_id": "lab-crp", "time": "2026-04-03 06:00", "role": "current"},),
        "C反应蛋白 195（前值 100）",
        metric="CRP",
        display_name="C反应蛋白",
        previous_num=100.0,
        current_num=195.0,
        previous_raw="100",
        current_raw="195",
    )
    alt_50 = SourceCatalogEntry(
        "L_ALT",
        "lab",
        "谷丙转氨酶 50",
        ({"table": "labtest_item_report", "document_id": "lab-alt", "time": "2026-04-03 06:00", "role": "current"},),
        "谷丙转氨酶 50（前值 20）",
        metric="ALT",
        display_name="谷丙转氨酶",
        previous_num=20.0,
        current_num=50.0,
        previous_raw="20",
        current_raw="50",
    )
    catalog = {"L_CRP": crp_195, "L_ALT": alt_50}
    claims = [
        ("CRP与ALT均翻倍", ["L_CRP", "L_ALT"]),
        ("CRP与尿量均翻倍", ["L_CRP"]),
        ("CRP翻倍且ALT翻倍", ["L_CRP", "L_ALT"]),
        ("尿量翻倍", ["L_CRP"]),
    ]
    raw = {
        "clinical_changes": [
            {"summary": claim, "trend": "加重", "source_ids": sids}
            for claim, sids in claims
        ]
    }
    verified, _ = verify_ai_briefing(raw, catalog)
    summaries = [item["summary"] for item in verified["clinical_changes"]]
    assert summaries == [claim for claim, _ in claims]
    for out in summaries:
        assert "变化（数值待核对）" not in out
        assert "100" not in out and "195" not in out and "20" not in out and "50" not in out


def test_legacy_bedside_question_target_source_conflict_never_falls_back_to_other_focus(ai_case_rows):
    """R2 P1-2 回归：追问 target 明确指向重点 A 但来源属于重点 B 时，必须独立展示，严禁回退错配给 B。"""
    focus_items = [
        {"title": "感染指标变化", "reason": "CRP 升高", "source_ids": ["S1"]},
        {"title": "贫血风险", "reason": "血红蛋白偏低", "source_ids": ["S2"]},
    ]
    # 1) 目标指向 A，来源却属于 B -> 冲突，严禁返回 {1: ...}
    conflict_q = [{"question": "核查体温与抗生素？", "target": "感染指标变化", "source_ids": ["S2"]}]
    assert _match_legacy_bedside_questions(focus_items, conflict_q) == {}

    # 2) 目标指向 A，来源属于 A -> 正常配入 A
    aligned_q = [{"question": "核查体温与抗生素？", "target": "感染指标变化", "source_ids": ["S1"]}]
    matched_aligned = _match_legacy_bedside_questions(focus_items, aligned_q)
    assert list(matched_aligned.keys()) == [0]

    # 3) 未指定匹配标题的目标，来源唯一属于 B -> 配入 B
    untargeted_q = [{"question": "观察有无黑便？", "target": "", "source_ids": ["S2"]}]
    matched_b = _match_legacy_bedside_questions(focus_items, untargeted_q)
    assert list(matched_b.keys()) == [1]

    # 4) 端到端 verify_ai_briefing：冲突追问不挂入任何问题卡，完整保留于 bedside_questions
    _, catalog = build_ai_source_pack(_ctx())
    lab_sids = [sid for sid, e in catalog.items() if e.category == "lab"]
    s1, s2 = lab_sids[0], lab_sids[1]
    raw_conflict = {
        "round_focus": [
            {"title": "重点A", "reason": "依据S1", "source_ids": [s1]},
            {"title": "重点B", "reason": "依据S2", "source_ids": [s2]},
        ],
        "bedside_questions": [
            {"question": "明确指向A但引用S2的冲突追问？", "target": "重点A", "source_ids": [s2]},
        ],
    }
    verified, _ = verify_ai_briefing(raw_conflict, catalog)
    assert all(p["bedside_check"] == "" for p in verified["clinical_problems"])
    assert len(verified["bedside_questions"]) == 1
    assert verified["bedside_questions"][0]["question"] == "明确指向A但引用S2的冲突追问？"


def test_recovered_lab_trend_guard_and_other_consumable_filter():
    """二轮质量修复回归：由异常恢复至正常范围的结构化检验不得误标[加重]；order_type=其他下的固定装置须归为耗材。"""
    from app.services.ward_round_briefing.model import classify_order_category

    assert classify_order_category("导管固定装置C1", "其他") == "consumable"
    assert classify_order_category("中心静脉置管术", "其他") == "clinical"

    rec_entry = SourceCatalogEntry(
        "L_LYM",
        "lab",
        "淋巴细胞百分数 20.4%",
        ({"table": "labtest_item_report", "document_id": "lab-1", "time": "2026-04-03 08:00", "role": "current"},),
        "淋巴细胞百分数 20.4%（前值 14.9%） · 参考范围 20-50",
        metric="淋巴细胞百分数",
        display_name="淋巴细胞百分数",
        previous_num=14.9,
        current_num=20.4,
        previous_raw="14.9",
        current_raw="20.4",
        is_recovered_from_abnormal=True,
    )
    abn_entry = SourceCatalogEntry(
        "L_CRP",
        "lab",
        "CRP 120 mg/L",
        ({"table": "labtest_item_report", "document_id": "lab-2", "time": "2026-04-03 08:00", "role": "current"},),
        "CRP 120 mg/L",
        metric="CRP",
        display_name="CRP",
        previous_num=40.0,
        current_num=120.0,
        previous_raw="40",
        current_raw="120",
        is_recovered_from_abnormal=False,
    )
    verified, _ = verify_ai_briefing(
        {
            "clinical_changes": [
                {"summary": "淋巴细胞百分数由 14.9% 升至 20.4%", "trend": "加重", "source_ids": ["L_LYM"]},
                {"summary": "CRP 升至 120 mg/L 伴血象变化", "trend": "加重", "source_ids": ["L_LYM", "L_CRP"]},
            ]
        },
        {"L_LYM": rec_entry, "L_CRP": abn_entry},
    )
    assert verified["clinical_changes"][0]["trend"] == "改善"
    assert verified["clinical_changes"][1]["trend"] == "加重"


@pytest.mark.parametrize(
    "code,name,unit,old,new,claim",
    [
        ("CRP", "C反应蛋白", "mg/L", "100", "195", "CRP翻倍"),
        ("CRP", "C反应蛋白", "mg/L", "100", "195", "尿量翻倍"),
        ("CRP", "C反应蛋白", "mg/L", "100", "195", "CRP升高，尿量翻倍"),
        ("CRP", "C反应蛋白", "mg/L", "100", "195", "CRP升高且尿量翻倍"),
        ("HBA1C", "糖化血红蛋白", "%", "6.3", "8.5", "血红蛋白翻倍"),
        ("PDW", "血小板分布宽度", "fL", "12", "14", "血小板翻倍"),
    ],
)
def test_end_to_end_doubling_guard_never_injects_cross_metric_or_substring_values(
    ai_case_rows, code, name, unit, old, new, claim
):
    """WARD-ROUND-FINAL-01 端到端永久回归：取消正则改写后文本原样保留、零跨指标数值注入，且结构化检验权威与 lab_trends 保持不变。"""
    ai_case_rows["labtest_item_report"] = [
        _lab(
            day,
            val,
            document_id=f"syn-{day}",
            test_id=f"T{day}",
            item_name=name,
            item_code=code,
            unit=unit,
            abnormal_indicator="H",
            specimen="血清" if code == "CRP" else "全血",
        )
        for day, val in ((2, old), (3, new))
    ]
    ctx = _ctx()
    _, catalog = build_ai_source_pack(ctx)
    labs = [(sid, entry) for sid, entry in catalog.items() if entry.category == "lab"]
    assert len(labs) == 1
    sid, src = labs[0]
    assert src.metric
    assert src.previous_num == float(old) and src.current_num == float(new)
    trends = extract_lab_trends(ctx)
    assert len(trends) == 1 and trends[0]["previous"] == old and trends[0]["current"] == new

    raw = {"clinical_problems": [{"title": "变化核对", "current_situation": claim, "source_ids": [sid]}]}
    verified, _ = verify_ai_briefing(raw, catalog)
    text = verified["clinical_problems"][0]["current_situation"]

    assert text == claim
    assert "变化（数值待核对）" not in text
    assert old not in text and new not in text


@pytest.mark.parametrize(
    "case_id,claim_text,lab_code,lab_name,lab_unit,old,new",
    [
        ("T22", "proBNP较前升高约21%，未达翻倍", "BNP", "N端脑钠肽前体", "pg/mL", "1000", "1210"),
        ("W18", "HGB升约16g/L（未翻倍），头昏、乏力、气促较前减轻", "HGB", "血红蛋白", "g/L", "64", "80"),
    ],
)
def test_t22_and_w18_negated_doubling_preserved_verbatim_with_note_and_lab_sources(
    ai_case_rows, case_id, claim_text, lab_code, lab_name, lab_unit, old, new
):
    """WARD-ROUND-FINAL-01 永久回归：T22/W18 含否定“未达翻倍/未翻倍”在同时关联 note 与 lab 来源时必须逐字原样保留。"""
    ai_case_rows["labtest_item_report"] = [
        _lab(
            day,
            val,
            document_id=f"{case_id.lower()}-lab-{day}",
            test_id=f"T{day}",
            item_name=lab_name,
            item_code=lab_code,
            unit=lab_unit,
            abnormal_indicator="H" if lab_code == "BNP" else "L",
            specimen="血清" if lab_code == "BNP" else "全血",
        )
        for day, val in ((2, old), (3, new))
    ]
    _, catalog = build_ai_source_pack(_ctx())
    n_id = next(sid for sid in catalog if sid.startswith("N"))
    l_id = next(sid for sid in catalog if sid.startswith("L"))

    raw = {
        "clinical_problems": [
            {
                "title": f"{case_id}核心问题",
                "status": "持续",
                "current_situation": claim_text,
                "change_summary": claim_text,
                "bedside_check": "床旁核对症状与检验复查",
                "check_type": "问诊",
                "source_ids": [n_id, l_id],
            }
        ],
        "clinical_changes": [
            {"summary": claim_text, "trend": "持续", "source_ids": [n_id, l_id]},
        ],
        "round_focus": [
            {"title": claim_text, "reason": claim_text, "source_ids": [n_id, l_id]},
        ],
    }
    verified, _ = verify_ai_briefing(raw, catalog)
    assert verified["clinical_problems"][0]["current_situation"] == claim_text
    assert verified["clinical_problems"][0]["change_summary"] == claim_text
    assert verified["clinical_changes"][0]["summary"] == claim_text
    assert verified["round_focus"][0]["title"] == claim_text
    assert verified["round_focus"][0]["reason"] == claim_text
    assert "变化（数值待核对）" not in json.dumps(verified, ensure_ascii=False)


def test_position_invariance_and_no_business_section_caps_truncation(ai_case_rows):
    """WARD-ROUND-FINAL-01 Issue 2：取消业务级 _SECTION_CAPS 截断，同一有效项位于第1位或第5位均保留，各板块超旧上限全部带引用保留。"""
    _, catalog = build_ai_source_pack(_ctx())
    l_id = next(sid for sid in catalog if sid.startswith("L"))
    n_id = next(sid for sid in catalog if sid.startswith("N"))
    p_id = next(sid for sid in catalog if sid.startswith("P"))
    o_id = next(sid for sid in catalog if sid.startswith("O"))

    target_change = {"summary": "关键变化：血小板由 50 降至 41×10^9/L", "trend": "加重", "source_ids": [l_id]}
    other_changes = [
        {"summary": f"常规变化项 #{idx}", "trend": "持续", "source_ids": [l_id]}
        for idx in range(1, 8)
    ]

    v_pos1, _ = verify_ai_briefing({"clinical_changes": [target_change, *other_changes]}, catalog)
    v_pos5, _ = verify_ai_briefing(
        {"clinical_changes": [*other_changes[:4], target_change, *other_changes[4:]]},
        catalog,
    )
    assert len(v_pos1["clinical_changes"]) == 8
    assert len(v_pos5["clinical_changes"]) == 8
    assert v_pos1["clinical_changes"][0]["summary"] == target_change["summary"]
    assert v_pos5["clinical_changes"][4]["summary"] == target_change["summary"]
    assert v_pos1["clinical_changes"][0]["citation_indices"]
    assert v_pos5["clinical_changes"][4]["citation_indices"]

    raw_full = {
        "clinical_problems": [
            {
                "title": f"临床问题 #{idx}",
                "status": "持续",
                "current_situation": f"问题现状 #{idx}",
                "change_summary": f"变化 #{idx}",
                "bedside_check": f"床旁核实动作 #{idx}",
                "check_type": "核对",
                "source_ids": [n_id, l_id],
            }
            for idx in range(1, 7)
        ],
        "clinical_changes": [target_change, *other_changes],
        "plan_followup": [
            {"plan": f"随访计划 #{idx}", "status": "部分进展", "detail": f"进展依据 #{idx}", "source_ids": [p_id, l_id]}
            for idx in range(1, 8)
        ],
        "unresolved_issues": [
            {"issue": f"待核实事项 #{idx}", "source_ids": [n_id if idx % 2 else o_id]}
            for idx in range(1, 7)
        ],
    }
    verified, stats = verify_ai_briefing(raw_full, catalog)
    assert len(verified["clinical_problems"]) == 6
    assert len(verified["clinical_changes"]) == 8
    assert len(verified["plan_followup"]) == 7
    assert len(verified["unresolved_issues"]) == 6
    # 兼容投影也不再按旧 [:3]/[:4] 截断
    assert len(verified["round_focus"]) == 6
    assert len(verified["bedside_questions"]) == 6
    assert stats["dropped_safety_limit"] == 0
    cite_indices = {c["index"] for c in verified["citations"]}
    for sec in ("clinical_problems", "clinical_changes", "plan_followup", "unresolved_issues", "round_focus", "bedside_questions"):
        for item in verified[sec]:
            assert item["citation_indices"]
            assert set(item["citation_indices"]) <= cite_indices


def test_critical_pinning_prepends_without_evicting_valid_problems_or_round_focus(ai_case_rows):
    """WARD-ROUND-FINAL-01 Issue 2：危急事件强置顶时必须前插，绝不挤出原有的 5+ 条有效临床问题或 round_focus。"""
    ai_case_rows["crisis_value_record"] = [
        _record(
            3,
            "危急值：血清钾 6.8 mmol/L，已电话通知值班医师。",
            document_id="crit-no-evict",
            record_datetime="2026-04-03T06:50:00",
            submit_datetime="2026-04-03T06:51:00",
            update_time="2026-04-03T06:51:00",
            document_title="危急值记录",
        )
    ]
    _, catalog = build_ai_source_pack(_ctx())
    c_id = next(sid for sid in catalog if sid.startswith("C"))
    n_id = next(sid for sid in catalog if sid.startswith("N"))
    l_id = next(sid for sid in catalog if sid.startswith("L"))

    raw = {
        "clinical_problems": [
            {
                "title": f"原有有效问题 #{idx}",
                "status": "持续",
                "current_situation": f"客观现状 #{idx}",
                "bedside_check": f"床旁核对 #{idx}",
                "source_ids": [n_id, l_id],
            }
            for idx in range(1, 7)
        ]
    }
    verified, stats = verify_ai_briefing(raw, catalog)
    assert stats["pinned_critical_count"] == 1
    assert stats["kept_items"] == 7
    assert len(verified["clinical_problems"]) == 7
    assert verified["clinical_problems"][0]["pinned_critical"] is True
    assert verified["clinical_problems"][0]["source_ids"] == [c_id]
    assert [p["title"] for p in verified["clinical_problems"][1:]] == [f"原有有效问题 #{idx}" for idx in range(1, 7)]

    assert len(verified["round_focus"]) == 7
    assert verified["round_focus"][0]["pinned_critical"] is True
    assert verified["round_focus"][0]["source_ids"] == [c_id]
    assert [f["title"] for f in verified["round_focus"][1:]] == [f"原有有效问题 #{idx}" for idx in range(1, 7)]


def test_invalid_sources_still_rejected_and_safety_limit_caps_at_50(ai_case_rows, caplog):
    """WARD-ROUND-FINAL-01 Issue 2：无效出处继续硬剔除，超过 50 条资源安全上限时截断并记录 dropped_safety_limit 与告警日志。"""
    _, catalog = build_ai_source_pack(_ctx())
    l_id = next(sid for sid in catalog if sid.startswith("L"))

    items = [{"summary": "编造出处前置项", "trend": "持续", "source_ids": ["NO_SUCH_ID"]}]
    items.extend(
        {"summary": f"有效变化 #{idx}", "trend": "持续", "source_ids": [l_id]}
        for idx in range(1, _SECTION_SAFETY_LIMIT + 4)
    )
    items.append({"summary": "编造出处尾项", "trend": "持续", "source_ids": ["BAD_ID_TAIL"]})

    with caplog.at_level("WARNING"):
        verified, stats = verify_ai_briefing({"clinical_changes": items}, catalog)

    assert _SECTION_SAFETY_LIMIT == 50
    assert len(verified["clinical_changes"]) == _SECTION_SAFETY_LIMIT
    assert stats["kept_items"] == _SECTION_SAFETY_LIMIT
    assert stats["dropped_invalid_source"] == 2
    assert stats["dropped_safety_limit"] == 3
    assert any("安全上限" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_cache_version_bump_invalidates_legacy_pre_fix_cache_entries(ai_case_rows, tmp_path):
    """SIMPLIFY-02-FINAL：递增 AI_BRIEFING_CACHE_VERSION 至 post-v5 隔离旧版及 post-v2/v3/v4 缓存，且不改动 API schema_version。"""
    assert AI_BRIEFING_CACHE_VERSION == "post-v5"
    ctx = _ctx()
    cache = PatientPanoramaCache(cache_dir=tmp_path)

    # 预埋不带缓存版本以及 post-v2 / post-v3 / post-v4 旧版缓存（当前 ai_case_rows 为重症专科 -> resolved_mode="deep"）
    for old_schema in (
        f"{AI_BRIEFING_SCHEMA_VERSION}|{AI_BRIEFING_PROMPT_VERSION}|deep",
        f"{AI_BRIEFING_SCHEMA_VERSION}|{AI_BRIEFING_PROMPT_VERSION}|post-v2|deep",
        f"{AI_BRIEFING_SCHEMA_VERSION}|{AI_BRIEFING_PROMPT_VERSION}|post-v3|deep",
        f"{AI_BRIEFING_SCHEMA_VERSION}|wr-ai-briefing-prompt-v4|post-v4|deep",
    ):
        old_key = build_panorama_cache_key(
            schema_version=old_schema,
            institute_id=ctx.case[0],
            patient_id=ctx.case[1],
            visit_id=ctx.case[2],
            content_hash=ctx.version,
        )
        stale_payload = {
            "status": "ready",
            "schema_version": AI_BRIEFING_SCHEMA_VERSION,
            "model": "stale-legacy-model",
            "source_count": 1,
            "clinical_problems": [],
            "clinical_changes": [{"summary": f"旧版缓存({old_schema})：未达变化（数值待核对）", "trend": "持续", "source_ids": ["L1"], "sources": []}],
            "plan_followup": [],
            "unresolved_issues": [],
            "round_focus": [],
            "bedside_questions": [],
            "citations": [],
            "lab_trends": [],
        }
        await cache.get_or_compute(old_key, lambda p=stale_payload: asyncio.sleep(0, result=p))

    calls = 0

    async def fresh_generate(prompt: str, **kwargs):
        nonlocal calls
        calls += 1
        payload = {
            "clinical_changes": [{"summary": "proBNP较前升高约21%，未达翻倍", "trend": "加重", "source_ids": ["L1"]}],
            "plan_followup": [],
            "unresolved_issues": [],
        }
        return {"model": "intranet-qwen", "content": json.dumps(payload, ensure_ascii=False)}

    first = await generate_ai_briefing(
        ctx,
        cache,
        lambda: SimpleNamespace(generate=fresh_generate, model="intranet-qwen"),
    )
    assert calls == 1
    assert first["status"] == "ready"
    assert first["cache_hit"] is False
    assert first["schema_version"] == AI_BRIEFING_SCHEMA_VERSION
    assert first["clinical_changes"][0]["summary"] == "proBNP较前升高约21%，未达翻倍"

    second = await generate_ai_briefing(
        ctx,
        cache,
        lambda: pytest.fail("命中新版 post-v4 缓存后不应再次调用模型"),
    )
    assert second["status"] == "ready"
    assert second["cache_hit"] is True
    assert second["clinical_changes"][0]["summary"] == "proBNP较前升高约21%，未达翻倍"


@pytest.mark.parametrize("cited", [False, True], ids=["uncited-control", "cited-sixth"])
def test_critical_event_visible_by_default_without_evicting_valid_rows(cited):
    """WARD-ROUND-FINAL-01-R2：已引用且排在第 6 位的危急事件稳定前置复用原卡，未引用危急事件继续补卡置顶，普通条目完整保序。"""
    ids = ["N1", "N2", "N3", "N4", "N5", "C1" if cited else "N6"]
    sources = {
        key: SourceCatalogEntry(
            key,
            "critical" if key == "C1" else "note",
            f"危急摘要-{key}" if key == "C1" else f"普通摘要-{key}",
            ({"table": "synthetic", "document_id": f"test-{key}", "title": key, "snippet": f"LINK-{key}"},),
        )
        for key in set(ids + ["C1"])
    }
    items = [
        {
            "title": f"标题-{key}" if key != "C1" else "危急血钾异常处置复核",
            "status": "危急" if key == "C1" else "持续",
            "current_situation": f"客观现状-{key}",
            "change_summary": "危急值新发" if key == "C1" else f"变化-{key}",
            "bedside_check": f"核对-{key}",
            "evidence_quote": f"原文-{key}",
            "source_ids": [key],
        }
        for key in ids
    ]
    result, stats = verify_ai_briefing({"clinical_problems": items}, sources)

    rows = result["clinical_problems"]
    focus_rows = result["round_focus"]
    order = [row["source_ids"][0] for row in rows]
    focus_order = [row["source_ids"][0] for row in focus_rows]

    assert order == focus_order
    assert order.count("C1") == 1
    assert [key for key in order if key != "C1"] == [key for key in ids if key != "C1"]
    assert order[0] == "C1"
    assert rows[0]["status"] == "危急"
    # 排序完成后再生成引用编号，首位危急项应对应 [1] 且 citations[0] 指向 C1
    assert rows[0]["citation_indices"] == [1]
    assert result["citations"][0]["source_id"] == "C1"
    assert result["citations"][0]["index"] == 1

    if cited:
        assert len(rows) == 6
        assert stats["pinned_critical_count"] == 0
        assert stats["kept_items"] == 6
        assert rows[0]["pinned_critical"] is False
        assert rows[0]["title"] == "危急血钾异常处置复核"
        assert rows[0]["current_situation"] == "客观现状-C1"
        assert rows[0]["change_summary"] == "危急值新发"
        assert rows[0]["bedside_check"] == "核对-C1"
        assert rows[0]["evidence_quote"] == "原文-C1"
        assert rows[0]["source_ids"] == ["C1"]
        assert rows[0]["sources"][0]["document_id"] == "test-C1"
    else:
        assert len(rows) == 7
        assert stats["pinned_critical_count"] == 1
        assert stats["kept_items"] == 7
        assert rows[0]["pinned_critical"] is True
        assert rows[0]["source_ids"] == ["C1"]


def test_multiple_critical_events_preserve_relative_order_and_mix_cited_with_uncited():
    """WARD-ROUND-FINAL-01-R2：多危急事件保持各自相对顺序，已引用危急优先复用原卡，未引用危急紧随其后补卡，普通问题零丢失。"""
    catalog = {
        key: SourceCatalogEntry(
            key,
            "critical" if key.startswith("C") else "note",
            f"摘要-{key}",
            ({"table": "synthetic", "document_id": f"doc-{key}", "title": key, "snippet": f"SNIP-{key}"},),
        )
        for key in ("N1", "N2", "C1", "N3", "N4", "C2", "C3")
    }
    raw = {
        "clinical_problems": [
            {"title": "普通1", "status": "持续", "current_situation": "s1", "source_ids": ["N1"]},
            {"title": "普通2", "status": "持续", "current_situation": "s2", "source_ids": ["N2"]},
            {"title": "危急A", "status": "危急", "current_situation": "sc1", "source_ids": ["C1"]},
            {"title": "普通3", "status": "持续", "current_situation": "s3", "source_ids": ["N3"]},
            {"title": "普通4", "status": "持续", "current_situation": "s4", "source_ids": ["N4"]},
            {"title": "危急B", "status": "危急", "current_situation": "sc2", "source_ids": ["N4", "C2"]},
        ]
    }
    verified, stats = verify_ai_briefing(raw, catalog)

    problems = verified["clinical_problems"]
    focus = verified["round_focus"]
    assert [p["source_ids"][-1] for p in problems] == ["C1", "C2", "C3", "N1", "N2", "N3", "N4"]
    assert [f["source_ids"][-1] for f in focus] == ["C1", "C2", "C3", "N1", "N2", "N3", "N4"]
    assert [p["title"] for p in problems[:2]] == ["危急A", "危急B"]
    assert problems[0]["pinned_critical"] is False
    assert problems[1]["pinned_critical"] is False
    assert problems[1]["source_ids"] == ["N4", "C2"]
    assert problems[2]["pinned_critical"] is True
    assert problems[2]["source_ids"] == ["C3"]
    assert stats["pinned_critical_count"] == 1
    assert stats["kept_items"] == 7
    # 引用编号随排序结果从首位危急项开始分配
    assert problems[0]["citation_indices"] == [1]
    assert verified["citations"][0]["source_id"] == "C1"


def test_ward_round_unified_clinical_lab_trends_three_layers_and_safety_guards(ai_case_rows):
    """WARD-ROUND-V15 阶段1：查房要点检验趋势统一接入 clinical_lab_trends，保护 L→正常、同名异单位/异标本不合并及不等号禁算差值。"""
    ai_case_rows["labtest_item_report"] = [
        # 1. HGB 由偏低恢复正常（L -> N）：不得标为加重
        dict(
            institute_id="H", patient_id="P", visit_id="V",
            document_id="lab-hgb-1", item_name="血红蛋白", item_code="HGB",
            result="90", unit="g/L", reference_range="115-150", abnormal_indicator="L",
            specimen="全血", report_datetime="2026-04-02T07:00:00",
        ),
        dict(
            institute_id="H", patient_id="P", visit_id="V",
            document_id="lab-hgb-2", item_name="血红蛋白", item_code="HGB",
            result="125", unit="g/L", reference_range="115-150", abnormal_indicator="N",
            specimen="全血", report_datetime="2026-04-03T06:00:00",
        ),
        # 2. 同名异单位（mg/L vs ug/L）：严禁合并，且产出 unmerged_notes
        dict(
            institute_id="H", patient_id="P", visit_id="V",
            document_id="lab-crp-1", item_name="C反应蛋白", item_code="CRP",
            result="12", unit="mg/L", reference_range="0-10", abnormal_indicator="H",
            specimen="血清", report_datetime="2026-04-02T07:00:00",
        ),
        dict(
            institute_id="H", patient_id="P", visit_id="V",
            document_id="lab-crp-2", item_name="C反应蛋白", item_code="CRP",
            result="18000", unit="ug/L", reference_range="0-10000", abnormal_indicator="H",
            specimen="血清", report_datetime="2026-04-03T06:00:00",
        ),
        # 3. 不等号结果（<0.01 -> 0.05）：严禁计算涨跌差值/倍数
        dict(
            institute_id="H", patient_id="P", visit_id="V",
            document_id="lab-pct-1", item_name="降钙素原", item_code="PCT",
            result="<0.01", unit="ng/mL", reference_range="<0.05", abnormal_indicator="N",
            specimen="血清", report_datetime="2026-04-02T07:00:00",
        ),
        dict(
            institute_id="H", patient_id="P", visit_id="V",
            document_id="lab-pct-2", item_name="降钙素原", item_code="PCT",
            result="0.08", unit="ng/mL", reference_range="<0.05", abnormal_indicator="H",
            specimen="血清", report_datetime="2026-04-03T06:00:00",
        ),
    ]
    ctx = _ctx()
    # BriefContext 上携带完整公共趋势结构
    assert ctx.lab_trends["total_count"] >= 3
    assert any("不同单位" in note for note in ctx.lab_trends["unmerged_notes"])

    trends = extract_lab_trends(ctx)
    hgb = next(row for row in trends if "血红蛋白" in row["name"])
    assert hgb["previous"] == "90" and hgb["current"] == "125"
    assert hgb["numeric_change"] and hgb["reference_shift"] and hgb["clinical_direction"]
    assert "正常" in hgb["clinical_direction"] or "改善" in hgb["clinical_direction"]
    assert "加重" not in hgb["clinical_direction"]

    # CRP 因单位不同被隔离为两个单点序列，不会合并进可比趋势表
    assert not any("C反应蛋白" in row["name"] or row.get("canonical_name") == "C反应蛋白" for row in trends)

    pct = next(row for row in trends if "降钙素原" in row["name"])
    assert pct["delta"] == ""
    assert any("不等号" in w for w in pct["warnings"])


def test_ward_round_seven_state_material_coverage_and_status_summary(ai_case_rows, monkeypatch):
    """WARD-ROUND-V15 阶段1：查房要点输出 7 态分来源覆盖（无送检线索病理不标 pending_report，读取受限标 query_failed）与轻量状态摘要。"""
    from app.services.ward_round_briefing import build_brief

    # 1) 默认场景：病理为空且无送检线索 -> unknown_coverage（绝非 pending_report）
    brief = build_brief(("H", "P", "V"), "round", now=datetime(2026, 4, 3, 8, 0))
    cov = brief["material_coverage"]
    by_key = {src["source_key"]: src for src in cov["sources"]}
    assert cov["refresh_mode"] == "cdm_reread"
    assert cov["his_live_sync"]["enabled"] is False
    assert by_key["course_records"]["status"] == "available"
    assert by_key["lab_reports"]["status"] == "available"
    assert by_key["pathology_reports"]["status"] == "unknown_coverage"
    assert brief["status_summary"]["mode"] == "live"
    assert "critical_count" in brief["status_summary"]

    # 2) 明确送检线索 -> pathology_reports 变为 pending_report
    ai_case_rows["daily_course_record"].append(
        dict(
            institute_id="H", patient_id="P", visit_id="V",
            document_id="doc-path-sample", document_title="日常病程记录",
            record_datetime="2026-04-03T06:30:00", submit_datetime="2026-04-03T06:31:00",
            record_content="今日行支气管镜下活检，切取病灶组织已送病理检查，待结果回报。",
        )
    )
    brief_pending = build_brief(("H", "P", "V"), "round", now=datetime(2026, 4, 3, 8, 0))
    by_key_pending = {src["source_key"]: src for src in brief_pending["material_coverage"]["sources"]}
    assert by_key_pending["pathology_reports"]["status"] == "pending_report"
    assert "送病理" in by_key_pending["pathology_reports"]["basis"]

    # 3) 结构化表读取状态直接消费（禁止反推中文提示文案）：覆盖 query_failed / unauthorized / not_integrated / empty_confirmed
    orig_load = __import__("app.services.ward_round_briefing", fromlist=["load_rows"]).load_rows

    def structured_status_load(case):
        rows, gaps = orig_load(case)
        rows = dict(rows)
        rows.pop("labtest_item_report", None)
        rows.pop("exam_item_report", None)
        rows.pop("nursing_record", None)
        rows.pop("crisis_value_record", None)
        rows.pop("rescue_record", None)
        rows["__table_statuses__"] = {
            "labtest_item_report": {"status": "query_failed", "reason": "query_error"},
            "exam_item_report": {"status": "unauthorized", "reason": "permission_denied"},
            "crisis_value_record": {"status": "not_integrated", "reason": "table_unavailable"},
            "rescue_record": {"status": "not_integrated", "reason": "table_unavailable"},
            "nursing_record": {"status": "not_integrated", "reason": "table_unavailable"},
        }
        rows["__source_statuses__"] = {
            "inpatient_orders": {"status": "empty_confirmed", "count": 0, "basis": "上游已证实无在院医嘱"},
        }
        return rows, gaps

    monkeypatch.setattr("app.services.ward_round_briefing.load_rows", structured_status_load)
    brief_failed = build_brief(("H", "P", "V"), "round", now=datetime(2026, 4, 3, 8, 0))
    by_key_failed = {src["source_key"]: src for src in brief_failed["material_coverage"]["sources"]}
    assert by_key_failed["lab_reports"]["status"] == "query_failed"
    assert by_key_failed["exam_reports"]["status"] == "unauthorized"
    assert by_key_failed["crisis_and_nursing"]["status"] == "not_integrated"
    assert by_key_failed["inpatient_orders"]["status"] == "empty_confirmed"
    assert "window_count" in by_key["lab_reports"] and "background_count" in by_key["lab_reports"]


def _codex_replay(rows_dict):
    rows_dict["senior_course_record"].append(_record(3, "今日查房。"))
    return ward.build_brief_context(CASE, "round", "2026-04-03T07:00:00", now=NOW)


def _cov_bucket(ctx, key: str):
    return next(x for x in ctx.material_coverage["sources"] if x["source_key"] == key)


def test_replay_late_submission(ai_case_rows):
    """Codex 独立反例：入院记录编写早于回放截点、提交晚于截点时，回放不得计为已获取。"""
    ai_case_rows["admission_record"] = [
        dict(record_datetime="2026-04-01T03:00:00", submit_datetime="2026-04-03T07:40:00"),
        dict(record_datetime="2026-04-01T03:00:00"),  # 回放无可靠可见时间亦不得计入
    ]
    r = _cov_bucket(_codex_replay(ai_case_rows), "admission_record")
    assert r["count"] == 0
    assert r["status"] == "unknown_coverage"


def test_replay_master_version(ai_case_rows):
    """Codex 独立反例：回放截点后检验申请标本修订不得回流，且与输入顺序无关。"""
    ai_case_rows["labtest_item_report"] = [_lab(3, "78", test_id="T1", specimen="")]
    ai_case_rows["labtest_master"] = [
        dict(test_id="T1", specimen_name=name, request_datetime="2026-04-03T05:00:00", update_time=stamp)
        for name, stamp in [("全血", "2026-04-03T05:01:00"), ("尿液", "2026-04-03T07:40:00")]
    ]
    result = _codex_replay(ai_case_rows).lab_trends["items"]
    ai_case_rows["labtest_master"].reverse()
    rev = _codex_replay(ai_case_rows).lab_trends["items"]
    assert result[0]["specimen"] == rev[0]["specimen"] == "全血"


def test_window_same_date(ai_case_rows):
    """Codex 独立反例：窗口起点 ISO(T) 与空格分隔检验时间按统一时间对象比较，不得漏检同日检验。"""
    ai_case_rows["labtest_item_report"] = [
        _lab(1, "87"),
        _lab(2, "93", report_time="2026-04-02T09:00:00", update_time="2026-04-02T09:01:00"),
    ] + [x for x in ai_case_rows["labtest_item_report"] if x["item_code"] == "AST"]
    ctx = ward.build_brief_context(CASE, "24", now=NOW)
    lines = extract_lab_trends(ctx)
    assert any("血红蛋白" in x["name"] for x in lines)


def test_comparison(ai_case_rows):
    """Codex 独立反例：90 -> 140 -> 125 较前变化与住院全程变化基准一致且明确区分。"""
    ai_case_rows["labtest_item_report"] = [
        _lab(i, n, reference_range="110-150", abnormal_indicator=a)
        for i, n, a in [(1, "90", "L"), (2, "140", "N"), (3, "125", "N")]
    ]
    row = extract_lab_trends(ward.build_brief_context(CASE, "round", now=NOW))[0]
    assert row["previous"] == "140"
    assert row["current"] == "125"
    assert row["delta"] == "-15"
    assert row["previous"] in row["numeric_change"]
    assert row["reference_shift"] == "正常 -> 正常"
    assert row["clinical_direction"] == "稳定"
    assert "90 -> 125" in row["course_numeric_change"]
    assert row["course_clinical_direction"] == "回升至正常"


def test_specimen_conflict(ai_case_rows):
    """Codex 独立反例：主从标本冲突不得并入单一标本趋势，也不得在多条冲突记录间计算百分比或恢复正常。"""
    ai_case_rows["labtest_item_report"] = [
        _lab(i, n, item_name="钾", item_code="K", specimen="血清", unit="mmol/L", reference_range="3.5-5.5", abnormal_indicator=a, test_id=k)
        for i, n, a, k in [(2, "3.1", "L", "T1"), (3, "4.8", "N", "T2")]
    ]
    ai_case_rows["labtest_master"] = [
        dict(test_id="T1", specimen_name="血清"),
        dict(test_id="T2", specimen_name="尿液"),
    ]
    ctx = ward.build_brief_context(CASE, "round", now=NOW)
    lines = extract_lab_trends(ctx)
    assert not any(x.get("delta") or "%" in x.get("numeric_change", "") for x in lines)


def test_excluded_result_not_restored(ai_case_rows):
    """Codex 独立反例：公共计算器排除 is_deleted=True 后，查房不得回退旧事实重新恢复 78。"""
    ai_case_rows["labtest_item_report"] = [_lab(2, "90"), _lab(3, "78", is_deleted=True)]
    ctx = ward.build_brief_context(CASE, "round", now=NOW)
    lines = extract_lab_trends(ctx)
    assert not any(x["current"] == "78" for x in lines)


def test_no_sample_or_unit(ai_case_rows):
    """Codex 独立反例：标本与单位均缺时 90 -> 78 不得计算百分比或加重。"""
    ai_case_rows["labtest_item_report"] = [
        _lab(2, "90", specimen="", unit=""),
        _lab(3, "78", specimen="", unit=""),
    ]
    ctx = ward.build_brief_context(CASE, "round", now=NOW)
    lines = extract_lab_trends(ctx)
    assert not any(x.get("delta") or "%" in x.get("numeric_change", "") for x in lines)
    assert all(x.get("clinical_direction") == "仅展示原值" for x in lines)


def test_control(ai_case_rows):
    """Codex 正对照：合法双指标趋势与 7 类来源覆盖保持正常。"""
    ctx = ward.build_brief_context(CASE, "round", now=NOW)
    assert len(extract_lab_trends(ctx)) == 2
    assert len(ctx.material_coverage["sources"]) == 7


def test_ward_round_diagnoses_respect_replay_cutoff_and_window_vs_background(ai_case_rows):
    """左侧诊断遵守历史回放时间截点（不提前透出出院诊断），且检验覆盖区分窗口新增与住院背景。"""
    ai_case_rows["diagnosis"] = [
        dict(
            diagnosis_type="入院诊断",
            diagnosis_name="社区获得性肺炎",
            main_diagnosis_flag="1",
            diagnosis_no="1",
            diagnosis_datetime="2026-04-01T03:00:00",
            submit_datetime="2026-04-01T03:10:00",
            update_time="2026-04-01T03:10:00",
        ),
        dict(
            diagnosis_type="出院诊断",
            diagnosis_name="重症肺炎伴呼衰",
            main_diagnosis_flag="1",
            diagnosis_no="1",
            diagnosis_datetime="2026-04-03T07:50:00",
            submit_datetime="2026-04-03T07:55:00",
            update_time="2026-04-03T07:55:00",
        ),
    ]
    live_ctx = ward.build_brief_context(CASE, "round", now=NOW)
    assert "社区获得性肺炎" in live_ctx.diagnoses["admission_dx"]
    assert "重症肺炎伴呼衰" in live_ctx.diagnoses["discharge_dx"]

    replay_ctx = _codex_replay(ai_case_rows)
    assert "社区获得性肺炎" in replay_ctx.diagnoses["admission_dx"]
    assert replay_ctx.diagnoses["discharge_dx"] == ""
    assert replay_ctx.diagnoses["discharge_dx_hidden_for_replay"] is True

    # 窗口新增 vs 背景区分：48h 前检验不标为 24h 窗口新增
    ai_case_rows["labtest_item_report"] = [_lab(1, "87")]
    ctx_24 = ward.build_brief_context(CASE, "24", now=NOW)
    lab_cov = _cov_bucket(ctx_24, "lab_reports")
    assert lab_cov["count"] == 1
    assert lab_cov["window_count"] == 0
    assert lab_cov["background_count"] == 1
    assert "窗口无新增" in lab_cov["basis"]
