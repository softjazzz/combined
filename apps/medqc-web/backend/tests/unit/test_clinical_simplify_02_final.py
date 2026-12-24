"""MEDQC-CLINICAL-GEN-SIMPLIFY-02-FINAL 永久回归测试（5 项 Codex 独立反例正反对照 + E2 来源覆盖分离 + E3 缓存版本失效）。"""
from __future__ import annotations

import asyncio
from datetime import datetime
import json

from app.services import ward_round_briefing as ward
from app.services.discharge_record_gen import draft as dis_draft
from app.services.mdt_material import clues as mdt_clues
from app.services.mdt_material import draft as mdt_draft
from app.services.mdt_material import export as mdt_export
from app.services.mdt_material import pipeline as mdt_pipeline
from app.services.mdt_material import rules as mdt_rules
from app.services.mdt_material import sources as mdt_sources
from app.services.mdt_material.structured_projection import (
    build_raw_consultations,
    extract_consultation_department,
)
from app.services.patient_panorama_cache import PatientPanoramaCache, build_panorama_cache_key
from app.services.ward_round_briefing.ai_briefing import (
    AI_BRIEFING_CACHE_VERSION,
    AI_BRIEFING_PROMPT_VERSION,
    AI_BRIEFING_SCHEMA_VERSION,
    build_ai_source_pack,
    generate_ai_briefing,
)
from tests.unit import test_clinical_fix_01_discharge as base_dis
from tests.unit import test_clinical_fix_01_mdt as base_mdt


# ============================================================================
# A1：单条既往医嘱绝不误判为连续续开；仅结构化未停用长期医嘱可标持续续开
# ============================================================================


def test_simplify02_a1_single_prior_order_never_marked_continuous_or_multiple(monkeypatch):
    """Codex 反例 test_single_prior_order + 客观历史完整保留。"""
    t_adm = datetime(2026, 7, 1, 10, 0)
    t_prev = datetime(2026, 7, 10, 9, 0)
    t_end = datetime(2026, 7, 11, 9, 0)
    orders = [
        dict(
            order_id="ne-9",
            generic_name="重酒石酸去甲肾上腺素注射液",
            order_status="执行",
            prescribed_datetime=datetime(2026, 7, 9, 10, 0),
            submit_datetime=datetime(2026, 7, 9, 10, 0),
            update_time=datetime(2026, 7, 9, 10, 0),
        ),
        dict(
            order_id="ne-win",
            generic_name="重酒石酸去甲肾上腺素注射液",
            order_status="新开",
            prescribed_datetime=datetime(2026, 7, 10, 15, 0),
            submit_datetime=datetime(2026, 7, 10, 15, 0),
            update_time=datetime(2026, 7, 10, 15, 0),
        ),
    ]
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
    assert baseline["prior_order_count"] == 1
    assert baseline["prior_active_days"] == 1
    assert baseline["is_continuous_renewal"] is False
    assert "多次" not in baseline["note"]
    assert baseline["prior_order_statuses"] == ["执行"]
    assert baseline["prior_executed_count"] == 1
    assert baseline["current_order_time"] == "07-10 15:00"
    assert baseline["order_status"] == "新开"


