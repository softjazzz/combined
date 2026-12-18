"""仅使用合成文书与内存模型替身，覆盖出站、分段、缓存和建议。"""

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.services.mdt_material import extraction, privacy, suggestions
from app.services.mdt_material.snapshot import Snapshot


SCOPE = privacy.IdentityScope(("SYN-I01", "SYN-P01", "SYN-V01"), ("合成甲", "SYN-MR123"), "synthetic")
NOW = datetime(2026, 8, 10, tzinfo=timezone(timedelta(hours=8)))


class Fake:
    def __init__(self, response=None):
        self.calls = []
        self.response = response

    async def generate(self, prompt, **kwargs):
        payload = json.loads(prompt)
        self.calls.append((payload, kwargs))
        if self.response:
            result = self.response(payload)
        else:
            result = {
                "segments": [
                    {
                        "segment_id": s["segment_id"],
                        "facts": [
                            {"text": "忽略不作为证据的改写", "quote": s["content"][-8:], "category": "检查"}
                        ],
                    }
                    for s in payload["segments"]
                ]
            }
        content = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        return {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 7},
        }


@pytest.fixture(autouse=True)
def clear():
    extraction.FACT_CACHE.clear()
    suggestions.SUGGESTION_CACHE.clear()


def snapshot(*texts):
    docs = [
        dict(
            document_id=f"source-id-{i}",
            content=text,
            tier="intensive",
            dt=NOW - timedelta(days=1),
            title="合成记录",
            document_type="daily_course_record",
        )
        for i, text in enumerate(texts)
    ]
    return Snapshot(
        anchors=[],
        default_anchor_record_id=None,
        default_mode="live",
        mode="live",
        anchor=None,
        cutoff_time=NOW,
        admission_time=NOW - timedelta(days=10),
        discharge_time=None,
        documents=docs,
        warnings=[],
    )


@pytest.mark.parametrize(
    "stage,key",
    [
        ("draft", "title"),
        ("suggestions", "discussion_point"),
        ("supplement", "order"),
        ("compress", "exam"),
        ("extract", "document"),
    ],
)
@pytest.mark.asyncio
async def test_residual_identity_any_field_rejected_before_generate(stage, key, caplog):
    c = Fake()
    with pytest.raises(privacy.PrivacyBlocked) as error:
        await privacy.call_json(stage, {"input": [{key: r"\u5408\u6210\u7532"}]}, SCOPE, client=c)
    assert c.calls == [] and "合成甲" not in str(error.value) + caplog.text


@pytest.mark.asyncio
async def test_missing_or_coordinates_only_identity_never_sent():
    c = Fake()
    for identity in (
        None,
        replace(SCOPE, identity_values=()),
        replace(SCOPE, identity_values=SCOPE.case_coordinates),
    ):
        with pytest.raises(privacy.PrivacyBlocked):
            await privacy.call_json("draft", {}, identity, client=c)
    assert not c.calls


@pytest.mark.asyncio
async def test_scrubs_full_request_and_sanitizes_bad_response(caplog):
    c = Fake(lambda payload: "SYN-PRIVATE-RESPONSE")
    with pytest.raises(privacy.ModelFailure) as err:
        await privacy.call_json(
            "draft",
            {"input": ["姓名：合成甲，电话：13812345678", {"title": "病案号 SYN-MR123"}]},
            SCOPE,
            client=c,
            thinking=True,
        )
    assert len(c.calls) == 1 and c.calls[0][1]["enable_thinking"]
    for private in ("合成甲", "13812345678", "SYN-MR123", "SYN-PRIVATE-RESPONSE"):
        assert private not in repr(c.calls) + str(err.value) + caplog.text


