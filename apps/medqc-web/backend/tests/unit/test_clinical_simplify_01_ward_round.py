"""MEDQC-CLINICAL-GEN-SIMPLIFY-01 查房要点减法与职责纠偏永久回归测试。"""
from __future__ import annotations

from datetime import datetime

from app.services import ward_round_briefing as ward
from app.services.ward_round_briefing.ai_briefing import (
    build_ai_briefing_prompt,
    build_ai_source_pack,
)


def test_simplify01_a1_unlinked_exam_never_auto_matches_by_modality_or_site(monkeypatch):
    """A1 反例（Codex PR #250）：无可靠 order_id 时，胸部CT增强医嘱绝不与胸部CT平扫报告自动关联。"""
    start = datetime(2025, 8, 16, 8, 52)
    end = datetime(2025, 8, 17, 10, 9)
    a = datetime(2025, 8, 17, 8, 11)
    r = datetime(2025, 8, 17, 8, 51)
    data = dict(
        inpat_registration=[dict(admission_datetime=datetime(2025, 8, 6, 8, 23))],
        senior_course_record=[
            dict(
                document_id=str(i),
                document_title="上级医师查房记录",
                round_datetime=t,
                submit_datetime=t,
                update_time=t,
                record_content="复查胸部CT。",
            )
            for i, t in enumerate([start, end])
        ],
        inpat_nondrug_order=[
            dict(
                order_id="ct-enh-1",
                order_name="胸部CT增强",
                order_status="新开",
                prescribed_datetime=a,
                submit_datetime=a,
                update_time=a,
            )
        ],
        exam_item_report=[
            dict(
                order_id="",
                document_id="ex-plain-02",
                exam_item_name="胸部CT平扫",
                exam_conclusion="双侧胸腔积液。",
                report_time=r,
                update_time=r,
            )
        ],
    )
    monkeypatch.setattr(ward, "load_rows", lambda _case: (data, []))
    ctx = ward.build_brief_context(("ORG-B", "P-B", "V-B"), "round", end.isoformat(), now=end)
    pack, _ = build_ai_source_pack(ctx)
    order = next(o for o in pack["key_orders_not_yet_proven_executed"] if "CT" in o["name"])
    assert not order.get("matched_report_source_id")
    assert "已回报正式报告" not in str(order.get("report_status") or "")


def test_simplify01_a1_exact_order_id_still_matches_reliably(monkeypatch):
    """A1 正对照：当非药品医嘱与检查报告共享完全一致的 order_id 且时间合理时，准确建立关联。"""
    start = datetime(2025, 8, 16, 8, 52)
    end = datetime(2025, 8, 17, 10, 9)
    a = datetime(2025, 8, 17, 8, 11)
    r = datetime(2025, 8, 17, 8, 51)
    data = dict(
        inpat_registration=[dict(admission_datetime=datetime(2025, 8, 6, 8, 23))],
        senior_course_record=[
            dict(
                document_id=str(i),
                document_title="上级医师查房记录",
                round_datetime=t,
                submit_datetime=t,
                update_time=t,
                record_content="复查胸部CT。",
            )
            for i, t in enumerate([start, end])
        ],
        inpat_nondrug_order=[
            dict(
                order_id="ord-ct-100",
                order_name="胸部CT平扫",
                order_status="新开",
                prescribed_datetime=a,
                submit_datetime=a,
                update_time=a,
            )
        ],
        exam_item_report=[
            dict(
                order_id="ord-ct-100",
                document_id="ex-100",
                exam_item_name="胸部CT平扫",
                exam_conclusion="双侧胸腔积液较前吸收。",
                report_time=r,
                update_time=r,
            )
        ],
    )
    monkeypatch.setattr(ward, "load_rows", lambda _case: (data, []))
    ctx = ward.build_brief_context(("ORG-B", "P-B", "V-B"), "round", end.isoformat(), now=end)
    pack, _ = build_ai_source_pack(ctx)
    order = next(o for o in pack["key_orders_not_yet_proven_executed"] if "CT" in o["name"])
    assert order.get("matched_report_source_id") == "E1"


