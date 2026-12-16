"""查房前要点精简架构 v2（唯一零模型正式路径 · 版本 B）永久合成回归测试。

覆盖：
- 统一 Fact/FocusEntry 构造不变量与全成员时间校验；
- 血常规纵向切片（单项/可靠批次面板/不同批次保留不吞并/连续正常不入重点/旧异常后恢复/同刻冲突）；
- 单项级主副新旧配对（占 1 席、不重复面板、保留同批其他异常成员、否定/计划/他主体不配对）；
- 计划语义（definite/conditional/uncertain、今晨/今晚/明日/必要时、跨日同目标日合并）；
- 危急硬锁位与独立事件去重（5 条同正文不同时间独立危急锁前 3 席、remaining_critical_count=2、同文档同时间重复导入只计 1 次）；
- 版本号覆盖全部展示字段（含检验备注 `lab_remark`）；
- S25 备血血型/Rh 变体限额 <= 1 且保护实际输注；
- 架构边界：生产 `ward_round_briefing` 模块零 LLM / 缓存 / 出站脱敏依赖。
"""
from __future__ import annotations

import pathlib
from datetime import date, datetime, timedelta

import pytest

from app.services import ward_round_briefing as ward
from app.services.ward_round_briefing.focus import focus_from_context
from app.services.ward_round_briefing.model import (
    Fact,
    FocusEntry,
    SourceRef,
    classify_order_category,
    validate_source_times,
)
from app.services.ward_round_briefing.plans import plan_merge_key
from app.services.ward_round_briefing.ranker import filter_clinical_orders, rank_local_focus
from app.services.ward_round_briefing.render import render_brief

CASE = ("ORG-A", "P-v2", "V-v2")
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
def case_rows(monkeypatch):
    data = {
        "inpat_registration": [{"admission_datetime": "2026-04-01T02:30:00", "name": "合成甲号"}],
        "senior_course_record": [_record(2, "内科查房。明日复查血常规。", dept_name="呼吸内科")],
        "daily_course_record": [],
        "labtest_item_report": [
            _lab(2, "96", document_id="hb-0", test_id="T0"),
            _lab(3, "74", document_id="hb-1", test_id="T1"),
        ],
        "nursing_record": [
            _record(
                3,
                "患者气促，肌力4/5级，4/5入院，4月6号复查，血钾低于3.5mmol/L，复查4.28mmol/L。",
                document_id="nur-1",
                document_title="护理记录",
            )
        ],
    }
    monkeypatch.setattr(ward, "load_rows", lambda case: (data, []))
    return data


def _ctx(window: str = "round", target: str = "", *, now: datetime | None = None):
    return ward.build_brief_context(CASE, window, target, now=now or NOW)


def test_ward_round_package_has_zero_llm_or_outbound_dependencies():
    """确定性底板与本地排序模块保持 100% 零模型与零缓存依赖；仅独立的 ai_briefing.py 可调用院内大模型。"""
    pkg_dir = pathlib.Path(ward.__file__).resolve().parent
    forbidden_tokens = (
        "SichuanQCLLMClient",
        "qc_llm_client",
        "PatientPanoramaCache",
        "patient_panorama_cache",
        "llm_prompt_privacy",
        "privacy_request_scope",
        "wr-whitelist-v1",
        "enable_llm",
        "is_outbound_allowed",
    )
    for py_file in sorted(pkg_dir.glob("*.py")):
        if py_file.name == "ai_briefing.py":
            continue
        src_text = py_file.read_text(encoding="utf-8")
        for token in forbidden_tokens:
            assert token not in src_text, f"{py_file.name} 属于确定性底板，不应引入模型或缓存符号: {token}"