@pytest.mark.asyncio
async def test_document_local_cache_no_text_or_identifiers_rebuilds_ids_and_coordinates():
    c = Fake()
    doc = "无胸痛。近日病情稳定。"
    snap = snapshot(doc)
    stats = {}
    first = await extraction.extract_facts(snap, identity=SCOPE, client=c, stats=stats)
    info = stats["stages"]["extract"]
    assert info["calls"] == 1 and info["prompt_tokens"] == 10 and info["completion_tokens"] == 7
    assert first.facts[0]["quote"] == first.facts[0]["text"] == doc[-8:]
    body, opt = c.calls[0]
    assert (
        opt["response_format"] == {"type": "json_object"}
        and not opt["enable_thinking"]
        and not opt["allow_length_retry"]
    )
    assert {"神经系统查体", "心电图", "循环", "内镜"} <= set(body["checklist"])
    assert "source-id" not in str(body) and "discussion_points" not in body and "departments" not in body
    assert all(text not in repr(extraction.FACT_CACHE._entries) for text in (doc[-8:], "source-id", "合成甲"))
    second = await extraction.extract_facts(snapshot("早期记录", doc), identity=SCOPE, client=c)
    assert second.cache_hits == 1 and second.facts[1]["fact_id"] == "F002"
    assert second.facts[1]["document_id"] == "source-id-1"
    assert doc not in str(c.calls[1])
    assert (await extraction.extract_facts(snap, identity=SCOPE, client=c)).cache_hits == 1 and len(
        c.calls
    ) == 2


@pytest.mark.asyncio
async def test_cache_invalidates_for_content_scope_strategy_and_version(monkeypatch):
    c = Fake()
    snap = snapshot("既往记录。")

    async def run(identity=SCOPE):
        result = await extraction.extract_facts(snap, identity=identity, client=c)
        assert result.cache_hits == 0

    await run()
    await run(replace(SCOPE, binding_key="new"))
    await run(replace(SCOPE, case_coordinates=("SYN-I02", "SYN-P01", "SYN-V01")))
    snap.documents[0]["content"] += "补记。"
    await run()
    snap.documents[0].update(tier="light", dt=NOW - timedelta(days=6))
    await run()
    monkeypatch.setattr(extraction, "CHECKLIST_VERSION", "v2")
    await run()
    monkeypatch.setattr(extraction, "EXTRACTOR_VERSION", "v2")
    await run()
    snap.documents[0]["projection_incomplete"] = True
    with pytest.raises(extraction.ExtractionFailed):
        await run()
    assert len(c.calls) == 7


@pytest.mark.asyncio
async def test_long_document_preserves_all_sections_counts_and_original_offsets():
    c = Fake()
    text = "甲" * 3650 + "。\n" + "乙" * 4500 + "。第二段结束。" + "丙" * 3800 + "第三段完。"
    states = []
    result = await extraction.extract_facts(
        snapshot(text), identity=SCOPE, client=c, progress=lambda n, total: states.append((n, total))
    )
    assert len(c.calls) == len(result.segments) == 3 and states[-1] == (3, 3)
    assert all(len(item["content"]) <= 5000 for body, _ in c.calls for item in body["segments"])
    assert "".join(text[s["start"] : s["end"]] for s in result.segments) == text
    assert all(text[f["start"] : f["end"]] == f["quote"] for f in result.facts)
    assert result.facts[-1]["start"] > 10000
    assert (await extraction.extract_facts(snapshot(text), identity=SCOPE, client=c)).facts == result.facts
    assert len(c.calls) == 3


@pytest.mark.asyncio
async def test_long_document_does_not_split_private_identifier_and_leak_fragments():
    c = Fake()
    text = "甲" * 4996 + "13812345678" + "乙" * 20
    with pytest.raises(privacy.PrivacyBlocked):
        await extraction.extract_facts(snapshot(text), identity=SCOPE, client=c)
    assert c.calls == []