def test_simplify02_a1_explicit_active_long_term_order_positive_and_stopped_negative(monkeypatch):
    """A1 正反对照：结构化未停用长期医嘱记为持续，已停用长期医嘱不标持续。"""
    t_adm = datetime(2026, 7, 1, 10, 0)
    t_prev = datetime(2026, 7, 10, 9, 0)
    t_end = datetime(2026, 7, 11, 9, 0)
    orders = [
        dict(
            order_id="lt-active",
            generic_name="重酒石酸去甲肾上腺素注射液",
            repeat_indicator="长期",
            order_status="执行",
            prescribed_datetime=datetime(2026, 7, 8, 10, 0),
            submit_datetime=datetime(2026, 7, 8, 10, 0),
            update_time=datetime(2026, 7, 8, 10, 0),
        ),
        dict(
            order_id="lt-active-win",
            generic_name="重酒石酸去甲肾上腺素注射液",
            repeat_indicator="长期",
            order_status="新开",
            prescribed_datetime=datetime(2026, 7, 10, 15, 0),
            submit_datetime=datetime(2026, 7, 10, 15, 0),
            update_time=datetime(2026, 7, 10, 15, 0),
        ),
        dict(
            order_id="lt-stopped",
            generic_name="盐酸多巴胺注射液",
            repeat_indicator="长期",
            order_status="已停",
            prescribed_datetime=datetime(2026, 7, 8, 10, 0),
            stop_datetime=datetime(2026, 7, 9, 10, 0),
            submit_datetime=datetime(2026, 7, 8, 10, 0),
            update_time=datetime(2026, 7, 9, 10, 0),
        ),
        dict(
            order_id="lt-stopped-win",
            generic_name="盐酸多巴胺注射液",
            repeat_indicator="临时",
            order_status="新开",
            prescribed_datetime=datetime(2026, 7, 10, 16, 0),
            submit_datetime=datetime(2026, 7, 10, 16, 0),
            update_time=datetime(2026, 7, 10, 16, 0),
        ),
    ]
    data = dict(
        inpat_registration=[dict(admission_datetime=t_adm)],
        senior_course_record=[
            dict(document_id="r1", document_title="查房记录", round_datetime=t_prev, submit_datetime=t_prev, update_time=t_prev, record_content="维持血压。"),
            dict(document_id="r2", document_title="查房记录", round_datetime=t_end, submit_datetime=t_end, update_time=t_end, record_content="今日查房。"),
        ],
        inpat_drug_order=orders,
    )
    monkeypatch.setattr(ward, "load_rows", lambda _case: (data, []))
    ctx = ward.build_brief_context(("ORG-A", "P-A", "V-A"), "round", t_end.isoformat(), now=t_end)
    pack, _ = build_ai_source_pack(ctx)
    by_name = {o["name"]: o for o in pack["key_orders_not_yet_proven_executed"]}
    ne_base = next(v for k, v in by_name.items() if "去甲肾上腺素" in k)["prior_use_baseline"]
    da_base = next(v for k, v in by_name.items() if "多巴胺" in k)["prior_use_baseline"]
    assert ne_base["is_continuous_renewal"] is True
    assert da_base["is_continuous_renewal"] is False


# ============================================================================
# A2：普通心电图与24小时动态心电图绝不通过子串归为同名医嘱
# ============================================================================


def test_simplify02_a2_ecg_never_matches_holter_and_echo_preserved(monkeypatch):
    """Codex 反例 test_ecg_vs_holter + 心脏彩超独立保留 + 严格同名正对照。"""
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
                record_content="诊疗计划：完善心电图和心脏彩超；复查血常规。",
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
            ),
            dict(
                order_id="cbc-1",
                order_name="血常规",
                order_status="新开",
                prescribed_datetime=t_ord,
                submit_datetime=t_ord,
                update_time=t_ord,
            ),
        ],
    )
    monkeypatch.setattr(ward, "load_rows", lambda _case: (data, []))
    ctx = ward.build_brief_context(("ORG-C", "P-C", "V-C"), "round", t_end.isoformat(), now=t_end)
    ecg_plan = next(i for i in ctx.tasks if "心电图" in i.local_text)
    echo_plan = next(i for i in ctx.tasks if "心脏彩超" in i.local_text)
    cbc_plan = next(i for i in ctx.tasks if "血常规" in i.local_text)
    assert "同名医嘱" not in ecg_plan.plan_state
    assert "暂未匹配到后续记录" in ecg_plan.plan_state
    assert "暂未匹配到后续记录" in echo_plan.plan_state
    assert "已见同名医嘱" in cbc_plan.plan_state


def test_simplify02_a2_holter_plan_with_24h_holter_order_is_candidate_not_same_name(monkeypatch):
    """非精确全名匹配（完善动态心电图 vs 24小时动态心电图）仅作相关候选提示，不宣称同名医嘱。"""
    t_adm = datetime(2026, 9, 25, 10, 0)
    t_prev = datetime(2026, 9, 25, 12, 0)
    t_ord = datetime(2026, 9, 25, 14, 8)
    t_end = datetime(2026, 9, 26, 10, 0)
    data = dict(
        inpat_registration=[dict(admission_datetime=t_adm)],
        senior_course_record=[
            dict(document_id="r1", document_title="查房记录", round_datetime=t_prev, submit_datetime=t_prev, update_time=t_prev, record_content="诊疗计划：完善动态心电图和心脏彩超。"),
            dict(document_id="r2", document_title="查房记录", round_datetime=t_end, submit_datetime=t_end, update_time=t_end, record_content="今日查房。"),
        ],
        inpat_nondrug_order=[
            dict(order_id="holter-1", order_name="24小时动态心电图", order_status="新开", prescribed_datetime=t_ord, submit_datetime=t_ord, update_time=t_ord),
        ],
    )
    monkeypatch.setattr(ward, "load_rows", lambda _case: (data, []))
    ctx = ward.build_brief_context(("ORG-C", "P-C", "V-C"), "round", t_end.isoformat(), now=t_end)
    holter_plan = next(i for i in ctx.tasks if "动态心电图" in i.local_text)
    echo_plan = next(i for i in ctx.tasks if "心脏彩超" in i.local_text)
    assert "相关候选医嘱" in holter_plan.plan_state
    assert "同名医嘱" not in holter_plan.plan_state
    assert "暂未匹配到后续记录" in echo_plan.plan_state


