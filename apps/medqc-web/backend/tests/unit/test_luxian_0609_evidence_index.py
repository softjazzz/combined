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


def test_unowned_mapping_proxy_rows_bypass_index_and_never_leak_mutated_other_doc() -> None:
    """绕过 SnapshotSourceRows.create() 传入外部字典视图时，不入缓存索引，旧文书 ID 绝不展示新文书正文。"""
    from types import MappingProxyType
    from app.services.luxian_0609.evidence_material import (
        build_material_document_refs,
        build_material_snapshot_ref,
    )
    from app.services.luxian_0609.evidence_snapshot import (
        SourceCompleteness,
        SourceObservation,
        SourceQueryState,
    )
    from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
    from app.services.luxian_0609.source_registry import (
        SOURCE_REGISTRY_VERSION,
        load_luxian_0609_source_registry,
    )

    query_version = load_luxian_0609_source_registry()["daily_course_record"].query_version
    backing_row: dict[str, object] = {
        "document_id": "DOC-A",
        "record_time": "2026-12-01 08:00:00",
        "record_content": "文书A原始正文",
    }
    material = SnapshotSourceRows(
        source_key="daily_course_record",
        rows=(MappingProxyType(backing_row),),
        truncated=False,
        limit_rows=10,
        material_scope=None,
    )
    doc_refs = build_material_document_refs("daily_course_record", material.rows)
    obs = SourceObservation.create(
        source_key="daily_course_record",
        query_state=SourceQueryState.AVAILABLE,
        completeness=SourceCompleteness.COMPLETE,
        record_count=1,
        query_version=query_version,
        snapshot_ref=build_material_snapshot_ref(
            source_key="daily_course_record",
            query_version=query_version,
            query_state=SourceQueryState.AVAILABLE,
            completeness=SourceCompleteness.COMPLETE,
            document_refs=doc_refs,
            material_scope=None,
        ),
    )
    snapshot = Luxian0609EvidenceSnapshot.create(
        institute_id="INST-1",
        patient_id="PAT-1",
        visit_id="VIS-1",
        snapshot_schema_version="lx0609-evidence-snapshot-v1",
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=(obs,),
        facts=(),
        document_refs=doc_refs,
        created_at="2026-12-01T09:00:00+08:00",
    )
    store = Luxian0609EvidenceMaterialStore.create(
        snapshot=snapshot,
        sources={"daily_course_record": material},
    )

    # 先按文书 A 查询一次
    before = store.rows_matching_identity(
        "daily_course_record", "DOC-A", identity_fields=_IDENTITY_FIELDS
    )
    assert len(before) == 1
    assert before[0]["record_content"] == "文书A原始正文"

    # 外部调用方原地篡改底层字典为文书 B
    backing_row["document_id"] = "DOC-B"
    backing_row["record_content"] = "文书B篡改正文"

    # 未证明所有权的输入不进入索引缓存：查询 DOC-A 绝不能返回文书 B 正文，且完整校验必须拒绝
    assert (
        store.rows_matching_identity(
            "daily_course_record", "DOC-A", identity_fields=_IDENTITY_FIELDS
        )
        == ()
    )
    enriched = enrich_customer_evidence(
        [{"source_type": "daily_course_record", "source_document_id": "DOC-A"}],
        evidence_materials=store,
    )
    assert "evidence_excerpt" not in enriched[0]
    with pytest.raises(ValueError, match="material rows do not match snapshot identity"):
        store.document_rows("daily_course_record", snapshot=snapshot)


