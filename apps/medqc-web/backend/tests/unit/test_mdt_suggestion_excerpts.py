"""建议阶段仅在已授权快照上按句摘录。所有病例、标识及模型返回均为合成。"""

from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import Request, Response

from app.routers import mdt_materials as api
from app.schemas.mdt_material import PreparedCase
from app.services.mdt_material import privacy, suggestions
from app.services.mdt_material.clues import prepare_case
from app.services.mdt_material.snapshot import build_snapshot
from app.services.mdt_material.sources import SourceSet
from tests.unit.test_mdt_extraction import Fake, SCOPE


def material(change, opinion):
    registration = {"admission_time": "2026-08-01 08:00", "discharge_time": "2026-08-09 08:00"}

    def note(hour, content, kind="daily_course_record"):
        return {
            "document_id": f"SYN-DOC-{hour}",
            "document_title": "SYN-PRIVATE-TITLE",
            "document_type": kind,
            "record_time": f"2026-08-{hour}:00",
            "content": content,
        }

    docs = [
        note("02 08", f"姓名：合成甲。{opinion}。无关内容。", "consultation_record"),
        note("03 07", "新发超出窗口。"),
        note("03 08", f"电话：13800000000。{change}。无关内容。"),
        note("05 08", "新发非病程内容。", "admission_record"),
        note("05 09", "会诊意见：同组会诊。", "consultation_record"),
        note("06 06", "已转述会诊意见，新发会诊答案。"),
        note("06 08", "会诊意见：本次答案。", "consultation_record"),
        note("06 09", "新发未来情况。"),
    ]
    snap = build_snapshot(docs, registration, now=datetime(2026, 8, 10))
    prepared = prepare_case(
        identity={},
        registration=registration,
        snap=snap,
        sources=SourceSet({}, [], [], [], ""),
        qc_result=None,
    ).model_dump(mode="json")
    return dict(snapshot=snap, prepared=prepared, discussion_points=[], identity=SCOPE)


def cite(payload):
    refs = [row["fact_id"] for row in payload["clues"]]
    return {
        "additions": [{"text": "合成问题", "reason": "合成理由", "fact_ids": refs}],
        "refinements": [],
        "departments": [],
    }


def test_suggestion_excerpts_distinguish_same_counts_and_locate_without_source_ids(monkeypatch):
    suggestions.SUGGESTION_CACHE.clear()
    client = Fake(cite)
    owner = dict(source_id="offline", actor_id="doctor")
    monkeypatch.setattr(api, "_access", lambda *args: ({}, set(), owner))
    monkeypatch.setattr(api, "reauthorize", lambda *args: None)
    monkeypatch.setattr(api.context, "model_client", lambda: client)
    request = Request({"type": "http"})
    body = SimpleNamespace(discussion_points=[])

    def ask():
        return api.suggestions(request, Response(), body, {})["data"]

    first = material("新发胸闷", "会诊意见：考虑甲型异常")
    second = material("新发咳嗽", "会诊意见：考虑乙型异常")
    assert first["prepared"]["clues"] == second["prepared"]["clues"]
    for item, change, opinion in (
        (first, "新发胸闷", "甲型异常"),
        (second, "新发咳嗽", "乙型异常"),
    ):
        ctx = SimpleNamespace(
            prepared=PreparedCase.model_validate(item["prepared"]), snapshot=item["snapshot"], privacy=SCOPE
        )
        monkeypatch.setattr(api.context, "revalidate", lambda *args, **kwargs: ctx)
        result = ask()
        assert result == ask()
        sources = result["additions"][0]["sources"]
        prompt = client.calls[-1][0]
        for text in (change, opinion):
            assert text not in repr(item["prepared"])
            assert text in repr(prompt) and text not in repr(suggestions.SUGGESTION_CACHE._entries)
            assert any(text in src and "第2句" in src and "2026-08-" in src for src in sources)
        for marker in (
            "SYN-",
            "合成甲",
            "13800000000",
            "无关内容",
            "超出窗口",
            "非病程",
            "同组",
            "答案",
            "未来",
        ):
            assert marker not in repr((prompt, sources))
    # E2：含动态病程/会诊摘录的建议请求一律跳过内存缓存，避免短文本复用或残留。
    assert len(client.calls) == 4
    assert not suggestions.SUGGESTION_CACHE._entries


@pytest.mark.asyncio
async def test_suggestion_excerpts_skip_unsafe_or_oversized_sentences_and_block_residual_identity():
    suggestions.SUGGESTION_CACHE.clear()
    client = Fake(cite)
    item = material("新发不适，电话：13800000000", "会诊意见：" + "不宜截断" * 50 + "阴性")
    await suggestions.suggest(**item, client=client)
    clues = client.calls[0][0]["clues"]
    assert "新发不适" not in repr(clues) and "不宜截断" not in repr(clues)
    assert "份文书" in repr(clues) and "份既往会诊" in repr(clues)
    with pytest.raises(privacy.PrivacyBlocked):
        await suggestions.suggest(
            **material(r"新发异常。\u5408\u6210\u7532", "会诊意见：合成异常"), client=client
        )
    assert len(client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["未见\n新发胸痛", "近一周未见\r\n新发病灶"])