def test_construction_invariants_and_full_member_time_validation():
    """每个 Fact 必须有来源、每个 FocusEntry 必须有成员；时间校验覆盖全成员全来源。"""
    with pytest.raises(ValueError):
        Fact(fact_id="bad-1", kind="检验", event_time=NOW, sources=())
    with pytest.raises(ValueError):
        FocusEntry(entry_id="bad-e", entry_kind="single", title="", members=())

    core_src = SourceRef("labtest_item_report", "l1", "检验", NOW - timedelta(hours=2), NOW - timedelta(hours=2))
    future_prev = SourceRef(
        "labtest_item_report", "l2", "前值", NOW + timedelta(seconds=30), NOW + timedelta(seconds=30), role="previous"
    )

    core_fact = Fact(fact_id="f1", kind="检验", event_time=core_src.event_time, sources=(core_src,), metric="HGB")
    future_member_fact = Fact(fact_id="f3", kind="检验", event_time=core_src.event_time, sources=(core_src, future_prev))

    assert validate_source_times(core_fact, NOW, replay=True)
    assert not validate_source_times(future_member_fact, NOW, replay=False)
    assert not validate_source_times(
        FocusEntry("g2", "lab_panel", "血常规", (core_fact, future_member_fact)), NOW, replay=False
    )
    # 回放模式严格要求 < cutoff
    at_cutoff = SourceRef("labtest_item_report", "l3", "检验", NOW, NOW)
    assert not validate_source_times(Fact("f4", "检验", NOW, (at_cutoff,)), NOW, replay=True)


def test_cbc_vertical_slice_batches_recovery_unchanged_normal_and_conflict(case_rows):
    """血常规纵向切片：连续正常不入重点、旧异常后恢复入重点、不同批次不盲拼、同刻冲突不伪造前值。"""
    case_rows["nursing_record"] = []
    case_rows["senior_course_record"] = [_record(2, "内科查房。")]
    # 1) 连续相同正常 HGB（135 -> 135）不应占重点
    case_rows["labtest_item_report"] = [
        _lab(2, "135", document_id="hb-n0", abnormal_indicator="", test_id="B0"),
        _lab(3, "135", document_id="hb-n1", abnormal_indicator="", test_id="B1"),
    ]
    ctx_norm = _ctx()
    hb_norm = next(f for f in ctx_norm.facts if f.metric == "HGB")
    assert hb_norm.is_comparable and not hb_norm.has_change and not hb_norm.is_abnormal
    assert rank_local_focus(ctx_norm.facts, ctx_norm.tasks).total_eligible == 0

    # 2) 旧异常后恢复正常（88 L -> 125 正常）有明确变化，允许进入重点
    case_rows["labtest_item_report"] = [
        _lab(2, "88", document_id="hb-r0", abnormal_indicator="L", test_id="B0"),
        _lab(3, "125", document_id="hb-r1", abnormal_indicator="", test_id="B1"),
    ]
    ctx_rec = _ctx()
    hb_rec = next(f for f in ctx_rec.facts if f.metric == "HGB")
    assert hb_rec.is_recovered_from_abnormal
    assert rank_local_focus(ctx_rec.facts, ctx_rec.tasks).total_eligible == 1

    # 3) 同日不同可靠批次（test_id B1 vs B2）不盲拼成同一面板；同刻冲突保留冲突标记不造唯一前值
    case_rows["labtest_item_report"] = [
        _lab(3, "74", document_id="hb-b1", test_id="B1", report_time="2026-04-03T05:00:00", update_time="2026-04-03T05:01:00"),
        _lab(
            3,
            "62",
            document_id="plt-b2",
            item_name="血小板计数",
            item_code="PLT",
            unit="10^9/L",
            test_id="B2",
            report_time="2026-04-03T06:00:00",
            update_time="2026-04-03T06:01:00",
        ),
        _lab(3, "80", document_id="hb-c1", test_id="B3", report_time="2026-04-03T06:30:00", update_time="2026-04-03T06:31:00"),
        _lab(3, "84", document_id="hb-c2", test_id="B3", report_time="2026-04-03T06:30:00", update_time="2026-04-03T06:31:00"),
    ]
    ctx_conflict = _ctx()
    conflict_hbs = [f for f in ctx_conflict.facts if f.metric == "HGB" and not f.superseded]
    assert len(conflict_hbs) == 2 and all(f.same_time_conflict for f in conflict_hbs)