# ============================================================================
# B1：出院记录转入与转出事件方向、日期及引用严格一致
# ============================================================================


def test_simplify02_b1_transfer_out_never_steals_transfer_in_date_or_quote():
    """Codex 反例 test_transfer_in_out + 转入正对照 + 缺失转出日期不借用转入/提交日期。"""
    mat = base_dis._make_material()
    mat.documents.append(
        base_dis._doc(
            "transfer_out_record",
            "2026-06-06 10:00:00",
            "转入时间：2026-06-03。转出时间：2026-06-05。病情稳定后转出ICU。",
            record_time_source="source_submit_time",
            submit_datetime="2026-06-06 10:00:00",
        )
    )
    tx_out = [
        (f["event"], f["time"], f["quote"])
        for f in dis_draft.prepare(mat).facts
        if f.get("document_type") == "transfer_out_record"
    ]
    assert tx_out == [("转出", "2026-06-05", "转出时间：2026-06-05。")]

    # 正对照：transfer_in_record 同时含两日期时取转入日期与转入引文
    mat_in = base_dis._make_material()
    mat_in.documents.append(
        base_dis._doc(
            "transfer_in_record",
            "2026-06-06 10:00:00",
            "转出时间：2026-06-05。转入时间：2026-06-03。患者转入ICU监护。",
            record_time_source="source_submit_time",
            submit_datetime="2026-06-06 10:00:00",
        )
    )
    tx_in = [
        (f["event"], f["time"], f["quote"])
        for f in dis_draft.prepare(mat_in).facts
        if f.get("document_type") == "transfer_in_record"
    ]
    assert tx_in == [("转入", "2026-06-03", "转入时间：2026-06-03。")]

    # 边界：转出记录仅有转入时间而无转出时间时，严禁借用转入时间或补录提交时间
    mat_missing = base_dis._make_material()
    mat_missing.documents.append(
        base_dis._doc(
            "transfer_out_record",
            "2026-06-06 10:00:00",
            "转入时间：2026-06-03。病情稳定后转出ICU。",
            record_time_source="source_submit_time",
            submit_datetime="2026-06-06 10:00:00",
        )
    )
    tx_missing = [
        f for f in dis_draft.prepare(mat_missing).facts if f.get("document_type") == "transfer_out_record"
    ]
    assert tx_missing == []


# ============================================================================
# C1：MDT 未来执行时间绝不倒灌至历史回放；截点前明确执行正常展示
# ============================================================================


