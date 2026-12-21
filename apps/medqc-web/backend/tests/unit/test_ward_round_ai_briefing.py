"""AI 查房前要点（院内私有模型目标层）确定性打包、程序验真、缓存与降级单元测试。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services import ward_round_briefing as ward
from app.services.patient_panorama_cache import PatientPanoramaCache
from app.services.ward_round_briefing.ai_briefing import (
    AI_BRIEFING_SCHEMA_VERSION,
    SourceCatalogEntry,
    _guard_doubling_claim,
    _match_legacy_bedside_questions,
    build_ai_briefing_prompt,
    build_ai_source_pack,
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


def test_guard_doubling_claim_strict_boundaries_multi_metric_and_structured_labs(ai_case_rows):
    """P1-1 数值翻倍护栏全边界：1.9-2.0、下降、持平、微小上升、多指标混写与结构化检验优先校验。"""
    # 1) 独立调用全边界矩阵
    out_52 = _guard_doubling_claim("CRP翻倍", "52.9 → 91.6")
    assert "翻倍" not in out_52 and "显著升高" not in out_52 and "52.9" in out_52 and "91.6" in out_52

    out_195 = _guard_doubling_claim("CRP翻倍", "100 → 195")
    assert "翻倍" not in out_195 and "显著升高" not in out_195 and "100" in out_195 and "195" in out_195

    out_drop = _guard_doubling_claim("CRP翻倍", "100 → 80")
    assert "翻倍" not in out_drop and "降至" in out_drop and "80" in out_drop

    out_flat = _guard_doubling_claim("CRP翻倍", "100 → 100")
    assert "翻倍" not in out_flat and "持平" in out_flat

    out_tiny = _guard_doubling_claim("CRP翻倍", "100 → 101")
    assert "翻倍" not in out_tiny and "显著升高" not in out_tiny and "101" in out_tiny

    # 2) 多指标混写：CRP 真翻倍（2.0x）不受 ALT 20→25 干扰
    out_multi = _guard_doubling_claim("CRP翻倍", "CRP 100→200，ALT 20→25")
    assert out_multi == "CRP翻倍"

    # 3) 仅存在其他指标数值时，不得借用 ALT 数值改写 CRP，也不得保留无依据“翻倍”或写“显著升高”
    out_unmatched = _guard_doubling_claim("CRP翻倍", "ALT 20→25")
    assert "翻倍" not in out_unmatched and "显著升高" not in out_unmatched and "25" not in out_unmatched

    # 4) 优先使用结构化检验数据校验对应指标
    crp_sub = SourceCatalogEntry(
        "L_CRP", "lab", "C反应蛋白 91.6", (), "", metric="CRP", display_name="C反应蛋白",
        previous_num=52.9, current_num=91.6, previous_raw="52.9", current_raw="91.6",
    )
    alt_double = SourceCatalogEntry(
        "L_ALT", "lab", "ALT 50", (), "", metric="ALT", display_name="谷丙转氨酶",
        previous_num=20.0, current_num=50.0, previous_raw="20", current_raw="50",
    )
    out_struct = _guard_doubling_claim("CRP翻倍", "ALT 20→50", source_entries=[crp_sub, alt_double])
    assert "翻倍" not in out_struct and "52.9" in out_struct and "91.6" in out_struct

    crp_exact_double = SourceCatalogEntry(
        "L_CRP2", "lab", "C反应蛋白 200", (), "", metric="CRP", display_name="C反应蛋白",
        previous_num=100.0, current_num=200.0, previous_raw="100", current_raw="200",
    )
    assert _guard_doubling_claim("CRP翻倍", "ALT 20→25", source_entries=[crp_exact_double]) == "CRP翻倍"

    # 5) 端到端 verify_ai_briefing 校验
    _, catalog = build_ai_source_pack(_ctx())
    l_id = next(sid for sid in catalog if sid.startswith("L"))
    raw = {
        "clinical_problems": [
            {
                "title": "感染指标进展（CRP翻倍）",
                "status": "加重",
                "current_situation": "CRP 由 52.9 升至 91.6 mg/L",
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
    }
    verified, _ = verify_ai_briefing(raw, catalog)
    p0, p1 = verified["clinical_problems"]
    assert "翻倍" not in p0["title"] and "显著升高" not in p0["title"] and "52.9" in p0["title"] and "91.6" in p0["title"]
    assert "翻倍" not in p0["change_summary"]
    assert "翻倍" in p1["title"]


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


def test_guard_doubling_claim_blocks_same_clause_multi_metric_and_unknown_metric_bleed():
    """R2 P1-1 回归：同分句多指标（均翻倍/且翻倍）逐项核验，未知指标严禁借用单条结构化检验数值。"""
    crp_195 = SourceCatalogEntry(
        "L_CRP", "lab", "C反应蛋白 195", (), "", metric="CRP", display_name="C反应蛋白",
        previous_num=100.0, current_num=195.0, previous_raw="100", current_raw="195",
    )
    alt_50 = SourceCatalogEntry(
        "L_ALT", "lab", "谷丙转氨酶 50", (), "", metric="ALT", display_name="谷丙转氨酶",
        previous_num=20.0, current_num=50.0, previous_raw="20", current_raw="50",
    )
    crp_220 = SourceCatalogEntry(
        "L_CRP2", "lab", "C反应蛋白 220", (), "", metric="CRP", display_name="C反应蛋白",
        previous_num=100.0, current_num=220.0, previous_raw="100", current_raw="220",
    )

    # 1) 同分句「均翻倍」必须全部指标均 >=2.0 才保留，否则降级待核对，不得跨指标注入单条数值
    out_both_fail = _guard_doubling_claim("CRP与ALT均翻倍", source_entries=[crp_195, alt_50])
    assert "翻倍" not in out_both_fail and "195" not in out_both_fail and "50" not in out_both_fail
    assert "变化（数值待核对）" in out_both_fail

    assert _guard_doubling_claim("CRP与ALT均翻倍", source_entries=[crp_220, alt_50]) == "CRP与ALT均翻倍"

    # 含未知指标的“均翻倍”也不得放行
    out_plural_unknown = _guard_doubling_claim("CRP与尿量均翻倍", source_entries=[crp_220])
    assert "翻倍" not in out_plural_unknown and "变化（数值待核对）" in out_plural_unknown

    # 2) 同分句「CRP翻倍且ALT翻倍」分别核验各自陈述
    out_conj = _guard_doubling_claim("CRP翻倍且ALT翻倍", source_entries=[crp_195, alt_50])
    assert out_conj == "CRP由100升至195且ALT翻倍"

    # 3) 仅存在单条 CRP 结构化数据时，“尿量翻倍”严禁借用 CRP 数值
    out_urine = _guard_doubling_claim("尿量翻倍", source_entries=[crp_195])
    assert out_urine == "尿量变化（数值待核对）"
    assert "100" not in out_urine and "195" not in out_urine

    # 4) 多指标陈述不得被单条无标签文本数值放行
    out_unlabeled_multi = _guard_doubling_claim("CRP与ALT均翻倍", "100→200")
    assert "翻倍" not in out_unlabeled_multi and "变化（数值待核对）" in out_unlabeled_multi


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
    "code,name,unit,old,new,claim,expect_numeric_rewrite",
    [
        ("CRP", "C反应蛋白", "mg/L", "100", "195", "CRP翻倍", True),
        ("CRP", "C反应蛋白", "mg/L", "100", "195", "尿量翻倍", False),
        ("CRP", "C反应蛋白", "mg/L", "100", "195", "CRP升高，尿量翻倍", False),
        ("CRP", "C反应蛋白", "mg/L", "100", "195", "CRP升高且尿量翻倍", False),
        ("HBA1C", "糖化血红蛋白", "%", "6.3", "8.5", "血红蛋白翻倍", False),
        ("PDW", "血小板分布宽度", "fL", "12", "14", "血小板翻倍", False),
    ],
)
def test_end_to_end_doubling_guard_never_injects_cross_metric_or_substring_values(
    ai_case_rows, code, name, unit, old, new, claim, expect_numeric_rewrite
):
    """WARD-ROUND-NUMERIC-FIX-01 端到端永久回归（build_brief_context -> build_ai_source_pack -> verify_ai_briefing）。"""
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
    _, catalog = build_ai_source_pack(_ctx())
    labs = [(sid, entry) for sid, entry in catalog.items() if entry.category == "lab"]
    assert len(labs) == 1
    sid, src = labs[0]
    assert src.previous_num == float(old) and src.current_num == float(new)

    raw = {"clinical_problems": [{"title": "变化核对", "current_situation": claim, "source_ids": [sid]}]}
    verified, _ = verify_ai_briefing(raw, catalog)
    text = verified["clinical_problems"][0]["current_situation"]

    assert "翻倍" not in text
    if expect_numeric_rewrite:
        assert old in text and new in text
    else:
        assert old not in text and new not in text
        assert "变化（数值待核对）" in text