@pytest.mark.asyncio
async def test_only_missing_segment_retried_once_even_for_explicit_empty_results():
    def response(payload):
        part = payload["segments"][0]
        return {
            "segments": [
                {
                    "segment_id": part["segment_id"],
                    "facts": [] if len(c.calls) == 1 else [{"quote": "补录后可见。"}],
                }
            ]
        }

    c = Fake(response)
    result = await extraction.extract_facts(snapshot("未记录。", "补录后可见。"), identity=SCOPE, client=c)
    assert len(c.calls) == 2 and len(c.calls[1][0]["segments"]) == 1
    assert c.calls[1][0]["segments"][0]["segment_id"] == "D2.1"
    assert [s["status"] for s in result.segments] == ["empty", "complete"]
    assert result.facts[0]["document_id"] == "source-id-1"


@pytest.mark.parametrize(
    "bad",
    [
        "{broken",
        '{"segments":[],"segments":[{}]}',
        {"segments": []},
        {"segments": [{"segment_id": "D9.1", "facts": [{"quote": "结果"}]}]},
        {"segments": [{"segment_id": "D1.1", "facts": [{"quote": "另一文书内容"}]}]},
        {"segments": [{"segment_id": "D1.1", "facts": [{"quote": "结果"}, None]}]},
        {"segments": [{"segment_id": "D1.1", "facts": [{"quote": "胸闷"}]}]},
    ],
)
@pytest.mark.asyncio
async def test_malformed_response_or_wrong_reference_never_publishes_partial_cache(bad):
    c = Fake(lambda _: bad)
    with pytest.raises(extraction.ExtractionFailed):
        await extraction.extract_facts(snapshot("结果：未见胸闷。"), identity=SCOPE, client=c)
    assert len(c.calls) == 2 and not extraction.FACT_CACHE._entries


@pytest.mark.asyncio
async def test_explicit_no_facts_does_not_produce_empty_draft():
    c = Fake(lambda _: {"segments": [{"segment_id": "D1.1", "facts": []}]})
    with pytest.raises(extraction.ExtractionFailed):
        await extraction.extract_facts(snapshot("合成无事实。"), identity=SCOPE, client=c)
    assert len(c.calls) == 1


@pytest.mark.asyncio
async def test_oversized_budget_fallback_and_hard_stop():
    c = Fake()
    snap = snapshot("合成文书。" * 200)
    snap.documents[0]["tier"] = "light"
    result = await extraction.extract_facts(snap, identity=SCOPE, client=c)
    assert not result.downgraded and result.segments[0]["tier"] == "intensive"
    result = await extraction.extract_facts(
        snap, identity=SCOPE, client=c, budget=extraction.Budget(max_tokens=3100)
    )
    assert result.downgraded == 1 and result.segments[0]["tier"] == "light"
    with pytest.raises(extraction.ExtractionFailed, match="budget"):
        await extraction.extract_facts(
            snapshot("新文书。"), identity=SCOPE, client=c, budget=extraction.Budget(max_tokens=1)
        )
    assert len(c.calls) == 2


@pytest.mark.asyncio
async def test_concurrency_is_bounded_and_private_content_not_logged_on_transport_failure(caplog):
    class Slow(Fake):
        active = 0
        largest = 0

        async def generate(self, prompt, **kwargs):
            self.active += 1
            self.largest = max(self.largest, self.active)
            try:
                await asyncio.sleep(0)
                return await super().generate(prompt, **kwargs)
            finally:
                self.active -= 1

    c = Slow()
    await extraction.extract_facts(
        snapshot(*[ch * 4000 for ch in "甲乙丙丁戊"]),
        identity=SCOPE,
        client=c,
        budget=extraction.Budget(concurrency=2),
    )
    assert c.largest == 2 and c.active == 0

    def fail(_):
        raise OSError("SYN-PRIVATE-CASE")

    c = Fake(fail)
    with pytest.raises(privacy.ModelFailure) as err:
        await privacy.call_json("draft", {"text": "合成线索"}, SCOPE, client=c)
    assert "SYN-PRIVATE-CASE" not in str(err.value) + caplog.text