def test_simplify02_c1_future_execution_blocked_and_pre_cutoff_execution_preserved(monkeypatch):
    """Codex 反例 test_future_execution + 截点前已执行正对照 + 未来停嘱/撤销不倒灌。"""
    monkeypatch.setattr(base_mdt.material, "source_binding", lambda _identity: "syn-bind")
    monkeypatch.setattr(base_mdt.sources.assembly, "default_source_schema", lambda: "cdm")
    cutoff = base_mdt._dt("2025-08-19T20:00:00")

    def _run(rows):
        tables = dict(
            labtest_item_report=[],
            exam_item_report=[],
            pathology_exam_report=[],
            inpat_drug_order=rows,
        )
        capture = dict(
            binding="syn-bind",
            identity=list(base_mdt.CASE.values()),
            schema="cdm",
            tables=tables,
            columns={k: tuple(rows[-1] if v else base_mdt.CASE) for k, v in tables.items()},
        )
        with base_mdt.material.activate(capture):
            src = mdt_sources.load_sources(**base_mdt.CASE, cutoff_time=cutoff)
        snap = base_mdt.build_snapshot(
            [dict(document_id="D1", document_type="daily_course_record", record_time="2025-08-17 10:00:00", content="患者存在轻度贫血。")],
            {"admission_datetime": "2025-08-06 08:00:00"},
            now=base_mdt._dt("2025-08-21T12:00:00"),
            cutoff_time=cutoff,
        )
        status = next(r for r in mdt_rules.nominate(snap, src)["rules"] if r["rule_id"] == "R03")["timeline"][0]["status"]
        return src, status

    future_exec = dict(
        **base_mdt.CASE,
        order_id="O1",
        prescribed_datetime="2025-08-16 09:00:00",
        generic_name="依诺肝素钠注射液",
        repeat_indicator="长期",
        order_status="已执行",
        carried_datetime="2025-08-20 11:00:00",
        single_dose="4000",
        single_dose_unit="IU",
    )
    src_f, st_f = _run([future_exec])
    assert st_f == "prescribed_unconfirmed"
    assert src_f.orders[0]["order_confirmed_active"] is False

    pre_exec = dict(future_exec, order_id="O1-pre", carried_datetime="2025-08-17 09:30:00")
    src_p, st_p = _run([pre_exec])
    assert st_p == "active"
    assert src_p.orders[0]["order_confirmed_active"] is True

    future_cancel = dict(future_exec, order_id="O1-can", order_status="已撤销", carried_datetime="", canceled_datetime="2025-08-20 12:00:00")
    _, st_c = _run([future_cancel])
    assert st_c == "prescribed_unconfirmed"


# ============================================================================
# C2：会诊申请/拟请会诊绝不投影为正式会诊意见，且不从邀请文字反推回复科室
# ============================================================================


def test_simplify02_c2_consult_request_never_official_and_invite_never_infers_dept():
    """Codex 反例 test_consult + 有正式意见但无回复科室头保留未注明科室 + 明确来源正对照。"""
    req_only = build_raw_consultations(
        [dict(document_id="d1", document_type="consultation_record", content="会诊建议：拟请呼吸内科会诊协助诊治。")]
    )
    assert len(req_only) == 1
    assert req_only[0]["status"] == "request_only"
    assert req_only[0]["has_official_opinion"] is False
    assert req_only[0]["department"] == "未注明科室"

    # 含正式回复正文但仅在申请区提及“请呼吸内科会诊”、无结构化回复科室或实际回复抬头时，不反推呼吸内科
    invite_with_reply = build_raw_consultations(
        [
            dict(
                document_id="d2",
                document_type="consultation_record",
                content="患者咳嗽加重，故请呼吸内科会诊协助诊治。会诊意见：建议继续抗感染治疗并复查胸部CT。",
            )
        ]
    )
    assert invite_with_reply[0]["status"] == "official_opinion"
    assert invite_with_reply[0]["has_official_opinion"] is True
    assert invite_with_reply[0]["department"] == "未注明科室"
    assert extract_consultation_department(
        dict(document_id="d2", document_type="consultation_record", content="患者咳嗽加重，故请呼吸内科会诊协助诊治。会诊意见：建议继续抗感染治疗。")
    ) == ""

    # 正对照：有明确结构化科室或回复抬头时准确保留
    official = build_raw_consultations(
        [
            dict(
                document_id="d3",
                document_type="consultation_record",
                consult_dept="呼吸内科",
                content="呼吸内科张某副主任医师会诊意见：建议完善痰培养并调整抗感染方案。",
            )
        ]
    )
    assert official[0]["status"] == "official_opinion"
    assert official[0]["has_official_opinion"] is True
    assert official[0]["department"] == "呼吸内科"


# ============================================================================
# E2：MDT 来源覆盖状态与单条医嘱证据严格分离，不重复提示“源表未同步停嘱”
# ============================================================================


