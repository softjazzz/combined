from __future__ import annotations

from dataclasses import replace

import pytest

from app.services.luxian_0609.customer_evidence_enrichment import (
    _IDENTITY_FIELDS,
    enrich_customer_evidence,
    project_selected_document_evidence,
)
from app.services.luxian_0609.evidence_material import (
    EvidenceMaterialTruncated,
    Luxian0609EvidenceMaterialStore,
)
from app.services.luxian_0609.evidence_snapshot import Luxian0609EvidenceSnapshot
from test_luxian_0609_document_ref_binding import (
    _bind,
    _decision,
    _snapshot_and_materials,
    _source_rows,
)


def test_rows_matching_identity_matches_linear_across_unique_multi_field_and_duplicate_rows() -> None:
    _snapshot, store = _snapshot_and_materials(
        {
            "daily_course_record": _source_rows(
                "daily_course_record",
                [
                    # 同一行两个身份字段值相同，必须仅命中 1 次而非 2 次
                    {
                        "document_id": "DOC-001",
                        "id": "DOC-001",
                        "record_time": "2026-12-01 09:00:00",
                        "record_content": "首次病程记录正文",
                    },
                    # 重复 ID 分布在两行：必须命中 2 次，enrich 不得猜测
                    {
                        "document_id": "DOC-DUP",
                        "record_time": "2026-12-01 10:00:00",
                        "record_content": "重复行一",
                    },
                    {
                        "document_id": "DOC-DUP",
                        "record_time": "2026-12-01 11:00:00",
                        "record_content": "重复行二",
                    },
                ],
            ),
            "surgery_record": _source_rows(
                "surgery_record",
                [
                    {
                        "surgery_id": "SURG-100",
                        "surgery_begin_time": "2026-12-02 08:30:00",
                        "surgery_process": "手术过程顺利",
                    }
                ],
                truncated=True,
            ),
        }
    )

    unique_matches = store.rows_matching_identity(
        "daily_course_record", "DOC-001", identity_fields=_IDENTITY_FIELDS
    )
    assert len(unique_matches) == 1
    assert unique_matches[0]["record_content"] == "首次病程记录正文"

    dup_matches = store.rows_matching_identity(
        "daily_course_record", "DOC-DUP", identity_fields=_IDENTITY_FIELDS
    )
    assert len(dup_matches) == 2

    with pytest.raises(EvidenceMaterialTruncated):
        store.rows_matching_identity(
            "surgery_record", "SURG-100", identity_fields=_IDENTITY_FIELDS
        )

    class _LinearProxy:
        def rows(self, source_key: str):
            return store.rows(source_key)

    evidence_rows = [
        {"source_type": "daily_course_record", "source_document_id": "DOC-001"},
        {"source_type": "daily_course_record", "source_document_id": "DOC-DUP"},
        {"source_type": "daily_course_record", "source_document_id": "DOC-MISSING"},
    ]
    indexed = enrich_customer_evidence(evidence_rows, evidence_materials=store)
    linear = enrich_customer_evidence(evidence_rows, evidence_materials=_LinearProxy())
    assert indexed == linear
    assert indexed[0].get("evidence_excerpt") == "首次病程记录正文"
    assert "evidence_excerpt" not in indexed[1]


def test_tampered_snapshot_still_rejected_despite_origin_fast_path() -> None:
    snapshot, store = _snapshot_and_materials(
        {
            "daily_course_record": _source_rows(
                "daily_course_record",
                [
                    {
                        "document_id": "DOC-01",
                        "record_time": "2026-12-01 08:00:00",
                        "record_content": "首次病程记录正文",
                    }
                ],
            )
        }
    )

    docs = store.document_rows("daily_course_record", snapshot=snapshot)
    assert len(docs) == 1

    # 伪造另一份 snapshot（复用相同 snapshot_hash，但篡改 observation.snapshot_ref）
    tampered_obs = replace(snapshot.observations[0], snapshot_ref="sha256:" + "0" * 64)
    tampered_snapshot = object.__new__(Luxian0609EvidenceSnapshot)
    for attr in (
        "snapshot_hash",
        "snapshot_schema_version",
        "source_registry_version",
        "visit_ref",
        "facts",
        "document_refs",
        "created_at",
    ):
        object.__setattr__(tampered_snapshot, attr, getattr(snapshot, attr))
    object.__setattr__(tampered_snapshot, "observations", (tampered_obs,))

    assert (
        store.source_keys_for_document_refs(
            snapshot.document_refs, snapshot=tampered_snapshot
        )
        is None
    )
    with pytest.raises(ValueError, match="material rows do not match snapshot identity"):
        store.document_rows("daily_course_record", snapshot=tampered_snapshot)


def test_project_selected_document_evidence_uses_ref_index_and_matches_full_scan() -> None:
    snapshot, store = _snapshot_and_materials(
        {
            "daily_course_record": _source_rows(
                "daily_course_record",
                [
                    {
                        "document_id": f"COURSE-{i:03d}",
                        "record_time": "2026-12-01 08:00:00",
                        "record_content": f"病程内容 {i}",
                    }
                    for i in range(18)
                ],
            ),
            "surgery_record": _source_rows(
                "surgery_record",
                [
                    {
                        "surgery_id": f"SURG-{i:04d}",
                        "surgery_process": f"手术步骤 {i}",
                    }
                    for i in range(18)
                ],
            ),
        }
    )
    course_docs = store.document_rows("daily_course_record", snapshot=snapshot)
    target_ref, _ = course_docs[10]

    hit_sources = store.source_keys_for_document_refs({target_ref}, snapshot=snapshot)
    assert hit_sources == frozenset({"daily_course_record"})

    decision = _decision(snapshot, target_ref)
    reduced = _bind(snapshot, decision, store)

    indexed_ev = project_selected_document_evidence(
        decision=reduced,
        evidence_snapshot=snapshot,
        evidence_materials=store,
    )
    uncached_store = Luxian0609EvidenceMaterialStore(
        snapshot_hash=store.snapshot_hash,
        _sources=store._sources,
    )
    linear_ev = project_selected_document_evidence(
        decision=reduced,
        evidence_snapshot=snapshot,
        evidence_materials=uncached_store,
    )
    assert indexed_ev == linear_ev
    assert indexed_ev is not None and len(indexed_ev) == 1
    assert indexed_ev[0]["source_document_id"] == "COURSE-010"