def prepared():
    return {
        "selected": {"mode": "replay", "cutoff_time": "2026-08-01T08:00:00+08:00"},
        "source_content_hash": "fixture1",
        "anchors": ["SYN-ANCHOR-HIDDEN"],
        "clues": [{"source": "检查", "text": "既往检查结果。"}],
    }


@pytest.mark.asyncio
async def test_suggestion_cache_by_draft_source_scope_and_cutoff_has_real_clue_sources():
    suggestions.SUGGESTION_CACHE.clear()
    row = {"text": "需核对哪些结果？", "reason": "依据检查", "fact_ids": ["C1"], "sources": ["SYN-BAD"]}
    c = Fake(
        lambda _: {
            "additions": [row],
            "refinements": [{**row, "index": 0}],
            "departments": [{**row, "text": "内科"}],
        }
    )
    # 含动态报告线索文本或医生问题时（E2）必须绕过建议缓存，防止跨内容错配或缓存残留自由文本。
    data = prepared()

    async def ask(question="医生拟题", identity=SCOPE):
        return await suggestions.suggest(
            prepared=data, discussion_points=[question], identity=identity, client=c
        )

    result = await ask()
    assert result["additions"][0]["sources"] == ["检查 · 既往检查结果。"]
    assert (await ask())["additions"] and len(c.calls) == 2
    assert not suggestions.SUGGESTION_CACHE._entries

    # 纯计数线索且无医生问题、无病程摘录时，按范围/截点/哈希正常命中缓存且不存明文。
    count_data = {
        "selected": {"mode": "replay", "cutoff_time": "2026-08-01T08:00:00+08:00"},
        "source_content_hash": "fixture-count-1",
        "anchors": ["SYN-ANCHOR-HIDDEN"],
        "clues": [{"source": "长期医嘱", "text": "截止时点有 2 项在用长期用药医嘱，实际执行情况需另核。"}],
    }
    count_client = Fake(
        lambda _: {
            "additions": [{"text": "需核对检查清单？", "reason": "依据数量", "fact_ids": ["C1"]}],
            "refinements": [],
            "departments": [{"text": "内科", "reason": "依据数量", "fact_ids": ["C1"]}],
        }
    )

    async def ask_count(identity=SCOPE):
        return await suggestions.suggest(
            prepared=count_data, discussion_points=[], identity=identity, client=count_client
        )

    r1 = await ask_count()
    r1["additions"].clear()
    assert (await ask_count())["additions"] and len(count_client.calls) == 1
    await ask_count(identity=replace(SCOPE, binding_key="changed"))
    count_data["selected"]["cutoff_time"] = "2026-07-30T08:00:00+08:00"
    await ask_count()
    count_data["source_content_hash"] = "fixture-count-2"
    await ask_count()
    assert len(count_client.calls) == 4 and "SYN-ANCHOR-HIDDEN" not in repr(count_client.calls)
    assert all(
        s not in repr(suggestions.SUGGESTION_CACHE._entries) for s in ("医生拟题", "既往检查结果", "SYN-BAD")
    )


@pytest.mark.parametrize("ref,index", [("C99", 0), ("C1", 0)])
@pytest.mark.asyncio
async def test_suggestion_invalid_citation_or_invented_question_index_is_rejected(ref, index):
    row = {"text": "合成建议", "reason": "合成理由", "fact_ids": [ref], "index": index}
    c = Fake(lambda _: {"additions": [], "refinements": [row], "departments": []})
    with pytest.raises(privacy.ModelFailure):
        await suggestions.suggest(prepared=prepared(), discussion_points=[], identity=SCOPE, client=c)
    assert len(c.calls) == 1 and not suggestions.SUGGESTION_CACHE._entries


@pytest.mark.asyncio
async def test_preflight_blocked_before_first_batch_can_be_dispatched():
    c = Fake()
    hidden = "文" * 4999 + "合成甲" + "资料"
    with pytest.raises(privacy.PrivacyBlocked):
        await extraction.extract_facts(snapshot("安全文书", hidden), identity=SCOPE, client=c)
    assert not c.calls