def test_paired_evidence_preserves_other_cbc_members_and_ignores_negated_or_plan_text(case_rows):
    """旧文书提及 HGB 时与较新 HGB 主副配对（1 席、不重复面板）；同批异常 PLT 不丢失；否定/计划/他主体不配对。"""
    case_rows["nursing_record"] = []
    case_rows["senior_course_record"] = [_record(1, "入院评估。")]
    case_rows["consultation_record"] = [
        _record(
            2,
            "会诊意见：血红蛋白较前下降，注意出血。",
            document_id="con-hb",
            consultation_time="2026-04-02T10:00:00",
            submit_datetime="2026-04-02T10:05:00",
            update_time="2026-04-02T10:05:00",
        ),
        _record(
            2,
            "家属有贫血史。未见血小板减少。明日复查白细胞计数。",
            document_id="con-skip",
            consultation_time="2026-04-02T11:00:00",
            submit_datetime="2026-04-02T11:05:00",
            update_time="2026-04-02T11:05:00",
        ),
    ]
    case_rows["labtest_item_report"] = [
        _lab(2, "76", document_id="hb-old", test_id="T0", report_time="2026-04-02T08:00:00", update_time="2026-04-02T08:05:00"),
        _lab(3, "94", document_id="hb-new", test_id="T1", report_time="2026-04-03T06:00:00", update_time="2026-04-03T06:05:00"),
        _lab(
            3,
            "58",
            document_id="plt-new",
            item_name="血小板计数",
            item_code="PLT",
            unit="10^9/L",
            test_id="T1",
            report_time="2026-04-03T06:00:00",
            update_time="2026-04-03T06:05:00",
        ),
    ]
    ctx = _ctx()
    ranking = rank_local_focus(ctx.facts, ctx.tasks)
    paired = [e for e in ranking.all_eligible if e.entry_kind == "paired_evidence"]
    assert len(paired) == 1
    assert paired[0].members[0].metric == "HGB"
    # 同批异常 PLT 仍保留为独立项，未被 HGB 配对吃掉；且 HGB 不再重复占第二席
    assert sum(1 for e in ranking.all_eligible if any(m.metric == "HGB" for m in e.members)) == 1
    assert any(any(m.metric == "PLT" for m in e.members) for e in ranking.all_eligible)


def test_plan_merge_semantics_preserve_date_time_of_day_and_condition():
    """同日今日/明日/今晨/今晚/必要时五种承诺不合并；跨日同一目标日安全合并；时间不明不跨日合并。"""
    d1 = date(2025, 1, 1)
    d2 = date(2025, 1, 2)
    keys_same_day = {
        plan_merge_key("今日复查血常规", d1),
        plan_merge_key("明日复查血常规", d1),
        plan_merge_key("今晨复查血常规", d1),
        plan_merge_key("今晚复查血常规", d1),
        plan_merge_key("必要时复查血常规", d1),
    }
    assert len(keys_same_day) == 5
    # 昨日的“明日”与今日的“今日”指向同一日历日 d2 且均为 definite，允许合并
    assert plan_merge_key("明日复查血常规", d1) == plan_merge_key("今日复查血常规", d2)
    # 时间不明不跨日合并
    assert plan_merge_key("复查血常规", d1) != plan_merge_key("复查血常规", d2)


def test_five_criticals_lock_top3_and_report_overflow(case_rows):
    """5 条危急事件 + 2 条普通问题：锁前 3 条危急、剩余 4 项（其中 2 项危急）、纯本地返回。"""
    case_rows["nursing_record"] = []
    case_rows["senior_course_record"] = [_record(2, "内科查房。")]
    case_rows["crisis_value_record"] = [
        _record(
            3,
            f"危急值告警项 {i}",
            document_id=f"cr-{i}",
            record_datetime=f"2026-04-03T0{i}:00:00",
            submit_datetime=f"2026-04-03T0{i}:05:00",
            update_time=f"2026-04-03T0{i}:05:00",
            document_title="危急值记录",
        )
        for i in range(1, 6)
    ]
    case_rows["labtest_item_report"] = [
        _lab(3, "74", document_id="hb-1", test_id="T1"),
        _lab(3, "5.8", document_id="k-1", item_name="血清钾", item_code="K", unit="mmol/L", abnormal_indicator="H", test_id="T2"),
    ]
    ctx = _ctx()
    res = focus_from_context(ctx)
    assert res["status"] == "ready"
    assert res["selection"] == "local"
    assert len(res["questions"]) == 3
    assert all(q["evidence"]["kind"] == "危急值" for q in res["questions"])
    assert res["total_eligible"] == 7
    assert res["remaining_count"] == 4
    assert res["remaining_critical_count"] == 2