def test_simplify02_e2_source_connected_separated_from_per_order_evidence(monkeypatch):
    """医嘱源表已接入但部分条目缺执行/停嘱证据时：来源仍为 available，逐条呈现证据，不重复声明源表未同步。"""
    monkeypatch.setattr(base_mdt.material, "source_binding", lambda _identity: "syn-bind")
    monkeypatch.setattr(base_mdt.sources.assembly, "default_source_schema", lambda: "cdm")
    cutoff = base_mdt._dt("2025-08-19T20:00:00")
    rows = [
        dict(
            **base_mdt.CASE,
            order_id="O-exec",
            prescribed_datetime="2025-08-16 09:00:00",
            generic_name="莫西沙星片",
            repeat_indicator="长期",
            order_status="已执行",
            carried_datetime="2025-08-16 10:00:00",
            single_dose="0.4",
            single_dose_unit="g",
        ),
        dict(
            **base_mdt.CASE,
            order_id="O-new",
            prescribed_datetime="2025-08-17 09:00:00",
            generic_name="依诺肝素钠注射液",
            repeat_indicator="长期",
            order_status="新开",
            single_dose="4000",
            single_dose_unit="IU",
        ),
    ]
    tables = dict(labtest_item_report=[], exam_item_report=[], pathology_exam_report=[], inpat_drug_order=rows)
    capture = dict(
        binding="syn-bind",
        identity=list(base_mdt.CASE.values()),
        schema="cdm",
        tables=tables,
        columns={k: tuple(rows[0].keys() if v else base_mdt.CASE) for k, v in tables.items()},
    )
    with base_mdt.material.activate(capture):
        src = mdt_sources.load_sources(**base_mdt.CASE, cutoff_time=cutoff)

    assert src.drug_order_source_connected is True
    assert src.availability["drug_order"] == "available"
    assert src.confirmed_active_order_count == 1
    assert src.unconfirmed_order_count == 1
    assert src.order_stop_info_available is False

    snap = base_mdt.build_snapshot(
        [dict(document_id="D1", document_type="daily_course_record", record_time="2025-08-17 10:00:00", content="继续抗感染观察。")],
        {"admission_datetime": "2025-08-06 08:00:00"},
        now=base_mdt._dt("2025-08-20T10:00:00"),
        cutoff_time=cutoff,
    )
    prepared = mdt_clues.prepare_case(identity=base_mdt.CASE, registration={"admission_dept_name": "胸外科"}, snap=snap, sources=src, qc_result=None)
    order_cov = next(c for c in prepared.source_coverage if c.source_key == "drug_orders")
    assert order_cov.status == "available"
    assert "未同步" not in order_cov.basis
    assert "1 项缺少明确执行或停嘱时间证据" in order_cov.basis

    appendix = mdt_draft.raw_clinical_appendix(src, snap)
    assert "未同步" not in appendix["orders_status_note"]
    assert appendix["order_evidence_summary"] == {
        "source_connected": True,
        "total": 2,
        "confirmed_active": 1,
        "unconfirmed": 1,
        "stopped_before_cutoff": 0,
    }
    direct = mdt_draft.direct_tables(src)
    by_drug = {row["drug_name"]: row for row in direct["orders"]}
    assert by_drug["莫西沙星片"]["evidence_status"] == "已证实执行"
    assert by_drug["依诺肝素钠注射液"]["evidence_status"] == "已开立，执行与停用待核实"

    # 导出视图核对：不出现“源表未同步停嘱”，不重复提示，且包含逐条状态证据列
    view = mdt_export.build_export_view(
        mdt_export.ReviewedMaterial(
            content={
                "schema_version": "mdt-v3",
                "title": {"block_id": "t1", "text": "合成病例", "fact_ids": []},
                "summary": [{"block_id": "s1", "text": "摘要", "fact_ids": []}],
                "course": [{"block_id": "c1", "text": "经过", "fact_ids": []}],
                "issues": [
                    {
                        "point_index": 1,
                        "conflict": {"block_id": "is1", "text": "评估抗凝与抗感染方案", "fact_ids": []},
                        "evidence": [{"block_id": "ev1", "text": "继续抗感染观察", "fact_ids": []}],
                        "ask_departments": [],
                    }
                ],
                "discussion_points": [{"text": "讨论问题", "origin": "doctor"}],
                "departments": [],
                "orders": direct["orders"],
                **appendix,
                "gaps": {"qc": [], "department_checklist": []},
                "warnings": [],
            },
            version=1,
            revision=1,
            scene="internal",
            mode="replay",
            cutoff=cutoff,
            admission_time=base_mdt._dt("2025-08-06T08:00:00"),
            declaration="合成审核声明",
            exporter="合成医师",
            department="胸外科",
            exported_at=base_mdt._dt("2025-08-19T21:00:00"),
        ),
        mdt_export.ExportOptions(format="text", revision=1),
    )
    txt = mdt_export.render_export(view, "text").decode("utf-8")
    assert "未同步停嘱" not in txt
    assert "已证实执行" in txt
    assert "已开立，执行与停用待核实" in txt