def test_simplify01_a2_prior_use_baseline_is_neutral_without_forced_renewal_conclusion(monkeypatch):
    """A2（Codex Standards #1）：重复用药只提供客观结构化历史，不再替 AI 强行定性为“本条属常规续配/续开，非首次启用”。"""
    t_adm = datetime(2026, 7, 1, 10, 0)
    t_prev = datetime(2026, 7, 10, 9, 0)
    t_end = datetime(2026, 7, 11, 9, 0)
    orders = [
        dict(
            order_id=f"ne-{d}",
            generic_name="重酒石酸去甲肾上腺素注射液",
            repeat_indicator="长期",
            order_status="执行",
            prescribed_datetime=datetime(2026, 7, d, 10, 0),
            submit_datetime=datetime(2026, 7, d, 10, 0),
            update_time=datetime(2026, 7, d, 10, 0),
        )
        for d in range(2, 11)
    ]
    orders.append(
        dict(
            order_id="ne-win",
            generic_name="重酒石酸去甲肾上腺素注射液",
            order_status="新开",
            prescribed_datetime=datetime(2026, 7, 10, 15, 0),
            submit_datetime=datetime(2026, 7, 10, 15, 0),
            update_time=datetime(2026, 7, 10, 15, 0),
        )
    )
    data = dict(
        inpat_registration=[dict(admission_datetime=t_adm)],
        senior_course_record=[
            dict(document_id="r1", document_title="查房记录", round_datetime=t_prev, submit_datetime=t_prev, update_time=t_prev, record_content="继续维持血压。"),
            dict(document_id="r2", document_title="查房记录", round_datetime=t_end, submit_datetime=t_end, update_time=t_end, record_content="今日查房。"),
        ],
        inpat_drug_order=orders,
    )
    monkeypatch.setattr(ward, "load_rows", lambda _case: (data, []))
    ctx = ward.build_brief_context(("ORG-A", "P-A", "V-A"), "round", t_end.isoformat(), now=t_end)
    pack, _ = build_ai_source_pack(ctx)
    ne_item = next(o for o in pack["key_orders_not_yet_proven_executed"] if "去甲肾上腺素" in o["name"])
    baseline = ne_item["prior_use_baseline"]
    assert baseline["prior_order_count"] == 8
    assert baseline["is_continuous_renewal"] is True
    assert "本条属常规续配/续开，非首次启用" not in baseline["note"]
    prompt = build_ai_briefing_prompt(pack)
    assert "或存在窗前同类用药记录，均属持续治疗常规续配/续开" not in prompt


def test_simplify01_a3_compound_holter_and_echo_plan_tracks_independently(monkeypatch):
    """A3（Case-C FIX02-C-01）：并列计划“完善动态心电图和心脏彩超”拆分为独立计划跟踪，避免已开 Holter 掩盖未开彩超。"""
    t_adm = datetime(2026, 9, 25, 10, 0)
    t_prev = datetime(2026, 9, 25, 12, 0)
    t_ord = datetime(2026, 9, 25, 14, 8)
    t_end = datetime(2026, 9, 26, 10, 0)
    data = dict(
        inpat_registration=[dict(admission_datetime=t_adm)],
        senior_course_record=[
            dict(
                document_id="r1",
                document_title="上级医师查房记录",
                round_datetime=t_prev,
                submit_datetime=t_prev,
                update_time=t_prev,
                record_content="诊疗计划：完善动态心电图和心脏彩超。",
            ),
            dict(
                document_id="r2",
                document_title="上级医师查房记录",
                round_datetime=t_end,
                submit_datetime=t_end,
                update_time=t_end,
                record_content="今日查房评估心律。",
            ),
        ],
        inpat_nondrug_order=[
            dict(
                order_id="holter-1",
                order_name="24小时动态心电图",
                order_status="新开",
                prescribed_datetime=t_ord,
                submit_datetime=t_ord,
                update_time=t_ord,
            )
        ],
    )
    monkeypatch.setattr(ward, "load_rows", lambda _case: (data, []))
    ctx = ward.build_brief_context(("ORG-C", "P-C", "V-C"), "round", t_end.isoformat(), now=t_end)
    holter_plan = next((t for t in ctx.tasks if "动态心电图" in t.local_text), None)
    echo_plan = next((t for t in ctx.tasks if "心脏彩超" in t.local_text), None)
    assert holter_plan is not None and echo_plan is not None
    assert "医嘱" in holter_plan.plan_state
    assert "暂未匹配到后续记录" in echo_plan.plan_state