def test_local_board_preserves_clinical_values_and_s25_order_classification(case_rows):
    """本地展示完整保留小数/肌力分级原文；S25 备血血型/Rh 变体限额 <= 1 且不误伤实际输注。"""
    rendered_board = render_brief(_ctx())
    assert any("4.28mmol/L" in f["text"] and "肌力4/5级" in f["text"] for f in rendered_board["facts"])

    assert classify_order_category("备AB型Rh阳性普通红细胞悬液 · 执行") == "blood_prep"
    assert classify_order_category("交叉合血") == "blood_prep"
    assert classify_order_category("输注AB型Rh阳性悬浮红细胞 2U · 执行") == "clinical"

    case_rows["inpat_nondrug_order"] = [
        dict(
            order_id="o1",
            order_name="交叉合血",
            order_status="执行",
            prescribed_datetime="2026-04-03T06:00:00",
            submit_datetime="2026-04-03T06:01:00",
            update_time="2026-04-03T06:01:00",
        ),
        dict(
            order_id="o2",
            order_name="备AB型Rh阳性普通红细胞悬液",
            order_status="执行",
            prescribed_datetime="2026-04-03T06:05:00",
            submit_datetime="2026-04-03T06:06:00",
            update_time="2026-04-03T06:06:00",
        ),
        dict(
            order_id="o3",
            order_name="输注AB型Rh阳性悬浮红细胞 2U",
            order_status="执行",
            prescribed_datetime="2026-04-03T06:10:00",
            submit_datetime="2026-04-03T06:11:00",
            update_time="2026-04-03T06:11:00",
        ),
    ]
    filtered = filter_clinical_orders(_ctx().facts)
    assert sum(1 for f in filtered if f.order_category == "blood_prep") == 1
    assert any("输注AB型Rh阳性悬浮红细胞" in f.display_name for f in filtered)


def test_m12_review_version_b_counterexamples_permanent_regression(case_rows):
    """固化 M1–M2 复审中属于版本 B 的全部独立反例（P0 危急去重、异批血常规、备注版本）。"""
    case_rows["senior_course_record"] = [_record(2, "内科查房。")]
    case_rows["nursing_record"] = []
    case_rows["labtest_item_report"] = []

    def _crisis(i: int, text: str, doc_id: str | None = None):
        dt = f"2026-04-03T0{i}:00:00"
        return _record(
            3,
            text,
            document_id=doc_id or f"cr-{i}",
            record_datetime=dt,
            submit_datetime=dt,
            update_time=dt,
            document_title="危急值记录",
        )

    # 1) P0：5 条相同正文、不同文档号与时间的独立危急事件必须保留 5 条（选 3 余 2）；重复导入同一事件不重复计
    case_rows["crisis_value_record"] = [_crisis(i, "危急值已通知值班医师。") for i in range(1, 6)]
    case_rows["crisis_value_record"].append(_crisis(1, "危急值已通知值班医师。", doc_id="cr-1"))
    c_crit = _ctx()
    r_crit = rank_local_focus(c_crit.facts, c_crit.tasks)
    assert (r_crit.total_eligible, len(r_crit.selected), r_crit.remaining_critical_count) == (5, 3, 2)

    # 2) P1：不同批次血常规（05:00 HGB 74 in B1 + 06:00 PLT 62 in B2）均有效未替代时全部保留
    case_rows["crisis_value_record"] = []
    case_rows["labtest_item_report"] = [
        _lab(3, "74", document_id="hb-b1", test_id="B1", report_time="2026-04-03T05:00:00", update_time="2026-04-03T05:01:00"),
        _lab(3, "62", document_id="pl-b2", test_id="B2", item_name="血小板计数", item_code="PLT", unit="10^9/L"),
    ]
    c_cbc = _ctx()
    r_cbc = rank_local_focus(c_cbc.facts, c_cbc.tasks)
    cbc_metrics = [[m.metric for m in e.members] for e in r_cbc.all_eligible]
    assert ["PLT"] in cbc_metrics and ["HGB"] in cbc_metrics

    # 3) P1：修改检验备注（lab_remark）后版本号必须随之变化
    case_rows["labtest_item_report"] = [_lab(3, "74", document_id="hb-r", test_id="B1", remark="溶血待复核")]
    v1 = _ctx().version
    b1 = render_brief(_ctx())
    case_rows["labtest_item_report"] = [_lab(3, "74", document_id="hb-r", test_id="B1", remark="已复测确认")]
    v2 = _ctx().version
    b2 = render_brief(_ctx())
    assert b1["facts"][0]["text"] != b2["facts"][0]["text"]
    assert v1 != v2


