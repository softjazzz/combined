"""检查报告专用观测归并；不改变业务键、原值或投递协议。"""

from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from medqc_ingest.domain import ErrorKind, IngestError, RawRecord, canonical_json, denormalize

POLICY = "exam-equivalent-observations-v1"
INTERFACE = "web.exam_item_report"
AUDIT_FIELDS = ("last_modified_datetime", "update_time")
ALLOWED_VARIATIONS = frozenset((*AUDIT_FIELDS, "mage_id"))


@dataclass(frozen=True)
class ExamSelection:
    ordinal: int
    record: RawRecord
    observation_count: int


def _clock(record: RawRecord) -> tuple[datetime, datetime]:
    clocks = []
    for field in AUDIT_FIELDS:
        text = denormalize(record.payload.get(field))
        try:
            # 纯日期、占位值、缺值不能用于确定版本先后；不制造午夜。
            if not isinstance(text, str) or len(text.strip()) <= 10:
                raise ValueError
            value = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
            if not 1900 <= value.year <= 2100:
                raise ValueError
            if value.tzinfo is None:
                value = value.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            clocks.append(value.astimezone(timezone.utc))
        except (ValueError, TypeError):
            raise IngestError(ErrorKind.KEY, "exam_duplicate_order_unproven") from None
    return clocks[0], clocks[1]


class ExamObservations:
    def __init__(self) -> None:
        self.groups: dict[str, dict[str, tuple[int, RawRecord]]] = {}
        self.counts: dict[str, int] = {}
        self.total = 0
        self.frequencies: dict[tuple[str, str], int] = {}

    def extend(self, records: list[RawRecord]) -> None:
        for record in records:
            self.total += 1
            key = record.source_key_hash
            pair = (key, record.row_hash)
            self.frequencies[pair] = self.frequencies.get(pair, 0) + 1
            group = self.groups.setdefault(key, {})
            group.setdefault(record.row_hash, (self.total, record))
            self.counts[key] = self.counts.get(key, 0) + 1

    def resolve(self) -> list[ExamSelection]:
        result = []
        for key, group in self.groups.items():
            variants = list(group.values())
            if len(variants) == 1:
                ordinal, record = variants[0]
            elif "source_revision" in variants[0][1].payload:
                from medqc_ingest.supply_versions import report_identity, revision

                if len({report_identity(r.payload) for _, r in variants}) != 1:
                    raise IngestError(ErrorKind.KEY, "exam_report_identity_changed")
                numbers = [revision(r.payload.get("source_revision")) for _, r in variants]
                if len(set(numbers)) != len(numbers):
                    raise IngestError(ErrorKind.KEY, "exam_duplicate_clinical_conflict")
                ordinal, record = variants[numbers.index(max(numbers))]
            else:
                # 连同未映射列逐值比较；绝不把所有 raw_only 字段都当作技术元数据。
                fingerprints = {
                    canonical_json(
                        {k: v for k, v in r.payload.items() if k not in ALLOWED_VARIATIONS}
                    )
                    for _, r in variants
                }
                if len(fingerprints) != 1:
                    raise IngestError(ErrorKind.KEY, "exam_duplicate_clinical_conflict")
                ordered = [(ordinal, record, _clock(record)) for ordinal, record in variants]
                # 必须存在唯一实际源行，其两个审计时钟均不早于任何其他行。
                # 交叉时钟、并列但 mage_id 不同均拒绝，不拼接不同源行的最大值。
                winners = [
                    (ordinal, record)
                    for ordinal, record, clocks in ordered
                    if all(
                        all(a >= b for a, b in zip(clocks, other, strict=True))
                        for _, _, other in ordered
                    )
                ]
                if len(winners) != 1:
                    raise IngestError(ErrorKind.KEY, "exam_duplicate_order_unproven")
                ordinal, record = winners[0]
            result.append(ExamSelection(ordinal, record, self.counts[key]))
        return result
