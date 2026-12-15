"""阶段 0 的单份材料计分。独立评审判定语义，此处只核对可定位性和计分。"""

from collections.abc import Sequence
from dataclasses import dataclass


_UNRESOLVED = {
    "citation_unverified",
    "number_unverified",
    "wording_unverified",
    "directive_unverified",
}
_WEIGHTS = {"covered": 1.0, "partial": 0.5, "missed": 0.0}


@dataclass(frozen=True)
class ScoredBlock:
    """每句一条。visible 指出现在最终送审正文中，已解决的问题不放入 unresolved。"""

    block_id: str
    text: str
    unresolved: tuple[str, ...] = ()
    visible: bool = True


@dataclass(frozen=True)
class ReviewScore:
    pending_count: int
    block_count: int
    unread_anomaly_count: int

    @property
    def ratio(self) -> float | None:
        return self.pending_count / self.block_count if self.block_count else None


@dataclass(frozen=True)
class PointRating:
    """独立评审逐要点给出判定，并用送审稿的句块 ID 定位证据。"""

    point_id: str
    verdict: str
    block_ids: Sequence[str] = ()


@dataclass(frozen=True)
class CoverageScore:
    ratio: float | None
    missing_ids: frozenset[str]
    invalid_ids: frozenset[str]


def _visible_blocks(blocks: Sequence[ScoredBlock]) -> dict[str, ScoredBlock]:
    visible = {}
    for block in blocks:
        if not block.visible or not block.text.strip():
            continue
        if not block.block_id.strip() or block.block_id in visible:
            raise ValueError("送审稿的句块 ID 不能为空或重复")
        visible[block.block_id] = block
    return visible


def review_text(blocks: Sequence[ScoredBlock]) -> dict[str, str]:
    """评分输入只含可见句块 ID 和正文，不附带校验状态、源表或回放对照。"""
    return {key: block.text for key, block in _visible_blocks(blocks).items()}


def score_review(
    blocks: Sequence[ScoredBlock], *, unread_anomaly_ids: Sequence[str] = ()
) -> ReviewScore:
    if isinstance(unread_anomaly_ids, str) or any(
        not isinstance(key, str) or not key.strip() for key in unread_anomaly_ids
    ):
        raise ValueError("未阅异常须逐项提供非空 ID")
    visible = _visible_blocks(blocks)
    pending = 0
    for block in visible.values():
        if not _UNRESOLVED.issuperset(block.unresolved):
            raise ValueError("存在未知的未解决项")
        if block.unresolved:
            pending += 1
    return ReviewScore(pending, len(visible), len(set(unread_anomaly_ids)))


def pending_ratio(blocks: Sequence[ScoredBlock]) -> float | None:
    return score_review(blocks).ratio


def score_coverage(
    blocks: Sequence[ScoredBlock], point_ids: Sequence[str], ratings: Sequence[PointRating]
) -> CoverageScore:
    """按固定参考清单计分。空稿、空清单、缺评或无效评判均不出覆盖率。"""
    visible = review_text(blocks)
    if isinstance(point_ids, str):
        raise ValueError("参考要点 ID 必须逐项提供")
    expected = set(point_ids)
    if len(expected) != len(point_ids) or any(not key.strip() for key in expected):
        raise ValueError("参考要点 ID 不能为空或重复")

    seen = set()
    invalid = set()
    total = 0.0
    for rating in ratings:
        key = rating.point_id
        weight = _WEIGHTS.get(rating.verdict)
        if (
            key not in expected
            or key in seen
            or weight is None
            or not isinstance(rating.block_ids, (tuple, list))
            or (weight > 0 and not rating.block_ids)
            or any(not isinstance(b, str) or b not in visible for b in rating.block_ids)
        ):
            invalid.add(key)
        else:
            total += weight
        seen.add(key)

    missing = expected - seen
    ratio = None
    if visible and expected and not missing and not invalid:
        ratio = total / len(expected)
    return CoverageScore(ratio, frozenset(missing), frozenset(invalid))