def test_liver_function_and_albumin_general_topic_and_canonical_metrics(case_rows):
    """通用肝功能与蛋白主题：规范识别 ALB/ALT/AST/TBIL/DBIL，排除前白蛋白/尿微量白蛋白/风险指数误匹配。"""
    from app.services.ward_round_briefing.model import canonical_lab_metric

    assert canonical_lab_metric("ALB", "*白蛋白测定") == "ALB"
    assert canonical_lab_metric("ALT", "*丙氨酸氨基转移酶测定") == "ALT"
    assert canonical_lab_metric("AST", "*天门冬氨酸氨基转移酶测定") == "AST"
    assert canonical_lab_metric("TBIL", "总胆红素测定") == "TBIL"
    assert canonical_lab_metric("DBIL", "直接胆红素") == "DBIL"
    # 严格排除近似词误归类
    assert canonical_lab_metric("ALB", "前白蛋白") != "ALB"
    assert canonical_lab_metric("ALB", "尿微量白蛋白") != "ALB"
    assert canonical_lab_metric("ALB", "白蛋白/球蛋白") != "ALB"
    assert canonical_lab_metric("FIB4", "肝纤维化风险指数") not in ("ALB", "ALT", "AST", "TBIL", "DBIL")

    case_rows["senior_course_record"] = [_record(2, "消化内科查房。关注肝酶及白蛋白变化。", dept_name="消化内科")]
    case_rows["nursing_record"] = []
    case_rows["labtest_item_report"] = [
        _lab(2, "34.2", document_id="alb-0", item_name="*白蛋白测定", item_code="ALB", unit="g/L", abnormal_indicator="L", test_id="L0"),
        _lab(3, "22.9", document_id="alb-1", item_name="*白蛋白测定", item_code="ALB", unit="g/L", abnormal_indicator="L", test_id="L1"),
        _lab(2, "65", document_id="alt-0", item_name="*丙氨酸氨基转移酶测定", item_code="ALT", unit="U/L", abnormal_indicator="H", test_id="L0"),
        _lab(3, "148", document_id="alt-1", item_name="*丙氨酸氨基转移酶测定", item_code="ALT", unit="U/L", abnormal_indicator="H", test_id="L1"),
        _lab(3, "2.1", document_id="fib-1", item_name="肝纤维化风险指数", item_code="FIB4", unit="", abnormal_indicator="", test_id="L1"),
    ]
    ctx = _ctx()
    alb = next(f for f in ctx.facts if f.metric == "ALB" and not f.superseded)
    alt = next(f for f in ctx.facts if f.metric == "ALT" and not f.superseded)
    fib = next(f for f in ctx.facts if "肝纤维化风险指数" in f.display_name)
    assert "肝功能与蛋白" in alb.topics and "肝功能与蛋白" in alt.topics
    assert "肝功能与蛋白" not in fib.topics

    rendered = render_brief(ctx)
    topics = {t["name"]: t for t in rendered["review"]["topics"]}
    assert "肝功能与蛋白" in topics and topics["肝功能与蛋白"]["state"] == "current"
    checks = {c["name"]: c["question"] for c in rendered["review"]["checks"]}
    assert "肝功能与蛋白" in checks and "有无复查" in checks["肝功能与蛋白"]

    res = focus_from_context(ctx)
    assert res["status"] == "ready" and res["selection"] == "local"
    texts = [q["evidence"]["text"] for q in res["questions"]]
    assert any("白蛋白" in t for t in texts) and any("丙氨酸氨基转移酶" in t for t in texts)