def test_unowned_mutable_material_scope_rejects_consistently_and_factory_freezes_owned_copy() -> None:
    """外部改写未冻结 material_scope 时原快照与副本一致拒绝；经 create() 冻结后外部修改不影响材料语义。"""
    from types import MappingProxyType
    from app.services.luxian_0609.evidence_material import (
        build_material_document_refs,
        build_material_snapshot_ref,
    )
    from app.services.luxian_0609.evidence_snapshot import (
        SourceCompleteness,
        SourceObservation,
        SourceQueryState,
    )
    from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
    from app.services.luxian_0609.source_registry import (
        SOURCE_REGISTRY_VERSION,
        load_luxian_0609_source_registry,
    )

    query_version = load_luxian_0609_source_registry()["daily_course_record"].query_version
    mutable_scope: dict[str, object] = {
        "can_judge_clinical_absence": True,
        "covered_sources": ["daily_course_record"],
    }

    # 1) 直接构造绕过 SnapshotSourceRows.create()：未证明所有权，不走原快照快路径，篡改后原快照与副本一致拒绝
    direct_material = SnapshotSourceRows(
        source_key="daily_course_record",
        rows=(
            MappingProxyType(
                {
                    "document_id": "DOC-SCOPE-1",
                    "record_time": "2026-12-01 08:00:00",
                    "record_content": "带范围标记的正文",
                }
            ),
        ),
        truncated=False,
        limit_rows=10,
        material_scope=mutable_scope,
    )
    doc_refs = build_material_document_refs("daily_course_record", direct_material.rows)
    obs = SourceObservation.create(
        source_key="daily_course_record",
        query_state=SourceQueryState.AVAILABLE,
        completeness=SourceCompleteness.COMPLETE,
        record_count=1,
        query_version=query_version,
        snapshot_ref=build_material_snapshot_ref(
            source_key="daily_course_record",
            query_version=query_version,
            query_state=SourceQueryState.AVAILABLE,
            completeness=SourceCompleteness.COMPLETE,
            document_refs=doc_refs,
            material_scope=mutable_scope,
        ),
    )
    snapshot = Luxian0609EvidenceSnapshot.create(
        institute_id="INST-1",
        patient_id="PAT-1",
        visit_id="VIS-1",
        snapshot_schema_version="lx0609-evidence-snapshot-v1",
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=(obs,),
        facts=(),
        document_refs=doc_refs,
        created_at="2026-12-01T09:00:00+08:00",
    )
    snapshot_copy = Luxian0609EvidenceSnapshot.create(
        institute_id="INST-1",
        patient_id="PAT-1",
        visit_id="VIS-1",
        snapshot_schema_version="lx0609-evidence-snapshot-v1",
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=(obs,),
        facts=(),
        document_refs=doc_refs,
        created_at="2026-12-01T09:00:00+08:00",
    )
    direct_store = Luxian0609EvidenceMaterialStore.create(
        snapshot=snapshot,
        sources={"daily_course_record": direct_material},
    )
    mutable_scope["can_judge_clinical_absence"] = False
    with pytest.raises(ValueError, match="material rows do not match snapshot identity"):
        direct_store.document_rows("daily_course_record", snapshot=snapshot)
    with pytest.raises(ValueError, match="material rows do not match snapshot identity"):
        direct_store.document_rows("daily_course_record", snapshot=snapshot_copy)

    # 2) 经 SnapshotSourceRows.create() 冻结所有权：外部改写嵌套行视图与 scope 字典均不影响已冻结材料
    nested_backing: dict[str, object] = {"tag": "orig"}
    factory_scope: dict[str, object] = {
        "can_judge_clinical_absence": True,
        "covered_sources": ["daily_course_record"],
    }
    owned_material = SnapshotSourceRows.create(
        source_key="daily_course_record",
        rows=[
            {
                "document_id": "DOC-OWNED-1",
                "record_time": "2026-12-01 08:00:00",
                "record_content": "受控工厂正文",
                "nested": MappingProxyType(nested_backing),
            }
        ],
        truncated=False,
        limit_rows=10,
        material_scope=factory_scope,
    )
    owned_refs = build_material_document_refs("daily_course_record", owned_material.rows)
    owned_obs = SourceObservation.create(
        source_key="daily_course_record",
        query_state=SourceQueryState.AVAILABLE,
        completeness=SourceCompleteness.COMPLETE,
        record_count=1,
        query_version=query_version,
        snapshot_ref=build_material_snapshot_ref(
            source_key="daily_course_record",
            query_version=query_version,
            query_state=SourceQueryState.AVAILABLE,
            completeness=SourceCompleteness.COMPLETE,
            document_refs=owned_refs,
            material_scope=owned_material.material_scope,
        ),
    )
    owned_snapshot = Luxian0609EvidenceSnapshot.create(
        institute_id="INST-1",
        patient_id="PAT-1",
        visit_id="VIS-1",
        snapshot_schema_version="lx0609-evidence-snapshot-v1",
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=(owned_obs,),
        facts=(),
        document_refs=owned_refs,
        created_at="2026-12-01T09:00:00+08:00",
    )
    owned_snapshot_copy = Luxian0609EvidenceSnapshot.create(
        institute_id="INST-1",
        patient_id="PAT-1",
        visit_id="VIS-1",
        snapshot_schema_version="lx0609-evidence-snapshot-v1",
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=(owned_obs,),
        facts=(),
        document_refs=owned_refs,
        created_at="2026-12-01T09:00:00+08:00",
    )
    owned_store = Luxian0609EvidenceMaterialStore.create(
        snapshot=owned_snapshot,
        sources={"daily_course_record": owned_material},
    )
    nested_backing["tag"] = "mutated"
    factory_scope["can_judge_clinical_absence"] = False
    factory_scope["covered_sources"].append("tampered")  # type: ignore[union-attr]

    assert owned_store.permits_absence("daily_course_record") is True
    assert owned_store.scope("daily_course_record")["covered_sources"] == ("daily_course_record",)
    docs_origin = owned_store.document_rows("daily_course_record", snapshot=owned_snapshot)
    docs_copy = owned_store.document_rows("daily_course_record", snapshot=owned_snapshot_copy)
    assert docs_origin == docs_copy
    assert docs_origin[0][1]["nested"]["tag"] == "orig"