# ============================================================================
# E3：查房要点缓存版本失效（v4 旧缓存不被 v5 命中）且同版缓存复用仍正常
# ============================================================================


def test_simplify02_e3_ward_round_cache_version_invalidates_v4_and_reuses_v5(tmp_path, monkeypatch):
    """新版 v5 不得命中磁盘中已有 v4 旧缓存；同版 v5 二次读取正常命中缓存；force_refresh 强制重算。"""
    assert AI_BRIEFING_PROMPT_VERSION == "wr-ai-briefing-prompt-v5"
    assert AI_BRIEFING_CACHE_VERSION == "post-v5"

    t_adm = datetime(2026, 7, 1, 10, 0)
    t_prev = datetime(2026, 7, 10, 9, 0)
    t_end = datetime(2026, 7, 11, 9, 0)
    data = dict(
        inpat_registration=[dict(admission_datetime=t_adm)],
        senior_course_record=[
            dict(document_id="r1", document_title="查房记录", round_datetime=t_prev, submit_datetime=t_prev, update_time=t_prev, record_content="患者病情平稳，继续监测体温与血常规。"),
            dict(document_id="r2", document_title="查房记录", round_datetime=t_end, submit_datetime=t_end, update_time=t_end, record_content="今日查房。"),
        ],
    )
    monkeypatch.setattr(ward, "load_rows", lambda _case: (data, []))
    ctx = ward.build_brief_context(("ORG-A", "P-A", "V-A"), "round", t_end.isoformat(), now=t_end)
    cache = PatientPanoramaCache(cache_dir=tmp_path)

    # 预先写入旧版 v4 磁盘缓存（快速和深度模式都写）
    for mode_tag in ("fast", "deep"):
        old_v4_key = build_panorama_cache_key(
            schema_version=f"{AI_BRIEFING_SCHEMA_VERSION}|wr-ai-briefing-prompt-v4|post-v4|{mode_tag}",
            institute_id=ctx.case[0],
            patient_id=ctx.case[1],
            visit_id=ctx.case[2],
            content_hash=ctx.version,
        )
        cache.set(
            old_v4_key,
            {
                "status": "ready",
                "schema_version": AI_BRIEFING_SCHEMA_VERSION,
                "model": "stale-v4-model",
                "generated_at": "2026-12-24T09:27:20",
                "clinical_problems": [],
                "clinical_changes": [],
                "plan_followup": [],
                "unresolved_issues": [],
                "round_focus": [],
                "bedside_questions": [],
            },
        )

    calls = {"n": 0}

    class _FakeClient:
        model = "qwen3.8-flash-test"

        async def generate(self, *_args, **_kwargs):
            calls["n"] += 1
            return {
                "model": self.model,
                "content": json.dumps(
                    {
                        "clinical_problems": [
                            {
                                "title": "体温与血常规监测",
                                "status": "持续",
                                "current_situation": "上次查房提示病情平稳，继续监测体温与血常规。",
                                "source_ids": ["H1"],
                            }
                        ],
                        "clinical_changes": [],
                        "plan_followup": [],
                        "unresolved_issues": [],
                        "round_focus": [],
                        "bedside_questions": [],
                    },
                    ensure_ascii=False,
                ),
            }

    # 1. 首次调用：绝不命中旧版 v4 缓存
    first = asyncio.run(
        generate_ai_briefing(ctx, cache=cache, client_factory=lambda: _FakeClient(), mode="fast")
    )
    assert first["status"] == "ready"
    assert first["cache_hit"] is False
    assert first["model"] == "qwen3.8-flash-test"
    assert first["generated_at"] != "2026-12-24T09:27:20"
    assert calls["n"] == 1

    # 2. 同版二次读取：正常命中 v5 缓存，不重复调用模型
    second = asyncio.run(
        generate_ai_briefing(ctx, cache=cache, client_factory=lambda: _FakeClient(), mode="fast")
    )
    assert second["status"] == "ready"
    assert second["cache_hit"] is True
    assert second["generated_at"] == first["generated_at"]
    assert calls["n"] == 1

    # 3. 强制刷新：绕过缓存重新调用模型
    refreshed = asyncio.run(
        generate_ai_briefing(
            ctx, cache=cache, client_factory=lambda: _FakeClient(), mode="fast", force_refresh=True
        )
    )
    assert refreshed["status"] == "ready"
    assert refreshed["cache_hit"] is False
    assert calls["n"] == 2
