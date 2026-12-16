"""只用合成稿和固定的逐要点评分，不加载应用、模型或病例。"""

import pytest

from tests.mdt_support.evaluation import (
    PointRating,
    ScoredBlock,
    pending_ratio,
    review_text,
    score_coverage,
    score_review,
)


def test_pending_ratio_includes_citation_and_directive_even_without_text_markers():
    citation = ScoredBlock("c", "合成引文。", ("citation_unverified",))
    directive = ScoredBlock("d", "合成指令。", ("directive_unverified",))
    ok = ScoredBlock("ok", "已核实。")

    assert pending_ratio([citation, directive, ok]) == 2 / 3


def test_pending_counts_sentences_once_and_unread_anomalies_separately():
    blocks = [
        ScoredBlock("n", "合成数值。", ("number_unverified",)),
        ScoredBlock("w", "合成措辞。", ("wording_unverified",)),
        ScoredBlock("both", "合成数值和措辞。", ("number_unverified", "wording_unverified")),
        ScoredBlock("resolved", "原文中保留“待确认”字样，问题已解决。"),
    ]

    result = score_review(blocks, unread_anomaly_ids=["a1", "a1", "a2"])

    assert (result.pending_count, result.block_count, result.unread_anomaly_count) == (3, 4, 2)
    assert result.ratio == 0.75


def test_unknown_issue_cannot_silently_change_pending_ratio():
    with pytest.raises(ValueError):
        pending_ratio([ScoredBlock("x", "正文。", ("unread_anomaly",))])


@pytest.mark.parametrize("ids", ["A01", [" "], [None]])
def test_invalid_alert_list_is_not_counted_as_unread(ids):
    with pytest.raises(ValueError):
        score_review([ScoredBlock("a", "正文。")], unread_anomaly_ids=ids)


DRAFT = [
    ScoredBlock("a", "甲项已复查。"),
    ScoredBlock("b", "乙项待补。", ("citation_unverified",)),
    ScoredBlock("empty", " \t\n", ("number_unverified",)),
    ScoredBlock("a", "改写前的旧句。", ("wording_unverified",), visible=False),
    ScoredBlock("lab", "未进入材料的检查全文。", visible=False),
    ScoredBlock("order", "未进入材料的医嘱。", visible=False),
    ScoredBlock("anchor", "回放对照答案。", visible=False),
]


def test_only_final_visible_sentences_reach_the_reviewer_and_denominator():
    assert review_text(DRAFT) == {"a": "甲项已复查。", "b": "乙项待补。"}
    assert pending_ratio(DRAFT) == 0.5


@pytest.mark.parametrize("blocks", [[], DRAFT[2:]])
def test_empty_draft_has_no_score_even_if_every_point_is_marked_missed(blocks):
    assert pending_ratio(blocks) is None
    assert score_coverage(blocks, ["p"], [PointRating("p", "missed")]).ratio is None


@pytest.mark.parametrize("block_id", [" ", "a"])
def test_ambiguous_or_blank_visible_block_id_is_not_a_locator(block_id):
    with pytest.raises(ValueError):
        review_text([*DRAFT, ScoredBlock(block_id, "另一句。")])


@pytest.mark.parametrize(
    ("rating", "expected"),
    [
        (PointRating("p", "covered", ("a",)), 1.0),
        (PointRating("p", "partial", ("a",)), 0.5),
        (PointRating("p", "missed"), 0.0),
    ],
)
def test_coverage_weights_and_explicit_miss_are_distinct_from_missing(rating, expected):
    assert score_coverage(DRAFT, ["p"], [rating]).ratio == expected


def test_coverage_scores_each_reference_point_once_regardless_of_evidence_count():
    ratings = [
        PointRating("p3", "missed"),
        PointRating("p1", "covered", ("a", "b")),
        PointRating("p2", "partial", ("b",)),
    ]

    score = score_coverage(DRAFT, ["p1", "p2", "p3"], ratings)

    assert score.ratio == 0.5
    assert not score.missing_ids and not score.invalid_ids


def test_missing_rating_is_reported_instead_of_shrinking_the_denominator():
    score = score_coverage(DRAFT, ["p1", "p2"], [PointRating("p1", "covered", ("a",))])

    assert score.ratio is None
    assert score.missing_ids == {"p2"}


@pytest.mark.parametrize(
    "bad_rating",
    [
        PointRating("p", "covered"),
        PointRating("p", "partial"),
        PointRating("p", "covered", ("a", "unknown")),
        PointRating("p", "covered", "ab"),  # 单个字符串不能拆成两个有效 ID
        PointRating("p", "partial", ("empty",)),
        PointRating("p", "covered", ("lab",)),
        PointRating("p", "covered", ("anchor",)),
        PointRating("p", "missed", ("order",)),
        PointRating("p", "unrated", ("a",)),
    ],
)
def test_every_evidence_id_must_resolve_and_verdict_must_be_known(bad_rating):
    score = score_coverage(DRAFT, ["p"], [bad_rating])
    assert score.ratio is None
    assert score.invalid_ids == {"p"}


@pytest.mark.parametrize("extra", [PointRating("p", "missed"), PointRating("other", "missed")])
def test_repeated_or_unexpected_ratings_invalidate_the_result(extra):
    score = score_coverage(DRAFT, ["p"], [PointRating("p", "covered", ("a",)), extra])
    assert score.ratio is None
    assert score.invalid_ids == {extra.point_id}


def test_no_reference_points_is_unscorable():
    assert score_coverage(DRAFT, [], []).ratio is None


@pytest.mark.parametrize("point_ids", [["p", "p"], [" "], "ab"])
def test_invalid_reference_list_cannot_be_silently_deduplicated(point_ids):
    with pytest.raises(ValueError):
        score_coverage(DRAFT, point_ids, [])
