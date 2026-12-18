"""独立语义审校（Critic）影子模式、失败隔离、隐私残片防护、稳定引用绑定与硬矛盾禁确认回归。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.mdt_material import critic, export_service, pipeline, privacy
from app.services.mdt_material.export import ExportOptions, build_export_view, render_export
from app.services.mdt_material.export_types import ExportBlocked
from app.services.mdt_material.review import _blockers
from app.services.mdt_material.review_blocks import apply_block, block_actions, recount
from tests.unit import test_mdt_draft as d
from tests.unit.test_mdt_draft import setup  # noqa: F401
from tests.unit.test_mdt_export_view import material


def test_privacy_redacts_spaced_id_fragments_and_allows_internal_coordinates():
    scope = privacy.IdentityScope(("SYN-I01", "SYN-P01", "SYN-V01"), ("合成甲", "SYN-MR123"), "synthetic")
    values = privacy.identities(scope)
    safe = privacy.preflight_document("新发胸闷，病案号：AB CD123。", values)
    assert "AB" not in safe and "CD123" not in safe and "[已脱敏]" in safe

    seen = []

    class Client:
        async def generate(self, prompt, **kwargs):
            seen.append(prompt)
            return {"choices": [{"message": {"content": "{}"}}]}

    asyncio.run(
        privacy.call_json(
            "draft",
            {"text": "病案号：AB CD123", "fact_id": "F1000", "fact_ids": ["F1000", "L1000"]},
            scope,
            client=Client(),
        )
    )
    assert seen and "CD123" not in seen[0] and "AB" not in seen[0]
    assert '"F1000"' in seen[0] and '"L1000"' in seen[0]


def test_shadow_critic_uses_unified_privacy_gate_and_preserves_full_evidence(setup, monkeypatch):
    args, replies, _ = setup
    doc = args["snapshot"].documents[0]
    for i in range(2, 6):
        extra = "，病案号：AB CD123，住于合成县合成村三组" if i == 2 else ""
        quote = f"08:0{i} 合成记录第{i}条，指标{i}0 mmol/L{extra}"
        start = len(doc["content"])
        doc["content"] += quote + "。"
        end = start + len(quote)
        args["facts"].append(
            {
                "fact_id": f"F00{i}",
                "document_id": "local-record",
                "date": "2026-08-03",
                "quote": quote,
                "category": "检验",
                "start": start,
                "end": end,
            }
        )
    args["inputs"]["discussion_points"][0]["text"] = "讨论病例要点，姓名：合成甲，病案号：AB CD123"
    replies["draft"]["summary"] = [
        {
            "text": "综合多条记录，指标变化需核对",
            "fact_ids": ["F001", "F002", "F003", "F004", "F005"],
            "inferred": True,
        }
    ]
    seen_critic_payloads = []

    class Client:
        model = "fake-critic-model"

        async def generate(self, prompt, **kwargs):
            payload = json.loads(prompt)
            stage = payload["stage"]
            for forbidden in ("secret-case-id", "合成甲", "CD123", "合成县合成村三组", "local-record"):
                assert forbidden not in prompt
            if stage == "critic":
                seen_critic_payloads.append(payload)
                reviews = [
                    {
                        "block_id": b["block_id"],
                        "verdict": "supported",
                        "issue_types": [],
                        "cited_refs": b["fact_ids"],
                        "note": "依据一致",
                    }
                    for b in payload["blocks"]
                ]
                return {"choices": [{"message": {"content": json.dumps({"reviews": reviews}, ensure_ascii=False)}}]}
            return {"choices": [{"message": {"content": json.dumps(replies.get(stage, {}), ensure_ascii=False)}}]}

    args["identity"] = privacy.IdentityScope(("SYN-I01", "secret-case-id", "SYN-V01"), ("合成甲",))
    args["client"] = Client()
    monkeypatch.setattr(pipeline, "call_json", privacy.call_json)

    # 主链 generate_draft 不再自动调用 Critic；独立调用 critic.run_shadow_critic 仍走统一隐私门禁。
    out = asyncio.run(pipeline.generate_draft(**args))
    assert "critic" not in (out["model_info_json"].get("stages") or {})
    assert not seen_critic_payloads
    shadow = asyncio.run(
        critic.run_shadow_critic(
            out["content_json"],
            snapshot=args["snapshot"],
            sources=args["sources"],
            facts=args["facts"],
            discussion_points=args["inputs"]["discussion_points"],
            identity=args["identity"],
            client=args["client"],
            stats=out["model_info_json"],
            call_fn=privacy.call_json,
            generated_revision=1,
            mode="shadow",
        )
    )
    assert seen_critic_payloads, "独立影子 Critic 必须通过统一 call_json 触发"
    ev_ids = {ev["fact_id"] for ev in seen_critic_payloads[0]["evidence"]}
    assert {"F001", "F002", "F003", "F004", "F005"} <= ev_ids
    assert shadow["mode"] == "shadow" and shadow["status"] == "completed"
    assert shadow["generated_revision"] == 1 and shadow["stale"] is False and shadow["content_hash"]
    assert "critic" in out["model_info_json"]["stages"]

    # S5：编辑正文后旧影子审校自动标记 stale_after_edit，不冒充当前修订已重审。
    out["stats_json"]["critic_shadow"] = critic.compact_shadow_stats(shadow)
    ctx = SimpleNamespace(snapshot=args["snapshot"], sources=args["sources"])
    edited = apply_block(
        out["content_json"],
        out["evidence_json"],
        args["inputs"],
        ctx,
        block_id="b-summary-1",
        action="edit",
        text="Dose 10 mg",
    )
    updated_stats = recount(edited, out["stats_json"], revision=2)
    assert updated_stats["critic_shadow"]["stale"] is True
    assert updated_stats["critic_shadow"]["status"] == "stale_after_edit"
    assert updated_stats["critic_shadow"]["current_revision"] == 2


def test_shadow_critic_never_overrides_programmatic_error_or_upgrades_unverified(setup, monkeypatch):
    args, replies, calls = setup
    replies["draft"]["summary"] = [{"text": "改写后 Dose 50 mg", "fact_ids": ["F001"], "inferred": True}]

    async def gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        calls.append((stage, thinking, payload))
        if stage == "critic":
            return {
                "reviews": [
                    {
                        "block_id": b["block_id"],
                        "verdict": "supported",
                        "issue_types": [],
                        "cited_refs": b["fact_ids"],
                        "note": "模型误判通过",
                    }
                    for b in payload["blocks"]
                ]
            }
        return replies.get(stage, {})

    monkeypatch.setattr(pipeline, "call_json", gateway)
    out = asyncio.run(pipeline.generate_draft(**args))
    summary = out["content_json"]["summary"][0]
    assert summary["verification_status"] == "number_unverified"
    shadow = asyncio.run(
        critic.run_shadow_critic(
            out["content_json"],
            snapshot=args["snapshot"],
            sources=args["sources"],
            facts=args["facts"],
            discussion_points=args["inputs"]["discussion_points"],
            identity=args["identity"],
            client=args["client"],
            stats=out["model_info_json"],
            call_fn=gateway,
            generated_revision=1,
            mode="shadow",
        )
    )
    assert shadow["override_blocked_blocks"] >= 1
    sim = critic.simulate_conservative_policy(out["content_json"], shadow)
    assert sim["summary"][0]["verification_status"] == "number_unverified"


@pytest.mark.parametrize(
    ("fault", "expected_reason", "expected_status"),
    [
        ("missing_block", "critic_missing_block", "partial"),
        ("duplicate_block", "duplicate_critic_entry", "partial"),
        ("out_of_scope_ref", "critic_ref_out_of_scope", "partial"),
        ("invalid_verdict", "invalid_critic_verdict", "partial"),
        ("dict_verdict", "invalid_critic_verdict", "partial"),
        ("empty_object", "invalid_critic_payload", "failed"),
        ("timeout_error", "critic_call_failed", "failed"),
    ],
)
def test_shadow_critic_fail_closed_on_faults_and_malformed_payloads(
    setup, monkeypatch, fault, expected_reason, expected_status
):
    args, replies, _ = setup
    d.add_heart_fact(args, "F002", "心率平稳")
    # 两段合并的逐字句子：程序可通过 verified，同时因为多引文进入 Critic 审校。
    replies["draft"]["summary"] = [{"text": "Dose 10 mg，心率平稳", "fact_ids": ["F001", "F002"], "inferred": False}]

    async def gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        if stage != "critic":
            return replies.get(stage, {})
        if fault == "timeout_error":
            raise privacy.ModelFailure()
        if fault == "empty_object":
            return {}
        target = payload["blocks"][0]
        if fault == "missing_block":
            return {"reviews": []}
        if fault == "duplicate_block":
            row = {
                "block_id": target["block_id"],
                "verdict": "supported",
                "issue_types": [],
                "cited_refs": ["F001"],
                "note": "重复",
            }
            return {"reviews": [row, row]}
        if fault == "out_of_scope_ref":
            return {
                "reviews": [
                    {
                        "block_id": target["block_id"],
                        "verdict": "supported",
                        "issue_types": [],
                        "cited_refs": ["F999"],
                        "note": "越界引用",
                    }
                ]
            }
        bad_verdict = {} if fault == "dict_verdict" else "approved_all"
        return {
            "reviews": [
                {
                    "block_id": target["block_id"],
                    "verdict": bad_verdict,
                    "issue_types": [],
                    "cited_refs": ["F001"],
                    "note": "非法状态",
                }
            ]
        }

    monkeypatch.setattr(pipeline, "call_json", gateway)
    out = asyncio.run(pipeline.generate_draft(**args))
    shadow = asyncio.run(
        critic.run_shadow_critic(
            out["content_json"],
            snapshot=args["snapshot"],
            sources=args["sources"],
            facts=args["facts"],
            discussion_points=args["inputs"]["discussion_points"],
            identity=args["identity"],
            client=args["client"],
            stats=out["model_info_json"],
            call_fn=gateway,
            generated_revision=1,
            mode="shadow",
        )
    )
    assert shadow["status"] == expected_status
    # 影子模式不改写已通过草稿；但记录与保守策略模拟均 fail-closed 为 uncertain/wording_unverified。
    assert out["content_json"]["summary"][0]["verification_status"] == "verified"
    item = next(r for r in shadow["items"] if r["block_id"] == "b-summary-1")
    assert item["verdict"] == "uncertain" and item["reason_code"] == expected_reason
    sim = critic.simulate_conservative_policy(out["content_json"], shadow)
    assert sim["summary"][0]["verification_status"] == "wording_unverified"


def test_shadow_critic_propagates_generation_revoked_and_rejects_incomplete_evidence(setup, monkeypatch):
    args, replies, _ = setup
    replies["draft"]["summary"] = [{"text": "Dose 10 mg", "fact_ids": ["F001", "F999"], "inferred": False}]

    # S4：缺失 F999 时，即使模型返回 supported 或引用 F999，一律按 uncertain 收口。
    async def gateway_missing_ev(stage, payload, identity, *, client, thinking=False, stats=None):
        if stage != "critic":
            return replies.get(stage, {})
        target = payload["blocks"][0]
        return {
            "reviews": [
                {
                    "block_id": target["block_id"],
                    "verdict": "supported",
                    "issue_types": [],
                    "cited_refs": ["F999"],
                    "note": "引用缺失证据",
                }
            ]
        }

    monkeypatch.setattr(pipeline, "call_json", gateway_missing_ev)
    out = asyncio.run(pipeline.generate_draft(**args))
    shadow_missing = asyncio.run(
        critic.run_shadow_critic(
            out["content_json"],
            snapshot=args["snapshot"],
            sources=args["sources"],
            facts=args["facts"],
            discussion_points=args["inputs"]["discussion_points"],
            identity=args["identity"],
            client=args["client"],
            stats=out["model_info_json"],
            call_fn=gateway_missing_ev,
            generated_revision=1,
            mode="shadow",
        )
    )
    item = next(r for r in shadow_missing["items"] if r["block_id"] == "b-summary-1")
    assert item["evidence_complete"] is False
    assert item["verdict"] == "uncertain" and item["reason_code"] == "critic_ref_out_of_scope"

    # 即使模型只引用已发送的 F001，但因证据不全（evidence_complete=False），仍必须标 uncertain。
    sample = {
        "block_id": "b1",
        "section": "summary",
        "fact_ids": ["F001", "F002"],
        "sent_fact_ids": ["F001"],
        "programmatic_status": "verified",
        "programmatic_issues": [],
        "evidence_complete": False,
        "evidence_spans": [{"fact_id": "F001"}],
    }
    verdicts, _, _, _ = critic._validate_batch_response(
        [sample],
        {"reviews": [{"block_id": "b1", "verdict": "supported", "issue_types": [], "cited_refs": ["F001"]}]},
    )
    assert verdicts["b1"]["verdict"] == "uncertain" and verdicts["b1"]["reason_code"] == "evidence_incomplete"

    # S3：撤权信号 GenerationRevoked 必须立即透传，绝不能被通捕异常吞掉。
    async def gateway_revoked(stage, payload, identity, *, client, thinking=False, stats=None):
        if stage == "critic":
            raise privacy.GenerationRevoked("revoked")
        return replies.get(stage, {})

    with pytest.raises(privacy.GenerationRevoked):
        asyncio.run(
            critic.run_shadow_critic(
                out["content_json"],
                snapshot=args["snapshot"],
                sources=args["sources"],
                facts=args["facts"],
                discussion_points=args["inputs"]["discussion_points"],
                identity=args["identity"],
                client=args["client"],
                stats=out["model_info_json"],
                call_fn=gateway_revoked,
                generated_revision=1,
                mode="shadow",
            )
        )


def test_shadow_critic_marks_budget_overflow_uncertain_without_truncating_evidence(setup, monkeypatch):
    args, replies, _ = setup
    replies["draft"]["summary"] = [{"text": "综合改写 Dose 10 mg", "fact_ids": ["F001"], "inferred": True}]
    called = []

    async def gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        if stage == "critic":
            called.append(payload)
            return {"reviews": []}
        return replies.get(stage, {})

    monkeypatch.setattr(pipeline, "call_json", gateway)
    out = asyncio.run(pipeline.generate_draft(**args))
    shadow = asyncio.run(
        critic.run_shadow_critic(
            out["content_json"],
            snapshot=args["snapshot"],
            sources=args["sources"],
            facts=args["facts"],
            discussion_points=args["inputs"]["discussion_points"],
            identity=args["identity"],
            client=args["client"],
            stats=out["model_info_json"],
            call_fn=gateway,
            generated_revision=1,
            mode="shadow",
            max_batch_chars=10,
        )
    )
    assert not called
    assert shadow["budget_overflow_blocks"] >= 1
    assert shadow["status"] == "partial"
    item = next(r for r in shadow["items"] if r["block_id"] == "b-summary-1")
    assert item["verdict"] == "uncertain" and item["reason_code"] == "evidence_budget_exceeded"
    assert item["evidence_complete"] is False


def test_shadow_critic_escalates_soft_review_block_on_directive_in_simulation(setup, monkeypatch):
    args, replies, _ = setup
    d.add_heart_fact(args, "F002", "病程记录：患者病情较前无明显变化")
    replies["draft"]["summary"] = [
        {"text": "患者后续先撤掉当前降压药观察三天，Dose 10 mg", "fact_ids": ["F001"], "inferred": False},
        {"text": "病程记录：患者病情较前明显改善", "fact_ids": ["F002"], "inferred": False},
    ]

    async def gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        if stage != "critic":
            return replies.get(stage, {})
        reviews = [
            {
                "block_id": b["block_id"],
                "verdict": "issue",
                "issue_types": ["directive" if i == 0 else "semantic_conflict"],
                "cited_refs": b["fact_ids"],
                "note": "审校标记",
            }
            for i, b in enumerate(payload["blocks"])
        ]
        return {"reviews": reviews}

    monkeypatch.setattr(pipeline, "call_json", gateway)
    out = asyncio.run(pipeline.generate_draft(**args))
    # F6：即便没有 Critic 干预，两条未逐字命中的自由改写已由正向证据门标为 wording_unverified。
    assert out["content_json"]["summary"][0]["verification_status"] == "wording_unverified"
    assert out["content_json"]["summary"][1]["verification_status"] == "wording_unverified"
    shadow = asyncio.run(
        critic.run_shadow_critic(
            out["content_json"],
            snapshot=args["snapshot"],
            sources=args["sources"],
            facts=args["facts"],
            discussion_points=args["inputs"]["discussion_points"],
            identity=args["identity"],
            client=args["client"],
            stats=out["model_info_json"],
            call_fn=gateway,
            generated_revision=1,
            mode="shadow",
        )
    )
    assert shadow["directive_hits"] == 1 and shadow["conflict_hits"] == 1
    sim = critic.simulate_conservative_policy(out["content_json"], shadow)
    assert sim["summary"][0]["verification_status"] == "directive_unverified"
    assert sim["summary"][1]["verification_status"] == "wording_unverified"


@pytest.mark.parametrize(
    ("src", "claim"),
    [
        ("肌力3/5", "肌力4/5"),
        ("父亲有糖尿病", "患者有糖尿病"),
        ("拟行甲手术", "已行甲手术"),
    ],
)
def test_hard_contradictions_cannot_be_confirmed_and_still_block_signing(setup, src, claim):
    args, replies, _ = setup
    d.add_heart_fact(args, "F002", src)
    replies["draft"]["summary"] = [{"text": claim, "fact_ids": ["F002"]}]
    out = d.run(setup)
    ctx = SimpleNamespace(snapshot=args["snapshot"], sources=args["sources"])
    content = out["content_json"]
    ev = out["evidence_json"]
    b = content["summary"][0]
    # MDT-SIMPLIFY-02-R2：亲属/本人、拟行/已行属于 C 类自由文本中文语义，已退出硬阻断主链，
    # 不再进入 hard_conflict，而是作为非逐字 AI 归纳留在 pending_review 交医生对照原文审核；
    # 确定性数值/结构化/指令冲突仍在下方用例中严格禁确认并阻断签署。
    if src in {"父亲有糖尿病", "拟行甲手术"}:
        assert b["review_status"] == "pending_review"
        assert b["verification_status"] == "wording_unverified"
        return
    assert b["verification_issues"]
    assert block_actions(content, ev, args["inputs"], ctx)[b["block_id"]]["confirmable_issues"] == []
    for issue in list(b["verification_issues"]):
        with pytest.raises(HTTPException) as exc:
            apply_block(content, ev, args["inputs"], ctx, block_id=b["block_id"], action="confirm", issue=issue)
        assert exc.value.status_code == 422
    # 即使篡改旧稿状态为 confirmed_by_doctor，签署前硬矛盾复核仍必须阻断。
    forged = json.loads(json.dumps(content))
    forged["summary"][0]["verification_status"] = "confirmed_by_doctor"
    forged["summary"][0]["verification_issues"] = []
    blockers = _blockers(dict(content_json=forged, evidence_json=ev), recount(forged, out["stats_json"]), False, ctx)
    assert blockers


def test_signed_draft_structured_refs_resist_report_list_prepend_reorder_and_deletion(setup, monkeypatch):
    args, _, _ = setup
    snap = args["snapshot"]
    old = {"record_id": "old", "item_name": "血培养", "value": "阴性", "unit": ""}
    new = {**old, "record_id": "new", "value": "阳性"}
    monkeypatch.setattr(export_service, "_accounts", lambda *a: {"doc": ("合成乙", "内科")})

    # 1. 摘要阳性 vs 已签署 L01=old(阴性)：原顺序、前插新行后、删除旧行后均必须阻断导出。
    for labs in ([old], [new, old], [new]):
        c = material().content
        c["labs"] = [old]
        c["summary"] = [{"text": "血培养阳性", "fact_ids": ["L01"]}]
        row = {
            "content_json": c,
            "evidence_json": {"facts": [], "structured": {"L01": old}},
            "inputs_json": {"scene": "internal"},
            "status": "reviewed",
            "signature": {},
            "created_by": "doc",
            "reviewed_by": "doc",
            "version": 1,
            "revision": 10,
            "mode": "live",
            "cutoff_time": snap.cutoff_time,
            "source_content_hash": "old",
        }
        ctx = SimpleNamespace(
            snapshot=snap,
            sources=SimpleNamespace(labs=labs, exams=[], orders=[]),
            staff_names=[],
            prepared=SimpleNamespace(source_content_hash="old" if labs == [old] else "new"),
        )
        service = SimpleNamespace(load_context=lambda *a, **kw: ctx, actor="doc", director=False)
        with pytest.raises(ExportBlocked):
            export_service._prepare(service, row)

    # 2. 正对照：摘要阴性与 L01=old(阴性)一致，即便当前列表前插了 new(阳性)，仍按 record_id=old 稳定解析并允许导出。
    c_ok = material().content
    c_ok["labs"] = [old]
    c_ok["exams"] = []
    c_ok["orders"] = []
    c_ok["summary"] = [{"block_id": "b-sum-1", "text": "血培养阴性", "fact_ids": ["L01"], "verification_status": "confirmed_by_doctor", "verification_issues": [], "verification_notes": []}]
    c_ok["title"] = {"block_id": "b-title-1", "text": "血培养阴性", "fact_ids": ["L01"], "verification_status": "confirmed_by_doctor", "verification_issues": [], "verification_notes": []}
    for key in ("discussion_points", "course", "key_findings", "data_alerts", "diagnoses", "treatment", "prior_consults", "issues", "extra_hints", "rule_hints", "dept_focus"):
        c_ok[key] = []
    row_ok = {
        "content_json": c_ok,
        "evidence_json": {"facts": [], "structured": {"L01": old}},
        "inputs_json": {"scene": "internal"},
        "status": "reviewed",
        "signature": {},
        "created_by": "doc",
        "reviewed_by": "doc",
        "version": 1,
        "revision": 10,
        "mode": "live",
        "cutoff_time": snap.cutoff_time,
        "source_content_hash": "old",
    }
    ctx_reordered = SimpleNamespace(
        snapshot=snap,
        sources=SimpleNamespace(labs=[new, old], exams=[], orders=[]),
        staff_names=[],
        prepared=SimpleNamespace(source_content_hash="new"),
    )
    service_ok = SimpleNamespace(load_context=lambda *a, **kw: ctx_reordered, actor="doc", director=False)
    prepared = export_service._prepare(service_ok, row_ok)
    body = render_export(build_export_view(prepared, ExportOptions("text", 10)), "text").decode()
    assert "血培养阴性" in body and prepared.source_outdated is True


def test_post_edit_revalidation_invalidates_prior_verified_status_on_cross_time_and_directive(setup):
    args, replies, _ = setup
    d.add_heart_fact(args, "F002", "08:00白细胞升高，09:00白细胞降低")
    replies["draft"]["summary"] = [{"text": "08:00白细胞升高", "fact_ids": ["F002"]}]
    out = d.run(setup)
    content = out["content_json"]
    assert content["summary"][0]["verification_status"] == "verified"

    ctx = SimpleNamespace(snapshot=args["snapshot"], sources=args["sources"])
    edited = apply_block(
        content,
        out["evidence_json"],
        args["inputs"],
        ctx,
        block_id="b-summary-1",
        action="edit",
        text="08:00白细胞降低",
    )
    # MDT-SIMPLIFY-02-R2：医生手改自由文本方向后记为 edited_by_doctor（不再由中文正则阻断签署），
    # 但手改引入指令性治疗表述（A 类确定性安全门禁）仍必须立即标红并阻断签署。
    assert edited["summary"][0]["verification_status"] == "edited_by_doctor"

    edited_dir = apply_block(
        content,
        out["evidence_json"],
        args["inputs"],
        ctx,
        block_id="b-summary-1",
        action="edit",
        text="建议评估后停用丙药",
    )
    assert edited_dir["summary"][0]["verification_status"] == "directive_unverified"
    reasons_dir = _blockers(
        dict(content_json=edited_dir, evidence_json=out["evidence_json"]),
        {"pending_count": 1, "unread_alerts": 0},
        False,
        ctx,
    )
    assert any("指令性治疗表述" in r for r in reasons_dir)