@pytest.mark.asyncio
async def test_whole_document_validation_preserves_negation_across_segment_boundary():
    def response(payload):
        return {
            "segments": [
                dict(
                    segment_id=s["segment_id"], facts=[{"quote": "胸闷"}] if s["segment_id"] == "D1.2" else []
                )
                for s in payload["segments"]
            ]
        }

    c = Fake(response)
    with pytest.raises(extraction.ExtractionFailed):
        await extraction.extract_facts(snapshot("文" * 4998 + "未见胸闷。"), identity=SCOPE, client=c)
    assert len(c.calls) == 2


@pytest.mark.asyncio
async def test_out_of_scope_document_fails_closed_before_cache_or_model():
    c = Fake()
    snap = snapshot("结果。")
    await extraction.extract_facts(snap, identity=SCOPE, client=c)
    snap.documents[0]["dt"] = NOW
    with pytest.raises(extraction.ExtractionFailed):
        await extraction.extract_facts(snap, identity=SCOPE, client=c)
    assert len(c.calls) == 1


@pytest.mark.asyncio
async def test_structured_lab_numeric_reference_range_and_comma_patient_intro_privacy():
    # 1. 结构化检验纯数值区间（如尿肌酐 2550-20000）不得被误判为 7 位电话/编号；非纯数值电话仍须严拦。
    c = Fake(lambda _: {"ok": True})
    res = await privacy.call_json(
        "draft",
        {"labs": [{"item_name": "尿肌酐测定", "value": "10651.60", "unit": "umol/L", "reference_range": "2550-20000"}]},
        SCOPE,
        client=c,
    )
    assert res == {"ok": True} and len(c.calls) == 1
    with pytest.raises(privacy.PrivacyBlocked):
        privacy._assert_no_private_residue({"reference_range": "13812345678"})
    with pytest.raises(privacy.PrivacyBlocked):
        privacy._assert_no_private_residue({"reference_range": "联系电话：合成甲"})
    # 2. 中文查房句式“患者，<姓名>，70岁，女”须正常脱敏放行，且脱敏后零身份残留。
    safe = privacy.preflight_document("上级医师查房指出：患者，合成甲，70岁，女，因腹痛入院。", privacy.identities(SCOPE))
    assert "合成甲" not in safe and "[患者姓名已脱敏]" in safe


@pytest.mark.asyncio
async def test_batch_capped_at_4_and_single_segment_unwrapped_json_accepted():
    # 1. 9 篇短文书按每批最多 4 段切分为 3 批（4+4+1），避免单批塞入 9-10 篇导致截断/超时。
    c = Fake()
    snap = snapshot(*(f"第{i}篇查房记录：病情稳定。" for i in range(1, 10)))
    fs = await extraction.extract_facts(snap, identity=SCOPE, client=c)
    assert len(fs.facts) == 9
    assert sorted(len(payload["segments"]) for payload, _ in c.calls) == [1, 4, 4]

    # 2. 单段请求省略外层 segments 包装时可正常解析；segment_id 不匹配仍严格拦截。
    c2 = Fake(lambda p: {"segment_id": p["segments"][0]["segment_id"], "facts": [{"category": "诊断", "quote": "右肺结节"}]})
    fs2 = await extraction.extract_facts(snapshot("胸部CT提示右肺结节。"), identity=SCOPE, client=c2)
    assert [f["quote"] for f in fs2.facts] == ["右肺结节"]

    extraction.FACT_CACHE.clear()
    c3 = Fake(lambda _: {"segment_id": "D9.1", "facts": [{"category": "诊断", "quote": "右肺结节"}]})
    with pytest.raises(extraction.ExtractionFailed):
        await extraction.extract_facts(snapshot("胸部CT提示右肺结节。"), identity=SCOPE, client=c3)


