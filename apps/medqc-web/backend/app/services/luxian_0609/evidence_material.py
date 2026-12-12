"""LX0609 请求内证据材料仓。

材料仓与可安全序列化的 :class:`Luxian0609EvidenceSnapshot` 分离：前者只在
一次请求内向规则族提供已读取的白名单行，后者才允许进入指纹和安全 trace。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence as SequenceABC
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Mapping
from uuid import UUID

from .evidence_snapshot import Luxian0609EvidenceSnapshot, SourceCompleteness
from .source_evidence_reader import (
    SnapshotSourceRows,
    canonical_source_evidence,
    digest_source_evidence,
)
from .source_manifest import QueryStatus


class EvidenceMaterialUnavailable(Exception):
    """所需来源没有可消费的完整请求内材料。"""


class EvidenceMaterialTruncated(EvidenceMaterialUnavailable):
    """来源读取成功但超过请求内上限，不能据截断材料作完整判断。"""


def build_material_document_refs(
    source_key: str,
    rows: tuple[Mapping[str, Any], ...],
) -> tuple[str, ...]:
    return tuple(
        document_ref
        for document_ref, _ in _build_material_document_rows(source_key, rows)
    )


def _build_material_document_rows(
    source_key: str,
    rows: tuple[Mapping[str, Any], ...],
) -> tuple[tuple[str, Mapping[str, Any]], ...]:
    """按既有文书摘要顺序配对原始行，重复正文以 occurrence 区分。"""

    materials = sorted(
        ((canonical_source_evidence(dict(row)), row) for row in rows),
        key=lambda item: item[0],
    )
    occurrences: Counter[str] = Counter()
    document_rows: list[tuple[str, Mapping[str, Any]]] = []
    for material, row in materials:
        ordinal = occurrences[material]
        occurrences[material] += 1
        document_rows.append(
            (
                digest_source_evidence(
                    {
                        "material": material,
                        "occurrence": ordinal,
                        "source_key": source_key,
                    }
                ),
                row,
            )
        )
    return tuple(document_rows)


def _is_recursively_cache_safe(value: Any) -> bool:
    """仅允许不会在 snapshot 创建后被原地改写的行值进入缓存。"""

    if type(value) in (
        type(None),
        bool,
        int,
        float,
        str,
        bytes,
        date,
        datetime,
        time,
        Decimal,
        UUID,
    ):
        return True
    if type(value) is tuple:
        return all(_is_recursively_cache_safe(item) for item in value)
    if type(value) is MappingProxyType:
        return all(
            _is_recursively_cache_safe(key)
            and _is_recursively_cache_safe(item)
            for key, item in value.items()
        )
    return False


def _source_rows_are_cache_safe(rows: tuple[Mapping[str, Any], ...]) -> bool:
    """只复用顶层和嵌套层均不可变的 ``SnapshotSourceRows``。"""

    return all(
        type(row) is MappingProxyType and _is_recursively_cache_safe(row)
        for row in rows
    )


def _material_is_owned_immutable(material: SnapshotSourceRows) -> bool:
    """仅对经 ``SnapshotSourceRows.create()`` 证明行、嵌套值与范围均独占不可变的来源启用缓存。"""

    return bool(getattr(material, "_owned_immutable", False))


def build_material_snapshot_ref(
    *,
    source_key: str,
    query_version: str,
    query_state: QueryStatus,
    completeness: SourceCompleteness,
    document_refs: tuple[str, ...],
    material_scope: Mapping[str, Any] | None = None,
) -> str:
    from ..case_material_snapshot import encode
    return "sha256:" + digest_source_evidence(
        {
            "completeness": completeness.value,
            "document_refs": document_refs,
            "query_state": query_state.value,
            "query_version": query_version,
            "source_key": source_key,
            **({"material_scope": encode(material_scope)} if material_scope is not None else {}),
        }
    )


@dataclass(frozen=True, repr=False)
class Luxian0609EvidenceMaterialStore:
    """与一个 snapshot 绑定的内部只读材料；禁止客户序列化。"""

    snapshot_hash: str
    _sources: Mapping[str, SnapshotSourceRows] = field(repr=False)
    _document_rows_cache: Mapping[
        str, tuple[tuple[str, Mapping[str, Any]], ...]
    ] = field(
        default_factory=lambda: MappingProxyType({}),
        init=False,
        repr=False,
        compare=False,
    )
    _origin_snapshot: Luxian0609EvidenceSnapshot | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )
    _verified_origin_sources: frozenset[str] = field(
        default_factory=frozenset,
        init=False,
        repr=False,
        compare=False,
    )
    _doc_ref_to_source_keys: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({}),
        init=False,
        repr=False,
        compare=False,
    )
    _identity_rows_cache: dict[
        tuple[str, tuple[str, ...]], Mapping[str, tuple[Mapping[str, object], ...]]
    ] = field(
        default_factory=dict,
        init=False,
        repr=False,
        compare=False,
    )
    _identity_doc_refs_cache: dict[
        tuple[str, tuple[str, ...]], Mapping[str, frozenset[str]]
    ] = field(
        default_factory=dict,
        init=False,
        repr=False,
        compare=False,
    )

    @classmethod
    def create(
        cls,
        *,
        snapshot: Luxian0609EvidenceSnapshot,
        sources: Mapping[str, SnapshotSourceRows],
    ) -> "Luxian0609EvidenceMaterialStore":
        if not isinstance(snapshot, Luxian0609EvidenceSnapshot):
            raise TypeError("snapshot must be Luxian0609EvidenceSnapshot")
        if not isinstance(sources, Mapping):
            raise TypeError("sources must be a mapping")
        observation_by_source = {
            item.source_key: item for item in snapshot.observations
        }
        frozen: dict[str, SnapshotSourceRows] = {}
        document_rows_by_source: dict[
            str, tuple[tuple[str, Mapping[str, Any]], ...]
        ] = {}
        verified_origin_sources: set[str] = set()
        ref_to_sources: dict[str, set[str]] = {}
        snapshot_doc_refs = snapshot.document_refs
        for raw_source_key, material in sources.items():
            source_key = str(raw_source_key or "").strip().lower()
            observation = observation_by_source.get(source_key)
            if (
                not source_key
                or not isinstance(material, SnapshotSourceRows)
                or material.source_key != source_key
                or observation is None
                or observation.query_state
                not in (QueryStatus.AVAILABLE, QueryStatus.EMPTY)
                or observation.record_count != len(material.rows)
            ):
                raise ValueError("material source does not match snapshot")
            expected_completeness = (
                SourceCompleteness.TRUNCATED
                if material.truncated
                else SourceCompleteness.COMPLETE
            )
            if observation.completeness is not expected_completeness:
                raise ValueError("material completeness does not match snapshot")
            document_rows = _build_material_document_rows(
                source_key, material.rows
            )
            document_refs = tuple(item[0] for item in document_rows)
            expected_snapshot_ref = build_material_snapshot_ref(
                source_key=source_key,
                query_version=observation.query_version,
                query_state=observation.query_state,
                completeness=observation.completeness,
                document_refs=document_refs,
                material_scope=material.material_scope,
            )
            if observation.snapshot_ref != expected_snapshot_ref:
                raise ValueError("material rows do not match snapshot identity")
            frozen[source_key] = material
            if _material_is_owned_immutable(material):
                document_rows_by_source[source_key] = document_rows
                if not document_refs or set(document_refs).issubset(snapshot_doc_refs):
                    verified_origin_sources.add(source_key)
                    for ref in document_refs:
                        ref_to_sources.setdefault(ref, set()).add(source_key)
        store = cls(
            snapshot_hash=snapshot.snapshot_hash,
            _sources=MappingProxyType(frozen),
        )
        # 仅缓存本次 create 已经以同一 Snapshot 逐源验证过的冻结行。该字段
        # 不参与构造，直接构造的 Store 必须继续在 document_rows 中重算校验。
        object.__setattr__(
            store,
            "_document_rows_cache",
            MappingProxyType(document_rows_by_source),
        )
        object.__setattr__(store, "_origin_snapshot", snapshot)
        object.__setattr__(
            store,
            "_verified_origin_sources",
            frozenset(verified_origin_sources),
        )
        object.__setattr__(
            store,
            "_doc_ref_to_source_keys",
            MappingProxyType({k: frozenset(v) for k, v in ref_to_sources.items()}),
        )
        return store

    def scope(self, source_key: str):
        material = self._sources.get(str(source_key or "").strip().lower())
        return material.material_scope if material is not None else None

    def permits_absence(self, source_key: str) -> bool:
        from .. import case_material_snapshot as case_material

        normalized = str(source_key or "").strip().lower()
        value = self.scope(normalized)
        if value is not None:
            return value.get("can_judge_clinical_absence") is True
        state = case_material.context()
        automatic = state.get("automatic_material") if isinstance(state, Mapping) else None
        if (
            isinstance(automatic, Mapping)
            and automatic.get("coverage_contract") is not None
            and normalized != "evaluation_context.horizon"
        ):
            return False
        return True

    def has_source(self, source_key: str) -> bool:
        return str(source_key or "").strip().lower() in self._sources

    def source(self, source_key: str) -> SnapshotSourceRows:
        normalized = str(source_key or "").strip().lower()
        material = self._sources.get(normalized)
        if material is None:
            raise EvidenceMaterialUnavailable()
        if material.truncated:
            raise EvidenceMaterialTruncated()
        return material

    def rows(self, source_key: str) -> tuple[Mapping[str, object], ...]:
        return self.source(source_key).rows

    def document_rows(
        self,
        source_key: str,
        *,
        snapshot: Luxian0609EvidenceSnapshot,
    ) -> tuple[tuple[str, Mapping[str, object]], ...]:
        """返回经同一 snapshot 证明的 ``(document_ref, 原始行)`` 对。"""

        return self._validated_document_rows(source_key, snapshot=snapshot, require_complete=True)

    def identity_document_rows(
        self, source_key: str, *, snapshot: Luxian0609EvidenceSnapshot,
    ) -> tuple[tuple[str, Mapping[str, object]], ...]:
        """身份检查覆盖全部已冻结行，含截断前缀；不证明临床来源完整。"""

        material = self._sources.get(str(source_key or "").strip().lower())
        if material is None or not material.truncated:
            return self.document_rows(source_key, snapshot=snapshot)
        return self._validated_document_rows(source_key, snapshot=snapshot, require_complete=False)

    def _validated_document_rows(
        self, source_key: str, *, snapshot: Luxian0609EvidenceSnapshot, require_complete: bool,
    ) -> tuple[tuple[str, Mapping[str, object]], ...]:

        if not isinstance(snapshot, Luxian0609EvidenceSnapshot):
            raise TypeError("snapshot must be Luxian0609EvidenceSnapshot")
        if self.snapshot_hash != snapshot.snapshot_hash:
            raise ValueError("material store does not match snapshot")
        normalized = str(source_key or "").strip().lower()
        if not isinstance(self._sources, Mapping):
            raise ValueError("invalid material store")
        material = self._sources.get(normalized)
        if material is None:
            raise EvidenceMaterialUnavailable()
        if (
            not isinstance(material, SnapshotSourceRows)
            or material.source_key != normalized
        ):
            raise ValueError("invalid material source")
        if material.truncated and require_complete:
            raise EvidenceMaterialTruncated()
        if (
            snapshot is self._origin_snapshot
            and normalized in self._verified_origin_sources
        ):
            cached_verified = self._document_rows_cache.get(normalized)
            if cached_verified is not None:
                return cached_verified
        observation = next(
            (
                item
                for item in snapshot.observations
                if item.source_key == normalized
            ),
            None,
        )
        if (
            observation is None
            or observation.query_state
            not in (QueryStatus.AVAILABLE, QueryStatus.EMPTY)
            or observation.completeness is not (
                SourceCompleteness.TRUNCATED if material.truncated else SourceCompleteness.COMPLETE
            )
            or observation.record_count != len(material.rows)
        ):
            raise ValueError("material source does not match snapshot")
        cached_document_rows = self._document_rows_cache.get(normalized)
        document_rows = (
            cached_document_rows
            if cached_document_rows is not None
            else _build_material_document_rows(normalized, material.rows)
        )
        document_refs = tuple(item[0] for item in document_rows)
        expected_snapshot_ref = build_material_snapshot_ref(
            source_key=normalized,
            query_version=observation.query_version,
            query_state=observation.query_state,
            completeness=observation.completeness,
            document_refs=document_refs,
            material_scope=material.material_scope,
        )
        if (
            observation.snapshot_ref != expected_snapshot_ref
            or not set(document_refs).issubset(snapshot.document_refs)
        ):
            raise ValueError("material rows do not match snapshot identity")
        return document_rows

    def source_keys_for_document_refs(
        self,
        document_refs: Collection[str],
        *,
        snapshot: Luxian0609EvidenceSnapshot,
    ) -> frozenset[str] | None:
        """同源快照下按 document_ref O(1) 反查命中的 source_key 集合；无法保证完备时返回 None。"""

        if (
            snapshot is not self._origin_snapshot
            or len(self._verified_origin_sources) != len(self._sources)
        ):
            return None
        matched: set[str] = set()
        ref_map = self._doc_ref_to_source_keys
        for ref in document_refs:
            source_keys = ref_map.get(ref)
            if source_keys:
                matched.update(source_keys)
        return frozenset(matched)

    def rows_matching_identity(
        self,
        source_key: str,
        document_id: str,
        *,
        identity_fields: tuple[str, ...],
    ) -> tuple[Mapping[str, object], ...]:
        """按身份字段集合精确匹配来源行；不可变已冻结来源走 O(1) 惰性索引。"""

        source_rows = self.rows(source_key)
        normalized_id = str(document_id if document_id is not None else "").strip()
        if not normalized_id:
            return ()
        normalized = str(source_key or "").strip().lower()
        if normalized not in self._document_rows_cache:
            return tuple(
                row
                for row in source_rows
                if isinstance(row, Mapping)
                and any(
                    str(row.get(f) if row.get(f) is not None else "").strip() == normalized_id
                    for f in identity_fields
                )
            )
        cache_key = (normalized, identity_fields)
        index = self._identity_rows_cache.get(cache_key)
        if index is None:
            buckets: dict[str, list[Mapping[str, object]]] = {}
            for row in source_rows:
                if not isinstance(row, Mapping):
                    continue
                seen_ids: set[str] = set()
                for f in identity_fields:
                    raw = row.get(f)
                    if raw is None:
                        continue
                    val = str(raw).strip()
                    if val and val not in seen_ids:
                        seen_ids.add(val)
                        buckets.setdefault(val, []).append(row)
            index = MappingProxyType({k: tuple(v) for k, v in buckets.items()})
            self._identity_rows_cache[cache_key] = index
        return index.get(normalized_id, ())

    def document_refs_matching_identity(
        self,
        source_key: str,
        document_id: str,
        *,
        identity_fields: tuple[str, ...],
        snapshot: Luxian0609EvidenceSnapshot,
    ) -> frozenset[str]:
        """按身份字段集合精确匹配同快照下的全部 document_ref；同源不可变快照走 O(1) 惰性索引。"""

        document_rows = self.document_rows(source_key, snapshot=snapshot)
        normalized_id = str(document_id if document_id is not None else "").strip()
        if not normalized_id:
            return frozenset()
        normalized = str(source_key or "").strip().lower()
        if (
            snapshot is not self._origin_snapshot
            or normalized not in self._verified_origin_sources
        ):
            return frozenset(
                reference
                for reference, row in document_rows
                if any(
                    str(row.get(f) if row.get(f) is not None else "").strip() == normalized_id
                    for f in identity_fields
                )
            )
        cache_key = (normalized, identity_fields)
        index = self._identity_doc_refs_cache.get(cache_key)
        if index is None:
            buckets: dict[str, set[str]] = {}
            for reference, row in document_rows:
                if not isinstance(row, Mapping):
                    continue
                for f in identity_fields:
                    raw = row.get(f)
                    if raw is None:
                        continue
                    val = str(raw).strip()
                    if val:
                        buckets.setdefault(val, set()).add(reference)
            index = MappingProxyType({k: frozenset(v) for k, v in buckets.items()})
            self._identity_doc_refs_cache[cache_key] = index
        return index.get(normalized_id, frozenset())

    def bounded_rows(self, source_key: str) -> tuple[Mapping[str, object], ...]:
        """返回请求内有界前缀；是否可作否定结论必须另查 snapshot 完整性。"""

        normalized = str(source_key or "").strip().lower()
        material = self._sources.get(normalized)
        if material is None:
            raise EvidenceMaterialUnavailable()
        return material.rows

    def safe_summary(self) -> dict[str, object]:
        return {
            "source_count": len(self._sources),
            "sources": tuple(sorted(self._sources)),
        }

    def diagnostic_sources(
        self, *, snapshot: Luxian0609EvidenceSnapshot,
    ) -> Mapping[str, SnapshotSourceRows]:
        """内部诊断取材，包含截断标记/原读取上限；不是安全序列化接口。

        不重新读取资料。调用方必须先冻结类型，再用 create 校验行内容与
        snapshot 的对应关系；本方法只验证所属快照并返回只读来源映射。
        """
        if not isinstance(snapshot, Luxian0609EvidenceSnapshot) or self.snapshot_hash != snapshot.snapshot_hash:
            raise ValueError("diagnostic material snapshot mismatch")
        return MappingProxyType(dict(self._sources))

    def __repr__(self) -> str:
        return (
            "Luxian0609EvidenceMaterialStore("
            f"source_count={len(self._sources)})"
        )


@dataclass(frozen=True, repr=False)
class Luxian0609EvidenceReadSession:
    snapshot: Luxian0609EvidenceSnapshot
    materials: Luxian0609EvidenceMaterialStore

    def __post_init__(self) -> None:
        if self.materials.snapshot_hash != self.snapshot.snapshot_hash:
            raise ValueError("evidence session snapshot mismatch")

    def __repr__(self) -> str:
        return (
            "Luxian0609EvidenceReadSession("
            f"source_count={self.materials.safe_summary()['source_count']})"
        )


class _FrozenListView(SequenceABC):
    """只读列表视图：禁止原地改写，同时与等值 list 保持相等，避免嵌套列表行回定位失配。"""

    __slots__ = ("_items",)

    def __init__(self, items: SequenceABC[Any]) -> None:
        self._items = tuple(items)

    def __getitem__(self, index: Any) -> Any:
        if isinstance(index, slice):
            return _FrozenListView(self._items[index])
        return self._items[index]

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self):
        return iter(self._items)

    def __repr__(self) -> str:
        return repr(list(self._items))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _FrozenListView):
            return self._items == other._items
        if isinstance(other, list):
            return len(self._items) == len(other) and all(
                left == right for left, right in zip(self._items, other)
            )
        return NotImplemented


def _freeze_cached_value(value: Any) -> Any:
    """将缓存行内的嵌套可变容器冻结为不可变视图，避免调用方原地改写污染同组后续判定。"""

    if _is_recursively_cache_safe(value):
        return value
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_cached_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return _FrozenListView(tuple(_freeze_cached_value(item) for item in value))
    if isinstance(value, tuple):
        return tuple(_freeze_cached_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze_cached_value(item) for item in value)
    return value


class EvidenceMaterialReadCache:
    """绑定到单个冻结材料仓的只读行缓存，避免同组重复复制且禁止跨快照混用。"""

    __slots__ = ("_materials", "_rows_cache", "_raw_rows_cache", "_frozen_index_refs")

    def __init__(self, materials: Luxian0609EvidenceMaterialStore) -> None:
        if not isinstance(materials, Luxian0609EvidenceMaterialStore):
            raise TypeError("materials must be Luxian0609EvidenceMaterialStore")
        self._materials = materials
        self._rows_cache: dict[str, tuple[tuple[Mapping[str, Any], ...], str]] = {}
        self._raw_rows_cache: dict[str, tuple[Mapping[str, Any], ...]] = {}
        self._frozen_index_refs: dict[str, tuple[str, ...]] = {}

    @property
    def snapshot_hash(self) -> str:
        return self._materials.snapshot_hash

    @property
    def materials(self) -> Luxian0609EvidenceMaterialStore:
        return self._materials

    def rows_with_error(
        self,
        source_key: str,
    ) -> tuple[tuple[Mapping[str, Any], ...], str]:
        normalized = str(source_key or "").strip().lower()
        cached = self._rows_cache.get(normalized)
        if cached is not None:
            return cached
        try:
            raw_rows = self._materials.rows(normalized)
        except EvidenceMaterialTruncated:
            result: tuple[tuple[Mapping[str, Any], ...], str] = (
                (),
                "source_truncated",
            )
        except EvidenceMaterialUnavailable:
            result = ((), "source_unavailable")
        else:
            self._raw_rows_cache[normalized] = raw_rows
            if not _source_rows_are_cache_safe(raw_rows):
                # 原行含可变容器时，在首次冻结瞬间固定下标 -> 文书引用，
                # 防止后续外部交换原行内嵌列表导致下标引用漂移。
                initial_doc_rows = _build_material_document_rows(normalized, raw_rows)
                index_refs: list[str] = []
                for raw_row in raw_rows:
                    matched = tuple(
                        ref for ref, doc_row in initial_doc_rows if doc_row is raw_row
                    )
                    if len(matched) != 1:
                        index_refs = []
                        break
                    index_refs.append(matched[0])
                if len(index_refs) == len(raw_rows):
                    self._frozen_index_refs[normalized] = tuple(index_refs)
            result = (
                tuple(
                    row
                    if type(row) is MappingProxyType and _is_recursively_cache_safe(row)
                    else MappingProxyType(
                        {k: _freeze_cached_value(v) for k, v in row.items()}
                    )
                    for row in raw_rows
                ),
                "",
            )
        self._rows_cache[normalized] = result
        return result

    def document_refs_for_indexes(
        self,
        source_key: str,
        indexes: SequenceABC[int],
        *,
        snapshot: Luxian0609EvidenceSnapshot,
    ) -> tuple[str, ...]:
        """按已缓存的原始行下标精确定位文书引用，保留重复行区分且不额外读取 rows()。"""

        if not isinstance(snapshot, Luxian0609EvidenceSnapshot):
            raise TypeError("snapshot must be Luxian0609EvidenceSnapshot")
        if snapshot.snapshot_hash != self._materials.snapshot_hash:
            raise ValueError("evidence cache snapshot mismatch")
        normalized = str(source_key or "").strip().lower()
        cached_rows, error = self.rows_with_error(normalized)
        if error:
            return ()
        original_rows = self._raw_rows_cache.get(normalized, ())
        try:
            document_rows = self._materials.document_rows(normalized, snapshot=snapshot)
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            return ()
        if not (len(original_rows) == len(cached_rows) == len(document_rows)):
            return ()
        frozen_refs = self._frozen_index_refs.get(normalized)
        if frozen_refs is not None and len(frozen_refs) == len(cached_rows):
            valid_refs = {reference for reference, _row in document_rows}
            selected_refs: list[str] = []
            for selected_index in indexes:
                if not 0 <= selected_index < len(frozen_refs):
                    return ()
                frozen_ref = frozen_refs[selected_index]
                if frozen_ref not in valid_refs:
                    return ()
                selected_refs.append(frozen_ref)
            return tuple(selected_refs)
        selected_refs = []
        for selected_index in indexes:
            if not 0 <= selected_index < len(original_rows):
                return ()
            selected_material_row = original_rows[selected_index]
            selected_cached_row = cached_rows[selected_index]
            matching_refs = tuple(
                reference
                for reference, material_row in document_rows
                if material_row is selected_material_row
                and material_row == selected_cached_row
            )
            if len(matching_refs) != 1:
                return ()
            selected_refs.append(matching_refs[0])
        return tuple(selected_refs)


__all__ = [
    "EvidenceMaterialReadCache",
    "EvidenceMaterialTruncated",
    "EvidenceMaterialUnavailable",
    "Luxian0609EvidenceMaterialStore",
    "Luxian0609EvidenceReadSession",
    "build_material_document_refs",
    "build_material_snapshot_ref",
]