async def test_suggestion_excerpts_preserve_negation_across_line_wraps(change):
    suggestions.SUGGESTION_CACHE.clear()
    client = Fake(cite)
    result = await suggestions.suggest(**material(change, "会诊意见：考虑异常"), client=client)
    clues = client.calls[0][0]["clues"]
    sources = result["additions"][0]["sources"]
    assert any(row["text"] == change + "。" for row in clues)
    assert any(src.endswith(change + "。") for src in sources)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "private",
    [
        "病案号：AE1234",
        "病案 No. A-12345",
        "住院流水号：XY123",
        "住于合成县合成村三组",
        "家住合成大道123号",
        "病 案\n号：ＡＥ１２３４",
        "现居合成小区三栋",
        "门诊编号：QX321",
    ],
)
async def test_suggestion_excerpts_skip_whole_sentence_with_unregistered_identifiers(private):
    suggestions.SUGGESTION_CACHE.clear()
    client = Fake(cite)
    item = material(f"新发胸闷，{private}", f"会诊意见：考虑甲病，{private}")
    item["prepared"]["clues"].append({"source": "检查报告", "text": f"合成描述，{private}"})
    result = await suggestions.suggest(**item, client=client)
    clues = client.calls[0][0]["clues"]
    sources = result["additions"][0]["sources"]
    assert "份文书" in repr(clues) and "份既往会诊" in repr(clues)
    for text in (private, "胸闷", "甲病", "合成描述"):
        assert text not in repr((clues, sources, suggestions.SUGGESTION_CACHE._entries))


@pytest.mark.asyncio
async def test_suggestions_filter_out_treatment_directives_and_keep_neutral_questions():
    suggestions.SUGGESTION_CACHE.clear()

    def mixed(payload):
        refs = [payload["clues"][0]["fact_id"]]
        return {
            "additions": [
                {"text": "建议：停用丙药", "reason": "合成理由", "fact_ids": refs},
                {"text": "建议将丙药停用", "reason": "合成理由", "fact_ids": refs},
                {"text": "是否需要停用丙药？", "reason": "建\u200b议换用甲药", "fact_ids": refs},
                {"text": "讨论是否调整抗凝方案", "reason": "核对出血风险与既往会诊记录", "fact_ids": refs},
            ],
            "refinements": [],
            "departments": [
                {"text": "建议停用丙药", "reason": "合成理由", "fact_ids": refs},
                {"text": "心内科", "reason": "评估心血管与抗凝风险", "fact_ids": refs},
            ],
        }

    result = await suggestions.suggest(**material("新发胸闷", "会诊意见：考虑异常"), client=Fake(mixed))
    assert [row["text"] for row in result["additions"]] == ["讨论是否调整抗凝方案"]
    assert [row["text"] for row in result["departments"]] == ["心内科"]


@pytest.mark.asyncio
async def test_suggestion_cache_does_not_store_echoed_clinical_excerpts():
    suggestions.SUGGESTION_CACHE.clear()
    sample = "未见\n新发胸痛"

    def echo(payload):
        out = cite(payload)
        row = next(c for c in payload["clues"] if "新发" in c["text"])
        out["additions"][0]["reason"] = row["text"]
        return out

    result = await suggestions.suggest(**material(sample, "会诊意见：考虑合成情况"), client=Fake(echo))
    assert result["additions"]
    assert sample not in repr(suggestions.SUGGESTION_CACHE._entries)
    assert "新发胸痛" not in repr(suggestions.SUGGESTION_CACHE._entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("echo_text", ["新发胸闷并持续至今，活动时伴有气短。", "新发胸闷并持续至今"])
async def test_suggestion_cache_skips_half_clause_excerpt_echo(echo_text):
    suggestions.SUGGESTION_CACHE.clear()
    full = "新发胸闷并持续至今，活动时伴有气短。"

    def echo(payload):
        out = cite(payload)
        out["additions"][0]["reason"] = echo_text
        return out

    client = Fake(echo)
    await suggestions.suggest(**material(full, "会诊意见：考虑合成异常"), client=client)
    assert full in str(client.calls[0][0]["clues"])
    assert echo_text not in repr(suggestions.SUGGESTION_CACHE._entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["report", "question"])
async def test_suggestion_cache_skips_echoed_report_or_doctor_question(source):
    suggestions.SUGGESTION_CACHE.clear()
    text = "合成双侧局灶斑片影需要比较前次变化"
    item = material("新发胸闷", "会诊意见：考虑合成异常")
    if source == "report":
        item["prepared"]["clues"].insert(0, {"source": "检查报告", "text": text})
    else:
        item["discussion_points"] = [text]

    def echo(payload):
        out = cite(payload)
        out["additions"][0].update(reason=text, fact_ids=["C1"])
        return out

    client = Fake(echo)
    for _ in range(2):
        res = await suggestions.suggest(**item, client=client)
    assert res["additions"][0]["reason"] == text
    assert len(client.calls) == 2
    assert text not in repr(suggestions.SUGGESTION_CACHE._entries)