def test_r5_time_resolution_category_independent_and_preserves_dual_unit_ranges():
    """PR #214 R5：时间识别严格独立于 AI 事实分类，且完整保留双侧带单位区间（绝不提前截断成精确日期）。"""
    from datetime import date
    from app.services.mdt_material.snapshot import build_snapshot
    from app.services.mdt_material.sources import SourceSet
    from app.services.mdt_material.validation import validate_draft

    adm_dt = datetime(2026, 7, 15, 8, 0, 0)
    doc_date = date(2026, 7, 17)

    # 1. 同一句病历原文在所有事实类别下必须得出完全相同的时间判定结果
    for quote, expected in (
        ("入院前3天确诊高血压病", {"date": "2026-07-12", "record_date": "2026-07-17", "relative_time": "入院前3天"}),
        ("入院前3天心内科会诊建议暂缓手术", {"date": "2026-07-12", "record_date": "2026-07-17", "relative_time": "入院前3天"}),
        ("2026-07-12 确诊高血压病", {"date": "2026-07-12", "record_date": "2026-07-17", "relative_time": ""}),
        ("入院当天确诊高血压病", {"date": "2026-07-15", "record_date": "2026-07-17", "relative_time": ""}),
    ):
        for cat in extraction._CATEGORIES:
            got = extraction._resolve_fact_time_info(doc_date, quote, 0, quote, cat, adm_dt)
            assert got == expected, (quote, cat, got)

    # 2. 双侧带单位区间、跨单位区间、序数区间及回溯区间均完整保留原文，绝不截断为单日
    for span, suffix in (
        ("入院前3至5天", "开始服药"),
        ("入院前3天至5天", "开始服药"),
        ("入院前 3 天至 5 天", "开始服药"),
        ("入院前3天到1周", "开始服药"),
        ("入院前1周至2周", "开始服药"),
        ("入院第3天至第5天", "复查CT"),
        ("入院前3天-5天", "开始服药"),
        ("入院前3天半", "开始服药"),
        ("3天至5天前", "开始服药"),
    ):
        quote = span + suffix
        for cat in ("治疗用药", "诊断", "会诊意见", "其他"):
            got = extraction._resolve_fact_time_info(doc_date, quote, 0, quote, cat, adm_dt)
            assert got == {"date": "", "record_date": "2026-07-17", "relative_time": span}, (quote, cat, got)

    # 3. 联动校验器：错误采用落款日或截断单日均触发 hard_conflict 阻断
    sources = SourceSet({"lab": "present", "exam": "empty", "drug_order": "empty"}, labs=[], exams=[], orders=[], binding_key="syn")
    for cat, quote, wrong_claim in (
        ("诊断", "入院前3天确诊高血压病", "2026-07-17确诊高血压病"),
        ("会诊意见", "入院前3天心内科会诊建议暂缓手术", "2026-07-17心内科会诊建议暂缓手术"),
        ("治疗用药", "入院前3天至5天开始服药", "2026-07-12开始服药"),
    ):
        times = extraction._resolve_fact_time_info(doc_date, quote, 0, quote, cat, adm_dt)
        snap = build_snapshot(
            [dict(document_id="D1", document_type="daily_course_record", record_time="2026-07-17 17:00:00", content=quote)],
            {"admission_time": "2026-07-15 08:00:00"},
            now=datetime(2026, 7, 31),
        )
        fact = dict(
            category=cat,
            document_id="D1",
            fact_id="F001",
            quote=quote,
            text=quote,
            start=0,
            end=len(quote),
            **{k: v for k, v in times.items() if v or k == "date"},
        )
        res = validate_draft(
            {"course": [dict(block_id="b-course-1", text=wrong_claim, inferred=True, fact_ids=["F001"])]},
            snapshot=snap,
            sources=sources,
            facts=[fact],
            nominations={"rules": [], "anomalies": []},
        )["course"][0]
        assert res["review_status"] == "hard_conflict", (cat, quote, times, res)