def test_liver_topic_specimen_isolation_and_structured_only_lab_matching(case_rows):
    """固化 c4a306c64 复审两项 P1：非血液标本隔离（正反时序均不挤掉血清白蛋白）+ 肝功能主题检验禁文本兜底。"""
    case_rows["nursing_record"] = []
    case_rows["senior_course_record"] = [_record(2, "查房记录，病情平稳。", dept_name="消化内科")]

    # 1) P1-2：非目标检验与非血液标本即使命中名称/编码关键词，均不得进入肝功能与蛋白主题卡或追问
    excluded_cases = [
        ("PA", "前白蛋白", "血清", "g/L"),
        ("MALB", "尿微量白蛋白", "尿液", "mg/L"),
        ("ALB", "白蛋白", "尿液", "mg/L"),
        ("MALB", "微量白蛋白", "尿液", "mg/L"),
        ("UACR", "尿白蛋白/肌酐比值", "尿液", ""),
        ("A/G", "白蛋白／球蛋白比值", "血清", ""),
        ("AST/ALT", "AST/ALT", "血清", ""),
        ("FIB4", "肝纤维化风险指数", "血清", ""),
        ("ALB", "U-ALB", "尿液", "mg/L"),
    ]
    for code, item, spec, unit in excluded_cases:
        case_rows["labtest_item_report"] = [
            _lab(3, "47", document_id=f"ex-{code}", item_name=item, item_code=code, specimen=spec, unit=unit, abnormal_indicator="H")
        ]
        ctx = _ctx()
        assert ctx.facts, f"原始检验事实应保留: {item}"
        assert ctx.facts[0].metric not in ("ALB", "ALT", "AST", "TBIL", "DBIL"), f"误归类规范码: {item} -> {ctx.facts[0].metric}"
        review = render_brief(ctx)["review"]
        assert not any(t["name"] == "肝功能与蛋白" for t in review["topics"]), f"误入肝功能主题卡: {item}"
        assert not any(c["name"] == "肝功能与蛋白" for c in review["checks"]), f"误生肝功能追问: {item}"

    # 2) P1-1：同项目名“白蛋白”、不同标本（血清 22 g/L vs 尿液 47 mg/L），正反时间顺序均保留原始尿液事实且绝不挤掉血清白蛋白
    for serum_time, urine_time in (
        ("2026-04-03T06:00:00", "2026-04-03T06:30:00"),
        ("2026-04-03T06:30:00", "2026-04-03T06:00:00"),
    ):
        case_rows["labtest_item_report"] = [
            _lab(
                3,
                "22",
                document_id="serum-alb",
                test_id="b1",
                item_name="白蛋白",
                item_code="ALB",
                specimen="血清",
                unit="g/L",
                abnormal_indicator="L",
                report_time=serum_time,
                update_time=serum_time,
            ),
            _lab(
                3,
                "47",
                document_id="urine-alb",
                test_id="b2",
                item_name="白蛋白",
                item_code="ALB",
                specimen="尿液",
                unit="mg/L",
                abnormal_indicator="H",
                report_time=urine_time,
                update_time=urine_time,
            ),
        ]
        ctx = _ctx()
        assert len(ctx.facts) == 2
        rendered = render_brief(ctx)
        assert any("47 mg/L" in f["text"] for f in rendered["facts"])
        card = next(t["evidence"]["text"] for t in rendered["review"]["topics"] if t["name"] == "肝功能与蛋白")
        assert "22 g/L" in card and "47" not in card
        check = next(c["question"] for c in rendered["review"]["checks"] if c["name"] == "肝功能与蛋白")
        assert "白蛋白" in check
